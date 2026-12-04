# 每日晚报 v4 开发实施文档

本文把[选股规格](evening-report-v4-mainline-plan.md)、[输入、定稿与个人记录](evening-report-optimization-plan.md)和[波次、低吸与异动规格](evening-report-dip-wave-spec.md)落到代码：逐文件说明保留、重写与删除范围，给出数据结构、函数边界、测试、提交顺序、参数校准和上线步骤。实现以三份规格为验收标准；本文与规格冲突时以规格为准，并同步修正本文。

## 1. 目标与边界

- **直接替换**：v4 取代现行选股实现，不保留双版本分派、不生成影子归档、不兼容旧定稿格式。旧口径文件留在磁盘、代码不读取也不删除。
- **复用不变的部分**：盘后就绪与验收、原子发布与一日一份、250 日波次 `compute_wave`、异动 `abnormal_rules.replay`、价格缺口、指数波浪、回测撮合与费用、个人星标与盈亏的存储方式。
- **不做的事**：不接入 L2 资金流；不新增数据集或供应商调用；生成过程不联网补采；不引入运行时版本开关；不为旧格式写兼容分支。
- **金融正确性约束**（[CONTRIBUTING.md](../CONTRIBUTING.md) 第 3 节）：涨跌停、连板与价格限制用原始价；收益、均线与波次用 D 基准前复权价；比例为小数；窗口按市场交易日；D 只读截至 D 的数据。

```mermaid
flowchart LR
    I["evening_report_inputs<br/>就绪输入 + 250日行情 + 分钟读取器"] --> O["evening_report_observation<br/>编排"]
    O --> V["evening_report_values<br/>个股变量帧"]
    O --> R["evening_report_regime<br/>周期路由"]
    O --> B["evening_report_branch<br/>四维分支 Top5"]
    O --> N["evening_report_niche<br/>流动性 / 生态位 / 配额"]
    O --> T["evening_report_tracks<br/>A 三件套 / B 低吸 / C"]
    T --> W["evening_report_wave + dip"]
    T --> X["abnormal_rules / price_gaps"]
    O --> E["evening_report_engine<br/>报告组装"]
    E --> S["archive / store 原子定稿"]
    S --> M["evening_report_monitor<br/>D+1 托管监控"]
    S --> K["tracking / backtest / auction / assistant / 前端"]
```

## 2. 现有代码处置

| 文件 | 处置 | 说明 |
| --- | --- | --- |
| `services/evening_report_rules.py` | 修改 | 三态工具保留；版本常量改为 v4（3.4 节） |
| `services/evening_report_classification.py` | 保留 | 排除词表不变，新增成员数下限在分支模块处理 |
| `services/evening_report_observation.py` | 重写 | 删除 `classify_role`、`allocate`、`_rank_themes`、`_lead_scores`、`_competition_tier`、`_sort_candidate`、`_choose_lead_metric`、`_label_candidate`；保留并改写 `apply_observation`（编排）、`variable_definitions`、`_position_details`（异动与缺口前移到分池前）；`stock_values` 移入新模块 |
| `services/evening_report_values.py` | 新增 | 个股变量（逐股字典 + 多日向量化帧） |
| `services/evening_report_regime.py` | 新增 | 周期路由纯函数 |
| `services/evening_report_branch.py` | 新增 | 分支四维、百分位、Top5、持续主线 |
| `services/evening_report_niche.py` | 新增 | 唯一归属、前置流动性、生态位、择优、配额 |
| `services/evening_report_tracks.py` | 新增 | A 位置与三件套、分钟特征、B/C 归池、次日预案 |
| `services/evening_report_monitor.py` | 新增 | D+1 托管盘中信号与监控规则 |
| `services/evening_report_dip.py` | 重写 | 删除环境、地位、承接、连板四道门，改为 B 池判定 `dip-rule-v5` |
| `services/evening_report_wave.py` | 保留 | 不改算法；`PARAMETERS` 继续供低吸与支撑使用 |
| `services/evening_report_engine.py` | 修改 | 去掉 `previous` 参数与 `role_state`；组装 v4 报告头 |
| `services/evening_report_inputs.py` | 修改 | 增加分钟读取器；`load_inputs` 其余不变 |
| `services/evening_report_audit.py` | 重写 | 决定链改为 `scope → branch → liquidity → niche → quota → pool` |
| `services/evening_report_archive.py` | 修改 | `SCHEMA_VERSION`、审计行与候选边界字段 |
| `services/evening_report_store.py` | 修改 | 只暴露现行口径定稿；`report_view` 字段 |
| `services/evening_report_jobs.py` | 修改 | 去掉读取上一份定稿；定稿后调用托管监控同步 |
| `services/evening_report_tracking.py` | 修改 | 旧口径共享库改名保留、新建现行库；推荐登记三池；概览分池 |
| `services/evening_report_backtest.py` | 修改 | 维度与买入基准；样本字段 |
| `services/evening_report_sandbox.py` | 修改 | 日历门槛 21 日；分钟读取器；忽略旧沙盒文件 |
| `services/evening_report_replay_coverage.py` | 修改 | 历史缺口说明窗口改为 6 日分支回算与 21 日放量基线 |
| `services/evening_report_observation_study.py` | 删除 | 旧同题材同名额基线依赖已删除的决定结构；`scripts/evaluate_evening_wave_starts.py` 只保留 T5 启动评价 |
| `services/evening_report_start_study.py` | 保留 | T5 启动评价不变 |
| `services/auction_board.py` | 修改 | 观察池字段与 C 池开关 |
| `api/evening_report.py` | 修改 | 回测参数枚举 |
| `custom/assistant/catalog/evening_report.py` | 重写说明与字段 | 技能文案与 `_candidate` 字段按 v4 |
| `main.py`（collector lifespan） | 修改 | 为托管监控绑定 `user_runtimes` |
| `strategy/monitor_rules.py` | 视核对结果修改 | 确认 `op=truth` 接受 `csgi_` 前缀（第 11 节） |
| 前端 `lib/api.ts`、`components/evening-report/*`、`pages/Evening*.tsx`、`pages/AuctionBoard.tsx` | 修改 | 第 6 节 |

## 3. 数据契约

### 3.1 输入

`EveningInputs`（`evening_report_engine.py`）保留现有字段，作如下调整：

| 字段 | 变化 |
| --- | --- |
| `prices` | 不变：250 日窗口，含前复权 OHLC、原始 `raw_open/raw_close/raw_high/raw_low`、`amount`、`volume`、`turnover_rate`、`consecutive_limit_ups`、`ma10/ma20/bull_bear_line/atr_14`、`formal`、`signal_limit_up` |
| `market` | 不变：须含 `phase` 与 `sentiment.classification.sentiment_state` |
| `minute_loader` | 新增，`Callable[[list[str], str], pl.DataFrame] \| None`。生产传入 `lambda symbols, day: repo.get_minute_by_dates(symbols, [date.fromisoformat(day)])`；测试传假实现；为 `None` 时所有分钟验证记 `unavailable` |
| `build_report(..., previous=...)` | 删除 `previous` 参数，`jobs.generate` 不再读取上一交易日定稿 |

### 3.2 报告结构

报告头（顶层字段）：

| 字段 | 内容 |
| --- | --- |
| `trade_date`、`as_of`、`next_trade_date`、`cutoff` | 不变 |
| `rule_version` / `selection_policy_version` / `scope_version` / `storage_version` | `evening-v4` / `mainline-track-v1` / 不变 / `evening-storage-v4` |
| `wave_rule`、`dip_rule_version`、`attack_rule_version` | 波次规则不变；`dip-rule-v5`；`attack-rule-v1` |
| `regime_route` | `{tier, phase, state, sentiment_state, pools: {A: [niche…], B: [niche…], C: true}, a_min_grade, no_open, reason}` |
| `branches` | 入围分支数组：`{id, name, rank, score, is_persistent, member_count, missing_count, dims: {W, H, P6, V, vol_ratio, n_cap}, pct: {W, H, P6, V}, selected_count}` |
| `market`、`provenance`、`industry_status`、`variable_definitions` | 不变 |
| `statistics` | `{scope_count, eligible_count, branch_count, liquidity_passed, niche_counts, pool_counts, selected_count, quota_excluded, zero_selection_reasons}` |
| `selected` | 入选证券代码，按展示顺序 |
| `records` | 入选股 + 仅因配额落选的生态位候选（`selected=false`） |
| `wave_starts` | 不变：D 新成立的第二段启动，涵盖未入选证券 |
| `audit` | 第 3.3 节 |

删除顶层 `role_state`、`observation_themes`、`sectors`（由 `branches` 取代）。

`records[].observation` 字段：

| 字段 | 内容 |
| --- | --- |
| `values` | 个股变量（`evening_report_values` 输出），未知为 `null` |
| `eligibility` | `judgement({研究范围, 正常交易, 资格允许观察, 当日正式价格})` |
| `board`、`regime` | `main`/`chinext`；`10%`/`20%` |
| `primary_branch`、`related_branches` | `{id, name, rank, score, is_persistent}` |
| `liquidity` | `{a_base, threshold, passed}` |
| `niche` | `{id, label, evidence: {条件: 三态与原值}, rank, sort_keys}` |
| `quota` | `{decision: selected/slot_full/branch_full/global_full, slot_limit, branch_limit}` |
| `pool` | `{id: A/B/C, reason_code, reason, no_open}` |
| `attack` | A 位置候选才有：`{position, grade: A1/A2/null, checks: {amount_ratio, residency, minute}, minute_coverage}` |
| `wave`、`dip` | `compute_wave` 输出；B 允许生态位才有 `dip` |
| `abnormal_move`、`price_gaps`、`risks` | 沿用现有结构；`risks` 新增“一般异动”“严重异动接近” |
| `next_day_plan` | A/B 才有：`{track, reference_prices, support_price, stop_price, stop_basis, floor_applied, trigger}`，价格为 D 日原始价 |
| `decision` | 审计决定链摘要（第 3.3 节） |

### 3.3 审计决定链

`decision.steps` 依次为 `scope`、`branch`（是否属于入围分支、唯一归属）、`liquidity`、`niche`、`quota`、`pool`，每步 `{step, status: passed/failed/unknown/not_executed, failed_reason_codes, unknown_reason_codes}`，沿用 `evening_report_audit._step`。审计范围为入围分支全部成员；`comparison_eligible` 改为“已获生态位”，`comparison_group` 改为 `[trade_date, branch_id, niche]`。审计与候选边界保留 730 天。

### 3.4 规则标识

`evening_report_rules.py`：`RULE_VERSION = "evening-v4"`、`SELECTION_POLICY_VERSION = "mainline-track-v1"`；`evening_report_dip.VERSION = "dip-rule-v5"`；`evening_report_tracks.VERSION = "attack-rule-v1"`；`evening_report_archive.SCHEMA_VERSION = "evening-storage-v4"`；审计模块各版本常量改为 v4 对应值。标识只用于报告头记录与读取过滤，不做多版本分派。

## 4. 后端模块设计

所有新模块为纯函数，不做 IO，依赖通过参数传入；三态比较统一用 `evening_report_rules.compare/all_of/any_of/judgement`，缺数返回 `None` 而不是 0。

### 4.1 `evening_report_values.py`：个股变量

```python
def stock_values(rows: dict[str, dict], calendar: list[str], halted: set[str]) -> dict
def values_frame(prices: pl.DataFrame, calendar: list[str], days: list[str], halts: dict[str, set[str]]) -> pl.DataFrame
```

- `stock_values` 从现 `evening_report_observation.stock_values` 平移，新增字段：`amount_mean_5d`、`amount_max_5d`、`amount_median_20d_prior`（D−20 至 D−1，有效日 ≥10）、`amount_ratio_20d`、`close_position`、`upper_shadow`（原始价）、`breakout_20d_close`（三态）、`return_20d_prior`（C(D−1)/C(D−21)−1）、`limit_up_count_5d`、`touched_limit_up`（D 日原始最高价 ≥ 当日涨停价，涨停价按 [price_limits.py](../backend/app/price_limits.py) 与当日制度计算）、`one_word_limit_up`（D 日涨停且 `raw_high = raw_low`）、`prev_one_word_limit_up`（D−1）。
- `values_frame` 用 Polars 一次性算出 `days`（D−4 至 D）每天每股的 `return_20d`、`identity_score`、`high_proximity`、`consecutive_limit_ups`，供总龙条件③回算。用 `rolling` 与 `shift` 按 `symbol` 排序计算，不在 Python 中逐日循环；停牌日与非正式行置空，端点缺失得 `null`。
- 单位：收益与比例为小数，成交额为元，`upper_shadow` 与 `close_position` 为小数。

### 4.2 `evening_report_regime.py`：周期路由

```python
TIERS = ("no_open", "defensive_converge", "ignite_repair", "active_rotation", "conservative")
def route(market: dict) -> dict  # 返回 3.2 节的 regime_route
```

- 优先级与各档允许生态位按[选股规格第 3 节](evening-report-v4-mainline-plan.md#3-第一步情绪周期路由)写成声明式常量表；`a_min_grade` 在保守档为 `"A1"`，其余为 `"A2"`。
- 读取 `market["phase"]`（缺失时读 `market["sentiment"]["classification"]["phase"]`）、`market["state"]`（`strong / lean_strong / range / lean_weak / weak / unavailable`）与情绪标签 `classification["sentiment_state"]`。沙盒历史缺少 `sentiment_state` 时直接按已知 `phase` 与 `state` 分档：`phase = unclassified` 且 `state ∈ {strong, lean_strong, range}` 进 `active_rotation`，`state ∈ {lean_weak, weak}` 进 `defensive_converge`；仅 `phase = unknown`、或 `phase = unclassified` 且 `state` 缺失／`unavailable` 时走 `conservative`。
- 生态位标识：`dragon`、`core_cap`、`relay`、`catch_up`、`chinext_elastic`；A 列表另含位置标签 `second_wave` 与 `dragon_turnover`，收敛防御档 A 只含 `catch_up_switch`（新晋分支高低切）。

### 4.3 `evening_report_branch.py`：分支四维

```python
def member_facts(prices, memberships, calendar, halts, *, window=27) -> pl.DataFrame
def branch_scores(facts: pl.DataFrame, day: str, calendar: list[str]) -> list[dict]
def rank_branches(inputs, calendar, halts) -> dict  # {"top": [...], "all": [...], "previous_top_ids": set}
```

- `member_facts`：概念成员（`source == "concept"`，按 `exclusion()` 与成员数 4～120 过滤）与最近 27 个交易日行情 join，得到每个 `(sector_id, date)` 的 `U`、`S`、`max_boards`、`ge2_count`、`rungs_filled`、成员成交额合计、`n_cap`（按板块门槛且当日收涨）、有效成员数、`missing_count`，以及成员日收益（供分歧日超额）。成员日事实沿用现行 `_member_days` 口径：涨停已知计 `U`；已知未涨停且涨幅可判定参与 `S`；停牌跳过；缺事实计缺数。27 日 = D−26 至 D，覆盖 D 与 D−1 两天各自需要的 21 日放量基线与 6 日持续性。
- `branch_scores(day)`：计算 `W`、`H`（含 10 日涨幅兜底，需成员 10 日收益）、`P6`（对 `day` 往前 6 日逐日求全市场概念 `W` 排名，取前 10 计数）、放量比与 `n_cap` 百分位合成 `V`；截面只取当日 `W ≥ 1.0`；平均秩百分位；按规格同分规则排序。
- `rank_branches`：对 D 与 D−1 各算一次，D 取前 5；`is_persistent = C_top10 ≥ 2 or id in D−1 前 5`。D−1 不在日历内或数据不足时只按 `C_top10` 判定并在分支上记 `persistence_partial`。
- 性能：只扫描 27 日 × 入选概念成员，聚合在 Polars 中完成；目标耗时为单日生成总时长的一小部分，用 `scripts/benchmark_evening_report.py` 验证。

### 4.4 `evening_report_niche.py`：归属、流动性、生态位与配额

```python
LIQUIDITY = {"main": 3.0e8, "chinext": 4.5e8}
CORE_CAP = {"main": 20e8, "chinext": 25e8}
SLOTS = {"dragon": 1, "core_cap": 2, "relay": 2, "catch_up": 1, "chinext_elastic": 1}
BRANCH_LIMIT = {1: 5, 2: 5, 3: 3, 4: 3, 5: 3}
GLOBAL_LIMIT = 15

def assign_primary(records, top_branches) -> None
def liquidity_check(values, board) -> dict
def classify_niches(branch, members, history, route) -> None   # 写 observation.niche
def rank_within_niche(branch, members) -> None
def allocate(top_branches, records) -> list[str]               # 返回 selected 顺序
```

- `classify_niches` 按规格 6.1 顺序判定；总龙先收集满足①②③的成员，按 6.2 择优取第一，其余继续判定后续生态位。条件③使用 `values_frame` 与 `member_facts` 回算 D−4 至 D−1 每天本分支的最高连板与②条件。
- 补涨的分支前提：`branch.is_persistent` 为真；或 `route.tier == "defensive_converge"` 且分支为新晋，此时生态位记 `catch_up` 并在 `evidence` 中标 `switch=True`。
- 容量中军的“10 日相对分支超额”与“分歧日超额”使用 `member_facts` 中的成员日收益：分支等权日收益为成员有效日收益的算术平均（剔除停牌与缺数成员）。
- `allocate` 先按槽位截断，再按分支上限按生态位顺序截断，最后按分支排名填充全市场 15 只；截断者写 `quota.decision`，保留在 `records` 中（`selected=false`）。不跨分支递补。

### 4.5 `evening_report_tracks.py`：位置分流

```python
VERSION = "attack-rule-v1"
def attack_position(values, wave, niche, day) -> str | None   # promotion / breakout / second_wave / dragon_turnover
def minute_checks(frame: pl.DataFrame, values, position) -> dict
def attack_grade(values, minute: dict) -> dict
def assign_pools(records, route, minute_loader, day) -> None
def next_day_plan(record) -> dict | None
```

- `assign_pools` 按规格 7.1 顺序处理：禁止开仓 → 严重异动（`abnormal_move` 的 `severe` 或重点监控期 `monitoring.active`）→ A 位置与三件套 → B（`dip.status == "full"`）→ C。异动回放必须在此之前完成，因此 `_position_details` 移到分池前，只对已入选股票执行。
- 分钟读取只发生一次：收集所有 A 位置候选，调用一次 `minute_loader(symbols, day)`；单股分钟根数不足 216（240 的 90%）记 `unavailable`。阳线成交额占比 = `close > open` 的分钟成交额 / 全天成交额；关键突破分钟按规格 7.2 选取，5 分钟放量 = 以该分钟为中心的 5 根成交量和 /（全天成交量 / 48），越界时用最近的 5 根。可复用 [intraday_features.py](../backend/app/strategy/intraday_features.py) 的会话对齐与 `naive` 时间处理，不另写时区逻辑。
- `attack_grade`：量能与驻留分别得到 `pass/edge/fail/unknown`，按规格定 A1/A2/不达标；路由 `a_min_grade == "A1"` 时 A2 改入 C（`attack_not_confirmed`）。
- `next_day_plan`：A 池止损 = `max(突破阳线最低价, 多空线)`，B 池止损 = `max(多空线 × 0.97, L1 或回调最低价)`，再与兜底价（A：D 收盘 × 0.93；B：支撑价 × 0.93）取较高者，`floor_applied` 标明是否触发兜底。价格取 D 日同基准值并同时保存 `basis_close`（同基准 D 收盘）：正常盘后 D 是最新交易日，前复权与原始价一致，托管监控直接使用；沙盒回放的 D 不是最新日，回测按 `价位 / basis_close` 的比例换算到评价基准，不直接比较绝对价。

### 4.6 `evening_report_dip.py`：B 池判定

```python
VERSION = "dip-rule-v5"
def dip_labels(wave: dict, values: dict, *, day: str, cutoff: str) -> dict
```

- 删除 `market`、`role`、`regime` 参数及环境、地位、承接、连板四道门、`branches`（加速豁免与放宽成交额）。
- 支撑检查从现 `_label_candidate` 抽出为 `support_check(values) -> (tri, evidence)`，放在本模块：贴 MA10 / MA20 / 多空线任一 ≤3% 且 `low_vs_previous ≥ 0`、`close_vs_open ≥ 0`，或 `rising_lows_3d`。
- 档位：首波回调门（`wave.first_pullback_eligible`）通过且五项质量全过为 `full`；门通过且量价证据、回撤、缩量、支撑至少一项通过为 `partial`；否则 `none`。主原因顺序：停牌与资料缺口 → 首波结构与回撤 → 首波质量。`REASONS` 删除 `phase_ebb`、`state_cold`、`ge2_zero`、`identity_gate_failed`、`amount_below_threshold`。
- 只对路由允许进入 B 的生态位调用；返回结构保留 `status`、`reason_codes`、`primary_reason`、`checks`，供页面、回测与助手使用。

### 4.7 `evening_report_observation.py`：编排

```python
def apply_observation(inputs, calendar, cancel) -> dict:
    halts = confirmed_halts(inputs)                     # 现有停牌证据合并
    records = build_records(inputs, calendar, halts)    # 资格 + stock_values + compute_wave + wave_starts
    route = regime.route(inputs.market)
    branches = branch.rank_branches(inputs, calendar, halts)
    niche.assign_primary(records, branches["top"])
    # 流动性 → 生态位 → 择优 → 配额
    for b in branches["top"]: niche.classify_niches(b, members_of(b), history, route); niche.rank_within_niche(b, members_of(b))
    selected = niche.allocate(branches["top"], records)
    position_details(inputs, selected_records, calendar)  # 异动、缺口、风险，前移到分池前
    for r in niche_records: r.observation["dip"] = dip.dip_labels(...) if B 允许
    tracks.assign_pools(niche_records, route, inputs.minute_loader, day)
    for r in selected_records: r.observation["next_day_plan"] = tracks.next_day_plan(r)
    audit = annotate_audit(inputs, records, branches)
    return {"records", "selected", "branches", "route", "audit", "wave_starts"}
```

- 每个阶段前调用 `cancel()`，保持现有取消语义。
- `compute_wave` 只对通过资格的范围内股票运行（现状即如此），结果同时用于 A 位置的二波启动与 B 池判定。
- `variable_definitions` 补充 3.2 节新变量的公式与单位，`WAVE_VALUE_FIELDS` 不变。

### 4.8 `evening_report_engine.py`：报告组装

- `build_report(inputs, cancel_check=None) -> dict`：校验日历至少 27 个交易日（分支两日窗口），不足时抛出明确错误。组装 3.2 节报告头；`summary` 改为“`{分支数}`个主线分支，A`{a}`只、B`{b}`只、C`{c}`只”；路由为禁止开仓档时追加“周期禁止开仓”。
- `statistics.zero_selection_reasons`：无有效分支、分支内无生态位、全部被流动性剔除分别给出原因。

### 4.9 `evening_report_inputs.py`

- `load_inputs` 不变；在 `jobs.generate` 与沙盒构造 `EveningInputs` 时传入 `minute_loader`。读取失败（文件不可读、列缺失）返回空帧并记日志，不中断生成。
- `save_ready` 与 `require_ready` 不变。

## 5. 存储、任务与读取方

### 5.1 归档与读取（`evening_report_archive.py`、`evening_report_store.py`）

- `split_report`：`_REPORT_FIELDS` 增加 `regime_route`、`branches`、`attack_rule_version`，删除 `role_state`；永久报告的 `records` 为入选股与配额落选的生态位候选；审计行 `_audit_row` 读取 3.3 节决定链；候选边界的 `scope` 改为 `niche_qualified_before_quota`。
- `EveningReportStore.original_metadata`：指针条目的 `selection_policy_version` 不等于现行值时返回 `None`（并记一次 debug 日志），因此 `get`、`has_original`、`audit` 等只看到现行定稿。`dates()` 同样过滤。
- `save`：目标日已存在旧口径指针时拒绝写入并报错“该日已有旧口径定稿”，不覆盖（上线步骤保证切换日 16:00 前部署，正常不会触发）。
- `report_view`：返回字段加入 `regime_route`、`branches`、`attack_rule_version`，删除 `sectors` 相关投影与 `ranking_evidence`、`membership_change` 处理。

### 5.2 任务（`evening_report_jobs.py`）

- `generate`：删除读取上一交易日定稿；构造 `minute_loader`；`build_report(inputs, cancel_check=check)`。定稿与 `_notify_final` 之后调用 `evening_report_monitor.sync_after_publication(data_dir, report)`，异常只记日志。已发布定稿的复用路径（`original` 存在）同样调用一次，使重复请求可补刷托管监控。
- 其余流程（就绪核验、准备、取消、跨午夜、尝试记录、`after_job`、跟踪派生、保留期）不变。

### 5.3 D+1 托管监控（`evening_report_monitor.py`）

```python
MANAGED_BY = "evening_report"
SIGNAL_ID = "evening_attack_5m"            # 列名 csgi_evening_attack_5m
def desired_rules(report: dict) -> list[dict]
def sync_after_publication(data_dir: Path, report: dict) -> dict
def bind_runtime(registry) -> None          # collector lifespan 调用一次
```

- **管理员范围**：`auth.get_store().list_active_users()` 中 `role == "admin"` 的账号，逐个在 `user_scope(UserContext(...))` 内写入各自私有目录。
- **盘中信号**：`custom_signals.save_one` 写入 `{id: "evening_attack_5m", name: "晚报A池5分钟弱转强", kind: "entry", timeframe: "intraday", enabled: true, min_bars: 5, conditions: [{left: "vol_ratio_5m_today", op: ">=", right: 2}, {left: "price", op: ">", right: "field:vwap"}, {left: "pct_vs_prev_close", op: ">", right: 0}], managed_by: "evening_report"}`，写入前调用 `custom_signals.validate`，随后 `custom_signals.invalidate_intraday_cache(data_dir)`。已存在且内容相同时不重写。
- **规则**（全部带 `managed_by: "evening_report"` 与 `source: {trade_date, version}`，经 `monitor_rules.normalize` 与 `validate` 后 `save_one`）：
  - `evening_a_attack`：`type: "signal"`、`scope: "symbols"`、`symbols: A 池`、`conditions: [{field: "csgi_evening_attack_5m", op: "truth"}]`、`severity: "warn"`、`cooldown_seconds: 1800`；
  - `evening_b_<代码小写下划线>`：`type: "price"`，`conditions: [{field: "close", op: "<=", value: 支撑价 × 1.01}, {field: "close", op: ">=", value: 止损价}]`、`logic: "and"`、`severity: "info"`、`cooldown_seconds: 3600`；
  - `evening_stop_<代码小写下划线>`：`type: "price"`，`conditions: [{field: "close", op: "<", value: 止损价}]`、`severity: "critical"`、`cooldown_seconds: 86400`。
- **替换算法**：读取 `monitor_rules.load_all` 中 `managed_by == "evening_report"` 的规则；不在期望集合中的删除；期望集合逐条写入。写入时保留已有规则的 `enabled`：若旧规则 `enabled == false` 且无 `paused_reason`，视为管理员手动停用，保持停用；A 池为空时 `evening_a_attack` 写 `enabled: false, paused_reason: "当日无A池标的"` 并保留上一份标的（满足 `scope=symbols` 非空校验），下一次有标的时清除 `paused_reason` 并恢复启用。
- **运行时重载**：`bind_runtime` 保存 collector 的 `app.state.user_runtimes`；同步后对每个管理员调用 `registry.get(user).monitor_engine.set_rules(monitor_rules.load_all(data_dir))`，与 `api/monitor_rules._sync_engine` 同口径。web 进程或未绑定时只写文件。
- **分钟采集**：`ordinary_minute.collection_pool` 已把启用规则的标的纳入普通分钟池，无需改动。
- **价位口径**：托管价格规则使用 D 日价位，若 D+1 为除权日，提醒价与实际价格存在偏差，详情页与规则名称注明“按 D 日价位”。

### 5.4 推荐后跟踪（`evening_report_tracking.py`）

- `_schema` 增加 `meta(key TEXT PRIMARY KEY, value TEXT)`；`recommendations` 增加 `pool TEXT NOT NULL`、`niche TEXT`。
- `refresh_tracking` 开始时读取共享库 `meta.selection_policy`：文件存在但该值不等于现行值（含旧库无此表）时，在 collector 写入槽内用 `os.replace` 把 `tracking.sqlite3` 改名为 `tracking.legacy.sqlite3`（已存在同名文件时拒绝并记日志，不覆盖），再新建共享库、写入现行值并从现行定稿登记。旧库只供手工回看，代码不再打开；账号个人库 `records.sqlite3` 不动。
- `_selected` 改为返回全部 `selected` 记录（A、B、C 都登记），`_register` 写入 `pool` 与 `niche`；episode 规则不变。
- `personal_overview.performance` 改为 `{pool: {window: 统计}}`，另保留全部汇总；`personal_history` 返回 `pool`、`niche` 供筛选。
- `audit_cohorts.comparable` 对应“已获生态位”，`comparison_group` 存 `[trade_date, branch_id, niche]`。

### 5.5 回测与沙盒（`evening_report_backtest.py`、`evening_report_sandbox.py`、`api/evening_report.py`）

- API：`dimension: Literal["wave", "dip", "pool", "niche", "emotion", "appearance", "star"] = "wave"`（删除 `role`）；`basis: Literal["auto", "next_open", "support_touch", "report_close"] = "auto"`。
- `compact_sample` 增加 `pool`、`niche`、`next_day_plan.support_price/stop_price/basis_close`；`sample_group` 新增 `pool`（A 进攻 / B 低吸 / C 观察）与 `niche`（总龙 / 容量中军 / 接力 / 补涨 / 20cm 情绪）分组，删除角色分组。
- `evaluate_sample`：`basis == "auto"` 时 A 用 `next_open`、B 用 `support_touch`、C 用 `report_close` 且状态标“观察样本”；显式指定基准时 C 仍只用 `report_close`。`support_touch` 优先用 `next_day_plan.support_price × 评价基准 D 收盘 / basis_close` 换算支撑价，缺失时沿用现有 MA10 / 多空线距离换算。
- 实盘池：`store.get` 已只返回现行定稿，无需额外过滤。
- 沙盒：`replay` 构造 `EveningInputs` 时传入 `minute_loader`，快照 `market` 同时保存 `phase` 与 `state`；日历门槛从 5 日改为 27 日；读取 `sandbox_path` 文件时 `selection_policy_version` 不是现行值视为未回放；回放不调用托管监控与跟踪。`evening_report_replay_coverage.history_price_gaps` 的说明窗口改为分支回算所需的 D−26 至 D。

### 5.6 竞价看板与 AI 助手

- `auction_board.overview` 新增参数 `include_observation: bool = False`；`selected` 取 A、B 池，`include_observation` 时含 C；每行写 `evening_pool`、`evening_niche`、`branch_name`、`reference_price`、`stop_price`，删除 `wave_phase`，`dip_status` 仅 B 池有值。API 与前端相应增加开关。
- `custom/assistant/catalog/evening_report.py`：`SkillSpec` 文案改为 v4 五步口径（路由档位、四维分支、五生态位与配额、三池判定与次日预案）；`_candidate` 返回 `primary_branch`、`niche`、`pool`、`attack.grade`、`dip.status`、`next_day_plan`、`quota.decision`；`_theme_summary` 改为读取 `branches` 与 `regime_route`，删除 `evening-v1` 分支；`explain_evening_stock` 的同组竞争者按 `[branch_id, niche]` 取同位候选与配额截断原因。

## 6. 前端改造

| 文件 | 改动 |
| --- | --- |
| `lib/api.ts` | `EveningReport` 增加 `regime_route`、`branches`、`attack_rule_version`，`statistics` 增加 `pool_counts`、`niche_counts`，删除 `sectors`；`EveningObservation` 删除 `role`、`daily_role`、`role_status`、`conditions`、`theme_lead_evidence`、`rank_within_theme_role` 等旧字段，新增 3.2 节字段；`EveningPersonalRecord` 增加 `pool`、`niche`；`EveningFeedbackOverview.performance` 改为按池；回测参数类型更新 `dimension` 与 `basis`；竞价看板行类型增加 `evening_pool`、`evening_niche`、`branch_name`、`reference_price`、`stop_price` |
| `components/evening-report/EveningReportContent.tsx` | 删除“首版定稿无观察变量”的兼容渲染；新增路由横幅、分支摘要；按 A、B、C 三个分区各渲染一个 `StockDataTable`，分区标题显示数量；列按[页面约定](evening-report-optimization-plan.md#页面与个人记录)；A 行显示等级与次日预案，B 行显示低吸档位与次日预案，C 行显示原因 |
| `components/evening-report/EveningFilters.tsx` | `roleLabels` 改为 `nicheLabels`，新增 `poolLabels`；筛选键 `role`→`niche`、`roleStatus`→`pool`；低吸筛选只匹配 B 池行；历史页同样支持池与生态位 |
| `components/evening-report/EveningObservationDetails.tsx` | `EveningAllocationRank` 改为显示分支排名、生态位名次与配额决定；详情新增分支四维分解、生态位证据、A 三件套与分钟覆盖、B 逐项检查、次日预案；`phaseLabels` 保留 |
| `pages/EveningReport.tsx` | 竞价看板之外的结构不变；把 `regime_route` 横幅放在内容区顶部；托管监控说明文案（“已为管理员开启次日盘中提醒”）只对管理员显示 |
| `pages/EveningHistory.tsx` | “题材 / 角色”列改为“分支 / 生态位 / 池” |
| `pages/EveningFeedbackOverview.tsx` | 推荐后价格表现表按 A、B、C 分三段，另保留合计 |
| `components/evening-report/EveningBacktestWorkbench.tsx` | 维度下拉加“池子”“生态位”，删除“角色”；买入基准默认“按池自动”，C 池提示只作收盘观察 |
| `pages/AuctionBoard.tsx` | “昨日晚报”池显示分支、生态位、所在池、参考价、止损价；新增“含 C 池”开关，开关进入查询键 |

- 查询键沿用 `QK.eveningReport`、`QK.eveningReportStatus`、`QK.eveningPersonal` 等，不新增平行键；竞价看板开关加入其现有查询键参数。
- 加载、空数据、错误、禁止开仓（A、B 空、C 有数据）、全部为空五种状态都需在页面上可区分。
- 桌面与窄屏检查三分区表格的横向滚动和固定反馈列。

## 7. 测试计划

在规则所属层测行为，不锁私有调用链（[CONTRIBUTING.md](../CONTRIBUTING.md) 1.1 节）。固定样本放在测试内构造，覆盖原始价与前复权价分离、停牌、缺数与未来行。

| 测试文件 | 处置 | 覆盖 |
| --- | --- | --- |
| `test_evening_report_values.py` | 新增 | 新变量的固定样本数值；成交额窗口缺数；收盘位置在 H = L 时未知；`values_frame` 与逐股 `stock_values` 在同日结果一致 |
| `test_evening_report_regime.py` | 新增 | 五档优先级（如 `rally + hot_fragile` 为收敛防御、`climax + cold` 为禁止开仓）；`unclassified × state` 强弱分档；`sentiment_state` 缺失（沙盒场景）不误退保守档；各档允许生态位；`phase=unknown` 为保守档 |
| `test_evening_report_branch.py` | 新增 | 规格 11.1 前两个用例；`W` 互斥与半权；梯队档位与趋势兜底；`P6` 的 Top10 计数；放量比基线不足为 `None`；平均秩、M = 1；同分规则；持续主线两条路径；缺数不当 0 |
| `test_evening_report_niche.py` | 新增 | 前置流动性保护缩量一字总龙与剔除微盘；总龙三条件与“每分支至多 1 只”；中军门槛分板；补涨限持续主线与高热收敛例外；择优键与未知排后；槽位、分支、全市场截断及 `quota.decision`；不跨分支递补 |
| `test_evening_report_tracks.py` | 新增 | 判定顺序（禁止开仓、严重异动、A、B、C）；一般异动不降级；一字板进 C；三件套 A1、A2、不达标；分钟缺失与根数不足为 `unavailable`；保守档 A2 进 C；次日预案止损与 7% 兜底；输入含 D+1 行时结果不变 |
| `test_evening_report_dip.py`（或现有低吸用例所在文件） | 重写 | `dip-rule-v5` 三档；规格 11 节 L0 = 10、H1 = 12 的样例仍为 `full`；单一回调样本不能 `full` |
| `test_evening_report_observation.py` | 重写 | 端到端编排：分支 → 生态位 → 配额 → 分池；`selected` 顺序；上一交易日缺报与不缺报结果一致 |
| `test_evening_report_engine.py` | 重写 | 报告头字段与版本标识；`summary` 与禁止开仓文案；日历不足 27 日报错 |
| `test_evening_report_audit.py`、`test_evening_report_storage.py` | 重写 | 决定链与步骤计数；永久报告与候选边界字段；旧口径指针读取为 `None`、`dates()` 过滤、`save` 遇旧指针拒绝 |
| `test_evening_report_tracking.py` | 修改 | 三池登记与 `pool` 字段；旧口径共享库改名保留、同名旧库已存在时不覆盖、个人库不变；概览按池统计 |
| `test_evening_report_backtest.py`、`test_evening_replay_coverage.py` | 修改 | `pool`、`niche` 分组；`auto` 基准按池；C 池不模拟买入；支撑价按 `basis_close` 换算；旧沙盒文件视为未回放 |
| `test_evening_report_monitor.py` | 新增 | 期望规则生成；替换与删除；A 池为空时暂停与恢复；手动停用保持；只写管理员账号；规则通过 `monitor_rules.validate`；未绑定运行时只写文件 |
| `test_evening_report_infra.py` | 修改 | 托管监控同步失败不影响定稿与通知；复用已发布定稿时补刷 |
| `test_evening_report_start_study.py` | 修改 | 删除 `compare_observations` 相关用例，保留 T5 |
| `test_auction_board.py`、助手相关测试 | 修改 | 新字段与 C 池开关；工具返回 v4 字段 |
| 前端 `EveningReport.test.tsx`、`EveningPersonal.test.tsx`、`AuctionBoard.test.tsx` | 修改 | 三分区渲染、路由横幅、禁止开仓状态、筛选、按池概览、竞价开关 |

验证命令：

```bash
cd backend
uv run pytest tests/test_evening_report_*.py tests/test_evening_replay_coverage.py tests/test_abnormal_rules.py tests/test_auction_board.py tests/test_monitor*.py -q
uv run ruff check app/services/evening_report_*.py app/services/auction_board.py app/api/evening_report.py app/custom/assistant/catalog/evening_report.py
uv run python scripts/benchmark_evening_report.py   # 单日生成耗时与峰值内存
cd ../frontend && pnpm build && pnpm vitest run src/pages/EveningReport.test.tsx src/pages/EveningPersonal.test.tsx src/pages/AuctionBoard.test.tsx
cd .. && git diff --check
```

## 8. 提交顺序

每步独立可审查，提交前跑对应测试；中间提交允许页面暂时显示旧字段缺失，但后端测试必须全绿。

| 步骤 | 内容 | 完成判据 |
| --- | --- | --- |
| P0 | 工作区现有未提交的晚报与异动改动在 `develop` 验证并提交；新建 v4 分支 | 现有测试全绿，工作区干净 |
| P1 | 方式 B 基线：先将本机日常行情、除权、指标、环境与概念分类同步至最新交易日，再用现行代码对最新收盘日往前第 65～第 6 个交易日跑本机沙盒回放，导出统计填入第 9 节表格 | 锁定起止日期、基线数字与导出时间写入本文 |
| P2 | `evening_report_values.py`、规则常量、`evening_report_regime.py` | 对应新测试通过 |
| P3 | `evening_report_branch.py` | 分支测试通过；用最近 20 个交易日本地数据人工抽检 Top5 |
| P4 | `evening_report_niche.py` | 生态位与配额测试通过 |
| P5 | `evening_report_dip.py` 重写、`evening_report_tracks.py` | 低吸与分池测试通过 |
| P6 | 编排、引擎、审计、归档与读取过滤；删除旧选股函数、`observation_study` 及其测试 | 引擎、存储、审计测试通过；基准脚本耗时与内存记录在提交说明 |
| P7 | 跟踪库切换、回测与沙盒、竞价看板、助手、API | 对应测试通过 |
| P8 | 托管监控模块、collector 绑定、`csgi_` 校验核对 | 监控测试通过；本地以管理员账号生成一次晚报，监控中心可见托管规则 |
| P9 | 前端全部改动 | `pnpm build` 与相关 Vitest 通过；桌面与窄屏手工检查 |
| P10 | 沙盒回放与参数校准，回写选股规格第 10 节 | 第 9 节通过条件满足 |
| P11 | 文档收口与去过渡措辞：选股规格改名 `evening-report-selection.md`、输入定稿文档改名 `evening-report.md`，长期契约并入对应文档并删除本实施文档，清理正文“v4／旧口径／初值”过渡字眼（仅保留报告头数据标识说明），同步全仓链接与 `ARCHITECTURE.md`、`REPO_MAP.md` 模块清单 | 链接与锚点校验 0 错误，`git diff --check` 通过 |
| P12 | 合入 `main` 发布上线 | 交易日 16:00 前 CI 通过并完成预发验收 |

## 9. 参数校准与效果验收

- **窗口（方式 B 同源沙盒）**：先将本机日常行情、除权因子、指标、市场环境与概念分类同步至最新交易日并保持锁定，取最新收盘日往前**第 65 至第 6 个交易日**（共 60 个报告日，预留末尾 5 日算满 T+5），其中前 40 日用于校准初值，后 20 日只做验证，避免参数前视。
- **基线**（P1 填写，改代码前用现行引擎对上述 60 日窗口运行本机沙盒回放 `pool=sandbox`，分别记录 `next_open` 与 `support_touch`）：

| 指标 | T+1 | T+3 | T+5 |
| --- | --- | --- | --- |
| 样本数 | 待填 | 待填 | 待填 |
| 大面率（收盘净收益 ≤ −5%） | 待填 | 待填 | 待填 |
| 收盘净收益均值 / 中位数 | 待填 | 待填 | 待填 |
| 给肉率（最高价 ≥ +5%） | 待填 | 待填 | 待填 |

- **回放**：同一窗口沙盒回放 v4，A 池按次日开盘、B 池按支撑触达统计，C 池只记收盘观察；单列分钟覆盖率，A1 与 A2 分开报告。
- **校准对象**：选股规格第 10 节中标为“初值”的参数。每次只调整一组参数，记录调整前后的入选数、分池数与验证段指标；不为单个日期调参。
- **通过条件**：同选股规格 [11.2 节](evening-report-v4-mainline-plan.md#112-效果验收)。回放使用当前概念快照，结论注明该偏差，并在上线后 20～30 个交易日的前向样本中复核。

## 10. 上线步骤

1. **本地（`develop`）**：完成 P0～P10 后，在交易日 16:00 前重启 web 与 collector；16:00 后自动盘后与晚报生成第一份 v4 定稿。核对页面三分区、路由横幅、托管规则、观察历史（旧跟踪库已改名保留、新库只含 v4 推荐）与回测工作台。
2. **预发（`main`）**：合入 `main` 后由 CI 自动发布。选择交易日 16:00 前完成发布，保证当天的晚报由 v4 生成；若当日已在发布前生成旧口径定稿，该日保留旧文件且页面显示无晚报，次一交易日起正常。
3. **数据**：本次不新增数据集，不需要向远端同步任何数据；远端账号、个人记录、监控与配置均不覆盖。托管监控在远端第一份 v4 定稿后自动为远端管理员创建。
4. **旧文件**：旧定稿（`reports/`、`archive/`）、旧跟踪库（改名后的 `tracking.legacy.sqlite3`）与账号个人库长期保留，不清理、不迁移，需要时直接打开文件回看。旧沙盒文件在管理员对同一日重新回放时被现行结果覆盖。
5. **回退**：如上线后发现阻断问题，按常规回滚代码版本；旧代码无法正确展示 v4 定稿，回滚期间晚报页可能显示异常或缺报，修复后重新发布即可恢复，无需数据迁移。

## 11. 风险与实现时核对

- **`csgi_` 监控条件校验**：`monitor_rules._is_signal_field` 的前缀为 `signal_`、`csg_`，`csgi_evening_attack_5m` 是否能通过 `op=truth` 校验需在 P8 先用测试确认；不通过时把前缀判断改为与 `intraday_signals.uses_intraday_signals` 一致，并补监控校验测试。
- **分钟覆盖稀疏**：历史 D 日分钟只覆盖当时的自选与监控标的，A1 在回放中会偏少。按规格 A1 必须分钟验证达标，结论需按分钟覆盖分层，不能把 A2 的表现归给 A1。
- **概念快照回看**：沙盒用当前概念成员回放历史，分支四维、持续性与总龙回算都受影响；效果结论以前向样本为准。
- **D+1 除权**：托管价格规则使用 D 日价位，D+1 除权时提醒价偏离；已在规则名称与详情注明，暂不处理复权换算。若除权导致误提醒影响使用，再在托管同步中读取次日除权事件（触发条件：一个月内出现两次以上误提醒）。
- **性能**：分支模块对 27 日窗口做全概念聚合，`values_frame` 对 5 日做向量化回算；P6 记录基准耗时与峰值内存，目标为单日生成总耗时不超过现行实现的 1.5 倍。
- **配额全市场截断偏向前排分支**：按分支排名填满 15 只后，第 4～5 名分支可能为空。这是规格选择的“强者优先”，如前向观察显示弱分支经常被挤空且错过行情，再评估按排名轮转分配。
- **文档同步**：实现中若发现规格无法落地或口径需调整，先修改规格与本文，再改代码；完成后在 `ARCHITECTURE.md`、`REPO_MAP.md` 更新模块清单与测试入口。
