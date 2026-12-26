<div align="center">
  <img src="docs/img/erdscope-banner.svg" alt="erdscope — 手元にあるスキーマを探索" width="100%">

  ### SQLもデータベースもコードも、触れるER図1ファイルに。

  **[▶ SQLを貼って試す](https://orapli.github.io/erdscope/try.html?lang=ja)** インストール不要。SQLはブラウザの外に出ません

  [![CREATE TABLE文を貼ると図になり、関連するテーブルに絞り込み、HTMLファイル1つで保存できる](docs/img/tour.ja.gif)](https://orapli.github.io/erdscope/try.html?lang=ja)

  [![CI](https://github.com/orapli/erdscope/actions/workflows/ci.yml/badge.svg)](https://github.com/orapli/erdscope/actions/workflows/ci.yml)
  [![PyPI](https://img.shields.io/pypi/v/erdscope)](https://pypi.org/project/erdscope/)
  [![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB)](https://pypi.org/project/erdscope/)
  [![License](https://img.shields.io/badge/license-MIT-14B8A6)](LICENSE)

  [ライブデモ](https://orapli.github.io/erdscope/) · [レシピ集](https://orapli.github.io/erdscope/recipes.ja.html) · [日本語マニュアル](https://orapli.github.io/erdscope/manual.ja.html) · [English README](README.md)
</div>

erdscopeは、**自己完結型のインタラクティブなER図**と、必要に応じて
**Excelテーブル定義書**を生成します。データベース、モデルコード、設定ファイル、
またはそれらの組み合わせから始められます。生成されるのは、探索・共有でき、
プロジェクトと一緒に保管できる単一のポータブルなHTMLファイルです。

```bash
pip install erdscope
erdscope demo
```

クイックスタートはこれだけです。データベースもアカウントもプロジェクト設定も不要で、
サンプルのショップER図がブラウザで開きます。[uv](https://docs.astral.sh/uv/)があれば、
`uvx erdscope demo`でインストールせずに試せます。

<details>
<summary><b>Pythonがない場合: Python不要の版をダウンロード</b></summary>

0.15.0より後の[リリース](https://github.com/orapli/erdscope/releases/latest)には、
Pythonとデータベースドライバーを同梱した版が付きます。

```bash
# macOS (Appleシリコン。Intelは macos-x64)とLinux(linux-x64 または linux-arm64)
curl -L https://github.com/orapli/erdscope/releases/latest/download/erdscope-macos-arm64.tar.gz | tar xz
./erdscope/erdscope demo
```

```powershell
# Windows
curl.exe -LO https://github.com/orapli/erdscope/releases/latest/download/erdscope-windows-x64.zip
tar -xf erdscope-windows-x64.zip
.\erdscope\erdscope demo
```

ブラウザでダウンロードすると、署名がないため、macOSやWindowsが開発元を確認できないと
警告することがあります。チェックサムはリリースの`SHA256SUMS`にあります。

</details>

[![erdscopeが生成したインタラクティブなER図](docs/screenshot.png)](https://orapli.github.io/erdscope/)

## こんな場面で役立ちます

- **既存データベースへの新メンバーオンボーディング。** 読み取り専用アカウントで稼働中の
  MySQL/PostgreSQL/SQLiteに接続すれば、実際にデプロイされているスキーマを探索できる図が
  得られます。手描きの古いER図や、そもそも図がない状態から解放されます。
- **データベースに接続できない状態でのモデルレビュー。** `--models` にRails、Prisma、
  Django、SQLAlchemy、Laravelいずれかのプロジェクトを渡せば、静的解析だけで同様の図を
  生成できます。DBの認証情報を持っていないコードベースのレビューに便利です。
- **顧客・監査向けのHTML/Excel納品。** 出力は自己完結した単一のHTMLファイル1つで、
  相手側に何かをインストール・ホストしてもらう必要はありません。`notes:` で設計意図を
  添えたり、スプレッドシートで欲しい相手向けにExcelワークブックを併せて出力できます。

## スキーマを預けても安心な理由

- **完全にローカルで動作し、渡したデータベース接続以外は外部へ何も送信しません。**
  テレメトリも外部サービスとの連携もありません。
- **読み取り専用のDBアカウントで十分です。** erdscopeはスキーマのメタデータを
  読み取るだけで、書き込みは一切行いません。
- **生成されるHTMLは自己完結型です。** CDNへの依存も、開いた後に発生する追加通信も
  ありません。
- DB構造・コード側の関連・独自ドキュメントの3つを1つのファイルに統合できる点が、
  いずれか1つしか扱わない他のツールとの違いです。

## 手元にあるスキーマを、そのまま入力に

<div align="center">
  <img src="docs/img/input-flow.svg" alt="データベース、アプリケーションコード、設定ファイルをerdscopeで統合し、インタラクティブHTMLとExcelを生成" width="880">
</div>

| 入力元 | erdscopeが読み取るもの | 向いている用途 |
|---|---|---|
| **データベース** | MySQL、PostgreSQL、SQLiteのカタログ | 実際にデプロイされているスキーマの調査 |
| **`.sql`ファイル** | MySQL、PostgreSQL、SQLite、SQL Serverの`CREATE TABLE`文 | まず試したいとき、データベースに接続できないとき |
| **アプリケーションコード** | Rails、Prisma、Django、SQLAlchemy、Laravelプロジェクト | データベースへ接続せずにプロジェクトをレビュー |
| **設定ファイル** | JSONまたはYAMLの入力宣言、テーブル、リレーション、ノート、グループ | 設定の再利用、スキーマ設計、ドキュメントの追加 |

入力元は1つだけでも、組み合わせても構いません。データベースの物理情報、
アプリケーションレベルの関連、明示的に記述したドキュメントを、
一貫した1つのビューへ統合します。

以下の例では、入力が分かりやすい場合はCLI引数を使っています。繰り返し使う設定や
モデル入力は、`.erdscope.json`、`.erdscope.yml`、または`--config`で指定した
ファイルへまとめられます。設定ファイルだけで完全なスキーマを定義することもできます。
同じ項目を両方で指定した場合は、明示的なCLI引数が設定ファイルより優先されます。

## 目的に合った始め方

### 稼働中のデータベースを調査する

```bash
erdscope postgres://readonly@127.0.0.1:5432/myapp -o schema.html
```

MySQLでも同じ形式を使えます。SQLiteはドライバー不要で、Python標準ライブラリだけで動作します。

```bash
erdscope sqlite:///path/to/app.db -o schema.html
```

### `.sql`ファイルを読み込む

```bash
pg_dump -s myapp > schema.sql        # または: mysqldump --no-data myapp > schema.sql
erdscope schema.sql -o schema.html
```

ダンプのほか、SQL Serverのスクリプト、Railsの`structure.sql`、手書きのDDLも読めます。ファイルは
読むだけで実行はせず、使えなかった箇所は行番号付きで知らせます。

### データベースなしでアプリケーションモデルをレビューする

```bash
# Rails、Prisma、Django、SQLAlchemy、Laravelプロジェクトを自動判定
erdscope --models ./my-app -o schema.html
```

### 設定ファイルだけでスキーマを設計・文書化する

```bash
erdscope --config examples/schema-only.json -o schema.html
```

[`examples/schema-only.json`](examples/schema-only.json)は、テーブル、リレーション、ノート、
ドメイングループを含む、データベース不要の完全なサンプルです。設定ファイルでは、
他の入力元から得た項目を上書き・削除することもできます。詳しくは
[設定ファイルガイド](https://orapli.github.io/erdscope/manual.ja.html#config-file)を参照してください。

### データベース、アプリケーション、ドキュメントを統合する

```bash
erdscope mysql://readonly@127.0.0.1:3306/myapp \
  --config .erdscope.yml \
  -o schema.html
```

```yaml
# .erdscope.yml
models:
  - ./app/models
groups:
  - { id: sales, title: Sales, tables: [orders, order_items] }
notes:
  - id: order-retention
    target: { type: table, table: orders }
    text: アカウント閉鎖後も注文情報を7年間保持します。
```

ここで、階層化された入力モデルが効果を発揮します。カラムと実在する外部キーは
データベースから、ポリモーフィック関連やthrough関連などはコードから、修正情報、
ドメイングループ、運用ノート、ADRリンクは設定ファイルから取り込めます。

### ER図とテーブル定義書をまとめて引き渡す

```bash
erdscope sqlite:///path/to/app.db \
  -o schema.html \
  --excel table-definitions.xlsx
```

HTMLは自己完結型で、Excelテンプレートを使ってワークブックの書式を変更できます。
レビュー、監査、オンボーディング、ドキュメント納品に便利です。

### プルリクエストごとにスキーマの変更を図で見る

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
      - uses: orapli/erdscope@main   # or pin a release tag newer than v0.15.0
```

スキーマを変えるプルリクエストに、変更点の図と、操作できる図へのリンクがコメントされます。
Rails、Prisma、Django、SQLAlchemy、Laravel、SQLite、erdscopeの設定ファイルがリポジトリにあれば、
データベースも基準ファイルも不要です。MySQL/PostgreSQLでの使い方やオプションは
[レシピ](https://orapli.github.io/erdscope/recipes.ja.html#pr-diagram)にあります。

![プルリクエストのコメントに表示されるスキーマ変更の図](docs/img/pr-diagram.png)

## ビューアーでできること

- テーブル、カラム、コメント、添付したノートを検索できます。
- 依存先・依存元へフォーカスし、辿る深さを調整できます。
- テーブルを非表示にし、レイアウトを変更し、ドメイングループをまとめて移動できます。
- DB外部キー、スキーマ外部キー、宣言された関連、推測されたリレーションを識別できます。
- `--lint`の指摘や`--diff-html`のスキーマ差分を、図の上で確認できます。
- 名前付きビューを保存し、現在の表示状態をリンクで共有できます。
- 現在のキャンバスをPNGまたはSVGで書き出し、印刷できます。
- 最初にスキーマ概要（規模、関連の多いテーブル、lintの指摘）を見て、読み始める場所を決められます。
- スマートフォンでも、タップ・ドラッグ・ピンチで操作でき、図が画面いっぱいに表示されます。
- ダークモードはOSの設定に、表示言語はブラウザの設定に従います（日本語と英語。[言語の追加](CONTRIBUTING.md#translations)は
  ファイル1つでできます）。すべての処理は生成したHTML内でローカルに動作します。
- 検索・書き出し可能なデータディクショナリを閲覧できます — テーブルまたはカラムを1枚のプレーンな
  表として、TSVまたはCSVでコピー/ダウンロードできます。
- 設定ファイルを経由せずとも、ブラウザ上でノートを直接編集できます（インライン編集または
  フルエディタ）。
- 提案（ToBe）テーブル・カラムを下書きし、Config JSON（`--config`/`--diff`で再取込可能）または
  自己完結のUpdated HTMLとして書き出せます。

**[ライブデモ](https://orapli.github.io/erdscope/)**で操作を試すか、図入りの
**[ビューアーガイド](https://orapli.github.io/erdscope/manual.ja.html#viewer-guide)**をご覧ください。

## インストール

```bash
pip install erdscope
```

コアCLI、SQLiteリーダー、HTMLジェネレーター、Excelライターは、Python標準ライブラリ
だけで動作します。データベースサーバーへ直接接続する場合は、必要なドライバーを追加します。

```bash
pip install 'erdscope[mysql]'     # PyMySQL
pip install 'erdscope[postgres]'  # psycopg
pip install 'erdscope[yaml]'      # .yml/.yaml設定用のPyYAML
pip install 'erdscope[all]'
```

単一ファイルで使いたい場合は、[`erd.py`](erd.py)をダウンロードし、Python 3.9以降で実行します。

```bash
python3 erd.py demo
```

## 設定ファイルとCLI引数

繰り返し使う入力や設定は、設定ファイルへまとめると便利です。カレントディレクトリの
`.erdscope.json`、`.erdscope.yml`、`.erdscope.yaml`は自動検出され、`--config`で
任意のファイルを指定することもできます。同じ項目を両方で指定した場合は、
明示的なCLI引数が優先されます。

| オプション | 用途 |
|---|---|
| `--config PATH` | モデル入力、デフォルト値、スキーマ定義・修正、ノート、グループを読み込む |
| `--models PATH` | 設定ファイルの`models`をRails、Prisma、Django、SQLAlchemy、Laravel入力で上書き。複数指定可能 |
| `--excel FILE.xlsx` | テーブル定義のExcelワークブックも生成する（notes/groups設定時はNotes/Groupsシートも含む） |
| `--emit-json FILE.json` | スキーマの正規JSONスナップショット（内容フィンガープリント付き）も書き出す（`-`で標準出力） |
| `--emit-config FILE.yml\|.json` | スキーマを設定ファイル形式でも書き出す。`--config`で再取込可能（`-`で標準出力、常にJSON）— ビューアの「Download Config JSON」（[ビューアガイド](https://orapli.github.io/erdscope/manual.ja.html#viewer-save-changes)）も同じ形式を書き出す |
| `--diff SNAPSHOT.json` | 保存済みの`--emit-json`スナップショットと比較し、出力を生成する代わりに0/1/2で終了する（CIドリフトゲート） |
| `--diff-html FILE.html` | `--diff`の差分を図としても書き出す。追加・削除・変更されたテーブル、カラム、関連に印が付く |
| `--diff-format markdown` | `--diff`の差分をMermaidの図つきMarkdownで出力する。プルリクエストのコメントやCIのジョブサマリー向け |
| `--lint` | スキーマを点検する — 主キーなし、外部キーのインデックス漏れや型の不一致、孤立テーブル（`--lint-fail`でCIを止められる） |
| `--emit-digest FILE.md` | 設計メモ付きの、LLM/エージェント向けトークン効率の良いMarkdownダイジェストも書き出す（`-`で標準出力、`--digest-verbose`でnullable/default/sql_typeを追加） |
| `--emit-dbml FILE.dbml` | スキーマの最小限のDBMLエクスポートも書き出す — テーブル/カラム/インデックス/単一カラムFKのリレーション/テーブルコメント（`-`で標準出力、notes/groups/`TableGroup`は含まない） |
| `--emit-mermaid FILE.mmd` | スキーマのMermaid `erDiagram`エクスポートも書き出す — テーブル/カラム/PK・FKマーカー/リレーション（`-`で標準出力、notes/groupsは含まない） |
| `--emit-plantuml FILE.puml` | スキーマのPlantUMLエンティティ関連図エクスポートも書き出す — テーブル/カラム/PK・FKマーカー/リレーション（`-`で標準出力、notes/groupsは含まない） |
| `--no-html` | HTML図を生成せず、指定した他の出力だけを書き出す（`--emit-*`か`--excel`を最低1つ指定する必要があり、`-o/--output`とは併用不可） |
| `--only 'user*,order*'` | 一致するテーブルだけを生成する |
| `--exclude '*_logs'` | 一致するテーブルを除外する |
| `--infer-fk` | `*_id`カラムから推測したリレーションを、明確に区別して追加する |
| `--views` | データベースのビューも、読み取るテーブルとつないで表示する |
| `--lang ja` | 図の画面を、読み手のブラウザの言語ではなく指定した言語で開く |
| `--no-open` | `demo`実行後にブラウザを開かない |

すべてのオプションと設定キーは、**[CLI・設定リファレンス](https://orapli.github.io/erdscope/manual.ja.html#cli-reference)**を参照してください。

## 対応する入力

erdscopeは、MySQL 8.4、PostgreSQL 16、CPython同梱のSQLite、
MySQL・PostgreSQL・SQLite・SQL Serverの`.sql`ファイル、Rails 7.x/8.x
プロジェクト、Prisma 5/6のスキーマ、Django 4.2/5.xのモデル、SQLAlchemy宣言的モデル
（従来型・2.0スタイル両方）、Laravel Eloquentモデルでテストされています。
詳しい条件とパーサーの対応範囲は、
[互換性ガイド](https://orapli.github.io/erdscope/manual.ja.html#verified-versions)に記載しています。

## プロジェクト資料

- **[ライブデモ](https://orapli.github.io/erdscope/)** — 生成されたショップスキーマを操作できます。
- **[レシピ集](https://orapli.github.io/erdscope/recipes.ja.html)** — やりたいことから引ける実践ガイド（コピペで動くコマンド付き）。
- **[ユーザーマニュアル](https://orapli.github.io/erdscope/manual.ja.html)** — セットアップ、ビューアー、設定、エクスポート、トラブルシューティングの完全なガイドです。
- **[サンプル](examples/)** — すぐに実行できる入力例と、SQLite・設定・モデルから生成したHTML、Excel、スキーマ出力の見本です（見本はCIで最新か検査しています）。
- **[変更履歴](CHANGELOG.md)** — リリースごとの機能と動作変更です。
- **[Issue](https://github.com/orapli/erdscope/issues)** — 不具合報告と機能リクエストです。

## 開発

ソースコードは`src/erdscope/`にあり、配布用の`erd.py`はそこから生成されます。

```bash
python3 -m unittest discover -s tests -v
python3 tools/build_single_file.py --check
```

プロバイダー、マージ動作、ビューアー、生成物を変更する前に、
[開発クイックスタート](openwiki/quickstart.md)を確認してください。

## ライセンス

[MIT](LICENSE)
