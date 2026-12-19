"""公众号分析助手（mp-assistant）看板：streamlit run app/app.py

v0.5.1（审计修复）：
- P1-5 CONF 改为 30 秒缓存，管理面板改配置后即时生效（此前模块级快照要重启进程）；
- P1-7 settings.json 损坏时顶部亮红横幅说明（不再静默降级）；
- P2 榜单渠道列按 SCENES 名取，不再依赖 DataFrame 列序 df.columns[4:11]；
- 系统状态页增加死信/空日/接口调用次数。
v0.1.18（飞牛商店审核整改）：
- 看板 TOTP 安全引导：管理员解锁后若既无当前 TOTP 也无永久跳过标记，必须当场绑定 TOTP 或逐字确认
  风险声明后才渲染管理面板（逻辑在 admin_ui.render_security_onboarding）；
- 绑定 / 解除 TOTP 后的结果提示（current_flash，带时效）。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from typing import List, Optional

import pandas as pd
import streamlit as st

APP_DIR = Path(__file__).resolve().parent
PROJECT = APP_DIR.parent
for _p in (str(PROJECT), str(APP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from admin_ui import (  # noqa: E402
    current_flash,
    gate_configured,
    is_authed,
    locked_page,
    login_gate,
    noauth_allowed,
    protected_pages,
    render_admin_dialog,
    sync_trust,
    trust_waited,
)
from data_access import (  # noqa: E402
    accounts,
    big_class_sums,
    caliber_note,
    follower_trend,
    kw_from_df,
    load_rows,
    monthly_kw_table,
    months_with_data,
    node_history_cached,
    per_article_keywords,
    topic_board_ids,
    topic_boards,
)
from rank_boards import full_board_button, full_board_df, safe_filename  # noqa: E402
from search_page import categories_of, render_search_page  # noqa: E402
from ui_charts import (  # noqa: E402
    area_monthly_reads,
    donut,
    early_lifecycle_fig,
    fans_line,
    lifecycle_fig,
    scene_stack_bar,
    stacked_monthly,
)

from mpan import llm as mpan_llm  # noqa: E402
from mpan.analysis import (  # noqa: E402
    early_lifecycle,
    growth_board,
    lifecycle_curve,
    period_bounds_month,
    period_bounds_year,
    semester_list,
)
from mpan.config import load_config  # noqa: E402
from mpan.constants import (  # noqa: E402
    APP_EN,
    APP_NAME,
    APP_VER,
    CALIBER_D30_NOTE,
    PAGE_BOARDS,
    PAGE_KEYWORDS,
    PAGE_OVERVIEW,
    PAGE_RANK,
    PAGE_SEARCH,
    PAGE_STATUS,
    PAGE_TOPICS,
    PAGES,
    SCENES,
)
from mpan.db import Article, DailyAccount, SyncRun, SyncShard, SyncState, init_db, session  # noqa: E402
from mpan.topics import ensure_nodes  # noqa: E402

st.set_page_config(page_title=APP_NAME, page_icon=":material/query_stats:", layout="wide")


@st.cache_data(ttl=30, show_spinner=False)
def _cached_config() -> dict:
    """P1-5：配置 30 秒缓存；管理面板保存后 st.cache_data.clear() 立即生效。"""
    return load_config()


CONF = _cached_config()
mpan_llm.configure(CONF.get("llm", {}))
init_db()
ensure_nodes()
sync_trust(CONF)  # v0.5.3：读回浏览器信任令牌（1px 隐藏组件）
if _flash := current_flash():  # v0.1.18：绑定 / 解除 TOTP、完成安全引导等结果提示（st.rerun 之后仍可见）
    st.success(_flash)

st.markdown("""<style>
/* 隐藏侧栏与顶部原生 Header，全面改用横幅导航 */
section[data-testid="stSidebar"]{display:none;}
[data-testid="stHeader"]{display:none;}
[data-testid="stAppViewContainer"] > section[data-testid="stMain"] > div{padding-top:0;}
[data-testid="stMainBlockContainer"]{padding-top:0;}
/* 指标卡片 */
[data-testid="stMetric"]{background:#FFFFFF;border:1px solid #E3EAF3;border-radius:14px;
 padding:16px 20px;box-shadow:0 1px 3px rgba(24,43,73,.06);}
[data-testid="stMetricValue"]{font-weight:800;color:#12294E;font-size:1.55rem;}
[data-testid="stMetricLabel"]{color:#5B6B84;font-weight:500;}
/* 品牌横幅 */
.brand-bar{display:flex;align-items:center;gap:14px;padding:4px 2px;}
.brand-logo{width:42px;height:42px;border-radius:12px;color:#fff;font-size:22px;font-weight:800;
 display:flex;align-items:center;justify-content:center;
 background:linear-gradient(135deg,#1D5FAD 0%,#2E86C5 55%,#3CA353 100%);}
.brand-name{font-size:21px;font-weight:800;color:#12294E;line-height:1.15;}
.brand-sub{font-size:12px;color:#7A89A0;}
@media (max-width:900px){.brand-sub{display:none;}.brand-name{font-size:18px;}.brand-logo{width:34px;height:34px;font-size:16px;}}
/* 品牌横幅：与屏幕等宽、吸附顶部（v0.1.11）。Streamlit 在 columns 外套了一层 stLayoutWrapper
   （高度只有 banner 自身），sticky 会被困在里面，必须 display:contents 让它的盒子消失；
   页边距 ≥864px 为 80px、<864px 为 16px（断点实测），用负外边距抵消、宽度显式加回。 */
div[data-testid="stLayoutWrapper"]:has(.brand-bar){display:contents;}
.stHorizontalBlock:has(.brand-bar){
 align-items:center !important;
 position:sticky;top:0;z-index:100;
 width:calc(100% + 160px);max-width:none;
 margin:0 -80px 14px;padding:10px 80px;gap:1.2rem;
 background:rgba(255,255,255,.94);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);
 border:0;border-bottom:1px solid #E3EAF3;border-radius:0;
 box-shadow:0 2px 10px rgba(24,43,73,.05);}
@media (max-width:863px){
 .stHorizontalBlock:has(.brand-bar){width:calc(100% + 32px);margin:0 -16px 14px;padding:8px 16px;}}
/* 隐藏的信任令牌组件（1px iframe）与纯样式块不能占位（主块是 gap:16px 的 flex 列，0 高也会撑出间隙），
   脱离文档流后 banner 才能贴顶 */
[data-testid="stElementContainer"]:has(iframe[src*="trust_store"]),
[data-testid="stElementContainer"]:has([data-testid="stMarkdownContainer"] > style:only-child){
 position:absolute !important;top:0;left:0;width:1px;height:1px !important;margin:0 !important;padding:0 !important;overflow:hidden;}
[data-testid="stElementContainer"]:has(iframe[src*="trust_store"]) > div{
 height:1px !important;margin:0 !important;padding:0 !important;}
.stHorizontalBlock:has(.brand-bar) [data-testid="stWidgetLabel"] p{
 font-size:12px;color:#5B6B84;font-weight:600;margin-bottom:2px;}
/* 横幅选项卡 */
.stTabs [data-baseweb="tab-list"]{gap:2px;border-bottom:2px solid #E3EAF3;}
.stTabs button{font-size:15px;font-weight:600;color:#5B6B84;padding:10px 20px 8px;}
.stTabs button[aria-selected="true"]{color:#1D5FAD;border-color:#1D5FAD;}
/* 子标题强调条 */
[data-testid="stSubheader"]{border-left:4px solid #1D5FAD;padding-left:10px;}
/* 表格卡片化 */
[data-testid="stDataFrame"]{border:1px solid #E3EAF3;border-radius:12px;overflow:hidden;}
div[data-testid="stVerticalBlockBorderWrapper"]{border-radius:16px;
 box-shadow:0 1px 3px rgba(24,43,73,.06);}
.stCaption,caption,p[data-testid="stCaptionContainer"]{color:#7A89A0;}
/* 二级切换 */
[data-testid="stSegmentedControl"] button,[data-testid="stButtonGroup"] button{
 font-size:13px;padding:3px 10px;font-weight:600;}
/* 一级导航 */
.st-key-main_nav [data-testid="stSegmentedControl"]{border-bottom:2px solid #E3EAF3;border-radius:0;}
.st-key-main_nav button{font-size:15px;padding:8px 14px;border-radius:0;}
.st-key-main_nav button[aria-checked="true"]{color:#1D5FAD;border-bottom:2px solid #1D5FAD;}
[data-testid="stSegmentedControl"] button[aria-checked="true"],
[data-testid="stButtonGroup"] button[aria-checked="true"]{color:#1D5FAD;}
/* 表单主按钮：保证白字。禁用态除外（v0.1.18）：浅色主题下禁用的主按钮底色近白，强制白字会让按钮文字消失 */
[data-testid="stBaseButton-primaryFormSubmit"]:not(:disabled) p,
[data-testid="stBaseButton-primary"]:not(:disabled) p{color:#FFFFFF !important;}
</style>""", unsafe_allow_html=True)

# ------------------------------------------------------------------ 登录门（v0.5.2 按页门禁）
# 所有页面都受保护（默认，与 v0.5 一致）→ 整站登录门；只有部分页面受保护 → 应用照常渲染，
# 受保护页面在各自位置显示锁卡（locked_page），验证一次后全部打开（v0.5.3：免验证期见安全页）。
GATE_ON = gate_configured(CONF)
PROTECTED = protected_pages(CONF)
AUTHED = is_authed(CONF)
if GATE_ON and not AUTHED and not noauth_allowed(CONF) and not trust_waited():
    # 首次加载、浏览器令牌尚未回报：先不画登录门，避免信任用户看到闪一下
    st.caption("正在检查此设备的登录状态。若未自动进入，可手动验证。")
    if st.button("验证", key="force_login_form"):
        st.session_state["__trust_raw__"] = "{}"
        st.rerun()
    st.stop()
if GATE_ON and not AUTHED and not noauth_allowed(CONF) and PROTECTED == set(PAGES):
    login_gate(CONF, APP_NAME)
    st.stop()

if CONF.get("settings_error"):
    st.error("配置文件问题：" + str(CONF["settings_error"]))


def _locked(page: str) -> bool:
    return page in PROTECTED and not AUTHED and not noauth_allowed(CONF)


# ------------------------------------------------------------------ 辅助
def conf_llm_enabled() -> bool:
    return bool(CONF.get("llm", {}).get("enabled") and CONF["llm"].get("api_key"))


def _llm_budget(max_per_day: int = 10) -> int:
    """P1-7：LLM 显式生成的每日预算（页面内计数，重启后重置）。"""
    day = dt.date.today().isoformat()
    used_day, used = st.session_state.get("_llm_topic_day"), st.session_state.get("_llm_topic_used", 0)
    if used_day != day:
        st.session_state["_llm_topic_day"] = day
        st.session_state["_llm_topic_used"] = 0
        used = 0
    return max(0, max_per_day - used)


def px_bar_finish(w):
    import plotly.express as px
    from ui_charts import CHART_STYLE
    fig = px.bar(w.iloc[::-1], x="加权完读率%", y="分类", orientation="h",
                 text="加权完读率%", color_discrete_sequence=["#3CA353"])
    fig.update_layout(**CHART_STYLE, height=max(260, 44 * len(w)), showlegend=False,
                      xaxis_title=None, yaxis_title=None)
    return fig

RANK_VIEWS = ["总榜", "增量榜", "完读率", "订阅观众", "朋友圈", "算法推荐", "好友转发", "搜一搜"]


def render_rank_views(df: pd.DataFrame, acc_id: int, label: str,
                      only_ids: Optional[List[int]] = None, view: str = "总榜"):
    """榜单子视图渲染（「榜单」与「专题榜单」共用）。

    子榜：总榜 / 增量榜 / 完读率 / 订阅观众 / 朋友圈 / 算法推荐 / 好友转发 / 搜一搜，
    全部基于传入的 df（专题榜单传入成员文章子集；增量与生命周期按 only_ids 过滤）。
    """
    scene_map = {"订阅观众": "公众号消息", "朋友圈": "朋友圈", "算法推荐": "推荐",
                 "好友转发": "聊天会话", "搜一搜": "搜一搜"}

    def render_channel(name, scene):
        key = "总阅读人数" if scene is None else scene
        cols: list = []
        for c in (["标题", "发布日期", "分类", key, "完读率%", "最新统计日", "文章年龄", "成熟度"]
                  + list(SCENES)):
            if c in df.columns and c not in cols:
                cols.append(c)
        num_cols: list = []
        for c in [key, "文章年龄"] + list(SCENES):
            if c not in num_cols:
                num_cols.append(c)
        column_config = {
            "发布日期": st.column_config.DateColumn("发布日期"),
            "最新统计日": st.column_config.DateColumn("最新统计日"),
            **{c: st.column_config.NumberColumn(c, format="%,d") for c in num_cols},
            "完读率%": st.column_config.ProgressColumn(
                "完读率", min_value=0, max_value=100, format="%.1f%%"),
        }
        top = df.sort_values(key, ascending=False).head(10)
        full = full_board_df(df, key, cols)
        st.caption(f"按「{key}」排序 · 内容队列口径（每篇最新快照） · Top10；"
                   "「成熟」=30 天窗口走完（终值），「增长中」数值会继续上涨")
        st.dataframe(top[cols], width="stretch", hide_index=True, column_config=column_config)
        full_board_button(full, f"{label} · {name} · 按「{key}」排序 · 内容队列口径（每篇最新快照）",
                          column_config, key=f"full_{name}_{acc_id}_{label}",
                          csv_name=f"榜单_{name}_{safe_filename(label)}.csv")
        st.plotly_chart(scene_stack_bar(top))
        if name == "总榜" and conf_llm_enabled():
            summary_key = ("board_summary", acc_id, label, tuple(top["msgid"]))
            if st.button("让大模型总结这份榜单的特征", key="llm_board"):
                recs = [{"title": r["标题"], "read_user": int(r["总阅读人数"]),
                         "share_user": int(r.get("分享人数", 0)),
                         "finish_rate_pct": float(r["完读率%"]), "maturity": r["成熟度"],
                         "channels": {sc: int(r.get(sc, 0)) for sc in SCENES}}
                        for _, r in top.iterrows()]
                with st.spinner("生成中…"):
                    text = mpan_llm.board_summary(label, recs, {})
                if text:
                    st.session_state.setdefault("board_summaries", {})[summary_key] = text
                else:
                    st.error(f"LLM 调用失败：{mpan_llm.LAST_ERROR or '未知原因'}")
            if summary := st.session_state.get("board_summaries", {}).get(summary_key):
                st.success(summary)

    if view == "增量榜":
        win = st.segmented_control("增量窗口", ["近 1 天", "近 7 天"],
                                   default="近 1 天", key="growth_win") or "近 1 天"
        days = 1 if win == "近 1 天" else 7
        s = session()
        try:
            gb_full = growth_board(s, acc_id, days=days, only_article_ids=only_ids, top_n=10 ** 6)
            gb = gb_full.head(10).reset_index(drop=True)
            lc = lifecycle_curve(s, acc_id, only_article_ids=only_ids)
            el = early_lifecycle(s, acc_id, only_article_ids=only_ids)
        finally:
            s.close()
        st.caption(f"{win}阅读增量 = 最新快照 − {days} 天前快照；只统计仍在 30 天窗口内的推文。")
        if gb.empty:
            st.info("增量数据还在积累：同步会把每篇推文发表后 30 天的逐日快照落库，"
                    "攒够两天后这里就能看谁还在涨。")
        else:
            gb_config = {
                "发布日期": st.column_config.DateColumn("发布日期"),
                "统计日": st.column_config.DateColumn("统计日"),
                "当前阅读": st.column_config.NumberColumn(format="%,d"),
                "增量": st.column_config.NumberColumn(format="+%,d"),
                "涨幅%": st.column_config.NumberColumn(format="%.1f%%"),
                "距发布天数": st.column_config.NumberColumn("发布天数"),
            }
            st.dataframe(gb, width="stretch", hide_index=True, column_config=gb_config)
            full_board_button(gb_full, f"{label} · 增量榜 · {win} · 最新快照 − {days} 天前快照",
                              gb_config, key=f"full_增量榜_{days}_{acc_id}_{label}",
                              csv_name=f"榜单_增量榜_{win}_{safe_filename(label)}.csv")
        st.subheader("推送传播生命周期（近 45 天发布 · 只用成熟文章 · 占 D30 终值比例）")
        st.caption(CALIBER_D30_NOTE)
        if lc.empty:
            st.info("还没有走完 30 天窗口的文章；成熟曲线会随每日同步自动出现。")
        else:
            st.plotly_chart(lifecycle_fig(lc))
            picks = "、".join(f"第{int(r['发布后天数'])}天 {int(r['样本数'])}篇"
                              for _, r in lc.iterrows() if int(r["发布后天数"]) in (0, 1, 3, 7, 14, 29))
            st.caption("样本数：" + picks)
        if not el.empty:
            st.subheader("未成熟文章的早期曲线（D1/D3/D7，不代表最终阅读）")
            st.plotly_chart(early_lifecycle_fig(el))
            st.caption(f"当前未成熟文章 {el.attrs.get('未成熟文章数', 0)} 篇；"
                       "数值为区间内中位数，仍会继续增长。")
    elif view == "完读率":
        min_reads = st.slider("只看总阅读人数 ≥", 500, 10000, 2000, step=500,
                              help="避免低阅读量文章刷高完读率")
        pool = df[df["总阅读人数"] >= min_reads]
        st.caption(f"门槛 {min_reads:,} 以上共 {len(pool)} 篇（榜单共 {len(df)} 篇）")
        fr_cols = ["标题", "发布日期", "分类", "总阅读人数", "成熟度", "完读率%"]
        full = full_board_df(pool, "完读率%", fr_cols)
        top = full.head(10)
        fr_config = {
            "发布日期": st.column_config.DateColumn("发布日期"),
            "总阅读人数": st.column_config.NumberColumn(format="%,d"),
            "完读率%": st.column_config.ProgressColumn(
                "完读率", min_value=0, max_value=100, format="%.1f%%"),
        }
        st.dataframe(top, width="stretch", hide_index=True, column_config=fr_config)
        full_board_button(full, f"{label} · 完读率 · 总阅读人数 ≥ {min_reads:,} · 门槛内共 {len(full)} 篇",
                          fr_config, key=f"full_完读率_{acc_id}_{label}",
                          csv_name=f"榜单_完读率_{safe_filename(label)}.csv")
        st.subheader("各分类平均完读率（按阅读人数加权）")
        if pool.empty:
            st.info("当前门槛下没有文章，请调低门槛。")
        else:
            w = pool.assign(_w=pool["完读率%"] * pool["总阅读人数"]) \
                    .groupby("分类").agg(_w=("_w", "sum"), n=("总阅读人数", "sum"),
                                         发文数=("标题", "count"))
            w["加权完读率%"] = (w["_w"] / w["n"]).round(1)
            w = w.sort_values("加权完读率%", ascending=False).reset_index()
            fig = px_bar_finish(w)
            st.plotly_chart(fig)
            st.dataframe(w[["分类", "加权完读率%", "发文数", "n"]]
                         .rename(columns={"n": "总阅读人数"}),
                         width="stretch", hide_index=True,
                         column_config={
                             "加权完读率%": st.column_config.NumberColumn(format="%.1f%%"),
                             "总阅读人数": st.column_config.NumberColumn(format="%,d"),
                         })
    else:
        render_channel(view, scene_map.get(view))


# ------------------------------------------------------------------ 品牌横幅 + 控件行
accts = accounts()

def _disp(name: str) -> str:
    """账号显示名：settings 里的 display_name 别名（管理面板可改），否则用内部名。"""
    for a in CONF.get("accounts", []):
        if a.get("name") == name and str(a.get("display_name", "") or "").strip():
            return a["display_name"].strip()
    return name


def _is_mock(name: str) -> bool:
    """账号是否模拟模式：读配置真源（settings 合并后），不依赖 DB 标志（v0.1.5，
    此前凭据页关闭模拟后 DB 标志要等下一轮同步才翻正，显示滞后）。"""
    for a in CONF.get("accounts", []):
        if a.get("name") == name:
            return bool(a.get("mock", True))
    return True


def open_management(task=None):
    st.session_state["show_admin"] = True
    if task:
        st.session_state["admin_task"] = task


b_brand, b_acc, b_mgr = st.columns([3, 2, 1], vertical_alignment="center")
with b_brand:
    st.markdown(
        '<div class="brand-bar"><div class="brand-logo">析</div><div>'
        f'<div class="brand-name">{APP_NAME}</div>'
        f'<div class="brand-sub">{APP_EN} {APP_VER} · 微信公众号运营数据整合分析 · 开源内测版</div>'
        "</div></div>", unsafe_allow_html=True)
with b_acc:
    if len(accts) > 1:
        acc_id, acc_name, _ = st.selectbox("当前公众号", accts, format_func=lambda x: _disp(x[1]),
                                            key="current_account")
    elif accts:
        acc_id, acc_name, _ = accts[0]
        st.text(f"当前公众号：{_disp(acc_name)}")
    else:
        acc_name = ""
with b_mgr:
    if st.session_state.get("show_admin"):
        if st.button("返回分析看板", key="back_to_analysis"):
            st.session_state["show_admin"] = False
            st.rerun()
    elif accts:
        st.button("管理 🔒" if _locked("管理") else "管理", key="open_manage",
                  on_click=open_management)

if st.session_state.get("show_admin"):
    st.header("管理工作区")
    st.caption("在这里管理账号、同步数据或导出报告。完成后可返回分析看板。")
    render_admin_dialog(acc_name, CONF)
    st.stop()

if not accts:
    st.header("连接第一个公众号")
    st.write("先在服务器设置管理员密码并解锁「管理」，按引导完成看板安全设置（绑定 TOTP 动态码，或确认风险后跳过），"
             "再添加公众号并同步数据。也可以先用模拟账号体验分析。")
    st.button("开始配置", type="primary", on_click=open_management, args=("公众号凭据",))
    st.stop()

today = dt.date.today()
NAV = PAGES[:-1]
nav = st.segmented_control("导航", NAV, default=PAGE_OVERVIEW, key="main_nav",
                           label_visibility="collapsed") or PAGE_OVERVIEW
if _locked(nav):
    locked_page(CONF, nav)
    st.stop()

st.header(nav)
view = "总榜"
if nav in (PAGE_RANK, PAGE_BOARDS):
    view = st.segmented_control("榜单视图", RANK_VIEWS, default="总榜",
                                key=f"rank_view_{nav}") or "总榜"

has_period = nav in (PAGE_OVERVIEW, PAGE_KEYWORDS) or (nav == PAGE_RANK and view != "增量榜")
if has_period:
    PUB_MONTHS = months_with_data(acc_id)
    b_mode, b_val = st.columns(2)
    mode = b_mode.selectbox("统计口径", ["年度", "学期", "月度"])
    if mode == "年度":
        years = sorted({int(m[:4]) for m in PUB_MONTHS}) or [today.year]
        year = b_val.selectbox("年份", years, index=len(years) - 1)
        bounds, label = period_bounds_year(year), f"{year} 年"
    elif mode == "月度":
        opts = [m for m in PUB_MONTHS if m <= today.strftime("%Y-%m")] or [today.strftime("%Y-%m")]
        pick = b_val.selectbox("月份", opts, index=len(opts) - 1)
        y, m = int(pick[:4]), int(pick[5:])
        bounds, label = period_bounds_month(y, m), f"{y} 年 {m} 月"
    else:
        sems = semester_list(CONF.get("periods"))
        cur_idx = 0
        for i, (_nm, s0, s1) in enumerate(sems):
            if s0 <= today <= s1:
                cur_idx = i
                break
        else:
            started = [i for i, (_nm, s0, _s1) in enumerate(sems) if s0 <= today]
            cur_idx = started[-1] if started else max(0, len(sems) - 2)
        sem_label = b_val.selectbox("学期", [s[0] for s in sems], index=cur_idx)
        bounds, label = ((dt.date.fromisoformat(PUB_MONTHS[0] + "-01") if PUB_MONTHS else dt.date(today.year, 1, 1)), dt.date.today()), "全部"
        for name, s0, s1 in sems:
            if name == sem_label:
                bounds, label = (s0, s1), name
    df = load_rows(acc_id, *bounds, include_text=nav == PAGE_KEYWORDS)
else:
    # v0.1.12：.get 兜底——新增页面忘配 label 时只少一句文案，不再 KeyError 崩整页
    label = {PAGE_RANK: "截至最新统计日", PAGE_TOPICS: "未来选题窗口",
             PAGE_BOARDS: "全历史专题", PAGE_STATUS: "最近同步状态"}.get(nav, "全部文章")
st.caption(f"{_disp(acc_name)} · {'模拟数据' if _is_mock(acc_name) else '真实账号'} · {label}")

# ------------------------------------------------------------------ 总览
if nav == PAGE_OVERVIEW:
    if _locked(PAGE_OVERVIEW):
        locked_page(CONF, PAGE_OVERVIEW)
    elif df.empty:
        st.info("该区间暂无统计。可切换时间范围，或前往管理工作区同步当前账号。")
        st.button("前往数据同步", key="empty_sync", on_click=open_management, args=("数据起点与同步",))
    else:
        st.caption(caliber_note() + "　数据与统计说明：官方逐篇数据只保留发表后 30 天。")
        total_read = int(df["总阅读人数"].sum())
        ft = follower_trend(acc_id, bounds[0], bounds[1])
        c1, c2, c3, c4, c5 = st.columns(5)

        def wan(n: int) -> str:
            return f"{n / 10000:.1f} 万" if n >= 100000 else f"{n:,}"

        c1.metric("发文数", f"{len(df)}")
        c2.metric("总阅读人数", wan(total_read))
        c3.metric("篇均阅读", f"{int(total_read / len(df)):,}")
        c4.metric("成熟文章", f"{int((df['成熟度'] == '成熟').sum())}")
        c5.metric("累计粉丝", wan(int(ft['累计粉丝'].iloc[-1])) if not ft.empty else "—")
        left, right = st.columns([3, 2])
        with left:
            st.subheader("月度阅读趋势")
            st.plotly_chart(area_monthly_reads(df))
        with right:
            st.subheader("渠道大类构成")
            st.plotly_chart(donut(big_class_sums(df)))
        st.subheader("月度渠道构成")
        st.plotly_chart(stacked_monthly(df))
        if not ft.empty:
            st.subheader(f"粉丝增长（{bounds[0]} ~ {bounds[1]}）")
            st.plotly_chart(fans_line(ft))

# ------------------------------------------------------------------ 榜单
if nav == PAGE_RANK:
    if _locked(PAGE_RANK):
        locked_page(CONF, PAGE_RANK)
    elif has_period and df.empty:
        st.info("该区间暂无数据。")
    else:
        render_rank_views(df if has_period else pd.DataFrame(), acc_id, label, view=view)

# ------------------------------------------------------------------ 专题榜单（v0.5.6）
if nav == PAGE_BOARDS:
    if _locked(PAGE_BOARDS):
        locked_page(CONF, PAGE_BOARDS)
    else:
        boards = topic_boards(acc_id)
        if not boards:
            st.info("还没有专题榜单：在「管理」→「专题榜单」中创建，并搜索勾选推文加入。")
            st.button("管理专题榜单", on_click=open_management, args=("专题榜单",))
        else:
            t_left, t_right = st.columns([3, 1.2], vertical_alignment="center")
            with t_right:
                board_pick = st.selectbox("查看榜单", [b[1] for b in boards],
                                          key="topic_pick", label_visibility="collapsed")
            board_id = next(b[0] for b in boards if b[1] == board_pick)
            ids, _ = topic_board_ids(board_id)
            df_topic = load_rows(acc_id, dt.date.min, today, include_text=False, board_id=board_id)
            st.caption(f"专题榜单「{board_pick}」 · 成员 {len(ids)} 篇 · 有统计 {len(df_topic)} 篇；"
                       "子榜口径与「榜单」页一致。")
            if df_topic.empty:
                st.info("成员文章暂无统计，请先同步。" if ids else "该榜单还没有成员文章，请先添加。")
                st.button("管理专题榜单", on_click=open_management, args=("专题榜单",))
            else:
                render_rank_views(df_topic, acc_id, f"专题「{board_pick}」", only_ids=ids, view=view)

# ------------------------------------------------------------------ 关键词
if nav == PAGE_KEYWORDS:
    if _locked(PAGE_KEYWORDS):
        locked_page(CONF, PAGE_KEYWORDS)
    elif df.empty:
        st.info("该区间暂无数据。")
    else:
        STOP_FILE = Path(__file__).resolve().parent.parent / "data" / "keyword_stoplist.json"

        def load_excl() -> set:
            if STOP_FILE.exists():
                try:
                    return set(json.loads(STOP_FILE.read_text(encoding="utf-8")))
                except Exception:
                    return set()
            return set()

        def save_excl(words: set) -> None:
            from mpan.config import atomic_write_text
            STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(STOP_FILE, json.dumps(sorted(words), ensure_ascii=False), mode=0o644)

        excl = load_excl()
        kw_mode = st.segmented_control("关键词口径", ["全部文章", "仅阅读 Top10 榜"],
                                        default="全部文章", label_visibility="collapsed") or "全部文章"
        only_top = 10 if kw_mode != "全部文章" else 0
        kws = kw_from_df(df, only_top, excl)

        st.subheader(f"关键词词云（{label} · {kw_mode}）")
        st.caption("评分 = 文档频率 × 词长先验 × 标题通道加权（标题命中的文档占比）；"
                   "校名等无分析价值的词可在下方排除。")
        if kws:
            wmax = max(wt for _, wt in kws)
            wmin = min(wt for _, wt in kws)
            palette = ["#1D5FAD", "#3D6FB5", "#3CA353", "#E8A33D", "#7EA6E0", "#6E7F9A", "#8FA8C9"]
            spans = []
            for i, (w, wt) in enumerate(kws):
                t = (wt - wmin) / (wmax - wmin) if wmax > wmin else 1.0
                size = int(15 + t * 33)
                color = palette[i % len(palette)]
                spans.append(f'<span title="{w}: {wt:.2f}" style="font-size:{size}px;color:{color};'
                             f'padding:2px 10px;font-weight:{700 if t > 0.55 else 400};">{w}</span>')
            st.markdown('<div style="display:flex;flex-wrap:wrap;align-items:baseline;background:#FFFFFF;'
                        'border:1px solid #E3EAF3;border-radius:14px;padding:20px 26px;line-height:2.1;'
                        'box-shadow:0 1px 3px rgba(24,43,73,.06);">' + "".join(spans) + "</div>",
                        unsafe_allow_html=True)
        else:
            st.info("当前口径下暂无关键词。")

        st.subheader(f"高频关键词 Top20（{label} · {kw_mode}）")
        if kws:
            kw_df = pd.DataFrame(kws, columns=["关键词", "权重"])
            import plotly.express as px
            fig = px.bar(kw_df.iloc[::-1], x="权重", y="关键词", orientation="h")
            fig.update_traces(marker_color="#1D5FAD")
            from ui_charts import CHART_STYLE
            fig.update_layout(**CHART_STYLE, height=520, showlegend=False,
                              xaxis_title=None, yaxis_title=None)
            st.plotly_chart(fig)

        st.subheader("月度前三高频关键词（该月阅读 Top10 口径 · 跨年学期按实际月份）")
        st.dataframe(monthly_kw_table(df, bounds, excl), width="stretch", hide_index=True)
        st.subheader("阅读 Top10 文章各自的 top3 关键词")
        st.dataframe(pd.DataFrame(per_article_keywords(df, excl)), width="stretch", hide_index=True,
                     column_config={"总阅读人数": st.column_config.NumberColumn(format="%,d")})

        # 页面底部：排除不相关的词
        st.divider()
        with st.container(border=True):
            st.subheader("排除不相关的词")
            st.caption("可一次多选，选好后点「提交」统一生效——只重算一次，避免逐词卡顿。")

            if "kw_excl_ms" not in st.session_state:
                st.session_state.kw_excl_ms = sorted(excl)

            pool = kw_from_df(df, only_top, set(), limit=60)
            options = [w for w, _ in pool]
            for w in sorted(set(excl) | set(st.session_state.kw_excl_ms)):
                if w not in options:
                    options.append(w)

            def _apply_excl() -> None:
                words = set(st.session_state.get("kw_excl_ms", []))
                if words != load_excl():
                    save_excl(words)
                    st.cache_data.clear()

            def _clear_excl() -> None:
                st.session_state.kw_excl_ms = []
                save_excl(set())
                st.cache_data.clear()

            with st.form("kw_excl_form", border=False):
                c1, c2 = st.columns([5, 1], vertical_alignment="bottom")
                with c1:
                    st.multiselect("选择要排除的词（可多选）", options=options, key="kw_excl_ms",
                                   placeholder="输入或选择要排除的词",
                                   label_visibility="collapsed",
                                   help="排除词保存在 data/keyword_stoplist.json，对所有统计口径生效。")
                with c2:
                    st.form_submit_button("提交", type="primary", width="stretch",
                                          on_click=_apply_excl)

            if excl:
                c1, c2 = st.columns([5, 1], vertical_alignment="center")
                with c1:
                    st.caption(f"已排除 {len(excl)} 个词：" + "、".join(sorted(excl)))
                with c2:
                    st.button("清空", key="kw_excl_clear", on_click=_clear_excl, type="tertiary")

# ------------------------------------------------------------------ 选题助手
if nav == PAGE_TOPICS:
    if _locked(PAGE_TOPICS):
        locked_page(CONF, PAGE_TOPICS)
    else:
        from mpan.topics import upcoming
        days = st.slider("未来天数", 14, 120, 45)
        budget_left = _llm_budget()
        for node, w_start, w_end in upcoming(days):
            hist = node_history_cached(node.name, acc_id)
            with st.container(border=True):
                st.markdown(f"**◆ {node.name}**　{w_start} ~ {w_end}　·　{node.note}")
                if hist["n"]:
                    st.write(f"往期 {hist['n']} 篇 · 阅读中位数 {hist.get('median_read', 0):,} · 高频词："
                             + "、".join(w for w, _ in hist["keywords"]))
                    for t in hist["titles"][:3]:
                        st.markdown(f"- {t[:42]}")
                else:
                    st.write("往期暂无数据（首次遇到该节点）")
                if conf_llm_enabled():
                    btn_key = f"llm_tip_{node.id}"
                    cache_key = f"llm_tip_cache_{acc_id}_{node.id}"
                    if st.button(f"生成「{node.name}」的 LLM 选题建议", key=btn_key,
                                 disabled=budget_left <= 0,
                                 help=f"显式生成，结果缓存；今日剩余调用额度 {budget_left}"):
                        with st.spinner("生成中…"):
                            tip = mpan_llm.topic_suggestion(
                                node.name, node.note,
                                f"往期{hist['n']}篇，阅读中位数{hist.get('median_read', 0)}",
                                "、".join(w for w, _ in hist["keywords"]))
                            st.session_state["_llm_topic_used"] = st.session_state.get("_llm_topic_used", 0) + 1
                            if tip:
                                st.session_state[cache_key] = tip
                            else:
                                st.session_state[cache_key + "_err"] = mpan_llm.LAST_ERROR or "未知原因"
                    if st.session_state.get(cache_key):
                        st.success(st.session_state[cache_key])
                    if st.session_state.get(cache_key + "_err"):
                        st.error(f"LLM 调用失败：{st.session_state[cache_key + '_err']}")
                elif budget_left <= 0:
                    st.caption("今日 LLM 调用额度已用完，明日再试。")

# ------------------------------------------------------------------ 检索（v0.1.12）
if nav == PAGE_SEARCH:
    if _locked(PAGE_SEARCH):
        locked_page(CONF, PAGE_SEARCH)
    else:
        render_search_page(acc_id, categories_of(acc_id))

# ------------------------------------------------------------------ 系统状态
if nav == PAGE_STATUS:
    if _locked(PAGE_STATUS):
        locked_page(CONF, PAGE_STATUS)
    else:
        s = session()
        try:
            runs = (s.query(SyncRun).filter_by(account_id=acc_id)
                    .order_by(SyncRun.started_at.desc()).limit(10).all())
            state = s.query(SyncState).filter_by(account_id=acc_id, kind="stats").first()
            n_art = s.query(Article).filter_by(account_id=acc_id).count()
            n_body_fail = (s.query(Article)
                           .filter(Article.account_id == acc_id, Article.fetch_status == "failed",
                                   Article.fetch_dead == False).count())  # noqa: E712
            n_dead = (s.query(Article)
                      .filter(Article.account_id == acc_id, Article.fetch_dead == True).count())  # noqa: E712
            shards = s.query(SyncShard).filter_by(account_id=acc_id).all()
            open_shards = [sh for sh in shards if not sh.complete]
            delayed_shards = [sh for sh in open_shards if sh.delayed]
            empty_shards = [sh for sh in shards if sh.last_stat_date is None]
            delayed_fans = (s.query(DailyAccount)
                            .filter(DailyAccount.account_id == acc_id, DailyAccount.is_delay == True).count())  # noqa: E712
            from mpan.db import Account
            modes = {a.name: a.mock for a in s.query(Account).all()}  # noqa: F841 保留供扩展；显示判定已改用 _is_mock（配置真源）
        finally:
            s.close()

        last = runs[0] if runs else None
        from mpan.db import corpus_chars
        c1, c2, c3, c4, c5, c6 = st.columns(6)
        c1.metric("上次同步", last.started_at.strftime("%Y-%m-%d %H:%M") if last else "—")
        c2.metric("同步结果", {"success": "成功", "failed": "失败", "partial": "部分成功",
                              "running": "进行中"}.get(last.status, "—") if last else "暂无记录")
        c3.metric("数据截至", str(state.last_date) if state else "—",
                  help="失败日期不推进水位")
        c4.metric("未完成分片", f"{len(open_shards)}",
                  help=f"含延迟 {len(delayed_shards)} 天；空日 {len(empty_shards)} 天")
        c5.metric("正文失败 / 死信", f"{n_body_fail} / {n_dead}",
                  help="死信不再重试，可在管理面板重置")
        corpus_n = corpus_chars(acc_id)
        c6.metric("语料字数", f"{corpus_n:,}",
                  help="本账号全部文章正文总字数；全文检索的全表扫描在 2000 万字内可用（超出需评估换全文索引）")
        # v0.1.7：接口每日配额显示（getApiQuota）+ 45009 配额耗尽警示
        if not _is_mock(acc_name):
            # v0.1.13（待办 ⑥）：多账号共用同一 AppID 时配额按 AppID 共享，互挤
            from mpan.appid_quota import duplicate_appid_accounts
            dup = duplicate_appid_accounts(CONF.get("accounts", []))
            if dup:
                detail = "；".join(
                    f"`{appid[:12]}…` → {'、'.join(names)}" if len(appid) > 12
                    else f"`{appid}` → {'、'.join(names)}"
                    for appid, names in dup.items())
                st.warning(f"**多账号共用 AppID**：{detail}。官方接口每日配额按 AppID 共享，"
                           "这些账号的同步会互相挤占配额（45009 风险），建议错峰同步或为高"
                           "频账号单独申请 AppID。")
            acc_cfg = next((a for a in CONF.get("accounts", []) if a.get("name") == acc_name), {})
            if str(acc_cfg.get("appid", "") or "").strip() and str(acc_cfg.get("secret", "") or "").strip():
                from mpan.wechat_client import get_api_quota
                quota = get_api_quota(acc_cfg.get("appid", ""), acc_cfg.get("secret", ""),
                                      ["/datacube/getarticletotaldetail",
                                       "/datacube/getarticletotal",
                                       "/datacube/getusersummary",
                                       "/datacube/getusercumulate"])
                if quota:
                    st.divider()
                    st.caption("**接口每日配额**（每接口独立计数，每日 0 点重置）")
                    qc1, qc2, qc3, qc4 = st.columns(4)
                    label_map = {"/datacube/getarticletotaldetail": "文章数据",
                                 "/datacube/getarticletotal": "文章数据(基础)",
                                 "/datacube/getusersummary": "粉丝增减",
                                 "/datacube/getusercumulate": "累计粉丝"}
                    for qc, (path, qq) in zip([qc1, qc2, qc3, qc4], quota.items()):
                        remain, used, limit = qq.get("remain", 0), qq.get("used", 0), qq.get("daily_limit", 0)
                        qc.metric(label_map.get(path, path), f"{used}/{limit}",
                                  delta=f"剩 {remain}", delta_color="off" if remain <= limit * 0.1 else "normal",
                                  help="已用/当日限额；剩余 ≤10% 标黄")
                else:
                    st.caption("接口配额查询暂不可用")
        # 45009 警示：最近失败分片错误含 45009
        s45009 = session()
        try:
            n_45009 = (s45009.query(SyncShard)
                       .filter(SyncShard.account_id == acc_id,
                               SyncShard.last_error.contains("45009")).count())  # noqa: E712
        finally:
            s45009.close()
        if n_45009:
            st.error(f"检测到 {n_45009} 天的数据拉取因「接口每日配额耗尽（45009）」失败："
                     f"今日剩余拉取将无法成功，每日 0 点自动恢复后点击「从起点全量补齐」即可补齐；"
                     f"紧急可在公众平台后台手动清零调用次数（每月 10 次）。")
        st.caption(f"账号：{_disp(acc_name)} · {'模拟数据' if _is_mock(acc_name) else '真实接口'} · 文章 {n_art} 篇"
                   + (f" · 延迟粉丝日 {delayed_fans} 天" if delayed_fans else ""))
        if last and last.message:
            st.caption("最近一次：" + last.message[:200])

        st.subheader("最近 10 次同步")
        st.button("管理同步任务", on_click=open_management, args=("数据起点与同步",))
        if not runs:
            st.info("还没有同步记录；worker 定时任务或管理员手动补跑后写入。")
        else:
            trig = {"cron": "定时", "manual": "手动", "admin": "管理员", "worker": "worker",
                    "history": "历史"}
            rows = []
            for r in runs:
                dur = "—"
                if r.finished_at and r.started_at:
                    sec = int((r.finished_at - r.started_at).total_seconds())
                    dur = f"{sec // 60} 分 {sec % 60} 秒" if sec >= 60 else f"{sec} 秒"
                rows.append({
                    "开始时间": r.started_at.strftime("%Y-%m-%d %H:%M"),
                    "结果": {"success": "成功", "failed": "失败", "partial": "部分成功",
                            "running": "进行中"}.get(r.status, r.status),
                    "耗时": dur,
                    "天数": r.days,
                    "调用": r.api_calls if r.api_calls is not None else "—",
                    "篇次": r.articles,
                    "触发": trig.get(r.trigger, r.trigger),
                    "说明": (r.message or "")[:80],
                })
            html = pd.DataFrame(rows).to_html(index=False, classes="sync-table", border=0, escape=True)
            st.markdown("<style>.sync-table{width:100%;border-collapse:collapse;font-size:13px;}"
                        ".sync-table th{text-align:left;color:#5B6B84;font-weight:600;"
                        "border-bottom:1px solid #E3EAF3;padding:9px 10px;white-space:nowrap;}"
                        ".sync-table td{padding:9px 10px;border-bottom:1px solid #EEF3F8;color:#182B49;}"
                        ".sync-table tr:hover td{background:#F7FAFD;}</style>" + html,
                        unsafe_allow_html=True)

        # v0.1.14：大屏服务状态（地址与令牌在管理面板「大屏」，本页不展示 token）
        # compose 下本容器 127.0.0.1 不可达 bigscreen 容器：按候选表依次探测
        import urllib.request as _ureq

        from mpan.bigscreen import bigscreen_health_urls as _burls
        bs_ok = False
        for _u in _burls(CONF):
            try:
                with _ureq.urlopen(_u, timeout=2) as _r:
                    bs_ok = _r.status == 200
            except Exception:
                bs_ok = False
            if bs_ok:
                break
        st.subheader("大屏服务")
        if bs_ok:
            st.success("运行中（端口 8503，只读令牌鉴权）· 地址与主题切换在管理面板「大屏」")
        else:
            st.info("未运行。compose 部署：docker compose up -d bigscreen；"
                    "本地开发：python -m mpan.bigscreen。配置入口在管理面板「大屏」。")
