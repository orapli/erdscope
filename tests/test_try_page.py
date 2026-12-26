"""The browser page (docs/try.html): it is up to date, and works in a browser."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / 'docs' / 'try.html'

try:
    from playwright.sync_api import sync_playwright
    HAVE_PLAYWRIGHT = True
except ImportError:
    HAVE_PLAYWRIGHT = False


class TestTryPageBuild(unittest.TestCase):
    def test_page_is_regenerated_and_committed(self):
        r = subprocess.run([sys.executable, str(ROOT / 'docs' / 'gen_try.py'), '--check'],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestTryPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def open(self, **context):
        ctx = self.browser.new_context(**{'locale': 'en-US', 'viewport': {'width': 1400, 'height': 800}, **context})
        self.addCleanup(ctx.close)
        self.page = ctx.new_page()
        self.errors = []
        self.page.on('pageerror', lambda e: self.errors.append(str(e)))
        self.page.goto(PAGE.as_uri())
        self.wait_for('order_items')

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def wait_for(self, table):
        self.page.frame_locator('#frame').locator(f'.er-node[data-name="{table}"]').wait_for(state='attached')

    def paste(self, text):
        self.page.click('#sql')
        self.page.wait_for_timeout(30)
        self.page.keyboard.insert_text(text)

    def test_pasting_replaces_the_example(self):
        self.open()
        self.assertIn('6 tables, 6 relations', self.page.inner_text('#status'))
        self.paste('CREATE TABLE teams (id int PRIMARY KEY);\n'
                   'CREATE TABLE members (id int, team_id int REFERENCES teams);')
        self.wait_for('members')
        self.assertEqual(self.page.frame_locator('#frame').locator('.er-node').count(), 2)
        self.assertEqual(self.page.inner_text('#status'), '2 tables, 1 relation')

    def test_offers_to_guess_relations(self):
        self.open()
        self.paste('CREATE TABLE teams (id int); CREATE TABLE members (team_id int);')
        self.page.click('text=Show them')
        self.page.locator('#status', has_text='2 tables, 1 relation').wait_for()
        self.page.frame_locator('#frame').locator('.er-edge').first.wait_for(state='attached')

    def test_problems_are_listed_and_lead_to_the_line(self):
        self.open()
        self.paste('CREATE TABLE a (id int);\nCREATE TABLE b (a_id int REFERENCES gone);')
        self.page.click('text=Line 2')
        self.assertEqual(self.page.evaluate(
            'sql.value.slice(sql.selectionStart, sql.selectionEnd)'), 'CREATE TABLE b (a_id int REFERENCES gone);')
        self.page.click('#clear')
        self.assertTrue(self.page.is_visible('#empty'))
        self.paste('SELECT 1')
        self.page.locator('#empty', has_text='No CREATE TABLE').wait_for()
        self.assertTrue(self.page.is_disabled('#save'))

    def test_open_file_and_download(self):
        self.open()
        self.page.set_input_files('#file', str(ROOT / 'tests' / 'fixture_sql' / 'mysql.sql'))
        self.wait_for('posts_archive')
        with self.page.expect_download() as d:
            self.page.click('#save')
        self.assertEqual(d.value.suggested_filename, 'mysql.html')
        with tempfile.TemporaryDirectory() as tmp:
            # the same file the command line writes
            want, got = Path(tmp) / 'mysql.html', Path(tmp) / 'got.html'
            d.value.save_as(got)
            subprocess.run([sys.executable, str(ROOT / 'erd.py'),
                            str(ROOT / 'tests' / 'fixture_sql' / 'mysql.sql'), '-o', str(want)],
                           check=True, capture_output=True)
            page = self.page.context.new_page()
            data = []
            for f in (want, got):
                page.goto(f.as_uri())
                data.append((page.title(), page.evaluate('DATA')))
            self.assertEqual(data[0], data[1])

    def test_nothing_can_be_sent(self):
        self.open()
        attempt = "fetch('https://example.com/').then(() => 'sent', () => 'blocked')"
        image = """new Promise(done => { const i = new Image(); i.onload = () => done('sent');
                   i.onerror = () => done('blocked'); i.src = 'https://example.com/x.png'; })"""
        refused = []
        self.page.on('console', lambda m: refused.append(m.text) if 'Content Security Policy' in m.text else None)
        frame = self.page.frames[1]
        for where in (self.page, frame):
            self.assertEqual(where.evaluate(attempt), 'blocked')
            self.assertEqual(where.evaluate(image), 'blocked')
        self.assertGreaterEqual(len(refused), 4)

    def test_image_export_works_inside_the_page(self):
        self.open()
        size = self.page.frames[1].evaluate('rasterizePNGBlob().then(b => b.size)')
        self.assertGreater(size, 5000)

    def test_link_carries_the_sql(self):
        self.open(permissions=['clipboard-read', 'clipboard-write'])
        text = 'CREATE TABLE "équipes" (id int);\nCREATE TABLE members (équipe_id int, team_id int);\nCREATE TABLE teams (id int);'
        self.paste(text)
        self.wait_for('members')
        self.page.check('#infer')
        self.page.click('#share')
        self.page.locator('#shared', has_text='Link copied').wait_for()
        link = self.page.evaluate('navigator.clipboard.readText()')
        self.assertTrue(link.startswith(PAGE.as_uri() + '#'), link)
        other = self.page.context.new_page()
        other.goto(link)
        other.frame_locator('#frame').locator('.er-node[data-name="members"]').wait_for(state='attached')
        self.assertEqual(other.input_value('#sql'), text)
        self.assertTrue(other.is_checked('#infer'))
        # a chat app cut the link; the address changes without loading the page again
        other.evaluate('link => { location.href = link; }', link[:-20])
        other.locator('#shared.bad', has_text='incomplete').wait_for()
        self.assertEqual(other.input_value('#sql'), text)

    def test_link_can_be_copied_by_hand(self):
        self.open()
        self.page.evaluate("navigator.clipboard.write = () => Promise.reject(new Error('no')); null")
        self.page.click('#share')
        self.assertIn('#name=schema&sql=', self.page.input_value('#shared input'))

    def test_sql_from_a_link_cannot_run_code(self):
        self.open()
        bad = '<img src=x onerror="top.hacked=1">'
        quoted = bad.replace("'", "''")
        self.page.fill('#sql', f"""CREATE TABLE `{bad}` (id int PRIMARY KEY, `{bad}` varchar(9) DEFAULT '{quoted}' COMMENT '{quoted}',
            kind ENUM('{quoted}', '</script><script>top.hacked=1</script>')) COMMENT='{quoted}';
            CREATE TABLE b (a_id int, KEY `{bad}` (a_id), CONSTRAINT `{bad}` FOREIGN KEY (a_id) REFERENCES `{bad}` (id));""")
        self.page.evaluate("name = '</title><script>top.hacked=1</script>'; draw()")
        self.wait_for('b')
        frame = self.page.frames[1]
        for table in frame.evaluate('Object.keys(DATA.tables)'):
            frame.evaluate("t => document.querySelector(`.er-node[data-name='${CSS.escape(t)}']`)"
                           ".dispatchEvent(new MouseEvent('click', {bubbles: true}))", table)
        frame.evaluate("document.querySelectorAll('.er-node *').forEach(e => "
                       "e.dispatchEvent(new MouseEvent('mouseover', {bubbles: true})))")
        frame.click('text=Grid')
        self.page.wait_for_timeout(300)
        self.assertEqual(frame.evaluate('Object.keys(DATA.tables).length'), 2)
        self.assertIsNone(self.page.evaluate('window.hacked ?? null'))
        self.assertEqual(frame.evaluate("document.querySelectorAll('img[src=x]').length"), 0)

    def test_japanese_and_phone(self):
        device = dict(self.pw.devices['iPhone 13'])
        device.pop('default_browser_type', None)
        self.open(**{**device, 'locale': 'ja-JP'})
        self.assertIn('テーブル 6件', self.page.text_content('#status'))
        self.assertFalse(self.page.is_visible('#sql'))
        self.page.tap('#tabs [data-tab=sql]')
        self.assertTrue(self.page.is_visible('#sql'))
        self.assertEqual(self.page.evaluate('document.documentElement.scrollWidth <= innerWidth'), True)
        self.page.select_option('#lang', 'en')
        self.assertIn('6 tables', self.page.inner_text('#status'))


if __name__ == '__main__':
    unittest.main()
