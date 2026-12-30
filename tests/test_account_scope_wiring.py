from __future__ import annotations

import unittest
from decimal import Decimal
from types import SimpleNamespace

from skills.budget_manager import analyzer, rules


def win(spend: str, value: str, clicks: str, purchase: str = "1", atc: str = "0", checkout: str = "0") -> rules.MetricWindow:
    return rules.MetricWindow(
        spend=Decimal(spend),
        purchase=Decimal(purchase),
        purchase_value=Decimal(value),
        atc=Decimal(atc),
        checkout=Decimal(checkout),
        clicks=Decimal(clicks),
        impressions=Decimal("10000"),
    )


def record(roas: str, spend: str, value: str) -> SimpleNamespace:
    """只提供 account_regime_from_records 用到的字段"""
    return SimpleNamespace(
        data_status="SUCCESS",
        spend=Decimal(spend),
        purchase_value=Decimal(value),
        roas=Decimal(roas),
    )


CONFIG = rules.load_config()


class AccountScopeWiringTest(unittest.TestCase):
    def test_merge_windows_sums_counts(self) -> None:
        merged = analyzer.merge_windows([
            win("100", "200", "100", purchase="4", atc="10", checkout="3"),
            win("300", "600", "200", purchase="8", atc="30", checkout="9"),
        ])
        self.assertEqual(merged.spend, Decimal("400"))
        self.assertEqual(merged.purchase_value, Decimal("800"))
        self.assertEqual(merged.clicks, Decimal("300"))
        self.assertEqual(merged.atc, Decimal("40"))
        self.assertEqual(merged.checkout, Decimal("12"))
        # ROAS 按合并后总额算：800/400 = 2.0
        self.assertEqual(merged.effective_roas, Decimal("2.0"))

    def test_account_regime_uses_global_scope(self) -> None:
        # 本账户 3天 ROAS 1.8（自身看是 normal）
        self_3d = record("1.8", "1000", "1800")
        self_today = record("1.8", "200", "360")
        self_3d_w = win("1000", "1800", "800", purchase="20")
        self_today_w = win("200", "360", "150", purchase="4")
        # 全账户合并后很强：3天 3.2、当天 3.5
        global_scope = {
            "3d": win("3000", "9600", "2400", purchase="60"),
            "today": win("600", "2100", "450", purchase="10"),
        }
        mode, reason = analyzer.account_regime_from_records(
            self_3d, self_today, self_3d_w, self_today_w, False, CONFIG, global_scope=global_scope
        )
        self.assertEqual(mode, "aggressive")
        self.assertIn("全账户", reason)

    def test_account_regime_without_global_scope_stays_self_based(self) -> None:
        self_3d = record("1.8", "1000", "1800")
        self_today = record("1.8", "200", "360")
        self_3d_w = win("1000", "1800", "800", purchase="20")
        self_today_w = win("200", "360", "150", purchase="4")
        mode, reason = analyzer.account_regime_from_records(
            self_3d, self_today, self_3d_w, self_today_w, False, CONFIG
        )
        self.assertEqual(mode, "normal")
        self.assertNotIn("全账户", reason)


if __name__ == "__main__":
    unittest.main()
