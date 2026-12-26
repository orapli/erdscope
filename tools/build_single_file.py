#!/usr/bin/env python3
"""Build the distributable single-file ``erd.py`` from the split development
source under ``src/erdscope/``.

erd.py ships on PyPI and is meant to be grabbed and run as one self-contained,
zero-dependency file. For development it is split up:

  * the Python is organised into concern-named fragments (``MODULES`` below),
    which are concatenated **in order** — they are an amalgamation of one flat
    module (SQLite-style), not an importable package, so no cross-module imports
    are needed and the result is byte-for-byte the assembled Python;
  * the embedded viewer (HTML/CSS/JS) lives in ``viewer.html``, its translations
    in ``locales/*.json``; both are inlined into a one-line sentinel that sits in
    ``exporters.py``.

Because both steps are pure textual assembly, the generated ``erd.py`` is fully
determined by the source; ``--check`` fails if the committed ``erd.py`` has
drifted (someone edited it directly, or forgot to rebuild).

Usage:
    python3 tools/build_single_file.py           # (re)generate erd.py
    python3 tools/build_single_file.py --check    # verify erd.py is up to date (CI)
"""
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / 'src' / 'erdscope'
TARGET = ROOT / 'erd.py'

# Concatenation order of the Python fragments. This is the source of truth for
# assembly order; the files are contiguous slices of one flat module. An entry
# ending in '/' is a *folder* of fragments — every ``*.py`` inside is included
# automatically (see expand_module), so a pluggable area like ``db/`` grows by
# just dropping a new file in, with no edit here.
MODULES = [
    'header.py',      # shebang, module docstring, imports
    'ir.py',          # IR/provider/provenance contract + SQL type shorthand
    'db/',            # DBAdapter base + registry, and the built-in DB adapters
    'merge.py',       # merge_ir + reconcile_db_fks + association identity
    'ts_source.py',   # TypeScript reader shared by the Drizzle and TypeORM overlays
    'frameworks/',    # FrameworkOverlay base + registry, Rails/Prisma/Django, FK inference
    'rails_schema.py', # rails.schema — static db/schema.rb parser (no Ruby execution)
    'sql_ddl.py',     # sql — static .sql (CREATE TABLE) parser for every dialect
    'laravel_migrations.py', # laravel.migrations — tables from database/migrations (no PHP execution)
    'sources.py',     # InputSpec normalization + source-type registry/dispatch
    'providers.py',   # DB provider seam, config layer + validation
    'exporters.py',   # Excel writer + the HTML_TEMPLATE sentinel (viewer inlined below)
    'config.py',      # config-file loading/validation, URL assembly, title
    'demo.py',        # `erdscope demo` — bundled sample DB, no pip-installed file needed
    'emit.py',        # --emit-json (canonical schema + fingerprint) and --emit-config
                      # (config-authoring YAML/JSON projection, level1 round trip)
    'diff.py',        # --diff (backlog #2): level1 schema diff / CI drift gate
    'lint.py',        # --lint: schema review findings (keys, FK indexes, FK types)
    'digest.py',      # --emit-digest (backlog #3): token-efficient Markdown digest for LLMs
    'dbml.py',        # --emit-dbml (backlog #5): minimal DBML export of the schema
    'mermaid.py',     # --emit-mermaid: Mermaid erDiagram export of the schema
    'plantuml.py',    # --emit-plantuml: PlantUML entity-relationship export of the schema
    'diff_markdown.py', # --diff-format markdown: diff as Markdown + Mermaid (PR comments)
    'cli.py',         # argparse main, serialize_for_viewer, _finish
]


def expand_module(entry):
    """Resolve a MODULES entry to the ordered list of fragment paths it emits.

    A plain filename is itself. A folder entry (trailing '/') expands to every
    ``*.py`` inside it, with ``base.py`` emitted FIRST (it defines the abstract
    base and registry that the sibling implementation files subclass at import
    time) and the rest in sorted order — a deterministic, "base before its
    subclasses" ordering so the amalgamation stays load-safe and byte-stable."""
    if not entry.endswith('/'):
        return [SRC / entry]
    folder = SRC / entry.rstrip('/')
    files = sorted(folder.glob('*.py'), key=lambda p: (p.name != 'base.py', p.name))
    if not files:
        sys.exit(f'build error: folder module {entry!r} contains no *.py files')
    return files

# Python 3.9 fails to read a source file ("Non-UTF-8 code") when a multi-byte
# character lies across its 8 KB line buffer, so no line may come near that.
MAX_LINE = 4000

# The sentinel line in exporters.py. It is valid Python (a placeholder string
# assignment), so the fragment stays parseable; the build swaps it for the real
# viewer. The marker must never occur in the viewer content.
SENTINEL = 'HTML_TEMPLATE = r"""__ERDSCOPE_VIEWER_TEMPLATE__"""'


def check_fragments(fragments):
    """Guard the two ways a flat amalgamation fails silently.

    * A fragment that doesn't end in a newline would be glued onto the first
      line of the next one (and if it ends in a comment, that line vanishes).
    * Every fragment shares ONE namespace, so a top-level ``def``/``class``
      name defined in two fragments makes the later one silently replace the
      earlier for every caller — fixing one copy would then do nothing."""
    seen = {}
    for path in fragments:
        text = path.read_text(encoding='utf-8')
        rel = path.relative_to(SRC)
        if text and not text.endswith('\n'):
            sys.exit(f'build error: {rel} does not end with a newline')
        for node in ast.parse(text, filename=str(rel)).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in seen:
                    sys.exit(f'build error: top-level {node.name!r} is defined in both '
                             f'{seen[node.name]} and {rel}:{node.lineno} — the fragments '
                             'share one namespace, so the later one would silently win')
                seen[node.name] = f'{rel}:{node.lineno}'


def viewer_locales():
    """The translations the viewer carries: every locales/*.json except English,
    whose text is in viewer.html itself. Adding a language is adding a file."""
    data = {}
    for path in sorted((SRC / 'locales').glob('*.json')):
        if path.stem != 'en':
            locale = json.loads(path.read_text(encoding='utf-8'))
            data[path.stem] = {k: locale[k] for k in ('name', 'manual', 'strings') if k in locale}
    # one text per line, see MAX_LINE
    return json.dumps(data, ensure_ascii=False, indent=0).replace('<', '\\u003c')


def build():
    fragments = [path for m in MODULES for path in expand_module(m)]
    check_fragments(fragments)
    python = ''.join(p.read_text(encoding='utf-8') for p in fragments)
    viewer = (SRC / 'viewer.html').read_text(encoding='utf-8')
    if python.count(SENTINEL) != 1:
        sys.exit(f'build error: expected exactly one viewer sentinel across '
                 f'{", ".join(MODULES)}, found {python.count(SENTINEL)}')
    if viewer.count('__LOCALES__') != 1:
        sys.exit('build error: expected exactly one __LOCALES__ in viewer.html')
    viewer = viewer.replace('__LOCALES__', viewer_locales())
    if '"""' in viewer:
        sys.exit('build error: viewer.html contains a triple double-quote, '
                 'which would break the r""" ... """ inlining')
    out = python.replace(SENTINEL, 'HTML_TEMPLATE = r"""' + viewer + '"""', 1)
    for number, line in enumerate(out.split('\n'), 1):
        if len(line.encode('utf-8')) > MAX_LINE and not line.isascii():
            sys.exit(f'build error: line {number} of erd.py is too long for Python 3.9')
    return out


def main():
    out = build()
    if '--check' in sys.argv:
        if not TARGET.exists():
            sys.exit('erd.py does not exist — run: python3 tools/build_single_file.py')
        if TARGET.read_text(encoding='utf-8') != out:
            sys.exit('erd.py is out of date with src/erdscope/ — run: '
                     'python3 tools/build_single_file.py')
        print('erd.py is up to date with src/erdscope/')
        return
    # newline='' keeps the LF endings already in `out` as-is. write_text()
    # opens in text mode and would translate them to the platform default —
    # CRLF on Windows — which would make the committed erd.py fail the
    # byte-for-byte --check above on the very next run. write_text() only
    # grew a newline= parameter in Python 3.10, and this project's floor is
    # 3.9, so open() is used explicitly instead.
    with TARGET.open('w', encoding='utf-8', newline='') as f:
        f.write(out)
    print(f'Wrote {TARGET} ({len(out)} bytes)')


if __name__ == '__main__':
    main()
