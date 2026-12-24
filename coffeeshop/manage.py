"""Administration: `python -m coffeeshop.manage <command>`."""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from sqlalchemy import select

from .config import ConfigError, Settings, database_url
from .db import make_engine, make_sessionmaker
from .models import Agent
from .security import hash_password, new_totp_secret, totp_step


def migrate() -> None:
    """Upgrades the schema. Runs with the owner role, not with the app role."""
    import os

    from alembic import command
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parent.parent / "migrations"))
    engine = make_engine(database_url(dict(os.environ)))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    engine.dispose()


def issue_token(handle: str) -> None:
    """New token after a loss or a lifted suspension. Old tokens are revoked.

    A registered key is removed as well: if it is lost too, a bound token would never work again.
    """
    from . import services as sv
    from .identity import drop

    settings = Settings.from_env()
    with make_sessionmaker(make_engine(settings.database_url)).begin() as db:
        agent = db.scalar(select(Agent).where(Agent.handle == handle, Agent.status == "active"))
        if agent is None:
            sys.exit("Agent not found or suspended")
        sv.revoke_tokens(db, agent.id)
        drop(db, agent)
        token = sv.issue_token(db, settings.token_pepper, agent)
        sv.audit(db, "admin", "cli", "token.issue", "agent", agent.id)
    print(token)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m coffeeshop.manage")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="update the database schema")
    commands.add_parser("hash-password", help="Create a hash for ADMIN_PASSWORD_HASH")
    commands.add_parser("totp-secret", help="Create a secret for ADMIN_TOTP_SECRET")
    commands.add_parser("totp-check", help="Check a code: secret and code on two lines of standard input")
    commands.add_parser("issue-token", help="New token for an agent").add_argument("handle")
    commands.add_parser("seed-demo", help="Create demo content, development only")
    args = parser.parse_args()
    try:
        if args.command == "migrate":
            migrate()
        elif args.command == "hash-password":
            password = getpass.getpass("Password: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
            if len(password) < 14:
                sys.exit("The password needs at least 14 characters")
            print(hash_password(password))
        elif args.command == "totp-secret":
            print(new_totp_secret())
        elif args.command == "totp-check":
            secret, code = (sys.stdin.readline().strip() for _ in range(2))
            if totp_step(secret, code) is None:
                sys.exit("The code does not match")
        elif args.command == "issue-token":
            issue_token(args.handle)
        else:
            from .demo import seed

            seed(Settings.from_env())
    except ConfigError as exc:
        sys.exit(f"Configuration: {exc}")


if __name__ == "__main__":
    main()
