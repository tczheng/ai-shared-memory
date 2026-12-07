"""Read user-visible conversation messages from Devin Desktop's ACP cache."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile


def revision(path):
    parts = []
    for source in (path, Path(str(path) + '-wal')):
        try:
            stat = source.stat()
            parts.append(f'{stat.st_size}/{stat.st_mtime_ns}')
        except FileNotFoundError:
            parts.append('-')
    return ':'.join(parts)


def _select(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
        return conn.execute(
            "SELECT kind, payload FROM messages WHERE kind IN "
            "('user_message','agent_message') ORDER BY position"
        ).fetchall()


def read_messages(path, fallback, clean, source_time):
    try:
        rows = _select(path)
    except sqlite3.OperationalError as exc:
        # Read-only directories can prevent SQLite from opening the WAL index.
        if 'open' not in str(exc).lower() and 'readonly' not in str(exc).lower():
            raise
        with tempfile.TemporaryDirectory() as folder:
            before = revision(path)
            copy = Path(folder) / path.name
            shutil.copyfile(path, copy)
            wal = Path(str(path) + '-wal')
            if wal.exists():
                shutil.copyfile(wal, Path(str(copy) + '-wal'))
            if revision(path) != before:
                raise OSError('Devin cache changed during copy; retry next sync')
            rows = _select(copy)
    messages = []
    for kind, payload in rows:
        item = json.loads(payload)
        pieces = []
        when = None
        for part in item.get('content', []):
            content = part.get('content', {})
            if content.get('type') == 'text' and isinstance(content.get('text'), str):
                pieces.append(content['text'])
                meta = part.get('_meta') or {}
                when = when or meta.get('cognition.ai/createdAtMs') or meta.get('cognition.ai/timestamp')
        text = clean(''.join(pieces))
        if text:
            messages.append({'role': 'user' if kind == 'user_message' else 'assistant',
                             'time': source_time(when, fallback), 'text': text})
    return messages
