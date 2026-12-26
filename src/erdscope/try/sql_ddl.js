// The browser page's SQL reader: a port of src/erdscope/sql_ddl.py, function by
// function and in the same order. Change both together; the reasons behind each
// rule are written down there. tests/test_sql_input.py checks that both give the
// same result for every file in tests/fixture_sql/.
//
// SQL_RULES (word lists, types) comes from the Python side at build time.
function createSqlReader(SQL_RULES) {
  'use strict';
  const {types, aliases, serial, stop, keep, alterVerbs, irregular} = SQL_RULES;
  const own = (map, key) => Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined;
  const HIGH = '\\u00a1-\\u1fff\\u2010-\\u2027\\u2030-\\u2fff\\u3001-\\ufefe\\uff00-\\uffff';
  const MYSQL_RE = /(?:^|[\s(,.])`[^`\n]+`|\bENGINE\s*=|\bAUTO_INCREMENT\b/i;
  const LINE_RE = /(?:(?:GO|DELIMITER[^\n]*|\/)[ \t]*(?=\r?\n|$)|\\[^\n]*)/iy;
  const COPY_END_RE = /\n\\\./g;
  const NEXT_WORD_RE = /\s+(\w+)/y;
  const KINDS = ['skip', 'estr', 'str', 'dollar', 'qid', 'word', 'num', 'punct'];

  function tokenRe(mysql) {
    const string = mysql ? "'[^'\\\\]*(?:(?:\\\\[\\s\\S]|'')[^'\\\\]*)*'" : "'[^']*(?:''[^']*)*'";
    return new RegExp(
      '(?<skip>[\\s\\ufeff\\u200b]+|--[^\\n]*|/\\*[\\s\\S]*?(?:\\*/|$)' + (mysql ? '|#[^\\n]*' : '') + ')'
      + "|(?<estr>[eE]'[^'\\\\]*(?:(?:\\\\[\\s\\S]|'')[^'\\\\]*)*')"
      + '|(?<str>(?:[nNbBxX]|_[A-Za-z0-9]+[ ]?)?' + string + ')'
      + '|(?<dollar>(?<tag>\\$(?:[A-Za-z_][A-Za-z0-9_]*)?\\$)[\\s\\S]*?\\k<tag>)'
      + '|(?<qid>"[^"]*(?:""[^"]*)*"|`[^`]*(?:``[^`]*)*`|\\[[A-Za-z_' + HIGH + '][^\\]\\n]*\\])'
      + '|(?<word>[A-Za-z_@#' + HIGH + '][A-Za-z0-9_$@#' + HIGH + ']*)'
      + '|(?<num>[0-9]+(?:\\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)'
      + '|(?<punct>::|[\\s\\S])', 'y');
  }

  function matchAt(re, text, pos) { re.lastIndex = pos; return re.exec(text); }

  function unquote(kind, raw, mysql) {
    if (kind === 'qid') {
      const q = raw[raw.length - 1];
      return q === ']' ? raw.slice(1, -1) : raw.slice(1, -1).split(q + q).join(q);
    }
    const body = raw.slice(raw.indexOf("'") + 1, -1);
    if (kind === 'estr' || mysql) {
      return body.replace(/\\([\s\S])|''/g, (_, c) => c === undefined ? "'"
        : own({n: '\n', t: '\t', r: '\r', 0: ''}, c) ?? c);
    }
    return body.split("''").join("'");
  }

  function* statements(text) {
    const mysql = MYSQL_RE.test(text), re = tokenRe(mysql), n = text.length;
    let pos = 0, depth = 0, stmt = [], fresh = true;
    while (pos < n) {
      let m = fresh ? matchAt(LINE_RE, text, pos) : null;
      if (m) {
        pos += m[0].length;
        if (stmt.length) yield stmt;
        stmt = []; depth = 0; fresh = false;
        continue;
      }
      m = matchAt(re, text, pos);
      const kind = KINDS.find(k => m.groups[k] !== undefined), raw = m[0], start = pos;
      pos += raw.length;
      if (kind === 'skip') {
        fresh = fresh || (!'-/#'.includes(raw[0]) && raw.includes('\n'));
        continue;
      }
      if (kind === 'punct' && raw === ';') {
        if (stmt.length && stmt[0].up === 'COPY'
            && stmt.some((t, k) => t.up === 'FROM' && up(stmt, k + 1) === 'STDIN')) {
          m = matchAt(COPY_END_RE, text, pos);
          pos = m ? m.index + m[0].length : n;
        } else if (stmt.length) yield stmt;
        stmt = []; depth = 0; fresh = false;
        continue;
      }
      const word = kind === 'word' ? raw.toUpperCase() : kind === 'punct' ? raw : '';
      const value = ['estr', 'str', 'qid'].includes(kind) ? unquote(kind, raw, mysql) : raw;
      if (fresh && depth === 0 && stmt.length && ['CREATE', 'ALTER', 'INSERT'].includes(word)) {
        const following = matchAt(NEXT_WORD_RE, text, pos), next = following ? following[1].toUpperCase() : '';
        if (word === 'CREATE' || (word === 'ALTER' && next === 'TABLE') || (word === 'INSERT' && next === 'INTO')) {
          yield stmt;
          stmt = [];
        }
      }
      fresh = false;
      if (word === '(') depth++;
      else if (word === ')') depth--;
      if (!stmt.length || keep.includes(stmt[0].up)) {
        stmt.push({kind: kind === 'estr' || kind === 'dollar' ? 'str' : kind, value, up: word, start, end: pos});
      }
    }
    if (stmt.length) yield stmt;
  }

  function split(toks) {
    const parts = [];
    let depth = 0, cur = [];
    for (const t of toks) {
      if (t.up === '(') depth++;
      else if (t.up === ')') depth--;
      if (t.up === ',' && depth === 0) { parts.push(cur); cur = []; }
      else cur.push(t);
    }
    parts.push(cur);
    return parts.filter(p => p.length);
  }

  function close(toks, i) {
    let depth = 0;
    for (let j = i; j < toks.length; j++) {
      if (toks[j].up === '(') depth++;
      else if (toks[j].up === ')' && --depth === 0) return j;
    }
    return toks.length;
  }

  function up(toks, i) { return i >= 0 && i < toks.length ? toks[i].up : ''; }
  function isName(toks, i) { return i >= 0 && i < toks.length && (toks[i].kind === 'word' || toks[i].kind === 'qid'); }
  function isText(tok) { return !!tok && (tok.kind === 'str' || tok.kind === 'qid'); }

  function stops(toks, i) {
    const word = up(toks, i), following = up(toks, i + 1);
    if (word === 'CHARACTER') return following === 'SET';
    if (word === 'WITH') return following !== 'TIME' && following !== 'LOCAL';
    return stop.includes(word);
  }

  function readName(toks, i) {
    if (!(isName(toks, i) || (i < toks.length && toks[i].kind === 'str'))) return [null, i];
    const parts = [toks[i].value];
    i++;
    while (up(toks, i) === '.' && i + 1 < toks.length) {
      if (toks[i + 1].up !== '.') { parts.push(toks[i + 1].value); i += 2; }
      else i++;
    }
    return [{schema: parts.length > 1 ? parts[parts.length - 2] : '', name: parts[parts.length - 1]}, i];
  }

  function skipIf(toks, i, ...words) {
    return words.every((w, k) => up(toks, i + k) === w) ? i + words.length : i;
  }

  function readType(toks, i) {
    let out = '';
    while (i < toks.length && !stops(toks, i)) {
      if (up(toks, i + 1) === '.' && isName(toks, i)) { i += 2; continue; }
      const t = toks[i], end = t.up === '(' ? close(toks, i) : i, low = t.value.toLowerCase();
      if (t.up === '(') {
        out += '(' + split(toks.slice(i + 1, end)).map(part => part.map(x =>
          x.kind === 'str' ? "'" + x.value.split("'").join("''") + "'" : x.value).join(' ')).join(',') + ')';
      } else if (t.kind === 'punct') out += t.value;
      else {
        out += (out && !out.endsWith('[') ? ' ' : '')
          + (t.kind === 'word' || own(types, low) || own(aliases, low) ? low : t.value);
      }
      i = end + 1;
    }
    const base = out.replace(/\((?:[^()']|'[^']*')*\)/g, '')
      .replace(/ (?:unsigned|signed|zerofill|binary)\b/g, '').trim();
    const key = base.toLowerCase();
    return [own(types, key) || own(aliases, key) || base, out, Math.min(i, toks.length)];
  }

  function readDefault(toks, i, text) {
    const start = i;
    i = up(toks, i) === '(' ? close(toks, i) + 1 : i + 1;
    while (i < toks.length && !stops(toks, i)) i = toks[i].up === '(' ? close(toks, i) + 1 : i + 1;
    i = Math.min(i, toks.length);
    let expr = toks.slice(start, i);
    while (expr.length > 2 && expr[0].up === '(' && close(expr, 0) === expr.length - 1) expr = expr.slice(1, -1);
    if (!expr.length || expr[0].up === 'NULL') return ['', i];
    if (isText(expr[0]) && (expr.length === 1 || expr[1].up === '::')) return [expr[0].value, i];
    return [text.slice(expr[0].start, expr[expr.length - 1].end).replace(/\s+/g, ' '), i];
  }

  function indexColumns(toks) {
    const cols = [];
    let whole = true;
    for (const part of split(toks)) {
      const plain = (isName(part, 0) || (part.length === 1 && part[0].kind === 'str'))
        && (part.length === 1 || part[1].kind === 'word'
          || (part[1].up === '(' && part.length > 2 && part[2].kind === 'num'));
      if (plain) cols.push(part[0].value);
      else whole = false;
    }
    return [cols, whole];
  }

  const same = (a, b) => a.toLowerCase() === b.toLowerCase();

  class Reader {
    constructor(text) {
      this.text = text;
      this.tables = [];
      this.byName = new Map();
      this.ignored = new Set();
      this.enums = new Map();
      this.warnings = [];
    }

    warn(tok, code, ...args) {
      let line = 1;
      for (let p = this.text.indexOf('\n'); p >= 0 && p < tok.start; p = this.text.indexOf('\n', p + 1)) line++;
      this.warnings.push({line, code, args});
    }

    find(name, near = '') {
      const schema = name.schema.toLowerCase();
      let found = this.byName.get(name.name.toLowerCase()) || [];
      for (const t of found) if (t.schema.toLowerCase() === (schema || near.toLowerCase())) return t;
      if (schema) found = found.filter(t => !t.schema);
      return found[0] || null;
    }

    addTable(table) {
      this.tables.push(table);
      const key = table.name.toLowerCase();
      if (!this.byName.has(key)) this.byName.set(key, []);
      this.byName.get(key).push(table);
    }

    removeTable(table) {
      this.tables.splice(this.tables.indexOf(table), 1);
      const list = this.byName.get(table.name.toLowerCase());
      list.splice(list.indexOf(table), 1);
    }

    read() {
      for (const toks of statements(this.text)) {
        const verb = toks[0].up;
        if (verb === 'CREATE') this.create(toks);
        else if (verb === 'ALTER' && ['TABLE', 'FOREIGN'].includes(up(toks, 1))) this.alter(toks);
        else if (verb === 'COMMENT' && up(toks, 1) === 'ON') this.comment(toks);
        else if (verb === 'DROP' && up(toks, 1) === 'TABLE') {
          for (const part of split(toks.slice(skipIf(toks, 2, 'IF', 'EXISTS')))) {
            const t = this.find(readName(part, 0)[0] || {schema: '', name: ''});
            if (t) this.removeTable(t);
          }
        }
      }
      return this;
    }

    // ── CREATE ──
    create(toks) {
      let i = 1;
      const seen = new Set();
      while (i < toks.length && i < 8 && !['TABLE', 'INDEX', 'VIEW', 'TYPE', '(', 'ON', 'AS'].includes(toks[i].up)) {
        seen.add(toks[i].up);
        i++;
      }
      const what = up(toks, i);
      if (what === 'TYPE') {
        const [name, j] = readName(toks, i + 1);
        if (name && up(toks, j) === 'AS' && up(toks, j + 1) === 'ENUM' && up(toks, j + 2) === '(') {
          this.enums.set(name.name.toLowerCase(),
            toks.slice(j + 3, close(toks, j + 2)).filter(t => t.kind === 'str').map(t => t.value));
        }
      } else if (what === 'INDEX') this.createIndex(toks, i + 1, seen.has('UNIQUE'));
      else if (what === 'TABLE' && [...seen].every(w => ['OR', 'REPLACE', 'GLOBAL', 'LOCAL', 'TEMPORARY',
        'TEMP', 'UNLOGGED', 'FOREIGN', 'EXTERNAL', 'COLUMN', 'ROW'].includes(w))) {
        this.createTable(toks, i + 1, seen.has('TEMPORARY') || seen.has('TEMP'));
      } else if (what === 'VIEW') {
        const name = readName(toks, skipIf(toks, i + 1, 'IF', 'NOT', 'EXISTS'))[0];
        if (name) this.ignored.add(name.name.toLowerCase());
      }
    }

    createTable(toks, i, temporary) {
      i = skipIf(toks, i, 'IF', 'NOT', 'EXISTS');
      const at = toks[Math.min(i, toks.length - 1)];
      let name;
      [name, i] = readName(toks, i);
      if (!name) return;
      if (temporary || /^(?:#|sqlite_)/.test(name.name) || up(toks, i) === 'PARTITION') {
        this.ignored.add(name.name.toLowerCase());
        return;
      }
      const known = this.find(name);
      if (known && same(known.schema, name.schema)) { this.warn(at, 'duplicate', name.name); return; }
      const table = {schema: name.schema, name: name.name, at, comment: '', columns: [], pk: [], indexes: [], fks: []};
      if (up(toks, i) === 'LIKE') this.copyColumns(table, readName(toks, i + 1)[0], at);
      else if (up(toks, i) !== '(' || ['SELECT', 'WITH'].includes(up(toks, i + 1))) {
        this.warn(at, 'no_columns', name.name);
        this.ignored.add(name.name.toLowerCase());
        return;
      } else {
        const end = close(toks, i);
        if (end === toks.length) this.warn(at, 'unclosed', name.name);
        for (const item of split(toks.slice(i + 1, end))) this.item(table, item);
        i = end + 1;
        while (i < toks.length) {
          if (toks[i].up === 'COMMENT') {
            i = skipIf(toks, i + 1, '=');
            if (isText(toks[i])) table.comment = toks[i].value;
          } else if (toks[i].up === 'INHERITS' && up(toks, i + 1) === '(') {
            const cols = table.columns;
            table.columns = [];
            for (const parent of split(toks.slice(i + 2, close(toks, i + 1)))) {
              this.copyColumns(table, readName(parent, 0)[0], at);
            }
            for (const col of cols) this.putColumn(table, col);
          }
          i++;
        }
      }
      this.addTable(table);
    }

    copyColumns(table, name, at) {
      const source = name && this.find(name, table.schema);
      if (!source) { this.warn(at, 'no_source', table.name, name ? name.name : '?'); return; }
      for (const col of source.columns) this.putColumn(table, {...col});
    }

    createIndex(toks, i, unique) {
      i = skipIf(toks, i, 'CONCURRENTLY');
      i = skipIf(toks, i, 'IF', 'NOT', 'EXISTS');
      let name = null, target;
      if (up(toks, i) !== 'ON') [name, i] = readName(toks, i);
      while (i < toks.length && toks[i].up !== 'ON') i++;
      i = skipIf(toks, i + 1, 'ONLY');
      [target, i] = readName(toks, i);
      while (i < toks.length && toks[i].up !== '(') i++;
      const table = target && this.find(target);
      if (!table || i >= toks.length) {
        if (target && !this.ignored.has(target.name.toLowerCase())) this.warn(toks[0], 'no_table', target.name);
        return;
      }
      const end = close(toks, i), partial = toks.slice(end).some(t => t.up === 'WHERE');
      this.addIndex(table, name ? name.name : '', toks.slice(i + 1, end), unique, toks[i], partial);
    }

    addIndex(table, name, toks, unique, at, partial = false) {
      const [columns, whole] = indexColumns(toks);
      if (columns.length) table.indexes.push({name, columns, unique: unique && whole, partial, at});
    }

    // ── the parts of a table: a column, or a key/constraint ──
    item(table, toks) {
      let i = 0, name = '', word = toks[0].up;
      if (word === 'CONSTRAINT') {
        i = 1;
        if (isName(toks, 1) && !((['PRIMARY', 'FOREIGN'].includes(toks[1].up) && up(toks, 2) === 'KEY')
            || (['UNIQUE', 'CHECK'].includes(toks[1].up) && up(toks, 2) === '('))) {
          name = toks[1].value;
          i = 2;
        }
        word = up(toks, i);
      }
      let paren = i;
      while (paren < toks.length && toks[paren].up !== '(') paren++;
      const inside = paren < toks.length ? toks.slice(paren + 1, close(toks, paren)) : [];
      const isKey = w => ['KEY', 'INDEX', 'FULLTEXT', 'SPATIAL'].includes(w);
      if ((['PRIMARY', 'FOREIGN'].includes(word) && up(toks, i + 1) === 'KEY') || word === 'UNIQUE') {
        if (!inside.length) this.warn(toks[0], 'item', table.name, this.excerpt(toks));
        else if (word === 'PRIMARY') {
          table.pk = indexColumns(inside)[0];
          table.pkAt = toks[0];
        } else if (word === 'UNIQUE') {
          i = skipIf(toks, skipIf(toks, i + 1, 'KEY'), 'INDEX');
          if (!name && i < paren && !['CLUSTERED', 'NONCLUSTERED', 'USING', 'NULLS'].includes(up(toks, i))) {
            name = toks[i].value;
          }
          this.addIndex(table, name, inside, true, toks[0]);
        } else {
          this.foreignKey(table, indexColumns(inside)[0], toks, close(toks, paren) + 1, name);
        }
      } else if (isKey(word) && inside.length && (isName(inside, 0) || inside[0].up === '(')) {
        while (isKey(up(toks, i))) i++;
        if (i < paren && toks[i].up !== 'USING') name = toks[i].value;
        this.addIndex(table, name, inside, false, toks[0]);
      } else if (word === 'DEFAULT') {
        let value;
        [value, i] = readDefault(toks, i + 1, this.text);
        const col = i + 1 < toks.length ? this.column(table, toks[i + 1].value) : null;
        if (col && value) col.default = value;
      } else if (word === 'LIKE' && i === 0 && isName(toks, 1) && !stops(toks, 1)) {
        this.copyColumns(table, readName(toks, 1)[0], toks[0]);
      } else if (!(toks[0].up === 'CONSTRAINT' || (['CHECK', 'EXCLUDE'].includes(word) && inside.length)
          || (word === 'PERIOD' && up(toks, 1) === 'FOR'))) {
        const col = this.readColumn(table, toks);
        if (col) this.putColumn(table, col);
      }
    }

    excerpt(toks) {
      const s = this.text.slice(toks[0].start, toks[toks.length - 1].end).replace(/\s+/g, ' ');
      return s.length <= 60 ? s : s.slice(0, 57) + '...';
    }

    column(table, name) { return table.columns.find(c => same(c.name, name)) || null; }

    putColumn(table, col) {
      const old = this.column(table, col.name);
      if (old) table.columns[table.columns.indexOf(old)] = col;
      else table.columns.push(col);
    }

    readColumn(table, toks) {
      if (!(isName(toks, 0) || (toks.length > 1 && toks[0].kind === 'str')) || (toks.length > 1 && !isName(toks, 1))) {
        this.warn(toks[0], 'item', table.name, this.excerpt(toks));
        return null;
      }
      const name = toks[0].value;
      let [type, sqlType, i] = readType(toks, 1), constraint = '';
      const col = {name, type, sql_type: sqlType, nullable: true, default: '', extra: '', comment: ''};
      if (serial.includes(sqlType.toLowerCase())) { col.nullable = false; col.extra = 'auto_increment'; }
      while (i < toks.length) {
        const word = toks[i].up, following = up(toks, i + 1);
        if (word === 'NOT') {
          col.nullable = col.nullable && following !== 'NULL';
          i += 2;
        } else if (word === 'DEFAULT' && i + 1 < toks.length) {
          [col.default, i] = readDefault(toks, i + 1, this.text);
        } else if (word === 'PRIMARY') {
          table.pk = [name];
          table.pkAt = toks[i];
          i += 2;
        } else if (word === 'UNIQUE') {
          table.indexes.push({name: constraint, columns: [name], unique: true, partial: false, at: toks[i]});
          i++;
        } else if (word === 'REFERENCES') {
          i = this.foreignKey(table, [name], toks, i, constraint);
        } else if (word === 'ON') {
          i += ['SET', 'NO'].includes(up(toks, i + 2)) ? 4 : 3;
        } else if (word === 'COMMENT' && isText(toks[i + 1])) {
          col.comment = toks[i + 1].value;
          i += 2;
        } else if (['AUTO_INCREMENT', 'AUTOINCREMENT', 'IDENTITY'].includes(word)) {
          col.extra = 'auto_increment';
          i++;
        } else if (word === 'GENERATED') {
          i += following === 'BY' ? 3 : 2;
        } else if (word === 'AS') {
          if (following !== 'IDENTITY') col.extra = 'generated';
          i++;
        } else if (word === 'CONSTRAINT' && isName(toks, i + 1)) {
          constraint = toks[i + 1].value;
          i += 2;
        } else if (['COLLATE', 'CHARSET', 'CHARACTER'].includes(word)) {
          i += word === 'CHARACTER' ? 3 : 2;
        } else if (word === '(') {
          i = close(toks, i) + 1;
        } else i++;
      }
      return col;
    }

    foreignKey(table, cols, toks, i, name) {
      const [target, after] = up(toks, i) === 'REFERENCES' ? readName(toks, i + 1) : [null, i];
      if (!target || !cols.length) {
        this.warn(toks[0], 'item', table.name, this.excerpt(toks));
        return i + 1;
      }
      let refs = [], j = after;
      if (up(toks, j) === '(') {
        const end = close(toks, j);
        refs = indexColumns(toks.slice(j + 1, end))[0];
        j = end + 1;
      }
      table.fks.push({name, columns: cols, target, refs, at: toks[i]});
      return j;
    }

    // ── ALTER TABLE, COMMENT ON ──
    alter(toks) {
      let i = up(toks, 1) === 'FOREIGN' ? 3 : 2, name;
      i = skipIf(toks, skipIf(toks, i, 'IF', 'EXISTS'), 'ONLY');
      [name, i] = readName(toks, i);
      if (!name) return;
      const table = this.find(name);
      while (up(toks, i) === 'WITH') i += 2;
      let verb = '';
      for (let part of split(toks.slice(i))) {
        if (alterVerbs.includes(part[0].up) || verb !== 'ADD') { verb = part[0].up; part = part.slice(1); }
        if (verb === 'ATTACH') {
          const child = readName(part, 1)[0], found = child && this.find(child);
          if (found) { this.ignored.add(child.name.toLowerCase()); this.removeTable(found); }
        }
        if (!['ADD', 'DROP', 'ALTER', 'MODIFY', 'CHANGE', 'RENAME'].includes(verb) || !part.length) continue;
        if (!table) {
          if (!this.ignored.has(name.name.toLowerCase())) this.warn(toks[0], 'no_table', name.name);
          return;
        }
        this.alterPart(table, verb, part);
      }
    }

    alterPart(table, verb, toks) {
      const namedColumn = up(toks, 0) === 'COLUMN' && toks.length > 1;
      let i = namedColumn ? 1 : 0;
      i = skipIf(toks, skipIf(toks, i, 'IF', 'NOT', 'EXISTS'), 'IF', 'EXISTS');
      toks = toks.slice(i);
      if (!toks.length) return;
      const word = toks[0].up;
      if (verb === 'ADD') {
        for (const item of word === '(' ? split(toks.slice(1, close(toks, 0))) : [toks]) this.item(table, item);
      } else if (verb === 'DROP' && !namedColumn
          && ['CONSTRAINT', 'INDEX', 'KEY', 'FOREIGN', 'PRIMARY', 'CHECK'].includes(word)) {
        if (word === 'PRIMARY') table.pk = [];
        let gone = toks[toks.length - 1].value;
        if (['CASCADE', 'RESTRICT'].includes(up(toks, toks.length - 1)) && toks.length > 1) gone = toks[toks.length - 2].value;
        for (const key of ['fks', 'indexes']) table[key] = table[key].filter(x => !same(x.name, gone));
      } else if (verb === 'RENAME') {
        if (['TO', 'AS'].includes(word) && toks.length > 1) {
          const at = this.tables.indexOf(table);
          this.removeTable(table);
          table.name = readName(toks, 1)[0].name;
          this.addTable(table);
          this.tables.splice(at, 0, this.tables.pop());
        } else if (toks.length === 3 && toks[1].up === 'TO') {
          this.renameColumn(table, toks[0].value, toks[2].value);
        }
      } else if (verb === 'MODIFY') {
        const col = this.readColumn(table, toks);
        if (col) this.putColumn(table, col);
      } else if (verb === 'CHANGE') {
        const col = toks.length > 1 ? this.readColumn(table, toks.slice(1)) : null;
        if (col) {
          this.renameColumn(table, toks[0].value, col.name);
          this.putColumn(table, col);
        }
      } else {
        const col = this.column(table, toks[0].value);
        if (!col) this.warn(toks[0], 'no_column', table.name, toks[0].value);
        else if (verb === 'DROP') {
          table.columns.splice(table.columns.indexOf(col), 1);
          table.pk = table.pk.filter(c => !same(c, col.name));
          for (const key of ['fks', 'indexes']) {
            table[key] = table[key].filter(x => !x.columns.some(c => same(c, col.name)));
          }
        } else this.alterColumn(table, col, toks.slice(1));
      }
    }

    alterColumn(table, col, toks) {
      const a = up(toks, 0), b = up(toks, 1), c = up(toks, 2);
      if (a === 'SET' && b === 'DEFAULT' && toks.length > 2) col.default = readDefault(toks, 2, this.text)[0];
      else if (a === 'DROP' && b === 'DEFAULT') col.default = '';
      else if (['SET', 'DROP'].includes(a) && b === 'NOT' && c === 'NULL') col.nullable = a === 'DROP';
      else if (a === 'ADD' && b === 'GENERATED') col.extra = 'auto_increment';
      else if (a === 'TYPE' || (a === 'SET' && b === 'DATA') || (toks.length && !['SET', 'DROP', 'ADD'].includes(a))) {
        const start = a === 'TYPE' ? 1 : a === 'SET' ? 3 : 0;
        let i;
        [col.type, col.sql_type, i] = readType(toks, start);
        if (start === 0) col.nullable = up(toks, i) !== 'NOT';
      }
    }

    renameColumn(table, old, name) {
      const renamed = c => same(c, old) ? name : c, col = this.column(table, old);
      if (!col) return;
      col.name = name;
      table.pk = table.pk.map(renamed);
      for (const x of [...table.fks, ...table.indexes]) x.columns = x.columns.map(renamed);
    }

    comment(toks) {
      const kind = up(toks, 2), [name, i] = readName(toks, 3);
      if (!['TABLE', 'COLUMN'].includes(kind) || !name || up(toks, i) !== 'IS' || i + 1 >= toks.length) return;
      const value = toks[i + 1].kind === 'str' ? toks[i + 1].value : '';
      if (kind === 'TABLE') {
        const table = this.find(name);
        if (table) table.comment = value;
        return;
      }
      const parts = toks.slice(3, i).filter(t => t.up !== '.').map(t => t.value), n = parts.length;
      const table = n > 1 && this.find({schema: n > 2 ? parts[n - 3] : '', name: parts[n - 2]});
      const col = table && this.column(table, parts[n - 1]);
      if (col) col.comment = value;
    }

    // ── the finished IR ──
    result() {
      const shown = new Map(), out = {};
      for (const t of this.tables) {
        const clash = this.byName.get(t.name.toLowerCase()).length > 1;
        shown.set(t, clash && t.schema ? `${t.schema}.${t.name}` : t.name);
      }
      for (const t of this.tables) {
        const name = shown.get(t);
        const resolve = (cols, at) => {
          const found = [];
          for (const c of cols) {
            const col = this.column(t, c);
            if (!col) { this.warn(at, 'no_column', name, c); return []; }
            found.push(col.name);
          }
          return found;
        };
        const pk = resolve(t.pk, t.pkAt);
        const columns = t.columns.map(c => {
          if (/^nextval\(/i.test(c.default)) { c.default = ''; c.extra = 'auto_increment'; }
          const primary = pk.includes(c.name);
          const col = {name: c.name, type: c.type, sql_type: c.sql_type, nullable: c.nullable && !primary, primary};
          for (const key of ['default', 'extra', 'comment']) if (c[key]) col[key] = c[key];
          const inline = enumValues(c.sql_type);
          const values = inline.length ? inline : this.enums.get(c.sql_type.toLowerCase().split('[')[0]);
          if (values?.length) col.values = values;
          return col;
        });
        const indexes = [], seen = new Set();
        for (const ix of t.indexes) {
          const cols = resolve(ix.columns, ix.at), key = ix.name || cols.join('\n');
          if (!cols.length || seen.has(key)) continue;
          seen.add(key);
          const entry = {columns: cols, unique: ix.unique};
          if (ix.name) entry.name = ix.name;
          if (ix.partial) entry._partial = true;
          indexes.push(entry);
        }
        const table = {columns, indexes, associations: [], primary_key: !pk.length ? null : pk.length === 1 ? pk[0] : pk};
        if (t.comment) table.comment = t.comment;
        const edges = new Set();
        for (const fk of t.fks) {
          const cols = resolve(fk.columns, fk.at), target = this.find(fk.target, t.schema);
          if (!cols.length) continue;
          if (!target) {
            if (!this.ignored.has(fk.target.name.toLowerCase())) {
              this.warn(fk.at, 'no_target', name, cols[0], fk.target.name);
            }
            continue;
          }
          for (const c of cols) {
            const edge = c + '\n' + shown.get(target);
            if (edges.has(edge)) continue;
            edges.add(edge);
            table.associations.push({
              type: (pk.length === 1 && pk[0] === c) || uniqueAlone(table, c) ? 'has_one' : 'belongs_to',
              name: c.endsWith('_id') && c.length > 3 ? c.slice(0, -3) : c,
              target: shown.get(target), foreign_key: c, schema_fk: true});
          }
        }
        out[name] = table;
      }
      return out;
    }
  }

  // enum_values in ir.py
  function enumValues(sqlType) {
    const inside = /^(?:enum|set)\s*\(([^]*)\)/i.exec(sqlType);
    return inside ? [...inside[1].matchAll(/'((?:[^']|'')*)'/g)].map(m => m[1].replace(/''/g, "'")) : [];
  }

  function uniqueAlone(table, col) {
    return table.indexes.some(ix => ix.unique && !ix._partial && ix.columns.length === 1 && ix.columns[0] === col);
  }

  // ── what the rest of the pipeline does to this input (merge.py, cli.py) ──
  function pluralize(word) {
    if (!word) return word;
    if (own(irregular, word)) return irregular[word];
    if (/[^aeiou]y$/.test(word)) return word.slice(0, -1) + 'ies';
    return word + (/(s|x|z|ch|sh)$/.test(word) ? 'es' : 's');
  }

  // --infer-fk (infer_fk_associations in frameworks/base.py)
  function inferRelations(tables) {
    const incoming = new Map();
    let added = 0;
    for (const [name, t] of Object.entries(tables)) {
      for (const a of t.associations) {
        if (!incoming.has(a.target)) incoming.set(a.target, new Set());
        incoming.get(a.target).add(name);
      }
    }
    for (const [name, t] of Object.entries(tables)) {
      const outgoing = new Set(t.associations.map(a => a.target));
      for (const c of t.columns) {
        if (!c.name.endsWith('_id') || c.primary) continue;
        const stem = c.name.slice(0, -3), target = [pluralize(stem), stem].find(n => own(tables, n));
        if (!target || target === name || outgoing.has(target) || incoming.get(name)?.has(target)) continue;
        t.associations.push({type: uniqueAlone(t, c.name) ? 'has_one' : 'belongs_to', name: stem,
          target, foreign_key: c.name, inferred: true});
        outgoing.add(target);
        added++;
      }
    }
    return added;
  }

  // SQL text -> {tables: the viewer's DATA.tables, warnings, inferred}
  return function readSql(text, {infer = false} = {}) {
    const reader = new Reader(text).read(), tables = reader.result();
    const inferred = infer ? inferRelations(tables) : 0;
    for (const t of Object.values(tables)) {
      t.fk_columns = [...new Set(t.associations.map(a => a.foreign_key))].sort();
      if (!t.columns.length) t.schema_missing = true;
      for (const ix of t.indexes) delete ix._partial;
    }
    return {tables, inferred, warnings: reader.warnings.sort((a, b) => a.line - b.line)};
  };
}
