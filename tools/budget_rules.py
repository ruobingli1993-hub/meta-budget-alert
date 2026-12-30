"""预算口径唯一读取入口。

所有模块（扫描写建议、执行门禁、播报）都从这里拿「预算规则设置」表的值，
不允许再在别处写死阈值；表读不到时回落 skills/budget_manager/config.json，
并通过 source 字段标明来源，调用方据此决定 fail-open 还是 fail-closed。
"""
from __future__ import annotations

import json
import pathlib
import requests

RULES_TABLE_NAME = "预算规则设置"

_CACHE: dict = {}


def cell_text(v) -> str:
    """把飞书单元格值统一成字符串"""
    if isinstance(v, list):
        parts = []
        for x in v:
            if isinstance(x, dict):
                parts.append(str(x.get("text") or x.get("name") or ""))
            else:
                parts.append(str(x))
        return "".join(parts).strip()
    if isinstance(v, dict):
        return str(v.get("text") or v.get("name") or "").strip()
    return str(v or "").strip()


def tenant_headers() -> dict:
    """用环境里的 FEISHU_APP_ID/SECRET 换 tenant_access_token，返回请求头"""
    import os

    app_id = os.environ["FEISHU_APP_ID"]
    app_secret = os.environ["FEISHU_APP_SECRET"]
    resp = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10,
    )
    return {"Authorization": f"Bearer {resp.json()['tenant_access_token']}",
            "Content-Type": "application/json"}


def _num(v, percent_hint: bool = False) -> float | None:
    """'±30%' -> 0.30；'2500' -> 2500.0；解析不了返回 None"""
    s = cell_text(v)
    if not s:
        return None
    try:
        if "%" in s or percent_hint:
            return float(s.replace("±", "").replace("%", "").strip()) / 100
        return float(s.replace("±", "").replace("$", "").replace(",", "").strip())
    except ValueError:
        return None


def _config_defaults() -> dict:
    rules = {
        "target_roas_rtg": 2.5,
        "target_roas_non_rtg": 2.0,
        "budget_cap_usd": 2500.0,
        "max_change_pct": 0.30,
        "min_budget_floor": 80.0,
        "rtg_budget_ratio_cap": 0.30,
        "min_3d_spend": 240.0,
        "performance_account_type": "performance",
        "source": "default",
    }
    try:
        cfg_path = pathlib.Path(__file__).resolve().parents[1] / "skills" / "budget_manager" / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception as e:  # pragma: no cover - 配置缺失时退回默认
        print(f"Warning: 读 config.json 失败: {e}")
        return rules

    rules["target_roas_rtg"] = float(cfg.get("target_roas_rtg", rules["target_roas_rtg"]))
    rules["target_roas_non_rtg"] = float(cfg.get("target_roas_non_rtg", rules["target_roas_non_rtg"]))
    rules["budget_cap_usd"] = float(cfg.get("budget_cap_usd", rules["budget_cap_usd"]))
    rules["min_budget_floor"] = float(cfg.get("budget_floor_usd", rules["min_budget_floor"]))
    rules["rtg_budget_ratio_cap"] = float(cfg.get("max_rtg_budget_ratio", rules["rtg_budget_ratio_cap"]))
    rules["performance_account_type"] = cfg.get("performance_account_type", rules["performance_account_type"])
    # config 里的 max_daily_change_pct 未设时保持 0.30（与规则表「±30%」一致）
    rules["max_change_pct"] = float(cfg.get("max_daily_change_pct", rules["max_change_pct"]))
    rules["source"] = "config"
    return rules


# 规则名称 -> (字段, 是否百分比)
_FIELD_MAP = {
    "老客ROI目标": ("target_roas_rtg", False),
    "新客ROI目标": ("target_roas_non_rtg", False),
    "总预算上限": ("budget_cap_usd", False),
    "最低日预算地板": ("min_budget_floor", False),
    "24h内最高调整幅度": ("max_change_pct", True),
    "老客预算占比上限": ("rtg_budget_ratio_cap", True),
    "3天最低花费门槛": ("min_3d_spend", False),
}


def load_budget_rules(base_token: str, headers: dict | None = None, force: bool = False) -> dict:
    """读「预算规则设置」表并返回口径；headers 缺失时按 tenant token 现取。"""
    if _CACHE and not force:
        return _CACHE

    rules = _config_defaults()

    if headers is None:
        try:
            headers = tenant_headers()
        except Exception as e:
            print(f"Warning: 生成飞书鉴权头失败（回落 config）: {e}")
            _CACHE.update(rules)
            return rules

    try:
        tables = requests.get(
            f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables",
            headers=headers, timeout=10,
        ).json()
        rules_table_id = next(
            (t["table_id"] for t in tables["data"]["items"] if t["name"] == RULES_TABLE_NAME), None
        )
        if not rules_table_id:
            print(f"Warning: 「{RULES_TABLE_NAME}」表不存在，口径回落 config")
        else:
            items = requests.get(
                f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables/"
                f"{rules_table_id}/records?page_size=50",
                headers=headers, timeout=10,
            ).json()["data"]["items"]
            got = {}
            for item in items:
                name = cell_text(item["fields"].get("规则名称", ""))
                if name in _FIELD_MAP:
                    field, is_pct = _FIELD_MAP[name]
                    val = _num(item["fields"].get("当前值", ""), percent_hint=is_pct)
                    if val is not None:
                        got[field] = val
            if got:
                rules.update(got)
                rules["source"] = "规则表"
            else:
                print("Warning: 「预算规则设置」表无匹配规则名，口径回落 config")
    except Exception as e:
        print(f"Warning: 读「{RULES_TABLE_NAME}」失败（回落 config）: {e}")

    print(
        f"口径来源 {rules['source']}: 老客 {rules['target_roas_rtg']:.2f} / "
        f"新客 {rules['target_roas_non_rtg']:.2f} / cap ${rules['budget_cap_usd']:.0f} / "
        f"单次幅度 {rules['max_change_pct']:.0%}"
    )
    _CACHE.update(rules)
    return rules
