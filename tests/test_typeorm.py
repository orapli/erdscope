"""TypeORM entities (src/erdscope/frameworks/typeorm.py)."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)

IMPORT = "import * as orm from 'typeorm';\n" \
         "import { Entity, Column, PrimaryColumn, PrimaryGeneratedColumn, CreateDateColumn, ManyToOne, OneToOne,\n" \
         "  OneToMany, ManyToMany, JoinColumn, JoinTable, Index, Unique, ChildEntity, TableInheritance } from 'typeorm';\n"


def parse(**files):
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in files.items():
            (Path(tmp) / f'{name.replace("_", "-")}.ts').write_text(IMPORT + text, encoding='utf-8')
        return erd.parse_typeorm(Path(tmp))


def columns(table):
    return {c['name']: c for c in table['columns']}


def keys(table):
    return {(a['type'], a['name'], a['target'], a.get('foreign_key')) for a in table['associations']}


class Columns(unittest.TestCase):
    def test_types_from_options_and_annotations(self):
        tables, warnings = parse(user='''
            enum Role { Admin = 'admin', Member = 'member' }
            @Entity()
            export class AppUser {
              @PrimaryGeneratedColumn('uuid') id: string;
              @Column() name: string;
              @Column({ nullable: true }) age: number | null;
              @Column('varchar', { length: 80, unique: true, name: 'mail' }) email: string;
              @Column({ type: 'enum', enum: Role, default: Role.Member }) role: Role;
              @Column({ type: 'decimal', precision: 10, scale: 2, comment: 'yen' }) fee: string;
              @Column({ type: 'text', array: true, default: [] }) tags: string[];
              @Column({ default: false }) active: boolean;
              @CreateDateColumn() createdAt: Date;
              notAColumn: string;
              get label() { return this.name; }
            }''')
        self.assertEqual(warnings, [])
        table = tables['app_user']
        cols = columns(table)
        self.assertEqual(list(cols), ['id', 'name', 'age', 'mail', 'role', 'fee', 'tags', 'active', 'createdAt'])
        self.assertEqual(table['primary_key'], 'id')
        self.assertEqual((cols['name']['type'], cols['name']['nullable']), ('string', False))
        self.assertTrue(cols['age']['nullable'])
        self.assertEqual(cols['mail']['sql_type'], 'varchar(80)')
        self.assertEqual((cols['role']['values'], cols['role']['default']), (['admin', 'member'], 'member'))
        self.assertEqual((cols['fee']['sql_type'], cols['fee']['comment']), ('decimal(10, 2)', 'yen'))
        self.assertEqual(cols['tags']['type'], 'text[]')
        self.assertEqual(cols['active']['default'], 'false')
        self.assertEqual(cols['createdAt']['type'], 'datetime')
        self.assertEqual([(i['columns'], i['unique']) for i in table['indexes']], [(['mail'], True)])
        erd.validate_tables_ir(tables, require_complete=True)

    def test_base_classes_embedded_and_custom_decorators(self):
        tables, warnings = parse(base='''
            export function Money(options = {}) { return Column({ ...options, type: 'bigint' }); }
            export abstract class Base { @PrimaryGeneratedColumn() id: number; }
            export function WithDates(Parent) {
              class Derived extends Parent { @CreateDateColumn() createdAt: Date; }
              return Derived;
            }
            export class Address { @Column() city: string; }''', shop='''
            import { Base, WithDates, Address, Money } from './base';
            @Entity({ name: 'shops', schema: 'sales' })
            export class Shop extends WithDates(Base) {
              @Money({ nullable: true }) balance: string;
              @Column(() => Address) home: Address;
              @Column(() => Address, { prefix: false }) work: Address;
            }''')
        self.assertEqual((warnings, list(tables)), ([], ['sales.shops']))
        cols = columns(tables['sales.shops'])
        self.assertEqual(list(cols), ['id', 'createdAt', 'balance', 'homeCity', 'city'])
        self.assertEqual((cols['balance']['type'], cols['balance']['nullable']), ('bigint', True))

    def test_children_share_the_parent_table(self):
        tables, _ = parse(content='''
            @Entity() @TableInheritance({ column: 'type' })
            export class Content { @PrimaryColumn() id: string; @Column() title: string; }''', photo='''
            import { Content } from './content';
            @ChildEntity() export class Photo extends Content { @Column() size: number; }''', like='''
            import { Photo } from './photo';
            @Entity() export class Like { @PrimaryColumn() id: string; @ManyToOne(() => Photo) photo: Photo; }''')
        self.assertEqual(set(tables), {'content', 'like'})
        self.assertTrue(columns(tables['content'])['size']['nullable'])
        self.assertEqual(keys(tables['like']), {('belongs_to', 'photo', 'content', 'photoId')})

    def test_snake_naming_strategy(self):
        tables, _ = parse(source='''
            export const source = new orm.DataSource({ namingStrategy: new SnakeNamingStrategy() });''', user='''
            @Entity('users') export class User {
              @PrimaryColumn() id: string; @Column() firstName: string; @ManyToOne('User') invitedBy: User; }''')
        self.assertEqual(list(columns(tables['users'])), ['id', 'first_name', 'invited_by_id'])


class Relations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tables, cls.warnings = parse(user='''
            import { Post } from './post';
            @Entity('users') export class User {
              @PrimaryGeneratedColumn('uuid') id: string;
              @OneToMany(() => Post, (p) => p.author) posts: Post[];
              @OneToOne(() => Profile, (p) => p.user) profile: Profile;
            }
            @Entity('profiles') export class Profile {
              @PrimaryColumn('uuid') userId: string;
              @OneToOne(() => User, (u) => u.profile) @JoinColumn({ name: 'userId' }) user: User;
            }''', post='''
            import { User } from './user';
            @Entity('posts')
            @Index('ix_author_day', ['author', 'day'])
            @Unique(['slug'])
            @Index((p: Post) => [p.day, p.slug])
            export class Post {
              @PrimaryGeneratedColumn() id: number;
              @ManyToOne(() => User, (u) => u.posts, { nullable: false }) author: User;
              @ManyToOne(() => User) @JoinColumn({ name: 'reviewed_by' }) reviewer: User;
              @Column() slug: string;
              @Index() @Column({ type: 'date' }) day: string;
              @ManyToMany(() => Tag) @JoinTable({ name: 'post_tags' }) tags: Tag[];
              @ManyToOne(() => Missing) lost: any;
            }
            @Entity('tags') export class Tag { @PrimaryColumn() id: number; }''')

    def test_foreign_keys(self):
        cols = columns(self.tables['posts'])
        self.assertEqual((cols['authorId']['type'], cols['authorId']['nullable']), ('uuid', False))
        self.assertTrue(cols['reviewed_by']['nullable'])
        self.assertEqual(keys(self.tables['posts']), {
            ('belongs_to', 'author', 'users', 'authorId'), ('belongs_to', 'reviewer', 'users', 'reviewed_by'),
            ('has_and_belongs_to_many', 'tags', 'tags', None)})
        self.assertEqual(next(a['through'] for a in self.tables['posts']['associations'] if 'through' in a),
                         'post_tags')
        self.assertEqual(keys(self.tables['users']), {
            ('has_many', 'posts', 'posts', None), ('has_one', 'profile', 'profiles', None)})
        self.assertEqual(keys(self.tables['profiles']), {('has_one', 'user', 'users', 'userId')})

    def test_unknown_target_is_reported(self):
        self.assertEqual(len(self.warnings), 1)
        self.assertRegex(self.warnings[0], r'^post\.ts:\d+: Post\.lost: related entity not recognized')

    def test_indexes(self):
        self.assertEqual({(tuple(i['columns']), i['unique']) for i in self.tables['posts']['indexes']},
                         {(('authorId', 'day'), False), (('slug',), True), (('day',), False),
                          (('day', 'slug'), False)})


class Detection(unittest.TestCase):
    def test_overlay(self):
        def detect(text):
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / 'a.ts').write_text(text, encoding='utf-8')
                return erd.TypeormOverlay().detect(Path(tmp))
        self.assertTrue(detect("import { Entity } from 'typeorm';\n@Entity() class A {}"))
        self.assertTrue(detect("import { Entity } from '@n8n/typeorm';\n@Entity() class A {}"))
        self.assertFalse(detect("import { Entity } from '@mikro-orm/core';\n@Entity() class A {}"))


if __name__ == '__main__':
    unittest.main()
