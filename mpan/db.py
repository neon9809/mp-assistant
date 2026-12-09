"""数据库模型：单库多账号，所有表按 account_id 隔离。

v0.5 变更：
- 新增 SyncShard 同步分片（P0-3：账号×发表日水位线，断更回补）；
- ArticleStat / DailyAccount 增加 is_delay、ingested_at、raw_json（P0-4）；
- Article 增加 body_hash、fetch_status、fetch_error、fetch_attempts（P0-2）；
- SQLite 开启外键与 WAL（P2-1）；init_db 附带加列式自动迁移（Alembic 为正式升级路径）；
- MPAN_DB_URL 环境变量可覆盖库位置（测试/多部署）。

v0.5.1：
- Article 增加 next_retry_at / fetch_dead（审计 P0-2：正文抓取退避与死信）；
- SyncShard 增加 n_articles（审计 P0-4：无文章日也落分片）；
- SyncRun 增加 api_calls（配额可观测：稳态应等于 天数×3）；
- init_db 在跨进程文件锁内执行（审计 P1-6：Docker 两容器并发 create_all 不再互撞）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from .config import ROOT, db_url, load_config

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows 无 fcntl，退化为无锁
    fcntl = None  # type: ignore


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    appid: Mapped[str] = mapped_column(String(64), default="")
    mock: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)


class Article(Base):
    __tablename__ = "articles"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    msgid: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")
    publish_date: Mapped[dt.date] = mapped_column(Date, index=True)
    author: Mapped[str] = mapped_column(String(64), default="")
    digest: Mapped[str] = mapped_column(Text, default="")
    body_text: Mapped[str] = mapped_column(Text, default="")
    n_images: Mapped[int] = mapped_column(Integer, default=0)
    body_fetched_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    body_hash: Mapped[str] = mapped_column(String(64), default="")
    fetch_status: Mapped[str] = mapped_column(String(16), default="")   # ""=未抓 / ok / failed
    fetch_error: Mapped[str] = mapped_column(Text, default="")
    fetch_attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)  # v0.5.1：退避到期才重试
    fetch_dead: Mapped[bool] = mapped_column(Boolean, default=False)        # v0.5.1：永久失败/超次，不再占批次
    category: Mapped[str] = mapped_column(String(32), default="")
    cat_source: Mapped[str] = mapped_column(String(16), default="")  # rule / llm / mock
    __table_args__ = (UniqueConstraint("account_id", "msgid", name="uq_article_msgid"),)


class ArticleStat(Base):
    """逐篇累计快照（官方口径：发表后 30 天内累计，每日一条）。"""
    __tablename__ = "article_stats"
    id: Mapped[int] = mapped_column(primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id"), index=True)
    stat_date: Mapped[dt.date] = mapped_column(Date)
    read_user: Mapped[int] = mapped_column(Integer, default=0)
    share_user: Mapped[int] = mapped_column(Integer, default=0)
    like_user: Mapped[int] = mapped_column(Integer, default=0)
    zaikan_user: Mapped[int] = mapped_column(Integer, default=0)
    comment_count: Mapped[int] = mapped_column(Integer, default=0)
    collection_user: Mapped[int] = mapped_column(Integer, default=0)
    read_subscribe_user: Mapped[int] = mapped_column(Integer, default=0)
    read_delivery_rate: Mapped[float] = mapped_column(Float, default=0.0)
    read_finish_rate: Mapped[float] = mapped_column(Float, default=0.0)
    read_avg_activetime: Mapped[float] = mapped_column(Float, default=0.0)
    sources_json: Mapped[str] = mapped_column(Text, default="{}")  # {渠道: 人数}
    is_delay: Mapped[bool] = mapped_column(Boolean, default=False)
    ingested_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    raw_json: Mapped[str] = mapped_column(Text, default="")  # 原始响应留档（P0-4）
    __table_args__ = (UniqueConstraint("article_id", "stat_date", name="uq_stat"),)

    @property
    def sources(self) -> Dict[str, int]:
        try:
            return json.loads(self.sources_json)
        except Exception:
            return {}


class FollowersDaily(Base):
    """按关注渠道拆分的每日增粉（getusersummary）。"""
    __tablename__ = "followers_daily"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    ref_date: Mapped[dt.date] = mapped_column(Date)
    source: Mapped[str] = mapped_column(String(32))
    new_user: Mapped[int] = mapped_column(Integer, default=0)
    cancel_user: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("account_id", "ref_date", "source", name="uq_foll"),)


class DailyAccount(Base):
    """每日账号级汇总（累计粉丝等）。"""
    __tablename__ = "daily_account"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    ref_date: Mapped[dt.date] = mapped_column(Date)
    new_user: Mapped[int] = mapped_column(Integer, default=0)
    cancel_user: Mapped[int] = mapped_column(Integer, default=0)
    cumulate_user: Mapped[int] = mapped_column(Integer, default=0)
    is_delay: Mapped[bool] = mapped_column(Boolean, default=False)
    ingested_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")
    __table_args__ = (UniqueConstraint("account_id", "ref_date", name="uq_daily"),)


class PortraitRow(Base):
    """用户画像（官方无接口，从后台导出后人工导入）。month 格式 YYYY-MM。"""
    __tablename__ = "portrait"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    month: Mapped[str] = mapped_column(String(7))
    dimension: Mapped[str] = mapped_column(String(16))  # gender/province/age/device
    label: Mapped[str] = mapped_column(String(64))
    value: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("account_id", "month", "dimension", "label", name="uq_portrait"),)


class ContentNode(Base):
    """高校内容节点日历（每年循环）。"""
    __tablename__ = "content_nodes"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    month: Mapped[int] = mapped_column(Integer)
    day: Mapped[int] = mapped_column(Integer)
    span_days: Mapped[int] = mapped_column(Integer, default=1)
    category: Mapped[str] = mapped_column(String(32), default="")
    note: Mapped[str] = mapped_column(Text, default="")


class SyncState(Base):
    __tablename__ = "sync_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    kind: Mapped[str] = mapped_column(String(32))
    last_date: Mapped[dt.date] = mapped_column(Date)
    __table_args__ = (UniqueConstraint("account_id", "kind", name="uq_sync"),)


class SyncShard(Base):
    """同步分片：账号 × 发表日 一条水位线（P0-3）。

    complete=True ：该发表日的 30 天快照窗口已完整走完，不再回查；
    delayed=True  ：窗口内最近一天带 is_delay，官方数据未定稿，需要后续重查；
    last_stat_date：已获得的最新快照日；
    attempts / last_error：回补尝试次数与最近错误。
    """
    __tablename__ = "sync_shards"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    publish_date: Mapped[dt.date] = mapped_column(Date, index=True)
    last_stat_date: Mapped[Optional[dt.date]] = mapped_column(Date, nullable=True)
    complete: Mapped[bool] = mapped_column(Boolean, default=False)
    delayed: Mapped[bool] = mapped_column(Boolean, default=False)
    n_articles: Mapped[int] = mapped_column(Integer, default=0)      # v0.5.1：0 = 无文章日（仍落分片）
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    __table_args__ = (UniqueConstraint("account_id", "publish_date", name="uq_shard"),)


class SyncRun(Base):
    """每次同步的执行记录（系统状态页 / 最近十次）。"""
    __tablename__ = "sync_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    finished_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="running")  # running/success/partial/failed
    trigger: Mapped[str] = mapped_column(String(16), default="cron")   # cron/manual/admin/worker/history
    days: Mapped[int] = mapped_column(Integer, default=0)
    api_calls: Mapped[int] = mapped_column(Integer, default=0)           # v0.5.1：本轮实际接口调用次数
    articles: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(Text, default="")


class TopicBoard(Base):
    """专题榜单（v0.5.6）：管理员自选文章集合，看板按现有子榜口径渲染。"""
    __tablename__ = "topic_boards"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    __table_args__ = (UniqueConstraint("account_id", "name", name="uq_topic_board"),)


class TopicBoardItem(Base):
    __tablename__ = "topic_board_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    board_id: Mapped[int] = mapped_column(ForeignKey("topic_boards.id"), index=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id"), index=True)
    added_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    __table_args__ = (UniqueConstraint("board_id", "article_id", name="uq_topic_item"),)


class ApiKey(Base):
    """检索 API 密钥（v0.1.12）。明文只在创建时返回一次；库里只存 HMAC-SHA256。

    校验走 key_id 唯一约束定位 + hmac.compare_digest（不用 Argon2：高熵随机令牌
    无离线爆破风险，Argon2 逐条校验反而把未认证请求变成 CPU 放大器）。
    列顺序与 alembic 版本 f4c2a90d1b7e 逐列一致——本仓 create_all 与 alembic
    双路径建表，模型漂移会建出不同的表（tests/test_api_keys.py 有同构断言）。
    """
    __tablename__ = "api_keys"
    id: Mapped[int] = mapped_column(primary_key=True)
    key_id: Mapped[str] = mapped_column(String(16))
    secret_hash: Mapped[str] = mapped_column(String(64))
    label: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    revoked_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_used_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    call_count: Mapped[int] = mapped_column(Integer, default=0)
    quota_exempt: Mapped[bool] = mapped_column(Boolean, default=False)
    __table_args__ = (UniqueConstraint("key_id", name="uq_api_keys_key_id"),)


class ApiKeyAccount(Base):
    """Key ↔ 账号多对多检索作用域；删 Key/删账号级联清理。"""
    __tablename__ = "api_key_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    api_key_id: Mapped[int] = mapped_column(
        ForeignKey("api_keys.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    __table_args__ = (UniqueConstraint("api_key_id", "account_id", name="uq_api_key_account"),)


class ApiAudit(Base):
    """API 调用审计（v0.1.12）：按 (key_id, 自然小时) 聚合。

    只记调用量与 full 篇数，绝不记搜索关键词（定稿 §7.5）；不关联外键——
    吊销/删 Key 后历史审计仍保留。进程内存缓冲、批量 upsert。
    """
    __tablename__ = "api_audit"
    id: Mapped[int] = mapped_column(primary_key=True)
    key_id: Mapped[str] = mapped_column(String(16), index=True)
    hour: Mapped[str] = mapped_column(String(13))       # "YYYY-MM-DD HH:00"
    calls: Mapped[int] = mapped_column(Integer, default=0)
    full_articles: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("key_id", "hour", name="uq_api_audit"),)


def create_topic_board(name: str, account_id: int) -> TopicBoard:
    """创建专题榜单；同账号重名抛 ValueError。"""
    init_db()
    s = session()
    try:
        if s.query(TopicBoard).filter_by(account_id=account_id, name=name).first():
            raise ValueError(f"专题榜单「{name}」已存在")
        b = TopicBoard(account_id=account_id, name=name)
        s.add(b)
        s.commit()
        s.refresh(b)
        return b
    finally:
        s.close()


def delete_topic_board(board_id: int) -> int:
    """删除专题榜单及其成员关系。返回删除的成员数。"""
    init_db()
    s = session()
    try:
        n = int(s.query(TopicBoardItem).filter_by(board_id=board_id)
                .delete(synchronize_session=False))
        board = s.query(TopicBoard).filter_by(id=board_id).first()
        if board:
            s.delete(board)
        s.commit()
        return n
    finally:
        s.close()


def add_topic_items(board_id: int, article_ids: List[int]) -> int:
    """仅加入榜单所属账号的文章；重复、无效或跨账号 ID 不计入新增数。"""
    if not article_ids:
        return 0
    init_db()
    s = session()
    try:
        board = s.get(TopicBoard, board_id)
        if board is None:
            return 0
        valid = {aid for (aid,) in s.query(Article.id)
                 .filter(Article.account_id == board.account_id, Article.id.in_(article_ids))}
        have = {r[0] for r in s.query(TopicBoardItem.article_id)
                .filter_by(board_id=board_id)
                .filter(TopicBoardItem.article_id.in_(article_ids)).all()}
        added = valid - have
        s.add_all(TopicBoardItem(board_id=board_id, article_id=aid) for aid in added)
        s.commit()
        return len(added)
    finally:
        s.close()


def remove_topic_items(board_id: int, article_ids: List[int]) -> int:
    init_db()
    s = session()
    try:
        n = (s.query(TopicBoardItem)
             .filter_by(board_id=board_id)
             .filter(TopicBoardItem.article_id.in_(article_ids))
             .delete(synchronize_session=False))
        s.commit()
        return int(n)
    finally:
        s.close()


def list_topic_boards(account_id: int) -> List[Tuple[int, str, int]]:
    """[(id, 名称, 成员数)]，按创建顺序。"""
    init_db()
    s = session()
    try:
        boards = (s.query(TopicBoard).filter_by(account_id=account_id)
                  .order_by(TopicBoard.id).all())
        out = []
        for b in boards:
            n = _topic_members(s, b.id).count()
            out.append((b.id, b.name, n))
        return out
    finally:
        s.close()


def _topic_members(s, board_id: int):
    # 旧库可能已有跨账号关系，读取和计数也必须按榜单所属账号过滤。
    return (s.query(Article)
            .join(TopicBoardItem, TopicBoardItem.article_id == Article.id)
            .join(TopicBoard, TopicBoard.id == TopicBoardItem.board_id)
            .filter(TopicBoard.id == board_id, Article.account_id == TopicBoard.account_id))


def topic_board_article_ids(board_id: int) -> List[int]:
    """榜单成员的 article_id 列表（按发表日倒序）。"""
    init_db()
    s = session()
    try:
        return [r[0] for r in _topic_members(s, board_id).with_entities(Article.id)
                .order_by(Article.publish_date.desc()).all()]
    finally:
        s.close()


def topic_board_members(board_id: int) -> List[Tuple[int, str, dt.date]]:
    """成员选择器只需 ID、标题和日期，不加载文章正文。"""
    init_db()
    with session() as s:
        return (_topic_members(s, board_id).with_entities(Article.id, Article.title, Article.publish_date)
                .order_by(Article.publish_date.desc(), Article.id.desc()).all())


def search_articles_by_title(account_id: int, keyword: str,
                             limit: int = 30) -> List[Tuple[int, str, str, dt.date]]:
    """按标题关键词搜索推文（管理面板添加成员用）。返回 [(article_id, msgid, 标题, 发表日)]。"""
    init_db()
    s = session()
    try:
        rows = (s.query(Article)
                .filter(Article.account_id == account_id,
                        Article.title.like(f"%{keyword}%"))
                .order_by(Article.publish_date.desc())
                .limit(limit).all())
        return [(a.id, a.msgid, a.title, a.publish_date) for a in rows]
    finally:
        s.close()


_engine = None
_SessionFactory = None


def _engine_url() -> str:
    return os.environ.get("MPAN_DB_URL") or db_url(load_config())


def get_engine():
    global _engine, _SessionFactory
    if _engine is None:
        url = _engine_url()
        if url.startswith("sqlite:///") and not url.startswith("sqlite:////"):
            Path(ROOT / url.replace("sqlite:///", "")).parent.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(url, future=True,
                                connect_args={"timeout": 5.0})  # busy_timeout 显式化（复审 P2-10）
        if url.startswith("sqlite"):
            @event.listens_for(_engine, "connect")
            def _sqlite_pragma(dbapi_conn, _record):  # P2-1：外键 + WAL
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA journal_mode=WAL")
                cur.close()
        _SessionFactory = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def reset_engine() -> None:
    """测试/换库用：丢弃已缓存的 engine。"""
    global _engine, _SessionFactory
    _engine, _SessionFactory = None, None


def session():
    get_engine()
    return _SessionFactory()


_engine_ro = None
_SessionFactory_ro = None


def session_ro():
    """API 检索专用只读会话（v0.1.12）：URI mode=ro 从根上杜绝误写业务表。

    busy timeout 走 sqlite3 connect timeout（等价 PRAGMA busy_timeout，5s）。
    :memory: 库（部分测试）无法只读打开，回落普通引擎。
    """
    global _engine_ro, _SessionFactory_ro
    if _engine_ro is None:
        from sqlalchemy.engine import make_url
        database = make_url(_engine_url()).database
        if not database or ":memory:" in database:
            return session()
        _engine_ro = create_engine(
            f"sqlite:///file:{database}?mode=ro&uri=true", future=True,
            connect_args={"uri": True, "timeout": 5.0})
        _SessionFactory_ro = sessionmaker(bind=_engine_ro, expire_on_commit=False)
    return _SessionFactory_ro()


def reset_ro_engine() -> None:
    """测试/换库用：丢弃只读引擎缓存。"""
    global _engine_ro, _SessionFactory_ro
    _engine_ro, _SessionFactory_ro = None, None


def corpus_chars(account_id: int) -> int:
    """该账号全部文章的正文总字数（语料规模观测点，v0.1.12 补丁 P2-9）。

    INSTR↔FTS5 切换阈值（≤2000 万字，定稿 §三）依赖这个数可观测。
    """
    s = session()
    try:
        v = s.query(func.coalesce(func.sum(func.length(Article.body_text)), 0)) \
             .filter(Article.account_id == account_id).scalar()
        return int(v or 0)
    finally:
        s.close()


def _add_missing_columns(engine) -> list:
    """加列式自动迁移：模型里新增的列，ALTER TABLE 补到旧库上（不删不改，安全幂等）。"""
    added = []
    with engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            rows = conn.exec_driver_sql(f"PRAGMA table_info({table.name})").fetchall()
            if not rows:
                continue  # 新表交给 create_all
            have = {r[1] for r in rows}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = f"{col.name} {col.type.compile(dialect=engine.dialect)}"
                d = col.default
                if d is not None and getattr(d, "is_scalar", False):
                    v = d.arg
                    if isinstance(v, bool):
                        lit = str(int(v))
                    elif isinstance(v, str):
                        lit = "'" + v.replace("'", "''") + "'"
                    elif v is None:
                        lit = "NULL"
                    else:
                        lit = str(v)
                    ddl += f" DEFAULT {lit}"
                conn.exec_driver_sql(f"ALTER TABLE {table.name} ADD COLUMN {ddl}")
                added.append(f"{table.name}.{col.name}")
        conn.commit()
    return added


def _init_lock_path() -> Path:
    """初始化锁与库文件同目录（Docker 下 data/ 是共享卷，两容器能互斥）。"""
    from .config import _root
    return _root() / "data" / "init.lock"


def init_db() -> list:
    """建库/补列；返回本次新增的列（供测试与状态页提示）。

    v0.5.1：整个初始化在跨进程文件锁内执行（最多等 30 秒），
    Docker 的 app/worker 两个容器同时启动时不会并发 create_all / ALTER TABLE。
    """
    get_engine()
    lock_path = _init_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        Base.metadata.create_all(_engine)
        return _add_missing_columns(_engine)
    with open(lock_path, "w") as f:
        deadline = time.monotonic() + 30.0
        while True:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if time.monotonic() > deadline:
                    raise RuntimeError("init_db 等待初始化锁超时（另一进程正在建表？）") from e
                time.sleep(0.05)
        try:
            Base.metadata.create_all(_engine)
            return _add_missing_columns(_engine)
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def ensure_account(name: str, appid: str = "", mock: Optional[bool] = None) -> Account:
    """按名字取/建账号。mock=None 表示不改现有账号的 mock 标志。"""
    init_db()
    s = session()
    try:
        acc = s.query(Account).filter_by(name=name).first()
        if acc is None:
            acc = Account(name=name, appid=appid, mock=mock if mock is not None else True)
            s.add(acc)
        else:
            acc.appid = appid or acc.appid
            if mock is not None:
                acc.mock = mock
        s.commit()
        s.refresh(acc)
        return acc
    finally:
        s.close()
