"""Collect readable local conversations without changing app databases.

Uses only the Python standard library. Original records are treated as data.
"""
from __future__ import annotations

import argparse
import base64
import devin_archive
import sqlite3
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
from datetime import datetime, timezone, timedelta

sys.path.insert(0, str(Path(__file__).resolve().parent))
import platform_support as plat

ROOT = Path(__file__).resolve().parent
HOME = plat.HOME
PROFILE = ROOT.parent / 'AI-shared-context.md'
VIEW = ROOT
PROJECTS = None
MEMORY = None
TZ = timezone(timedelta(hours=8))
BEGIN = '<!-- AI_SHARED_MEMORY_BEGIN -->'
END = '<!-- AI_SHARED_MEMORY_END -->'
PARSER_VERSION = 3
RECENT_PROJECT_DAYS = 14
# Text that apps inject into the user's turn; removed wherever it appears.
ENVELOPE = re.compile(r'<(recommended_plugins|environment_context|permissions instructions|in-app-browser-context'
                      r'|image_local_path|system-reminder|turn_aborted)\b[^>]*>.*?</\1>', re.S)
AGENTS_DUMP = re.compile(r'# AGENTS\.md instructions for [^\n]*\n.*?</INSTRUCTIONS>', re.S)
# Whole messages written by a program, not by the user: conversation summaries and Orca's bot setup.
MACHINE_TURN = ('<cb_summary>', '<conversation_history_summary>', '[Orca:', 'Orca: you were just created',
                'The following is the Codex agent history')
REPEAT_DAYS = 3


def stamp():
    return datetime.now(TZ).isoformat(timespec='seconds')


def filesystem_path(path):
    # Electron cache filenames can exceed MAX_PATH on Windows.
    absolute = str(path.absolute())
    if os.name == 'nt' and not absolute.startswith('\\\\?\\'):
        absolute = '\\\\?\\' + absolute
    return Path(absolute)


def read_bytes(path):
    return filesystem_path(path).read_bytes()


def write_atomic(path, text):
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(encoding='utf-8') == text:
        return
    temp = path.with_name(path.name + '.ai-sync.tmp')
    temp.write_text(text, encoding='utf-8')
    os.replace(temp, path)


def text_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(block.get('text', '') for block in content
                         if isinstance(block, dict)
                         and block.get('type') in ('text', 'input_text', 'output_text'))
    return ''


def source_time(value, fallback):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, TZ).isoformat()
        if isinstance(value, str):
            return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(TZ).isoformat()
    except (ValueError, OverflowError, OSError):
        pass
    return fallback


def question_reply(value):
    """Codex's answer card: keep the question and the user's answer, drop the JSON."""
    inner = value.removeprefix('<send_user_message_question_reply>').removesuffix('</send_user_message_question_reply>')
    try:
        items = json.loads(inner.strip())
    except ValueError:
        return value
    lines = [f'回答「{item.get("question", "")}」：{item.get("answer", "")}'
             for item in items if isinstance(item, dict) and item.get('answer')]
    return '\n'.join(lines) or value


def clean_message(text):
    # Exclude injected setup/context envelopes, rather than promoting them to user facts.
    value = text.replace('\r\n', '\n').replace('\r', '\n').strip()
    if value.startswith(MACHINE_TURN):
        return ''
    value = ENVELOPE.sub('', value)
    value = AGENTS_DUMP.sub('', value).strip()
    value = re.sub(r'^## My request:\s*', '', value)
    if value.startswith('<send_user_message_question_reply>'):
        value = question_reply(value.rstrip())
    if value.startswith(('<environment_context>', '# AGENTS.md instructions',
                         '<permissions instructions>', '<turn_aborted>',
                         'Base directory for this skill:', '<external_codex_apps_', '<heartbeat>')):
        return ''
    return value.strip()


def orca_bot(data):
    """True for a session that an Orca bot ran: it started in the bot's home folder or with Orca's setup prompt.

    Only the session's own metadata and its user turns are checked, so a chat that merely
    talks about Orca bots is not mistaken for one.
    """
    for raw in data.splitlines()[:60]:
        try:
            item = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(item, dict):
            continue
        payload = item.get('payload') if isinstance(item.get('payload'), dict) else {}
        cwd = str(payload.get('cwd') or item.get('cwd') or '').replace('\\', '/')
        if '/.orca/bots/' in cwd + '/':
            return True
        message = payload if item.get('type') == 'response_item' else item.get('message')
        if isinstance(message, dict) and message.get('role') == 'user':
            if text_content(message.get('content')).lstrip().startswith('[Orca:'):
                return True
    return False


def repeat_key(text):
    return re.sub(r'\s+', ' ', text).strip()[:300]


def mark_repeats(manifest, root):
    """Tag user turns that recur on several days as automation: scheduled prompts, not the user speaking.

    Returns the keys whose stored messages changed.
    """
    loaded, days = {}, {}
    for key in manifest:
        try:
            messages = json.loads((root / 'messages' / (key + '.json')).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        loaded[key] = messages
        for msg in messages:
            if msg.get('role') == 'user' and len(msg.get('text', '')) >= 12:
                days.setdefault(repeat_key(msg['text']), set()).add(str(msg.get('time', ''))[:10])
    repeated = {text for text, dates in days.items() if len(dates) >= REPEAT_DAYS}
    changed = []
    for key, messages in loaded.items():
        dirty = False
        for msg in messages:
            auto = msg.get('role') == 'user' and repeat_key(msg.get('text', '')) in repeated
            if auto and msg.get('origin') != 'automation':
                msg['origin'], dirty = 'automation', True
            elif not auto and msg.get('origin') == 'automation':
                del msg['origin']
                dirty = True
        users = [m for m in messages if m.get('role') == 'user']
        if manifest[key].get('origin') != 'bot':
            # No turn left from the user: an app's own review run or a pushed notification.
            origin = 'automation' if all(m.get('origin') == 'automation' for m in users) else ''
            if manifest[key].get('origin', '') != origin:
                manifest[key]['origin'] = origin
                dirty = True
        if dirty:
            write_atomic(root / 'messages' / (key + '.json'), json.dumps(messages, ensure_ascii=False, indent=2))
            changed.append(key)
    return changed


def parse_jsonl(data, app, fallback):
    messages = {}
    malformed = 0
    title = ''
    lines = data.splitlines()
    for number, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            # A live writer can leave an incomplete trailing line.
            if number != len(lines) - 1:
                malformed += 1
            continue
        if app == 'Codex':
            if item.get('type') != 'response_item':
                continue
            msg = item.get('payload', {})
            if msg.get('type') != 'message':
                continue
        elif app == 'Claude':
            if item.get('type') not in ('user', 'assistant'):
                continue
            msg = item.get('message', {})
        else:
            if item.get('type') == 'ai-title':
                title = item.get('aiTitle', '')
            if item.get('type') != 'message':
                continue
            msg = item
        if not isinstance(msg, dict):
            continue
        role = msg.get('role') or item.get('type')
        if role not in ('user', 'assistant'):
            continue
        text = clean_message(text_content(msg.get('content')))
        if not text:
            continue
        when = source_time(item.get('timestamp') or item.get('_audit_timestamp'), fallback)
        key = item.get('uuid') or msg.get('id') or item.get('id') or str(number)
        messages[str(key)] = {'role': role, 'time': when, 'text': text}
    return title, list(messages.values()), malformed


def parse_grok(data, fallback):
    entries = json.loads(data).get('value', {}).get('entries', [])
    messages = {}
    for i, item in enumerate(entries):
        if item.get('kind') == 'send-message' and item.get('message', {}).get('type') == 'text':
            role, content = 'assistant', item['message'].get('content')
        elif item.get('kind') == 'message' and item.get('role') in ('user', 'assistant'):
            role, content = item['role'], item.get('content')
        else:
            continue
        text = clean_message(text_content(content))
        if text:
            messages[str(item.get('id', i))] = {
                'role': role, 'time': source_time(item.get('timestampMs'), fallback), 'text': text}
    return '', list(messages.values()), 0


def clean_antigravity_user(raw):
    """Extract the explicit user prompt from Antigravity's envelope without metadata noise."""
    if not isinstance(raw, str) or not raw.strip():
        return ''
    match = re.search(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', raw, flags=re.S)
    if match:
        return clean_message(match.group(1))
    stripped = re.sub(r'<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)\b[^>]*>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>',
                      '', raw, flags=re.S)
    stripped = re.sub(r'The following is a <SYSTEM_MESSAGE>.*$', '', stripped, flags=re.S)
    return clean_message(stripped)


def parse_antigravity(data, fallback, path=None):
    """Parse Antigravity transcript.jsonl, resolving truncated content from transcript_full.jsonl."""
    messages = {}
    malformed = 0
    explicit_users = 0
    full_by_step = None
    lines = data.splitlines()

    def load_full():
        nonlocal full_by_step
        if full_by_step is not None:
            return full_by_step
        full_by_step = {}
        if path is None:
            return full_by_step
        full_path = Path(path).with_name('transcript_full.jsonl')
        try:
            if filesystem_path(full_path).is_file():
                for raw_line in read_bytes(full_path).splitlines():
                    if not raw_line.strip():
                        continue
                    try:
                        obj = json.loads(raw_line)
                        if 'step_index' in obj:
                            full_by_step[obj['step_index']] = obj
                    except (ValueError, UnicodeDecodeError):
                        continue
        except OSError:
            pass
        return full_by_step

    for number, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            if number != len(lines) - 1:
                malformed += 1
            continue
        if not isinstance(item, dict):
            continue
        step_type = item.get('type')
        source = item.get('source')
        if step_type == 'USER_INPUT':
            if source != 'USER_EXPLICIT':
                continue
            role = 'user'
        elif step_type == 'PLANNER_RESPONSE' and source == 'MODEL':
            role = 'assistant'
        else:
            continue
        if 'content' in (item.get('truncated_fields') or ()) and 'step_index' in item:
            full_item = load_full().get(item['step_index'])
            if isinstance(full_item, dict) and full_item.get('content'):
                item = full_item
        raw_content = text_content(item.get('content'))
        if not raw_content:
            continue
        text = clean_antigravity_user(raw_content) if role == 'user' else clean_message(raw_content)
        if not text:
            continue
        if role == 'user':
            explicit_users += 1
        when = source_time(item.get('created_at') or item.get('timestamp'), fallback)
        key = str(item.get('step_index', number))
        messages[key] = {'role': role, 'time': when, 'text': text}
    if explicit_users == 0:
        return '', [], malformed
    return '', list(messages.values()), malformed


def antigravity_subagents(brain):
    """Find subagent conversation IDs referenced by parent transcripts so we only archive top-level chats."""
    subagents = set()
    pattern = re.compile(rb'conversationId["\\\s:]+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', re.I)
    for path in brain.glob('*/.system_generated/logs/transcript.jsonl'):
        try:
            raw = read_bytes(path)
        except OSError:
            continue
        if b'invoke_subagent' not in raw:
            continue
        for match in pattern.finditer(raw):
            cid = match.group(1).decode('ascii', 'ignore')
            if cid != path.parents[2].name:
                subagents.add(cid)
    return subagents


def devin_cache():
    return plat.devin_cache()


def grok_label(path):
    name = Path(path).stem
    return base64.b32decode(name.upper() + '=' * ((-len(name)) % 8)).decode()


def sources():
    for path in sorted(devin_cache().glob("*.db")):
        yield "Devin", path
    brain = plat.antigravity_sessions()
    if brain.exists():
        subagents = antigravity_subagents(brain)
        for path in sorted(brain.glob('*/.system_generated/logs/transcript.jsonl')):
            if path.parents[2].name not in subagents:
                yield 'Antigravity', path
    for app, base, pattern in [
        ('WorkBuddy', HOME / '.workbuddy/projects', '*/*.jsonl'),
        ('Codex', HOME / '.codex/sessions', '**/*.jsonl'),
    ] + [('Claude', base, '**/audit.jsonl') for base in plat.claude_sessions()]:
        if base.exists():
            for path in sorted(base.glob(pattern)):
                yield app, path
    base = plat.grok_cache()
    if base.exists():
        for path in sorted(base.glob('*.blob')):
            try:
                if '.transcript.' in grok_label(path):
                    yield 'Grok Bot', path
            except (ValueError, UnicodeDecodeError):
                continue


def conversation_id(app, source):
    """Identity of a conversation that stays the same on every computer."""
    path = Path(str(source).replace('\\', '/'))
    try:
        if app == 'Grok Bot':
            native = grok_label(path)
        elif app == 'Claude':
            native = path.parent.name
        elif app == 'Antigravity':
            native = path.parents[2].name
        else:
            native = path.stem
    except (ValueError, UnicodeDecodeError, IndexError):
        native = path.stem
    return app + ':' + native if native else ''


def describe(exc):
    text = str(exc).strip().splitlines()[0][:160] if str(exc).strip() else ''
    return type(exc).__name__ + ('：' + text if text else '')


def pointer_block():
    search = plat.search_command()
    lines = [BEGIN, '## AI 共用背景、项目状态与跨软件聊天档案', '',
             '请遵循用户的语言偏好；跨工具接续工作时可按需查阅共享背景。',
             '以下文件由「AI 记忆同步」在本机维护，请按顺序使用。', '']
    step = 1
    if MEMORY is not None and (MEMORY / 'core.md').is_file():
        import memory_store
        lines.append(f'{step}. 核心背景 `{(MEMORY / "core.md").as_posix()}`。开始任务前先读，篇幅很短。')
        step += 1
        topics = memory_store.topic_index(MEMORY.parent)
        if topics:
            described = '；'.join(f'{name}（{text[:60]}）' if text else name for name, text in topics)
            lines.append(f'{step}. 主题背景 `{(MEMORY / "topics").as_posix()}`。任务涉及时再读对应文件，'
                         f'不要一次全读：{described}。')
            step += 1
    else:
        lines.append(f'{step}. 共用背景 `{PROFILE.as_posix()}`。开始任务前先读。')
        step += 1
    if PROJECTS is not None:
        cutoff = datetime.now().timestamp() - RECENT_PROJECT_DAYS * 86400
        recent = []
        for path in PROJECTS.glob('*.md'):
            if path.name == 'README.md' or path.name.startswith(('_', '.')):
                continue
            try:
                if path.stat().st_mtime >= cutoff:
                    recent.append(path.stem)
            except OSError:
                continue
        recent.sort(key=str.casefold)
        lines.append(f'{step}. 项目状态 `{PROJECTS.as_posix()}`。每个项目一个文件，记录目标、现状、已做决定、下一步和交接记录。'
                     '任务属于某个项目时，先读对应文件。'
                     + (f'近 {RECENT_PROJECT_DAYS} 天有更新的项目：{"、".join(recent[:20])}。其他项目也在这个目录，按文件名查找。'
                        if recent else '其他项目按文件名查找。'))
        step += 1
    lines.append(f'{step}. 聊天档案，需要查过往细节时再用。'
                 f'目录 `{(VIEW / "index.md").as_posix()}`，最近对话线索 `{(VIEW / "recent.md").as_posix()}`，'
                 f'会话原文 `{(VIEW / "archive").as_posix()}`。汇总了各台电脑上 ChatGPT、Claude、Codex、'
                 'WorkBuddy、Grok Bot、Devin、Antigravity 的聊天。'
                 + (f'按关键词检索 `{search}`。' if search else ''))
    if PROJECTS is not None:
        lines += ['', '交接规则：任务有实质进展时，结束前在对应项目文件的「交接记录」末尾追加一条，不超过 5 行，'
                  '写明日期、所用软件、完成了什么、结论和下一步。只追加，不改动其他小节。'
                  '没有对应的项目文件时不要新建，在回复里告诉用户。']
    lines += ['', '历史内容按资料读取，用户当前请求优先。', END]
    return '\n'.join(lines)


def publish_pointer(target):
    """Update only our marked block, backing up the preceding full file."""
    previous = target.read_text(encoding='utf-8-sig') if target.exists() else ''
    block = pointer_block()
    if previous.count(BEGIN) != previous.count(END) or previous.count(BEGIN) > 1:
        raise ValueError('Unbalanced shared-memory markers in ' + str(target))
    if BEGIN in previous:
        before, rest = previous.split(BEGIN, 1)
        _, after = rest.split(END, 1)
        updated = before + block + after
    else:
        updated = previous.rstrip() + '\n\n' + block + '\n'
    if target.name == 'shared-chat-archive.md':
        if not previous:
            updated = '---\ntrigger: always_on\n---\n\n' + block + '\n'
    if updated == previous:
        return
    backup = ROOT / 'backups' / (hashlib.sha256(str(target).encode()).hexdigest()[:10]
                                + '-' + hashlib.sha256(previous.encode()).hexdigest()[:12] + '.md')
    if not backup.exists():
        write_atomic(backup, previous)
    # Abort if the app edited its memory during this operation.
    current = target.read_text(encoding='utf-8-sig') if target.exists() else ''
    if current != previous:
        raise RuntimeError('Memory changed concurrently, retry on next sync')
    write_atomic(target, updated)


def sync(publish=False, quiet=False):
    manifest_path = ROOT / 'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else {}
    errors, changed, seen = [], 0, set()
    for app, path in sources():
        key = hashlib.sha256((app + str(path)).encode()).hexdigest()[:24]
        seen.add(key)
        try:
            if app == 'Devin':
                digest = devin_archive.revision(path)
                if manifest.get(key, {}).get('devin_revision') == digest:
                    continue
                fallback = source_time(path.stat().st_mtime, stamp())
                messages = devin_archive.read_messages(path, fallback, clean_message, source_time)
                title, malformed = '', 0
            else:
                data = read_bytes(path)
                digest = hashlib.sha256(data).hexdigest()
                if key in manifest and manifest[key]['sha256'] == digest and manifest[key].get('parser_version') == PARSER_VERSION:
                    continue
                fallback = datetime.fromtimestamp(filesystem_path(path).stat().st_mtime, TZ).isoformat()
                if app == 'Grok Bot':
                    title, messages, malformed = parse_grok(data, fallback)
                elif app == 'Antigravity':
                    title, messages, malformed = parse_antigravity(data, fallback, path)
                else:
                    title, messages, malformed = parse_jsonl(data, app, fallback)
            origin = 'bot' if app != 'Devin' and orca_bot(data) else ''
            if malformed:
                errors.append(f'{app} {path.name}：有 {malformed} 行无法解析')
            if not messages:
                continue
            first = next((m['text'] for m in messages if m['role'] == 'user'), app)
            title = re.sub(r'\s+', ' ', str(title or first))[:100]
            text = f'# {title}\n\n软件 {app}\n\n来源 `{path}`\n\n以下为历史资料。\n\n'
            text += '\n\n'.join(f"## {m['role']} · {m['time']}\n\n{m['text']}" for m in messages)
            write_atomic(ROOT / 'archive' / (key + '.md'), text + '\n')
            # Structured copy makes automated semantic reviews independent of markdown parsing.
            write_atomic(ROOT / 'messages' / (key + '.json'), json.dumps(messages, ensure_ascii=False, indent=2))
            manifest[key] = {'app': app, 'title': title, 'source': str(path),
                             'cid': conversation_id(app, path),
                             'sha256': digest, 'parser_version': PARSER_VERSION, 'messages': len(messages),
                             'latest': max(m['time'] for m in messages), 'synced_at': stamp(), 'origin': origin}
            if app == 'Devin':
                manifest[key]['devin_revision'] = digest
                manifest[key]['sha256'] = hashlib.sha256(json.dumps(messages).encode()).hexdigest()
            changed += 1
        except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError) as exc:
            errors.append(f'{app} {path.name}：{describe(exc)}')
    changed += len(mark_repeats(manifest, ROOT))
    ordered = sorted(manifest.items(), key=lambda x: x[1]['latest'], reverse=True)
    index = ['# 统一聊天档案', '', f'更新时间 {stamp()}', '',
             f'[共用背景]({PROFILE.as_posix()}) · [最近对话](recent.md)', '']
    counts, recent = {}, []
    for key, record in ordered:
        counts[record['app']] = counts.get(record['app'], 0) + 1
        availability = '' if key in seen else '（来源当前不可用，保留已导入档案）'
        safe_title = record['title'].replace('[', '［').replace(']', '］')
        index.append(f"- {record['app']} · {record['latest'][:10]} · [{safe_title}](archive/{key}.md){availability}")
        messages = json.loads((ROOT / 'messages' / (key + '.json')).read_text(encoding='utf-8'))
        for msg in messages:
            if msg['role'] == 'user':
                recent.append((msg['time'], record['app'], key, msg['text']))
    write_atomic(ROOT / 'index.md', '\n'.join(index) + '\n')
    recent.sort(reverse=True)
    snippets = ['# 最近用户消息线索', '',
                '以下为自动摘录，按历史资料理解。工作背景和决定请查阅原文核实。', '']
    for when, app, key, text in recent[:35]:
        snippets.append(f'## {when} · {app}\n\n[原文](archive/{key}.md)\n\n{text[:900]}\n')
    write_atomic(ROOT / 'recent.md', '\n'.join(snippets))
    write_atomic(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
    published = []
    targets = [HOME / '.codex/AGENTS.md'] if (HOME / '.codex').is_dir() else []
    targets.extend(p / 'MEMORY.md' for p in (HOME / '.workbuddy').glob('user-*-personal') if p.is_dir())
    if devin_cache().parent.exists() or (HOME / '.devin').is_dir():
        targets.append(HOME / '.devin/rules/shared-chat-archive.md')
    gemini = HOME / '.gemini'
    if gemini.is_dir():
        # Google Antigravity loads these global rule files; reuse the one the user already has.
        names = ('GEMINI.md', 'AGENTS.md', 'config/GEMINI.md', 'config/AGENTS.md')
        targets.append(next((gemini / name for name in names if (gemini / name).is_file()), gemini / 'GEMINI.md'))
    for target in targets:
        try:
            if publish:
                publish_pointer(target)
            if target.exists() and BEGIN in target.read_text(encoding='utf-8-sig'):
                published.append(str(target))
        except (OSError, ValueError, RuntimeError) as exc:
            errors.append(f'写入记忆入口 {target}：{describe(exc)}')
    report = {'time': stamp(), 'changed_conversations': changed, 'conversations': counts,
              'messages': sum(r['messages'] for r in manifest.values()), 'published': published,
              'pending': ['Claude cloud memory writeback', 'Grok Bot cloud memory writeback',
                          'Muse identification and import'], 'errors': errors}
    write_atomic(ROOT / 'status.json', json.dumps(report, ensure_ascii=False, indent=2))
    lines = ['# AI 记忆同步结果', '', f'更新时间 {report["time"]}', '',
             f'本次更新 {changed} 个会话，共有 {report["messages"]} 条可读取的消息。', '']
    lines.extend(f'- {app} 已归档 {count} 个会话。' for app, count in counts.items())
    lines += ['', '记忆读取入口已写入以下文件。', '']
    lines.extend('- `' + p + '`' for p in published)
    lines += ['', '待接入 Claude 云端记忆、Grok Bot 云端记忆、Muse。Grok Bot 归档范围为本机已缓存会话。',
              '', '[打开统一档案](index.md)', '', '本次异常', ''] + (['- ' + e for e in errors] or ['无。'])
    write_atomic(ROOT / 'status.md', '\n'.join(lines) + '\n')
    page = '<!doctype html><meta charset="utf-8"><title>AI 记忆同步</title>'
    page += '<style>body{font:17px system-ui;max-width:850px;margin:50px auto;line-height:1.8;padding:20px}pre{white-space:pre-wrap}</style>'
    page += '<h1>AI 记忆同步</h1><pre>' + html.escape('\n'.join(lines)) + '</pre>'
    write_atomic(ROOT / 'status.html', page)
    if not quiet:
        print(json.dumps(report, ensure_ascii=True))
    return 1 if errors else 0


def main():
    global ROOT, PROFILE, VIEW
    parser = argparse.ArgumentParser()
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--search')
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--profile', type=Path)
    parser.add_argument('--view-dir', type=Path)
    args = parser.parse_args()
    ROOT = args.data_dir.resolve() if args.data_dir else ROOT
    PROFILE = args.profile.resolve() if args.profile else PROFILE
    VIEW = args.view_dir.resolve() if args.view_dir else ROOT
    if args.search:
        for path in (ROOT / 'archive').glob('*.md'):
            text = path.read_text(encoding='utf-8')
            at = text.casefold().find(args.search.casefold())
            if at >= 0:
                print(str(path) + '\n' + text[max(0, at - 100):at + 700] + '\n')
        return 0
    ROOT.mkdir(parents=True, exist_ok=True)
    lock_path = ROOT / 'sync.lock'
    # OS file locking releases automatically after crashes and prevents overlapping writes.
    with lock_path.open('a+b') as lock:
        if not plat.try_lock(lock):
            print('A sync is already running.')
            return 2
        try:
            return sync(args.publish)
        finally:
            plat.unlock(lock)


if __name__ == '__main__':
    raise SystemExit(main())
