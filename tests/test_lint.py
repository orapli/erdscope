"""--lint: rules, scope (which source can answer which rule), ignores, CLI wiring."""
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)


def col(name, type_='bigint', primary=False, nullable=False):
    return {'name': name, 'type': type_, 'primary': primary, 'nullable': nullable}


def table(*columns, indexes=(), associations=()):
    return {'columns': list(columns), 'indexes': list(indexes),
            'associations': list(associations)}


def ix(*columns, unique=False, **extra):
    return {'name': 'ix', 'columns': list(columns), 'unique': unique, **extra}


def fk(column, target, type_='belongs_to', **extra):
    return {'type': type_, 'name': target, 'target': target, 'foreign_key': column, **extra}


ID = col('id', primary=True)


def lint(tables, provider='postgres', physical=None):
    names = set(tables) if physical is None else physical
    return [(f['rule'], f['table'], f.get('column')) for f in erd.lint_tables(
        tables, {'physical': {t: provider for t in names}, 'keyed': set(tables)})]


class TestRules(unittest.TestCase):
    def posts(self, *cols, **kw):
        return {'users': table(ID), 'posts': table(ID, *cols, **kw)}

    def test_clean_schema(self):
        self.assertEqual(lint(self.posts(col('user_id'), indexes=[ix('user_id')],
                                         associations=[fk('user_id', 'users')])), [])

    def test_primary_key_or_unique_not_null_key(self):
        t = {'a': table(col('x')), 'b': table(col('x'), indexes=[ix('x', unique=True)]),
             'c': table(col('x', nullable=True), indexes=[ix('x', unique=True)]),
             'd': table(col('x'), indexes=[ix('x', unique=True, _partial=True)])}
        self.assertEqual([x[1] for x in lint(t) if x[0] == 'missing-primary-key'], ['a', 'c', 'd'])

    def test_fk_needs_to_lead_an_index(self):
        for indexes, found in (([], True), ([ix('x', 'user_id')], True),
                               ([ix('user_id', 'x')], False)):
            got = lint(self.posts(col('user_id'), col('x'), indexes=indexes,
                                  associations=[fk('user_id', 'users')]))
            self.assertEqual(('fk-without-index', 'posts', 'user_id') in got, found, indexes)

    def test_primary_key_counts_as_an_index_by_its_first_column(self):
        t = {'a': table(ID), 'b': table(ID), 'a_b': table(
            col('a_id', primary=True), col('b_id', primary=True),
            associations=[fk('a_id', 'a'), fk('b_id', 'b')])}
        self.assertEqual(lint(t), [('fk-without-index', 'a_b', 'b_id')])

    def test_polymorphic_id_may_follow_the_type_column(self):
        t = {'users': table(ID), 'notes': table(
            ID, col('on_id'), col('on_type', 'string'), indexes=[ix('on_type', 'on_id')],
            associations=[fk('on_id', 'ons', polymorphic=True)])}
        self.assertNotIn('fk-without-index', [x[0] for x in lint(t)])

    def test_foreign_key_of_the_other_table_is_not_ours(self):
        # Rails `has_one :profile, foreign_key: :id`: the column is on profiles
        t = {'users': table(ID, col('ref')), 'profiles': table(ID, associations=[
            fk('id', 'users', 'has_one')])}
        t['users']['associations'] = [fk('ref', 'profiles', 'has_one')]
        self.assertEqual(lint(t), [])

    def test_type_mismatch(self):
        def got(ours, provider='mysql', **extra):
            return ('fk-type-mismatch', 'posts', 'user_id') in lint(self.posts(
                col('user_id', ours), indexes=[ix('user_id')],
                associations=[fk('user_id', 'users', **extra)]), provider)
        self.assertTrue(got('integer'))
        self.assertTrue(got('string'))
        self.assertFalse(got('bigint'))
        self.assertFalse(got('integer', 'sqlite'))  # one storage class
        self.assertFalse(got('string', db_fk=True))  # may reference another unique column

    def test_isolated_ignores_self_relations_and_accepts_polymorphic(self):
        t = {'tree': table(ID, associations=[fk('id', 'tree')]),
             'poly': table(ID, associations=[fk('id', 'x', polymorphic=True)]), 'z': table(ID)}
        self.assertEqual([x[1] for x in lint(t) if x[0] == 'isolated-table'], ['tree', 'z'])

    def test_index_and_type_rules_skip_tables_known_only_from_code(self):
        t = self.posts(col('user_id', 'string'), associations=[fk('user_id', 'users')])
        self.assertEqual(lint(t, physical=set()), [])

    def test_scope_from_layers(self):
        layer = lambda kind, provider, *names: erd.make_provider_result(
            kind, provider, {n: {} for n in names})
        s = erd.lint_scope([layer('db', 'mysql', 'a'), layer('framework', 'rails', 'a', 'b'),
                            layer('schema', 'rails.schema', 'c'), layer('schema', 'dbml', 'd'),
                            layer('config', 'config', 'b', 'e')])
        self.assertEqual(s['physical'], {'a': 'mysql', 'c': 'rails.schema'})
        self.assertEqual(s['keyed'], {'a', 'c', 'd', 'e'})

    def test_input_is_not_mutated(self):
        t = self.posts(col('user_id'), associations=[fk('user_id', 'users')])
        before = json.dumps(t)
        lint(t)
        self.assertEqual(json.dumps(t), before)


class TestCli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.dir)
        db = sqlite3.connect('a.db')
        db.executescript('CREATE TABLE users(id INTEGER PRIMARY KEY);'
                         'CREATE TABLE posts(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id));'
                         'CREATE TABLE logs(msg TEXT);')
        db.close()

    def run_cli(self, *args):
        out, err, argv, code = io.StringIO(), io.StringIO(), sys.argv, 0
        sys.argv = ['erdscope', 'sqlite:///a.db', *args]
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                erd.main()
        except SystemExit as e:
            code = e.code
        finally:
            sys.argv = argv
        return code, out.getvalue(), err.getvalue()

    def findings(self, *args):
        code, out, _ = self.run_cli('--no-html', '--lint', '--lint-format', 'json', *args)
        self.assertEqual(code, 0)
        return [(f['rule'], f['table']) for f in json.loads(out)['findings']]

    ALL = [('isolated-table', 'logs'), ('missing-primary-key', 'logs'), ('fk-without-index', 'posts')]

    def test_report_and_marks(self):
        code, out, _ = self.run_cli('--lint', '-o', 'x.html')
        self.assertEqual(code, 0)
        self.assertIn('Lint: 2 warning(s), 1 info', out)
        self.assertIn('posts: user_id (references users)', out)
        self.assertIn('"lint": [{"rule": "fk-without-index"', Path('x.html').read_text(encoding='utf-8'))

    def test_html_without_lint_carries_no_marks(self):
        self.run_cli('-o', 'x.html')
        self.assertNotIn('"lint":', Path('x.html').read_text(encoding='utf-8'))

    def test_ignore_flag_and_config(self):
        self.assertEqual(self.findings(), self.ALL)
        self.assertEqual(self.findings('--lint-ignore', '*:log*'), self.ALL[2:])
        Path('.erdscope.json').write_text('{"lint_ignore": ["fk-without-index:posts"]}')
        self.assertEqual(self.findings(), self.ALL[:2])

    def test_filter_limits_the_report_not_the_judgement(self):
        self.assertEqual(self.findings('--only', 'posts'), self.ALL[2:])  # not "isolated"

    def test_exit_codes(self):
        self.assertEqual(self.run_cli('--no-html', '--lint', '--lint-fail')[0], 1)
        self.assertEqual(self.run_cli('--no-html', '--lint', '--lint-fail', '--lint-ignore',
                                      'missing-primary-key,fk-without-index')[0], 0)  # info only

    def test_usage_errors(self):
        for args, text in ((['--lint', '--lint-ignore', 'typo'], 'unknown lint rule'),
                           (['--lint-fail'], 'need --lint'),
                           (['--lint', '--emit-json', '-'], 'at most one output')):
            self.assertIn(text, str(self.run_cli(*args)[0]))
        self.assertEqual(self.run_cli('--lint', '--diff', 'x.json')[0], 2)


if __name__ == '__main__':
    unittest.main()
