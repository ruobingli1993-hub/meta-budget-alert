"""Google 调价模块数据模型。

与 Meta `budget_manager` 平级、独立，复用「场景表 + 模式只调档位」的思路，
但窗口是 Google 的当天 / 3天 / 7天 / 14天，并带回归系数折算。
影子阶段只出建议对象，不调用任何 Google Ads 写操作。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal


def _roas(value: Decimal, spend: Decimal) -> Decimal | None:
    if spend is None or spend <= 0:
        return None
    if value is None or value <= 0:
        return Decimal("0")
    return value / spend


@dataclass(frozen=True)
class WindowMetrics:
    """单个窗口（当天 / 近 3 天 / 近 7 天 / 近 14 天）的 campaign 级指标。"""

    spend: Decimal = Decimal("0")
    conversions: Decimal = Decimal("0")
    conversion_value: Decimal = Decimal("0")
    clicks: Decimal = Decimal("0")
    atc: Decimal = Decimal("0")  # 加购次数（GA4 add_to_cart）

    @property
    def roas(self) -> Decimal | None:
        return _roas(self.conversion_value, self.spend)


@dataclass(frozen=True)
class CampaignMetrics:
    """campaign 级四窗口数据 + 账户/出价/标签元信息（只读自 Google Ads）。"""

    account_id: str
    account_name: str
    campaign_id: str
    campaign_name: str
    channel_type: str
    is_brand: bool
    within_scope: bool
    bidding_strategy_type: str
    current_budget: Decimal | None
    budget_resource: str
    target_roas: Decimal | None
    labels: tuple[str, ...] = ()
    today: WindowMetrics = field(default_factory=WindowMetrics)
    d3: WindowMetrics = field(default_factory=WindowMetrics)
    d7: WindowMetrics = field(default_factory=WindowMetrics)
    d14: WindowMetrics = field(default_factory=WindowMetrics)
    is_mai: bool = False
    atc_rate_latest: Decimal | None = None   # 最近一个有加购数据的日期：加购次数 / 点击
    atc_rate_base: Decimal | None = None     # 此前 6 天基线
    atc_scope: str = "none"                  # campaign / none（只有 campaign 级参与否决）
    atc_ref_latest: Decimal | None = None    # 账户级加购率，仅作参考展示
    atc_ref_base: Decimal | None = None


@dataclass
class GoogleRecommendation:
    """一条 Google 影子调价建议，字段对齐飞书审批表可写列。"""

    account_id: str
    account_name: str
    campaign_id: str
    campaign_name: str
    channel_type: str
    is_brand: bool
    within_scope: bool
    bidding_strategy_type: str
    current_budget: str | None
    budget_resource: str
    proposed_action: str
    proposed_new_budget: str | None
    adjustment_percentage: str
    target_roas_current: str | None
    proposed_target_roas: str | None
    adjust_target_roas: bool
    cooldown_status: str
    reason: str
    matched_rule: str
    # 四窗口快照
    today_spend: str = "N/A"
    today_purchase: str = "N/A"
    today_purchase_value: str = "N/A"
    today_roas: str | None = None
    last_3d_spend: str = "N/A"
    last_3d_purchase: str = "N/A"
    last_3d_purchase_value: str = "N/A"
    last_3d_roas: str | None = None
    last_7d_spend: str = "N/A"
    last_7d_purchase: str = "N/A"
    last_7d_purchase_value: str = "N/A"
    last_7d_roas: str | None = None
    last_14d_spend: str = "N/A"
    last_14d_purchase: str = "N/A"
    last_14d_purchase_value: str = "N/A"
    last_14d_roas: str | None = None
    # MAI 分流与对照
    management: str = "自有"
    mai_verdict: str = ""
    mai_detail: str = ""
    mai_pct: str = ""
    # 固定来源标记（写审批表「来源」列）
    source: str = "Google"
    api_result: str = "SUCCESS"
