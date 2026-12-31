# Google 预算调价独立模块（设计草案）

> 状态：草案，规则参数待用户拍板后再写执行代码。
> 与 Meta 模块 `skills/budget_manager` **平级、规则独立**，不复用 Meta 的 RTG / regime / 场景动作体系。
> 创建：2026-11-13

## 1. 模块定位与阶段

- G0 只读日报：`google_daily_report.py` 已上线（4 档飞书定时 dispatch，只发只读日报，不发调价卡片）。
- G2 影子建议：只拉数、出调价建议、写审批表，**不碰账户预算/出价**。
- 审批执行：用户在飞书同意后，才调用 Google Ads 写操作改 Campaign 日预算；逐项授权。
- 安全红线：默认只读；任何预算 / 出价 / 暂停 / 创建写操作，必须先明确授权。

## 2. 与 Meta 模块的结构差异（为什么要拆开写）

| 维度 | Meta（budget_manager） | Google（本模块，草案） |
|---|---|---|
| 分层 | RTG × 非 RTG + regime（BULL/HEALTHY/NEUTRAL/BEAR/SEVERE_BEAR） | 品牌 / 非品牌 × 渠道（SEARCH / SHOPPING / PERFORMANCE_MAX） |
| 目标 ROAS | 加权 2.15；RTG 2.5；非 RTG 2.0 | 非品牌 1.20；品牌 6.00 |
| 达标门槛 | regime 百分比阈值 | 目标 × 延迟因子：当天 ÷1.44、3 天 ×1.3/1.44、7 天 ×1 |
| 可写对象 | 账户 / Campaign 预算 | 初期仅 Campaign 日预算（出价 / tROAS 属后续阶段） |
| 动作档位 | ±10 / 15 / 20 / 25% 固定档 | 待定 |
| 样本保护 | 近 3 天花费 ≥ $240；样本薄但 7 天+3 天双达标 → 固定 +10% 保守放量，不达标仍 `DATA_INSUFFICIENT` 不动不减 | 已落地（双平台对齐） |
| 冷却 | 单日 2 次 / 累计 ±30% / 连续 3 天同向冷却 2 天 | 待定 |
| 不调价对象 | Brand 账户 | Cycling-1（5188331105）养户：只报花费，不参与 ROI 判断与调价 |

## 3. 已定口径（来自现有代码）

- 账户：
  - `8385977843` jelenew-Q&M：指标账户，参与判断。
  - `5188331105` Jelenew Cycling-1：养户，仅报花费，不报转化、不参与 ROI 判断与调价。
- 渠道 / 品牌判定：Campaign name 含 `brand` 且类型为 SEARCH → 品牌；SEARCH / SHOPPING / PMAX 且非 brand → 非品牌；其余类型口径外，只记花费不判断。
- 目标 ROAS：非品牌 **1.20**，品牌 **6.00**。
- 延迟因子：当天 `1/1.44`、3 天 `1.3/1.44`、7 天 `1`。历史文档另列 14 天 1.6、30 天 1.81，当前代码未使用，是否纳入待确认。
- 账户时区：LA（America/Los_Angeles），日报取数日期按 LA 自然日。
- 当前判断窗口：当天 / 近 3 天 / 近 7 天。

## 4. 已定决策（2026-11-13 用户拍板）

| 编号 | 决策点 | 结论 |
|---|---|---|
| 1 | 调价对象 | **Campaign 日预算 + tROAS 目标一起调**，不单调预算。技术约束：tROAS 只能作用于已采用 tROAS / Maximize ROAS 出价方式的 campaign；用其他出价方式的 campaign 一期先只调预算，执行前核查出价方式。 |
| 2 | 加减幅档位 | 沿用 Meta 档位：**±10 / 15 / 20 / 25%**（预算百分比；tROAS 幅度一期同档百分比，待影子数据验证后再校准）。 |
| 3 | 预算上限 / 地板 | 上限 **$3,500**，**两账户合计**（合计当前预算 ≥3500 即停止所有放量建议，只拦加、不拦减）；地板 **$80** 为单 Campaign 下限。**预算合计口径：按 `campaign_budget.resource_name` 去重求和**——Google 一个共享预算可挂多个 campaign，逐条 campaign 累加会重复计数（实测 87 campaign 逐条 $6,551，去重 42 个预算后 $1,928.52）。 |
| 4 | 样本保护 + 冷却 | **沿用 Meta**：近 3 天花费 ≥ $240 才进判断；**样本薄例外**：3 天花费不足但 7 天+3 天 ROAS 双达标，固定 +10% 保守放量（`sample_thin_increase`），不达标仍不动、不减。冷却三件套——单日最多 2 次、累计幅度 ±30%、连续 3 天同向后冷却 2 天（冷却数据源尚未接入）。 |
| 5 | 审批载体 | **复用 Meta 那张调价审批表**，新增「来源」字段区分 Meta / Google；不新建独立表。**写表范围：仅两类不进表**——① 未打自有标签、属代理运营（`third_party_managed`）；② 口径外渠道（`out_of_scope`）。其余经过规则判断的条目（放量 / 控量 / NO_CHANGE / 样本不足 / 冷却 / 品牌搜索）都进表留档。 |
| 6 | 口径外渠道 | **DEMAND_GEN / VIDEO / DISPLAY** 等上层、中层广告一期**不参与 ROI 调价**，**不进审批表**，也不计入卡片整体 ROAS 汇总与 cap；这类广告后续按独立逻辑另行设计，不套搜索/购物/PMax 的 ROAS 档位。 |

## 4b. 未决项（一期先按保守默认，后续可改）

- 辅助漏斗信号（CTR / CPC / 加购 / 结账）：一期**不参与**建议修正，只看 ROAS 与花费。
- 判断窗口：一期**当天 / 近 3 天 / 近 7 天**，不纳入 14 / 30 天。
- 执行失败：**不自动重试**，与 Meta 一致。
- 品牌线（Brand·SEARCH）：**参与调价**，复用同套窗口/样本/冷却/档位规则，目标 ROAS 用品牌值 6.0；样本薄但双达标同样走 +10% 放行，不达标仍 DATA_INSUFFICIENT。

## 5. 建议落地步骤（每步独立验收）

1. 规则参数定稿（第 4 节）→ 建 `config.json` + `rules.py`，先做影子建议（只读拉数 + 出建议，不写账户）。
2. 建议写飞书审批表（复用 Meta 表，加「来源」列）+ 群卡片。
3. 审批同意后执行器（Google Ads mutate：Campaign 日预算 + 适用 campaign 的 tROAS），先影子对账，确认无误再放开写。

## 6. 现状备注

- 当前 `google-ads>=24.0.0,<36.0.0` 已在 `requirements.txt`，只读查询已通；写操作封装尚不存在。
- `google_mcp_server.py` 与 `google_daily_report.py` 均为只读，不含任何预算 / 关停 / 创建写操作。
- 现有只读查询只取 cost / conversions / conversion_value；调价模块还需补取 Campaign 日预算、`bidding_strategy_type`、当前目标 ROAS 等字段。tROAS 可适用的出价方式枚举，执行前用 GAQL 核实，不在配置里硬猜。
- Google 自动调价在规则定稿前保持只读日报形态。

## 7. 影子规则映射草案（待影子数据校准；保守默认）

判定对象：非品牌 campaign（SEARCH / SHOPPING / PERFORMANCE_MAX）与品牌·SEARCH（目标 ROAS 6.0，已放开调价）；养户 `5188331105` 不计入。

### 7.1 门槛（campaign 级，与日报同口径）

窗口门槛 = 目标 ROAS × 窗口系数：当天 `1/1.44`、3 天 `1.3/1.44`、7 天 `1`。
非品牌目标 1.20 → 当天 0.833 / 3 天 1.083 / 7 天 1.20；品牌目标 6.00（仅观察，不参与调价判定）。

### 7.2 前置闸门（先于档位判定）

0. **自有标签闸门**：仅后台真实 label 名含 `jelenew`（大小写不敏感，配置 `own_label_names`）的 campaign 参与调价；未打该标签的视为代理运营，一律 `NO_CHANGE`（`third_party_managed`），仍进审批表观察、不动预算。判定取 `campaign_label` 关联的 `label.name`，**不按 campaign 名称匹配**（实测部分自有 campaign 名称不含 jelenew）。
1. 样本保护：近 3 天花费 < $240，先看 7 天+3 天是否双达标；双达标 → 固定 +10% 保守放量（`sample_thin_increase`），否则 `DATA_INSUFFICIENT`，仍进审批表，不静默、不减预算。
2. 冷却命中（单日已调 2 次 / 累计幅度 ±30% / 连续 3 天同向冷却 2 天）→ `COOLDOWN`，进审批表。
3. 出价方式非 tROAS / Maximize ROAS → 一期只调预算，不碰 tROAS；可适用枚举执行阶段用 GAQL 核实。
4. 两账户当前预算合计 ≥ $3,500：所有 `INCREASE` 降为 `NO_CHANGE`（只拦加、不拦减）；单 campaign 预算地板 $80。

### 7.3 档位映射（非品牌，影子默认；待校准）

放量（INCREASE）：
- 7 天达标 且 3 天达标：当天也达标 → 按 7 天 ROAS / 目标 倍数分档：≥1.5× +25；1.3–1.5× +20；1.15–1.3× +15；1.0–1.15× +10；当天未达 → 仅 +10。
- 7 天达标、3 天中性偏弱 → +10；3 天达标但 7 天偏弱 → `NO_CHANGE`（不被单日波动带量）。

控量（DECREASE）：
- 7 天低于门槛 且 3 天低于门槛（持续偏弱）：按缺口分档：<0.6×目标 -25；0.6–0.8× -20；0.8–0.95× -15；0.95–1.0× -10。
- 仅当天偏弱、3/7 天达标 → `NO_CHANGE`；仅 3 天偏弱、7 天达标 → `NO_CHANGE`。

其余中性组合 → `NO_CHANGE`。tROAS 一期同档百分比，待影子数据验证后再校准。

## 8. 取数字段缺口（G2）

现有 GAQL（`fetch_account_daily`）仅取 `campaign.id/name/advertising_channel_type` + `metrics.cost_micros/conversions/conversions_value`。调价模块需补：

- `campaign_budget.amount_micros`（日预算，美元 = micros/1e6；预算在关联的 CampaignBudget 上，不在 campaign 资源本体）；
- `campaign.bidding_strategy_type`（判定是否可同步调 tROAS）；
- 当前目标 ROAS：tROAS / Maximize ROAS campaign 的目标值（按出价方式取对应字段，执行阶段核实枚举）；
- campaign 级当天 / 近 3 天 / 近 7 天 spend / conversions / conversion_value（现有 `fetch_account_range` 是账户级汇总，需改为 campaign 级按窗口聚合）。

## 9. 落地顺序（每步独立验收）

1. ~~config 定稿~~（G1 已完成：窗口因子对齐日报口径，cap 两账户合计，样本/冷却沿用 Meta）。
2. ~~G2 取数补字段 + campaign 级多窗口聚合（只读）~~（已完成：GAQL 取 `campaign_budget.amount_micros` / `campaign.bidding_strategy_type` / 三窗口指标，本地已连 API dry-run 跑通；出价方式枚举实测：TARGET_ROAS / MAXIMIZE_CONVERSION_VALUE / MAXIMIZE_CONVERSIONS / TARGET_SPEND / TARGET_CPA）。
3. ~~G3 影子规则引擎~~（已完成：`rules.py` 六+一分支单测全 PASS；含地板反弹保护——控量托底后若不低于当前预算则降级 NO_CHANGE）。
4. G4 审批表加「来源」列（Meta / Google，已落库）+ Google 建议写表映射 + 群卡片标注来源（代码就绪，本地 dry-run 跑通；尚未真实写表验证）。
5. G5 审批执行器（下一轮）：mutate 日预算；仅对可适用 campaign 同步 tROAS；先影子对账再放开写；失败不重试。

### 9.1 影子期待校准 / 未接

- 冷却三件套数据源尚未接入，rules 冷却接口默认 CLEAR，本期不拦截。
- tROAS 同步方向（放量时目标升/降）与可适用出价枚举映射留待 G5；影子期 `proposed_target_roas=None`、`adjust_target_roas=False`。
- Google 写表真实写入、飞书影子扫描触发工作流，待 G4 收尾时配置。

## 10. v1 规则（2026-12-31 落地）：回归系数 + 场景表 + MAI 分流

本节覆盖第 7 节的静态门槛与档位草案。

### 10.1 门槛 = 7 天目标 × 读数(Dn)/读数(D7)，并强制单调
`regression.py` 每次扫描刷新飞书「延迟系数看板」`tblpTQJfTThfcrPe`：取最近 7 个日期、样本数 ≥2 的读数中位数，得到 D1/D3/D7/D14；再按 today→d3→d7→d14 取**累积最大值**做单调化（延迟越久，归因回来的转化越多，读数与门槛只能升不能降）。

| 延迟 | 读数 | 系数 | 非品牌门槛（目标 1.2） | 品牌门槛（目标 6.0） |
|---|---|---|---|---|
| 当天 D1 | 0.835 | 0.856 | 1.03 | 5.14 |
| D3 | 0.835 | 0.856 | 1.03 | 5.14 |
| D7 | 0.975 | 1.000 | 1.20 | 6.00 |
| D14 | 1.216 | 1.247 | 1.50 | 7.48 |

缓存 `delay_factors_cache.json`，超过 3 天或读表失败回退静态系数，不阻断扫描。

### 10.2 判据：1 天主导，3 天与 7 天各一票
- r_t / r_7 / r_14 = 各窗口 ROAS ÷ 该窗口门槛。
- `support = (3 天达标) + (7 天达标)`，取值 0/1/2。1 天权重最大，3 天看趋势，7 天看延迟后的真实水平。
- 当天无花费（预算已花完/还没起量）不算“当天差”，单独走 no_today 分支，只用 3/7 天判。

| 场景 | 条件 | 动作 |
|---|---|---|
| no_today_support2 | 当天无花费、3+7 达标 | 按 7 天倍数放量 |
| no_today_support1 | 当天无花费、仅一侧达标 | 7 天达标 +15，否则 +10 |
| no_today_no_support | 当天无花费、双弱 | r_7<0.8 → -15，否则 -10 |
| today_pass_support2 | r_t≥1.0、双票 | 按 7 天倍数 +10/15/20/25（ladder 随模式） |
| today_pass_7d_only | r_t≥1.0、仅 7 天票 | +15 |
| today_pass_3d_only | r_t≥1.0、仅 3 天票 | +10 |
| today_pass_no_support | r_t≥1.0、无票 | +5（aggressive +10，conservative 不动） |
| today_neutral_support2 | 0.85≤r_t<1.0、双票 | +10 |
| today_neutral_support1 | 0.85≤r_t<1.0、一票 | +5（aggressive +10，conservative 不动） |
| today_neutral_no_support | 0.85≤r_t<1.0、无票 | aggressive +5，否则不动 |
| today_weak_supported | 0.6≤r_t<0.85、≥1 票 | 不动（conservative -10） |
| today_weak_no_support | 0.6≤r_t<0.85、无票 | -10 |
| today_severe_support2 | r_t<0.6、双票 | 不动 |
| today_severe_weak | r_t<0.6、<2 票 | -15 |
| today_severe_deep | r_t<0.6、r_7<0.8 且无票 | -25 |

模式（aggressive ≥ 目标×1.2 / conservative < 目标×0.8）不只是调金额深浅：在边际场景会改变加/减方向（today_pass_no_support、today_neutral_support1、today_weak_supported 三处）。

### 10.3 闸门与护栏
- **14 天闸门**：放量时 r_14<0.85 → 不放；r_14<0.95 → 封顶 +10%。控量时 r_14≥1.0 → 降一档；r_7<0.8 且 r_14<0.9 → 加深一档。
- **不设样本最低线**：不再出 DATA_INSUFFICIENT；近 3 天花费 <$120 视为样本薄，只把放量封顶 +10%（reason 里注明）。
- **地板**：$20 / campaign（Google 预算量级 $24–$130，Meta 的 $80 地板不适用）；到地板不再下调。
- **cap**：两账户合计 $3,500，到顶只拦加不拦减。
- **冷却**：单日最多 2 次、单次 ±30%、同向连续 3 天后冷却 2 天。

### 10.4 MAI 分流
- 标签含 `mai` → MAI 线（审批状态「仅核对」，不点同意）；带 `jelenew` 无 mai → 自有线（待审批）；都没有 → 不动、不进表。
- MAI 对照走 `change_event`（近 24h、CAMPAIGN_BUDGET、GOOGLE_ADS_API、@mai.co），按 old/new 金额算实际调幅，与本方建议比方向/幅度；结论写「MAI对照」列。
- MAI 只写「我方有动作」或「幅度 ≥10% 且当天花费 ≥$10」的条目；每天早上整批 -5.6% 的微调不进表。

### 10.5 实体加购率闸门（转化延迟下的减预算护栏）
- 取数：Google Ads 按 `campaign × 日期` 拉 GA4 `add_to_cart`（`6734013031`）+ 网页「添加到购物车」（`6449775763`）+ App 加购（`7397864813`），加购率 = 加购次数 ÷ 点击。`segments.conversion_action` 不能与 `clicks` 同查，所以拆成两条查询。
- GA4 导入延迟 1-2 天：用“最近一个有加购数据的日期”往前 3 天做近期块、再往前 3 天做基线块，比加购率。
- 判定（只作用在**减预算**方向）：实体加购率 ≥1.0× 基线 → 改 NO_CHANGE（先 hold）；0.8–1.0× → 控量减一档；<0.8× → 按原幅度减。
- 样本门槛：两个块各 ≥5 次加购事件才算有信号；不足则**不改变判定**，reason 里只写“账户级加购率参考”，标注「不参与否决」。
- 现状（2026-12-31 实测）：口径内 Search/Shopping/PMax 近 7 天几乎没有 GA4 加购事件（全账户 32 次全部落在 `Demand_Gen_Jelenew+_addtocart+purchase`，而它是口径外只记花费的 campaign），因此该闸门当前对口径内条目**尚未生效**，只是逻辑就位 + 账户级参考展示。

