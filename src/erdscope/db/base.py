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


PLUGIN_GUIDE = 'https://orapli.github.io/erdscope/plugins.html'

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

    def fetch_views(self, url):
        """Views in the same form, each with ``view: True`` and ``reads``, the names
        of the tables it selects from. Optional; called after ``fetch`` for --views."""
        return {}


def views_ir(names, col_rows, reads):
    """Views from (name, comment) rows, column rows as for mysql_ir, and
    (view, table it reads) pairs."""
    views = mysql_ir(names, col_rows, [], [])
    for name, view in views.items():
        view['view'] = True
        view['reads'] = sorted({table for v, table in reads if v == name and table != name})
    return views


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
                 COLUMN_KEY, COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT
                 [, ENUM_VALUES]) — the optional field is a JSON list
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
    for row in col_rows:
        tname, col, dtype, ctype, is_null, key, default, extra, comment = row[:9]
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
        values = json.loads(row[9]) if len(row) > 9 and row[9] else enum_values(ctype)
        if values:
            c['values'] = values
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
        if partial or len(row) > 6 and str(row[6]) in ('1', 'True', 't', 'true'):
            e['_special'] = True  # private, for --lint: not a plain index on its columns
        if not col:
            # functional/expression index component (MySQL 8 reports
            # COLUMN_NAME NULL): no column to show. The index no longer covers
            # exactly its listed columns, so it can't count as unique for 1:1
            # detection.
            e['unique'], e['_special'] = False, True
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
