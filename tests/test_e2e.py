"""Browser-driven E2E tests for the client-side JS baked into the generated
HTML (grid layout, multi-select align/distribute, drag-to-snap, Auto-tidy).
These exercise the exact
bytes that ship — no extraction, no stubbing — by loading the real output
file in a real (headless) browser and driving it like a user would.

Requires the optional `playwright` package + a downloaded Chromium build;
skipped automatically otherwise (same soft-dependency pattern as the
openpyxl roundtrip test in test_erd.py):

    pip install playwright
    playwright install chromium
    python3 -m unittest tests.test_e2e -v

This is deliberately the thin tip of the testing pyramid/trophy: a handful
of high-value interaction tests, not exhaustive UI coverage. Parser and IR
correctness belong in test_erd.py's unit/integration layer.
"""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests import viewer_ui

ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)

try:
    from playwright.sync_api import sync_playwright
    HAVE_PLAYWRIGHT = True
except ImportError:
    HAVE_PLAYWRIGHT = False


# information_schema-shaped fixture: a hub ('users') with four spokes, so
# the overview exercises gridLayout's row-packing rather than a trivial
# single-pair layout. 'posts' carries a non-key column so header-only mode
# (colMode=2) visibly shrinks it, which the Auto-tidy test relies on.
TABLE_ROWS = [('users', ''), ('posts', ''), ('comments', ''),
              ('likes', ''), ('audit_logs', '')]
def _col(t, name, dtype='bigint', ctype='bigint', null='NO', key=''):
    return (t, name, dtype, ctype, null, key, '', '', '')
COL_ROWS = [
    _col('users', 'id', key='PRI'),
    _col('users', 'email', dtype='varchar', ctype='varchar(255)'),
    _col('posts', 'id', key='PRI'),
    _col('posts', 'user_id', key='MUL'),
    _col('posts', 'title', dtype='varchar', ctype='varchar(200)'),
    _col('comments', 'id', key='PRI'),
    _col('comments', 'user_id', key='MUL'),
    _col('likes', 'id', key='PRI'),
    _col('likes', 'user_id', key='MUL'),
    _col('audit_logs', 'id', key='PRI'),
    _col('audit_logs', 'user_id', key='MUL'),
]
FK_ROWS = [
    ('posts', 'user_id', 'users'),
    ('comments', 'user_id', 'users'),
    ('likes', 'user_id', 'users'),
    ('audit_logs', 'user_id', 'users'),
]
INDEX_ROWS = [('users', 'PRIMARY', 0, 1, 'id')]


def _build_html():
    tables = erd.mysql_ir(TABLE_ROWS, COL_ROWS, FK_ROWS, INDEX_ROWS)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture')
    return out


def _build_html_with_isolated_table():
    # same base schema as _build_html(), plus 'settings': no FK to/from
    # anything, so it lands in the isolated ("singles") bucket gridLayout
    # and the incremental-add placer both special-case
    table_rows = TABLE_ROWS + [('settings', '')]
    col_rows = COL_ROWS + [_col('settings', 'id', key='PRI'), _col('settings', 'key', dtype='varchar', ctype='varchar(100)')]
    tables = erd.mysql_ir(table_rows, col_rows, FK_ROWS, INDEX_ROWS)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture')
    return out


def _build_html_with_multiple_isolated_tables():
    # four isolated tables, so repeated single-table additions (checkbox
    # clicks or search+Enter, one at a time) can be checked for whether
    # they accumulate into one column or march further right each time
    names = ['settings_a', 'settings_b', 'settings_c', 'settings_d']
    table_rows = TABLE_ROWS + [(n, '') for n in names]
    col_rows = COL_ROWS + [_col(n, 'id', key='PRI') for n in names]
    tables = erd.mysql_ir(table_rows, col_rows, FK_ROWS, INDEX_ROWS)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture')
    return out


def _build_html_chain():
    # a plain linear chain chain_a -> chain_b -> chain_c (each belongs_to the
    # next, depth-1 hops only) — deliberately NOT the star-shaped TABLE_ROWS
    # fixture: retention/repeated-toggle tests need a shape where a depth-1
    # BFS from one end does NOT already reach the far end, so re-expanding
    # from a newly-promoted middle table is actually observable.
    table_rows = [('chain_a', ''), ('chain_b', ''), ('chain_c', '')]
    col_rows = [
        _col('chain_a', 'id', key='PRI'),
        _col('chain_b', 'id', key='PRI'),
        _col('chain_b', 'chain_a_id', key='MUL'),
        _col('chain_c', 'id', key='PRI'),
        _col('chain_c', 'chain_b_id', key='MUL'),
    ]
    fk_rows = [
        ('chain_b', 'chain_a_id', 'chain_a'),
        ('chain_c', 'chain_b_id', 'chain_b'),
    ]
    index_rows = [('chain_a', 'PRIMARY', 0, 1, 'id')]
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, index_rows)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture')
    return out


def _build_html_with_comments():
    # users: short English comment (typical case). posts: Japanese comment
    # long enough to exercise the 16-display-width-unit truncation cap
    # (8 full-width chars == 16 units). Others: no comment, unaffected.
    table_rows = [
        ('users', 'Customer accounts'),
        ('posts', '投稿記事管理テーブル（本番用）'),
        ('comments', ''), ('likes', ''), ('audit_logs', ''),
    ]
    tables = erd.mysql_ir(table_rows, COL_ROWS, FK_ROWS, INDEX_ROWS)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture')
    return out


def _build_html_with_notes():
    # notes Phase 1: exercise the real resolve_and_validate_notes ->
    # _finish(notes=...) path, not a hand-rolled DATA.notes shape — this is
    # what actually ships. 'users' carries a table note, the posts->users
    # belongs_to (FK user_id) carries a relation note, and one global note
    # with an http(s) link rounds out all three scopes.
    tables = erd.mysql_ir(TABLE_ROWS, COL_ROWS, FK_ROWS, INDEX_ROWS)
    notes_cfg = [
        {'id': 'n-table', 'target': {'type': 'table', 'table': 'users'},
         'title': 'User retention', 'text': 'Do not delete without archiving first.'},
        {'id': 'n-rel', 'target': {'type': 'relation', 'source_table': 'posts',
                                   'target_table': 'users', 'foreign_key': 'user_id'},
         'text': 'Posts survive user anonymization.'},
        {'id': 'n-global', 'target': {'type': 'global'},
         'title': 'Diagram conventions',
         'text': 'Teal badges mark manually-declared associations.',
         'links': [{'label': 'ADR-1', 'url': 'https://example.com/adr/1'}]},
    ]
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    # _finish resolves/validates the RAW config notes itself (after infer_fk,
    # before --only/--exclude) and stamps the relation `type` per the viewer
    # contract — so hand it the raw notes_cfg, exactly like the real pipeline.
    erd._finish(tables, args, 'e2e_fixture', notes=notes_cfg, notes_label='test')
    return out


def _build_html_with_xss_notes():
    # DOM-level XSS regression (Sol finding 6): notes are attacker-reachable
    # free text (anyone who can edit config, not just a trusted maintainer,
    # writes title/text/link-label). The existing regression coverage only
    # round-trips these strings through JSON; it never renders them through
    # innerHTML in a real browser, which is where the safety property
    # (esc()/escMark() on every field, never raw) actually has to hold.
    # One table note, one relation note, one global note, each carrying a
    # different mix of the payloads under review: a script-tag close+reopen,
    # an onerror-bearing tag, a quote+tag attribute escape, and a bare
    # attribute-injection attempt in a link label.
    tables = erd.mysql_ir(TABLE_ROWS, COL_ROWS, FK_ROWS, INDEX_ROWS)
    notes_cfg = [
        {'id': 'n-table-xss', 'target': {'type': 'table', 'table': 'users'},
         'title': '</script><script>window.__xss_title=1</script>',
         'text': '<img src=x onerror="window.__xss_text=1">',
         'links': [{'label': '"><b>esc</b>', 'url': 'https://example.com/safe1'},
                   {'label': '" onmouseover=alert(1) foo="', 'url': 'https://example.com/safe2'}]},
        {'id': 'n-rel-xss', 'target': {'type': 'relation', 'source_table': 'posts',
                                        'target_table': 'users', 'foreign_key': 'user_id'},
         'title': '"><b>rel-esc</b>',
         'text': '" onmouseover=alert(1)</script><script>window.__xss_rel=1</script>'},
        {'id': 'n-global-xss', 'target': {'type': 'global'},
         'title': '<b>global title</b>',
         'text': '<img src=x onerror="window.__xss_global=1">'},
    ]
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture', notes=notes_cfg, notes_label='test')
    return out


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestNotes(unittest.TestCase):
    """notes Phase 1 — right-pane table/relation notes, the global note in
    the legend, search integration, and the documented hidden-table
    interaction (Fable review point 4: a banned table's note disappears
    from the right pane, but the global note's legend entry point survives)."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_with_notes()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _ban(self, name):
        self.page.evaluate('''(name) => {
            const item = [...document.querySelectorAll('.table-item')]
                .find(el => el.querySelector('.tname')?.textContent === name);
            item.querySelector('.hide-btn').click();
        }''', name)

    def _uncheck(self, name):
        self.page.evaluate('''(name) => {
            const item = [...document.querySelectorAll('.table-item')]
                .find(el => el.querySelector('.tname')?.textContent === name);
            item.querySelector('input[type=checkbox]').click();
        }''', name)

    def test_table_note_shown_in_right_pane(self):
        self.page.click('.er-node[data-name="users"]')
        self.page.wait_for_timeout(50)
        text = self.page.inner_text('#table-details')
        self.assertIn('User retention', text)
        self.assertIn('Do not delete without archiving first.', text)

    def test_relation_note_shown_on_the_assoc_entry(self):
        self.page.click('.er-node[data-name="posts"]')
        self.page.wait_for_timeout(50)
        text = self.page.inner_text('#table-details')
        self.assertIn('Posts survive user anonymization.', text)

    def test_global_note_shown_in_legend_with_working_link(self):
        self.page.click('#legend-head')
        text = self.page.inner_text('#legend-notes')
        self.assertIn('Diagram conventions', text)
        self.assertIn('Teal badges mark manually-declared associations.', text)
        href = self.page.get_attribute('#legend-notes .note-links a', 'href')
        self.assertEqual(href, 'https://example.com/adr/1')

    def test_search_surfaces_a_note_hit_badge(self):
        self.page.fill('#search', 'archiving')
        self.page.wait_for_timeout(50)
        badge = self.page.evaluate(
            "document.querySelector('.table-item .note-hit')?.textContent")
        self.assertIsNotNone(badge)
        self.assertIn('note', badge)

    def test_global_note_search_shows_banner(self):
        self.page.fill('#search', 'Teal badges')
        self.page.wait_for_timeout(50)
        banner = self.page.evaluate(
            "document.querySelector('.note-banner')?.textContent")
        self.assertIsNotNone(banner)
        self.assertIn('global note', banner)

    def test_banned_table_note_is_unreachable_but_global_note_survives(self):
        # Ban 'users' (🚫) BEFORE it's ever selected: its node leaves the
        # diagram entirely, so there is no way to select it and no way for
        # its table note to reach the right pane — the documented behavior
        # (Fable review point 4). The global note's legend entry point is a
        # separate, always-available block and must be unaffected.
        self._ban('users')
        self.page.wait_for_timeout(50)
        self.assertIsNone(
            self.page.evaluate('document.querySelector(\'.er-node[data-name="users"]\')'),
            'a banned table should no longer be a selectable diagram node')
        self.page.click('.er-node[data-name="posts"]')
        self.page.wait_for_timeout(50)
        text = self.page.inner_text('#table-details')
        self.assertNotIn('User retention', text)  # unreachable now that users is banned
        self.assertIn('Posts survive user anonymization.', text)  # posts' own relation note is unaffected
        self.page.click('#legend-head')
        self.assertIn('Diagram conventions', self.page.inner_text('#legend-notes'))

    def test_banning_an_already_selected_tables_note_disappears_from_the_right_pane(self):
        # Sol review finding 2, the actual regression: select 'users' FIRST
        # (its note is now in the right pane), THEN ban it. selectedTables
        # isn't cleared by toggleBan() for a plain (non-focused) selection,
        # so the anchor table stays "selected" while no longer being part of
        # getDisplayTables() — showDetails() must notice that itself. The
        # pre-existing "banned before ever selected" test above can't catch
        # this: it never lets 'users' become selected in the first place.
        self.page.click('.er-node[data-name="users"]')
        self.page.wait_for_timeout(50)
        self.assertIn('User retention', self.page.inner_text('#table-details'))
        self._ban('users')
        self.page.wait_for_timeout(50)
        text = self.page.inner_text('#table-details')
        self.assertNotIn('User retention', text)
        self.assertNotIn('Do not delete without archiving first.', text)

    def test_unchecking_an_already_selected_tables_note_disappears_from_the_right_pane(self):
        # Same regression, via the lighter "exclude" path (unchecking the list
        # checkbox) instead of a full ban — the SPEC draws no distinction
        # between the two ways of leaving the display set. Sol re-review #1:
        # the checkbox `change` handler now calls showDetails() itself, so the
        # note must vanish immediately on uncheck — no unrelated redraw needed.
        self.page.click('.er-node[data-name="users"]')
        self.page.wait_for_timeout(50)
        self.assertIn('User retention', self.page.inner_text('#table-details'))
        self._uncheck('users')
        self.page.wait_for_timeout(50)
        text = self.page.inner_text('#table-details')
        self.assertNotIn('User retention', text)
        self.assertNotIn('Do not delete without archiving first.', text)

    def test_highlight_matches_a_table_note(self):
        # Sol review finding 4: wordHit() used to only look at table/column
        # names and comments, so a query that only appears in a note's text
        # produced zero hits, dimmed every node, and made Enter-to-cycle a
        # no-op. 'archiving' only appears in users' table note.
        viewer_ui.fill(self.page, '#word-search', 'archiving')
        self.page.wait_for_timeout(250)
        hit = self.page.evaluate(
            "[...document.querySelectorAll('.er-node.word-hit')].map(n=>n.dataset.name)")
        self.assertEqual(hit, ['users'])
        self.assertEqual(
            self.page.evaluate("document.getElementById('word-search-count').textContent"), '1')

    def test_highlight_matches_a_relation_note_on_its_source_table(self):
        # 'anonymization' only appears in the posts->users relation note,
        # which is attached to 'posts' (the source_table / FK-holding side).
        viewer_ui.fill(self.page, '#word-search', 'anonymization')
        self.page.wait_for_timeout(250)
        hit = self.page.evaluate(
            "[...document.querySelectorAll('.er-node.word-hit')].map(n=>n.dataset.name)")
        self.assertEqual(hit, ['posts'])

    def test_highlight_does_not_match_a_global_note(self):
        # A global note has no owning table/node, so it's correctly outside
        # Highlight's reach (which can only mark diagram nodes) — it's only
        # discoverable via the left-pane filter's banner row (see
        # test_global_note_search_shows_banner above). 'conventions' is
        # unique to the global note's title; no table/column/other-note text
        # contains it.
        viewer_ui.fill(self.page, '#word-search', 'conventions')
        self.page.wait_for_timeout(250)
        hit = self.page.evaluate(
            "[...document.querySelectorAll('.er-node.word-hit')].map(n=>n.dataset.name)")
        self.assertEqual(hit, [])
        self.assertEqual(
            self.page.evaluate("document.getElementById('word-search-count').textContent"), '0')


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestNotesXSS(unittest.TestCase):
    """Sol review finding 6: notes are rendered via innerHTML (esc()/escMark()
    on every field, same discipline as the rest of the right pane), but the
    only existing coverage was a JSON round-trip of dangerous strings — it
    never actually rendered them in a browser. These tests do: malicious
    text/title/link-label content must show up as literal, inert text and
    must never execute or produce a live element/attribute."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_with_xss_notes()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _no_stray_event_attrs(self, container_selector):
        return self.page.evaluate('''(sel) => {
            const root = document.querySelector(sel);
            if (!root) return true;
            return ![...root.querySelectorAll('*')].some(
                el => el.getAttributeNames().some(a => a.startsWith('on')));
        }''', container_selector)

    def test_table_note_xss_payloads_are_escaped_not_executed(self):
        self.page.click('.er-node[data-name="users"]')
        self.page.wait_for_timeout(50)
        # nothing executed
        self.assertIsNone(self.page.evaluate('window.__xss_title'))
        self.assertIsNone(self.page.evaluate('window.__xss_text'))
        # the tags never became live elements
        self.assertIsNone(self.page.evaluate(
            "document.querySelector('#table-details .note-list img')"))
        self.assertIsNone(self.page.evaluate(
            "document.querySelector('#table-details .note-list script')"))
        self.assertIsNone(self.page.evaluate(
            "document.querySelector('#table-details .note-list b')"))
        self.assertTrue(self._no_stray_event_attrs('#table-details .note-list'))
        # the raw payload is visible as literal text, proving it was escaped
        # rather than silently dropped
        text = self.page.inner_text('#table-details .note-list')
        self.assertIn('<script>window.__xss_title=1</script>', text)
        self.assertIn('<img src=x onerror="window.__xss_text=1">', text)
        self.assertIn('<b>esc</b>', text)  # from the first link's label

    def test_relation_note_xss_payloads_are_escaped_not_executed(self):
        self.page.click('.er-node[data-name="posts"]')
        self.page.wait_for_timeout(50)
        self.assertIsNone(self.page.evaluate('window.__xss_rel'))
        self.assertIsNone(self.page.evaluate(
            "document.querySelector('#table-details .assoc-notes b')"))
        self.assertIsNone(self.page.evaluate(
            "document.querySelector('#table-details .assoc-notes script')"))
        self.assertTrue(self._no_stray_event_attrs('#table-details .assoc-notes'))
        text = self.page.inner_text('#table-details .assoc-notes')
        self.assertIn('<b>rel-esc</b>', text)
        self.assertIn('onmouseover=alert(1)', text)
        self.assertIn('<script>window.__xss_rel=1</script>', text)

    def test_global_note_xss_payloads_are_escaped_not_executed(self):
        self.page.wait_for_timeout(50)
        self.assertIsNone(self.page.evaluate('window.__xss_global'))
        self.assertIsNone(self.page.evaluate("document.querySelector('#legend-notes img')"))
        self.assertIsNone(self.page.evaluate("document.querySelector('#legend-notes b')"))
        self.assertTrue(self._no_stray_event_attrs('#legend-notes'))
        self.page.click('#legend-head')
        text = self.page.inner_text('#legend-notes')
        self.assertIn('<b>global title</b>', text)
        self.assertIn('<img src=x onerror="window.__xss_global=1">', text)

    def test_link_label_attribute_escape_creates_no_extra_attributes(self):
        # The second table-note link's label attempts to break out of the
        # href="..." attribute (' onmouseover=alert(1) foo="'); confirm the
        # <a> itself only has the two attributes noteLinksHtml() sets
        # (href, target — plus rel), nothing injected.
        self.page.click('.er-node[data-name="users"]')
        self.page.wait_for_timeout(50)
        links = self.page.evaluate('''() => {
            return [...document.querySelectorAll('#table-details .note-links a')]
                .map(a => ({ href: a.getAttribute('href'),
                             attrs: a.getAttributeNames(),
                             text: a.textContent }));
        }''')
        self.assertEqual(len(links), 2)
        for link in links:
            self.assertEqual(set(link['attrs']), {'href', 'target', 'rel'})
        self.assertIn('"><b>esc</b>', links[0]['text'])
        self.assertIn('" onmouseover=alert(1) foo="', links[1]['text'])


def _build_html_with_groups():
    # groups Phase 1: exercise the real resolve_and_validate_groups ->
    # _finish(groups=...) path, not a hand-rolled DATA.groups shape. 'posts'
    # and 'comments' are grouped together (both are 'users' spokes, so their
    # nodes land near each other under the default layout); 'users',
    # 'likes', 'audit_logs' are left ungrouped.
    tables = erd.mysql_ir(TABLE_ROWS, COL_ROWS, FK_ROWS, INDEX_ROWS)
    groups_cfg = [
        {'id': 'content', 'title': 'Content', 'tables': ['posts', 'comments'],
         'color': '#0d9488'},
    ]
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture', groups=groups_cfg, groups_label='test')
    return out


def _build_html_with_two_groups():
    # Sol review (5th pass): resolveGroupObstacles() only excludes the group
    # it's CURRENTLY resolving obstacles for — a member of some OTHER group
    # is fair game to be pushed while clearing group A's frame, and that
    # push is computed with no awareness of group B's own frame or members.
    # Every other groups fixture in this file has exactly one group, so
    # nothing here exercises a member-of-one-group vs member-of-another-
    # group conflict. 'posts'+'likes' = group "alpha", 'comments'+
    # 'audit_logs' = group "beta"; 'users' stays ungrouped.
    tables = erd.mysql_ir(TABLE_ROWS, COL_ROWS, FK_ROWS, INDEX_ROWS)
    groups_cfg = [
        {'id': 'alpha', 'title': 'Alpha', 'tables': ['posts', 'likes'], 'color': '#0d9488'},
        {'id': 'beta', 'title': 'Beta', 'tables': ['comments', 'audit_logs'], 'color': '#7c3aed'},
    ]
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'two_groups.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture', groups=groups_cfg, groups_label='test')
    return out


def _build_html_demo_grouped():
    # L (BACKLOG): the same e-commerce schema + column comments +
    # `Catalog` group docs/gen_demo.py uses for the live demo (docs/index.html)
    # — copied here rather than imported, since gen_demo.py's top-level code
    # runs the generation as a side effect the moment it's imported. Column
    # comments matter: they widen the node boxes enough for a non-member
    # table to shallowly overlap the Catalog frame's edge, which is exactly
    # the case resolveGroupObstacles' plain "erd.py demo" (no comments, no
    # groups) fixture never exercises — see the L design spec's measurements.
    def c(t, name, dtype, ctype, null='YES', key='', default='', extra='', comment=''):
        return (t, name, dtype, ctype, null, key, default, extra, comment)

    def pk(t):
        return c(t, 'id', 'bigint', 'bigint', 'NO', 'PRI', '', 'auto_increment')

    table_rows = [
        ('users', 'Customer accounts'), ('addresses', 'Shipping / billing addresses'),
        ('products', 'Sellable products'), ('categories', 'Product category tree'),
        ('product_categories', 'Join table: products <-> categories'),
        ('orders', 'Customer orders'), ('order_items', 'Order line items'),
        ('payments', 'Payment attempts per order'), ('shipments', ''),
        ('reviews', 'Product reviews written by customers'),
        ('coupons', 'Discount coupons'), ('order_coupons', 'Join table: orders <-> coupons'),
        ('activity_logs', 'Append-only audit trail (no FK constraints on purpose)'),
    ]
    col_rows = [
        pk('users'),
        c('users', 'email', 'varchar', 'varchar(255)', 'NO', 'UNI', comment='Login e-mail, unique'),
        c('users', 'name', 'varchar', 'varchar(100)', 'NO'),
        c('users', 'status', 'tinyint', 'tinyint', 'NO', '', '1', '', '1: active, 2: suspended'),
        c('users', 'created_at', 'datetime', 'datetime', 'NO'),
        pk('addresses'),
        c('addresses', 'user_id', 'bigint', 'bigint', 'NO', 'MUL'),
        c('addresses', 'kind', 'varchar', 'varchar(20)', 'NO', '', 'shipping', '', 'shipping | billing'),
        c('addresses', 'line1', 'varchar', 'varchar(200)', 'NO'),
        c('addresses', 'city', 'varchar', 'varchar(100)', 'NO'),
        c('addresses', 'country', 'char', 'char(2)', 'NO', '', 'JP', '', 'ISO 3166-1 alpha-2'),
        pk('products'),
        c('products', 'sku', 'varchar', 'varchar(40)', 'NO', 'UNI', comment='Stock keeping unit'),
        c('products', 'title', 'varchar', 'varchar(200)', 'NO'),
        c('products', 'price_cents', 'integer', 'int', 'NO', '', '0', '', 'Price in the smallest currency unit'),
        c('products', 'stock', 'integer', 'int', 'NO', '', '0'),
        c('products', 'discontinued', 'tinyint', 'tinyint(1)', 'NO', '', '0'),
        pk('categories'),
        c('categories', 'parent_id', 'bigint', 'bigint', comment='Self-reference: parent category'),
        c('categories', 'name', 'varchar', 'varchar(100)', 'NO'),
        c('product_categories', 'product_id', 'bigint', 'bigint', 'NO', 'PRI'),
        c('product_categories', 'category_id', 'bigint', 'bigint', 'NO', 'PRI'),
        pk('orders'),
        c('orders', 'user_id', 'bigint', 'bigint', 'NO', 'MUL'),
        c('orders', 'address_id', 'bigint', 'bigint', 'NO', comment='Ship-to address'),
        c('orders', 'state', 'varchar', 'varchar(20)', 'NO', '', 'cart', '', 'cart | placed | paid | shipped'),
        c('orders', 'total_cents', 'integer', 'int', 'NO', '', '0'),
        c('orders', 'placed_at', 'datetime', 'datetime'),
        pk('order_items'),
        c('order_items', 'order_id', 'bigint', 'bigint', 'NO', 'MUL'),
        c('order_items', 'product_id', 'bigint', 'bigint', 'NO', 'MUL'),
        c('order_items', 'quantity', 'integer', 'int', 'NO', '', '1'),
        c('order_items', 'unit_price_cents', 'integer', 'int', 'NO', comment='Price snapshot at purchase time'),
        pk('payments'),
        c('payments', 'order_id', 'bigint', 'bigint', 'NO', 'MUL'),
        c('payments', 'provider', 'varchar', 'varchar(30)', 'NO', '', '', '', 'stripe | paypal | ...'),
        c('payments', 'amount_cents', 'integer', 'int', 'NO'),
        c('payments', 'captured_at', 'datetime', 'datetime'),
        pk('shipments'),
        c('shipments', 'order_id', 'bigint', 'bigint', 'NO', 'UNI', comment='One shipment per order'),
        c('shipments', 'carrier', 'varchar', 'varchar(30)', 'NO'),
        c('shipments', 'tracking_no', 'varchar', 'varchar(60)'),
        c('shipments', 'shipped_at', 'datetime', 'datetime'),
        pk('reviews'),
        c('reviews', 'product_id', 'bigint', 'bigint', 'NO', 'MUL'),
        c('reviews', 'user_id', 'bigint', 'bigint', 'NO', 'MUL'),
        c('reviews', 'rating', 'tinyint', 'tinyint', 'NO', '', '', '', '1-5 stars'),
        c('reviews', 'body', 'text', 'text'),
        pk('coupons'),
        c('coupons', 'code', 'varchar', 'varchar(30)', 'NO', 'UNI'),
        c('coupons', 'discount_cents', 'integer', 'int', 'NO'),
        c('coupons', 'expires_at', 'datetime', 'datetime'),
        c('order_coupons', 'order_id', 'bigint', 'bigint', 'NO', 'PRI'),
        c('order_coupons', 'coupon_id', 'bigint', 'bigint', 'NO', 'PRI'),
        pk('activity_logs'),
        c('activity_logs', 'user_id', 'bigint', 'bigint', comment='No FK constraint — edge is inferred from the name'),
        c('activity_logs', 'order_id', 'bigint', 'bigint'),
        c('activity_logs', 'action', 'varchar', 'varchar(50)', 'NO'),
        c('activity_logs', 'created_at', 'datetime', 'datetime', 'NO'),
    ]
    fk_rows = [
        ('addresses', 'user_id', 'users'), ('categories', 'parent_id', 'categories'),
        ('product_categories', 'product_id', 'products'), ('product_categories', 'category_id', 'categories'),
        ('orders', 'user_id', 'users'), ('orders', 'address_id', 'addresses'),
        ('order_items', 'order_id', 'orders'), ('order_items', 'product_id', 'products'),
        ('payments', 'order_id', 'orders'), ('shipments', 'order_id', 'orders'),
        ('reviews', 'product_id', 'products'), ('reviews', 'user_id', 'users'),
        ('order_coupons', 'order_id', 'orders'), ('order_coupons', 'coupon_id', 'coupons'),
    ]
    index_rows = [
        ('users', 'PRIMARY', 0, 1, 'id'), ('users', 'uk_users_email', 0, 1, 'email'),
        ('shipments', 'uk_shipments_order_id', 0, 1, 'order_id'),
        ('coupons', 'uk_coupons_code', 0, 1, 'code'),
    ]
    groups_cfg = [{'id': 'catalog', 'title': 'Catalog',
                  'tables': ['products', 'product_categories', 'categories']}]

    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, index_rows)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture', groups=groups_cfg, groups_label='test')
    return out


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestLTargetedLayout(unittest.TestCase):
    """L (BACKLOG) — the 2 acceptance cases the layout-obstacle direction
    fix (resolveGroupObstacles' down/left/right choice) targets, on the
    demo-equivalent grouped+commented fixture where the bug was actually
    observed (see _build_html_demo_grouped's docstring: the plain,
    group-less `erd.py demo` fixture never exercises this at all)."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_demo_grouped()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def test_case_b_reviews_lands_at_the_same_height_as_products(self):
        pos = self.page.evaluate("({reviews: nodePos.reviews, products: nodePos.products})")
        self.assertLess(abs(pos['reviews']['y'] - pos['products']['y']), 30,
                         'reviews should land at (near) the same y as Catalog/products, '
                         'not ejected below the group frame')

    def test_case_a_coupons_is_not_ejected_past_the_catalog_frame(self):
        pos = self.page.evaluate(
            "({coupons: nodePos.coupons, order_coupons: nodePos.order_coupons, "
            " products: nodePos.products})")
        # "near" per the L spec (§4): not pixel-perfect directly-under, but
        # within about one row of order_coupons and specifically not thrown
        # all the way down past the (tall) Catalog frame the way the old
        # down-only push used to.
        self.assertLess(pos['coupons']['y'], pos['products']['y'] + 180,
                         'coupons should stay near its natural row, not get ejected '
                         'to the bottom of the Catalog frame')

    def test_case_a_coupons_lands_close_to_order_coupons(self):
        # L follow-up (2026-07-19): the ejection-past-the-frame bug above was
        # only HALF the story — order_coupons (depth 1, orders' direct FK
        # neighbor) used to get flipped into the "up" alternating sub-row
        # (gridLayout's depth-1 wrap logic) while its only child, coupons
        # (depth 2), still flowed into the normal "down" pass, landing ~700px
        # apart with nothing forcing them together. The fix stable-partitions
        # depth-1's row so a node with depth-2+ children never lands in the
        # "up" band. Assert actual proximity, not just "not ejected downward".
        pos = self.page.evaluate(
            "({coupons: nodePos.coupons, order_coupons: nodePos.order_coupons, "
            " orders: nodePos.orders})")
        self.assertLess(abs(pos['coupons']['y'] - pos['order_coupons']['y']), 260,
                         'coupons should land within about one row of order_coupons '
                         'vertically, not on the opposite side of the orders hub')
        self.assertGreater(pos['order_coupons']['y'], pos['orders']['y'],
                            'order_coupons (a depth-1 parent) must land in the same '
                            '"below the hub" band as its child, not flipped above it')

    def test_reviews_and_coupons_do_not_overlap_the_catalog_frame(self):
        overlap = self.page.evaluate('''() => {
            const bbox = groupFrameBBox(GROUPS[0].tables, new Set(getDisplayTables()));
            const hits = t => {
                const p = nodePos[t], s = nodeSize[t];
                const x0=p.x-s.w/2, y0=p.y-s.h/2, x1=p.x+s.w/2, y1=p.y+s.h/2;
                return x0 < bbox.x1 && x1 > bbox.x0 && y0 < bbox.y1 && y1 > bbox.y0;
            };
            return {reviews: hits('reviews'), coupons: hits('coupons')};
        }''')
        self.assertFalse(overlap['reviews'], 'reviews must not overlap the Catalog frame')
        self.assertFalse(overlap['coupons'], 'coupons must not overlap the Catalog frame')


def _build_html_depth1_wrap_with_mutual_cluster():
    # L follow-up (2026-07-19): a synthetic hub with 7 depth-1 neighbors (wide
    # enough via long comments to force gridLayout's depth-1 wrap into 2
    # sub-rows) — Fable's design-review concern was that stable-partitioning
    # depth-1's row (parents-with-children first, per the fix) could split a
    # same-row "cluster" the earlier pass forms for mutually-referencing
    # siblings (parent_x <-> leaf_a both point at each other) and force a
    # long detour arc between them, or between parent_x and its own depth-2
    # child (child_of_x). Neither happens (see the test below) but this
    # fixture exists specifically so a future regression would show up as an
    # absurd edge length rather than silently reappearing.
    def c(t, name, dtype='bigint', ctype='bigint', null='YES', key='', default='', extra='', comment=''):
        return (t, name, dtype, ctype, null, key, default, extra, comment)

    table_rows = [('hub', ''), ('parent_x', ''), ('leaf_a', ''), ('leaf_b', ''),
                  ('leaf_c', ''), ('leaf_d', ''), ('leaf_e', ''), ('leaf_f', ''),
                  ('child_of_x', '')]
    wide = 'a rather long comment to widen this box quite a bit for the wrap'
    col_rows = [
        c('hub', 'id', key='PRI'),
        c('parent_x', 'id', key='PRI'),
        c('parent_x', 'hub_id', key='MUL'),
        c('parent_x', 'leaf_a_id', key='MUL', comment='mutual reference to leaf_a'),
        c('leaf_a', 'id', key='PRI'),
        c('leaf_a', 'hub_id', key='MUL'),
        c('leaf_a', 'parent_x_id', key='MUL', comment='mutual reference to parent_x'),
        c('leaf_b', 'id', key='PRI'), c('leaf_b', 'hub_id', key='MUL', comment=wide),
        c('leaf_c', 'id', key='PRI'), c('leaf_c', 'hub_id', key='MUL', comment=wide),
        c('leaf_d', 'id', key='PRI'), c('leaf_d', 'hub_id', key='MUL', comment=wide),
        c('leaf_e', 'id', key='PRI'), c('leaf_e', 'hub_id', key='MUL', comment=wide),
        c('leaf_f', 'id', key='PRI'), c('leaf_f', 'hub_id', key='MUL', comment=wide),
        c('child_of_x', 'id', key='PRI'),
        c('child_of_x', 'parent_x_id', key='MUL'),
    ]
    fk_rows = [
        ('parent_x', 'hub_id', 'hub'), ('parent_x', 'leaf_a_id', 'leaf_a'),
        ('leaf_a', 'hub_id', 'hub'), ('leaf_a', 'parent_x_id', 'parent_x'),
        ('leaf_b', 'hub_id', 'hub'), ('leaf_c', 'hub_id', 'hub'),
        ('leaf_d', 'hub_id', 'hub'), ('leaf_e', 'hub_id', 'hub'), ('leaf_f', 'hub_id', 'hub'),
        ('child_of_x', 'parent_x_id', 'parent_x'),
    ]
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [])
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture')
    return out


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestLDepth1WrapClusterInterference(unittest.TestCase):
    """L follow-up (2026-07-19) — Fable's flagged regression surface: does
    stable-partitioning depth-1's row (parents-with-children first) blow up
    the edge length for a same-row mutually-referencing pair, or for a
    parent's own depth-2 child? See _build_html_depth1_wrap_with_mutual_
    cluster's docstring for the scenario."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_depth1_wrap_with_mutual_cluster()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.hub !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _dist(self, a, b):
        return self.page.evaluate(f'''() => {{
            const a = nodePos['{a}'], b = nodePos['{b}'];
            return Math.hypot(a.x - b.x, a.y - b.y);
        }}''')

    def test_wrap_actually_happened(self):
        # test setup sanity: 7 depth-1 siblings, wide enough to force >=2
        # physical sub-rows — if this ever stops wrapping (e.g. viewport
        # math changes), the rest of this class is testing nothing
        ys = self.page.evaluate('''() => ['parent_x','leaf_a','leaf_b','leaf_c','leaf_d','leaf_e','leaf_f']
            .map(n => nodePos[n].y)''')
        self.assertGreater(len(set(ys)), 1, 'test setup: depth-1 should have split into 2+ sub-row bands')

    def test_parent_lands_in_the_same_band_as_its_child(self):
        hub_y, parent_y, child_y = self.page.evaluate(
            "[nodePos.hub.y, nodePos.parent_x.y, nodePos.child_of_x.y]")
        # both must be on the same side of the hub (both above or both below)
        self.assertEqual(parent_y > hub_y, child_y > hub_y,
                          'parent_x and its child child_of_x should be on the same '
                          'side of the hub, not split across the up/down alternation')

    def test_mutual_reference_edge_stays_reasonably_short(self):
        self.assertLess(self._dist('parent_x', 'leaf_a'), 500,
                         'parent_x<->leaf_a (mutually referencing depth-1 siblings) '
                         'should not be forced into a long detour just because the '
                         'depth-1 row got reordered by child-having-ness')

    def test_parent_child_edge_stays_short(self):
        self.assertLess(self._dist('parent_x', 'child_of_x'), 300,
                         'parent_x and its own depth-2 child should still land close '
                         'together (the whole point of the fix)')


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestGroups(unittest.TestCase):
    """groups Phase 1 — group-layer frame rendering, drag-following, the
    toolbar toggle, and export inclusion."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_with_groups()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _frame_bbox(self):
        return self.page.evaluate('''() => {
            const rect = document.querySelector('.grp-frame[data-group="content"] .grp-rect');
            if (!rect) return null;
            return {x: +rect.getAttribute('x'), y: +rect.getAttribute('y'),
                    w: +rect.getAttribute('width'), h: +rect.getAttribute('height')};
        }''')

    def test_frame_drawn_and_encloses_both_members(self):
        bbox = self._frame_bbox()
        self.assertIsNotNone(bbox, 'expected a .grp-frame rect for the "content" group')
        members = self.page.evaluate('''() => ['posts','comments'].map(n =>
            ({...nodePos[n], ...nodeSize[n]}))''')
        for m in members:
            self.assertGreaterEqual(m['x'] - m['w']/2, bbox['x'] - 0.01,
                                     'member left edge should be inside the frame')
            self.assertLessEqual(m['x'] + m['w']/2, bbox['x'] + bbox['w'] + 0.01,
                                  'member right edge should be inside the frame')
            self.assertGreaterEqual(m['y'] - m['h']/2, bbox['y'] - 0.01,
                                     'member top edge should be inside the frame')
            self.assertLessEqual(m['y'] + m['h']/2, bbox['y'] + bbox['h'] + 0.01,
                                  'member bottom edge should be inside the frame')

    def test_ungrouped_table_has_no_frame(self):
        # 'users'/'likes'/'audit_logs' aren't in any group — only one
        # .grp-frame should exist at all (the "content" group)
        count = self.page.evaluate("document.querySelectorAll('.grp-frame').length")
        self.assertEqual(count, 1)

    def test_frame_follows_a_dragged_member(self):
        before = self._frame_bbox()
        rect = self.page.evaluate('''() => {
            const r = document.querySelector('svg').getBoundingClientRect();
            return {left:r.left, top:r.top};
        }''')
        view = self.page.evaluate('({vx, vy, vs})')
        to_client = lambda wx, wy: (rect['left'] + view['vx'] + wx * view['vs'],
                                     rect['top'] + view['vy'] + wy * view['vs'])
        start = self.page.evaluate('({...nodePos.posts})')
        sx, sy = to_client(start['x'], start['y'])
        tx, ty = to_client(start['x'] + 300, start['y'] + 300)
        self.page.mouse.move(sx, sy)
        self.page.mouse.down()
        # mid-drag: the frame must already be tracking, not just on drop
        self.page.mouse.move((sx + tx) / 2, (sy + ty) / 2, steps=4)
        mid = self._frame_bbox()
        self.page.mouse.move(tx, ty, steps=4)
        self.page.mouse.up()
        after = self._frame_bbox()
        self.assertNotEqual(mid, before, 'frame should already move mid-drag, not just on drop')
        self.assertNotEqual(after, before, 'frame should track the dragged member after drop')

    def test_dragging_the_title_chip_moves_every_member_together(self):
        posts_before = self.page.evaluate('({...nodePos.posts})')
        comments_before = self.page.evaluate('({...nodePos.comments})')
        chip = self.page.evaluate('''() => {
            const r = document.querySelector('.grp-chip[data-group="content"] .grp-label-bg')
                .getBoundingClientRect();
            return {x: r.x + r.width/2, y: r.y + r.height/2};
        }''')
        self.page.mouse.move(chip['x'], chip['y'])
        self.page.mouse.down()
        self.page.mouse.move(chip['x'] + 150, chip['y'] + 150, steps=6)
        self.page.mouse.up()
        posts_after = self.page.evaluate('({...nodePos.posts})')
        comments_after = self.page.evaluate('({...nodePos.comments})')
        dxp = posts_after['x'] - posts_before['x']
        dyp = posts_after['y'] - posts_before['y']
        dxc = comments_after['x'] - comments_before['x']
        dyc = comments_after['y'] - comments_before['y']
        self.assertGreater(abs(dxp) + abs(dyp), 5, 'dragging the chip should move posts')
        self.assertAlmostEqual(dxp, dxc, delta=1,
                                msg='both members should move by the same delta')
        self.assertAlmostEqual(dyp, dyc, delta=1,
                                msg='both members should move by the same delta')

    def test_toggle_hides_and_reshows_the_frame(self):
        self.assertIsNotNone(self._frame_bbox())
        viewer_ui.click(self.page, '#btn-groups')
        self.page.wait_for_timeout(50)
        self.assertIsNone(self._frame_bbox(), 'Groups toggle off should remove the frame')
        viewer_ui.click(self.page, '#btn-groups')
        self.page.wait_for_timeout(50)
        self.assertIsNotNone(self._frame_bbox(), 'Groups toggle back on should redraw the frame')

    def test_groups_toggle_hidden_when_no_groups_configured(self):
        page = self.browser.new_page()
        page.goto(_build_html().as_uri())
        page.wait_for_function('typeof nodePos.users !== "undefined"')
        page.wait_for_timeout(50)
        visible = page.evaluate('''() => {
            const b = document.getElementById('btn-groups');
            return !!b && b.offsetParent !== null;
        }''')
        page.close()
        self.assertFalse(visible, 'Groups toggle must stay hidden for a config with no groups')

    def test_export_svg_includes_the_group_frame(self):
        svg = self.page.evaluate('''() => {
            const built = buildExportSvg();
            return new XMLSerializer().serializeToString(built.svg);
        }''')
        self.assertIn('grp-rect', svg)
        self.assertIn('data-group="content"', svg)

    def test_export_svg_omits_the_group_frame_when_toggled_off(self):
        # the EXPORT_CSS stylesheet always defines the .grp-rect/.grp-label-*
        # rules (same as every other class, whether or not it's used) — the
        # actual signal that a frame was/wasn't drawn is the group-layer's
        # own element, tagged data-group, not the CSS class name.
        viewer_ui.click(self.page, '#btn-groups')
        self.page.wait_for_timeout(50)
        svg = self.page.evaluate('''() => {
            const built = buildExportSvg();
            return new XMLSerializer().serializeToString(built.svg);
        }''')
        self.assertNotIn('data-group=', svg)

    def test_export_viewbox_contains_a_long_group_title(self):
        # Codex re-review #1: a title chip wider than its member nodes must not
        # be clipped by the export canvas. buildExportSvg's viewBox has to grow
        # to cover the actually-rendered group-layer (frame + chip), not just
        # the member-node bbox groupFrameBBox() knows about.
        res = self.page.evaluate('''() => {
            GROUPS[0].title = "This is an intentionally very long group title that extends well beyond its member tables";
            updateGroupFrames();
            const built = buildExportSvg();
            const vb = built.svg.getAttribute('viewBox').split(/\\s+/).map(Number);
            const gl = document.getElementById('group-layer');
            const b = gl.getBBox();
            return {chipRight: b.x + b.width, viewRight: vb[0] + vb[2]};
        }''')
        self.assertLessEqual(res['chipRight'], res['viewRight'] + 0.5)

    # ── V3: groups as an auto-layout obstacle ──────────────────────────────
    def test_resolve_group_obstacles_nudges_an_overlapping_non_member(self):
        # manufacture the conflict directly rather than relying on gridLayout's
        # own row-packing to happen to produce one (siblings in the same BFS
        # row never overlap by construction — see resolveGroupObstacles'
        # module comment): park 'audit_logs' (not a "content" member)
        # exactly on top of where posts/comments already sit.
        before = self.page.evaluate('''() => {
            const bbox = groupFrameBBox(GROUPS[0].tables, new Set(Object.keys(nodePos)));
            nodePos.audit_logs = {x: (bbox.x0 + bbox.x1) / 2, y: (bbox.y0 + bbox.y1) / 2};
            return bbox;
        }''')
        self.page.evaluate("resolveGroupObstacles(['audit_logs'])")
        after = self.page.evaluate('''() => {
            const s = nodeSize.audit_logs;
            const p = nodePos.audit_logs;
            return {x0: p.x - s.w/2, y0: p.y - s.h/2, x1: p.x + s.w/2, y1: p.y + s.h/2};
        }''')
        overlaps = (after['x0'] < before['x1'] and after['x1'] > before['x0']
                    and after['y0'] < before['y1'] and after['y1'] > before['y0'])
        self.assertFalse(overlaps, 'audit_logs should no longer overlap the group frame')
        self.assertGreaterEqual(after['y0'], before['y1'],
                                 'the nudged table should land below the frame, not sideways/above')

    def test_resolve_group_obstacles_pushes_sideways_for_a_shallow_edge_overlap(self):
        # L (BACKLOG): a table only shallowly overlapping the frame's LEFT
        # edge (but centered vertically, so a "down" push would travel the
        # frame's full height) should be pushed left instead — whichever
        # direction actually clears the overlap with less travel.
        setup = self.page.evaluate('''() => {
            const bbox = groupFrameBBox(GROUPS[0].tables, new Set(getDisplayTables()));
            const s = nodeSize.audit_logs;
            // vertically centered on the frame; the box's RIGHT edge pokes
            // only 5px past the frame's left edge, everything else of the
            // box sits outside it — a shallow left-edge overlap
            nodePos.audit_logs = {x: bbox.x0 + 5 - s.w/2, y: (bbox.y0 + bbox.y1) / 2};
            return bbox;
        }''')
        self.page.evaluate("resolveGroupObstacles(['audit_logs'])")
        after = self.page.evaluate("({...nodePos.audit_logs})")
        self.assertLess(after['x'], setup['x0'],
                         'a shallow left-edge overlap should push left (out the near side), '
                         'not down the full frame height')
        self.assertAlmostEqual(after['y'], (setup['y0'] + setup['y1']) / 2, delta=1,
                                msg='a sideways push should leave y essentially unchanged')

    def test_resolve_group_obstacles_ignores_a_stale_departed_members_position(self):
        # Opus review finding: nothing prunes nodePos when a table leaves
        # the display set (e.g. its checkbox gets unchecked), so a stale
        # entry can briefly outlive its table's membership in
        # getDisplayTables(). The obstacle frame must be computed from
        # getDisplayTables() (matching drawGroups exactly), never from
        # Object.keys(nodePos), or a departed member's old position would
        # inflate the frame beyond what's actually drawn on screen.
        setup = self.page.evaluate('''() => {
            const realBbox = groupFrameBBox(GROUPS[0].tables, new Set(getDisplayTables()));
            // 'comments' leaves the display set but keeps a stale, far-away
            // nodePos entry — exactly the window the fix guards against
            excludedTables.add('comments');
            nodePos.comments = {x: realBbox.x1 + 500, y: realBbox.y0};
            // place audit_logs where it would overlap the INFLATED
            // (stale-inclusive) frame but NOT the real, currently-drawn one
            nodePos.audit_logs = {x: realBbox.x1 + 500, y: realBbox.y0};
            return realBbox;
        }''')
        self.page.evaluate("resolveGroupObstacles(['audit_logs'])")
        after = self.page.evaluate("({...nodePos.audit_logs})")
        self.assertEqual(after['x'], setup['x1'] + 500,
                          'audit_logs must not be nudged — it never overlapped the real, '
                          'currently-displayed group frame, only a stale-inflated one')

    def test_resolve_group_obstacles_never_moves_a_member(self):
        # a group's own member contributes to its OWN frame's bbox, so it can
        # never be "outside" it by construction — but guard the memberSet
        # skip explicitly in case the bbox calc ever changes
        before = self.page.evaluate("({...nodePos.posts})")
        self.page.evaluate("resolveGroupObstacles(['posts'])")
        after = self.page.evaluate("({...nodePos.posts})")
        self.assertEqual(before, after, "a group's own member must never be nudged")

    def test_resolve_group_obstacles_noop_with_no_groups(self):
        page = self.browser.new_page()
        page.goto(_build_html().as_uri())  # no groups configured at all
        page.wait_for_function('typeof nodePos.users !== "undefined"')
        before = page.evaluate("({...nodePos.audit_logs})")
        page.evaluate("resolveGroupObstacles(Object.keys(nodePos))")
        after = page.evaluate("({...nodePos.audit_logs})")
        page.close()
        self.assertEqual(before, after, 'a schema with no groups must be a complete no-op')

    def test_relayout_button_invokes_group_obstacle_resolution(self):
        # confirms the real ↺ (re-layout) entry point actually calls
        # resolveGroupObstacles — not just that the function works in
        # isolation (the two tests above)
        self.page.evaluate('''() => {
            window.__origResolve = resolveGroupObstacles;
            window.__resolveCalls = 0;
            resolveGroupObstacles = function(...args) {
                window.__resolveCalls++;
                return window.__origResolve(...args);
            };
        }''')
        viewer_ui.click(self.page, '#btn-reset')
        self.page.wait_for_timeout(100)
        calls = self.page.evaluate('window.__resolveCalls')
        self.assertGreaterEqual(calls, 1,
                                 '↺ (re-layout) should call resolveGroupObstacles via gridLayout')


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestClientJS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        # renderDiagram() runs synchronously at the bottom of the inline
        # script, but fitView() is scheduled via requestAnimationFrame.
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _boxes(self):
        return self.page.evaluate('''() => {
            const out = {};
            for (const t of getDisplayTables()) {
                const p = nodePos[t], s = nodeSize[t];
                out[t] = {x0:p.x-s.w/2, y0:p.y-s.h/2, x1:p.x+s.w/2, y1:p.y+s.h/2};
            }
            return out;
        }''')

    def test_grid_layout_no_overlap(self):
        boxes = self._boxes()
        self.assertEqual(set(boxes), {'users', 'posts', 'comments', 'likes', 'audit_logs'})
        names = list(boxes)
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                a, b = boxes[names[i]], boxes[names[j]]
                separated = (a['x1'] <= b['x0'] or b['x1'] <= a['x0'] or
                             a['y1'] <= b['y0'] or b['y1'] <= a['y0'])
                self.assertTrue(separated,
                    f'{names[i]} and {names[j]} overlap: {a} vs {b}')

    def test_autotidy_off_keeps_positions_on_display_change(self):
        self.assertEqual(self.page.evaluate('autoLayout'), False,
                          'Auto-tidy should default to OFF for this assertion to be meaningful')
        before = self.page.evaluate('({...nodePos})')
        viewer_ui.click(self.page, '#colmode-group [data-cm="2"]')  # header-only: shrinks every node
        after = self.page.evaluate('({...nodePos})')
        self.assertEqual(before, after,
                          'node positions must be preserved when Auto-tidy is off')
        sizes = self.page.evaluate('({...nodeSize})')
        self.assertLess(sizes['posts']['h'], 90,
                         'header-only mode should have actually shrunk the node '
                         '(otherwise this test is not exercising the resize path)')

    def test_dark_mode_header_is_distinguishable_from_body_and_selection(self):
        # regression: dark mode had no override for .n-hdr at all, so every
        # table's header silently inherited the *light*-mode fill — which
        # happens to be identical to the dark-mode body color, making every
        # header invisible against its own body (reported as "monotonous,
        # hard to tell apart"). Also covers a fix-of-the-fix: the new dark
        # default rule's higher specificity (extra "body" type selector)
        # initially beat the pre-existing .sel/.center rule too, so a
        # selected node's header looked identical to every other one's.
        viewer_ui.click(self.page, '#btn-dark')
        self.page.wait_for_timeout(50)
        colors = self.page.evaluate('''() => {
            const hdr = document.querySelector('[data-name="posts"] .n-hdr');
            const bg  = document.querySelector('[data-name="posts"] .n-bg');
            return {header: getComputedStyle(hdr).fill, body: getComputedStyle(bg).fill};
        }''')
        self.assertNotEqual(colors['header'], colors['body'],
                            'the header must be visually distinct from the node body in dark mode')

        self.page.click('[data-name="posts"]')
        selected_fill = self.page.evaluate(
            '''getComputedStyle(document.querySelector('[data-name="posts"] .n-hdr')).fill''')
        self.assertNotEqual(selected_fill, colors['header'],
                            'a selected node must still look different from an unselected one in dark mode')

    def test_display_change_does_not_reset_viewport_when_content_still_fits(self):
        # regression: refreshView() used to unconditionally re-fit the
        # viewport on every display-set change, so checking one more table
        # in the list snapped away any pan/zoom the user had set up —
        # jarring on its own, and specifically disruptive right after a
        # deliberate zoom-in to inspect a cluster
        self.assertEqual(self.page.evaluate('autoLayout'), False)
        # the initial page load already fit-viewed once — the diagram is in
        # view at this transform, so any change from here proves a refit fired
        before = self.page.evaluate('({vx, vy, vs})')
        # uncheck then recheck 'likes' — a real display-set change that
        # goes through refreshView(), with positions untouched by autoLayout
        self.page.locator('.table-item:has(.tname:text-is("likes")) input[type=checkbox]').uncheck()
        self.page.wait_for_timeout(50)
        self.page.locator('.table-item:has(.tname:text-is("likes")) input[type=checkbox]').check()
        self.page.wait_for_timeout(50)
        after = self.page.evaluate('({vx, vy, vs})')
        self.assertEqual(before, after,
                         'the viewport must not be reset when the display change '
                         "didn't actually move the diagram out of view")

    def test_manual_zoom_survives_a_removal(self):
        # regression: isDisplayInView() checked the *whole* display set's
        # bbox against the viewport — which is false almost by definition
        # once a user has zoomed in past "everything fits" (that's what
        # zooming in means). So any refreshView() call afterward, even one
        # that places nothing new (like unchecking a table), silently
        # zoomed back out to fit-all. The check must be scoped to only
        # what's newly appearing, not the full set.
        self.page.click('#btn-zoom-in')
        self.page.click('#btn-zoom-in')
        self.page.wait_for_timeout(50)
        zoomed = self.page.evaluate('({vx, vy, vs})')
        self.assertFalse(self.page.evaluate('isDisplayInView()'),
            'test setup assumption: zooming in should leave the full set out of view')
        self.page.locator('.table-item:has(.tname:text-is("likes")) input[type=checkbox]').uncheck()
        self.page.wait_for_timeout(100)
        after = self.page.evaluate('({vx, vy, vs})')
        self.assertEqual(zoomed, after,
            'unchecking a table (nothing new appears) must not undo a manual zoom-in')

    def test_autotidy_relayout_always_refits(self):
        # Auto-tidy ON wipes and re-lays-out the *entire* display set on
        # every refreshView() — the new layout can land anywhere, so this
        # must always re-fit, unlike an incidental incremental change
        viewer_ui.click(self.page, '#btn-autolayout')
        self.page.wait_for_timeout(50)
        self.assertTrue(self.page.evaluate('autoLayout'))
        self.page.evaluate('vx=-99999; vy=-99999; vs=3; setTransform();')
        before = self.page.evaluate('({vx, vy, vs})')
        self.page.locator('.table-item:has(.tname:text-is("likes")) input[type=checkbox]').uncheck()
        self.page.wait_for_timeout(100)
        after = self.page.evaluate('({vx, vy, vs})')
        self.assertNotEqual(before, after,
            'a full Auto-tidy re-layout must always re-fit the viewport, even for a change '
            '(a removal) that would otherwise skip the fit')

    def _click_remove_button(self, name):
        box = self.page.evaluate(f'''() => {{
            const g = document.querySelector('.er-node[data-name="{name}"]');
            const btn = [...g.querySelectorAll('text')].find(t => t.textContent.startsWith('⊖'));
            if (!btn) return null;
            const r = btn.getBoundingClientRect();
            return {{x: r.x + r.width/2, y: r.y + r.height/2}};
        }}''')
        if box is None: return False
        self.page.mouse.click(box['x'], box['y'])
        self.page.wait_for_timeout(100)
        return True

    def _click_promote_button(self, name):
        box = self.page.evaluate(f'''() => {{
            const g = document.querySelector('.er-node[data-name="{name}"]');
            const btn = [...g.querySelectorAll('text')].find(t => t.textContent.startsWith('＋'));
            if (!btn) return null;
            const r = btn.getBoundingClientRect();
            return {{x: r.x + r.width/2, y: r.y + r.height/2}};
        }}''')
        if box is None: return False
        self.page.mouse.click(box['x'], box['y'])
        self.page.wait_for_timeout(100)
        return True

    def test_promote_button_on_auto_expanded_node(self):
        # exclude 'posts' but leave auto-expand on: 'users' (still a root)
        # pulls posts back in as a neighbor, so it renders dashed ('auto')
        # with no way to check its (disabled) list checkbox — the node's
        # own ＋ button is the way to promote it to an explicit root.
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.evaluate("excludedTables.add('posts'); refreshView(); renderTableList();")
        self.page.wait_for_timeout(100)
        self.assertTrue(
            self.page.evaluate('document.querySelector(\'[data-name="posts"]\').classList.contains("auto")'),
            'test setup: posts should render as auto-expanded (dashed)')
        self.assertTrue(self._click_promote_button('posts'))
        self.assertFalse(self.page.evaluate("excludedTables.has('posts')"),
                          '＋ should promote the table to an explicit root')
        self.assertFalse(
            self.page.evaluate('document.querySelector(\'[data-name="posts"]\').classList.contains("auto")'),
            'promoted table should no longer render dashed')

    def test_promote_button_not_shown_for_an_explicit_root(self):
        self.assertFalse(self._click_promote_button('users'),
                          'a table already checked as an explicit root has no ＋ button')

    def test_list_checkbox_unlocked_for_overview_auto_expanded_table(self):
        # the list checkbox is a second way to do the same promotion — see
        # renderTableList()'s isOverviewAutoShown handling
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.evaluate("excludedTables.add('posts'); refreshView(); renderTableList();")
        self.page.wait_for_timeout(100)
        cb = self.page.locator('.table-item:has-text("posts") input[type="checkbox"]').first
        self.assertTrue(cb.is_enabled(),
                         'an overview auto-expanded table\'s checkbox should be promotable, not locked')
        cb.check()
        self.page.wait_for_timeout(100)
        self.assertFalse(self.page.evaluate("excludedTables.has('posts')"),
                          'checking the box should promote the table to an explicit root')

    def test_list_checkbox_stays_locked_while_focused(self):
        # focus mode ignores checkboxes for visibility entirely, so this
        # deliberately unrelated case is left as it was before
        self.page.dblclick('.er-node[data-name="users"] .n-title')
        self.page.wait_for_timeout(100)
        self.assertTrue(self.page.evaluate('!!focusedTable'), 'test setup: should now be focused')
        cb = self.page.locator('.table-item:has-text("posts") input[type="checkbox"]').first
        self.assertFalse(cb.is_enabled(),
                          "a focus-mode 'auto-shown' table's checkbox should still be locked")

    def test_node_remove_button_excludes_the_table(self):
        # the ⊖ button on a node's header is the diagram-side equivalent of
        # unchecking the table's list checkbox — a lighter action than the
        # list's separate 🚫 ban button (excluding is easy to undo and
        # doesn't survive auto-expand pulling the table back in, unlike a
        # full ban, which was judged worse for this one-click canvas action)
        self.assertTrue(self.page.evaluate('getDisplayTables().includes("users")'))
        self.assertTrue(self._click_remove_button('users'))
        self.assertFalse(self.page.evaluate('getDisplayTables().includes("users")'),
            'clicking ⊖ should remove the table from the diagram')
        self.assertTrue(self.page.evaluate('excludedTables.has("users")'),
            '⊖ should exclude (like unchecking), not ban, the table')
        self.assertFalse(self.page.evaluate('hiddenTables.has("users")'),
            '⊖ must not use the heavier ban mechanism')
        self.assertEqual(self.page.evaluate('[...selectedTables]'), [],
            'clicking ⊖ must not also select the node underneath it')

    def test_remove_button_hidden_while_focused(self):
        # excludeTable() has no effect while focused (the focus view
        # ignores excludedTables entirely) — the button must not be shown
        # where clicking it would silently do nothing
        self.page.dblclick('.er-node[data-name="users"] .n-title')
        self.page.wait_for_timeout(100)
        self.assertTrue(self.page.evaluate('!!focusedTable'), 'test setup: should now be focused')
        self.assertFalse(self._click_remove_button('users'),
            'the ⊖ button should not be rendered while focused')

    def test_remove_button_hidden_when_autoexpand_would_restore_it(self):
        # with auto-expand on, excluding a table that's still reachable as
        # another root's neighbor doesn't actually remove it from view —
        # the button must not be offered in that case either
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.wait_for_timeout(100)
        self.assertTrue(self.page.evaluate('getDisplayTables().includes("posts")'))
        self.assertFalse(self.page.evaluate('canExclude("posts")'),
            "test setup: 'posts' should still be reachable from 'users' via auto-expand")
        self.assertFalse(self._click_remove_button('posts'),
            'the ⊖ button should not be rendered when auto-expand would just restore the table')

    def test_drag_snaps_to_neighbor_and_shows_guide(self):
        rect = self.page.evaluate('''() => {
            const r = document.querySelector('svg').getBoundingClientRect();
            return {left:r.left, top:r.top};
        }''')
        anchor = self.page.evaluate('({...nodePos.users})')
        view = self.page.evaluate('({vx, vy, vs})')
        to_client = lambda wx, wy: (
            rect['left'] + view['vx'] + wx * view['vs'],
            rect['top'] + view['vy'] + wy * view['vs'],
        )
        # drag 'posts' until its x-center lands 1 world-px off of users' x-center
        # (well inside the SNAP_PX=6-client-px threshold) so it should snap flush.
        target_world_x = anchor['x'] + 1
        target_world_y = anchor['y'] + 400  # far away vertically, away from other nodes
        start = self.page.evaluate('({...nodePos.posts})')
        sx, sy = to_client(start['x'], start['y'])
        tx, ty = to_client(target_world_x, target_world_y)

        self.page.mouse.move(sx, sy)
        self.page.mouse.down()
        self.page.mouse.move(tx, ty, steps=8)
        self.assertGreater(
            self.page.evaluate("document.querySelectorAll('#guide-layer .snap-guide').length"),
            0, 'expected a snap guide line while dragging near an aligned neighbor')
        self.page.mouse.up()

        final = self.page.evaluate('({...nodePos.posts})')
        self.assertEqual(final['x'], anchor['x'],
                          'dropped node should have snapped exactly onto the neighbor\'s x-center')
        self.assertEqual(
            self.page.evaluate("document.querySelectorAll('#guide-layer .snap-guide').length"),
            0, 'guides must clear on mouseup')

    def test_shift_click_multiselect_and_align_left(self):
        self.page.click('[data-name="posts"]')
        self.page.click('[data-name="comments"]', modifiers=['Shift'])
        self.assertEqual(sorted(self.page.evaluate('[...selectedTables]')),
                          ['comments', 'posts'])
        align_btn = self.page.locator('[data-align="left"]')
        self.assertTrue(align_btn.is_enabled(), 'align buttons should be enabled at 2+ selected')
        align_btn.click()

        boxes = self.page.evaluate('''() => {
            const box = n => ({left: nodePos[n].x - nodeSize[n].w/2});
            return {posts: box('posts'), comments: box('comments')};
        }''')
        self.assertAlmostEqual(boxes['posts']['left'], boxes['comments']['left'], places=6,
                                msg='align-left should give both nodes the same left edge')

    def test_align_right(self):
        self.page.click('[data-name="posts"]')
        self.page.click('[data-name="comments"]', modifiers=['Shift'])
        align_btn = self.page.locator('[data-align="right"]')
        self.assertTrue(align_btn.is_enabled(), 'align buttons should be enabled at 2+ selected')
        align_btn.click()

        boxes = self.page.evaluate('''() => {
            const box = n => ({right: nodePos[n].x + nodeSize[n].w/2});
            return {posts: box('posts'), comments: box('comments')};
        }''')
        self.assertAlmostEqual(boxes['posts']['right'], boxes['comments']['right'], places=6,
                                msg='align-right should give both nodes the same right edge')

    def test_align_bottom(self):
        self.page.click('[data-name="posts"]')
        self.page.click('[data-name="comments"]', modifiers=['Shift'])
        align_btn = self.page.locator('[data-align="bottom"]')
        self.assertTrue(align_btn.is_enabled(), 'align buttons should be enabled at 2+ selected')
        align_btn.click()

        boxes = self.page.evaluate('''() => {
            const box = n => ({bottom: nodePos[n].y + nodeSize[n].h/2});
            return {posts: box('posts'), comments: box('comments')};
        }''')
        self.assertAlmostEqual(boxes['posts']['bottom'], boxes['comments']['bottom'], places=6,
                                msg='align-bottom should give both nodes the same bottom edge')

    def test_shift_drag_on_empty_canvas_marquee_selects(self):
        # regression: the marquee's own mouseup is immediately followed by a
        # native `click` event, which svg's click handler used to interpret
        # as "clicked empty canvas" and wipe the selection it had just set
        rect = self.page.evaluate('''() => {
            const r = document.querySelector('svg').getBoundingClientRect();
            return {left:r.left, top:r.top};
        }''')
        view = self.page.evaluate('({vx, vy, vs})')
        to_client = lambda wx, wy: (rect['left'] + view['vx'] + wx * view['vs'],
                                     rect['top'] + view['vy'] + wy * view['vs'])
        boxes = self.page.evaluate('''() => {
            const box = n => ({...nodePos[n], ...nodeSize[n]});
            return {posts: box('posts'), comments: box('comments'), users: box('users')};
        }''')
        # a rectangle around posts+comments only (not users)
        x0 = min(boxes['posts']['x']-boxes['posts']['w']/2, boxes['comments']['x']-boxes['comments']['w']/2) - 20
        y0 = min(boxes['posts']['y']-boxes['posts']['h']/2, boxes['comments']['y']-boxes['comments']['h']/2) - 20
        x1 = max(boxes['posts']['x']+boxes['posts']['w']/2, boxes['comments']['x']+boxes['comments']['w']/2) + 20
        y1 = max(boxes['posts']['y']+boxes['posts']['h']/2, boxes['comments']['y']+boxes['comments']['h']/2) + 20
        self.assertFalse(boxes['users']['x']-boxes['users']['w']/2 >= x0 and
                         boxes['users']['x']+boxes['users']['w']/2 <= x1 and
                         boxes['users']['y']-boxes['users']['h']/2 >= y0 and
                         boxes['users']['y']+boxes['users']['h']/2 <= y1,
                         'test setup: users must NOT be inside the marquee box')
        sx, sy = to_client(x0, y0)
        tx, ty = to_client(x1, y1)
        self.page.keyboard.down('Shift')
        self.page.mouse.move(sx, sy)
        self.page.mouse.down()
        self.page.mouse.move(tx, ty, steps=8)
        self.page.mouse.up()
        self.page.keyboard.up('Shift')
        self.page.wait_for_timeout(50)
        self.assertEqual(sorted(self.page.evaluate('[...selectedTables]')), ['comments', 'posts'])
        # must survive the trailing click, not get wiped by it
        self.page.wait_for_timeout(100)
        self.assertEqual(sorted(self.page.evaluate('[...selectedTables]')), ['comments', 'posts'])

    def test_stray_shift_click_on_empty_canvas_does_not_clear_selection(self):
        # shift is "additive" everywhere else (shift-click a node adds it);
        # a shift-click on empty canvas with no real drag — under the
        # marquee's 3px threshold — must be a no-op too, not a destructive
        # clear of whatever was already selected
        rect = self.page.evaluate('''() => {
            const r = document.querySelector('svg').getBoundingClientRect();
            return {left:r.left, top:r.top, right:r.right, bottom:r.bottom};
        }''')
        # right-middle of the SVG's own visible viewport: clear of the
        # (fit-viewed, so left/center-weighted) fixture's nodes, the legend
        # overlay (top-left), and the toolbar (bottom edge) — verified by
        # the plain-click sanity check right below, not just assumed
        cx, cy = rect['right'] - 100, (rect['top'] + rect['bottom']) / 2

        # sanity check: this point must be real empty canvas — a *plain*
        # click there should clear the selection, or this test would pass
        # vacuously (asserting a no-op happened at a point that never did
        # anything to begin with)
        self.page.click('[data-name="posts"]')
        self.assertEqual(self.page.evaluate('[...selectedTables]'), ['posts'])
        self.page.mouse.click(cx, cy)
        self.assertEqual(self.page.evaluate('[...selectedTables]'), [],
                         'test setup: a plain click at this point must clear the selection')

        self.page.click('[data-name="posts"]')
        self.assertEqual(self.page.evaluate('[...selectedTables]'), ['posts'])
        self.page.keyboard.down('Shift')
        self.page.mouse.move(cx, cy)
        self.page.mouse.down()
        self.page.mouse.up()  # no movement at all -> well under the 3px threshold
        self.page.keyboard.up('Shift')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('[...selectedTables]'), ['posts'])

    def test_group_drag_moves_whole_selection_together(self):
        self.page.click('[data-name="posts"]')
        self.page.click('[data-name="comments"]', modifiers=['Shift'])
        before = self.page.evaluate('({posts:{...nodePos.posts}, comments:{...nodePos.comments}})')

        rect = self.page.evaluate('''() => {
            const r = document.querySelector('svg').getBoundingClientRect();
            return {left:r.left, top:r.top};
        }''')
        view = self.page.evaluate('({vx, vy, vs})')
        to_client = lambda wx, wy: (rect['left'] + view['vx'] + wx * view['vs'],
                                     rect['top'] + view['vy'] + wy * view['vs'])
        sx, sy = to_client(before['posts']['x'], before['posts']['y'])
        # move somewhere with no other node nearby so snapping doesn't distort the delta
        tx, ty = to_client(before['posts']['x'] + 500, before['posts']['y'] + 500)

        self.page.mouse.move(sx, sy)
        self.page.mouse.down()
        self.page.keyboard.down('Alt')  # disable snap so the delta is exact
        self.page.mouse.move(tx, ty, steps=8)
        self.page.keyboard.up('Alt')
        self.page.mouse.up()

        after = self.page.evaluate('({posts:{...nodePos.posts}, comments:{...nodePos.comments}})')
        dx_posts = after['posts']['x'] - before['posts']['x']
        dy_posts = after['posts']['y'] - before['posts']['y']
        dx_comments = after['comments']['x'] - before['comments']['x']
        dy_comments = after['comments']['y'] - before['comments']['y']
        self.assertGreater(abs(dx_posts) + abs(dy_posts), 50, 'the dragged node should have moved')
        self.assertAlmostEqual(dx_posts, dx_comments, places=3,
                                msg='the rest of the selection should move by the same delta')
        self.assertAlmostEqual(dy_posts, dy_comments, places=3)

    def test_drag_updates_only_edges_touching_the_dragged_node(self):
        # regression for a perf fix: dragging used to recompute and redraw
        # every edge on every mousemove. Now only edges touching the dragged
        # node are re-routed; the rest of the diagram's edges must be left
        # completely alone (same DOM element, same path) and no edges must
        # go missing or get duplicated.
        edge_count_before = self.page.evaluate('document.querySelectorAll(".er-edge").length')
        untouched_path_before = self.page.evaluate(
            '''document.querySelector('.er-edge[data-source="comments"][data-target="users"] path,'
            + '.er-edge[data-source="users"][data-target="comments"] path').getAttribute('d')''')
        moved_path_before = self.page.evaluate(
            '''document.querySelector('.er-edge[data-source="posts"][data-target="users"] path,'
            + '.er-edge[data-source="users"][data-target="posts"] path').getAttribute('d')''')

        before = self.page.evaluate('({...nodePos.posts})')
        rect = self.page.evaluate('''() => {
            const r = document.querySelector('svg').getBoundingClientRect();
            return {left:r.left, top:r.top};
        }''')
        view = self.page.evaluate('({vx, vy, vs})')
        to_client = lambda wx, wy: (rect['left'] + view['vx'] + wx * view['vs'],
                                     rect['top'] + view['vy'] + wy * view['vs'])
        sx, sy = to_client(before['x'], before['y'])
        tx, ty = to_client(before['x'] + 400, before['y'] + 400)
        self.page.mouse.move(sx, sy)
        self.page.mouse.down()
        self.page.keyboard.down('Alt')
        self.page.mouse.move(tx, ty, steps=8)
        self.page.keyboard.up('Alt')
        self.page.mouse.up()

        edge_count_after = self.page.evaluate('document.querySelectorAll(".er-edge").length')
        untouched_path_after = self.page.evaluate(
            '''document.querySelector('.er-edge[data-source="comments"][data-target="users"] path,'
            + '.er-edge[data-source="users"][data-target="comments"] path').getAttribute('d')''')
        moved_path_after = self.page.evaluate(
            '''document.querySelector('.er-edge[data-source="posts"][data-target="users"] path,'
            + '.er-edge[data-source="users"][data-target="posts"] path').getAttribute('d')''')

        self.assertEqual(edge_count_before, edge_count_after, 'no edge should go missing or duplicate')
        self.assertEqual(untouched_path_before, untouched_path_after,
                         "an edge not touching the dragged node shouldn't be redrawn at all")
        self.assertNotEqual(moved_path_before, moved_path_after,
                            "the dragged node's own edge must still track its new position")

    def test_distribute_horizontal_equalizes_gaps(self):
        for name in ('posts', 'comments', 'likes'):
            self.page.click(f'[data-name="{name}"]', modifiers=['Shift'])
        self.assertEqual(self.page.evaluate('selectedTables.size'), 3)
        # spread the three out first: in the default grid layout they sit
        # closer together than their combined width, which is the degenerate
        # "doesn't fit" case distribute now refuses outright (see
        # test_distribute_is_a_no_op_when_the_selection_is_too_narrow). Give
        # them a span that genuinely fits, so this exercises real gap math.
        self.page.evaluate('''() => {
            [0, 600, 1600].forEach((x,i) => { nodePos[['posts','comments','likes'][i]].x = x; });
            renderDiagram();
        }''')
        dist_btn = self.page.locator('[data-dist="h"]')
        self.assertTrue(dist_btn.is_enabled(), 'distribute should be enabled at 3+ selected')
        dist_btn.click()

        gaps = self.page.evaluate('''() => {
            const items = ['posts','comments','likes'].map(t => {
                const p = nodePos[t], s = nodeSize[t];
                return {x0: p.x - s.w/2, x1: p.x + s.w/2};
            }).sort((a,b) => a.x0 - b.x0);
            return [items[1].x0 - items[0].x1, items[2].x0 - items[1].x1];
        }''')
        self.assertAlmostEqual(gaps[0], gaps[1], places=3,
                                msg='distribute should equalize the edge-to-edge gaps')
        self.assertGreater(gaps[0], 0,
                           'the gaps must be real spacing, not the packed-flush 0/0 that the '
                           'old clamping behavior produced')

    def _toast_text(self):
        return self.page.evaluate("document.getElementById('toast').textContent")

    def test_align_that_creates_an_overlap_still_aligns_but_says_so(self):
        # policy (backlog A2): align/distribute are never refused for
        # overlapping — stacking a row by its left edges is what every design
        # tool does — but a *newly* created overlap is named and flashed
        # rather than left silent, since a covered ER node hides real content
        for name in ('posts', 'comments'):
            self.page.click(f'[data-name="{name}"]', modifiers=['Shift'])
        # same y, different x, parked well clear of the other fixture nodes so
        # the only new overlap is the one the align itself creates
        self.page.evaluate('''() => {
            nodePos.posts.x = 0; nodePos.posts.y = -3000;
            nodePos.comments.x = 400; nodePos.comments.y = -3000;
            renderDiagram();
        }''')
        self.page.locator('[data-align="left"]').click()

        boxes = self.page.evaluate('''() => ['posts','comments'].map(t => {
            const p = nodePos[t], s = nodeSize[t];
            return {x0: p.x - s.w/2, y: p.y};
        })''')
        self.assertAlmostEqual(boxes[0]['x0'], boxes[1]['x0'], places=3,
                                msg='the align itself must still happen')
        self.assertEqual(self._toast_text(), 'Aligned 2 tables — 2 now overlap (Undo to revert)')
        self.assertEqual(
            self.page.evaluate(
                "[...document.querySelectorAll('.er-node.flash')].map(n => n.dataset.name).sort()"),
            ['comments', 'posts'], 'both overlapping nodes should flash')

    def test_align_without_overlap_reports_nothing_extra(self):
        for name in ('posts', 'comments'):
            self.page.click(f'[data-name="{name}"]', modifiers=['Shift'])
        # far apart vertically: left-aligning them cannot overlap anything
        self.page.evaluate('''() => {
            nodePos.posts.x = 0; nodePos.posts.y = 0;
            nodePos.comments.x = 400; nodePos.comments.y = 2000;
            renderDiagram();
        }''')
        self.page.locator('[data-align="left"]').click()
        self.assertEqual(self._toast_text(), 'Aligned 2 tables')
        self.assertEqual(
            self.page.evaluate("document.querySelectorAll('.er-node.flash').length"), 0)

    def test_a_pre_existing_overlap_is_not_reported_as_new(self):
        # users/likes are parked on top of each other before the align, and
        # the align doesn't touch them — re-reporting that would train the
        # user to ignore the message
        for name in ('posts', 'comments'):
            self.page.click(f'[data-name="{name}"]', modifiers=['Shift'])
        self.page.evaluate('''() => {
            nodePos.users.x = 3000; nodePos.users.y = 3000;
            nodePos.likes.x = 3000; nodePos.likes.y = 3000;
            nodePos.posts.x = 0; nodePos.posts.y = 0;
            nodePos.comments.x = 400; nodePos.comments.y = 2000;
            renderDiagram();
        }''')
        self.page.locator('[data-align="left"]').click()
        self.assertEqual(self._toast_text(), 'Aligned 2 tables')

    def test_align_onto_an_unselected_table_is_reported(self):
        # the overlap doesn't have to be between two selected tables: an
        # aligned table landing on an unrelated one counts too
        for name in ('posts', 'comments'):
            self.page.click(f'[data-name="{name}"]', modifiers=['Shift'])
        self.page.evaluate('''() => {
            nodePos.posts.x = 0; nodePos.posts.y = 0;
            nodePos.comments.x = 400; nodePos.comments.y = 1000;
            // parked exactly where comments will land once left-aligned
            nodePos.users.x = 0 - (nodeSize.posts.w - nodeSize.comments.w)/2;
            nodePos.users.y = 1000;
            renderDiagram();
        }''')
        self.page.locator('[data-align="left"]').click()
        self.assertIn('now overlap', self._toast_text())

    def test_distribute_leaves_both_outermost_tables_where_they_were(self):
        # the UI tooltip and the manual both promise the two extreme tables
        # stay fixed and only the gaps between them change — assert *both*
        # ends, since a packing loop anchored to one end trivially keeps that
        # one in place while moving the other
        for name in ('posts', 'comments', 'likes'):
            self.page.click(f'[data-name="{name}"]', modifiers=['Shift'])
        # a span they actually fit in, so this checks the promise on the
        # success path rather than trivially holding because nothing moved
        self.page.evaluate('''() => {
            [0, 600, 1600].forEach((x,i) => { nodePos[['posts','comments','likes'][i]].x = x; });
            renderDiagram();
        }''')
        before = self.page.evaluate(
            "Object.fromEntries(['posts','comments','likes'].map(t => [t, {...nodePos[t]}]))")
        ends = sorted(before, key=lambda t: before[t]['x'])
        middle = ends[1]
        self.page.locator('[data-dist="h"]').click()
        after = self.page.evaluate(
            "Object.fromEntries(['posts','comments','likes'].map(t => [t, {...nodePos[t]}]))")
        for t in (ends[0], ends[-1]):
            self.assertAlmostEqual(after[t]['x'], before[t]['x'], places=3,
                                    msg=f'{t} is an outermost table and must not move')
        self.assertNotAlmostEqual(after[middle]['x'], before[middle]['x'], places=3,
                                   msg='the middle table should have been repositioned — '
                                       'otherwise this test passes on a no-op')

    def test_distribute_is_a_no_op_when_the_selection_is_too_narrow(self):
        # regression: gap used to be clamped at 0 when the nodes are together
        # wider than the span they're in, which packed them from the leading
        # edge and pushed the *trailing* outermost node outward — breaking the
        # "both ends stay fixed" promise. Now it must refuse and change nothing.
        for name in ('posts', 'comments', 'likes'):
            self.page.click(f'[data-name="{name}"]', modifiers=['Shift'])
        # cram all three centers into a span far narrower than their combined
        # width, so no arrangement without overlap exists
        self.page.evaluate('''() => {
            ['posts','comments','likes'].forEach((t,i) => { nodePos[t].x = i * 20; });
            renderDiagram();
        }''')
        before = self.page.evaluate(
            "Object.fromEntries(['posts','comments','likes'].map(t => [t, {...nodePos[t]}]))")
        widths = self.page.evaluate(
            "['posts','comments','likes'].reduce((s,t) => s + (nodeSize[t]||calcSize(t)).w, 0)")
        self.assertGreater(widths, 40 + 200, 'fixture nodes must actually overflow the 40px span')
        self.assertTrue(self.page.evaluate("document.getElementById('btn-undo').disabled"),
                         'nothing undoable should have happened yet')

        self.page.locator('[data-dist="h"]').click()

        self.assertEqual(
            self.page.evaluate(
                "Object.fromEntries(['posts','comments','likes'].map(t => [t, {...nodePos[t]}]))"),
            before, 'a distribute that cannot succeed must leave every position untouched')
        self.assertTrue(self.page.evaluate("document.getElementById('btn-undo').disabled"),
                         'a refused distribute must not push an undo snapshot either')
        self.assertIn('Not enough space',
                      self.page.evaluate("document.getElementById('toast').textContent"),
                      'the user must be told why nothing moved')
        self.assertTrue(
            self.page.evaluate("document.getElementById('toast').classList.contains('show')"),
            'the explanatory toast must actually be visible')

    def test_undo_redo_drag(self):
        self.assertTrue(self.page.evaluate("document.getElementById('btn-undo').disabled"),
                         'undo should start disabled — nothing to undo yet')
        before = self.page.evaluate('({...nodePos.users})')

        rect = self.page.evaluate('''() => {
            const r = document.querySelector('svg').getBoundingClientRect();
            return {left:r.left, top:r.top};
        }''')
        view = self.page.evaluate('({vx, vy, vs})')
        to_client = lambda wx, wy: (rect['left'] + view['vx'] + wx * view['vs'],
                                     rect['top'] + view['vy'] + wy * view['vs'])
        sx, sy = to_client(before['x'], before['y'])
        tx, ty = to_client(before['x'] + 300, before['y'] + 300)
        self.page.keyboard.down('Alt')  # disable snap so the delta is exact
        self.page.mouse.move(sx, sy)
        self.page.mouse.down()
        self.page.mouse.move(tx, ty, steps=8)
        self.page.mouse.up()
        self.page.keyboard.up('Alt')

        after_drag = self.page.evaluate('({...nodePos.users})')
        self.assertNotEqual(before, after_drag, 'the drag should have moved the node')
        self.assertFalse(self.page.evaluate("document.getElementById('btn-undo').disabled"),
                          'undo should be enabled after a real drag')

        self.page.click('#btn-undo')
        self.assertEqual(self.page.evaluate('({...nodePos.users})'), before,
                          'undo should restore the pre-drag position exactly')

        self.page.keyboard.press('Control+Shift+Z')
        self.assertEqual(self.page.evaluate('({...nodePos.users})'), after_drag,
                          'Ctrl+Shift+Z should redo back to the post-drag position')

    def test_undo_does_not_fire_on_a_plain_click(self):
        # a click with no movement must not push a spurious undo entry
        self.page.click('[data-name="users"]')
        self.assertTrue(self.page.evaluate("document.getElementById('btn-undo').disabled"),
                         'a plain click (no drag) should not create an undo entry')

    def test_undo_history_is_cleared_when_entering_focus_mode(self):
        # regression: a drag's undo snapshot is a full overview nodePos.
        # Entering focus mode wholesale-replaces nodePos with just the
        # focus ring's positions — undoing there used to restore the stale
        # overview snapshot into the wrong coordinate space/table set,
        # scrambling the layout. The stack must be cleared on the
        # transition instead, disabling undo.
        box = self.page.locator('[data-name="posts"]').bounding_box()
        self.page.mouse.move(box['x']+box['width']/2, box['y']+15)
        self.page.mouse.down()
        self.page.mouse.move(box['x']+box['width']/2+80, box['y']+15+80, steps=5)
        self.page.mouse.up()
        self.assertFalse(self.page.evaluate("document.getElementById('btn-undo').disabled"),
                         'a real drag should have created an undo entry')

        self.page.dblclick('[data-name="users"]')  # double-click = enter focus mode
        self.page.wait_for_timeout(50)
        self.assertTrue(self.page.evaluate('!!focusedTable'), 'should now be in focus mode')
        self.assertTrue(self.page.evaluate("document.getElementById('btn-undo').disabled"),
                         'the pre-focus undo history must not carry into focus mode')

        self.page.dblclick('[data-name="users"]')  # exit focus mode
        self.page.wait_for_timeout(50)
        self.assertFalse(self.page.evaluate('!!focusedTable'))
        self.assertTrue(self.page.evaluate("document.getElementById('btn-undo').disabled"),
                         'exiting focus mode must not resurrect the pre-focus undo history either')

    def test_entering_focus_always_fits_the_viewport(self):
        # regression: refreshView()'s "skip fitView if the content is
        # already in view" optimization (added for a different fix) could
        # accidentally also apply when entering/switching focus — if the
        # old (overview) viewport happened to already contain the new,
        # smaller focused layout's bounding box, the zoom never actually
        # moved in, defeating the entire point of "focusing"
        self.page.evaluate('vx=-99999; vy=-99999; vs=3; setTransform();')
        before = self.page.evaluate('({vx, vy, vs})')
        # focusTable() directly — the node itself is off-screen at this
        # transform (that's the point), so a real double-click can't hit it
        self.page.evaluate("focusTable('posts')")
        self.page.wait_for_timeout(100)
        after = self.page.evaluate('({vx, vy, vs})')
        self.assertNotEqual(before, after,
                            'entering focus must always re-fit the viewport, not leave a '
                            'clearly-unrelated prior transform in place')
        # and the focused table must actually be on screen afterward
        pos = self.page.evaluate('({...nodePos.posts})')
        view = self.page.evaluate('({vx, vy, vs})')
        rect = self.page.evaluate('''() => {
            const r = document.querySelector('svg').getBoundingClientRect();
            return {width:r.width, height:r.height};
        }''')
        sx = view['vx'] + pos['x'] * view['vs']
        sy = view['vy'] + pos['y'] * view['vs']
        self.assertTrue(0 <= sx <= rect['width'] and 0 <= sy <= rect['height'],
                        f'focused table should be visible on screen, got screen pos ({sx},{sy}) '
                        f'in a {rect["width"]}x{rect["height"]} viewport')


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestAutoExpandRetention(unittest.TestCase):
    # Auto-expand OFF used to make dashed auto-expanded tables vanish
    # immediately (getDisplayTables() dropped anything still unchecked the
    # instant autoExpand flipped false) — reported as "turning auto-expand
    # off throws away what it had already shown, instead of just stopping
    # further expansion". retainedExpandedTables (viewer.html) freezes
    # whatever was auto-shown at the moment of the ON->OFF flip so it stays
    # on screen; these tests exercise that plus the checkbox-promotion path
    # for a retained (not just a live 'auto') table, reload persistence, and
    # its interaction with All/None/Ban/saved views.
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)
        self.page.click('#btn-none')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _check(self, name):
        self.page.evaluate('''(name) => {
            const item = [...document.querySelectorAll('.table-item')]
                .find(el => el.querySelector('.tname')?.textContent === name);
            item.querySelector('input[type=checkbox]').click();
        }''', name)

    def _make_posts_retained(self):
        # users checked + auto-expand ON pulls in posts (and the other three
        # spokes) live; turning auto-expand back OFF should freeze 'posts'
        # into retainedExpandedTables rather than dropping it
        self._check('users')
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.wait_for_timeout(50)
        self.assertIn('posts', self.page.evaluate('getDisplayTables()'),
                       'test setup: posts should be auto-expanded live')
        viewer_ui.set_checked(self.page, '#auto-expand', False)
        self.page.wait_for_timeout(50)

    def test_retained_after_autoexpand_off(self):
        self._make_posts_retained()
        self.assertIn('posts', self.page.evaluate('getDisplayTables()'),
                       'posts must stay visible after auto-expand is turned off')
        self.assertFalse(self.page.evaluate('autoExpand'))
        self.assertTrue(self.page.evaluate("excludedTables.has('posts')"),
                         'posts is retained, not promoted — its checkbox stays unchecked')
        self.assertTrue(self.page.evaluate("retainedExpandedTables.has('posts')"))
        self.assertFalse(self.page.evaluate("noAutoExpandRoot.has('posts')"))
        cls = self.page.evaluate(
            'document.querySelector(\'[data-name="posts"]\').className.baseVal')
        self.assertIn('kept', cls)
        self.assertNotIn(' auto', ' ' + cls)

    def test_viewport_unchanged_when_toggling_off_with_everything_already_visible(self):
        self._check('users')
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.wait_for_timeout(100)  # let the ON-triggered fit settle
        self.assertTrue(self.page.evaluate('isDisplayInView()'),
                         'test setup: everything should already be on screen before toggling off')
        before = self.page.evaluate('({vx, vy, vs})')
        viewer_ui.set_checked(self.page, '#auto-expand', False)
        self.page.wait_for_timeout(100)
        after = self.page.evaluate('({vx, vy, vs})')
        self.assertEqual(before, after,
                          'freezing the auto-expanded set into retained must not itself '
                          'move the viewport when nothing new needs to come into view')

    def test_toggling_off_while_focused_does_not_materialize_overview_state(self):
        self._make_posts_retained()
        # promote it back to plain-checked so we start this part from a
        # clean, unambiguous baseline: nothing retained, nothing auto
        self.page.evaluate("promoteAuto('posts')")
        self.page.wait_for_timeout(50)
        self.page.evaluate("excludedTables.add('posts'); noAutoExpandRoot.delete('posts'); "
                            "refreshView(); renderTableList();")
        before_excl = self.page.evaluate('[...excludedTables].sort()')
        before_ret = self.page.evaluate('[...retainedExpandedTables].sort()')
        self.page.evaluate("focusTable('comments')")
        self.page.wait_for_timeout(50)
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.wait_for_timeout(50)
        viewer_ui.set_checked(self.page, '#auto-expand', False)
        self.page.wait_for_timeout(50)
        self.page.evaluate('clearFocus()')
        self.page.wait_for_timeout(50)
        after_excl = self.page.evaluate('[...excludedTables].sort()')
        after_ret = self.page.evaluate('[...retainedExpandedTables].sort()')
        self.assertEqual(before_excl, after_excl,
                          'toggling auto-expand while focused must not change the overview checks')
        self.assertEqual(before_ret, after_ret,
                          'toggling auto-expand while focused must not materialize retained state')

    def test_reload_preserves_retained_state(self):
        self._make_posts_retained()
        self.page.reload()
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)
        self.assertFalse(self.page.evaluate('autoExpand'))
        self.assertIn('posts', self.page.evaluate('getDisplayTables()'),
                       'a retained table must still be shown after a reload')
        self.assertTrue(self.page.evaluate("retainedExpandedTables.has('posts')"))
        self.assertTrue(self.page.evaluate("excludedTables.has('posts')"))

    def test_checkbox_promotes_a_retained_table(self):
        self._make_posts_retained()
        row = '.table-item:has(.tname:text-is("posts"))'
        self.assertEqual(self.page.inner_text(f'{row} .kind-tag'), 'KEPT',
                          'test setup: the list should tag posts as KEPT before promotion')
        cb = self.page.locator(f'{row} input[type=checkbox]')
        self.assertTrue(cb.is_enabled(),
                         "a retained table's checkbox must be checkable, not locked")
        self.assertIn('Kept', cb.get_attribute('title') or '')
        cb.check()
        self.page.wait_for_timeout(100)
        self.assertFalse(self.page.evaluate("excludedTables.has('posts')"))
        self.assertFalse(self.page.evaluate("retainedExpandedTables.has('posts')"))
        cls = self.page.evaluate(
            'document.querySelector(\'[data-name="posts"]\').className.baseVal')
        self.assertNotIn('kept', cls)
        # A plain checked row deliberately has no kind-tag at all (a ticked
        # checkbox is already unambiguous) — tagging every ordinary row was
        # tried per an earlier review pass and reverted, since it squeezed
        # real schemas' name/logical-name columns enough to wrap table
        # names onto a second line. The toast + node flash already fired
        # above are the "something changed" confirmation instead.
        self.assertEqual(self.page.locator(f'{row} .kind-tag').count(), 0,
            'a plain checked row should have no kind-tag')

    def test_root_icon_shown_only_for_a_live_bfs_root(self):
        # ROOT used to render as a '.kind-tag' text pill ('ROOT'); it's now a
        # compact '◎' symbol in its own '.root-icon' class so AUTO/KEPT's
        # kind-tag styling is untouched (Sol-driven UI request).
        row = '.table-item:has(.tname:text-is("users"))'
        self._check('users')
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.wait_for_timeout(50)
        icon = self.page.locator(f'{row} .root-icon')
        self.assertEqual(icon.count(), 1,
            'a checked table that is actually a live BFS root should show the ◎ icon')
        self.assertEqual(icon.inner_text(), '◎')
        self.assertEqual(self.page.locator(f'{row} .kind-tag').count(), 0,
            'ROOT must no longer render as a "ROOT" text tag')
        self.assertEqual(icon.get_attribute('title'), 'ROOT — checked expansion root')
        self.assertEqual(icon.get_attribute('aria-label'), 'ROOT — checked expansion root')
        self.assertEqual(icon.get_attribute('role'), 'img')
        viewer_ui.set_checked(self.page, '#auto-expand', False)
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.locator(f'{row} .root-icon').count(), 0,
            'once Auto-expand is off, a checked table is no longer a BFS root, so the '
            '◎ icon should disappear (not a stale ROOT indicator)')

    def test_root_icon_not_shown_for_auto_or_retained(self):
        # AUTO and KEPT keep their existing text kind-tag and must never
        # also show the ROOT ◎ icon — 'root' and 'auto'/'retained' are
        # mutually exclusive per overviewDisplayKind(), but assert it
        # explicitly since these are the two states most easily confused
        # with ROOT (all three are "not a plain unadorned checked row").
        self._check('users')
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.wait_for_timeout(50)
        posts_row = '.table-item:has(.tname:text-is("posts"))'
        self.assertEqual(self.page.inner_text(f'{posts_row} .kind-tag'), 'AUTO',
            'test setup: posts should be live-auto-expanded via users')
        self.assertEqual(self.page.locator(f'{posts_row} .root-icon').count(), 0,
            'an AUTO table must not show the ROOT ◎ icon')
        viewer_ui.set_checked(self.page, '#auto-expand', False)
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.inner_text(f'{posts_row} .kind-tag'), 'KEPT',
            'test setup: posts should now be retained (KEPT)')
        self.assertEqual(self.page.locator(f'{posts_row} .root-icon').count(), 0,
            'a KEPT table must not show the ROOT ◎ icon')

    def test_root_icon_visible_in_dark_mode(self):
        self._check('users')
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.wait_for_timeout(50)
        viewer_ui.click(self.page, '#btn-dark')
        self.page.wait_for_timeout(50)
        icon = self.page.locator('.table-item:has(.tname:text-is("users")) .root-icon')
        self.assertEqual(icon.count(), 1, 'the ROOT icon must still render in dark mode')
        color = self.page.evaluate(
            "getComputedStyle(document.querySelector('.root-icon')).color")
        # dark-mode override (#4ade80) must actually be applied, not just
        # inherit the light-mode green (#15803d) — a real contrast check
        self.assertNotEqual(color, 'rgb(21, 128, 61)',
            'dark mode should use the lighter dark-mode green, not the light-mode color')

    def test_promote_toast_and_flash_only_fire_for_auto_or_retained(self):
        # regression (Sol review): promoteAuto()'s old wasImplicit check was
        # `excludedTables.has(name)`, true for ANY unchecked table — not
        # just ones actually being shown live via auto-expand or kept. So
        # simply checking a plain, previously-excluded table (e.g. right
        # after "None") wrongly fired the "promoted!" toast and node flash.
        toast_shown = lambda: self.page.evaluate("document.getElementById('toast').classList.contains('show')")
        self.page.evaluate("document.getElementById('toast').classList.remove('show')")
        self._check('comments')  # plain table, never auto/retained/checked before
        self.page.wait_for_timeout(100)
        self.assertFalse(toast_shown(),
                          'checking a plain previously-excluded table must not show a "checked" toast')

        self._make_posts_retained()
        self.page.evaluate("document.getElementById('toast').classList.remove('show')")
        cb = self.page.locator('.table-item:has(.tname:text-is("posts")) input[type=checkbox]')
        cb.check()
        self.page.wait_for_timeout(100)
        self.assertTrue(toast_shown(),
                         'promoting an actually-retained table should show a confirmation toast')

    def test_node_plus_button_promotes_a_retained_table(self):
        self._make_posts_retained()
        box = self.page.evaluate('''() => {
            const g = document.querySelector('.er-node[data-name="posts"]');
            const btn = [...g.querySelectorAll('text')].find(t => t.textContent.startsWith('＋'));
            const r = btn.getBoundingClientRect();
            return {x: r.x + r.width/2, y: r.y + r.height/2};
        }''')
        self.page.mouse.click(box['x'], box['y'])
        self.page.wait_for_timeout(100)
        self.assertFalse(self.page.evaluate("retainedExpandedTables.has('posts')"))
        self.assertFalse(self.page.evaluate("excludedTables.has('posts')"))

    def test_remove_button_drops_a_retained_table_from_the_overview(self):
        # regression: excludeTable() only ever did excludedTables.add(name),
        # a no-op for a table that's already unchecked — so the ⊖ button had
        # no effect at all on a retained table before this fix
        self._make_posts_retained()
        box = self.page.evaluate('''() => {
            const g = document.querySelector('.er-node[data-name="posts"]');
            const btn = [...g.querySelectorAll('text')].find(t => t.textContent.startsWith('⊖'));
            const r = btn.getBoundingClientRect();
            return {x: r.x + r.width/2, y: r.y + r.height/2};
        }''')
        self.page.mouse.click(box['x'], box['y'])
        self.page.wait_for_timeout(100)
        self.assertNotIn('posts', self.page.evaluate('getDisplayTables()'))
        self.assertFalse(self.page.evaluate("retainedExpandedTables.has('posts')"))

    def test_zero_to_one_centers_a_stale_far_away_position(self):
        # regression: refreshView() used nodePos's own keys to guess whether
        # a table was "already on screen" — but nodePos keeps a table's last
        # coordinate even after it leaves the display set (so a manual
        # layout survives uncheck/recheck with Auto-tidy off). Re-checking a
        # table that happened to have a stale entry from before was
        # therefore never treated as "newly visible", so fitView() never
        # ran, silently leaving it wherever that stale position was.
        self.assertEqual(self.page.evaluate('autoLayout'), False)
        self.assertIsNotNone(self.page.evaluate('nodePos.users'),
                              'test precondition: users should have a leftover position from the initial layout')
        self.page.evaluate('nodePos.users = {x: 100000, y: 100000};')
        self._check('users')
        self.page.wait_for_timeout(100)
        box = self.page.evaluate('''() => {
            const el = document.querySelector('.er-node[data-name="users"]');
            const r = el.getBoundingClientRect();
            const s = document.querySelector('svg').getBoundingClientRect();
            return {x0: r.x - s.x, y0: r.y - s.y, x1: r.x + r.width - s.x, y1: r.y + r.height - s.y,
                    w: s.width, h: s.height};
        }''')
        self.assertTrue(box['x1'] > 0 and box['x0'] < box['w'] and box['y1'] > 0 and box['y0'] < box['h'],
                         f'users should be visible on screen after being the only checked table, got {box}')
        self.assertEqual(self.page.evaluate('({...nodePos.users})'), {'x': 100000, 'y': 100000},
                          'the world-coordinate position must be left alone — only the viewport should move')

    def test_all_clears_retained(self):
        self._make_posts_retained()
        self.page.click('#btn-all')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('retainedExpandedTables.size'), 0)
        self.assertEqual(self.page.evaluate('excludedTables.size'), 0)

    def test_none_clears_retained_and_shows_nothing(self):
        self._make_posts_retained()
        self.page.click('#btn-none')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('retainedExpandedTables.size'), 0)
        self.assertEqual(self.page.evaluate('getDisplayTables().length'), 0)

    def test_banning_a_retained_table_hides_it_without_dropping_retained_state(self):
        self._make_posts_retained()
        self._ban_via_hide_btn('posts')
        self.page.wait_for_timeout(50)
        self.assertNotIn('posts', self.page.evaluate('getDisplayTables()'))
        self.assertTrue(self.page.evaluate("retainedExpandedTables.has('posts')"),
                         'a ban must not itself clear the retained record')
        self._ban_via_hide_btn('posts')  # unban
        self.page.wait_for_timeout(50)
        self.assertIn('posts', self.page.evaluate('getDisplayTables()'),
                       'unbanning should restore the same retained-kept display, since auto-expand is still off')

    def _ban_via_hide_btn(self, name):
        self.page.evaluate('''(name) => {
            const item = [...document.querySelectorAll('.table-item')]
                .find(el => el.querySelector('.tname')?.textContent === name);
            item.querySelector('.hide-btn').click();
        }''', name)

    def test_saved_view_round_trips_retained_state(self):
        self._make_posts_retained()
        snap = self.page.evaluate('snapshotView()')
        self.assertIn('posts', snap['ret'])
        # clear everything, then re-apply the snapshot
        self.page.click('#btn-all')
        self.page.wait_for_timeout(50)
        self.page.evaluate('(v) => applyView(v)', snap)
        self.page.wait_for_timeout(100)
        self.assertIn('posts', self.page.evaluate('getDisplayTables()'))
        self.assertTrue(self.page.evaluate("retainedExpandedTables.has('posts')"))
        self.assertFalse(self.page.evaluate('autoExpand'))

    def test_apply_view_replaces_rather_than_merges_retained_state(self):
        self._make_posts_retained()
        # a view saved with nothing retained must CLEAR the currently-active
        # retained set, not merge with it (applyView is a full replacement)
        self.page.evaluate("applyView({excl:[], hid:[], ae:false, dep:1, dir:'both', cm:0, pos:{}})")
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.evaluate('retainedExpandedTables.size'), 0)

    def test_apply_view_tolerates_missing_null_and_stale_ret(self):
        cases = [
            {},  # pre-'ret'-field legacy payload
            {'ret': None},
            {'ret': {}},
            {'ret': ['no_such_table', 'posts']},
        ]
        for v in cases:
            payload = {'excl': [], 'hid': [], 'ae': False, 'dep': 1, 'dir': 'both', 'cm': 0, 'pos': {}, **v}
            self.page.evaluate('(v) => applyView(v)', payload)
            self.page.wait_for_timeout(50)
            size = self.page.evaluate('retainedExpandedTables.size')
            has_bogus = self.page.evaluate("retainedExpandedTables.has('no_such_table')")
            self.assertFalse(has_bogus, f'a nonexistent table name in ret must be dropped: {v}')
            self.assertIsInstance(size, int, f'applyView must not throw for {v}')

    def test_apply_view_with_autoexpand_on_ignores_any_ret(self):
        self.page.evaluate(
            "applyView({excl:[], hid:[], ret:['posts'], ae:true, dep:1, dir:'both', cm:0, pos:{}})")
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('retainedExpandedTables.size'), 0,
                          'ret is meaningless while auto-expand is on and must not be resurrected')

    def test_focus_display_ignores_retained_tables(self):
        # 'audit_logs' is a spoke of 'users', unrelated to whatever is
        # retained — focusing it must depend only on focusedTable/
        # manualExpanded, never on retainedExpandedTables
        self._make_posts_retained()
        self.page.evaluate("focusTable('audit_logs')")
        self.page.wait_for_timeout(50)
        shown = self.page.evaluate('getDisplayTables()')
        self.assertIn('audit_logs', shown)
        self.assertIn('users', shown)  # audit_logs' own depth-1 neighbor
        self.assertNotIn('posts', shown,
                          "focus must not pull in 'posts' just because it's retained in the overview")


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestAutoExpandRetentionChain(unittest.TestCase):
    # Uses the linear chain_a -> chain_b -> chain_c fixture (not the star
    # fixture above) specifically because a depth-1 BFS from one end does
    # NOT already reach the far end — so if turning auto-expand back ON
    # after an OFF cycle treated a retained table as a fresh BFS root, one
    # more hop (chain_c) would leak into view, which this catches.
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_chain()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.chain_a !== "undefined"')
        self.page.wait_for_timeout(50)
        self.page.click('#btn-none')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def test_off_on_cycle_does_not_cascade_expansion_further(self):
        self.page.evaluate("excludedTables.delete('chain_a'); refreshView(); renderTableList();")
        viewer_ui.set_checked(self.page, '#auto-expand', True)
        self.page.wait_for_timeout(50)
        shown = self.page.evaluate('getDisplayTables()')
        self.assertIn('chain_b', shown)
        self.assertNotIn('chain_c', shown,
                          'test setup: depth 1 from chain_a alone should not yet reach chain_c')

        viewer_ui.set_checked(self.page, '#auto-expand', False)  # chain_b -> retained
        self.page.wait_for_timeout(50)
        self.assertIn('chain_b', self.page.evaluate('getDisplayTables()'))

        viewer_ui.set_checked(self.page, '#auto-expand', True)  # back ON
        self.page.wait_for_timeout(50)
        shown_again = self.page.evaluate('getDisplayTables()')
        self.assertIn('chain_b', shown_again,
                       "chain_b should still show (it's still one hop from the checked root chain_a)")
        self.assertNotIn('chain_c', shown_again,
                          'chain_b must not have become a fresh BFS root just from being retained then '
                          'un-retained across an OFF/ON cycle — otherwise repeated toggling would keep '
                          'creeping the display outward')
        self.assertEqual(self.page.evaluate('retainedExpandedTables.size'), 0,
                          'retained must be cleared once auto-expand is back on')


# Regression fixture for the "same-row skip" family of layout bugs: 'hub' is
# the highest-degree table (becomes the row-0 hub), its three direct children
# land in row 1, and 'center' is *also* directly connected to both of its
# row-1 siblings — a same-row "star" that a naive left-to-right ordering
# can't satisfy on both sides at once (discovery order puts the star's center
# at one end of the row, not between its two neighbors), forcing the edge
# router into a long detour arc around whichever sibling ends up in between.
CLIQUE_TABLE_ROWS = [('hub', ''), ('center', ''), ('left_leaf', ''), ('right_leaf', '')]
CLIQUE_COL_ROWS = [
    _col('hub', 'id', key='PRI'),
    _col('center', 'id', key='PRI'),
    _col('center', 'hub_id', key='MUL'),
    _col('left_leaf', 'id', key='PRI'),
    _col('left_leaf', 'hub_id', key='MUL'),
    _col('left_leaf', 'center_id', key='MUL'),
    _col('right_leaf', 'id', key='PRI'),
    _col('right_leaf', 'hub_id', key='MUL'),
    _col('right_leaf', 'center_id', key='MUL'),
]
CLIQUE_FK_ROWS = [
    ('center', 'hub_id', 'hub'),
    ('left_leaf', 'hub_id', 'hub'),
    ('left_leaf', 'center_id', 'center'),
    ('right_leaf', 'hub_id', 'hub'),
    ('right_leaf', 'center_id', 'center'),
]
CLIQUE_INDEX_ROWS = [('hub', 'PRIMARY', 0, 1, 'id')]


def _build_clique_html():
    tables = erd.mysql_ir(CLIQUE_TABLE_ROWS, CLIQUE_COL_ROWS, CLIQUE_FK_ROWS, CLIQUE_INDEX_ROWS)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'clique.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_clique_fixture')
    return out


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestSameRowSkipRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_clique_html()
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

    def test_star_center_edges_stay_short(self):
        page = self.browser.new_page()
        try:
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.hub !== "undefined"')
            page.wait_for_timeout(50)
            bends = page.evaluate(r'''() => {
                const out = {};
                document.querySelectorAll('.er-edge').forEach(g => {
                    const src = g.getAttribute('data-source'), tgt = g.getAttribute('data-target');
                    if (!((src==='center'&&tgt==='left_leaf')||(src==='left_leaf'&&tgt==='center')
                       || (src==='center'&&tgt==='right_leaf')||(src==='right_leaf'&&tgt==='center'))) return;
                    const path = g.querySelector('path');
                    const bb = path.getBBox();
                    out[src+'-'+tgt] = Math.max(bb.width, bb.height);
                });
                return out;
            }''')
            self.assertEqual(len(bends), 2, f'expected both center-leaf edges, got {bends}')
            for pair, size in bends.items():
                self.assertLess(size, 100,
                    f'{pair} edge bbox is {size}px — the row-1 "star" center '
                    f'ended up not adjacent to a row-1 sibling it connects to, '
                    f'forcing a long detour arc')
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestIncrementalAdditionPlacement(unittest.TestCase):
    """Regression for the incremental-additions cascade: adding tables one
    checkbox at a time (each click is its own 1-table layout pass, all
    anchored at the same hub) used to stack every new table straight below
    the previous one — after a few rounds the diagram was a 1-node-wide
    vertical snake full of long detour edges. The placer must scan sideways
    within a row band before dropping to the next one."""

    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()  # users hub + 4 spokes fixture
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

    CHECKBOX = '.table-item:has(.tname:text-is("{0}")) input[type=checkbox]'

    def test_sequential_checkbox_adds_fill_rows_not_one_column(self):
        page = self.browser.new_page()
        try:
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.wait_for_timeout(50)
            # isolate state from other tests sharing this browser context,
            # then start from a fresh layout that contains only the hub
            page.evaluate('localStorage.clear()')
            page.reload()
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.click('#btn-none')
            page.click(self.CHECKBOX.format('users'))
            page.reload()  # persisted state -> fresh gridLayout of just 'users'
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            # four separate incremental passes, all anchored at the hub
            for name in ('posts', 'comments', 'likes', 'audit_logs'):
                page.click(self.CHECKBOX.format(name))
            boxes = page.evaluate('''() => {
                const out = {};
                for (const t of getDisplayTables()) {
                    const p = nodePos[t], s = nodeSize[t];
                    out[t] = {x0:p.x-s.w/2, y0:p.y-s.h/2, x1:p.x+s.w/2, y1:p.y+s.h/2,
                              x:p.x, y:p.y};
                }
                return out;
            }''')
            self.assertEqual(len(boxes), 5)
            names = list(boxes)
            for i in range(len(names)):
                for j in range(i + 1, len(names)):
                    a, b = boxes[names[i]], boxes[names[j]]
                    separated = (a['x1'] <= b['x0'] or b['x1'] <= a['x0'] or
                                 a['y1'] <= b['y0'] or b['y1'] <= a['y0'])
                    self.assertTrue(separated,
                        f'{names[i]} and {names[j]} overlap: {a} vs {b}')
            # at least two of the hub's children must share a row band —
            # the old placer put every addition on its own row
            ys = sorted(boxes[n]['y'] for n in ('posts', 'comments', 'likes', 'audit_logs'))
            same_band = any(abs(ys[i+1] - ys[i]) < 40 for i in range(len(ys)-1))
            self.assertTrue(same_band,
                f'every incremental addition landed on its own row (ys={ys}) — '
                f'the 1-wide vertical cascade is back')
            # and the overall diagram must not be a vertical snake
            x0 = min(b['x0'] for b in boxes.values()); x1 = max(b['x1'] for b in boxes.values())
            y0 = min(b['y0'] for b in boxes.values()); y1 = max(b['y1'] for b in boxes.values())
            self.assertLess((y1-y0) / (x1-x0), 3.0,
                f'diagram bbox {x1-x0:.0f}x{y1-y0:.0f} is a vertical snake')
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestIsolatedTablePlacement(unittest.TestCase):
    """A table with no FK relation to anything currently displayed used to
    be appended as a new row below the whole diagram — every unrelated
    table checked in made the diagram taller, compounding the layout's
    already-strong tendency to grow vertically via BFS-depth rows. It
    should stack in a column along the right edge instead."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_with_isolated_table()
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

    CHECKBOX = '.table-item:has(.tname:text-is("{0}")) input[type=checkbox]'

    def _boxes(self, page):
        return page.evaluate('''() => {
            const out = {};
            for (const t of getDisplayTables()) {
                const p = nodePos[t], s = nodeSize[t];
                out[t] = {x0:p.x-s.w/2, y0:p.y-s.h/2, x1:p.x+s.w/2, y1:p.y+s.h/2};
            }
            return out;
        }''')

    def test_full_layout_puts_isolated_table_to_the_right_not_below(self):
        page = self.browser.new_page()
        try:
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.wait_for_timeout(50)
            boxes = self._boxes(page)
            connected_x1 = max(boxes[t]['x1'] for t in boxes if t != 'settings')
            connected_y0 = min(boxes[t]['y0'] for t in boxes if t != 'settings')
            connected_y1 = max(boxes[t]['y1'] for t in boxes if t != 'settings')
            s = boxes['settings']
            self.assertGreaterEqual(s['x0'], connected_x1,
                'isolated table should sit to the right of the connected component, not overlap/below it')
            # top-anchored: its top edge should be near the connected group's
            # top, not appended past its bottom
            self.assertLess(s['y0'], connected_y1,
                'isolated table should start near the top of the diagram, not below everything')
        finally:
            page.close()

    def test_incremental_add_of_isolated_table_goes_right_not_below(self):
        page = self.browser.new_page()
        try:
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.wait_for_timeout(50)
            page.evaluate('localStorage.clear()')
            page.reload()
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.click('#btn-none')
            for name in ('users', 'posts', 'comments', 'likes', 'audit_logs'):
                page.click(self.CHECKBOX.format(name))
            page.reload()  # persisted state -> fresh gridLayout of the connected group
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            before = self._boxes(page)
            bx1 = max(b['x1'] for b in before.values())
            by0 = min(b['y0'] for b in before.values())
            by1 = max(b['y1'] for b in before.values())
            page.click(self.CHECKBOX.format('settings'))  # incremental add, no shared neighbor
            after = self._boxes(page)
            s = after['settings']
            self.assertGreaterEqual(s['x0'], bx1,
                'incrementally-added isolated table should land to the right of the existing diagram')
            self.assertLess(s['y0'], by1,
                'incrementally-added isolated table should not be appended below everything')
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestRepeatedIsolatedAdditionsShareOneColumn(unittest.TestCase):
    """Regression: the first fix for isolated-table placement (right-side
    column instead of rows below) recomputed the column's x from the whole
    diagram's right edge on every single addition — so once the first
    isolated table joined "the whole diagram", the second one's anchor
    included it and landed even further right, and so on. Each isolated
    table must reuse the *same* x as any already-placed isolated ones and
    just continue the column downward. Exercises both the checkbox path
    and the search+Enter-to-locate path, since both funnel through the
    same incremental layoutAll()."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_with_multiple_isolated_tables()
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

    NAMES = ['settings_a', 'settings_b', 'settings_c', 'settings_d']
    CHECKBOX = '.table-item:has(.tname:text-is("{0}")) input[type=checkbox]'

    def _setup_base(self, page):
        page.goto(self.html_path.as_uri())
        page.wait_for_function('typeof nodePos.users !== "undefined"')
        page.wait_for_timeout(50)
        page.evaluate('localStorage.clear()')
        page.reload()
        page.wait_for_function('typeof nodePos.users !== "undefined"')
        page.click('#btn-none')
        for name in ('users', 'posts', 'comments'):
            page.click(self.CHECKBOX.format(name))
        page.reload()  # persisted state -> fresh gridLayout of the connected group
        page.wait_for_function('typeof nodePos.users !== "undefined"')

    def _xs(self, page):
        names_js = '[' + ','.join(f'"{n}"' for n in self.NAMES) + ']'
        return page.evaluate(f'''() => {names_js}.map(t => nodePos[t].x)''')

    def test_four_separate_checkbox_additions_form_one_column(self):
        page = self.browser.new_page()
        try:
            self._setup_base(page)
            for name in self.NAMES:
                page.click(self.CHECKBOX.format(name))  # each its own incremental pass
                page.wait_for_timeout(30)
            xs = self._xs(page)
            self.assertEqual(len(set(xs)), 1,
                f'isolated tables added one at a time should share one x, got {xs}')
        finally:
            page.close()

    def test_search_and_enter_additions_form_one_column(self):
        page = self.browser.new_page()
        try:
            self._setup_base(page)
            for name in self.NAMES:
                page.fill('#search', name)
                page.press('#search', 'Enter')
                page.wait_for_timeout(30)
            xs = self._xs(page)
            self.assertEqual(len(set(xs)), 1,
                f'isolated tables located via search+Enter should share one x, got {xs}')
        finally:
            page.close()


# Regression fixture for search case-sensitivity: a CamelCase table name (as
# Prisma models commonly are without an @@map override) that a lowercase
# search query must still be able to find.
SEARCH_TABLE_ROWS = [('CamelCaseWidget', ''), ('plain_table', '')]
SEARCH_COL_ROWS = [
    _col('CamelCaseWidget', 'id', key='PRI'),
    _col('plain_table', 'id', key='PRI'),
]


def _build_search_html():
    tables = erd.mysql_ir(SEARCH_TABLE_ROWS, SEARCH_COL_ROWS, [], [])
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'search.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_search_fixture')
    return out


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestSearchCaseInsensitivity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_search_html()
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

    def test_lowercase_query_finds_camelcase_table_in_list(self):
        page = self.browser.new_page()
        try:
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.CamelCaseWidget !== "undefined"')
            page.fill('#search', 'camelcase')
            visible = page.evaluate('''() =>
                [...document.querySelectorAll('.table-item .tname')].map(e => e.textContent)''')
            self.assertEqual(visible, ['CamelCaseWidget'])
        finally:
            page.close()

    def test_lowercase_query_and_enter_locates_camelcase_table(self):
        # locateTable() (only reached when the Enter handler's match logic
        # actually resolves the query to a table) selects it — a stronger
        # signal than just "still displayed", since both fixture tables are
        # displayed by default regardless of whether the match worked
        page = self.browser.new_page()
        try:
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.CamelCaseWidget !== "undefined"')
            self.assertEqual(page.evaluate('selectedTables.size'), 0)
            page.click('#search')
            page.keyboard.type('camelcasewidget')
            page.keyboard.press('Enter')
            page.wait_for_timeout(100)
            self.assertEqual(page.evaluate('[...selectedTables]'), ['CamelCaseWidget'])
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestLocalStorageWriteFailureIsNonFatal(unittest.TestCase):
    """localStorage.setItem throws in Safari private browsing / over quota.
    Regression: that used to abort whatever handler called saveState()
    partway through, so the state change it was about to reflect in the
    diagram (refreshView/renderTableList, called right after saveState())
    never happened, even though the underlying data (excludedTables) had
    already been mutated — a confusing half-applied UI state."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def test_unchecking_a_table_still_updates_the_diagram_when_storage_throws(self):
        page = self.browser.new_page()
        try:
            page.add_init_script(
                'localStorage.setItem = () => { throw new DOMException("quota exceeded"); };')
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.wait_for_timeout(50)
            self.assertIn('posts', page.evaluate('getDisplayTables()'))
            page.locator('.table-item:has(.tname:text-is("posts")) input[type=checkbox]').uncheck()
            page.wait_for_timeout(50)
            self.assertNotIn('posts', page.evaluate('getDisplayTables()'),
                             'unchecking must still remove the table from the diagram '
                             'even though persisting that choice to localStorage failed')
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestPngExportOversizedCanvas(unittest.TestCase):
    """A canvas exceeding the browser's dimension/area limit makes
    toBlob() yield null with no exception of its own — that used to reach
    a bare `URL.createObjectURL(pngBlob)` / `new ClipboardItem(...)` with a
    null blob and throw, leaving exportToPNG's promise unresolved forever
    (no toast, no error, just a permanently "stuck" export)."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def test_null_blob_shows_a_toast_instead_of_hanging(self):
        page = self.browser.new_page()
        try:
            page.add_init_script(
                'HTMLCanvasElement.prototype.toBlob = function(cb) { cb(null); };')
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.evaluate('exportToPNG()')
            page.wait_for_timeout(200)
            self.assertTrue(page.evaluate("document.getElementById('toast').classList.contains('show')"),
                            'a toast should appear instead of the export silently hanging')
            self.assertIn('too large', page.evaluate("document.getElementById('toast').textContent"))
        finally:
            page.close()

    def test_download_button_downloads_even_when_clipboard_write_succeeds(self):
        # regression: PNG used to be one button that always tried the
        # clipboard first and only fell back to a download if clipboard
        # write failed — on a browser that supports clipboard images
        # (most do), there was no way to explicitly get a *file* instead.
        # "PNG — download file" must always download, regardless of
        # clipboard support/success, and "PNG — copy to clipboard" must
        # still prefer the clipboard when it's available.
        page = self.browser.new_page()
        try:
            page.add_init_script('''
                navigator.clipboard.write = () => Promise.resolve();
            ''')
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            with page.expect_download() as dl_info:
                page.evaluate('downloadPNGFile()')
            self.assertEqual(dl_info.value.suggested_filename, 'erd.png')
            # and the clipboard-targeted action, in the same clipboard-capable
            # environment, must NOT also trigger a download
            downloaded = False
            def on_download(_): nonlocal downloaded; downloaded = True
            page.on('download', on_download)
            page.evaluate('exportToPNG()')
            page.wait_for_timeout(300)
            self.assertFalse(downloaded,
                'exportToPNG() should use the clipboard, not fall back to a download, when clipboard.write succeeds')
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestExportMenu(unittest.TestCase):
    """PNG/SVG/Mermaid used to be three permanent toolbar buttons; they're
    now collapsed behind one 'Export' toggle (part of a toolbar
    decluttering pass) since each is used ~once per session, unlike the
    always-visible zoom/layout controls."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _is_open(self):
        return self.page.evaluate("document.getElementById('export-menu').classList.contains('open')")

    def test_toggle_opens_and_a_second_click_closes(self):
        self.assertFalse(self._is_open())
        self.page.click('#btn-export-toggle')
        self.assertTrue(self._is_open())
        self.page.click('#btn-export-toggle')
        self.assertFalse(self._is_open())

    def test_outside_click_closes_the_menu(self):
        self.page.click('#btn-export-toggle')
        self.assertTrue(self._is_open())
        self.page.click('#er-svg', position={'x': 10, 'y': 10})
        self.assertFalse(self._is_open())

    def test_escape_closes_the_menu_before_anything_else(self):
        self.page.click('#btn-export-toggle')
        self.assertTrue(self._is_open())
        self.page.keyboard.press('Escape')
        self.assertFalse(self._is_open())

    def test_clicking_an_export_option_closes_the_menu(self):
        self.page.click('#btn-export-toggle')
        self.page.click('#btn-export-svg')  # triggers a download; doesn't need to complete for this check
        self.page.wait_for_timeout(50)
        self.assertFalse(self._is_open())


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestExportOptionsAndPlantUML(unittest.TestCase):
    """The export menu's 'Image options' checkboxes (join-table labels,
    ✓ root badges) are independent of the live view's own Labels toggle —
    and the new PlantUML export, following exportToMermaid's shape."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def test_defaults_labels_on_roots_off(self):
        self.assertTrue(self.page.evaluate('exportOptLabels'))
        self.assertFalse(self.page.evaluate('exportOptRoots'))
        self.page.click('#btn-export-toggle')
        self.assertTrue(self.page.is_checked('#export-opt-labels'))
        self.assertFalse(self.page.is_checked('#export-opt-roots'))

    def test_checkbox_click_does_not_close_the_menu(self):
        self.page.click('#btn-export-toggle')
        self.page.click('#export-opt-roots')
        self.page.wait_for_timeout(50)
        self.assertTrue(self.page.evaluate(
            "document.getElementById('export-menu').classList.contains('open')"))

    def test_export_options_are_independent_of_the_live_labels_toggle(self):
        # turning the live Labels view off must not turn export labels off,
        # and vice versa — the two toggles used to be the same variable
        viewer_ui.click(self.page, '#btn-labels')  # live view: labels off
        self.page.wait_for_timeout(50)
        self.assertFalse(self.page.evaluate('showEdgeLabels'))
        self.assertTrue(self.page.evaluate('exportOptLabels'),
            'the export checkbox must keep its own state, unaffected by the live toggle')
        built_has_labels_visible = self.page.evaluate('''() => {
            const built = buildExportSvg();
            const css = built.svg.querySelector('style').textContent;
            return !css.includes('.e-lbg,.e-ltxt{display:none}');
        }''')
        self.assertTrue(built_has_labels_visible,
            'export should still include labels even though the live view has them off')

    def test_export_options_persist_across_reload(self):
        self.page.click('#btn-export-toggle')
        self.page.click('#export-opt-roots')  # -> true
        self.page.click('#export-opt-labels')  # -> false
        self.page.wait_for_timeout(50)
        self.page.reload()
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.assertTrue(self.page.evaluate('exportOptRoots'))
        self.assertFalse(self.page.evaluate('exportOptLabels'))

    def test_plantuml_export_produces_valid_looking_markup(self):
        self.page.evaluate('''() => {
            window.__clip = null;
            navigator.clipboard.writeText = t => { window.__clip = t; return Promise.resolve(); };
        }''')
        self.page.evaluate('exportToPlantUML()')
        self.page.wait_for_timeout(100)
        text = self.page.evaluate('window.__clip')
        self.assertTrue(text.startswith('@startuml'))
        self.assertTrue(text.rstrip().endswith('@enduml'))
        self.assertIn('entity users {', text)
        self.assertIn('* id : bigint <<PK>>', text)
        self.assertIn('* user_id : bigint <<FK>>', text)
        self.assertIn('||--o{', text)  # users -> posts/comments/likes/audit_logs, all 1:n

    def test_plantuml_uses_logical_name_alias_when_comment_present(self):
        html = _build_html_with_comments()
        page = self.browser.new_page()
        try:
            page.goto(html.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.evaluate('''() => {
                window.__clip = null;
                navigator.clipboard.writeText = t => { window.__clip = t; return Promise.resolve(); };
            }''')
            page.evaluate('exportToPlantUML()')
            page.wait_for_timeout(100)
            text = page.evaluate('window.__clip')
            self.assertIn('entity "users（Customer account…）" as users {', text)
            self.assertIn('entity comments {', text)  # no comment -> plain form
        finally:
            page.close()

    def test_dbml_export_ui_buttons_and_menu_closure(self):
        # Open export popup menu and verify DBML Copy & Download buttons exist
        self.page.click('#btn-export-toggle')
        self.assertTrue(self.page.is_visible('#btn-export-dbml'))
        self.assertTrue(self.page.is_visible('#btn-export-dbml-download'))
        # Click DBML Copy button and verify menu closes
        self.page.evaluate('''() => {
            window.__clip = null;
            navigator.clipboard.writeText = t => { window.__clip = t; return Promise.resolve(); };
        }''')
        self.page.click('#btn-export-dbml')
        self.page.wait_for_timeout(100)
        self.assertFalse(self.page.evaluate("document.getElementById('export-menu').classList.contains('open')"))
        clip_text = self.page.evaluate('window.__clip')
        self.assertIsNotNone(clip_text)
        self.assertIn('Table users {', clip_text)
        self.assertIn('Ref: posts.user_id > users.id', clip_text)

        # Open export menu again and verify Download button closes menu
        self.page.click('#btn-export-toggle')
        self.assertTrue(self.page.evaluate("document.getElementById('export-menu').classList.contains('open')"))
        self.page.click('#btn-export-dbml-download')
        self.page.wait_for_timeout(100)
        self.assertFalse(self.page.evaluate("document.getElementById('export-menu').classList.contains('open')"))

    def test_dbml_export_special_names_sql_type_composite_pk_multiline_notes(self):
        # Create a synthetic diagram state with hyphenated column, varchar(255) sql_type, composite PK, and multiline note
        page = self.browser.new_page()
        try:
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.evaluate('''() => {
                DATA.tables.complex_table = {
                    comment: "Line 1\\nLine 2",
                    columns: [
                        { name: "first-name", type: "varchar", sql_type: "varchar(255)", primary: true, nullable: false },
                        { name: "last name", type: "varchar", sql_type: "varchar(255)", primary: true, nullable: false },
                        { name: "special@col", type: "integer", sql_type: "int(11) unsigned", primary: false, nullable: true }
                    ],
                    indexes: []
                };
                displayTables = ["complex_table"];
                window.__clip = null;
                navigator.clipboard.writeText = t => { window.__clip = t; return Promise.resolve(); };
            }''')
            page.evaluate('exportToDBML()')
            page.wait_for_timeout(100)
            text = page.evaluate('window.__clip')
            self.assertIsNotNone(text)
            self.assertIn('Table complex_table {', text)
            # Hyphenated & space column names must be quoted, sql_type unquoted
            self.assertIn('  "first-name" varchar(255) [not null]', text)
            self.assertIn('  "last name" varchar(255) [not null]', text)
            self.assertIn('  "special@col" int(11) unsigned', text)
            # Composite PK (2 primary columns) must go in indexes block, not per-column pk attr
            self.assertIn('indexes {', text)
            self.assertIn('("first-name", "last name") [pk]', text)
            # Multiline comment uses triple-quote Note
            self.assertIn("Note: '''Line 1\nLine 2'''", text)
        finally:
            page.close()

    def test_plantuml_sanitizes_a_non_word_table_name_and_reuses_it_consistently(self):
        # regression: a table name failing /^\w+$/ (backtick-quoted in
        # real SQL, e.g. a schema-qualified "shared.users") used to alias
        # itself to *itself* — still invalid PlantUML — and relationship
        # lines referenced the raw name, not even the (broken) alias, so
        # they pointed at an entity that was never declared. Also checks
        # that a comment containing a literal " doesn't terminate the
        # quoted display name early.
        table_rows = [('shared.users', 'A "core" table'), ('posts', '')]  # short: stays under the 16-unit truncation cap
        col_rows = [_col('shared.users', 'id', key='PRI'), _col('posts', 'id', key='PRI'),
                    _col('posts', 'user_id', key='MUL')]
        fk_rows = [('posts', 'user_id', 'shared.users')]
        tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [])
        args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                                only=None, exclude=None, infer_fk=False)
        tmp = tempfile.mkdtemp()
        out = Path(tmp) / 'out.html'
        args.output = str(out)
        erd._finish(tables, args, 'e2e_fixture')

        page = self.browser.new_page()
        try:
            page.goto(out.as_uri())
            page.wait_for_function('typeof nodePos.posts !== "undefined"')
            page.evaluate('''() => {
                window.__clip = null;
                navigator.clipboard.writeText = t => { window.__clip = t; return Promise.resolve(); };
            }''')
            page.evaluate('exportToPlantUML()')
            page.wait_for_timeout(100)
            text = page.evaluate('window.__clip')
            self.assertIn('entity "shared.users（A \'core\' table）" as shared_users {', text,
                'the alias must be a valid identifier, and " in the comment must not break the quoted string')
            self.assertIn('shared_users ||--o{ posts', text,
                'the relationship line must reference the same sanitized alias declared above')
            self.assertNotIn('shared.users ||--o{', text, 'must not reference the raw, undeclared name')
        finally:
            page.close()

    def test_svg_copy_writes_markup_to_the_clipboard(self):
        # SVG used to be download-only; it now has the same copy/download
        # pair as every other format
        self.page.evaluate('''() => {
            window.__clip = null;
            navigator.clipboard.writeText = t => { window.__clip = t; return Promise.resolve(); };
        }''')
        self.page.evaluate('copySVGToClipboard()')
        self.page.wait_for_timeout(100)
        text = self.page.evaluate('window.__clip')
        self.assertTrue(text.startswith('<svg'))

    def test_svg_download_still_works_alongside_the_new_copy_button(self):
        with self.page.expect_download() as dl:
            self.page.evaluate('exportToSVG()')
        self.assertEqual(dl.value.suggested_filename, 'erd.svg')

    def test_mermaid_download_writes_a_file_without_touching_the_clipboard(self):
        downloaded = []
        self.page.on('download', lambda d: downloaded.append(d))
        with self.page.expect_download() as dl:
            self.page.evaluate('downloadMermaidFile()')
        self.assertEqual(dl.value.suggested_filename, 'erd.mmd')

    def test_plantuml_download_writes_a_file_without_touching_the_clipboard(self):
        with self.page.expect_download() as dl:
            self.page.evaluate('downloadPlantUMLFile()')
        self.assertEqual(dl.value.suggested_filename, 'erd.puml')

    def test_export_menu_has_a_copy_and_download_button_for_every_format(self):
        self.page.click('#btn-export-toggle')
        for fmt_id in ('btn-export', 'btn-export-svg-copy', 'btn-export-mmd', 'btn-export-puml'):
            self.assertEqual(self.page.inner_text(f'#{fmt_id}'), 'Copy', fmt_id)
        for fmt_id in ('btn-export-download', 'btn-export-svg', 'btn-export-mmd-download', 'btn-export-puml-download'):
            self.assertEqual(self.page.inner_text(f'#{fmt_id}'), 'Download', fmt_id)


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestWordSearchHighlight(unittest.TestCase):
    """Toolbar 'Highlight' search — separate from the left-pane search box,
    which filters. This one must never hide a row; it only marks matches
    across the diagram, table list, and right pane. Fixture: users.email is
    the only 'email' column anywhere, so it isolates a single-table hit
    (users) with everything else dimmed — a clean case for the dim/hit
    distinction that a broader query like 'user' (which also matches every
    *_id column) wouldn't exercise."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _highlight(self, query):
        viewer_ui.fill(self.page, '#word-search', query)
        self.page.wait_for_timeout(250)  # clears the 150ms debounce

    def test_highlights_matching_node_and_dims_the_rest(self):
        self._highlight('email')
        hit = self.page.evaluate(
            '''[...document.querySelectorAll('.er-node.word-hit')].map(n=>n.dataset.name)''')
        dim = self.page.evaluate(
            '''[...document.querySelectorAll('.er-node.word-dim')].map(n=>n.dataset.name)''')
        self.assertEqual(hit, ['users'])
        self.assertEqual(sorted(dim), ['audit_logs', 'comments', 'likes', 'posts'])

    def test_does_not_filter_the_table_list(self):
        before = self.page.evaluate('''[...document.querySelectorAll('.table-item')].length''')
        self._highlight('email')
        after = self.page.evaluate('''[...document.querySelectorAll('.table-item')].length''')
        self.assertEqual(before, after, 'the Highlight box must never hide table-list rows')
        marked = self.page.evaluate(
            '''[...document.querySelectorAll('.table-item.word-hit .tname')].map(e=>e.textContent)''')
        self.assertEqual(marked, ['users'])

    def test_shows_a_match_count(self):
        self._highlight('user_id')  # matches posts/comments/likes/audit_logs, not users
        self.assertEqual(self.page.evaluate("document.getElementById('word-search-count').textContent"), '4')
        self._highlight('')
        self.assertEqual(self.page.evaluate("document.getElementById('word-search-count').textContent"), '')

    def test_right_pane_marks_matches(self):
        self._highlight('email')
        self.page.click('[data-name="users"]')
        self.page.wait_for_timeout(50)
        marks = self.page.evaluate(
            '''[...document.querySelectorAll('#right-pane mark')].map(e=>e.textContent)''')
        self.assertTrue(marks and all(m.lower() == 'email' for m in marks))

    def test_clear_button_resets_everything(self):
        self._highlight('email')
        self.page.click('#word-search-clear')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate("document.getElementById('word-search').value"), '')
        self.assertEqual(self.page.evaluate(
            '''document.querySelectorAll('.er-node.word-hit,.er-node.word-dim').length'''), 0)

    def test_escape_clears_when_box_is_focused(self):
        viewer_ui.fill(self.page, '#word-search', 'email')
        self.page.wait_for_timeout(250)
        self.page.press('#word-search', 'Escape')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate("document.getElementById('word-search').value"), '')
        self.assertEqual(self.page.evaluate(
            '''document.querySelectorAll('.er-node.word-hit').length'''), 0)

    def test_enter_cycles_through_matches(self):
        viewer_ui.fill(self.page, '#word-search', 'user_id')  # 4 matches: posts, comments, likes, audit_logs
        self.page.wait_for_timeout(250)
        seen=[]
        for _ in range(4):
            self.page.press('#word-search', 'Enter')
            self.page.wait_for_timeout(50)
            seen.append(self.page.evaluate('selectionAnchor'))
        self.assertEqual(len(set(seen)), 4, f'each Enter should land on a different match, got {seen}')
        self.assertEqual(set(seen), {'posts', 'comments', 'likes', 'audit_logs'})
        # a 5th Enter wraps back to the first match
        self.page.press('#word-search', 'Enter')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('selectionAnchor'), seen[0])

    def test_shift_enter_cycles_backward(self):
        viewer_ui.fill(self.page, '#word-search', 'user_id')  # same 4 matches as above
        self.page.wait_for_timeout(250)
        forward=[]
        for _ in range(3):
            self.page.press('#word-search', 'Enter')
            self.page.wait_for_timeout(50)
            forward.append(self.page.evaluate('selectionAnchor'))
        # walking back should retrace the same path in reverse
        self.page.press('#word-search', 'Shift+Enter')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('selectionAnchor'), forward[-2])
        self.page.press('#word-search', 'Shift+Enter')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('selectionAnchor'), forward[-3])

    def test_comment_only_match_highlights_the_logical_name_text_itself(self):
        # regression: the whole node already got an amber border on any
        # match (name/column/comment), but a comment-only match had no
        # visible mark on the text itself — unlike a matching column,
        # which gets its own highlighted row. The logical-name tspan must
        # turn amber when the match is specifically in the comment.
        html = _build_html_with_comments()  # users: 'Customer accounts'
        page = self.browser.new_page()
        try:
            page.goto(html.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            viewer_ui.fill(page, '#word-search', 'customer')
            page.wait_for_timeout(250)
            info = page.evaluate('''() => {
                const g = document.querySelector('.er-node[data-name="users"]');
                const span = g.querySelector('.n-title .n-logical');
                return {cls: span.getAttribute('class'), fill: getComputedStyle(span).fill};
            }''')
            self.assertIn('n-namehit', info['cls'])
            self.assertEqual(info['fill'], 'rgb(245, 158, 11)')  # amber, same as elsewhere in word-search
        finally:
            page.close()

    def test_coexists_with_the_left_pane_filter_search(self):
        # the two searches must not interfere with each other
        self.page.fill('#search', 'posts')  # filters the list down to 'posts'
        self._highlight('email')            # highlights 'users' (not in the filtered list)
        visible = self.page.evaluate(
            '''[...document.querySelectorAll('.table-item .tname')].map(e=>e.textContent)''')
        self.assertEqual(visible, ['posts'], 'the left-pane filter should still narrow the list')
        hit = self.page.evaluate(
            '''[...document.querySelectorAll('.er-node.word-hit')].map(n=>n.dataset.name)''')
        self.assertEqual(hit, ['users'], 'the toolbar highlight is independent of the filter')


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestLogicalNames(unittest.TestCase):
    """Table comments displayed as a 'logical name' (physical name as-is,
    e.g. users（Customer accounts）) — searchable through both the
    left-pane filter and the toolbar highlight, in addition to the
    existing table/column name matching."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_with_comments()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    # .n-title's textContent recurses into its nested <title> tooltip too
    # (the full, untruncated comment) — read only the direct text/tspan
    # children to get what's actually rendered on screen.
    HEADER_TEXT_JS = '''(name) => [...document.querySelector(
        `.er-node[data-name="${name}"] .n-title`).childNodes]
        .filter(n => n.nodeName !== 'title')
        .map(n => n.textContent).join('')'''

    def _header_text(self, name):
        return self.page.evaluate(self.HEADER_TEXT_JS, name)

    def test_node_header_shows_physical_and_logical_name(self):
        # 'Customer accounts' is 17 chars, one over the 16-unit cap
        self.assertEqual(self._header_text('users'), 'users（Customer account…）')

    def test_table_without_a_comment_shows_only_the_physical_name(self):
        self.assertEqual(self._header_text('comments'), 'comments')

    def test_cjk_comment_truncates_by_display_width_not_character_count(self):
        # '投稿記事管理テーブル（本番用）' is all full-width chars (2 units
        # each); the 16-unit cap fits exactly 8 of them before truncating
        self.assertEqual(self._header_text('posts'), 'posts（投稿記事管理テー…）')

    def test_header_icons_stay_clear_of_a_long_logical_name(self):
        # regression: calcSize() originally sized the node to fit the
        # header *text* only, not the icon cluster (⊖/⊕/▤) that always
        # occupies the header's right edge — a long-enough logical name
        # made the title text visually run into/under the icons
        geo = self.page.evaluate('''() => {
            const g = document.querySelector('.er-node[data-name="posts"]');
            const titleRight = g.querySelector('.n-title').getBBox().x
                + g.querySelector('.n-title').getBBox().width;
            const iconLeft = [...g.querySelectorAll('text.n-mode')]
                .map(t => t.getBBox().x)
                .reduce((a, b) => Math.min(a, b));
            return {titleRight, iconLeft};
        }''')
        self.assertLess(geo['titleRight'], geo['iconLeft'],
            f'title text (right edge {geo["titleRight"]:.0f}) overlaps the icon cluster '
            f'(left edge {geo["iconLeft"]:.0f})')

    def test_left_pane_filter_matches_on_comment(self):
        self.page.fill('#search', 'Customer')
        self.page.wait_for_timeout(50)
        visible = self.page.evaluate(
            '''[...document.querySelectorAll('.table-item .tname')].map(e => e.textContent)''')
        self.assertEqual(visible, ['users'])

    def test_left_pane_lists_the_logical_name_alongside_the_row(self):
        text = self.page.evaluate('''() => {
            const item = [...document.querySelectorAll('.table-item')]
                .find(el => el.querySelector('.tname').textContent === 'users');
            return item.querySelector('.tlogical').textContent;
        }''')
        self.assertEqual(text, 'Customer account…')  # same 16-unit cap as the header

    def test_highlight_search_matches_on_comment(self):
        viewer_ui.fill(self.page, '#word-search', 'Customer')
        self.page.wait_for_timeout(250)
        hit = self.page.evaluate(
            '''[...document.querySelectorAll('.er-node.word-hit')].map(n => n.dataset.name)''')
        self.assertEqual(hit, ['users'])


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestSearchModifiers(unittest.TestCase):
    """Aa (case-sensitive) / .* (regex) toggles — independent per search
    box (left-pane filter vs. toolbar Highlight), each defaulting off
    (case-insensitive substring, matching every prior release's
    behavior)."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def test_column_comment_is_searchable(self):
        # a dedicated fixture with a real "Stock keeping unit"-style
        # column comment — this is the maintainer's original bug report
        table_rows = [('products', '')]
        col_rows = [_col('products', 'id', key='PRI'),
                    ('products', 'sku', 'varchar', 'varchar(40)', 'NO', '', '', '', 'Stock keeping unit')]
        tables = erd.mysql_ir(table_rows, col_rows, [], [])
        args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                                only=None, exclude=None, infer_fk=False)
        tmp = tempfile.mkdtemp()
        out = Path(tmp) / 'out.html'
        args.output = str(out)
        erd._finish(tables, args, 'e2e_fixture')
        page = self.browser.new_page()
        try:
            page.goto(out.as_uri())
            page.wait_for_function('typeof nodePos.products !== "undefined"')
            viewer_ui.fill(page, '#word-search', 'stock')
            page.wait_for_timeout(250)
            hit = page.evaluate(
                '''[...document.querySelectorAll('.er-node.word-hit')].map(n => n.dataset.name)''')
            self.assertEqual(hit, ['products'])
            viewer_ui.fill(page, '#word-search', '')
            page.wait_for_timeout(100)
            page.fill('#search', 'stock')
            page.wait_for_timeout(150)
            visible = page.evaluate(
                '''[...document.querySelectorAll('.table-item .tname')].map(e => e.textContent)''')
            self.assertEqual(visible, ['products'])
        finally:
            page.close()

    def test_toggles_are_off_by_default(self):
        for btn_id in ('fs-case', 'fs-regex', 'ws-case', 'ws-regex'):
            self.assertFalse(self.page.evaluate(
                f'''document.getElementById('{btn_id}').classList.contains('active')'''), btn_id)

    def test_highlight_case_sensitivity_toggle(self):
        viewer_ui.click(self.page, '#ws-case')
        viewer_ui.fill(self.page, '#word-search', 'Users')  # capital U; table name is lowercase 'users'
        self.page.wait_for_timeout(250)
        hit = self.page.evaluate(
            '''[...document.querySelectorAll('.er-node.word-hit')].map(n => n.dataset.name)''')
        self.assertEqual(hit, [], 'case-sensitive mode must not match differently-cased text')
        viewer_ui.fill(self.page, '#word-search', 'users')
        self.page.wait_for_timeout(250)
        hit2 = self.page.evaluate(
            '''[...document.querySelectorAll('.er-node.word-hit')].map(n => n.dataset.name)''')
        self.assertIn('users', hit2)

    def test_highlight_regex_toggle(self):
        viewer_ui.click(self.page, '#ws-regex')
        viewer_ui.fill(self.page, '#word-search', '^users$')
        self.page.wait_for_timeout(250)
        hit = self.page.evaluate(
            '''[...document.querySelectorAll('.er-node.word-hit')].map(n => n.dataset.name)''')
        self.assertEqual(hit, ['users'])

    def test_invalid_regex_matches_nothing_and_shows_error_state(self):
        viewer_ui.click(self.page, '#ws-regex')
        viewer_ui.fill(self.page, '#word-search', '(unclosed')
        self.page.wait_for_timeout(250)
        self.assertTrue(self.page.evaluate(
            "document.getElementById('word-search-box').classList.contains('bad-re')"))
        self.assertEqual(self.page.evaluate("document.getElementById('word-search-count').textContent"), '!')
        hit = self.page.evaluate(
            '''[...document.querySelectorAll('.er-node.word-hit')].map(n => n.dataset.name)''')
        self.assertEqual(hit, [], 'an invalid pattern must match nothing, not silently fall back to substring mode')

    def test_left_pane_filter_case_and_regex_toggles(self):
        self.page.click('#fs-regex')
        self.page.fill('#search', '^users$')
        self.page.wait_for_timeout(150)
        visible = self.page.evaluate(
            '''[...document.querySelectorAll('.table-item .tname')].map(e => e.textContent)''')
        self.assertEqual(visible, ['users'])

    def test_left_pane_invalid_regex_shows_error_and_empties_the_list(self):
        self.page.click('#fs-regex')
        self.page.fill('#search', '[unclosed')
        self.page.wait_for_timeout(150)
        self.assertTrue(self.page.evaluate(
            "document.getElementById('search-box').classList.contains('bad-re')"))
        visible = self.page.evaluate(
            '''[...document.querySelectorAll('.table-item .tname')].map(e => e.textContent)''')
        self.assertEqual(visible, [])

    def test_toggles_are_independent_per_search_box(self):
        viewer_ui.click(self.page, '#ws-case')
        self.assertTrue(self.page.evaluate("document.getElementById('ws-case').classList.contains('active')"))
        self.assertFalse(self.page.evaluate("document.getElementById('fs-case').classList.contains('active')"))

    def test_toggles_persist_across_reload(self):
        self.page.click('#fs-regex')
        viewer_ui.click(self.page, '#ws-case')
        self.page.wait_for_timeout(50)
        self.page.reload()
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.assertTrue(self.page.evaluate("document.getElementById('fs-regex').classList.contains('active')"))
        self.assertTrue(self.page.evaluate("document.getElementById('ws-case').classList.contains('active')"))
        self.assertFalse(self.page.evaluate("document.getElementById('fs-case').classList.contains('active')"))
        self.assertFalse(self.page.evaluate("document.getElementById('ws-regex').classList.contains('active')"))


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestNameDisplayMode(unittest.TestCase):
    """Both/Physical/Logical toolbar toggle (live view) and its
    independent export-time counterpart in the Export menu's Image
    options. Default for both is 'Both' — today's existing behavior."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_with_comments()  # users: 'Customer accounts'; comments/posts/likes/audit_logs vary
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _header_text(self, name='users'):
        # the mode toggle hides tspans via CSS (display:none), not by
        # removing them from the DOM — filter to what's actually visible,
        # not just what's present
        return self.page.evaluate(f'''() => [...document.querySelector(
            `.er-node[data-name="{name}"] .n-title`).childNodes]
            .filter(n => n.nodeName !== 'title')
            .filter(n => n.nodeType === Node.TEXT_NODE || getComputedStyle(n).display !== 'none')
            .map(n => n.textContent).join('')''')

    def test_default_mode_is_both(self):
        self.assertTrue(self.page.evaluate("document.querySelector('[data-nm=\"0\"]').classList.contains('active')"))
        self.assertEqual(self._header_text(), 'users（Customer account…）')

    def test_physical_only_mode_hides_the_logical_name(self):
        viewer_ui.click(self.page, '[data-nm="1"]')
        self.page.wait_for_timeout(100)
        self.assertEqual(self._header_text(), 'users')

    def test_logical_only_mode_hides_the_physical_name(self):
        viewer_ui.click(self.page, '[data-nm="2"]')
        self.page.wait_for_timeout(100)
        self.assertEqual(self._header_text(), 'Customer account…')

    def test_logical_only_mode_falls_back_to_physical_when_no_comment(self):
        viewer_ui.click(self.page, '[data-nm="2"]')
        self.page.wait_for_timeout(100)
        self.assertEqual(self._header_text('comments'), 'comments')

    def test_left_pane_lists_reacts_are_unaffected_by_display_mode(self):
        # the .tlogical span in the list is a separate, always-both
        # feature (finding *why* a row matched); the toolbar mode only
        # controls the diagram node headers
        viewer_ui.click(self.page, '[data-nm="1"]')
        self.page.wait_for_timeout(100)
        text = self.page.evaluate('''() => {
            const item = [...document.querySelectorAll('.table-item')]
                .find(el => el.querySelector('.tname').textContent === 'users');
            return item.querySelector('.tlogical')?.textContent;
        }''')
        self.assertEqual(text, 'Customer account…')

    def test_export_mode_is_independent_of_the_live_mode(self):
        viewer_ui.click(self.page, '[data-nm="1"]')  # live: physical only
        self.page.wait_for_timeout(100)
        svg = self.page.evaluate('''() => {
            const built = buildExportSvg();
            return new XMLSerializer().serializeToString(built.svg);
        }''')
        self.assertNotIn('.n-logical,.n-paren{display:none}', svg,
            'export should still default to Both even though the live view is Physical-only')

    def test_export_mode_can_be_set_independently_via_the_popup(self):
        self.page.click('#btn-export-toggle')
        self.page.wait_for_timeout(50)
        self.page.click('[data-xnm="2"]')  # export: logical only
        self.page.wait_for_timeout(50)
        svg = self.page.evaluate('''() => {
            const built = buildExportSvg();
            return new XMLSerializer().serializeToString(built.svg);
        }''')
        self.assertIn('.er-node.has-logical .n-physical,.er-node.has-logical .n-paren{display:none}', svg)
        # live view must stay on Both — the popup click must not leak back
        self.assertEqual(self._header_text(), 'users（Customer account…）')

    def test_export_namemode_click_does_not_close_the_popup(self):
        self.page.click('#btn-export-toggle')
        self.page.wait_for_timeout(50)
        self.page.click('[data-xnm="1"]')
        self.page.wait_for_timeout(50)
        self.assertTrue(self.page.evaluate(
            "document.getElementById('export-menu').classList.contains('open')"))

    def test_modes_persist_across_reload(self):
        viewer_ui.click(self.page, '[data-nm="1"]')
        self.page.click('#btn-export-toggle')
        self.page.wait_for_timeout(50)
        self.page.click('[data-xnm="2"]')
        self.page.wait_for_timeout(50)
        self.page.reload()
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.assertEqual(self.page.evaluate('nameMode'), 1)
        self.assertEqual(self.page.evaluate('exportNameMode'), 2)


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestDirectionControlVisibleWithoutAutoExpand(unittest.TestCase):
    """The Direction buttons (Both/Deps/Dependents) drive each table's ⊕
    manual-expand button too, not just Auto-expand's BFS — so they must be
    changeable even with Auto-expand off. Depth stays gated (it's BFS-only,
    irrelevant to a single ⊕ step)."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def test_direction_control_is_offered_by_default(self):
        self.assertFalse(self.page.evaluate("document.getElementById('auto-expand').checked"))
        self.page.click('#btn-settings')
        self.assertTrue(self.page.is_visible('#dir-ctrl'))

    def test_depth_control_stays_hidden_without_auto_expand_or_focus(self):
        self.assertEqual(self.page.evaluate(
            "getComputedStyle(document.getElementById('depth-ctrl')).display"), 'none')

    def test_direction_button_changes_expand_dir_with_auto_expand_off(self):
        viewer_ui.click(self.page, '[data-dir="out"]')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('expandDir'), 'out')
        self.assertTrue(self.page.evaluate(
            "document.querySelector('[data-dir=\"out\"]').classList.contains('active')"))

    def test_plus_button_on_a_node_honors_the_direction_without_auto_expand(self):
        # 'out' = only what this table depends on (belongs_to). 'users' is
        # the FK target of posts/comments/likes/audit_logs (they depend on
        # it), so in 'out' mode users' ⊕ must add nothing.
        viewer_ui.click(self.page, '[data-dir="out"]')
        self.page.wait_for_timeout(50)
        self.page.evaluate('''() => {
            const plus = [...document.querySelectorAll('.er-node[data-name="users"] .n-mode')]
                .find(el => el.firstChild.textContent === '⊕');
            plus.dispatchEvent(new MouseEvent('click', {bubbles: true}));
        }''')
        self.page.wait_for_timeout(50)
        toast = self.page.evaluate("document.getElementById('toast').textContent")
        self.assertIn('No related tables to add', toast)


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestHelpMenu(unittest.TestCase):
    """The toolbar ? button: opens the shortcuts/help popup, closes on
    Escape (ahead of everything else in the Esc chain) and on outside
    click, and links to the hosted manual."""
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _is_open(self):
        return self.page.evaluate(
            "document.getElementById('help-menu').classList.contains('open')")

    def test_button_toggles_the_popup(self):
        self.assertFalse(self._is_open())
        self.page.click('#btn-help')
        self.assertTrue(self._is_open())
        self.page.click('#btn-help')
        self.assertFalse(self._is_open())

    def test_escape_closes_the_popup_without_touching_focus(self):
        self.page.dblclick('.er-node[data-name="users"]')
        self.page.wait_for_timeout(100)
        self.page.click('#btn-help')
        self.assertTrue(self._is_open())
        self.page.keyboard.press('Escape')
        self.assertFalse(self._is_open())
        # focus survived: only the popup consumed this Esc
        self.assertEqual(self.page.evaluate('focusedTable'), 'users')

    def test_outside_click_closes_the_popup(self):
        self.page.click('#btn-help')
        self.assertTrue(self._is_open())
        self.page.click('#er-svg', position={'x': 5, 'y': 5})
        self.assertFalse(self._is_open())

    def test_manual_link_targets_the_hosted_manual(self):
        href = self.page.get_attribute('#help-menu .help-link', 'href')
        self.assertEqual(href, 'https://orapli.github.io/erdscope/manual.html')
        self.assertEqual(
            self.page.get_attribute('#help-menu .help-link', 'target'), '_blank')


# ── Auto-tidy layout quality acceptance fixtures ─────────────────────────────
def _build_html_wide_fanout():
    # one hub, 10 direct children with unequal (increasing) name widths, and
    # one depth-2 grandchild off the first child — exercises gridLayout's
    # bounded row-width candidates on a shallow, wide fan-out that used to
    # wrap into extra vertical bands even when a wider single row would
    # have fit the viewport just fine.
    children = ['c_a', 'c_bb', 'c_ccc', 'c_dddd', 'c_eeeee',
                'c_ffffff', 'c_ggggggg', 'c_hhhhhhhh', 'c_iiiiiiiii', 'c_jjjjjjjjjj']
    table_rows = [('hub', '')] + [(c, '') for c in children] + [('grandchild', '')]
    col_rows = [_col('hub', 'id', key='PRI')]
    fk_rows = []
    for c in children:
        col_rows.append(_col(c, 'id', key='PRI'))
        col_rows.append(_col(c, 'hub_id', key='MUL'))
        fk_rows.append((c, 'hub_id', 'hub'))
    col_rows.append(_col('grandchild', 'id', key='PRI'))
    col_rows.append(_col('grandchild', 'parent_id', key='MUL'))
    fk_rows.append(('grandchild', 'parent_id', children[0]))
    index_rows = [('hub', 'PRIMARY', 0, 1, 'id')]
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, index_rows)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'wide_fanout.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture')
    return out


def _build_html_moderate_fanout():
    # Sol review: the 10-child _build_html_wide_fanout() above always needs
    # ~1960px for one row — wider than even the MAX_ROW_W(1700) ceiling —
    # so EVERY row-width policy (1/1.6/'max') is capped to the same 2
    # sub-rows regardless of which one wins; the candidate search can't
    # actually change the outcome for that fixture, so it never proves the
    # search is doing anything. This fixture is deliberately smaller: one
    # hub, 4 children each ~354px wide (a moderately-long extra varchar
    # column keeps them well above the MIN_W floor without any exotic
    # tuning) — natural row width ~1538px, comfortably UNDER MAX_ROW_W, so
    # a wide-enough candidate CAN fit them in one row while the narrow
    # (policy=1) target still wraps them into 2. See the paired test below,
    # which picks a viewport where the 1-row candidate also scores BETTER
    # (not just different) — a short, wide viewport, where the 2-row
    # layout's extra height is the binding constraint rather than either
    # layout's width.
    children = ['c_alpha', 'c_bravo', 'c_charlie', 'c_delta']
    table_rows = [('hub', '')] + [(c, '') for c in children]
    col_rows = [_col('hub', 'id', key='PRI')]
    fk_rows = []
    for c in children:
        col_rows.append(_col(c, 'id', key='PRI'))
        col_rows.append(_col(c, 'hub_id', key='MUL'))
        col_rows.append(_col(c, 'a_moderately_long_descriptive_name', dtype='varchar', ctype='varchar(255)'))
        fk_rows.append((c, 'hub_id', 'hub'))
    index_rows = [('hub', 'PRIMARY', 0, 1, 'id')]
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, index_rows)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'moderate_fanout.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture')
    return out


def _build_html_many_isolated():
    # the star schema (TABLE_ROWS) plus 20 isolated tables — enough to
    # expose the old single-unbounded-column behavior in gridLayout's
    # `singles` placement.
    names = [f'iso_{i:02d}' for i in range(20)]
    table_rows = TABLE_ROWS + [(n, '') for n in names]
    col_rows = COL_ROWS + [_col(n, 'id', key='PRI') for n in names]
    tables = erd.mysql_ir(table_rows, col_rows, FK_ROWS, INDEX_ROWS)
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'many_isolated.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_fixture')
    return out


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestIncrementalIsolatedColumnWraps(unittest.TestCase):
    """Regression: layoutAll's incremental isolated-column continuation (the
    'placedIsolated' branch) used to measure the wrap threshold against the
    bbox of the WHOLE display set, which always includes the column itself
    — making `ciy1-ciy0 > diagramH*1.5` mathematically unsatisfiable, so the
    column grew straight down forever no matter how many isolated tables
    were checked in one at a time. The threshold must be measured against
    the connected (edged) tables' own bbox instead."""

    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_many_isolated()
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

    CHECKBOX = '.table-item:has(.tname:text-is("{0}")) input[type=checkbox]'

    def test_many_one_at_a_time_additions_eventually_start_a_new_column(self):
        page = self.browser.new_page()
        try:
            page.goto(self.html_path.as_uri())
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.wait_for_timeout(50)
            page.evaluate('localStorage.clear()')
            page.reload()
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            page.click('#btn-none')
            for name in ('users', 'posts', 'comments', 'likes', 'audit_logs'):
                page.click(self.CHECKBOX.format(name))
            page.reload()  # persisted state -> fresh gridLayout of the connected group
            page.wait_for_function('typeof nodePos.users !== "undefined"')
            names = [f'iso_{i:02d}' for i in range(20)]
            for name in names:
                page.click(self.CHECKBOX.format(name))  # each its own incremental layoutAll() pass
                page.wait_for_timeout(20)
            names_js = '[' + ','.join(f'"{n}"' for n in names) + ']'
            xs = page.evaluate(f'''() => {names_js}.map(t => nodePos[t].x)''')
            distinct_cols = len(set(xs))
            self.assertGreater(distinct_cols, 1,
                f'20 one-at-a-time isolated additions should eventually wrap into a new '
                f'column instead of stacking into one unbounded column, got x values {set(xs)}')
            # each column should hold SEVERAL tables, not just one — a fix
            # that only stops the FIRST column's growth without ever
            # continuing to fill a later one would degenerate into "one
            # column per table" (still >1 distinct x, but for the wrong
            # reason), so also assert a bounded column count.
            self.assertLess(distinct_cols, len(names) / 2,
                f'columns should hold multiple tables each, not one table per column, '
                f'got {distinct_cols} distinct columns for {len(names)} tables')
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestAutoTidyLayoutQuality(unittest.TestCase):
    """Acceptance fixtures for the bounded row-width candidate selection,
    the multi-column isolated-table shelf, and their interaction with
    group-obstacle resolution and viewport fitting."""

    @classmethod
    def setUpClass(cls):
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

    def _open(self, path):
        page = self.browser.new_page()
        page.goto(path.as_uri())
        page.wait_for_function('typeof nodePos !== "undefined" && Object.keys(nodePos).length > 0')
        page.wait_for_timeout(50)
        return page

    def _boxes(self, page):
        return page.evaluate('''() => {
            const out = {};
            for (const t of getDisplayTables()) {
                const p = nodePos[t], s = nodeSize[t];
                out[t] = {x0:p.x-s.w/2, y0:p.y-s.h/2, x1:p.x+s.w/2, y1:p.y+s.h/2};
            }
            return out;
        }''')

    def _assert_no_overlap(self, boxes, msg=''):
        names = list(boxes)
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                a, b = boxes[names[i]], boxes[names[j]]
                separated = (a['x1'] <= b['x0'] or b['x1'] <= a['x0'] or
                             a['y1'] <= b['y0'] or b['y1'] <= a['y0'])
                self.assertTrue(separated, f'{names[i]} and {names[j]} overlap {msg}: {a} vs {b}')

    def test_wide_shallow_fanout_avoids_excess_wrapping_and_fits_well(self):
        # 10 direct children at MIN_W each need ~1960px in one row — wider
        # than even the MAX_ROW_W ceiling, so 2 physical sub-rows is the
        # correct, necessary outcome here (not a bug); what the bounded
        # candidate selection must still guarantee is that it never wraps
        # into MORE than that, and that the winning candidate's fit scale
        # (the actual selection metric, exposed via the pure helpers added
        # alongside gridLayout) is reasonably high, not "compact but tiny".
        #
        # The row-width candidate search only runs for an explicit ↺ or an
        # Auto-tidy-driven relayout (Sol review: gridLayout's initial-load
        # path stays on the cheap single-pass policy, matching the work
        # order's own scope of "Auto-tidy and the ↺ re-layout action") — so
        # this must click ↺ rather than just reading the as-loaded positions.
        page = self._open(_build_html_wide_fanout())
        try:
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(100)
            boxes = self._boxes(page)
            self._assert_no_overlap(boxes)
            children_y = {round(boxes[t]['y0']) for t in boxes if t.startswith('c_')}
            self.assertLessEqual(len(children_y), 2,
                'a hub with only one BFS depth of direct children must not wrap into '
                f'more than 2 physical sub-rows, got y0 values {children_y}')
            fit_scale = page.evaluate('''() => {
                const tables = getDisplayTables();
                const bbox = layoutBBoxOf(tables);
                const r = document.querySelector('svg').getBoundingClientRect();
                return fitScaleFor(bbox, r, tables.length);
            }''')
            self.assertGreater(fit_scale, 0.3,
                f'the chosen candidate should fit the viewport reasonably well, got scale {fit_scale}')
        finally:
            page.close()

    def test_adaptive_search_picks_a_wider_better_fitting_candidate(self):
        # Sol review: directly proves the candidate search changes the
        # outcome and improves it, using _build_html_moderate_fanout() (see
        # its docstring for why the 10-child fixture above can't show this)
        # and a short, wide viewport where a 2-row layout's extra height —
        # not either layout's width — is the binding constraint.
        page = self.browser.new_page(viewport={'width': 2200, 'height': 450})
        try:
            page.goto(_build_html_moderate_fanout().as_uri())
            page.wait_for_function('typeof nodePos !== "undefined" && Object.keys(nodePos).length > 0')
            page.wait_for_timeout(50)

            def fit_scale_and_rows():
                info = page.evaluate('''() => {
                    const tables = getDisplayTables();
                    const bbox = layoutBBoxOf(tables);
                    const r = document.querySelector('svg').getBoundingClientRect();
                    return {fitScale: fitScaleFor(bbox, r, tables.length)};
                }''')
                pos = page.evaluate('({...nodePos})')
                ys = {round(pos[t]['y']) for t in ('c_alpha', 'c_bravo', 'c_charlie', 'c_delta')}
                return info['fitScale'], len(ys)

            # as-loaded = the non-adaptive single-pass policy (initial load
            # doesn't use the candidate search — see the scoping test above)
            non_adaptive_fit, non_adaptive_rows = fit_scale_and_rows()
            self.assertEqual(non_adaptive_rows, 2,
                'test setup: the narrow non-adaptive policy should wrap these 4 wide '
                f'children into 2 sub-rows, got {non_adaptive_rows}')

            viewer_ui.click(page, '#btn-reset')  # ↺: explicitly requests the adaptive candidate search
            page.wait_for_timeout(100)
            adaptive_fit, adaptive_rows = fit_scale_and_rows()
            self.assertEqual(adaptive_rows, 1,
                'the adaptive search should find the single-row candidate that fits this '
                f'wide-but-short viewport, got {adaptive_rows} rows')
            self.assertGreater(adaptive_fit, non_adaptive_fit,
                f'the adaptive candidate (fit={adaptive_fit}) should score strictly better '
                f'than the non-adaptive one (fit={non_adaptive_fit}) it was chosen over')
        finally:
            page.close()

    def test_many_isolated_tables_wrap_into_multiple_columns(self):
        page = self._open(_build_html_many_isolated())
        try:
            boxes = self._boxes(page)
            self._assert_no_overlap(boxes)
            iso_x = [round(boxes[t]['x0']) for t in boxes if t.startswith('iso_')]
            distinct_cols = len(set(iso_x))
            self.assertGreater(distinct_cols, 1,
                '20 isolated tables should wrap into more than one column, '
                f'got a single column (x values: {set(iso_x)})')
            iso_top = min(boxes[t]['y0'] for t in boxes if t.startswith('iso_'))
            iso_bottom = max(boxes[t]['y1'] for t in boxes if t.startswith('iso_'))
            connected_top = min(boxes[t]['y0'] for t in boxes if not t.startswith('iso_'))
            connected_bottom = max(boxes[t]['y1'] for t in boxes if not t.startswith('iso_'))
            self.assertLess(iso_bottom - iso_top, (connected_bottom - connected_top) * 2.5,
                'the isolated shelf should not be dramatically taller than the connected '
                'component beside it once it has wrapped into columns')
        finally:
            page.close()

    def test_mixed_graph_isolated_shelf_does_not_overlap_component(self):
        page = self._open(_build_html_many_isolated())
        try:
            boxes = self._boxes(page)
            connected_x1 = max(boxes[t]['x1'] for t in boxes if not t.startswith('iso_'))
            for t in boxes:
                if t.startswith('iso_'):
                    self.assertGreaterEqual(boxes[t]['x0'], connected_x1,
                        f'{t} (isolated) must not overlap the connected component')
        finally:
            page.close()

    def test_tall_and_wide_nodes_still_produce_a_clean_layout(self):
        page = self._open(_build_html_demo_grouped())
        try:
            viewer_ui.click(page, '#colmode-group [data-cm="0"]')   # All columns
            viewer_ui.click(page, '#namemode-group [data-nm="2"]')  # Logical names
            viewer_ui.select(page, '#max-rows', '30')
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(100)
            boxes = self._boxes(page)
            self._assert_no_overlap(boxes, 'in All-columns/Logical-name/30-row mode')
            r = page.evaluate("document.querySelector('svg').getBoundingClientRect()")
            view = page.evaluate('({vx, vy, vs})')
            for name, b in boxes.items():
                sx0 = b['x0'] * view['vs'] + view['vx']
                sy0 = b['y0'] * view['vs'] + view['vy']
                sx1 = b['x1'] * view['vs'] + view['vx']
                sy1 = b['y1'] * view['vs'] + view['vy']
                self.assertGreaterEqual(sx0, -25, f'{name} left edge should be within the fitted viewport')
                self.assertGreaterEqual(sy0, -25, f'{name} top edge should be within the fitted viewport')
                self.assertLessEqual(sx1, r['width'] + 25, f'{name} right edge should be within the fitted viewport')
                self.assertLessEqual(sy1, r['height'] + 25, f'{name} bottom edge should be within the fitted viewport')
        finally:
            page.close()

    def test_layout_is_deterministic_across_reloads(self):
        # exercises the adaptive candidate search specifically (via ↺) on
        # both sides of the reload, since that's the new code whose
        # determinism actually needs proving — the non-adaptive single-pass
        # path was already trivially deterministic before this feature.
        page = self._open(_build_html_wide_fanout())
        try:
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(100)
            before = page.evaluate('({...nodePos})')
            page.evaluate('localStorage.clear()')
            page.reload()
            page.wait_for_function('typeof nodePos !== "undefined" && Object.keys(nodePos).length > 0')
            page.wait_for_timeout(50)
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(100)
            after = page.evaluate('({...nodePos})')
            self.assertEqual(set(before), set(after))
            for t in before:
                self.assertAlmostEqual(before[t]['x'], after[t]['x'], delta=0.5,
                    msg=f'{t}.x should be identical across two full layouts of the same data')
                self.assertAlmostEqual(before[t]['y'], after[t]['y'], delta=0.5,
                    msg=f'{t}.y should be identical across two full layouts of the same data')
        finally:
            page.close()

    def test_groups_hidden_makes_resolve_group_obstacles_a_noop(self):
        page = self._open(_build_html_with_groups())
        try:
            self.assertTrue(page.evaluate('showGroups'), 'groups should be visible by default')
            viewer_ui.click(page, '#btn-groups')  # hide groups
            self.assertFalse(page.evaluate('showGroups'))
            setup = page.evaluate('''() => {
                const bbox = groupFrameBBox(GROUPS[0].tables, new Set(getDisplayTables()));
                nodePos.audit_logs = {x: (bbox.x0 + bbox.x1) / 2, y: (bbox.y0 + bbox.y1) / 2};
                return {...nodePos.audit_logs};
            }''')
            page.evaluate("resolveGroupObstacles(['audit_logs'])")
            after = page.evaluate('({...nodePos.audit_logs})')
            self.assertEqual(setup, after,
                'resolveGroupObstacles must not move a node for a hidden group frame')
        finally:
            page.close()

    def test_groups_visible_no_overlap_after_full_layout(self):
        page = self._open(_build_html_demo_grouped())
        try:
            self.assertTrue(page.evaluate('showGroups'))
            boxes = self._boxes(page)
            self._assert_no_overlap(boxes, 'with groups visible')
            hits = page.evaluate('''() => {
                const bbox = groupFrameBBox(GROUPS[0].tables, new Set(getDisplayTables()));
                const members = new Set(GROUPS[0].tables);
                return getDisplayTables().filter(t => !members.has(t)).some(t => {
                    const p = nodePos[t], s = nodeSize[t];
                    const x0=p.x-s.w/2, y0=p.y-s.h/2, x1=p.x+s.w/2, y1=p.y+s.h/2;
                    return x0 < bbox.x1 && x1 > bbox.x0 && y0 < bbox.y1 && y1 > bbox.y0;
                });
            }''')
            self.assertFalse(hits, 'no non-member table should intersect the visible group frame')
        finally:
            page.close()

    def test_pick_best_candidate_prefers_overlap_free_over_better_fit(self):
        # pickBestLayoutCandidate is a pure function over plain data, so this
        # exercises it directly with hand-crafted candidates rather than
        # trying to construct a real schema that reproduces a specific
        # ranking outcome.
        page = self._open(_build_html())
        try:
            result = page.evaluate('''() => {
                const candidates = [
                    {snap: {}, fitScale: 0.9, overlap: true,  edgeLen: 50},
                    {snap: {}, fitScale: 0.3, overlap: false, edgeLen: 200},
                ];
                return pickBestLayoutCandidate(candidates) === candidates[1];
            }''')
            self.assertTrue(result,
                'an overlap-free candidate should always beat one with better fit/edge but overlap')
        finally:
            page.close()

    def test_pick_best_candidate_falls_back_to_first_when_all_overlap(self):
        # Pure-function fallback test: if pickBestLayoutCandidate is ever
        # handed candidates that ALL still overlap (in practice this should
        # be rare-to-never now that runPass tries resolveResidualOverlaps
        # first — see the next test — but the picker itself must still
        # degrade sanely if that correction couldn't fully clear things),
        # it must not just return whichever scored best fit/edge among
        # several bad options — it should fall back to the first/
        # traditional candidate.
        page = self._open(_build_html())
        try:
            result = page.evaluate('''() => {
                const candidates = [
                    {snap: {}, fitScale: 0.5, overlap: true, edgeLen: 100},
                    {snap: {}, fitScale: 0.9, overlap: true, edgeLen: 50},
                    {snap: {}, fitScale: 0.3, overlap: true, edgeLen: 200},
                ];
                return pickBestLayoutCandidate(candidates) === candidates[0];
            }''')
            self.assertTrue(result,
                'with every candidate overlapping, the picker should fall back to the first '
                '(traditional) candidate rather than whichever merely scored best among bad ones')
        finally:
            page.close()

    def test_resolve_residual_overlaps_clears_a_node_node_conflict(self):
        # Sol review: falling back to the first candidate when every
        # candidate overlaps isn't actually "safe" if that first candidate
        # ALSO overlaps — runPass now tries a bounded, deterministic
        # correction (mirroring resolveGroupObstacles' own down/right/left
        # least-travel push, but for node-node conflicts) before scoring.
        # This exercises that correction directly against a manufactured
        # conflict, the same way the existing resolveGroupObstacles tests do.
        page = self._open(_build_html())
        try:
            result = page.evaluate('''() => {
                const [a, b] = getDisplayTables();
                const sa = nodeSize[a], sb = nodeSize[b];
                nodePos[b] = {x: nodePos[a].x, y: nodePos[a].y}; // force a direct overlap
                resolveResidualOverlaps([a, b]);
                const pa = nodePos[a], pb = nodePos[b];
                return Math.abs(pa.x-pb.x) < (sa.w+sb.w)/2 && Math.abs(pa.y-pb.y) < (sa.h+sb.h)/2;
            }''')
            self.assertFalse(result, 'resolveResidualOverlaps should clear a direct node-node conflict')
        finally:
            page.close()

    def test_resolve_residual_overlaps_never_moves_a_group_member(self):
        # Sol review (3rd pass): the correction must never move a group
        # member — moving one would shift that group's own frame bbox,
        # which could newly enclose some OTHER, previously-fine non-member,
        # a problem this pass has no way to notice or fix. When a member
        # overlaps a non-member, only the non-member should move.
        page = self._open(_build_html_with_groups())
        try:
            result = page.evaluate('''() => {
                const before = {...nodePos.posts};  // posts is a "content" group member
                const sa = nodeSize.posts, sb = nodeSize.audit_logs;
                nodePos.audit_logs = {x: nodePos.posts.x, y: nodePos.posts.y};
                resolveResidualOverlaps(['posts', 'audit_logs']);
                const after = {...nodePos.posts};
                const pa = nodePos.posts, pb = nodePos.audit_logs;
                const stillOverlap = Math.abs(pa.x-pb.x) < (sa.w+sb.w)/2 && Math.abs(pa.y-pb.y) < (sa.h+sb.h)/2;
                return {memberUnmoved: before.x===after.x && before.y===after.y, stillOverlap};
            }''')
            self.assertTrue(result['memberUnmoved'], 'a group member must never be moved by resolveResidualOverlaps')
            self.assertFalse(result['stillOverlap'], 'the non-member should be pushed clear of the member instead')
        finally:
            page.close()

    def test_resolve_residual_overlaps_separates_three_nodes_at_the_same_point(self):
        # Sol review: explicitly requested a multi-node-at-one-point case,
        # not just a single overlapping pair.
        page = self._open(_build_html_with_multiple_isolated_tables())
        try:
            result = page.evaluate('''() => {
                const names = ['settings_a', 'settings_b', 'settings_c'];
                const p0 = {...nodePos[names[0]]};
                names.forEach(n => { nodePos[n] = {x: p0.x, y: p0.y}; });
                resolveResidualOverlaps(names);
                const overlaps = [];
                for (let i = 0; i < names.length; i++) {
                    for (let j = i+1; j < names.length; j++) {
                        const a = names[i], b = names[j];
                        const pa = nodePos[a], pb = nodePos[b], sa = nodeSize[a], sb = nodeSize[b];
                        if (Math.abs(pa.x-pb.x) < (sa.w+sb.w)/2 && Math.abs(pa.y-pb.y) < (sa.h+sb.h)/2)
                            overlaps.push([a, b]);
                    }
                }
                return overlaps;
            }''')
            self.assertEqual(result, [], f'three nodes stacked at the same point should all separate, still overlapping: {result}')
        finally:
            page.close()

    def test_any_non_member_in_group_frame_detects_intrusion(self):
        page = self._open(_build_html_with_groups())
        try:
            result = page.evaluate('''() => {
                const bbox = groupFrameBBox(GROUPS[0].tables, new Set(getDisplayTables()));
                nodePos.audit_logs = {x: (bbox.x0+bbox.x1)/2, y: (bbox.y0+bbox.y1)/2};
                const inside = anyNonMemberInGroupFrame(['audit_logs']);
                nodePos.audit_logs = {x: bbox.x1 + 500, y: bbox.y0};
                const outside = anyNonMemberInGroupFrame(['audit_logs']);
                return {inside, outside};
            }''')
            self.assertTrue(result['inside'], 'a non-member sitting inside the frame bbox should be detected')
            self.assertFalse(result['outside'], 'a non-member well clear of the frame should not be flagged')
        finally:
            page.close()

    def test_evacuate_overlapping_tables_guarantees_no_overlap(self):
        # last-resort fallback: if the bounded correction still leaves an
        # overlap, evacuation must unconditionally clear it.
        page = self._open(_build_html_with_multiple_isolated_tables())
        try:
            result = page.evaluate('''() => {
                const a = 'settings_a', b = 'settings_b';
                nodePos[b] = {x: nodePos[a].x, y: nodePos[a].y};
                evacuateOverlappingTables([a, b]);
                const pa = nodePos[a], pb = nodePos[b], sa = nodeSize[a], sb = nodeSize[b];
                return Math.abs(pa.x-pb.x) < (sa.w+sb.w)/2 && Math.abs(pa.y-pb.y) < (sa.h+sb.h)/2;
            }''')
            self.assertFalse(result, 'evacuateOverlappingTables must guarantee the pair no longer overlaps')
        finally:
            page.close()

    def test_evacuate_overlapping_tables_never_moves_a_group_member(self):
        page = self._open(_build_html_with_groups())
        try:
            result = page.evaluate('''() => {
                const before = {...nodePos.posts};
                nodePos.audit_logs = {x: nodePos.posts.x, y: nodePos.posts.y};
                evacuateOverlappingTables(['posts', 'audit_logs']);
                const after = {...nodePos.posts};
                return before.x===after.x && before.y===after.y;
            }''')
            self.assertTrue(result, 'evacuateOverlappingTables must never move a group member')
        finally:
            page.close()

    def test_resolve_residual_overlaps_resolves_members_of_two_different_groups(self):
        # Sol review (5th pass): resolveGroupObstacles() only protects the
        # ONE group it's currently resolving obstacles for — a member of a
        # DIFFERENT group can legitimately be pushed while clearing some
        # other group's frame, and that push has no awareness of the other
        # group's own frame/members. Every groups fixture before this one
        # had exactly one group, so a member-of-A vs member-of-B conflict
        # was never exercised — and the earlier "never move any member"
        # blanket rule would have left BOTH tables permanently stuck.
        page = self._open(_build_html_with_two_groups())
        try:
            result = page.evaluate('''() => {
                // 'posts' is a member of group "alpha", 'comments' of group "beta"
                const sa = nodeSize.posts, sb = nodeSize.comments;
                nodePos.comments = {x: nodePos.posts.x, y: nodePos.posts.y};
                resolveResidualOverlaps(['posts', 'comments']);
                const pa = nodePos.posts, pb = nodePos.comments;
                return Math.abs(pa.x-pb.x) < (sa.w+sb.w)/2 && Math.abs(pa.y-pb.y) < (sa.h+sb.h)/2;
            }''')
            self.assertFalse(result,
                'two members of DIFFERENT groups overlapping must still be resolved — '
                'there is no non-member alternative for this conflict, so one of them has to move')
        finally:
            page.close()

    def test_evacuate_overlapping_tables_resolves_members_of_two_different_groups(self):
        # same gap as above, for the last-resort evacuation fallback: if
        # EVERY offender is a group member (no non-member anywhere in the
        # tangle), evacuating nothing would leave the overlap unresolved.
        page = self._open(_build_html_with_two_groups())
        try:
            result = page.evaluate('''() => {
                const sa = nodeSize.posts, sb = nodeSize.comments;
                nodePos.comments = {x: nodePos.posts.x, y: nodePos.posts.y};
                evacuateOverlappingTables(['posts', 'comments']);
                const pa = nodePos.posts, pb = nodePos.comments;
                return Math.abs(pa.x-pb.x) < (sa.w+sb.w)/2 && Math.abs(pa.y-pb.y) < (sa.h+sb.h)/2;
            }''')
            self.assertFalse(result,
                'with no non-member offender available at all, evacuateOverlappingTables '
                'must still resolve the conflict by evacuating a member rather than giving up')
        finally:
            page.close()

    def test_evacuate_overlapping_tables_resolves_disjoint_conflicts_independently(self):
        # Sol review (6th pass): the previous fix only fell back to
        # evacuating members when there was NO non-member ANYWHERE in the
        # whole offender set — so one unrelated member-vs-non-member
        # conflict elsewhere in the same candidate could mask a completely
        # separate member-vs-member conflict, leaving it unresolved. Forces
        # both kinds of conflict to coexist (in unrelated spots) and
        # asserts BOTH get resolved, independently of each other.
        page = self._open(_build_html_with_two_groups())
        try:
            result = page.evaluate('''() => {
                const overlaps = (a, b) => {
                    const pa = nodePos[a], pb = nodePos[b], sa = nodeSize[a], sb = nodeSize[b];
                    return Math.abs(pa.x-pb.x) < (sa.w+sb.w)/2 && Math.abs(pa.y-pb.y) < (sa.h+sb.h)/2;
                };
                // pair 1: two members of DIFFERENT groups (alpha vs beta) — no
                // non-member alternative for this specific pair
                nodePos.comments = {...nodePos.posts};
                // pair 2, elsewhere entirely: a member vs. a non-member — DOES
                // have a non-member alternative, which must not "leak" into
                // pair 1's resolution
                nodePos.users = {...nodePos.likes};
                evacuateOverlappingTables(['posts', 'comments', 'likes', 'users']);
                return {pair1: overlaps('posts', 'comments'), pair2: overlaps('likes', 'users')};
            }''')
            self.assertFalse(result['pair1'],
                'a member-vs-member conflict must resolve even when an unrelated '
                'member-vs-non-member conflict exists elsewhere in the same candidate')
            self.assertFalse(result['pair2'], 'the unrelated member-vs-non-member conflict should also resolve')
        finally:
            page.close()

    def test_resolve_residual_overlaps_still_prefers_a_non_member_when_available(self):
        # regression guard alongside the fix above: in a MIXED conflict
        # (one member, one non-member), the non-member must still be the
        # one that moves — this is _build_html_with_groups' existing
        # single-group behavior and must not regress now that member-vs-
        # member conflicts are also resolvable.
        page = self._open(_build_html_with_two_groups())
        try:
            result = page.evaluate('''() => {
                const before = {...nodePos.posts};  // group member
                nodePos.users = {x: nodePos.posts.x, y: nodePos.posts.y};  // ungrouped
                resolveResidualOverlaps(['posts', 'users']);
                const after = {...nodePos.posts};
                return before.x===after.x && before.y===after.y;
            }''')
            self.assertTrue(result,
                'a member vs. a non-member conflict should still move the non-member, not the member')
        finally:
            page.close()

    def test_initial_load_and_focus_entry_skip_the_adaptive_candidate_search(self):
        # Sol review: the row-width candidate search (item 2) is scoped to
        # explicit Auto-tidy relayouts and ↺ only, per the work order's own
        # objective statement ("Auto-tidy and the ↺ re-layout action") — NOT
        # gridLayout's every caller. Verify gridLayout is actually invoked
        # with adaptive=false (3rd arg falsy) for initial load and for
        # entering focus mode, and with adaptive=true only via ↺/Auto-tidy.
        page = self._open(_build_html())
        try:
            page.evaluate('''() => {
                window.__calls = [];
                window.__orig = gridLayout;
                gridLayout = function(...args) { window.__calls.push(!!args[2]); return window.__orig(...args); };
            }''')
            page.dblclick('[data-name="users"]')  # enter focus mode
            page.wait_for_timeout(100)
            viewer_ui.click(page, '#btn-reset')  # ↺ while focused
            page.wait_for_timeout(100)
            calls = page.evaluate('window.__calls')
            self.assertEqual(calls, [False, True],
                f'expected [focus-entry(non-adaptive), reset(adaptive)], got {calls}')
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestAutoTidyBoundedBehavior(unittest.TestCase):
    """↺ (re-layout) must perform exactly one full layout and always fit
    regardless of Auto-tidy state; Auto-tidy itself must skip a global
    re-layout when neither the display set nor any node's size actually
    changed, while still reacting to a genuine change."""

    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _wrap_gridlayout_counter(self):
        self.page.evaluate('''() => {
            window.__gridLayoutCalls = 0;
            window.__origGridLayout = gridLayout;
            gridLayout = function(...args) {
                window.__gridLayoutCalls++;
                return window.__origGridLayout(...args);
            };
        }''')

    def test_reset_does_exactly_one_layout_and_fits_with_autotidy_off(self):
        self.assertFalse(self.page.evaluate('autoLayout'))
        self._wrap_gridlayout_counter()
        self.page.evaluate('vx=-99999; vy=-99999; vs=3; setTransform();')
        viewer_ui.click(self.page, '#btn-reset')
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.evaluate('window.__gridLayoutCalls'), 1,
            '↺ should perform exactly one full layout')
        after = self.page.evaluate('({vx, vy, vs})')
        self.assertNotEqual(after['vs'], 3,
            '↺ must always fit the viewport, even with Auto-tidy off')

    def test_reset_does_exactly_one_layout_and_fits_with_autotidy_on(self):
        viewer_ui.click(self.page, '#btn-autolayout')
        self.assertTrue(self.page.evaluate('autoLayout'))
        self._wrap_gridlayout_counter()
        self.page.evaluate('vx=-99999; vy=-99999; vs=3; setTransform();')
        viewer_ui.click(self.page, '#btn-reset')
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.evaluate('window.__gridLayoutCalls'), 1,
            '↺ should perform exactly one full layout, not once here and again via Auto-tidy')
        after = self.page.evaluate('({vx, vy, vs})')
        self.assertNotEqual(after['vs'], 3,
            '↺ must always fit the viewport with Auto-tidy on too')

    def test_autotidy_on_skips_relayout_when_nothing_changed(self):
        viewer_ui.click(self.page, '#btn-autolayout')
        self.assertTrue(self.page.evaluate('autoLayout'))
        self.page.wait_for_timeout(50)
        self._wrap_gridlayout_counter()
        self.page.click('#btn-all')  # everything is already displayed -> no genuine change
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('window.__gridLayoutCalls'), 0,
            'Auto-tidy must not re-layout when neither the display set nor node sizes changed')

    def test_autotidy_on_still_reacts_to_a_real_display_change(self):
        viewer_ui.click(self.page, '#btn-autolayout')
        self.assertTrue(self.page.evaluate('autoLayout'))
        self.page.wait_for_timeout(50)
        self._wrap_gridlayout_counter()
        self.page.locator('.table-item:has(.tname:text-is("likes")) input[type=checkbox]').uncheck()
        self.page.wait_for_timeout(50)
        self.assertGreaterEqual(self.page.evaluate('window.__gridLayoutCalls'), 1,
            'Auto-tidy should still re-layout for a genuine display-set change')

    def test_autotidy_on_reacts_to_a_per_node_column_toggle(self):
        # Sol review: the per-node ▤ column-mode cycle used to call
        # renderDiagram() directly, bypassing refreshView() entirely, so
        # Auto-tidy never noticed that one table's size had changed.
        viewer_ui.click(self.page, '#btn-autolayout')
        self.assertTrue(self.page.evaluate('autoLayout'))
        self.page.wait_for_timeout(50)
        self._wrap_gridlayout_counter()
        self.page.click('[data-name="posts"] .n-mode')
        self.page.wait_for_timeout(50)
        self.assertGreaterEqual(self.page.evaluate('window.__gridLayoutCalls'), 1,
            'Auto-tidy should re-layout when a per-table column-mode toggle changes that '
            "table's size, matching the toolbar's own colMode/nameMode/max-rows behavior")

    def test_autotidy_off_keeps_positions_on_a_per_node_column_toggle(self):
        # the flip side of the above: with Auto-tidy off (the default), the
        # ▤ toggle must still behave exactly as before — resize in place,
        # keep every other position untouched.
        self.assertFalse(self.page.evaluate('autoLayout'))
        before = self.page.evaluate('({...nodePos})')
        self.page.click('[data-name="posts"] .n-mode')
        self.page.wait_for_timeout(50)
        after = self.page.evaluate('({...nodePos})')
        self.assertEqual(before, after,
            'Auto-tidy OFF: a per-table column-mode toggle must not move any node')


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestLayoutOrientation(unittest.TestCase):
    """Layout selector foundation: state, UI, persistence, overview-only
    scope, independence from relation Direction. Only Vertical is selectable
    today; Auto/Horizontal stay disabled (Coming later) until their engines
    land. State still round-trips all three values for forward compatibility.
    """

    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html()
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

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)
        # clean LS so prior tests in the same origin cannot leak orientation
        self.page.evaluate('localStorage.clear()')
        self.page.reload()
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(50)

    def tearDown(self):
        self.page.close()

    def _set_orientation_state(self, lo):
        """Set layoutOrientation without going through the (partially disabled) UI."""
        self.page.evaluate('''(lo) => {
            layoutOrientation = normalizeLayoutOrientation(lo);
            saveState();
            updateLayoutOrientationUI();
        }''', lo)

    def test_default_is_vertical_and_invalid_falls_back(self):
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'vertical')
        self.assertTrue(self.page.evaluate(
            "document.querySelector('.lo-btn[data-lo=\"vertical\"]').classList.contains('active')"))
        # corrupt / unknown stored values must not crash and must become vertical
        self.page.evaluate('''() => {
            localStorage.setItem(LS('lo'), 'sideways');
            loadState();
            updateLayoutOrientationUI();
        }''')
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'vertical')
        self.page.evaluate('''() => {
            localStorage.setItem(LS('lo'), '');
            loadState();
        }''')
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'vertical')
        self.page.evaluate('''() => {
            localStorage.removeItem(LS('lo'));
            loadState();
        }''')
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'vertical')

    def test_all_three_layout_options_are_enabled_in_overview(self):
        self.assertTrue(self.page.evaluate('LAYOUT_ORIENTATION_IMPLEMENTED.auto'))
        self.assertTrue(self.page.evaluate('LAYOUT_ORIENTATION_IMPLEMENTED.horizontal'))
        self.assertTrue(self.page.evaluate('LAYOUT_ORIENTATION_IMPLEMENTED.vertical'))
        for lo in ('auto', 'vertical', 'horizontal'):
            self.assertFalse(self.page.evaluate(
                f"document.querySelector('.lo-btn[data-lo=\"{lo}\"]').disabled"),
                f'{lo} must be enabled in overview')
        viewer_ui.click(self.page, '.lo-btn[data-lo="auto"]')
        self.page.wait_for_timeout(80)
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'auto')
        viewer_ui.click(self.page, '.lo-btn[data-lo="horizontal"]')
        self.page.wait_for_timeout(80)
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'horizontal')

    def test_localstorage_round_trips_orientation(self):
        self._set_orientation_state('horizontal')
        self.assertEqual(self.page.evaluate('localStorage.getItem(LS("lo"))'), 'horizontal')
        self.page.reload()
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'horizontal')
        self.assertTrue(self.page.evaluate(
            "document.querySelector('.lo-btn[data-lo=\"horizontal\"]').classList.contains('active')"))
        self.assertFalse(self.page.evaluate(
            "document.querySelector('.lo-btn[data-lo=\"horizontal\"]').disabled"),
            'implemented Horizontal must be enabled in overview')

    def test_named_view_save_ui_and_select_round_trip_lo(self):
        self._set_orientation_state('auto')
        before_pos = self.page.evaluate('JSON.parse(JSON.stringify(nodePos))')
        # Save via the real Views UI (prompt → localStorage views map)
        self.page.once('dialog', lambda d: d.accept('lo-view-a'))
        viewer_ui.click(self.page, '#view-save')
        self.page.wait_for_timeout(50)
        stored = self.page.evaluate(
            "JSON.parse(localStorage.getItem(LS('views')) || '{}')['lo-view-a']")
        self.assertIsNotNone(stored)
        self.assertEqual(stored.get('lo'), 'auto')
        self.assertIn('dir', stored)

        # mutate state, then restore via the select UI
        self._set_orientation_state('vertical')
        self.page.evaluate('''() => {
            nodePos.users = {x: nodePos.users.x + 120, y: nodePos.users.y + 90};
            renderDiagram();
        }''')
        viewer_ui.select(self.page, '#view-sel', label='lo-view-a')
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'auto')
        after_pos = self.page.evaluate('JSON.parse(JSON.stringify(nodePos))')
        for name, p in before_pos.items():
            if name not in after_pos:
                continue
            self.assertAlmostEqual(after_pos[name]['x'], p['x'], places=3)
            self.assertAlmostEqual(after_pos[name]['y'], p['y'], places=3)

    def test_share_hash_init_restores_lo_without_relayout_of_saved_pos(self):
        # Cold-load a crafted `#v=` share URL on a fresh page so init's hash
        # branch runs (same-document hash changes do not re-execute script).
        # Include every fixture table in pos so layoutAll sees no "new" tables
        # and cannot replace the restored coordinates.
        import json
        from urllib.parse import quote

        def _hash_for(payload):
            return '#v=' + quote(json.dumps(payload, separators=(',', ':')), safe='')

        pos = {
            'users': {'x': 1234, 'y': 567},
            'posts': {'x': 100, 'y': 200},
            'comments': {'x': 300, 'y': 200},
            'likes': {'x': 500, 'y': 200},
            'audit_logs': {'x': 700, 'y': 200},
        }
        with_lo = {
            'excl': [], 'hid': [], 'ae': False, 'dep': 1, 'dir': 'both',
            'lo': 'horizontal', 'cm': 0, 'pos': pos,
        }
        legacy = {
            'excl': [], 'hid': [], 'ae': False, 'dep': 1, 'dir': 'both',
            'cm': 0, 'pos': {'users': {'x': 10, 'y': 20},
                             'posts': {'x': 1, 'y': 2},
                             'comments': {'x': 3, 'y': 4},
                             'likes': {'x': 5, 'y': 6},
                             'audit_logs': {'x': 7, 'y': 8}},
        }

        cold = self.browser.new_page()
        try:
            # about:blank between loads forces a real document reload; going
            # from file.html to file.html#v=… is often just a hash change.
            cold.goto('about:blank')
            cold.goto(self.html_path.as_uri() + _hash_for(with_lo))
            cold.wait_for_function('typeof nodePos.users !== "undefined"')
            cold.wait_for_timeout(80)
            self.assertEqual(cold.evaluate('layoutOrientation'), 'horizontal')
            restored = cold.evaluate('({...nodePos.users})')
            self.assertAlmostEqual(restored['x'], 1234, places=3,
                                   msg='share init must restore saved positions, not re-layout')
            self.assertAlmostEqual(restored['y'], 567, places=3)

            cold.goto('about:blank')
            cold.goto(self.html_path.as_uri() + _hash_for(legacy))
            cold.wait_for_function('typeof nodePos.users !== "undefined"')
            cold.wait_for_timeout(80)
            self.assertEqual(cold.evaluate('layoutOrientation'), 'vertical',
                             'payload without lo must default to vertical')
            self.assertAlmostEqual(cold.evaluate('nodePos.users.x'), 10, places=3)
        finally:
            cold.close()

    def test_layout_and_relation_direction_are_independent(self):
        self.assertEqual(self.page.evaluate('expandDir'), 'both')
        self._set_orientation_state('horizontal')
        self.assertEqual(self.page.evaluate('expandDir'), 'both',
                         'changing Layout must not mutate relation Direction')
        viewer_ui.click(self.page, '.dir-btn[data-dir="out"]')
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate('expandDir'), 'out')
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'horizontal',
                         'changing Direction must not mutate Layout')

    def test_focus_disables_layout_control(self):
        self.page.dblclick('.er-node[data-name="users"]')
        self.page.wait_for_timeout(80)
        self.assertTrue(self.page.evaluate('!!focusedTable'))
        disabled = self.page.evaluate(
            '[...document.querySelectorAll(".lo-btn")].every(b => b.disabled)')
        self.assertTrue(disabled, 'all Layout buttons must be disabled in focus mode')
        before = self.page.evaluate('layoutOrientation')
        self.page.evaluate(
            "document.querySelector('.lo-btn[data-lo=\"vertical\"]').click()")
        self.assertEqual(self.page.evaluate('layoutOrientation'), before)
        self.page.click('#btn-unfocus')
        self.page.wait_for_timeout(80)
        # all implemented options re-enable after leaving focus
        for lo in ('auto', 'vertical', 'horizontal'):
            self.assertFalse(self.page.evaluate(
                f"document.querySelector('.lo-btn[data-lo=\"{lo}\"]').disabled"),
                f'{lo} must re-enable after focus')

    def test_relayout_overview_pushes_undo_of_positions_only(self):
        self.page.evaluate('''() => {
            nodePos.users = {x: nodePos.users.x + 250, y: nodePos.users.y + 180};
            renderDiagram();
        }''')
        pos_before = self.page.evaluate('({...nodePos.users})')
        viewer_ui.click(self.page, '.lo-btn[data-lo="horizontal"]')
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'horizontal')
        pos_after = self.page.evaluate('({...nodePos.users})')
        self.assertTrue(
            abs(pos_after['x'] - pos_before['x']) > 1 or
            abs(pos_after['y'] - pos_before['y']) > 1,
            'Layout change must re-pack nodes (manual nudge should not survive)')
        self.page.click('#btn-undo')
        self.page.wait_for_timeout(80)
        self.assertEqual(self.page.evaluate('layoutOrientation'), 'horizontal',
                         'Undo must not change layoutOrientation')
        undone = self.page.evaluate('({...nodePos.users})')
        self.assertAlmostEqual(undone['x'], pos_before['x'], places=3)
        self.assertAlmostEqual(undone['y'], pos_before['y'], places=3)

    def test_relayout_overview_runs_one_layout_one_render_one_fit(self):
        self.page.evaluate('''() => {
            window.__glCalls = 0;
            window.__rdCalls = 0;
            window.__fitCalls = 0;
            const ogl = gridLayout, ord = renderDiagram, ofit = fitView;
            gridLayout = function(...args) {
                window.__glCalls++;
                return ogl.apply(this, args);
            };
            renderDiagram = function(...args) {
                window.__rdCalls++;
                return ord.apply(this, args);
            };
            fitView = function(...args) {
                window.__fitCalls++;
                return ofit.apply(this, args);
            };
        }''')
        viewer_ui.click(self.page, '.lo-btn[data-lo="horizontal"]')
        self.page.wait_for_timeout(100)
        # fitView is scheduled via rAF — wait one frame
        self.page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        counts = self.page.evaluate(
            '({gl: window.__glCalls, rd: window.__rdCalls, fit: window.__fitCalls})')
        self.assertEqual(counts['gl'], 1, 'exactly one gridLayout')
        self.assertEqual(counts['rd'], 1, 'exactly one renderDiagram')
        self.assertEqual(counts['fit'], 1, 'exactly one fitView')


def _build_html_star_spokes(n_spokes=6, with_depth2=False):
    """Hub 'hub' with n equal same-role has_many spokes (branch_00..).
    Optionally each spoke owns a depth-2 child leaf_XX."""
    table_rows = [('hub', '')]
    col_rows = [_col('hub', 'id', key='PRI')]
    fk_rows = []
    for i in range(n_spokes):
        sp = f'branch_{i:02d}'
        table_rows.append((sp, ''))
        col_rows += [_col(sp, 'id', key='PRI'), _col(sp, 'hub_id', key='MUL')]
        fk_rows.append((sp, 'hub_id', 'hub'))
        if with_depth2:
            leaf = f'leaf_{i:02d}'
            table_rows.append((leaf, ''))
            col_rows += [_col(leaf, 'id', key='PRI'), _col(leaf, 'branch_id', key='MUL')]
            fk_rows.append((leaf, 'branch_id', sp))
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [('hub', 'PRIMARY', 0, 1, 'id')])
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_horiz_star')
    return out


def _build_html_uneven_branches():
    """Four spokes from hub; branch_00 carries a deep heavy subtree so load
    partition should still stay deterministic and overlap-free (heavy side
    should not absorb every light branch)."""
    table_rows = [('hub', '')]
    col_rows = [_col('hub', 'id', key='PRI')]
    fk_rows = []
    for i in range(4):
        sp = f'branch_{i:02d}'
        table_rows.append((sp, ''))
        col_rows += [_col(sp, 'id', key='PRI'), _col(sp, 'hub_id', key='MUL')]
        fk_rows.append((sp, 'hub_id', 'hub'))
    # heavy subtree under branch_00 only
    prev = 'branch_00'
    for j in range(5):
        t = f'heavy_{j:02d}'
        table_rows.append((t, ''))
        col_rows += [_col(t, 'id', key='PRI'), _col(t, 'parent_id', key='MUL')]
        fk_rows.append((t, 'parent_id', prev))
        prev = t
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [('hub', 'PRIMARY', 0, 1, 'id')])
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'uneven.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_horiz_uneven')
    return out


def _build_html_cross_branch_cycle():
    """Hub with two spokes that also reference each other and a diamond
    grandchild (both spokes FK to shared child) so BFS tree ownership is
    forced to pick one parent deterministically."""
    table_rows = [('hub', ''), ('branch_a', ''), ('branch_b', ''), ('shared_child', '')]
    col_rows = [
        _col('hub', 'id', key='PRI'),
        _col('branch_a', 'id', key='PRI'), _col('branch_a', 'hub_id', key='MUL'),
        _col('branch_a', 'peer_id', key='MUL'),
        _col('branch_b', 'id', key='PRI'), _col('branch_b', 'hub_id', key='MUL'),
        _col('branch_b', 'peer_id', key='MUL'),
        _col('shared_child', 'id', key='PRI'),
        _col('shared_child', 'a_id', key='MUL'),
        _col('shared_child', 'b_id', key='MUL'),
    ]
    fk_rows = [
        ('branch_a', 'hub_id', 'hub'),
        ('branch_b', 'hub_id', 'hub'),
        ('branch_a', 'peer_id', 'branch_b'),
        ('branch_b', 'peer_id', 'branch_a'),
        ('shared_child', 'a_id', 'branch_a'),
        ('shared_child', 'b_id', 'branch_b'),
    ]
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [('hub', 'PRIMARY', 0, 1, 'id')])
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'cycle.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_horiz_cycle')
    return out


def _build_html_multi_comp_and_isolates():
    """Two separate stars plus two isolated tables — shelf packing must keep
    isolates out of a single unbounded column and stay overlap-free."""
    table_rows = [
        ('hub_a', ''), ('a1', ''), ('a2', ''),
        ('hub_b', ''), ('b1', ''), ('b2', ''),
        ('iso_x', ''), ('iso_y', ''),
    ]
    col_rows = [
        _col('hub_a', 'id', key='PRI'),
        _col('a1', 'id', key='PRI'), _col('a1', 'hub_id', key='MUL'),
        _col('a2', 'id', key='PRI'), _col('a2', 'hub_id', key='MUL'),
        _col('hub_b', 'id', key='PRI'),
        _col('b1', 'id', key='PRI'), _col('b1', 'hub_id', key='MUL'),
        _col('b2', 'id', key='PRI'), _col('b2', 'hub_id', key='MUL'),
        _col('iso_x', 'id', key='PRI'), _col('iso_y', 'id', key='PRI'),
    ]
    fk_rows = [
        ('a1', 'hub_id', 'hub_a'), ('a2', 'hub_id', 'hub_a'),
        ('b1', 'hub_id', 'hub_b'), ('b2', 'hub_id', 'hub_b'),
    ]
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [('hub_a', 'PRIMARY', 0, 1, 'id')])
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'multi.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_horiz_multi')
    return out


def _build_html_mixed_node_sizes():
    """Hub star where one spoke has a very long physical name (wide node)
    and another has many columns (tall node under a high max-rows)."""
    wide = 'wide_branch_with_a_very_long_physical_name_xx'
    tall = 'tall_branch'
    table_rows = [('hub', ''), (wide, ''), (tall, ''),
                  ('normal_a', ''), ('normal_b', '')]
    col_rows = [
        _col('hub', 'id', key='PRI'),
        _col(wide, 'id', key='PRI'),
        _col(wide, 'hub_id', key='MUL'),
        _col(tall, 'id', key='PRI'),
        _col(tall, 'hub_id', key='MUL'),
    ]
    for i in range(12):
        col_rows.append(_col(tall, f'col_{i:02d}', dtype='varchar', ctype='varchar(40)'))
    col_rows += [
        _col('normal_a', 'id', key='PRI'), _col('normal_a', 'hub_id', key='MUL'),
        _col('normal_b', 'id', key='PRI'), _col('normal_b', 'hub_id', key='MUL'),
    ]
    fk_rows = [
        (wide, 'hub_id', 'hub'),
        (tall, 'hub_id', 'hub'),
        ('normal_a', 'hub_id', 'hub'),
        ('normal_b', 'hub_id', 'hub'),
    ]
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [('hub', 'PRIMARY', 0, 1, 'id')])
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=30,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'sizes.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_horiz_sizes')
    return out


def _build_html_horizontal_groups():
    """Star of spokes with two of them in a group frame — used to exercise
    Horizontal group-obstacle clearance."""
    table_rows = [('hub', '')]
    col_rows = [_col('hub', 'id', key='PRI')]
    fk_rows = []
    for name in ('g_a', 'g_b', 'out_c', 'out_d', 'out_e'):
        table_rows.append((name, ''))
        col_rows += [_col(name, 'id', key='PRI'), _col(name, 'hub_id', key='MUL')]
        fk_rows.append((name, 'hub_id', 'hub'))
    tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [('hub', 'PRIMARY', 0, 1, 'id')])
    groups_cfg = [
        {'id': 'pair', 'title': 'Paired', 'tables': ['g_a', 'g_b'], 'color': '#0d9488'},
    ]
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'hgroups.html'
    args.output = str(out)
    erd._finish(tables, args, 'e2e_horiz_groups', groups=groups_cfg, groups_label='test')
    return out


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestHorizontalLayout(unittest.TestCase):
    """Geometric invariants for the Horizontal overview placement engine."""

    @classmethod
    def setUpClass(cls):
        cls.star_path = _build_html_star_spokes(6, with_depth2=False)
        cls.star1 = _build_html_star_spokes(1, with_depth2=False)
        cls.star2 = _build_html_star_spokes(2, with_depth2=False)
        cls.star5 = _build_html_star_spokes(5, with_depth2=False)
        cls.depth_path = _build_html_star_spokes(4, with_depth2=True)
        cls.uneven_path = _build_html_uneven_branches()
        cls.cycle_path = _build_html_cross_branch_cycle()
        cls.multi_path = _build_html_multi_comp_and_isolates()
        cls.sizes_path = _build_html_mixed_node_sizes()
        cls.groups_path = _build_html_horizontal_groups()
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

    def _open_horizontal(self, path):
        page = self.browser.new_page()
        page.goto(path.as_uri())
        page.wait_for_function('typeof nodePos !== "undefined" && Object.keys(nodePos).length > 0')
        page.evaluate('localStorage.clear()')
        page.reload()
        page.wait_for_function('typeof nodePos !== "undefined" && Object.keys(nodePos).length > 0')
        viewer_ui.click(page, '.lo-btn[data-lo="horizontal"]')
        page.wait_for_timeout(120)
        page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        return page

    def _assert_no_overlap(self, page):
        boxes = page.evaluate('''() => {
            const out = {};
            for (const t of getDisplayTables()) {
                const p = nodePos[t], s = nodeSize[t];
                out[t] = {x0:p.x-s.w/2, y0:p.y-s.h/2, x1:p.x+s.w/2, y1:p.y+s.h/2};
            }
            return out;
        }''')
        names = list(boxes)
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                a, b = boxes[names[i]], boxes[names[j]]
                separated = (a['x1'] <= b['x0'] or b['x1'] <= a['x0'] or
                             a['y1'] <= b['y0'] or b['y1'] <= a['y0'])
                self.assertTrue(separated, f'{names[i]} overlaps {names[j]}: {a} vs {b}')

    def _branch_side_counts(self, page, hub='hub', prefix='branch_'):
        return page.evaluate('''(cfg) => {
            const h = nodePos[cfg.hub];
            let nL = 0, nR = 0;
            for (const t of getDisplayTables()) {
                if (!t.startsWith(cfg.prefix)) continue;
                if (nodePos[t].x < h.x) nL++; else nR++;
            }
            return {nL, nR};
        }''', {'hub': hub, 'prefix': prefix})

    def test_six_same_role_branches_split_three_three(self):
        page = self._open_horizontal(self.star_path)
        try:
            sides = self._branch_side_counts(page)
            self.assertEqual(sides['nL'] + sides['nR'], 6)
            # equal-load fixture: partition must be exactly 3/3
            self.assertEqual(sides['nL'], 3, f'expected 3/3 split, got {sides}')
            self.assertEqual(sides['nR'], 3, f'expected 3/3 split, got {sides}')
            self._assert_no_overlap(page)
        finally:
            page.close()

    def test_one_two_five_branch_counts_are_deterministic_and_clean(self):
        for path, n in ((self.star1, 1), (self.star2, 2), (self.star5, 5)):
            page = self._open_horizontal(path)
            try:
                sides = self._branch_side_counts(page)
                self.assertEqual(sides['nL'] + sides['nR'], n, f'n={n}: {sides}')
                # odd counts may land 2/3 or 3/2 etc.; just require both sides
                # used when n>=2 and no overlap
                if n >= 2:
                    self.assertGreaterEqual(sides['nL'], 1, f'n={n}: {sides}')
                    self.assertGreaterEqual(sides['nR'], 0)  # 2 may be 1/1
                if n == 2:
                    self.assertEqual(sorted([sides['nL'], sides['nR']]), [1, 1])
                if n == 5:
                    self.assertLessEqual(abs(sides['nL'] - sides['nR']), 1,
                                         f'five equal branches should be 2/3 or 3/2: {sides}')
                self._assert_no_overlap(page)
                # determinism: second ↺ matches
                a = page.evaluate('JSON.parse(JSON.stringify(nodePos))')
                viewer_ui.click(page, '#btn-reset')
                page.wait_for_timeout(80)
                b = page.evaluate('JSON.parse(JSON.stringify(nodePos))')
                for name in a:
                    self.assertAlmostEqual(a[name]['x'], b[name]['x'], places=3, msg=f'n={n} {name}')
                    self.assertAlmostEqual(a[name]['y'], b[name]['y'], places=3, msg=f'n={n} {name}')
            finally:
                page.close()

    def test_uneven_subtree_load_stays_clean_and_uses_both_sides(self):
        page = self._open_horizontal(self.uneven_path)
        try:
            sides = self._branch_side_counts(page)
            self.assertEqual(sides['nL'] + sides['nR'], 4)
            self.assertGreaterEqual(sides['nL'], 1)
            self.assertGreaterEqual(sides['nR'], 1)
            # heavy chain stays entirely on the same side as branch_00
            chain = page.evaluate('''() => {
                const hub = nodePos.hub;
                const side = t => nodePos[t].x < hub.x ? 'L' : 'R';
                const root = side('branch_00');
                const kids = ['heavy_00','heavy_01','heavy_02','heavy_03','heavy_04'];
                return {root, kids: kids.map(side), same: kids.every(t => side(t) === root)};
            }''')
            self.assertTrue(chain['same'],
                            f'heavy subtree must stay on branch_00 side: {chain}')
            self._assert_no_overlap(page)
        finally:
            page.close()

    def test_cross_branch_cycle_picks_one_owner_deterministically(self):
        page = self._open_horizontal(self.cycle_path)
        try:
            info = page.evaluate('''() => {
                const hub = nodePos.hub;
                const side = t => nodePos[t].x < hub.x ? 'L' : 'R';
                return {
                    a: side('branch_a'), b: side('branch_b'),
                    child: side('shared_child'),
                    childX: nodePos.shared_child.x,
                    aX: nodePos.branch_a.x, bX: nodePos.branch_b.x,
                };
            }''')
            # shared_child is owned by exactly one BFS tree parent — same side
            # as that owner (not stranded on the opposite side of hub alone)
            self.assertIn(info['child'], (info['a'], info['b']),
                          f'shared_child must sit on an owner branch side: {info}')
            self._assert_no_overlap(page)
            a = page.evaluate('JSON.parse(JSON.stringify(nodePos))')
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(80)
            b = page.evaluate('JSON.parse(JSON.stringify(nodePos))')
            for name in a:
                self.assertAlmostEqual(a[name]['x'], b[name]['x'], places=3, msg=name)
                self.assertAlmostEqual(a[name]['y'], b[name]['y'], places=3, msg=name)
        finally:
            page.close()

    def test_multi_component_and_isolates_shelf_clean(self):
        page = self._open_horizontal(self.multi_path)
        try:
            self._assert_no_overlap(page)
            info = page.evaluate('''() => {
                const xs = ['iso_x','iso_y'].map(t => nodePos[t].x);
                const compXs = ['hub_a','hub_b','a1','a2','b1','b2'].map(t => nodePos[t].x);
                const maxComp = Math.max(...compXs);
                return {xs, maxComp, rightOf: xs.every(x => x > maxComp - 1)};
            }''')
            # isolates shelf to the right of connected components (same contract
            # as Vertical placeSingles)
            self.assertTrue(info['rightOf'],
                            f'isolates should shelf right of components: {info}')
        finally:
            page.close()

    def test_mixed_node_sizes_no_overlap(self):
        page = self._open_horizontal(self.sizes_path)
        try:
            sizes = page.evaluate('''() => {
                const wideName = Object.keys(nodeSize).find(t => t.startsWith('wide_branch'));
                return {
                    wide: nodeSize[wideName],
                    tall: nodeSize.tall_branch,
                    normal: nodeSize.normal_a,
                    wideName,
                };
            }''')
            self.assertGreater(sizes['wide']['w'], sizes['normal']['w'],
                               f'fixture must widen {sizes["wideName"]}')
            self.assertGreater(sizes['tall']['h'], sizes['normal']['h'],
                               'fixture must actually heighten tall_branch')
            self._assert_no_overlap(page)
        finally:
            page.close()

    def test_group_obstacle_clearance_under_horizontal(self):
        page = self._open_horizontal(self.groups_path)
        try:
            # after real Horizontal layout + resolveGroupObstacles, no
            # non-member may sit inside the group frame
            intrusion = page.evaluate('''() => {
                if (!showGroups || !GROUPS.length) return {skipped: true};
                const displayed = new Set(getDisplayTables());
                const g = GROUPS[0];
                const bbox = groupFrameBBox(g.tables, displayed);
                if (!bbox) return {noFrame: true};
                const members = new Set(g.tables);
                const offenders = [];
                for (const t of getDisplayTables()) {
                    if (members.has(t)) continue;
                    const p = nodePos[t], s = nodeSize[t];
                    const x0 = p.x - s.w/2, y0 = p.y - s.h/2, x1 = p.x + s.w/2, y1 = p.y + s.h/2;
                    if (x0 < bbox.x1 && x1 > bbox.x0 && y0 < bbox.y1 && y1 > bbox.y0)
                        offenders.push(t);
                }
                return {offenders, bbox};
            }''')
            self.assertFalse(intrusion.get('skipped'))
            self.assertFalse(intrusion.get('noFrame'), 'group frame should exist')
            self.assertEqual(intrusion.get('offenders'), [],
                             f'non-members inside group frame under Horizontal: {intrusion}')
            self._assert_no_overlap(page)
        finally:
            page.close()

    def test_depth2_stays_on_branch_side_and_progresses_outward(self):
        page = self._open_horizontal(self.depth_path)
        try:
            info = page.evaluate('''() => {
                const hub = nodePos.hub;
                const out = [];
                for (let i = 0; i < 4; i++) {
                    const b = `branch_${String(i).padStart(2,'0')}`;
                    const leaf = `leaf_${String(i).padStart(2,'0')}`;
                    const bp = nodePos[b], lp = nodePos[leaf];
                    const side = bp.x < hub.x ? 'L' : 'R';
                    const leafSide = lp.x < hub.x ? 'L' : 'R';
                    const outward = side === 'L'
                        ? (lp.x <= bp.x + 1)   // further left (or same column stack)
                        : (lp.x >= bp.x - 1);
                    // stronger: leaf further from hub than branch
                    const hubDistB = Math.abs(bp.x - hub.x);
                    const hubDistL = Math.abs(lp.x - hub.x);
                    out.push({b, leaf, side, leafSide, outward,
                              further: hubDistL + 1 >= hubDistB});
                }
                return out;
            }''')
            for row in info:
                self.assertEqual(row['side'], row['leafSide'],
                                 f"{row['leaf']} must stay on {row['b']}'s side of hub")
                self.assertTrue(row['further'] or row['outward'],
                                f"{row['leaf']} should progress outward from hub "
                                f"relative to {row['b']}: {row}")
            self._assert_no_overlap(page)
        finally:
            page.close()

    def test_horizontal_layout_is_deterministic(self):
        page = self._open_horizontal(self.star_path)
        try:
            a = page.evaluate('JSON.parse(JSON.stringify(nodePos))')
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(100)
            b = page.evaluate('JSON.parse(JSON.stringify(nodePos))')
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(100)
            c = page.evaluate('JSON.parse(JSON.stringify(nodePos))')
            for name in a:
                self.assertAlmostEqual(b[name]['x'], c[name]['x'], places=3, msg=name)
                self.assertAlmostEqual(b[name]['y'], c[name]['y'], places=3, msg=name)
        finally:
            page.close()

    def test_focus_ignores_horizontal_policy(self):
        page = self._open_horizontal(self.star_path)
        try:
            self.assertEqual(page.evaluate('layoutOrientation'), 'horizontal')
            overview = page.evaluate('({...nodePos.hub})')
            page.dblclick('.er-node[data-name="hub"]')
            page.wait_for_timeout(100)
            # focus still lays out (Vertical engine); hub remains present
            self.assertTrue(page.evaluate('!!focusedTable'))
            self.assertIn('hub', page.evaluate('Object.keys(nodePos)'))
            # Layout control disabled in focus
            self.assertTrue(page.evaluate(
                "document.querySelector('.lo-btn[data-lo=\"horizontal\"]').disabled"))
            page.click('#btn-unfocus')
            page.wait_for_timeout(80)
            # policy preserved
            self.assertEqual(page.evaluate('layoutOrientation'), 'horizontal')
            self.assertAlmostEqual(
                page.evaluate('nodePos.hub.x'), overview['x'], delta=1.0)
        finally:
            page.close()

    def test_vertical_explicit_still_stacks_by_depth_rows(self):
        # regression: Vertical compatibility mode unchanged for a star
        page = self.browser.new_page()
        try:
            page.goto(self.star_path.as_uri())
            page.wait_for_function('typeof nodePos.hub !== "undefined"')
            page.evaluate('localStorage.clear()')
            page.reload()
            page.wait_for_function('typeof nodePos.hub !== "undefined"')
            self.assertEqual(page.evaluate('layoutOrientation'), 'vertical')
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(80)
            ys = page.evaluate('''() => {
                const hubY = nodePos.hub.y;
                return getDisplayTables().filter(t => t !== 'hub')
                    .map(t => nodePos[t].y - hubY);
            }''')
            # spokes sit primarily below (or alternating above) the hub — not
            # a pure left/right fan with |dx| >> |dy| for every spoke
            max_abs_dy = max(abs(y) for y in ys)
            self.assertGreater(max_abs_dy, 20,
                               'Vertical layout should separate spokes on Y from hub')
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestAutoLayoutOrientation(unittest.TestCase):
    """Auto orientation: viewport-scored Vertical vs Horizontal with
    Vertical near-tie preference and deterministic re-evaluation only on
    full overview layouts."""

    @classmethod
    def setUpClass(cls):
        # wide fan-out benefits from Horizontal (or wide Vertical row) on a
        # short-wide viewport; a deep chain prefers Vertical on a tall-narrow one
        cls.fan_path = _build_html_star_spokes(6, with_depth2=False)
        cls.chain_path = _build_html_star_spokes(1, with_depth2=True)
        # deeper chain for tall viewport preference
        table_rows = [('hub', '')]
        col_rows = [_col('hub', 'id', key='PRI')]
        fk_rows = []
        prev = 'hub'
        for i in range(8):
            t = f'deep_{i:02d}'
            table_rows.append((t, ''))
            col_rows += [_col(t, 'id', key='PRI'), _col(t, 'parent_id', key='MUL')]
            fk_rows.append((t, 'parent_id', prev))
            prev = t
        tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [('hub', 'PRIMARY', 0, 1, 'id')])
        args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                                only=None, exclude=None, infer_fk=False)
        tmp = tempfile.mkdtemp()
        out = Path(tmp) / 'deep_chain.html'
        args.output = str(out)
        erd._finish(tables, args, 'e2e_auto_chain')
        cls.deep_path = out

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

    def _open_auto(self, path, viewport):
        page = self.browser.new_page(viewport=viewport)
        page.goto(path.as_uri())
        page.wait_for_function('typeof nodePos !== "undefined" && Object.keys(nodePos).length > 0')
        page.evaluate('localStorage.clear()')
        page.reload()
        page.wait_for_function('typeof nodePos !== "undefined" && Object.keys(nodePos).length > 0')
        # set orientation + full re-layout via JS: on tall/narrow viewports the
        # bottom toolbar can sit under the left pane and Playwright clicks fail
        page.evaluate('''() => {
            layoutOrientation = 'auto';
            saveState();
            updateLayoutOrientationUI();
            pushUndoSnapshot();
            relayoutOverviewForOrientation();
        }''')
        page.wait_for_timeout(150)
        page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        return page

    def test_wide_short_viewport_picks_horizontal_for_deep_chain(self):
        # a pure chain is long on X under Horizontal and tall under Vertical —
        # a short-wide viewport makes Horizontal the materially better fit
        page = self._open_auto(self.deep_path, {'width': 1800, 'height': 380})
        try:
            self.assertEqual(page.evaluate('layoutOrientation'), 'auto')
            engine = page.evaluate('lastLayoutEngine')
            self.assertEqual(engine, 'horizontal',
                             'wide/short viewport should pick Horizontal for a deep chain')
            spread = page.evaluate('''() => {
                const names = getDisplayTables();
                const xs = names.map(t => nodePos[t].x);
                const ys = names.map(t => nodePos[t].y);
                return {
                    dx: Math.max(...xs) - Math.min(...xs),
                    dy: Math.max(...ys) - Math.min(...ys),
                };
            }''')
            self.assertGreater(spread['dx'], spread['dy'],
                               f'Horizontal chain should be wider than tall: {spread}')
        finally:
            page.close()

    def test_tall_narrow_viewport_prefers_vertical_for_deep_chain(self):
        page = self._open_auto(self.deep_path, {'width': 480, 'height': 1300})
        try:
            engine = page.evaluate('lastLayoutEngine')
            self.assertEqual(engine, 'vertical',
                             'tall/narrow viewport should pick Vertical for a deep chain')
            spread = page.evaluate('''() => {
                const names = getDisplayTables().filter(t => t !== 'hub');
                const xs = names.map(t => nodePos[t].x);
                const ys = names.map(t => nodePos[t].y);
                return {
                    dx: Math.max(...xs) - Math.min(...xs),
                    dy: Math.max(...ys) - Math.min(...ys),
                };
            }''')
            self.assertGreater(spread['dy'], spread['dx'] * 0.5,
                               f'Vertical chain should be taller than wide: {spread}')
        finally:
            page.close()

    def test_wide_short_viewport_prefers_vertical_for_star_fan(self):
        # six equal spokes: Vertical is a short-wide pack; Horizontal stacks
        # three branches per side and is taller — short viewport keeps Vertical
        page = self._open_auto(self.fan_path, {'width': 1600, 'height': 400})
        try:
            engine = page.evaluate('lastLayoutEngine')
            self.assertEqual(engine, 'vertical',
                             f'wide/short viewport should keep Vertical for a star fan, '
                             f'got {engine}')
        finally:
            page.close()

    def test_near_tie_prefers_vertical(self):
        # pure unit test of the picker: equal clean scores → first Vertical wins
        # via effectively-tied + orientation preference
        page = self.browser.new_page()
        try:
            page.goto(self.fan_path.as_uri())
            page.wait_for_function('typeof pickBestLayoutCandidate === "function"')
            result = page.evaluate('''() => {
                const v = {snap:{a:1}, fitScale:0.50, overlap:false, edgeLen:1000,
                           orientation:'vertical'};
                const h = {snap:{a:2}, fitScale:0.51, overlap:false, edgeLen:990,
                           orientation:'horizontal'};
                // 2% fit / 1% edge — inside AUTO_FIT_SCALE_REL 0.08 / EDGE 0.05
                const best = pickBestLayoutCandidate([v, h]);
                return best.orientation;
            }''')
            self.assertEqual(result, 'vertical',
                             'near-tied Horizontal must yield to Vertical')
            # clearly better Horizontal still wins
            result2 = page.evaluate('''() => {
                const v = {snap:{}, fitScale:0.30, overlap:false, edgeLen:2000,
                           orientation:'vertical'};
                const h = {snap:{}, fitScale:0.80, overlap:false, edgeLen:500,
                           orientation:'horizontal'};
                return pickBestLayoutCandidate([v, h]).orientation;
            }''')
            self.assertEqual(result2, 'horizontal')
        finally:
            page.close()

    def test_auto_layout_is_deterministic_across_resets(self):
        page = self._open_auto(self.fan_path, {'width': 1200, 'height': 700})
        try:
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(100)
            a = page.evaluate(
                '({engine: lastLayoutEngine, pos: JSON.parse(JSON.stringify(nodePos))})')
            viewer_ui.click(page, '#btn-reset')
            page.wait_for_timeout(100)
            b = page.evaluate(
                '({engine: lastLayoutEngine, pos: JSON.parse(JSON.stringify(nodePos))})')
            self.assertEqual(a['engine'], b['engine'])
            for name in a['pos']:
                self.assertAlmostEqual(a['pos'][name]['x'], b['pos'][name]['x'], places=3)
                self.assertAlmostEqual(a['pos'][name]['y'], b['pos'][name]['y'], places=3)
        finally:
            page.close()

    def test_resize_alone_does_not_relayout_under_auto(self):
        page = self._open_auto(self.fan_path, {'width': 1200, 'height': 700})
        try:
            before = page.evaluate(
                '({engine: lastLayoutEngine, pos: JSON.parse(JSON.stringify(nodePos))})')
            page.set_viewport_size({'width': 400, 'height': 900})
            page.wait_for_timeout(100)
            after = page.evaluate(
                '({engine: lastLayoutEngine, pos: JSON.parse(JSON.stringify(nodePos))})')
            self.assertEqual(before['engine'], after['engine'])
            for name in before['pos']:
                self.assertAlmostEqual(before['pos'][name]['x'], after['pos'][name]['x'], places=3)
                self.assertAlmostEqual(before['pos'][name]['y'], after['pos'][name]['y'], places=3)
        finally:
            page.close()

    def test_autotidy_display_change_reevaluates_auto(self):
        # Auto-tidy ON full re-pack must run gridLayout under Auto, so a
        # display-set change re-scores orientation (unlike resize alone).
        page = self._open_auto(self.deep_path, {'width': 1800, 'height': 380})
        try:
            self.assertEqual(page.evaluate('layoutOrientation'), 'auto')
            # ensure Auto-tidy is on
            if not page.evaluate('autoLayout'):
                page.evaluate('''() => {
                    autoLayout = true;
                    document.getElementById('btn-autolayout').classList.add('active');
                    saveState();
                }''')
            engine_before = page.evaluate('lastLayoutEngine')
            gl_calls = page.evaluate('''() => {
                window.__glCalls = 0;
                const o = gridLayout;
                gridLayout = function(...args) {
                    window.__glCalls++;
                    return o.apply(this, args);
                };
                return 0;
            }''')
            # uncheck one leaf so the display set changes under Auto-tidy
            page.evaluate('''() => {
                const name = getDisplayTables().find(t => t.startsWith('deep_'));
                excludedTables.add(name);
                saveState();
                refreshView();
            }''')
            page.wait_for_timeout(120)
            calls = page.evaluate('window.__glCalls')
            self.assertGreaterEqual(calls, 1,
                                    'Auto-tidy display change must invoke gridLayout')
            self.assertEqual(page.evaluate('layoutOrientation'), 'auto')
            # engine may stay the same or flip; the contract is re-evaluation ran
            self.assertIn(page.evaluate('lastLayoutEngine'), ('vertical', 'horizontal'))
            # and lastLayoutEngine was written by that gridLayout (not stale forever)
            _ = engine_before  # may equal after; we only require a re-run above
        finally:
            page.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestEdgeRouting(unittest.TestCase):
    """Straight-first orthogonal relation routing invariants."""

    @classmethod
    def setUpClass(cls):
        cls.base = _build_html()  # users hub + spokes
        # three collinear-ish tables for obstacle tests: A--blocker--B
        table_rows = [('left_t', ''), ('mid_t', ''), ('right_t', ''),
                      ('top_t', ''), ('bot_t', '')]
        col_rows = []
        for t in ('left_t', 'mid_t', 'right_t', 'top_t', 'bot_t'):
            col_rows += [_col(t, 'id', key='PRI')]
        col_rows += [
            _col('right_t', 'left_id', key='MUL'),
            _col('bot_t', 'top_id', key='MUL'),
            _col('mid_t', 'left_id', key='MUL'),
        ]
        fk_rows = [
            ('right_t', 'left_id', 'left_t'),  # multi-assoc pair for multi-assoc test uses manual pos
            ('bot_t', 'top_id', 'top_t'),
            ('mid_t', 'left_id', 'left_t'),
        ]
        tables = erd.mysql_ir(table_rows, col_rows, fk_rows,
                              [('left_t', 'PRIMARY', 0, 1, 'id')])
        # add a second assoc between left and right via config-style? mysql_ir
        # already one FK. Multi-assoc: use hub with two FKs from same pair —
        # instead place left_t/right_t and force two assocs in DATA via evaluate.
        args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                                only=None, exclude=None, infer_fk=False)
        tmp = tempfile.mkdtemp()
        out = Path(tmp) / 'route.html'
        args.output = str(out)
        erd._finish(tables, args, 'e2e_route')
        cls.route_path = out

        # self-relation fixture
        table_rows = [('nodes', '')]
        col_rows = [_col('nodes', 'id', key='PRI'),
                    _col('nodes', 'parent_id', key='MUL')]
        fk_rows = [('nodes', 'parent_id', 'nodes')]
        tables = erd.mysql_ir(table_rows, col_rows, fk_rows,
                              [('nodes', 'PRIMARY', 0, 1, 'id')])
        out2 = Path(tmp) / 'self.html'
        args.output = str(out2)
        erd._finish(tables, args, 'e2e_self')
        cls.self_path = out2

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

    def _open(self, path):
        page = self.browser.new_page()
        page.goto(path.as_uri())
        page.wait_for_function('typeof nodePos !== "undefined" && Object.keys(nodePos).length > 0')
        page.evaluate('localStorage.clear()')
        page.reload()
        page.wait_for_function('typeof drawEdge === "function"')
        page.wait_for_timeout(50)
        return page

    def _path_d(self, page, a, b):
        return page.evaluate('''(pair) => {
            const sel = `.er-edge[data-source="${pair[0]}"][data-target="${pair[1]}"] path,`
                      + `.er-edge[data-source="${pair[1]}"][data-target="${pair[0]}"] path`;
            const p = document.querySelector(sel);
            return p ? p.getAttribute('d') : null;
        }''', [a, b])

    def _is_straight_L_path(self, d):
        """Straight segment uses M ... L ... with no further L and no C."""
        if not d or 'C' in d:
            return False
        return d.count(' L ') == 1 or d.count('L ') == 1

    def _is_ortho_polyline(self, d):
        if not d or 'C' in d:
            return False
        return ' L ' in d or 'L ' in d

    def test_nearby_horizontal_pair_is_straight(self):
        page = self._open(self.route_path)
        try:
            page.evaluate('''() => {
                nodePos.left_t = {x: 0, y: 0};
                nodePos.right_t = {x: 280, y: 0};
                nodePos.mid_t = {x: 0, y: 400};
                nodePos.top_t = {x: 500, y: 0};
                nodePos.bot_t = {x: 500, y: 400};
                for (const t of Object.keys(nodePos)) nodeSize[t] = calcSize(t);
                renderDiagram();
            }''')
            page.wait_for_timeout(50)
            d = self._path_d(page, 'left_t', 'right_t')
            self.assertIsNotNone(d)
            self.assertTrue(self._is_straight_L_path(d), f'expected straight L path, got {d}')
            self.assertNotIn('C', d)
        finally:
            page.close()

    def test_nearby_vertical_pair_is_straight(self):
        page = self._open(self.route_path)
        try:
            page.evaluate('''() => {
                nodePos.top_t = {x: 0, y: 0};
                nodePos.bot_t = {x: 0, y: 260};
                nodePos.left_t = {x: 400, y: 0};
                nodePos.right_t = {x: 400, y: 260};
                nodePos.mid_t = {x: 400, y: 500};
                for (const t of Object.keys(nodePos)) nodeSize[t] = calcSize(t);
                renderDiagram();
            }''')
            page.wait_for_timeout(50)
            d = self._path_d(page, 'top_t', 'bot_t')
            self.assertTrue(self._is_straight_L_path(d), f'expected straight path, got {d}')
        finally:
            page.close()

    def test_diagonal_pair_stays_straight_when_clear(self):
        page = self._open(self.route_path)
        try:
            page.evaluate('''() => {
                nodePos.left_t = {x: 0, y: 0};
                nodePos.right_t = {x: 300, y: 220};
                nodePos.mid_t = {x: 600, y: 0};
                nodePos.top_t = {x: 600, y: 220};
                nodePos.bot_t = {x: 600, y: 440};
                for (const t of Object.keys(nodePos)) nodeSize[t] = calcSize(t);
                renderDiagram();
            }''')
            page.wait_for_timeout(50)
            d = self._path_d(page, 'left_t', 'right_t')
            self.assertTrue(self._is_straight_L_path(d), f'diagonal should stay straight: {d}')
        finally:
            page.close()

    def test_multi_assoc_does_not_force_bend(self):
        page = self._open(self.base)
        try:
            # force two assocs on users-posts edge and place them close horizontally
            page.evaluate('''() => {
                const e = getDisplayEdges(getDisplayTables())
                    .find(x => (x.source==='users'&&x.target==='posts')
                            || (x.source==='posts'&&x.target==='users'));
                if (e && e.assocs.length < 2) {
                    e.assocs.push({...e.assocs[0], type: 'has_many'});
                }
                nodePos.users = {x: 0, y: 0};
                nodePos.posts = {x: 300, y: 0};
                // park others far away so they are not obstacles
                for (const t of getDisplayTables()) {
                    if (t === 'users' || t === 'posts') continue;
                    nodePos[t] = {x: 900, y: 900 + Math.random()*10};
                }
                for (const t of Object.keys(nodePos)) nodeSize[t] = calcSize(t);
                edgeObstacles = getDisplayTables();
                // draw just this edge into a fresh layer to inspect routeEdge
                const r = routeEdge(e);
                window.__routeKind = r.kind;
                window.__routeD = r.d;
                renderDiagram();
            }''')
            page.wait_for_timeout(50)
            kind = page.evaluate('window.__routeKind')
            d = page.evaluate('window.__routeD')
            self.assertEqual(kind, 'straight',
                             f'multi-assoc must not force a bend when clear: {kind} {d}')
            self.assertNotIn('C', d)
        finally:
            page.close()

    def test_blocker_yields_orthogonal_detour(self):
        page = self._open(self.route_path)
        try:
            page.evaluate('''() => {
                // left -- mid -- right, mid blocks the straight segment
                nodePos.left_t = {x: 0, y: 0};
                nodePos.mid_t = {x: 200, y: 0};
                nodePos.right_t = {x: 400, y: 0};
                nodePos.top_t = {x: 0, y: 500};
                nodePos.bot_t = {x: 200, y: 500};
                for (const t of Object.keys(nodePos)) nodeSize[t] = calcSize(t);
                renderDiagram();
            }''')
            page.wait_for_timeout(50)
            d = self._path_d(page, 'left_t', 'right_t')
            self.assertIsNotNone(d)
            self.assertTrue(self._is_ortho_polyline(d), f'expected ortho detour, got {d}')
            self.assertNotIn('C', d)
            # must not be a single straight segment through mid
            self.assertGreaterEqual(d.count('L'), 1)
            # geometric clearance: routeEdge reports unblocked orth
            ok = page.evaluate('''() => {
                const e = getDisplayEdges(getDisplayTables())
                    .find(x => (x.source==='left_t'&&x.target==='right_t')
                            || (x.source==='right_t'&&x.target==='left_t'));
                edgeObstacles = getDisplayTables();
                const r = routeEdge(e);
                return {kind: r.kind, blocked: polylineHitsObstacles(r.pts, e)};
            }''')
            self.assertFalse(ok['blocked'], f'detour still hits obstacle: {ok}')
            self.assertNotEqual(ok['kind'], 'straight')
            self.assertNotEqual(ok['kind'], 'fallback-curve')
        finally:
            page.close()

    def test_h_and_v_first_doglegs_are_exercised(self):
        """Force placements where a 2-bend dogleg wins, and require both
        horizontal-first (ortho2-h*) and vertical-first (ortho2-v*) winners."""
        page = self._open(self.route_path)
        try:
            result = page.evaluate('''() => {
                // Give endpoints real calcSize, mid a fat box that blocks the
                // corridor, and plenty of spacing so dogleg lanes clear.
                function placeHorizontal() {
                    nodePos.left_t = {x: 0, y: 0};
                    nodePos.right_t = {x: 600, y: 0};
                    nodePos.mid_t = {x: 300, y: 0};
                    nodePos.top_t = {x: 1200, y: 1200};
                    nodePos.bot_t = {x: 1300, y: 1300};
                    for (const t of ['left_t','right_t','top_t','bot_t'])
                        nodeSize[t] = calcSize(t);
                    nodeSize.mid_t = {w: 100, h: 100};
                    edgeObstacles = ['left_t','right_t','mid_t','top_t','bot_t'];
                    return {source:'left_t', target:'right_t',
                            assocs:[{from:'left_t', type:'has_many', target:'right_t'}]};
                }
                function placeVertical() {
                    nodePos.top_t = {x: 0, y: 0};
                    nodePos.bot_t = {x: 0, y: 600};
                    nodePos.mid_t = {x: 0, y: 300};
                    nodePos.left_t = {x: 1200, y: 1200};
                    nodePos.right_t = {x: 1300, y: 1300};
                    for (const t of ['top_t','bot_t','left_t','right_t'])
                        nodeSize[t] = calcSize(t);
                    nodeSize.mid_t = {w: 100, h: 100};
                    edgeObstacles = ['left_t','right_t','mid_t','top_t','bot_t'];
                    return {source:'top_t', target:'bot_t',
                            assocs:[{from:'top_t', type:'has_many', target:'bot_t'}]};
                }
                const eH = placeHorizontal();
                const rH = routeEdge(eH);
                const hBlocked = polylineHitsObstacles(rH.pts, eH);
                const hEndpointTunnel = polylineHitsEndpointInteriors(rH.pts, eH);
                const eV = placeVertical();
                const rV = routeEdge(eV);
                return {
                    hKind: rH.kind, vKind: rV.kind,
                    hBlocked,
                    vBlocked: polylineHitsObstacles(rV.pts, eV),
                    hEndpointTunnel,
                    vEndpointTunnel: polylineHitsEndpointInteriors(rV.pts, eV),
                    hBends: routeBends(rH.pts), vBends: routeBends(rV.pts),
                    hPts: rH.pts, vPts: rV.pts,
                };
            }''')
            self.assertTrue(result['hKind'].startswith('ortho2-v'),
                            f'horizontal pair + mid blocker should win with '
                            f'V-first dogleg (ortho2-v*), got {result}')
            self.assertTrue(result['vKind'].startswith('ortho2-h'),
                            f'vertical pair + mid blocker should win with '
                            f'H-first dogleg (ortho2-h*), got {result}')
            self.assertFalse(result['hBlocked'], f'H-pair route hits obstacle: {result}')
            self.assertFalse(result['vBlocked'], f'V-pair route hits obstacle: {result}')
            self.assertFalse(result['hEndpointTunnel'],
                             f'H-pair route tunnels through an endpoint: {result}')
            self.assertFalse(result['vEndpointTunnel'],
                             f'V-pair route tunnels through an endpoint: {result}')
            self.assertGreaterEqual(result['hBends'], 2,
                                    'dogleg must actually bend (≥2), not collapse to L/straight')
            self.assertGreaterEqual(result['vBends'], 2)
        finally:
            page.close()

    def test_waypoints_have_no_tiny_zigzags(self):
        page = self._open(self.route_path)
        try:
            bad = page.evaluate('''() => {
                nodePos.left_t = {x: 0, y: 0};
                nodePos.mid_t = {x: 200, y: 0};
                nodePos.right_t = {x: 400, y: 0};
                nodePos.top_t = {x: 0, y: 300};
                nodePos.bot_t = {x: 200, y: 300};
                for (const t of Object.keys(nodePos)) nodeSize[t] = calcSize(t);
                edgeObstacles = getDisplayTables();
                const e = getDisplayEdges(['left_t','mid_t','right_t','top_t','bot_t'])
                    .find(x => (x.source==='left_t'&&x.target==='right_t')
                            || (x.source==='right_t'&&x.target==='left_t'));
                const r = routeEdge(e);
                const pts = r.pts;
                // consecutive duplicates
                for (let i = 1; i < pts.length; i++) {
                    if (Math.hypot(pts[i].x-pts[i-1].x, pts[i].y-pts[i-1].y) < 0.5)
                        return 'dup';
                }
                // zero-length already covered; tiny first/last legs on multi-point
                if (pts.length > 2) {
                    const a = Math.hypot(pts[1].x-pts[0].x, pts[1].y-pts[0].y);
                    const b = Math.hypot(pts[pts.length-1].x-pts[pts.length-2].x,
                                         pts[pts.length-1].y-pts[pts.length-2].y);
                    if (a < 9 || b < 9) return 'tiny-leg '+a+' '+b;
                }
                return null;
            }''')
            self.assertIsNone(bad, f'waypoint quality issue: {bad}')
        finally:
            page.close()

    def test_self_relation_keeps_loop(self):
        page = self._open(self.self_path)
        try:
            d = page.evaluate('''() => {
                const p = document.querySelector('.er-edge path');
                return p ? p.getAttribute('d') : null;
            }''')
            self.assertIsNotNone(d)
            self.assertIn('C', d, 'self-relation should remain a cubic loop')
        finally:
            page.close()

    def test_route_is_deterministic_across_redraws(self):
        page = self._open(self.base)
        try:
            d1 = page.evaluate('''() => {
                const paths = [...document.querySelectorAll('.er-edge path')]
                    .map(p => p.getAttribute('d')).sort();
                renderDiagram();
                const paths2 = [...document.querySelectorAll('.er-edge path')]
                    .map(p => p.getAttribute('d')).sort();
                return {a: paths, b: paths2};
            }''')
            self.assertEqual(d1['a'], d1['b'])
        finally:
            page.close()

    def test_drag_only_reroutes_incident_edges(self):
        page = self._open(self.base)
        try:
            # ensure comments-users and posts-users both exist
            page.wait_for_timeout(50)
            before = page.evaluate('''() => {
                const unt = document.querySelector(
                    '.er-edge[data-source="comments"][data-target="users"] path,'
                  + '.er-edge[data-source="users"][data-target="comments"] path');
                const mov = document.querySelector(
                    '.er-edge[data-source="posts"][data-target="users"] path,'
                  + '.er-edge[data-source="users"][data-target="posts"] path');
                return {
                    n: document.querySelectorAll('.er-edge').length,
                    unt: unt && unt.getAttribute('d'),
                    mov: mov && mov.getAttribute('d'),
                    posts: {...nodePos.posts},
                };
            }''')
            self.assertIsNotNone(before['unt'])
            self.assertIsNotNone(before['mov'])
            rect = page.evaluate('''() => {
                const r = document.querySelector('svg').getBoundingClientRect();
                return {left:r.left, top:r.top};
            }''')
            view = page.evaluate('({vx, vy, vs})')
            to_client = lambda wx, wy: (rect['left'] + view['vx'] + wx * view['vs'],
                                         rect['top'] + view['vy'] + wy * view['vs'])
            sx, sy = to_client(before['posts']['x'], before['posts']['y'])
            tx, ty = to_client(before['posts']['x'] + 350, before['posts']['y'] + 200)
            page.mouse.move(sx, sy)
            page.mouse.down()
            page.keyboard.down('Alt')
            page.mouse.move(tx, ty, steps=6)
            page.keyboard.up('Alt')
            page.mouse.up()
            after = page.evaluate('''() => {
                const unt = document.querySelector(
                    '.er-edge[data-source="comments"][data-target="users"] path,'
                  + '.er-edge[data-source="users"][data-target="comments"] path');
                const mov = document.querySelector(
                    '.er-edge[data-source="posts"][data-target="users"] path,'
                  + '.er-edge[data-source="users"][data-target="posts"] path');
                return {
                    n: document.querySelectorAll('.er-edge').length,
                    unt: unt && unt.getAttribute('d'),
                    mov: mov && mov.getAttribute('d'),
                };
            }''')
            self.assertEqual(before['n'], after['n'])
            self.assertEqual(before['unt'], after['unt'],
                             'non-incident edge path must be unchanged by drag')
            self.assertNotEqual(before['mov'], after['mov'],
                                'incident edge must re-route with the drag')
        finally:
            page.close()

    def test_export_svg_includes_routed_paths(self):
        page = self._open(self.base)
        try:
            info = page.evaluate('''() => {
                const built = buildExportSvg();
                const svg = new XMLSerializer().serializeToString(built.svg);
                const n = (svg.match(/class="er-edge/g) || []).length;
                return {
                    n,
                    hasPath: svg.includes('<path'),
                    hasMarker: svg.includes('marker-') || svg.includes('marker'),
                    len: svg.length,
                };
            }''')
            self.assertGreater(info['n'], 0)
            self.assertTrue(info['hasPath'])
            self.assertTrue(info['hasMarker'])
        finally:
            page.close()

    def test_through_label_rect_clears_all_tables_including_endpoints(self):
        """throughLabelPos must evacuate the full label pill (not just its
        center), and drawEdge must apply it to an orthogonal route."""
        page = self._open(self.route_path)
        try:
            result = page.evaluate('''() => {
                // Seed deliberately inside left_t; large pill would still overlap
                // if only the center were nudged 6px past the edge.
                nodePos.left_t = {x: 0, y: 0};
                nodePos.right_t = {x: 400, y: 0};
                nodePos.mid_t = {x: 200, y: 300};
                nodePos.top_t = {x: 600, y: 0};
                nodePos.bot_t = {x: 600, y: 300};
                for (const t of Object.keys(nodePos)) nodeSize[t] = calcSize(t);
                edgeObstacles = getDisplayTables();
                const lw = 80, lh = 14;
                const seed = {x: nodePos.left_t.x, y: nodePos.left_t.y}; // center of left_t
                const mid = throughLabelPos(seed, lw, lh);
                const lx0 = mid.x - lw/2, lx1 = mid.x + lw/2;
                const ly0 = mid.y - lh/2, ly1 = mid.y + lh/2;
                const hits = [];
                for (const t of edgeObstacles) {
                    const p = nodePos[t], s = nodeSize[t];
                    const x0 = p.x - s.w/2, x1 = p.x + s.w/2;
                    const y0 = p.y - s.h/2, y1 = p.y + s.h/2;
                    if (lx0 < x1 && lx1 > x0 && ly0 < y1 && ly1 > y0) hits.push(t);
                }
                // Fallback seed path: raw curve mid inside mid_t, then evacuate
                const fallbackSeed = {x: nodePos.mid_t.x, y: nodePos.mid_t.y};
                const mid2 = throughLabelPos(fallbackSeed, lw, lh);
                const hits2 = [];
                {
                    const a0 = mid2.x - lw/2, a1 = mid2.x + lw/2;
                    const b0 = mid2.y - lh/2, b1 = mid2.y + lh/2;
                    for (const t of edgeObstacles) {
                        const p = nodePos[t], s = nodeSize[t];
                        const x0 = p.x - s.w/2, x1 = p.x + s.w/2;
                        const y0 = p.y - s.h/2, y1 = p.y + s.h/2;
                        if (a0 < x1 && a1 > x0 && b0 < y1 && b1 > y0) hits2.push(t);
                    }
                }
                // Exercise the real drawEdge path. Wrap routeEdge so its seed is
                // deliberately inside the endpoint; do not reproduce its label code.
                const e = {source:'left_t', target:'right_t',
                           assocs:[{from:'left_t', type:'has_many', target:'right_t',
                                    through:'join_table'}]};
                const originalRouteEdge = routeEdge;
                routeEdge = edge => {
                    const r = originalRouteEdge(edge);
                    r.thrSeed = {x: nodePos.left_t.x, y: nodePos.left_t.y};
                    return r;
                };
                const layer = svgEl('g');
                drawEdge(layer, e);
                routeEdge = originalRouteEdge;
                const pill = layer.querySelector('.e-lbg');
                const thrMid = {x:+pill.getAttribute('x') + +pill.getAttribute('width')/2,
                                y:+pill.getAttribute('y') + +pill.getAttribute('height')/2};
                const thrLw = +pill.getAttribute('width'), thrLh = +pill.getAttribute('height');
                const thrHits = [];
                {
                    const a0 = thrMid.x - thrLw/2, a1 = thrMid.x + thrLw/2;
                    const b0 = thrMid.y - thrLh/2, b1 = thrMid.y + thrLh/2;
                    for (const t of edgeObstacles) {
                        const p = nodePos[t], s = nodeSize[t];
                        const x0 = p.x - s.w/2, x1 = p.x + s.w/2;
                        const y0 = p.y - s.h/2, y1 = p.y + s.h/2;
                        if (a0 < x1 && a1 > x0 && b0 < y1 && b1 > y0) thrHits.push(t);
                    }
                }
                return {hits, hits2, thrHits, mid, mid2, thrMid};
            }''')
            self.assertEqual(result['hits'], [],
                             f'label rect still overlaps tables after evacuate: {result}')
            self.assertEqual(result['hits2'], [],
                             f'fallback-style seed still overlaps: {result}')
            self.assertEqual(result['thrHits'], [],
                             f'drawEdge thrSeed path still overlaps endpoints: {result}')
        finally:
            page.close()

    def test_fallback_curve_seed_uses_through_label_evacuate(self):
        """routeEdgeBezierFallback thrSeed must go through throughLabelPos in drawEdge."""
        page = self._open(self.route_path)
        try:
            result = page.evaluate('''() => {
                nodePos.left_t = {x: 0, y: 0};
                nodePos.right_t = {x: 400, y: 0};
                nodePos.mid_t = {x: 200, y: 0};
                nodePos.top_t = {x: 800, y: -100};
                nodePos.bot_t = {x: 800, y: 100};
                nodeSize.left_t = {w: 100, h: 100};
                nodeSize.right_t = {w: 100, h: 100};
                nodeSize.mid_t = {w: 90, h: 90};
                nodeSize.top_t = {w: 140, h: 80};
                nodeSize.bot_t = {w: 140, h: 80};
                edgeObstacles = getDisplayTables();
                const e = {source:'left_t', target:'right_t',
                           assocs:[{from:'left_t', type:'has_many', target:'right_t',
                                    through:'payments_join'}]};
                // Force drawEdge down its real fallback result and place the
                // fallback seed in mid_t, where the full pill must be evacuated.
                const originalRouteEdge = routeEdge;
                routeEdge = edge => {
                    const r = routeEdgeBezierFallback(
                        edge, nodePos.left_t, nodeSize.left_t,
                        nodePos.right_t, nodeSize.right_t);
                    r.thrSeed = {x: nodePos.mid_t.x, y: nodePos.mid_t.y};
                    return r;
                };
                const layer = svgEl('g');
                drawEdge(layer, e);
                routeEdge = originalRouteEdge;
                const path = layer.querySelector('path');
                const pill = layer.querySelector('.e-lbg');
                const lw = +pill.getAttribute('width'), lh = +pill.getAttribute('height');
                const mid = {x:+pill.getAttribute('x')+lw/2,
                             y:+pill.getAttribute('y')+lh/2};
                const hits = [];
                const a0 = mid.x - lw/2, a1 = mid.x + lw/2;
                const b0 = mid.y - lh/2, b1 = mid.y + lh/2;
                for (const t of edgeObstacles) {
                    const p = nodePos[t], s = nodeSize[t];
                    const x0 = p.x - s.w/2, x1 = p.x + s.w/2;
                    const y0 = p.y - s.h/2, y1 = p.y + s.h/2;
                    if (a0 < x1 && a1 > x0 && b0 < y1 && b1 > y0) hits.push(t);
                }
                return {isCurve: path.getAttribute('d').includes(' C '), hits, mid};
            }''')
            self.assertTrue(result['isCurve'], f'expected actual fallback curve: {result}')
            self.assertEqual(result['hits'], [],
                             f'through label rect must clear all tables: {result}')
        finally:
            page.close()

    def test_through_label_dense_nested_boxes_has_bounded_clear_fallback(self):
        """Exhaust the 24-step local evacuation and require the deterministic
        global-bbox fallback to return a fully clear pill."""
        page = self._open(self.route_path)
        try:
            result = page.evaluate('''() => {
                const savedObstacles = edgeObstacles;
                const nestedNames = [];
                edgeObstacles = [];
                // Increasing nested boxes ensure that escaping one box still
                // lands inside the next, consuming the local-search budget.
                for (let i=0; i<30; i++) {
                    const name = `nested_${i}`;
                    nestedNames.push(name);
                    nodePos[name] = {x:0, y:0};
                    nodeSize[name] = {w:100+i*20, h:100+i*20};
                    edgeObstacles.push(name);
                }
                const lw=80, lh=14, seed={x:0,y:0};
                const mid=throughLabelPos(seed,lw,lh);
                const hits=edgeObstacles.filter(t => {
                    const p=nodePos[t], s=nodeSize[t];
                    return rectsOverlap(mid.x-lw/2,mid.y-lh/2,
                                        mid.x+lw/2,mid.y+lh/2,
                                        p.x-s.w/2,p.y-s.h/2,
                                        p.x+s.w/2,p.y+s.h/2);
                });
                const globalRight=Math.max(...edgeObstacles.map(
                    t => nodePos[t].x+nodeSize[t].w/2));
                const out={mid,hits,globalRight,
                           usedFallback:mid.x===globalRight+lw/2+4};
                for (const name of nestedNames) {
                    delete nodePos[name];
                    delete nodeSize[name];
                }
                edgeObstacles=savedObstacles;
                return out;
            }''')
            self.assertEqual(result['hits'], [], result)
            self.assertTrue(result['usedFallback'], result)
            self.assertEqual(result['mid']['y'], 0, result)
        finally:
            page.close()


def _build_html_grid_fixture():
    tables = erd.mysql_ir(TABLE_ROWS, COL_ROWS, FK_ROWS, INDEX_ROWS)
    groups_cfg = [
        {'id': 'content', 'title': 'Content', 'tables': ['posts', 'comments'], 'color': '#0d9488'},
    ]
    notes_cfg = [
        {'id': 'n-table', 'target': {'type': 'table', 'table': 'users'},
         'title': 'User retention', 'text': 'Do not delete without archiving first.'},
        {'id': 'n-rel', 'target': {'type': 'relation', 'source_table': 'posts',
                                   'target_table': 'users', 'foreign_key': 'user_id'},
         'text': 'Posts survive user anonymization.'},
    ]
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'grid_e2e_fixture', groups=groups_cfg, notes=notes_cfg, groups_label='test')
    return out


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestLaneRouting(unittest.TestCase):
    """Whole-diagram routing (routeAllEdges) and the row-gap compaction."""

    @classmethod
    def setUpClass(cls):
        # a hub with 24 dependents of very different heights, some of them
        # related to each other: wraps into several rows, so many edges must
        # detour around tables
        names = [f'spoke_{i:02d}' for i in range(24)]
        table_rows = [('hub', '')] + [(n, '') for n in names]
        col_rows = [_col('hub', 'id', key='PRI')]
        col_rows += [_col('hub', f'attr_{k}') for k in range(8)]
        fk_rows = []
        for i, n in enumerate(names):
            col_rows += [_col(n, 'id', key='PRI'), _col(n, 'hub_id', key='MUL')]
            col_rows += [_col(n, f'attr_{k}') for k in range((i * 5) % 12)]
            fk_rows.append((n, 'hub_id', 'hub'))
            if i % 3 == 0 and i:
                col_rows.append(_col(n, 'peer_id', key='MUL'))
                fk_rows.append((n, 'peer_id', names[(i * 7) % 24]))
        tables = erd.mysql_ir(table_rows, col_rows, fk_rows, [('hub', 'PRIMARY', 0, 1, 'id')])
        cls.path = Path(tempfile.mkdtemp()) / 'lanes.html'
        erd._finish(tables, SimpleNamespace(
            output=str(cls.path), models=None, excel=None, max_rows=15,
            only=None, exclude=None, infer_fk=False), 'e2e_lanes')
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={'width': 1400, 'height': 900})
        self.addCleanup(self.page.close)
        self.page.goto(self.path.as_uri())
        self.page.wait_for_function('Object.keys(nodePos).length > 0')
        self.page.evaluate("""() => {
            layoutOrientation = 'vertical';
            for (const k in nodePos) delete nodePos[k];
            renderDiagram();
            // self-relations (spoke_12 has one) are loops, not planned routes
            window.planned = () => {
                const es = getDisplayEdges(getDisplayTables()).filter(e => e.source !== e.target);
                const rs = routeAllEdges(es);
                return es.map(e => ({e, r: rs.get(edgeKey(e))}));
            };
        }""")

    def test_every_edge_is_planned_and_clears_the_tables(self):
        res = self.page.evaluate("""() => planned().map(({e, r}) => ({
            id: e.source + '-' + e.target, kind: r && r.kind,
            hits: !r || polylineHitsObstacles(r.pts, e) || polylineHitsEndpointInteriors(r.pts, e),
            legs: r && firstLastLegsOk(r.pts)}))""")
        self.assertGreater(sum(x['kind'] == 'lane' for x in res), 5, 'fixture should force detours')
        for x in res:
            self.assertIn(x['kind'], ('straight', 'lane'), x)
            self.assertFalse(x['hits'], x)
            self.assertTrue(x['legs'], x)

    def test_straight_is_kept_exactly_when_clear(self):
        bad = self.page.evaluate("""() => planned()
            .filter(({e, r}) => (r.kind === 'straight') !== !!routeStraight(e)).length""")
        self.assertEqual(bad, 0)

    def test_lanes_do_not_run_on_top_of_each_other(self):
        shared = self.page.evaluate("""() => {
            const segs = [];
            planned().forEach(({r}, n) => { for (let i = 0; i < r.pts.length - 1; i++) {
                const a = r.pts[i], b = r.pts[i+1];
                if (Math.abs(a.x-b.x) < .5) segs.push([n, 'v', a.x, Math.min(a.y,b.y), Math.max(a.y,b.y)]);
                else if (Math.abs(a.y-b.y) < .5) segs.push([n, 'h', a.y, Math.min(a.x,b.x), Math.max(a.x,b.x)]);
            }});
            const out = [];
            segs.forEach((s, i) => segs.slice(i+1).forEach(t => {
                if (s[0] !== t[0] && s[1] === t[1] && Math.abs(s[2]-t[2]) < 4
                    && Math.min(s[4],t[4]) - Math.max(s[3],t[3]) > 6) out.push([s, t]);
            }));
            return out;
        }""")
        self.assertEqual(shared, [])

    def test_plan_is_deterministic(self):
        same = self.page.evaluate("""() => {
            const a = planned().map(x => x.r.d).join();
            _laneCache = {key: null, routes: null};
            return a === planned().map(x => x.r.d).join();
        }""")
        self.assertTrue(same)

    def test_drop_keeps_unaffected_routes(self):
        res = self.page.evaluate("""() => {
            const before = new Map(planned().map(({e, r}) => [edgeKey(e), r.d]));
            nodePos.spoke_05 = {x: nodePos.spoke_05.x + 12, y: nodePos.spoke_05.y + 8};
            const es = getDisplayEdges(getDisplayTables()).filter(e => e.source !== e.target);
            const old = _laneCache.routes, after = routeAllEdges(es, new Set(['spoke_05']));
            let changed = 0, wrong = 0, hits = 0;
            es.forEach(e => {
                const k = edgeKey(e), r = after.get(k);
                if (polylineHitsObstacles(r.pts, e)) hits++;
                if (before.get(k) === r.d) return;
                changed++;
                if (e.source !== 'spoke_05' && e.target !== 'spoke_05'
                    && !polylineHitsObstacles(old.get(k).pts, e)) wrong++;
            });
            return {changed, wrong, hits};
        }""")
        self.assertGreater(res['changed'], 0)
        self.assertEqual((res['wrong'], res['hits']), (0, 0))

    def test_obstacle_index_agrees_with_checking_every_table(self):
        # the grid is only a shortcut: same hits and distances as a plain loop
        bad = self.page.evaluate("""() => {
            let seed = 7;
            const rnd = n => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648 * n;
            const ts = getDisplayTables(), bad = [];
            let hits = 0;
            for (const spread of [300, 1500, 9000]) {
                ts.forEach(t => { nodePos[t] = {x: rnd(spread), y: rnd(spread)}; });
                nodePos[ts[0]] = {x: spread * 20, y: 0}; // one table far out
                edgeObstacles = ts;
                withObstacles(() => { for (let n = 0; n < 1500; n++) {
                    const e = {source: ts[n % ts.length], target: ts[(n + 1) % ts.length]};
                    const a = {x: rnd(spread * 1.4) - spread * .2, y: rnd(spread * 1.4) - spread * .2};
                    // slanted, vertical, horizontal, nearly vertical
                    const b = [{x: rnd(spread), y: rnd(spread)}, {x: a.x, y: rnd(spread)},
                               {x: rnd(spread), y: a.y}, {x: a.x + 1e-7, y: rnd(spread)}][n % 4];
                    const boxes = ts.filter(t => t !== e.source && t !== e.target).map(edgeExpandedBox);
                    const hit = boxes.some(x => segmentHitsBox(a.x, a.y, b.x, b.y, x));
                    const gap = hit ? 0 : Math.min(...boxes.map(x => Math.hypot(
                        Math.max(0, x.x0 - Math.max(a.x, b.x), Math.min(a.x, b.x) - x.x1),
                        Math.max(0, x.y0 - Math.max(a.y, b.y), Math.min(a.y, b.y) - x.y1))));
                    hits += hit;
                    if (polylineHitsObstacles([a, b], e) !== hit
                        || polylineMinClearance([a, b], e) !== gap) bad.push([spread, n]);
                } });
            }
            return {bad, hits};
        }""")
        self.assertEqual(bad['bad'], [])
        self.assertGreater(bad['hits'], 100)

    def test_edges_that_cannot_be_planned_are_still_drawn(self):
        # overlapping tables leave no free port
        n = self.page.evaluate("""() => {
            getDisplayTables().forEach(t => { nodePos[t] = {x: 0, y: 0}; });
            nodePos.spoke_01 = {x: 5, y: 5};
            renderDiagram();
            return [document.querySelectorAll('.er-edge path').length,
                    getDisplayEdges(getDisplayTables()).length];
        }""")
        self.assertEqual(n[0], n[1])

    def _layout_stats(self, orientation):
        return self.page.evaluate("""o => {
            const ts = getDisplayTables();
            layoutOrientation = o;
            gridLayout(ts, undefined, false);
            const pos = JSON.stringify(ts.map(t => nodePos[t]));
            gridLayout(ts, undefined, false);
            const b = layoutBBoxOf(ts), es = getDisplayEdges(ts).filter(e => e.source !== e.target);
            let cross = 0;
            const p = t => nodePos[t];
            const side = (a, b, c) => (b.x-a.x)*(c.y-a.y) - (b.y-a.y)*(c.x-a.x);
            es.forEach((e, i) => es.slice(i+1).forEach(f => {
                if ([f.source, f.target].some(t => t === e.source || t === e.target)) return;
                const [q, r, u, v] = [e.source, e.target, f.source, f.target].map(p);
                if (side(q,r,u)*side(q,r,v) < 0 && side(u,v,q)*side(u,v,r) < 0) cross++;
            }));
            return {cross, w: b.w, h: b.h, overlap: anyNodeOverlap(ts),
                    same: pos === JSON.stringify(ts.map(t => nodePos[t]))};
        }""", orientation)

    def test_ordering_reduces_crossings_and_is_deterministic(self):
        res = self._layout_stats('vertical')
        self.assertFalse(res['overlap'])
        self.assertTrue(res['same'], 'same input must give the same layout')
        # baseline: the same slots filled in alphabetical order
        base = self.page.evaluate("""() => {
            const ts = getDisplayTables().filter(t => t !== 'hub').sort();
            const slots = ts.map(t => ({...nodePos[t]})).sort((a, b) => a.y - b.y || a.x - b.x);
            ts.forEach((t, i) => { nodePos[t] = slots[i]; });
            const es = getDisplayEdges(getDisplayTables()).filter(e => e.source !== e.target);
            const side = (a, b, c) => (b.x-a.x)*(c.y-a.y) - (b.y-a.y)*(c.x-a.x);
            let n = 0;
            es.forEach((e, i) => es.slice(i+1).forEach(f => {
                if ([f.source, f.target].some(t => t === e.source || t === e.target)) return;
                const [q, r, u, v] = [e.source, e.target, f.source, f.target].map(t => nodePos[t]);
                if (side(q,r,u)*side(q,r,v) < 0 && side(u,v,q)*side(u,v,r) < 0) n++;
            }));
            return n;
        }""")
        self.assertLess(res['cross'], base)

    def test_horizontal_wraps_into_stacks_only_when_it_fits_better(self):
        wide = self._layout_stats('horizontal')
        self.assertFalse(wide['overlap'])
        self.assertTrue(wide['same'])
        # right-hand side: branches start at several distances from the hub, and
        # the diagram is much shorter than those tables in a single column
        stacks = lambda: self.page.evaluate("""() => {
            const right = getDisplayTables().filter(t => nodePos[t].x > nodePos.hub.x);
            return {starts: new Set(right.map(t => Math.round(nodePos[t].x - nodeSize[t].w/2))).size,
                    column: right.reduce((s, t) => s + nodeSize[t].h + 60, -60)};
        }""")
        many = stacks()
        self.assertGreater(many['starts'], 1)
        self.assertLess(wide['h'], many['column'] * 0.7)
        # with only a few branches there is nothing to gain: one stack
        self.page.evaluate("""() => getDisplayTables().forEach(t => {
            if (!['hub', 'spoke_01', 'spoke_02', 'spoke_04', 'spoke_05'].includes(t)) excludedTables.add(t);
        })""")
        self._layout_stats('horizontal')
        self.assertEqual(stacks()['starts'], 1)

    _FOUR_TABLES = """
        const [a, b, c, d] = ['hub', 'spoke_01', 'spoke_02', 'spoke_04'];
        const put = (t, x, y, w, h) => { nodeSize[t] = {w, h}; nodePos[t] = {x: x+w/2, y: y+h/2}; };
        const route = (s, t) => {
            _laneCache = {key: null, routes: null, rest: null};
            const e = {source: s, target: t, assocs: []};
            return [e, routeAllEdges([e]).get(edgeKey(e))];
        };
    """

    def test_a_table_touching_the_target_does_not_cover_the_line_end(self):
        res = self.page.evaluate("() => {" + self._FOUR_TABLES + """
            // c touches the bottom of the small table b, so its margin covers
            // b's lowest port; the lines come from below, where that is nearest
            const out = [];
            for (const ax of [-500, 500]) for (let y = 300; y < 310; y++) {
                put(b, 0, y, 200, 26); put(c, 0, y + 26, 200, 300); put(a, ax, 700, 200, 200);
                edgeObstacles = [a, b, c];
                const [e, r] = route(a, b);
                out.push({kind: r && r.kind, hits: !r || polylineHitsObstacles(r.pts, e)});
            }
            return out;
        }""")
        for r in res:
            self.assertEqual(r, {'kind': 'lane', 'hits': False})

    def test_float_noise_on_a_table_margin_is_not_a_free_lane(self):
        hits = self.page.evaluate("() => {" + self._FOUR_TABLES + """
            // the margin of d falls on a lattice line, give or take 1e-13
            const out = [];
            for (const noise of [0, 1e-13, -1e-13]) for (let x = 300; x < 310; x++) {
                put(a, 0, 0, 200, 200); put(b, 600, 0, 200, 200);
                put(d, x + EDGE_CLEAR + noise, -200 + EDGE_CLEAR + noise, 100, 600);
                edgeObstacles = [a, b, d];
                const [e, r] = route(a, b);
                if (!r || polylineHitsObstacles(r.pts, e)) out.push([noise, x]);
            }
            return out;
        }""")
        self.assertEqual(hits, [])

    def test_redraw_without_changes_reuses_every_route(self):
        res = self.page.evaluate("""() => {
            const paths = () => [...document.querySelectorAll('#edge-layer path')].map(p => p.getAttribute('d')).join();
            // lattice "too big": every edge that can't run straight falls back to routeEdge()
            const lanes = routeLanes, one = routeEdge;
            let calls = 0;
            routeLanes = () => {};
            routeEdge = e => { calls++; return one(e); };
            try {
                _laneCache = {key: null, routes: null, rest: null};
                renderDiagram();
                const first = calls, before = paths();
                renderDiagram();
                return {first, again: calls - first, same: before === paths()};
            } finally { routeLanes = lanes; routeEdge = one; }
        }""")
        self.assertGreater(res['first'], 0)
        self.assertEqual(res['again'], 0)
        self.assertTrue(res['same'])

    def test_row_gaps_are_closed_without_overlap(self):
        res = self.page.evaluate("""() => {
            const ts = getDisplayTables().filter(t => t !== 'hub'), hub = nodePos.hub, loose = [];
            const box = t => ({x: nodePos[t].x, w: nodeSize[t].w, h: nodeSize[t].h,
                               y: nodePos[t].y});
            ts.forEach(t => {
                const a = box(t), dir = a.y > hub.y ? 1 : -1;
                const near = (a.y - hub.y) * dir - a.h/2;
                // must rest against the hub's band or a table in its own column
                const stops = [nodeSize.hub.h/2];
                ts.forEach(o => { const b = box(o), d = (b.y - hub.y) * dir;
                    if (o !== t && d > 0 && d < near && Math.abs(a.x-b.x) < (a.w+b.w)/2 + 40) stops.push(d + b.h/2);
                });
                if (Math.abs(near - Math.max(...stops) - 60) > 1) loose.push(t);
            });
            return {loose, overlap: anyNodeOverlap(getDisplayTables())};
        }""")
        self.assertEqual(res, {'loose': [], 'overlap': False})


class TestSchemaGridModal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not HAVE_PLAYWRIGHT:
            raise unittest.SkipTest('playwright not installed')
        cls.html_path = _build_html_grid_fixture()
        try:
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch(headless=True)
        except Exception as e:
            raise unittest.SkipTest(f'Chromium not available: {e}')

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')

    def tearDown(self):
        self.page.close()

    def test_grid_modal_open_and_close(self):
        modal = self.page.locator('#schema-grid-modal')
        self.assertTrue(modal.is_hidden())
        self.page.click('#btn-grid-modal')
        self.assertFalse(modal.is_hidden())
        self.page.click('#btn-grid-modal-close')
        self.assertTrue(modal.is_hidden())

    def test_grid_modal_tabs_and_rows(self):
        self.page.click('#btn-grid-modal')
        self.assertEqual(self.page.inner_text('#grid-cnt-tables'), '5')
        self.page.click('#tab-btn-columns')
        cols_cnt = int(self.page.inner_text('#grid-cnt-cols'))
        self.assertGreater(cols_cnt, 5)

    def test_grid_modal_data_contracts_and_badges(self):
        self.page.click('#btn-grid-modal')
        # Check Group title 'Content' badge
        group_badges = self.page.eval_on_selector_all('.grid-badge-group', 'els => els.map(e => e.innerText)')
        self.assertIn('Content', group_badges)

        # Check Notes in default Detailed mode (.grid-note-text)
        note_texts = self.page.eval_on_selector_all('.grid-note-text', 'els => els.map(e => e.innerText)')
        self.assertTrue(any('User retention' in t for t in note_texts))

        # Switch to Compact mode and check Notes badge (.grid-badge-notes)
        self.page.click('#btn-grid-mode-compact')
        notes_badges = self.page.eval_on_selector_all('.grid-badge-notes', 'els => els.map(e => e.title)')
        self.assertTrue(any('User retention' in t for t in notes_badges))
        self.assertTrue(any('Posts survive' in t for t in notes_badges))

        # Switch to columns tab and check PK / FK badges
        self.page.click('#tab-btn-columns')
        pk_badges = self.page.eval_on_selector_all('.grid-badge-pk', 'els => els.map(e => e.innerText)')
        fk_badges = self.page.eval_on_selector_all('.grid-badge-fk', 'els => els.map(e => e.innerText)')
        self.assertIn('PK', pk_badges)
        self.assertIn('FK', fk_badges)

        # Relation note ('Posts survive') must be attached ONLY to posts.user_id, NOT posts.id or users.id
        posts_user_id_has_note = self.page.evaluate('''() => {
            const rows = schemaGrid.getFilteredColumnRows();
            const col = rows.find(r => r.tableName === 'posts' && r.name === 'user_id');
            const other = rows.find(r => r.tableName === 'posts' && r.name === 'id');
            return { userIdHasNote: col ? col.hasNotes : false, idHasNote: other ? other.hasNotes : false };
        }''')
        self.assertTrue(posts_user_id_has_note['userIdHasNote'])
        self.assertFalse(posts_user_id_has_note['idHasNote'])

    def test_grid_modal_tsv_csv_export_content(self):
        self.page.click('#btn-grid-modal')
        # Verify TSV output for Tables tab
        tsv_tables = self.page.evaluate('schemaGrid.toTSV()')
        self.assertIn('Group\tTable Name\tLogical Name\tComment', tsv_tables)
        self.assertIn('Content\tposts', tsv_tables)
        self.assertIn('User retention', tsv_tables)

        # Verify CSV output for Tables tab
        csv_tables = self.page.evaluate('schemaGrid.toCSV()')
        self.assertIn('"Group","Table Name","Logical Name"', csv_tables)
        self.assertIn('"Content","posts"', csv_tables)

        # Switch to Columns tab and verify TSV / CSV
        self.page.click('#tab-btn-columns')
        tsv_cols = self.page.evaluate('schemaGrid.toTSV()')
        self.assertIn('Table Name\tColumn Name\tLogical Name\tType', tsv_cols)
        self.assertIn('posts\tuser_id', tsv_cols)
        self.assertIn('FK', tsv_cols)

        csv_cols = self.page.evaluate('schemaGrid.toCSV()')
        self.assertIn('"Table Name","Column Name","Logical Name"', csv_cols)
        self.assertIn('"posts","user_id"', csv_cols)

    def test_grid_modal_filter(self):
        self.page.click('#btn-grid-modal')
        self.page.fill('#grid-search-input', 'users')
        self.assertEqual(self.page.inner_text('#grid-cnt-tables'), '1')
        self.page.click('#grid-search-clear')
        self.assertEqual(self.page.inner_text('#grid-cnt-tables'), '5')

    def test_grid_modal_advanced_filter_scope_and_exact_match(self):
        self.page.click('#btn-grid-modal')

        # 1. Scope: Table Name filter
        self.page.select_option('#grid-search-scope', 'table')
        self.page.fill('#grid-search-input', 'posts')
        self.assertEqual(self.page.inner_text('#grid-cnt-tables'), '1')
        
        # 'user_id' is a column name, should return 0 tables under Table Name scope
        self.page.fill('#grid-search-input', 'user_id')
        self.assertEqual(self.page.inner_text('#grid-cnt-tables'), '0')

        # 2. Scope: Column Name filter (searching 'user_id' returns tables containing user_id column, e.g. posts)
        self.page.select_option('#grid-search-scope', 'column')
        self.assertGreater(int(self.page.inner_text('#grid-cnt-tables')), 0)

        # 3. Exact Match test
        self.page.select_option('#grid-search-scope', 'all')
        self.page.check('#grid-search-exact')
        self.page.fill('#grid-search-input', 'user')  # partial match, exact should be 0
        self.assertEqual(self.page.inner_text('#grid-cnt-tables'), '0')

        self.page.fill('#grid-search-input', 'users')  # exact field match for table 'users'
        self.assertEqual(self.page.inner_text('#grid-cnt-tables'), '1')

    def test_grid_modal_table_link_navigates(self):
        self.page.click('#btn-grid-modal')
        self.page.click('[data-goto-table="posts"]')
        self.assertTrue(self.page.locator('#schema-grid-modal').is_hidden())
        selected = self.page.evaluate('[...selectedTables]')
        self.assertEqual(selected, ['posts'])

    def test_note_editing_and_config_export(self):
        # Click table 'users' to open right-pane details
        self.page.evaluate('selectOnly("users")')
        self.page.evaluate('showDetails()')

        # Click "+ Add Note" button
        self.page.click('#btn-add-table-note')
        self.assertFalse(self.page.locator('#note-edit-modal').is_hidden())

        # Fill and save new Note
        self.page.fill('#note-edit-text-val', 'Newly added test note content')
        self.page.click('#btn-note-save')

        # Ensure modal closes and new Note renders in right pane
        self.assertTrue(self.page.locator('#note-edit-modal').is_hidden())
        details_text = self.page.inner_text('#table-details')
        self.assertIn('Newly added test note content', details_text)

        # Test Relation Note addition with separated inputs
        self.page.click('#btn-add-table-note')
        self.page.select_option('#note-edit-scope', 'relation')
        self.page.fill('#note-edit-source-table', 'posts')
        self.page.fill('#note-edit-target-table', 'users')
        self.page.fill('#note-edit-foreign-key', 'user_id')
        self.page.fill('#note-edit-text-val', 'Relation note for posts to users')
        self.page.click('#btn-note-save')

        # Test Config JSON export evaluation and roundtrip contract
        config_json = self.page.evaluate('exportConfigJSON()')
        import json
        cfg = json.loads(config_json)
        self.assertEqual(cfg['version'], '1')
        self.assertIsInstance(cfg['notes'], list)
        
        # Verify valid config target structure: target = { "type": "table", "table": "users" }
        table_note_cfg = next(n for n in cfg['notes'] if n.get('text') == 'Newly added test note content')
        self.assertIn('id', table_note_cfg)
        self.assertEqual(table_note_cfg['target'], {'type': 'table', 'table': 'users'})

        rel_note_cfg = next(n for n in cfg['notes'] if n.get('text') == 'Relation note for posts to users')
        self.assertIn('id', rel_note_cfg)
        self.assertEqual(rel_note_cfg['target'], {
            'type': 'relation',
            'source_table': 'posts',
            'target_table': 'users',
            'foreign_key': 'user_id'
        })


def _build_html_note_display_bug_fixture():
    # Regression fixture for the noteText()/noteDisplayText() split. Before
    # the fix, the Grid's inline note editor seeded itself from noteText() —
    # the *search* aggregate (title + text + link labels + table/target
    # names) — and saved that whole blob back as the note's `text`. One
    # save-without-typing therefore corrupted the note permanently. This note
    # carries title + text + a link, attached to a table, reproducing the
    # exact composition measured in the diagnosis:
    #   BEFORE : "Do not delete without archiving first."
    #   SEEDED (pre-fix): "User retention Do not delete without archiving
    #             first. ADR-7 users"
    tables = erd.mysql_ir(TABLE_ROWS, COL_ROWS, FK_ROWS, INDEX_ROWS)
    notes_cfg = [
        {'id': 'n-table', 'target': {'type': 'table', 'table': 'users'},
         'title': 'User retention', 'text': 'Do not delete without archiving first.',
         'links': [{'label': 'ADR-7', 'url': 'https://example.com/adr/7'}]},
    ]
    args = SimpleNamespace(output='', models=None, excel=None, max_rows=15,
                            only=None, exclude=None, infer_fk=False)
    tmp = tempfile.mkdtemp()
    out = Path(tmp) / 'out.html'
    args.output = str(out)
    erd._finish(tables, args, 'note_display_bug_fixture', notes=notes_cfg, notes_label='test')
    return out


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestNoteDisplayVsSearchSplit(unittest.TestCase):
    """Bug 1: noteText() is the search aggregate and must stay that way for
    filtering; display and inline-edit seeding must go through the separate
    noteDisplayText() helper (or, for the editor, the note's own `text` field
    directly) so editing a note never round-trips the aggregate back into
    `text`."""

    @classmethod
    def setUpClass(cls):
        if not HAVE_PLAYWRIGHT:
            raise unittest.SkipTest('playwright not installed')
        cls.html_path = _build_html_note_display_bug_fixture()
        try:
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch(headless=True)
        except Exception as e:
            raise unittest.SkipTest(f'Chromium not available: {e}')

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')

    def tearDown(self):
        self.page.close()

    def test_inline_editor_save_without_typing_preserves_note_byte_identical(self):
        original_text = 'Do not delete without archiving first.'
        self.page.click('#btn-grid-modal')
        # Open the inline editor for the 'users' table's note cell (Detailed
        # mode is the default, so the note renders as .grid-note-text).
        self.page.click('[data-grid-table="users"] .grid-note-text')
        textarea = self.page.locator('.grid-inline-textarea')
        # The seed itself must be just note.text, not the search aggregate —
        # this is the actual corrupting line, so check it before even saving.
        self.assertEqual(textarea.input_value(), original_text)
        self.page.click('.grid-inline-save')
        note = self.page.evaluate(
            "NOTES.find(n => n.scope === 'table' && n.table === 'users')"
        )
        self.assertEqual(note['text'], original_text)
        self.assertEqual(note['title'], 'User retention')
        self.assertEqual(note['links'], [{'label': 'ADR-7', 'url': 'https://example.com/adr/7'}])

    def test_grid_note_cell_display_excludes_table_name_and_link_label(self):
        self.page.click('#btn-grid-modal')
        cell_text = self.page.inner_text('[data-grid-table="users"] .grid-note-text')
        self.assertIn('Do not delete without archiving first.', cell_text)
        self.assertNotIn('users', cell_text)
        self.assertNotIn('ADR-7', cell_text)

    def test_filter_still_matches_note_via_search_only_aggregate_field(self):
        # 'ADR-7' is a link label: present in noteText() (used for filtering)
        # but deliberately excluded from noteDisplayText() (used for
        # display/editing). This is the regression guard for the split —
        # without it, someone could "simplify" the filter onto the display
        # helper and searches on title/link/table/target would silently stop
        # matching.
        self.page.click('#btn-grid-modal')
        self.page.select_option('#grid-search-scope', 'all')
        self.page.fill('#grid-search-input', 'ADR-7')
        self.assertEqual(self.page.inner_text('#grid-cnt-tables'), '1')

    def test_standalone_readonly_view_renders_without_js_error(self):
        # openSchemaGridInNewTab() builds a separate standalone HTML document
        # with its own re-declared noteText/notesForTable/notesForColumn/
        # isFkCol, then inlines SchemaGrid.toString(). If SchemaGrid calls a
        # helper (noteDisplayText) that bundle doesn't also define, the tab
        # dies with a ReferenceError instead of rendering.
        self.page.click('#btn-grid-modal')
        errors = []
        with self.page.context.expect_page() as new_page_info:
            self.page.click('#btn-grid-newtab')
        popup = new_page_info.value
        popup.on('pageerror', lambda exc: errors.append(str(exc)))
        popup.wait_for_load_state('domcontentloaded')
        popup.wait_for_timeout(200)
        row_count = popup.eval_on_selector_all('.schema-grid-table tbody tr', 'els => els.length')
        self.assertGreater(row_count, 0)
        self.assertEqual(errors, [])
        popup.close()


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestConfigDirtyBadgeHiding(unittest.TestCase):
    """Bug 2: updateConfigDirtyUI() adds the `hidden` class to
    #config-dirty-badge three seconds after the config goes clean, but the
    only `.hidden` rule in the stylesheet was `.modal-backdrop.hidden` — so
    the class did nothing and the '✓ Changes exported' badge stayed visible
    forever, even on a diagram nobody ever touched."""

    @classmethod
    def setUpClass(cls):
        if not HAVE_PLAYWRIGHT:
            raise unittest.SkipTest('playwright not installed')
        cls.html_path = _build_html()
        try:
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch(headless=True)
        except Exception as e:
            raise unittest.SkipTest(f'Chromium not available: {e}')

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')

    def tearDown(self):
        self.page.close()

    def test_badge_hides_after_timer_on_fresh_unedited_load(self):
        badge = self.page.locator('#config-dirty-badge')
        # updateConfigDirtyUI() schedules the hide 3000ms after load; give it
        # comfortable margin.
        self.page.wait_for_timeout(3300)
        self.assertTrue(badge.is_hidden())

    def test_badge_becomes_visible_again_once_an_edit_marks_config_dirty(self):
        badge = self.page.locator('#config-dirty-badge')
        self.page.wait_for_timeout(3300)
        self.assertTrue(badge.is_hidden())
        self.page.evaluate('markConfigDirty()')
        self.assertTrue(badge.is_visible())
        self.assertIn('Unexported changes', badge.inner_text())


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestModalEscapeAndBackgroundClick(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_path = _build_html_grid_fixture()
        try:
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch(headless=True)
        except Exception as e:
            raise unittest.SkipTest(f'Chromium not available: {e}')

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')

    def tearDown(self):
        self.page.close()

    def test_stacked_modals_escape_closes_only_top_modal_3_patterns(self):
        # Pattern 1: Grid modal + Proposed Table modal
        self.page.click('#btn-grid-modal')
        self.assertFalse(self.page.locator('#schema-grid-modal').is_hidden())
        self.page.click('#btn-grid-add-table')
        self.assertFalse(self.page.locator('#proposed-table-modal').is_hidden())

        # First Escape: closes top modal (#proposed-table-modal), bottom (#schema-grid-modal) remains open
        self.page.keyboard.press('Escape')
        self.assertTrue(self.page.locator('#proposed-table-modal').is_hidden())
        self.assertFalse(self.page.locator('#schema-grid-modal').is_hidden())

        # Second Escape: closes bottom modal (#schema-grid-modal)
        self.page.keyboard.press('Escape')
        self.assertTrue(self.page.locator('#schema-grid-modal').is_hidden())

        # Pattern 2: Grid modal + Proposed Column modal
        self.page.click('#btn-grid-modal')
        self.page.click('#btn-grid-add-col')
        self.assertFalse(self.page.locator('#proposed-column-modal').is_hidden())
        self.assertFalse(self.page.locator('#schema-grid-modal').is_hidden())

        self.page.keyboard.press('Escape')
        self.assertTrue(self.page.locator('#proposed-column-modal').is_hidden())
        self.assertFalse(self.page.locator('#schema-grid-modal').is_hidden())

        self.page.keyboard.press('Escape')
        self.assertTrue(self.page.locator('#schema-grid-modal').is_hidden())

        # Pattern 3: Grid modal + Unsaved Config modal (stacked)
        self.page.click('#btn-grid-modal')
        self.assertFalse(self.page.locator('#schema-grid-modal').is_hidden())
        self.page.evaluate('openUnsavedConfigModal()')
        self.assertFalse(self.page.locator('#unsaved-config-modal').is_hidden())

        # First Escape: closes top modal (#unsaved-config-modal), bottom (#schema-grid-modal) remains open
        self.page.keyboard.press('Escape')
        self.assertTrue(self.page.locator('#unsaved-config-modal').is_hidden())
        self.assertFalse(self.page.locator('#schema-grid-modal').is_hidden())

        # Second Escape: closes bottom modal (#schema-grid-modal)
        self.page.keyboard.press('Escape')
        self.assertTrue(self.page.locator('#schema-grid-modal').is_hidden())

    def test_all_5_modals_close_on_background_click(self):
        # Uses real browser coordinate clicks (position={x: 5, y: 5}) to exercise real hit testing
        # 1. schema-grid-modal
        self.page.click('#btn-grid-modal')
        self.assertFalse(self.page.locator('#schema-grid-modal').is_hidden())
        self.page.click('#schema-grid-modal', position={'x': 5, 'y': 5})
        self.assertTrue(self.page.locator('#schema-grid-modal').is_hidden())

        # 2. unsaved-config-modal
        self.page.evaluate('openUnsavedConfigModal()')
        self.assertFalse(self.page.locator('#unsaved-config-modal').is_hidden())
        self.page.click('#unsaved-config-modal', position={'x': 5, 'y': 5})
        self.assertTrue(self.page.locator('#unsaved-config-modal').is_hidden())

        # 3. proposed-table-modal
        self.page.click('#btn-grid-modal')
        self.page.click('#btn-grid-add-table')
        self.assertFalse(self.page.locator('#proposed-table-modal').is_hidden())
        self.page.click('#proposed-table-modal', position={'x': 5, 'y': 5})
        self.assertTrue(self.page.locator('#proposed-table-modal').is_hidden())
        self.page.click('#btn-grid-modal-close')

        # 4. proposed-column-modal
        self.page.click('#btn-grid-modal')
        self.page.click('#btn-grid-add-col')
        self.assertFalse(self.page.locator('#proposed-column-modal').is_hidden())
        self.page.click('#proposed-column-modal', position={'x': 5, 'y': 5})
        self.assertTrue(self.page.locator('#proposed-column-modal').is_hidden())
        self.page.click('#btn-grid-modal-close')

        # 5. note-edit-modal
        self.page.evaluate('openNoteModal({scope: "global", text: "hello"})')
        self.assertFalse(self.page.locator('#note-edit-modal').is_hidden())
        self.page.click('#note-edit-modal', position={'x': 5, 'y': 5})
        self.assertTrue(self.page.locator('#note-edit-modal').is_hidden())

    def test_escape_with_no_modals_open_preserves_priority_chain(self):
        # 1. Double click node to enter focus mode -> Escape exits focus mode
        self.page.dblclick('[data-name="users"]')
        self.assertTrue(self.page.evaluate('document.body.classList.contains("focus-mode")'))
        self.page.keyboard.press('Escape')
        self.assertFalse(self.page.evaluate('document.body.classList.contains("focus-mode")'))

        # 2. Word search input focused -> Escape clears search / unfocuses
        self.page.focus('#word-search')
        viewer_ui.fill(self.page, '#word-search', 'users')
        self.page.keyboard.press('Escape')
        self.assertEqual(self.page.input_value('#word-search'), '')

    def test_proposed_modal_input_cleared_on_escape_and_reopen(self):
        self.page.click('#btn-grid-modal')
        self.page.click('#btn-grid-add-table')
        self.page.fill('#prop-table-name', 'draft_table_name')
        self.page.fill('#prop-table-logical', 'draft_logical')

        # Escape closes without confirmation
        self.page.keyboard.press('Escape')
        self.assertTrue(self.page.locator('#proposed-table-modal').is_hidden())

        # Reopen clears all fields
        self.page.click('#btn-grid-add-table')
        self.assertEqual(self.page.input_value('#prop-table-name'), '')
        self.assertEqual(self.page.input_value('#prop-table-logical'), '')


if __name__ == '__main__':
    unittest.main()
