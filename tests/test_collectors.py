"""Synthetic provider records only."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import distill
import orca_tags
import sync_memory as collector


class CollectorTests(unittest.TestCase):
    def test_claude_code_ignores_sidechains(self):
        record = {'type': 'user', 'message': {'role': 'user', 'content': 'Test the widget'}}
        side = dict(record, isSidechain=True, message={'content': 'Auxiliary task'})
        data = '\n'.join(map(json.dumps, [record, side]))
        _, messages, errors = collector.parse_jsonl(data, 'Claude Code', '2026-01-01')
        self.assertEqual(errors, 0)
        self.assertEqual([m['text'] for m in messages], ['Test the widget'])

    def test_gemini_cli_handles_text_parts(self):
        data = {'messages': [{'type': 'user', 'content': 'Test the widget'},
                             {'type': 'gemini', 'content': [{'text': 'One'}, {'text': 'Two'}]}]}
        _, messages, _ = collector.parse_gemini_cli(json.dumps(data), '2026-01-01')
        self.assertEqual([(m['role'], m['text']) for m in messages],
                         [('user', 'Test the widget'), ('assistant', 'One\nTwo')])

    def test_orca_tags_and_filters_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            record = {'provider': 'claude', 'launchDirectory': '/fixture/.orca/bots/demo',
                      'providerHandleChain': [{'handle': {'sessionId': 'abc'}}]}
            db = sqlite3.connect(base / orca_tags.STORE)
            try:
                db.execute('CREATE TABLE agent_session_records (record_json TEXT)')
                db.execute('INSERT INTO agent_session_records VALUES (?)', (json.dumps(record),))
                db.commit()
            finally:
                db.close()
            meta = {'app': 'Claude Code', 'source': 'abc.jsonl', 'latest': distill.now().isoformat(),
                    'hash': 'fixture'}
            with patch.object(orca_tags.plat, 'orca_dirs', return_value=[base]):
                self.assertEqual(orca_tags.tag({'a': meta}), 1)
                self.assertEqual(orca_tags.tag({'a': meta}), 0)
            self.assertEqual((meta['surface'], meta['origin']), ('Orca', 'bot'))
            view = base / 'shared-view'
            view.mkdir()
            records = {'a': meta, 'b': dict(meta, origin='human')}
            (view / 'catalog.json').write_text(json.dumps({'conversations': records}), encoding='utf-8')
            items = distill.backlog(base, base, {'days': 5})
            self.assertEqual([key for key, _ in items], ['b'])

    def test_fork_only_skips_common_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'archive'
            archive.mkdir()
            prefix = '## user · 2026-01-01\nCheck the widget\n## assistant · 2026-01-02\nOK\n'
            for name, suffix in [('original', 'Keep it'), ('fork', 'Replace it')]:
                (archive / (name + '.md')).write_text(
                    prefix + '## user · 2026-01-03\n' + suffix, encoding='utf-8')
            self.assertEqual(distill.copied_turns(tmp, 'fork', 'original'), 2)
