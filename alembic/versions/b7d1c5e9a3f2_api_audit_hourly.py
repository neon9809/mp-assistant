"""API 调用审计表 api_audit：按 (key_id, 自然小时) 聚合（v0.1.12 PR-5）。

Revision ID: b7d1c5e9a3f2
Revises: f4c2a90d1b7e
Create Date: 2026-12-09

只记调用量与 full 篇数，不记搜索词；无外键，删 Key 后历史保留。
与 mpan/db.py 的 ApiAudit 模型逐列一致（双路径同构由测试守护）。
"""
from alembic import op

import sqlalchemy as sa

revision = "b7d1c5e9a3f2"
down_revision = "f4c2a90d1b7e"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("api_audit"):
        op.create_table(
            "api_audit",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("key_id", sa.String(16), nullable=False),
            sa.Column("hour", sa.String(13), nullable=False),
            sa.Column("calls", sa.Integer, nullable=False),
            sa.Column("full_articles", sa.Integer, nullable=False),
            sa.UniqueConstraint("key_id", "hour", name="uq_api_audit"),
        )
        op.create_index("ix_api_audit_key_id", "api_audit", ["key_id"])


def downgrade():
    op.drop_table("api_audit")
