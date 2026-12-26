# ---------------------------------------------------------------------------
# TypeORM entity reader (@Entity classes and their column/relation decorators),
# on top of ts_source.py. Static: nothing is imported or run.
# ---------------------------------------------------------------------------
_TYPEORM_IMPORT_RE = re.compile(r'''from\s+['"](?:@[\w-]+/)?typeorm['"]|require\(['"](?:@[\w-]+/)?typeorm['"]''')
_TYPEORM_ENTITY_RE = re.compile(r'@(?:Child)?Entity\s*\(')
_TYPEORM_SNAKE_RE = re.compile(r'namingStrategy\s*:\s*new\s+Snake\w*Strategy|new\s+SnakeNamingStrategy\b')
_TYPEORM_COLUMNS = {'Column', 'PrimaryColumn', 'PrimaryGeneratedColumn', 'CreateDateColumn',
                    'UpdateDateColumn', 'DeleteDateColumn', 'VersionColumn', 'ObjectIdColumn'}
_TYPEORM_RELATIONS = {'ManyToOne', 'OneToOne', 'OneToMany', 'ManyToMany'}
# SQL type names TypeORM accepts beyond SQL_TYPES, and TypeScript's own types
_TYPEORM_TYPES = {
    'timestamptz': 'datetime', 'datetime2': 'datetime', 'timetz': 'time', 'int2': 'integer',
    'int4': 'integer', 'int8': 'bigint', 'float4': 'float', 'float8': 'float', 'double': 'float',
    'bool': 'boolean', 'nvarchar': 'string', 'nchar': 'string', 'character': 'string',
    'tinytext': 'text', 'ntext': 'text', 'simple-array': 'text', 'simple-json': 'text',
    'simple-enum': 'enum', 'binary': 'binary', 'varbinary': 'binary', 'mediumblob': 'binary',
    'string': 'string', 'number': 'integer', 'Date': 'datetime', 'boolean': 'boolean', 'Buffer': 'binary',
}


class _TypeormDecorator:
    def __init__(self, name, args, line):
        self.name, self.args, self.line = name, args, line

    def options(self):
        """The last object argument."""
        return next((a for a in reversed(self.args) if isinstance(a, dict)), {})


def _typeorm_camel(text):
    """TypeORM's camelCase() for generated names: `user_id` -> `userId`."""
    return re.sub(r'[_\s]+(.)?', lambda m: (m.group(1) or '').upper(), text[:1].lower() + text[1:])


class _TypeormProject(TsProject):
    library = re.compile(r'(?:@[\w-]+/)?typeorm(?:/|$)')

    def __init__(self, root):
        self.warnings, self.classes = [], []
        super().__init__(root, _TYPEORM_ENTITY_RE)
        self.snake_case = any(_TYPEORM_SNAKE_RE.search(s) for s in self.sources.values())

    def warn(self, module, line, message):
        try:
            shown = module.path.relative_to(self.root).as_posix()
        except ValueError:
            shown = module.path.name
        self.warnings.append(f'{shown}:{line}: {message}')

    def call_library(self, fn, args, node, scope):
        # `Column({...})`, also when a decorator of the project returns it
        return _TypeormDecorator(fn.name, args, node['line']) if isinstance(fn, TsLibrary) else TS_UNKNOWN

    def decorators(self, nodes, scope):
        found = [self.value(n, scope) for n in nodes]
        return {d.name: d for d in found if isinstance(d, _TypeormDecorator)}, \
               [d for d in found if isinstance(d, _TypeormDecorator)]

    # --- classes --------------------------------------------------------------
    def base_of(self, cls):
        base = self.value(cls.node['base'], cls.scope) if cls.node['base'] else None
        return base if isinstance(base, TsClass) and base.node is not cls.node else None

    def members(self, cls, seen=()):
        """{name: (member, class it is written in)}, inherited ones first."""
        if cls.node in seen:
            return {}
        base = self.base_of(cls)
        out = self.members(base, (*seen, cls.node)) if base else {}
        for m in cls.node['members']:
            out[m['name']] = (m, cls)
        return out

    def target(self, value, module):
        """The entity a relation names: `() => User`, `'User'`, `type => User`."""
        if isinstance(value, TsFunction):
            value = self.apply(value, [])
        if isinstance(value, dict):  # { type: () => User }
            return self.target(value.get('type'), module)
        if isinstance(value, TsLibrary):
            value = value.name
        if isinstance(value, TsClass):
            return self.by_node.get(id(value.node))
        if isinstance(value, str):
            return self.by_name.get(value) or next(
                (e for e in self.entities if e['table'] == value), None)
        return None

    def find_entities(self):
        self.entities, self.by_node, self.by_name = [], {}, {}
        children = []
        for module in self.main:
            for name in list(module.scope.defs):
                if module.scope.defs[name]['k'] != 'class':
                    continue
                cls = self.lookup(module.scope, name)
                decos, all_ = self.decorators(cls.node['decorators'], cls.scope)
                if 'ChildEntity' in decos:
                    children.append(cls)
                if 'Entity' not in decos:
                    continue
                d = decos['Entity']
                options = d.options()
                table = d.args[0] if d.args and isinstance(d.args[0], str) else options.get('name')
                if not isinstance(table, str):
                    if table is TS_UNKNOWN or d.args and d.args[0] is TS_UNKNOWN:
                        self.warn(module, d.line, f'table name of {name} is not a constant — '
                                  'using the default name')
                    table = to_snake(cls.name)
                schema = options.get('schema')
                if isinstance(schema, str) and schema != 'public':
                    table = f'{schema}.{table}'
                entity = {'cls': cls, 'table': table, 'decorators': all_, 'module': module,
                          'members': self.members(cls)}
                self.entities.append(entity)
                self.by_node[id(cls.node)] = entity
                self.by_name.setdefault(cls.name, entity)
        # single-table inheritance: children live in their parent's table
        for cls in children:
            base = self.base_of(cls)
            while base and id(base.node) not in self.by_node:
                base = self.base_of(base)
            if base:
                parent = self.by_node[id(base.node)]
                self.by_node[id(cls.node)] = parent
                self.by_name.setdefault(cls.name, parent)
                for key, value in self.members(cls).items():
                    parent['members'].setdefault(key, value)
                    parent.setdefault('child_members', set()).add(key)

    # --- columns ----------------------------------------------------------------
    def column_name(self, prop, options, prefix=''):
        name = options.get('name')
        if isinstance(name, str):
            return _typeorm_camel(f'{prefix}_{name}') if prefix else name
        if self.snake_case:
            return to_snake(f'{prefix}_{prop}' if prefix else prop)
        return _typeorm_camel(f'{prefix}_{prop}') if prefix else prop

    def column(self, deco, member, prop, prefix=''):
        options = deco.options()
        kind = deco.args[0] if deco.args and isinstance(deco.args[0], (str, TsLibrary)) else options.get('type')
        type_node = [t for t in member['type'] if t not in ('null', 'undefined', '|')]
        if deco.name == 'PrimaryGeneratedColumn':
            kind = 'uuid' if kind == 'uuid' else options.get('type') or 'integer'
        elif deco.name in ('CreateDateColumn', 'UpdateDateColumn', 'DeleteDateColumn'):
            kind = kind if isinstance(kind, str) else 'timestamp'
        elif deco.name == 'VersionColumn':
            kind = 'integer'
        if isinstance(kind, TsLibrary):
            kind = kind.name
        if not isinstance(kind, str):  # taken from the property's TypeScript type
            kind = type_node[0] if len(type_node) == 1 and type_node[0] in _TYPEORM_TYPES else ''
            if not kind and isinstance(options.get('enum'), (dict, list)):
                kind = 'enum'
        sql = {'string': 'varchar', 'number': 'integer', 'Date': 'timestamp'}.get(kind, kind)
        size = options.get('length') or options.get('precision')
        if isinstance(size, (int, str)) and not isinstance(size, bool):
            scale = options.get('scale')
            sql += f'({size}, {scale})' if isinstance(scale, int) else f'({size})'
        type_ = _TYPEORM_TYPES.get(kind) or SQL_TYPES.get(kind.lower(), kind.lower()) or 'string'
        if options.get('array') is True:
            type_, sql = type_ + '[]', sql + '[]'
        primary = deco.name.startswith('Primary') or options.get('primary') is True
        column = {'name': self.column_name(prop, options, prefix), 'type': type_, 'primary': primary,
                  'nullable': not primary and (options.get('nullable') is True or deco.name == 'DeleteDateColumn')}
        if sql:
            column['sql_type'] = sql
        default = options.get('default')
        if isinstance(default, TsFunction):
            default = self.apply(default, [])
        if deco.name in ('CreateDateColumn', 'UpdateDateColumn') and not isinstance(default, str):
            default = 'now()'
        if isinstance(default, bool):
            default = str(default).lower()
        if isinstance(default, (str, int, float)) and default != '':
            column['default'] = str(default)
        if deco.name == 'PrimaryGeneratedColumn' and column['type'] != 'uuid':
            column['extra'] = 'auto_increment'
        values = options.get('enum')
        values = list(values.values()) if isinstance(values, dict) else values
        if isinstance(values, list) and values and all(isinstance(v, (str, int)) for v in values):
            column['values'] = [str(v) for v in values]
        if isinstance(options.get('comment'), str) and options['comment']:
            column['comment'] = options['comment']
        return column

    def read_columns(self, entity, frag, members, prefix='', depth=0):
        """Fill `frag` from the column decorators; relations are left for later."""
        for prop, (member, cls) in members.items():
            decos, all_ = self.decorators(member['decorators'], cls.scope)
            deco = next((d for d in all_ if d.name in _TYPEORM_COLUMNS), None)
            if deco:
                embedded = deco.args[0] if deco.args else None
                embedded = self.apply(embedded, []) if isinstance(embedded, TsFunction) else None
                if isinstance(embedded, TsClass) and depth < 5:
                    given = deco.options().get('prefix')
                    inner = '' if given is False else given if isinstance(given, str) else prop
                    self.read_columns(entity, frag, self.members(embedded),
                                      '_'.join(filter(None, (prefix, inner))), depth + 1)
                    continue
                column = self.column(deco, member, prop, prefix)
                if prop in entity.get('child_members', ()) and not column['primary']:
                    column['nullable'] = True
                frag['columns'].append(column)
                entity['names'][prop] = column['name']
                if deco.options().get('unique') is True:
                    self.add_index(frag, None, [column['name']], True)
            if any(d.name in _TYPEORM_RELATIONS for d in all_):
                entity['relations'].append((prop, all_, cls))
            for d in all_:
                if d.name in ('Index', 'Unique'):
                    entity['indexes'].append((d, prop))

    def add_index(self, frag, name, columns, unique, partial=False):
        if any(i['columns'] == columns and i['unique'] == unique for i in frag['indexes']):
            return
        index = {'columns': columns, 'unique': unique}
        index['name'] = name or '_'.join([*columns, 'unique' if unique else 'idx'])
        if partial and unique:
            index['_partial'] = True
        frag['indexes'].append(index)

    # --- relations ----------------------------------------------------------------
    def primary(self, entity, tables):
        return [c for c in tables[entity['table']]['columns'] if c['primary']]

    def join_columns(self, prop, decos, target, tables):
        """[(column name, referenced column or None)] of the key a relation owns."""
        given = decos['JoinColumn'].args[0] if 'JoinColumn' in decos and decos['JoinColumn'].args else {}
        given = [g for g in _drizzle_list(given) if isinstance(g, dict)] or [{}]
        keys = self.primary(target, tables)
        if given == [{}] and len(keys) > 1:
            given = [{'referencedColumnName': k['name']} for k in keys]
        out = []
        for g in given:
            ref = g.get('referencedColumnName')
            ref = target['names'].get(ref, ref) if isinstance(ref, str) else keys[0]['name'] if keys else None
            name = g.get('name')
            if not isinstance(name, str):
                name = to_snake(f'{prop}_{ref or "id"}') if self.snake_case \
                    else _typeorm_camel(f'{prop}_{ref or "id"}')
            out.append((name, ref))
        return out

    def read_relation(self, entity, prop, all_, cls, tables):
        decos = {d.name: d for d in all_}
        deco = next(d for d in all_ if d.name in _TYPEORM_RELATIONS)
        frag = tables[entity['table']]
        target = self.target(deco.args[0] if deco.args else None, cls.scope.module)
        if target is None:
            self.warn(cls.scope.module, deco.line, f'{cls.name}.{prop}: related entity not recognized — '
                      'relation skipped')
            return
        assoc = {'type': 'has_many', 'name': prop, 'target': target['table']}
        if deco.name == 'ManyToMany':
            assoc['type'] = 'has_and_belongs_to_many'
            if 'JoinTable' in decos:
                name = decos['JoinTable'].options().get('name')
                assoc['through'] = name if isinstance(name, str) else to_snake('_'.join(
                    [entity['table'].split('.')[-1], prop, target['table'].split('.')[-1]]))
        elif deco.name == 'ManyToOne' or deco.name == 'OneToOne' and 'JoinColumn' in decos:
            keys = self.join_columns(prop, decos, target, tables)
            theirs = {c['name']: c for c in tables[target['table']]['columns']}
            primary = 'PrimaryColumn' in decos or deco.options().get('primary') is True
            for name, ref in keys:
                if not any(c['name'] == name for c in frag['columns']):
                    # the key has no property of its own: TypeORM creates it
                    like = theirs.get(ref, {})
                    column = {'name': name, 'type': like.get('type', 'integer'), 'primary': primary,
                              'nullable': not primary and deco.options().get('nullable') is not False}
                    if like.get('sql_type'):
                        column['sql_type'] = like['sql_type']
                    frag['columns'].append(column)
                if len(keys) == 1:
                    entity['names'].setdefault(prop, name)
                    if deco.name == 'OneToOne':
                        self.add_index(frag, None, [name], True)
                frag['associations'].append({**assoc, 'foreign_key': name, 'type': 'belongs_to'})
            return
        elif deco.name == 'OneToOne':
            assoc['type'] = 'has_one'
        frag['associations'].append(assoc)

    def index_columns(self, entity, value):
        """Property names of @Index(['a', 'b']) or @Index((e) => [e.a, e.b]) as columns."""
        if isinstance(value, TsFunction):
            kind, name, _ = (value.node['params'] or [('id', '', None)])[0]
            props = value.node['ret'] or {}
            items = props.get('items') or [v for _, v in props.get('props', [])]
            value = [i['name'] for i in items if i['k'] == 'member' and i['of'].get('name') == name]
        return [entity['names'].get(v, v) for v in value if isinstance(v, str)] \
            if isinstance(value, list) else []

    def read_indexes(self, entity, frag):
        known = {c['name'] for c in frag['columns']}
        for d, prop in entity['indexes']:
            name = d.args[0] if d.args and isinstance(d.args[0], str) else None
            columns = next((self.index_columns(entity, a) for a in d.args
                            if isinstance(a, (list, TsFunction))), None)
            if columns is None:
                columns = [entity['names'].get(prop, prop)] if prop else []
            options = d.options()
            if columns and set(columns) <= known:
                self.add_index(frag, name, columns, d.name == 'Unique' or options.get('unique') is True,
                               options.get('where') is not None)

    def build(self):
        self.find_entities()
        tables = {}
        for e in list(self.entities):
            if e['table'] in tables:
                self.warn(e['module'], e['cls'].node['line'], f'table {e["table"]!r} is defined by more than '
                          'one entity — the first one is used')
                self.entities.remove(e)
                continue
            e.update(names={}, relations=[], indexes=[(d, None) for d in e['decorators']
                                                      if d.name in ('Index', 'Unique')])
            tables[e['table']] = {'columns': [], 'indexes': [], 'associations': [], 'primary_key': None}
            self.read_columns(e, tables[e['table']], e['members'])
        for e in self.entities:
            for prop, all_, cls in e['relations']:
                self.read_relation(e, prop, all_, cls, tables)
        for e in self.entities:
            frag = tables[e['table']]
            self.read_indexes(e, frag)
            pk = [c['name'] for c in frag['columns'] if c['primary']]
            frag['primary_key'] = None if not pk else pk[0] if len(pk) == 1 else pk
            for a in frag['associations']:
                if a['type'] == 'belongs_to' and (_unique_single_col(frag, a['foreign_key'])
                                                  or frag['primary_key'] == a['foreign_key']):
                    a['type'] = 'has_one'
        return tables


def parse_typeorm(root):
    """(tables, warnings) of the TypeORM entities at `root`, a file or a directory."""
    project = _TypeormProject(Path(root))
    return project.build(), project.warnings


@register_overlay
class TypeormOverlay(FrameworkOverlay):
    """A project with TypeORM entities. Content-based: entities can live
    anywhere, so detect() looks as deep as build() does."""
    name = 'typeorm'
    priority = 7
    expects = 'TypeScript files with @Entity() classes'

    def detect(self, root):
        if not (root.is_dir() or root.suffix in _TS_EXTENSIONS):
            return False
        return any(_TYPEORM_ENTITY_RE.search(s) and _TYPEORM_IMPORT_RE.search(s)
                   for s in map(_ts_read, ts_files(root)))

    def build(self, root, table_map):
        tables, warnings = parse_typeorm(root)
        return make_provider_result('framework', self.name, tables, location=str(root), warnings=warnings)
