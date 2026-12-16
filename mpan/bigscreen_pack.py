"""大屏主题包（v0.1.14）：加载、校验与回退。

设计（调研报告 2026-12-11 §1/§5 定稿）：
- 主题包只管视觉：tokens（颜色/字体）+ echarts（registerTheme 覆写段）+ layout（流式档位，可选）。
  行为（刷新/轮播/夜间降亮度/低配降载）不进主题包，归 settings.json [bigscreen]——
  管理员在面板改行为不用碰主题文件；主题包若带 playback 段将被忽略（向前兼容留位）。
- schema："mp-assistant.bigscreen-theme/1"；未知键忽略（向前兼容）。
- 查找顺序：data/themes/<name>.json（用户覆盖）→ 仓库 themes/<name>.json（出厂）→ 内置 mp-dark。
- 校验失败不抛错：audit_log 留痕后回退内置默认——大屏宁可丑不可白屏。
- 颜色一律 #rrggbb（大小写不敏感，归一为小写）；layout.tiers 按 min_ar 升序自整。
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import _root, audit_log

SCHEMA = "mp-assistant.bigscreen-theme/1"
DEFAULT_THEME_NAME = "mp-dark"
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# 内置默认 = 仓库 themes/mp-dark.json 的镜像（出厂文件丢失/损坏时的最后兜底）。
# 两处内容需保持一致：改这里必须同步 themes/mp-dark.json（tests/test_bigscreen_pack.py 有对账）。
# 配色基调：深海军蓝底 + 品牌蓝强调；系列色为蓝/绿/橙/浅蓝/朱红/金六色，
# 其中背景与面板是品牌深蓝的低亮度衍生色，六个系列色直接取自视觉识别色板。
BUILT_IN: Dict[str, Any] = {
    "schema": SCHEMA,
    "name": DEFAULT_THEME_NAME,
    "label": "深海蓝金（出厂默认）",
    "tokens": {
        "bg": "#081e32",
        "panel": "#0e2c49",
        "panel_border": "#1c4269",
        "text": "#e8f1fa",
        "text_dim": "#9db8d2",
        "accent": "#0075c2",
        "series": ["#0784c2", "#37b484", "#e2943d", "#6aa2d1", "#dc5221", "#bf9e6d"],
        "font_family": "'PingFang SC', 'Microsoft YaHei', 'Noto Sans SC', sans-serif",
    },
    "echarts": {
        "backgroundColor": "transparent",
        "textStyle": {"color": "#9db8d2"},
        "legend": {"textStyle": {"color": "#9db8d2"}},
        "tooltip": {
            "backgroundColor": "#0e2c49",
            "borderColor": "#1c4269",
            "textStyle": {"color": "#e8f1fa"},
        },
    },
    "layout": {
        "tiers": [
            {"id": "portrait", "max_ar": 0.9, "grid": "single-col",
             "font": {"chart_base_px": 14}},
            {"id": "squarish", "min_ar": 0.9, "max_ar": 1.5, "grid": "quad-2x2",
             "font": {"chart_base_px": 12}},
            {"id": "standard", "min_ar": 1.5, "max_ar": 2.1, "grid": "three-col",
             "font": {"chart_base_px": 15}},
            {"id": "wide", "min_ar": 2.1, "max_ar": 3.7, "grid": "quad",
             "font": {"chart_base_px": 16}},
            {"id": "band", "min_ar": 3.7, "grid": "quad-compact",
             "font": {"chart_base_px": 16, "kpi_value_px": 30}},
        ],
        "strip": {
            "trigger": {"min_ar": 3.7, "max_height_px": 519},
            "keep_modules": ["header", "kpi", "ticker"],
        },
        "short": {"compact_max_height_px": 720, "low_max_height_px": 600},
        "chart_label_min_width": 420,
    },
}

_TIER_DEFAULTS: Dict[str, Any] = {"min_ar": None, "max_ar": None, "grid": "three-col",
                                  "font": {}}
_GRIDS = ("three-col", "quad", "quad-2x2", "quad-compact", "single-col")


def _check_color(value: Any, where: str, errors: List[str]) -> Optional[str]:
    if isinstance(value, str) and _COLOR_RE.match(value.strip()):
        return value.strip().lower()
    errors.append(f"{where}: 期望 #rrggbb 颜色，收到 {value!r}")
    return None


def _normalize(raw: Any, errors: List[str]) -> Optional[Dict[str, Any]]:
    """结构校验 + 归一。任何必填键缺失/类型错误都记入 errors 并返回 None。"""
    if not isinstance(raw, dict):
        errors.append("主题包根必须是 JSON 对象")
        return None
    schema = raw.get("schema")
    if schema != SCHEMA:
        errors.append(f"schema 需为 {SCHEMA!r}，收到 {schema!r}")
        return None
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        errors.append(f"name 需为 1-64 位 [A-Za-z0-9_-]，收到 {name!r}")
        return None

    tokens = raw.get("tokens")
    if not isinstance(tokens, dict):
        errors.append("tokens 段缺失或不是对象")
        return None
    norm_tokens: Dict[str, Any] = {}
    for key in ("bg", "panel", "panel_border", "text", "text_dim", "accent", "font_family"):
        val = tokens.get(key)
        if key == "font_family":
            if not (isinstance(val, str) and val.strip()):
                errors.append("tokens.font_family 缺失或为空")
                continue
            norm_tokens[key] = val.strip()
            continue
        color = _check_color(val, f"tokens.{key}", errors)
        if color is None:
            return None
        norm_tokens[key] = color
    series = tokens.get("series")
    if not (isinstance(series, list) and 1 <= len(series) <= 12
            and all(_COLOR_RE.match(str(c).strip()) for c in series)):
        errors.append("tokens.series 需为 1-12 个 #rrggbb 颜色数组")
        return None
    norm_tokens["series"] = [str(c).strip().lower() for c in series]

    echarts = raw.get("echarts")
    if not isinstance(echarts, dict):
        errors.append("echarts 段缺失或不是对象")
        return None

    out: Dict[str, Any] = {
        "schema": SCHEMA,
        "name": name,
        "label": str(raw.get("label") or name),
        "tokens": norm_tokens,
        "echarts": copy.deepcopy(echarts),
        "layout": _normalize_layout(raw.get("layout"), errors),
    }
    return out


def _normalize_layout(raw: Any, errors: List[str]) -> Dict[str, Any]:
    """layout 段缺省 = 单档 standard 纯流式（探针默认栅格）；非法键回默认并记告警。"""
    base = copy.deepcopy(BUILT_IN["layout"])
    if raw is None:
        return base
    if not isinstance(raw, dict):
        errors.append("layout 段不是对象，已回退默认档位")
        return base
    out = base
    tiers = raw.get("tiers")
    if isinstance(tiers, list) and tiers:
        norm_tiers: List[Dict[str, Any]] = []
        for i, t in enumerate(tiers):
            if not isinstance(t, dict):
                errors.append(f"layout.tiers[{i}] 不是对象，已跳过")
                continue
            tier: Dict[str, Any] = {"id": str(t.get("id", ""))}
            tier.update({k: t[k] for k in _TIER_DEFAULTS if k in t})
            if "grid" in tier and tier["grid"] not in _GRIDS:
                errors.append(f"layout.tiers[{i}].grid 非法值 {tier['grid']!r}，已回默认")
                tier["grid"] = _TIER_DEFAULTS["grid"]
            # font 白名单重建（只增不删会让非法键/越界值穿透归一输出）
            tier["font"] = {}
            if isinstance(t.get("font"), dict):
                tier["font"] = {k: v for k, v in t["font"].items()
                                if k in ("chart_base_px", "kpi_value_px")
                                and isinstance(v, (int, float))
                                and not isinstance(v, bool)
                                and 6 <= v <= 64}
            for k in ("min_ar", "max_ar"):
                v = tier.get(k)
                if v is not None and not (isinstance(v, (int, float)) and not isinstance(v, bool)
                                          and 0.5 <= v <= 10):
                    errors.append(f"layout.tiers[{i}].{k} 超出 0.5-10，已清空")
                    tier[k] = None
            if tier.get("min_ar") is not None and tier.get("max_ar") is not None \
                    and tier["min_ar"] > tier["max_ar"]:
                errors.append(f"layout.tiers[{i}] min_ar > max_ar，已跳过")
                continue
            norm_tiers.append(tier)
        if norm_tiers:
            # 旧主题副本（v0.1.14 出厂）没有 portrait 档：补出厂 portrait，并把旧的
            # 开放低端档下界收到 portrait 上界，避免区间重叠（复审 P2-12）
            if not any(t.get("grid") == "single-col" for t in norm_tiers):
                portrait = next((copy.deepcopy(t) for t in BUILT_IN["layout"]["tiers"]
                                 if t.get("id") == "portrait"), None)
                if portrait is not None:
                    p_max = portrait.get("max_ar")
                    for t in norm_tiers:
                        if (t.get("min_ar") is None and t.get("max_ar") is not None
                                and p_max is not None and t["max_ar"] > p_max):
                            t["min_ar"] = p_max
                    norm_tiers.append(portrait)
            # 无下界的档（开放低端）排最前，其余按 min_ar 升序：判定顺序 = 顺序
            norm_tiers.sort(key=lambda t: (t.get("min_ar") is not None, t.get("min_ar") or 0))
            out["tiers"] = norm_tiers
        else:
            errors.append("layout.tiers 无有效档位，已回退默认档位")
    strip = raw.get("strip")
    if isinstance(strip, dict):
        trig = strip.get("trigger")
        if isinstance(trig, dict):
            out["strip"]["trigger"].update(
                {k: trig[k] for k in ("min_ar", "max_height_px")
                 if isinstance(trig.get(k), (int, float))
                 and not isinstance(trig.get(k), bool)})
        keep = strip.get("keep_modules")
        if isinstance(keep, list):
            known = ("header", "kpi", "secondary", "main", "ticker")
            valid: List[str] = []
            for x in keep:
                name = str(x).strip()
                if name in known:
                    if name not in valid:
                        valid.append(name)
                else:
                    errors.append(f"layout.strip.keep_modules 未知模块 {x!r}，已忽略")
            if valid:
                if "ticker" not in valid:
                    valid.append("ticker")      # §5.4：最后一行必须始终可见
                out["strip"]["keep_modules"] = valid
    short = raw.get("short")
    if isinstance(short, dict):
        for k in ("compact_max_height_px", "low_max_height_px"):
            v = short.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 200 <= v <= 4000:
                out["short"][k] = int(v)
    lw = raw.get("chart_label_min_width")
    if isinstance(lw, (int, float)) and not isinstance(lw, bool) and 100 <= lw <= 2000:
        out["chart_label_min_width"] = int(lw)
    return out


def theme_dirs() -> List[Path]:
    """查找目录（按优先级）：data/themes → 仓库 themes。"""
    return [_root() / "data" / "themes", _root() / "themes"]


def list_themes() -> List[Dict[str, str]]:
    """可用主题清单（去重，data/themes 优先）；内置默认永远在列。"""
    seen: Dict[str, str] = {}
    for d in theme_dirs():
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.json")):
            stem = p.stem
            if _NAME_RE.match(stem) and stem not in seen:
                seen[stem] = str(p)
    if DEFAULT_THEME_NAME not in seen:
        seen[DEFAULT_THEME_NAME] = "<内置>"
    return [{"name": k, "path": v} for k, v in seen.items()]


def _read_candidate(name: str) -> Optional[Tuple[Path, str]]:
    if not _NAME_RE.match(name or ""):
        return None
    for d in theme_dirs():
        p = d / f"{name}.json"
        if p.is_file():
            try:
                return p, p.read_text(encoding="utf-8")
            except OSError:
                continue
    return None


def load_theme(name: str = DEFAULT_THEME_NAME,
               *, audit: bool = True) -> Tuple[Dict[str, Any], str, List[str]]:
    """加载并校验主题包。

    返回 (归一后的主题 dict, 来源说明, 校验告警列表)。
    来源：data/themes/<name>（用户覆盖）/ themes/<name>（出厂）/ builtin（缺失或校验失败回退）。
    """
    errors: List[str] = []
    hit = _read_candidate(name or DEFAULT_THEME_NAME)
    if hit is not None:
        path, text = hit
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as e:
            errors.append(f"{path.name} 不是合法 JSON：{e}")
            raw = None
        if raw is not None:
            norm = _normalize(raw, errors)
            if norm is not None:
                src = "user" if path.parent.name == "themes" and path.parent.parent.name == "data" \
                    else "factory"
                return norm, src, errors
    else:
        errors.append(f"主题 {name!r} 不存在（查 data/themes 与 themes/）")
    if audit:
        detail = f"name={name!r} 回退内置 {DEFAULT_THEME_NAME}：{'；'.join(errors[:5])}"
        audit_log("bigscreen-theme-fallback", detail)
    out = copy.deepcopy(BUILT_IN)
    out.setdefault("label", "深海蓝金（出厂默认）")
    return out, "builtin", errors


def ensure_factory_theme() -> None:
    """首次启动把出厂主题落到 data/themes/（管理员可直接改副本生效）。

    data/themes/mp-dark.json 已存在则不动；写失败不影响服务（仓库出厂文件仍可加载）。
    """
    target = _root() / "data" / "themes" / f"{DEFAULT_THEME_NAME}.json"
    if target.exists():
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(BUILT_IN, ensure_ascii=False, indent=2)
        factory = _root() / "themes" / f"{DEFAULT_THEME_NAME}.json"
        if factory.is_file():
            try:
                candidate = factory.read_text(encoding="utf-8")
                json.loads(candidate)              # 出厂文件必须合法
                text = candidate
            except (OSError, ValueError):          # 坏 JSON（ValueError 系）不炸启动，落内置
                audit_log("bigscreen-theme-init",
                          "出厂主题文件损坏，已按内置默认落地 data/themes 副本")
        target.write_text(text, encoding="utf-8")
        audit_log("bigscreen-theme-init",
                  f"出厂主题已落地 {target.name}（{dt.datetime.now():%Y-%m-%d %H:%M}）")
    except OSError:
        pass
