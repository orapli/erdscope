"""erdscope plugin: SQLModel models (Python code, read with the `ast` module).

    erdscope --adapter sqlmodel_plugin.py --models sqlmodel_app -o erd.html

The code is parsed, never imported, so SQLModel does not have to be installed.
Not covered: `sa_column=Column(...)` details, `__table_args__`, enum values.
"""
import ast

from erd import FrameworkOverlay, make_provider_result, register_overlay

SKIP = {'venv', '.venv', 'site-packages', 'node_modules', 'migrations', 'tests'}
TYPES = {'int': 'integer', 'str': 'string', 'float': 'float', 'bool': 'boolean', 'Decimal': 'decimal',
         'datetime': 'datetime', 'date': 'date', 'time': 'time', 'UUID': 'uuid', 'bytes': 'binary'}


def name_of(node):
    """User, models.User and "User" all give 'User'."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.split('.')[-1]
    return getattr(node, 'attr', None) or getattr(node, 'id', None)


def read_annotation(node):
    """(type name, is a list, may be None) of an annotation such as `list["Hero"]` or `int | None`."""
    many = optional = False
    while True:
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and not node.value.isidentifier():
            node = ast.parse(node.value, mode='eval').body    # "Team | None", all in quotes
        elif isinstance(node, ast.BinOp):
            optional = True
            left_is_none = isinstance(node.left, ast.Constant) and node.left.value is None
            node = node.right if left_is_none else node.left
        elif isinstance(node, ast.Subscript):
            many = many or name_of(node.value) in ('list', 'List')
            optional = optional or name_of(node.value) == 'Optional'
            node = node.slice
        else:
            return name_of(node) or '', many, optional


def read_classes(root):
    """Every class below `root`: name -> its base classes, `table=True`, fields and place."""
    files = [root] if root.is_file() else sorted(root.rglob('*.py'))
    classes = {}
    for path in files:
        if path.suffix != '.py' or (root.is_dir() and SKIP & set(path.relative_to(root).parts)):
            continue
        try:
            tree = ast.parse(path.read_text(encoding='utf-8', errors='replace'))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                classes[node.name] = {
                    'bases': [name_of(base) for base in node.bases],
                    'is_table': any(k.arg == 'table' and getattr(k.value, 'value', None) is True
                                    for k in node.keywords),
                    'body': node.body, 'place': f'{path}:{node.lineno}'}
    return classes


def fields_of(name, classes):
    """The annotated fields of a class, those of its base classes first."""
    if name not in classes:
        return {}
    fields = {}
    for base in classes[name]['bases']:
        fields.update(fields_of(base, classes))
    for item in classes[name]['body']:
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            fields[item.target.id] = item
    return fields


def table_name(name, classes):
    for item in classes[name]['body']:
        if isinstance(item, ast.Assign) and name_of(item.targets[0]) == '__tablename__':
            return name_of(item.value)
    return name.lower()    # SQLModel's own default: TeamMember -> teammember


def read_table(name, classes, names, warnings):
    columns, indexes, associations, keys, linked = [], [], [], [], set()
    relationships = []
    for field, item in fields_of(name, classes).items():
        kind, many, optional = read_annotation(item.annotation)
        call = item.value if isinstance(item.value, ast.Call) else None
        options = {k.arg: k.value for k in call.keywords} if call else {}
        values = {key: getattr(value, 'value', None) for key, value in options.items()}
        if call and name_of(call.func) == 'Relationship':
            relationships.append((field, kind, many, name_of(options.get('link_model'))))
            continue
        if kind == 'ClassVar':
            continue
        primary = values.get('primary_key') is True
        if primary:
            keys.append(field)
        columns.append({'name': field, 'type': TYPES.get(kind, kind.lower()), 'primary': primary,
                        'nullable': values.get('nullable', optional and not primary) is True})
        unique = values.get('unique') is True
        if unique or values.get('index') is True:
            indexes.append({'name': f'ix_{names[name]}_{field}', 'columns': [field], 'unique': unique})
        if values.get('foreign_key'):
            target = values['foreign_key'].split('.')[-2]    # 'team.id' or 'schema.team.id'
            linked.add(target)
            associations.append({'type': 'has_one' if unique else 'belongs_to', 'target': target,
                                 'name': field[:-3] if field.endswith('_id') else field,
                                 'foreign_key': field})
    for field, kind, many, link in relationships:
        target = names.get(kind)
        if target is None:
            warnings.append(f'{classes[name]["place"]}: {name}.{field}: no table model named {kind!r}')
        elif link:
            associations.append({'type': 'has_and_belongs_to_many', 'name': field, 'target': target,
                                 'through': names.get(link, link)})
        elif many or target not in linked:    # else it is the same relation as the foreign key above
            associations.append({'type': 'has_many' if many else 'has_one', 'name': field, 'target': target})
    return {'primary_key': keys[0] if len(keys) == 1 else keys or None,
            'columns': columns, 'indexes': indexes, 'associations': associations}


@register_overlay
class SQLModelOverlay(FrameworkOverlay):
    name = 'sqlmodel'
    priority = -1    # before the built-in SQLAlchemy reader, which may match the same project
    expects = 'Python files with SQLModel classes that have table=True'

    def detect(self, root):
        return any(c['is_table'] for c in read_classes(root).values())

    def build(self, root, table_map):
        classes, warnings = read_classes(root), []
        names = {name: table_name(name, classes) for name, c in classes.items() if c['is_table']}
        tables = {names[name]: read_table(name, classes, names, warnings) for name in names}
        return make_provider_result('framework', self.name, tables, location=str(root), warnings=warnings)
