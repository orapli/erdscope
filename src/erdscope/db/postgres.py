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

def _pg_literal(s):
    return "'" + s.replace("'", "''") + "'"

def _pg_label(home, ns='n', rel='c'):
    """SQL for a table's name in the diagram: bare in the `home` schema,
    `schema.table` anywhere else."""
    return (f"CASE WHEN {ns}.nspname = {_pg_literal(home)} THEN {rel}.relname::text "
            f"ELSE {ns}.nspname || '.' || {rel}.relname END")

def _pg_order(home, ns='n', rel='c'):
    return f"{ns}.nspname <> {_pg_literal(home)}, {ns}.nspname, {rel}.relname"

def postgres_index_sql(schema, scope=None):
    """Index query. `scope` is the SQL condition selecting the tables (default:
    everything in `schema`, whose tables keep their bare names). The 6th column flags a PARTIAL index (`WHERE ...`,
    pg_index.indpred set): mysql_ir keeps it as the private `_partial` marker
    so a conditional unique index never promotes an FK to 1:1."""
    return (
        f"SELECT {_pg_label(schema)}, i.relname, "
        f"CASE WHEN ix.indisunique THEN 0 ELSE 1 END, k.ord, "
        f"COALESCE(a.attname, pg_get_indexdef(ix.indexrelid, k.ord::int, true)), "
        f"CASE WHEN ix.indpred IS NOT NULL THEN 1 ELSE 0 END, "
        f"CASE WHEN am.amname = 'btree' THEN 0 ELSE 1 END "
        f"FROM pg_index ix "
        f"JOIN pg_class c ON c.oid = ix.indrelid "
        f"JOIN pg_class i ON i.oid = ix.indexrelid "
        f"JOIN pg_am am ON am.oid = i.relam "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"CROSS JOIN LATERAL unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ord) "
        f"LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum "
        f"AND k.attnum > 0 "
        f"WHERE {scope or f'n.nspname = {_pg_literal(schema)}'} AND c.relkind IN ('r', 'p') "
        f"AND NOT c.relispartition "
        f"AND k.ord <= COALESCE((to_jsonb(ix) ->> 'indnkeyatts')::int, ix.indnatts) "
        f"ORDER BY {_pg_order(schema)}, i.relname, k.ord")

def _pg_columns_sql(home, scope, kinds="'r', 'p'"):
    """Column query for mysql_ir, over the relations `scope` and `kinds` select."""
    return (
        f"SELECT {_pg_label(home)}, a.attname, "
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
        f"COALESCE(col_description(c.oid, a.attnum), ''), "
        f"(SELECT json_agg(e.enumlabel ORDER BY e.enumsortorder) FROM pg_enum e "
        f"WHERE e.enumtypid IN (a.atttypid, (SELECT typelem FROM pg_type y WHERE y.oid = a.atttypid)))::text "
        f"FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum "
        f"WHERE {scope} AND c.relkind IN ({kinds}) "
        f"AND NOT c.relispartition AND a.attnum > 0 AND NOT a.attisdropped "
        f"ORDER BY {_pg_order(home)}, a.attnum")

def _pg_schemas(url, query):
    """The schemas `?schema=` asks for, first one first: a name, a comma-separated
    list, or `*` for every schema that holds tables (`public` first)."""
    asked = 'public'
    for part in query.split('&'):
        if part.startswith('schema='):
            asked = _url_unquote(part[len('schema='):])
    if asked == '*':
        rows = postgres_query_rows(url,
            "SELECT DISTINCT n.nspname, n.nspname <> 'public' "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r', 'p') AND n.nspname <> 'information_schema' "
            "AND n.nspname NOT LIKE 'pg\\_%' ORDER BY n.nspname <> 'public', n.nspname")
        return [r[0] for r in rows] or ['public']
    schemas = list(dict.fromkeys(s.strip() for s in asked.split(',')))
    for s in schemas:
        if not re.fullmatch(r'\w+', s):
            sys.exit(f'Error: invalid schema name {s!r} in the postgres URL')
    return schemas

def parse_postgres(url):
    """Read the schema from a live PostgreSQL database and build the IR.

    Shapes pg_catalog query results into the exact information_schema row
    layout mysql_ir() consumes, so the (engine-agnostic) IR builder — PK
    detection, unique-index 1:1 promotion, index assembly — is shared, not
    duplicated. Notes vs. MySQL:
    - schema defaults to 'public'; override with ?schema=name, ?schema=a,b or
      ?schema=* in the URL. Tables of the first schema keep their bare name,
      the others are `schema.table`
    - a table outside those schemas that a foreign key points to (Supabase's
      auth.users) is included too, so the relation has somewhere to go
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
    # No password in the URL and none set via PGPASSWORD: prompt (interactive
    # only, same as the MySQL path). An empty answer leaves PGPASSWORD unset
    # so libpq's own ~/.pgpass lookup still applies.
    if u.password is None and not os.environ.get('PGPASSWORD') and sys.stdin.isatty():
        pw = getpass.getpass(
            f"PostgreSQL password for {u.username or 'postgres'}@{u.hostname or '127.0.0.1'}: ")
        if pw:
            os.environ['PGPASSWORD'] = pw
    schemas = _pg_schemas(url, u.query)
    home, listed = schemas[0], ', '.join(_pg_literal(s) for s in schemas)
    label, order = _pg_label(home), _pg_order(home)
    fk_sql = (
        f"SELECT {_pg_label(home, 'n', 'conrel')}, a.attname, "
        f"{_pg_label(home, 'rn', 'confrel')}, con.conname, k.ord, ra.attname, "
        f"CASE WHEN rn.nspname IN ({listed}) THEN '' ELSE confrel.oid::text END "
        f"FROM pg_constraint con "
        f"JOIN pg_class conrel ON conrel.oid = con.conrelid "
        f"JOIN pg_class confrel ON confrel.oid = con.confrelid "
        f"JOIN pg_namespace n ON n.oid = conrel.relnamespace "
        f"JOIN pg_namespace rn ON rn.oid = confrel.relnamespace "
        f"CROSS JOIN LATERAL unnest(con.conkey, con.confkey) "
        f"WITH ORDINALITY AS k(attnum, refattnum, ord) "
        f"JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum "
        f"JOIN pg_attribute ra ON ra.attrelid = con.confrelid AND ra.attnum = k.refattnum "
        f"WHERE con.contype = 'f' AND ##WHICH## "
        f"ORDER BY {_pg_order(home, 'n', 'conrel')}, a.attname")
    fk_rows = postgres_query_rows(url, fk_sql.replace('##WHICH##', f"n.nspname IN ({listed})"))
    outside = {r[6]: r[2] for r in fk_rows if r[6]}
    if outside:
        print(f"Note: also reading {', '.join(sorted(outside.values()))}, which foreign keys in "
              f"schema {', '.join(schemas)} point to", file=sys.stderr)
    scope = f"n.nspname IN ({listed})"
    if outside:
        oids = ', '.join(sorted(outside, key=int))
        scope = f"({scope} OR c.oid IN ({oids}))"
        fk_rows += postgres_query_rows(url, fk_sql.replace('##WHICH##', f"conrel.oid IN ({oids})"))
    base = (f"FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            f"WHERE {scope} AND c.relkind IN ('r', 'p') AND NOT c.relispartition")
    table_rows = postgres_query_rows(url,
        f"SELECT {label}, COALESCE(obj_description(c.oid, 'pg_class'), ''), n.nspname "
        f"{base} ORDER BY {order}")
    if len(schemas) > 1:
        for s in sorted(set(schemas) - {r[2] for r in table_rows}):
            print(f'Warning: schema {s!r} has no tables', file=sys.stderr)
    col_rows = postgres_query_rows(url, _pg_columns_sql(home, scope))
    index_rows = postgres_query_rows(url, postgres_index_sql(home, scope))
    return mysql_ir([r[:2] for r in table_rows], col_rows, [r[:6] for r in fk_rows], index_rows)

def parse_postgres_views(url):
    """Views and materialized views of the chosen schemas, for --views. Those an
    extension brought along are left out."""
    schemas = _pg_schemas(url, urlparse(url).query)
    home, listed = schemas[0], ', '.join(_pg_literal(s) for s in schemas)
    scope = (f"n.nspname IN ({listed}) AND NOT EXISTS (SELECT 1 FROM pg_depend x WHERE x.objid = c.oid "
             f"AND x.classid = 'pg_class'::regclass AND x.deptype = 'e')")
    names = postgres_query_rows(url,
        f"SELECT {_pg_label(home)}, COALESCE(obj_description(c.oid, 'pg_class'), '') "
        f"FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE {scope} AND c.relkind IN ('v', 'm') ORDER BY {_pg_order(home)}")
    if not names:
        return {}
    reads = postgres_query_rows(url,
        f"SELECT DISTINCT {_pg_label(home)}, {_pg_label(home, 'sn', 's')} "
        f"FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"JOIN pg_depend d ON d.objid = r.oid AND d.classid = 'pg_rewrite'::regclass "
        f"AND d.refclassid = 'pg_class'::regclass "
        f"JOIN pg_class s ON s.oid = d.refobjid JOIN pg_namespace sn ON sn.oid = s.relnamespace "
        f"WHERE {scope} AND c.relkind IN ('v', 'm') AND s.oid <> c.oid "
        f"AND s.relkind IN ('r', 'p', 'v', 'm', 'f')")
    return views_ir(names, postgres_query_rows(url, _pg_columns_sql(home, scope, "'v', 'm'")), reads)


@register_adapter
class PostgresAdapter(DBAdapter):
    """PostgreSQL, read from pg_catalog (psycopg/psycopg2, or the psql CLI as a
    dependency-free fallback)."""
    schemes = ('postgres', 'postgresql')
    name = 'postgres'
    label = 'PostgreSQL'

    def fetch(self, url):
        return parse_postgres(url)

    def fetch_views(self, url):
        return parse_postgres_views(url)
