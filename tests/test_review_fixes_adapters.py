"""Regression tests for the adapter review fixes (DB adapters, framework
overlays, rails.schema). Each test fails without its corresponding fix.

    python3 -m unittest tests.test_review_fixes_adapters -v
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)


def _write(d, rel, text):
    p = Path(d) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding='utf-8')
    return p


# 1. rails.schema singularizer / FK default-column fallback -------------------
class RailsSchemaSingularize(unittest.TestCase):
    def test_singularize(self):
        s = erd._singularize
        for plural, single in [('purchases', 'purchase'), ('releases', 'release'),
                               ('courses', 'course'), ('sizes', 'size'),
                               ('movies', 'movie'), ('boxes', 'box'),
                               ('addresses', 'address'), ('categories', 'category'),
                               ('statuses', 'status'), ('quizzes', 'quiz'),
                               ('users', 'user')]:
            self.assertEqual(s(plural), single, plural)

    def test_add_foreign_key_default_column_resolves(self):
        schema = '''ActiveRecord::Schema.define(version: 1) do
  create_table "purchases", force: :cascade do |t|
    t.string "n"
  end
  create_table "movies", force: :cascade do |t|
    t.string "n"
  end
  create_table "orders", force: :cascade do |t|
    t.integer "purchase_id"
    t.integer "movie_id"
  end
  add_foreign_key "orders", "purchases"
  add_foreign_key "orders", "movies"
end
'''
        with tempfile.TemporaryDirectory() as d:
            res = erd.rails_schema_provider(_write(d, 'schema.rb', schema))
        self.assertEqual(res['warnings'], [])
        targets = {a['target'] for a in res['tables']['orders']['associations']}
        self.assertEqual(targets, {'purchases', 'movies'})

    def test_fallback_candidate_when_guess_wrong(self):
        # 'houses' -> primary guess 'hous_id'; real column is house_id
        schema = '''ActiveRecord::Schema.define(version: 1) do
  create_table "houses", force: :cascade do |t|
    t.string "n"
  end
  create_table "keys", force: :cascade do |t|
    t.integer "house_id"
  end
  add_foreign_key "keys", "houses"
end
'''
        with tempfile.TemporaryDirectory() as d:
            res = erd.rails_schema_provider(_write(d, 'schema.rb', schema))
        self.assertEqual(res['warnings'], [])
        self.assertEqual(res['tables']['keys']['associations'][0]['foreign_key'], 'house_id')


# 2. Prisma ---------------------------------------------------------------
class PrismaStrings(unittest.TestCase):
    def test_braces_and_slashes_in_strings(self):
        schema = '''model User {
  id String @id
}

model Account {
  id       Int    @id
  settings Json   @default("{}")
  ownerId  String @default("https://x") @unique // trailing comment
  owner    User   @relation(fields: [ownerId], references: [id])
  after    String
}
'''
        with tempfile.TemporaryDirectory() as d:
            tables = erd.parse_prisma(_write(d, 'schema.prisma', schema))
        cols = {c['name'] for c in tables['Account']['columns']}
        self.assertIn('after', cols)  # block not cut at the `}` inside "{}"
        self.assertIn('settings', cols)
        owner = [a for a in tables['Account']['associations'] if a['name'] == 'owner'][0]
        self.assertEqual(owner['type'], 'has_one')  # @unique survived the // in the string


# 3/4. SQLAlchemy ----------------------------------------------------------
class SQLAlchemyFixes(unittest.TestCase):
    def test_schema_qualified_foreign_key_and_annotation_only(self):
        src = '''from sqlalchemy import ForeignKey
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from typing import List, Optional


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    nick: Mapped[Optional[str]]
    posts: Mapped[List["Post"]] = relationship()


class Post(Base):
    __tablename__ = "posts"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]
    owner: Mapped["User"]
    user_id: Mapped[int] = mapped_column(ForeignKey("app.users.id"))
'''
        with tempfile.TemporaryDirectory() as d:
            tables, _ = erd.parse_sqlalchemy(_write(d, 'models.py', src))
        users = {c['name']: c for c in tables['users']['columns']}
        self.assertEqual(users['name']['type'], 'string')
        self.assertFalse(users['name']['nullable'])
        self.assertTrue(users['nick']['nullable'])
        self.assertNotIn('posts', users)
        posts = {c['name'] for c in tables['posts']['columns']}
        self.assertIn('title', posts)
        self.assertNotIn('owner', posts)  # relationship-style annotation
        fk = [a for a in tables['posts']['associations'] if a.get('foreign_key') == 'user_id']
        self.assertEqual(fk[0]['target'], 'users')


# 5. Django determinism ----------------------------------------------------
class DjangoDeterminism(unittest.TestCase):
    def test_table_order_independent_of_hashseed(self):
        code = ('import importlib.util, json, sys\n'
                'from pathlib import Path\n'
                f'spec = importlib.util.spec_from_file_location("erd", {str(ROOT / "erd.py")!r})\n'
                'erd = importlib.util.module_from_spec(spec); spec.loader.exec_module(erd)\n'
                f'r = erd.django_provider(Path({str(ROOT / "tests" / "fixture_django_advanced")!r}))\n'
                'print(json.dumps(r["tables"]))\n')
        outs = []
        for seed in ('1', '2', '3', '12345'):
            env = dict(os.environ, PYTHONHASHSEED=seed)
            r = subprocess.run([sys.executable, '-c', code], capture_output=True,
                               env=env, cwd=str(ROOT))
            self.assertEqual(r.returncode, 0, r.stderr.decode('utf-8', 'replace'))
            outs.append(r.stdout.decode('utf-8'))
        self.assertEqual(len(set(outs)), 1)


# 6. Rails option forms -----------------------------------------------------
class RailsOptionForms(unittest.TestCase):
    def test_symbol_and_hashrocket_options(self):
        models = '''class Reply < ApplicationRecord
  belongs_to :author, class_name: "User", foreign_key: :author_id
  belongs_to :topic, :class_name => "Topic", :foreign_key => "t_id"
  belongs_to :editor, class_name: :User, foreign_key: :editor_ref
end
'''
        with tempfile.TemporaryDirectory() as d:
            _write(d, 'reply.rb', models)
            res = erd.rails_provider(Path(d))
        a = {x['name']: x for x in res['tables']['replies']['associations']}
        self.assertEqual(a['author']['foreign_key'], 'author_id')
        self.assertEqual(a['topic']['target'], 'topics')
        self.assertEqual(a['topic']['foreign_key'], 't_id')
        self.assertEqual(a['editor']['target'], 'users')
        self.assertEqual(a['editor']['foreign_key'], 'editor_ref')


    def _tables(self, base_body):
        """Three models on an ApplicationRecord with the given class body."""
        with tempfile.TemporaryDirectory() as d:
            _write(d, 'application_record.rb',
                   'class ApplicationRecord < ActiveRecord::Base' + base_body)
            _write(d, 'user.rb', 'class User < ApplicationRecord\n  has_many :posts\nend\n')
            _write(d, 'post.rb', 'class Post < ApplicationRecord\n  belongs_to :user\nend\n')
            _write(d, 'admin.rb', 'class Admin < User\nend\n')
            return set(erd.rails_provider(Path(d))['tables'])

    def test_primary_abstract_class_is_not_a_model(self):
        # `rails new` has generated `primary_abstract_class` (not
        # `self.abstract_class = true`) since Rails 7. Missing it made
        # ApplicationRecord look like a concrete STI root, so every model
        # collapsed into one `application_records` table with no warning.
        for body in ('\n  primary_abstract_class\nend\n',
                     '\n  self.primary_abstract_class\nend\n',
                     '; primary_abstract_class; end\n',
                     '\n  self.abstract_class = true\nend\n'):
            with self.subTest(body=body):
                self.assertEqual(self._tables(body), {'users', 'posts'})

    def test_primary_abstract_class_must_be_a_real_call(self):
        # a comment or a longer identifier must not mark the class abstract
        for body in ('\n  # primary_abstract_class\nend\n',
                     '\n  primary_abstract_class_name = 1\nend\n'):
            with self.subTest(body=body):
                self.assertEqual(self._tables(body), {'application_records'})

    def _assocs(self, name, body):
        with tempfile.TemporaryDirectory() as d:
            _write(d, f'{name}.rb',
                   f'class {name.capitalize()} < ApplicationRecord\n  {body}\nend\n')
            t, = erd.rails_provider(Path(d))['tables'].values()
            return t['associations']

    def test_delegated_type_is_a_polymorphic_belongs_to(self):
        a, = self._assocs('entry', 'delegated_type :entryable, types: %w[ Message Note ], '
                                   'dependent: :destroy')
        self.assertEqual((a['type'], a['name'], a['foreign_key'], a['polymorphic']),
                         ('belongs_to', 'entryable', 'entryable_id', True))

    def test_composite_foreign_key_does_not_invent_a_column(self):
        for opt in ('foreign_key: [:shop_id, :old_order_id]',
                    'foreign_key: %i[shop_id old_order_id]',
                    'query_constraints: [:shop_id, :old_order_id]'):
            with self.subTest(opt=opt):
                a, = self._assocs('item', f'belongs_to :order, {opt}')
                self.assertEqual(a['target'], 'orders')
                self.assertNotIn('foreign_key', a)

# 7. Laravel -----------------------------------------------------------------
class LaravelFixes(unittest.TestCase):
    def _run(self, files):
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                _write(d, name, text)
            return erd.laravel_provider(Path(d))

    def test_abstract_class_is_not_a_model(self):
        res = self._run({
            'BaseModel.php': '<?php\nabstract class BaseModel extends Model {}\n',
            'Post.php': '<?php\nclass Post extends BaseModel {\n'
                        'public function c() { return $this->hasMany(Comment::class); }\n}\n',
            'Comment.php': '<?php\nclass Comment extends Model {}\n',
        })
        self.assertNotIn('base_models', res['tables'])

    def test_hash_comment_and_attributes(self):
        res = self._run({
            'Post.php': '<?php\nclass Post extends Model {\n'
                        '#[Foo]\npublic function c() { return $this->hasMany(Comment::class); }\n'
                        'public function l() {\n'
                        "    $u = 'a#b'; # $this->hasMany(Legacy::class)\n"
                        "    $v = 'http://x'; $this->hasMany(Real::class);\n"
                        '    // $this->hasMany(Old::class)\n'
                        '}\n}\n'
                        'class Comment extends Model {}\n',
        })
        targets = [a['target'] for a in res['tables']['posts']['associations']]
        self.assertEqual(sorted(targets), ['comments', 'reals'])

    def test_unsupported_relations_warn(self):
        res = self._run({
            'Country.php': '<?php\nclass Country extends Model {\n'
                           'public function posts() { return $this->hasManyThrough(Post::class, User::class); }\n'
                           'public function owner() { return $this->hasOneThrough(Owner::class, Car::class); }\n'
                           'public function tags() { return $this->morphedByMany(Tag::class, "taggable"); }\n}\n',
        })
        text = '\n'.join(res['warnings'])
        for m in ('hasManyThrough', 'hasOneThrough', 'morphedByMany'):
            self.assertIn(m, text)


# 8. Single _split_top_level -------------------------------------------------
class SplitTopLevelDeduped(unittest.TestCase):
    def test_single_definition(self):
        n = 0
        for p in (ROOT / 'src' / 'erdscope').rglob('*.py'):
            n += p.read_text(encoding='utf-8').count('\ndef _split_top_level(')
        self.assertEqual(n, 1)


# 9. MySQL functional index ------------------------------------------------
class MySQLFunctionalIndex(unittest.TestCase):
    def test_empty_column_names_dropped(self):
        tables = erd.mysql_ir(
            [('t', '')],
            [('t', 'id', 'int', 'int', 'NO', 'PRI', None, '', ''),
             ('t', 'a', 'int', 'int', 'NO', '', None, '', '')],
            [],
            [('t', 'fn_idx', 1, 1, ''),
             ('t', 'mixed', 0, 1, 'a'), ('t', 'mixed', 0, 2, '')])
        names = {ix['name']: ix for ix in tables['t']['indexes']}
        self.assertNotIn('fn_idx', names)
        self.assertEqual(names['mixed']['columns'], ['a'])
        self.assertFalse(names['mixed']['unique'])
        erd.validate_tables_ir(tables, require_complete=True)


# 10. PostgreSQL INCLUDE columns ---------------------------------------------
class PostgresIncludeColumns(unittest.TestCase):
    def test_index_query_restricts_to_key_columns(self):
        captured = []
        real = erd.postgres_query_rows

        def fake(url, sql):
            captured.append(sql)
            return []
        erd.postgres_query_rows = fake
        try:
            erd.parse_postgres('postgres://u@h/db')
        finally:
            erd.postgres_query_rows = real
        idx_sql = [s for s in captured if 'pg_index ix' in s and 'unnest(ix.indkey)' in s][0]
        self.assertIn('indnkeyatts', idx_sql)
        # the restriction must be in WHERE, not in the LEFT JOIN's ON clause
        self.assertGreater(idx_sql.index('indnkeyatts'), idx_sql.index('WHERE'))


# 11. URL decoding / CLI output handling ---------------------------------------
class _FakeRun:
    def __init__(self, stdout=b'', returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, b'', returncode


class CliAdapterHandling(unittest.TestCase):
    def _capture(self, fn, url, stdout):
        calls = []
        real = erd.subprocess.run

        def fake(cmd, **kw):
            calls.append((cmd, kw))
            return _FakeRun(stdout)
        erd.subprocess.run = fake
        try:
            rows = fn(url, 'SELECT 1')
        finally:
            erd.subprocess.run = real
        return rows, calls[0]

    def _no_driver(self, name):
        saved = sys.modules.get(name, 'MISSING')
        sys.modules[name] = None  # makes `import name` raise ImportError
        return name, saved

    def _restore(self, name, saved):
        if saved == 'MISSING':
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = saved

    def test_mysql_cli(self):
        guard = self._no_driver('pymysql')
        try:
            rows, (cmd, kw) = self._capture(
                erd.mysql_query_rows, 'mysql://us%40er:p%40ss@h:3306/my%5Fdb',
                'a b\x1cc\tz\nsecond\n'.encode('utf-8'))
        finally:
            self._restore(*guard)
        self.assertIn('us@er', cmd)
        self.assertEqual(kw['env']['MYSQL_PWD'], 'p@ss')
        self.assertEqual(cmd[-3], 'my_db')
        self.assertEqual(rows, [('a b\x1cc', 'z'), ('second',)])
        self.assertNotIn('text', kw)

    def test_postgres_cli(self):
        guard = self._no_driver('psycopg')
        guard2 = self._no_driver('psycopg2')
        try:
            rows, (cmd, kw) = self._capture(
                erd.postgres_query_rows, 'postgres://us%40er:p%40ss@h:5432/db',
                'x\u0085y\x0cz\n'.encode('utf-8'))
        finally:
            self._restore(*guard2)
            self._restore(*guard)
        self.assertIn('us@er', cmd)
        self.assertEqual(kw['env']['PGPASSWORD'], 'p@ss')
        self.assertEqual(kw['env']['PGCLIENTENCODING'], 'UTF8')
        self.assertEqual(rows, [('x\u0085y\x0cz',)])


if __name__ == '__main__':
    unittest.main()
