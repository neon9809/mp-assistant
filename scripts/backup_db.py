#!/usr/bin/env python
"""SQLite 在线备份（v0.5.1，审计 P1-6）：替代依赖 sqlite3 CLI 的 backup_db.sh，Docker 镜像内可跑。

用法：python scripts/backup_db.py [保留天数，默认 14]
  本机 cron：50 7 * * * cd /path/mp-assistant && .venv/bin/python scripts/backup_db.py
  Docker：   docker compose exec app python scripts/backup_db.py

流程：sqlite3 backup API（WAL 模式下得到一致快照）→ gzip → 把备份恢复到临时库做
integrity_check + 关键表行数核对 → 删除超过保留期的旧备份。备份不可恢复等于没备份，所以每次都验。
"""
from __future__ import annotations

import gzip
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mpan.config import audit_log, db_url, load_config  # noqa: E402

CHECK_TABLES = ("accounts", "articles", "article_stats", "sync_shards")


def _db_path() -> Path:
    url = db_url(load_config())  # 相对路径已按配置根解析为绝对路径
    return Path(url[len("sqlite:///"):]) if url.startswith("sqlite:///") else Path(url)


def _counts(con: sqlite3.Connection) -> dict:
    return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in CHECK_TABLES}


def backup(keep_days: int = 14) -> Path:
    db = _db_path()
    if not db.exists():
        raise SystemExit(f"未找到 {db}，跳过")
    out_dir = db.parent / "backups"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = out_dir / f"mpan-{stamp}.db.gz"

    tmpdir = Path(tempfile.mkdtemp())
    raw = tmpdir / "mpan.db"
    try:
        src = sqlite3.connect(str(db))
        dst = sqlite3.connect(str(raw))
        with dst:
            src.backup(dst)  # 在线一致快照，含未合并的 WAL
        src_counts = _counts(src)
        src.close()
        with open(raw, "rb") as f_in, gzip.open(target, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)

        # 验证：解压恢复到临时库 → integrity_check → 行数一致
        restored = tmpdir / "restored.db"
        with gzip.open(target, "rb") as f_in, open(restored, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        chk = sqlite3.connect(str(restored))
        ok = chk.execute("PRAGMA integrity_check").fetchone()[0]
        restored_counts = _counts(chk)
        chk.close()
        if ok != "ok" or restored_counts != src_counts:
            target.unlink(missing_ok=True)
            raise SystemExit(f"备份校验失败：integrity={ok} 源={src_counts} 恢复={restored_counts}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    cutoff = time.time() - keep_days * 86400
    removed = 0
    for old in out_dir.glob("mpan-*.db.gz"):
        if old.stat().st_mtime < cutoff:
            old.unlink()
            removed += 1
    size_mb = target.stat().st_size / 1024 / 1024
    audit_log("backup", f"{target.name} {size_mb:.1f}MB 校验通过 清理{removed}")
    print(f"备份完成并校验通过：{target}（{size_mb:.1f} MB）；清理过期 {removed} 个；保留 {keep_days} 天")
    return target


if __name__ == "__main__":
    keep = int(sys.argv[1]) if len(sys.argv) > 1 else 14
    backup(keep)
