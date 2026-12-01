"""Alembic 迁移环境（P2-2）：模型变更走 revision，不再依赖 create_all 承担升级。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from sqlalchemy import engine_from_config, pool

from alembic import context

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mpan.config import db_url, load_config  # noqa: E402
from mpan.db import Base  # noqa: E402

target_metadata = Base.metadata


def _url() -> str:
    return (os.environ.get("MPAN_DB_URL")
            or db_url(load_config())
            or "sqlite:///data/mpan.db")


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata,
                      literal_binds=True, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = context.config.get_section(context.config.config_ini_section) or {}
    section["sqlalchemy.url"] = _url()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata,
                          render_as_batch=True)  # SQLite 加列/改列走 batch
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
