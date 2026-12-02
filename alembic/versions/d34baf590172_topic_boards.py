"""Record the topic board schema, including installations initialized by the ORM."""
from alembic import op
import sqlalchemy as sa

revision = "d34baf590172"
down_revision = "a7c1f3d9b2e0"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("topic_boards"):
        op.create_table(
            "topic_boards",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("account_id", sa.Integer, sa.ForeignKey("accounts.id"), nullable=False),
            sa.Column("name", sa.String(64), nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False),
            sa.UniqueConstraint("account_id", "name", name="uq_topic_board"),
        )
        op.create_index("ix_topic_boards_account_id", "topic_boards", ["account_id"])
    if not inspector.has_table("topic_board_items"):
        op.create_table(
            "topic_board_items",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("board_id", sa.Integer, sa.ForeignKey("topic_boards.id"), nullable=False),
            sa.Column("article_id", sa.Integer, sa.ForeignKey("articles.id"), nullable=False),
            sa.Column("added_at", sa.DateTime, nullable=False),
            sa.UniqueConstraint("board_id", "article_id", name="uq_topic_item"),
        )
        for column in ("board_id", "article_id"):
            op.create_index(f"ix_topic_board_items_{column}", "topic_board_items", [column])


def downgrade():
    op.drop_table("topic_board_items")
    op.drop_table("topic_boards")
