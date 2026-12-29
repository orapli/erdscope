# Contributing to erdscope

Bug reports, schemas that don't parse, and pull requests are welcome.

## Reporting a bug

Open an [issue](https://github.com/orapli/erdscope/issues) with the command you ran and the
smallest schema or model file that shows the problem. Please rename anything confidential.
Report security problems as described in [SECURITY.md](SECURITY.md).

## Changing the code

Edit the sources in `src/erdscope/`, never `erd.py`: it is built from them.

```bash
pip install playwright openpyxl pyyaml && playwright install chromium

python3 tools/build_single_file.py          # rebuild erd.py
python3 docs/gen_demo.py                    # regenerate the live demo
python3 docs/gen_try.py                     # regenerate the "try it with your SQL" page
python3 examples/showcase/generate.py       # regenerate the example outputs
python3 -m unittest discover -s tests       # run the tests
```

Commit the regenerated files with your change; CI fails if they are out of date. Without
Playwright, the browser tests are skipped.

The demo script also takes the screenshots, and `docs/gen_video.py` the README animation.
After changing the front page of the site, `docs/gen_readme.py` takes the pictures in the READMEs from it again.
On Linux, take them with a Japanese font (`fonts-noto-cjk`, preferred as `Noto Sans CJK JP`):
with only a Chinese font, the kanji in the Japanese pictures get Chinese shapes.

- erdscope must keep working on Python 3.9 with no dependencies installed. Database drivers
  and PyYAML stay optional.
- The generated HTML must not load anything from the network.
- The SQL reader exists twice: `sql_ddl.py`, and `try/sql_ddl.js` for the browser page. Change
  both; the tests compare their results.
- Text people see in the viewer goes through ``T`...` `` in the script or sits in the page markup,
  so that it can be translated. See below.
- Add a test for the behavior you change, and a line under `[Unreleased]` in `CHANGELOG.md`.

## Supporting another library or database

Start with a [plugin](https://orapli.github.io/erdscope/plugins.html). It works at once, without a change to erdscope, and you can keep it in
your own repository. If you think it belongs in erdscope, open an issue first: the built-in readers stay few, so
that each keeps working. The plugins in `examples/plugins/` are examples for the guide; the tests run them, and
the code blocks of the guide too.

## Translations

The English text in `src/erdscope/viewer.html` is the source. Each other language is one file,
`src/erdscope/locales/<code>.json`, which also covers the "try it with your SQL" page.

```bash
python3 tools/locales.py new fr Français    # start a language, prefilled with the English text
python3 tools/locales.py                    # report missing, outdated, or malformed entries
```

Translate the values, keep `{0}`, `{1}` in place, then rebuild as above. The language appears in
the menus by itself. If a text needs plural forms, use an object instead of a string, for example
`{"one": "{0} table", "other": "{0} tables"}`; the keys are the CLDR plural categories. When you
add or change an English text, add its translation to every file; the tests fail until you do.
