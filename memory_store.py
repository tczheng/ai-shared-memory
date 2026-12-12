"""The shared background, either one profile.md or the layered memory folder.

Layered layout (inside the shared folder):
  memory/core.md        read by every AI before each task, kept short
  memory/topics/*.md    listed in the memory entries by name and purpose, read on demand
  memory/private/*.md   never listed in any memory entry

A fact is one line starting with "- ". Its id is a short hash of the line, so it
stays the same until the line itself changes.
"""
import hashlib
import json
import os
from pathlib import Path
import re
from datetime import datetime, timezone, timedelta

FOLDER = 'memory'
DRAFT = 'memory-draft'
CORE = 'core.md'
CORE_LIMIT = 1500
INBOX = '待归类'
STATE = '_state.json'
TZ = timezone(timedelta(hours=8))
SOURCE_NOTE = re.compile(r'（来源：[^）]*）')
LEADING_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}(?:\s*至\s*(?:\d{4}-)?\d{2}-\d{2})?[：:]\s*')
PURPOSE = re.compile(r'^>\s*(?:用途|私密)[：:]\s*(.+)$', re.M)
SAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
# Overlap of character pairs above which two facts say the same thing.
SAME_OVERLAP, SAME_JACCARD = 0.65, 0.25


def write_atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(encoding='utf-8-sig') == text:
        return
    temp = path.with_name(path.name + '.ai-sync.tmp')
    temp.write_text(text, encoding='utf-8')
    os.replace(temp, path)


def folder(hub):
    return Path(hub) / FOLDER


def draft_folder(hub):
    return Path(hub) / DRAFT


def active(hub):
    return (folder(hub) / CORE).is_file()


def draft_ready(hub):
    return (draft_folder(hub) / CORE).is_file() and not active(hub)


def fact_text(line):
    return line[2:].strip() if line.startswith('- ') else ''


def fact_id(text):
    return hashlib.sha256(re.sub(r'\s+', ' ', text.strip()).encode('utf-8')).hexdigest()[:8]


def normalize(text):
    value = SOURCE_NOTE.sub('', text)
    value = re.sub(r'（待确认[^）]*）', '', value)
    value = LEADING_DATE.sub('', value.strip())
    return re.sub(r'\s+', '', value).casefold()


def _pairs(text):
    value = normalize(text)
    return {value[i:i + 2] for i in range(len(value) - 1)}


def similarity(a, b):
    """(overlap, jaccard) of character pairs, ignoring dates and source notes."""
    first, second = _pairs(a), _pairs(b)
    if not first or not second:
        return 0.0, 0.0
    shared = len(first & second)
    return shared / min(len(first), len(second)), shared / len(first | second)


def same_fact(a, b):
    overlap, jaccard = similarity(a, b)
    return overlap >= SAME_OVERLAP and jaccard >= SAME_JACCARD


def safe_name(name):
    value = SAFE.sub(' ', str(name or ''))
    return re.sub(r'\s+', ' ', value).strip(' .')[:40]


def files(hub):
    """[(label, path)] of the layered files: core first, then topics, then private."""
    base = folder(hub)
    result = [('core', base / CORE)] if (base / CORE).is_file() else []
    for sub in ('topics', 'private'):
        place = base / sub
        if place.is_dir():
            for path in sorted(place.glob('*.md'), key=lambda p: p.name.casefold()):
                if not path.name.startswith(('_', '.')):
                    result.append((f'{sub}/{path.stem}', path))
    return result


def purpose(path):
    try:
        match = PURPOSE.search(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeDecodeError):
        return ''
    return match.group(1).strip() if match else ''


def facts(hub, profile):
    """Every fact line of the shared background, with its id and file."""
    result = []
    sources = files(hub) if active(hub) else [('profile', Path(profile))]
    for label, path in sources:
        try:
            text = path.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            body = fact_text(line)
            if body:
                result.append({'id': fact_id(body), 'file': label, 'text': body, 'path': path})
    return result


def duplicate_of(text, known):
    """The known fact that says the same as text, or None."""
    best, best_score = None, (0.0, 0.0)
    for fact in known:
        score = similarity(text, fact['text'])
        if score[0] >= SAME_OVERLAP and score[1] >= SAME_JACCARD and score > best_score:
            best, best_score = fact, score
    return best


def listing(hub, profile):
    """The background as the distiller sees it: every fact with its id, no truncation."""
    if not active(hub):
        lines = ['# 现有共用背景（每条前面方括号里是条目编号）', '']
        lines += [f'[{f["id"]}] {f["text"]}' for f in facts(hub, profile)] or ['（空）']
        return '\n'.join(lines)
    lines = ['# 现有共用背景（分为几个文件；每条前面方括号里是条目编号）', '']
    by_file = {}
    for fact in facts(hub, profile):
        by_file.setdefault(fact['file'], []).append(fact)
    for label, path in files(hub):
        if label == 'core':
            size = core_size(hub)
            head = f'## core（核心背景：所有 AI 每次任务都读。只放几乎每个任务都用得上的长期信息，上限 {CORE_LIMIT} 字，目前 {size} 字）'
        elif label.startswith('private/'):
            head = f'## {label}（私密，不会出现在记忆入口里）'
        else:
            head = f'## {label}（{purpose(path) or "主题背景"}）'
        lines += [head] + [f'[{f["id"]}] {f["text"]}' for f in by_file.get(label, [])] + ['']
    return '\n'.join(lines).rstrip()


def core_size(hub):
    try:
        return len((folder(hub) / CORE).read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeDecodeError):
        return 0


def target_path(hub, label):
    """Where a new fact for this label goes; unknown or unsafe labels go to the inbox topic."""
    label = str(label or '').strip().strip('/').removesuffix('.md')
    if label == 'core':
        return folder(hub) / CORE, 'core'
    sub, _, name = label.partition('/')
    name = safe_name(name)
    if sub not in ('topics', 'private') or not name or name.startswith(('_', '.')):
        sub, name = 'topics', INBOX
    return folder(hub) / sub / (name + '.md'), f'{sub}/{name}'


def new_file_text(label):
    sub, _, name = label.partition('/')
    if sub == 'private':
        note = '> 私密：不会出现在任何 AI 的记忆入口里。只在用户明确提到相关话题、要求参考时读取。'
    elif name == INBOX:
        note = '> 用途：自动提炼时没找到合适主题的条目，以及旧版写进 profile.md 的新条目。可以手动移到合适的文件。'
    else:
        note = '> 用途：涉及「' + name + '」时读取。'
    return f'# {name}\n\n{note}\n\n'


def short_purpose(text):
    """'涉及电脑、手机时读取。另外……' -> '电脑、手机'."""
    value = text.split('。', 1)[0].strip()
    value = re.sub(r'^涉及', '', value)
    return re.sub(r'时(?:再)?读取$', '', value).strip()


def topic_index(hub):
    """[(name, purpose)] of the topic files that hold facts, for the memory entries."""
    result = []
    for label, path in files(hub):
        if not label.startswith('topics/'):
            continue
        try:
            text = path.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeDecodeError):
            continue
        if any(fact_text(line) for line in text.splitlines()):
            result.append((path.stem, short_purpose(purpose(path))))
    return result


def append_line(text, line):
    """Add a fact line at the end, keeping a blank line after the heading block."""
    has_facts = any(fact_text(value) for value in text.splitlines())
    return text.rstrip('\n') + ('\n' if has_facts else '\n\n') + line + '\n'


def summary(hub, profile):
    """What the page shows about the background."""
    if active(hub):
        rows = []
        known = facts(hub, profile)
        for label, path in files(hub):
            rows.append({'name': label, 'facts': sum(1 for f in known if f['file'] == label),
                         'private': label.startswith('private/')})
        return {'mode': 'layered', 'draft': False, 'core_chars': core_size(hub), 'core_limit': CORE_LIMIT,
                'files': rows, 'path': str(folder(hub))}
    count = len(facts(hub, profile))
    try:
        size = len(Path(profile).read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeDecodeError):
        size = 0
    return {'mode': 'legacy', 'draft': draft_ready(hub), 'profile_facts': count, 'profile_chars': size,
            'draft_path': str(draft_folder(hub)), 'path': str(profile)}


def _profile_ids(profile):
    try:
        text = Path(profile).read_text(encoding='utf-8-sig')
    except (OSError, UnicodeDecodeError):
        return []
    return [fact_id(fact_text(line)) for line in text.splitlines() if fact_text(line)]


def enable(hub, profile):
    """Switch from profile.md to the layered folder. The draft becomes the live folder."""
    hub = Path(hub)
    if active(hub):
        return 'already'
    draft = draft_folder(hub)
    if not (draft / CORE).is_file():
        raise ValueError('没有找到分层背景草稿（memory-draft/core.md）')
    target = folder(hub)
    if target.exists():
        try:
            target.rmdir()
        except OSError:
            raise ValueError('共享文件夹里已经有 memory 文件夹但缺少 core.md，请先检查它') from None
    os.replace(draft, target)
    save_state(hub, {'enabled_at': datetime.now(TZ).isoformat(timespec='seconds'),
                     'legacy_ids': _profile_ids(profile)})
    return 'enabled'


def load_state(hub):
    try:
        value = json.loads((folder(hub) / STATE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_state(hub, state):
    write_atomic(folder(hub) / STATE, json.dumps(state, ensure_ascii=False, indent=1))


def absorb_legacy(hub, profile):
    """Move facts that older versions still append to profile.md into the inbox topic.

    Returns how many new facts were moved. Facts already in the layered files are skipped.
    """
    if not active(hub):
        return 0
    state = load_state(hub)
    seen = set(state.get('legacy_ids') or [])
    try:
        text = Path(profile).read_text(encoding='utf-8-sig')
    except (OSError, UnicodeDecodeError):
        return 0
    fresh = [fact_text(line) for line in text.splitlines()
             if fact_text(line) and fact_id(fact_text(line)) not in seen]
    if not fresh:
        return 0
    known = facts(hub, profile)
    path, label = target_path(hub, f'topics/{INBOX}')
    current = path.read_text(encoding='utf-8-sig') if path.exists() else new_file_text(label)
    moved = 0
    for body in fresh:
        seen.add(fact_id(body))
        if duplicate_of(body, known):
            continue
        current = append_line(current, f'- {body}')
        known.append({'id': fact_id(body), 'file': label, 'text': body, 'path': path})
        moved += 1
    if moved:
        write_atomic(path, current)
    state['legacy_ids'] = sorted(seen)
    save_state(hub, state)
    return moved


def background_text(hub, profile, limit=6000):
    """Background for the cloud digest: core and topics, never private."""
    if not active(hub):
        try:
            return Path(profile).read_text(encoding='utf-8-sig').strip()[:limit]
        except (OSError, UnicodeDecodeError):
            return ''
    parts = []
    for label, path in files(hub):
        if label.startswith('private/'):
            continue
        try:
            parts.append(path.read_text(encoding='utf-8-sig').strip())
        except (OSError, UnicodeDecodeError):
            continue
    return '\n\n'.join(parts)[:limit]
