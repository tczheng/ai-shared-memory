"""Project status files in the shared folder, and confirmed edits to them and to the shared profile."""
from datetime import datetime
from pathlib import Path
import re

import sync_memory as collector
import memory_store

SECTIONS = ('目标', '现状', '已做决定', '下一步', '交接记录')
# These sections describe the present, so a confirmed update replaces them. The others only grow.
REPLACED = ('目标', '现状', '下一步')
PROFILE_SECTION = '补充事实'
README = 'README.md'
HEADING = re.compile(r'^## +(.+?)[ \t]*$', re.M)
STAMP = re.compile(r'^最后更新 .*$', re.M)
CONFLICT = re.compile(r'^(?P<base>.+?)(?: \(\d+\)|[ _-]+(?:conflict|冲突).*|\[conflict\].*)$', re.I)
GUIDE = '''# 项目状态

这个文件夹由「AI 记忆同步」和各个 AI 共同维护。每个正在进行的项目一个 Markdown 文件，文件名就是项目名。
换一个 AI 继续工作时，让它先读对应的项目文件。

每个文件固定五个小节：

- 目标：这个项目要达成什么。
- 现状：现在做到哪一步。
- 已做决定：已经定下来、不需要再讨论的事，每条一行。
- 下一步：接下来要做什么。
- 交接记录：每次有实质进展后追加一条，不超过 5 行，写明日期、所用软件、完成了什么、结论和下一步。

可以直接编辑这些文件。本说明文件和以下划线开头的文件不会被当作项目。
'''


def folder(hub):
    return Path(hub) / 'projects'


def today():
    return datetime.now(collector.TZ).strftime('%Y-%m-%d')


def ensure(hub):
    path = folder(hub)
    path.mkdir(parents=True, exist_ok=True)
    try:
        with (path / README).open('x', encoding='utf-8') as handle:
            handle.write(GUIDE)
    except FileExistsError:
        pass


def is_project(path):
    return path.suffix == '.md' and path.name != README and not path.name.startswith(('_', '.'))


def safe_name(name):
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', ' ', str(name))
    return re.sub(r'\s+', ' ', value).strip(' .')[:60]


def template(name):
    return f'# {name}\n\n最后更新 {today()}\n\n' + '\n\n'.join(f'## {section}' for section in SECTIONS) + '\n'


def list_projects(hub):
    result = []
    base = folder(hub)
    if not base.is_dir():
        return result
    for path in sorted(base.iterdir(), key=lambda p: p.name.casefold()):
        if not is_project(path):
            continue
        try:
            stat = path.stat()
            text = path.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeDecodeError):
            continue
        result.append({'name': path.stem, 'path': path, 'text': text, 'mtime': stat.st_mtime,
                       'mark': f'{path.name}/{stat.st_size}/{stat.st_mtime_ns}'})
    return result


def conflicts(hub, profile):
    """Copies that a file-sync client left behind after two computers edited the same file."""
    found = []
    for base in (folder(hub), Path(profile).parent):
        if not base.is_dir():
            continue
        stems = {p.stem for p in base.iterdir() if p.suffix == '.md'}
        for stem in sorted(stems):
            match = CONFLICT.match(stem)
            if match and match['base'].strip() in stems and (base != Path(profile).parent
                                                           or match['base'].strip() == Path(profile).stem):
                found.append(str(base / (stem + '.md')))
    return found


def split(text):
    """Return the text before the first section and a list of [heading, body]."""
    matches = list(HEADING.finditer(text))
    if not matches:
        return text, []
    sections = []
    for number, match in enumerate(matches):
        end = matches[number + 1].start() if number + 1 < len(matches) else len(text)
        sections.append([match.group(1), text[match.end():end].strip('\n')])
    return text[:matches[0].start()], sections


def join(preamble, sections):
    parts = [preamble.strip('\n')] if preamble.strip() else []
    parts += [f'## {heading}\n\n{body}'.rstrip() for heading, body in sections]
    return '\n\n'.join(parts) + '\n'


def section_body(text, heading):
    return next((body for name, body in split(text)[1] if name == heading), '')


def brief(project, limit=1200):
    """The parts of a project file a newcomer needs first, within a size limit."""
    _, sections = split(project['text'])
    lines = [f'### {project["name"]}', '']
    for heading in SECTIONS:
        body = next((b for name, b in sections if name == heading), '').strip()
        if not body:
            continue
        if heading in ('已做决定', '交接记录'):
            # The newest entries are appended last.
            body = '\n'.join(body.splitlines()[-6:])
        lines += [f'{heading}：', body[:limit // 3], '']
    if len(lines) == 2:
        lines += [project['text'].strip()[:limit], '']
    return '\n'.join(lines)[:limit].rstrip() + '\n'


def source_note(item):
    sources = item.get('sources') or []
    if not sources:
        return ''
    first = sources[0]
    more = f' 等 {len(sources)} 个对话' if len(sources) > 1 else ''
    return f'（来源：{first.get("app", "")} {str(first.get("date", ""))[:10]}{more}）'


def describe(item):
    if item.get('target') == 'profile':
        where = item.get('file') or ''
        return '共用背景' + (f' · {where}' if where else '')
    return f'{safe_name(item.get("project", ""))} · {item.get("section", "")}'


def _save(path, previous, updated, backups):
    if previous:
        stamp = datetime.now(collector.TZ).strftime('%Y%m%d-%H%M%S')
        collector.write_atomic(Path(backups) / f'{path.stem}-{stamp}.md', previous)
        # Another computer or an AI may have edited the file since it was read.
        if path.read_text(encoding='utf-8-sig') != previous:
            raise RuntimeError(f'{path.name} 刚被修改过，请稍后再试')
    collector.write_atomic(path, updated)
    return path


def _dated(item, one_line):
    if re.match(r'^\d{4}-\d{2}-\d{2}', one_line):
        return one_line
    sources = item.get('sources') or []
    day = str(sources[0].get('date', ''))[:10] if sources else ''
    return f'{day or today()}：{one_line}'


def apply_fact(hub, profile, item, backups):
    """Write one background fact: replace the fact it updates, or add it to the right file."""
    one_line = _dated(item, re.sub(r'\s*\n\s*', ' ', str(item.get('text', '')).strip()))
    line = f'- {one_line}{source_note(item)}'
    known = memory_store.facts(hub, profile)
    old = next((f for f in known if f['id'] == item.get('replaces')), None) if item.get('action') == 'update' else None
    if old is not None:
        path = Path(old['path'])
        previous = path.read_text(encoding='utf-8-sig')
        lines = previous.split('\n')
        at = next((i for i, value in enumerate(lines)
                   if memory_store.fact_text(value) and memory_store.fact_id(memory_store.fact_text(value)) == old['id']), None)
        if at is None:
            raise RuntimeError(f'{path.name} 刚被修改过，请稍后再试')
        lines[at] = line
        return _save(path, previous, '\n'.join(lines), backups)
    if not memory_store.active(hub):
        return None  # handled by the profile.md branch of apply()
    path, label = memory_store.target_path(hub, item.get('file'))
    if label == 'core' and memory_store.core_size(hub) + len(line) > memory_store.CORE_LIMIT:
        path, label = memory_store.target_path(hub, 'topics/' + memory_store.INBOX)
    previous = path.read_text(encoding='utf-8-sig') if path.exists() else ''
    if one_line in previous:
        return None
    base = previous or memory_store.new_file_text(label)
    return _save(path, previous, memory_store.append_line(base, line), backups)


def apply(hub, profile, item, backups):
    """Write one confirmed suggestion. Returns the file changed, or None if it already said so."""
    text = str(item.get('text', '')).strip()
    if not text:
        return None
    note = source_note(item)
    if item.get('target') == 'profile' and (memory_store.active(hub) or item.get('action') == 'update'):
        changed = apply_fact(hub, profile, item, backups)
        if changed is not None or memory_store.active(hub):
            return changed
    if item.get('target') == 'profile':
        path, heading = Path(profile), PROFILE_SECTION
        previous = path.read_text(encoding='utf-8-sig') if path.exists() else ''
    else:
        name = safe_name(item.get('project', ''))
        if not name:
            raise ValueError('建议里没有项目名')
        path = folder(hub) / (name + '.md')
        heading = item.get('section') if item.get('section') in SECTIONS else '交接记录'
        previous = path.read_text(encoding='utf-8-sig') if path.exists() else ''
    preamble, sections = split(previous or (template(path.stem) if item.get('target') != 'profile' else ''))
    section = next((s for s in sections if s[0] == heading), None)
    if section is None:
        section = [heading, '']
        sections.append(section)
    one_line = re.sub(r'\s*\n\s*', ' ', text)
    if heading in REPLACED:
        if section[1].strip().startswith(text):
            return None
        section[1] = text + ('\n\n' + note if note else '')
    else:
        if one_line in section[1]:
            return None
        section[1] = (section[1].rstrip() + '\n' if section[1].strip() else '') + f'- {one_line}{note}'
    updated = join(STAMP.sub('最后更新 ' + today(), preamble, count=1), sections)
    if previous:
        stamp = datetime.now(collector.TZ).strftime('%Y%m%d-%H%M%S')
        collector.write_atomic(Path(backups) / f'{path.stem}-{stamp}.md', previous)
        # Another computer or an AI may have edited the file since it was read.
        if path.read_text(encoding='utf-8-sig') != previous:
            raise RuntimeError(f'{path.name} 刚被修改过，请稍后再试')
    collector.write_atomic(path, updated)
    return path
