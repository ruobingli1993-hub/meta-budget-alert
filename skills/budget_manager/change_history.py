"""从飞书读取真实发生过的调价历史，供冷却规则使用。

两个事实源，合并后去重：
1. 「调价审批」表里 审批状态=已执行 的记录（我们自己走过审批执行的那次调价）；
2. 「预算变更流水」表（Meta Ad Account Activities 落库的真实变更事件：人在广告后台手调的、
   代理/自动化系统调的、我们 agent 执行器调的，全都在里面）。

GitHub Actions 每次都是干净容器，本地 logs/budget_changes.jsonl 无法持久化，所以只能读飞书。

手调的特点是一场调整会连着改好几次（比如先砍 50%，几十分钟后又加回 13%），逐条计数会把
「今日次数」瞬间撑爆。所以流水事件先按「同一实体 + 相邻事件间隔 ≤ 30 分钟」合并成一个调整批次：
次数按批次算，幅度按该批次净变化（最后新预算 vs 最初旧预算）算。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

BASE_DEFAULT = "TivqbYjK9a2DRbsfVs7cdlo9nJg"
TABLE_DEFAULT = "tblfNw0JE6uL4D1d"
ACTIVITY_TABLE_DEFAULT = "tbla4phD8esSQeXC"
CST = timezone(timedelta(hours=8))
BATCH_GAP_MIN = 30
BUDGET_LEVELS = ("Campaign", "AdSet")


def _tenant_token() -> str:
    app_id = os.environ["FEISHU_APP_ID"]
    app_secret = os.environ["FEISHU_APP_SECRET"]
    r = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["tenant_access_token"]


def _cell_text(v: Any) -> str:
    if isinstance(v, list):
        return "".join(
            str(x.get("text") or x.get("name") or "") if isinstance(x, dict) else str(x)
            for x in v
        ).strip()
    if isinstance(v, dict):
        return str(v.get("text") or v.get("name") or "").strip()
    return str(v or "").strip()


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)):
        return float(v)
    s = _cell_text(v).replace(",", "").replace("%", "").strip()
    try:
        return float(s) if s else None
    except ValueError:
        return None


def _read_records(base: str, table: str, token: str) -> list[dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base}/tables/{table}/records"
    items: list[dict[str, Any]] = []
    page_token = ""
    while True:
        params: dict[str, Any] = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        try:
            d = requests.get(url, headers=headers, params=params, timeout=20).json()
        except Exception as e:
            print(f"Warning: 历史读取中断({table}): {e}")
            break
        if not d.get("ok", d.get("code") == 0):
            print(f"Warning: 历史读取失败({table}): {str(d)[:200]}")
            break
        data = d.get("data", {}) or {}
        items.extend(data.get("items", []) or [])
        page_token = data.get("page_token", "") or ""
        if not data.get("has_more"):
            break
    return items


def _mk(entity_id: str, day: str, pct: float, name: str, source: str, ts: int | None = None) -> dict[str, Any]:
    return {
        "entity_id": entity_id,
        "date": day,
        "adjustment_pct": round(pct, 4),
        "action": f"{'INCREASE' if pct > 0 else 'DECREASE'}_{abs(round(pct * 100))}",
        "entity_name": name,
        "source": source,          # approval / manual / agent / system
        "_ts": ts or 0,
    }


def _load_approval(token: str, keep_days: int) -> list[dict[str, Any]]:
    base = os.environ.get("FEISHU_BASE_TOKEN", BASE_DEFAULT)
    table = os.environ.get("FEISHU_TABLE_ID", TABLE_DEFAULT)
    cutoff = (datetime.now(CST) - timedelta(days=keep_days)).timestamp() * 1000
    out: list[dict[str, Any]] = []
    for it in _read_records(base, table, token):
        f = it.get("fields", {}) or {}
        if _cell_text(f.get("审批状态")) != "已执行":
            continue
        ts = f.get("执行时间")
        if not isinstance(ts, (int, float)) or ts < cutoff:
            continue
        entity_id = _cell_text(f.get("Meta对象ID"))
        if not entity_id:
            continue
        pct_raw = _num(f.get("调整幅度%"))
        if pct_raw is None or pct_raw == 0:
            continue
        pct = pct_raw / 100.0  # 表里存 20 表示 +20%
        day = datetime.fromtimestamp(ts / 1000, CST).date().isoformat()
        out.append(_mk(entity_id, day, pct, _cell_text(f.get("实体名称")), "approval", int(ts)))
    return out


def _load_activity_batches(token: str, keep_days: int) -> list[dict[str, Any]]:
    """流水表事件 → 调整批次（同实体、间隔≤30分钟合并）"""
    base = os.environ.get("FEISHU_BASE_TOKEN", BASE_DEFAULT)
    table = os.environ.get("FEISHU_ACTIVITY_TABLE_ID", ACTIVITY_TABLE_DEFAULT)
    cutoff = (datetime.now(CST) - timedelta(days=keep_days)).timestamp() * 1000

    events: list[dict[str, Any]] = []
    for it in _read_records(base, table, token):
        f = it.get("fields", {}) or {}
        if _cell_text(f.get("层级")) not in BUDGET_LEVELS:
            continue          # 账户级 spend limit 变化不影响单个 campaign 的预算判断
        ts = f.get("时间")
        if not isinstance(ts, (int, float)) or ts < cutoff:
            continue
        entity_id = _cell_text(f.get("实体ID"))
        old, new = _num(f.get("旧预算USD")), _num(f.get("新预算USD"))
        if not entity_id or not old or new is None:
            continue
        events.append({
            "entity_id": entity_id,
            "ts": int(ts),
            "old": old,
            "new": new,
            "name": _cell_text(f.get("实体名称")),
            "source": _cell_text(f.get("来源")) or "系统",
        })

    events.sort(key=lambda e: (e["entity_id"], e["ts"]))
    batches: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for e in events:
        if cur is None or e["entity_id"] != cur["entity_id"] or (e["ts"] - cur["last_ts"]) > BATCH_GAP_MIN * 60000:
            if cur:
                batches.append(cur)
            cur = {"entity_id": e["entity_id"], "start_ts": e["ts"], "last_ts": e["ts"],
                   "first_old": e["old"], "last_new": e["new"], "name": e["name"], "sources": {e["source"]}}
        else:
            cur["last_ts"] = e["ts"]
            cur["last_new"] = e["new"]
            cur["sources"].add(e["source"])
    if cur:
        batches.append(cur)

    out: list[dict[str, Any]] = []
    for b in batches:
        if not b["first_old"]:
            continue
        pct = (b["last_new"] - b["first_old"]) / b["first_old"]
        if abs(pct) < 0.005:          # 净变化不到 0.5%，视作来回试探，不计入幅度
            continue
        src = ",".join(sorted(b["sources"]))
        day = datetime.fromtimestamp(b["start_ts"] / 1000, CST).date().isoformat()
        out.append(_mk(b["entity_id"], day, pct, b["name"], src, b["start_ts"]))
    return out


def load_executed_history(keep_days: int = 10) -> list[dict[str, Any]]:
    """近 N 天真实发生的调价，转成 rules.check_cooldown_limits 需要的格式"""
    try:
        token = _tenant_token()
    except Exception as e:
        print(f"Warning: 冷却历史读取跳过（取token失败）: {e}")
        return []

    approval = _load_approval(token, keep_days)
    activities = _load_activity_batches(token, keep_days)

    # 去重：审批表已执行的那次变更，流水里通常也会留下同一条事件（同实体、同日、同向、幅度差≤3pp）
    kept = []
    for a in approval:
        dup = any(
            x["entity_id"] == a["entity_id"]
            and x["date"] == a["date"]
            and (x["adjustment_pct"] > 0) == (a["adjustment_pct"] > 0)
            and abs(abs(x["adjustment_pct"]) - abs(a["adjustment_pct"])) <= 0.03
            for x in activities
        )
        if not dup:
            kept.append(a)

    merged = kept + activities
    merged.sort(key=lambda r: (r["date"], r["_ts"]))
    # 保留 _ts：rules 侧要按广告账户时区重新换算自然日（美国账户的一天不等于北京的一天）
    if merged:
        by_src: dict[str, int] = {}
        for r in merged:
            by_src[r["source"]] = by_src.get(r["source"], 0) + 1
        print(f"INFO: 冷却历史 {len(merged)} 条（审批 {len(kept)} / 流水 {len(activities)}，来源分布 {by_src}）")
    return merged
