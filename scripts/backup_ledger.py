"""Online SQLite backup including committed WAL transactions. Compatible with Python 3.8."""

import argparse
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path


def backup(source, target):
    if target.resolve() == source.resolve():
        raise ValueError("Refusing to overwrite ledger")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".snapshot-")
    os.close(fd)
    tmp = Path(name)
    try:
        with closing(
            sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            with closing(sqlite3.connect(name)) as copy:
                db.backup(copy, pages=128)
                copy.execute("PRAGMA journal_mode=DELETE")
                if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("Invalid ledger snapshot")
                count = copy.execute("SELECT count(*) FROM positions").fetchone()[0]
                copy.execute("SELECT count(*) FROM app_kv").fetchone()
        tmp.replace(target)
        print("verified", target.name, "positions", count)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path("data_store/ledger.db"))
    parser.add_argument("--target", type=Path)
    args = parser.parse_args()
    folder = Path.home() / "backups"
    backup(args.source, args.target or folder / f"ledger-{date.today()}.db")
    if not args.target:
        for path in folder.glob("ledger-????-??-??.db"):
            try:
                stamp = date.fromisoformat(path.stem[7:])
            except ValueError:
                continue
            if stamp < date.today() - timedelta(days=14):
                path.unlink()
