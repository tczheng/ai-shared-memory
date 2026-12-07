"""Import official ChatGPT and Claude data exports.

Accepts the single-file layout, numbered conversation shards, zips nested in
zips and already extracted folders. Archives are read in place and nothing is
extracted to disk except nested zips, which go to a temporary file.
"""
import codecs
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import zipfile

import platform_support as plat
import sync_memory as collector

CHATGPT, CLAUDE = 'ChatGPT export', 'Claude export'
CACHE_VERSION = 1
# conversations.json, conversations-000.json, conversations_12.json ...
MEMBER = re.compile(r'^conversations?(?:[-_ .]?\d+)?\.json$', re.I)
SEPARATORS = re.compile(r'[\s,\ufeff]*')
SKIPPED_CONTENT = {'user_editable_context', 'model_editable_context', 'thoughts', 'reasoning_recap'}
MAX_ITEM_CHARS = 512 * 1024 * 1024
MAX_NESTED_BYTES = 4 * 1024 ** 3
MAX_OUTER_MEMBERS = 500
MAX_NESTED_ZIPS = 20
SCAN_LIMIT = 3000
SCAN_BUDGET = 20000


def iter_json_array(stream, chunk=1 << 20):
    """Yield the items of a top-level JSON array without loading the whole file."""
    decoder = json.JSONDecoder()
    decode = codecs.getincrementaldecoder('utf-8')('replace')
    buf, pos, eof, started = '', 0, False, False

    def fill(size):
        nonlocal buf, eof
        data = stream.read(size)
        if data:
            buf += decode.decode(data)
        else:
            eof = True
            buf += decode.decode(b'', final=True)

    while True:
        pos = SEPARATORS.match(buf, pos).end()
        if pos >= len(buf):
            if eof:
                if not started:
                    raise ValueError('文件为空')
                return
            buf, pos = '', 0
            fill(chunk)
            continue
        if not started:
            if buf[pos] == '[':
                started, pos = True, pos + 1
                continue
            if buf[pos] != '{':
                raise ValueError('不是 JSON 会话列表')
            # Some tools wrap the list in an object; these files are small enough to load whole.
            while not eof:
                fill(chunk * 8)
            value = json.loads(buf[pos:])
            if 'mapping' in value or 'chat_messages' in value:
                yield value
            else:
                for inner in value.values():
                    if isinstance(inner, list):
                        yield from inner
            return
        if buf[pos] == ']':
            return
        try:
            item, end = decoder.raw_decode(buf, pos)
            # A number or literal at the edge of the buffer may continue in the next chunk.
            incomplete = (not eof and not isinstance(item, (dict, list, str))
                          and (end >= len(buf) or buf[end] not in ' \t\r\n,]'))
        except ValueError:
            incomplete = True
        if incomplete:
            if eof:
                raise ValueError('JSON 内容不完整，文件可能尚未下载完')
            if pos:
                buf, pos = buf[pos:], 0
            if len(buf) > MAX_ITEM_CHARS:
                raise ValueError('单个会话超过 512 MB，无法读取')
            fill(max(chunk, len(buf)))
            continue
        yield item
        pos = end
        if pos > 4 * chunk:
            buf, pos = buf[pos:], 0


def _chatgpt_text(content):
    if not isinstance(content, dict) or content.get('content_type') in SKIPPED_CONTENT:
        return ''
    parts = content.get('parts')
    if not isinstance(parts, list):
        value = content.get('text')
        return value if isinstance(value, str) and content.get('content_type') == 'text' else ''
    pieces = []
    for part in parts:
        if isinstance(part, str):
            pieces.append(part)
        elif isinstance(part, dict):
            if isinstance(part.get('text'), str):
                pieces.append(part['text'])
            elif 'image' in str(part.get('content_type', '')):
                pieces.append('［图片］')
    return '\n'.join(pieces)


def _chatgpt_messages(chat):
    mapping = chat.get('mapping')
    if not isinstance(mapping, dict):
        return []
    current = chat.get('current_node')
    if current not in mapping:
        # Without a marked branch, follow the most recently written leaf.
        leaves = [(float((n.get('message') or {}).get('create_time') or 0), key)
                  for key, n in mapping.items()
                  if isinstance(n, dict) and not n.get('children') and isinstance(n.get('message'), dict)]
        current = max(leaves)[1] if leaves else None
    nodes, visited = [], set()
    while current and current in mapping and current not in visited:
        visited.add(current)
        node = mapping[current]
        if not isinstance(node, dict):
            break
        nodes.append(node)
        current = node.get('parent')
    result = []
    for node in reversed(nodes):
        message = node.get('message')
        if not isinstance(message, dict):
            continue
        role = (message.get('author') or {}).get('role')
        metadata = message.get('metadata') or {}
        if role not in ('user', 'assistant') or metadata.get('is_visually_hidden_from_conversation'):
            continue
        if role == 'assistant' and message.get('recipient') not in (None, 'all'):
            continue
        result.append((role, message.get('create_time'), _chatgpt_text(message.get('content'))))
    return result


def _claude_messages(chat):
    result = []
    for message in chat.get('chat_messages') or []:
        if not isinstance(message, dict):
            continue
        role = {'human': 'user', 'assistant': 'assistant'}.get(message.get('sender'))
        if not role:
            continue
        text = message.get('text')
        if not isinstance(text, str) or not text.strip():
            text = collector.text_content(message.get('content'))
        result.append((role, message.get('created_at'), text))
    return result


def parse_conversation(chat):
    """Return (key, record) for one exported conversation, or None when it has no readable text."""
    if not isinstance(chat, dict):
        raise ValueError('会话不是 JSON 对象')
    if 'mapping' in chat:
        app, raw = CHATGPT, _chatgpt_messages(chat)
        native = chat.get('conversation_id') or chat.get('id')
        started, updated = chat.get('create_time'), chat.get('update_time')
    elif 'chat_messages' in chat:
        app, raw = CLAUDE, _claude_messages(chat)
        native = chat.get('uuid') or chat.get('id')
        started, updated = chat.get('created_at'), chat.get('updated_at')
    else:
        return None
    fallback = collector.source_time(started, '') or collector.source_time(updated, '')
    messages = []
    for role, when, text in raw:
        text = collector.clean_message(text if isinstance(text, str) else '')
        if text:
            fallback = collector.source_time(when, fallback)
            messages.append({'role': role, 'time': fallback, 'text': text})
    if not messages:
        return None
    if not native:
        native = hashlib.sha256(json.dumps(messages[0], sort_keys=True).encode()).hexdigest()[:32]
    first = next((m['text'] for m in messages if m['role'] == 'user'), app)
    title = chat.get('title') or chat.get('name')
    title = re.sub(r'\s+', ' ', str(title if isinstance(title, str) and title.strip() else first))[:100]
    key = hashlib.sha256((app + str(native)).encode()).hexdigest()[:24]
    record = {'app': app, 'title': title, 'messages': messages, 'cid': f'{app}:{native}',
              'updated': collector.source_time(updated, '') or messages[-1]['time']}
    return key, record


def newer(candidate, existing):
    return ((candidate.get('updated') or '', len(candidate['messages']))
            >= (existing.get('updated') or '', len(existing['messages'])))


class Result:
    def __init__(self):
        self.records, self.members, self.skipped, self.problems = {}, [], 0, []

    def consume(self, stream, label):
        self.members.append(label)
        try:
            for chat in iter_json_array(stream):
                try:
                    parsed = parse_conversation(chat)
                except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
                    self.skipped += 1
                    continue
                if parsed and (parsed[0] not in self.records or newer(parsed[1], self.records[parsed[0]])):
                    self.records[parsed[0]] = parsed[1]
        except (ValueError, RecursionError) as exc:
            # A damaged file must not discard the conversations already read from it.
            self.problems.append(f'{label.rsplit("/", 1)[-1]}：{collector.describe(exc)}')


def _read_zip(source, result, depth=0):
    with zipfile.ZipFile(source) as archive:
        members = [m for m in archive.infolist() if not m.is_dir()]
        matches = [m for m in members if MEMBER.match(m.filename.rsplit('/', 1)[-1])]
        for member in sorted(matches, key=lambda m: m.filename):
            with archive.open(member) as stream:
                result.consume(stream, member.filename)
        nested = [m for m in members if m.filename.lower().endswith('.zip')]
        if matches or depth >= 2 or len(nested) > MAX_NESTED_ZIPS or len(members) > MAX_OUTER_MEMBERS:
            return
        for member in nested:
            if member.file_size > MAX_NESTED_BYTES:
                continue
            with archive.open(member) as stream, tempfile.TemporaryFile() as copy:
                shutil.copyfileobj(stream, copy, 1 << 20)
                copy.seek(0)
                try:
                    _read_zip(copy, result, depth + 1)
                except zipfile.BadZipFile:
                    continue


def _entries(folder):
    try:
        with os.scandir(folder) as listing:
            for number, entry in enumerate(listing):
                if number >= SCAN_LIMIT:
                    return
                yield entry
    except OSError:
        return


def _shards(folder):
    return sorted(Path(e.path) for e in _entries(folder)
                  if MEMBER.match(e.name) and e.is_file())


def parse_source(path):
    """Parse one zip, folder or JSON file into a Result."""
    result = Result()
    if path.is_dir():
        for shard in _shards(path):
            with collector.filesystem_path(shard).open('rb') as stream:
                result.consume(stream, shard.name)
    elif path.suffix.lower() == '.zip':
        _read_zip(path, result)
    else:
        with collector.filesystem_path(path).open('rb') as stream:
            result.consume(stream, path.name)
    return result


def signature(path):
    """Cheap change marker, so unchanged exports are not parsed again."""
    try:
        if path.is_dir():
            parts = []
            for shard in _shards(path):
                stat = shard.stat()
                parts.append(f'{shard.name}/{stat.st_size}/{stat.st_mtime_ns}')
            return 'dir:' + hashlib.sha256('|'.join(parts).encode()).hexdigest()[:24]
        stat = path.stat()
        return f'{stat.st_size}/{stat.st_mtime_ns}'
    except OSError:
        return ''


def _scan_folder(folder, depth, found, origin, budget=None):
    """Collect zips, loose conversation files and extracted export folders.

    The budget caps how many directory entries one scan may touch, so a huge
    downloads folder cannot slow every sync round down.
    """
    budget = [SCAN_BUDGET] if budget is None else budget
    loose = False
    for entry in _entries(folder):
        budget[0] -= 1
        if budget[0] < 0:
            break
        try:
            if entry.is_file():
                if entry.name.lower().endswith('.zip'):
                    found.setdefault(Path(entry.path), origin)
                elif MEMBER.match(entry.name):
                    loose = True
            elif depth > 0 and entry.is_dir() and not entry.name.startswith('.') \
                    and not entry.name.endswith('.app'):
                _scan_folder(Path(entry.path), depth - 1, found, origin, budget)
        except OSError:
            continue
    if loose:
        found.setdefault(Path(folder), origin)


def discover(hub, extra=()):
    """Map every candidate export to where it came from: imports, downloads or manual."""
    found = {}
    for raw in extra:
        path = Path(raw)
        if path.is_dir():
            before = len(found)
            _scan_folder(path, 2, found, 'manual')
            if len(found) == before:
                found[path] = 'manual'
        elif path.exists():
            found.setdefault(path, 'manual')
    _scan_folder(Path(hub) / 'imports', 2, found, 'imports')
    downloads = plat.HOME / 'Downloads'
    if downloads.is_dir():
        _scan_folder(downloads, 2, found, 'downloads')
    return found


def _load(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def refresh(hub, local, extra=()):
    """Parse new or changed exports. Returns the cache index and whether records changed."""
    cache = Path(local) / 'export-cache'
    index_path = cache / 'index.json'
    index = _load(index_path, {})
    if index.get('version') != CACHE_VERSION or not isinstance(index.get('sources'), dict):
        index = {'version': CACHE_VERSION, 'sources': {}}
    sources, changed = index['sources'], False
    found = discover(hub, extra)
    for path, origin in found.items():
        name = str(path)
        sig = signature(path)
        entry = sources.get(name)
        if entry and entry.get('sig') == sig and entry.get('origin') == origin \
                and (entry['state'] != 'imported' or (cache / entry['file']).is_file()):
            entry.pop('missing', None)
            continue
        entry = {'sig': sig, 'origin': origin, 'file': hashlib.sha256(name.encode()).hexdigest()[:16] + '.json',
                 'counts': {}, 'skipped': 0, 'members': [], 'error': '', 'parsed_at': collector.stamp()}
        try:
            result = parse_source(path)
            entry['members'] = result.members[:50]
            entry['skipped'] = result.skipped
            entry['error'] = '；'.join(result.problems[:5])
            for record in result.records.values():
                entry['counts'][record['app']] = entry['counts'].get(record['app'], 0) + 1
            if result.records:
                entry['state'] = 'imported'
                collector.write_atomic(cache / entry['file'], json.dumps(result.records, ensure_ascii=False))
            elif result.problems:
                entry['state'] = 'error'
            else:
                entry['state'] = 'empty' if result.members else 'not_export'
        except (OSError, ValueError, zipfile.BadZipFile, EOFError, RuntimeError, NotImplementedError) as exc:
            entry['state'] = 'error'
            entry['error'] = collector.describe(exc)
        previous = sources.get(name) or {}
        if entry['state'] != 'imported' and previous.get('state') == 'imported':
            # Keep what an earlier, readable copy of this export provided.
            entry['kept'] = previous.get('kept') or previous
        sources[name] = entry
        changed = True
    for name in list(sources):
        entry = sources[name]
        if Path(name) in found:
            continue
        if entry.get('state') != 'imported' and not entry.get('kept'):
            del sources[name]
            changed = True
        elif not entry.get('missing'):
            entry['missing'] = True
            changed = True
    if changed:
        collector.write_atomic(index_path, json.dumps(index, ensure_ascii=False, indent=1))
    return index, changed


def load_records(local, index):
    """Merge every imported export, keeping the most recently updated copy of each conversation."""
    cache = Path(local) / 'export-cache'
    merged = {}
    for entry in index['sources'].values():
        entry = entry if entry.get('state') == 'imported' else entry.get('kept') or {}
        if entry.get('state') != 'imported':
            continue
        for key, record in _load(cache / entry['file'], {}).items():
            if key not in merged or newer(record, merged[key]):
                merged[key] = record
    return merged


def describe_sources(index):
    """Rows for the status report, most relevant first, plus readable problems."""
    rows, errors = [], []
    for name, entry in index['sources'].items():
        state, origin = entry.get('state'), entry.get('origin')
        label = Path(name).name
        if state in ('not_export', 'error') and origin == 'downloads' and not entry.get('members'):
            # Unrelated or unreadable zips in the downloads folder are not our business.
            continue
        if entry.get('missing') and state != 'imported':
            continue
        rows.append({'path': name, 'origin': origin, 'state': state, 'counts': entry.get('counts', {}),
                     'skipped': entry.get('skipped', 0), 'error': entry.get('error', ''),
                     'missing': bool(entry.get('missing')), 'parsed_at': entry.get('parsed_at', '')})
        if state == 'error':
            errors.append(f'导出包 {label} 读取失败：{entry.get("error")}')
        elif state == 'empty':
            errors.append(f'导出包 {label} 中的会话文件没有可读取的聊天内容')
        elif state == 'not_export' and origin != 'downloads':
            errors.append(f'{label} 中没有找到 conversations.json 或 conversations-000.json 这类会话文件')
        if state == 'imported' and entry.get('error'):
            errors.append(f'导出包 {label} 有文件读取不完整（{entry["error"]}），其余已导入')
        if state == 'imported' and entry.get('skipped'):
            errors.append(f'导出包 {label} 有 {entry["skipped"]} 个会话格式异常，已跳过，其余已导入')
    order = {'imported': 0, 'error': 1, 'empty': 2, 'not_export': 3}
    rows.sort(key=lambda r: (order.get(r['state'], 9), r['path']))
    return rows, errors
