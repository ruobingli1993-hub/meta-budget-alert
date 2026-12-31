from __future__ import annotations

import unittest
from decimal import Decimal

from skills.budget_manager import rules


def window(spend: str, purchase: str, value: str, atc: str = "0", checkout: str = "0", clicks: str = "0") -> rules.MetricWindow:
    return rules.MetricWindow(
        spend=Decimal(spend),
        purchase=Decimal(purchase),
        purchase_value=Decimal(value),
        atc=Decimal(atc),
        checkout=Decimal(checkout),
        clicks=Decimal(clicks),
        impressions=Decimal("10000"),
    )


CONFIG = rules.load_config()


def evaluate(today: rules.MetricWindow, last_3d: rules.MetricWindow, avg_7d: rules.MetricWindow | None = None, history=None, budget: str = "100", rtg: bool = False, ctx: list | None = None, mode: str = "normal"):
    return rules.evaluate_entity(
        entity_id="e1",
        entity_name="Jelenew-Test",
        entity_level="Campaign",
        budget_model="CBO",
        rtg=rtg,
        account_mode=mode,
        last_3d=last_3d,
        today=today,
        avg_7d=avg_7d,
        current_budget=Decimal(budget),
        learning_status="ACTIVE",
        config=CONFIG,
        rtg_budget_ratio=0,
        change_history=history or [],
    )


def day_record(old_budget: str, new_budget: str, pct: str) -> dict:
    return {
        "entity_id": "e1",
        "date": rules.today_local().isoformat(),
        "created_at": "2026-01-01T09:00:00",
        "old_budget": old_budget,
        "new_budget": new_budget,
        "adjustment_pct": pct,
    }


class TodayDominantRulesTest(unittest.TestCase):
    """当天表现主导：好就放、差就收、0成交看加购率、日内可回撤"""

    def test_today_pass_but_3d_below_now_increases(self) -> None:
        # 当天 ROI 3.0（目标2.0），3天 ROI 1.0（不达标）→ 场景3，旧规则不动，现应 +10%
        today = window("80", "10", "240")
        last_3d = window("600", "10", "600")
        out = evaluate(today, last_3d)
        self.assertEqual(out["proposed_action"], "INCREASE_10")
        self.assertEqual(Decimal(str(out["proposed_new_budget"])), Decimal("110.00"))

    def test_today_below_but_3d_pass_holds_in_normal(self) -> None:
        # 当天 ROI 1.0、3天 ROI 2.4 → 场景5：normal 模式 hold，只有保守模式才 -10%
        today = window("300", "5", "300")
        last_3d = window("600", "20", "1440")
        out = evaluate(today, last_3d)
        self.assertEqual(out["proposed_action"], "NO_CHANGE")

    def test_today_below_but_3d_pass_decreases_in_conservative(self) -> None:
        # 场景5 仅保守模式 -10%
        today = window("300", "5", "300")
        last_3d = window("600", "20", "1440")
        out = evaluate(today, last_3d, mode="conservative")
        self.assertEqual(out["proposed_action"], "DECREASE_10")

    def test_zero_conversion_with_good_atc_probes_10(self) -> None:
        # 当天花$60、0成交，加购率 3%（7天 2%）→ 1.5倍，首轮 +10%
        today = window("60", "0", "0", atc="3", checkout="1", clicks="100")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="5", clicks="700")
        out = evaluate(today, last_3d, avg_7d)
        self.assertEqual(out["proposed_action"], "INCREASE_10")
        self.assertIn("加购率", out["reason"])

    def test_zero_conversion_with_slightly_better_atc_does_not_increase(self) -> None:
        # 加购率 2.1% vs 7天 2% → 1.05倍，未达1.2倍门槛，不放量（A4 不通过）
        today = window("60", "0", "0", atc="2.1", checkout="1", clicks="100")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="5", clicks="700")
        out = evaluate(today, last_3d, avg_7d)
        self.assertNotIn("INCREASE", out["proposed_action"])

    def test_zero_conversion_with_atc_1_3_probes_5(self) -> None:
        # 加购率 2.6% vs 7天 2% → 1.3倍，过1.2门槛但不到1.5，只给 +5%
        today = window("60", "0", "0", atc="2.6", checkout="1", clicks="100")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="5", clicks="700")
        out = evaluate(today, last_3d, avg_7d)
        self.assertEqual(out["proposed_action"], "INCREASE_5")

    def test_zero_conversion_with_low_clicks_does_not_probe(self) -> None:
        # 加购率再好，当天只有 20 clicks（<30）→ 样本不足，不放量
        today = window("12", "0", "0", atc="0.8", checkout="0.2", clicks="20")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="5", clicks="700")
        out = evaluate(today, last_3d, avg_7d)
        self.assertNotIn("INCREASE", out["proposed_action"])
        self.assertIn("点击", out["reason"])

    def test_zero_conversion_with_good_atc_but_weak_checkout_caps_at_5(self) -> None:
        # 加购率 1.5倍，但结账率只有7天的 0.2倍 → 漏斗中间断了，只 +5%
        today = window("60", "0", "0", atc="3", checkout="0.2", clicks="100")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="10", clicks="700")
        out = evaluate(today, last_3d, avg_7d)
        self.assertEqual(out["proposed_action"], "INCREASE_5")

    def test_zero_conversion_with_bad_atc_does_not_increase(self) -> None:
        # 加购率 0.5% vs 7天 2% → 0.25倍，首轮不放量
        today = window("60", "0", "0", atc="0.5", checkout="0", clicks="100")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="5", clicks="700")
        out = evaluate(today, last_3d, avg_7d)
        self.assertNotIn("INCREASE", out["proposed_action"])

    def test_zero_conversion_never_increases_after_first_adjustment(self) -> None:
        # 当日已加过一次，仍0成交、加购率仍好 → 不再加
        today = window("60", "0", "0", atc="3", checkout="1", clicks="100")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="5", clicks="700")
        out = evaluate(today, last_3d, avg_7d, history=[day_record("100", "110", "0.10")])
        self.assertNotIn("INCREASE", out["proposed_action"])

    def test_turned_bad_rolls_back_to_morning_budget(self) -> None:
        # 当日第一次 +10% 到 110，第二次当天 0 成交且加购率0.3倍 → 回撤到 100
        today = window("120", "0", "0", atc="0.6", checkout="0", clicks="100")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="5", clicks="700")
        out = evaluate(today, last_3d, avg_7d, history=[day_record("100", "110", "0.10")], budget="110")
        self.assertEqual(out["proposed_action"], "ROLLBACK")
        self.assertEqual(Decimal(str(out["proposed_new_budget"])), Decimal("100.00"))
        self.assertLess(out["adjustment_percentage"], 0)

    def test_turned_bad_rolls_back_when_today_roas_weak(self) -> None:
        # 当天有成交但 ROI 1.0（目标2.0的0.5倍）→ 回撤
        today = window("200", "5", "200", atc="4", checkout="1", clicks="120")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="5", clicks="700")
        out = evaluate(today, last_3d, avg_7d, history=[day_record("100", "115", "0.15")], budget="115")
        self.assertEqual(out["proposed_action"], "ROLLBACK")
        self.assertEqual(Decimal(str(out["proposed_new_budget"])), Decimal("100.00"))

    def test_no_rollback_when_budget_already_back(self) -> None:
        # 已经回撤到原预算，不重复回撤
        today = window("120", "0", "0", atc="0.6", checkout="0", clicks="100")
        last_3d = window("600", "12", "1200")
        avg_7d = window("1400", "28", "2800", atc="14", checkout="5", clicks="700")
        out = evaluate(today, last_3d, avg_7d, history=[day_record("100", "110", "0.10")], budget="100")
        self.assertNotEqual(out["proposed_action"], "ROLLBACK")


class AccountModeScopeTest(unittest.TestCase):
    """账户模式：时间加权（当天60%）+ 空间加权（全账户60% + 本账户40%）"""

    def test_all_accounts_strong_pulls_mode_to_aggressive(self) -> None:
        # 本账户 3天/当天都是 1.8（自身看是 normal），全账户 3天3.2／当天3.5
        # → 全账户加权3.38×0.6 + 本账户1.8×0.4 = 2.75 ≥ 2.58 → aggressive
        mode, reason = rules.account_mode_from_roas(
            Decimal("1.8"),
            CONFIG,
            self_today_roas=Decimal("1.8"),
            self_today_clicks=Decimal("100"),
            all_3d_roas=Decimal("3.2"),
            all_today_roas=Decimal("3.5"),
            all_today_clicks=Decimal("300"),
        )
        self.assertEqual(mode, "aggressive")
        self.assertIn("全账户", reason)

    def test_low_clicks_falls_back_to_3d_roas(self) -> None:
        # 当天只有 10 clicks，即使当天ROAS很高也不参与，退回3天
        mode, reason = rules.account_mode_from_roas(
            Decimal("2.0"),
            CONFIG,
            self_today_roas=Decimal("5.0"),
            self_today_clicks=Decimal("10"),
            all_3d_roas=Decimal("2.0"),
            all_today_roas=Decimal("5.0"),
            all_today_clicks=Decimal("10"),
        )
        self.assertEqual(mode, "normal")
        self.assertIn("clicks", reason)


if __name__ == "__main__":
    unittest.main()
