"""--diff-format markdown: the report a pull request comment is made of."""
import importlib.util
import json
import re
import unittest

try:
    from tests.test_diff_html import Base, ROOT, run
except ImportError:
    from test_diff_html import Base, ROOT, run

spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)


def table(*columns, **more):
    return {'columns': [{'name': c, 'type': 'string'} if isinstance(c, str) else c for c in columns],
            'indexes': [], 'associations': [], **more}


def render(old, new):
    old, new = (erd.canonical_schema(t, None, None) for t in (old, new))
    diff = erd.schema_diff(new, old)
    return erd.render_diff_markdown(diff, erd.diff_viewer_tables(
        erd.serialize_for_viewer(new['tables']), erd.serialize_for_viewer(old['tables']), new, old, diff))


class TestCli(Base):
    def test_report(self):
        code, out, _ = run('demo', '--diff', self.dir / 'old.json', '--diff-format', 'markdown')
        self.assertEqual(code, 1)
        self.assertIn('**1 table added, 1 table removed, 2 tables changed**', out)
        for line in ('t4["🟢 reviews (added)"] {', 'string email "🟢 added"',
                     't5 ||..o{ t1 : "🔴 removed user_id"', 't0 ||--o{ t2 : "🟢 added address_id"',
                     't3["products"]',  # context only: no columns
                     '  - 🔴 index on `state` removed', '- 🔴 **`old_carts`** removed, 1 column: `user_id`'):
            self.assertIn(line, out)

    def test_same_schema(self):
        self.assertEqual(run('demo', '--diff', self.dir / 'same.json', '--diff-format', 'markdown')[:2],
                         (0, 'No schema differences.\n'))

    def test_notes_only_difference_has_no_diagram(self):
        doc = json.loads((self.dir / 'same.json').read_text(encoding='utf-8'))
        doc['schema']['notes'] = [{'id': 'n', 'scope': 'global', 'text': 'x'}]
        (self.dir / 'notes.json').write_text(json.dumps(doc), encoding='utf-8')
        _, out, _ = run('demo', '--diff', self.dir / 'notes.json', '--diff-format', 'markdown')
        self.assertIn('**1 note changed**', out)
        self.assertNotIn('mermaid', out)


class TestRendering(unittest.TestCase):
    def test_unchanged_columns_are_left_out_of_a_changed_table(self):
        out = render({'t': table({'name': 'id', 'type': 'integer', 'primary': True}, 'a', 'b')},
                     {'t': table({'name': 'id', 'type': 'integer', 'primary': True}, 'a',
                                 {'name': 'b', 'type': 'text', 'nullable': True})})
        chart = out.split('```')[1]
        self.assertIn('integer id PK', chart)
        self.assertIn('text b "🟡 string → text, now nullable"', chart)
        self.assertNotIn(' a', chart)

    def test_names_cannot_break_out(self):
        nasty = '@org/team `x` ```\n# h <img src=x> "]; %%{init: {}}%% [l](http://e)'
        out = render({}, {nasty: table(nasty, '顧客名')})
        chart = re.search(r'```mermaid\n(.*?)\n```\n', out, re.S).group(1)
        for label in re.findall(r'\["(.*)"\]', chart) + re.findall(r' column "(.*)"', chart):
            self.assertNotRegex(label, r'["`<>%#;{}\\]')
        self.assertIn('顧客名', chart)
        # outside code spans nothing of the name is left in the list
        prose = re.sub(r'(`+)(?!`).*?(?<!`)\1(?!`)', '', out.split('All changes</summary>')[1])
        for part in ('@org', '<img', '](', '# h'):
            self.assertNotIn(part, prose)

    def test_size_stays_below_the_comment_limit(self):
        many = {f'table_{i}': table(*(f'column_with_a_long_name_{j}' for j in range(40))) for i in range(1500)}
        for count in (29, 60, 1500):
            out = render({}, dict(list(many.items())[:count]))
            self.assertLess(len(out), 60000)
            self.assertEqual('```mermaid' in out, count <= 80)
        self.assertRegex(out, r'- … and \d+ more tables')


if __name__ == '__main__':
    unittest.main()
