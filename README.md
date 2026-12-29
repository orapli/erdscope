<p><a href="https://orapli.github.io/erdscope/try.html"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-hero-dark.png">
  <img src="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-hero.png" alt="erdscope: your SQL, database, or code as one interactive ER diagram file. Paste your SQL to try it" width="100%">
</picture></a></p>

<div align="center">

[Website](https://orapli.github.io/erdscope/) · [Live demo](https://orapli.github.io/erdscope/demo.html) · [Recipes](https://orapli.github.io/erdscope/recipes.html) · [User manual](https://orapli.github.io/erdscope/manual.html) · [日本語 README](https://github.com/orapli/erdscope/blob/main/README.ja.md)

[![CI](https://github.com/orapli/erdscope/actions/workflows/ci.yml/badge.svg)](https://github.com/orapli/erdscope/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/erdscope?color=1d4ed8)](https://pypi.org/project/erdscope/)
[![Python](https://img.shields.io/badge/Python-3.9%2B-1d4ed8)](https://pypi.org/project/erdscope/)
[![License](https://img.shields.io/badge/license-MIT-1d4ed8)](https://github.com/orapli/erdscope/blob/main/LICENSE)

</div>

The diagram is a single HTML file. Send it to someone and they only have to open it. Your schema is not uploaded anywhere.

[**Try it with your SQL**](https://orapli.github.io/erdscope/try.html) in the browser, with nothing to install:

[![Paste CREATE TABLE statements, get a diagram, focus on related tables, save it as one HTML file](https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/tour.gif)](https://orapli.github.io/erdscope/try.html)

## Quick start

```bash
pip install erdscope
erdscope demo
```

A sample diagram opens in your browser. With [uv](https://docs.astral.sh/uv/), `uvx erdscope demo` does the
same without installing. No Python? [Download a version that needs none](https://orapli.github.io/erdscope/manual.html#binaries).

Then draw your own:

```bash
erdscope schema.sql                                         # a .sql file or dump
erdscope postgres://readonly@127.0.0.1:5432/myapp           # a running database
erdscope --models ./my-app                                  # application code, no database
```

Each writes one HTML file. Send it to anyone: they open it in a browser, with nothing to install or host.

## See schema changes in every pull request

When a pull request changes the schema, a comment shows what changed as a diagram, with a link to the
interactive version:

<p><a href="https://orapli.github.io/erdscope/recipes.html#pr-diagram"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-pr-dark.png">
  <img src="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-pr.png" alt="A pull request comment listing the added, removed and changed tables and columns, with a diagram of them" width="100%">
</picture></a></p>

```yaml
# .github/workflows/schema-diff.yml
name: schema-diff
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  schema:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: orapli/erdscope@v0.17.0
```

Rails, Prisma, Django, SQLAlchemy, Laravel, SQLite, or an erdscope config in the repository need no database
and no baseline file. For MySQL/PostgreSQL and other options, see the [recipe](https://orapli.github.io/erdscope/recipes.html#pr-diagram).

## What it reads

| Start from | Supported |
|---|---|
| **A `.sql` file** | `CREATE TABLE` statements from MySQL, PostgreSQL, SQLite, or SQL Server. Read, never executed |
| **A database** | MySQL, PostgreSQL, SQLite. A read-only account is enough |
| **Application code** | Rails, Prisma, Drizzle, TypeORM, Django, SQLAlchemy, Laravel. Read, never run |
| **Config** | JSON or YAML with tables, relations, notes, and groups |
| **Anything else** | [Write a plugin](https://orapli.github.io/erdscope/plugins.html): one Python file. Examples to copy: SQLModel, GORM, DuckDB |

Use one, or combine them: columns and foreign keys from the database, associations from the code, notes and
groups from the config. [Tested versions and limits](https://orapli.github.io/erdscope/manual.html#verified-versions) ·
[Config guide](https://orapli.github.io/erdscope/manual.html#config-file)

## What you can do with the diagram

- **Find your way:** search, focus on what a table touches, hide the rest, and share a link to the view.
- **Review the design:** `--lint` marks missing primary keys, unindexed foreign keys, and more on the diagram.
- **Explain it:** attach notes to tables and relations, and draw groups around a domain.
- **Hand it over:** PNG, SVG, an [Excel workbook](https://orapli.github.io/erdscope/manual.html#exports), Mermaid, DBML, PlantUML, or a
  [short summary for AI tools](https://orapli.github.io/erdscope/recipes.html#r3).

It works on phones, in dark mode, and in English and Japanese
([adding a language](https://github.com/orapli/erdscope/blob/main/CONTRIBUTING.md#translations) is one file).

## Your schema stays with you

erdscope runs on your machine and connects only to the database you name. It reads schema metadata and never
writes. There is no telemetry, and the generated HTML loads nothing from the network.

## Is it the right tool?

| You want to | Good fit |
|---|---|
| Send someone a schema they can explore, combine a database with code, or review schema changes in pull requests | **erdscope** |
| Design a schema by editing a diagram | [drawDB](https://github.com/drawdb-io/drawdb), [ChartDB](https://github.com/chartdb/chartdb) |
| Open the schema of a public repository from its URL | [Liam ERD](https://github.com/liam-hq/liam) |
| Keep Markdown documentation of a database in the repository | [tbls](https://github.com/k1LoW/tbls) |

## More

- [Recipes](https://orapli.github.io/erdscope/recipes.html): copy-paste commands by goal
- [User manual](https://orapli.github.io/erdscope/manual.html): every option, the viewer, config, and troubleshooting
- [Plugins](https://orapli.github.io/erdscope/plugins.html): read a library or database that is not built in
- [Examples](https://github.com/orapli/erdscope/tree/main/examples): ready-to-run inputs with their outputs
- [Changelog](https://github.com/orapli/erdscope/blob/main/CHANGELOG.md) · [Issues](https://github.com/orapli/erdscope/issues) · [Contributing](https://github.com/orapli/erdscope/blob/main/CONTRIBUTING.md)

<p><a href="https://orapli.github.io/erdscope/try.html"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-end-dark.png">
  <img src="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-end.png" alt="See your own schema: paste your SQL" width="100%">
</picture></a></p>

[MIT](https://github.com/orapli/erdscope/blob/main/LICENSE) licensed.
