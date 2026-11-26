"""Periodically snapshot the workload SQLite database to /backups."""
import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import urllib.request

BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", "/backups"))
BACKEND_URL = os.environ.get("BACKEND_URL", "http://backend:8000")
INTERVAL = max(10, int(os.environ.get("BACKUP_INTERVAL_SECONDS", "60")))
RETENTION = max(1, int(os.environ.get("BACKUP_RETENTION", "60")))


def create_backup():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(BACKEND_URL + "/internal/backup")
    with urllib.request.urlopen(request, timeout=30) as response:
        snapshot = response.read()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = BACKUP_DIR / f"workload-{stamp}.sqlite3"
    with tempfile.NamedTemporaryFile(dir=BACKUP_DIR, prefix=".snapshot-", delete=False) as tmp:
        temp_path = Path(tmp.name)
        tmp.write(snapshot)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        with sqlite3.connect(temp_path) as conn:
            result = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise sqlite3.DatabaseError(f"snapshot integrity check failed: {result}")
        os.replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)

    snapshots = sorted(BACKUP_DIR.glob("workload-*.sqlite3"), reverse=True)
    for expired in snapshots[RETENTION:]:
        expired.unlink(missing_ok=True)
    print(f"Saved {destination.name} ({len(snapshot)} bytes); kept {min(len(snapshots), RETENTION)} snapshots", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="create one snapshot and exit")
    args = parser.parse_args()
    if args.once:
        create_backup()
        return
    while True:
        try:
            create_backup()
        except Exception as exc:
            print(f"Backup failed: {exc}", flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
