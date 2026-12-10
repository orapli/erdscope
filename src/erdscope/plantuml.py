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
