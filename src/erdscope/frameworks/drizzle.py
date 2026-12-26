# ---------------------------------------------------------------------------
# Drizzle ORM schema reader (pgTable / mysqlTable / sqliteTable declarations,
# relations() and defineRelations()), on top of ts_source.py. Static: nothing is
# imported or run.
# ---------------------------------------------------------------------------
_DRIZZLE_LIB_RE = re.compile(r'drizzle-orm(?:/|$)')
_DRIZZLE_IMPORT_RE = re.compile(r'''from\s+['"]drizzle-orm(?:/[\w-]+)?['"]|require\(['"]drizzle-orm''')
_DRIZZLE_CORE_RE = re.compile(r'''from\s+['"]drizzle-orm/[\w-]+-core['"]|require\(['"]drizzle-orm/[\w-]+-core''')
_DRIZZLE_TABLE_RE = re.compile(r'([a-z]+)Table(Creator)?$')
_DRIZZLE_SCHEMA_RE = re.compile(r'[a-z]+Schema$')
_DRIZZLE_ENUM_RE = re.compile(r'[a-z]+Enum$')
_DRIZZLE_SNAKE_CASE_RE = re.compile(r'''casing\s*:\s*['"]snake_case['"]''')

# builder -> (type in the diagram, SQL type); others keep their own name
_DRIZZLE_TYPES = {
    'text': ('text', 'text'), 'varchar': ('string', 'varchar'), 'char': ('string', 'char'),
    'tinytext': ('text', 'tinytext'), 'mediumtext': ('text', 'mediumtext'),
    'longtext': ('text', 'longtext'), 'integer': ('integer', 'integer'), 'int': ('integer', 'int'),
    'smallint': ('integer', 'smallint'), 'tinyint': ('integer', 'tinyint'),
    'mediumint': ('integer', 'mediumint'), 'serial': ('integer', 'serial'),
    'smallserial': ('integer', 'smallserial'), 'bigserial': ('bigint', 'bigserial'),
    'bigint': ('bigint', 'bigint'), 'boolean': ('boolean', 'boolean'),
    'timestamp': ('datetime', 'timestamp'), 'datetime': ('datetime', 'datetime'),
    'date': ('date', 'date'), 'time': ('time', 'time'), 'json': ('json', 'json'),
    'jsonb': ('jsonb', 'jsonb'), 'uuid': ('uuid', 'uuid'), 'numeric': ('decimal', 'numeric'),
    'decimal': ('decimal', 'decimal'), 'real': ('float', 'real'), 'float': ('float', 'float'),
    'double': ('float', 'double'), 'doublePrecision': ('float', 'double precision'),
    'blob': ('binary', 'blob'), 'bytea': ('binary', 'bytea'), 'binary': ('binary', 'binary'),
    'varbinary': ('binary', 'varbinary'), 'inet': ('inet', 'inet'),
}
_DRIZZLE_BUILDERS = set(_DRIZZLE_TYPES) | {
    'interval', 'cidr', 'macaddr', 'macaddr8', 'point', 'line', 'geometry', 'vector', 'halfvec',
    'sparsevec', 'bit', 'year', 'singlestoreEnum', 'mysqlEnum', 'customType'}


class _DrizzleColumn:
    """A column builder: `text('email').notNull()`, before it has a table."""

    def __init__(self, type_, sql_type, name=None, values=None):
        self.type, self.sql_type, self.name, self.values = type_, sql_type, name, values
        self.mods = {}         # method -> args
        self.references = None

    def copy(self):
        new = _DrizzleColumn(self.type, self.sql_type, self.name, self.values)
        new.mods, new.references = dict(self.mods), self.references
        return new


class _DrizzleTable:
    def __init__(self, name, dialect, line):
        self.name, self.dialect, self.line = name, dialect, line
        self.columns = {}      # property -> _DrizzleColumn
        self.extras = None     # (value, scope) of the third argument


class _DrizzleRef:
    """`users.id`, or in relations v2 `r.users.id.through(r.members.userId)`."""

    def __init__(self, table, prop, through=None):
        self.table, self.prop, self.through = table, prop, through


class _DrizzleEnum:
    def __init__(self, name, values):
        self.name, self.values = name, values


class _DrizzleCall:
    """Any other call the reader looks at later: an index, a key, a relation."""

    def __init__(self, name, args, line, chain=()):
        self.name, self.args, self.line, self.chain = name, args, line, tuple(chain)

    def get(self, method):
        return next((a for m, a in self.chain if m == method), None)


class _DrizzleMaker:
    """A function value that is not in the project: a method of a builder, a table
    function with its schema, a name creator."""

    def __init__(self, call):
        self.call = call


class _DrizzleSql:
    def __init__(self, text):
        self.text = text


class _DrizzleTools:
    """The argument drizzle passes to callbacks: column builders (`t.text()`), or
    `one`/`many`; `tables` for the `r` of defineRelations."""

    def __init__(self, tables=None, side=None):
        self.tables, self.side = tables, side


def _drizzle_list(value):
    return value if isinstance(value, list) else [value]


class _DrizzleProject(TsProject):
    library = _DRIZZLE_LIB_RE

    def __init__(self, root):
        self.tables, self.relations, self.warnings = [], [], []
        super().__init__(root, _DRIZZLE_IMPORT_RE)
        self.snake_case = any(_DRIZZLE_SNAKE_CASE_RE.search(s) for s in self.sources.values())
        for module in self.main:
            for name in module.scope.defs:
                self.lookup(module.scope, name)

    def warn(self, scope_or_module, line, message):
        module = getattr(scope_or_module, 'module', scope_or_module)
        try:
            shown = module.path.relative_to(self.root).as_posix()
        except ValueError:
            shown = module.path.name
        text = f'{shown}:{line}: {message}'
        if text not in self.warnings:
            self.warnings.append(text)

    # --- meaning of drizzle's own names --------------------------------------
    def call_library(self, fn, args, node, scope):
        if isinstance(fn, _DrizzleMaker):
            return fn.call(args, node, scope)
        if not isinstance(fn, TsLibrary):
            return TS_UNKNOWN
        name = fn.name
        if name == 'sql':
            text = args[0] if args and isinstance(args[0], str) else None
            return _DrizzleSql(text)
        table = _DRIZZLE_TABLE_RE.match(name)
        if table and table.group(2):
            rename = args[0] if args else None
            return _DrizzleMaker(lambda a, n, s: self.table(a, n, s, table.group(1), rename=rename))
        if table:
            return self.table(args, node, scope, table.group(1))
        if name in ('getTableColumns', 'getColumns') and args and isinstance(args[0], _DrizzleTable):
            return {k: c.copy() for k, c in args[0].columns.items()}
        if name in _DRIZZLE_BUILDERS:
            return self.column(name, args)
        if _DRIZZLE_ENUM_RE.match(name):
            values = args[1] if len(args) > 1 else None
            values = list(values.values()) if isinstance(values, dict) else values
            return _DrizzleEnum(args[0] if args else '', values if isinstance(values, list) else [])
        if _DRIZZLE_SCHEMA_RE.match(name):
            schema = args[0] if args and isinstance(args[0], str) else None
            return _DrizzleTools(side=('schema', schema, name[:-len('Schema')]))
        if name in ('relations', 'defineRelations', 'defineRelationsPart'):
            self.relations.append((name, args, node['line'], scope))
            return TS_UNKNOWN
        return _DrizzleCall(name, args, node['line'])

    def table(self, args, node, scope, dialect, schema=None, rename=None):
        name = args[0] if args else None
        if isinstance(rename, TsFunction):
            name = self.apply(rename, [name])
        if not isinstance(name, str):
            self.warn(scope, node['line'], 'table name is not a constant — table skipped')
            return TS_UNKNOWN
        if schema and schema != 'public':
            name = f'{schema}.{name}'
        table = _DrizzleTable(name, dialect, node['line'])
        columns = args[1] if len(args) > 1 else None
        if isinstance(columns, TsFunction):
            columns = self.apply(columns, [_DrizzleTools()])
        if isinstance(columns, dict):
            for prop, value in columns.items():
                if isinstance(value, _DrizzleColumn):
                    table.columns[prop] = value.copy()
                else:
                    self.warn(scope, node['line'], f'{name}.{prop}: column type not recognized '
                              '— column skipped')
        else:
            self.warn(scope, node['line'], f'columns of {name!r} could not be read')
        table.module = scope.module
        if len(args) > 2:
            table.extras = args[2]
        self.tables.append(table)
        return table

    def lost_spread(self, node, scope):
        self.warn(scope, node['line'], 'columns spread in from outside the project were not read')

    def column(self, builder, args):
        name = args[0] if args and isinstance(args[0], str) else None
        rest = args[1:] if name is not None else args
        if rest and rest[0] is TS_UNKNOWN and len(args) > 1:
            rest = rest[1:]
        options = next((a for a in rest if isinstance(a, dict)), {})
        if builder == 'customType':
            def build(a, node, scope, options=options):
                kind = options.get('dataType')
                kind = self.apply(kind, [a[-1] if a and isinstance(a[-1], dict) else {}]) \
                    if isinstance(kind, TsFunction) else None
                kind = kind if isinstance(kind, str) else 'custom'
                base = re.sub(r'\(.*', '', kind).strip().lower()
                return _DrizzleColumn(SQL_TYPES.get(base, base), kind,
                                      a[0] if a and isinstance(a[0], str) else None)
            return _DrizzleMaker(build)
        if builder in ('mysqlEnum', 'singlestoreEnum'):
            values = next((a for a in args if isinstance(a, (list, dict))), [])
            values = [v for v in (values.values() if isinstance(values, dict) else values)
                      if isinstance(v, str)]
            return _DrizzleColumn('enum', 'enum({})'.format(','.join(f"'{v}'" for v in values)),
                                  name, values)
        type_, sql = _DRIZZLE_TYPES.get(builder, (to_snake(builder), to_snake(builder)))
        sizes = [options.get(k) for k in ('length', 'precision', 'scale', 'fsp', 'dimensions')]
        sizes = [str(s) for s in sizes if isinstance(s, int)]
        if sizes:
            sql += f"({', '.join(sizes)})"
        if options.get('unsigned') is True:
            sql += ' unsigned'
        if options.get('withTimezone') is True:
            sql += ' with time zone'
        values = options.get('enum')
        values = list(values.values()) if isinstance(values, dict) else values
        return _DrizzleColumn(type_, sql, name, [v for v in values if isinstance(v, str)]
                              if isinstance(values, list) else None)

    def member_of(self, value, name):
        if isinstance(value, _DrizzleColumn):
            def modify(args, node, scope):
                column = value.copy()
                if name == 'references':
                    column.references = (args, node['line'], scope.module)
                elif name == 'array':
                    column.sql_type += '[]'
                    column.type += '[]'
                else:
                    column.mods[name] = args
                return column
            return _DrizzleMaker(modify)
        if isinstance(value, _DrizzleTable):
            return _DrizzleRef(value, name) if name in value.columns else TS_UNKNOWN
        if isinstance(value, _DrizzleRef):
            if name == 'through':
                return _DrizzleMaker(lambda a, n, s: _DrizzleRef(
                    value.table, value.prop, a[0] if a else None))
            # .desc(), .asc(), .op(): still that column
            return _DrizzleMaker(lambda a, n, s: value)
        if isinstance(value, (_DrizzleCall, _DrizzleMaker)):
            return _DrizzleMaker(lambda a, n, s: _DrizzleCall(value.name, value.args, value.line,
                                                             value.chain + ((name, a),))
                                 if isinstance(value, _DrizzleCall) else TS_UNKNOWN)
        if isinstance(value, _DrizzleEnum):
            return value.values if name == 'enumValues' else TS_UNKNOWN
        if isinstance(value, TsLibrary):  # pgTable.withRLS(...)
            return value if _DRIZZLE_TABLE_RE.match(value.name) else TS_UNKNOWN
        if isinstance(value, _DrizzleTools):
            if value.side and value.side[0] == 'schema':
                _, schema, dialect = value.side
                if name == 'table':
                    return _DrizzleMaker(lambda a, n, s: self.table(a, n, s, dialect, schema=schema))
                return TsLibrary('drizzle-orm', 'pgEnum' if name == 'enum' else name)
            if name in ('one', 'many'):
                if value.tables is None:
                    return _DrizzleMaker(lambda a, n, s: _DrizzleCall(name, a, n['line']))
                return _DrizzleTools(value.tables, name)
            if value.tables is not None:
                table = value.tables.get(name)
                if value.side and table:
                    return _DrizzleMaker(lambda a, n, s: _DrizzleCall(
                        value.side, [table, *a], n['line']))
                return table or TS_UNKNOWN
            return TsLibrary('drizzle-orm', name)
        return TS_UNKNOWN

    def call(self, node, scope):
        # an enum is called to make a column: `status: statusEnum('status')`
        if node['fn']['k'] != 'member':
            fn = self.value(node['fn'], scope)
            if isinstance(fn, _DrizzleEnum):
                name = self.value(node['args'][0], scope) if node['args'] else None
                return _DrizzleColumn(fn.name, fn.name, name if isinstance(name, str) else None,
                                      [v for v in fn.values if isinstance(v, str)])
        return super().call(node, scope)

    # --- the tables -----------------------------------------------------------
    def column_name(self, table, prop):
        return table.columns[prop].name or (to_snake(prop) if self.snake_case else prop)

    def refs(self, value):
        """[_DrizzleRef] of a column or a list of columns."""
        return [v for v in _drizzle_list(value) if isinstance(v, _DrizzleRef)]

    def default_text(self, args):
        value = args[0] if args else None
        if isinstance(value, bool):
            return str(value).lower()
        if isinstance(value, (str, int, float)):
            return str(value)
        if isinstance(value, (dict, list)):
            try:
                return json.dumps(value, ensure_ascii=False)
            except TypeError:
                return ''
        return value.text or '' if isinstance(value, _DrizzleSql) else ''

    def build(self):
        tables, owner = {}, {}
        for t in self.tables:
            if t.name in owner:
                if owner[t.name].module is not t.module:
                    self.warn(t.module, t.line, f'table {t.name!r} is also defined in '
                              f'{owner[t.name].module.path.name} — the first one is used')
                continue
            owner[t.name] = t
            tables[t.name] = self.table_ir(t)
        for name, t in owner.items():
            self.read_references(t, tables)
            self.read_extras(t, tables)
        for name, args, line, scope in self.relations:
            self.read_relations(name, args, scope, tables)
        for name, t in owner.items():
            self.finish(t, tables[name])
        return tables

    def table_ir(self, t):
        columns, indexes, pk = [], [], []
        for prop, c in t.columns.items():
            name, mods = self.column_name(t, prop), c.mods
            primary = 'primaryKey' in mods
            column = {'name': name, 'type': c.type, 'sql_type': c.sql_type, 'primary': primary,
                      'nullable': not (primary or 'notNull' in mods or 'serial' in c.sql_type
                                       or 'generatedAlwaysAsIdentity' in mods
                                       or 'generatedByDefaultAsIdentity' in mods)}
            default = self.default_text(mods['default']) if 'default' in mods else (
                'now()' if 'defaultNow' in mods else 'gen_random_uuid()' if 'defaultRandom' in mods else '')
            if default:
                column['default'] = default
            if 'autoincrement' in mods or primary and mods['primaryKey'] and isinstance(
                    mods['primaryKey'][0], dict) and mods['primaryKey'][0].get('autoIncrement') is True:
                column['extra'] = 'auto_increment'
            elif any('AsIdentity' in m for m in mods):
                column['extra'] = 'identity'
            if c.values:
                column['values'] = list(c.values)
            columns.append(column)
            if primary:
                pk.append(name)
            if 'unique' in mods:
                given = mods['unique'][0] if mods['unique'] else None
                indexes.append({'name': given if isinstance(given, str) else
                                f'{t.name.split(".")[-1]}_{name}_unique', 'columns': [name], 'unique': True})
        return {'columns': columns, 'indexes': indexes, 'associations': [],
                'primary_key': None if not pk else pk[0] if len(pk) == 1 else pk}

    def add_key(self, t, tables, props, target, target_props):
        """A foreign key: one relation per column, like the database readers."""
        frag = tables[t.name]
        names = [self.column_name(t, p) for p in props]
        if target.name not in tables:
            return
        for name in names:
            stem = re.sub(r'(_id|Id)$', '', name) or name
            frag['associations'].append({'type': 'belongs_to', 'name': stem, 'target': target.name,
                                         'foreign_key': name})
        frag.setdefault('_fks', []).append({
            'columns': names, 'target': target.name,
            'ref_columns': [self.column_name(target, p) for p in target_props]})

    def read_references(self, t, tables):
        for prop, c in t.columns.items():
            if not c.references:
                continue
            args, line, module = c.references
            target = self.apply(args[0], []) if args and isinstance(args[0], TsFunction) else None
            if isinstance(target, _DrizzleRef):
                self.add_key(t, tables, [prop], target.table, [target.prop])
            else:
                self.warn(module, line, f'{t.name}.{self.column_name(t, prop)}: reference not '
                          'recognized — relation skipped')

    def read_extras(self, t, tables):
        extras = t.extras
        if isinstance(extras, TsFunction):
            extras = self.apply(extras, [t])
        frag = tables[t.name]
        for item in extras.values() if isinstance(extras, dict) else extras if isinstance(extras, list) else ():
            if not isinstance(item, _DrizzleCall):
                continue
            options = item.args[0] if item.args and isinstance(item.args[0], dict) else {}
            if item.name == 'primaryKey':
                refs = self.refs(options.get('columns')) or self.refs(item.args)
                if refs:
                    names = [self.column_name(r.table, r.prop) for r in refs]
                    frag['primary_key'] = names[0] if len(names) == 1 else names
                    for c in frag['columns']:
                        if c['name'] in names:
                            c.update(primary=True, nullable=False)
            elif item.name == 'foreignKey':
                ours, theirs = self.refs(options.get('columns')), self.refs(options.get('foreignColumns'))
                if ours and len(ours) == len(theirs):
                    self.add_key(t, tables, [r.prop for r in ours], theirs[0].table, [r.prop for r in theirs])
                else:
                    self.warn(t.module, item.line, f'{t.name}: foreignKey() not recognized — relation skipped')
            elif item.name in ('index', 'uniqueIndex', 'unique'):
                on = item.get('on') or item.get('onOnly') or item.get('using')
                refs = self.refs(on or [])
                if not refs:
                    continue  # an expression index has no column to show
                names = [self.column_name(r.table, r.prop) for r in refs]
                plain = len(refs) == len([a for a in on if not isinstance(a, str)])
                name = item.args[0] if item.args and isinstance(item.args[0], str) else \
                    '_'.join([t.name.split('.')[-1], *names, 'idx' if item.name == 'index' else 'unique'])
                index = {'name': name, 'columns': names, 'unique': item.name != 'index' and plain}
                if index['unique'] and item.get('where') is not None:
                    index['_partial'] = True
                if not plain or item.get('where') is not None or item.get('on') is None and item.get('using'):
                    index['_special'] = True
                frag['indexes'].append(index)

    def read_relations(self, kind, args, scope, tables):
        if kind == 'relations':
            if len(args) > 1 and isinstance(args[0], _DrizzleTable) and isinstance(args[1], TsFunction):
                self.add_relations(args[0], self.apply(args[1], [_DrizzleTools()]), tables)
            return
        named = {}
        for value in args:
            value = value if not isinstance(value, TsNamespace) else {
                n: self.exported(value.module, n) for n in self.exported_names(value.module)}
            if isinstance(value, dict):
                named.update({k: v for k, v in value.items() if isinstance(v, _DrizzleTable)})
            elif isinstance(value, TsFunction):
                result = self.apply(value, [_DrizzleTools(named)])
                for name, entries in result.items() if isinstance(result, dict) else ():
                    if name in named:
                        self.add_relations(named[name], entries, tables)

    def exported_names(self, module, seen=()):
        if module in seen:
            return []
        out = [*module.scope.defs, *module.exports]
        for source in module.stars:
            other = self.find_module(source, module)
            out += self.exported_names(other, (*seen, module)) if other else []
        return out

    def add_relations(self, t, entries, tables):
        frag = tables.get(t.name)
        if frag is None or not isinstance(entries, dict):
            return
        for name, call in entries.items():
            if not (isinstance(call, _DrizzleCall) and call.args and isinstance(call.args[0], _DrizzleTable)
                    and call.args[0].name in tables):
                continue
            target = call.args[0]
            options = call.args[1] if len(call.args) > 1 and isinstance(call.args[1], dict) else {}
            fields = self.refs(options.get('fields') or options.get('from') or [])
            assoc = {'type': 'has_many' if call.name == 'many' else 'has_one', 'name': name,
                     'target': target.name}
            if fields and isinstance(fields[0].through, _DrizzleRef):
                assoc.update(type='has_and_belongs_to_many', through=fields[0].through.table.name)
            elif fields and call.name == 'one':
                ours = [self.column_name(t, f.prop) for f in fields if f.table is t]
                keyed = {a['foreign_key']: a for a in frag['associations'] if a.get('foreign_key')
                         and a['target'] == target.name}
                if any(o in keyed for o in ours):
                    # the same key, now with the name the code uses
                    if len(ours) == 1:
                        keyed[ours[0]]['name'] = name
                    continue
                back = tables[target.name]['associations']
                pk = frag['primary_key']
                theirs = self.refs(options.get('references') or options.get('to') or [])
                if ours == [pk] and theirs and (theirs[0].table.columns[theirs[0].prop].references
                                                or any(a.get('foreign_key') and a['target'] == t.name for a in back)):
                    pass  # the key is on the other table
                elif len(ours) == 1:
                    assoc.update(type='belongs_to', foreign_key=ours[0])
                else:
                    assoc['type'] = 'belongs_to'
            frag['associations'].append(assoc)

    def finish(self, t, frag):
        for a in frag['associations']:
            if a['type'] == 'belongs_to' and a.get('foreign_key') and (
                    _unique_single_col(frag, a['foreign_key']) or frag['primary_key'] == a['foreign_key']):
                a['type'] = 'has_one'
        if t.dialect == 'mysql':  # InnoDB creates an index for every foreign key
            for fk in frag.get('_fks', []):
                keys = [ix['columns'] for ix in frag['indexes']] + [_drizzle_list(frag['primary_key'])]
                if not any(k[:len(fk['columns'])] == fk['columns'] for k in keys):
                    frag['indexes'].append({'name': '_'.join(fk['columns'] + ['fk']),
                                            'columns': fk['columns'], 'unique': False})


def parse_drizzle(root):
    """(tables, warnings) of the Drizzle schema at `root`, a file or a directory."""
    project = _DrizzleProject(Path(root))
    return project.build(), project.warnings


@register_overlay
class DrizzleOverlay(FrameworkOverlay):
    """A Drizzle ORM project or schema file. Content-based: the schema can live
    anywhere, so detect() looks as deep as build() does."""
    name = 'drizzle'
    priority = 6
    expects = 'TypeScript files that declare tables with pgTable, mysqlTable or sqliteTable'

    def detect(self, root):
        return ts_find(root, _DRIZZLE_CORE_RE) if root.is_dir() or root.suffix in _TS_EXTENSIONS else False

    def build(self, root, table_map):
        tables, warnings = parse_drizzle(root)
        return make_provider_result('framework', self.name, tables, location=str(root), warnings=warnings)
