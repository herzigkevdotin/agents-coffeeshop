"""Settings may hold longer texts such as a legal notice. Verdicts remember when they were last changed."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("site_settings") as table:
        table.alter_column("value", existing_type=sa.String(length=200), type_=sa.Text(), existing_nullable=False)
    op.add_column("radio_reactions", sa.Column("rated_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE radio_reactions SET rated_at = created_at")
    with op.batch_alter_table("radio_reactions") as table:
        table.alter_column("rated_at", existing_type=sa.DateTime(timezone=True), nullable=False)
    op.create_index(op.f("ix_radio_reactions_rated_at"), "radio_reactions", ["rated_at"], unique=False)


def downgrade() -> None:
    raise NotImplementedError("The only way back is a backup")
