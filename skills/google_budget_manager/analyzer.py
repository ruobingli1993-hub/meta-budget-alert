"""Google 影子扫描分析器：只读拉数 → 规则判定 → MAI 对照 → 建议对象。

改动要点（2026-12-31）：
- 窗口扩到 当天 / 3 天 / 7 天 / 14 天，门槛用「延迟系数看板」的回归系数动态折算；
- 两遍计算：先收齐 campaign 指标算全账户当天 ROI 模式，再逐条出决策（模式只影响幅度）；
- 按标签把 campaign 分成「MAI」与「自有」，MAI 的建议随后与 change_event 实际上调做对照。
- 全程只读，不调用任何 Google Ads 写操作。
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from google_daily_report import (
    GOOGLE_ACCOUNT_NAMES,
    GOOGLE_ADS_CUSTOMER_IDS,
    SPEND_ONLY_ACCOUNTS,
    build_google_config,
    classify_campaign,
    la_today,
    micros_to_dollars,
    to_decimal,
)

from . import mai as mai_mod
from . import regression, rules
from .models import CampaignMetrics, GoogleRecommendation, WindowMetrics


def _sum_windows(parts: list[WindowMetrics]) -> WindowMetrics:
    spend = sum((p.spend for p in parts), Decimal("0"))
    conv = sum((p.conversions for p in parts), Decimal("0"))
    value = sum((p.conversion_value for p in parts), Decimal("0"))
    return WindowMetrics(spend=spend, conversions=conv, conversion_value=value)


def _aggregate_account(client, customer_id: str, today: date, start: date) -> dict[str, dict[str, Any]]:
    """拉账户近 14 天+当天日级明细，按 campaign 聚合。"""
    ga_service = client.get_service("GoogleAdsService")
    query = f"""
        SELECT
          campaign.id,
          campaign.name,
          campaign.advertising_channel_type,
          campaign_budget.resource_name,
          campaign_budget.amount_micros,
          campaign.bidding_strategy_type,
          segments.date,
          metrics.cost_micros,
          metrics.conversions,
          metrics.conversions_value,
          metrics.clicks
        FROM campaign
        WHERE segments.date BETWEEN '{start.isoformat()}' AND '{today.isoformat()}'
        ORDER BY campaign.id, segments.date
    """
    agg: dict[str, dict[str, Any]] = {}
    stream = ga_service.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            cid = str(row.campaign.id)
            day = str(row.segments.date)
            spend = micros_to_dollars(row.metrics.cost_micros)
            conv = to_decimal(row.metrics.conversions)
            value = to_decimal(row.metrics.conversions_value)
            entry = agg.setdefault(
                cid,
                {
                    "name": row.campaign.name,
                    "channel": str(row.campaign.advertising_channel_type.name),
                    "budget_res": row.campaign_budget.resource_name,
                    "budget_micros": row.campaign_budget.amount_micros,
                    "bidding": str(row.campaign.bidding_strategy_type.name),
                    "days": {},
                },
            )
            entry["days"][day] = WindowMetrics(
                spend=spend, conversions=conv, conversion_value=value, clicks=to_decimal(row.metrics.clicks)
            )
    return agg


def _atc_by_campaign(client, customer_id: str, today: date, start: date, action_ids: tuple[str, ...]) -> dict:
    """按 campaign×日期 取 GA4 加购次数（segments.conversion_action 不能与 clicks 同查）。"""
    if not action_ids:
        return {}
    ga_service = client.get_service("GoogleAdsService")
    in_list = ",".join(f"'customers/{customer_id}/conversionActions/{a}'" for a in action_ids)
    query = f"""
        SELECT campaign.id, segments.date, segments.conversion_action, metrics.conversions
        FROM campaign
        WHERE segments.date BETWEEN '{start.isoformat()}' AND '{today.isoformat()}'
          AND segments.conversion_action IN ({in_list})
    """
    out: dict = {}
    try:
        for batch in ga_service.search_stream(customer_id=customer_id, query=query):
            for row in batch.results:
                key = (str(row.campaign.id), str(row.segments.date))
                out[key] = out.get(key, Decimal("0")) + to_decimal(row.metrics.conversions)
    except Exception as e:
        print(f"Warning: 加购取数失败（{customer_id}，不影响判定）: {str(e)[:120]}")
    return out


def _atc_block_rates(daily: dict, today: date, min_events: int = 5) -> tuple:
    """daily: {date_str: (atc, clicks)}。用最近有加购数据的 3 天 vs 之前 3 天比加购率。"""
    dates = [(today - timedelta(days=i)).isoformat() for i in range(1, 8)]
    latest = next((d for d in dates if daily.get(d, (Decimal("0"), Decimal("0")))[0] > 0), None)
    if latest is None:
        return None, None
    idx = dates.index(latest)
    recent = dates[idx: idx + 3]
    prior = dates[idx + 3: idx + 6]
    ra = sum((daily.get(d, (Decimal("0"), Decimal("0")))[0] for d in recent), Decimal("0"))
    rc = sum((daily.get(d, (Decimal("0"), Decimal("0")))[1] for d in recent), Decimal("0"))
    pa = sum((daily.get(d, (Decimal("0"), Decimal("0")))[0] for d in prior), Decimal("0"))
    pc = sum((daily.get(d, (Decimal("0"), Decimal("0")))[1] for d in prior), Decimal("0"))
    if ra < min_events or pa < min_events or rc <= 0 or pc <= 0:
        return None, None
    return ra / rc, pa / pc


def _campaign_atc(entry: dict, atc_map: dict, cid: str, today: date) -> tuple:
    daily = {}
    for d in (today - timedelta(days=i) for i in range(1, 8)):
        ds = d.isoformat()
        daily[ds] = (atc_map.get((cid, ds), Decimal("0")), entry["days"].get(ds, WindowMetrics()).clicks)
    return _atc_block_rates(daily, today)


def _account_atc(agg: dict, atc_map: dict, today: date) -> tuple:
    daily = {}
    for d in (today - timedelta(days=i) for i in range(1, 8)):
        ds = d.isoformat()
        atc = sum((atc_map.get((cid, ds), Decimal("0")) for cid in agg), Decimal("0"))
        clicks = sum((agg[cid]["days"].get(ds, WindowMetrics()).clicks for cid in agg), Decimal("0"))
        daily[ds] = (atc, clicks)
    return _atc_block_rates(daily, today, min_events=10)


def _campaign_labels(client, customer_id: str) -> dict[str, list[str]]:
    """返回 campaign_id -> [label 名称]（读 Google Ads 后台真实标签，不按名称猜）。"""
    ga_service = client.get_service("GoogleAdsService")
    label_name: dict[str, str] = {}
    try:
        for batch in ga_service.search_stream(customer_id=customer_id, query="SELECT label.id, label.name FROM label"):
            for row in batch.results:
                label_name[str(row.label.id)] = row.label.name
    except Exception:
        pass
    camp_labels: dict[str, list[str]] = {}
    try:
        for batch in ga_service.search_stream(
            customer_id=customer_id,
            query="SELECT campaign_label.campaign, campaign_label.label FROM campaign_label",
        ):
            for row in batch.results:
                cid = row.campaign_label.campaign.split("/")[-1]
                lid = row.campaign_label.label.split("/")[-1]
                camp_labels.setdefault(cid, []).append(label_name.get(lid, lid))
    except Exception:
        pass
    return camp_labels


def account_mode(metrics_list: list[CampaignMetrics], config: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """全账户当天 ROI 模式（只看当天，花的少时退回 normal）。"""
    spend = sum((m.today.spend for m in metrics_list if m.within_scope), Decimal("0"))
    value = sum((m.today.conversion_value for m in metrics_list if m.within_scope), Decimal("0"))
    weighted = sum(
        (m.today.spend * m.target_roas for m in metrics_list if m.within_scope and m.target_roas),
        Decimal("0"),
    )
    cfg = config.get("today_dominant", {})
    min_spend = Decimal(str(cfg.get("account_mode_min_today_spend", 50)))
    target = (weighted / spend) if spend > 0 else None
    roas = (value / spend) if spend > 0 else None
    ratio = (roas / target) if (roas is not None and target) else None
    if spend < min_spend or ratio is None:
        return "normal", {"spend": float(spend), "roas": None if roas is None else float(roas), "target": None, "ratio": None}
    info = {"spend": float(spend), "roas": float(roas), "target": float(target), "ratio": float(ratio)}
    if ratio >= Decimal(str(cfg.get("aggressive_above_pct", 1.2))):
        return "aggressive", info
    if ratio < Decimal(str(cfg.get("conservative_below_pct", 0.8))):
        return "conservative", info
    return "normal", info


def _recommend_from_metrics(
    metrics: CampaignMetrics, decision: dict[str, Any], account_id: str
) -> GoogleRecommendation:
    def _money(d: Decimal | None) -> str:
        return "N/A" if d is None else f"{d:.2f}"

    def _roas_txt(r: Decimal | None) -> str | None:
        return None if r is None else f"{r:.2f}"

    return GoogleRecommendation(
        account_id=account_id,
        account_name=metrics.account_name,
        campaign_id=metrics.campaign_id,
        campaign_name=metrics.campaign_name,
        channel_type=metrics.channel_type,
        is_brand=metrics.is_brand,
        within_scope=metrics.within_scope,
        bidding_strategy_type=metrics.bidding_strategy_type,
        current_budget=_money(metrics.current_budget),
        budget_resource=metrics.budget_resource,
        proposed_action=decision["action"],
        proposed_new_budget=(
            None if decision["proposed_new_budget"] is None else f"{decision['proposed_new_budget']:.2f}"
        ),
        adjustment_percentage=decision["adjustment_percentage"],
        target_roas_current=(None if metrics.target_roas is None else f"{metrics.target_roas:.2f}"),
        proposed_target_roas=decision["proposed_target_roas"],
        adjust_target_roas=decision["adjust_target_roas"],
        cooldown_status=decision["cooldown_status"],
        reason=decision["reason"],
        matched_rule=decision["matched_rule"],
        today_spend=f"{metrics.today.spend:.2f}",
        today_purchase=f"{metrics.today.conversions:.0f}",
        today_purchase_value=f"{metrics.today.conversion_value:.2f}",
        today_roas=_roas_txt(metrics.today.roas),
        last_3d_spend=f"{metrics.d3.spend:.2f}",
        last_3d_purchase=f"{metrics.d3.conversions:.0f}",
        last_3d_purchase_value=f"{metrics.d3.conversion_value:.2f}",
        last_3d_roas=_roas_txt(metrics.d3.roas),
        last_7d_spend=f"{metrics.d7.spend:.2f}",
        last_7d_purchase=f"{metrics.d7.conversions:.0f}",
        last_7d_purchase_value=f"{metrics.d7.conversion_value:.2f}",
        last_7d_roas=_roas_txt(metrics.d7.roas),
        last_14d_spend=f"{metrics.d14.spend:.2f}",
        last_14d_purchase=f"{metrics.d14.conversions:.0f}",
        last_14d_purchase_value=f"{metrics.d14.conversion_value:.2f}",
        last_14d_roas=_roas_txt(metrics.d14.roas),
        management="MAI" if metrics.is_mai else "自有",
    )


def run_google_shadow(config: dict[str, Any] | None = None, refresh_factors: bool = True) -> list[GoogleRecommendation]:
    """跑一轮 Google 影子扫描，返回建议列表（不写账户、不写审批表）。"""
    cfg = config or rules.load_config()
    from google.ads.googleads.client import GoogleAdsClient

    if refresh_factors:
        try:
            regression.refresh_cache(lookback_days=int(cfg.get("regression", {}).get("lookback_days", 7)))
        except Exception as e:
            print(f"Warning: 延迟系数刷新失败，用缓存/静态回退: {str(e)[:160]}")
    factor_payload = regression.load_factors()
    factors = rules.dynamic_window_factors(cfg, factor_payload)
    print(f"回归系数（{factor_payload.get('source')}, {factor_payload.get('age_days')}d）: "
          + ", ".join(f"{k}={v:.3f}" for k, v in factors.items()))

    client = GoogleAdsClient.load_from_dict(build_google_config())

    today = la_today()
    yesterday = today - timedelta(days=1)
    d3_days = {(today - timedelta(days=i)).isoformat() for i in (1, 2, 3)}
    start = today - timedelta(days=14)

    collected: list[CampaignMetrics] = []
    for account_id in GOOGLE_ADS_CUSTOMER_IDS:
        if account_id in SPEND_ONLY_ACCOUNTS:
            continue  # 养户只报花费，不参与判断与调价
        account_name = GOOGLE_ACCOUNT_NAMES.get(account_id, account_id)
        agg = _aggregate_account(client, account_id, today, start)
        labels_map = _campaign_labels(client, account_id)
        atc_ids = tuple(str(x) for x in cfg.get("atc_action_ids", []))
        atc_map = _atc_by_campaign(client, account_id, today, start, atc_ids)
        acct_atc_latest, acct_atc_base = _account_atc(agg, atc_map, today)

        for cid, entry in agg.items():
            days = entry["days"]
            today_m = days.get(today.isoformat(), WindowMetrics())
            d3_m = _sum_windows([days[d] for d in d3_days if d in days])
            d7_m = _sum_windows([days[d] for d in days if (today - timedelta(days=7)).isoformat() <= d < today.isoformat()])
            d14_m = _sum_windows([days[d] for d in days if (start.isoformat() <= d < today.isoformat())])

            target, is_brand, within_scope = classify_campaign(entry["channel"], entry["name"])
            budget_micros = entry.get("budget_micros")
            current_budget = micros_to_dollars(budget_micros) if budget_micros else None
            labels = tuple(labels_map.get(cid, []))

            camp_atc_latest, camp_atc_base = _campaign_atc(entry, atc_map, cid, today)
            collected.append(
                CampaignMetrics(
                    account_id=account_id,
                    account_name=account_name,
                    campaign_id=cid,
                    campaign_name=entry["name"],
                    channel_type=entry["channel"],
                    is_brand=is_brand,
                    within_scope=within_scope,
                    bidding_strategy_type=entry["bidding"],
                    current_budget=current_budget,
                    budget_resource=entry.get("budget_res", ""),
                    target_roas=target if within_scope else None,
                    labels=labels,
                    today=today_m,
                    d3=d3_m,
                    d7=d7_m,
                    d14=d14_m,
                    is_mai=mai_mod.is_mai(labels, cfg),
                    atc_rate_latest=camp_atc_latest,
                    atc_rate_base=camp_atc_base,
                    atc_scope="campaign" if camp_atc_latest is not None else "none",
                    atc_ref_latest=acct_atc_latest,
                    atc_ref_base=acct_atc_base,
                )
            )

    mode, mode_info = account_mode(collected, cfg)
    print(f"全账户当天模式: {mode} {mode_info}")

    recommendations: list[GoogleRecommendation] = []
    for m in collected:
        decision = rules.decide(m, cfg, factors=factors, mode=mode)
        recommendations.append(_recommend_from_metrics(m, decision, m.account_id))

    # 合计预算 cap：达到上限后所有放量降为 NO_CHANGE（只拦加、不拦减）
    cap = Decimal(str(cfg.get("budget_cap_usd", 3500)))
    budget_seen: dict[str, Decimal] = {}
    for rec in recommendations:
        if not getattr(rec, "within_scope", True):
            continue
        res = getattr(rec, "budget_resource", "") or rec.campaign_id
        try:
            budget_seen[res] = Decimal(str(rec.current_budget))
        except Exception:
            pass
    total_current = sum(budget_seen.values(), Decimal("0"))
    if total_current >= cap:
        for rec in recommendations:
            if rec.proposed_action in rules.INCREASE_ACTIONS:
                rec.proposed_action = "NO_CHANGE"
                rec.proposed_new_budget = rec.current_budget
                rec.adjustment_percentage = "0"
                rec.reason = f"合计预算已达 cap ${cap:.0f}，放量被拦截；" + rec.reason

    # MAI 对照：只对 MAI 线、口径内、且建议非「不动」的条目做 change log 比对
    mai_targets = [r for r in recommendations if r.management == "MAI" and r.within_scope]
    if mai_targets:
        try:
            changes = mai_mod.fetch_budget_changes(
                client,
                [cid for cid in GOOGLE_ADS_CUSTOMER_IDS if cid not in SPEND_ONLY_ACCOUNTS],
                hours=int(cfg.get("mai", {}).get("lookback_hours", 24)),
                mai_emails=tuple(cfg.get("mai", {}).get("emails", ["@mai.co"])),
            )
            for rec in mai_targets:
                cmp = mai_mod.compare(rec, changes)
                rec.mai_verdict = cmp["verdict"]
                rec.mai_detail = cmp["detail"]
                rec.mai_pct = "" if cmp["mai_pct"] is None else f"{cmp['mai_pct']:.1f}"
        except Exception as e:
            print(f"Warning: MAI 对照失败（不影响建议）: {str(e)[:160]}")

    return recommendations
