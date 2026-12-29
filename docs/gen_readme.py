#!/usr/bin/env python3
"""Take the README's pictures (docs/img/readme-*.png) from the website's front page,
so that the README looks like the site: the blue opening, the pull request comment
and the closing band, per language, for GitHub's light and dark themes.

    python3 docs/gen_readme.py

Run it again after changing index.html, index.ja.html, index.css or site.css.
Needs Playwright (see gen_shots.py) and a Japanese font.
"""
from pathlib import Path

from playwright.sync_api import sync_playwright

DOCS = Path(__file__).resolve().parent
# GitHub shows a picture about 900px wide and offers no way to press parts of it:
# drawn larger than on the site, without the menu and the copy buttons.
STYLE = """
.site .links,.site>a:not(.brand),#theme,.copy,.hero .command,.end .command{display:none!important}
.site,.hero,.end .wrap{padding-inline:44px}
.brand{font-size:26px}.brand img{width:36px;height:36px}
.site{padding-top:16px}
.hero{grid-template-columns:430px minmax(0,1fr);gap:44px;padding-top:0}
.hero .text{padding:0 0 56px}
.hero h1{font-size:44px}:lang(ja) .hero h1{font-size:43px}
.hero .lead{display:none}
.hero .start{margin-top:32px;max-width:250px}
.button{font-size:19px}
.schema{height:416px}.sheet{transform:scale(.8);margin-top:-20px}
.pr .wrap{display:block;padding:0}.pr{padding:0;background:none}
.pr .wrap>div:first-child{display:none}
.review{box-shadow:none;border:1px solid var(--line);font-size:18px}
.review h3{font-size:21px}.review ul{font-size:18px}
.end .wrap{grid-template-columns:minmax(0,1fr) 250px}
.review img{max-width:820px;margin:auto}
html,body{background:none}.field{border-radius:16px}
.end{box-sizing:border-box;height:140px;padding:0!important}.end .wrap{height:100%}.end p{display:none}
"""
SHOTS = {'hero': 'body>.field', 'pr': '.review', 'end': '.end'}


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for lang in ('', '.ja'):
            for theme in ('light', 'dark'):
                page = browser.new_page(viewport={'width': 1000, 'height': 900}, device_scale_factor=2,
                                        color_scheme=theme)
                page.goto((DOCS / f'index{lang}.html').as_uri())
                page.add_style_tag(content=STYLE)
                page.locator('.review img').scroll_into_view_if_needed()
                page.wait_for_function("document.querySelector('.review img').naturalWidth > 0")
                for name, selector in SHOTS.items():
                    out = DOCS / 'img' / f'readme-{name}{"-dark" if theme == "dark" else ""}{lang}.png'
                    page.locator(selector).screenshot(path=out, animations='disabled', omit_background=True)
                    print(out.name, out.stat().st_size // 1024, 'KB')
                page.close()
        browser.close()


if __name__ == '__main__':
    main()
