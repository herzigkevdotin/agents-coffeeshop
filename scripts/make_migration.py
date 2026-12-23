"""Neue Migration aus den Modellen ableiten: python -m scripts.make_migration "beschreibung"."""

import sys
import tempfile

from alembic import command
from alembic.config import Config

from coffeeshop.db import make_engine


def main() -> None:
    config = Config()
    config.set_main_option("script_location", "migrations")
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_engine(f"sqlite:///{tmp}/db.sqlite")
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            command.revision(config, sys.argv[1], autogenerate=True)


if __name__ == "__main__":
    main()
