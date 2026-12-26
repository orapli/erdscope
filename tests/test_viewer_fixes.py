import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import importlib.util
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent
VIEWER = ROOT / 'src' / 'erdscope' / 'viewer.html'
_spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(erd)


def _build_html(tmp):
    tables = erd.mysql_ir([('users', '')], [('users', 'id', 'int', 'int', 'NO', 'PRI', '', '', '')], [], [])
    out = pathlib.Path(tmp) / 'out.html'
    args = SimpleNamespace(output=str(out), models=None, excel=None, max_rows=15, only=None, exclude=None, infer_fk=False)
    erd._finish(tables, args, 'fixes_test', groups=[], notes=[], groups_label='test')
    return out

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const html = fs.readFileSync(process.argv[2], 'utf-8');
const scriptContent = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const erdDataEl = { textContent: html.match(/id="erd-data">([^]*?)<\/script>/)[1] };
const dummy = { options: [], style: {}, addEventListener(){}, removeEventListener(){}, querySelectorAll: () => [], querySelector: () => null,
  classList: { add(){}, remove(){}, toggle(){}, contains: () => false }, setAttribute(){}, getAttribute: () => null,
  insertBefore(){}, appendChild: () => ({}), getBoundingClientRect: () => ({ width: 1000, height: 800, left: 0, top: 0, right: 1000, bottom: 800 }),
  getBBox: () => ({ width: 100, height: 20, x: 0, y: 0 }) };
const doc = { title: 'T', body: dummy, getElementById: id => id === 'erd-data' ? { textContent: erdDataEl.textContent } : dummy, querySelectorAll: () => [], addEventListener(){},
  createElement: () => dummy, createElementNS: () => dummy, documentElement: { outerHTML: html.replace(/(id="erd-data">)[^]*?(<\/script>)/, '$1$2') } };
const win = { addEventListener(){}, removeEventListener(){} };
const ctx = vm.createContext({ navigator: {}, matchMedia: () => ({ matches: false, addEventListener: () => {} }), document: doc, window: win, location: { href: '', search: '', hash: '' },
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} }, requestAnimationFrame: cb => cb(),
  clearTimeout(){}, setTimeout(){}, console });
vm.runInContext(scriptContent, ctx);
const out = vm.runInContext(process.argv[3], ctx);
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which('node'), 'node not available')
class TestViewerFixes(unittest.TestCase):
    def run_js(self, expr):
        with tempfile.TemporaryDirectory() as d:
            h = pathlib.Path(d) / 'h.js'
            h.write_text(HARNESS, encoding='utf-8')
            page = _build_html(d)
            proc = subprocess.run(['node', str(h), str(page), expr], capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_export_data_survives_dollar_replacement_patterns(self):
        res = self.run_js(r"""(() => {
          const t = Object.keys(DATA.tables)[0];
          DATA.tables[t].comment = "price uses $$ quoting; currency $'000 $& $` __DATA_JSON__";
          const out = generateUpdatedHTMLSource();
          const m = out.match(/id="erd-data">([\s\S]*?)<\/script>/);
          return { ok: JSON.stringify(JSON.parse(m[1])) === JSON.stringify(DATA) };
        })()""")
        self.assertTrue(res['ok'])

    def test_dead_isconfigdirty_replace_removed(self):
        self.assertNotIn('let isConfigDirty = true;', VIEWER.read_text(encoding='utf-8'))

    def test_safe_json_defined_once(self):
        self.assertEqual(VIEWER.read_text(encoding='utf-8').count('function safeJsonForScript('), 1)

    SETUP = r"""
      DATA.tables.users = {name:'users', columns:[{name:'id',type:'int',primary:true},{name:'email',type:'text'}], associations:[], fk_columns:[]};
      DATA.tables.posts = {name:'posts', columns:[{name:'id',type:'int',primary:true},{name:'user_id',type:'int'}], associations:[{foreign_key:'user_id',target:'users'}], fk_columns:['user_id']};
      NOTES.length = 0; NOTES.push({id:'t1', scope:'table', table:'users', text:'TABLE NOTE'});
    """

    def test_non_fk_column_note_cannot_overwrite_table_note(self):
        res = self.run_js("(() => {" + self.SETUP + r"""
          const c = { innerHTML: '', querySelectorAll: () => [] };
          const g = new SchemaGrid(c); g.activeTab = 'columns'; g.filterScope = 'all'; g.render();
          const hasCtl = /data-grid-table="users" data-grid-column="(id|email)"/.test(c.innerHTML);
          saveGridNote('table', 'users', 'email', 'clobber', '');
          return { hasCtl, notes: NOTES.map(n => n.text) };
        })()""")
        self.assertFalse(res['hasCtl'])
        self.assertEqual(res['notes'], ['TABLE NOTE'])

    def test_fk_column_still_editable(self):
        res = self.run_js("(() => {" + self.SETUP + r"""
          const c = { innerHTML: '', querySelectorAll: () => [] };
          const g = new SchemaGrid(c); g.activeTab = 'columns'; g.filterScope = 'all'; g.render();
          saveGridNote('relation', 'posts', 'user_id', 'fk note', '');
          return { ctl: c.innerHTML.includes('data-grid-table="posts" data-grid-column="user_id"'), notes: NOTES.map(n => n.text) };
        })()""")
        self.assertTrue(res['ctl'])
        self.assertEqual(res['notes'], ['TABLE NOTE', 'fk note'])

    def test_read_only_grid_renders_no_edit_controls(self):
        res = self.run_js("(() => {" + self.SETUP + r"""
          const out = [];
          for (const tab of ['tables', 'columns']) {
            const c = { innerHTML: '', querySelectorAll: () => [] };
            const g = new SchemaGrid(c, { readOnly: true }); g.activeTab = tab; g.filterScope = 'all'; g.render();
            out.push(c.innerHTML);
          }
          return { edit: out.some(h => h.includes('data-grid-act') || h.includes('grid-note-btn')), shows: out[0].includes('TABLE NOTE') };
        })()""")
        self.assertFalse(res['edit'])
        self.assertTrue(res['shows'])

    def test_escape_in_inline_note_editor_stops_propagation(self):
        res = self.run_js("(() => {" + self.SETUP + r"""
          let click, keydown;
          const ta = { value: '', focus(){}, setSelectionRange(){}, addEventListener: (t, f) => { if (t === 'keydown') keydown = f; } };
          const cell = { innerHTML: '', getAttribute: k => ({ 'data-grid-scope': 'table', 'data-grid-table': 'users', 'data-grid-nid': 't1' })[k] || null,
            querySelector: s => s === '.grid-inline-textarea' ? ta : { addEventListener(){} } };
          const el = { addEventListener: (t, f) => { click = f; }, closest: () => cell, getAttribute: () => 'edit' };
          const c = { innerHTML: '', querySelectorAll: s => s === '[data-grid-act]' ? [el] : [] };
          const g = new SchemaGrid(c); g.bindNoteEvents();
          click({ stopPropagation(){} });
          const ev = { key: 'Escape', stopped: false, preventDefault(){}, stopPropagation(){ this.stopped = true; } };
          keydown(ev);
          return { stopped: ev.stopped };
        })()""")
        self.assertTrue(res['stopped'])


if __name__ == '__main__':
    unittest.main()
