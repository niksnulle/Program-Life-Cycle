#!/usr/bin/env python3
"""
Database migration: split products.scraped_at into two columns.

    scraped_at    "2000-12-09 14:05:31"
        becomes
    scraped_date  "2000-12-09"
    scraped_time  "14:05:31"

How it works
------------
* The two new columns are added first.
* The existing rows are then converted in BATCHES (default 1000 rows). Every
  batch is its own transaction.
* The migration is RESUMABLE: Ctrl+C (or a crash) loses at most the batch in
  progress. Run the script again and it continues with the rows that are still
  unconverted. Running it on a finished database does nothing.
* A value that cannot be read as a date is left untouched (and listed at the
  end); it is never guessed or deleted.
* The old scraped_at column is KEPT unless you pass --drop-old-column. The
  program works with the column present or removed.
* A backup copy of the database is made before anything is changed (skip it
  with --no-backup).

Usage
-----
    python migrate_scraped_at.py                       # default database from config.py
    python migrate_scraped_at.py --dry-run             # only report, change nothing
    python migrate_scraped_at.py --batch-size 500 --pause 0.2
    python migrate_scraped_at.py --drop-old-column     # remove scraped_at once all rows are converted
    python migrate_scraped_at.py --db path\\to\\store_scraper.db
"""

import argparse
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

DEFAULT_BATCH_SIZE = 1000
NEW_COLUMNS = ("scraped_date", "scraped_time")

# "2026-12-09", "2026-12-09 14:05", "2026-12-09 14:05:31", "2026-12-09T14:05:31.123456"
_STAMP = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2})?)(?:[.,]\d+)?)?"
)


def split_timestamp(text):
    match = _STAMP.match(str(text))
    if not match:
        return None
    date_part, time_part = match.groups()
    try:
        datetime.strptime(date_part, "%Y-%m-%d")      # rejects e.g. 2026-13-45
        if time_part is not None:
            if len(time_part) == 5:
                time_part += ":00"
            datetime.strptime(time_part, "%H:%M:%S")  # rejects e.g. 25:61:00
    except ValueError:
        return None
    return date_part, time_part


def _columns(db, table="products"):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _unconverted_where():
    return "scraped_at IS NOT NULL AND scraped_at <> '' AND scraped_date IS NULL"


def needs_migration(db_path):
    """True if the database still has rows whose scraped_at is not converted."""
    path = Path(db_path)
    if not path.exists():
        return False
    with closing(sqlite3.connect(str(path), timeout=30)) as db:
        cols = _columns(db)
        if "scraped_at" not in cols:
            return False
        if not set(NEW_COLUMNS) <= cols:
            return True
        return db.execute(
            f"SELECT EXISTS(SELECT 1 FROM products WHERE {_unconverted_where()})"
        ).fetchone()[0] == 1


def make_backup(db_path, log=print):
    """Copy the database with SQLite's backup API (safe even while it is in use)."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = Path(f"{db_path}.bak-{stamp}")
    with closing(sqlite3.connect(str(db_path), timeout=30)) as src, \
            closing(sqlite3.connect(str(backup_path))) as dst:
        src.backup(dst)
    log(f"Backup written to {backup_path}")
    return backup_path


def migrate(
    db_path,
    batch_size=DEFAULT_BATCH_SIZE,
    pause=0.0,
    drop_old_column=False,
    backup=True,
    dry_run=False,
    log=print,
    on_batch=None,
):
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")

    stats = {"converted": 0, "invalid": 0, "remaining": 0, "dropped_old_column": False}

    with closing(sqlite3.connect(str(path), timeout=30)) as db:
        has_products = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'products'"
        ).fetchone()
        if not has_products:
            raise RuntimeError("The database has no 'products' table.")

        cols = _columns(db)
        if "scraped_at" not in cols:
            log("Nothing to do: the scraped_at column no longer exists (already migrated).")
            if not dry_run:
                _add_missing_columns(db, cols, log)
            return stats

        if backup and not dry_run:
            make_backup(path, log)
        if not dry_run:
            _add_missing_columns(db, cols, log)
            cols = _columns(db)

        have_new = set(NEW_COLUMNS) <= cols
        if have_new:
            total = db.execute(
                f"SELECT COUNT(*) FROM products WHERE {_unconverted_where()}"
            ).fetchone()[0]
        else:  # dry run on a database that has not got the new columns yet
            total = db.execute(
                "SELECT COUNT(*) FROM products WHERE scraped_at IS NOT NULL AND scraped_at <> ''"
            ).fetchone()[0]
        log(f"{total} row(s) to convert, batch size {batch_size}"
            + (" (dry run: nothing will be written)" if dry_run else ""))

        select_sql = (
            "SELECT id, scraped_at FROM products "
            "WHERE id > ? AND scraped_at IS NOT NULL AND scraped_at <> '' "
            + ("AND scraped_date IS NULL " if have_new else "")
            + "ORDER BY id LIMIT ?"
        )
        last_id = 0          # keyset paging: always moves forward, so an
        batch_number = 0     # unreadable value can never cause an endless loop
        invalid_examples = []

        while True:
            rows = db.execute(select_sql, (last_id, batch_size)).fetchall()
            if not rows:
                break
            batch_number += 1
            last_id = rows[-1][0]

            updates = []
            for row_id, text in rows:
                parts = split_timestamp(text)
                if parts is None:
                    stats["invalid"] += 1
                    if len(invalid_examples) < 10:
                        invalid_examples.append((row_id, text))
                else:
                    updates.append((parts[0], parts[1], row_id))

            if updates and not dry_run:
                with db:  # one transaction per batch: committed here, rolled back on error
                    db.executemany(
                        # "AND scraped_date IS NULL": never overwrite a row the program
                        # has meanwhile re-scraped and stamped with a fresh date.
                        "UPDATE products SET scraped_date = ?, scraped_time = ? "
                        "WHERE id = ? AND scraped_date IS NULL",
                        updates,
                    )
            stats["converted"] += len(updates)

            log(f"  batch {batch_number}: {len(rows)} row(s) read, {len(updates)} converted "
                f"({stats['converted']}/{total})")
            if on_batch:
                on_batch(batch_number, len(rows), stats["converted"], total)
            if pause > 0:
                time.sleep(pause)

        if not dry_run:
            stats["remaining"] = db.execute(
                f"SELECT COUNT(*) FROM products WHERE {_unconverted_where()}"
            ).fetchone()[0]
        else:
            stats["remaining"] = stats["invalid"]

        if invalid_examples:
            log(f"{stats['invalid']} value(s) could not be read as a date and were left unchanged, e.g.:")
            for row_id, text in invalid_examples:
                log(f"    id {row_id}: {text!r}")

        if drop_old_column:
            if dry_run:
                log("Dry run: scraped_at would be dropped only if every row is converted.")
            elif stats["remaining"]:
                log(f"Not dropping scraped_at: {stats['remaining']} row(s) are not converted.")
            elif sqlite3.sqlite_version_info < (3, 35, 0):
                log(f"Not dropping scraped_at: SQLite {sqlite3.sqlite_version} cannot drop columns "
                    "(needs 3.35+). The program works fine with the column left in place.")
            else:
                with db:
                    db.execute("ALTER TABLE products DROP COLUMN scraped_at")
                stats["dropped_old_column"] = True
                log("Dropped the old scraped_at column.")

    log("Done." if not dry_run else "Dry run finished.")
    return stats


def _add_missing_columns(db, cols, log):
    for column in NEW_COLUMNS:
        if column not in cols:
            db.execute(f"ALTER TABLE products ADD COLUMN {column} TEXT")
            log(f"Added column {column}.")
    db.commit()


def _default_db_path():
    try:
        from config import DATABASE_PATH   # the same database the program uses
        return Path(DATABASE_PATH)
    except Exception:
        return Path(__file__).resolve().parent / "store_scraper.db"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Split products.scraped_at into scraped_date and scraped_time, in batches."
    )
    parser.add_argument("--db", default=None, help="path to the database (default: from config.py)")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help=f"rows per transaction (default {DEFAULT_BATCH_SIZE})")
    parser.add_argument("--pause", type=float, default=0.0,
                        help="seconds to wait between batches (lets other programs use the database)")
    parser.add_argument("--drop-old-column", action="store_true",
                        help="remove scraped_at after every row has been converted")
    parser.add_argument("--no-backup", action="store_true", help="do not make a backup copy first")
    parser.add_argument("--dry-run", action="store_true", help="report only, change nothing")
    args = parser.parse_args(argv)

    db_path = Path(args.db) if args.db else _default_db_path()
    print(f"Database: {db_path}")
    try:
        stats = migrate(
            db_path,
            batch_size=args.batch_size,
            pause=args.pause,
            drop_old_column=args.drop_old_column,
            backup=not args.no_backup,
            dry_run=args.dry_run,
        )
    except KeyboardInterrupt:
        print("\nInterrupted. Every finished batch is saved; run the script again to continue.")
        return 130
    except (FileNotFoundError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"Error: {exc}")
        return 1
    return 0 if not stats["remaining"] else 2


if __name__ == "__main__":
    sys.exit(main())
