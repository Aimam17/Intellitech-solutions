"""Operations commands: ``python -m clipflow.ops backup|check-backup``.

Backups are pg_dump files gzipped into the media bucket under ``backups/`` (keep the bucket's lifecycle rule
for that prefix at 30 days). Rights, audit and analytics records live in the database, so this is what
preserves them.
"""

from __future__ import annotations

import argparse
import gzip
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from sqlalchemy.engine import make_url

from clipflow.integrations.storage import storage_for
from clipflow.shared.config import get_settings
from clipflow.shared.models import utcnow


def backup() -> str:
    s = get_settings()
    url = make_url(s.database_url)
    if not url.drivername.startswith("postgresql"):
        raise SystemExit("backup supports PostgreSQL only")
    env = {"PGPASSWORD": url.password or ""}
    args = ["pg_dump", "--no-owner", "--format=plain", "-h", url.host or url.query.get("host", "localhost"),
            "-p", str(url.port or url.query.get("port", 5432)), "-U", url.username or "postgres", url.database]
    key = f"backups/clipflow-{utcnow():%Y%m%dT%H%M%SZ}.sql.gz"
    with tempfile.TemporaryDirectory() as tmp:
        raw, gz = Path(tmp) / "dump.sql", Path(tmp) / "dump.sql.gz"
        with open(raw, "wb") as fh:
            subprocess.run(args, stdout=fh, check=True, env={**env, "PATH": "/usr/bin:/usr/local/bin:/usr/lib/postgresql/16/bin"})
        with open(raw, "rb") as src, gzip.open(gz, "wb") as dst:
            shutil.copyfileobj(src, dst)
        storage_for(s).put_file(key, str(gz))
    print(key)
    return key


def check_backup(max_age_hours: int = 30) -> bool:
    keys = sorted(storage_for(get_settings()).list("backups/"), key=lambda kv: kv[1])
    if not keys:
        print("no backups found")
        return False
    key, at = keys[-1]
    age = (utcnow() - at).total_seconds() / 3600
    print(f"latest {key} ({age:.1f} h old)")
    return age <= max_age_hours


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["backup", "check-backup"])
    a = p.parse_args()
    if a.command == "backup":
        backup()
    else:
        sys.exit(0 if check_backup() else 1)


if __name__ == "__main__":
    main()
