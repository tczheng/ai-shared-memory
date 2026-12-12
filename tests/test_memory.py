"""Offline checks with a disposable hub. No local session collection."""
import tempfile
import unittest
from pathlib import Path

import distill
import memory_store as memory


class MemoryTests(unittest.TestCase):
    def test_enable_preserves_profile_and_excludes_private_from_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = Path(tmp)
            profile = hub / 'profile.md'
            profile.write_text('- Legacy note', encoding='utf-8')
            draft = hub / 'memory-draft'
            for name, text in [('core', 'Core note'), ('topics/widgets', 'Topic note'),
                               ('private/fixture', 'Private note')]:
                path = draft / (name + '.md')
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('- ' + text, encoding='utf-8')
            self.assertTrue(memory.draft_ready(hub))
            self.assertEqual(memory.enable(hub, profile), 'enabled')
            self.assertEqual(memory.enable(hub, profile), 'already')
            self.assertEqual(profile.read_text(encoding='utf-8'), '- Legacy note')
            digest = memory.background_text(hub, profile)
            self.assertIn('Core note', digest)
            self.assertIn('Topic note', digest)
            self.assertNotIn('Private note', digest)

    def test_progress_handles_old_and_new_sync_records(self):
        self.assertEqual(distill.read_point([]), (None, False))
        self.assertEqual(distill.read_point(['old']), (None, True))
        values = ['old', 'b@2026-01-03T00:00:00Z', 'a@2026-01-02T00:00:00Z']
        when, legacy = distill.read_point(values)
        self.assertFalse(legacy)
        self.assertEqual(when.day, 3)
        self.assertEqual(distill.done_hashes(values), {'old', 'a', 'b'})

    def test_public_defaults_require_opt_in(self):
        config = distill.settings({})
        self.assertFalse(config['enabled'])
        self.assertFalse(config['auto_accept'])
