"""--views: the views of a database, and the tables they read."""
import contextlib
import importlib.util
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

try:
    from tests.test_e2e import HAVE_PLAYWRIGHT
except ImportError:
    from test_e2e import HAVE_PLAYWRIGHT

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)

POSTGRES_URL = os.environ.get('ERDSCOPE_IT_POSTGRES_URL')
MYSQL_URL = os.environ.get('ERDSCOPE_IT_MYSQL_URL')
SQL = '''
    CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id), total INTEGER);
    CREATE TABLE audit (id INTEGER PRIMARY KEY);
    CREATE VIEW totals AS SELECT u.name, sum(o.total) AS total /* from audit */
        FROM users u JOIN "orders" o ON o.user_id = u.id WHERE u.name <> 'from audit' GROUP BY u.name;
    CREATE VIEW top AS SELECT * FROM totals, users WHERE total > 5;
'''


class SqliteViews(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        conn = sqlite3.connect(self.dir / 'app.db')
        conn.executescript(SQL)
        conn.close()

    def run_erd(self, *args, ok=True):
        r = subprocess.run([sys.executable, str(ROOT / 'erd.py'), *args], cwd=self.dir,
                           capture_output=True, text=True)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def tables(self, *args):
        return json.loads(self.run_erd(*args, '--no-html', '--emit-json', '-').stdout)['schema']['tables']

    def test_off_by_default(self):
        self.assertEqual(set(self.tables('app.db')), {'users', 'orders', 'audit'})

    def test_columns_and_sources(self):
        tables = self.tables('app.db', '--views')
        self.assertEqual({n: t.get('reads') for n, t in tables.items() if t.get('view')},
                         {'totals': ['orders', 'users'], 'top': ['totals', 'users']})
        self.assertEqual([c['name'] for c in tables['totals']['columns']], ['name', 'total'])
        self.assertNotIn('view', tables['users'])

    def test_config_and_filter(self):
        (self.dir / 'c.json').write_text(json.dumps({
            'version': 1, 'views': True, 'exclude': ['users'],
            'tables': {'top': {'reads': ['orders'], 'comment': 'Best'}}}))
        tables = self.tables('app.db', '--config', 'c.json')
        self.assertEqual(tables['totals']['reads'], ['orders'])
        self.assertEqual(tables['top']['reads'], ['orders'])

    def test_lint_leaves_views_alone(self):
        r = self.run_erd('app.db', '--views', '--lint', '--no-html')
        self.assertNotIn('totals', r.stdout)
        self.assertNotIn('top', r.stdout)

    def test_config_round_trip(self):
        self.run_erd('app.db', '--views', '--no-html', '--emit-config', 'out.json')
        again, tables = self.tables('--config', 'out.json'), self.tables('app.db', '--views')
        self.assertEqual([(n, t.get('view'), t.get('reads'), t['columns']) for n, t in again.items()],
                         [(n, t.get('view'), t.get('reads'), t['columns']) for n, t in tables.items()])

    def test_broken_view_is_skipped(self):
        conn = sqlite3.connect(self.dir / 'app.db')
        conn.executescript('PRAGMA foreign_keys=off; DROP TABLE audit; CREATE VIEW broken AS SELECT * FROM audit;')
        conn.close()
        r = self.run_erd('app.db', '--views', '--no-html', '--emit-json', '-')
        self.assertIn("view 'broken' is broken", r.stderr)
        self.assertNotIn('broken', json.loads(r.stdout)['schema']['tables'])

    @unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
    def test_viewer(self):
        from playwright.sync_api import sync_playwright
        self.run_erd('app.db', '--views', '-o', 'out.html')
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.goto((self.dir / 'out.html').as_uri())
            page.wait_for_function('typeof nodePos.totals !== "undefined"')
            self.assertEqual(page.locator('.er-node.view').count(), 2)
            self.assertEqual(page.locator('.er-edge.view').count(), 4)
            self.assertEqual(page.locator('.er-edge.view [marker-end], .er-edge.view .e-ltxt').count(), 0)
            page.evaluate("selectOnly('totals')")
            details = page.locator('#table-details').inner_text()
            self.assertIn('orders', details)
            self.assertRegex(details, r'(?i)reads from')
            browser.close()
            self.assertEqual(errors, [])


class MysqlViews(unittest.TestCase):
    def test_sources_come_from_the_definition(self):
        answers = [
            [('totals', 'select `u`.`name` AS `name` from (`shop`.`users` `u` join `shop`.`orders` `o` '
                        'on((`shop`.`o`.`id` = `crm`.`x`.`id`))) join `crm`.`people`')],
            [('totals', 'name', 'varchar', 'varchar(20)', 'YES', '', None, '', '')]]
        with mock.patch.object(erd, 'mysql_query_rows', side_effect=lambda url, sql: answers.pop(0)):
            views = erd.parse_mysql_views('mysql://u@h/shop')
        self.assertEqual(views['totals']['reads'], ['orders', 'users'])
        self.assertTrue(views['totals']['view'])


@unittest.skipUnless(POSTGRES_URL, 'set ERDSCOPE_IT_POSTGRES_URL')
class PostgresViews(unittest.TestCase):
    SQL = '''
        CREATE SCHEMA crm;
        CREATE TYPE mood AS ENUM ('sad', 'ok');
        ALTER TYPE mood ADD VALUE 'meh' BEFORE 'ok';
        CREATE TABLE users (id int PRIMARY KEY, mood mood, moods mood[], name varchar(20));
        CREATE TABLE crm.people (id int PRIMARY KEY);
        CREATE VIEW happy AS SELECT u.id, u.name, u.mood FROM users u JOIN crm.people p USING (id);
        CREATE MATERIALIZED VIEW counts AS SELECT count(*) AS n FROM happy;
        COMMENT ON VIEW happy IS 'Happy ones';
    '''

    @classmethod
    def setUpClass(cls):
        u = urlparse(POSTGRES_URL)
        if not re.fullmatch(r'erdscope\w*', u.path.lstrip('/')):
            raise RuntimeError('ERDSCOPE_IT_POSTGRES_URL must name a database starting with "erdscope"')
        db = u.path.lstrip('/') + '_views'
        env = dict(os.environ, **({'PGPASSWORD': u.password} if u.password else {}))
        base = ['psql', '-X', '-q', '-v', 'ON_ERROR_STOP=1', '-h', u.hostname, '-p', str(u.port or 5432),
                '-U', u.username or 'postgres', '-d']
        for args in (['postgres', '-c', f'DROP DATABASE IF EXISTS {db}'],
                     ['postgres', '-c', f'CREATE DATABASE {db}'], [db]):
            subprocess.run(base + args, input=cls.SQL if args == [db] else None, check=True, env=env,
                           capture_output=True, text=True)
        cls.url = POSTGRES_URL.replace(u.path, '/' + db)

    def test_views(self):
        views = erd.parse_postgres_views(self.url)
        self.assertEqual({n: v['reads'] for n, v in views.items()},
                         {'happy': ['crm.people', 'users'], 'counts': ['happy']})
        self.assertEqual(views['happy']['comment'], 'Happy ones')
        self.assertEqual([(c['name'], c['sql_type']) for c in views['happy']['columns']],
                         [('id', 'integer'), ('name', 'character varying(20)'), ('mood', 'mood')])

    def test_enum_values_in_their_order(self):
        with contextlib.redirect_stderr(io.StringIO()):
            tables = erd.parse_postgres(self.url)
        self.assertEqual({c['name']: c.get('values') for c in tables['users']['columns']},
                         {'id': None, 'name': None, 'mood': ['sad', 'meh', 'ok'], 'moods': ['sad', 'meh', 'ok']})


@unittest.skipUnless(MYSQL_URL, 'set ERDSCOPE_IT_MYSQL_URL')
class MysqlViewsLive(unittest.TestCase):
    def test_columns_and_sources(self):
        import pymysql
        u = urlparse(MYSQL_URL)
        if not re.fullmatch(r'erdscope\w*', u.path.lstrip('/')):
            raise RuntimeError('ERDSCOPE_IT_MYSQL_URL must name a database starting with "erdscope"')
        db = u.path.lstrip('/') + '_views'
        conn = pymysql.connect(host=u.hostname, port=u.port or 3306, user=u.username, password=u.password or '')
        try:
            cur = conn.cursor()
            for sql in (f'DROP DATABASE IF EXISTS {db}', f'CREATE DATABASE {db}', f'USE {db}',
                        "CREATE TABLE users (id int PRIMARY KEY, mood enum('sad','ok'))",
                        'CREATE TABLE orders (id int PRIMARY KEY, user_id int)',
                        'CREATE VIEW totals AS SELECT u.mood, count(*) AS n FROM users u '
                        'JOIN orders o ON o.user_id = u.id GROUP BY u.mood',
                        'CREATE VIEW top AS SELECT n FROM totals'):
                cur.execute(sql)
        finally:
            conn.close()
        views = erd.parse_mysql_views(MYSQL_URL.replace(u.path, '/' + db))
        self.assertEqual({n: v['reads'] for n, v in views.items()},
                         {'totals': ['orders', 'users'], 'top': ['totals']})
        self.assertEqual([(c['name'], c.get('values')) for c in views['totals']['columns']],
                         [('mood', ['sad', 'ok']), ('n', None)])


if __name__ == '__main__':
    unittest.main()
