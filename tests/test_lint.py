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

    def of(self, rule, tables, **kw):
        return [(t, c) for r, t, c in lint(tables, **kw) if r == rule]

    def messages(self, rule, tables):
        return [f['message'] for f in erd.lint_tables(
            tables, {'physical': dict.fromkeys(tables, 'postgres'), 'keyed': set(tables)}) if f['rule'] == rule]

    def test_redundant_index(self):
        def found(*indexes):
            return self.messages('redundant-index', {'t': table(
                ID, col('a'), col('b'), indexes=[{**i, 'name': f'i{n}'} for n, i in enumerate(indexes)])})
        self.assertEqual(found(ix('a'), ix('a', 'b')), ['i0 (a): i1 (a, b) covers it'])
        self.assertEqual(found(ix('a'), ix('a')), ['i1 (a): i0 (a) covers it'])
        self.assertEqual(found(ix('a'), ix('a', unique=True)), ['i0 (a): i1 (a) covers it'])
        self.assertEqual(found(ix('a', unique=True), ix('a', unique=True)), ['i1 (a): i0 is the same index'])
        self.assertEqual(found(ix('id')), ['i0 (id): the primary key covers it'])
        # these do a job of their own
        self.assertEqual(found(ix('b'), ix('a', 'b')), [])
        self.assertEqual(found(ix('a', unique=True), ix('a', 'b')), [])
        self.assertEqual(found(ix('a', _special=True), ix('a', 'b')), [])
        self.assertEqual(found(ix('a'), ix('a', 'b', _special=True)), [])

    def test_possible_foreign_key(self):
        self.assertEqual(self.of('possible-foreign-key', self.posts(col('user_id'))), [('posts', 'user_id')])
        for quiet in (self.posts(col('user_id'), associations=[fk('user_id', 'users')]),
                      self.posts(col('user_id', 'string')), self.posts(col('member_id'))):
            self.assertEqual(self.of('possible-foreign-key', quiet), [])
        inferred = self.posts(col('user_id'), associations=[fk('user_id', 'users', provenance='inferred')])
        self.assertEqual(self.of('possible-foreign-key', inferred), [('posts', 'user_id')])
        self.assertEqual(self.of('possible-foreign-key', self.posts(col('user_id')), physical=set()), [])

    def test_float_for_money(self):
        t = {'t': table(ID, col('unit_price', 'float'), col('taxRate', 'float'), col('fee', 'decimal'),
                        col('taxonomy', 'float'))}
        self.assertEqual(self.of('float-for-money', t), [('t', 'taxRate'), ('t', 'unit_price')])

    def test_inconsistent_naming(self):
        names = [col(n) for n in ('a_b', 'c_d', 'e_f', 'g_h', 'plain')]
        self.assertEqual(self.messages('inconsistent-naming', {'t': table(*names, col('iJ'))}),
                         ['iJ: other columns use snake_case'])
        self.assertEqual(self.messages('inconsistent-naming', {'t': table(*names, col('iJ'), col('kL'))}), [])

    def test_special_indexes_are_marked_by_the_sql_reader(self):
        tables, _ = erd.parse_sql_ddl('''CREATE TABLE t (id int PRIMARY KEY, a text, b int);
            CREATE INDEX plain ON t USING btree (a); CREATE INDEX part ON t (a) WHERE b > 0;
            CREATE INDEX words ON t USING gin (a); CREATE INDEX mixed ON t (a, lower(a));''')
        self.assertEqual([i['name'] for i in tables['t']['indexes'] if i.get('_special')],
                         ['part', 'words', 'mixed'])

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

    def test_ignore_entries_must_be_strings(self):
        # `- fk-without-index: legacy_*` is a mapping in YAML
        Path('.erdscope.json').write_text('{"lint_ignore": [{"fk-without-index": "legacy_*"}]}')
        self.assertIn('`lint_ignore` must be a list of strings', str(self.run_cli('--lint', '--no-html')[0]))

    def test_lint_options_with_diff_exit_2(self):
        self.assertEqual(self.run_cli('--diff', 'x.json', '--lint-fail')[0], 2)


class TestSources(unittest.TestCase):
    """Real source -> layers -> merge -> findings."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def lint(self, *layers):
        merged = erd.merge_ir(list(layers), quiet=True)
        return [(f['rule'], f['table'], f.get('column')) for f in
                erd.lint_tables(merged, erd.lint_scope(layers)) if f['rule'] != 'isolated-table']

    def sqlite(self, sql):
        path = self.dir / 'x.db'
        path.unlink(missing_ok=True)
        db = sqlite3.connect(path)
        db.executescript(sql)
        db.close()
        with contextlib.redirect_stderr(io.StringIO()):
            return erd.make_provider_result('db', 'sqlite', erd.parse_sqlite(f'sqlite:///{path}'))

    def schema_rb(self, body, header='ActiveRecord::Schema[8.0].define(version: 1) do'):
        path = self.dir / 'schema.rb'
        path.write_text(f'{header}\n{body}\nend\n')
        return erd.rails_schema_provider(path)

    def models(self, **files):
        d = self.dir / 'models'
        d.mkdir(exist_ok=True)
        for name, body in files.items():
            (d / f'{name}.rb').write_text(body)
        return erd.rails_provider(d)

    USERS_POSTS = '''
      create_table "users", force: :cascade do |t|
        t.string "code"
        t.index ["code"], name: "c", unique: true
      end
      create_table "posts", force: :cascade do |t|
        t.%s "%s"
        t.index ["%s"], name: "i"
      end
      add_foreign_key "posts", "users"%s'''
    MISMATCH = [('fk-type-mismatch', 'posts', 'user_id')]

    def test_schema_rb_implicit_id_may_be_integer(self):
        body = self.USERS_POSTS % ('integer', 'user_id', 'user_id', '')
        self.assertEqual(self.lint(self.schema_rb(body)), [])  # SQLite
        # Rails 5.0 and earlier, any database
        self.assertEqual(self.lint(self.schema_rb('enable_extension "plpgsql"' + body,
                                                  'ActiveRecord::Schema.define(version: 1) do')), [])

    def test_schema_rb_implicit_id_known_to_be_bigint(self):
        body = self.USERS_POSTS % ('integer', 'user_id', 'user_id', '')
        for extra in ('enable_extension "plpgsql"',
                      'create_table "old", id: :integer, force: :cascade do |t|\nend',
                      'create_table "my", charset: "utf8mb4", force: :cascade do |t|\nend'):
            self.assertEqual(self.lint(self.schema_rb(extra + body)), self.MISMATCH, extra)

    def test_schema_rb_fk_to_another_unique_column(self):
        body = 'enable_extension "plpgsql"' + self.USERS_POSTS % (
            'string', 'user_code', 'user_code', ', column: "user_code", primary_key: "code"')
        self.assertEqual(self.lint(self.schema_rb(body)), [])

    def test_sqlite_fk_to_another_unique_column(self):
        sql = ('CREATE TABLE users(id INTEGER PRIMARY KEY, code TEXT UNIQUE);'
               'CREATE TABLE posts(id INTEGER PRIMARY KEY, u %s REFERENCES users(code));'
               'CREATE INDEX i ON posts(u);')
        self.assertEqual(self.lint(self.sqlite(sql % 'TEXT')), [])
        self.assertEqual(self.lint(self.sqlite(sql % 'INTEGER')), [('fk-type-mismatch', 'posts', 'u')])

    def test_model_relation_to_another_unique_column(self):
        db = self.sqlite('CREATE TABLE users(id INTEGER PRIMARY KEY, code TEXT UNIQUE);'
                         'CREATE TABLE posts(id INTEGER PRIMARY KEY, user_code TEXT);'
                         'CREATE INDEX i ON posts(user_code);')
        post = 'class Post < ApplicationRecord\n  belongs_to :user, foreign_key: :user_code%s\nend\n'
        user = 'class User < ApplicationRecord\nend\n'
        self.assertEqual(self.lint(db, self.models(user=user, post=post % ', primary_key: :code')), [])
        self.assertEqual(self.lint(db, self.models(user=user, post=post % '')),
                         [('fk-type-mismatch', 'posts', 'user_code')])

    def test_composite_foreign_key(self):
        sql = ('CREATE TABLE users(tenant_id INT, id INT, PRIMARY KEY(tenant_id, id));'
               'CREATE TABLE posts(id INTEGER PRIMARY KEY, tenant_id INT, user_id INT,'
               ' FOREIGN KEY(tenant_id, user_id) REFERENCES users(tenant_id, id));')
        self.assertEqual(self.lint(self.sqlite(sql)), [('fk-without-index', 'posts', 'tenant_id')])
        self.assertEqual(self.lint(self.sqlite(sql + 'CREATE INDEX i ON posts(tenant_id, user_id);')), [])

    def test_composite_primary_key_in_another_order(self):
        sql = ('CREATE TABLE a(id INTEGER PRIMARY KEY); CREATE TABLE b(id INTEGER PRIMARY KEY);'
               'CREATE TABLE ab(a_id INT REFERENCES a(id), b_id INT REFERENCES b(id), PRIMARY KEY(%s));')
        self.assertEqual(self.lint(self.sqlite(sql % 'b_id, a_id')), [('fk-without-index', 'ab', 'a_id')])
        self.assertEqual(self.lint(self.sqlite(sql % 'a_id, b_id')), [('fk-without-index', 'ab', 'b_id')])

    def test_has_many_alone_does_not_hide_the_constraint(self):
        db = self.sqlite('CREATE TABLE users(id INTEGER PRIMARY KEY);'
                         'CREATE TABLE posts(id INTEGER PRIMARY KEY, user_id INT REFERENCES users(id));')
        models = self.models(user='class User < ApplicationRecord\n  has_many :posts\nend\n',
                             post='class Post < ApplicationRecord\nend\n')
        self.assertEqual(self.lint(db, models), [('fk-without-index', 'posts', 'user_id')])

    def test_postgres_accepts_what_we_report(self):
        def c(t, name, type_, key=''):
            return (t, name, type_, type_, 'NO', key, '', '', '')
        tables = erd.mysql_ir(
            [('users', ''), ('posts', '')],
            [c('users', 'id', 'bigint', 'PRI'), c('posts', 'id', 'bigint', 'PRI'),
             c('posts', 'user_id', 'integer')],
            [('posts', 'user_id', 'users', 'fk1', 1, 'id')], [('posts', 'i', 1, 1, 'user_id')])
        self.assertEqual(self.lint(erd.make_provider_result('db', 'postgres', tables)), self.MISMATCH)

    def test_database_types_win_over_schema_rb(self):
        db = self.sqlite('CREATE TABLE users(id INTEGER PRIMARY KEY);'
                         'CREATE TABLE posts(id INTEGER PRIMARY KEY, user_id BIGINT REFERENCES users(id));'
                         'CREATE INDEX i ON posts(user_id);')
        rb = self.schema_rb(self.USERS_POSTS % ('bigint', 'user_id', 'user_id', ''))
        self.assertEqual(self.lint(db, rb), [])

    def test_habtm_join_table_is_not_isolated(self):
        t = {'users': table(ID, associations=[
            {'type': 'has_and_belongs_to_many', 'name': 'roles', 'target': 'roles'}]),
            'roles': table(ID), 'roles_users': table(col('role_id'), col('user_id'))}
        self.assertNotIn('isolated-table', [x[0] for x in lint(t)])


if __name__ == '__main__':
    unittest.main()
