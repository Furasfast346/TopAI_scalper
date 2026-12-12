from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def backup_database(source_path: str, destination_path: str) -> str:
    source = Path(source_path)
    destination = Path(destination_path)
    if not source.exists():
        raise FileNotFoundError(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.resolve() == source.resolve():
        raise ValueError("Source and destination must be different files")
    src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(destination, timeout=30)
    try:
        src.backup(dst, pages=256, sleep=0.05)
        result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"SQLite backup integrity check failed: {result}")
        tables = dst.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        return f"Backup OK: {destination} | tables={tables} | integrity_check=ok"
    finally:
        dst.close()
        src.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a consistent SQLite backup, including WAL state")
    parser.add_argument("source", nargs="?", default="data/topai_v21_core3_paper.sqlite3")
    parser.add_argument("--output", default=None)
    args = parser.parse_args()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output = args.output or f"data/backups/topai_v21_{stamp}.sqlite3"
    print(backup_database(args.source, output))


if __name__ == "__main__":
    main()
