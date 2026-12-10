# Engineering workflows

## Generate a diagram

The normal product workflow is implemented by `src/erdscope/cli.py`:

1. Resolve CLI/config and optional plugins.
2. Fetch zero or one database layer.
3. Parse zero or more model sources in order.
4. apply config schema and manual relation layers.
5. Merge, reconcile, validate, optionally infer, and filter.
6. Write self-contained HTML and optional XLSX or additive schema projections (`--emit-json`, `--emit-config`, `--emit-digest`, `--emit-dbml`, `--emit-mermaid`, `--emit-plantuml`).

For CI or batch projection jobs, `--no-html` skips the HTML write, but it must be paired with at least one `--emit-*` flag or `--excel`; it cannot be combined with `-o/--output`. This keeps output paths unambiguous while allowing schema artifacts without an unwanted diagram.

Useful smoke commands:

```bash
python3 erd.py demo --no-open
python3 erd.py sqlite:///examples/demo_shop.db -o /tmp/shop.html
python3 erd.py --config erdscope.example.yml -o /tmp/config.html
```

The last command uses the example config as a schema source; YAML requires PyYAML.

## Change Python behavior

1. Find the owning split fragment using [Source map](../architecture/source-map.md).
2. Edit only `src/erdscope/`, never `erd.py`.
3. Add the narrowest unit/pipeline test.
4. Run focused tests, then the full suite.
5. Regenerate and verify the committed artifact:

```bash
python3 tools/build_single_file.py
python3 tools/build_single_file.py --check
```

Because fragments form one flat module, verify symbols are defined before use in `tools/build_single_file.py::MODULES` order. Files placed in `db/` or `frameworks/` are auto-included.

## Add or modify a database adapter

Built-in adapters subclass `DBAdapter` and use `@register_adapter` (`src/erdscope/db/base.py`). Define schemes, provider name/label, and `fetch(url) -> tables IR`.

For a built-in engine:

1. Add or edit `src/erdscope/db/<engine>.py`.
2. Normalize engine metadata to the shared IR, preserving deterministic table/column/index ordering.
3. Keep connection locations password-free in ProviderResult metadata.
4. Test URL parsing, catalog edge cases, PK/index/FK extraction, unique-FK `has_one`, and missing dependency behavior.
5. If a driver and CLI fallback exist, prove byte-identical output using real integration coverage.
6. Rebuild `erd.py`.

For an external runtime integration, a trusted plugin can import `DBAdapter`/`register_adapter` from `erd` and register via `--adapter` or config `adapters`. Plugin imports execute arbitrary code with process privileges; do not load untrusted paths.

## Add or modify a framework overlay

Subclass `FrameworkOverlay`, assign a unique `name` and detection `priority`, implement `detect(root)` and `build(root, table_map)`, then decorate with `@register_overlay` (`src/erdscope/frameworks/base.py`).

- Detection is first-match by `(priority, name)`; marker-based overlays (Rails/Django/Prisma/Laravel) use shallow root-level checks, while content-based overlays such as SQLAlchemy must recurse as deeply as `build()`.
- Registration is a contract boundary: names, priorities, accepted-input descriptions, and required methods are validated, and same-name registrations replace earlier classes. `build()` results are validated as `ProviderResult`s at both typed and untyped dispatch; framework output may be sparse, unlike the complete table contract required from DB adapters.
- Framework fragments have lower physical authority than DB but higher logical authority. SQLAlchemy contributes declarative columns and relationships; its empty 2.0 declarative-base subclasses are not models. SQLAlchemy 2.0 `Mapped[...]`, `Optional[...]`/`| None`, and collection annotations can supply coarse column type, nullability, relationship target, and cardinality when calls omit those details; annotation-only relationships still need a statically resolvable target. Laravel is association-only so DB columns survive the merge, and a project-root path is narrowed to `app/Models` before parsing; Laravel’s priority keeps Rails’ weak directory marker from claiming that root on case-insensitive filesystems.
- Multiple `--models` sources merge in order.
- Explicit typed sources are dispatched through `src/erdscope/sources.py`, including `<overlay>.models` registrations such as `sqlalchemy.models` and `laravel.models`; `dbml` contributes a schema layer, while `mermaid.er` contributes a lowest-authority sketch layer.
- Static parsing cannot resolve every dynamic framework feature; expose actionable warnings or allow config/table-map correction rather than guessing silently.

Add representative fixture projects and provider-contract tests. For SQLAlchemy, cover AST detection, declarative-base exclusion, FK/relationship deduplication, self-reference, and missing table-name warnings (`tests/test_sqlalchemy_provider.py`). Include an explicit-target test when documenting annotation-only relationship behavior; target inference from annotations alone is not currently supported. For Laravel, cover both an `app/Models` directory and a project root, association-only output, pivot/polymorphic relations, table mapping, vendor exclusion, and dynamic-target warnings (`tests/test_erd.py`). Confirm framework-only usage works without a DB and that DB physical columns remain authoritative.

## Change merge or config behavior

Read [Schema merge domain](../domain/schema-merge.md) first. Changes usually span:

- contract/normalization: `ir.py` or `header.py`;
- merge identity/authority/reconciliation: `merge.py`;
- config syntax: `config.py`;
- semantic validation/provider construction: `providers.py`;
- output compatibility: `cli.py:serialize_for_viewer()`.

Test both direct merge behavior and the final serialized HTML payload. Preserve first-seen ordering, sparse-field semantics, and two-phase validation.

## Change the viewer or exports

### Non-HTML schema projections

The CLI can write additive projections alongside HTML: `--emit-json` (canonical snapshot), `--emit-config` (re-importable authoring config), `--emit-digest` (compact agent/LLM Markdown, optionally verbose), `--emit-dbml`, `--emit-mermaid`, and `--emit-plantuml`. The format-specific renderers live in `src/erdscope/emit.py`, `digest.py`, `dbml.py`, `mermaid.py`, and `plantuml.py`; `--diff` instead compares a prior JSON snapshot and must not be combined with output-generating flags. Preserve deterministic ordering and test the corresponding `tests/test_emit_*.py` or `tests/test_diff.py` contract.

### Viewer

Edit `src/erdscope/viewer.html`, not the inlined copy in `erd.py` or generated `docs/index.html`. The viewer now includes the Schema Grid/Data Dictionary, which defaults its filter to **Table Name** (the All Fields and Column Name scopes remain available), interactive note editing and Config JSON export, proposed ToBe table/column editing, persisted unsaved changes with Config/Updated HTML export, and a clean Discard/reload path. Persisted config must not be created on an unmodified page load. The current overview supports persisted Vertical, Horizontal, and viewport-scored Auto orientation (Focus remains Vertical), and relation routing is straight-first with bounded orthogonal obstacle avoidance before Bézier fallback. Updated-HTML export must replace embedded schema payloads even when the source document uses CRLF. The legend is a passive overlay so it does not intercept diagram clicks or drags; only its controls and note links are interactive. Modal handling is centralized: background clicks close the targeted backdrop, while Escape closes only the top-most open modal before lower-priority Escape behavior runs. E2E changes should cover the affected modal/export/persistence behavior as well as orientation persistence/selection, layout scoring or routing behavior, and the existing generated-artifact checks.

```bash
python3 -m unittest tests.test_e2e -v
python3 -m unittest tests.test_schema_grid tests.test_notes tests.test_proposed_schema -v
python3 tools/build_single_file.py
python3 docs/gen_demo.py
python3 docs/gen_shots.py
```

Then verify `python3 tools/build_single_file.py --check` and inspect `git diff`. `docs/index.html` is deterministic and must be committed when changed. Screenshots are rendering-dependent; CI smoke-tests generation but does not require byte identity. Recent viewer changes are covered by `tests/test_e2e.py`: all five modal types close on background click, and a stacked-modal Escape closes only the top layer; align-right/bottom actions affect multi-select only; auto-expanded neighbors can be promoted to explicit roots; turning Auto-expand off retains unchecked expansion results as `KEPT` until promotion, removal, banning, or reset; named views/share links and reload preserve valid retained state while old or invalid payloads fall back safely; and the actual rendered set—not cached `nodePos` coordinates—drives viewport refit when tables reappear. Group frames repel only freshly auto-placed tables; a depth-1 node with deeper children stays in the same below/above band as those children when the row wraps. For group-frame conflicts, the bounded resolver chooses the least-travel direction among down, right, and left, with deterministic down > right > left ties; it never moves up. Avoid `"""` in viewer source because the builder embeds it in a raw triple-double-quoted string.

### Excel

Edit `src/erdscope/exporters.py`. Keep stdlib-only generation and the five-cell style-template contract used by `excel-template.xlsx`. When notes/groups are configured, the exporter appends sorted Notes/Groups sheets and adds a Group column to the overview; with neither configured, those additions remain omitted for compatibility. Run Excel tests, including `tests/test_excel_notes_groups.py`, with optional `openpyxl` installed for round-trip validation.

## Change the demo and examples

`examples/showcase/` is a committed review fixture in addition to the zero-setup demo. It runs equivalent SQLite, config-only, and SQLAlchemy-model inputs through the CLI and commits HTML, XLSX, JSON, Digest, DBML, Mermaid, and PlantUML outputs. After provider, exporter, or output behavior changes, rebuild the single-file artifact and regenerate it:

```bash
python3 tools/build_single_file.py
python3 examples/showcase/generate.py
python3 examples/showcase/generate.py --check
```

`--check` compares text/binary outputs byte-for-byte, XLSX by ZIP entry names and uncompressed XML, and the SQLite input by semantic schema signature. `tests/test_showcase.py` and CI enforce this review surface.

`erdscope demo` uses embedded SQL from `src/erdscope/demo.py`, creates a temp SQLite database, disables config discovery, and runs the normal pipeline. This exists because pip packages only `erd.py`; installed code cannot rely on `examples/demo_shop.db` being present.

When changing sample schema/content:

1. Update the canonical embedded/sample-building logic as appropriate.
2. Rebuild `examples/demo_shop.db` with `python3 examples/build_demo_db.py`.
3. Run `tests/test_demo.py`.
4. Regenerate `docs/index.html` and screenshots.
5. Confirm demo flags such as filters and Excel still use normal pipeline behavior.

## Documentation workflow

- User command/reference changes belong in `README.md` and both manuals where relevant.
- `docs/index.html` is generated by `docs/gen_demo.py`.
- Keep English/Japanese manuals aligned for user-visible features.
- This wiki is an engineering map; link to manuals rather than cloning their complete CLI reference.

## Release workflow

The current `.github/workflows/release.yml` triggers on `v*`, builds wheel/sdist, then runs a `verify` job before publishing to PyPI through trusted publishing/OIDC. Before checkout, verification uses the repository-qualified GitHub CLI to locate and wait for the tagged commit's `ci.yml` run; it then checks that the tag matches `pyproject.toml`, that `CHANGELOG.md` has the version heading, and that the built wheel installs and passes `erdscope --version` plus `erdscope demo`. `publish` depends on both build and verify. It does not independently run the full CI matrix, so treat successful pre-tag verification as mandatory.

Recommended sequence:

```bash
python3 -m unittest discover -s tests -v
python3 tools/build_single_file.py --check
python3 docs/gen_demo.py
git diff --exit-code docs/index.html
python3 docs/gen_shots.py
python -m build
```

Also check that `pyproject.toml` version, `CHANGELOG.md`, and tag agree, and that generated `erd.py` is committed. See [Operations and testing](../operations-and-testing.md) for optional dependencies and real-DB checks.
