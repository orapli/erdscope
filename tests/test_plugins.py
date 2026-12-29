"""The example plugins, and the code in the guide to writing one (docs/plugins*.html)."""
import html
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS = ROOT / 'examples' / 'plugins'
GUIDES = [ROOT / 'docs' / 'plugins.html', ROOT / 'docs' / 'plugins.ja.html']

try:
    import duckdb
except ImportError:
    duckdb = None


def block(guide, name):
    found = re.search(rf'<pre id="{name}"><code>(.*?)</code></pre>', guide.read_text(encoding='utf-8'), re.S)
    return html.unescape(found.group(1)) + '\n'


class PluginCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def erdscope(self, *args):
        """The tables erdscope reads, and what it printed."""
        r = subprocess.run([sys.executable, str(ROOT / 'erd.py'), *map(str, args), '--no-html', '--emit-json', 'out.json'],
                           cwd=self.tmp, capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads((self.tmp / 'out.json').read_text(encoding='utf-8'))['schema']['tables'], r.stderr

    def relations(self, table):
        return {(a['type'], a['name'], a['target'], a.get('foreign_key') or a.get('through'))
                for a in table['associations']}

    def keys(self, table):
        return [c['name'] for c in table['columns'] if c.get('primary')]

    def column(self, table, name):
        return next(c for c in table['columns'] if c['name'] == name)


class TestExamples(PluginCase):
    def test_sqlmodel(self):
        tables, messages = self.erdscope('--no-config', '--adapter', PLUGINS / 'sqlmodel_plugin.py',
                                         '--models', PLUGINS / 'sqlmodel_app')
        self.assertNotIn('Warning', messages)
        self.assertEqual(set(tables), {'hero', 'hero_mission', 'mission', 'team'})
        hero = tables['hero']
        self.assertEqual([c['name'] for c in hero['columns']], ['name', 'age', 'id', 'team_id'])
        self.assertFalse(self.column(hero, 'name')['nullable'])
        self.assertTrue(self.column(hero, 'age')['nullable'])
        self.assertEqual(self.keys(hero), ['id'])
        self.assertEqual(self.keys(tables['hero_mission']), ['hero_id', 'mission_id'])
        self.assertEqual(self.relations(hero), {
            ('belongs_to', 'team', 'team', 'team_id'),
            ('has_and_belongs_to_many', 'missions', 'mission', 'hero_mission')})
        self.assertEqual(self.relations(tables['team']), {('has_many', 'heroes', 'hero', None)})

    def test_sqlmodel_annotations_and_priority(self):
        # would match the built-in SQLAlchemy reader too
        (self.tmp / 'models.py').write_text(
            'class A(SQLModel, table=True):\n'
            '    __tablename__ = "aa"\n'
            '    id: int | None = Field(default=None, primary_key=True)\n'
            '    extra: dict = Field(sa_column=Column(JSON))\n'
            '    b: "B | None" = Relationship()\n'
            '    lost: "Gone" = Relationship()\n'
            'class B(SQLModel, table=True):\n'
            '    id: int = Field(primary_key=True)\n'
            '    a_id: int = Field(foreign_key="public.aa.id", unique=True)\n', encoding='utf-8')
        tables, messages = self.erdscope('--no-config', '--adapter', PLUGINS / 'sqlmodel_plugin.py', '--models', '.')
        self.assertIn('using sqlmodel', messages)
        self.assertIn("A.lost: no table model named 'Gone'", messages)
        self.assertEqual(self.relations(tables['aa']), {('has_one', 'b', 'b', None)})
        self.assertEqual(self.relations(tables['b']), {('has_one', 'a', 'aa', 'a_id')})

    def test_gorm(self):
        tables, _ = self.erdscope('--no-config', '--adapter', PLUGINS / 'gorm_plugin.py',
                                  '--models', PLUGINS / 'gorm_app')
        self.assertEqual(set(tables), {'users', 'profiles', 'orders', 'shop_products'})
        self.assertEqual([c['name'] for c in tables['orders']['columns']],
                         ['id', 'created_at', 'updated_at', 'deleted_at', 'user_id', 'placed_at'])
        self.assertEqual([c['name'] for c in tables['shop_products']['columns']], ['id', 'name', 'price'])
        self.assertFalse(self.column(tables['users'], 'email')['nullable'])
        self.assertEqual(self.relations(tables['orders']), {
            ('belongs_to', 'user', 'users', 'user_id'),
            ('has_and_belongs_to_many', 'products', 'shop_products', 'order_products')})
        self.assertEqual(self.relations(tables['users']), {
            ('has_one', 'profile', 'profiles', None), ('has_many', 'orders', 'orders', None)})

    @unittest.skipUnless(duckdb, 'duckdb not installed')
    def test_duckdb(self):
        connection = duckdb.connect(str(self.tmp / 'shop.duckdb'))
        connection.execute("""
            CREATE TABLE team (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL);
            CREATE TABLE badge (id INTEGER PRIMARY KEY, team_id INTEGER UNIQUE REFERENCES team(id),
                                price DECIMAL(8,2) DEFAULT 0);
            COMMENT ON TABLE team IS 'Who plays';""")
        connection.close()
        tables, _ = self.erdscope('duckdb:///shop.duckdb', '--no-config', '--adapter', PLUGINS / 'duckdb_plugin.py')
        self.assertEqual(tables['team']['comment'], 'Who plays')
        self.assertEqual(self.column(tables['badge'], 'price')['sql_type'], 'DECIMAL(8,2)')
        self.assertEqual(self.relations(tables['badge']), {('has_one', 'team', 'team', 'team_id')})


class TestGuide(PluginCase):
    def write(self, guide, name, file):
        path = self.tmp / file
        path.parent.mkdir(exist_ok=True)
        path.write_text(block(guide, name), encoding='utf-8')

    def test_code_plugins(self):
        for guide in GUIDES:
            with self.subTest(guide.name):
                self.write(guide, 'smallest', 'my_plugin.py')
                small, _ = self.erdscope('--no-config', '--adapter', 'my_plugin.py', '--models', '.')
                self.assertEqual(self.relations(small['orders']), {('belongs_to', 'user', 'users', 'user_id')})
                # the second plugin finds the same tables in files, also through the config of the guide
                self.write(guide, 'reading', 'tools/my_plugin.py')
                self.write(guide, 'model', 'src/shop.model')
                read, _ = self.erdscope('--no-config', '--adapter', 'tools/my_plugin.py', '--models', 'src')
                self.assertEqual({n: [c['name'] for c in t['columns']] for n, t in read.items()},
                                 {n: [c['name'] for c in t['columns']] for n, t in small.items()})
                self.assertEqual(self.relations(read['orders']), self.relations(small['orders']))
                try:
                    import yaml  # noqa: F401
                except ImportError:
                    continue
                self.write(guide, 'config', '.erdscope.yml')
                self.assertEqual(self.erdscope()[0], read)

    def test_database_plugin(self):
        for guide in GUIDES:
            with self.subTest(guide.name):
                self.write(guide, 'database-plugin', 'my_plugin.py')
                tables, _ = self.erdscope('mydb://localhost/shop', '--no-config', '--adapter', 'my_plugin.py')
                self.assertEqual(self.relations(tables['orders']), {('belongs_to', 'user', 'users', 'user_id')})

    def test_unknown_input_points_to_the_guide(self):
        for args in (['--models', '.'], ['mydb://localhost/shop']):
            r = subprocess.run([sys.executable, str(ROOT / 'erd.py'), '--no-config', *args], cwd=self.tmp,
                               capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(r.returncode, 1)
            self.assertIn('https://orapli.github.io/erdscope/plugins.html', r.stderr)


if __name__ == '__main__':
    unittest.main()
