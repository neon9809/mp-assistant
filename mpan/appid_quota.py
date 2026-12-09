"""多账号共用 AppID 的配额风险检测（待办 ⑥，v0.1.13）。

官方接口每日配额按 AppID 共享：多个账号配置同一个 AppID 时，同步互相挤占
配额（45009 风险）。系统状态页配额区块展示警示。
"""
from typing import Any, Dict, List


def duplicate_appid_accounts(accounts: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """找出共用同一 AppID 的真实账号：{appid: [账号名, ...]}（≥2 个才算）。

    mock 账号与空 AppID 不参与（mock 无真实配额）。accounts 为配置真源
    （conf["accounts"]，每项含 name/appid/mock）。
    """
    grouped: Dict[str, List[str]] = {}
    for acc in accounts or []:
        if not isinstance(acc, dict) or acc.get("mock"):
            continue
        appid = str(acc.get("appid") or "").strip()
        if not appid:
            continue
        grouped.setdefault(appid, []).append(str(acc.get("name") or "未命名"))
    return {appid: names for appid, names in grouped.items() if len(names) >= 2}
