#!/usr/bin/env python3
"""Record the README animation (docs/img/tour.gif and tour.ja.gif) from the real
browser page: paste SQL, the diagram opens, focus on related tables.

    python3 docs/gen_try.py && python3 docs/gen_video.py

Needs Playwright (see gen_shots.py) and ffmpeg. Frames are taken one by one and
each carries its own display time, so the result does not depend on how fast
this machine is.
"""
import subprocess
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / 'docs' / 'try.html').as_uri()
SIZE = {'width': 1200, 'height': 700}
CAPTIONS = {
    'en': ('1. Paste your CREATE TABLE statements', '2. Your schema opens as a diagram',
           '3. Double-click a table to see only what it touches', '4. Save it as one HTML file and share it'),
    'ja': ('1. CREATE TABLE文を貼る', '2. スキーマがそのまま図になる',
           '3. テーブルをダブルクリックすると、関連するものだけに', '4. HTMLファイル1つで保存して共有'),
}
# a pointer and a caption drawn over the page; the browser records neither by itself
OVERLAY = """() => {
  const add = (id, css, html = '') => {
    const el = document.createElement('div');
    el.id = id; el.style.cssText = 'position:fixed;z-index:99;pointer-events:none;' + css; el.innerHTML = html;
    document.body.append(el);
  };
  add('rec-caption', `left:50%;bottom:26px;transform:translateX(-50%);padding:11px 22px;border-radius:24px;
    background:#1d4ed8;color:#fff;font:600 19px/1.3 var(--sans);white-space:nowrap;box-shadow:0 4px 18px rgba(15,23,42,.35)`);
  add('rec-pointer', 'left:0;top:0', `<svg width="26" height="26" viewBox="0 0 24 24"><path d="M4 2l15 11.5-6.6.9 3.8 7-2.9 1.5-3.7-7L4 20z"
    fill="#0f172a" stroke="#fff" stroke-width="1.6"/></svg>`);
}"""


class Recorder:
    def __init__(self, page, folder):
        self.page, self.folder, self.frames, self.at = page, folder, [], (600, 420)

    def shot(self, seconds):
        path = self.folder / f'{len(self.frames):03}.png'
        self.page.screenshot(path=str(path))
        self.frames.append((path, seconds))

    def caption(self, text):
        self.page.evaluate("text => document.getElementById('rec-caption').textContent = text", text)

    def move(self, x, y, steps=9):
        x0, y0 = self.at
        for k in range(1, steps + 1):
            t = k / steps
            t = t * t * (3 - 2 * t)  # ease in and out
            self.at = (x0 + (x - x0) * t, y0 + (y - y0) * t)
            self.page.mouse.move(*self.at)
            self.page.evaluate("([x, y]) => document.getElementById('rec-pointer').style.transform = `translate(${x}px,${y}px)`",
                               list(self.at))
            self.shot(.05)

    def move_to(self, locator):
        box = locator.bounding_box()
        self.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)


def record(browser, lang, target):
    captions = CAPTIONS[lang]
    page = browser.new_page(viewport=SIZE, locale=lang, color_scheme='light')
    page.goto(PAGE)
    page.wait_for_timeout(600)
    example = page.input_value('#sql').split('\n', 1)[1].lstrip()
    page.click('#clear')
    page.evaluate(OVERLAY)
    diagram = page.frame_locator('#frame')
    with tempfile.TemporaryDirectory() as tmp:
        rec = Recorder(page, Path(tmp))
        rec.caption(captions[0])
        rec.move_to(page.locator('#sql'))
        page.mouse.click(*rec.at)
        rec.shot(1.1)
        page.evaluate("text => { document.execCommand('insertText', false, text); }", example)
        page.evaluate("document.getElementById('sql').scrollTop = 0")
        rec.shot(.35)
        page.evaluate("draw()")
        page.wait_for_timeout(900)
        rec.caption(captions[1])
        rec.shot(2)
        rec.caption(captions[2])
        node = diagram.locator('.er-node[data-name="users"] .n-title')
        rec.move_to(node)
        page.mouse.dblclick(*rec.at)
        page.wait_for_timeout(300)
        page.mouse.move(*rec.at)
        page.frames[1].evaluate("document.getElementById('toast').classList.remove('show')")
        page.wait_for_timeout(400)
        rec.shot(2.6)
        rec.caption(captions[3])
        rec.move_to(page.locator('#save'))
        rec.shot(2.2)
        playlist = ''.join(f"file '{path}'\nduration {seconds}\n" for path, seconds in rec.frames)
        (Path(tmp) / 'frames.txt').write_text(playlist + f"file '{rec.frames[-1][0]}'\n", encoding='utf-8')
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', str(Path(tmp) / 'frames.txt'),
                        '-fps_mode', 'vfr', '-vf', 'split[a][b];[a]palettegen=stats_mode=diff[p];'
                        '[b][p]paletteuse=dither=none:diff_mode=rectangle', str(target)], check=True)
    page.close()
    print(f'Wrote {target} ({target.stat().st_size // 1024} KB, {sum(s for _, s in rec.frames):.1f} s)')


if __name__ == '__main__':
    with sync_playwright() as p:
        browser = p.chromium.launch()
        record(browser, 'en', ROOT / 'docs' / 'img' / 'tour.gif')
        record(browser, 'ja', ROOT / 'docs' / 'img' / 'tour.ja.gif')
        browser.close()
