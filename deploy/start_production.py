"""Check production configuration and start the loopback QRBank web server."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import uvicorn
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from deploy.check_environment import validate_environment


REPOSITORY = Path(__file__).resolve().parents[1]
LOOPBACK = "127.0.0.1"
PORT = 8001


def database_is_at_release_head(database_url: str) -> bool:
    config = Config(str(REPOSITORY / "alembic.ini"))
    config.set_main_option("script_location", str(REPOSITORY / "migrations").replace("%", "%%"))
    with_head = set(ScriptDirectory.from_config(config).get_heads())
    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            deployed = set(MigrationContext.configure(connection).get_current_heads())
        return bool(with_head) and deployed == with_head
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true", help="Check settings and schema, then exit.")
    args = parser.parse_args(argv)
    if os.environ.get("QRBANK_ENVIRONMENT") != "production":
        print("QRBank production startup blocked: production mode is required.")
        return 1
    problems = validate_environment(os.environ)
    if problems:
        for problem in problems:
            print(f"QRBank production startup blocked: {problem}")
        return 1
    try:
        schema_ready = database_is_at_release_head(os.environ["QRBANK_DATABASE_URL"])
    except Exception:
        # Do not echo connection errors: driver or configuration errors can contain secrets.
        print("QRBank production startup blocked: could not verify the database schema.")
        return 1
    if not schema_ready:
        print("QRBank production startup blocked: database revision does not match this release.")
        return 1
    print("QRBank production configuration and schema checks passed.", flush=True)
    if args.check_only:
        return 0
    uvicorn.run(
        "app.main:app",
        host=LOOPBACK,
        port=PORT,
        proxy_headers=True,
        forwarded_allow_ips=LOOPBACK,
        access_log=False,
    )
    # A Windows startup task can treat a returned web process as an unexpected exit.
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
