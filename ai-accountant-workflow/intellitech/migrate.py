"""``intellitech-migrate``: bring the database schema to the version this code expects (Alembic).

Production never creates tables at startup; the deploy runs this once, before the new containers start.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from alembic import command
from alembic.config import Config

from intellitech.config import get_settings


def alembic_config(url: str | None = None) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", (url or get_settings().database_url).replace("%", "%%"))
    return cfg


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply database migrations")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("upgrade", help="upgrade to the latest revision (default)")
    down = sub.add_parser("downgrade", help="downgrade (needs an explicit revision, e.g. -1)")
    down.add_argument("revision")
    sub.add_parser("current", help="show the database revision")
    sub.add_parser("check", help="fail if the models and the migrations disagree")
    args = parser.parse_args()
    cfg = alembic_config()
    if args.cmd == "downgrade":
        command.downgrade(cfg, args.revision)
    elif args.cmd == "current":
        command.current(cfg, verbose=True)
    elif args.cmd == "check":
        command.check(cfg)
    else:
        command.upgrade(cfg, "head")


if __name__ == "__main__":
    main()
