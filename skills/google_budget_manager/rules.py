"""Google 调价规则引擎（与 Meta 同构，叠加回归系数）。

与 Meta 的大面逻辑一致：
- **当天表现占最大权重**：场景表按「当天是否达标」优先分层；当天好但不放量的情况不再出现。
- 三段模式只影响「幅度档位」，不决定加还是减：放量档加得多、保守档加得少。
- 样本保护 / 冷却 / 地板 沿用原口径。

Google 独有：
- **回归系数动态折算门槛**：窗口门槛 = 7天目标 × 读数(Dn)/读数(D7)，由
  `regression.py` 从「延迟系数看板」取最近 7 天中位数；当天系数约 0.7–0.9，
  即当天门槛明显低于 1.35（旧版写死 1/1.44）。
- **14 天窗口参与**：放量必须 14 天不拖后腿（<0.95 倍门槛封顶 +10%，<0.85 倍不放量）；
  控量时若 14 天达标，则降一档（长期好、近期回落先 hold 观察），避免把长期达标线砍掉。
"""
from __future__ import annotations

import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from . import regression
from .models import CampaignMetrics, WindowMetrics

SKILL_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SKILL_DIR / "config.json"

NO_WRITE_ACTIONS = {"NO_CHANGE", "DATA_INSUFFICIENT", "DATA_ERROR", "MANUAL_REVIEW", "COOLDOWN"}

INCREASE_ACTIONS = {
    "INCREASE_25": Decimal("0.25"),
    "INCREASE_20": Decimal("0.20"),
    "INCREASE_15": Decimal("0.15"),
    "INCREASE_10": Decimal("0.10"),
    "INCREASE_5": Decimal("0.05"),
}
DECREASE_ACTIONS = {
    "DECREASE_25": Decimal("-0.25"),
    "DECREASE_20": Decimal("-0.20"),
    "DECREASE_15": Decimal("-0.15"),
    "DECREASE_10": Decimal("-0.10"),
}
_INC_ORDER = ["INCREASE_5", "INCREASE_10", "INCREASE_15", "INCREASE_20", "INCREASE_25"]
_DEC_ORDER = ["DECREASE_10", "DECREASE_15", "DECREASE_20", "DECREASE_25"]

_CENT = Decimal("0.01")


def load_config(path: Path | None = None) -> dict[str, Any]:
    cfg_path = path or CONFIG_PATH
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def window_factors(config: dict[str, Any]) -> dict[str, Decimal]:
    """静态回退系数（无回归缓存时使用）：当天 1/1.44、3天 1.3/1.44、7天 1、14天 1.6/1.44。"""
    f3 = Decimal(str(config.get("delay_factor_3", "1.3")))
    f7 = Decimal(str(config.get("delay_factor_7", "1.44")))
    return {
        "today": Decimal("1") / f7,
        "d3": f3 / f7,
        "d7": Decimal("1"),
        "d14": Decimal(str(config.get("delay_factor_14", "1.6"))) / f7,
    }


def dynamic_window_factors(config: dict[str, Any], cache: dict[str, Any] | None = None) -> dict[str, Decimal]:
    """优先用看板回归系数；缓存缺失/过旧时回退静态系数。"""
    payload = cache or regression.load_factors()
    factors = payload.get("factors") or {}
    if payload.get("stale") or not factors.get("today"):
        return window_factors(config)
    return {k: Decimal(str(factors.get(k, window_factors(config)[k]))) for k in ("today", "d3", "d7", "d14")}


def threshold(target: Decimal | None, factor: Decimal) -> Decimal | None:
    if target is None or target <= 0:
        return None
    return target * factor


def _pass(roas: Decimal | None, thr: Decimal | None) -> bool:
    if thr is None:
        return False
    return roas is not None and roas >= thr


def _ratio(roas: Decimal | None, thr: Decimal | None) -> Decimal:
    if roas is None or thr is None or thr <= 0:
        return Decimal("0")
    return roas / thr


def action_pct(action: str) -> Decimal:
    if action in INCREASE_ACTIONS:
        return INCREASE_ACTIONS[action]
    if action in DECREASE_ACTIONS:
        return DECREASE_ACTIONS[action]
    return Decimal("0")


def propose_budget(current: Decimal | None, action: str, floor: Decimal) -> Decimal | None:
    if current is None:
        return None
    pct = action_pct(action)
    new_budget = current * (Decimal("1") + pct)
    if new_budget < floor:
        new_budget = floor
    return new_budget.quantize(_CENT, rounding=ROUND_HALF_UP)


def check_sample(window: WindowMetrics, config: dict[str, Any]) -> bool:
    min_spend = Decimal(str(config.get("sample_protection", {}).get("last_3d_spend_min", 240)))
    return window.spend >= min_spend


def _tier(ratio: Decimal, ladder: list) -> str:
    """ladder 形如 [[1.5, 25], [1.3, 20], ...]；返回 INCREASE_xx 动作名。"""
    for limit, pct in ladder:
        if ratio >= Decimal(str(limit)):
            return f"INCREASE_{int(pct)}"
    pct = ladder[-1][1]
    return f"INCREASE_{int(pct)}" if pct else "NO_CHANGE"


def _shift(action: str, steps: int) -> str:
    """在放量/控量档位序列上移动 steps 档（正=加得更多 / 减得更多）。"""
    if action in INCREASE_ACTIONS:
        i = _INC_ORDER.index(action) if action in _INC_ORDER else 1
        return _INC_ORDER[max(0, min(len(_INC_ORDER) - 1, i + steps))]
    if action in DECREASE_ACTIONS:
        i = _DEC_ORDER.index(action) if action in _DEC_ORDER else 0
        return _DEC_ORDER[max(0, min(len(_DEC_ORDER) - 1, i + steps))]
    return action


def decide(
    metrics: CampaignMetrics,
    config: dict[str, Any],
    cooldown_state: dict[str, Any] | None = None,
    factors: dict[str, Decimal] | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """对单个 campaign 出影子建议决策。"""
    cooldown_state = cooldown_state or {}
    floor = Decimal(str(config.get("budget_floor_usd", 80)))
    f = factors or dynamic_window_factors(config)
    mode = mode or "normal"
    target = metrics.target_roas
    thr_today = threshold(target, f["today"])
    thr_d3 = threshold(target, f["d3"])
    thr_d7 = threshold(target, f["d7"])
    thr_d14 = threshold(target, f["d14"])

    today, d3, d7, d14 = metrics.today, metrics.d3, metrics.d7, metrics.d14

    def _fmt(v: Decimal | None) -> str:
        return "N/A" if v is None else f"{v:.2f}"

    def _hold(rule: str, reason: str, action: str = "NO_CHANGE") -> dict[str, Any]:
        return {
            "action": action,
            "proposed_new_budget": None,
            "adjustment_percentage": "0",
            "proposed_target_roas": None,
            "adjust_target_roas": False,
            "cooldown_status": "CLEAR",
            "matched_rule": rule,
            "reason": reason,
        }

    # 1) 口径外类型：只记花费，一期不判断
    if not metrics.within_scope:
        return _hold("out_of_scope", f"口径外类型 {metrics.channel_type}，一期只记花费、不参与调价判断。")

    # 2) 自有标签闸门：未打自有标签（jelenew）且非 MAI 的 campaign 不动预算
    mau = bool(getattr(metrics, "is_mai", False))
    own_labels = {str(x).lower() for x in config.get("own_label_names", ["jelenew"])}
    label_names = {str(x).lower() for x in metrics.labels}
    if not mau and own_labels.isdisjoint(label_names):
        return _hold("third_party_managed", "未打自有标签（jelenew），非我方直管 campaign，本期不参与调价。")

    # 3) 品牌线开关
    if metrics.is_brand and not config.get("brand_adjustable", False):
        return _hold("brand_observe", "品牌线观察开关关闭，本期只观察、不调价。")

    today_ok = _pass(today.roas, thr_today)
    d3_ok = _pass(d3.roas, thr_d3)
    d7_ok = _pass(d7.roas, thr_d7)

    # 4) 样本保护（沿用原口径：3 天花费门槛；样本薄只放行 7/3 双达标的 +10%）
    if not check_sample(d3, config):
        if d7_ok and d3_ok:
            return {
                "action": "INCREASE_10",
                "proposed_new_budget": propose_budget(metrics.current_budget, "INCREASE_10", floor),
                "adjustment_percentage": "10.0",
                "proposed_target_roas": None,
                "adjust_target_roas": False,
                "cooldown_status": "CLEAR",
                "matched_rule": "sample_thin_increase",
                "reason": (
                    f"近 3 天花费 ${d3.spend:.2f} < 门槛，样本不足；但 7 天 ROAS {_fmt(d7.roas)}、"
                    f"3 天 ROAS {_fmt(d3.roas)} 达标，保守放量 +10%。"
                ),
            }
        return _hold(
            "sample_protection",
            f"近 3 天花费 ${d3.spend:.2f} 低于样本门槛，暂不判断调价；3 天 ROAS {_fmt(d3.roas)}。",
            action="DATA_INSUFFICIENT",
        )

    # 5) 冷却
    if cooldown_state.get("active"):
        return {
            "action": "COOLDOWN",
            "proposed_new_budget": None,
            "adjustment_percentage": "0",
            "proposed_target_roas": None,
            "adjust_target_roas": False,
            "cooldown_status": "ACTIVE",
            "matched_rule": "cooldown",
            "reason": cooldown_state.get("reason", "命中冷却限制，本期不调整。"),
        }

    r_t = _ratio(today.roas, thr_today)
    r_7 = _ratio(d7.roas, thr_d7)
    r_14 = _ratio(d14.roas, thr_d14) if d14.spend > 0 else Decimal("1")

    snap = (
        f"当天 ROAS {_fmt(today.roas)}（门槛 {_fmt(thr_today)}，{r_t:.2f}×）｜"
        f"3天 {_fmt(d3.roas)}（门槛 {_fmt(thr_d3)}）｜"
        f"7天 {_fmt(d7.roas)}（门槛 {_fmt(thr_d7)}）｜"
        f"14天 {_fmt(d14.roas)}（门槛 {_fmt(thr_d14)}，{r_14:.2f}×）"
    )

    ladder_cfg = config.get("increase_ladders", {})
    ladder = ladder_cfg.get(mode) or ladder_cfg.get("normal") or [[1.5, 25], [1.3, 20], [1.15, 15], [1.0, 10]]

    # 6) 场景表：当天优先（与 Meta 同构，把 3 天换成了 Google 的 7 天主目标）
    if r_t >= Decimal("1.0") and r_7 >= Decimal("1.0"):
        action = _tier(r_7, ladder)
        rule, why = "scene1_today_7d_pass", "当天与 7 天双达标，按 7 天倍数放量"
    elif r_t >= Decimal("1.0"):
        action = config.get("scene2_action", "INCREASE_15")
        rule, why = "scene2_today_pass_7d_weak", "当天达标、7 天偏弱，当天占主导先放量"
    elif r_t >= Decimal("0.85") and r_7 >= Decimal("1.0"):
        action = "INCREASE_10"
        rule, why = "scene3_today_neutral_7d_pass", "当天一般但 7 天达标，小加 +10%"
    elif r_t >= Decimal("0.85"):
        scene4 = config.get("scene4_actions", {"default": "INCREASE_5", "aggressive": "INCREASE_10", "conservative": "NO_CHANGE"})
        action = scene4.get(mode, scene4.get("default", "INCREASE_5"))
        rule, why = "scene4_today_neutral_7d_weak", "当天一般、7 天偏弱，试探性小加"
    elif r_t >= Decimal("0.60") and r_7 >= Decimal("1.0"):
        scene5 = config.get("scene5_actions", {"default": "NO_CHANGE", "conservative": "DECREASE_10"})
        action = scene5.get(mode, scene5.get("default", "NO_CHANGE"))
        rule, why = "scene5_today_weak_7d_pass", "当天偏弱但 7 天达标，维持不动（保守档才小幅控量）"
    elif r_t >= Decimal("0.60"):
        action = "DECREASE_15"
        rule, why = "scene6_both_weak", "当天与 7 天同时偏弱，控量"
    elif r_7 >= Decimal("1.0"):
        action = "NO_CHANGE"
        rule, why = "scene7_today_bad_7d_pass", "当天极差但 7 天达标，维持观察"
    else:
        severe = r_7 < Decimal("0.80")
        action = "DECREASE_25" if severe else "DECREASE_15"
        rule = "scene8_severe" if severe else "scene8_both_bad"
        why = "当天与 7 天严重不达标，深度控量" if severe else "当天与 7 天双差，控量"

    notes = []

    # 7) 14 天闸门：长期不达标不放量；长期勉强则封顶 +10%
    if action in INCREASE_ACTIONS:
        if r_14 < Decimal("0.85"):
            action = "NO_CHANGE"
            notes.append(f"14 天只有 {r_14:.2f}× 门槛，长期未达标，本次不放量")
        elif r_14 < Decimal("0.95") and action_pct(action) > Decimal("0.10"):
            action = "INCREASE_10"
            notes.append(f"14 天仅 {r_14:.2f}× 门槛，放量封顶 +10%")
    # 8) 14 天达标时，控量降一档（长期好、近期回落先 hold 观察）
    elif action in DECREASE_ACTIONS and r_14 >= Decimal("1.0"):
        lighter = _shift(action, -1)
        if lighter in INCREASE_ACTIONS:
            lighter = "NO_CHANGE"
        notes.append(f"14 天 {r_14:.2f}× 达标，控量降一档（{action} → {lighter}）")
        action = lighter
    elif action in DECREASE_ACTIONS and r_7 < Decimal("0.80") and r_14 < Decimal("0.90"):
        action = _shift(action, 1)
        notes.append("7 天与 14 天同时明显缺口，控量加深一档")

    new_budget = propose_budget(metrics.current_budget, action, floor)

    # 9) 地板反弹保护
    blocked_floor = False
    if action in DECREASE_ACTIONS and metrics.current_budget is not None:
        if new_budget is None or new_budget >= metrics.current_budget:
            blocked_floor = True
            action = "NO_CHANGE"
            new_budget = metrics.current_budget

    pct = action_pct(action)
    parts = [snap, f"场景 {rule}：{why}"]
    if action in INCREASE_ACTIONS:
        parts.append(f"建议放量 {abs(pct) * 100:.0f}%（模式 {mode}）")
        if new_budget is not None and new_budget == floor:
            parts.append("预算触 $80 地板")
    elif action in DECREASE_ACTIONS:
        parts.append(f"建议控量 {abs(pct) * 100:.0f}%")
        if new_budget is not None and new_budget == floor:
            parts.append("建议预算已触 $80 地板")
    elif blocked_floor:
        parts.append("预算已近 $80 地板，无法再下调，保持不变")
    else:
        parts.append("本期保持预算不动")
    parts.extend(notes)

    return {
        "action": action,
        "proposed_new_budget": new_budget,
        "adjustment_percentage": str((pct * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)),
        "proposed_target_roas": None,
        "adjust_target_roas": False,
        "cooldown_status": "CLEAR",
        "matched_rule": rule,
        "reason": "；".join(parts),
    }
