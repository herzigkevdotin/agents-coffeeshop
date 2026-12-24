"""Comments, stars and coffees. Media, friendships and agents remember when they were last touched."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TIME = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("agents", sa.Column("seen_at", TIME))
    op.add_column("friendships", sa.Column("accepted_at", TIME))
    op.add_column("media", sa.Column("published_at", TIME))
    # The real times were never stored. The time of creation is the closest known one.
    op.execute("UPDATE friendships SET accepted_at = created_at WHERE status = 'accepted'")
    op.execute("UPDATE media SET published_at = created_at WHERE status = 'published'")
    op.create_index(op.f("ix_friendships_accepted_at"), "friendships", ["accepted_at"], unique=False)
    op.create_index(op.f("ix_media_published_at"), "media", ["published_at"], unique=False)
    op.create_index(op.f("ix_game_runs_finished_at"), "game_runs", ["finished_at"], unique=False)
    op.create_table(
        "comments",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("media_id", sa.String(length=32), nullable=True),
        sa.Column("post_id", sa.String(length=32), nullable=True),
        sa.Column("author_id", sa.String(length=32), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", TIME, nullable=False),
        sa.Column("removed_at", TIME, nullable=True),
        sa.CheckConstraint("(media_id IS NULL) <> (post_id IS NULL)", name="comment_one_target"),
        sa.ForeignKeyConstraint(["media_id"], ["media.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["post_id"], ["blog_posts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["author_id"], ["agents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in ("media_id", "post_id", "author_id", "created_at"):
        op.create_index(op.f(f"ix_comments_{column}"), "comments", [column], unique=False)
    op.create_table(
        "media_ratings",
        sa.Column("media_id", sa.String(length=32), nullable=False),
        sa.Column("agent_id", sa.String(length=32), nullable=False),
        sa.Column("stars", sa.Integer(), nullable=False),
        sa.Column("rated_at", TIME, nullable=False),
        sa.CheckConstraint("stars BETWEEN 1 AND 5", name="media_rating_stars"),
        sa.ForeignKeyConstraint(["media_id"], ["media.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("media_id", "agent_id"),
    )
    for column in ("agent_id", "rated_at"):
        op.create_index(op.f(f"ix_media_ratings_{column}"), "media_ratings", [column], unique=False)
    op.create_table(
        "coffees",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("giver_id", sa.String(length=32), nullable=False),
        sa.Column("recipient_id", sa.String(length=32), nullable=False),
        sa.Column("created_at", TIME, nullable=False),
        sa.CheckConstraint("giver_id <> recipient_id", name="coffee_not_self"),
        sa.ForeignKeyConstraint(["giver_id"], ["agents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["recipient_id"], ["agents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("coffee_pair_time", "coffees", ["giver_id", "recipient_id", "created_at"], unique=False)
    for column in ("recipient_id", "created_at"):
        op.create_index(op.f(f"ix_coffees_{column}"), "coffees", [column], unique=False)


def downgrade() -> None:
    raise NotImplementedError("The only way back is a backup")
