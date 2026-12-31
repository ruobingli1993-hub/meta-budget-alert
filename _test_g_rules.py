"""Google 规则单测：当天主导 + 3/7 天各一票、回归系数门槛单调、14 天闸门、样本薄封顶、MAI 闸门。"""
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from skills.google_budget_manager import regression, rules
from skills.google_budget_manager.models import CampaignMetrics, WindowMetrics

cfg = rules.load_config()

# 2026-12-31 刷新：读数单调化后 D1=D3=0.835 / D7=0.975 / D14=1.216
FACTORS = {
    "today": Decimal("0.8564"),
    "d3": Decimal("0.8564"),
    "d7": Decimal("1"),
    "d14": Decimal("1.2472"),
}


def w(spend, value):
    return WindowMetrics(spend=Decimal(str(spend)), conversions=Decimal("1"), conversion_value=Decimal(str(value)))


def mk(today, d3, d7, d14, target="1.2", is_brand=False, within=True, budget="500", labels=("jelenew",), is_mai=False,
       atc_latest=None, atc_base=None):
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
        atc_rate_latest=Decimal(str(atc_latest)) if atc_latest is not None else None,
        atc_rate_base=Decimal(str(atc_base)) if atc_base is not None else None,
        atc_scope="campaign" if atc_latest is not None else "none",
    )


cases = [
    # 当天 + 3/7 天全达标、7 天 1.58× → 按 7 天倍数 +20
    ("today_pass_support2", mk(w(100, 130), w(300, 420), w(700, 1330), w(1400, 2800)), "INCREASE_20"),
    # 全崩、7 天只有 0.42× → -25
    ("severe_all", mk(w(50, 25), w(300, 210), w(700, 350), w(1400, 700)), "DECREASE_25"),
    # 样本薄（3 天 $100）但全达标 → 放量封顶 +10（不再判数据不足）
    ("thin_cap", mk(w(100, 130), w(100, 140), w(700, 1330), w(1400, 2800)), "INCREASE_10"),
    # 品牌线放开：四窗口等效达标 → +10
    ("brand_equal", mk(w(50, 300), w(300, 1800), w(700, 4200), w(1400, 11000), is_brand=True, target="6.0"), "INCREASE_10"),
    ("out_of_scope", mk(w(50, 60), w(300, 360), w(700, 840), w(1400, 1680), within=False), "NO_CHANGE"),
    # 当天达标、3 天转弱但 7 天达标 → +15（怕趋势转坏，比双达标降一档）
    ("today_pass_7d_only", mk(w(50, 60), w(300, 300), w(700, 917), w(1400, 2100)), "INCREASE_15"),
    # 当天达标、3 天达标、7 天弱（延迟还没回来）→ +10
    ("today_pass_3d_only", mk(w(50, 60), w(300, 360), w(700, 560), w(1400, 2100)), "INCREASE_10"),
    # 当天一般（0.9× 门槛）+ 双票 → +10
    ("today_neutral_support2", mk(w(50, 46.2), w(300, 360), w(700, 980), w(1400, 1960)), "INCREASE_10"),
    # 当天一般 + 仅一票 → +5
    ("today_neutral_support1", mk(w(50, 46.2), w(300, 360), w(700, 630), w(1400, 2300)), "INCREASE_5"),
    # 当天偏弱但 3/7 天达标 → hold 不动
    ("today_weak_supported", mk(w(50, 35), w(300, 360), w(700, 980), w(1400, 1960)), "NO_CHANGE"),
    # 当天偏弱、3/7 都弱 → -10，14 天也差 → 加深到 -15
    ("today_weak_no_support", mk(w(50, 35), w(300, 240), w(700, 630), w(1400, 1300)), "DECREASE_15"),
    # 当天极差但 3/7 天达标 → hold
    ("today_severe_supported", mk(w(50, 20), w(300, 360), w(700, 980), w(1400, 1960)), "NO_CHANGE"),
    ("floor_rebound", mk(w(50, 25), w(300, 210), w(700, 350), w(1400, 700), budget="20"), "NO_CHANGE"),
    ("third_party", mk(w(100, 130), w(300, 420), w(700, 1330), w(1400, 2800), labels=()), "NO_CHANGE"),
    # 实体加购率没走弱（1.2×）→ 本该 -25 的改成 hold
    ("atc_hold", mk(w(50, 25), w(300, 210), w(700, 350), w(1400, 700), atc_latest="0.012", atc_base="0.010"), "NO_CHANGE"),
    # 加购率同步走弱（0.5×）→ 按原幅度继续减
    ("atc_weak_keep_cut", mk(w(50, 25), w(300, 210), w(700, 350), w(1400, 700), atc_latest="0.005", atc_base="0.010"), "DECREASE_25"),
    # 加购率轻度走弱（0.85×）→ 控量减轻一档
    ("atc_soft", mk(w(50, 25), w(300, 210), w(700, 350), w(1400, 700), atc_latest="0.0085", atc_base="0.010"), "DECREASE_20"),
    # MAI 标签（无 jelenew）也参与判断
    ("mai_branch", mk(w(100, 130), w(300, 420), w(700, 1330), w(1400, 2800), labels=("mai",), is_mai=True), "INCREASE_20"),
]

ok = True
for label, m, expected in cases:
    d = rules.decide(m, cfg, factors=FACTORS)
    status = "PASS" if d["action"] == expected else "FAIL"
    if d["action"] != expected:
        ok = False
    print(f"[{status}] {label}: {d['action']} (expected {expected}) | {d['reason']}")

# 回归系数：公式 + 单调化（D1 读数不得高于 D3）
f = regression.factors_from_readings({"today": 0.9, "d3": 0.8, "d7": 1.0, "d14": 1.2})
assert f["today"] == 0.9 and f["d14"] == 1.2, f
rows = [
    {"fields": {"延迟天数": "当天(D1)", "2026-12-29 读数": 0.9, "2026-12-29 样本数": 3}},
    {"fields": {"延迟天数": "D3", "2026-12-29 读数": 0.8, "2026-12-29 样本数": 3}},
    {"fields": {"延迟天数": "D7", "2026-12-29 读数": 0.95, "2026-12-29 样本数": 3}},
    {"fields": {"延迟天数": "D14", "2026-12-29 读数": 1.2, "2026-12-29 样本数": 3}},
]
calc = regression.compute_readings(rows)
assert calc["readings"]["d3"] >= calc["readings"]["today"], calc
fac = regression.factors_from_readings(calc["readings"])
assert fac["today"] <= fac["d3"] <= fac["d7"] <= fac["d14"], fac
print("[PASS] regression_factors_monotone", calc["readings"], fac)

print("\nALL PASS" if ok else "\nHAS FAILURE")
sys.exit(0 if ok else 1)
