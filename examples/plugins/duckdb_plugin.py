"""erdscope plugin: a DuckDB database file.

    pip install duckdb
    erdscope duckdb:///shop.duckdb --adapter duckdb_plugin.py -o erd.html

An example for any database that erdscope does not know. Reads the schema `main`.
Not covered: indexes made with CREATE INDEX, and --views (see DBAdapter.fetch_views).
"""
import sys
from urllib.parse import urlparse

from erd import DBAdapter, mysql_ir, register_adapter


@register_adapter
class DuckDBAdapter(DBAdapter):
    schemes = ('duckdb',)    # duckdb:///relative.duckdb or duckdb:////absolute/path.duckdb
    name = 'duckdb'
    label = 'DuckDB'

    def fetch(self, url):
        try:
            import duckdb
        except ImportError:
            sys.exit('Error: DuckDB support needs the duckdb package (pip install duckdb)')
        path = urlparse(url).path[1:]
        try:
            connection = duckdb.connect(path, read_only=True)
        except duckdb.Error as e:
            sys.exit(f'Error: could not open {path}: {e}')
        try:
            return self.read(lambda sql: connection.execute(sql).fetchall())
        finally:
            connection.close()

    def read(self, query):
        here = "database_name = current_database() AND schema_name = 'main'"
        tables = query(f"SELECT table_name, coalesce(comment, '') FROM duckdb_tables() WHERE {here} ORDER BY 1")
        keys, foreign_keys, indexes = set(), [], []
        for table, kind, columns, name, target, target_columns in query(
                'SELECT table_name, constraint_type, constraint_column_names, constraint_name, '
                f'referenced_table, referenced_column_names FROM duckdb_constraints() WHERE {here}'):
            for i, column in enumerate(columns):
                if kind == 'PRIMARY KEY':
                    keys.add((table, column))
                elif kind == 'UNIQUE':
                    indexes.append((table, name, 0, i, column))    # 0: unique
                elif kind == 'FOREIGN KEY':
                    foreign_keys.append((table, column, target, name, i, target_columns[i]))
        columns = [
            # table, column, short type, full type, nullable, key, default, extra, comment
            (table, column, kind.split('(')[0], kind, 'YES' if nullable else 'NO',
             'PRI' if (table, column) in keys else '', default, '', comment)
            for table, column, kind, nullable, default, comment in query(
                "SELECT table_name, column_name, data_type, is_nullable, coalesce(column_default, ''), "
                f"coalesce(comment, '') FROM duckdb_columns() WHERE {here} ORDER BY table_name, column_index")]
        return mysql_ir(tables, columns, foreign_keys, indexes)
