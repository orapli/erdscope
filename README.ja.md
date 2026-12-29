<p><a href="https://orapli.github.io/erdscope/try.html?lang=ja"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-hero-dark.ja.png">
  <img src="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-hero.ja.png" alt="erdscope: SQLもデータベースもコードも、触れるER図1ファイルに。SQLを貼って試す" width="100%">
</picture></a></p>

<div align="center">

[サイト](https://orapli.github.io/erdscope/index.ja.html) · [ライブデモ](https://orapli.github.io/erdscope/demo.html) · [レシピ集](https://orapli.github.io/erdscope/recipes.ja.html) · [マニュアル](https://orapli.github.io/erdscope/manual.ja.html) · [English README](https://github.com/orapli/erdscope/blob/main/README.md)

[![CI](https://github.com/orapli/erdscope/actions/workflows/ci.yml/badge.svg)](https://github.com/orapli/erdscope/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/erdscope?color=1d4ed8)](https://pypi.org/project/erdscope/)
[![Python](https://img.shields.io/badge/Python-3.9%2B-1d4ed8)](https://pypi.org/project/erdscope/)
[![License](https://img.shields.io/badge/license-MIT-1d4ed8)](https://github.com/orapli/erdscope/blob/main/LICENSE)

</div>

図はHTMLファイル1つです。送れば、相手は開くだけで見られます。スキーマはどこにも送信されません。

インストールせずに、ブラウザで[**SQLを貼って試せます**](https://orapli.github.io/erdscope/try.html?lang=ja)。

[![CREATE TABLE文を貼ると図になり、関連するテーブルに絞り込み、HTMLファイル1つで保存できる](https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/tour.ja.gif)](https://orapli.github.io/erdscope/try.html?lang=ja)

## 始め方

```bash
pip install erdscope
erdscope demo
```

サンプルの図がブラウザで開きます。[uv](https://docs.astral.sh/uv/)があれば、`uvx erdscope demo`で
インストールせずに試せます。Pythonがない場合は、[Python不要の版](https://orapli.github.io/erdscope/manual.ja.html#binaries)を使えます。

次に、自分のスキーマを図にします。

```bash
erdscope schema.sql                                         # .sqlファイルやダンプ
erdscope postgres://readonly@127.0.0.1:5432/myapp           # 動いているデータベース
erdscope --models ./my-app                                  # アプリのコード。データベース不要
```

どれもHTMLファイルを1つ作ります。送った相手は、何もインストールせずにブラウザで開けます。

## プルリクエストごとに、スキーマの変更を図で見る

プルリクエストがスキーマを変えると、変更点の図と、操作できる図へのリンクがコメントに出ます。

<p><a href="https://orapli.github.io/erdscope/recipes.ja.html#pr-diagram"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-pr-dark.ja.png">
  <img src="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-pr.ja.png" alt="追加、削除、変更されたテーブルとカラムの一覧と、その図が載ったプルリクエストのコメント" width="100%">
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

Rails、Prisma、Django、SQLAlchemy、Laravel、SQLite、erdscopeの設定ファイルがリポジトリにあれば、データベースも
比較用のファイルも要りません。MySQL/PostgreSQLの場合やほかの設定は、[レシピ](https://orapli.github.io/erdscope/recipes.ja.html#pr-diagram)を見てください。

## 読み取れるもの

| 入力 | 対応 |
|---|---|
| **`.sql`ファイル** | MySQL、PostgreSQL、SQLite、SQL Serverの`CREATE TABLE`文。読むだけで、実行しません |
| **データベース** | MySQL、PostgreSQL、SQLite。読み取り専用のアカウントで足ります |
| **アプリのコード** | Rails、Prisma、Drizzle、TypeORM、Django、SQLAlchemy、Laravel。読むだけで、実行しません |
| **設定ファイル** | テーブル、関連、ノート、グループを書いたJSONまたはYAML |
| **それ以外** | [プラグインを書く](https://orapli.github.io/erdscope/plugins.ja.html)と読めます。Pythonファイル1つです。SQLModel、GORM、DuckDBの見本があります |

1つでも、組み合わせても使えます。カラムと外部キーはデータベースから、関連はコードから、ノートとグループは
設定ファイルから取り込めます。[確認済みのバージョンと制限](https://orapli.github.io/erdscope/manual.ja.html#verified-versions) ·
[設定ファイルの書き方](https://orapli.github.io/erdscope/manual.ja.html#config-file)

## 図でできること

- **探す:** 検索し、テーブルに関連するものだけに絞り、その表示をリンクで共有できます。
- **設計を見直す:** `--lint`が、主キーのないテーブルやインデックスのない外部キーなどに印を付けます。
- **説明を添える:** テーブルや関連にノートを付け、業務のまとまりをグループで囲めます。
- **渡す:** PNG、SVG、[Excelのテーブル定義書](https://orapli.github.io/erdscope/manual.ja.html#exports)、Mermaid、DBML、PlantUML、
  [AIに渡す短い要約](https://orapli.github.io/erdscope/recipes.ja.html#r3)で出力できます。

スマートフォンとダークモードに対応し、表示は英語と日本語です
（[言語の追加](https://github.com/orapli/erdscope/blob/main/CONTRIBUTING.md#translations)はファイル1つでできます）。

## スキーマは手元から出ません

erdscopeは手元のマシンで動き、指定したデータベース以外には接続しません。読むのはスキーマの情報だけで、書き込みは
しません。利用状況の送信もなく、生成したHTMLは通信をしません。

## ほかのツールとの使い分け

| やりたいこと | 向いているツール |
|---|---|
| 操作できる図を人に渡す、データベースとコードを1つの図にする、プルリクエストでスキーマの変更を見る | **erdscope** |
| 図を編集しながらスキーマを設計する | [drawDB](https://github.com/drawdb-io/drawdb)、[ChartDB](https://github.com/chartdb/chartdb) |
| 公開リポジトリのスキーマをURLから開く | [Liam ERD](https://github.com/liam-hq/liam) |
| データベースの文書をMarkdownでリポジトリに置く | [tbls](https://github.com/k1LoW/tbls) |

## 詳しく

- [レシピ集](https://orapli.github.io/erdscope/recipes.ja.html): やりたいことから引ける、コピーして使えるコマンド
- [マニュアル](https://orapli.github.io/erdscope/manual.ja.html): 全オプション、図の操作、設定、困ったとき
- [プラグインの書き方](https://orapli.github.io/erdscope/plugins.ja.html): 対応していないライブラリやデータベースを読む
- [サンプル](https://github.com/orapli/erdscope/tree/main/examples): すぐに動かせる入力と、その出力
- [変更履歴](https://github.com/orapli/erdscope/blob/main/CHANGELOG.md) · [Issue](https://github.com/orapli/erdscope/issues) · [開発に参加する](https://github.com/orapli/erdscope/blob/main/CONTRIBUTING.md)

<p><a href="https://orapli.github.io/erdscope/try.html?lang=ja"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-end-dark.ja.png">
  <img src="https://raw.githubusercontent.com/orapli/erdscope/main/docs/img/readme-end.ja.png" alt="自分のスキーマで見てみる: SQLを貼って試す" width="100%">
</picture></a></p>

[MITライセンス](https://github.com/orapli/erdscope/blob/main/LICENSE)です。
