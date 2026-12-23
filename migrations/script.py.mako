"""${message}"""

import sqlalchemy as sa
from alembic import op

import coffeeshop.db

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    raise NotImplementedError("The only way back is a backup")
