"""Portable Google Drive backed chat archive and shared context bridge."""
import argparse
from datetime import datetime
import hashlib
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import socket
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import platform_support as plat
import sync_memory as collector
import export_import as exports
import projects
import distill
import memory_store

BASE = plat.BASE
EXPORT_APPS = (exports.CHATGPT, exports.CLAUDE)
LABELS = {exports.CHATGPT: 'ChatGPT（官方导出）', exports.CLAUDE: 'Claude（官方导出）',
          'Claude': 'Claude Cowork'}
STALE_DAYS = 3
HEARTBEAT_SECONDS = 3600
RENDER_VERSION = 4
DIGEST_BYTES = 60000
AUTO_MARK = ' · 自动任务'
ORIGINS = {'bot': 'Orca 机器人', 'automation': '定时或自动任务'}
ARCHIVE_FILE = re.compile(r'^[0-9a-f]{24}\.(md|html)$')
MONTH = re.compile(r'^\d{4}-\d{2}')
log = logging.getLogger('ai-memory-sync')
_SNAPSHOTS = {}


def label(app):
    return LABELS.get(app, app)


def digest(text):
    return hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()[:24]


def valid_messages(record):
    messages = record.get('messages') if isinstance(record, dict) else None
    if not isinstance(messages, list):
        return []
    return [m for m in messages if isinstance(m, dict) and isinstance(m.get('text'), str)
            and m.get('role') in ('user', 'assistant')]


def summarize(record):
    """Small description of a record, enough to merge and index without keeping its text."""
    messages = valid_messages(record)
    if not messages:
        return None
    app = str(record.get('app') or '未知来源')
    title = re.sub(r'\s+', ' ', str(record.get('title') or app)).strip()[:100] or app
    times = [str(m.get('time') or '') for m in messages]
    dated = [t for t in times if t]
    content = digest(json.dumps([[m['role'], t, m['text']] for m, t in zip(messages, times)],
                                ensure_ascii=False))
    first = messages[0]
    users = [(t, m['text'][:900]) for m, t in zip(messages, times)
             if m['role'] == 'user' and m.get('origin') != 'automation']
    return {'app': app, 'title': title, 'cid': str(record.get('cid') or ''), 'hash': content,
            'origin': str(record.get('origin') or ''), 'surface': str(record.get('surface') or ''),
            'fp': digest(app + first['role'] + times[0] + first['text']) if times[0] else '',
            'latest': max(dated) if dated else '', 'first': min(dated) if dated else '',
            'count': len(messages), 'users': users[-3:], 'opening': users[0][1][:160] if users else ''}


def aggregate(snapshots):
    """Pick one version of each conversation across computers.

    Records are matched by application plus conversation id. Records written
    by version 1.3 carry no id and are matched by identical content or by
    their first message.
    """
    by_cid, fp_cids, hash_cid, loose = {}, {}, {}, {}
    for name, summaries in snapshots:
        for key, item in summaries.items():
            if item['cid']:
                by_cid.setdefault(item['cid'], []).append((name, key, item))
                hash_cid.setdefault(item['app'] + item['hash'], item['cid'])
                if item['fp']:
                    fp_cids.setdefault(item['fp'], set()).add(item['cid'])
    for name, summaries in snapshots:
        for key, item in summaries.items():
            if item['cid']:
                continue
            owners = fp_cids.get(item['fp'], ())
            if item['app'] + item['hash'] in hash_cid:
                by_cid[hash_cid[item['app'] + item['hash']]].append((name, key, item))
            elif len(owners) == 1:
                by_cid[next(iter(owners))].append((name, key, item))
            else:
                identity = 'f:' + item['fp'] if item['fp'] and not owners else 'h:' + item['app'] + item['hash']
                loose.setdefault(identity, []).append((name, key, item))
    result = {}
    groups = [('c:' + cid, members) for cid, members in by_cid.items()] + list(loose.items())
    for identity, members in groups:
        result[digest(identity)] = max(
            members, key=lambda m: (m[2]['latest'], m[2]['count'], bool(m[2]['cid']), m[2]['hash'], m[0]))
    return result


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def snapshot_records(value):
    if not isinstance(value, dict) or value.get('schema') != 1 or not isinstance(value.get('records'), dict):
        raise ValueError('Unsupported snapshot')
    return value['records']


def read_snapshot(path, cache):
    """Return (meta, summaries, from_cache) for a device snapshot.

    Parsed results are remembered until the file changes. When Google Drive
    cannot serve the file, the last good local copy is used instead.
    """
    try:
        stat = path.stat()
        signature = (stat.st_size, stat.st_mtime_ns)
        hit = _SNAPSHOTS.get(str(path))
        if hit and hit[0] == signature:
            return hit[1], hit[2], False
        text = path.read_text(encoding='utf-8')
        value = json.loads(text)
        records = snapshot_records(value)
        collector.write_atomic(cache, text)
        mtime, fallback = stat.st_mtime, False
    except (OSError, ValueError):
        value = load_json(cache)
        records = snapshot_records(value)
        signature, mtime, fallback = None, cache.stat().st_mtime, True
    summaries = {}
    for key, record in records.items():
        item = summarize(record)
        if item:
            summaries[key] = item
    stem = path.stem
    meta = {'file': path.name, 'device': str(value.get('device') or stem),
            'device_id': str(value.get('device_id') or stem.removesuffix('-exports')),
            'version': str(value.get('version') or ''), 'mtime': mtime, 'records': len(summaries)}
    if signature:
        _SNAPSHOTS[str(path)] = (signature, meta, summaries)
    return meta, summaries, fallback


def full_records(path, cache):
    for source in (path, cache):
        try:
            return snapshot_records(load_json(source))
        except ValueError:
            continue
    return {}


def write_snapshot(path, device, device_id, records, kind):
    snapshot = {'schema': 1, 'device': device, 'device_id': device_id, 'version': plat.VERSION,
                'kind': kind, 'records': records}
    collector.write_atomic(path, json.dumps(snapshot, ensure_ascii=False, sort_keys=True))


def previous_records(path, cache):
    """What this computer published before, so vanished sources stay archived."""
    if not path.exists() and not cache.exists():
        return {}
    return {k: v for k, v in full_records(path, cache).items() if valid_messages(v)}


def publish_device(hub, local, device, errors, extra):
    """Write this computer's snapshots. Returns the export index."""
    host = socket.gethostname()
    manifest = load_json(collector.ROOT / 'manifest.json', {})
    current = {}
    for key, meta in manifest.items():
        messages = load_json(collector.ROOT / 'messages' / (key + '.json'))
        if not isinstance(messages, list):
            errors.append(f'{meta.get("app")} 的一个会话归档无法读取，已跳过')
            continue
        current[key] = {'app': meta['app'], 'title': meta['title'], 'messages': messages,
                        'cid': meta.get('cid') or collector.conversation_id(meta['app'], meta.get('source', key))}
        for field in ('origin', 'surface'):
            if meta.get(field):
                current[key][field] = meta[field]
    main_path = hub / 'devices' / (device + '.json')
    exports_path = hub / 'devices' / (device + '-exports.json')
    cache = local / 'remote-cache'
    records = {}
    records.update(previous_records(main_path, cache / main_path.name))
    records.update(current)
    legacy = {k: v for k, v in records.items() if v.get('app') in EXPORT_APPS}
    records = {k: v for k, v in records.items() if k not in legacy}
    write_snapshot(main_path, host, device, records, 'local')

    index, changed = exports.refresh(hub, local, extra)
    imported = any(e.get('state') == 'imported' or e.get('kept') for e in index['sources'].values())
    if changed or legacy or (imported and not exports_path.exists()):
        merged = previous_records(exports_path, cache / exports_path.name)
        for source in (legacy, exports.load_records(local, index)):
            for key, record in source.items():
                if key not in merged or exports.newer(record, merged[key]):
                    merged[key] = record
        if merged:
            write_snapshot(exports_path, host, device, merged, 'exports')
    return index


def heartbeat(hub, device, conversations):
    """Tell other computers this one is alive without rewriting snapshots."""
    path = hub / 'status' / (device + '.json')
    previous = load_json(path, {})
    now = datetime.now(collector.TZ)
    try:
        age = (now - datetime.fromisoformat(previous['time'])).total_seconds()
    except (KeyError, ValueError, TypeError):
        age = None
    if age is not None and 0 <= age < HEARTBEAT_SECONDS and previous.get('version') == plat.VERSION:
        return
    collector.write_atomic(path, json.dumps(
        {'device': socket.gethostname(), 'device_id': device, 'version': plat.VERSION,
         'platform': sys.platform, 'time': now.isoformat(timespec='seconds'),
         'conversations': conversations}, ensure_ascii=False))


def device_report(hub, metas, device):
    """One row per computer with the time it was last heard from."""
    now = datetime.now(collector.TZ)
    rows = {}
    for meta in metas:
        row = rows.setdefault(meta['device_id'], {
            'id': meta['device_id'], 'name': meta['device'], 'version': '', 'conversations': 0,
            'seen': 0.0, 'self': meta['device_id'] == device, 'heartbeat': False})
        row['conversations'] += meta['records']
        row['seen'] = max(row['seen'], meta['mtime'])
        row['version'] = row['version'] or meta['version']
    warnings = []
    for row in rows.values():
        beat = load_json(hub / 'status' / (row['id'] + '.json'), {})
        try:
            row['seen'] = max(row['seen'], datetime.fromisoformat(beat['time']).timestamp())
            row['version'] = str(beat.get('version') or row['version'])
            row['heartbeat'] = True
        except (KeyError, ValueError, TypeError):
            pass
        seen = datetime.fromtimestamp(row['seen'], collector.TZ)
        row['seen'] = seen.isoformat(timespec='seconds')
        row['version'] = row['version'] or '1.3 或更早'
        days = (now - seen).days
        if not row['self'] and days >= STALE_DAYS:
            warnings.append(f'电脑 {row["name"]} 的记录已 {days} 天没有更新。'
                            '请确认那台电脑上同步工具和 Google Drive 都在运行。')
    return sorted(rows.values(), key=lambda r: (not r['self'], r['name'])), warnings


def slug(app):
    return re.sub(r'[^a-z0-9]+', '-', app.lower()).strip('-') or digest(app)[:8]


def safe_title(title):
    return str(title).replace('[', '［').replace(']', '］').replace('|', '｜')


ARCHIVE_STYLE = '''
:root {
  color-scheme: light dark;
  --bg: #F8FAFC;
  --surface: #FFFFFF;
  --surface-alt: #F1F5F9;
  --user-bg: #EFF6FF;
  --user-border: #BFDBFE;
  --border: #CBD5E1;
  --border-subtle: #E2E8F0;
  --text: #0F172A;
  --text-secondary: #334155;
  --muted: #475569;
  --primary: #1D4ED8;
  --primary-hover: #1E40AF;
  --primary-soft: #DBEAFE;
  --primary-text: #1E3A8A;
  --ring: rgba(29, 78, 216, 0.28);
  --shadow: 0 1px 2px rgba(15, 23, 42, 0.05);
}
[data-theme="dark"] {
  --bg: #0B1120;
  --surface: #111827;
  --surface-alt: #1E293B;
  --user-bg: #172554;
  --user-border: #1D4ED8;
  --border: #334155;
  --border-subtle: #1E293B;
  --text: #F8FAFC;
  --text-secondary: #E2E8F0;
  --muted: #CBD5E1;
  --primary: #60A5FA;
  --primary-hover: #93C5FD;
  --primary-soft: #1E3A8A;
  --primary-text: #DBEAFE;
  --ring: rgba(96, 165, 250, 0.35);
  --shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0B1120;
    --surface: #111827;
    --surface-alt: #1E293B;
    --user-bg: #172554;
    --user-border: #1D4ED8;
    --border: #334155;
    --border-subtle: #1E293B;
    --text: #F8FAFC;
    --text-secondary: #E2E8F0;
    --muted: #CBD5E1;
    --primary: #60A5FA;
    --primary-hover: #93C5FD;
    --primary-soft: #1E3A8A;
    --primary-text: #DBEAFE;
    --ring: rgba(96, 165, 250, 0.35);
    --shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 15px/1.65 -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei UI", "Segoe UI", sans-serif;
  -webkit-font-smoothing: antialiased;
}
a { color: var(--primary); text-decoration: none; }
a:hover { text-decoration: underline; }
.topbar {
  position: sticky;
  top: 0;
  z-index: 20;
  background: var(--surface);
  border-bottom: 1px solid var(--border-subtle);
  padding: 14px 24px;
}
.topbar-inner, .container {
  max-width: 1080px;
  margin: 0 auto;
}
.topbar-inner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}
.brand {
  display: flex;
  align-items: center;
  gap: 12px;
}
.brand-mark {
  width: 34px;
  height: 34px;
  border-radius: 9px;
  background: #1D4ED8;
  color: #FFFFFF;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.brand h1 {
  margin: 0;
  font-size: 18px;
  font-weight: 700;
  letter-spacing: -0.01em;
}
.brand p {
  margin: 2px 0 0;
  font-size: 13px;
  color: var(--muted);
}
.container { padding: 24px; }
.btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 14px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  font: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 160ms ease, border-color 160ms ease;
}
.btn:hover { background: var(--surface-alt); text-decoration: none; }
.btn:focus-visible, .search-input:focus-visible, .chip:focus-visible {
  outline: 3px solid var(--ring);
  outline-offset: 1px;
}
.toolbar {
  background: var(--surface);
  border: 1px solid var(--border-subtle);
  border-radius: 12px;
  padding: 16px;
  box-shadow: var(--shadow);
  margin-bottom: 20px;
}
.search-row {
  display: flex;
  gap: 12px;
  align-items: center;
  flex-wrap: wrap;
}
.search-wrap {
  position: relative;
  flex: 1 1 280px;
}
.search-wrap svg {
  position: absolute;
  left: 12px;
  top: 50%;
  transform: translateY(-50%);
  color: var(--muted);
  pointer-events: none;
}
.search-input {
  width: 100%;
  padding: 10px 14px 10px 38px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--bg);
  color: var(--text);
  font: inherit;
  font-size: 14px;
}
.chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}
.chip {
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-secondary);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  transition: background-color 150ms ease, border-color 150ms ease, color 150ms ease;
}
.chip:hover { background: var(--surface-alt); }
.chip[aria-pressed="true"] {
  background: var(--primary-soft);
  border-color: var(--primary);
  color: var(--primary-text);
  font-weight: 600;
}
.count-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13px;
  color: var(--muted);
  margin: 0 2px 12px;
}
.conv-list {
  list-style: none;
  padding: 0;
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.conv-card {
  display: block;
  background: var(--surface);
  border: 1px solid var(--border-subtle);
  border-radius: 10px;
  padding: 14px 18px;
  color: inherit;
  box-shadow: var(--shadow);
  transition: border-color 160ms ease, background-color 160ms ease;
}
.conv-card:hover {
  border-color: var(--primary);
  text-decoration: none;
}
.conv-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 6px;
}
.badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 600;
  background: var(--primary-soft);
  color: var(--primary-text);
}
.conv-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text);
  margin: 0 0 4px;
  overflow-wrap: anywhere;
}
.conv-preview {
  font-size: 13px;
  color: var(--muted);
  margin: 0;
  overflow-wrap: anywhere;
}
.msg-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.msg-card {
  background: var(--surface);
  border: 1px solid var(--border-subtle);
  border-radius: 12px;
  padding: 16px 20px;
  box-shadow: var(--shadow);
}
.msg-card.user {
  background: var(--user-bg);
  border-color: var(--user-border);
}
.msg-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border-subtle);
  font-size: 12px;
  color: var(--muted);
}
.role-pill {
  font-weight: 700;
  font-size: 12px;
  letter-spacing: 0.02em;
  color: var(--text);
}
.msg-body {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font: 14.5px/1.75 -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei UI", sans-serif;
  color: var(--text);
}
.empty-state {
  text-align: center;
  padding: 48px 20px;
  color: var(--muted);
  background: var(--surface);
  border: 1px dashed var(--border);
  border-radius: 12px;
}
@media (max-width: 640px) {
  .topbar { padding: 12px 16px; }
  .container { padding: 16px; }
  .msg-card { padding: 14px; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { transition: none !important; }
}
'''

THEME_SCRIPT = '''
(function(){
  const saved = localStorage.getItem('ai-memory-theme');
  if (saved === 'light' || saved === 'dark') document.documentElement.setAttribute('data-theme', saved);
  window.toggleTheme = function(){
    const cur = document.documentElement.getAttribute('data-theme');
    const isDark = cur ? cur === 'dark' : matchMedia('(prefers-color-scheme: dark)').matches;
    const next = isDark ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    localStorage.setItem('ai-memory-theme', next);
  };
})();
'''

BRAND_SVG = ('<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
             'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
             '<path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/></svg>')


def render_record(view, key, item, record):
    app, messages = label(item['app']), valid_messages(record)
    span = f'{item["first"][:10]} 至 {item["latest"][:10]}' if item['latest'] else '日期不详'
    origin = ORIGINS.get(item.get('origin', ''), '')
    text = (f'# {item["title"]}\n\n软件 {app}\n\n时间 {span}，共 {len(messages)} 条消息\n\n'
            + (f'来源：{origin}，不参与背景提炼。\n\n' if origin else '')
            + ('经由 Orca 运行。\n\n' if item.get('surface') == 'Orca' else '')
            + '历史资料，用户当前请求优先。\n\n')
    text += '\n\n'.join(f'## {m["role"]} · {m.get("time") or "时间不详"}'
                          + (AUTO_MARK if m.get('origin') == 'automation' else '') + f'\n\n{m["text"]}'
                          for m in messages)
    collector.write_atomic(view / 'archive' / (key + '.md'), text)

    cards = []
    for idx, m in enumerate(messages):
        is_user = m['role'] == 'user'
        role_label = ('自动任务' if m.get('origin') == 'automation' else '用户提问') if is_user else f'{html.escape(app)} 回复'
        when = html.escape(str(m.get('time') or '时间不详').replace('T', ' ')[:19])
        cls = 'msg-card user' if is_user else 'msg-card assistant'
        cards.append(
            f'<article class="{cls}">'
            f'<div class="msg-head"><span class="role-pill">{role_label}</span>'
            f'<span>{when} · <button type="button" class="btn" style="padding:2px 8px;font-size:12px" '
            f'onclick="copyMsg({idx}, this)">复制</button></span></div>'
            f'<pre class="msg-body" id="m{idx}">{html.escape(m["text"])}</pre></article>'
        )
    page = (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(item["title"])} · 统一聊天档案</title>'
        f'<style>{ARCHIVE_STYLE}</style><script>{THEME_SCRIPT}</script></head><body>'
        '<header class="topbar"><div class="topbar-inner"><div class="brand">'
        f'<span class="brand-mark">{BRAND_SVG}</span><div>'
        f'<h1>{html.escape(item["title"])}</h1>'
        f'<p><span class="badge">{html.escape(app)}</span> · {html.escape(span)} · 共 {len(messages)} 条消息</p>'
        '</div></div><div style="display:flex;gap:8px">'
        '<a class="btn" href="../index.html">← 返回档案目录</a>'
        '<button type="button" class="btn" onclick="toggleTheme()">切换深浅色</button>'
        '</div></div></header>'
        f'<main class="container"><div class="msg-stack">{"".join(cards)}</div></main>'
        '<script>function copyMsg(i,b){const el=document.getElementById("m"+i);'
        'if(el&&navigator.clipboard){navigator.clipboard.writeText(el.textContent);'
        'const old=b.textContent;b.textContent="已复制";setTimeout(()=>b.textContent=old,1200)}}</script>'
        '</body></html>'
    )
    collector.write_atomic(view / 'archive' / (key + '.html'), page)


def remove_stale(folder, keep, pattern):
    if not folder.is_dir():
        return
    for path in folder.iterdir():
        if pattern.match(path.name) and path.name not in keep:
            try:
                path.unlink()
            except OSError:
                pass


def write_indexes(view, profile, combined, devices):
    ordered = sorted(combined.items(), key=lambda x: (x[1][2]['latest'], x[0]), reverse=True)
    apps = {}
    for key, (_, _, item) in ordered:
        month = item['latest'][:7] if MONTH.match(item['latest']) else ''
        apps.setdefault(item['app'], {}).setdefault(month, []).append((key, item))
    names = sorted(apps, key=label)
    lines = ['# 跨电脑统一聊天档案', '',
             f'已读取 {devices} 台电脑的记录，共 {len(combined)} 个去重后的会话。', '',
             f'[共用背景]({profile.as_posix()}) · [项目状态]({(profile.parent / "projects").as_posix()}) · '
             '[最近对话线索](recent.md) · [给云端 Devin 的摘要](devin-digest.md)',
             '', '查找方法：先在下表找到软件和月份，打开对应的月份目录，再打开会话原文。', '',
             '## 各软件会话数', '', '| 软件 | 会话 | 最早 | 最近 |', '|---|---|---|---|']
    keep = set()
    app_totals = {}
    for app in names:
        items = [i for group in apps[app].values() for _, i in group]
        app_totals[app] = len(items)
        dated = [i['first'][:10] for i in items if i['first']]
        lines.append(f'| {label(app)} | {len(items)} | {min(dated) if dated else "—"} | '
                     f'{max(i["latest"][:10] for i in items) or "—"} |')
    lines += ['', '## 按月份查阅', '']
    for app in names:
        lines += [f'### {label(app)}', '']
        for month in sorted(apps[app], reverse=True):
            group = apps[app][month]
            name = f'{slug(app)}-{month or "undated"}.md'
            keep.add(name)
            lines.append(f'- [{month or "日期不详"}](index/{name}) · {len(group)} 个会话')
            page = [f'# {label(app)} · {month or "日期不详"}', '',
                    f'共 {len(group)} 个会话。[返回目录](../index.md)', '']
            page += [f'- {i["latest"][:10] or "日期不详"} · [{safe_title(i["title"])}](../archive/{k}.md)'
                     f' · {i["count"]} 条消息' for k, i in group]
            collector.write_atomic(view / 'index' / name, '\n'.join(page) + '\n')
        lines.append('')
    lines += ['## 最近 30 个会话', '']
    lines += [f'- {i["latest"][:10] or "日期不详"} · {label(i["app"])} · [{safe_title(i["title"])}](archive/{k}.md)'
              for k, (_, _, i) in ordered[:30]]
    collector.write_atomic(view / 'index.md', '\n'.join(lines) + '\n')
    remove_stale(view / 'index', keep, re.compile(r'.*\.md$'))

    chips = [f'<button type="button" class="chip" data-app="" aria-pressed="true">全部 ({len(combined)})</button>']
    for a in names:
        lbl = html.escape(label(a))
        chips.append(f'<button type="button" class="chip" data-app="{lbl}" aria-pressed="false">'
                     f'{lbl} ({app_totals[a]})</button>')

    cards = []
    for key, (_, _, item) in ordered:
        app_lbl = html.escape(label(item['app']))
        date_str = html.escape(item['latest'][:16].replace('T', ' ') or '日期不详')
        title_str = html.escape(item['title'])
        opening = re.sub(r'\s+', ' ', item.get('opening') or '').strip()
        preview = (f'<p class="conv-preview">{html.escape(opening)}</p>'
                   if opening and opening[:30] not in item['title'] else '')
        cards.append(
            f'<li data-app="{app_lbl}" data-raw="{html.escape(item["app"])}">'
            f'<a class="conv-card" href="archive/{key}.html">'
            f'<div class="conv-meta"><span class="badge">{app_lbl}</span>'
            f'<span>{date_str}</span><span>· {item["count"]} 条消息</span></div>'
            f'<h2 class="conv-title">{title_str}</h2>{preview}</a></li>'
        )

    search_svg = ('<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                  'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
                  '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>')
    page = (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>跨电脑统一聊天档案 · AI 记忆同步</title>'
        f'<style>{ARCHIVE_STYLE}</style><script>{THEME_SCRIPT}</script></head><body>'
        '<header class="topbar"><div class="topbar-inner"><div class="brand">'
        f'<span class="brand-mark">{BRAND_SVG}</span><div>'
        '<h1>跨电脑统一聊天档案</h1>'
        f'<p>已汇总 {devices} 台电脑 · {len(combined)} 个去重会话 · 按最近活跃排序</p>'
        '</div></div><div style="display:flex;gap:8px">'
        '<button type="button" class="btn" onclick="toggleTheme()">切换深浅色</button>'
        '</div></div></header>'
        '<main class="container">'
        '<section class="toolbar" aria-label="筛选与检索">'
        f'<div class="search-row"><div class="search-wrap">{search_svg}'
        '<input id="q" class="search-input" type="search" placeholder="按标题、首句或软件名筛选（按 / 快速聚焦）…" aria-label="搜索会话">'
        '</div><button type="button" class="btn" id="clearBtn">清空筛选</button></div>'
        f'<div class="chips" role="group" aria-label="按软件筛选">{"".join(chips)}</div>'
        '</section>'
        '<div class="count-bar"><span id="liveCount" role="status" aria-atomic="true">'
        f'当前显示全部 {len(combined)} 个会话</span></div>'
        f'<ul class="conv-list" id="list">{"".join(cards)}</ul>'
        '<div id="empty" class="empty-state" hidden>没有匹配的会话，请尝试放宽关键词或切换为「全部」。</div>'
        '</main><script>'
        'const q=document.getElementById("q"),chips=[...document.querySelectorAll(".chip")],'
        'items=[...document.querySelectorAll("#list>li")],cnt=document.getElementById("liveCount"),'
        'empty=document.getElementById("empty"),clearBtn=document.getElementById("clearBtn");'
        'let activeApp="";'
        'function setApp(val){activeApp=val;chips.forEach(c=>c.setAttribute("aria-pressed",String(c.dataset.app===val)));apply();}'
        'function apply(){const terms=q.value.trim().toLowerCase().split(/\\s+/).filter(Boolean);let shown=0;'
        'items.forEach(li=>{const text=li.textContent.toLowerCase();'
        'const appOk=!activeApp||li.dataset.app===activeApp||li.dataset.raw.toLowerCase()===activeApp.toLowerCase();'
        'const termOk=!terms.length||terms.every(t=>text.includes(t));'
        'li.hidden=!(appOk&&termOk);if(!li.hidden)shown++;});'
        'cnt.textContent=`显示 ${shown} / ${items.length} 个会话`+(activeApp?`（${activeApp}）`:"");'
        'empty.hidden=shown>0;}'
        'chips.forEach(c=>c.addEventListener("click",()=>setApp(c.dataset.app)));'
        'q.addEventListener("input",apply);'
        'clearBtn.addEventListener("click",()=>{q.value="";setApp("");});'
        'document.addEventListener("keydown",e=>{if(e.key==="/"&&document.activeElement!==q){e.preventDefault();q.focus();}});'
        'const params=new URLSearchParams(location.search);'
        'if(params.get("q"))q.value=params.get("q");'
        'if(params.get("app")){const want=params.get("app").toLowerCase();'
        'const hit=chips.find(c=>c.dataset.app.toLowerCase().includes(want));'
        'setApp(hit?hit.dataset.app:params.get("app"));}else{apply();}'
        '</script></body></html>'
    )
    collector.write_atomic(view / 'index.html', page)
    return ordered, apps


def recent_messages(ordered, total=35, per_app=5):
    """Latest user messages overall, with a few guaranteed for every application."""
    rows = sorted(((when, item['app'], key, text) for key, (_, _, item) in ordered
                   for when, text in item['users']), reverse=True)
    chosen, counts = list(rows[:total]), {}
    for row in chosen:
        counts[row[1]] = counts.get(row[1], 0) + 1
    for row in rows[total:]:
        if counts.get(row[1], 0) < per_app:
            counts[row[1]] = counts.get(row[1], 0) + 1
            chosen.append(row)
    return sorted(chosen, reverse=True)


def write_recent(view, rows):
    lines = ['# 最近用户消息线索', '', '以下为历史摘录。请核对原文、日期和当前请求。', '']
    for when, app, key, text in rows:
        lines.append(f'## {when or "时间不详"} · {label(app)}\n\n[原文](archive/{key}.md)\n\n{text}\n')
    collector.write_atomic(view / 'recent.md', '\n'.join(lines))


def write_digest(view, profile, ordered, apps, devices, rows, project_list):
    """Size-capped summary that can be attached to a cloud session."""
    background = memory_store.background_text(profile.parent, profile) or '（共用背景文件暂时无法读取）'
    head = ['# 跨 AI 聊天档案摘要', '',
            f'由「AI 记忆同步」{plat.VERSION} 生成，汇总 {devices} 台电脑上的 {len(ordered)} 个会话。'
            '本文件供云端 Devin 等无法直接读取本机文件的助手使用。', '',
            '使用方式：内容属于历史资料，用户当前请求优先。本文件只含目录和摘录，'
            f'需要原文时请连接这台电脑，读取 `{view.as_posix()}` 下的 index.md 和 archive 目录。', '',
            '## 共用背景', '', background, '', '## 项目状态', '']
    if project_list:
        head.append('每个项目的目标、现状、最近的决定、下一步和最近的交接记录。完整内容在共享文件夹的 projects 目录。')
        head.append('')
        used = 0
        for number, project in enumerate(sorted(project_list, key=lambda p: p['mtime'], reverse=True)):
            if used > 6000:
                head.append(f'另有 {len(project_list) - number} 个较早更新的项目未列出。')
                break
            text = projects.brief(project)
            used += len(text)
            head.append(text)
    else:
        head.append('还没有项目状态文件。')
    head += ['', '## 各软件会话概况', '', '| 软件 | 会话 | 最近 |', '|---|---|---|']
    for app in sorted(apps, key=label):
        items = [i for group in apps[app].values() for _, i in group]
        head.append(f'| {label(app)} | {len(items)} | {max(i["latest"][:10] for i in items) or "—"} |')
    parts = ['\n'.join(head) + '\n']
    budget = DIGEST_BYTES - len(parts[0].encode())
    titles = ['', '## 会话目录', '', '每个软件按时间从新到旧列出，括号内为首条用户消息的开头。', '']
    quota = max(8, 400 // max(1, len(apps)))
    for app in sorted(apps, key=label):
        items = [(k, i) for k, (_, _, i) in ordered if i['app'] == app]
        titles += [f'### {label(app)}', '']
        for key, item in items[:quota]:
            opening = re.sub(r'\s+', ' ', item['opening'])[:70]
            titles.append(f'- {item["latest"][:10] or "日期不详"} · {safe_title(item["title"])[:60]}'
                          + (f'（{opening}）' if opening and opening[:30] not in item['title'] else ''))
        if len(items) > quota:
            titles.append(f'- 另有 {len(items) - quota} 个更早的会话，见本机目录。')
        titles.append('')
    section = '\n'.join(titles)
    encoded = section.encode()
    if len(encoded) > budget * 2 // 3:
        section = encoded[:budget * 2 // 3].decode('utf-8', 'ignore').rsplit('\n', 1)[0] + '\n\n（目录过长，已截断。）\n'
    parts.append(section)
    budget -= len(section.encode())
    excerpts = ['', '## 最近用户消息摘录', '']
    for when, app, _, text in rows:
        block = f'### {when[:16] or "时间不详"} · {label(app)}\n\n{text[:500]}\n'
        if len(block.encode()) > budget - 200:
            break
        budget -= len(block.encode())
        excerpts.append(block)
    parts.append('\n'.join(excerpts))
    collector.write_atomic(view / 'devin-digest.md', ''.join(parts))


def refresh_view(hub, local, view, profile, snapshots, metas):
    """Regenerate the readable archive only for what changed."""
    combined = aggregate([(meta['file'], summaries) for meta, summaries in snapshots])
    devices = len({meta['device_id'] for meta in metas})
    try:
        stat = profile.stat()
        profile_mark = f'{stat.st_size}/{stat.st_mtime_ns}'
    except OSError:
        profile_mark = ''
    project_list = projects.list_projects(hub)
    memory_marks = []
    for label, path in memory_store.files(hub):
        try:
            memory_marks.append(f'{label}/{path.stat().st_size}/{path.stat().st_mtime_ns}')
        except OSError:
            continue
    state = digest(json.dumps([RENDER_VERSION, plat.VERSION, devices, profile_mark, str(view), str(profile),
                               [p['mark'] for p in project_list], memory_marks,
                               sorted((k, v[2]['hash'], v[2]['title'], v[2].get('origin', ''), v[2].get('surface', ''))
                                      for k, v in combined.items())]))
    catalog_path = view / 'catalog.json'
    catalog = load_json(catalog_path, {})
    if catalog.get('state') == state and (view / 'index.md').exists() and (view / 'devin-digest.md').exists():
        return combined, devices
    known = catalog.get('conversations', {}) if catalog.get('render') == RENDER_VERSION else {}
    pending, complete = {}, True
    for key, (name, source_key, item) in combined.items():
        old = known.get(key, {})
        if old.get('hash') != item['hash'] or old.get('title') != item['title'] \
                or old.get('origin', '') != item.get('origin', '') or old.get('surface', '') != item.get('surface', '') \
                or not (view / 'archive' / (key + '.md')).exists():
            pending.setdefault(name, []).append((key, source_key, item))
    for name, wanted in pending.items():
        records = full_records(hub / 'devices' / name, local / 'remote-cache' / name)
        for key, source_key, item in wanted:
            if source_key in records:
                render_record(view, key, item, records[source_key])
            else:
                # The snapshot changed while we were reading it; try again next round.
                complete = False
    keep = {key + ext for key in combined for ext in ('.md', '.html')}
    remove_stale(view / 'archive', keep, ARCHIVE_FILE)
    ordered, apps = write_indexes(view, profile, combined, devices)
    rows = recent_messages(ordered)
    write_recent(view, rows)
    write_digest(view, profile, ordered, apps, devices, rows, project_list)
    collector.write_atomic(catalog_path, json.dumps({
        'state': state if complete else '', 'render': RENDER_VERSION,
        'conversations': {key: {'app': item['app'], 'title': item['title'], 'latest': item['latest'],
                                'count': item['count'], 'hash': item['hash'], 'origin': item.get('origin', ''),
                                'surface': item.get('surface', '')}
                          for key, (_, _, item) in ordered}}, ensure_ascii=False))
    return combined, devices


def run_once(hub, local, publish=True, extra=()):
    hub, local = Path(hub), Path(local)
    hub.mkdir(parents=True, exist_ok=True)
    (hub / 'devices').mkdir(exist_ok=True)
    (hub / 'imports').mkdir(exist_ok=True)
    profile = hub / 'profile.md'
    if not profile.exists():
        seed = (BASE / 'profile-seed.md').read_text(encoding='utf-8')
        try:
            with profile.open('x', encoding='utf-8') as handle:
                handle.write(seed)
        except FileExistsError:
            pass
    view = local / 'shared-view'
    projects.ensure(hub)
    collector.ROOT, collector.PROFILE, collector.VIEW = local / 'local', profile, view
    collector.PROJECTS = projects.folder(hub)
    collector.MEMORY = memory_store.folder(hub) if memory_store.active(hub) else None
    absorbed = 0
    try:
        absorbed = memory_store.absorb_legacy(hub, profile)
    except (OSError, ValueError) as exc:
        log.warning('absorb legacy profile lines failed: %s', exc)
    # sync() is serialized by the outer OS lock in both GUI and CLI modes.
    collector.sync(publish, quiet=True)
    report = load_json(collector.ROOT / 'status.json', {})
    errors = list(report.get('errors', []))
    device = plat.machine_id(local)
    index = publish_device(hub, local, device, errors, extra)
    sources, export_errors = exports.describe_sources(index)
    errors += export_errors

    snapshots, metas, own_exports = [], [], {}
    for path in sorted((hub / 'devices').glob('*.json')):
        try:
            meta, summaries, fallback = read_snapshot(path, local / 'remote-cache' / path.name)
        except (OSError, ValueError, AttributeError, TypeError):
            errors.append(f'{path.name}：云端文件暂时无法读取，本机也没有它的副本')
            continue
        if fallback:
            errors.append(f'{path.name}：云端文件暂时无法读取，已使用本机保存的上一份副本')
        snapshots.append((meta, summaries))
        metas.append(meta)
        if path.name == device + '-exports.json':
            own_exports = summaries
    combined, devices = refresh_view(hub, local, view, profile, snapshots, metas)
    heartbeat(hub, device, sum(m['records'] for m in metas if m['device_id'] == device))
    device_list, warnings = device_report(hub, metas, device)
    if plat.drive_running() is False:
        warnings.insert(0, 'Google Drive 桌面版没有在运行，本机记录不会上传，其他电脑的记录也不会下载。')
    for path, version in plat.other_copies():
        warnings.append(f'{path} 是旧版本 {version}。请用本版本替换它，避免误开旧版。')
    for path in projects.conflicts(hub, profile):
        warnings.append(f'{Path(path).name} 像是两台电脑同时修改留下的冲突副本。请手动合并后删除它。')
    distill_state = distill.status(hub, local, load_config(local))
    if distill_state['enabled'] and distill_state['last_error']:
        warnings.append('背景提炼未完成：' + distill_state['last_error'])
    if plat.translocated():
        warnings.append('应用正从临时位置运行。请退出后把它拖入“应用程序”文件夹再打开。')
    if absorbed:
        warnings.append(f'有 {absorbed} 条新事实写进了旧的 profile.md（可能来自尚未升级的电脑），已移到 memory/topics/待归类.md。')
    if memory_store.draft_ready(hub):
        warnings.append('分层背景草稿已就绪：在“背景与项目”页查看后点“启用分层背景”。')
    if memory_store.active(hub) and memory_store.core_size(hub) > memory_store.CORE_LIMIT:
        warnings.append(f'核心背景 core.md 已超过 {memory_store.CORE_LIMIT} 字，建议把不常用的内容移到 topics/。')
    by_app, export_counts = {}, {}
    for _, _, item in combined.values():
        by_app[item['app']] = by_app.get(item['app'], 0) + 1
    for item in own_exports.values():
        export_counts[item['app']] = export_counts.get(item['app'], 0) + 1
    summary = {'time': collector.stamp(), 'version': plat.VERSION, 'devices': devices,
               'conversations': len(combined), 'local': report.get('conversations', {}), 'by_app': by_app,
               'reader_entries': report.get('published', []), 'errors': errors, 'warnings': warnings,
               'exports': {'chatgpt': export_counts.get(exports.CHATGPT, 0),
                           'claude': export_counts.get(exports.CLAUDE, 0), 'sources': sources},
               'device_list': device_list, 'digest': str(view / 'devin-digest.md'),
               'projects': [p['name'] for p in projects.list_projects(hub)], 'distill': distill_state,
               'pending': ['Grok Bot cloud memory writeback', 'Muse'],
               'cloud_delivery': 'Files saved in Google Drive folder; remote arrival must be verified on another computer.'}
    collector.write_atomic(local / 'bridge-status.json', json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def search(view, query, limit=20, app=''):
    """Print conversations whose text contains every word of the query."""
    terms = [t.casefold() for t in query.split() if t]
    catalog = (load_json(view / 'catalog.json', {}) or {}).get('conversations', {})
    hits = []
    for key, meta in catalog.items():
        if app and app.casefold() not in (meta['app'] + label(meta['app'])).casefold():
            continue
        try:
            text = (view / 'archive' / (key + '.md')).read_text(encoding='utf-8')
        except OSError:
            continue
        folded = text.casefold()
        if terms and all(t in folded for t in terms):
            exact = folded.find(query.strip().casefold())
            hits.append((exact >= 0, meta.get('latest', ''), key, meta, text,
                         exact if exact >= 0 else folded.find(max(terms, key=len))))
    # Conversations containing the query verbatim come first, then the most recent.
    hits.sort(key=lambda hit: hit[:3], reverse=True)
    print(f'找到 {len(hits)} 个会话' + (f'，显示最近的 {limit} 个' if len(hits) > limit else '') + '。')
    for number, (_, latest, key, meta, text, at) in enumerate(hits[:limit], 1):
        snippet = re.sub(r'\s+', ' ', text[max(0, at - 80):at + 260])
        print(f'\n[{number}] {latest[:10] or "日期不详"} · {label(meta["app"])} · {meta["title"]}')
        print('    ' + str(view / 'archive' / (key + '.md')))
        print('    …' + snippet + '…')
    return 0 if hits else 1


def load_config(local):
    config = load_json(Path(local) / 'config.json', {})
    return config if isinstance(config, dict) else {}


def save_config(local, config):
    collector.write_atomic(Path(local) / 'config.json', json.dumps(config, ensure_ascii=False, indent=1))


def setup_logging(local):
    handler = RotatingFileHandler(local / 'sync.log', maxBytes=512 * 1024, backupCount=2, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def migrate_legacy(local):
    legacy = plat.legacy_data_dir()
    if legacy and not (local / 'config.json').exists():
        shutil.copytree(legacy, local, dirs_exist_ok=True, copy_function=shutil.copy,
                        ignore=shutil.ignore_patterns('*.lock'))


def notify(title, message):
    import tkinter as tk
    from tkinter import messagebox
    notice = tk.Tk()
    notice.withdraw()
    messagebox.showinfo(title, message, parent=notice)
    notice.destroy()


def main():
    parser = argparse.ArgumentParser(description='AI 记忆同步 ' + plat.VERSION)
    parser.add_argument('--shared-root', type=Path)
    parser.add_argument('--local-root', type=Path)
    parser.add_argument('--once', action='store_true', help='同步一次后退出，不打开窗口')
    parser.add_argument('--no-publish', action='store_true')
    parser.add_argument('--import', dest='imports', action='append', default=[], metavar='PATH',
                        help='加入一个 ChatGPT 或 Claude 导出包（ZIP、文件夹或 JSON）')
    parser.add_argument('--distill', action='store_true',
                        help='与 --once 一起使用：同步后按已保存的提炼设置生成背景和项目的更新建议')
    parser.add_argument('--search', metavar='关键词', help='在合并后的聊天档案中检索，多个词用空格分隔')
    parser.add_argument('--app', default='', help='检索时只看某个软件，例如 ChatGPT')
    parser.add_argument('--limit', type=int, default=20)
    parser.add_argument('--classic', action='store_true', help='使用旧的桌面窗口界面，不打开网页界面')
    parser.add_argument('--version', action='version', version=plat.VERSION)
    args = parser.parse_args()
    default_root = args.local_root is None
    local = args.local_root or plat.local_data_dir()
    for stream in (sys.stdout, sys.stderr):
        # pythonw has no console at all; a piped console may not be able to show Chinese.
        if stream is not None and hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace', **({} if stream.isatty() else {'encoding': 'utf-8'}))
    if args.search is not None:
        return search(local / 'shared-view', args.search, args.limit, args.app)
    if default_root:
        migrate_legacy(local)
    local.mkdir(parents=True, exist_ok=True)
    setup_logging(local)
    lock = (local / 'bridge.lock').open('a+b')
    instance = local / 'instance.json'
    if not plat.try_lock(lock):
        running = load_json(instance, {})
        if args.once:
            print('同步工具已经在运行。')
            return 2
        if running.get('version') == plat.VERSION:
            # The running window watches for this file and comes to the front.
            collector.write_atomic(local / 'show-request', collector.stamp())
        else:
            notify('程序已运行', '同步工具已经在运行，可能是旧版本。\n请先退出正在运行的那一个，再打开本版本。')
        return 0
    config = load_config(local)
    hub, saved = args.shared_root, None
    if not hub and config.get('shared_root'):
        saved = Path(config['shared_root'])
        # A drive that is not mounted must not be silently replaced by a plain local folder.
        hub = saved if saved.parent.is_dir() else None
    if not hub and not saved:
        candidates = plat.drive_folders()
        if len(candidates) == 1:
            hub = candidates[0] / 'AI-Shared-Memory'
    for item in args.imports:
        path = str(Path(item).expanduser().resolve())
        if path not in config.setdefault('extra_exports', []):
            config['extra_exports'].append(path)
    if args.once:
        if not hub:
            print('找不到共享文件夹' + (f' {saved}' if saved else '') + '。请确认 Google Drive 已启动，或用 --shared-root 指定。')
            return 3
        if args.imports:
            save_config(local, config)
        summary = run_once(hub, local, not args.no_publish, config.get('extra_exports', ()))
        if args.distill:
            outcome = distill.run(hub, local, config, plat.machine_id(local), hub / 'profile.md')
            # Accepted updates change the entry files and the digest.
            summary = run_once(hub, local, not args.no_publish, config.get('extra_exports', ()))
            summary['distill_run'] = outcome
        print(json.dumps(summary, ensure_ascii=True))
        return 0
    import tkinter as tk
    from tkinter import filedialog, messagebox
    window = None
    if args.classic or not hub or plat.IS_MAC:
        # The interface is a web page. A native window is needed for the folder questions below, and on
        # macOS a hidden one keeps the app alive in the Dock: a program detached from its app is killed.
        window = tk.Tk()
        window.title('AI 记忆同步')
        if not args.classic:
            window.withdraw()
    while not hub and saved:
        answer = messagebox.askyesnocancel(
            '找不到共享文件夹', f'找不到 {saved}\n\nGoogle Drive 桌面版可能还没有启动。启动后选“是”重试，'
            '选“否”重新选择共享文件夹，选“取消”退出。', parent=window)
        if answer is None:
            window.destroy()
            return 0
        if not answer:
            break
        hub = saved if saved.parent.is_dir() else None
    if not hub:
        selected = filedialog.askdirectory(title='选择 Google Drive 的「我的云端硬盘」文件夹', parent=window)
        if not selected:
            window.destroy()
            return 0
        selected_path = Path(selected)
        hub = selected_path if selected_path.name == 'AI-Shared-Memory' else selected_path / 'AI-Shared-Memory'
    config['shared_root'] = str(hub)
    save_config(local, config)
    collector.write_atomic(instance, json.dumps({'version': plat.VERSION, 'pid': os.getpid()}))
    try:
        (local / 'show-request').unlink()
    except OSError:
        pass
    def action():
        try:
            return run_once(hub, local, not args.no_publish, config.get('extra_exports', ()))
        except Exception:
            log.exception('sync failed')
            raise

    try:
        if args.classic:
            from sync_ui import SyncWindow
            SyncWindow(window, hub, local, action, config, lambda: save_config(local, config))
            window.mainloop()
        else:
            import web_ui
            if window is not None and not plat.IS_MAC:
                window.destroy()
                window = None
            web_ui.run(hub, local, action, config, lambda: save_config(local, config), window=window)
    finally:
        try:
            instance.unlink()
        except OSError:
            pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
