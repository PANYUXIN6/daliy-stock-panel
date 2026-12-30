# 每日晚报规格（唯一基线）

本文是每日晚报的**唯一基线规格**，统一约定选股与分池规则、波次与异动推演、次日预案与 D+1 托管监控、定稿存储、页面与个人记录、回测工作台及验收与审查边界。盘后就绪与发布顺序见[盘后流程](postmarket-pipeline.md#每日晚报的就绪定稿与回看)，共同的单位与复权约定见[维护约定](../CONTRIBUTING.md)。

> [!IMPORTANT]
> 晚报只有一套现行口径：`selection_policy_version = mainline-track-v5`、`storage_version = evening-storage-v5`、`rule_version = evening-v5`、`attack-rule-v4`、`market-eye-v2`、`gem-washout-v2`、`slow-climb-v2`、`dip-rule-v6`、`wave-rule-v2`、`consolidation-v2`（独立 P 池）。页面、个人记录、推荐后跟踪、回测工作台、竞价看板与 AI 助手只读取现行口径的定稿；历史旧版定稿按“该日无晚报”降级处理，文件不由代码删除，也不做双轨兼容。

## 现行口径与原则

- **先盘眼、再心法、后选股**：L1 统一盘眼快照 `MarketEyeSnapshot`（[market_eye.py](../backend/app/services/market_eye.py)，`market-eye-v2`）只保存客观事实（双指数浪态、指数 MA5/MA20 含 `cyb_above_ma5` 与深 V 上下文 `index_context`、全 A 广度含 `active_non_st`、情绪与尾部亏钱效应、风格切片 `style_spread`、异动生态 `abnormal_ecology` 与含中位健康度的主线分支），不输出仓位建议；L2 纯函数心法网关 `MindsetDecision`（[evening_report_mindset.py](../backend/app/services/evening_report_mindset.py)）据此派生 6 档周期路由、`pre_ok` 开仓闸门、连续线性核按钮扣仓与 `< 15%` 防碎仓截断后的 `position_cap` 仓位上限、深 V 确认态 `rebound_status`、辅助标记 `flags` 与三条战术轨开放状态。
- **共享总闸、分立战术轨与独立观察区**：主线三池（A 进攻 / B 低吸 / C 观察，合计 ≤15 只）与两条横向战术轨——**W 创业板首板次日洗盘轨（`gem-washout-v2`，≤3 只）**、**S 趋势慢爬轨（`slow-climb-v2`，≤5 只，仅 T0 生成低吸预案）**——共享顶层心法总闸但独立配额、独立定价、独立回测，不污染主线生态位不变量；另设独立观察区 **P 强势整理观察池（`consolidation_watch`，`consolidation-v2`）**，在基础池上叠加近 10 日活跃概念/辨识度与整理日缩量双过滤识别大阳线后缩量横盘守多空线形态，仅做形态观察与五池重合标注，不生成次日预案、托管监控或模拟盘订单，不参与五池配额与正式跟踪，详规见[强势整理观察池设计](strong-consolidation-design.md)。
- **时点隔离与 D 日因果**：D 日收盘定稿只用截至 D 收盘的本地正式数据，不联网、不读取上一份定稿状态；`09:25` 盘前网关与 `14:30` 尾盘先手槽各自独立落盘至 `evening_report/intraday_slots/` 与 `market_eye/slot=<slot>/`，与 `reports/` 正式定稿严格物理隔离。

```text
全市场 A 股
  → 基础池：沪深主板 + 创业板、非 ST、当日正常交易且有正式原始收盘价
  → 概念清洗：成员 4～120 只，剔除虚拟复盘 / 地域 / 交易通道 / 指数成分 / 风格与业绩预增标签（按日归档至 timeseries）
  → 第一步 L1 盘眼 (market-eye-v2，含 active_non_st / cyb_above_ma5) + L2 心法网关：120 日因果分位六阶段与情绪温度 + 良性回踩波浪/反转滞后豁免 + 连续线性核按钮扣仓与 <15% 防碎仓截断 → cycle_tier / pre_ok / position_cap / rebound_status / flags / open_tracks
  → 第二步 分支四维强度（融合近 10 日逆势率、龙虎榜净买、涨停微观分歧与分支中位健康度） → Top 5
  → 唯一主题材归属 + 前置基础流动性 + 点时财报硬排雷 + 席位高砸盘风险标注
  → 第三步 五大生态位（广义辨识度 + 总龙相对超额化 / 容量中军 / 接力 / 补涨 / 20cm 情绪）与配额（≤15）
  → 第四步 位置分流：主线 A（attack-rule-v4，含多波容忍生态下总龙 A2 豁免） / B / C（含中位塌陷硬降 branch_mid_collapse、前瞻绕异动拦截与 C 池总龙关注） + 横向轨 W（gem-washout-v2，≤3） + S（slow-climb-v2，≤5） + 只读预期差标签；独立观察区 P（consolidation-v2，不占五池配额）关联五池重合、点时财报硬排雷与异动风险
  → 第五步 次日预案、D+1 托管监控（5m 右侧企稳 + 09:25 门控联动）、09:25/14:30 双时点动态门控（含前日复盘 recap_risk）、每分钟共享盘中评估器驱动全用户模拟盘 evening_plan 即时跟单与 D+1/3/5 跟踪（仅五池，不含 P）
```

## 输入边界、基础池与数据口径

### 输入与责任

| 数据或结果 | 责任边界 |
| --- | --- |
| 股票池、正式日 K、复权因子、指标、交易日历 | 主管道负责采集、标准化、发布和当日完整性验收。晚报只读正式仓及共享指标 |
| D 日证券资格、概念成员、停牌、市场阶段与情绪 | 使用本轮正式结果和对应交易日。历史题材或身份不能用今天的分类填补 |
| A 位置候选的 D 日分钟 K | 可选输入，只读本地已有分区，缺失时记 `unavailable`，不联网、不触发补采 |
| 晚报是否可生成 | 看 D 的就绪记录与 `stock_generation`。当日定稿前重验覆盖同一个原子 JSON，只认发布采用的最终输入 |
| 路由、分支、生态位、分池、定稿 | 晚报服务按规则一次计算，API 读取归档。页面筛选只改变可见行 |
| D+1 托管监控 | 定稿后为管理员账号刷新托管盘中信号与监控规则，失败只记日志，不影响定稿 |
| 客观回看、离线研究 | 分别管理推荐后的价格表现和研究结果，任一失败都不影响共享晚报定稿 |

`require_ready` 只核对目标交易日就绪标记及股票指标代次。上游未通过当日必需输入验收，晚报等待；通过后，单股或单指标缺数只影响实际依赖它的判断。概念输入及其余必需数据就绪时，即使行业分类缺失，也照常发布并显示“行业缺失”；缺本轮概念分类时不能用旧概念出报。相邻分类增删（`classification_comparisons`）只供参考。

### 基础池、价格口径与概念清洗

- **证券范围与当日资格**：沪市主板（`60xxxx.SH`）、深市主板（`00xxxx.SZ`）、创业板（`30xxxx.SZ`）的当前普通 A 股，D 日非 ST（含 *ST）；科创板、北交所、B 股、ETF 不进入范围，摘帽后按常规计算。D 日须正常交易（全天停牌不参选）、证券资格未暂停、有正式原始收盘价；缺任一事实时该股当日不参选，不影响其他股票。
- **价格、复权与窗口**：所有窗口按北京时间的实际交易日。日线与指标直接消费 `kline_daily` 和 `enriched`，同股同日重复行按源记录顺序在写入或读取边界稳定保留最后一行（`keep='last'`），非正或非有限因子在读取时排除。涨跌停、连板与交易所价格限制用对应交易日原始价及 [price_limits.py](../backend/app/price_limits.py)；涨幅、均线、高点接近度、波次与回撤用同基准（D 基准）前复权价。成交额以元计，成交量用同一单位，比例内部用小数、页面显示百分比。区间收益取固定交易日端点，端点停牌或缺价时未知，不顺延。
- **不接入 L2 数据**：不接入主力或超大单数据；本仓库数据源契约没有逐笔资金流，且量化拆单、一字板排板与高位对倒会使大单统计系统性失真。禁止把 D+1 及以后的分钟或日线回填进 D 的选股、分池或回测。
- **概念清洗**：只用 D 日本轮完整概念成员（行业仅作背景展示），在固定集合上回看历史。原始成员数小于 4 或大于 120 的概念不参与；排除词表沿用 [evening_report_classification.py](../backend/app/services/evening_report_classification.py) 的完整标签精确匹配（虚拟复盘属性、地域、交易通道、指数成分、风格与 `20XX…预增`）。

### 市场环境与个股变量

市场摘要复用同日[市场情绪服务](../backend/app/services/market_sentiment.py)和六阶段，保留未归类或未知状态，市场统计使用共享服务的股票范围和 ST 设置。摘要展示温度、承接质量、变化方向、周期阶段及综合标签，并作为周期路由输入：

- **120 日滚动因果分位数定标（市场情绪与六阶段）**：[market_sentiment.py](../backend/app/services/market_sentiment.py) 与 [market_phase.py](../backend/app/services/market_phase.py)（由 [sentiment_observations.py](../backend/app/services/sentiment_observations.py) 传入截至 `D−1` 全历史序列）废除脱离市场容量的固定家数硬编码，统一在近 **120 个同口径完整交易日**（`is_complete_day == True`，有效样本 `N ≥ 40`）上计算因果经验分位数 `Q(series, p)`；当 `N < 40` 冷启动时，按当日有效样本规模系数 `scale = clip(change_valid_count / 4500.0, 0.5, 1.8)` 对家数类分位项缩放（连板高度 `height_s` 保持固定常数 `7.0` 不乘 `scale`）。
  - **情绪温度与状态**：`medium_thresh = Q(limit_up, 0.40)`（冷启动 `round(40 × scale)`）、`high_thresh = Q(limit_up, 0.70)`（冷启动 `round(60 × scale)`），`heat_level` 与 `sentiment_state` 同步消费动态阈值；封板质量沿用炸板率 25% / 35% 分档，涨停与炸板使用同一触板集合，零分母为未知。
  - **六阶段平滑序列（`classify_phase_series`）**：冰点 `ice`（`ge2_s ≤ max(3.0, Q(ge2_s, 0.15))`、`first_s ≤ max(12.0, Q(first_s, 0.15))`、`height_s ≤ 4.0`）、活跃 `rally`（`ge2_s ≥ max(10.0, Q(ge2_s, 0.60))`、`height_s ≥ max(5.0, Q(height_s, 0.60))`、`promo_s ≥ 0.23` 或 `promo_s ≥ 0.30` 且 `ge2_s ≥ Q(ge2_s, 0.50)`、`height_s ≥ 5.0`）、高热 `climax`（`ge2_s ≥ max(35.0, Q(ge2_s, 0.90) × 1.35)` 或 `first_s ≥ max(130.0, Q(first_s, 0.90) × 1.60)`）、退潮 `ebb` 基准（5 日前 `ge2_prev ≥ Q(ge2_s, 0.55)` 或 `h_prev ≥ 6.0`）、启动 `ignite`（增量 `≥ max(2.5, Q(ge2_s, 0.50) × 0.25)`、绝对水位 `ge2_s ≥ max(4.0, Q(ge2_s, 0.25))`、`promo_s ≥ 0.20`）。
- 昨日涨停集合在前一交易日固定，今日溢价为两端可评价股票的等权收盘收益；同步统计**尾部亏钱效应与高低切细分**：昨涨停红盘率 `prev_lu_red_rate`、昨涨停大面率 `prev_lu_big_loss_rate`（`change_pct ≤ −7%` 或 `1 − close/high ≥ 12%`）、核按钮家数 `nuclear_button_count`（收盘跌停）、核按钮中高板占比 `nuclear_ge3_ratio`（核按钮中 D−1 连板 `≥ 3` 占比；`nuclear_button_count == 0` 为 `None`）、低位板封板率 `low_board_seal_rate` 与触板分母 `low_board_touched_count`（D−1 连板 `∈ {0, 1}` 且当日触板股），以及对比近 5 日均值的亏钱效应扩散趋势 `loss_effect_trend`（`expanding / converging / neutral / unknown`）。[regime_builder.py](../backend/app/services/regime_builder.py) 在完整有效历史日上按 `D−20..D−1`（至少 10 有效日）滚动计算 `limit_up_median_20d`，`detect_stale_dates` 仅以 `low_board_touched_count` 缺失（或 `nuclear_button_count > 0` 且 `nuclear_ge3_ratio` 缺失）判过期，避免合法 `None` 触发死循环重算。有效样本不足 10 或非停牌缺数时不用于确定性溢价或熔断判断。
- 综合标签沿用共享结果 `hot_fragile/hot/warm/cold/repair/mixed/unknown`，结合双指数当日实时浪态（`index_wave_regime.py`，含实时 `causal` 良性回踩识别）、盘眼 `breadth.active_non_st` 与 `index_context`（含 `sh_above_ma5 / cyb_above_ma5`）、风格切片 `style_spread`、异动生态 `abnormal_ecology` 与市场强弱 `state` 统一输入 L2 心法网关与晚报引擎。

| 个股变量 | 口径 |
| --- | --- |
| N 日收益 | `C(D)/C(D−N)−1`，取固定市场交易日端点；端点停牌或缺价时未知，不顺延 |
| 辨识度 `identity_score` | `min(100, 近 20 日收盘涨停次数 ×18 + 当前连板数 ×14)` |
| 广义辨识度 `effective_identity_score` | `min(100, (20 日涨停次数 + 0.5 × 20 日未涨停分支前 3 大阳次数) ×18 + 当前连板数 ×14)`；未涨停大阳要求 `~signal_limit_up`、`close > open`、涨幅主板 ≥7% / 创业板 ≥11% 且当日成交额居主分支前 3，与涨停互斥 |
| 高点接近度 `high_proximity` | D 日收盘 / 最近 60 个交易日最高价；窗口不足时未知 |
| 加速比 `acceleration_5_20` | 5 日收益 / 20 日收益，分母须为正 |
| 多空线与距离 | 多空线 `EMA10((H+L+C)/3)`；距均线为 `C/均线 − 1` |
| 成交额窗口 | 当日成交额、近 5 日均值与最大值、近 20 日中位数（不含 D），单位元 |
| 量能放大比 `amount_ratio_20d` | D 日成交额 / D−20 至 D−1 有效成交额中位数（至少 10 日）；上市前 10 个交易日中位数不足时，退回此前 5 日均额（至少 3 个有效日） |
| 收盘位置、上影比例 | 原始价 `(C−L)/(H−L)`、`(H−C)/C`；`H = L` 时收盘位置未知 |
| 前 20 日最高收盘突破 | `C(D)` 严格高于 D−20 至 D−1 最高收盘 |
| 分歧日超额、先手度、相对分支超额 | 见下文“第三步：五大生态位与配额” |
| 只读预期差标签 `bypass_stalled` / `beta_pos` / `beta_neg` / `asymmetric_weakness` | 见下文“异动状态与预期差标签”（仅作展示与复盘审计，不改写分池） |

变量的公式、单位和规则标识只定义一次，写入报告 `variable_definitions`。每股保存实际用到的数值与检查状态，依赖项未知时写 `null` 并说明缺项；各个“或”分支独立判断，已知成立的分支不受无关缺项影响。

## 选股与分池流程

### 第一步：情绪周期路由

路由由 L2 纯函数心法网关 [evening_report_mindset.py](../backend/app/services/evening_report_mindset.py) 执行（`evening_report_regime.route` 委托于此），只读 L1 纯事实 `MarketEyeSnapshot`（`market-eye-v2`）：六阶段 `phase`、市场强弱 `state`、非 ST 正常交易家数 `active_non_st`、综合标签 `sentiment_state`、涨跌停与近 20 日涨停中位数 `limit_up_median_20d`、尾部亏钱效应（含 `nuclear_ge3_ratio / low_board_seal_rate / low_board_touched_count`）、风格切片 `style_spread`、双指数当日实时浪态与 `index_context`（含 `sh_above_ma5 / cyb_above_ma5`）。顶层额外输出 `rebound_status: str | None` 与 `flags: {index_distortion: bool | None, high_low_switch_tolerate: bool, reversal_wave_lag_exempt: bool}`。

- **收窄硬熔断闸门 `pre_ok`**：仅在系统性崩溃时置 `pre_ok = False` 并路由至 `no_open`（`position_cap = 0`）：
  ① `phase = ice`，或（`phase = ebb` 且 `state ∉ {strong, lean_strong, range}`），或 `sentiment_state = cold`；
  ② 全市场跌停家数 `limit_down ≥ max(20, round((active_non_st or 4500) × 0.005))`（`09:25` 槽改以当日集合竞价实时封跌停的非 ST 家数定标，不再误拷昨日收盘跌停数）；
  ③ 昨涨停有效样本 `≥ 10` 且 `prev_lu_red_rate < 30%` 且 `prev_lu_big_loss_rate ≥ 30%`；
  ④ `09:25` 槽中双指数均低开 `≤ −1.5%` 且昨涨停竞价溢价中位数 `≤ −1.0%`。
  未命中硬熔断但昨涨停有效样本不足 10 或字段缺失时记 `pre_ok = None`。
- **六档优先级**（取首个命中项）：
  1. `pre_ok = False` → **禁止开仓档 (`no_open`)**
  2. （`phase = ebb` 且 `state ∈ {strong, lean_strong, range}`）或（`phase = unclassified` 且 `state ∈ {strong, lean_strong, range}` 且 `limit_up < limit_up_median_20d`，近 20 日有效样本不足 10 日时回退 `35`；`0925/1430` 槽透传昨日收盘盘眼的 `limit_up_median_20d`）→ **趋势分化档 (`trend_divergence`)**
  3. `phase = climax` 或 `sentiment_state = hot_fragile` 或（`phase = unclassified` 且 `state ∈ {lean_weak, weak}`）→ **收敛防御档 (`defensive_converge`)**
  4. `phase ∈ {ignite, repair}` → **启动修复档 (`ignite_repair`)**
  5. `phase = rally` 或（`phase = unclassified` 且 `state ∈ {strong, lean_strong, range}`）→ **活跃轮动档 (`active_rotation`)**
  6. 其余未知或环境缺失 → **保守档 (`conservative`)**
- **下跌通道单日深 V 与次日确认（`rebound_status`）**：由 [market_eye.py](../backend/app/services/market_eye.py) 的 `compute_index_context` 直接读 `kline_index_daily`（严格过滤 `quote_ts.is_null()`、至少 `≥ 29` 日正式 OHLC）因果计算。单日深 V 定义为 `000001.SH` 或 `399006.SZ` 处于下跌通道（`close(t) < ma20(t)` 或 `close(t−1) < ma20(t−1)`）且满足 `low(t)/close(t−1) − 1 ≤ −2.5%`、`close_position(t) ≥ 0.70`、`change_pct(t) ≥ 0.5%`。收盘槽（`0925/1430` 槽固定 `None`）：若任一指数在 `D` 日触发深 V（含连续深 V）置 `"rebound_pending"`；否则若 `D−1` 有指数触发深 V，检查 `D` 日确认——缺两市 `total_amount` 降级 `None`，否则要求**所有** `D−1` 触发指数均满足 `close(D) ≥ (open(D−1) + close(D−1)) / 2` 且 `total_amount(D) ≥ 0.90 × total_amount(D−1)` 方置 `"confirmed"`，任一不满足置 `"falsified"`。在确定基础 `tier` 后、`ROUTES[tier]` 查表前，若 `rebound_status ∈ {"rebound_pending", "falsified"}` 且 `tier ∈ {"active_rotation", "ignite_repair"}`，先将 `tier` 降档为 `"conservative"`（基础仓位 `0.4`、A 池仅 `A1`），再执行后续扣减。

| 档位 | 基础仓位上限 | A 进攻池 | B 低吸池 | W 创业板洗盘 | S 趋势慢爬 | 说明 |
| --- | ---: | --- | --- | --- | --- | --- |
| `active_rotation` 活跃轮动 | 1.0 | 总龙、接力、20cm 情绪、二波、总龙换手 | 五种生态位 | 开放 | T0 / T1 / T2 | A1、A2；指数非双上升浪基线降至 0.8 |
| `ignite_repair` 启动修复 | 0.6 | 总龙、当前二板接力、二波 | 五种生态位 | 开放 | T0 / T1 / T2 | 总龙可高于二板 |
| `trend_divergence` 趋势分化 | 0.5 | 关闭 | 容量中军 | 关闭 | T0 / T1 / T2 | 连板弱但趋势强，开放慢爬轨与中军低吸 |
| `conservative` 保守档 | 0.4 | 总龙、接力、二波、总龙换手 | 五种生态位 | 关闭 | T0 | 环境待核验或深 V 待确认/证伪，A 池只放行 A1 |
| `defensive_converge` 收敛防御 | 0.3 | 关闭 | 总龙、容量中军 | 亏钱效应非扩散时开放 | T0 | 新晋分支高低切补涨只观察 |
| `no_open` 禁止开仓 | 0.0 | 关闭 | 关闭 | 关闭 | 关闭 | 全部入选股入 C 池，具体熔断原因透出至摘要与 C 池 |

- **仓位扣减规则、良性回踩与反转滞后豁免、连续核按钮扣仓及防碎仓截断**：在基础 `position_cap`（非双上升浪时 `active_rotation` 基线降至 `0.8`）上依次执行：
  1. **指数下杀浪扣仓与良性回踩 / 反转滞后豁免**：[index_elliott_wave.py](../backend/app/indicators/index_elliott_wave.py) 对实时 `causal` 浪态引入良性回踩识别——上升 5 浪或 3 浪推动后的首段单腿浅回撤，当相对整轮推动起点 `p0` 的累计回撤 `≤ 50%` 且当日 `close ≥ ma20` 时输出 `("横盘", "A", "良性回踩")` 而非 `("下杀", "A", "锯齿")`（事后 `retrospective` 视图保持传统艾略特标签不变）；心法网关仅对 `regime == "下杀"` 或 `pattern == "破位"` 执行 `-0.2` 扣仓。当 `tier == "ignite_repair"` 且反转确认（`rebound_status == "confirmed"`，或 `sh_above_ma5 is True and cyb_above_ma5 is True` 且 `state ∈ {strong, lean_strong}` 且 `loss_effect_trend != "expanding"`）时，豁免滞后的 `"基准指数下杀浪-0.2"` 扣减并置 `flags.reversal_wave_lag_exempt = True`。
  2. **亏钱效应扩散与护盘失真**：`loss_effect_trend = expanding` 扣 `0.2`；收盘槽当 `sh_above_ma5` 为真、`cyb_above_ma5_days_10d ≤ 2` 且 `style_spread.pools.large_cap_20b.return_5d < 0` 时置 `flags.index_distortion = True`（缺任一输入或 `0925/1430` 槽为 `None`），`tier ∈ {active_rotation, ignite_repair}` 且 `cap > 0` 时再扣 `0.2`（`"上证护盘失真-0.2"`）。
  3. **核按钮连续线性扣仓与高低切减半**：当 `prev_lu_valid ≥ 10` 且核按钮率 `r = nuclear_button_count / prev_lu_valid > 0.05` 时，基础惩罚 `raw_penalty = min(0.40, max(0.0, (r − 0.05) / 0.15 × 0.40))`；若满足高低切结构（`nuclear_ge3_ratio ≥ 0.65`、`low_board_touched_count ≥ 5`、`low_board_seal_rate ≥ 0.70`），惩罚减半（`0.5 × raw_penalty`）并置 `flags.high_low_switch_tolerate = True`，否则全额扣减。当 `r ≥ 0.10` 时同步收紧 `a_min_grade = "A1"` 并关闭 `relay` 进攻（保留总龙与低吸/慢爬轨）。
  4. **低于 15% 防碎仓截断**：全部扣减完毕后，若原本可开仓档位（`tier != "no_open"`）的余额 `pre_dust_cap < 0.15`，统一截断 `position_cap = 0.0`、转 `tier = "no_open"`、关闭全部轨道与池并在 `reason` 注明“扣减后可用仓位低于 15% 防碎仓不开仓”，**同时保留 `pre_ok` 原判定值不变**（不误触发 `pre_ok is False` 盘前风险熔断语义）。结果同步写入报告头 `regime_route` 与 `mindset_decision`。

### 第二步：分支四维正交强度

- **共同口径**：成员集合固定为 D 日概念成员，回看 D−20 至 D 的市场交易日。已确认全天停牌的成员日跳过；复牌首日涨幅相对停牌前最后有效收盘计算。成员日缺少判定所需事实时跳过并累计 `missing_count`，不当作 0。某维度在一个分支上完全无法计算时记 `None`，排序时按 0 百分位处理并在审计中记录 `dimension_unknown`。不使用板块绝对成交额，不把“当日强度”与涨停家数、龙头高度重复计分。
- **四个维度**：
  1. **当日爆发宽度** `W(s,D) = U + 0.5 × S`：`U` 为收盘涨停家数，`S` 为未封涨停且收盘涨幅 ≥7% 的家数，两者互斥；保留 ≥7% 半权以识别 20cm 与容量趋势主线。
  2. **空间与梯队高度** `H(s,D) = max(梯队分, 0.8 × 趋势兜底分)`：梯队分 = `min(100, 最高连板 × 15 + 二板及以上家数 × 10 + 梯队档位数 × 8)`（梯队档位数与 [market_mainline.py](../backend/app/services/market_mainline.py) 的 `rungs_filled` 同口径）；趋势兜底分 = `min(100, R10_top / 0.60 × 100)`，`R10_top` 取成员 10 日涨幅第一名（有效成员 ≥3 时取前两名均值）。
  3. **6 日持续性与逆势韧性** `P6_ext`：基础 `P6(s,D) = 12 × C_top10 + Σ(k=0…5) 2^(−k/2.5) × W(s,D−k)`（`C_top10` 为 D−5 至 D 中该分支当日 `W > 0` 且进入全市场概念 `W` 前 10 的天数）。若近 10 日基准指数（上证/创业板）下跌日 `≥ 2` 天，统计分支在指数下跌日跑赢指数的比例 `contrarian_rate`（与 `sector_review` 同口径），按 `0.80 × Pct(P6) + 0.20 × Pct(contrarian_rate)` 融合，否则退化为原 `P6`。
  4. **容量与增量资金** `V_ext`：放量比 = 分支 D 日成员成交额合计 / 分支 D−20 至 D−1 日合计的均值（基线有效日 <10 为 `None`，上限截断 5.0）；`N_cap` = D 日收涨且成交额达到主板 ≥10 亿元、创业板 ≥15 亿元的成员家数；另统计近 10 日本地龙虎榜（`data/dragon_tiger/`）成员净买入次数 `lhb_net_buy_count`（基于 `net_value` / `net_amount > 0`）。有本地龙虎榜记录时按 `0.40 × Pct(放量比) + 0.40 × Pct(N_cap) + 0.20 × Pct(lhb_net_buy_count)` 融合，缺失时自动重归一化为 `0.50 / 0.50`。
- **涨停微观分歧监测**：若本地 `data/limit_up_micro/date=YYYY-MM-DD.parquet`（盘后步骤 8 提取）存在，计算分支早盘封板占比 `early_seal_ratio` 与错峰封板度 `staggered_seal_score`；若前日早盘一致秒板（`early_seal_ratio ≥ 0.75` 且样本 ≥3）且当日分支炸板率 `≥ 0.40`，标记 `intraday_climax_divergence = True`（A 池非总龙仅放行 A1，A2 降入 C 池 `branch_climax_divergence`）。无微观分区时优雅降级为 `None`。
- **分支中位健康度（`mid_health` / `rotation_degraded`）**：由 [evening_report_branch.py](../backend/app/services/evening_report_branch.py) 的共享函数 `compute_branch_mid_health` 计算（在 [evening_report_niche.py](../backend/app/services/evening_report_niche.py) 的 `allocate()` 中先执行 `competition_facts()` 导出各分支 D−1 唯一总龙映射 `prev_dragon_by_sector` 再调用；`market_eye.py` 以 D−1 最高连板 `≥ 3` 或最高 `return_10d` 构造轻量映射调用同一函数）。中位组为分支内 `D−1` 连板 `2..4` 或 `D−1` 成交额居分支前 5 且不在 `prev_dragon_by_sector` 中的有效成员；大面口径与情绪统一（`change_pct ≤ −7%` 或 `1 − close/high ≥ 12%`）。当中位样本 `≥ 2` 且（大面率 `≥ 50%` 或均收益 `≤ −4%`）时置 `rotation_degraded = True`（保留原 `is_persistent` 不改写），写入分支对象与 `primary_branch`，并在分池中对 `relay / catch_up` 硬降 C 池 `branch_mid_collapse`（跳过 B 池回退）。
- **排名、入围与持续主线**：有效截面为 D 日 `W ≥ 1.0` 的概念（样本数 M），各维度在截面内取平均秩百分位 `Pct = 100 × (rank − 1) / (M − 1)`（M = 1 时记 100）。`BranchScore = 0.30 × Pct(W) + 0.25 × Pct(H) + 0.25 × Pct(P6) + 0.20 × Pct(V)`；按分数降序，同分依次比较 `W`、`P6`、`N_cap`、概念 ID，取前 5 名入围。满足 `C_top10 ≥ 2` 或以同一 D 日成员集合重算 D−1 的分支分也在 Top 5 时为**持续主线**，其余为**新晋分支**。报告头 `branches` 保存四维原值、百分位、分数、排名、`is_persistent`、`mid_health`、`rotation_degraded`、成员数与 `missing_count`。

### 唯一主题材归属与前置流动性

1. **唯一归属**：股票属于多个入围分支时，归入 `BranchScore` 排名最高者，其余写入 `related_branches` 仅作标签。
2. **前置基础流动性**（在生态位判定之前执行）：`A_base = max(当日成交额, 近5日日均成交额, 近5日最大单日成交额)`，主板 ≥3.0 亿元、创业板 ≥4.5 亿元方可进入第三步。5 日窗口缺数时只用已知值；三项都未知时记 `liquidity_unknown` 不参选。这样剔除长期无人交易的微盘股，同时不误杀缩量一字加速的总龙。

### 第三步：五大生态位与配额

在同一主题材内按下表顺序判定，取首个满足项；每个分支至多 1 只总龙，满足总龙条件者按同位排序键择优取第一，其余继续判定后续生态位；都不满足的不入选（审计记 `niche_not_qualified`）。

| 生态位 | 条件 | 同位排序键（未知排在已知之后） |
| --- | --- | --- |
| **总龙** `dragon` | 任一：① D 日连板 ≥3 且为本分支当日最高连板；② 趋势相对化路径：20 日涨幅 ≥30%、相对分支 20 日超额 `(return_20d − branch_return_20d) ≥ 25%`、在分支内通过 `in_scope` 与前置流动性过滤（主板 ≥3 亿 / 创业板 ≥4.5 亿）的候选成员中超额居首（并列按总龙排序键决出唯一胜者）、广义辨识度 `effective_identity_score ≥ 45` 且 60 日高点接近度 ≥85%；③ D−4 至 D−1 任一日按①或②（同步同口径回算）是本分支唯一总龙，且 D 收盘相对多空线不低于 −3%。只需过前置流动性 | 分歧日超额 → 先手度 → 广义辨识度（缺则回退辨识度） → 60 日高点接近度 → 证券代码 |
| **容量中军** `core_cap` | `max(当日额, 近5日均额)` 主板 ≥20 亿元、创业板 ≥25 亿元；收盘站上 MA20 或多空线；60 日高点接近度 ≥80%；10 日涨幅高于本分支成员 10 日等权均值，且 20 日涨幅 ≥15% 或 10 日涨幅 ≥8% | 分歧日超额 → 10 日相对分支超额 → `max(当日额, 近5日均额)` → 证券代码 |
| **接力** `relay` | 当前连板 = 2；或近 5 日涨停 ≥2 次且 D 日涨停或收涨并触及当日涨停价 | 同总龙 |
| **补涨** `catch_up` | 分支为持续主线（收敛防御档另允许新晋分支）；截至 D−1 的 20 日涨幅 <25%；D 日首板涨停，或涨幅 ≥7% 且收盘严格高于此前 20 日最高收盘、量能放大比 ≥1.3 | 量能放大比 → 截至 D−1 的 20 日涨幅（越低越优） → 证券代码 |
| **20cm 情绪** `chinext_elastic` | 创业板；D 日涨幅 ≥10%，或 5 日涨幅 ≥15%、加速比 ≥0.45 且 20 日涨幅 <60% | 分歧日超额 → 广义辨识度（缺则回退辨识度） → 证券代码 |

- **分歧日超额**：近 10 个交易日中本分支成员等权日收益为负的日子里，个股日收益减分支均值的平均数；有效日 <3 为 `None`。
- **先手度**：D−5 至 D 中个股首次收盘涨停或首次收盘突破此前 20 日最高收盘的日期，越早越优；没有则排在最后。
- **配额与纪律**：单分支槽位上限为总龙 1、容量中军 1、接力 2、补涨 1、20cm 情绪 1；分支上限第 1–2 名最多 5 只、第 3–5 名最多 3 只（超出按生态位顺序与同位名次保留）；全市场 A、B、C 合计最多 15 只（按分支排名依次填入）。允许空缺、不跨分支递补、不为凑数降门槛；被截断候选记录 `quota_decision`（`slot_full` / `branch_full` / `global_full`）。展示顺序固定为“分支排名 → 生态位顺序 → 同位名次”。

### 第四步：位置分流、风控排雷与双横向轨

**点时财报硬排雷与席位画像**（[evening_report_risk_screen.py](../backend/app/services/evening_report_risk_screen.py)、[dragon_tiger_seats.py](../backend/app/services/dragon_tiger_seats.py)）：
- `build_report` 自身仅读取本地已版本化财报中严格满足 `available_date < D` 的记录，命中 ST/退市整理、净资产为负/资不抵债（`BPS < 0` 或净资产 `< 0`）、或年报亏损且营收低于退市红线（主板 `< 3 亿` / 创业板 `< 1 亿`）时硬剔除出所有可交易池（主线降入 C 池 `financial_risk_excluded`，W/S 轨直接剔除）；在线晚报生成任务（`evening_report_jobs.generate`）会在初算后仅针对入选股中仍缺财报的标的按需补拉缺失的利润表与资产负债表并重算（最多 2 轮，单股或网络失败仅记日志降级为 `unverified`“财务待核验”，绝不联网阻塞晚报发布；离线沙盒回放不触发联网补拉）。
- 若存在滚动 60 日严格因果席位画像 `data/dragon_tiger/seat_profiles.parquet`，当日买一/买二命中高砸盘席位（`sample_count ≥ 5`、`dump_rate ≥ 0.65` 且 `open_to_close_median ≤ −2%`）时附加高砸盘风险提示。

**主线三池分流**：每只主线入选股只进入一个池，依次判定：① 路由为禁止开仓档 → **C**（`regime_no_open`，理由透出具体熔断项）；② 点时财报硬排雷未通过 → **C**（`financial_risk_excluded`）；③ 已触发严重异动或处于 10 日重点监控期 → **C**（`abnormal_restricted`）；④ 一字无换手 → **C**（`one_word_no_turnover`）；⑤ **前瞻绕异动空间受限**（`d1_limit_triggers_severe = True` 或 `severe_headroom_pct` 主板 `< 5%` / 创业板 `< 10%`）→ 常规拦截 A 池（若 `dip-rule-v6` 为 `full` 且生态位开放且未被中位降级拦截则回退 **B**，否则降入 **C** `abnormal_headroom_tight`）；**仅当 `abnormal_ecology.regime == "multi_wave_tolerant"` 时对总龙（`dragon`）豁免 `headroom_tight`**（仍硬拦截 `abnormal_restricted`）进入 A 池评定且**封顶 `A2`**，若后续攻击未达标或在 `conservative`（`a_min_grade = A1`）档因封顶被拒走 `fallback`，`reason_code` 记 `abnormal_headroom_tight`；⑥ **分支中位塌陷降级**（主分支 `rotation_degraded == True` 且 `niche ∈ {relay, catch_up}`）→ **硬降 C 池留痕**（`branch_mid_collapse`，跳过 B 池回退）；⑦ 处于 A 进攻位置且生态位在当日 A 允许范围内 → 按三件套定级（前日分支早盘一致秒板次日炸板分歧时非总龙仅放行 A1），通过进 **A**，未通过则继续判定 B；⑧ 生态位在当日 B 允许范围内且 `dip-rule-v6` 为 `full` → **B**；⑨ 其余 → **C**。

**A 进攻池（突破承接轨，`attack-rule-v4`）**：须 D 日非一字板（`raw_high > raw_low`），且满足任一位置条件：① **换手晋级**（收盘涨停且连板 ≥2）；② **有效突破**（收盘严格高于此前 20 日最高收盘）；③ **二波启动**（D 日在 `wave_starts` 登记第二段启动 `K = D`）；④ **20cm 情绪进攻**（活跃轮动档 20cm 情绪股 D 日涨幅 ≥10%，未破 20 日高点时可用前一有效日最高价作参考）；⑤ **总龙放量换手**（总龙且 D−1 为一字涨停、D 日非一字且量能放大比 ≥1.3；启动修复档关闭此位置，但同股仍可按晋级、突破或二波参选）。D 日盘后三件套判定如下：

| 项目 | 达标 | 边缘 |
| --- | --- | --- |
| 量能放大比 | 主板 1.3～3.8，创业板 1.3～6.0；当 `pass_max < r ≤ edge_max` 且 `close_position ≥ 0.75` 时升级判达标 | 主板 1.1～5.0，创业板 1.1～8.0（扣除达标区间，`r > edge_max` 判失败）；收盘封板只检查两档下界 |
| 日内驻留度 | 位置 ≥0.70，上影 ≤ `shadow_pass`（主板 `max(2.5%, 0.50×atr14_pct)`、创业板 `max(4%, 0.50×atr14_pct)`，缺 `atr14_pct` 回退固定下限）；封板直接达标 | 位置 ≥0.55，上影 ≤ `shadow_edge`（主板 `max(4%, 0.75×atr14_pct)`、创业板 `max(6%, 0.75×atr14_pct)`，扣除达标区间） |
| 分钟验证 | 仅对 A 位置候选读本地 D 日分钟 K（覆盖 ≥90%）：严格前复权累计分时均价 `vwap_qfq = cumsum(close × volume) / cumsum(volume)`（`cumsum(volume) == 0` 置 `null` 不入分子/分母），自首次突破分钟 `idx0` 闭区间 `frame[idx0:]` 上 `vwap_hold_ratio ≥ 60%` 且关键突破 5 分钟放量 ≥2.0 倍（保留 `positive_amount_ratio` 兼容键） | 无；覆盖不足或 `len(frame[idx0:]) < 5` 记 `unavailable`（保留审计值按既有 A2 降级）；无突破判 `fail` |

- 关键突破分钟：晋级取首次触及涨停价的分钟，突破取首次收盘高于 20 日最高收盘的分钟，20cm 情绪进攻、二波与总龙换手取首次高于 D−1 最高价的分钟；开盘即在参考价之上取开盘前 5 分钟。5 分钟放量倍数 = 该分钟前后共 5 根成交量之和 /（全天成交量 / 48）。
- **A1 标准进攻**：量能与驻留均达标，且分钟验证达标。**A2 进攻候选**：量能与驻留均达标但分钟验证未达标或缺数，或其中一项边缘、另一项达标且分钟验证未失败。其余不能进 A（保守档只放行 A1）。D+1 集合竞价不大幅低开、非无量一字且盘中 5 分钟放量站上均价时才扣扳机。

**B 低吸池（多波趋势回踩，`dip-rule-v6`）**：使用 D 日收盘事实，波次不限。四项全通过且当日正常交易记 `full`；回撤与趋势通过但缩量或收盘企稳失败、未知记 `partial`；回撤或趋势失败、未知及当日停牌记 `none`，逐项保存检查结果与原因：

| 检查 | 通过条件 |
| --- | --- |
| 有效回撤 | 近 10 日高点至收盘回撤 ≥4%，或距首波高点回撤 ≥5% |
| 多空线趋势 | 收盘相对多空线 ≥−2% |
| 回调缩量 | 当日成交量 / 此前 5 个交易日有效成交量均值 <1（至少 3 个有效日） |
| 收盘企稳 | 收在当日振幅上半区（`close_position ≥ 0.50`，恰在中点通过）；`H = L` 记未知。贴线（距 MA10、MA20 或多空线 −3%～+4%）与连续三日低点抬高仅作复盘证据 |

D+1 按支撑触达模拟买入；首波窗口开放且 L1 已确认时回调低点取 L1，否则取含 D 近 5 日低点（缺数退回 D 日最低价）。

**C 观察池**：地位成立但位置不对、周期禁止开仓、财务排雷或异动受限的入选股，只跟踪、不给 D+1 自动交易计划。对其中满足 **总龙（`dragon`）+ 非一字/非排雷/非重点监控 + 收盘站稳 MA5** 且“异动空间收紧”或“断板仍强势（5 日涨幅 ≥15%）”的标的，附加极简展示字段 `dragon_watch`（标签 `控异动总龙` / `总龙深水关注`、原始价 `MA5`、前低与剩余异动空间），仅在前端观察列精简展示 1 行，不生成交易计划或监控规则。

**W 池：创业板首板次日洗盘轨（`gem_washout`，`gem-washout-v2`，[evening_report_gem_washout.py](../backend/app/services/evening_report_gem_washout.py)，最多 3 只）**：
- 受 `open_tracks.gem_washout` 门控，且排除已在主线 A/B/C 池入选与财报硬排雷、高砸盘席位及前瞻异动受限标的。
- 范围与首板低位：非 ST `300/301` 创业板，D−1 首次收盘 20cm 涨停（`consecutive_limit_ups == 1`）、非一字、流动性 `max(amount(D−1), mean(amount_5d)) ≥ 3 亿`、首板前低位（截至 D−2 的 20 日涨幅 `< 20%`、60 日涨幅 `< 40%`），且**无条件强制校验** `d1_ratio = amount(D−1) / median(amount[D−21..D−2]) ∈ [0.8, 6.0]`（无论是否存在 `limit_up_micro` 均校验；有微观数据时另要求首封 `≤ 14:00` 且开板 `≤ 2` 次）。
- D 日形态与分段量能约束：D 日未涨停且未跌停、涨跌幅 `∈ [−7.5%, +3.5%]`，收盘 `≥ MA5`、最低价 `≥ MA5 × 0.985`、`close_position ≥ 0.45`，按 `d1_ratio` 分段限制 `vol(D)/vol(D−1)`：① `< 2.2` 允许 `≤ 1.60` 且要求 `close_position ≥ 0.50`；② `2.2..3.5` 要求 `≤ 1.15`；③ `> 3.5` 收紧至 `≤ 0.90`（`14:30` 点时统一按 `cum_vol_1430 × 240 / 210 / vol(D−1)` 等效折算并传 `low_1430`）。
- 预案与止损：以原始价 `MA5` 为支撑，止损统一调用 `dip_stop_price(MA5, {"MA5下方3%": MA5 × 0.97, "D-1首板最低价": d1_low, "D日最低价下方1%": d_low × 0.99}, floor_ratio=0.93)`（7% 兜底，严格 `< MA5 × 0.995`）。

**S 池：趋势慢爬轨（`slow_climb`，`slow-climb-v2`，[evening_report_slow_climb.py](../backend/app/services/evening_report_slow_climb.py)，最多 5 只）**：
- 受 `open_tracks.slow_climb` 门控（允许的档位子集），且排除已在主线/W 轨入选与财报硬排雷、前瞻异动受限标的。
- 趋势量化（Polars 向量化 20 日对数收盘回归，20 日有效 K 线 `≥ 18` 根）：日均对数斜率 `slope ∈ [0.004, 0.018]`、拟合优度 `R² ≥ 0.82`、近 20 日最大回撤 `≤ 8%`、近 10 日单日最小收益 `> −5%`、近 20 日单日最大涨幅 `< 12%`、**双流动性门槛**（5 日均成交额 `≥ 2.5 亿` 且 20 日均成交额 `≥ 3.0 亿`）及均线多头（`MA5 > MA10 > MA20` 且 `MA20(D) > MA20(D−10)`）。
- 位置分档与止损：**`T0`（贴线低吸级，生成以原始价 `MA10` 为支撑的可交易 `next_day_plan`）**：`R² ≥ 0.85`，D 日收盘距 `MA10` 或多空线在 `[−1.5%, +2.5%]`，且 `volume_ratio_5d < 1.0` 缩量企稳；止损调用 `dip_stop_price(MA10, {"MA20": ma20, "多空线下方3%": bull × 0.97}, floor_ratio=0.95, floor_label="5%兜底")`；**`T1`（观察）**：通道完好但未满足 `T0` 且距 `MA10 ≤ 6.0%`；**`T2`（预警观察）**：距 `MA10 > 6.0%` 或连续 2 日放量急拉（`T1/T2` 不生成交易预案或托管监控）。

**P 池：强势整理观察池（`consolidation_watch`，`consolidation-v2`，[evening_report_consolidation.py](../backend/app/services/evening_report_consolidation.py)）**：
- 保留启动阳线（主板 `≥ 7%` / 创业板 `≥ 10%`）、`k ∈ [3, 8]`（首入 `3..5`）、`range_pct ≤ 6%`、全程收盘守多空线与前置流动性；新增两项硬过滤：① 所属概念在 `[D−10..D]` 曾入全市场 `W` 前 10，或当日辨识度 `≥ 27`（入围主线股取 `effective_identity_score`，非主线股取纯涨停 `identity_score`）；② 非突破整理区间缩量（`watch` 态统计 `A+1..D`，`breakout` 态仅统计突破前 `A+1..D−1`）：区间均量 `≤ 0.75 × V[A]` 且单日最大量 `≤ 1.10 × V[A]`。

### 参数表

| 参数 | 值 | 规则标识 |
| --- | --- | --- |
| 分支权重 W / H / P6_ext / V_ext | 0.30 / 0.25 / 0.25 / 0.20（逆势 80/20、龙虎榜 40/40/20 或 50/50） | mainline-track-v5 |
| 分支中位健康度降级 | 中位样本 ≥2 且（大面率 ≥50% 或均收益 ≤−4%）→ `rotation_degraded = True`，接力/补涨硬降 C 池 `branch_mid_collapse` | mainline-track-v5 |
| 前置基础流动性（主板 / 创业板） | 3.0 亿 / 4.5 亿元 | mainline-track-v5 |
| 大容量票 / 容量中军门槛（主板 / 创业板） | 10 亿 / 15 亿元；20 亿 / 25 亿元 | mainline-track-v5 |
| 总龙趋势相对化与广义辨识度 | `return_20d ≥ 30%`、超额 `≥ 25%` 且流动性候选内居首、`effective_identity_score ≥ 45`、`high_proximity ≥ 85%` | mainline-track-v5 |
| 配额上限 | 主线 5（Top1–2）/ 3（Top3–5），合计 ≤15；W 池 ≤3；S 池 ≤5 | mainline-track-v5 |
| 120 日分位情绪与阶段定标 | 截至 D−1 近 120 完整日 `Q(limit_up, 0.40/0.70)` 与六阶段分位（`N < 40` 按 `clip(active/4500, 0.5, 1.8)` 缩放，高度常数 `7.0`） | market-eye-v2 |
| 心法熔断、连续核按钮扣仓与防碎仓 | 硬熔断：`limit_down ≥ max(20, round(active_non_st×0.005))` 或红盘 <30% 且大面 ≥30% 或 09:25 双指数 ≤−1.5% 且溢价 ≤−1%；核按钮率 `r > 5%` 线性扣仓至多 `-0.40`（高低切 `ge3 ≥ 65%、触板 ≥ 5、封板 ≥ 70%` 减半），`r ≥ 10%` 仅 `A1` 且关 `relay`；`< 15%` 防碎仓归零保留 `pre_ok` | market-eye-v2 |
| 前瞻绕异动与多波容忍豁免 | `d1_limit_triggers_severe = True` 或剩余空间 主板 <5% / 创业板 <10%；`abnormal_ecology.regime == multi_wave_tolerant` 时总龙豁免进 A 池且封顶 A2 | abnormal-rule-v1 / mainline-track-v5 |
| A 池量能 / 驻留 / 分钟 | 主板 1.3～3.8(≤5.0 且 pos≥0.75 升 pass) / 创业板 1.3～6.0(≤8.0 联动)；上影自适应 `atr14_pct`；前复权 `vwap_hold_ratio ≥ 60%` 且 5m 放量 ≥2.0 倍 | attack-rule-v4 |
| A 池止损区间 | 候选上限 `close×0.985`，兜底 `close×0.96`（主板）/ `close×0.955`（创业板） | attack-rule-v4 |
| B 池多波回踩 | 回撤 4% / 5%，多空线 −2%，量比 <1，收盘位置 ≥0.50 | dip-rule-v6 |
| W 池分段量比与止损 | `d1_ratio ∈ [0.8, 6.0]` 强制校验；`<2.2 → ≤1.60(pos≥0.50)`、`2.2..3.5 → ≤1.15`、`>3.5 → ≤0.90`；止损 `dip_stop_price(MA5, {MA5×0.97, D-1首板最低, D日最低×0.99}, floor=0.93)` | gem-washout-v2 |
| S 池慢爬回归与止损 | 20 日有效 ≥18 根，对数斜率 0.4%～1.8%、R² ≥0.82（T0 ≥0.85）、最大回撤 ≤8%、10 日最小 >−5%、20 日最大 <12%、5 日均 ≥2.5 亿且 20 日均 ≥3 亿、`MA5>MA10>MA20` 且 `MA20(D)>MA20(D−10)`；T0 止损 `dip_stop_price(MA10, {MA20, 多空×0.97}, floor=0.95)` | slow-climb-v2 |
| P 池强势整理观察 | 启动阳线（主板 ≥7%/创业板 ≥10%）、`k∈[3,8]`、`range≤6%` 守多空线；叠加 `[D−10..D]` 曾入全市场 W 前 10 或辨识度 ≥27；非突破整理日均量 `≤0.75×V[A]` 且单日 `≤1.10×V[A]` | consolidation-v2 |

## 波次与异动

### 波次窗口、收盘确认与候选极值

`wave-rule-v2` 对每只范围内股票取截至 D 的固定 250 个市场交易日近窗（上市较晚从首根实际日线起算），按日顺序运行确定性 ZigZag 函数，仅使用不晚于当前推进日的事实。250 日窗口左端自然滑出可能改变初始摆动及其确认日，接受该差异，不回查旧报告。正常盘后 `enriched` 已是 D 基准前复权序列；波次所需 MA10 在共享缓存缺值时由晚报输入层按个股最近 10 个正式成交收盘补算（最多向前多读 30 个市场交易日预热，不足 10 个保留缺值）。

| 波次判断 | 阈值与比较方式 |
| --- | --- |
| ZigZag 反转 | 相对候选极值的收盘反向幅度 ≥5%（`Z = 0.05`） |
| 首段幅度 | 已确认的 `H1/L0 − 1 ≥ 20%` |
| 首段量价证据 | 收阳且成交量 ≥此前 20 日均量的 1.5 倍，或收盘严格超过此前 20 日最高价（窗口不含证据日） |
| 首波回调统计 | 回撤占上涨段的 25%～75%（含两端），回调均量严格小于上涨段均量，回调至少 2 个实际交易样本；L1 未确认时按截至 D 的回调区间计算 |
| 第二段放量 | 当日量 ≥回调均量的 1.3 倍，且 ≥前一上涨段均量的 0.8 倍 |
| 首波距 H1 回撤 | `1 − C(D)/H1 ≥ 5%`（供 `dip-rule-v6` 有效回撤项与首波结构观察） |

- **收盘确认**：从窗口首根有效日线起跟踪候选高点，首次收盘回落达到 `Z` 后于下一有效日开始跟踪候选低点，随后收盘自候选低点反弹达到 `Z` 才确认低点 L0（窗口左端最低价本身无确认效力，摆动不足显示“首段待确认”）。向上以盘中最高价更新候选 H，收盘 `≤ H×(1−Z)` 确认；向下以盘中最低价更新候选 L，收盘 `≥ L×(1+Z)` 确认。相同极值沿用最早日期，单日最多确认一个方向，反向候选从下一有效日开始；极值日描述高低价日期，确认日决定最早可用日，后续极值不能移动已确认点。
- **当前候选**：只需方向、价格、极值日和距上次严格更新的有效交易天数。**横盘不设静置过期**，超过 20 日仍保留候选直到确认反转或结构失效，不保存每日候选移动流。

### 首段、回调、第二段启动与停牌缺口

- **首段与结构失效**：L0 之后首个已确认高点 H1 达到首段幅度才建立第一段（幅度不足保留普通摆动，不跨摆动拼段）。首段量价证据在 `[L0 极值日, H1 极值日]` 逐日判断，任一“或”分支已知成立即通过，与结构计数独立。H1 之后首个已确认且高于 L0 的回调低点为 L1；收盘严格跌破 L0（已有结构回调低点时用最近 Lk）结束该轮，等于失效线仍有效，新轮次须重满首段条件。
- **首波回调区间**：上涨段均量取 `(L0 极值日, H1 极值日]`。H1 已确认且首波窗口开放时，L1 未确认用 `(H1 极值日, D]` 区间已观察最低价 P 算 `(H1−P)/(H1−L0)`，L1 已确认用 `(H1 极值日, L1 极值日]` 算 `(H1−L1)/(H1−L0)`，均用区间实际成交日算回调均量（至少 2 个有效样本），详情标明区间边界；B 池 `full` 判定统一按上文 `dip-rule-v6` 四项执行。
- **第二段启动与首波窗口**：首波窗口在首段已确认、结构有效时开放；仅当 H1 与 L1 均确认后第二段才可正式启动。在 L1 极值日后取首个同时满足两项的证据日 E：① 收盘严格高于当日 MA10，或严格突破回调平台（`(H1 极值日, L1 极值日]` 最高收盘，在 L1 确认时固定）；② 当日量满足第二段两项放量倍数且截至确认时结构有效。若 E 早于 L1 确认日，须在 L1 确认后且当日收盘仍满足对应价格分支时登记启动；K 为首次正式成立日，每轮只取首次成立的第二段启动，仅当 `K = D` 时写入 D 定稿（段高确认日先判启动再确认段高）。量价启动或 L1 确认后收盘严格超过 H1 任一成立即关闭首波窗口，弱量创新高也进入第二段且不可重开；同一收盘既突破前高又确认新段高时先推进段编号再计完成段数；第三段及以后继续计段数，启动登记与评价止于第二段。
- **停牌、缺口与补齐**：确认全天停牌时跳过当日波次推进、极值计龄与段均量，当日不发低吸信号，复牌继续对比停牌前候选极值。无停牌证据缺行影响结构连续性时记 `data_gap/unknown`；仅量能或单项指标缺失时保留其余独立判断。补齐后按完整近窗算到最新 D，只登记在 D 新成立的启动（历史日新补齐不回溯补登）。

### 异动状态

晚报与偏移异动页共享 [abnormal_rules.py](../backend/app/indicators/abnormal_rules.py) 的逐日推演规则。沪市主板、深市主板、创业板的非 ST 普通 A 股分别绑定上证A指、深证A指、创业板综指，以截至报告日的 90 个市场交易日回放（新上市股从上市日算起，需要期初收盘）；偏离值取窗口内个股前复权累计收益与同期指数收益之差，自上次对应层级触发或复牌起按跨度由短到长查找触线窗口：

| 项目 | 主板 | 创业板 |
| --- | --- | --- |
| 1～3 日价格偏离 | ±20% | ±30% |
| 1～3 日换手 | 日均换手达紧邻前 5 个有效交易日均值的 30 倍且累计换手 ≥20% | 不适用 |
| 10 日同向价格异动次数 | 4 次 | 3 次 |
| 1～10 日、1～30 日偏离 | +100% / −50%、+200% / −70% | 同主板 |

- 新股无涨跌幅限制日跳过；全天停牌中断两个累计窗口，复牌日个股前收用停牌前收盘、指数前收用前一市场交易日，主板换手基线跳过全天停牌。同日价格与换手双达标只计一次一般异动，仅价格达标计入同向次数。严重异动自次一可计算交易日起标示 10 日重点监控期，页面展示为本地规则推演，正式监管结论以交易所通知为准。
- **前瞻剩余空间与异动生态体制（`abnormal_ecology`）**：`abnormal_rules.project_next_day_headroom` 沿 10 日/30 日累计偏离及 10 日同向一般异动连环升级（主板第 4 次、创业板第 3 次）推演次日涨停后是否触线，输出 `next_day_headroom`。由 [regulatory_stance.py](../backend/app/services/regulatory_stance.py) 的 `get_regulatory_stance_for_dir(..., window=25)` 统一提供零未来函数异动生态统计 `abnormal_ecology`（扫描窗 `calendar[-26:]`，保持近 10 日 `stance` 不变；统计 `[D−24..D−5]` 正向严异组 `severe_5d_limit_down_rate / severe_5d_new_high_rate / severe_3d_avg_premium` 与 `[D−22..D−3]` 绕异动组 `dodge_3d_avg_premium / dodge_sample_count`，按优先级判定 `strict / multi_wave_tolerant / bypass_preferred / neutral`；离线沙盒传 `live_as_of_frame=None`）。D 日已触发严重异动或处于 10 日重点监控期始终降入 C 池（`abnormal_restricted`）；未触发但次日触线或剩余空间不足时，常规拦截出 A 池（满 B 回退 B，否则 C 池 `abnormal_headroom_tight`），仅 `abnormal_ecology.regime == "multi_wave_tolerant"` 时对总龙豁免进 A 池并封顶 `A2`；缺异动基准或存在未恢复 `last_price_gap` 时记 `unknown` 不误降级。
- **个股只读预期差标签**（[evening_report_observation.py](../backend/app/services/evening_report_observation.py)，写入 `obs["values"]` 与 `variable_definitions`，只读不改写分池）：
  - 通过 `abnormal_rules.replay_recent(..., trace_days=2)` 同步获取 `D−1` 与 `D` 两日异动徽章及 `headroom_tight`，计算 `bypass_stalled = ((D−1 命中 dodge_* 或 D−1 headroom_tight == True) and (D headroom_tight == False)) and (D change_pct < 0.02) and (D close_position < 0.50)`（任一必需输入缺失返 `None`）。
  - 取近 10 交易日相对主分支日收益 `branch_change`，当上涨日 `≥ 3`、下跌日 `≥ 3` 且 `mean(r_b^+) ≥ 0.005`、`mean(|r_b^-|) ≥ 0.005` 时计算 `beta_pos = mean(r_i | r_b > 0) / mean(r_b | r_b > 0)`、`beta_neg = mean(r_i | r_b < 0) / mean(r_b | r_b < 0)`，满足 `beta_neg ≥ 1.2` 且 `beta_pos ≤ 0.5` 时 `asymmetric_weakness = True`（否则 `False`，缺样本或分母不足均返 `None`）。
- **盘中预估与补数恢复**：正式日线可推进重置点；盘中在前一日状态副本上估计并标注“盘中预估触线”。个股或基准缺收盘时，价格窗口分别在取得连续 3、10、30 个完整日收益后恢复（10 日同向次数随 10 日窗口恢复），主板换手独立判断且单独触发也重置一般异动窗口；缺口尚在长窗内时已恢复的短窗仍能告警。各账号共享同一轮完整行情，常规每 30 秒评估一次；若上次缺失的官方基准在本轮取得有效涨跌幅则立即评估并重新计时；首次取得有效值建立基线，此后由未触线转为触线才告警，“全部窗口”同轮最多发一次，持续触线按一次告警处理，价格缺测期间保留上次价格状态，换手实际回落后可再次上穿告警。正式回放记录整段区间缺口，补数后读取历史视图更新截至报告日的异动列和触发记录；本地缺失时已有完整记录的定稿保留原展示值。

## 次日预案与 D+1 托管监控

### 次日预案字段

每只可交易股票（A 池、B 池、W 池与 S 池 `T0` 档）保存 `next_day_plan`，价格为 D 日原始价（D 基准前复权价在 D 日与原始价一致）：

| 字段 | A 池 | B 池 | W 池（创业板洗盘） | S 池 `T0`（趋势慢爬） |
| --- | --- | --- | --- | --- |
| 参考/支撑价 | 突破参考价（20 日最高收盘、涨停价或前一有效日最高价）、D 日收盘 | 贴近的 MA10 / MA20 / 多空线中距收盘最近者 | 原始价 `MA5` | 原始价 `MA10` |
| 止损价 | `max(突破阳线实体中位, 非晋级参考颈线×0.985, 多空线)`（仅 `raw_open < close×0.99` 取实体中位，候选上限 `close×0.985` 防 T 字板零距离止损） | `max(多空线 × 0.97, 回调低点)`（`dip_stop_price`，上限 `< support × 0.995`） | `dip_stop_price(MA5, {MA5×0.97, D−1首板最低价, D日最低价×0.99})` | `dip_stop_price(MA10, {MA20, 多空线×0.97})` |
| 兜底 | 不低于 `close × 0.96`（主板）/ `close × 0.955`（创业板） | 不低于 `support × 0.93`（7% 兜底） | 不低于 `MA5 × 0.93`（7% 兜底） | 不低于 `MA10 × 0.95`（5% 兜底） |
| 触发说明 | 竞价无大幅低开，5 分钟放量并站上分时均价（`evening_attack_5m`） | 触及支撑带 + 5m 右侧收阳站回 `min(VWAP, 支撑)`，或 `14:30` 尾盘先手 | 盘中 5m 右侧企稳（主买点为 `D` 日 `14:30` 尾盘确认） | 触及 MA10 支撑带 + 5m 右侧企稳，或 `14:30` 尾盘先手 |

C 池与 S 池 `T1/T2` 不生成 `next_day_plan`（C 池符合条件的总龙另附极简 `dragon_watch` 展示参考）。所有入选股另展示收盘低于多空线 3% 的破位警示、异动层级与剩余空间、财报核验状态、高砸盘席位风险及截至 D 未回补的价格缺口。

### D+1 托管监控（默认开启）

每份晚报定稿后，[evening_report_monitor.py](../backend/app/services/evening_report_monitor.py) 为每个管理员账号自动维护以下次交易日监控，无需手工配置：

| 托管对象 | 内容 |
| --- | --- |
| 盘中信号 `evening_attack_5m` | 自定义盘中信号：`vol_ratio_5m_today ≥ 2`、`price > vwap`、`pct_vs_prev_close > 0`，至少 5 根已完成分钟 |
| 规则 `evening_a_attack` | 信号类型，标的为当日 A 池，条件为上述盘中信号成立，提示“A 池 5 分钟弱转强” |
| 规则 `evening_b_<代码>` / `evening_dip_<代码>` | 信号类型（共享 `intraday_features.confirm_intraday_dip_5m_entry`）：每只 B 池、W 池与 S 池 `T0` 股票一条 5 分钟右侧企稳规则（`day_low ≤ support×1.01`、`price ≥ stop`、`ret_5m > 0`、`price ≥ min(vwap, support)`），提示“5 分钟右侧企稳” |
| 规则 `evening_stop_<代码>` | 每只 A、B、W、S(`T0`) 股票一条价格规则：收盘价 < 止损价，严重级别提示“跌破止损参考” |

- 新定稿生效后整体替换：删除不在当日可交易池中的托管规则，刷新标的与价位，前一份预案的止损冷却随之清除。A 池为空（含禁止开仓档）时 `evening_a_attack` 清空标的并暂停；次日 `09:25` 盘前网关经 `apply_0925_gate` 联动：全局 `pre_ok = False` 或 `no_open = True` 时暂停当日全部托管买入规则（`evening_a_attack` 与 `evening_b_* / evening_dip_*`），全局允许开仓时逐股暂停/剔除命中 `abandon / skip / chase_guard / caution` 四类负向分级的买入规则，**始终保留所有 `evening_stop_*` 止损规则运行**，且不覆盖管理员手动停用的规则。
- 托管规则使用 D 日原始价位（若 D+1 为除权日，提醒价可能与除权后现价不同）。普通分钟采集池（[ordinary_minute.py](../backend/app/services/ordinary_minute.py)）自动纳入最新 `v5` 晚报可交易池（`A/B/W/S-T0`）、`D−1` 非 ST `300/301` 首板股及各活跃用户带 `evening_stop_price` 的未平仓模拟盘持仓股；盘中提醒只用于 D+1 执行，不回写晚报定稿，也不参与 D 日判定或回测。

### 盘中时点槽（09:25 / 14:30）、模拟盘全用户跟单与四段式复盘联动

- **物理隔离与只读端点**（[evening_report_intraday.py](../backend/app/services/evening_report_intraday.py)）：盘中槽只写入 `evening_report/intraday_slots/YYYY-MM-DD_<slot>.json.gz` 与 `market_eye/slot=<slot>/date=YYYY-MM-DD.json`，严禁触碰 `reports/` 正式定稿。只读端点 `GET /api/evening-report/intraday-slot?date=...&slot=0925|1430` 未落盘时返回 `status: "waiting"`，绝不触发实时重算或补采。
- **09:25 盘前网关与 `recap_risk`**：由 [auction_board.py](../backend/app/services/auction_board.py) 采集定盘竞价后软触发，以当日竞价实时封跌停的非 ST 家数作为 `limit_down`（不沿用昨日收盘跌停数），统计昨涨停竞价红盘率/大面率/核按钮与双指数缺口，运行 L2 心法网关输出 `pre_ok` 与 `position_cap`；对前日晚报可交易计划（`A / B / W / S(T0)`）逐股做竞价分级（`ok` / `chase_guard` / `abandon` / `caution` / `skip`），并只读关联前一日 `data/recap_pipeline/{prev_day}.json` 派生 `recap_risk: {branch_falsified, stock_warned, tags}`（仅第 4 步 `polarity == "negative_warning"` 置 `stock_warned = True`，正向 `positive_karwei` 绝不误拦；第 3 步分支定性为 `"主线证伪降级轮动" | "一波流套利"` 时按 `sector_id` 优先、`sector_name` 回退置 `branch_falsified = True`）。落盘后调用 `apply_0925_gate` 同步暂停负向托管买入规则并软推送简报（废除旧版 `09:25` 批量下 `next_open` 买单逻辑）。
- **14:30 尾盘先手窗口（实时重算门控）**：交易日 14:30:05 定时运行，只读内存实时快照（零网络请求），按实时行情重算 `decision` 开仓闸门与 `position_cap`（早盘低开熔断但午后修复达标允许先手，反之午后跳水入 `no_open` 则禁买）；当日新 W 轨调用共享 `select_gem_washout_1430()`（`240/210` 等效量比、`low_1430` 止损、前瞻严异拦截及 `price ≥ max(stop, vwap×0.99)`），前日未建仓 `B / S(T0)` 剔除 `09:25` 四类负向 `action` 后调用 [intraday_features.py](../backend/app/strategy/intraday_features.py) 的 `confirm_tail_1430_pullback_entry()`（`stop ≤ price_1430 ≤ support×1.02`、`price_1430 ≥ vwap×0.99` 且因果 `close_position_1430 ≥ 0.50`），触发全活跃用户模拟盘 `14:30` 尾盘执行并软推送简报。
- **模拟盘 `evening_plan` 全用户对齐**（[paper_auto.py](../backend/app/strategy/paper_auto.py) & [quote_service.py](../backend/app/services/quote_service.py)）：
  - 支持 `match_kind = "evening_plan"`（`match_id = "all"` 或 `A/B/W/S` 多选）、`size_mode = "evening_cap"`、`side = "buy" | "auto"` 与逐账户 `respect_recap_warnings: bool = False`（开启时过滤 `recap_risk.branch_falsified or recap_risk.stock_warned` 标的）。
  - **每分钟共享晚报盘中评估器与强制 `market` 即时撮合**：`quote_service` 复用带缓存的活跃用户集合 `user_runtimes.background_active()`，每分钟批量读取候选股当日 1m 特征帧（含 `day_low / day_high / intraday_pos / ret_5m`），调用 `paper_auto.evaluate_evening_intraday_for_user()` 独立求值 `confirm_evening_attack_5m_entry`（A 池）与 `confirm_intraday_dip_5m_entry`（B/S-T0 及前日未建仓 W），不依赖管理员私有 `custom_signals`。所有 `evening_plan` 自动买单与自动止损单**强制使用 `order_type = "market"` 并在下单当轮立即补调 `paper.evaluate_intraday()` 完成即时撮合**。
  - **逐账户预算、去重锁与 `fills.jsonl` 止损台账**：单票资金上限按该账户准入标的数 `N_eligible_acct` 取 `min(equity × 0.15, equity × position_cap / max(N_eligible_acct, 2))`（`14:30` 槽纳入当日新增可买 W 股去重更新分母）；跨日已持仓（含 `D` 日 `14:30` 已买 W 股）或在途买单直接跳过；同日同标的已尝试非取消自动买单（含同日拒单去重）或已触发止损锁定后当日剩余时段禁买。仅晚报自动买单将原始止损价写入 `orders/*.json` 并在撮合落盘 `fills.jsonl` 时持久化可选字段 `evening_stop_price`；`paper.replay_positions()` 保持纯函数重放（仅空仓新开仓写入，不覆盖原 `S_0`，遇 `corp_action` 自动按 `round(S_0 / factor, 6)` 折算，清仓归零）。`side = "auto"` 按 `paper.sell_capacity` 现算 `T+1` 可卖股数（支持除权碎股一次性全平），现价 `< evening_stop_price` 且封死跌停时**静默待机**（不刷必 `expired` 的废单），待盘中翘板或次日非跌停开盘立即全平 `market` 卖出并当轮撮合。
- **四段式白盒复盘闭环联动（`recap-pipeline-v2`）**：盘后由 [recap_pipeline.py](../backend/app/services/recap_pipeline.py) 执行四步独立上下文白盒研判（必填枚举 + `UpstreamStageContext` 跨步透传 `branch_verdicts` + `sector_id/symbol` 白名单强校验 + `polarity` 确定性映射晚报影子徽章色调），第 3 步前经 [recap_catalysts.py](../backend/app/services/recap_catalysts.py) 以 20s 预算按 `[as_of−5d, as_of]` 因果窗口预取巨潮官方公告（区分三态 `has_items / no_recent_material_announcement / fetch_unavailable` 并预留 `ext_news_catalyst`），由 [recap_scorecard.py](../backend/app/services/recap_scorecard.py) 零 LLM 自动核销 `D+1 / D+3` 客观胜率（已核销窗口不可变冻结）并按 **策略 A**（仅前端徽章提示建议验证/修订停用，不静默关停）在记忆抽屉展示当前 `revision` 胜率统计；前日裁决与负向预警经 `09:25` `recap_risk` 与影子徽章回馈次日晚报执行。

## 定稿、读取与存储

| 对象 | 保存与读取 |
| --- | --- |
| 盘后就绪 | D 一份原子 JSON（`evening_report/ready/`），含本轮就绪状态、股票指标代次与生成必需的当日输入；成功重验直接替换 |
| 正式晚报 | 每交易日一份，长期只读（`evening-storage-v5`，新增字段均可选向后兼容）。报告头保存 `trade_date`、复权基准 `as_of`、各规则标识、`regime_route`、`mindset_decision`、`market_eye_ref`、`abnormal_ecology`、`branches` 与可选顶层 `consolidation_watch`（含 `rule_version`、5 字段 `summary`：`total_count / watch_count / breakout_count / new_count / overlap_count` 与 `items`；`evening_report_archive._REPORT_FIELDS` 与 `evening_report_store.report_view()` 均透出 `abnormal_ecology` 与 `consolidation_watch`）；正文共享顶层 `records` 数组保存入选股（主线 A/B/C 与横向 W/S 五池统一字段 `observation.track`、`pool`、生态位、配额决定、三件套、低吸、波次、异动及 `next_day_headroom`、财报排雷 `financial_risk`、席位风险、C 池总龙 `dragon_watch`、只读预期差标签与次日预案）、配额落选候选（同载 `abnormal_move`）及 D 新成立的第二段启动 |
| 盘眼与盘中槽 | L1 客观快照保存于 `market_eye/slot=<0925|1430|close>/date=YYYY-MM-DD.json`；盘中槽产物保存于 `evening_report/intraday_slots/YYYY-MM-DD_<0925|1430>.json.gz`，与 `reports/` 正式定稿物理隔离 |
| 涨停微观与席位画像 | 盘后步骤 8 提取触板股分钟特征至 `limit_up_micro/date=YYYY-MM-DD.parquet`；龙虎榜提交后增量更新滚动 60 日 `dragon_tiger/seat_profiles.parquet` |
| 跨日状态 | 不保存；总龙“近 5 日”与持续主线均由当日输入回算，上一交易日缺报不影响 D |
| 名单审计 | 记录入围分支全部成员的流动性、生态位、配额与分池决定链及必要缺数，按 730 天维护 |
| 到期维护 | 就绪与按需诊断 30 天、任务尝试状态 90 天；历史行情、定稿及个人数据不作为清理对象 |
| 历史文件 | `reports/`、`archive/` 中旧口径定稿及旧跟踪库长期保留在磁盘，代码不读取、不删除、不迁移；`backtest_sandbox/` 按 `<selection_policy_version>/YYYY-MM-DD.json.gz` 隔离，管理员重跑时覆盖现行规则结果 |
| 客观回看、研究 | 分别写入共享回看结果与离线研究结果；报告原件不接收后续追加 |

新写 JSON（含压缩归档）均先写同目录临时文件，再用 `os.replace` 原子发布；写入互斥复用 collector 既有写入槽，交易日为唯一发布键。常规自动与默认请求一日只发布一次（幂等复用既有定稿），`revision` 修订请求拒绝；若发版当日（`day == cn_today()`）早些时候已落盘旧口径指针（如 `mainline-track-v4`），`EveningReportStore.save()` 允许自动或手动任务直接原子切换同日指针至 `mainline-track-v5` 新归档（保留旧 `.json.gz` 实体文件不删、不抛异常），历史日期旧定稿仍只读并按 `unpublished` 降级。管理员可在**当日北京时间 16:00–24:00**（非休市日）通过页面右上角显式触发 `POST /api/evening-report/rebuild`（`force: true`）按最新规则重新生成当日晚报，原子切换指针至新版本并同步回滚刷新当日跟踪库与次日托管监控（旧归档文件保留在磁盘），跨日后历史定稿仍不可覆写。已发布报告文件缺失、解压或解析失败时记录告警并返回 `missing`，其余日期仍可读。

### 页面与个人记录

`/evening-report` 默认定位北京时间最近交易日；当日晚报未发布前自动展示上一份已发布定稿并在顶部提示当日状态（管理员仍可直接提交当日生成），当日发布后自动切换至最新定稿。手动指定日期无现行口径定稿时区分等待数据、可生成、生成中、已取消、生成失败、未发布、归档暂不可读、定稿为空和筛选结果为空。历史行只显示报告日数据，打开共用股票弹窗查看当前行情。报告切换、刷新和后端 `evening_report` 更新均按交易日及归档标识刷新，不能串用其他日期的行。

- **顶部与多轨分区**：顶部展示截至报告日近 90 日的上证/创业板双指数波浪图（折线锚定已确认极值日高低点，悬停提示确认日，标题区展示当日浪态）、心法决策横幅（档位、`pre_ok` 闸门、`position_cap` 仓位上限与开放轨道）与入围分支摘要（摘要列出五池计数与具体熔断原因）。正文依次展示主线三池（A 进攻池、B 低吸池、C 观察池）、横向两轨（W 创业板首板洗盘、S 趋势慢爬 T0/T1/T2）与独立观察区 P 池（强势整理观察池，由 `ConsolidationWatchSection.tsx` 渲染，顶部汇总 `total_count / watch_count / breakout_count / new_count / overlap_count`；即使五池零入选也正常渲染，与五池重合的标的仅在原池附形态标签、独立区不重复展示）。A/B/W/S(`T0`) 行展示次日预案，C 行展示观察原因（符合条件的总龙另精简展示 1 行 `dragon_watch`），P 行展示形态依据与风险提示、无次日预案。
- **表格与详情**：列含名称／代码、分支与生态位（或横向轨标识）、报告日收盘、当日／5 日／20 日涨幅、成交额、入池依据与次日预案（内部评分、配额槽位与横向轨回归参数收进“查看详情”弹窗）、异动状态与剩余空间、风险与待核验（数值排序可恢复原序）。桌面和窄屏均可从左侧固定股票列打开“查看详情”，筛选支持分支、生态位、池子（A/B/C/W/S）、交易板块与低吸档位。
- **观察历史、跟踪库安全迁移与 `v4 → v5` 切流窗口**：A、B、C、W、S 五池入选均登记跟踪过程（横向轨 `niche` 可空），连续 5 份相邻交易日有效晚报均未入选时结束过程。共享跟踪库只登记现行口径定稿；切换至 `mainline-track-v5` 后，`evening_report_store.py` 严格按 `SELECTION_POLICY_VERSION` 过滤定稿（旧 `v4` 历史定稿按无晚报返回但保留在磁盘），[evening_report_tracking.py](../backend/app/services/evening_report_tracking.py) 的 `_prepare_tracking()` 在首次刷新写入时保留符号链接拒绝校验、清理可能残留的 `-wal / -shm` 伴生文件后，经 `os.replace` 原子覆盖备份为 `tracking.<old_policy>.sqlite3` 并重建干净 `v5` 库（不再因旧备份已存在而抛 `ValueError`，只读接口不触发迁移）。**上线发布约束**：严禁在交易日 `T` 盘前或盘中切版 `v5`（避免当日 `09:25` 竞价看板、盘前网关、模拟盘跟单与 `14:30` 槽读不到前日定稿）；须在**交易日 15:30 后、当日晚报生成前**发版，或在盘后发版后由自动/手动任务无缝原子切换当日指针至 `v5`。

### 其他读取方与调用链

- **集合竞价看板**：“昨日晚报”观察池读取上一交易日现行定稿，默认展示全部可交易池（A、B、W 及 S 池 `T0`），可切换包含 C 观察池；`auction_snapshot_925` 落盘后自动触发 09:25 盘前网关、托管监控熔断与模拟盘 `evening_plan` 跟单。
- **AI 助手**：晚报工具与技能说明按本口径返回盘眼与心法决策、分支、五池明细与次日预案。
- **后端调用链**：`evening_report_engine.build_report` 按报告日裁剪日历和行情；`market_eye` 与 `evening_report_mindset` 生成 L1 盘眼与 L2 心法网关；`evening_report_observation` 串联个股变量、分支排名、生态位配额、点时财报排雷（`evening_report_risk_screen`）、席位风险（`dragon_tiger_seats`）、双横向轨（`evening_report_gem_washout`、`evening_report_slow_climb`）及独立观察区 P 池（`evening_report_consolidation.select_consolidation_watch` / `finalize_consolidation_watch`）；最终名单与 P 池命中股计算缺口、异动与前瞻剩余空间（`abnormal_rules.project_next_day_headroom`，异动风险文案共用 `abnormal_moves.abnormal_risk_notes`）及波次；`evening_report_tracks` 产出主线分池、次日预案与 C 池 `dragon_watch`；定稿读取时 `evening_report_store.refresh_report_moves` 统一补算 `records` 与 `consolidation_watch.items` 的历史异动；定稿后 `evening_report_monitor` 同步管理员托管监控；盘中 `09:25 / 14:30` 由 `evening_report_intraday` 独立生成与只读提供。

## 晚报回测工作台

在 `/evening-report/overview`（晚报回测）查看分组表现和逐笔明细。实盘池只读取已发布的现行口径定稿。沙盒由管理员指定区间提交，沿用 collector 任务进度和取消入口，每个完成交易日以现行规则回放并原子写入 `evening_report/backtest_sandbox/<selection_policy_version>/YYYY-MM-DD.json.gz`（读取忽略非现行口径文件）。

- **点时（PIT）概念归档与前视披露**：回放前调用 `ext_presets.backfill_timeseries_from_readiness(data_dir)` 幂等补写近 30 天就绪归档对应的 `ext_gn_ths/timeseries/date={D}/part.parquet`；[evening_report_sandbox.py](../backend/app/services/evening_report_sandbox.py) 通过 `SectorReviewReader` 按严格优先级求值概念快照：① 当日时序分区或 `complete == True` 的当日 `readiness`（记 `concept_source = "point_in_time"`）；② `mode="timeseries"` 下 `date < target_day` 的最近历史分区（记 `"point_in_time_lagged"` 并披露 `concept_snapshot_date`）；③ 早于最早时序分区时回退顶层快照（记 `"current_fallback"`）。回测响应返回 `concept_coverage: {exact_pit_days, lagged_pit_days, fallback_days, first_pit_date}`，开启 `pit_only=True` 时仅纳入零前视样本（`point_in_time / point_in_time_lagged`）。重跑不发布晚报、不登记个人过程、不刷新托管监控。
- **沙盒验收**：有正式范围归档时覆盖全部应核对股票；仅有当前维表时按资格与上市日估算范围，正式行情或确认停牌须覆盖 ≥99% 并披露缺口；已成交范围内股票须全部具备当日复权 OHLC 与正式涨跌停指标。覆盖不足或日历未满 27 日时保存原因并排除该日。分支持续性与总龙回算所依赖的近 6 日有缺口时单列说明；A 位置候选分钟覆盖率单独统计以区分 A1/A2 来源。
- **双指数周期**：上证、创业板正式日 K 从连续第 14 根起，以 14 日 ATR×2 为反转确认门槛，在波段级别检查推动浪铁律、回撤、收敛及已确认箱体；实时 `causal` 视图对上升推动后的首段单腿浅回撤（`≤ 50%` 且 `close ≥ ma20`）识别为 `("横盘", "A", "良性回踩")`，事后 `retrospective` 视图归位至实际极值日期并保持传统标签，管理员可保存或撤销事后归因。
- **分组、三种正交零穿越低吸基准与 `D+16` 跌停顺延止损**：支持按指数浪态、`track` 战术轨道、多波趋势回踩档位、池子（`A/B/C/W/S`）、生态位、情绪周期、出现次数与波次阶段分组，`GET /api/evening-report/backtest` 暴露参数 `stop_exit: bool = False`、`a_entry: Literal["next_open", "intraday_5m_confirm"] = "next_open"`、`dip_entry: Literal["intraday_dip_5m", "tail_1430", "support_touch"] = "intraday_dip_5m"`、`stop_slippage_bps: float = 25.0`（`0..200`）、`pit_only: bool = False`、`track: Literal["all", "mainline", "gem_washout", "slow_climb"] = "all"`。默认按池自动买入（`basis="auto"`）：
  - **A 池**：按次日开盘（默认缺口 −4%～+2%）或 `intraday_5m_confirm` 复用 `intraday_features` 按 5m 弱转强首次触发价成交；
  - **低吸池（`B / W / S(T0)`）三种正交 `dip_entry`**：
    1. `intraday_dip_5m`（默认主口径）：先执行盘前一致性过滤（开盘一字跌停、`open < adj_stop` 或 `gap > +3%` 直接拦截），通过后仅在本地存在 `D+1` 完整分钟线（`≥ 216` 根）时调用共享 `confirm_intraday_dip_5m_entry()` 匹配首次 5m 右侧企稳价，缺分钟线记 `"分钟数据不足"` 不混入分母；
    2. `tail_1430`（尾盘先手零穿越口径，与 `build_1430_slot` 同源）：W 轨独立按交易日 `D` 读取 `{D}_1430.json.gz` 或因果重算 `select_gem_washout_1430()`（`≤ 14:30` 至少 `180` 根分钟，无快照时按 `0925` 槽 / `D−1` 心法门控且不借用 `D` 日 `15:00` 收盘信息，前复权折算并在 `D+1..D+5` 评价）；`B / S(T0)` 在 `D+1` 读取 `{D+1}_1430.json.gz` 或 `≤ 14:30` 完整分钟调用 `confirm_tail_1430_pullback_entry()` 并在 `D+2..D+6` 评价；
    3. `support_touch`（无分钟历史诊断对照）：保留 `D+1` `low ≤ line` 按 `min(open, line)` 成交并校验 `open ≥ adj_stop` 且非一字跌停，严守 T+1 且不引入 `D+1` 收盘后信息。
  - **C / S(`T1,T2`)**：仅按 D 日收盘作观察对照，不计入模拟成交分组。
  - **`D+16` 跨窗一字跌停/停牌顺延与替代式破位滑点**：`analyze()` 加载窗口扩展至 `D+16`（16 个交易日）；开启 `stop_exit=True` 时遵守 A 股 `T+1`（`entry_day + 1` 起触发 `low < adj_stop`），若触发当日停牌或一字跌停锁死（`raw_high == raw_low and signal_limit_down is True`），当日禁止出局并顺延至后续首个非停牌且非一字跌停交易日 `exit_day` 按当日开盘价结算（触发首日即能卖时取 `min(open, adj_stop)`）；有效破位滑点取替代式 `max(stop_slippage_bps, 5.0)` bps（不叠乘普通卖出滑点）并受当日跌停前复权价下限钳制，再扣佣金与印花税；追索至 `as_of` 或窗口末仍未开板时按最后已知跌停收盘价扣费暂计浮亏，状态标 `"跌停锁死未开板"` 并**必须纳入 `summarize()` 的 `evaluated` 分母与大面率统计**。
- **真实费率与收益指标**：每个 `T+n` 对应建仓日后第 `n` 个评价日（`D+1` 建仓为 `D+n+1`，`tail_1430` W 轨 `D` 日建仓为 `D+n`）。默认费率对齐现行 A 股：买入乘数 `1 + 0.00025 + 5/10000`（万二五佣金 + 5 bps 普通滑点），正常卖出乘数 `1 − 0.00025 − 0.0005 − 5/10000`（含现行万五印花税；[paper.py](../backend/app/strategy/paper.py) 新建账户默认 `DEFAULT_STAMP_TAX_PCT` 亦同步为 `0.0005`），止损卖出改用上述替代式 `stop_slippage_bps`（默认 `25.0` bps）。给肉率统计自 T+1 至目标日最高价相对买入价涨幅 ≥5% 的比例（缺失期间已知触及计入命中，其余未知单列）；大面为收盘净收益 ≤−5%；结构破位需已确认 L1；赔率为正收益中位数与负收益绝对值中位数之比；各指标单列可评价分母，不顺延。实现见 [index_elliott_wave.py](../backend/app/indicators/index_elliott_wave.py)、[evening_report_backtest.py](../backend/app/services/evening_report_backtest.py) 和 [evening_report_sandbox.py](../backend/app/services/evening_report_sandbox.py)。

## 验收与审查边界

### 功能与专项验收用例

| 用例 | 应观察到的结果 |
| --- | --- |
| 同日概念 A 有 110 成员、成交额大但涨停 1 只；概念 B 有 20 成员、涨停 4 只且放量比 2.5 | B 的 `BranchScore` 高于 A，绝对成交额不改变排序 |
| 无连板但多只创业板 20cm 大涨的趋势分支 | `W` 计入 ≥7% 半权，`H` 由 10 日涨幅兜底，可进入 Top 5 |
| 分支最高板连续一字加速，D 日成交额 1.2 亿、近 5 日最大 6 亿（主板）；微盘股 5 日均 <1 亿 | 前者过前置流动性判总龙、因一字无换手入 C（`one_word_no_turnover`）；微盘股被前置流动性剔除 |
| 新晋分支低位首板在活跃轮动档 vs 收敛防御档 | 活跃轮动不判补涨；收敛防御可占补涨观察席位进入 C |
| 中军 D 日放量突破 20 日高点（无分钟）；总龙回撤 8%、站上多空线、缩量、收盘位置 0.60 | 中军只判 B，回踩未达标入 C；总龙入 B（`full`）并生成支撑与止损预案 |
| 处于 10 日重点监控期；周期为 `ebb` | 重点监控降 C（`abnormal_restricted`），一般异动不降级；`ebb` 下 A/B 为 0 全部入 C，`evening_a_attack` 暂停 |
| 第 1 名分支有 7 只合格股；输入含 D+1 行；上一交易日缺报 | 按槽位与分支上限最多留 5 只不递补；未来行不改 D 结果；缺报不影响 D |
| 除权、停复牌、L1 确认后弱量创新高；单股缺行后补齐 | 前复权骨架同基准、涨跌停用原始价；停牌不作破位或缩量；弱量新高关闭首波窗口；补齐后只登记 D 新启动，不回溯补登 |
| 概念齐全但行业失败或跳过；缺本轮概念；异动基准缺失后补齐 | 缺行业照常发概念名单并标行业缺失；缺概念不出报；缺异动基准不降 C，补数后历史视图恢复触发记录 |
| 同日自动与手动请求、跨午夜任务、读取旧口径定稿或损坏归档 | 一日一归档；跨午夜已提交任务按原 D 完成；非现行口径按无晚报且不删旧文件；归档损坏返回 `missing` |

页面验收：已在 1440×900 桌面与 390×844 窄屏核对晚报、回测工作台和竞价页；详情入口位于左侧固定股票列，两种视口可打开、滚动和关闭详情并归还焦点，无整页横向溢出，B 池完整预案与竞价含 C 开关均已验证。

### 审查边界（P1 / P2 判定）

本功能的问题只有**同时满足三项条件**才列为 P1/P2，报告时给出触发输入、预期与实际结果并说明局部降级为何不足：

1. 日常增量同步、真实盘后补缺、正常重试或页面读取即可复现。
2. 会选错股票、分错池、算错波次或低吸、重复发布、破坏已定稿报告，或使合法输入无法出报。
3. 无法通过对单股或单字段标记 `unknown` 隔离。

人为删改或截断内部文件、对已定稿历史改价、同日验收字段先后及临时撤回、跨年停采的日历拼接、构造同批矛盾报价或坏因子、叠加多个低概率故障，均以读取告警、局部缺失、接口不 500 和任务不中断为边界，不为这些场景扩写状态机或专项测试。交易日因果、价格单位、原子写入与一天一份定稿仍是硬验收条件。波次结构与 T5 的实际效果须结合前向样本持续核对。

### 效果验收与当前最新基线

- **长周期跨风格校准口径**：在冻结本地数据上以 [export_evening_baseline.py](../backend/scripts/export_evening_baseline.py) 跑 `mainline-track-v3` 8 个月滚动沙盒回放（`2026-04`～`2026-11`，共 **163/163** 完整交易日、0 缺口；其中 4–8 月 104 日用于参数校准与锁参，9–11 月 59 日作样本外独立盲测），检验主升、退潮、急跌与趋势分化四类市场结构。
- **`mainline-track-v3` 锁参校准基线（2026-12-07 实证）**：综合可交易池 `A + B + W + S(T0)` 8 个月共入选 **482 股次**、模拟成交 **248 笔**（`S(T0)` 74 笔全周期大面率 **`0.00%`**）：

| 对照口径（2026-04～2026-11，163 日） | 模拟成交笔数 | T+1 / T+2 / T+3 大面率 | T+3 / T+5 净收益均值 | T+3 / T+5 给肉率 |
| --- | ---: | --- | --- | --- |
| 综合可交易池（`stop_exit=False`） | 248 | 18.15% / 22.58% / 27.02% | +0.49% / +0.48% | 50.81% / 56.43% |
| 综合可交易池（`stop_exit=True`） | 248 | **13.31% / 14.11% / 14.52%** | +0.58% / **+0.72%** | 45.97% / 47.98% |
| 样本外 9–11 月（`stop_exit=False`） | 75 | 21.33% / 25.33% / 29.33% | −0.47% / −0.64% | — |
| 样本外 9–11 月（`stop_exit=True`） | 75 | **14.67% / 17.33% / 17.33%** | **+0.25% / +0.58%** | — |

- **已知限制与前向观察重点**：① 开启 T+1 路径止损后大面率显著压降、均值与样本外表现大幅改善，但呈现“截断尾部 + 右尾正偏”特征，实盘须严守止损并避免过早止盈；② `W` 轨（维持 `gem-washout-v1`）8 个月入选 27 只但按次日滞后 `MA5(D)` 仅成交 2 笔，其主战场在 14:30 尾盘确认与 `limit_up_micro` / 高砸盘席位过滤，上线后随每日分钟与龙虎榜积累在独立模拟盘（`evening_plan`）中持续前向验证。
- **`mainline-track-v5` 发版前历史回测门禁**：[export_evening_baseline.py](../backend/scripts/export_evening_baseline.py) 版本白名单已升级包含 `mainline-track-v5`，同步暴露 `--start / --end / --oos-start / --stop-exit / --dip-entry / --stop-slippage-bps / --pit-only` 参数及 `A+B+W+S(T0)` 综合可交易池分组统计；在具备完整历史分区与分钟数据的环境合入 `main` 发版前，须结合真实跌停顺延、替代式破位滑点与点时概念覆核综合与样本外表现。
