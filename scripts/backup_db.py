#!/usr/bin/env python
"""SQLite 在线备份（v0.5.1，审计 P1-6）：替代依赖 sqlite3 CLI 的 backup_db.sh，Docker 镜像内可跑。

用法：python scripts/backup_db.py [保留天数，默认 14]
  本机 cron：50 7 * * * cd /path/mp-assistant && .venv/bin/python scripts/backup_db.py
  Docker：   docker compose exec app python scripts/backup_db.py

流程：sqlite3 backup API（WAL 模式下得到一致快照）→ gzip → 把备份恢复到临时库做
integrity_check + 关键表行数核对 → 删除超过保留期的旧备份。备份不可恢复等于没备份，所以每次都验。
"""
from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mpan.config import audit_log, db_url, load_config  # noqa: E402

CHECK_TABLES = ("accounts", "articles", "article_stats", "sync_shards",
                "api_keys", "api_key_accounts", "api_audit")


def _db_path(*, for_restore: bool = False) -> Path:
    url = db_url(load_config(), for_restore=for_restore)
    if not url.startswith("sqlite:///"):
        raise ValueError("仅支持 SQLite 文件数据库")
    return Path(url[len("sqlite:///"):])


def _counts(con: sqlite3.Connection) -> dict:
    return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in CHECK_TABLES}


def _unpack_checked(archive: Path, raw: Path) -> dict:
    with gzip.open(archive, "rb") as src, raw.open("xb") as dst:
        shutil.copyfileobj(src, dst)
        os.fchmod(dst.fileno(), 0o600)
        dst.flush()
        os.fsync(dst.fileno())
    # Immutable: check the standalone snapshot without creating or reading sidecars.
    with closing(sqlite3.connect(raw.as_uri() + "?immutable=1", uri=True)) as con:
        if con.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity_check 失败")
        return _counts(con)


def restore(archive: Path) -> None:
    db = _db_path(for_restore=True)
    if any(p.is_symlink() for p in (db, *db.parents)):
        raise ValueError("恢复目标路径含符号链接；请配置实际数据库路径")
    db.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=db.parent) as work:
        staged = Path(work) / "restored.db"
        _unpack_checked(archive, staged)
        if db.is_symlink() or any(os.path.lexists(f"{db}{s}") for s in ("-wal", "-shm", "-journal")):
            raise ValueError("目标为符号链接或有 SQLite 旁文件；请确认完全停库，不要删除旁文件")
        if db.exists():
            with tempfile.NamedTemporaryFile(dir=db.parent, prefix=f"{db.name}.pre-restore-",
                                             delete=False) as old:
                try:
                    with db.open("rb") as src:
                        shutil.copyfileobj(src, old)
                    old.flush()
                    os.fsync(old.fileno())
                except BaseException:
                    Path(old.name).unlink()
                    raise
            print(f"已保留替换前的原库：{old.name}")
        os.replace(staged, db)
    print(f"恢复校验通过，已替换：{db}")


def backup(keep_days: int = 14) -> Path:
    if keep_days < 1:
        raise ValueError("保留天数须至少为 1")
    db = _db_path()
    if not db.exists():
        raise SystemExit(f"未找到 {db}，跳过")
    out_dir = db.parent / "backups"
    out_dir.mkdir(mode=0o700, exist_ok=True)
    if out_dir.is_symlink():
        raise ValueError("备份目录不能是符号链接")
    out_dir.chmod(0o700)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = out_dir / f"mpan-{stamp}-{uuid4().hex}.db.gz"

    with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory(dir=out_dir) as staging:
        raw = Path(work) / "mpan.db"
        compressed = Path(staging) / "backup.gz"
        with closing(sqlite3.connect(str(db))) as src, closing(sqlite3.connect(str(raw))) as dst:
            src.backup(dst)  # 在线一致快照，含未合并的 WAL
            snapshot_counts = _counts(dst)
        with raw.open("rb") as f_in, gzip.open(compressed, "xb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
        compressed.chmod(0o600)
        if _unpack_checked(compressed, Path(work) / "restored.db") != snapshot_counts:
            raise ValueError("备份校验失败：关键表行数与快照不同")
        os.replace(compressed, target)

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
    parser = argparse.ArgumentParser(description="SQLite 在线备份与停库恢复")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("days", type=int, nargs="?", help="备份保留天数，默认 14")
    mode.add_argument("--restore", metavar="ARCHIVE", type=Path, help="停库后从指定 gzip 快照恢复")
    args = parser.parse_args()
    try:
        if args.restore is not None:
            restore(args.restore)
        else:
            backup(14 if args.days is None else args.days)
    except (OSError, EOFError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"操作失败：{exc}\n")
