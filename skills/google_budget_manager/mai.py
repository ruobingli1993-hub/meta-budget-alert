"""MAI 分流与 change log 对照。

两类 campaign 都进调价审批表，但处理不同：
- 自有（未带 mai 标签）：走人工审批（审批状态=待审批），用户点同意/拒绝；
- MAI（标签含 mai / mai-*）：MAI 用 API 自己调预算，我们只出建议做对照，
  审批状态=仅核对，不需要用户点同意。

对照数据源：Google Ads `change_event`（只读），取近 N 小时 `CAMPAIGN_BUDGET`
变更里 client_type=GOOGLE_ADS_API、操作人邮箱属于 MAI 的事件，按
old_resource/new_resource 的 amount_micros 算实际调幅，与本方建议比方向与幅度。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

TOLERANCE_PP = 5.0  # 同向时幅度差在此区间内视为「符合」

INCREASE_ACTIONS = {"INCREASE_10", "INCREASE_15", "INCREASE_20", "INCREASE_25"}
DECREASE_ACTIONS = {"DECREASE_10", "DECREASE_15", "DECREASE_20", "DECREASE_25"}


def mai_label_keywords(config: dict[str, Any]) -> list[str]:
    return [str(x).lower() for x in config.get("mai", {}).get("label_keywords", ["mai"])]


def is_mai(labels: tuple[str, ...] | list[str], config: dict[str, Any]) -> bool:
    kws = mai_label_keywords(config)
    return any(kw in str(x).lower() for x in (labels or ()) for kw in kws)


def _micros(text: str) -> float | None:
    """从 change_event 的 resource 文本里抽 amount_micros。"""
    for line in str(text or "").splitlines():
        if "amount_micros" in line:
            try:
                return float(line.split(":", 1)[1].strip()) / 1_000_000
            except (IndexError, ValueError):
                return None
    return None


def fetch_budget_changes(
    client,
    customer_ids: list[str],
    hours: int = 24,
    mai_emails: tuple[str, ...] = ("@mai.co",),
) -> dict[str, list[dict[str, Any]]]:
    """返回 {campaign_budget 资源名: [变更事件]}，只含 MAI 的 API 调价事件。"""
    svc = client.get_service("GoogleAdsService")
    until = datetime.utcnow()
    since = until - timedelta(hours=hours)
    out: dict[str, list[dict[str, Any]]] = {}

    for cid in customer_ids:
        # budget 资源 → campaign 映射（共享预算可能挂多个 campaign）
        budget_to_campaigns: dict[str, list[str]] = {}
        try:
            for b in svc.search_stream(
                customer_id=cid,
                query="SELECT campaign.id, campaign.name, campaign.campaign_budget FROM campaign WHERE campaign.status = 'ENABLED'",
            ):
                for r in b.results:
                    budget_to_campaigns.setdefault(r.campaign.campaign_budget, []).append(r.campaign.id)
        except Exception:
            pass

        query = f"""
            SELECT change_event.change_date_time, change_event.change_resource_name,
              change_event.client_type, change_event.user_email,
              change_event.old_resource, change_event.new_resource
            FROM change_event
            WHERE change_event.change_date_time BETWEEN '{since:%Y-%m-%d}' AND '{until:%Y-%m-%d}'
              AND change_event.change_resource_type = 'CAMPAIGN_BUDGET'
            LIMIT 10000
        """
        try:
            stream = svc.search_stream(customer_id=cid, query=query)
            for batch in stream:
                for row in batch.results:
                    ev = row.change_event
                    email = str(ev.user_email or "")
                    if ev.client_type.name != "GOOGLE_ADS_API":
                        continue
                    if mai_emails and not any(email.lower().endswith(k) for k in mai_emails):
                        continue
                    old = _micros(ev.old_resource)
                    new = _micros(ev.new_resource)
                    if not old or new is None:
                        continue
                    pct = (new - old) / old * 100
                    res = ev.change_resource_name
                    out.setdefault(res, []).append(
                        {
                            "account_id": cid,
                            "budget_resource": res,
                            "campaign_ids": budget_to_campaigns.get(res, []),
                            "ts": str(ev.change_date_time),
                            "old": old,
                            "new": new,
                            "pct": round(pct, 1),
                            "user_email": email,
                        }
                    )
        except Exception as e:  # 无 change_event 权限/时间窗超限时不阻断扫描
            print(f"Warning: MAI change_event 读取失败 {cid}: {str(e)[:160]}")
    return out


def _direction(pct: float) -> str:
    if pct > 0.5:
        return "INCREASE"
    if pct < -0.5:
        return "DECREASE"
    return "NO_CHANGE"


def compare(recommendation, changes_by_budget: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """把一条建议与 MAI 实际调价事件对照，返回 {verdict, pct, detail}。"""
    action = getattr(recommendation, "proposed_action", "") or ""
    budget_res = getattr(recommendation, "budget_resource", "") or ""
    events = changes_by_budget.get(budget_res, [])
    our_pct = float(getattr(recommendation, "adjustment_percentage", "0") or 0)
    our_dir = "INCREASE" if action in INCREASE_ACTIONS else ("DECREASE" if action in DECREASE_ACTIONS else "NO_CHANGE")

    if not events:
        verdict = "MAI未调" if our_dir != "NO_CHANGE" else "双方均未调"
        return {"verdict": verdict, "mai_pct": None, "detail": "近 24h 无 MAI API 预算变更" if our_dir != "NO_CHANGE" else "一致"}

    # 同一预算可能多次变更：取最近一次，并汇总当天累计幅度
    events_sorted = sorted(events, key=lambda e: e["ts"])
    last = events_sorted[-1]
    mai_pct = last["pct"]
    mai_dir = _direction(mai_pct)
    times = ", ".join(e["ts"][11:16] for e in events_sorted[-3:])
    detail = f"MAI 近24h {len(events_sorted)} 次：${last['old']:.0f}→${last['new']:.0f}（{mai_pct:+.1f}%，{times}）"

    if our_dir == "NO_CHANGE":
        return {"verdict": "我方建议不动，MAI已调", "mai_pct": mai_pct, "detail": detail}
    if mai_dir != our_dir:
        return {"verdict": "方向相反", "mai_pct": mai_pct, "detail": detail}
    if abs(mai_pct - our_pct) <= TOLERANCE_PP:
        return {"verdict": "符合", "mai_pct": mai_pct, "detail": detail}
    return {"verdict": "同向幅度偏差", "mai_pct": mai_pct, "detail": detail}
