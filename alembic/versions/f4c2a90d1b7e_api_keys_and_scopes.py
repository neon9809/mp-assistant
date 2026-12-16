"""检索 API 密钥表：api_keys + api_key_accounts（v0.1.12 PR-3）。

Revision ID: f4c2a90d1b7e
Revises: d34baf590172
Create Date: 2026-12-09

与 mpan/db.py 的 ApiKey / ApiKeyAccount 模型逐列一致（双路径同构由
tests/test_api_keys.py::test_alembic_and_create_all_produce_identical_schema 守护）。
幂等：has_table 已存在则跳过（create_all 先建好的库也能升级）。
"""
import sqlalchemy as sa

from alembic import op

revision = "f4c2a90d1b7e"
down_revision = "d34baf590172"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("api_keys"):
        op.create_table(
            "api_keys",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("key_id", sa.String(16), nullable=False),
            sa.Column("secret_hash", sa.String(64), nullable=False),
            sa.Column("label", sa.String(128), nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False),
            sa.Column("revoked_at", sa.DateTime, nullable=True),
            sa.Column("last_used_at", sa.DateTime, nullable=True),
            sa.Column("call_count", sa.Integer, nullable=False),
            sa.Column("quota_exempt", sa.Boolean, nullable=False),
            sa.UniqueConstraint("key_id", name="uq_api_keys_key_id"),
        )
    if not inspector.has_table("api_key_accounts"):
        op.create_table(
            "api_key_accounts",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("api_key_id", sa.Integer,
                      sa.ForeignKey("api_keys.id", ondelete="CASCADE"), nullable=False),
            sa.Column("account_id", sa.Integer,
                      sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
            sa.UniqueConstraint("api_key_id", "account_id", name="uq_api_key_account"),
        )
        for column in ("api_key_id", "account_id"):
            op.create_index(f"ix_api_key_accounts_{column}", "api_key_accounts", [column])


def downgrade():
    op.drop_table("api_key_accounts")
    op.drop_table("api_keys")
