"""D3: fingerprinted v2 localStorage drafts (Playwright, headless).

A draft is keyed by title + a fingerprint of the embedded data, is written only
by real edits, is restored with its dirty flag, and a draft from another
version of the diagram (or a legacy v1 `persisted_config`) is never applied
automatically -- a banner offers merge / save / discard / ignore instead."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(erd)

try:
    from playwright.sync_api import sync_playwright
    HAVE_PLAYWRIGHT = True
except ImportError:
    HAVE_PLAYWRIGHT = False

TITLE = 'draft_test'
REL_NOTE = {'id': 'n-rel', 'target': {'type': 'relation', 'source_table': 'posts',
                                       'target_table': 'users', 'foreign_key': 'user_id'},
            'text': 'Posts survive user anonymization.'}
TABLE_NOTE = {'id': 'n-table', 'target': {'type': 'table', 'table': 'users'},
              'title': 'User retention', 'text': 'Do not delete without archiving first.'}


def build(path, notes=(), extra_comment=''):
    tables = erd.mysql_ir(
        [('users', extra_comment), ('posts', '')],
        [('users', 'id', 'int', 'int', 'NO', 'PRI', '', '', ''),
         ('posts', 'id', 'int', 'int', 'NO', 'PRI', '', '', ''),
         ('posts', 'user_id', 'int', 'int', 'NO', 'MUL', '', '', '')],
        [('posts', 'user_id', 'users')], [])
    args = SimpleNamespace(output=str(path), models=None, excel=None, max_rows=15,
                           only=None, exclude=None, infer_fk=False)
    erd._finish(tables, args, TITLE, notes=list(notes) or None, notes_label='test')
    return path


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestDraftsV2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.a = build(d / 'a.html', notes=[REL_NOTE])
        cls.b = build(d / 'b.html', notes=[REL_NOTE, TABLE_NOTE])   # regenerated: one more note
        cls.c = build(d / 'c.html', notes=[REL_NOTE], extra_comment='other data')  # same title, other DATA
        cls.pw = sync_playwright().start()
        try:
            cls.browser = cls.pw.chromium.launch()
        except Exception as e:
            cls.pw.stop()
            raise unittest.SkipTest(f'Chromium not available: {e}')

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.ctx = self.browser.new_context()   # fresh localStorage per test
        self.page = self.ctx.new_page()

    def tearDown(self):
        self.ctx.close()

    def open(self, path, page=None):
        page = page or self.page
        page.goto(Path(path).as_uri())
        page.wait_for_function('typeof nodePos !== "undefined" && nodePos.users')
        return page

    def keys(self):
        return self.page.evaluate('Object.keys(localStorage).filter(k => k.includes("draft2") || k.includes("persisted_config"))')

    def draft_keys(self):
        return [k for k in self.keys() if 'draft2' in k]

    def banner_open(self):
        return self.page.evaluate("!document.getElementById('draft-banner-modal').classList.contains('hidden')")

    def add_global_note(self, text='my note'):
        self.page.evaluate('''(t) => { NOTES.push({id: 'mine-' + t, scope: 'global', title: 'Mine', text: t}); markConfigDirty(); }''', text)

    # (a) ------------------------------------------------------------------
    def test_python_relation_note_survives_edit_and_reload(self):
        self.open(self.a)
        self.add_global_note()
        self.open(self.a)  # reload
        self.assertEqual(self.page.evaluate('NOTES.length'), 2)
        self.page.click('.er-node[data-name="posts"]')
        self.page.wait_for_timeout(50)
        self.assertIn('Posts survive user anonymization.', self.page.inner_text('#table-details'))
        self.assertIn('my note', self.page.evaluate('NOTES.map(n => n.text)'))

    # Viewers up to 0.16 could add proposed tables and columns.
    PROPOSED = {'tables': {'t_new': {'name': 't_new', 'logical_name': 'New', 'isProposed': True, 'columns': [
                    {'name': 'id', 'type': 'bigint', 'primary': True, 'isProposed': True}]}},
                'columns': {'users': [{'name': 'nick', 'type': 'varchar(20)', 'nullable': True, 'isProposed': True}]}}

    def put_old_draft(self, base=None):
        self.page.evaluate("""([proposed, base]) => {
            const fp = base || DRAFT_FP;
            localStorage.setItem(DRAFT_PREFIX + fp, JSON.stringify({v: 2, base: fp, dirty: true,
                savedAt: '2026-01-01T00:00:00.000Z', proposed,
                notes: [...NOTES, {id: 'g', scope: 'global', text: 'kept'}, {id: 't', scope: 'table', table: 't_new', text: 'on new'}],
                groups: [{id: 'g1', title: 'G1', tables: ['users', 't_new']}, {id: 'g2', title: 'G2', tables: ['t_new']}]}));
        }""", [self.PROPOSED, base])

    def saved_draft_config(self):
        with self.page.expect_download() as dl:
            self.page.click('#btn-draft-save')
        return json.loads(Path(dl.value.path()).read_text(encoding='utf-8'))

    def assert_whole_old_draft(self, cfg):
        self.assertEqual([c['name'] for c in cfg['tables']['t_new']['columns']], ['id'])
        self.assertEqual([c['name'] for c in cfg['tables']['users']['columns']], ['id', 'nick'])
        self.assertIn('on new', [n['text'] for n in cfg['notes']])
        self.assertEqual([g['tables'] for g in cfg['groups']], [['users', 't_new'], ['t_new']])
        # and the command line accepts it for the schema it was drawn from
        path = Path(self.tmp.name) / 'saved.json'
        path.write_text(json.dumps(cfg), encoding='utf-8')
        erd.load_config(str(path))

    def test_own_old_draft_with_proposed_items_is_offered_not_shown(self):
        self.open(self.a)
        self.put_old_draft()
        self.open(self.a)
        self.assertEqual(self.page.evaluate('Object.keys(DATA.tables).sort()'), ['posts', 'users'])
        self.assertEqual(self.page.evaluate('NOTES.map(n => n.id)'), ['n-rel', 'g'])
        self.assertEqual(self.page.evaluate('GROUPS.map(g => g.tables)'), [['users']])
        self.assertNotIn('tables', json.loads(self.page.evaluate('exportConfigJSON()')))
        self.assertIn('Proposed tables and columns in the draft: 2.', self.page.inner_text('#draft-banner-msg'))
        self.assertFalse(self.page.is_visible('#btn-draft-merge'))
        self.page.click('#btn-draft-ignore')
        # a new edit must not lose the proposed part
        self.add_global_note()
        self.open(self.a)
        self.assertIn('my note', self.page.evaluate('NOTES.map(n => n.text)'))
        self.assert_whole_old_draft(self.saved_draft_config())
        self.page.click('#btn-draft-discard')
        self.assertFalse(self.banner_open())
        self.open(self.a)
        self.assertFalse(self.banner_open())
        self.assertIn('my note', self.page.evaluate('NOTES.map(n => n.text)'))

    def test_other_version_draft_with_proposed_items(self):
        self.open(self.a)
        self.put_old_draft('0123456789abcd')
        self.open(self.a)
        self.assertIn('Proposed tables and columns in the draft: 2.', self.page.inner_text('#draft-banner-msg'))
        self.assert_whole_old_draft(self.saved_draft_config())
        self.page.click('#btn-draft-merge')
        self.assertEqual(self.page.evaluate('Object.keys(DATA.tables).sort()'), ['posts', 'users'])
        self.assertEqual(self.page.evaluate('NOTES.map(n => n.id)'), ['n-rel', 'g'])
        self.open(self.a)  # nothing left to merge, but the proposed part is still there
        self.assertTrue(self.banner_open())
        self.assertFalse(self.page.is_visible('#btn-draft-merge'))

    # (b) ------------------------------------------------------------------
    def test_zero_edit_export_and_startup_write_nothing(self):
        self.open(self.a)
        self.assertEqual(self.keys(), [])
        self.page.evaluate('generateUpdatedHTMLSource()')
        self.page.evaluate("document.getElementById('btn-export-config-copy').click()")
        self.assertEqual(self.keys(), [])

    def test_regenerated_diagram_keeps_new_notes_and_shows_banner(self):
        self.open(self.a)
        self.add_global_note()
        self.open(self.b)
        self.assertEqual(sorted(self.page.evaluate('NOTES.map(n => n.id)')), ['n-rel', 'n-table'])
        self.assertTrue(self.banner_open())
        msg = self.page.inner_text('#draft-banner-msg')
        self.assertIn('older version of this diagram', msg)
        self.assertIn('2 notes', msg)  # the draft holds every note it was saved with
        self.assertFalse(self.page.evaluate('isConfigDirty'))

    def test_merge_additions_only_never_overwrites(self):
        self.open(self.a)
        self.add_global_note()
        self.open(self.b)
        self.page.click('#btn-draft-merge')
        ids = self.page.evaluate('NOTES.map(n => n.id)')
        self.assertEqual(sorted(ids), ['mine-my note', 'n-rel', 'n-table'])
        self.assertEqual(self.page.evaluate("NOTES.find(n => n.id === 'n-table').title"), 'User retention')
        self.assertTrue(self.page.evaluate('isConfigDirty'))
        self.assertFalse(self.banner_open())
        # persisted under B's own fingerprint now
        self.open(self.b)
        self.assertEqual(len(self.page.evaluate('NOTES')), 3)

    def test_escape_ignores_and_discard_deletes(self):
        self.open(self.a)
        self.add_global_note()
        old = self.draft_keys()
        self.open(self.b)
        self.assertTrue(self.banner_open())
        self.page.keyboard.press('Escape')
        self.assertFalse(self.banner_open())
        self.assertEqual(self.draft_keys(), old)            # Ignore keeps the draft
        self.open(self.b)
        self.assertTrue(self.banner_open())
        self.page.click('#btn-draft-discard')
        self.assertFalse(self.banner_open())
        self.assertEqual(self.draft_keys(), [])

    def test_save_as_config_json_downloads_the_old_draft(self):
        self.open(self.a)
        self.add_global_note()
        self.open(self.b)
        with self.page.expect_download() as dl:
            self.page.click('#btn-draft-save')
        cfg = json.loads(Path(dl.value.path()).read_text(encoding='utf-8'))
        self.assertIn('my note', [n.get('text') for n in cfg['notes']])

    # (c) ------------------------------------------------------------------
    def test_same_title_different_data_do_not_cross_inject(self):
        self.open(self.a)
        self.add_global_note()
        self.open(self.c)
        self.assertEqual(self.page.evaluate('NOTES.map(n => n.id)'), ['n-rel'])
        self.assertFalse(self.page.evaluate('isConfigDirty'))
        # and each page still restores its own
        self.open(self.a)
        self.assertIn('my note', self.page.evaluate('NOTES.map(n => n.text)'))

    # (d) ------------------------------------------------------------------
    def test_unexported_edit_reload_is_dirty_and_export_makes_it_clean(self):
        self.open(self.a)
        self.add_global_note()
        self.open(self.a)
        self.assertTrue(self.page.evaluate('isConfigDirty'))
        self.assertFalse(self.page.evaluate("document.getElementById('config-dirty-badge').classList.contains('hidden')"))
        self.assertTrue(self.page.evaluate(
            "(() => { const e = new Event('beforeunload', {cancelable: true}); window.dispatchEvent(e); return e.defaultPrevented; })()"))
        self.page.evaluate('generateUpdatedHTMLSource()')
        self.open(self.a)
        self.assertFalse(self.page.evaluate('isConfigDirty'))
        self.assertEqual(self.page.evaluate('NOTES.length'), 2)   # content still restored

    def test_legacy_v1_key_is_not_applied_nor_deleted(self):
        self.open(self.a)
        key = self.page.evaluate('LS("persisted_config")')
        v1 = json.dumps({'version': '1', 'notes': [{'id': 'old', 'target': {'type': 'global'}, 'text': 'v1 note'}], 'groups': []})
        self.page.evaluate('([k, v]) => localStorage.setItem(k, v)', [key, v1])
        self.open(self.a)
        self.assertEqual(self.page.evaluate('NOTES.map(n => n.id)'), ['n-rel'])
        self.assertEqual(self.page.evaluate('(k) => localStorage.getItem(k)', key), v1)
        self.assertTrue(self.banner_open())
        self.assertEqual(self.page.evaluate("document.getElementById('btn-draft-merge').style.display"), 'none')
        self.assertIn('older viewer', self.page.inner_text('#draft-banner-msg'))
        self.page.click('#btn-draft-ignore')
        self.assertFalse(self.banner_open())
        self.assertEqual(self.page.evaluate('(k) => localStorage.getItem(k)', key), v1)

    def test_unknown_version_is_neither_applied_nor_deleted_nor_announced(self):
        self.open(self.a)
        key = self.page.evaluate('LS("draft2:") + DRAFT_FP')
        other = self.page.evaluate('LS("draft2:") + "ffffffffffffff"')
        raw = json.dumps({'v': 99, 'base': 'x', 'notes': [{'id': 'z', 'scope': 'global', 'text': 'future'}]})
        self.page.evaluate('([k, v]) => { localStorage.setItem(k, v); }', [key, raw])
        self.page.evaluate('([k, v]) => { localStorage.setItem(k, v); }', [other, raw])
        self.open(self.a)
        self.assertEqual(self.page.evaluate('NOTES.map(n => n.id)'), ['n-rel'])
        self.assertFalse(self.page.evaluate('isConfigDirty'))
        self.assertFalse(self.banner_open())
        self.assertEqual(self.page.evaluate('(k) => localStorage.getItem(k)', key), raw)
        self.assertEqual(self.page.evaluate('(k) => localStorage.getItem(k)', other), raw)

    def test_gc_keeps_at_most_five_drafts_per_title(self):
        self.open(self.a)
        prefix = self.page.evaluate('LS("draft2:")')
        self.page.evaluate('''(p) => {
            for (let i = 0; i < 8; i++) {
                localStorage.setItem(p + 'old' + i, JSON.stringify({v: 2, base: 'old' + i, dirty: true,
                    savedAt: '2020-01-0' + (i + 1) + 'T00:00:00.000Z', notes: [], groups: []}));
            }
        }''', prefix)
        self.add_global_note()
        keys = self.draft_keys()
        self.assertEqual(len(keys), 5)
        self.assertTrue(any(k.endswith(self.page.evaluate('DRAFT_FP')) for k in keys))
        self.assertTrue(any(k.endswith('old7') for k in keys))   # newest survive
        self.assertFalse(any(k.endswith('old0') for k in keys))


if __name__ == '__main__':
    unittest.main()
