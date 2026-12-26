#!/usr/bin/env python3
"""Regenerate the browser page (docs/try.html): paste SQL, get the diagram.

One self-contained file: the page (src/erdscope/try/page.html), the JavaScript
SQL reader (src/erdscope/try/sql_ddl.js), and the viewer from erd.py. The word
lists come from the Python reader, so they exist only once; the page's texts
come from src/erdscope/locales/*.json.

    python3 docs/gen_try.py
    python3 docs/gen_try.py --check   # fail if docs/try.html is out of date
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / 'docs' / 'try.html'
SRC = ROOT / 'src' / 'erdscope' / 'try'


def load_erd():
    spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
    erd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(erd)
    return erd


def sql_rules(erd):
    """What sql_ddl.js shares with sql_ddl.py."""
    return {'types': erd.SQL_TYPES, 'aliases': erd._SQL_TYPE_ALIASES, 'serial': erd._SQL_SERIAL,
            'stop': erd._SQL_STOP, 'keep': erd._SQL_KEEP, 'alterVerbs': erd._SQL_ALTER_VERBS,
            'irregular': erd.IRREGULAR}


def page_texts():
    """{code: {name, + the texts of this page}}, English first."""
    paths = sorted((SRC.parent / 'locales').glob('*.json'), key=lambda p: (p.stem != 'en', p.stem))
    data = {p.stem: json.loads(p.read_text(encoding='utf-8')) for p in paths}
    return {code: {'name': d['name'], **d['try']} for code, d in data.items()}


def build():
    erd = load_erd()
    page = (SRC / 'page.html').read_text(encoding='utf-8')
    for slot, value in (('__TEXT__', erd._script_json(page_texts())),
                        ('__SQL_RULES__', erd._script_json(sql_rules(erd))),
                        ('__SQL_DDL_JS__', (SRC / 'sql_ddl.js').read_text(encoding='utf-8').rstrip()),
                        ('__VIEWER__', erd._script_json(erd.HTML_TEMPLATE))):
        if page.count(slot) != 1:
            sys.exit(f'gen_try.py: expected exactly one {slot} in page.html')
        page = page.replace(slot, value)
    return page


def main():
    page = build()
    if '--check' in sys.argv:
        if not TARGET.exists() or TARGET.read_text(encoding='utf-8') != page:
            sys.exit('docs/try.html is out of date — run: python3 docs/gen_try.py')
        print('docs/try.html is up to date')
        return
    with TARGET.open('w', encoding='utf-8', newline='') as f:
        f.write(page)
    print(f'Wrote {TARGET}', file=sys.stderr)


if __name__ == '__main__':
    main()
