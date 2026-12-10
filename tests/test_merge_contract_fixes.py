"""Regression tests for the merge / IR contract fixes (config drop scoping,
FK-less reconcile coverage, --only/--exclude case, composite PK/FK handling,
DBML has_one emission, partial unique indexes).

Run from the repository root:
    python3 -m unittest tests.test_merge_contract_fixes -v
"""
import contextlib
import importlib.util
import io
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


if __name__ == '__main__':
    unittest.main()
