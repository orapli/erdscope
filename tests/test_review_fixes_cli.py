"""Regression tests for CLI/config fixes from the 2026-12 code review:
the title is HTML-escaped and never re-scanned as a placeholder, only one
output may go to stdout, intermediate merges don't repeat warnings, and
`relations:` entries get the same key/type checks as `tables:`."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ERD = ROOT / 'erd.py'
DEMO_DB = ROOT / 'examples' / 'demo_shop.db'


def run(args, cwd):
    return subprocess.run([sys.executable, str(ERD)] + args, cwd=cwd,
                          capture_output=True, text=True, encoding='utf-8')


def write(path, text):
    Path(path).write_text(text, encoding='utf-8')


class TitleIsEscaped(unittest.TestCase):
    def test_markup_and_placeholder_in_title_stay_literal(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / 'c.json', json.dumps({
                'engine': 'sqlite', 'database': str(DEMO_DB),
                'title': 'R&D </title><script>x()</script> __DATA_JSON__'}))
            r = run(['--config', 'c.json', '-o', 'out.html'], tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            html = (Path(tmp) / 'out.html').read_text(encoding='utf-8')
            head = html.split('</title>', 1)[0]
            self.assertIn('R&amp;D &lt;/title&gt;&lt;script&gt;x()&lt;/script&gt; __DATA_JSON__', head)
            self.assertNotIn('<script>x()', html)
            # the placeholder text in the title was not replaced by the data
            self.assertNotIn('"tables"', head)


class SingleStdoutOutput(unittest.TestCase):
    def test_two_outputs_to_stdout_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = run(['demo', '--no-open', '--no-html', '--emit-json', '-', '--emit-dbml', '-'], tmp)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('--emit-json and --emit-dbml all write to stdout', r.stderr)
            self.assertEqual(r.stdout, '')

    def test_one_output_to_stdout_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = run(['demo', '--no-open', '--no-html', '--emit-json', '-', '--emit-dbml', 'x.dbml'], tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            json.loads(r.stdout)


class MergeWarningsPrintedOnce(unittest.TestCase):
    def test_conflict_warning_is_not_repeated_per_merge_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / 'a.dbml', 'Table users {\n  id integer [pk]\n}\n'
                  'Table posts {\n  id integer [pk]\n  user_id integer\n}\n')
            write(Path(tmp) / 'b.dbml', 'Table users {\n  id bigint [pk]\n}\n')
            write(Path(tmp) / 'c.json', json.dumps({
                'sources': [{'id': 'a', 'type': 'dbml', 'path': 'a.dbml'},
                            {'id': 'b', 'type': 'dbml', 'path': 'b.dbml'}],
                'tables': {'tags': {'columns': [{'name': 'id', 'type': 'integer'}]}},
                'relations': [{'table': 'posts', 'column': 'user_id', 'references': 'users'}]}))
            r = run(['--config', 'c.json', '--no-html', '--emit-json', 'o.json'], tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            conflicts = [l for l in r.stderr.splitlines() if 'users.id.type has conflicting' in l]
            self.assertEqual(len(conflicts), 1, r.stderr)


class RelationsAreValidated(unittest.TestCase):
    def _run_relation(self, relation):
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp) / 'c.json', json.dumps({
                'engine': 'sqlite', 'database': str(DEMO_DB),
                'relations': [relation]}))
            return run(['--config', 'c.json', '--no-html', '--emit-json', 'o.json'], tmp)

    def test_unknown_key_is_rejected(self):
        r = self._run_relation({'table': 'orders', 'column': 'user_id',
                                'references': 'users', 'nmae': 'buyer'})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown key(s): 'nmae'", r.stderr)

    def test_string_boolean_is_rejected(self):
        r = self._run_relation({'table': 'orders', 'column': 'user_id',
                                'references': 'users', 'one_to_one': 'false'})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('one_to_one` must be true or false', r.stderr)

    def test_valid_relation_still_accepted(self):
        r = self._run_relation({'table': 'orders', 'column': 'user_id',
                                'references': 'users', 'name': 'buyer', 'one_to_one': False})
        self.assertEqual(r.returncode, 0, r.stderr)



class DemoNoHtmlOpensNothing(unittest.TestCase):
    def test_no_browser_tab_for_a_page_that_was_never_written(self):
        import importlib.util
        import os
        import webbrowser
        from unittest import mock
        spec = importlib.util.spec_from_file_location('erd_demo_open', ERD)
        erd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(erd)
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(webbrowser, 'open') as opened, \
                mock.patch.object(sys, 'stdout'), mock.patch.object(sys, 'stderr'):
            os.chdir(tmp)
            try:
                with mock.patch.object(sys, 'argv', ['erd.py', 'demo', '--no-html',
                                                     '--emit-json', 'o.json']):
                    erd.main()
            finally:
                os.chdir(cwd)
        opened.assert_not_called()


if __name__ == '__main__':
    unittest.main()
