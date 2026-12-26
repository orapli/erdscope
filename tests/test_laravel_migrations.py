"""Tables from a Laravel app's migrations (src/erdscope/laravel_migrations.py)."""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)

MIGRATION = '''<?php
use App\\Models\\User;
use Illuminate\\Database\\Schema\\Blueprint;
return new class extends Migration {
    %s
    public function up(): void
    {
        %s
    }
    public function down(): void { Schema::dropIfExists('users'); }
};
'''
USERS = '''Schema::create('users', function (Blueprint $table) {
    $table->id();
    $table->string('name', 80)->comment('shown to others');
    $table->string('email')->unique();
    $table->enum('role', ['admin', 'member'])->default('member');
    $table->decimal('balance', total: 10, places: 3)->nullable();
    $table->boolean('active')->default(true);
    $table->rememberToken();
    $table->timestamps();
    $table->softDeletes();
});'''


def project(tmp, *ups, extra='', files=None):
    root = Path(tmp)
    folder = root / 'database' / 'migrations'
    folder.mkdir(parents=True)
    for i, up in enumerate(ups):
        (folder / f'2024_01_{i + 1:02}_000000_step_{i}.php').write_text(MIGRATION % (extra, up), encoding='utf-8')
    for name, text in (files or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding='utf-8')
    return root


def read(*ups, **more):
    with tempfile.TemporaryDirectory() as tmp:
        result = erd.laravel_migrations_provider(project(tmp, *ups, **more))
    erd.validate_provider_result(result, 'test')
    return result['tables'], result['warnings']


def columns(table):
    return {c['name']: c for c in table['columns']}


def indexes(table):
    return {(i['name'], tuple(i['columns']), i['unique']) for i in table['indexes']}


def keys(table):
    return {(a['type'], a['target'], a['foreign_key']) for a in table.get('associations', [])}


class Columns(unittest.TestCase):
    def test_create(self):
        tables, warnings = read(USERS)
        cols = columns(tables['users'])
        self.assertEqual(warnings, [])
        self.assertEqual(list(cols), ['id', 'name', 'email', 'role', 'balance', 'active', 'remember_token',
                                      'created_at', 'updated_at', 'deleted_at'])
        self.assertEqual((cols['id']['type'], cols['id']['extra'], tables['users']['primary_key']),
                         ('bigint', 'auto_increment', 'id'))
        self.assertEqual((cols['name']['sql_type'], cols['name']['comment'], cols['name']['nullable']),
                         ('varchar(80)', 'shown to others', False))
        self.assertEqual((cols['role']['values'], cols['role']['default']), (['admin', 'member'], 'member'))
        self.assertEqual((cols['balance']['sql_type'], cols['balance']['nullable']), ('decimal(10, 3)', True))
        self.assertEqual(cols['active']['default'], 'true')
        self.assertTrue(cols['deleted_at']['nullable'])
        self.assertEqual(indexes(tables['users']), {('users_email_unique', ('email',), True)})

    def test_later_migrations_change_the_table(self):
        tables, warnings = read(USERS, '''
            Schema::table('users', function (Blueprint $table) {
                $table->string('nick')->nullable()->after('name')->index();
                $table->text('name')->change();
                $table->renameColumn('email', 'mail');
                $table->dropColumn(['balance', 'active']);
                $table->dropSoftDeletes();
            });''', '''Schema::rename('users', 'people');''', '''
            if (! Schema::hasColumn('people', 'nick')) {
                Schema::table('people', fn (Blueprint $table) => $table->integer('wrong'));
            }''')
        self.assertEqual((warnings, list(tables)), ([], ['people']))
        self.assertEqual(list(columns(tables['people'])),
                         ['id', 'name', 'nick', 'mail', 'role', 'remember_token', 'created_at', 'updated_at'])
        self.assertEqual(columns(tables['people'])['name']['type'], 'text')
        self.assertEqual(indexes(tables['people']), {('users_email_unique', ('mail',), True),
                                                     ('users_nick_index', ('nick',), False)})

    def test_loops_helpers_constants_and_config(self):
        tables, warnings = read('''
            $prefix = 'log';
            foreach (self::LEVELS as $level => $size) {
                Schema::create("{$prefix}_$level", function (Blueprint $table) use ($size) {
                    $table->id();
                    $table->string('text', $size);
                    $this->owner($table);
                });
            }
            $names = config('permission.table_names');
            Schema::create($names['roles'], function (Blueprint $table) { $table->uuid('id')->primary(); });
            Schema::create(config('missing.name'), function (Blueprint $table) { $table->id(); });''',
                                extra='''private const LEVELS = ['info' => 10, 'error' => 20];
            private function owner(Blueprint $table): void { $table->unsignedBigInteger('owner_id')->nullable(); }''',
                                files={'config/permission.php':
                                       "<?php\nreturn ['table_names' => ['roles' => env('ROLES', 'app_roles')]];"})
        self.assertEqual(set(tables), {'log_info', 'log_error', 'app_roles'})
        self.assertEqual(columns(tables['log_error'])['text']['sql_type'], 'varchar(20)')
        self.assertIn('owner_id', columns(tables['log_info']))
        self.assertEqual(tables['app_roles']['primary_key'], 'id')
        self.assertEqual(len(warnings), 1)
        self.assertRegex(warnings[0], r'^2024_01_01_000000_step_0\.php:\d+: Schema::create\(\) on a table name')


class Keys(unittest.TestCase):
    POSTS = '''Schema::create('posts', function (Blueprint $table) {
        $table->ulid('id')->primary();
        $table->foreignId('user_id')->constrained()->cascadeOnDelete();
        $table->foreignIdFor(User::class, 'editor_id')->nullable()->constrained();
        $table->unsignedBigInteger('approver')->nullable();
        $table->foreign('approver')->references('id')->on('users');
        $table->foreignUlid('parent_id')->nullable()->constrained(table: 'posts', indexName: 'up');
        $table->morphs('source');
        $table->unique(['user_id', 'approver'], 'one_each');
    });
    Schema::create('profiles', function (Blueprint $table) {
        $table->foreignId('user_id')->primary()->constrained();
    });'''

    def test_foreign_keys(self):
        tables, warnings = read(USERS, self.POSTS)
        self.assertEqual(warnings, [])
        self.assertEqual(keys(tables['posts']), {
            ('belongs_to', 'users', 'user_id'), ('belongs_to', 'users', 'editor_id'),
            ('belongs_to', 'users', 'approver'), ('belongs_to', 'posts', 'parent_id')})
        self.assertEqual(keys(tables['profiles']), {('has_one', 'users', 'user_id')})
        self.assertEqual(columns(tables['posts'])['editor_id']['type'], 'bigint')
        self.assertIn(('posts_source_type_source_id_index', ('source_type', 'source_id'), False),
                      indexes(tables['posts']))
        # InnoDB indexes a foreign key itself, unless an index already starts with it
        names = {i[0] for i in indexes(tables['posts'])}
        self.assertTrue({'posts_editor_id_foreign', 'up'} <= names)
        self.assertNotIn('posts_user_id_foreign', names)

    def test_postgres_has_no_implicit_index(self):
        tables, _ = read(USERS, self.POSTS, files={'.env.example': 'DB_CONNECTION=pgsql\n'})
        self.assertNotIn('posts_editor_id_foreign', {i[0] for i in indexes(tables['posts'])})

    def test_dropped_and_unknown(self):
        tables, warnings = read(USERS, self.POSTS, '''
            Schema::table('posts', function (Blueprint $table) {
                $table->dropForeign(['user_id']);
                $table->dropConstrainedForeignId('editor_id');
                $table->dropForeign('up');
                $table->foreignId('team_id')->constrained();
            });''')
        self.assertEqual(keys(tables['posts']), {('belongs_to', 'users', 'approver')})
        self.assertNotIn('editor_id', columns(tables['posts']))
        self.assertEqual(len(warnings), 1)
        self.assertIn("references unknown table 'teams'", warnings[0])

    def test_model_with_its_own_table_name(self):
        tables, _ = read(USERS.replace("'users'", "'members'"), '''
            Schema::create('posts', function (Blueprint $table) {
                $table->foreignIdFor(User::class)->constrained(); });''',
                         files={'app/Models/User.php': "<?php\nclass User extends Model {\n"
                                                       "protected $table = 'members'; }"})
        self.assertEqual(keys(tables['posts']), {('belongs_to', 'members', 'user_id')})


class Project(unittest.TestCase):
    MODELS = {'app/Models/User.php': '''<?php
        class User extends Model {
            public function comments() { return $this->hasManyThrough(Comment::class, Post::class); }
            public function posts() { return $this->hasMany(Post::class); }
        }''', 'app/Models/Post.php': '''<?php
        class Post extends Model { public function writer() { return $this->belongsTo(User::class, 'user_id'); } }''',
              'app/Models/Comment.php': '<?php class Comment extends Model {}'}
    UPS = (USERS, '''Schema::create('posts', function (Blueprint $table) { $table->id();
        $table->foreignId('user_id')->constrained(); });
        Schema::create('comments', function (Blueprint $table) { $table->id();
        $table->foreignId('post_id')->constrained(); });''')

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, 'argv', ['erdscope', *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            erd.main()
        return json.loads(out.getvalue()), err.getvalue()

    def test_models_and_migrations_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp, *self.UPS, files=self.MODELS)
            for given in (root, root / 'app' / 'Models'):
                data, err = self.run_cli('--models', str(given), '--no-html', '--emit-json', '-')
                self.assertIn('Merged laravel.migrations tables from', err)
                self.assertEqual(len(data['schema']['tables']['users']['columns']), 10)
                self.assertEqual([a['name'] for a in data['schema']['tables']['posts']['associations']], ['writer'])
                through = [a for a in data['schema']['tables']['users']['associations'] if a['name'] == 'comments']
                self.assertEqual(through[0]['through'], 'posts')

    def test_a_database_or_typed_source_replaces_the_migrations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp, *self.UPS, files={**self.MODELS, 'old.sql': 'CREATE TABLE users (id int);'})
            data, err = self.run_cli(str(root / 'old.sql'), '--models', str(root), '--no-html', '--emit-json', '-')
        self.assertNotIn('laravel.migrations', err)
        self.assertEqual(len(data['schema']['tables']['users']['columns']), 1)

    def test_squashed_dump_is_the_starting_point(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = project(tmp, *self.UPS, 'Schema::table("teams", function ($table) { $table->text("motto"); });', files={
                'database/schema/mysql-schema.sql': "CREATE TABLE `teams` (`id` bigint NOT NULL, PRIMARY KEY (`id`));\n"
                "CREATE TABLE `migrations` (`id` int);\n"
                "INSERT INTO `migrations` VALUES (1,'2024_01_01_000000_step_0',1);"})
            result = erd.laravel_migrations_provider(root / 'database' / 'migrations')
        self.assertEqual(set(result['tables']), {'teams', 'posts', 'comments'})
        self.assertEqual(list(columns(result['tables']['teams'])), ['id', 'motto'])


if __name__ == '__main__':
    unittest.main()
