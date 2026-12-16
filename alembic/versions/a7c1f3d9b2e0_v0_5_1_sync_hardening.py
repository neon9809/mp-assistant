"""v0.5.1 sync hardening: body-fetch backoff/dead-letter, empty-day shards, api_calls

Revision ID: a7c1f3d9b2e0
Revises: 2cf998089a64
Create Date: 2026-12-01

审计修复（P0-2 / P0-4 / P1-3）新增列：
- articles.next_retry_at / fetch_dead：正文抓取退避与死信
- sync_shards.n_articles：无文章日也落分片（n_articles = 0）
- sync_runs.api_calls：本轮真实接口调用次数（配额可观测）

幂等：v0.5 的 init_db() 加列式自动迁移可能已把这些列补到旧库上，这里逐列检查再 ADD，
避免「自动加列 + Alembic」双轨升级时撞 duplicate column。
"""
from alembic import op
import sqlalchemy as sa


revision = 'a7c1f3d9b2e0'
down_revision = '2cf998089a64'
branch_labels = None
depends_on = None

_NEW_COLUMNS = [
    ('articles', 'next_retry_at', sa.DateTime(), True),
    ('articles', 'fetch_dead', sa.Boolean(), False),
    ('sync_shards', 'n_articles', sa.Integer(), False),
    ('sync_runs', 'api_calls', sa.Integer(), False),
]


def _existing(table):
    """表不存在（极旧库）返回 None：该表的列交给 init_db() 的 create_all 建全。"""
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table(table):
        return None
    return {c['name'] for c in insp.get_columns(table)}


def upgrade() -> None:
    existing = {}
    for table, name, type_, nullable in _NEW_COLUMNS:
        if table not in existing:
            existing[table] = _existing(table)
        cols = existing[table]
        if cols is None or name in cols:
            continue
        op.add_column(table, sa.Column(name, type_, nullable=nullable,
                                       server_default='0' if not nullable else None))


def downgrade() -> None:
    # SQLite 删列需要 batch 模式；这些列只增不删，降级按「忽略」处理
    pass
