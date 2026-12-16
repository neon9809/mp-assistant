"""多账号共用 AppID 配额风险检测（待办 ⑥）。"""
from mpan.appid_quota import duplicate_appid_accounts


def test_two_accounts_sharing_appid_are_flagged():
    accs = [
        {"name": "甲号", "appid": "wx111", "mock": False},
        {"name": "乙号", "appid": "wx111", "mock": False},
    ]
    assert duplicate_appid_accounts(accs) == {"wx111": ["甲号", "乙号"]}


def test_mock_and_empty_appid_are_ignored():
    accs = [
        {"name": "甲号", "appid": "", "mock": False},
        {"name": "乙号", "appid": "wx222", "mock": True},
        {"name": "丙号", "appid": "wx222", "mock": False},
        {"name": "丁号", "appid": None, "mock": False},
    ]
    assert duplicate_appid_accounts(accs) == {}     # 空位 mock、空 appid 不计


def test_distinct_appids_and_single_account_pass():
    accs = [
        {"name": "甲号", "appid": "wx1", "mock": False},
        {"name": "乙号", "appid": "wx2", "mock": False},
    ]
    assert duplicate_appid_accounts(accs) == {}
    assert duplicate_appid_accounts([{"name": "独号", "appid": "wx9", "mock": False}]) == {}
    assert duplicate_appid_accounts([]) == {}
    assert duplicate_appid_accounts(None) == {}
