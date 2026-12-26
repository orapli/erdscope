"""SQL input: the `sql` source (src/erdscope/sql_ddl.py), its use from the command
line, and its JavaScript port for the browser page (src/erdscope/try/sql_ddl.js)."""
import contextlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / 'fixture_sql'


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


erd = _load('erd', ROOT / 'erd.py')


def parse(sql):
    return erd.parse_sql_ddl(sql)


def fixture(name):
    result = erd.sql_provider(FIXTURES / name, given=name)
    erd.validate_provider_result(result)
    return result['tables'], result['warnings']


def columns(table):
    return {c['name']: c for c in table['columns']}


def edges(tables):
    return {(t, a['foreign_key'], a['type'], a['target'])
            for t, x in tables.items() for a in x['associations']}


class TestDialects(unittest.TestCase):
    def test_mysql_dump(self):
        tables, warnings = fixture('mysql.sql')
        self.assertEqual(warnings, [])
        self.assertEqual(list(tables), ['users', 'profiles', 'posts', 'posts_archive'])
        users = tables['users']
        self.assertEqual(users['comment'], '顧客アカウント; C:\\data')
        self.assertEqual(users['primary_key'], 'id')
        cols = columns(users)
        self.assertEqual((cols['id']['type'], cols['id']['sql_type'], cols['id']['extra']),
                         ('bigint', 'bigint unsigned', 'auto_increment'))
        self.assertEqual(cols['email']['comment'], "It's the login; not 'public' (unique)")
        self.assertEqual(cols['status']['type'], 'enum')
        self.assertEqual(cols['status']['default'], 'active')
        self.assertIn('key', cols)  # a column, not an index
        self.assertEqual(cols['updated_at']['default'], 'CURRENT_TIMESTAMP')
        self.assertEqual(cols['initial']['extra'], 'generated')
        self.assertEqual({ix['name'] for ix in users['indexes']},
                         {'uk_users_email', 'idx_users_status', 'idx_users_prefix', 'ft_users'})
        # keys and changes added after CREATE TABLE
        posts = columns(tables['posts'])
        self.assertEqual(tables['posts']['primary_key'], 'id')
        self.assertEqual((posts['id']['extra'], posts['id']['comment']), ('auto_increment', 'post id'))
        self.assertEqual((posts['content']['type'], posts['content']['nullable']), ('text', False))
        self.assertEqual(edges(tables), {
            ('profiles', 'user_id', 'has_one', 'users'),  # the FK is the primary key: 1:1
            ('posts', 'user_id', 'belongs_to', 'users'), ('posts', 'editor_id', 'belongs_to', 'users')})

    def test_postgres_dump(self):
        tables, warnings = fixture('postgres.sql')
        self.assertEqual(warnings, [])
        # same name in two schemas: both kept; partitions and views are not tables here
        self.assertEqual(list(tables), ['public.users', 'orders', 'events', 'audit.users'])
        users = tables['public.users']
        self.assertEqual(users['comment'], 'Customer accounts; it\'s "PII"')
        cols = columns(users)
        self.assertEqual((cols['id']['extra'], cols['id'].get('default')), ('auto_increment', None))
        self.assertEqual(cols['email']['comment'], 'Login\nunique')
        self.assertEqual(cols['tags']['type'], 'text[]')
        self.assertEqual((cols['created_at']['type'], cols['created_at']['sql_type']),
                         ('datetime', 'timestamp(6) with time zone'))
        self.assertEqual(cols['path']['default'], 'C:\\')
        self.assertEqual(columns(tables['orders'])['Status']['default'], 'cart')
        # orders_open is unique only WHERE ..., so it doesn't make the relation 1:1
        self.assertEqual(edges(tables), {
            ('orders', 'user_id', 'belongs_to', 'public.users'),
            ('events', 'order_id', 'belongs_to', 'orders'),
            ('audit.users', 'user_id', 'belongs_to', 'public.users')})

    def test_sqlite_schema(self):
        tables, warnings = fixture('sqlite.sql')
        self.assertEqual(warnings, [])
        self.assertEqual(list(tables), ['artists', 'albums', 'tracks'])
        albums = columns(tables['albums'])
        self.assertEqual(albums['title']['type'], '')
        self.assertEqual(albums['released']['default'], "date('now')")
        self.assertEqual(albums['price']['default'], '-1.5')
        self.assertEqual(tables['tracks']['primary_key'], ['album_id', 'position'])
        self.assertEqual(list(columns(tables['tracks'])), ['album_id', 'position', 'seconds'])
        self.assertEqual(edges(tables), {('albums', 'artist id', 'belongs_to', 'artists'),
                                         ('tracks', 'album_id', 'belongs_to', 'albums')})

    def test_sql_server_script(self):
        tables, warnings = fixture('sqlserver.sql')
        self.assertEqual(warnings, [])
        self.assertEqual(list(tables), ['Customers', 'Orders', 'OrderLines'])
        cols = columns(tables['Customers'])
        self.assertEqual((cols['Id']['type'], cols['Id']['extra']), ('integer', 'auto_increment'))
        self.assertEqual((cols['Full Name']['type'], cols['Full Name']['sql_type']), ('string', 'nvarchar(max)'))
        self.assertEqual(cols['Total']['extra'], 'generated')
        self.assertEqual(columns(tables['Orders'])['Paid']['default'], '0')
        lines = columns(tables['OrderLines'])
        self.assertEqual((lines['Amount']['sql_type'], lines['Amount']['nullable']), ('decimal(19,4)', False))
        self.assertIn('Flag', lines)
        self.assertEqual(edges(tables), {('Orders', 'CustomerId', 'belongs_to', 'Customers'),
                                         ('OrderLines', 'OrderId', 'belongs_to', 'Orders')})

    def test_what_cannot_be_read_is_reported_with_its_line(self):
        tables, warnings = fixture('problems.sql')
        self.assertEqual(list(tables), ['users', 'copies', 'posts', '注文明細', 'tail'])
        self.assertEqual([int(w.split(':')[1]) for w in warnings], [1, 2, 3, 4, 8, 9, 10, 12, 13, 14, 17])
        self.assertIn('posts.topic_id references topics', warnings[4])
        self.assertEqual(list(columns(tables['注文明細'])), ['id', '数量'])  # full-width spaces

    def test_utf16_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'ssms.sql'
            path.write_bytes('CREATE TABLE [商品] ([Id] int)\r\nGO\r\n'.encode('utf-16'))
            self.assertEqual(list(erd.sql_provider(path)['tables']), ['商品'])

    def test_statements_without_semicolons_and_rename(self):
        tables, _ = parse('CREATE TABLE a (id int)\nCREATE TABLE b (id int)\n'
                          'ALTER TABLE a RENAME TO c')
        self.assertEqual(list(tables), ['c', 'b'])


class TestCommandLine(unittest.TestCase):
    def run_cli(self, *args, config=None):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        out = Path(d.name) / 'out.html'
        if config:
            (Path(d.name) / 'c.json').write_text(json.dumps(config), encoding='utf-8')
            args += ('--config', str(Path(d.name) / 'c.json'))
        r = subprocess.run([sys.executable, str(ROOT / 'erd.py'), *args, '-o', str(out)],
                           capture_output=True, text=True, encoding='utf-8', cwd=d.name)
        html = out.read_text(encoding='utf-8') if out.exists() else ''
        return r, html

    def data(self, html):
        return json.loads(re.search(r'id="erd-data">(.*?)</script>', html, re.S).group(1))['tables']

    def test_sql_file_as_the_argument(self):
        r, html = self.run_cli(str(FIXTURES / 'mysql.sql'))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Merged sql tables from', r.stderr)
        self.assertIn('<title>mysql — ERD</title>', html)
        users = self.data(html)['posts']['associations'][0]
        self.assertTrue(users['schema_fk'])

    def test_models_and_config_sources(self):
        r, _ = self.run_cli('--models', str(FIXTURES / 'sqlite.sql'))
        self.assertEqual(r.returncode, 0, r.stderr)
        r, html = self.run_cli(config={
            'sources': [{'id': 'ddl', 'type': 'sql', 'path': str(FIXTURES / 'sqlite.sql')}]})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('albums', self.data(html))

    def test_errors(self):
        r, _ = self.run_cli('missing.sql')
        self.assertEqual(r.returncode, 1)
        self.assertIn('missing.sql does not exist', r.stderr)

    def test_lint_checks_indexes_and_types(self):
        r, _ = self.run_cli(str(FIXTURES / 'postgres.sql'), '--lint')
        self.assertIn('events: order_id (references orders) is not the first column', r.stdout)
        self.assertNotIn('not checked', r.stdout)


@unittest.skipUnless(shutil.which('node'), 'node not installed')
class TestJavaScriptPort(unittest.TestCase):
    """The browser page must read SQL exactly as the command line does."""

    @classmethod
    def setUpClass(cls):
        rules = json.dumps(_load('gen_try', ROOT / 'docs' / 'gen_try.py').sql_rules(erd))
        script = ((ROOT / 'src' / 'erdscope' / 'try' / 'sql_ddl.js').read_text(encoding='utf-8')
                  + f'\nconst read = createSqlReader({rules});'
                  "\nconst input = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
                  '\nprocess.stdout.write(JSON.stringify(input.map(t => '
                  '[false, true].map(infer => read(t, {infer})))));')
        cls.files = sorted(FIXTURES.glob('*.sql')) + sorted(
            (ROOT / 'tests' / 'fixture_db').glob('*.sql'))
        cls.texts = [erd.read_sql_text(f.read_bytes()) for f in cls.files]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'port.js'
            path.write_text(script, encoding='utf-8')
            r = subprocess.run(['node', str(path)], input=json.dumps(cls.texts).encode(),
                               stdout=subprocess.PIPE, check=True)
        cls.results = json.loads(r.stdout.decode('utf-8'))

    def expected(self, text, infer):
        """The tables as they reach the viewer from the command line."""
        tables, warnings = parse(text)
        merged = erd.merge_ir([erd.make_provider_result('schema', 'sql', tables)])
        if infer:
            erd.infer_fk_associations(merged)
        for t in merged.values():
            t['fk_columns'] = sorted({a['foreign_key'] for a in t['associations'] if a.get('foreign_key')})
        return (json.loads(json.dumps(erd.serialize_for_viewer(merged))),
                [{'line': line, 'code': code, 'args': list(args)} for line, code, args in warnings])

    def test_same_result_as_python(self):
        self.maxDiff = None
        for path, text, pair in zip(self.files, self.texts, self.results):
            for infer, got in zip((False, True), pair):
                with self.subTest(path.name, infer=infer):
                    tables, warnings = self.expected(text, infer)
                    self.assertEqual(got['tables'], tables)
                    self.assertEqual(list(got['tables']), list(tables))
                    self.assertEqual(got['warnings'], warnings)


class TestSqliteIndexes(unittest.TestCase):
    def test_every_index_of_a_table_is_read(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'a.db'
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.executescript('CREATE TABLE t (a, b, c); CREATE INDEX i1 ON t (a);'
                                 'CREATE INDEX i2 ON t (b); CREATE UNIQUE INDEX i3 ON t (c, a);')
            tables = erd.parse_sqlite(f'sqlite:///{path}')
        self.assertEqual([(ix['name'], ix['columns']) for ix in tables['t']['indexes']],
                         [('i1', ['a']), ('i2', ['b']), ('i3', ['c', 'a'])])


if __name__ == '__main__':
    unittest.main()
