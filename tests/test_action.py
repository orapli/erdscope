"""The GitHub Action (action.yml + action/schema_pr.py), run against a real git
repository and a stand-in for the GitHub API."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'action' / 'schema_pr.py'

BASE = 'model User {\n  id Int @id\n  email String\n}\n'
HEAD = BASE.replace('  email String\n', '  email String\n  orders Order[]\n') + (
    'model Order {\n  id Int @id\n  userId Int\n  user User @relation(fields: [userId], references: [id])\n}\n')


class Api(BaseHTTPRequestHandler):
    def _handle(self):
        size = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(size)) if size else None
        s = self.server
        s.calls.append((self.command, self.path))
        status, reply = 200, {}
        if self.path == '/user':
            status = 403
        elif s.read_only and self.command != 'GET':
            status = 403
        elif '/compare/' in self.path:
            reply = {'merge_base_commit': {'sha': s.merge_base}}
        elif self.command == 'GET':
            reply = s.comments
        elif self.command == 'POST':
            s.comments.append({'id': len(s.comments) + 1, 'user': {'type': 'Bot', 'login': 'b'}, **body})
        elif self.command == 'PATCH':
            next(c for c in s.comments if c['id'] == int(self.path.rsplit('/', 1)[1])).update(body)
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(reply).encode())

    do_GET = do_POST = do_PATCH = _handle

    def log_message(self, *args):
        pass


@unittest.skipIf(os.name == 'nt' or not shutil.which('git'), 'needs git and a POSIX runner')
class TestAction(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.repo = self.dir / 'repo'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.api = HTTPServer(('127.0.0.1', 0), Api)
        self.api.calls, self.api.comments, self.api.read_only, self.api.merge_base = [], [], False, ''
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)

    def git(self, *args):
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', *args], cwd=self.repo,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        self.git('add', '-A')
        self.git('commit', '-qm', 'x', '--allow-empty')
        return self.git('rev-parse', 'HEAD')

    def pull_request(self, base_files, head_files):
        """main moves on after the branch; HEAD is the test merge commit."""
        self.base = self.commit(base_files)
        self.git('checkout', '-qb', 'topic')
        self.head = self.commit(head_files)
        self.git('checkout', '-q', 'main')
        self.main = self.commit({'unrelated.txt': 'x'})
        self.git('merge', '-q', '--no-ff', '--no-edit', 'topic')
        self.merge = self.git('rev-parse', 'HEAD')
        self.event = {'pull_request': {'number': 7, 'base': {'sha': self.base}, 'head': {'sha': self.head}}}

    def run_step(self, step, event_name='pull_request', **inputs):
        event, output = self.dir / 'event.json', self.dir / 'output'
        event.write_text(json.dumps(self.event))
        output.write_text('')
        env = {k: v for k, v in os.environ.items() if not k.startswith(('GITHUB_', 'INPUT_', 'RUNNER_'))}
        env.update({'GITHUB_EVENT_PATH': str(event), 'GITHUB_EVENT_NAME': event_name, 'GITHUB_OUTPUT': str(output),
                    'GITHUB_REPOSITORY': 'o/r', 'GITHUB_SHA': self.merge, 'RUNNER_TEMP': str(self.dir),
                    'GITHUB_API_URL': f'http://127.0.0.1:{self.api.server_port}', 'INPUT_TOKEN': 'secret',
                    'GITHUB_STEP_SUMMARY': str(self.dir / 'summary.md'), 'no_proxy': '*',
                    **{f'INPUT_{k}': v for k, v in inputs.items()}})
        r = subprocess.run([sys.executable, str(SCRIPT), step], cwd=self.repo, env=env, capture_output=True, text=True)
        if step == 'compare':
            self.out = dict(line.split('=', 1) for line in output.read_text().splitlines())
        return r

    def compare(self, **inputs):
        r = self.run_step('compare', **inputs)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return Path(self.out['markdown']).read_text(encoding='utf-8')

    def comment(self, **inputs):
        return self.run_step('comment', CHANGED=self.out['changed'], MARKDOWN=self.out['markdown'],
                             BASE_SHA=self.out['base'], **inputs)

    def test_models_are_compared_without_a_database(self):
        self.pull_request({'prisma/schema.prisma': BASE}, {'prisma/schema.prisma': HEAD})
        text = self.compare()
        self.assertEqual((self.out['changed'], self.out['base']), ('true', self.main))
        self.assertIn('**1 table added, 1 table changed**', text)
        self.assertIn('```mermaid\nerDiagram\n', text)
        self.assertIn('"diff": "added"', Path(self.out['html']).read_text(encoding='utf-8'))
        self.assertEqual((self.dir / 'summary.md').read_text(encoding='utf-8').strip(), text.strip())
        self.assertEqual(len(self.git('worktree', 'list').splitlines()), 1)
        self.assertEqual(self.git('status', '--porcelain'), '')

    def test_head_checkout_uses_the_merge_base(self):
        self.pull_request({'schema.prisma': BASE}, {'schema.prisma': HEAD})
        self.git('checkout', '-q', self.head)
        self.api.merge_base = self.base
        self.compare()
        self.assertEqual(self.out['base'], self.base)

    def test_shallow_clone_fetches_the_base(self):
        self.pull_request({'schema.prisma': BASE}, {'schema.prisma': HEAD})
        self.git('config', 'uploadpack.allowAnySHA1InWant', 'true')
        origin, self.repo = self.repo, self.dir / 'clone'
        subprocess.run(['git', 'clone', '-q', '--depth=1', origin.as_uri(), str(self.repo)], check=True,
                       capture_output=True)
        self.compare()
        self.assertEqual((self.out['changed'], self.out['base']), ('true', self.main))

    def test_rails_schema_rb_is_found(self):
        rb = ('ActiveRecord::Schema[7.1].define(version: 1) do\n  create_table "users", force: :cascade do |t|\n'
              '    t.string "name"\n%s  end\nend\n')
        self.pull_request({'db/schema.rb': rb % ''}, {'db/schema.rb': rb % '    t.integer "age"\n'})
        self.assertIn('column `age` `integer` added', self.compare())

    def test_base_snapshot_comes_from_the_base_commit(self):
        def lock(schema):
            (self.dir / 's.prisma').write_text(schema)
            return subprocess.run([sys.executable, str(ROOT / 'erd.py'), '--models', str(self.dir / 's.prisma'),
                                   '--no-config', '--no-html', '--emit-json', '-'],
                                  check=True, capture_output=True, text=True).stdout
        self.pull_request({'app/lock.json': lock(BASE), 'app/schema.prisma': BASE},
                          {'app/lock.json': lock(HEAD), 'app/schema.prisma': HEAD})
        self.assertIn('1 table added', self.compare(BASE_SNAPSHOT='lock.json', WORKING_DIRECTORY='app',
                                                    ARGS='--models schema.prisma'))

    def test_schema_new_in_this_pull_request(self):
        self.pull_request({'a.txt': ''}, {'db/schema.prisma': BASE})
        text = self.compare(ARGS='--models db/schema.prisma')
        self.assertIn('1 table added', text)
        self.assertIn('No schema could be read from the base commit', text)

    def test_unreadable_schema_fails_instead_of_reporting_a_difference(self):
        self.pull_request({'a.txt': ''}, {'b.txt': ''})
        r = self.run_step('compare', ARGS='--models nowhere')
        self.assertEqual(r.returncode, 1)
        self.assertIn('::error title=erdscope::', r.stdout)
        self.assertEqual(self.out, {})

    def test_refused_setups(self):
        self.pull_request({'schema.prisma': BASE}, {'schema.prisma': HEAD})
        for hint, kwargs in (('on: pull_request', {'event_name': 'pull_request_target'}),
                             ('base-snapshot', {'ARGS': 'postgres://u@h/db'}),
                             ('not valid', {'ARGS': "--only 'x"})):
            r = self.run_step('compare', **kwargs)
            self.assertEqual(r.returncode, 1, kwargs)
            self.assertIn(hint, r.stdout)

    def test_adapter_plugins_do_not_see_the_token(self):
        plugin = 'import os\nassert "INPUT_TOKEN" not in os.environ and "GITHUB_TOKEN" not in os.environ\n'
        files = {'plugin.py': plugin, 'schema.prisma': BASE}
        self.pull_request(files, {'schema.prisma': HEAD})
        self.assertIn('1 table added', self.compare(ARGS='--adapter plugin.py --models .'))

    def test_one_comment_is_kept_up_to_date(self):
        self.pull_request({'schema.prisma': BASE}, {'schema.prisma': HEAD})
        self.api.comments.append({'id': 1, 'user': {'type': 'User', 'login': 'someone'},
                                  'body': '<!-- erdscope-schema-diff: -->\nmine'})
        self.compare()
        self.comment(ARTIFACT_URL='https://example.com/a')
        self.comment()
        self.assertEqual(len(self.api.comments), 2)
        body = self.api.comments[1]['body']
        self.assertIn('erDiagram', body)
        self.assertIn(self.head[:7], body)
        self.out['changed'] = 'false'
        self.comment()
        self.assertEqual(len(self.api.comments), 2)
        self.assertIn('no longer changes the schema', self.api.comments[1]['body'])
        self.assertTrue(self.api.comments[0]['body'].endswith('mine'))

    def test_no_comment_without_a_schema_change(self):
        self.pull_request({'schema.prisma': BASE}, {'readme.md': 'x'})
        self.compare()
        self.assertEqual(self.out['changed'], 'false')
        self.assertEqual(self.comment().returncode, 0)
        self.assertEqual(self.api.comments, [])

    def test_read_only_token_warns_but_passes(self):
        self.pull_request({'schema.prisma': BASE}, {'schema.prisma': HEAD})
        self.compare()
        self.api.read_only = True
        r = self.comment()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('pull-requests: write', r.stdout)


class TestActionYml(unittest.TestCase):
    def test_it_is_valid_yaml(self):
        try:
            import yaml
        except ImportError:
            self.skipTest('needs PyYAML')
        doc = yaml.safe_load((ROOT / 'action.yml').read_text(encoding='utf-8'))
        self.assertEqual(doc['runs']['using'], 'composite')
        for name, spec in doc['inputs'].items():
            self.assertIsInstance(spec['description'], str, name)
            self.assertIsInstance(spec.get('default', ''), str, name)
        for step in doc['runs']['steps']:
            self.assertTrue('uses' in step or {'run', 'shell'} <= set(step), step)

    def test_every_input_variable_is_wired(self):
        yml = (ROOT / 'action.yml').read_text(encoding='utf-8')
        used = set(re.findall(r"env_input\(['\"](\w+)", SCRIPT.read_text(encoding='utf-8')))
        self.assertEqual(used, set(re.findall(r'INPUT_(\w+):', yml)))


if __name__ == '__main__':
    unittest.main()
