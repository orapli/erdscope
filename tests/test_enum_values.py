"""The allowed values of a column: read from every source that states them, and
shown in the outputs."""
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)


class Sources(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name, text):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def values(self, *args, table='posts'):
        r = subprocess.run([sys.executable, str(ROOT / 'erd.py'), *map(str, args),
                            '--emit-json', '-', '--no-html'], capture_output=True, text=True, cwd=self.dir)
        self.assertEqual(r.returncode, 0, r.stderr)
        columns = json.loads(r.stdout)['schema']['tables'][table]['columns']
        return {c['name']: c['values'] for c in columns if 'values' in c}

    def test_type_text(self):
        self.assertEqual(erd.enum_values("enum('a','it''s','x,y')"), ['a', "it's", 'x,y'])
        self.assertEqual(erd.enum_values("SET('r','w')"), ['r', 'w'])
        self.assertEqual(erd.enum_values('enumeration'), [])

    def test_sql(self):
        path = self.write('s.sql', """
            CREATE TYPE public.mood AS ENUM ('ok', 'it''s bad');
            CREATE TABLE posts (id int PRIMARY KEY, mood public.mood NOT NULL, moods mood[],
                                size enum('s','m'), body text);""")
        self.assertEqual(self.values(path), {
            'mood': ['ok', "it's bad"], 'moods': ['ok', "it's bad"], 'size': ['s', 'm']})

    def test_rails_schema_and_models(self):
        self.write('app/models/post.rb', """
            class Post < ApplicationRecord
              enum :status, { draft: 0, live: 1 }, prefix: true
              enum kind: %i[news blog]
              enum :level, low: 'l', high: 'h'
              enum :absent, [:x]
            end""")
        self.write('db/schema.rb', """
            ActiveRecord::Schema[7.1].define(version: 1) do
              create_enum "mood", ["happy", "sad"]
              create_table "posts" do |t|
                t.integer "status"
                t.integer "kind"
                t.string "level"
                t.enum "mood", enum_type: "mood"
              end
            end""")
        config = self.write('c.json', json.dumps({'version': 1, 'sources': [
            {'id': 's', 'type': 'rails.schema', 'path': 'db/schema.rb'}, {'id': 'm', 'type': 'rails.models', 'path': '.'}]}))
        self.assertEqual(self.values('--config', config), {
            'status': ['0 = draft', '1 = live'], 'kind': ['0 = news', '1 = blog'],
            'level': ['l', 'h'], 'mood': ['happy', 'sad']})

    def test_prisma(self):
        path = self.write('schema.prisma', """
            enum Role {
              USER
              ADMIN @map("admin") // boss
              @@map("roles")
            }
            model posts {
              id   Int  @id
              role Role @default(USER)
            }""")
        self.assertEqual(self.values('--models', path), {'role': ['USER', 'admin']})

    def test_django(self):
        self.write('manage.py', '')
        self.write('blog/models.py', """
from django.db import models
SIZES = [('s', 'Small'), ('m', 'Medium')]
class Level(models.IntegerChoices):
    LOW = 1, 'Low'
    HIGH = 2
class Post(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'd', _('Draft')
        LIVE = 'l'
    KINDS = ((1, 'News'), (2, _('Blog')))
    status = models.CharField(max_length=1, choices=Status.choices)
    kind = models.IntegerField(choices=KINDS)
    size = models.CharField(max_length=1, choices=SIZES)
    level = models.IntegerField(choices=Level)
    other = models.IntegerField(choices=make())
""")
        self.assertEqual(self.values('--models', self.dir, table='blog_post'), {
            'status': ['d', 'l'], 'kind': ['1 = News', '2 = Blog'], 'size': ['s', 'm'],
            'level': ['1 = LOW', '2 = HIGH']})

    def test_sqlalchemy(self):
        path = self.write('models.py', """
import enum
from sqlalchemy import Column, Enum, Integer
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
class Base(DeclarativeBase): pass
class Status(str, enum.Enum):
    DRAFT = 'draft'
    LIVE = 'live'
class Post(Base):
    __tablename__ = 'posts'
    id = Column(Integer, primary_key=True)
    size = Column(Enum('s', 'm', name='size'))
    status = Column(Enum(Status))
    by_value = Column(Enum(Status, values_callable=lambda e: [m.value for m in e]))
    mapped: Mapped[Status] = mapped_column()
    bare: Mapped[Status]
""")
        names = ['DRAFT', 'LIVE']
        self.assertEqual(self.values('--models', path), {
            'size': ['s', 'm'], 'status': names, 'by_value': ['draft', 'live'], 'mapped': names, 'bare': names})

    def test_dbml(self):
        self.write('s.dbml', """
Enum status {
  draft [note: 'x']
  "in review" // y
}
Table posts {
  id int [pk]
  status status
}""")
        config = self.write('c.json', json.dumps({'version': 1, 'sources': [
            {'id': 'd', 'type': 'dbml', 'path': 's.dbml'}]}))
        self.assertEqual(self.values('--config', config), {'status': ['draft', 'in review']})


class Outputs(unittest.TestCase):
    TABLES = {'posts': {'columns': [
        {'name': 'mood', 'type': 'mood', 'sql_type': 'mood', 'nullable': True, 'values': ['a', 'b']}],
        'associations': []}}

    def test_database_rows(self):
        tables = erd.mysql_ir([('t', '')], [
            ('t', 'a', 'enum', "enum('x','y')", 'NO', '', None, '', ''),
            ('t', 'b', 'mood', 'mood', 'NO', '', None, '', '', '["p, q", "r"]'),
            ('t', 'c', 'int', 'int', 'NO', '', None, '', '', None)], [], [])
        self.assertEqual([c.get('values') for c in tables['t']['columns']], [['x', 'y'], ['p, q', 'r'], None])

    def test_digest(self):
        self.assertIn('mood (a|b)', erd.emit_digest_document(self.TABLES, {}, {}))

    def test_diff(self):
        def changed(old, new):
            left = [{'name': 'm', 'type': 'mood', 'nullable': True, **new}]
            right = [{'name': 'm', 'type': 'mood', 'nullable': True, **old}]
            return erd._diff_columns(left, right)
        text = json.dumps(changed({'values': ['a']}, {'values': ['a', 'b']}))
        self.assertIn('"values": {"old": "a", "new": "a, b"}', text)
        # a snapshot written before values were recorded is not a difference
        self.assertNotIn('values', json.dumps(changed({}, {'values': ['a']})))

    def test_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'c.json'
            for values, ok in ((['a'], True), ('a', False), ([1], False)):
                path.write_text(json.dumps({'version': 1, 'tables': {'t': {'columns': [
                    {'name': 'm', 'type': 'string', 'values': values}]}}}))
                with self.subTest(values=values), contextlib.redirect_stderr(io.StringIO()):
                    r = subprocess.run([sys.executable, str(ROOT / 'erd.py'), '--config', str(path), '--no-html',
                                        '--emit-json', '-'], capture_output=True, text=True)
                    self.assertEqual(r.returncode == 0, ok, r.stderr)


if __name__ == '__main__':
    unittest.main()
