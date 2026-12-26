"""Browser tests for what someone sees when they first open a generated diagram:
the legend, the theme, the toolbar, the schema overview, and the phone layout
with touch."""
import unittest

from tests import viewer_ui

try:
    from tests.test_e2e import HAVE_PLAYWRIGHT, _build_html
except ImportError:
    from test_e2e import HAVE_PLAYWRIGHT, _build_html

if HAVE_PLAYWRIGHT:
    from playwright.sync_api import sync_playwright


class _Browser(unittest.TestCase):
    CONTEXT = {}

    @classmethod
    def setUpClass(cls):
        cls.url = _build_html().as_uri()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def open(self, **context):
        self.ctx = self.browser.new_context(**{**self.CONTEXT, **context})
        self.addCleanup(self.ctx.close)
        self.page = self.ctx.new_page()
        self.errors = []
        self.page.on('pageerror', lambda e: self.errors.append(str(e)))
        self.load()

    def load(self):
        self.page.goto(self.url)
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.wait_for_timeout(80)

    def js(self, expr):
        return self.page.evaluate(expr)

    def tearDown(self):
        self.assertEqual(self.errors, [])


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class DesktopFirstVisit(_Browser):
    def test_legend_starts_closed_and_remembers_being_opened(self):
        self.open()
        self.assertFalse(self.page.is_visible('#legend-body'))
        self.page.click('#legend-head')
        self.load()
        self.assertTrue(self.page.is_visible('#legend-body'))

    def test_toolbar_does_not_cover_tables(self):
        self.open(viewport={'width': 1200, 'height': 640})
        lowest = self.js("Math.max(...[...document.querySelectorAll('.er-node')].map(n=>n.getBoundingClientRect().bottom))")
        self.assertLess(lowest, self.page.locator('#diagram-toolbar').bounding_box()['y'])

    def test_legend_state_saved_by_older_versions_is_ignored(self):
        self.open()
        self.js("localStorage.setItem(LS('lg'), 'false')")  # written on every load up to 0.15
        self.load()
        self.assertFalse(self.page.is_visible('#legend-body'))

    def test_theme_follows_the_system_until_toggled(self):
        dark = "document.body.classList.contains('dark')"
        self.open(color_scheme='dark')
        self.assertTrue(self.js(dark))
        self.page.emulate_media(color_scheme='light')
        self.page.wait_for_function('!' + dark)
        viewer_ui.click(self.page, '#btn-dark')
        self.load()
        self.assertTrue(self.js(dark), 'the choice made on the page wins')

    def test_toolbar_keeps_rare_controls_in_menus(self):
        self.open()
        shown = "[...document.querySelectorAll('#topbar *, #diagram-toolbar *, #left-controls *')]" \
                ".filter(e => e.matches('button,select,input') && e.offsetParent).length"
        self.assertEqual(self.js(shown), 14)
        self.page.click('#btn-settings')
        self.assertTrue(self.page.is_visible('#colmode-group'))
        self.page.click('#btn-export-toggle')
        self.assertFalse(self.page.is_visible('#settings-menu'), 'one menu at a time')
        self.page.keyboard.press('Escape')
        self.assertFalse(self.page.is_visible('#export-menu'))
        self.page.click('#btn-settings')
        self.page.mouse.click(600, 90)
        self.assertFalse(self.page.is_visible('#settings-menu'), 'a press on the diagram closes it')

    def test_highlight_box_stays_open_only_while_it_holds_a_search(self):
        self.open()
        self.page.click('#btn-highlight')
        self.page.keyboard.type('users')
        self.page.wait_for_function('wordQuery')
        self.page.mouse.click(600, 90)
        self.assertTrue(self.page.is_visible('#word-search'))
        self.page.click('#word-search-clear')
        self.page.keyboard.press('Escape')
        self.assertFalse(self.page.is_visible('#word-search'))
        self.assertTrue(self.page.is_visible('#btn-highlight'))

    def test_reach_controls_move_to_the_focus_bar(self):
        self.open()
        self.js("focusTable('users')")
        self.assertTrue(self.page.is_visible('#focus-bar [data-d="2"]'))
        self.js("clearFocus()")
        self.page.click('#btn-settings')
        self.assertTrue(self.page.is_visible('#settings-menu [data-dir="out"]'))

    def test_overview_counts_and_jumps_to_a_table(self):
        self.open()
        stats = [n.inner_text() for n in self.page.query_selector_all('.ov-num')]
        self.assertEqual(stats, ['5', '11', '4', '0'])
        first = self.page.query_selector('.ov-row')
        self.assertEqual(first.get_attribute('data-goto'), 'users')
        first.click()
        self.assertEqual(self.page.inner_text('.detail-name'), 'users')
        self.page.keyboard.press('Escape')
        self.assertTrue(self.page.is_visible('.ov-stats'), 'back to the overview after deselecting')

    def test_global_note_is_shown_escaped_and_leaves_when_deleted(self):
        self.open()
        self.js("NOTES.push({id:'g', scope:'global', text:'<img src=x>hello'}); showDetails()")
        self.assertIn('<img src=x>hello', self.page.inner_text('#table-details .note-text'))
        self.js("NOTES.length=0; refreshAllNoteViews()")
        self.assertIsNone(self.page.query_selector('#table-details .note-text'))


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class PhoneTest(_Browser):
    CONTEXT = {'viewport': {'width': 390, 'height': 760}, 'has_touch': True, 'is_mobile': True}

    def setUp(self):
        self.open()
        self.cdp = self.ctx.new_cdp_session(self.page)

    def touch(self, kind, *points):
        self.cdp.send('Input.dispatchTouchEvent', {'type': 'touch' + kind, 'touchPoints': [
            {'x': x, 'y': y, 'id': i} for i, (x, y) in enumerate(points)]})

    def drag(self, start, dx, dy):
        x, y = start
        self.touch('Start', start)
        for k in range(1, 6):
            self.touch('Move', (x + dx * k / 5, y + dy * k / 5))
        self.touch('End')
        self.page.wait_for_timeout(50)

    def center(self, name):
        b = self.page.locator(f'.er-node[data-name="{name}"] .n-title').bounding_box()
        return b['x'] + b['width'] / 2, b['y'] + b['height'] / 2

    def view(self):
        return self.js('({x:vx, y:vy, s:vs})')

    def test_diagram_fills_the_width_and_panes_open_one_at_a_time(self):
        self.assertEqual(self.js("document.getElementById('center-pane').offsetWidth"), 390)
        self.assertFalse(self.page.is_visible('#left-pane'))
        self.assertFalse(self.page.is_visible('#right-pane'))
        self.page.tap('#expand-left')
        self.assertTrue(self.page.is_visible('#left-pane'))
        self.page.tap('.table-item:has-text("users") .tname')
        self.page.wait_for_timeout(50)
        self.assertFalse(self.page.is_visible('#left-pane'))
        self.assertEqual(self.page.inner_text('.detail-name'), 'users')

    def test_phone_layout_does_not_overwrite_the_desktop_panes(self):
        self.page.tap('#expand-left')
        self.page.tap('#collapse-left')
        self.page.set_viewport_size({'width': 1200, 'height': 760})
        self.page.wait_for_selector('#left-pane', state='visible')
        self.assertTrue(self.page.is_visible('#right-pane'))

    def test_tap_opens_details_with_the_table_still_in_view(self):
        self.touch('Start', self.center('posts'))
        self.touch('End')
        self.page.wait_for_selector('#right-pane', state='visible')
        self.assertEqual(self.page.inner_text('.detail-name'), 'posts')
        self.assertLess(self.center('posts')[1], self.page.locator('#right-pane').bounding_box()['y'])

    def test_drag_pans_even_when_it_starts_on_a_table(self):
        before, pos = self.view(), self.js('({...nodePos.users})')
        self.drag(self.center('users'), 40, 60)
        after = self.view()
        self.assertAlmostEqual(after['x'] - before['x'], 40, delta=1)
        self.assertAlmostEqual(after['y'] - before['y'], 60, delta=1)
        self.assertEqual(self.js('({...nodePos.users})'), pos)
        self.assertEqual(self.js('selectedTables.size'), 0)

    def test_drag_moves_a_selected_table_and_can_be_undone(self):
        self.js("selectOnly('users')")
        before, pos = self.view(), self.js('({...nodePos.users})')
        self.drag(self.center('users'), 0, 70)
        self.assertEqual(self.view(), before)
        self.assertGreater(self.js('nodePos.users.y'), pos['y'] + 20)
        self.js('doUndo()')
        self.assertEqual(self.js('({...nodePos.users})'), pos)

    def test_pinch_zooms_around_the_fingers(self):
        before = self.view()
        self.touch('Start', (150, 300), (250, 300))
        self.touch('Move', (125, 300), (275, 300))
        self.touch('Move', (100, 300), (300, 300))
        self.touch('End')
        after = self.view()
        self.assertAlmostEqual(after['s'] / before['s'], 2, delta=.05)
        top = self.page.locator('#er-svg').bounding_box()['y']
        for axis, at in (('x', 200), ('y', 300 - top)):
            self.assertAlmostEqual((at - before[axis]) / before['s'], (at - after[axis]) / after['s'], delta=2)

    def test_double_tap_focuses_and_leaves_focus(self):
        for expected in ('users', None):
            for _ in range(2):
                self.touch('Start', self.center('users'))
                self.touch('End')
            self.page.wait_for_timeout(450)
            self.assertEqual(self.js('focusedTable'), expected)

    def test_export_menu_fits_the_screen(self):
        self.page.locator('#btn-export-toggle').scroll_into_view_if_needed()
        self.page.tap('#btn-export-toggle')
        box = self.page.locator('#export-menu').bounding_box()
        self.assertGreaterEqual(box['x'], 0)
        self.assertLessEqual(box['x'] + box['width'], 390)
        self.assertGreaterEqual(box['y'], 0)


if __name__ == '__main__':
    unittest.main()
