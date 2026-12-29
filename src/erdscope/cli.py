def _is_sqlite_file(arg):
    """`erdscope app.db`: a plain path, told apart by the file's own header."""
    if '://' in arg or '?' in arg or '#' in arg:
        return False
    try:
        with open(arg, 'rb') as f:
            return f.read(16) == b'SQLite format 3\x00'
    except OSError:
        return False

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
                        '?schema=name, default public; a,b for several, * for all), '
                        'sqlite:///path/to/app.db, or just app.db. A '
                        'read-only account is enough. Leave the password out of the URL: '
                        'it is read from MYSQL_PWD/PGPASSWORD, ~/.my.cnf/~/.pgpass, or a '
                        'prompt. Optional when --models or --config provides the schema')
    # SUPPRESS on every config-mirrorable flag so we can tell "explicitly
    # passed on the CLI" (attribute present) from "left to the config file /
    # built-in default" (attribute absent) — see the merge loop below.

    g = p.add_argument_group('Input', 'where the schema comes from; combine as many as you like')
    g.add_argument('--models', metavar='PATH', action='append', default=argparse.SUPPRESS,
                   help='Merge association semantics parsed from application code '
                        '(Rails project/app/models dir, schema.prisma, a Drizzle or TypeORM '
                        'project, a Django project, '
                        'a SQLAlchemy models dir, or a Laravel project). '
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
    g.add_argument('--views', action='store_true', default=argparse.SUPPRESS,
                   help='Also draw the views of the database, linked to the tables they read')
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
                        'built-ins. Repeatable; also settable as config `adapters`. '
                        f'Guide with examples: {PLUGIN_GUIDE}')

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
                        'keys whose type differs from the referenced key, redundant indexes, '
                        'undeclared relations, isolated tables and more. '
                        'Affected tables are marked in the HTML. Index and type checks '
                        'need a source that states them, such as a database or a .sql file')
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
    if args.database and _is_sqlite_file(args.database):
        args.database = 'sqlite:///' + args.database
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
                     f'Another database needs a plugin ({PLUGIN_GUIDE}). Or run with no database at '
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
                 '--models pointing at application code (Rails, Prisma, Drizzle, Django, ...); a config `sources` '
                 'entry; or a config file with a `tables:` section.')

    # ── collect provider layers, low→high spec priority, then merge (§3) ──
    layers = []
    db_result = None
    if url:  # only build/connect the DB layer when a url is present (no
             # connection and no password prompt otherwise — §10)
        db_result = db_provider(url, views=getattr(args, 'views', False))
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
    layers += run_input_specs(specs, args.table_map, migrations=not url)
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
        if 'reads' in t:  # only what is in the diagram can be linked
            t['reads'] = [name for name in t['reads'] if name in out]
        for ix in t.get('indexes', []):
            ix.pop('_partial', None)  # internal markers, never output
            ix.pop('_special', None)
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
    (docs/demo.html, examples/showcase/output/**) or re-parsed by a regex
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
