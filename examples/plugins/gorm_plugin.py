"""erdscope plugin: GORM models (Go code, read as text with regular expressions).

    erdscope --adapter gorm_plugin.py --models gorm_app -o erd.html

An example for any language other than Python. It covers the usual struct tags.
Not covered: embedded structs other than gorm.Model, polymorphic relations, naming strategies,
the join tables that many2many creates (the relation itself is drawn).
"""
import re

from erd import FrameworkOverlay, make_provider_result, pluralize, register_overlay, to_snake

TYPES = {'string': 'string', 'bool': 'boolean', 'float32': 'float', 'float64': 'float', 'time.Time': 'datetime',
         'gorm.DeletedAt': 'datetime', 'int64': 'bigint', 'uint64': 'bigint', '[]byte': 'binary'}
MODEL_FIELDS = [('ID', 'uint', 'primaryKey'), ('CreatedAt', 'time.Time', ''),
                ('UpdatedAt', 'time.Time', ''), ('DeletedAt', 'gorm.DeletedAt', 'index')]    # gorm.Model

STRUCT = re.compile(r'^type\s+(\w+)\s+struct\s*\{(.*?)^\}', re.M | re.S)
FIELD = re.compile(r'^\s*(\w+)\s+([\w.*\[\]]+)[ \t]*(?:`([^`]*)`)?', re.M)
TABLE_NAME = re.compile(r'^func\s*\([^)]*?(\w+)\s*\)\s*TableName\(\)\s*string\s*\{\s*return\s*"([^"]+)"', re.M)


def read_options(tag):
    """`gorm:"column:mail;not null"` -> {'column': 'mail', 'not null': ''}, keys in lower case."""
    found = re.search(r'gorm:"([^"]*)"', tag)
    pairs = (part.partition(':') for part in found.group(1).split(';')) if found else ()
    return {key.strip().lower(): value for key, _, value in pairs if key.strip()}


def read_structs(root):
    """(struct name -> its fields as (name, type, options), struct name -> table name)."""
    files = [root] if root.is_file() else sorted(root.rglob('*.go'))
    structs, names = {}, {}
    for path in files:
        if path.suffix != '.go' or path.name.endswith('_test.go') or 'vendor' in path.parts:
            continue
        text = re.sub(r'//[^\n]*', '', path.read_text(encoding='utf-8', errors='replace'))
        names.update(TABLE_NAME.findall(text))
        for struct, body in STRUCT.findall(text):
            if 'gorm.Model' not in body and 'gorm:"' not in body:
                continue    # a plain struct, not a model
            fields = [(name, kind, read_options(tag)) for name, kind, tag in FIELD.findall(body)]
            if re.search(r'^\s*gorm\.Model\b', body, re.M):
                fields = [(name, kind, {tag.lower(): ''}) for name, kind, tag in MODEL_FIELDS] + fields
            structs[struct] = fields
    return structs, {struct: names.get(struct) or pluralize(to_snake(struct)) for struct in structs}


def read_table(fields, names):
    columns, indexes, associations = [], [], []
    column_of = {name: options.get('column') or to_snake(name) for name, _, options in fields}
    keys = [column_of[name] for name, _, options in fields if 'primarykey' in options]
    keys = keys or [column_of[name] for name, _, _ in fields if name == 'ID']
    for name, kind, options in fields:
        target = names.get(kind.lstrip('*[]').split('.')[-1])
        if '-' in options:
            continue
        if target:    # the type is another model: a relation, not a column
            relation = {'name': to_snake(name), 'target': target}
            foreign_key = options.get('foreignkey') or name + 'ID'
            if 'many2many' in options:
                relation.update(type='has_and_belongs_to_many', through=options['many2many'])
            elif kind.startswith('[]'):
                relation['type'] = 'has_many'
            elif foreign_key in column_of:
                relation.update(type='belongs_to', foreign_key=column_of[foreign_key])
            else:
                relation['type'] = 'has_one'
            associations.append(relation)
            continue
        column = column_of[name]
        primary = column in keys
        columns.append({'name': column, 'type': TYPES.get(kind.lstrip('*'), 'integer' if 'int' in kind else kind),
                        'primary': primary, 'nullable': not primary and 'not null' not in options})
        unique = 'uniqueindex' in options or 'unique' in options
        if unique or 'index' in options:
            indexes.append({'name': f'idx_{column}', 'columns': [column], 'unique': unique})
    return {'primary_key': keys[0] if len(keys) == 1 else keys or None,
            'columns': columns, 'indexes': indexes, 'associations': associations}


@register_overlay
class GormOverlay(FrameworkOverlay):
    name = 'gorm'
    expects = 'Go files with structs that embed gorm.Model or have gorm:"..." tags'

    def detect(self, root):
        return bool(read_structs(root)[0])

    def build(self, root, table_map):
        structs, names = read_structs(root)
        tables = {names[struct]: read_table(fields, names) for struct, fields in structs.items()}
        return make_provider_result('framework', self.name, tables, location=str(root))
