from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from config import ACCOUNT_CONFIGS
from dashboard.approval_store import load_approvals
from dashboard.models import ApprovalRecord, DashboardSuggestion, PreviewData


PREVIEW_DIR = Path("logs/budget_previews")
WRITE_ACTIONS = {"INCREASE_25", "INCREASE_20", "INCREASE_15", "INCREASE_10", "INCREASE_5", "ROLLBACK", "DECREASE_25", "DECREASE_20", "DECREASE_15", "DECREASE_10"}
FEISHU_TENANT_HOST = "https://jbj9cqvxrg.feishu.cn"


def approval_table_url() -> str:
    """审批表入口：优先 APPROVAL_URL，其次用 FEISHU_BASE_TOKEN 拼；都没有就返回空串"""
    explicit = (os.getenv("APPROVAL_URL") or "").strip()
    if explicit:
        return explicit
    token = (os.getenv("FEISHU_BASE_TOKEN") or "").strip()
    if not token:
        return ""
    table = (os.getenv("FEISHU_TABLE_ID") or "").strip()
    suffix = f"?table={table}" if table else ""
    return f"{FEISHU_TENANT_HOST}/base/{token}{suffix}"


def latest_preview_path(preview_dir: Path = PREVIEW_DIR) -> Path | None:
    if not preview_dir.exists():
        return None
    files = sorted(preview_dir.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    return files[0] if files else None


def load_preview(path: Path | None = None) -> PreviewData:
    path = path or latest_preview_path()
    if path is None:
        return PreviewData(run_id="", created_at="", path="", suggestions=[])
    payload = json.loads(path.read_text(encoding="utf-8"))
    run_id = str(payload.get("run_id") or path.stem)
    approvals = load_approvals(run_id)
    suggestions = [normalize_suggestion(run_id, item, approvals) for item in payload.get("recommendations", [])]
    return PreviewData(run_id=run_id, created_at=str(payload.get("created_at") or ""), path=str(path), suggestions=suggestions)


def normalize_suggestion(run_id: str, item: dict[str, Any], approvals: dict[str, ApprovalRecord] | None = None) -> DashboardSuggestion:
    review_id = make_review_id(run_id, item)
    approval = (approvals or {}).get(review_id)
    risk = risk_level(item)
    suggestion = DashboardSuggestion(
        run_id=run_id,
        review_id=review_id,
        suggestion_type="Budget Manager",
        account_id=str(item.get("account_id") or ""),
        account_name=str(item.get("account_name") or ""),
        account_regime=str(item.get("account_regime") or ""),
        campaign_id=str(item.get("campaign_id") or ""),
        campaign_name=str(item.get("campaign_name") or ""),
        adset_id=item.get("adset_id"),
        adset_name=item.get("adset_name"),
        entity_level=str(item.get("entity_level") or ""),
        budget_model=str(item.get("budget_model") or ""),
        rtg=str(item.get("rtg") or "No"),
        current_budget=item.get("current_budget"),
        proposed_budget=item.get("proposed_new_budget"),
        change_percent=str(item.get("adjustment_percentage") or "0"),
        last_3d_spend=str(item.get("last_3d_spend") or "N/A"),
        last_3d_purchase=str(item.get("last_3d_purchase") or "N/A"),
        last_3d_roas=item.get("last_3d_roas"),
        today_spend=str(item.get("today_spend") or "N/A"),
        today_purchase=str(item.get("today_purchase") or "N/A"),
        today_roas=item.get("today_roas"),
        account_3d_roas=item.get("account_3d_roas"),
        account_today_roas=item.get("account_today_roas"),
        funnel_anomaly=str(item.get("funnel_anomaly") or "No"),
        learning_status=str(item.get("learning_status") or "N/A"),
        cooldown_status=str(item.get("cooldown_status") or "N/A"),
        data_confidence=str(item.get("data_confidence") or "LOW"),
        proposed_action=str(item.get("proposed_action") or "NO_CHANGE"),
        reason=str(item.get("reason") or ""),
        optimization_hint=str(item.get("optimization_hint") or ""),
        risk_level=risk,
        raw=item,
    )
    if approval:
        suggestion = replace(
            suggestion,
            decision=approval.decision,
            reject_reason=approval.reject_reason,
            reject_note=approval.reject_note,
            reviewer=approval.reviewer,
            reviewed_at=approval.reviewed_at,
        )
    return suggestion


def make_review_id(run_id: str, item: dict[str, Any]) -> str:
    raw = "|".join(
        [
            run_id,
            str(item.get("account_id") or ""),
            str(item.get("campaign_id") or ""),
            str(item.get("adset_id") or ""),
            str(item.get("entity_level") or ""),
            str(item.get("proposed_action") or ""),
        ]
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def risk_level(item: dict[str, Any]) -> str:
    pct = abs_decimal(item.get("adjustment_percentage"))
    confidence = str(item.get("data_confidence") or "").upper()
    learning = str(item.get("learning_status") or "").lower()
    cooldown = str(item.get("cooldown_status") or "").upper()
    funnel = str(item.get("funnel_anomaly") or "").lower() == "yes"
    if pct >= Decimal("25") or "learning" in learning or funnel or confidence == "LOW" or cooldown not in {"", "CLEAR", "N/A"}:
        return "HIGH"
    if pct >= Decimal("15") or confidence == "MEDIUM":
        return "MEDIUM"
    return "LOW"


def abs_decimal(value: Any) -> Decimal:
    try:
        return abs(Decimal(str(value or "0").replace("%", "")))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def dashboard_summary(preview: PreviewData) -> dict[str, Any]:
    suggestions = preview.suggestions
    return {
        "run_id": preview.run_id,
        "total": len(suggestions),
        "pending": sum(1 for item in suggestions if item.decision == "PENDING"),
        "approved": sum(1 for item in suggestions if item.decision == "APPROVED"),
        "rejected": sum(1 for item in suggestions if item.decision == "REJECTED"),
        "skipped": sum(1 for item in suggestions if item.decision == "SKIPPED"),
        "high_risk": sum(1 for item in suggestions if item.risk_level == "HIGH"),
        "data_insufficient": sum(1 for item in suggestions if item.proposed_action == "DATA_INSUFFICIENT"),
        "data_error": sum(1 for item in suggestions if item.proposed_action == "DATA_ERROR"),
    }


def _decimal_or_none(value: Any) -> Decimal | None:
    text = str(value if value is not None else "").strip().replace("%", "").replace(",", "")
    if text in {"", "N/A", "None", "nan", "NaN"}:
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        return None


def load_target_roas() -> Decimal:
    """加权目标ROAS：老客目标×基准占比 + 新客目标×(1-基准占比)。

    三个输入都来自 config（运行时由 analyzer 用「预算规则设置」表覆盖），
    所以不再写死 2.15；缺字段时才退回 config.weighted_target_roas。
    """
    try:
        config = json.loads(Path("skills/budget_manager/config.json").read_text(encoding="utf-8"))
        rtg = config.get("target_roas_rtg")
        non_rtg = config.get("target_roas_non_rtg")
        share = config.get("max_rtg_budget_ratio")
        if rtg is not None and non_rtg is not None and share is not None:
            share = Decimal(str(share))
            return Decimal(str(rtg)) * share + Decimal(str(non_rtg)) * (Decimal("1") - share)
        return Decimal(str(config.get("weighted_target_roas") or "2.15"))
    except Exception:
        return Decimal("2.15")


def overall_summary(preview: PreviewData) -> dict[str, str]:
    # 口径：整体ROAS = 总转化价值 / 总花费（花费加权），不是各账户ROAS的简单平均
    rows = [row for row in account_status_rows(preview).values() if row.get("account_type") != "brand"]
    today_spend = sum((_decimal_or_none(row.get("today_spend")) or Decimal("0")) for row in rows)
    today_values = [_decimal_or_none(row.get("today_value")) for row in rows]
    today_purchases = [_decimal_or_none(row.get("today_purchase")) for row in rows]
    d3_spend = sum((_decimal_or_none(row.get("d3_spend")) or Decimal("0")) for row in rows)
    d3_values = [_decimal_or_none(row.get("d3_value")) for row in rows]
    target = load_target_roas()
    # 转化价值字段整列为空 = 当日/近3天数据还没成型，不能算成 ROAS 0
    today_value = sum(value for value in today_values if value is not None) if any(
        value is not None for value in today_values
    ) else None
    d3_value = sum(value for value in d3_values if value is not None) if any(
        value is not None for value in d3_values
    ) else None
    today_purchase = sum(value for value in today_purchases if value is not None) if any(
        value is not None for value in today_purchases
    ) else None
    roas_today = today_value / today_spend if (today_value is not None and today_spend > 0) else None
    roas_3d = d3_value / d3_spend if (d3_value is not None and d3_spend > 0) else None
    confidences = {item.data_confidence for item in preview.suggestions}
    if roas_3d is None and roas_today is None:
        verdict = "无投放数据"
    else:
        # 以近3天为主、当日为辅：3天低于目标即不达标；当日明显掉队（<目标×0.8）也算不达标
        below = (roas_3d is not None and roas_3d < target) or (
            roas_today is not None and roas_today > 0 and roas_today < target * Decimal("0.8")
        )
        verdict = "不达标" if below else "达标"
    needs_review = any(
        row.get("account_regime") in {"BEAR", "SEVERE_BEAR", "DATA_ERROR", "DATA_INSUFFICIENT"}
        for row in rows
    )
    return {
        "overall_status": "Needs Review" if needs_review else "Stable",
        "overall_verdict": verdict,
        "overall_target_roas": fmt_decimal(target),
        "overall_3d_roas": fmt_decimal(roas_3d) if roas_3d is not None else "N/A",
        "overall_today_roas": fmt_decimal(roas_today) if roas_today is not None else "N/A",
        "overall_3d_spend": fmt_decimal(d3_spend),
        "overall_spend": fmt_decimal(today_spend),
        "overall_purchase": fmt_decimal(today_purchase) if today_purchase is not None else "N/A",
        "overall_purchase_value": fmt_decimal(today_value) if today_value is not None else "N/A",
        "overall_data_confidence": "LOW" if "LOW" in confidences else ("MEDIUM" if "MEDIUM" in confidences else "HIGH"),
    }


def account_status_rows(preview: PreviewData) -> dict[str, dict[str, str]]:
    rows: dict[str, dict[str, str]] = {
        account.account_id: {
            "account_id": account.account_id,
            "account_name": account.name,
            "account_type": account.account_type,
            "account_regime": "OUT_OF_SCOPE" if account.account_type == "brand" else "PENDING",
            "account_3d_roas": "N/A",
            "account_today_roas": "N/A",
            "today_spend": "N/A",
            "today_purchase": "N/A",
            "today_value": "N/A",
            "d3_spend": "N/A",
            "d3_purchase": "N/A",
            "d3_value": "N/A",
            "today_api_ok": "N/A",
            "data_confidence": "N/A",
            "regime_reason": "品牌账户不在 Meta 调价扫描范围（仅性能账户）。" if account.account_type == "brand" else "",
            "ctr": "N/A",
            "frequency": "N/A",
        }
        for account in ACCOUNT_CONFIGS
    }
    for item in preview.suggestions:
        if item.account_id not in rows:
            continue
        raw = item.raw or {}
        rows[item.account_id].update(
            {
                "account_regime": item.account_regime,
                "account_3d_roas": str(item.account_3d_roas or "N/A"),
                "account_today_roas": str(item.account_today_roas or "N/A"),
                "today_spend": str(raw.get("account_today_spend") or item.today_spend),
                "today_purchase": str(raw.get("account_today_purchase") or item.today_purchase),
                "today_value": str(raw.get("account_today_purchase_value") or "N/A"),
                "d3_spend": str(raw.get("account_3d_spend") or "N/A"),
                "d3_purchase": str(raw.get("account_3d_purchase") or "N/A"),
                "d3_value": str(raw.get("account_3d_purchase_value") or "N/A"),
                "today_api_ok": str(raw.get("today_raw_has_data") or "N/A"),
                "data_confidence": item.data_confidence,
                "regime_reason": item.account_regime + ": " + item.reason,
            }
        )
    return rows


def filter_suggestions(
    suggestions: list[DashboardSuggestion],
    decision: str = "ALL",
    account_id: str = "ALL",
    action: str = "ALL",
    risk: str = "ALL",
) -> list[DashboardSuggestion]:
    rows = suggestions
    if decision != "ALL":
        rows = [item for item in rows if item.decision == decision]
    if account_id != "ALL":
        rows = [item for item in rows if item.account_id == account_id]
    if action != "ALL":
        rows = [item for item in rows if item.proposed_action == action]
    if risk != "ALL":
        rows = [item for item in rows if item.risk_level == risk]
    return rows


def rule_feedback(records: list[ApprovalRecord]) -> dict[str, Any]:
    total = len(records)
    approved = sum(1 for item in records if item.decision == "APPROVED")
    rejected = sum(1 for item in records if item.decision == "REJECTED")
    skipped = sum(1 for item in records if item.decision == "SKIPPED")
    reasons: dict[str, int] = {}
    for item in records:
        if item.decision == "REJECTED":
            reasons[item.reject_reason or "未填写"] = reasons.get(item.reject_reason or "未填写", 0) + 1
    return {
        "total": total,
        "approved": approved,
        "rejected": rejected,
        "skipped": skipped,
        "approval_rate": approved / total if total else 0,
        "reject_rate": rejected / total if total else 0,
        "reject_reasons": sorted(reasons.items(), key=lambda item: item[1], reverse=True),
    }


def automation_readiness(records: list[ApprovalRecord]) -> str:
    feedback = rule_feedback(records)
    if feedback["total"] >= 30 and feedback["reject_rate"] < 0.1:
        return "Eligible for Automation"
    return "Not Eligible Yet"


ACTION_CN = {
    "INCREASE_25": "加预算 +25%",
    "INCREASE_20": "加预算 +20%",
    "INCREASE_15": "加预算 +15%",
    "INCREASE_10": "加预算 +10%",
    "INCREASE_5": "加预算 +5%（当日试探）",
    "DECREASE_25": "降预算 -25%",
    "DECREASE_20": "降预算 -20%",
    "DECREASE_15": "降预算 -15%",
    "DECREASE_10": "降预算 -10%",
    "ROLLBACK": "日内回撤（收回当日加的预算）",
    "NO_CHANGE": "不动",
    "DATA_INSUFFICIENT": "样本不足·不动",
    "DATA_ERROR": "取数异常·不动",
    "MANUAL_REVIEW": "人工复核",
    "COOLDOWN": "冷却中·不动",
}
REGIME_CN = {
    "BULL": "强势",
    "HEALTHY": "达标",
    "NEUTRAL": "一般",
    "BEAR": "偏弱",
    "SEVERE_BEAR": "严重不达标",
    "DATA_INSUFFICIENT": "样本不足",
    "DATA_ERROR": "取数异常",
    "OUT_OF_SCOPE": "不在范围",
}


def _money(value: Any) -> str:
    number = _decimal_or_none(value)
    return f"${number:,.0f}" if number is not None else "—"


def _units(value: Any) -> str:
    number = _decimal_or_none(value)
    return f"{number:,.0f}单" if number is not None else "—"


def _roas(value: Any) -> str:
    number = _decimal_or_none(value)
    return f"{number:.2f}" if number is not None else "—"


def _summary_timestamp(preview: PreviewData) -> str:
    created = (preview.created_at or "").replace("T", " ")
    if len(created) >= 16:
        return created[5:16]
    return ""


def _account_line(row: dict[str, str]) -> str:
    """单账户一行：当日花费/单量/ROAS ｜ 近3天花费/单量/ROAS + 异常标记"""
    flag = ""
    d3_spend = _decimal_or_none(row.get("d3_spend")) or Decimal("0")
    d3_purchase = _decimal_or_none(row.get("d3_purchase"))
    if d3_spend > 0 and d3_purchase is not None and d3_purchase == 0:
        flag = " ⛔近3天0成交"
    elif row.get("today_api_ok") == "No":
        flag = " ⚠当日未取到数据"
    elif d3_spend > 0 and d3_purchase is None:
        flag = " ⚠近3天缺转化字段"
    return (
        f"· {row['account_name']}：当日 {_money(row.get('today_spend'))} / "
        f"{_units(row.get('today_purchase'))} / ROAS {_roas(row.get('account_today_roas'))}"
        f" ｜ 近3天 {_money(row.get('d3_spend'))} / {_units(row.get('d3_purchase'))} / "
        f"ROAS {_roas(row.get('account_3d_roas'))}{flag}"
    )


def _recommendation_priority(item: DashboardSuggestion) -> tuple[int, Decimal]:
    """排序：先看该降的（3天0成交 > 高风险 > 其它降），再看该加的"""
    raw = item.raw or {}
    d3_purchase = _decimal_or_none(raw.get("account_3d_purchase"))
    zero_conversion = d3_purchase is not None and d3_purchase == 0
    if item.proposed_action.startswith("DECREASE") or item.proposed_action == "ROLLBACK":
        if zero_conversion:
            bucket = 0
        elif item.risk_level == "HIGH":
            bucket = 1
        else:
            bucket = 2
    elif item.proposed_action.startswith("INCREASE"):
        bucket = 3 if item.risk_level != "HIGH" else 4
    else:
        bucket = 5
    return bucket, -abs_decimal(item.change_percent)


def _recommendation_line(index: int, item: DashboardSuggestion) -> str:
    budget_from = _money(item.current_budget) if item.current_budget not in (None, "", "N/A") else "—"
    budget_to = _money(item.proposed_budget) if item.proposed_budget not in (None, "", "N/A") else "—"
    change = item.change_percent
    change_text = f"{Decimal(change):+.0f}%" if _decimal_or_none(change) is not None else "—"
    action = ACTION_CN.get(item.proposed_action, item.proposed_action)
    return (
        f"{index}) {item.account_name} · {item.campaign_name}：{budget_from} → {budget_to}"
        f"（{change_text}，{action}）｜近3天 {_money(item.last_3d_spend)} / {_units(item.last_3d_purchase)}"
        f" / ROAS {_roas(item.last_3d_roas)}"
    )


def build_feishu_daily_summary(preview: PreviewData) -> str:
    """Meta 影子扫描摘要（中文、结论先行、只留可执行信息）"""
    summary = overall_summary(preview)
    review = dashboard_summary(preview)
    rows = [row for row in account_status_rows(preview).values() if row.get("account_type") != "brand"]
    brand_rows = [row for row in account_status_rows(preview).values() if row.get("account_type") == "brand"]
    target = summary["overall_target_roas"]
    stamp = _summary_timestamp(preview)

    lines = [f"📊 Meta 影子扫描 · {stamp}（北京）" if stamp else "📊 Meta 影子扫描", ""]

    # 1. 结论：一句话说清好还是不好、哪里漏
    problems = []
    data_issues = []
    for row in rows:
        d3_spend = _decimal_or_none(row.get("d3_spend")) or Decimal("0")
        d3_purchase = _decimal_or_none(row.get("d3_purchase"))
        if d3_spend > 0 and d3_purchase is not None and d3_purchase == 0:
            problems.append(f"{row['account_name']} 近3天 {_money(row.get('d3_spend'))} 花出去 0 单")
        if row.get("today_api_ok") == "No" or (d3_spend > 0 and d3_purchase is None):
            data_issues.append(row["account_name"])
    verdict = summary["overall_verdict"]
    d3_text = (
        f"近3天 ROAS {summary['overall_3d_roas']}"
        if summary["overall_3d_roas"] != "N/A"
        else "近3天 ROAS 暂不可算"
    )
    today_text = (
        f"当日 {summary['overall_today_roas']}（{_units(summary['overall_purchase'])}）"
        if summary["overall_today_roas"] != "N/A"
        else "当日 ROAS 暂不可算"
    )
    if verdict == "无投放数据":
        head = "【结论】本轮没有可判定的投放数据，需要先确认各账户取数是否正常。"
    else:
        head = f"【结论】整体{verdict}：{d3_text}、{today_text}，目标 {target}。"
        if data_issues:
            head += f"（{len(data_issues)} 个账户取数失败，结论仅基于其余账户）"
    if problems:
        head += " 主要漏点：" + "；".join(problems) + "。"
    lines.append(head)
    if data_issues:
        lines.append(f"【异常】{'、'.join(data_issues)} 的近3天转化数据或当日数据没取到，需先排查接口（不是0成交）。")
    lines.append("")

    # 2. 分账户：只有需要动手的才展开
    lines.append(f"【账户】当日 {_money(summary['overall_spend'])} / {_units(summary['overall_purchase'])}；近3天 {_money(summary['overall_3d_spend'])}")
    for row in rows:
        lines.append(_account_line(row))
    if brand_rows:
        names = "、".join(row["account_name"] for row in brand_rows)
        lines.append(f"· {names}：品牌账户，不在 Meta 调价扫描范围")
    lines.append("")

    # 3. 最该先看的 3 条
    actionable = [item for item in preview.suggestions if item.proposed_action in WRITE_ACTIONS]
    if actionable:
        ranked = sorted(actionable, key=_recommendation_priority)[:3]
        lines.append("【最该先看】")
        for index, item in enumerate(ranked, start=1):
            lines.append(_recommendation_line(index, item))
        lines.append("")

    # 4. 动作分布 + 待审批入口（只统计会写进审批表的实体记录，账户级占位不计）
    writable = [item for item in preview.suggestions if item.entity_level != "Account"]
    increase = sum(1 for item in writable if item.proposed_action.startswith("INCREASE"))
    decrease = sum(1 for item in writable if item.proposed_action.startswith("DECREASE") or item.proposed_action == "ROLLBACK")
    others = len(writable) - increase - decrease
    high_risk = sum(1 for item in writable if item.risk_level == "HIGH")
    pending = sum(1 for item in writable if item.decision == "PENDING")
    lines.append(
        f"【待办】建议 {len(writable)} 条：加预算 {increase} ｜ 降预算 {decrease} ｜ 不动/异常 {others}；"
        f"高风险 {high_risk} 条，待审批 {pending} 条。"
    )
    approval_url = approval_table_url()
    if approval_url:
        lines.append(f"审批入口：{approval_url}")
    else:
        lines.append("审批入口：飞书「调价审批」多维表格（未配置链接，可在表内直接处理）")
    if verdict == "不达标" and decrease == 0 and actionable:
        lines.append("注：本轮建议里没有降预算动作，说明单条都没同时满足「当天+3天双差」，可按需人工加降。")
    return "\n".join(lines)


def fmt_decimal(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def trend_chart_data(preview: PreviewData, metric: str) -> dict[str, list[float]]:
    rows = list(account_status_rows(preview).values())
    if metric == "ROAS":
        today = sum(float_or_zero(row.get("account_today_roas")) for row in rows if row.get("account_type") == "performance")
        baseline_7d = sum(float_or_zero(row.get("account_3d_roas")) for row in rows if row.get("account_type") == "performance")
        baseline_30d = baseline_7d
    else:
        today = sum(float_or_zero(row.get("today_spend")) for row in rows)
        baseline_7d = today
        baseline_30d = today
    return {"Today": [today], "7D same-time average": [baseline_7d], "30D same-time average": [baseline_30d]}


def account_comparison_chart_data(preview: PreviewData) -> tuple[list[dict[str, float | str]], list[dict[str, float | str]]]:
    performance: list[dict[str, float | str]] = []
    brand: list[dict[str, float | str]] = []
    for row in account_status_rows(preview).values():
        if row["account_type"] == "brand":
            brand.append(
                {
                    "Account": row["account_name"],
                    "Spend": float_or_zero(row.get("today_spend")),
                    "CTR": float_or_zero(row.get("ctr")),
                    "CPM": 0.0,
                }
            )
        else:
            performance.append(
                {
                    "Account": row["account_name"],
                    "Spend": float_or_zero(row.get("today_spend")),
                    "ROAS": float_or_zero(row.get("account_today_roas")),
                }
            )
    return performance, brand


def approval_chart_data(preview: PreviewData) -> dict[str, list[int]]:
    summary = dashboard_summary(preview)
    return {
        "Pending": [summary["pending"]],
        "Approved": [summary["approved"]],
        "Rejected": [summary["rejected"]],
        "High Risk": [summary["high_risk"]],
        "Data Error": [summary["data_error"]],
    }


def float_or_zero(value: Any) -> float:
    try:
        text = str(value or "0").replace("$", "").replace("%", "")
        if text.upper() == "N/A":
            return 0.0
        return float(text)
    except (TypeError, ValueError):
        return 0.0
