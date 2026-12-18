"""一次性控量脚本：今日 ROI 不达标的 campaign / adset 预算降 20%。

规则：
- 排除"上层广告"：campaign 名称命中品牌/认知/曝光/TOFU 等关键词的整条跳过
  （该 campaign 及其下所有 adset 都不动）
- 达标线：RTG/Retargeting/Remarketing 类 2.5，其余 2.0（同 config.json）
- 降幅 20%，保留地板 80 美元：下调后低于 80 的，若当前 >=80 就降到 80，否则不动
- campaign 与 adset 分别按自身 daily_budget 各降 20%（有预算的才动）
- APPLY=0 只输出清单，APPLY=1 才真正写

输出：JSON（含每个实体的现状、今日数据、判定、动作）
"""

import json
import os
import time

import requests

TOKEN = os.environ["META_ACCESS_TOKEN"]
VER = "v21.0"
BASE = f"https://graph.facebook.com/{VER}"
def _apply_flag():
    if os.environ.get("APPLY") == "1":
        return True
    try:
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "throttle_mode.txt"), encoding="utf-8") as f:
            return f.read().strip().lower() in ("apply", "1", "true")
    except FileNotFoundError:
        return False


APPLY = _apply_flag()

ACCOUNTS = [
    ("QMDT", "750289240467952"),
    ("销售三部", "5600626876733411"),
    ("Jelenew+", "1614799860253372"),
]

DROP = 0.20
FLOOR = 80.0
RTG_TARGET = 2.5
NON_RTG_TARGET = 2.0

# 上层广告（品牌/认知/曝光层）关键词：命中则整条 campaign 跳过
UPPER_KEYWORDS = ["品牌", "认知", "曝光", "brand", "tofu", "awareness", "reach", "video view"]
RTG_KEYWORDS = ["rtg", "retargeting", "remarketing"]


def _req(path, params, method="GET"):
    params = dict(params)
    params["access_token"] = TOKEN
    url = path if path.startswith("http") else f"{BASE}/{path}"
    for attempt in range(4):
        r = requests.request(method, url, params=params, timeout=60)
        if r.status_code == 200:
            return r.json()
        if r.status_code in (17, 32, 613) or r.status_code == 429:
            time.sleep(5 * (attempt + 1))
            continue
        raise RuntimeError(f"{path} -> {r.status_code} {r.text[:400]}")
    raise RuntimeError(f"{path} retry exhausted")


def paginate(path, **params):
    data = _req(path, params)
    out = list(data.get("data", []))
    while True:
        nxt = (data.get("paging") or {}).get("next")
        if not nxt:
            break
        data = requests.get(nxt, timeout=60).json()
        out.extend(data.get("data", []))
    return out


def money(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def parse_insights(rows, key_field="campaign_id"):
    """{id: (spend, purchase_value, purchases)}"""
    res = {}
    for row in rows:
        key = row.get(key_field) or row.get("id")
        spend = money(row.get("spend"))
        pv = 0.0
        pn = 0.0
        for a in row.get("action_values") or []:
            if a.get("action_type") in ("omni_purchase", "purchase"):
                pv += money(a.get("value"))
        for a in row.get("actions") or []:
            if a.get("action_type") in ("omni_purchase", "purchase"):
                pn += money(a.get("value"))
        res[key] = (spend, pv, pn)
    return res


def budget_cents(ent):
    try:
        return int(float(ent.get("daily_budget") or 0))
    except (TypeError, ValueError):
        return 0


def is_upper(name):
    low = (name or "").lower()
    return any(k.lower() in low for k in UPPER_KEYWORDS)


def is_rtg(name):
    low = (name or "").lower()
    return any(k in low for k in RTG_KEYWORDS)


def plan_drop(current_budget, name):
    """返回 (新预算 or None, 原因)"""
    if not current_budget:
        return None, "无日预算（可能用系列预算/CBO）"
    cur = current_budget / 100.0
    tgt = round(cur * (1 - DROP), 2)
    if tgt < FLOOR:
        if cur >= FLOOR:
            tgt = FLOOR
        else:
            return None, f"当前${cur:.2f}已低于地板${FLOOR:.0f}，不再降"
    if round(tgt, 2) >= round(cur, 2):
        return None, "降幅无变化"
    return int(round(tgt * 100)), f"${cur:.2f} → ${tgt:.2f}（{(tgt/cur-1)*100:+.1f}%）"


def write_budget(entity_id, cents):
    r = requests.post(
        f"{BASE}/{entity_id}",
        data={"daily_budget": str(cents), "access_token": TOKEN},
        timeout=30,
    )
    if r.status_code != 200:
        return False, f"{r.status_code} {r.text[:300]}"
    return True, "ok"


def main():
    report = {"apply": APPLY, "accounts": []}

    for acc_name, act_id in ACCOUNTS:
        try:
            _run_account(report, acc_name, act_id)
        except Exception as exc:  # noqa: BLE001
            report["accounts"].append({"account": acc_name, "account_id": act_id, "error": f"{type(exc).__name__}: {exc}"})

    print(json.dumps(report, ensure_ascii=False, indent=1))


def _run_account(report, acc_name, act_id):
    if True:
        acc = _req(f"act_{act_id}", {"fields": "name,currency,timezone_name"})
        tz = acc.get("timezone_name")
        camps = paginate(
            f"act_{act_id}/campaigns",
            fields="id,name,status,effective_status,daily_budget,lifetime_budget,objective,updated_time",
            limit=300,
        )
        camp_ins = parse_insights(
            paginate(
                f"act_{act_id}/insights",
                level="campaign",
                date_preset="today",
                fields="campaign_id,campaign_name,spend,actions,action_values",
                limit=300,
            ),
            "campaign_id",
        )
        adsets = paginate(
            f"act_{act_id}/adsets",
            fields="id,name,campaign_id,status,effective_status,daily_budget,optimization_goal,updated_time",
            limit=500,
        )
        adset_ins = parse_insights(
            paginate(
                f"act_{act_id}/insights",
                level="adset",
                date_preset="today",
                fields="adset_id,adset_name,campaign_id,spend,actions,action_values",
                limit=500,
            ),
            "adset_id",
        )

        acc_ins = parse_insights(
            [dict(x, campaign_id="__acc__") for x in paginate(
                f"act_{act_id}/insights",
                date_preset="today",
                fields="spend,actions,action_values",
                limit=10,
            )],
            "campaign_id",
        ).get("__acc__", (0.0, 0.0, 0.0))

        camp_map = {c["id"]: c for c in camps}
        rows = []

        def judge_and_act(kind, ent, ins, parent_name=None):
            name = ent.get("name") or ""
            spend, pv, pn = ins.get(ent["id"], (0.0, 0.0, 0.0))
            roas = (pv / spend) if spend > 0 else None
            target = RTG_TARGET if is_rtg(name) or is_rtg(parent_name or "") else NON_RTG_TARGET
            under = (roas is None and spend > 0) or (roas is not None and roas < target)
            row = {
                "kind": kind,
                "id": ent["id"],
                "name": name,
                "campaign_name": parent_name,
                "status": ent.get("effective_status"),
                "updated_time": ent.get("updated_time"),
                "spend": round(spend, 2),
                "purchase_value": round(pv, 2),
                "purchases": round(pn, 2),
                "roas": round(roas, 3) if roas is not None else None,
                "target": target,
                "under": under,
                "budget_before": (budget_cents(ent) / 100.0) if budget_cents(ent) else None,
            }
            if is_upper(name):
                row.update(action="SKIP", reason="上层广告（品牌/认知）")
                return row
            if ent.get("effective_status") != "ACTIVE":
                row.update(action="SKIP", reason=f"非投放中（{ent.get('effective_status')}）")
                return row
            if not under:
                row.update(action="SKIP", reason="ROI 达标或无花费")
                return row
            new_cents, why = plan_drop(budget_cents(ent), name)
            if new_cents is None:
                row.update(action="SKIP", reason=why)
                return row
            if APPLY:
                ok, msg = write_budget(ent["id"], new_cents)
                row.update(
                    action="DROPPED" if ok else "FAILED",
                    reason=why,
                    budget_after=new_cents / 100.0,
                    api=msg,
                )
            else:
                row.update(action="DRY_DROP", reason=why, budget_after=new_cents / 100.0)
            return row

        for c in camps:
            if is_upper(c.get("name")):
                rows.append(
                    {
                        "kind": "campaign",
                        "id": c["id"],
                        "name": c.get("name"),
                        "status": c.get("effective_status"),
                        "budget_before": (budget_cents(c) / 100.0) if budget_cents(c) else None,
                        "action": "SKIP",
                        "reason": "上层广告（品牌/认知）—— 整条跳过",
                    }
                )
                continue
            rows.append(judge_and_act("campaign", c, camp_ins))

        for a in adsets:
            parent = camp_map.get(a.get("campaign_id"), {})
            if is_upper(parent.get("name")) or is_upper(a.get("name")):
                continue
            rows.append(
                judge_and_act("adset", a, adset_ins, parent.get("name"))
            )

        report["accounts"].append(
            {
                "account": acc_name,
                "account_id": act_id,
                "timezone": tz,
                "campaigns_total": len(camps),
                "account_spend_today": round(acc_ins[0], 2),
                "account_purchase_value_today": round(acc_ins[1], 2),
                "adsets_total": len(adsets),
                "rows": rows,
            }
        )



if __name__ == "__main__":
    main()
