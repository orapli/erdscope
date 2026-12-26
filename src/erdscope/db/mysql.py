# ---------------------------------------------------------------------------
# MySQL adapter (information_schema via PyMySQL or the mysql CLI)
# ---------------------------------------------------------------------------
def mysql_query_rows(url, sql):
    """Run a query and return rows as tuples of strings ('' for NULL).
    Prefers PyMySQL when installed; otherwise shells out to the mysql CLI,
    so the tool itself stays dependency-free."""
    u = urlparse(url)
    host, port, db = u.hostname or '127.0.0.1', u.port or 3306, _url_unquote(u.path.lstrip('/'))
    user, upass = _url_unquote(u.username), _url_unquote(u.password)
    try:
        import pymysql
    except ImportError:
        pymysql = None
    if pymysql:
        try:
            conn = pymysql.connect(host=host, port=port, user=user,
                                   password=upass or os.environ.get('MYSQL_PWD', ''),
                                   database=db, charset='utf8mb4')
        except pymysql.err.MySQLError as e:
            # wrong host/password/db is the single most common daily failure
            # here — a raw pymysql traceback is far less useful than the
            # clean one-liner the mysql-CLI path below already gives
            sys.exit(f'Error: could not connect to MySQL at {host}:{port}: {e}')
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                return [tuple('' if v is None else str(v) for v in r)
                        for r in cur.fetchall()]
        except pymysql.err.MySQLError as e:
            sys.exit(f'Error: mysql query failed: {e}')
        finally:
            conn.close()
    # No --raw: table/column comments are free-text and commonly contain
    # tabs or newlines, which --raw's disabled escaping would otherwise
    # leave as literal bytes in the tab-separated stream — corrupting the
    # field count on split('\t') and splitting records early on splitlines().
    # Without --raw, mysql escapes \0 \b \n \r \t \\ and represents NULL as
    # the literal two-char marker \N, all unescaped below.
    cmd = ['mysql', '--batch', '--skip-column-names',
           '--default-character-set=utf8mb4', '-h', host, '-P', str(port)]
    if user:
        cmd += ['-u', user]
    cmd += [db, '-e', sql]
    env = dict(os.environ)
    if upass:
        env['MYSQL_PWD'] = upass  # keep the password off the argv
    try:
        r = subprocess.run(cmd, capture_output=True, env=env)
    except FileNotFoundError:
        sys.exit('Error: neither PyMySQL nor the mysql CLI is available '
                 '(pip install pymysql, or install a MySQL client)')
    if r.returncode != 0:
        sys.exit(f'Error: mysql query failed: '
                 f"{r.stderr.decode('utf-8', errors='replace').strip()}")
    return [tuple(_unescape_mysql_field(v) for v in line.split('\t'))
            for line in _cli_lines(r.stdout)]

def parse_mysql(url):
    db = _url_unquote(urlparse(url).path.lstrip('/'))
    if not re.fullmatch(r'\w+', db or ''):
        sys.exit('Error: the mysql URL must include a database name, '
                 'e.g. mysql://readonly@127.0.0.1:3307/myapp_production')
    u = urlparse(url)
    # No password in the URL (which would land in shell history) and none
    # set via MYSQL_PWD: prompt for it instead of silently trying blank auth.
    # Skipped when not interactive (e.g. under a test harness or CI) so the
    # process never blocks waiting on stdin.
    if u.password is None and not os.environ.get('MYSQL_PWD') and sys.stdin.isatty():
        os.environ['MYSQL_PWD'] = getpass.getpass(
            f"MySQL password for {u.username or 'root'}@{u.hostname or '127.0.0.1'}: ")
    table_rows = mysql_query_rows(url,
        f"SELECT TABLE_NAME, TABLE_COMMENT FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA='{db}' AND TABLE_TYPE='BASE TABLE'")
    col_rows = mysql_query_rows(url,
        f"SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, IS_NULLABLE, "
        f"COLUMN_KEY, COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT "
        f"FROM information_schema.COLUMNS WHERE TABLE_SCHEMA='{db}' "
        f"ORDER BY TABLE_NAME, ORDINAL_POSITION")
    fk_rows = mysql_query_rows(url,
        f"SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, "
        f"CONSTRAINT_NAME, ORDINAL_POSITION, REFERENCED_COLUMN_NAME, "
        f"REFERENCED_TABLE_SCHEMA "
        f"FROM information_schema.KEY_COLUMN_USAGE "
        f"WHERE TABLE_SCHEMA='{db}' AND REFERENCED_TABLE_NAME IS NOT NULL")
    # a table of the same name here is not the one such a key points to
    outside = [r for r in fk_rows if r[6].lower() != db.lower()]
    fk_rows = [r[:6] for r in fk_rows if r not in outside]
    for r in outside:
        print(f'Warning: {r[0]}.{r[1]} references {r[6]}.{r[2]}, a table in another database — '
              'relation skipped', file=sys.stderr)
    index_rows = mysql_query_rows(url,
        f"SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME, 0, "
        f"CASE WHEN INDEX_TYPE IN ('BTREE', 'HASH') AND SUB_PART IS NULL THEN 0 ELSE 1 END "
        f"FROM information_schema.STATISTICS WHERE TABLE_SCHEMA='{db}' "
        f"ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX")
    return mysql_ir(table_rows, col_rows, fk_rows, index_rows)

def parse_mysql_views(url):
    """Views for --views. What a view reads comes from its definition, which
    MySQL shows only to accounts with the SHOW VIEW privilege."""
    db = _url_unquote(urlparse(url).path.lstrip('/'))  # checked by parse_mysql
    views = mysql_query_rows(url,
        f"SELECT TABLE_NAME, VIEW_DEFINITION FROM information_schema.VIEWS WHERE TABLE_SCHEMA='{db}'")
    if not views:
        return {}
    col_rows = mysql_query_rows(url,
        f"SELECT c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE, c.COLUMN_TYPE, c.IS_NULLABLE, "
        f"'', c.COLUMN_DEFAULT, '', c.COLUMN_COMMENT "
        f"FROM information_schema.COLUMNS c JOIN information_schema.VIEWS v "
        f"ON v.TABLE_SCHEMA = c.TABLE_SCHEMA AND v.TABLE_NAME = c.TABLE_NAME "
        f"WHERE c.TABLE_SCHEMA='{db}' ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION")
    # the stored definition always names tables as `db`.`table`
    named = re.compile(rf'(?<!\.)`{re.escape(db)}`\.`((?:[^`]|``)+)`(?!\.)', re.I)
    reads = [(name, table.replace('``', '`')) for name, sql in views for table in named.findall(sql)]
    return views_ir([(name, '') for name, _ in views], col_rows, reads)


@register_adapter
class MySQLAdapter(DBAdapter):
    """MySQL / MariaDB, read from information_schema (PyMySQL, or the mysql CLI
    as a dependency-free fallback)."""
    schemes = ('mysql', 'mariadb')
    name = 'mysql'
    label = 'MySQL'

    def fetch(self, url):
        return parse_mysql(url)

    def fetch_views(self, url):
        return parse_mysql_views(url)
