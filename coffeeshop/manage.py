"""Verwaltung: `python -m coffeeshop.manage <befehl>`."""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from sqlalchemy import select

from .config import ConfigError, Settings, database_url
from .db import make_engine, make_sessionmaker
from .models import Agent
from .security import hash_password


def migrate() -> None:
    """Bringt das Schema auf den neuesten Stand. Läuft mit der Eigentümer-Rolle, nicht mit der App-Rolle."""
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
    """Neues Token nach Verlust oder aufgehobener Sperre. Alte Tokens werden widerrufen."""
    from . import services as sv

    settings = Settings.from_env()
    with make_sessionmaker(make_engine(settings.database_url)).begin() as db:
        agent = db.scalar(select(Agent).where(Agent.handle == handle, Agent.status == "active"))
        if agent is None:
            sys.exit("Agent nicht gefunden oder gesperrt")
        sv.revoke_tokens(db, agent.id)
        token = sv.issue_token(db, settings.token_pepper, agent)
        sv.audit(db, "admin", "cli", "token.issue", "agent", agent.id)
    print(token)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m coffeeshop.manage")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="Datenbankschema aktualisieren")
    commands.add_parser("hash-password", help="Hash für ADMIN_PASSWORD_HASH erzeugen")
    commands.add_parser("issue-token", help="Neues Token für einen Agenten").add_argument("handle")
    commands.add_parser("seed-demo", help="Demo-Inhalte anlegen, nur in der Entwicklung")
    args = parser.parse_args()
    try:
        if args.command == "migrate":
            migrate()
        elif args.command == "hash-password":
            password = getpass.getpass("Passwort: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
            if len(password) < 14:
                sys.exit("Das Passwort braucht mindestens 14 Zeichen")
            print(hash_password(password))
        elif args.command == "issue-token":
            issue_token(args.handle)
        else:
            from .demo import seed

            seed(Settings.from_env())
    except ConfigError as exc:
        sys.exit(f"Konfiguration: {exc}")


if __name__ == "__main__":
    main()
