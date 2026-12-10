"""D2: "Updated HTML" is built from a pristine snapshot of the static markup
with the data spliced into the <script type="application/json" id="erd-data">
slot -- no regex over page text -- and the CLI escapes `<`/`>` in that block."""
import importlib.util
import json
import re
import tempfile
import unittest
from html.parser import HTMLParser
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


def build(tmp, comment='', title='export_test', notes=None):
    tables = erd.mysql_ir(
        [('users', comment), ('posts', '')],
        [('users', 'id', 'int', 'int', 'NO', 'PRI', '', '', ''),
         ('posts', 'id', 'int', 'int', 'NO', 'PRI', '', '', ''),
         ('posts', 'user_id', 'int', 'int', 'NO', 'MUL', '', '', '')],
        [('posts', 'user_id', 'users')], [])
    out = Path(tmp) / 'out.html'
    args = SimpleNamespace(output=str(out), models=None, excel=None, max_rows=15,
                           only=None, exclude=None, infer_fk=False)
    erd._finish(tables, args, title, notes=notes, notes_label='test')
    return out


class _DataBlock(HTMLParser):
    """Collect the text of every <script type=application/json id=erd-data>."""
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.blocks, self._cur = [], None

    def handle_starttag(self, tag, attrs):
        if tag == 'script' and dict(attrs).get('id') == 'erd-data':
            self._cur = []

    def handle_endtag(self, tag):
        if tag == 'script' and self._cur is not None:
            self.blocks.append(''.join(self._cur))
            self._cur = None

    def handle_data(self, data):
        if self._cur is not None:
            self._cur.append(data)


def erd_data(html):
    p = _DataBlock()
    p.feed(html)
    assert len(p.blocks) == 1, p.blocks
    return json.loads(p.blocks[0])


class TestCliDataBlock(unittest.TestCase):
    def test_comment_with_script_open_and_close_markers_round_trips(self):
        nasty = 'a </script> b <!--<script> c --> d <!-- e & f > g'
        with tempfile.TemporaryDirectory() as tmp:
            html = Path(build(tmp, comment=nasty)).read_text(encoding='utf-8')
        data = erd_data(html)
        self.assertEqual(data['tables']['users']['comment'], nasty)
        # no raw '<' or '>' from the payload leaks into the JSON block
        block = re.search(r'id="erd-data">(.*?)</script>', html, re.S).group(1)
        self.assertNotIn('<', block)
        self.assertNotIn('>', block)


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestUpdatedHtmlExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.html_path = build(cls.tmp.name)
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
        self.page = self.browser.new_page()
        self.page.goto(self.html_path.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')

    def tearDown(self):
        self.page.close()

    def _open(self, html, name='exported.html'):
        path = Path(self.tmp.name) / name
        path.write_text(html, encoding='utf-8')
        page = self.browser.new_page()
        page.goto(path.as_uri())
        page.wait_for_function('typeof nodePos !== "undefined" && nodePos.users')
        return page

    def _export(self, page=None):
        return (page or self.page).evaluate('generateUpdatedHTMLSource()')

    def test_injection_resistance_and_browser_added_note(self):
        nasty = ['var NOTES = x;\n', '</script>', '<!--<script>', '$&', '$`', "$'",
                 '__DATA_JSON__', 'const DATA = {};\n']
        self.page.evaluate('''(texts) => {
            texts.forEach((t, i) => NOTES.push({id: 'n' + i, scope: 'global', title: 'T' + i, text: t}));
            DATA.tables.users.comment = texts.join(' | ');
            markConfigDirty();
        }''', nasty)
        expected = self.page.evaluate('({...DATA, notes: NOTES, groups: GROUPS})')
        expected.pop('groups')  # empty groups are omitted (byte-equality rule)
        html = self._export()
        got = erd_data(html)
        self.assertEqual(got, expected)
        self.assertEqual([n['text'] for n in got['notes']], nasty)
        self.assertEqual(got['tables']['users']['comment'], ' | '.join(nasty))
        # the exported page loads, and shows the browser-added notes again
        page2 = self._open(html)
        try:
            self.assertEqual(page2.evaluate('NOTES.map(n => n.text)'), nasty)
        finally:
            page2.close()

    def test_fixed_point(self):
        original = erd_data(self.html_path.read_text(encoding='utf-8'))
        first = self._export()
        self.assertEqual(erd_data(first), original)
        page2 = self._open(first)
        try:
            second = self._export(page2)
        finally:
            page2.close()
        self.assertEqual(second, first)

    def test_export_with_popup_open_has_no_rendered_state(self):
        original = self.html_path.read_text(encoding='utf-8')
        self.page.evaluate("document.querySelector('.tb-popup').classList.add('open')")
        html = self._export()
        self.assertNotIn('tb-popup open', html)
        self.assertNotIn('class="er-node"', html)
        # no rendered SVG nodes: the diagram is drawn by script at load time
        self.assertEqual(html.count('data-name="users"'), 0)
        self.assertLess(abs(len(html) - len(original)), 4096)

    def test_export_marks_clean_only_after_success(self):
        self.page.evaluate('markConfigDirty()')
        self.page.evaluate('generateUpdatedHTMLSource()')
        self.assertFalse(self.page.evaluate('isConfigDirty'))
        self.page.evaluate('markConfigDirty()')
        self.page.evaluate('window.PRISTINE_HTML_BACKUP = PRISTINE_HTML')
        # break the slot lookup by making indexOf fail
        err = self.page.evaluate('''() => {
            const real = String.prototype.indexOf;
            String.prototype.indexOf = function() { return -1; };
            try { generateUpdatedHTMLSource(); return null; }
            catch (e) { return String(e); }
            finally { String.prototype.indexOf = real; }
        }''')
        self.assertIsNotNone(err)
        self.assertTrue(self.page.evaluate('isConfigDirty'))


if __name__ == '__main__':
    unittest.main()
