#!/usr/bin/env python3
"""Check the translations, or start a new one.

    python3 tools/locales.py              # check every src/erdscope/locales/*.json
    python3 tools/locales.py new fr Français

A locale file holds three things: `name` (shown in the language menu), `strings`
(the viewer: English text -> translation), and `try` (the paste-your-SQL page:
id -> text, with en.json as the source). The English viewer text lives in
viewer.html, as page markup and as T`...` in the script.
"""
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / 'src' / 'erdscope'
LOCALES = SRC / 'locales'
# names and symbols that read the same in every language
SAME = {'PNG', 'SVG', 'Mermaid', 'PlantUML', 'DBML', 'PK/FK', 'NULL', 'NOT NULL', 'Esc', 'Aa',
        '📋 TSV', '⬇ TSV', '📋 CSV', '⬇ CSV'}
ATTRIBUTES = ('title', 'placeholder', 'aria-label')


class _PageText(HTMLParser):
    """The same text nodes and attributes that STATIC_TEXT in viewer.html collects."""
    SKIP = ('script', 'style', 'h1', 'title')

    def __init__(self):
        super().__init__()
        self.keys, self.skip = [], None

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip = tag
        if self.skip is None:
            for name, value in attrs:
                if name in ATTRIBUTES:
                    self.add(value)

    handle_startendtag = handle_starttag

    def handle_endtag(self, tag):
        if tag == self.skip:
            self.skip = None

    def handle_data(self, data):
        if self.skip is None:
            self.add(data)

    def add(self, text):
        self.keys.append(' '.join(text.split()))


def template_keys(script):
    """The lookup key of every T`...` and KEY`...`: `${...}` becomes {0}, {1}, ..."""
    keys = []
    for start in re.finditer(r'\b(?:T|KEY)`', script):
        i, key, args = start.end(), '', 0
        while script[i] != '`':
            if script.startswith('${', i):
                key += '{%d}' % args
                args, depth, i = args + 1, 1, i + 2
                while depth:
                    depth += {'{': 1, '}': -1}.get(script[i], 0)
                    i += 1
            else:
                if script[i] == '\\':
                    raise ValueError(f'write the character itself, not an escape: {script[start.start():i + 6]}')
                key += script[i]
                i += 1
        keys.append(key)
    return keys


def viewer_keys():
    """Every English text in the viewer that a translation should cover, in page order."""
    page = (SRC / 'viewer.html').read_text(encoding='utf-8')
    markup, script = page.split('<script>', 1)
    parser = _PageText()
    parser.feed(markup)
    keys = [k for k in parser.keys + template_keys(re.sub(r'(?m)^\s*//.*$', '', script))
            if re.search(r'[A-Za-z]{2}', k) and k not in SAME]
    return list(dict.fromkeys(keys))


def load(code):
    return json.loads((LOCALES / f'{code}.json').read_text(encoding='utf-8'))


def codes():
    return sorted(p.stem for p in LOCALES.glob('*.json'))


def _forms(value):
    return list(value.values()) if isinstance(value, dict) else value if isinstance(value, list) else [value]


def _compare(code, part, source, texts):
    """Problems of one section; `source` maps each key to the English text(s)."""
    problems = [f'{code}: {part}: missing {k!r}' for k in source if k not in texts]
    problems += [f'{code}: {part}: not used any more {k!r}' for k in texts if k not in source]
    for key in source:
        value = texts.get(key)
        if isinstance(value, dict) and 'other' not in value:
            problems.append(f'{code}: {part}: {key!r} needs the plural form "other"')
        wanted = set().union(*(re.findall(r'\{\d\}', s) for s in _forms(source[key])))
        if isinstance(source[key], list) and len(_forms(value or [])) != len(source[key]):
            problems.append(f'{code}: {part}: {key!r} needs {len(source[key])} entries')
        for text in _forms(value or ''):
            used = set(re.findall(r'\{\d\}', text))
            if used - wanted or (not isinstance(value, (dict, list)) and wanted - used and text):
                problems.append(f'{code}: {part}: {key!r} has other placeholders than the English text')
            # viewer strings are put into HTML as they are
            if any(c in text and not any(c in s for s in _forms(source[key])) for c in '<>&"'):
                problems.append(f'{code}: {part}: {key!r} contains HTML or a double quote')
    return problems


def check():
    viewer = {k: k for k in viewer_keys()}
    source = load('en')['try']
    problems = []
    for code in codes():
        data = load(code)
        if not data.get('name'):
            problems.append(f'{code}: "name" is missing')
        problems += _compare(code, 'try', source, data.get('try', {}))
        if code != 'en':
            problems += _compare(code, 'strings', viewer, data.get('strings', {}))
    return problems


def write(code, data):
    text = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
    with (LOCALES / f'{code}.json').open('w', encoding='utf-8', newline='') as f:
        f.write(text)


def main(argv):
    if argv[:1] == ['new'] and len(argv) == 3:
        code, name = argv[1:]
        if (LOCALES / f'{code}.json').exists():
            sys.exit(f'{code}.json exists already')
        # start from the English text, so an unfinished file works at any time
        write(code, {'name': name, 'strings': {k: k for k in viewer_keys()}, 'try': load('en')['try']})
        print(f'Wrote src/erdscope/locales/{code}.json: translate the values, then run '
              'python3 tools/build_single_file.py && python3 docs/gen_try.py')
        return
    if argv:
        sys.exit(__doc__)
    problems = check()
    if problems:
        sys.exit('\n'.join(problems))
    print(f'{len(codes())} languages, {len(viewer_keys())} viewer texts: complete')


if __name__ == '__main__':
    main(sys.argv[1:])
