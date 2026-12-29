# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **A guide to writing plugins**, for a library or database erdscope does not read itself:
  https://orapli.github.io/erdscope/plugins.html . `examples/plugins/` has three complete ones to
  use or copy, for SQLModel, GORM and DuckDB. `--help` and the messages about code or a URL that
  erdscope does not recognize point to the guide.

## [0.17.0] - 2026-12-27

### Removed

- **Viewer: `+ Proposed Table` and `+ Proposed Column`.** Their export kept overriding
  the real database after the change was made, until the entry was deleted by hand. To
  draw a planned table, write it under `tables:` in a config file. HTML files made
  earlier keep working. If your browser still holds a draft with proposed items, the
  new viewer says so and saves them as Config JSON.
- **Viewer: the Data Dictionary has two export buttons instead of four**, `Copy TSV` and
  `Download CSV`, and no separate read-only page any more.

### Changed

- **One look for the website.** The front page, the page to try it, the recipes and the
  manual share a header, colors and a light and a dark theme. The front page shows the
  live demo in place, at a readable size on a phone too.

### Fixed

- **Kanji in exported SVG and PNG.** The picture now names its language, so that a system
  with several CJK fonts picks the Japanese shapes for a Japanese diagram.

## [0.16.0] - 2026-12-26

### Added

- **GitHub Action: schema changes of a pull request as a diagram.**
  `uses: orapli/erdscope@…` compares the pull request with its base and keeps one
  comment up to date: a diagram of the changed tables, the list of differences and
  a link to the interactive diagram. Model code, `db/schema.rb`, SQLite files and
  configs in the repository need no database; MySQL/PostgreSQL compare with a
  committed snapshot (`base-snapshot`).
- **`--diff-format markdown`.** The same report for other CI systems: Markdown
  with a Mermaid diagram that GitHub and GitLab draw in place.
- **`.sql` files as input.** `erdscope schema.sql` draws the tables of a file with
  `CREATE TABLE` statements: `pg_dump -s`, `mysqldump --no-data`, SQLite's `.schema`,
  SQL Server scripts, Rails' `structure.sql` or hand-written DDL. No database is
  needed and nothing is executed. Also available as `--models schema.sql` and as the
  config source type `sql`; `--lint` checks its indexes and types.
- **A page to try it in the browser.** [try.html](https://orapli.github.io/erdscope/try.html)
  turns pasted SQL into the diagram without installing anything, in English and
  Japanese. The SQL stays in the browser: the page's own policy blocks requests.
  "Copy link" shares the diagram: the SQL travels compressed after the `#` of the link,
  the part a browser does not send to a server.
- **Drizzle ORM and TypeORM projects as input.** `--models` accepts a project with
  Drizzle tables or TypeORM entities and draws columns, keys, indexes and relations.
  Its TypeScript is read, not run, so neither Node.js nor `node_modules` is needed.
  With Drizzle, `--lint` also checks indexes and types.
- **Laravel: columns without a database.** `--models` on a Laravel project now reads
  `database/migrations` too, in order and without running PHP: columns, keys, indexes
  and foreign keys, including a squashed `database/schema/*.sql`. A connected database
  still takes precedence. Also available as the config source type `laravel.migrations`.
- **Laravel: `hasManyThrough`, `hasOneThrough` and `morphedByMany`** are drawn.
- **`--lint`: four more rules.** Indexes that another one already covers, `*_id` columns
  with no declared relation, amounts stored as floating point, and column names that
  break the schema's style. All are `info`, so `--lint-fail` behaves as before.
- **Enum values.** The details pane and the column tooltip list the values a column
  accepts, read from database enum types, `.sql` files, `db/schema.rb`, DBML and
  model code (Rails, Prisma, Drizzle, TypeORM, Django, SQLAlchemy, Laravel). Also in
  the JSON, digest and Excel outputs, and compared by `--diff` when both sides have
  them. The fingerprint in `--emit-json` changes for schemas with enums.
- **`--views`: database views in the diagram.** PostgreSQL (also materialized), MySQL
  and SQLite views get their own color and a dotted line to each table they read.
  Off by default; config keys `views`, and `view` / `reads` on a table.
- **PostgreSQL: several schemas in one diagram.** `?schema=public,billing`, or
  `?schema=*` for all of them. Tables of the first schema keep their plain name,
  the others are shown as `schema.table`.
- **Shorter database arguments.** `erdscope app.db` works for an existing SQLite
  file, and `mariadb://` is accepted.
- **The viewer speaks the reader's language.** English and Japanese so far; it follows
  the browser and can be switched in View settings. `--lang ja` (config key `lang`)
  fixes the language a page opens in. A new language is one JSON file, see
  CONTRIBUTING.md. The browser page uses the same files.
- **Viewer: works on phones and tablets.** Drag pans, pinch zooms, a tap selects
  and a double-tap focuses; a selected table can be dragged. Up to 760px wide,
  the diagram fills the screen and the table list and details open over it.
  Touch gestures did nothing before, and the panes left no room for the diagram.
- **Viewer: schema overview.** With no table selected, the right pane shows the
  schema's size, its most connected tables, `--lint` findings and global notes,
  with a small link to erdscope at the end.
- **Downloads that need no Python.** Each release gets archives for Windows, macOS
  (Apple silicon and Intel) and Linux (x64 and ARM) with Python, the MySQL and
  PostgreSQL drivers and YAML support inside, plus their checksums.

### Changed

- **Viewer: 14 controls on the first screen instead of 37.** Column, name, layout,
  Auto-expand, theme and language options are in one **View settings** menu; saved
  views are in the **Views** menu; Highlight opens from 🔍. Nothing was removed.
  While a table is focused, depth and direction are in the focus bar.
- **`--help` starts with three examples** and groups the options by purpose.
- **Viewer: the legend starts closed.** It used to cover the top of the diagram
  on the first visit. Once opened, it stays open for that diagram.
- **Viewer: fitting the diagram leaves room for the toolbar**, which covered the
  lowest tables on laptop-sized windows.
- **Viewer: dark mode follows the system setting** until 🌙 is used.
- **Viewer:** "Exit focus" is shown only in focus mode, active toolbar buttons are
  less heavy, and the dimmed text in the top bar is readable.
- **Large schemas open faster.** The lines of the first draw no longer check every
  table: about 11 to 4 seconds with 3,000 tables, 2.4 to 1.6 with 1,000. The
  diagram looks exactly the same.

### Fixed

- **PostgreSQL: a foreign key into another schema was drawn to the wrong table.**
  `public.profiles → auth.users`, the layout Supabase recommends, pointed at
  `public.users`, or disappeared if there was no such table. The referenced table
  is now included as `auth.users`. MySQL had the same problem with keys into another
  database; those are now skipped with a warning.
- **Django: multi-table inheritance.** A model based on a non-abstract model repeated
  the parent's columns and had no relation to it. It now has its own columns and the
  `<parent>_ptr_id` key. A `OneToOneField(primary_key=True)` is now the primary key;
  an `id` column that does not exist was added before.
- **SQLite: every index is read.** Only one index per table reached the diagram, so
  `--lint` could report an indexed foreign key as unindexed, and a 1:1 relation could
  be shown as many-to-one.

## [0.15.0] - 2026-12-26

### Added

- **`--diff-html FILE.html`: see a schema diff as a diagram.** With `--diff`,
  added, removed and changed tables, columns, indexes and relations are marked;
  removed ones stay visible. Opens on the changes and their direct neighbors.
  The text/JSON report and exit codes of `--diff` are unchanged.
- **`--lint`: schema review.** Reports tables without a primary key, foreign keys
  without an index, foreign keys whose type differs from the referenced key, and
  isolated tables, and marks them in the HTML. `--lint-fail` exits 1 on warnings,
  `--lint-format json` is for scripts, and `--lint-ignore` / config `lint_ignore`
  accept known findings. Index and type checks need a database or `db/schema.rb`.

## [0.14.0] - 2026-12-26

### Changed

- **Viewer: relation lines no longer hide behind tables or each other.** Lines
  that can't run straight are now planned together: they go around tables, keep
  to separate parallel lanes, attach at separate points along a table's side and
  avoid crossings where they can. Clear straight lines are unchanged. After a
  drag, only the affected lines are redrawn. On very large diagrams, lines beyond
  a fixed work budget keep the previous routing.
- **Viewer: vertical layouts are more compact.** Tables move up into the space
  left by shorter neighbours in the row above, instead of every row being as tall
  as its tallest table.
- **Viewer: vertical layouts are ordered to reduce crossings.** Tables on the same
  level are arranged so that lines are shorter and cross less. Ordering by
  relation used to apply only up to 40 tables; larger diagrams were alphabetical.
- **Viewer: horizontal layouts wrap.** Branches form several stacks on each side
  of the central table when that fits the screen better, instead of one
  ever-taller column.
- **Viewer: dragging and redrawing large diagrams is faster.** Lines are
  recomputed with less work while dragging, and reused when no table has moved.

## [0.13.1] - 2026-12-25

### Fixed

- **Rails: `primary_abstract_class` is recognized as abstract.** Apps generated
  by Rails 7+ mark `ApplicationRecord` with `primary_abstract_class` instead of
  `self.abstract_class = true`. It was taken for a concrete STI root, so every
  model collapsed into a single `application_records` table without a warning.
- **Rails `schema.rb`: columns written by Rails 7/8 are no longer dropped.**
  PostgreSQL types (`enum`, `timestamptz`, `citext`, `hstore`, `tsvector`,
  ranges, `serial`, …), pgvector's `vector`, generated columns (`t.virtual`) and
  raw-typed columns (`t.column "st", "enum('a','b')"`) are read. `array:`,
  `unsigned:` and SQL defaults (`-> { "now()" }`) are kept, and routine options
  and constraints no longer produce a warning each.
- **Rails `schema.rb`: wrong keys fixed.** `id: { type: :string, … }` was shown as
  `bigint`; a composite foreign key became one guessed column (it is now one edge
  per column, with a warning, as for live databases); foreign keys to
  schema-qualified tables (`"public.users"`, Rails 8.1) were lost; a
  `t.unique_constraint` on a foreign key now makes it 1:1, and a partial unique
  index no longer does.
- **Rails models:** `delegated_type` is read as a polymorphic `belongs_to`, and a
  composite `foreign_key: [...]` no longer invents a `<name>_id` column.

## [0.13.0] - 2026-12-11

### Fixed

- **Viewer: "Download/Copy Updated HTML" is built from a pristine snapshot,
  not by regex over the live page.** The diagram data now sits in an inert
  `<script type="application/json" id="erd-data">` block; the export splices
  fresh data into a snapshot of the static markup taken at startup. A note
  containing `var NOTES = x;` could previously capture the replacement, so
  notes added in the browser were silently lost; the export also baked in
  open popups and the rendered SVG (+34 KB). It now marks the config clean
  only after the export succeeded.
- **Viewer: browser drafts are fingerprinted and no longer cross-contaminate.**
  Drafts are stored per diagram version (`erd:<title>:draft2:<fingerprint>`)
  instead of per title, so a regenerated diagram, or another diagram with the
  same title (e.g. a different `--only`), never has its notes overwritten by
  an old draft. Relation notes provided by the config now survive a reload;
  an unexported draft reloads as "Unexported changes" (with the leave-page
  warning) instead of looking exported; exporting with zero edits no longer
  writes a snapshot; at most 5 drafts are kept per title. A draft from another
  version, or a legacy one, is never applied silently: a dialog offers
  Merge additions only / Save as Config JSON / Discard / Ignore.
- **HTML output: `<` and `>` in the embedded data are escaped as `\u003c` /
  `\u003e`** (was only `</`), so a database comment containing `<!--<script`
  can no longer break the script block.

- **Viewer: "Download/Copy Updated HTML" no longer corrupts data containing
  `$`.** `$'`, `$&` or `$$` in a comment or note (PostgreSQL `$$` defaults
  are common) were read as string-replacement patterns, so the exported page
  could fail to load at all.
- **Viewer: a note on a non-FK column in the Data Dictionary no longer
  overwrites the table's note.** Non-FK column rows offer no note control
  (column notes are not a scope); FK columns and table rows are unchanged.
- **Viewer: the read-only Data Dictionary tab shows no edit controls** (Save
  used to raise a `ReferenceError` there), and Escape inside the inline note
  editor cancels only the edit instead of closing the whole dialog.
- **DBML input:** a standalone `Ref: a.b > c.d [delete: cascade]` is parsed
  instead of being dropped; settings brackets are found quote-aware, so
  `[pk, note: 'see [docs]']` keeps its `pk` and `text[]` keeps its `[]`;
  escaped quotes in identifiers round-trip.
- **DBML output:** types with spaces (`int unsigned`) are quoted, backslashes
  are escaped, and a multi-line note containing `'''` no longer truncates on
  re-import.
- **Excel:** an index without a name (DBML `[unique]`, Mermaid `UK`) no longer
  crashes `--excel`; a table named `notes`/`groups` no longer collides with
  the Notes/Groups sheet; XML-invalid control characters in comments are
  removed instead of producing a workbook Excel must repair.
- **PlantUML output:** entity aliases are unique, so non-ASCII table names
  (`顧客`, `注文`) and `user-roles`/`user_roles` no longer collapse into one
  entity; multi-line comments stay on one line.
- **Rails `db/schema.rb`:** `add_foreign_key` to tables like `purchases`,
  `courses` or `sizes` resolves the default `<singular>_id` column instead of
  dropping the FK.
- **Rails models:** `foreign_key: :author_id`, `class_name: :User` and the
  `:class_name => "Topic"` hashrocket form are understood.
- **Prisma:** `@default("{}")` no longer truncates the model, and `//` inside
  a string (`"https://…"`) is no longer treated as a comment.
- **SQLAlchemy:** `ForeignKey("schema.table.col")` targets the table, not the
  schema; 2.0-style annotation-only columns (`name: Mapped[str]`) are kept.
- **Django:** table order no longer depends on `PYTHONHASHSEED`, so the
  generated HTML is byte-stable across runs.
- **Laravel:** `abstract class` models are skipped, `#` comments are stripped,
  and `hasManyThrough`/`hasOneThrough`/`morphedByMany` are reported as
  unsupported instead of being dropped silently.
- **MySQL:** a functional (expression) index no longer aborts the run.
  **PostgreSQL:** `INCLUDE` columns are no longer counted as index keys.
  Percent-encoded user names, passwords and database names in URLs are
  decoded; CLI-client output is read as UTF-8 and split on newlines only.
- **CLI:** the title is HTML-escaped; at most one `--emit-*` output may write
  to stdout; a merge conflict warning is printed once instead of once per
  merge pass; `relations:` entries reject unknown keys and non-boolean
  `one_to_one`; `erdscope demo --no-html` no longer opens a browser tab for a
  page it never wrote.
- **Config association drops only remove lower-layer associations.** A config
  `drop: true` entry used to also erase an association the same config layer
  re-added on that column (`[{drop}, {name: author, ...}]` silently produced no
  edge); the re-add is now kept.
- **A column-less explicit association no longer swallows every FK of a table
  pair.** `users has_many :posts` with no `foreign_key` covered both
  `posts.author_id` and `posts.editor_id`; it now covers the pair's only FK, or
  (with several) just the conventional `<singular>_id` one, and the rest stay.
- **`--only`/`--exclude` patterns are case-sensitive on every platform**
  (previously case-insensitive on Windows only).
- **Composite primary keys are reported consistently.** `primary_key` is a
  string for one column and an ordered list for a composite key (previously the
  DB adapters and SQLAlchemy kept only one column); every PK column carries
  `primary: true`.
- **Composite foreign keys are no longer truncated silently.** Prisma
  `fields: [a, b]` (only the first column is shown), SQLAlchemy
  `ForeignKeyConstraint` in `__table_args__` (ignored) and SQLite multi-column
  FKs (shown per column) now print a warning; full support is planned.
- **`--emit-dbml` emits one-to-one Refs.** A `has_one` whose FK column lives on
  the source table (and not on the target) is written as
  `Ref: profiles.user_id - users.id`; other `has_one` associations are still
  omitted, with one warning stating how many.
- **A partial unique index no longer makes an FK look one-to-one** (PostgreSQL
  `WHERE` indexes, SQLite partial indexes; also `--infer-fk` and `relations:`).
  The index is still listed as unique; the marker is internal and never written.

### Changed

- The build refuses a source fragment that lacks a trailing newline or that
  redefines a top-level function or class already defined in another
  fragment (the flat namespace made the later definition win silently).
  Duplicated helpers were merged accordingly (`_split_top_level`, the
  Mermaid/PlantUML edge helpers, config association identity), and the
  `--emit-*` outputs are driven by a single table in `cli.py`.

## [0.12.2] - 2026-07-26

### Added

- **The viewer's schema-editing features are documented.** Everything added in
  0.12.0 for working on a schema in the browser shipped with no user-facing
  description at all — `Data Dictionary`, `Proposed`, `Updated HTML` and
  `Unexported` returned zero hits across both READMEs and both manuals. The
  manuals now cover the Data Dictionary (Schema Grid), editing notes in the
  browser, sketching proposed ToBe tables and columns, and the two ways to
  save that work — Config JSON to feed back into `--config` / `--diff`, and a
  self-contained updated HTML file — with screenshots. Two consequences of the
  current design are stated plainly there: a proposed entry keeps overriding
  the database after you implement it, because the exported config has no
  marker distinguishing proposed from real, so those entries have to be pruned
  by hand; and exporting config for a table with a proposed column writes that
  table's entire column list, typing anything untyped as `varchar(255)`.

### Fixed

- **The Data Dictionary's inline note editor no longer rewrites the note.** The
  grid seeded the editor with the string built for *searching* a note, which
  concatenates the title, link labels and owning table name onto the body so
  the filter can match on them. Saving stored that back, so opening a note and
  pressing Save without typing anything replaced a body of `Do not delete
  without archiving first.` with `User retention Do not delete without
  archiving first. ADR-7 users` — and repeating it compounded. The editor now
  reads and writes only the note's own text, the grid cells and TSV/CSV output
  show the title and body rather than the search string, and searching still
  matches on the aggregate so filtering by a related table name keeps working.
- **The standalone read-only Data Dictionary opens again.** `Open read-only
  view ↗` builds its own document with a small bundle of redeclared helpers,
  which was missing `ensureNoteId` — so the tab died with a `ReferenceError`
  as soon as any table or column carried a note, which is to say on virtually
  every real diagram.
- **The export-status badge stops claiming credit for work you never did.** It
  is meant to fade out three seconds after the config goes clean, and the code
  adds a `hidden` class to do it, but no rule ever matched that class on this
  element — so a diagram nobody had touched permanently displayed
  `✓ Changes exported`.

## [0.12.1] - 2026-07-26

### Changed

- **Viewer: the Data Dictionary filter now defaults to the Table Name scope.**
  The default was `All Fields`, which searches each table's FK detail strings
  (`user_id -> users.id`) among everything else — so typing the name of a hub
  table matched that table *and every table holding a foreign key into it*. On
  the review fixture, `users` returned 5 of 5 tables, which on screen is
  indistinguishable from the filter having done nothing, and it degraded worst
  for exactly the tables people search for most. `All Fields` and `Column Name`
  are unchanged and still one click away in the scope selector.

### Fixed

- **Tests: the Node-dependent viewer tests skip instead of erroring.** Ten
  tests across the notes, proposed-schema and schema-grid suites shell out to
  `node` to exercise the viewer's JavaScript, with no guard — so an
  environment without Node failed them with `FileNotFoundError` rather than
  skipping, which sits badly with a project that advertises a zero-dependency
  test path. They are now guarded on `shutil.which('node')`.
- **Windows: every generated text file is written with LF, and Download
  Updated HTML survives CRLF input.** Output went through
  `Path.write_text()`, whose text mode translates each `\n` to the platform
  default — so on Windows the HTML diagram and all six `--emit-*` artifacts
  (JSON, config, digest, DBML, Mermaid, PlantUML) came out with CRLF line
  endings while every other platform produced LF. That mattered twice.
  `generateUpdatedHTMLSource()` re-embeds `DATA`, `NOTES` and `GROUPS` with
  regexes requiring a semicolon followed immediately by LF, so against CRLF
  content not one of the three matched and the exported file silently kept
  the *original* data; and the drift checks, which compare committed
  artifacts byte for byte, could not hold across platforms. All of these
  writes now go through one helper that forces LF, the three export regexes
  accept `;\r?\n`, and a `.gitattributes` stops Git handing Windows a CRLF
  copy of the committed files. Browsers normalise CRLF to LF while parsing,
  so the broken export was only reachable outside a browser.
- **Viewer: Escape key and background clicks now close only the top-most modal (B4).**
  Previously, pressing Escape with a proposed table/column dialog or note modal open over
  the Data Dictionary grid would close the underlying `#schema-grid-modal` instead of the
  topmost dialog, leaving the dialog orphaned on the canvas with no keyboard way to close
  it. Escape and background clicks (`.modal-backdrop`) are now unified across all 5 modals
  (`schema-grid-modal`, `unsaved-config-modal`, `proposed-table-modal`, `proposed-column-modal`,
  `note-edit-modal`) to target only the top-most open modal and stop event propagation.
- **Viewer: the legend no longer swallows clicks meant for the diagram.** The
  legend panel floats over the canvas — at a 1600px viewport it spans roughly
  753x527 and covers real tables — and had no `pointer-events` rule, so every
  click, drag and rubber-band select inside that rectangle stopped at the
  panel instead of reaching the node underneath. The panel is now
  `pointer-events:none`, with the collapse header, its toggle, and the global
  design-note links and entries re-enabling `pointer-events:auto` explicitly.

## [0.12.0] - 2026-07-26

### Added

- **Viewer: Proposed Schema Editing (ToBe), Auto-Restore & Self-Contained HTML Export (E3).**
  Added in-browser creation of proposed ToBe tables (`+ Proposed Table`) and columns (`+ Proposed Column`)
  in the **SchemaGrid** view. Introduced a real-time `⚠️ Unsaved Config` status badge, LocalStorage F5 reload
  auto-restore (`restorePersistedConfigOnLoad`), and **`📄 Download Updated HTML`** in both the Export menu
  and `#unsaved-config-modal`. Users can now download a fully updated, self-contained HTML file containing all
  in-browser schema and note modifications, or export Config JSON for future CLI `--config` & `--diff` runs.
- **Viewer: Auto-tidy Undo/Redo Integration (A3).** Recorded position and Auto-tidy
  toggle state snapshots upon clicking the `Auto-tidy` button. Performing Undo (`Ctrl+Z`)
  now seamlessly restores the manual layout coordinates and toggles Auto-tidy back OFF.
- **Viewer: Data Dictionary / Schema Grid view & Standalone New Tab.** Added an
  interactive modal grid and standalone new-tab viewer accessible via the toolbar
  `📋 Grid` button and `↗ New Tab`. Features a decoupled `SchemaGrid` component
  offering a **Tables** tab and a **Columns** tab with **Compact** and **Detailed**
  view modes. Includes advanced target scope filtering (All Fields, Table Name,
  Column Name) and Field Exact Match mode, real-time filtering, single-click
  table jump, **📋 Copy TSV** for Excel, and **⬇ CSV** file download.
- **CLI: `--no-html` flag.** Skip generating the HTML diagram file when only
  generating `--emit-*` snapshots, DBML exports, or Excel workbooks in CI/CD.
- **Viewer: DBML export.** The toolbar Export menu now includes Copy and
  Download actions for DBML markup (`schema.dbml`), matching the existing
  Mermaid and PlantUML exporters.
- **SQLAlchemy 2.0 annotation inference.** `Mapped[...]` annotations are now
  read, closing the two gaps left when the overlay landed. An annotation-only
  column (`id: Mapped[int] = mapped_column(primary_key=True)`) takes its type
  from the annotation instead of coming out untyped, and an annotation-only
  `relationship()` (`posts: Mapped[list["Post"]] = relationship()`, no target
  argument) resolves its target class instead of being dropped silently.
  Nullability follows 2.0's own rule (`Mapped[str]` is NOT NULL,
  `Mapped[Optional[str]]` / `Mapped[str | None]` are nullable) and cardinality
  comes from the annotation (`Mapped[list["Post"]]`, `WriteOnlyMapped`, and
  `DynamicMapped` are to-many; a scalar `Mapped["User"]` is to-one). An
  explicit type argument or `nullable=` keyword still wins over the
  annotation.
- **Viewer: newly created overlaps are called out.** Align and Distribute are
  never refused for putting tables on top of each other — left-aligning a row
  stacks it, the same as in any drawing tool — but a covered table hides real
  content and there is no z-order control to recover it. When one of these
  operations creates an overlap that wasn't there before, the toast now says
  how many tables overlap and those tables flash on the canvas; undo reverts
  it. Overlaps that already existed are not re-reported.

### Fixed

- **Viewer: Distribute no longer moves an outermost table.** Distribute
  promises to keep the two extreme tables fixed and equalize the gaps between
  them. When the selected tables were together wider than the span they
  occupied, the gap was clamped to zero and they were packed from the leading
  edge, pushing the trailing table outward. It now leaves every position
  untouched and reports `Not enough space to distribute without overlap`.

## [0.11.3] - 2026-07-24

### Fixed

- **Cross-platform showcase verification.** XLSX artifacts are compared by ZIP
  entries and uncompressed XML rather than environment-specific Deflate bytes,
  and SQLite generator connections are explicitly closed so Windows can remove
  temporary databases after verification.

## [0.11.2] - 2026-07-24

### Fixed

- **Portable showcase drift checks.** The committed SQLite input is now
  compared through a semantic tables/columns/foreign-keys/indexes signature
  instead of raw database-file bytes, which vary across SQLite versions and
  operating systems. Generated HTML, Excel, and schema outputs retain strict
  byte-for-byte checks.

## [0.11.1] - 2026-07-24

### Added

- **Executable provider contracts.** Database adapters and framework overlays
  now validate registration metadata and returned IR at their dispatch
  boundaries. Base-class documentation includes concrete return shapes,
  sparse-versus-complete table rules, typed/untyped model dispatch, and plugin
  override behavior. Invalid third-party output fails early with a path-specific
  message while exceptions raised by provider acquisition remain intact.
- **Committed multi-provider review showcase.** Equivalent SQLite, JSON-config,
  and SQLAlchemy-model inputs now ship with generated HTML, Excel, canonical
  JSON, Digest, DBML, Mermaid, and PlantUML results. A deterministic generator,
  unittest, and CI drift gate require these review artifacts to stay current.

### Changed

- **Reproducible Excel output.** XLSX ZIP entries now use fixed metadata, making
  workbooks byte-deterministic and suitable for committed-output drift checks.
- **Plugin reload behavior.** A later framework overlay registration replaces
  an earlier overlay with the same name, matching database scheme overrides.

### Fixed

- **Edge-size fallback consistency.** Relation routing and self-loop drawing now
  calculate an uncached node's real size instead of assuming a fixed rectangle.
- **Provider diagnostics.** Model detection errors list registered source types
  dynamically, and provider-raised `ValueError` exceptions are no longer
  mislabeled as invalid return values.

## [0.11.0] - 2026-07-23

### Added

- **Viewer: selectable layout orientation.** The overview can now be laid
  out vertically, horizontally, or automatically. Horizontal layout keeps
  each depth-1 branch together on one side of the hub, balances branches
  deterministically by subtree load, and handles mixed node sizes, cycles,
  multiple components, and isolates. Auto evaluates bounded Vertical and
  Horizontal candidates against the viewport, preferring clear layouts,
  then fit scale and edge length, with a stable Vertical preference for
  near ties. Focus mode remains Vertical. The policy is preserved in local
  state, named views, and shared snapshots without disturbing saved
  positions when a view is restored.

### Changed

- **Viewer: straight-first relation routing.** Clear relations use direct
  straight segments, with orthogonal one-bend and bounded two-bend routes
  used around table obstacles. Bézier curves are now the bounded fallback
  rather than the default (self-relations retain their loop). Parallel
  associations no longer bend solely because they share endpoints, and
  through-table labels are placed on the longest segment and moved away
  from table rectangles when necessary. Routing remains deterministic and
  incident edges alone are recalculated while dragging.
- **Viewer documentation and browser coverage.** The English and Japanese
  manuals now describe layout orientation, Auto scoring, Focus behavior,
  undo semantics, and edge-routing priorities. Browser acceptance tests
  cover the new layouts, obstacle avoidance, labels, drag updates, and SVG
  export.

## [0.10.0] - 2026-07-21

### Changed

- **Viewer: Auto-tidy layout quality.** The overview's automatic layout
  (`Auto-tidy` and the `↺` re-layout button) picks the best of a few bounded
  row-width candidates instead of one fixed heuristic, and isolated
  (unrelated) tables now shelf-pack into multiple columns instead of one
  ever-growing column — both aimed at the diagram spreading too far
  vertically. Group frames no longer act as layout obstacles while hidden,
  and node-node overlaps left behind by group-frame obstacle avoidance are
  now corrected (including when two different groups' members conflict).
  `↺` now always performs exactly one layout pass and always re-fits the
  viewport, regardless of the Auto-tidy setting. Auto-tidy itself no longer
  re-packs the overview when neither the displayed tables nor their sizes
  actually changed.
- **Viewer: compact ROOT indicator.** The table list's "ROOT" text tag
  (a checked table that's currently a live Auto-expand traversal root) is
  now a small green `◎` symbol instead of a word, freeing up horizontal
  space next to the table name/logical-name columns. `AUTO`/`KEPT` tags and
  the diagram node's own `✓` badge are unchanged.

## [0.9.1] - 2026-07-21

0.9.x is a stabilization pass — no new input sources, exports, or CLI
capabilities. It closes the gap between what erdscope actually supports and
what its CLI help, packaging metadata, and docs claimed, and adds the
support/release-safety scaffolding a public PyPI package should have had
from the start.

### Added

- **`erdscope --version` / `-V`** — the version string only ever lived in
  `pyproject.toml`, so there was no way to check what a running `erd.py`
  actually was. `__version__` now lives in `src/erdscope/header.py`
  (included in the single-file build, so `erd.py` still works standalone)
  and is kept in sync with `pyproject.toml` by `tests/test_version.py`.
- **`.github/ISSUE_TEMPLATE/bug_report.yml`** — structured bug report form
  (erdscope/Python/OS versions, which input source(s) are involved, a
  secret-free repro command, minimal repro input, actual vs. expected).
- **`SECURITY.md`** — vulnerability reports go through GitHub Security
  Advisories; also documents that generated HTML embeds the full schema
  (treat it like a schema dump before sharing), that a read-only DB account
  is recommended, and that erdscope makes no network calls of its own.
- **Release safety gate** (`release.yml`) — a `verify` job now runs between
  `build` and `publish` on every `v*` tag push, and must pass before
  anything reaches PyPI: the tag must match `pyproject.toml`'s version,
  `CHANGELOG.md` must have a heading for that version, and the built wheel
  must actually install and pass `erdscope --version` / `erdscope demo`.
- **CI now runs on Python 3.9 and Windows** (`ci.yml`) — the
  zero-dependency unit test pass (only) now also runs on Python 3.9 (the
  oldest version `pyproject.toml` promises) and on `windows-latest` (plus
  an `erd.py demo` smoke test there). Full E2E/playwright and the
  MySQL/PostgreSQL integration tests remain Ubuntu + latest-Python only.
- **README: "Who this helps" / "Why trust it with your schema"** — three
  concrete use cases (onboarding onto an existing DB, DB-less code review,
  client/audit handoff) and the trust properties (local-only, no
  telemetry, read-only account is enough, self-contained output), added
  right after the quickstart in `README.md`/`README.ja.md`.

### Fixed

- **SQLAlchemy/Laravel were invisible in `--help` and packaging metadata**
  — both frameworks were fully supported (0.8.0/earlier) but the CLI
  `description`, the `--models` help text, `pyproject.toml`'s `description`
  and `keywords`, and the manual's intro copy / `--table-map` FAQ still
  only mentioned Rails/Prisma/Django, and `--table-map`'s help called
  itself "Rails only" despite Laravel consuming it too. All now list every
  registered framework; a new test asserts every registered framework
  overlay name appears in `--help`, so a future overlay addition can't
  silently repeat this drift.

- **Viewer: coupons/order_coupons still landing far apart after the L
  layout fix** — a follow-up to the earlier group-obstacle direction fix
  (0.8.0): gridLayout's depth-1 row, when it wraps into 2 physical
  sub-rows, alternates them above/below the hub with no notion of whether
  a depth-1 node has its own depth-2+ children. A childless depth-1
  sibling flipped to the "up" band costs nothing, but a depth-1 node that
  IS a parent gets stranded from its children, which always flow downward
  regardless of which band the parent landed in. Depth-1's row is now
  stable-partitioned (parents-with-descendants first) right before the
  wrap decides sub-row membership. Demo measurement: the
  coupons/order_coupons gap went from 716px to 216px (and now sit almost
  directly above/below each other on the x axis too).

- **Viewer: turning Auto-expand off dropped every table it had pulled in**
  — `getDisplayTables()` re-evaluated the display set the instant the
  toggle flipped, so a still-unchecked auto-expanded table vanished
  immediately, reading as "throw away what was shown" instead of "stop
  expanding further". A new `retainedExpandedTables` set now freezes
  exactly those tables at the ON→OFF instant so they stay on screen — with
  a finer-dashed `KEPT` border and node/list tooltips distinct from a live
  `AUTO` table — until promoted (the node's `＋`, or its now-unlocked list
  checkbox), removed (`⊖`), banned, or the overview is reset. Repeatedly
  toggling Auto-expand on and off no longer creeps the display outward:
  turning it back on clears the kept set and recomputes the expansion from
  scratch. Persisted through `localStorage`, named views, and share links
  (old saves/links without the new field, or with a corrupted/foreign
  value, load as an empty kept set rather than failing).
- **Viewer: a table could reappear off-screen after "None" then re-checking
  it** — `refreshView()` decided whether a table was "newly visible" (and
  therefore worth re-fitting the viewport for) by checking `nodePos`'s own
  keys, but `nodePos` deliberately keeps a table's last coordinate even
  after it leaves the display set (so a manually-dragged layout survives
  toggling Auto-tidy-off tables in and out). A table that had been shown
  before and was re-checked therefore still had a stale leftover entry
  there, so it was wrongly treated as already on screen and the viewport
  was never refit — silently leaving it wherever the layout happened to
  place it, sometimes off-screen with no visible cue to scroll or pan.
  `refreshView()` now tracks the actual previously-rendered display set
  instead, always re-fits going from 0 displayed tables to 1+, and always
  re-fits after Auto-tidy repacks the whole layout.

## [0.9.0] - 2026-07-19

### Added

- **`sources[].type: sqlalchemy.models`** (backlog F1) — a new typed input
  source that statically parses SQLAlchemy declarative models (a single
  `.py` file or a directory, recursively) with AST analysis only — no
  import, no execution, no SQLAlchemy dependency. Recognizes both the
  classic `declarative_base()` and the 2.0 `DeclarativeBase` styles:
  `Column(...)`/`mapped_column(...)` with explicit type objects,
  `ForeignKey('table.col')` → belongs_to (has_one when the column is
  unique), and `relationship(secondary=...)` → many-to-many.
  `--models`/`models` auto-detection recognizes SQLAlchemy projects by
  content. Known limits: an annotation-only column (`Mapped[int]` with no
  type argument) keeps the column with an empty type, and an
  annotation-only `relationship()` (target named only in the annotation,
  no first argument) is not picked up — declare the target explicitly.
- **`sources[].type: laravel.models`** (backlog F2) — a new typed input
  source that statically parses a directory of Laravel Eloquent model
  `*.php` files (typically `app/Models`; `vendor/` always excluded) with
  regexes over comment-stripped source — no PHP runtime, never executes
  the input. `hasMany`/`hasOne`/`belongsTo`/`belongsToMany` (pivot table
  kept as `through`) and the `morph*` family (polymorphic) become
  associations. Association-only / DB-first, like Rails models: pair it
  with a live database (or another physical source) for the column layer.

### Changed

- **Viewer: obstacle avoidance picks the cheapest direction** (backlog L) —
  when auto-placement must push a table out of a group frame it overlaps,
  the push now goes down, left, or right, whichever clears the overlap
  with the least travel (previously always down). A table shallowly
  overlapping a tall frame's side edge no longer travels the full frame
  height; related tables land beside their group instead of far below it.

## [0.8.0] - 2026-07-19

### Added

- **`--emit-mermaid FILE.mmd`** — writes a
  [Mermaid](https://mermaid.js.org/syntax/entityRelationshipDiagram.html)
  `erDiagram` export of the final schema alongside the HTML (`-` for
  stdout; the HTML is still generated either way): tables, columns (coarse
  `type`, PK/FK markers), and relationships (crow's-foot cardinality —
  one-to-one/one-to-many/many-to-many). This is the same lightweight
  diagram content the viewer's own Mermaid Copy/Download buttons already
  produce for whatever subset of tables is currently on screen, now
  available non-interactively for the whole schema (or whatever `--only`/
  `--exclude` narrowed it to). Does not include notes/groups.
- **`--emit-plantuml FILE.puml`** — writes a
  [PlantUML](https://plantuml.com/ie-diagram) entity-relationship export of
  the final schema alongside the HTML (`-` for stdout; the HTML is still
  generated either way): entities, columns (coarse `type`, PK/FK markers),
  and relationships (crow's-foot cardinality), mirroring the viewer's own
  PlantUML Copy/Download buttons but non-interactively for the whole schema
  (or whatever `--only`/`--exclude` narrowed it to). Does not include
  notes/groups.
- **`sources[].type: dbml`** (backlog P4) — a new typed input source that
  statically parses a [DBML](https://dbml.dbdiagram.io/docs/) file: tables,
  columns, indexes, primary keys (including composite, via an
  `indexes { (a, b) [pk] }` entry), and `Ref` relationships (all four
  cardinality symbols, inline on a column or as a standalone/block
  statement) — no DBML library dependency. Same authority rank as
  `rails.schema` (a declared physical schema document); a `Ref`-derived
  foreign key carries the same schema-FK provenance. `TableGroup`, a
  standalone `Note` object, and a composite (multi-column) `Ref` are out of
  scope this round — recognized and skipped with a file:line warning, never
  silently dropped.
- **`sources[].type: mermaid.er`** (backlog P5) — a new typed input source
  that statically parses a Mermaid `erDiagram`: entity blocks (columns,
  `PK`/`UK`; `FK` is a display-only hint) and relationship lines
  (crow's-foot cardinality mapped onto belongs_to/has_one/
  has_and_belongs_to_many, the label becoming the association name — no
  `foreign_key`, since a relationship line names no column). The lowest-
  authority input source (below even `--models` code parsing), since a
  Mermaid column's type is free text jotted down while sketching. MVP
  scope: a single standalone `.mmd`/`.mermaid` file, no Markdown-fence
  extraction yet.
- **Viewer: Align Right / Align Bottom** (backlog V1) — the multi-select
  panel's Align section gains two buttons alongside the existing Left/Top/
  Center/Middle ones.
- **Viewer: promote an auto-expanded table to an explicit selection**
  (backlog V2) — a table shown only because auto-expand pulled it in as a
  neighbor (dashed border, its list checkbox previously locked) can now be
  promoted to an explicit root: a new ＋ button on the node header, and the
  list checkbox itself unlocks for this specific case (still locked while
  focused, where checkboxes are ignored for visibility entirely).
- **Viewer: groups as an auto-layout obstacle** (backlog V3) — gridLayout
  and the incremental single-table-placement path now nudge a freshly
  auto-placed table clear of any other group's frame it would otherwise
  land inside, instead of leaving it to visually overlap the group. Never
  touches an already-positioned table (a manual drag is never overridden);
  a schema with no groups configured is completely unaffected.

## [0.7.2] - 2026-07-18

### Added

- **Notes/Groups in the Excel workbook** (backlog #4) — `--excel` now renders
  configured notes and groups instead of silently ignoring them (the
  `write_excel(notes=, groups=)` parameters were wired but unused since notes/
  groups Phase 1). A **Notes** sheet (one row per note: id/scope/target/
  title/text/links, sorted by id) and a **Groups** sheet (one row per group:
  id/title/color/tables, sorted by id) are appended when either is
  configured; the overview sheet gains a trailing **Group** column (the
  table's group title, or blank) when any groups are configured. Both
  additions are omitted entirely — not left present-but-empty — when there
  are no notes/groups, so a run with neither produces byte-identical output
  to before this feature.
- **`--emit-dbml FILE.dbml`** (backlog #5) — writes a minimal
  [DBML](https://dbml.dbdiagram.io/docs/) export of the final schema
  alongside the HTML (`-` for stdout; the HTML is still generated either
  way): tables, columns (with `sql_type` preferred over the coarse `type`
  shorthand for fidelity), primary keys, indexes, single-column-FK
  relations (`Ref:`), and table comments (`Note:`). This is the export half
  of DBML support — DBML as an *input* source is a later, separate piece of
  work that this fixes the IR↔DBML mapping for. Deliberately minimal:
  `notes`/`groups` and DBML's own `Project`/`TableGroup` blocks are out of
  scope this round. `Ref:` generation only ever considers a `belongs_to`
  with a foreign key — never `has_one`/`has_many`/
  `has_and_belongs_to_many` — because a `has_one`'s `foreign_key` is
  ambiguous across providers (most treat it as a column on the declaring
  table, but Rails' hand-written `has_one foreign_key:` names a column on
  the *other* table instead) and the schema alone can't tell which provider
  produced a given one; a polymorphic `belongs_to` is skipped silently, and
  a `belongs_to` whose target has no single-column primary key is skipped
  with a stderr warning (never a hard failure). Deterministic: the same
  schema always renders the same DBML text. Purely additive: existing
  HTML/Excel/`--emit-json`/`--emit-config`/`--emit-digest` output is
  untouched; not combinable with `--diff` (a usage error, exit 2), same as
  every other output-generating flag.

## [0.7.1] - 2026-07-18

### Added

- **`--emit-digest FILE.md`** (backlog #3) — writes a token-efficient Markdown
  digest of the final schema, with design notes, meant for pasting into or
  reading by an LLM/agent instead of the raw schema or the full `--emit-json`
  snapshot (`-` for stdout; the HTML is still generated either way). Projects
  the same canonical schema `--emit-json` does (same deterministic ordering,
  same dangling-association pruning), but drops provenance/`sources` and, by
  default, a column's `nullable`/`default`/`sql_type` to spend the token
  budget on meaning rather than every DB-level nuance (`--digest-verbose`
  adds those three back). Global/table/relation notes — the one thing a
  digest carries that the raw schema can't — render inline: a global note as
  an intro paragraph, a table note under its table's heading, a relation note
  appended to the association line it targets. `groups` is intentionally
  never rendered (a viewer layout aid, not schema meaning). Each table
  becomes a heading, one bullet per column, and one compressed `Rel:` line
  summarizing its associations; a table with no associations omits that
  line. Deterministic: the same schema always renders the same Markdown.
  Purely additive: existing HTML/Excel/`--emit-json`/`--emit-config` output
  is untouched; not combinable with `--diff` (a usage error, exit 2), same as
  every other output-generating flag.

## [0.7.0] - 2026-07-18

### Added

- **`--emit-json FILE.json`** — writes a canonical, machine-readable JSON
  projection of the final schema (tables/columns/indexes/associations plus
  resolved notes/groups) alongside the HTML, wrapped with a `sha256` content
  fingerprint (`-` for stdout; the HTML is still generated either way). A
  fixed key allowlist (no internal/plugin keys), deterministic column/index/
  association ordering, and 5-value association provenance (declared/manual/
  db_fk/schema_fk/inferred) make the snapshot diff-friendly and stable across
  table/notes/groups/sources reordering — same input, byte-identical output.
  Purely additive: existing HTML/Excel output is untouched.
- **`--emit-config FILE`** — writes the final merged schema as a
  config-authoring file (YAML if `.yml`/`.yaml`, JSON if `.json`, `-` for
  stdout as JSON) that can be re-imported via `--config` for a
  semantically-equivalent ("level1") round trip: same tables, columns,
  types/nullability/defaults, primary-key column sets (composite PKs
  re-derived from column flags, not the possibly-truncated `primary_key`
  field), indexes as (columns, unique) sets, associations as (type, target,
  foreign_key, through, polymorphic) tuples, comments, notes, and groups.
  Not a byte-identical round trip: provenance, `sources`, and config
  drop/`*_mode` operations don't survive one pass through the merged IR. A
  handful of config-load/validation rules were relaxed to make the reimport
  possible: a non-drop index no longer requires a `name`; a relation note's
  `foreign_key`/`name`/`through`/`assoc_type`/`polymorphic` now distinguish
  an explicit `null` (must be absent on the match) from an omitted key
  (wildcard); a polymorphic association's target is no longer required to
  name a real table, and a polymorphic relation note survives `--only`/
  `--exclude` filtering as long as its source table does; a Rails-only
  (`schema_missing`) table's association foreign_key is no longer required
  to name a real column. The YAML writer is deterministic (sorted keys,
  literal block style for multi-line note text) and always quotes any plain
  scalar that YAML's own implicit-typing rules would otherwise misread as a
  bool/int/float on the next load (the "Norway problem"). Purely additive:
  existing HTML/Excel/`--emit-json` output is untouched.
- **`--diff SNAPSHOT.json`** — a CI drift gate: compares this run's schema
  against a previously-saved `--emit-json` snapshot at "level1" (materially
  the same schema, not byte-identical — the same notion `--emit-config`
  round trips to) and exits instead of generating any output. `added` =
  present in this run only, `removed` = present in the snapshot only, at
  every level (tables, then each common table's columns/indexes/
  associations, plus notes/groups); indexes match on `(columns, unique)`
  (name-blind), associations match on `(type, target, name, foreign_key,
  through, polymorphic)` with provenance/sources ignored unless
  `--diff-provenance` is passed. Exit 0 when identical, 1 when different
  (`--diff-exit-zero` to report without failing), 2 on a usage error or an
  unreadable/invalid snapshot. `--diff-format text` (default) or `json`
  (deterministic, for scripting). A matching snapshot `fingerprint` short-
  circuits the comparison. Not combinable with `--emit-json`/`--emit-config`/
  `--excel` (a `--diff` run is comparison-only). Like `--emit-config`, an
  empty-string default vs. no default at all isn't distinguished by any
  provider, so it's the one change `--diff` can't detect — a known level1
  limit, called out in `--diff --help` and the manual.
- The `--emit-json` snapshot shape and its `sha256` fingerprint are the stable
  **format 1** contract, versioned by the top-level `format` field — a breaking
  change to the projection bumps it (to `format` 2, …) rather than silently
  altering what existing consumers parse. Two properties of that contract worth
  stating outright: provenance is **association-limited** (a table, column, or
  index records no "which input won it" marker — only associations do); and an
  empty-string column default and no default at all are indistinguishable to
  every provider on read, so that one difference round-trips through neither
  `--emit-config` nor `--diff`.

## [0.6.0] - 2026-07-18

### Added

- **notes (Phase 1)** — a new config `notes:` list attaches design decisions,
  operational rules, and ADR links to a table, a relationship, or the whole
  diagram. A pure sidecar: it never touches physical schema, merge precedence,
  or association provenance. Two-stage validation (syntax at load, semantics
  against the final merged IR); every error names the offending note id.
  Plain-text only, HTML-escaped, with link URLs restricted to http(s). The
  viewer shows table/relation notes in the detail panel and a global note in
  the legend, and folds note text into both the filter and the Highlight
  search; hidden tables suppress their notes. `--only`/`--exclude` drop any
  note whose endpoint table(s) didn't survive. A notes-free config stays
  byte-for-byte identical (no `notes` key), so the sidecar is inert for
  existing use.
- **groups (Phase 1)** — a new config `groups:` list (`{id, title?, tables,
  color?}`) draws a labeled, rounded frame behind a set of related tables,
  mirroring notes end to end as a pure sidecar. Two-stage validation (unique
  id, non-empty `tables`, no within-group duplicate, hex `color`; every member
  exists in the merged IR; no table may belong to two groups). The viewer
  draws backmost frames sized to their displayed members and follows node
  drags live; drag a group by its title chip to move every member at once;
  a toolbar toggle shows/hides all frames; PNG/SVG export includes them.
  `--only`/`--exclude` trims membership and drops any group left empty. A
  groups-free config stays byte-for-byte identical (no `groups` key).
- Typed `sources[]` entries that parse **nothing** (e.g. a Prisma project declared as
  `rails.models`) are now a hard error naming the source id and the layout the type
  expected, instead of a silently empty success. A new per-source `allow_empty: true`
  opts back into accepting an empty result; `rails.project` passes the flag down to
  both of its expanded halves.
- Prisma: composite `@@id([...])` becomes a composite primary key (list form, with
  `primary` flags on the member columns); a single-field `@@unique([x])` now carries
  the same 1:1 signal as an inline `@unique`; a relation whose `fields:` column is
  `@map`ped now reports the real column name as its foreign key.
- Django: `GenericForeignKey` surfaces as a polymorphic `belongs_to` (details-pane
  only, no edge — same treatment as a Rails polymorphic association); an FK whose
  target can't be resolved statically (swappable `AUTH_USER_MODEL`, contenttypes'
  `ContentType`, ...) keeps its column and skips only the edge; two apps defining
  models with the same class name now both keep their tables (previously one
  silently overwrote the other), with bare references preferring the same app.
- A shared provider contract suite (`tests/test_provider_contract.py`) now holds every
  input provider (`rails.models`, `prisma.models`, `django.models`, `rails.schema`) to
  the same checks — typed dispatch, standalone HTML/Excel generation, DB-layer merge,
  1:N / 1:1 / M:N / self-reference, association provenance, empty-input diagnostics —
  over one common fixture domain, plus advanced per-framework fixtures (composite
  keys, named/self relations, explicit m2m, app collisions, swappable models).
- README and the manual (EN/JA) document the **verified versions** of every input:
  MySQL 8.4 / PostgreSQL 16 (CI, real servers), CPython's bundled SQLite, the Rails
  7.x/8.x `schema.rb` format, the Rails 7.x association DSL, Prisma 5/6 schema
  language, Django 4.2/5.x models.

### Fixed

- Prisma: a 1:N **self-relation** (`parent`/`replies`) and mixed **named relations**
  are no longer misread as implicit many-to-many — the m2m pairing now matches
  `@relation` names on both sides instead of "the other model declares some list".
- Prisma: a typed `prisma.models` source pointing at a directory without a
  `schema.prisma` now exits with a clear message instead of a `StopIteration`
  traceback.

## [0.5.0] - 2026-07-17

### Added

- New `rails.schema` provider: statically parses a Rails `db/schema.rb` file (columns,
  primary keys, indexes, real foreign keys) into a new `schema` layer kind — no live
  database and, crucially, **no Ruby execution** required. A `schema.rb`-derived
  foreign key merges as a **schema FK** (a new teal badge in the viewer, its own
  "schema FK" column in the Excel `--excel` export), reconciled against a covering
  declared/DB-FK association exactly like a live DB FK already is.
- Config gains a typed **`sources:`** list — `{ id, type, path }` entries that name
  their own input kind explicitly instead of relying on `--models`/`models`
  auto-detection. Every registered framework overlay gets a `<name>.models` type for
  free (`rails.models`, `prisma.models`, `django.models`, and any `--adapter`-registered
  overlay's own), plus the new `rails.schema` type and a `rails.project` macro that
  expands a Rails app root into both its `rails.schema` and `rails.models` halves.
  `sources` and `models`/`--models` are independent and both apply if both are given.
- Merge authority order extends for the new `schema` layer: physical facts (column
  types, indexes, primary keys) follow **Config > live DB > rails.schema > models**;
  associations/comments (logical names) follow **Config > models > rails.schema > DB**.
- An untyped `--models`/config `models` path pointing directly at a `schema.rb` file
  now auto-detects as `rails.schema` (with a stderr note suggesting `sources[].type`
  to make it explicit), and ambiguous auto-detection (a path matching more than one
  framework overlay) now prints which frameworks matched and which one won, instead of
  resolving silently.

## [0.4.1] - 2026-07-16

### Fixed

- Viewer: the table list's relation-count badge and 🚫 ban button now stay pinned to
  the row's right edge regardless of table name length or whether a logical name is
  present (previously they drifted, sitting right after the name when no logical
  name filled the row). Long table names wrap instead of being truncated with an
  ellipsis.

## [0.4.0] - 2026-07-16

### Added

- `erdscope demo`: try erdscope instantly with no database of your own. Builds the
  sample e-commerce database (the same schema as `examples/demo_shop.db`) in a temp
  directory, runs it through the normal pipeline, and opens the result in a browser.
  Fixes the pip-installed quickstart: `pyproject.toml` ships this project as a single
  `erd.py` module, so `examples/demo_shop.db` was never actually reachable after
  `pip install erdscope`. Every other flag still applies (`--only`, `--excel`, ...);
  config auto-discovery is force-disabled and an explicit `--config` is ignored with a
  warning, so the demo is deterministic regardless of the cwd. New `--no-open` flag
  skips the automatic browser launch (a no-op outside `demo`)
- CI: a `db-integration` job runs `tests/test_db_integration.py` against real MySQL 8.4
  and PostgreSQL 16 service containers, in parallel with the existing `test` job.
  Verifies table/comment/index/FK extraction (including 1:1 promotion from a unique FK,
  composite primary keys/indexes, and PostgreSQL expression indexes) and, for each
  engine, asserts the PyMySQL/psycopg driver path and the dependency-free mysql/psql
  CLI fallback path produce byte-identical output — the regression test for the NULL
  default bug below. Skips cleanly (no database required) unless `ERDSCOPE_IT_MYSQL_URL`
  / `ERDSCOPE_IT_POSTGRES_URL` are set, so it's safe inside a plain `unittest discover`
- Config file: `engine: "sqlite"` is now accepted alongside `"mysql"`/`"postgres"`.
  `database` is then a local file path (relative or absolute), not a database name,
  assembled into a `sqlite:///` URL that round-trips exactly with the CLI's
  `sqlite:///` handling. `host`/`port`/`user` don't apply to a local file and are
  rejected with a clear error rather than silently ignored; paths containing `?`,
  `#`, or control characters are rejected up front because the path is pasted into
  a URL that is re-parsed downstream

### Fixed

- MySQL CLI fallback (no PyMySQL installed): a column with no default was getting a
  literal `default: 'NULL'` (the four-character string) instead of no default at all.
  `mysql --batch` prints SQL NULL as the bare, unescaped word `NULL` (the `\N`
  escape is the `SELECT ... INTO OUTFILE` / `mysqldump` spelling, not the batch
  client's) — which `_unescape_mysql_field()` didn't recognize, so it passed
  straight through as data.
  Only the CLI fallback path was affected; PyMySQL already mapped `None` to `''`. Fixed
  by also mapping the bare `NULL` literal to `''` in `_unescape_mysql_field()` (accepted
  trade-off, documented in code: a column whose comment/default text is genuinely the
  word "NULL" is now indistinguishable from an actual SQL NULL on this path)

### Changed

- Project metadata and module docstring updated to reflect SQLite support and the
  three-source (DB / code / config) model

## [0.3.0] - 2026-07-14

### Added

- SQLite support: `erdscope sqlite:///path/to/app.db`. Reads tables, columns,
  primary keys, foreign keys, unique/1:1 constraints, and indexes via Python's
  built-in `sqlite3` module — zero dependencies, nothing to install. A ready-to-run
  sample database ships in `examples/` (`examples/demo_shop.db`), with
  `examples/README.md` explaining how to try it
- Pluggable database adapters and framework overlays: engines and code parsers are
  now registered classes (`DBAdapter` / `FrameworkOverlay`). Load a custom one at
  runtime from a plugin file with `--adapter path/to/plugin.py` (or config
  `adapters:`) — no rebuild, works against the single-file `erd.py` or the pip install
- Three input sources, any one sufficient (a database is no longer required): the
  DB, application code (`--models`), and a config `tables:` schema now merge as
  layered providers (database → code → config). Config can declare or patch a full
  schema — add/override/drop tables, columns, indexes, and associations — with
  two-phase (syntactic + semantic) validation
- `--models` is repeatable and merges multiple frameworks in order

### Changed

- `erd.py` is now a build artifact assembled from split sources under `src/erdscope/`
  by `tools/build_single_file.py` (CI verifies it stays in sync). Distribution is
  unchanged: still a single, zero-dependency file

## [0.2.0] - 2026-07-10

### Added

- PostgreSQL support: `erdscope postgres://user@host:5432/db` (or `postgresql://`),
  with an optional `?schema=name` (default `public`). Reads tables, columns, comments,
  indexes, and FK constraints from `pg_catalog`; identity/serial columns are marked
  like MySQL's auto_increment; views and individual partitions are excluded
- Connects via psycopg (v3) or psycopg2 when installed, falling back to the `psql`
  CLI (`COPY … TO STDOUT`) with zero dependencies — both paths produce byte-identical
  output. New pip extra: `erdscope[postgres]`
- Config files gain an `engine` key (`"mysql"`, the default, or `"postgres"`, which
  also switches the default port to 5432)

## [0.1.0] - 2026-07-10

### Added

- Single-file, zero-dependency Python CLI for generating interactive ER diagrams from MySQL databases
- Database-first design: reads tables, columns (with SQL types, defaults, extras), comments, indexes, and real FK constraints from `information_schema`
- Code semantics: merge Rails, Prisma, or Django associations with `--models` flag; visually distinct edge types (declared, DB-FK, inferred)
- Interactive HTML viewer with focus/depth/dependency filtering, two-level hiding, and comprehensive table/column search (regex and case-toggle support)
- Named views and shareable links to preserve specific diagram states
- Readable automatic layouts with viewport-aware packing, crossing reduction, drag-to-snap with guide lines, multi-select align/distribute, and Auto-tidy
- Multiple export formats: PNG (2x), SVG, Mermaid, PlantUML, and Excel table-definition workbooks with customizable templates
- Logical names feature: display database comments alongside physical table names with independent modes for live view and exports
- Config file support (`.erdscope.json`, `.yml`, `.yaml`) with auto-discovery and CLI flag overrides
- Excel workbook generation with per-table detail sheets (columns, defaults, keys, comments, indexes, associations)
- Dark mode, print stylesheet, and resizable/collapsible panes
- Built-in `?` help popup in the generated HTML (shortcuts, mouse gestures, link to the online manual)
- PyPI package distribution with `erdscope` CLI entry point
- Comprehensive test suite (unit and E2E browser automation) with optional openpyxl and Playwright support
