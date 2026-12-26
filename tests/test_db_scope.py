"""Which tables a database run covers: PostgreSQL schemas, keys that leave the
chosen schema or database, and the short ways to name a database."""
import contextlib
import importlib.util
import io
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

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)

POSTGRES_URL = os.environ.get('ERDSCOPE_IT_POSTGRES_URL')
MYSQL_URL = os.environ.get('ERDSCOPE_IT_MYSQL_URL')


class PostgresSchemaOption(unittest.TestCase):
    def schemas(self, query, rows=()):
        with mock.patch.object(erd, 'postgres_query_rows', lambda url, sql: list(rows)):
            return erd._pg_schemas('postgres://u@h/db', query)

    def test_forms(self):
        self.assertEqual(self.schemas(''), ['public'])
        self.assertEqual(self.schemas('schema=app'), ['app'])
        self.assertEqual(self.schemas('sslmode=x&schema=app,public,app'), ['app', 'public'])
        self.assertEqual(self.schemas('schema=app%2Cauth'), ['app', 'auth'])
        self.assertEqual(self.schemas('schema=*', [('public', 'f'), ('auth', 't')]), ['public', 'auth'])
        self.assertEqual(self.schemas('schema=*'), ['public'])

    def test_bad_names_are_refused(self):
        for bad in ("a'b", 'a,', 'a b', '*,a'):
            with self.subTest(bad), self.assertRaises(SystemExit):
                self.schemas(f'schema={bad}')


class MySqlKeyToAnotherDatabase(unittest.TestCase):
    def test_not_drawn_to_a_table_of_the_same_name(self):
        def rows(url, sql):
            if 'information_schema.TABLES' in sql:
                return [('orders', ''), ('users', '')]
            if 'information_schema.COLUMNS' in sql:
                return [(t, c, 'int', 'int', 'NO', '', '', '', '')
                        for t, c in (('orders', 'user_id'), ('orders', 'owner_id'), ('users', 'id'))]
            if 'KEY_COLUMN_USAGE' in sql:
                return [('orders', 'user_id', 'users', 'fk1', '1', 'id', 'crm'),
                        ('orders', 'owner_id', 'users', 'fk2', '1', 'id', 'Shop')]
            return []
        err = io.StringIO()
        with mock.patch.object(erd, 'mysql_query_rows', rows), \
                mock.patch.dict(os.environ, {'MYSQL_PWD': 'x'}), contextlib.redirect_stderr(err):
            tables = erd.parse_mysql('mysql://u@h/shop')
        self.assertEqual([a['foreign_key'] for a in tables['orders']['associations']], ['owner_id'])
        self.assertIn('orders.user_id references crm.users', err.getvalue())


class DatabaseArgument(unittest.TestCase):
    def test_plain_sqlite_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(Path(tmp) / 'app.data')
            conn.execute('CREATE TABLE users (id INTEGER PRIMARY KEY)')
            conn.commit()
            conn.close()
            r = subprocess.run([sys.executable, str(ROOT / 'erd.py'), 'app.data', '-o', 'out.html'],
                               cwd=tmp, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn('Fetched 1 tables from SQLite', r.stderr + r.stdout)
            (Path(tmp) / 'notes.txt').write_text('not a database')
            r = subprocess.run([sys.executable, str(ROOT / 'erd.py'), 'notes.txt'],
                               cwd=tmp, capture_output=True, text=True)
            self.assertIn('unrecognized database URL scheme', r.stderr)

    def test_mariadb_scheme(self):
        self.assertIs(erd.db_adapter_for('mariadb'), erd.db_adapter_for('mysql'))


@unittest.skipUnless(POSTGRES_URL, 'set ERDSCOPE_IT_POSTGRES_URL')
class PostgresSchemas(unittest.TestCase):
    """public.profiles -> auth.users, next to an unrelated public.users."""
    SQL = '''
        CREATE SCHEMA auth; CREATE SCHEMA billing;
        CREATE TABLE public.users (id int PRIMARY KEY, nick text);
        CREATE TABLE auth.users (id uuid PRIMARY KEY, app_user int REFERENCES public.users);
        CREATE TABLE auth.sessions (id int PRIMARY KEY, user_id uuid REFERENCES auth.users);
        CREATE TABLE public.profiles (id uuid PRIMARY KEY REFERENCES auth.users);
        CREATE TABLE billing.invoices (id int PRIMARY KEY, profile uuid REFERENCES public.profiles);
    '''

    @classmethod
    def setUpClass(cls):
        u = urlparse(POSTGRES_URL)
        if not re.fullmatch(r'erdscope\w*', u.path.lstrip('/')):
            raise RuntimeError('ERDSCOPE_IT_POSTGRES_URL must name a database starting with "erdscope"')
        db = u.path.lstrip('/') + '_schemas'
        env = dict(os.environ, **({'PGPASSWORD': u.password} if u.password else {}))
        base = ['psql', '-X', '-q', '-v', 'ON_ERROR_STOP=1', '-h', u.hostname, '-p', str(u.port or 5432),
                '-U', u.username or 'postgres', '-d']
        for name, sql in (('postgres', f'DROP DATABASE IF EXISTS {db}'),
                          ('postgres', f'CREATE DATABASE {db}'), (db, cls.SQL)):
            subprocess.run(base + [name, '-c', sql], check=True, env=env, capture_output=True, text=True)
        cls.url = POSTGRES_URL.replace(u.path, '/' + db)

    def read(self, query=''):
        self.err = io.StringIO()
        with contextlib.redirect_stderr(self.err):
            tables = erd.parse_postgres(self.url + query)
        return {t: {(a['foreign_key'], a['target']) for a in v['associations']} for t, v in tables.items()}

    def test_referenced_table_outside_the_schema_is_included(self):
        self.assertEqual(self.read(), {
            'users': set(), 'profiles': {('id', 'auth.users')}, 'auth.users': {('app_user', 'users')}})
        self.assertIn('also reading auth.users', self.err.getvalue())

    def test_first_schema_keeps_bare_names(self):
        self.assertEqual(self.read('?schema=auth,public'), {
            'users': {('app_user', 'public.users')}, 'sessions': {('user_id', 'users')},
            'public.users': set(), 'public.profiles': {('id', 'users')}})

    def test_every_schema(self):
        self.assertEqual(set(self.read('?schema=*')), {
            'users', 'profiles', 'auth.users', 'auth.sessions', 'billing.invoices'})

    def test_empty_schema_in_a_list_is_reported(self):
        self.read('?schema=public,typo')
        self.assertIn("schema 'typo' has no tables", self.err.getvalue())


@unittest.skipUnless(MYSQL_URL, 'set ERDSCOPE_IT_MYSQL_URL')
class MySqlScheme(unittest.TestCase):
    def test_mariadb_url_connects(self):
        self.assertEqual(erd.mysql_query_rows(MYSQL_URL.replace('mysql://', 'mariadb://').rsplit('/', 1)[0]
                                              + '/information_schema', 'SELECT 1'), [('1',)])


if __name__ == '__main__':
    unittest.main()
