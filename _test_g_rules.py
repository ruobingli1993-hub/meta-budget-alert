"""Google 规则单测：场景表（当天优先）、回归系数门槛、14 天闸门、MAI 闸门、地板保护。"""
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from skills.google_budget_manager import rules
from skills.google_budget_manager.models import CampaignMetrics, WindowMetrics

cfg = rules.load_config()

# 用真实看板算出的系数（2026-12-31 刷新）：当天 0.856 / 3天 0.848 / 7天 1 / 14天 1.247
FACTORS = {
    "today": Decimal("0.8564"),
    "d3": Decimal("0.8482"),
    "d7": Decimal("1"),
    "d14": Decimal("1.2472"),
}


def w(spend, value):
    return WindowMetrics(spend=Decimal(str(spend)), conversions=Decimal("1"), conversion_value=Decimal(str(value)))


def mk(today, d3, d7, d14, target="1.2", is_brand=False, within=True, budget="500", labels=("jelenew",), is_mai=False):
    return CampaignMetrics(
        account_id="8385977843",
        account_name="jelenew-Q&M",
        campaign_id="111",
        campaign_name="NonBrand-S",
        channel_type="SEARCH",
        is_brand=is_brand,
        within_scope=within,
        bidding_strategy_type="MAXIMIZE_ROAS",
        current_budget=Decimal(budget),
        budget_resource="",
        target_roas=Decimal(target) if within else None,
        labels=tuple(labels),
        today=today,
        d3=d3,
        d7=d7,
        d14=d14,
        is_mai=is_mai,
    )


cases = []

# 1 三窗口 + 14 天全达标、7 天 1.58× → 场景1 放量（normal 档 1.5× 给 +20）
cases.append(("scene1_strong", mk(w(100, 130), w(300, 420), w(700, 1330), w(1400, 2800)), "INCREASE_20"))
# 2 当天/7天/14天同时崩 → 场景8 深度控量 -25
cases.append(("scene8_weak", mk(w(50, 25), w(300, 210), w(700, 350), w(1400, 700)), "DECREASE_25"))
# 3 样本不足（3天花费 100 < 240）且 7 天不达标 → DATA_INSUFFICIENT
cases.append(("sample_insufficient", mk(w(50, 60), w(100, 80), w(300, 300), w(600, 600)), "DATA_INSUFFICIENT"))
# 3b 样本薄但 7/3 双达标 → +10
cases.append(("sample_thin_increase", mk(w(50, 60), w(100, 120), w(300, 360), w(600, 720)), "INCREASE_10"))
# 4 品牌线放开：四窗口等效达标（14 天读数高，门槛也高）→ 场景1 +10
cases.append(("brand_scene1", mk(w(50, 300), w(300, 1800), w(700, 4200), w(1400, 11000), is_brand=True, target="6.0"), "INCREASE_10"))
# 5 口径外
cases.append(("out_of_scope", mk(w(50, 60), w(300, 360), w(700, 840), w(1400, 1680), within=False), "NO_CHANGE"))
# 6 当天达标、7 天偏弱、14 天仍在线 → 场景2 +15（当天占主导）
cases.append(("scene2_today_pass_7d_weak", mk(w(50, 60), w(300, 300), w(700, 700), w(1400, 2000)), "INCREASE_15"))
# 7 当天一般（0.9× 门槛）、7 天好、14 天略低 → 场景3 +10（14 天封顶）
cases.append(("scene3_neutral_7d_pass", mk(w(50, 46.2), w(300, 360), w(700, 980), w(1400, 1960)), "INCREASE_10"))
# 8 当天偏弱、7 天好 → 场景5 不动（符合"当天没转化但长期好 hold"）
cases.append(("scene5_weak_7d_pass", mk(w(50, 35), w(300, 360), w(700, 980), w(1400, 1960)), "NO_CHANGE"))
# 9 预算已近地板，控量托底 → 不动
cases.append(("floor_rebound", mk(w(50, 25), w(300, 210), w(700, 350), w(1400, 700), budget="75"), "NO_CHANGE"))
# 10 无自有标签且非 MAI → 不动（不进表）
cases.append(("third_party", mk(w(100, 130), w(300, 420), w(700, 1330), w(1400, 2800), labels=()), "NO_CHANGE"))
# 11 MAI 标签（无 jelenew）→ 仍参与判断
cases.append(("mai_branch", mk(w(100, 130), w(300, 420), w(700, 1330), w(1400, 2800), labels=("mai",), is_mai=True), "INCREASE_20"))

ok = True
for label, m, expected in cases:
    d = rules.decide(m, cfg, factors=FACTORS)
    status = "PASS" if d["action"] == expected else "FAIL"
    if d["action"] != expected:
        ok = False
    print(f"[{status}] {label}: {d['action']} (expected {expected}) | {d['reason']}")

# 回归系数：公式与回退
from skills.google_budget_manager import regression

f = regression.factors_from_readings({"today": 0.8, "d3": 0.9, "d7": 1.0, "d14": 1.2})
assert f["today"] == 0.8 and f["d14"] == 1.2, f
print("[PASS] regression_factors_formula")

print("\nALL PASS" if ok else "\nHAS FAILURE")
sys.exit(0 if ok else 1)
