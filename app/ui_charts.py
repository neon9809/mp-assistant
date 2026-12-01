"""看板图表（从 app.py 拆出，P2-3）：plotly 统一品牌色与样式。"""
from __future__ import annotations

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go

from mpan.constants import BIG_COLORS, BIG_MAP, BRAND_BLUE, BRAND_GREEN, SCENE_COLORS, SCENES

CHART_STYLE = dict(
    margin=dict(l=8, r=8, t=26, b=8),
    legend=dict(orientation="h", y=1.08, x=0, title=None),
    paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
    font=dict(color="#182B49", size=13),
)


def donut(sums: pd.Series):
    fig = px.pie(values=sums.values, names=sums.index, hole=0.58,
                 color=sums.index, color_discrete_map=BIG_COLORS)
    fig.update_traces(textinfo="percent", textfont_size=13)
    fig.update_layout(**CHART_STYLE, height=300)
    return fig


def stacked_monthly(df: pd.DataFrame):
    df2 = df.copy()
    df2["月"] = pd.to_datetime(df2["发布日期"]).dt.strftime("%Y-%m")
    stacked = df2.groupby("月")[SCENES].sum()
    out = pd.DataFrame(index=stacked.index)
    for big, scenes in BIG_MAP.items():
        cols = [c for c in scenes if c in stacked.columns]
        out[big] = stacked[cols].sum(axis=1) if cols else 0
    fig = px.bar(out.sort_index().reset_index(), x="月", y=list(BIG_MAP.keys()),
                 color_discrete_map=BIG_COLORS)
    fig.update_layout(barmode="stack", **CHART_STYLE, height=320, yaxis_title=None)
    return fig


def area_monthly_reads(df: pd.DataFrame):
    df2 = df.copy()
    df2["月"] = pd.to_datetime(df2["发布日期"]).dt.strftime("%Y-%m")
    monthly = df2.groupby("月")["总阅读人数"].sum()
    fig = px.area(monthly)
    fig.update_traces(line_color=BRAND_BLUE, fillcolor="rgba(29,95,173,.12)")
    fig.update_layout(**CHART_STYLE, height=300, showlegend=False, yaxis_title=None)
    return fig


def fans_line(ft: pd.DataFrame):
    fig = px.line(ft, x=ft.index, y="累计粉丝")
    fig.update_traces(line_color=BRAND_GREEN)
    fig.update_layout(**CHART_STYLE, height=300, showlegend=False, yaxis_title=None)
    fig.update_xaxes(tickformat="%m-%d")
    return fig


def scene_stack_bar(top: pd.DataFrame):
    fig = go.Figure()
    for sc in SCENES:
        fig.add_trace(go.Bar(name=sc, x=top["标题"].str.slice(0, 14), y=top[sc],
                             marker_color=SCENE_COLORS[sc]))
    fig.update_layout(barmode="stack", **CHART_STYLE, height=280,
                      xaxis_title=None, yaxis_title=None)
    return fig


def lifecycle_fig(lc: pd.DataFrame):
    fig = px.line(lc, x="发布后天数", y="占最终阅读%", markers=True)
    fig.update_traces(line_color=BRAND_BLUE)
    fig.update_layout(**CHART_STYLE, height=320, showlegend=False,
                      xaxis_title="发布后天数", yaxis_title="占最终阅读比例（中位数 %）")
    return fig


def early_lifecycle_fig(el: pd.DataFrame):
    fig = px.bar(el, x="发布后天数", y="阅读中位数", text="样本数")
    fig.update_traces(marker_color=BRAND_GREEN)
    fig.update_layout(**CHART_STYLE, height=280, showlegend=False, yaxis_title=None)
    return fig
