"""--diff-html: the marked union of both schemas, the CLI contract, the page."""
import contextlib
import copy
import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

from tests import viewer_ui

try:
    from playwright.sync_api import sync_playwright
    HAVE_PLAYWRIGHT = True
except ImportError:
    HAVE_PLAYWRIGHT = False

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)


def run(*args):
    out, err, argv, code = io.StringIO(), io.StringIO(), sys.argv, 0
    sys.argv = ['erdscope', *map(str, args)]
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            erd.main()
    except SystemExit as e:
        code = e.code
    finally:
        sys.argv = argv
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    """Current run: the demo. Snapshot: the demo with a few things different."""
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.dir = Path(tmp.name)
        run('demo', '--no-html', '--emit-json', cls.dir / 'same.json')
        doc = json.loads((cls.dir / 'same.json').read_text(encoding='utf-8'))
        t = doc['schema']['tables']
        del t['reviews']
        users = t['users']['columns']
        users[:] = [c for c in users if c['name'] != 'email']
        users.insert(1, {'name': 'login</script>', 'type': 'string', 'nullable': False})
        t['orders']['columns'][-1]['type'] = 'integer'
        t['orders']['indexes'] = [{'columns': ['state'], 'unique': False}]
        t['orders']['associations'] = [a for a in t['orders']['associations'] if a['target'] != 'addresses']
        t['old_carts'] = {'columns': [{'name': 'user_id', 'type': 'integer', 'nullable': False}],
                          'indexes': [], 'associations': [
            {'type': 'belongs_to', 'target': 'users', 'name': 'user', 'foreign_key': 'user_id',
             'provenance': 'db_fk'}]}
        (cls.dir / 'old.json').write_text(json.dumps(doc), encoding='utf-8')
        cls.html = cls.dir / 'diff.html'
        cls.result = run('demo', '--diff', cls.dir / 'old.json', '--diff-html', cls.html)

    @staticmethod
    def data(path):
        html = path.read_text(encoding='utf-8')
        return json.loads(re.search(r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', html, re.S).group(1))


class TestDiffHtml(Base):
    def test_report_and_exit_code_are_those_of_plain_diff(self):
        self.assertEqual(self.result[:2], run('demo', '--diff', self.dir / 'old.json')[:2])
        self.assertEqual(self.result[0], 1)

    def test_marks(self):
        d = self.data(self.html)
        t = d['tables']
        self.assertEqual({k: v['diff'] for k, v in t.items() if 'diff' in v},
                         {'reviews': 'added', 'old_carts': 'removed', 'users': 'changed', 'orders': 'changed'})
        self.assertEqual([(c['name'], c.get('diff')) for c in t['users']['columns']][:3],
                         [('id', None), ('login</script>', 'removed'), ('email', 'added')])
        self.assertEqual(t['orders']['columns'][-1]['diff_fields'], {'type': {'old': 'integer', 'new': 'datetime'}})
        self.assertEqual([(i['columns'], i['diff']) for i in t['orders']['indexes']],
                         [(['user_id', 'state'], 'added'), (['state'], 'removed')])
        self.assertEqual({a['target']: a.get('diff') for a in t['orders']['associations']},
                         {'addresses': 'added', 'users': None})
        self.assertTrue(all(x['diff'] == 'added' for x in t['reviews']['columns'] + t['reviews']['associations']))
        self.assertEqual(t['old_carts']['fk_columns'], ['user_id'])
        self.assertEqual({k: d['diff'][k] for k in ('added', 'removed', 'changed', 'other')},
                         {'added': 1, 'removed': 1, 'changed': 2, 'other': 0})

    def test_identical_schema(self):
        code, _, _ = run('demo', '--diff', self.dir / 'same.json', '--diff-html', self.dir / 'same.html')
        self.assertEqual(code, 0)
        self.assertFalse(any('diff' in t for t in self.data(self.dir / 'same.html')['tables'].values()))

    def test_provenance_marks_need_the_flag(self):
        doc = json.loads((self.dir / 'same.json').read_text(encoding='utf-8'))
        for a in doc['schema']['tables']['payments']['associations']:
            a['provenance'] = 'manual'
        (self.dir / 'prov.json').write_text(json.dumps(doc), encoding='utf-8')
        out = self.dir / 'prov.html'
        run('demo', '--diff', self.dir / 'prov.json', '--diff-html', out)
        self.assertNotIn('diff', self.data(out)['tables']['payments'])
        run('demo', '--diff', self.dir / 'prov.json', '--diff-html', out, '--diff-provenance')
        self.assertEqual([a.get('diff') for a in self.data(out)['tables']['payments']['associations']],
                         ['added', 'removed'])

    def test_usage_errors_exit_2_and_never_touch_the_snapshot(self):
        old = self.dir / 'old.json'
        before = old.read_bytes()
        for args in (['--diff-html', 'x.html'], ['--diff', old, '--diff-html', old],
                     ['--diff', old, '--diff-html', '-'],
                     ['--diff', old, '--diff-html', self.dir / 'no' / 'x.html']):
            self.assertEqual(run('demo', *args)[0], 2, args)
        self.assertEqual(old.read_bytes(), before)

    def test_builder_does_not_mutate_its_input(self):
        doc = json.loads((self.dir / 'old.json').read_text(encoding='utf-8'))['schema']
        now = json.loads((self.dir / 'same.json').read_text(encoding='utf-8'))['schema']
        args = [erd.serialize_for_viewer(now['tables']), erd.serialize_for_viewer(doc['tables']), now, doc,
                erd.schema_diff(now, doc)]
        before = copy.deepcopy(args)
        erd.diff_viewer_tables(*args)
        self.assertEqual(args, before)

    def test_only_known_keys_leave_the_snapshot(self):
        doc = json.loads((self.dir / 'old.json').read_text(encoding='utf-8'))
        evil = [{'severity': '"><img src=x onerror=window.X=3>', 'rule': 'r', 'message': 'm'}]
        doc['schema']['tables']['old_carts']['lint'] = evil
        doc['schema']['tables']['old_carts']['columns'][0]['junk'] = evil
        doc['schema']['tables']['users']['columns'][1]['junk'] = evil
        (self.dir / 'evil.json').write_text(json.dumps(doc), encoding='utf-8')
        run('demo', '--diff', self.dir / 'evil.json', '--diff-html', self.dir / 'evil.html')
        self.assertNotIn('onerror=window.X', (self.dir / 'evil.html').read_text(encoding='utf-8'))


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestDiffPage(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def open(self, path):
        page = self.browser.new_page(viewport={'width': 1400, 'height': 900})
        self.addCleanup(page.close)
        self.errors = []
        page.on('pageerror', lambda e: self.errors.append(str(e)))
        page.goto(path.as_uri())
        page.wait_for_selector('.er-node')
        return page

    def test_scopes_and_marks(self):
        page = self.open(self.html)
        shown = lambda: set(page.evaluate('getDisplayTables()'))
        near = shown()
        self.assertTrue({'reviews', 'old_carts', 'users', 'orders', 'products'} <= near)
        self.assertNotIn('activity_logs', near)
        page.click('[data-ds="changes"]')
        self.assertEqual(shown(), {'reviews', 'old_carts', 'users', 'orders'})
        page.click('[data-ds="all"]')
        self.assertEqual(len(shown()), 14)
        self.assertEqual(page.locator('.er-node .n-mark').count(), 4)
        self.assertEqual(page.locator('.er-edge.d-removed').count(), 1)
        self.assertEqual(page.locator('.er-edge.d-added').count(), 3)
        self.assertEqual(self.errors, [])

    def test_old_and_new_value_in_details(self):
        page = self.open(self.html)
        page.evaluate("selectOnly('orders')")
        self.assertIn('type: integer → datetime', page.inner_text('#table-details'))

    def test_nothing_writes_a_schema_with_removed_items(self):
        page = self.open(self.html)
        page.click('#btn-export-toggle')
        self.assertTrue(page.is_visible('#btn-export-svg'))
        for sel in ('#btn-export-mmd', '#btn-export-dbml', '#btn-export-config-copy', '#btn-grid-modal'):
            self.assertFalse(page.is_visible(sel), sel)

    def test_a_reload_shows_the_changes_again(self):
        page = self.open(self.html)
        page.click('#btn-none')
        page.reload()
        page.wait_for_selector('.er-node[data-name="reviews"]')

    def test_exported_svg_keeps_the_colors(self):
        svg = self.open(self.html).evaluate('buildSVGText()')
        self.assertIn('n-mark d-removed', svg)
        self.assertIn('er-edge d-removed', svg)

    def test_exported_svg_names_its_language(self):
        svg = self.open(self.html).evaluate("setLang('ja', false); buildSVGText()")
        self.assertIn('xml:lang="ja"', svg)

    def make(self, name, new, change, **config):
        """A diff page: config tables `new` against themselves after change(tables)."""
        cfg, snap, out = (self.dir / f'{name}{x}' for x in ('.json', '.snap.json', '.html'))
        cfg.write_text(json.dumps({'tables': new, **config}), encoding='utf-8')
        self.assertEqual(run('--config', cfg, '--no-html', '--emit-json', snap)[0], 0)
        doc = json.loads(snap.read_text(encoding='utf-8'))
        change(doc['schema']['tables'])
        snap.write_text(json.dumps(doc), encoding='utf-8')
        self.assertEqual(run('--config', cfg, '--diff', snap, '--diff-html', out)[0], 1)
        return out

    @staticmethod
    def cols(*names):
        return [{'name': n, 'type': 'integer', 'primary': n == 'id'} for n in names]

    def test_edge_shows_the_current_cardinality(self):
        def was_one_to_one(t):
            t['ships']['associations'][0]['type'] = 'has_one'
        page = self.open(self.make('card', {
            'users': {'columns': self.cols('id')},
            'ships': {'columns': self.cols('id', 'user_id'), 'associations': [
                {'type': 'belongs_to', 'name': 'user', 'target': 'users', 'foreign_key': 'user_id'}]},
        }, was_one_to_one))
        self.assertIn('m-many', page.locator('.er-edge.d-changed').inner_html())

    def tall(self):
        return self.make('tall', {'tall': {'columns': self.cols('id', *(f'c{i}' for i in range(30)))}},
                         lambda t: t['tall'].update(columns=[c for c in t['tall']['columns']
                                                             if c['name'] not in ('c12', 'c29')]))

    def test_tall_table_leads_to_its_changes(self):
        page = self.open(self.make('tall2', {'tall': {'columns': self.cols('id', *(f'c{i}' for i in range(30)))}},
                                   lambda t: t['tall']['columns'].pop()))
        self.assertEqual(page.locator('.n-diffrow').count(), 1)
        page = self.open(self.tall())
        self.assertIn('1 more changed', page.locator('.n-more').text_content())

    def test_stored_column_mode_does_not_hide_changes(self):
        page = self.open(self.tall())
        viewer_ui.click(page, '[data-cm="2"]')
        self.assertEqual(page.locator('.n-diffrow').count(), 0)
        page.reload()
        page.wait_for_selector('.n-diffrow')
        viewer_ui.click(page, '[data-cm="1"]')  # PK/FK keeps changed columns
        self.assertEqual(page.locator('.n-diffrow').count(), 2)

    def test_notes_are_read_only(self):
        page = self.open(self.make(
            'notes', {'users': {'columns': self.cols('id', 'x')}},
            lambda t: t['users']['columns'].pop(),
            notes=[{'id': 'n', 'target': {'type': 'table', 'table': 'users'}, 'text': 'hello'}]))
        page.evaluate("selectOnly('users')")
        self.assertIn('hello', page.inner_text('#table-details'))
        self.assertEqual(page.locator('[data-note-edit],[data-note-delete]').count(), 0)

    def test_scope_button_follows_what_is_shown(self):
        page = self.open(self.html)
        active = lambda: page.evaluate(
            "[...document.querySelectorAll('#diff-bar .active')].map(b=>b.dataset.ds)")
        self.assertEqual(active(), ['near'])
        page.click('#btn-none')
        self.assertEqual(active(), [])
        page.click('#btn-all')
        self.assertEqual(active(), ['all'])

    def test_selected_edge_keeps_its_color(self):
        page = self.open(self.html)
        color = """getComputedStyle(document.querySelector('.er-edge.d-added[data-source="orders"] path,'
          + '.er-edge.d-added[data-target="orders"] path')).stroke"""
        before = page.evaluate(color)
        page.evaluate("selectOnly('orders')")
        self.assertEqual(page.locator('.er-edge.d-added.hl').count(), 1)
        self.assertEqual(page.evaluate(color), before)

    def test_bars_and_legend_do_not_overlap(self):
        page = self.open(self.html)
        rects = """['focus-bar','diff-bar','legend'].map(i=>document.getElementById(i))
          .filter(e=>e.offsetHeight).map(e=>{const r=e.getBoundingClientRect();return [r.top,r.bottom]})"""
        for width, focus in ((1400, False), (820, False), (1400, True), (820, True)):
            page.set_viewport_size({'width': width, 'height': 800})
            if focus and not page.evaluate('focusedTable'):
                page.evaluate("focusTable('orders')")
            page.wait_for_timeout(100)
            r = page.evaluate(rects)
            self.assertEqual(len(r), 3 if focus else 2)
            self.assertTrue(all(a[1] <= b[0] + 1 for a, b in zip(r, r[1:])), (width, focus, r))

    def test_print_hides_the_buttons(self):
        page = self.open(self.html)
        page.emulate_media(media='print')
        self.assertFalse(page.is_visible('#diff-bar button'))
        self.assertTrue(page.is_visible('#diff-n-added'))

    def test_identical_schema_shows_everything(self):
        run('demo', '--diff', self.dir / 'same.json', '--diff-html', self.dir / 'same.html')
        page = self.open(self.dir / 'same.html')
        self.assertEqual(page.evaluate('getDisplayTables().length'), 13)
        self.assertIn('No table differences', page.inner_text('#diff-bar'))

    def test_a_normal_page_has_no_diff_bar_and_shows_lint_marks(self):
        run('demo', '--lint', '--no-open', '-o', self.dir / 'lint.html')
        page = self.open(self.dir / 'lint.html')
        self.assertFalse(page.is_visible('#diff-bar'))
        self.assertGreater(page.locator('.n-mark.lint-warning').count(), 0)
        page.evaluate("selectOnly('orders')")
        self.assertIn('fk-without-index: address_id', page.inner_text('#table-details'))
        page.click('#btn-export-toggle')
        self.assertTrue(page.is_visible('#btn-export-mmd'))


if __name__ == '__main__':
    unittest.main()
