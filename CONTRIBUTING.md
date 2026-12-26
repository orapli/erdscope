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

- erdscope must keep working on Python 3.9 with no dependencies installed. Database drivers
  and PyYAML stay optional.
- The generated HTML must not load anything from the network.
- The SQL reader exists twice: `sql_ddl.py`, and `try/sql_ddl.js` for the browser page. Change
  both; the tests compare their results.
- Add a test for the behavior you change, and a line under `[Unreleased]` in `CHANGELOG.md`.

The [engineering quickstart](openwiki/quickstart.md) explains how the parts fit together.
