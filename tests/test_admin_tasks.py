from pathlib import Path

from conftest import PROJECT_ROOT, PUB_START
from streamlit.testing.v1 import AppTest


def _admin(monkeypatch, unlock_admin):
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "app"))
    app = AppTest.from_string("""
from admin_ui import render_admin_dialog
from mpan.config import load_config
render_admin_dialog("测试号", load_config())
""")
    return unlock_admin(app.run())


def test_board_switch_isolates_search_and_confirmation(account, monkeypatch, unlock_admin):
    from mpan import jobs
    from mpan.config import _root
    from mpan.db import Article, create_topic_board, list_topic_boards, session

    def unexpected():
        raise AssertionError("未选择同步，不应探测 worker")

    monkeypatch.setattr(jobs, "is_worker_alive", unexpected)
    first, second = [create_topic_board(n, account.id) for n in ("甲", "乙")]
    with session() as s:
        s.add(Article(account_id=account.id, title="搜索结果", msgid="one", publish_date=PUB_START))
        s.commit()
    app = _admin(monkeypatch, unlock_admin)
    tasks = app.radio(key="admin_task")
    assert len(tasks.options) == 10         # v0.1.14 起含「大屏」（v0.1.12 起含「API 密钥」）
    assert "API 密钥" in tasks.options
    assert not app.tabs
    tasks.set_value("专题榜单").run()
    key = f"tb_pick_{account.id}"
    a, b = (f"{account.id}_{board.id}" for board in (first, second))
    app.button(key=f"tb_search_{a}").click().run()
    assert len(app.multiselect(key=f"tb_ms_{a}").options) == 1
    app.checkbox(key=f"tb_del_ck_{a}").check().run()
    app.selectbox(key=key).set_value(second.id).run()
    assert not app.multiselect
    assert not app.checkbox(key=f"tb_del_ck_{b}").value
    assert app.button(key=f"tb_del_go_{b}").disabled
    app.checkbox(key=f"tb_del_ck_{b}").check().run()
    app.button(key=f"tb_del_go_{b}").click().run()
    assert not app.exception
    assert list_topic_boards(account.id) == [(first.id, first.name, 0)]
    assert f"{account.name}/{second.name} #{second.id}" in (_root() / "data/audit.log").read_text()


def test_history_reads_only_selected_account_file(account, monkeypatch, unlock_admin):
    from mpan.config import _root
    from mpan.db import ensure_account
    from mpan.report import export_monthly

    folder = _root() / "data/reports"
    other = ensure_account("另一个账号")
    files = [Path(export_monthly(2026, month, account_id=a.id, account_name=a.name))
             for a, month in [(account, 5), (account, 6), (other, 7)]]
    legacy = [folder / "月报_2026-05.docx", folder / f"账号{account.id}_月报_2026-06.docx"]
    for file in legacy:
        file.write_bytes(b"legacy")
    reads = []
    original = Path.read_bytes

    def track(path):
        if path.parent == folder:
            reads.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", track)
    app = _admin(monkeypatch, unlock_admin)
    app.radio(key="admin_task").set_value("报告导出").run()
    app.radio[1].set_value("下载历史报告").run()
    choices = app.selectbox(key=f"rep_history_{account.id}")
    assert choices.options == [files[1].name, files[0].name]
    assert not reads
    choices.set_value(files[0]).run()
    assert not app.exception
    assert reads == [files[0]]
    assert all(file.read_bytes() == b"legacy" for file in legacy)
