from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# 冷却规则必须按"广告账户所在时区的今天"判断：Meta 的当日/3日窗口都是账户时区，
# 用北京时间切日会把同一个美国自然日的多次调价拆到两天，单日次数/累计幅度上限就失效。
CST = timezone(timedelta(hours=8))


def today_local(tz_name: str | None = None) -> date:
    if tz_name:
        try:
            return datetime.now(ZoneInfo(tz_name)).date()
        except Exception:
            pass
    return datetime.now(CST).date()


def history_date(record: dict[str, Any], tz_name: str | None = None) -> date | None:
    """把一条调价历史换算成账户时区的自然日"""
    ts = record.get("_ts")
    if ts and tz_name:
        try:
            return datetime.fromtimestamp(int(ts) / 1000, ZoneInfo(tz_name)).date()
        except Exception:
            pass
    try:
        return date.fromisoformat(str(record.get("date", "")))
    except (ValueError, TypeError):
        return None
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
}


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


def determine_account_mode(total_roas: Decimal | None, config: dict[str, Any]) -> str:
    """判断总账户模式：aggressive / normal / conservative"""
    if total_roas is None:
        return "normal"
    weighted_target = Decimal(str(config["weighted_target_roas"]))
    aggressive_threshold = weighted_target * Decimal(str(config["auto_mode_thresholds"]["aggressive_above_weighted_pct"]))
    conservative_threshold = weighted_target * Decimal(str(config["auto_mode_thresholds"]["conservative_below_weighted_pct"]))
    if total_roas >= aggressive_threshold:
        return "aggressive"
    if total_roas <= conservative_threshold:
        return "conservative"
    return "normal"


DEFAULT_REGIME_BANDS: list[tuple[str, float | None]] = [
    ("Good", 1.2),
    ("OK", 0.8),
    ("Low", 0.6),
    ("Critical", None),
]


def parse_regime_bands(text: str) -> list[tuple[str, float | None]] | None:
    """解析「状态分档」单元格，格式：Good:>=1.2 | OK:>=0.8 | Low:>=0.6 | Critical:<0.6
    约定：从高到低排列、只写下界，最后一段用 < 表示没有下界。
    支持全角冒号/≥/＜。任何一段解析不出来就返回 None，由调用方保留默认值（宁可不改也不乱改）。
    """
    try:
        normalized = (
            str(text)
            .replace("：", ":")
            .replace("≥", ">=")
            .replace("＞", ">")
            .replace("＜", "<")
            .replace("×", "")
            .replace("｜", "|")
            .replace("O K", "OK")
        )
        bands: list[tuple[str, float | None]] = []
        for segment in normalized.split("|"):
            segment = segment.strip()
            if not segment:
                continue
            name, _, condition = segment.partition(":")
            name = name.strip()
            condition = condition.strip()
            if not name or any(ch.isdigit() or ch in "><=." for ch in name):
                return None
            digits = "".join(ch for ch in condition if ch.isdigit() or ch == ".")
            if condition.startswith("<"):
                bands.append((name, None))
                continue
            if not digits:
                return None
            bands.append((name, float(digits)))
        if len(bands) < 2:
            return None
        if bands[-1][1] is not None:
            return None
        values = [value for _, value in bands[:-1]]
        if any(value is None for value in values):
            return None
        if any(values[i] <= values[i + 1] for i in range(len(values) - 1)):
            return None
        return bands
    except Exception:
        return None


def regime_bands(config: dict[str, Any]) -> list[tuple[str, float | None]]:
    raw = config.get("regime_bands")
    if isinstance(raw, list) and raw:
        try:
            return [(str(name), (float(value) if value is not None else None)) for name, value in raw]
        except (TypeError, ValueError):
            pass
    return DEFAULT_REGIME_BANDS


def _band_span(lower: float | None, upper: float | None) -> str:
    if lower is None and upper is not None:
        return f"（<目标×{upper:g}）"
    if lower is not None and upper is None:
        return f"（≥目标×{lower:g}）"
    if lower is not None and upper is not None:
        return f"（目标×{lower:g}~{upper:g}）"
    return ""


def determine_entity_regime(roas_3d: Decimal | None, target_roas: Decimal, config: dict[str, Any]) -> tuple[str, str]:
    """判断实体状态：Good / OK / Low / Critical，按 3 天 ROAS 相对目标的倍数分档（看表内「状态分档」）"""
    if roas_3d is None:
        return "DATA_INSUFFICIENT", "3天ROAS不可用"

    bands = regime_bands(config)
    ratio = roas_3d / target_roas if target_roas else Decimal("0")
    for index, (name, lower) in enumerate(bands):
        upper = bands[index - 1][1] if index > 0 else None
        if lower is not None and ratio < Decimal(str(lower)):
            continue
        span = _band_span(lower, upper)
        return name, f"3天ROAS {roas_3d:.2f}（目标{target_roas:.2f}的{ratio:.2f}倍）落在{name}档{span}"

    return bands[-1][0], f"3天ROAS {roas_3d:.2f}（目标{target_roas:.2f}的{ratio:.2f}倍）"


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

    last_3d_roas = last_3d.roas
    today_roas = today.roas
    if last_3d_roas is None:
        return "DATA_INSUFFICIENT", "Last 3 complete days ROAS is unavailable; account regime cannot be classified."

    if not has_today_sample(today, config):
        return "NEUTRAL", "Today sample is insufficient; account direction needs observation."

    if today_roas is None:
        return "DATA_ERROR", "Today purchase value or ROAS is unavailable."

    if last_3d_roas >= Decimal("4.0") and today_roas >= Decimal("3.0") and last_3d.purchase >= Decimal("3") and not funnel_anomaly:
        return "BULL", "Account 3D and today ROAS are both clearly above target."
    if last_3d_roas >= Decimal("3.0"):
        return "HEALTHY", "Last 3 complete days ROAS reached target."
    if last_3d_roas >= Decimal("2.5"):
        return "NEUTRAL", "Last 3 complete days ROAS is neutral."
    if last_3d_roas < Decimal("2.0") and today_roas < Decimal("2.0"):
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


def adjust_action_by_mode(action: str, mode: str) -> str:
    """根据模式调整动作档位
    aggressive: 放量大一档，缩量小一档
    conservative: 放量小一档，缩量大一档
    """
    if mode == "normal" or action not in INCREASE_ACTIONS and action not in DECREASE_ACTIONS:
        return action
    
    increase_order = ["INCREASE_10", "INCREASE_15", "INCREASE_20", "INCREASE_25"]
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


_MODE_STEP_INCREASE = ["INCREASE_10", "INCREASE_15", "INCREASE_20", "INCREASE_25"]
_MODE_STEP_DECREASE = ["DECREASE_10", "DECREASE_15", "DECREASE_20", "DECREASE_25"]


def apply_mode_step(action: str, account_mode: str) -> str:
    """模式只做一档(5%)的方向修正：放量=加得更多/减得更少，保守=加得更少/减得更多。"""
    if action in _MODE_STEP_INCREASE:
        i = _MODE_STEP_INCREASE.index(action)
        if account_mode == "aggressive":
            return _MODE_STEP_INCREASE[min(i + 1, len(_MODE_STEP_INCREASE) - 1)]
        if account_mode == "conservative":
            return _MODE_STEP_INCREASE[max(i - 1, 0)]
    elif action in _MODE_STEP_DECREASE:
        i = _MODE_STEP_DECREASE.index(action)
        if account_mode == "aggressive":
            return _MODE_STEP_DECREASE[max(i - 1, 0)]
        if account_mode == "conservative":
            return _MODE_STEP_DECREASE[min(i + 1, len(_MODE_STEP_DECREASE) - 1)]
    return action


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


def get_entity_today_changes(
    entity_id: str,
    history: list[dict[str, Any]],
    tz_name: str | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """获取某个实体"账户时区今天"的调整记录"""
    day = today or today_local(tz_name)
    return [
        r for r in history
        if r.get("entity_id") == entity_id and history_date(r, tz_name) == day
    ]


def get_entity_recent_changes(
    entity_id: str,
    history: list[dict[str, Any]],
    days: int = 7,
    tz_name: str | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """获取某个实体最近几天（账户时区）的调整记录"""
    cutoff = (today or today_local(tz_name)) - timedelta(days=days)
    result = []
    for r in history:
        if r.get("entity_id") != entity_id:
            continue
        r_date = history_date(r, tz_name)
        if r_date and r_date >= cutoff:
            result.append(r)
    return result


def check_cooldown_limits(
    entity_id: str,
    action: str,
    current_budget: Decimal | None,
    config: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
    tz_name: str | None = None,
    today: date | None = None,
) -> tuple[str, str]:
    """检查冷却时间限制，返回(最终动作, 原因)"""
    if action in NO_WRITE_ACTIONS:
        return action, ""
    
    cooldown_config = config.get("cooldown", {})
    if history is None:
        history = load_change_history(config)
    
    # 1. 单日最多调2次
    max_per_day = cooldown_config.get("max_adjustments_per_day", 2)
    day = today or today_local(tz_name)
    today_changes = get_entity_today_changes(entity_id, history, tz_name=tz_name, today=day)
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
    recent_changes = get_entity_recent_changes(
        entity_id, history, days=max_same_direction + cooldown_days, tz_name=tz_name, today=day
    )
    
    # 按天分组，计算每天的净调整幅度
    from collections import defaultdict
    daily_net = defaultdict(Decimal)
    for r in recent_changes:
        d = history_date(r, tz_name)
        r_date = d.isoformat() if d else ""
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
            days_since_last = (day - last_change_date).days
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
    account_timezone: str | None = None,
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
    
    # 数据不够检查
    if not has_last_3d_sample(last_3d, config):
        reason = build_decision_reason(today, last_3d, avg_7d, Decimal("0"), "data_insufficient", "DATA_INSUFFICIENT", account_mode, "NO_CHANGE", "DATA_INSUFFICIENT", [], "3天花费不足$240，样本不够")
        return {
            "proposed_action": "DATA_INSUFFICIENT",
            "proposed_new_budget": current_budget,
            "adjustment_percentage": 0,
            "reason": reason,
            "funnel_anomaly": False,
            "optimization_hint": "",
        }
    
    if last_3d.roas is None:
        reason = build_decision_reason(today, last_3d, avg_7d, Decimal("0"), "data_error", "DATA_ERROR", account_mode, "NO_CHANGE", "DATA_ERROR", [], "3天ROAS不可用，无法判断实体状态")
        return {
            "proposed_action": "DATA_ERROR",
            "proposed_new_budget": current_budget,
            "adjustment_percentage": 0,
            "reason": reason,
            "funnel_anomaly": False,
            "optimization_hint": "",
        }
    
    # 确定目标ROAS（新客2.0，老客2.5）
    target_roas = Decimal(str(config["target_roas_rtg"])) if rtg else Decimal(str(config["target_roas_non_rtg"]))
    
    # 判断实体状态
    entity_regime, regime_reason = determine_entity_regime(last_3d.roas, target_roas, config)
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
    
    # 当天还没有成交数据（早间扫描常见）：3日数据只用来判断是否需要下调，不用来支撑加预算
    today_missing = today.roas is None
    today_no_purchase = today.purchase is None or today.purchase <= 0
    effective_today_roas = today.roas if today.roas is not None else last_3d.roas
    
    # 判断场景
    scene, scene_reason = determine_scene(effective_today_roas, last_3d.roas, target_roas)
    if today_no_purchase:
        reason_parts.append(f"当天无成交（购买0单），3日ROAS {last_3d.roas:.2f} 仅用于判断是否下调，不作为加预算依据")
    elif today_missing:
        reason_parts.append(f"当天暂无ROAS数据，按3日ROAS {last_3d.roas:.2f} 参考判定")
    
    # 查动作表
    base_action = "NO_CHANGE"
    
    scene_actions = config["scene_actions"].get(scene, {})
    scene_base_action = "NO_CHANGE"
    if scene == "scene_1_today_pass_3d_pass":
        # 场景1：当天达标且3天达标，实体状态定基础档，模式再加减一档
        regime_actions = scene_actions.get(entity_regime, {})
        if isinstance(regime_actions, dict):
            scene_base_action = regime_actions.get("normal") or regime_actions.get(account_mode, "NO_CHANGE")
        else:
            scene_base_action = regime_actions or "NO_CHANGE"
    elif scene in {"scene_4_today_neutral_3d_pass", "scene_5_today_below_3d_pass"}:
        # 场景4/5 是"只有某个模式才动手"的开关，不叠模式步进
        base_action = scene_actions.get(account_mode, "NO_CHANGE")
        scene_base_action = base_action
    elif scene == "scene_8_today_below_3d_below":
        # 场景8：当天和3天都较差，实体状态（Low/Critical）定基础档，模式再加减一档
        scene_base_action = scene_actions.get(entity_regime, "NO_CHANGE")
    else:
        # 其他场景用default做基础档
        scene_base_action = scene_actions.get("default", "NO_CHANGE")
    
    if scene in {"scene_4_today_neutral_3d_pass", "scene_5_today_below_3d_pass"}:
        base_action = scene_base_action
    else:
        base_action = apply_mode_step(scene_base_action, account_mode)
    
    action = base_action
    if base_action != scene_base_action:
        step_txt = "加大一档" if account_mode == "aggressive" else "减小一档"
        reason_parts.append(f"{MODE_LABEL.get(account_mode, account_mode)}在场景基础档{scene_base_action}上{step_txt}到{base_action}")
    
    # 硬护栏：当天无成交不加预算（3日数据不能替代当天的放量依据）
    if today_no_purchase and action in INCREASE_ACTIONS:
        action = "NO_CHANGE"
        reason_parts.append("当天无成交（购买0单），本档加预算被拦下，等当天出单再考虑放量")
    
    # 学习期限制（预算≥$200 不限制，走正常规则）
    if learning_status.lower() in {"learning", "learning limited", "learning_limited"}:
        original = action
        action = learning_limited_action(action, current_budget)
        if original != action:
            budget_txt = f"预算${current_budget:.0f}<$200" if current_budget is not None else "预算<$200"
            reason_parts.append(f"{budget_txt}，学习期单次最多±10%")
        elif action not in NO_WRITE_ACTIONS and current_budget is not None and current_budget >= Decimal("200"):
            reason_parts.append("学习期但预算≥$200，不限制幅度，按正常规则执行")
    
    # 老客预算占比限制（加预算时检查）
    max_rtg_ratio = config.get("max_rtg_budget_ratio", 0.3)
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
            tz_name=account_timezone,
        )
        if cooldown_reason:
            reason_parts.append(cooldown_reason)
    
    # 最低日预算地板：下调不得低于地板；能降就降到底板为止，已经在地板上就保持不动
    floor = Decimal(str(config.get("budget_floor_usd", 0) or 0))
    floor_target: Decimal | None = None
    if action in DECREASE_ACTIONS and current_budget is not None and floor > 0:
        target_budget = current_budget * (1 + pct_from_action(action))
        if current_budget <= floor:
            action = "NO_CHANGE"
            reason_parts.append(f"当前预算${current_budget:.2f}已在地板${floor:.0f}及以下，不再下调")
        elif target_budget < floor:
            floor_target = floor
            actual_pct = (floor / current_budget - 1) * 100
            reason_parts.append(
                f"本档下调后${target_budget:.2f}低于最低日预算地板${floor:.0f}，只降到地板${floor:.0f}（实际{actual_pct:.1f}%）"
            )
    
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
    if floor_target is not None and current_budget:
        final_pct = floor_target / current_budget - 1
    
    # 构建返回字典
    proposed_new_budget = None
    adjustment_percentage = 0
    if current_budget and action not in NO_WRITE_ACTIONS:
        if floor_target is not None:
            proposed_new_budget = floor_target.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            proposed_new_budget = current_budget * (1 + final_pct)
        adjustment_percentage = round(float(final_pct * 100), 2)
    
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
    "scene_2_today_pass_3d_neutral": ("当天达标 + 3天一般", "加预算 +10%"),
    "scene_3_today_pass_3d_below": ("当天达标 + 3天不达标", "保持不动"),
    "scene_4_today_neutral_3d_pass": ("当天一般 + 3天达标", "仅放量模式 +10%，其他模式不动"),
    "scene_5_today_below_3d_pass": ("当天不达标 + 3天达标", "仅保守模式 -10%，其他模式不动"),
    "scene_6_today_neutral_3d_neutral": ("当天一般 + 3天一般", "保持不动"),
    "scene_7_today_below_3d_neutral": ("当天不达标 + 3天一般", "减预算 -10%"),
    "scene_8_today_below_3d_below": ("当天不达标 + 3天不达标", "Low -15%；Critical -25%"),
    "scene_9_today_neutral_3d_below": ("当天一般 + 3天不达标", "保持不动（3天趋势差，不冒险）"),
}

REGIME_LABEL = {
    "Good": "Good（3日ROAS≥目标×1.2）",
    "OK": "OK（目标×0.8~1.2）",
    "Low": "Low（目标×0.6~0.8）",
    "Critical": "Critical（<目标×0.6）",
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
    # 当天无成交拦加预算：这条最具体，优先说明
    for p in reason_parts:
        if "本档加预算被拦下" in p:
            return p
    # 地板保护：说明为什么不再下调
    for p in reason_parts:
        if "地板" in p:
            return p
    # 冷却/学习期/老客占比等硬限制优先引用具体记录
    if final_action == "COOLDOWN":
        for p in reason_parts:
            if "冷却" in p or "调过" in p or "累计" in p:
                return p
        return "触发冷却限制"
    for p in reason_parts:
        if "学习期" in p or "老客预算占比" in p:
            return p
    
    roas_3d = last_3d.roas
    ratio = (roas_3d / target_roas) if (roas_3d is not None and target_roas) else None
    ratio_str = f"{ratio:.2f}" if ratio is not None else "N/A"
    roas_str = f"{roas_3d:.2f}" if roas_3d is not None else "N/A"
    mode_cn = MODE_LABEL.get(account_mode, account_mode)
    
    if scene == "scene_1_today_pass_3d_pass":
        return f"3日ROAS {roas_str}（目标×{ratio_str}）未达 OK 下限（目标×0.8），场景1只对 Good/OK 加预算，此档不动"
    if scene == "scene_3_today_pass_3d_below":
        return f"当天达标但3日ROAS {roas_str}（目标×{ratio_str}）低于目标×0.8，3天趋势差，场景3规则为保持不动"
    if scene == "scene_4_today_neutral_3d_pass":
        return f"当天一般+3天达标属短期波动，场景4仅放量模式才加10%，当前账户为{mode_cn}，不动"
    if scene == "scene_5_today_below_3d_pass":
        return f"当天大幅不达标+3天达标，场景5仅保守模式减10%，当前账户为{mode_cn}，不动"
    if scene == "scene_6_today_neutral_3d_neutral":
        return "当天和3天ROAS都在目标×0.8~1.0之间，场景6规则为保持不动"
    if scene == "scene_8_today_below_3d_below":
        return f"当天和3天都不达标，但实体状态为{entity_regime}（不在Low/Critical档），场景8不下调"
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
    today_roas_str = f"{today.roas:.2f}" if today.roas is not None else "N/A"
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
    if last_3d.roas is not None and target_roas:
        ratio = last_3d.roas / target_roas
        parts.append(f"【3日】花费${last_3d.spend:.0f}，ROI {last_3d.roas:.2f}，购买{last_3d.purchase:.0f}单（目标{target_roas:.2f}，为目标的{ratio:.2f}倍）")
    else:
        parts.append(f"【3日】花费${last_3d.spend:.0f}，ROI N/A，购买{last_3d.purchase:.0f}单")
    
    # 3. 7天数据
    if avg_7d is not None:
        avg_7d_roas_str = f"{avg_7d.roas:.2f}" if avg_7d.roas is not None else "N/A"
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
