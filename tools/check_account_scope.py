# -*- coding: utf-8 -*-
"""只读校验：用真实账户级数据算一遍「全账户60%+本账户40%」的账户模式，不写表、不发消息。"""
from decimal import Decimal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skills.budget_manager import analyzer, rules


def main() -> None:
    config = rules.load_config()
    config = analyzer.load_rules_from_bitable(config)
    api = analyzer.MetaMarketingAPI(analyzer.META_ACCESS_TOKEN)
    provider = analyzer.MetaDataProvider(api)

    accounts = [a for a in analyzer.ACCOUNT_CONFIGS if a.account_type == config["performance_account_type"]]
    rows = {}
    for acc in accounts:
        meta = provider.get_account_meta(acc)
        r3 = provider.get_insights(acc, "account", "last_3_complete_days", meta=meta)[0]
        rt = provider.get_insights(acc, "account", "today", meta=meta)[0]
        rows[acc.account_id] = {
            "name": acc.name,
            "3d": r3,
            "today": rt,
            "3d_window": analyzer.metric_window(r3),
            "today_window": analyzer.metric_window(rt),
        }

    all_3d = analyzer.merge_windows([r["3d_window"] for r in rows.values()])
    all_today = analyzer.merge_windows([r["today_window"] for r in rows.values()])
    print(f"[全账户合并] 3天 ROAS {all_3d.effective_roas} / spend ${all_3d.spend} | 今天 ROAS {all_today.effective_roas} / spend ${all_today.spend} / clicks {all_today.clicks}")

    for acc_id, row in rows.items():
        w3, wt = row["3d_window"], row["today_window"]
        mode, reason = analyzer.account_regime_from_records(
            row["3d"], row["today"], w3, wt, False, config,
            global_scope={"3d": all_3d, "today": all_today},
        )
        mode_self, _ = analyzer.account_regime_from_records(row["3d"], row["today"], w3, wt, False, config)
        print(f"\n[{row['name']}] 3天 {w3.effective_roas}／今天 {wt.effective_roas}（{wt.clicks} clicks）")
        print(f"  仅本账户 → {mode_self}｜全账户加权 → {mode}")
        print(f"  {reason}")


if __name__ == "__main__":
    main()
