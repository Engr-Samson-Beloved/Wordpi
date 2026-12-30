"""Import one existing WordPI billing SQLite file into an empty Postgres wallet DB."""

import argparse
from pathlib import Path
import sqlite3
import sys

from ghostwriter import billing


TABLES = (
    "wallets",
    "payments",
    "wallet_ledger",
    "reservations",
    "job_owners",
    "accounts",
    "account_sessions",
    "account_login_attempts",
    "wallet_daily_allowances",
)


def table_count(connection, table):
    return int(connection.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchone()["count"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=billing.DB_PATH)
    parser.add_argument("--apply", action="store_true", help="write into the empty shared Postgres database")
    args = parser.parse_args()

    if not billing.shared_database_configured():
        parser.error("Set WORDPI_DATABASE_URL before running this migration.")
    if not args.source.is_file():
        parser.error(f"SQLite source file not found: {args.source}")

    source = sqlite3.connect(args.source)
    source.row_factory = sqlite3.Row
    try:
        # Keep every count and row read on the same SQLite snapshot while the app
        # may still be running against the source database.
        source.execute("BEGIN")
        source_tables = {
            row["name"] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        source_counts = {
            table: int(source.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            if table in source_tables else 0
            for table in TABLES
        }
        with billing._connect() as destination:
            destination_counts = {table: table_count(destination, table) for table in TABLES}
            nonempty = {table: count for table, count in destination_counts.items() if count}
            if nonempty:
                raise RuntimeError(
                    "Migration stopped because the Supabase database already contains wallet data. "
                    "Back it up and reconcile the sources before importing."
                )
            print(f"Source SQLite file: {args.source}")
            print("Destination Supabase wallet database is empty.")
            for table, count in source_counts.items():
                print(f"{table}: {count} rows")
            if not args.apply:
                print("Dry run only. Add --apply to import this single SQLite source.")
                return 0

            for table in TABLES:
                if table not in source_tables:
                    continue
                rows = source.execute(f"SELECT * FROM {table}").fetchall()
                if not rows:
                    continue
                columns = [item["name"] for item in source.execute(f"PRAGMA table_info({table})")]
                column_sql = ", ".join(columns)
                placeholders = ", ".join("?" for _ in columns)
                insert = (
                    f"INSERT INTO {table} ({column_sql}) VALUES ({placeholders}) "
                    "ON CONFLICT DO NOTHING"
                )
                for row in rows:
                    destination.execute(insert, tuple(row[column] for column in columns))
            print("Import completed.")
    finally:
        source.close()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"Migration failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error
