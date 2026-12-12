import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PublicBuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.hub = self.home / 'hub'
        self.local = self.home / 'local'
        self.env = dict(os.environ, HOME=temp.name, USERPROFILE=temp.name,
                        APPDATA=temp.name, LOCALAPPDATA=temp.name, PYTHONUTF8='1')

    def cli(self, *args):
        return subprocess.check_output(
            [sys.executable, str(ROOT / 'bridge.py'), '--local-root', str(self.local), *args],
            env=self.env, encoding='utf-8', timeout=40)

    def test_import_merge_search_and_retention(self):
        file = self.home / 'conversations.json'
        messages = [{'sender': 'human', 'text': 'Inspect the synthetic widget.',
                     'created_at': '2025-01-01T08:00:00Z'}]
        def save():
            file.write_text(json.dumps([{'uuid':'fixture-widget','name':'Widget check',
                                         'chat_messages':messages}]), encoding='utf-8')
        def sync():
            report = json.loads(self.cli('--once','--no-publish','--shared-root',str(self.hub),
                                         '--import',str(file)))
            self.assertEqual(report['by_app'].get('Claude export'), 1)
        save()
        sync()
        messages.append({'sender':'assistant','text':'The ceramic widget passed.',
                         'created_at':'2025-01-02T08:00:00Z'})
        save()
        sync()
        sync()
        file.unlink()
        sync()
        self.assertIn('ceramic widget passed', self.cli('--search','ceramic widget'))
        self.assertEqual(len(list((self.local/'shared-view'/'archive').glob('*.md'))),1)

    @unittest.skipUnless(shutil.which('node'), 'requires Node.js')
    def test_extension_reads_project_with_writes_disabled(self):
        projects = self.hub / 'projects'
        projects.mkdir(parents=True)
        (self.hub/'profile.md').write_text('# Fixture',encoding='utf-8')
        (projects/'Widget.md').write_text('# Widget\n\n## 交接记录\n',encoding='utf-8')
        requests = [('initialize',{'protocolVersion':'2025-03-26'}),('tools/list',{}),
                    ('tools/call',{'name':'read_memory','arguments':{'source':'project','project':'Widget'}})]
        wire = ''.join(json.dumps({'jsonrpc':'2.0','id':i,'method':m,'params':p})+'\n'
                       for i,(m,p) in enumerate(requests))
        stdout = subprocess.check_output(
            ['node',str(ROOT/'claude-desktop'/'server'/'index.js')],input=wire,
            env=dict(self.env, AI_MEMORY_ROOT=str(self.hub), AI_HANDOFF='false'),
            encoding='utf-8',timeout=10)
        init,listing,reply = [json.loads(line)['result'] for line in stdout.splitlines()]
        self.assertEqual(init['protocolVersion'],'2025-03-26')
        self.assertNotIn('save_handoff',[t['name'] for t in listing['tools']])
        self.assertIn('交接记录',json.loads(reply['content'][0]['text'])['content'])
