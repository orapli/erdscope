"""Regression tests for the merge / IR contract fixes (config drop scoping,
FK-less reconcile coverage, --only/--exclude case, composite PK/FK handling,
DBML has_one emission, partial unique indexes).

Run from the repository root:
    python3 -m unittest tests.test_merge_contract_fixes -v
"""
import contextlib
import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)


def db_layer(tables):
    return erd.make_provider_result('db', 'mysql', tables)


def cfg_layer(tables):
    return erd.make_provider_result('config', 'config', tables)


def merge(layers):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        out = erd.merge_ir(layers)
    return out, err.getvalue()


def col(name, **kw):
    return {'name': name, 'type': 'bigint', 'nullable': False,
            'primary': name == 'id', **kw}


def users_posts(db_assocs=None, extra_cols=('user_id',)):
    return {
        'users': {'columns': [col('id')], 'indexes': [], 'primary_key': 'id',
                  'associations': []},
        'posts': {'columns': [col('id')] + [col(c) for c in extra_cols],
                  'indexes': [], 'primary_key': 'id',
                  'associations': db_assocs or []},
    }


def db_fk(name, fk, target='users', typ='belongs_to'):
    return {'type': typ, 'name': name, 'target': target, 'foreign_key': fk,
            'db_fk': True}


class TestConfigDropScope(unittest.TestCase):
    def posts(self, cfg_assocs, db_assocs=None, mode=None):
        frag = {'associations': cfg_assocs}
        if mode:
            frag['associations_mode'] = mode
        layers = [db_layer(users_posts(db_assocs))] if db_assocs is not None else []
        layers.append(cfg_layer({'posts': frag}))
        out, _ = merge(layers)
        return out['posts']

    DROP = {'target': 'users', 'foreign_key': 'user_id', 'drop': True}
    READD = {'type': 'belongs_to', 'name': 'author', 'target': 'users',
             'foreign_key': 'user_id'}

    def test_drop_then_readd_keeps_readd(self):
        p = self.posts([self.DROP, self.READD])
        self.assertEqual([a['name'] for a in p['associations']], ['author'])
        self.assertEqual(p['associations'][0]['provenance'], 'manual')
        self.assertEqual(p['fk_columns'], ['user_id'])

    def test_drop_removes_lower_layer_but_keeps_readd(self):
        p = self.posts([self.DROP, self.READD], db_assocs=[db_fk('user', 'user_id')])
        self.assertEqual([a['name'] for a in p['associations']], ['author'])

    def test_same_name_drop_and_readd_at_merge_level(self):
        # config.py's load-time duplicate-identity check rejects this pair in a
        # real config file; the merge itself must still not eat the re-add.
        drop = dict(self.DROP, name='author')
        p = self.posts([drop, self.READD], db_assocs=[db_fk('author', 'user_id')])
        self.assertEqual([a['name'] for a in p['associations']], ['author'])
        self.assertEqual(p['associations'][0]['provenance'], 'manual')

    def test_drop_alone_removes_all_owner_fk_on_column(self):
        p = self.posts([self.DROP],
                       db_assocs=[db_fk('user', 'user_id'), db_fk('author', 'user_id')])
        self.assertEqual(p['associations'], [])
        self.assertEqual(p['fk_columns'], [])

    def test_named_drop_removes_only_that_name(self):
        p = self.posts([dict(self.DROP, name='author')],
                       db_assocs=[db_fk('user', 'user_id'), db_fk('author', 'user_id')])
        self.assertEqual([a['name'] for a in p['associations']], ['user'])

    def test_replace_mode_with_drop_and_readd(self):
        p = self.posts([self.DROP, self.READD], db_assocs=[db_fk('user', 'user_id')],
                       mode='replace')
        self.assertEqual([a['name'] for a in p['associations']], ['author'])


class TestReconcileFkLess(unittest.TestCase):
    def run_merge(self, db_assocs, cfg_users_assocs, extra_cols):
        tables = users_posts(db_assocs, extra_cols)
        layers = [db_layer(tables),
                  cfg_layer({'users': {'associations': cfg_users_assocs}})]
        out, _ = merge(layers)
        return out

    HAS_MANY = {'type': 'has_many', 'name': 'posts', 'target': 'posts'}

    def test_two_fks_unconventional_second_is_kept(self):
        out = self.run_merge(
            [db_fk('author', 'author_id'), db_fk('editor', 'editor_id')],
            [self.HAS_MANY], ('author_id', 'editor_id'))
        p = out['posts']
        self.assertEqual(sorted(a['name'] for a in p['associations']), ['author', 'editor'])
        self.assertEqual(p['fk_columns'], ['author_id', 'editor_id'])

    def test_two_fks_conventional_one_is_covered(self):
        out = self.run_merge(
            [db_fk('user', 'user_id'), db_fk('editor', 'editor_id')],
            [self.HAS_MANY], ('user_id', 'editor_id'))
        p = out['posts']
        self.assertEqual([a['name'] for a in p['associations']], ['editor'])
        self.assertEqual(p['fk_columns'], ['editor_id'])

    def test_single_fk_still_covered(self):
        out = self.run_merge([db_fk('author', 'author_id')], [self.HAS_MANY],
                             ('author_id',))
        self.assertEqual(out['posts']['associations'], [])

    def test_explicit_with_foreign_key_uses_column_match(self):
        out = self.run_merge(
            [db_fk('user', 'user_id'), db_fk('editor', 'editor_id')],
            [dict(self.HAS_MANY, foreign_key='editor_id')], ('user_id', 'editor_id'))
        self.assertEqual([a['name'] for a in out['posts']['associations']], ['user'])

    def test_has_one_promotion_unchanged(self):
        tables = users_posts([db_fk('profile', 'user_id', typ='has_one')])
        cfg = {'posts': {'associations': [
            {'type': 'belongs_to', 'name': 'user', 'target': 'users'}]}}
        out, _ = merge([db_layer(tables), cfg_layer(cfg)])
        types = [a['type'] for a in out['posts']['associations']]
        self.assertEqual(types, ['has_one'])

    def test_self_referential_pair(self):
        tables = {'emps': {'columns': [col('id'), col('manager_id'), col('mentor_id')],
                           'indexes': [], 'primary_key': 'id',
                           'associations': [db_fk('manager', 'manager_id', 'emps'),
                                            db_fk('mentor', 'mentor_id', 'emps')]}}
        cfg = {'emps': {'associations': [
            {'type': 'has_many', 'name': 'reports', 'target': 'emps'}]}}
        out, _ = merge([db_layer(tables), cfg_layer(cfg)])
        names = sorted(a['name'] for a in out['emps']['associations'])
        self.assertEqual(names, ['manager', 'mentor', 'reports'])


class TestOnlyExcludeCase(unittest.TestCase):
    def _run(self, *flags):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / 's.dbml').write_text(
                'Table Users {\n  id integer [pk]\n}\nTable orders {\n  id integer [pk]\n}\n',
                encoding='utf-8')
            (d / 'c.json').write_text(
                '{"sources": [{"id": "s", "type": "dbml", "path": "s.dbml"}]}', encoding='utf-8')
            return subprocess.run(
                [sys.executable, str(ROOT / 'erd.py'), '--config', 'c.json', '--no-html',
                 '--emit-json', '-'] + list(flags),
                cwd=tmp, capture_output=True, text=True, encoding='utf-8')

    def test_only_is_case_sensitive(self):
        r = self._run('--only', 'users*')
        self.assertNotEqual(r.returncode, 0)  # `Users` must not match `users*`
        r = self._run('--only', 'Users*')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(json.loads(r.stdout)['schema']['tables']), ['Users'])

    def test_exclude_is_case_sensitive(self):
        r = self._run('--exclude', 'users*')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(json.loads(r.stdout)['schema']['tables']), ['Users', 'orders'])


COMPOSITE = ['order_id', 'item_id']
SCHEMA_RB = ('ActiveRecord::Schema[7.1].define(version: 1) do\n'
             '  create_table "order_items", primary_key: ["order_id", "item_id"] do |t|\n'
             '    t.bigint "order_id", null: false\n'
             '    t.bigint "item_id", null: false\n  end\nend\n')


def _assert_composite_pk(tc, tables, tname='order_items'):
    t = tables[tname]
    tc.assertEqual(t['primary_key'], COMPOSITE)
    tc.assertEqual([c['name'] for c in t['columns'] if c['primary']], COMPOSITE)


def _typed(text, fname, typ):
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / fname
        p.write_text(text, encoding='utf-8')
        specs = erd.normalize_input_specs([], [{'id': 'src', 'type': typ, 'path': str(p)}])
        with contextlib.redirect_stderr(io.StringIO()):
            [res] = erd.run_input_specs(specs, {})
    return res


def _mysql_pk_rows(table, cols):
    return [(table, c, 'bigint', 'bigint', 'NO', 'PRI', None, '', '') for c in cols]


class TestCompositePrimaryKeyContract(unittest.TestCase):
    """Every PK column has primary: true; primary_key is a str for one column,
    an ordered list for a composite one, None for none."""

    def test_mysql_ir(self):
        rows = _mysql_pk_rows('order_items', COMPOSITE) + [
            ('order_items', 'qty', 'int', 'int', 'YES', '', None, '', '')]
        tables = erd.mysql_ir([('order_items', '')], rows, [], [])
        self.assertEqual(tables['order_items']['primary_key'], COMPOSITE)
        out, err = merge([db_layer(tables)])
        _assert_composite_pk(self, out)
        self.assertEqual(err, '')

    def test_single_and_none(self):
        rows = _mysql_pk_rows('a', ['id']) + [
            ('b', 'x', 'int', 'int', 'YES', '', None, '', '')]
        tables = erd.mysql_ir([('a', ''), ('b', '')], rows, [], [])
        out, _ = merge([db_layer(tables)])
        self.assertEqual(out['a']['primary_key'], 'id')
        self.assertIsNone(out['b']['primary_key'])

    def test_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'c.db'
            conn = sqlite3.connect(str(path))
            conn.execute('CREATE TABLE order_items (order_id INTEGER, item_id INTEGER, '
                         'qty INTEGER, PRIMARY KEY (order_id, item_id))')
            conn.commit()
            conn.close()
            res = db_layer(erd.parse_sqlite('sqlite:///' + str(path)))
        out, _ = merge([res])
        _assert_composite_pk(self, out)

    def test_prisma(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'schema.prisma'
            p.write_text('model order_items {\n  order_id Int\n  item_id Int\n'
                         '  @@id([order_id, item_id])\n}\n', encoding='utf-8')
            res = erd.prisma_provider(p)
        out, _ = merge([res])
        _assert_composite_pk(self, out)

    def test_sqlalchemy_collects_every_primary_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'models.py'
            p.write_text(
                'from sqlalchemy import Column, Integer\n'
                'from sqlalchemy.orm import declarative_base\n'
                'Base = declarative_base()\n'
                'class OrderItem(Base):\n'
                '    __tablename__ = "order_items"\n'
                '    order_id = Column(Integer, primary_key=True)\n'
                '    item_id = Column(Integer, primary_key=True)\n', encoding='utf-8')
            tables, _ = erd.parse_sqlalchemy(p)
        self.assertEqual(tables['order_items']['primary_key'], COMPOSITE)
        out, _ = merge([erd.make_provider_result('framework', 'sqlalchemy', tables)])
        _assert_composite_pk(self, out)

    def test_rails_schema(self):
        out, _ = merge([_typed(SCHEMA_RB, 'schema.rb', 'rails.schema')])
        _assert_composite_pk(self, out)

    def test_dbml(self):
        dbml = 'Table order_items {\n  order_id bigint [pk]\n  item_id bigint [pk]\n}\n'
        out, _ = merge([_typed(dbml, 's.dbml', 'dbml')])
        _assert_composite_pk(self, out)

    def test_db_plus_schema_rb_composite_has_no_conflict_warning(self):
        db = db_layer(erd.mysql_ir([('order_items', '')],
                                   _mysql_pk_rows('order_items', COMPOSITE), [], []))
        out, err = merge([db, _typed(SCHEMA_RB, 'schema.rb', 'rails.schema')])
        _assert_composite_pk(self, out)
        self.assertEqual(err, '')

    def test_config_authoritative_pk_still_resets_flags(self):
        db = db_layer(erd.mysql_ir([('t', '')], _mysql_pk_rows('t', ['a', 'b']), [], []))
        out, _ = merge([db, cfg_layer({'t': {'primary_key': 'b'}})])
        self.assertEqual(out['t']['primary_key'], 'b')
        self.assertEqual([c['name'] for c in out['t']['columns'] if c['primary']], ['b'])
        out, _ = merge([db, cfg_layer({'t': {'primary_key': None}})])
        self.assertIsNone(out['t']['primary_key'])

    def test_config_composite_keeps_declared_order(self):
        db = db_layer({'t': {'columns': [col('a', primary=False), col('b', primary=False)],
                             'indexes': [], 'associations': [], 'primary_key': None}})
        out, _ = merge([db, cfg_layer({'t': {'primary_key': ['b', 'a']}})])
        self.assertEqual(out['t']['primary_key'], ['b', 'a'])


class TestCompositeFkWarnings(unittest.TestCase):
    def test_prisma_composite_fk_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'schema.prisma'
            p.write_text(
                'model parent {\n  a Int\n  b Int\n  kids child[]\n  @@id([a, b])\n}\n'
                'model child {\n  id Int @id\n  pa Int\n  pb Int\n'
                '  parent parent @relation(fields: [pa, pb], references: [a, b])\n}\n',
                encoding='utf-8')
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                erd.parse_prisma(p)
        msg = err.getvalue()
        self.assertIn('composite foreign key', msg)
        self.assertIn('child', msg)
        self.assertIn('pa, pb', msg)
        self.assertIn('only the first column', msg)

    def test_sqlalchemy_composite_fk_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'models.py'
            p.write_text(
                'from sqlalchemy import Column, Integer, ForeignKeyConstraint\n'
                'from sqlalchemy.orm import declarative_base\n'
                'Base = declarative_base()\n'
                'class Child(Base):\n'
                '    __tablename__ = "child"\n'
                '    __table_args__ = (ForeignKeyConstraint(["pa", "pb"], '
                '["parent.a", "parent.b"]),)\n'
                '    id = Column(Integer, primary_key=True)\n'
                '    pa = Column(Integer)\n    pb = Column(Integer)\n', encoding='utf-8')
            _, warnings = erd.parse_sqlalchemy(p)
        self.assertTrue(any('composite foreign key (pa, pb)' in w and "'child'" in w
                            for w in warnings), warnings)

    def test_sqlite_composite_fk_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'c.db'
            conn = sqlite3.connect(str(path))
            conn.execute('CREATE TABLE parent (a INT, b INT, PRIMARY KEY (a, b))')
            conn.execute('CREATE TABLE child (id INTEGER PRIMARY KEY, pa INT, pb INT, '
                         'FOREIGN KEY (pa, pb) REFERENCES parent (a, b))')
            conn.commit()
            conn.close()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                erd.parse_sqlite('sqlite:///' + str(path))
        self.assertIn('composite foreign key', err.getvalue())
        self.assertIn("'child'", err.getvalue())


class TestDbmlHasOne(unittest.TestCase):
    def test_dbml_one_to_one_ref_round_trips(self):
        text = ('Table users {\n  id bigint [pk]\n}\n'
                'Table profiles {\n  id bigint [pk]\n  user_id bigint\n}\n'
                'Ref: profiles.user_id - users.id\n')
        merged, _ = merge([_typed(text, 's.dbml', 'dbml')])
        schema = erd.canonical_schema(merged, {}, {})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = erd.render_dbml(schema)
        self.assertIn('Ref: profiles.user_id - users.id', out)
        self.assertEqual(err.getvalue(), '')

    def test_rails_style_has_one_not_emitted_and_warned(self):
        # users has_one :profile (the FK profiles.user_id lives on the TARGET)
        tables = {
            'users': {'columns': [col('id')], 'indexes': [], 'primary_key': 'id',
                      'associations': [{'type': 'has_one', 'name': 'profile',
                                        'target': 'profiles', 'foreign_key': 'user_id'}]},
            'profiles': {'columns': [col('id'), col('user_id')], 'indexes': [],
                         'primary_key': 'id', 'associations': []},
        }
        merged, _ = merge([erd.make_provider_result('framework', 'rails', tables)])
        schema = erd.canonical_schema(merged, {}, {})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = erd.render_dbml(schema)
        self.assertNotIn('Ref:', out)
        self.assertIn('1 has_one association(s) not emitted', err.getvalue())


class TestPartialUniqueIndex(unittest.TestCase):
    def test_sqlite_partial_unique_index_does_not_make_fk_one_to_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'p.db'
            conn = sqlite3.connect(str(path))
            conn.execute('CREATE TABLE users (id INTEGER PRIMARY KEY)')
            conn.execute('CREATE TABLE profiles (id INTEGER PRIMARY KEY, user_id INT, '
                         'FOREIGN KEY (user_id) REFERENCES users(id))')
            conn.execute('CREATE UNIQUE INDEX ux_active ON profiles(user_id) '
                         'WHERE user_id > 0')
            conn.execute('CREATE TABLE avatars (id INTEGER PRIMARY KEY, user_id INT, '
                         'FOREIGN KEY (user_id) REFERENCES users(id))')
            conn.execute('CREATE UNIQUE INDEX ux_av ON avatars(user_id)')
            conn.commit()
            conn.close()
            tables = erd.parse_sqlite('sqlite:///' + str(path))
        self.assertEqual(tables['profiles']['associations'][0]['type'], 'belongs_to')
        self.assertEqual(tables['avatars']['associations'][0]['type'], 'has_one')
        # the marker is internal: viewer serialization drops it
        self.assertNotIn('_partial', repr(erd.serialize_for_viewer(tables)))
        # the index itself is still reported unique for display
        ix = [i for i in tables['profiles']['indexes'] if i['name'] == 'ux_active'][0]
        self.assertTrue(ix['unique'])

    def _ir(self, partial):
        return erd.mysql_ir(
            [('users', ''), ('profiles', '')],
            [('users', 'id', 'bigint', 'bigint', 'NO', 'PRI', '', '', ''),
             ('profiles', 'id', 'bigint', 'bigint', 'NO', 'PRI', '', '', ''),
             ('profiles', 'user_id', 'bigint', 'bigint', 'YES', '', '', '', '')],
            [('profiles', 'user_id', 'users')],
            [('profiles', 'ux', '0', '1', 'user_id', partial)])

    def test_postgres_query_flags_partial_and_rows_map(self):
        self.assertIn('ix.indpred IS NOT NULL', erd.postgres_index_sql('public'))
        # postgres_query_rows yields strings
        self.assertEqual(self._ir('1')['profiles']['associations'][0]['type'], 'belongs_to')
        self.assertEqual(self._ir('0')['profiles']['associations'][0]['type'], 'has_one')

    def test_infer_fk_ignores_partial_unique(self):
        tables = {'users': {'columns': [col('id')], 'associations': [], 'indexes': [],
                            'primary_key': 'id'},
                  'profiles': {'columns': [col('id'), col('user_id')], 'associations': [],
                               'primary_key': 'id',
                               'indexes': [{'name': 'ux', 'columns': ['user_id'],
                                            'unique': True, '_partial': True}]}}
        erd.infer_fk_associations(tables)
        self.assertEqual(tables['profiles']['associations'][0]['type'], 'belongs_to')


if __name__ == '__main__':
    unittest.main()
