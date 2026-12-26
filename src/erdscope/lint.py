# ---------------------------------------------------------------------------
# --lint — schema review findings on the final merged IR.
#
# A finding must be worth reading, so each rule only looks at tables whose
# source can actually answer it: application code rarely states every index or
# the exact column type, so the index and type rules need a table read from a
# database or another complete source (`physical` below). Pure: never mutates tables.
# ---------------------------------------------------------------------------

LINT_RULES = {  # rule -> severity; only warnings make --lint-fail exit 1
    'missing-primary-key': 'warning',
    'fk-without-index': 'warning',
    'fk-type-mismatch': 'warning',
    'redundant-index': 'info',
    'possible-foreign-key': 'info',
    'float-for-money': 'info',
    'inconsistent-naming': 'info',
    'isolated-table': 'info',
}

# providers besides databases that state every index and column type
LINT_COMPLETE = ('rails.schema', 'laravel.migrations', 'sql', 'drizzle')


def lint_scope(layers):
    """What the source layers can tell the rules:
    `physical` {table: provider} — read from a database (which wins, as its column
    types do in the merge), or stated in full by a LINT_COMPLETE one;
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
            if kind == 'db' or (provider in LINT_COMPLETE and tname not in physical):
                physical[tname] = provider
            for fk in t.get('_fks', []):
                if fk not in fks.setdefault(tname, []):
                    fks[tname].append(fk)
            if t.get('_implicit_pk'):
                vague_pk.add(tname)
            other_key.update((tname, c) for c in t.get('_other_key_fks', []))
    keyed = {t for t, ks in kinds.items()
             if ks & {'db', 'schema', 'sketch'} or ks == {'config'}
             or physical.get(t) in LINT_COMPLETE}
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


_LINT_MONEY = {'price', 'amount', 'cost', 'fee', 'balance', 'salary', 'payment', 'tax', 'subtotal', 'refund'}


def _lint_redundant(t):
    """(index, what already serves its queries) for each index that another one,
    or the primary key, starts with. Only plain indexes are compared: a partial,
    full-text or expression index answers other queries."""
    names = {c['name'] for c in t.get('columns', [])}
    plain = [ix for ix in t.get('indexes', []) if ix.get('name') and not ix.get('_special')
             and not ix.get('_partial') and set(ix['columns']) <= names]
    pk = _lint_pk_columns(t)
    for i, ix in enumerate(plain):
        cols = ix['columns']
        if ix.get('unique') or ix['name'].upper() == 'PRIMARY':
            same = next((o for o in plain[:i] if o.get('unique') and o['columns'] == cols
                         and o['name'].upper() != 'PRIMARY'), None)
            if same and cols != pk:
                yield ix, same
            continue
        # a composite key's column order isn't always known; its first column alone is not claimed
        if cols == pk:
            yield ix, None
            continue
        for j, other in enumerate(plain):
            longer = len(other['columns']) > len(cols) and other['columns'][:len(cols)] == cols
            if other is not ix and (longer or other['columns'] == cols and (other.get('unique') or j < i)):
                yield ix, other
                break


def _lint_naming(tables):
    """(table, columns, usual style) where a few names break the schema's style.
    One-word lower-case names fit any style and don't count."""
    def style(name):
        if re.fullmatch(r'[a-z][a-z0-9]*(_[a-z0-9]+)+', name):
            return 'snake_case'
        if re.fullmatch(r'[a-z][a-z0-9]*([A-Z][a-z0-9]*)+', name):
            return 'camelCase'
        if re.fullmatch(r'([A-Z][a-z0-9]+){2,}', name):
            return 'PascalCase'
        return None
    styles = {(tname, c['name']): style(c['name']) for tname, t in tables.items() for c in t.get('columns', [])}
    counts = {}
    for s in filter(None, styles.values()):
        counts[s] = counts.get(s, 0) + 1
    usual = max(sorted(counts), key=counts.get, default=None)
    if usual is None or counts[usual] < 0.8 * sum(counts.values()) or len(counts) < 2:
        return
    for tname, t in tables.items():
        odd = [c['name'] for c in t.get('columns', []) if styles[tname, c['name']] not in (None, usual)]
        if odd:
            yield tname, odd, usual


def lint_tables(tables, scope):
    """Findings as [{rule, severity, table, column?, message}], sorted."""
    tables = {n: t for n, t in tables.items() if not t.get('view')}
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

    # what --infer-fk would draw: a column named like a key that nothing declares
    guessed = {n: {**t, 'associations': [a for a in t.get('associations', [])
                                         if _assoc_provenance(a) != 'inferred']} for n, t in tables.items()}
    infer_fk_associations(guessed)
    for tname, t in guessed.items():
        types = {c['name']: c.get('type') for c in t.get('columns', [])}
        declared = {c for fk in scope.get('fks', {}).get(tname, []) for c in fk['columns']} | {
            a.get('foreign_key') for a in t['associations'] if a.get('provenance') != 'inferred'}
        for a in t['associations']:
            target, name = a.get('target'), a.get('foreign_key')
            if a.get('provenance') != 'inferred' or tname not in physical or target not in physical \
                    or name in declared:
                continue
            pk = _lint_pk_columns(tables[target])
            ref = next((c.get('type') for c in tables[target]['columns'] if [c['name']] == pk), None)
            if ref and types[name] and _lint_type_family(ref, 'sqlite') == _lint_type_family(types[name], 'sqlite'):
                add('possible-foreign-key', tname, f'{name} looks like a key to {target}, but nothing '
                    'declares that relation', name)
    for tname, names, usual in _lint_naming(tables):
        shown = ', '.join(names[:5]) + (f' and {len(names) - 5} more' if len(names) > 5 else '')
        add('inconsistent-naming', tname, f'{shown}: other columns use {usual}')

    for tname, t in tables.items():
        if tname in keyed and t.get('columns') and not _lint_has_key(t):
            add('missing-primary-key', tname, 'no primary key')
        if tname not in linked and len(tables) > 1:
            add('isolated-table', tname, 'no relation to any other table')
        if tname not in physical:
            continue
        for ix, other in _lint_redundant(t):
            cols = ', '.join(ix['columns'])
            if other is None:
                add('redundant-index', tname, f'{ix["name"]} ({cols}): the primary key covers it')
            elif ix.get('unique'):
                add('redundant-index', tname, f'{ix["name"]} ({cols}): {other["name"]} is the same index')
            else:
                add('redundant-index', tname, f'{ix["name"]} ({cols}): {other["name"]} '
                    f'({", ".join(other["columns"])}) covers it')
        for c in t.get('columns', []):
            if c.get('type') == 'float' and _LINT_MONEY & set(to_snake(c['name']).split('_')):
                add('float-for-money', tname, f'{c["name"]} is {c["type"]}, which rounds amounts; '
                    'decimal is exact', c['name'])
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
                      'need a database, db/schema.rb, Laravel migrations, a .sql file or Drizzle as the source']
    return '\n'.join(lines) + '\n'


def render_lint_json(findings, unchecked=0):
    return json.dumps({'findings': findings, 'unchecked_tables': unchecked},
                      indent=2, sort_keys=True, ensure_ascii=False) + '\n'
