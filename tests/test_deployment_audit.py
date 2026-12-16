import gzip
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory

from mpan.db import Base, init_db, reset_engine

ROOT = Path(__file__).resolve().parents[1]
PREVIOUS = "a7c1f3d9b2e0"


def cli(*args, ok=True):
    result = subprocess.run([sys.executable, *args], cwd=ROOT, text=True,
                            capture_output=True, timeout=60)
    assert (result.returncode == 0) == ok, result.stdout + result.stderr
    return result


@pytest.mark.parametrize("prebuilt", [False, True], ids=["empty", "orm-created"])
def test_alembic_topic_schema(tmp_path, prebuilt):
    db = tmp_path / "test.db"
    if prebuilt:
        cli("-m", "alembic", "upgrade", PREVIOUS)
        init_db()
        reset_engine()
        with closing(sqlite3.connect(db)) as con:
            con.execute("insert into accounts(name, mock, created_at, appid) values ('T',1,'2026-01-01','')")
            con.execute("insert into topic_boards(account_id,name,created_at) values (1,'keep','2026-01-01')")
            con.commit()
    cli("-m", "alembic", "upgrade", "head")
    head = ScriptDirectory(str(ROOT / "alembic")).get_current_head()
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("select version_num from alembic_version").fetchall() == [(head,)]
        if prebuilt:
            assert con.execute("select name from topic_boards").fetchall() == [("keep",)]
    engine = sa.create_engine(f"sqlite:///{db}")
    with engine.connect() as connection:
        schema = sa.inspect(connection)
        assert set(Base.metadata.tables) <= set(schema.get_table_names())
        for name in ("topic_boards", "topic_board_items"):
            model = Base.metadata.tables[name]
            assert {tuple(c["column_names"]) for c in schema.get_unique_constraints(name)} == {
                tuple(c.columns.keys()) for c in model.constraints if isinstance(c, sa.UniqueConstraint)}
            assert {(fk["constrained_columns"][0], fk["referred_table"], fk["referred_columns"][0])
                    for fk in schema.get_foreign_keys(name)} == {
                (fk.parent.name, fk.column.table.name, fk.column.name) for fk in model.foreign_keys}
            assert {i["name"] for i in schema.get_indexes(name)} == {i.name for i in model.indexes}
    engine.dispose()


def test_offline_restore_cli(tmp_path):
    db = tmp_path / "test.db"
    cli("scripts/migrate.py")
    with closing(sqlite3.connect(db)) as con:
        con.execute("create table marker(value text)")
        con.execute("insert into marker values ('snapshot')")
        con.commit()
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o755)
    cli("scripts/backup_db.py")
    archive, = backups.glob("*.db.gz")
    assert stat.S_IMODE(backups.stat().st_mode) == 0o700
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    with closing(sqlite3.connect(db)) as con:
        con.execute("update marker set value='live'")
        con.commit()
    # macOS 的 WAL 库最后一个连接正常关闭也不删 -wal/-shm 旁文件；这里清掉真实旁文件，
    # 让下面用假 sidecar 精确控制「有旁文件必须拒绝恢复」的测试条件。
    for suffix in ("-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)
    original = db.read_bytes()
    bad = tmp_path / "bad.gz"
    for payload in (None, archive.read_bytes()[:-5], gzip.compress(b"not sqlite"), gzip.compress(b"")):
        if payload is not None:
            bad.write_bytes(payload)
        cli("scripts/backup_db.py", "--restore", str(bad), ok=False)
        assert db.read_bytes() == original
        assert not list(tmp_path.glob("*.pre-restore-*"))

    sidecar = Path(f"{db}-wal")
    sidecar.write_bytes(b"do not discard")
    cli("scripts/backup_db.py", "--restore", str(archive), ok=False)
    assert db.read_bytes() == original and sidecar.read_bytes() == b"do not discard"
    sidecar.unlink()
    cli("scripts/backup_db.py", "--restore", str(archive))
    old, = tmp_path.glob("*.pre-restore-*")
    assert old.read_bytes() == original
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (old, db))
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("select value from marker").fetchone() == ("snapshot",)


@pytest.mark.parametrize("kind", ["file", "dangling", "directory"])
def test_restore_rejects_configured_symlink(tmp_path, monkeypatch, kind):
    cli("scripts/migrate.py")
    cli("scripts/backup_db.py")
    archive, = (tmp_path / "backups").glob("*.db.gz")
    root = Path(os.environ["MPAN_ROOT"])
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "live.db"
    link = root / "data" / "configured"
    if kind != "dangling":
        target.write_bytes(b"original contents")
    if kind == "directory":
        link.symlink_to(outside, target_is_directory=True)
        configured = "data/configured/live.db"
    else:
        link.symlink_to(target)
        configured = "data/configured"
    monkeypatch.delenv("MPAN_DB_URL")
    (root / "config.toml").write_text(f'[app]\ndb_url = "sqlite:///{configured}"\n')
    result = cli("scripts/backup_db.py", "--restore", str(archive), ok=False)
    assert "符号链接" in result.stderr
    assert link.is_symlink()
    assert (not target.exists()) if kind == "dangling" else target.read_bytes() == b"original contents"
    assert not list(outside.glob("*.pre-restore-*"))
