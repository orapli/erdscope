#!/usr/bin/env python3
"""
erdscope — your SQL, database, or code as one interactive ER diagram file.
Reads MySQL / PostgreSQL / SQLite, .sql files, application code, or a config
schema; can also write Excel table definitions.
Usage:
    python3 erd.py mysql://readonly@host:3306/dbname [-o erd.html]
    python3 erd.py postgres://readonly@host:5432/dbname[?schema=name]
    python3 erd.py sqlite:///path/to/app.db [--excel defs.xlsx]
    python3 erd.py schema.sql                # CREATE TABLE statements, any dialect
    python3 erd.py --models /path/to/app     # code only — no database needed
    python3 erd.py demo                      # bundled sample, no DB of your own

Any one of three sources is enough: a database, application code
(--models: Rails / Prisma / Django, auto-detected), or a config `tables:`
schema. They merge as layered providers — database -> code -> config.

Intermediate representation (IR) — everything downstream (HTML/JS, exports)
consumes this shape:
    tables = {
      "table_name": {
        "primary_key": "id" | ["order_id","item_id"] | None,   # list = composite PK
        "comment"?: str,
        "schema_missing"?: bool,        # model exists but no DB table
        "columns": [{"name","type","nullable","primary",
                     "sql_type"?, "default"?, "extra"?, "comment"?}],
        "indexes": [{"name","columns":[...],"unique":bool}],
        "associations": [{"type": has_many|belongs_to|has_one|has_and_belongs_to_many,
                          "name", "target",
                          "through"?, "foreign_key"?, "polymorphic"?,
                          "db_fk"?, "inferred"?, "manual"?, "schema_fk"?}],
      }
    }

Provider / provenance contracts — live in the pipeline. Parsers return
ProviderResult; the merge step folds layered providers (db -> framework ->
config); association provenance is a representative `provenance` string plus
a `sources` set, converted back to the legacy boolean flags only at
serialization time, so the DATA_JSON output stays byte-identical.

    # A per-table "fragment": every field optional. An absent key means "this
    # provider didn't supply it — keep the lower layer's value"; an explicit
    # null/[]/"" means "overwrite with empty" (Config only). Table name is the
    # map key, so it isn't repeated inside the fragment.
    ColumnIR = {"name": str,                        # required — identity key
                "type"?: str, "sql_type"?: str, "nullable"?: bool,
                "primary"?: bool,                   # composite PKs: several cols true
                "default"?: str, "extra"?: str, "comment"?: str|None}
    IndexIR  = {"name"?: str, "columns": list[str], "unique"?: bool}
    AssociationFragment = {"type": ..., "name": str, "target": str,
                           "foreign_key"?: str,     # single-column FK only (§4.2)
                           "through"?: str, "polymorphic"?: bool}
    TableFragment = {"comment"?: str|None,
                     "primary_key"?: str|list[str]|None,   # list = composite PK
                     "columns"?: [ColumnIR], "indexes"?: [IndexIR],
                     "associations"?: [AssociationFragment]}
    IR = dict[table_name, TableFragment]

    # Each parser is (moving toward) "parse only, no merging" and returns:
    Source         = {"kind": "db"|"framework"|"config"|"schema",
                      "provider": "mysql"|"postgres"|"rails"|"prisma"|"django"|"config"
                                 |"rails.schema"|"sql",
                      "location"?: str}            # url (no password) / dir / config path
    Warning        = str   # human-readable; caller adds the "Warning:" prefix
    ProviderResult = {"source": Source, "tables": IR, "warnings": list[Warning]}

    # Association provenance (§9). Internally it is a representative
    # `provenance` string plus a `sources` set; on the way to HTML/Excel it is
    # converted back to the legacy booleans the viewer/Excel already read, so
    # the serialized output is byte-identical. The representative precedence at
    # merge time is manual > declared > db_fk > inferred (hand-declared beats
    # code, code beats a raw DB constraint, all beat a guess).
    provenance = "declared" | "db_fk" | "manual" | "inferred"
    #   DB FK constraint -> db_fk ; framework declaration -> declared ;
    #   config relations/associations -> manual ; --infer-fk post-pass -> inferred
    #   legacy flag mapping: db_fk/inferred/manual -> {<flag>: True}; declared -> {}
"""
import abc, ast, contextlib, copy, getpass, hashlib, io, os, subprocess, sys, json, re, argparse
from html import escape as _html_escape
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urlparse

# Single source of truth for the package version (mirrored, not read
# dynamically, into pyproject.toml's `version` — kept in sync by
# tests/test_version.py). erd.py must stay importable/runnable standalone,
# so this can't be sourced from pyproject.toml at runtime.
__version__ = '0.15.0'

# ---------------------------------------------------------------------------
# Provider / provenance contracts
# ---------------------------------------------------------------------------
# Parsers and merge route through these (providers.py / merge.py); serialization
# converts provenance back to legacy flags in cli.py. No side effects; dicts
# only — the single-file, zero-dependency shape is preserved.

# Representative provenance -> the legacy boolean flag(s) the HTML/Excel
# serializers already read. 'declared' carries no flag (bare = code-declared).
_PROVENANCE_TO_FLAG = {'db_fk': 'db_fk', 'manual': 'manual', 'inferred': 'inferred',
                       'schema_fk': 'schema_fk'}


def make_provider_result(kind, provider, tables, location=None, warnings=None):
    """Build a ProviderResult dict (§5): a Source describing where this IR came
    from, the parsed `tables` IR itself, and any non-fatal warnings. Pure — it
    only assembles the dict, never mutates `tables`. `location` (a
    password-free URL / directory / config path) is omitted from Source when
    None; `warnings` defaults to an empty list."""
    source = {'kind': kind, 'provider': provider}
    if location is not None:
        source['location'] = location
    return {'source': source, 'tables': tables,
            'warnings': list(warnings) if warnings else []}


_ASSOCIATION_TYPES = {'belongs_to', 'has_one', 'has_many',
                      'has_and_belongs_to_many'}


def validate_tables_ir(tables, provider='provider', require_complete=False):
    """Validate the structural provider boundary without rejecting sparse IR.

    Framework overlays may contribute only associations while DB adapters
    normally contribute complete tables, so this checks container shapes and
    identity fields. ``require_complete`` applies the stronger DB-adapter
    contract. Returns ``tables`` unchanged for easy use at dispatch boundaries;
    raises ValueError with a provider-local path.
    """
    if not isinstance(tables, dict):
        raise ValueError(f'{provider}: tables must be a dict')
    for tname, table in tables.items():
        where = f'{provider}: table {tname!r}'
        if not isinstance(tname, str) or not tname:
            raise ValueError(f'{provider}: table names must be non-empty strings')
        if not isinstance(table, dict):
            raise ValueError(f'{where} must be a dict')
        if require_complete:
            missing = {'primary_key', 'columns', 'indexes', 'associations'} - set(table)
            if missing:
                raise ValueError(f'{where} is missing DB fields {sorted(missing)}')
        for field in ('columns', 'indexes', 'associations'):
            if field in table and not isinstance(table[field], list):
                raise ValueError(f'{where}.{field} must be a list')
        if 'comment' in table and table['comment'] is not None \
                and not isinstance(table['comment'], str):
            raise ValueError(f'{where}.comment must be a string or null')
        if 'schema_missing' in table and not isinstance(table['schema_missing'], bool):
            raise ValueError(f'{where}.schema_missing must be a boolean')
        pk = table.get('primary_key')
        if 'primary_key' in table and not (
                pk is None or isinstance(pk, str)
                or (isinstance(pk, list) and all(isinstance(x, str) for x in pk))):
            raise ValueError(f'{where}.primary_key must be a string, list of strings, or null')
        for i, col in enumerate(table.get('columns', [])):
            cwhere = f'{where}.columns[{i}]'
            if not isinstance(col, dict):
                raise ValueError(f'{cwhere} must be a dict')
            if not isinstance(col.get('name'), str) or not col['name']:
                raise ValueError(f'{cwhere}.name must be a non-empty string')
            for field in ('type', 'sql_type', 'default', 'extra'):
                if field in col and not isinstance(col[field], str):
                    raise ValueError(f'{cwhere}.{field} must be a string')
            if 'comment' in col and col['comment'] is not None \
                    and not isinstance(col['comment'], str):
                raise ValueError(f'{cwhere}.comment must be a string or null')
            for field in ('nullable', 'primary'):
                if field in col and not isinstance(col[field], bool):
                    raise ValueError(f'{cwhere}.{field} must be a boolean')
        for i, index in enumerate(table.get('indexes', [])):
            iwhere = f'{where}.indexes[{i}]'
            if not isinstance(index, dict):
                raise ValueError(f'{iwhere} must be a dict')
            if not isinstance(index.get('columns'), list) or not index['columns'] or not all(
                    isinstance(x, str) and x for x in index['columns']):
                raise ValueError(f'{iwhere}.columns must be a list of non-empty strings')
            if 'name' in index and not isinstance(index['name'], str):
                raise ValueError(f'{iwhere}.name must be a string')
            if 'unique' in index and not isinstance(index['unique'], bool):
                raise ValueError(f'{iwhere}.unique must be a boolean')
        for i, assoc in enumerate(table.get('associations', [])):
            awhere = f'{where}.associations[{i}]'
            if not isinstance(assoc, dict):
                raise ValueError(f'{awhere} must be a dict')
            if assoc.get('type') not in _ASSOCIATION_TYPES:
                raise ValueError(f'{awhere}.type must be one of '
                                 f'{sorted(_ASSOCIATION_TYPES)}')
            for field in ('name', 'target'):
                if not isinstance(assoc.get(field), str) or not assoc[field]:
                    raise ValueError(f'{awhere}.{field} must be a non-empty string')
            for field in ('foreign_key', 'through'):
                if field in assoc and not isinstance(assoc[field], str):
                    raise ValueError(f'{awhere}.{field} must be a string')
            for field in ('polymorphic', 'db_fk', 'schema_fk', 'manual', 'inferred'):
                if field in assoc and not isinstance(assoc[field], bool):
                    raise ValueError(f'{awhere}.{field} must be a boolean')
    return tables


def validate_provider_result(result, provider='provider', expected_kind=None,
                             expected_provider=None):
    """Validate a parser's ProviderResult and return it unchanged."""
    if not isinstance(result, dict):
        raise ValueError(f'{provider}: result must be a ProviderResult dict')
    if set(result) != {'source', 'tables', 'warnings'}:
        raise ValueError(f'{provider}: result must contain exactly source, tables, warnings')
    source = result['source']
    if not isinstance(source, dict):
        raise ValueError(f'{provider}: source must be a dict')
    if not isinstance(source.get('kind'), str) or not source['kind']:
        raise ValueError(f'{provider}: source.kind must be a non-empty string')
    if not isinstance(source.get('provider'), str) or not source['provider']:
        raise ValueError(f'{provider}: source.provider must be a non-empty string')
    if 'location' in source and not isinstance(source['location'], str):
        raise ValueError(f'{provider}: source.location must be a string when present')
    if expected_kind is not None and source['kind'] != expected_kind:
        raise ValueError(f'{provider}: source.kind must be {expected_kind!r}')
    if expected_provider is not None and source['provider'] != expected_provider:
        raise ValueError(f'{provider}: source.provider must be {expected_provider!r}')
    if not isinstance(result['warnings'], list) or not all(
            isinstance(x, str) for x in result['warnings']):
        raise ValueError(f'{provider}: warnings must be a list of strings')
    validate_tables_ir(result['tables'], provider)
    return result


def provenance_of(assoc):
    """Representative provenance (§9.1) for an association dict, derived from
    the legacy boolean flags it currently carries. Precedence when several
    coexist: manual > db_fk > schema_fk > inferred; a bare association (no
    flag) is 'declared'. This is the read half of the legacy<->provenance
    seam."""
    if assoc.get('manual'):
        return 'manual'
    if assoc.get('db_fk'):
        return 'db_fk'
    if assoc.get('schema_fk'):
        return 'schema_fk'
    if assoc.get('inferred'):
        return 'inferred'
    return 'declared'


def legacy_flags_for(provenance):
    """The legacy boolean flag dict to serialize for a given representative
    provenance (§9.3): db_fk/manual/inferred -> {<flag>: True}, and 'declared'
    -> {} (no badge). The write half of the seam; round-trips with
    provenance_of for each of the four provenances."""
    flag = _PROVENANCE_TO_FLAG.get(provenance)
    return {flag: True} if flag else {}


def _assoc_provenance(assoc):
    """Provenance of an association regardless of which shape it carries: the
    merged IR stores a structured `provenance` string (Step 10); a legacy-shape
    association (parser output, or a synthetic test fixture) stores boolean
    flags. Prefer the explicit provenance, else derive it from the flags. Lets
    the internals (reconcile_db_fks) treat both shapes uniformly."""
    return assoc.get('provenance') or provenance_of(assoc)

# ---------------------------------------------------------------------------
# SQL type shorthand (information_schema DATA_TYPE -> display type)
# ---------------------------------------------------------------------------
SQL_TYPES = {
    'character varying': 'string', 'varchar': 'string', 'char': 'string',
    'timestamp without time zone': 'datetime', 'timestamp with time zone': 'datetime',
    'timestamp': 'datetime', 'datetime': 'datetime',
    'time without time zone': 'time', 'time': 'time', 'date': 'date',
    'double precision': 'float', 'float': 'float', 'real': 'float',
    'numeric': 'decimal', 'decimal': 'decimal',
    'bigint': 'bigint', 'bigserial': 'bigint', 'integer': 'integer', 'int': 'integer',
    'serial': 'integer', 'smallint': 'integer', 'tinyint': 'integer', 'mediumint': 'integer',
    'text': 'text', 'longtext': 'text', 'mediumtext': 'text',
    'boolean': 'boolean', 'jsonb': 'jsonb', 'json': 'json', 'uuid': 'uuid',
    'bytea': 'binary', 'blob': 'binary', 'longblob': 'binary', 'inet': 'inet',
}
# ---------------------------------------------------------------------------
# Database adapters — the DB layer's pluggable "URL scheme -> IR" surface.
#
# A DBAdapter turns a connection URL into the IR (the `tables` dict every
# downstream step consumes). The built-in engines live in the sibling db/*.py
# fragments — one file per engine — and each @register_adapter's its class under
# the URL scheme(s) it answers to. Adding an engine is "drop a db/<name>.py that
# subclasses DBAdapter and registers itself"; the build picks the folder up
# automatically (tools/build_single_file.py), and users can register the very
# same way at run time from a --adapter plugin file, without editing erdscope.
#
# This base file also holds the machinery the built-in adapters share: the
# information_schema-shaped IR builder (mysql_ir), the "is this FK 1:1" test,
# and the tab-separated-output unescaping the CLI fallbacks need. Those stay
# module-level free functions (not methods) on purpose — the test suite
# monkeypatches them by name, and gen_demo calls erd.mysql_ir directly.
# ---------------------------------------------------------------------------
import abc
import re
import sys
from pathlib import Path


DB_ADAPTERS = {}   # url scheme (lower-case) -> DBAdapter subclass


def register_adapter(cls):
    """Class decorator: register a DBAdapter subclass under each of its
    `schemes` (case-insensitively). Returns the class unchanged, so it can also
    be used directly. A later registration for a scheme replaces an earlier one,
    which is exactly what lets a --adapter plugin override a built-in engine."""
    if not isinstance(cls, type) or not issubclass(cls, DBAdapter):
        raise TypeError('register_adapter requires a DBAdapter subclass')
    if getattr(cls, '__abstractmethods__', None):
        raise TypeError(f'{cls.__name__} must implement fetch(url)')
    if not isinstance(cls.name, str) or not re.fullmatch(r'[a-z][a-z0-9_-]*', cls.name):
        raise ValueError(f'{cls.__name__}.name must be a lower-case provider identifier')
    if not isinstance(cls.label, str):
        raise ValueError(f'{cls.__name__}.label must be a string')
    if not isinstance(cls.schemes, (tuple, list)) or not cls.schemes:
        raise ValueError(f'{cls.__name__}.schemes must be a non-empty tuple/list')
    for scheme in cls.schemes:
        if not isinstance(scheme, str) or not re.fullmatch(
                r'[a-z][a-z0-9+.-]*', scheme, flags=re.IGNORECASE):
            raise ValueError(f'{cls.__name__}.schemes contains invalid URL scheme {scheme!r}')
        DB_ADAPTERS[scheme.lower()] = cls
    return cls


class DBAdapter(abc.ABC):
    """Abstract base for a database adapter: read a live schema from a
    connection URL and return the IR (the `tables` dict mysql_ir builds).

    To add another engine, subclass this and:
      * set `schemes` to the URL scheme(s) it answers to, e.g. ('sqlite',);
      * set `name` to the short provider id recorded in the IR's Source (§5),
        e.g. 'sqlite' — it appears in provenance and the output;
      * optionally set `label` to a pretty display name for the progress line
        (defaults to `name`);
      * implement fetch(url) to return the IR;
      * decorate the class with @register_adapter.

    ``db_provider(url)`` selects this class from the URL scheme, instantiates
    it with no arguments, calls ``fetch(url)`` once, validates the returned
    complete tables IR, then wraps it in a DB ProviderResult. ``fetch`` must not
    return a ProviderResult itself. The minimum useful table shape is::

        {'users': {
            'primary_key': 'id',
            'columns': [{'name': 'id', 'type': 'integer',
                         'nullable': False, 'primary': True}],
            'indexes': [],
            'associations': []}}

    Every DB table requires ``primary_key``, ``columns``, ``indexes``, and
    ``associations``. Columns require ``name``; indexes require ``columns``;
    associations require ``type``, ``name``, ``target``.
    See ``validate_tables_ir`` for the executable contract. Keep connections
    read-only where the engine permits it, close resources in ``fetch``, and
    never include credentials in errors or returned metadata.
    """
    schemes = ()      # URL schemes handled, e.g. ('postgres', 'postgresql')
    name = ''         # provider id for the ProviderResult Source (§5)
    label = ''        # pretty display name for the "Fetched from …" line

    @abc.abstractmethod
    def fetch(self, url):
        """Return complete DB tables IR for ``url``. Called once, then validated."""
        raise NotImplementedError


def db_adapter_for(scheme):
    """The registered DBAdapter subclass for a URL scheme (case-insensitive),
    or None if no adapter handles it."""
    return DB_ADAPTERS.get((scheme or '').lower())


def load_adapter_plugins(paths):
    """Import each user adapter plugin (a --adapter path / config `adapters`
    entry): a plain Python file that defines a DBAdapter subclass and registers
    it with @register_adapter. The plugin can `from erd import DBAdapter,
    register_adapter` — we alias the running erdscope module under both `erd`
    and `erdscope` first, so the plugin registers into the LIVE registry rather
    than a freshly re-imported second copy of it. Registration order is config
    entries then CLI ones, and a later entry overriding a scheme is intentional
    (last one wins), which is how a plugin can replace a built-in engine."""
    import importlib.util, types
    me = sys.modules.get(__name__)
    if me is None:
        # Exec'd without being registered in sys.modules (e.g. a test harness):
        # expose a stand-in whose namespace shares the live globals, so
        # `from erd import register_adapter` hands back the real, live objects
        # (register_adapter still mutates the live DB_ADAPTERS).
        me = types.ModuleType(__name__)
        me.__dict__.update(globals())
        sys.modules[__name__] = me
    for alias in ('erd', 'erdscope'):
        sys.modules.setdefault(alias, me)
    for i, path in enumerate(paths):
        p = Path(path).expanduser().resolve()
        if not p.exists():
            sys.exit(f'Error: --adapter plugin {p} does not exist')
        spec = importlib.util.spec_from_file_location(f'_erdscope_adapter_{i}', p)
        if spec is None or spec.loader is None:
            sys.exit(f'Error: could not load adapter plugin {p}')
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except SystemExit:
            raise
        except Exception as e:
            sys.exit(f'Error: adapter plugin {p} failed to import: {e}')


# --- Tab-separated CLI output unescaping (shared by the CLI fallbacks) ------
_MYSQL_TSV_ESCAPES = {'0': '\0', 'b': '\b', 'n': '\n', 'r': '\r', 't': '\t', '\\': '\\'}
# COPY TO STDOUT (the psql CLI path) escapes the same characters plus \f \v
_COPY_TSV_ESCAPES = {**_MYSQL_TSV_ESCAPES, 'f': '\f', 'v': '\v'}

def _unescape_tsv_field(s, escapes):
    """Undo tab-separated-output escaping (mysql --batch, or COPY TO STDOUT
    text format — they share the same core contract). \\N alone means SQL
    NULL (mapped to '' — same convention the driver paths already use for
    None); elsewhere the entries of `escapes` decode to their literal
    characters. A single left-to-right pass (not chained .replace() calls)
    is required: independent replacements can misfire on adjacent escapes,
    e.g. an escaped backslash immediately followed by an escaped tab."""
    if s == '\\N':
        return ''
    if '\\' not in s:
        return s
    out, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        if c == '\\' and i + 1 < n and s[i + 1] in escapes:
            out.append(escapes[s[i + 1]])
            i += 2
        else:
            out.append(c)
            i += 1
    return ''.join(out)

def _unescape_mysql_field(s):
    # mysql --batch prints a SQL NULL as the bare, unescaped word `NULL`
    # (the \N escape is the SELECT ... INTO OUTFILE / mysqldump spelling,
    # not the batch client's; _unescape_tsv_field above still accepts it
    # harmlessly). Map the bare form to '' so the CLI fallback agrees with
    # the PyMySQL path (which maps None -> ''); without this, a NULL column
    # default surfaces as the literal string 'NULL' in the IR whenever the
    # CLI fallback is used. Deliberate, accepted ambiguity: in --batch
    # output an actual SQL NULL and a field whose text is the 4-letter word
    # NULL are byte-identical, so no unescaper can tell them apart — we
    # side with the (overwhelmingly more common) SQL NULL reading.
    if s == 'NULL':
        return ''
    return _unescape_tsv_field(s, _MYSQL_TSV_ESCAPES)

def _unescape_copy_field(s):
    return _unescape_tsv_field(s, _COPY_TSV_ESCAPES)

def _url_unquote(s):
    """Percent-decode a URL component (user / password / database name) —
    urlparse leaves `p%40ss` encoded, but the server wants `p@ss`."""
    from urllib.parse import unquote
    return unquote(s) if s else s

def _cli_lines(stdout):
    """Records of a client CLI's stdout: bytes decoded as UTF-8 and split on
    newline ONLY (str.splitlines also breaks on \x1c-\x1e, \x85, U+2028/2029
    and \f, all of which can legitimately occur inside a free-text comment)."""
    text = stdout.decode('utf-8', errors='replace') if isinstance(stdout, bytes) else stdout
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    return [ln[:-1] if ln.endswith('\r') else ln for ln in lines]

def mysql_ir(table_rows, col_rows, fk_rows, index_rows):
    """Build the IR from information_schema rows (pure; unit-testable).

    table_rows: (TABLE_NAME, TABLE_COMMENT)
    col_rows:   (TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, IS_NULLABLE,
                 COLUMN_KEY, COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT)
    fk_rows:    (TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME
                 [, CONSTRAINT, SEQ, REFERENCED_COLUMN]) — the optional fields
                 group a composite key and name the referenced column ('' = the
                 primary key); kept as the table's private `_fks` for --lint
    index_rows: (TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME
                 [, PARTIAL]) — an optional 6th truthy PARTIAL flag marks a
                 partial (`WHERE ...`) index; it is kept as the private
                 `_partial` marker (never output) and excluded from 1:1 detection
    """
    tables = {}
    for tname, tcomment in table_rows:
        tables[tname] = {'columns': [], 'associations': [], 'indexes': [],
                         'primary_key': None}
        if tcomment:
            tables[tname]['comment'] = tcomment
    for tname, col, dtype, ctype, is_null, key, default, extra, comment in col_rows:
        t = tables.get(tname)
        if t is None:
            continue  # views etc. — not in table_rows
        c = {'name': col, 'type': SQL_TYPES.get(dtype.lower(), dtype.lower()),
             'sql_type': ctype, 'nullable': is_null.upper() == 'YES',
             'primary': key == 'PRI'}
        if default:
            c['default'] = default
        if extra:
            c['extra'] = extra
        if comment:
            c['comment'] = comment
        if key == 'PRI':
            # contract: str for a single-column PK, an ordered list for a
            # composite one (column order — COLUMN_KEY carries no key position)
            pk = t['primary_key']
            if pk is None:
                t['primary_key'] = col
            elif isinstance(pk, str):
                t['primary_key'] = [pk, col]
            else:
                pk.append(col)
        t['columns'].append(c)
    idx = {}
    for row in index_rows:
        tname, iname, non_unique, seq, col = row[:5]
        partial = len(row) > 5 and str(row[5]) in ('1', 'True', 't', 'true')
        if tname not in tables:
            continue
        key = (tname, iname)
        e = idx.setdefault(key, {'name': iname, 'columns': [],
                                 'unique': str(non_unique) in ('0', 'False')})
        if partial and e['unique']:
            # a partial unique index is unique only over the rows its predicate
            # selects, so it must not make an FK look 1:1. Private marker:
            # serialize_for_viewer strips it, every other output whitelists keys.
            e['_partial'] = True
        if not col:
            # functional/expression index component (MySQL 8 reports
            # COLUMN_NAME NULL): no column to show. The index no longer covers
            # exactly its listed columns, so it can't count as unique for 1:1
            # detection.
            e['unique'] = False
            continue
        e['columns'].append((int(seq), col))
    for (tname, _), e in sorted(idx.items()):
        e['columns'] = [c for _, c in sorted(e['columns'])]
        if not e['columns']:
            continue
        tables[tname]['indexes'].append(e)
    # built before fk_rows so DB FKs can tell 1:1 (FK column alone under a
    # unique index) from the default many:1 apart — a naked FK column can
    # repeat, but a uniquely-constrained one can't, by definition
    constraints = {}
    for row in fk_rows:
        tname, col, ref = row[:3]
        if tname not in tables or ref not in tables:
            continue
        if len(row) > 5:
            constraints.setdefault((tname, ref, row[3]), []).append((int(row[4]), col, row[5]))
        name = col[:-3] if col.endswith('_id') else col
        # has_one here means "this side's column is the FK, but it's 1:1" —
        # same convention parse_django uses for OneToOneField
        assoc_type = 'has_one' if _unique_single_col(tables[tname], col) else 'belongs_to'
        tables[tname]['associations'].append(
            {'type': assoc_type, 'name': name, 'target': ref,
             'foreign_key': col, 'db_fk': True})
    for (tname, ref, _), cols in constraints.items():
        cols.sort(key=lambda c: c[0])
        tables[tname].setdefault('_fks', []).append(
            {'columns': [c[1] for c in cols], 'target': ref, 'ref_columns': [c[2] for c in cols]})
    return tables

def _unique_single_col(table, col):
    """True if `col` is, by itself, the entire column list of some unique
    index on `table` — the DB-level signal for "this FK is really 1:1"."""
    return any(ix['unique'] and not ix.get('_partial') and ix['columns'] == [col]
               for ix in table['indexes'])
# ---------------------------------------------------------------------------
# MySQL adapter (information_schema via PyMySQL or the mysql CLI)
# ---------------------------------------------------------------------------
def mysql_query_rows(url, sql):
    """Run a query and return rows as tuples of strings ('' for NULL).
    Prefers PyMySQL when installed; otherwise shells out to the mysql CLI,
    so the tool itself stays dependency-free."""
    u = urlparse(url)
    host, port, db = u.hostname or '127.0.0.1', u.port or 3306, _url_unquote(u.path.lstrip('/'))
    user, upass = _url_unquote(u.username), _url_unquote(u.password)
    try:
        import pymysql
    except ImportError:
        pymysql = None
    if pymysql:
        try:
            conn = pymysql.connect(host=host, port=port, user=user,
                                   password=upass or os.environ.get('MYSQL_PWD', ''),
                                   database=db, charset='utf8mb4')
        except pymysql.err.MySQLError as e:
            # wrong host/password/db is the single most common daily failure
            # here — a raw pymysql traceback is far less useful than the
            # clean one-liner the mysql-CLI path below already gives
            sys.exit(f'Error: could not connect to MySQL at {host}:{port}: {e}')
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                return [tuple('' if v is None else str(v) for v in r)
                        for r in cur.fetchall()]
        except pymysql.err.MySQLError as e:
            sys.exit(f'Error: mysql query failed: {e}')
        finally:
            conn.close()
    # No --raw: table/column comments are free-text and commonly contain
    # tabs or newlines, which --raw's disabled escaping would otherwise
    # leave as literal bytes in the tab-separated stream — corrupting the
    # field count on split('\t') and splitting records early on splitlines().
    # Without --raw, mysql escapes \0 \b \n \r \t \\ and represents NULL as
    # the literal two-char marker \N, all unescaped below.
    cmd = ['mysql', '--batch', '--skip-column-names',
           '--default-character-set=utf8mb4', '-h', host, '-P', str(port)]
    if user:
        cmd += ['-u', user]
    cmd += [db, '-e', sql]
    env = dict(os.environ)
    if upass:
        env['MYSQL_PWD'] = upass  # keep the password off the argv
    try:
        r = subprocess.run(cmd, capture_output=True, env=env)
    except FileNotFoundError:
        sys.exit('Error: neither PyMySQL nor the mysql CLI is available '
                 '(pip install pymysql, or install a MySQL client)')
    if r.returncode != 0:
        sys.exit(f'Error: mysql query failed: '
                 f"{r.stderr.decode('utf-8', errors='replace').strip()}")
    return [tuple(_unescape_mysql_field(v) for v in line.split('\t'))
            for line in _cli_lines(r.stdout)]

def parse_mysql(url):
    db = _url_unquote(urlparse(url).path.lstrip('/'))
    if not re.fullmatch(r'\w+', db or ''):
        sys.exit('Error: the mysql URL must include a database name, '
                 'e.g. mysql://readonly@127.0.0.1:3307/myapp_production')
    u = urlparse(url)
    # No password in the URL (which would land in shell history) and none
    # set via MYSQL_PWD: prompt for it instead of silently trying blank auth.
    # Skipped when not interactive (e.g. under a test harness or CI) so the
    # process never blocks waiting on stdin.
    if u.password is None and not os.environ.get('MYSQL_PWD') and sys.stdin.isatty():
        os.environ['MYSQL_PWD'] = getpass.getpass(
            f"MySQL password for {u.username or 'root'}@{u.hostname or '127.0.0.1'}: ")
    table_rows = mysql_query_rows(url,
        f"SELECT TABLE_NAME, TABLE_COMMENT FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA='{db}' AND TABLE_TYPE='BASE TABLE'")
    col_rows = mysql_query_rows(url,
        f"SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, IS_NULLABLE, "
        f"COLUMN_KEY, COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT "
        f"FROM information_schema.COLUMNS WHERE TABLE_SCHEMA='{db}' "
        f"ORDER BY TABLE_NAME, ORDINAL_POSITION")
    fk_rows = mysql_query_rows(url,
        f"SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, "
        f"CONSTRAINT_NAME, ORDINAL_POSITION, REFERENCED_COLUMN_NAME "
        f"FROM information_schema.KEY_COLUMN_USAGE "
        f"WHERE TABLE_SCHEMA='{db}' AND REFERENCED_TABLE_NAME IS NOT NULL")
    index_rows = mysql_query_rows(url,
        f"SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME "
        f"FROM information_schema.STATISTICS WHERE TABLE_SCHEMA='{db}' "
        f"ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX")
    return mysql_ir(table_rows, col_rows, fk_rows, index_rows)

@register_adapter
class MySQLAdapter(DBAdapter):
    """MySQL / MariaDB, read from information_schema (PyMySQL, or the mysql CLI
    as a dependency-free fallback)."""
    schemes = ('mysql',)
    name = 'mysql'
    label = 'MySQL'

    def fetch(self, url):
        return parse_mysql(url)
# ---------------------------------------------------------------------------
# PostgreSQL adapter (pg_catalog via psycopg/psycopg2 or the psql CLI)
# ---------------------------------------------------------------------------
def postgres_query_rows(url, sql):
    """Run a query and return rows as tuples of strings ('' for NULL).
    Prefers psycopg (v3), then psycopg2, when installed; otherwise shells
    out to the psql CLI — same dependency-free spirit as mysql_query_rows.
    The CLI path wraps the query in COPY (...) TO STDOUT, whose text format
    escapes tabs/newlines/backslashes and spells NULL as \\N — the same
    framing contract mysql --batch provides, so free-text comments can't
    corrupt the field/record structure."""
    u = urlparse(url)
    host, port, db = u.hostname or '127.0.0.1', u.port or 5432, _url_unquote(u.path.lstrip('/'))
    user = _url_unquote(u.username)
    password = _url_unquote(u.password) or os.environ.get('PGPASSWORD', '')
    driver = None
    try:
        import psycopg as driver  # psycopg 3
    except ImportError:
        try:
            import psycopg2 as driver
        except ImportError:
            pass
    if driver:
        try:
            conn = driver.connect(host=host, port=port, user=user,
                                  password=password, dbname=db)
        except driver.Error as e:
            sys.exit(f'Error: could not connect to PostgreSQL at {host}:{port}: {e}')
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                return [tuple('' if v is None else str(v) for v in r)
                        for r in cur.fetchall()]
        except driver.Error as e:
            sys.exit(f'Error: postgres query failed: {e}')
        finally:
            conn.close()
    cmd = ['psql', '-X', '-q', '-v', 'ON_ERROR_STOP=1', '-h', host, '-p', str(port)]
    if user:
        cmd += ['-U', user]
    cmd += ['-d', db, '-c', f'COPY ({sql}) TO STDOUT']
    env = dict(os.environ)
    if password:
        env['PGPASSWORD'] = password  # keep the password off the argv
    env['PGCLIENTENCODING'] = 'UTF8'
    try:
        r = subprocess.run(cmd, capture_output=True, env=env)
    except FileNotFoundError:
        sys.exit('Error: neither psycopg/psycopg2 nor the psql CLI is available '
                 '(pip install "psycopg[binary]", or install a PostgreSQL client)')
    if r.returncode != 0:
        sys.exit(f'Error: postgres query failed: '
                 f"{r.stderr.decode('utf-8', errors='replace').strip()}")
    return [tuple(_unescape_copy_field(v) for v in line.split('\t'))
            for line in _cli_lines(r.stdout)]

def postgres_index_sql(schema):
    """Index query. The 6th column flags a PARTIAL index (`WHERE ...`,
    pg_index.indpred set): mysql_ir keeps it as the private `_partial` marker
    so a conditional unique index never promotes an FK to 1:1."""
    return (
        f"SELECT c.relname, i.relname, "
        f"CASE WHEN ix.indisunique THEN 0 ELSE 1 END, k.ord, "
        f"COALESCE(a.attname, pg_get_indexdef(ix.indexrelid, k.ord::int, true)), "
        f"CASE WHEN ix.indpred IS NOT NULL THEN 1 ELSE 0 END "
        f"FROM pg_index ix "
        f"JOIN pg_class c ON c.oid = ix.indrelid "
        f"JOIN pg_class i ON i.oid = ix.indexrelid "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"CROSS JOIN LATERAL unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ord) "
        f"LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum "
        f"AND k.attnum > 0 "
        f"WHERE n.nspname = '{schema}' AND c.relkind IN ('r', 'p') "
        f"AND NOT c.relispartition "
        f"AND k.ord <= COALESCE((to_jsonb(ix) ->> 'indnkeyatts')::int, ix.indnatts) "
        f"ORDER BY c.relname, i.relname, k.ord")

def parse_postgres(url):
    """Read the schema from a live PostgreSQL database and build the IR.

    Shapes pg_catalog query results into the exact information_schema row
    layout mysql_ir() consumes, so the (engine-agnostic) IR builder — PK
    detection, unique-index 1:1 promotion, index assembly — is shared, not
    duplicated. Notes vs. MySQL:
    - schema defaults to 'public'; override with ?schema=name in the URL
    - partitioned parents (relkind 'p') are included, their partitions and
      views are not — matching MySQL's BASE TABLE filter in spirit
    - identity/serial columns land in `extra` (like auto_increment), and a
      serial's noisy nextval(...) default is blanked for display parity
    """
    u = urlparse(url)
    db = _url_unquote(u.path.lstrip('/'))
    if not re.fullmatch(r'\w+', db or ''):
        sys.exit('Error: the postgres URL must include a database name, '
                 'e.g. postgres://readonly@127.0.0.1:5432/myapp_production')
    schema = 'public'
    for part in u.query.split('&'):
        if part.startswith('schema='):
            schema = part[len('schema='):]
    if not re.fullmatch(r'\w+', schema):
        sys.exit(f'Error: invalid schema name {schema!r} in the postgres URL')
    # No password in the URL and none set via PGPASSWORD: prompt (interactive
    # only, same as the MySQL path). An empty answer leaves PGPASSWORD unset
    # so libpq's own ~/.pgpass lookup still applies.
    if u.password is None and not os.environ.get('PGPASSWORD') and sys.stdin.isatty():
        pw = getpass.getpass(
            f"PostgreSQL password for {u.username or 'postgres'}@{u.hostname or '127.0.0.1'}: ")
        if pw:
            os.environ['PGPASSWORD'] = pw
    base = (f"FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            f"WHERE n.nspname = '{schema}' AND c.relkind IN ('r', 'p') "
            f"AND NOT c.relispartition")
    table_rows = postgres_query_rows(url,
        f"SELECT c.relname, COALESCE(obj_description(c.oid, 'pg_class'), '') "
        f"{base} ORDER BY c.relname")
    col_rows = postgres_query_rows(url,
        f"SELECT c.relname, a.attname, "
        f"format_type(a.atttypid, NULL), "
        f"format_type(a.atttypid, a.atttypmod), "
        f"CASE WHEN a.attnotnull THEN 'NO' ELSE 'YES' END, "
        f"CASE WHEN EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid "
        f"AND i.indisprimary AND a.attnum = ANY(i.indkey)) THEN 'PRI' ELSE '' END, "
        f"CASE WHEN pg_get_expr(ad.adbin, ad.adrelid) LIKE 'nextval(%' THEN '' "
        f"ELSE COALESCE(pg_get_expr(ad.adbin, ad.adrelid), '') END, "
        f"CASE WHEN a.attidentity <> '' THEN 'identity' "
        f"WHEN pg_get_expr(ad.adbin, ad.adrelid) LIKE 'nextval(%' THEN 'serial' "
        f"ELSE '' END, "
        f"COALESCE(col_description(c.oid, a.attnum), '') "
        f"FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum "
        f"WHERE n.nspname = '{schema}' AND c.relkind IN ('r', 'p') "
        f"AND NOT c.relispartition AND a.attnum > 0 AND NOT a.attisdropped "
        f"ORDER BY c.relname, a.attnum")
    fk_rows = postgres_query_rows(url,
        f"SELECT conrel.relname, a.attname, confrel.relname, con.conname, k.ord, ra.attname "
        f"FROM pg_constraint con "
        f"JOIN pg_class conrel ON conrel.oid = con.conrelid "
        f"JOIN pg_class confrel ON confrel.oid = con.confrelid "
        f"JOIN pg_namespace n ON n.oid = conrel.relnamespace "
        f"CROSS JOIN LATERAL unnest(con.conkey, con.confkey) "
        f"WITH ORDINALITY AS k(attnum, refattnum, ord) "
        f"JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum "
        f"JOIN pg_attribute ra ON ra.attrelid = con.confrelid AND ra.attnum = k.refattnum "
        f"WHERE con.contype = 'f' AND n.nspname = '{schema}' "
        f"ORDER BY conrel.relname, a.attname")
    index_rows = postgres_query_rows(url, postgres_index_sql(schema))
    return mysql_ir(table_rows, col_rows, fk_rows, index_rows)

@register_adapter
class PostgresAdapter(DBAdapter):
    """PostgreSQL, read from pg_catalog (psycopg/psycopg2, or the psql CLI as a
    dependency-free fallback)."""
    schemes = ('postgres', 'postgresql')
    name = 'postgres'
    label = 'PostgreSQL'

    def fetch(self, url):
        return parse_postgres(url)
# ---------------------------------------------------------------------------
# SQLite adapter (the sqlite3 stdlib module — always available, zero dependency)
# ---------------------------------------------------------------------------
def sqlite_path_from_url(url):
    """The database file path from a sqlite:// URL, SQLAlchemy-style:
    sqlite:///relative.db  -> 'relative.db'  (relative to the cwd)
    sqlite:////abs/path.db -> '/abs/path.db' (absolute)
    i.e. strip exactly one leading slash from the URL path."""
    p = urlparse(url).path
    return p[1:] if p.startswith('/') else p

def parse_sqlite(url):
    """Read the schema from a SQLite database file and build the IR.

    Uses only the sqlite3 stdlib module (no driver to install, no CLI
    fallback), opened read-only. Shapes PRAGMA results into the same
    information_schema-style rows mysql_ir() consumes, so PK detection,
    unique-index 1:1 promotion, and index assembly are shared with the other
    adapters. SQLite has no table/column comments, so those are empty; a
    column declared INTEGER PRIMARY KEY AUTOINCREMENT is marked in `extra`
    (like MySQL's auto_increment). Views and internal sqlite_* tables are
    excluded, matching the BASE TABLE spirit of the MySQL/Postgres adapters."""
    import sqlite3
    path = sqlite_path_from_url(url)
    if not path:
        sys.exit('Error: the sqlite URL must include a file path, '
                 'e.g. sqlite:///path/to/app.db')
    if not os.path.exists(path):
        sys.exit(f'Error: sqlite database file not found: {path}')
    try:
        conn = sqlite3.connect(f'{Path(path).resolve().as_uri()}?mode=ro', uri=True)
    except sqlite3.Error as e:
        sys.exit(f'Error: could not open sqlite database {path}: {e}')
    try:
        cur = conn.cursor()
        try:
            master = cur.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        except sqlite3.DatabaseError as e:
            # a non-SQLite / corrupt file is the most common failure here
            sys.exit(f'Error: {path} is not a readable SQLite database: {e}')
        table_rows = [(name, '') for name, _ in master]
        autoinc = {name: bool(sql) and 'AUTOINCREMENT' in sql.upper()
                   for name, sql in master}
        col_rows, fk_rows, index_rows = [], [], []
        for tname, _ in master:
            q = tname.replace('"', '""')  # identifier-quote for PRAGMA
            for cid, cname, ctype, notnull, dflt, pk in cur.execute(f'PRAGMA table_info("{q}")'):
                base = (ctype or '').split('(')[0].strip().lower()
                extra = 'autoincrement' if (pk and base == 'integer' and autoinc[tname]) else ''
                default = '' if dflt is None else str(dflt)
                if len(default) >= 2 and default[0] == "'" and default[-1] == "'":
                    default = default[1:-1]  # unquote a string-literal default
                # a PRIMARY KEY column is implicitly NOT NULL; SQLite's
                # table_info still reports notnull=0 for the INTEGER-PK rowid
                # alias, so force it for display parity with MySQL/Postgres
                col_rows.append((tname, cname, base, ctype or '',
                                 'NO' if (notnull or pk) else 'YES',
                                 'PRI' if pk else '', default, extra, ''))
            composite = {}
            for row in cur.execute(f'PRAGMA foreign_key_list("{q}")'):
                # (id, seq, referenced_table, from_col, to_col, on_update, ...)
                fk_rows.append((tname, row[3], row[2], row[0], row[1], row[4] or ''))
                composite.setdefault(row[0], []).append(row[3])
            for cols_ in composite.values():
                if len(cols_) > 1:  # same id, seq > 0: one multi-column FK
                    print(f"Warning: table {tname!r} has a composite foreign key "
                          f"({', '.join(cols_)}); it is shown as one edge per column; "
                          f"composite FKs are not yet supported", file=sys.stderr)
            # fetchall: index_info below reuses the cursor, which would end this loop
            for irow in cur.execute(f'PRAGMA index_list("{q}")').fetchall():
                iname, unique = irow[1], irow[2]
                partial = len(irow) > 4 and bool(irow[4])  # `partial` column (SQLite >= 3.8.9)
                iq = iname.replace('"', '""')
                for info in cur.execute(f'PRAGMA index_info("{iq}")'):
                    seqno, colname = info[0], info[2]
                    if colname is None:
                        continue  # expression index component — no column name
                    index_rows.append((tname, iname, 0 if unique else 1, seqno, colname,
                                       1 if partial else 0))
    finally:
        conn.close()
    return mysql_ir(table_rows, col_rows, fk_rows, index_rows)

@register_adapter
class SQLiteAdapter(DBAdapter):
    """SQLite, read from a database file via the sqlite3 stdlib module
    (always available — nothing to install). URL: sqlite:///path/to/app.db."""
    schemes = ('sqlite',)
    name = 'sqlite'
    label = 'SQLite'

    def fetch(self, url):
        return parse_sqlite(url)
# ---------------------------------------------------------------------------
# Layered IR merge — Phase A (identity merge) + Phase B (reconcile_db_fks)
# REFACTOR_PLAN.md §7 (field rules), §8 (association identity), §9 (provenance).
#
# The pipeline builds ProviderResult layers (db / framework / config) and folds
# them with merge_ir, whose Phase B reconcile_db_fks subsumes the old
# per-table dedupe pass.
# ---------------------------------------------------------------------------
# Field authority as a numeric rank: among the layers that PROVIDE a field
# (key present — §4: an absent key never participates), pick the value
# maximizing (rank, spec_order); spec_order is the index in `layers`, so a
# later layer wins ties (e.g. multiple frameworks -> last one wins).
# DB is the physical truth; a static rails.schema parse sits below a live DB
# read but above framework code (a schema.rb dump is closer to the real
# database than an association declaration is). Framework code owns logical
# names, so schema.rb ranks below it there but still above the DB (an
# association's declared name beats a machine-derived one, which in turn beats
# a raw DB-FK-derived name).
#
# 'sketch' (backlog P5, DESIGN_ROADMAP.md's D-2) is a Mermaid erDiagram input
# file: the LOWEST rank in BOTH tables, below even framework code — a
# Mermaid column's `type` is free-text a human jotted down while sketching,
# never a real/precise type the way a live DB, a schema.rb dump, OR even
# framework code's own column parsing (Prisma/Django) is, so it must never
# win a physical/logical tie against any of them. It still outranks nothing
# below it because nothing is: an absent 'sketch' entry would make
# `_PHYSICAL_RANK[kind]`/`_LOGICAL_RANK[kind]` raise a KeyError the moment a
# sketch layer contributes a column/pk/index/comment, so it must be present
# in both tables even though its value (0) never wins anything.
_PHYSICAL_RANK = {'config': 4, 'db': 3, 'schema': 2, 'framework': 1, 'sketch': 0}
_LOGICAL_RANK = {'config': 4, 'framework': 3, 'schema': 2, 'db': 1, 'sketch': 0}
# Column attributes split by authority kind (§7.2). Everything not physical
# (i.e. `comment`) is logical.
_PHYSICAL_COL_ATTRS = ('type', 'sql_type', 'nullable', 'primary', 'default', 'extra')
# Deterministic column-attribute emit order (str-set iteration is hash-seed
# dependent, so never iterate a set for output order).
_COL_ATTR_ORDER = ('type', 'sql_type', 'nullable', 'primary', 'default', 'extra', 'comment')
# Representative-provenance precedence (§9.1): manual > declared > db_fk >
# schema_fk > inferred — a live DB FK is more authoritative than the same edge
# parsed statically out of schema.rb.
_PROV_PRECEDENCE = {'manual': 4, 'declared': 3, 'db_fk': 2, 'schema_fk': 1, 'inferred': 0}

def _pick_by_authority(contribs):
    """contribs: list of (rank, spec_order, value). Return the value with the
    greatest (rank, spec_order)."""
    return max(contribs, key=lambda c: (c[0], c[1]))[2]

def _pick_by_authority_warned(contribs, label):
    """Like _pick_by_authority, but warn when two SAME-rank layers disagree on
    the value — a silent last-wins among equals (§7/§10). The archetype is two
    --models frameworks (both kind='framework', so equal physical/logical rank)
    that each define `t.col` with a different type: the later one wins by spec
    order, and without this the override is invisible. A lower-rank contributor
    losing to a higher one is the authority ladder working as designed and never
    warns. `label` is a human field id like `table.column.type`."""
    winner = _pick_by_authority(contribs)
    top = max(c[0] for c in contribs)
    if any(c[0] == top and c[2] != winner for c in contribs):
        print(f"Warning: {label} has conflicting values from same-priority "
              f"sources; using {winner!r}", file=sys.stderr)
    return winner

def _assoc_role(a):
    """Identity role for an association (§8.1). owner_fk holds the FK column;
    collection is has_many/habtm without an FK; inverse_one is has_one without
    an FK. A rare belongs_to/other lacking an FK gets its own name-keyed role
    so it's never wrongly merged with a real owner_fk."""
    if a.get('foreign_key'):
        return 'owner_fk'
    if a.get('type') in ('has_many', 'has_and_belongs_to_many'):
        return 'collection'
    if a.get('type') == 'has_one':
        return 'inverse_one'
    return 'named'

def association_key(source_table, a):
    """Stable identity tuple (§8.1). `name` is part of the identity for EVERY
    role, owner_fk included: the Rails alias pattern (`belongs_to :user` AND
    `belongs_to :author`, both on `user_id`) is two distinct associations that
    must stay separate. A name-blind owner_fk identity would over-merge them.
    The DB-FK-vs-code-name case is handled without it: a DB FK's name is the
    machine-derived column stem (`user_id`->`user`), so a conventional
    `belongs_to :user` matches and merges in Phase A, while a renamed
    `belongs_to :author` stays separate and Phase B reconcile_db_fks drops the
    now-covered DB FK — no double edge either way. A single-column FK is
    normalized to a frozenset, leaving room for future composite FKs (§4.2).
    Reads with .get() so a config DropOperation (which may omit name/type)
    gets an identity by the same rule — see _config_assoc_identity."""
    fk = frozenset([a['foreign_key']]) if a.get('foreign_key') else frozenset()
    key = [source_table, a.get('target'), fk, _assoc_role(a), a.get('name')]
    if a.get('through'):
        key.append(('through', a['through']))
    if a.get('polymorphic'):
        key.append(('polymorphic', True))
    return tuple(key)

def _merge_column(tname, name, contribs):
    """contribs: list of (kind, spec_order, column_dict) for one column name,
    in layer order. Physical attrs resolve Config>DB>Framework, `comment`
    resolves Config>Framework>DB, present-only (§7.2). A same-rank disagreement
    (e.g. two frameworks giving a different `type`) is warned per attribute."""
    out = {'name': name}
    present = set()
    for _, _, c in contribs:
        present |= set(c)
    present.discard('name')
    present.discard('drop')  # config op marker, never a data attribute
    ordered = [k for k in _COL_ATTR_ORDER if k in present]
    ordered += sorted(present - set(_COL_ATTR_ORDER))
    for attr in ordered:
        rank_map = _PHYSICAL_RANK if attr in _PHYSICAL_COL_ATTRS else _LOGICAL_RANK
        cc = [(rank_map[kind], order, c[attr]) for kind, order, c in contribs if attr in c]
        if cc:
            out[attr] = _pick_by_authority_warned(cc, f'{tname}.{name}.{attr}')
    return out

def _assoc_content_differs(a, b):
    """Do two same-identity associations differ in merge-visible content
    (cardinality / target / through / polymorphic)? A name difference is
    expected (declared vs machine-derived) and never counts. Shared by the
    config-override (§8.6) and framework-vs-framework (§10) override warnings."""
    return (a['type'] != b['type'] or a['target'] != b['target']
            or a.get('through') != b.get('through')
            or bool(a.get('polymorphic')) != bool(b.get('polymorphic')))

def _merge_association_group(members, layer_sources):
    """members: list of (spec_order, kind, assoc_dict), same identity, in layer
    order. `layer_sources[spec_order]` is the contributing layer's {kind,
    provider}. Merge into one association per §8.4 + §9. The merged association
    carries a structured `provenance` (representative string) + `sources` (the
    deduplicated union of contributing layers) and NOT the legacy db_fk/manual/
    inferred booleans — those are re-derived only at the serialize boundary."""
    ms = sorted(members, key=lambda m: m[0])
    role = _assoc_role(ms[0][2])
    out = {}
    # cardinality: never lose a 1:1 — an owner_fk group with any has_one is
    # has_one (§8.4); otherwise later layer's type wins.
    types = [a['type'] for _, _, a in ms]
    out['type'] = 'has_one' if (role == 'owner_fk' and 'has_one' in types) else ms[-1][2]['type']
    # name: logical authority (declared/config name beats a DB-derived one)
    out['name'] = _pick_by_authority(
        [(_LOGICAL_RANK[kind], order, a['name']) for order, kind, a in ms])
    out['target'] = ms[-1][2]['target']  # constant within an identity group
    for _, _, a in ms:
        if a.get('foreign_key'):
            out['foreign_key'] = a['foreign_key']
            break
    thr = [(order, a['through']) for order, _, a in ms if a.get('through')]
    if thr:
        out['through'] = max(thr, key=lambda x: x[0])[1]
    if any(a.get('polymorphic') for _, _, a in ms):
        out['polymorphic'] = True
    # §8.6 (P0-3): a config association overrides a same-identity db/framework
    # one. Warn when it overrides *differing* content — a different cardinality,
    # target, through, or polymorphic flag — so a silent semantic change is
    # visible. A name difference is expected (declared vs machine-derived) and
    # never warned. Identical content merges quietly.
    cfg = [a for _, kind, a in ms if kind == 'config']
    if cfg:
        c = cfg[-1]
        for _, kind, a in ms:
            if kind == 'config':
                continue
            if _assoc_content_differs(a, c):
                print(f"Warning: config association {c.get('name')!r} (on {c['target']!r}) "
                      f"overrides a differing {kind} association", file=sys.stderr)
                break
    # §10 (multiple --models): a later framework layer overriding an earlier
    # framework layer's same-identity association with differing content is a
    # multi-framework conflict the user should see. `ms` is already layer-order
    # sorted, so the last framework member is the winner.
    fw_members = [a for _, kind, a in ms if kind == 'framework']
    if len(fw_members) >= 2:
        winner = fw_members[-1]
        if any(_assoc_content_differs(a, winner) for a in fw_members[:-1]):
            print(f"Warning: framework association {winner.get('name')!r} (on "
                  f"{winner['target']!r}) overrides a differing earlier framework "
                  f"association", file=sys.stderr)
    # provenance (§9.1): representative string by precedence (manual > declared
    # > db_fk > inferred). A config-layer association is manual by definition
    # (§9.1) even if its fragment carries no flag; otherwise read the member's
    # own legacy flags. Stored structured on the merged IR — converted back to a
    # legacy boolean only by serialize_for_viewer (§9.3).
    def member_prov(kind, a):
        return 'manual' if kind == 'config' else provenance_of(a)
    out['provenance'] = max((member_prov(kind, a) for _, kind, a in ms),
                            key=lambda p: _PROV_PRECEDENCE[p])
    # sources (§9.1): the deduplicated union of the {kind, provider} of every
    # layer that contributed to this identity, deterministically ordered. A DB
    # FK also declared in Rails ends up with both {db,mysql} and {framework,
    # rails}.
    seen_src, src = set(), []
    for order, _, _ in ms:
        s = layer_sources[order]
        key = (s['kind'], s['provider'])
        if key not in seen_src:
            seen_src.add(key)
            src.append({'kind': s['kind'], 'provider': s['provider']})
    out['sources'] = sorted(src, key=lambda s: (s['kind'], s['provider']))
    return out

def _config_assoc_drop_matches(drop, ident):
    """Does a config association DropOperation match a merged association's
    identity tuple (§4.3/§6.2)? Role + target must match. An owner_fk drop
    matches by (target, foreign_key) and — since the identity now includes
    `name` (6b) — drops EVERY owner_fk association on that column/target when
    no `name` is given (so a wrong FK edge can be removed without naming it),
    or additionally filters by `name` when one is given. A collection/inverse
    drop matches by (type-role, target, name). If the drop pins through/
    polymorphic, those must match too."""
    target, fk, role, name = ident[1], ident[2], ident[3], ident[4]
    if role != _assoc_role(drop) or target != drop.get('target'):
        return False
    extras = dict(ident[5:])
    if drop.get('through') and drop['through'] != extras.get('through'):
        return False
    if drop.get('polymorphic') and not extras.get('polymorphic'):
        return False
    if role == 'owner_fk':
        d_fk = frozenset([drop['foreign_key']]) if drop.get('foreign_key') else frozenset()
        if fk != d_fk:
            return False
        return drop.get('name') is None or drop['name'] == name
    return drop.get('name') == name

def _merge_table(tname, contribs, layer_sources):
    """contribs: list of (kind, spec_order, fragment) for one table, in layer
    order. `layer_sources[spec_order]` is that layer's {kind, provider} source,
    threaded through to the association merge for `sources` (§9.1). Build the
    merged table (columns/indexes/primary_key/comment/associations). Derived
    fields (fk_columns, schema_missing, primary_key normalization) are applied
    later, after Phase B.

    Config-only operation markers (§6.2), present ONLY on config-kind fragments:
      - `columns_mode|indexes_mode|associations_mode: "replace"` (table-scope):
        discard lower-layer (db/framework) contributions for that field before
        applying the config list. Default "merge" = additive/override (today's
        behavior). replace precedes per-item drop (nothing lower to drop).
      - per-item `drop: true`: remove the matching column (by name) / index (by
        name) / association (by identity, see _config_assoc_drop_matches).
    Within a config fragment, a field's list is processed in document order;
    drop entries remove matching lower-layer items, non-drop entries add/override.
    A drop never removes a member contributed by the config layer itself, so a
    config fragment may drop a lower-layer association and re-add its own on the
    same column/target (even under the same name). All op markers are stripped from the output — the final IR carries data only.
    A drop that matches nothing is a silent no-op here; the hard error for an
    absent drop target is semantic validation, added in Step 7b (§6.4②)."""
    def replace(mode_key):
        return any(f.get(mode_key) == 'replace' for k, _, f in contribs if k == 'config')

    merged = {}
    # ── columns: keyed by name, first-seen order across layers (§7.2) ──
    col_replace = replace('columns_mode')
    col_order, col_seen, col_contribs, col_drops = [], set(), {}, set()
    for kind, order, frag in contribs:
        for c in frag.get('columns', []):
            if kind == 'config' and c.get('drop') is True:
                col_drops.add(c['name'])
                continue
            if col_replace and kind != 'config':
                continue  # replace discards lower-layer columns
            nm = c['name']
            if nm not in col_seen:
                col_seen.add(nm)
                col_order.append(nm)
            col_contribs.setdefault(nm, []).append((kind, order, c))
    merged['columns'] = [_merge_column(tname, nm, col_contribs[nm])
                         for nm in col_order if nm not in col_drops]
    # ── primary_key: physical authority, present-only (§7.3) ──
    pk = [(_PHYSICAL_RANK[kind], order, frag['primary_key'])
          for kind, order, frag in contribs if 'primary_key' in frag]
    merged['primary_key'] = (_pick_by_authority_warned(pk, f'{tname}.primary_key')
                             if pk else None)
    # ── indexes: keyed by name (unnamed -> tuple(columns), NOT unique — §7.4);
    #    whole-index physical authority; union across keys ──
    ix_replace = replace('indexes_mode')
    ix_order, ix_seen, ix_contribs, ix_drops = [], set(), {}, set()
    for kind, order, frag in contribs:
        for ix in frag.get('indexes', []):
            if kind == 'config' and ix.get('drop') is True:
                ix_drops.add(ix['name'])  # index drop is always by name (§7.4)
                continue
            if ix_replace and kind != 'config':
                continue
            k = ix['name'] if ix.get('name') else tuple(ix.get('columns', []))
            if k not in ix_seen:
                ix_seen.add(k)
                ix_order.append(k)
            ix_contribs.setdefault(k, []).append((_PHYSICAL_RANK[kind], order, ix))
    merged['indexes'] = []
    for k in ix_order:
        if k in ix_drops:
            continue
        label = f'{tname} index {k if isinstance(k, str) else "(" + ", ".join(k) + ")"}'
        ix = copy.deepcopy(_pick_by_authority_warned(ix_contribs[k], label))
        ix.pop('drop', None)  # strip any op marker
        merged['indexes'].append(ix)
    # ── comment: logical authority, present-only; null/"" = delete (§7.5) ──
    cm = [(_LOGICAL_RANK[kind], order, frag['comment'])
          for kind, order, frag in contribs if 'comment' in frag]
    if cm:
        val = _pick_by_authority_warned(cm, f'{tname}.comment')
        if val:  # a non-empty string; null/"" resolves to "no comment"
            merged['comment'] = val
    # ── associations: Phase A identity merge (§7.6/§8) ──
    a_replace = replace('associations_mode')
    # Drops apply only to members from LOWER (non-config) layers: a config
    # fragment that drops an identity and re-adds a (differently named, or same
    # named) association on the same column keeps its own re-add. Collect every
    # config drop first, then skip matching non-config members while grouping.
    a_drops = [a for kind, _, frag in contribs if kind == 'config'
               for a in frag.get('associations', []) if a.get('drop') is True]
    a_order, a_groups = [], {}
    for kind, order, frag in contribs:
        for a in frag.get('associations', []):
            if kind == 'config' and a.get('drop') is True:
                continue
            if a_replace and kind != 'config':
                continue
            ident = association_key(tname, a)
            if kind != 'config' and any(_config_assoc_drop_matches(d, ident) for d in a_drops):
                continue
            if ident not in a_groups:
                a_groups[ident] = []
                a_order.append(ident)
            a_groups[ident].append((order, kind, a))
    merged['associations'] = [_merge_association_group(a_groups[i], layer_sources)
                              for i in a_order]
    return merged

def _normalize_primary_key(tname, t, warn=True, authoritative=False):
    """§7.3: primary_key is authoritative — ensure every column it names carries
    primary=True (a PK column whose primary flag a lower layer didn't set is
    corrected up). By default columns are NOT flipped to False, so a composite PK
    whose columns were all flagged by the DB (primary_key stores only the first)
    keeps every member primary. A PK naming an absent column is a warning, not
    fatal.

    `authoritative=True` (a config layer supplied primary_key, so it is COMPLETE)
    additionally RESETS every non-PK column's primary flag to False — and clears
    ALL primary flags when the config primary_key is null. This is what makes
    `primary_key: null` (or a config PK narrower than the DB's) take full effect
    instead of leaving stale DB primary flags behind.

    `warn=False` suppresses the missing-column warning for a config-declared
    primary_key: validate_config_references issues an authoritative hard error
    for it, so the non-fatal warning would be a redundant second message."""
    pk = t.get('primary_key')
    pk_names = [] if pk is None else ([pk] if isinstance(pk, str) else list(pk))
    names = {c['name'] for c in t['columns']}
    for c in t['columns']:
        if c['name'] in pk_names:
            c['primary'] = True
        elif authoritative:
            c['primary'] = False
    missing = [n for n in pk_names if n not in names]
    if missing and warn:
        print(f"Warning: table {tname!r} primary_key names column(s) not present: "
              f"{', '.join(missing)}", file=sys.stderr)
    # Single normalization point for the contract "every PK column has
    # primary: true; primary_key is a str for one column, an ordered list for a
    # composite key, None for none": re-derive primary_key from the (now
    # corrected) column flags. Names already in pk_names keep their declared
    # order; flagged columns it didn't list follow in column order. With no
    # flagged column at all (a sparse table, or a PK naming only absent
    # columns) the declared value is left alone so the warning above stays true.
    flagged = [c['name'] for c in t['columns'] if c.get('primary')]
    if flagged:
        ordered = [n for n in pk_names if n in flagged]
        ordered += [n for n in flagged if n not in ordered]
        t['primary_key'] = ordered[0] if len(ordered) == 1 else ordered
    elif not pk_names:
        t['primary_key'] = None

def merge_ir(layers, quiet=False):
    """Merge an ordered list of ProviderResults (low→high spec priority — the
    usual order is [db?, framework_1?, ..., config?]) into one IR dict per §7-§9.
    Pure: inputs are deep-copied, never mutated.

    Steps: union tables (first-seen order) → apply config table `drop` → per-
    field authority merge with config `drop`/`*_mode: replace` ops (Phase A,
    incl. association identity merge) → Phase B reconcile_db_fks → derive
    primary_key normalization, fk_columns (§7.7), and schema_missing (§7.8).

    Config operation markers (table `drop`, per-item `drop`, `*_mode: replace`)
    are honored here and stripped from the output IR (they're operations, not
    data). They are only produced on config-kind layers; the current pipeline's
    config layer (relations → associations) carries none, so this is inert for
    it. `config.tables` is wired into main in Step 7b; semantic validation of
    drop targets etc. (§6.4②) also lands there.

    quiet=True discards the merge's stderr warnings. The pipeline merges the
    SAME lower layers up to three times (a base for config-drop validation, a
    base for relations, then the final result); only the final merge should
    report conflicts, or each warning is printed once per pass."""
    if quiet:
        with contextlib.redirect_stderr(io.StringIO()):
            return merge_ir(layers)
    prepared = [(pr['source']['kind'], copy.deepcopy(pr['tables'])) for pr in layers]
    # per-layer source ({kind, provider}), indexed by spec order — threaded into
    # the association merge so each merged association can record the union of
    # the layers that contributed to it (§9.1 `sources`).
    layer_sources = [pr['source'] for pr in layers]
    order, seen = [], set()
    for _, tbls in prepared:
        for tname in tbls:
            if tname not in seen:
                seen.add(tname)
                order.append(tname)
    # Tables whose primary_key is contributed by a config layer (the KEY is
    # present, even if its value is null). config has the highest physical-field
    # rank, so a config primary_key always wins and is authoritative/COMPLETE:
    # _normalize_primary_key resets non-PK primary flags for these (§7.3, P1-c).
    # It also suppresses the non-fatal missing-column warning (validate_config_
    # references raises an authoritative hard error instead). Non-config PK
    # mismatches still warn and never reset flags (composite-PK safe).
    config_pk_tables = {tname for kind, tbls in prepared if kind == 'config'
                        for tname, frag in tbls.items()
                        if isinstance(frag, dict) and 'primary_key' in frag}
    result = {}
    for tname in order:
        contribs = [(kind, spec, tbls[tname])
                    for spec, (kind, tbls) in enumerate(prepared) if tname in tbls]
        # config table drop (§6.2): `tables: { t: { drop: true } }` removes the
        # table from the result (a no-op if nothing lower provided it).
        if any(kind == 'config' and frag.get('drop') is True for kind, _, frag in contribs):
            continue
        result[tname] = _merge_table(tname, contribs, layer_sources)
    # Phase B: edge-level DB-FK reconciliation (§8.5), same as the legacy path.
    reconcile_db_fks(result)
    # Derived values (§7.3/§7.7/§7.8) — computed, never read from input.
    for tname, t in result.items():
        # Normalize columns to the shape the HTML/Excel consumers expect always
        # present (mysql_ir and the Prisma/Django parsers already set these on
        # every column; a config-only column may omit them). Inert for db/
        # framework columns — pure setdefault, so no existing output changes.
        for c in t['columns']:
            c.setdefault('type', '')
            c.setdefault('nullable', False)
            c.setdefault('primary', False)
        # Normalize indexes to always carry `unique` (mysql_ir/parsers already
        # do; a config index may omit it — Step-3 accepts it as optional). This
        # keeps every downstream ix['unique'] read (_unique_single_col, Excel,
        # HTML) safe. Inert for db/framework indexes, so demo stays byte-equal.
        for ix in t.get('indexes', []):
            ix.setdefault('unique', False)
        authoritative_pk = tname in config_pk_tables
        _normalize_primary_key(tname, t, warn=not authoritative_pk,
                               authoritative=authoritative_pk)
        t['fk_columns'] = sorted({a['foreign_key'] for a in t['associations']
                                  if a.get('foreign_key')})
        if len(t['columns']) == 0:
            t['schema_missing'] = True
    return result

def _conventional_fk_for(col, target):
    """Is `col` the conventional FK column pointing at table `target`
    (`<singular(target)>_id`)? Same stem->table resolution as
    infer_fk_associations: the pluralized stem, or the stem as-is."""
    if not col or not col.endswith('_id'):
        return False
    stem = col[:-3]
    return pluralize(stem) == target or stem == target

def reconcile_db_fks(tables):
    """Phase B (§8.5) — edge-level DB/schema-FK reconciliation: an explicit
    (non-db_fk, non-schema_fk, non-inferred) association covering an
    undirected {source, target} pair drops the matching DB/schema FK for that
    pair; a dropped has_one DB/schema FK upgrades a lone covering belongs_to to
    has_one in place. belongs_to alone doesn't assert cardinality in Rails, so
    dropping a 1:1 DB/schema FK outright would silently discard its 1:1 signal.

    What "covering" means depends on whether the explicit side names a column:
      * WITH a foreign_key, it covers only the machine FK on that same column.
      * WITHOUT a foreign_key (a bare `has_many :posts`), the explicit side
        cannot say which FK it describes, so it covers (1) the pair's only
        machine FK if there is exactly one; (2) when the pair has two or more,
        only the one whose column is the conventional `<singular(referenced
        table)>_id` (posts.user_id for users<->posts); (3) otherwise nothing —
        guessing would silently discard a real edge (e.g. posts.editor_id).
    A 'schema_fk' association (rails.schema's static parse of a foreign-key
    definition) is treated exactly like 'db_fk' here — same covered-by-
    explicit drop, same has_one upgrade — since it is the same kind of
    machine-derived, un-named edge; only its representative-provenance rank
    (§9.1, below db_fk) tells them apart at the field-authority level. Mutates
    `tables` in place and returns the number of DB/schema FKs removed."""
    explicit_by_pair = {}
    machine_count = {}
    for name, t in tables.items():
        for a in t['associations']:
            pair = frozenset((name, a['target']))
            if _assoc_provenance(a) in ('declared', 'manual'):
                explicit_by_pair.setdefault(pair, []).append((name, a))
            elif _assoc_provenance(a) in ('db_fk', 'schema_fk'):
                machine_count[pair] = machine_count.get(pair, 0) + 1

    def covers(ea, name, a):
        if ea.get('foreign_key'):
            return ea['foreign_key'] == a.get('foreign_key')
        pair = frozenset((name, a['target']))
        return (machine_count.get(pair, 0) == 1
                or _conventional_fk_for(a.get('foreign_key'), a['target']))

    removed = 0
    for name, t in tables.items():
        kept = []
        for a in t['associations']:
            if _assoc_provenance(a) in ('db_fk', 'schema_fk'):
                candidates = explicit_by_pair.get(frozenset((name, a['target'])), [])
                covering = [(n, ea) for n, ea in candidates if covers(ea, name, a)]
                if covering:
                    has_cardinality = any(ea['type'] in ('has_one', 'has_many') for _, ea in covering)
                    if a['type'] == 'has_one' and not has_cardinality:
                        for other_name, ea in covering:
                            if other_name == name and ea['type'] == 'belongs_to':
                                ea['type'] = 'has_one'
                    removed += 1
                    continue
            kept.append(a)
        t['associations'] = kept
    return removed

# ---------------------------------------------------------------------------
# Pluralizer / inflector
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Framework overlays — the Framework layer's pluggable "code -> IR" surface.
#
# A FrameworkOverlay reads association (and, for Prisma/Django, column)
# semantics out of application code and returns a ProviderResult that merge_ir
# folds over the DB layer. The built-in overlays (Rails, Prisma, Django) live in
# the sibling frameworks/*.py fragments — one per framework — and each
# @register_overlay's its class. Adding one is "drop a frameworks/<name>.py that
# subclasses FrameworkOverlay and registers itself"; the build picks the folder
# up automatically, and a --adapter plugin can register the very same way at run
# time (register_overlay is exported alongside register_adapter).
#
# This base file also holds the machinery the overlays share: the inflector
# (pluralize / to_snake / class_to_table, used by Rails and by FK inference) and
# the post-merge *_id FK inference pass. Those stay module-level free functions
# because the test suite calls them by name.
# ---------------------------------------------------------------------------
import abc
import re
import sys


IRREGULAR = {
    'person':'people','child':'children','mouse':'mice','datum':'data',
    'medium':'media','analysis':'analyses','criterion':'criteria',
    'tooth':'teeth','foot':'feet','goose':'geese','ox':'oxen',
    'leaf':'leaves','life':'lives','knife':'knives','wife':'wives',
}

def pluralize(word):
    if not word: return word
    if word in IRREGULAR: return IRREGULAR[word]
    if re.search(r'[^aeiou]y$', word): return word[:-1] + 'ies'
    if re.search(r'(s|x|z|ch|sh)$', word): return word + 'es'
    return word + 's'

def to_snake(name):
    s = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1_\2', name)
    return re.sub(r'([a-z\d])([A-Z])', r'\1_\2', s).lower()

def class_to_table(name):
    return pluralize(to_snake(name.split('::')[-1]))

# ---------------------------------------------------------------------------
# Overlay base class + registry
# ---------------------------------------------------------------------------
FRAMEWORK_OVERLAYS = []   # registered FrameworkOverlay subclasses (see priority)


def register_overlay(cls):
    """Class decorator: register a FrameworkOverlay subclass. Returns the class
    unchanged. Detection consults overlays in `priority` order (see
    framework_overlay_for), so registration/concat order does not matter. A
    later registration with the same `name` replaces the earlier class, matching
    DB adapter plugin overrides and making plugin reload deterministic."""
    if not isinstance(cls, type) or not issubclass(cls, FrameworkOverlay):
        raise TypeError('register_overlay requires a FrameworkOverlay subclass')
    if getattr(cls, '__abstractmethods__', None):
        raise TypeError(f'{cls.__name__} must implement detect(root) and build(root, table_map)')
    if not isinstance(cls.name, str) or not re.fullmatch(r'[a-z][a-z0-9_-]*', cls.name):
        raise ValueError(f'{cls.__name__}.name must be a lower-case source identifier')
    if not isinstance(cls.priority, int):
        raise ValueError(f'{cls.__name__}.priority must be an integer')
    if not isinstance(cls.expects, str) or not cls.expects.strip():
        raise ValueError(f'{cls.__name__}.expects must describe accepted input')
    FRAMEWORK_OVERLAYS[:] = [existing for existing in FRAMEWORK_OVERLAYS
                             if existing.name != cls.name]
    FRAMEWORK_OVERLAYS.append(cls)
    return cls


class FrameworkOverlay(abc.ABC):
    """Abstract base for a framework overlay: recognise an application-code
    project and parse its schema/associations into a ProviderResult.

    To add another framework, subclass this and:
      * set `name` to the short provider id recorded in the IR's Source (§5),
        e.g. 'sequelize';
      * set `priority` if detection ordering matters (lower runs first; the
        first overlay whose detect() is true wins);
      * set `expects` to a short human description of the input layout the
        overlay parses — it is quoted in the "found nothing to parse" error
        a typed `sources[].type` run raises when build() returns no tables;
      * implement detect(root) -> bool over a --models path (a directory, or a
        single schema file);
      * implement build(root, table_map) -> ProviderResult (table_map is the
        Rails table override map; ignore it if not applicable);
      * decorate the class with @register_overlay.

    Untyped ``--models`` calls ``detect`` on every overlay in priority order,
    then calls the winner's ``build``. Typed ``<name>.models`` skips detection
    and calls ``build`` directly. ``build`` must return exactly::

        make_provider_result('framework', self.name, tables,
                             location=str(root), warnings=[])

    ``tables`` is sparse IR: association-only overlays may return
    ``{'users': {'associations': [...]}}`` without columns/indexes/primary_key.
    Results are checked by ``validate_provider_result`` before merge; see that
    function and ``validate_tables_ir`` for the executable output contract.
    Warnings are human-readable strings without a leading ``Warning:``.
    """
    name = ''
    priority = 100
    expects = ''  # human description of the expected input layout (see above)

    @abc.abstractmethod
    def detect(self, root):
        """True if `root` (a --models path) is a project this overlay handles.

        Two legitimate detection strategies exist among the built-in overlays
        (Fable design note, F1/F2): **marker-based** (Rails/Django/Prisma/
        Laravel — a decisive, root-level artifact like `manage.py`/
        `schema.prisma`/an `artisan`-style Eloquent base class exists, so a
        SHALLOW, root-only check is correct; going recursive here would only
        add false-positive risk from an unrelated nested project) vs.
        **content-based** (SQLAlchemy — no marker file or fixed layout exists;
        the models themselves, wherever they live in the tree, are the only
        evidence). A content-based overlay's `detect()` MUST recurse exactly
        as deep as its own `build()` does — a shallow content-based `detect()`
        would create the opposite bug, silently reporting "not detected" for
        a project `build()` could actually parse. When adding a new overlay,
        classify it as one or the other first; that decision determines
        whether `detect()` should recurse, not the other way around."""
        raise NotImplementedError

    @abc.abstractmethod
    def build(self, root, table_map):
        """Return a framework ProviderResult for `root`."""
        raise NotImplementedError


def framework_overlay_for(root):
    """The first registered overlay (in priority order) that recognises `root`,
    or None. Instantiating each is cheap — they hold no state."""
    for cls in sorted(FRAMEWORK_OVERLAYS, key=lambda c: (c.priority, c.name)):
        overlay = cls()
        if overlay.detect(root):
            return overlay
    return None

def framework_overlays_matching(root):
    """Every registered overlay (in priority order) that recognises `root`, not
    just the first. Used only to report ambiguity when an untyped --models/
    config `models` path matches more than one framework (sources.py); the
    winner is always overlays_matching(root)[0], i.e. framework_overlay_for's
    pick — this function changes nothing about detection, only what gets
    reported about it."""
    return [cls for cls in sorted(FRAMEWORK_OVERLAYS, key=lambda c: (c.priority, c.name))
            if cls().detect(root)]

def detect_code_source(root):
    """Classify a --models path: the `name` of the overlay that recognises it
    (a Rails app/models dir, a Prisma schema, or a Django project), or None."""
    overlay = framework_overlay_for(root)
    return overlay.name if overlay else None

def framework_provider(mroot, table_map=None):
    """Framework ProviderResult (§5). Finds the overlay that recognises the
    --models path and delegates to its build(), which resolves the concrete
    input (the Rails app/models dir, the schema.prisma file, or the Django
    root) and parses it."""
    overlay = framework_overlay_for(mroot)
    if overlay is None:
        expected = ', '.join(f'{cls.name}.models' for cls in sorted(
            FRAMEWORK_OVERLAYS, key=lambda c: (c.priority, c.name)))
        sys.exit(f'Error: could not detect the code kind at {mroot} '
                 f'(registered model types: {expected or "none"})')
    result = overlay.build(mroot, table_map)
    try:
        return validate_provider_result(
            result, f'framework overlay {overlay.name!r}',
            expected_kind='framework', expected_provider=overlay.name)
    except ValueError as e:
        sys.exit(f'Error: invalid output from framework overlay {overlay.name!r}: {e}')

# ---------------------------------------------------------------------------
# FK column inference — guess relations from `xxx_id` columns (IR post-pass)
# ---------------------------------------------------------------------------
def infer_fk_associations(tables):
    """Infer edges from FK-looking column names even when no association is
    declared. Pairs already related in either direction are skipped. Marked with
    provenance 'inferred' and an empty `sources` (no provider layer contributed
    it — it is a post-merge heuristic derived from *_id column names, not a
    merge of source layers). Tries the pluralized table name first (Rails
    convention) and falls back to the singular stem as-is (common with
    Prisma/other schemas that don't pluralize table names) — whichever
    actually exists. A column alone under a single-column unique index is
    inferred as has_one (1:1) instead of belongs_to (default many:1), same
    signal the real-DB-FK path uses."""
    added = 0
    incoming = {}  # table -> set(tables that reference it)
    for name, t in tables.items():
        for a in t['associations']:
            incoming.setdefault(a['target'], set()).add(name)
    for name, t in tables.items():
        outgoing = {a['target'] for a in t['associations']}
        for c in t['columns']:
            cn = c['name']
            if not cn.endswith('_id') or c.get('primary'):
                continue
            stem = cn[:-3]
            plural = pluralize(stem)
            target = plural if plural in tables else stem if stem in tables else None
            if (target is None or target == name
                    or target in outgoing              # we already reference it
                    or target in incoming.get(name, ())):  # it already references us
                continue
            assoc_type = 'has_one' if _unique_single_col(t, cn) else 'belongs_to'
            t['associations'].append({'type': assoc_type, 'name': stem,
                                      'target': target, 'foreign_key': cn,
                                      'provenance': 'inferred', 'sources': []})
            outgoing.add(target)
            added += 1
    return added


def _split_top_level(s):
    """Split `s` on commas at bracket/paren/brace depth 0 and outside quotes —
    shared by call-argument lists, `[...]` arrays, and `{...}` hashes."""
    parts, depth, cur, quote, i, n = [], 0, [], None, 0, len(s)
    while i < n:
        c = s[i]
        if quote:
            cur.append(c)
            if c == '\\' and i + 1 < n:
                cur.append(s[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in '\'"':
            quote = c
            cur.append(c)
            i += 1
            continue
        if c in '([{':
            depth += 1
            cur.append(c)
            i += 1
            continue
        if c in ')]}':
            depth -= 1
            cur.append(c)
            i += 1
            continue
        if c == ',' and depth == 0:
            parts.append(''.join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    tail = ''.join(cur).strip()
    if tail:
        parts.append(tail)
    return parts
# ---------------------------------------------------------------------------
# Django models parser (**/models.py, AST based)
# ---------------------------------------------------------------------------
DJANGO_TYPES = {
    'CharField': 'string', 'TextField': 'text', 'SlugField': 'string',
    'EmailField': 'string', 'URLField': 'string', 'FileField': 'string',
    'ImageField': 'string', 'FilePathField': 'string',
    'IntegerField': 'integer', 'SmallIntegerField': 'integer',
    'PositiveIntegerField': 'integer', 'PositiveSmallIntegerField': 'integer',
    'BigIntegerField': 'bigint', 'PositiveBigIntegerField': 'bigint',
    'AutoField': 'integer', 'BigAutoField': 'bigint', 'SmallAutoField': 'integer',
    'FloatField': 'float', 'DecimalField': 'decimal', 'BooleanField': 'boolean',
    'DateTimeField': 'datetime', 'DateField': 'date', 'TimeField': 'time',
    'DurationField': 'interval', 'UUIDField': 'uuid', 'JSONField': 'jsonb',
    'BinaryField': 'binary', 'GenericIPAddressField': 'inet', 'IPAddressField': 'inet',
}
DJANGO_REL_FIELDS = {'ForeignKey', 'OneToOneField', 'ManyToManyField'}
_DJANGO_SKIP_DIRS = {'venv', '.venv', 'env', 'site-packages', 'node_modules',
                     'migrations', '.git', 'tests', 'staticfiles'}

def parse_django(root):
    # collect model files: <app>/models.py and <app>/models/*.py
    files = []
    for p in sorted(root.rglob('*.py')):
        if set(p.relative_to(root).parts) & _DJANGO_SKIP_DIRS:
            continue
        if p.name == 'models.py':
            files.append((p.parent.name, p))
        elif p.parent.name == 'models':
            files.append((p.parent.parent.name, p))

    # pass 1: collect every class definition. Keyed by (app, class name) —
    # two apps may each define a model with the same class name (e.g. a Tag
    # in both blog and shop), and a name-only dict silently dropped all but
    # the last one parsed. by_name indexes the keys for base/reference
    # resolution, which still happens by bare class name.
    classes = {}  # (app, class name) -> {bases, fields, meta}
    for app, path in files:
        try:
            tree = ast.parse(path.read_text(encoding='utf-8', errors='replace'))
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [b.attr if isinstance(b, ast.Attribute) else
                     b.id if isinstance(b, ast.Name) else '' for b in node.bases]
            meta, fields = {}, []
            for stmt in node.body:
                if isinstance(stmt, ast.ClassDef) and stmt.name == 'Meta':
                    for ms in stmt.body:
                        if (isinstance(ms, ast.Assign) and len(ms.targets) == 1
                                and isinstance(ms.targets[0], ast.Name)
                                and isinstance(ms.value, ast.Constant)):
                            meta[ms.targets[0].id] = ms.value.value
                elif (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                        and isinstance(stmt.targets[0], ast.Name)
                        and isinstance(stmt.value, ast.Call)):
                    fn = stmt.value.func
                    ftype = fn.attr if isinstance(fn, ast.Attribute) else \
                            fn.id if isinstance(fn, ast.Name) else None
                    if ftype and (ftype in DJANGO_TYPES or ftype in DJANGO_REL_FIELDS
                                  or ftype == 'GenericForeignKey'):
                        fields.append({
                            'name': stmt.targets[0].id, 'ftype': ftype,
                            'args': stmt.value.args,
                            'kw': {k.arg: k.value for k in stmt.value.keywords if k.arg},
                        })
            classes[(app, node.name)] = {'bases': bases, 'fields': fields, 'meta': meta}

    by_name = {}  # class name -> [every (app, name) key defining it]
    for key in classes:
        by_name.setdefault(key[1], []).append(key)

    def base_key(key, base_name):
        # a base is referenced by bare name — prefer the same app's
        # definition, else the first app defining it
        cands = by_name.get(base_name, ())
        for k in cands:
            if k[0] == key[0]:
                return k
        return cands[0] if cands else None

    # a class is a model if models.Model is among its ancestors (transitively)
    model_keys, changed = set(), True
    while changed:
        changed = False
        for key, c in classes.items():
            if key not in model_keys and (
                    'Model' in c['bases']
                    or any(base_key(key, b) in model_keys for b in c['bases'])):
                model_keys.add(key)
                changed = True

    def const(v):
        return v.value if isinstance(v, ast.Constant) else None

    def merged_fields(key, seen=None):
        # inherit fields from abstract base classes
        seen = seen or set()
        if key not in classes or key in seen:
            return []
        seen.add(key)
        out = []
        for b in classes[key]['bases']:
            bk = base_key(key, b)
            if bk in model_keys:
                out.extend(merged_fields(bk, seen))
        out.extend(classes[key]['fields'])
        return out

    concrete = [k for k in classes if k in model_keys
                if not classes[k]['meta'].get('abstract')
                and not classes[k]['meta'].get('proxy')]
    table_of = {k: classes[k]['meta'].get('db_table')
                or f'{k[0]}_{k[1].lower()}' for k in concrete}

    def class_key(name, own_key):
        # bare class reference: the same app's model if it has one, else the
        # single other app defining it; ambiguous (several other apps) -> None
        cands = [k for k in by_name.get(name, ()) if k in table_of]
        for k in cands:
            if k[0] == own_key[0]:
                return k
        return cands[0] if len(cands) == 1 else None

    def resolve(node, own_key):
        # ForeignKey(Author) / ForeignKey('Author') / ForeignKey('blog.Author')
        # / 'self'. Unresolvable references (settings.AUTH_USER_MODEL, an
        # external app's ContentType, ...) return None — the caller keeps the
        # FK column but skips the edge.
        if isinstance(node, ast.Name) or isinstance(node, ast.Attribute):
            k = class_key(node.id if isinstance(node, ast.Name) else node.attr, own_key)
            return table_of[k] if k else None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            s = node.value
            if s == 'self':
                return table_of.get(own_key)
            if '.' in s:
                app, cls = s.split('.', 1)
                return table_of.get((app, cls), f'{app.lower()}_{cls.lower()}')
            k = class_key(s, own_key)
            return table_of[k] if k else f'{own_key[0]}_{s.lower()}'
        return None

    tables = {}
    for n in concrete:
        tname = table_of[n]
        cols, assocs, pk = [], [], None
        for f in merged_fields(n):
            fname, ftype, kw = f['name'], f['ftype'], f['kw']
            if ftype == 'GenericForeignKey':
                # the Django spelling of a polymorphic belongs_to; like the
                # Rails one it never draws an edge (there is no single
                # target), it only surfaces in the details pane. The
                # content_type FK / object_id columns are ordinary fields the
                # model declares itself.
                assocs.append({'type': 'belongs_to', 'name': fname,
                               'target': pluralize(to_snake(fname)),
                               'polymorphic': True})
                continue
            if ftype in DJANGO_REL_FIELDS:
                tnode = kw.get('to') or (f['args'][0] if f['args'] else None)
                target = resolve(tnode, n) if tnode is not None else None
                if ftype == 'ManyToManyField':
                    if not target:
                        continue
                    a = {'type': 'has_and_belongs_to_many', 'name': fname, 'target': target}
                    thr = resolve(kw['through'], n) if 'through' in kw else None
                    if thr:
                        a['through'] = thr
                    assocs.append(a)
                else:
                    # the FK column is real even when the target class can't
                    # be resolved statically (a swappable AUTH_USER_MODEL,
                    # contenttypes' ContentType, ...) — keep the column,
                    # skip only the edge
                    col = const(kw.get('db_column')) or f'{fname}_id'
                    cols.append({'name': col, 'type': 'bigint',
                                 'nullable': bool(const(kw.get('null'))), 'primary': False})
                    if target:
                        # OneToOneField: the declaring side holds the FK, but
                        # we emit has_one so the edge renders as 1:1
                        assocs.append({'type': 'has_one' if ftype == 'OneToOneField' else 'belongs_to',
                                       'name': fname, 'target': target, 'foreign_key': col})
                continue
            col = const(kw.get('db_column')) or fname
            primary = bool(const(kw.get('primary_key')))
            if primary:
                pk = col
            cols.append({'name': col, 'type': DJANGO_TYPES[ftype],
                         'nullable': bool(const(kw.get('null'))) and not primary,
                         'primary': primary})
        if pk is None:  # Django creates an implicit id (BigAutoField)
            pk = 'id'
            cols.insert(0, {'name': 'id', 'type': 'bigint',
                            'nullable': False, 'primary': True})
        tables[tname] = {'columns': cols, 'associations': assocs, 'primary_key': pk}
    return tables

def django_provider(root):
    """ProviderResult for a resolved Django project root. Retains columns —
    including the synthetic `id` PK Django backfills and the `<name>_id` FK
    columns emitted for ForeignKey/OneToOneField — that the current overlay
    path drops."""
    tables = parse_django(root)
    return make_provider_result('framework', 'django', tables,
                                location=str(root))

@register_overlay
class DjangoOverlay(FrameworkOverlay):
    """A Django project: a directory containing manage.py. Retains columns."""
    name = 'django'
    priority = 2
    expects = ('a Django project whose models.py files declare at least one '
               'concrete model')

    def detect(self, root):
        return root.is_dir() and (root / 'manage.py').exists()

    def build(self, root, table_map):
        return django_provider(root)
# ---------------------------------------------------------------------------
# Laravel Eloquent model parser (a directory of *.php model files, typically
# app/Models) — regex-based static analysis, same flavor as rails.py.
#
# There is no PHP AST available under the zero-dependency constraint (Django's
# overlay gets ast.parse() for free because Django models ARE Python; Eloquent
# models are PHP), so this parses `$this-><relation>(...)` calls out of
# comment-stripped source with regexes, the same tactic rails_schema.py uses
# for Ruby: never execute the input, and never silently drop a construct the
# regex can't make sense of — an unresolvable relation target is a file:line
# warning and a skipped association, not a quiet omission.
# ---------------------------------------------------------------------------
_LARAVEL_MODEL_BASE_RE = re.compile(r'^(?:\w*Model|Authenticatable|Pivot)$')
_LARAVEL_DETECT_CLASS_RE = re.compile(r'class \w+ extends (\w*Model|Authenticatable|Pivot)')
_LARAVEL_DETECT_ELOQUENT_USE = 'use Illuminate\\Database\\Eloquent\\'
_LARAVEL_CLASS_DEF_RE = re.compile(r'(\babstract\s+)?(?:final\s+)?\bclass\s+(\w+)\s+extends\s+([\w\\]+)')
_LARAVEL_TABLE_OVERRIDE_RE = re.compile(r"protected\s+\$table\s*=\s*['\"]([^'\"]+)['\"]")
_LARAVEL_METHOD_DEF_RE = re.compile(r'function\s+(\w+)\s*\([^)]*\)')
_LARAVEL_ASSOC_CALL_RE = re.compile(
    r'\$this->(hasMany|hasOne|belongsTo|belongsToMany|morphTo|morphMany|morphOne|morphToMany)'
    r'\s*\(([^)]*)\)'
)
_LARAVEL_UNSUPPORTED_CALL_RE = re.compile(
    r'\$this->(hasManyThrough|hasOneThrough|morphedByMany)\s*\(')
_LARAVEL_CLASS_CONST_RE = re.compile(r'^\\?([\w\\]+)::class$')

# Eloquent method -> IR association type. morphMany/morphOne/morphToMany share
# the plain relation's type (they draw a real edge to a concrete class, unlike
# morphTo) and are told apart from their non-morph counterparts only by the
# `polymorphic` flag added in _build_association.
_LARAVEL_RELATION_TYPE = {
    'hasMany': 'has_many', 'hasOne': 'has_one', 'belongsTo': 'belongs_to',
    'belongsToMany': 'has_and_belongs_to_many',
    'morphMany': 'has_many', 'morphOne': 'has_one', 'morphToMany': 'has_and_belongs_to_many',
}


def _iter_php_files(root):
    """Every *.php under `root`, sorted, excluding anything under a `vendor`
    directory (composer dependencies — never the app's own models)."""
    for path in sorted(root.rglob('*.php')):
        if 'vendor' in path.relative_to(root).parts:
            continue
        yield path


def _looks_like_laravel_models(root):
    """detect() signal: at least one .php file DIRECTLY in `root` (not a
    recursive descent — same shallow-signal convention Rails' bare-directory
    check and Django's manage.py check use, so pointing detect at a large,
    unrelated directory that merely happens to contain a .php file somewhere
    deep inside it — e.g. a repo's whole test suite — never false-positives)
    either declares a class extending Model/Authenticatable/Pivot, or imports
    the Eloquent namespace (a weaker but still telling signal — e.g. a base
    class defined elsewhere in the same app whose OWN extends clause isn't in
    this file). A Laravel PROJECT ROOT (the directory you'd `--models ./my-app`)
    has no .php files at the top, so the conventional `app/Models` marker
    directory is checked the same shallow way — mirroring how Rails detection
    accepts an app root via its own marker layout. build()'s actual parse
    still descends recursively (see _iter_php_files) once a project is
    already known to be Laravel."""
    candidates = sorted(root.glob('*.php')) + sorted((root / 'app' / 'Models').glob('*.php'))
    for path in candidates:
        try:
            content = path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        if (_LARAVEL_DETECT_CLASS_RE.search(content)
                or _LARAVEL_DETECT_ELOQUENT_USE in content):
            return True
    return False


def _strip_php_comments(content):
    """Blank out `//` and `#` line comments and `/* ... */` block comments
    before any regex scan, so a relation call or `$table` assignment mentioned
    only in a comment is never mistaken for real code. Quote-aware (a `//` in
    'http://x' is not a comment), and `#[` (a PHP 8 attribute) is NOT a
    comment. Newlines inside comments are preserved so absolute line numbers
    computed later for warnings stay correct."""
    out, i, n, quote = [], 0, len(content), None
    while i < n:
        c = content[i]
        if quote:
            out.append(c)
            if c == '\\' and i + 1 < n:
                out.append(content[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in '\'"':
            quote = c
            out.append(c)
            i += 1
        elif c == '/' and content.startswith('//', i) or (
                c == '#' and not content.startswith('#[', i)):
            j = content.find('\n', i)
            i = n if j < 0 else j
        elif c == '/' and content.startswith('/*', i):
            j = content.find('*/', i + 2)
            j = n if j < 0 else j + 2
            out.append('\n' * content.count('\n', i, j))
            i = j
        else:
            out.append(c)
            i += 1
    return ''.join(out)


def _string_literal(tok):
    """A single/double-quoted PHP string literal's raw contents, or None if
    `tok` isn't one. Deliberately just a quote-strip, not a full PHP-string
    unescaper — table/class names realistically never contain an escape
    sequence, so there is nothing more here worth getting right."""
    tok = tok.strip()
    if len(tok) >= 2 and tok[0] in '\'"' and tok[-1] == tok[0]:
        return tok[1:-1]
    return None


def _target_class_name(tok):
    """The bare class name out of a relation call's related-model argument:
    `Post::class` or a quoted `'App\\Models\\Post'` / `'Post'` string — the
    two ways Eloquent code names a related model. None for anything else (a
    variable, a function call, a config() lookup, ...), which the caller
    treats as unresolvable — warn and skip, never guess."""
    tok = tok.strip()
    m = _LARAVEL_CLASS_CONST_RE.match(tok)
    if m:
        return m.group(1).rsplit('\\', 1)[-1]
    lit = _string_literal(tok)
    if lit is not None:
        return lit.rsplit('\\', 1)[-1]
    return None


def _build_association(method, name, args_str, target_override, path, line_no, warn):
    """One `$this-><method>(...)` call -> an association dict, or None if the
    call is unparseable (warn() is called in that case — never a silent
    drop)."""
    if method == 'morphTo':
        # No related-class argument at all: morphTo's real target is only
        # known at runtime (whichever row the *_type column names), so — like
        # Rails' `belongs_to ..., polymorphic: true` and Django's
        # GenericForeignKey — this is a guessed pseudo-target that surfaces in
        # the details pane only; no edge is ever drawn to it.
        target = pluralize(to_snake(name))
        return {'type': 'belongs_to', 'name': name, 'target': target,
                'foreign_key': f'{to_snake(name)}_id', 'polymorphic': True}

    args = _split_top_level(args_str)
    if not args:
        warn(path, line_no, f'{method}() call for {name!r} has no arguments '
             '— cannot resolve its related model, skipped')
        return None
    cls_name = _target_class_name(args[0])
    if cls_name is None:
        warn(path, line_no, f'{method}() call for {name!r} — unresolvable '
             f'related-model argument {args[0]!r}, skipped')
        return None
    target = target_override.get(class_to_table(cls_name), class_to_table(cls_name))

    if method == 'belongsTo':
        # Eloquent's own convention default, same backfill rails.py does for
        # `belongs_to` — a second positional string argument names an
        # explicit foreign key and wins over the guess.
        foreign_key = f'{to_snake(name)}_id'
        if len(args) > 1:
            override = _string_literal(args[1])
            if override:
                foreign_key = override
        return {'type': 'belongs_to', 'name': name, 'target': target,
                'foreign_key': foreign_key}

    if method == 'belongsToMany':
        assoc = {'type': 'has_and_belongs_to_many', 'name': name, 'target': target}
        if len(args) > 1:
            pivot = _string_literal(args[1])
            if pivot:
                assoc['through'] = pivot
        return assoc

    if method in ('morphMany', 'morphOne', 'morphToMany'):
        return {'type': _LARAVEL_RELATION_TYPE[method], 'name': name,
                'target': target, 'polymorphic': True}

    return {'type': _LARAVEL_RELATION_TYPE[method], 'name': name, 'target': target}


def _parse_class_relations(info, frag, target_override, warn):
    """Scan one model class's body for relation-method definitions and, inside
    each, `$this-><relation>(...)` calls — same "slice the body between this
    declaration and the next" trick rails.py uses for class bodies, applied
    here one level down (method bodies inside an already-isolated class
    body)."""
    body, body_offset, clean, path = (info['body'], info['body_offset'],
                                      info['clean'], info['path'])
    method_matches = list(_LARAVEL_METHOD_DEF_RE.finditer(body))
    for i, mm in enumerate(method_matches):
        method_name = mm.group(1)
        mstart = mm.end()
        mend = method_matches[i + 1].start() if i + 1 < len(method_matches) else len(body)
        method_body = body[mstart:mend]
        method_abs_start = body_offset + mstart
        for call in _LARAVEL_UNSUPPORTED_CALL_RE.finditer(method_body):
            line_no = clean.count('\n', 0, method_abs_start + call.start()) + 1
            warn(path, line_no, f'{call.group(1)}() call for {method_name!r} is not '
                 'supported — relation skipped')
        for call in _LARAVEL_ASSOC_CALL_RE.finditer(method_body):
            eloquent_method, args_str = call.group(1), call.group(2)
            line_no = clean.count('\n', 0, method_abs_start + call.start()) + 1
            assoc = _build_association(eloquent_method, method_name, args_str,
                                       target_override, path, line_no, warn)
            if assoc is not None:
                frag['associations'].append(assoc)


def _parse_laravel_models(models_dir, fragment, table_map, warn):
    """Laravel static analysis, writing association fragments into `fragment`
    (keyed by table_name, each entry `{'associations': [...]}`, no columns).
    See laravel_provider for the contract."""
    # class name -> {base, body, body_offset, clean, path}, one entry per
    # `class X extends Y` found anywhere under models_dir (vendor/ excluded).
    # `body` is the comment-stripped text between this class declaration and
    # the next (or EOF) — same slicing trick rails.py uses, one file at a
    # time here since PHP (unlike Rails' one-file-per-concern convention)
    # doesn't reliably share bodies across files the way `include`d Ruby
    # concerns do.
    class_info = {}
    for path in _iter_php_files(models_dir):
        try:
            content = path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        clean = _strip_php_comments(content)
        matches = list(_LARAVEL_CLASS_DEF_RE.finditer(clean))
        for i, cm in enumerate(matches):
            start = cm.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(clean)
            class_info[cm.group(2)] = {
                'abstract': bool(cm.group(1)),
                'base': cm.group(3), 'body': clean[start:end],
                'body_offset': start, 'clean': clean, 'path': path,
            }

    # A class counts as an Eloquent model when its base class (namespace
    # stripped) is Model/*Model/Authenticatable/Pivot — the same signal
    # detect() uses, just applied per-class rather than per-file, and a
    # little more lenient about a namespace-qualified extends clause since
    # here (unlike the fast directory-level detect() scan) we've already
    # committed to parsing this project as Laravel.
    model_names = [name for name, c in class_info.items()
                   if not c['abstract']
                   and _LARAVEL_MODEL_BASE_RE.match(c['base'].rsplit('\\', 1)[-1])]

    # protected $table = '...' overrides the naming convention for this
    # model's own table, same escape hatch Rails' self.table_name is.
    table_overrides = {}
    for name in model_names:
        m = _LARAVEL_TABLE_OVERRIDE_RE.search(class_info[name]['body'])
        if m:
            table_overrides[name] = m.group(1)

    def resolve_table(name):
        if name in table_map:
            return table_map[name]  # explicit --table-map wins over everything
        if name in table_overrides:
            return table_overrides[name]
        return class_to_table(name)

    # Same "naive-guess -> real-table" redirect rails.py builds: a model whose
    # own table is overridden ($table or table_map) still gets referenced by
    # OTHER models via the naive class_to_table() convention (a bare
    # `Widget::class` never consults $table), so every association target
    # resolved below is passed through this map too.
    target_override = {}
    for name in model_names:
        naive = class_to_table(name)
        real = resolve_table(name)
        if naive != real:
            target_override[naive] = real

    for class_name in sorted(model_names):
        info = class_info[class_name]
        table_name = resolve_table(class_name)
        frag = fragment.setdefault(table_name, {'associations': []})
        _parse_class_relations(info, frag, target_override, warn)


def laravel_provider(models_dir, table_map=None):
    """ProviderResult for a directory of Eloquent model *.php files (REFACTOR
    PLAN §5's ProviderResult contract). Static regex analysis only — no PHP
    parser, no PHP execution; an unparseable relation call is a file:line
    warning and a skipped association, never a silent drop.

    Association-only, exactly like Rails: Eloquent relation methods say
    nothing about column types, so each table Fragment carries just
    `associations` and OMITS the `columns` key entirely (§4: an absent key
    keeps the lower/DB layer's columns, so a framework-only merge never erases
    real schema). `database/migrations/*.php` and mass-assignment
    ($fillable/$casts) are deliberately NOT read to synthesize columns for
    this pass — $fillable is a whitelist, not the full column set, and
    inferring columns from it would misrepresent the schema; a typed
    `laravel.migrations` source is a plausible future addition, not this one.
    """
    models_dir = Path(models_dir)
    # accept a Laravel project root: when the conventional app/Models exists,
    # parse that subtree instead of the whole app (routes/tests/database PHP
    # is never model code) — the same root the detect() marker check accepts
    if (models_dir / 'app' / 'Models').is_dir():
        models_dir = models_dir / 'app' / 'Models'
    fragment = {}
    warnings = []

    def warn(path, line_no, msg):
        try:
            display = path.relative_to(models_dir)
        except ValueError:
            display = path
        warnings.append(f'{display}:{line_no}: {msg}')

    if models_dir.is_dir():
        _parse_laravel_models(models_dir, fragment, table_map or {}, warn)
    return make_provider_result('framework', 'laravel', fragment,
                                location=str(models_dir), warnings=warnings)


@register_overlay
class LaravelOverlay(FrameworkOverlay):
    """A Laravel project: a directory of Eloquent model *.php files (typically
    app/Models). Contributes associations only — no columns (DB-first, the
    same asymmetry as Rails)."""
    name = 'laravel'
    # Must run BEFORE rails (priority 1): on a case-insensitive filesystem
    # (macOS/Windows default) a Laravel root's `app/Models` satisfies Rails'
    # weak `app/models`-directory-exists check, so the weak check would
    # claim the project first. This detect() demands actual Eloquent
    # evidence inside a .php file, so it can never claim a Rails project.
    priority = 0
    expects = ('a directory of Eloquent model *.php files (typically '
               'app/Models) declaring at least one model')

    def detect(self, root):
        return root.is_dir() and _looks_like_laravel_models(root)

    def build(self, root, table_map):
        return laravel_provider(root, table_map)
# ---------------------------------------------------------------------------
# Prisma schema parser (schema.prisma)
# ---------------------------------------------------------------------------
PRISMA_TYPES = {
    'Int': 'integer', 'BigInt': 'bigint', 'String': 'string',
    'Boolean': 'boolean', 'DateTime': 'datetime', 'Json': 'jsonb',
    'Float': 'float', 'Decimal': 'decimal', 'Bytes': 'binary',
}

def _prisma_strip_comments(text):
    """Cut every `//` comment that is outside a double-quoted string, so
    `@default("https://x") @unique` keeps its @unique."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == '\\' and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"' or c == '\n':
                in_str = False
            i += 1
        elif c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif text.startswith('//', i):
            j = text.find('\n', i)
            i = n if j < 0 else j
        else:
            out.append(c)
            i += 1
    return ''.join(out)


def _prisma_model_blocks(text):
    """{model name: body} using brace-depth matching that ignores braces inside
    double-quoted strings (`@default("{}")`)."""
    blocks, pos = {}, 0
    head = re.compile(r'\bmodel\s+(\w+)\s*\{')
    while True:
        m = head.search(text, pos)
        if not m:
            return blocks
        depth, i, n, in_str = 1, m.end(), len(text), False
        while i < n and depth:
            c = text[i]
            if in_str:
                if c == '\\':
                    i += 1
                elif c == '"' or c == '\n':
                    in_str = False
            elif c == '"':
                in_str = True
            elif c == '{':
                depth += 1
            elif c == '}':
                depth -= 1
            i += 1
        blocks[m.group(1)] = text[m.end():i - 1 if depth == 0 else i]
        pos = i


def parse_prisma(schema_path):
    text = schema_path.read_text(encoding='utf-8', errors='replace')
    text = _prisma_strip_comments(text)

    blocks = _prisma_model_blocks(text)
    enums = set(re.findall(r'enum\s+(\w+)\s*\{', text))

    def table_of(model):
        mm = re.search(r'@@map\("([^"]+)"\)', blocks[model])
        return mm.group(1) if mm else model

    def relation_name(rest):
        # @relation("Name", ...) — the disambiguator Prisma requires when two
        # relations link the same pair of models (and for self-relations)
        m = re.search(r'@relation\(\s*"([^"]+)"', rest)
        return m.group(1) if m else None

    # every list field in every model: model -> [(field, target model, relation
    # name)]. Implicit m2m pairing below matches on (target, relation name) —
    # NOT merely "the other model declares some list of us", which misread a
    # self-relation's own back-reference (`replies Post[]` next to `parent
    # Post?`) and any mixed named relations as many-to-many.
    list_fields = {}
    for model, block in blocks.items():
        entries = []
        for line in block.splitlines():
            lm = re.match(r'\s*(\w+)\s+(\w+)\[\]\s*(.*)', line)
            if lm and lm.group(2) in blocks:
                entries.append((lm.group(1), lm.group(2), relation_name(lm.group(3))))
        list_fields[model] = entries

    def paired_list_field(model, fname, other, rel):
        # does `other` declare a list field back at `model` in the SAME
        # relation (matching @relation name, both possibly unnamed)? The field
        # itself is excluded so a self-relation's one list field never pairs
        # with itself.
        for f, t, r in list_fields.get(other, ()):
            if t == model and r == rel and not (other == model and f == fname):
                return True
        return False

    tables = {}
    for model, block in blocks.items():
        cols, assocs, pk = [], [], None
        unique_cols = set()  # scalar fields with @unique — used below to
                              # tell a 1:1 FK-holding side from a plain belongs_to
        lines = [l.strip() for l in block.splitlines() if l.strip() and not l.strip().startswith('@@')]

        # pass 1: scalar/enum columns only — relation fields need unique_cols
        # fully populated first (a relation's `fields: [...]` FK column can be
        # declared on any line in the block, not necessarily before it)
        field_col = {}  # field name -> column name (differs under @map)
        for line in lines:
            fm = re.match(r'(\w+)\s+(\w+)(\[\])?(\?)?\s*(.*)', line)
            if not fm:
                continue
            fname, ftype, is_list, optional, rest = fm.groups()
            if ftype in blocks:
                continue  # relation field, handled in pass 2
            col = fname
            cm = re.search(r'@map\("([^"]+)"\)', rest)
            if cm:
                col = cm.group(1)
            field_col[fname] = col
            primary = '@id' in rest
            if primary:
                pk = col
            if '@unique' in rest:
                unique_cols.add(col)
            cols.append({
                'name': col,
                'type': PRISMA_TYPES.get(ftype, ftype if ftype in enums else ftype.lower()),
                'nullable': bool(optional) and not primary,
                'primary': primary,
            })

        # block-level attributes (the @@ lines pass 1 skips), read from the
        # raw block: @@id([a, b]) is a composite PK (primary_key becomes the
        # IR's list form, same as the DB adapters emit); a single-field
        # @@unique([x]) is the same 1:1 signal as an inline @unique, while a
        # multi-field one is a composite constraint and deliberately not one
        mid = re.search(r'@@id\([^)]*?\[([^\]]+)\]', block)
        if mid:
            pk_cols = [field_col.get(f.strip(), f.strip())
                       for f in mid.group(1).split(',') if f.strip()]
            for c in cols:
                if c['name'] in pk_cols:
                    c['primary'] = True
                    c['nullable'] = False
            if pk_cols:
                pk = pk_cols if len(pk_cols) > 1 else pk_cols[0]
        for mu in re.finditer(r'@@unique\([^)]*?\[([^\]]+)\]', block):
            ufields = [f.strip() for f in mu.group(1).split(',') if f.strip()]
            if len(ufields) == 1:
                unique_cols.add(field_col.get(ufields[0], ufields[0]))

        # pass 2: relation fields
        for line in lines:
            fm = re.match(r'(\w+)\s+(\w+)(\[\])?(\?)?\s*(.*)', line)
            if not fm:
                continue
            fname, ftype, is_list, optional, rest = fm.groups()
            if ftype not in blocks:
                continue
            target = table_of(ftype)
            fields = re.search(r'fields:\s*\[\s*(\w+)', rest)
            if fields:
                all_fields = re.search(r'fields:\s*\[([^\]]*)\]', rest)
                names = [f.strip() for f in all_fields.group(1).split(',') if f.strip()] \
                    if all_fields else []
                if len(names) > 1:
                    print(f"Warning: prisma model {model!r} relation {fname!r} has a composite "
                          f"foreign key ({', '.join(names)}); only the first column "
                          f"({names[0]}) is shown; composite FKs are not yet supported",
                          file=sys.stderr)
            if is_list:
                # the SAME relation has a list field on the other side too ->
                # implicit many-to-many (see paired_list_field for why the
                # pairing must match @relation names, not just field types)
                if paired_list_field(model, fname, ftype, relation_name(rest)):
                    assocs.append({'type': 'has_and_belongs_to_many',
                                   'name': fname, 'target': target})
                else:
                    assocs.append({'type': 'has_many', 'name': fname, 'target': target})
            elif fields:  # the side holding the FK
                # `fields:` names the scalar FIELD; the column differs when
                # that field carries @map — resolve so foreign_key (and the
                # unique_cols lookup below) name the real column
                fk_col = field_col.get(fields.group(1), fields.group(1))
                # @unique on the scalar FK field means each value can only
                # appear once — a real 1:1, not the default many:1 a bare FK
                # column implies. Same has_one convention parse_django uses.
                assoc_type = 'has_one' if fk_col in unique_cols else 'belongs_to'
                assocs.append({'type': assoc_type, 'name': fname,
                               'target': target, 'foreign_key': fk_col})
            else:  # 1:1 parent side without the FK
                assocs.append({'type': 'has_one', 'name': fname, 'target': target})

        tables[table_of(model)] = {'columns': cols, 'associations': assocs,
                                   'primary_key': pk}
    return tables

def prisma_provider(schema_path):
    """ProviderResult for a resolved Prisma schema file. Retains columns
    (with Prisma types, including enum field types as the enum name) so a
    Prisma-only run (Step 8) or the Step-6 merge can use them instead of
    discarding them the way the current association-only overlay does."""
    tables = parse_prisma(schema_path)
    return make_provider_result('framework', 'prisma', tables,
                                location=str(schema_path))

@register_overlay
class PrismaOverlay(FrameworkOverlay):
    """A Prisma schema: a schema.prisma file directly, or a project containing
    prisma/schema.prisma (or schema.prisma at the root). Retains columns."""
    name = 'prisma'
    priority = 3
    expects = ('a schema.prisma file (or a project containing '
               'prisma/schema.prisma) declaring at least one model')

    def _schema(self, root):
        if root.is_file():
            return root
        found = next((c for c in (root / 'prisma' / 'schema.prisma', root / 'schema.prisma')
                      if c.exists()), None)
        if found is None:
            # reachable via a typed prisma.models source, which skips detect()
            # — a raw StopIteration traceback is not an error message
            sys.exit(f'Error: no prisma/schema.prisma or schema.prisma found under {root}')
        return found

    def detect(self, root):
        if root.is_file():
            return root.suffix == '.prisma'
        return any(c.exists() for c in
                   (root / 'prisma' / 'schema.prisma', root / 'schema.prisma'))

    def build(self, root, table_map):
        return prisma_provider(self._schema(root))
# ---------------------------------------------------------------------------
# Rails model parser (app/models/**/*.rb)
# ---------------------------------------------------------------------------
def rails_provider(models_dir, table_map=None):
    """ProviderResult for a Rails app/models directory (REFACTOR_PLAN.md §5).

    Runs the full Rails static analysis — STI table sharing, concern-
    resolved self.table_name, transitively-resolved custom base classes,
    per-class-scoped abstract detection, the target_override redirect for
    associations pointing at a renamed table, belongs_to FK backfill, through,
    polymorphic, and commented-out table_name handling — but builds a FRESH
    fragment IR instead of mutating a caller's dict.

    Rails contributes associations ONLY: it has no column information, so each
    table Fragment carries just `associations` and OMITS the `columns` key
    entirely (§4: an absent key means "not supplied — keep the lower layer's
    value", so a later merge over a DB IR never erases the DB's columns).
    schema_missing is NOT set here — it's a derived/merge concern (§7.8); a
    framework-only merge_ir run derives it for tables with no columns.

    Association append order is preserved exactly: models are iterated in the
    same sorted order and appended into their table's fragment, so STI (several
    models -> one table) accumulates in the same order as before."""
    fragment = {}
    if models_dir.is_dir():
        _parse_rails_models(models_dir, fragment, table_map or {})
    return make_provider_result('framework', 'rails', fragment,
                                location=str(models_dir))

def _parse_rails_models(models_dir, fragment, table_map):
    """Rails static analysis, writing association fragments into `fragment`
    (keyed by table_name, each entry `{'associations': [...]}`, no columns).
    See rails_provider for the contract."""
    # module_name -> file content, for resolving self.table_name when it's
    # set inside an `include`d concern rather than the model body itself
    # (a common way to share a "points at a legacy/renamed table" mixin
    # across models). Only catches a literal assignment somewhere in the
    # module's file, `included do ... end` or not — anything computed
    # dynamically is genuinely out of reach for regex-based static analysis.
    module_src = {}
    # class_name -> {base, content, clean} for every `class X < Y` found
    # anywhere under models_dir (concerns excluded, same as before) —
    # collected in one pass so a custom base class (`class Widget <
    # BaseRecord`, common in mature Rails apps once they've grown a base
    # model of their own) can be resolved transitively below, the same way
    # parse_django resolves models.Model through abstract base classes.
    class_info = {}
    for path in sorted(models_dir.rglob('*.rb')):
        try:
            content = path.read_text(encoding='utf-8', errors='replace')
        except Exception:
            continue
        for mm in re.finditer(r'module\s+(\w+)\b', content):
            module_src.setdefault(mm.group(1), content)
        if 'concerns' in path.parts:  # separator-agnostic (works on Windows too)
            continue
        clean = re.sub(r'#[^\n]*', '', content)
        # a file can define more than one class (e.g. an abstract BaseRecord
        # alongside a concrete model using it) — scope each match's "body"
        # to the text between it and the next class declaration (or EOF) so
        # self.abstract_class/table_name/associations aren't accidentally
        # read from a sibling class earlier or later in the same file
        matches = list(re.finditer(r'class\s+([\w:]+)\s*<\s*([\w:]+)', clean))
        for i, cm in enumerate(matches):
            body = clean[cm.end():matches[i+1].start() if i+1 < len(matches) else len(clean)]
            # self.abstract_class = true (e.g. a shared BaseRecord) still
            # counts as a valid base for the transitive check below, but
            # isn't itself a real, queryable model with its own table
            # `primary_abstract_class` is what `rails new` has put in
            # ApplicationRecord since Rails 7; it implies abstract_class
            abstract = re.search(
                r'self\.abstract_class\s*=\s*true'
                r'|(?:^|;)[ \t]*(?:self\.)?primary_abstract_class[ \t]*(?=$|;)',
                body, re.MULTILINE) is not None
            class_info[cm.group(1)] = {'base': cm.group(2), 'content': content,
                                       'body': body, 'abstract': abstract}

    # a class counts as a real model if it (transitively) inherits from
    # ApplicationRecord/ActiveRecord::Base — not just a literal, direct
    # `< ApplicationRecord`, which silently dropped every model built on a
    # shared custom base class with no warning
    model_names, changed = set(), True
    while changed:
        changed = False
        for name, c in class_info.items():
            if name not in model_names and (
                    c['base'] in ('ApplicationRecord', 'ActiveRecord::Base')
                    or c['base'] in model_names):
                model_names.add(name)
                changed = True

    def sti_root(name):
        # Rails STI: a class whose base is a *concrete* (non-abstract) model
        # shares that model's table rather than getting its own — walk up
        # while the base is itself a known, concrete model; stop at the
        # first abstract base (a real "custom base class", not STI) or at
        # a base outside class_info (ApplicationRecord/ActiveRecord::Base)
        cur, seen = name, set()
        while cur not in seen:
            seen.add(cur)
            base = class_info[cur]['base']
            if base not in class_info or class_info[base]['abstract']:
                return cur
            cur = base
        return cur

    def resolve_table_name(class_name):
        if class_name in table_map:
            # explicit override wins over everything — the escape hatch for
            # cases static analysis genuinely can't reach, e.g. table_name
            # set inside a concern that itself lives in a gem, not the app
            return table_map[class_name]
        # comment-stripped `body`, not raw `content` — a commented-out
        # `# self.table_name = 'old'` must not win over (or stand in for)
        # the real, active assignment
        body = class_info[class_name]['body']
        tn_m = re.search(r"self\.table_name\s*=\s*['\"]([^'\"]+)['\"]", body)
        if not tn_m:
            for inc_m in re.finditer(r'include\s+([\w:]+)', body):
                mod_content = module_src.get(inc_m.group(1).rsplit('::', 1)[-1])
                if mod_content:
                    mod_clean = re.sub(r'#[^\n]*', '', mod_content)
                    tn_m = re.search(r"self\.table_name\s*=\s*['\"]([^'\"]+)['\"]", mod_clean)
                    if tn_m:
                        break
        return tn_m.group(1) if tn_m else class_to_table(class_name)

    # An association's target is resolved from a class/symbol name via the
    # same naive class_to_table() convention used everywhere below — which
    # never consults table_map/self.table_name. So a model whose *own*
    # table_name is overridden (e.g. Project -> real table aaa_projects)
    # still gets every *reference* to it pointed at the naive guess
    # ('projects', a table that doesn't exist) — the right-pane link for
    # that association shows a target that can never be found. Build a
    # naive-guess -> real-table redirect from every model whose resolved
    # table differs from its naive one, then apply it to every computed
    # target_table below, regardless of how that name was derived
    # (explicit class_name:, implicit belongs_to/has_one, or has_many).
    target_override = {}
    for name in model_names:
        if class_info[name]['abstract']:
            continue
        naive = class_to_table(name)
        real = resolve_table_name(name if name in table_map else sti_root(name))
        if naive != real:
            target_override[naive] = real

    for class_name in sorted(model_names):
        if class_info[class_name]['abstract']:
            continue
        body = class_info[class_name]['body']
        # an STI subclass (base is a concrete model) shares its root
        # ancestor's table — it must not get a phantom table of its own.
        # A table_map entry on the subclass itself still wins, though —
        # that's the explicit, deliberate override escape hatch, and it
        # should stay the one thing that always takes precedence
        table_name = resolve_table_name(
            class_name if class_name in table_map else sti_root(class_name))
        # fresh fragment entry per table (STI: several models share one table,
        # so setdefault keeps the first and accumulates associations). No
        # columns key — Rails supplies none (§4/§7.8) — and no schema_missing
        # (a derived value merge_ir computes for tables with no columns).
        frag = fragment.setdefault(table_name, {'associations': []})
        for m2 in re.finditer(
            r'\b(has_many|has_one|belongs_to|has_and_belongs_to_many|delegated_type)\s+:(\w+)((?:[^#\n]|,[ \t]*\n)*)',
            body
        ):
            assoc_type, sym, opts = m2.group(1), m2.group(2), m2.group(3)
            through_m = re.search(r'through:\s*:(\w+)', opts)
            class_m   = re.search(r"(?::class_name\s*=>|\bclass_name:)\s*(?:['\"]([^'\"]+)['\"]|:(\w+))", opts)
            fk_m      = re.search(r"(?::foreign_key\s*=>|\bforeign_key:)\s*(?:['\"]([^'\"]+)['\"]|:(\w+))", opts)
            # Rails 7.1+ composite key: foreign_key: [:a, :b] / %i[a b], or
            # query_constraints: — no single column to name
            composite = re.search(r'\b(?:foreign_key|query_constraints):\s*(?:\[|%[iIwW])',
                                  opts) is not None
            poly      = re.search(r'polymorphic:\s*true', opts) is not None
            if assoc_type == 'delegated_type':
                # sugar for `belongs_to role, polymorphic: true`
                assoc_type, poly = 'belongs_to', True
            if class_m:
                target_table = class_to_table(class_m.group(1) or class_m.group(2))
            elif assoc_type in ('belongs_to', 'has_one'):
                target_table = pluralize(to_snake(sym))
            else:
                target_table = sym
            target_table = target_override.get(target_table, target_table)
            assoc = {'type': assoc_type, 'name': sym, 'target': target_table}
            if through_m: assoc['through'] = through_m.group(1)
            if fk_m:      assoc['foreign_key'] = fk_m.group(1) or fk_m.group(2)
            # belongs_to holds the FK on *this* table; without an explicit
            # foreign_key: option Rails defaults to the convention column —
            # backfill it so FK badges/inference have a real column to point
            # to instead of only working when the option happens to be given
            elif assoc_type == 'belongs_to' and not composite:
                assoc['foreign_key'] = f'{to_snake(sym)}_id'
            if poly:      assoc['polymorphic'] = True
            if assoc.get('foreign_key') and re.search(r"(?::primary_key\s*=>|\bprimary_key:)", opts):
                # private, for --lint: this column doesn't reference the primary key
                frag.setdefault('_other_key_fks', []).append(assoc['foreign_key'])
            frag['associations'].append(assoc)

@register_overlay
class RailsOverlay(FrameworkOverlay):
    """A Rails project: an app/models directory (or a directory of *.rb model
    files). Contributes associations only — no columns."""
    name = 'rails'
    priority = 1
    expects = ('a Rails app/models directory (or a directory of *.rb model '
               'files) declaring at least one model')

    def detect(self, root):
        return root.is_dir() and (
            (root / 'app' / 'models').is_dir() or any(root.glob('*.rb')))

    def build(self, root, table_map):
        mdir = root / 'app' / 'models' if (root / 'app' / 'models').is_dir() else root
        return rails_provider(mdir, table_map)
# ---------------------------------------------------------------------------
# SQLAlchemy models parser (a single .py file, or a directory of .py files;
# AST based, same static-analysis discipline as frameworks/django.py — no
# import, no execution).
# ---------------------------------------------------------------------------
SQLALCHEMY_TYPES = {
    'Integer': 'integer', 'INTEGER': 'integer', 'SmallInteger': 'integer', 'SMALLINT': 'integer',
    'BigInteger': 'bigint', 'BIGINT': 'bigint',
    'String': 'string', 'VARCHAR': 'string', 'Unicode': 'string', 'CHAR': 'string', 'NCHAR': 'string',
    'Text': 'text', 'UnicodeText': 'text', 'TEXT': 'text', 'CLOB': 'text',
    'Boolean': 'boolean', 'BOOLEAN': 'boolean',
    'Float': 'float', 'FLOAT': 'float', 'REAL': 'float', 'DOUBLE': 'float', 'Double': 'float',
    'Numeric': 'decimal', 'DECIMAL': 'decimal', 'NUMERIC': 'decimal',
    'DateTime': 'datetime', 'TIMESTAMP': 'datetime',
    'Date': 'date', 'DATE': 'date', 'Time': 'time', 'TIME': 'time',
    'Interval': 'interval',
    'LargeBinary': 'binary', 'BINARY': 'binary', 'VARBINARY': 'binary', 'BLOB': 'binary',
    'JSON': 'jsonb', 'JSONB': 'jsonb',
    'Uuid': 'uuid', 'UUID': 'uuid',
    'Enum': 'string',
}
# Python type names inside a 2.0-style `Mapped[...]` annotation, mapped to the
# same coarse vocabulary SQLALCHEMY_TYPES produces. SQLAlchemy's own type
# registry resolves these to concrete SQL types (int -> Integer, str ->
# String, ...), which is exactly what an annotation-only `mapped_column()`
# with no explicit type argument relies on.
SQLALCHEMY_ANNOTATION_TYPES = {
    'int': 'integer', 'str': 'string', 'float': 'float', 'bool': 'boolean',
    'bytes': 'binary', 'datetime': 'datetime', 'date': 'date', 'time': 'time',
    'timedelta': 'interval', 'Decimal': 'decimal', 'UUID': 'uuid',
    'dict': 'jsonb', 'list': 'jsonb',
}
# `Mapped[list["Item"]]` and friends — the collection wrappers that make a
# relationship a to-many rather than a scalar
_SQLALCHEMY_COLLECTION_ANNOTATIONS = {'list', 'List', 'set', 'Set', 'frozenset', 'FrozenSet',
                                      'Sequence', 'MutableSequence', 'Collection'}
# the ORM's annotation wrappers, incl. the 2.0 lazy-collection variants
_SQLALCHEMY_MAPPED_ANNOTATIONS = {'Mapped', 'WriteOnlyMapped', 'DynamicMapped'}
_SQLALCHEMY_COLUMN_CALLS = {'Column', 'mapped_column'}
_SQLALCHEMY_SKIP_DIRS = {'venv', '.venv', 'env', 'site-packages', 'node_modules',
                         '.git', 'migrations', 'versions', '__pycache__',
                         'tests', 'test', 'examples', 'docs', 'scripts'}


def _sqlalchemy_files(root):
    if root.is_file():
        return [root] if root.suffix == '.py' else []
    return [p for p in sorted(root.rglob('*.py'))
            if not (set(p.relative_to(root).parts) & _SQLALCHEMY_SKIP_DIRS)]


def _sqlalchemy_call_name(call):
    fn = call.func
    return fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else None


def _annotation_name(node):
    """The bare name an annotation node denotes: `int`, `orm.Mapped` -> Mapped,
    or the forward reference in `Mapped["User"]`. None if it isn't a name."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        # a forward reference, quoted because the class isn't defined yet;
        # only the last dotted segment can match a parsed class name
        return node.value.split('.')[-1].strip('\'" ')
    return None


def _unwrap_mapped_annotation(annotation):
    """Read a SQLAlchemy 2.0 `Mapped[...]` annotation, the style that carries
    information the mapped_column()/relationship() call itself no longer
    repeats. Returns (inner_name, is_collection, is_optional); inner_name is
    None when there is no Mapped[...] to read or it's too dynamic to resolve
    statically (a real union, an unrecognised generic).

    Covers the shapes 2.0 code actually writes:
        Mapped[int]            Mapped[Optional[str]]     Mapped[str | None]
        Mapped["User"]         Mapped[list["Item"]]      Mapped[List[Item]]
        WriteOnlyMapped[...]   DynamicMapped[...]
    """
    if not isinstance(annotation, ast.Subscript):
        return None, False, False
    wrapper = _annotation_name(annotation.value)
    if wrapper not in _SQLALCHEMY_MAPPED_ANNOTATIONS:
        return None, False, False
    # WriteOnlyMapped["Post"] / DynamicMapped["Post"] are to-many collections
    # by definition — they name the element type directly, with no list[...]
    node, collection, optional = annotation.slice, wrapper != 'Mapped', False
    for _ in range(4):  # bounded: real annotations nest Optional/list a couple deep at most
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            # PEP 604 `str | None`; anything else is a genuine union with no
            # single type to report
            left_none = isinstance(node.left, ast.Constant) and node.left.value is None
            right_none = isinstance(node.right, ast.Constant) and node.right.value is None
            if not (left_none or right_none):
                return None, collection, optional
            optional = True
            node = node.left if right_none else node.right
            continue
        if isinstance(node, ast.Subscript):
            outer = _annotation_name(node.value)
            if outer == 'Optional':
                optional = True
            elif outer in _SQLALCHEMY_COLLECTION_ANNOTATIONS:
                collection = True
            else:
                return None, collection, optional  # e.g. dict[str, Any] — not a single type
            node = node.slice
            continue
        break
    return _annotation_name(node), collection, optional


def _looks_like_sqlalchemy(tree):
    # three independent signals (any one is enough), gathered in a single
    # walk: an explicit declarative_base() call, a class subclassing
    # DeclarativeBase (2.0 style), or the combination of a __tablename__
    # assignment together with a Column(...)/mapped_column(...) call —
    # neither alone is distinctive enough (many ORMs use a `Column` name;
    # `__tablename__`-only would also match a hand-rolled dataclass).
    has_tablename = has_column_call = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _sqlalchemy_call_name(node) == 'declarative_base':
            return True
        if isinstance(node, ast.ClassDef):
            for b in node.bases:
                bname = b.attr if isinstance(b, ast.Attribute) else b.id if isinstance(b, ast.Name) else None
                if bname == 'DeclarativeBase':
                    return True
        if isinstance(node, ast.Call) and _sqlalchemy_call_name(node) in _SQLALCHEMY_COLUMN_CALLS:
            has_column_call = True
        elif ((isinstance(node, ast.Assign) and len(node.targets) == 1
               and isinstance(node.targets[0], ast.Name) and node.targets[0].id == '__tablename__')
              or (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                  and node.target.id == '__tablename__')):
            has_tablename = True
    return has_tablename and has_column_call


def parse_sqlalchemy(root):
    """Static AST parse of a --models root recognised as SQLAlchemy: a single
    .py file, or a directory of .py files (venv/site-packages/migrations/etc.
    excluded — see _SQLALCHEMY_SKIP_DIRS). Returns (tables, warnings); a
    concrete model class with no resolvable __tablename__ is kept (not
    silently dropped — D7) under a to_snake(classname) fallback, with a
    file:line warning naming the guess, same philosophy as rails_schema.py.

    Two passes, same shape as parse_django: pass 1 collects every class
    definition (bases, __tablename__/__abstract__, Column/mapped_column/
    relationship field calls) plus every module-level `Table(...)` variable
    (for relationship(secondary=<var>) resolution) and every
    declarative_base() variable (for base-class resolution); pass 2 builds
    each concrete class's columns and associations, needing the completed
    class->tablename map (relationship targets) and each class's own FK
    targets (association dedup, see below)."""
    warnings = []
    classes = {}       # class name -> {bases, tablename, abstract, fields, file, lineno}
    table_vars = {}    # variable name -> table name, from `x = Table('name', ...)`
    root_bases = {'DeclarativeBase'}  # + every declarative_base() variable found below

    def const(v):
        return v.value if isinstance(v, ast.Constant) else None

    def assign_target_value(stmt):
        # a single-name Assign OR AnnAssign with a value — the two shapes a
        # `foo = Column(...)` / `foo: Mapped[int] = mapped_column(...)` /
        # `__tablename__ = "x"` line can take. The AnnAssign's own annotation
        # comes back as the third element: in the 2.0 style SQLAlchemy's docs
        # now lead with, `Mapped[int]` / `Mapped[list["Item"]]` is where the
        # type and the relationship target live, because the call beside it
        # (`mapped_column()`, `relationship()`) often carries neither.
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)):
            return stmt.targets[0].id, stmt.value, None
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            return stmt.target.id, stmt.value, stmt.annotation
        return None, None, None

    for path in _sqlalchemy_files(root):
        try:
            tree = ast.parse(path.read_text(encoding='utf-8', errors='replace'))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            name, value, _ = assign_target_value(node)
            if name is None or not isinstance(value, ast.Call):
                continue
            fname = _sqlalchemy_call_name(value)
            if fname == 'declarative_base':
                root_bases.add(name)
            elif (fname == 'Table' and value.args and isinstance(value.args[0], ast.Constant)
                  and isinstance(value.args[0].value, str)):
                table_vars[name] = value.args[0].value
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [b.attr if isinstance(b, ast.Attribute) else
                     b.id if isinstance(b, ast.Name) else '' for b in node.bases]
            tablename, abstract, fields, table_args_fks = None, False, [], []
            for stmt in node.body:
                fname_, value, annotation = assign_target_value(stmt)
                if (fname_ is None and isinstance(stmt, ast.AnnAssign)
                        and stmt.value is None and isinstance(stmt.target, ast.Name)
                        and isinstance(stmt.annotation, ast.Subscript)
                        and _annotation_name(stmt.annotation.value) == 'Mapped'):
                    # annotation-only `name: Mapped[str]` (2.0 style, no
                    # mapped_column()): a column unless its type turns out to
                    # be a mapped class/collection — decided in pass 2, once
                    # every class name is known
                    fields.append({'kind': 'column', 'name': stmt.target.id, 'call': None,
                                   'annotation': stmt.annotation, 'lineno': stmt.lineno})
                    continue
                if fname_ is None:
                    continue
                if fname_ == '__tablename__' and isinstance(value, ast.Constant) and isinstance(value.value, str):
                    tablename = value.value
                elif fname_ == '__abstract__' and isinstance(value, ast.Constant):
                    abstract = bool(value.value)
                elif fname_ == '__table_args__':
                    # ForeignKeyConstraint([...], [...]) here is not read: note
                    # it (pass 2 knows the table name) rather than drop it silently
                    for el in ast.walk(value):
                        if (isinstance(el, ast.Call)
                                and _sqlalchemy_call_name(el) == 'ForeignKeyConstraint'):
                            cols_node = el.args[0] if el.args else None
                            names = ([e.value for e in cols_node.elts
                                      if isinstance(e, ast.Constant)]
                                     if isinstance(cols_node, (ast.List, ast.Tuple)) else [])
                            table_args_fks.append((names, el.lineno))
                elif isinstance(value, ast.Call):
                    call_name = _sqlalchemy_call_name(value)
                    if call_name in _SQLALCHEMY_COLUMN_CALLS:
                        fields.append({'kind': 'column', 'name': fname_, 'call': value,
                                       'annotation': annotation, 'lineno': stmt.lineno})
                    elif call_name == 'relationship':
                        fields.append({'kind': 'relationship', 'name': fname_, 'call': value,
                                       'annotation': annotation, 'lineno': stmt.lineno})
            # a class name collision across two files (globally keyed, unlike
            # parse_django's per-app namespacing — SQLAlchemy has no
            # equivalent app boundary) silently keeps the last one parsed;
            # narrow enough not to special-case for a single-project overlay.
            classes[node.name] = {'bases': bases, 'tablename': tablename, 'abstract': abstract,
                                  'fields': fields, 'file': str(path), 'lineno': node.lineno,
                                  'table_args_fks': table_args_fks}

    # `class Base(DeclarativeBase): pass` (the 2.0-style app-defined base) is
    # a declarative BASE, not a model: no __tablename__, no columns or
    # relationships of its own. Promote such a class (transitively — a base
    # can subclass another base) into root_bases so its subclasses still
    # resolve as models, instead of letting the D7 fallback below fabricate a
    # phantom to_snake('Base') table for the base itself.
    changed = True
    while changed:
        changed = False
        for name, c in classes.items():
            if (name not in root_bases and not c['tablename'] and not c['fields']
                    and any(b in root_bases for b in c['bases'])):
                root_bases.add(name)
                changed = True

    # a class is a model if any base (transitively, by bare name) resolves to
    # a recognised declarative base — mirrors parse_django's model_keys walk.
    # A class that IS a recognised base (root_bases, incl. the promotion
    # above) is never itself a model.
    model_keys, changed = set(), True
    while changed:
        changed = False
        for name, c in classes.items():
            if name in model_keys or name in root_bases:
                continue
            if (any(b in root_bases for b in c['bases'])
                    or any(b in model_keys for b in c['bases'])):
                model_keys.add(name)
                changed = True

    def merged_fields(name, seen=None):
        # inherit fields from every base class we parsed, whether or not it
        # is itself a recognised model — this covers both an `__abstract__ =
        # True` declarative base AND a plain (non-Base) mixin class, since
        # SQLAlchemy code commonly uses both patterns to share columns
        seen = seen if seen is not None else set()
        if name not in classes or name in seen:
            return []
        seen.add(name)
        out = []
        for b in classes[name]['bases']:
            out.extend(merged_fields(b, seen))
        out.extend(classes[name]['fields'])
        return out

    # concrete = has a real table: `__abstract__` classes never get one (pure
    # column donors); everything else either names __tablename__ or, if it's
    # a recognised model missing one, falls back to to_snake(classname) with
    # a warning (D7 — never silently dropped) — a plain mixin that is
    # neither abstract-flagged nor a recognised model subclass is not a table
    # either (it only ever contributes fields via merged_fields above)
    table_of, concrete = {}, []
    for name, c in classes.items():
        if c['abstract']:
            continue
        if c['tablename']:
            table_of[name] = c['tablename']
            concrete.append(name)
        elif name in model_keys:
            table_of[name] = to_snake(name)
            concrete.append(name)
            warnings.append(f"{c['file']}:{c['lineno']}: model class {name!r} has no "
                            f"__tablename__ — using {table_of[name]!r}")

    for name in concrete:
        for names, lineno in classes[name]['table_args_fks']:
            what = (f"composite foreign key ({', '.join(names)})" if len(names) > 1
                    else f"ForeignKeyConstraint ({', '.join(names) or '?'})")
            warnings.append(
                f"{classes[name]['file']}:{lineno}: table {table_of[name]!r} {what} in "
                f"__table_args__ is ignored; composite FKs are not yet supported "
                f"(declare single-column ForeignKey(...) on the column to show an edge)")

    def call_type_name(node):
        if isinstance(node, ast.Call):
            return _sqlalchemy_call_name(node)
        if isinstance(node, ast.Attribute):
            return node.attr
        if isinstance(node, ast.Name):
            return node.id
        return None

    def coarse_type(node):
        name = call_type_name(node)
        return None if name is None else SQLALCHEMY_TYPES.get(name, name.lower())

    def parse_col_call(call):
        # Column/mapped_column's positional args: an optional leading string
        # (physical column name override), an optional type (Name/Call/
        # Attribute), and an optional ForeignKey(...) call — any order after
        # the leading name, so classify each by shape rather than position
        physical, type_node, fk_call = None, None, None
        for a in call.args:
            if (isinstance(a, ast.Constant) and isinstance(a.value, str)
                    and physical is None and type_node is None and fk_call is None):
                physical = a.value
            elif isinstance(a, ast.Call) and _sqlalchemy_call_name(a) == 'ForeignKey':
                fk_call = a
            elif type_node is None and isinstance(a, (ast.Call, ast.Name, ast.Attribute)):
                type_node = a
        kw = {k.arg: k.value for k in call.keywords if k.arg}
        return physical, type_node, fk_call, kw

    def fk_target_table(fk_call):
        # ForeignKey('table.col') / ForeignKey('schema.table.col') — always a
        # dotted string in statically-analysable code; the target table is
        # the second-to-last segment (no class->table resolution needed,
        # unlike Rails/Django: this already names the physical table)
        if fk_call.args and isinstance(fk_call.args[0], ast.Constant) and isinstance(fk_call.args[0].value, str):
            parts = fk_call.args[0].value.split('.')
            if len(parts) >= 2:
                return parts[-2] or None
            return parts[0] or None
        return None

    def resolve_rel_target(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return table_of.get(node.value.split('.')[-1])
        if isinstance(node, ast.Name):
            return table_of.get(node.id)
        if isinstance(node, ast.Attribute):
            return table_of.get(node.attr)
        return None

    def resolve_secondary(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return table_vars.get(node.id)
        return None

    tables = {}
    for name in concrete:
        tname = table_of[name]
        fields = merged_fields(name)
        cols, assocs, pk, fk_targets = [], [], None, set()
        for f in fields:
            if f['kind'] != 'column':
                continue
            if f['call'] is None:
                a_name, a_coll, _ = _unwrap_mapped_annotation(f.get('annotation'))
                if a_name is None or a_coll or a_name in classes:
                    continue  # a relationship-style annotation, not a column
                physical, type_node, fk_call, kw = None, None, None, {}
            else:
                physical, type_node, fk_call, kw = parse_col_call(f['call'])
            col_name = physical or f['name']
            primary = bool(const(kw.get('primary_key')))
            if primary:
                # composite PK: every primary column, in declaration order
                pk = col_name if pk is None else (
                    [pk, col_name] if isinstance(pk, str) else pk + [col_name])
            ann_name, ann_collection, ann_optional = _unwrap_mapped_annotation(f.get('annotation'))
            # In the 2.0 style the annotation, not a keyword, is what declares
            # nullability: `Mapped[str]` is NOT NULL, `Mapped[Optional[str]]`
            # (or `str | None`) is nullable. An explicit nullable= still wins,
            # and a column with no readable annotation keeps the pre-2.0
            # default of nullable-unless-PK.
            if 'nullable' in kw:
                nullable = bool(const(kw['nullable']))
            elif ann_name is not None:
                nullable = ann_optional
            else:
                nullable = not primary
            if type_node is not None:
                ctype = coarse_type(type_node) or ''
            elif ann_name is not None and not ann_collection:
                # annotation-only mapped_column(): resolve the type from
                # `Mapped[...]`. An unrecognised name (a custom type, an Enum
                # class) passes through lowercased, same as an unrecognised
                # SQLAlchemy type name does in coarse_type. A collection
                # annotation is skipped deliberately — `Mapped[list[str]]` is
                # an ARRAY/JSON column, not a string one.
                ctype = SQLALCHEMY_ANNOTATION_TYPES.get(ann_name, ann_name.lower())
            else:
                # no explicit type: a bare FK column infers its type from the
                # referenced PK, almost always an integer surrogate key —
                # same bigint default parse_django backfills for its FK
                # columns; a genuinely typeless, FK-less column is a static-
                # analysis blind spot (real SQLAlchemy requires one or the
                # other) and gets '' rather than a guess
                ctype = 'bigint' if fk_call is not None else ''
            cols.append({'name': col_name, 'type': ctype, 'nullable': nullable, 'primary': primary})
            if fk_call is not None:
                target = fk_target_table(fk_call)
                if target:
                    fk_targets.add(target)
                    unique = bool(const(kw.get('unique')))
                    # a friendlier name than the raw column attribute (`user`,
                    # not `user_id`) when it ends with the conventional
                    # suffix — same stem infer_fk_associations (base.py) uses
                    assoc_name = f['name'][:-3] if f['name'].endswith('_id') else f['name']
                    assocs.append({'type': 'has_one' if unique else 'belongs_to',
                                   'name': assoc_name, 'target': target, 'foreign_key': col_name})
        for f in fields:
            if f['kind'] != 'relationship':
                continue
            call = f['call']
            kw = {k.arg: k.value for k in call.keywords if k.arg}
            ann_name, ann_collection, _ = _unwrap_mapped_annotation(f.get('annotation'))
            target = resolve_rel_target(call.args[0]) if call.args else None
            if target is None and ann_name is not None:
                # 2.0 style: `items: Mapped[list["Item"]] = relationship()` —
                # the call has no target argument at all, the annotation is
                # the only place the target class appears. Without this the
                # whole association was dropped silently.
                target = table_of.get(ann_name)
            if target is None:
                continue  # unresolvable target (dynamic/external class) — keep silent, same as parse_django
            if 'secondary' in kw:
                a = {'type': 'has_and_belongs_to_many', 'name': f['name'], 'target': target}
                thr = resolve_secondary(kw['secondary'])
                if thr:
                    a['through'] = thr
                assocs.append(a)
                continue
            if 'remote_side' in kw:
                # the many-to-one side of a self-reference, aliasing the FK
                # column's own belongs_to already appended above — creating
                # an edge here too would double it
                continue
            if target != tname and target in fk_targets:
                # this class already declared its own ForeignKey to the same
                # target table (e.g. `user_id = Column(ForeignKey('users.id'))`
                # next to `user = relationship('User')`) — the relationship()
                # call is just a Python-side handle onto that same edge, not a
                # second one (Fable's dedup requirement). Excluded when
                # target == tname: a self-referencing table's OWN fk_targets
                # always contains its own name, which would otherwise also
                # swallow the genuine inverse collection (e.g. `children`)
                continue
            uselist = const(kw.get('uselist'))
            if uselist is not None:
                card = 'has_many' if uselist else 'has_one'
            elif ann_name is not None:
                # the 2.0 annotation states the cardinality outright:
                # `Mapped[list["Item"]]` is to-many, `Mapped["User"]` is scalar
                card = 'has_many' if ann_collection else 'has_one'
            else:
                card = 'has_many'
            assocs.append({'type': card, 'name': f['name'], 'target': target})
        if pk is None:  # SQLAlchemy has no implicit PK; mirror parse_django's own bigint backfill for consistency
            pk = 'id'
            cols.insert(0, {'name': 'id', 'type': 'bigint', 'nullable': False, 'primary': True})
        tables[tname] = {'columns': cols, 'associations': assocs, 'primary_key': pk}
    return tables, warnings


def sqlalchemy_provider(root):
    """ProviderResult for a resolved SQLAlchemy --models root. Retains columns,
    same as django_provider/prisma_provider."""
    tables, warnings = parse_sqlalchemy(root)
    return make_provider_result('framework', 'sqlalchemy', tables,
                                location=str(root), warnings=warnings)

@register_overlay
class SQLAlchemyOverlay(FrameworkOverlay):
    """A SQLAlchemy declarative-models input: a single .py file, or a
    directory of .py files, containing at least one recognisable declarative
    model (see _looks_like_sqlalchemy). Retains columns. Runs after Rails/
    Django/Prisma (priority 4) since its detection signals are the loosest
    of the four (plain .py files, no distinguishing marker file like
    manage.py or schema.prisma)."""
    name = 'sqlalchemy'
    priority = 4
    expects = ('a single .py file or a directory of .py files declaring at least one '
               'SQLAlchemy declarative model (declarative_base()/DeclarativeBase, or '
               '__tablename__ together with Column()/mapped_column())')

    def detect(self, root):
        if root.is_file() and root.suffix != '.py':
            return False
        if not root.is_file() and not root.is_dir():
            return False
        for p in _sqlalchemy_files(root):
            try:
                tree = ast.parse(p.read_text(encoding='utf-8', errors='replace'))
            except SyntaxError:
                continue
            if _looks_like_sqlalchemy(tree):
                return True
        return False

    def build(self, root, table_map):
        return sqlalchemy_provider(root)
# ---------------------------------------------------------------------------
# Rails db/schema.rb parser — static text analysis, NO Ruby execution (D7).
#
# schema.rb is Rails' generated, canonical dump of the live database as Ruby
# DSL calls (create_table/t.<type>/add_foreign_key/...). It is always
# machine-generated in a narrow, predictable shape (one statement per
# physical line), so a line-oriented state machine — outside / inside a
# `create_table ... do |t|` block — plus a small Ruby-literal parser for each
# statement's argument list is enough to read it faithfully without ever
# `eval`-ing Ruby. Anything the parser can't identify or parse as a literal
# is a warning, never a silent drop (§ "NEVER silently drop an unrecognized
# construct").
# ---------------------------------------------------------------------------
_SCHEMA_COLUMN_TYPES = {
    'string', 'text', 'integer', 'bigint', 'float', 'decimal', 'numeric',
    'datetime', 'timestamp', 'time', 'date', 'boolean', 'binary', 'blob',
    'json', 'jsonb', 'uuid', 'inet',
    # PostgreSQL adapter (ActiveRecord's own define_column_methods list)
    'bigserial', 'serial', 'bit', 'bit_varying', 'cidr', 'citext', 'daterange',
    'hstore', 'interval', 'int4range', 'int8range', 'ltree', 'macaddr', 'money',
    'numrange', 'oid', 'point', 'line', 'lseg', 'box', 'path', 'polygon',
    'circle', 'tsrange', 'tstzrange', 'tsvector', 'xml', 'timestamptz', 'enum',
    # MySQL adapter
    'tinyblob', 'mediumblob', 'longblob', 'tinytext', 'mediumtext', 'longtext',
    'unsigned_integer', 'unsigned_bigint',
    # pgvector (registered by the `neighbor` gem)
    'vector', 'halfvec', 'sparsevec',
}
# rails type -> IR type, for DSL names SQL_TYPES (DB type names) doesn't know
_RAILS_ONLY_TYPES = {
    'timestamptz': 'datetime', 'tinytext': 'text', 'tinyblob': 'binary',
    'mediumblob': 'binary', 'unsigned_integer': 'integer', 'unsigned_bigint': 'bigint',
}
_COLUMN_IGNORED_OPTS = {'collation', 'charset', 'size', 'enum_type', 'type', 'as', 'stored'}
_COLUMN_RECOGNIZED_OPTS = {'null', 'default', 'comment', 'limit', 'precision', 'scale',
                           'array', 'unsigned'} | _COLUMN_IGNORED_OPTS
_CREATE_TABLE_IGNORED_OPTS = {'force', 'charset', 'collation', 'options', 'if_not_exists'}
_CREATE_TABLE_RECOGNIZED_OPTS = {'id', 'primary_key', 'comment', 'default'} | _CREATE_TABLE_IGNORED_OPTS
_REFERENCE_RECOGNIZED_OPTS = {'type', 'null', 'polymorphic', 'index', 'foreign_key'}
_INDEX_RECOGNIZED_OPTS = {'name', 'unique', 'where', 'using', 'order', 'opclass', 'include',
                          'nulls_not_distinct', 'length', 'type', 'comment', 'enabled',
                          'deferrable'}
_ADD_FK_IGNORED_OPTS = {'primary_key', 'name', 'on_delete', 'on_update', 'validate', 'deferrable'}
_ADD_FK_RECOGNIZED_OPTS = {'column'} | _ADD_FK_IGNORED_OPTS

_SCHEMA_HEADER_RE = re.compile(r'^ActiveRecord::Schema(\[[^\]]*\])?\.define\(.*\)\s*do$')
_CREATE_TABLE_RE = re.compile(r'^create_table\s+(?P<args>.+?)\s+do\s*\|\s*t\s*\|$')
_T_CALL_RE = re.compile(r'^t\.(?P<method>\w+)\b\s*(?P<args>.*)$')
_ADD_INDEX_RE = re.compile(r'^add_index\s+(?P<args>.+)$')
_ADD_FK_RE = re.compile(r'^add_foreign_key\s+(?P<args>.+)$')
_IGNORED_TOP_LEVEL_RE = re.compile(r'^(enable_extension|create_schema|create_enum|add_check_constraint)\b')
# `default: -> { "now()" }` — how the dumper writes a SQL-expression default
_SQL_LAMBDA_RE = re.compile(r'^->\s*\{\s*("(?:[^"\\]|\\.)*")\s*\}$', re.S)
_OPT_KEY_RE = re.compile(r'^([A-Za-z_]\w*):\s*(.*)$', re.S)

_DYNAMIC = object()  # sentinel: this token couldn't be parsed as a Ruby literal

# plural -> singular, for the FK-column-name inflector below (the inverse of
# frameworks/base.py's IRREGULAR, which is singular -> plural)
_IRREGULAR_SINGULAR = {plural: singular for singular, plural in IRREGULAR.items()}


def _singularize_candidates(word):
    """Plausible singular forms of `word`, best guess first. Plural endings are
    ambiguous (purchases -> purchase, statuses -> status, boxes -> box), so
    callers that can check a candidate against real data (add_foreign_key's
    default column) try them in order; _singularize() takes the first."""
    if not word:
        return [word]
    if word in _IRREGULAR_SINGULAR:
        return [_IRREGULAR_SINGULAR[word]]
    if word.endswith('movies'):
        return [word[:-1]]
    if word.endswith(('series', 'species')):
        return [word]
    cands = []
    if word.endswith('ies'):
        cands += [word[:-3] + 'y', word[:-1]]
    elif word.endswith('zzes'):
        cands += [word[:-3], word[:-2], word[:-1]]
    elif re.search(r'(ss|x|ch|sh|us|is)es$', word):
        cands += [word[:-2], word[:-1]]
    elif word.endswith('es'):
        # -ses/-zes/-oes/-ees...: the 'e' usually belongs to the stem
        # (purchases, courses, sizes, releases); -oes/-ses stems without it
        # (heroes, buses) come second
        cands += [word[:-1], word[:-2]]
    elif word.endswith('s') and not word.endswith('ss'):
        cands += [word[:-1]]
    else:
        cands += [word]
    out = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


def _singularize(word):
    """Minimal singularizer, used ONLY to compute add_foreign_key's default
    column name (`<to_table singular>_id` — there is no general singularize
    helper elsewhere in the codebase, pluralize() only goes one way)."""
    return _singularize_candidates(word)[0]


# ---------------------------------------------------------------------------
# Ruby literal / call-argument parsing (D7's "Ruby literal parsing helper")
# ---------------------------------------------------------------------------
def _strip_comment(line):
    """Cut a line at its first `#` that is outside a quoted string — quote-
    aware so a comment/default string containing '#' (e.g. comment: "a #tag")
    is never truncated."""
    quote, i, n = None, 0, len(line)
    while i < n:
        c = line[i]
        if quote:
            if c == '\\' and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in '\'"':
            quote = c
            i += 1
            continue
        if c == '#':
            return line[:i]
        i += 1
    return line


def _unescape_ruby_string(inner, quote):
    """Undo Ruby string escaping for the quote character, backslash, \\n, \\t
    — the escapes realistically found in a generated schema.rb's string
    literals (table/column names, comments, string defaults)."""
    out, i, n = [], 0, len(inner)
    while i < n:
        c = inner[i]
        if c == '\\' and i + 1 < n:
            nc = inner[i + 1]
            if nc in (quote, '\\'):
                out.append(nc)
            elif nc == 'n':
                out.append('\n')
            elif nc == 't':
                out.append('\t')
            else:
                out.append(nc)
            i += 2
            continue
        out.append(c)
        i += 1
    return ''.join(out)


def _parse_ruby_value(tok):
    """Parse one Ruby literal token: string, symbol, int, float, true/false/
    nil, a `[...]` array of the same, or a `{...}` hash of known option
    shapes (D7). Returns `_DYNAMIC` for anything else (a method call, a
    lambda, an interpolated string, ...) — the caller decides what to skip."""
    tok = tok.strip()
    if not tok:
        return _DYNAMIC
    if tok in ('true', 'false'):
        return tok == 'true'
    if tok == 'nil':
        return None
    if len(tok) >= 2 and tok[0] in '\'"' and tok[-1] == tok[0]:
        return _unescape_ruby_string(tok[1:-1], tok[0])
    if tok.startswith(':'):
        rest = tok[1:]
        if len(rest) >= 2 and rest[0] in '\'"' and rest[-1] == rest[0]:
            return _unescape_ruby_string(rest[1:-1], rest[0])
        if re.fullmatch(r'\w+', rest):
            return rest
        return _DYNAMIC
    sql = _SQL_LAMBDA_RE.match(tok)
    if sql:
        return _unescape_ruby_string(sql.group(1)[1:-1], '"')
    if re.fullmatch(r'-?\d+', tok):
        return int(tok)
    if re.fullmatch(r'-?\d+\.\d+', tok):
        return float(tok)
    if tok.startswith('[') and tok.endswith(']'):
        vals = []
        for it in _split_top_level(tok[1:-1]):
            v = _parse_ruby_value(it)
            if v is _DYNAMIC:
                return _DYNAMIC
            vals.append(v)
        return vals
    if tok.startswith('{') and tok.endswith('}'):
        out = {}
        for it in _split_top_level(tok[1:-1]):
            m = _OPT_KEY_RE.match(it)
            if not m:
                return _DYNAMIC
            v = _parse_ruby_value(m.group(2))
            if v is _DYNAMIC:
                return _DYNAMIC
            out[m.group(1)] = v
        return out
    return _DYNAMIC


def _parse_call_args(args_str):
    """Split a Ruby call's argument list into (positionals, options): a token
    matching `identifier: value` at the top level is an option (key parsed,
    value left as _parse_ruby_value(value) — possibly `_DYNAMIC`); everything
    else is a positional, itself run through _parse_ruby_value."""
    positionals, options = [], {}
    for tok in _split_top_level(args_str):
        # _OPT_KEY_RE anchors on a leading identifier, so a quoted string or
        # symbol token (never starting with a letter/underscore) can't match
        # it and always falls through to positional, even if its contents
        # happen to contain a colon (e.g. a string default "10:30").
        m = _OPT_KEY_RE.match(tok)
        if m:
            options[m.group(1)] = _parse_ruby_value(m.group(2))
        else:
            positionals.append(_parse_ruby_value(tok))
    return positionals, options


def _default_index_name(table, columns):
    return f"index_{table}_on_{'_'.join(columns)}"


def _format_default(value):
    """Lossless, engine-agnostic string form of a parsed Ruby default (D7):
    numbers via str(), strings verbatim, booleans as 'true'/'false' — NOT
    imitating any particular DB engine's default-value spelling."""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value)


# ---------------------------------------------------------------------------
# create_table body — column / reference / timestamps / index statements
# ---------------------------------------------------------------------------
def _ir_type(rails_type):
    return _RAILS_ONLY_TYPES.get(rails_type) or SQL_TYPES.get(rails_type, rails_type)


def _apply_column_opts(col, opts, ctx, line_no, warn, seen_unknown_opts):
    """Apply the recognized {null, default, comment, limit, precision, scale,
    unsigned, array} options onto `col` (mutated), building `sql_type` modifiers as it goes.
    Any other option name warns (deduped per option name per file — D7)."""
    if opts.get('null') is False:
        col['nullable'] = False
    if 'default' in opts:
        val = opts['default']
        if val is _DYNAMIC:
            warn(line_no, f'dynamic default ({ctx}) — attribute skipped')
        elif val is not None:
            col['default'] = _format_default(val)
    if 'comment' in opts and isinstance(opts['comment'], str):
        col['comment'] = opts['comment']
    mods = []
    if 'limit' in opts and isinstance(opts['limit'], int):
        mods.append(str(opts['limit']))
    elif 'precision' in opts and isinstance(opts['precision'], int):
        if 'scale' in opts and isinstance(opts['scale'], int):
            mods.append(f"{opts['precision']},{opts['scale']}")
        else:
            mods.append(str(opts['precision']))
    if mods:
        col['sql_type'] = f"{col['sql_type']}({','.join(mods)})"
    if opts.get('unsigned') is True:
        col['sql_type'] += ' unsigned'
    if opts.get('array') is True:
        col['sql_type'] += '[]'
    for key in opts:
        if key not in _COLUMN_RECOGNIZED_OPTS and key not in seen_unknown_opts:
            seen_unknown_opts.add(key)
            warn(line_no, f'unknown option {key!r} ({ctx}) — ignored')


def _handle_column_stmt(rails_type, args, line_no, table, warn, seen_unknown_opts):
    positionals, opts = _parse_call_args(args)
    if not positionals or positionals[0] is _DYNAMIC or not isinstance(positionals[0], str):
        warn(line_no, f"unparseable column name for t.{rails_type} — column skipped")
        return
    name = positionals[0]
    nullable = opts.get('null') is not False
    sql_type, extra = rails_type, None
    if rails_type == 'column':
        # t.column "status", "enum('a','b')" — a type with no DSL method of its
        # own is dumped as its raw SQL type
        if len(positionals) < 2 or not isinstance(positionals[1], str):
            warn(line_no, f'unparseable type for t.column {name!r} — column skipped')
            return
        sql_type = positionals[1]
        rails_type = re.split(r'[\s(]', sql_type.strip(), maxsplit=1)[0].lower()
    elif rails_type == 'virtual':
        # generated column: its real type is the type: option
        extra = 'STORED GENERATED' if opts.get('stored') is True else 'VIRTUAL GENERATED'
        if isinstance(opts.get('type'), str):
            sql_type = rails_type = opts['type']
    elif rails_type == 'enum' and isinstance(opts.get('enum_type'), str):
        sql_type = opts['enum_type']
    col = {'name': name, 'type': _ir_type(rails_type),
          'sql_type': sql_type, 'nullable': nullable}
    if extra:
        col['extra'] = extra
    _apply_column_opts(col, opts, f'{rails_type}: {name!r}', line_no, warn, seen_unknown_opts)
    table['columns'].append(col)


def _handle_reference_stmt(method, args, line_no, table, warn, pending_fks):
    positionals, opts = _parse_call_args(args)
    if not positionals or positionals[0] is _DYNAMIC or not isinstance(positionals[0], str):
        warn(line_no, f"unparseable reference name for t.{method} — skipped")
        return
    name = positionals[0]
    for key in opts:
        if key not in _REFERENCE_RECOGNIZED_OPTS:
            warn(line_no, f'unknown option {key!r} (t.{method}: {name!r}) — ignored')
    rails_type = opts.get('type')
    if not isinstance(rails_type, str):
        rails_type = 'bigint'
    nullable = opts.get('null') is not False
    id_col = f'{name}_id'
    table['columns'].append({'name': id_col, 'type': SQL_TYPES.get(rails_type, rails_type),
                             'sql_type': rails_type, 'nullable': nullable})
    polymorphic = opts.get('polymorphic') is True
    index_cols = [id_col]
    if polymorphic:
        type_col = f'{name}_type'
        table['columns'].append({'name': type_col, 'type': 'string',
                                 'sql_type': 'string', 'nullable': nullable})
        index_cols = [type_col, id_col]
        if opts.get('foreign_key'):
            warn(line_no, f"t.{method} {name!r} is polymorphic — "
                          "foreign_key: is ignored (no single target table)")
    index_opt = opts.get('index', True)
    if index_opt is not False:
        unique = isinstance(index_opt, dict) and index_opt.get('unique') is True
        table['indexes'].append({'name': _default_index_name(table['_name'], index_cols),
                                 'columns': index_cols, 'unique': unique})
    fk_opt = opts.get('foreign_key')
    if fk_opt and not polymorphic:
        target = fk_opt['to_table'] if isinstance(fk_opt, dict) and 'to_table' in fk_opt \
            else pluralize(name)
        pending_fks.append({'table': table['_name'], 'column': id_col,
                            'target': target, 'line': line_no,
                            'ref': fk_opt.get('primary_key') if isinstance(fk_opt, dict) else None})


def _handle_timestamps_stmt(args, line_no, table, warn):
    _, opts = _parse_call_args(args)
    nullable = opts.get('null') is True  # default null: false — opposite of a plain column
    for key in opts:
        if key != 'null':
            warn(line_no, f'unknown option {key!r} (t.timestamps) — ignored')
    for col_name in ('created_at', 'updated_at'):
        table['columns'].append({'name': col_name, 'type': 'datetime',
                                 'sql_type': 'datetime', 'nullable': nullable})


def _handle_index_stmt(args, line_no, table, warn, top_level_table_name=None,
                       always_unique=False):
    """Shared by `t.index`, `t.unique_constraint` (Rails 7.1+; backed by a
    unique index, which the dumper then omits from t.index — hence
    `always_unique`) (table param is the enclosing create_table) and
    `add_index` (table param is None; caller resolves `top_level_table_name`
    against the already-parsed tables and passes the fragment, or None if
    unknown)."""
    positionals, opts = _parse_call_args(args)
    if not positionals or positionals[0] is _DYNAMIC:
        warn(line_no, 'unparseable index columns — skipped')
        return
    cols = positionals[0] if isinstance(positionals[0], list) else [positionals[0]]
    if not all(isinstance(c, str) for c in cols):
        warn(line_no, 'unparseable index columns — skipped')
        return
    for key in opts:
        if key not in _INDEX_RECOGNIZED_OPTS:
            warn(line_no, f'unknown option {key!r} (index on {cols}) — ignored')
    tname = top_level_table_name if top_level_table_name is not None else table['_name']
    name = opts.get('name') if isinstance(opts.get('name'), str) else _default_index_name(tname, cols)
    unique = always_unique or opts.get('unique') is True
    index = {'name': name, 'columns': cols, 'unique': unique}
    if unique and opts.get('where') is not None:
        index['_partial'] = True  # same private marker as mysql_ir: never makes an FK 1:1
    table['indexes'].append(index)


_TABLE_STATEMENT_HANDLERS = {
    'timestamps': 'timestamps',
    'index': 'index',
    'unique_constraint': 'unique_constraint',
    # recognized, but the IR has nowhere to put them (nor do the live-DB
    # adapters report them) — not worth a warning per constraint
    'check_constraint': 'ignored',
    'exclusion_constraint': 'ignored',
    'references': 'references',
    'belongs_to': 'references',
}


def _handle_table_body_line(line, line_no, table, warn, pending_fks, seen_unknown_opts):
    """Dispatch one physical line inside a `create_table ... do |t|` block.
    Returns True if `line` closed the table (a bare `end`)."""
    if line == 'end':
        return True
    m = _T_CALL_RE.match(line)
    if not m:
        warn(line_no, f"unknown statement {line!r} — skipped")
        return False
    method, args = m.group('method'), m.group('args')
    if args.startswith('(') and args.endswith(')'):
        args = args[1:-1]
    kind = _TABLE_STATEMENT_HANDLERS.get(method)
    if method in _SCHEMA_COLUMN_TYPES or method in ('column', 'virtual'):
        _handle_column_stmt(method, args, line_no, table, warn, seen_unknown_opts)
    elif kind == 'references':
        _handle_reference_stmt(method, args, line_no, table, warn, pending_fks)
    elif kind == 'timestamps':
        _handle_timestamps_stmt(args, line_no, table, warn)
    elif kind == 'index':
        _handle_index_stmt(args, line_no, table, warn)
    elif kind == 'unique_constraint':
        _handle_index_stmt(args, line_no, table, warn, always_unique=True)
    elif kind == 'ignored':
        pass
    else:
        warn(line_no, f"unsupported column type 't.{method}' — column skipped")
    return False


# ---------------------------------------------------------------------------
# Top-level statements — create_table header, add_index, add_foreign_key
# ---------------------------------------------------------------------------
def _new_table(name):
    return {'_name': name, 'columns': [], 'indexes': [], 'primary_key': None}


def _start_create_table(m, line_no, warn):
    positionals, opts = _parse_call_args(m.group('args'))
    if not positionals or positionals[0] is _DYNAMIC or not isinstance(positionals[0], str):
        warn(line_no, 'unparseable create_table name — table skipped')
        return None
    name = positionals[0]
    table = _new_table(name)
    for key in opts:
        if key not in _CREATE_TABLE_RECOGNIZED_OPTS:
            warn(line_no, f'unknown option {key!r} (create_table {name!r}) — ignored')
    if isinstance(opts.get('comment'), str):
        table['comment'] = opts['comment']
    pk_opt = opts.get('primary_key')
    id_opt = opts.get('id', True)
    if isinstance(pk_opt, list):
        table['primary_key'] = pk_opt   # composite PK — its columns are defined in the body
    elif id_opt is not False:
        pk_name = pk_opt if isinstance(pk_opt, str) else 'id'
        # id: :uuid, or id: { type: :string, limit: 36 } when the key column
        # needs more than a type
        pk_opts = dict(id_opt) if isinstance(id_opt, dict) else {'type': id_opt}
        pk_type = pk_opts.pop('type', None)
        if not isinstance(pk_type, str):
            if pk_type is _DYNAMIC or id_opt is _DYNAMIC:
                warn(line_no, f'unparseable id: option (create_table {name!r}) — '
                              'assuming bigint')
            pk_type = 'bigint'
            table['_implicit_pk'] = True  # see _pk_type_is_known
        if 'default' in opts:
            pk_opts.setdefault('default', opts['default'])
        col = {'name': pk_name, 'type': _ir_type(pk_type), 'sql_type': _ir_type(pk_type),
               'nullable': False, 'primary': True}
        _apply_column_opts(col, pk_opts, f'primary key of {name!r}', line_no, warn, set())
        table['columns'].append(col)
        table['primary_key'] = pk_name
    return table


def _handle_top_level_line(line, line_no, tables, pending_fks, warn):
    if line == 'end' or _SCHEMA_HEADER_RE.match(line) or _IGNORED_TOP_LEVEL_RE.match(line):
        return
    m = _ADD_INDEX_RE.match(line)
    if m:
        tokens = _split_top_level(m.group('args'))
        tname = _parse_ruby_value(tokens[0]) if tokens else _DYNAMIC
        if not isinstance(tname, str):
            warn(line_no, 'unparseable add_index target table — skipped')
            return
        if tname not in tables:
            warn(line_no, f'add_index on unknown table {tname!r} — skipped')
            return
        _handle_index_stmt(', '.join(tokens[1:]), line_no, tables[tname], warn,
                           top_level_table_name=tname)
        return
    m = _ADD_FK_RE.match(line)
    if m:
        positionals, opts = _parse_call_args(m.group('args'))
        if (len(positionals) < 2 or positionals[0] is _DYNAMIC or positionals[1] is _DYNAMIC
                or not isinstance(positionals[0], str) or not isinstance(positionals[1], str)):
            warn(line_no, 'unparseable add_foreign_key arguments — skipped')
            return
        table_name, target = positionals[0], positionals[1]
        for key in opts:
            if key not in _ADD_FK_RECOGNIZED_OPTS:
                warn(line_no, f'unknown option {key!r} (add_foreign_key {table_name!r}, '
                              f'{target!r}) — ignored')
        column = opts.get('column')
        if isinstance(column, list) and column and all(isinstance(c, str) for c in column):
            # composite FK (Rails 7.1+) — same treatment as the live-DB adapters
            if len(column) > 1:
                warn(line_no, f"composite foreign key on {table_name!r} ({', '.join(column)}) "
                              'is shown as one edge per column; composite FKs are not yet '
                              'supported')
            for c in column:
                pending_fks.append({'table': table_name, 'column': c, 'target': target,
                                    'line': line_no, 'group': column,
                                    'ref': opts.get('primary_key')})
            return
        alts = []
        if not isinstance(column, str):
            # Rails 8.1 schema-qualifies names when dumping several PostgreSQL
            # schemas; the default column ignores that prefix
            guesses = _singularize_candidates(target.rsplit('.', 1)[-1])
            column, alts = f'{guesses[0]}_id', [f'{c}_id' for c in guesses[1:]]
        pending_fks.append({'table': table_name, 'column': column, 'target': target,
                            'line': line_no, 'alts': alts, 'ref': opts.get('primary_key')})
        return
    warn(line_no, f"unknown statement {line!r} — skipped")


def _resolve_pending_fks(tables, pending_fks, warn):
    """FK resolution pass (D7), run after the whole file is parsed: turn each
    pending {table, column, target} into a schema_fk association on `table`,
    or warn+skip when the table/target/column doesn't resolve. Dedups
    (table, column, target) so a t.references foreign_key: + a redundant
    add_foreign_key for the same edge produce exactly one association."""
    seen = set()
    for fk in pending_fks:
        tname, col, target, line_no = fk['table'], fk['column'], fk['target'], fk['line']
        if tname not in tables:
            warn(line_no, f'add_foreign_key on unknown table {tname!r} — skipped')
            continue
        if target not in tables:
            warn(line_no, f'foreign key on {tname!r} references unknown table {target!r} '
                          '— skipped')
            continue
        table = tables[tname]
        if not any(c['name'] == col for c in table['columns']):
            # the default (`<singular>_id`) column was a guess — try the other
            # plausible singularizations before giving up
            col = next((a for a in fk.get('alts', ())
                        if any(c['name'] == a for c in table['columns'])), col)
        if not any(c['name'] == col for c in table['columns']):
            warn(line_no, f'foreign key on {tname!r} names column {col!r} which does not '
                          'exist — skipped')
            continue
        key = (tname, col, target)
        if key in seen:
            continue
        seen.add(key)
        assoc_type = 'has_one' if _unique_single_col(table, col) else 'belongs_to'
        name = col[:-3] if col.endswith('_id') else col
        table.setdefault('associations', []).append(
            {'type': assoc_type, 'name': name, 'target': target,
             'foreign_key': col, 'schema_fk': True})
        # private, for --lint: the constraint as written (cf. mysql_ir)
        cols, ref = fk.get('group') or [col], fk.get('ref')
        if ref is None:
            refs = [''] if len(cols) == 1 else [None] * len(cols)
        else:
            refs = ref if isinstance(ref, list) else [ref]
            if len(refs) != len(cols) or not all(isinstance(r, str) for r in refs):
                refs = [None] * len(cols)
        entry = {'columns': list(cols), 'target': target, 'ref_columns': list(refs)}
        if entry not in table.setdefault('_fks', []):
            table['_fks'].append(entry)


def _pk_type_is_known(text, tables):
    """schema.rb leaves out `id:` when the key has the database's default type:
    bigint on MySQL/PostgreSQL, but integer on SQLite and before Rails 5.1. The
    file doesn't name its database, so look for what only the former dump: an
    explicit integer key, a bigint FK to a table without `id:`, or (with the
    versioned header of Rails 7+) an extension or a table charset."""
    if re.search(r'^\s*create_table\b.*\bid: (?::(?:integer|serial)\b|\{ type: :(?:integer|serial)\b)',
                 text, re.M):
        return True
    for t in tables.values():
        types = {c['name']: c.get('type') for c in t['columns']}
        if any(types.get(c) == 'bigint' and tables[fk['target']].get('_implicit_pk')
               for fk in t.get('_fks', []) for c in fk['columns']):
            return True
    return bool(re.search(r'^\s*ActiveRecord::Schema\[', text, re.M) and re.search(
        r'^\s*(?:enable_extension\b|create_table\b.*\b(?:charset|options):)', text, re.M))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def rails_schema_provider(path, given=None):
    """ProviderResult (kind='schema', provider='rails.schema') for a Rails
    db/schema.rb file: columns, primary keys, indexes, and foreign keys,
    parsed by pure text analysis — schema.rb is NEVER executed as Ruby (D7).
    A parser-derived FK becomes an association carrying `schema_fk: True`
    (D2), the schema layer's legacy-style provenance flag, mirroring how the
    live-DB layer marks its own FKs `db_fk: True`.

    `path` is always the resolved Path actually read from disk; `given` is
    the (possibly relative, possibly unresolved) path string to DISPLAY in
    warnings/location — sources.py passes the user's own spelling so a
    warning reads e.g. `db/schema.rb:12: ...` instead of an absolute path
    the user never typed. Defaults to `str(path)` for callers (tests, direct
    use) that don't distinguish the two."""
    display = given if given is not None else str(path)
    text = path.read_text(encoding='utf-8', errors='replace')
    warnings = []

    def warn(line_no, msg):
        warnings.append(f'{display}:{line_no}: {msg}')

    tables = {}
    pending_fks = []
    seen_unknown_col_opts = set()
    current = None  # the in-progress table dict, or None when outside a create_table block
    lines = text.splitlines()

    for line_no, raw in enumerate(lines, 1):
        line = _strip_comment(raw).strip()
        if not line:
            continue
        if current is not None:
            closed = _handle_table_body_line(line, line_no, current, warn, pending_fks,
                                             seen_unknown_col_opts)
            if closed:
                if not current.get('_discard'):
                    tables[current['_name']] = {k: v for k, v in current.items()
                                                if k not in ('_name', '_discard')}
                current = None
            continue
        m = _CREATE_TABLE_RE.match(line)
        if m:
            current = _start_create_table(m, line_no, warn)
            if current is None:
                # unparseable create_table name — still consume the body so its
                # lines don't get misread as top-level statements, but discard it
                current = _new_table('')
                current['_discard'] = True
            continue
        _handle_top_level_line(line, line_no, tables, pending_fks, warn)

    if current is not None:
        warn(len(lines), 'unterminated create_table block at end of file — skipped')

    _resolve_pending_fks(tables, pending_fks, warn)
    if _pk_type_is_known(text, tables):
        for t in tables.values():
            t.pop('_implicit_pk', None)
    return make_provider_result('schema', 'rails.schema', tables,
                                location=display, warnings=warnings)
# ---------------------------------------------------------------------------
# SQL INPUT — typed source `sql`: a .sql file with CREATE TABLE statements
# (pg_dump -s, mysqldump --no-data, sqlite3 .schema, SQL Server scripts, Rails'
# structure.sql, or hand-written DDL).
#
# Pure text analysis: nothing is executed and no SQL library is needed. One
# tolerant reader covers all dialects; anything that isn't schema (INSERT, COPY
# data, functions, views, grants, ...) is skipped silently, while a table part
# that can't be read is skipped WITH a warning.
#
# Authority kind='schema', like db/schema.rb and DBML: a live database wins over
# it, it wins over application code.
#
# src/erdscope/try/sql_ddl.js is a port of this file for the browser page (docs/try.html).
# Change both together: tests/test_sql_input.py compares their results on every
# file in tests/fixture_sql/. The tables of words below and the messages are not
# duplicated — docs/gen_try.py hands them to the JavaScript side as JSON.
# ---------------------------------------------------------------------------

_SQL_TYPE_ALIASES = {  # on top of SQL_TYPES: spellings a catalog never reports
    'int2': 'integer', 'int4': 'integer', 'int8': 'bigint', 'serial4': 'integer',
    'serial8': 'bigint', 'smallserial': 'integer', 'serial2': 'integer', 'bool': 'boolean',
    'timestamptz': 'datetime', 'timetz': 'time', 'time with time zone': 'time',
    'datetime2': 'datetime', 'smalldatetime': 'datetime', 'datetimeoffset': 'datetime',
    'character': 'string', 'bpchar': 'string', 'nvarchar': 'string', 'nchar': 'string',
    'varchar2': 'string', 'nvarchar2': 'string', 'national character varying': 'string',
    'national varchar': 'string', 'tinytext': 'text', 'ntext': 'text', 'clob': 'text',
    'float4': 'float', 'float8': 'float', 'dec': 'decimal', 'number': 'decimal',
    'binary': 'binary', 'varbinary': 'binary', 'tinyblob': 'binary', 'mediumblob': 'binary',
    'uniqueidentifier': 'uuid',
}
_SQL_SERIAL = ['serial', 'serial2', 'serial4', 'serial8', 'smallserial', 'bigserial']
# Words that end a column's type or default (see _sql_stops for the exceptions).
_SQL_STOP = ['NOT', 'NULL', 'DEFAULT', 'PRIMARY', 'UNIQUE', 'REFERENCES', 'CHECK', 'CONSTRAINT',
             'COMMENT', 'COLLATE', 'GENERATED', 'AUTO_INCREMENT', 'AUTOINCREMENT', 'IDENTITY',
             'ON', 'AS', 'KEY', 'CHARACTER', 'CHARSET', 'STORED', 'VIRTUAL', 'PERSISTED',
             'INVISIBLE', 'VISIBLE', 'STORAGE', 'COMPRESSION', 'ENCODE', 'ROWGUIDCOL', 'SPARSE',
             'FIRST', 'AFTER', 'ENABLE', 'DISABLE', 'USING', 'WITH', 'FOR']
# Statements worth keeping the tokens of; the rest (INSERT data, ...) is dropped.
_SQL_KEEP = ['CREATE', 'ALTER', 'COMMENT', 'DROP', 'COPY']
_SQL_ALTER_VERBS = ['ADD', 'DROP', 'ALTER', 'MODIFY', 'CHANGE', 'RENAME', 'OWNER', 'SET', 'RESET',
                    'ENABLE', 'DISABLE', 'VALIDATE', 'ATTACH', 'DETACH', 'CLUSTER', 'INHERIT',
                    'NO', 'REPLICA', 'FORCE', 'CHECK', 'NOCHECK', 'WITH', 'ENGINE', 'COMMENT',
                    'CONVERT', 'AUTO_INCREMENT', 'ORDER', 'PARTITION', 'REBUILD']
_SQL_MESSAGES = {
    'item': '{0}: could not read "{1}" — skipped',
    'unclosed': '{0}: a closing parenthesis is missing',
    'duplicate': 'table {0} is defined more than once — the first definition is used',
    'no_columns': '{0}: created from a query or a type, so its columns are unknown — skipped',
    'no_source': '{0}: {1}, which its columns come from, is not in this file',
    'no_table': '{0} is changed here but not created in this file — skipped',
    'no_column': '{0}: there is no column {1} — skipped',
    'no_target': '{0}.{1} references {2}, which is not in this file — relation skipped',
}

_SQL_HIGH = '\u00a1-\u1fff\u2010-\u2027\u2030-\u2fff\u3001-\ufefe\uff00-\U0010ffff'  # non-ASCII, no spaces
_SQL_MYSQL_RE = re.compile(r'(?:^|[\s(,.])`[^`\n]+`|\bENGINE\s*=|\bAUTO_INCREMENT\b', re.I)


# client commands that take a whole line: GO, DELIMITER, Oracle's /, psql's \\connect
_SQL_LINE_RE = re.compile(r'(?:(?:GO|DELIMITER[^\n]*|/)[ \t]*(?=\r?\n|\Z)|\\[^\n]*)', re.I)
_SQL_COPY_END_RE = re.compile(r'\n\\\.')
_SQL_NEXT_WORD_RE = re.compile(r'\s+(\w+)')


def _sql_token_re(mysql):
    """One alternative per token kind. Only MySQL has `#` comments and backslash
    escapes in ordinary strings (elsewhere 'C:\\' is a complete string)."""
    string = (r"'[^'\\]*(?:(?:\\[\s\S]|'')[^'\\]*)*'" if mysql else r"'[^']*(?:''[^']*)*'")
    return re.compile(
        r'(?P<skip>[\s\ufeff\u200b]+|--[^\n]*|/\*[\s\S]*?(?:\*/|\Z)'
        + (r'|#[^\n]*' if mysql else '') + ')'
        r"|(?P<estr>[eE]'[^'\\]*(?:(?:\\[\s\S]|'')[^'\\]*)*')"
        r"|(?P<str>(?:[nNbBxX]|_[A-Za-z0-9]+[ ]?)?" + string + ')'
        r'|(?P<dollar>(?P<tag>\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$)[\s\S]*?(?P=tag))'
        r'|(?P<qid>"[^"]*(?:""[^"]*)*"|`[^`]*(?:``[^`]*)*`|\[[A-Za-z_' + _SQL_HIGH + r'][^\]\n]*\])'
        r'|(?P<word>[A-Za-z_@#' + _SQL_HIGH + r'][A-Za-z0-9_$@#' + _SQL_HIGH + ']*)'
        r'|(?P<num>[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)'
        r'|(?P<punct>::|[\s\S])')


def _sql_unquote(kind, raw, mysql):
    if kind == 'qid':
        q = raw[-1]
        return raw[1:-1] if q == ']' else raw[1:-1].replace(q + q, q)
    body = raw[raw.index("'") + 1:-1]
    if kind == 'estr' or mysql:
        return re.sub(r"\\([\s\S])|''", lambda m: "'" if m.group(1) is None else
                      {'n': '\n', 't': '\t', 'r': '\r', '0': ''}.get(m.group(1), m.group(1)), body)
    return body.replace("''", "'")


def _sql_statements(text):
    """Yield each statement as a list of tokens {kind, value, up, start, end}:
    `value` is unquoted, `up` is the upper-cased text of an UNQUOTED word (so a
    column named "primary" is never taken for the keyword)."""
    mysql = bool(_SQL_MYSQL_RE.search(text))
    token_re = _sql_token_re(mysql)
    pos, n, depth, stmt, fresh = 0, len(text), 0, [], True  # fresh: at the start of a line
    while pos < n:
        m = _SQL_LINE_RE.match(text, pos) if fresh else None
        if m:
            pos = m.end()
            if stmt:
                yield stmt
            stmt, depth, fresh = [], 0, False
            continue
        m = token_re.match(text, pos)
        kind, raw, start = m.lastgroup, m.group(), pos
        pos = m.end()
        if kind == 'skip':
            fresh = fresh or raw[0] not in '-/#' and '\n' in raw
            continue
        if kind == 'punct' and raw == ';':
            ups = [t['up'] for t in stmt]
            if ups[:1] == ['COPY'] and ('FROM', 'STDIN') in zip(ups, ups[1:]):
                m = _SQL_COPY_END_RE.search(text, pos)  # the rows follow, up to a `\\.` line
                pos = m.end() if m else n
            elif stmt:
                yield stmt
            stmt, depth, fresh = [], 0, False
            continue
        up = raw.upper() if kind == 'word' else raw if kind == 'punct' else ''
        if kind == 'estr' or kind == 'str' or kind == 'qid':
            value = _sql_unquote(kind, raw, mysql)
        else:
            value = raw
        # A statement may also end without `;` (SQL Server, careless pasting).
        if fresh and depth == 0 and stmt and up in ('CREATE', 'ALTER', 'INSERT'):
            following = _SQL_NEXT_WORD_RE.match(text, pos)
            word = following.group(1).upper() if following else ''
            if up == 'CREATE' or (up, word) in (('ALTER', 'TABLE'), ('INSERT', 'INTO')):
                yield stmt
                stmt = []
        fresh = False
        if up == '(':
            depth += 1
        elif up == ')':
            depth -= 1
        if not stmt or stmt[0]['up'] in _SQL_KEEP:
            stmt.append({'kind': 'str' if kind in ('estr', 'dollar') else kind, 'value': value,
                         'up': up, 'start': start, 'end': pos})
    if stmt:
        yield stmt


def _sql_split(toks):
    """Split a token list at its top-level commas; empty parts are dropped."""
    parts, depth, cur = [], 0, []
    for t in toks:
        if t['up'] == '(':
            depth += 1
        elif t['up'] == ')':
            depth -= 1
        if t['up'] == ',' and depth == 0:
            parts.append(cur)
            cur = []
        else:
            cur.append(t)
    parts.append(cur)
    return [p for p in parts if p]


def _sql_close(toks, i):
    """toks[i] is `(`: the index of its `)`, or len(toks) when it is missing."""
    depth = 0
    for j in range(i, len(toks)):
        if toks[j]['up'] == '(':
            depth += 1
        elif toks[j]['up'] == ')':
            depth -= 1
            if depth == 0:
                return j
    return len(toks)


def _sql_up(toks, i):
    return toks[i]['up'] if 0 <= i < len(toks) else ''


def _sql_is_name(toks, i):
    return 0 <= i < len(toks) and toks[i]['kind'] in ('word', 'qid')


def _sql_stops(toks, i):
    """Does toks[i] end the type or default before it?"""
    up, following = _sql_up(toks, i), _sql_up(toks, i + 1)
    if up == 'CHARACTER':
        return following == 'SET'
    if up == 'WITH':
        return following not in ('TIME', 'LOCAL')
    return up in _SQL_STOP


def _sql_name(toks, i):
    """A possibly qualified name at toks[i] -> ((schema, name), next index), or
    (None, i). In server.db.schema.table only the last two parts count."""
    if not (_sql_is_name(toks, i) or i < len(toks) and toks[i]['kind'] == 'str'):
        return None, i
    parts = [toks[i]['value']]
    i += 1
    while _sql_up(toks, i) == '.' and i + 1 < len(toks):
        if toks[i + 1]['up'] != '.':
            parts.append(toks[i + 1]['value'])
            i += 2
        else:
            i += 1  # db..table
    return (parts[-2] if len(parts) > 1 else '', parts[-1]), i


def _sql_skip_if(toks, i, *words):
    """Step over `words` when they come next, in that order."""
    return i + len(words) if all(_sql_up(toks, i + k) == w for k, w in enumerate(words)) else i


def _sql_type(toks, i):
    """The column type at toks[i] -> (coarse type, sql_type, next index)."""
    out, start = '', i
    while i < len(toks) and not _sql_stops(toks, i):
        if _sql_up(toks, i + 1) == '.' and _sql_is_name(toks, i):
            i += 2  # a type's schema: public.status, pg_catalog.int4
            continue
        t = toks[i]
        end = _sql_close(toks, i) if t['up'] == '(' else i
        if t['up'] == '(':
            out += '(' + ','.join(
                ' '.join("'" + x['value'].replace("'", "''") + "'" if x['kind'] == 'str' else x['value']
                         for x in part) for part in _sql_split(toks[i + 1:end])) + ')'
        elif t['kind'] == 'punct':
            out += t['value']
        else:
            joined = out and out[-1] != '['
            out += (' ' if joined else '') + (t['value'].lower() if t['kind'] == 'word' or
                                             t['value'].lower() in SQL_TYPES or
                                             t['value'].lower() in _SQL_TYPE_ALIASES else t['value'])
        i = end + 1
    base = re.sub(r"\((?:[^()']|'[^']*')*\)", '', out)
    base = re.sub(r' (?:unsigned|signed|zerofill|binary)\b', '', base).strip()
    low = base.lower()
    return SQL_TYPES.get(low) or _SQL_TYPE_ALIASES.get(low) or base, out, min(i, len(toks))


def _sql_default(toks, i, text):
    """The default expression at toks[i] -> (value or '', next index)."""
    start = i
    i = _sql_close(toks, i) + 1 if _sql_up(toks, i) == '(' else i + 1
    while i < len(toks) and not _sql_stops(toks, i):
        i = _sql_close(toks, i) + 1 if toks[i]['up'] == '(' else i + 1
    i = min(i, len(toks))
    expr = toks[start:i]
    while len(expr) > 2 and expr[0]['up'] == '(' and _sql_close(expr, 0) == len(expr) - 1:
        expr = expr[1:-1]  # SQL Server: ((0))
    if not expr or expr[0]['up'] == 'NULL':
        return '', i
    if expr[0]['kind'] in ('str', 'qid') and (len(expr) == 1 or expr[1]['up'] == '::'):
        return expr[0]['value'], i  # PostgreSQL: 'draft'::character varying
    return re.sub(r'\s+', ' ', text[expr[0]['start']:expr[-1]['end']]), i


def _sql_index_columns(toks):
    """The inside of an index's parentheses -> (column names, whole): `whole` is
    False when a part is an expression, which has no column to show."""
    cols, whole = [], True
    for part in _sql_split(toks):
        plain = (_sql_is_name(part, 0) or len(part) == 1 and part[0]['kind'] == 'str') and (
            len(part) == 1 or part[1]['kind'] == 'word'
            or part[1]['up'] == '(' and len(part) > 2 and part[2]['kind'] == 'num')
        if plain:
            cols.append(part[0]['value'])
        else:
            whole = False
    return cols, whole


class _SqlReader:
    """Collects tables statement by statement, resolving names only at the end:
    a dump may add keys, and even columns, long after CREATE TABLE."""

    def __init__(self, text):
        self.text = text
        self.tables = []      # in file order
        self.by_name = {}     # lower-case name -> tables, across schemas
        self.ignored = set()  # names known not to be diagram tables (partitions, temp tables)
        self.warnings = []    # (line, message id, args)

    def warn(self, tok, code, *args):
        self.warnings.append((self.text.count('\n', 0, tok['start']) + 1, code, args))

    def find(self, name, near=''):
        """The table for (schema, name): the exact one, else any with that name
        (preferring schema `near`), because schemas are often left out."""
        schema, low = name[0].lower(), name[1].lower()
        same = self.by_name.get(low, [])
        for t in same:
            if t['schema'].lower() == (schema or near.lower()):
                return t
        if schema:
            same = [t for t in same if not t['schema']]
        return same[0] if same else None

    def add_table(self, table):
        self.tables.append(table)
        self.by_name.setdefault(table['name'].lower(), []).append(table)

    def remove_table(self, table):
        self.tables.remove(table)
        self.by_name[table['name'].lower()].remove(table)

    def read(self):
        for toks in _sql_statements(self.text):
            verb = toks[0]['up']
            if verb == 'CREATE':
                self.create(toks)
            elif verb == 'ALTER' and _sql_up(toks, 1) in ('TABLE', 'FOREIGN'):
                self.alter(toks)
            elif verb == 'COMMENT' and _sql_up(toks, 1) == 'ON':
                self.comment(toks)
            elif verb == 'DROP' and _sql_up(toks, 1) == 'TABLE':
                for part in _sql_split(toks[_sql_skip_if(toks, 2, 'IF', 'EXISTS'):]):
                    t = self.find(_sql_name(part, 0)[0] or ('', ''))
                    if t:
                        self.remove_table(t)
        return self

    # ── CREATE ──
    def create(self, toks):
        i, seen = 1, set()
        while i < len(toks) and i < 8 and toks[i]['up'] not in (
                'TABLE', 'INDEX', 'VIEW', '(', 'ON', 'AS'):
            seen.add(toks[i]['up'])
            i += 1
        if _sql_up(toks, i) == 'INDEX':
            self.create_index(toks, i + 1, 'UNIQUE' in seen)
        elif _sql_up(toks, i) == 'TABLE' and not seen - {
                'OR', 'REPLACE', 'GLOBAL', 'LOCAL', 'TEMPORARY', 'TEMP', 'UNLOGGED', 'FOREIGN',
                'EXTERNAL', 'COLUMN', 'ROW'}:
            self.create_table(toks, i + 1, bool(seen & {'TEMPORARY', 'TEMP'}))

        elif _sql_up(toks, i) == 'VIEW':  # a dump may index or alter it later
            name = _sql_name(toks, _sql_skip_if(toks, i + 1, 'IF', 'NOT', 'EXISTS'))[0]
            if name:
                self.ignored.add(name[1].lower())

    def create_table(self, toks, i, temporary):
        i = _sql_skip_if(toks, i, 'IF', 'NOT', 'EXISTS')
        at = toks[min(i, len(toks) - 1)]
        name, i = _sql_name(toks, i)
        if not name:
            return
        if (temporary or name[1].startswith(('#', 'sqlite_'))
                or _sql_up(toks, i) == 'PARTITION'):
            self.ignored.add(name[1].lower())
            return
        known = self.find(name)
        if known and known['schema'].lower() == name[0].lower():
            self.warn(at, 'duplicate', name[1])
            return
        table = {'schema': name[0], 'name': name[1], 'at': at, 'comment': '', 'columns': [],
                 'pk': [], 'indexes': [], 'fks': []}
        if _sql_up(toks, i) == 'LIKE':
            self.copy_columns(table, _sql_name(toks, i + 1)[0], at)
        elif _sql_up(toks, i) != '(' or _sql_up(toks, i + 1) in ('SELECT', 'WITH'):
            self.warn(at, 'no_columns', name[1])
            self.ignored.add(name[1].lower())
            return
        else:
            end = _sql_close(toks, i)
            if end == len(toks):
                self.warn(at, 'unclosed', name[1])
            for item in _sql_split(toks[i + 1:end]):
                self.item(table, item)
            i = end + 1
            while i < len(toks):
                if toks[i]['up'] == 'COMMENT':
                    i = _sql_skip_if(toks, i + 1, '=')
                    if i < len(toks) and toks[i]['kind'] in ('str', 'qid'):
                        table['comment'] = toks[i]['value']
                elif toks[i]['up'] == 'INHERITS' and _sql_up(toks, i + 1) == '(':
                    own, table['columns'] = table['columns'], []
                    for parent in _sql_split(toks[i + 2:_sql_close(toks, i + 1)]):
                        self.copy_columns(table, _sql_name(parent, 0)[0], at)
                    for col in own:
                        self.put_column(table, col)
                i += 1
        self.add_table(table)

    def copy_columns(self, table, name, at):
        source = name and self.find(name, table['schema'])
        if not source:
            self.warn(at, 'no_source', table['name'], name[1] if name else '?')
            return
        for col in source['columns']:
            self.put_column(table, dict(col))

    def create_index(self, toks, i, unique):
        i = _sql_skip_if(toks, i, 'CONCURRENTLY')
        i = _sql_skip_if(toks, i, 'IF', 'NOT', 'EXISTS')
        name = None
        if _sql_up(toks, i) != 'ON':
            name, i = _sql_name(toks, i)
        while i < len(toks) and toks[i]['up'] != 'ON':
            i += 1  # MySQL: CREATE INDEX i USING BTREE ON t (...)
        i = _sql_skip_if(toks, i + 1, 'ONLY')
        target, i = _sql_name(toks, i)
        while i < len(toks) and toks[i]['up'] != '(':
            i += 1
        table = target and self.find(target)
        if not table or i >= len(toks):
            if target and target[1].lower() not in self.ignored:
                self.warn(toks[0], 'no_table', target[1])
            return
        end = _sql_close(toks, i)
        partial = any(t['up'] == 'WHERE' for t in toks[end:])
        self.add_index(table, name[1] if name else '', toks[i + 1:end], unique, toks[i], partial)

    def add_index(self, table, name, toks, unique, at, partial=False):
        cols, whole = _sql_index_columns(toks)
        if cols:
            table['indexes'].append({'name': name, 'columns': cols, 'unique': unique and whole,
                                     'partial': partial, 'at': at})

    # ── the parts of a table: a column, or a key/constraint ──
    def item(self, table, toks):
        i, name, up = 0, '', toks[0]['up']
        if up == 'CONSTRAINT':
            i = 1
            if _sql_is_name(toks, 1) and not (
                    toks[1]['up'] in ('PRIMARY', 'FOREIGN') and _sql_up(toks, 2) == 'KEY'
                    or toks[1]['up'] in ('UNIQUE', 'CHECK') and _sql_up(toks, 2) == '('):
                name, i = toks[1]['value'], 2
            up = _sql_up(toks, i)
        paren = i
        while paren < len(toks) and toks[paren]['up'] != '(':
            paren += 1
        inside = toks[paren + 1:_sql_close(toks, paren)] if paren < len(toks) else []
        if up in ('PRIMARY', 'FOREIGN') and _sql_up(toks, i + 1) == 'KEY' or up == 'UNIQUE':
            if not inside:
                self.warn(toks[0], 'item', table['name'], self.excerpt(toks))
            elif up == 'PRIMARY':
                table['pk'] = _sql_index_columns(inside)[0]
                table['pk_at'] = toks[0]
            elif up == 'UNIQUE':
                i = _sql_skip_if(toks, _sql_skip_if(toks, i + 1, 'KEY'), 'INDEX')
                if not name and i < paren and _sql_up(toks, i) not in (
                        'CLUSTERED', 'NONCLUSTERED', 'USING', 'NULLS'):
                    name = toks[i]['value']
                self.add_index(table, name, inside, True, toks[0])
            else:
                self.foreign_key(table, _sql_index_columns(inside)[0], toks,
                                 _sql_close(toks, paren) + 1, name)
        elif up in ('KEY', 'INDEX', 'FULLTEXT', 'SPATIAL') and inside and (
                inside[0]['kind'] in ('word', 'qid') or inside[0]['up'] == '('):
            # (a column may be NAMED key: `key varchar(255)`)
            while _sql_up(toks, i) in ('KEY', 'INDEX', 'FULLTEXT', 'SPATIAL'):
                i += 1
            name = toks[i]['value'] if i < paren and toks[i]['up'] != 'USING' else name
            self.add_index(table, name, inside, False, toks[0])
        elif up == 'DEFAULT':  # SQL Server: ADD CONSTRAINT df DEFAULT (0) FOR [col]
            value, i = _sql_default(toks, i + 1, self.text)
            col = self.column(table, toks[i + 1]['value']) if i + 1 < len(toks) else None
            if col and value:
                col['default'] = value
        elif up == 'LIKE' and i == 0 and _sql_is_name(toks, 1) and not _sql_stops(toks, 1):
            self.copy_columns(table, _sql_name(toks, 1)[0], toks[0])
        elif toks[0]['up'] == 'CONSTRAINT' or up in ('CHECK', 'EXCLUDE') and inside or (
                up == 'PERIOD' and _sql_up(toks, 1) == 'FOR'):
            pass
        else:
            col = self.read_column(table, toks)
            if col:
                self.put_column(table, col)

    def excerpt(self, toks):
        s = re.sub(r'\s+', ' ', self.text[toks[0]['start']:toks[-1]['end']])
        return s if len(s) <= 60 else s[:57] + '...'

    def column(self, table, name):
        for c in table['columns']:
            if c['name'].lower() == name.lower():
                return c
        return None

    def put_column(self, table, col):
        old = self.column(table, col['name'])
        if old:
            table['columns'][table['columns'].index(old)] = col
        else:
            table['columns'].append(col)

    def read_column(self, table, toks):
        if not (_sql_is_name(toks, 0) or len(toks) > 1 and toks[0]['kind'] == 'str') or (
                len(toks) > 1 and toks[1]['kind'] not in ('word', 'qid')):
            self.warn(toks[0], 'item', table['name'], self.excerpt(toks))
            return None
        name = toks[0]['value']
        ctype, sql_type, i = _sql_type(toks, 1)
        col = {'name': name, 'type': ctype, 'sql_type': sql_type, 'nullable': True,
               'default': '', 'extra': '', 'comment': ''}
        if sql_type.lower() in _SQL_SERIAL:
            col['nullable'], col['extra'] = False, 'auto_increment'
        constraint = ''
        while i < len(toks):
            up, following = toks[i]['up'], _sql_up(toks, i + 1)
            if up == 'NOT':
                col['nullable'] = col['nullable'] and following != 'NULL'
                i += 2
            elif up == 'DEFAULT' and i + 1 < len(toks):
                col['default'], i = _sql_default(toks, i + 1, self.text)
            elif up == 'PRIMARY':
                table['pk'], table['pk_at'] = [name], toks[i]
                i += 2
            elif up == 'UNIQUE':
                table['indexes'].append({'name': constraint, 'columns': [name], 'unique': True,
                                         'partial': False, 'at': toks[i]})
                i += 1
            elif up == 'REFERENCES':
                i = self.foreign_key(table, [name], toks, i, constraint)
            elif up == 'ON':  # ON DELETE SET NULL, ON UPDATE CURRENT_TIMESTAMP(6)
                i += 4 if _sql_up(toks, i + 2) in ('SET', 'NO') else 3
            elif up == 'COMMENT' and i + 1 < len(toks) and toks[i + 1]['kind'] in ('str', 'qid'):
                col['comment'] = toks[i + 1]['value']
                i += 2
            elif up in ('AUTO_INCREMENT', 'AUTOINCREMENT', 'IDENTITY'):
                col['extra'] = 'auto_increment'
                i += 1
            elif up == 'GENERATED':
                i += 3 if following == 'BY' else 2  # GENERATED BY DEFAULT AS IDENTITY
            elif up == 'AS':
                if following != 'IDENTITY':
                    col['extra'] = 'generated'
                i += 1
            elif up == 'CONSTRAINT' and _sql_is_name(toks, i + 1):
                constraint = toks[i + 1]['value']
                i += 2
            elif up in ('COLLATE', 'CHARSET', 'CHARACTER'):
                i += 3 if up == 'CHARACTER' else 2
            elif up == '(':
                i = _sql_close(toks, i) + 1
            else:
                i += 1
        return col

    def foreign_key(self, table, cols, toks, i, name):
        """toks[i] is REFERENCES -> the index after its table and columns."""
        target, j = _sql_name(toks, i + 1) if _sql_up(toks, i) == 'REFERENCES' else (None, i)
        if not target or not cols:
            self.warn(toks[0], 'item', table['name'], self.excerpt(toks))
            return i + 1
        refs = []
        if _sql_up(toks, j) == '(':
            end = _sql_close(toks, j)
            refs = _sql_index_columns(toks[j + 1:end])[0]
            j = end + 1
        table['fks'].append({'name': name, 'columns': cols, 'target': target, 'refs': refs,
                             'at': toks[i]})
        return j

    # ── ALTER TABLE, COMMENT ON ──
    def alter(self, toks):
        i = 3 if _sql_up(toks, 1) == 'FOREIGN' else 2
        i = _sql_skip_if(toks, _sql_skip_if(toks, i, 'IF', 'EXISTS'), 'ONLY')
        name, i = _sql_name(toks, i)
        if not name:
            return
        table = self.find(name)
        while _sql_up(toks, i) == 'WITH':  # SQL Server: WITH CHECK ADD CONSTRAINT ...
            i += 2
        verb = ''
        for part in _sql_split(toks[i:]):
            if part[0]['up'] in _SQL_ALTER_VERBS or verb != 'ADD':
                verb, part = part[0]['up'], part[1:]
            if verb == 'ATTACH':  # pg_dump creates partitions as tables first
                child = _sql_name(part, 1)[0]
                found = child and self.find(child)
                if found:
                    self.ignored.add(child[1].lower())
                    self.remove_table(found)
            if verb not in ('ADD', 'DROP', 'ALTER', 'MODIFY', 'CHANGE', 'RENAME') or not part:
                continue
            if not table:
                if name[1].lower() not in self.ignored:
                    self.warn(toks[0], 'no_table', name[1])
                return
            self.alter_part(table, verb, part)

    def alter_part(self, table, verb, toks):
        named_column = _sql_up(toks, 0) == 'COLUMN' and len(toks) > 1
        i = 1 if named_column else 0
        i = _sql_skip_if(toks, _sql_skip_if(toks, i, 'IF', 'NOT', 'EXISTS'), 'IF', 'EXISTS')
        toks = toks[i:]
        if not toks:
            return
        up = toks[0]['up']
        if verb == 'ADD':
            for item in _sql_split(toks[1:_sql_close(toks, 0)]) if up == '(' else [toks]:
                self.item(table, item)
        elif verb == 'DROP' and not named_column and up in (
                'CONSTRAINT', 'INDEX', 'KEY', 'FOREIGN', 'PRIMARY', 'CHECK'):
            if up == 'PRIMARY':
                table['pk'] = []
            gone = toks[-1]['value'].lower()
            if _sql_up(toks, len(toks) - 1) in ('CASCADE', 'RESTRICT') and len(toks) > 1:
                gone = toks[-2]['value'].lower()
            for key in ('fks', 'indexes'):
                table[key] = [x for x in table[key] if x['name'].lower() != gone]
        elif verb == 'RENAME':
            if up in ('TO', 'AS') and len(toks) > 1:
                at = self.tables.index(table)
                self.remove_table(table)
                table['name'] = _sql_name(toks, 1)[0][1]
                self.add_table(table)
                self.tables.insert(at, self.tables.pop())  # keep its place
            elif len(toks) == 3 and toks[1]['up'] == 'TO':
                self.rename_column(table, toks[0]['value'], toks[2]['value'])
        elif verb == 'MODIFY':
            col = self.read_column(table, toks)
            if col:
                self.put_column(table, col)
        elif verb == 'CHANGE':
            col = self.read_column(table, toks[1:]) if len(toks) > 1 else None
            if col:
                self.rename_column(table, toks[0]['value'], col['name'])
                self.put_column(table, col)
        else:
            col = self.column(table, toks[0]['value'])
            if not col:
                self.warn(toks[0], 'no_column', table['name'], toks[0]['value'])
            elif verb == 'DROP':
                table['columns'].remove(col)
                low = col['name'].lower()
                table['pk'] = [c for c in table['pk'] if c.lower() != low]
                for key in ('fks', 'indexes'):
                    table[key] = [x for x in table[key]
                                  if low not in [c.lower() for c in x['columns']]]
            else:
                self.alter_column(table, col, toks[1:])

    def alter_column(self, table, col, toks):
        a, b, c = _sql_up(toks, 0), _sql_up(toks, 1), _sql_up(toks, 2)
        if a == 'SET' and b == 'DEFAULT' and len(toks) > 2:
            col['default'] = _sql_default(toks, 2, self.text)[0]
        elif a == 'DROP' and b == 'DEFAULT':
            col['default'] = ''
        elif a in ('SET', 'DROP') and b == 'NOT' and c == 'NULL':
            col['nullable'] = a == 'DROP'
        elif a == 'ADD' and b == 'GENERATED':
            col['extra'] = 'auto_increment'
        elif a == 'TYPE' or a == 'SET' and b == 'DATA' or toks and a not in ('SET', 'DROP', 'ADD'):
            start = 1 if a == 'TYPE' else 3 if a == 'SET' else 0
            col['type'], col['sql_type'], i = _sql_type(toks, start)
            if start == 0:  # SQL Server restates the nullability
                col['nullable'] = _sql_up(toks, i) != 'NOT'

    def rename_column(self, table, old, new):
        def renamed(c):
            return new if c.lower() == old.lower() else c
        col = self.column(table, old)
        if col:
            col['name'] = new
            table['pk'] = [renamed(c) for c in table['pk']]
            for x in table['fks'] + table['indexes']:
                x['columns'] = [renamed(c) for c in x['columns']]

    def comment(self, toks):
        kind = _sql_up(toks, 2)
        name, i = _sql_name(toks, 3)
        if kind not in ('TABLE', 'COLUMN') or not name or _sql_up(toks, i) != 'IS' or i + 1 >= len(toks):
            return
        value = toks[i + 1]['value'] if toks[i + 1]['kind'] == 'str' else ''
        if kind == 'TABLE':
            table = self.find(name)
            if table:
                table['comment'] = value
            return
        # COLUMN [schema.]table.column
        parts = [t['value'] for t in toks[3:i] if t['up'] != '.']
        table = len(parts) > 1 and self.find((parts[-3] if len(parts) > 2 else '', parts[-2]))
        col = table and self.column(table, parts[-1])
        if col:
            col['comment'] = value

    # ── the finished IR ──
    def result(self):
        shown = {}
        for t in self.tables:
            clash = len(self.by_name[t['name'].lower()]) > 1
            shown[id(t)] = f"{t['schema']}.{t['name']}" if clash and t['schema'] else t['name']
        out = {}
        for t in self.tables:
            name = shown[id(t)]

            def resolve(cols, at):
                found = []
                for c in cols:
                    col = self.column(t, c)
                    if not col:
                        self.warn(at, 'no_column', name, c)
                        return []
                    found.append(col['name'])
                return found

            pk = resolve(t['pk'], t.get('pk_at'))
            columns = []
            for c in t['columns']:
                if re.match(r'nextval\(', c['default'], re.I):  # how PostgreSQL stores a serial
                    c['default'], c['extra'] = '', 'auto_increment'
                col = {'name': c['name'], 'type': c['type'], 'sql_type': c['sql_type'],
                       'nullable': c['nullable'] and c['name'] not in pk, 'primary': c['name'] in pk}
                for key in ('default', 'extra', 'comment'):
                    if c[key]:
                        col[key] = c[key]
                columns.append(col)
            indexes, seen = [], set()
            for ix in t['indexes']:
                cols = resolve(ix['columns'], ix['at'])
                key = ix['name'] or '\n'.join(cols)
                if not cols or key in seen:
                    continue
                seen.add(key)
                entry = {'columns': cols, 'unique': ix['unique']}
                if ix['name']:
                    entry['name'] = ix['name']
                if ix['partial']:
                    entry['_partial'] = True  # unique only within its WHERE; see mysql_ir
                indexes.append(entry)
            table = {'columns': columns, 'indexes': indexes, 'associations': [],
                     'primary_key': None if not pk else pk[0] if len(pk) == 1 else pk}
            if t['comment']:
                table['comment'] = t['comment']
            single = [pk] + [ix['columns'] for ix in indexes
                             if ix['unique'] and '_partial' not in ix]
            edges = set()
            for fk in t['fks']:
                cols = resolve(fk['columns'], fk['at'])
                target = self.find(fk['target'], t['schema'])
                if not cols:
                    continue
                if not target:
                    if fk['target'][1].lower() not in self.ignored:
                        self.warn(fk['at'], 'no_target', name, cols[0], fk['target'][1])
                    continue
                refs = [self.column(target, r) for r in fk['refs']]
                table.setdefault('_fks', []).append({
                    'columns': cols, 'target': shown[id(target)],
                    'ref_columns': [refs[k]['name'] if k < len(refs) and refs[k] else ''
                                    for k in range(len(cols))]})
                for c in cols:
                    if (c, id(target)) in edges:
                        continue
                    edges.add((c, id(target)))
                    # a column that is unique by itself makes the relation 1:1
                    table['associations'].append({
                        'type': 'has_one' if [c] in single else 'belongs_to',
                        'name': c[:-3] if c.endswith('_id') and len(c) > 3 else c,
                        'target': shown[id(target)], 'foreign_key': c, 'schema_fk': True})
            out[name] = table
        return out


def parse_sql_ddl(text):
    """SQL text -> (tables IR, [(line, message id, args)])."""
    reader = _SqlReader(text).read()
    tables = reader.result()
    return tables, sorted(reader.warnings, key=lambda w: w[0])


def read_sql_text(data):
    """Bytes of a .sql file -> text. SQL Server's tools and PowerShell's `>`
    write UTF-16 with a byte order mark; everything else is UTF-8."""
    if data[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return data.decode('utf-16', errors='replace')
    return data.decode('utf-8', errors='replace')


def sql_provider(path, given=None):
    """ProviderResult (kind='schema', provider='sql') for a .sql file. `given` is
    the path as the user wrote it, for messages."""
    display = given if given is not None else str(path)
    tables, warnings = parse_sql_ddl(read_sql_text(path.read_bytes()))
    return make_provider_result(
        'schema', 'sql', tables, location=display,
        warnings=[f'{display}:{line}: ' + _SQL_MESSAGES[code].format(*args)
                  for line, code, args in warnings])
# ---------------------------------------------------------------------------
# Input sources — InputSpec normalization + source-type registry/dispatch.
#
# Every code-source input (legacy --models, config `models`, and the typed
# config `sources` list) normalizes to a common, ordered list of InputSpec
# dicts, which then run through a small source-type registry to produce the
# ProviderResult layers merge_ir folds. A typed source (config `sources[].type`)
# skips detection entirely and calls the named type's builder directly; an
# untyped source (legacy --models / config `models`) keeps today's
# auto-detection behavior, with ambiguity/ note-worthy detections reported to
# stderr instead of resolved silently.
#
# InputSpec = {'id': str, 'type': str|None, 'path': Path, 'given': str,
#              'allow_empty': bool}
#   type None = auto-detect. `path` is always resolved (expanduser+resolve) —
#   the one filesystem operations use. `given` is the ORIGINAL path string
#   (relative, unresolved, exactly as the user typed/configured it) — the one
#   every user-facing message (warnings, progress lines, Note lines, error
#   messages naming the source) displays, so a relative `./app/models` in the
#   config still reads that way on stderr instead of some long absolute path
#   the user never wrote. `allow_empty` (config sources[].allow_empty,
#   default false) opts a TYPED source out of the empty-result hard error —
#   see _run_typed_spec; untyped sources never read it.
# ---------------------------------------------------------------------------

# Static source-type registry: type name -> builder fn(spec, table_map) ->
# ProviderResult. The '<overlay.name>.models' types (rails.models,
# prisma.models, django.models, and any --adapter overlay's own) are NOT
# listed here — they're derived dynamically from FRAMEWORK_OVERLAYS in
# _source_type_builder/known_source_type_names so a newly-registered overlay
# gets a usable `sources[].type` for free, with no registry edit.
def _rails_schema_type_builder(spec, table_map):
    return rails_schema_provider(spec['path'], given=spec['given'])


def _dbml_type_builder(spec, table_map):
    return dbml_provider(spec['path'], given=spec['given'])


def _mermaid_er_type_builder(spec, table_map):
    return mermaid_er_provider(spec['path'], given=spec['given'])


def _sql_type_builder(spec, table_map):
    return sql_provider(spec['path'], given=spec['given'])


SOURCE_TYPES = {
    'rails.schema': _rails_schema_type_builder,
    'dbml': _dbml_type_builder,
    'mermaid.er': _mermaid_er_type_builder,
    'sql': _sql_type_builder,
}

# Source types whose path must be an existing FILE, not a directory (D4) —
# checked in _run_typed_spec before the builder runs, with a type-specific
# message (a directory is the mistake someone makes when they meant the
# containing project, or copy-pasted a `rails.models` path by habit).
_FILE_SOURCE_TYPES = {'rails.schema': 'a schema.rb file', 'dbml': 'a .dbml file',
                      'mermaid.er': 'a .mmd/.mermaid file', 'sql': 'a .sql file'}


def _models_type_builder(overlay_cls):
    def build(spec, table_map):
        result = overlay_cls().build(spec['path'], table_map)
        return _validated_overlay_result(overlay_cls, result)
    return build


def _source_type_builder(type_name):
    """Resolve a sources[].type name to its builder fn(spec, table_map) ->
    ProviderResult, or None if the name isn't (yet) registered."""
    if type_name in SOURCE_TYPES:
        return SOURCE_TYPES[type_name]
    for cls in FRAMEWORK_OVERLAYS:
        if f'{cls.name}.models' == type_name:
            return _models_type_builder(cls)
    return None


def _validated_overlay_result(overlay_cls, result):
    """Enforce the FrameworkOverlay output contract at every dispatch path."""
    try:
        return validate_provider_result(
            result, f'framework overlay {overlay_cls.name!r}',
            expected_kind='framework', expected_provider=overlay_cls.name)
    except ValueError as e:
        sys.exit(f'Error: invalid output from framework overlay {overlay_cls.name!r}: {e}')


def known_source_type_names():
    """Every currently valid sources[].type value, sorted — the static
    registry, one '<overlay.name>.models' entry per registered
    FrameworkOverlay, and the 'rails.project' macro (D4 — it never reaches
    the dispatch registry itself, since normalize_input_specs expands it
    away first, but it's still a name a user can legitimately declare). Used
    only to build "unknown type" error messages."""
    dynamic = {f'{cls.name}.models' for cls in FRAMEWORK_OVERLAYS}
    return sorted(set(SOURCE_TYPES) | dynamic | {'rails.project'})


def _join_given(root_given, *parts):
    """Join further path segments onto a user-given path STRING for display
    only — never resolved/normalized, so a relative rails.project root like
    `./railsapp` still reads `./railsapp/db/schema.rb` in the expanded
    rails.schema half's own messages, not whatever normalize_input_specs's
    early .resolve() turned the root into."""
    root = root_given.rstrip('/')
    return '/'.join((root, *parts)) if root else '/'.join(parts)


def _expand_rails_project(spec):
    """D4 macro expansion: a `rails.project` source's path is a Rails project
    root, expanded (in place, before dispatch ever sees it) into a
    'rails.schema' spec for root/db/schema.rb and/or a 'rails.models' spec
    for root/app/models — whichever exist. Neither existing is a hard error;
    exactly one existing proceeds with a stderr note naming what was
    skipped (both existing is the common case and stays silent). Messages
    name the paths via the user-given root string (`spec['given']`), not the
    resolved `spec['path']` — see the InputSpec shape note above."""
    sid, root, given_root = spec['id'], spec['path'], spec['given']
    schema_path, models_path = root / 'db' / 'schema.rb', root / 'app' / 'models'
    given_schema = _join_given(given_root, 'db', 'schema.rb')
    given_models = _join_given(given_root, 'app', 'models')
    has_schema, has_models = schema_path.is_file(), models_path.is_dir()
    if not has_schema and not has_models:
        sys.exit(f"Error: source {sid!r}: rails.project found neither {given_schema} "
                 f"nor {given_models} under {given_root}")
    allow_empty = spec.get('allow_empty', False)
    expanded = []
    if has_schema:
        expanded.append({'id': f'{sid}:schema', 'type': 'rails.schema',
                         'path': schema_path, 'given': given_schema,
                         'allow_empty': allow_empty})
    else:
        print(f"Note: source {sid!r}: rails.project found no {given_schema} — "
              "skipping its rails.schema half", file=sys.stderr)
    if has_models:
        expanded.append({'id': f'{sid}:models', 'type': 'rails.models',
                         'path': models_path, 'given': given_models,
                         'allow_empty': allow_empty})
    else:
        print(f"Note: source {sid!r}: rails.project found no {given_models} — "
              "skipping its rails.models half", file=sys.stderr)
    return expanded


def normalize_input_specs(models_list, config_sources, sql_file=None):
    """Build the deterministic, ordered InputSpec list merge_ir's layers come
    from (D4): config `sources` first, in declared order (a `rails.project`
    entry expands in place to its rails.schema/rails.models pair — see
    _expand_rails_project — so it never reaches dispatch as its own type),
    then each legacy --models / config `models` entry (id `models[<i>]`,
    type None — auto-detected at dispatch), preserving their given order.
    Later entries win same-kind merge ties (existing merge rule); CLI
    --models sorting after config `sources` is consistent with "CLI wins
    over config". `sql_file`, a .sql path given in place of the database URL,
    comes first. Each spec keeps the user's original path STRING alongside
    the resolved Path (see the InputSpec shape note above)."""
    specs = []
    if sql_file:
        specs.append({'id': 'sql', 'type': 'sql', 'given': sql_file,
                      'path': Path(sql_file).expanduser().resolve(), 'allow_empty': False})
    for s in config_sources:
        spec = {'id': s['id'], 'type': s['type'], 'given': s['path'],
                'path': Path(s['path']).expanduser().resolve(),
                'allow_empty': bool(s.get('allow_empty'))}
        if spec['type'] == 'rails.project':
            specs.extend(_expand_rails_project(spec))
        else:
            specs.append(spec)
    for i, m in enumerate(models_list):
        specs.append({'id': f'models[{i}]', 'type': None, 'given': m,
                      'path': Path(m).expanduser().resolve(),
                      'allow_empty': False})
    return specs


def run_input_specs(specs, table_map):
    """Dispatch every InputSpec (in order) to its ProviderResult, printing a
    per-source progress line and forwarding every warning the provider
    returns to stderr (D4 — the first real consumer of ProviderResult
    warnings)."""
    results = []
    for spec in specs:
        result = (_run_typed_spec(spec, table_map) if spec['type'] is not None
                  else _run_untyped_spec(spec, table_map))
        for w in result['warnings']:
            print(f'Warning: {w}', file=sys.stderr)
        results.append(result)
    return results


def _run_typed_spec(spec, table_map):
    sid, stype, path, given = spec['id'], spec['type'], spec['path'], spec['given']
    builder = _source_type_builder(stype)
    if builder is None:
        sys.exit(f"Error: source {sid!r}: unknown type {stype!r} "
                 f"(known types: {', '.join(known_source_type_names())})")
    if not path.exists():
        sys.exit(f"Error: source {sid!r}: {given} does not exist")
    if stype in _FILE_SOURCE_TYPES and not path.is_file():
        sys.exit(f"Error: source {sid!r}: {stype} expects {_FILE_SOURCE_TYPES[stype]}, "
                 f"got {given}")
    result = builder(spec, table_map)
    # A typed source that parses NOTHING is almost always a path/type mismatch
    # (e.g. a Prisma project declared as rails.models): the path exists, the
    # named parser runs, finds nothing it recognises, and — without this check
    # — the run would "succeed" with a silently empty layer. Same philosophy
    # as `relations`: being silently ignored is the worst failure mode, so
    # fail loud and name the layout the type wanted. `allow_empty: true` on
    # the source is the explicit opt-in for a genuinely empty input.
    if not result['tables'] and not spec.get('allow_empty'):
        sys.exit(f"Error: source {sid!r}: {stype} found nothing to parse at {given} "
                 f"(expected {_source_type_expects(stype)}). If an empty result is "
                 "intended, set `allow_empty: true` on this source.")
    print(f'Merged {result["source"]["provider"]} {_progress_noun(result)} from {given}',
          file=sys.stderr)
    return result


def _source_type_expects(type_name):
    """Human description of the input layout a sources[].type wants, for the
    empty-result error above: the static registry's types describe themselves
    here; a '<overlay>.models' type quotes the overlay's own `expects`."""
    if type_name == 'rails.schema':
        return 'a db/schema.rb with create_table blocks'
    if type_name == 'dbml':
        return 'a .dbml file with Table blocks'
    if type_name == 'sql':
        return 'a .sql file with CREATE TABLE statements'
    if type_name == 'mermaid.er':
        return 'a .mmd/.mermaid file with an erDiagram (entity blocks and/or relationships)'
    for cls in FRAMEWORK_OVERLAYS:
        if f'{cls.name}.models' == type_name:
            return cls.expects or f'input the {cls.name} overlay can parse'
    return f'input the {type_name} parser can parse'


def _progress_noun(result):
    """D4's per-source progress line uses 'tables' for a schema-kind layer
    (rails.schema's/dbml's contribution is columns/indexes/PK, not code
    semantics) — and, for the same reason, a sketch-kind layer (Mermaid
    input, backlog P5: entity blocks are columns too, not just
    relationships) — and keeps the existing 'associations' wording for
    every other kind (framework layers — tests may match this exact
    phrase)."""
    return 'tables' if result['source']['kind'] in ('schema', 'sketch') else 'associations'


def _run_untyped_spec(spec, table_map):
    """Legacy --models / config `models` auto-detection (today's behavior),
    plus ambiguity reporting (D4b/c): when more than one FrameworkOverlay
    matches, the winner is unchanged (framework_overlay_for's own priority
    order) but now a stderr note names the runner-up(s) and points at
    `sources[].type` as the way to pin it down explicitly."""
    sid, path, given = spec['id'], spec['path'], spec['given']
    if not path.exists():
        sys.exit(f'Error: {given} does not exist')
    if path.is_file() and path.name == 'schema.rb':
        print(f'Note: {given} auto-detected as rails.schema (declare it in config '
              'sources to make this explicit)', file=sys.stderr)
        result = rails_schema_provider(path, given=given)
        print(f'Merged {result["source"]["provider"]} {_progress_noun(result)} from {given}',
              file=sys.stderr)
        return result
    if path.is_file() and path.suffix.lower() == '.sql':
        return _run_typed_spec({**spec, 'type': 'sql'}, table_map)
    matches = framework_overlays_matching(path)
    if not matches:
        model_types = ', '.join(n for n in known_source_type_names() if n.endswith('.models'))
        sys.exit(f'Error: could not detect the code kind at {given} '
                 f'(registered model types: {model_types or "none"}; db/schema.rb and .sql '
                 'files are also auto-detected — declare `sources[].type` in the config to be explicit)')
    winner = matches[0]
    if len(matches) > 1:
        names = ', '.join(c.name for c in matches)
        print(f'Note: {given} matched multiple frameworks ({names}); using {winner.name}. '
              f'Declare sources[].type in the config to override.', file=sys.stderr)
    result = _validated_overlay_result(winner, winner().build(path, table_map))
    print(f'Merged {result["source"]["provider"]} {_progress_noun(result)} from {given}',
          file=sys.stderr)
    return result
# ---------------------------------------------------------------------------
# Provider dispatchers (DB) + config layer construction/validation.
#
# The framework overlays and their dispatcher (framework_provider /
# detect_code_source) live in the frameworks/ package; db_provider dispatches
# through the db/ adapter registry. What remains here is the DB provider seam
# and everything that builds/validates the config layer.
# ---------------------------------------------------------------------------
def _password_free_url(url):
    """Rebuild a connection URL without its password, for a ProviderResult's
    Source.location (§5: location is password-free). Keeps user@host:port/db
    and any ?query (e.g. postgres ?schema=name)."""
    u = urlparse(url)
    netloc = u.hostname or ''
    if u.username:
        netloc = f'{u.username}@{netloc}'
    if u.port:
        netloc = f'{netloc}:{u.port}'
    out = f'{u.scheme}://{netloc}{u.path}'
    return f'{out}?{u.query}' if u.query else out

def db_provider(url):
    """DB ProviderResult (§5). Dispatches on the URL scheme to the registered
    DBAdapter (built-in MySQL/PostgreSQL, or a user adapter loaded via
    --adapter) and packages the IR with a password-free location. The built-in
    adapters delegate to the module-level parse_mysql/parse_postgres, so the
    test harness's monkeypatch of those still applies."""
    scheme = urlparse(url).scheme
    adapter_cls = db_adapter_for(scheme)
    if adapter_cls is None:
        known = ', '.join(sorted(DB_ADAPTERS)) or '(none registered)'
        sys.exit(f'Error: no database adapter for URL scheme {scheme!r} '
                 f'(known schemes: {known})')
    adapter = adapter_cls()
    tables = adapter.fetch(url)
    try:
        tables = validate_tables_ir(tables, f'database adapter {adapter.name!r}',
                                    require_complete=True)
    except ValueError as e:
        sys.exit(f'Error: invalid output from database adapter {adapter.name!r}: {e}')
    return make_provider_result('db', adapter.name, tables,
                                location=_password_free_url(url))

def relations_to_config_layer(relations, base_tables):
    """Convert the config `relations` list into a config-kind ProviderResult of
    association fragments (§8.6/P0-3). Validates hard (unknown table/column/
    target are the user's typo), and cardinality is has_one when one_to_one is
    set OR the FK column is single-column-unique in the merged base, else
    belongs_to.

    No `manual` flag is written into the fragment — merge_ir forces config-kind
    associations to manual provenance (§9.1). And no "skip if already covered":
    a config relation OVERRIDES a db/framework association of the same identity
    (the intentional §12/P0-3 behavior), which merge_ir's Phase A handles."""
    tables = {}
    for i, r in enumerate(relations):
        where = f'relations[{i}]'
        for key in ('table', 'column', 'references'):
            if not r.get(key):
                sys.exit(f'Error: {where} is missing required key {key!r}')
        table, col, target = r['table'], r['column'], r['references']
        if table not in base_tables:
            sys.exit(f'Error: {where}: unknown table {table!r}')
        if not any(c['name'] == col for c in base_tables[table]['columns']):
            sys.exit(f'Error: {where}: {table!r} has no column {col!r}')
        if target not in base_tables:
            sys.exit(f'Error: {where}: unknown target table {target!r}')
        if r.get('one_to_one'):
            assoc_type = 'has_one'
        else:
            assoc_type = 'has_one' if _unique_single_col(base_tables[table], col) else 'belongs_to'
        name = r.get('name') or (col[:-3] if col.endswith('_id') else col)
        tables.setdefault(table, {'associations': []})['associations'].append(
            {'type': assoc_type, 'name': name, 'target': target, 'foreign_key': col})
    return make_provider_result('config', 'config', tables)

def config_provider(config, location=None):
    """Config ProviderResult (§5) from config['tables'] — the table fragments
    WITH their `drop`/`*_mode` operation markers intact (merge_ir consumes and
    strips them). Associations carry no `manual` flag; merge_ir forces
    config-kind associations to manual provenance (§9.1). Semantic validation
    of the ops/refs (§6.4②) is done by the caller against the merged base."""
    return make_provider_result('config', 'config', config.get('tables', {}) or {},
                                location=location)

def validate_config_drops(config_tables, base, label):
    """Semantic validation (§6.4②) of config.tables DropOperations against the
    merged db+framework `base`: a drop must target something that actually
    exists in a lower layer (dropping a nonexistent table/column/index/
    association — or one only config itself adds — is the user's mistake). Runs
    BEFORE the config layer is merged. Hard error via sys.exit; `label` is the
    config path (or 'config') for the message."""
    for tname, frag in config_tables.items():
        if not isinstance(frag, dict):
            continue  # shape already checked at load time
        if frag.get('drop') is True:
            if tname not in base:
                sys.exit(f"Error: {label} drops table {tname!r} but no such table exists")
            continue
        for c in frag.get('columns', []):
            if c.get('drop') is True and not (
                    tname in base and any(x['name'] == c['name'] for x in base[tname]['columns'])):
                sys.exit(f"Error: {label} drops column {tname}.{c['name']} but no such column exists")
        for ix in frag.get('indexes', []):
            if ix.get('drop') is True and not (
                    tname in base and any(i.get('name') == ix['name']
                                          for i in base[tname].get('indexes', []))):
                sys.exit(f"Error: {label} drops index {ix['name']!r} on {tname!r} "
                         "but no such index exists")
        for a in frag.get('associations', []):
            if a.get('drop') is True:
                idents = [association_key(tname, x)
                          for x in base.get(tname, {}).get('associations', [])]
                if not any(_config_assoc_drop_matches(a, i) for i in idents):
                    sys.exit(f"Error: {label} drops an association on {tname!r} "
                             "but no matching association exists")

def validate_config_references(config_tables, tables, label):
    """Semantic validation (§6.4②) of config.tables references against the FINAL
    merged IR: every config-declared association `target` must be an existing
    table, and every config-declared `primary_key` column must exist in that
    table's final columns. A config-ADDED table/column is already merged in, so
    referencing it is valid (self- and cross-references included). Runs AFTER
    the final merge. Hard error via sys.exit."""
    for tname, frag in config_tables.items():
        if not isinstance(frag, dict) or frag.get('drop') is True or tname not in tables:
            continue
        col_names = {c['name'] for c in tables[tname]['columns']}
        pk = frag.get('primary_key')
        if pk is not None:
            for n in ([pk] if isinstance(pk, str) else pk):
                if n not in col_names:
                    sys.exit(f"Error: {label} table {tname!r} primary_key names column {n!r} "
                             "which does not exist in the merged schema")
        for a in frag.get('associations', []):
            if a.get('drop') is True:
                continue
            target = a.get('target')
            # Sol relaxation #3: a polymorphic belongs_to's target is a
            # SYNTHETIC, tableless name (Django's pluralized model name,
            # Rails' association name) — never a real table, by design (see
            # emit.py's _canonical_associations docstring on the same
            # exemption for --emit-json). Only a non-polymorphic association
            # needs its target to actually exist.
            if target and not a.get('polymorphic') and target not in tables:
                sys.exit(f"Error: {label} association {a.get('name')!r} on {tname!r} "
                         f"references unknown target table {target!r}")
            # a declared foreign_key must name a real column on the SOURCE table
            # — except a schema_missing table (Rails-only: no DB columns at
            # all, per merge.py's schema_missing derivation), where a
            # foreign_key is Rails' *convention* column, not a real one this
            # release ever observes (Sol relaxation #4: --emit-config's
            # round trip of a Rails-only belongs_to must not be rejected for
            # naming a column that was never going to appear).
            fk = a.get('foreign_key')
            if fk and fk not in col_names and not tables[tname].get('schema_missing'):
                sys.exit(f"Error: {label} association {a.get('name')!r} on {tname!r} "
                         f"declares foreign_key {fk!r} which does not exist in "
                         f"{tname!r}'s merged columns")

# ---------------------------------------------------------------------------
# `notes:` semantic validation + viewer-ready resolution (notes Phase 1).
#
# Called from cli._finish, AFTER --infer-fk has added its guessed relations to
# `tables` (Sol finding #3: a note can target an inferred relation, since this
# validates against the FINAL final-IR-plus-inferred-relations, not the
# pre-infer merge_ir output) and BEFORE --only/--exclude filtering (so a note
# on an about-to-be-excluded table still gets full semantic validation against
# the complete schema — _finish filters the RESOLVED notes down afterward).
# This is also after the final merge_ir (same final IR validate_config_
# references checks), so a note may target a table/association added by
# config.tables, and a note targeting something config.tables DROPPED is
# correctly an error here even though it was syntactically fine at load time
# (§6.4②-style two stage split, mirrored from validate_config_references
# above).
#
# notes are a pure sidecar: this function only READS `tables` (never mutates
# it, never feeds anything back into layers/merge_ir/ProviderResult/
# provenance/fk_columns) and returns a new, viewer-ready list. Every error
# includes the note's `id`, per the Phase 1 contract.
# ---------------------------------------------------------------------------
def resolve_and_validate_notes(notes, tables, label):
    """Semantic-validate config `notes` against the FINAL merged IR and
    resolve each `relation` note to the one association it identifies, so the
    viewer can match on a fully-resolved identity instead of re-implementing
    relation lookup in JS. Hard error via sys.exit (note id always included)."""
    out = []
    for n in notes:
        note_id = n['id']
        target = n['target']
        ttype = target['type']
        if ttype == 'global':
            entry = {'id': note_id, 'scope': 'global'}
        elif ttype == 'table':
            tname = target['table']
            if tname not in tables:
                sys.exit(f"Error: {label} note {note_id!r}: unknown table {tname!r} "
                         "(not in the final schema)")
            entry = {'id': note_id, 'scope': 'table', 'table': tname}
        else:  # relation
            src, tgt = target['source_table'], target['target_table']
            if src not in tables:
                sys.exit(f"Error: {label} note {note_id!r}: unknown source_table {src!r} "
                         "(not in the final schema)")
            cands = [a for a in tables[src]['associations'] if a['target'] == tgt]
            # Sol relaxation #2: an OMITTED key is a wildcard (don't narrow on
            # it at all); an explicit `null` narrows to "this field is
            # absent on the match" — `a.get(key)` is already None for an
            # association that never carries that optional key, so testing
            # `'key' in target` (not `target.get(key) is not None`) is what
            # makes the two cases distinguishable. This is what lets
            # --emit-config's reverse note mapping (which always emits every
            # one of these keys, explicit-null where the resolved
            # association has no value) reimport back to exactly the one
            # association it came from, instead of the null being silently
            # read as "don't care" and re-widening the match.
            if 'foreign_key' in target:
                cands = [a for a in cands if a.get('foreign_key') == target['foreign_key']]
            if 'name' in target:
                cands = [a for a in cands if a['name'] == target['name']]
            if 'through' in target:
                cands = [a for a in cands if a.get('through') == target['through']]
            # Sol finding #5: narrow by association TYPE (has_many/belongs_to/
            # has_one/has_and_belongs_to_many) — lets a note pick out e.g. a
            # has_many among a has_many/has_one pair that otherwise share name
            # and target. Config key is `assoc_type` (not `type` — that name is
            # already the note's own target-kind discriminator), but it
            # narrows against the association's real `type` field.
            if 'assoc_type' in target:
                cands = [a for a in cands if a['type'] == target['assoc_type']]
            # `polymorphic` is tri-state: absent = don't care, True/False both
            # narrow (previously only `is True` narrowed, so `polymorphic:
            # false` was silently ignored as a filter — Sol finding #5).
            # config.py's syntactic check rejects `polymorphic: null` outright
            # (it must be a real bool when the key is present at all), so
            # `'polymorphic' in target` never sees an explicit null here.
            if 'polymorphic' in target:
                cands = [a for a in cands if bool(a.get('polymorphic')) == target['polymorphic']]
            if not cands:
                sys.exit(f"Error: {label} note {note_id!r}: no relation from {src!r} to "
                         f"{tgt!r} matches (check source_table/target_table/foreign_key/"
                         "name/through/assoc_type/polymorphic)")
            if len(cands) > 1:
                sys.exit(f"Error: {label} note {note_id!r}: ambiguous — {len(cands)} "
                         f"relations from {src!r} to {tgt!r} match; add foreign_key/name/"
                         "through/assoc_type to disambiguate")
            a = cands[0]
            # Resolved relation entry — SHARED CONTRACT with the viewer (do not
            # diverge): id/scope/source_table/target/type/name/foreign_key/
            # through/polymorphic, where every field except id/scope/
            # source_table/target is the RESOLVED association `a`'s real value
            # (not the note's possibly-partial narrowing target). `type` is
            # ALWAYS included now (Sol finding #5) so the viewer can match on
            # role the same way this function just did.
            entry = {'id': note_id, 'scope': 'relation', 'source_table': src,
                     'target': tgt, 'type': a['type'], 'name': a['name'],
                     'foreign_key': a.get('foreign_key'), 'through': a.get('through'),
                     'polymorphic': bool(a.get('polymorphic'))}
        if n.get('title'):
            entry['title'] = n['title']
        entry['text'] = n['text']
        if n.get('links'):
            entry['links'] = n['links']
        out.append(entry)
    return out

# ---------------------------------------------------------------------------
# `groups:` semantic validation + viewer-ready resolution (groups Phase 1).
#
# Called from cli._finish, mirroring resolve_and_validate_notes above: AFTER
# --infer-fk (groups don't care about associations, but validating against the
# same final IR keeps the two sidecars consistent) and BEFORE --only/--exclude
# filtering (so a group is fully semantic-validated against the complete
# schema; _finish filters the RESOLVED groups' membership down afterward).
#
# groups are a pure sidecar: this function only READS `tables` (never mutates
# it, never feeds anything back into layers/merge_ir/ProviderResult/
# provenance/fk_columns) and returns a new, viewer-ready list. Every error
# includes the group's `id`, per the Phase 1 contract.
#
# Phase 1 scope: NO overlapping membership — a table claimed by two groups is
# a hard error (naming both group ids and the table), not a silently-picked
# winner. Layout affinity (placing group members near each other) is
# explicitly out of scope for this PR (DESIGN_ROADMAP §P2 follow-up).
# ---------------------------------------------------------------------------
def resolve_and_validate_groups(groups, tables, label):
    """Semantic-validate config `groups` against the FINAL merged IR: every
    member table must exist, and no table may belong to more than one group.
    Returns a viewer-ready list of {'id', 'tables':[...], 'title'?, 'color'?}
    (title/color present only when configured). Hard error via sys.exit
    (group id always included)."""
    out = []
    owner = {}  # table -> group id that already claimed it
    for g in groups:
        group_id = g['id']
        for t in g['tables']:
            if t not in tables:
                sys.exit(f"Error: {label} group {group_id!r}: unknown table {t!r} "
                         "(not in the final schema)")
            if t in owner:
                sys.exit(f"Error: {label} group {group_id!r}: table {t!r} already "
                         f"belongs to group {owner[t]!r} (a table may belong to only "
                         "one group)")
            owner[t] = group_id
        entry = {'id': group_id, 'tables': list(g['tables'])}
        if g.get('title'):
            entry['title'] = g['title']
        if g.get('color'):
            entry['color'] = g['color']
        out.append(entry)
    return out

# ---------------------------------------------------------------------------
# Excel export (.xlsx via zipfile — no third-party dependency)
# ---------------------------------------------------------------------------
_XML_BAD_CHARS_RE = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f]')


def _xml(s):
    s = _XML_BAD_CHARS_RE.sub('', str(s))
    return (s.replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;'))

def _sheet_xml(rows, widths=None, links=None):
    """rows: list of rows; each cell is a value or (value, style_idx).
    links: [(cell_ref, target_sheet)] internal hyperlinks."""
    cols = ''
    if widths:
        cols = '<cols>' + ''.join(
            f'<col min="{i+1}" max="{i+1}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(widths)) + '</cols>'
    body = []
    for r, row in enumerate(rows, 1):
        cells = []
        for c, cell in enumerate(row):
            val, style = cell if isinstance(cell, tuple) else (cell, 0)
            if val is None or val == '':
                # an empty value with a style (border/zebra-fill role) still
                # needs to exist as a cell, or the styling — the whole point
                # of a 5-role stylesheet — has visible holes wherever a
                # column happens to be blank (very common: Default/Extra/
                # Comment are empty far more often than not)
                if style:
                    ref = f'{_col_letter(c)}{r}'
                    cells.append(f'<c r="{ref}" s="{style}"/>')
                continue
            ref = f'{_col_letter(c)}{r}'
            s = f' s="{style}"' if style else ''
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cells.append(f'<c r="{ref}"{s}><v>{val}</v></c>')
            else:
                cells.append(f'<c r="{ref}"{s} t="inlineStr"><is><t xml:space="preserve">{_xml(val)}</t></is></c>')
        body.append(f'<row r="{r}">' + ''.join(cells) + '</row>')
    hl = ''
    if links:
        hl = '<hyperlinks>' + ''.join(
            f'<hyperlink ref="{ref}" location="{_xml(loc)}!A1" display="{_xml(disp)}"/>'
            for ref, loc, disp in links) + '</hyperlinks>'
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + cols + '<sheetData>' + ''.join(body) + '</sheetData>' + hl + '</worksheet>')

def _col_letter(idx):
    s = ''
    idx += 1
    while idx:
        idx, rem = divmod(idx - 1, 26)
        s = chr(65 + rem) + s
    return s

def _sheet_name(name, used):
    clean = re.sub(r"[\[\]:*?/\\']", '_', name)[:31] or 'sheet'
    base, n = clean, 2
    while clean.lower() in used:
        suffix = f'~{n}'
        clean = base[:31 - len(suffix)] + suffix
        n += 1
    used.add(clean.lower())
    return clean


# Style role indices used throughout write_excel's row-building — kept as
# named constants (rather than the old bare HDR=1) because there are now
# six distinct looks instead of two, and "3" or "4" alone reads as noise
# at every call site. Role 0 ("default") is never assigned explicitly;
# it's simply what a cell looks like with no style index at all.
S_TITLE, S_HEADER, S_DATA, S_DATA_ALT, S_SECTION = 1, 2, 3, 4, 5
_ROLES = (S_TITLE, S_HEADER, S_DATA, S_DATA_ALT, S_SECTION)

def _default_role_styles():
    """role (1-5) -> (font, fill, border) XML fragment dict for the
    built-in look. Colors mirror the HTML UI's own slate palette
    (#1e293b header/title, #cbd5e1 borders, #f8fafc/#f1f5f9 light fills)
    for a family resemblance between the diagram and the workbook."""
    plain_font = '<font><sz val="11"/><name val="Calibri"/></font>'
    none_fill = '<fill><patternFill patternType="none"/></fill>'
    no_border = '<border><left/><right/><top/><bottom/><diagonal/></border>'
    thin = '<color rgb="FFCBD5E1"/>'
    thin_border = (f'<border><left style="thin">{thin}</left><right style="thin">{thin}</right>'
                    f'<top style="thin">{thin}</top><bottom style="thin">{thin}</bottom><diagonal/></border>')
    header_fill = ('<fill><patternFill patternType="solid"><fgColor rgb="FF1E293B"/>'
                    '<bgColor indexed="64"/></patternFill></fill>')
    alt_fill = ('<fill><patternFill patternType="solid"><fgColor rgb="FFF8FAFC"/>'
                '<bgColor indexed="64"/></patternFill></fill>')
    section_fill = ('<fill><patternFill patternType="solid"><fgColor rgb="FFF1F5F9"/>'
                     '<bgColor indexed="64"/></patternFill></fill>')
    return {
        S_TITLE:    ('<font><b/><sz val="14"/><color rgb="FF1E293B"/><name val="Calibri"/></font>',
                      none_fill, no_border),
        S_HEADER:   ('<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>',
                      header_fill, thin_border),
        S_DATA:     (plain_font, none_fill, thin_border),
        S_DATA_ALT: (plain_font, alt_fill, thin_border),
        S_SECTION:  ('<font><b/><sz val="11"/><color rgb="FF1E293B"/><name val="Calibri"/></font>',
                      section_fill, no_border),
    }

def _strip_ns_tags(elem):
    """In-place: rewrite every tag in the subtree from '{uri}local' to
    'local'. ElementTree's built-in namespace handling is otherwise all
    prefix-preserving noise once serialized back out — this makes the
    extracted fragments splice cleanly into our own hand-written XML."""
    for e in elem.iter():
        e.tag = e.tag.rsplit('}', 1)[-1]
    return elem

def _extract_template_role_styles(template_path):
    """role (1-5) -> (font, fill, border) XML fragments, extracted from a
    user-supplied .xlsx template. Contract: the template's FIRST
    worksheet, column A, rows 1-5, hold cells styled as
    title/header/data/data-alt/section respectively (column B is free for
    a human-readable label, so the template self-documents when opened in
    Excel). A role whose contract cell is missing falls back to the
    built-in style for that one role, with a warning on stderr — only a
    template that can't be read as a .xlsx at all is a hard error, since
    the user asked for it explicitly and a silent fallback would hide
    their mistake."""
    import zipfile
    import xml.etree.ElementTree as ET
    try:
        zf = zipfile.ZipFile(template_path)
    except (FileNotFoundError, zipfile.BadZipFile, IsADirectoryError, PermissionError) as e:
        sys.exit(f'Error: --excel-template {template_path!s} is not a readable .xlsx file ({e})')
    try:
        wb_root = _strip_ns_tags(ET.fromstring(zf.read('xl/workbook.xml')))
        rels_root = _strip_ns_tags(ET.fromstring(zf.read('xl/_rels/workbook.xml.rels')))
    except KeyError as e:
        sys.exit(f'Error: --excel-template {template_path!s} is missing {e} — not a valid .xlsx')
    first_sheet = wb_root.find('./sheets/sheet')
    if first_sheet is None:
        sys.exit(f'Error: --excel-template {template_path!s} has no worksheets')
    rid = next(v for k, v in first_sheet.attrib.items() if k.rsplit('}', 1)[-1] == 'id')
    rel = next((r for r in rels_root.findall('Relationship') if r.get('Id') == rid), None)
    if rel is None:
        sys.exit(f'Error: --excel-template {template_path!s} has a broken worksheet relationship')
    # a rels Target is either package-absolute ("/xl/worksheets/sheet1.xml",
    # openpyxl's own convention) or relative to xl/ ("worksheets/sheet1.xml",
    # the more common convention, and what this file's own writer emits) —
    # both are valid per the OOXML spec, so accept either
    target = rel.get('Target')
    sheet_path = target.lstrip('/') if target.startswith('/') else 'xl/' + target

    sheet_root = _strip_ns_tags(ET.fromstring(zf.read(sheet_path)))
    styles_root = _strip_ns_tags(ET.fromstring(zf.read('xl/styles.xml')))
    tpl_cellxfs = styles_root.findall('./cellXfs/xf')
    tpl_fonts = styles_root.findall('./fonts/font')
    tpl_fills = styles_root.findall('./fills/fill')
    tpl_borders = styles_root.findall('./borders/border')

    def _at(elems, idx):  # bounds-checked list lookup — a hand-edited or
        return elems[idx] if 0 <= idx < len(elems) else None  # corrupted template can reference an id that doesn't exist

    defaults = _default_role_styles()
    out = {}
    for row_n, role in enumerate(_ROLES, 1):
        cell = sheet_root.find(f'.//c[@r="A{row_n}"]')
        xf_idx = int(cell.get('s', '0')) if cell is not None else None
        if xf_idx is None or xf_idx >= len(tpl_cellxfs):
            if cell is None:
                print(f'Warning: --excel-template has no cell A{row_n} — role {role} '
                      'falls back to the built-in style', file=sys.stderr)
            elif xf_idx is not None:
                print(f'Warning: --excel-template cell A{row_n} references a style that '
                      f"doesn't exist in the template — role {role} falls back to the "
                      'built-in style', file=sys.stderr)
            out[role] = defaults[role]
            continue
        xf = tpl_cellxfs[xf_idx]
        font = _at(tpl_fonts, int(xf.get('fontId', 0)))
        fill = _at(tpl_fills, int(xf.get('fillId', 0)))
        border = _at(tpl_borders, int(xf.get('borderId', 0)))
        d_font, d_fill, d_border = defaults[role]
        out[role] = (
            ET.tostring(font, encoding='unicode') if font is not None else d_font,
            ET.tostring(fill, encoding='unicode') if fill is not None else d_fill,
            ET.tostring(border, encoding='unicode') if border is not None else d_border,
        )
    theme = zf.read('xl/theme/theme1.xml').decode('utf-8') if 'xl/theme/theme1.xml' in zf.namelist() else None
    return out, theme

def _build_stylesheet_parts(role_styles):
    """role (1-5) -> (font,fill,border) dict -> (fonts,fills,borders,
    cellxfs) XML fragment lists, in the fixed layout every generated
    workbook uses: fills[0]/[1] reserved as none/gray125 (Excel treats
    their absence as a corrupt file, regardless of whether any cell
    references them), font/fill/border index 0 is the plain unstyled
    default, then one fresh slot per role in _ROLES order — so role N's
    cellxfs entry is always at index N, matching the S_* constants.
    Returned as lists (not joined strings) so the caller can both count
    and concatenate them for the count="N" attributes OOXML requires."""
    fonts = ['<font><sz val="11"/><name val="Calibri"/></font>']
    fills = ['<fill><patternFill patternType="none"/></fill>',
             '<fill><patternFill patternType="gray125"/></fill>']
    borders = ['<border><left/><right/><top/><bottom/><diagonal/></border>']
    cellxfs = ['<xf xfId="0"/>']
    for role in _ROLES:
        font, fill, border = role_styles[role]
        fonts.append(font); fills.append(fill); borders.append(border)
        fi, fli, bi = len(fonts)-1, len(fills)-1, len(borders)-1
        cellxfs.append(f'<xf xfId="0" fontId="{fi}" fillId="{fli}" borderId="{bi}" '
                        'applyFont="1" applyFill="1" applyBorder="1"/>')
    return fonts, fills, borders, cellxfs

def write_excel(tables, path, title, template_path=None, notes=None, groups=None):
    """`notes`/`groups` (backlog #4, activating the Phase 1 wiring): a Notes
    sheet and a Groups sheet are appended when either is non-empty, and the
    overview sheet gains a trailing Group column when `groups` is non-empty.
    Both additions are fully omitted (not just left empty) when there's
    nothing to show, so a run with no notes/groups still produces
    byte-identical output to before this feature existed."""
    import zipfile
    used = set()
    sheets = []  # (sheet_name, xml)
    role_styles, theme_xml = (
        _extract_template_role_styles(template_path) if template_path
        else (_default_role_styles(), None))
    fonts, fills, borders, cellxfs = _build_stylesheet_parts(role_styles)

    def alt(i):  # zebra stripe: 0-indexed data row -> data/data-alt role
        return S_DATA_ALT if i % 2 == 1 else S_DATA

    # ── overview sheet ──
    used.add('tables')
    if notes:
        used.add('notes')   # reserve the fixed Notes/Groups sheet names so a
    if groups:
        used.add('groups')  # table named `notes`/`groups` gets a ~2 suffix
    names = sorted(tables)
    sheet_of = {n: _sheet_name(n, used) for n in names}
    # table -> its group's display label (title if set, else the group id).
    # Phase 1 groups have non-overlapping membership (resolve_and_validate_
    # groups), so a table maps to at most one label here.
    group_of = {}
    for g in (groups or []):
        label = g.get('title') or g['id']
        for tn in g.get('tables', []):
            group_of[tn] = label
    header = [('#', S_HEADER), ('Table', S_HEADER), ('Comment', S_HEADER),
              ('Columns', S_HEADER), ('Indexes', S_HEADER), ('Missing schema', S_HEADER)]
    widths = [5, 32, 50, 10, 10, 14]
    if groups:  # column omitted entirely (not left blank) when there are no groups
        header.append(('Group', S_HEADER))
        widths.append(20)
    rows = [[(f'{title} — table definitions', S_TITLE)], [], header]
    links = []
    for i, n in enumerate(names, 1):
        t = tables[n]
        r = len(rows) + 1
        s = alt(i - 1)
        row = [(i, s), (n, s), (t.get('comment', ''), s), (len(t['columns']), s),
               (len(t.get('indexes', [])), s),
               ('yes' if t.get('schema_missing') else '', s)]
        if groups:
            row.append((group_of.get(n, ''), s))
        rows.append(row)
        links.append((f'B{r}', f"'{sheet_of[n]}'", n))
    overview = _sheet_xml(rows, widths=widths, links=links)

    # ── per-table sheets ──
    for n in names:
        t = tables[n]
        rows = [[('Table', S_HEADER), n],
                [('Comment', S_HEADER), t.get('comment', '')],
                [],
                [('#', S_HEADER), ('Column', S_HEADER), ('Type', S_HEADER), ('Nullable', S_HEADER),
                 ('Default', S_HEADER), ('Key', S_HEADER), ('Extra', S_HEADER), ('Comment', S_HEADER)]]
        fk_cols = set(t.get('fk_columns') or
                      {a.get('foreign_key') for a in t['associations'] if a.get('foreign_key')})
        for i, c in enumerate(t['columns'], 1):
            key = 'PK' if c.get('primary') else ('FK' if c['name'] in fk_cols else '')
            s = alt(i - 1)
            rows.append([(i, s), (c['name'], s), (c.get('sql_type', c['type']), s),
                         ('YES' if c['nullable'] else 'NO', s),
                         (c.get('default', ''), s), (key, s), (c.get('extra', ''), s),
                         (c.get('comment', ''), s)])
        if t.get('indexes'):
            rows += [[], [('Indexes', S_SECTION)],
                     [('Name', S_HEADER), ('Columns', S_HEADER), ('Unique', S_HEADER)]]
            for i, ix in enumerate(t['indexes']):
                s = alt(i)
                rows.append([(ix.get('name') or '', s), (', '.join(ix.get('columns') or []), s),
                             ('UNIQUE' if ix.get('unique') else '', s)])
        if t['associations']:
            rows += [[], [('Associations', S_SECTION)],
                     [('Type', S_HEADER), ('Name', S_HEADER), ('Target', S_HEADER), ('Via', S_HEADER)]]
            for i, a in enumerate(t['associations']):
                via = ('DB FK' if a.get('db_fk') else
                       'schema FK' if a.get('schema_fk') else
                       'inferred' if a.get('inferred') else
                       'manual' if a.get('manual') else 'code')
                s = alt(i)
                rows.append([(a['type'], s), (a['name'], s), (a['target'], s), (via, s)])
        sheets.append((sheet_of[n],
                       _sheet_xml(rows, widths=[12, 28, 24, 10, 18, 6, 16, 50])))

    # ── notes sheet (backlog #4) — omitted entirely when there are no notes ──
    if notes:
        rows = [[(f'{title} — notes', S_TITLE)], [],
                [('#', S_HEADER), ('ID', S_HEADER), ('Scope', S_HEADER), ('Target', S_HEADER),
                 ('Title', S_HEADER), ('Text', S_HEADER), ('Links', S_HEADER)]]
        for i, n in enumerate(sorted(notes, key=lambda n: n['id']), 1):
            if n['scope'] == 'global':
                target = ''
            elif n['scope'] == 'table':
                target = n['table']
            else:  # relation
                target = f"{n['source_table']} → {n['target']}"
            link_text = '; '.join((f"{l['label']} " if l.get('label') else '') + l['url']
                                  for l in n.get('links') or [])
            s = alt(i - 1)
            rows.append([(i, s), (n['id'], s), (n['scope'], s), (target, s),
                        (n.get('title', ''), s), (n['text'], s), (link_text, s)])
        sheets.append(('Notes', _sheet_xml(rows, widths=[5, 12, 12, 30, 20, 60, 40])))

    # ── groups sheet (backlog #4) — omitted entirely when there are no groups ──
    if groups:
        rows = [[(f'{title} — groups', S_TITLE)], [],
                [('#', S_HEADER), ('Group', S_HEADER), ('Title', S_HEADER),
                 ('Color', S_HEADER), ('Tables', S_HEADER)]]
        for i, g in enumerate(sorted(groups, key=lambda g: g['id']), 1):
            s = alt(i - 1)
            rows.append([(i, s), (g['id'], s), (g.get('title', ''), s), (g.get('color', ''), s),
                        (', '.join(sorted(g.get('tables', []))), s)])
        sheets.append(('Groups', _sheet_xml(rows, widths=[5, 16, 24, 12, 60])))

    sheets.insert(0, ('Tables', overview))

    # ── workbook plumbing ──
    sheet_entries = ''.join(
        f'<sheet name="{_xml(nm)}" sheetId="{i+1}" r:id="rId{i+1}"/>'
        for i, (nm, _) in enumerate(sheets))
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{sheet_entries}</sheets></workbook>')
    styles_rid = f'rId{len(sheets)+1}'
    theme_rid = f'rId{len(sheets)+2}'
    wb_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + ''.join(f'<Relationship Id="rId{i+1}" '
                  'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                  f'Target="worksheets/sheet{i+1}.xml"/>' for i in range(len(sheets)))
        + f'<Relationship Id="{styles_rid}" '
          'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
          'Target="styles.xml"/>'
        + (f'<Relationship Id="{theme_rid}" '
           'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" '
           'Target="theme/theme1.xml"/>' if theme_xml else '')
        + '</Relationships>')
    styles = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<fonts count="{len(fonts)}">{"".join(fonts)}</fonts>'
        f'<fills count="{len(fills)}">{"".join(fills)}</fills>'
        f'<borders count="{len(borders)}">{"".join(borders)}</borders>'
        '<cellStyleXfs count="1"><xf/></cellStyleXfs>'
        f'<cellXfs count="{len(cellxfs)}">{"".join(cellxfs)}</cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '</styleSheet>')
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + ''.join(f'<Override PartName="/xl/worksheets/sheet{i+1}.xml" '
                  'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                  for i in range(len(sheets)))
        + ('<Override PartName="/xl/theme/theme1.xml" '
           'ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>' if theme_xml else '')
        + '</Types>')
    root_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>')

    # Explicit ZipInfo metadata makes generated workbooks byte-deterministic.
    # Besides reproducible builds, this lets committed example workbooks use a
    # strict drift check instead of an unzip-and-normalize comparison.
    def put(z, name, data):
        info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.create_system = 3
        info.external_attr = 0o600 << 16
        z.writestr(info, data)

    with zipfile.ZipFile(path, 'w') as z:
        put(z, '[Content_Types].xml', content_types)
        put(z, '_rels/.rels', root_rels)
        put(z, 'xl/workbook.xml', workbook)
        if theme_xml:
            put(z, 'xl/theme/theme1.xml', theme_xml)
        put(z, 'xl/_rels/workbook.xml.rels', wb_rels)
        put(z, 'xl/styles.xml', styles)
        for i, (_, xml) in enumerate(sheets):
            put(z, f'xl/worksheets/sheet{i+1}.xml', xml)

# ---------------------------------------------------------------------------
# HTML template
# ---------------------------------------------------------------------------
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;font-size:13px;
  background:#f1f5f9;color:#1e293b;height:100vh;height:100dvh;overflow:hidden;display:flex;flex-direction:column}

/* ── top bar ── */
#topbar{height:44px;background:#1e293b;color:#f8fafc;display:flex;align-items:center;
  padding:0 14px;gap:14px;flex-shrink:0;user-select:none}
#topbar h1{font-size:14px;font-weight:700;letter-spacing:.3px;white-space:nowrap}
#topbar .sep{flex:1}
#info-bar{font-size:11px;color:#94a3b8;white-space:nowrap}
#topbar{gap:8px}
.tb-btn{background:transparent;color:#cbd5e1;border:1px solid #475569;border-radius:4px;
  font-size:12px;height:28px;padding:0 10px;cursor:pointer;white-space:nowrap}
.tb-btn:hover{color:#f8fafc;border-color:#94a3b8}
.tb-btn.primary{background:#2563eb;border-color:#2563eb;color:#fff;font-weight:600}
.tb-btn.primary:hover{background:#1d4ed8}

/* ── schema diff (--diff-html) and lint (--lint) marks; EXPORT_CSS has the same
   rules for exported images ── */
.er-node .n-diffrow{fill-opacity:.22}
.er-node .n-diffrow.d-added{fill:#22c55e}.er-node .n-diffrow.d-removed{fill:#ef4444}.er-node .n-diffrow.d-changed{fill:#f59e0b}
.er-node .n-cn.d-removed{text-decoration:line-through}
.er-node.d-added .n-bg{stroke:#16a34a;stroke-width:2}.er-node.d-removed .n-bg{stroke:#dc2626;stroke-width:2;stroke-dasharray:5 3}.er-node.d-changed .n-bg{stroke:#d97706;stroke-width:2}
.n-mark circle{stroke:#fff;stroke-width:1.5}
.n-mark text{fill:#fff;font-size:12px;font-weight:bold;font-family:sans-serif}
.n-mark.d-added circle{fill:#16a34a}.n-mark.d-removed circle{fill:#dc2626}.n-mark.d-changed circle{fill:#d97706}
.n-mark.lint-warning circle{fill:#d97706}.n-mark.lint-info circle{fill:#64748b}
.er-edge.d-added path{stroke:#16a34a;stroke-width:2;opacity:1}.er-edge.d-removed path{stroke:#dc2626;stroke-width:2;stroke-dasharray:6 4;opacity:.9}.er-edge.d-changed path{stroke:#d97706;stroke-width:2;opacity:1}
/* a selected edge keeps its diff color and gets thicker */
.er-edge.hl.d-added path{stroke:#16a34a;stroke-width:4}.er-edge.hl.d-removed path{stroke:#dc2626;stroke-width:4}.er-edge.hl.d-changed path{stroke:#d97706;stroke-width:4}
body.dark .er-node.d-added:not(.sel):not(.word-hit) .n-bg,body.dark .er-edge.d-added path{stroke:#22c55e}
body.dark .er-node.d-removed:not(.sel):not(.word-hit) .n-bg,body.dark .er-edge.d-removed path{stroke:#f87171}
body.dark .er-node.d-changed:not(.sel):not(.word-hit) .n-bg,body.dark .er-edge.d-changed path{stroke:#f59e0b}
.diff-tag{font-size:10px;font-weight:700;border-radius:3px;padding:0 5px;color:#fff;flex-shrink:0}
.diff-tag.d-added{background:#16a34a}.diff-tag.d-removed{background:#dc2626}.diff-tag.d-changed{background:#d97706}
.diff-tag.lint-warning{background:#d97706}.diff-tag.lint-info{background:#64748b}
#table-details .col-entry.d-added,#table-details .idx-entry.d-added,#table-details .assoc-entry.d-added{background:rgba(34,197,94,.14)}
#table-details .col-entry.d-removed,#table-details .idx-entry.d-removed,#table-details .assoc-entry.d-removed{background:rgba(239,68,68,.14)}
#table-details .col-entry.d-changed{background:rgba(245,158,11,.16)}
.col-entry.d-removed .col-cn{text-decoration:line-through}
.diff-was{font-size:10px;color:#b45309;padding:1px 0 2px 26px;overflow-wrap:anywhere}
body.dark .diff-was{color:#fbbf24}
.lint-item{font-size:11px;padding:3px 0;line-height:1.4;overflow-wrap:anywhere}
#diff-bar{display:none;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 12px;font-size:12px;
  background:#fff;border-bottom:1px solid #e2e8f0;position:absolute;top:0;left:0;right:0;z-index:5}
body.diffmode #diff-bar{display:flex}
body.dark #diff-bar{background:#0f172a;border-color:#334155}
#diff-bar .diag-btn{height:24px;font-size:11px;padding:0 8px}
#diff-bar .sep{flex:1}
#diff-other{color:#64748b;font-size:11px}
/* a diff page holds removed items too: nothing that writes a schema back out */
body.diffmode .schema-out,body.diffmode #config-dirty-badge,body.diffmode #btn-grid-modal,body.diffmode #btn-add-table-note{display:none}

/* ── main layout ── */
#main{display:flex;flex:1;overflow:hidden;min-height:0}

/* ── left pane ── */
#left-pane{width:220px;flex-shrink:0;background:#fff;border-right:1px solid #e2e8f0;
  display:flex;flex-direction:column;overflow:hidden;min-height:0}
#left-pane.collapsed,#right-pane.collapsed{display:none}
.pane-title{padding:9px 12px 7px;font-size:10px;font-weight:700;color:#64748b;
  text-transform:uppercase;letter-spacing:.7px;border-bottom:1px solid #f1f5f9;flex-shrink:0;
  display:flex;align-items:center;justify-content:space-between}
.collapse-btn{border:none;background:none;cursor:pointer;color:#94a3b8;font-size:10px;
  padding:0 2px;line-height:1}
.collapse-btn:hover{color:#1e293b}
.divider{width:5px;flex-shrink:0;cursor:col-resize;background:transparent;transition:background .15s}
.divider:hover,.divider.dragging{background:#93c5fd}
.expand-tab{position:absolute;top:50%;transform:translateY(-50%);width:18px;height:52px;
  background:#fff;border:1px solid #e2e8f0;cursor:pointer;display:none;align-items:center;
  justify-content:center;color:#64748b;font-size:9px;box-shadow:0 1px 3px rgba(0,0,0,.1);z-index:5;padding:0}
.expand-tab.visible{display:flex}
.expand-tab:hover{background:#f1f5f9;color:#1e293b}
#expand-left{left:0;border-left:none;border-radius:0 6px 6px 0}
#expand-right{right:0;border-right:none;border-radius:6px 0 0 6px}
#canvas-empty{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);
  display:none;color:#94a3b8;font-size:13px;text-align:center;line-height:2;pointer-events:none}
#canvas-empty.visible{display:block}
#left-controls{display:flex;gap:4px;padding:7px 8px;border-bottom:1px solid #f1f5f9;flex-shrink:0;flex-wrap:wrap}
#left-controls button{flex:1;min-width:0;padding:4px 5px;font-size:10px;border:1px solid #e2e8f0;
  background:#f8fafc;border-radius:4px;cursor:pointer;color:#475569;white-space:nowrap}
#left-controls button:hover{background:#e2e8f0}
body:not(.focus-mode) #btn-unfocus{display:none}
#search-box{padding:6px 8px;border-bottom:1px solid #f1f5f9;flex-shrink:0;
  display:flex;align-items:center;gap:2px;border:1px solid transparent}
#search-box input{flex:1;min-width:0;padding:4px 8px;font-size:12px;border:1px solid #e2e8f0;
  border-radius:4px;outline:none;background:#f8fafc}
#search-box input:focus{border-color:#3b82f6;background:#fff}
#search-box.bad-re input{border-color:#dc2626}
/* Aa / .* mode toggles — shared by both search boxes (left-pane filter
   and toolbar Highlight). Blue active state, not amber: amber elsewhere
   in word-search means "this has matches," and these buttons must not
   be confused with match-state indicators. */
.srch-tgl{border:1px solid transparent;background:none;cursor:pointer;flex-shrink:0;
  width:20px;height:20px;border-radius:4px;padding:0;line-height:1;
  font:600 10px ui-monospace,'SF Mono','Fira Code',monospace;color:#94a3b8}
.srch-tgl:hover{color:#475569;background:#f1f5f9}
.srch-tgl.active{color:#1d4ed8;background:#dbeafe;border-color:#93c5fd}
body.dark .srch-tgl{color:#64748b}
body.dark .srch-tgl:hover{color:#cbd5e1;background:#334155}
body.dark .srch-tgl.active{color:#93c5fd;background:#1e3a5f;border-color:#3b82f6}
#table-list{flex:1;overflow-y:auto;padding:3px 0;min-height:0}
.table-item label{display:flex;align-items:center;gap:7px;width:100%;
  padding:4px 10px;cursor:pointer;color:#334155}
.table-item label:hover{background:#f1f5f9}
.table-item.selected label{background:#f0f7ff}
.table-item.focused label{background:#eff6ff;color:#1d4ed8;font-weight:600}
.table-item label input[type=checkbox]{accent-color:#3b82f6;flex-shrink:0}
.tname{flex:0 1 auto;min-width:0;font-size:11px;font-family:'SF Mono','Fira Code',monospace;
  white-space:normal;overflow-wrap:anywhere}
.tlogical{flex:1;min-width:0;font-size:10px;color:#94a3b8;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tail{margin-left:auto;display:flex;align-items:center;gap:4px;flex-shrink:0}
.rel-badge{font-size:10px;background:#f1f5f9;color:#94a3b8;padding:1px 4px;border-radius:3px;flex-shrink:0}
.col-hit{font-size:9px;background:#ecfeff;color:#0e7490;padding:1px 4px;border-radius:3px;flex-shrink:0;
  font-family:'SF Mono','Fira Code',monospace}
.table-item.focused .rel-badge{background:#dbeafe;color:#3b82f6}
/* toolbar word-search hit — an inset bar, not another badge next to the
   cyan ⌕ one above (that's the left-pane filter's own column-hit marker;
   two visually-similar badges from two different searches would be
   genuinely ambiguous about which search found what) */
.table-item.word-hit label{box-shadow:inset 3px 0 0 #f59e0b}
body.dark .table-item.word-hit label{box-shadow:inset 3px 0 0 #fbbf24}
/* auto-expanded (in current focus view) indicator */
.table-item.inview .tname::after{content:'●';color:#3b82f6;font-size:7px;margin-left:5px;vertical-align:middle}
/* AUTO/KEPT text tag (non-default states only — see renderTableList),
   spelling out status in words rather than relying on color (or on the
   sole blue dot above, which reads the same for both AUTO and KEPT) */
.kind-tag{font-size:9px;font-weight:700;letter-spacing:.03em;color:#64748b;
  background:#f1f5f9;padding:1px 4px;border-radius:3px;flex-shrink:0}
.kind-tag-retained{color:#0f766e;background:#ccfbf1}
/* ROOT — a compact symbol instead of a text pill (unlike AUTO/KEPT, a
   checked/root row's checkbox is already ticked, so this only needs to
   add "and it's the expansion root", not carry the whole status alone) —
   keeps the list column narrow even on schemas with many auto-expand
   roots. Shape (◎), not just color, so it can't be confused with the
   blue ● "shown via auto-expansion" dot above (different glyph, and the
   two never appear on the same row regardless — see overviewDisplayKind). */
.root-icon{font-size:11px;line-height:1;width:11px;text-align:center;
  flex-shrink:0;color:#15803d}
/* fully-hidden (banned) tables */
.hide-btn{visibility:hidden;border:none;background:none;cursor:pointer;font-size:10px;
  padding:0 2px;opacity:.45;flex-shrink:0;line-height:1;filter:grayscale(1)}
.table-item label:hover .hide-btn{visibility:visible}
.hide-btn:hover{opacity:1;filter:none}
.table-item.hidden .hide-btn{visibility:visible;opacity:1;filter:none}
.table-item.hidden .tname{color:#cbd5e1;text-decoration:line-through}
.table-item.hidden .rel-badge{opacity:.4}
.table-item.hidden label input[type=checkbox]{opacity:.35}
#hidden-bar{display:none;padding:5px 12px;font-size:11px;color:#b91c1c;background:#fef2f2;
  border-bottom:1px solid #fee2e2;flex-shrink:0;align-items:center;justify-content:space-between}
#hidden-bar.visible{display:flex}
#hidden-bar a{color:#3b82f6;cursor:pointer;text-decoration:none;font-size:10px}
#hidden-bar a:hover{text-decoration:underline}

/* ── center pane ── */
#center-pane{flex:1;position:relative;overflow:hidden;min-height:0;background:#f8fafc;
  background-image:linear-gradient(rgba(148,163,184,.13) 1px,transparent 1px),
    linear-gradient(90deg,rgba(148,163,184,.13) 1px,transparent 1px);
  background-size:24px 24px}
#er-svg{width:100%;height:100%;cursor:grab;display:block;touch-action:none}
#er-svg.panning{cursor:grabbing}
#er-svg.node-drag{cursor:grabbing}
.snap-guide{stroke:#ef4444;stroke-width:1;stroke-dasharray:4 3;vector-effect:non-scaling-stroke;pointer-events:none}
body.dark .snap-guide{stroke:#f87171}
.marquee-rect{fill:rgba(59,130,246,.12);stroke:#3b82f6;stroke-width:1;vector-effect:non-scaling-stroke;pointer-events:none}

/* ── toolbar ── */
#diagram-toolbar{position:absolute;bottom:12px;right:12px;left:12px;display:flex;flex-wrap:wrap;
  gap:4px;align-items:center;justify-content:flex-end}
.diag-btn{height:30px;min-width:30px;padding:0 8px;background:white;border:1px solid #e2e8f0;
  border-radius:6px;display:flex;align-items:center;justify-content:center;cursor:pointer;
  font-size:13px;color:#475569;box-shadow:0 1px 3px rgba(0,0,0,.08);white-space:nowrap}
.diag-btn:hover{background:#f1f5f9}
.diag-btn.active{background:#dbeafe;border-color:#93c5fd;color:#1d4ed8}
.diag-btn:disabled{opacity:.4;cursor:not-allowed}
.diag-btn:disabled:hover{background:white}
.seg-group{display:flex;border-radius:6px}
.seg-group .diag-btn{box-shadow:none;border-radius:0;font-size:11px;margin-left:-1px}
.seg-group .diag-btn:first-child{border-radius:6px 0 0 6px;margin-left:0}
.seg-group .diag-btn:last-child{border-radius:0 6px 6px 0}
.tb-popup .seg-group .diag-btn{width:auto;flex:1;font-size:10px;padding:0 6px}
.tb-group{display:flex;gap:4px;align-items:center;flex-wrap:nowrap}
#export-group,#views-group,#settings-group{position:relative}
.tb-popup{position:absolute;bottom:36px;right:0;display:none;flex-direction:column;gap:4px;
  background:white;border:1px solid #e2e8f0;border-radius:8px;padding:6px;
  box-shadow:0 4px 16px rgba(0,0,0,.15);min-width:220px;z-index:7}
.tb-popup.open{display:flex}
#topbar .tb-popup{bottom:auto;top:36px;color:#334155}
/* the settings are all rows of a label and a control */
#settings-menu{width:384px;gap:6px;padding:10px;max-height:calc(100vh - 120px);overflow-y:auto}
.set-row{display:grid;grid-template-columns:104px 1fr;gap:10px;align-items:center;justify-items:start;font-size:12px;color:#334155;padding:0 6px}
.set-row .seg-group,.set-row .set-btns{width:100%}
.set-btns{display:flex;flex-wrap:wrap;gap:4px}
#settings-menu .diag-btn{width:auto;justify-content:center;font-size:11px;padding:0 8px}
#settings-menu .set-btns .diag-btn{box-shadow:none}
.tb-popup select{height:30px;padding:0 6px;border:1px solid #e2e8f0;border-radius:6px;background:#fff;color:#475569;font-size:12px}
.set-row select{width:100%}
label.set-row{cursor:pointer}
#auto-expand{accent-color:#3b82f6;width:15px;height:15px}
#depth-ctrl{display:none;margin-bottom:6px}
#depth-ctrl.visible{display:grid}
/* the same two controls sit in the focus bar while a table is focused */
#reach-focus{flex-shrink:0}
#reach-focus #reach-ctrl{display:flex;gap:10px}
#reach-focus .set-row{white-space:nowrap;display:flex;gap:6px;margin:0;padding:0;color:inherit;font-size:11px}
#focus-bar .seg-group .diag-btn{height:24px;min-width:24px;border-radius:0;padding:0 7px}
#btn-highlight{margin-right:auto}
body.highlighting #btn-highlight{display:none}
body:not(.highlighting) #word-search-box{display:none}
body.dark .set-row{color:#cbd5e1}
body.dark .tb-popup select{background:#0f172a;border-color:#334155;color:#cbd5e1}
.schema-out{display:flex;flex-direction:column;gap:4px}
.tb-popup .diag-btn{width:100%;justify-content:flex-start;font-size:11px;padding:0 10px}
body.dark .tb-popup{background:#1e293b;border-color:#334155}
.tb-popup-caption{font-size:10px;font-weight:700;color:#94a3b8;text-transform:uppercase;
  letter-spacing:.5px;padding:2px 6px}
.tb-popup-check{display:flex;align-items:center;gap:6px;font-size:11px;color:#334155;
  padding:3px 6px;cursor:pointer;border-radius:4px}
.tb-popup-check:hover{background:#f1f5f9}
.tb-popup-check input{accent-color:#3b82f6}
.tb-popup-sep{height:1px;background:#e2e8f0;margin:2px 4px}
/* one row per export format: a label plus copy/download side by side —
   keeps 4 formats x 2 actions to 4 compact rows instead of 8 stacked
   full-width buttons */
.tb-export-row{display:grid;grid-template-columns:60px 1fr 1fr;gap:4px;align-items:center;padding:0 6px}
.tb-export-fmt{font-size:11px;font-weight:600;color:#475569}
.tb-export-row .diag-btn{width:100%;justify-content:center;font-size:10px;padding:0 4px}
body.dark .tb-popup-check{color:#cbd5e1}
body.dark .tb-popup-check:hover{background:#334155}
body.dark .tb-popup-sep{background:#334155}
body.dark .tb-export-fmt{color:#cbd5e1}
#help-group{position:relative}
#help-menu{min-width:280px}
.help-row{display:grid;grid-template-columns:1fr auto;gap:12px;align-items:baseline;
  font-size:11px;color:#334155;padding:2px 6px}
.help-k{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:10px;color:#475569;white-space:nowrap}
.help-link{font-size:11px;padding:3px 6px;color:#2563eb;text-decoration:none}
.help-link:hover{text-decoration:underline}
body.dark .help-row{color:#cbd5e1}
body.dark .help-k{color:#94a3b8}
body.dark .help-link{color:#60a5fa}

/* ── word-search / highlight (toolbar) ── */
#word-search-box{height:30px;display:flex;align-items:center;gap:4px;padding:0 4px 0 8px;
  background:white;border:1px solid #e2e8f0;border-radius:6px;box-shadow:0 1px 3px rgba(0,0,0,.08);
  margin-right:auto}
#word-search-box.bad-re{border-color:#dc2626}
#word-search{width:90px;border:none;outline:none;font-size:12px;background:transparent;
  transition:width .15s}
#word-search:focus{width:150px}
#word-search-count{font-size:10px;color:#94a3b8;min-width:12px;text-align:center;flex-shrink:0}
#word-search-box.bad-re #word-search-count{color:#dc2626;font-weight:700}
#word-search-clear{border:none;background:none;cursor:pointer;font-size:10px;color:#94a3b8;
  padding:2px 4px;line-height:1;flex-shrink:0;visibility:hidden}
#word-search-box.has-query #word-search-clear{visibility:visible}
#word-search-box.has-query #word-search-count{color:#b45309}
#word-search-clear:hover{color:#475569}
body.dark #word-search-box{background:#1e293b;border-color:#334155}
body.dark #word-search{color:#e2e8f0}
body.dark #word-search-count{color:#64748b}
body.dark #word-search-box.has-query #word-search-count{color:#fbbf24}
body.dark #word-search-clear{color:#64748b}
body.dark #word-search-clear:hover{color:#cbd5e1}

/* ── focus bar (dialog-like header while focused) ── */
#focus-bar{position:absolute;top:0;left:0;right:0;height:36px;z-index:6;
  display:none;align-items:center;gap:10px;padding:0 12px;
  background:#eff6ff;border-bottom:2px solid #3b82f6;font-size:12px;color:#1e3a5f}
body.focus-mode #focus-bar{display:flex}
#focus-bar-label{font-weight:700;white-space:nowrap}
#focus-bar .fb-hint{color:#64748b;font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#focus-bar .fb-sep{flex:1}
#focus-bar>button{border:1px solid #bfdbfe;background:#fff;border-radius:5px;
  padding:3px 9px;font-size:11px;color:#1d4ed8;cursor:pointer;white-space:nowrap}
#focus-bar>button:hover{background:#dbeafe}
#focus-bar-close{font-weight:600}
body.focus-mode #legend{top:46px}
body.focus-mode #center-pane{box-shadow:inset 0 0 0 2px #3b82f6}
body.focus-mode #table-list input[type=checkbox]{opacity:.35}

/* ── legend ── */
/* The legend is a passive HUD overlay: its panel floats over the canvas and
   must not swallow clicks/drags meant for the tables underneath it (at
   1600px it spans ~753x527 and covers real nodes). pointer-events:none on
   the panel is what makes that true — #legend-body's own :none below was
   always dead on its own, because a click passing through a child still
   landed on this parent. Everything interactive re-enables :auto
   explicitly: the collapse header here, the note links/entries further
   down. */
#legend{position:absolute;top:10px;left:10px;background:rgba(255,255,255,.92);
  border:1px solid #e2e8f0;border-radius:6px;padding:5px 10px 7px;font-size:10px;
  color:#64748b;pointer-events:none}
#legend-head{display:flex;align-items:center;justify-content:space-between;gap:10px;
  font-weight:700;letter-spacing:.4px;color:#94a3b8;cursor:pointer;user-select:none;
  pointer-events:auto}
#legend-toggle{border:none;background:none;cursor:pointer;color:#94a3b8;font-size:10px;padding:0;
  pointer-events:auto}
#legend.collapsed #legend-body{display:none}
#legend.collapsed{padding:5px 10px}
#legend-body{margin-top:4px;pointer-events:none}
#legend .lr{display:flex;align-items:center;gap:6px;margin-bottom:2px}
#legend .lhint{margin-top:5px;padding-top:5px;border-top:1px solid #f1f5f9;color:#94a3b8;
  font-size:9px;line-height:1.6}

/* ── right pane ── */
#right-pane{width:280px;flex-shrink:0;background:#fff;border-left:1px solid #e2e8f0;
  display:flex;flex-direction:column;overflow:hidden;min-height:0}
#table-details{flex:1;overflow-y:auto;padding:12px;min-height:0}
.empty-state{color:#94a3b8;font-size:12px;text-align:center;margin-top:40px;line-height:1.8}
/* ── schema overview: the right pane while nothing is selected ── */
.ov-stats{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.ov-stat{padding:8px 10px;border-radius:6px;background:#f8fafc}
.ov-num{font-size:20px;font-weight:700;color:#1e293b;line-height:1.2;font-variant-numeric:tabular-nums}
.ov-lbl{font-size:10px;color:#64748b}
.ov-row{display:grid;grid-template-columns:1fr auto;gap:2px 8px;width:100%;padding:4px 6px;border:none;
  border-radius:4px;background:none;color:#334155;text-align:left;cursor:pointer;font:11px 'SF Mono','Fira Code',monospace}
.ov-row:hover{background:#f1f5f9}
.ov-row .ov-name{overflow-wrap:anywhere}
.ov-row .ov-cnt{color:#64748b}
.ov-bar{grid-column:1/-1;height:3px;border-radius:2px;background:#3b82f6}
.ov-hint{margin-top:16px;font-size:11px;line-height:1.6;color:#64748b}
.ov-made{display:inline-block;margin-top:14px;font-size:10px;color:#64748b;text-decoration:none}
.ov-made:hover{text-decoration:underline}
body.dark .ov-stat{background:#1e293b}
body.dark .ov-num{color:#e2e8f0}
body.dark .ov-row{color:#cbd5e1}
body.dark .ov-row:hover{background:#1e293b}
body.dark .ov-lbl,body.dark .ov-row .ov-cnt,body.dark .ov-hint,body.dark .ov-made{color:#94a3b8}
.detail-name{font-size:15px;font-weight:700;font-family:'SF Mono','Fira Code',monospace;
  color:#1e293b;margin-bottom:12px;padding-bottom:8px;border-bottom:2px solid #1e293b;word-break:break-all}
.word-mark{background:#fde68a;color:#713f12;border-radius:2px;padding:0 1px}
.sec-title{font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;
  letter-spacing:.6px;margin:14px 0 5px}
.col-list{display:flex;flex-direction:column;gap:2px}
.col-entry{padding:3px 6px;border-radius:4px;background:#f8fafc}
.badge{font-size:9px;font-weight:700;padding:1px 4px;border-radius:3px;flex-shrink:0;min-width:22px;text-align:center}
.bdg-pk{background:#fef08a;color:#713f12}
.bdg-fk{background:#bfdbfe;color:#1e3a5f}
.bdg-mt{background:transparent;min-width:22px}
.col-cn{font-family:monospace;font-size:11px;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.col-ct{color:#64748b;font-size:10px;font-family:monospace;flex-shrink:0}
.col-null{color:#94a3b8;font-size:10px;flex-shrink:0}
.col-main{display:flex;align-items:center;gap:5px}
.col-comment{font-size:10px;color:#64748b;margin:1px 0 0 27px;line-height:1.4}
.tbl-comment{font-size:11px;color:#64748b;margin:-8px 0 10px;line-height:1.5}
.idx-list{display:flex;flex-direction:column;gap:3px}
.idx-entry{padding:4px 8px;border-radius:4px;background:#f8fafc;border-left:3px solid #cbd5e1}
.idx-name{font-family:monospace;font-size:11px;font-weight:600;color:#1e293b;display:flex;align-items:center;gap:6px}
.idx-cols{font-size:10px;color:#64748b;font-family:monospace}
.badge-uq{font-size:8px;background:#dcfce7;color:#166534;padding:0 4px;border-radius:3px;font-family:sans-serif}
.assoc-list{display:flex;flex-direction:column;gap:3px}
.assoc-entry{padding:5px 8px;border-radius:4px;background:#f8fafc;border-left:3px solid #e2e8f0}
.assoc-entry.t-has_many{border-left-color:#6366f1}
.assoc-entry.t-belongs_to{border-left-color:#10b981}
.assoc-entry.t-has_one{border-left-color:#f59e0b}
.assoc-entry.t-habtm,.assoc-entry.t-through{border-left-color:#ec4899}
.atype{font-size:10px;color:#64748b}
.badge-inf{font-size:9px;background:#fef9c3;color:#854d0e;padding:0 4px;border-radius:3px}
.badge-dbfk{font-size:9px;background:#dbeafe;color:#1e3a5f;padding:0 4px;border-radius:3px}
.badge-schemafk{font-size:9px;background:#ccfbf1;color:#0f766e;padding:0 4px;border-radius:3px}
.badge-manual{font-size:9px;background:#ede9fe;color:#5b21b6;padding:0 4px;border-radius:3px}
.aname{font-family:monospace;font-size:12px;font-weight:600;color:#1e293b}
.atarget{font-size:11px;color:#64748b;margin-top:1px}
.atarget a{color:#3b82f6;cursor:pointer;text-decoration:none}
.atarget a:hover{text-decoration:underline}
.atarget .not-in-view{color:#94a3b8;font-style:italic}
.athrough{font-size:10px;color:#94a3b8}
.atarget .add-target{color:#64748b;cursor:pointer;text-decoration:none;border-bottom:1px dashed #cbd5e1}
.atarget .add-target:hover{color:#1d4ed8;border-bottom-color:#1d4ed8}

/* ── notes (notes Phase 1) ── */
.note-list{display:flex;flex-direction:column;gap:4px}
.note-entry{padding:5px 8px;border-radius:4px;background:#f8fafc;border-left:3px solid #0d9488}
.note-title{font-size:11px;font-weight:700;color:#0f766e;margin-bottom:2px}
.note-text{font-size:11px;color:#334155;line-height:1.5;white-space:pre-wrap}
.note-links{margin-top:3px;display:flex;flex-direction:column;gap:1px}
.note-links a{font-size:10px;color:#0d9488;text-decoration:none}
.note-links a:hover{text-decoration:underline}
.assoc-notes{margin-top:4px}
.assoc-notes .note-entry{background:transparent;padding:4px 0 0 6px;border-left-width:2px}
#legend-notes{margin-top:6px;padding-top:6px;border-top:1px solid #f1f5f9;pointer-events:none}
#legend-notes:empty,#legend-notes[style*="display: none"]{border-top:none;padding-top:0;margin-top:0}
#legend-notes a,#legend-notes .note-entry{pointer-events:auto}
.lgn-title{font-size:9px;font-weight:700;color:#94a3b8;text-transform:uppercase;
  letter-spacing:.6px;margin-bottom:4px}
#legend-notes .note-entry{max-width:230px}
.note-hit{font-size:9px;background:#ccfbf1;color:#0f766e;padding:1px 4px;border-radius:3px;
  flex-shrink:0;margin-left:4px}
.table-item.note-banner label{cursor:pointer;color:#0f766e;font-size:11px;gap:6px}

/* ── multi-select align/distribute panel ── */
.msel-btns{display:grid;grid-template-columns:1fr 1fr;gap:5px}
.msel-btns .diag-btn{width:100%;font-size:11px;justify-content:flex-start;padding:0 10px}
.msel-btns .diag-btn:disabled{opacity:.4;cursor:not-allowed}
.msel-btns .diag-btn:disabled:hover{background:white}
.msel-list{display:flex;flex-direction:column;gap:3px}
.msel-chip{display:flex;align-items:center;justify-content:space-between;gap:6px;
  padding:4px 8px;border-radius:4px;background:#f8fafc}
.msel-cn{font-family:monospace;font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.msel-remove{border:none;background:none;color:#94a3b8;cursor:pointer;font-size:11px;flex-shrink:0;padding:0 2px}
.msel-remove:hover{color:#ef4444}

/* ── toast ── */
#toast{position:fixed;bottom:56px;left:50%;transform:translateX(-50%);
  background:#1e293b;color:#f8fafc;padding:8px 16px;border-radius:8px;
  font-size:12px;pointer-events:none;opacity:0;transition:opacity .25s;z-index:100}
#toast.show{opacity:1}

/* ── groups (groups Phase 1) — group-layer frames, backmost in #er-main ──
   fill/stroke COLOR itself comes from each group's inline style attribute
   (already hex-validated server-side); these classes only set the shape
   properties that don't vary per group. */
#group-layer{pointer-events:none}
.grp-rect{fill-opacity:.06;stroke-width:1.5;stroke-opacity:.55;pointer-events:none}
.grp-chip{cursor:move;pointer-events:auto}
.grp-label-bg{fill-opacity:.16;stroke:none}
.grp-label-text{fill:#1e293b;font-size:11px;font-weight:700;
  font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;user-select:none}
body.dark .grp-rect{fill-opacity:.1;stroke-opacity:.7}
body.dark .grp-label-bg{fill-opacity:.28}
body.dark .grp-label-text{fill:#f1f5f9}

/* ── SVG node ── */
.er-node{cursor:pointer}
.er-node .n-shadow{fill:rgba(0,0,0,.07)}
.er-node .n-bg{fill:#fff;stroke:#cbd5e1;stroke-width:1}
.er-node.sel .n-bg{stroke:#3b82f6;stroke-width:2}
.er-node .n-hdr{fill:#1e293b}
/* auto-expanded (shown by expansion, not by its own checkbox) */
.er-node.auto .n-hdr{fill:#64748b}
.er-node.auto .n-bg{stroke-dasharray:5 3}
/* kept (auto-expand was turned off, but this table was left on screen
   rather than yanked away) — a visibly different, finer dash than 'auto'
   so the two dashed states never look identical side by side */
.er-node.kept .n-hdr{fill:#52606d}
.er-node.kept .n-bg{stroke-dasharray:2 2}
/* ✓ badge on expansion roots (checked tables) */
.er-node .n-root{fill:#4ade80;font-size:11px;font-weight:700}
.er-node.sel .n-hdr,.er-node.center .n-hdr{fill:#1d4ed8}
.er-node.flash .n-bg{animation:nodeflash 1.2s ease-out}
@keyframes nodeflash{0%{stroke:#f59e0b;stroke-width:8}100%{stroke:#3b82f6;stroke-width:2}}
.er-node .n-title{fill:#f8fafc;font-size:12px;font-weight:700;font-family:'SF Mono','Fira Code',monospace}
.er-node .n-title .n-logical{font-size:11px;font-weight:400;opacity:.7}
.er-node .n-title .n-namehit{fill:#f59e0b;opacity:1}
.er-node .n-alt{fill:#f8fafc}
.er-node .n-colhit{fill:#fef3c7}
/* toolbar word-search highlight — amber, distinct from the cyan/amber-ish
   colHighlight above so "found via Enter-locate" and "matches the live
   Highlight box" read as related but not identical signals */
.er-node.word-hit .n-bg{stroke:#f59e0b;stroke-width:2.5}
.er-node.word-dim{opacity:.45}
.er-node .n-wordhit{fill:#fde68a}
.er-node .n-cn{fill:#1e293b;font-size:11px;font-family:'SF Mono','Fira Code',monospace}
.er-node .n-ct{fill:#64748b;font-size:10px;font-family:'SF Mono','Fira Code',monospace}
.er-node .n-bpk{fill:#fef08a}
.er-node .n-bfk{fill:#bfdbfe}
.er-node .n-tpk{fill:#713f12;font-size:9px;font-weight:700;font-family:sans-serif}
.er-node .n-tfk{fill:#1e3a5f;font-size:9px;font-weight:700;font-family:sans-serif}
.er-node .n-more{fill:#94a3b8;font-size:10px;font-family:sans-serif}
.er-node .n-mode{fill:#64748b;font-size:11px;cursor:pointer}
.er-node .n-mode:hover{fill:#f8fafc}
.er-node .n-sctrack{fill:#e2e8f0}
.er-node .n-scthumb{fill:#94a3b8}
/* ring depth tint for focused view */
.er-node.ring-1 .n-hdr{fill:#1e3a5f}
.er-node.ring-2 .n-hdr{fill:#374151}
.er-node.ring-3 .n-hdr{fill:#4b5563}

/* ── SVG edge (standard ER notation: cardinality via end markers) ── */
.er-edge{pointer-events:none}
.er-edge path{fill:none;stroke:#64748b;stroke-width:1.5;opacity:.75}
.er-edge.t-nn path{stroke-dasharray:6 3}
/* inferred from FK column names (no explicit association) */
.er-edge.inf path{opacity:.4;stroke-dasharray:2 4}
/* edges touching the selected table */
.er-edge.hl path{stroke:#2563eb;stroke-width:2;opacity:1}
.er-edge.hl .e-ltxt{fill:#2563eb}
.er-edge .e-lbg{fill:white;opacity:.88}
.er-edge .e-ltxt{font-size:10px;font-family:sans-serif;fill:#64748b}
body.no-edge-labels .e-lbg,body.no-edge-labels .e-ltxt{display:none}
/* physical/logical name display mode — the node header always renders
   both tspans (see drawNode); which one(s) show is decided here, purely
   by CSS, so exports can apply a different mode via the same rule shape
   injected into the export stylesheet instead of a second render path */
body.namemode-physical .n-logical,body.namemode-physical .n-paren{display:none}
body.namemode-logical .er-node.has-logical .n-physical,
body.namemode-logical .er-node.has-logical .n-paren{display:none}
#legend .lsvg{flex-shrink:0}

/* ── dark mode ── */
body.dark{background:#0b1220;color:#cbd5e1}
body.dark #left-pane,body.dark #right-pane{background:#0f172a;border-color:#1e293b}
/* secondary/dimmed text in dark mode, one step brighter across the board
   than the first pass (still dimmer than primary text, just legible) */
body.dark .pane-title{color:#94a3b8;border-color:#1e293b}
body.dark #left-controls{border-color:#1e293b}
body.dark #left-controls button{background:#1e293b;border-color:#334155;color:#cbd5e1}
body.dark #left-controls button:hover{background:#334155}
body.dark #search-box{border-color:#1e293b}
body.dark #search-box input{background:#1e293b;border-color:#334155;color:#e2e8f0}
body.dark .table-item label{color:#cbd5e1}
body.dark .table-item label:hover{background:#1e293b}
body.dark .table-item.selected label{background:#172554}
body.dark .table-item.focused label{background:#1e3a8a;color:#bfdbfe}
body.dark .rel-badge{background:#1e293b;color:#94a3b8}
body.dark .col-hit{background:#164e63;color:#a5f3fc}
body.dark .kind-tag{background:#1e293b;color:#94a3b8}
body.dark .kind-tag-retained{background:#134e4a;color:#5eead4}
body.dark .root-icon{color:#4ade80}
body.dark #center-pane{background:#0b1220;
  background-image:linear-gradient(rgba(148,163,184,.07) 1px,transparent 1px),
    linear-gradient(90deg,rgba(148,163,184,.07) 1px,transparent 1px)}
body.dark #legend,body.dark .diag-btn,body.dark .expand-tab{background:#0f172a;border-color:#334155;color:#cbd5e1}
body.dark .diag-btn:hover{background:#1e293b}
body.dark .diag-btn.active{background:#1e3a5f;border-color:#3b82f6;color:#bfdbfe}
body.dark .diag-btn:disabled:hover{background:#0f172a}
body.dark #focus-bar{background:#172554;border-color:#3b82f6;color:#bfdbfe}
body.dark #focus-bar .fb-hint{color:#93c5fd}
body.dark #focus-bar>button{background:#0f172a;border-color:#1e40af;color:#93c5fd}
body.dark #hidden-bar{background:#450a0a;border-color:#7f1d1d;color:#fca5a5}
body.dark #canvas-empty{color:#94a3b8}
body.dark .detail-name{color:#e2e8f0;border-color:#e2e8f0}
body.dark .word-mark{background:#78350f;color:#fde68a}
body.dark .col-entry,body.dark .assoc-entry,body.dark .idx-entry,body.dark .msel-chip,body.dark .note-entry{background:#1e293b}
body.dark .note-entry{border-left-color:#2dd4bf}
body.dark .assoc-notes .note-entry{background:transparent}
body.dark .note-title{color:#5eead4}
body.dark .note-text{color:#cbd5e1}
body.dark .note-links a{color:#2dd4bf}
body.dark #legend-notes{border-color:#1e293b}
body.dark .note-hit{background:#134e4a;color:#5eead4}
body.dark .table-item.note-banner label{color:#5eead4}
body.dark .idx-name{color:#e2e8f0}
body.dark .col-cn,body.dark .aname,body.dark .msel-cn{color:#e2e8f0}
body.dark .empty-state{color:#94a3b8}
body.dark .er-node .n-bg{fill:#1e293b;stroke:#334155}
body.dark .er-node .n-alt{fill:#263447}
body.dark .er-node .n-cn{fill:#e2e8f0}
body.dark .er-node .n-ct{fill:#aab6c7}
body.dark .er-node .n-colhit{fill:#713f12}
body.dark .er-node.word-hit .n-bg{stroke:#fbbf24}
body.dark .er-node .n-wordhit{fill:#92400e}
/* headers had no dark override at all, so they silently inherited the
   light-mode fill (#1e293b) — identical to the dark-mode body color right
   above, making every table's title bar invisible against its own body.
   Light mode gets its contrast from a dark header on a near-white body
   (max lightness gap); mirroring that in dark mode means a header
   noticeably *lighter* than the body, not just one shade darker-of-dark —
   auto-expanded (dashed, de-emphasized) nodes get the dimmer, closer-to-
   body tone instead, matching their already-subdued border treatment */
body.dark .er-node .n-hdr{fill:#475569}
body.dark .er-node.auto .n-hdr{fill:#334155}
/* kept: distinct from both the plain dark header and 'auto' — same finer
   dash pattern carries over from the light-mode rule above */
body.dark .er-node.kept .n-hdr{fill:#3f4b5c}
body.dark .er-node.ring-1 .n-hdr{fill:#2952cc}
body.dark .er-node.ring-2 .n-hdr{fill:#4a5f8f}
body.dark .er-node.ring-3 .n-hdr{fill:#525f78}
/* the theme-independent .sel/.center rule (#1d4ed8) has lower specificity
   than body.dark .er-node .n-hdr above (extra "body" type selector), so
   without this it silently lost to the plain dark-mode default and a
   selected/focused node's header looked identical to every other node's */
body.dark .er-node.sel .n-hdr,body.dark .er-node.center .n-hdr{fill:#3b82f6}
body.dark .er-edge .e-lbg{fill:#0b1220}
body.dark .divider:hover,body.dark .divider.dragging{background:#1d4ed8}

/* ── small screens: the diagram gets the full width, the table list slides in
   from the left and the details come up from the bottom. The width is also in
   the script (smallScreen). ── */
@media (max-width:760px){
  #topbar{gap:8px;padding:0 10px;overflow-x:auto;scrollbar-width:none}
  #topbar>*{flex-shrink:0}
  #topbar h1{max-width:48vw;overflow:hidden;text-overflow:ellipsis}
  #main{position:relative}
  .divider{display:none}
  #left-pane,#right-pane{position:absolute;bottom:0;left:0;z-index:20;box-shadow:0 0 24px rgba(15,23,42,.28)}
  #left-pane{top:0;width:min(300px,84vw)!important}
  #right-pane{right:0;width:auto!important;height:min(56%,460px);border-left:none;border-radius:14px 14px 0 0}
  .collapse-btn{min-width:40px;min-height:32px;font-size:0}
  .collapse-btn::after{content:'✕';font-size:15px}
  .expand-tab{width:28px;height:60px;font-size:12px}
  .table-item label{padding:8px 10px}
  .table-item .hide-btn{visibility:visible;padding:6px}
  #left-controls button{padding:8px 5px}
  /* iOS zooms the page in on a focused input below 16px */
  input[type=text],textarea,select{font-size:16px!important}
  #diagram-toolbar{left:0;right:0;bottom:0;padding:8px 10px;flex-wrap:nowrap;justify-content:flex-start;
    overflow-x:auto;scrollbar-width:none;background:rgba(248,250,252,.92);border-top:1px solid #e2e8f0}
  #diagram-toolbar>*{flex-shrink:0}
  .diag-btn{height:36px;min-width:36px}
  #info-bar{display:none}
  .tb-btn{height:32px}
  #word-search-box{height:36px;margin-right:0}
  /* fixed: the scrolling toolbar would clip them */
  #topbar .tb-popup,.tb-popup{position:fixed;left:10px;right:10px;top:auto;bottom:62px;width:auto;max-height:70vh;max-height:70dvh;overflow-y:auto;z-index:30}
  #topbar .tb-btn{padding:0 9px}
  #settings-menu{width:auto}
  #focus-bar{height:auto;min-height:36px;flex-wrap:wrap;padding:6px 12px}
  #focus-bar .fb-hint{display:none}
  #toast{bottom:70px;max-width:92vw}
  .modal-dialog{width:100vw;height:100vh;height:100dvh;border-radius:0}
  body.dark #diagram-toolbar{background:rgba(11,18,32,.92);border-color:#334155}
}
@media (pointer:coarse){
  #er-svg{-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
}

/* ── print ── */
@media print{
  #topbar,#left-pane,#right-pane,#diagram-toolbar,.divider,#legend,
  #focus-bar,.expand-tab,#toast,#diff-bar button{display:none!important}
  #center-pane{box-shadow:none!important;background:#fff!important;background-image:none!important}
  body{background:#fff}
}
/* ── Schema Grid Modal & Table Styling ── */
.modal-backdrop {
  position: fixed;
  top: 0; left: 0; right: 0; bottom: 0;
  background: rgba(15, 23, 42, 0.65);
  backdrop-filter: blur(3px);
  z-index: 9000;
  display: flex;
  align-items: center;
  justify-content: center;
}
.modal-backdrop.hidden {
  display: none!important;
}
.modal-dialog {
  width: 96vw;
  max-width: 1600px;
  height: 90vh;
  background: #ffffff;
  border: 1px solid #cbd5e1;
  border-radius: 8px;
  box-shadow: 0 20px 25px -5px rgba(0,0,0,0.15), 0 8px 10px -6px rgba(0,0,0,0.1);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  color: #0f172a;
}
body.dark .modal-dialog {
  background: #0f172a;
  border-color: #334155;
  color: #f8fafc;
}
.modal-hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 16px;
  background: #f8fafc;
  border-bottom: 1px solid #e2e8f0;
  gap: 12px;
  flex-wrap: wrap;
}
body.dark .modal-hdr {
  background: #1e293b;
  border-color: #334155;
}
.modal-title-area {
  display: flex;
  align-items: center;
  gap: 24px;
}
.modal-title-text {
  font-weight: 700;
  font-size: 15px;
}
.modal-tabs {
  display: flex;
  background: #e2e8f0;
  border-radius: 6px;
  padding: 2px;
  gap: 2px;
}
body.dark .modal-tabs {
  background: #334155;
}
.modal-tab-btn {
  border: none;
  background: transparent;
  padding: 4px 12px;
  font-size: 12px;
  font-weight: 600;
  color: #64748b;
  border-radius: 4px;
  cursor: pointer;
}
body.dark .modal-tab-btn {
  color: #94a3b8;
}
.modal-tab-btn.active {
  background: #ffffff;
  color: #0f172a;
  box-shadow: 0 1px 2px rgba(0,0,0,0.05);
}
body.dark .modal-tab-btn.active {
  background: #0f172a;
  color: #f8fafc;
}
.modal-ctrls, .modal-hdr-right {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.modal-search-wrapper {
  position: relative;
  display: flex;
  align-items: center;
}
.modal-search-wrapper input {
  padding: 4px 24px 4px 8px;
  border: 1px solid #cbd5e1;
  border-radius: 4px;
  font-size: 12px;
  width: 200px;
  background: #ffffff;
  color: #0f172a;
}
body.dark .modal-search-wrapper input {
  background: #0f172a;
  border-color: #475569;
  color: #f8fafc;
}
.modal-search-wrapper button {
  position: absolute;
  right: 4px;
  border: none;
  background: transparent;
  color: #94a3b8;
  cursor: pointer;
}
.modal-close {
  border: none;
  background: transparent;
  font-size: 18px;
  color: #64748b;
  cursor: pointer;
  padding: 2px 8px;
}
body.dark .modal-close {
  color: #94a3b8;
}
.modal-bdy {
  flex: 1;
  overflow: auto;
  padding: 12px 16px;
}
.schema-grid-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  text-align: left;
}
.schema-grid-table th {
  white-space: nowrap;
  position: sticky;
  top: 0;
  background: #f1f5f9;
  padding: 8px 10px;
  border-bottom: 2px solid #cbd5e1;
  font-weight: 600;
  z-index: 1;
}
body.dark .schema-grid-table th {
  background: #1e293b;
  border-color: #475569;
}
.schema-grid-table td {
  padding: 6px 10px;
  border-bottom: 1px solid #e2e8f0;
  vertical-align: top;
}
body.dark .schema-grid-table td {
  border-color: #334155;
}
.schema-grid-table tr:hover td {
  background: #f8fafc;
}
body.dark .schema-grid-table tr:hover td {
  background: #1e293b;
}
.grid-badge {
  display: inline-block;
  padding: 1px 5px;
  border-radius: 3px;
  font-size: 10px;
  font-weight: 700;
  margin-right: 4px;
}
.grid-badge-pk { background: #fee2e2; color: #dc2626; }
.grid-badge-fk { background: #e0e7ff; color: #4338ca; }
.grid-badge-uq { background: #fef3c7; color: #d97706; }
.grid-badge-idx { background: #f1f5f9; color: #475569; }
.grid-badge-group { background: #ccfbf1; color: #0f766e; }
.grid-badge-notes { background: #dcfce7; color: #15803d; }
body.dark .grid-badge-pk { background: #7f1d1d; color: #fca5a5; }
body.dark .grid-badge-fk { background: #3730a3; color: #c7d2fe; }
body.dark .grid-badge-uq { background: #78350f; color: #fde68a; }
body.dark .grid-badge-idx { background: #334155; color: #cbd5e1; }
body.dark .grid-badge-group { background: #134e4a; color: #99f6e4; }
body.dark .grid-badge-notes { background: #14532d; color: #86efac; }
.grid-table-link {
  color: #2563eb;
  cursor: pointer;
  font-weight: 600;

  text-decoration: none;
}
.grid-table-link:hover {
  text-decoration: underline;
}
body.dark .grid-table-link {
  color: #60a5fa;
}
.grid-note-text {
  font-size: 11px;
  line-height: 1.4;
  color: #15803d;
  background: #f0fdf4;
  border: 1px solid #bbf7d0;
  border-radius: 4px;
  padding: 4px 8px;
  white-space: pre-wrap;
  max-width: 360px;
  margin-top: 2px;
}
body.dark .grid-note-text {
  color: #86efac;
  background: #052e16;
  border-color: #14532d;
}
.grid-key-detail {
  font-size: 11px;
  color: #475569;
  margin-top: 2px;
}
body.dark .grid-key-detail {
  color: #94a3b8;
}
.grid-note-cell {
  position: relative;
  min-width: 130px;
}
.grid-note-btn {
  background: transparent;
  border: 1px dashed #cbd5e1;
  color: #64748b;
  border-radius: 4px;
  font-size: 11px;
  padding: 2px 6px;
  cursor: pointer;
  transition: all 0.15s ease;
}
.grid-note-btn:hover {
  background: #f1f5f9;
  color: #0f172a;
  border-color: #94a3b8;
}
body.dark .grid-note-btn {
  border-color: #475569;
  color: #94a3b8;
}
body.dark .grid-note-btn:hover {
  background: #334155;
  color: #f8fafc;
}
.grid-note-edit-btn {
  border: none;
  background: none;
  font-size: 12px;
  padding: 0 3px;
  opacity: 0.6;
  cursor: pointer;
}
.grid-note-edit-btn:hover {
  opacity: 1;
}
.grid-note-content {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  justify-content: space-between;
}
.grid-inline-editor {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-top: 2px;
}
.grid-inline-editor textarea {
  width: 100%;
  min-height: 52px;
  font-size: 11px;
  padding: 4px 6px;
  border: 1px solid #3b82f6;
  border-radius: 4px;
  background: #ffffff;
  color: #0f172a;
  box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.2);
  resize: vertical;
  font-family: inherit;
}
body.dark .grid-inline-editor textarea {
  background: #0f172a;
  color: #f8fafc;
  border-color: #60a5fa;
}
.grid-inline-actions {
  display: flex;
  gap: 4px;
  justify-content: flex-end;
}
.grid-inline-actions button {
  font-size: 10px;
  padding: 2px 6px;
  border-radius: 3px;
  cursor: pointer;
  border: 1px solid #cbd5e1;
}
.grid-inline-save {
  background: #2563eb;
  color: white;
  border-color: #2563eb !important;
}
.grid-inline-save:hover {
  background: #1d4ed8;
}
.grid-inline-cancel {
  background: #f1f5f9;
  color: #475569;
}
body.dark .grid-inline-cancel {
  background: #334155;
  color: #cbd5e1;
  border-color: #475569;
}
.grid-inline-modal {
  background: transparent;
  color: #64748b;
  border-color: transparent !important;
}
.grid-inline-modal:hover {
  text-decoration: underline;
  color: #2563eb;
}
.config-dirty-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: #fef3c7;
  color: #92400e;
  border: 1px solid #fcd34d;
  padding: 2px 8px;
  border-radius: 12px;
  font-size: 11px;
  font-weight: 600;
  margin-left: 6px;
  user-select: none;
  cursor: pointer;
  transition: all 0.2s ease;
}
.config-dirty-badge.clean {
  background: #dcfce7;
  color: #166534;
  border-color: #86efac;
}
.config-dirty-badge.hidden {
  display: none;
}
body.dark .config-dirty-badge {
  background: #78350f;
  color: #fef3c7;
  border-color: #b45309;
}
body.dark .config-dirty-badge.clean {
  background: #14532d;
  color: #dcfce7;
  border-color: #15803d;
}
.badge-proposed {
  background: #fef08a;
  color: #854d0e;
  border: 1px solid #fde047;
  font-size: 10px;
  font-weight: 700;
  padding: 1px 4px;
  border-radius: 3px;
  margin-left: 4px;
}
body.dark .badge-proposed {
  background: #713f12;
  color: #fef08a;
  border-color: #a16207;
}
</style>
</head>
<body>
<div id="topbar">
  <h1>__TITLE__</h1>
  <span class="sep"></span>
  <span id="info-bar"></span>
  <div class="tb-group" id="views-group">
    <button class="tb-btn" id="btn-views" title="Save the current view, or go back to a saved one" aria-haspopup="true">Views ▾</button>
    <div id="views-menu" class="tb-popup">
      <select id="view-sel" title="Load a saved view"><option value="">Views...</option></select>
      <button id="view-save" class="diag-btn" title="Save the current view (checks, bans, positions, expansion settings) under a name">💾 Save this view</button>
      <button id="view-del" class="diag-btn" title="Delete the selected view">🗑 Delete the selected view</button>
    </div>
  </div>
  <button id="view-share" class="tb-btn" title="Copy a share link with the current view embedded (opening it reproduces this view)">🔗 Share</button>
  <div class="tb-group" id="export-group">
    <button class="tb-btn primary" id="btn-export-toggle" title="Export the diagram" aria-haspopup="true">⬇ Export</button>
    <span id="config-dirty-badge" class="config-dirty-badge hidden" title="Unexported proposed changes exist (auto-saved locally). Click to export Config JSON or Updated HTML.">⚠️ Unexported changes</span>
    <div id="export-menu" class="tb-popup">
      <div class="tb-popup-caption">Image options</div>
      <label class="tb-popup-check"><input type="checkbox" id="export-opt-labels" checked> Join-table labels (⇢)</label>
      <label class="tb-popup-check"><input type="checkbox" id="export-opt-roots"> ✓ root badges</label>
      <div class="tb-export-row" style="grid-template-columns:60px 1fr" title="Independent of the live view's own Both/Physical/Logical toggle in the toolbar">
        <span class="tb-export-fmt">Names</span>
        <div id="export-namemode-group" class="seg-group">
          <button class="diag-btn" data-xnm="0">Both</button>
          <button class="diag-btn" data-xnm="1">Phys.</button>
          <button class="diag-btn" data-xnm="2">Log.</button>
        </div>
      </div>
      <div class="tb-popup-sep"></div>
      <div class="tb-popup-caption">Diagram</div>
      <div class="tb-export-row">
        <span class="tb-export-fmt">PNG</span>
        <button class="diag-btn" id="btn-export" title="Falls back to a file download if the browser can't write images to the clipboard">Copy</button>
        <button class="diag-btn" id="btn-export-download">Download</button>
      </div>
      <div class="tb-export-row">
        <span class="tb-export-fmt">SVG</span>
        <button class="diag-btn" id="btn-export-svg-copy">Copy</button>
        <button class="diag-btn" id="btn-export-svg">Download</button>
      </div>
      <div class="schema-out">
      <div class="tb-popup-sep"></div>
      <div class="tb-popup-caption">Schema markup</div>
      <div class="tb-export-row">
        <span class="tb-export-fmt">Mermaid</span>
        <button class="diag-btn" id="btn-export-mmd" title="Covers displayed tables; paste into READMEs/PRs">Copy</button>
        <button class="diag-btn" id="btn-export-mmd-download">Download</button>
      </div>
      <div class="tb-export-row">
        <span class="tb-export-fmt">PlantUML</span>
        <button class="diag-btn" id="btn-export-puml" title="Covers displayed tables; paste into PlantUML renderers">Copy</button>
        <button class="diag-btn" id="btn-export-puml-download">Download</button>
      </div>
      <div class="tb-export-row">
        <span class="tb-export-fmt">DBML</span>
        <button class="diag-btn" id="btn-export-dbml" title="Covers displayed tables; paste into dbdiagram.io">Copy</button>
        <button class="diag-btn" id="btn-export-dbml-download">Download</button>
      </div>
      <div class="tb-popup-sep"></div>
      <div class="tb-popup-caption">Save proposed changes</div>
      <div class="tb-export-row">
        <span class="tb-export-fmt" style="font-size:11px">Config JSON</span>
        <button class="diag-btn" id="btn-export-config-copy" title="Copy current schema config (with notes and groups) as JSON">Copy</button>
        <button class="diag-btn" id="btn-export-config-download" title="Download current schema config as JSON file">Download</button>
      </div>
      <div class="tb-export-row">
        <span class="tb-export-fmt" style="font-size:11px">Updated HTML</span>
        <button class="diag-btn" id="btn-export-html-copy" title="Copy updated self-contained HTML source code to clipboard">Copy</button>
        <button class="diag-btn" id="btn-export-html-download" title="Download updated self-contained HTML file with all changes embedded">Download</button>
      </div>
      </div>
    </div>
  </div>
  <div class="tb-group" id="help-group">
    <button class="tb-btn" id="btn-help" title="Shortcuts &amp; help" aria-haspopup="true">?</button>
    <div id="help-menu" class="tb-popup">
      <div class="tb-popup-caption">Mouse</div>
      <div class="help-row"><span>Pan / zoom</span><span class="help-k">drag bg / Ctrl+wheel</span></div>
      <div class="help-row"><span>Focus a table (again to exit)</span><span class="help-k">double-click</span></div>
      <div class="help-row"><span>Move (hold Alt: no snap)</span><span class="help-k">drag table</span></div>
      <div class="help-row"><span>Multi-select</span><span class="help-k">Shift+click / Shift+drag</span></div>
      <div class="help-row"><span>Move a whole group</span><span class="help-k">drag its title</span></div>
      <div class="tb-popup-sep"></div>
      <div class="tb-popup-caption">Touch</div>
      <div class="help-row"><span>Pan / zoom</span><span class="help-k">drag / pinch</span></div>
      <div class="help-row"><span>Details / focus a table</span><span class="help-k">tap / double-tap</span></div>
      <div class="help-row"><span>Move</span><span class="help-k">tap, then drag table</span></div>
      <div class="tb-popup-sep"></div>
      <div class="tb-popup-caption">Keyboard</div>
      <div class="help-row"><span>Close menu / clear search / exit focus / deselect</span><span class="help-k">Esc</span></div>
      <div class="help-row"><span>Undo / redo layout</span><span class="help-k">Ctrl/Cmd+Z / +Shift+Z</span></div>
      <div class="help-row"><span>Next / prev search hit</span><span class="help-k">Enter / Shift+Enter</span></div>
      <div class="tb-popup-sep"></div>
      <a class="help-link" id="manual-link" href="https://orapli.github.io/erdscope/manual.html" target="_blank" rel="noopener">Full manual ↗</a>
    </div>
  </div>
</div>

<div id="main">
  <div id="left-pane">
    <div class="pane-title"><span>Tables</span><button class="collapse-btn" id="collapse-left" title="Collapse left pane">◀</button></div>
    <div id="left-controls">
      <button id="btn-all">All</button>
      <button id="btn-none">None</button>
      <button id="btn-unfocus">Exit focus</button>
      <button id="btn-grid-modal" class="diag-btn" title="Open Data Dictionary (Schema Grid)">📋 Grid</button>
    </div>
    <div id="search-box">
      <input type="text" id="search" placeholder="Search tables / columns…">
      <button class="srch-tgl" id="fs-case" title="Match case" aria-pressed="false">Aa</button>
      <button class="srch-tgl" id="fs-regex" title="Use regular expression" aria-pressed="false">.*</button>
    </div>
    <div id="hidden-bar"><span id="hidden-count"></span><a id="hidden-clear">Unban all</a></div>
    <div id="table-list"></div>
  </div>

  <div id="div-l" class="divider"></div>

  <div id="center-pane">
    <div id="diff-bar">
      <span class="diff-tag d-added" id="diff-n-added"></span>
      <span class="diff-tag d-removed" id="diff-n-removed"></span>
      <span class="diff-tag d-changed" id="diff-n-changed"></span>
      <span id="diff-other"></span>
      <span class="sep"></span>
      <button class="diag-btn" data-ds="changes" title="Only added, removed and changed tables">Changes only</button>
      <button class="diag-btn" data-ds="near" title="Changed tables and the tables directly related to them">+ Neighbors</button>
      <button class="diag-btn" data-ds="all" title="The whole schema">All tables</button>
    </div>
    <div id="focus-bar">
      <span id="focus-bar-label"></span>
      <span id="reach-focus"></span>
      <span class="fb-hint">Checkboxes control the overview only (they do not affect this view)</span>
      <span class="fb-sep"></span>
      <button id="focus-bar-apply" title="Re-check exactly the tables shown here so the overview matches this view">Apply to checks</button>
      <button id="focus-bar-close" title="Exit focus and return to the overview (Esc)">✕ Back to overview</button>
    </div>
    <svg id="er-svg" xmlns="http://www.w3.org/2000/svg">
      <defs>
        <marker id="m-one" markerWidth="14" markerHeight="12" refX="11" refY="6" orient="auto-start-reverse" markerUnits="userSpaceOnUse"><path d="M7 1.5 L7 10.5" stroke="#64748b" stroke-width="1.4" fill="none"/></marker>
        <marker id="m-many" markerWidth="14" markerHeight="12" refX="12" refY="6" orient="auto-start-reverse" markerUnits="userSpaceOnUse"><path d="M2 6 L12 1.5 M2 6 L12 10.5 M2 6 L12 6" stroke="#64748b" stroke-width="1.4" fill="none"/></marker>
        <marker id="m-one-hl" markerWidth="14" markerHeight="12" refX="11" refY="6" orient="auto-start-reverse" markerUnits="userSpaceOnUse"><path d="M7 1.5 L7 10.5" stroke="#2563eb" stroke-width="1.8" fill="none"/></marker>
        <marker id="m-many-hl" markerWidth="14" markerHeight="12" refX="12" refY="6" orient="auto-start-reverse" markerUnits="userSpaceOnUse"><path d="M2 6 L12 1.5 M2 6 L12 10.5 M2 6 L12 6" stroke="#2563eb" stroke-width="1.8" fill="none"/></marker>
      </defs>
      <g id="er-main"></g>
    </svg>
    <div id="legend" class="collapsed">
      <div id="legend-head"><span>Legend / Controls</span><button id="legend-toggle" title="Collapse/expand the legend">▸</button></div>
      <div id="legend-body">
        <div class="lr"><svg class="lsvg" width="30" height="12" viewBox="0 0 30 12"><path d="M2 6 H20 M7 2 V10 M28 6 L20 2 M28 6 L20 10 M28 6 L20 6" stroke="#64748b" stroke-width="1.2" fill="none"/></svg>one to many</div>
        <div class="lr"><svg class="lsvg" width="30" height="12" viewBox="0 0 30 12"><path d="M2 6 H28 M7 2 V10 M23 2 V10" stroke="#64748b" stroke-width="1.2" fill="none"/></svg>one to one</div>
        <div class="lr"><svg class="lsvg" width="30" height="12" viewBox="0 0 30 12"><path d="M10 6 H20" stroke="#64748b" stroke-width="1.2" stroke-dasharray="3 2" fill="none"/><path d="M2 6 L10 2 M2 6 L10 10 M2 6 L10 6 M28 6 L20 2 M28 6 L20 10 M28 6 L20 6" stroke="#64748b" stroke-width="1.2" fill="none"/></svg>many to many (via join table)</div>
        <div class="lr" style="color:#94a3b8">⇢name: join-table label (switch it off with Labels)</div>
        <div class="lr" style="color:#94a3b8">◎ in list / ✓ on node = expansion root (checked)　dashed AUTO = shown live by auto-expand　finer-dashed KEPT = left on screen after auto-expand was turned off</div>
        <div class="lr" style="color:#94a3b8">faint dotted = relation inferred from FK column name</div>
        <div class="lhint">Framework association names (has_many etc.) appear in the right pane<br>
          Diagram: click = select, shift/ctrl-click = multi-select, double-click = focus, drag = move (whole selection if multi-selected)<br>
          shift-drag on empty canvas = rubber-band select<br>
          2+ selected: align/distribute buttons appear in the right pane<br>
          List: click = locate in diagram, double-click = focus<br>
          🔍 (bottom left): marks matches everywhere (doesn't filter), survives exports<br>
          Enter = next match, Shift+Enter = previous match<br>
          Esc: exit focus</div>
        <div id="legend-notes" style="display:none"></div>
      </div>
    </div>
    <button id="expand-left" class="expand-tab" title="Open left pane">▶</button>
    <button id="expand-right" class="expand-tab" title="Open right pane">◀</button>
    <div id="canvas-empty">No tables are displayed<br>
      Check tables in the list on the left, or press "All"</div>
    <div id="diagram-toolbar">
      <div id="word-search-box" title="Highlight matching tables/columns in the diagram (does not filter). Enter = next match, Shift+Enter = previous">
        <input type="text" id="word-search" placeholder="Highlight…">
        <span id="word-search-count"></span>
        <button class="srch-tgl" id="ws-case" title="Match case" aria-pressed="false">Aa</button>
        <button class="srch-tgl" id="ws-regex" title="Use regular expression" aria-pressed="false">.*</button>
        <button id="word-search-clear" title="Clear highlight" aria-label="Clear highlight">✕</button>
      </div>
      <button class="diag-btn" id="btn-highlight" title="Highlight matching tables/columns in the diagram (does not filter)">🔍</button>
      <button class="diag-btn" id="btn-undo" title="Undo layout change (Ctrl/Cmd+Z)" disabled>↶</button>
      <button class="diag-btn" id="btn-redo" title="Redo layout change (Ctrl/Cmd+Shift+Z)" disabled>↷</button>
      <button class="diag-btn" id="btn-zoom-out" title="Zoom out">−</button>
      <button class="diag-btn" id="btn-zoom-in" title="Zoom in">+</button>
      <button class="diag-btn" id="btn-fit" title="Fit all">⊡</button>
      <div class="tb-group" id="settings-group">
        <button class="diag-btn" id="btn-settings" title="What tables show, how they are arranged, theme and language" aria-haspopup="true">⚙ View settings</button>
        <div id="settings-menu" class="tb-popup">
          <div class="tb-popup-caption">Tables</div>
          <div class="set-row"><span>Columns</span>
            <div id="colmode-group" class="seg-group" title="Column display (all tables)">
              <button class="diag-btn" data-cm="0">All</button>
              <button class="diag-btn" data-cm="1">PK/FK</button>
              <button class="diag-btn" data-cm="2">Name</button>
            </div></div>
          <div class="set-row"><span>Rows per table</span>
            <select id="max-rows" title="Max column rows per table (scroll with the wheel for the rest)">
              <option value="5">5</option>
              <option value="10">10</option>
              <option value="15">15</option>
              <option value="20">20</option>
              <option value="30">30</option>
              <option value="9999">All</option>
            </select></div>
          <div class="set-row"><span>Table names</span>
            <div id="namemode-group" class="seg-group" title="Table name display (physical vs. logical/comment name)">
              <button class="diag-btn" data-nm="0">Both</button>
              <button class="diag-btn" data-nm="1">Physical</button>
              <button class="diag-btn" data-nm="2">Logical</button>
            </div></div>
          <div class="set-row"><span>Also show</span><div class="set-btns">
            <button class="diag-btn" id="btn-labels" title="Show/hide join-table labels (⇢) in this view — exports have their own toggle in the Export menu">Labels</button>
            <button class="diag-btn" id="btn-groups" title="Show/hide group frames around related tables">Groups</button></div></div>
          <div class="tb-popup-sep"></div>
          <div class="tb-popup-caption">Arrangement</div>
          <div class="set-row"><span>Layout</span>
            <div id="layout-orient-group" class="seg-group">
              <button type="button" class="diag-btn lo-btn" data-lo="auto">Auto</button>
              <button type="button" class="diag-btn lo-btn active" data-lo="vertical">↕ Vertical</button>
              <button type="button" class="diag-btn lo-btn" data-lo="horizontal">↔ Horizontal</button>
            </div></div>
          <div class="set-row"><span></span><div class="set-btns">
            <button class="diag-btn" id="btn-reset" title="Re-layout now (repack to fill the screen)">↺ Rearrange</button>
            <button class="diag-btn" id="btn-autolayout" title="Auto-tidy mode: rearranges the overview and replaces manual positions whenever the displayed tables or their sizes change">Auto-tidy</button>
            <button class="diag-btn" id="btn-zoom-100" title="Zoom to 100% (text at natural size)">1:1</button></div></div>
          <div class="tb-popup-sep"></div>
          <div class="tb-popup-caption">Related tables</div>
          <label class="set-row" id="ae-label" title="ON: automatically shows tables related to every checked root. OFF: stops expanding further — tables it already showed stay on screen (dashed KEPT) until you promote or remove them individually."><span>Auto-expand</span>
            <input type="checkbox" id="auto-expand"></label>
          <div id="reach-settings"><div id="reach-ctrl">
            <div id="depth-ctrl" class="set-row"><span>Depth</span><div class="seg-group">
              <button class="diag-btn dep-btn active" data-d="1">1</button>
              <button class="diag-btn dep-btn" data-d="2">2</button>
              <button class="diag-btn dep-btn" data-d="3">3</button>
              <button class="diag-btn dep-btn" data-d="0">∞</button></div></div>
            <div id="dir-ctrl" class="set-row" title="Also used by each table's ⊕ button, regardless of Auto-expand"><span>Direction</span><div class="seg-group">
              <button class="diag-btn dep-btn dir-btn active" data-dir="both" title="Follow relations in both directions">Both</button>
              <button class="diag-btn dep-btn dir-btn" data-dir="out" title="Follow what this table depends on (parents it references via FK)">Deps</button>
              <button class="diag-btn dep-btn dir-btn" data-dir="in" title="Follow what depends on this table (children referencing it via FK)">Dependents</button></div></div>
          </div></div>
          <div class="tb-popup-sep"></div>
          <div class="tb-popup-caption">Page</div>
          <div class="set-row"><span>Dark mode</span><button class="diag-btn" id="btn-dark" title="Toggle dark mode (exports always use the light palette)" aria-label="Dark mode">🌙</button></div>
          <div class="set-row"><span>Language</span><select id="lang-sel" aria-label="Language"></select></div>
        </div>
      </div>
    </div>
  </div>

  <div id="div-r" class="divider"></div>

  <div id="right-pane">
    <div class="pane-title"><button class="collapse-btn" id="collapse-right" title="Collapse right pane">▶</button><span>Details</span></div>
    <div id="table-details"></div>
  </div>
</div>

<div id="schema-grid-modal" class="modal-backdrop hidden">
  <div class="modal-dialog">
    <div class="modal-hdr">
      <div class="modal-title-area">
        <span class="modal-title-text">Data Dictionary</span>
        <div class="modal-tabs" id="grid-tab-buttons">
          <button class="modal-tab-btn active" id="tab-btn-tables" data-tab="tables"><span>Tables</span> (<span id="grid-cnt-tables">0</span>)</button>
          <button class="modal-tab-btn" id="tab-btn-columns" data-tab="columns"><span>Columns</span> (<span id="grid-cnt-cols">0</span>)</button>
        </div>
      </div>
      <div class="modal-ctrls">
        <div class="modal-tabs" id="grid-mode-buttons">
          <button class="modal-tab-btn" id="btn-grid-mode-compact" data-gmode="compact" title="Compact view with badges">Compact</button>
          <button class="modal-tab-btn active" id="btn-grid-mode-detailed" data-gmode="detailed" title="Detailed view with expanded Keys and Note text">Detailed</button>
        </div>
        <div class="modal-search-wrapper">
          <select id="grid-search-scope" title="Filter target scope" style="border:1px solid #cbd5e1;border-radius:4px 0 0 4px;font-size:12px;padding:4px 6px;background:#f8fafc;color:#0f172a;border-right:none">
            <option value="all">All Fields</option>
            <option value="table" selected>Table Name</option>
            <option value="column">Column Name</option>
          </select>
          <input type="text" id="grid-search-input" placeholder="Search filter..." style="border-radius:0 4px 4px 0" />
          <button id="grid-search-clear" title="Clear filter">✕</button>
        </div>
        <label id="grid-search-exact-label" style="font-size:12px;display:flex;align-items:center;gap:3px;cursor:pointer;user-select:none" title="Exact match mode">
          <input type="checkbox" id="grid-search-exact" /> Exact
        </label>
        <button class="diag-btn" id="btn-grid-add-table" title="Add a proposed ToBe table to the schema">+ Proposed Table</button>
        <button class="diag-btn" id="btn-grid-add-col" title="Add a proposed ToBe column to a table">+ Proposed Column</button>
        <button class="diag-btn" id="btn-grid-tsv-copy" title="Copy active view data to clipboard as TSV for Excel">📋 TSV</button>
        <button class="diag-btn" id="btn-grid-tsv-dl" title="Download active view data as TSV file">⬇ TSV</button>
        <button class="diag-btn" id="btn-grid-csv-copy" title="Copy active view data to clipboard as CSV">📋 CSV</button>
        <button class="diag-btn" id="btn-grid-csv-dl" title="Download active view data as CSV file">⬇ CSV</button>
        <button class="diag-btn" id="btn-grid-newtab" title="Open standalone read-only Data Dictionary view in a new browser tab">Open read-only view ↗</button>
        <button class="modal-close" id="btn-grid-modal-close" title="Close modal (Esc)">✕</button>
      </div>
    </div>
    <div class="modal-bdy" id="schema-grid-container"></div>
  </div>
</div>

<div id="unsaved-config-modal" class="modal-backdrop hidden">
  <div class="modal-dialog" style="max-width:480px;height:auto">
    <div class="modal-hdr">
      <span class="modal-title-text">⚠️ Unexported Proposed Changes</span>
      <button class="modal-close" id="btn-unsaved-close" title="Close modal">✕</button>
    </div>
    <div class="modal-bdy" style="padding:16px;display:flex;flex-direction:column;gap:12px">
      <p style="font-size:13px;line-height:1.5;margin:0;color:#334155">
        Proposed changes are auto-saved in your browser. Export Config JSON or Download Updated HTML to share or use with the command line (--config, --diff).
      </p>
      <div style="display:flex;flex-direction:column;gap:8px;margin-top:8px">
        <button class="diag-btn" id="btn-unsaved-download" style="background:#2563eb;color:#fff;border:none;padding:8px 16px;font-weight:600;display:flex;align-items:center;justify-content:center;gap:6px">
          ⬇ Download Config JSON
        </button>
        <button class="diag-btn" id="btn-unsaved-html" style="background:#059669;color:#fff;border:none;padding:8px 16px;font-weight:600;display:flex;align-items:center;justify-content:center;gap:6px">
          📄 Download Updated HTML
        </button>
        <button class="diag-btn" id="btn-unsaved-copy" style="padding:8px 16px">
          📋 Copy Config JSON
        </button>
        <button class="diag-btn" id="btn-unsaved-discard" style="background:#fee2e2;color:#991b1b;border:1px solid #fca5a5;padding:8px 16px">
          Discard & Reset Changes
        </button>
      </div>
    </div>
  </div>
</div>

<div id="draft-banner-modal" class="modal-backdrop hidden">
  <div class="modal-dialog" style="max-width:520px;height:auto">
    <div class="modal-hdr">
      <span class="modal-title-text">Older draft found</span>
      <button class="modal-close" id="btn-draft-x" title="Ignore (keeps the draft)">✕</button>
    </div>
    <div class="modal-bdy" style="padding:16px;display:flex;flex-direction:column;gap:12px">
      <p id="draft-banner-msg" style="font-size:13px;line-height:1.5;margin:0;color:#334155"></p>
      <div style="display:flex;flex-wrap:wrap;gap:8px">
        <button class="diag-btn" id="btn-draft-merge" style="background:#2563eb;color:#fff;border:none;padding:6px 12px;font-weight:600" title="Add notes, groups and proposed items that do not exist here yet; nothing is overwritten">Merge additions only</button>
        <button class="diag-btn" id="btn-draft-save" style="padding:6px 12px">Save as Config JSON</button>
        <button class="diag-btn" id="btn-draft-discard" style="background:#fee2e2;color:#991b1b;border:1px solid #fca5a5;padding:6px 12px">Discard</button>
        <button class="diag-btn" id="btn-draft-ignore" style="padding:6px 12px">Ignore</button>
      </div>
    </div>
  </div>
</div>

<div id="proposed-table-modal" class="modal-backdrop hidden">
  <div class="modal-dialog" style="max-width:500px;height:auto">
    <div class="modal-hdr">
      <span class="modal-title-text">+ Add Proposed Table</span>
      <button class="modal-close" id="btn-prop-table-close">✕</button>
    </div>
    <div class="modal-bdy" style="padding:16px;display:flex;flex-direction:column;gap:12px">
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Table Name (Physical)</label>
        <input type="text" id="prop-table-name" placeholder="e.g. proposed_orders" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" />
      </div>
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Logical Name (Optional)</label>
        <input type="text" id="prop-table-logical" placeholder="e.g. Proposed orders" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" />
      </div>
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Comment (Optional)</label>
        <textarea id="prop-table-comment" rows="2" placeholder="Proposed table comment..." style="padding:6px;border:1px solid #cbd5e1;border-radius:4px;font-family:inherit"></textarea>
      </div>
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Group Name (Optional)</label>
        <input type="text" id="prop-table-group" placeholder="e.g. Core Domain" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" />
      </div>
      <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:8px">
        <button class="diag-btn" id="btn-prop-table-cancel">Cancel</button>
        <button class="diag-btn" id="btn-prop-table-save" style="background:#2563eb;color:#fff;border:none;padding:6px 16px;font-weight:600">Add Table</button>
      </div>
    </div>
  </div>
</div>

<div id="proposed-column-modal" class="modal-backdrop hidden">
  <div class="modal-dialog" style="max-width:500px;height:auto">
    <div class="modal-hdr">
      <span class="modal-title-text">+ Add Proposed Column</span>
      <button class="modal-close" id="btn-prop-col-close">✕</button>
    </div>
    <div class="modal-bdy" style="padding:16px;display:flex;flex-direction:column;gap:12px">
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Target Table</label>
        <select id="prop-col-table-sel" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px"></select>
      </div>
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Column Name</label>
        <input type="text" id="prop-col-name" placeholder="e.g. status_code" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" />
      </div>
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Logical Name (Optional)</label>
        <input type="text" id="prop-col-logical" placeholder="e.g. Status code" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" />
      </div>
      <div style="display:flex;gap:12px">
        <div style="flex:1;display:flex;flex-direction:column;gap:4px">
          <label style="font-size:12px;font-weight:600">Data Type</label>
          <input type="text" id="prop-col-type" placeholder="e.g. varchar(255)" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" value="varchar(255)" />
        </div>
        <div style="flex:1;display:flex;flex-direction:column;gap:4px">
          <label style="font-size:12px;font-weight:600">Nullable</label>
          <select id="prop-col-nullable" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px">
            <option value="YES">NULL</option>
            <option value="NO">NOT NULL</option>
          </select>
        </div>
      </div>
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Comment (Optional)</label>
        <input type="text" id="prop-col-comment" placeholder="e.g. ToBe proposed status" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" />
      </div>
      <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:8px">
        <button class="diag-btn" id="btn-prop-col-cancel">Cancel</button>
        <button class="diag-btn" id="btn-prop-col-save" style="background:#2563eb;color:#fff;border:none;padding:6px 16px;font-weight:600">Add Column</button>
      </div>
    </div>
  </div>
</div>

<div id="note-edit-modal" class="modal-backdrop hidden">
  <div class="modal-dialog" style="max-width:560px;height:auto;max-height:85vh">
    <div class="modal-hdr">
      <span class="modal-title-text" id="note-modal-title">Edit Note</span>
      <button class="modal-close" id="btn-note-modal-close" title="Close modal">✕</button>
    </div>
    <div class="modal-bdy" style="padding:16px;display:flex;flex-direction:column;gap:12px">
      <input type="hidden" id="note-edit-id" />
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Scope</label>
        <select id="note-edit-scope" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px">
          <option value="table">Table Note</option>
          <option value="relation">Relation Note</option>
          <option value="global">Global Note</option>
        </select>
      </div>
      <div style="display:flex;flex-direction:column;gap:4px" id="note-target-table-group">
        <label style="font-size:12px;font-weight:600">Table Name</label>
        <input type="text" id="note-edit-table" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" placeholder="e.g. users" />
      </div>
      <div style="display:flex;flex-direction:column;gap:4px" id="note-target-source-group">
        <label style="font-size:12px;font-weight:600">Source Table</label>
        <input type="text" id="note-edit-source-table" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" placeholder="e.g. posts" />
      </div>
      <div style="display:flex;flex-direction:column;gap:4px" id="note-target-rel-table-group">
        <label style="font-size:12px;font-weight:600">Target Table</label>
        <input type="text" id="note-edit-target-table" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" placeholder="e.g. users" />
      </div>
      <div style="display:flex;flex-direction:column;gap:4px" id="note-target-fk-group">
        <label style="font-size:12px;font-weight:600">Foreign Key Column (Optional)</label>
        <input type="text" id="note-edit-foreign-key" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" placeholder="e.g. user_id" />
      </div>
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Title (Optional)</label>
        <input type="text" id="note-edit-title-val" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px" placeholder="Note Title" />
      </div>
      <div style="display:flex;flex-direction:column;gap:4px">
        <label style="font-size:12px;font-weight:600">Note Content (Text)</label>
        <textarea id="note-edit-text-val" rows="5" style="padding:6px;border:1px solid #cbd5e1;border-radius:4px;font-family:inherit" placeholder="Write note text..."></textarea>
      </div>
      <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:8px">
        <button class="diag-btn" id="btn-note-cancel">Cancel</button>
        <button class="diag-btn" id="btn-note-save" style="background:#2563eb;color:#fff;border:none;padding:6px 16px;font-weight:600">Save Note</button>
      </div>
    </div>
  </div>
</div>

<div id="toast"></div>

<script type="application/json" id="erd-data">__DATA_JSON__</script>
<script>
'use strict';
// The diagram data lives in an inert JSON block (not in executable script
// text), so "Updated HTML" can splice new data into a pristine snapshot of
// the static markup with plain string slicing -- no regex over page text.
// Nothing above this point has mutated the DOM yet. The block is emptied
// right away so the snapshot is small and the raw JSON isn't held twice.
const _erdDataEl = document.getElementById('erd-data');
const ERD_DATA_RAW = _erdDataEl.textContent;
const DATA = JSON.parse(ERD_DATA_RAW);
_erdDataEl.textContent = '';
const PRISTINE_HTML = '<!DOCTYPE html>\n' + document.documentElement.outerHTML;

// ── Languages ──────────────────────────────────────────────────────────────
// The English text in this file is the source and the lookup key. Translations
// come from src/erdscope/locales/<code>.json, inlined by the build; text that
// has none stays English. See "Translations" in CONTRIBUTING.md.
const LOCALES = {
"ja": {
"name": "日本語",
"manual": "https://orapli.github.io/erdscope/manual.ja.html",
"strings": {
"Save the current view, or go back to a saved one": "今の表示を保存、または保存した表示に戻す",
"Views ▾": "ビュー ▾",
"Load a saved view": "保存したビューを開く",
"Views...": "ビューを選択...",
"Save the current view (checks, bans, positions, expansion settings) under a name": "今の表示（チェック、除外、配置、展開の設定）に名前を付けて保存",
"💾 Save this view": "💾 今の表示を保存",
"Delete the selected view": "選んだビューを削除",
"🗑 Delete the selected view": "🗑 選んだビューを削除",
"Copy a share link with the current view embedded (opening it reproduces this view)": "今の表示を埋め込んだリンクをコピー（開くと同じ表示になります）",
"🔗 Share": "🔗 共有",
"Export the diagram": "図を書き出す",
"⬇ Export": "⬇ 書き出し",
"Unexported proposed changes exist (auto-saved locally). Click to export Config JSON or Updated HTML.": "書き出していない変更案があります（このブラウザに自動保存済み）。クリックすると設定JSONまたは更新後のHTMLを書き出せます。",
"⚠️ Unexported changes": "⚠️ 未書き出しの変更",
"Image options": "画像の設定",
"Join-table labels (⇢)": "中間テーブルのラベル（⇢）",
"✓ root badges": "起点の ✓ 印",
"Independent of the live view's own Both/Physical/Logical toggle in the toolbar": "画面側の「両方・物理名・論理名」の設定とは別に選べます",
"Names": "名前",
"Both": "両方",
"Phys.": "物理名",
"Log.": "論理名",
"Diagram": "図",
"Falls back to a file download if the browser can't write images to the clipboard": "ブラウザが画像のコピーに対応していない場合は、ファイルとしてダウンロードします",
"Copy": "コピー",
"Download": "保存",
"Schema markup": "スキーマのテキスト形式",
"Covers displayed tables; paste into READMEs/PRs": "表示中のテーブルが対象です。READMEやPRに貼り付けられます",
"Covers displayed tables; paste into PlantUML renderers": "表示中のテーブルが対象です。PlantUMLに貼り付けられます",
"Covers displayed tables; paste into dbdiagram.io": "表示中のテーブルが対象です。dbdiagram.ioに貼り付けられます",
"Save proposed changes": "変更案を保存",
"Config JSON": "設定JSON",
"Copy current schema config (with notes and groups) as JSON": "今のスキーマ設定（ノートとグループを含む）をJSONでコピー",
"Download current schema config as JSON file": "今のスキーマ設定をJSONファイルで保存",
"Updated HTML": "更新後のHTML",
"Copy updated self-contained HTML source code to clipboard": "変更を反映した単体HTMLのソースをコピー",
"Download updated self-contained HTML file with all changes embedded": "すべての変更を反映した単体HTMLファイルを保存",
"Shortcuts & help": "ショートカットとヘルプ",
"Mouse": "マウス",
"Pan / zoom": "移動・拡大縮小",
"drag bg / Ctrl+wheel": "背景をドラッグ / Ctrl+ホイール",
"Focus a table (again to exit)": "テーブルにフォーカス（もう一度で解除）",
"double-click": "ダブルクリック",
"Move (hold Alt: no snap)": "移動（Altで吸着なし）",
"drag table": "テーブルをドラッグ",
"Multi-select": "複数選択",
"Shift+click / Shift+drag": "Shift+クリック / Shift+ドラッグ",
"Move a whole group": "グループごと移動",
"drag its title": "グループ名をドラッグ",
"Touch": "タッチ操作",
"drag / pinch": "ドラッグ / ピンチ",
"Details / focus a table": "詳細 / フォーカス",
"tap / double-tap": "タップ / ダブルタップ",
"Move": "移動",
"tap, then drag table": "タップしてからドラッグ",
"Keyboard": "キーボード",
"Close menu / clear search / exit focus / deselect": "メニューを閉じる・検索を消す・フォーカス解除・選択解除",
"Undo / redo layout": "配置を元に戻す・やり直す",
"Ctrl/Cmd+Z / +Shift+Z": "Ctrl/Cmd+Z / +Shift+Z",
"Next / prev search hit": "次・前の検索結果",
"Enter / Shift+Enter": "Enter / Shift+Enter",
"Full manual ↗": "マニュアル ↗",
"Tables": "テーブル",
"Collapse left pane": "左の欄を閉じる",
"All": "すべて",
"None": "なし",
"Exit focus": "解除",
"Open Data Dictionary (Schema Grid)": "データ辞書（一覧表）を開く",
"📋 Grid": "📋 一覧表",
"Search tables / columns…": "テーブル・カラムを検索…",
"Match case": "大文字と小文字を区別",
"Use regular expression": "正規表現を使う",
"Unban all": "除外をすべて解除",
"Only added, removed and changed tables": "追加・削除・変更されたテーブルだけ",
"Changes only": "変更のみ",
"Changed tables and the tables directly related to them": "変更されたテーブルと、直接関連するテーブル",
"+ Neighbors": "＋関連テーブル",
"The whole schema": "スキーマ全体",
"All tables": "全テーブル",
"Checkboxes control the overview only (they do not affect this view)": "チェックは全体図用です（この表示には影響しません）",
"Re-check exactly the tables shown here so the overview matches this view": "ここに表示中のテーブルだけをチェックし、全体図をこの表示に合わせます",
"Apply to checks": "チェックに反映",
"Exit focus and return to the overview (Esc)": "フォーカスを解除して全体図に戻る（Esc）",
"✕ Back to overview": "✕ 全体図に戻る",
"Legend / Controls": "凡例・操作方法",
"Collapse/expand the legend": "凡例を開く・閉じる",
"one to many": "1対多",
"one to one": "1対1",
"many to many (via join table)": "多対多（中間テーブル経由）",
"⇢name: join-table label (switch it off with Labels)": "⇢名前: 中間テーブルのラベル（「ラベル」で消せます）",
"◎ in list / ✓ on node = expansion root (checked) dashed AUTO = shown live by auto-expand finer-dashed KEPT = left on screen after auto-expand was turned off": "一覧の ◎・図の ✓ = 展開の起点（チェック済み）　破線の「自動」= 関連の自動表示によるもの　細かい破線の「保持」= 自動表示を切ったあとも残したもの",
"faint dotted = relation inferred from FK column name": "薄い点線 = FKのカラム名から推測した関連",
"Framework association names (has_many etc.) appear in the right pane": "フレームワークの関連名（has_many など）は右の欄に表示します",
"Diagram: click = select, shift/ctrl-click = multi-select, double-click = focus, drag = move (whole selection if multi-selected)": "図: クリック = 選択、Shift/Ctrl+クリック = 複数選択、ダブルクリック = フォーカス、ドラッグ = 移動（複数選択中はまとめて移動）",
"shift-drag on empty canvas = rubber-band select": "背景でShift+ドラッグ = 範囲選択",
"2+ selected: align/distribute buttons appear in the right pane": "2つ以上選択すると、右の欄に整列・等間隔のボタンが出ます",
"List: click = locate in diagram, double-click = focus": "一覧: クリック = 図の中で表示、ダブルクリック = フォーカス",
"🔍 (bottom left): marks matches everywhere (doesn't filter), survives exports": "🔍（左下）: 一致した箇所に印を付けます（絞り込みはしません）。書き出した図にも残ります",
"Enter = next match, Shift+Enter = previous match": "Enter = 次の結果、Shift+Enter = 前の結果",
"Esc: exit focus": "Esc: フォーカス解除",
"Open left pane": "左の欄を開く",
"Open right pane": "右の欄を開く",
"No tables are displayed": "表示中のテーブルはありません",
"Check tables in the list on the left, or press \"All\"": "左の一覧でテーブルにチェックを付けるか、「すべて」を押してください",
"Highlight matching tables/columns in the diagram (does not filter). Enter = next match, Shift+Enter = previous": "一致したテーブル・カラムを図の中で目立たせます（絞り込みはしません）。Enter = 次、Shift+Enter = 前",
"Highlight…": "図の中を検索…",
"Clear highlight": "検索を消す",
"Highlight matching tables/columns in the diagram (does not filter)": "一致したテーブル・カラムを図の中で目立たせます（絞り込みはしません）",
"Undo layout change (Ctrl/Cmd+Z)": "配置を元に戻す（Ctrl/Cmd+Z）",
"Redo layout change (Ctrl/Cmd+Shift+Z)": "配置をやり直す（Ctrl/Cmd+Shift+Z）",
"Zoom out": "縮小",
"Zoom in": "拡大",
"Fit all": "全体を表示",
"What tables show, how they are arranged, theme and language": "テーブルの表示内容、並べ方、配色、言語",
"⚙ View settings": "⚙ 表示設定",
"Columns": "カラム",
"Column display (all tables)": "カラムの表示（全テーブル）",
"Name": "名前だけ",
"Rows per table": "表示行数",
"Max column rows per table (scroll with the wheel for the rest)": "1テーブルに表示するカラムの最大行数（残りはホイールで送れます）",
"Table names": "テーブル名",
"Table name display (physical vs. logical/comment name)": "テーブル名の表示（物理名と論理名）",
"Physical": "物理名",
"Logical": "論理名",
"Also show": "追加表示",
"Show/hide join-table labels (⇢) in this view — exports have their own toggle in the Export menu": "中間テーブルのラベル（⇢）を画面に表示。書き出す図には「書き出し」メニューの設定を使います",
"Labels": "ラベル",
"Show/hide group frames around related tables": "関連するテーブルを囲むグループ枠の表示",
"Groups": "グループ",
"Arrangement": "並べ方",
"Layout": "レイアウト",
"Auto": "自動",
"↕ Vertical": "↕ 縦",
"↔ Horizontal": "↔ 横",
"Re-layout now (repack to fill the screen)": "今すぐ並べ直して画面に収める",
"↺ Rearrange": "↺ 並べ直す",
"Auto-tidy mode: rearranges the overview and replaces manual positions whenever the displayed tables or their sizes change": "自動整列: 表示するテーブルや大きさが変わるたびに、手で動かした位置も含めて全体図を並べ直します",
"Auto-tidy": "自動整列",
"Zoom to 100% (text at natural size)": "等倍で表示（文字が本来の大きさ）",
"Related tables": "関連テーブル",
"ON: automatically shows tables related to every checked root. OFF: stops expanding further — tables it already showed stay on screen (dashed KEPT) until you promote or remove them individually.": "オン: チェックしたテーブルに関連するテーブルを自動で表示します。オフ: 新たな表示を止めます。すでに表示したものは、個別にチェックするか外すまで「保持」（破線）として残ります。",
"Auto-expand": "関連を自動表示",
"Depth": "深さ",
"Also used by each table's ⊕ button, regardless of Auto-expand": "各テーブルの ⊕ ボタンにも使います（自動表示の設定とは無関係）",
"Direction": "方向",
"Follow relations in both directions": "両方向の関連をたどる",
"Follow what this table depends on (parents it references via FK)": "このテーブルが参照する側（FKの参照先）をたどる",
"Deps": "参照先",
"Follow what depends on this table (children referencing it via FK)": "このテーブルを参照している側（FKの参照元）をたどる",
"Dependents": "参照元",
"Page": "画面",
"Dark mode": "ダークモード",
"Toggle dark mode (exports always use the light palette)": "ダークモードの切り替え（書き出しは常に明るい配色）",
"Language": "言語",
"Collapse right pane": "右の欄を閉じる",
"Details": "詳細",
"Data Dictionary": "データ辞書",
"Compact view with badges": "バッジだけの簡潔な表示",
"Compact": "簡潔",
"Detailed view with expanded Keys and Note text": "キーとノートの本文まで表示",
"Detailed": "詳細",
"Filter target scope": "絞り込みの対象",
"All Fields": "全項目",
"Table Name": "テーブル名",
"Column Name": "カラム名",
"Search filter...": "絞り込み...",
"Clear filter": "絞り込みを消す",
"Exact match mode": "完全一致で絞り込む",
"Exact": "完全一致",
"Add a proposed ToBe table to the schema": "新しいテーブルの案をスキーマに追加",
"+ Proposed Table": "＋テーブル案",
"Add a proposed ToBe column to a table": "新しいカラムの案をテーブルに追加",
"+ Proposed Column": "＋カラム案",
"Copy active view data to clipboard as TSV for Excel": "表示中の内容をExcel用のTSVでコピー",
"Download active view data as TSV file": "表示中の内容をTSVファイルで保存",
"Copy active view data to clipboard as CSV": "表示中の内容をCSVでコピー",
"Download active view data as CSV file": "表示中の内容をCSVファイルで保存",
"Open standalone read-only Data Dictionary view in a new browser tab": "読み取り専用のデータ辞書を新しいタブで開く",
"Open read-only view ↗": "読み取り専用で開く ↗",
"Close modal (Esc)": "閉じる（Esc）",
"⚠️ Unexported Proposed Changes": "⚠️ 書き出していない変更案",
"Close modal": "閉じる",
"Proposed changes are auto-saved in your browser. Export Config JSON or Download Updated HTML to share or use with the command line (--config, --diff).": "変更案はこのブラウザに自動保存されています。共有したりコマンドライン（--config、--diff）で使ったりするには、設定JSONか更新後のHTMLを書き出してください。",
"⬇ Download Config JSON": "⬇ 設定JSONを保存",
"📄 Download Updated HTML": "📄 更新後のHTMLを保存",
"📋 Copy Config JSON": "📋 設定JSONをコピー",
"Discard & Reset Changes": "変更を破棄して元に戻す",
"Older draft found": "以前の下書きがあります",
"Ignore (keeps the draft)": "今は使わない（下書きは残ります）",
"Add notes, groups and proposed items that do not exist here yet; nothing is overwritten": "ここにないノート、グループ、変更案だけを追加します。上書きはしません",
"Merge additions only": "追加分だけ取り込む",
"Save as Config JSON": "設定JSONで保存",
"Discard": "破棄",
"Ignore": "今は使わない",
"+ Add Proposed Table": "＋テーブル案を追加",
"Table Name (Physical)": "テーブル名（物理名）",
"e.g. proposed_orders": "例: proposed_orders",
"Logical Name (Optional)": "論理名（任意）",
"e.g. Proposed orders": "例: 注文提案",
"Comment (Optional)": "コメント（任意）",
"Proposed table comment...": "テーブル案の説明...",
"Group Name (Optional)": "グループ名（任意）",
"e.g. Core Domain": "例: 基幹業務",
"Cancel": "キャンセル",
"Add Table": "テーブルを追加",
"+ Add Proposed Column": "＋カラム案を追加",
"Target Table": "対象テーブル",
"e.g. status_code": "例: status_code",
"e.g. Status code": "例: ステータスコード",
"Data Type": "データ型",
"e.g. varchar(255)": "例: varchar(255)",
"Nullable": "NULL許可",
"e.g. ToBe proposed status": "例: 追加予定のステータス",
"Add Column": "カラムを追加",
"Edit Note": "ノートを編集",
"Scope": "対象の種類",
"Table Note": "テーブルのノート",
"Relation Note": "関連のノート",
"Global Note": "全体のノート",
"e.g. users": "例: users",
"Source Table": "参照元テーブル",
"e.g. posts": "例: posts",
"Foreign Key Column (Optional)": "外部キーのカラム（任意）",
"e.g. user_id": "例: user_id",
"Title (Optional)": "タイトル（任意）",
"Note Title": "ノートのタイトル",
"Note Content (Text)": "ノートの本文",
"Write note text...": "本文を入力...",
"Save Note": "ノートを保存",
"no primary key": "主キーがありません",
"no relation to any other table": "ほかのテーブルとの関連がありません",
"{0} is {1}, but {2}.{3} is {4}": "{0} は {1} ですが、{2}.{3} は {4} です",
"{0} (references {1}) is not the first column of any index": "{0}（{1} を参照）が先頭のインデックスがありません",
"({0}) (references {1}): no index starts with these columns": "({0})（{1} を参照）で始まるインデックスがありません",
"{0} (polymorphic) is not in any index": "{0}（ポリモーフィック）を含むインデックスがありません",
"added": "追加",
"removed": "削除",
"changed": "変更",
"Table added": "追加されたテーブル",
"Table removed": "削除されたテーブル",
"Table changed": "変更されたテーブル",
"No related tables to add": "追加できる関連テーブルはありません",
"Added {0} table(s) related to {1}": "{1} に関連するテーブルを{0}件追加しました",
"Added {0} table(s)": "テーブルを{0}件追加しました",
"tables vs {0}": "テーブル（{0} との比較）",
"No table differences vs {0}": "{0} とのテーブルの差分はありません",
"{0} note/group difference(s), see the text report": "ノート・グループの差分{0}件（テキストの報告を参照）",
"({0} table(s) banned with 🚫 stay hidden)": "（🚫 で除外した{0}件は表示されません）",
"{0} tables": "{0}テーブル",
"{0} / {1} tables": "{0} / {1} テーブル",
"Focused: {0}": "フォーカス中: {0}",
"Checked (expansion root)": "チェック済み（展開の起点）",
"Kept after Auto-expand was turned off — click to check it (stays shown even if Auto-expand changes again)": "自動表示を切ったあとも残しています。クリックするとチェックが付き、以後の自動表示に関係なく表示し続けます",
"Click to check this table (stays shown even if Auto-expand changes)": "クリックするとチェックが付き、自動表示に関係なく表示し続けます",
"Remove this table from the diagram": "このテーブルを図から外す",
"Add this table’s related tables to the view (deep dive)": "このテーブルに関連するテーブルを図に追加",
"Columns: {0} (click to cycle for this table only)": "カラム: {0}（クリックでこのテーブルだけ切り替え）",
"{0} more changed": "ほか{0}件の変更",
"cols": "カラム",
"+{0} cols": "+{0}カラム",
"(no schema info)": "（スキーマ情報なし）",
"{0} is banned (click 🚫 to unban)": "{0} は除外されています（🚫 をクリックで解除）",
"{0} is not displayed (check it in the list to show)": "{0} は表示されていません（一覧でチェックすると表示します）",
"Focused: {0} — double-click or Esc to exit": "{0} にフォーカスしました。ダブルクリックまたはEscで解除できます",
"Focus cleared — back to the overview": "フォーカスを解除し、全体図に戻りました",
"{0}: checked — stays shown even if Auto-expand is turned off": "{0} にチェックを付けました。自動表示を切っても表示し続けます",
"📝 global note: {0}": "📝 全体のノート: {0}",
"Click to open the legend and view the global note(s)": "クリックすると凡例を開き、全体のノートを表示します",
"Kept after Auto-expand was turned off — check it to keep it shown even if Auto-expand changes again": "自動表示を切ったあとも残しています。チェックすると、以後の自動表示に関係なく表示し続けます",
"Shown by auto-expansion — check it to keep it shown even if Auto-expand changes": "関連の自動表示によるものです。チェックすると、自動表示に関係なく表示し続けます",
"Shown by auto-expansion (checkbox locked while focused)": "関連の自動表示によるものです（フォーカス中はチェックを変更できません）",
"ROOT — checked expansion root": "展開の起点（チェック済み）",
"AUTO": "自動",
"KEPT": "保持",
"Shown live by auto-expansion": "関連の自動表示で表示中",
"Kept on screen after Auto-expand was turned off": "自動表示を切ったあとも残しています",
"📝 note: {0}": "📝 ノート: {0}",
"Unban": "除外を解除",
"Ban completely (never shown, even by auto-expand)": "完全に除外（自動表示でも出しません）",
"🚫 banned: {0} table(s)": "🚫 除外中: {0}件",
"Schema overview": "スキーマの概要",
"tables": "テーブル",
"columns": "カラム",
"related pairs": "関連",
"tables with a comment": "コメントのあるテーブル",
"Most connected tables": "関連の多いテーブル",
"Lint findings (1 table)": "設計チェックの指摘（1テーブル）",
"Lint findings ({0} tables)": "設計チェックの指摘（{0}テーブル）",
"Design notes": "設計ノート",
"Click a table to see its details. Double-click it to show only the tables related to it.": "テーブルをクリックすると詳細を、ダブルクリックすると関連するテーブルだけを表示します。",
"Made with erdscope": "erdscopeで作成",
"Lint": "設計チェック",
"warning": "警告",
"info": "情報",
"No column info — this table is not in schema.rb / structure.sql (likely managed by a gem or another database).": "カラムの情報がありません。schema.rb / structure.sql にないテーブルです（gemや別のデータベースが管理している可能性があります）。",
"Indexes": "インデックス",
"one-to-many — one row here owns many rows there": "1対多。こちらの1行が、相手の複数行を持ちます",
"many-to-one — belongs to one row there (this side holds the FK)": "多対1。相手の1行に属します（こちらがFKを持ちます）",
"one-to-one — one row here owns exactly one row there": "1対1。こちらの1行が、相手の1行を持ちます",
"many-to-many — both sides own many, via a join table": "多対多。中間テーブルを介して互いに複数行を持ちます",
"Associations": "関連",
"many-to-many (through) — reached via the join table \"{0}\"": "多対多（through）。中間テーブル「{0}」を経由します",
"(inferred from the FK column name; no association is declared)": "（FKのカラム名からの推測。関連の宣言はありません）",
"(from a database foreign-key constraint)": "（データベースの外部キー制約より）",
"(from a foreign-key definition in the schema file)": "（スキーマファイルの外部キー定義より）",
"(manually declared in the config file)": "（設定ファイルで手動指定）",
"Polymorphic association (target table is decided at runtime)": "ポリモーフィック関連（対象のテーブルは実行時に決まります）",
"(polymorphic)": "（ポリモーフィック）",
"Banned with 🚫": "🚫 で除外中",
"Not displayed — click to add to the diagram": "非表示。クリックすると図に追加します",
"inferred": "推測",
"schema FK": "スキーマFK",
"manual": "手動",
"Notes": "ノート",
"Add Note": "ノートを追加",
"No table notes attached": "このテーブルのノートはありません",
"Edit": "編集",
"Delete": "削除",
"{0} tables selected": "{0}テーブルを選択中",
"Align": "整列",
"Align left edges": "左端をそろえる",
"Left": "左",
"Align right edges": "右端をそろえる",
"Right": "右",
"Align top edges": "上端をそろえる",
"Top": "上",
"Align bottom edges": "下端をそろえる",
"Bottom": "下",
"Align horizontal centers": "左右の中央をそろえる",
"Center": "左右中央",
"Align vertical centers": "上下の中央をそろえる",
"Middle": "上下中央",
"Distribute": "等間隔",
"Distribute horizontally — equalize the gaps": "横方向の間隔を均等にする",
"Horiz.": "横",
"Distribute vertically — equalize the gaps": "縦方向の間隔を均等にする",
"Vert.": "縦",
"Selected": "選択中",
"Remove from selection": "選択から外す",
"Nothing to undo": "元に戻す操作はありません",
"Undid layout change": "配置を元に戻しました",
"Nothing to redo": "やり直す操作はありません",
"Redid layout change": "配置をやり直しました",
"{0} — {1} now overlap (Undo to revert)": "{0}。{1}件が重なりました（元に戻せます）",
"Aligned {0} tables": "{0}テーブルを整列しました",
"Not enough space to distribute without overlap": "重ねずに等間隔にするだけの広さがありません",
"Distributed {0} tables": "{0}テーブルを等間隔に並べました",
"Export failed": "書き出せませんでした",
"Downloaded {0} ✓": "{0} を保存しました ✓",
"Copied SVG markup ✓": "SVGをコピーしました ✓",
"Copied {0} markup ✓ ({1} tables)": "{0}形式でコピーしました ✓（{1}テーブル）",
"Export failed: diagram too large to rasterize — try SVG export instead": "図が大きすぎて画像にできませんでした。SVGで書き出してください",
"Copied to clipboard ✓": "コピーしました ✓",
"Auto-tidy ON — rearranges the overview and replaces manual positions when displayed tables or sizes change": "自動整列をオンにしました。表示するテーブルや大きさが変わると、手で動かした位置も含めて並べ直します",
"Auto-tidy OFF": "自動整列をオフにしました",
"Applied the focused view to the checkboxes": "表示中のテーブルをチェックに反映しました",
"both": "両方向",
"deps": "参照先",
"dependents": "参照元",
"🔍 Focused: {0} (depth {1}, {2})": "🔍 {0} にフォーカス中（深さ {1}、{2}）",
"Auto: pick Vertical or Horizontal for the current viewport on overview full layouts (near-ties keep Vertical)": "自動: 画面の形に合わせて縦か横を選びます（差が小さければ縦）",
"Horizontal: hub-centered left/right branches (overview full layouts only)": "横: 中心のテーブルから左右に広げます（全体図のみ）",
"Vertical: top/bottom depth rows (compatibility default)": "縦: 関連の深さごとに上下へ並べます（標準）",
"Layout applies to the overview only (disabled while focused). Use ↺ inside Focus for the hub-spoke layout.": "レイアウトは全体図だけの設定です（フォーカス中は変更できません）。フォーカス中は ↺ で中心から並べ直せます。",
"Layout orientation for the overview (Auto / Vertical / Horizontal). Independent of Direction (Both/Deps/Dependents). Applies to overview Auto-tidy and ↺ only.": "全体図を並べる向き（自動・縦・横）。関連をたどる「方向」とは別の設定で、全体図の自動整列と ↺ に使います。",
"View name (existing name overwrites)": "ビューの名前（同じ名前は上書きします）",
"My view": "マイビュー",
"Saved view \"{0}\"": "ビュー「{0}」を保存しました",
"Applied view \"{0}\"": "ビュー「{0}」を表示しました",
"Deleted view \"{0}\"": "ビュー「{0}」を削除しました",
"State embedded in the URL (copy it from the address bar)": "表示の状態をURLに埋め込みました（アドレスバーからコピーしてください）",
"Copied share link ✓": "共有リンクをコピーしました ✓",
"Group": "グループ",
"Logical Name": "論理名",
"Comment": "コメント",
"Cols": "カラム数",
"Primary Keys": "主キー",
"Foreign Keys": "外部キー",
"Idx": "索引",
"No matching tables found for scope \"{0}\" matching \"{1}\"": "「{0}」が「{1}」に一致するテーブルはありません",
"No matching tables found": "テーブルはありません",
"Note": "ノート",
"Click to edit inline": "クリックしてその場で編集",
"Edit inline": "その場で編集",
"Advanced edit in modal": "詳しく編集",
"PROPOSED": "案",
"Table": "テーブル",
"Type": "型",
"Key": "キー",
"Default": "初期値",
"No matching columns found for scope \"{0}\" matching \"{1}\"": "「{0}」が「{1}」に一致するカラムはありません",
"No matching columns found": "カラムはありません",
"Type note text...": "本文を入力...",
"Save": "保存",
"Modal...": "詳しく...",
"Clipboard unavailable — downloaded {0} file instead ✓": "コピーできなかったため、{0}ファイルとして保存しました ✓",
"Copied {0} to clipboard ✓": "{0}をコピーしました ✓",
"Reset to base schema — please reload the page to restore original state ✓": "元のスキーマに戻しました。ページを再読み込みすると元の状態になります ✓",
"unknown date": "日時不明",
"A draft saved by an older viewer exists ({0} notes, {1} proposed items). It is not applied automatically.": "以前の版で保存した下書きがあります（ノート{0}件、変更案{1}件）。自動では反映しません。",
"A draft based on an older version of this diagram exists (saved {0}, {1} notes, {2} proposed items). It is not applied automatically.": "この図の以前の版に対する下書きがあります（{0} 保存、ノート{1}件、変更案{2}件）。自動では反映しません。",
"Discarded the old draft ✓": "以前の下書きを破棄しました ✓",
"Downloaded the old draft as Config JSON ✓": "以前の下書きを設定JSONで保存しました ✓",
"Could not convert the draft": "下書きを変換できませんでした",
"Merged {0} additions from the old draft ✓": "以前の下書きから{0}件を取り込みました ✓",
"✓ Changes exported": "✓ 変更を書き出しました",
"Config JSON ready": "設定JSONができました",
"Copied config JSON to clipboard ✓": "設定JSONをコピーしました ✓",
"Downloaded config JSON ✓": "設定JSONを保存しました ✓",
"Downloaded Updated HTML ✓": "更新後のHTMLを保存しました ✓",
"Clipboard unavailable — downloaded Updated HTML file instead ✓": "コピーできなかったため、更新後のHTMLをファイルとして保存しました ✓",
"Copied Updated HTML source to clipboard ✓": "更新後のHTMLのソースをコピーしました ✓",
"Note text is required": "本文を入力してください",
"Table name is required for Table Note": "テーブルのノートにはテーブル名が必要です",
"Unknown table: \"{0}\"": "テーブル「{0}」はありません",
"Source table is required for Relation Note": "関連のノートには参照元テーブルが必要です",
"Unknown source table: \"{0}\"": "参照元テーブル「{0}」はありません",
"Target table is required for Relation Note": "関連のノートには対象テーブルが必要です",
"Unknown target table: \"{0}\"": "対象テーブル「{0}」はありません",
"Saved note ✓": "ノートを保存しました ✓",
"Deleted note ✓": "ノートを削除しました ✓",
"Table name is required": "テーブル名を入力してください",
"Table \"{0}\" already exists": "テーブル「{0}」はすでにあります",
"Added proposed table \"{0}\" ✓": "テーブル案「{0}」を追加しました ✓",
"Column name is required": "カラム名を入力してください",
"Column \"{0}\" already exists in table \"{1}\"": "テーブル「{1}」にカラム「{0}」はすでにあります",
"Added proposed column \"{0}\" to \"{1}\" ✓": "「{1}」にカラム案「{0}」を追加しました ✓",
"Pop-up blocked. Please allow pop-ups for this site.": "ポップアップがブロックされました。このサイトのポップアップを許可してください。",
"Compact view": "簡潔な表示",
"Detailed view": "詳細な表示",
"Copy TSV": "TSVをコピー",
"Copied grid data to clipboard ✓": "一覧表をコピーしました ✓",
"Failed to copy TSV to clipboard.": "TSVをコピーできませんでした。",
"Clipboard API not available. TSV printed to browser console.": "このブラウザではコピーできません。TSVをコンソールに出力しました。",
"Applied the shared view": "共有された表示を開きました"
}
}
};
let LANG = 'en', STRINGS = {};
// T`Added ${n} table(s)` looks up "Added {0} table(s)". A translation may be an
// object of plural forms; the first number in the text picks one.
function T(parts, ...args){
  const key = parts.reduce((text, part, i) => `${text}{${i-1}}${part}`);
  let text = Object.hasOwn(STRINGS, key) ? STRINGS[key] : key;
  if(typeof text === 'object')
    text = text[new Intl.PluralRules(LANG).select(args.find(a => typeof a === 'number'))] ?? text.other;
  return text.replace(/\{(\d)\}/g, (_, i) => args[i]);
}
// the closest language there is a translation for: ja-JP -> ja
function knownLanguage(tag){
  const codes = ['en', ...Object.keys(LOCALES)], want = String(tag).toLowerCase();
  return codes.find(c => c.toLowerCase() === want) || codes.find(c => c.toLowerCase() === want.split('-')[0]);
}
function useLanguage(code){
  LANG = code;
  STRINGS = LOCALES[code]?.strings || {};
  document.documentElement.lang = code;
}
// Text and attributes of the static page. Collected once, before anything is
// drawn, so user data (table names, comments, notes) can never be translated.
const STATIC_TEXT = (() => {
  const found = [], add = (text, set) => {
    const key = text.replace(/\s+/g, ' ').trim();
    if(key) found.push([key, translated => set(text.replace(/\S[^]*\S|\S/, () => translated))]);
  };
  document.querySelectorAll('body *:not(script, style, h1)').forEach(el => {
    el.childNodes.forEach(n => { if(n.nodeType === 3) add(n.data, v => { n.data = v; }); });
    for(const a of ['title', 'placeholder', 'aria-label'])
      if(el.hasAttribute(a)) add(el.getAttribute(a), v => el.setAttribute(a, v));
  });
  return found;
})();
function translateStaticText(){
  STATIC_TEXT.forEach(([key, set]) => set(Object.hasOwn(STRINGS, key) ? STRINGS[key] : key));
}
// What lint.py can report. The text arrives in English, because reports and
// JSON use it too.
const LINT_MESSAGES = [
  KEY`no primary key`, KEY`no relation to any other table`, KEY`{0} is {1}, but {2}.{3} is {4}`,
  KEY`{0} (references {1}) is not the first column of any index`,
  KEY`({0}) (references {1}): no index starts with these columns`, KEY`{0} (polymorphic) is not in any index`,
].map(key => [key, new RegExp('^' + key.replace(/[().]/g, '\\$&').replace(/\{\d\}/g, '(.+?)') + '$')]);
function KEY(parts){ return parts[0]; } // marks a key for translation without looking it up
function lintMessage(message){
  for(const [key, pattern] of LINT_MESSAGES){
    const m = pattern.exec(message);
    if(m) return T(key.split(/\{\d\}/), ...m.slice(1));
  }
  return message;
}
const lintText = t => t.lint.map(f => `${f.rule}: ${lintMessage(f.message)}`).join('\n');
useLanguage(knownLanguage(localStorage.getItem('erd:lang')) || knownLanguage(DATA.lang)
  || (navigator.languages || []).map(knownLanguage).find(Boolean) || 'en');
translateStaticText();

// notes Phase 1: viewer-ready sidecar, already validated/resolved server-side
// (resolve_and_validate_notes in providers.py) — DATA.notes is absent when no
// notes were configured (demo byte-equality), so default to [] here.
const NOTES = DATA.notes || [];
// groups Phase 1: viewer-ready sidecar, already validated/resolved server-side
// (resolve_and_validate_groups in providers.py) — DATA.groups is absent when
// no groups were configured (demo byte-equality), so default to [] here.
const GROUPS = DATA.groups || [];
// --diff-html: {base, added, removed, changed, other}; the marks themselves sit on
// the tables/columns/indexes/associations as `diff` (diff_viewer_tables in diff.py)
const DIFF = DATA.diff || null;
const DIFF_SIGN = {added:'+', removed:'−', changed:'~'};
const diffLabel = kind => ({added:T`added`, removed:T`removed`, changed:T`changed`})[kind];
const tableDiffTitle = kind => ({added:T`Table added`, removed:T`Table removed`, changed:T`Table changed`})[kind];
const diffCls = x => x?.diff ? ' d-'+x.diff : '';
// LocalStorage keys are namespaced per project so multiple ERD pages
// served from the same origin don't share table selections
const LS = k => `erd:${document.title}:${k}`;
// localStorage.setItem throws in Safari private browsing and when the quota
// is exceeded — uncaught, that aborts whatever click/drag handler called it
// partway through, silently. Persisting view state is a nice-to-have, not
// something worth breaking the interaction over, so swallow the failure
// (once per session, so a full quota doesn't spam the console on every move).
let lsWriteFailed = false;
function setLS(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (e) {
    if (!lsWriteFailed) {
      lsWriteFailed = true;
      console.warn('localStorage write failed (private browsing or quota exceeded) '
        + '— view state (selection, layout, panel sizes, ...) will not persist across reloads', e);
    }
  }
}

// ── SVG helper ──────────────────────────────────────────────────────────
const NS = 'http://www.w3.org/2000/svg';
function svgEl(tag, a={}) {
  const el = document.createElementNS(NS, tag);
  for (const [k,v] of Object.entries(a)) el.setAttribute(k, v);
  return el;
}

// ── State ────────────────────────────────────────────────────────────────
let excludedTables = new Set(); // unchecked in list = not shown in overview
let hiddenTables   = new Set(); // fully banned: never shown, even by auto-expand
let focusedTable   = null;
let selectedTables = new Set(); // multi-select for align/distribute; single click = size 1
let selectionAnchor = null;     // last explicit selection target — drives the single-table detail view
let autoExpand     = false;
let expandDepth    = 1;  // 1|2|3|0(=unlimited)
let expandDir      = 'both'; // 'both' | 'out' (depends on) | 'in' (depended by)
let manualExpanded = new Set(); // tables added with ⊕ while focused (not persisted)
// overview ⊕: tables it checks so they're shown, but that shouldn't themselves
// become fresh auto-expand roots (else one ⊕ click cascades past 1 hop
// whenever auto-expand is on, because the newly-checked tables immediately
// expand again on the next getDisplayTables() pass). Not persisted.
let noAutoExpandRoot = new Set();
// tables that were shown only by auto-expand at the moment it was turned
// OFF — kept visible so switching Auto-expand off reads as "stop expanding
// further" rather than "throw away what was already shown". Distinct from
// excludedTables (still unchecked) and noAutoExpandRoot (only meaningful
// while auto-expand is actually running its BFS): a retained table is
// neither an explicit selection nor a fresh BFS root. Cleared whenever
// auto-expand is turned back ON (getDisplayTables() ignores it while ON —
// its own BFS recomputes from scratch), or when the table is promoted,
// removed, or the overview is reset via All/None/a saved view.
let retainedExpandedTables = new Set();
let autoLayout     = false; // re-layout automatically whenever the display set changes
// Overview layout orientation. Independent of expandDir (relation traversal
// Direction: Both/Deps/Dependents). Missing/invalid values fall back to
// 'vertical' for old localStorage, named views, and share links.
//
// Placement engines: Vertical, Horizontal, and Auto (viewport-scored) are
// implemented for overview full layouts. Focus always uses Vertical.
let layoutOrientation = 'vertical'; // 'auto' | 'vertical' | 'horizontal'
const LAYOUT_ORIENTATION_IMPLEMENTED = { auto: true, vertical: true, horizontal: true };
// Which placement engine gridLayout last *chose* when it committed a snap
// (the Layout policy may still be 'auto'). Not a live description of the
// current coordinates: focus exit restores basePos, Undo restores a prior
// position snapshot, and incremental Auto-tidy-off placement never runs
// gridLayout — so after those paths lastLayoutEngine can disagree with
// the geometry on screen. Diagnostics and e2e only; not persisted.
let lastLayoutEngine = 'vertical'; // 'vertical' | 'horizontal'
let colHighlight   = null;  // {table, match} — column-search hit to highlight in the node
// left-pane #search's own regex/case toggles — independent of the toolbar
// Highlight box's wordRegexMode/wordCaseSensitive below (see makeMatcher's
// declaration comment for why the two boxes don't share one mode)
let filterRegexMode = false;
let filterCaseSensitive = false;

// Shared substring/regex matcher used by both search boxes (left-pane
// filter and toolbar Highlight) — centralized after a bug where column
// *comments* were matched at some call sites but not others, because the
// same "toLowerCase().includes()" logic was independently duplicated in
// ~12 places. Every match site now goes through one of two matcher
// instances (wordMatcher for the toolbar box, filterMatcher for the
// left-pane box) instead of reimplementing string matching itself.
//
// makeMatcher(query, {regex, cs}): query='' -> null (callers treat null
// as "no query, matches nothing"). Otherwise:
//   .test(s)   - boolean, the common case
//   .ranges(s) - [[start,end],...] of every match, for escMark()
//   .error     - regex SyntaxError message, or null (drives the red
//                "invalid pattern" state instead of silently matching
//                nothing with no explanation, or silently falling back
//                to substring mode, which would make the same query mean
//                two different things as the user keeps typing)
function makeMatcher(query, {regex=false, cs=false}={}){
  if(!query) return null;
  if(regex){
    let re, reG;
    try{
      re=new RegExp(query, cs?'':'i');    // no 'g' — .test() must stay stateless
      reG=new RegExp(query, cs?'g':'gi'); // 'g' copy used only by matchAll below
    }catch(e){
      return {test:()=>false, ranges:()=>[], error:e.message};
    }
    return {
      test:s=>re.test(String(s)),
      ranges:s=>[...String(s).matchAll(reG)].map(m=>[m.index,m.index+m[0].length]).filter(([a,b])=>b>a),
      error:null,
    };
  }
  const q=cs?query:query.toLowerCase();
  return {
    test:s=>(cs?String(s):String(s).toLowerCase()).includes(q),
    ranges:s=>{
      const str=cs?String(s):String(s).toLowerCase();
      const out=[]; let i=0, idx;
      while((idx=str.indexOf(q,i))>=0){ out.push([idx,idx+q.length]); i=idx+q.length; }
      return out;
    },
    error:null,
  };
}

// toolbar "Highlight" search — separate from #search (which filters the
// left-pane list). Never filters anything; marks matches everywhere
// instead. wordQuery is the raw input value (empty = off, and still used
// for cheap truthy checks); wordMatcher is the compiled matcher derived
// from it plus the regex/case toggles, rebuilt whenever either changes.
// Read on demand by drawNode/renderTableList/showDetails rather than
// pushed into per-table state, so it survives every existing re-render
// path for free.
let wordQuery = '';
let wordMatcher = null;
let wordRegexMode = false;
let wordCaseSensitive = false;
let wordMatchIdx = -1; // rotating cursor for Enter-to-cycle
let wordColHitCache = new Map(); // table -> last-seen wordColHits() signature
function wordColHits(name){
  if(!wordMatcher) return [];
  return (DATA.tables[name]?.columns||[])
    .filter(c=>wordMatcher.test(c.name) || wordMatcher.test(c.comment||''))
    .map(c=>c.name);
}
function wordHit(name){
  if(!wordMatcher) return false;
  return wordMatcher.test(name) || wordColHits(name).length>0
    || wordMatcher.test(DATA.tables[name]?.comment||'')
    // table/relation notes attached to this table count toward Highlight too
    // (a global note has no owning table/node, so it's out of scope here —
    // it's only reachable via the left-pane filter's banner row).
    || notesForTable(name).some(n=>wordMatcher.test(noteText(n)));
}
let colMode        = 0;  // 0=all  1=PK/FK  2=header
let colOverride    = {}; // per-table column-mode override (name -> 0|1|2)
let showEdgeLabels = true;
// groups Phase 1: whether the group-layer frames are drawn at all. Toggle is
// hidden entirely when GROUPS is empty (§ toolbar init below), so this only
// ever matters for a config that actually declared groups.
let showGroups = true;
// export-only options (independent of the live view — the live Labels
// toggle above controls what YOU see while working; these control what
// goes into a PNG/SVG someone else will look at later)
let exportOptLabels = true;
let exportOptRoots  = false;

const nodePos  = {};  // active positions
const basePos  = {};  // saved full-view positions
const nodeSize = {};

// ring depth map (set during hub-spoke layout for CSS tinting)
const ringDepth = {}; // tableName -> depth (0=center, 1=ring1, ...)

let vx=0, vy=0, vs=1;
let isPanning=false, panSX, panSY, panVX, panVY;
let isMarqueeSelecting=false, marqueeStart=null; // world coords; shift-drag on empty canvas
let marqueeStartCX=0, marqueeStartCY=0; // client coords, for the same-units-as-dragMoved 3px threshold
let marqueeJustSelected=false; // suppresses the "click on empty canvas clears selection"
                                // handler for the click event that follows the marquee's
                                // own mouseup — same trick dragMoved uses for node drags
let isDragging=false, dragName, dragOX, dragOY, dragMoved=false, dragCX=0, dragCY=0;
let dragSet=new Set(), dragGroupStart={}; // nodes moving together in the current drag
// groups Phase 1: true while the current drag was started from a group's
// title chip (dragging the whole group by its label) rather than a node —
// suppresses node-snap (a group move has no single "anchor" node to snap)
// and skips per-node selection semantics. dragSet/dragGroupStart/dragName/
// dragUndoSnapshot/dragEdgeCache/isDragging are otherwise fully shared with
// the ordinary multi-node drag machinery above.
let dragIsGroup=false;
let dragUndoSnapshot=null; // nodePos captured at mousedown, committed to undoStack only if the drag actually moved something
// the display set/edge list can't change mid-drag (only checkbox/auto-expand
// changes do that), so it's computed once at mousedown instead of on every
// mousemove — recomputing getDisplayTables() (which can BFS auto-expand
// roots) and getDisplayEdges() per mouse event is the main cost of dragging
// on a large diagram
let dragEdgeCache=null;

// Layout undo/redo: position-only history (not selection/checkbox state —
// changing which tables are displayed is treated as expected, not something
// to undo). Covers drag, align/distribute, and explicit relayouts (↺, and
// colmode/max-rows changes while Auto-tidy is on) — the "I moved things
// carefully, then a misclick wiped it" scenarios.
let undoStack=[], redoStack=[];
const UNDO_LIMIT=30;

const svg    = document.getElementById('er-svg');
const erMain = document.getElementById('er-main');

// ── LocalStorage ──────────────────────────────────────────────────────────
// Valid layout orientations; anything else (including null/undefined) → vertical.
function normalizeLayoutOrientation(v){
  return (v==='auto'||v==='horizontal'||v==='vertical') ? v : 'vertical';
}
function saveState() {
  setLS(LS('excl'), JSON.stringify([...excludedTables]));
  setLS(LS('hid'),  JSON.stringify([...hiddenTables]));
  setLS(LS('ret'),  JSON.stringify([...retainedExpandedTables]));
  setLS(LS('ae'),   String(autoExpand));
  setLS(LS('dep'),  String(expandDepth));
  setLS(LS('cm'),   String(colMode));
  setLS(LS('cov'),  JSON.stringify(colOverride));
  setLS(LS('lbl'),  String(showEdgeLabels));
  setLS(LS('grp'),  String(showGroups));
  setLS(LS('dir'),  expandDir);
  setLS(LS('al'),   String(autoLayout));
  setLS(LS('lo'),   layoutOrientation);
  setLS(LS('xlbl'),  String(exportOptLabels));
  setLS(LS('xroot'), String(exportOptRoots));
  setLS(LS('wre'),  String(wordRegexMode));
  setLS(LS('wcs'),  String(wordCaseSensitive));
  setLS(LS('fre'),  String(filterRegexMode));
  setLS(LS('fcs'),  String(filterCaseSensitive));
  setLS(LS('nm'),   String(nameMode));
  setLS(LS('xnm'),  String(exportNameMode));
}
function loadState() {
  try { excludedTables = new Set(JSON.parse(localStorage.getItem(LS('excl')) || '[]')); } catch{}
  try { hiddenTables   = new Set(JSON.parse(localStorage.getItem(LS('hid'))  || '[]')); } catch{}
  // old saves predate this field entirely, and ret:null / ret:{} / a
  // corrupted value / an unknown table name must all fall back to an empty
  // set without ever aborting the rest of loadState()
  try {
    const raw = JSON.parse(localStorage.getItem(LS('ret')) || '[]');
    retainedExpandedTables = new Set(Array.isArray(raw) ? raw.filter(t => DATA.tables[t]) : []);
  } catch { retainedExpandedTables = new Set(); }
  try { colOverride    = JSON.parse(localStorage.getItem(LS('cov')) || '{}') || {}; } catch{}
  autoExpand  = localStorage.getItem(LS('ae'))  === 'true';
  expandDepth = parseInt(localStorage.getItem(LS('dep')) || '1', 10);
  colMode     = parseInt(localStorage.getItem(LS('cm'))  || '0', 10);
  showEdgeLabels = localStorage.getItem(LS('lbl')) !== 'false';
  showGroups = localStorage.getItem(LS('grp')) !== 'false';
  const mr = parseInt(localStorage.getItem(LS('mr')), 10);
  if (mr > 0) maxRows = mr; // user's choice overrides the CLI default
  expandDir = localStorage.getItem(LS('dir')) || 'both';
  autoLayout = localStorage.getItem(LS('al')) === 'true';
  // absent / null / unknown → vertical (compatibility default for pre-Layout saves)
  layoutOrientation = normalizeLayoutOrientation(localStorage.getItem(LS('lo')));
  exportOptLabels = localStorage.getItem(LS('xlbl'))  !== 'false';
  exportOptRoots  = localStorage.getItem(LS('xroot')) === 'true';
  wordRegexMode      = localStorage.getItem(LS('wre')) === 'true';
  wordCaseSensitive  = localStorage.getItem(LS('wcs')) === 'true';
  filterRegexMode     = localStorage.getItem(LS('fre')) === 'true';
  filterCaseSensitive = localStorage.getItem(LS('fcs')) === 'true';
  nameMode       = parseInt(localStorage.getItem(LS('nm'))  || '0', 10);
  exportNameMode = parseInt(localStorage.getItem(LS('xnm')) || '0', 10);
  // guard against corrupted stored values — they fail silently otherwise
  if (![0,1,2,3].includes(expandDepth)) expandDepth = 1;
  if (![0,1,2].includes(colMode)) colMode = 0;
  if (![0,1,2].includes(nameMode)) nameMode = 0;
  if (![0,1,2].includes(exportNameMode)) exportNameMode = 0;
  if (!['both','out','in'].includes(expandDir)) expandDir = 'both';
  for (const [k,v] of Object.entries(colOverride)) if (![0,1,2].includes(v)) delete colOverride[k];
  // retainedExpandedTables only has meaning while auto-expand is off — a
  // save made (or hand-edited) with ae:true carrying a stale/foreign ret
  // must not resurrect it once auto-expand's own BFS takes over again
  if (autoExpand) retainedExpandedTables.clear();
  // a table that's explicitly checked wins over a contradictory "also
  // retained" entry — retained never overrides an explicit selection
  for (const t of retainedExpandedTables) if (!excludedTables.has(t)) retainedExpandedTables.delete(t);
}

// ── Table helpers ──────────────────────────────────────────────────────────
function allTables() { return Object.keys(DATA.tables).sort(); }

// One expansion step from `name`, honoring the dependency direction:
// 'out' = tables this one depends on (it holds the FK / belongs_to them),
// 'in'  = tables that depend on this one, 'both' = either.
// through/habtm are mutual and follow in every mode. Polymorphic is skipped.
function stepNeighbors(name, dir) {
  const out = new Set();
  (DATA.tables[name]?.associations || []).forEach(a => {
    if (a.polymorphic || !DATA.tables[a.target]) return;
    const mutual = !!a.through || a.type === 'has_and_belongs_to_many';
    const dep = a.type === 'belongs_to'; // name depends on target
    if (mutual || dir === 'both' || (dir === 'out' && dep) || (dir === 'in' && !dep)) out.add(a.target);
  });
  for (const [n, t] of Object.entries(DATA.tables)) {
    if (n === name) continue;
    for (const a of t.associations) {
      if (a.target !== name || a.polymorphic) continue;
      const mutual = !!a.through || a.type === 'has_and_belongs_to_many';
      const nDep = a.type === 'belongs_to'; // n depends on name
      if (mutual || dir === 'both' || (dir === 'out' && !nDep) || (dir === 'in' && nDep)) { out.add(n); break; }
    }
  }
  out.delete(name);
  return out;
}

// BFS up to `depth` hops (depth=0 means unlimited), following expandDir.
// Fully-hidden tables are never visited, so they don't act as bridges either.
function getRelated(rootName, depth) {
  const maxD   = depth === 0 ? 9999 : depth;
  const visited = new Map([[rootName, 0]]); // name -> depth
  let frontier  = [rootName];

  for (let d = 1; d <= maxD && frontier.length > 0; d++) {
    const next = [];
    for (const name of frontier) {
      stepNeighbors(name, expandDir).forEach(t => {
        if (!visited.has(t) && !hiddenTables.has(t)) { visited.set(t, d); next.push(t); }
      });
    }
    frontier = next;
  }
  return visited; // Map<name, depth>
}

// Overview: checkbox selection minus hidden. With auto-expand on, every
// checked table becomes a BFS root and its neighbors are pulled in too.
// With auto-expand off, tables retained from the last time it WAS on stay
// visible too (see retainedExpandedTables above) — turning the toggle off
// stops further expansion, it does not retract what's already shown.
// Focus: always shows the table + relations up to expandDepth —
// that is the point of focusing, so it does not depend on the auto-expand toggle.
// Checkboxes never limit expansion (uncheck ≠ ban; use 🚫 to ban).
function getDisplayTables() {
  if (!focusedTable) {
    if (!autoExpand) {
      return allTables().filter(t => !hiddenTables.has(t)
        && (!excludedTables.has(t) || retainedExpandedTables.has(t)));
    }
    const base = allTables().filter(t => !hiddenTables.has(t) && !excludedTables.has(t));
    if (base.length === 0) return base;
    const seen = new Set(base);
    const total = allTables().filter(t => !hiddenTables.has(t)).length;
    for (const root of base) {
      if (seen.size >= total) break;
      if (noAutoExpandRoot.has(root)) continue; // ⊕-added: shown, but not a fresh root
      getRelated(root, expandDepth).forEach((d, t) => { if (!hiddenTables.has(t)) seen.add(t); });
    }
    return allTables().filter(t => seen.has(t));
  }
  const rel = getRelated(focusedTable, expandDepth);
  return allTables().filter(t => (rel.has(t) || manualExpanded.has(t)) && !hiddenTables.has(t));
}

// Pure classifier (no side effects) for how `name` is currently shown in the
// non-focused Overview — shared by drawNode() and renderTableList() so the
// canvas and the list never disagree about root/checked/auto/retained/
// excluded/banned state. `displaySet` is getDisplayTables() computed ONCE
// by the caller (a Set) — this must never call getDisplayTables() itself,
// or a full-list render becomes O(n²).
function overviewDisplayKind(name, displaySet) {
  if (hiddenTables.has(name)) return 'banned';
  if (!displaySet.has(name)) return 'excluded';
  if (!excludedTables.has(name)) {
    return (autoExpand && !noAutoExpandRoot.has(name)) ? 'root' : 'checked';
  }
  return retainedExpandedTables.has(name) ? 'retained' : 'auto';
}

// Add tables to the current view: while focused they join manualExpanded
// (transient deep-dive); in the overview their checkboxes get checked, but
// marked noAutoExpandRoot so a single ⊕ click can't cascade past 1 hop when
// auto-expand is on (see the flag's declaration for why).
function addTables(names, label){
  const cur=new Set(getDisplayTables());
  const add=[...names].filter(t=>!cur.has(t)&&!hiddenTables.has(t)&&DATA.tables[t]);
  if(!add.length){ showToast(T`No related tables to add`); return; }
  if(focusedTable){
    add.forEach(t=>manualExpanded.add(t));
    switchFocusTable(); // re-run hub-spoke including the new tables
  } else {
    add.forEach(t=>{ excludedTables.delete(t); noAutoExpandRoot.add(t); });
    saveState();
  }
  refreshView(); renderTableList();
  showToast(label ? T`Added ${add.length} table(s) related to ${label}` : T`Added ${add.length} table(s)`);
}

function getDisplayEdges(tables) {
  const tset = new Set(tables);
  const map  = new Map();
  tables.forEach(name => {
    (DATA.tables[name]?.associations || []).forEach(a => {
      if (a.polymorphic || !tset.has(a.target)) return;
      // when the join table itself is on screen, the A–join–B chain
      // represents the relation — drop the direct many-to-many edge
      if (a.through && tset.has(a.through)) return;
      if (a.type === 'has_and_belongs_to_many' && tset.has([name, a.target].sort().join('_'))) return;
      const key = [name, a.target].sort().join('\x00');
      if (!map.has(key)) map.set(key, {source:name, target:a.target, assocs:[]});
      map.get(key).assocs.push({from:name, ...a});
    });
  });
  return [...map.values()];
}

// ── Column mode ────────────────────────────────────────────────────────────
const colModeLabel = mode => [T`All`, 'PK/FK', T`Name`][mode];

function effColMode(name) { return colOverride[name] ?? colMode; }
// a column counts as FK only when a real association actually backs it
// (declared, DB constraint, or --infer-fk) — fk_columns is computed
// server-side in _finish() from those associations, not guessed from the
// column name here, so the badge can't claim a relation that isn't real
function isFkCol(table, colName) {
  return (DATA.tables[table]?.fk_columns || []).includes(colName);
}

function visibleCols(name) {
  const all = DATA.tables[name]?.columns || [];
  const m = effColMode(name);
  if (m === 0) return all;
  if (m === 1) return all.filter(c => c.primary || isFkCol(name, c.name) || c.diff);
  return [];
}

// ── Schema diff / lint helpers ─────────────────────────────────────────────
function diffFieldsText(x){
  const show=v=>v===''||v==null ? '(none)' : String(v);
  return Object.entries(x.diff_fields||{}).map(([k,v])=>`${k}: ${show(v.old)} → ${show(v.new)}`).join('\n');
}
const lintLevel = t => t.lint.some(f=>f.severity==='warning') ? 'warning' : 'info';
// an edge bundles every relation between two tables: one status if they agree
function edgeDiff(edge){
  const st=new Set(edge.assocs.map(a=>a.diff||''));
  if(st.size===1) return [...st][0];
  return 'changed';
}
// which tables a diff page shows: 'changes' | 'near' (plus direct neighbors) | 'all'
function diffScopeTables(scope){
  const changed=allTables().filter(t=>DATA.tables[t].diff);
  if(!changed.length || scope==='all') return new Set(allTables());
  const keep=new Set(changed);
  if(scope==='near') changed.forEach(t=>stepNeighbors(t,'both').forEach(n=>keep.add(n)));
  return keep;
}
// highlight the button that matches what is shown now, however it got there
function updateDiffBar(displaySet){
  if(!DIFF || focusedTable) return;
  let found=false;
  for(const scope of ['all','near','changes']){
    const want=diffScopeTables(scope);
    const on=!found && want.size===displaySet.size && [...want].every(t=>displaySet.has(t));
    found=found||on;
    document.querySelector(`#diff-bar [data-ds="${scope}"]`).classList.toggle('active', on);
  }
}
// the focus bar, the diff bar and the legend stack; the diff bar may wrap
function placeDiffBar(){
  const bar=document.getElementById('diff-bar');
  const top=document.getElementById('focus-bar').offsetHeight;
  bar.style.top=top+'px';
  document.getElementById('legend').style.top=(top+bar.offsetHeight+10)+'px';
}
function applyDiffScope(scope){
  const keep=diffScopeTables(scope);
  excludedTables=new Set(allTables().filter(t=>!keep.has(t)));
  hiddenTables.clear(); retainedExpandedTables.clear(); noAutoExpandRoot.clear();
  autoExpand=false;
}
function updateDiffCounts(){
  if(!DIFF) return;
  for(const k of ['added','removed','changed'])
    document.getElementById('diff-n-'+k).textContent=`${DIFF_SIGN[k]} ${DIFF[k]} ${diffLabel(k)}`;
  document.getElementById('diff-other').textContent=
    (DIFF.added+DIFF.removed+DIFF.changed ? T`tables vs ${DIFF.base}` : T`No table differences vs ${DIFF.base}`)
    +(DIFF.other ? ' · '+T`${DIFF.other} note/group difference(s), see the text report` : '');
}
function initDiffBar(){
  if(!DIFF) return;
  document.body.classList.add('diffmode');
  // an earlier report's column mode must not hide changed columns either
  colMode=0; colOverride={};
  // tall tables open at their first change
  for(const [name,t] of Object.entries(DATA.tables)){
    const at=t.diff==='changed' ? t.columns.findIndex(c=>c.diff) : -1;
    if(at>=maxRows) colScroll[name]=at-Math.floor(maxRows/2);
  }
  updateDiffCounts();
  document.querySelectorAll('#diff-bar [data-ds]').forEach(b=>b.addEventListener('click',()=>{
    if(focusedTable) clearFocus();
    applyDiffScope(b.dataset.ds);
    saveState(); syncControlsUI(); updateHiddenBar();
    refreshView(true, true); renderTableList(); showDetails();
  }));
  placeDiffBar();
  const ro=new ResizeObserver(placeDiffBar);
  ro.observe(document.getElementById('diff-bar')); ro.observe(document.getElementById('focus-bar'));
}

// ── Node size ──────────────────────────────────────────────────────────────
const HDR_H=30, ROW_H=20, MIN_W=160, PAD=16;
let maxRows = __MAX_ROWS__; // CLI --max-rows default; adjustable in the toolbar
const colScroll = {}; // name -> first visible column index (for tall tables)

// CJK glyphs render roughly 2x as wide as Latin ones in the UI's monospace
// font — treat any codepoint outside Latin-1 as 2 width units, everything
// else as 1, so mixed-script strings (a Japanese logical name next to an
// English physical one) size and truncate correctly instead of assuming
// 1 char == 1 unit like the rest of this file's plain name.length math did
// before logical names existed.
function displayWidthUnits(s){
  let w=0;
  for(const ch of s) w += /[^\x00-\xff]/.test(ch) ? 2 : 1;
  return w;
}

// Table comments are free text (often a long paragraph, not a short
// business name) — cap to a readable prefix: first line only, then a
// fixed *display-width* budget so CJK comments don't balloon whatever
// they're rendered into. Shared by the node header, the left-pane list
// row, and PlantUML's entity alias (see exportToPlantUML).
const LOGICAL_NAME_CAP = 16;
function logicalName(name){
  const c=(DATA.tables[name]?.comment||'').split('\n')[0].trim();
  if(!c) return '';
  let units=0, out='';
  for(const ch of c){
    const w=/[^\x00-\xff]/.test(ch)?2:1;
    if(units+w>LOGICAL_NAME_CAP) return out+'…';
    units+=w; out+=ch;
  }
  return out;
}

// Which of physical/logical name(s) the header shows — a *display*
// setting, not a data one: search/matching always considers both
// regardless of this mode (see wordHit/renderTableList's filter, which
// read DATA.tables[name].comment directly, never headerDisplayString).
// 0 = both (default, physical（logical）) · 1 = physical only ·
// 2 = logical only (falls back to physical when a table has no comment —
// there's nothing else to show). Persisted like colMode/showEdgeLabels.
let nameMode = 0;
// Export gets its own independent copy — same reasoning as
// exportOptLabels/exportOptRoots above: what you're currently looking at
// and what you hand to someone else are different questions, and forcing
// them to match would mean changing your own view just to export a
// specific look.
let exportNameMode = 0;

// The full header string (physical + 「logical」, when present) used both
// to render the node title and to size the node — kept as one function so
// the two can never drift apart (a header wider than the box it sized).
// Reflects the *live* nameMode (export's own mode only affects which
// pre-rendered tspan CSS hides — see buildExportSvg — not node sizing).
function headerDisplayString(name){
  const lg=logicalName(name);
  if(!lg || nameMode===1) return name;
  if(nameMode===2) return lg;
  return `${name}（${lg}）`;
}

function calcSize(name) {
  const cols    = visibleCols(name);
  const allCnt  = (DATA.tables[name]?.columns || []).length;
  // header icon buttons (⊖/⊕/▤) live in a ~56px-wide zone on the right of
  // the header, unrelated to the centered title text's own width — a
  // header showing only the physical name was rarely wide enough to reach
  // them, but a header that's grown with a logical name commonly is, so
  // reserve headroom for the icon cluster whenever the *displayed* header
  // (not just the physical name) pushes the header wider
  const nameW   = displayWidthUnits(headerDisplayString(name)) * 8.5 + PAD
    + (headerDisplayString(name)!==name ? 56 : 0);
  const colW    = cols.map(c => (c.name.length + c.type.length + 2) * 7.2 + 52);
  const shown   = Math.min(cols.length, maxRows);
  const noSchema = allCnt === 0 && !!DATA.tables[name]?.schema_missing;
  const footer  = (cols.length > maxRows || (effColMode(name) > 0 && allCnt > cols.length) || noSchema) ? 1 : 0;
  // scrollable nodes get extra width so the scrollbar doesn't touch the type column
  const w = Math.max(MIN_W, nameW, ...colW, 0) + (cols.length > maxRows ? 10 : 0);
  const h = HDR_H + shown * ROW_H + footer * ROW_H + (shown + footer > 0 ? 6 : 4);
  return {w, h};
}

// ── Layout ──────────────────────────────────────────────────────────────────
// Shelf packing: rows of real-size nodes wrapped to the viewport shape.
// Alphabetical order is kept so the eye can scan A→Z; no overlaps.
// Order tables so connected ones sit next to each other in the shelf
// (DFS over the visible subgraph, starting from the alphabetical first).
// keeps chains like account – list_accounts – lists adjacent.
// Overview layout: each connected component is split into rows by BFS depth
// from its highest-degree table (concentric rings, laid out as rows instead
// of circles — a circular ring wastes the four corners of a rectangular
// viewport). Every edge therefore connects the
// same row or an adjacent one — the old width-wrapped rows could put two
// connected tables many rows apart, or split a dense cluster across one row
// with no adjacency, forcing edges into long detour arcs around whatever
// sat between them (see HANDOFF for the concrete example). Components are
// then shelf-packed side by side toward the viewport aspect ratio.
// widest physical row worth laying out: anything wider renders below ~60%
// zoom on a typical viewport. Both the overview's sub-row wrap and the
// incremental group placement break rows up at this width.
const MAX_ROW_W=1700;
// Horizontal: up to this many stacks of branches per side, and only when that
// makes the diagram's limiting dimension at least 10% smaller
const HORIZONTAL_MAX_STACKS=8, HORIZONTAL_WRAP_GAIN=0.9;
// table-order improvement (gridLayout's reduceCrossings)
const ORDER_CROSS=200;      // one crossing weighs as much as this much line length
const ORDER_PASSES=4;
const ORDER_WORK=4000000;   // counted, not timed, so layouts stay deterministic

// ── Layout candidate scoring (pure helpers) ──────────────────────────────────
// gridLayout evaluates a small bounded set of row-width policies (see below)
// and picks whichever fills the current viewport best, instead of committing
// to one width heuristic up front. These helpers compute that score without
// touching global state so a candidate can be measured, compared, and thrown
// away without side effects.

// tight bounding box of `tables` under a given position map (defaults to the
// live nodePos), using each table's real nodeSize — no padding included here,
// callers that need fitView()'s viewport padding add it via fitScaleFor.
function layoutBBoxOf(tables, posMap){
  posMap = posMap || nodePos;
  let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity;
  tables.forEach(t=>{
    const p=posMap[t]; if(!p) return;
    const s=nodeSize[t]||calcSize(t);
    x0=Math.min(x0,p.x-s.w/2); y0=Math.min(y0,p.y-s.h/2);
    x1=Math.max(x1,p.x+s.w/2); y1=Math.max(y1,p.y+s.h/2);
  });
  if(!isFinite(x0)) return null;
  return {x0,y0,x1,y1,w:x1-x0,h:y1-y0};
}

// scale at which `bbox` would fit the given viewport rect, using the exact
// same effective padding (30px per side, folded into fitView()'s per-node
// min/max) and maxZoom tiers as fitView() itself — a candidate that scores
// well here is a candidate fitView() will actually display well.
function fitScaleFor(bbox, R, tableCount){
  if(!bbox || !R || !R.width || !R.height) return 0;
  const gW=bbox.w+60, gH=bbox.h+60;
  const maxZoom = tableCount<=3 ? 4.0 : tableCount<=8 ? 2.5 : tableCount<=20 ? 1.8 : 1.4;
  return Math.min(maxZoom, Math.min(R.width/gW, R.height/gH)) * 0.92;
}

// deterministic tie-breaker: sum of straight-line lengths of edges implied
// by `adj` (an adjacency Map as built at the top of gridLayout), each edge
// counted once. Shorter total length reads as fewer/shorter detour arcs.
function totalAdjEdgeLength(adj, posMap){
  posMap = posMap || nodePos;
  let sum=0;
  adj.forEach((neighbors,t)=>{
    const p=posMap[t]; if(!p) return;
    neighbors.forEach(n=>{
      if(t>=n) return; // undirected adjacency: count each pair once
      const q=posMap[n]; if(!q) return;
      sum+=Math.hypot(p.x-q.x, p.y-q.y);
    });
  });
  return sum;
}

// true if any two of `tables` overlap under the live nodePos/nodeSize —
// used to catch a node that group-obstacle resolution pushed into another
// table (see resolveGroupObstacles). O(n^2) but only run a bounded number
// of times (once per layout candidate, only when groups are visible).
function anyNodeOverlap(tables){
  for(let i=0;i<tables.length;i++){
    const a=tables[i], pa=nodePos[a]; if(!pa) continue;
    const sa=nodeSize[a]||calcSize(a);
    for(let j=i+1;j<tables.length;j++){
      const b=tables[j], pb=nodePos[b]; if(!pb) continue;
      const sb=nodeSize[b]||calcSize(b);
      if(Math.abs(pa.x-pb.x)<(sa.w+sb.w)/2 && Math.abs(pa.y-pb.y)<(sa.h+sb.h)/2) return true;
    }
  }
  return false;
}

// true if any non-member table currently intersects some group's frame —
// checked AFTER resolveResidualOverlaps below, since that pass (like
// resolveGroupObstacles itself) can push a non-member table around and
// land it back inside a frame resolveGroupObstacles had already cleared
// it from (Sol review). resolveResidualOverlaps only moves a member when
// its conflict has no non-member alternative (two different groups'
// members overlapping — see its own doc comment), which is rare enough
// that this check still only needs to re-verify non-member positions in
// the overwhelmingly common case; the pathological member-moved case is
// covered by anyNodeOverlap()'s own re-check in runPass, not here.
function anyNonMemberInGroupFrame(tables){
  if(!GROUPS.length) return false;
  const displayed=new Set(getDisplayTables());
  return GROUPS.some(g=>{
    const bbox=groupFrameBBox(g.tables, displayed);
    if(!bbox) return false;
    const memberSet=new Set(g.tables);
    return tables.some(t=>{
      if(memberSet.has(t)) return false;
      const p=nodePos[t]; if(!p) return false;
      const s=nodeSize[t]||calcSize(t);
      const x0=p.x-s.w/2, y0=p.y-s.h/2, x1=p.x+s.w/2, y1=p.y+s.h/2;
      return x0<bbox.x1 && x1>bbox.x0 && y0<bbox.y1 && y1>bbox.y0;
    });
  });
}

// Bounded, deterministic last-resort correction (item 4 review escalation):
// resolveGroupObstacles' group-frame-avoiding push can, rarely, land a
// pushed table on top of some other ordinary table. Rather than let that
// residual overlap silently ride into the final scoring (a "safe" fallback
// to the first candidate is not actually safe if that candidate ALSO
// overlaps), nudge just the offending table clear using the exact same
// down/right/left least-travel rule resolveGroupObstacles itself already
// uses — bounded to a few passes, not an open-ended collision solver. Runs
// over the whole candidate's table set, not a caller-restricted subset,
// because every table in a gridLayout pass is this pass's own tentative
// output (unlike layoutAll's incremental path, nothing here is an
// already-placed position some other caller needs left alone).
//
// Prefers moving a NON-member over a group member (mirrors
// resolveGroupObstacles' own guarantee — see its "never moves a member"
// test): moving a member would shift that group's own frame bbox, which
// could newly enclose some other, previously-fine non-member table — a
// problem this pass has no way to even notice, let alone fix (Sol review).
//
// This is a PREFERENCE, not an absolute rule, and deliberately per-PAIR
// rather than "any table in any group is globally frozen": resolveGroupObstacles
// itself only protects the ONE group whose frame it's currently resolving
// obstacles for — a member of group B is fair game while clearing group
// A's frame, so two DIFFERENT groups' members can end up overlapping each
// other with no non-member available to move instead (Sol review, 5th
// pass — every groups fixture before this only had one group, so nothing
// exercised it). A blanket "never move any member of any group" left that
// case permanently unresolved: neither table in the pair was ever allowed
// to move. So: skip moving t away from o only when o is NOT a member
// (o will get its own turn and move instead) — when BOTH t and o are
// members (whether of the same or different groups), moving is allowed,
// since there is no non-member alternative for that specific conflict.
// Least-travel push out of an axis-aligned obstacle box. Vertical layouts
// keep the historical down/right/left set (rows grow top→bottom). Horizontal
// layouts also allow up so side-by-side branches are not systematically shoved
// downward. Tie-break order is fixed for determinism: down > right > left > up.
function leastTravelClearancePos(p, s, box, allowUp){
  const x0=p.x-s.w/2, y0=p.y-s.h/2, x1=p.x+s.w/2, y1=p.y+s.h/2;
  const pad=20;
  const cands=[
    {ord:0, cost:box.y1-y0, pos:{x:p.x, y:box.y1+pad+s.h/2}},       // down
    {ord:1, cost:box.x1-x0, pos:{x:box.x1+pad+s.w/2, y:p.y}},       // right
    {ord:2, cost:x1-box.x0, pos:{x:box.x0-pad-s.w/2, y:p.y}},       // left
  ];
  if(allowUp) cands.push({ord:3, cost:y1-box.y0, pos:{x:p.x, y:box.y0-pad-s.h/2}});
  cands.sort((a,b)=> (a.cost-b.cost) || (a.ord-b.ord));
  return cands[0].pos;
}
// Set true for the duration of a Horizontal runPass (including Auto's
// Horizontal candidate) so group/residual clearance can push up without
// permanently coupling to the user's Layout policy.
let _runPassIsHorizontal=false;
function layoutAllowsUpClearance(){
  // focus always uses the Vertical engine; overview Horizontal (or Auto's
  // Horizontal evaluation pass) may push up as least-travel
  return _runPassIsHorizontal && !focusedTable;
}

function resolveResidualOverlaps(tables){
  const memberSet=new Set(GROUPS.flatMap(g=>g.tables));
  const allowUp=layoutAllowsUpClearance();
  for(let pass=0; pass<3; pass++){
    let moved=false;
    for(let i=0;i<tables.length;i++){
      const t=tables[i], p=nodePos[t]; if(!p) continue;
      const s=nodeSize[t]||calcSize(t);
      for(let j=0;j<tables.length;j++){
        if(i===j) continue;
        const o=tables[j], q=nodePos[o]; if(!q) continue;
        const os=nodeSize[o]||calcSize(o);
        const x0=p.x-s.w/2, y0=p.y-s.h/2, x1=p.x+s.w/2, y1=p.y+s.h/2;
        const ox0=q.x-os.w/2, oy0=q.y-os.h/2, ox1=q.x+os.w/2, oy1=q.y+os.h/2;
        if(!(x0<ox1 && x1>ox0 && y0<oy1 && y1>oy0)) continue;
        if(memberSet.has(t) && !memberSet.has(o)) continue; // defer to o's own turn instead
        nodePos[t]=leastTravelClearancePos(p, s, {x0:ox0,y0:oy0,x1:ox1,y1:oy1}, allowUp);
        moved=true;
        break; // re-check t against everything again on the next pass
      }
    }
    if(!moved) break;
  }
}

// Unconditional guarantee, only ever reached if the bounded correction
// above still leaves a node-node overlap (a multi-way conflict 3 passes
// couldn't fully untangle — pathological, not expected in practice): move
// just the still-overlapping tables to a deterministic column beyond the
// whole layout's bbox. Guaranteed overlap-free by construction (strictly
// beyond every other table's right edge, stacked with normal gaps), even
// though it may look visually odd — "no node-on-node overlap" is a harder
// requirement than "ideally placed", matching the review's ask for a safe
// fallback that prioritizes overlap-freedom.
//
// Decides who to evacuate PER OVERLAPPING PAIR, independently of every
// other conflict in `tables` (Sol review, 6th pass): the previous version
// only fell back to evacuating members when there was NO non-member
// anywhere in the WHOLE offender set — so one unrelated member-vs-non-
// member conflict elsewhere in the same candidate could mask a completely
// separate member-vs-member conflict, leaving it unresolved (e.g. alpha
// member ↔ beta member overlapping in one spot, AND some other member ↔
// some non-member overlapping in a totally unrelated spot — the lone
// non-member offender made the whole tangle look "has an alternative",
// even though it does nothing for the first pair). Prefers the non-member
// side of each pair (same rule as resolveResidualOverlaps); if both sides
// of a pair are members, evacuates whichever sorts first (deterministic —
// neither side is inherently "safer" to move once there's truly no
// non-member alternative FOR THAT PAIR).
function evacuateOverlappingTables(tables){
  const memberSet=new Set(GROUPS.flatMap(g=>g.tables));
  const movable=new Set();
  for(let i=0;i<tables.length;i++){
    const a=tables[i], pa=nodePos[a]; if(!pa) continue;
    const sa=nodeSize[a]||calcSize(a);
    for(let j=i+1;j<tables.length;j++){
      const b=tables[j], pb=nodePos[b]; if(!pb) continue;
      const sb=nodeSize[b]||calcSize(b);
      if(!(Math.abs(pa.x-pb.x)<(sa.w+sb.w)/2 && Math.abs(pa.y-pb.y)<(sa.h+sb.h)/2)) continue;
      const aIsMember=memberSet.has(a), bIsMember=memberSet.has(b);
      if(!aIsMember) movable.add(a);
      else if(!bIsMember) movable.add(b);
      else movable.add(a<b ? a : b);
    }
  }
  if(!movable.size) return;
  let x1=-Infinity, y0=Infinity;
  tables.forEach(t=>{
    const p=nodePos[t]; if(!p) return;
    const s=nodeSize[t]||calcSize(t);
    x1=Math.max(x1, p.x+s.w/2); y0=Math.min(y0, p.y-s.h/2);
  });
  if(!isFinite(x1)) return;
  let sy=y0;
  [...movable].sort().forEach(t=>{
    const s=nodeSize[t]||calcSize(t);
    nodePos[t]={x:x1+60+s.w/2, y:sy+s.h/2};
    sy+=s.h+40;
  });
}

// Auto orientation tolerances: if fitScale and edgeLen differ by at most
// these *relative* amounts, treat candidates as effectively tied and prefer
// Vertical (anti-jitter / compatibility default). Documented constants —
// not knobs. Absolute floors avoid division noise on tiny values.
const AUTO_FIT_SCALE_REL=0.08;
const AUTO_EDGE_LEN_REL=0.05;
function layoutCandidatesEffectivelyTied(a, b){
  if(!!a.overlap!==!!b.overlap) return false;
  const maxFit=Math.max(a.fitScale, b.fitScale, 1e-6);
  if(Math.abs(a.fitScale-b.fitScale)/maxFit>AUTO_FIT_SCALE_REL) return false;
  const maxE=Math.max(a.edgeLen, b.edgeLen, 1e-6);
  if(Math.abs(a.edgeLen-b.edgeLen)/maxE>AUTO_EDGE_LEN_REL) return false;
  return true;
}

// rank layout candidates {fitScale, overlap, edgeLen[, orientation]}:
// no-overlap always beats any-overlap, then larger fitScale, then shorter
// edgeLen, then declaration order. If EVERY candidate still overlaps, fall
// back to the first candidate (safe Vertical-first when Auto builds the
// list as V then H). When orientations are mixed (Auto), a Horizontal win
// that is only within tolerance of a clean Vertical candidate yields to
// Vertical instead.
function pickBestLayoutCandidate(results){
  const ranked=results.slice().sort((a,b)=>{
    if(a.overlap!==b.overlap) return a.overlap ? 1 : -1;
    if(Math.abs(a.fitScale-b.fitScale)>1e-9) return b.fitScale-a.fitScale;
    if(Math.abs(a.edgeLen-b.edgeLen)>1e-9) return a.edgeLen-b.edgeLen;
    return 0;
  });
  if(ranked[0].overlap) return results[0];
  const best=ranked[0];
  if(best.orientation==='horizontal'){
    // prefer the best clean Vertical that is effectively tied with best
    for(const r of ranked){
      if(r.overlap || r.orientation!=='vertical') continue;
      if(layoutCandidatesEffectivelyTied(best, r)) return r;
    }
  }
  return best;
}

// `adaptive`: evaluate the bounded row-width candidate set (see runPass
// below). Scoped in review (Sol) to explicit Auto-tidy relayouts and the ↺
// button only — the work order's own objective statement scopes this task
// to "Auto-tidy and the ↺ re-layout action", not gridLayout's every caller.
// Left false (single policy=1 pass, byte-identical to the pre-candidate
// behavior) for initial page load, focus mode entry/switch, and any other
// path that reaches gridLayout only incidentally (e.g. "All" from an empty
// display with Auto-tidy off) — those keep the layout the user already saw
// and don't pay the ~3x evaluation cost on every render.
function gridLayout(tables, preferredHub, adaptive) {
  const gapX=40, gapY=60, gap=90;
  const tset=new Set(tables);
  // Overview Horizontal uses a real left/right branch engine (not an X/Y
  // swap). Focus always keeps the Vertical hub-spoke path via preferredHub.
  // Auto evaluates a bounded set of Vertical + Horizontal finals and picks
  // deterministically (Vertical on near-ties) — only when gridLayout already
  // runs a full overview layout (↺, Layout change, Auto-tidy full pack).
  const forceVertical = !!preferredHub; // focus mode
  const orientMode = forceVertical ? 'vertical' : layoutOrientation; // auto|vertical|horizontal

  const adj=new Map(tables.map(t=>[t,new Set()]));
  for(const [n,t] of Object.entries(DATA.tables)){
    if(!tset.has(n)) continue;
    (t.associations||[]).forEach(a=>{
      if(a.polymorphic||a.target===n||!tset.has(a.target)) return;
      adj.get(n).add(a.target); adj.get(a.target).add(n);
    });
  }

  // connected components (alphabetical seed order keeps runs stable); size-1
  // components are isolated tables, laid out separately as plain rows below
  const seen=new Set(), comps=[], singles=[];
  for(const t of tables.slice().sort()){
    if(seen.has(t)) continue;
    const comp=[], stack=[t];
    while(stack.length){
      const c=stack.pop();
      if(seen.has(c)) continue;
      seen.add(c); comp.push(c);
      adj.get(c).forEach(n=>{ if(!seen.has(n)) stack.push(n); });
    }
    if(comp.length>1) comps.push(comp); else singles.push(comp[0]);
  }

  // row-width policy for the current candidate pass (see runPass below):
  // 1 = today's adaptive target, a wider multiplier, or 'max' to force the
  // MAX_ROW_W ceiling — a bounded set of candidates, not an open-ended search.
  let widthPolicy=1;

  function layoutComponent(comp){
    // focus mode wants the focused table itself at the center, not
    // whichever node happens to have the highest degree within it
    const hub=(preferredHub && comp.includes(preferredHub)) ? preferredHub
      : comp.slice().sort((a,b)=>(adj.get(b).size-adj.get(a).size)||a.localeCompare(b))[0];
    const depMap=new Map([[hub,0]]);
    let frontier=[hub];
    while(frontier.length){
      const next=[];
      frontier.forEach(name=>{
        adj.get(name).forEach(n=>{
          if(!depMap.has(n)){ depMap.set(n, depMap.get(name)+1); next.push(n); }
        });
      });
      frontier=next;
    }
    // feeds the ring-1/2/3 header tint in focus mode (how far a table is
    // from the focused one) — only meaningful for the focused component,
    // not the general overview
    if(hub===preferredHub) depMap.forEach((d,t)=>{ ringDepth[t]=d; });
    const byDepth={};
    depMap.forEach((d,t)=>{ (byDepth[d]=byDepth[d]||[]).push(t); });

    // target row width: a hub with many direct children makes one BFS depth
    // much wider than the rest ("wedge" shape, mostly empty bounding box) —
    // wrap any row wider than this back into multiple physical sub-rows.
    // Target from the component's expected height (depth count × a typical
    // row band) × the viewport aspect, not from total node area — an
    // area-based guess doesn't know a BFS layout already has one mandatory
    // row per depth, so it under-targets width and over-wraps, leaving the
    // component too tall instead of too wide.
    const depths=Object.keys(byDepth).length;
    const avgRowH=comp.reduce((s,t)=>s+(nodeSize[t]||calcSize(t)).h,0)/comp.length;
    const estHeight=depths*(avgRowH+gapY);
    const baseTargetW=Math.max(700, estHeight*viewAspect()*1.15);
    const rowTargetW=widthPolicy==='max' ? MAX_ROW_W : Math.min(MAX_ROW_W, baseTargetW*widthPolicy);

    const xc=new Map(); // placed x-centers, feeds the next row's ordering
    const rows=[];      // every physical row as {d, ts}, for reduceCrossings()
    const placeRow=(sr, rowY, d)=>{
      rows.push({d, ts:sr});
      const rw=sr.reduce((s,t)=>s+(nodeSize[t]||calcSize(t)).w+gapX,0)-gapX;
      // shift the row so members sit under their already-placed neighbors
      // (mean offset) instead of centering every row on the component axis:
      // a centered row puts e.g. two grandchildren in the middle while
      // their parents sit at the far end of a wide wrapped depth-1 row,
      // forcing long swooping arcs under the whole component. Symmetric
      // rows (a star's children around the hub) get shift ≈ 0, so the
      // common case stays visually centered.
      let shift=0;
      {
        const deltas=[]; let x=-rw/2;
        sr.forEach(t=>{
          const s=nodeSize[t]||calcSize(t);
          const ns=[...adj.get(t)].filter(n=>xc.has(n));
          if(ns.length) deltas.push(ns.reduce((a,n)=>a+xc.get(n),0)/ns.length-(x+s.w/2));
          x+=s.w+gapX;
        });
        if(deltas.length) shift=deltas.reduce((a,b)=>a+b,0)/deltas.length;
      }
      let x=shift-rw/2;
      sr.forEach(t=>{
        const s=nodeSize[t]||calcSize(t);
        const cx=x+s.w/2;
        nodePos[t]={x:cx, y:rowY};
        xc.set(t,cx);
        x+=s.w+gapX;
      });
    };
    let y=0, hubH=0;
    Object.keys(byDepth).map(Number).sort((a,b)=>a-b).forEach(d=>{
      let row=byDepth[d];
      if(d>0){
        // preferred x = mean x of this row's already-placed (row d-1) neighbors
        // — keeps a table under its parent, minimizing zigzag and edge length.
        // Siblings that share a parent all get the same preference (it's the
        // parent's x), so on its own this can't separate a busy hub's many
        // direct children — cluster same-row tables that are *also* directly
        // connected to each other (e.g. two children of the same hub that
        // reference one another) so they land adjacent instead of at
        // opposite ends of the row, which is what forces a long detour arc.
        const rowSet=new Set(row);
        const pref=t=>{
          const ns=[...adj.get(t)].filter(n=>xc.has(n));
          return ns.length ? ns.reduce((s,n)=>s+xc.get(n),0)/ns.length : 0;
        };
        const seenRow=new Set(), clusters=[];
        row.slice().sort((a,b)=>pref(a)-pref(b)).forEach(start=>{
          if(seenRow.has(start)) return;
          const members=new Set(), stack=[start];
          while(stack.length){
            const t=stack.pop();
            if(members.has(t)) continue;
            members.add(t);
            [...adj.get(t)].filter(n=>rowSet.has(n)&&!members.has(n)).forEach(n=>stack.push(n));
          }
          // a same-row "hub" (e.g. two children of the parent that also
          // reference each other) needs to sit *between* its row-siblings,
          // not at one end — plain discovery order only guarantees adjacency
          // on one side. Sort by in-cluster degree and place highest first,
          // then alternate left/right so each subsequent (lower-degree) node
          // lands next to what's already placed.
          const list=[...members];
          const inDeg=t=>[...adj.get(t)].filter(n=>members.has(n)).length;
          list.sort((a,b)=>(inDeg(b)-inDeg(a))||(pref(a)-pref(b)));
          const seq=[list[0]];
          for(let i=1;i<list.length;i++) (i%2) ? seq.push(list[i]) : seq.unshift(list[i]);
          seq.forEach(t=>seenRow.add(t));
          clusters.push(seq);
        });
        clusters.sort((a,b)=>{
          const pa=a.reduce((s,t)=>s+pref(t),0)/a.length;
          const pb=b.reduce((s,t)=>s+pref(t),0)/b.length;
          return pa-pb;
        });
        row=clusters.flat();
      } else {
        row=row.slice().sort();
      }

      // L follow-up (2026-07-19, Opus diagnosis + Fable design review): the
      // up/below alternation below (subRows[i%2], right after the wrap) has
      // no notion of a depth-1 node's OWN depth-2+ children — a leaf depth-1
      // node (nothing hangs off it) costs nothing if flipped to the "up"
      // band, but a depth-1 node that IS a parent gets stranded far from its
      // children, which still flow downward in the normal depth>=2 pass
      // further below regardless of which band their parent landed in
      // (e.g. demo: order_coupons flipped up, its only child coupons still
      // placed down — a ~700px gap with nothing forcing them apart on
      // purpose). Stable-partition depth-1's row so every node with a
      // depth-2+ neighbor sorts before every childless one, right before the
      // wrap decides who lands in which sub-row — the cluster ordering above
      // is preserved *within* each of the two groups (stable sort), only
      // their relative order to each other changes (this reorders the
      // single-row case too, harmlessly, since a lone row's own left-to-
      // right order barely matters; only the >=2-sub-row case is what this
      // fix is actually for). When the row DOES wrap, parents and leaves
      // usually land in different sub-rows (different y, so no x collision
      // between them) — "usually" because the wrap still splits by raw
      // count (ceil(n/chunks)), not at the parent/leaf boundary, so a
      // leftover leaf can share the parents' sub-row; that's fine, nothing
      // here requires a clean split, only that no parent gets stranded in a
      // sub-row with zero parents in it. A true no-op when every depth-1
      // node is (or isn't) a parent already, since then the partition can't
      // change the order.
      if(d===1){
        const hasDeeperChild=t=>[...adj.get(t)].some(n=>(depMap.get(n)??-1)>d);
        row=[...row.filter(hasDeeperChild), ...row.filter(t=>!hasDeeperChild(t))];
      }

      // wrap into at most 2 physical sub-rows when this depth is too wide —
      // capped at 2 (not "however many fit at rowTargetW") because a hub
      // with many direct children is still only *one* level deep, and
      // wrapping it into 3+ stacked rows reads as a much taller/deeper tree
      // than the graph actually is. Split by item count (not a width
      // target) so the two halves come out roughly balanced.
      const naturalW=row.reduce((s,t)=>s+(nodeSize[t]||calcSize(t)).w+gapX,0)-gapX;
      // normally at most 2 sub-rows (3+ stacked rows read as a much deeper
      // tree than the graph actually is) — but a really big fan-out (20+
      // direct children) makes each half wider than any viewport can show
      // at readable zoom, so the cap grows just enough to keep each
      // physical sub-row under MAX_ROW_W
      const cap=Math.max(2, Math.ceil(naturalW/MAX_ROW_W));
      const chunks=Math.max(1, Math.min(cap, Math.ceil(naturalW/rowTargetW)));
      const subRows=[];
      if(chunks<=1){
        subRows.push(row);
      } else {
        const per=Math.ceil(row.length/chunks);
        for(let i=0;i<row.length;i+=per) subRows.push(row.slice(i,i+per));
      }

      if(d===1 && subRows.length>1){
        // the row directly under the hub overflowed into sub-rows —
        // alternate them below/above the hub instead of stacking them all
        // below the first. Depth 0 has nothing above it by construction,
        // so that is free space; stacking every sub-row below instead
        // forces every edge from the later sub-rows up to the hub to pass
        // behind/through the first sub-row's nodes to get there.
        let yUp=-(hubH/2+gapY);
        subRows.forEach((sr,i)=>{
          const rh=Math.max(...sr.map(t=>(nodeSize[t]||calcSize(t)).h));
          if(i%2===0){ placeRow(sr, y+rh/2, d); y+=rh+gapY; }
          else       { placeRow(sr, yUp-rh/2, d); yUp-=rh+gapY; }
        });
        return;
      }
      subRows.forEach(sr=>{
        const rh=Math.max(...sr.map(t=>(nodeSize[t]||calcSize(t)).h));
        placeRow(sr, y+rh/2, d);
        if(d===0) hubH=rh;
        y+=rh+gapY;
      });
    });

    reduceCrossings(comp, rows);
    closeRowGaps(comp, hub);

    let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity;
    comp.forEach(t=>{
      const p=nodePos[t], s=nodeSize[t]||calcSize(t);
      x0=Math.min(x0,p.x-s.w/2); y0=Math.min(y0,p.y-s.h/2);
      x1=Math.max(x1,p.x+s.w/2); y1=Math.max(y1,p.y+s.h/2);
    });
    return {comp, x0, y0, w:x1-x0, h:y1-y0};
  }

  // The rows above are ordered one at a time, each only looking back at the rows
  // before it. Improve on that by swapping tables of the same depth while that
  // makes lines cross less or run shorter (straight lines between centers — the
  // routed lines aren't known yet, but follow the same shape).
  function reduceCrossings(comp, rows){
    // positions and edges live in flat arrays here: cost() below is the hot spot
    const id=new Map(comp.map((t,i)=>[t,i])), incident=comp.map(()=>[]), from=[], to=[];
    comp.slice().sort().forEach(a=>[...adj.get(a)].sort().forEach(b=>{
      if(a>=b) return;
      incident[id.get(a)].push(from.length); incident[id.get(b)].push(from.length);
      from.push(id.get(a)); to.push(id.get(b));
    }));
    const X=new Float64Array(comp.length), Y=new Float64Array(comp.length);
    const load=()=>comp.forEach((t,i)=>{ X[i]=nodePos[t].x; Y[i]=nodePos[t].y; });
    load();
    const M=from.length, ownRun=new Int32Array(M);
    let ownStamp=0;
    const byDepth=new Map();
    rows.forEach(r=>r.ts.forEach((t,i)=>{
      if(!byDepth.has(r.d)) byDepth.set(r.d,[]);
      byDepth.get(r.d).push({r,i});
    }));
    let work=ORDER_WORK;
    const cost=(ta,tb)=>{ // of every edge touching either table, against all edges
      ownStamp++;
      const own=[];
      for(const list of [incident[id.get(ta)], incident[id.get(tb)]]) for(const i of list)
        if(ownRun[i]!==ownStamp){ ownRun[i]=ownStamp; own.push(i); }
      let c=0;
      for(const i of own){
        const s=from[i], t=to[i], px=X[s], py=Y[s], qx=X[t], qy=Y[t], dx=qx-px, dy=qy-py;
        c+=Math.hypot(dx, dy);
        const x0=Math.min(px,qx), x1=Math.max(px,qx), y0=Math.min(py,qy), y1=Math.max(py,qy);
        for(let j=0;j<M;j++){
          if(j<=i && ownRun[j]===ownStamp) continue; // that pair is counted once
          const k=from[j], l=to[j]; if(k===s||k===t||l===s||l===t) continue;
          const ux=X[k], uy=Y[k], vx=X[l], vy=Y[l];
          if((ux<x0&&vx<x0)||(ux>x1&&vx>x1)||(uy<y0&&vy<y0)||(uy>y1&&vy>y1)) continue;
          if((dx*(uy-py)-dy*(ux-px))*(dx*(vy-py)-dy*(vx-px))<0
            && ((vx-ux)*(py-uy)-(vy-uy)*(px-ux))*((vx-ux)*(qy-uy)-(vy-uy)*(qx-ux))<0) c+=ORDER_CROSS;
        }
      }
      work-=own.length*M;
      return c;
    };
    const swap=(m,n)=>{
      const a=m.r.ts[m.i], b=n.r.ts[n.i], p=nodePos[a];
      m.r.ts[m.i]=b; n.r.ts[n.i]=a;
      nodePos[a]=nodePos[b]; nodePos[b]=p;
      for(const t of [a,b]){ const i=id.get(t); X[i]=nodePos[t].x; Y[i]=nodePos[t].y; }
    };
    for(let pass=0; pass<ORDER_PASSES && work>0; pass++){
      let better=false;
      for(const slots of byDepth.values()){
        for(let i=0;i<slots.length && work>0;i++) for(let j=i+1;j<slots.length && work>0;j++){
          const a=slots[i].r.ts[slots[i].i], b=slots[j].r.ts[slots[j].i], was=cost(a,b);
          swap(slots[i],slots[j]);
          if(cost(a,b)<was-1) better=true; else swap(slots[i],slots[j]);
        }
      }
      // tables differ in width: re-space each row, keeping it centered where it was
      rows.forEach(r=>{
        const w=t=>(nodeSize[t]||calcSize(t)).w;
        const mid=r.ts.reduce((s,t)=>s+nodePos[t].x,0)/r.ts.length;
        let x=mid-(r.ts.reduce((s,t)=>s+w(t)+gapX,0)-gapX)/2;
        r.ts.forEach(t=>{ nodePos[t]={x:x+w(t)/2, y:nodePos[t].y}; x+=w(t)+gapX; });
      });
      load();
      if(!better) break;
    }
    // rows follow their neighbors sideways and can drift apart; pull each one
    // back inside the span of the widest, so none of them adds width
    const span=r=>{
      const w=t=>(nodeSize[t]||calcSize(t)).w, a=r.ts[0], b=r.ts[r.ts.length-1];
      return [nodePos[a].x-w(a)/2, nodePos[b].x+w(b)/2];
    };
    const [lo,hi]=rows.map(span).reduce((m,x)=>x[1]-x[0]>m[1]-m[0] ? x : m);
    rows.forEach(r=>{
      const [a,b]=span(r), dx=a<lo ? lo-a : b>hi ? hi-b : 0;
      if(dx) r.ts.forEach(t=>{ nodePos[t]={x:nodePos[t].x+dx, y:nodePos[t].y}; });
    });
  }

  // A row is as tall as its tallest table, which leaves a hole over/under every
  // shorter one. Slide each table toward the hub until it is gapY away from
  // whatever is in its own column; x never changes, and nothing passes the hub's
  // edge, so the first row still starts below (or ends above) it.
  function closeRowGaps(comp, hub){
    const h=t=>(nodeSize[t]||calcSize(t)).h, w=t=>(nodeSize[t]||calcSize(t)).w;
    const hy=nodePos[hub].y, edge=h(hub)/2+gapY;
    [1,-1].forEach(dir=>{ // 1: below the hub, -1: above it
      const near=t=>(nodePos[t].y-hy)*dir-h(t)/2; // near edge's distance from the hub's center
      const placed=[];
      comp.filter(t=>t!==hub && (nodePos[t].y-hy)*dir>0)
        .map(t=>[near(t),t]).sort((a,b)=>a[0]-b[0]||a[1].localeCompare(b[1]))
        .forEach(([,t])=>{
          let at=edge;
          placed.forEach(o=>{
            if(Math.abs(nodePos[t].x-nodePos[o].x)<(w(t)+w(o))/2+gapX-1) at=Math.max(at, near(o)+h(o)+gapY);
          });
          nodePos[t].y=hy+dir*(at+h(t)/2);
          placed.push(t);
        });
    });
  }

  // Horizontal overview placement: hub near the component center, depth-1
  // branches partitioned left/right by subtree load, deeper tables progress
  // outward on X within their branch root's side. Real node widths/heights
  // stay on their native axes (never an X/Y swap of the Vertical engine).
  //
  // Branch ownership: BFS tree from the hub; each depth-2+ table is owned by
  // the unique depth-1 ancestor on that tree. When BFS discovers a node from
  // several same-depth neighbors, the first parent in alphabetical frontier
  // expansion order wins (neighbors of each frontier node are sorted).
  // Cross-branch and cycle edges never reassign ownership.
  //
  // Side partition: largest load first → lighter side. On equal load, prefer
  // dependency branches left / dependents right; neutral or still tied →
  // left. Equal-load same-role fans therefore alternate ~3/3 after the first
  // role-biased pick (subsequent assignments follow the lighter side).
  function layoutComponentHorizontal(comp){
    const hub=(preferredHub && comp.includes(preferredHub)) ? preferredHub
      : comp.slice().sort((a,b)=>(adj.get(b).size-adj.get(a).size)||a.localeCompare(b))[0];
    const depMap=new Map([[hub,0]]);
    const treeParent=new Map();
    let frontier=[hub];
    while(frontier.length){
      const next=[];
      frontier.slice().sort().forEach(name=>{
        [...adj.get(name)].sort().forEach(n=>{
          if(depMap.has(n)) return;
          depMap.set(n, depMap.get(name)+1);
          treeParent.set(n, name);
          next.push(n);
        });
      });
      frontier=next;
    }
    if(hub===preferredHub) depMap.forEach((d,t)=>{ ringDepth[t]=d; });

    function branchOwner(t){
      if(t===hub) return null;
      let cur=t;
      while(treeParent.has(cur) && (depMap.get(cur)||0)>1) cur=treeParent.get(cur);
      return cur;
    }

    const d1=[...depMap.entries()].filter(([,d])=>d===1).map(([t])=>t).sort();
    const branchMembers=new Map(d1.map(r=>[r,[r]]));
    depMap.forEach((d,t)=>{
      if(d<=1) return;
      const own=branchOwner(t);
      if(own && branchMembers.has(own)) branchMembers.get(own).push(t);
    });

    function branchLoad(root){
      let load=0;
      (branchMembers.get(root)||[root]).forEach(t=>{
        const s=nodeSize[t]||calcSize(t);
        const d=depMap.get(t)||1;
        // area + perimeter + depth — whole subtree, not just the depth-1 node
        load += s.w*s.h + (s.w+s.h)*20 + d*80 + 500;
      });
      return load;
    }

    // hub depends on root → root is a dependency (prefer left);
    // root depends on hub → root is a dependent (prefer right)
    function branchRole(root){
      let preferLeft=false, preferRight=false;
      (DATA.tables[hub]?.associations||[]).forEach(a=>{
        if(a.polymorphic||a.target!==root) return;
        if(a.type==='belongs_to') preferLeft=true;
        if(a.type==='has_many'||a.type==='has_one') preferRight=true;
      });
      (DATA.tables[root]?.associations||[]).forEach(a=>{
        if(a.polymorphic||a.target!==hub) return;
        if(a.type==='belongs_to') preferRight=true;
        if(a.type==='has_many'||a.type==='has_one') preferLeft=true;
      });
      if(preferLeft && !preferRight) return 'dep';
      if(preferRight && !preferLeft) return 'dependent';
      return 'neutral';
    }

    const left=[], right=[];
    let leftLoad=0, rightLoad=0;
    d1.slice().sort((a,b)=>{
      const la=branchLoad(a), lb=branchLoad(b);
      return (lb-la) || a.localeCompare(b);
    }).forEach(root=>{
      const L=branchLoad(root);
      const role=branchRole(root);
      if(leftLoad<rightLoad){ left.push(root); leftLoad+=L; }
      else if(rightLoad<leftLoad){ right.push(root); rightLoad+=L; }
      else if(role==='dependent'){ right.push(root); rightLoad+=L; }
      else { left.push(root); leftLoad+=L; } // dep, neutral, or still tied → left
    });

    const hubS=nodeSize[hub]||calcSize(hub);
    nodePos[hub]={x:0, y:0};

    // One side of the hub for a given height limit: a branch column taller than
    // `maxH` splits into several, and branches that don't fit under one another
    // start a new stack further out.
    const h=t=>(nodeSize[t]||calcSize(t)).h, w=t=>(nodeSize[t]||calcSize(t)).w;
    const stackH=hs=>hs.reduce((s,x)=>s+x+gapY,0)-gapY;
    function split(items, height, maxH){ // greedy, order-preserving
      const out=[];
      let cur=null, used=0;
      items.forEach(it=>{
        if(!cur || used+gapY+height(it)>maxH){ out.push(cur=[]); used=-gapY; }
        cur.push(it); used+=gapY+height(it);
      });
      return out;
    }
    function planSide(roots, maxH){
      const branches=roots.slice().sort((a,b)=>a.localeCompare(b)).map(root=>{
        const byD={};
        (branchMembers.get(root)||[root]).forEach(t=>{ const d=depMap.get(t); (byD[d]=byD[d]||[]).push(t); });
        const cols=Object.keys(byD).map(Number).sort((a,b)=>a-b)
          .flatMap(d=>split(byD[d].slice().sort(), h, maxH))
          .map(nodes=>({nodes, h:stackH(nodes.map(h)), w:Math.max(...nodes.map(w))}));
        return {cols, h:Math.max(...cols.map(c=>c.h)), w:cols.reduce((s,c)=>s+c.w+gapX,0)-gapX};
      });
      const stacks=split(branches, b=>b.h, maxH)
        .map(bs=>({branches:bs, h:stackH(bs.map(b=>b.h)), w:Math.max(...bs.map(b=>b.w))}));
      return {stacks, h:Math.max(0,...stacks.map(s=>s.h)),
              w:stacks.reduce((s,x,i)=>s+x.w+(i?gap:gapX),0)};
    }
    // Pick the height limit whose overall shape fits the viewport best. One stack
    // per side reads best, so wrapping has to earn its place.
    const planBoth=maxH=>{
      const L=planSide(left,maxH), R=planSide(right,maxH);
      return {L, R, size:Math.max((L.w+hubS.w+R.w)/viewAspect(), L.h, R.h, hubS.h)};
    };
    let plan=planBoth(Infinity);
    const fullH=Math.max(plan.L.h, plan.R.h), oneStack=plan.size;
    for(let k=2; k<=HORIZONTAL_MAX_STACKS; k++){
      const p=planBoth(fullH/k);
      if(p.size<oneStack*HORIZONTAL_WRAP_GAIN && p.size<plan.size) plan=p;
    }
    function placeSide(side, sign){
      let xStack=sign*(hubS.w/2+gapX);
      side.stacks.forEach(st=>{
        let top=-st.h/2;
        st.branches.forEach(b=>{
          let xEdge=xStack;
          b.cols.forEach(col=>{
            let y=top+(b.h-col.h)/2;
            col.nodes.forEach(t=>{
              nodePos[t]={x:xEdge+sign*col.w/2, y:y+h(t)/2};
              y+=h(t)+gapY;
            });
            xEdge+=sign*(col.w+gapX);
          });
          top+=b.h+gapY;
        });
        xStack+=sign*(st.w+gap); // wider than gapX: lines to the outer stacks run here
      });
    }

    placeSide(plan.L, -1);
    placeSide(plan.R, 1);

    let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity;
    comp.forEach(t=>{
      const p=nodePos[t], s=nodeSize[t]||calcSize(t);
      x0=Math.min(x0,p.x-s.w/2); y0=Math.min(y0,p.y-s.h/2);
      x1=Math.max(x1,p.x+s.w/2); y1=Math.max(y1,p.y+s.h/2);
    });
    return {comp, x0, y0, w:x1-x0, h:y1-y0};
  }

  // isolated tables (no relation to anything, or to each other): shelf-
  // packed into columns beside the connected components rather than one
  // unbounded vertical stack — a handful stay in a single column exactly
  // like before, but once that column would grow noticeably taller than
  // the connected components beside it, wrap into another column instead.
  // Vertically centered on the components' bounding box, not top-aligned to
  // it: the hub of a component isn't necessarily near its own top edge
  // (e.g. a hub with children below it but none above), so anchoring at the
  // raw top edge could park the column beside whichever child happened to
  // end up topmost, reading as "floating near a random table" instead of
  // "beside the group."
  function placeSingles(){
    if(!singles.length) return;
    let ix0=Infinity, iy0=Infinity, ix1=-Infinity, iy1=-Infinity;
    comps.forEach(comp=>comp.forEach(t=>{
      const p=nodePos[t], s=nodeSize[t]||calcSize(t);
      ix0=Math.min(ix0,p.x-s.w/2); iy0=Math.min(iy0,p.y-s.h/2);
      ix1=Math.max(ix1,p.x+s.w/2); iy1=Math.max(iy1,p.y+s.h/2);
    }));
    if(!isFinite(ix1)){ ix1=0; iy0=0; iy1=0; } // every table is isolated
    const ordered=singles.slice().sort();
    const sizes=ordered.map(t=>nodeSize[t]||calcSize(t));
    const compH=comps.length ? (iy1-iy0) : 0;
    // no connected components at all: derive a column-height target from
    // total isolated area and the viewport aspect (the same area->width
    // idea the component shelf-pack above uses), instead of the components'
    // (nonexistent) height
    const singleArea=sizes.reduce((s,z)=>s+(z.w+gapX)*(z.h+gapY),0);
    const targetColH=compH>240 ? compH : Math.max(240, Math.sqrt(singleArea/viewAspect()));
    const cols=[];
    { let cur=[], h=0;
      ordered.forEach((t,i)=>{
        const z=sizes[i];
        if(cur.length && h+z.h>targetColH){ cols.push(cur); cur=[]; h=0; }
        cur.push(t); h+=z.h+gapY;
      });
      if(cur.length) cols.push(cur);
    }
    let sx=ix1+gap;
    cols.forEach(col=>{
      const colSizes=col.map(t=>nodeSize[t]||calcSize(t));
      const colW=Math.max(...colSizes.map(z=>z.w));
      const colH=colSizes.reduce((s,z)=>s+z.h+gapY,0)-gapY;
      let sy=comps.length ? (iy0+iy1)/2-colH/2 : -colH/2;
      col.forEach((t,i)=>{
        const z=colSizes[i];
        nodePos[t]={x:sx+z.w/2, y:sy+z.h/2};
        sy+=z.h+gapY;
      });
      sx+=colW+gapX;
    });
  }

  // Lay the whole diagram out once under a given row-width policy + engine
  // and score the result — mutates the live nodePos/nodeSize as it goes
  // (layoutComponent always writes fresh positions for every table in
  // `tables`, never reads stale ones, so passes don't contaminate each
  // other) but returns a snapshot rather than leaving its result committed;
  // only the winning candidate's snapshot is written back by the caller.
  // `horizontal=true` selects layoutComponentHorizontal; false = Vertical.
  function runPass(policy, horizontal){
    widthPolicy=policy;
    _runPassIsHorizontal=!!horizontal;
    // shelf-pack component boxes (largest first) toward the viewport shape
    const boxes=comps.map(c=> horizontal ? layoutComponentHorizontal(c) : layoutComponent(c));
    const area=boxes.reduce((s,b)=>s+(b.w+gap)*(b.h+gap),0);
    const targetW=Math.max(900, Math.sqrt(area*viewAspect()));
    boxes.sort((a,b)=>b.w*b.h-a.w*a.h);
    let cx=0, cy=0, rowH=0;
    boxes.forEach(b=>{
      if(cx>0 && cx+b.w>targetW){ cx=0; cy+=rowH+gap; rowH=0; }
      b.comp.forEach(t=>{
        const p=nodePos[t];
        nodePos[t]={x:cx+(p.x-b.x0), y:cy+(p.y-b.y0)};
      });
      cx+=b.w+gap; rowH=Math.max(rowH,b.h);
    });
    placeSingles();
    resolveGroupObstacles(tables); // V3: keep group frames clear of other tables; no-op when groups are hidden
    if(GROUPS.length && showGroups && anyNodeOverlap(tables)){
      // if that push left a table overlapping another one, try a bounded
      // deterministic correction before scoring — see resolveResidualOverlaps.
      // That correction never moves a group member, so it can (rarely) push
      // a non-member back into a frame resolveGroupObstacles just cleared it
      // from — checked below via anyNonMemberInGroupFrame, not re-corrected
      // here (ping-ponging the two passes against each other is exactly the
      // unbounded loop this whole design avoids). If node overlap is STILL
      // present after the bounded correction (a multi-way conflict 3 passes
      // couldn't untangle), evacuate to guarantee it's gone — node-on-node
      // overlap is a harder requirement than "not stuck inside a frame".
      resolveResidualOverlaps(tables);
      if(anyNodeOverlap(tables)) evacuateOverlappingTables(tables);
    }
    // score AFTER obstacle resolution (and any residual correction) —
    // scoring the pre-obstacle layout would let obstacle-pushed nodes
    // silently make the "winning" candidate worse. Folds in BOTH node-node
    // overlap and non-member-in-frame intrusion (Sol review: the earlier
    // version only re-checked node overlap post-correction) so a candidate
    // where the correction pass reintroduced a frame intrusion still ranks
    // below a fully-clean one, giving the OTHER bounded candidates a chance
    // to win instead.
    const overlap = (GROUPS.length && showGroups)
      ? (anyNodeOverlap(tables) || anyNonMemberInGroupFrame(tables))
      : false;
    const bbox = layoutBBoxOf(tables);
    const fitScale = fitScaleFor(bbox, svg.getBoundingClientRect(), tables.length);
    const edgeLen = totalAdjEdgeLength(adj);
    const snap={}; tables.forEach(t=>{ snap[t]={...nodePos[t]}; });
    _runPassIsHorizontal=false;
    return {
      snap, fitScale, overlap, edgeLen,
      orientation: horizontal ? 'horizontal' : 'vertical',
    };
  }

  // Candidate set (bounded, never open-ended):
  //   Vertical explicit / focus: adaptive row-width policies when requested
  //   Horizontal explicit: one Horizontal pass
  //   Auto: Vertical policies first, then one Horizontal — Vertical-first
  //         order also makes the all-overlap fallback safe
  let candidates;
  try{
    if(orientMode==='horizontal'){
      candidates=[runPass(1, true)];
    } else if(orientMode==='auto'){
      const vPolicies=adaptive ? [1, 1.6, 'max'] : [1];
      candidates=vPolicies.map(p=>runPass(p, false));
      candidates.push(runPass(1, true));
    } else {
      const vPolicies=adaptive ? [1, 1.6, 'max'] : [1];
      candidates=vPolicies.map(p=>runPass(p, false));
    }
  } finally {
    _runPassIsHorizontal=false;
  }
  const best=pickBestLayoutCandidate(candidates);
  lastLayoutEngine=best.orientation||'vertical';
  tables.forEach(t=>{ nodePos[t]=best.snap[t]; });
}

// viewport aspect ratio (w/h), clamped — wide screens spread layouts sideways
function viewAspect(){
  const R = svg.getBoundingClientRect();
  if (!R.width || !R.height) return 1.6;
  return Math.max(1, Math.min(2.4, R.width / R.height));
}

function layoutAll(tables, edges) {
  tables.forEach(n => { nodeSize[n] = calcSize(n); });
  const newTables = tables.filter(t => !nodePos[t]);
  if (newTables.length === 0) return;

  if (newTables.length === tables.length) {
    // same rectangle-native shelf-packed layout as the overview (BFS depth
    // rows + barycenter crossing reduction) — a circular hub-spoke ring
    // wastes the four corners of a rectangular viewport, which used to
    // make the "focused" view noticeably more zoomed-out than the plain
    // overview of the same tables, exactly backwards from the point of
    // focusing. Passing focusedTable as the preferred hub keeps it front
    // and center the way a dedicated hub-spoke layout did.
    gridLayout(tables, focusedTable);
    return;
  }

  // incremental additions (checkbox re-check, auto-expand pulling in new
  // tables, etc.): new tables land near the already-placed neighbors that
  // pulled them in, instead of a disconnected row appended far below the
  // whole diagram. Tables that share the same anchor (e.g. several direct
  // children of one hub, all arriving together via auto-expand) are grouped
  // and packed as a single row below that anchor — placing each one via an
  // independent nearest-free-slot search instead scatters same-depth
  // siblings across several rows purely by search order, which reads as a
  // much deeper tree than the graph actually is. Isolated additions (no
  // already-placed neighbor at all) fall back to the old append-below row.
  let bx0=Infinity, by0=Infinity, bx1=-Infinity, by1=-Infinity;
  tables.forEach(t => {
    const p=nodePos[t]; if(!p) return;
    const s=nodeSize[t]||{w:160,h:100};
    bx0=Math.min(bx0, p.x-s.w/2); by0=Math.min(by0, p.y-s.h/2);
    bx1=Math.max(bx1, p.x+s.w/2); by1=Math.max(by1, p.y+s.h/2);
  });
  if(!isFinite(bx0)){ gridLayout(tables); return; }
  const overlapsPlaced=(x,y,s)=>{
    for(const t of tables){
      const p=nodePos[t]; if(!p) continue;
      const os=nodeSize[t]||{w:160,h:100};
      if(Math.abs(x-p.x)<(s.w+os.w)/2+20 && Math.abs(y-p.y)<(s.h+os.h)/2+20) return true;
    }
    return false;
  };

  const groups=new Map(); // anchor bucket key -> {ax,ay,members[]} | {isolated,members:[t]}
  const anchorX=new Map(); // new table -> its group's anchor x (pre-placement estimate)
  newTables.forEach(t=>{
    const neighborPos=edges
      .filter(e=>e.source===t||e.target===t)
      .map(e=>e.source===t?e.target:e.source)
      .filter(n=>nodePos[n]&&!newTables.includes(n))
      .map(n=>nodePos[n]);
    if(!neighborPos.length){ groups.set('iso:'+t, {isolated:true, members:[t]}); return; }
    const ax=neighborPos.reduce((s,p)=>s+p.x,0)/neighborPos.length;
    const ay=neighborPos.reduce((s,p)=>s+p.y,0)/neighborPos.length;
    anchorX.set(t, ax);
    const key=Math.round(ax/60)+','+Math.round(ay/60); // nearby anchors share a group
    if(!groups.has(key)) groups.set(key, {ax, ay, members:[]});
    groups.get(key).members.push(t);
  });

  // Isolated additions (no already-placed neighbor at all) stack in a
  // single column along the right edge, top to bottom — appending them as
  // more rows below (the old behavior) meant every unrelated table
  // checked in made the whole diagram grow taller, which compounds fast
  // since the diagram already tends to grow vertically from BFS-depth
  // rows. If an isolated column already exists (from an earlier checkbox
  // pass), continue stacking below its last member at the *same* x —
  // recomputing the anchor from the whole diagram's right edge every time
  // would push each new addition further right than the last, since the
  // previous isolated table is now itself part of "the whole diagram".
  const tset=new Set(tables), edgedTables=new Set();
  edges.forEach(e=>{
    if(tset.has(e.source)&&tset.has(e.target)&&e.source!==e.target){
      edgedTables.add(e.source); edgedTables.add(e.target);
    }
  });
  const placedIsolated=tables.filter(t=>nodePos[t]&&!newTables.includes(t)&&!edgedTables.has(t));
  let ix, iy;
  if(placedIsolated.length){
    // group into columns by shared left edge (rounded) — every member of a
    // column was placed at that column's own `ix` (its left edge, reused
    // verbatim for each addition below), so items sharing a column always
    // share it exactly; a wrap (below) always starts its column at a NEW
    // left edge, so left-edge equality reliably identifies "same column."
    const cols=new Map();
    placedIsolated.forEach(t=>{
      const p=nodePos[t], s=nodeSize[t]||calcSize(t);
      const left=Math.round(p.x-s.w/2);
      if(!cols.has(left)) cols.set(left, []);
      cols.get(left).push(t);
    });
    const lastLeft=Math.max(...cols.keys());
    const lastCol=cols.get(lastLeft);
    let allx1=-Infinity, ally0=Infinity, lcy0=Infinity, lcy1=-Infinity;
    placedIsolated.forEach(t=>{
      const p=nodePos[t], s=nodeSize[t]||calcSize(t);
      allx1=Math.max(allx1, p.x+s.w/2); ally0=Math.min(ally0, p.y-s.h/2);
    });
    lastCol.forEach(t=>{
      const p=nodePos[t], s=nodeSize[t]||calcSize(t);
      lcy0=Math.min(lcy0, p.y-s.h/2); lcy1=Math.max(lcy1, p.y+s.h/2);
    });
    // bounded wrap: once the CURRENT (rightmost) column has grown well past
    // the rest of the diagram's height, start a fresh column to its right
    // instead of continuing to stack straight down — existing nodes are
    // never moved (Auto-tidy OFF's incremental path must leave prior
    // placements alone), this only changes where the *next* addition lands.
    // Measured against just the last column's own height, not the combined
    // bbox of every column ever created — once any one column crosses the
    // threshold that combined bbox never shrinks back down, which would
    // make every subsequent single addition start yet another new column
    // instead of continuing to fill whichever column is current. Measured
    // against the CONNECTED (edged) tables' own bbox for the threshold
    // itself, not the whole display set's — the whole set always includes
    // the isolated columns, which would make it impossible for a column to
    // ever out-grow "the rest of the diagram".
    let ecy0=Infinity, ecy1=-Infinity;
    tables.forEach(t=>{
      if(!edgedTables.has(t)) return;
      const p=nodePos[t]; if(!p) return;
      const s=nodeSize[t]||calcSize(t);
      ecy0=Math.min(ecy0, p.y-s.h/2); ecy1=Math.max(ecy1, p.y+s.h/2);
    });
    const diagramH=isFinite(ecy0) ? Math.max(ecy1-ecy0, 240) : 240;
    if(lcy1-lcy0 > diagramH*1.5){ ix=allx1+40; iy=ally0; }
    else { ix=lastLeft; iy=lcy1+40; }
  } else {
    // starting a fresh column: center this pass's isolated additions on
    // the rest of the diagram's vertical midpoint (not its top edge) —
    // see the matching comment in gridLayout's singles placement for why
    ix=bx1+110;
    const isolatedThisPass=[...groups.values()].filter(g=>g.isolated).map(g=>g.members[0]);
    const totalH=isolatedThisPass.reduce((s,t)=>s+(nodeSize[t]||calcSize(t)).h+40,0)-40;
    iy=(by0+by1)/2-totalH/2;
  }
  groups.forEach(g=>{
    if(g.isolated){
      const t=g.members[0], s=nodeSize[t]||calcSize(t);
      nodePos[t]={x:ix+s.w/2, y:iy+s.h/2};
      iy+=s.h+40;
      return;
    }
    // pack this group as one centered row below its shared anchor; when that
    // spot is taken, scan sideways within the same row band first, then the
    // bands further down — not straight down only. A pure vertical descent
    // stacks *repeated* additions (several rounds of checkbox clicks, each
    // its own 1-table pass anchored near the same hub) into a single 1-wide
    // column: every new table lands below the previous one, and after a few
    // rounds the diagram is a tall snake full of long detour edges.
    // order the row by where each member's connections sit — already-placed
    // tables by real position, still-unplaced new tables by their group's
    // anchor — so tables that reference each other land adjacent instead of
    // at opposite ends of the band (which forces a detour arc under
    // everything in between)
    if(g.members.length>1){
      const prefX=t=>{
        const xs=[];
        edges.forEach(e=>{
          if(e.source!==t&&e.target!==t) return;
          const n=e.source===t?e.target:e.source;
          if(nodePos[n]) xs.push(nodePos[n].x);
          else if(anchorX.has(n)) xs.push(anchorX.get(n));
        });
        return xs.length?xs.reduce((a,b)=>a+b,0)/xs.length:g.ax;
      };
      g.members.sort((a,b)=>(prefX(a)-prefX(b))||a.localeCompare(b));
    }
    // a huge group (e.g. auto-expand toggled on next to a 15-child hub)
    // would make one unreadably wide row — break it at MAX_ROW_W; the
    // pref-sorted order keeps each chunk internally coherent, and chunks
    // placed later collide with earlier ones, landing on the next band
    const bands=[];
    { let cur=[], w=0;
      g.members.forEach(t=>{
        const s=nodeSize[t]||calcSize(t);
        if(cur.length && w+s.w>MAX_ROW_W){ bands.push(cur); cur=[]; w=0; }
        cur.push(t); w+=s.w+40;
      });
      if(cur.length) bands.push(cur);
    }
    bands.forEach(members=>{
      const rw=members.reduce((s,t)=>s+(nodeSize[t]||calcSize(t)).w+40,0)-40;
      const rh=Math.max(...members.map(t=>(nodeSize[t]||calcSize(t)).h));
      const fits=(ax,ry)=>{
        let x=ax-rw/2;
        for(const t of members){
          const s=nodeSize[t]||calcSize(t);
          if(overlapsPlaced(x+s.w/2, ry, s)) return false;
          x+=s.w+40;
        }
        return true;
      };
      let ax=g.ax, ry=g.ay+rh/2+110, found=false;
      // multi-band (oversized) groups always stack below the anchor —
      // scanning sideways would lay the bands out end to end, recreating
      // exactly the over-wide row the banding is meant to prevent
      const offs=bands.length>1?[0]:[0,1,-1,2,-2];
      for(let level=0; level<12 && !found; level++){
        const y=g.ay+rh/2+110+level*(rh+40);
        for(const m of offs){               // nearest horizontal slot wins
          if(fits(g.ax+m*(rw+40), y)){ ax=g.ax+m*(rw+40); ry=y; found=true; break; }
        }
      }
      if(!found){ // extremely crowded: old straight-down descent as a backstop
        ax=g.ax; ry=g.ay+rh/2+110;
        for(let tries=0; tries<30 && !fits(ax,ry); tries++) ry+=rh+40;
      }
      let x=ax-rw/2;
      members.forEach(t=>{
        const s=nodeSize[t]||calcSize(t);
        nodePos[t]={x:x+s.w/2, y:ry};
        x+=s.w+40;
      });
    });
  });
  resolveGroupObstacles(newTables); // V3: keep group frames clear of other tables
}

// ── Focus mode position management ────────────────────────────────────────
function enterFocusMode() {
  // Save full-view positions
  Object.keys(nodePos).forEach(k => { basePos[k] = {...nodePos[k]}; });
  Object.keys(nodePos).forEach(k => delete nodePos[k]);
  clearUndoStacks(); // undo history belongs to the overview's nodePos, not focus's
}
function switchFocusTable() {
  Object.keys(nodePos).forEach(k => delete nodePos[k]);
  Object.keys(ringDepth).forEach(k => delete ringDepth[k]);
  clearUndoStacks(); // new focus root -> different table set, unrelated history
}
function exitFocusMode() {
  Object.keys(nodePos).forEach(k => delete nodePos[k]);
  Object.keys(ringDepth).forEach(k => delete ringDepth[k]);
  Object.keys(basePos).forEach(k => { nodePos[k] = {...basePos[k]}; });
  clearUndoStacks(); // back to the overview's nodePos; focus-mode history doesn't apply
}

// Tables actually rendered by the last renderDiagram() call (kept current
// by renderDiagram() itself, so it stays right regardless of which caller
// triggered that render — see refreshView() below). Deliberately NOT
// derived from nodePos's keys: nodePos is a coordinate cache that outlives
// a table leaving the display set (so a manually-dragged table reappears
// where it was left, with Auto-tidy off) — using its keys as "was this
// already on screen" conflated "has a remembered position" with "was
// actually visible a moment ago", so a table that had been unchecked and
// was now being re-checked could be wrongly treated as not-newly-visible
// (it still had a stale leftover entry in nodePos from before), silently
// skipping the fit and leaving it wherever gridLayout happened to drop it
// — potentially off-screen, needing a manual scroll/pan to find.
let lastDisplayedTables = new Set();

// re-render; with auto-tidy on, the overview is re-packed first so the
// layout always tracks the current display set. `forceRelayout` is for
// callers that need a global re-layout even though the display set itself
// isn't changing (currently only turning Auto-tidy ON, which is documented
// to apply immediately) — every other caller relies on the setChanged/
// dimsInvalidated check below so a refreshView() that fires without the
// display set or any node's size actually changing (e.g. clicking "All"
// when everything is already shown) doesn't re-pack the whole overview for
// nothing.
function refreshView(forceFit, forceRelayout){
  const previouslyDisplayed = lastDisplayedTables;
  let relayoutedAll = false;
  if(!focusedTable && autoLayout){
    const ts=getDisplayTables();
    const setChanged = ts.length!==previouslyDisplayed.size || ts.some(t=>!previouslyDisplayed.has(t));
    // compares each table's CURRENT size (calcSize(t), reflecting whatever
    // colMode/nameMode/maxRows/per-table override is live right now)
    // against nodeSize[t] — still holding whatever was cached at the last
    // render, since layoutAll() only refreshes it for tables it actually
    // lays out. Checking nodePos-absence alone (as a proxy for "some caller
    // must have invalidated something") missed callers that only clear
    // nodeSize, e.g. a table's own per-table column-mode toggle.
    const dimsInvalidated = ts.some(t=>{
      if(!nodePos[t]) return true;
      const cur=calcSize(t), prev=nodeSize[t];
      return !prev || prev.w!==cur.w || prev.h!==cur.h;
    });
    if(forceRelayout || setChanged || dimsInvalidated){
      ts.forEach(t=>delete nodePos[t]);
      ts.forEach(n=>{ nodeSize[n]=calcSize(n); });
      if(ts.length){ gridLayout(ts, undefined, true); relayoutedAll=true; }
    }
  }
  renderDiagram(); // also refreshes lastDisplayedTables to the new current set
  // don't yank the viewport back to fit-all for a change that didn't
  // actually move it out of view — checking one more table in the list, or
  // any change with Auto-tidy off (existing positions are untouched, new
  // ones incrementally placed near their connections), usually leaves the
  // diagram right where the user was already looking. Entering/leaving
  // focus is a deliberate context switch, not an incidental display-set
  // tweak, so it always fits — otherwise the old viewport can happen to
  // already "contain" the new, smaller focused layout and never zoom in.
  //
  // Scoped to newly-visible tables only (not the full display set): once a
  // user has manually zoomed in past "everything fits," the full display
  // set's bbox essentially never fits the viewport by definition — so
  // checking the whole set meant *any* refreshView call (even unchecking
  // a table, which brings nothing new into view) silently zoomed back out
  // to fit-all on the very next interaction. A removal-only change must
  // never force a fit; Auto-tidy re-packing the *entire* display set always
  // does, since the new layout can land anywhere.
  //
  // Going from 0 displayed tables to 1+ always fits too, even though that
  // lone table is technically "newly visible" either way — called out
  // separately because it's the common "None, then check one table" path,
  // and it must never depend on isDisplayInView() guessing right about an
  // empty-viewport starting point.
  const currentDisplayed = getDisplayTables();
  const newlyVisible = currentDisplayed.filter(t => !previouslyDisplayed.has(t));
  const wasEmptyBefore = previouslyDisplayed.size===0 && currentDisplayed.length>0;
  if(forceFit || relayoutedAll || wasEmptyBefore || !isDisplayInView(newlyVisible))
    requestAnimationFrame(fitView);
}

// is the given set of tables' bounding box (already) inside the viewport,
// i.e. would fitView() actually bring anything new into what the user can
// see? Defaults to the full display set (used by callers other than
// refreshView, and by refreshView itself when nothing has changed yet).
function isDisplayInView(tables){
  tables = tables===undefined ? getDisplayTables() : tables;
  if(!tables.length) return true;
  const R=svg.getBoundingClientRect();
  if(!R.width||!R.height) return false;
  let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity;
  tables.forEach(name=>{
    const p=nodePos[name], s=nodeSize[name]||calcSize(name);
    if(!p) return;
    x0=Math.min(x0,p.x-s.w/2); y0=Math.min(y0,p.y-s.h/2);
    x1=Math.max(x1,p.x+s.w/2); y1=Math.max(y1,p.y+s.h/2);
  });
  if(!isFinite(x0)) return true;
  const sx0=x0*vs+vx, sy0=y0*vs+vy, sx1=x1*vs+vx, sy1=y1*vs+vy;
  return sx0>=-20 && sy0>=-20 && sx1<=R.width+20 && sy1<=R.height+20;
}

// ── fitView ────────────────────────────────────────────────────────────────
function fitView() {
  const tables = getDisplayTables();
  if (!tables.length) return;
  const R = svg.getBoundingClientRect();
  if (!R.width || !R.height) return;
  let x0=Infinity, y0=Infinity, x1=-Infinity, y1=-Infinity;
  tables.forEach(name => {
    const p=nodePos[name], s=nodeSize[name]||calcSize(name);
    if (!p) return;
    x0=Math.min(x0,p.x-s.w/2-30); y0=Math.min(y0,p.y-s.h/2-30);
    x1=Math.max(x1,p.x+s.w/2+30); y1=Math.max(y1,p.y+s.h/2+30);
  });
  if (!isFinite(x0)) return;
  const gW=x1-x0, gH=y1-y0;
  const top=DIFF ? document.getElementById('diff-bar').offsetHeight : 0; // it covers the canvas
  // so does the toolbar, which wraps to more rows on a narrow window
  const bottom=Math.min(document.getElementById('diagram-toolbar').offsetHeight+12, R.height*.3);
  // Allow more zoom for small focused views
  const maxZoom = tables.length<=3 ? 4.0 : tables.length<=8 ? 2.5 : tables.length<=20 ? 1.8 : 1.4;
  vs = Math.min(maxZoom, Math.min(R.width/gW, (R.height-top-bottom)/gH)) * 0.92;
  vx = (R.width  - gW*vs)/2 - x0*vs;
  vy = top + (R.height - top - bottom - gH*vs)/2 - y0*vs;
  setTransform();
}

function setTransform() {
  erMain.setAttribute('transform', `translate(${vx},${vy}) scale(${vs})`);
}
function svgPt(cx, cy) {
  const r=svg.getBoundingClientRect();
  return {x:(cx-r.left-vx)/vs, y:(cy-r.top-vy)/vs};
}

// ── Rendering ──────────────────────────────────────────────────────────────
function renderDiagram() {
  erMain.innerHTML='';
  const tables = getDisplayTables();
  const displaySet = new Set(tables); // passed into drawNode() so
    // overviewDisplayKind() doesn't recompute getDisplayTables() per node
  const edges  = getDisplayEdges(tables);
  layoutAll(tables, edges);
  // group-layer goes in first — it's the backmost layer (§5.2), so group
  // frames never sit on top of edges/nodes and never intercept clicks meant
  // for them (rect pointer-events:none, see CSS).
  const groupG=svgEl('g',{id:'group-layer'});
  const edgeG=svgEl('g',{id:'edge-layer'});
  const nodeG=svgEl('g',{id:'node-layer'});
  erMain.appendChild(groupG);
  erMain.appendChild(edgeG);
  erMain.appendChild(nodeG);
  edgeObstacles=tables;
  drawAllEdges(edgeG, edges);
  tables.forEach(n => drawNode(nodeG, n, displaySet));
  // group frames are computed from nodePos/nodeSize, which layoutAll() and
  // drawNode() above just finalized for this render — draw after both.
  drawGroups(groupG, displaySet);
  updateEdgeHighlight();
  updateInfoBar(tables.length);
  const ce=document.getElementById('canvas-empty');
  ce.classList.toggle('visible', tables.length===0);
  if(tables.length===0){
    ce.innerHTML=T`No tables are displayed`+'<br>'+T`Check tables in the list on the left, or press "All"`
      +(hiddenTables.size?'<br>'+T`(${hiddenTables.size} table(s) banned with 🚫 stay hidden)`:'');
  }
  // keep this in sync regardless of which caller invoked renderDiagram()
  // directly (not every caller goes through refreshView()) — see its
  // declaration for why this must not be nodePos's keys instead.
  lastDisplayedTables = displaySet;
}

function updateInfoBar(shown) {
  const total = allTables().filter(t => !hiddenTables.has(t)).length;
  const el = document.getElementById('info-bar');
  const cnt = shown === total ? T`${total} tables` : T`${shown} / ${total} tables`;
  el.textContent = focusedTable ? T`Focused: ${focusedTable}`+' · '+cnt : cnt;
}

// ── Groups (groups Phase 1) — visual table grouping ─────────────────────────
// A group frame is a rounded rect drawn behind whichever of the group's
// members are CURRENTLY displayed, sized to their live nodePos/nodeSize —
// layered on top of whatever layout already placed the nodes. Full layout
// AFFINITY (gridLayout clustering a group's members near each other) is
// still out of scope (DESIGN_ROADMAP §P2's Phase 1 note) — that would mean
// threading group membership through the BFS depth/row assignment itself,
// a much larger and riskier change. What IS in scope (V3): a group's frame
// acts as an OBSTACLE for auto-layout, so an unrelated table an ordinary
// BFS/incremental placement would otherwise drop visually inside someone
// else's group frame gets nudged clear of it instead — see
// resolveGroupObstacles below, called from gridLayout and layoutAll's
// incremental placement path.
const GROUP_PAD = 16;
const GROUP_DEFAULT_COLOR = '#64748b'; // slate — used when a group has no configured color

// V3: obstacle avoidance for auto-layout (not full layout affinity — see
// the comment above). `placedTables` is whatever gridLayout/layoutAll just
// finished assigning fresh positions to; a table already sitting somewhere
// else (a previous auto-layout, or a manual drag) is never touched here —
// only the tables THIS pass just placed can be nudged. A no-op whenever
// there are no groups at all, so any group-less schema's layout stays
// exactly as it already was (byte-for-byte), which is the overwhelming
// majority of schemas/tests.
//
// Deliberately bounded, not a general collision solver: at most 3 passes,
// and each conflict is resolved by pushing the non-member table out of the
// frame with least travel (see leastTravelClearancePos). Vertical keeps
// down/right/left; overview Horizontal also allows up. A pushed table can
// in principle end up overlapping some other unrelated node; that residual
// risk is accepted the same way gridLayout's own placement heuristics already
// accept it elsewhere — perfect collision-free packing is not this pass's
// job, only keeping tables out of OTHER tables' group frames.
function resolveGroupObstacles(placedTables){
  // hidden group frames must never move a node: they're not drawn, so
  // pushing a table clear of one would be avoiding an obstacle nobody can see
  if(!showGroups || !GROUPS.length || !placedTables.length) return;
  // must match drawGroups/updateGroupFrames' own displayTables set exactly
  // (getDisplayTables(), NOT Object.keys(nodePos)) — nodePos is a superset
  // that can still hold a stale entry for a table that just left the
  // display set (nothing prunes it), which would make the obstacle frame
  // computed here larger than the frame actually painted on screen.
  const displayed=new Set(getDisplayTables());
  const allowUp=layoutAllowsUpClearance();
  for(let pass=0; pass<3; pass++){
    let moved=false;
    GROUPS.forEach(g=>{
      const bbox=groupFrameBBox(g.tables, displayed);
      if(!bbox) return;
      const memberSet=new Set(g.tables);
      placedTables.forEach(t=>{
        if(memberSet.has(t)) return;
        const p=nodePos[t], s=nodeSize[t]||calcSize(t);
        if(!p) return;
        const x0=p.x-s.w/2, y0=p.y-s.h/2, x1=p.x+s.w/2, y1=p.y+s.h/2;
        if(!(x0<bbox.x1 && x1>bbox.x0 && y0<bbox.y1 && y1>bbox.y0)) return;
        nodePos[t]=leastTravelClearancePos(p, s, bbox, allowUp);
        moved=true;
      });
    });
    if(!moved) break;
  }
}
// Compute the padded bounding box of a group's currently-displayed members,
// or null if none of them are on screen right now. `displayTables` is a Set
// (the same shape getDisplayTables() returns via new Set(...) at call sites)
// so membership tests below stay O(1).
function groupFrameBBox(members, displayTables){
  let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity, any=false;
  members.forEach(name=>{
    if(!displayTables.has(name)) return;
    const p=nodePos[name], s=nodeSize[name];
    if(!p||!s) return;
    any=true;
    x0=Math.min(x0,p.x-s.w/2); y0=Math.min(y0,p.y-s.h/2);
    x1=Math.max(x1,p.x+s.w/2); y1=Math.max(y1,p.y+s.h/2);
  });
  if(!any) return null;
  return {x0:x0-GROUP_PAD, y0:y0-GROUP_PAD, x1:x1+GROUP_PAD, y1:y1+GROUP_PAD};
}
// Draws every group's frame + title chip into `parent` (the group-layer <g>).
// `displayTables` is a Set of the currently-shown table names. Colors are
// SVG style/attribute values built ONLY from `g.color`, which config.py
// already restricted to `^#[0-9a-fA-F]{3,8}$` at load time (never a raw,
// unvalidated string) — see _check_config_groups. Titles go through
// .textContent (like every other node/edge label in this file), which never
// interprets its argument as markup, so no separate esc() call is needed
// here the way the innerHTML-built notes panels need one.
function drawGroups(parent, displayTables){
  parent.innerHTML='';
  if(!showGroups) return;
  GROUPS.forEach(g=>{
    const bbox=groupFrameBBox(g.tables, displayTables);
    if(!bbox) return; // every member currently hidden — nothing to frame
    const {x0,y0,x1,y1}=bbox;
    const color=g.color || GROUP_DEFAULT_COLOR;
    const frame=svgEl('g',{class:'grp-frame','data-group':g.id});
    frame.appendChild(svgEl('rect',{
      x:x0, y:y0, width:x1-x0, height:y1-y0, rx:10, ry:10,
      class:'grp-rect', style:`fill:${color};stroke:${color}`,
    }));
    parent.appendChild(frame);

    // title chip: small background pill + label, sitting as a TAB just ABOVE
    // the frame's top-left edge — not inside it. A member node's top is only
    // GROUP_PAD below the frame top, and nodes render in the layer above this
    // one, so a chip drawn inside the frame gets covered by the topmost member
    // (reported on the live demo). Placing it above the top edge keeps it
    // clear of every member node. Only the chip has pointer-events (CSS:
    // .grp-rect is none, .grp-chip is auto) — it's the drag handle for moving
    // the whole group (§5.4); the frame body must never steal a click meant
    // for the node/pan below.
    const label = g.title || g.id;
    const chip = svgEl('g', {class:'grp-chip', 'data-group':g.id});
    const chipText = svgEl('text', {x:x0+9, y:y0-6, class:'grp-label-text'});
    chipText.textContent = label;
    chip.appendChild(chipText);
    frame.appendChild(chip);
    // measure real glyph width only after the text node is attached to the
    // live DOM (getBBox needs layout), then insert the background pill
    // behind it sized to fit
    const tw = chipText.getBBox().width;
    const chipBg = svgEl('rect', {
      x:x0, y:y0-19, width:tw+18, height:18, rx:6, ry:6,
      class:'grp-label-bg', style:`fill:${color};stroke:${color}`,
    });
    chip.insertBefore(chipBg, chipText);
    const chipTitle = svgEl('title', {});
    chipTitle.textContent = label;
    chip.appendChild(chipTitle);
    chip.addEventListener('mousedown', e => startGroupDrag(e, g));
  });
}
// Lightweight re-layout of the group-layer alone, called after ordinary node
// drags/moves so frames track their members without a full renderDiagram()
// (which would also rebuild edges/nodes needlessly mid-drag). group counts
// are small, so redrawing all of them each time is simpler and cheap enough
// — no need to track "only the groups touching this drag."
function updateGroupFrames(){
  const g=document.getElementById('group-layer');
  if(!g) return;
  drawGroups(g, new Set(getDisplayTables()));
}
// Start dragging an entire group by its title chip — reuses the SAME
// dragSet/dragGroupStart/dragName/dragUndoSnapshot/dragEdgeCache/isDragging
// machinery the ordinary multi-node drag (drawNode's mousedown, below) sets
// up, just seeded with the group's own currently-displayed members instead
// of the clicked node/selection. dragIsGroup=true tells the shared mousemove
// handler to skip node-snap (a group move has no single "anchor" to snap;
// same effect as holding Alt during a normal drag).
function startGroupDrag(e, g){
  e.stopPropagation();
  if(e.button!==0) return;
  const display=new Set(getDisplayTables());
  const members=g.tables.filter(t=>display.has(t));
  if(!members.length) return;
  dragSet = new Set(members);
  dragGroupStart = {};
  dragSet.forEach(t => { dragGroupStart[t] = {...(nodePos[t]||{x:0,y:0})}; });
  dragUndoSnapshot = snapshotPos();
  dragEdgeCache = getDisplayEdges(getDisplayTables());
  dragName = members[0]; // representative member — anchors the delta the same way a plain node drag does
  const pt=svgPt(e.clientX,e.clientY);
  dragIsGroup=true; isDragging=true; dragMoved=false;
  dragCX=e.clientX; dragCY=e.clientY;
  dragOX=pt.x-(nodePos[dragName]?.x||0); dragOY=pt.y-(nodePos[dragName]?.y||0);
  svg.classList.add('node-drag');
}

function drawNode(parent, name, displaySet) {
  const t     = DATA.tables[name];
  const pos   = nodePos[name] || {x:0,y:0};
  const sz    = nodeSize[name] || calcSize(name);
  const cols  = visibleCols(name);
  const allCols = t?.columns || [];
  const hidden  = allCols.length - cols.length;
  const lx = pos.x - sz.w/2, ty = pos.y - sz.h/2;

  const depth = ringDepth[name] ?? -1;
  const ringCls = depth===0?'':depth===1?' ring-1':depth===2?' ring-2':depth>=3?' ring-3':'';
  // overview only (not focused): roots (checked BFS roots while auto-expand
  // is on) get a ✓ badge; tables shown only because expansion pulled them in
  // get the dashed 'auto' style; tables kept visible after auto-expand was
  // turned OFF get the dashed 'kept' style — see overviewDisplayKind().
  const kind = focusedTable ? null : overviewDisplayKind(name, displaySet || new Set([name]));
  const isRoot = kind === 'root';
  const isAuto = kind === 'auto';
  const isKept = kind === 'retained';
  const isWordHit = wordHit(name);
  const hasLogical = !!logicalName(name);
  const g = svgEl('g', {
    class: 'er-node' + (selectedTables.has(name)?' sel':'') + (name===focusedTable?' center':'')
      + (isAuto?' auto':'') + (isKept?' kept':'') + ringCls
      + (isWordHit?' word-hit':'') + (wordMatcher&&!isWordHit?' word-dim':'') + (hasLogical?' has-logical':'') + diffCls(t),
    transform: `translate(${lx},${ty})`,
    'data-name': name,
  });

  g.appendChild(svgEl('rect',{x:3,y:3,width:sz.w,height:sz.h,rx:5,ry:5,class:'n-shadow'}));
  g.appendChild(svgEl('rect',{width:sz.w,height:sz.h,rx:5,ry:5,class:'n-bg'}));
  g.appendChild(svgEl('rect',{width:sz.w,height:HDR_H,rx:5,ry:5,class:'n-hdr'}));
  g.appendChild(svgEl('rect',{y:HDR_H-4,width:sz.w,height:4,class:'n-hdr'}));

  const nt=svgEl('text',{x:sz.w/2,y:HDR_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-title'});
  const lg=logicalName(name);
  // Physical and logical spans are ALWAYS both rendered here (mode-
  // independent DOM) — which one(s) actually show is a pure CSS decision
  // (body.namemode-* below), so the exact same node markup works for the
  // live view (toggled by a body class) and for an export (toggled by a
  // rule buildExportSvg injects into the cloned SVG's own stylesheet,
  // exactly like exportOptLabels/exportOptRoots already do) without
  // needing two different render paths.
  //
  // The whole node already gets an amber border on any match (name,
  // column, or comment) via word-hit above — but a match that's ONLY in
  // the comment had no visible sign at all on the text itself, unlike a
  // matching column (which gets its own highlighted row). Mark whichever
  // part of the header text actually matched, the same amber as elsewhere
  // in the word-search color language.
  const nameSpan=svgEl('tspan',{class:'n-physical'+(wordMatcher&&wordMatcher.test(name)?' n-namehit':'')});
  nameSpan.textContent=name;
  nt.appendChild(nameSpan);
  if(lg){
    const lgHit=wordMatcher&&wordMatcher.test(t?.comment||'');
    const openParen=svgEl('tspan',{class:'n-paren'}); openParen.textContent='（';
    nt.appendChild(openParen);
    const lgSpan=svgEl('tspan',{class:'n-logical'+(lgHit?' n-namehit':'')});
    lgSpan.textContent=lg;
    nt.appendChild(lgSpan);
    const closeParen=svgEl('tspan',{class:'n-paren'}); closeParen.textContent='）';
    nt.appendChild(closeParen);
  }
  if(t?.comment){
    const ntTitle=svgEl('title',{});
    ntTitle.textContent=t.comment;
    nt.appendChild(ntTitle);
  }
  g.appendChild(nt);

  if(isRoot){
    const rb=svgEl('text',{x:12,y:HDR_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-root'});
    rb.textContent='✓';
    const rbTitle=svgEl('title',{});
    rbTitle.textContent=T`Checked (expansion root)`;
    rb.appendChild(rbTitle);
    g.appendChild(rb);
  } else if(isAuto || isKept){
    // dashed table: shown but not itself checked — either 'auto' (some other
    // root is currently pulling it in live; its list checkbox is disabled,
    // see renderTableList) or 'kept' (auto-expand pulled it in before being
    // turned OFF, and it was left on screen rather than yanked away; its
    // list checkbox is enabled, unchecked). Either way this ＋ is the one
    // direct way to promote it to an explicit root, so it keeps its place
    // even if auto-expand's roots/depth/direction/on-off state later change
    // and would otherwise have dropped it.
    const rb=svgEl('text',{x:12,y:HDR_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-mode'});
    rb.textContent='＋';
    const rbTitle=svgEl('title',{});
    rbTitle.textContent = isKept
      ? T`Kept after Auto-expand was turned off — click to check it (stays shown even if Auto-expand changes again)`
      : T`Click to check this table (stays shown even if Auto-expand changes)`;
    rb.appendChild(rbTitle);
    rb.addEventListener('mousedown', e=>e.stopPropagation());
    rb.addEventListener('dblclick', e=>e.stopPropagation());
    rb.addEventListener('click', e=>{
      e.stopPropagation();
      promoteAuto(name);
    });
    g.appendChild(rb);
  }

  // remove this table from the diagram — the lightweight equivalent of
  // unchecking its list checkbox (not the list's separate 🚫 full ban:
  // that hides it everywhere including auto-expand/focus, which is a much
  // bigger commitment than "get this one table off my screen right now").
  // Only shown when unchecking would actually do something: while
  // focused, checkboxes are ignored entirely, and with auto-expand on, a
  // table can still be pulled back in as another root's neighbor even
  // after being excluded — showing a button that visibly does nothing
  // when clicked is worse than not showing it.
  if(canExclude(name)){
    const rb=svgEl('text',{x:sz.w-46,y:HDR_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-mode'});
    rb.textContent='⊖';
    const rbTitle=svgEl('title',{});
    rbTitle.textContent=T`Remove this table from the diagram`;
    rb.appendChild(rbTitle);
    rb.addEventListener('mousedown', e=>e.stopPropagation());
    rb.addEventListener('dblclick', e=>e.stopPropagation());
    rb.addEventListener('click', e=>{
      e.stopPropagation();
      excludeTable(name);
    });
    g.appendChild(rb);
  }

  // manual expansion: pull this table's direct relations into the view
  const eb=svgEl('text',{x:sz.w-28,y:HDR_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-mode'});
  eb.textContent='⊕';
  const ebTitle=svgEl('title',{});
  ebTitle.textContent=T`Add this table’s related tables to the view (deep dive)`;
  eb.appendChild(ebTitle);
  eb.addEventListener('mousedown', e=>e.stopPropagation());
  eb.addEventListener('dblclick', e=>e.stopPropagation());
  eb.addEventListener('click', e=>{
    e.stopPropagation();
    addTables(stepNeighbors(name, expandDir), name);
  });
  g.appendChild(eb);

  // per-table column-mode toggle (top-right of header)
  const mb=svgEl('text',{x:sz.w-10,y:HDR_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-mode'});
  mb.textContent='▤';
  const mbTitle=svgEl('title',{});
  mbTitle.textContent=T`Columns: ${colModeLabel(effColMode(name))} (click to cycle for this table only)`;
  mb.appendChild(mbTitle);
  mb.addEventListener('mousedown', e=>e.stopPropagation());
  mb.addEventListener('dblclick', e=>e.stopPropagation());
  mb.addEventListener('click', e=>{
    e.stopPropagation();
    const next=(effColMode(name)+1)%3;
    if(next===colMode) delete colOverride[name]; else colOverride[name]=next;
    delete nodeSize[name];
    saveState();
    // Auto-tidy OFF (refreshView()'s default): identical to the old direct
    // renderDiagram() call — keeps positions, this node just resizes in
    // place. Auto-tidy ON: this table's size did change, so it now
    // correctly re-lays-out instead of silently not noticing (Sol review).
    refreshView();
    showToast(T`${name}: ${COL_LABELS[next]}`);
  });
  g.appendChild(mb);

  // tall tables show a maxRows window; mouse wheel scrolls it
  const scrollable=cols.length>maxRows;
  const maxOff=Math.max(0,cols.length-maxRows);
  const off=Math.min(colScroll[name]||0, maxOff);
  const view=cols.slice(off, off+maxRows);

  view.forEach((col,vi) => {
    const i=off+vi; // absolute index keeps stripes stable while scrolling
    const ry=HDR_H+vi*ROW_H+3;
    if(i%2===1) g.appendChild(svgEl('rect',{x:1,y:ry,width:sz.w-2,height:ROW_H,class:'n-alt'})); // inset: keep off the 1px border
    if(colHighlight&&colHighlight.table===name&&colHighlight.match.test(col.name))
      g.appendChild(svgEl('rect',{x:1,y:ry,width:sz.w-2,height:ROW_H,class:'n-colhit'}));
    if(wordMatcher&&(wordMatcher.test(col.name)||wordMatcher.test(col.comment||'')))
      g.appendChild(svgEl('rect',{x:1,y:ry,width:sz.w-2,height:ROW_H,class:'n-wordhit'}));
    if(col.diff) g.appendChild(svgEl('rect',{x:1,y:ry,width:sz.w-2,height:ROW_H,class:'n-diffrow'+diffCls(col)}));
    const isPK=col.primary, isFK=!isPK&&isFkCol(name, col.name);
    if(isPK){
      g.appendChild(svgEl('rect',{x:4,y:ry+3,width:20,height:14,rx:2,class:'n-bpk'}));
      const bt=svgEl('text',{x:14,y:ry+ROW_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-tpk'});
      bt.textContent='PK'; g.appendChild(bt);
    } else if(isFK){
      g.appendChild(svgEl('rect',{x:4,y:ry+3,width:20,height:14,rx:2,class:'n-bfk'}));
      const bt=svgEl('text',{x:14,y:ry+ROW_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-tfk'});
      bt.textContent='FK'; g.appendChild(bt);
    }
    const cn=svgEl('text',{x:28,y:ry+ROW_H/2+1,'dominant-baseline':'middle',class:'n-cn'+diffCls(col)});
    cn.textContent=col.name;
    const tip=[diffFieldsText(col), col.comment].filter(Boolean).join('\n');
    if(tip){
      const ct2=svgEl('title',{}); ct2.textContent=tip; cn.appendChild(ct2);
    }
    g.appendChild(cn);
    const ct=svgEl('text',{x:sz.w-(scrollable?10:4),y:ry+ROW_H/2+1,'text-anchor':'end','dominant-baseline':'middle',class:'n-ct'});
    ct.textContent=col.type; g.appendChild(ct);
  });

  if(scrollable){
    // scrollbar thumb along the right edge of the rows area
    const trackY=HDR_H+3, trackH=maxRows*ROW_H-6;
    const thumbH=Math.max(14, trackH*maxRows/cols.length);
    const thumbY=trackY+(trackH-thumbH)*(maxOff?off/maxOff:0);
    g.appendChild(svgEl('rect',{x:sz.w-3.5,y:trackY,width:2.5,height:trackH,rx:1.25,class:'n-sctrack'}));
    g.appendChild(svgEl('rect',{x:sz.w-3.5,y:thumbY,width:2.5,height:thumbH,rx:1.25,class:'n-scthumb'}));
  }
  const footY=HDR_H+view.length*ROW_H+3;
  if(scrollable){
    const mt=svgEl('text',{x:sz.w/2,y:footY+ROW_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-more'});
    const away=cols.filter((c,i)=>c.diff&&(i<off||i>=off+view.length)).length;
    mt.textContent=`⇅ ${off+1}–${off+view.length} / ${cols.length}`+(away?' · '+T`${away} more changed`:' '+T`cols`+(hidden>0?` (+${hidden})`:''));
    g.appendChild(mt);
  } else if(hidden>0){
    const mt=svgEl('text',{x:sz.w/2,y:footY+ROW_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-more'});
    mt.textContent=T`+${hidden} cols`; g.appendChild(mt);
  } else if(allCols.length===0 && t?.schema_missing){
    const mt=svgEl('text',{x:sz.w/2,y:footY+ROW_H/2+1,'text-anchor':'middle','dominant-baseline':'middle',class:'n-more'});
    mt.textContent=T`(no schema info)`; g.appendChild(mt);
  }

  // corner marks sit on the border, so they never change a node's size
  const mark=(x, cls, sign, title)=>{
    const m=svgEl('g',{class:'n-mark '+cls, transform:`translate(${x},0)`});
    m.appendChild(svgEl('circle',{r:8}));
    const tx=svgEl('text',{'text-anchor':'middle','dominant-baseline':'central'}); tx.textContent=sign;
    const tt=svgEl('title',{}); tt.textContent=title;
    m.appendChild(tx); m.appendChild(tt); g.appendChild(m);
  };
  if(t?.diff) mark(0, 'd-'+t.diff, DIFF_SIGN[t.diff], tableDiffTitle(t.diff));
  if(t?.lint) mark(sz.w, 'lint-'+lintLevel(t), '!', lintText(t));

  if(scrollable){
    g.addEventListener('wheel', e => {
      if(e.ctrlKey||e.metaKey) return; // pinch zoom stays global
      e.preventDefault(); e.stopPropagation();
      const cur=Math.min(colScroll[name]||0, maxOff);
      const nxt=Math.max(0, Math.min(maxOff, cur+(e.deltaY>0?3:-3)));
      if(nxt===cur) return;
      colScroll[name]=nxt;
      redrawNode(name);
    }, {passive:false});
  }

  g.addEventListener('mousedown', e => {
    e.stopPropagation();
    if(e.button!==0) return;
    // clicking an unselected node with no modifier replaces the selection
    // immediately (Figma convention) so the drag below acts on just it
    if(!(e.shiftKey||e.ctrlKey||e.metaKey) && !selectedTables.has(name)) selectOnly(name);
    // drag the whole selection together when grabbing a member of it;
    // otherwise (e.g. shift-mousedown on an unselected node) drag just this one
    dragSet = selectedTables.has(name) ? new Set(selectedTables) : new Set([name]);
    dragGroupStart = {};
    dragSet.forEach(t => { dragGroupStart[t] = {...(nodePos[t]||{x:0,y:0})}; });
    dragUndoSnapshot = snapshotPos(); // committed on mouseup only if the drag actually moved something
    dragEdgeCache = getDisplayEdges(getDisplayTables());
    const pt=svgPt(e.clientX,e.clientY);
    isDragging=true; dragMoved=false; dragName=name;
    dragCX=e.clientX; dragCY=e.clientY;
    dragOX=pt.x-(nodePos[name]?.x||0); dragOY=pt.y-(nodePos[name]?.y||0);
    svg.classList.add('node-drag');
  });
  g.addEventListener('click', e => {
    e.stopPropagation();
    if(dragMoved){ dragMoved=false; return; } // end of a drag, not a click
    if(e.shiftKey||e.ctrlKey||e.metaKey) toggleSelect(name);
    else selectOnly(name);
    revealDetails(name);
  });
  g.addEventListener('dblclick', e => {
    e.stopPropagation();
    focusedTable===name ? clearFocus() : focusTable(name);
  });
  parent.appendChild(g);
}

// redraw a single node in place (column scroll) — edges are untouched
function redrawNode(name){
  const old=document.querySelector(`#node-layer .er-node[data-name="${CSS.escape(name)}"]`);
  if(!old) return;
  const parent=old.parentNode;
  old.remove();
  drawNode(parent, name);
}

// Standard ER cardinality for an edge. has_many / belongs_to are the same
// 1-to-many relation seen from either side — collapse them into one notation.
// Rails association names stay visible in the right pane.
function edgeCard(edge){
  // direct (FK-backed) associations decide the cardinality; an edge is
  // many-to-many only when nothing but through/habtm links the pair
  // on a diff page the current relations decide; removed ones only if all are
  const now=edge.assocs.filter(x=>x.diff!=='removed');
  const direct=(now.length?now:edge.assocs).filter(x=>!x.through&&x.type!=='has_and_belongs_to_many');
  if(direct.length===0) return {kind:'nn'};
  const hm=direct.find(x=>x.type==='has_many');
  if(hm) return {kind:'1n', many:hm.from===edge.source?edge.target:edge.source};
  if(direct.some(x=>x.type==='has_one')) return {kind:'11'};
  const bt=direct.find(x=>x.type==='belongs_to');
  if(bt) return {kind:'1n', many:bt.from};
  return {kind:'1n', many:edge.target};
}

let edgeObstacles=[]; // display tables, set right before edges are drawn

// ── Straight-first orthogonal edge routing ─────────────────────────────────
// Preferred order for non-self edges:
//   1. direct straight segment (even when multi-assoc or diagonal)
//   2. one-bend orthogonal L
//   3. two-bend orthogonal dogleg (H-first and V-first, small lane set)
//   4. bounded Bézier fallback only when nothing orthogonal clears
// This is the one-edge-at-a-time router (drag frames, and the fallback for
// routeAllEdges() below, which plans a full draw).
// Association count never forces a bend. Group frames are not obstacles.
const EDGE_CLEAR=8;     // expanded-table clearance margin (px)
const EDGE_MIN_LEG=10;  // minimum first/last orth leg to avoid marker zigzags
const EDGE_LANE=20;     // dogleg lane offset past expanded bounds
const SELF_LOOP_W=33;   // self-relation loop reach; must fit the 40px column gap
const CURVE_T=0.2;      // Bézier control fraction (fallback only)

function edgeExpandedBox(name){
  const p=nodePos[name], s=nodeSize[name];
  if(!p||!s) return null;
  return {x0:p.x-s.w/2-EDGE_CLEAR, x1:p.x+s.w/2+EDGE_CLEAR,
          y0:p.y-s.h/2-EDGE_CLEAR, y1:p.y+s.h/2+EDGE_CLEAR};
}
function sidePt(cx,cy,w,h,side){
  const hw=w/2+2, hh=h/2+2;
  if(side==='L') return {x:cx-hw, y:cy};
  if(side==='R') return {x:cx+hw, y:cy};
  if(side==='T') return {x:cx, y:cy-hh};
  return {x:cx, y:cy+hh}; // B
}
function borderPt(cx,cy,w,h,tx,ty){
  const dx=tx-cx, dy=ty-cy;
  if(Math.abs(dx)<.001&&Math.abs(dy)<.001) return {x:cx,y:cy};
  const hw=w/2+2, hh=h/2+2;
  const s=Math.min(dx?hw/Math.abs(dx):Infinity, dy?hh/Math.abs(dy):Infinity);
  return {x:cx+dx*s, y:cy+dy*s};
}
function pointInBox(x,y,b){
  return x>=b.x0 && x<=b.x1 && y>=b.y0 && y<=b.y1;
}
// Closed segment–segment intersection (including touching endpoints).
function segSeg(ax,ay,bx,by, cx,cy,dx,dy){
  const den=(bx-ax)*(dy-cy)-(by-ay)*(dx-cx);
  if(Math.abs(den)<1e-9){
    // collinear/parallel: treat as non-crossing for routing (boxes still catch)
    return false;
  }
  const t=((cx-ax)*(dy-cy)-(cy-ay)*(dx-cx))/den;
  const u=((cx-ax)*(by-ay)-(cy-ay)*(bx-ax))/den;
  return t>=-1e-9 && t<=1+1e-9 && u>=-1e-9 && u<=1+1e-9;
}
// True if the open-interior of the expanded box is crossed by the segment,
// or either endpoint lies inside the closed expanded box.
function segmentHitsBox(ax,ay,bx,by, b){
  if(Math.max(ax,bx)<b.x0-1e-6||Math.min(ax,bx)>b.x1+1e-6||
     Math.max(ay,by)<b.y0-1e-6||Math.min(ay,by)>b.y1+1e-6) return false;
  if(pointInBox(ax,ay,b)||pointInBox(bx,by,b)) return true;
  return segSeg(ax,ay,bx,by, b.x0,b.y0,b.x1,b.y0)
      || segSeg(ax,ay,bx,by, b.x1,b.y0,b.x1,b.y1)
      || segSeg(ax,ay,bx,by, b.x1,b.y1,b.x0,b.y1)
      || segSeg(ax,ay,bx,by, b.x0,b.y1,b.x0,b.y0);
}
// Every table's expanded box except the edge's own two. Callers that test many
// candidate lines build this once and pass it along.
function obstacleBoxes(edge){
  const out=[];
  for(const t of edgeObstacles){
    if(t===edge.source||t===edge.target) continue;
    const box=edgeExpandedBox(t);
    if(box) out.push(box);
  }
  return out;
}
function polylineHitsObstacles(pts, edge, boxes=obstacleBoxes(edge)){
  for(let i=0;i<pts.length-1;i++){
    const a=pts[i], b=pts[i+1];
    for(const box of boxes){
      if(segmentHitsBox(a.x,a.y,b.x,b.y, box)) return true;
    }
  }
  return false;
}
// Endpoint boxes are excluded from ordinary obstacle checks, but an
// orthogonal elbow must not enter either endpoint through one side and leave
// through another.  All anchors sit 2px outside the real node box, so any
// intersection with the unexpanded endpoint interior is invalid.
function polylineHitsEndpointInteriors(pts, edge){
  for(const t of [edge.source, edge.target]){
    const p=nodePos[t], s=nodeSize[t];
    if(!p||!s) continue;
    const box={x0:p.x-s.w/2, x1:p.x+s.w/2,
               y0:p.y-s.h/2, y1:p.y+s.h/2};
    for(let i=0;i<pts.length-1;i++){
      const a=pts[i], b=pts[i+1];
      if(segmentHitsBox(a.x,a.y,b.x,b.y,box)) return true;
    }
  }
  return false;
}
// Min distance from polyline AABB-per-segment to any non-endpoint expanded
// box (0 if hits). Cheap and deterministic — only used for tie-breaking.
function polylineMinClearance(pts, edge, boxes=obstacleBoxes(edge)){
  let min=Infinity;
  for(let i=0;i<pts.length-1;i++){
    const a=pts[i], b=pts[i+1];
    for(const box of boxes){
      if(segmentHitsBox(a.x,a.y,b.x,b.y, box)) return 0;
      const sx0=Math.min(a.x,b.x), sx1=Math.max(a.x,b.x);
      const sy0=Math.min(a.y,b.y), sy1=Math.max(a.y,b.y);
      const dx=Math.max(0, Math.max(box.x0-sx1, sx0-box.x1));
      const dy=Math.max(0, Math.max(box.y0-sy1, sy0-box.y1));
      min=Math.min(min, Math.hypot(dx,dy));
    }
  }
  return min===Infinity ? 1e9 : min;
}
function cleanWaypoints(pts){
  if(pts.length<2) return pts;
  // drop near-duplicate consecutive points
  let out=[pts[0]];
  for(let i=1;i<pts.length;i++){
    const p=pts[i], q=out[out.length-1];
    if(Math.hypot(p.x-q.x, p.y-q.y)>0.5) out.push(p);
  }
  // drop collinear intermediate bends
  if(out.length>=3){
    const slim=[out[0]];
    for(let i=1;i<out.length-1;i++){
      const a=slim[slim.length-1], b=out[i], c=out[i+1];
      const cross=(b.x-a.x)*(c.y-a.y)-(b.y-a.y)*(c.x-a.x);
      if(Math.abs(cross)>1e-3) slim.push(b);
    }
    slim.push(out[out.length-1]);
    out=slim;
  }
  return out;
}
function routeLength(pts){
  let L=0;
  for(let i=0;i<pts.length-1;i++) L+=Math.hypot(pts[i+1].x-pts[i].x, pts[i+1].y-pts[i].y);
  return L;
}
function routeBends(pts){ return Math.max(0, pts.length-2); }
function firstLastLegsOk(pts){
  if(pts.length<2) return false;
  const a=Math.hypot(pts[1].x-pts[0].x, pts[1].y-pts[0].y);
  const b=Math.hypot(pts[pts.length-1].x-pts[pts.length-2].x,
                     pts[pts.length-1].y-pts[pts.length-2].y);
  // straight single segment: no "leg" minimum beyond length > 0
  if(pts.length===2) return a>0.5;
  return a>=EDGE_MIN_LEG-0.5 && b>=EDGE_MIN_LEG-0.5;
}
function pathDFromPts(pts){
  let d=`M ${pts[0].x} ${pts[0].y}`;
  for(let i=1;i<pts.length;i++) d+=` L ${pts[i].x} ${pts[i].y}`;
  return d;
}
function longestSegmentMid(pts){
  let bestI=0, bestL=-1;
  for(let i=0;i<pts.length-1;i++){
    const L=Math.hypot(pts[i+1].x-pts[i].x, pts[i+1].y-pts[i].y);
    if(L>bestL){ bestL=L; bestI=i; }
  }
  const a=pts[bestI], b=pts[bestI+1];
  return {x:(a.x+b.x)/2, y:(a.y+b.y)/2};
}
// Axis-aligned rectangle overlap (closed).
function rectsOverlap(ax0,ay0,ax1,ay1, bx0,by0,bx1,by1){
  return ax0<bx1 && ax1>bx0 && ay0<by1 && ay1>by0;
}
// Place a through-label of size (lw × lh) whose *center* starts at `seed`.
// Nudges the full label rectangle off every displayed table box (including
// edge endpoints) — not just the center point — so the background pill
// cannot overlap a node. Used for both orthogonal routes and the Bézier
// fallback (drawEdge always calls this with the real thr string width).
function throughLabelPos(seed, lw, lh){
  const halfW=Math.max(1, lw/2), halfH=Math.max(1, (lh||14)/2);
  const pad=4;
  let cx=seed.x, cy=seed.y;
  function labelHitsAny(x,y){
    const lx0=x-halfW, lx1=x+halfW, ly0=y-halfH, ly1=y+halfH;
    for(const t of edgeObstacles){
      const p=nodePos[t], s=nodeSize[t];
      if(!p||!s) continue;
      const x0=p.x-s.w/2, x1=p.x+s.w/2, y0=p.y-s.h/2, y1=p.y+s.h/2;
      if(rectsOverlap(lx0,ly0,lx1,ly1, x0,y0,x1,y1)) return {x0,y0,x1,y1};
    }
    return null;
  }
  // Bounded least-travel pushes against each overlapping table. Prefer a
  // candidate that clears *all* tables; fall back to clearing just the hit.
  for(let iter=0; iter<24; iter++){
    const hit=labelHitsAny(cx,cy);
    if(!hit) break;
    const opts=[
      {x:hit.x0-halfW-pad, y:cy},
      {x:hit.x1+halfW+pad, y:cy},
      {x:cx, y:hit.y0-halfH-pad},
      {x:cx, y:hit.y1+halfH+pad},
      {x:hit.x0-halfW-pad, y:hit.y0-halfH-pad},
      {x:hit.x1+halfW+pad, y:hit.y0-halfH-pad},
      {x:hit.x0-halfW-pad, y:hit.y1+halfH+pad},
      {x:hit.x1+halfW+pad, y:hit.y1+halfH+pad},
    ];
    let bestAll=null, bestAllD=Infinity, bestOne=null, bestOneD=Infinity;
    for(const o of opts){
      const d=Math.hypot(o.x-cx, o.y-cy);
      const hitsHit=rectsOverlap(o.x-halfW,o.y-halfH,o.x+halfW,o.y+halfH,
                                  hit.x0,hit.y0,hit.x1,hit.y1);
      if(hitsHit) continue;
      if(d<bestOneD){ bestOneD=d; bestOne=o; }
      if(!labelHitsAny(o.x,o.y) && d<bestAllD){ bestAllD=d; bestAll=o; }
    }
    const pick=bestAll||bestOne;
    if(pick){ cx=pick.x; cy=pick.y; }
    else { cx=hit.x0-halfW-pad; cy=hit.y0-halfH-pad; } // corner last resort
  }
  // Dense/nested layouts can consume the bounded local-search budget.  Never
  // return an overlapping pill: deterministically park it beyond the global
  // right edge while retaining the seed Y.  This is intentionally a visual
  // last resort; the common path remains close to the routed edge.
  if(labelHitsAny(cx,cy)){
    let right=-Infinity;
    for(const t of edgeObstacles){
      const p=nodePos[t], s=nodeSize[t];
      if(p&&s) right=Math.max(right, p.x+s.w/2);
    }
    if(Number.isFinite(right)){
      cx=right+halfW+pad;
      cy=seed.y;
    }
  }
  return {x:cx, y:cy};
}

// Build a fixed small candidate set for a non-self edge, then pick the best.
function routeEdge(edge){
  const sp=nodePos[edge.source], tp=nodePos[edge.target];
  const ss=nodeSize[edge.source]||calcSize(edge.source);
  const ts=nodeSize[edge.target]||calcSize(edge.target);
  const cands=[], boxes=obstacleBoxes(edge);
  function add(pts, kind, ord){
    const cleaned=cleanWaypoints(pts);
    if(cleaned.length<2||!firstLastLegsOk(cleaned)) return;
    const blocked=polylineHitsObstacles(cleaned, edge, boxes)
      || polylineHitsEndpointInteriors(cleaned, edge);
    cands.push({
      pts:cleaned, kind, ord, blocked,
      bends:routeBends(cleaned),
      len:routeLength(cleaned),
      clear: blocked ? 0 : null, // filled in by clearOf() when a tie needs it
    });
  }
  const clearOf=c=>c.clear ?? (c.clear=polylineMinClearance(c.pts, edge, boxes));

  // 1. direct straight between center-ray border anchors
  {
    const a=borderPt(sp.x,sp.y,ss.w,ss.h,tp.x,tp.y);
    const b=borderPt(tp.x,tp.y,ts.w,ts.h,sp.x,sp.y);
    add([a,b], 'straight', 0);
  }

  // 2. one-bend L: horizontal-first and vertical-first
  {
    const outH=tp.x>=sp.x?'R':'L';
    const inV=tp.y>=sp.y?'T':'B';
    const a0=sidePt(sp.x,sp.y,ss.w,ss.h,outH);
    const a2=sidePt(tp.x,tp.y,ts.w,ts.h,inV);
    add([a0,{x:a2.x,y:a0.y},a2], 'ortho1-hv', 1);
  }
  {
    const outV=tp.y>=sp.y?'B':'T';
    const inH=tp.x>=sp.x?'L':'R';
    const a0=sidePt(sp.x,sp.y,ss.w,ss.h,outV);
    const a2=sidePt(tp.x,tp.y,ts.w,ts.h,inH);
    add([a0,{x:a0.x,y:a2.y},a2], 'ortho1-vh', 2);
  }

  // 3. two-bend doglegs: H-first / V-first with a small fixed set of lanes.
  // Exit/enter sides face the *lane*. Lanes must sit outside both endpoint
  // boxes (not merely outside mid-obstacles), otherwise the elbow lands
  // inside a source/target and the first leg tunnels through it.
  {
    const epL=Math.min(sp.x-ss.w/2, tp.x-ts.w/2)-EDGE_LANE;
    const epR=Math.max(sp.x+ss.w/2, tp.x+ts.w/2)+EDGE_LANE;
    const midXs=[epL, epR, (sp.x+tp.x)/2];
    for(const box of boxes){
      const lo=Math.min(sp.x,tp.x), hi=Math.max(sp.x,tp.x);
      if(box.x1<lo-EDGE_LANE||box.x0>hi+EDGE_LANE) continue;
      midXs.push(box.x0-EDGE_LANE, box.x1+EDGE_LANE);
    }
    const seen=new Set();
    for(let i=0; i<midXs.length && seen.size<=8; i++){
      const mx=midXs[i];
      // reject lanes that sit inside either endpoint's horizontal span
      if(mx>sp.x-ss.w/2-EDGE_MIN_LEG && mx<sp.x+ss.w/2+EDGE_MIN_LEG) continue;
      if(mx>tp.x-ts.w/2-EDGE_MIN_LEG && mx<tp.x+ts.w/2+EDGE_MIN_LEG) continue;
      const k=Math.round(mx);
      if(seen.has(k)) continue;
      seen.add(k);
      if(seen.size>8) continue;
      const a0=sidePt(sp.x,sp.y,ss.w,ss.h, mx>=sp.x?'R':'L');
      const a3=sidePt(tp.x,tp.y,ts.w,ts.h, mx>=tp.x?'R':'L');
      add([a0,{x:mx,y:a0.y},{x:mx,y:a3.y},a3], 'ortho2-h', 10+i);
    }
  }
  {
    const epT=Math.min(sp.y-ss.h/2, tp.y-ts.h/2)-EDGE_LANE;
    const epB=Math.max(sp.y+ss.h/2, tp.y+ts.h/2)+EDGE_LANE;
    const midYs=[epT, epB, (sp.y+tp.y)/2];
    for(const box of boxes){
      const lo=Math.min(sp.y,tp.y), hi=Math.max(sp.y,tp.y);
      if(box.y1<lo-EDGE_LANE||box.y0>hi+EDGE_LANE) continue;
      midYs.push(box.y0-EDGE_LANE, box.y1+EDGE_LANE);
    }
    const seen=new Set();
    for(let i=0; i<midYs.length && seen.size<=8; i++){
      const my=midYs[i];
      if(my>sp.y-ss.h/2-EDGE_MIN_LEG && my<sp.y+ss.h/2+EDGE_MIN_LEG) continue;
      if(my>tp.y-ts.h/2-EDGE_MIN_LEG && my<tp.y+ts.h/2+EDGE_MIN_LEG) continue;
      const k=Math.round(my);
      if(seen.has(k)) continue;
      seen.add(k);
      if(seen.size>8) continue;
      const a0=sidePt(sp.x,sp.y,ss.w,ss.h, my>=sp.y?'B':'T');
      const a3=sidePt(tp.x,tp.y,ts.w,ts.h, my>=tp.y?'B':'T');
      add([a0,{x:a0.x,y:my},{x:a3.x,y:my},a3], 'ortho2-v', 20+i);
    }
  }

  // Prefer clear routes; among those: fewer bends, shorter, more clearance, stable ord.
  // Always try the direct segment first conceptually — if it clears, it ranks first
  // (0 bends + typically shortest + ord 0).
  const clear=cands.filter(c=>!c.blocked);
  const pool=clear.length?clear:cands;
  pool.sort((a,b)=>{
    if(a.blocked!==b.blocked) return a.blocked?1:-1;
    if(a.bends!==b.bends) return a.bends-b.bends;
    if(Math.abs(a.len-b.len)>0.5) return a.len-b.len;
    if(Math.abs(clearOf(a)-clearOf(b))>0.5) return clearOf(b)-clearOf(a);
    return a.ord-b.ord;
  });
  const best=pool[0];

  // If every orth candidate is blocked, fall back to a bounded perpendicular
  // cubic (legacy-style) — never silently claim a blocked orth path is fine.
  if(!best||best.blocked){
    return routeEdgeBezierFallback(edge, sp, ss, tp, ts, boxes);
  }
  return {
    d: pathDFromPts(best.pts),
    pts: best.pts,
    kind: best.kind,
    // seed only — drawEdge runs throughLabelPos with the real label size
    thrSeed: longestSegmentMid(best.pts),
  };
}

// Legacy cubic used only when no clean straight/orthogonal route exists.
// Still tries increasing bends to reduce table crossings; never forces a
// bend solely because multiple associations are consolidated.
function routeEdgeBezierFallback(edge, sp, ss, tp, ts, boxes=obstacleBoxes(edge)){
  const src=borderPt(sp.x,sp.y,ss.w,ss.h,tp.x,tp.y);
  const tgt=borderPt(tp.x,tp.y,ts.w,ts.h,sp.x,sp.y);
  const dx=tgt.x-src.x, dy=tgt.y-src.y;
  const dist=Math.sqrt(dx*dx+dy*dy)||1;
  const nx=-dy/dist, ny=dx/dist;
  let bend=0, bestN=Infinity, best=0;
  const bendCands=[0];
  for(let m=20; m<=240; m+=20){ bendCands.push(m,-m); }
  for(const b of bendCands){
    const c1={x:src.x+dx*CURVE_T+nx*b, y:src.y+dy*CURVE_T+ny*b};
    const c2={x:tgt.x-dx*CURVE_T+nx*b, y:tgt.y-dy*CURVE_T+ny*b};
    // sample for residual crossings
    let blocked=0;
    const cbx0=Math.min(src.x,c1.x,c2.x,tgt.x), cbx1=Math.max(src.x,c1.x,c2.x,tgt.x);
    const cby0=Math.min(src.y,c1.y,c2.y,tgt.y), cby1=Math.max(src.y,c1.y,c2.y,tgt.y);
    for(const {x0,x1,y0,y1} of boxes){
      if(blocked>=bestN) break; // already no better than the best so far
      if(x1<cbx0||x0>cbx1||y1<cby0||y0>cby1) continue;
      for(let i=1;i<14;i++){
        const q=i/14, u=1-q;
        const px=u*u*u*src.x+3*u*u*q*c1.x+3*u*q*q*c2.x+q*q*q*tgt.x;
        const py=u*u*u*src.y+3*u*u*q*c1.y+3*u*q*q*c2.y+q*q*q*tgt.y;
        if(px>x0&&px<x1&&py>y0&&py<y1){ blocked++; break; }
      }
    }
    if(blocked===0){ bend=b; bestN=0; break; }
    if(blocked<bestN){ bestN=blocked; best=b; }
  }
  if(bestN>0) bend=best;
  const cx1=src.x+dx*CURVE_T+nx*bend, cy1=src.y+dy*CURVE_T+ny*bend;
  const cx2=tgt.x-dx*CURVE_T+nx*bend, cy2=tgt.y-dy*CURVE_T+ny*bend;
  // Curve midpoint seed only — evacuation needs the real thr pill size in drawEdge
  const thrSeed={x:(src.x+tgt.x)/2+nx*bend*.5, y:(src.y+tgt.y)/2+ny*bend*.5};
  return {
    d:`M ${src.x} ${src.y} C ${cx1} ${cy1},${cx2} ${cy2},${tgt.x} ${tgt.y}`,
    pts:[src,tgt],
    kind:'fallback-curve',
    thrSeed,
  };
}

// ── Whole-diagram lane routing ──────────────────────────────────────────────
// routeEdge() above looks at one edge in isolation, so edges that all need a
// detour pile onto the same side-center port and the same corridor. For a full
// draw, routeAllEdges() keeps every edge whose straight segment is clear and
// routes the rest together on a lattice: A* around the tables, where cells
// already used by another edge cost extra. Ports spread along the table sides
// for the same reason. Drag frames still use routeEdge() alone — one edge per
// mousemove has to stay cheap — and the drop comes back through here.
const LANE_G=10;            // lattice pitch = distance between parallel lanes
const LANE_PORT_LEG=14;     // straight run out of a table, long enough for the marker
const LANE_AIM=3;            // estimate per cell to go; above LANE_STEP = search less, accept near-best
const LANE_STEP=2, LANE_BEND=16, LANE_SHARE=40, LANE_CROSS=30;
const LANE_MAX_CELLS=1500000;  // beyond this the lattice itself is too big
// work budget (roughly a second): counted, not timed, so output is deterministic
const LANE_MAX_POPS=6000000;
const LANE_REFINE_POPS=2000000; // the improvement pass only runs while under this
// `rest`: routeEdge() results for the edges `routes` has no entry for
let _laneCache={key:null, routes:null, rest:null};

// `moved` (a Set, after a drag): only edges touching those tables, or now blocked
// by them, are re-routed; every other edge keeps the route it had.
function routeAllEdges(edges, moved){
  const key=edgeObstacles.map(t=>{
    const p=nodePos[t], s=nodeSize[t];
    return p&&s ? `${t}:${p.x},${p.y},${s.w},${s.h}` : t;
  }).join('|')+'#'+edges.map(e=>e.source+'>'+e.target).join('|');
  if(_laneCache.key===key) return _laneCache.routes;
  const before=moved && _laneCache.routes;
  const routes=new Map(), fixed=[], rest=[];
  edges.forEach(e=>{
    if(e.source===e.target||!nodePos[e.source]||!nodePos[e.target]) return;
    let r=null;
    if(before && !moved.has(e.source) && !moved.has(e.target)){
      r=before.get(edgeKey(e));
      if(!r) return; // was beyond the work budget, still is
      if(polylineHitsObstacles(r.pts, e)) r=null;
    }
    r=r||routeStraight(e);
    if(r){ routes.set(edgeKey(e), r); fixed.push(r); } else rest.push(e);
  });
  if(rest.length) routeLanes(rest, fixed, routes);
  _laneCache={key, routes, rest:new Map()};
  return routes;
}
function edgeKey(e){ return e.source+'\u0000'+e.target; }
function routeStraight(edge){
  const sp=nodePos[edge.source], tp=nodePos[edge.target];
  const ss=nodeSize[edge.source]||calcSize(edge.source);
  const ts=nodeSize[edge.target]||calcSize(edge.target);
  const pts=cleanWaypoints([borderPt(sp.x,sp.y,ss.w,ss.h,tp.x,tp.y),
                            borderPt(tp.x,tp.y,ts.w,ts.h,sp.x,sp.y)]);
  if(pts.length<2 || polylineHitsObstacles(pts, edge) || polylineHitsEndpointInteriors(pts, edge)) return null;
  return {d:pathDFromPts(pts), pts, kind:'straight', thrSeed:longestSegmentMid(pts)};
}

// Adds a 'lane' route to `routes` for each edge it can place, steering around
// the already decided `fixed` ones. An edge it can't
// (tables overlapping after a manual drag, budget spent) is simply left out,
// and drawEdge falls back to routeEdge().
function routeLanes(edges, fixed, routes){
  const G=LANE_G, bb=layoutBBoxOf(edgeObstacles);
  if(!bb) return;
  const margin=G*12, X0=Math.floor(bb.x0/G)*G-margin, Y0=Math.floor(bb.y0/G)*G-margin;
  const W=Math.ceil((bb.x1-X0+margin)/G)+1, H=Math.ceil((bb.y1-Y0+margin)/G)+1, N=W*H;
  if(N>LANE_MAX_CELLS) return;
  const blocked=new Uint8Array(N);
  // how many routes run through a cell: [horizontally, vertically]; `diag`
  // marks cells under a diagonal straight edge or a self-relation loop
  const used=[new Uint16Array(N), new Uint16Array(N)], diag=new Uint8Array(N);
  const cellX=x=>Math.round((x-X0)/G), cellY=y=>Math.round((y-Y0)/G);
  edgeObstacles.forEach(t=>{
    const b=edgeExpandedBox(t); if(!b) return;
    // the epsilon keeps a line running exactly along a box edge out, float noise
    // or not; polylineHitsObstacles() counts it as a hit
    const E=1e-6, i1=Math.floor((b.x1-X0)/G+E), j1=Math.floor((b.y1-Y0)/G+E);
    for(let j=Math.ceil((b.y0-Y0)/G-E); j<=j1; j++)
      for(let i=Math.ceil((b.x0-X0)/G-E); i<=i1; i++) blocked[j*W+i]=1;
  });
  fixed.forEach(r=>{
    for(let q=0; q<r.pts.length-1; q++){
      const a=r.pts[q], b=r.pts[q+1], n=Math.ceil(routeLength([a,b])/G);
      const into=Math.abs(a.y-b.y)<1 ? used[0] : Math.abs(a.x-b.x)<1 ? used[1] : diag;
      for(let k=0;k<=n;k++) into[cellY(a.y+(b.y-a.y)*k/n)*W+cellX(a.x+(b.x-a.x)*k/n)]=1;
    }
  });
  getDisplayEdges(edgeObstacles).forEach(e=>{
    if(e.source!==e.target||!nodePos[e.source]) return;
    const p=nodePos[e.source], s=nodeSize[e.source];
    const x=p.x+s.w/2, y=p.y-s.h/2;
    for(let j=cellY(y-10); j<=cellY(y+34); j++)
      for(let i=cellX(x); i<=cellX(x+SELF_LOOP_W); i++) diag[j*W+i]=3;
  });

  const fixedEnds=fixed.flatMap(r=>[r.pts[0], r.pts[r.pts.length-1]]);
  // candidate ports of a table: [cell, axis, off-center cost, border point]
  const portCache=new Map();
  function portsOf(t){
    if(!portCache.has(t)) portCache.set(t, allPortsOf(t));
    return portCache.get(t).filter(o=>!blocked[o[0]]);
  }
  function allPortsOf(t){
    const p=nodePos[t], s=nodeSize[t], out=[];
    const L=p.x-s.w/2, R=p.x+s.w/2, T=p.y-s.h/2, B=p.y+s.h/2;
    const iL=Math.floor((L-LANE_PORT_LEG-X0)/G), iR=Math.ceil((R+LANE_PORT_LEG-X0)/G);
    const jT=Math.floor((T-LANE_PORT_LEG-Y0)/G), jB=Math.ceil((B+LANE_PORT_LEG-Y0)/G);
    for(let j=Math.ceil((T+8-Y0)/G); j<=Math.floor((B-8-Y0)/G); j++){
      const y=Y0+j*G, c=Math.round(Math.abs(y-p.y)/G/2);
      out.push([j*W+iL, 0, c, {x:L-2,y}], [j*W+iR, 0, c, {x:R+2,y}]);
    }
    for(let i=Math.ceil((L+8-X0)/G); i<=Math.floor((R-8-X0)/G); i++){
      const x=X0+i*G, c=Math.round(Math.abs(x-p.x)/G/2);
      out.push([jT*W+i, 1, c, {x,y:T-2}], [jB*W+i, 1, c, {x,y:B+2}]);
    }
    // a table right next to this one can cover the short leg between port and cell
    const near=obstacleBoxes({source:t, target:t}).filter(b=>
      b.x0<R+LANE_PORT_LEG+G && b.x1>L-LANE_PORT_LEG-G && b.y0<B+LANE_PORT_LEG+G && b.y1>T-LANE_PORT_LEG-G);
    const free=o=>{
      const i=o[0]%W, x=X0+i*G, y=Y0+(o[0]-i)/W*G;
      return !near.some(b=>segmentHitsBox(o[3].x,o[3].y,x,y,b));
    };
    // stay a marker's width away from where an already decided route attaches
    out.forEach(o=>{ if(fixedEnds.some(q=>Math.hypot(q.x-o[3].x,q.y-o[3].y)<LANE_G)) o[2]+=LANE_SHARE; });
    return out.filter(free);
  }

  // state = cell*2 + axis (0 horizontal, 1 vertical)
  const dist=new Int32Array(N*2), prev=new Int32Array(N*2), stamp=new Int32Array(N*2);
  const [usedH, usedV]=used;
  let run=0, pops=0;
  // An edge keeps out of the port-leg strip around its own two tables; otherwise
  // it could step back toward the table and bend under the end marker.
  function search(edge){
    const strip=[];
    [edge.source, edge.target].forEach(t=>{
      const p=nodePos[t], s=nodeSize[t], dx=s.w/2+LANE_PORT_LEG, dy=s.h/2+LANE_PORT_LEG;
      for(let j=Math.floor((p.y-dy-Y0)/G)+1; Y0+j*G<p.y+dy; j++)
        for(let i=Math.floor((p.x-dx-X0)/G)+1; X0+i*G<p.x+dx; i++)
          if(!blocked[j*W+i]){ blocked[j*W+i]=1; strip.push(j*W+i); }
    });
    const found=searchPath(edge);
    strip.forEach(c=>{ blocked[c]=0; });
    return found;
  }
  function searchPath(edge){
    const starts=portsOf(edge.source), goals=portsOf(edge.target);
    if(!starts.length||!goals.length) return null;
    run++;
    let gi0=W, gi1=0, gj0=H, gj1=0;
    const goalAt=new Map(), startAt=new Map();
    goals.forEach(o=>{
      const i=o[0]%W, j=(o[0]-i)/W;
      gi0=Math.min(gi0,i); gi1=Math.max(gi1,i); gj0=Math.min(gj0,j); gj1=Math.max(gj1,j);
      goalAt.set(o[0]*2+o[1], o);
    });
    // `buckets` is a bucket queue on integer costs, `at` the bucket being
    // emptied. This loop runs millions of times, hence the flat style.
    const buckets=[];
    let open=0, at=0;
    const push=(state,g,from,i,j)=>{
      if(stamp[state]===run && dist[state]<=g) return;
      stamp[state]=run; dist[state]=g; prev[state]=from;
      const di=i<gi0 ? gi0-i : i>gi1 ? i-gi1 : 0, dj=j<gj0 ? gj0-j : j>gj1 ? j-gj1 : 0;
      let f=g+LANE_AIM*(di+dj); if(f<at) f=at; // estimated total cost
      const q=buckets[f];
      if(q) q.push(state, g); else buckets[f]=[state, g];
      open++;
    };
    starts.forEach(o=>{
      const st=o[0]*2+o[1], i=o[0]%W;
      startAt.set(st, o);
      push(st, o[2]+LANE_SHARE*used[o[1]][o[0]], -1, i, (o[0]-i)/W);
    });
    let best=Infinity, end=-1;
    for(let f=0; f<buckets.length && open && f<best; f++){
      const q=buckets[f]; if(!q) continue;
      at=f;
      for(let k=0; k<q.length; k+=2){
        const st=q[k], g=q[k+1]; open--;
        if(dist[st]!==g) continue; // superseded
        if(++pops>LANE_MAX_POPS) return null;
        const c=st>>1, axis=st&1, i=c%W, j=(c-i)/W;
        if(i>=gi0 && i<=gi1 && j>=gj0 && j<=gj1){
          const goal=goalAt.get(st);
          if(goal && g+goal[2]<best){ best=g+goal[2]; end=st; }
        }
        // turning is its own state change; reversing never pays off
        const gh=g+LANE_STEP+(axis===0 ? 0 : LANE_BEND+LANE_SHARE*usedH[c]);
        const gv=g+LANE_STEP+(axis===1 ? 0 : LANE_BEND+LANE_SHARE*usedV[c]);
        let n=c+1;
        if(i+1<W && !blocked[n]) push(n*2, gh+LANE_SHARE*usedH[n]+LANE_CROSS*(usedV[n]+diag[n]), st, i+1, j);
        n=c-1;
        if(i>0 && !blocked[n]) push(n*2, gh+LANE_SHARE*usedH[n]+LANE_CROSS*(usedV[n]+diag[n]), st, i-1, j);
        n=c+W;
        if(j+1<H && !blocked[n]) push(n*2+1, gv+LANE_SHARE*usedV[n]+LANE_CROSS*(usedH[n]+diag[n]), st, i, j+1);
        n=c-W;
        if(j>0 && !blocked[n]) push(n*2+1, gv+LANE_SHARE*usedV[n]+LANE_CROSS*(usedH[n]+diag[n]), st, i, j-1);
      }
      buckets[f]=null;
    }
    if(end<0) return null;
    const states=[];
    for(let st=end; st>=0; st=prev[st]) states.push(st);
    states.reverse();
    const marks=[];
    states.forEach((st,k)=>{
      marks.push(st);
      if(k && (st&1)!==(states[k-1]&1)) marks.push((states[k-1]>>1)*2+(st&1)); // corner uses both axes
    });
    const pts=cleanWaypoints([startAt.get(states[0])[3],
      ...states.map(st=>{ const c=st>>1, i=c%W; return {x:X0+i*G, y:Y0+(c-i)/W*G}; }),
      goalAt.get(end)[3]]);
    return {pts, marks};
  }
  const mark=(marks,by)=>marks.forEach(st=>{ used[st&1][st>>1]+=by; });
  const span=e=>Math.hypot(nodePos[e.source].x-nodePos[e.target].x, nodePos[e.source].y-nodePos[e.target].y);
  const order=edges.map(e=>[span(e),e]).sort((a,b)=>a[0]-b[0]).map(x=>x[1]);
  const found=new Map();
  // second pass: every edge gets one chance to improve now that all are down
  for(let pass=0; pass<2; pass++){
    const limit=pass ? LANE_REFINE_POPS : LANE_MAX_POPS;
    for(const e of order){
      if(pops>limit) break;
      const old=found.get(e);
      if(old) mark(old.marks,-1);
      const r=search(e)||old;
      if(r){ found.set(e,r); mark(r.marks,1); }
    }
  }
  found.forEach((r,e)=>routes.set(edgeKey(e),
    {d:pathDFromPts(r.pts), pts:r.pts, kind:'lane', thrSeed:longestSegmentMid(r.pts)}));
}
function drawAllEdges(parent, edges, moved){
  const routes=routeAllEdges(edges, moved), rest=_laneCache.rest;
  edges.forEach(e=>{
    const k=edgeKey(e);
    let r=routes.get(k)||rest.get(k);
    if(!r && e.source!==e.target && nodePos[e.source] && nodePos[e.target]) rest.set(k, r=routeEdge(e));
    drawEdge(parent, e, r);
  });
}

// `planned`: this edge's route from routeAllEdges(), when drawing the whole diagram
function drawEdge(parent, edge, planned) {
  const sp=nodePos[edge.source], tp=nodePos[edge.target];
  if(!sp||!tp) return;
  const card=edgeCard(edge);
  const mk=side=>
    card.kind==='nn' ? 'm-many' :
    card.kind==='11' ? 'm-one'  :
    side===card.many ? 'm-many' : 'm-one';
  const g=svgEl('g',{class:'er-edge'+(card.kind==='nn'?' t-nn':'')
    +(edge.assocs.every(a=>a.inferred)?' inf':'')+(edgeDiff(edge)?' d-'+edgeDiff(edge):''),
    'data-source':edge.source, 'data-target':edge.target});

  // self-referential association: compact loop (curve is appropriate here)
  if(edge.source===edge.target){
    const s=nodeSize[edge.source]||calcSize(edge.source);
    const rx=sp.x+s.w/2, ty=sp.y-s.h/2, c=SELF_LOOP_W/.75; // a cubic reaches 3/4 of its control offset
    g.appendChild(svgEl('path',{
      d:`M ${rx} ${ty+34} C ${rx+c} ${ty+34}, ${rx+c} ${ty-20}, ${rx} ${ty+6}`,
      'marker-start':`url(#${mk(edge.source)})`,
      'marker-end':`url(#${mk(edge.target)})`,
    }));
    parent.appendChild(g);
    return;
  }

  const route=planned||routeEdge(edge);
  g.appendChild(svgEl('path',{
    d:route.d,
    'marker-start':`url(#${mk(edge.source)})`,
    'marker-end':`url(#${mk(edge.target)})`,
  }));
  // label: intermediate (through) table names only, capped to avoid clutter
  const thrAll=[...new Set(edge.assocs.filter(x=>x.through).map(x=>`⇢${x.through}`))];
  const thr=(thrAll.length>2?thrAll.slice(0,2).concat(`+${thrAll.length-2}`):thrAll).join(' ');
  if(thr){
    const lw=thr.length*6+6, lh=14;
    // Always evacuate with the real pill size — including fallback-curve seeds
    // that would otherwise skip throughLabelPos via a pre-baked thrAt center.
    const seed=route.thrSeed||longestSegmentMid(route.pts);
    const mid=throughLabelPos(seed, lw, lh);
    g.appendChild(svgEl('rect',{x:mid.x-lw/2,y:mid.y-lh/2,width:lw,height:lh,rx:3,class:'e-lbg'}));
    const lt=svgEl('text',{x:mid.x,y:mid.y+1,'text-anchor':'middle','dominant-baseline':'middle',class:'e-ltxt'});
    lt.textContent=thr; g.appendChild(lt);
  }
  parent.appendChild(g);
}

// ── Select / focus ────────────────────────────────────────────────────────
// selectOnly: highlight + details, no relayout (diagram click / list click). null clears.
function selectOnly(name){
  selectedTables=new Set(name?[name]:[]);
  selectionAnchor=name||null;
  refreshSelectionUI();
}

// toggleSelect: shift/ctrl-click — add or remove one table from the selection
function toggleSelect(name){
  if(selectedTables.has(name)){
    selectedTables.delete(name);
    if(selectionAnchor===name) selectionAnchor=[...selectedTables].pop()??null;
  } else {
    selectedTables.add(name);
    selectionAnchor=name;
  }
  refreshSelectionUI();
}

function refreshSelectionUI(){
  document.querySelectorAll('.er-node').forEach(el =>
    el.classList.toggle('sel', selectedTables.has(el.getAttribute('data-name'))));
  updateEdgeHighlight();
  document.querySelectorAll('#table-list .table-item').forEach(el=>{
    const nm=el.querySelector('.tname')?.textContent;
    el.classList.toggle('selected', selectedTables.has(nm) && !el.classList.contains('focused'));
  });
  showDetails();
}

// color the edges (and their end markers) that touch any selected table
function updateEdgeHighlight(){
  document.querySelectorAll('.er-edge').forEach(el=>{
    const on = selectedTables.size>0 &&
      (selectedTables.has(el.getAttribute('data-source')) || selectedTables.has(el.getAttribute('data-target')));
    el.classList.toggle('hl', on);
    el.querySelectorAll('path').forEach(p=>{
      ['marker-start','marker-end'].forEach(attr=>{
        const v=p.getAttribute(attr);
        if(!v) return;
        p.setAttribute(attr, v.replace(/#m-(one|many)(-hl)?\)/, on?'#m-$1-hl)':'#m-$1)'));
      });
    });
  });
}

// locateTable: find the table in the current diagram — pan to it, select
// and flash. No relayout. (list click / search Enter)
function locateTable(name){
  if(hiddenTables.has(name)){ showToast(T`${name} is banned (click 🚫 to unban)`); return; }
  if(!getDisplayTables().includes(name)){
    showToast(T`${name} is not displayed (check it in the list to show)`);
    return;
  }
  const p=nodePos[name];
  if(!p) return;
  const R=svg.getBoundingClientRect();
  if(vs<0.75) vs=1; // zoomed way out → jump to readable size
  vx=R.width/2-p.x*vs; vy=R.height/2-p.y*vs;
  setTransform();
  selectOnly(name);
  renderTableList();
  revealDetails(name);
  flashNode(name);
}

function focusGridTable(tblName){
  if(!tblName || !DATA.tables[tblName]) return;
  if(hiddenTables.has(tblName) || !getDisplayTables().includes(tblName)){
    addTables([tblName]);
  }
  locateTable(tblName);
}
window.focusGridTable = focusGridTable;

function flashNode(name){
  const el=document.querySelector(`.er-node[data-name="${CSS.escape(name)}"]`);
  if(!el) return;
  el.classList.remove('flash'); void el.getBoundingClientRect(); // restart animation
  el.classList.add('flash');
  setTimeout(()=>el.classList.remove('flash'), 1300);
}

// focusTable: filtered view with hub-spoke relayout
// (list / diagram double-click, detail-pane link)
function focusTable(name) {
  if(hiddenTables.has(name)){
    showToast(T`${name} is banned (click 🚫 to unban)`);
    return;
  }
  if(focusedTable===name){
    clearFocus();
    return;
  }
  const wasInFocus=!!focusedTable;
  focusedTable=name; selectedTables=new Set([name]); selectionAnchor=name;
  manualExpanded.clear(); // ⊕ deep-dives reset when the focus target changes
  if(!wasInFocus) enterFocusMode();
  else switchFocusTable();
  refreshView(true);
  showDetails(); renderTableList();
  updateDepthCtrl(); updateFocusUI();
  if(!wasInFocus) showToast(T`Focused: ${name} — double-click or Esc to exit`);
}

function clearFocus(){
  if(!focusedTable) return; // no-op outside focus — don't destroy the overview layout
  focusedTable=null; selectedTables=new Set(); selectionAnchor=null;
  manualExpanded.clear();
  exitFocusMode();
  refreshView(true);
  showDetails(); renderTableList();
  updateDepthCtrl(); updateFocusUI();
  showToast(T`Focus cleared — back to the overview`);
}

// Ban/unban a table — fully hidden, even from auto-expand and focus views,
// until unbanned (via this same toggle, the list's 🚫 button, or the
// "banned: N table(s)" bar's clear-all link). Used by the list's per-row
// 🚫 button only — the diagram node's own ⊖ button is the much lighter
// excludeTable() below, not this.
function toggleBan(name){
  if(hiddenTables.has(name)){ hiddenTables.delete(name); }
  else {
    hiddenTables.add(name);
    if(focusedTable===name){ focusedTable=null; selectedTables=new Set(); selectionAnchor=null; exitFocusMode(); }
  }
  saveState();
  if(focusedTable) switchFocusTable(); // re-run hub-spoke with new table set
  refreshView(); renderTableList(); updateHiddenBar();
  showDetails();
}

// Remove a table from the current Overview — the same effect as unchecking
// its list checkbox, kept separate from toggleBan() above because it's a
// much smaller commitment (easy to bring back by re-checking the box or
// via ⊕ on a related table; doesn't survive auto-expand pulling it back
// in as someone else's neighbor, unlike a ban).
//
// A *kept* (retained-after-auto-expand-OFF) table is already unchecked, so
// simply re-adding it to excludedTables (the old body of this function)
// was a no-op — it never actually left the screen. Drop it from
// retainedExpandedTables instead; only fall back to excludedTables.add for
// a table that's actually explicit right now.
function excludeTable(name){
  if(retainedExpandedTables.has(name)){ retainedExpandedTables.delete(name); }
  else { excludedTables.add(name); }
  noAutoExpandRoot.delete(name); // matches the checkbox handler's own intent: explicit removal, not a stale auto-expand root
  saveState();
  refreshView(); renderTableList();
}

// The mirror image of excludeTable(): promote a currently auto-expanded or
// kept (dashed, not-yet-explicit) table to an explicit root — exactly what
// checking its list checkbox does (see renderTableList()), and otherwise
// unreachable for an 'auto' table since its checkbox there is disabled.
// Shared by the list checkbox and the node's own ＋ button (drawNode) so
// the two never disagree about what "promote" does.
function promoteAuto(name){
  // whether this table was actually being shown as 'auto' or 'retained'
  // right before this call — gates the flash/toast below so routing every
  // ordinary checkbox-check through this function doesn't spam a
  // "promoted!" toast for the common case of just checking some plain
  // table that happens to currently be excluded (e.g. right after "None").
  // excludedTables.has(name) alone is NOT enough for this check (Sol
  // review: it's true for every unchecked table, not just auto/retained
  // ones) — must classify against the display set from BEFORE any of the
  // mutations below run.
  const priorKind = focusedTable ? null : overviewDisplayKind(name, new Set(getDisplayTables()));
  const wasImplicit = priorKind==='auto' || priorKind==='retained';
  excludedTables.delete(name);
  retainedExpandedTables.delete(name);
  noAutoExpandRoot.delete(name); // a direct promotion is explicit intent — full root, not a stale auto-expand root
  saveState();
  if(focusedTable){ renderTableList(); showDetails(); return; } // the focus view ignores checkboxes
  refreshView(); renderTableList(); showDetails();
  if(wasImplicit){
    flashNode(name);
    showToast(T`${name}: checked — stays shown even if Auto-expand is turned off`);
  }
}

// Would excludeTable(name) actually remove it from what's currently
// visible? False while focused (checkboxes/exclusion are ignored by the
// focus view entirely) or when auto-expand would just pull the table back
// in as another root's neighbor — drawNode() uses this to hide the ⊖
// button rather than show one that visibly does nothing when clicked.
function canExclude(name){
  if(focusedTable) return false;
  if(!autoExpand) return true;
  const already=excludedTables.has(name);
  excludedTables.add(name);
  const stillShown=getDisplayTables().includes(name);
  if(!already) excludedTables.delete(name);
  return !stillShown;
}

// ── Left pane ─────────────────────────────────────────────────────────────
function renderTableList(){
  const list  = document.getElementById('table-list');
  const filterMatcher = makeMatcher(document.getElementById('search').value,
    {regex:filterRegexMode, cs:filterCaseSensitive});
  const searchBox = document.getElementById('search-box');
  searchBox.classList.toggle('bad-re', !!filterMatcher?.error);
  const prevScroll = list.scrollTop;
  list.innerHTML='';
  // Computed once for the whole list render (not per row) — overviewDisplayKind()
  // relies on this instead of calling getDisplayTables() itself, which would
  // otherwise make a full list render O(n²) in the table count.
  const displaySet = new Set(getDisplayTables());
  updateDiffBar(displaySet);
  const colHit = t => filterMatcher && !filterMatcher.test(t)
    ? (DATA.tables[t]?.columns||[]).find(c=>filterMatcher.test(c.name) || filterMatcher.test(c.comment||''))?.name
    : null;
  const commentHit = t => filterMatcher && filterMatcher.test(DATA.tables[t]?.comment||'');
  // notesForTable() is shared with wordHit() (toolbar Highlight) — see its
  // definition in the Notes section below.
  const noteHit = t => filterMatcher
    ? notesForTable(t).find(n=>filterMatcher.test(noteText(n)))
    : null;
  // Global notes have no owning table, so a match surfaces as a synthetic
  // banner row at the top of the list instead (clicking scrolls/expands the
  // legend, where the global note actually renders).
  if(filterMatcher){
    const globalHits=NOTES.filter(n=>n.scope==='global' && filterMatcher.test(noteText(n)));
    if(globalHits.length){
      const gitem=document.createElement('div');
      gitem.className='table-item note-banner';
      const glbl=document.createElement('label');
      glbl.innerHTML=`🌐 <span class="note-hit">${T`📝 global note: ${escMark(globalHits[0].title||globalHits[0].text)}`}</span>`;
      glbl.title=T`Click to open the legend and view the global note(s)`;
      glbl.addEventListener('click', ()=>{
        setLegendCollapsed(false);
      });
      gitem.appendChild(glbl);
      list.appendChild(gitem);
    }
  }
  allTables()
    .filter(t => !filterMatcher || filterMatcher.test(t)
      || (DATA.tables[t]?.columns||[]).some(c=>filterMatcher.test(c.name) || filterMatcher.test(c.comment||''))
      || commentHit(t)
      || noteHit(t))
    .forEach(name => {
      const t=DATA.tables[name];
      const isHidden=hiddenTables.has(name);
      // shown because auto-expansion (or a kept-after-OFF leftover) pulled
      // it in, not by its own checkbox — while focused, every related table
      // other than the focus target itself counts the same way
      const kind = focusedTable
        ? (isHidden ? 'banned' : focusedTable===name ? 'focused'
           : displaySet.has(name) ? 'focus-related' : 'excluded')
        : overviewDisplayKind(name, displaySet);
      const autoShown = kind==='auto' || kind==='retained' || kind==='focus-related';
      const item=document.createElement('div');
      item.className='table-item'
        +(focusedTable===name?' focused':'')
        +(selectedTables.has(name)&&focusedTable!==name?' selected':'')
        +(isHidden?' hidden':'')
        +(autoShown?' inview':'')
        +(kind==='retained'?' kept':'')
        +(wordHit(name)?' word-hit':'');
      const lbl=document.createElement('label');
      lbl.addEventListener('click', e => {
        if(e.target.tagName==='INPUT'||e.target.tagName==='BUTTON') return;
        e.preventDefault();
        locateTable(name); // single click = find it in the diagram
      });
      lbl.addEventListener('dblclick', e => {
        if(e.target.tagName==='INPUT'||e.target.tagName==='BUTTON') return;
        e.preventDefault();
        focusedTable===name ? clearFocus() : focusTable(name); // double click = filter
      });
      // Overview auto-expand or kept-after-OFF (not focus mode): the
      // checkbox stays enabled and doubles as the promote-to-explicit-root
      // action, routed through the same promoteAuto() the node's own ＋
      // button uses (drawNode) — one shared function so the two never
      // disagree about what "promote" actually does. Focus mode's own
      // "every other table looks auto-shown" case is left locked, unchanged:
      // focus ignores checkboxes for visibility entirely, so unlocking
      // there would silently update excludedTables with no visible effect
      // until the user exits focus — more confusing than useful.
      const isOverviewAutoShown = autoShown && !focusedTable;
      const cb=document.createElement('input');
      cb.type='checkbox'; cb.checked=!excludedTables.has(name);
      cb.disabled=isHidden||(autoShown && !isOverviewAutoShown);
      if(kind==='retained') cb.title=T`Kept after Auto-expand was turned off — check it to keep it shown even if Auto-expand changes again`;
      else if(isOverviewAutoShown) cb.title=T`Shown by auto-expansion — check it to keep it shown even if Auto-expand changes`;
      else if(autoShown) cb.title=T`Shown by auto-expansion (checkbox locked while focused)`;
      cb.addEventListener('change', e => {
        e.stopPropagation();
        if(cb.checked){ promoteAuto(name); return; }
        excludedTables.add(name);
        noAutoExpandRoot.delete(name); // a direct checkbox click is explicit intent — full root again
        saveState();
        // showDetails() so a selected table's note sections re-render against
        // its new visibility right away — gating notes inside showDetails only
        // takes effect when showDetails is actually re-invoked (Sol re-review
        // #1: unchecking a selected table used to leave its note stale until
        // the next unrelated redraw). Mirrors toggleBan()'s tail.
        if(focusedTable){ renderTableList(); showDetails(); return; } // the focus view ignores checkboxes
        refreshView(); renderTableList(); showDetails();
      });
      const nm=document.createElement('span'); nm.className='tname'; nm.textContent=name;
      lbl.appendChild(cb); lbl.appendChild(nm);
      // A visible state indicator for the non-default kinds only: 'root' (a
      // checked/root distinction otherwise invisible in the list while
      // Auto-expand is on — a ticked checkbox looks the same either way)
      // gets a compact ◎ symbol rather than a text pill, since unlike
      // AUTO/KEPT its checkbox is already ticked — the symbol only needs to
      // add "and it's the expansion root", not carry the whole status alone
      // the way AUTO/KEPT's word does. 'auto' and 'retained' (both render as
      // an unticked checkbox, so "live" vs "kept" needs a word, not just the
      // sole blue dot) keep their text tag. A plain 'checked' row
      // deliberately gets neither: unlike the other three, a ticked
      // checkbox by itself is already unambiguous, and tagging every
      // ordinary row (Sol review's original ask, tried and reverted — see
      // below) squeezed real schemas' table-name/logical-name columns
      // enough to wrap names onto a second line even for ordinary-length
      // names, which is worse than the problem it solved. Checking a KEPT
      // table still gets an explicit confirmation — the toast + node flash
      // in promoteAuto() below — even though its tag just disappears here.
      // "checked table" / "expansion root" wording throughout deliberately
      // avoids "selection", which already means something else in this UI
      // (selectedTables' blue header highlight).
      if(kind==='root'){
        const ri=document.createElement('span'); ri.className='root-icon'; ri.textContent='◎';
        ri.title=T`ROOT — checked expansion root`;
        ri.setAttribute('role','img');
        ri.setAttribute('aria-label',T`ROOT — checked expansion root`);
        lbl.appendChild(ri);
      } else if(kind==='auto'||kind==='retained'){
        const kt=document.createElement('span'); kt.className='kind-tag kind-tag-'+kind;
        kt.textContent = {auto:T`AUTO`, retained:T`KEPT`}[kind];
        kt.title = {
          auto: T`Shown live by auto-expansion`,
          retained: T`Kept on screen after Auto-expand was turned off`,
        }[kind];
        lbl.appendChild(kt);
      }
      if(t.diff||t.lint){
        const dt=document.createElement('span');
        dt.className='diff-tag '+(t.diff ? 'd-'+t.diff : 'lint-'+lintLevel(t));
        dt.textContent=t.diff ? DIFF_SIGN[t.diff] : '!';
        dt.title=t.diff ? tableDiffTitle(t.diff) : lintText(t);
        lbl.appendChild(dt);
      }
      const lg=logicalName(name);
      if(lg){const lgEl=document.createElement('span');lgEl.className='tlogical';lgEl.textContent=lg;lbl.appendChild(lgEl);}
      const hit=colHit(name);
      if(hit){const hb2=document.createElement('span');hb2.className='col-hit';hb2.textContent='⌕ '+hit;lbl.appendChild(hb2);}
      const nhit=noteHit(name);
      if(nhit){
        const nb=document.createElement('span'); nb.className='note-hit';
        nb.textContent=T`📝 note: ${(nhit.title||nhit.text).slice(0,40)}`;
        lbl.appendChild(nb);
      }
      // Relation count + ban button live in a `.tail` wrapper pinned to the
      // row's right edge (margin-left:auto) so their position doesn't drift
      // with the table name's length or whether a logical name is present.
      const tail=document.createElement('span'); tail.className='tail';
      const ac=(t?.associations||[]).length;
      if(ac>0){const b=document.createElement('span');b.className='rel-badge';b.textContent=ac;tail.appendChild(b);}
      const hb=document.createElement('button');
      hb.className='hide-btn'; hb.type='button'; hb.textContent='🚫';
      hb.title=isHidden?T`Unban`:T`Ban completely (never shown, even by auto-expand)`;
      hb.addEventListener('click', e => {
        e.stopPropagation(); e.preventDefault();
        toggleBan(name);
      });
      tail.appendChild(hb);
      lbl.appendChild(tail);
      item.appendChild(lbl);
      list.appendChild(item);
    });
  // Scroll to the focused item only when the focus target changed;
  // otherwise keep the user's scroll position
  if(focusedTable && focusedTable!==lastFocusScrolled){
    const el=list.querySelector('.table-item.focused');
    if(el) el.scrollIntoView({block:'nearest',behavior:'smooth'});
  } else {
    list.scrollTop=prevScroll;
  }
  lastFocusScrolled=focusedTable;
}
let lastFocusScrolled=null;

// Apply the current wordQuery everywhere: table-list bar (via
// renderTableList, called above/below already), diagram node borders/dim
// (class-toggle, no rebuild), diagram column rows (redrawNode, only for
// tables whose match set actually changed), the counter, and the right
// pane if a single table is selected. Called after every wordQuery change.
function updateWordHighlight(){
  wordMatcher=makeMatcher(wordQuery, {regex:wordRegexMode, cs:wordCaseSensitive});
  const box=document.getElementById('word-search-box');
  box.classList.toggle('has-query', !!wordQuery);
  box.classList.toggle('bad-re', !!wordMatcher?.error);
  const tables=getDisplayTables();
  const hitTables=new Set(tables.filter(wordHit));
  document.querySelectorAll('#node-layer .er-node').forEach(el=>{
    const name=el.getAttribute('data-name');
    const isHit=hitTables.has(name);
    el.classList.toggle('word-hit', isHit);
    el.classList.toggle('word-dim', !!wordMatcher && !isHit);
  });
  tables.forEach(name=>{
    const sig=wordColHits(name).join('\x00');
    if(wordColHitCache.get(name)!==sig){
      wordColHitCache.set(name, sig);
      redrawNode(name);
    }
  });
  const countEl=document.getElementById('word-search-count');
  if(wordMatcher?.error){ countEl.textContent='!'; countEl.title=wordMatcher.error; }
  else { countEl.textContent = wordQuery ? String(hitTables.size) : ''; countEl.title=''; }
  wordMatchIdx=-1;
  renderTableList();
  if(selectedTables.size===1) showDetails(); // re-marks the currently-shown table
}

// ── Hidden-tables bar ───────────────────────────────────────────────────────
function updateHiddenBar(){
  const bar=document.getElementById('hidden-bar');
  const n=hiddenTables.size;
  bar.classList.toggle('visible', n>0);
  document.getElementById('hidden-count').textContent=T`🚫 banned: ${n} table(s)`;
}
document.getElementById('hidden-clear').addEventListener('click', () => {
  hiddenTables.clear(); saveState();
  if(focusedTable) switchFocusTable(); // re-run hub-spoke with new table set
  refreshView(); renderTableList(); updateHiddenBar();
  showDetails();
});

// What the right pane shows while no table is selected: the size of the schema,
// where to start reading, and the notes about the schema as a whole.
function renderSchemaOverview(el){
  const names=allTables(), edges=getDisplayEdges(names);
  const near={};
  names.forEach(n=>{ near[n]=0; });
  edges.forEach(e=>{ if(e.source!==e.target){ near[e.source]++; near[e.target]++; } });
  const hubs=names.filter(n=>near[n]).sort((a,b)=>near[b]-near[a]||(a<b?-1:1)).slice(0,5);
  const cols=names.reduce((sum,n)=>sum+(DATA.tables[n].columns||[]).length, 0);
  const flagged=names.filter(n=>DATA.tables[n].lint);
  const stat=(n,label)=>`<div class="ov-stat"><div class="ov-num">${n.toLocaleString(LANG)}</div><div class="ov-lbl">${label}</div></div>`;
  const row=(n,right,bar='')=>`<button type="button" class="ov-row" data-goto="${esc(n)}"><span class="ov-name">${esc(n)}</span><span class="ov-cnt">${right}</span>${bar}</button>`;
  let h='<div class="sec-title" style="margin-top:0">'+T`Schema overview`+'</div><div class="ov-stats">'
    +stat(names.length,T`tables`)+stat(cols,T`columns`)+stat(edges.length,T`related pairs`)
    +stat(names.filter(n=>DATA.tables[n].comment).length,T`tables with a comment`)+'</div>';
  if(hubs.length) h+='<div class="sec-title">'+T`Most connected tables`+'</div>'
    +hubs.map(n=>row(n, near[n], `<span class="ov-bar" style="width:${near[n]/near[hubs[0]]*100}%"></span>`)).join('');
  if(flagged.length) h+=`<div class="sec-title">${flagged.length===1 ? T`Lint findings (1 table)` : T`Lint findings (${flagged.length} tables)`}</div>`
    +flagged.sort((a,b)=>(lintLevel(DATA.tables[b])==='warning')-(lintLevel(DATA.tables[a])==='warning')).slice(0,8)
      .map(n=>row(n, `<span class="diff-tag lint-${lintLevel(DATA.tables[n])}">${DATA.tables[n].lint.length}</span>`)).join('');
  const gs=NOTES.filter(n=>n.scope==='global');
  if(gs.length) h+='<div class="sec-title">'+T`Design notes`+'</div><div class="note-list">'+gs.map(noteBlockHtml).join('')+'</div>';
  h+='<div class="ov-hint">'+T`Click a table to see its details. Double-click it to show only the tables related to it.`+'</div>'
    +'<a class="ov-made" href="https://github.com/orapli/erdscope" target="_blank" rel="noopener">'+T`Made with erdscope`+' ↗</a>';
  el.innerHTML=h;
  el.querySelectorAll('[data-goto]').forEach(b=>b.addEventListener('click',()=>locateTable(b.dataset.goto)));
  wireNoteActions(el);
}
function wireNoteActions(el){
  el.querySelectorAll('[data-note-edit]').forEach(a=>{
    a.addEventListener('click', e=>{
      e.stopPropagation();
      const nid=a.getAttribute('data-note-edit');
      const n=NOTES.find(item=>ensureNoteId(item)===nid);
      if(n) openNoteModal(n);
    });
  });
  el.querySelectorAll('[data-note-delete]').forEach(a=>{
    a.addEventListener('click', e=>{
      e.stopPropagation();
      deleteNote(a.getAttribute('data-note-delete'));
    });
  });
}

// ── Right pane ─────────────────────────────────────────────────────────────
function showDetails(){
  const el=document.getElementById('table-details');
  if(selectedTables.size>=2){ renderMultiSelectDetails(el); return; }
  const name = selectionAnchor && selectedTables.has(selectionAnchor)
    ? selectionAnchor : [...selectedTables][0];
  if(!name||!DATA.tables[name]){ renderSchemaOverview(el); return; }
  const t=DATA.tables[name];
  const cols=t.columns||[], assocs=t.associations||[];
  // notes gating (Sol review finding 2): a stale selection can outlive its
  // table being unchecked/banned from the current view (selectedTables isn't
  // cleared by excludeTable()/toggleBan()). Columns/indexes/associations keep
  // rendering regardless — only table/relation notes are gated on the anchor
  // table still being part of the displayed set, per NOTES_PHASE1_SPEC's
  // "hidden table's note doesn't leak into the right pane" contract. A
  // global note has no owning table, so it's unaffected and always shown
  // via the legend.
  const anchorVisible = getDisplayTables().includes(name);
  const was=x=>x.diff_fields ? diffFieldsText(x).split('\n').map(l=>`<div class="diff-was">${esc(l)}</div>`).join('') : '';
  let h=`<div class="detail-name">${escMark(name)}${t.diff?` <span class="diff-tag d-${t.diff}">${diffLabel(t.diff)}</span>`:''}</div>`+was(t);
  if(t.lint) h+='<div class="sec-title">'+T`Lint`+'</div>'+t.lint.map(f=>
    `<div class="lint-item"><span class="diff-tag lint-${esc(f.severity)}">${f.severity==='warning' ? T`warning` : T`info`}</span> ${esc(f.rule)}: ${esc(lintMessage(f.message))}</div>`).join('');
  if(t.comment) h+=`<div class="tbl-comment">${esc(t.comment)}</div>`;
  if(t.schema_missing && cols.length===0){
    h+='<div class="sec-title">'+T`Columns`+'</div>'
      +'<div class="empty-state" style="margin-top:8px;text-align:left">'
      +T`No column info — this table is not in schema.rb / structure.sql (likely managed by a gem or another database).`+'</div>';
  }
  if(cols.length>0){
    h+='<div class="sec-title">'+T`Columns`+'</div><div class="col-list">';
    cols.forEach(c=>{
      const isPK=c.primary, isFK=!isPK&&isFkCol(name, c.name);
      const bc=isPK?'badge bdg-pk':isFK?'badge bdg-fk':'badge bdg-mt';
      const bt=isPK?'PK':isFK?'FK':'';
      const nullEl=c.nullable?'<span class="col-null">NULL</span>':'';
      const cmtEl=c.comment?`<div class="col-comment">${esc(c.comment)}</div>`:'';
      h+=`<div class="col-entry${diffCls(c)}"><div class="col-main"><span class="${bc}">${bt}</span><span class="col-cn">${escMark(c.name)}</span><span class="col-ct">${esc(c.sql_type||c.type)}</span>${nullEl}</div>${was(c)}${cmtEl}</div>`;
    });
    h+='</div>';
  }
  const idxs=t.indexes||[];
  if(idxs.length>0){
    h+='<div class="sec-title">'+T`Indexes`+'</div><div class="idx-list">';
    idxs.forEach(ix=>{
      const uq=ix.unique?'<span class="badge-uq">UNIQUE</span>':'';
      h+=`<div class="idx-entry${diffCls(ix)}"><div class="idx-name">${esc(ix.name)}${uq}</div>`
        +`<div class="idx-cols">${ix.columns.map(escMark).join(', ')}</div></div>`;
    });
    h+='</div>';
  }
  if(assocs.length>0){
    const dispTables=new Set(getDisplayTables());
    // plain-language descriptions for members not familiar with Rails
    const DESC={
      has_many:T`one-to-many — one row here owns many rows there`,
      belongs_to:T`many-to-one — belongs to one row there (this side holds the FK)`,
      has_one:T`one-to-one — one row here owns exactly one row there`,
      has_and_belongs_to_many:T`many-to-many — both sides own many, via a join table`,
    };
    h+='<div class="sec-title">'+T`Associations`+'</div><div class="assoc-list">';
    assocs.forEach(a=>{
      const cls='t-'+(a.type==='has_and_belongs_to_many'?'habtm':a.through?'through':a.type);
      let desc=a.through
        ?T`many-to-many (through) — reached via the join table "${a.through}"`
        :(DESC[a.type]||'');
      if(a.inferred) desc+=' '+T`(inferred from the FK column name; no association is declared)`;
      if(a.db_fk) desc+=' '+T`(from a database foreign-key constraint)`;
      if(a.schema_fk) desc+=' '+T`(from a foreign-key definition in the schema file)`;
      if(a.manual) desc+=' '+T`(manually declared in the config file)`;
      const inView=dispTables.has(a.target);
      const isHidden=hiddenTables.has(a.target);
      const link=a.polymorphic
        ?`<span class="not-in-view" title="${T`Polymorphic association (target table is decided at runtime)`}">${T`(polymorphic)`}</span>`
        :inView
          ?`<a data-goto="${esc(a.target)}">${escMark(a.target)}</a>`
          :isHidden
            ?`<span class="not-in-view" title="${T`Banned with 🚫`}">${escMark(a.target)} 🚫</span>`
            :`<a class="add-target" data-add="${esc(a.target)}" title="${T`Not displayed — click to add to the diagram`}">${escMark(a.target)} ＋</a>`;
      const thr=a.through?`<div class="athrough">through: :${esc(a.through)}</div>`:'';
      const relNotes=anchorVisible ? NOTES.filter(n=>relNoteMatches(n, name, a)) : [];
      const relNotesHtml=relNotes.length
        ? '<div class="assoc-notes">'+relNotes.map(noteBlockHtml).join('')+'</div>' : '';
      // plain-language description appears as a tooltip on hover
      h+=`<div class="assoc-entry ${cls}${diffCls(a)}" title="${esc(desc)}"><div class="atype">${esc(a.type)}${a.inferred?` <span class="badge-inf">${T`inferred`}</span>`:''}${a.db_fk?' <span class="badge-dbfk">DB FK</span>':''}${a.schema_fk?` <span class="badge-schemafk">${T`schema FK`}</span>`:''}${a.manual?` <span class="badge-manual">${T`manual`}</span>`:''}</div><div class="aname">:${escMark(a.name)}</div><div class="atarget">→ ${link}</div>${thr}${relNotesHtml}</div>`;
    });
    h+='</div>';
  }
  const tableNotes=anchorVisible ? NOTES.filter(n=>n.scope==='table' && n.table===name) : [];
  h+=`<div class="sec-title" style="display:flex;justify-content:space-between;align-items:center">
    <span>${T`Notes`}</span>
    <button class="diag-btn" id="btn-add-table-note" data-add-note-table="${esc(name)}" style="padding:2px 8px;font-size:11px;font-weight:600">＋ ${T`Add Note`}</button>
  </div><div class="note-list">`;
  if(tableNotes.length){
    tableNotes.forEach(n=> h+=noteBlockHtml(n));
  } else {
    h+='<div class="empty-state" style="margin:4px 0;text-align:left;font-size:11px;color:#94a3b8">'+T`No table notes attached`+'</div>';
  }
  h+='</div>';

  el.innerHTML=h;
  // single click = locate (pan+flash), consistent with the list; double-click to focus
  el.querySelectorAll('[data-goto]').forEach(a=>{
    a.addEventListener('click',()=>locateTable(a.dataset.goto));
    a.addEventListener('dblclick',()=>focusTable(a.dataset.goto));
  });
  // not-in-view targets: click to pull them into the diagram
  el.querySelectorAll('[data-add]').forEach(a=>a.addEventListener('click',()=>addTables([a.dataset.add])));
  wireNoteActions(el);
  el.querySelector('#btn-add-table-note')?.addEventListener('click', e=>{
    e.stopPropagation();
    const tbl=e.currentTarget.getAttribute('data-add-note-table');
    openNoteModal({scope:'table', table:tbl, text:''});
  });
}
function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
// esc(), plus wrapping wordMatcher matches in a <mark> — get every match
// range first (works for both substring and regex mode, including
// variable-length regex matches), then esc() each fragment individually
// and rejoin. Never regex-replace inside already-escaped HTML (a query
// like "quot" or "amp" would then match inside an entity).
function escMark(s){
  s=String(s);
  if(!wordMatcher) return esc(s);
  const ranges=wordMatcher.ranges(s);
  if(!ranges.length) return esc(s);
  let out='', i=0;
  ranges.forEach(([a,b])=>{
    out+=esc(s.slice(i,a))+'<mark class="word-mark">'+esc(s.slice(a,b))+'</mark>';
    i=b;
  });
  return out+esc(s.slice(i));
}

// ── Notes (notes Phase 1) ────────────────────────────────────────────────
// Every note field is plain text — rendered via innerHTML but always passed
// through esc()/escMark(), same discipline as every other DATA field above.
// Link URLs are validated to http(s)-only at config-load time (config.py); no
// Markdown/raw-HTML rendering is ever done here.
let noteIdCounter = 1;
function ensureNoteId(n) {
  if (!n.id) n.id = 'note_' + (noteIdCounter++) + '_' + Math.random().toString(36).substr(2, 6);
  return n.id;
}
function noteLinksHtml(links){
  if(!links || !links.length) return '';
  return '<div class="note-links">' + links.map(l=>
    `<a href="${esc(l.url)}" target="_blank" rel="noopener noreferrer">${escMark(l.label||l.url)}</a>`
  ).join('') + '</div>';
}
function noteBlockHtml(n){
  const nid = ensureNoteId(n);
  const ttl = n.title ? `<div class="note-title">${escMark(n.title)}</div>` : '';
  const actions = DIFF ? '' : `<div style="display:flex;gap:8px;margin-top:4px;font-size:11px">
    <a data-note-edit="${esc(nid)}" style="cursor:pointer;color:#2563eb;font-weight:600;text-decoration:none">✏️ ${T`Edit`}</a>
    <a data-note-delete="${esc(nid)}" style="cursor:pointer;color:#dc2626;font-weight:600;text-decoration:none">🗑 ${T`Delete`}</a>
  </div>`;
  return `<div class="note-entry" data-note-id="${esc(nid)}">${ttl}<div class="note-text">${escMark(n.text)}</div>${noteLinksHtml(n.links)}${actions}</div>`;
}
// Mirrors the Python resolve_and_validate_notes identity fields exactly —
// never re-derive relation identity from scratch in JS (association_key is
// the single source of truth; Python already resolved each relation note to
// one specific association before it ever reached DATA).
function relNoteMatches(n, srcTable, a){
  return n.scope==='relation' && n.source_table===srcTable && n.target===a.target
      && n.type===a.type && n.name===a.name
      && (n.foreign_key ?? null) === (a.foreign_key ?? null)
      && (n.through ?? null) === (a.through ?? null)
      && !!n.polymorphic === !!a.polymorphic;
}
// Aggregate a note's searchable text (title/text/link labels/target names) so
// the left-pane filter and the global-note search banner can match on it.
function noteText(n){
  return [n.title, n.text, ...(n.links||[]).map(l=>l.label), n.table, n.target, n.source_table]
    .filter(Boolean).join(' ');
}
// Human-facing note text for display and for seeding the inline editor: just
// the prose a person actually wrote (title + body). Never link labels, table,
// target, or source_table — those exist in noteText() so search can match on
// them, not to be shown as the note or re-saved as if they were its body.
function noteDisplayText(n){
  return [n.title, n.text].filter(Boolean).join(' — ');
}
// Notes attached to table `t`: its own table notes, plus relation notes whose
// source_table is `t` (the side the note's association lives on — mirrors the
// right-pane Associations list, which is keyed the same way). Shared by
// renderTableList (left-pane note-hit badge) and wordHit (toolbar Highlight),
// so both search boxes agree on which notes belong to which table.
function notesForTable(t){
  return NOTES.filter(n =>
    (n.scope==='table' && n.table===t) || (n.scope==='relation' && n.source_table===t));
}
function notesForColumn(t, colName){
  return NOTES.filter(n => n.scope==='relation' && n.source_table===t && n.foreign_key===colName);
}
function renderGlobalNotes(){
  const box=document.getElementById('legend-notes');
  if(!box) return;
  const gs=NOTES.filter(n=>n.scope==='global');
  if(!gs.length){ box.innerHTML=''; box.style.display='none'; return; }
  box.style.display='';
  box.innerHTML='<div class="lgn-title">'+T`Design notes`+'</div>'+gs.map(noteBlockHtml).join('');
  wireNoteActions(box);
}

// ── Multi-select: align / distribute panel ─────────────────────────────────
function renderMultiSelectDetails(el){
  const names=[...selectedTables].filter(t=>DATA.tables[t]).sort();
  const canAlign=selectedPositioned().length>=2;
  const canDist=selectedPositioned().length>=3;
  let h=`<div class="detail-name">${T`${names.length} tables selected`}</div>`;
  h+='<div class="sec-title">'+T`Align`+'</div><div class="msel-btns">'
    +`<button class="diag-btn" data-align="left" ${canAlign?'':'disabled'} title="${T`Align left edges`}">⇤ ${T`Left`}</button>`
    +`<button class="diag-btn" data-align="right" ${canAlign?'':'disabled'} title="${T`Align right edges`}">⇥ ${T`Right`}</button>`
    +`<button class="diag-btn" data-align="top" ${canAlign?'':'disabled'} title="${T`Align top edges`}">⇡ ${T`Top`}</button>`
    +`<button class="diag-btn" data-align="bottom" ${canAlign?'':'disabled'} title="${T`Align bottom edges`}">⇣ ${T`Bottom`}</button>`
    +`<button class="diag-btn" data-align="hcenter" ${canAlign?'':'disabled'} title="${T`Align horizontal centers`}">↔ ${T`Center`}</button>`
    +`<button class="diag-btn" data-align="vcenter" ${canAlign?'':'disabled'} title="${T`Align vertical centers`}">↕ ${T`Middle`}</button>`
    +'</div>';
  h+='<div class="sec-title">'+T`Distribute`+'</div><div class="msel-btns">'
    +`<button class="diag-btn" data-dist="h" ${canDist?'':'disabled'} title="${T`Distribute horizontally — equalize the gaps`}">⇔ ${T`Horiz.`}</button>`
    +`<button class="diag-btn" data-dist="v" ${canDist?'':'disabled'} title="${T`Distribute vertically — equalize the gaps`}">⇕ ${T`Vert.`}</button>`
    +'</div>';
  h+='<div class="sec-title">'+T`Selected`+'</div><div class="msel-list">';
  names.forEach(t=>{
    h+=`<div class="msel-chip"><span class="msel-cn">${esc(t)}</span>`
      +`<button class="msel-remove" data-remove="${esc(t)}" title="${T`Remove from selection`}">✕</button></div>`;
  });
  h+='</div>';
  el.innerHTML=h;
  el.querySelectorAll('[data-align]').forEach(b=>b.addEventListener('click',()=>alignSelection(b.dataset.align)));
  el.querySelectorAll('[data-dist]').forEach(b=>b.addEventListener('click',()=>distributeSelection(b.dataset.dist)));
  el.querySelectorAll('[data-remove]').forEach(b=>b.addEventListener('click',()=>{
    const t=b.dataset.remove;
    selectedTables.delete(t);
    if(selectionAnchor===t) selectionAnchor=[...selectedTables].pop()??null;
    refreshSelectionUI();
  }));
}

// members of the current selection that are actually on the canvas (have a laid-out position)
function selectedPositioned(){
  return [...selectedTables].filter(t=>nodePos[t]&&(nodeSize[t]||calcSize(t)));
}

// ── Layout undo/redo ─────────────────────────────────────────────────────
function snapshotPos(){
  const snap={ __autoLayout: autoLayout };
  Object.keys(nodePos).forEach(k=>{ snap[k]={...nodePos[k]}; });
  return snap;
}
function restorePos(snap){
  Object.keys(nodePos).forEach(k=>delete nodePos[k]);
  if(snap && typeof snap.__autoLayout === 'boolean' && autoLayout !== snap.__autoLayout){
    autoLayout = snap.__autoLayout;
    saveState();
    const btn = document.getElementById('btn-autolayout');
    if(btn) btn.classList.toggle('active', autoLayout);
  }
  Object.keys(snap).forEach(k=>{
    if(k !== '__autoLayout') nodePos[k]={...snap[k]};
  });
}
// call *before* mutating nodePos
function pushUndoSnapshot(){
  undoStack.push(snapshotPos());
  if(undoStack.length>UNDO_LIMIT) undoStack.shift();
  redoStack=[]; // a fresh action invalidates the redo branch
  updateUndoRedoUI();
}
function doUndo(){
  if(!undoStack.length){ showToast(T`Nothing to undo`); return; }
  redoStack.push(snapshotPos());
  restorePos(undoStack.pop());
  updateUndoRedoUI();
  renderDiagram(); // redraw from the restored positions; keep pan/zoom as-is
  showToast(T`Undid layout change`);
}
function doRedo(){
  if(!redoStack.length){ showToast(T`Nothing to redo`); return; }
  undoStack.push(snapshotPos());
  restorePos(redoStack.pop());
  updateUndoRedoUI();
  renderDiagram();
  showToast(T`Redid layout change`);
}
function updateUndoRedoUI(){
  const u=document.getElementById('btn-undo'), r=document.getElementById('btn-redo');
  if(u) u.disabled=!undoStack.length;
  if(r) r.disabled=!redoStack.length;
}
// a snapshot's nodePos only makes sense for the mode/table-set it was taken
// in — entering/leaving/switching focus (and loading a saved view) all
// wholesale-replace nodePos with an unrelated coordinate space, so an undo
// stack built up in one of them is meaningless (and actively corrupting:
// restoring it drops nodes or scrambles positions) in another
function clearUndoStacks(){
  undoStack=[]; redoStack=[];
  updateUndoRedoUI();
}

// redraw from the mutated nodePos without relaying out or moving the viewport
// (same "just redraw" spirit as the drag-mouseup path — no auto-tidy relayout)
function afterManualReposition(){
  renderDiagram();
  updateEdgeHighlight();
}

// Displayed-table pairs that overlap right now and involve one of `moved` —
// the only pairs a reposition of `moved` can create or clear. Keys are the
// two names sorted and joined, so a before/after pair of sets can be diffed
// directly (and a moved-vs-moved pair recorded from both ends collapses).
function overlapPairsWith(moved){
  const out=new Set(), all=getDisplayTables();
  moved.forEach(a=>{
    const pa=nodePos[a]; if(!pa) return;
    const sa=nodeSize[a]||calcSize(a);
    all.forEach(b=>{
      if(a===b) return;
      const pb=nodePos[b]; if(!pb) return;
      const sb=nodeSize[b]||calcSize(b);
      if(Math.abs(pa.x-pb.x)<(sa.w+sb.w)/2 && Math.abs(pa.y-pb.y)<(sa.h+sb.h)/2)
        out.add(a<b ? `${a}\u0000${b}` : `${b}\u0000${a}`);
    });
  });
  return out;
}

// Align/Distribute do exactly what they promise, and — as in every design
// tool — that can legitimately land tables on top of each other (aligning a
// row's left edges stacks it). So the operation is never refused for
// overlapping; unlike Distribute's impossible case, nothing about the
// contract is broken. But an ER node hides real content when covered and
// there is no z-order control to dig it back out, so an overlap this
// operation just created is named in the toast and flashed on the canvas
// instead of happening silently. Overlaps that were already there are not
// reported — they aren't news, and re-reporting them would train the user
// to ignore the message.
function reportRepositionOverlaps(msg, moved, before){
  const fresh=[...overlapPairsWith(moved)].filter(k=>!before.has(k));
  if(!fresh.length){ showToast(msg); return; }
  const names=new Set();
  fresh.forEach(k=>k.split('\u0000').forEach(n=>names.add(n)));
  names.forEach(flashNode);
  showToast(T`${msg} — ${names.size} now overlap (Undo to revert)`);
}

function alignSelection(mode){
  const ts=selectedPositioned();
  if(ts.length<2) return;
  const overlapsBefore=overlapPairsWith(ts);
  pushUndoSnapshot();
  const boxes=ts.map(t=>{
    const p=nodePos[t], s=nodeSize[t]||calcSize(t);
    return {t, x0:p.x-s.w/2, y0:p.y-s.h/2, x1:p.x+s.w/2, y1:p.y+s.h/2};
  });
  if(mode==='left'){
    const x0=Math.min(...boxes.map(b=>b.x0));
    boxes.forEach(b=>{ nodePos[b.t].x=x0+(b.x1-b.x0)/2; });
  } else if(mode==='right'){
    const x1=Math.max(...boxes.map(b=>b.x1));
    boxes.forEach(b=>{ nodePos[b.t].x=x1-(b.x1-b.x0)/2; });
  } else if(mode==='top'){
    const y0=Math.min(...boxes.map(b=>b.y0));
    boxes.forEach(b=>{ nodePos[b.t].y=y0+(b.y1-b.y0)/2; });
  } else if(mode==='bottom'){
    const y1=Math.max(...boxes.map(b=>b.y1));
    boxes.forEach(b=>{ nodePos[b.t].y=y1-(b.y1-b.y0)/2; });
  } else if(mode==='hcenter'){
    const cx=(Math.min(...boxes.map(b=>b.x0))+Math.max(...boxes.map(b=>b.x1)))/2;
    boxes.forEach(b=>{ nodePos[b.t].x=cx; });
  } else if(mode==='vcenter'){
    const cy=(Math.min(...boxes.map(b=>b.y0))+Math.max(...boxes.map(b=>b.y1)))/2;
    boxes.forEach(b=>{ nodePos[b.t].y=cy; });
  }
  afterManualReposition();
  reportRepositionOverlaps(T`Aligned ${ts.length} tables`, ts, overlapsBefore);
}

// keeps the two outermost members fixed, equalizes the edge-to-edge gaps
// between the rest (equal centers would look wrong given varying node sizes)
function distributeSelection(axis){
  const ts=selectedPositioned();
  if(ts.length<3) return;
  const key=axis==='h'?'x':'y', dim=axis==='h'?'w':'h';
  const items=ts.map(t=>{
    const s=nodeSize[t]||calcSize(t);
    return {t, half:s[dim]/2, c:nodePos[t][key]};
  }).sort((a,b)=>a.c-b.c);
  const first=items[0], last=items[items.length-1];
  const totalSpan=(last.c+last.half)-(first.c-first.half);
  const totalSize=items.reduce((s,it)=>s+it.half*2,0);
  // The promise (UI + manual) is that the two outermost tables stay put and
  // only the gaps between them are equalized. When the nodes are collectively
  // wider than that span there is no such arrangement: packing them anyway
  // would keep the near end fixed and shove the far one outward, silently
  // breaking the contract. Do nothing instead — no move, no undo entry.
  if(totalSize>totalSpan){ showToast(T`Not enough space to distribute without overlap`); return; }
  const gap=(totalSpan-totalSize)/(items.length-1);
  // equalizing the gaps can still slide a member onto an unselected table
  // off to the side, even though the selection itself now fits
  const overlapsBefore=overlapPairsWith(ts);
  pushUndoSnapshot();
  let edge=first.c-first.half;
  items.forEach(it=>{
    nodePos[it.t][key]=edge+it.half;
    edge+=it.half*2+gap;
  });
  afterManualReposition();
  reportRepositionOverlaps(T`Distributed ${ts.length} tables`, ts, overlapsBefore);
}

// ── Toast ─────────────────────────────────────────────────────────────────
let toastTimer;
function showToast(msg){
  const el=document.getElementById('toast');
  el.textContent=msg; el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>el.classList.remove('show'), 2400);
}

// ── PNG Export ─────────────────────────────────────────────────────────────
// Inline CSS for SVG export (classes won't resolve in offscreen canvas)
const EXPORT_CSS = `
.grp-rect{fill-opacity:.06;stroke-width:1.5;stroke-opacity:.55;pointer-events:none}
.grp-label-bg{fill-opacity:.16;stroke:none}
.grp-label-text{fill:#1e293b;font-size:11px;font-weight:700;font-family:sans-serif}
.er-node .n-shadow{fill:rgba(0,0,0,.07)}
.er-node .n-bg{fill:#fff;stroke:#cbd5e1;stroke-width:1}
.er-node.sel .n-bg{stroke:#3b82f6;stroke-width:2}
.er-node .n-hdr{fill:#1e293b}
.er-node.ring-1 .n-hdr{fill:#1e3a5f}
.er-node.ring-2 .n-hdr{fill:#374151}
.er-node.ring-3 .n-hdr{fill:#4b5563}
.er-node .n-title{fill:#f8fafc;font-size:12px;font-weight:bold;font-family:monospace}
.er-node .n-title .n-logical{font-size:11px;font-weight:normal;opacity:.7}
.er-node .n-title .n-namehit{fill:#f59e0b;opacity:1}
.er-node .n-alt{fill:#f8fafc}
.er-node .n-colhit{fill:#fef3c7}
.er-node.word-hit .n-bg{stroke:#f59e0b;stroke-width:2.5}
.er-node.word-dim{opacity:.45}
.er-node .n-wordhit{fill:#fde68a}
.er-node .n-cn{fill:#1e293b;font-size:11px;font-family:monospace}
.er-node .n-ct{fill:#64748b;font-size:10px;font-family:monospace}
.er-node .n-bpk{fill:#fef08a}.er-node .n-bfk{fill:#bfdbfe}
.er-node .n-tpk{fill:#713f12;font-size:9px;font-weight:bold}
.er-node .n-tfk{fill:#1e3a5f;font-size:9px;font-weight:bold}
.er-node .n-more{fill:#94a3b8;font-size:10px}
.er-node .n-mode{display:none}
.er-node.auto .n-hdr{fill:#64748b}
.er-node.auto .n-bg{stroke-dasharray:5 3}
.er-node.kept .n-hdr{fill:#52606d}
.er-node.kept .n-bg{stroke-dasharray:2 2}
.er-node .n-root{fill:#4ade80;font-size:11px;font-weight:bold}
.er-node .n-sctrack{fill:#e2e8f0}
.er-node .n-scthumb{fill:#94a3b8}
.er-edge path{fill:none;stroke:#64748b;stroke-width:1.5;opacity:.75}
.er-edge.t-nn path{stroke-dasharray:6 3}
.er-edge.inf path{opacity:.4;stroke-dasharray:2 4}
.er-edge.hl path{stroke:#2563eb;stroke-width:2;opacity:1}
.er-edge.hl .e-ltxt{fill:#2563eb}
.er-edge .e-lbg{fill:white;opacity:.88}
.er-edge .e-ltxt{font-size:10px;font-family:sans-serif;fill:#64748b}
.er-node .n-diffrow{fill-opacity:.22}
.er-node .n-diffrow.d-added{fill:#22c55e}.er-node .n-diffrow.d-removed{fill:#ef4444}.er-node .n-diffrow.d-changed{fill:#f59e0b}
.er-node .n-cn.d-removed{text-decoration:line-through}
.er-node.d-added .n-bg{stroke:#16a34a;stroke-width:2}.er-node.d-removed .n-bg{stroke:#dc2626;stroke-width:2;stroke-dasharray:5 3}.er-node.d-changed .n-bg{stroke:#d97706;stroke-width:2}
.n-mark circle{stroke:#fff;stroke-width:1.5}
.n-mark text{fill:#fff;font-size:12px;font-weight:bold;font-family:sans-serif}
.n-mark.d-added circle{fill:#16a34a}.n-mark.d-removed circle{fill:#dc2626}.n-mark.d-changed circle{fill:#d97706}
.n-mark.lint-warning circle{fill:#d97706}.n-mark.lint-info circle{fill:#64748b}
.er-edge.d-added path{stroke:#16a34a;stroke-width:2;opacity:1}.er-edge.d-removed path{stroke:#dc2626;stroke-width:2;stroke-dasharray:6 4;opacity:.9}.er-edge.d-changed path{stroke:#d97706;stroke-width:2;opacity:1}
`;

function buildExportSvg(){
  const tables=getDisplayTables();
  if(!tables.length){showToast(T`No tables are displayed`);return null;}

  let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity;
  tables.forEach(name=>{
    const p=nodePos[name],s=nodeSize[name];
    if(!p||!s) return;
    x0=Math.min(x0,p.x-s.w/2-24); y0=Math.min(y0,p.y-s.h/2-24);
    x1=Math.max(x1,p.x+s.w/2+24); y1=Math.max(y1,p.y+s.h/2+24);
  });
  if(!isFinite(x0)){showToast(T`Export failed`);return null;}
  // group frames (groups Phase 1) extend past their member nodes' own bbox —
  // by GROUP_PAD for the rounded frame, and by an unbounded amount for a title
  // chip whose text is wider than its members. Measuring the live group-layer's
  // own getBBox() captures BOTH exactly (frames + chips as actually rendered),
  // where groupFrameBBox() alone knows only the member nodes and would clip a
  // long title (Codex re-review #1). Skipped when groups are hidden — the layer
  // is then empty, matching its empty clone in the export.
  if(showGroups){
    const gl=document.getElementById('group-layer');
    if(gl && gl.childNodes.length){
      const b=gl.getBBox();
      x0=Math.min(x0,b.x); y0=Math.min(y0,b.y);
      x1=Math.max(x1,b.x+b.width); y1=Math.max(y1,b.y+b.height);
    }
  }
  const vw=x1-x0, vh=y1-y0;

  const exportSvg=document.createElementNS(NS,'svg');
  exportSvg.setAttribute('xmlns',NS);
  exportSvg.setAttribute('width',Math.ceil(vw)); exportSvg.setAttribute('height',Math.ceil(vh));
  exportSvg.setAttribute('viewBox',`${x0} ${y0} ${vw} ${vh}`);

  // Embed CSS. Deliberately reads the export-only checkboxes/mode, not
  // the live showEdgeLabels/nameMode — independent by design (see
  // exportOptLabels' declaration comment). Same shape as the live view's
  // body.namemode-* rules, just scoped to this export's own <style> since
  // there's no <body> in an exported SVG to hang a class off of.
  const styleEl=document.createElementNS(NS,'style');
  styleEl.textContent=EXPORT_CSS
    +(exportOptLabels?'':'.e-lbg,.e-ltxt{display:none}')
    +(exportOptRoots?'':'.n-root{display:none}')
    +(exportNameMode===1?'.n-logical,.n-paren{display:none}':
      exportNameMode===2?'.er-node.has-logical .n-physical,.er-node.has-logical .n-paren{display:none}':'');
  exportSvg.appendChild(styleEl);

  // Embed arrowhead markers
  const defsClone=document.querySelector('#er-svg defs').cloneNode(true);
  exportSvg.appendChild(defsClone);

  // Embed diagram content (deep clone). The live er-main carries the screen
  // pan/zoom transform — strip it, the viewBox already frames the diagram.
  const mainClone=erMain.cloneNode(true);
  mainClone.removeAttribute('transform');
  // strip transient selection state — the shared image should be neutral.
  // Deliberately NOT stripping word-hit/word-dim/n-wordhit here — the
  // toolbar Highlight search is meant to survive into exports (the whole
  // point is pasting a highlighted diagram into a doc), unlike selection.
  mainClone.querySelectorAll('.sel,.hl').forEach(el=>el.classList.remove('sel','hl'));
  mainClone.querySelectorAll('path').forEach(p=>{
    ['marker-start','marker-end'].forEach(a=>{
      const v=p.getAttribute(a); if(v) p.setAttribute(a, v.replace('-hl)',')'));
    });
  });
  exportSvg.appendChild(mainClone);

  return {svg:exportSvg, vw, vh};
}

// Shared by every text-markup export (SVG source, Mermaid, PlantUML) — each
// format below is a small "build the text" function plus a copy/download
// pair built on these, the same copy-vs-download split PNG already has
// (exportToPNG copies, downloadPNGFile downloads). Copying still falls back
// to a download on failure (clipboard unsupported/denied) — same as PNG —
// but on success it does NOT also download, now that there's a dedicated
// button for that.
function downloadTextFile(text, filename, mimetype, successMsg){
  const url=URL.createObjectURL(new Blob([text],{type:`${mimetype};charset=utf-8`}));
  const a=document.createElement('a');
  a.href=url; a.download=filename; a.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
  showToast(successMsg);
}
function copyTextToClipboard(text, successMsg, onFail){
  if(navigator.clipboard?.writeText){
    navigator.clipboard.writeText(text).then(()=>showToast(successMsg)).catch(onFail);
  } else onFail();
}

function buildSVGText(){
  const built=buildExportSvg();
  return built ? new XMLSerializer().serializeToString(built.svg) : null;
}
function exportToSVG(){
  const text=buildSVGText();
  if(text==null) return;
  downloadTextFile(text, 'erd.svg', 'image/svg+xml', T`Downloaded ${'erd.svg'} ✓`);
}
function copySVGToClipboard(){
  const text=buildSVGText();
  if(text==null) return;
  copyTextToClipboard(text, T`Copied SVG markup ✓`,
    ()=>downloadTextFile(text, 'erd.svg', 'image/svg+xml', T`Downloaded ${'erd.svg'} ✓`));
}

// Mermaid erDiagram markup (paste straight into READMEs / PRs)
function buildMermaidText(){
  const tables=getDisplayTables();
  if(!tables.length){showToast(T`No tables are displayed`);return null;}
  const lines=['erDiagram'];
  getDisplayEdges(tables).forEach(e=>{
    const card=edgeCard(e);
    let a=e.source, b=e.target, rel;
    if(card.kind==='nn'){ rel='}o--o{'; }
    else if(card.kind==='11'){ rel='||--||'; }
    else { rel='||--o{'; if(card.many===e.source){ a=e.target; b=e.source; } }
    const label=(e.assocs[0]?.name||'').replace(/"/g,"'");
    lines.push(`    ${a} ${rel} ${b} : "${label}"`);
  });
  tables.forEach(t=>{
    lines.push(`    ${t} {`);
    (DATA.tables[t]?.columns||[]).forEach(c=>{
      if(!/^\w+$/.test(c.name)) return; // skip pseudo-columns from expression indexes
      const key=c.primary?' PK':isFkCol(t, c.name)?' FK':'';
      lines.push(`        ${c.type||'string'} ${c.name}${key}`);
    });
    lines.push('    }');
  });
  return lines.join('\n');
}
function exportToMermaid(){
  const text=buildMermaidText();
  if(text==null) return;
  copyTextToClipboard(text, T`Copied ${'Mermaid'} markup ✓ (${getDisplayTables().length} tables)`,
    ()=>downloadTextFile(text, 'erd.mmd', 'text/plain', T`Downloaded ${'erd.mmd'} ✓`));
}
function downloadMermaidFile(){
  const text=buildMermaidText();
  if(text==null) return;
  downloadTextFile(text, 'erd.mmd', 'text/plain', T`Downloaded ${'erd.mmd'} ✓`);
}

// PlantUML entity-relationship markup (paste into any PlantUML renderer).
// Same shape as buildMermaidText above — edgeCard()'s three kinds map 1:1
// onto PlantUML's own crow's-foot tokens, so the branch-and-swap logic is
// identical; only the token spellings and entity-block syntax differ.
function buildPlantUMLText(){
  const tables=getDisplayTables();
  if(!tables.length){showToast(T`No tables are displayed`);return null;}
  const lines=['@startuml','hide circle','skinparam linetype ortho',''];
  // PlantUML identifiers (used both as the entity's own alias and in every
  // relationship line referencing it) must themselves be \w+ — a table
  // name that already fails that test can't just declare itself as its
  // own alias (still broken), and relationship lines must use the SAME
  // sanitized identifier, not the raw name, or they refer to an entity
  // that was never declared
  const aliasOf=t=>/^\w+$/.test(t)?t:t.replace(/\W/g,'_');
  tables.forEach(t=>{
    const lg=logicalName(t).replace(/"/g,"'"); // comments are free text; " would break the quoted display name
    const alias=aliasOf(t);
    const needsAlias=lg || alias!==t;
    lines.push(needsAlias ? `entity "${t}${lg?`（${lg}）`:''}" as ${alias} {` : `entity ${alias} {`);
    const cols=(DATA.tables[t]?.columns||[]).filter(c=>/^\w+$/.test(c.name)); // skip pseudo-columns from expression indexes
    const pk=cols.filter(c=>c.primary), rest=cols.filter(c=>!c.primary);
    pk.forEach(c=>lines.push(`  * ${c.name} : ${c.type||'string'} <<PK>>`));
    if(pk.length && rest.length) lines.push('  --');
    rest.forEach(c=>{
      const mark=c.nullable?'':'* ';
      const fk=isFkCol(t, c.name)?' <<FK>>':'';
      lines.push(`  ${mark}${c.name} : ${c.type||'string'}${fk}`);
    });
    lines.push('}', '');
  });
  getDisplayEdges(tables).forEach(e=>{
    const card=edgeCard(e);
    let a=e.source, b=e.target, rel;
    if(card.kind==='nn'){ rel='}o--o{'; }
    else if(card.kind==='11'){ rel='||--||'; }
    else { rel='||--o{'; if(card.many===e.source){ a=e.target; b=e.source; } }
    const label=(e.assocs[0]?.name||'').replace(/"/g,"'");
    lines.push(label ? `${aliasOf(a)} ${rel} ${aliasOf(b)} : ${label}` : `${aliasOf(a)} ${rel} ${aliasOf(b)}`);
  });
  lines.push('@enduml');
  return lines.join('\n');
}
function exportToPlantUML(){
  const text=buildPlantUMLText();
  if(text==null) return;
  copyTextToClipboard(text, T`Copied ${'PlantUML'} markup ✓ (${getDisplayTables().length} tables)`,
    ()=>downloadTextFile(text, 'erd.puml', 'text/plain', T`Downloaded ${'erd.puml'} ✓`));
}
function downloadPlantUMLFile(){
  const text=buildPlantUMLText();
  if(text==null) return;
  downloadTextFile(text, 'erd.puml', 'text/plain', T`Downloaded ${'erd.puml'} ✓`);
}

// DBML markup (paste straight into dbdiagram.io)
function buildDBMLText(){
  const tables=getDisplayTables();
  if(!tables.length){showToast(T`No tables are displayed`);return null;}
  const lines=[];
  function dbmlIdent(name){
    if(/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) return name;
    return '"' + name.replace(/"/g, '\\"') + '"';
  }
  function dbmlSq(s){
    return "'" + s.replace(/'/g, "\\'") + "'";
  }
  tables.forEach(t=>{
    const tbl=DATA.tables[t]||{};
    const cols=tbl.columns||[];
    const primaryCols=cols.filter(c=>c.primary).map(c=>c.name);
    const solePkName=primaryCols.length===1 ? primaryCols[0] : null;

    lines.push(`Table ${dbmlIdent(t)} {`);
    cols.forEach(c=>{
      const ctype = c.sql_type || c.type || 'string';
      const opts=[];
      if(solePkName && c.name===solePkName) opts.push('pk');
      if(c.extra && c.extra.toLowerCase().includes('auto_increment')) opts.push('increment');
      if(!c.nullable) opts.push('not null');
      if(c.default!==undefined && c.default!==null && c.default!==''){
        const defStr=String(c.default);
        if(/^-?\d+(\.\d+)?$/.test(defStr)) opts.push(`default: ${defStr}`);
        else opts.push(`default: ${dbmlSq(defStr.replace(/\n/g, ' '))}`);
      }
      const optStr=opts.length ? ` [${opts.join(', ')}]` : '';
      lines.push(`  ${dbmlIdent(c.name)} ${ctype}${optStr}`);
    });

    const indexes = tbl.indexes||[];
    if(primaryCols.length>=2 || indexes.length){
      lines.push('');
      lines.push('  indexes {');
      if(primaryCols.length>=2){
        lines.push(`    (${primaryCols.map(dbmlIdent).join(', ')}) [pk]`);
      }
      indexes.forEach(ix=>{
        const ixCols=(ix.columns||[]).map(dbmlIdent).join(', ');
        const ixOpts=[];
        if(ix.unique) ixOpts.push('unique');
        if(ix.name) ixOpts.push(`name: ${dbmlSq(ix.name)}`);
        const ixOptStr=ixOpts.length ? ` [${ixOpts.join(', ')}]` : '';
        lines.push(`    (${ixCols})${ixOptStr}`);
      });
      lines.push('  }');
    }

    const comment = tbl.comment || logicalName(t);
    if(comment){
      lines.push('');
      if(comment.includes('\n')){
        lines.push(`  Note: '''${comment}'''`);
      } else {
        lines.push(`  Note: ${dbmlSq(comment)}`);
      }
    }
    lines.push('}', '');
  });

  tables.forEach(t=>{
    (DATA.tables[t]?.associations||[]).forEach(a=>{
      if(a.type==='belongs_to' && a.foreign_key && !a.polymorphic){
        const sourceCol=Array.isArray(a.foreign_key)?a.foreign_key[0]:a.foreign_key;
        const targetTable=a.target;
        if(tables.includes(targetTable)){
          const targetCols=DATA.tables[targetTable]?.columns||[];
          const targetPkCols=targetCols.filter(c=>c.primary);
          if(targetPkCols.length===1){
            lines.push(`Ref: ${dbmlIdent(t)}.${dbmlIdent(sourceCol)} > ${dbmlIdent(targetTable)}.${dbmlIdent(targetPkCols[0].name)}`);
          }
        }
      }
    });
  });
  return lines.join('\n');
}
function exportToDBML(){
  const text=buildDBMLText();
  if(text==null) return;
  copyTextToClipboard(text, T`Copied ${'DBML'} markup ✓ (${getDisplayTables().length} tables)`,
    ()=>downloadTextFile(text, 'schema.dbml', 'text/plain', T`Downloaded ${'schema.dbml'} ✓`));
}
function downloadDBMLFile(){
  const text=buildDBMLText();
  if(text==null) return;
  downloadTextFile(text, 'schema.dbml', 'text/plain', T`Downloaded ${'schema.dbml'} ✓`);
}


// Rasterizes the current diagram to a PNG Blob (or null on failure, having
// already shown the relevant toast) — shared by the clipboard-copy and
// explicit-download export actions below.
async function rasterizePNGBlob(){
  const built=buildExportSvg();
  if(!built) return null;
  // browsers cap canvas dimensions (commonly ~16384px/side, tighter on
  // Safari/mobile) — an oversized canvas makes toBlob() silently yield
  // null with no error of its own. Scale down from the ideal 2x rather
  // than fail outright on a large diagram; MAX_DIM is a conservative
  // floor that should be safe everywhere.
  const MAX_DIM=8000;
  const scale=Math.max(0.1, Math.min(2, MAX_DIM/built.vw, MAX_DIM/built.vh));
  const W=Math.ceil(built.vw*scale), H=Math.ceil(built.vh*scale);
  built.svg.setAttribute('width',W); built.svg.setAttribute('height',H);
  const svgStr=new XMLSerializer().serializeToString(built.svg);
  const blob=new Blob([svgStr],{type:'image/svg+xml;charset=utf-8'});
  const url=URL.createObjectURL(blob);

  return new Promise(resolve=>{
    const img=new Image();
    img.onload=()=>{
      try{
        const canvas=document.createElement('canvas');
        canvas.width=W; canvas.height=H;
        const ctx=canvas.getContext('2d');
        ctx.drawImage(img,0,0,W,H); // background stays transparent
        URL.revokeObjectURL(url);
        canvas.toBlob(pngBlob=>{
          if(!pngBlob) showToast(T`Export failed: diagram too large to rasterize — try SVG export instead`);
          resolve(pngBlob);
        },'image/png');
      }catch(err){
        URL.revokeObjectURL(url);
        showToast(T`Export failed: diagram too large to rasterize — try SVG export instead`);
        resolve(null);
      }
    };
    img.onerror=()=>{URL.revokeObjectURL(url);showToast(T`Export failed`);resolve(null);};
    img.src=url;
  });
}

// "PNG — copy to clipboard" menu action: clipboard is the primary intent,
// falling back to a download only when the browser can't write images to
// the clipboard at all (or the user denies the permission prompt) — not a
// substitute for the explicit "download file" action below, which a user
// who *wants* a file (not clipboard) should be able to reach directly
// rather than only by clipboard failing.
async function exportToPNG(){
  const pngBlob=await rasterizePNGBlob();
  if(!pngBlob) return;
  const pngUrl=URL.createObjectURL(pngBlob);
  if(navigator.clipboard?.write){
    navigator.clipboard.write([new ClipboardItem({'image/png':pngBlob})])
      .then(()=>showToast(T`Copied to clipboard ✓`))
      .catch(()=>downloadPNG(pngUrl));
  } else { downloadPNG(pngUrl); }
}

async function downloadPNGFile(){
  const pngBlob=await rasterizePNGBlob();
  if(!pngBlob) return;
  downloadPNG(URL.createObjectURL(pngBlob));
}

function downloadPNG(url){
  const a=document.createElement('a');
  a.href=url; a.download='erd.png'; a.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
  showToast(T`Downloaded ${'erd.png'} ✓`);
}

// ── Pan / zoom ─────────────────────────────────────────────────────────────
// ── Drag snapping ──────────────────────────────────────────────────────────
// While dragging, the node's left/center/right (and top/center/bottom) snap
// to the matching lines of other visible nodes, with a Figma-style guide
// line at the snapped coordinate. Threshold is in screen px so zoom doesn't
// change the feel. Hold Alt to disable.
const SNAP_PX=6;
function snapToNodes(name, x, y, guides, exclude){
  exclude = exclude || new Set([name]);
  const sz=nodeSize[name]||{w:160,h:100};
  const th=SNAP_PX/vs;
  const myX=[x-sz.w/2, x, x+sz.w/2], myY=[y-sz.h/2, y, y+sz.h/2];
  let dx=th, dy=th, bx=null, by=null, gx=0, gy=0, tx=null, ty=null;
  getDisplayTables().forEach(t=>{
    if(exclude.has(t)) return;
    const p=nodePos[t]; if(!p) return;
    const s=nodeSize[t]||{w:160,h:100};
    const cxs=[p.x-s.w/2, p.x, p.x+s.w/2], cys=[p.y-s.h/2, p.y, p.y+s.h/2];
    for(const c of cxs) for(const m of myX){
      const d=Math.abs(c-m);
      if(d<dx){ dx=d; bx=x+(c-m); gx=c; tx=t; }
    }
    for(const c of cys) for(const m of myY){
      const d=Math.abs(c-m);
      if(d<dy){ dy=d; by=y+(c-m); gy=c; ty=t; }
    }
  });
  if(bx!==null) guides.push({dir:'v', at:gx, a:name, b:tx});
  if(by!==null) guides.push({dir:'h', at:gy, a:name, b:ty});
  return {x:bx??x, y:by??y};
}

function drawSnapGuides(guides){
  let gl=document.getElementById('guide-layer');
  if(!guides.length){ if(gl) gl.innerHTML=''; return; }
  if(!gl){ gl=svgEl('g',{id:'guide-layer'}); erMain.appendChild(gl); }
  gl.innerHTML='';
  const box=n=>{
    const p=nodePos[n], s=nodeSize[n]||{w:160,h:100};
    return p ? {x0:p.x-s.w/2, y0:p.y-s.h/2, x1:p.x+s.w/2, y1:p.y+s.h/2} : null;
  };
  guides.forEach(g=>{
    const A=box(g.a), B=box(g.b);
    if(!A||!B) return;
    const at=g.dir==='v'
      ? {x1:g.at, x2:g.at, y1:Math.min(A.y0,B.y0)-20, y2:Math.max(A.y1,B.y1)+20}
      : {y1:g.at, y2:g.at, x1:Math.min(A.x0,B.x0)-20, x2:Math.max(A.x1,B.x1)+20};
    gl.appendChild(svgEl('line', {...at, class:'snap-guide'}));
  });
}

function drawMarquee(a,b){
  let gl=document.getElementById('marquee-layer');
  if(!a||!b){ if(gl) gl.innerHTML=''; return; }
  if(!gl){ gl=svgEl('g',{id:'marquee-layer'}); erMain.appendChild(gl); }
  gl.innerHTML='';
  const x=Math.min(a.x,b.x), y=Math.min(a.y,b.y), w=Math.abs(b.x-a.x), h=Math.abs(b.y-a.y);
  gl.appendChild(svgEl('rect',{x,y,width:w,height:h,class:'marquee-rect'}));
}

svg.addEventListener('mousedown', e=>{
  if(e.button!==0||isDragging) return;
  // shift-drag on empty canvas = rubber-band select, same modifier as
  // shift-click's "add to selection" on a node — plain drag still pans
  if(e.shiftKey){
    isMarqueeSelecting=true;
    marqueeStart=svgPt(e.clientX,e.clientY);
    marqueeStartCX=e.clientX; marqueeStartCY=e.clientY;
    return;
  }
  isPanning=true; panSX=e.clientX; panSY=e.clientY; panVX=vx; panVY=vy;
  svg.classList.add('panning');
});
window.addEventListener('mousemove', e=>{
  if(isDragging&&dragName){
    // sub-3px jitter is a click, not a drag
    if(!dragMoved && Math.hypot(e.clientX-dragCX, e.clientY-dragCY) < 3) return;
    const pt=svgPt(e.clientX,e.clientY);
    let nx=pt.x-dragOX, ny=pt.y-dragOY;
    const guides=[];
    // a whole-group drag (§5.4) has no single "anchor" node to snap against
    // — same no-snap treatment as holding Alt during an ordinary node drag
    if(!e.altKey && !dragIsGroup){
      const sp=snapToNodes(dragName, nx, ny, guides, dragSet);
      nx=sp.x; ny=sp.y;
    }
    drawSnapGuides(guides);
    const start=dragGroupStart[dragName]||{x:nx,y:ny};
    const ddx=nx-start.x, ddy=ny-start.y;
    dragSet.forEach(t=>{
      const s0=dragGroupStart[t]; if(!s0) return;
      nodePos[t]={x:s0.x+ddx, y:s0.y+ddy};
    });
    dragMoved=true;
    dragSet.forEach(t=>{
      document.querySelectorAll(`.er-node[data-name="${CSS.escape(t)}"]`).forEach(el=>{
        const sz=nodeSize[t]||{w:160,h:100};
        const p=nodePos[t];
        el.setAttribute('transform',`translate(${p.x-sz.w/2},${p.y-sz.h/2})`);
      });
    });
    const eL=document.getElementById('edge-layer');
    // only re-route edges whose endpoint actually moved — the rest of the
    // diagram's edges are untouched by this drag, and re-running the edge
    // obstacle search for all of them on every mousemove is the main cost
    // of dragging on a diagram with many edges. A full, guaranteed-correct
    // redraw still happens once on mouseup.
    if(eL && dragEdgeCache){
      dragEdgeCache.forEach(e2=>{
        if(!dragSet.has(e2.source) && !dragSet.has(e2.target)) return;
        eL.querySelectorAll(`[data-source="${CSS.escape(e2.source)}"][data-target="${CSS.escape(e2.target)}"]`)
          .forEach(el=>el.remove());
        drawEdge(eL, e2);
      });
      updateEdgeHighlight();
    }
    updateGroupFrames(); // group frames track their members live, same as edges above
    return;
  }
  if(isMarqueeSelecting){
    drawMarquee(marqueeStart, svgPt(e.clientX,e.clientY));
    return;
  }
  if(!isPanning) return;
  vx=panVX+(e.clientX-panSX); vy=panVY+(e.clientY-panSY);
  setTransform();
});
window.addEventListener('mouseup', e=>{
  if(isDragging){
    isDragging=false; dragName=null;
    if(dragMoved && dragUndoSnapshot){
      undoStack.push(dragUndoSnapshot);
      if(undoStack.length>UNDO_LIMIT) undoStack.shift();
      redoStack=[];
      updateUndoRedoUI();
    }
    dragUndoSnapshot=null;
    const moved=dragSet;
    dragSet=new Set(); dragGroupStart={}; dragEdgeCache=null; dragIsGroup=false;
    // dragMoved stays set: the click event fires after mouseup and must see it.
    // If no click follows (released outside the node/window), clear it on the
    // next task so it can't swallow a later legitimate click.
    setTimeout(()=>{ dragMoved=false; }, 0);
    svg.classList.remove('node-drag');
    drawSnapGuides([]);
    const eL=document.getElementById('edge-layer');
    if(eL){eL.innerHTML='';edgeObstacles=getDisplayTables();drawAllEdges(eL,getDisplayEdges(edgeObstacles),moved);updateEdgeHighlight();}
    updateGroupFrames(); // full, guaranteed-correct redraw once, same as edges above
    return;
  }
  if(isMarqueeSelecting){
    isMarqueeSelecting=false;
    const cur=svgPt(e.clientX,e.clientY);
    const x0=Math.min(marqueeStart.x,cur.x), x1=Math.max(marqueeStart.x,cur.x);
    const y0=Math.min(marqueeStart.y,cur.y), y1=Math.max(marqueeStart.y,cur.y);
    // require an actual drag (not just a shift-click) before touching the
    // selection — same 3px-of-client-pixels threshold dragMoved uses
    // (checking world-space extent instead would make the threshold
    // zoom-dependent: too twitchy zoomed out, too strict zoomed in)
    if(Math.hypot(e.clientX-marqueeStartCX, e.clientY-marqueeStartCY)>=3){
      getDisplayTables().forEach(t=>{
        const p=nodePos[t], s=nodeSize[t]||calcSize(t);
        if(!p) return;
        const nx0=p.x-s.w/2, nx1=p.x+s.w/2, ny0=p.y-s.h/2, ny1=p.y+s.h/2;
        if(nx1>=x0 && nx0<=x1 && ny1>=y0 && ny0<=y1){ // intersects the marquee
          selectedTables.add(t);
          selectionAnchor=t;
        }
      });
      refreshSelectionUI();
      marqueeJustSelected=true;
      setTimeout(()=>{ marqueeJustSelected=false; }, 0);
    }
    marqueeStart=null;
    drawMarquee(null,null);
    return;
  }
  if(isPanning){isPanning=false;svg.classList.remove('panning');}
});

// Trackpad: two-finger scroll = pan, pinch / Ctrl+scroll = zoom
svg.addEventListener('wheel', e=>{
  e.preventDefault();
  if(e.ctrlKey||e.metaKey){
    const r=svg.getBoundingClientRect();
    const mx=e.clientX-r.left, my=e.clientY-r.top;
    const factor=e.deltaY>0?.88:1.14;
    const nv=Math.max(.06,Math.min(6,vs*factor));
    vx=mx-(mx-vx)*(nv/vs); vy=my-(my-vy)*(nv/vs); vs=nv;
  } else {
    const s=e.deltaMode===1?20:1;
    vx-=e.deltaX*s; vy-=e.deltaY*s;
  }
  setTransform();
},{passive:false});

// Touch: one finger pans, two pinch-zoom, a tap selects, a double-tap focuses. A
// table that is already selected (or a group title) moves with the finger, by
// replaying the gesture as the mouse drag above; on any other table the drag
// pans, because on a phone tables cover most of the canvas.
let touch=null, lastTap=null;
function touchPan(t){ return {mode:'pan', x:t.clientX, y:t.clientY, vx, vy}; }
function touchMouse(type, target, x, y){
  target.dispatchEvent(new MouseEvent(type,{bubbles:true,cancelable:true,button:0,clientX:x,clientY:y}));
}
function touchPinch(ts){
  const r=svg.getBoundingClientRect(), a=ts[0], b=ts[1];
  return {x:(a.clientX+b.clientX)/2-r.left, y:(a.clientY+b.clientY)/2-r.top,
    d:Math.max(1, Math.hypot(a.clientX-b.clientX, a.clientY-b.clientY))};
}
svg.addEventListener('touchstart', e=>{
  if(touch?.mode==='drag') touchMouse('mouseup', window, touch.x, touch.y);
  if(e.touches.length>1){
    const c=touchPinch(e.touches);
    touch={mode:'pinch', d:c.d, s:vs, wx:(c.x-vx)/vs, wy:(c.y-vy)/vs};
    return;
  }
  const node=e.target.closest('.er-node'), chip=e.target.closest('.grp-chip');
  touch={...touchPan(e.touches[0]), mode:'tap',
    name:e.target.closest('.n-mode') ? null : node?.dataset.name,
    grab:chip || (node && selectedTables.has(node.dataset.name) ? node : null)};
},{passive:true});
svg.addEventListener('touchmove', e=>{
  if(!touch) return;
  if(touch.mode==='pinch'){
    if(e.touches.length<2) return;
    e.preventDefault();
    const c=touchPinch(e.touches);
    vs=Math.max(.06,Math.min(6,touch.s*c.d/touch.d));
    vx=c.x-touch.wx*vs; vy=c.y-touch.wy*vs;
    setTransform();
    return;
  }
  const t=e.touches[0];
  if(touch.mode==='tap'){
    if(Math.hypot(t.clientX-touch.x, t.clientY-touch.y)<8) return;
    touch.mode=touch.grab ? 'drag' : 'pan';
    if(touch.grab) touchMouse('mousedown', touch.grab, touch.x, touch.y);
  }
  e.preventDefault();
  if(touch.mode==='drag'){
    touch.x=t.clientX; touch.y=t.clientY;
    touchMouse('mousemove', window, touch.x, touch.y);
  } else {
    vx=touch.vx+t.clientX-touch.x; vy=touch.vy+t.clientY-touch.y;
    setTransform();
  }
},{passive:false});
function touchEnd(e){
  if(!touch) return;
  const {mode,name}=touch;
  if(mode==='drag') touchMouse('mouseup', window, touch.x, touch.y);
  // without this the browser follows up with mouse events and a click
  if(mode!=='tap' && e.cancelable) e.preventDefault();
  touch=e.touches.length ? touchPan(e.touches[0]) : null;
  if(mode!=='tap' || e.type==='touchcancel'){ lastTap=null; return; }
  if(name && lastTap?.name===name && e.timeStamp-lastTap.at<350){
    e.preventDefault();
    lastTap=null;
    hidePanes();
    focusedTable===name ? clearFocus() : focusTable(name);
  } else lastTap={name, at:e.timeStamp};
}
svg.addEventListener('touchend', touchEnd);
svg.addEventListener('touchcancel', touchEnd);

svg.addEventListener('click', e=>{
  if(marqueeJustSelected){ marqueeJustSelected=false; return; } // end of a marquee, not a click
  // shift is "additive" everywhere else (shift-click a node adds it rather
  // than replacing the selection) — a stray shift-click on empty canvas
  // (below the marquee's drag threshold) should be a no-op the same way,
  // not a destructive clear
  if(e.shiftKey) return;
  if(e.target===svg||e.target===erMain){ hidePanes(); selectOnly(null); }
});

// Escape: open toolbar menu (export/help) → search → highlight → focus → selection, in that
// order. Only clears the highlight box when it's actually focused
// (matching the left-pane search's own behavior) — Esc with the canvas
// focused keeps meaning "exit focus / deselect", not a surprise
// highlight-clear; the ✕ button is there for that.
window.addEventListener('keydown', e=>{
  if(e.key!=='Escape') return;
  if(closeMenus()) return;
  const sb=document.getElementById('search');
  if(document.activeElement===sb && sb.value){ sb.value=''; renderTableList(); return; }
  const wb=document.getElementById('word-search');
  if(document.activeElement===wb && wb.value){ wb.value=''; wordQuery=''; updateWordHighlight(); return; }
  if(document.activeElement===wb){ showHighlight(false); return; }
  if(focusedTable){ clearFocus(); return; }
  if(selectedTables.size) selectOnly(null);
});

// Layout undo/redo: Ctrl/Cmd+Z, Ctrl/Cmd+Shift+Z (or Ctrl+Y). Skipped while
// typing in a text field so it doesn't fight the browser's native undo there.
window.addEventListener('keydown', e=>{
  if(!(e.ctrlKey||e.metaKey)) return;
  const tag=document.activeElement?.tagName;
  if(tag==='INPUT'||tag==='TEXTAREA') return;
  if(e.key==='z'||e.key==='Z'){
    e.preventDefault();
    e.shiftKey ? doRedo() : doUndo();
  } else if(e.key==='y'||e.key==='Y'){
    e.preventDefault();
    doRedo();
  }
});

// ── Toolbar buttons ─────────────────────────────────────────────────────────
function applyZoom(f){
  const r=svg.getBoundingClientRect();
  const mx=r.width/2, my=r.height/2;
  const nv=Math.max(.06,Math.min(6,vs*f));
  vx=mx-(mx-vx)*(nv/vs); vy=my-(my-vy)*(nv/vs); vs=nv;
  setTransform();
}
document.getElementById('btn-zoom-in') .addEventListener('click',()=>applyZoom(1.25));
document.getElementById('btn-zoom-out').addEventListener('click',()=>applyZoom(.8));
document.getElementById('btn-zoom-100').addEventListener('click',()=>{
  // 100% zoom (text at natural size), keeping the current view center
  const r=svg.getBoundingClientRect();
  const cx=(r.width/2-vx)/vs, cy=(r.height/2-vy)/vs;
  vs=1; vx=r.width/2-cx; vy=r.height/2-cy;
  setTransform();
});
document.getElementById('btn-fit')     .addEventListener('click',fitView);
document.getElementById('btn-undo')    .addEventListener('click',doUndo);
document.getElementById('btn-redo')    .addEventListener('click',doRedo);
document.getElementById('btn-reset')   .addEventListener('click',()=>{
  pushUndoSnapshot();
  const ts=getDisplayTables();
  ts.forEach(t=>delete nodePos[t]);
  Object.keys(ringDepth).forEach(k=>delete ringDepth[k]);
  ts.forEach(n=>{ nodeSize[n]=calcSize(n); });
  // ↺ explicitly asks for the adaptive candidate search (overview branch
  // when unfocused, hub-spoke branch with focusedTable as the preferred hub
  // otherwise) — unlike a plain display-set change, which stays on the
  // cheap single-pass policy (see gridLayout's `adaptive` param doc).
  // Overview ↺ honors layoutOrientation once Horizontal/Auto engines land;
  // focus ↺ always keeps the hub-spoke Vertical path via preferredHub.
  if(ts.length) gridLayout(ts, focusedTable, true);
  // Every displayed table already has a fresh nodePos entry from the call
  // above, so renderDiagram()'s own layoutAll() sees nothing "new" and
  // doesn't lay out again — exactly one full layout, not two.
  renderDiagram();
  requestAnimationFrame(fitView); // always fit, regardless of Auto-tidy state
});
// Layout orientation: overview full re-layout on change; no-op while focused
// or when the chosen orientation is not implemented yet (disabled buttons).
document.querySelectorAll('.lo-btn').forEach(btn=>{
  btn.addEventListener('click',()=>{
    if(focusedTable) return;
    const next=normalizeLayoutOrientation(btn.dataset.lo);
    if(!LAYOUT_ORIENTATION_IMPLEMENTED[next]) return;
    if(next===layoutOrientation) return;
    layoutOrientation=next;
    saveState();
    updateLayoutOrientationUI();
    pushUndoSnapshot(); // positions only — layoutOrientation is not undone
    relayoutOverviewForOrientation();
  });
});
// PNG/SVG/Mermaid used to be three separate always-visible buttons; now
// tucked behind one "Export" toggle since they're each used ~once per
// session, unlike the always-visible zoom/layout controls
const MENUS=[['btn-views','views-menu'],['btn-export-toggle','export-menu'],['btn-help','help-menu'],['btn-settings','settings-menu']];
function setMenu([btn,id], open){
  document.getElementById(id).classList.toggle('open', open);
  document.getElementById(btn).setAttribute('aria-expanded', open);
}
const menuOpen=id=>document.getElementById(id).classList.contains('open');
function closeMenus(){
  const open=MENUS.filter(([,id])=>menuOpen(id));
  open.forEach(m=>setMenu(m,false));
  return open.length>0;
}
MENUS.forEach(menu=>{
  setMenu(menu,false);
  document.getElementById(menu[0]).addEventListener('click',()=>{
    const open=!menuOpen(menu[1]);
    closeMenus();
    setMenu(menu,open);
  });
});
// a press anywhere else closes the menu; on the way down, because the diagram keeps its clicks to itself
['mousedown','touchstart'].forEach(type=>document.addEventListener(type, e=>{
  if(!MENUS.some(([,id])=>document.getElementById(id).parentNode.contains(e.target))) closeMenus();
}, {capture:true, passive:true}));
document.getElementById('export-opt-labels').addEventListener('change', e=>{
  exportOptLabels=e.target.checked; saveState();
});
document.getElementById('export-opt-roots').addEventListener('change', e=>{
  exportOptRoots=e.target.checked; saveState();
});
function updateExportNameModeUI(){
  document.querySelectorAll('#export-namemode-group .diag-btn').forEach(b=>
    b.classList.toggle('active', parseInt(b.dataset.xnm,10)===exportNameMode));
}
document.querySelectorAll('#export-namemode-group .diag-btn').forEach(btn=>{
  btn.addEventListener('click', e=>{
    e.stopPropagation(); // stay inside the still-open popup, like the checkboxes above
    exportNameMode=parseInt(btn.dataset.xnm,10);
    saveState(); updateExportNameModeUI();
  });
});
document.getElementById('btn-export').addEventListener('click', ()=>{ exportToPNG(); closeMenus(); });
document.getElementById('btn-export-download').addEventListener('click', ()=>{ downloadPNGFile(); closeMenus(); });
document.getElementById('btn-export-svg-copy').addEventListener('click', ()=>{ copySVGToClipboard(); closeMenus(); });
document.getElementById('btn-export-svg').addEventListener('click', ()=>{ exportToSVG(); closeMenus(); });
document.getElementById('btn-export-mmd').addEventListener('click', ()=>{ exportToMermaid(); closeMenus(); });
document.getElementById('btn-export-mmd-download').addEventListener('click', ()=>{ downloadMermaidFile(); closeMenus(); });
document.getElementById('btn-export-puml').addEventListener('click', ()=>{ exportToPlantUML(); closeMenus(); });
document.getElementById('btn-export-puml-download').addEventListener('click', ()=>{ downloadPlantUMLFile(); closeMenus(); });
document.getElementById('btn-export-dbml').addEventListener('click', ()=>{ exportToDBML(); closeMenus(); });
document.getElementById('btn-export-dbml-download').addEventListener('click', ()=>{ downloadDBMLFile(); closeMenus(); });
document.getElementById('btn-dark').addEventListener('click',()=>{
  const on=!document.body.classList.contains('dark');
  document.body.classList.toggle('dark', on);
  setLS(LS('dk'), String(on));
});
// follows the system setting until 🌙 is used on this page
const systemDark=matchMedia('(prefers-color-scheme: dark)');
function applyTheme(){
  const saved=localStorage.getItem(LS('dk'));
  document.body.classList.toggle('dark', saved===null ? systemDark.matches : saved==='true');
}
systemDark.addEventListener('change', applyTheme);
document.getElementById('btn-autolayout').addEventListener('click',()=>{
  pushUndoSnapshot();
  autoLayout=!autoLayout;
  document.getElementById('btn-autolayout').classList.toggle('active',autoLayout);
  saveState();
  if(autoLayout) refreshView(false, true); // apply immediately, even though the display set itself hasn't changed
  showToast(autoLayout?T`Auto-tidy ON — rearranges the overview and replaces manual positions when displayed tables or sizes change`:T`Auto-tidy OFF`);
});
document.getElementById('btn-all').addEventListener('click',()=>{
  excludedTables.clear(); retainedExpandedTables.clear(); noAutoExpandRoot.clear(); saveState();
  refreshView(); renderTableList();
});
document.getElementById('btn-none').addEventListener('click',()=>{
  allTables().forEach(t=>excludedTables.add(t));
  retainedExpandedTables.clear(); noAutoExpandRoot.clear();
  if(focusedTable){ focusedTable=null; exitFocusMode(); updateDepthCtrl(); updateFocusUI(); }
  selectedTables=new Set(); selectionAnchor=null;
  saveState(); refreshView(); renderTableList(); showDetails();
});
document.getElementById('btn-unfocus').addEventListener('click',clearFocus);
document.getElementById('focus-bar-close').addEventListener('click',clearFocus);
// align the overview checkboxes with what the focus view is showing, then exit
document.getElementById('focus-bar-apply').addEventListener('click',()=>{
  if(!focusedTable) return;
  const shown=new Set(getDisplayTables());
  allTables().forEach(t=>{ if(shown.has(t)) excludedTables.delete(t); else excludedTables.add(t); });
  retainedExpandedTables.clear(); noAutoExpandRoot.clear();
  saveState();
  clearFocus();
  showToast(T`Applied the focused view to the checkboxes`);
});

// depth control is relevant while focused or overview auto-expand is active
function updateDepthCtrl(){
  document.getElementById('depth-ctrl').classList.toggle('visible', !!(autoExpand||focusedTable));
}

// dialog-like focus bar + related styling
function updateFocusUI(){
  document.body.classList.toggle('focus-mode', !!focusedTable);
  // while focused, depth and direction are what one changes most
  document.getElementById(focusedTable?'reach-focus':'reach-settings').appendChild(document.getElementById('reach-ctrl'));
  if(focusedTable){
    const d=expandDepth===0?'∞':expandDepth;
    const dir=expandDir==='both'?T`both`:expandDir==='out'?T`deps`:T`dependents`;
    document.getElementById('focus-bar-label').textContent=T`🔍 Focused: ${focusedTable} (depth ${d}, ${dir})`;
  }
  // Layout is overview-only — disable the control while focused so a click
  // cannot run an overview full-layout against the focus node set
  updateLayoutOrientationUI();
}

// Layout orientation toolbar (Auto / Vertical / Horizontal). Overview-only:
// disabled in focus mode.
// Changing an *implemented* option pushes one undo of *positions* and runs
// exactly one full overview layout + one render + one fit (same shape as ↺),
// even when Auto-tidy is off. The selected policy itself is not part of undo.
function updateLayoutOrientationUI(){
  const focused=!!focusedTable;
  document.querySelectorAll('.lo-btn').forEach(b=>{
    const lo=b.dataset.lo;
    const impl=!!LAYOUT_ORIENTATION_IMPLEMENTED[lo];
    b.classList.toggle('active', lo===layoutOrientation);
    b.disabled=focused || !impl;
    if(lo==='auto'){
      b.title=T`Auto: pick Vertical or Horizontal for the current viewport on overview full layouts (near-ties keep Vertical)`;
    } else if(lo==='horizontal'){
      b.title=T`Horizontal: hub-centered left/right branches (overview full layouts only)`;
    } else {
      b.title=T`Vertical: top/bottom depth rows (compatibility default)`;
    }
  });
  const g=document.getElementById('layout-orient-group');
  if(g){
    g.title=focused
      ? T`Layout applies to the overview only (disabled while focused). Use ↺ inside Focus for the hub-spoke layout.`
      : T`Layout orientation for the overview (Auto / Vertical / Horizontal). Independent of Direction (Both/Deps/Dependents). Applies to overview Auto-tidy and ↺ only.`;
  }
}

// One overview full re-layout driven by the current layoutOrientation.
// Mirrors #btn-reset's single-layout contract (clear pos → gridLayout once →
// render once → fit once). Caller is responsible for pushUndoSnapshot().
function relayoutOverviewForOrientation(){
  const ts=getDisplayTables();
  ts.forEach(t=>delete nodePos[t]);
  Object.keys(ringDepth).forEach(k=>delete ringDepth[k]);
  ts.forEach(n=>{ nodeSize[n]=calcSize(n); });
  // preferredHub stays undefined in overview; focus never reaches here
  if(ts.length) gridLayout(ts, undefined, true);
  renderDiagram();
  requestAnimationFrame(fitView);
}

// Auto-expand toggle — expands the overview from all checked tables
// (focus always expands regardless of this toggle)
document.getElementById('auto-expand').addEventListener('change', e=>{
  const turningOn = e.target.checked;
  // Both branches below are skipped entirely while focused: the Overview's
  // own retained/checked bookkeeping isn't the active view at that point
  // (getDisplayTables() while focused reads focusedTable/manualExpanded,
  // never autoExpand or retainedExpandedTables), so touching either set
  // here would be invisible until the user exits focus and could silently
  // wipe out — or fabricate from the FOCUS view's own unrelated display set
  // — Overview state the user never asked to change. The flag itself still
  // flips either way; only its Overview-side bookkeeping effects wait.
  if (!focusedTable) {
    if (!turningOn) {
      // ON -> OFF: freeze whatever auto-expand alone is currently showing
      // (still-unchecked tables pulled in as someone's BFS neighbor) into
      // retainedExpandedTables *before* flipping the flag — getDisplayTables()
      // below still reads the old (true) autoExpand value at this point.
      const shownNow = getDisplayTables();
      retainedExpandedTables = new Set(shownNow.filter(t => excludedTables.has(t)));
    } else {
      // OFF -> ON: auto-expand's own BFS recomputes the expanded set from
      // scratch every render, so a stale retained set would only cause
      // confusion (and — combined with noAutoExpandRoot not applying to it —
      // would let repeated OFF/ON cycles creep the display outward).
      retainedExpandedTables.clear();
    }
  }
  autoExpand=turningOn;
  updateDepthCtrl();
  saveState();
  if(focusedTable) return; // the focus view is not driven by this toggle
  refreshView(); renderTableList();
});

// Depth buttons
document.querySelectorAll('.dep-btn:not(.dir-btn)').forEach(btn=>{
  btn.addEventListener('click',()=>{
    expandDepth=parseInt(btn.dataset.d, 10);
    document.querySelectorAll('.dep-btn:not(.dir-btn)').forEach(b=>b.classList.toggle('active',b===btn));
    saveState();
    if(focusedTable) switchFocusTable();
    refreshView(); renderTableList();
    updateFocusUI();
  });
});

// Dependency direction buttons (both / deps / dependents)
document.querySelectorAll('.dir-btn').forEach(btn=>{
  btn.addEventListener('click',()=>{
    expandDir=btn.dataset.dir;
    document.querySelectorAll('.dir-btn').forEach(b=>b.classList.toggle('active',b===btn));
    saveState();
    if(focusedTable) switchFocusTable();
    refreshView(); renderTableList();
    updateFocusUI();
  });
});

// Column display mode (segmented buttons, whole diagram)
function updateColModeUI(){
  document.querySelectorAll('#colmode-group .diag-btn').forEach(b=>
    b.classList.toggle('active', parseInt(b.dataset.cm,10)===colMode));
}
document.querySelectorAll('#colmode-group .diag-btn').forEach(btn=>{
  btn.addEventListener('click',()=>{
    const m=parseInt(btn.dataset.cm,10);
    if(m===colMode && Object.keys(colOverride).length===0) return;
    colMode=m; colOverride={}; // global change resets per-table overrides
    saveState(); updateColModeUI();
    Object.keys(nodeSize).forEach(k=>delete nodeSize[k]);
    // Auto-tidy ON: node sizes change drastically, so re-layout.
    // OFF: nodes resize in place — the display set didn't change, so
    // positions (incl. manual arrangement) are kept.
    if(autoLayout){
      pushUndoSnapshot();
      Object.keys(nodePos).forEach(k=>delete nodePos[k]);
      Object.keys(basePos).forEach(k=>delete basePos[k]);
      Object.keys(ringDepth).forEach(k=>delete ringDepth[k]);
    }
    refreshView();
  });
});

// Physical/logical name display mode (segmented buttons, whole diagram) —
// same node-size-invalidation shape as colMode above, since the header
// text width changes with the mode. The body class is what actually
// hides/shows the pre-rendered tspans (see the CSS + drawNode comments);
// updateNameModeUI() below just keeps the buttons' active state in sync.
function updateNameModeUI(){
  document.querySelectorAll('#namemode-group .diag-btn').forEach(b=>
    b.classList.toggle('active', parseInt(b.dataset.nm,10)===nameMode));
  document.body.classList.remove('namemode-physical','namemode-logical');
  if(nameMode===1) document.body.classList.add('namemode-physical');
  if(nameMode===2) document.body.classList.add('namemode-logical');
}
document.querySelectorAll('#namemode-group .diag-btn').forEach(btn=>{
  btn.addEventListener('click',()=>{
    const m=parseInt(btn.dataset.nm,10);
    if(m===nameMode) return;
    nameMode=m;
    saveState(); updateNameModeUI();
    Object.keys(nodeSize).forEach(k=>delete nodeSize[k]);
    if(autoLayout){
      pushUndoSnapshot();
      Object.keys(nodePos).forEach(k=>delete nodePos[k]);
      Object.keys(basePos).forEach(k=>delete basePos[k]);
      Object.keys(ringDepth).forEach(k=>delete ringDepth[k]);
    }
    refreshView();
  });
});

// Max visible rows per table
document.getElementById('max-rows').addEventListener('change', e=>{
  maxRows=parseInt(e.target.value,10)||15;
  setLS(LS('mr'), String(maxRows));
  Object.keys(nodeSize).forEach(k=>delete nodeSize[k]);
  // Auto-tidy ON: node heights change drastically — re-layout to keep the
  // no-overlap guarantee. OFF: resize in place, keep positions.
  if(autoLayout){
    pushUndoSnapshot();
    getDisplayTables().forEach(t=>delete nodePos[t]);
    if(focusedTable) switchFocusTable();
  }
  refreshView();
});

// Edge label (⇢ through-table names) visibility toggle
function updateLabelUI(){
  document.body.classList.toggle('no-edge-labels', !showEdgeLabels);
  document.getElementById('btn-labels').classList.toggle('active', showEdgeLabels);
}
document.getElementById('btn-labels').addEventListener('click',()=>{
  showEdgeLabels=!showEdgeLabels; saveState(); updateLabelUI();
});

// Group-frame visibility toggle (groups Phase 1). The button itself is
// hidden entirely when no groups are configured (init, below) — a config
// with no `groups:` must look exactly like it did before this feature
// existed, toolbar included.
function updateGroupsUI(){
  const btn=document.getElementById('btn-groups');
  if(!btn) return;
  btn.classList.toggle('active', showGroups);
}
document.getElementById('btn-groups').addEventListener('click',()=>{
  showGroups=!showGroups; saveState(); updateGroupsUI(); updateGroupFrames();
});

// On a small screen the panes cover the diagram, so they start closed, only one
// is open at a time, and their state isn't saved. Same width as in the CSS.
const smallScreen=matchMedia('(max-width:760px)');
let hidePanes=()=>{}, revealDetails=()=>{};

// ── Pane resize / collapse ──────────────────────────────────────────────────
(()=>{
  const lp=document.getElementById('left-pane'), rp=document.getElementById('right-pane');
  const lw=parseInt(localStorage.getItem(LS('lw')),10), rw=parseInt(localStorage.getItem(LS('rw')),10);
  if(lw) lp.style.width=lw+'px';
  if(rw) rp.style.width=rw+'px';

  function setCollapsed(pane, tabId, key, val){
    pane.classList.toggle('collapsed', val);
    document.getElementById(tabId).classList.toggle('visible', val);
    if(!smallScreen.matches) setLS(key, String(val));
  }
  const hideLeft=()=>setCollapsed(lp,'expand-left',LS('lc'),true), hideRight=()=>setCollapsed(rp,'expand-right',LS('rc'),true);
  function initPanes(){
    if(smallScreen.matches){ hideLeft(); hideRight(); return; }
    setCollapsed(lp,'expand-left',LS('lc'),localStorage.getItem(LS('lc'))==='true');
    setCollapsed(rp,'expand-right',LS('rc'),localStorage.getItem(LS('rc'))==='true');
  }
  initPanes();
  smallScreen.addEventListener('change',()=>{ initPanes(); requestAnimationFrame(fitView); });
  hidePanes=()=>{ if(smallScreen.matches){ hideLeft(); hideRight(); } };
  revealDetails=name=>{
    if(!smallScreen.matches) return;
    hideLeft();
    setCollapsed(rp,'expand-right',LS('rc'),false);
    // keep the table in the part of the canvas the pane leaves free
    const p=nodePos[name], s=nodeSize[name];
    if(!p||!s) return;
    const free=rp.getBoundingClientRect().top-svg.getBoundingClientRect().top;
    if((p.y+s.h/2)*vs+vy>free){ vy=Math.max(free/2-p.y*vs, 40-(p.y-s.h/2)*vs); setTransform(); }
  };

  document.getElementById('collapse-left') .addEventListener('click',hideLeft);
  document.getElementById('expand-left')   .addEventListener('click',()=>{ hidePanes(); setCollapsed(lp,'expand-left',LS('lc'),false); });
  document.getElementById('collapse-right').addEventListener('click',hideRight);
  document.getElementById('expand-right')  .addEventListener('click',()=>{ hidePanes(); setCollapsed(rp,'expand-right',LS('rc'),false); });

  function setupDivider(divId, pane, key, dir){
    const div=document.getElementById(divId);
    let startX=0, startW=0, resizing=false;
    div.addEventListener('mousedown', e=>{
      if(pane.classList.contains('collapsed')) return;
      resizing=true; startX=e.clientX; startW=pane.getBoundingClientRect().width;
      div.classList.add('dragging');
      e.preventDefault();
    });
    window.addEventListener('mousemove', e=>{
      if(!resizing) return;
      pane.style.width=Math.max(140, Math.min(560, startW + dir*(e.clientX-startX)))+'px';
    });
    window.addEventListener('mouseup', ()=>{
      if(!resizing) return;
      resizing=false; div.classList.remove('dragging');
      setLS(key, String(Math.round(pane.getBoundingClientRect().width)));
    });
  }
  setupDivider('div-l', lp, LS('lw'),  1);
  setupDivider('div-r', rp, LS('rw'), -1);
})();

// ── Named views (save/restore the current view under a name) ─────────────
function loadViews(){ try{ return JSON.parse(localStorage.getItem(LS('views'))||'{}')||{}; }catch{ return {}; } }
function persistViews(v){ setLS(LS('views'), JSON.stringify(v)); }

function snapshotView(){
  const pos={};
  getDisplayTables().forEach(t=>{ const p=nodePos[t]; if(p) pos[t]={x:Math.round(p.x),y:Math.round(p.y)}; });
  return {excl:[...excludedTables], hid:[...hiddenTables], ret:[...retainedExpandedTables],
          ae:autoExpand, dep:expandDepth, dir:expandDir, lo:layoutOrientation, cm:colMode, pos};
}

function applyView(v){
  excludedTables=new Set(v.excl||[]); hiddenTables=new Set(v.hid||[]);
  // always REPLACE — a view/share payload predating this field (or one an
  // older erdscope wrote) has no `ret` at all, and even a well-formed one
  // must never merge with whatever is currently retained, or applying a
  // saved view could silently resurrect stale, unrelated retained tables
  const retRaw = Array.isArray(v.ret) ? v.ret : [];
  retainedExpandedTables = new Set(retRaw.filter(t => DATA.tables[t]));
  autoExpand=!!v.ae; expandDepth=v.dep??1; expandDir=v.dir||'both';
  // restore Layout policy only — do not re-layout; saved `pos` wins until
  // the next explicit overview ↺ / Layout change / Auto-tidy full pack
  layoutOrientation=normalizeLayoutOrientation(v.lo);
  if(autoExpand) retainedExpandedTables.clear(); // meaningless (and never produced) while auto-expand is on
  for (const t of retainedExpandedTables) if (!excludedTables.has(t)) retainedExpandedTables.delete(t);
  colMode=v.cm??0; colOverride={}; manualExpanded.clear(); noAutoExpandRoot.clear();
  if(focusedTable){ focusedTable=null; selectedTables=new Set(); selectionAnchor=null; exitFocusMode(); updateFocusUI(); }
  Object.keys(nodePos).forEach(k=>delete nodePos[k]);
  Object.keys(basePos).forEach(k=>delete basePos[k]);
  Object.keys(nodeSize).forEach(k=>delete nodeSize[k]);
  Object.keys(ringDepth).forEach(k=>delete ringDepth[k]);
  Object.entries(v.pos||{}).forEach(([t,p])=>{ if(DATA.tables[t]) nodePos[t]={...p}; });
  clearUndoStacks(); // a saved view's nodePos is unrelated to whatever was being edited before
  saveState(); syncControlsUI();
  renderDiagram(); requestAnimationFrame(fitView);
  renderTableList(); updateHiddenBar(); updateDepthCtrl(); showDetails();
}

// reflect state variables into the topbar / toolbar controls
function syncControlsUI(){
  document.getElementById('auto-expand').checked=autoExpand;
  document.querySelectorAll('.dep-btn:not(.dir-btn)').forEach(b=>b.classList.toggle('active',parseInt(b.dataset.d,10)===expandDepth));
  document.querySelectorAll('.dir-btn').forEach(b=>b.classList.toggle('active',b.dataset.dir===expandDir));
  updateLayoutOrientationUI();
  updateColModeUI(); updateDepthCtrl();
}

function refreshViewSel(){
  const sel=document.getElementById('view-sel');
  const cur=sel.value;
  sel.innerHTML=`<option value="">${T`Views...`}</option>`+
    Object.keys(loadViews()).sort().map(n=>`<option>${esc(n)}</option>`).join('');
  if([...sel.options].some(o=>o.value===cur)) sel.value=cur;
}
document.getElementById('view-save').addEventListener('click',()=>{
  const cur=document.getElementById('view-sel').value;
  const name=prompt(T`View name (existing name overwrites)`, cur||T`My view`);
  if(!name) return;
  const views=loadViews();
  views[name]=snapshotView();
  persistViews(views); refreshViewSel();
  document.getElementById('view-sel').value=name;
  showToast(T`Saved view "${name}"`);
});
document.getElementById('view-sel').addEventListener('change',e=>{
  const v=loadViews()[e.target.value];
  if(v){ applyView(v); showToast(T`Applied view "${e.target.value}"`); }
});
document.getElementById('view-del').addEventListener('click',()=>{
  const sel=document.getElementById('view-sel');
  if(!sel.value) return;
  const views=loadViews();
  delete views[sel.value];
  persistViews(views);
  showToast(T`Deleted view "${sel.value}"`);
  sel.value=''; refreshViewSel();
});

// Share link: current view state in the URL hash
document.getElementById('view-share').addEventListener('click',()=>{
  const hash='#v='+encodeURIComponent(JSON.stringify(snapshotView()));
  const full=location.href.split('#')[0]+hash;
  const fallback=()=>{ location.hash=hash.slice(1); showToast(T`State embedded in the URL (copy it from the address bar)`); };
  if(navigator.clipboard?.writeText){
    navigator.clipboard.writeText(full)
      .then(()=>showToast(T`Copied share link ✓`))
      .catch(fallback);
  } else fallback();
});

// Legend: closed until opened, so it never hides tables on the first visit.
// ('lg', the key up to 0.15, was written on every load and says nothing about
// what the user chose.)
function setLegendCollapsed(v){
  document.getElementById('legend').classList.toggle('collapsed', v);
  document.getElementById('legend-toggle').textContent=v?'▸':'▾';
}
setLegendCollapsed(!!DIFF || localStorage.getItem(LS('lgo'))!=='true'); // a diff page keeps the changes in view
document.getElementById('legend-head').addEventListener('click',()=>{
  const open=document.getElementById('legend').classList.contains('collapsed');
  setLegendCollapsed(!open);
  setLS(LS('lgo'), String(open));
});

// Aa / .* mode toggles — each button flips one boolean, refocuses its
// input (matching the existing clear-button behavior), and re-runs
// whichever render the box drives. sync() (reflecting persisted state
// into the button's visual .active state) is called separately from
// Init, below, once loadState() has actually run — binding this early
// (search boxes are wired well before the loadState() call at the
// bottom of this script) would otherwise always sync to each flag's
// pre-load default (false), never the restored value.
function bindSearchToggle(btnId, get, set, onChange){
  const btn=document.getElementById(btnId);
  const sync=()=>{ const on=get(); btn.classList.toggle('active',on); btn.setAttribute('aria-pressed',String(on)); };
  btn.addEventListener('click', ()=>{ set(!get()); sync(); saveState(); onChange(); });
  return sync;
}
const syncFsCase=bindSearchToggle('fs-case', ()=>filterCaseSensitive, v=>filterCaseSensitive=v,
  ()=>{ renderTableList(); document.getElementById('search').focus(); });
const syncFsRegex=bindSearchToggle('fs-regex', ()=>filterRegexMode, v=>filterRegexMode=v,
  ()=>{ renderTableList(); document.getElementById('search').focus(); });
const syncWsCase=bindSearchToggle('ws-case', ()=>wordCaseSensitive, v=>wordCaseSensitive=v,
  ()=>{ updateWordHighlight(); document.getElementById('word-search').focus(); });
const syncWsRegex=bindSearchToggle('ws-regex', ()=>wordRegexMode, v=>wordRegexMode=v,
  ()=>{ updateWordHighlight(); document.getElementById('word-search').focus(); });

// Search: filter the list; Enter jumps to the first match in the diagram
document.getElementById('search').addEventListener('input', e=>{
  if(!e.target.value && colHighlight){ const t=colHighlight.table; colHighlight=null; redrawNode(t); }
  renderTableList();
});
document.getElementById('search').addEventListener('keydown', e=>{
  if(e.key!=='Enter') return;
  const q=e.target.value;
  const matcher=makeMatcher(q, {regex:filterRegexMode, cs:filterCaseSensitive});
  if(!matcher) return;
  const colTest=t=>(DATA.tables[t]?.columns||[]).some(c=>matcher.test(c.name)||matcher.test(c.comment||''));
  // prefer a table whose match starts at position 0 — generalizes the old
  // "startsWith" preference (which has no regex analog) to "earliest match
  // begins at the very first character," identical behavior in substring mode
  const startsAtZero=t=>matcher.ranges(t)[0]?.[0]===0;
  const m=allTables().find(t=>startsAtZero(t)) || allTables().find(t=>matcher.test(t))
       || allTables().find(t=>colTest(t));
  if(!m) return;
  if(!hiddenTables.has(m) && !getDisplayTables().includes(m)) addTables([m]); // add hidden targets before locating
  locateTable(m);
  // column hit: make sure the column is visible and highlighted in the node
  const colHit=colTest(m);
  colHighlight=colHit?{table:m,match:matcher}:null;
  if(colHit){
    const colPred=c=>matcher.test(c.name)||matcher.test(c.comment||'');
    if(!visibleCols(m).some(colPred)) colOverride[m]=0; // reveal columns hidden by the mode
    const idx=visibleCols(m).findIndex(colPred);
    if(idx>=0) colScroll[m]=Math.max(0, Math.min(idx-2, Math.max(0, visibleCols(m).length-maxRows)));
    delete nodeSize[m];
    renderDiagram();
    flashNode(m);
  }
});

// ── Toolbar word-search (highlight, does not filter) ────────────────────────
let wordSearchDebounce=null;
// the box stays open while it holds a search, so it is always visible why tables are dimmed
function showHighlight(on){
  document.body.classList.toggle('highlighting', on || !!wordQuery);
  if(on) document.getElementById('word-search').focus();
}
document.getElementById('btn-highlight').addEventListener('click', ()=>showHighlight(true));
document.getElementById('word-search').addEventListener('blur', e=>{
  if(!document.getElementById('word-search-box').contains(e.relatedTarget)) showHighlight(false);
});
document.getElementById('word-search').addEventListener('input', e=>{
  clearTimeout(wordSearchDebounce);
  const val=e.target.value;
  wordSearchDebounce=setTimeout(()=>{
    wordQuery=val.trim(); // NOT lowercased here — makeMatcher() needs the raw case to support case-sensitive mode
    updateWordHighlight();
  }, 150);
});
document.getElementById('word-search-clear').addEventListener('click', ()=>{
  const wb=document.getElementById('word-search');
  wb.value=''; wordQuery='';
  clearTimeout(wordSearchDebounce);
  updateWordHighlight();
  wb.focus();
});
document.getElementById('word-search').addEventListener('keydown', e=>{
  if(e.key!=='Enter') return;
  const matches=allTables().filter(wordHit);
  if(!matches.length) return;
  const dir=e.shiftKey?-1:1; // Enter = next match, Shift+Enter = previous
  wordMatchIdx=(wordMatchIdx+dir+matches.length)%matches.length;
  const m=matches[wordMatchIdx];
  if(!hiddenTables.has(m) && !getDisplayTables().includes(m)) addTables([m]); // add hidden targets before locating
  locateTable(m);
});

// ── Schema Grid Component & Modal ─────────────────────────────────────────
class SchemaGrid {
  constructor(containerEl, opts) {
    this.container = containerEl;
    this.readOnly = !!(opts && opts.readOnly); // standalone tab: no edit controls (saveGridNote/openNoteModal don't exist there)
    this.activeTab = 'tables'; // 'tables' | 'columns'
    this.displayMode = 'detailed'; // 'compact' | 'detailed'
    this.filterQuery = '';
    this.filterScope = 'table'; // 'all' | 'table' | 'column' — a hub table name under 'all' matches every table that references it, which reads as "no filtering happened"
    this.exactMatch = false;
  }

  setTab(tab) {
    if (this.activeTab !== tab) {
      this.activeTab = tab;
      this.render();
    }
  }

  setDisplayMode(mode) {
    if (this.displayMode !== mode) {
      this.displayMode = mode;
      this.render();
    }
  }

  setFilter(query, scope = this.filterScope, exact = this.exactMatch) {
    this.filterQuery = (query || '').trim();
    this.filterScope = scope;
    this.exactMatch = !!exact;
    this.render();
  }

  matchFields(fields) {
    if (!this.filterQuery) return true;
    const q = this.filterQuery.toLowerCase();
    const flat = (fields || []).flat(Infinity).filter(v => v !== null && v !== undefined && v !== '');
    if (this.exactMatch) {
      return flat.some(f => String(f).trim().toLowerCase() === q);
    }
    return flat.some(f => String(f).toLowerCase().includes(q));
  }

  getTableGroupsMap() {
    const map = {};
    (GROUPS || []).forEach(g => {
      const gName = g.title || g.id || '';
      (g.tables || []).forEach(tblName => {
        if (!map[tblName]) map[tblName] = [];
        map[tblName].push(gName);
      });
    });
    return map;
  }

  getFilteredTableRows() {
    const grpMap = this.getTableGroupsMap();
    const rows = [];

    const tableNames = Object.keys(DATA.tables || {}).sort();
    tableNames.forEach(name => {
      const t = DATA.tables[name];
      const groups = grpMap[name] || [];
      const cols = t.columns || [];

      const pkCols = cols.filter(c => c.primary).map(c => c.name);
      if (!pkCols.length && t.pk_columns) pkCols.push(...t.pk_columns);

      const fkCols = new Set();
      cols.forEach(c => {
        if (isFkCol(name, c.name)) fkCols.add(c.name);
      });
      if (t.fk_columns) t.fk_columns.forEach(fk => fkCols.add(fk));
      (t.associations || []).forEach(a => {
        if (a.foreign_key) fkCols.add(a.foreign_key);
      });
      const fkCount = fkCols.size;

      const fkDetails = [];
      (t.associations || []).forEach(a => {
        if (a.foreign_key) {
          const targetStr = a.target_key ? `${a.target}.${a.target_key}` : a.target;
          fkDetails.push(`${a.foreign_key} -> ${targetStr}`);
        }
      });
      if (!fkDetails.length && t.fk_columns) {
        t.fk_columns.forEach(fk => fkDetails.push(fk));
      }

      const idxDetails = (t.indexes || []).map(idx => {
        const colsStr = (idx.columns || []).length ? ` (${(idx.columns || []).join(', ')})` : '';
        const prefix = idx.unique ? 'UQ: ' : '';
        return `${prefix}${idx.name || 'unnamed'}${colsStr}`;
      });

      const nList = notesForTable(name);
      const hasNotes = nList.length > 0;
      const noteTextVal = nList.map(n => noteText(n)).join('\n\n');
      const noteDisplayVal = nList.map(n => noteDisplayText(n)).join('\n\n');
      const groupStr = groups.join(', ');

      let isMatch = false;
      if (!this.filterQuery) {
        isMatch = true;
      } else if (this.filterScope === 'table') {
        isMatch = this.matchFields([name, t.logical_name]);
      } else if (this.filterScope === 'column') {
        isMatch = cols.some(c => this.matchFields([c.name, c.logical_name]));
      } else {
        const colFields = cols.flatMap(c => {
          const colNotesList = notesForColumn(name, c.name);
          const colNoteText = colNotesList.map(n => noteText(n)).join(' ');
          return [c.name, c.logical_name, c.type, c.nullable ? 'NULL' : 'NOT NULL', c.default, c.comment, colNoteText];
        });
        const allFields = [
          name, t.logical_name, t.comment, groupStr,
          pkCols, fkDetails, idxDetails, noteTextVal,
          colFields
        ];
        isMatch = this.matchFields(allFields);
      }

      if (isMatch) {
        rows.push({
          name,
          logical_name: t.logical_name || '',
          comment: t.comment || '',
          columnCount: cols.length,
          pkCount: pkCols.length,
          fkCount,
          idxCount: idxDetails.length,
          pkCols,
          fkDetails,
          idxDetails,
          groups: groupStr,
          hasNotes,
          noteText: noteTextVal,
          noteDisplayText: noteDisplayVal,
          isProposed: !!t.isProposed
        });
      }
    });

    return rows;
  }

  getFilteredColumnRows() {
    const rows = [];

    const tableNames = Object.keys(DATA.tables || {}).sort();
    tableNames.forEach(tblName => {
      const t = DATA.tables[tblName];
      const cols = t.columns || [];
      const indexes = t.indexes || [];

      cols.forEach(c => {
        const isPk = !!c.primary;
        const isFk = isFkCol(tblName, c.name);
        const isUq = indexes.some(idx => idx.unique && (idx.columns || []).includes(c.name));
        const isIdx = indexes.some(idx => !idx.unique && (idx.columns || []).includes(c.name));

        const colNotesList = notesForColumn(tblName, c.name);
        const hasNotes = colNotesList.length > 0;
        const noteTextVal = colNotesList.map(n => noteText(n)).join('\n\n');
        const noteDisplayVal = colNotesList.map(n => noteDisplayText(n)).join('\n\n');

        const badges = [];
        if (isPk) badges.push('PK');
        if (isFk) badges.push('FK');
        if (isUq) badges.push('UQ');
        else if (isIdx) badges.push('IDX');

        const keyDetails = [];
        if (isPk) keyDetails.push('PK');
        if (isFk) {
          const assocs = (t.associations || []).filter(a => a.foreign_key === c.name);
          if (assocs.length) {
            assocs.forEach(a => {
              const targetStr = a.target_key ? `${a.target}.${a.target_key}` : a.target;
              keyDetails.push(`FK (-> ${targetStr})`);
            });
          } else {
            keyDetails.push('FK');
          }
        }
        indexes.forEach(idx => {
          if ((idx.columns || []).includes(c.name)) {
            const prefix = idx.unique ? 'UQ' : 'IDX';
            const colsStr = (idx.columns || []).length > 1 ? ` (${(idx.columns || []).join(', ')})` : '';
            keyDetails.push(`${prefix} (${idx.name || 'unnamed'}${colsStr})`);
          }
        });

        let isMatch = false;
        if (!this.filterQuery) {
          isMatch = true;
        } else if (this.filterScope === 'table') {
          isMatch = this.matchFields([tblName, t.logical_name]);
        } else if (this.filterScope === 'column') {
          isMatch = this.matchFields([c.name, c.logical_name]);
        } else {
          const allFields = [
            tblName, t.logical_name,
            c.name, c.logical_name, c.type, c.nullable ? 'NULL' : 'NOT NULL',
            c.default !== undefined && c.default !== null ? String(c.default) : '',
            c.comment, keyDetails, noteTextVal
          ];
          isMatch = this.matchFields(allFields);
        }

        if (isMatch) {
          rows.push({
            tableName: tblName,
            name: c.name,
            logical_name: c.logical_name || '',
            type: c.type || '',
            nullable: c.nullable ? 'NULL' : 'NOT NULL',
            badges,
            keyDetails,
            defaultVal: c.default !== undefined && c.default !== null ? String(c.default) : '',
            comment: c.comment || '',
            hasNotes,
            noteText: noteTextVal,
            noteDisplayText: noteDisplayVal,
            isProposed: !!c.isProposed || !!t.isProposed
          });
        }
      });
    });

    return rows;
  }

  render() {
    if (!this.container) return;
    const tableRows = this.getFilteredTableRows();
    const columnRows = this.getFilteredColumnRows();

    const cntTablesEl = document.getElementById('grid-cnt-tables');
    const cntColsEl = document.getElementById('grid-cnt-cols');
    if (cntTablesEl) cntTablesEl.textContent = tableRows.length;
    if (cntColsEl) cntColsEl.textContent = columnRows.length;

    const isDetailed = this.displayMode === 'detailed';

    if (this.activeTab === 'tables') {
      let html = `<table class="schema-grid-table">
        <thead>
          <tr>
            <th>${T`Group`}</th>
            <th>${T`Table Name`}</th>
            <th>${T`Logical Name`}</th>
            <th>${T`Comment`}</th>
            <th style="text-align:right">${T`Cols`}</th>
            ${isDetailed ? `<th>${T`Primary Keys`}</th><th>${T`Foreign Keys`}</th><th>${T`Indexes`}</th>` : `<th style="text-align:right">PK</th><th style="text-align:right">FK</th><th style="text-align:right">${T`Idx`}</th>`}
            <th>${T`Notes`}</th>
          </tr>
        </thead>
        <tbody>`;
      if (!tableRows.length) {
        const scopeLabel = this.filterScope === 'table' ? T`Table Name` : this.filterScope === 'column' ? T`Column Name` : T`All Fields`;
        html += `<tr><td colspan="9" style="text-align:center;padding:24px;color:#94a3b8">${this.filterQuery ? T`No matching tables found for scope "${esc(scopeLabel)}" matching "${esc(this.filterQuery)}"` : T`No matching tables found`}</td></tr>`;
      } else {
        tableRows.forEach(r => {
          const grpHtml = r.groups ? `<span class="grid-badge grid-badge-group">${esc(r.groups)}</span>` : '<span style="color:#94a3b8">-</span>';
          let notesHtml = '';
          const nList = notesForTable(r.name);
          const existingNote = nList.find(n => n.scope === 'table') || nList[0];
          const nid = existingNote ? ensureNoteId(existingNote) : '';
          const noteTextVal = r.noteDisplayText;

          if (this.readOnly) {
            notesHtml = r.hasNotes
              ? (isDetailed
                  ? `<div class="grid-note-text">${esc(noteTextVal)}</div>`
                  : `<span class="grid-badge grid-badge-notes" title="${esc(noteTextVal)}">✓ ${T`Note`}</span>`)
              : '<span style="color:#94a3b8">-</span>';
          } else if (r.hasNotes) {
            notesHtml = `
              <div class="grid-note-cell" data-grid-scope="table" data-grid-table="${esc(r.name)}" data-grid-nid="${esc(nid)}">
                <div class="grid-note-content">
                  ${isDetailed
                    ? `<div class="grid-note-text" data-grid-act="edit" title="${T`Click to edit inline`}">${esc(noteTextVal)}</div>`
                    : `<span class="grid-badge grid-badge-notes" data-grid-act="edit" title="${esc(noteTextVal)}">✓ ${T`Note`}</span>`
                  }
                  <button class="grid-note-edit-btn" data-grid-act="edit" title="${T`Edit inline`}">✏️</button>
                  <button class="grid-note-edit-btn" data-grid-act="modal" title="${T`Advanced edit in modal`}">⚙️</button>
                </div>
              </div>`;
          } else {
            notesHtml = `
              <div class="grid-note-cell" data-grid-scope="table" data-grid-table="${esc(r.name)}">
                <button class="grid-note-btn" data-grid-act="edit">+ ${T`Note`}</button>
              </div>`;
          }

          let keysHtml = '';
          if (isDetailed) {
            const pkStr = r.pkCols.length ? `<span class="grid-badge grid-badge-pk">${esc(r.pkCols.join(', '))}</span>` : '<span style="color:#94a3b8">-</span>';
            const fkStr = r.fkDetails.length ? r.fkDetails.map(f => `<span class="grid-badge grid-badge-fk" style="display:inline-block;margin:1px">${esc(f)}</span>`).join(' ') : '<span style="color:#94a3b8">-</span>';
            const idxStr = r.idxDetails.length ? r.idxDetails.map(i => `<span class="grid-badge grid-badge-idx" style="display:inline-block;margin:1px">${esc(i)}</span>`).join(' ') : '<span style="color:#94a3b8">-</span>';
            keysHtml = `<td>${pkStr}</td><td>${fkStr}</td><td>${idxStr}</td>`;
          } else {
            keysHtml = `<td style="text-align:right">${r.pkCount ? `<span class="grid-badge grid-badge-pk">${r.pkCount}</span>` : '0'}</td>
              <td style="text-align:right">${r.fkCount ? `<span class="grid-badge grid-badge-fk">${r.fkCount}</span>` : '0'}</td>
              <td style="text-align:right">${r.idxCount ? `<span class="grid-badge grid-badge-idx">${r.idxCount}</span>` : '0'}</td>`;
          }

          const propBadge = r.isProposed ? `<span class="badge-proposed">${T`PROPOSED`}</span>` : '';

          html += `<tr>
            <td>${grpHtml}</td>
            <td><a class="grid-table-link" data-goto-table="${esc(r.name)}">${esc(r.name)}</a>${propBadge}</td>
            <td>${esc(r.logical_name || '-')}</td>
            <td>${esc(r.comment || '-')}</td>
            <td style="text-align:right;font-weight:600">${r.columnCount}</td>
            ${keysHtml}
            <td>${notesHtml}</td>
          </tr>`;
        });
      }
      html += `</tbody></table>`;
      this.container.innerHTML = html;
    } else {
      let html = `<table class="schema-grid-table">
        <thead>
          <tr>
            <th>${T`Table`}</th>
            <th>${T`Column Name`}</th>
            <th>${T`Logical Name`}</th>
            <th>${T`Type`}</th>
            <th>${T`Nullable`}</th>
            <th>${T`Key`}</th>
            <th>${T`Default`}</th>
            <th>${T`Comment`}</th>
            <th>${T`Notes`}</th>
          </tr>
        </thead>
        <tbody>`;
      if (!columnRows.length) {
        const scopeLabel = this.filterScope === 'table' ? T`Table Name` : this.filterScope === 'column' ? T`Column Name` : T`All Fields`;
        html += `<tr><td colspan="9" style="text-align:center;padding:24px;color:#94a3b8">${this.filterQuery ? T`No matching columns found for scope "${esc(scopeLabel)}" matching "${esc(this.filterQuery)}"` : T`No matching columns found`}</td></tr>`;
      } else {
        columnRows.forEach(r => {
          let badgeHtml = '<span style="color:#94a3b8">-</span>';
          if (isDetailed && r.keyDetails.length) {
            badgeHtml = r.keyDetails.map(kd => {
              const cls = kd.startsWith('PK') ? 'grid-badge-pk' : kd.startsWith('FK') ? 'grid-badge-fk' : kd.startsWith('UQ') ? 'grid-badge-uq' : 'grid-badge-idx';
              return `<span class="grid-badge ${cls}" style="display:inline-block;margin:1px">${esc(kd)}</span>`;
            }).join(' ');
          } else if (r.badges.length) {
            badgeHtml = r.badges.map(b => {
              const cls = b === 'PK' ? 'grid-badge-pk' : b === 'FK' ? 'grid-badge-fk' : b === 'UQ' ? 'grid-badge-uq' : 'grid-badge-idx';
              return `<span class="grid-badge ${cls}">${b}</span>`;
            }).join('');
          }

          let notesHtml = '';
          const isFk = r.badges.includes('FK');
          const scope = 'relation';
          // Column notes are not a supported scope: only FK columns (relation notes) are editable.
          // A column row only ever edits its own relation note — never the table's note.
          const existingNote = notesForColumn(r.tableName, r.name)[0] || null;
          const nid = existingNote ? ensureNoteId(existingNote) : '';
          const noteTextVal = r.noteDisplayText;

          if (this.readOnly) {
            notesHtml = r.hasNotes
              ? (isDetailed
                  ? `<div class="grid-note-text">${esc(noteTextVal)}</div>`
                  : `<span class="grid-badge grid-badge-notes" title="${esc(noteTextVal)}">✓ ${T`Note`}</span>`)
              : '<span style="color:#94a3b8">-</span>';
          } else if (!isFk && !r.hasNotes) {
            notesHtml = '<span style="color:#94a3b8">-</span>';
          } else if (r.hasNotes) {
            notesHtml = `
              <div class="grid-note-cell" data-grid-scope="${scope}" data-grid-table="${esc(r.tableName)}" data-grid-column="${esc(r.name)}" data-grid-nid="${esc(nid)}">
                <div class="grid-note-content">
                  ${isDetailed
                    ? `<div class="grid-note-text" data-grid-act="edit" title="${T`Click to edit inline`}">${esc(noteTextVal)}</div>`
                    : `<span class="grid-badge grid-badge-notes" data-grid-act="edit" title="${esc(noteTextVal)}">✓ ${T`Note`}</span>`
                  }
                  <button class="grid-note-edit-btn" data-grid-act="edit" title="${T`Edit inline`}">✏️</button>
                  <button class="grid-note-edit-btn" data-grid-act="modal" title="${T`Advanced edit in modal`}">⚙️</button>
                </div>
              </div>`;
          } else {
            notesHtml = `
              <div class="grid-note-cell" data-grid-scope="${scope}" data-grid-table="${esc(r.tableName)}" data-grid-column="${esc(r.name)}">
                <button class="grid-note-btn" data-grid-act="edit">+ ${T`Note`}</button>
              </div>`;
          }

          const propBadge = r.isProposed ? `<span class="badge-proposed">${T`PROPOSED`}</span>` : '';

          html += `<tr>
            <td><a class="grid-table-link" data-goto-table="${esc(r.tableName)}">${esc(r.tableName)}</a></td>
            <td style="font-weight:600">${esc(r.name)}${propBadge}</td>
            <td>${esc(r.logical_name || '-')}</td>
            <td><code>${esc(r.type || '-')}</code></td>
            <td><span style="color:${r.nullable === 'NULL' ? '#64748b' : '#059669'};font-size:11px">${r.nullable}</span></td>
            <td>${badgeHtml}</td>
            <td><code>${esc(r.defaultVal || '-')}</code></td>
            <td>${esc(r.comment || '-')}</td>
            <td>${notesHtml}</td>
          </tr>`;
        });
      }
      html += `</tbody></table>`;
      this.container.innerHTML = html;
    }

    this.bindNoteEvents();

    this.container.querySelectorAll('[data-goto-table]').forEach(el => {
      el.addEventListener('click', e => {
        const tblName = e.currentTarget.getAttribute('data-goto-table');
        if (!tblName) return;
        if (typeof closeSchemaGridModal === 'function') {
          closeSchemaGridModal();
          if (typeof focusTable === 'function') focusTable(tblName);
        } else if (window.opener && !window.opener.closed) {
          try {
            if (typeof window.opener.closeSchemaGridModal === 'function') {
              window.opener.closeSchemaGridModal();
            }
            if (typeof window.opener.focusTable === 'function') {
              window.opener.focusTable(tblName);
            }
            window.opener.focus();
          } catch (err) {
            console.warn('Could not focus table in opener window:', err);
          }
        }
      });
    });
  }

  bindNoteEvents() {
    if (!this.container || this.readOnly) return;
    this.container.querySelectorAll('[data-grid-act]').forEach(el => {
      el.addEventListener('click', e => {
        e.stopPropagation();
        const cell = el.closest('.grid-note-cell');
        if (!cell) return;
        const act = el.getAttribute('data-grid-act');
        const scope = cell.getAttribute('data-grid-scope') || 'table';
        const table = cell.getAttribute('data-grid-table') || '';
        const column = cell.getAttribute('data-grid-column') || '';
        const nid = cell.getAttribute('data-grid-nid') || '';
        const existingNote = nid ? NOTES.find(n => ensureNoteId(n) === nid) : null;

        if (act === 'modal') {
          if (typeof openNoteModal === 'function') {
            openNoteModal(existingNote || { scope, table, source_table: table, foreign_key: column });
          } else if (window.opener && !window.opener.closed && typeof window.opener.openNoteModal === 'function') {
            window.opener.openNoteModal(existingNote || { scope, table, source_table: table, foreign_key: column });
          }
          return;
        }

        if (act === 'edit') {
          const currentText = existingNote ? (existingNote.text || '') : '';
          cell.innerHTML = `
            <div class="grid-inline-editor">
              <textarea class="grid-inline-textarea" placeholder="${T`Type note text...`}">${esc(currentText)}</textarea>
              <div class="grid-inline-actions">
                <button class="grid-inline-save" type="button">${T`Save`}</button>
                <button class="grid-inline-cancel" type="button">${T`Cancel`}</button>
                <button class="grid-inline-modal" type="button">${T`Modal...`}</button>
              </div>
            </div>`;
          const textarea = cell.querySelector('.grid-inline-textarea');
          if (textarea) {
            textarea.focus();
            textarea.setSelectionRange(textarea.value.length, textarea.value.length);
          }

          const doSave = () => {
            const val = textarea.value;
            saveGridNote(scope, table, column, val, nid);
          };

          const doCancel = () => {
            this.render();
          };

          cell.querySelector('.grid-inline-save')?.addEventListener('click', ev => {
            ev.stopPropagation();
            doSave();
          });

          cell.querySelector('.grid-inline-cancel')?.addEventListener('click', ev => {
            ev.stopPropagation();
            doCancel();
          });

          cell.querySelector('.grid-inline-modal')?.addEventListener('click', ev => {
            ev.stopPropagation();
            if (typeof openNoteModal === 'function') {
              openNoteModal(existingNote || { scope, table, source_table: table, foreign_key: column });
            } else if (window.opener && !window.opener.closed && typeof window.opener.openNoteModal === 'function') {
              window.opener.openNoteModal(existingNote || { scope, table, source_table: table, foreign_key: column });
            }
          });

          textarea?.addEventListener('keydown', ev => {
            if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter') {
              ev.preventDefault();
              doSave();
            } else if (ev.key === 'Escape') {
              ev.preventDefault();
              ev.stopPropagation(); // cancel only the inline edit, not the whole Data Dictionary modal
              doCancel();
            }
          });
        }
      });
    });
  }

  toTSV() {
    if (this.activeTab === 'tables') {
      const rows = this.getFilteredTableRows();
      const header = ['Group', 'Table Name', 'Logical Name', 'Comment', 'Columns', 'PKs', 'FKs', 'Indexes', 'Notes'];
      const lines = [header.join('\t')];
      rows.forEach(r => {
        lines.push([
          r.groups, r.name, r.logical_name, r.comment, r.columnCount,
          r.pkCols.join(', '), r.fkDetails.join(', '), r.idxDetails.join(', '),
          r.hasNotes ? (r.noteDisplayText || 'YES') : ''
        ].map(v => String(v).replace(/[\r\n\t]/g, ' ')).join('\t'));
      });
      return lines.join('\n');
    } else {
      const rows = this.getFilteredColumnRows();
      const header = ['Table Name', 'Column Name', 'Logical Name', 'Type', 'Nullable', 'Keys', 'Default', 'Comment', 'Notes'];
      const lines = [header.join('\t')];
      rows.forEach(r => {
        lines.push([
          r.tableName, r.name, r.logical_name, r.type, r.nullable,
          r.keyDetails.join('; ') || r.badges.join(','),
          r.defaultVal, r.comment, r.hasNotes ? (r.noteDisplayText || 'YES') : ''
        ].map(v => String(v).replace(/[\r\n\t]/g, ' ')).join('\t')); // 🔴 join('\t')
      });
      return lines.join('\n');
    }
  }

  toCSV() {
    const escapeCsv = v => {
      const s = String(v ?? '').replace(/"/g, '""');
      return `"${s}"`;
    };

    if (this.activeTab === 'tables') {
      const rows = this.getFilteredTableRows();
      const header = ['Group', 'Table Name', 'Logical Name', 'Comment', 'Columns', 'PKs', 'FKs', 'Indexes', 'Notes'];
      const lines = [header.map(escapeCsv).join(',')];
      rows.forEach(r => {
        lines.push([
          r.groups, r.name, r.logical_name, r.comment, r.columnCount,
          r.pkCols.join(', '), r.fkDetails.join(', '), r.idxDetails.join(', '),
          r.hasNotes ? (r.noteDisplayText || 'YES') : ''
        ].map(escapeCsv).join(','));
      });
      return lines.join('\r\n');
    } else {
      const rows = this.getFilteredColumnRows();
      const header = ['Table Name', 'Column Name', 'Logical Name', 'Type', 'Nullable', 'Keys', 'Default', 'Comment', 'Notes'];
      const lines = [header.map(escapeCsv).join(',')];
      rows.forEach(r => {
        lines.push([
          r.tableName, r.name, r.logical_name, r.type, r.nullable,
          r.keyDetails.join('; ') || r.badges.join(','),
          r.defaultVal, r.comment, r.hasNotes ? (r.noteDisplayText || 'YES') : ''
        ].map(escapeCsv).join(','));
      });
      return lines.join('\r\n');
    }
  }
}

let schemaGrid = null;

function openSchemaGridModal() {
  const modal = document.getElementById('schema-grid-modal');
  if (!modal) return;
  modal.classList.remove('hidden');
  const container = document.getElementById('schema-grid-container');
  if (!schemaGrid) {
    schemaGrid = new SchemaGrid(container);
  }
  schemaGrid.render();
  const searchInput = document.getElementById('grid-search-input');
  if (searchInput) searchInput.focus();
}

function closeSchemaGridModal() {
  const modal = document.getElementById('schema-grid-modal');
  if (modal) modal.classList.add('hidden');
}

document.getElementById('btn-grid-modal')?.addEventListener('click', openSchemaGridModal);
document.getElementById('btn-grid-modal-close')?.addEventListener('click', closeSchemaGridModal);

function closeModalElement(modal) {
  if (!modal) return;
  const id = modal.id;
  if (id === 'schema-grid-modal') closeSchemaGridModal();
  else if (id === 'unsaved-config-modal') closeUnsavedConfigModal();
  else if (id === 'proposed-table-modal') closeProposedTableModal();
  else if (id === 'proposed-column-modal') closeProposedColumnModal();
  else if (id === 'note-edit-modal') closeNoteModal();
  else if (id === 'draft-banner-modal') closeDraftBanner();
  else modal.classList.add('hidden');
}

document.addEventListener('click', e => {
  if (e.target && e.target.classList && e.target.classList.contains('modal-backdrop')) {
    closeModalElement(e.target);
  }
});

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    const openModals = Array.from(document.querySelectorAll('.modal-backdrop:not(.hidden)'));
    if (openModals.length > 0) {
      const topModal = openModals[openModals.length - 1];
      closeModalElement(topModal);
      e.stopPropagation();
    }
  }
});

document.querySelectorAll('#grid-tab-buttons .modal-tab-btn').forEach(btn => {
  btn.addEventListener('click', e => {
    document.querySelectorAll('#grid-tab-buttons .modal-tab-btn').forEach(b => b.classList.remove('active'));
    e.currentTarget.classList.add('active');
    const tab = e.currentTarget.getAttribute('data-tab');
    if (schemaGrid) schemaGrid.setTab(tab);
  });
});

document.querySelectorAll('#grid-mode-buttons .modal-tab-btn').forEach(btn => {
  btn.addEventListener('click', e => {
    document.querySelectorAll('#grid-mode-buttons .modal-tab-btn').forEach(b => b.classList.remove('active'));
    e.currentTarget.classList.add('active');
    const mode = e.currentTarget.getAttribute('data-gmode');
    if (schemaGrid) schemaGrid.setDisplayMode(mode);
  });
});

function updateGridFilterFromUI() {
  if (!schemaGrid) return;
  const q = document.getElementById('grid-search-input')?.value || '';
  const scope = document.getElementById('grid-search-scope')?.value || 'all';
  const exact = !!document.getElementById('grid-search-exact')?.checked;
  schemaGrid.setFilter(q, scope, exact);
}

const gridSearchInput = document.getElementById('grid-search-input');
if (gridSearchInput) {
  gridSearchInput.addEventListener('input', updateGridFilterFromUI);
}
document.getElementById('grid-search-scope')?.addEventListener('change', updateGridFilterFromUI);
document.getElementById('grid-search-exact')?.addEventListener('change', updateGridFilterFromUI);

document.getElementById('grid-search-clear')?.addEventListener('click', () => {
  if (gridSearchInput) {
    gridSearchInput.value = '';
    updateGridFilterFromUI();
    gridSearchInput.focus();
  }
});

function downloadGridTSV() {
  if (!schemaGrid) return;
  const tsv = schemaGrid.toTSV();
  const blob = new Blob(['\uFEFF' + tsv], { type: 'text/tab-separated-values;charset=utf-8;' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `schema_grid_${schemaGrid.activeTab}.tsv`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
  showToast(T`Downloaded ${'TSV'} ✓`);
}

function downloadGridCSV() {
  if (!schemaGrid) return;
  const csv = schemaGrid.toCSV();
  const blob = new Blob(['\uFEFF' + csv], { type: 'text/csv;charset=utf-8;' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `schema_grid_${schemaGrid.activeTab}.csv`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
  showToast(T`Downloaded ${'CSV'} ✓`);
}

function copyGridTSV() {
  if (!schemaGrid) return;
  const tsv = schemaGrid.toTSV();
  const fallback = () => {
    downloadGridTSV();
    showToast(T`Clipboard unavailable — downloaded ${'TSV'} file instead ✓`);
  };
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(tsv).then(() => showToast(T`Copied ${'TSV'} to clipboard ✓`)).catch(fallback);
  } else fallback();
}

function copyGridCSV() {
  if (!schemaGrid) return;
  const csv = schemaGrid.toCSV();
  const fallback = () => {
    downloadGridCSV();
    showToast(T`Clipboard unavailable — downloaded ${'CSV'} file instead ✓`);
  };
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(csv).then(() => showToast(T`Copied ${'CSV'} to clipboard ✓`)).catch(fallback);
  } else fallback();
}

document.getElementById('btn-grid-tsv-copy')?.addEventListener('click', copyGridTSV);
document.getElementById('btn-grid-tsv-dl')?.addEventListener('click', downloadGridTSV);
document.getElementById('btn-grid-csv-copy')?.addEventListener('click', copyGridCSV);
document.getElementById('btn-grid-csv-dl')?.addEventListener('click', downloadGridCSV);
// Backward compatibility bindings for any residual triggers
document.getElementById('btn-grid-copy')?.addEventListener('click', copyGridTSV);
document.getElementById('btn-grid-csv')?.addEventListener('click', downloadGridCSV);

// ── Drafts (localStorage, v2) ─────────────────────────────────────────────
// Unexported edits are auto-saved per diagram *version*: the key carries a
// fingerprint of the embedded data, so a regenerated diagram (or another one
// with the same title, e.g. a different --only) never inherits a stale draft.
// The envelope is stored in the viewer's own shape (NOTES/GROUPS as held in
// memory), independent of exportConfigJSON:
//   {v:2, base:<fp>, dirty:bool, savedAt:ISO, notes, groups,
//    proposed:{tables:{name: table}, columns:{table: [column, ...]}}}
// Rules: only a user edit (markConfigDirty) creates a draft; exporting only
// flips an existing draft to dirty=false; startup never writes. A draft with
// another fingerprint (or a legacy v1 `persisted_config`) is never applied
// automatically -- see the draft banner below. Unknown `v` is ignored
// silently and never deleted.
const DRAFT_MAX_PER_TITLE = 5;
function cyrb53(str) {
  let h1 = 0xdeadbeef, h2 = 0x41c6ce57;
  for (let i = 0; i < str.length; i++) {
    const ch = str.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  const n = 4294967296 * (2097151 & h2) + (h1 >>> 0);
  return n.toString(16).padStart(14, '0');
}
const DRAFT_FP = cyrb53(ERD_DATA_RAW);
const DRAFT_PREFIX = LS('draft2:');
const DRAFT_KEY = DRAFT_PREFIX + DRAFT_FP;
const LEGACY_DRAFT_KEY = LS('persisted_config');

let isConfigDirty = false;

function captureProposed() {
  const proposed = { tables: {}, columns: {} };
  Object.keys(DATA.tables || {}).forEach(name => {
    const t = DATA.tables[name];
    if (!t) return;
    if (t.isProposed) proposed.tables[name] = t;
    else {
      const cols = (t.columns || []).filter(c => c.isProposed);
      if (cols.length) proposed.columns[name] = cols;
    }
  });
  return proposed;
}

function readDraftRaw(key) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : null;
  } catch (e) { return null; }
}

function listDraftKeys() {
  const keys = [];
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k && k.startsWith(DRAFT_PREFIX)) keys.push(k);
    }
  } catch (e) {}
  return keys;
}

function gcDrafts() {
  const entries = listDraftKeys().map(k => {
    const d = readDraftRaw(k);
    return { k, t: d && typeof d.savedAt === 'string' ? d.savedAt : '' };
  });
  if (entries.length <= DRAFT_MAX_PER_TITLE) return;
  entries.sort((a, b) => (a.k === DRAFT_KEY ? -1 : b.k === DRAFT_KEY ? 1 : (a.t < b.t ? 1 : a.t > b.t ? -1 : 0)));
  entries.slice(DRAFT_MAX_PER_TITLE).forEach(e => {
    try { localStorage.removeItem(e.k); } catch (err) {}
  });
}

function saveDraft(dirty) {
  try {
    const draft = {
      v: 2, base: DRAFT_FP, dirty: !!dirty, savedAt: new Date().toISOString(),
      notes: NOTES, groups: GROUPS, proposed: captureProposed()
    };
    setLS(DRAFT_KEY, JSON.stringify(draft));
    gcDrafts();
  } catch (e) {}
}

// Apply this page's own draft (same fingerprint). Returns its dirty flag.
function restorePersistedConfigOnLoad() {
  try {
    const d = readDraftRaw(DRAFT_KEY);
    if (!d || d.v !== 2 || d.base !== DRAFT_FP) return false;
    if (Array.isArray(d.notes)) { NOTES.length = 0; NOTES.push(...d.notes); }
    if (Array.isArray(d.groups)) { GROUPS.length = 0; GROUPS.push(...d.groups); }
    const p = d.proposed || {};
    Object.keys(p.tables || {}).forEach(name => { DATA.tables[name] = p.tables[name]; });
    Object.keys(p.columns || {}).forEach(name => {
      const t = DATA.tables[name];
      if (!t) return;
      t.columns = t.columns || [];
      (p.columns[name] || []).forEach(c => {
        if (!t.columns.some(x => x.name === c.name)) t.columns.push(c);
      });
    });
    return !!d.dirty;
  } catch (e) {
    console.warn('Could not restore draft:', e);
    return false;
  }
}

function resetPersistedConfig() {
  try {
    isConfigDirty = false;
    updateConfigDirtyUI();
    localStorage.removeItem(DRAFT_KEY);
    localStorage.removeItem(LS('draft_config'));
    showToast(T`Reset to base schema — please reload the page to restore original state ✓`);
    location.reload();
  } catch(e) {}
}

function markConfigDirty() {
  isConfigDirty = true;
  updateConfigDirtyUI();
  saveDraft(true);
}

function markConfigClean() {
  isConfigDirty = false;
  updateConfigDirtyUI();
  // an export never creates a draft; it only records that the draft is exported
  const d = readDraftRaw(DRAFT_KEY);
  if (d && d.v === 2 && d.dirty) {
    d.dirty = false;
    setLS(DRAFT_KEY, JSON.stringify(d));
  }
}

// ── Drafts from another version of this diagram ───────────────────────────
// Never auto-applied (it could overwrite newer notes of a regenerated
// diagram). A banner offers: Merge additions only (v2), Save as Config JSON,
// Discard (deletes that key), Ignore (hide for this session). Candidates that
// would add nothing here (everything already present) are skipped silently.
const draftIgnored = new Set();

function draftSummary(d, legacy) {
  if (legacy) {
    return { notes: (d.notes || []).length, groups: (d.groups || []).length,
             items: Object.keys(d.tables || {}).length };
  }
  const p = d.proposed || {};
  const cols = Object.values(p.columns || {}).reduce((n, a) => n + a.length, 0);
  return { notes: (d.notes || []).length, groups: (d.groups || []).length,
           items: Object.keys(p.tables || {}).length + cols };
}

function noteIdentity(n) {
  return [n.scope, n.table || n.source_table || '', n.target_table || n.target || '',
          n.foreign_key === undefined ? '' : n.foreign_key, n.title || '', n.text || ''].join('\u0001');
}

// What merging draft `d` into the current page would add (without applying).
function planDraftMerge(d) {
  const tables = DATA.tables || {};
  const addTables = {}, addCols = {};
  const p = d.proposed || {};
  Object.keys(p.tables || {}).forEach(name => {
    if (!Object.hasOwn(tables, name)) addTables[name] = p.tables[name];
  });
  Object.keys(p.columns || {}).forEach(name => {
    const t = tables[name];
    if (!t) return;
    const fresh = (p.columns[name] || []).filter(c => !(t.columns || []).some(x => x.name === c.name));
    if (fresh.length) addCols[name] = fresh;
  });
  const exists = n => Object.hasOwn(tables, n) || Object.hasOwn(addTables, n);
  const haveIds = new Set(NOTES.map(n => n.id).filter(Boolean));
  const haveKeys = new Set(NOTES.map(noteIdentity));
  const addNotes = (d.notes || []).filter(n => {
    if (!n || (n.id && haveIds.has(n.id)) || haveKeys.has(noteIdentity(n))) return false;
    if (n.scope === 'table') return exists(n.table);
    if (n.scope === 'relation') return exists(n.source_table || n.table) && exists(n.target_table || n.target);
    return n.scope === 'global';
  });
  const haveGroups = new Set(GROUPS.map(g => g.id));
  const addGroups = [];
  (d.groups || []).forEach(g => {
    if (!g || haveGroups.has(g.id)) return;
    const members = (g.tables || []).filter(exists);
    if (members.length) addGroups.push(Object.assign({}, g, { tables: members }));
  });
  return { addTables, addCols, addNotes, addGroups };
}

function planSize(pl) {
  return Object.keys(pl.addTables).length + Object.values(pl.addCols).reduce((n, a) => n + a.length, 0)
    + pl.addNotes.length + pl.addGroups.length;
}

function findDraftCandidates() {
  const out = [];
  listDraftKeys().forEach(k => {
    if (k === DRAFT_KEY || draftIgnored.has(k)) return;
    const d = readDraftRaw(k);
    if (!d || d.v !== 2 || d.base === DRAFT_FP) return;  // unknown v: ignore, never delete
    if (planSize(planDraftMerge(d)) === 0) return;
    out.push({ key: k, legacy: false, d, savedAt: d.savedAt || '' });
  });
  out.sort((a, b) => (a.savedAt < b.savedAt ? 1 : a.savedAt > b.savedAt ? -1 : 0));
  if (!draftIgnored.has(LEGACY_DRAFT_KEY)) {
    const d = readDraftRaw(LEGACY_DRAFT_KEY);
    if (d && typeof d === 'object') {
      const s = draftSummary(d, true);
      if (s.notes || s.groups || s.items) out.push({ key: LEGACY_DRAFT_KEY, legacy: true, d, savedAt: '' });
    }
  }
  return out;
}

let activeDraftCandidate = null;

function showDraftBanner() {
  const modal = document.getElementById('draft-banner-modal');
  if (!modal) return;
  const cand = findDraftCandidates()[0] || null;
  activeDraftCandidate = cand;
  if (!cand) { modal.classList.add('hidden'); return; }
  const s = draftSummary(cand.d, cand.legacy);
  const when = cand.savedAt ? new Date(cand.savedAt).toLocaleString(LANG) : T`unknown date`;
  const msg = cand.legacy
    ? T`A draft saved by an older viewer exists (${s.notes} notes, ${s.items} proposed items). It is not applied automatically.`
    : T`A draft based on an older version of this diagram exists (saved ${when}, ${s.notes} notes, ${s.items} proposed items). It is not applied automatically.`;
  document.getElementById('draft-banner-msg').textContent = msg;
  const mergeBtn = document.getElementById('btn-draft-merge');
  if (mergeBtn) mergeBtn.style.display = cand.legacy ? 'none' : '';
  modal.classList.remove('hidden');
}

function closeDraftBanner() {
  // Escape / backdrop click / Ignore: hide for this session, keep the draft
  if (activeDraftCandidate) draftIgnored.add(activeDraftCandidate.key);
  activeDraftCandidate = null;
  document.getElementById('draft-banner-modal')?.classList.add('hidden');
}

function mergeDraftAdditions(d) {
  const pl = planDraftMerge(d);
  Object.assign(DATA.tables, pl.addTables);
  Object.keys(pl.addCols).forEach(name => {
    DATA.tables[name].columns = DATA.tables[name].columns || [];
    DATA.tables[name].columns.push(...pl.addCols[name]);
  });
  pl.addNotes.forEach(n => NOTES.push(n));
  pl.addGroups.forEach(g => GROUPS.push(g));
  return pl;
}

function draftToConfigJSON(cand) {
  if (cand.legacy) return JSON.stringify(cand.d, null, 2);
  const tables = {};
  const p = cand.d.proposed || {};
  Object.keys(p.tables || {}).forEach(name => { tables[name] = p.tables[name]; });
  Object.keys(p.columns || {}).forEach(name => {
    const base = ((DATA.tables[name] && DATA.tables[name].columns) || []).filter(c => !c.isProposed);
    tables[name] = { name, columns: base.concat(p.columns[name]) };
  });
  return buildConfigJSON(cand.d.notes || [], cand.d.groups || [], tables);
}

function downloadText(text, fileName, mime) {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = fileName;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

document.getElementById('btn-draft-x')?.addEventListener('click', closeDraftBanner);
document.getElementById('btn-draft-ignore')?.addEventListener('click', closeDraftBanner);
document.getElementById('btn-draft-discard')?.addEventListener('click', () => {
  const c = activeDraftCandidate;
  if (!c) return;
  try { localStorage.removeItem(c.key); } catch (e) {}
  activeDraftCandidate = null;
  showToast(T`Discarded the old draft ✓`);
  showDraftBanner();
});
document.getElementById('btn-draft-save')?.addEventListener('click', () => {
  const c = activeDraftCandidate;
  if (!c) return;
  try {
    downloadText(draftToConfigJSON(c), 'erdscope_draft_config.json', 'application/json');
    showToast(T`Downloaded the old draft as Config JSON ✓`);
  } catch (e) { showToast(T`Could not convert the draft`); console.warn(e); }
});
document.getElementById('btn-draft-merge')?.addEventListener('click', () => {
  const c = activeDraftCandidate;
  if (!c || c.legacy) return;
  const pl = mergeDraftAdditions(c.d);
  draftIgnored.add(c.key);
  activeDraftCandidate = null;
  markConfigDirty();
  renderTableList();
  refreshView();
  refreshAllNoteViews();
  showToast(T`Merged ${planSize(pl)} additions from the old draft ✓`);
  showDraftBanner();
});

function updateConfigDirtyUI() {
  const badge = document.getElementById('config-dirty-badge');
  if (!badge) return;
  if (isConfigDirty) {
    badge.classList.remove('hidden', 'clean');
    badge.textContent = T`⚠️ Unexported changes`;
  } else {
    badge.classList.add('clean');
    badge.textContent = T`✓ Changes exported`;
    if (typeof setTimeout !== 'undefined') {
      setTimeout(() => {
        if (!isConfigDirty) badge.classList.add('hidden');
      }, 3000);
    } else {
      badge.classList.add('hidden');
    }
  }
}

window.addEventListener('beforeunload', e => {
  if (isConfigDirty) {
    e.preventDefault();
    e.returnValue = '';
  }
});

function exportConfigJSON() {
  return buildConfigJSON(NOTES, GROUPS, DATA.tables);
}

function buildConfigJSON(notes, groups, tablesMap) {
  const configNotes = notes.map((n, idx) => {
    const entry = { id: n.id || ('note_' + (idx + 1)) };
    if (n.scope === 'table') {
      entry.target = { type: 'table', table: n.table || n.source_table || '' };
    } else if (n.scope === 'relation') {
      const tgt = {
        type: 'relation',
        source_table: n.source_table || n.table || '',
        target_table: n.target_table || n.target || ''
      };
      if ('foreign_key' in n) tgt.foreign_key = n.foreign_key;
      else if (n.foreign_key !== undefined) tgt.foreign_key = n.foreign_key;

      if ('through' in n) tgt.through = n.through;
      else if (n.through !== undefined) tgt.through = n.through;

      if (n.name) tgt.name = n.name;
      if (n.assoc_type || n.type) tgt.assoc_type = n.assoc_type || n.type;
      if (typeof n.polymorphic === 'boolean') tgt.polymorphic = n.polymorphic;
      entry.target = tgt;
    } else {
      entry.target = { type: 'global' };
    }
    if (n.title) entry.title = n.title;
    if (n.text) entry.text = n.text;
    if (n.links && n.links.length) entry.links = n.links;
    return entry;
  });

  const configTables = {};
  Object.keys(tablesMap || {}).forEach(tblName => {
    const t = tablesMap[tblName];
    if (!t) return;
    const proposedCols = (t.columns || []).filter(c => c.isProposed);
    if (t.isProposed || proposedCols.length > 0) {
      const tblConfig = {};
      if (t.logical_name) tblConfig.logical_name = t.logical_name;
      if (t.comment) tblConfig.comment = t.comment;
      tblConfig.columns = (t.columns || []).map(c => {
        const colObj = { name: c.name, type: c.type || 'varchar(255)' };
        if (c.logical_name) colObj.logical_name = c.logical_name;
        if (c.nullable) colObj.nullable = true;
        if (c.comment) colObj.comment = c.comment;
        if (c.primary) colObj.primary = true;
        return colObj;
      });
      configTables[tblName] = tblConfig;
    }
  });

  const configObj = {
    version: '1',
    title: document.title,
    notes: configNotes,
    groups: groups
  };
  if (Object.keys(configTables).length > 0) {
    configObj.tables = configTables;
  }

  return JSON.stringify(configObj, null, 2);
}

document.getElementById('btn-export-config-copy')?.addEventListener('click', () => {
  const jsonStr = exportConfigJSON();
  markConfigClean();
  const fallback = () => showToast(T`Config JSON ready`);
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(jsonStr).then(() => showToast(T`Copied config JSON to clipboard ✓`)).catch(fallback);
  } else fallback();
});

document.getElementById('btn-export-config-download')?.addEventListener('click', () => {
  const jsonStr = exportConfigJSON();
  markConfigClean();
  const blob = new Blob([jsonStr], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = 'erdscope_config.json';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
  showToast(T`Downloaded config JSON ✓`);
});

function safeJsonForScript(obj) {
  return JSON.stringify(obj || {})
    .replace(/</g, '\\u003c')
    .replace(/>/g, '\\u003e')
    .replace(/\//g, '\\u002f');
}

function generateUpdatedHTMLSource() {
  if (typeof closeUnsavedConfigModal === 'function') closeUnsavedConfigModal();
  // Splice the current data into the empty erd-data slot of the pristine
  // snapshot taken at startup (static markup only: no rendered SVG, popups or
  // note text). The first occurrence of the slot is always the real one --
  // only static template markup and the HTML-escaped <title> precede it.
  const payload = Object.assign({}, DATA);
  delete payload.notes;
  delete payload.groups;
  if (NOTES.length) payload.notes = NOTES;
  if (GROUPS.length) payload.groups = GROUPS;
  // (`<\/script>` below: a literal close tag inside this script would end it)
  const slotOpen = '<script type="application/json" id="erd-data">';
  const slot = slotOpen + '<\/script>';
  const at = PRISTINE_HTML.indexOf(slot);
  if (at < 0) throw new Error('erd-data slot not found in the pristine snapshot');
  const htmlContent = PRISTINE_HTML.slice(0, at)
    + slotOpen + safeJsonForScript(payload) + '<\/script>'
    + PRISTINE_HTML.slice(at + slot.length);
  markConfigClean();
  return htmlContent;
}

function exportUpdatedHTML() {
  const htmlContent = generateUpdatedHTMLSource();
  const blob = new Blob([htmlContent], { type: 'text/html;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  const fileName = (document.title || 'diagram').replace(/[^a-zA-Z0-9_\-\.\u3000-\u30fe\u4e00-\u9fa5]/g, '_');
  a.download = fileName.endsWith('.html') ? fileName.replace(/\.html$/, '.updated.html') : (fileName + '.updated.html');
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
  showToast(T`Downloaded Updated HTML ✓`);
}

function copyUpdatedHTML() {
  const htmlContent = generateUpdatedHTMLSource();
  const fallback = () => {
    exportUpdatedHTML();
    showToast(T`Clipboard unavailable — downloaded Updated HTML file instead ✓`);
  };
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(htmlContent).then(() => showToast(T`Copied Updated HTML source to clipboard ✓`)).catch(fallback);
  } else fallback();
}

document.getElementById('btn-export-html-download')?.addEventListener('click', exportUpdatedHTML);
document.getElementById('btn-export-html-copy')?.addEventListener('click', copyUpdatedHTML);

function updateNoteFormFields() {
  const scope = document.getElementById('note-edit-scope')?.value || 'table';
  const grpTable = document.getElementById('note-target-table-group');
  const grpSrc = document.getElementById('note-target-source-group');
  const grpRelTgt = document.getElementById('note-target-rel-table-group');
  const grpFk = document.getElementById('note-target-fk-group');

  if (scope === 'table') {
    if (grpTable) grpTable.style.display = '';
    if (grpSrc) grpSrc.style.display = 'none';
    if (grpRelTgt) grpRelTgt.style.display = 'none';
    if (grpFk) grpFk.style.display = 'none';
  } else if (scope === 'relation') {
    if (grpTable) grpTable.style.display = 'none';
    if (grpSrc) grpSrc.style.display = '';
    if (grpRelTgt) grpRelTgt.style.display = '';
    if (grpFk) grpFk.style.display = '';
  } else {
    if (grpTable) grpTable.style.display = 'none';
    if (grpSrc) grpSrc.style.display = 'none';
    if (grpRelTgt) grpRelTgt.style.display = 'none';
    if (grpFk) grpFk.style.display = 'none';
  }
}

document.getElementById('note-edit-scope')?.addEventListener('change', updateNoteFormFields);

function openNoteModal(n = {}) {
  const modal = document.getElementById('note-edit-modal');
  if (!modal) return;
  modal.classList.remove('hidden');
  document.getElementById('note-edit-id').value = ensureNoteId(n);
  document.getElementById('note-edit-scope').value = n.scope || 'table';

  document.getElementById('note-edit-table').value = n.table || '';
  document.getElementById('note-edit-source-table').value = n.source_table || n.table || '';
  document.getElementById('note-edit-target-table').value = n.target_table || n.target || '';
  document.getElementById('note-edit-foreign-key').value = n.foreign_key || '';

  document.getElementById('note-edit-title-val').value = n.title || '';
  document.getElementById('note-edit-text-val').value = n.text || '';
  updateNoteFormFields();
}

function closeNoteModal() {
  const modal = document.getElementById('note-edit-modal');
  if (modal) modal.classList.add('hidden');
}

function saveNoteFromModal() {
  const nid = document.getElementById('note-edit-id').value;
  const scope = document.getElementById('note-edit-scope').value;
  const tableVal = document.getElementById('note-edit-table').value.trim();
  const sourceTableVal = document.getElementById('note-edit-source-table').value.trim();
  const targetTableVal = document.getElementById('note-edit-target-table').value.trim();
  const fkVal = document.getElementById('note-edit-foreign-key').value.trim();

  const titleVal = document.getElementById('note-edit-title-val').value.trim();
  const textVal = document.getElementById('note-edit-text-val').value.trim();

  if (!textVal) {
    showToast(T`Note text is required`);
    return;
  }

  const validTables = DATA.tables || {};
  if (scope === 'table') {
    if (!tableVal) {
      showToast(T`Table name is required for Table Note`);
      return;
    }
    if (!Object.hasOwn(validTables, tableVal)) {
      showToast(T`Unknown table: "${tableVal}"`);
      return;
    }
  } else if (scope === 'relation') {
    if (!sourceTableVal) {
      showToast(T`Source table is required for Relation Note`);
      return;
    }
    if (!Object.hasOwn(validTables, sourceTableVal)) {
      showToast(T`Unknown source table: "${sourceTableVal}"`);
      return;
    }
    if (!targetTableVal) {
      showToast(T`Target table is required for Relation Note`);
      return;
    }
    if (!Object.hasOwn(validTables, targetTableVal)) {
      showToast(T`Unknown target table: "${targetTableVal}"`);
      return;
    }
  }

  let note = NOTES.find(item => ensureNoteId(item) === nid);
  if (!note) {
    note = { id: nid || ('note_' + Date.now()) };
    NOTES.push(note);
  }

  note.scope = scope;
  if (scope === 'table') {
    note.table = tableVal;
    delete note.source_table;
    delete note.target;
    delete note.target_table;
    delete note.foreign_key;
  } else if (scope === 'relation') {
    note.source_table = sourceTableVal;
    note.target = targetTableVal;
    note.target_table = targetTableVal;
    if (fkVal) note.foreign_key = fkVal; else delete note.foreign_key;
    delete note.table;
  } else {
    delete note.table;
    delete note.source_table;
    delete note.target;
    delete note.target_table;
    delete note.foreign_key;
  }

  if (titleVal) note.title = titleVal; else delete note.title;
  note.text = textVal;

  closeNoteModal();
  markConfigDirty();
  showToast(T`Saved note ✓`);
  refreshAllNoteViews();
}

function saveGridNote(scope, table, column, text, nid = null) {
  text = (text || '').trim();
  // Column notes are not a supported scope; never let a column row touch (or duplicate) a table note.
  if (scope !== 'relation' && column) return;
  let note = nid ? NOTES.find(n => ensureNoteId(n) === nid) : null;
  if (!note) {
    if (scope === 'table' && !column) {
      note = NOTES.find(n => n.scope === 'table' && n.table === table);
    } else if (scope === 'relation') {
      note = NOTES.find(n => n.scope === 'relation' && n.source_table === table && n.foreign_key === column);
    }
  }

  if (!text) {
    if (note) {
      deleteNote(ensureNoteId(note));
    } else {
      if (typeof refreshAllNoteViews === 'function') refreshAllNoteViews();
    }
    return;
  }

  if (!note) {
    note = { id: nid || ('note_' + Date.now()) };
    if (scope === 'table') {
      note.scope = 'table';
      note.table = table;
    } else if (scope === 'relation') {
      note.scope = 'relation';
      note.source_table = table;
      note.foreign_key = column;
      const validTables = DATA.tables || {};
      const tblData = Object.hasOwn(validTables, table) ? validTables[table] : null;
      if (tblData && tblData.associations) {
        const assoc = tblData.associations.find(a => a.foreign_key === column);
        if (assoc) note.target_table = assoc.target;
      }
    }
    NOTES.push(note);
  }

  note.text = text;
  markConfigDirty();
  if (typeof showToast === 'function') showToast(T`Saved note ✓`);
  if (typeof refreshAllNoteViews === 'function') refreshAllNoteViews();
}

function deleteNote(nid) {
  const idx = NOTES.findIndex(item => ensureNoteId(item) === nid);
  if (idx !== -1) {
    NOTES.splice(idx, 1);
    markConfigDirty();
    showToast(T`Deleted note ✓`);
    refreshAllNoteViews();
  }
}

// ── Proposed ToBe Schema & Unsaved Config Handlers ───────────────────────
function addProposedTable(name, logical, comment, group) {
  name = (name || '').trim();
  if (!name) { showToast(T`Table name is required`); return false; }
  if (Object.hasOwn(DATA.tables || {}, name)) { showToast(T`Table "${name}" already exists`); return false; }

  DATA.tables[name] = {
    name,
    logical_name: logical || '',
    comment: comment || '',
    columns: [
      { name: 'id', type: 'bigint', primary: true, nullable: false, comment: 'Primary Key', isProposed: true }
    ],
    associations: [],
    indexes: [],
    isProposed: true
  };

  if (group) {
    let g = GROUPS.find(item => item.id === group || item.title === group);
    if (!g) {
      g = { id: group.toLowerCase().replace(/\s+/g, '_'), title: group, tables: [] };
      GROUPS.push(g);
    }
    if (!g.tables.includes(name)) g.tables.push(name);
  }

  markConfigDirty();
  showToast(T`Added proposed table "${name}" ✓`);
  refreshView();
  if (typeof renderTableList === 'function') renderTableList();
  if (schemaGrid) schemaGrid.render();
  return true;
}

function addProposedColumn(tableName, colName, logical, colType, nullableVal, comment) {
  tableName = (tableName || '').trim();
  colName = (colName || '').trim();
  if (!tableName || !Object.hasOwn(DATA.tables || {}, tableName)) {
    showToast(T`Unknown target table: "${tableName}"`);
    return false;
  }
  if (!colName) { showToast(T`Column name is required`); return false; }

  const tbl = DATA.tables[tableName];
  tbl.columns = tbl.columns || [];
  if (tbl.columns.some(c => c.name === colName)) {
    showToast(T`Column "${colName}" already exists in table "${tableName}"`);
    return false;
  }

  tbl.columns.push({
    name: colName,
    logical_name: logical || '',
    type: colType || 'varchar(255)',
    nullable: nullableVal === 'YES',
    comment: comment || '',
    isProposed: true
  });

  markConfigDirty();
  showToast(T`Added proposed column "${colName}" to "${tableName}" ✓`);
  refreshView();
  if (schemaGrid) schemaGrid.render();
  return true;
}

function openProposedTableModal() {
  const m = document.getElementById('proposed-table-modal');
  if (m) m.classList.remove('hidden');
  document.getElementById('prop-table-name').value = '';
  document.getElementById('prop-table-logical').value = '';
  document.getElementById('prop-table-comment').value = '';
  document.getElementById('prop-table-group').value = '';
}
function closeProposedTableModal() {
  const m = document.getElementById('proposed-table-modal');
  if (m) m.classList.add('hidden');
}

function openProposedColumnModal() {
  const m = document.getElementById('proposed-column-modal');
  if (!m) return;
  const sel = document.getElementById('prop-col-table-sel');
  if (sel) {
    sel.innerHTML = Object.keys(DATA.tables || {}).sort().map(t => `<option value="${esc(t)}">${esc(t)}</option>`).join('');
  }
  m.classList.remove('hidden');
  document.getElementById('prop-col-name').value = '';
  document.getElementById('prop-col-logical').value = '';
  document.getElementById('prop-col-type').value = 'varchar(255)';
  document.getElementById('prop-col-comment').value = '';
}
function closeProposedColumnModal() {
  const m = document.getElementById('proposed-column-modal');
  if (m) m.classList.add('hidden');
}

function openUnsavedConfigModal() {
  const m = document.getElementById('unsaved-config-modal');
  if (m) m.classList.remove('hidden');
}
function closeUnsavedConfigModal() {
  const m = document.getElementById('unsaved-config-modal');
  if (m) m.classList.add('hidden');
}

document.getElementById('btn-grid-add-table')?.addEventListener('click', openProposedTableModal);
document.getElementById('btn-grid-add-col')?.addEventListener('click', openProposedColumnModal);

document.getElementById('btn-prop-table-close')?.addEventListener('click', closeProposedTableModal);
document.getElementById('btn-prop-table-cancel')?.addEventListener('click', closeProposedTableModal);
document.getElementById('btn-prop-table-save')?.addEventListener('click', () => {
  const name = document.getElementById('prop-table-name').value;
  const logical = document.getElementById('prop-table-logical').value;
  const comment = document.getElementById('prop-table-comment').value;
  const group = document.getElementById('prop-table-group').value;
  if (addProposedTable(name, logical, comment, group)) {
    closeProposedTableModal();
  }
});

document.getElementById('btn-prop-col-close')?.addEventListener('click', closeProposedColumnModal);
document.getElementById('btn-prop-col-cancel')?.addEventListener('click', closeProposedColumnModal);
document.getElementById('btn-prop-col-save')?.addEventListener('click', () => {
  const table = document.getElementById('prop-col-table-sel').value;
  const name = document.getElementById('prop-col-name').value;
  const logical = document.getElementById('prop-col-logical').value;
  const type = document.getElementById('prop-col-type').value;
  const nullable = document.getElementById('prop-col-nullable').value;
  const comment = document.getElementById('prop-col-comment').value;
  if (addProposedColumn(table, name, logical, type, nullable, comment)) {
    closeProposedColumnModal();
  }
});

document.getElementById('config-dirty-badge')?.addEventListener('click', openUnsavedConfigModal);
document.getElementById('btn-unsaved-close')?.addEventListener('click', closeUnsavedConfigModal);
document.getElementById('btn-unsaved-download')?.addEventListener('click', () => {
  document.getElementById('btn-export-config-download')?.click();
  closeUnsavedConfigModal();
});
document.getElementById('btn-unsaved-html')?.addEventListener('click', () => {
  exportUpdatedHTML();
  closeUnsavedConfigModal();
});
document.getElementById('btn-unsaved-copy')?.addEventListener('click', () => {
  document.getElementById('btn-export-config-copy')?.click();
  closeUnsavedConfigModal();
});
document.getElementById('btn-unsaved-discard')?.addEventListener('click', () => {
  closeUnsavedConfigModal();
  resetPersistedConfig();
});

function refreshAllNoteViews() {
  renderGlobalNotes();
  showDetails();
  renderDiagram();
  if (schemaGrid) schemaGrid.render();
}

document.getElementById('btn-note-modal-close')?.addEventListener('click', closeNoteModal);
document.getElementById('btn-note-cancel')?.addEventListener('click', closeNoteModal);
document.getElementById('btn-note-save')?.addEventListener('click', saveNoteFromModal);


function openSchemaGridInNewTab() {
  closeSchemaGridModal();
  const win = window.open('', '_blank');
  if (!win) {
    showToast(T`Pop-up blocked. Please allow pop-ups for this site.`);
    return;
  }
  const pageTitle = document.title + ' - ' + T`Data Dictionary`;
  const html = `<!DOCTYPE html>
<html lang="${LANG}">
<head>
  <meta charset="utf-8">
  <title>${esc(pageTitle)}</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; margin: 0; padding: 16px 24px; background: #f8fafc; color: #0f172a; }
    body.dark { background: #0f172a; color: #f8fafc; }
    .page-hdr { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; gap: 16px; flex-wrap: wrap; border-bottom: 2px solid #e2e8f0; padding-bottom: 12px; }
    .title-area { display: flex; align-items: center; gap: 24px; }
    .page-hdr h1 { margin: 0; font-size: 20px; font-weight: 700; }
    .modal-tabs { display: flex; background: #e2e8f0; border-radius: 6px; padding: 2px; gap: 2px; }
    body.dark .modal-tabs { background: #334155; }
    .modal-tab-btn { border: none; background: transparent; padding: 4px 10px; font-size: 12px; font-weight: 600; color: #64748b; border-radius: 4px; cursor: pointer; }
    body.dark .modal-tab-btn { color: #94a3b8; }
    .modal-tab-btn.active { background: #ffffff; color: #0f172a; box-shadow: 0 1px 2px rgba(0,0,0,0.05); }
    body.dark .modal-tab-btn.active { background: #0f172a; color: #f8fafc; }
    .ctrls { display: flex; align-items: center; gap: 12px; }
    .modal-search-wrapper { position: relative; display: flex; align-items: center; }
    .modal-search-wrapper input { padding: 6px 28px 6px 10px; border: 1px solid #cbd5e1; border-radius: 4px; font-size: 13px; width: 240px; background: #ffffff; color: #0f172a; }
    body.dark .modal-search-wrapper input { background: #0f172a; border-color: #475569; color: #f8fafc; }
    .modal-search-wrapper button { position: absolute; right: 6px; border: none; background: transparent; color: #94a3b8; cursor: pointer; }
    .diag-btn { border: 1px solid #cbd5e1; background: #ffffff; color: #334155; padding: 6px 12px; font-size: 13px; font-weight: 500; border-radius: 4px; cursor: pointer; }
    .diag-btn:hover { background: #f1f5f9; }
    body.dark .diag-btn { background: #1e293b; border-color: #475569; color: #e2e8f0; }
    body.dark .diag-btn:hover { background: #334155; }
    .schema-grid-table { width: 100%; border-collapse: collapse; font-size: 13px; text-align: left; }
    .schema-grid-table th { white-space: nowrap; position: sticky; top: 0; background: #f1f5f9; padding: 10px 12px; border-bottom: 2px solid #cbd5e1; font-weight: 600; z-index: 1; }
    body.dark .schema-grid-table th { background: #1e293b; border-color: #475569; }
    .schema-grid-table td { padding: 8px 12px; border-bottom: 1px solid #e2e8f0; vertical-align: top; }
    body.dark .schema-grid-table td { border-color: #334155; }
    .schema-grid-table tr:hover td { background: #f8fafc; }
    body.dark .schema-grid-table tr:hover td { background: #1e293b; }
    .grid-badge { display: inline-block; padding: 2px 6px; border-radius: 3px; font-size: 11px; font-weight: 700; margin-right: 4px; }
    .grid-badge-pk { background: #fee2e2; color: #dc2626; }
    .grid-badge-fk { background: #e0e7ff; color: #4338ca; }
    .grid-badge-uq { background: #fef3c7; color: #d97706; }
    .grid-badge-idx { background: #f1f5f9; color: #475569; }
    .grid-badge-group { background: #ccfbf1; color: #0f766e; }
    .grid-badge-notes { background: #dcfce7; color: #15803d; }
    .grid-note-text { font-size: 12px; line-height: 1.4; color: #15803d; background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 4px; padding: 6px 10px; white-space: pre-wrap; max-width: 400px; margin-top: 2px; }
    body.dark .grid-note-text { color: #86efac; background: #052e16; border-color: #14532d; }
    .grid-table-link { color: #2563eb; font-weight: 600; text-decoration: none; cursor: pointer; }
    body.dark .grid-table-link { color: #60a5fa; }
  </style>
</head>
<body>
  <div class="page-hdr">
    <div class="title-area">
      <h1>${esc(pageTitle)}</h1>
      <div class="modal-tabs" id="grid-tab-buttons">
        <button class="modal-tab-btn active" id="tab-btn-tables" data-tab="tables">${T`Tables`} (<span id="grid-cnt-tables">0</span>)</button>
        <button class="modal-tab-btn" id="tab-btn-columns" data-tab="columns">${T`Columns`} (<span id="grid-cnt-cols">0</span>)</button>
      </div>
    </div>
    <div class="ctrls">
      <div class="modal-tabs" id="grid-mode-buttons">
        <button class="modal-tab-btn" id="btn-grid-mode-compact" data-gmode="compact" title="${T`Compact view`}">${T`Compact`}</button>
        <button class="modal-tab-btn active" id="btn-grid-mode-detailed" data-gmode="detailed" title="${T`Detailed view`}">${T`Detailed`}</button>
      </div>
      <div class="modal-search-wrapper">
        <select id="grid-search-scope" title="${T`Filter target scope`}" style="border:1px solid #cbd5e1;border-radius:4px 0 0 4px;font-size:12px;padding:4px 6px;background:#f8fafc;color:#0f172a;border-right:none">
          <option value="all">${T`All Fields`}</option>
          <option value="table" selected>${T`Table Name`}</option>
          <option value="column">${T`Column Name`}</option>
        </select>
        <input type="text" id="grid-search-input" placeholder="${T`Search filter...`}" style="border-radius:0 4px 4px 0" />
        <button id="grid-search-clear" title="${T`Clear filter`}">✕</button>
      </div>
      <label id="grid-search-exact-label" style="font-size:12px;display:flex;align-items:center;gap:3px;cursor:pointer;user-select:none" title="${T`Exact match mode`}">
        <input type="checkbox" id="grid-search-exact" /> ${T`Exact`}
      </label>
      <button class="diag-btn" id="btn-grid-copy">📋 ${T`Copy TSV`}</button>
      <button class="diag-btn" id="btn-grid-csv">⬇ CSV</button>
    </div>
  </div>
  <div id="newtab-grid-container"></div>
  <script>
    const LANG = ${safeJsonForScript(LANG)}, STRINGS = ${safeJsonForScript(STRINGS)};
    ${T.toString()}
    const DATA = ${safeJsonForScript(DATA)};
    const NOTES = ${safeJsonForScript(NOTES)};
    const GROUPS = ${safeJsonForScript(GROUPS)};
    function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
    function noteText(n){return [n.title,n.text,...(n.links||[]).map(l=>l.label),n.table,n.target,n.source_table].filter(Boolean).join(' ');}
    function noteDisplayText(n){return [n.title,n.text].filter(Boolean).join(' — ');}
    function ensureNoteId(n){if(!n.id) n.id='note_'+Math.random().toString(36).substr(2,8);return n.id;}
    function notesForTable(t){return NOTES.filter(n=>(n.scope==='table'&&n.table===t)||(n.scope==='relation'&&n.source_table===t));}
    function notesForColumn(t,c){return NOTES.filter(n=>n.scope==='relation'&&n.source_table===t&&n.foreign_key===c);}
    function isFkCol(t,c){const tbl=DATA.tables[t];if(!tbl)return false;if((tbl.fk_columns||[]).includes(c))return true;return (tbl.associations||[]).some(a=>a.foreign_key===c);}
    ${SchemaGrid.toString()}
    const grid = new SchemaGrid(document.getElementById('newtab-grid-container'), { readOnly: true });
    grid.render();
    document.querySelectorAll('#grid-tab-buttons .modal-tab-btn').forEach(btn => {
      btn.addEventListener('click', e => {
        document.querySelectorAll('#grid-tab-buttons .modal-tab-btn').forEach(b => b.classList.remove('active'));
        e.currentTarget.classList.add('active');
        grid.setTab(e.currentTarget.getAttribute('data-tab'));
      });
    });
    document.querySelectorAll('#grid-mode-buttons .modal-tab-btn').forEach(btn => {
      btn.addEventListener('click', e => {
        document.querySelectorAll('#grid-mode-buttons .modal-tab-btn').forEach(b => b.classList.remove('active'));
        e.currentTarget.classList.add('active');
        grid.setDisplayMode(e.currentTarget.getAttribute('data-gmode'));
      });
    });
    function updateGridFilterFromUI() {
      const q = document.getElementById('grid-search-input')?.value || '';
      const scope = document.getElementById('grid-search-scope')?.value || 'all';
      const exact = !!document.getElementById('grid-search-exact')?.checked;
      grid.setFilter(q, scope, exact);
    }
    const input = document.getElementById('grid-search-input');
    input.addEventListener('input', updateGridFilterFromUI);
    document.getElementById('grid-search-scope').addEventListener('change', updateGridFilterFromUI);
    document.getElementById('grid-search-exact').addEventListener('change', updateGridFilterFromUI);
    document.getElementById('grid-search-clear').addEventListener('click', () => { input.value = ''; updateGridFilterFromUI(); input.focus(); });
    document.getElementById('btn-grid-copy').addEventListener('click', () => {
      const tsv = grid.toTSV();
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(tsv).then(() => alert(${safeJsonForScript(T`Copied grid data to clipboard ✓`)})).catch(err => {
          alert(${safeJsonForScript(T`Failed to copy TSV to clipboard.`)});
          console.log(tsv);
        });
      } else {
        alert(${safeJsonForScript(T`Clipboard API not available. TSV printed to browser console.`)});
        console.log(tsv);
      }
    });
    document.getElementById('btn-grid-csv').addEventListener('click', () => {
      const blob = new Blob(['\\uFEFF' + grid.toCSV()], { type: 'text/csv;charset=utf-8;' });
      const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = \`schema_grid_\${grid.activeTab}.csv\`; a.click();
    });
  <\/script>
</body>
</html>`;

  win.document.open();
  win.document.write(html);
  win.document.close();
}

document.getElementById('btn-grid-newtab')?.addEventListener('click', openSchemaGridInNewTab);

// Switch the language in place: positions, selection and open menus stay.
function setLang(code, remember=true){
  useLanguage(knownLanguage(code) || 'en');
  if(remember) try{ localStorage.setItem('erd:lang', LANG); }catch(e){}
  translateStaticText();
  document.getElementById('lang-sel').value=LANG;
  setLegendCollapsed(document.getElementById('legend').classList.contains('collapsed'));
  document.getElementById('note-modal-title').textContent=T`Edit Note`;
  document.getElementById('manual-link').href=LOCALES[LANG]?.manual || MANUAL_URL;
  updateDiffCounts(); updateFocusUI(); updateHiddenBar(); updateConfigDirtyUI();
  refreshViewSel(); renderTableList();
  refreshAllNoteViews();
}
const MANUAL_URL=document.getElementById('manual-link').href;
(()=>{
  const sel=document.getElementById('lang-sel');
  sel.innerHTML=`<option value="en">English</option>`+
    Object.entries(LOCALES).map(([code,l])=>`<option value="${code}">${esc(l.name)}</option>`).join('');
  sel.value=LANG;
  sel.addEventListener('change',()=>setLang(sel.value));
  document.getElementById('manual-link').href=LOCALES[LANG]?.manual || MANUAL_URL;
})();

// ── Init ───────────────────────────────────────────────────────────────────
loadState();
initDiffBar();
if(DIFF) applyDiffScope('near'); // an earlier report's saved checks must not hide new changes
document.getElementById('auto-expand').checked=autoExpand;
updateDepthCtrl();
updateFocusUI();
updateLayoutOrientationUI();
updateColModeUI();
updateNameModeUI();
updateLabelUI();
// groups Phase 1: no groups configured -> hide the toggle entirely, keeping
// the toolbar byte-for-byte the same as before this feature for every
// pre-existing config/demo.
if(!GROUPS.length){
  const gbtn=document.getElementById('btn-groups');
  if(gbtn) gbtn.style.display='none';
} else {
  updateGroupsUI();
}
document.getElementById('btn-autolayout').classList.toggle('active',autoLayout);
document.getElementById('export-opt-labels').checked=exportOptLabels;
document.getElementById('export-opt-roots').checked=exportOptRoots;
updateExportNameModeUI();
syncFsCase(); syncFsRegex(); syncWsCase(); syncWsRegex();
applyTheme();
(()=>{ // max-rows selector: reflect current value, adding it if non-standard
  const sel=document.getElementById('max-rows');
  if(![...sel.options].some(o=>parseInt(o.value,10)===maxRows)){
    const o=document.createElement('option');
    o.value=String(maxRows); o.textContent=String(maxRows);
    sel.insertBefore(o, sel.options[0]);
  }
  sel.value=String(maxRows);
})();
document.querySelectorAll('.dep-btn:not(.dir-btn)').forEach(b=>b.classList.toggle('active',parseInt(b.dataset.d,10)===expandDepth));
document.querySelectorAll('.dir-btn').forEach(b=>b.classList.toggle('active',b.dataset.dir===expandDir));
updateHiddenBar();
refreshViewSel();
if(location.hash.startsWith('#v=')){
  try{
    applyView(JSON.parse(decodeURIComponent(location.hash.slice(3))));
    showToast(T`Applied the shared view`);
  }catch(e){ console.warn('Failed to load the shared view:', e); }
}
isConfigDirty = DIFF ? false : restorePersistedConfigOnLoad(); // a diff page has nothing to edit or export
updateConfigDirtyUI();
renderGlobalNotes();
renderTableList();
renderDiagram();
showDetails();
requestAnimationFrame(fitView);
if(!DIFF) showDraftBanner();
</script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# Config file
# ---------------------------------------------------------------------------
# CLI flags mirrored by config keys of the same name -> (default value if
# neither config nor CLI supplies one). `relations` is config-only (no CLI
# equivalent — a list of individual FK declarations doesn't fit a flag).
CONFIG_DEFAULTS = {
    'output': 'erd.html', 'models': None, 'excel': None, 'excel_template': None,
    'max_rows': 15, 'only': None, 'exclude': None, 'infer_fk': False, 'table_map': {},
    'lint_ignore': None, 'lang': None,
}
# Connection fields, broken apart rather than one mysql:// URL string —
# there's deliberately no password/url field: a single URL is one string
# away from someone pasting in a password, but there's no literal field to
# accidentally fill in when the pieces are separate. One config file per
# database (e.g. erdscope.staging.json / erdscope.prod.json) is the
# intended way to point --config at different targets.
CONFIG_CONNECTION_KEYS = {'engine', 'host', 'port', 'user', 'database'}
CONFIG_PASSWORD_KEYS = {'password', 'passwd', 'pwd', 'url', 'database_url'}
# Schema-input keys (REFACTOR_PLAN.md §6.2): `tables` (a map table_name ->
# TableFragment) and `title`. `name` is deliberately NOT accepted at the top
# level (§6.2/§18) — it's overloaded for tables/columns/associations, so a
# stray top-level `name` is far more likely a mistake than a title. These are
# validated syntactically at load time but NOT yet wired into the pipeline
# (REFACTOR_PLAN.md §15 Step 3 is validation-only; construction/merge is Step 7).
CONFIG_SCHEMA_KEYS = {'tables', 'title'}
# The four association kinds and the two list-merge modes, reused by the
# recursive Fragment/DropOperation validators below.
_CONFIG_ASSOC_TYPES = {'has_many', 'belongs_to', 'has_one', 'has_and_belongs_to_many'}
_CONFIG_MODE_KEYS = ('columns_mode', 'indexes_mode', 'associations_mode')
# Fixed per-structure allow-lists for nested keys (typo protection, §6.4 "typo
# を黙って無視しない"). A misspelled nested key (`primary_ky`, `nulable`) is
# silently ignored otherwise. Deliberately spelled out here — NOT derived from
# the Step-2 contract types — so the accepted surface is explicit and stable
# regardless of how the internal IR shape evolves.
_CONFIG_TABLE_KEYS = {'comment', 'primary_key', 'columns', 'indexes', 'associations',
                      'drop', 'columns_mode', 'indexes_mode', 'associations_mode'}
_CONFIG_COLUMN_KEYS = {'name', 'type', 'sql_type', 'nullable', 'primary',
                       'default', 'extra', 'comment', 'drop'}
_CONFIG_INDEX_KEYS = {'name', 'columns', 'unique', 'drop'}
_CONFIG_ASSOC_KEYS = {'type', 'name', 'target', 'foreign_key', 'through',
                      'polymorphic', 'drop'}

_CONFIG_RELATION_KEYS = {'table', 'column', 'references', 'name', 'one_to_one'}

def _check_config_relations(relations, path):
    """Syntax of `relations:` entries — the same typo guard `tables:` gets: an
    unknown key (`nmae:`) or a mistyped value (`one_to_one: "false"`, which is
    truthy) would otherwise be accepted silently. Required keys and table/
    column existence are checked later, against the merged schema."""
    for i, r in enumerate(relations):
        where = f'relations[{i}]'
        if not isinstance(r, dict):
            sys.exit(f'Error: {path} `relations` must be a list of objects '
                     '({table, column, references, ...})')
        _reject_unknown_keys(r, _CONFIG_RELATION_KEYS, path, where)
        for key in ('table', 'column', 'references', 'name'):
            if key in r and r[key] is not None and not isinstance(r[key], str):
                sys.exit(f'Error: {path} `{where}.{key}` must be a string, got {r[key]!r}')
        if 'one_to_one' in r and not isinstance(r['one_to_one'], bool):
            sys.exit(f'Error: {path} `{where}.one_to_one` must be true or false, '
                     f'got {r["one_to_one"]!r}')

def _reject_unknown_keys(obj, allowed, path, where):
    unknown = set(obj) - allowed
    if unknown:
        sys.exit(f"Error: {path} `{where}`: unknown key(s): "
                 f"{', '.join(repr(k) for k in sorted(unknown))}")
# Expected type per key, checked at load time — YAML/JSON scalars are
# exactly where a config typo goes undetected otherwise: max_rows as the
# string "fifteen" would reach the JS as a bare identifier (ReferenceError,
# dead viewer); `only` as a bare string instead of a list gets iterated
# character-by-character by fnmatch (silently matches everything, filter
# does nothing); infer_fk as the string "false" is truthy. host/port/user/
# database get their own, more detailed checks in assemble_config_url().
# `models` is validated separately (below) because it accepts str OR list[str]
# — multiple frameworks (§18 #3 / §10), e.g. a Rails app AND a schema.prisma.
CONFIG_TYPES = {
    'output': str, 'excel': str, 'excel_template': str, 'max_rows': int,
    'only': list, 'exclude': list, 'infer_fk': bool, 'table_map': dict,
    'relations': list, 'title': str, 'lint_ignore': list, 'lang': str,
}

def load_config(args):
    """Load the config file: --config PATH if given, else auto-discovered
    .erdscope.json / .erdscope.yml / .erdscope.yaml in the cwd (in that
    order), unless --no-config. YAML needs PyYAML installed — JSON always
    works with no dependency, same "works out of the box, YAML if you
    already have it" spirit as the PyMySQL/mysql-CLI fallback above."""
    if getattr(args, 'no_config', False):
        if getattr(args, 'config', None):
            sys.exit('Error: --config and --no-config are mutually exclusive')
        return {}
    path = None
    if getattr(args, 'config', None):
        path = Path(args.config).expanduser().resolve()
        if not path.exists():
            sys.exit(f'Error: config file {path} does not exist')
    else:
        for candidate in ('.erdscope.json', '.erdscope.yml', '.erdscope.yaml'):
            c = Path.cwd() / candidate
            if c.exists():
                path = c
                break
    if path is None:
        return {}
    print(f'Using config: {path}', file=sys.stderr)
    text = path.read_text(encoding='utf-8')
    if path.suffix == '.json':
        try:
            config = json.loads(text)
        except json.JSONDecodeError as e:
            sys.exit(f'Error: failed to parse {path} as JSON: {e}')
    else:
        try:
            import yaml
        except ImportError:
            sys.exit(f'Error: {path} is YAML but PyYAML is not installed '
                      f'(pip install pyyaml, or use a .json config instead)')
        try:
            config = yaml.safe_load(text) or {}
        except yaml.YAMLError as e:
            sys.exit(f'Error: failed to parse {path} as YAML: {e}')
    if not isinstance(config, dict):
        sys.exit(f'Error: {path} must contain a JSON/YAML object at the top level')
    password_keys = CONFIG_PASSWORD_KEYS & set(config)
    if password_keys:
        sys.exit(f'Error: {path} has {", ".join(sorted(password_keys))} — passwords '
                 f'(or a full connection URL, which could carry one) are not supported '
                 f'in the config file. Use `host`/`port`/`user`/`database` instead, and '
                 f'MYSQL_PWD, ~/.my.cnf, or the interactive prompt for the password')
    unknown = (set(config) - set(CONFIG_DEFAULTS) - {'relations', 'adapters', 'sources', 'version', 'notes', 'groups'}
               - CONFIG_CONNECTION_KEYS - CONFIG_SCHEMA_KEYS)
    if unknown:
        sys.exit(f'Error: {path} has unknown key(s): {", ".join(sorted(unknown))}')
    _check_config_types(config, path)
    return config

def _check_config_types(config, path):
    for key, expected in CONFIG_TYPES.items():
        if key not in config:
            continue
        val = config[key]
        # bool is a subclass of int in Python, so an explicit isinstance(int)
        # check would let `max_rows: true` through as 1 — and the reverse,
        # `infer_fk: 1`, needs the same explicit guard to be rejected
        ok = (isinstance(val, bool) if expected is bool else
              isinstance(val, int) and not isinstance(val, bool) if expected is int else
              isinstance(val, expected))
        if not ok:
            sys.exit(f'Error: {path} `{key}` must be a {expected.__name__}, got {val!r}')
    # version: purely a documented marker for the config *shape* users are
    # shown (e.g. in erdscope.example.yml) — no runtime behavior hangs off it
    # yet, so the only valid value is the literal int 1. Same bool-vs-int
    # discipline as above: `version: true` must not slip through as 1.
    if 'version' in config:
        v = config['version']
        if not (isinstance(v, int) and not isinstance(v, bool) and v == 1):
            sys.exit(f'Error: {path} `version` must be 1 (the only supported '
                     f'config version), got {v!r}')
    # models: a single path (str) or a list of paths (str) — multiple frameworks
    if 'models' in config:
        m = config['models']
        if isinstance(m, str):
            pass
        elif isinstance(m, list):
            for i, item in enumerate(m):
                if not isinstance(item, str):
                    sys.exit(f'Error: {path} `models[{i}]` must be a string, got {item!r}')
        else:
            sys.exit(f'Error: {path} `models` must be a string or a list of strings, '
                     f'got {m!r}')
    for key in ('only', 'exclude', 'lint_ignore'):
        if key in config and any(not isinstance(x, str) for x in config[key]):
            sys.exit(f'Error: {path} `{key}` must be a list of strings')
    # adapters: a single path (str) or a list of paths (str) — custom DB
    # adapter plugin files, same str-or-list shape as `models`
    if 'adapters' in config:
        a = config['adapters']
        if isinstance(a, str):
            pass
        elif isinstance(a, list):
            for i, item in enumerate(a):
                if not isinstance(item, str):
                    sys.exit(f'Error: {path} `adapters[{i}]` must be a string, got {item!r}')
        else:
            sys.exit(f'Error: {path} `adapters` must be a string or a list of strings, '
                     f'got {a!r}')
    if 'table_map' in config and any(not isinstance(v, str) for v in config['table_map'].values()):
        sys.exit(f'Error: {path} `table_map` values must all be strings')
    if 'relations' in config:
        _check_config_relations(config['relations'], path)
    if 'tables' in config:
        _check_config_tables(config['tables'], path)
    if 'sources' in config:
        _check_config_sources(config['sources'], path)
    if 'notes' in config:
        _check_config_notes(config['notes'], path)
    if 'groups' in config:
        _check_config_groups(config['groups'], path)

# ---------------------------------------------------------------------------
# `sources:` — typed code-source declarations (D5). Purely syntactic here:
# shape, required fields, allow-listed keys, Config-internal duplicate `id`.
# Whether `type` names a REGISTERED source type is a dispatch-time (sources.py
# run_input_specs) concern, not a load-time one — an --adapter plugin loaded
# later in the pipeline can still register its own overlay/type in time.
# ---------------------------------------------------------------------------
_CONFIG_SOURCE_KEYS = {'id', 'type', 'path', 'allow_empty'}

def _check_config_sources(sources, path):
    if not isinstance(sources, list):
        sys.exit(f'Error: {path} `sources` must be a list of objects '
                 '({id, type, path})')
    seen = set()
    for i, s in enumerate(sources):
        sw = f'sources[{i}]'
        if not isinstance(s, dict):
            sys.exit(f'Error: {path} `{sw}` must be an object')
        _reject_unknown_keys(s, _CONFIG_SOURCE_KEYS, path, sw)
        for key in ('id', 'type', 'path'):
            val = s.get(key)
            if not isinstance(val, str) or not val:
                sys.exit(f'Error: {path} `{sw}` needs a non-empty string `{key}`')
        _check_bool(s.get('allow_empty'), 'allow_empty' in s, path, f'{sw}.allow_empty')
        if s['id'] in seen:
            sys.exit(f'Error: {path} `sources` has a duplicate id {s["id"]!r}')
        seen.add(s['id'])

# ---------------------------------------------------------------------------
# `notes:` — design-documentation sidecar (notes Phase 1). Purely syntactic
# here: shape, required fields, allow-listed keys, Config-internal duplicate
# `id`, and link URL scheme (http/https only — the first line of XSS defense,
# since a note's links render as real <a href> in the viewer). Whether the
# note's TARGET actually exists (a table/relation naming something real) is a
# semantic, final-IR-after-merge concern — see resolve_and_validate_notes in
# providers.py, not here. Mirrors the tables §6.4①/② two-stage split.
# ---------------------------------------------------------------------------
_CONFIG_NOTE_KEYS = {'id', 'target', 'title', 'text', 'links'}
_CONFIG_NOTE_LINK_KEYS = {'label', 'url'}
_CONFIG_NOTE_TARGET_TYPES = {'global', 'table', 'relation'}
_CONFIG_NOTE_TARGET_KEYS = {
    'global': {'type'},
    'table': {'type', 'table'},
    # NOTE: `type` here is the target-KIND discriminator (already required to
    # be 'relation') — an association-type narrowing key (has_many/belongs_to/
    # has_one/has_and_belongs_to_many, mirroring _CONFIG_ASSOC_TYPES) can't
    # reuse that same name without colliding with it, so it's `assoc_type`
    # (Sol finding #5: narrow an ambiguous relation note by role, matching the
    # resolved association's `type`, which the OUTPUT entry surfaces as `type`
    # per the viewer contract — only the config INPUT key differs).
    'relation': {'type', 'source_table', 'target_table', 'foreign_key', 'name',
                 'through', 'polymorphic', 'assoc_type'},
}

def _check_config_notes(notes, path):
    if not isinstance(notes, list):
        sys.exit(f'Error: {path} `notes` must be a list of objects '
                 '({id, target, text, ...})')
    seen = set()
    for i, n in enumerate(notes):
        nw = f'notes[{i}]'
        if not isinstance(n, dict):
            sys.exit(f'Error: {path} `{nw}` must be an object')
        _reject_unknown_keys(n, _CONFIG_NOTE_KEYS, path, nw)
        note_id = n.get('id')
        if not isinstance(note_id, str) or not note_id:
            sys.exit(f'Error: {path} `{nw}` needs a non-empty string `id`')
        if note_id in seen:
            sys.exit(f'Error: {path} `notes` has a duplicate id {note_id!r}')
        seen.add(note_id)
        text = n.get('text')
        if not isinstance(text, str) or not text:
            sys.exit(f'Error: {path} note {note_id!r} needs a non-empty string `text`')
        if 'title' in n and n['title'] is not None and not isinstance(n['title'], str):
            sys.exit(f'Error: {path} note {note_id!r} `title` must be a string')
        if 'links' in n:
            _check_config_note_links(n['links'], path, note_id)
        target = n.get('target')
        if not isinstance(target, dict):
            sys.exit(f'Error: {path} note {note_id!r} needs an object `target`')
        ttype = target.get('type')
        if ttype not in _CONFIG_NOTE_TARGET_TYPES:
            sys.exit(f'Error: {path} note {note_id!r} `target.type` must be one of '
                     f'{", ".join(sorted(_CONFIG_NOTE_TARGET_TYPES))}, got {ttype!r}')
        _reject_unknown_keys(target, _CONFIG_NOTE_TARGET_KEYS[ttype], path,
                             f'{nw}.target')
        if ttype == 'table':
            tbl = target.get('table')
            if not isinstance(tbl, str) or not tbl:
                sys.exit(f'Error: {path} note {note_id!r} needs a non-empty string '
                         '`target.table`')
        elif ttype == 'relation':
            for key in ('source_table', 'target_table'):
                val = target.get(key)
                if not isinstance(val, str) or not val:
                    sys.exit(f'Error: {path} note {note_id!r} needs a non-empty string '
                             f'`target.{key}`')
            # foreign_key / through: explicit null IS meaningful ("match an
            # association where this field is absent" — Sol relaxation #2 in
            # providers.py's resolve_and_validate_notes), so it stays allowed
            # here; only a non-null value is type/shape-checked.
            for key in ('foreign_key', 'through'):
                if key in target and target[key] is not None:
                    val = target[key]
                    if isinstance(val, list):
                        sys.exit(f'Error: {path} note {note_id!r} `target.{key}` is a list '
                                 '— composite foreign keys are not supported; use a single '
                                 'column name')
                    if not isinstance(val, str) or not val:
                        sys.exit(f'Error: {path} note {note_id!r} `target.{key}` must be a '
                                 'non-empty string')
            # name / assoc_type: UNLIKE foreign_key/through above, an explicit
            # null here has no real meaning — every producer (DB/framework/
            # config) always assigns an association a name and a type, so
            # "match an association where name/type is absent" would forever
            # match zero associations and silently confuse whoever wrote it.
            # Reject the explicit null outright; the wildcard ("don't narrow
            # on this field at all") is spelled by omitting the key, not by
            # nulling it.
            if 'name' in target:
                if target['name'] is None:
                    sys.exit(f'Error: {path} note {note_id!r} target.name must not be null '
                             '— omit the key to match any name')
                if not isinstance(target['name'], str) or not target['name']:
                    sys.exit(f'Error: {path} note {note_id!r} `target.name` must be a '
                             'non-empty string')
            _check_bool(target.get('polymorphic'), 'polymorphic' in target, path,
                       f'{nw}.target.polymorphic')
            if 'assoc_type' in target:
                if target['assoc_type'] is None:
                    sys.exit(f'Error: {path} note {note_id!r} target.assoc_type must not be '
                             'null — omit the key to match any type')
                at = target['assoc_type']
                if at not in _CONFIG_ASSOC_TYPES:
                    sys.exit(f'Error: {path} note {note_id!r} `target.assoc_type` must be '
                             f'one of {", ".join(sorted(_CONFIG_ASSOC_TYPES))}, got {at!r}')

def _check_config_note_links(links, path, note_id):
    if not isinstance(links, list):
        sys.exit(f'Error: {path} note {note_id!r} `links` must be a list')
    for j, link in enumerate(links):
        lw = f'links[{j}]'
        if not isinstance(link, dict):
            sys.exit(f'Error: {path} note {note_id!r} `{lw}` must be an object')
        _reject_unknown_keys(link, _CONFIG_NOTE_LINK_KEYS, path, f'notes.{lw}')
        if 'label' in link and link['label'] is not None and not isinstance(link['label'], str):
            sys.exit(f'Error: {path} note {note_id!r} `{lw}.label` must be a string')
        url = link.get('url')
        if not isinstance(url, str) or not url:
            sys.exit(f'Error: {path} note {note_id!r} `{lw}` needs a non-empty string `url`')
        if not url.lower().startswith(('http://', 'https://')):
            sys.exit(f'Error: {path} note {note_id!r} `{lw}.url` must start with http:// '
                     f'or https:// (got {url!r})')

# ---------------------------------------------------------------------------
# `groups:` — visual table grouping sidecar (groups Phase 1, DESIGN_ROADMAP §P2).
# Purely syntactic here: shape, required fields, allow-listed keys,
# Config-internal duplicate `id`, and `color` restricted to a hex string (the
# first line of XSS/attribute-injection defense, since a group's color renders
# as a real SVG fill/stroke attribute in the viewer). Whether every member
# TABLE actually exists, and whether any table is claimed by more than one
# group, is a semantic, final-IR-after-merge concern — see
# resolve_and_validate_groups in providers.py, not here. Mirrors the notes
# two-stage split above.
# ---------------------------------------------------------------------------
_CONFIG_GROUP_KEYS = {'id', 'title', 'tables', 'color'}
# Only the valid CSS/SVG hex-color lengths: #rgb, #rgba, #rrggbb, #rrggbbaa.
# A 5- or 7-digit value is not a real hex color — the browser would drop it and
# silently fall back to the default frame color, so reject it at load instead
# (Codex re-review #2).
_CONFIG_GROUP_COLOR_RE = re.compile(r'#([0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})')

def _check_config_groups(groups, path):
    if not isinstance(groups, list):
        sys.exit(f'Error: {path} `groups` must be a list of objects '
                 '({id, tables, title?, color?})')
    seen = set()
    for i, g in enumerate(groups):
        gw = f'groups[{i}]'
        if not isinstance(g, dict):
            sys.exit(f'Error: {path} `{gw}` must be an object')
        _reject_unknown_keys(g, _CONFIG_GROUP_KEYS, path, gw)
        group_id = g.get('id')
        if not isinstance(group_id, str) or not group_id:
            sys.exit(f'Error: {path} `{gw}` needs a non-empty string `id`')
        if group_id in seen:
            sys.exit(f'Error: {path} `groups` has a duplicate id {group_id!r}')
        seen.add(group_id)
        tables = g.get('tables')
        if not isinstance(tables, list) or not tables:
            sys.exit(f'Error: {path} group {group_id!r} needs a non-empty list `tables`')
        seen_tables = set()
        for j, t in enumerate(tables):
            if not isinstance(t, str) or not t:
                sys.exit(f'Error: {path} group {group_id!r} `tables[{j}]` must be a '
                         f'non-empty string, got {t!r}')
            # A table listed twice in ONE group is a config mistake — reject it
            # here at load (like duplicate column/index names), rather than let
            # it reach the cross-group overlap check, which would then blame the
            # group for overlapping with itself (Codex re-review #3).
            if t in seen_tables:
                sys.exit(f'Error: {path} group {group_id!r} lists table {t!r} more than once')
            seen_tables.add(t)
        if 'title' in g and g['title'] is not None and not isinstance(g['title'], str):
            sys.exit(f'Error: {path} group {group_id!r} `title` must be a string')
        if 'color' in g and g['color'] is not None:
            color = g['color']
            if not isinstance(color, str) or not _CONFIG_GROUP_COLOR_RE.fullmatch(color):
                sys.exit(f'Error: {path} group {group_id!r} `color` must be a hex color '
                         f'like "#0d9488", got {color!r}')

# ---------------------------------------------------------------------------
# `tables:` schema-input syntactic validation (REFACTOR_PLAN.md §4.3 / §6.4 ①)
#
# STRICTLY SYNTACTIC (P0-1): these checks need no DB/Framework IR — they verify
# shape, required fields, types, *_mode values, DropOperation identity, and
# Config-internal duplicates only. They must NOT check whether a referenced
# table/column/target actually exists anywhere — that is *semantic* validation
# (§6.4 ②) and runs at apply time (Step 7), once every provider's IR is
# collected. A config that drops or references a not-yet-known table/column is
# valid here on purpose.
# ---------------------------------------------------------------------------
def _check_config_tables(tables, path):
    if not isinstance(tables, dict):
        sys.exit(f'Error: {path} `tables` must be a map of table_name -> table '
                 'definition (an object), not a list or scalar')
    for tname, tdef in tables.items():
        where = f'tables.{tname}'
        if not isinstance(tdef, dict):
            sys.exit(f'Error: {path} `{where}` must be an object')
        _reject_unknown_keys(tdef, _CONFIG_TABLE_KEYS, path, where)
        _check_bool(tdef.get('drop'), 'drop' in tdef, path, f'{where}.drop')
        # comment: str | null (null/"" = explicit delete, a valid Config op)
        if 'comment' in tdef and tdef['comment'] is not None and not isinstance(tdef['comment'], str):
            sys.exit(f'Error: {path} `{where}.comment` must be a string or null')
        # primary_key: str | list[str] | null (list = composite PK, §4.2/§6.9)
        if 'primary_key' in tdef:
            pk = tdef['primary_key']
            if not (pk is None or isinstance(pk, str)
                    or (isinstance(pk, list) and all(isinstance(x, str) for x in pk))):
                sys.exit(f'Error: {path} `{where}.primary_key` must be a string, a list of '
                         'strings (composite PK), or null')
        for mk in _CONFIG_MODE_KEYS:
            if mk in tdef and tdef[mk] not in ('merge', 'replace'):
                sys.exit(f'Error: {path} `{where}.{mk}` must be "merge" or "replace", '
                         f'got {tdef[mk]!r}')
        if 'columns' in tdef:
            _check_config_columns(tdef['columns'], path, where)
        if 'indexes' in tdef:
            _check_config_indexes(tdef['indexes'], path, where)
        if 'associations' in tdef:
            _check_config_associations(tdef['associations'], path, where)

def _check_bool(val, present, path, where):
    if present and not isinstance(val, bool):
        sys.exit(f'Error: {path} `{where}` must be true or false, got {val!r}')

def _check_config_columns(columns, path, where):
    if not isinstance(columns, list):
        sys.exit(f'Error: {path} `{where}.columns` must be a list')
    seen = set()
    for i, col in enumerate(columns):
        cw = f'{where}.columns[{i}]'
        if not isinstance(col, dict):
            sys.exit(f'Error: {path} `{cw}` must be an object')
        _reject_unknown_keys(col, _CONFIG_COLUMN_KEYS, path, cw)
        _check_bool(col.get('drop'), 'drop' in col, path, f'{cw}.drop')
        # `name` identifies the column for BOTH a fragment (add/override) and a
        # drop, so it's required either way (§4.3: ColumnFragment / ColumnDrop)
        name = col.get('name')
        if not isinstance(name, str) or not name:
            sys.exit(f'Error: {path} `{cw}` needs a non-empty string `name` '
                     f'({"to identify the column to drop" if col.get("drop") is True else "for the column"})')
        if name in seen:
            sys.exit(f'Error: {path} `{where}.columns` has a duplicate column name {name!r}')
        seen.add(name)
        if col.get('drop') is True:
            continue  # ColumnDrop = { name, drop: true }; no other fields required
        for k in ('type', 'sql_type', 'default', 'extra'):
            if k in col and not isinstance(col[k], str):
                sys.exit(f'Error: {path} `{cw}.{k}` must be a string')
        for k in ('nullable', 'primary'):
            _check_bool(col.get(k), k in col, path, f'{cw}.{k}')
        if 'comment' in col and col['comment'] is not None and not isinstance(col['comment'], str):
            sys.exit(f'Error: {path} `{cw}.comment` must be a string or null')

def _check_config_indexes(indexes, path, where):
    if not isinstance(indexes, list):
        sys.exit(f'Error: {path} `{where}.indexes` must be a list')
    seen = set()
    for i, ix in enumerate(indexes):
        iw = f'{where}.indexes[{i}]'
        if not isinstance(ix, dict):
            sys.exit(f'Error: {path} `{iw}` must be an object')
        _reject_unknown_keys(ix, _CONFIG_INDEX_KEYS, path, iw)
        _check_bool(ix.get('drop'), 'drop' in ix, path, f'{iw}.drop')
        name = ix.get('name')
        if 'name' in ix and (not isinstance(name, str) or not name):
            sys.exit(f'Error: {path} `{iw}.name` must be a non-empty string when given')
        if ix.get('drop') is True:
            # IndexDrop = { name, drop: true } — a drop is still name-
            # mandatory (§7.4): merge.py matches drops by name only, and an
            # unnamed index has no stable cross-layer identity to drop by.
            if not name:
                sys.exit(f'Error: {path} `{iw}` needs a non-empty string `name` '
                         '(an index drop must be named)')
            if name in seen:
                sys.exit(f'Error: {path} `{where}.indexes` has a duplicate index name {name!r}')
            seen.add(name)
            continue
        cols = ix.get('columns')
        if (not isinstance(cols, list) or not cols
                or any(not isinstance(c, str) for c in cols)):
            sys.exit(f'Error: {path} `{iw}.columns` must be a non-empty list of strings')
        _check_bool(ix.get('unique'), 'unique' in ix, path, f'{iw}.unique')
        # A non-drop (add/override) index is name-OPTIONAL (Sol relaxation
        # #1 / full-fidelity --emit-config round trip: a DB-sourced unnamed
        # index has no name to re-emit, and merge.py already supports
        # unnamed-index identity by column tuple). Identity for THIS
        # config-internal duplicate check is the given name when present,
        # else the column tuple ALONE — matching merge.py's own unnamed-index
        # key (`tuple(columns)`, deliberately NOT including `unique`, §7.4).
        # Keying on (columns, unique) here would let a unique + non-unique
        # unnamed pair on the same columns pass load only to be silently
        # collapsed into one at merge (conflicting-value warning, arbitrary
        # winner) — so we reject that pair up front instead.
        identity = name if name else tuple(cols)
        if identity in seen:
            sys.exit(f'Error: {path} `{where}.indexes` has a duplicate index '
                     f'{"name" if name else "columns"} {identity!r}')
        seen.add(identity)

def _config_assoc_identity(a):
    """Identity for an association fragment/drop, used only for Config-internal
    duplicate detection. It IS the runtime association_key (§8.1) — not a copy
    of its rule — so the two can never disagree about what counts as "the
    same" edge (e.g. `through: orders` vs `through: archived_orders` stay
    distinct; the Rails alias pattern `user` + `author` on one FK is not a
    duplicate). The owning table is the same for every association compared
    here, so it is left out."""
    return association_key(None, a)

def _check_config_associations(assocs, path, where):
    if not isinstance(assocs, list):
        sys.exit(f'Error: {path} `{where}.associations` must be a list')
    seen = set()
    for i, a in enumerate(assocs):
        aw = f'{where}.associations[{i}]'
        if not isinstance(a, dict):
            sys.exit(f'Error: {path} `{aw}` must be an object')
        _reject_unknown_keys(a, _CONFIG_ASSOC_KEYS, path, aw)
        _check_bool(a.get('drop'), 'drop' in a, path, f'{aw}.drop')
        # foreign_key is single-column only this release (§4.2/§18): a list is
        # a composite FK — reject it explicitly rather than silently mishandle
        if 'foreign_key' in a and a['foreign_key'] is not None:
            fk = a['foreign_key']
            if isinstance(fk, list):
                sys.exit(f'Error: {path} `{aw}.foreign_key` is a list — composite foreign '
                         'keys are not supported in this release; use a single column name')
            if not isinstance(fk, str) or not fk:
                sys.exit(f'Error: {path} `{aw}.foreign_key` must be a single column name (string)')
        if a.get('type') is not None and a.get('type') not in _CONFIG_ASSOC_TYPES:
            sys.exit(f'Error: {path} `{aw}.type` must be one of '
                     f'{", ".join(sorted(_CONFIG_ASSOC_TYPES))}, got {a.get("type")!r}')
        for k in ('name', 'target', 'through'):
            if k in a and a[k] is not None and not isinstance(a[k], str):
                sys.exit(f'Error: {path} `{aw}.{k}` must be a string')
        _check_bool(a.get('polymorphic'), 'polymorphic' in a, path, f'{aw}.polymorphic')

        if a.get('drop') is True:
            # AssociationDrop identity is role-dependent (§4.3): the FK-holding
            # side needs target+foreign_key; a collection/inverse needs
            # type+target+name. `name` is NOT unconditionally required here (it
            # is for a fragment) — that's the Fragment-vs-Drop required-field split.
            if a.get('foreign_key'):
                if not a.get('target'):
                    sys.exit(f'Error: {path} `{aw}` is an FK-holding association drop but is '
                             'missing `target` — need `target`+`foreign_key` to identify it')
            else:
                missing = [k for k in ('type', 'target', 'name') if not a.get(k)]
                if missing:
                    sys.exit(f'Error: {path} `{aw}` cannot identify the association to drop: '
                             'give `target`+`foreign_key` (FK-holding side) or '
                             '`type`+`target`+`name` (collection/inverse); '
                             f'missing {", ".join(missing)}')
        else:
            # AssociationFragment (add/override): type, name, target all required
            missing = [k for k in ('type', 'name', 'target') if not a.get(k)]
            if missing:
                sys.exit(f'Error: {path} `{aw}` is missing required field(s): '
                         f'{", ".join(missing)} (an association needs type, name, target)')
        identity = _config_assoc_identity(a)
        if identity in seen:
            sys.exit(f'Error: {path} `{where}.associations` has a duplicate association '
                     f'(same identity {identity!r})')
        seen.add(identity)

_SAFE_HOST_OR_USER = re.compile(r'[\w.\-]+')

def assemble_config_url(config):
    """Build a mysql://, postgres://, or sqlite:// URL (per the config's
    `engine`, default mysql) from the config's connection fields, or None if
    `database` wasn't given (no connection info in the config at all).

    For mysql/postgres, each of host/port/user/database is validated against
    a safe charset before being pasted into the URL string — host/user
    containing `/`, `@`, or `:` would silently shift what urlparse reads as
    the host/port/path when the assembled string is re-parsed downstream
    (verified empirically: a host of "x@evil" produces a URL whose username
    becomes "x" and whose actual host becomes "evil"), and there is no
    decoding step anywhere downstream to undo percent-encoding, so quoting
    isn't a fix either.

    For sqlite, `database` is a local file path, not a database name —
    host/port/user don't apply (rejected outright if present) and `database`
    is pasted as-is after `sqlite:///`, which round-trips exactly with
    sqlite_path_from_url()'s "strip one leading slash" rule: a relative path
    `rel.db` becomes `sqlite:///rel.db`, an absolute path `/abs/app.db`
    becomes `sqlite:////abs/app.db` (four slashes)."""
    engine = config.get('engine', 'mysql')
    if engine not in ('mysql', 'postgres', 'postgresql', 'sqlite'):
        sys.exit(f'Error: config `engine` must be "mysql", "postgres", or "sqlite", '
                 f'got {engine!r}')
    if engine == 'sqlite':
        for k in ('host', 'port', 'user'):
            if k in config:
                sys.exit(f'Error: config {k!r} does not apply when engine is "sqlite" '
                         f'(it reads a local file)')
        db = config.get('database')
        if db is None:  # absent, or explicitly blank (e.g. a bare `database:` in YAML)
            return None
        db = str(db)
        if not db:
            sys.exit('Error: config `database` must not be blank when engine is "sqlite"')
        if '?' in db or '#' in db:
            sys.exit(f'Error: config `database` {db!r} must not contain "?" or "#" — '
                     f'those would be misread as a URL query/fragment when the sqlite:// '
                     f'URL is assembled')
        if any(ord(ch) < 0x20 or ch == '\x7f' for ch in db):
            sys.exit(f'Error: config `database` {db!r} contains control characters, '
                     f'which are not valid in a file path')
        return 'sqlite:///' + db
    db = config.get('database')
    if db is None:  # absent, or explicitly blank (e.g. a bare `database:` in YAML)
        return None
    if not re.fullmatch(r'\w+', str(db)):
        sys.exit(f'Error: config `database` {db!r} is not a valid database name')
    host = config.get('host') or '127.0.0.1'
    if not _SAFE_HOST_OR_USER.fullmatch(str(host)):
        sys.exit(f'Error: config `host` {host!r} has unsupported characters (letters/'
                 f'digits/./- only here — IPv6 and other exotic hosts need the CLI '
                 f'argument instead, not the config file)')
    port = config.get('port', 3306 if engine == 'mysql' else 5432)
    if isinstance(port, bool) or (isinstance(port, float) and not port.is_integer()):
        sys.exit(f'Error: config `port` {port!r} is not a valid port number')
    try:
        port = int(port)
        if not (1 <= port <= 65535):
            raise ValueError
    except (TypeError, ValueError):
        sys.exit(f'Error: config `port` {port!r} is not a valid port number')
    auth = ''
    if config.get('user') is not None:
        user = str(config['user'])
        if ':' in user:
            sys.exit('Error: config `user` must not contain a password (no "user:pass" '
                     'syntax) — passwords are not supported in the config file')
        if not _SAFE_HOST_OR_USER.fullmatch(user):
            sys.exit(f'Error: config `user` {user!r} has unsupported characters '
                     f'(letters/digits/./- only)')
        auth = f'{user}@'
    scheme = 'mysql' if engine == 'mysql' else 'postgres'
    return f'{scheme}://{auth}{host}:{port}/{db}'

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _framework_project_name(mroot):
    """A meaningful project name for the first normalized InputSpec's path (§10
    title fallback / D6.3). Walk from a Rails app/models dir up to the project
    root, from a prisma/schema.prisma up to the project, from a Rails
    db/schema.rb up to ITS project root (file -> parent `db` -> its parent),
    and from any other schema file up to its directory, then use the
    basename."""
    p = mroot
    if p.is_file():                                    # e.g. .../schema.prisma
        if p.suffix.lower() == '.sql':
            return p.stem                              # shop.sql -> "shop"
        if p.name == 'schema.rb' and p.parent.name == 'db':  # .../<proj>/db/schema.rb
            p = p.parent.parent
        else:
            p = p.parent
    if p.name == 'models' and p.parent.name == 'app':  # Rails app/models
        p = p.parent.parent
    elif p.name == 'prisma':                           # .../<proj>/prisma
        p = p.parent
    return p.name or 'schema'

def _resolve_title(config, url, fw_root, output):
    """Workbook/HTML title precedence (§10): config.title > DB name >
    framework project name > output filename stem > "schema"."""
    if config.get('title'):
        return config['title']
    if url:
        u = urlparse(url)
        if u.scheme == 'sqlite':
            stem = Path(u.path).stem   # sqlite:///path/to/shop.db -> "shop"
            if stem:
                return stem
        else:
            db = u.path.lstrip('/')
            if db:
                return db
    if fw_root is not None:
        return _framework_project_name(fw_root)
    if output:
        stem = Path(output).stem
        if stem:
            return stem
    return 'schema'

# ---------------------------------------------------------------------------
# `erdscope demo` — try the tool with zero setup, no database of your own.
#
# `pyproject.toml` ships this project as a single module (`py-modules =
# ["erd"]`), so examples/demo_shop.db is NOT part of the wheel — a `pip
# install`ed user has no file to point `erdscope sqlite:///...` at. Embedding
# the demo schema DDL here (it ends up inlined in erd.py by
# tools/build_single_file.py) sidesteps that entirely: `erdscope demo` builds
# a throwaway copy of the same sample database in a temp directory and runs
# it through the normal sqlite adapter pipeline, so it works identically
# whether you grabbed erd.py or did `pip install erdscope`.
#
# DEMO_SCHEMA_SQL is the same e-commerce schema as examples/build_demo_db.py
# (which now imports it from here — see that file) and, in spirit, the hosted
# demo (docs/gen_demo.py); kept byte-identical to the committed
# examples/demo_shop.db's schema so the two never drift apart.
# ---------------------------------------------------------------------------
DEMO_SCHEMA_SQL = """
CREATE TABLE users (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    email      VARCHAR(255) NOT NULL UNIQUE,
    name       VARCHAR(100) NOT NULL,
    status     INTEGER NOT NULL DEFAULT 1,   -- 1: active, 2: suspended
    created_at DATETIME NOT NULL
);

CREATE TABLE addresses (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind    VARCHAR(20) NOT NULL DEFAULT 'shipping',  -- shipping | billing
    line1   VARCHAR(200) NOT NULL,
    city    VARCHAR(100) NOT NULL,
    country CHAR(2) NOT NULL DEFAULT 'JP'
);
CREATE INDEX idx_addresses_user_kind ON addresses (user_id, kind);

CREATE TABLE products (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sku          VARCHAR(40) NOT NULL UNIQUE,
    title        VARCHAR(200) NOT NULL,
    price_cents  INTEGER NOT NULL DEFAULT 0,
    stock        INTEGER NOT NULL DEFAULT 0,
    discontinued INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE categories (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER REFERENCES categories(id),  -- self-reference
    name      VARCHAR(100) NOT NULL
);

CREATE TABLE product_categories (
    product_id  INTEGER NOT NULL REFERENCES products(id),
    category_id INTEGER NOT NULL REFERENCES categories(id),
    PRIMARY KEY (product_id, category_id)
);

CREATE TABLE orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    address_id  INTEGER NOT NULL REFERENCES addresses(id),
    state       VARCHAR(20) NOT NULL DEFAULT 'cart',  -- cart | placed | paid | shipped
    total_cents INTEGER NOT NULL DEFAULT 0,
    placed_at   DATETIME
);
CREATE INDEX idx_orders_user_state ON orders (user_id, state);

CREATE TABLE order_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         INTEGER NOT NULL REFERENCES orders(id),
    product_id       INTEGER NOT NULL REFERENCES products(id),
    quantity         INTEGER NOT NULL DEFAULT 1,
    unit_price_cents INTEGER NOT NULL
);
CREATE INDEX idx_order_items_order ON order_items (order_id);

CREATE TABLE payments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES orders(id),
    provider     VARCHAR(30) NOT NULL,   -- stripe | paypal | ...
    amount_cents INTEGER NOT NULL,
    captured_at  DATETIME
);

CREATE TABLE shipments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL UNIQUE REFERENCES orders(id),  -- 1:1 with orders
    carrier     VARCHAR(30) NOT NULL,
    tracking_no VARCHAR(60),
    shipped_at  DATETIME
);

CREATE TABLE reviews (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    user_id    INTEGER NOT NULL REFERENCES users(id),
    rating     INTEGER NOT NULL,   -- 1-5 stars
    body       TEXT,
    UNIQUE (product_id, user_id)   -- one review per product per user
);

CREATE TABLE coupons (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    code           VARCHAR(30) NOT NULL UNIQUE,
    discount_cents INTEGER NOT NULL,
    expires_at     DATETIME
);

CREATE TABLE order_coupons (
    order_id  INTEGER NOT NULL REFERENCES orders(id),
    coupon_id INTEGER NOT NULL REFERENCES coupons(id),
    PRIMARY KEY (order_id, coupon_id)
);

-- append-only audit trail: *_id columns on purpose have NO foreign keys, so
-- `--infer-fk` can demonstrate guessing edges from column names alone
CREATE TABLE activity_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER,
    order_id   INTEGER,
    action     VARCHAR(50) NOT NULL,
    created_at DATETIME NOT NULL
);
CREATE INDEX idx_logs_created ON activity_logs (created_at);
"""


def build_demo_db(path):
    """Create a fresh SQLite database at `path` from DEMO_SCHEMA_SQL (any
    existing file there is replaced). Shared by `erdscope demo` (built into a
    throwaway temp directory on every run) and examples/build_demo_db.py
    (regenerating the committed examples/demo_shop.db). Returns `path`."""
    import sqlite3
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(DEMO_SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()
    return path


def run_demo(args):
    """Handle `erdscope demo`: the CLI's `database` positional was the literal
    string "demo" (see the sentinel check in main()). Build a throwaway copy
    of the sample e-commerce database in a temp directory, point the normal
    sqlite adapter pipeline at it (as a sqlite:///<absolute path> URL, so
    every other flag — --only/--excel/--max-rows/... — still applies
    unmodified), then open the result in a browser.

    Config auto-discovery is force-disabled: a stray .erdscope.json in the
    cwd should not silently change what the demo looks like. An explicit
    --config is not an error either — it's ignored with a warning, since the
    whole point of `demo` is that it "just works" with no setup."""
    import tempfile
    import webbrowser

    if getattr(args, 'config', None):
        print('Warning: --config is ignored by `erdscope demo`', file=sys.stderr)
        args.config = None
    args.no_config = True  # also skips .erdscope.* auto-discovery (load_config)

    if not hasattr(args, 'output'):  # -o not given on the CLI — SUPPRESS default
        args.output = 'erd_demo.html'  # don't clobber a plain `erd.html` from a real run

    with tempfile.TemporaryDirectory() as tmp:
        db_path = build_demo_db(Path(tmp) / 'demo_shop.db')
        # 4-slash sqlite:// form: 3 literal slashes + the absolute path's own
        # leading slash (sqlite_path_from_url strips exactly one of them).
        args.database = 'sqlite:///' + str(db_path.resolve())
        _run_pipeline(args)  # builds, filters, and writes args.output — all
                             # while the temp db file above still exists

    # --no-html writes no page, so there is nothing to open (opening the
    # unwritten path only produces a "file not found" browser tab).
    if not getattr(args, 'no_open', False) and not getattr(args, 'no_html', False):
        try:
            webbrowser.open(Path(args.output).resolve().as_uri())
        except Exception:
            pass  # best-effort convenience only — never fail the run over it
# ---------------------------------------------------------------------------
# --emit-json — canonical JSON snapshot + content fingerprint (backlog #0)
#
# A separate, machine-readable projection of the final merged IR (post --only/
# --exclude, post notes/groups resolution), independent of the HTML/Excel
# outputs: a fixed allowlist of table keys, deterministic ordering everywhere
# order isn't already meaningful, and provenance normalized to the 5-value set
# instead of the legacy db_fk/inferred/manual/schema_fk booleans the HTML/
# Excel path still uses (serialize_for_viewer, cli.py). Pure and non-
# destructive throughout: every function here deep-copies its input before
# touching it, and never sorts in place.
# ---------------------------------------------------------------------------

# The only 5 provenance values a canonical association may carry (§9.1 in
# ir.py's docstring). Anything else is a bug upstream (merge_ir, or a plugin
# writing a bogus `provenance`) and must fail loudly here rather than emit a
# snapshot silently claiming a fabricated value.
_VALID_PROVENANCE = {'declared', 'manual', 'db_fk', 'schema_fk', 'inferred'}

# Optional column keys, omitted from the canonical column when falsy (empty
# string, None, or False) — mirrors the IR docstring's ColumnIR optionals
# minus `primary` (which has its own True-only rule below).
_OPTIONAL_COLUMN_KEYS = ('sql_type', 'default', 'extra', 'comment')


def _canonical_column(c):
    """One column -> its canonical projection. Always carries name/type/
    nullable; the rest are included only when truthy. `primary` is included
    only when True (never `"primary": false`)."""
    out = {'name': c['name'], 'type': c.get('type', ''),
           'nullable': bool(c.get('nullable', False))}
    for key in _OPTIONAL_COLUMN_KEYS:
        val = c.get(key)
        if val:
            out[key] = val
    if c.get('primary'):
        out['primary'] = True
    return out


def _canonical_indexes(indexes):
    """Indexes, each projected to name?/columns/unique, sorted by
    `(name or "", tuple(columns), unique)` for a deterministic snapshot
    regardless of the IR's original (first-seen-across-layers) order."""
    out = []
    for ix in indexes or []:
        item = {}
        if ix.get('name'):
            item['name'] = ix['name']
        item['columns'] = list(ix.get('columns', []))
        item['unique'] = bool(ix.get('unique', False))
        out.append(item)
    out.sort(key=lambda item: (item.get('name') or '', tuple(item['columns']), item['unique']))
    return out


def _association_provenance(a):
    """The association's provenance, from either IR shape (mirrors
    _assoc_provenance in ir.py, but validated against the 5-value set — a
    canonical snapshot never emits a value outside it)."""
    prov = a['provenance'] if 'provenance' in a else provenance_of(a)
    if prov not in _VALID_PROVENANCE:
        raise ValueError(f'unknown association provenance {prov!r}')
    return prov


def _association_sources(a):
    """Deduplicated, ascending-(kind, provider) `sources` for a merged-IR
    association; omitted entirely (returns None) for a legacy-shape
    association, which never carries `sources`."""
    if 'provenance' not in a:
        return None
    seen, out = set(), []
    for s in a.get('sources') or []:
        key = (s['kind'], s['provider'])
        if key not in seen:
            seen.add(key)
            out.append({'kind': s['kind'], 'provider': s['provider']})
    out.sort(key=lambda s: (s['kind'], s['provider']))
    return out


def _assoc_sort_key(item):
    """Deterministic association ordering: `(type, name or "", foreign_key or
    "", target or "", through or "", polymorphic-bit, provenance)`, with the
    canonical association's own JSON string as the final tie-breaker.
    `polymorphic` is normalized to '' / '1' (rather than left as False/True)
    so the key never mixes bool and str at the same tuple position across
    associations — Python's tuple comparison would raise TypeError comparing
    `True` to `''` the moment two associations tie on every earlier field."""
    poly_bit = '1' if item.get('polymorphic') else ''
    tie = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return (item['type'], item.get('name') or '', item.get('foreign_key') or '',
            item.get('target') or '', item.get('through') or '', poly_bit,
            item['provenance'], tie)


def _canonical_associations(associations, survivors):
    """Associations -> canonical projection: allowlisted keys only
    (type/target/name?/foreign_key?/through?/polymorphic?/provenance/
    sources?), legacy boolean flags (db_fk/inferred/manual/schema_fk) always
    dropped, dangling associations (target not in `survivors`) pruned, then
    deterministically sorted."""
    out = []
    for a in associations or []:
        target = a.get('target')
        # Prune only a *resolvable* association whose target isn't in the set
        # (e.g. --only/--exclude dropped the target table). A polymorphic
        # belongs_to carries a synthetic, tableless target (django's
        # `pluralize(to_snake(name))`, rails' association name) that is never a
        # real table — it must be KEPT, exactly as the HTML/Excel path keeps it
        # (details-pane, no edge). Pruning it on `target not in survivors` would
        # silently drop every polymorphic relation from the snapshot.
        if not a.get('polymorphic') and target not in survivors:
            continue  # dangling: --only/--exclude (or a stale fixture) left the target out
        item = {'type': a['type'], 'target': target}
        if a.get('name'):
            item['name'] = a['name']
        if a.get('foreign_key'):
            item['foreign_key'] = a['foreign_key']
        if a.get('through'):
            item['through'] = a['through']
        if a.get('polymorphic'):
            item['polymorphic'] = True
        item['provenance'] = _association_provenance(a)
        sources = _association_sources(a)
        if sources:
            item['sources'] = sources
        out.append(item)
    out.sort(key=_assoc_sort_key)
    return out


def _canonical_table(t, survivors):
    """One merged-IR table -> its canonical projection: ONLY comment?/
    columns/indexes/associations survive (fk_columns, schema_missing, and any
    other internal/plugin key are never emitted). `comment` is omitted when
    empty/None."""
    out = {}
    comment = t.get('comment')
    if comment:
        out['comment'] = comment
    out['columns'] = [_canonical_column(c) for c in t.get('columns', [])]
    out['indexes'] = _canonical_indexes(t.get('indexes'))
    out['associations'] = _canonical_associations(t.get('associations'), survivors)
    return out


def _canonical_notes(notes_data):
    """Notes, each passed through unchanged (already the viewer-resolved
    shape, `links` order already meaningful and preserved), sorted by `id`
    ascending."""
    return sorted(copy.deepcopy(notes_data), key=lambda n: n['id'])


def _canonical_groups(groups_data):
    """Groups, each with `tables` re-sorted by name ascending, the whole list
    sorted by `id` ascending."""
    out = []
    for g in groups_data:
        g = copy.deepcopy(g)
        g['tables'] = sorted(g['tables'])
        out.append(g)
    out.sort(key=lambda g: g['id'])
    return out


def canonical_schema(tables, notes_data, groups_data):
    """Project the final merged IR (+ resolved notes/groups) to the
    canonical, allowlisted, deterministically-ordered shape backing
    --emit-json. Pure: deep-copies its inputs, never mutates them, and never
    sorts in place — every list above is built fresh. `notes`/`groups` are
    omitted from the result entirely when empty/None (mirrors the DATA_JSON
    `notes`/`groups` key-omission rule in cli.py's _finish)."""
    tables = copy.deepcopy(tables)
    survivors = set(tables)
    out_tables = {name: _canonical_table(t, survivors) for name, t in tables.items()}
    schema = {'tables': out_tables}
    if notes_data:
        schema['notes'] = _canonical_notes(notes_data)
    if groups_data:
        schema['groups'] = _canonical_groups(groups_data)
    return schema


def snapshot_fingerprint(schema):
    """sha256 content fingerprint of a canonical `schema` dict, prefixed
    `sha256:`. Hashes the UTF-8 bytes of
    `json.dumps({"format": 1, "schema": schema}, sort_keys=True,
    ensure_ascii=False, separators=(",", ":"), allow_nan=False)` — sorted keys
    and a compact separator make the digest depend only on content, never on
    dict insertion order or incidental whitespace; `allow_nan=False` rejects a
    NaN/Infinity that snuck into a comment or default and would otherwise
    serialize as non-portable, non-standard JSON. `format` is folded into the
    hashed payload so a future format bump is a hard fingerprint break, never
    a silent collision with format 1."""
    payload = json.dumps({'format': 1, 'schema': schema}, sort_keys=True,
                         ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()
    return f'sha256:{digest}'


def emit_json_document(tables, notes_data, groups_data):
    """Build the full --emit-json document (as a string, trailing newline
    included): `{"format": 1, "fingerprint": "sha256:...", "schema": {...}}`,
    pretty-printed (`indent=2, sort_keys=True`) for human readability. No
    `</` escaping (unlike the HTML DATA_JSON payload) — this file is never
    embedded in a `<script>` tag. No version field by design: the snapshot's
    own fingerprint is the stable identity, not a tool version string."""
    schema = canonical_schema(tables, notes_data, groups_data)
    document = {'format': 1, 'fingerprint': snapshot_fingerprint(schema), 'schema': schema}
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True,
                      allow_nan=False) + '\n'


# ---------------------------------------------------------------------------
# --emit-config — config-authoring (YAML/JSON) projection of the final merged
# IR (backlog #1). Reuses every canonical_schema helper above for identical
# dangling-pruning, deterministic sort, and falsy-omission rules — the two
# emitters diverge only in OUTPUT SHAPE, not in which data survives:
#   - columns/indexes: byte-identical projection to --emit-json's own
#     (_canonical_column / _canonical_indexes, reused verbatim).
#   - associations: same pruning + sort as --emit-json's
#     (_canonical_associations, reused), minus provenance/sources — a
#     config-only reimport can never carry either (merge_ir always assigns
#     config-kind associations 'manual' provenance; the config association
#     input format has no field for provenance/sources at all).
#   - composite primary keys (P1/E-2): re-derived here from column.primary
#     IN COLUMN ORDER, never from the IR's own `primary_key` field — a
#     DB-sourced composite PK's `primary_key` names only its FIRST column
#     (merge.py:312's _normalize_primary_key docstring), so reading it here
#     would silently truncate the PK on reimport. A single-column PK stays a
#     plain column `primary: true`; only 2+ primary columns promote to a
#     table-level `primary_key: [...]`.
#
# This is intentionally NOT a full round trip: provenance, `sources`, the
# legacy db_fk/inferred/manual/schema_fk flags, and the config drop/*_mode
# OPERATIONS are all gone after one pass through the merged IR — a
# config-only reimport of this file reaches "level1" (materially the same
# schema — same tables/columns/types/nullability/defaults, same primary-key
# COLUMN SETS, same indexes as (columns, unique) sets, same associations as
# (type, target, foreign_key, through, polymorphic) tuples, same
# comments/notes/groups), not a byte-identical config source.
# ---------------------------------------------------------------------------

def _config_associations(associations, survivors):
    """Config-authoring projection of one table's associations: identical
    dangling-pruning and deterministic sort to _canonical_associations
    (reused directly), but WITHOUT provenance/sources — the config
    association shape (type/target/name?/foreign_key?/through?/
    polymorphic?) has no field for either, and a config-only reimport
    resolves every association to 'manual' provenance regardless of what it
    originally was."""
    out = []
    for item in _canonical_associations(associations, survivors):
        entry = {'type': item['type'], 'target': item['target']}
        for key in ('name', 'foreign_key', 'through', 'polymorphic'):
            if key in item:
                entry[key] = item[key]
        out.append(entry)
    return out


def _config_table(t, survivors):
    """One merged-IR table -> its config-authoring TableFragment (the shape
    config.py's _CONFIG_TABLE_KEYS allow-list accepts on load): comment
    (falsy-omitted, same rule as _canonical_table), primary_key (ONLY for a
    genuine composite PK — 2+ columns flagged primary; a single-column PK
    stays a plain column `primary: true`, per P1/E-2), columns/indexes
    (byte-identical to --emit-json's own projection), associations (see
    _config_associations above)."""
    out = {}
    comment = t.get('comment')
    if comment:
        out['comment'] = comment
    columns = t.get('columns', [])
    # Composite-PK detection is column-primary-FLAG based, NOT primary_key-
    # FIELD based (P1/E-2) — see the module-level comment above.
    primary_cols = [c['name'] for c in columns if c.get('primary')]
    if len(primary_cols) >= 2:
        out['primary_key'] = primary_cols
    out['columns'] = [_canonical_column(c) for c in columns]
    out['indexes'] = _canonical_indexes(t.get('indexes'))
    out['associations'] = _config_associations(t.get('associations'), survivors)
    return out


def _config_note(n):
    """One resolved (viewer-shape) note -> its config `notes:` INPUT
    projection — the inverse of providers.resolve_and_validate_notes.
    global/table targets pass through almost as-is. A relation target
    re-derives the FULL narrowing key (name/foreign_key/through/assoc_type/
    polymorphic ALL present, explicit `null` wherever the resolved
    association carries no value for that field — never simply omitted) so
    that reimporting resolves back to the exact one association this note
    came from: resolve_and_validate_notes's null-vs-absent narrowing
    (providers.py, Sol relaxation #2) treats an explicit `null` here as "the
    field must be absent on the match" and an OMITTED key as "don't care" —
    only the former is unambiguous enough for a lossless reimport."""
    scope = n['scope']
    if scope == 'global':
        target = {'type': 'global'}
    elif scope == 'table':
        target = {'type': 'table', 'table': n['table']}
    else:  # relation
        target = {
            'type': 'relation',
            'source_table': n['source_table'],
            'target_table': n['target'],
            'name': n['name'],
            'foreign_key': n.get('foreign_key'),
            'through': n.get('through'),
            'assoc_type': n['type'],
            'polymorphic': bool(n.get('polymorphic')),
        }
    entry = {'id': n['id'], 'target': target}
    if n.get('title'):
        entry['title'] = n['title']
    entry['text'] = n['text']
    if n.get('links'):
        entry['links'] = n['links']
    return entry


def config_document(tables, notes_data, groups_data, title=None):
    """Build the --emit-config document: the final merged IR (+ resolved
    notes/groups), projected to the CONFIG AUTHORING shape (config.py's
    accepted top-level keys — version/title?/tables/notes?/groups?) instead
    of --emit-json's read-only snapshot shape. Pure: deep-copies its inputs,
    never mutates them. `title` is omitted when falsy; `notes`/`groups` are
    omitted entirely when empty/None, mirroring canonical_schema."""
    tables = copy.deepcopy(tables)
    survivors = set(tables)
    out_tables = {name: _config_table(t, survivors) for name, t in tables.items()}
    doc = {'version': 1, 'tables': out_tables}
    if title:
        doc['title'] = title
    if notes_data:
        doc['notes'] = [_config_note(n) for n in _canonical_notes(notes_data)]
    if groups_data:
        doc['groups'] = _canonical_groups(groups_data)
    return doc


def config_json_text(document):
    """--emit-config FILE.json (and `-` stdout, JSON by default) text: same
    conventions as emit_json_document — indent=2, sort_keys=True,
    ensure_ascii=False, trailing newline — for a diff-friendly file whose
    bytes depend only on content, never dict insertion order."""
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True,
                      allow_nan=False) + '\n'


def config_yaml_text(document):
    """--emit-config FILE.yml/.yaml text (Sol relaxation #6). Deterministic
    (`default_flow_style=False`, `allow_unicode=True`, `sort_keys=True` — the
    same "stable regardless of dict insertion order" guarantee as the JSON
    path's `sort_keys=True`) YAML dump, with a custom string representer
    that:
      - forces literal block style (`|`) for any string containing a
        newline, so long note/comment text stays human-readable instead of
        PyYAML's default folded-quote style (one value, blank-line-joined);
      - explicitly quotes any OTHER plain scalar that YAML's own
        implicit-typing resolver would resolve to a non-string tag — the
        "Norway problem" (bare no/yes/on/off/true/false -> bool), a
        leading-zero digit string misread as octal, or any bare
        numeric-looking string misread as int/float/timestamp — so a config
        string value is guaranteed, not just incidentally, to round-trip as
        the SAME string the next time `--config` loads this file (belt and
        suspenders: PyYAML's own default emitter already avoids most of
        these by checking the identical resolver before choosing plain
        style, but doing it here explicitly makes the guarantee independent
        of that emitter-internal behavior).
    Requires PyYAML to be importable — the caller (cli.py) checks that up
    front and exits with a clear, no-fallback error before ever reaching
    here, per Sol relaxation #6 ("no JSON fallback" for a requested .yml/
    .yaml path)."""
    import yaml

    class _ConfigDumper(yaml.SafeDumper):
        pass

    resolver = yaml.resolver.Resolver()

    def _represent_str(dumper, value):
        if '\n' in value:
            return dumper.represent_scalar('tag:yaml.org,2002:str', value, style='|')
        tag = resolver.resolve(yaml.ScalarNode, value, (True, False))
        style = None if tag == 'tag:yaml.org,2002:str' else "'"
        return dumper.represent_scalar('tag:yaml.org,2002:str', value, style=style)

    _ConfigDumper.add_representer(str, _represent_str)
    return yaml.dump(document, Dumper=_ConfigDumper, default_flow_style=False,
                     allow_unicode=True, sort_keys=True, width=1 << 20)
# ---------------------------------------------------------------------------
# schema diff / drift (backlog #2) — level1 semantic diff between two
# canonical schemas (emit.py's canonical_schema shape:
# {tables: {...}, notes?: [...], groups?: [...]}), driving the --diff CI
# drift gate in cli.py.
#
# Direction (fixed, documented once here — every helper below honors it):
# `left` is the CURRENT run's canonical_schema; `right` is the BASE snapshot
# being compared against (an --emit-json document's `schema`). At every
# level (tables, columns, indexes, associations, notes, groups):
#   added   = present in `left` (current) only  — new since the snapshot
#   removed = present in `right` (base) only     — gone since the snapshot
# This never inverts at a sub-level: a table's added columns are still
# "present in the current run's version of that table only", etc.
#
# level1 identity (materially-the-same-schema, not byte-identical — the same
# notion --emit-config's docstring in emit.py already defines):
#   - tables/notes/groups: matched by name/id; a matched pair with any field
#     difference is "changed" (differing fields enumerated with old/new).
#   - columns: matched by name; changed = any of type/sql_type/nullable/
#     primary/default/extra/comment differs (differing fields enumerated).
#   - indexes: matched by (tuple(columns), unique) — name is NOT part of
#     identity, so a bare rename is invisible at level1; indexes are pure
#     added/removed, never "changed".
#   - associations: matched by (type, target, name, foreign_key, through,
#     polymorphic) — provenance/sources excluded by default (they describe
#     WHERE an association came from, not what it means at level1); pass
#     include_provenance=True to fold them into identity too. A "changed"
#     association (e.g. retargeted foreign_key) has no separate
#     representation: it is the OLD identity removed + the NEW identity
#     added — exactly emit.py's association-diff wording.
#
# Known level1 limitations (documented, by design — the same "level1 material
# meaning, not byte identity" line --emit-config draws):
#   - an empty-string column default and "no default at all" look identical in
#     every canonical schema (no provider distinguishes the two on read), so
#     this diff cannot detect that specific change.
#   - a pure column REORDER is invisible: columns are matched by name, so the
#     same columns in a different order compare equal. (canonical_schema keeps
#     column order and the fingerprint is order-sensitive, so a reorder still
#     fails the fingerprint fast path and falls through to this order-agnostic
#     deep compare — landing on "no difference". fingerprint = byte identity;
#     diff = level1 meaning.)
# ---------------------------------------------------------------------------

_COLUMN_FIELDS = ('type', 'sql_type', 'nullable', 'primary', 'default', 'extra', 'comment')
_COLUMN_FIELD_FALSY_DEFAULTS = {'nullable': False, 'primary': False}


def _column_field(col, field):
    """A canonical column's value for `field`, defaulting exactly the way
    emit.py's _canonical_column omits it: '' for the falsy-omitted string
    fields (sql_type/default/extra/comment; `type` is always present so this
    default never actually applies to it), False for nullable/primary."""
    return col.get(field, _COLUMN_FIELD_FALSY_DEFAULTS.get(field, ''))


def _diff_columns(left_cols, right_cols):
    left_by_name = {c['name']: c for c in left_cols}
    right_by_name = {c['name']: c for c in right_cols}
    added = sorted(set(left_by_name) - set(right_by_name))
    removed = sorted(set(right_by_name) - set(left_by_name))
    changed = {}
    for name in sorted(set(left_by_name) & set(right_by_name)):
        l, r = left_by_name[name], right_by_name[name]
        fields = {}
        for f in _COLUMN_FIELDS:
            lv, rv = _column_field(l, f), _column_field(r, f)
            if lv != rv:
                fields[f] = {'old': rv, 'new': lv}
        if fields:
            changed[name] = {'fields': fields}
    return {'added': added, 'removed': removed, 'changed': changed}


def _index_identity(ix):
    return (tuple(ix.get('columns', [])), bool(ix.get('unique', False)))


def _index_repr(ix):
    return {'columns': list(ix.get('columns', [])), 'unique': bool(ix.get('unique', False))}


def _diff_indexes(left_idx, right_idx):
    # First-seen-wins on a duplicate identity (shouldn't happen for a
    # genuinely canonical schema, but a hand-built/adversarial right-hand
    # snapshot must not crash the diff over it).
    left_by_id, right_by_id = {}, {}
    for ix in left_idx:
        left_by_id.setdefault(_index_identity(ix), ix)
    for ix in right_idx:
        right_by_id.setdefault(_index_identity(ix), ix)
    added_ids = sorted(set(left_by_id) - set(right_by_id))
    removed_ids = sorted(set(right_by_id) - set(left_by_id))
    added = [_index_repr(left_by_id[i]) for i in added_ids]
    removed = [_index_repr(right_by_id[i]) for i in removed_ids]
    return {'added': added, 'removed': removed}


def _assoc_identity(a, include_provenance):
    identity = (a['type'], a.get('target') or '', a.get('name') or '',
                a.get('foreign_key') or '', a.get('through') or '',
                bool(a.get('polymorphic')))
    if include_provenance:
        sources = tuple(sorted((s['kind'], s['provider']) for s in a.get('sources') or []))
        identity = identity + (a.get('provenance') or '', sources)
    return identity


def _assoc_repr(a, include_provenance):
    out = {'type': a['type'], 'target': a.get('target')}
    for key in ('name', 'foreign_key', 'through'):
        if a.get(key):
            out[key] = a[key]
    if a.get('polymorphic'):
        out['polymorphic'] = True
    if include_provenance:
        if a.get('provenance'):
            out['provenance'] = a['provenance']
        if a.get('sources'):
            out['sources'] = a['sources']
    return out


def _diff_associations(left_assoc, right_assoc, include_provenance):
    left_by_id, right_by_id = {}, {}
    for a in left_assoc:
        left_by_id.setdefault(_assoc_identity(a, include_provenance), a)
    for a in right_assoc:
        right_by_id.setdefault(_assoc_identity(a, include_provenance), a)
    added_ids = sorted(set(left_by_id) - set(right_by_id))
    removed_ids = sorted(set(right_by_id) - set(left_by_id))
    added = [_assoc_repr(left_by_id[i], include_provenance) for i in added_ids]
    removed = [_assoc_repr(right_by_id[i], include_provenance) for i in removed_ids]
    return {'added': added, 'removed': removed}


def _table_comment(t):
    return t.get('comment') or ''


def _diff_table(left_t, right_t, include_provenance):
    """One matched (same-name) table pair -> its diff entry, or {} when the
    two are level1-identical (comment + columns + indexes + associations all
    equal) — the caller uses truthiness to decide whether the table belongs
    in the `changed` map at all."""
    out = {}
    lc, rc = _table_comment(left_t), _table_comment(right_t)
    if lc != rc:
        out['comment'] = {'old': rc, 'new': lc}
    columns = _diff_columns(left_t.get('columns', []), right_t.get('columns', []))
    if columns['added'] or columns['removed'] or columns['changed']:
        out['columns'] = columns
    indexes = _diff_indexes(left_t.get('indexes', []), right_t.get('indexes', []))
    if indexes['added'] or indexes['removed']:
        out['indexes'] = indexes
    associations = _diff_associations(left_t.get('associations', []),
                                      right_t.get('associations', []), include_provenance)
    if associations['added'] or associations['removed']:
        out['associations'] = associations
    return out


def _diff_tables(left_tables, right_tables, include_provenance):
    added = sorted(set(left_tables) - set(right_tables))
    removed = sorted(set(right_tables) - set(left_tables))
    changed = {}
    for name in sorted(set(left_tables) & set(right_tables)):
        d = _diff_table(left_tables[name], right_tables[name], include_provenance)
        if d:
            changed[name] = d
    return {'added': added, 'removed': removed, 'changed': changed}


# A note's full identity envelope beyond id/text/title/links — which of these
# keys are actually present on a given note depends on its `scope` (global/
# table/relation; see providers.resolve_and_validate_notes's shared-contract
# entry shapes), so comparing the union of possibly-present keys covers every
# scope combination (including a note changing scope entirely) without
# special-casing any one of them.
_NOTE_FIELDS = ('scope', 'table', 'source_table', 'target', 'type', 'name',
                'foreign_key', 'through', 'polymorphic', 'title', 'text', 'links')


def _diff_note(l, r):
    fields = {}
    for f in _NOTE_FIELDS:
        lv, rv = l.get(f), r.get(f)
        if lv != rv:
            fields[f] = {'old': rv, 'new': lv}
    return {'fields': fields} if fields else {}


def _diff_notes(left_notes, right_notes):
    left_by_id = {n['id']: n for n in left_notes or []}
    right_by_id = {n['id']: n for n in right_notes or []}
    added = sorted(set(left_by_id) - set(right_by_id))
    removed = sorted(set(right_by_id) - set(left_by_id))
    changed = {}
    for nid in sorted(set(left_by_id) & set(right_by_id)):
        d = _diff_note(left_by_id[nid], right_by_id[nid])
        if d:
            changed[nid] = d
    return {'added': added, 'removed': removed, 'changed': changed}


def _diff_group(l, r):
    out = {}
    lt, rt = set(l.get('tables', [])), set(r.get('tables', []))
    if lt != rt:
        out['tables'] = {'added': sorted(lt - rt), 'removed': sorted(rt - lt)}
    lti, rti = l.get('title') or '', r.get('title') or ''
    if lti != rti:
        out['title'] = {'old': rti, 'new': lti}
    lco, rco = l.get('color') or '', r.get('color') or ''
    if lco != rco:
        out['color'] = {'old': rco, 'new': lco}
    return out


def _diff_groups(left_groups, right_groups):
    left_by_id = {g['id']: g for g in left_groups or []}
    right_by_id = {g['id']: g for g in right_groups or []}
    added = sorted(set(left_by_id) - set(right_by_id))
    removed = sorted(set(right_by_id) - set(left_by_id))
    changed = {}
    for gid in sorted(set(left_by_id) & set(right_by_id)):
        d = _diff_group(left_by_id[gid], right_by_id[gid])
        if d:
            changed[gid] = d
    return {'added': added, 'removed': removed, 'changed': changed}


def schema_diff(left_schema, right_schema, *, include_provenance=False):
    """The level1 diff between two canonical schemas (emit.py's
    canonical_schema shape). Pure: only reads `left_schema`/`right_schema`,
    never mutates either. See the module docstring above for the fixed
    left=current/right=base direction and the per-level identity rules.
    Returns a deterministic dict — every level is {added, removed, changed},
    each already sorted/keyed for a stable render_json()."""
    left_tables = left_schema.get('tables', {})
    right_tables = right_schema.get('tables', {})
    return {
        'tables': _diff_tables(left_tables, right_tables, include_provenance),
        'notes': _diff_notes(left_schema.get('notes'), right_schema.get('notes')),
        'groups': _diff_groups(left_schema.get('groups'), right_schema.get('groups')),
    }


def empty_schema_diff():
    """The all-empty diff shape schema_diff() would return for two
    level1-identical schemas — used by cli.py's fingerprint fast path so a
    fingerprint match can skip the deep compare entirely while still handing
    render_text/render_json/diff_is_empty the exact shape they expect."""
    def _section():
        return {'added': [], 'removed': [], 'changed': {}}
    return {'tables': _section(), 'notes': _section(), 'groups': _section()}


def diff_is_empty(diff):
    """True when `diff` (schema_diff()'s or empty_schema_diff()'s return
    value) carries no difference at all in any of tables/notes/groups."""
    return all(not diff[section]['added'] and not diff[section]['removed']
              and not diff[section]['changed'] for section in ('tables', 'notes', 'groups'))


def render_json(diff) -> str:
    """--diff-format json rendering: same conventions as emit.py's own JSON
    writers — indent=2, sort_keys=True, ensure_ascii=False, trailing
    newline — so the text is diff-friendly and depends only on content."""
    return json.dumps(diff, indent=2, sort_keys=True, ensure_ascii=False) + '\n'


def _fmt_change(old, new):
    return f'{old!r} -> {new!r}'


def _fmt_fields(fields):
    return ', '.join(f'{k}: {_fmt_change(v["old"], v["new"])}' for k, v in sorted(fields.items()))


def _assoc_label(item):
    bits = [item['type'], item.get('target') or '']
    if item.get('name'):
        bits.append(f'name={item["name"]}')
    if item.get('foreign_key'):
        bits.append(f'fk={item["foreign_key"]}')
    if item.get('through'):
        bits.append(f'through={item["through"]}')
    if item.get('polymorphic'):
        bits.append('polymorphic')
    if item.get('provenance'):
        bits.append(f'provenance={item["provenance"]}')
    return ' '.join(bits)


def _index_label(item):
    return f'({", ".join(item["columns"])}) unique={item["unique"]}'


def _render_table_detail(td, indent='      '):
    lines = []
    if 'comment' in td:
        lines.append(f'{indent}comment: {_fmt_change(td["comment"]["old"], td["comment"]["new"])}')
    if 'columns' in td:
        c = td['columns']
        for name in c['added']:
            lines.append(f'{indent}+ column {name}')
        for name in c['removed']:
            lines.append(f'{indent}- column {name}')
        for name in sorted(c['changed']):
            lines.append(f'{indent}~ column {name} ({_fmt_fields(c["changed"][name]["fields"])})')
    if 'indexes' in td:
        ix = td['indexes']
        for item in ix['added']:
            lines.append(f'{indent}+ index {_index_label(item)}')
        for item in ix['removed']:
            lines.append(f'{indent}- index {_index_label(item)}')
    if 'associations' in td:
        asc = td['associations']
        for item in asc['added']:
            lines.append(f'{indent}+ association {_assoc_label(item)}')
        for item in asc['removed']:
            lines.append(f'{indent}- association {_assoc_label(item)}')
    return lines


def render_text(diff) -> str:
    """--diff-format text (default) rendering: a summary line, then one
    section per top-level kind (tables/notes/groups) with +added/-removed/
    ~changed detail lines. No ANSI color (optional per spec; kept plain for
    simplicity and CI-log friendliness)."""
    t, n, g = diff['tables'], diff['notes'], diff['groups']
    total_added = len(t['added']) + len(n['added']) + len(g['added'])
    total_removed = len(t['removed']) + len(n['removed']) + len(g['removed'])
    total_changed = len(t['changed']) + len(n['changed']) + len(g['changed'])
    if not (total_added or total_removed or total_changed):
        return 'No schema differences.\n'

    lines = [f'{total_added} added, {total_removed} removed, {total_changed} changed', '']

    if t['added'] or t['removed'] or t['changed']:
        lines.append('tables:')
        for name in t['added']:
            lines.append(f'  + {name}')
        for name in t['removed']:
            lines.append(f'  - {name}')
        for name in sorted(t['changed']):
            lines.append(f'  ~ {name}')
            lines.extend(_render_table_detail(t['changed'][name]))
        lines.append('')

    if n['added'] or n['removed'] or n['changed']:
        lines.append('notes:')
        for nid in n['added']:
            lines.append(f'  + {nid}')
        for nid in n['removed']:
            lines.append(f'  - {nid}')
        for nid in sorted(n['changed']):
            lines.append(f'  ~ {nid} ({_fmt_fields(n["changed"][nid]["fields"])})')
        lines.append('')

    if g['added'] or g['removed'] or g['changed']:
        lines.append('groups:')
        for gid in g['added']:
            lines.append(f'  + {gid}')
        for gid in g['removed']:
            lines.append(f'  - {gid}')
        for gid in sorted(g['changed']):
            lines.append(f'  ~ {gid}')
            gd = g['changed'][gid]
            if 'tables' in gd:
                for tn in gd['tables']['added']:
                    lines.append(f'      + table {tn}')
                for tn in gd['tables']['removed']:
                    lines.append(f'      - table {tn}')
            if 'title' in gd:
                lines.append(f'      title: {_fmt_change(gd["title"]["old"], gd["title"]["new"])}')
            if 'color' in gd:
                lines.append(f'      color: {_fmt_change(gd["color"]["old"], gd["color"]["new"])}')
        lines.append('')

    return '\n'.join(lines).rstrip('\n') + '\n'


_VIEWER_ITEM_KEYS = {
    'columns': ('name', 'type', 'sql_type', 'nullable', 'primary', 'default', 'extra', 'comment'),
    'indexes': ('name', 'columns', 'unique'),
    'associations': ('type', 'name', 'target', 'foreign_key', 'through', 'polymorphic',
                     'db_fk', 'schema_fk', 'manual', 'inferred'),
}


def _snapshot_table_for_viewer(t):
    """A snapshot is a file somebody may have edited: only the keys the viewer
    knows get into the page, so it can't carry viewer-only ones such as `lint`."""
    out = {key: [{k: x[k] for k in keys if k in x} for x in t.get(key) or []]
           for key, keys in _VIEWER_ITEM_KEYS.items()}
    if t.get('comment'):
        out['comment'] = t['comment']
    return out


def diff_viewer_tables(left_tables, right_tables, left_schema, right_schema, diff,
                       include_provenance=False):
    """Tables for the --diff-html viewer: the current tables plus everything the
    snapshot had and this run doesn't, each difference marked with
    `diff: 'added' | 'removed' | 'changed'` on the table / column / index /
    association it belongs to (a changed column or table comment also carries
    `diff_fields` {field: {old, new}}).

    `left_tables`/`right_tables` are in the serialize_for_viewer shape;
    `left_schema`/`right_schema` are the canonical schemas `diff` was made from.
    Pure: returns new dicts."""
    out = copy.deepcopy(left_tables)
    old = {name: _snapshot_table_for_viewer(t) for name, t in copy.deepcopy(right_tables).items()}
    td = diff['tables']

    def fk_columns(t):
        return sorted({a['foreign_key'] for a in t.get('associations', []) if a.get('foreign_key')})

    def mark_all(t, status):
        t['diff'] = status
        for key in ('columns', 'indexes', 'associations'):
            for item in t.get(key, []):
                item['diff'] = status

    for name in td['added']:
        mark_all(out[name], 'added')
    for name in td['removed']:
        t = out[name] = old[name]
        for ix in t['indexes']:
            ix.setdefault('name', '')
        t['fk_columns'] = fk_columns(t)
        mark_all(t, 'removed')

    for name, d in td['changed'].items():
        t, was = out[name], old[name]
        t['diff'] = 'changed'
        if 'comment' in d:
            t['diff_fields'] = {'comment': d['comment']}
        cols = d.get('columns', {'added': [], 'removed': [], 'changed': {}})
        for c in t['columns']:
            if c['name'] in cols['added']:
                c['diff'] = 'added'
            elif c['name'] in cols['changed']:
                c['diff'] = 'changed'
                c['diff_fields'] = cols['changed'][c['name']]['fields']
        # a removed column goes back to where it was: after its old neighbour
        prev = None
        for c in was.get('columns', []):
            if c['name'] in cols['removed']:
                at = next((i + 1 for i, x in enumerate(t['columns']) if x['name'] == prev), 0)
                t['columns'].insert(at, {**c, 'diff': 'removed'})
            prev = c['name']
        for key, identity in (('indexes', _index_identity),
                              ('associations', lambda a: _assoc_identity(a, include_provenance))):
            # identities come from the canonical schemas: the viewer shape has
            # no provenance left to compare
            now_ids = {identity(x) for x in left_schema['tables'][name].get(key, [])}
            old_ids = {identity(x) for x in right_schema['tables'][name].get(key, [])}
            plain = _index_identity if key == 'indexes' else (lambda a: _assoc_identity(a, False))
            now_new = {i[:6] if key == 'associations' else i for i in now_ids - old_ids}
            gone = {i[:6] if key == 'associations' else i for i in old_ids - now_ids}
            for x in t.get(key, []):
                if plain(x) in now_new:
                    x['diff'] = 'added'
            for x in was.get(key, []):
                if plain(x) in gone:
                    x.setdefault('name', '')
                    t.setdefault(key, []).append({**x, 'diff': 'removed'})
        t['fk_columns'] = fk_columns(t)
    return out


def diff_viewer_summary(diff, base):
    """The `diff` key of the --diff-html payload. `other` counts the note and
    group differences, which only the text/JSON report spells out."""
    return {'base': base,
            'added': len(diff['tables']['added']), 'removed': len(diff['tables']['removed']),
            'changed': len(diff['tables']['changed']),
            'other': sum(len(diff[s][k]) for s in ('notes', 'groups')
                         for k in ('added', 'removed', 'changed'))}
# ---------------------------------------------------------------------------
# --lint — schema review findings on the final merged IR.
#
# A finding must be worth reading, so each rule only looks at tables whose
# source can actually answer it: application code rarely states every index or
# the exact column type, so the index and type rules need a table read from a
# database, db/schema.rb or a .sql file (`LintScope.physical`). Pure: never mutates tables.
# ---------------------------------------------------------------------------

LINT_RULES = {  # rule -> severity; only warnings make --lint-fail exit 1
    'missing-primary-key': 'warning',
    'fk-without-index': 'warning',
    'fk-type-mismatch': 'warning',
    'isolated-table': 'info',
}


def lint_scope(layers):
    """What the source layers can tell the rules:
    `physical` {table: provider} — read from a database (which wins, as its column
    types do in the merge), db/schema.rb or a .sql file;
    `keyed` {table} — its source states primary keys (everything except a table
    known only from application code);
    `fks` {table: [{columns, target, ref_columns}]} — foreign-key constraints as
    declared, before the merge folds them into the models' relations. A
    ref_columns entry is '' for "the primary key", None when unknown;
    `vague_pk` {table} — integer or bigint, the source doesn't say which;
    `other_key` {(table, column)} — a relation declared to another unique column."""
    physical, kinds, fks, vague_pk, other_key = {}, {}, {}, set(), set()
    for layer in layers:
        kind, provider = layer['source']['kind'], layer['source']['provider']
        for tname, t in layer['tables'].items():
            kinds.setdefault(tname, set()).add(kind)
            if kind == 'db' or (provider in ('rails.schema', 'sql') and tname not in physical):
                physical[tname] = provider
            for fk in t.get('_fks', []):
                if fk not in fks.setdefault(tname, []):
                    fks[tname].append(fk)
            if t.get('_implicit_pk'):
                vague_pk.add(tname)
            other_key.update((tname, c) for c in t.get('_other_key_fks', []))
    keyed = {t for t, ks in kinds.items()
             if ks & {'db', 'schema', 'sketch'} or ks == {'config'}}
    return {'physical': physical, 'keyed': keyed, 'fks': fks, 'other_key': other_key,
            'vague_pk': {t for t in vague_pk if 'db' not in kinds[t]}}


def _lint_pk_columns(t):
    pk = t.get('primary_key')
    if pk:
        return [pk] if isinstance(pk, str) else list(pk)
    return [c['name'] for c in t.get('columns', []) if c.get('primary')]


def _lint_has_key(t):
    """A primary key, or a unique index over NOT NULL columns only."""
    if _lint_pk_columns(t):
        return True
    not_null = {c['name'] for c in t.get('columns', []) if not c.get('nullable')}
    return any(ix.get('unique') and not ix.get('_partial') and set(ix['columns']) <= not_null
               for ix in t.get('indexes', []))


def _lint_owned_fks(t):
    """(association, column) for each FK column that lives on this table. A
    has_one's foreign_key is on the OTHER table unless a database constraint
    produced it (see mysql_ir)."""
    cols = {c['name']: c for c in t.get('columns', [])}
    for a in t.get('associations', []):
        col = cols.get(a.get('foreign_key'))
        if col is not None and (a['type'] == 'belongs_to' or (
                a['type'] == 'has_one' and _assoc_provenance(a) in ('db_fk', 'schema_fk'))):
            yield a, col


def _lint_type_family(type_, provider):
    type_ = (type_ or '').lower()
    if type_ in ('string', 'text', 'char', 'citext'):
        return 'string'
    if provider == 'sqlite' and type_ in ('integer', 'bigint'):
        return 'integer'  # one storage class in SQLite
    return type_


def _lint_covered(t, columns):
    """An index (or the primary key) starts with these columns, in any order."""
    keys = [ix['columns'] for ix in t.get('indexes', [])]
    pk = _lint_pk_columns(t)
    # a composite key's column order is only known from its index, if listed
    if not any(set(k) == set(pk) for k in keys):
        keys.append(pk)
    return any(set(k[:len(columns)]) == set(columns) for k in keys if len(k) >= len(columns))


def lint_tables(tables, scope):
    """Findings as [{rule, severity, table, column?, message}], sorted."""
    physical, keyed = scope['physical'], scope['keyed']
    found = {}

    def add(rule, table, message, column=None):
        item = {'rule': rule, 'severity': LINT_RULES[rule], 'table': table, 'message': message}
        if column:
            item['column'] = column
        found.setdefault((table, rule, column or '', message), item)

    def check_type(tname, name, target, ref):
        """`ref`: the referenced column, '' = the primary key, None = unknown."""
        if ref is None or target not in physical:
            return
        cols = {c['name']: c for c in tables[target].get('columns', [])}
        pk = _lint_pk_columns(tables[target])
        if ref == '':
            ref = pk[0] if len(pk) == 1 else None
        if ref not in cols:
            return
        ours = next(c for c in tables[tname]['columns'] if c['name'] == name).get('type')
        theirs = cols[ref].get('type')
        if not ours or not theirs or (_lint_type_family(ours, physical[tname])
                                      == _lint_type_family(theirs, physical[target])):
            return
        if target in scope.get('vague_pk', ()) and pk == [ref] and {ours, theirs} == {'integer', 'bigint'}:
            return
        add('fk-type-mismatch', tname, f'{name} is {ours}, but {target}.{ref} is {theirs}', name)

    linked = set()
    for tname, t in tables.items():
        for a in t.get('associations', []):
            if a.get('polymorphic'):
                linked.add(tname)
            elif a.get('target') in tables and a['target'] != tname:
                linked.update((tname, a['target']))
            if a['type'] == 'has_and_belongs_to_many':
                linked.add('_'.join(sorted((tname, a.get('target') or ''))))  # its join table

    for tname, t in tables.items():
        if tname in keyed and t.get('columns') and not _lint_has_key(t):
            add('missing-primary-key', tname, 'no primary key')
        if tname not in linked and len(tables) > 1:
            add('isolated-table', tname, 'no relation to any other table')
        if tname not in physical:
            continue
        names = {c['name'] for c in t.get('columns', [])}
        constrained = set()
        for fk in scope.get('fks', {}).get(tname, []):
            cols, target = fk['columns'], fk['target']
            if target not in tables or not set(cols) <= names:
                continue
            constrained.update(cols)
            if not _lint_covered(t, cols):
                add('fk-without-index', tname, f'{cols[0]} (references {target}) is not the first '
                    'column of any index' if len(cols) == 1 else
                    f'({", ".join(cols)}) (references {target}): no index starts with these columns',
                    cols[0])
            for name, ref in zip(cols, fk['ref_columns']):
                check_type(tname, name, target, ref)
        for a, col in _lint_owned_fks(t):
            name = col['name']
            if name in constrained:
                continue
            if a.get('polymorphic'):
                # normally indexed as (type, id)
                if not (_lint_covered(t, [name]) or any(name in ix['columns'] for ix in t.get('indexes', []))):
                    add('fk-without-index', tname, f'{name} (polymorphic) is not in any index', name)
                continue
            if not _lint_covered(t, [name]):
                add('fk-without-index', tname,
                    f'{name} (references {a["target"]}) is not the first column of any index', name)
            if a.get('target') in tables and (tname, name) not in scope.get('other_key', ()):
                # a constraint that reached us without its columns: unknown
                check_type(tname, name, a['target'], None if _assoc_provenance(a) == 'db_fk' else '')
    return [found[k] for k in sorted(found)]


def parse_lint_ignore(entries, fail):
    """'RULE' or 'RULE:table-glob' (comma-separated lists accepted, RULE may be
    `*`) -> [(rule, glob)]. `fail(message)` reports an unknown rule, so a typo
    can't silently ignore nothing."""
    out = []
    for entry in entries or []:
        for part in filter(None, (p.strip() for p in entry.split(','))):
            rule, _, glob = part.partition(':')
            if rule != '*' and rule not in LINT_RULES:
                fail(f'unknown lint rule {rule!r} (known: {", ".join(LINT_RULES)})')
            out.append((rule, glob or '*'))
    return out


def filter_lint(findings, ignores):
    return [f for f in findings if not any(
        rule in ('*', f['rule']) and fnmatchcase(f['table'], glob) for rule, glob in ignores)]


def render_lint_text(findings, unchecked=0):
    warnings = sum(f['severity'] == 'warning' for f in findings)
    lines = [f'Lint: {warnings} warning(s), {len(findings) - warnings} info']
    for rule in LINT_RULES:
        items = [f for f in findings if f['rule'] == rule]
        if items:
            lines += ['', f'{rule} ({LINT_RULES[rule]}):']
            lines += [f'  {f["table"]}: {f["message"]}' for f in items]
    if unchecked:
        lines += ['', f'{unchecked} table(s) not checked for indexes and column types: these '
                      'need a database, db/schema.rb or a .sql file as the source']
    return '\n'.join(lines) + '\n'


def render_lint_json(findings, unchecked=0):
    return json.dumps({'findings': findings, 'unchecked_tables': unchecked},
                      indent=2, sort_keys=True, ensure_ascii=False) + '\n'
# ---------------------------------------------------------------------------
# --emit-digest — token-efficient Markdown digest of the schema, WITH design
# notes, for LLM/agent consumption (backlog #3). Reuses emit.py's
# canonical_schema (same allowlist/pruning/deterministic order --emit-json and
# --emit-config already share) — render_digest never re-derives what survives
# or how it's ordered, only how it's RENDERED. Pure and non-destructive:
# canonical_schema already deep-copies, and nothing here mutates its result.
#
# Differentiator (the digest's whole reason to exist, per EMIT_DIGEST_SPEC.md
# §0): design intent a machine cannot re-derive from the raw schema — notes
# (table/relation/global) — survives. provenance/sources, the legacy db_fk/
# inferred/manual/schema_fk flags, and (by default) nullable/default/extra are
# all dropped to keep the token budget on MEANING, not on every column detail
# an LLM can usually infer or doesn't need. `groups` is dropped entirely: it
# is a viewer-cosmetic layout aid (which tables get drawn inside a rounded
# frame together), not schema semantics — nothing an LLM reading this digest
# would need to reason about the data model.
# ---------------------------------------------------------------------------


def _oneline(s):
    """Collapse a free-text field (comment/note text) to one line — a
    literal newline inside a bullet or heading would break the Markdown
    structure (turn one bullet into what looks like two, or one table
    heading into a heading plus stray body text)."""
    return ' '.join(s.split())


def _notes_by_scope(notes_data):
    """Split canonical `notes` (already id-sorted by emit.py's
    _canonical_notes) into (global list, {table -> [note, ...]},
    {relation identity -> [note, ...]}). A relation identity is
    `(source_table, type, name, foreign_key, through, polymorphic)` — exactly
    the fields a resolved relation note carries (providers.py's
    resolve_and_validate_notes) — so a table's Rel: line can look its own
    associations up against this dict in O(1) instead of re-scanning every
    note per association."""
    global_notes = []
    table_notes = {}
    relation_notes = {}
    for n in notes_data or []:
        if n['scope'] == 'global':
            global_notes.append(n)
        elif n['scope'] == 'table':
            table_notes.setdefault(n['table'], []).append(n)
        else:  # relation
            key = (n['source_table'], n['type'], n.get('name'), n.get('foreign_key'),
                   n.get('through'), bool(n.get('polymorphic')))
            relation_notes.setdefault(key, []).append(n)
    return global_notes, table_notes, relation_notes


def _note_text(n):
    """One note -> a short inline rendering: `title: text` when titled, else
    bare `text`. Links are never rendered here (in verbose mode either) — a
    URL is low value per token for an LLM reader and the digest already
    keeps notes themselves regardless of --digest-verbose (G-1's verbosity
    knob is about column metadata density, not about which notes survive)."""
    text = _oneline(n['text'])
    return f'{n["title"]}: {text}' if n.get('title') else text


def _fk_targets(associations):
    """`{foreign_key_column -> target_table}` for every single-column FK
    association on a table, so each column line can show `fk→<target>`
    without re-scanning associations per column. Association `foreign_key`
    is always single-column (AssociationFragment contract, header.py §4.2);
    on a rare duplicate the deterministically-last (canonical order) wins —
    harmless, since this is an informational cross-reference, not identity."""
    return {a['foreign_key']: a['target'] for a in associations if a.get('foreign_key')}


def _render_column(c, fk_targets, verbose):
    """One canonical column -> its digest bullet line:
    `- name: type[, pk][, fk→target][, null][, default=...][, sql_type][, "comment"]`.
    nullable/default/sql_type only show under --digest-verbose (G-1) —
    dropped by default to keep the per-column token cost to what's needed to
    reconstruct the shape of the table, not every DB-level nuance."""
    bits = [c.get('type', '')]
    if c.get('primary'):
        bits.append('pk')
    target = fk_targets.get(c['name'])
    if target:
        bits.append(f'fk→{target}')
    if verbose:
        if c.get('nullable'):
            bits.append('null')
        if c.get('default'):
            bits.append(f'default={c["default"]}')
        if c.get('sql_type'):
            bits.append(c['sql_type'])
    comment = c.get('comment')
    if comment:
        bits.append(f'"{_oneline(comment)}"')
    return f'- {c["name"]}: ' + ', '.join(bits)


def _assoc_token(a):
    """One canonical association -> its compact Rel: token:
    `type target[ as name][ fk=foreign_key][ through X][ (poly)]`. `as name`
    is included only when the association name differs from its target
    (e.g. belongs_to :user on target `users` needs no `as`; a polymorphic
    belongs_to whose target IS the synthetic association name never adds
    one either, since target already equals name in that case)."""
    bits = [a['type'], a['target']]
    name = a.get('name')
    if name and name != a['target']:
        bits.append(f'as {name}')
    if a.get('foreign_key'):
        bits.append(f'fk={a["foreign_key"]}')
    if a.get('through'):
        bits.append(f'through {a["through"]}')
    if a.get('polymorphic'):
        bits.append('(poly)')
    return ' '.join(bits)


def _relation_note_key(a, table_name):
    return (table_name, a['type'], a.get('name'), a.get('foreign_key'),
            a.get('through'), bool(a.get('polymorphic')))


def _render_rel_line(table_name, associations, relation_notes):
    """The table's one-line association summary (spec §2's `Rel:` line),
    each association compressed to _assoc_token and any relation note(s)
    that resolve to it appended as `— "note text"`. Omitted entirely (returns
    None) when the table has no associations — no reason to spend a line on
    an empty summary."""
    if not associations:
        return None
    tokens = []
    for a in associations:
        token = _assoc_token(a)
        notes = relation_notes.get(_relation_note_key(a, table_name))
        if notes:
            token += ' — ' + '; '.join(f'"{_note_text(n)}"' for n in notes)
        tokens.append(token)
    return 'Rel: ' + ', '.join(tokens)


def render_digest(schema, title=None, verbose=False):
    """Render a canonical `schema` (emit.py's canonical_schema shape:
    {tables, notes?, groups?}) to the --emit-digest Markdown. Pure and
    deterministic: the same schema always renders the same text, since every
    input list is already canonically ordered (emit.py) and this function
    adds no further data-dependent ordering of its own — only `sorted(tables)`
    for the one thing canonical_schema does NOT itself sort (its `tables` is
    a dict keyed by name, in whatever order the caller built it; ordering it
    here, rather than relying on json.dumps(sort_keys=True) the way
    --emit-json/--emit-config's file writers do, is what makes THIS text
    itself byte-deterministic, not just a JSON encoding of it)."""
    global_notes, table_notes, relation_notes = _notes_by_scope(schema.get('notes'))
    tables = schema.get('tables', {})
    names = sorted(tables)

    lines = [f'# {title} — schema digest' if title else '# Schema digest', '']
    if global_notes:
        lines.append('\n\n'.join(_note_text(n) for n in global_notes))
        lines.append('')
    lines.append(f'## Tables ({len(names)})')
    lines.append('')

    for name in names:
        t = tables[name]
        heading = f'### {name}'
        comment = t.get('comment')
        if comment:
            heading += f'  — {_oneline(comment)}'
        lines.append(heading)
        for n in table_notes.get(name, []):
            lines.append(f'_{_note_text(n)}_')
        fk_targets = _fk_targets(t.get('associations', []))
        for c in t.get('columns', []):
            lines.append(_render_column(c, fk_targets, verbose))
        rel_line = _render_rel_line(name, t.get('associations', []), relation_notes)
        if rel_line:
            lines.append(rel_line)
        lines.append('')

    return '\n'.join(lines).rstrip('\n') + '\n'


def emit_digest_document(tables, notes_data, groups_data, title=None, verbose=False):
    """Build the --emit-digest document (as a Markdown string): project the
    final merged IR through the SAME canonical_schema --emit-json/--emit-config
    already share, then render it. `groups_data` is accepted (mirroring the
    other two emitters' signatures, and cli.py already has it in hand at the
    same call site) but intentionally unused here — see the module docstring
    on why groups carry no schema meaning for a digest."""
    schema = canonical_schema(tables, notes_data, groups_data)
    return render_digest(schema, title=title, verbose=verbose)
# ---------------------------------------------------------------------------
# --emit-dbml — minimal DBML export of the schema (backlog #5). Reuses emit.py's
# canonical_schema (same allowlist/pruning/deterministic order --emit-json/
# --emit-config/--emit-digest already share) — render_dbml never re-derives
# what survives or how it's ordered, only how it's RENDERED as DBML text.
#
# This is deliberately the EXPORT half only (DBML *input* — parsing a .dbml
# file into the IR — is a separate, later piece of work; building export
# first fixes the IR<->DBML mapping so a future importer can reuse it).
# The MINIMAL version covers tables/columns/primary keys/indexes/single-
# column-FK relations (`Ref:`)/table comments ONLY. Notes, groups, and
# DBML's own `Project`/`TableGroup` blocks are explicitly OUT OF SCOPE this
# round (a later "extension" phase) — `notes`/`groups` are present in the
# canonical schema input but intentionally ignored/unused here, mirroring
# how digest.py's emit_digest_document accepts-but-ignores `groups_data`.
#
# THE LOSSY CONTRACT — read this before touching Ref generation:
#
#   `belongs_to` associations with a truthy `foreign_key` produce
#   `Ref: <this table>.<fk> > <target>.<target pk>` (many-to-one). Across every
#   provider in this codebase (db/base.py, frameworks/rails.py,
#   frameworks/prisma.py, frameworks/django.py), a `belongs_to`'s `foreign_key`
#   ALWAYS names a column on that association's own/declaring table, so this
#   is always safe.
#
#   `has_one`'s `foreign_key` is AMBIGUOUS across providers. db/base.py,
#   frameworks/prisma.py and frameworks/django.py label a same-table unique FK
#   column as `has_one` (the column is on the DECLARING table, exactly like
#   belongs_to) — but frameworks/rails.py's hand-written `has_one :profile,
#   foreign_key: :xyz` means the OPPOSITE: `xyz` names a column on the OTHER
#   (target) table. Once an association reaches canonical_schema there is no
#   signal for which provider produced it, so the column itself is the
#   discriminator: a `has_one` is emitted as the one-to-one
#   `Ref: <this table>.<fk> - <target>.<target pk>` ONLY when its
#   `foreign_key` column exists on the source table AND NOT on the target
#   table (then the FK is unambiguously owned by the source — our own DBML
#   parser's `Ref: a.b - c.d`, DB/Prisma/Django unique FKs). Every other
#   `has_one` (Rails-style FK on the target, no foreign_key, a column present
#   on both sides) stays omitted — a wrong Ref would be silently WRONG DBML —
#   and one stderr warning reports how many were omitted. `has_many`/
#   `has_and_belongs_to_many` never produce a Ref.
#
#   A polymorphic `belongs_to` is skipped silently (no warning) — its
#   `target` is a synthetic, tableless placeholder (canonical_schema keeps it
#   in the association list per its own docstring so the details pane still
#   has something to show), and there is no real table to point a Ref at.
#
#   The Ref's target column is resolved as the target table's own SOLE
#   primary-key column (scanned from the target's canonical `columns`, never
#   a `primary_key` field — canonical_schema's shape has no such field
#   anyway). A target with zero or 2+ primary columns (no PK, or a composite
#   PK) can't be expressed as a single-column Ref in this minimal version —
#   that relation is skipped, WITH a warning printed to stderr (never a hard
#   failure: a skip, not an error).
#
#   Column `default:` values are always rendered as either a bare number or a
#   single-quoted string — there is no SQL-expression / backtick-expr
#   special case. This is a deliberate simplification, not an oversight: a
#   default like `CURRENT_TIMESTAMP` renders as `default: 'CURRENT_TIMESTAMP'`
#   (a quoted string), which is syntactically valid DBML even though it isn't
#   the most idiomatic rendering of a SQL expression default.
#
# Pure and non-destructive: render_dbml/emit_dbml_document never mutate their
# input (canonical_schema already deep-copies; nothing here sorts in place).
# render_dbml may print `Warning: --emit-dbml: ...` lines to stderr as a side
# effect (the Ref-skip case above) — this matches how the rest of the
# pipeline already prints informational lines to stderr (cli.py's
# _run_pipeline/_finish).
# ---------------------------------------------------------------------------

_IDENT_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_NUMERIC_DEFAULT_RE = re.compile(r'-?\d+(\.\d+)?')


def _ident(name):
    """A table/column/index-column name -> its DBML token: bare when it's a
    simple identifier, else double-quoted with internal `"` escaped."""
    if _IDENT_RE.fullmatch(name):
        return name
    return '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _sq(s):
    """Single-quote a string for DBML, escaping `\\` as `\\\\`, internal `'`
    as `\\'` and newlines as `\\n` (reversed by _dbml_unescape). Used for
    everything EXCEPT the table Note's triple-quote path, which needs no
    escaping at all (see _render_table_note)."""
    return "'" + s.replace('\\', '\\\\').replace("'", "\\'").replace('\n', '\\n') + "'"


def _dbml_type_token(ctype):
    """A column type -> its DBML token: types with whitespace outside any
    `(...)` (`int unsigned`) must be double-quoted per the DBML spec."""
    depth = 0
    for ch in ctype:
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth = max(0, depth - 1)
        elif ch.isspace() and depth == 0:
            return '"' + ctype.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return ctype


def _dbml_default(val):
    """A column's `default:` attribute value: bare/unquoted when the raw
    string is purely numeric (`^-?\\d+(\\.\\d+)?$`), else single-quoted with
    `'` escaped and any embedded newline collapsed to a space (defensive —
    reuse digest.py's _oneline). No SQL-expression detection — see the module
    docstring's lossy-contract note on `default:`."""
    s = str(val)
    if _NUMERIC_DEFAULT_RE.fullmatch(s):
        return s
    return _sq(_oneline(s))


def _unique_single_columns(indexes):
    """`{column_name, ...}` for every canonical index that is both unique and
    single-column — the set a column attr's `unique` marker (attr #4) checks
    against. Intentionally NOT deduped against the indexes block: a
    single-column unique index appears both inline on its column and as a
    block entry, by design (see the module docstring / DBML_REVIEW_NOTES)."""
    return {ix['columns'][0] for ix in indexes
            if ix.get('unique') and len(ix.get('columns', [])) == 1}


def _column_attrs(c, is_sole_pk, unique_single_cols):
    """One column's DBML attrs, comma-joined-ready list, in the fixed order:
    pk (sole single-column PK only) / increment / not null / unique /
    default. Composite PKs never contribute a per-column `pk` here — they go
    in the table's indexes block instead (_composite_pk_columns)."""
    attrs = []
    if is_sole_pk:
        attrs.append('pk')
    if 'auto_increment' in (c.get('extra') or '').lower():
        attrs.append('increment')
    if not c.get('nullable', False):
        attrs.append('not null')
    if c['name'] in unique_single_cols:
        attrs.append('unique')
    default = c.get('default')
    if default:
        attrs.append(f'default: {_dbml_default(default)}')
    return attrs


def _render_dbml_column(c, sole_pk_name, unique_single_cols):
    """One canonical column -> its DBML line: `  <ident> <type>[ [attrs]]`.
    `type` prefers `sql_type` (raw DB type, fidelity) and falls back to the
    coarse `type` shorthand — double-quoted when it contains whitespace
    outside `(...)` (e.g. `"int unsigned"`, per the DBML spec), else bare. Named _render_dbml_column (not
    _render_column) to avoid colliding with digest.py's own _render_column —
    both files are concatenated into one flat module by build_single_file.py,
    so a same-named function here would silently shadow digest.py's."""
    ctype = c.get('sql_type') or c.get('type', '')
    attrs = _column_attrs(c, c['name'] == sole_pk_name, unique_single_cols)
    line = f"  {_ident(c['name'])} {_dbml_type_token(ctype)}"
    if attrs:
        line += ' [' + ', '.join(attrs) + ']'
    return line


def _composite_pk_columns(columns):
    """Column names individually flagged `primary: true`, in COLUMN ORDER —
    the SAME composite-PK detection rule emit.py's _config_table already
    established (P1/E-2): read from column flags, never from a `primary_key`
    field (canonical_schema's shape has no such field anyway). Returns the
    full list regardless of length; callers decide what 0/1/2+ means."""
    return [c['name'] for c in columns if c.get('primary')]


def _render_indexes_block(primary_cols, indexes):
    """The table's `indexes { ... }` sub-block as a list of lines (unindented
    at the `indexes {`/`}` level — the caller indents nothing further), or
    None when there's neither a composite PK (2+ primary columns) nor any
    index at all. The composite-PK line (if any) is always FIRST, then every
    entry of `indexes` in its already-canonical (not re-sorted) order."""
    if len(primary_cols) < 2 and not indexes:
        return None
    lines = ['  indexes {']
    if len(primary_cols) >= 2:
        cols = ', '.join(_ident(c) for c in primary_cols)
        lines.append(f'    ({cols}) [pk]')
    for ix in indexes:
        cols = ', '.join(_ident(c) for c in ix.get('columns', []))
        attrs = []
        if ix.get('unique'):
            attrs.append('unique')
        if ix.get('name'):
            attrs.append(f"name: {_sq(ix['name'])}")
        line = f'    ({cols})'
        if attrs:
            line += ' [' + ', '.join(attrs) + ']'
        lines.append(line)
    lines.append('  }')
    return lines


def _render_table_note(comment):
    """The table's `  Note: ...` line, or None when there's no comment.
    A single-line comment is single-quoted with `'` escaped
    (`  Note: 'text'`); a comment containing a newline instead uses DBML's
    triple-quote form (`  Note: '''text'''`, unescaped) — same reasoning
    emit.py's config_yaml_text already applied to multi-line note/comment
    text (literal block style there, triple-quote here), for the same
    "don't mangle a paragraph of free text" reason."""
    if not comment:
        return None
    if '\n' in comment and "'''" not in comment:
        return f"  Note: '''{comment}'''"
    return f'  Note: {_sq(comment)}'


def _render_table(name, t):
    """One canonical table -> its full `Table ... { ... }` block, as a list
    of lines. Blank-line separators appear only before a section that's
    actually present: columns, then (blank +) indexes block if any, then
    (blank +) Note if any."""
    columns = t.get('columns', [])
    primary_cols = _composite_pk_columns(columns)
    sole_pk_name = primary_cols[0] if len(primary_cols) == 1 else None
    indexes = t.get('indexes', [])
    unique_single_cols = _unique_single_columns(indexes)

    lines = [f'Table {_ident(name)} {{']
    for c in columns:
        lines.append(_render_dbml_column(c, sole_pk_name, unique_single_cols))

    idx_block = _render_indexes_block(primary_cols, indexes)
    if idx_block:
        lines.append('')
        lines.extend(idx_block)

    note_line = _render_table_note(t.get('comment'))
    if note_line:
        lines.append('')
        lines.append(note_line)

    lines.append('}')
    return lines


def _collect_refs(tables):
    """Every `Ref:` tuple `(source_table, foreign_key, target_table,
    target_pk_column, op)` this schema resolves to, sorted for deterministic
    output; `op` is `>` (many-to-one, from a `belongs_to`) or `-` (one-to-one,
    from a `has_one` whose FK column lives on the source table and not on the
    target). See the module docstring for the full lossy-contract reasoning:
    other `has_one`s (and has_many/habtm) are omitted, with ONE stderr warning
    carrying their count; a polymorphic `belongs_to` is skipped silently; a
    target with no single-column PK is skipped with a stderr warning. Dedups
    defensively on (source_table, foreign_key, target_table); a one-to-one
    wins over a many-to-one on the same key."""
    kept = {}
    omitted_has_one = 0
    for name in sorted(tables):
        t = tables[name]
        for a in t.get('associations', []):
            typ = a.get('type')
            if typ not in ('belongs_to', 'has_one'):
                continue
            if a.get('polymorphic'):
                continue  # synthetic tableless target — nothing real to reference
            fk = a.get('foreign_key')
            target = a['target']
            if typ == 'has_one':
                src_cols = {c['name'] for c in t.get('columns', [])}
                tgt_cols = {c['name'] for c in tables[target].get('columns', [])}
                if not fk or fk not in src_cols or fk in tgt_cols:
                    omitted_has_one += 1
                    continue
            elif not fk:
                continue
            key = (name, fk, target)
            if key in kept:
                if typ == 'has_one':
                    kept[key] = (kept[key][0], '-')
                continue
            target_table = tables[target]  # guaranteed present: canonical_schema
                                            # already pruned any dangling non-poly target
            target_primary = _composite_pk_columns(target_table.get('columns', []))
            if len(target_primary) != 1:
                print(f'Warning: --emit-dbml: skipping Ref {name}.{fk} -> {target} '
                      '(target has no single-column primary key)', file=sys.stderr)
                continue
            kept[key] = (target_primary[0], '-' if typ == 'has_one' else '>')
    if omitted_has_one:
        print(f'Warning: --emit-dbml: {omitted_has_one} has_one association(s) not emitted '
              '(foreign key is on the target table or not named; DBML Refs are written '
              'from the FK-owning side only)', file=sys.stderr)
    return sorted((n, fk, tg, pk, op) for (n, fk, tg), (pk, op) in kept.items())


def render_dbml(schema):
    """Render a canonical `schema` (emit.py's canonical_schema shape:
    {tables, notes?, groups?}) to minimal DBML text. `notes`/`groups`, even
    when present, are never read — out of scope this round (see module
    docstring). Pure and deterministic: the same schema always renders the
    same text, since canonical_schema's tables/columns/indexes/associations
    are already canonically ordered and this function sorts tables by name
    itself (the one thing canonical_schema does not sort, since `tables` is a
    plain name-keyed dict) rather than relying on any caller-side ordering."""
    tables = schema.get('tables', {})
    names = sorted(tables)

    lines = []
    for i, name in enumerate(names):
        if i:
            lines.append('')
        lines.extend(_render_table(name, tables[name]))

    refs = _collect_refs(tables)
    if refs:
        lines.append('')
        for source, fk, target, target_pk, op in refs:
            lines.append(f'Ref: {_ident(source)}.{_ident(fk)} {op} {_ident(target)}.{_ident(target_pk)}')

    return '\n'.join(lines) + '\n'


def emit_dbml_document(tables, notes_data, groups_data):
    """Build the --emit-dbml document: project the final merged IR through
    the SAME canonical_schema --emit-json/--emit-config/--emit-digest already
    share, then render it. `notes_data`/`groups_data` are accepted (mirroring
    emit_digest_document's signature — cli.py already has both in hand at the
    same call site, and keeping all four emit-family builders' signatures
    uniform is simpler than special-casing this one) but intentionally
    unused: this export's scope stops at tables/columns/indexes/single-
    column-FK Refs/table comments (see module docstring)."""
    schema = canonical_schema(tables, notes_data, groups_data)
    return render_dbml(schema)


# ---------------------------------------------------------------------------
# --- DBML INPUT — typed source `dbml` (backlog P4) --------------------------
#
# The reverse half of this file: a static, line-oriented DBML parser (NO
# external dbml-cli/library dependency — dependency-zero is a hard constraint,
# same reasoning as rails_schema.py never executing Ruby). Registers a
# `dbml.schema` was considered but the source-type name is simply `dbml`,
# since unlike Rails there's only one shape of DBML input.
#
# D-1 (DESIGN_ROADMAP.md): DBML input is authority kind='schema' — same rank
# as rails.schema (see merge.py's _PHYSICAL_RANK/_LOGICAL_RANK) — because a
# hand-written or dbdiagram.io-exported .dbml file is, like a schema.rb dump,
# a DECLARED PHYSICAL SCHEMA DOCUMENT: a live DB wins over it when both are
# present, but it outranks framework code's association guesses.
#
# SCOPE — what this parser supports:
#   * `Table name { ... }` (schema-qualified `schema.name` collapses to the
#     last segment; an `as alias` suffix is consumed and discarded — see the
#     alias gap note below; a trailing `[settings]` bracket, e.g.
#     `[headercolor: #3498DB]`, is consumed and discarded, matching
#     rails_schema.py's own precedent of silently ignoring cosmetic/
#     unmodeled create_table options).
#   * Columns: `name type [attrs]` — `pk`/`primary key`, `not null`, `unique`
#     (folded into a synthetic single-column unique index, deduped against
#     an explicit `indexes{}` entry for the same column — the two are the
#     SAME fact represented two ways in DBML, unlike dbml.py's EXPORT side
#     which deliberately shows both because canonical_schema only has one
#     source of truth to read from), `increment` (-> `extra: auto_increment`,
#     read back by `_column_attrs` above), `default: <literal>` (quoted
#     string / backtick expression kept verbatim / bare number / true|false;
#     an unparseable literal warns and is skipped, mirroring
#     rails_schema.py's dynamic-default handling), `note: '...'` (-> column
#     comment), and inline `ref: SYMBOL table.col` (folded into the same
#     Ref-resolution pass as standalone Refs below).
#   * `indexes { ... }` sub-block: `(a, b)` or bare `col`, with `[unique]`/
#     `[name: '...']`. A `[pk]` entry (single- or multi-column) contributes
#     to the table's primary_key candidate list rather than becoming a real
#     index entry — this mirrors dbml.py's OWN EXPORT, which synthesizes
#     exactly this line from column `primary` flags rather than reading it
#     from a real index (`_render_indexes_block`). The primary_key winner is
#     a bare string for a single column, a list for 2+ (§7.3) — merge.py's
#     `_normalize_primary_key` post-merge pass is what actually stamps
#     `primary: True` onto the named columns; this parser never sets that
#     flag directly on a column itself (same division of labor
#     rails_schema.py already established for its own composite-PK case).
#   * `Ref: table.col SYMBOL table.col` (optionally named, `Ref fk_x: ...`)
#     standalone, AND the block form `Ref { table.col SYMBOL table.col ... }`
#     for declaring several at once. All four DBML symbols map onto
#     erdscope's association vocabulary: `>` (many left, one right) and `<`
#     (its mirror image) both become `belongs_to` on whichever side is
#     "many" (the side with the FK column), with `foreign_key` = that
#     column; `-` (one-to-one) becomes `has_one` on the LEFT (FK-column)
#     side — safe here specifically because WE are the ones asserting that
#     side owns the column (contrast dbml.py's EXPORT-side docstring on why
#     a *pre-existing* has_one's `foreign_key` is provider-ambiguous: that
#     concern is about interpreting someone else's already-written has_one,
#     not synthesizing a fresh one from an unambiguous column reference);
#     `<>` (many-to-many) becomes `has_and_belongs_to_many` on the left,
#     `foreign_key` omitted (a plain column-pair Ref doesn't carry enough
#     information for one). Every Ref-derived association is marked
#     `schema_fk: True` — the SAME legacy flag rails_schema.py's own FK scan
#     uses — for a consistent representative-provenance ranking (§9.1) with
#     a live DB's `db_fk` (higher) and framework code's declared
#     associations. A composite Ref (`table.(a, b) > ...`) is out of scope,
#     matching --emit-dbml's own single-column-only Ref contract, and warns
#     rather than silently dropping.
#   * `Enum name { ... }` is recognized and consumed with NO warning — a
#     column typed as an enum name just keeps that name as its raw
#     `type`/`sql_type` string verbatim; there is nowhere in erdscope's IR to
#     hang the enum's member list, so the block's body is intentionally inert
#     (this is a deliberately-silent no-op, not an oversight — contrast the
#     warn-and-skip constructs below, where real information is discarded).
#   * `Project name { ... }` is recognized and consumed with NO warning —
#     nothing downstream reads a source-supplied title suggestion today (see
#     cli.py's `_resolve_title` precedence chain, which providers never
#     participate in), so there is nothing useful to do with it yet.
#   * Table-level `Note: '...'` / `Note: '''...'''` (the latter possibly
#     spanning several physical lines) -> table `comment`, the exact reverse
#     of `_render_table_note` above.
#
# OUT OF SCOPE this round (recognized but WARN-and-skip — never silently
# dropped, matching rails_schema.py's "unknown construct" philosophy):
#   * `TableGroup name { ... }` -> groups. Wiring a provider's own notes/
#     groups contributions into the notes/groups Phase-1 system (which today
#     only ever reads config's top-level `notes:`/`groups:` keys — see
#     cli.py's `_finish`) is a real pipeline extension, not a parsing
#     exercise, and is deferred — symmetric with dbml.py's EXPORT half
#     above, which likewise never emits `TableGroup`/a standalone `Note`
#     object (see that section's own module-docstring: "notes/groups... a
#     later 'extension' phase"). Do not "complete" one side without the
#     other; they were deferred together for the same reason.
#   * A standalone `Note name { ... }` object (DBML's free-floating
#     documentation block, distinct from a Table's own inline `Note:`) —
#     same reasoning as TableGroup above.
#   * A composite Ref (multi-column FK) — see above.
#   * Table aliases (`Table foo as f`) are consumed but NOT tracked, so a
#     Ref written against the alias (`Ref: f.x > ...`) rather than the real
#     table name will fail to resolve (warns "references unknown table
#     'f'"). Real-world hand-written DBML overwhelmingly refers to Refs by
#     the table's real name, not its alias; this is a known, narrow gap.
#   * `/* ... */` block comments are not stripped (only line-trailing `//`
#     is) — a block comment spanning several lines may produce warnings on
#     the lines it covers. `TablePartial`/`~mixin` column templates are not
#     recognized at all (fall through to "unknown top-level construct").
#   * ONE STATEMENT PER PHYSICAL LINE, throughout — same assumption
#     rails_schema.py makes for schema.rb. A block that opens AND closes on
#     the same physical line (`Table t { id integer [pk] }` all on one line)
#     is NOT recognized as that block's header at all; it falls through to
#     "unknown statement" like any other unrecognized line. Every real
#     dbdiagram.io export, and essentially all hand-written DBML in the
#     wild, already uses one-statement-per-line formatting, so this is a
#     negligible practical gap, not a silent-data-loss risk (a compacted
#     file still warns loudly rather than parsing wrongly).
#
# Never silently drop: every unrecognized top-level construct (block or bare
# line) and every unparseable statement inside a Table/indexes/Ref block
# warns with `path:line: ...` and is skipped, never causing the whole parse
# to fail — mirroring rails_schema_provider's `warn` closure exactly. A file
# with zero `Table` blocks parses to an empty `tables` dict, which
# sources.py's typed-dispatch layer turns into the standard "found nothing to
# parse" hard error (same as every other typed source), never a silent
# empty success.
# ---------------------------------------------------------------------------

_DBML_TABLE_NOTE_LINE_RE = re.compile(r"^[Nn]ote:\s*(?P<rest>.+)$")
_DBML_REF_LINE_RE = re.compile(r'^[Rr]ef(?:\s+\S+)?\s*:\s*(?P<body>.+)$')
_DBML_REF_BODY_RE = re.compile(
    r'^(?P<lt>"[^"]+"|[A-Za-z_][\w.]*)\.(?P<lc>\([^)]*\)|"[^"]+"|[A-Za-z_]\w*)'
    r'\s*(?P<sym><>|>|<|-)\s*'
    r'(?P<rt>"[^"]+"|[A-Za-z_][\w.]*)\.(?P<rc>\([^)]*\)|"[^"]+"|[A-Za-z_]\w*)$')
_DBML_INDEXES_HEADER_RE = re.compile(r'^[Ii]ndexes\s*\{$')


def _dbml_strip_line_comment(line):
    """Cut `line` at its first top-level `//` — quote-aware (both `'` and
    `"` delimit strings/identifiers in DBML) so a `//` inside one survives.
    Mirrors rails_schema.py's `_strip_comment`, adapted to DBML's quoting
    rules (Ruby only strings with `#`; DBML has no `#`-comment at all, only
    `//`, but both single AND double quotes need protecting here)."""
    quote, i, n = None, 0, len(line)
    while i < n:
        c = line[i]
        if quote:
            if c == '\\' and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in '\'"':
            quote = c
            i += 1
            continue
        if c == '/' and i + 1 < n and line[i + 1] == '/':
            return line[:i]
        i += 1
    return line


def _dbml_unescape(s):
    """Single-pass reverse of the emitter's escaping: `\\\\`, `\\'`, `\\"`
    and `\\n`; any other backslash sequence is kept verbatim."""
    def one(m):
        c = m.group(1)
        if c == 'n':
            return '\n'
        return c if c in '\\\'"' else m.group(0)
    return re.sub(r'\\(.)', one, s, flags=re.S)


def _dbml_split_settings(s):
    """`s` -> `(head, attrs_or_None)`: split off a trailing `[...]` settings
    group. Quote-aware (`'`, `"`, backtick; backslash escapes), scanning
    left to right for the first `[` outside quotes whose matching `]` is the
    last character. A `[]`/`[N]` attached directly to a type token
    (`text[]`, `int[3]`) is an array suffix and part of the type, not
    settings."""
    s = s.rstrip()
    if not s.endswith(']'):
        return s, None
    quote, i, n = None, 0, len(s)
    while i < n:
        c = s[i]
        if quote:
            if c == '\\' and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in '\'"`':
            quote = c
        elif c == '[':
            depth, j, q2 = 1, i + 1, None
            while j < n and depth:
                d = s[j]
                if q2:
                    if d == '\\' and j + 1 < n:
                        j += 1
                    elif d == q2:
                        q2 = None
                elif d in '\'"`':
                    q2 = d
                elif d == '[':
                    depth += 1
                elif d == ']':
                    depth -= 1
                j += 1
            if depth == 0 and j == n:
                inner = s[i + 1:n - 1]
                attached = i > 0 and not s[i - 1].isspace()
                if not (attached and re.fullmatch(r'\s*\d*\s*', inner)):
                    return s[:i].rstrip(), inner
        i += 1
    return s, None


def _dbml_ident(tok):
    """A column/index-column/Ref-side identifier token -> its bare string:
    double-quoted forms are unwrapped and unescaped, everything else is
    returned as-is (already bare)."""
    tok = tok.strip()
    if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
        return _dbml_unescape(tok[1:-1])
    return tok


def _dbml_table_name(tok):
    """A Table-header or Ref-side table-name token -> its resolved name:
    double-quoted forms are unwrapped/unescaped (kept whole, dots and all —
    a quoted name is never schema-qualified); a bare token is split on its
    LAST `.` and only the final segment kept (`public.users` -> `users`) —
    DBML's schema-qualification has no equivalent slot in erdscope's flat,
    single-namespace table dict, so it is deliberately collapsed away rather
    than warned about (the same non-issue --models/config inputs already
    have, since none of them are schema-qualified either)."""
    tok = tok.strip()
    if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
        return _dbml_unescape(tok[1:-1])
    return tok.rsplit('.', 1)[-1]


def _dbml_strip_trailing_settings(s):
    """Remove a trailing `[...]` settings bracket (and the whitespace before
    it) from a block-header line already known to end with `{` (with that
    `{` itself already sliced off by the caller) — used for Table/Ref/Enum/
    Project/TableGroup/Note headers alike, all of which allow an optional
    trailing settings bracket DBML doesn't require this parser to model."""
    return _dbml_split_settings(s)[0]


def _dbml_parse_table_header(rest):
    """A Table header's content after the `Table` keyword, with any trailing
    `[settings]` already stripped by the caller — handles an optional
    trailing `as alias` (consumed and discarded; see module docstring's
    alias-gap note) and returns the resolved table name."""
    rest = rest.strip()
    m = re.match(r'^(?P<name>"[^"]+"|\S+)\s+as\s+(?:"[^"]+"|\S+)$', rest, re.I)
    name_tok = m.group('name') if m else rest
    return _dbml_table_name(name_tok)


def _dbml_find_block_end(lines, start):
    """`lines[start]` is a header line already known to end with an
    unmatched `{` (depth 1 immediately after it). Returns the index of the
    line that closes it back to depth 0, counting brace characters OUTSIDE
    quotes only (comments are stripped per-line first) — used to skip a
    recognized-but-out-of-scope or genuinely unknown block wholesale without
    misreading its body as top-level statements. Returns the last line index
    if the file ends before the block closes (best-effort; the caller
    doesn't separately warn about this — an unclosed block reaching EOF
    naturally stops any further (mis)parsing)."""
    depth = 1
    i = start + 1
    n = len(lines)
    while i < n:
        quote = None
        for c in _dbml_strip_line_comment(lines[i]):
            if quote:
                if c == quote:
                    quote = None
                continue
            if c in '\'"':
                quote = c
            elif c == '{':
                depth += 1
            elif c == '}':
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return n - 1


def _dbml_read_note_value(lines, i, rest):
    """`lines[i]`'s `Note:` line remainder (comment-stripped, NOT yet
    stripped of surrounding whitespace) -> `(note_text_or_None, last_index)`.
    `last_index` is the index of the LAST physical line this statement
    consumed, so the caller resumes at `last_index + 1`. Supports the
    single-quoted single-line form (`Note: 'text'`, `\\'` unescaped) and the
    triple-single-quoted form (`Note: '''text'''`), which may span several
    physical lines exactly like `_render_table_note` above emits for a
    multi-line comment — the join uses `\\n`, the exact reverse of that
    function's own join. Lines inside a triple-quoted note are read RAW (not
    comment-stripped — `//` is valid note prose, not a comment, once inside
    the quotes)."""
    rest = rest.strip()
    if rest.startswith("'''"):
        body = rest[3:]
        end = body.find("'''")
        if end != -1:
            return body[:end], i
        chunks = [body]
        j = i + 1
        while j < len(lines):
            line = lines[j]
            end = line.find("'''")
            if end != -1:
                chunks.append(line[:end])
                return '\n'.join(chunks), j
            chunks.append(line)
            j += 1
        return '\n'.join(chunks), j - 1
    if len(rest) >= 2 and rest[0] == "'" and rest[-1] == "'":
        return _dbml_unescape(rest[1:-1]), i
    return None, i


def _dbml_column_types(type_tok):
    """A column's declared type token -> `(coarse_type, sql_type)`. Mirrors
    rails_schema.py's own `SQL_TYPES.get(rails_type, rails_type)` pattern:
    `sql_type` keeps the ORIGINAL token verbatim (case, `(length)` suffix and
    all — e.g. `Varchar(255)`), while the coarse `type` looks up just the
    parenthesis-stripped, lower-cased base name in the shared `SQL_TYPES`
    table, falling back to the verbatim token itself (not the lower-cased
    base) when the type isn't a recognized SQL type name — the common case
    for an Enum name or a custom/domain type, where showing the real
    declared name beats a silently-lowered guess."""
    base = re.sub(r'\(.*\)\s*$', '', type_tok).strip().lower()
    return SQL_TYPES.get(base, type_tok), type_tok


def _dbml_parse_default_literal(tok):
    """One `default:` attr's value token -> its stored string form, `None`
    (`null` — no default), or the shared `_DYNAMIC` sentinel (rails_schema.py
    style) for anything unparseable — the caller warns and skips in that
    case. A single-quoted string is unescaped; a backtick expression
    (`` `now()` ``) is kept verbatim (no attempt to interpret it, matching
    --emit-dbml's own "no SQL-expression special case" simplification on the
    export side); a bare integer/float or `true`/`false` passes through
    as-is (canonical `default` is always a plain string — see emit.py)."""
    tok = tok.strip()
    if not tok or tok.lower() == 'null':
        return None
    if len(tok) >= 2 and tok[0] == "'" and tok[-1] == "'":
        return _dbml_unescape(tok[1:-1])
    if len(tok) >= 2 and tok[0] == '`' and tok[-1] == '`':
        return tok[1:-1]
    if _NUMERIC_DEFAULT_RE.fullmatch(tok):
        return tok
    if tok.lower() in ('true', 'false'):
        return tok.lower()
    return _DYNAMIC


def _dbml_closing_quote(s):
    """Index of the unescaped `"` closing the double-quoted token that starts
    at `s[0]`, or -1."""
    i, n = 1, len(s)
    while i < n:
        if s[i] == '\\':
            i += 2
            continue
        if s[i] == '"':
            return i
        i += 1
    return -1


def _dbml_parse_column_line(line):
    """One Table-body line, already known not to be a `Note:`/`indexes{`
    line -> `(name, type_token, attrs_str_or_None)`, or `None` if it doesn't
    even have the shape `name type[ [attrs]]` — the caller then warns and
    skips the whole line rather than guessing further."""
    s, attrs = _dbml_split_settings(line.strip())
    s = s.strip()
    if not s:
        return None
    if s.startswith('"'):
        end = _dbml_closing_quote(s)
        if end == -1:
            return None
        name = _dbml_unescape(s[1:end])
        rest = s[end + 1:].strip()
    else:
        m = re.match(r'^([A-Za-z_]\w*)\s+(.+)$', s)
        if not m:
            return None
        name, rest = m.group(1), m.group(2).strip()
    if not rest:
        return None
    if len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
        type_tok = _dbml_unescape(rest[1:-1])
    else:
        type_tok = rest
    return name, type_tok, attrs


def _dbml_apply_column_attrs(col, attrs_str, table_name, line_no, warn, pending_refs):
    """Mutates `col` (already carrying name/type/sql_type/nullable=True) per
    the comma-split tokens inside a column's trailing `[...]` — see the
    module docstring's column-attrs bullet for the full attr list. Returns
    True when a `pk`/`primary key` flag was present; the caller folds that
    into the table's primary_key candidate list rather than setting
    `col['primary']` directly (merge.py's `_normalize_primary_key` is what
    actually stamps that flag post-merge — see module docstring). An inline
    `ref:` attr appends a pending-ref dict (same shape a standalone/block Ref
    produces) to `pending_refs`, resolved in the same end-of-file pass."""
    is_pk = False
    if attrs_str is None:
        return is_pk
    for tok in _split_top_level(attrs_str):
        t = tok.strip()
        if not t:
            continue
        low = t.lower()
        if low in ('pk', 'primary key'):
            is_pk = True
        elif low == 'not null':
            col['nullable'] = False
        elif low == 'null':
            pass
        elif low == 'unique':
            col['_dbml_unique'] = True
        elif low in ('increment', 'auto_increment', 'autoincrement'):
            col['extra'] = 'auto_increment'
        elif low.startswith('default') and ':' in t:
            val = _dbml_parse_default_literal(t.split(':', 1)[1])
            if val is _DYNAMIC:
                warn(line_no, f"unparseable default ({table_name}.{col['name']}) "
                              '— attribute skipped')
            elif val is not None:
                col['default'] = val
        elif low.startswith('note') and ':' in t:
            note_tok = t.split(':', 1)[1].strip()
            if len(note_tok) >= 2 and note_tok[0] == "'" and note_tok[-1] == "'":
                col['comment'] = _dbml_unescape(note_tok[1:-1])
        elif low.startswith('ref') and ':' in t:
            m = re.match(r"^(?P<sym><>|>|<|-)\s*"
                        r'(?P<rt>"[^"]+"|[A-Za-z_][\w.]*)\.(?P<rc>"[^"]+"|[A-Za-z_]\w*)$',
                        t.split(':', 1)[1].strip())
            if not m:
                warn(line_no, f"unparseable inline ref ({table_name}.{col['name']}) — skipped")
                continue
            pending_refs.append({'line': line_no, 'lt': table_name, 'lc': col['name'],
                                 'sym': m.group('sym'), 'rt': _dbml_table_name(m.group('rt')),
                                 'rc': m.group('rc')})
        else:
            warn(line_no, f"unknown column setting {t!r} ({table_name}.{col['name']}) — ignored")
    return is_pk


def _dbml_parse_index_line(line):
    """One `indexes{}` body line -> `(columns_list, attrs_str_or_None)`, or
    `None` if unparseable. Accepts both the composite `(a, b)` form and a
    bare single-column form (`col_name`), each with an optional trailing
    `[attrs]`."""
    s, attrs = _dbml_split_settings(line.strip())
    s = s.strip()
    if not s:
        return None
    if s.startswith('(') and s.endswith(')'):
        cols = [_dbml_ident(c) for c in _split_top_level(s[1:-1])]
    else:
        cols = [_dbml_ident(s)]
    if not cols or any(not c for c in cols):
        return None
    return cols, attrs


def _dbml_index_attrs(attrs_str, line_no, warn, label):
    """An indexes{}-entry's `[...]` attrs -> `(unique, name_or_None,
    is_pk)`. `type: btree|hash` and `note: '...'` are recognized-but-inert
    (no erdscope equivalent); anything else unrecognized warns."""
    unique, name, is_pk = False, None, False
    if attrs_str is None:
        return unique, name, is_pk
    for tok in _split_top_level(attrs_str):
        t = tok.strip()
        if not t:
            continue
        low = t.lower()
        if low in ('pk', 'primary key'):
            is_pk = True
        elif low == 'unique':
            unique = True
        elif low.startswith('name') and ':' in t:
            val = t.split(':', 1)[1].strip()
            if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
                name = _dbml_unescape(val[1:-1])
        elif low.startswith('type') or low.startswith('note'):
            pass
        else:
            warn(line_no, f'unknown index setting {t!r} ({label}) — ignored')
    return unique, name, is_pk


def _dbml_parse_table_block(lines, start, name, warn):
    """Parse a Table body starting at `lines[start]` (the first body line)
    through its closing `}` (exclusive) — returns `(table_fragment, end,
    pending_refs, closed)`: `end` is the index of the closing `}` (or the
    last line index if never closed), `pending_refs` are this table's inline
    column `ref:` attrs (bubbled up for the caller's shared end-of-file
    resolution pass), `closed` is False when EOF was reached first (the
    caller discards the whole table in that case, warning once — same
    "unterminated block" handling rails_schema_provider uses for an
    unterminated create_table)."""
    table = {'columns': [], 'indexes': [], 'associations': [], 'primary_key': None}
    pk_candidates = []
    pending_refs = []
    i, n = start, len(lines)
    in_indexes = False
    closed = False
    while i < n:
        stripped = _dbml_strip_line_comment(lines[i]).strip()
        if not stripped:
            i += 1
            continue
        if stripped == '}':
            if in_indexes:
                in_indexes = False
                i += 1
                continue
            closed = True
            break
        if in_indexes:
            parsed = _dbml_parse_index_line(stripped)
            if parsed is None:
                warn(i + 1, f'unparseable index entry {stripped!r} — skipped')
                i += 1
                continue
            cols, attrs = parsed
            unique, ix_name, is_pk = _dbml_index_attrs(
                attrs, i + 1, warn, f'{name} index ({", ".join(cols)})')
            if is_pk:
                for c in cols:
                    if c not in pk_candidates:
                        pk_candidates.append(c)
            else:
                ix = {'columns': cols, 'unique': unique}
                if ix_name:
                    ix['name'] = ix_name
                table['indexes'].append(ix)
            i += 1
            continue
        if _DBML_INDEXES_HEADER_RE.match(stripped):
            in_indexes = True
            i += 1
            continue
        m = _DBML_TABLE_NOTE_LINE_RE.match(stripped)
        if m:
            note_text, i = _dbml_read_note_value(lines, i, m.group('rest'))
            if note_text is not None:
                table['comment'] = note_text
            i += 1
            continue
        parsed_col = _dbml_parse_column_line(stripped)
        if parsed_col is None:
            warn(i + 1, f'unknown table statement {stripped!r} — skipped')
            i += 1
            continue
        cname, type_tok, attrs = parsed_col
        cname = _dbml_ident(cname)
        coarse, sql_type = _dbml_column_types(type_tok)
        col = {'name': cname, 'type': coarse, 'sql_type': sql_type, 'nullable': True}
        is_pk = _dbml_apply_column_attrs(col, attrs, name, i + 1, warn, pending_refs)
        if is_pk and cname not in pk_candidates:
            pk_candidates.append(cname)
        table['columns'].append(col)
        i += 1
    if not closed:
        warn(n, f'unterminated Table {name!r} block at end of file — skipped')
    existing_single_cols = {ix['columns'][0] for ix in table['indexes']
                            if len(ix['columns']) == 1}
    for col in table['columns']:
        if col.pop('_dbml_unique', False) and col['name'] not in existing_single_cols:
            table['indexes'].append({'columns': [col['name']], 'unique': True})
            existing_single_cols.add(col['name'])
    if pk_candidates:
        table['primary_key'] = pk_candidates[0] if len(pk_candidates) == 1 else pk_candidates
        # A primary key is never actually nullable in any real engine, regardless
        # of whether `not null` was also spelled out explicitly (dbdiagram.io
        # exports usually do; plenty of hand-written DBML doesn't bother) — forced
        # here rather than left to merge.py's _normalize_primary_key, which only
        # ever sets `primary`, never touches `nullable` (see its own docstring).
        pk_set = set(pk_candidates)
        for c in table['columns']:
            if c['name'] in pk_set:
                c['nullable'] = False
    return table, i, pending_refs, closed


def _dbml_parse_ref_body(body):
    """A Ref statement's right-hand side (the part after any leading
    `Ref:`/`Ref name:` has already been stripped by the caller):
    `table.col SYMBOL table.col` -> `{lt, lc, sym, rt, rc}` with both table
    names resolved (`_dbml_table_name`) but `lc`/`rc` left as RAW tokens —
    a `(...)`-wrapped one signals a composite reference the caller must
    reject (see module docstring: composite FKs are out of scope, matching
    --emit-dbml's own single-column-only contract). `None` if the body
    doesn't parse at all."""
    m = _DBML_REF_BODY_RE.match(body.strip())
    if not m:
        return None
    return {'lt': _dbml_table_name(m.group('lt')), 'lc': m.group('lc'),
           'sym': m.group('sym'), 'rt': _dbml_table_name(m.group('rt')),
           'rc': m.group('rc')}


def _dbml_resolve_pending_ref(pr, tables, warn):
    """One collected pending ref (from a standalone/block Ref statement OR
    an inline column `ref:` attr — same shape either way) -> materialized
    directly onto `tables[declaring]['associations']`, or a warning if it
    can't be (composite columns, an unknown table, or a named column that
    doesn't exist on its table). See the module docstring's Ref-mapping
    bullet for the symbol -> association-type table."""
    line_no = pr['line']
    lt, lc, sym, rt, rc = pr['lt'], pr['lc'], pr['sym'], pr['rt'], pr['rc']
    if lc.startswith('(') or rc.startswith('('):
        warn(line_no, f'composite Ref {lt}.{lc} {sym} {rt}.{rc} — composite foreign '
                      'keys are not supported, skipped')
        return
    lc, rc = _dbml_ident(lc), _dbml_ident(rc)
    if lt not in tables:
        warn(line_no, f'Ref references unknown table {lt!r} — skipped')
        return
    if rt not in tables:
        warn(line_no, f'Ref references unknown table {rt!r} — skipped')
        return
    if not any(c['name'] == lc for c in tables[lt]['columns']):
        warn(line_no, f'Ref names column {lt}.{lc} which does not exist — skipped')
        return
    if not any(c['name'] == rc for c in tables[rt]['columns']):
        warn(line_no, f'Ref names column {rt}.{rc} which does not exist — skipped')
        return
    if sym == '>':
        decl, target, fk, atype = lt, rt, lc, 'belongs_to'
    elif sym == '<':
        decl, target, fk, atype = rt, lt, rc, 'belongs_to'
    elif sym == '-':
        decl, target, fk, atype = lt, rt, lc, 'has_one'
    else:  # '<>'
        decl, target, fk, atype = lt, rt, lc, 'has_and_belongs_to_many'
    name = fk[:-3] if fk.endswith('_id') else fk
    tables[decl].setdefault('associations', []).append(
        {'type': atype, 'name': name, 'target': target, 'foreign_key': fk, 'schema_fk': True})


def dbml_provider(path, given=None):
    """ProviderResult (kind='schema', provider='dbml') for a .dbml file:
    tables/columns/indexes/primary keys/table comments/Enum-typed columns,
    plus Ref-derived associations — parsed by pure text analysis, no DBML
    library dependency (D7-style: dependency-zero is non-negotiable). See
    the module docstring above for the full supported/out-of-scope grammar.

    `path` is always the resolved Path actually read from disk; `given` is
    the (possibly relative, possibly unresolved) path string to DISPLAY in
    warnings/location — sources.py passes the user's own spelling, exactly
    like rails_schema_provider. Defaults to `str(path)` for callers (tests,
    direct use) that don't distinguish the two."""
    display = given if given is not None else str(path)
    text = path.read_text(encoding='utf-8', errors='replace')
    lines = text.splitlines()
    n = len(lines)
    warnings = []

    def warn(line_no, msg):
        warnings.append(f'{display}:{line_no}: {msg}')

    tables = {}
    pending_refs = []
    i = 0
    while i < n:
        stripped = _dbml_strip_line_comment(lines[i]).strip()
        if not stripped:
            i += 1
            continue
        if stripped.endswith('{'):
            head = _dbml_strip_trailing_settings(stripped[:-1]).strip()
            m = re.match(r'^[Tt]able\s+(?P<rest>.+)$', head)
            if m:
                tname = _dbml_parse_table_header(m.group('rest'))
                table, end, refs, closed = _dbml_parse_table_block(lines, i + 1, tname, warn)
                pending_refs.extend(refs)
                if closed:
                    if tname in tables:
                        warn(i + 1, f'duplicate Table {tname!r} — later definition ignored')
                    else:
                        tables[tname] = table
                i = end + 1
                continue
            if re.match(r'^[Rr]ef(?:\s+[A-Za-z_]\w*)?$', head, re.I):
                end = _dbml_find_block_end(lines, i)
                for j in range(i + 1, end):
                    inner = _dbml_strip_line_comment(lines[j]).strip()
                    if not inner:
                        continue
                    inner = _dbml_split_settings(inner)[0].strip()
                    parsed = _dbml_parse_ref_body(inner)
                    if parsed is None:
                        warn(j + 1, f'unparseable Ref entry {inner!r} — skipped')
                        continue
                    parsed['line'] = j + 1
                    pending_refs.append(parsed)
                i = end + 1
                continue
            if re.match(r'^[Ee]num\s+\S+$', head, re.I):
                i = _dbml_find_block_end(lines, i) + 1
                continue
            if re.match(r'^[Pp]roject\s+\S+$', head, re.I):
                i = _dbml_find_block_end(lines, i) + 1
                continue
            m = re.match(r'^[Tt]ableGroup\s+(?P<name>\S+)$', head, re.I)
            if m:
                warn(i + 1, f"TableGroup {_dbml_ident(m.group('name'))!r} is not "
                            'supported as input yet — skipped')
                i = _dbml_find_block_end(lines, i) + 1
                continue
            m = re.match(r'^[Nn]ote\s+(?P<name>\S+)$', head, re.I)
            if m:
                warn(i + 1, f"standalone Note block {_dbml_ident(m.group('name'))!r} is "
                            'not supported as input yet — skipped')
                i = _dbml_find_block_end(lines, i) + 1
                continue
            warn(i + 1, f'unknown top-level construct {stripped!r} — skipped')
            i = _dbml_find_block_end(lines, i) + 1
            continue
        m = _DBML_REF_LINE_RE.match(stripped)
        if m:
            parsed = _dbml_parse_ref_body(_dbml_split_settings(m.group('body'))[0])
            if parsed is None:
                warn(i + 1, f'unparseable Ref statement {stripped!r} — skipped')
            else:
                parsed['line'] = i + 1
                pending_refs.append(parsed)
            i += 1
            continue
        warn(i + 1, f'unknown statement {stripped!r} — skipped')
        i += 1

    for pr in pending_refs:
        _dbml_resolve_pending_ref(pr, tables, warn)

    return make_provider_result('schema', 'dbml', tables, location=display, warnings=warnings)
# ---------------------------------------------------------------------------
# --emit-mermaid — Mermaid erDiagram export of the schema. Reuses emit.py's
# canonical_schema (same allowlist/pruning/deterministic order every other
# --emit-* flag already shares) — render_mermaid never re-derives what
# survives or how tables/columns/associations are ordered, only how the
# result is RENDERED as Mermaid text.
#
# This is a CLI-side, non-interactive counterpart to the viewer's own
# Mermaid Copy/Download buttons (viewer.html's buildMermaidText/
# exportToMermaid/downloadMermaidFile). The viewer's version is intentionally
# left untouched: it renders whatever subset of tables is CURRENTLY ON SCREEN
# (hidden/banned tables excluded, auto-expand/focus state reflected) — a
# legitimate "export what I'm looking at" use case no CLI flag can stand in
# for. This flag instead renders the schema as canonical_schema already
# resolved it (the whole schema, or whatever --only/--exclude narrowed it
# to) — the same non-interactive/scriptable gap --emit-json/--emit-config/
# --emit-digest/--emit-dbml already fill for their formats. The two code
# paths are NOT unified and are not meant to be; see DESIGN_ROADMAP.md.
#
# Semantics are ported from viewer.html's getDisplayEdges()/edgeCard()/
# buildMermaidText() — read there for the original — reconstructed here
# against canonical_schema's clean, allowlisted associations (direct
# foreign_key/type/target/through/polymorphic fields) rather than the
# viewer's DOM/display-state-flavored inputs. `fk_columns` is NOT reused
# (canonical_schema deliberately strips that viewer-only derived field) —
# each table's FK column set is recomputed locally with the exact same rule
# cli.py's _finish uses to compute it in the first place:
# `{a['foreign_key'] for a in table_associations if a.get('foreign_key')}`.
#
# EDGE AGGREGATION: canonical_schema's associations are one-directional and
# table-local — a `belongs_to` on `posts` targeting `users` and a `has_many`
# on `users` targeting `posts` are two separate dicts on two separate
# tables, not one bidirectional edge. Every table (in name order, for
# determinism) contributes its own associations to an unordered-pair map,
# skipping: polymorphic associations (no real target), associations whose
# target isn't a real table in this schema (defensive — canonical_schema
# already prunes non-polymorphic dangling targets, but costs nothing to
# re-check), associations whose `through` names a real table in this schema
# (the join table itself represents the relation directly, so the implied
# many-to-many edge would be redundant), and `has_and_belongs_to_many`
# associations whose sorted-pair join-table name
# (`'_'.join(sorted([this_table, target]))`) is itself a real table (same
# redundancy reasoning). Survivors are grouped by the unordered pair
# `tuple(sorted([this_table, target]))`; every association naming that pair
# (from either side) is folded into one edge record, each tagged with the
# table it came from (mirrors the JS `{from:name, ...a}` shape) since
# cardinality resolution needs to know which side declared what.
#
# CARDINALITY (ported from edgeCard()): `direct` = associations on the edge
# that are neither `through`-based nor `has_and_belongs_to_many` (only these
# carry real cardinality signal). No direct associations -> many-to-many
# (`nn`) — only a join table or HABTM link the pair. Else: a `has_many`
# among them -> one-to-many (`1n`), with `many` = the edge's OTHER table
# (the has_many's own table is the "one" side: "users has_many posts" means
# posts is many). Else a `has_one` -> one-to-one (`11`). Else a `belongs_to`
# -> one-to-many (`1n`), with `many` = the belongs_to's OWN table (opposite
# of has_many: "posts belongs_to user" means posts itself is many — no
# flip). Else (unreachable in practice, matching the JS fallback) -> `1n`
# with `many` = the edge's target-side table.
#
# Deterministic output is a hard requirement, same as every other --emit-*
# flag: edges are rendered in `tuple(sorted(pair))` order, tables in name
# order, columns in their already-canonical (per-table) order.
#
# Mermaid is a lightweight DIAGRAM notation, not a schema-definition
# language: column types render from the column's coarse `type` field
# (`'string'`/`'integer'`/...), never `sql_type` — a deliberate departure
# from dbml.py's fidelity-first `sql_type`-preferred rendering, matching the
# viewer's own `c.type||'string'`. Do not "fix" this to prefer `sql_type`
# to bring it in line with dbml.py; the two exports have different jobs.
#
# Column names failing `^[A-Za-z0-9_]+$` (pseudo-columns synthesized from
# expression indexes) are skipped, same as the viewer. The explicit ASCII
# character class is deliberate, not a style choice: Python's `\w` is
# Unicode-aware by default and would keep letters JS's (effectively ASCII)
# `\w` rejects — see dbml.py's own `_IDENT_RE` for the same precedent.
#
# Notes and groups are accepted (mirrors emit_dbml_document's signature —
# cli.py already has both in hand at the call site, and keeping every
# emit-family builder's signature uniform is simpler than special-casing
# this one) but never rendered: Mermaid erDiagram output has no notion of
# either, and the viewer's own buildMermaidText has never drawn them.
#
# Pure and non-destructive: render_mermaid/emit_mermaid_document never
# mutate their input (canonical_schema already deep-copies; nothing here
# sorts in place).
#
# Self-contained by convention: this module does not import from
# plantuml.py (nor vice versa) even though the two share a structurally
# similar edge-aggregation/cardinality shape — see dbml.py, which similarly
# never imports digest.py despite the structural overlap. Names below are
# prefixed `_mmd_` specifically so they can't collide with (and silently
# shadow) plantuml.py's own copies once build_single_file.py concatenates
# every fragment into one flat module/namespace.
# ---------------------------------------------------------------------------

_MMD_COL_NAME_RE = re.compile(r'[A-Za-z0-9_]+')


def _er_display_edges(tables):
    """Aggregate every table's one-directional `associations` into
    unordered-pair edge records: `{'source', 'target', 'assocs': [...]}`,
    one per distinct table pair, `assocs` holding every surviving
    association naming that pair (from either side), each tagged with the
    table it came from. `source`/`target` are whichever table/target first
    created the pair's entry, in table-name order (mirrors the JS map's
    insertion-order semantics) — deterministic since canonical_schema's own
    table dict is iterated in the fixed `sorted(tables)` order here. Returned
    as a list ordered by the pair's own sorted-name key, for a second,
    independent layer of determinism (JS returns Map insertion order; this
    port additionally sorts so the result never depends on iteration
    happenstance)."""
    tset = set(tables)
    edges = {}
    for name in sorted(tables):
        for a in tables[name].get('associations', []):
            if a.get('polymorphic'):
                continue
            target = a.get('target')
            if target not in tset:
                continue
            through = a.get('through')
            if through and through in tset:
                continue
            if a.get('type') == 'has_and_belongs_to_many':
                join_name = '_'.join(sorted([name, target]))
                if join_name in tset:
                    continue
            key = tuple(sorted([name, target]))
            if key not in edges:
                edges[key] = {'source': name, 'target': target, 'assocs': []}
            edges[key]['assocs'].append({'from': name, **a})
    return [edges[key] for key in sorted(edges)]


def _er_edge_card(edge):
    """One edge's cardinality: `{'kind': 'nn'}`, `{'kind': '11'}`, or
    `{'kind': '1n', 'many': <table name>}`. See the module docstring's
    CARDINALITY section for the full rule; ported 1:1 from viewer.html's
    edgeCard()."""
    direct = [a for a in edge['assocs']
             if not a.get('through') and a['type'] != 'has_and_belongs_to_many']
    if not direct:
        return {'kind': 'nn'}
    hm = next((a for a in direct if a['type'] == 'has_many'), None)
    if hm:
        many = edge['target'] if hm['from'] == edge['source'] else edge['source']
        return {'kind': '1n', 'many': many}
    if any(a['type'] == 'has_one' for a in direct):
        return {'kind': '11'}
    bt = next((a for a in direct if a['type'] == 'belongs_to'), None)
    if bt:
        return {'kind': '1n', 'many': bt['from']}
    return {'kind': '1n', 'many': edge['target']}


def _mmd_relationship_line(edge):
    """One edge -> its Mermaid relationship line (no leading/trailing
    newline). `nn`/`11` render bare crow's-foot tokens; `1n` renders
    `||--o{` with the endpoints swapped, if needed, so the many side always
    ends up on the right (Mermaid erDiagram reads left-to-right as
    one-to-many)."""
    card = _er_edge_card(edge)
    a, b = edge['source'], edge['target']
    if card['kind'] == 'nn':
        rel = '}o--o{'
    elif card['kind'] == '11':
        rel = '||--||'
    else:
        rel = '||--o{'
        if card['many'] == a:
            a, b = b, a
    label = (edge['assocs'][0].get('name') or '').replace('"', "'")
    return f'    {a} {rel} {b} : "{label}"'


def _mmd_render_table_block(name, t):
    """One table -> its `{table} {{ ... }}` column block, as a list of
    lines. Pseudo-columns (expression-index artifacts) are skipped; each
    surviving column renders as `{type} {name}[ PK| FK]`, PK taking
    precedence over FK when (hypothetically) a column were both."""
    fk_cols = {a['foreign_key'] for a in t.get('associations', []) if a.get('foreign_key')}
    lines = [f'    {name} {{']
    for c in t.get('columns', []):
        if not _MMD_COL_NAME_RE.fullmatch(c['name']):
            continue
        marker = ' PK' if c.get('primary') else (' FK' if c['name'] in fk_cols else '')
        ctype = c.get('type') or 'string'
        lines.append(f'        {ctype} {c["name"]}{marker}')
    lines.append('    }')
    return lines


def render_mermaid(schema):
    """Render a canonical `schema` (emit.py's canonical_schema shape:
    {tables, notes?, groups?}) to Mermaid erDiagram text. `notes`/`groups`,
    even when present, are never read (see module docstring). Pure and
    deterministic: the same schema always renders the same text, since
    canonical_schema's tables/columns/associations are already canonically
    ordered and this function sorts tables by name itself (as dbml.py's
    render_dbml also does, since `tables` is a plain name-keyed dict)."""
    tables = schema.get('tables', {})
    names = sorted(tables)
    edges = _er_display_edges(tables)

    lines = ['erDiagram']
    for edge in edges:
        lines.append(_mmd_relationship_line(edge))
    for name in names:
        lines.extend(_mmd_render_table_block(name, tables[name]))

    return '\n'.join(lines) + '\n'


def emit_mermaid_document(tables, notes_data, groups_data):
    """Build the --emit-mermaid document: project the final merged IR
    through the SAME canonical_schema --emit-json/--emit-config/--emit-
    digest/--emit-dbml already share, then render it. `notes_data`/
    `groups_data` are accepted (uniform emit-family builder signature) but
    intentionally unused — see module docstring."""
    schema = canonical_schema(tables, notes_data, groups_data)
    return render_mermaid(schema)


# ---------------------------------------------------------------------------
# --- MERMAID INPUT — typed source `mermaid.er` (backlog P5) -----------------
#
# The reverse half of this file: a static, line-oriented Mermaid `erDiagram`
# parser (no mermaid-cli/library dependency — dependency-zero is
# non-negotiable, same reasoning dbml.py's INPUT half and rails_schema.py
# both already document). MVP scope, per DESIGN_ROADMAP.md's P5 task
# breakdown: a standalone .mmd/.mermaid file containing exactly one
# `erDiagram` — no Markdown-fence extraction (pulling an erDiagram out of a
# ```mermaid fenced block inside a larger .md file) is a possible future
# extension, not attempted here.
#
# D-2 (DESIGN_ROADMAP.md): Mermaid input is authority kind='sketch' — a NEW,
# LOWEST rank in BOTH merge.py's _PHYSICAL_RANK and _LOGICAL_RANK, below even
# framework code. A Mermaid column's `type` is free text a human jotted down
# while sketching a diagram, never a precise type the way a live DB, a
# schema.rb/.dbml dump, or framework code's own column parsing (Prisma/
# Django) is — it must never win a physical/logical authority tie against
# any of them. Ref-derived associations (see below) intentionally carry NO
# special legacy flag (bare, so `provenance_of` reads them as 'declared',
# same as a framework association) — unlike dbml.py's INPUT half, which
# marks its Ref-derived associations `schema_fk: True`. This is deliberate,
# not an inconsistency: `_PROV_PRECEDENCE` (§9.1) is a purely cosmetic
# "which representative-provenance badge wins when the SAME edge is asserted
# by 2+ layers" choice — it never affects which layer's actual VALUES win
# (that is `_merge_association_group`'s `ms[-1]` layer-order rule, wholly
# separate from provenance). The real "sketch input must never out-rank a
# more authoritative source" guarantee is what the NEW 'sketch' rank in
# _PHYSICAL_RANK/_LOGICAL_RANK already provides, for columns/pk/indexes/
# comment. Introducing a sixth provenance value purely for a cosmetic badge
# choice would be a format bump (see emit.py's own `_VALID_PROVENANCE`
# comment) for no real semantic gain, so this parser doesn't attempt it.
#
# SCOPE — what this parser supports:
#   * An entity block: `NAME {` ... `}`, each body line
#     `type name [PK|FK|UK[, ...]] ["comment"]`. `type` is kept VERBATIM as
#     both `type` and `sql_type` — unlike dbml.py's INPUT half, there is no
#     SQL_TYPES lookup here, symmetric with render_mermaid's own `c.type||
#     'string'` (Mermaid's type vocabulary already IS erdscope's own coarse
#     vocabulary, not a native DB type system). `PK` folds into the table's
#     primary_key candidate list (string for one column, list for 2+ — same
#     mechanism dbml.py's INPUT half uses, and for the same reason:
#     merge.py's `_normalize_primary_key` is what actually stamps `primary:
#     True` post-merge, never this parser directly). `FK` is a pure display
#     hint in real Mermaid (it doesn't name a target) and carries no
#     actionable IR information on its own — recognized, but a no-op, same
#     category as dbml.py's Enum handling. `UK` becomes a synthetic
#     single-column unique index (mirrors dbml.py's `unique` column attr).
#     A trailing quoted string is the column's `comment`.
#   * A relationship line: `ENTITY1 <card><line><card> ENTITY2[ : label]`,
#     where `<card>` is one of Mermaid's 4 crow's-foot tokens per side
#     (`|o`/`||`/`}o`/`}|` on the left, mirrored `o|`/`||`/`o{`/`|{` on the
#     right) and `<line>` is `--` or `..` (both accepted; Mermaid's dotted
#     form is a "non-identifying" relationship, a distinction erdscope's IR
#     has no slot for, so it collapses to the SAME cardinality reading as
#     the solid form). Cardinality maps onto the association vocabulary
#     just like dbml.py's Ref symbols do, but WITHOUT a `foreign_key` — a
#     relationship line names no column at all, only two entities and a
#     label, so there is nothing to hang a foreign_key on: both-many ->
#     `has_and_belongs_to_many` (declaring side = the LEFT entity, target =
#     right); both-one -> `has_one` (declaring side = LEFT, target =
#     right); one side many / other one -> `belongs_to` on whichever side
#     is the "many" one (target = the "one" side) — mirroring exactly what
#     `belongs_to` already means (the many side is the one that belongs to
#     the one side), regardless of which physical column would implement it
#     in a real schema. The label (if any, quoted or bare) becomes the
#     association's `name`; an empty/absent label omits `name` entirely
#     (same optional-when-falsy convention every other provider follows).
#   * Either side of a relationship line naming an entity with NO `{ }`
#     block anywhere in the file still produces a (columnless) table for
#     it — a Mermaid diagram commonly shows relationships for entities whose
#     attributes weren't detailed.
#   * A leading bare `erDiagram` line is recognized and consumed (optional —
#     nothing downstream needs it, and a file missing it still parses the
#     same way; MVP assumes the file's content is a SINGLE erDiagram, so
#     nothing else meaningfully precedes it anyway).
#   * `%%` line comments (Mermaid's own comment syntax — NOT `//`, unlike
#     DBML) are stripped, quote-aware.
#
# OUT OF SCOPE this round (warn-and-skip, never silently dropped — same
# philosophy as dbml.py's INPUT half and rails_schema.py):
#   * Any Mermaid diagram directive/styling this diagram TYPE doesn't have
#     anyway (erDiagram has no `classDef`/`click`/etc. — those belong to
#     other Mermaid diagram types and would never legitimately appear here).
#   * A quoted entity name (`"My Entity" { ... }` — a newer Mermaid feature)
#     — entity names must be bare identifiers here, matching render_mermaid
#     itself, which never quotes or aliases a table name (contrast
#     plantuml.py's INPUT half, which inherits PlantUML's own alias
#     machinery because PlantUML always needed one).
#   * Markdown-fence extraction (pulling ```mermaid out of a larger .md
#     file) — the MVP takes a standalone .mmd/.mermaid file only.
#   * ONE STATEMENT PER PHYSICAL LINE throughout, same as dbml.py's INPUT
#     half — an entity block that opens and closes on one physical line
#     is not recognized as a block header at all.
#
# Never silently drop: every unrecognized line (top-level or inside an
# entity block) warns with `path:line: ...` and is skipped, never causing
# the whole parse to fail. A file with zero entity blocks AND zero
# relationship lines (so no tables at all) parses to an empty `tables`
# dict, which sources.py's typed-dispatch layer turns into the standard
# "found nothing to parse" hard error, same as every other typed source.
# ---------------------------------------------------------------------------

_MMD_ENTITY_HEADER_RE = re.compile(r'^([A-Za-z_]\w*)\s*\{$')
_MMD_LEFT_CARD = r'\|o|\|\||\}o|\}\|'
_MMD_RIGHT_CARD = r'o\||\|\||o\{|\|\{'
_MMD_REL_RE = re.compile(
    rf'^(?P<e1>[A-Za-z_]\w*)\s+(?P<lc>{_MMD_LEFT_CARD})(?:--|\.\.)(?P<rc>{_MMD_RIGHT_CARD})'
    rf'\s+(?P<e2>[A-Za-z_]\w*)(?:\s*:\s*(?P<label>.+))?$')
_MMD_COLUMN_LINE_RE = re.compile(
    r'^(?P<type>[A-Za-z_][\w-]*(?:\([^)]*\))?)\s+(?P<name>[A-Za-z_]\w*)(?P<rest>.*)$')
_MMD_KEY_TOKENS = ('PK', 'FK', 'UK')


def _mmd_strip_line_comment(line):
    """Cut `line` at its first top-level `%%` (Mermaid's own comment marker
    — NOT `//`, unlike DBML) — quote-aware (a `%%` inside a `"..."` label
    survives)."""
    quote, i, n = None, 0, len(line)
    while i < n:
        c = line[i]
        if quote:
            if c == '\\' and i + 1 < n:
                i += 2
                continue
            if c == '"':
                quote = None
            i += 1
            continue
        if c == '"':
            quote = c
            i += 1
            continue
        if c == '%' and i + 1 < n and line[i + 1] == '%':
            return line[:i]
        i += 1
    return line


def _mmd_unquote_label(raw):
    """A relationship line's captured label text (after the `:`, not yet
    stripped) -> its resolved string, or `None` for an empty/whitespace-only
    label (the caller then omits `name` entirely). A `"..."` wrapped label
    is unescaped (`\\"` -> `"`); a bare (unquoted) label is accepted as-is,
    leniently, for hand-written diagrams that skip the quotes."""
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1].replace('\\"', '"')
    return raw or None


def _mmd_parse_entity_column_line(line):
    """One entity-block body line -> `(type_tok, name, keys, comment)`, or
    `None` if it doesn't even have the shape `type name...` — the caller
    then warns and skips the line. `keys` is the list of recognized
    `PK`/`FK`/`UK` tokens found (case-normalized to upper); an unrecognized
    trailing token warns separately but doesn't invalidate the whole line."""
    m = _MMD_COLUMN_LINE_RE.match(line.strip())
    if not m:
        return None
    rest = m.group('rest').strip()
    comment = None
    qm = re.search(r'"((?:[^"\\]|\\.)*)"\s*$', rest)
    if qm:
        comment = qm.group(1).replace('\\"', '"')
        rest = rest[:qm.start()].strip()
    keys = [tok.strip().upper() for tok in re.split(r'[,\s]+', rest) if tok.strip()]
    return m.group('type'), m.group('name'), keys, comment


def _mmd_parse_entity_block(lines, start, name, warn):
    """Parse an entity body starting at `lines[start]` through its closing
    `}` (exclusive) — returns `(table_fragment, end, closed)`, mirroring
    dbml.py's `_dbml_parse_table_block` shape/contract (including the
    unterminated-block discard rule — see that function's docstring)."""
    table = {'columns': [], 'indexes': [], 'associations': [], 'primary_key': None}
    pk_candidates = []
    i, n = start, len(lines)
    closed = False
    while i < n:
        stripped = _mmd_strip_line_comment(lines[i]).strip()
        if not stripped:
            i += 1
            continue
        if stripped == '}':
            closed = True
            break
        parsed = _mmd_parse_entity_column_line(stripped)
        if parsed is None:
            warn(i + 1, f'unknown entity statement {stripped!r} — skipped')
            i += 1
            continue
        type_tok, cname, keys, comment = parsed
        col = {'name': cname, 'type': type_tok, 'sql_type': type_tok, 'nullable': True}
        if comment:
            col['comment'] = comment
        for key in keys:
            if key == 'PK':
                if cname not in pk_candidates:
                    pk_candidates.append(cname)
            elif key == 'UK':
                col['_mmd_unique'] = True
            elif key != 'FK':
                warn(i + 1, f"unknown column key {key!r} ({name}.{cname}) — ignored")
        table['columns'].append(col)
        i += 1
    if not closed:
        warn(n, f'unterminated entity {name!r} block at end of file — skipped')
    existing_single_cols = {ix['columns'][0] for ix in table['indexes']
                            if len(ix['columns']) == 1}
    for col in table['columns']:
        if col.pop('_mmd_unique', False) and col['name'] not in existing_single_cols:
            table['indexes'].append({'columns': [col['name']], 'unique': True})
            existing_single_cols.add(col['name'])
    if pk_candidates:
        table['primary_key'] = pk_candidates[0] if len(pk_candidates) == 1 else pk_candidates
        pk_set = set(pk_candidates)
        for c in table['columns']:
            if c['name'] in pk_set:
                c['nullable'] = False
    return table, i, closed


def _mmd_ensure_table(tables, name):
    """A relationship line may name an entity with no `{ }` block anywhere
    in the file — Mermaid diagrams commonly show relationships without
    attribute detail for some/all entities. Ensures `tables[name]` exists
    (columnless stub) without clobbering an already-parsed entity block."""
    if name not in tables:
        tables[name] = {'columns': [], 'indexes': [], 'associations': [], 'primary_key': None}


def _mmd_resolve_relationship(m, tables):
    """A matched _MMD_REL_RE -> materializes the association directly onto
    the declaring table (creating columnless stubs for either entity if
    needed — see _mmd_ensure_table). See the module docstring's
    relationship-mapping bullet for the full symbol -> association-type
    rule; no `foreign_key` is ever set (a relationship line names no
    column), and no special provenance flag is set (see module docstring's
    D-2 section on why that's a deliberate no-op here)."""
    e1, e2 = m.group('e1'), m.group('e2')
    _mmd_ensure_table(tables, e1)
    _mmd_ensure_table(tables, e2)
    left_many = m.group('lc') in ('}o', '}|')
    right_many = m.group('rc') in ('o{', '|{')
    label = m.group('label')
    name = _mmd_unquote_label(label) if label else None
    if left_many and right_many:
        decl, target, atype = e1, e2, 'has_and_belongs_to_many'
    elif not left_many and not right_many:
        decl, target, atype = e1, e2, 'has_one'
    elif right_many:
        decl, target, atype = e2, e1, 'belongs_to'
    else:
        decl, target, atype = e1, e2, 'belongs_to'
    # `name` is a REQUIRED fragment-level field (header.py's AssociationFragment
    # shape — no `?`), unlike the canonical/output shape where it's dropped
    # when falsy (emit.py's `_canonical_associations`) — an empty string here
    # is exactly what every other provider already does for an unnamed edge.
    assoc = {'type': atype, 'name': name or '', 'target': target}
    tables[decl].setdefault('associations', []).append(assoc)


def mermaid_er_provider(path, given=None):
    """ProviderResult (kind='sketch', provider='mermaid.er') for a Mermaid
    `erDiagram` file: entity blocks (columns, PK/UK) plus relationship-line
    associations — parsed by pure text analysis, no mermaid-cli/library
    dependency. See the module docstring above for the full supported/
    out-of-scope grammar.

    `path` is always the resolved Path actually read from disk; `given` is
    the (possibly relative, possibly unresolved) path string to DISPLAY in
    warnings/location, exactly like rails_schema_provider/dbml_provider."""
    display = given if given is not None else str(path)
    text = path.read_text(encoding='utf-8', errors='replace')
    lines = text.splitlines()
    n = len(lines)
    warnings = []

    def warn(line_no, msg):
        warnings.append(f'{display}:{line_no}: {msg}')

    tables = {}
    pending_rels = []
    i = 0
    while i < n:
        stripped = _mmd_strip_line_comment(lines[i]).strip()
        if not stripped:
            i += 1
            continue
        if stripped == 'erDiagram':
            i += 1
            continue
        m = _MMD_ENTITY_HEADER_RE.match(stripped)
        if m:
            ename = m.group(1)
            table, end, closed = _mmd_parse_entity_block(lines, i + 1, ename, warn)
            if closed:
                if ename in tables:
                    warn(i + 1, f'duplicate entity {ename!r} — later definition ignored')
                else:
                    tables[ename] = table
            i = end + 1
            continue
        m = _MMD_REL_RE.match(stripped)
        if m:
            # Deferred to after the whole file is parsed (not resolved here
            # inline): an entity mentioned only in relationship lines so far
            # might still get its own explicit `{ }` block LATER in the
            # file — resolving now would stub it early and make that later
            # block look like a spurious "duplicate entity".
            pending_rels.append(m)
            i += 1
            continue
        warn(i + 1, f'unknown statement {stripped!r} — skipped')
        i += 1

    for m in pending_rels:
        _mmd_resolve_relationship(m, tables)

    return make_provider_result('sketch', 'mermaid.er', tables,
                                location=display, warnings=warnings)
# ---------------------------------------------------------------------------
# --emit-plantuml — PlantUML entity-relationship export of the schema.
# Reuses emit.py's canonical_schema (same allowlist/pruning/deterministic
# order every other --emit-* flag already shares) — render_plantuml never
# re-derives what survives or how it's ordered, only how it's RENDERED as
# PlantUML text.
#
# Same CLI-side / non-interactive rationale as mermaid.py — read that
# module's docstring for the full "why this exists alongside the viewer's
# own Copy/Download buttons, and why the two are deliberately not unified"
# reasoning; it applies here unchanged (viewer.html's
# buildPlantUMLText/exportToPlantUML/downloadPlantUMLFile is the untouched
# counterpart this flag does not replace).
#
# Semantics are ported from viewer.html's getDisplayEdges()/edgeCard()/
# buildPlantUMLText() — read there for the original. Edge aggregation and
# cardinality resolution are IDENTICAL in rule to mermaid.py's (same
# getDisplayEdges()/edgeCard() source); see that module's docstring for the
# full EDGE AGGREGATION / CARDINALITY writeup. This module deliberately
# duplicates that ~20-line logic rather than importing mermaid.py — every
# emit-family module in this codebase is self-contained (dbml.py doesn't
# import digest.py despite a similar structural overlap); all names below
# are prefixed `_puml_` specifically so they can't collide with (and
# silently shadow) mermaid.py's own copies once build_single_file.py
# concatenates every fragment into one flat module/namespace.
#
# `fk_columns` is NOT reused (canonical_schema deliberately strips that
# viewer-only derived field) — each table's FK column set is recomputed
# locally with the same rule cli.py's _finish uses:
# `{a['foreign_key'] for a in table_associations if a.get('foreign_key')}`.
#
# ENTITY ALIASING: a PlantUML identifier — used both as an entity's own
# alias and in every relationship line referencing it — must itself match
# `^[A-Za-z_][A-Za-z0-9_]*$`. A table name that already matches is used
# as-is; otherwise every character outside `[A-Za-z0-9_]` is replaced with
# `_` to build the alias. An entity is declared with an explicit
# `"name" as alias` form whenever the alias differs from the real name OR
# the table has a comment; otherwise the bare `entity alias {` form is
# used. A comment (when present) is appended to the display name as
# `（comment）` — FULL-WIDTH parentheses, deliberately, matching the
# viewer's own Japanese-friendly formatting; not a typo. `"` inside a
# comment or a relationship label is replaced with `'`.
#
# Column rendering: primary-key columns first (each `  * {name} : {type}
# <<PK>>`), then — IF both a PK and a non-PK column exist — a `  --`
# separator, then non-PK columns (each `  {mark}{name} : {type}{fk}`, where
# `mark` is `'* '` for a NOT NULL column and empty for nullable, and `fk`
# is ` <<FK>>` when the column is in the table's locally-recomputed FK set).
# Same coarse `type` field as mermaid.py (never `sql_type` — see that
# module's docstring for why this deliberately differs from dbml.py), same
# pseudo-column skip (`^[A-Za-z0-9_]+$`, explicit ASCII class — Python's
# `\w` is Unicode-aware by default, unlike JS's effectively-ASCII `\w`).
#
# Relationship lines reuse the SAME crow's-foot tokens as Mermaid
# (`}o--o{`/`||--||`/`||--o{`) — a coincidence the viewer's own
# buildPlantUMLText comment already calls out, not a deliberate shared
# format — but reference each table by its ALIAS (never its raw name), and
# render the label unquoted (`alias_a rel alias_b : label`) when present,
# with no `:` segment at all when it's empty — unlike Mermaid, which always
# quotes a (possibly empty) label.
#
# Deterministic output is a hard requirement, same as every other --emit-*
# flag: edges are rendered in `tuple(sorted(pair))` order, tables (and
# their entity blocks) in name order, columns in their already-canonical
# (per-table) order.
#
# Notes and groups are accepted (mirrors emit_dbml_document/
# emit_mermaid_document's signature) but never rendered — PlantUML ER
# output has no notion of either, and the viewer's own buildPlantUMLText has
# never drawn them.
#
# Pure and non-destructive: render_plantuml/emit_plantuml_document never
# mutate their input (canonical_schema already deep-copies; nothing here
# sorts in place).
# ---------------------------------------------------------------------------

_PUML_COL_NAME_RE = re.compile(r'[A-Za-z0-9_]+')
_PUML_IDENT_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_PUML_NONWORD_RE = re.compile(r'[^A-Za-z0-9_]')


def _puml_alias_map(names):
    """`{table name: unique PlantUML identifier}`. A name that already
    matches `^[A-Za-z_][A-Za-z0-9_]*$` is its own alias; every other name
    gets its non-`[A-Za-z0-9_]` characters replaced with `_`, then (in
    sorted order, so output is deterministic) is suffixed `_2`, `_3`, ... on
    collision. An all-underscore result (e.g. a CJK-only name) becomes
    `t_<n>`, n being the 1-based position in sorted order."""
    ordered = sorted(names)
    aliases = {n: n for n in ordered if _PUML_IDENT_RE.fullmatch(n)}
    used = set(aliases.values())
    for pos, name in enumerate(ordered, 1):
        if name in aliases:
            continue
        base = _PUML_NONWORD_RE.sub('_', name)
        if not base.strip('_'):
            base = f't_{pos}'
        alias, k = base, 2
        while alias in used:
            alias = f'{base}_{k}'
            k += 1
        used.add(alias)
        aliases[name] = alias
    return aliases


def _puml_relationship_line(edge, aliases):
    """One edge -> its PlantUML relationship line (no leading/trailing
    newline), referencing each side by its alias. Same crow's-foot tokens
    and many-side-on-the-right swap rule as mermaid.py's
    _mmd_relationship_line, but the label (when present) is unquoted and
    the `:` segment is omitted entirely when there's no label."""
    card = _er_edge_card(edge)
    a, b = edge['source'], edge['target']
    if card['kind'] == 'nn':
        rel = '}o--o{'
    elif card['kind'] == '11':
        rel = '||--||'
    else:
        rel = '||--o{'
        if card['many'] == a:
            a, b = b, a
    label = (edge['assocs'][0].get('name') or '').replace('"', "'")
    alias_a, alias_b = aliases[a], aliases[b]
    if label:
        return f'{alias_a} {rel} {alias_b} : {label}'
    return f'{alias_a} {rel} {alias_b}'


def _puml_render_entity_block(name, t, alias):
    """One table -> its `entity ... {{ ... }}` block, as a list of lines
    (the trailing blank-line separator is included, matching the viewer's
    own one-blank-line-per-entity spacing)."""
    comment = t.get('comment')
    needs_alias = bool(comment) or alias != name
    if needs_alias:
        suffix = f'（{_oneline(comment)}）'.replace('"', "'") if comment else ''
        display = name.replace('"', "'") + suffix
        lines = [f'entity "{display}" as {alias} {{']
    else:
        lines = [f'entity {alias} {{']

    cols = [c for c in t.get('columns', []) if _PUML_COL_NAME_RE.fullmatch(c['name'])]
    fk_cols = {a['foreign_key'] for a in t.get('associations', []) if a.get('foreign_key')}
    pk_cols = [c for c in cols if c.get('primary')]
    rest_cols = [c for c in cols if not c.get('primary')]

    for c in pk_cols:
        ctype = c.get('type') or 'string'
        lines.append(f'  * {c["name"]} : {ctype} <<PK>>')
    if pk_cols and rest_cols:
        lines.append('  --')
    for c in rest_cols:
        ctype = c.get('type') or 'string'
        mark = '' if c.get('nullable', False) else '* '
        fk = ' <<FK>>' if c['name'] in fk_cols else ''
        lines.append(f'  {mark}{c["name"]} : {ctype}{fk}')

    lines.append('}')
    lines.append('')
    return lines


def render_plantuml(schema):
    """Render a canonical `schema` (emit.py's canonical_schema shape:
    {tables, notes?, groups?}) to PlantUML entity-relationship text.
    `notes`/`groups`, even when present, are never read (see module
    docstring). Pure and deterministic: the same schema always renders the
    same text, since canonical_schema's tables/columns/associations are
    already canonically ordered and this function sorts tables by name
    itself (as dbml.py's/mermaid.py's render functions also do, since
    `tables` is a plain name-keyed dict)."""
    tables = schema.get('tables', {})
    names = sorted(tables)
    edges = _er_display_edges(tables)
    aliases = _puml_alias_map(names)

    lines = ['@startuml', 'hide circle', 'skinparam linetype ortho', '']
    for name in names:
        lines.extend(_puml_render_entity_block(name, tables[name], aliases[name]))
    for edge in edges:
        lines.append(_puml_relationship_line(edge, aliases))
    lines.append('@enduml')

    return '\n'.join(lines) + '\n'


def emit_plantuml_document(tables, notes_data, groups_data):
    """Build the --emit-plantuml document: project the final merged IR
    through the SAME canonical_schema --emit-json/--emit-config/--emit-
    digest/--emit-dbml/--emit-mermaid already share, then render it.
    `notes_data`/`groups_data` are accepted (uniform emit-family builder
    signature) but intentionally unused — see module docstring."""
    schema = canonical_schema(tables, notes_data, groups_data)
    return render_plantuml(schema)
# ---------------------------------------------------------------------------
# --diff-format markdown — a schema diff for a pull request comment or a CI job
# summary: a count, a Mermaid erDiagram of what changed (GitHub and GitLab draw
# it in place) and a list of every difference.
#
# The input is diff.py's marked table union (diff_viewer_tables), the same data
# --diff-html draws. The diagram holds the added, removed and changed tables and
# the tables a changed relation leads to. A changed table shows only its key and
# changed columns, so one new column in a wide table stays easy to spot.
#
# Syntax is limited to what Mermaid 10.5+ parses. Styling (`classDef`) needs
# 11.5, and an unsupported statement breaks the whole diagram, so differences are
# marked with a colored dot plus a word instead.
#
# Every name, default and comment is text someone else wrote and the result gets
# posted under a bot's name: in the list it only appears inside code spans (no
# mentions, links or HTML), in the diagram only inside sanitized quoted labels.
# ---------------------------------------------------------------------------

_DIFF_DOT = {'added': '🟢', 'removed': '🔴', 'changed': '🟡'}
_DIFF_MD_COLUMN_TABLES = 30    # up to this many tables, the diagram shows columns
_DIFF_MD_MAX_TABLES = 80       # above this, no diagram at all
_DIFF_MD_MAX_COLUMNS = 12      # columns shown per added/removed table
_DIFF_MD_DIAGRAM_CHARS = 20000 # Mermaid refuses 50,000; GitHub comments 65,536
_DIFF_MD_LIST_CHARS = 30000


def _one_line(text, limit):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _md_code(text, limit=120):
    """`text` as an inline code span, whatever backticks it contains."""
    text = _one_line(text, limit)
    if not text:
        return '(empty)'
    fence = '`' * (max(map(len, re.findall('`+', text)), default=0) + 1)
    pad = ' ' if text[0] == '`' or text[-1] == '`' else ''
    return f'{fence}{pad}{text}{pad}{fence}'


def _mmd_label(text, limit=60):
    """`text` for a quoted Mermaid label: nothing in it can end the string,
    start a directive or be read as HTML."""
    text = _one_line(text, limit)
    return text.translate(str.maketrans({'%': '％', '\\': '/', '"': "'", '`': "'", '<': '‹', '>': '›',
                                         '#': '＃', ';': ',', '{': '(', '}': ')'}))


def _count(n, noun):
    return f'{n} {noun}' if n == 1 else f'{n} {noun}s'


def _column_changes(fields, show):
    """A changed column's differences as short phrases; `show` renders a value."""
    def value(v):
        return show(v) if v not in ('', None) else 'none'
    out = []
    types = fields.get('sql_type')
    if not types or not (types['old'] and types['new']):
        types = fields.get('type') or types
    if types:
        out.append(f'{value(types["old"])} → {value(types["new"])}')
    if 'nullable' in fields:
        out.append('now nullable' if fields['nullable']['new'] else 'now NOT NULL')
    if 'primary' in fields:
        out.append('now a primary key' if fields['primary']['new'] else 'no longer a primary key')
    for key in ('default', 'extra', 'comment'):
        if key in fields:
            out.append(f'{key} {value(fields[key]["old"])} → {value(fields[key]["new"])}')
    return out


def _diff_mmd_columns(t):
    """One table's rows in the diagram."""
    whole = t.get('diff') in ('added', 'removed')
    fks = set(t.get('fk_columns', []))
    moved_fks = {a.get('foreign_key') for a in t.get('associations', []) if a.get('diff')}
    cols = [c for c in t.get('columns', [])
            if whole or c.get('primary') or c.get('diff') or c['name'] in moved_fks]
    limit = _DIFF_MD_MAX_COLUMNS if whole else len(cols)
    lines = []
    for c in cols[:limit]:
        note = []
        name = c['name']
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
            note.append(_mmd_label(name, 40))
            name = 'column'
        if c.get('diff') and not whole:
            what = c['diff']
            if what == 'changed':
                what = _one_line(', '.join(_column_changes(
                    c['diff_fields'], lambda v: _mmd_label(v, 24))), 60)
            note.insert(0, f'{_DIFF_DOT[c["diff"]]} {what}')
        ctype = re.sub(r'[^A-Za-z0-9_]', '_', c.get('type') or 'string')
        if not re.match(r'[A-Za-z_]', ctype):
            ctype = f'_{ctype}'
        key = ' PK' if c.get('primary') else ' FK' if c['name'] in fks else ''
        comment = f' "{" · ".join(note)}"' if note else ''
        lines.append(f'        {ctype} {name}{key}{comment}')
    if len(cols) > limit:
        lines.append(f'        and more "{_count(len(cols) - limit, "column")}"')
    return lines


def _diff_edge_status(edge):
    marks = {a.get('diff') for a in edge['assocs']}
    if marks == {None}:
        return None
    return marks.pop() if len(marks) == 1 else 'changed'


def render_diff_mermaid(tables, with_columns=True):
    """Mermaid erDiagram of the differences in `tables` (diff_viewer_tables'
    result), or '' when no table differs."""
    edges = [(e, _diff_edge_status(e)) for e in _er_display_edges(tables)]
    shown = {name for name, t in tables.items() if t.get('diff')}
    if not shown:
        return ''
    for e, status in edges:
        if status:
            shown |= {e['source'], e['target']}
    ids = {name: f't{i}' for i, name in enumerate(sorted(shown))}

    lines = ['erDiagram']
    for name, node in ids.items():
        t = tables[name]
        status = t.get('diff')
        label = _mmd_label(name)
        if status:
            label = f'{_DIFF_DOT[status]} {label} ({status})'
        rows = _diff_mmd_columns(t) if status and with_columns else []
        lines += [f'    {node}["{label}"] {{', *rows, '    }'] if rows else [f'    {node}["{label}"]']
    for e, status in edges:
        if not (e['source'] in ids and e['target'] in ids):
            continue
        # what is left after the change decides how the line is drawn
        e = {**e, 'assocs': [a for a in e['assocs'] if a.get('diff') != 'removed'] or e['assocs']}
        card = _er_edge_card(e)
        a, b = e['source'], e['target']
        if card['kind'] == '1n' and card['many'] == a:
            a, b = b, a
        left, right = {'nn': ('}o', 'o{'), '11': ('||', '||'), '1n': ('||', 'o{')}[card['kind']]
        line = '..' if status == 'removed' else '--'
        first = next((x for x in e['assocs'] if x.get('diff')), e['assocs'][0])
        label = _mmd_label(first.get('foreign_key') or first.get('name') or '', 40)
        if status:
            label = f'{_DIFF_DOT[status]} {status} {label}'.rstrip()
        lines.append(f'    {ids[a]} {left}{line}{right} {ids[b]} : "{label}"')
    return '\n'.join(lines) + '\n'


def _diff_md_column(c):
    kind = c.get('sql_type') or c.get('type')
    return _md_code(c['name']) + (f' {_md_code(kind)}' if kind else '')


def _diff_md_table(name, t):
    """The list entry of one differing table, as Markdown lines."""
    status = t['diff']
    head = f'- {_DIFF_DOT[status]} **{_md_code(name)}** {status}'
    if status != 'changed':
        cols = t.get('columns', [])
        names = ', '.join(_md_code(c['name']) for c in cols[:_DIFF_MD_MAX_COLUMNS])
        more = f' and {len(cols) - _DIFF_MD_MAX_COLUMNS} more' if len(cols) > _DIFF_MD_MAX_COLUMNS else ''
        return [f'{head}, {_count(len(cols), "column")}' + (f': {names}{more}' if cols else '')]
    lines = [head]

    def add(mark, text):
        lines.append(f'  - {_DIFF_DOT[mark]} {text}')

    if 'diff_fields' in t:
        c = t['diff_fields']['comment']
        add('changed', f'table comment: {_md_code(c["old"])} → {_md_code(c["new"])}')
    for c in t.get('columns', []):
        if c.get('diff') == 'changed':
            add('changed', f'column {_md_code(c["name"])}: '
                           + ', '.join(_column_changes(c['diff_fields'], _md_code)))
        elif c.get('diff'):
            null = '' if c.get('nullable', False) or c.get('primary') else ', NOT NULL'
            add(c['diff'], f'column {_diff_md_column(c)} {c["diff"]}'
                           + (null if c['diff'] == 'added' else ''))
    for ix in t.get('indexes', []):
        if ix.get('diff'):
            cols = ', '.join(_md_code(x) for x in ix['columns'])
            add(ix['diff'], f'{"unique " if ix.get("unique") else ""}index on {cols} {ix["diff"]}')
    for a in t.get('associations', []):
        if a.get('diff'):
            to = 'polymorphic' if a.get('polymorphic') else f'to {_md_code(a.get("target") or "")}'
            via = a.get('foreign_key') or a.get('through')
            add(a['diff'], f'relation {_md_code(a["type"])} {to}'
                           + (f' via {_md_code(via)}' if via else '') + f' {a["diff"]}')
    return lines


def render_diff_markdown(diff, tables):
    """`diff` is schema_diff()'s result, `tables` diff_viewer_tables()'s."""
    if diff_is_empty(diff):
        return 'No schema differences.\n'
    td = diff['tables']
    counts = [f'{_count(len(td[k]), "table")} {k}' for k in ('added', 'removed', 'changed') if td[k]]
    counts += [f'{_count(n, noun)} changed' for noun, n in
               ((s[:-1], sum(map(len, diff[s].values()))) for s in ('notes', 'groups')) if n]
    out = ['### Schema changes', '', f'**{", ".join(counts)}**', '']

    marked = sorted(name for name, t in tables.items() if t.get('diff'))
    if marked:
        chart = ''
        if len(marked) <= _DIFF_MD_MAX_TABLES:
            with_columns = len(marked) <= _DIFF_MD_COLUMN_TABLES
            chart = render_diff_mermaid(tables, with_columns)
            if with_columns and len(chart) > _DIFF_MD_DIAGRAM_CHARS:
                chart = render_diff_mermaid(tables, False)
        if chart and len(chart) <= _DIFF_MD_DIAGRAM_CHARS:
            out += ['```mermaid', chart.rstrip('\n'), '```', '']
            if any(tables[n]['diff'] == 'changed' for n in marked):
                out += ['<sub>Changed tables show only their key and changed columns.</sub>', '']
        else:
            out += ['_Too many changes to draw here._', '']

        entries, size = [], 0
        for i, name in enumerate(marked):
            entry = '\n'.join(_diff_md_table(name, tables[name]))
            size += len(entry) + 1
            if size > _DIFF_MD_LIST_CHARS:
                entries.append(f'- … and {_count(len(marked) - i, "more table")}')
                break
            entries.append(entry)
        out += [f'<details{" open" if len(marked) <= 5 else ""}><summary>All changes</summary>', '',
                *entries, '', '</details>', '']
    return '\n'.join(out).rstrip('\n') + '\n'


def main():
    p = argparse.ArgumentParser(
        usage='%(prog)s [SOURCE] [options]',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description='''\
Your SQL, database, or code as one interactive ER diagram file.

  erdscope demo                                  try it with a sample database
  erdscope schema.sql                            draw a .sql file
  erdscope postgres://user@localhost/shop        draw a live database

The result is erd.html: open it in any browser, or send the file to someone.''',
        epilog='Manual: https://orapli.github.io/erdscope/manual.html')
    p.add_argument('--version', '-V', action='version', version=f'erdscope {__version__}')
    p.add_argument('database',
                   metavar='SOURCE',
                   nargs='?',
                   help='A .sql file with CREATE TABLE statements (pg_dump -s, mysqldump '
                        '--no-data, ...), a database URL, or the word "demo". URLs: '
                        'mysql://user@host/db, postgres://user@host/db (optional '
                        '?schema=name, default public), sqlite:///path/to/app.db. A '
                        'read-only account is enough. Leave the password out of the URL: '
                        'it is read from MYSQL_PWD/PGPASSWORD, ~/.my.cnf/~/.pgpass, or a '
                        'prompt. Optional when --models or --config provides the schema')
    # SUPPRESS on every config-mirrorable flag so we can tell "explicitly
    # passed on the CLI" (attribute present) from "left to the config file /
    # built-in default" (attribute absent) — see the merge loop below.

    g = p.add_argument_group('Input', 'where the schema comes from; combine as many as you like')
    g.add_argument('--models', metavar='PATH', action='append', default=argparse.SUPPRESS,
                   help='Merge association semantics parsed from application code '
                        '(Rails project/app/models dir, schema.prisma, a Django project, '
                        'a SQLAlchemy models dir, or a Laravel app/Models dir). '
                        'Repeatable to merge several frameworks; later ones win on ties')
    g.add_argument('--config', metavar='PATH',
                   help='Config file (JSON, or YAML if PyYAML is installed) providing '
                        'defaults for the other options, plus the DB connection as '
                        'host/port/user/database (no password field — see README) and '
                        '`relations` (manual FK declarations). An explicit CLI flag or '
                        'argument always wins over the same key in the config. '
                        'Auto-discovered as .erdscope.json/.yml/.yaml in the current '
                        'directory if not given')
    g.add_argument('--no-config', action='store_true',
                   help='Skip config auto-discovery even if .erdscope.* exists in the cwd')
    g.add_argument('--infer-fk', action='store_true', default=argparse.SUPPRESS,
                   help='Guess relations from *_id column names when no real '
                        'association/FK backs them (off by default: unbacked guesses '
                        'can be wrong, and both the FK badge and the "PK/FK" column '
                        'view only ever show columns from real associations)')
    g.add_argument('--table-map', action='append', metavar='Class=table', default=argparse.SUPPRESS,
                   help="Rails / Laravel only: override a model's table when static analysis "
                        "can't determine it (e.g. table_name set inside a concern "
                        "that lives in a gem). Repeatable; comma-separated lists "
                        "accepted, e.g. --table-map 'Widget=crm_widgets,Foo=bar_table'")
    g.add_argument('--adapter', metavar='PATH', action='append', default=argparse.SUPPRESS,
                   help='Load a Python plugin file that registers a custom database '
                        'adapter (subclass DBAdapter + @register_adapter) and/or a '
                        'framework overlay (subclass FrameworkOverlay + @register_overlay). '
                        'The new URL scheme / --models project kind then works like the '
                        'built-ins. Repeatable; also settable as config `adapters`')

    g = p.add_argument_group('Diagram', 'what the HTML page shows')
    g.add_argument('-o', '--output', default=argparse.SUPPRESS,
                   help='Output HTML file (default: erd.html)')
    g.add_argument('--only', action='append', metavar='PATTERN', default=argparse.SUPPRESS,
                   help='Include only tables matching the glob pattern(s). '
                        'Repeatable; comma-separated lists accepted (e.g. --only "user*,post*")')
    g.add_argument('--exclude', action='append', metavar='PATTERN', default=argparse.SUPPRESS,
                   help='Exclude tables matching the glob pattern(s). Same syntax as --only')
    g.add_argument('--max-rows', type=int, default=argparse.SUPPRESS,
                   help='Max column rows shown per table before scrolling (default: 15)')
    g.add_argument('--lang', metavar='CODE', default=argparse.SUPPRESS,
                   help='Language the diagram page opens in, e.g. ja (default: the language of '
                        "the reader's browser). Readers can switch in View settings")
    g.add_argument('--no-html', action='store_true', default=argparse.SUPPRESS,
                   help='Skip generating the HTML diagram file (useful when only generating '
                        '--emit-* files or --excel in CI)')
    g.add_argument('--no-open', action='store_true',
                   help='Skip automatically opening a browser after generating. Only '
                        'relevant to `erdscope demo` (which opens one by default); '
                        'accepted but has no effect on a normal run')

    g = p.add_argument_group('Other outputs', 'written in addition to the diagram; the --emit-* options accept - for stdout')
    g.add_argument('--excel', metavar='FILE.xlsx', default=argparse.SUPPRESS,
                   help='Also write a table-definition workbook '
                        '(overview sheet + one sheet per table)')
    g.add_argument('--excel-template', metavar='FILE.xlsx', default=argparse.SUPPRESS,
                   help="Override the workbook's colors/fonts/borders from a template "
                        '.xlsx — see excel-template.xlsx and its Styles sheet for the '
                        '5-cell contract (default: built-in styling)')
    g.add_argument('--emit-mermaid', metavar='FILE.mmd', default=argparse.SUPPRESS,
                   help='Also write a Mermaid erDiagram export of the schema '
                        '(tables/columns/PK-FK markers/relationships) alongside the '
                        'HTML; use - for stdout. Does not include notes/groups')
    g.add_argument('--emit-dbml', metavar='FILE.dbml', default=argparse.SUPPRESS,
                   help='Also write a minimal DBML export of the schema '
                        '(tables/columns/indexes/single-column-FK relations/table '
                        'comments) alongside the HTML; use - for stdout. Does not '
                        'include notes/groups/TableGroup (deferred)')
    g.add_argument('--emit-plantuml', metavar='FILE.puml', default=argparse.SUPPRESS,
                   help='Also write a PlantUML entity-relationship export of the '
                        'schema (tables/columns/PK-FK markers/relationships) '
                        'alongside the HTML; use - for stdout. Does not include '
                        'notes/groups')
    g.add_argument('--emit-json', metavar='FILE.json', default=argparse.SUPPRESS,
                   help='Also write a canonical JSON schema snapshot (with provenance and '
                        'a content fingerprint) alongside the HTML; use - for stdout. The '
                        'HTML is still generated')
    g.add_argument('--emit-config', metavar='FILE.(yml|yaml|json)', default=argparse.SUPPRESS,
                   help='Also write the final merged schema as a config-authoring file, '
                        're-importable via --config for a semantically-equivalent (not '
                        'byte-identical) round trip; dispatches on extension — .yml/.yaml '
                        'for YAML (needs PyYAML installed) or .json for JSON; use - for '
                        'stdout, which is always JSON. The HTML is still generated')
    g.add_argument('--emit-digest', metavar='FILE.md', default=argparse.SUPPRESS,
                   help='Also write a token-efficient Markdown digest of the schema '
                        '(with design notes) for LLMs/agents, alongside the HTML; use '
                        '- for stdout. Drops provenance and (by default) nullable/'
                        'default/sql_type — see --digest-verbose')
    g.add_argument('--digest-verbose', action='store_true',
                   help='With --emit-digest, also include nullable/default/sql_type '
                        'per column (omitted by default to keep the digest small)')

    g = p.add_argument_group('Compare', 'what changed since an earlier --emit-json snapshot')
    g.add_argument('--diff', metavar='SNAPSHOT.json', default=None,
                   help='Compare this run against a previously-saved --emit-json snapshot '
                        'instead of generating any output (CLI-only, not a config key). '
                        'level1 comparison — materially the same schema, not byte-identical '
                        '(see --emit-config). added = present in this run only; removed = '
                        'present in the snapshot only. Exits 0 if identical, 1 if different '
                        '(see --diff-exit-zero), 2 on a usage/snapshot-load error, or when '
                        'combined with --emit-json/--emit-config/--excel. Note: an empty-'
                        'string default and no default at all are never distinguished by '
                        'any provider, so this cannot detect that specific change (a known '
                        'level1 limit)')
    g.add_argument('--diff-html', metavar='FILE.html', default=None,
                   help='With --diff, also write the difference as an interactive diagram: '
                        'added / removed / changed tables, columns and relations are '
                        'marked, removed ones stay visible. Exit codes are unchanged')
    g.add_argument('--diff-format', choices=('text', 'json', 'markdown'), default='text',
                   help='With --diff, render the difference as human-readable text '
                        '(default), as deterministic JSON, or as Markdown with a Mermaid '
                        'diagram of the changes, for a pull request comment or a CI job '
                        'summary')
    g.add_argument('--diff-provenance', action='store_true',
                   help='With --diff, also compare association provenance/sources '
                        '(ignored by default)')
    g.add_argument('--diff-exit-zero', action='store_true',
                   help='With --diff, exit 0 even when a difference is found (a load/usage '
                        'error still exits 2)')

    g = p.add_argument_group('Review', 'problems in the schema itself')
    g.add_argument('--lint', action='store_true',
                   help='Also review the schema and print the findings to stdout: tables '
                        'without a primary key, foreign keys without an index, foreign '
                        'keys whose type differs from the referenced key, isolated tables. '
                        'Affected tables are marked in the HTML. Index and type checks '
                        'need a database, db/schema.rb or a .sql file as the source')
    g.add_argument('--lint-fail', action='store_true',
                   help='With --lint, exit 1 when there is at least one warning (after '
                        'writing all outputs)')
    g.add_argument('--lint-format', choices=('text', 'json'), default='text',
                   help='With --lint, print the findings as text (default) or JSON')
    g.add_argument('--lint-ignore', action='append', metavar='RULE[:TABLE]',
                   default=argparse.SUPPRESS,
                   help='With --lint, ignore a rule, optionally only for tables matching a '
                        'glob (e.g. fk-without-index:legacy_*; `*:audit_*` for every rule). '
                        'Repeatable; comma-separated lists accepted; also settable as '
                        'config `lint_ignore`')
    args = p.parse_args()

    if getattr(args, 'no_html', False) and hasattr(args, 'output'):
        sys.exit('Error: --no-html cannot be combined with -o/--output')
    if args.diff_html is not None:
        if args.diff is None:
            _diff_fail('--diff-html needs --diff SNAPSHOT.json')
        if args.diff_html in ('', '-'):
            _diff_fail('--diff-html needs a file path')
        if Path(args.diff_html).resolve() == Path(args.diff).resolve():
            _diff_fail('--diff-html would overwrite the --diff snapshot')
    if args.lint and args.diff is not None:
        _diff_fail('--lint cannot be combined with --diff')
    if not args.lint and (args.lint_fail or args.lint_format != 'text'
                          or hasattr(args, 'lint_ignore')):
        message = '--lint-fail/--lint-format/--lint-ignore need --lint'
        _diff_fail(message) if args.diff is not None else sys.exit(f'Error: {message}')

    if args.database == 'demo':
        run_demo(args)
        return

    _run_pipeline(args)

def _emit_config_format(val):
    """Extension dispatch for --emit-config: '-' (stdout) and a `.json` path
    -> 'json'; `.yml`/`.yaml` -> 'yaml' (PyYAML required — checked here too,
    hard error, no silent JSON fallback, since a script asking for YAML would
    otherwise get a different format with no indication). Anything else is a
    fatal usage error (an unrecognized/typo'd extension).

    Single source of truth for this dispatch, called from TWO places: once at
    the very top of _run_pipeline (fail-fast, before the DB layer is even
    built — a typo'd extension or a missing PyYAML shouldn't cost the user a
    slow DB introspection just to find out) and again from _finish (which
    actually needs the format value to build the document). Calling it twice
    is cheap and keeps the two call sites from ever disagreeing about what
    counts as valid."""
    if val == '-':
        return 'json'
    suffix = Path(val).suffix.lower()
    if suffix in ('.yml', '.yaml'):
        fmt = 'yaml'
    elif suffix == '.json':
        fmt = 'json'
    else:
        sys.exit(f'Error: --emit-config {val!r} must end in .yml, '
                 '.yaml, or .json (or be "-" for stdout, which is always JSON)')
    if fmt == 'yaml':
        try:
            import yaml  # noqa: F401 — existence check only; config_yaml_text imports it again
        except ImportError:
            sys.exit(f'Error: --emit-config {val} is YAML but PyYAML is '
                     'not installed (pip install pyyaml, or use a .json extension '
                     'instead)')
    return fmt

def _diff_fail(message):
    """--diff's usage/snapshot-load error path: prints `Error: {message}` to
    stderr and exits 2 — distinct from every other CLI error in this file
    (which use `sys.exit(f'Error: ...')`, always exit code 1) because the
    --diff spec reserves 1 for "ran fine, found a difference" and 2 for "the
    comparison itself couldn't run". `sys.exit(str)` can't produce a
    non-1 code, hence the explicit print + sys.exit(2) instead of that
    shorthand."""
    print(f'Error: {message}', file=sys.stderr)
    sys.exit(2)

def _run_pipeline(args):
    """The actual generate pipeline, shared by a normal run and `erdscope
    demo` (run_demo, in demo.py, rewrites args.database to a temp sqlite URL
    and forces config off, then calls straight in here)."""
    # Fail-fast (backlog #1 follow-up): validate --emit-config's extension/
    # PyYAML-availability up front, before the config file is even loaded or
    # the DB layer is built — a typo'd extension or missing PyYAML used to
    # only surface in _finish, AFTER a possibly-slow DB introspection. Both
    # `erdscope demo` (run_demo rewrites args.database and calls straight into
    # here) and a normal run funnel through this one function, so this single
    # check covers both. _finish reuses the SAME helper (not a second copy of
    # this logic) when it actually builds the document.
    if getattr(args, 'emit_config', None) is not None:
        _emit_config_format(args.emit_config)
    config = load_config(args)
    # Load any custom DB adapters (--adapter / config `adapters`) before the URL
    # is classified, so their schemes are registered in time. Config entries
    # first, then CLI ones — a later entry overriding a scheme wins (§ plugins).
    cfg_adapters = config.get('adapters') or []
    if isinstance(cfg_adapters, str):
        cfg_adapters = [cfg_adapters]
    adapter_paths = list(cfg_adapters) + list(getattr(args, 'adapter', []) or [])
    if adapter_paths:
        load_adapter_plugins(adapter_paths)
    sql_file = args.database if (args.database or '').lower().endswith('.sql') \
        and '://' not in args.database else None
    url = None if sql_file else args.database or assemble_config_url(config)
    # DB is optional now (§10): a schema can also come from --models and/or
    # config.tables. Only a NON-EMPTY url with an unrecognized scheme is an
    # error (a mistyped/wrong argument); a missing url just skips the DB layer.
    engine_name = None
    if url:
        scheme = url.split('://', 1)[0]
        adapter_cls = db_adapter_for(scheme)
        if adapter_cls is None:
            known = ', '.join(f'{s}://' for s in sorted(DB_ADAPTERS))
            sys.exit(f'Error: unrecognized database URL scheme {scheme!r} (known: {known}). '
                     'Pass it as the CLI argument, or set `database` (and optionally engine/'
                     'host/user/port) in the config file, e.g. mysql://readonly@127.0.0.1:3306/'
                     'myapp, postgres://readonly@127.0.0.1:5432/myapp, or sqlite:///./app.db. '
                     'A custom scheme needs its --adapter plugin. Or run with no database at '
                     'all by supplying --models and/or a config file with a `tables:` section')
        engine_name = adapter_cls.label or adapter_cls.name or scheme

    if hasattr(args, 'table_map'):
        tm = {}
        for arg in args.table_map:
            for pair in arg.split(','):
                if not pair:
                    continue
                if '=' not in pair:
                    sys.exit(f"Error: --table-map expects Class=table, got {pair!r}")
                cls, tbl = pair.split('=', 1)
                tm[cls] = tbl
        args.table_map = tm
    for key, default in CONFIG_DEFAULTS.items():
        if not hasattr(args, key):  # not explicitly passed on the CLI
            setattr(args, key, config.get(key, default))
    if args.lang is not None and args.lang not in viewer_languages():
        sys.exit(f'Error: --lang {args.lang!r} is not available (available: '
                 f'{", ".join(viewer_languages())})')
    # --models is repeatable (append) and config `models` may be str or list;
    # normalize both to a list of paths, in given order (§10: later wins on ties)
    if args.models is None:
        models_list = []
    elif isinstance(args.models, str):
        models_list = [args.models]
    else:
        models_list = list(args.models)
    relations = config.get('relations', [])  # shape already validated by load_config()
    config_tables = config.get('tables')     # shape already validated by load_config()
    config_notes = config.get('notes')       # shape already validated by load_config()
    config_groups = config.get('groups')     # shape already validated by load_config()
    cfg_label = str(args.config) if getattr(args, 'config', None) else 'config'
    cfg_location = str(args.config) if getattr(args, 'config', None) else None

    config_sources = config.get('sources') or []  # shape already validated by load_config()

    # ── valid-input check (§10): at least one SCHEMA source (DB / Framework /
    #    config.tables / config.sources). relations alone is not a source — it
    #    needs a base. ──
    if not (url or sql_file or models_list or config_tables or config_sources):
        sys.exit('Error: no schema input. Provide at least one of: a database URL '
                 '(mysql:// or postgres://) as the argument or config `database`; a .sql file; '
                 '--models pointing at a Rails/Prisma/Django project; a config `sources` '
                 'entry; or a config file with a `tables:` section.')

    # ── collect provider layers, low→high spec priority, then merge (§3) ──
    layers = []
    db_result = None
    if url:  # only build/connect the DB layer when a url is present (no
             # connection and no password prompt otherwise — §10)
        db_result = db_provider(url)
        print(f'Fetched {len(db_result["tables"])} tables from {engine_name}', file=sys.stderr)
        layers.append(db_result)

    # Code-source inputs (framework `--models`/config `models`, and config
    # `sources` — rails.schema, `<overlay>.models`, the rails.project macro)
    # normalize to one deterministic InputSpec order — config `sources`
    # (declared order, macros expanded) then legacy `models` entries (D3/D4) —
    # then dispatch through the source-type registry. Cross-kind priority still
    # comes from _PHYSICAL_RANK/_LOGICAL_RANK, not list order, so a schema
    # layer listed before a framework layer still resolves ties correctly.
    specs = normalize_input_specs(models_list, config_sources, sql_file)
    layers += run_input_specs(specs, args.table_map)
    fw_root = specs[0]['path'] if specs else None  # first spec drives the title fallback (§10)

    # config.tables join as a top-priority config layer (add/override/drop/
    # replace — §6.2/§7). Its DROP ops are semantic-validated against the merged
    # db+framework base first (§6.4②: a drop must target a real lower-layer
    # item), then the layer is merged so its additions are visible to relations.
    if config_tables:
        base = merge_ir(layers, quiet=True)
        validate_config_drops(config_tables, base, cfg_label)
        layers = layers + [config_provider(config, location=cfg_location)]
        print(f'Applied config schema ({len(config_tables)} table entr'
              f'{"y" if len(config_tables) == 1 else "ies"})', file=sys.stderr)

    # config `relations` join as a further config layer (§8.6/P0-3: override,
    # not skip). They validate against — and detect single-column-unique FKs
    # (1:1) in — the merged base INCLUDING config.tables, so a relation may
    # reference a config-added table/column.
    if relations:
        base2 = merge_ir(layers, quiet=True)
        layers = layers + [relations_to_config_layer(relations, base2)]
        print(f'Applied {len(relations)} manual relation(s) from config', file=sys.stderr)

    # merge_ir runs Phase A (identity merge) + Phase B reconcile_db_fks and
    # derives fk_columns / schema_missing; the DB-FK "covered" count is the
    # drop in db_fk-flagged associations from the raw DB layer to the result.
    tables = merge_ir(layers)
    if db_result:  # count db_fk edges dropped from the raw DB layer to the merge.
        # The raw DB layer carries legacy db_fk booleans; the merged IR carries
        # provenance — _assoc_provenance reads either shape.
        covered = (sum(1 for t in db_result['tables'].values()
                       for a in t['associations'] if _assoc_provenance(a) == 'db_fk')
                   - sum(1 for t in tables.values()
                         for a in t['associations'] if _assoc_provenance(a) == 'db_fk'))
        if covered:
            print(f'{covered} DB FKs covered by explicit associations', file=sys.stderr)

    # §6.4②: config.tables references (association targets, primary_key columns)
    # must resolve in the FINAL merged IR (config-added tables/columns count).
    if config_tables:
        validate_config_references(config_tables, tables, cfg_label)

    # notes Phase 1 (Sol findings #1/#3): resolution/semantic-validation now
    # happens INSIDE _finish, after its --infer-fk step has added any inferred
    # relations to `tables` — so a note can target one (finding #3) — and its
    # result is filtered down to the tables that survive --only/--exclude
    # (finding #1). Pass the RAW config `notes:` (unresolved) plus a label;
    # `_finish` resolves them itself against its own final IR.
    _finish(tables, args, _resolve_title(config, url, fw_root, getattr(args, 'output', None)),
            notes=config_notes, notes_label=cfg_label,
            groups=config_groups, groups_label=cfg_label, lint_layers=layers)

def serialize_for_viewer(tables):
    """Convert the internal merged IR to the shape the HTML viewer JSON and the
    Excel export consume (§9.3): each association's structured `provenance` /
    `sources` is replaced by the legacy boolean flag it maps to (db_fk / manual /
    inferred, or NO flag for 'declared'), and both internal keys are dropped, so
    the output carries EXACTLY today's fields — provenance/sources never leak
    into the viewer JSON.

    Handles BOTH IR shapes, so it is safe to call unconditionally:
      - merged IR (main pipeline): an association has `provenance` -> convert it.
      - legacy IR (the demo: gen_demo.py feeds mysql_ir output straight into
        _finish; parser output carries db_fk/inferred booleans and no
        provenance) -> pass the existing flags through unchanged.
    This dual handling is what keeps the demo byte-identical. Pure: returns a
    deep copy, never mutates the input."""
    out = copy.deepcopy(tables)
    for t in out.values():
        t.pop('_fks', None)  # constraint details for --lint, never output
        for ix in t.get('indexes', []):
            ix.pop('_partial', None)  # internal 1:1-detection marker, never output
        for a in t.get('associations', []):
            if 'provenance' in a:
                prov = a.pop('provenance')
                a.pop('sources', None)
                a.update(legacy_flags_for(prov))
    return out

def _write_text_lf(path, text):
    r"""Write `text` to `path` as UTF-8 with LF line endings, regardless of
    platform. Every artifact written here (HTML, JSON, config, digest, DBML,
    Mermaid, PlantUML) is either byte-compared against a committed file
    (docs/index.html, examples/showcase/output/**) or re-parsed by a regex
    that assumes LF (generateUpdatedHTMLSource() in viewer.html matches `;\n`
    when re-embedding DATA/NOTES/GROUPS on export). Path.write_text() opens in
    text mode, which on Windows translates every '\n' to '\r\n' — that would
    both break the drift checks and silently corrupt the export regex.
    newline='' disables that translation, so the file gets exactly the LF
    bytes already in `text`. write_text() only grew a newline= parameter in
    Python 3.10, and this project's floor is 3.9 (pyproject: requires-python
    = ">=3.9"), so open() is used explicitly instead of
    path.write_text(text, encoding='utf-8', newline='')."""
    with path.open('w', encoding='utf-8', newline='') as f:
        f.write(text)

def _emit_config_text(tables, notes, groups, title, dest):
    # Extension dispatch + PyYAML availability are _emit_config_format's job —
    # _run_pipeline already called it fail-fast before any DB work, so this
    # only gets the dispatch result back, it never re-decides anything.
    doc = config_document(tables, notes, groups, title=title)
    return config_yaml_text(doc) if _emit_config_format(dest) == 'yaml' else config_json_text(doc)


# The --emit-* family: (flag, argparse attribute, builder). Every builder reads
# the provenance-preserving IR, so all of them run BEFORE serialize_for_viewer
# in _finish; each writes to a file or, for '-', to stdout. This one table
# drives the --diff exclusivity check, the --no-html guard, the output-path
# collision guard, the single-stdout guard and the write loop.
_EMIT_OUTPUTS = (
    ('--emit-json', 'emit_json',
     lambda t, n, g, title, a: emit_json_document(t, n, g)),
    ('--emit-config', 'emit_config',
     lambda t, n, g, title, a: _emit_config_text(t, n, g, title, a.emit_config)),
    ('--emit-digest', 'emit_digest',
     lambda t, n, g, title, a: emit_digest_document(
         t, n, g, title=title, verbose=getattr(a, 'digest_verbose', False))),
    ('--emit-dbml', 'emit_dbml',
     lambda t, n, g, title, a: emit_dbml_document(t, n, g)),
    ('--emit-mermaid', 'emit_mermaid',
     lambda t, n, g, title, a: emit_mermaid_document(t, n, g)),
    ('--emit-plantuml', 'emit_plantuml',
     lambda t, n, g, title, a: emit_plantuml_document(t, n, g)),
)


def _script_json(payload):
    """JSON for the viewer's data script block. `<` and `>` are escaped as
    \\u003c/\\u003e (still valid JSON, same rule as the viewer's
    safeJsonForScript): a comment containing "</script>" or "<!--<script" could
    otherwise end or hijack the block (comments are free text straight from the
    database)."""
    return (json.dumps(payload, ensure_ascii=False)
            .replace('<', '\\u003c').replace('>', '\\u003e'))


def viewer_languages():
    """Codes of the languages the diagram page can open in."""
    table = re.search(r'const LOCALES = (\{.*?\n\});\n', HTML_TEMPLATE, re.S)
    return ['en', *json.loads(table.group(1))]


def _render_html(max_rows, title, data_json):
    """Fill the viewer template's placeholders in ONE pass, so text substituted
    for one placeholder is never re-scanned for another: a title or a
    comment that happens to contain "__DATA_JSON__" stays literal. The title is
    HTML-escaped (it lands in <title> and <h1>; it comes from config `title:`,
    the database name or a directory name); data_json is already script-safe."""
    values = {'MAX_ROWS': str(max_rows),
              'TITLE': _html_escape(f'{title} — ERD', quote=False),
              'DATA_JSON': data_json}
    return re.sub(r'__(MAX_ROWS|TITLE|DATA_JSON)__', lambda m: values[m.group(1)],
                  HTML_TEMPLATE)


def _finish(tables, args, title_name, notes=None, notes_label='config',
            groups=None, groups_label='config', lint_layers=()):
    """Shared tail: FK inference, notes resolution, --only/--exclude filtering,
    HTML generation.

    `notes` (notes Phase 1) is now the RAW config `notes:` list (or None/empty)
    — resolved/semantically-validated HERE (Sol finding #3: AFTER --infer-fk,
    so a note may target a relation --infer-fk adds) and then filtered down to
    the tables that survive --only/--exclude (Sol finding #1: an excluded
    table's design notes must not leak into the HTML). `notes_label` names the
    config source for error messages (mirrors _run_pipeline's cfg_label; the
    demo passes 'demo'). Still never None-but-empty-list vs absent-key
    ambiguity in the output: an empty/None result omits the DATA_JSON `notes`
    key entirely, keeping the demo and every pre-Phase-1 config byte-identical
    to today's output.

    `groups` (groups Phase 1) is the RAW config `groups:` list (or None/empty),
    mirroring `notes` end to end: resolved/validated here against the same
    final IR, then its members filtered down to the tables that survive
    --only/--exclude (a group that loses every member that way is dropped
    entirely, rather than shipping an empty frame). `groups_label` mirrors
    `notes_label`. An empty/None result omits the DATA_JSON `groups` key
    entirely — same byte-equality guarantee as notes."""
    if getattr(args, 'infer_fk', False):
        inferred = infer_fk_associations(tables)
        if inferred:
            print(f'Inferred {inferred} relations from *_id columns', file=sys.stderr)

    # notes Phase 1: semantic validation + viewer resolution against the FINAL
    # IR — deliberately AFTER infer_fk (Sol finding #3) so a note can target an
    # inferred relation, and deliberately BEFORE --only/--exclude filtering
    # below so validation always sees the complete final IR (an excluded
    # table's note is still validated, just filtered out of the output after).
    notes_data = resolve_and_validate_notes(notes, tables, notes_label) if notes else None

    # groups Phase 1: semantic validation + viewer resolution against the
    # SAME final IR notes just validated against — before --only/--exclude,
    # for the same reason (validation always sees the complete schema; the
    # filtering below trims membership down after).
    groups_data = resolve_and_validate_groups(groups, tables, groups_label) if groups else None

    # single source of truth for "is this column really a foreign key" —
    # the FK badge and the PK/FK column view both read this instead of
    # guessing from the column name, so they can only ever show a column
    # that's backed by a real (declared, DB, or --infer-fk) association
    for t in tables.values():
        t['fk_columns'] = sorted({a['foreign_key'] for a in t['associations']
                                  if a.get('foreign_key')})

    # --lint judges the complete schema, before --only/--exclude: a table isn't
    # isolated just because its neighbour was filtered out of this diagram.
    lint = getattr(args, 'lint', False)
    if lint:
        lint_ignores = parse_lint_ignore(getattr(args, 'lint_ignore', None),
                                         lambda m: sys.exit(f'Error: {m}'))
        scope = lint_scope(lint_layers)
        findings = filter_lint(lint_tables(tables, scope), lint_ignores)

    def patterns(args_list):
        return [pat for arg in args_list for pat in arg.split(',') if pat]

    if args.only:
        pats = patterns(args.only)
        tables = {k: v for k, v in tables.items() if any(fnmatchcase(k, p) for p in pats)}
    if args.exclude:
        pats = patterns(args.exclude)
        tables = {k: v for k, v in tables.items() if not any(fnmatchcase(k, p) for p in pats)}
    if args.only or args.exclude:
        if not tables:
            sys.exit('Error: no tables left after --only/--exclude filtering')
        print(f'Filtered: {len(tables)} tables', file=sys.stderr)
    if lint:
        findings = [f for f in findings if f['table'] in tables]

    # Sol finding #1: drop table/relation notes whose table(s) didn't survive
    # --only/--exclude — their design info must not leak into the HTML for a
    # table that's no longer in it. A `relation` note ships only when BOTH its
    # endpoint tables survive (Sol re-review #2): filtering on `source_table`
    # alone would keep an `orders -> users` note — note body and `target:
    # users` and all — in an HTML that `--only orders` excluded `users` from.
    # `global` notes are diagram-wide (legend/overview), not tied to any one
    # table, so they always survive. A no-op when --only/--exclude weren't
    # passed: `tables` is then the unfiltered set, so every endpoint is present.
    #
    # Sol relaxation #3 (second half): a polymorphic relation note's `target`
    # is a SYNTHETIC, tableless name (see validate_config_references above) —
    # it can never be "in tables" the way a real target can, so requiring
    # that for a polymorphic note would silently drop every one of them.
    # Source survival is still required (the note is meaningless with no
    # source table left to attach to); the target check is skipped instead.
    if notes_data:
        notes_data = [n for n in notes_data
                      if n['scope'] == 'global'
                      or (n['scope'] == 'table' and n['table'] in tables)
                      or (n['scope'] == 'relation' and n['source_table'] in tables
                          and (n.get('polymorphic') or n['target'] in tables))]

    # groups Phase 1: narrow each group's membership to the tables that
    # survived --only/--exclude, then drop any group left with zero members —
    # a group frame drawn around nothing would be a bug in the viewer, not a
    # feature. A no-op when --only/--exclude weren't passed, same as notes.
    if groups_data:
        groups_data = [{**g, 'tables': [t for t in g['tables'] if t in tables]}
                       for g in groups_data]
        groups_data = [g for g in groups_data if g['tables']]

    # --diff (backlog #2): the CI drift gate. Same emit point as --emit-json/
    # --emit-config below (after notes/groups resolution and --only/--exclude
    # filtering, before the §9.3 serialize boundary that would replace
    # provenance with legacy flags), but a diff run is a COMPARISON MODE: it
    # never reaches HTML/Excel/emit-json/emit-config generation at all — it
    # renders the difference against a previously-saved --emit-json snapshot
    # and exits here. See diff.py's module docstring for the fixed
    # left=this-run/right=snapshot direction and the level1 identity rules.
    if getattr(args, 'diff', None) is not None:
        for _flag, _attr in ([(f, a) for f, a, _ in _EMIT_OUTPUTS]
                             + [('--excel', 'excel')]):
            if getattr(args, _attr, None):
                _diff_fail(f'--diff cannot be combined with {_flag} '
                          '(diff is a comparison mode — it never generates output)')
        diff_path = args.diff
        try:
            diff_raw = Path(diff_path).read_text(encoding='utf-8')
        except OSError as e:
            _diff_fail(f'--diff {diff_path!r}: {e.strerror or e}')
        try:
            diff_doc = json.loads(diff_raw)
        except json.JSONDecodeError as e:
            _diff_fail(f'--diff {diff_path!r}: not valid JSON ({e})')
        if not (isinstance(diff_doc, dict) and diff_doc.get('format') == 1
                and isinstance(diff_doc.get('schema'), dict)
                and isinstance(diff_doc['schema'].get('tables'), dict)):
            _diff_fail(f'--diff {diff_path!r} is not a valid --emit-json snapshot '
                      '(expected {"format": 1, "fingerprint": ..., "schema": {"tables": {...}}})')
        left_schema = canonical_schema(tables, notes_data, groups_data)
        right_schema = diff_doc['schema']
        # A shape-valid but internally-malformed snapshot (an association with
        # no `type`, a note that isn't an object, ...) would raise deep inside
        # snapshot_fingerprint/schema_diff/render. Catch it and exit 2 ("the
        # comparison couldn't run") rather than let the traceback surface as
        # exit 1, which a CI gate would misread as "drift detected".
        try:
            # Fast path: recompute the snapshot's OWN fingerprint from its
            # schema — never trust the stored `fingerprint` field, since a
            # snapshot hand-edited with a now-stale fingerprint must not report
            # a false "identical". An exact match means both sides serialize to
            # the same canonical payload, so the deep compare can be skipped.
            if snapshot_fingerprint(right_schema) == snapshot_fingerprint(left_schema):
                diff_result = empty_schema_diff()
            else:
                diff_result = schema_diff(left_schema, right_schema,
                                          include_provenance=getattr(args, 'diff_provenance', False))
            diff_html = getattr(args, 'diff_html', None)
            if diff_html or args.diff_format == 'markdown':
                marked_tables = diff_viewer_tables(
                    serialize_for_viewer(tables), serialize_for_viewer(right_schema['tables']),
                    left_schema, right_schema, diff_result,
                    include_provenance=getattr(args, 'diff_provenance', False))
            rendered = (render_json(diff_result) if args.diff_format == 'json'
                        else render_diff_markdown(diff_result, marked_tables)
                        if args.diff_format == 'markdown' else render_text(diff_result))
            if diff_html:
                payload = {'tables': marked_tables}
                if notes_data:
                    payload['notes'] = notes_data
                if groups_data:
                    payload['groups'] = groups_data
                if getattr(args, 'lang', None):
                    payload['lang'] = args.lang
                payload['diff'] = diff_viewer_summary(diff_result, Path(diff_path).name)
                diff_page = _render_html(args.max_rows, f'{title_name} — schema diff',
                                         _script_json(payload))
        except Exception as e:
            _diff_fail(f'--diff {diff_path!r}: snapshot is malformed ({e!r})')
        if diff_html:
            try:
                _write_text_lf(Path(diff_html), diff_page)
            except OSError as e:
                _diff_fail(f'--diff-html {diff_html!r}: {e.strerror or e}')
            print(f'Generated: {diff_html}', file=sys.stderr)
        sys.stdout.write(rendered)
        if diff_is_empty(diff_result):
            sys.exit(0)
        sys.exit(0 if getattr(args, 'diff_exit_zero', False) else 1)

    # Guard: --no-html must be accompanied by at least one other output format.
    no_html = getattr(args, 'no_html', False)
    if no_html and not lint and not any(getattr(args, attr, None) is not None for attr in (
            [a for _, a, _ in _EMIT_OUTPUTS] + ['excel'])):
        sys.exit('Error: --no-html specified but no other output format was requested '
                 '(use at least one of --emit-*, --excel or --lint)')

    # Guard: two file outputs must not resolve to the same path, or the second
    # write silently clobbers the first — `-o x.json --emit-json x.json` would
    # overwrite the HTML with the JSON, and `--emit-json y.xlsx --excel y.xlsx`
    # would overwrite the JSON with the workbook. stdout ('-') never collides.
    # Several outputs sent to stdout ('-') would be concatenated into one
    # stream that no consumer can parse, so at most one may use it.
    _to_stdout = [f for f, a, _ in _EMIT_OUTPUTS if getattr(args, a, None) == '-']
    if lint:
        _to_stdout.append('--lint')
    if len(_to_stdout) > 1:
        sys.exit(f'Error: {" and ".join(_to_stdout)} all write to stdout (-); '
                 'at most one output can use stdout')
    _seen_out = {}
    for _flag, _val in ([('-o/--output', None if no_html else getattr(args, 'output', None))]
                        + [(f, getattr(args, a, None)) for f, a, _ in _EMIT_OUTPUTS]
                        + [('--excel', getattr(args, 'excel', None))]):
        if not _val or _val == '-':
            continue
        _rp = Path(_val).resolve()
        if _rp in _seen_out:
            sys.exit(f'Error: {_seen_out[_rp]} and {_flag} both write to {_val!r}; '
                     'use distinct output paths')
        _seen_out[_rp] = _flag

    # --emit-* (see _EMIT_OUTPUTS): built HERE, before the §9.3 serialize
    # boundary below replaces `tables`' structured provenance/sources with the
    # legacy boolean flags — the emitters want the provenance-preserving shape,
    # already narrowed by --only/--exclude (the same `tables` the HTML/Excel
    # outputs below consume). The builders never mutate their input.
    emitted = [(flag, getattr(args, attr), build(tables, notes_data, groups_data, title_name, args))
               for flag, attr, build in _EMIT_OUTPUTS
               if getattr(args, attr, None) is not None]

    # §9.3 serialize boundary: convert the internal provenance/sources IR to
    # today's legacy-flag shape (a no-op pass-through for the already-legacy demo
    # IR), so BOTH the HTML DATA_JSON and the Excel export below see exactly the
    # fields they do today. This is the single point where provenance is undone.
    tables = serialize_for_viewer(tables)

    if not no_html:
        # _render_html fills the placeholders in one pass, so a comment
        # containing "__TITLE__" is never rewritten either.
        payload = {'tables': tables}
        if lint and findings:  # marks for the viewer only; Excel never sees them
            by_table = {}
            for f in findings:
                by_table.setdefault(f['table'], []).append(
                    {k: v for k, v in f.items() if k != 'table'})
            payload['tables'] = {k: {**t, 'lint': by_table[k]} if k in by_table else t
                                 for k, t in tables.items()}
        if notes_data:  # omit the key entirely when empty/None — demo byte-equality (§10.1)
            payload['notes'] = notes_data
        if groups_data:  # same byte-equality guarantee as notes
            payload['groups'] = groups_data
        if getattr(args, 'lang', None):
            payload['lang'] = args.lang
        html = _render_html(args.max_rows, title_name, _script_json(payload))

        out_path = getattr(args, 'output', 'erd.html')
        out = Path(out_path)
        # See _write_text_lf() for why this isn't out.write_text(...).
        _write_text_lf(out, html)
        print(f'Generated: {out} ({out.stat().st_size // 1024} KB)', file=sys.stderr)

    for _flag, dest, text in emitted:
        if dest == '-':
            sys.stdout.write(text)
        else:
            _write_text_lf(Path(dest), text)
            print(f'Generated: {dest}', file=sys.stderr)

    if getattr(args, 'excel', None):
        write_excel(tables, Path(args.excel), title_name,
                    template_path=getattr(args, 'excel_template', None), notes=notes_data,
                    groups=groups_data)
        print(f'Generated: {args.excel}', file=sys.stderr)
    elif getattr(args, 'excel_template', None):
        print('Warning: --excel-template has no effect without --excel', file=sys.stderr)

    if lint:
        unchecked = sum(1 for t in tables if t not in scope['physical'])
        render = render_lint_json if args.lint_format == 'json' else render_lint_text
        sys.stdout.write(render(findings, unchecked))
        if args.lint_fail and any(f['severity'] == 'warning' for f in findings):
            sys.exit(1)

if __name__ == '__main__':
    main()
