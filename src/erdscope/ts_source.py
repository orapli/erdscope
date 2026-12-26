# ---------------------------------------------------------------------------
# TypeScript reader shared by the Drizzle and TypeORM overlays.
#
# Both ORMs declare a schema in ordinary TypeScript: columns come out of helper
# functions, spread constants and other files. Matching text would miss those, so
# this reads the files properly in two steps, still without running anything:
#
#   * TsParser turns a file into declarations and expression trees. It knows the
#     expression syntax schemas are written in, skips types, and turns anything
#     else into an `other` node instead of failing;
#   * TsProject evaluates an expression as far as the source allows: constants,
#     objects, spreads, template strings, calls to functions of the project, and
#     names from other files. What it cannot know is TS_UNKNOWN. A subclass gives
#     meaning to the ORM's own functions.
# ---------------------------------------------------------------------------
import os
import re
from pathlib import Path


_TS_EXTENSIONS = ('.ts', '.mts', '.cts', '.tsx', '.js', '.mjs', '.cjs')
_TS_SKIP_DIRS = {'node_modules', 'dist', 'build', 'out', 'coverage', 'vendor', 'venv',
                 '__tests__', '__mocks__', 'test', 'tests', 'e2e'}
_TS_SKIP_FILE_RE = re.compile(r'\.(test|spec|d|stories)\.[cm]?[jt]sx?$')
_TS_TOKEN_RE = re.compile(
    r'(?P<ws>\s+|//[^\n]*|/\*.*?(?:\*/|\Z))'
    r'|(?P<str>"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')'
    r'|(?P<num>\d[\w.]*|\.\d\w*)'
    r'|(?P<id>#?[A-Za-z_$\u0080-\uffff][\w$]*)'
    r'|(?P<op>=>|\?\.(?!\d)|\.\.\.|\?\?=?|\|\|=?|&&=?|[=!]==?|\*\*|[+-]{2}|[-+*/%]=|.)', re.S)
_TS_REGEX_RE = re.compile(r'/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[a-z]*')
_TS_ESCAPES = {'n': '\n', 't': '\t', 'r': '\r', '0': '\0', 'b': '\b', 'f': '\f', 'v': '\v'}
_TS_OPEN = {'(': ')', '[': ']', '{': '}'}
_TS_BINARY = {'+', '-', '*', '/', '%', '**', '==', '===', '!=', '!==', '<', '>', '=',
              '&&', '||', '??', '&', '|', '^', 'in', 'instanceof'}
_TS_MODIFIERS = {'public', 'private', 'protected', 'readonly', 'static', 'declare', 'override',
                 'abstract', 'accessor'}


def _ts_unescape(body):
    return re.sub(r'\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)', lambda m: (
        chr(int(re.sub(r'\W', '', m.group(1)[1:]), 16)) if m.group(1)[0] in 'ux' and len(m.group(1)) > 1
        else _TS_ESCAPES.get(m.group(1), '' if m.group(1) == '\n' else m.group(1))), body, flags=re.S)


def _ts_tokens(text, line=1):
    """[(kind, value, line)]; kinds: id, str, num, op, tpl (value = list of text and
    (source, line) pieces), re."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '`':
            parts, buf, start, i = [], [], line, i + 1
            while i < n and text[i] != '`':
                if text[i] == '\\':
                    buf.append(text[i:i + 2])
                    i += 2
                elif text.startswith('${', i):
                    depth, j = 1, i + 2
                    while j < n and depth:
                        if text[j] == '`':  # a nested template
                            j = text.find('`', j + 1)
                            if j < 0:
                                j = n
                                break
                        depth += {'{': 1, '}': -1}.get(text[j], 0)
                        j += 1
                    parts += [_ts_unescape(''.join(buf)), (text[i + 2:j - 1], line)]
                    buf = []
                    line += text.count('\n', i, j)
                    i = j
                else:
                    line += text[i] == '\n'
                    buf.append(text[i])
                    i += 1
            parts.append(_ts_unescape(''.join(buf)))
            out.append(('tpl', parts, start))
            i += 1
            continue
        if c == '/' and text[i + 1:i + 2] not in ('/', '*') and not (
                out and (out[-1][0] in ('str', 'num', 'tpl') or out[-1][1] in (')', ']', '}')
                         or out[-1][0] == 'id' and out[-1][1] not in ('return', 'typeof', 'case'))):
            m = _TS_REGEX_RE.match(text, i)
            if m:
                out.append(('re', m.group(), line))
                i = m.end()
                continue
        m = _TS_TOKEN_RE.match(text, i)
        kind, value = m.lastgroup, m.group()
        if kind == 'str':
            out.append(('str', _ts_unescape(value[1:-1]), line))
        elif kind != 'ws':
            out.append((kind, value, line))
        line += value.count('\n')
        i = m.end()
    return out


class TsParser:
    """Expression nodes are dicts with `k` (kind) and `line`; see _primary/_postfix.
    `block(i, end)` reads the declarations of a file or function body."""

    def __init__(self, text, line=1):
        self.toks = _ts_tokens(text, line)
        self.n = len(self.toks)
        # index of each bracket's partner
        self.match, stack = {}, []
        for i, (kind, value, _) in enumerate(self.toks):
            if kind != 'op':
                continue
            if value in _TS_OPEN:
                stack.append(i)
            elif value in (')', ']', '}'):
                while stack and _TS_OPEN[self.toks[stack[-1]][1]] != value:
                    stack.pop()
                if stack:
                    self.match[stack.pop()] = i

    def op(self, i, *values):
        return i < self.n and self.toks[i][0] == 'op' and self.toks[i][1] in values

    def word(self, i, *values):
        return i < self.n and self.toks[i][0] == 'id' and (not values or self.toks[i][1] in values)

    def line(self, i):
        return self.toks[min(i, self.n - 1)][2] if self.n else 1

    def close(self, i):
        return self.match.get(i, self.n)

    def node(self, i, k, **fields):
        return {'k': k, 'line': self.line(i), **fields}

    # --- types: only ever skipped ------------------------------------------
    def type_args(self, i):
        """Index after a balanced `<...>` starting at i, or None."""
        depth = 0
        while i < self.n:
            if self.op(i, '<'):
                depth += 1
            elif self.op(i, '>'):
                depth -= 1
                if depth == 0:
                    return i + 1
            elif self.op(i, *_TS_OPEN):
                i = self.close(i)
            elif self.op(i, ';', ')', ']', '}', '&&', '||'):
                return None
            i += 1
        return None

    def skip_type(self, i, stop=()):
        """Index after a type annotation. It ends at a stop token, or where a new
        line starts something that cannot continue a type."""
        start = i
        while i < self.n:
            if self.op(i, ',', ';', ')', ']', '}', *stop):
                return i
            if i > start and self.toks[i][2] > self.toks[i - 1][2] \
                    and not self.op(i, '|', '&', '[', '=>', '.', '?', ':') \
                    and not self.op(i - 1, '|', '&', '=>', ':', '<', '.', '?'):
                return i
            if self.op(i, '<'):
                i = self.type_args(i) or i + 1
            elif self.op(i, *_TS_OPEN):
                i = self.close(i) + 1
            else:
                i += 1
        return i

    # --- expressions --------------------------------------------------------
    def expr(self, i):
        """(node, next index). Assignment level: arrow functions, ternaries, binaries."""
        left, i = self.unary(i)
        while i < self.n:
            if self.word(i, 'as', 'satisfies'):
                i = i + 2 if self.word(i + 1, 'const') else self.skip_type(i + 1, ('?', ':', '='))
            elif self.op(i, '?'):
                then, i = self.expr(i + 1)
                other, i = self.expr(i + 1) if self.op(i, ':') else (self.node(i, 'other'), i)
                left = self.node(i, 'cond', test=left, then=then, other=other)
            elif (self.op(i, *_TS_BINARY) or self.word(i, 'in', 'instanceof')):
                op = self.toks[i][1]
                right, j = self.unary(i + 1)
                left, i = self.node(i, 'bin', op=op, left=left, right=right), max(j, i + 1)
            else:
                break
        return left, i

    def unary(self, i):
        if self.op(i, '!', '-', '+', '~', '++', '--') or self.word(i, 'typeof', 'await', 'void', 'delete'):
            value, j = self.unary(i + 1)
            if self.op(i, '-') and value['k'] == 'lit' and isinstance(value['v'], (int, float)):
                return self.node(i, 'lit', v=-value['v']), j
            return (value if self.word(i, 'await') else self.node(i, 'other')), j
        return self.postfix(*self.primary(i))

    def args(self, i):
        """The arguments of a call whose `(` is at i."""
        end, out = self.close(i), []
        i += 1
        while i < end:
            if self.op(i, ','):
                i += 1
                continue
            spread = self.op(i, '...')
            value, j = self.expr(i + spread)
            out.append(self.node(i, 'spread', of=value) if spread else value)
            i = self.to_comma(max(j, i + 1), end)
        return out, end + 1

    def to_comma(self, i, end):
        while i < end and not self.op(i, ','):
            i = self.close(i) + 1 if self.op(i, *_TS_OPEN) else i + 1
        return i

    def postfix(self, left, i):
        while i < self.n:
            if self.op(i, '.', '?.') and self.word(i + 1):
                left, i = self.node(i + 1, 'member', of=left, name=self.toks[i + 1][1]), i + 2
            elif self.op(i, '?.') and self.op(i + 1, '(', '['):
                i += 1
            elif self.op(i, '('):
                args, j = self.args(i)
                left, i = self.node(i, 'call', fn=left, args=args), j
            elif self.op(i, '[') and self.line(i) == self.line(i - 1):
                key, _ = self.expr(i + 1)
                left, i = self.node(i, 'index', of=left, key=key), self.close(i) + 1
            elif self.op(i, '!') and not self.op(i + 1, '=') and self.line(i) == self.line(i - 1):
                i += 1
            elif i < self.n and self.toks[i][0] == 'tpl':
                left, i = self.node(i, 'call', fn=left, args=[self.template(i)], tagged=True), i + 1
            elif self.op(i, '<'):
                j = self.type_args(i)
                if j is None or not (self.op(j, '(') or j < self.n and self.toks[j][0] == 'tpl'):
                    break
                i = j
            else:
                break
        return left, i

    def template(self, i):
        parts = [p if isinstance(p, str) else TsParser(*p).expr(0)[0] for p in self.toks[i][1]]
        return self.node(i, 'tpl', parts=parts)

    def primary(self, i):
        if i >= self.n:
            return self.node(i, 'other'), i
        kind, value, _ = self.toks[i]
        if kind == 'str':
            return self.node(i, 'lit', v=value), i + 1
        if kind == 'num':
            text = value.replace('_', '').rstrip('n')
            try:
                number = int(text, 0)
            except ValueError:
                try:
                    number = float(text)
                except ValueError:
                    return self.node(i, 'other'), i + 1
            return self.node(i, 'lit', v=number), i + 1
        if kind == 'tpl':
            return self.template(i), i + 1
        if kind == 're':
            return self.node(i, 'other'), i + 1
        if kind == 'id':
            if self.op(i + 1, '=>'):
                return self.arrow(i, [('id', value, None)], i + 1)
            if value in ('true', 'false', 'null', 'undefined'):
                return self.node(i, 'lit', v={'true': True, 'false': False}.get(value)), i + 1
            if value == 'async' and (self.op(i + 1, '(') or self.word(i + 1)):
                return self.primary(i + 1)
            if value == 'function':
                j = i + 1 + self.word(i + 1)
                return self.function(j)
            if value == 'class':
                return self.klass(i)
            if value == 'new':
                callee, j = self.primary(i + 1)
                while self.op(j, '.') and self.word(j + 1):
                    callee, j = self.node(j, 'member', of=callee, name=self.toks[j + 1][1]), j + 2
                if self.op(j, '<'):
                    j = self.type_args(j) or j
                args, j = self.args(j) if self.op(j, '(') else ([], j)
                return self.node(i, 'call', fn=callee, args=args, new=True), j
            return self.node(i, 'id', name=value), i + 1
        if value == '(':
            end = self.close(i)
            arrow = end + 1
            if self.op(arrow, ':'):  # (x): Type => ...
                arrow = self.skip_type(arrow + 1, ('=>', '='))
            if self.op(arrow, '=>'):
                return self.arrow(i, self.params(i), arrow)
            inner, _ = self.expr(i + 1)
            return inner, end + 1
        if value == '[':
            items, j = self.args(i)
            return self.node(i, 'arr', items=items), j
        if value == '{':
            return self.object(i)
        if value == '<':  # a generic arrow function, or an old-style cast
            j = self.type_args(i)
            if j:
                return self.primary(j)
        return self.node(i, 'other'), i if value in (')', ']', '}', ',', ';') else i + 1

    def object(self, i):
        end, props = self.close(i), []
        j = i + 1
        while j < end:
            if self.op(j, ','):
                j += 1
                continue
            if self.op(j, '...'):
                value, k = self.expr(j + 1)
                props.append((None, value))
                j = self.to_comma(max(k, j + 1), end)
                continue
            while self.word(j, 'async', 'get', 'set') and not self.op(j + 1, ',', ':', '(', '}') \
                    or self.op(j, '*'):
                j += 1
            kind, name, _ = self.toks[j]
            if self.op(j, '['):
                name, k = self.expr(j + 1)[0], self.close(j) + 1
            else:
                k = j + 1
            if self.op(k, '<'):
                k = self.type_args(k) or k
            if self.op(k, ':'):
                value, k = self.expr(k + 1)
            elif self.op(k, '('):
                value, k = self.function(k)
            else:
                value = self.node(j, 'id', name=name) if kind == 'id' else self.node(j, 'other')
            props.append((name, value))
            j = self.to_comma(max(k, j + 1), end)
        return self.node(i, 'obj', props=props), end + 1

    def params(self, i):
        """The parameters in the parentheses at i: ('id', name, default) or
        ('obj', [(key, local name)], default)."""
        end, out = self.close(i), []
        i += 1
        while i < end:
            if self.op(i, '{'):
                names, j, stop = [], i + 1, self.close(i)
                while j < stop:
                    if self.word(j):
                        local = self.toks[j + 2][1] if self.op(j + 1, ':') and self.word(j + 2) \
                            else self.toks[j][1]
                        names.append((self.toks[j][1], local))
                    j = self.to_comma(j, stop) + 1
                param, i = ['obj', names, None], stop + 1
            else:
                i += self.op(i, '...')
                param, i = ['id', self.toks[i][1], None], i + 1
            i += self.op(i, '?')
            if self.op(i, ':'):
                i = self.skip_type(i + 1, ('=',))
            if self.op(i, '='):
                param[2], i = self.expr(i + 1)
            out.append(tuple(param))
            i = self.to_comma(i, end) + 1
        return out

    def body(self, i):
        """Declarations and returned expression of the `{` block at i."""
        end = self.close(i)
        block = self.block(i + 1, end)
        return block, end + 1

    def arrow(self, start, params, i):
        if self.op(i + 1, '{'):
            block, j = self.body(i + 1)
            return self.node(start, 'fn', params=params, defs=block['defs'], ret=block['ret']), j
        value, j = self.expr(i + 1)
        return self.node(start, 'fn', params=params, defs={}, ret=value), j

    def function(self, i):
        """`(params): Type { body }`, i at the `(` or its type parameters."""
        if self.op(i, '<'):
            i = self.type_args(i) or i
        if not self.op(i, '('):
            return self.node(i, 'other'), i + 1
        params, j = self.params(i), self.close(i) + 1
        if self.op(j, ':'):
            j += 1
            if self.op(j, '{'):  # an object type
                j = self.close(j) + 1
            j = self.skip_type(j, ('{',))
        if not self.op(j, '{'):  # an overload or abstract method
            return self.node(i, 'fn', params=params, defs={}, ret=None), j
        block, k = self.body(j)
        return self.node(i, 'fn', params=params, defs=block['defs'], ret=block['ret']), k

    # --- classes ------------------------------------------------------------
    def decorators(self, i):
        out = []
        while self.op(i, '@'):
            value, i = self.postfix(*self.primary(i + 1))
            out.append(value)
        return out, i

    def klass(self, i, decorators=()):
        """A class whose `class` keyword is at i."""
        start, i = i, i + 1
        name = None
        if self.word(i) and not self.word(i, 'extends', 'implements'):
            name, i = self.toks[i][1], i + 1
        if self.op(i, '<'):
            i = self.type_args(i) or i
        base = None
        if self.word(i, 'extends'):
            base, i = self.postfix(*self.primary(i + 1))
        while i < self.n and not self.op(i, '{'):
            i = self.type_args(i) or i + 1 if self.op(i, '<') else i + 1
        end, members = self.close(i), []
        i += 1
        while i < end:
            decos, i = self.decorators(i)
            while self.word(i) and self.toks[i][1] in _TS_MODIFIERS | {'async', 'get', 'set'} \
                    and not self.op(i + 1, ':', '?', '!', '=', ';', '('):
                i += 1
            if not (i < end and self.toks[i][0] in ('id', 'str')):
                i = self.close(i) + 1 if self.op(i, *_TS_OPEN) else i + 1
                continue
            member = self.node(i, 'field', name=self.toks[i][1], decorators=decos, type=[])
            i += 1
            i += self.op(i, '?', '!')
            if self.op(i, '(', '<'):  # a method
                _, i = self.function(i)
                continue
            if self.op(i, ':'):
                j = self.skip_type(i + 1, ('=',))
                member['type'], i = [t[1] for t in self.toks[i + 1:j] if t[0] != 'tpl'], j
            if self.op(i, '='):
                _, i = self.expr(i + 1)
            if decos:
                members.append(member)
            i += self.op(i, ';')
        return self.node(start, 'class', name=name, base=base, members=members,
                         decorators=list(decorators)), end + 1

    # --- statements ---------------------------------------------------------
    def block(self, i=0, end=None):
        """{'defs': {name: node}, 'ret': node, 'imports': {local: (module, name)},
        'exports': {name: (module or None, name)}, 'stars': [module]}"""
        end = self.n if end is None else end
        out = {'defs': {}, 'ret': None, 'imports': {}, 'exports': {}, 'stars': []}
        pending = []  # decorators waiting for their class
        branches = []  # (condition, value) of each `if (...) return ...`
        while i < end:
            if self.op(i, '@'):
                pending, i = self.decorators(i)
                continue
            if self.word(i, 'import') and not self.op(i + 1, '(', '.'):
                i = self.import_(i + 1, out)
                continue
            if self.word(i, 'export'):
                if self.op(i + 1, '*', '{') or self.word(i + 1, 'type') and self.op(i + 2, '{'):
                    i = self.export(i + 1 + self.word(i + 1, 'type'), out)
                    continue
                if self.word(i + 1, 'default') and not self.word(i + 2, 'class', 'function', 'abstract', 'async'):
                    out['defs']['default'], i = self.expr(i + 2)
                    continue
                i += 1 + self.word(i + 1, 'default')
                continue
            if self.word(i, 'const', 'let', 'var') and self.word(i + 1, 'enum'):
                i += 1
            if self.word(i, 'const', 'let', 'var'):
                i = self.declaration(i + 1, end, out['defs'])
            elif self.word(i, 'enum') and self.word(i + 1) and self.op(i + 2, '{'):
                node = self.enum(i + 2)
                out['defs'][self.toks[i + 1][1]] = node
                i = self.close(i + 2) + 1
            elif self.word(i, 'function') and self.word(i + 1):
                node, j = self.function(i + 2)
                if node['k'] == 'fn' and (node['ret'] or self.toks[i + 1][1] not in out['defs']):
                    out['defs'][self.toks[i + 1][1]] = node
                i = j
            elif self.word(i, 'class') and self.word(i + 1):
                node, i = self.klass(i, pending)
                out['defs'][node['name']] = node
                pending = []
            elif self.word(i, 'if') and self.op(i + 1, '(') and out['ret'] is None:
                test, _ = self.expr(i + 2)
                i = self.close(i + 1) + 1
                if self.op(i, '{'):
                    inner, i = self.body(i)
                    value = inner['ret']
                elif self.word(i, 'return'):
                    value, j = self.expr(i + 1)
                    i = max(j, i + 1)
                else:
                    continue
                if value:
                    branches.append((test, value))
            elif self.word(i, 'else') and self.op(i + 1, '{'):
                inner, i = self.body(i + 1)
                out['ret'] = out['ret'] or inner['ret']
            elif self.word(i, 'return') and out['ret'] is None:
                out['ret'], j = self.expr(i + 1)
                i = max(j, i + 1)
            elif self.word(i, 'interface', 'namespace') or self.word(i, 'type') and self.word(i + 1):
                while i < end and not self.op(i, '{', '=', ';'):
                    i += 1
                i = self.close(i) + 1 if self.op(i, '{') else self.skip_type(i + 1)
            elif self.op(i, *_TS_OPEN):
                i = self.close(i) + 1
            else:
                i += 1
        for test, value in reversed(branches):
            out['ret'] = {'k': 'cond', 'line': test['line'], 'test': test, 'then': value,
                          'other': out['ret'] or {'k': 'other', 'line': test['line']}}
        return out

    def declaration(self, i, end, defs):
        while i < end:
            names = None
            if self.word(i):
                name, i = self.toks[i][1], i + 1
            elif self.op(i, '{'):  # const { a, b: c } = ...
                name, names = None, [p for p in self.params_of_pattern(i)]
                i = self.close(i) + 1
            else:
                return i + 1
            i += self.op(i, '!')
            if self.op(i, ':'):
                i = self.skip_type(i + 1, ('=',))
            if not self.op(i, '='):
                return i
            value, j = self.expr(i + 1)
            i = max(j, i + 1)
            if names is None:
                defs[name] = value
            else:
                for key, local in names:
                    defs[local] = self.node(i, 'member', of=value, name=key)
            if not self.op(i, ','):
                return i
            i += 1
        return i

    def params_of_pattern(self, i):
        j, stop = i + 1, self.close(i)
        while j < stop:
            if self.word(j):
                yield self.toks[j][1], (self.toks[j + 2][1] if self.op(j + 1, ':') and self.word(j + 2)
                                        else self.toks[j][1])
            j = self.to_comma(j, stop) + 1

    def enum(self, i):
        end, props, number = self.close(i), [], 0
        j = i + 1
        while j < end:
            name = self.toks[j][1]
            if self.op(j + 1, '='):
                value, _ = self.expr(j + 2)
                if value['k'] == 'lit' and isinstance(value['v'], int):
                    number = value['v'] + 1
            else:
                value, number = self.node(j, 'lit', v=number), number + 1
            props.append((name, value))
            j = self.to_comma(j, end) + 1
        return self.node(i, 'obj', props=props)

    def names(self, i):
        """`{ a, b as c, type d }` at i -> [(a, a), (b, c), ...]"""
        end, out = self.close(i), []
        i += 1
        while i < end:
            if self.word(i, 'type') and self.word(i + 1) and not self.word(i + 1, 'as'):
                i += 1
            if self.toks[i][0] in ('id', 'str'):
                name = self.toks[i][1]
                out.append((name, self.toks[i + 2][1] if self.word(i + 1, 'as') else name))
            i = self.to_comma(i, end) + 1
        return out

    def import_(self, i, out):
        if i < self.n and self.toks[i][0] == 'str':
            return i + 1
        i += self.word(i, 'type') and not self.word(i + 1, 'from') and not self.op(i + 1, ',')
        found = []
        while i < self.n and not self.word(i, 'from') and not self.op(i, ';'):
            if self.op(i, '{'):
                found += self.names(i)
                i = self.close(i) + 1
            elif self.op(i, '*') and self.word(i + 1, 'as'):
                found.append(('*', self.toks[i + 2][1]))
                i += 3
            else:
                if self.word(i):
                    found.append(('default', self.toks[i][1]))
                i += 1
        if i + 1 < self.n and self.toks[i + 1][0] == 'str':
            for name, local in found:
                out['imports'][local] = (self.toks[i + 1][1], name)
            return i + 2
        return i + 1

    def export(self, i, out):
        if self.op(i, '*'):
            alias = self.toks[i + 2][1] if self.word(i + 1, 'as') else None
            j = i + (3 if alias else 1) + 1
            if j < self.n and self.toks[j][0] == 'str':
                if alias:
                    out['exports'][alias] = (self.toks[j][1], '*')
                else:
                    out['stars'].append(self.toks[j][1])
            return j + 1
        names, j = self.names(i), self.close(i) + 1
        module = None
        if self.word(j, 'from') and j + 1 < self.n and self.toks[j + 1][0] == 'str':
            module, j = self.toks[j + 1][1], j + 2
        for name, exported in names:
            out['exports'][exported] = (module, name)
        return j


class _TsUnknown:
    def __repr__(self):
        return 'TS_UNKNOWN'

    def __bool__(self):
        return False


TS_UNKNOWN = _TsUnknown()


class TsLibrary:
    """Something imported from a package: a function, or the package (name '*')."""

    def __init__(self, module, name):
        self.module, self.name = module, name


class TsNamespace:
    """`import * as x` of a project file."""

    def __init__(self, module):
        self.module = module


class TsFunction:
    def __init__(self, node, scope):
        self.node, self.scope = node, scope


class TsClass:
    def __init__(self, node, scope):
        self.node, self.scope, self.name = node, scope, node['name']


class TsScope:
    """Names visible at one place: a file's or a function call's."""

    def __init__(self, module, defs, parent=None):
        self.module, self.defs, self.parent = module, defs, parent
        self.values, self.active = {}, set()


class TsModule:
    def __init__(self, path, block):
        self.path = path
        self.imports, self.exports, self.stars = block['imports'], block['exports'], block['stars']
        self.scope = TsScope(self, block['defs'])


def ts_files(root):
    """Every TypeScript/JavaScript source file under `root`, sorted, without
    dependencies, build output and tests."""
    if root.is_file():
        return [root]
    out = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _TS_SKIP_DIRS and not d.startswith('.'))
        out += [Path(folder) / f for f in sorted(files)
                if f.endswith(_TS_EXTENSIONS) and not _TS_SKIP_FILE_RE.search(f)]
    return out


def ts_find(root, pattern):
    """Whether a source file under `root` matches (stops at the first)."""
    return any(pattern.search(_ts_read(p)) for p in ts_files(root))


def _ts_read(path):
    try:
        return path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''


class TsProject:
    """The files of a project and the evaluator. Subclasses define `library`
    (a regex of the ORM's package names), `call_library` and `member_of`."""
    library = re.compile(r'(?!)')

    def __init__(self, root, wanted):
        """`wanted`: a regex; files that match are read up front, others only when
        an import leads there."""
        self.root = root
        self.paths = ts_files(root)
        self.modules, self.depth = {}, 0
        self.sources = {p: _ts_read(p) for p in self.paths}
        self.main = [self.module(p) for p in self.paths if wanted.search(self.sources[p])]

    def module(self, path):
        if path not in self.modules:
            text = self.sources.get(path)
            block = TsParser(_ts_read(path) if text is None else text).block()
            self.modules[path] = TsModule(path, block)
        return self.modules[path]

    # --- names --------------------------------------------------------------
    def find_module(self, spec, importer):
        """The project file an import path means, or None."""
        if spec.startswith('.'):
            base = Path(os.path.normpath(importer.path.parent / spec))
            stem = re.sub(r'\.[cm]?jsx?$', '', base.name)
            for candidate in ([base] if base.suffix in _TS_EXTENSIONS else []) + [
                    base.with_name(name + ext) for name in dict.fromkeys((base.name, stem))
                    for ext in _TS_EXTENSIONS] + [base / ('index' + ext) for ext in _TS_EXTENSIONS]:
                if candidate in self.sources or candidate.is_file():
                    return self.module(candidate)
            return None
        # an alias (`@/db/schema`, `src/db/schema`): the file whose path ends the same way
        tail = spec.split('/', 1)[-1] if spec[0] in '@~#' else spec
        tail = re.sub(r'\.[cm]?[jt]sx?$', '', tail)
        for ending in (f'/{tail}', f'/{tail}/index'):
            hits = [p for p in self.paths if p.with_suffix('').as_posix().endswith(ending)]
            if hits:
                return self.module(min(hits, key=lambda p: (len(p.parts), p)))
        return None

    def imported(self, spec, name, importer, seen=()):
        if self.library.match(spec):
            return TsLibrary(spec, name)
        module = self.find_module(spec, importer)
        if module is None:
            # another package of the same repository, perhaps: accept a name that
            # only one file defines
            hits = [m for m in self.main if name in m.scope.defs]
            return self.lookup(hits[0].scope, name) if len(hits) == 1 else TsLibrary(spec, name)
        return TsNamespace(module) if name == '*' else self.exported(module, name, seen)

    def exported(self, module, name, seen=()):
        if module in seen:
            return TS_UNKNOWN
        seen = (*seen, module)
        if name in module.exports:
            source, original = module.exports[name]
            return (self.lookup(module.scope, original) if source is None
                    else self.imported(source, original, module, seen))
        if name in module.scope.defs:
            return self.lookup(module.scope, name)
        for source in module.stars:
            value = self.imported(source, name, module, seen)
            if value is not TS_UNKNOWN and not isinstance(value, TsLibrary):
                return value
        return TS_UNKNOWN

    def lookup(self, scope, name):
        while scope:
            if name in scope.values:
                return scope.values[name]
            if name in scope.defs:
                if name in scope.active:
                    return TS_UNKNOWN  # defined in terms of itself
                scope.active.add(name)
                try:
                    scope.values[name] = self.define(scope, name, scope.defs[name])
                finally:
                    scope.active.discard(name)
                return scope.values[name]
            if scope.parent is None and name in scope.module.imports:
                spec, original = scope.module.imports[name]
                scope.values[name] = self.imported(spec, original, scope.module)
                return scope.values[name]
            scope = scope.parent
        return TS_UNKNOWN

    def define(self, scope, name, node):
        return self.value(node, scope)

    # --- expressions --------------------------------------------------------
    def value(self, node, scope):
        if node is None or self.depth > 60:
            return TS_UNKNOWN
        self.depth += 1
        try:
            return self._value(node, scope)
        finally:
            self.depth -= 1

    def _value(self, node, scope):
        kind = node['k']
        if kind == 'lit':
            return node['v']
        if kind == 'id':
            return self.lookup(scope, node['name'])
        if kind == 'tpl':
            parts = [p if isinstance(p, str) else self.value(p, scope) for p in node['parts']]
            if any(not isinstance(p, (str, int, float)) for p in parts):
                return TS_UNKNOWN
            return ''.join(map(str, parts))
        if kind == 'obj':
            out = {}
            for key, value in node['props']:
                if key is None:
                    spread = self.value(value, scope)
                    if isinstance(spread, dict):
                        out.update(spread)
                    elif spread is TS_UNKNOWN or isinstance(spread, TsLibrary):
                        self.lost_spread(value, scope)
                    continue
                if isinstance(key, dict):
                    key = self.value(key, scope)
                if isinstance(key, (str, int)):
                    out[str(key)] = self.value(value, scope)
            return out
        if kind == 'arr':
            out = []
            for item in node['items']:
                value = self.value(item['of'] if item['k'] == 'spread' else item, scope)
                if item['k'] == 'spread':
                    out += value if isinstance(value, list) else []
                else:
                    out.append(value)
            return out
        if kind == 'fn':
            return TsFunction(node, scope)
        if kind == 'class':
            return TsClass(node, scope)
        if kind == 'member':
            return self.member(self.value(node['of'], scope), node['name'])
        if kind == 'index':
            return self.member(self.value(node['of'], scope), self.value(node['key'], scope))
        if kind == 'cond':
            test = self.value(node['test'], scope)
            if test is not TS_UNKNOWN:
                return self.value(node['then' if test else 'other'], scope)
            then, other = (self.value(node[k], scope) for k in ('then', 'other'))
            return then if other in (TS_UNKNOWN, None) else other
        if kind == 'bin':
            left, right = self.value(node['left'], scope), self.value(node['right'], scope)
            if node['op'] == '+' and isinstance(left, str) and isinstance(right, (str, int)):
                return left + str(right)
            if node['op'] in ('??', '||'):
                return right if left in (TS_UNKNOWN, None) else left
            if TS_UNKNOWN in (left, right):
                return TS_UNKNOWN
            if node['op'] == '&&':
                return right if left else left
            if node['op'] in ('===', '==', '!==', '!='):
                return (left == right) == (node['op'][0] == '=')
            return TS_UNKNOWN
        if kind == 'call':
            return self.call(node, scope)
        return TS_UNKNOWN

    def lost_spread(self, node, scope):
        """Called when a `...spread` in an object can't be read."""

    def member(self, value, name):
        if isinstance(value, dict):
            return value.get(name, TS_UNKNOWN) if isinstance(name, (str, int)) else TS_UNKNOWN
        if isinstance(value, TsNamespace):
            return self.exported(value.module, name)
        if isinstance(value, TsLibrary) and value.name == '*':
            return TsLibrary(value.module, name)
        return self.member_of(value, name)

    def member_of(self, value, name):
        return TS_UNKNOWN

    def call(self, node, scope):
        args = []
        for a in node['args']:
            if a['k'] == 'spread':
                more = self.value(a['of'], scope)
                args += more if isinstance(more, list) else []
            else:
                args.append(self.value(a, scope))
        callee = node['fn']
        if callee['k'] == 'member' and callee['of'].get('name') == 'Object' and args \
                and isinstance(args[0], dict):
            values = {'keys': list(args[0]), 'values': list(args[0].values()), 'freeze': args[0]}
            return values.get(callee['name'], TS_UNKNOWN)
        fn = self.value(callee, scope)
        if isinstance(fn, TsFunction):
            return self.apply(fn, args)
        return self.call_library(fn, args, node, scope)

    def call_library(self, fn, args, node, scope):
        return TS_UNKNOWN

    def apply(self, fn, args):
        """The result of calling a function of the project."""
        scope = TsScope(fn.scope.module, fn.node['defs'], fn.scope)
        for i, (kind, names, default) in enumerate(fn.node['params']):
            value = args[i] if i < len(args) else TS_UNKNOWN
            if value is TS_UNKNOWN and default is not None:
                value = self.value(default, fn.scope)
            if kind == 'id':
                scope.values[names] = value
            else:
                for key, local in names:
                    scope.values[local] = self.member(value, key)
        return self.value(fn.node['ret'], scope)
