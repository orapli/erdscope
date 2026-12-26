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
        self.enums = {}       # CREATE TYPE ... AS ENUM: lower-case name -> values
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
                'TABLE', 'INDEX', 'VIEW', 'TYPE', '(', 'ON', 'AS'):
            seen.add(toks[i]['up'])
            i += 1
        if _sql_up(toks, i) == 'TYPE':
            name, i = _sql_name(toks, i + 1)
            if name and [_sql_up(toks, i + k) for k in range(3)] == ['AS', 'ENUM', '(']:
                self.enums[name[1].lower()] = [t['value'] for t in toks[i + 3:_sql_close(toks, i + 2)]
                                               if t['kind'] == 'str']
        elif _sql_up(toks, i) == 'INDEX':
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
        special = _sql_up(toks, 1) in ('FULLTEXT', 'SPATIAL')
        i = _sql_skip_if(toks, i + 1, 'ONLY')
        target, i = _sql_name(toks, i)
        while i < len(toks) and toks[i]['up'] != '(':
            special = special or toks[i]['up'] not in ('USING', 'BTREE')
            i += 1
        table = target and self.find(target)
        if not table or i >= len(toks):
            if target and target[1].lower() not in self.ignored:
                self.warn(toks[0], 'no_table', target[1])
            return
        end = _sql_close(toks, i)
        partial = any(t['up'] == 'WHERE' for t in toks[end:])
        self.add_index(table, name[1] if name else '', toks[i + 1:end], unique, toks[i], partial, special)

    def add_index(self, table, name, toks, unique, at, partial=False, special=False):
        cols, whole = _sql_index_columns(toks)
        if cols:
            table['indexes'].append({'name': name, 'columns': cols, 'unique': unique and whole,
                                     'partial': partial, 'at': at,
                                     'special': partial or special or not whole})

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
            self.add_index(table, name, inside, False, toks[0], special=up in ('FULLTEXT', 'SPATIAL'))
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
                values = enum_values(c['sql_type']) or self.enums.get(
                    c['sql_type'].lower().split('[')[0])
                if values:
                    col['values'] = values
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
                if ix.get('special'):
                    entry['_special'] = True  # for --lint, ditto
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
