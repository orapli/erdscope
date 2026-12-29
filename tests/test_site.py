"""The hand-written pages of the website: links lead somewhere, the front page works."""
import re
import unittest
from pathlib import Path

DOCS = Path(__file__).resolve().parent.parent / 'docs'
PAGES = [DOCS / f'{name}{lang}.html' for name in ('index', 'recipes', 'manual', 'plugins') for lang in ('', '.ja')]
SITE = 'https://orapli.github.io/erdscope/'

try:
    from playwright.sync_api import sync_playwright
    HAVE_PLAYWRIGHT = True
except ImportError:
    HAVE_PLAYWRIGHT = False


class TestLinks(unittest.TestCase):
    def check(self, source, target):
        target, _, anchor = target.partition('#')
        file = DOCS / (target.partition('?')[0] or 'index.html')
        self.assertTrue(file.exists(), f'{source.name}: {target}')
        if anchor and not anchor.startswith('v='):
            self.assertIn(f'id="{anchor}"', file.read_text(encoding='utf-8'), f'{source.name}: {target}#{anchor}')

    def test_links_between_the_pages(self):
        for page in PAGES:
            text = page.read_text(encoding='utf-8')
            for target in re.findall(r'(?:href|src)="([^"#:]+(?:#[^"]*)?)"', text) + re.findall(f'"{SITE}([^"]*)"', text):
                self.check(page, target)

    def test_links_from_the_readmes(self):
        for name in ('README.md', 'README.ja.md'):
            page = DOCS.parent / name
            text = page.read_text(encoding='utf-8')
            for target in re.findall(re.escape(SITE) + r'([^)\s"]*)', text):
                self.check(page, target)
            # PyPI shows the same text and has no files next to it
            self.assertEqual(re.findall(r'\]\((?!https://|#)[^)]*\)|src="(?!https://)[^"]*"', text), [])


@unittest.skipUnless(HAVE_PLAYWRIGHT, 'playwright not installed')
class TestFrontPage(unittest.TestCase):
    def setUp(self):
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        browser = pw.chromium.launch()
        self.addCleanup(browser.close)
        self.page = browser.new_page(viewport={'width': 1280, 'height': 800}, locale='en-US')

    def test_the_demo_in_the_page(self):
        self.page.goto((DOCS / 'index.ja.html').as_uri())
        orders = self.page.frame_locator('#live iframe').locator('.er-node[data-name="orders"]')
        orders.wait_for(state='attached')
        # until asked, the demo leaves scrolling and touches to the page
        self.page.click('#run')
        self.assertEqual(self.page.locator('#run').count(), 0)
        orders.click()
        self.assertTrue(self.page.url.endswith('index.ja.html'))

    def test_old_links_to_a_view_of_the_demo(self):
        self.page.goto((DOCS / 'demo.html').as_uri())
        self.page.wait_for_function('typeof nodePos.users !== "undefined"')
        self.page.goto((DOCS / 'index.html').as_uri() + '#v=%7B%7D')
        self.page.wait_for_url('**/demo.html#v=*')

    def test_pages_fit_a_phone(self):
        self.page.set_viewport_size({'width': 390, 'height': 844})
        for page in PAGES:
            self.page.goto(page.as_uri())
            self.assertEqual(self.page.evaluate('document.documentElement.scrollWidth'), 390, page.name)

    def test_theme_and_copy_buttons_on_every_page(self):
        for page in PAGES:
            self.page.goto(page.as_uri())
            before = self.page.evaluate('getComputedStyle(document.body).backgroundColor')
            self.page.click('#theme')
            self.assertNotEqual(self.page.evaluate('getComputedStyle(document.body).backgroundColor'), before, page.name)
            self.page.evaluate("localStorage.clear()")
            self.assertGreater(self.page.locator('.command .copy').count(), 0, page.name)


if __name__ == '__main__':
    unittest.main()
