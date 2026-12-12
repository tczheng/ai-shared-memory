"""Local web interface: the sync controller and a small HTTP server bound to 127.0.0.1."""
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import logging
import mimetypes
import os
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser

import platform_support as plat
import distill
import projects
import memory_store
import usage as usage_data

log = logging.getLogger('ai-memory-sync')
COOKIE = 'aims'
BODY_LIMIT = 1024 * 1024
IDLE_DISTILL = {
    'tone': 'idle', 'active': False,
    'headline': '点击“立即提炼”可分析范围内的新增对话',
    'subline': '每台电脑提炼过的会话会自动记录快照，其他设备不会重复消耗额度。',
    'percent': 0.0, 'elapsed': '',
}


class Controller:
    """Everything the old desktop window did, without a window."""
    INTERVAL = 60
    PAGE_GRACE = 8
    PAGE_TIMEOUT = 240

    def __init__(self, hub, local, sync_action, config=None, save_config=None, autorun=True):
        self.hub, self.local = Path(hub), Path(local)
        self.sync_action = sync_action
        self.config = config if config is not None else {}
        self.save_config = save_config or (lambda: None)
        self.lock = threading.RLock()
        self.results = queue.Queue()
        self.busy = False
        self.closing = False
        self.closed_at = None
        self.rerun = False
        self.next_due = None
        self.ticks = 0
        self.last_report = None
        self.last_error = None
        self.pending_import = None
        self.import_result = None
        self.badge = ('idle', '准备同步')
        self.notice = {'tone': 'info', 'lines': ['等待首次同步结果。']}
        self.distill_results = queue.Queue()
        self.distill_events = queue.Queue()
        self.distilling = False
        self.distill_started_at = None
        self.distill_state = dict(IDLE_DISTILL)
        self.clients = {}
        self.left_at = None
        self.started = time.monotonic()
        self.open_browser = lambda: None
        self.picking = threading.Lock()
        self._context = (0.0, None)
        self._usage = (0.0, None)
        saved = self.local / 'bridge-status.json'
        if saved.exists():
            try:
                self.render(json.loads(saved.read_text(encoding='utf-8')))
                self.badge = ('idle', '已载入上次结果')
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
        if autorun:
            self.request_sync()

    # ---- sync ----

    def render(self, report):
        self.last_report = report
        errors, warnings = report.get('errors', []), report.get('warnings', [])
        waiting = report.get('distill', {}).get('pending', 0)
        if errors:
            self.badge, tone = ('error', '整理完成 · 存在异常'), 'error'
        elif warnings or waiting:
            self.badge, tone = ('warn', '整理完成 · 有待办提示'), 'warn'
        else:
            self.badge, tone = ('ok', '跨端同步就绪'), 'info'
        notes = list(warnings)
        if waiting:
            notes.insert(0, f'有 {waiting} 条共用背景与项目的更新建议待确认，可在“背景与项目”页处理。')
        if errors:
            notes.append(f'本轮同步发现 {len(errors)} 项异常，请到“详细状态”页查看具体原因。')
        if len(notes) > 2:
            notes = notes[:2] + [f'另有 {len(notes) - 2} 项提示，请到“详细状态”页查看。']
        self.notice = {'tone': tone, 'lines': notes or [
            '所有本机对话（含 Antigravity）与跨设备快照已自动合并，各端通过 Google Drive 保持同步。']}

    def request_sync(self):
        with self.lock:
            if self.closing:
                return False
            if self.busy:
                self.rerun = True
                return False
            self.busy = True
            self.next_due = None
            self.badge = ('busy', '正在读取并合并记录…')
            threading.Thread(target=self.worker, daemon=True).start()
            return True

    def worker(self):
        try:
            self.results.put((self.sync_action(), None))
        except Exception as error:
            self.results.put((None, f'{type(error).__name__}：{error}'))

    def tick(self):
        """One step of the main loop. Returns False when the program should stop."""
        try:
            return self._tick()
        except Exception:
            # One bad round must not take the whole program down.
            log.exception('main loop step failed')
            return not self.closing

    def _tick(self):
        with self.lock:
            self.ticks += 1
            if self.ticks % 5 == 0:
                self.check_show_request()
            try:
                report, error = self.results.get_nowait()
            except queue.Empty:
                pass
            else:
                self.busy = False
                self._context = (0.0, None)
                if error:
                    self.badge = ('error', '本轮同步未完成')
                    self.notice = {'tone': 'error', 'lines': ['将自动重试，也可点击“立即同步”。' + error[:220]]}
                    self.last_error = error
                else:
                    self.last_error = None
                    self.render(report)
                    self.report_import(report)
                    self.maybe_distill(report)
                self.next_due = time.monotonic() + self.INTERVAL
                if self.rerun and not self.closing:
                    self.rerun = False
                    self.request_sync()
            self.collect_distill()
            now = time.monotonic()
            if self.closing:
                # Leave a moment for the reply to the quit request to reach the page.
                return self.busy or now - self.closed_at < 0.6
            if self.next_due is not None and now >= self.next_due:
                self.request_sync()
            if not self.config.get('background', True) and self.page_gone(now):
                self.quit('page closed')
            return True

    def page_gone(self, now):
        """True when every page of this interface has been closed for a while."""
        self.clients = {key: seen for key, seen in self.clients.items() if now - seen < self.PAGE_TIMEOUT}
        if self.clients:
            return False
        since = self.left_at if self.left_at is not None else self.started
        return now - since > (self.PAGE_GRACE if self.left_at is not None else self.PAGE_TIMEOUT)

    def seen(self, client):
        with self.lock:
            if client:
                self.clients[client] = time.monotonic()
                self.left_at = None

    def left(self, client):
        with self.lock:
            self.clients.pop(client, None)
            if not self.clients:
                self.left_at = time.monotonic()

    def check_show_request(self):
        request = self.local / 'show-request'
        if request.exists():
            try:
                request.unlink()
            except OSError:
                pass
            self.open_browser()

    def set_background(self, on):
        with self.lock:
            self.config['background'] = bool(on)
            self.save_config()

    def quit(self, reason='requested'):
        with self.lock:
            if not self.closing:
                log.info('stopping: %s', reason)
                self.closing = True
                self.closed_at = time.monotonic()
                if self.busy:
                    self.badge = ('busy', '正在完成本轮写入，随后退出')

    # ---- distillation ----

    def _elapsed_text(self):
        if self.distill_started_at is None:
            return ''
        sec = max(0, int(time.monotonic() - self.distill_started_at))
        return f'已耗时 {sec // 60:02d}:{sec % 60:02d}'

    def maybe_distill(self, report=None, force=False):
        """Start a background distillation when one is due, or when the user asks for it."""
        with self.lock:
            if self.distilling or self.closing:
                return False
            if not force and not distill.due((report or {}).get('distill', {})):
                return False
            while True:
                try:
                    self.distill_events.get_nowait()
                except queue.Empty:
                    break
            self.distilling = True
            self.distill_started_at = time.monotonic()
            self.distill_state.update({
                'tone': 'busy', 'active': True,
                'headline': '正在扫描待提炼的新增对话…',
                'subline': '正在比对各台电脑的已处理记录，准备发送请求…',
                'percent': 5.0, 'elapsed': '已耗时 00:00',
            })
            if not self.busy:
                self.badge = ('busy', '正在提炼对话记忆…')
            threading.Thread(target=self.distill_worker, daemon=True).start()
            return True

    def distill_worker(self):
        try:
            result = distill.run(self.hub, self.local, self.config, plat.machine_id(self.local),
                                 self.hub / 'profile.md', stop=lambda: self.closing,
                                 progress=self.distill_events.put)
        except Exception as error:
            result = {'processed': 0, 'added': 0, 'written': 0, 'error': f'{type(error).__name__}：{error}'}
        self.distill_results.put(result)

    def collect_distill(self):
        while True:
            try:
                ev = self.distill_events.get_nowait()
            except queue.Empty:
                break
            stage = ev.get('stage')
            total = max(0, int(ev.get('total') or 0))
            done = max(0, int(ev.get('done') or 0))
            bsize = max(0, int(ev.get('batch_size') or 0))
            engine = ev.get('engine') or '模型接口'
            denom = max(1, total)
            if stage == 'start' and total > 0:
                self.distill_state.update({
                    'tone': 'busy', 'active': True,
                    'headline': f'共发现 {total} 个待提炼对话 · 正在连接 {engine}',
                    'subline': f'范围：最近 {ev.get("days", 90)} 天内有更新的会话，将自动分批提取背景与项目进展…',
                    'percent': 6.0,
                })
            elif stage == 'running':
                pct = min(95.0, max(8.0, ((done + bsize * 0.35) / denom) * 100.0))
                parts = [f'已完成 {done} / {denom} 个对话（{int(pct)}%）']
                if ev.get('added'):
                    parts.append(f'已生成 {ev["added"]} 条更新'
                                 + (f'（自动写入 {ev["written"]} 条）' if ev.get('written') else ''))
                if ev.get('title'):
                    parts.append(f'当前分析：{ev["title"]}')
                self.distill_state.update({
                    'tone': 'busy', 'active': True,
                    'headline': f'正在通过 {engine} 提炼第 {ev.get("batch", 1)} 批（本批 {bsize} 个对话）…',
                    'subline': ' · '.join(parts), 'percent': pct,
                })
            elif stage == 'batch_done':
                parts = [f'已完成 {done} / {denom} 个对话']
                if ev.get('added'):
                    parts.append(f'累计生成 {ev["added"]} 条更新'
                                 + (f'（已自动写入 {ev["written"]} 条）' if ev.get('written') else ''))
                self.distill_state.update({
                    'tone': 'busy', 'active': True,
                    'headline': f'第 {ev.get("batch", 1)} 批处理完成 · 正在准备下一批…',
                    'subline': ' · '.join(parts), 'percent': min(99.0, (done / denom) * 100.0),
                })
                self._context = (0.0, None)
        if self.distilling:
            elapsed = self._elapsed_text()
            self.distill_state['elapsed'] = elapsed
            if not self.busy:
                done_hint = self.distill_state['headline'].split('·')[0].strip()[:22]
                self.badge = ('busy', f'{done_hint} ({elapsed.replace("已耗时 ", "")})')
        try:
            result = self.distill_results.get_nowait()
        except queue.Empty:
            return
        elapsed = self._elapsed_text().replace('已耗时 ', '') or '00:00'
        self.distilling = False
        self._context = (0.0, None)
        settled = not self.busy and self.last_report
        if result.get('error'):
            self.distill_state.update({
                'tone': 'error', 'active': False, 'headline': f'提炼未完成（耗时 {elapsed}）',
                'subline': result['error'][:220], 'percent': 100.0, 'elapsed': f'耗时 {elapsed}',
            })
            self.notice = {'tone': 'warn', 'lines': ['背景提炼未完成：' + result['error'][:200]]}
            if settled:
                self.badge = ('warn', '整理完成 · 提炼未完成')
        elif result.get('total', 0) == 0 or (result.get('processed', 0) == 0 and not result.get('added')):
            days = result.get('days', distill.settings(self.config).get('days', 90))
            self.distill_state.update({
                'tone': 'ok', 'active': False,
                'headline': f'检查完成（耗时 {elapsed}）：没有新的待提炼对话',
                'subline': f'最近 {days} 天内的对话均已处理完毕，无需重复调用模型。',
                'percent': 100.0, 'elapsed': f'耗时 {elapsed}',
            })
            if settled:
                self.render(self.last_report)
        else:
            proc, added, written = result.get('processed', 0), result.get('added', 0), result.get('written', 0)
            skipped = result.get('duplicates', 0)
            if written:
                sub = f'已自动写入 {written} 条更新并完成原文件备份，可点击“最近写入”核对内容。'
            elif added:
                sub = f'请在下方列表审阅这 {added} 条建议，勾选后点击“接受所选”或“全部接受”。'
            else:
                sub = '已分析完新增会话，未发现需要写入长期背景或项目状态的新变动。'
            if skipped:
                sub += f' 另有 {skipped} 条与已有背景重复，已跳过。'
            self.distill_state.update({
                'tone': 'ok', 'active': False,
                'headline': f'提炼完成（耗时 {elapsed}）：共分析 {proc} 个对话，生成 {added} 条更新',
                'subline': sub, 'percent': 100.0, 'elapsed': f'耗时 {elapsed}',
            })
            if settled:
                self.render(self.last_report)
        if result.get('written') or result.get('error') or result.get('processed'):
            self.request_sync()

    def distill_now(self):
        with self.lock:
            if not distill.configured(self.config, self.local):
                return {'ok': False, 'need_settings': True, 'message': '自动提炼尚未设置，请先在“设置”页选择引擎。'}
            if not self.maybe_distill(force=True):
                return {'ok': False, 'message': '提炼已经在进行，完成后会自动刷新。'}
            return {'ok': True}

    def decide(self, accept, ids=None, everything=False):
        with self.lock:
            known = {item['id'] for item in distill.pending(self.local)}
            chosen = known if everything else known & set(ids or ())
            if not chosen:
                return {'ok': False, 'message': '请先在列表里勾选要处理的建议。'}
            problems = []
            if accept:
                _, problems = distill.accept(self.hub, self.local, self.hub / 'profile.md', chosen)
            else:
                distill.reject(self.local, chosen)
            self._context = (0.0, None)
            # Rebuild the entry files, the digest and the notices with what changed.
            self.request_sync()
            return {'ok': not problems, 'message': '部分没有写入：' + '；'.join(problems[:6]) if problems else ''}

    def new_project(self, name):
        with self.lock:
            name = projects.safe_name(name or '')
            if not name:
                return {'ok': False, 'message': '请填写项目名称。'}
            path = projects.folder(self.hub) / (name + '.md')
            if not path.exists():
                projects.ensure(self.hub)
                path.write_text(projects.template(name), encoding='utf-8')
                self.request_sync()
            self._context = (0.0, None)
        plat.open_path(path)
        return {'ok': True, 'message': f'已打开项目文件「{name}」。'}

    def enable_memory(self):
        with self.lock:
            try:
                outcome = memory_store.enable(self.hub, self.hub / 'profile.md')
            except (OSError, ValueError) as error:
                return {'ok': False, 'message': f'没有启用：{error}'}
            self._context = (0.0, None)
            self.request_sync()
        if outcome == 'already':
            return {'ok': True, 'message': '分层背景已经启用。'}
        return {'ok': True, 'message': '已启用分层背景，正在更新各个 AI 的记忆入口。原 profile.md 保留不动。'}

    def recent_writes(self):
        return {'items': [{'when': str(item.get('settled', ''))[:16].replace('T', ' '),
                           'where': projects.describe(item), 'text': item['text']}
                          for item in distill.recent_writes(self.local)],
                'backups': str(distill.folder(self.local) / 'backups')}

    # ---- settings ----

    @staticmethod
    def _draft(body, cfg):
        try:
            days = int(body.get('days'))
        except (TypeError, ValueError):
            days = cfg['days']
        return {'enabled': bool(body.get('enabled')), 'engine': 'codex' if body.get('engine') == 'codex' else 'api',
                'base_url': str(body.get('base_url') or '').strip(), 'model': str(body.get('model') or '').strip(),
                'days': days, 'auto_accept': bool(body.get('auto_accept'))}

    def test_settings(self, body):
        cfg = distill.settings(self.config)
        draft = distill.settings({'distill': dict(cfg, **self._draft(body, cfg))})
        secret = str(body.get('key') or '').strip() or distill.load_key(self.local)
        try:
            return {'ok': True, 'message': '连接正常，模型回复：' + distill.test(draft, secret)}
        except distill.DistillError as error:
            return {'ok': False, 'message': '连接失败：' + str(error)}
        except Exception as error:
            return {'ok': False, 'message': f'连接失败：{type(error).__name__}：{error}'}

    def save_settings(self, body):
        with self.lock:
            cfg = distill.settings(self.config)
            draft = self._draft(body, cfg)
            secret = str(body.get('key') or '').strip()
            has_key = bool(distill.load_key(self.local))
            try:
                if draft['enabled'] and draft['engine'] == 'codex':
                    distill.codex_command(distill.settings({'distill': draft}))
                elif draft['enabled'] and not (draft['base_url'] and draft['model'] and (secret or has_key)):
                    return {'ok': False, 'message': '启用自动提炼前，请填写接口地址、模型名和密钥。'}
                if draft['base_url']:
                    distill.endpoint(draft['base_url'])
            except distill.DistillError as error:
                return {'ok': False, 'message': str(error)}
            self.config['distill'] = distill.settings({'distill': dict(cfg, **draft)})
            self.save_config()
            if secret:
                distill.save_key(self.local, secret)
            # A changed setting deserves an immediate retry.
            path = distill.folder(self.local) / 'status.json'
            saved = distill.load(path, {})
            if saved.get('next_try') or saved.get('last_error'):
                saved.update({'next_try': '', 'last_error': ''})
                distill.save(path, saved)
            self._context = (0.0, None)
            self.request_sync()
            return {'ok': True, 'message': '设置已保存。'}

    # ---- exports ----

    def pick_export(self, kind):
        if not self.picking.acquire(blocking=False):
            return {'ok': False, 'message': '选择窗口已经打开，请在任务栏里找到它。'}
        try:
            handle, target = tempfile.mkstemp(suffix='.txt')
            os.close(handle)
            try:
                subprocess.run([sys.executable, str(plat.BASE / 'pick_dialog.py'),
                                'folder' if kind == 'folder' else 'file', target],
                               timeout=900, creationflags=plat.NO_WINDOW)
                picked = Path(target).read_text(encoding='utf-8').strip()
            except (OSError, subprocess.SubprocessError) as error:
                return {'ok': False, 'message': f'无法打开选择窗口：{error}。可以改为粘贴路径。'}
            finally:
                Path(target).unlink(missing_ok=True)
        finally:
            self.picking.release()
        return self.add_export(picked) if picked else {'ok': False, 'message': ''}

    def add_export(self, picked):
        picked = str(picked or '').strip().strip('"')
        if not picked:
            return {'ok': False, 'message': '请先填写导出包的路径。'}
        path = Path(picked).expanduser()
        if not path.exists():
            return {'ok': False, 'message': f'找不到 {path}，请检查路径。'}
        path = str(path.resolve())
        with self.lock:
            extras = self.config.setdefault('extra_exports', [])
            if path not in extras:
                extras.append(path)
                self.save_config()
            self.pending_import = path
            self.import_result = {'id': secrets.token_hex(4), 'tone': 'busy', 'title': '正在读取导出包',
                                  'text': path + '\n较大的导出需要几分钟，完成后这里会显示结果。'}
            self.request_sync()
            if self.busy:
                self.badge = ('busy', '正在读取导出包…')
        return {'ok': True, 'message': '已开始读取导出包。'}

    def report_import(self, report):
        """Tell the user what the export they just picked contained."""
        if not self.pending_import or self.rerun:
            return
        picked, self.pending_import = self.pending_import, None
        prefix = picked.rstrip('/\\')
        rows = [s for s in report.get('exports', {}).get('sources', [])
                if s.get('path') == picked or s.get('path', '').startswith((prefix + '/', prefix + '\\'))]
        names = {'ChatGPT export': 'ChatGPT', 'Claude export': 'Claude'}
        found = {}
        for row in rows:
            for app, count in row.get('counts', {}).items():
                found[app] = found.get(app, 0) + count
        if found:
            parts = '，'.join(f'{names.get(app, app)} {count} 个会话' for app, count in found.items())
            skipped = sum(row.get('skipped', 0) for row in rows)
            self.import_result = {
                'id': secrets.token_hex(4), 'tone': 'ok', 'title': '导入完成',
                'text': f'已导入 {parts}。' + (f'\n有 {skipped} 个会话格式异常，已跳过。' if skipped else '')
                        + '\n现在可以在聊天档案里浏览它们。'}
            return
        reason = next((row.get('error') for row in rows if row.get('error')), '')
        extras = self.config.get('extra_exports', [])
        if picked in extras:
            # Do not keep rescanning, and keep reporting, a location that holds no export.
            extras.remove(picked)
            self.save_config()
        self.import_result = {
            'id': secrets.token_hex(4), 'tone': 'warn', 'title': '没有导入任何会话',
            'text': '所选位置里没有找到可读取的聊天记录。\n'
                    + (f'原因：{reason}\n' if reason else '官方导出包里应当有 conversations.json 或 conversations-000.json 这类文件。\n')
                    + '请确认选择的是 ChatGPT 或 Claude 官方导出的 ZIP，或其解压后的文件夹。'}

    # ---- opening things on this computer ----

    def open_target(self, target):
        places = {
            'hub': self.hub, 'projects': projects.folder(self.hub), 'profile': self.hub / 'profile.md',
            'background': memory_store.folder(self.hub) if memory_store.active(self.hub) else self.hub / 'profile.md',
            'memory_draft': memory_store.draft_folder(self.hub),
            'log': self.local / 'sync.log', 'backups': distill.folder(self.local) / 'backups',
            'digest': self.local / 'shared-view/devin-digest.md',
        }
        if target.startswith('project:'):
            path = projects.folder(self.hub) / (projects.safe_name(target[8:]) + '.md')
        else:
            path = places.get(target)
        if path is None:
            return {'ok': False, 'message': '未知的位置。'}
        if not path.exists():
            return {'ok': False, 'message': '暂未生成，请先完成一次同步。'}
        if target == 'digest':
            plat.reveal(path)
        else:
            plat.open_path(path)
        return {'ok': True, 'message': ''}

    def log_tail(self, limit=200):
        path = self.local / 'sync.log'
        try:
            with path.open('rb') as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - 32 * 1024))
                lines = handle.read().decode('utf-8', 'replace').splitlines()
        except OSError:
            lines = []
        return {'path': str(path), 'lines': lines[-limit:]}

    # ---- what the page shows ----

    def rows(self, counts, entries, exports, merged):
        def entry(marker, name):
            return any(marker in p and name in p for p in entries)

        def export_row(title, key, app, filter_label):
            mine, total = exports.get(key, 0), merged.get(app, 0)
            sources = [s for s in exports.get('sources', []) if s.get('counts', {}).get(app)]
            failed = [s for s in exports.get('sources', []) if s.get('state') in ('error', 'empty')]
            if mine:
                state = f'本机已导入（来自 {len(sources)} 个导出包）' if sources else '本机已导入'
                if total > mine:
                    state += f' · 跨设备合并共 {total} 个'
            elif total:
                state = f'本机未导入 · 其他设备已同步 {total} 个会话'
            elif failed and key == 'chatgpt':
                state = '发现导出包但读取失败，请到“详细状态”页排查'
            else:
                state = '尚未发现导出包，获取方式见下方“导入官方导出包”'
            return title, mine, total, state, filter_label, bool(mine or total)

        def local_row(title, app_key, has_entry, active_desc, idle_desc, filter_label=None):
            mine = counts.get(app_key, 0)
            total = merged.get(app_key, mine)
            if has_entry:
                state = active_desc
            elif total and not mine:
                state = f'本机未检测到会话 · 其他设备已同步 {total} 个会话'
            else:
                state = idle_desc
            return title, mine, total, state, filter_label or title, bool(mine or total or has_entry)

        agy_entry = entry('.gemini', '.md')
        agy_local = counts.get('Antigravity', 0)
        agy_total = merged.get('Antigravity', agy_local)
        if agy_entry and (agy_local or agy_total):
            agy_state = '双向同步已就绪：采集本机对话并写入全局规则入口'
        elif agy_entry:
            agy_state = '全局规则入口已写入 · 等待产生新会话后自动归档'
        elif agy_local or agy_total:
            agy_state = '已归档跨端会话 · 全局规则入口等待写入'
        else:
            agy_state = '未检测到 Antigravity（首次打开生成 ~/.gemini 后自动接入）'
        rows = [
            ('Antigravity', agy_local, agy_total, agy_state, 'Antigravity', bool(agy_entry or agy_local or agy_total)),
            local_row('Codex', 'Codex', entry('.codex', 'AGENTS.md'),
                      '双向同步已就绪：采集本机会话并写入 AGENTS.md 入口',
                      '未检测到 Codex，或入口等待写入'),
            local_row('Devin', 'Devin', entry('.devin', 'shared-chat-archive.md'),
                      'Devin Local 入口已写入 · 云端 Devin 可用摘要文件',
                      '未检测到 Devin Desktop，云端会话可用摘要文件'),
            local_row('WorkBuddy', 'WorkBuddy', entry('.workbuddy', 'MEMORY.md'),
                      '双向同步已就绪：采集本机会话并写入 MEMORY.md 入口',
                      '未检测到 WorkBuddy，或入口等待写入'),
            local_row('Claude Code', 'Claude Code', entry('.claude', 'CLAUDE.md') or entry('claude-profiles', 'CLAUDE.md'),
                      '双向同步已就绪：采集本机会话（含 Orca 里运行的）并写入 CLAUDE.md 入口',
                      '未检测到 Claude Code（命令行版，或 Orca 里的 Claude）'),
            local_row('Gemini CLI', 'Gemini CLI', entry('.gemini', '.md') and bool(counts.get('Gemini CLI')),
                      '双向同步已就绪：采集本机会话，与 Antigravity 共用 ~/.gemini 规则入口',
                      '未检测到 Gemini CLI 会话'),
            export_row('ChatGPT 官方导出', 'chatgpt', 'ChatGPT export', 'ChatGPT（官方导出）'),
            local_row('Claude Cowork', 'Claude', False,
                      '采集本机会话 · 云端记忆待接入',
                      '采集本机会话 · 云端记忆待接入' if counts.get('Claude') or merged.get('Claude') else '未检测到本机 Claude 会话',
                      'Claude Cowork'),
            local_row('Grok Bot', 'Grok Bot', False,
                      '采集本机缓存 · 云端记忆待接入',
                      '采集本机缓存 · 云端记忆待接入' if counts.get('Grok Bot') or merged.get('Grok Bot') else '未检测到本机 Grok Bot 缓存'),
            export_row('Claude 官方导出', 'claude', 'Claude export', 'Claude（官方导出）'),
        ]
        return [dict(zip(('title', 'mine', 'total', 'state', 'filter', 'active'), row)) for row in rows]

    def context(self):
        """Pending updates, project files and distillation settings; re-read at most every two seconds."""
        stamp, value = self._context
        if value is not None and time.monotonic() - stamp < 2:
            return value
        cfg = distill.settings(self.config)
        ready = distill.configured(self.config, self.local)
        saved = distill.load(distill.folder(self.local) / 'status.json', {})
        items = []
        for item in distill.pending(self.local):
            sources = item.get('sources') or []
            if item.get('target') == 'profile':
                kind = '替换原条目' if item.get('action') == 'update' else '新增一条'
            else:
                kind = '整段替换' if item.get('section') in projects.REPLACED else '追加一条'
            items.append({
                'id': item['id'], 'where': projects.describe(item), 'kind': kind,
                'text': item['text'], 'reason': item.get('reason', ''),
                'source': f'{sources[0].get("app", "")} {sources[0].get("date", "")}' if sources else '',
                'sources': [f'{s.get("app", "")} · {s.get("date", "")} · {s.get("title", "")}' for s in sources]})
        if not ready:
            state = '自动提炼尚未设置，请在“设置”页选择引擎。'
        elif not cfg['enabled']:
            state = '自动提炼已关闭。'
        elif saved.get('last_error'):
            state = '上次提炼失败：' + saved['last_error']
        else:
            state = '自动提炼已启用' + ('，建议自动写入。' if cfg['auto_accept'] else '，建议需确认后写入。')
        value = {
            'pending': items, 'summary': state,
            'projects': [{'name': p['name'],
                          'updated': datetime.fromtimestamp(p['mtime']).strftime('%Y-%m-%d %H:%M')}
                         for p in projects.list_projects(self.hub)],
            'memory': memory_store.summary(self.hub, self.hub / 'profile.md'),
            'settings': {key: cfg[key] for key in ('enabled', 'engine', 'base_url', 'model', 'days', 'auto_accept')}
                        | {'has_key': bool(distill.load_key(self.local)), 'configured': ready},
        }
        self._context = (time.monotonic(), value)
        return value

    def usage(self, force=False):
        """Quota of the AI apps on this computer; fetched on demand and kept for a minute."""
        stamp, value = self._usage
        if value is None or force or time.monotonic() - stamp > 60:
            value = usage_data.collect(self.local)
            self._usage = (time.monotonic(), value)
        return value

    def save_usage_key(self, key):
        usage_data.save_key(self.local, key)
        self._usage = (0.0, None)
        return {'ok': True}

    def snapshot(self):
        with self.lock:
            report = self.last_report or {}
            entries = report.get('reader_entries', [])
            context = dict(self.context())
            if self.distilling:
                context['summary'] = '正在提炼新对话…'
            if self.closing:
                schedule = '已停止安排下一轮同步'
            elif self.busy:
                schedule = f'同步完成后重新开始 {self.INTERVAL} 秒倒计时'
            elif self.next_due is not None:
                schedule = f'下次自动同步 {max(0, int(self.next_due - time.monotonic() + 0.999))} 秒'
            else:
                schedule = f'每 {self.INTERVAL} 秒自动同步'
            try:
                when = datetime.fromisoformat(report['time']).strftime('%Y-%m-%d %H:%M:%S')
            except (ValueError, KeyError, TypeError):
                when = str(report.get('time', ''))
            state = report.get('distill', {})
            return {
                'version': plat.VERSION, 'busy': self.busy, 'closing': self.closing,
                'status': {'tone': self.badge[0], 'text': self.badge[1]},
                'schedule': schedule,
                'completed': f'上次同步完成 {when}（北京时间）' if when else '尚未完成首次同步',
                'metrics': {'devices': report.get('devices', 0), 'conversations': report.get('conversations', 0),
                            'entries': len(entries), 'pending': len(context['pending'])} if report else None,
                'notice': self.notice,
                'rows': self.rows(report.get('local', {}), entries, report.get('exports', {}), report.get('by_app', {})),
                'hub': str(self.hub), 'background': bool(self.config.get('background', True)),
                'archive_ready': (self.local / 'shared-view/index.html').exists(),
                'import_result': self.import_result,
                'distill': {'state': dict(self.distill_state), 'running': self.distilling},
                'context': context,
                'details': {
                    'devices': [{'name': d.get('name'), 'self': bool(d.get('self')), 'version': d.get('version'),
                                 'conversations': d.get('conversations'),
                                 'seen': str(d.get('seen', ''))[:16].replace('T', ' ')}
                                for d in report.get('device_list', [])],
                    'exports': [{'state': s.get('state'), 'path': s.get('path'), 'missing': bool(s.get('missing')),
                                 'counts': '，'.join(f'{app.replace(" export", "")} {n} 个'
                                                    for app, n in s.get('counts', {}).items())}
                                for s in report.get('exports', {}).get('sources', [])],
                    'entries': entries,
                    'warnings': report.get('warnings', []),
                    'errors': [self.last_error] if self.last_error else report.get('errors', []),
                    'backlog': state.get('backlog', 0),
                    'auto': bool(state.get('enabled') and state.get('configured')),
                    'last_run': str(state.get('last_run', ''))[:16].replace('T', ' '),
                    'log': str(self.local / 'sync.log'),
                },
            }


def make_handler(controller, token, page):
    view = (controller.local / 'shared-view').resolve()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def reply(self, status, body, kind='application/json; charset=utf-8', headers=()):
            data = body if isinstance(body, bytes) else body.encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def json(self, value, status=200):
            self.reply(status, json.dumps(value, ensure_ascii=False))

        def allowed(self):
            """Only this computer's browser, holding the token this run handed out, may talk to us."""
            port = self.server.server_address[1]
            if self.headers.get('Host') not in (f'127.0.0.1:{port}', f'localhost:{port}'):
                return False
            cookies = dict(part.strip().split('=', 1) for part in (self.headers.get('Cookie') or '').split(';')
                           if '=' in part)
            return secrets.compare_digest(cookies.get(COOKIE, ''), token)

        def refuse(self):
            self.reply(403, '<meta charset="utf-8"><title>AI 记忆同步</title>'
                            '<p style="font:14px sans-serif;padding:40px">这个页面需要从程序里打开。'
                            '请再次双击 Start-sync.cmd（Mac 上点程序图标）。</p>', 'text/html; charset=utf-8')

        def do_GET(self):
            try:
                url = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(url.query)
                if url.path == '/' and secrets.compare_digest(query.get('t', [''])[0], token):
                    return self.reply(302, '', headers=[
                        ('Set-Cookie', f'{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict'), ('Location', '/')])
                if not self.allowed():
                    return self.refuse()
                if url.path == '/':
                    return self.reply(200, page.read_bytes(), 'text/html; charset=utf-8')
                if url.path == '/api/state':
                    controller.seen(query.get('c', [''])[0])
                    return self.json(controller.snapshot())
                if url.path == '/api/usage':
                    return self.json(controller.usage(query.get('force', [''])[0] == '1'))
                if url.path == '/api/log':
                    return self.json(controller.log_tail())
                if url.path == '/api/writes':
                    return self.json(controller.recent_writes())
                if url.path.startswith('/archive/'):
                    return self.archive(urllib.parse.unquote(url.path[len('/archive/'):]))
                self.reply(404, 'not found', 'text/plain; charset=utf-8')
            except (BrokenPipeError, ConnectionError):
                pass
            except Exception:
                log.exception('page request failed: %s', self.path)
                self.json({'ok': False, 'message': '程序内部出错，详情见日志。'}, 500)

        def archive(self, relative):
            path = (view / relative).resolve()
            if path != view and view not in path.parents:
                return self.refuse()
            if not path.is_file():
                return self.reply(404, '<meta charset="utf-8"><p style="font:14px sans-serif;padding:40px">'
                                       '聊天档案暂未生成，请先完成一次同步。</p>', 'text/html; charset=utf-8')
            kind = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
            if path.suffix in ('.md', '.json', '.txt'):
                kind = 'text/plain'
            if kind.startswith('text/'):
                kind += '; charset=utf-8'
            self.reply(200, path.read_bytes(), kind)

        def do_POST(self):
            try:
                if not self.allowed():
                    return self.refuse()
                length = int(self.headers.get('Content-Length') or 0)
                if length > BODY_LIMIT:
                    return self.json({'ok': False, 'message': '请求过大。'}, 413)
                try:
                    body = json.loads(self.rfile.read(length) or b'{}')
                except ValueError:
                    body = {}
                if not isinstance(body, dict):
                    body = {}
                name = urllib.parse.urlsplit(self.path).path
                c = controller
                actions = {
                    '/api/sync': lambda: {'ok': True, 'started': c.request_sync()},
                    '/api/distill': c.distill_now,
                    '/api/decide': lambda: c.decide(bool(body.get('accept')), body.get('ids'), bool(body.get('all'))),
                    '/api/project': lambda: c.new_project(body.get('name')),
                    '/api/memory_enable': c.enable_memory,
                    '/api/settings': lambda: c.save_settings(body),
                    '/api/test': lambda: c.test_settings(body),
                    '/api/background': lambda: (c.set_background(body.get('on')), {'ok': True})[1],
                    '/api/open': lambda: c.open_target(str(body.get('target') or '')),
                    '/api/pick': lambda: c.pick_export(body.get('kind')),
                    '/api/import': lambda: c.add_export(body.get('path')),
                    '/api/usage_key': lambda: c.save_usage_key(body.get('key')),
                    '/api/quit': lambda: (c.quit(), {'ok': True})[1],
                    '/api/bye': lambda: (c.left(str(body.get('c') or '')), {'ok': True})[1],
                }
                action = actions.get(name)
                if action is None:
                    return self.reply(404, 'not found', 'text/plain; charset=utf-8')
                self.json(action())
            except (BrokenPipeError, ConnectionError):
                pass
            except Exception:
                log.exception('page action failed: %s', self.path)
                self.json({'ok': False, 'message': '程序内部出错，详情见日志。'}, 500)

    return Handler


def run(hub, local, sync_action, config, save_config, show=True, window=None):
    """Serve the interface until the user quits. Blocks.

    With a Tk window (macOS), its event loop drives the program, so the app keeps a Dock icon
    that reopens the page when clicked and quits with Cmd+Q.
    """
    controller = Controller(hub, local, sync_action, config, save_config)
    token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(controller, token, plat.BASE / 'ui.html'))
    server.daemon_threads = True
    address = f'http://127.0.0.1:{server.server_address[1]}/?t={token}'
    opened = [0.0]

    def open_browser():
        # macOS can report a reopen right after launch; do not open two tabs.
        if time.monotonic() - opened[0] > 3:
            opened[0] = time.monotonic()
            webbrowser.open(address)

    controller.open_browser = open_browser
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info('interface at port %s', server.server_address[1])
    if show:
        controller.open_browser()
    try:
        if window is None:
            while controller.tick():
                time.sleep(0.2)
        else:
            def step():
                if controller.tick():
                    window.after(200, step)
                else:
                    window.destroy()

            if plat.IS_MAC:
                window.createcommand('::tk::mac::ReopenApplication', controller.open_browser)
                window.createcommand('::tk::mac::Quit', controller.quit)
            window.protocol('WM_DELETE_WINDOW', controller.quit)
            window.after(200, step)
            window.mainloop()
    except KeyboardInterrupt:
        pass
    finally:
        log.info('interface stopped')
        server.shutdown()
        server.server_close()
    return controller
