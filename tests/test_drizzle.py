"""Drizzle schemas (src/erdscope/frameworks/drizzle.py) and the TypeScript reader
under it (src/erdscope/ts_source.py)."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).resolve().parent / 'fixture_drizzle'
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)


def parse(source, **more):
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in {'schema.ts': source, **{k.replace('__', '.'): v for k, v in more.items()}}.items():
            (Path(tmp) / name).write_text(text, encoding='utf-8')
        return erd.parse_drizzle(Path(tmp))


def columns(table):
    return {c['name']: c for c in table['columns']}


def keys(table):
    return {(a['type'], a['name'], a['target'], a.get('foreign_key')) for a in table['associations']}


class Project(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tables, cls.warnings = erd.parse_drizzle(FIXTURE)

    def test_tables(self):
        self.assertEqual(self.warnings, [])
        self.assertEqual(set(self.tables), {'app_users', 'billing.invoices', 'members', 'member_notes'})
        erd.validate_tables_ir(self.tables, require_complete=True)

    def test_columns(self):
        users = columns(self.tables['app_users'])
        self.assertEqual(list(users), ['id', 'email', 'role', 'plan', 'manager_id', 'tags',
                                       'created_at', 'updated_at'])
        self.assertEqual(users['email'], {'name': 'email', 'type': 'string', 'sql_type': 'varchar(255)',
                                          'nullable': False, 'primary': False})
        self.assertEqual((users['role']['type'], users['role']['values'], users['role']['default']),
                         ('role', ['admin', 'user'], 'user'))
        self.assertEqual(users['plan']['values'], ['free', 'pro'])
        self.assertEqual((users['tags']['type'], users['tags']['default']), ('text[]', '[]'))
        self.assertEqual(users['created_at']['sql_type'], 'timestamp with time zone')
        self.assertTrue(users['updated_at']['nullable'])
        invoices = columns(self.tables['billing.invoices'])
        self.assertEqual((invoices['id']['type'], invoices['id']['primary']), ('uuid', True))
        self.assertEqual((invoices['total']['type'], invoices['total']['sql_type']),
                         ('decimal', 'numeric(10, 2)'))
        self.assertEqual(invoices['meta']['default'], '{"paid": false}')

    def test_keys_and_indexes(self):
        self.assertEqual(self.tables['members']['primary_key'], ['user_id', 'invoice_id'])
        indexes = {i['name']: i for i in self.tables['app_users']['indexes']}
        self.assertEqual(set(indexes), {'app_users_email_unique', 'by_role', 'one_boss'})
        self.assertEqual(indexes['by_role']['columns'], ['role', 'email'])
        self.assertTrue(indexes['one_boss']['_partial'])

    def test_relations(self):
        self.assertEqual(keys(self.tables['app_users']), {
            ('belongs_to', 'boss', 'app_users', 'manager_id'),
            ('has_many', 'invoices', 'billing.invoices', None)})
        self.assertEqual(keys(self.tables['billing.invoices']), {
            ('belongs_to', 'user', 'app_users', 'user_id')})
        self.assertEqual(keys(self.tables['member_notes']), {
            ('has_one', 'profile_of', 'app_users', 'profile_of'),
            ('belongs_to', 'user', 'members', 'user_id'),
            ('belongs_to', 'invoice', 'members', 'invoice_id')})

    def test_detection(self):
        self.assertEqual(erd.detect_code_source(FIXTURE), 'drizzle')
        self.assertEqual(erd.detect_code_source(FIXTURE / 'db' / 'users.ts'), 'drizzle')
        self.assertIsNone(erd.detect_code_source(FIXTURE / 'roles.ts'))


class Dialects(unittest.TestCase):
    def test_mysql(self):
        tables, _ = parse('''
            import { mysqlTable, mysqlEnum, bigint, int, varchar } from "drizzle-orm/mysql-core";
            export const users = mysqlTable("users", { id: int().autoincrement().primaryKey() });
            export const posts = mysqlTable("posts", {
              id: bigint({ mode: "number", unsigned: true }).primaryKey(),
              state: mysqlEnum("state", ["draft", "live"]).default("draft"),
              userId: int("user_id").references(() => users.id),
            });''')
        posts = columns(tables['posts'])
        self.assertEqual(posts['id']['sql_type'], 'bigint unsigned')
        self.assertEqual(posts['state']['sql_type'], "enum('draft','live')")
        self.assertEqual(columns(tables['users'])['id']['extra'], 'auto_increment')
        # InnoDB indexes foreign keys by itself
        self.assertEqual([i['columns'] for i in tables['posts']['indexes']], [['user_id']])

    def test_snake_case_option(self):
        tables, _ = parse('''
            import { sqliteTable, integer } from "drizzle-orm/sqlite-core";
            export const t = sqliteTable("t", { createdAt: integer({ mode: "timestamp" }) });''',
                          client__ts='import { drizzle } from "drizzle-orm/libsql";\n'
                                     'export const db = drizzle(url, { casing: "snake_case" });')
        self.assertEqual(list(columns(tables['t'])), ['created_at'])


class RelationsV2(unittest.TestCase):
    def test_define_relations(self):
        tables, warnings = parse('''
            import * as schema from "./tables";
            import { defineRelations } from "drizzle-orm";
            export const relations = defineRelations(schema, (r) => ({
              users: {
                posts: r.many.posts(),
                groups: r.many.groups({
                  from: r.users.id.through(r.members.userId),
                  to: r.groups.id.through(r.members.groupId),
                }),
              },
              posts: { author: r.one.users({ from: r.posts.authorId, to: r.users.id }) },
            }));''', tables__ts='''
            import { pgTable, integer } from "drizzle-orm/pg-core";
            export const users = pgTable("users", { id: integer().primaryKey() });
            export const groups = pgTable("groups", { id: integer().primaryKey() });
            export const posts = pgTable("posts", { id: integer().primaryKey(), authorId: integer("author_id") });
            export const members = pgTable("members", { userId: integer("user_id"), groupId: integer("group_id") });''')
        self.assertEqual(warnings, [])
        self.assertEqual(keys(tables['posts']), {('belongs_to', 'author', 'users', 'author_id')})
        self.assertEqual(keys(tables['users']), {('has_many', 'posts', 'posts', None),
                                                ('has_and_belongs_to_many', 'groups', 'groups', None)})
        self.assertEqual(tables['users']['associations'][1]['through'], 'members')


class Unreadable(unittest.TestCase):
    def test_what_is_skipped_is_reported(self):
        tables, warnings = parse('''
            import { pgTable, text } from "drizzle-orm/pg-core";
            import { audit, owner } from "some-package";
            export const a = pgTable("a", {
              id: text().primaryKey(), ...audit, odd: owner(), ref: text().references(() => owner.id),
            });
            export const b = pgTable(process.env.NAME, {});''')
        self.assertEqual(list(columns(tables['a'])), ['id', 'ref'])
        self.assertEqual([w.split(': ', 1)[1] for w in warnings], [
            'columns spread in from outside the project were not read',
            'a.odd: column type not recognized — column skipped',
            'table name is not a constant — table skipped',
            'a.ref: reference not recognized — relation skipped'])

    def test_broken_source_does_not_crash(self):
        source = (FIXTURE / 'db' / 'users.ts').read_text(encoding='utf-8')
        for cut in range(0, len(source), 7):
            erd.TsParser(source[:cut]).block()
            erd.TsParser(source[cut:]).block()


class TypeScript(unittest.TestCase):
    def value(self, source):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'a.ts'
            path.write_text(source, encoding='utf-8')
            project = erd.TsProject(Path(tmp), erd.re.compile(''))
            return project.lookup(project.module(path).scope, 'x')

    def test_values(self):
        for source, expected in (
                ("const x = `a${'b' + 1}c`", 'ab1c'),
                ('const x = f<Map<string, number>>(2); function f<T>(n: T): T { return [n, -3] }', [2, -3]),
                ("enum E { A = 'a', B = 'b' }\nconst x = Object.values(E)", ['a', 'b']),
                ('const y = { a: 1 }; const x = { ...y, "b-c": 2, ["d"]: y.a, e() { return 5 } }.d', 1),
                ('const f = ({ a, b: c } = {}, d = 4) => ({ a, c, d }); const x = f({ a: 1, b: 2 })',
                 {'a': 1, 'c': 2, 'd': 4}),
                ('const x = /[/"]/.test(s) ? 1 : 2; const y = "', 2),
                ('const x = x', None)):
            with self.subTest(source):
                got = self.value(source)
                self.assertEqual(None if got is erd.TS_UNKNOWN else got, expected)


if __name__ == '__main__':
    unittest.main()
