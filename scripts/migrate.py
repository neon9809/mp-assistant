"""幂等数据库升级入口（v0.5.1 / 审计 P1-6）：Docker 入口与手动升级共用。

用法：python scripts/migrate.py

三种库都能安全处理：
- 空库 / 新库：alembic upgrade head 建全部表；
- v0.5 由 init_db() 自动建表、没有 alembic_version 的旧库：先 stamp 到初始版本，再 upgrade
  （新增列的迁移本身幂等，自动加列已补过的列会被跳过）；
- 已 stamp 的库：直接 upgrade。

Alembic 是正式升级路径；init_db() 的加列式自动迁移只作为「忘了跑迁移」时的安全网。
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)  # alembic.ini 在项目根

from mpan.config import db_url, load_config  # noqa: E402

INITIAL_REVISION = "2cf998089a64"


def _sqlite_path() -> str:
    url = db_url(load_config())  # 相对路径已按配置根解析为绝对路径
    if not url.startswith("sqlite:///"):
        raise SystemExit(f"仅支持 SQLite 库位置，当前 db_url={url!r}")
    return url[len("sqlite:///"):]


def _needs_stamp(path: str) -> bool:
    """库里有 accounts 表却没有 alembic_version：v0.5 自动建表的旧库。"""
    if not os.path.exists(path):
        return False
    con = sqlite3.connect(path)
    try:
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()
    return "accounts" in names and "alembic_version" not in names


def main() -> int:
    from alembic.config import main as alembic_main
    path = _sqlite_path()
    if _needs_stamp(path):
        print(f"[migrate] 旧库 {path} 由 v0.5 自动建表、无 alembic_version：先 stamp 到 {INITIAL_REVISION}")
        alembic_main(["stamp", INITIAL_REVISION])
    alembic_main(["upgrade", "head"])
    # 安全网：极旧库若缺表（stamp 跳过了建表迁移），由 create_all 补齐；正常库此步为空操作
    from mpan.db import init_db
    added = init_db()
    if added:
        print(f"[migrate] 自动补列（模型有、库没有）：{', '.join(added)}")
    print(f"[migrate] 已升级到 head：{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
