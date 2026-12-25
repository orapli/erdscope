# ---------------------------------------------------------------------------
# --lint — schema review findings on the final merged IR.
#
# A finding must be worth reading, so each rule only looks at tables whose
# source can actually answer it: application code rarely states every index or
# the exact column type, so the index and type rules need a table read from a
# database or db/schema.rb (`LintScope.physical`). Pure: never mutates tables.
# ---------------------------------------------------------------------------

LINT_RULES = {  # rule -> severity; only warnings make --lint-fail exit 1
    'missing-primary-key': 'warning',
    'fk-without-index': 'warning',
    'fk-type-mismatch': 'warning',
    'isolated-table': 'info',
}


def lint_scope(layers):
    """Which tables each rule may judge, from the provider layers:
    `physical` {table: provider} — read from a database or db/schema.rb;
    `keyed` {table} — its source states primary keys (everything except a table
    known only from application code)."""
    physical, kinds = {}, {}
    for layer in layers:
        kind, provider = layer['source']['kind'], layer['source']['provider']
        for tname in layer['tables']:
            kinds.setdefault(tname, set()).add(kind)
            if kind == 'db' or provider == 'rails.schema':
                physical[tname] = provider
    keyed = {t for t, ks in kinds.items()
             if ks & {'db', 'schema', 'sketch'} or ks == {'config'}}
    return {'physical': physical, 'keyed': keyed}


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


def lint_tables(tables, scope):
    """Findings as [{rule, severity, table, column?, message}], sorted."""
    physical, keyed = scope['physical'], scope['keyed']
    found = {}

    def add(rule, table, message, column=None):
        item = {'rule': rule, 'severity': LINT_RULES[rule], 'table': table, 'message': message}
        if column:
            item['column'] = column
        found.setdefault((table, rule, column or '', message), item)

    linked = set()
    for tname, t in tables.items():
        for a in t.get('associations', []):
            if a.get('polymorphic'):
                linked.add(tname)
            elif a.get('target') in tables and a['target'] != tname:
                linked.update((tname, a['target']))

    for tname, t in tables.items():
        if tname in keyed and t.get('columns') and not _lint_has_key(t):
            add('missing-primary-key', tname, 'no primary key')
        if tname not in linked and len(tables) > 1:
            add('isolated-table', tname, 'no relation to any other table')
        if tname not in physical:
            continue
        pk = _lint_pk_columns(t)
        for a, col in _lint_owned_fks(t):
            name = col['name']
            # a polymorphic id is normally indexed as (type, id)
            covered = pk[:1] == [name] or any(
                name in ix['columns'] if a.get('polymorphic') else ix['columns'][:1] == [name]
                for ix in t.get('indexes', []))
            if not covered:
                to = '' if a.get('polymorphic') else f' (references {a["target"]})'
                add('fk-without-index', tname, f'{name}{to} is not the first column of any index'
                    if not a.get('polymorphic') else f'{name} (polymorphic) is not in any index', name)
            target = tables.get(a.get('target'))
            if a.get('polymorphic') or target is None or a['target'] not in physical:
                continue
            target_pk = _lint_pk_columns(target)
            ref = next((c for c in target.get('columns', []) if [c['name']] == target_pk), None)
            if ref is None:
                continue
            ours, theirs = col.get('type'), ref.get('type')
            if ours and theirs and (_lint_type_family(ours, physical[tname])
                                    != _lint_type_family(theirs, physical[a['target']])):
                # A FK constraint may reference another unique column, whose
                # type we don't know; the database already enforces that match.
                if _assoc_provenance(a) == 'db_fk' and physical[tname] != 'sqlite':
                    continue
                add('fk-type-mismatch', tname,
                    f'{name} is {ours}, but {a["target"]}.{ref["name"]} is {theirs}', name)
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
                      'need a database or db/schema.rb as the source']
    return '\n'.join(lines) + '\n'


def render_lint_json(findings, unchecked=0):
    return json.dumps({'findings': findings, 'unchecked_tables': unchecked},
                      indent=2, sort_keys=True, ensure_ascii=False) + '\n'
