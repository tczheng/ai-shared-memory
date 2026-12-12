"""Read-only labels from Orca for sessions that ran inside it.

Orca is a shell around the CLI agents: each agent still writes its own session
file (Codex under CODEX_HOME, Claude Code under its config folder), and those
files are what gets archived. Orca's own copy of the chat is never read as a
transcript, so a conversation is stored once. From Orca's session store we only
take which native session ran in Orca, whether an Orca bot ran it, and its name.
"""
from contextlib import closing
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

import platform_support as plat

STORE = 'agent-session-domain.db'
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)
# Orca provider name -> app name used by the collector.
PROVIDERS = {'codex': 'Codex', 'claude': 'Claude Code'}


def _records(path):
    with tempfile.TemporaryDirectory(prefix='ai-memory-orca-') as folder:
        copy = Path(folder) / STORE
        shutil.copyfile(path, copy)
        for suffix in ('-wal', '-shm'):
            extra = Path(str(path) + suffix)
            if extra.exists():
                shutil.copyfile(extra, Path(str(copy) + suffix))
        with closing(sqlite3.connect(copy.as_uri() + '?mode=ro', uri=True, timeout=2)) as conn:
            return [row[0] for row in conn.execute('SELECT record_json FROM agent_session_records')]


def sessions():
    """{(app, native id): {'bot': bool, 'name': str}} for sessions Orca has run. Empty when Orca is absent."""
    store = next((base / STORE for base in plat.orca_dirs() if (base / STORE).is_file()), None)
    if store is None:
        return {}
    try:
        rows = _records(store)
    except (OSError, sqlite3.Error):
        return {}
    result = {}
    for raw in rows:
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        app = PROVIDERS.get(str(record.get('provider') or ''))
        if not app:
            continue
        launch = str(record.get('launchDirectory') or '').replace('\\', '/').rstrip('/') + '/'
        info = {'bot': '/.orca/bots/' in launch, 'name': str(record.get('conversationName') or '')[:100]}
        for link in record.get('providerHandleChain') or []:
            handle = link.get('handle') if isinstance(link, dict) else None
            if not isinstance(handle, dict):
                continue
            native = handle.get('threadId') or handle.get('sessionId') or handle.get('nativeId') or handle.get('id')
            if native:
                result[(app, str(native).lower())] = info
    return result


def native_id(app, source):
    """The id Orca knows a collected session by: the UUID at the end of the file name."""
    stem = Path(str(source).replace('\\', '/')).stem
    match = UUID.search(stem)
    return match.group(0).lower() if match else stem.lower()


def tag(manifest):
    """Mark manifest entries that ran in Orca. Returns how many entries changed."""
    known = sessions()
    if not known:
        return 0
    changed = 0
    for meta in manifest.values():
        if meta.get('app') not in PROVIDERS.values():
            continue
        info = known.get((meta['app'], native_id(meta['app'], meta.get('source', ''))))
        if info is None:
            continue
        before = (meta.get('surface'), meta.get('origin'))
        meta['surface'] = 'Orca'
        if info['bot']:
            meta['origin'] = 'bot'
        if (meta.get('surface'), meta.get('origin')) != before:
            changed += 1
    return changed
