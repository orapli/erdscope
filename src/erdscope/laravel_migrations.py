# ---------------------------------------------------------------------------
# laravel.migrations — the tables a Laravel app's database/migrations build.
#
# The migrations are read in order, never run: a small reader for the PHP they
# are written in (calls, closures, arrays, if/foreach, helper methods, class
# constants, config() files) follows each up() and applies what Schema:: and
# Blueprint calls do to a table set. A value only known at run time makes the
# call that needs it a file:line warning, not a guess.
# ---------------------------------------------------------------------------
_PHP_UNKNOWN = type('PhpUnknown', (), {'__repr__': lambda self: '<unknown>', '__bool__': lambda self: False})()
_PHP_TOKEN_RE = re.compile(r'''
    (?P<space>\s+ | //[^\n]*? (?=\?>|\n|$) | \#(?!\[)[^\n]* | /\*.*?\*/ | <\?php | <\?= | \?>)
  | (?P<heredoc><<<[ \t]*(?P<q>["']?)(?P<tag>\w+)(?P=q)\r?\n(?P<doc>.*?)(?:\n[ \t]*|(?<=\n))(?P=tag)\b)
  | (?P<single>'(?:[^'\\]|\\.)*')
  | (?P<double>"(?:[^"\\]|\\.)*")
  | (?P<var>\$\w+)
  | (?P<number>\d[\d_]*(?:\.\d+)?)
  | (?P<name>\\?[A-Za-z_][\w]*(?:\\[A-Za-z_]\w*)*)
  | (?P<op>\*\*|\?->|->|=>|::|===|!==|==|!=|<=>|<=|>=|\?\?=|\?\?|&&|\|\||\+\+|--|\.\.\.|[-+*/.|&%]=|\#\[|.)
''', re.X | re.S)
_PHP_MODIFIERS = {'public', 'protected', 'private', 'static', 'final', 'abstract', 'readonly', 'var'}
_PHP_BINARY = [  # loosest first
    {'??'}, {'||', 'or'}, {'&&', 'and'}, {'|', '&'}, {'==', '!=', '===', '!=='},
    {'<', '>', '<=', '>=', '<=>', 'instanceof'}, {'.', '+', '-'}, {'*', '/', '%'}, {'**'}]


class _PhpError(ValueError):
    pass


def _php_tokens(text):
    """[(kind, value, line)] with comments dropped; a double-quoted string is
    'str' when nothing is interpolated, else 'template'."""
    out, line = [], 1
    for m in _PHP_TOKEN_RE.finditer(text):
        kind, value, at = m.lastgroup, m.group(), line
        line += value.count('\n')
        if m.group('space') is not None:
            continue
        if m.group('heredoc') is not None:
            kind, value = ('str' if m.group('q') == "'" or '$' not in m.group('doc') else 'template'), m.group('doc')
        elif m.group('single') is not None:
            kind, value = 'str', re.sub(r"\\([\\'])", r'\1', value[1:-1])
        elif m.group('double') is not None:
            value = value[1:-1]
            kind = 'template' if re.search(r'(?<!\\)\$\w|\{\$', value) else 'str'
            value = re.sub(r'\\(["\\$])', r'\1', value) if kind == 'str' else value
        out.append((kind if kind != 'q' else 'op', value, at))
    return out


class _PhpParser:
    """Expressions and statements as nested tuples: (kind, line, ...)."""

    def __init__(self, tokens):
        self.toks, self.i = tokens + [('end', '', tokens[-1][2] if tokens else 1)], 0

    # --- tokens -------------------------------------------------------------
    @property
    def tok(self):
        return self.toks[self.i]

    def at(self, *values):
        return self.tok[0] in ('op', 'name') and self.tok[1] in values

    def take(self, *values):
        if self.at(*values):
            self.i += 1
            return True
        return False

    def need(self, value):
        if not self.take(value):
            raise _PhpError(f'expected {value!r}')

    def skip_group(self):
        """Past the bracketed group that starts here."""
        depth = 0
        while self.tok[0] != 'end':
            if self.tok[0] == 'op':
                depth += (self.tok[1] in ('(', '[', '{', '#[')) - (self.tok[1] in (')', ']', '}'))
            self.i += 1
            if depth <= 0:
                return

    # --- expressions ----------------------------------------------------------
    def expr(self):
        line = self.tok[2]
        left = self.binary(0)
        if self.take('?'):
            if self.take(':'):
                return ('either', line, left, self.expr())
            then = self.expr()
            self.need(':')
            return ('cond', line, left, then, self.expr())
        if self.take('='):
            self.take('&')
            return ('assign', line, left, self.expr())
        if self.take('??=', '.=', '+=', '-=', '*=', '/=', '|=', '&=', '%='):
            self.expr()
            return ('assign', line, left, ('unknown', line))
        return left

    def binary(self, level):
        if level == len(_PHP_BINARY):
            return self.unary()
        left = self.binary(level + 1)
        while self.at(*_PHP_BINARY[level]):
            op, line = self.tok[1], self.tok[2]
            self.i += 1
            left = ('binary', line, op, left, self.binary(level + 1))
            if self.at('='):  # `$a && $b = f()`
                self.i += 1
                self.expr()
        return left

    def unary(self):
        line = self.tok[2]
        if self.take('!'):
            return ('not', line, self.unary())
        if self.take('-'):
            return ('minus', line, self.unary())
        if self.take('@', '&', '+', '++', '--', 'clone', 'print', '...'):
            return self.unary()
        if self.take('throw', 'yield', 'include', 'require', 'include_once', 'require_once'):
            self.expr()
            return ('unknown', line)
        if self.at('(') and self.toks[self.i + 1][0] == 'name' and self.toks[self.i + 2][1] == ')' \
                and self.toks[self.i + 1][1].lower() in ('string', 'int', 'bool', 'array', 'float', 'object'):
            self.i += 3
            return self.unary()
        return self.postfix(self.primary())

    def primary(self):
        kind, value, line = self.tok
        if kind in ('str', 'template', 'var', 'number'):
            self.i += 1
            if kind == 'number':
                value = float(value.replace('_', '')) if '.' in value else int(value.replace('_', ''))
            return (kind, line, value)
        if self.take('#['):
            self.i -= 1
            self.skip_group()
            return self.primary()
        if self.take('('):
            inner = self.expr()
            self.need(')')
            return inner
        if self.take('['):
            return ('array', line, self.items(']'))
        if kind != 'name':
            raise _PhpError(f'unexpected {value!r}')
        self.i += 1
        word = value.lower()
        if word == 'static' and self.at('fn', 'function'):
            return self.primary()
        if word in ('array', 'list') and self.take('('):
            return ('array', line, self.items(')'))
        if word in ('fn', 'function'):
            return self.closure(word, line)
        if word == 'new':
            if self.at('class') or self.at('#['):
                while not self.at('class'):
                    self.skip_group()
                self.i += 1
                if self.at('('):
                    self.skip_group()
                return ('class', line, self.class_body())
            made = self.primary()
            if self.at('('):
                self.skip_group()
            return ('new', line, made)
        if word == 'match':
            self.skip_group()
            self.skip_group()
            return ('unknown', line)
        return ('name', line, value)

    def closure(self, word, line):
        self.take('&')
        params = self.params()
        if self.take('use'):
            self.skip_group()
        self.return_type('{', '=>')
        if word == 'fn':
            self.need('=>')
            return ('closure', line, params, [('return', line, self.expr())])
        return ('closure', line, params, self.block())

    def params(self):
        """Parameter names with their default expression or None."""
        self.need('(')
        out = []
        while not self.take(')'):
            if self.tok[0] == 'end':
                raise _PhpError('unterminated parameters')
            if self.at('#['):
                self.skip_group()
                continue
            kind, value, _ = self.tok
            self.i += 1
            if kind == 'var':
                out.append((value, self.expr() if self.take('=') else None))
        return out

    def return_type(self, *ends):
        if self.take(':'):
            while not self.at(*ends) and self.tok[0] != 'end' and not self.at(';'):
                self.i += 1

    def items(self, close):
        """[(key or None, value)] up to `close`; a spread has the key '...'."""
        out = []
        while not self.take(close):
            if self.take(','):
                continue
            if self.take('...'):
                out.append(('...', self.expr()))
                continue
            value = self.expr()
            out.append((value, self.expr()) if self.take('=>') else (None, value))
            if not self.at(',', close):
                raise _PhpError(f'expected {close!r}')
        return out

    def args(self):
        """Call arguments [(name or None, expression)]."""
        self.need('(')
        out = []
        while not self.take(')'):
            if self.take(','):
                continue
            name = None
            if self.tok[0] == 'name' and self.toks[self.i + 1][1] == ':':
                name = self.tok[1]
                self.i += 2
            spread = self.take('...')
            if spread and self.at(')'):
                continue
            out.append(('...' if spread else name, self.expr()))
            if not self.at(',', ')'):
                raise _PhpError("expected ')'")
        return out

    def postfix(self, node):
        while True:
            line = self.tok[2]
            if self.at('->', '?->', '::'):
                static = self.tok[1] == '::'
                self.i += 1
                kind, value, line = self.tok
                if kind == 'op' and value == '{':
                    self.skip_group()
                    value = None
                elif kind in ('name', 'var'):
                    self.i += 1
                else:
                    raise _PhpError(f'unexpected {value!r}')
                if self.at('(') and value:
                    node = ('call', line, node, value, self.args())
                else:
                    node = ('static' if static else 'prop', line, node, value)
            elif self.at('('):
                node = ('call', line, None, node, self.args())
            elif self.take('['):
                key = None if self.at(']') else self.expr()
                self.need(']')
                node = ('index', line, node, key)
            elif self.take('++', '--'):
                node = ('unknown', line)
            else:
                return node

    # --- statements -------------------------------------------------------------
    def block(self):
        """`{ … }` or a single statement, as a list."""
        if not self.take('{'):
            return [self.statement()]
        out = []
        while not self.take('}'):
            if self.tok[0] == 'end':
                raise _PhpError('unterminated block')
            out.append(self.statement())
        return out

    def statement(self):
        start, line = self.i, self.tok[2]
        try:
            return self.read_statement(line)
        except _PhpError:
            # step over it; the caller says so if it touched the schema
            self.i, seen = start, []
            while self.tok[0] != 'end' and not self.at(';', '}'):
                begin = self.i
                self.skip_group() if self.at('{', '(', '[') else setattr(self, 'i', self.i + 1)
                seen += [t[1] for t in self.toks[begin:self.i]]
            self.take(';')
            return ('skipped', line, 'Schema' in seen or '$table' in seen)

    def read_statement(self, line):
        if self.take(';'):
            return ('pass', line)
        if self.at('{'):
            return ('block', line, self.block())
        if self.take('if', 'elseif'):
            self.need('(')
            cond = self.expr()
            self.need(')')
            then, other = self.block(), []
            if self.at('elseif'):
                other = [self.read_statement(self.tok[2])]
            elif self.take('else'):
                other = self.block()
            return ('if', line, cond, then, other)
        if self.take('foreach'):
            self.need('(')
            over = self.expr()
            self.need('as')
            key, value = None, self.expr()
            if self.take('=>'):
                key, value = value, self.expr()
            self.need(')')
            return ('foreach', line, over, key, value, self.block())
        if self.take('return'):
            value = None if self.at(';') else self.expr()
            self.take(';')
            return ('return', line, value)
        if self.at('throw', 'exit', 'die'):
            while not self.take(';'):
                self.skip_group() if self.at('{', '(', '[') else setattr(self, 'i', self.i + 1)
                if self.tok[0] == 'end':
                    break
            return ('return', line, None)
        if self.take('continue', 'break'):
            self.take(';')
            return ('continue', line)
        if self.take('try'):
            body = self.block()
            while self.take('catch'):
                self.skip_group()
                self.skip_group()
            if self.take('finally'):
                body += self.block()
            return ('block', line, body)
        if self.at('while', 'for', 'switch', 'do', 'echo', 'global', 'function'):
            raise _PhpError('not followed')
        value = self.expr()
        if not self.take(';') and self.tok[0] != 'end':
            raise _PhpError("expected ';'")
        return ('expr', line, value)

    # --- classes and files --------------------------------------------------------
    def class_body(self):
        """{'values': {name: expression}, 'methods': {name: (params, block)}}"""
        while not self.at('{'):
            if self.tok[0] == 'end':
                raise _PhpError('no class body')
            self.i += 1
        self.i += 1
        values, methods = {}, {}
        while not self.take('}') and self.tok[0] != 'end':
            if self.at('#[', '{'):
                self.skip_group()
            elif self.take('function'):
                self.take('&')
                name = self.tok[1]
                self.i += 1
                params = self.params()
                self.return_type('{')
                if not self.take(';'):
                    methods[name] = (params, self.block())
            elif self.tok[0] in ('var', 'name') and self.toks[self.i + 1][1] == '=':
                name = self.tok[1].lstrip('$')
                self.i += 2
                try:
                    values[name] = self.expr()
                except _PhpError:
                    while not self.at(';') and self.tok[0] != 'end':
                        self.i += 1
            else:
                self.i += 1
        return {'values': values, 'methods': methods}

    def file(self):
        """(classes, the file's `return` expression or None)."""
        classes, returned = [], None
        while self.tok[0] != 'end':
            if self.at('#['):
                self.skip_group()
            elif self.at('class') and self.toks[self.i + 1][0] == 'name':
                self.i += 1
                classes.append(self.class_body())
            elif self.take('return'):
                returned = self.expr()
                if returned[0] == 'class':
                    classes.append(returned[2])
            else:
                self.i += 1
        return classes, returned


# --- what the calls act on --------------------------------------------------------
class _PhpReturn(Exception):
    def __init__(self, value):
        self.value = value


class _PhpContinue(Exception):
    pass


class _LaravelSchema:
    """The Schema facade (also what Schema::connection() returns)."""


class _LaravelThis:
    def __init__(self, cls):
        self.cls = cls


class _LaravelBlueprint:
    def __init__(self, table, creating):
        self.table, self.creating, self.ops = table, creating, []


class _LaravelFluent:
    """A column, index or foreign key being described by chained calls."""

    def __init__(self, op, line, **data):
        self.op, self.line, self.data, self.said = op, line, data, {}


# column method -> (display type, SQL type)
_LARAVEL_COLUMNS = {
    'char': ('string', 'char'), 'string': ('string', 'varchar'), 'tinyText': ('text', 'tinytext'),
    'text': ('text', 'text'), 'mediumText': ('text', 'mediumtext'), 'longText': ('text', 'longtext'),
    'integer': ('integer', 'int'), 'tinyInteger': ('integer', 'tinyint'),
    'smallInteger': ('integer', 'smallint'), 'mediumInteger': ('integer', 'mediumint'),
    'bigInteger': ('bigint', 'bigint'), 'float': ('float', 'float'), 'double': ('float', 'double'),
    'decimal': ('decimal', 'decimal'), 'boolean': ('boolean', 'boolean'), 'enum': ('enum', 'enum'),
    'set': ('string', 'set'), 'json': ('json', 'json'), 'jsonb': ('jsonb', 'jsonb'), 'date': ('date', 'date'),
    'dateTime': ('datetime', 'datetime'), 'dateTimeTz': ('datetime', 'datetime'), 'time': ('time', 'time'),
    'timeTz': ('time', 'time'), 'timestamp': ('datetime', 'timestamp'), 'timestampTz': ('datetime', 'timestamp'),
    'year': ('integer', 'year'), 'binary': ('binary', 'blob'), 'uuid': ('uuid', 'uuid'),
    'ulid': ('string', 'char(26)'), 'ipAddress': ('inet', 'inet'), 'macAddress': ('string', 'macaddr'),
    'geometry': ('geometry', 'geometry'), 'geography': ('geography', 'geography'), 'point': ('point', 'point'),
    'polygon': ('polygon', 'polygon'), 'lineString': ('linestring', 'linestring'), 'vector': ('vector', 'vector'),
    'tsvector': ('tsvector', 'tsvector'),
}
_LARAVEL_COLUMNS_CI = {k.lower(): v for k, v in _LARAVEL_COLUMNS.items()}
_LARAVEL_INCREMENTS = {
    'id': 'bigInteger', 'increments': 'integer', 'integerincrements': 'integer', 'bigincrements': 'bigInteger',
    'mediumincrements': 'mediumInteger', 'smallincrements': 'smallInteger', 'tinyincrements': 'tinyInteger'}
_LARAVEL_FOREIGN = {'foreignid': 'bigInteger', 'foreignuuid': 'uuid', 'foreignulid': 'ulid'}
_LARAVEL_INDEXES = {'index': 'index', 'unique': 'unique', 'primary': 'primary', 'fulltext': 'fulltext',
                    'spatialindex': 'spatialindex', 'rawindex': 'rawindex'}
_LARAVEL_TIMESTAMPS = {'timestamps', 'nullabletimestamps', 'timestampstz', 'nullabletimestampstz', 'datetimes',
                       'datetimestz'}
_LARAVEL_MORPHS_RE = re.compile(r'(nullable)?(numeric|uuid|ulid)?morphs$')


class _LaravelReader:
    def __init__(self, app, tables, driver, models, warn):
        self.app, self.tables, self.driver, self.models = app, tables, driver, models
        self.warn_line, self.path, self.fks, self.configs, self.depth = warn, None, [], {}, 0

    def warn(self, line, message):
        self.warn_line(self.path, line, message)

    # --- running a migration ------------------------------------------------------
    def migration(self, path, cls):
        self.path = path
        if 'up' in cls['methods']:
            self.method(cls, 'up', [])

    def method(self, cls, name, args):
        if self.depth > 20:
            return _PHP_UNKNOWN
        params, body = cls['methods'][name]
        return self.run(params, body, args, {'$this': _LaravelThis(cls)})

    def run(self, params, body, args, env):
        env = dict(env)
        for i, (name, default) in enumerate(params):
            env[name] = args[i] if i < len(args) else self.value(default, env) if default else _PHP_UNKNOWN
        self.depth += 1
        try:
            self.block(body, env)
        except _PhpReturn as r:
            return r.value
        finally:
            self.depth -= 1
        return None

    def block(self, body, env):
        for node in body:
            self.statement(node, env)

    def statement(self, node, env):
        kind, line = node[:2]
        if kind == 'expr':
            self.value(node[2], env)
        elif kind == 'block':
            self.block(node[2], env)
        elif kind == 'return':
            raise _PhpReturn(self.value(node[2], env) if node[2] else None)
        elif kind == 'continue':
            raise _PhpContinue()
        elif kind == 'if':
            test = self.value(node[2], env)
            if test is _PHP_UNKNOWN:  # an unknown guard clause is not taken, other branches are
                test = not all(n[0] in ('return', 'continue') for n in node[3])
            self.block(node[3] if test else node[4], env)
        elif kind == 'foreach':
            over = self.value(node[2], env)
            if isinstance(over, (list, dict)):
                for key, value in list(over.items() if isinstance(over, dict) else enumerate(over))[:1000]:
                    if node[3]:
                        self.assign(node[3], key, env)
                    self.assign(node[4], value, env)
                    try:
                        self.block(node[5], env)
                    except _PhpContinue:
                        pass
            elif self.touches_schema(node[5]):
                self.warn(line, 'loop over a value only known at run time — skipped')
        elif kind == 'skipped' and node[2]:
            self.warn(line, 'statement not understood — skipped')

    def touches_schema(self, node):
        if isinstance(node, tuple) and node[:1] == ('name',) and node[2].rsplit('\\', 1)[-1] == 'Schema':
            return True
        return isinstance(node, (list, tuple)) and any(self.touches_schema(n) for n in node)

    def assign(self, target, value, env):
        if target[0] == 'var':
            env[target[2]] = value
        elif target[0] == 'array':
            for i, (key, item) in enumerate(target[2]):
                self.assign(item, self.item(value, self.value(key, env) if key else i), env)
        elif target[0] == 'index' and target[2][0] == 'var':
            held = env.get(target[2][2])
            if isinstance(held, list) and target[3] is None:
                env[target[2][2]] = [*held, value]
            elif isinstance(held, (list, dict)) and target[3] is not None:
                key = self.value(target[3], env)
                env[target[2][2]] = {**(held if isinstance(held, dict) else dict(enumerate(held))), key: value} \
                    if isinstance(key, (str, int)) else _PHP_UNKNOWN

    # --- expressions ----------------------------------------------------------------
    def item(self, of, key):
        if isinstance(of, dict) and isinstance(key, (str, int)):
            return of.get(key)
        if isinstance(of, list) and isinstance(key, int):
            return of[key] if key < len(of) else None
        return _PHP_UNKNOWN

    def value(self, node, env):
        kind = node[0]
        if kind in ('str', 'number'):
            return node[2]
        if kind == 'var':
            return env.get(node[2], _PHP_UNKNOWN)
        if kind == 'template':
            return self.template(node[2], env)
        if kind == 'name':
            return {'true': True, 'false': False, 'null': None}.get(node[2].lower(), _PHP_UNKNOWN)
        if kind == 'array':
            return self.array(node[2], env)
        if kind == 'closure':
            return ('closure', node[2], node[3], env)
        if kind == 'assign':
            value = self.value(node[3], env)
            self.assign(node[2], value, env)
            return value
        if kind == 'not':
            value = self.value(node[2], env)
            return value if value is _PHP_UNKNOWN else not value
        if kind == 'minus':
            value = self.value(node[2], env)
            return -value if isinstance(value, (int, float)) else _PHP_UNKNOWN
        if kind == 'either':
            value = self.value(node[2], env)
            return value if value and value is not _PHP_UNKNOWN else self.value(node[3], env)
        if kind == 'cond':
            test = self.value(node[2], env)
            return test if test is _PHP_UNKNOWN else self.value(node[3 if test else 4], env)
        if kind == 'binary':
            return self.binary(node, env)
        if kind == 'index':
            return self.item(self.value(node[2], env), self.value(node[3], env)) if node[3] else _PHP_UNKNOWN
        if kind == 'static':
            return self.static(node, env)
        if kind == 'prop':
            of = self.value(node[2], env)
            return self.member(of, node[3], env) if isinstance(of, _LaravelThis) else _PHP_UNKNOWN
        if kind == 'call':
            return self.call(node, env)
        if kind == 'new':
            return self.class_named(node[2])
        return _PHP_UNKNOWN

    def template(self, text, env):
        lost = []

        def put(m):
            value = env.get('$' + (m.group(1) or m.group(2)), _PHP_UNKNOWN)
            if not isinstance(value, (str, int)):
                lost.append(value)
            return str(value)
        text = re.sub(r'\{\$(\w+)\}|\$(\w+)(?!\w|->|\[)', put, text)
        return _PHP_UNKNOWN if lost or '{$' in text or '$' in text else text

    def array(self, items, env):
        out, keyed = [], False
        for key, node in items:
            value = self.value(node, env)
            if key == '...':
                if not isinstance(value, (list, dict)):
                    return _PHP_UNKNOWN
                pairs = list(value.items()) if isinstance(value, dict) else [(None, v) for v in value]
                keyed = keyed or isinstance(value, dict)
                out += pairs
                continue
            key = self.value(key, env) if key else None
            keyed = keyed or key is not None
            out.append((key, value))
        if not keyed:
            return [v for _, v in out]
        result = {}
        for i, (key, value) in enumerate(out):
            result[key if isinstance(key, (str, int)) else i] = value
        return result

    def binary(self, node, env):
        op, left = node[2], self.value(node[3], env)
        if op == '??':
            return self.value(node[4], env) if left is None or left is _PHP_UNKNOWN else left
        if op in ('&&', 'and', '||', 'or'):
            stop = op in ('||', 'or')
            if left is not _PHP_UNKNOWN and bool(left) == stop:
                return stop
            right = self.value(node[4], env)
            if right is not _PHP_UNKNOWN and bool(right) == stop:
                return stop
            return _PHP_UNKNOWN if _PHP_UNKNOWN in (left, right) else not stop
        right = self.value(node[4], env)
        if left is _PHP_UNKNOWN or right is _PHP_UNKNOWN:
            return _PHP_UNKNOWN
        if op in ('==', '==='):
            return left == right
        if op in ('!=', '!=='):
            return left != right
        if op == '.':
            return f'{left}{right}' if isinstance(left, (str, int)) and isinstance(right, (str, int)) else _PHP_UNKNOWN
        if op in ('+', '-', '*', '**') and all(isinstance(v, int) and abs(v) < 1 << 16 for v in (left, right)):
            return left + right if op == '+' else left - right if op == '-' else left * right if op == '*' \
                else left ** right if 0 <= right < 32 else _PHP_UNKNOWN
        return _PHP_UNKNOWN

    def class_named(self, node):
        return ('model', node[2].rsplit('\\', 1)[-1]) if node[0] == 'name' else _PHP_UNKNOWN

    def static(self, node, env):
        of, name = node[2], (node[3] or '').lstrip('$')
        if of[0] == 'name' and name == 'class':
            return self.class_named(of)
        this = env.get('$this')
        if of[0] == 'name' and of[2].lower() in ('self', 'static') and isinstance(this, _LaravelThis):
            return self.member(this, name, env)
        return _PHP_UNKNOWN

    def member(self, this, name, env):
        node = this.cls['values'].get(name)
        return self.value(node, {'$this': this}) if node else _PHP_UNKNOWN

    def model_table(self, value):
        """Table of `User::class`, `new User` or a class-name string."""
        if isinstance(value, str):
            value = ('model', value.rsplit('\\', 1)[-1])
        if not (isinstance(value, tuple) and value[0] == 'model'):
            return None
        table = self.models.get(value[1]) or class_to_table(value[1])
        passport = f'oauth_{table}'  # Laravel Passport's models
        return passport if table not in self.tables and passport in self.tables else table

    # --- calls ------------------------------------------------------------------------
    def call(self, node, env):
        line, of, name = node[1], node[2], node[3]
        if of is None:
            return self.function(name, node[4], env)
        args, named = [], {}
        for key, arg in node[4]:
            value = self.value(arg, env)
            if key == '...':
                args += value if isinstance(value, list) else [_PHP_UNKNOWN]
            elif key:
                named[key] = value
            else:
                args.append(value)
        if of[0] == 'name':
            owner = of[2].rsplit('\\', 1)[-1]
            if owner == 'Schema':
                return self.schema(name, args, named, line)
            if owner == 'DB':
                if name == 'getDriverName':
                    return self.driver
                if name == 'connection':
                    return ('connection',)
                if name in ('statement', 'unprepared') and args and isinstance(args[0], str):
                    self.raw_sql(args[0], line)
                if name == 'transaction' and args:
                    self.invoke(args[0], [_PHP_UNKNOWN])
                return ('raw', args[0]) if name == 'raw' and args else _PHP_UNKNOWN
            if owner.lower() in ('self', 'static'):
                this = env.get('$this')
                return self.method(this.cls, name, args) \
                    if isinstance(this, _LaravelThis) and name in this.cls['methods'] else _PHP_UNKNOWN
            return _PHP_UNKNOWN
        target = self.value(of, env)
        if isinstance(target, _LaravelSchema):
            return self.schema(name, args, named, line)
        if isinstance(target, _LaravelBlueprint):
            return self.blueprint(target, name, args, named, line)
        if isinstance(target, _LaravelFluent):
            target.said[name.lower()] = _laravel_arguments(name, args, named)
            return target
        if isinstance(target, _LaravelThis) and name in target.cls['methods']:
            return self.method(target.cls, name, args)
        if name == 'each' and isinstance(target, (list, dict)) and args:
            for key, value in target.items() if isinstance(target, dict) else enumerate(target):
                self.invoke(args[0], [value, key])
            return target
        if isinstance(target, tuple) and target:
            if target[0] == 'connection' and name in ('getDriverName', 'getName'):
                return self.driver
            if target[0] == 'model' and name == 'getTable':
                return self.model_table(target)
        return _PHP_UNKNOWN

    def is_schema_closure(self, value):
        return isinstance(value, tuple) and value[:1] == ('closure',) and (
            self.touches_schema(value[2]) or any(isinstance(v, _LaravelBlueprint) for v in value[3].values()))

    def invoke(self, closure, args):
        if isinstance(closure, tuple) and closure and closure[0] == 'closure':
            return self.run(closure[1], closure[2], args, closure[3])
        return _PHP_UNKNOWN

    def function(self, name, arg_nodes, env):
        args = [self.value(a, env) for _, a in arg_nodes]
        name = name[2].lower().lstrip('\\') if name[0] == 'name' else None
        if name == 'collect' and args:
            return args[0]
        if any(self.is_schema_closure(a) for a in args):  # rescue(fn), rescue_if($test, fn), tap(…)
            for a in args if False not in args else ():
                self.invoke(a, [_PHP_UNKNOWN])
            return _PHP_UNKNOWN
        if name is None or not args:
            return _PHP_UNKNOWN
        if name == 'config' and isinstance(args[0], str):
            found = self.config(args[0])
            return args[1] if len(args) > 1 and (found is None or found is _PHP_UNKNOWN) else found
        if name == 'env':
            return args[1] if len(args) > 1 else None
        if name in ('is_null', 'empty', 'isset') and args[0] is not _PHP_UNKNOWN:
            return args[0] is None if name == 'is_null' else not args[0] if name == 'empty' else args[0] is not None
        if name == 'throw_if':
            return None
        if name == 'in_array' and len(args) > 1 and isinstance(args[1], list) and args[0] is not _PHP_UNKNOWN:
            return True if args[0] in args[1] else _PHP_UNKNOWN if _PHP_UNKNOWN in args[1] else False
        if name == 'array_keys' and isinstance(args[0], dict):
            return list(args[0])
        if name == 'array_values' and isinstance(args[0], dict):
            return list(args[0].values())
        if name == 'array_merge' and all(isinstance(a, list) for a in args):
            return [v for a in args for v in a]
        if name == 'is_array' and args[0] is not _PHP_UNKNOWN:
            return isinstance(args[0], (list, dict))
        if name == 'is_string' and args[0] is not _PHP_UNKNOWN:
            return isinstance(args[0], str)
        if name == 'count' and isinstance(args[0], (list, dict)):
            return len(args[0])
        return _PHP_UNKNOWN

    def config(self, key):
        """config('permission.table_names.roles') from config/permission.php."""
        file, *path = key.split('.')
        if file not in self.configs:
            self.configs[file] = _PHP_UNKNOWN
            source = self.app / 'config' / f'{file}.php' if self.app and re.fullmatch(r'[\w-]+', file) else None
            if source and source.is_file():
                try:
                    returned = _PhpParser(_php_tokens(
                        source.read_text(encoding='utf-8', errors='replace'))).file()[1]
                except (_PhpError, OSError):
                    returned = None
                if returned:
                    self.configs[file] = self.value(returned, {})
        value = self.configs[file]
        for part in path:
            value = self.item(value, part)
        return value

    def raw_sql(self, sql, line):
        if re.match(r'\s*(create\s+table|drop\s+table|alter\s+table\s+\S+\s+(add|drop|rename|change)\s+(?!constraint))',
                    sql, re.I):
            self.warn(line, 'raw SQL that changes a table is not read')

    # --- Schema:: ---------------------------------------------------------------------
    def has_columns(self, table, names):
        if not isinstance(table, str) or not all(isinstance(n, str) for n in names):
            return _PHP_UNKNOWN
        have = {c['name'].lower() for c in self.tables.get(table, {}).get('columns', [])}
        return all(n.lower() in have for n in names)

    def schema(self, name, args, named, line):
        args = args + list(named.values())
        table = args[0] if args else None
        op = name.lower()
        if op in ('connection', 'setconnection'):
            return _LaravelSchema()
        if op == 'getconnection':
            return ('connection',)
        if op == 'withoutforeignkeyconstraints':
            return self.invoke(table, [])
        if op in ('hascolumn', 'hascolumns'):
            return self.has_columns(table, _laravel_names(args[1:2]))
        if op == 'hastable':
            return table in self.tables if isinstance(table, str) else _PHP_UNKNOWN
        if op == 'hasindex' and isinstance(table, str) and len(args) > 1:
            return any(args[1] in (i['name'], i['columns']) for i in self.tables.get(table, {}).get('indexes', []))
        if op in ('whentablehascolumn', 'whentabledoesnthavecolumn') and len(args) > 2:
            if bool(self.has_columns(table, [args[1]])) == (op == 'whentablehascolumn'):
                return self.schema('table', [table, args[2]], {}, line)
            return None
        if op not in ('create', 'table', 'drop', 'dropifexists', 'rename', 'dropcolumns'):
            return _PHP_UNKNOWN
        if not isinstance(table, str):
            self.warn(line, f'Schema::{name}() on a table name only known at run time — skipped')
        elif op in ('drop', 'dropifexists'):
            self.tables.pop(table, None)
            self.fks = [f for f in self.fks if f['table'] != table]
        elif op == 'rename':
            self.rename(table, args[1] if len(args) > 1 else None)
        elif op == 'dropcolumns':
            self.drop_columns(table, _laravel_names(args[1:]))
        else:
            if op == 'table' and table not in self.tables:
                self.warn(line, f'Schema::table() on unknown table {table!r} — skipped')
                return None
            blueprint = _LaravelBlueprint(table, op == 'create')
            if op == 'create':
                self.tables[table] = {'columns': [], 'indexes': [], 'primary_key': None}
            self.invoke(args[1] if len(args) > 1 else None, [blueprint])
            self.apply(blueprint)
        return None

    def rename(self, old, new):
        if isinstance(new, str) and old in self.tables:
            self.tables[new] = self.tables.pop(old)
            for fk in self.fks:
                fk['table'] = new if fk['table'] == old else fk['table']
                fk['target'] = new if fk['target'] == old else fk['target']

    # --- Blueprint --------------------------------------------------------------------
    def blueprint(self, bp, name, args, named, line):
        """One `$table->…()` call: what it adds is applied when the closure ends,
        since the calls chained on it still have to be heard."""
        op, values = name.lower(), _laravel_arguments(name, args, named)
        args = values
        first = args[0] if args else None

        def add(op_, **data):
            fluent = _LaravelFluent(op_, line, **data)
            bp.ops.append(fluent)
            return fluent

        def column(method, col, size=(), **more):
            if not isinstance(col, str):
                self.warn(line, f'{name}() on {bp.table!r}: column name only known at run time — skipped')
                return _LaravelFluent('none', line)
            return add('column', name=col, method=method, size=[s for s in size if isinstance(s, (int, float))], **more)

        if op == 'after' and len(args) > 1:
            return self.invoke(args[1], [bp])
        if op in _LARAVEL_INCREMENTS:
            return column(_LARAVEL_INCREMENTS[op], first if first is not None else 'id', auto=True)
        if op in _LARAVEL_FOREIGN:
            return column(_LARAVEL_FOREIGN[op], first)
        if op in ('foreignidfor', 'dropforeignidfor', 'dropconstrainedforeignidfor'):
            table = self.model_table(first)
            col = args[1] if len(args) > 1 else None
            if table and col is None:
                model = first[1] if isinstance(first, tuple) else first.rsplit('\\', 1)[-1]
                key = self.key_of(table)
                col = f'{to_snake(model)}_{key["name"] if key else "id"}'
            if op == 'foreignidfor':
                return column('like', col, like=table)
            if isinstance(col, str):
                add('dropforeign', what=[col])
                if op == 'dropconstrainedforeignidfor':
                    add('dropcolumn', names=[col])
            return None
        if op in _LARAVEL_TIMESTAMPS:
            for col in ('created_at', 'updated_at'):
                column('timestamp', col).said['nullable'] = []
            return None
        if op in ('softdeletes', 'softdeletestz', 'softdeletesdatetime'):
            made = column('timestamp', first if isinstance(first, str) else 'deleted_at')
            made.said['nullable'] = []
            return made
        if op == 'remembertoken':
            made = column('string', 'remember_token', [100])
            made.said['nullable'] = []
            return made
        morphs = _LARAVEL_MORPHS_RE.match(op)
        if morphs and isinstance(first, str):
            made = [column('string', f'{first}_type'),
                    column({'uuid': 'uuid', 'ulid': 'ulid'}.get(morphs.group(2), 'bigInteger'), f'{first}_id')]
            for c in made:
                if morphs.group(1):
                    c.said['nullable'] = []
            add('index', kind='index', columns=[f'{first}_type', f'{first}_id'],
                name=args[1] if len(args) > 1 else None)
            return None
        if op in _LARAVEL_INDEXES:
            return add('index', kind=_LARAVEL_INDEXES[op], columns=_laravel_names(args[:1]),
                       name=values[1] if len(values) > 1 else None)
        if op == 'foreign':
            return add('foreign', columns=_laravel_names(args[:1]), name=values[1] if len(values) > 1 else None)
        if op in ('dropcolumn', 'removecolumn'):
            add('dropcolumn', names=_laravel_names(args))
        elif op == 'dropconstrainedforeignid':
            add('dropforeign', what=[first])
            add('dropcolumn', names=[first])
        elif op in ('droptimestamps', 'droptimestampstz'):
            add('dropcolumn', names=['created_at', 'updated_at'])
        elif op in ('dropsoftdeletes', 'dropsoftdeletestz'):
            add('dropcolumn', names=[first if isinstance(first, str) else 'deleted_at'])
        elif op == 'dropremembertoken':
            add('dropcolumn', names=['remember_token'])
        elif op == 'dropmorphs' and isinstance(first, str):
            add('dropcolumn', names=[f'{first}_type', f'{first}_id'])
        elif op in ('dropindex', 'dropunique', 'dropfulltext', 'dropspatialindex', 'dropprimary', 'dropforeign'):
            add('dropforeign' if op == 'dropforeign' else 'dropindex', what=first, kind=op[4:])
        elif op in ('renamecolumn', 'renameindex') and len(values) > 1:
            add(op, old=values[0], new=values[1])
        elif op == 'rename':
            add('rename', new=first)
        elif op in ('drop', 'dropifexists'):
            add('drop')
        elif op == 'comment' and isinstance(first, str):
            add('comment', text=first)
        elif op == 'enum' or op == 'set':
            choices = values[1] if len(values) > 1 else None
            return column(op, first, choices=choices)
        elif op in _LARAVEL_COLUMNS_CI:
            if first is None and op in ('uuid', 'ulid', 'ipaddress', 'macaddress'):
                first = {'ipaddress': 'ip_address', 'macaddress': 'mac_address'}.get(op, op)
            return column(op, first, values[1:])
        elif op.startswith('unsigned') and op[8:] in _LARAVEL_COLUMNS_CI:
            return column(op[8:], first, values[1:])
        elif op in ('addcolumn', 'rawcolumn') and len(args) > 1:
            kind, col = (args[1], args[0]) if op == 'rawcolumn' else (args[0], args[1])
            return column('raw', col, sql=kind if isinstance(kind, str) else '')
        elif op not in ('engine', 'charset', 'collation', 'temporary', 'innodb', 'charsets'):
            # a macro of a package; guess nothing about the columns it adds
            self.warn(line, f'$table->{name}() on {bp.table!r} is not known — skipped')
            return _LaravelFluent('none', line)
        return None

    # --- applying a blueprint -----------------------------------------------------------
    def key_of(self, table):
        """The single primary-key column of a table, or None."""
        t = self.tables.get(table)
        pk = t and t['primary_key']
        return next((c for c in t['columns'] if c['name'] == pk), None) if isinstance(pk, str) else None

    def apply(self, bp):
        # in a new table every column exists before the first index
        for op in sorted(bp.ops, key=lambda o: bp.creating and o.op != 'column'):
            if bp.table not in self.tables:
                return
            t = self.tables[bp.table]
            getattr(self, f'do_{op.op}', lambda *a: None)(bp, t, op)

    def do_column(self, bp, t, op):
        data, said = op.data, op.said
        method = data['method']
        like = self.key_of(data['like']) if method == 'like' and data.get('like') else None
        if method == 'raw':
            sql = data['sql'].lower()
            type_ = (_LARAVEL_COLUMNS_CI.get(sql) or (SQL_TYPES.get(sql.split('(')[0].strip(), sql or 'string'),))[0]
        elif method == 'like':
            type_, sql = (like['type'], like.get('sql_type', '')) if like else ('bigint', 'bigint')
        else:
            type_, sql = _LARAVEL_COLUMNS_CI[method.lower()]
        size = data['size']
        if method.lower() in ('string', 'char'):
            sql += f'({size[0] if size else 255})'
        elif method.lower() == 'decimal':
            sql += '({}, {})'.format(*(size + [8, 2][len(size):])[:2])
        auto = data.get('auto') or 'autoincrement' in said
        column = {'name': data['name'], 'type': type_, 'nullable': _laravel_flag(said, 'nullable'), 'primary': False}
        if sql:
            column['sql_type'] = sql
        default = (said.get('default') or [None])[0]
        if isinstance(default, tuple) and default[0] == 'raw':
            default = default[1]
        if isinstance(default, bool):
            default = str(default).lower()
        if isinstance(default, (str, int, float)) and default != '':
            column['default'] = str(default)
        elif 'usecurrent' in said:
            column['default'] = 'CURRENT_TIMESTAMP'
        if auto:
            column['extra'] = 'auto_increment'
        if isinstance(data.get('choices'), list) and all(isinstance(v, (str, int)) for v in data['choices']):
            if method == 'enum' and data['choices']:
                column['values'] = [str(v) for v in data['choices']]
        comment = (said.get('comment') or [None])[0]
        if isinstance(comment, str) and comment:
            column['comment'] = comment
        at = next((i for i, c in enumerate(t['columns']) if c['name'] == column['name']), None)
        if at is not None:
            column['primary'] = t['columns'][at]['primary']
            if 'comment' not in said and t['columns'][at].get('comment'):
                column['comment'] = t['columns'][at]['comment']
            t['columns'][at] = column
        elif said.get('after') and any(c['name'] == said['after'][0] for c in t['columns']):
            at = next(i for i, c in enumerate(t['columns']) if c['name'] == said['after'][0])
            t['columns'].insert(at + 1, column)
        elif 'first' in said:
            t['columns'].insert(0, column)
        else:
            t['columns'].append(column)
        name = data['name']
        if auto or _laravel_flag(said, 'primary'):
            self.set_key(t, [name])
        for kind in ('unique', 'index', 'fulltext'):
            if _laravel_flag(said, kind) and not (kind == 'unique' and t['primary_key'] == name):
                given = (said[kind] or [None])[0]
                self.add_index(bp.table, t, [name], kind, given if isinstance(given, str) else None)
        if 'constrained' in said or 'references' in said or 'on' in said:
            given = said.get('constrained') or []
            target = (said.get('on') or given[:1] or [None])[0]
            ref = (said.get('references') or given[1:2] or [None])[0]
            if target is None and data.get('like'):
                target = data['like']
            if target is None:  # Str::plural(Str::beforeLast('user_id', '_id'))
                target = pluralize(name.rpartition(f'_{ref or "id"}')[0] or name)
            self.add_fk(bp.table, [name], target, [ref] if ref else None,
                        given[2] if len(given) > 2 else None, op.line)

    def do_foreign(self, bp, t, op):
        target = (op.said.get('on') or op.said.get('constrained') or [None])[0]
        refs = _laravel_names(op.said.get('references', [])) or None
        if target is None and 'references' not in op.said:
            return
        target = self.model_table(target) if isinstance(target, tuple) else target
        self.add_fk(bp.table, op.data['columns'], target, refs, op.data['name'], op.line)

    def add_fk(self, table, columns, target, refs, name, line):
        if not isinstance(target, str) or not columns or not all(isinstance(c, str) for c in columns):
            self.warn(line, f'foreign key on {table!r}: its table or columns are only known at run time — skipped')
            return
        name = name if isinstance(name, str) else _laravel_index_name(table, columns, 'foreign')
        self.fks = [f for f in self.fks if (f['table'], f['name']) != (table, name)]
        self.fks.append({'table': table, 'columns': columns, 'target': target, 'refs': refs, 'name': name,
                         'line': line, 'path': self.path})

    def set_key(self, t, columns):
        t['primary_key'] = columns[0] if len(columns) == 1 else list(columns) or None
        for c in t['columns']:
            c['primary'] = c['name'] in columns
            if c['primary']:
                c['nullable'] = False

    def add_index(self, table, t, columns, kind, name):
        name = name if isinstance(name, str) else _laravel_index_name(table, columns, kind)
        t['indexes'] = [i for i in t['indexes'] if i['name'] != name]
        t['indexes'].append({'name': name, 'columns': list(columns), 'unique': kind == 'unique',
                             **({'_special': True} if kind in ('fulltext', 'spatialindex') else {})})

    def do_index(self, bp, t, op):
        columns, kind = op.data['columns'], op.data['kind']
        have = {c['name'] for c in t['columns']}
        if kind == 'rawindex' or not columns or not all(isinstance(c, str) for c in columns):
            return
        if not set(columns) <= have:
            missing = ', '.join(c for c in columns if c not in have)
            self.warn(op.line, f'{kind} on {bp.table!r} names unknown column {missing!r} — skipped')
        elif kind == 'primary':
            self.set_key(t, columns)
        else:
            self.add_index(bp.table, t, columns, kind, op.data['name'])

    def do_dropindex(self, bp, t, op):
        what, kind = op.data['what'], op.data['kind']
        if kind == 'primary':
            self.set_key(t, [])
            return
        if isinstance(what, list):
            what = _laravel_index_name(bp.table, what, kind)
        t['indexes'] = [i for i in t['indexes'] if i['name'] != what]

    def do_dropforeign(self, bp, t, op):
        what = op.data['what']
        self.fks = [f for f in self.fks if f['table'] != bp.table or not (
            f['name'] == what or isinstance(what, list) and (
                f['columns'] == what or f['name'] == _laravel_index_name(bp.table, what, 'foreign')))]

    def do_dropcolumn(self, bp, t, op):
        self.drop_columns(bp.table, op.data['names'])

    def drop_columns(self, table, names):
        t = self.tables.get(table)
        if not t:
            return
        gone = {n for n in names if isinstance(n, str)}
        t['columns'] = [c for c in t['columns'] if c['name'] not in gone]
        kept = []
        for i in t['indexes']:  # an index loses the column, and goes with its last one
            i['columns'] = [c for c in i['columns'] if c not in gone]
            kept += [i] if i['columns'] else []
        t['indexes'] = kept
        self.fks = [f for f in self.fks if f['table'] != table or not gone & set(f['columns'])]
        pk = [t['primary_key']] if isinstance(t['primary_key'], str) else t['primary_key'] or []
        if gone & set(pk):
            self.set_key(t, [c for c in pk if c not in gone])

    def do_renamecolumn(self, bp, t, op):
        old, new = op.data['old'], op.data['new']
        if not isinstance(old, str) or not isinstance(new, str):
            return

        def swap(names):
            return [new if n == old else n for n in names]
        for c in t['columns']:
            c['name'] = new if c['name'] == old else c['name']
        for i in t['indexes']:
            i['columns'] = swap(i['columns'])
        pk = t['primary_key']
        t['primary_key'] = swap([pk])[0] if isinstance(pk, str) else swap(pk) if pk else None
        for f in self.fks:
            if f['table'] == bp.table:
                f['columns'] = swap(f['columns'])
            if f['target'] == bp.table and f['refs']:
                f['refs'] = swap(f['refs'])

    def do_renameindex(self, bp, t, op):
        for i in t['indexes']:
            i['name'] = op.data['new'] if i['name'] == op.data['old'] else i['name']

    def do_rename(self, bp, t, op):
        self.rename(bp.table, op.data['new'])

    def do_drop(self, bp, t, op):
        self.schema('drop', [bp.table], {}, op.line)

    def do_comment(self, bp, t, op):
        t['comment'] = op.data['text']

    # --- foreign keys -------------------------------------------------------------------
    def finish(self):
        """Foreign keys become relations once every table exists."""
        for fk in self.fks:
            t, self.path = self.tables.get(fk['table']), fk['path']
            if t is None:
                continue
            have = {c['name'] for c in t['columns']}
            if fk['target'] not in self.tables:
                self.warn(fk['line'], f'foreign key on {fk["table"]!r} references unknown table '
                                      f'{fk["target"]!r} — skipped')
                continue
            if not set(fk['columns']) <= have:
                self.warn(fk['line'], f'foreign key on {fk["table"]!r} names a column that does not exist — skipped')
                continue
            refs = fk['refs'] or ['']
            entry = {'columns': fk['columns'], 'target': fk['target'],
                     'ref_columns': refs if len(refs) == len(fk['columns']) else [None] * len(fk['columns'])}
            if entry in t.setdefault('_fks', []):
                continue
            t['_fks'].append(entry)
            pk = [t['primary_key']] if isinstance(t['primary_key'], str) else t['primary_key'] or []
            if self.driver == 'mysql' and not any(  # InnoDB indexes every foreign key
                    set(i[:len(fk['columns'])]) == set(fk['columns'])
                    for i in [pk, *(i['columns'] for i in t['indexes'])]):
                t['indexes'].append({'name': fk['name'], 'columns': list(fk['columns']), 'unique': False})
            for col in fk['columns']:
                one = len(fk['columns']) == 1 and (_unique_single_col(t, col) or t['primary_key'] == col)
                t.setdefault('associations', []).append({
                    'type': 'has_one' if one else 'belongs_to', 'name': col[:-3] if col.endswith('_id') else col,
                    'target': fk['target'], 'foreign_key': col, 'schema_fk': True})


def _laravel_flag(said, name):
    return name in said and (said[name] or [True])[0] is not False


# parameters after the first of the calls that are written with named arguments
_LARAVEL_PARAMS = {'constrained': ('table', 'column', 'indexname'), 'foreignidfor': ('model', 'column'),
                   'decimal': ('column', 'total', 'places'), 'string': ('column', 'length'),
                   'enum': ('column', 'allowed'), 'foreign': ('columns', 'name'), 'index': ('columns', 'name'),
                   'unique': ('columns', 'name'), 'primary': ('columns', 'name'),
                   'references': ('columns',), 'on': ('table',), 'nullable': ('value',), 'default': ('value',)}


def _laravel_arguments(call, args, named):
    """All arguments in positional order, None where a named one skips others."""
    order = _LARAVEL_PARAMS.get(call.lower(), ())
    out = list(args)
    for name, value in named.items():
        if name.lower() not in order:
            out += [value] if not order and not out else []
            continue
        at = order.index(name.lower())
        out += [None] * (at + 1 - len(out))
        out[at] = value
    return out


def _laravel_names(args):
    """Column names given as one name, several arguments or an array."""
    out = []
    for a in args:
        out += a if isinstance(a, list) else [a]
    return out


def _laravel_index_name(table, columns, kind):
    return re.sub(r'[-.]', '_', '_'.join([table, *map(str, columns), kind]).lower())


# --- entry points -------------------------------------------------------------------
def laravel_migrations_dir(path):
    """database/migrations for a Laravel project root, its app/Models, or the
    directory itself; None if there is none."""
    path = Path(path)
    tries = [path / 'database' / 'migrations']
    if path.name == 'Models' and path.parent.name == 'app':
        tries.append(path.parent.parent / 'database' / 'migrations')
    if path.name == 'migrations':
        tries.append(path)
    return next((p for p in tries if p.is_dir() and any(p.glob('*.php'))), None)


def _laravel_model_tables(app):
    """{class name: its $table} for the models that set one."""
    out = {}
    for path in _iter_php_files(app / 'app') if app and (app / 'app').is_dir() else ():
        try:
            text = path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        table, cls = _LARAVEL_TABLE_OVERRIDE_RE.search(text), _LARAVEL_CLASS_DEF_RE.search(text)
        if table and cls:
            out[cls.group(2)] = table.group(1)
    return out


def laravel_migrations_provider(path, table_map=None, given=None):
    """ProviderResult (kind='schema') for the migrations of a Laravel app, from
    its root or its migrations directory. A squashed database/schema/*.sql dump
    is the starting point, as it is for `php artisan migrate`."""
    folder = laravel_migrations_dir(path) or Path(path)
    app = folder.parent.parent if folder.parent.name == 'database' else None
    warnings, tables = [], {}

    def warn(file, line, message):
        warnings.append(f'{file.name}:{line}: {message}')

    driver, example = 'mysql', app / '.env.example' if app else None
    if example and example.is_file():
        m = re.search(r'^\s*DB_CONNECTION\s*=\s*(\w+)', example.read_text(encoding='utf-8', errors='replace'), re.M)
        driver = 'pgsql' if m and m.group(1) == 'pgsql' else 'mysql'
    done, dumps = '', sorted((app / 'database' / 'schema').glob('*.sql')) if app else []
    dumps.sort(key=lambda p: not p.name.startswith(driver))
    if dumps:
        done = read_sql_text(dumps[0].read_bytes())
        start, notes = parse_sql_ddl(done)[:2]
        tables = {name: t for name, t in start.items() if name != 'migrations'}
        warnings += [f'{dumps[0].name}:{line}: ' + _SQL_MESSAGES[code].format(*args) for line, code, args in notes]
    reader = _LaravelReader(app, tables, driver, {**_laravel_model_tables(app), **(table_map or {})}, warn)
    for name, t in tables.items():  # later migrations may still drop these
        t.pop('associations', None)
        for fk in t.pop('_fks', []):
            reader.path = dumps[0]
            refs = [c for c in fk['ref_columns'] if c]
            reader.add_fk(name, fk['columns'], fk['target'], refs or None, None, 1)
    for file in sorted(folder.glob('*.php'), key=lambda p: p.name):
        if f"'{file.stem}'" in done or f'\t{file.stem}\t' in done:
            continue  # already part of the dump
        try:
            classes, _ = _PhpParser(_php_tokens(file.read_text(encoding='utf-8', errors='replace'))).file()
        except _PhpError as e:
            warn(file, 1, f'not understood ({e}) — skipped')
            continue
        for cls in classes:
            reader.migration(file, cls)
    reader.finish()
    return make_provider_result('schema', 'laravel.migrations', tables,
                                location=given if given is not None else str(folder), warnings=warnings)
