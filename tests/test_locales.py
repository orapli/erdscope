"""The translations: complete, well-formed, and actually used by the pages."""
import ast
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'tools'))
import locales  # noqa: E402
sys.path.pop(0)

from tests import viewer_ui  # noqa: E402
from tests.test_e2e import HAVE_PLAYWRIGHT, erd, _build_html  # noqa: E402

if HAVE_PLAYWRIGHT:
    from playwright.sync_api import sync_playwright


class LocaleFiles(unittest.TestCase):
    def test_every_language_covers_every_text(self):
        self.assertEqual(locales.check(), [])

    def test_check_reports_what_a_translator_gets_wrong(self):
        source = {'Added {0} table(s)': 'Added {0} table(s)', 'Save': 'Save', 'Gone': 'Gone'}
        found = locales._compare('xx', 'strings', source, {
            'Added {0} table(s)': 'done', 'Save': '<b>x</b>', 'Old': 'x'})
        self.assertEqual(len(found), 4, found)
        for word in ('missing', 'not used any more', 'placeholders', 'HTML'):
            self.assertEqual(sum(word in f for f in found), 1, word)
        self.assertEqual(locales._compare('xx', 'strings', {'{0} tables': '{0} tables'}, {
            '{0} tables': {'one': 'one table', 'other': '{0} tables'}}), [])

    def test_sql_messages_match_the_command_line(self):
        page = {k[4:]: v for k, v in locales.load('en')['try'].items() if k.startswith('sql.')}
        self.assertEqual(page, erd._SQL_MESSAGES)

    def test_every_lint_message_can_be_translated(self):
        source = (ROOT / 'src' / 'erdscope' / 'lint.py').read_text(encoding='utf-8')
        viewer = (ROOT / 'src' / 'erdscope' / 'viewer.html').read_text(encoding='utf-8')
        known = re.findall(r'KEY`([^`]*)`', viewer[viewer.index('LINT_MESSAGES'):])
        # the message argument of every add(...) in lint.py, its {expressions} numbered
        messages = [call.args[2] for call in ast.walk(ast.parse(source))
                    if isinstance(call, ast.Call) and getattr(call.func, 'id', '') == 'add']
        messages = [m for arg in messages
                    for m in ((arg.body, arg.orelse) if isinstance(arg, ast.IfExp) else (arg,))]
        self.assertGreaterEqual(len(messages), len(known))
        for m in messages:
            count = iter(range(9))
            parts = m.values if isinstance(m, ast.JoinedStr) else [m]
            self.assertIn(''.join(part.value if isinstance(part, ast.Constant) else '{%d}' % next(count)
                                  for part in parts), known)


class LangOption(unittest.TestCase):
    def test_available_languages(self):
        self.assertEqual(erd.viewer_languages(), ['en'] + [c for c in locales.codes() if c != 'en'])

    def run_cli(self, *args):
        with tempfile.TemporaryDirectory() as tmp:
            schema = Path(tmp) / 'schema.sql'
            schema.write_text('CREATE TABLE users (id INT PRIMARY KEY);', encoding='utf-8')
            r = subprocess.run([sys.executable, str(ROOT / 'erd.py'), str(schema), '-o', 'out.html', *args],
                               cwd=tmp, capture_output=True, text=True, encoding='utf-8')
            out = Path(tmp) / 'out.html'
            return r, out.read_text(encoding='utf-8') if out.exists() else ''

    def test_the_page_carries_the_language_only_when_asked(self):
        self.assertIn('"lang": "ja"', self.run_cli('--lang', 'ja')[1])
        self.assertNotIn('"lang":', self.run_cli()[1])

    def test_unknown_language_is_an_error_that_lists_the_known_ones(self):
        r, _ = self.run_cli('--lang', 'xx')
        self.assertEqual(r.returncode, 1)
        self.assertIn('available: en, ja', r.stderr)


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class LocalizedViewer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = _build_html()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def open(self, locale='en-US', edit=lambda html: html):
        page_file = self.path.with_name('localized.html')
        page_file.write_text(edit(self.path.read_text(encoding='utf-8')), encoding='utf-8')
        ctx = self.browser.new_context(locale=locale, viewport={'width': 1300, 'height': 800})
        self.addCleanup(ctx.close)
        self.page = ctx.new_page()
        self.errors = []
        self.page.on('pageerror', lambda e: self.errors.append(str(e)))
        self.page.goto(page_file.as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        return self.page

    def settings_label(self):
        return self.page.inner_text('#btn-settings')

    def test_language_follows_the_browser_then_the_reader(self):
        page = self.open('ja-JP')
        self.assertIn('表示設定', self.settings_label())
        self.assertEqual(page.evaluate('document.documentElement.lang'), 'ja')
        viewer_ui.select(page, '#lang-sel', 'en')
        self.assertIn('View settings', self.settings_label())
        page.reload()
        self.assertIn('View settings', self.settings_label())
        self.assertEqual(self.errors, [])

    def test_unknown_language_falls_back_to_english(self):
        self.open('fr-FR')
        self.assertIn('View settings', self.settings_label())

    def test_lang_in_the_file_beats_the_browser(self):
        self.open('en-US', lambda html: html.replace('id="erd-data">{', 'id="erd-data">{"lang": "ja", ', 1))
        self.assertIn('表示設定', self.settings_label())

    def test_switching_keeps_the_state(self):
        page = self.open()
        page.click('.er-node[data-name="posts"] .n-title')
        page.evaluate("nodePos.users.x += 40; renderDiagram()")
        before = page.evaluate('({...nodePos.users})')
        viewer_ui.select(page, '#lang-sel', 'ja')
        self.assertEqual(page.evaluate('({...nodePos.users})'), before)
        self.assertEqual(page.inner_text('.detail-name'), 'posts')
        self.assertIn('カラム', page.inner_text('#table-details'))

    def test_plural_forms(self):
        page = self.open()
        self.assertEqual(page.evaluate("""() => {
            STRINGS = {'{0} tables': {one: '{0} T', other: '{0} Ts'}};
            return [T`${1} tables`, T`${2} tables`];
        }"""), ['1 T', '2 Ts'])

    def test_updated_html_is_saved_in_the_original_language(self):
        """The snapshot for "Updated HTML" is taken before translating, so the
        saved file still follows each reader's own language."""
        self.open('ja-JP')
        self.assertIn('View settings', self.page.evaluate('PRISTINE_HTML'))

    def test_nothing_stays_untranslated(self):
        """A made-up language marks every text it knows with ⟦ ⟧; any other text
        on the page was not passed through T`...`."""
        marked = {k: f'⟦{k}⟧' for k in locales.viewer_keys()}
        fake = json.dumps({'ja': {'name': 'Fake', 'strings': marked}}, ensure_ascii=False).replace('<', '\\u003c')
        self.open('ja-JP', lambda html: re.sub(
            r'(?<=const LOCALES = )\{.*?\n\}(?=;\n)', lambda m: fake, html, count=1, flags=re.S))
        page = self.page
        find = """(same) => {
            const out = new Set(), ok = s => !/[A-Za-z]{2}/.test(s) || s.includes('⟦') || same.includes(s.trim());
            const skip = '.er-node text, .er-node title, .tname, .tlogical, .detail-name, .ov-name, .col-cn, .col-ct, ' +
                '.idx-name, .idx-cols, .aname, .atype, .atarget a, .col-comment, .tbl-comment, .msel-cn, #lang-sel, ' +
                '.schema-grid-table td, #view-sel option, #prop-col-table-sel, h1, script, style';
            const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            for (let n; (n = walk.nextNode()); )
                if (!n.parentElement.closest(skip) && !ok(n.data)) out.add(n.data.trim());
            document.querySelectorAll('[title],[placeholder],[aria-label]').forEach(el => {
                for (const a of ['title', 'placeholder', 'aria-label'])
                    if (!ok(el.getAttribute(a) || '')) out.add(a + ': ' + el.getAttribute(a));
            });
            document.querySelectorAll('.er-node title').forEach(t => { if (!ok(t.textContent)) out.add(t.textContent); });
            return [...out];
        }"""
        same = sorted(locales.SAME) + ['PK', 'FK']
        steps = ['0', "selectOnly('posts')", "toggleSelect('users')" if page.evaluate("typeof toggleSelect === 'function'")
                 else "selectedTables.add('users'); showDetails()", "focusTable('posts')", 'clearFocus()',
                 "document.getElementById('btn-none').click()", "document.getElementById('btn-all').click()",
                 "openSchemaGridModal()", "schemaGrid.setTab('columns')", "schemaGrid.setFilter('zzz', 'all', false)"]
        for step in steps:
            page.evaluate(step)
            page.wait_for_timeout(30)
            self.assertEqual(page.evaluate(find, same), [], f'after {step}')
        self.assertEqual(self.errors, [])


if __name__ == '__main__':
    unittest.main()
