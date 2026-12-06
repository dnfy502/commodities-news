#!/usr/bin/env python3
"""Online backup for the commodities-news SQLite store.

Why this exists
---------------
The database is the audit trail (analyses, emails, run_log). The host has no
``sqlite3`` CLI, so the backup is done with the standard-library online backup
API: SQLite takes a consistent snapshot even while the cycle/brief jobs are
writing, without stopping them and without copying a live WAL file by hand.

What it does
------------
1. Takes ``sqlite3.Connection.backup()`` from the live database into a
   temporary file inside the backup directory.
2. Runs ``PRAGMA integrity_check`` on the *copy* (not the source) and refuses
   to publish a copy that is not ``ok``.
3. Renames the verified temporary file to
   ``commodities-YYYYMMDDTHHMMSSZ.db`` (UTC) with an atomic ``os.replace``.
4. Keeps the newest ``--keep`` (default 14) backups and deletes older ones.

The copy is switched to ``journal_mode=DELETE`` so a restored file is
self-contained: no ``-wal``/``-shm`` sidecars have to travel with it.

Usage
-----
    python3 scripts/backup_db.py [--db PATH] [--backup-dir PATH]
                                 [--keep N] [--dry-run]

Exit codes: 0 success or "another backup holds the lock, skipped";
1 backup/verification/retention failure; 2 usage error.

This file is standalone on purpose (stdlib only). ``commodities backup`` should
delegate to :func:`main` so the CLI and this script can never drift apart.

Environment:
    COMMODITIES_DB   database path; relative values resolve against the
                     current directory, matching the CLI's env handling.
                     Default: <repo>/var/commodities.db.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, TextIO

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = REPO_ROOT / "var" / "commodities.db"
DEFAULT_BACKUP_DIR = REPO_ROOT / "var" / "backups"
DEFAULT_KEEP = 14

# Only files this script creates are counted for retention. The pattern is
# deliberately strict so a hand-placed file in var/backups/ is never pruned.
BACKUP_NAME_RE = re.compile(r"^commodities-\d{8}T\d{6}Z(?:-\d{2})?\.db$")
LOCK_NAME = ".backup.lock"


def utc_stamp() -> str:
    """UTC timestamp used in backup file names (sortable, no colons)."""

    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def resolve_path(value: str | None, default: Path) -> Path:
    """Resolve a CLI/env path the same way the CLI resolves COMMODITIES_DB."""

    if value is None:
        return default
    path = Path(value).expanduser()
    return path if path.is_absolute() else (Path.cwd() / path).resolve()


def acquire_lock(lock_path: Path) -> TextIO | None:
    """Non-blocking exclusive lock; ``None`` means another backup is running."""

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def read_database_state(connection: sqlite3.Connection) -> tuple[int, int]:
    """Return (page_count, table_count) for a sanity check on source and copy."""

    pages = int(connection.execute("PRAGMA page_count").fetchone()[0])
    tables = int(
        connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        ).fetchone()[0]
    )
    return pages, tables


def verify_copy(path: Path) -> tuple[bool, str]:
    """Open the finished copy read-only and run integrity_check."""

    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        rows = [str(row[0]) for row in connection.execute("PRAGMA integrity_check")]
        detail = "; ".join(rows[:5])
        if len(rows) != 1 or rows[0] != "ok":
            return False, detail or "integrity_check returned no rows"
        _, tables = read_database_state(connection)
        if tables < 1:
            return False, "copy contains no tables"
        return True, "ok"
    finally:
        connection.close()


def list_backups(backup_dir: Path) -> list[Path]:
    """Existing backups, oldest first (UTC names sort chronologically)."""

    if not backup_dir.is_dir():
        return []
    return sorted(
        (
            entry
            for entry in backup_dir.iterdir()
            if entry.is_file() and BACKUP_NAME_RE.match(entry.name)
        ),
        key=lambda entry: entry.name,
    )


def prune(backups: Iterable[Path], keep: int, dry_run: bool) -> tuple[list[Path], list[str]]:
    """Delete all but the newest ``keep`` backups; return (pruned, errors)."""

    ordered = sorted(backups, key=lambda entry: entry.name)
    stale = ordered[:-keep] if keep else ordered
    pruned: list[Path] = []
    errors: list[str] = []
    for path in stale:
        if dry_run:
            pruned.append(path)
            continue
        try:
            path.unlink()
            pruned.append(path)
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    return pruned, errors


def human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="backup_db.py",
        description=(
            "Online SQLite backup with integrity verification and 14-file retention. "
            "Stdlib only; does not need the sqlite3 CLI."
        ),
    )
    parser.add_argument(
        "--db",
        metavar="PATH",
        default=None,
        help="database to back up (default: $COMMODITIES_DB or var/commodities.db)",
    )
    parser.add_argument(
        "--backup-dir",
        metavar="PATH",
        default=None,
        help="destination directory (default: var/backups next to the repo)",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP,
        metavar="N",
        help=f"backups to retain (default: {DEFAULT_KEEP})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan, verify the source, write nothing, prune nothing",
    )
    args = parser.parse_args(argv)

    if args.keep < 1:
        parser.error("--keep must be at least 1")

    db_path = resolve_path(args.db or os.environ.get("COMMODITIES_DB"), DEFAULT_DB)
    backup_dir = resolve_path(args.backup_dir, DEFAULT_BACKUP_DIR)
    stamp = utc_stamp()

    print(f"backup: source={db_path}")
    print(f"backup: destination-dir={backup_dir} keep={args.keep}")

    if not db_path.is_file():
        print(f"backup: error: database not found: {db_path}", file=sys.stderr)
        return 1

    lock: TextIO | None = None
    if not args.dry_run:
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"backup: error: cannot create {backup_dir}: {exc}", file=sys.stderr)
            return 1
        try:
            lock = acquire_lock(backup_dir / LOCK_NAME)
        except OSError as exc:
            print(f"backup: error: cannot open lock file: {exc}", file=sys.stderr)
            return 1
        if lock is None:
            print("backup: another backup holds the lock; skipping this run")
            return 0

    try:
        return run_backup(db_path, backup_dir, args.keep, stamp, dry_run=args.dry_run)
    finally:
        if lock is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()


def run_backup(
    db_path: Path,
    backup_dir: Path,
    keep: int,
    stamp: str,
    *,
    dry_run: bool,
) -> int:
    existing = list_backups(backup_dir)
    if dry_run:
        destination = backup_dir / f"commodities-{stamp}.db"
        print(f"backup: dry-run: would write {destination}")
        if len(existing) >= keep:
            stale = existing[: len(existing) - keep + 1]
            for path in stale:
                print(f"backup: dry-run: would prune {path.name}")
        print("backup: dry-run: nothing written, nothing deleted")
        return 0

    destination = backup_dir / f"commodities-{stamp}.db"
    counter = 1
    while destination.exists():
        destination = backup_dir / f"commodities-{stamp}-{counter:02d}.db"
        counter += 1
    temporary = destination.with_name(destination.name + ".tmp")

    source_size = db_path.stat().st_size
    print(f"backup: source-size={human_bytes(source_size)}")

    source: sqlite3.Connection | None = None
    copy: sqlite3.Connection | None = None
    try:
        source = sqlite3.connect(str(db_path), timeout=30)
        source.execute("PRAGMA busy_timeout = 30000")
        pages, tables = read_database_state(source)
        if tables < 1:
            print(
                "backup: error: source database has no tables; run 'commodities init-db' first",
                file=sys.stderr,
            )
            return 1
        print(f"backup: source-pages={pages} tables={tables}")

        if temporary.exists():
            temporary.unlink()

        copy = sqlite3.connect(str(temporary), timeout=30)
        source.backup(copy)
        # Make the copy self-contained: a WAL-mode snapshot would need its -wal
        # file to replay; DELETE mode restores with a plain file copy.
        copy.execute("PRAGMA journal_mode = DELETE").fetchone()
        copy.commit()
        dest_pages, dest_tables = read_database_state(copy)
        copy.close()
        copy = None

        if dest_pages != pages or dest_tables != tables:
            print(
                "backup: error: copy does not match source "
                f"(pages {dest_pages}/{pages}, tables {dest_tables}/{tables})",
                file=sys.stderr,
            )
            temporary.unlink(missing_ok=True)
            return 1
    except (OSError, sqlite3.Error) as exc:
        print(f"backup: error: {exc}", file=sys.stderr)
        temporary.unlink(missing_ok=True)
        return 1
    finally:
        if copy is not None:
            copy.close()
        if source is not None:
            source.close()

    try:
        ok, detail = verify_copy(temporary)
    except (OSError, sqlite3.Error) as exc:
        print(f"backup: error: verification failed: {exc}", file=sys.stderr)
        temporary.unlink(missing_ok=True)
        return 1

    if not ok:
        print(f"backup: error: integrity_check failed on copy: {detail}", file=sys.stderr)
        temporary.unlink(missing_ok=True)
        return 1

    try:
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    except OSError as exc:
        print(f"backup: error: cannot publish {destination}: {exc}", file=sys.stderr)
        temporary.unlink(missing_ok=True)
        return 1

    # Make the rename durable; a failed directory fsync is not fatal on
    # filesystems that do not support it.
    try:
        dir_fd = os.open(backup_dir, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass

    size = destination.stat().st_size
    print(f"backup: wrote {destination} ({human_bytes(size)})")
    print("backup: integrity_check=ok")

    pruned, errors = prune(list_backups(backup_dir), keep, dry_run=False)
    for path in pruned:
        print(f"backup: pruned {path.name}")
    print(f"backup: retention keep={keep} pruned={len(pruned)} errors={len(errors)}")
    for error in errors:
        print(f"backup: error: prune failed: {error}", file=sys.stderr)
    if errors:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
