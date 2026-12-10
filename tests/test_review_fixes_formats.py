"""Regression tests for reviewer-reported bugs in the DBML / Mermaid /
PlantUML / Excel format code (src/erdscope/{dbml,mermaid,plantuml,exporters}.py).

Run from the repository root:
    python3 -m unittest tests.test_review_fixes_formats -v
"""
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
import xml.dom.minidom
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)


def _parse(text):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'schema.dbml'
        path.write_text(text, encoding='utf-8')
        result = erd.dbml_provider(path, given='schema.dbml')
    return result['tables'], result['warnings']


def _col(name, type_='integer', nullable=False, **extra):
    c = {'name': name, 'type': type_, 'nullable': nullable}
    c.update(extra)
    return c


def _roundtrip(tables):
    return _parse(erd.render_dbml({'tables': tables}))


class TestDbmlRefSettings(unittest.TestCase):
    BASE = '''
Table users {
  id integer [pk]
}
Table posts {
  id integer [pk]
  user_id integer
}
'''

    def _assoc(self, ref_line):
        tables, warnings = _parse(self.BASE + ref_line + '\n')
        self.assertEqual(warnings, [])
        return tables['posts']['associations']

    def test_standalone_ref_with_delete_setting(self):
        a = self._assoc('Ref: posts.user_id > users.id [delete: cascade]')
        self.assertEqual([x['target'] for x in a], ['users'])

    def test_standalone_ref_with_two_settings(self):
        a = self._assoc('Ref: posts.user_id > users.id [delete: cascade, update: no action]')
        self.assertEqual([x['target'] for x in a], ['users'])

    def test_block_ref_with_settings(self):
        tables, warnings = _parse(
            self.BASE + 'Ref {\n  posts.user_id > users.id [delete: cascade]\n}\n')
        self.assertEqual(warnings, [])
        self.assertEqual(len(tables['posts']['associations']), 1)


class TestDbmlQuoteAwareSettings(unittest.TestCase):
    def test_bracket_in_column_note(self):
        tables, warnings = _parse("Table t {\n  id integer [pk, note: 'see [docs]']\n}\n")
        self.assertEqual(warnings, [])
        col = tables['t']['columns'][0]
        self.assertEqual(col['sql_type'], 'integer')
        self.assertEqual(tables['t']['primary_key'], 'id')
        self.assertEqual(col['comment'], 'see [docs]')

    def test_array_type_without_settings(self):
        tables, warnings = _parse('Table t {\n  tags text[]\n  n int[3] [not null]\n}\n')
        self.assertEqual(warnings, [])
        cols = tables['t']['columns']
        self.assertEqual(cols[0]['sql_type'], 'text[]')
        self.assertEqual(cols[1]['sql_type'], 'int[3]')
        self.assertFalse(cols[1]['nullable'])

    def test_array_type_with_settings(self):
        tables, _ = _parse('Table t {\n  tags text[] [pk]\n}\n')
        self.assertEqual(tables['t']['columns'][0]['sql_type'], 'text[]')
        self.assertEqual(tables['t']['primary_key'], 'tags')

    def test_index_note_with_bracket(self):
        tables, warnings = _parse(
            "Table t {\n  a int\n  indexes {\n    a [unique, note: 'x [y]']\n  }\n}\n")
        self.assertEqual(warnings, [])
        self.assertTrue(tables['t']['indexes'][0]['unique'])


class TestDbmlEscapeRoundTrip(unittest.TestCase):
    def test_quote_in_column_name(self):
        t = {'t': {'columns': [_col('a"b', primary=True), _col('x')], 'indexes': [],
                   'associations': []}}
        tables, warnings = _roundtrip(t)
        self.assertEqual(warnings, [])
        self.assertEqual([c['name'] for c in tables['t']['columns']], ['a"b', 'x'])

    def test_backslash_default_and_note(self):
        t = {'t': {'columns': [_col('p', default='C:\\'), _col('q')],
                   'indexes': [], 'associations': [], 'comment': 'dir C:\\'}}
        text = erd.render_dbml({'tables': t})
        self.assertIn("'C:\\\\'", text)
        tables, warnings = _parse(text)
        self.assertEqual(warnings, [])
        self.assertEqual(tables['t']['columns'][0]['default'], 'C:\\')
        self.assertEqual(tables['t']['comment'], 'dir C:\\')

    def test_multiline_note_with_triple_quote(self):
        note = "line1\nhas ''' inside\nline3"
        t = {'t': {'columns': [_col('id')], 'indexes': [], 'associations': [],
                   'comment': note}}
        tables, warnings = _roundtrip(t)
        self.assertEqual(warnings, [])
        self.assertEqual(tables['t']['comment'], note)

    def test_multiline_note_plain_still_triple_quoted(self):
        t = {'t': {'columns': [_col('id')], 'indexes': [], 'associations': [],
                   'comment': 'a\nb'}}
        text = erd.render_dbml({'tables': t})
        self.assertIn("'''a\nb'''", text)

    def test_type_with_space_is_quoted_and_roundtrips(self):
        t = {'t': {'columns': [_col('a', sql_type='int unsigned'),
                               _col('b', sql_type='timestamp with time zone'),
                               _col('c', sql_type='decimal(10, 2)')],
                   'indexes': [], 'associations': []}}
        text = erd.render_dbml({'tables': t})
        self.assertIn('"int unsigned"', text)
        self.assertIn('"timestamp with time zone"', text)
        self.assertNotIn('"decimal', text)
        tables, warnings = _parse(text)
        self.assertEqual(warnings, [])
        self.assertEqual([c['sql_type'] for c in tables['t']['columns']],
                         ['int unsigned', 'timestamp with time zone', 'decimal(10, 2)'])


class TestExcelFixes(unittest.TestCase):
    def _sheet_names(self, xlsx):
        with zipfile.ZipFile(xlsx) as z:
            wb = z.read('xl/workbook.xml').decode('utf-8')
            for name in z.namelist():
                if name.endswith('.xml'):
                    xml.dom.minidom.parseString(z.read(name))
        return re.findall(r'<sheet name="([^"]+)"', wb)

    def test_unnamed_index_does_not_crash_excel(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 's.dbml').write_text(
                'Table t {\n  code varchar [unique]\n  x int\n}\n', encoding='utf-8')
            (Path(tmp) / 'c.json').write_text(json.dumps(
                {'sources': [{'id': 'd', 'type': 'dbml', 'path': 's.dbml'}]}), encoding='utf-8')
            old_argv, old_cwd = sys.argv, os.getcwd()
            try:
                os.chdir(tmp)
                sys.argv = ['erd.py', '--config', 'c.json', '--no-html', '--excel', 'x.xlsx']
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    erd.main()
            finally:
                sys.argv = old_argv
                os.chdir(old_cwd)
            self.assertTrue((Path(tmp) / 'x.xlsx').exists())

    def _tables(self, *names):
        return {n: {'columns': [{'name': 'id', 'type': 'integer', 'nullable': False,
                                 'primary': True}],
                    'indexes': [], 'associations': []} for n in names}

    def test_table_named_notes_does_not_collide(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / 'x.xlsx')
            notes = [{'id': 'n1', 'scope': 'global', 'text': 'hi'}]
            groups = [{'id': 'g1', 'tables': ['groups']}]
            erd.write_excel(self._tables('notes', 'groups'), out, 't',
                            notes=notes, groups=groups)
            names = self._sheet_names(out)
        lowered = [n.lower() for n in names]
        self.assertEqual(len(lowered), len(set(lowered)), names)
        self.assertEqual(len(names), 5)

    def test_control_chars_stripped(self):
        self.assertEqual(erd._xml('a\x00b\x0bc\x1fd\te\nf'), 'abcd\te\nf')
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / 'x.xlsx')
            t = self._tables('t')
            t['t']['comment'] = 'bad\x01char'
            erd.write_excel(t, out, 'ti')
            self._sheet_names(out)  # parses every part as XML


class TestPlantumlAliases(unittest.TestCase):
    def _render(self, names, comments=None):
        tables = {n: {'columns': [_col('id', primary=True)], 'indexes': [], 'associations': [],
                      'comment': (comments or {}).get(n)} for n in names}
        return erd.render_plantuml({'tables': tables})

    def test_cjk_names_get_distinct_aliases(self):
        text = self._render(['顧客', '注文'])
        aliases = re.findall(r'as (\w+) \{', text)
        self.assertEqual(len(aliases), 2)
        self.assertEqual(len(set(aliases)), 2)
        self.assertTrue(all(a.strip('_') for a in aliases))

    def test_sanitized_collision(self):
        text = self._render(['user-roles', 'user_roles'])
        self.assertIn('entity user_roles {', text)
        self.assertIn('as user_roles_2 {', text)

    def test_aliases_are_deterministic(self):
        names = ['顧客', '注文', 'a-b', 'a_b']
        self.assertEqual(self._render(names), self._render(list(reversed(names))))

    def test_relationship_uses_unique_aliases(self):
        tables = {
            '顧客': {'columns': [_col('id', primary=True)], 'indexes': [], 'associations': []},
            '注文': {'columns': [_col('id', primary=True), _col('c_id')], 'indexes': [],
                   'associations': [{'type': 'belongs_to', 'name': 'c', 'target': '顧客',
                                     'foreign_key': 'c_id'}]}}
        text = erd.render_plantuml({'tables': tables})
        rel = [l for l in text.splitlines() if '--' in l and ' : ' in l or '||--' in l or '}o--' in l]
        self.assertEqual(len(rel), 1, text)
        a, b = rel[0].split()[0], rel[0].split()[2]
        self.assertNotEqual(a, b)

    def test_multiline_comment_collapsed(self):
        text = self._render(['a-b'], {'a-b': 'line1\nline2'})
        entity = [l for l in text.splitlines() if l.startswith('entity "')]
        self.assertEqual(len(entity), 1)
        self.assertIn('line1 line2', entity[0])


class TestSharedEdgeHelpers(unittest.TestCase):
    def test_duplicates_removed(self):
        self.assertTrue(hasattr(erd, '_er_display_edges'))
        self.assertFalse(hasattr(erd, '_puml_display_edges'))
        self.assertFalse(hasattr(erd, '_puml_edge_card'))


if __name__ == '__main__':
    unittest.main()
