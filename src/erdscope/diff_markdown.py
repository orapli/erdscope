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
    for key in ('default', 'extra', 'values', 'comment'):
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


