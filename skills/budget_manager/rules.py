from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

# 冷却规则按北京时间判断"今天"：GitHub Actions 运行在 UTC，直接用 date.today() 会在北京 0-8 点差一天
CST = timezone(timedelta(hours=8))


def today_local() -> date:
    return datetime.now(CST).date()
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any


SKILL_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SKILL_DIR / "config.json"

NO_WRITE_ACTIONS = {"NO_CHANGE", "DATA_INSUFFICIENT", "DATA_ERROR", "MANUAL_REVIEW", "COOLDOWN"}
DECREASE_ACTIONS = {
    "DECREASE_25": Decimal("-0.25"),
    "DECREASE_20": Decimal("-0.20"),
    "DECREASE_15": Decimal("-0.15"),
    "DECREASE_10": Decimal("-0.10"),
}
INCREASE_ACTIONS = {
    "INCREASE_25": Decimal("0.25"),
    "INCREASE_20": Decimal("0.20"),
    "INCREASE_15": Decimal("0.15"),
    "INCREASE_10": Decimal("0.10"),
    # 当天下单为 0、但加购/结账率不差于历史时的试探档
    "INCREASE_5": Decimal("0.05"),
}
# 日内回滚：回到当日第一次调价前的预算，走的不是百分比，预算由决策直接给出
ROLLBACK_ACTION = "ROLLBACK"


@dataclass(frozen=True)
class MetricWindow:
    spend: Decimal
    purchase: Decimal
    purchase_value: Decimal
    atc: Decimal
    checkout: Decimal
    clicks: Decimal
    impressions: Decimal

    @property
    def roas(self) -> Decimal | None:
        if self.spend == 0 or self.purchase_value == 0:
            return None
        return self.purchase_value / self.spend

    @property
    def has_spend_no_conversion(self) -> bool:
        """有花费、零成交：ROAS 是已知的最差结果（0），不是缺数据"""
        return self.spend > 0 and self.purchase == 0 and self.purchase_value == 0

    @property
    def effective_roas(self) -> Decimal | None:
        """参与判定用的 ROAS：有花费零成交按 0 计，真缺数据才返回 None"""
        if self.roas is not None:
            return self.roas
        if self.has_spend_no_conversion:
            return Decimal("0")
        return None

    @property
    def roas_text(self) -> str:
        """对外展示用：零成交显示 0.00，缺数据显示 N/A"""
        roas = self.effective_roas
        return f"{roas:.2f}" if roas is not None else "N/A"

    @property
    def atc_rate(self) -> Decimal | None:
        return self.atc / self.clicks if self.clicks else None

    @property
    def checkout_rate(self) -> Decimal | None:
        return self.checkout / self.clicks if self.clicks else None

    @property
    def purchase_rate(self) -> Decimal | None:
        return self.purchase / self.clicks if self.clicks else None


def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def date_ranges(today: date | None = None) -> dict[str, dict[str, str]]:
    current = today or datetime.now().date()
    yesterday = current - timedelta(days=1)
    three_days_ago = current - timedelta(days=3)
    thirty_days_ago = current - timedelta(days=30)
    return {
        "last_3_complete_days": {"since": three_days_ago.isoformat(), "until": yesterday.isoformat()},
        "today": {"since": current.isoformat(), "until": current.isoformat()},
        "last_30_complete_days": {"since": thirty_days_ago.isoformat(), "until": yesterday.isoformat()},
    }


def weighted_target_roas(config: dict[str, Any], rtg_share: Decimal | None = None) -> Decimal:
    """整体加权目标 = 老客目标×基准占比 + 新客目标×(1-基准占比)。

    两项目标来自「预算规则设置」表（analyzer.load_rules_from_bitable 写进 config 的
    target_roas_rtg / target_roas_non_rtg）；占比优先用调用方传的实际老客预算占比
    rtg_share，没有时用表内「老客预算占比上限」作基准。三者都不全才退回老常数
    config.weighted_target_roas。
    """
    rtg = config.get("target_roas_rtg")
    non_rtg = config.get("target_roas_non_rtg")
    share = rtg_share if rtg_share is not None else config.get("max_rtg_budget_ratio")
    if rtg is None or non_rtg is None or share is None:
        return Decimal(str(config["weighted_target_roas"]))
    share = Decimal(str(share))
    return Decimal(str(rtg)) * share + Decimal(str(non_rtg)) * (Decimal("1") - share)


def _time_blended_roas(
    roas_3d: Decimal | None,
    today_roas: Decimal | None,
    today_clicks: Decimal | None,
    config: dict[str, Any],
) -> tuple[Decimal | None, str]:
    """时间维加权：当天占 blend，3天占其余；当天点击不足门槛时退回纯3天。

    样本门槛用 click 数而不是花费：点击是漏斗率的分母，没有点击谈加购率没有意义。
    """
    if roas_3d is None:
        return None, ""
    td_cfg = config.get("today_dominant") or {}
    blend = Decimal(str(td_cfg.get("account_mode_blend", 0)))
    min_clicks = Decimal(str(td_cfg.get("account_mode_min_today_clicks", 30)))
    clicks = today_clicks if today_clicks is not None else Decimal("0")
    if blend > 0 and today_roas is not None and today_roas > 0 and clicks >= min_clicks:
        judge = roas_3d * (Decimal("1") - blend) + today_roas * blend
        return judge, f"3天ROAS {roas_3d:.2f}／今天 {today_roas:.2f}（{clicks:.0f}clicks，当日权重{blend:.0%}，加权 {judge:.2f}）"
    if today_roas is None or today_roas <= 0:
        why = f"今天{clicks:.0f}clicks还没有成交"
    elif clicks < min_clicks:
        why = f"今天只有{clicks:.0f}clicks，未达{min_clicks:.0f}的门槛"
    else:
        why = "今天数据不可用"
    return roas_3d, f"3天ROAS {roas_3d:.2f}（{why}，按3天判）"


def account_mode_from_roas(
    self_3d_roas: Decimal | None,
    config: dict[str, Any],
    self_today_roas: Decimal | None = None,
    self_today_clicks: Decimal | None = None,
    all_3d_roas: Decimal | None = None,
    all_today_roas: Decimal | None = None,
    all_today_clicks: Decimal | None = None,
) -> tuple[str, str]:
    """账户模式判定：以全账户今日实时ROAS为主，今日样本不足时才回落到时间／空间加权。

    返回 (mode, 判定说明)。
    """
    td_cfg = config.get("today_dominant") or {}
    min_clicks = Decimal(str(td_cfg.get("account_mode_min_today_clicks", 30)))
    primary = str(td_cfg.get("account_mode_primary", "all_accounts_today"))
    all_clicks = all_today_clicks if all_today_clicks is not None else Decimal("0")

    if (
        primary == "all_accounts_today"
        and all_today_roas is not None
        and all_today_roas > 0
        and all_clicks >= min_clicks
    ):
        judge = all_today_roas
        basis_txt = f"全账户今日ROAS {judge:.2f}（今日{all_clicks:.0f}clicks，按当天实时数据直接判）"
    else:
        self_judge, self_txt = _time_blended_roas(self_3d_roas, self_today_roas, self_today_clicks, config)
        if self_judge is None:
            return "normal", "本账户3天ROAS不可用，按正常模式"

        weights = td_cfg.get("account_mode_scope_weights") or {}
        w_all = Decimal(str(weights.get("all_accounts", 0)))
        w_self = Decimal(str(weights.get("self", 1)))
        judge = self_judge
        scope_txt = ""
        if w_all > 0 and all_3d_roas is not None:
            all_judge, all_txt = _time_blended_roas(all_3d_roas, all_today_roas, all_today_clicks, config)
            if all_judge is not None:
                judge = all_judge * w_all + self_judge * w_self
                scope_txt = f"；全账户加权 {all_judge:.2f}（{all_txt}）×{w_all:.0%} + 本账户 {self_judge:.2f}×{w_self:.0%}"
        prefix = "全账户今日样本不足" if all_today_roas is not None else "未启用跨账户口径"
        basis_txt = f"{prefix}，回落加权：本账户{self_txt}{scope_txt}"

    weighted_target = weighted_target_roas(config)
    thresholds = config["auto_mode_thresholds"]
    agg_pct = Decimal(str(thresholds.get("aggressive_above_pct", thresholds.get("aggressive_above_weighted_pct", 1.2))))
    cons_pct = Decimal(str(thresholds.get("conservative_below_pct", thresholds.get("conservative_below_weighted_pct", 0.8))))
    aggressive_threshold = weighted_target * agg_pct
    conservative_threshold = weighted_target * cons_pct
    if judge >= aggressive_threshold:
        mode = "aggressive"
        verdict = f" ≥ 加权目标{weighted_target:.2f}×{agg_pct:.1f}（{aggressive_threshold:.2f}），判定放量模式"
    elif judge <= conservative_threshold:
        mode = "conservative"
        verdict = f" ≤ 加权目标{weighted_target:.2f}×{cons_pct:.1f}（{conservative_threshold:.2f}），判定保守模式"
    else:
        mode = "normal"
        verdict = f" 落在加权目标{weighted_target:.2f}×{cons_pct:.1f}~×{agg_pct:.1f} 区间，判定正常模式"
    return mode, f"{basis_txt}{verdict}"


def determine_account_mode(
    total_roas: Decimal | None,
    config: dict[str, Any],
    today_roas: Decimal | None = None,
    today_clicks: Decimal | None = None,
    all_3d_roas: Decimal | None = None,
    all_today_roas: Decimal | None = None,
    all_today_clicks: Decimal | None = None,
) -> str:
    """兼容入口：只返回模式名"""
    mode, _ = account_mode_from_roas(
        total_roas,
        config,
        self_today_roas=today_roas,
        self_today_clicks=today_clicks,
        all_3d_roas=all_3d_roas,
        all_today_roas=all_today_roas,
        all_today_clicks=all_today_clicks,
    )
    return mode


def determine_entity_regime(roas_3d: Decimal | None, target_roas: Decimal, config: dict[str, Any]) -> tuple[str, str]:
    """判断实体状态：BULL / HEALTHY / NEUTRAL / BEAR / SEVERE_BEAR，按目标比例算"""
    if roas_3d is None:
        return "DATA_INSUFFICIENT", "3天ROAS不可用"
    
    bull_threshold = target_roas * Decimal(str(config["regime_thresholds"]["bull_above_target_pct"]))
    healthy_threshold = target_roas * Decimal(str(config["regime_thresholds"]["healthy_above_target_pct"]))
    neutral_threshold = target_roas * Decimal(str(config["regime_thresholds"]["neutral_above_target_pct"]))
    bear_threshold = target_roas * Decimal(str(config["regime_thresholds"]["bear_above_target_pct"]))
    
    if roas_3d >= bull_threshold:
        return "BULL", f"3天ROAS {roas_3d:.2f} ≥ 目标{target_roas:.2f}×1.2"
    if roas_3d >= healthy_threshold:
        return "HEALTHY", f"3天ROAS {roas_3d:.2f} ≥ 目标{target_roas:.2f}"
    if roas_3d >= neutral_threshold:
        return "NEUTRAL", f"3天ROAS {roas_3d:.2f} ≥ 目标{target_roas:.2f}×0.8"
    if roas_3d >= bear_threshold:
        return "BEAR", f"3天ROAS {roas_3d:.2f} ≥ 目标{target_roas:.2f}×0.6"
    return "SEVERE_BEAR", f"3天ROAS {roas_3d:.2f} < 目标{target_roas:.2f}×0.6"


def determine_scene(today_roas: Decimal | None, roas_3d: Decimal | None, target_roas: Decimal) -> tuple[str, str]:
    """判断是哪个场景（8种场景）"""
    if today_roas is None or roas_3d is None:
        return "scene_unknown", "ROAS不可用"
    
    today_pass = today_roas >= target_roas
    today_neutral = (today_roas >= target_roas * Decimal("0.8")) and (today_roas < target_roas)
    today_below = today_roas < target_roas * Decimal("0.8")
    
    roas_3d_pass = roas_3d >= target_roas
    roas_3d_neutral = (roas_3d >= target_roas * Decimal("0.8")) and (roas_3d < target_roas)
    roas_3d_below = roas_3d < target_roas * Decimal("0.8")
    
    if today_pass and roas_3d_pass:
        return "scene_1_today_pass_3d_pass", "当天达标且3天达标"
    if today_pass and roas_3d_neutral:
        return "scene_2_today_pass_3d_neutral", "当天达标但3天一般"
    if today_pass and roas_3d_below:
        return "scene_3_today_pass_3d_below", "当天达标但3天较差"
    if today_neutral and roas_3d_pass:
        return "scene_4_today_neutral_3d_pass", "当天一般但3天达标"
    if today_below and roas_3d_pass:
        return "scene_5_today_below_3d_pass", "当天较差但3天达标"
    if today_neutral and roas_3d_neutral:
        return "scene_6_today_neutral_3d_neutral", "当天和3天都一般"
    if today_below and roas_3d_neutral:
        return "scene_7_today_below_3d_neutral", "当天较差但3天一般"
    if today_neutral and roas_3d_below:
        # 8场景表未覆盖「当天一般+3天不达标」，按保守原则保持不动
        return "scene_9_today_neutral_3d_below", "当天一般但3天不达标"
    if today_below and roas_3d_below:
        return "scene_8_today_below_3d_below", "当天和3天都较差"
    
    return "scene_unknown", "未知场景"


def has_last_3d_sample(metrics: MetricWindow, config: dict[str, Any]) -> bool:
    sample = config["sample_protection"]
    return metrics.spend >= Decimal(str(sample["last_3d_spend_min"]))


def has_today_sample(metrics: MetricWindow, config: dict[str, Any]) -> bool:
    # 数据保护只看3天花费，当天不限制
    return True


def determine_account_regime(last_3d: MetricWindow, today: MetricWindow, funnel_anomaly: bool, config: dict[str, Any]) -> tuple[str, str]:
    if not has_last_3d_sample(last_3d, config):
        return "DATA_INSUFFICIENT", "Last 3 complete days sample is insufficient."

    last_3d_roas = last_3d.effective_roas
    today_roas = today.roas
    if last_3d_roas is None:
        return "DATA_INSUFFICIENT", "近3天无花费，ROAS无法计算，账户状态待观察。"

    if not has_today_sample(today, config):
        return "NEUTRAL", "Today sample is insufficient; account direction needs observation."

    # 当天还没成交（含早间扫描、当天0成交）：用3天ROAS替代定性，不当成数据异常
    if today_roas is None:
        today_roas = last_3d_roas

    if last_3d_roas >= Decimal("4.0") and today_roas >= Decimal("3.0") and last_3d.purchase >= Decimal("3") and not funnel_anomaly:
        return "BULL", "Account 3D and today ROAS are both clearly above target."
    if last_3d_roas >= Decimal("3.0"):
        return "HEALTHY", "Last 3 complete days ROAS reached target."
    if last_3d_roas >= Decimal("2.5"):
        return "NEUTRAL", "Last 3 complete days ROAS is neutral."
    if last_3d_roas < Decimal("2.0") and today_roas < Decimal("2.0"):
        if last_3d.has_spend_no_conversion:
            return "SEVERE_BEAR", f"近3天花费${last_3d.spend:.0f}、成交0单（ROAS 0），属于最差表现。"
        return "SEVERE_BEAR", "Last 3 complete days and today ROAS are both below 2.0."
    return "BEAR", "Last 3 complete days ROAS is below 2.5."


def detect_funnel_anomaly(current: MetricWindow, avg_30d: MetricWindow, config: dict[str, Any]) -> tuple[bool, str]:
    target = Decimal(str(config["target_purchase_roas"]))
    atc_strong = avg_30d.atc_rate is not None and current.atc_rate is not None and avg_30d.atc_rate > 0 and current.atc_rate > avg_30d.atc_rate * Decimal("1.2")
    checkout_strong = avg_30d.checkout_rate is not None and current.checkout_rate is not None and avg_30d.checkout_rate > 0 and current.checkout_rate > avg_30d.checkout_rate * Decimal("1.2")
    purchase_not_growing = avg_30d.purchase_rate is not None and current.purchase_rate is not None and avg_30d.purchase_rate > 0 and current.purchase_rate <= avg_30d.purchase_rate
    roas_low = current.roas is None or current.roas < target
    if (atc_strong or checkout_strong) and (purchase_not_growing or roas_low):
        return True, "Front-end funnel events improved, but purchase did not grow with them."
    return False, ""


def is_rtg(name: str, config: dict[str, Any]) -> bool:
    lowered = name.lower()
    return any(keyword.lower() in lowered for keyword in config["rtg_keywords"])


def pct_from_action(action: str) -> Decimal:
    if action in INCREASE_ACTIONS:
        return INCREASE_ACTIONS[action]
    if action in DECREASE_ACTIONS:
        return DECREASE_ACTIONS[action]
    return Decimal("0")


INCREASE_DOWNGRADE = {
    "INCREASE_25": "INCREASE_20",
    "INCREASE_20": "INCREASE_15",
    "INCREASE_15": "INCREASE_10",
    "INCREASE_10": "INCREASE_5",
    "INCREASE_5": "INCREASE_5",
}


def downgrade_increase(action: str) -> str:
    """加预算动作降一档（用于 RTG 老客线）：+25→+20→+15→+10→+5。"""
    return INCREASE_DOWNGRADE.get(action, action)


def adjust_action_by_mode(action: str, mode: str) -> str:
    """根据模式调整动作档位
    aggressive: 放量大一档，缩量小一档
    conservative: 放量小一档，缩量大一档
    """
    if mode == "normal" or action not in INCREASE_ACTIONS and action not in DECREASE_ACTIONS:
        return action
    
    increase_order = ["INCREASE_5", "INCREASE_10", "INCREASE_15", "INCREASE_20", "INCREASE_25"]
    decrease_order = ["DECREASE_10", "DECREASE_15", "DECREASE_20", "DECREASE_25"]
    
    if action in increase_order:
        idx = increase_order.index(action)
        if mode == "aggressive" and idx < len(increase_order) - 1:
            return increase_order[idx + 1]  # 往大调一档
        elif mode == "conservative" and idx > 0:
            return increase_order[idx - 1]  # 往小调一档
    elif action in decrease_order:
        idx = decrease_order.index(action)
        if mode == "aggressive" and idx > 0:
            return decrease_order[idx - 1]  # 往小调一档（缩量更小）
        elif mode == "conservative" and idx < len(decrease_order) - 1:
            return decrease_order[idx + 1]  # 往大调一档（缩量更大）
    
    return action


def proposed_budget(current_budget: Decimal | None, action: str, config: dict[str, Any]) -> Decimal | None:
    if current_budget is None or action in NO_WRITE_ACTIONS:
        return None
    pct = pct_from_action(action)
    if pct == 0:
        return None
    new_budget = current_budget * (Decimal("1") + pct)
    floor = Decimal(str(config["budget_floor_usd"]))
    if new_budget < floor:
        new_budget = floor
    return new_budget.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def learning_limited_action(action: str, current_budget: Decimal | None = None) -> str:
    # 预算超过$200就不限制学习期了
    if current_budget is not None and current_budget >= Decimal("200"):
        return action
    if action in {"INCREASE_25", "INCREASE_20", "INCREASE_15"}:
        return "INCREASE_10"
    if action in {"DECREASE_25", "DECREASE_20", "DECREASE_15"}:
        return "DECREASE_10"
    return action


def load_change_history(config: dict[str, Any]) -> list[dict[str, Any]]:
    """加载历史调整记录"""
    change_log_path = SKILL_DIR.parent.parent / config.get("change_log_path", "logs/budget_changes.jsonl")
    if not change_log_path.exists():
        return []
    records = []
    for line in change_log_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def get_entity_today_changes(entity_id: str, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """获取某个实体今天的调整记录"""
    today_str = today_local().isoformat()
    return [r for r in history if r.get("entity_id") == entity_id and r.get("date") == today_str]


def get_entity_recent_changes(entity_id: str, history: list[dict[str, Any]], days: int = 7) -> list[dict[str, Any]]:
    """获取某个实体最近几天的调整记录"""
    cutoff = today_local() - timedelta(days=days)
    result = []
    for r in history:
        if r.get("entity_id") != entity_id:
            continue
        try:
            r_date = date.fromisoformat(r.get("date", ""))
            if r_date >= cutoff:
                result.append(r)
        except (ValueError, TypeError):
            continue
    return result


def today_adjustments(entity_id: str, history: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """当日已执行过的调价记录，按时间升序"""
    if not history:
        return []
    rows = get_entity_today_changes(entity_id, history)
    return sorted(rows, key=lambda r: str(r.get("created_at") or ""))


def rollback_baseline(entity_id: str, history: list[dict[str, Any]] | None) -> Decimal | None:
    """当日第一次加预算之前的原始预算；没有加过预算则返回 None"""
    for row in today_adjustments(entity_id, history):
        try:
            pct = Decimal(str(row.get("adjustment_pct") or 0))
        except Exception:
            continue
        old_budget = row.get("old_budget")
        if pct > 0 and old_budget not in (None, "", "None"):
            try:
                return Decimal(str(old_budget))
            except Exception:
                return None
    return None


def atc_multiple(today: "MetricWindow", avg_7d: "MetricWindow" | None) -> Decimal | None:
    """当天加购率相对7天基线的倍数；无法比较时返回 None"""
    if avg_7d is None:
        return None
    today_atc = today.atc_rate
    base_atc = avg_7d.atc_rate
    if today_atc is None or base_atc is None or base_atc <= 0:
        return None
    return today_atc / base_atc


def funnel_probe_action(
    today: "MetricWindow",
    avg_7d: "MetricWindow" | None,
    target_roas: Decimal,
    config: dict[str, Any],
) -> tuple[str | None, str]:
    """当天有花费但 0 成交时的首轮试探：只看加购率绝对值 vs 7天基线。

    样本门槛按 click 数判（点击是漏斗率的分母，花多少不决定样本够不够）。
    两档：加购率≥1.5倍 → +10%；≥1.2倍 → +5%；低于1.2倍不放量。
    结账率弱（<7天0.8倍）不封杀，只把 +10% 压回 +5%。
    """
    probe_cfg = (config.get("today_dominant") or {}).get("funnel_probe") or {}
    min_clicks = Decimal(str(probe_cfg.get("min_today_clicks", 30)))
    atc_strong = Decimal(str(probe_cfg.get("atc_strong_multiple", 1.5)))
    atc_good = Decimal(str(probe_cfg.get("atc_good_multiple", 1.2)))
    checkout_weak = Decimal(str(probe_cfg.get("checkout_weak_multiple", 0.8)))

    if today.spend <= 0:
        return None, "当天还没有花费，漏斗样本不足"
    if today.clicks < min_clicks:
        return None, f"当天只有{today.clicks:.0f}次点击<{min_clicks:.0f}，漏斗样本不足"

    today_atc = today.atc_rate
    base_atc = avg_7d.atc_rate if avg_7d is not None else None
    if today_atc is None or base_atc is None or base_atc <= 0:
        return None, "加购率无可比基线（点击或加购为 0）"

    multiple = today_atc / base_atc
    today_checkout = today.checkout_rate
    base_checkout = avg_7d.checkout_rate if avg_7d is not None else None
    checkout_multiple = (
        today_checkout / base_checkout
        if today_checkout is not None and base_checkout not in (None, Decimal("0"))
        else None
    )

    basis = f"当天{today.clicks:.0f}clicks、加购率{today_atc*100:.1f}%（7天{base_atc*100:.1f}%，{multiple:.2f}倍）"
    weak_checkout_txt = (
        f"结账率只有7天的{checkout_multiple:.2f}倍，上限压到+5%"
        if checkout_multiple is not None and checkout_multiple < checkout_weak
        else ""
    )
    if multiple >= atc_strong:
        if weak_checkout_txt:
            return "INCREASE_5", f"{basis}，加购率极好但{weak_checkout_txt}"
        return "INCREASE_10", f"{basis}，加购率极好（≥{atc_strong:.1f}倍），当天0成交给+10%试探"
    if multiple >= atc_good:
        tail = f"，{weak_checkout_txt}" if weak_checkout_txt else ""
        return "INCREASE_5", f"{basis}，加购率好于历史（≥{atc_good:.1f}倍），当天0成交给+5%试探{tail}"
    return None, f"{basis}，加购率未达{atc_good:.1f}倍，不加预算"


def check_cooldown_limits(
    entity_id: str,
    action: str,
    current_budget: Decimal | None,
    config: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """检查冷却时间限制，返回(最终动作, 原因)"""
    if action in NO_WRITE_ACTIONS:
        return action, ""
    
    cooldown_config = config.get("cooldown", {})
    if history is None:
        history = load_change_history(config)
    
    # 1. 单日最多调2次
    max_per_day = cooldown_config.get("max_adjustments_per_day", 2)
    today_changes = get_entity_today_changes(entity_id, history)
    if len(today_changes) >= max_per_day:
        return "COOLDOWN", f"今天已经调过{len(today_changes)}次了，达到上限{max_per_day}次"
    
    # 2. 一天累计±30%
    max_daily_change = cooldown_config.get("max_daily_change_pct", 0.3)
    today_pct_sum = sum(Decimal(str(r.get("adjustment_pct", 0))) for r in today_changes)
    new_pct = pct_from_action(action)
    total_pct = today_pct_sum + new_pct
    if abs(total_pct) > Decimal(str(max_daily_change)):
        return "COOLDOWN", f"今天累计调整{abs(total_pct)*100:.1f}%，超过单日上限{max_daily_change*100:.0f}%"
    
    # 3. 连续同方向调整3天后冷却2天
    max_same_direction = cooldown_config.get("max_same_direction_days", 3)
    cooldown_days = cooldown_config.get("cooldown_days_after_streak", 2)
    recent_changes = get_entity_recent_changes(entity_id, history, days=max_same_direction + cooldown_days)
    
    # 按天分组，计算每天的净调整幅度
    from collections import defaultdict
    daily_net = defaultdict(Decimal)
    for r in recent_changes:
        r_date = r.get("date", "")
        try:
            pct = Decimal(str(r.get("adjustment_pct", 0)))
            daily_net[r_date] += pct
        except (ValueError, TypeError):
            continue
    
    # 按日期排序
    sorted_dates = sorted(daily_net.keys())
    
    # 判断连续同方向天数（按净幅度）
    is_increase = action in INCREASE_ACTIONS
    current_streak = 0
    in_cooldown = False
    cooldown_remaining = 0
    
    # 从最近的天往前数
    for d in reversed(sorted_dates):
        net = daily_net[d]
        if (is_increase and net > 0) or (not is_increase and net < 0):
            current_streak += 1
        else:
            break
    
    # 检查是否在冷却期
    if current_streak >= max_same_direction:
        # 看最后一次调整是哪天
        if sorted_dates:
            last_change_date = date.fromisoformat(sorted_dates[-1])
            days_since_last = (today_local() - last_change_date).days
            if days_since_last < cooldown_days:
                cooldown_remaining = cooldown_days - days_since_last
                in_cooldown = True
    
    if in_cooldown:
        return "COOLDOWN", f"连续{current_streak}天同方向调整（按天净幅度），冷却中，还剩{cooldown_remaining}天"
    
    return action, ""


def record_change(entity_id: str, entity_name: str, action: str, old_budget: Decimal | None, new_budget: Decimal | None, config: dict[str, Any]) -> None:
    """记录一次调整"""
    change_log_path = SKILL_DIR.parent.parent / config.get("change_log_path", "logs/budget_changes.jsonl")
    change_log_path.parent.mkdir(parents=True, exist_ok=True)
    
    pct = pct_from_action(action)
    direction = "increase" if action in INCREASE_ACTIONS else "decrease"
    
    record = {
        "date": today_local().isoformat(),
        "entity_id": entity_id,
        "entity_name": entity_name,
        "action": action,
        "direction": direction,
        "adjustment_pct": str(pct),
        "old_budget": str(old_budget) if old_budget else None,
        "new_budget": str(new_budget) if new_budget else None,
    }
    
    with change_log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def is_brand(name: str, config: dict[str, Any]) -> bool:
    lowered = name.lower()
    return any(keyword.lower() in lowered for keyword in config.get("brand_keywords", []))


def decision(
    action: str,
    current_budget: Decimal | None,
    config: dict[str, Any],
    reason: str,
    funnel_anomaly: bool = False,
    optimization_hint: str = "",
) -> dict[str, Any]:
    """数据异常/数据不足时的决策对象（analyzer.py 兼容入口，不改预算）"""
    return {
        "proposed_action": action,
        "proposed_new_budget": current_budget,
        "adjustment_percentage": 0,
        "reason": reason,
        "funnel_anomaly": funnel_anomaly,
        "optimization_hint": optimization_hint,
    }


def evaluate_entity(
    entity_id: str,
    entity_name: str,
    entity_level: str,
    budget_model: str,
    rtg: bool,
    account_mode: str,
    last_3d: MetricWindow,
    today: MetricWindow,
    avg_7d: MetricWindow | None,
    current_budget: Decimal | None,
    learning_status: str,
    config: dict[str, Any],
    rtg_budget_ratio: float = 0,
    change_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    reason_parts = []
    
    # Brand账户直接NO_CHANGE
    if is_brand(entity_name, config):
        reason = build_decision_reason(today, last_3d, avg_7d, Decimal("0"), "brand", "BRAND", account_mode, "NO_CHANGE", "NO_CHANGE", ["Brand账户不参与自动调价"])
        return {
            "proposed_action": "NO_CHANGE",
            "proposed_new_budget": current_budget,
            "adjustment_percentage": 0,
            "reason": reason,
            "funnel_anomaly": False,
            "optimization_hint": "",
        }
    
    # 数据不够检查：样本薄时仅"当天+3天双达标"保守 +10% 放量；不达标仍不动、不减预算。
    if not has_last_3d_sample(last_3d, config):
        target_roas = Decimal(str(config["target_roas_rtg"])) if rtg else Decimal(str(config["target_roas_non_rtg"]))
        eff_today = today.roas if today.roas is not None else last_3d.roas
        thin_pass = (
            last_3d.roas is not None and eff_today is not None
            and eff_today >= target_roas and last_3d.roas >= target_roas
        )
        if thin_pass and current_budget is not None:
            thin_budget = current_budget * (Decimal("1") + Decimal("0.10"))
            reason = build_decision_reason(today, last_3d, avg_7d, target_roas, "sample_thin_increase", "HEALTHY", account_mode, "INCREASE_10", "INCREASE_10", [], "样本不足但当天+3天达标，保守放量 +10%")
            return {
                "proposed_action": "INCREASE_10",
                "proposed_new_budget": thin_budget,
                "adjustment_percentage": 10.0,
                "reason": reason,
                "funnel_anomaly": False,
                "optimization_hint": "",
            }
        reason = build_decision_reason(today, last_3d, avg_7d, Decimal("0"), "data_insufficient", "DATA_INSUFFICIENT", account_mode, "NO_CHANGE", "DATA_INSUFFICIENT", [], "3天花费不足$240，样本不够")
        return {
            "proposed_action": "DATA_INSUFFICIENT",
            "proposed_new_budget": current_budget,
            "adjustment_percentage": 0,
            "reason": reason,
            "funnel_anomaly": False,
            "optimization_hint": "",
        }
    
    # 有花费零成交：ROAS 已知为 0，按最差表现继续判定，不能当缺数据跳过
    last_3d_roas = last_3d.effective_roas
    if last_3d_roas is None:
        reason = build_decision_reason(today, last_3d, avg_7d, Decimal("0"), "data_error", "DATA_ERROR", account_mode, "NO_CHANGE", "DATA_ERROR", [], "近3天无花费，ROAS无法计算")
        return {
            "proposed_action": "DATA_ERROR",
            "proposed_new_budget": current_budget,
            "adjustment_percentage": 0,
            "reason": reason,
            "funnel_anomaly": False,
            "optimization_hint": "",
        }
    if last_3d.has_spend_no_conversion:
        reason_parts.append(f"近3天花费${last_3d.spend:.0f}但0成交，按ROAS 0处理")
    
    # 确定目标ROAS（新客2.0，老客2.5）
    target_roas = Decimal(str(config["target_roas_rtg"])) if rtg else Decimal(str(config["target_roas_non_rtg"]))
    
    # 判断实体状态
    entity_regime, regime_reason = determine_entity_regime(last_3d_roas, target_roas, config)
    if entity_regime in {"DATA_INSUFFICIENT", "DATA_ERROR"}:
        reason = build_decision_reason(today, last_3d, avg_7d, target_roas, "regime_error", entity_regime, account_mode, "NO_CHANGE", "NO_CHANGE", [regime_reason])
        return {
            "proposed_action": entity_regime,
            "proposed_new_budget": current_budget,
            "adjustment_percentage": 0,
            "reason": reason,
            "funnel_anomaly": False,
            "optimization_hint": "",
        }
    
    # ===== 当日主导：当天表现优先，3天只作趋势背景 =====
    today_missing = today.roas is None
    effective_today_roas = today.roas if today.roas is not None else last_3d_roas

    today_rows = today_adjustments(entity_id, change_history)
    is_first_today = len(today_rows) == 0
    baseline = rollback_baseline(entity_id, change_history)

    # 判断场景（动作表已改成当天优先）
    scene, scene_reason = determine_scene(effective_today_roas, last_3d_roas, target_roas)
    if today_missing and not today.has_spend_no_conversion:
        reason_parts.append(f"当天还没有成交数据，按3日ROAS {last_3d_roas:.2f} 作趋势参考")

    td_cfg = config.get("today_dominant") or {}
    probe_cfg = td_cfg.get("funnel_probe") or {}

    # ---- 当天有花费但 0 成交：漏斗率说了算，当日首轮给 5%~10% 试探 ----
    probe_action, probe_note = (None, "")
    if today.has_spend_no_conversion:
        probe_action, probe_note = funnel_probe_action(today, avg_7d, target_roas, config)
        severe_3d = last_3d_roas < target_roas * Decimal(str(probe_cfg.get("severe_3d_multiple", 0.6)))
        if is_first_today and probe_action and not severe_3d:
            probe_budget = (
                current_budget * (Decimal("1") + pct_from_action(probe_action))
                if current_budget is not None else None
            )
            reason = build_decision_reason(
                today, last_3d, avg_7d, target_roas, "today_zero_conversion_probe",
                entity_regime, account_mode, probe_action, probe_action,
                [f"当天花费${today.spend:.0f}、成交0单，当日首轮按漏斗率给 {probe_action}", probe_note],
            )
            return {
                "proposed_action": probe_action,
                "proposed_new_budget": probe_budget,
                "adjustment_percentage": float(pct_from_action(probe_action) * 100),
                "reason": reason,
                "funnel_anomaly": False,
                "optimization_hint": "",
            }
        if is_first_today and probe_action and severe_3d:
            reason_parts.append(f"{probe_note}；但近3天ROAS低于目标{probe_cfg.get('severe_3d_multiple', 0.6):.1f}倍，当日首轮也不放量")

    # ---- 日内第二次：当天转差就把第一次加的收回来 ----
    rollback_cfg = td_cfg.get("rollback") or {}
    turned_bad = False
    turned_bad_reason = ""
    if today.has_spend_no_conversion:
        multiple = atc_multiple(today, avg_7d)
        weak_multiple = Decimal(str(rollback_cfg.get("atc_weak_multiple", 0.8)))
        if multiple is None or multiple < weak_multiple:
            turned_bad = True
            turned_bad_reason = f"当天仍0成交，加购率只有7天的{multiple:.2f}倍" if multiple is not None else "当天仍0成交且加购率无可比基线"
    elif today.effective_roas is not None:
        bad_multiple = Decimal(str(rollback_cfg.get("bad_today_roas_multiple", 0.8)))
        if today.effective_roas < target_roas * bad_multiple:
            turned_bad = True
            turned_bad_reason = f"当天ROI {today.effective_roas:.2f}，低于目标的{bad_multiple:.1f}倍"

    if (
        not is_first_today
        and turned_bad
        and baseline is not None
        and current_budget is not None
        and current_budget > baseline * Decimal("1.001")
    ):
        back_pct = (baseline - current_budget) / current_budget
        hold = (
            f"{turned_bad_reason}，当日已调过一次，回撤到当日首次调价前的 ${baseline:.2f}"
            f"（{(back_pct*100):+.1f}%）"
        )
        reason = build_decision_reason(
            today, last_3d, avg_7d, target_roas, "intraday_rollback",
            entity_regime, account_mode, ROLLBACK_ACTION, ROLLBACK_ACTION,
            [f"当日第{len(today_rows)}次调价，日内反向修正"], hold,
        )
        return {
            "proposed_action": ROLLBACK_ACTION,
            "proposed_new_budget": baseline.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "adjustment_percentage": float(back_pct * 100),
            "reason": reason,
            "funnel_anomaly": False,
            "optimization_hint": "",
        }

    # 查动作表
    base_action = "NO_CHANGE"
    
    scene_actions = config["scene_actions"].get(scene, {})
    if scene == "scene_1_today_pass_3d_pass":
        # 场景1：当天达标且3天达标，按实体状态和账户模式查
        regime_actions = scene_actions.get(entity_regime, {})
        if isinstance(regime_actions, dict):
            base_action = regime_actions.get(account_mode, "NO_CHANGE")
        else:
            base_action = regime_actions
    elif scene in {"scene_4_today_neutral_3d_pass", "scene_5_today_below_3d_pass"}:
        # 场景4/5：当天与3天背离，按账户模式查，未配置模式档时回落到 default（当天优先）
        base_action = scene_actions.get(account_mode) or scene_actions.get("default", "NO_CHANGE")
    elif scene == "scene_8_today_below_3d_below":
        # 场景8：当天和3天都较差，按实体状态查
        base_action = scene_actions.get(entity_regime) or scene_actions.get("default", "NO_CHANGE")
    else:
        # 其他场景直接用default
        base_action = scene_actions.get("default", "NO_CHANGE")

    # 当天一分钱没花：没有当日证据，本轮不写预算（当天为主，不拿3天替当天动手）
    if td_cfg.get("skip_when_no_today_spend", True) and today.spend <= 0 and base_action not in NO_WRITE_ACTIONS:
        reason_parts.append("当天还没有花费，缺少当日证据，本轮不动")
        base_action = "NO_CHANGE"

    # 当天花了钱但一单没成，除漏斗率首轮试探外不再放量（避免"没转化还加油"）
    if today.has_spend_no_conversion and base_action in INCREASE_ACTIONS:
        reason_parts.append(f"当天0成交，本轮不再放量（{probe_note or '漏斗率未达门槛'}）")
        base_action = "NO_CHANGE"
    
    action = base_action
    
    # 学习期限制（预算≥$200 不限制，走正常规则）
    if learning_status.lower() in {"learning", "learning limited", "learning_limited"}:
        original = action
        action = learning_limited_action(action, current_budget)
        if original != action:
            budget_txt = f"预算${current_budget:.0f}<$200" if current_budget is not None else "预算<$200"
            reason_parts.append(f"{budget_txt}，学习期单次最多±10%")
        elif action not in NO_WRITE_ACTIONS and current_budget is not None and current_budget >= Decimal("200"):
            reason_parts.append("学习期但预算≥$200，不限制幅度，按正常规则执行")
    
    # RTG（老客/再营销）线：同样判断下加预算比新客小一档（新客+15% → RTG +10%）
    if rtg and action in INCREASE_ACTIONS:
        original = action
        action = downgrade_increase(action)
        if action != original:
            reason_parts.append(f"RTG（老客）线加幅比同条件新客小一档：{original}（{pct_from_action(original)*100:+.0f}%）→ {action}（{pct_from_action(action)*100:+.0f}%）")

    # 老客预算占比限制（加预算时检查）：ROI 远超目标时放宽一档，不掐掉明显赚钱的线
    max_rtg_ratio = Decimal(str(config.get("max_rtg_budget_ratio", 0.3)))
    relax_multiple = Decimal(str(config.get("max_rtg_ratio_relax_multiple", 0)))
    relax_to = Decimal(str(config.get("max_rtg_ratio_relaxed", max_rtg_ratio)))
    ratio_3d = last_3d.effective_roas
    target_for_rtg = weighted_target_roas(config, rtg_budget_ratio if rtg_budget_ratio else None)
    if (
        relax_multiple > 0
        and ratio_3d is not None
        and target_for_rtg
        and ratio_3d >= target_for_rtg * relax_multiple
        and rtg_budget_ratio <= relax_to
    ):
        max_rtg_ratio = relax_to
    if rtg and action in INCREASE_ACTIONS and rtg_budget_ratio > max_rtg_ratio:
        action = "NO_CHANGE"
        reason_parts.append(f"老客预算占比已达{rtg_budget_ratio:.1%}，超过{max_rtg_ratio:.0%}上限，不再加预算")
    
    # 冷却时间检查
    if action not in NO_WRITE_ACTIONS:
        action, cooldown_reason = check_cooldown_limits(
            entity_id=entity_id,
            action=action,
            current_budget=current_budget,
            config=config,
            history=change_history,
        )
        if cooldown_reason:
            reason_parts.append(cooldown_reason)
    
    # 最终不变/被收缩时，补一句具体原因（NO_CHANGE 也要说清为什么不动）
    hold_reason = ""
    if action != base_action or action in {"NO_CHANGE", "COOLDOWN"}:
        hold_reason = explain_hold(
            scene=scene,
            entity_regime=entity_regime,
            account_mode=account_mode,
            base_action=base_action,
            final_action=action,
            last_3d=last_3d,
            target_roas=target_roas,
            reason_parts=reason_parts,
        )
    
    # 生成详细理由
    reason = build_decision_reason(today, last_3d, avg_7d, target_roas, scene, entity_regime, account_mode, base_action, action, reason_parts, hold_reason)
    
    final_pct = pct_from_action(action)
    
    # 构建返回字典
    proposed_new_budget = None
    adjustment_percentage = 0
    if current_budget and action not in NO_WRITE_ACTIONS:
        proposed_new_budget = current_budget * (1 + final_pct)
        adjustment_percentage = float(final_pct * 100)
    
    return {
        "proposed_action": action,
        "proposed_new_budget": proposed_new_budget,
        "adjustment_percentage": adjustment_percentage,
        "reason": reason,
        "funnel_anomaly": False,
        "optimization_hint": "",
    }


SCENE_RULES: dict[str, tuple[str, str]] = {
    "scene_1_today_pass_3d_pass": ("当天达标 + 3天达标", "按实体状态×账户模式分档加预算"),
    "scene_2_today_pass_3d_neutral": ("当天达标 + 3天一般", "加预算 +15%"),
    "scene_3_today_pass_3d_below": ("当天达标 + 3天不达标", "加预算 +10%（当天达标，3天只是趋势拖累）"),
    "scene_4_today_neutral_3d_pass": ("当天一般 + 3天达标", "全部模式 +5%，放量模式 +10%，保守模式不动"),
    "scene_5_today_below_3d_pass": ("当天不达标 + 3天达标", "仅保守模式 -10%，其他模式不动"),
    "scene_6_today_neutral_3d_neutral": ("当天一般 + 3天一般", "保持不动"),
    "scene_7_today_below_3d_neutral": ("当天不达标 + 3天一般", "减预算 -15%"),
    "scene_8_today_below_3d_below": ("当天不达标 + 3天不达标", "BEAR -15%；SEVERE_BEAR -25%"),
    "scene_9_today_neutral_3d_below": ("当天一般 + 3天不达标", "保持不动（3天趋势差，不冒险）"),
}

REGIME_LABEL = {
    "BULL": "BULL（3日ROAS≥目标×1.2）",
    "HEALTHY": "HEALTHY（目标×1.0~1.2）",
    "NEUTRAL": "NEUTRAL（目标×0.8~1.0）",
    "BEAR": "BEAR（目标×0.6~0.8）",
    "SEVERE_BEAR": "SEVERE_BEAR（<目标×0.6）",
}

MODE_LABEL = {
    "aggressive": "aggressive（放量模式）",
    "normal": "normal（正常模式）",
    "conservative": "conservative（保守模式）",
}


def _delta_txt(pct: float) -> str:
    if abs(pct) < 0.5:
        return "持平"
    return f"{'↑' if pct > 0 else '↓'}{abs(pct):.0f}%"


def scene_label(scene: str) -> str:
    """场景显示名：场景3「当天达标 + 3天不达标」"""
    base = SCENE_RULES.get(scene)
    if not base:
        return ""
    num = scene.split("_")[1] if "_" in scene else scene
    return f"场景{num}「{base[0]}」"


def explain_hold(
    scene: str,
    entity_regime: str,
    account_mode: str,
    base_action: str,
    final_action: str,
    last_3d: MetricWindow,
    target_roas: Decimal,
    reason_parts: list[str],
) -> str:
    """最终不调整（或收缩）时说明原因：NO_CHANGE 也要给理由"""
    # 冷却/学习期/老客占比等硬限制优先引用具体记录
    if final_action == "COOLDOWN":
        for p in reason_parts:
            if "冷却" in p or "调过" in p or "累计" in p:
                return p
        return "触发冷却限制"
    for p in reason_parts:
        if "学习期" in p or "老客预算占比" in p:
            return p
    for p in reason_parts:
        if "RTG（老客）线" in p:
            return p
    
    roas_3d = last_3d.effective_roas
    ratio = (roas_3d / target_roas) if (roas_3d is not None and target_roas) else None
    ratio_str = f"{ratio:.2f}" if ratio is not None else "N/A"
    roas_str = last_3d.roas_text
    mode_cn = MODE_LABEL.get(account_mode, account_mode)
    
    if scene == "scene_1_today_pass_3d_pass":
        return f"3日ROAS {roas_str}（目标×{ratio_str}）未达 HEALTHY 下限（目标×1.0），场景1只对 BULL/HEALTHY 加预算，此档不动"
    if scene == "scene_3_today_pass_3d_below":
        return f"当天达标但3日ROAS {roas_str}（目标×{ratio_str}）低于目标×0.8，场景3按当天达标给 +10%，本次因上述其他限制未加"
    if scene == "scene_4_today_neutral_3d_pass":
        return f"当天一般+3天达标属短期波动，场景4按保守原则小加，当前账户为{mode_cn}，本次未加"
    if scene == "scene_5_today_below_3d_pass":
        return f"当天大幅不达标+3天达标，场景5仅保守模式减10%，当前账户为{mode_cn}，不动"
    if scene == "scene_6_today_neutral_3d_neutral":
        return "当天和3天ROAS都在目标×0.8~1.0之间，场景6规则为保持不动"
    if scene == "scene_8_today_below_3d_below":
        return f"当天和3天都不达标，但实体状态为{entity_regime}（不在BEAR/SEVERE_BEAR档），场景8不下调"
    if scene == "scene_9_today_neutral_3d_below":
        return f"当天一般但3日ROAS {roas_str}（目标×{ratio_str}）低于目标×0.8，3天趋势差，规则表该组合按保守原则保持不动"
    return f"按规则{scene_label(scene) or scene}判定不做调整"


def build_decision_reason(
    today: MetricWindow,
    last_3d: MetricWindow,
    avg_7d: MetricWindow | None,
    target_roas: Decimal,
    scene: str,
    entity_regime: str,
    account_mode: str,
    base_action: str,
    final_action: str,
    reason_parts: list[str],
    hold_reason: str = "",
) -> str:
    """构建详细的决策理由：数据 → 命中规则 → 基础动作 → 最终动作与幅度"""
    parts = []
    
    # 1. 当日数据（含ATC/Checkout对比7天）
    today_roas_str = today.roas_text
    today_line = f"【当日】花费${today.spend:.0f}，ROI {today_roas_str}，购买{today.purchase:.0f}单"
    if avg_7d is not None:
        today_atc = today.atc_rate
        today_checkout = today.checkout_rate
        if today_atc is not None and avg_7d.atc_rate and avg_7d.atc_rate > 0:
            atc_change = (today_atc - avg_7d.atc_rate) / avg_7d.atc_rate * 100
            today_line += f"；ATC率{today_atc*100:.1f}%（较7天{_delta_txt(float(atc_change))}）"
        if today_checkout is not None and avg_7d.checkout_rate and avg_7d.checkout_rate > 0:
            checkout_change = (today_checkout - avg_7d.checkout_rate) / avg_7d.checkout_rate * 100
            today_line += f"；Checkout率{today_checkout*100:.1f}%（较7天{_delta_txt(float(checkout_change))}）"
    parts.append(today_line)
    
    # 2. 3天数据（带目标倍数）
    last_3d_roas_text = last_3d.effective_roas
    if last_3d_roas_text is not None and target_roas:
        ratio = last_3d_roas_text / target_roas
        parts.append(f"【3日】花费${last_3d.spend:.0f}，ROI {last_3d.roas_text}，购买{last_3d.purchase:.0f}单（目标{target_roas:.2f}，为目标的{ratio:.2f}倍）")
    else:
        parts.append(f"【3日】花费${last_3d.spend:.0f}，ROI {last_3d.roas_text}，购买{last_3d.purchase:.0f}单")
    
    # 3. 7天数据
    if avg_7d is not None:
        avg_7d_roas_str = avg_7d.roas_text
        parts.append(f"【7日】花费${avg_7d.spend:.0f}，ROI {avg_7d_roas_str}，购买{avg_7d.purchase:.0f}单")
    
    # 4. 命中规则（核心）：场景 + 实体状态 + 账户模式 → 查表结果
    if scene in SCENE_RULES:
        scene_def, scene_rule = SCENE_RULES[scene]
        rule_line = f"{scene_label(scene)} + 实体{REGIME_LABEL.get(entity_regime, entity_regime)} + 账户{MODE_LABEL.get(account_mode, account_mode)}"
        base_pct = pct_from_action(base_action)
        if base_action in NO_WRITE_ACTIONS:
            rule_line += f"；该场景规则：{scene_rule} → 基础动作 NO_CHANGE（+0%）"
        else:
            rule_line += f"；该场景规则：{scene_rule} → 基础动作 {base_action}（{base_pct*100:+.0f}%）"
        parts.append(f"【命中规则】{rule_line}")
    else:
        scene_name = {
            "brand": "Brand账户规则（不参与自动调价）",
            "data_insufficient": "数据不足规则（3天花费<$240）",
            "data_error": "数据异常规则（3天ROAS不可用）",
            "regime_error": "实体状态异常",
            "today_zero_conversion_probe": "当天0成交、加购率不低于历史的漏斗准入规则（当日首轮试探放量5%~10%）",
            "intraday_rollback": "当日转差的日内回滚规则（收回当日第一次加的预算）",
        }.get(scene, scene)
        parts.append(f"【命中规则】{scene_name}")
    
    # 5. 动作：基础 → 最终，说清最终幅度和收缩/放大原因
    base_pct = pct_from_action(base_action)
    final_pct = pct_from_action(final_action)
    if final_action in NO_WRITE_ACTIONS:
        if final_action == "COOLDOWN":
            action_str = f"COOLDOWN（{final_pct*100:+.0f}%，冷却期不调整）：{hold_reason or '触发冷却限制'}"
        elif final_action == "NO_CHANGE":
            action_str = f"NO_CHANGE（+0%，不调整）：{hold_reason or '按规则保持不动'}"
        elif final_action in {"DATA_INSUFFICIENT", "DATA_ERROR"}:
            action_str = f"{final_action}（+0%，不调整，数据保护）：{hold_reason or ('；'.join(reason_parts) if reason_parts else '')}"
        else:
            action_str = f"{final_action}（不调整）"
    elif final_action == ROLLBACK_ACTION:
        action_str = f"ROLLBACK：{hold_reason or '收回当日第一次加的预算，回到调价前水平'}"
    elif base_action != final_action:
        action_str = f"基础 {base_action}（{base_pct*100:+.0f}%）→ 最终 {final_action}（{final_pct*100:+.0f}%）：{hold_reason or '受限制条件约束收缩'}"
    else:
        action_str = f"基础 {base_action}（{base_pct*100:+.0f}%）→ 最终 {final_action}（{final_pct*100:+.0f}%）（未收缩/未放大）"
    parts.append(f"【动作】{action_str}")
    
    # 6. 其他原因/补充（去掉已在【动作】里引用过的原因，避免重复）
    if reason_parts:
        extras = [p for p in reason_parts if p != hold_reason]
        if extras:
            parts.append("【补充】" + "；".join(extras))
    
    return "；".join(parts)
