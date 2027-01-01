# 每日晚报 v5 准确率校准、执行对齐与四段式复盘闭环开发规格

2026-12-30 · 开发架构设计（评审定稿）。本文是解决每日晚报、回测/模拟盘执行链路、四段式白盒复盘及 AI 分析模块准确率缺陷的**唯一实施蓝图**。实施完成后须同步回写 [evening-report.md](evening-report.md)、[postmarket-pipeline.md](postmarket-pipeline.md)、[REPO_MAP.md](REPO_MAP.md) 与 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 1. 目标、核心原则与版本覆盖策略

### 1.1 要根治的八项准确率与失真缺陷

1. **回测概念前视穿越**：沙盒回放使用回测当日 `ext_gn_ths` 快照回看历史，提前聚拢事后才被归入新题材的赢家。
2. **回测止损乐观失真**：`D+2..D+6` 止损未校验一字跌停锁板，允许在无流动性的跌停板上按开盘/止损价平仓逃生，且漏计破位冲击滑点与真实税费。
3. **硬阶跃过拟合与规格漂移**：60+ 个硬编码布尔阈值造成严重跳档悬崖，固定涨停/连板家数不适应市场扩容，且 S/W 轨生产代码与规格文档已发生实质参数漂移。
4. **指数实时波浪误扣仓与 P 池无超额**：上升推动浪后的正常浅回撤被 `index_elliott_wave` 标为 `"下杀 · 锯齿"` 误扣 20% 仓位；P 池纯几何横盘未过滤无题材冷门股与高位对倒放量。
5. **低吸逆向选择与 `paper_auto` 执行错位**：静态均线触线即买导致强股踏空、弱股接飞刀；模拟盘 `09:25` 未拦高开/异动预警即全买，默认 `next_open` 导致 `D+2` 盘中止损延迟至 `D+3`，且非管理员账号缺失托管止损事件。
6. **四步复盘跨步信息坍缩与实体漂移**：环节间仅传 80 字摘要导致第 3 步 `branch_verdicts` 未传给第 4 步；未校验输出 `sector_id / symbol` 白名单导致晚报影子徽章静默丢失。
7. **第 2～4 步同义反复与记忆漂移**：第 2～4 步缺细粒度 `DataFactId` 门控、分时首封先后时序及 `news_catalyst` 催化输入；复盘裁决与长期记忆卡无 `D+1/D+3` 客观胜率核销闭环。
8. **其他 AI 报告能力错配**：`stock_analyzer` 让 LLM 肉眼啃 90×28 浮点数表而不注入现成箱体/缺口/断层/波次/异动结构，且模拟盘持仓建议与系统红线冲突；`concept_rotation_analyzer` 用 `rank_std` 伪推机构/游资。

### 1.2 核心原则与直接覆盖策略（无旧版兼容包袱）

- **直接升级覆盖，绝不报错**：直接切换 `SELECTION_POLICY_VERSION = "mainline-track-v5"`、`RULE_VERSION = "evening-v5"`、`slow-climb-v2`、`gem-washout-v2`、`consolidation-v2`、`recap-pipeline-v2`。**不做旧版选股逻辑双轨并存或历史定稿迁移**；磁盘遗留数据在全链路读取时必须优雅降级：① 历史日期旧 `v4` 晚报定稿按“该日无现行晚报”返回 `unpublished`；若发版当日（`day == cn_today()`）早些时候已落盘旧 `v4` 指针，`EveningReportStore.save()` 允许自动/手动任务直接原子切换同日指针至 `v5` 新归档（保留旧 `.json.gz` 实体文件不删、不抛 `ValueError`，历史日期指针仍只读不改）；② `tracking.sqlite3` 保留符号链接拒绝校验并清理旧 `-wal / -shm` 伴生文件后经 `os.replace` 安全原子覆盖备份重建；③ 旧复盘归档与旧 `intraday_slots` 缺新字段时补确定性默认值（第 1 步缺 `direction_bias`、第 2 步缺 `regime_preference` 均补 `None` 不参与核销；第 4 步 `stock_warnings` 条目缺 `polarity` 按历史预警原义默认补 `"negative_warning"`；旧 `09:25` 槽缺 `recap_risk` 补 `{branch_falsified: False, stock_warned: False, tags: []}`）；④ `recap_memories.json` 仅在 `ensure_seeded()` 写盘（读接口仅内存补齐不写盘），对 `revision == 1` 且 `data_requirements is None` 的内置 `M01`–`M06` 原位幂等补齐 `invalidation_condition` 与 `data_requirements`（不递增 `revision`、保留用户原 `enabled` 开关）；⑤ 在阶段 B 切换 `mainline-track-v5` 的同一提交中同步升级 `export_evening_baseline.py` 版本白名单（阶段 A 同步暴露 `--dip-entry / --stop-slippage-bps / --pit-only` 参数）并清理前后端硬编码的 `"v4 晚报"` 文案，消除任何跨阶段失配窗口，确保全站零 HTTP 500。
- **零未来函数铁律**：历史概念按 `date <= D` 点时读取；历史缺股票 1 分钟 K 时严禁借用 `D` 日 `15:00` 收盘价或 `D+1` 收盘位置倒推盘中/尾盘是否买入；`Recap Scorecard` 与记忆卡胜率全部由零 LLM 的确定性收盘事实核算，且窗口一旦完成核销即不可变冻结。
- **LLM 与确定性计算严格分工**：Polars 负责一切价格、几何结构、时间先后与统计分位；LLM 只负责消费已算好的结构事实与巨潮官方公告标题做跨维证据交叉推理，且输出枚举与实体 ID 必须经代码强校验。

### 1.3 端到端闭环架构流

```text
[盘后 collector 主管道]
  步骤 7 commit_prepared_preset/sync_classifications(target_day=D) -> 顶层快照 + ext_gn_ths/timeseries/date={D}/
  步骤 8 regime/phase(120日滚动分位) + 良性回踩波浪 + limit_up_micro + 盘眼快照(含active_non_st/cyb_above_ma5) -> 晚报就绪
  步骤 14 晚报 v5 定稿 (平滑心法扣仓 + A/B/C + W-v2/S-v2 + P-v2) -> 原子发布
  步骤 15 跟踪库安全同步 + Recap Scorecard 自动核销 D-1 / D-3 (步骤 16 / 手动运行切片前亦同步幂等执行防竞态)
  步骤 15.5 有界预取巨潮公告 (Top5分支领涨+异动样本 <=20股, 20s预算, [as_of-5d..as_of]因果截断)
  步骤 16 四步白盒复盘 v2 (必填枚举 + 跨步透传 branch_verdicts + 当日/前日首封时序 + news_catalyst + ID强校验)

[次日 D+1 盘中执行与模拟盘闭环]
  OrdinaryMinuteService 自动纳入晚报可交易池(A/B/W/S-T0) + 晚报止损持仓股 + D-1首板创业板(300/301)采 1m 线
  09:25 盘前网关 -> 竞价实时跌停定标 + 拦截 abandon/skip/chase_guard/caution + 透出前日复盘证伪风险标记
  QuoteService -> 每分钟共享晚报盘中评估器 (同源驱动管理员托管提醒与全活跃用户 paper_auto, 下单当轮立即撮合)
    ├─ A 池: evening_attack_5m 成立 -> market 即时买单
    ├─ B / S(T0) (及前日未建仓 W): 触支撑带 + 5m 收阳站回 min(VWAP, 支撑) -> market 即时买单
    ├─ 14:30 尾盘槽 (实时重算 decision 门控; 当日新 W 主开仓 + 前日 B/S 先手): 守支撑且 >= 0.99*VWAP -> market 即时买单
    └─ T+1 可卖持仓破 evening_stop_price -> market 即时卖单(含除权碎股全平; 封死跌停静默待机至翘板/次日开板即卖)
```

## 2. 点时概念历史库与回测真实撮合校准

### 2.1 点时概念归档（复用 `SectorReviewReader` 原生 `timeseries` 分区）

[sector_review_reader.py](../backend/app/tickflow/sector_review_reader.py) 的 `classification()` 原生已支持 `timeseries` 目录下按 `date <= cutoff` 取最近有效分区。无需新增存储服务，直接在现有分类与回放边界落地：

1. **目标交易日参数化与先分区后顶层原子双写（含失败回滚）**：
   - 保留 [daily_pipeline.py](../backend/app/jobs/daily_pipeline.py) 步骤 7 前的 `cn_today() != today` 跨日硬中止门禁（遵守 `postmarket-pipeline.md` 通用采集不跨日启动原则）。在 [ext_presets.py](../backend/app/services/ext_presets.py) 中，为 `commit_prepared_preset(prepared, data_dir, *, target_day: date | None = None, keep_strategy_cache: bool = False)` 与 `sync_classifications(..., target_day: date | None = None)` 均新增显式 `target_day`；`daily_pipeline.py` 的 `postmarket=True` 与 `with_analysis` 两条提交分支均显式传入 `target_day = today`（即便步骤 7 在 `23:59` 进入本地提交、落盘时刻跨过 `00:00`，已预取快照仍严格绑定 `trade_day = today` 而不漂移至 `T+1`）；仅手动单项 API `fetch_preset()` 无管道目标日时，由本地已确认交易日历截断 `<= cn_today()` 取最近交易日作为 `trade_day`。
   - **失败回滚与一致性契约**（对应第 1.3 节“顶层快照 + 点时分区”双产物的精确原子写序）：当 `config.id in ("ext_gn_ths", "ext_hy_ths")` 时，若该日已有旧 `part.parquet` 先通过 `shutil.copy2` 复制备份为同目录 `part.parquet.bak`（不移动原文件以免产生并发读取空窗），再通过临时文件 + `os.replace` 原子写入 `data/ext_data/{config.id}/timeseries/date={trade_day}/part.parquet`（附 `date` 列），确认时序分区落盘成功后再调用 `rows_to_parquet(..., replace_snapshot=True)` 更新顶层快照并清理 `.bak`；若顶层快照写入抛错，`except` 块内立即将 `.bak` 经 `os.replace` 原子恢复（若原本无旧分区则 `unlink` 本次新写的 `part.parquet` 并清理空分区目录）后再原样向上抛出异常，确保无论盘后步骤 7（纳入 15 分钟自动重试与步骤 8 就绪门禁）还是无自动重试的手动 `fetch_preset()`，均不会留下时序分区与顶层快照分叉的半提交状态。同日重跑幂等原子替换同日分区与顶层快照。
   - **一次性近端回填辅助**：提供幂等函数 `backfill_timeseries_from_readiness(data_dir)`，在 collector 启动或运行 `evening_report_sandbox.replay` 前扫描现存 30 天保留期内 `data/evening_report/ready/*.json` 中 `complete == True` 的 `classifications`，先将关系型 `memberships` 聚合还原为 `ext_gn_ths / ext_hy_ths` 宽表行结构，再对尚无 `timeseries/date={day}` 分区的日期原子补写 Parquet，不阻塞启动、损坏文件跳过记日志。
2. **沙盒回放点时优先级与新鲜/滞后分段披露**（[evening_report_sandbox.py](../backend/app/services/evening_report_sandbox.py) & [sector_review_reader.py](../backend/app/tickflow/sector_review_reader.py)）：
   - 为非 `@dataclass` 的 `__slots__` `ExtConfig` 提供显式克隆辅助（构造 `mode="timeseries"` 副本，禁止误调 `dataclasses.replace`），并在 `SectorReviewReader` 扩展返回实际命中的分区日期 `concept_snapshot_date`。新增 `_classifications_for_day(reader, target_day)` 按严格优先级求值：① 优先读 `timeseries/date={target_day}/part.parquet`（或 `store.readiness(target_day)` 中 `complete == True` 的冻结 `classifications`），精确命中当日时记 `concept_source = "point_in_time"`、`concept_snapshot_date = target_day`；② 无当日快照但 `mode="timeseries"` 下 `reader` 按 `cutoff=target_day` 命中 `date < target_day` 的更早历史分区时，记 `concept_source = "point_in_time_lagged"`（附实际命中的 `concept_snapshot_date < target_day`，满足零前视且显式暴露滞后）；③ 仅当 `target_day` 早于最早可用 `timeseries` 分区且无 `readiness` 快照时，回退顶层快照并记 `concept_source = "current_fallback"`。
   - 回放快照头与 [evening_report_backtest.py](../backend/app/services/evening_report_backtest.py) 的 `analyze()` 返回 `concept_coverage: {exact_pit_days, lagged_pit_days, fallback_days, first_pit_date}`，区分当日精确命中与历史滞后命中；`pit_only: bool = False` 开启时仅纳入 `concept_source in ("point_in_time", "point_in_time_lagged")` 的零前视穿越样本。
3. **跟踪库安全覆盖不报错**（[evening_report_tracking.py](../backend/app/services/evening_report_tracking.py)）：
   - 修正 `_prepare_tracking(path)` 第 56–60 行：当 `tracking.sqlite3` 的 `selection_policy != SELECTION_POLICY_VERSION` 时，保留 `if legacy.is_symlink(): raise ValueError(...)` 防符号链接穿越，清理可能残留的 `-wal / -shm` 伴生文件后，改用 `os.replace(path, legacy)` 原子覆盖已存在的 `tracking.{old_policy}.sqlite3` 旧备份（不再抛 `ValueError` 中断任务），随后重建干净的 `v5` 库。

### 2.2 回测一字跌停跨窗追索、真实税费滑点与低吸防穿越基准

在 [evening_report_backtest.py](../backend/app/services/evening_report_backtest.py)（及 [paper.py](../backend/app/strategy/paper.py) 默认税率）中根除理想化止损与日内前视偏差：

1. **真实税费与破位滑点模型**（同步将 `paper.py` 新建账户 `DEFAULT_STAMP_TAX_PCT` 从 `0.001` 更新为现行 A 股 `0.0005`，不改存量已建账户 `account.json`；晚报无资金规模回测保持比例乘数）：
   - 买入成本乘数：`buy_cost_mult = 1 + commission_pct + normal_slippage_bps / 10000`（默认 `commission_pct = 0.00025`、`normal_slippage_bps = 5.0`）；
   - 正常收盘卖出乘数：`sell_close_mult = 1 - commission_pct - stamp_tax_pct - normal_slippage_bps / 10000`（默认 `stamp_tax_pct = 0.0005` 现行 A 股万五印花税）；
   - **止损破位卖出结算公式（替代普通滑点，不重复叠乘 `sell_close_mult`）**：先按是否发生跨日顺延确定未滑点基准价 `stop_base_price`——若触发首日（`stop_deferred_days == 0`）即非停牌且非一字跌停可卖，取 `stop_base_price = min(bar_open, adj_stop)`；若因停牌或一字跌停顺延至后续开板日 `exit_day`（`stop_deferred_days >= 1`），直接取 `stop_base_price = exit_day` 的 `bar_open`（高开于 `adj_stop` 之上亦按真实开盘价计价）。随后取有效破位滑点 `effective_stop_slippage_bps = max(stop_slippage_bps, normal_slippage_bps)`（默认 `stop_slippage_bps = 25.0` bps，接口可传 `0..200`，取 `max` 确保传 `0` 时亦不低于普通卖出滑点 `5.0` bps），计算含滑点成交价 `slipped_exit = max(limit_down_qfq, stop_base_price * (1 - effective_stop_slippage_bps / 10000))`（`limit_down_qfq` 由前一有效交易日原始收盘价结合板块涨跌幅限制算得再按当日复权比折入前复权系；缺前收或无涨跌幅限制日跳过下限钳制），最终扣除佣金与印花税得净结算价 `net_exit = slipped_exit * (1 - commission_pct - stamp_tax_pct)`。
2. **一字跌停与停牌的跨窗止损顺延算法**（扩展加载窗口至 `D+16`）：
   - `analyze()` 为每个候选样本从报告日 `D` 截取 `days = calendar[pos : pos + 16]`（原为 `+ 7`），以实际建仓日 `entry_day`（`D+1` 建仓样本对应 `days[1]`，评价窗口 `D+2..D+6`；`tail_1430` 下 `D` 日 `14:30` 建仓的 W 轨对应 `days[0]`，评价窗口 `D+1..D+5`）参数化止损起点，跳出 `n=1..5` 循环向后追索真实出逃日并回填受影响窗口。
   - 在 `evaluate_sample()` 中，自 `entry_day + 1`（严格遵守 A 股 `T+1`）一旦触发止损意图（`stop_armed = True`，条件为当日 `bar_low < adj_stop - 1e-10` 或前一日已触发未成交）：
     - 若当日处于 `halts`（停牌）**或一字跌停锁死**（`raw_high == raw_low and bar.get("signal_limit_down") is True`），当日**禁止成交出局**，`stop_armed` 保持 `True` 继续向下一交易日顺延；
     - 在后续首个非停牌且非一字跌停的交易日 `exit_day`（`D+1` 建仓最远追索至 `days[15]`，`D` 日 `14:30` W 轨最远追索至 `days[14]`）：按上文第 1 条 `stop_base_price` 与 `net_exit` 公式结算，将该真实亏损 `stopped_net` 回填至自触发日起的所有到期窗口（附 `stopped_on = exit_day`、`stop_deferred_days`）；
     - 若追索至最新已收盘日 `as_of`（或追索窗口末尾）仍连续停牌/一字跌停未开板，按最后已知跌停收盘价扣费暂计浮亏，状态标为 `"跌停锁死未开板"`，**该暂计净收益必须纳入 `summarize()` 的 `evaluated` 可评价分母与大面率统计**（同时在状态计数中单独披露笔数），绝不把极端连板跌停样本从亏损分母中剔除。
3. **低吸池三种正交零未来函数买入基准**（新增参数 `dip_entry: Literal["intraday_dip_5m", "tail_1430", "support_touch"] = "intraday_dip_5m"`，并在 `export_evening_baseline.py` 同步暴露 `--dip-entry / --stop-slippage-bps / --pit-only`）：
   - `intraday_dip_5m`（默认主口径，单因子测全低吸池 `D+1` 5m 右侧）：先执行盘前一致性过滤（开盘一字跌停、`opening < adj_stop` 低开破止损或 `gap > +0.03` 大幅高开防追高直接过滤，对齐实盘 `09:25` `abandon / chase_guard`）；通过后仅在本地存在 `D+1` 完整分钟线（`>= 216` 根）时调用 `confirm_intraday_dip_5m_entry()` 匹配首次右侧企稳价成交，缺分钟线明确记 `"分钟数据不足"`（不混入分母）。
   - `tail_1430`（W 轨 `D 14:30` 及 `B/S` `D+1 14:30` 尾盘先手零穿越口径，与第 4.2 节 `build_1430_slot()` 严格同源）：
     - **W 轨（独立按交易日 `D` 抽取 `14:30` 样本，绕开 `D` 日 `15:00` 晚报幸存名单与 `published_at` 误拦）**：`pool="live"` 仅扫描已存在 `{D}_1430.json.gz` 实盘快照或已发布 `v5` 实盘定稿的交易日（不向历史旧日合成伪实盘样本），`pool="sandbox"` 扫描沙盒区间内全部完成交易日。优先经 `load_intraday_slot(data_dir, D, "1430")` 读取 `data/evening_report/intraday_slots/{D}_1430.json.gz` 中 `payload.gem_washout_candidates` 点时快照；若无该快照，先按因果顺序读取 `D` 日 `0925` 槽 `decision`（缺则回退 `D-1` 收盘心法 `open_tracks.gem_washout`，绝不借用 `D` 日 `15:00` 收盘心法）校验轨道开放、以 `D-1` 晚报 `A/B/C` 作为因果主线排他集，仅在 `D-1` 首板创业板候选拥有 `D` 日截至 `14:30` 完整 1 分钟 K（`<= 14:30` 至少 `180` 根）时聚合 `price_1430 / low_1430 / high_1430 / vwap_1430`、等效全天量比 `cum_vol_1430 * 240 / 210 / vol_{D-1}`、点时 `MA5_1430` 与因果 `close_position_1430`，调用同源 `select_gem_washout_1430()` 选出达标标的。原始价 `price_1430` 与 `stop_price` 统一乘以 `D` 日 `close_qfq / raw_close` 折入 `as_of` 前复权评价系，在 `D+1..D+5` 评价（`D+1` 起 T+1 止损）；对 `14:30` 入选但 `15:00` 脱榜的标的，`emotion` 分组因果取 `D-1` 收盘阶段、`appearance` 缺波次时标 `"14:30点时 · 波次待定"`；缺快照且缺 `D` 日分钟线记 `"分钟数据不足"`。
     - **B / S(`T0`)**：于 `D` 日收盘后选出，仅在 `D+1` 日拥有 `{D+1}_1430.json.gz`（`payload.pullback_candidates`）或截至 `14:30` 完整分钟线（`>= 180` 根）时，调用 `confirm_tail_1430_pullback_entry()` 校验 `D+1` `14:30` 点时条件后按前复权折算 `price_1430` 买入，在 `D+2..D+6` 评价（`D+2` 起 T+1 止损）；缺 `D+1` 分钟线且无快照记 `"分钟数据不足"`。
   - `support_touch`（无分钟历史诊断对照）：保留 `D+1` `low <= line` 按 `min(open, line)` 成交并严守 `D+1` 当日不可卖的 T+1 锁仓约束；**严禁引入 `D+1` 日线 `close_position` 等收盘后信息过滤当日买单**。

## 3. 每日晚报 `mainline-track-v5` 指标去过拟合与 S/W/P 池定版

### 3.1 市场六阶段与情绪温度的 120 日滚动分位数定标

在 [market_phase.py](../backend/app/services/market_phase.py)、[market_sentiment.py](../backend/app/services/market_sentiment.py) 与唯一生产调用方 [sentiment_observations.py](../backend/app/services/sentiment_observations.py) 中，废除脱离市场容量变化的固定家数硬编码（`sentiment_observations.py` 取消原 `rows[max(0, i-5):i]` 的 5 日硬截断，传入 `rows[:i]` 供 `classify_sentiment` 内部分别截取近 5 日方向投票与近 120 个完整日算分位），统一基于截至 `D-1` 的近 **120 个完整同口径交易日**（`is_complete_day == True`，有效样本 `N >= 40`）计算因果经验分位数 `Q(series, p)`：

- **冷启动规模缩放兜底**（当截至 `i-1` 的有效完整历史 `N < 40` 时）：取当日 `change_valid_count`（缺则按 `4500`）计算在交易标的规模系数 `scale = clip(change_valid_count / 4500.0, 0.5, 1.8)`。**家数类分位项统一按基准经验常数乘以 `scale`，连板高度 `height_s`（非家数维度）保持固定常数不乘 `scale`**，全部 11 个分位项（含 `market_phase.py` 全部 9 个不同 `Q(...)` 共 10 处引用）的 `N < 40` 冷启动回退值唯一冻结为：
  - `market_sentiment.py`：`Q(limit_up, 0.40) -> round(40 * scale)`，`Q(limit_up, 0.70) -> round(60 * scale)`；
  - `market_phase.py`：`Q(ge2_s, 0.15) -> 6.0 * scale`、`Q(ge2_s, 0.25) -> 8.0 * scale`（`ignite` 最低水位）、`Q(ge2_s, 0.50) -> 12.0 * scale`（`rally` 备选分支与 `ignite` 增量分支 2 处共用）、`Q(ge2_s, 0.55) -> 12.0 * scale`、`Q(ge2_s, 0.60) -> 15.0 * scale`、`Q(ge2_s, 0.90) -> 25.0 * scale`；`Q(first_s, 0.15) -> 24.0 * scale`、`Q(first_s, 0.90) -> 88.0 * scale`；`Q(height_s, 0.60) -> 7.0`（不乘 `scale`）。`N < 40` 时直接将上述回退值代入下方各阶段判据原式（含外层 `max(c, ...)` 与 `1.35 / 1.60 / 0.25` 系数）求值。
- **情绪温度与综合状态联动分档**（`market_sentiment.py`）：
  - `medium_thresh = Q(limit_up, 0.40)`（冷启动 `round(40 * scale)`），`high_thresh = Q(limit_up, 0.70)`（冷启动 `round(60 * scale)`）；
  - `heat_level` 与 `sentiment_state`（`hot_fragile / hot / warm / cold / repair`）中的硬编码 `40` 和 `60` **全部同步替换为 `medium_thresh` 与 `high_thresh`**（避免市场扩容/缩量时 `cold` 硬熔断滞留死常数 40 家）。
- **六阶段平滑序列动态阈值**（`market_phase.py::classify_phase_series`，对因果 EMA 平滑后的序列逐日取 `i-120..i-1` 分位）：
  - **冰点 (`ice`)**：`ge2_s <= max(3.0, Q(ge2_s, 0.15))` 且 `first_s <= max(12.0, Q(first_s, 0.15))` 且 `height_s <= 4.0`；
  - **活跃 (`rally`)**：`ge2_s >= max(10.0, Q(ge2_s, 0.60))` 且 `height_s >= max(5.0, Q(height_s, 0.60))` 且 `promo_s >= 0.23`（或 `promo_s >= 0.30` 且 `ge2_s >= Q(ge2_s, 0.50)` 且 `height_s >= 5.0`）；
  - **高热 (`climax`)**：`ge2_s >= max(35.0, Q(ge2_s, 0.90) * 1.35)` 或 `first_s >= max(130.0, Q(first_s, 0.90) * 1.60)`；
  - **退潮 (`ebb`)** 与 **启动 (`ignite`)**：`from_high` 基准改为 5 日前 `ge2_prev >= Q(ge2_s, 0.55)` 或 `h_prev >= 6.0`；启动第一分支要求增量 `ge2_s - ge2_prev >= max(2.5, Q(ge2_s, 0.50) * 0.25)`、绝对水位 `ge2_s >= max(4.0, Q(ge2_s, 0.25))` 且 `promo_s >= 0.20`。

### 3.2 L2 心法网关连续风险扣仓与波浪良性回踩豁免

1. **收窄硬熔断 `no_open`，消除核按钮跳档悬崖与盘中槽输入污染**（[evening_report_mindset.py](../backend/app/services/evening_report_mindset.py)、[market_eye.py](../backend/app/services/market_eye.py) & [evening_report_intraday.py](../backend/app/services/evening_report_intraday.py)）：
   - **上游盘眼与盘中槽字段补齐**：`market_eye.py` 收盘盘眼在 `breadth` 中透出当日非 ST 正常交易家数 `active_non_st`、在 `index_context` 中补齐 `cyb_above_ma5`（与既有 `sh_above_ma5` 对称）；`09:25` 槽改以当日集合竞价实时封跌停的非 ST 家数作为 `limit_down`（**废除误拷昨日收盘 `limit_down` 导致次日竞价修复仍被昨日跌停数硬熔断的旧逻辑**），并从竞价/昨日收盘盘眼补齐 `active_non_st` 与高低切字段（`nuclear_ge3_ratio` 等）；`14:30` 槽由实时行情现算上述全部字段。
   - **硬熔断（`pre_ok = False`, `tier = "no_open"`, `position_cap = 0.0`）**仅在系统性崩溃时触发：
     ① `phase == "ice"`，或 `(phase == "ebb" and state not in ("strong", "lean_strong", "range"))`，或 `sentiment_state == "cold"`；
     ② 全市场跌停 `limit_down >= max(20, round((active_non_st or 4500) * 0.005))`；
     ③ 昨涨停有效样本 `>= 10` 且 `prev_lu_red_rate < 0.30` 且 `prev_lu_big_loss_rate >= 0.30`；
     ④ `09:25` 槽双指数 `sh_gap <= -0.015`、`cyb_gap <= -0.015` 且 `prev_lu_auction_premium <= -0.010`。
   - **核按钮与高低切连续线性扣仓**（移除旧 `nuclear >= 4 and ratio >= 10%` 硬熔断及 4 布尔条件 `high_low_switch_tolerate` 补丁）：
     保持既有六档基础仓位基线 `_BASE_POSITION_CAP = {active_rotation: 1.0, ignite_repair: 0.6, trend_divergence: 0.5, conservative: 0.4, defensive_converge: 0.3, no_open: 0.0}` 及既有非双上升浪基线降至 `0.8`、下杀浪/亏钱扩散/护盘失真各 `-0.2` 扣减不变；当 `prev_lu_valid >= 10` 且核按钮率 `r = nuclear_button_count / prev_lu_valid > 0.05` 时：
     - 基础惩罚 `raw_penalty = min(0.40, max(0.0, (r - 0.05) / 0.15 * 0.40))`；
     - 若呈现高低切结构（`nuclear_ge3_ratio >= 0.65` 且 `low_board_touched_count >= 5` 且 `low_board_seal_rate >= 0.70`），惩罚减半 `nuclear_penalty = 0.5 * raw_penalty` 并置 `flags.high_low_switch_tolerate = True`，否则 `nuclear_penalty = raw_penalty`；
     - 从基础仓位与其他扣减后的余额中连续线性扣除 `nuclear_penalty`（记入 `position_cap_deductions`）得连续仓位 `pre_dust_cap`（在一切扣核按钮前剩余仓位 `>= 0.30` 的常规可开仓档位下，`r = 9.9%` 与 `10.1%` 处均处于 `0.15` 底线之上且变化量 `<= 0.0054 < 0.02`，彻底消除旧 `r = 10%` 硬熔断跳变）；当 `r >= 0.10` 时强制 `a_min_grade = "A1"` 且关闭 `relay` 进攻（保留总龙与低吸/慢爬轨）；
     - 所有扣减项执行完毕后，若 `0 < pre_dust_cap < 0.15`，按最低有效建仓门槛统一截断为 `0.0`，同步将 `tier = "no_open"`、`no_open = True`、`open_tracks / pools` 全部关闭、`reason` 注明“扣减后可用仓位低于 15% 防碎仓不开仓”，**但保留 `pre_ok` 原判定值不变**（不误触发 `pre_ok is False` 的盘前风险熔断告警语义）。
2. **指数艾略特波浪良性回踩识别与冰点反转初期确认滞后豁免**（[index_elliott_wave.py](../backend/app/indicators/index_elliott_wave.py) & [evening_report_mindset.py](../backend/app/services/evening_report_mindset.py)）：
   - **上升浪后的浅回调豁免（仅作用于实时 `causal` 标签，`retrospective` 事后确认段保持传统艾略特标签不变）**：由 `compute_indicators(..., needed={"atr_14", "ma20"})` 同步算好 `ma20` 列传入；当紧邻前序为已确认 5 浪向上推动（`impulse(points[-7:-1])`，`p_low` 锚定**整轮 5 浪推动起点 `p0`**、`p_high` 取终点 `p5`；或 3 浪向上推动后第 4 浪微破 1 浪顶落入单腿 `_correction` 时 `p_low` 取整轮起点 `p0`、`p_high` 取 `p3`）且当前处于未破箱体的首段单腿回调（`legs == 1`），满足**累计回撤 `(p_high - current_low) / (p_high - p_low) <= 0.50` 且当日 `close >= ma20`** 时，实时 `causal` 状态输出 `("横盘", "A", "良性回踩")` 而非 `("下杀", "A", "锯齿")`。
   - **冰点共振反转前 1～4 日拐点滞后豁免**：因 `index_elliott_wave` 确认底部新拐点硬性要求 `>= 5` 个交易日且反向 `>= 2 × ATR14`，当市场已进入 `tier == "ignite_repair"` 且满足**反转确认（`rebound_status == "confirmed"`，或 `sh_above_ma5 is True and cyb_above_ma5 is True` 且广度 `state in ("strong", "lean_strong")` 且 `loss_trend != "expanding"`）**时，`evening_report_mindset.py` 豁免滞后的 `"基准指数下杀浪-0.2"` 扣减（记 `flags.reversal_wave_lag_exempt = True`），其余场景仅对 `regime == "下杀"` 或 `pattern == "破位"` 执行 `-0.2` 扣仓。

### 3.3 S 轨、W 轨单一权威定版参数与 P 池 `consolidation-v2` 提纯

| 轨道 / 版本 | 合并定版后的唯一权威准入与风控口径（代码与文档严格同源） |
| --- | --- |
| **S 轨 `slow-climb-v2`** ([evening_report_slow_climb.py](../backend/app/services/evening_report_slow_climb.py)) | 20 日有效 K 线 `>= 18` 根；对数回归斜率 `slope ∈ [0.004, 0.018]`、`R² >= 0.82`（`T0` 要求 `>= 0.85`）；20 日最大回撤 `<= 8%`；近 10 日单日最小收益 `> -5%`；**流动性双门槛与趋势补齐：保留 5 日均成交额 `>= 2.5 亿` 并叠加 20 日均成交额 `>= 3.0 亿`、近 20 日单日最大涨幅 `< 12%`、当日均线多头 `MA5 > MA10 > MA20` 且 `MA20(D) > MA20(D-10)`**。`T0` 支撑 `MA10`，止损 `dip_stop_price(MA10, {"MA20": ma20, "多空线下方3%": bull * 0.97}, floor_ratio=0.95, floor_label="5%兜底")` |
| **W 轨 `gem-washout-v2`** ([evening_report_gem_washout.py](../backend/app/services/evening_report_gem_washout.py)) | 非 ST `300/301`；`D-1` 首板 20cm 非一字涨停、流动性 `>= 3 亿`、截至 `D-2` 的 20 日涨幅 `< 20%` 且 60 日涨幅 `< 40%`；**无条件强制校验 `d1_ratio ∈ [0.8, 6.0]`（修复有 `limit_up_micro` 时漏检）**；`D` 日未涨跌停、涨跌幅 `∈ [-7.5%, +3.5%]`、`close >= MA5`、`low >= MA5 * 0.985`、分段量比上限 `1.60 / 1.15 / 0.90`（`14:30` 点时统一按 `cum_vol_1430 * 240 / 210 / vol_{D-1}` 折算并传 `low_1430`）。止损统一为 `dip_stop_price(MA5, {"MA5下方3%": ma5 * 0.97, "D-1首板最低价": d1_low, "D日最低价下方1%": d_low * 0.99}, floor_ratio=0.93)` |
| **P 池 `consolidation-v2`** ([evening_report_consolidation.py](../backend/app/services/evening_report_consolidation.py)) | 保留启动阳线（主板 `>= 7%` / 创业板 `>= 10%`）、`k ∈ [3, 8]`（首入 `3..5`）、`range_pct <= 6%`、全程收盘守多空线；**新增两项硬过滤：① 所属概念在 `[D-10..D]` 曾入全市场 `W` 前 10，或该股当日辨识度 `>= 27`（已入当日 Top-5 主分支股取 `effective_identity_score`，其余非主线股取全市场纯涨停 `identity_score`）；② 非突破整理日缩量（`watch` 态统计 `A+1..D`，`breakout` 放量突破态仅统计突破前整理日 `A+1..D-1`）：区间均量 `mean <= 0.75 * V[A]` 且单日最大量 `max <= 1.10 * V[A]`** |

## 4. 低吸右侧/尾盘执行契约与 `paper_auto` 全用户跟单对齐

### 4.1 分钟采集覆盖与盘中特征扩展（单一权威口径）

1. **自动纳入普通分钟采集池**（[ordinary_minute.py](../backend/app/services/ordinary_minute.py)）：
   - 在 `collection_pool(repo)` 中：① 只读查询 `EveningReportStore(data_dir)` 最新已发布 `v5` 晚报（若报告 `next_trade_date` 为空则复用 `evening_report_monitor._next_session` 按交易日历推算；当 `next_trade_date == today` 或报告日即 `today` 时纳入全部可交易池 `A / B / W / S-T0` 每天至多 23 只）；② 同步从本地最近已收盘交易日（`D-1`）正式 `enriched` 读取**非 ST `300/301` 首板涨停股**（`consecutive_limit_ups == 1`，通常 3～15 只）并入股票分钟池，确保 `D` 日 `14:30` W 轨预筛与 `tail_1430` 回测拥有完整 `D` 日 1m 线；③ 显式传 `data_dir` 调用 `auth.get_store(data_dir).list_active_users()`（严格跳过 `deletion_pending` 及停用账号），对每个活跃用户在 `with user_scope(UserContext(u["id"], u["role"], data_dir)):` 共享文件锁保护下遍历 `paper.list_account_ids(data_dir)`、只读调用 `paper.load_positions(data_dir, account_id)` 收集 `qty > 0` 且 `evening_stop_price is not None` 的未平仓持仓标的（仅汇入纯证券代码，异常记日志跳过不阻塞采集），不依赖非管理员是否拥有 `signal` 监控权限。
2. **盘中特征帧扩展**（[intraday_features.py](../backend/app/strategy/intraday_features.py)，随阶段 A 先行落地供回测与实盘共用）：
   - 在 `INTRADAY_FEATURES` 与 `build_feature_frame()` 中新增四个零未来函数特征（按 `["symbol", "date"]` 与 `["symbol", "date", "session"]` 计算）：
     - `day_low` / `day_high`：截至当前已完成分钟的当日累计最低价 `pl.col("low").cum_min().over(_DAY_KEY)` 与累计最高价 `pl.col("high").cum_max().over(_DAY_KEY)`（缺列时退回 `close`）；
     - `intraday_pos`：截至当前已完成分钟的因果日内位置（`day_high > day_low` 时为 `(close - day_low) / (day_high - day_low)`，否则为 `0.50`；`14:30` 点时值记为 `close_position_1430`）；
     - `ret_5m`：同一交易半场（不跨午休）最近 5 根已完成 1 分钟 K 的净涨跌幅 `pl.col("close") / pl.col("open").shift(4).over(_SESSION_KEY) - 1.0`（各半场前 4 根为 `null`）。
3. **低吸 5m 右侧与 `14:30` 尾盘确认共享纯函数**（统一定义于 [intraday_features.py](../backend/app/strategy/intraday_features.py)，实盘与回测严格复用）：
   - `confirm_intraday_dip_5m_entry(...)`：对低吸标的（`B / S-T0 / W`，原始价支撑 `support_price`、止损 `stop_price`），当分钟序号 `_idx >= 4` 时同时满足四项即触发右侧低吸：① `day_low <= support_price * 1.01`；② `price >= stop_price`；③ `ret_5m > 0.0`；④ `price >= min(vwap, support_price)`。
   - `confirm_tail_1430_pullback_entry(price_1430, day_high_1430, day_low_1430, vwap_1430, support_price, stop_price)`：定义 `B / S(T0)` 在 `D+1` `14:30` 尾盘先手准入的唯一权威谓词（对应第 1.3 节“守支撑且 `>= 0.99*VWAP`”摘要简写的精确数值契约）——同时满足 ① `stop_price <= price_1430 <= support_price * 1.02`；② `vwap_1430 is None or vwap_1430 <= 0 or price_1430 >= vwap_1430 * 0.99`；③ 基于 `<= 14:30` 因果极值计算的 `close_position_1430 >= 0.50`。

### 4.2 基于每分钟共享晚报盘中评估器的全用户 `evening_plan` 与托管监控同源即时执行

彻底重构 [paper_auto.py](../backend/app/strategy/paper_auto.py)、[quote_service.py](../backend/app/services/quote_service.py)、[evening_report_monitor.py](../backend/app/services/evening_report_monitor.py) 与 [evening_report_intraday.py](../backend/app/services/evening_report_intraday.py) 的晚报跟单与提醒链路（避免将带逐股参数的 1m 右侧函数硬塞入用户级单例 `MonitorRuleEngine`）：

1. **`09:25` 与 `14:30` 双时点动态门控、托管监控联动与逐账户解耦 `respect_recap_warnings`**：
   - `build_0925_slot()` 落盘至 `data/evening_report/intraday_slots/{day}_0925.json.gz` 时，除既有竞价分级外，只读关联前一日 `data/recap_pipeline/{prev_day}.json`（**见第 5.1 节**），按唯一确定性规则派生每只计划股的 `recap_risk: {branch_falsified: bool, stock_warned: bool, tags: list[str]}`（无前日归档时默认全 `False` 空列表）：
     - `stock_warned`：**仅当**第 4 步 `stock_warnings` 命中该 `symbol` 且 `polarity == "negative_warning"`（旧归档缺 `polarity` 默认取 `"negative_warning"`）时置 `True` 并将 `"stock_negative_warning"` 记入 `tags`；`polarity == "positive_karwei"` 的正向卡位股严格置 `stock_warned = False` 绝不误拦；
     - `branch_falsified`：当第 3 步 `branch_verdicts` 中分支 `tag in ("主线证伪降级轮动", "一波流套利")` 时记为负向分支；计划股优先按 `observation.primary_branch.id` 匹配 `sector_id`（无晚报降级归档回退按 `primary_branch.name == sector_name` 匹配；无主分支的独立 W/S 股仅在其展示概念集合非空且全部命中负向分支时匹配），命中置 `True` 并将命中的负向 `tag` 记入 `tags`。
   - **管理员托管监控 `09:25` 同步过滤与 5m 右侧升级**（`evening_report_monitor.py`）：将托管的 `evening_b_* / evening_dip_*` 低吸提醒从纯左侧触线价升级为与 `paper_auto` 共享的 **`confirm_intraday_dip_5m_entry` 5m 右侧企稳提醒**；`09:25` 若全局 `pre_ok is False` 或 `no_open is True`，统一暂停当日全部托管买入类规则（`evening_a_attack / evening_b_* / evening_dip_*`）；若全局允许开仓但单股命中 `09:25` 四类负向 `action in ("abandon", "skip", "chase_guard", "caution")`，同步从当日托管买入规则中移除/暂停该股；所有 `evening_stop_*` 止损提醒始终保持运行且不覆盖管理员手工停用状态。
   - **废除 `09:25` 批量下 `next_open` 买单的旧逻辑，双时点动态门控与账户开关分离**：`09:30..14:29` 盘中 5m 买单受 `09:25` 的 `pre_ok / no_open / position_cap` 约束；`14:30` 尾盘槽切换以 **`14:30` 实时重算的 `decision`** 作为开仓闸门与最新 `position_cap`（早盘竞价低开熔断但午后真实修复达标时允许 `14:30` 尾盘先手，反之午后跳水入 `no_open` 时 `14:30` 禁买）；由消费端按各账户 `evening_plan` 规则的 `respect_recap_warnings: bool = False`（默认 `False`）逐账户过滤 `recap_risk.branch_falsified or recap_risk.stock_warned` 标的。
2. **盘中按池触发 `market` 即时单（当轮立即撮合、跌停止损静默待机与持仓级 `stop_price` 持久化）**：
   - **逐账户 `N_eligible_acct` 预算、跨日持仓去重与同日禁买锁**：
     - 早盘 `09:30..14:29` 对每个账户每条启用态 `evening_plan` 规则（按 `match_id` 选池），剔除 `09:25` 四类负向 `action`（及 `respect_recap_warnings=True` 下的 `recap_risk` 标的）得早盘准入数 `N_eligible_acct`，单票上限 `per_stock_cap = min(equity * 0.15, equity * position_cap / max(N_eligible_acct, 2))`；到了 `14:30` 尾盘槽，分母更新为 `max(早盘该账户准入数 + 当日 14:30 该账户新增可买 W 股数（去重）, 2)` 并结合 `14:30` 的 `position_cap` 仅约束 `14:30` 新单（已建仓标的维持不变）；全天累计持仓市值 + 在途买单受 `equity * position_cap` 与 `max_positions` 约束，单票硬性校验 `held_market_value + pending_buy_value + new_order_value <= per_stock_cap`。
     - **跨日持仓去重**：账户当前已持有该 `symbol`（`qty > 0`，含 `D` 日 `14:30` 已建仓的 W 轨持仓）或存在 `pending` 买单时，直接跳过一切晚报自动买单（杜绝同一 W 信号跨日双买破上限）。
     - **同日买单幂等与止损后禁买锁**：同一账户同一交易日对同一 `symbol`，一旦已创建过 1 笔非取消晚报自动买单（`pending / filled / expired`，同日拒单亦仅试 1 次防刷屏），**或当日已触发过晚报破位待止损/卖出状态**，当日剩余时段（含盘中 5m 与 `14:30` 尾盘槽）一律禁止再次自动买入该 `symbol`。
   - **成交事实源 `fills.jsonl` 持久化、`replay_positions` 纯函数重放与共享盘中评估器**（遵守 `users/<user_id>/paper/accounts/<account_id>/` 多用户路径与 `fills.jsonl` 唯一成交事实源原则）：
     - **台账唯一事实源与纯函数重放推导（含除权碎股全平）**：仅晚报自动买单调用 `paper.create_order(..., evening_stop_price=stop_price)` 将入场原始价 `S_0` 写入 `orders/*.json` 并在撮合成交追加 `fills.jsonl` 时落入可选字段 `evening_stop_price: float | None = None`（手工买单、其他 `strategy / rule` 买单及存量历史成交均不写或为 `None`）；`paper.replay_positions()` 保持 **100% 仅依赖 `fills` 输入的确定性纯函数**——仅当空仓新开仓（买入前 `qty == 0`）且买单成交行携带有效正数 `evening_stop_price` 时写入 `pos["evening_stop_price"]`（手工与其他策略持仓严格保持 `None`），持仓期间后续成交或新晚报发布均**不覆盖原 `S_0`**；遇 `corp_action` 除权行同步按 `round(evening_stop_price / factor, 6)` 折算；自动止损卖出允许将除权产生的非百股碎股尾数（如 `130` 股）一次性全平清零，使 `qty == 0` 时可靠清空 `evening_stop_price = None`。
     - **每分钟共享晚报盘中评估器与当轮立即撮合**：复用 `quote_service.py` 现有带缓存的 `user_runtimes.background_active()`（不另起全盘扫描用户），每分钟批量读取一次候选股当日 1m 帧，由 `paper_auto.evaluate_evening_intraday_for_user(...)` 直接求值内置纯函数 `evening_attack_5m` 与 `confirm_intraday_dip_5m_entry`（不依赖管理员私有 `custom_signals`），按 `(user_id, account_id)` 隔离执行；存量或新建 `evening_plan` 规则无论原 `order_type` 配置为何，晚报自动买单与自动止损单**一律强制使用 `order_type="market"`，且在创建订单后当轮立即补调 `paper.evaluate_intraday()` 完成即时成交**（杜绝滞后 30s 或 `14:59:30` 后盘尾漏撮合）：
     - **A 池买入 / B、S(T0)（及前日未建仓 W）盘中右侧买入**：在 `09:30..14:29` 分别命中 `evening_attack_5m` 或 `confirm_intraday_dip_5m_entry()` 时，按该账户 `per_stock_cap` 下 `market` 即时买单并当轮撮合；
     - **`14:30` 尾盘先手槽买入（当日新 W 主买点 + 前日 B/S 未成交先手确认）**：`14:30:05` `build_1430_slot()` 按 `14:30` 实时 `decision` 确认允许开仓；当日新 W 轨由 `select_gem_washout_1430()` 统一校验 `240/210` 等效量比、`low_1430` 止损、`project_next_day_headroom` 前瞻严异拦截及 `price >= max(stop_price, vwap * 0.99)`，前日未建仓 `B / S(T0)` 剔除 `09:25` 四类负向 `action` 后调用 `confirm_tail_1430_pullback_entry()`；在各活跃用户 `user_scope` 内逐账户复查 `match_id`、去重锁及 `respect_recap_warnings` 后下 `market` 买单（携带 `evening_stop_price`）并立即按 `14:30` 实时快照价撮合；
     - **全池跨日破位止损与跌停锁板静默待机（`side == "auto"`）**：遍历该 `(user_id, account_id)` 持仓中 `evening_stop_price is not None` 且 `paper.sell_capacity(data_dir, symbol, account_id)` 现算当日真实 `T+1` 可卖股数 `> 0` 的标的；当现价 `< evening_stop_price` 时，若当前已封死跌停（`raw_price <= limit_down`），评估器保持**静默待止损状态**而不反复下必被 `expired` 的废单（防刷屏）；一旦后续轮次翘板（`raw_price > limit_down` 且 `< evening_stop_price`）或次一交易日非跌停开盘，立即下全平 `market` 卖单并当轮撮合。
   - **补齐前后端 `evening_plan` 规则表单**（[api/paper.py](../backend/app/api/paper.py) & [AutoRulesPanel.tsx](../frontend/src/pages/paper/AutoRulesPanel.tsx)）：在模拟盘自动跟单面板完整补齐 `match_kind = "evening_plan"`（池子 `all` 或 `A/B/W/S` 多选）、`size_mode = "evening_cap"` 及 `respect_recap_warnings: bool = False` 开关。

## 5. 四段式白盒复盘闭环、客观核销台账与 AI 模块重构

### 5.1 跨步结构化传递、输出白名单强校验与第 2～4 步增量切片

在 [recap_pipeline.py](../backend/app/services/recap_pipeline.py) 与 [recap_slices.py](../backend/app/services/recap_slices.py) 中打通证据闭环，消除信息坍缩与影子徽章静默丢失：

1. **升级跨步上下文 `UpstreamStageContext`（替代原扁平 80 字 `UpstreamTag`）**：
   - 保持每步独立 2-message 无状态会话，但 `_collect_upstream_tags()` 按已完成的环节附带结构化定性载荷：
     - 自第 1 步 `index_style` 透传：`direction_bias: "bullish" | "range_structural" | "defensive_bearish"`、`invalidation`、`degraded_constraints`（当次降级记忆卡的结论限制摘要）；
     - 自第 2 步 `abnormal_ecology` 透传：`regime_preference: "multi_wave" | "bypass_group" | "contracting"`、`benchmark_symbols: list[str]`（上限 5 只新旧标杆代码）；
     - **自第 3 步 `branch_verdict` 完整透传给第 4 步**：`branch_verdicts: list[{sector_id, sector_name, tag}]`，强制第 4 步在已知所属分支定性（扩张 / 证伪降级 / 一波流）的前提下交叉检验核心股表现。
2. **输出枚举与实体 ID 白名单强校验**（`_STAGE_OUTPUT_MODELS` & `_validate_stage_output`）：
   - 第 1 步与第 2 步：在 `IndexStyleStageOutput` 与新定义的 `AbnormalEcologyStageOutput`（及 `_STAGE_SCHEMAS`）中将 `direction_bias: Literal["bullish", "range_structural", "defensive_bearish"]`、`regime_preference: Literal["multi_wave", "bypass_group", "contracting"]`、`benchmark_symbols: list[str] = Field(default_factory=list, max_length=5)` 设为**必填强校验字段**，且第 2 步校验 `benchmark_symbols` 中每只代码必须属于当步切片内出现过的合法股票代码（非法或漏填抛 `ValueError` 走 2 次带错重试）；
   - 第 3 步：提取 `data_slice["top_branches"]` 的合法 `sector_id` 集合 `valid_sids`。要求 `branch_verdicts` 中每条 `sector_id in valid_sids`（若模型误填 `sector_name` 且能唯一映射回 `valid_sids` 则自动归一，否则抛 `ValueError` 触发带错重试），且**必须完整覆盖当日全部 `valid_sids` 无遗漏**；
   - 第 4 步：提取 `data_slice["stocks"]` 的合法 `symbol` 集合 `valid_syms`。要求 `stock_warnings` 中每条 `symbol in valid_syms`，且必填 `polarity: "positive_karwei" | "negative_warning"`，非法代码直接抛错触发第 2 次修正重试；`build_summary()` 影子徽章色调直接由 `polarity` 确定性映射（不再靠关键词猜色，防 `"弱转强卡位"` 被误染红色），分支徽章支持 `sector_id` 优先、`sector_name` 回退匹配。
3. **第 2～4 步细粒度 `DataFactId` 注册、种子卡补全与时序/公告增量切片**：
   - 在 [recap_memories.py](../backend/app/services/recap_memories.py) 的 `DATA_FACT_REGISTRY` 新增第 2～4 步原子能力：`ecology_samples_ready`（异动/绕异动样本非空）、`branch_mid_health_ready`（中位健康度齐全）、`branch_seal_order_ready`（`top_branches` 非空且各分支当日 `seal_sequence is not None`）、`branch_catalysts_ready`（当且仅当 `top_branches` 非空且所有 Top 5 分支在 `data_slice["news_catalyst"]["branches"]` 中均满足 `status != "fetch_unavailable" and covered_leaders == total_leaders` 时为 `True`；任一领涨股因超时/异常未取得有效巨潮公告快照时统一返回 `False`）、`core_expectation_metrics_ready`（个股异动空间与 `beta_pos/neg` 非空，无晚报降级路径下为 `False`）、`core_5d_trajectory_ready`（核心股近 5 日量价序列齐全）。同步为内置 `M01`–`M06` 补齐明确的中文 `invalidation_condition` 与 `CardDataRequirements`；仅在 `ensure_seeded()` 写盘（`list_memories` 等读接口仅内存补齐不写盘），且仅对 `revision == 1`、`data_requirements is None` 的初始种子卡原位幂等补齐而不递增 `revision`。
   - 在 `recap_slices.py` 为第 1～4 步补齐三项客观证据：
     - **前序客观核销回注（定版交接 Schema 与冷启动空结构降级）**：读取第 5.3 节 `data/recap_scorecard/scorecard.json`，筛选 `recap_date < as_of` 且至少 `d1 != "pending"` 的**最近 3 个已核销复盘日**，向第 1～4 步统一注入全四环节客观记录 `data_slice["previous_scorecard"] = {"available": bool, "recent_days": list[{"recap_date": str, "index_style": {"verdict": str, "verdict_tag": str, "d1": Status, "d3": Status}, "abnormal_ecology": {"verdict": str, "verdict_tag": str, "d1": Status, "d3": Status}, "branch_verdict": list[{"sector_id": str, "sector_name": str, "tag": str, "d1": Status, "d3": Status}], "core_expectation": list[{"symbol": str, "polarity": str, "d1": Status}]}]}`（`verdict` 存放固定枚举值，附 `verdict_tag` 可读标签，完整保留 `"hit" | "miss" | "neutral" | "pending"` 四态）；冷启动尚无 `scorecard.json`、首个 `D+1` 未到期或文件损坏时，零报错注入 `{"available": False, "recent_days": []}`；
     - **分支当日与前日盘中封板先后序**：读取当日与前日 `limit_up_micro`，关联证券维表补齐 `name`、关联 `kline_daily_enriched.signal_broken_limit_up` 补齐 `is_broken`，在 `top_branches` 每项下并列附加同构字段 `seal_sequence`（当日）与 `prev_seal_sequence`（前日）：`list[{symbol, name, first_seal_time, open_board_count, is_broken}] | None`（按 `first_seal_time` 升序各最多前 6 只；无对应日 `limit_up_micro` 分区时置 `None`，分区存在但该分支无封板股时置 `[]`）；
     - **核心股近 5 日逐日轨迹**：在第 4 步 `stocks` 每项下附加 `recent_5d: list[[date, change_pct, amount, close_position, boards]]`，消除单截面归因幻觉。

### 5.2 巨潮官方公告 `news_catalyst` 20 秒有界预取与白盒直注

不引入第三方脆弱爬虫、不增加额外前置 LLM 调用，复用巨潮公告源（[stock_announcements.py](../backend/app/services/stock_announcements.py) / `cninfo_announcements.py`）并严格执行 `as_of` 因果窗口截断：

- **有界增量预取与历史防穿越**（新增 `recap_catalysts.py::prefetch_recap_announcements(data_dir, as_of, budget_s=20.0)`）：在后台步骤 16 启动前、手动 `POST /pipeline/run` 前，以及第 3 步 `reuse_slice=False` 的 `POST /pipeline/rerun` 前，统一经 `asyncio.to_thread` 非阻塞调用（不依赖 HTTP `session_token`）；按严格优先级提取 `as_of` 当日 **Top 5 分支各前 3 领涨股（至多 15 只）+ 第 2 步异动样本股（补齐至去重上限 `20` 只）**，在共享单调时钟 `20s` 总预算内按 **`[as_of - 5d, as_of]`** 查询巨潮公告。仅当 `as_of == cn_today()` 时读写共享单股最新快照并享受 `< 30` 分钟新鲜本地缓存复用；历史回跑 `as_of < cn_today()` 按目标历史窗口直查（或独立日期缓存）而不覆盖今日单股快照，且切片层强制过滤 `published_date <= as_of` 杜绝任何事后公告穿越。总体 `coverage_status` 定义为：全部目标股均本次成功或命中有效缓存记 `"complete"`，部分股成功而部分超时/异常记 `"partial"`，本次网络全部失败仅回退旧缓存或无缓存记 `"cached_only"`。
- **确定性关键词打标、分支级三态状态区分与标准快讯扩展表预留**：用纯函数规则将标题归类为 `earnings_positive`（业绩预增/快报增长）、`business_catalyst`（中标/重大合同/回购增持/重组进展）、`abnormal_clarification`（股票交易异常波动/风险提示/澄清）、`negative_supply`（减持/解禁/立案/业绩预亏）、`regulatory_halt`（停牌核查）或 `routine`（过滤日常章程/董事会杂项）。同时**预留可选标准扩展表契约 `ext_news_catalyst`**（`mode="timeseries"`，落盘于 `data/ext_data/ext_news_catalyst/timeseries/date={D}/*.parquet`，标准字段 `{date, published_at, title, category, symbols, concepts, source}`）：当用户日后配置外部快讯写入该表时，`recap_slices.py` 自动按 `date <= as_of` 只读归并至对应分支；未配置时零报错跳过。最终写入第 3 步 `data_slice["news_catalyst"] = {"coverage_status": coverage_status, "ext_news_enabled": bool, "branches": {sector_id: {"status": BranchCatalystStatus, "covered_leaders": int, "total_leaders": int, "items": list[...]}}}` 并透传前端 `PipelineStageCard` 白盒展示：其中分支存在非 `routine` 公告或扩展快讯时 `status = "has_items"`；**仅当该分支前 3 领涨股全部成功取得有效近 5 日快照（本次成功或 `< 30` 分钟新鲜缓存）且确无非 `routine` 条目时**标 `"no_recent_material_announcement"`；若分支无已检出条目且存在任一领涨股因超时/异常未取得有效快照（含无缓存或旧缓存过期），显式标 `"fetch_unavailable"`（严禁混标为 `"no_recent_material_announcement"`）。

### 5.3 盘后零 LLM 自动打脸核销台账（Recap Scorecard）与记忆卡生命周期（策略 A）

新增纯确定性服务 `recap_scorecard.py::sync_scorecard(data_dir, as_of)`（读取已验收正式前复权日线、指数与点时概念，**零 LLM 调用**），持久化至 `data/recap_scorecard/scorecard.json`（原子写 + `path_lock`）。**双入口串行无竞态与防篡改冻结契约**：① 该函数扫描 `data/recap_pipeline/*.json` 自动补登历史归档并核销截至 `as_of` 已到期窗口，**既挂载于盘后步骤 15（与 `evening_tracking` 同批），也在步骤 16 后台任务及手动 `/pipeline/run`、`/pipeline/rerun` 开始构建第 1 步切片前经 `asyncio.to_thread` 先同步执行一次**（纯本地 Polars 计算毫秒级完成），彻底消除步骤 15 异步入队与步骤 16 并发导致的当日核销漏回注竞态，且不强绑当日晚报是否生成；② **已核销快照不可变冻结**：一旦某日某环节的 `d1`（或 `d3`）脱离 `"pending"` 完成首次客观核销，该环节在 `scorecard.json` 中的裁决与 `cited_memories` 永久锁定，不被事后历史重跑（`/run` 或 `/rerun`）覆写（仅全 `"pending"` 未到期的当日重跑允许更新待核销记录）。顶层定版 Schema 为：`{"version": "recap-scorecard-v1", "updated_at": str, "days": {recap_date: {"d1_due_date": str, "d3_due_date": str, "cited_memories": {stage_id: list[{"card_id": str, "revision": int}]}, "stages": {"index_style": {"verdict": str, "verdict_tag": str, "d1": Status, "d3": Status}, "abnormal_ecology": {"verdict": str, "verdict_tag": str, "d1": Status, "d3": Status}, "branch_verdict": list[{"sector_id": str, "sector_name": str, "tag": str, "d1": Status, "d3": Status}], "core_expectation": list[{"symbol": str, "polarity": str, "d1": Status}]}}}, "memory_stats": {f"{card_id}@r{revision}": {"card_id": str, "revision": int, "evaluated_days": int, "decided_days": int, "hits": int, "misses": int, "neutrals": int, "hit_rate": float | None}}}`（`Status` 取 `"hit" | "miss" | "neutral" | "pending"`，其中 `verdict` 存固定枚举值且与第 5.1 节 `previous_scorecard.recent_days` 严格同构）：

1. **全四环节分窗口互斥核销判据（所有收益统一采用前复权 `close` 并剔除评价日全天停牌与 ST 股，“超额”除第 4 步外统一相对全 A 非 ST 正常交易股等权均值；`d1` 仅读 `D..D+1`、`d3` 读 `D..D+3`；单窗口统一按 `if <miss条件>: return "miss"  elif <hit条件>: return "hit"  else: return "neutral"` 证伪优先短路求值）**：
   - **第 1 步 `index_style`（按 `direction_bias` 枚举求值；旧归档 `None` 跳过不核销；上证+创业板等权收益 `idx_ret_1d / idx_ret_3d`，上证低点 `sh_low`）**：
     - `bullish`：`d1` 若 `sh_low_{D+1} < sh_low_D * 0.99` 或 `idx_ret_1d <= -0.008` → `miss`，否则若 `idx_ret_1d >= +0.004` → `hit`，其余 `neutral`；`d3` 若 `min(sh_low_{D+1..D+3}) < sh_low_D * 0.99` 且 `idx_ret_3d < 0` → `miss`，否则若 `idx_ret_3d >= +0.008` → `hit`，其余 `neutral`。
     - `defensive_bearish`：`d1` 若双指数同涨且 `idx_ret_1d >= +0.008` → `miss`，否则若 `D+1` 全市场 `down_pct_1d >= 0.55` 或 `idx_ret_1d <= -0.003` → `hit`，其余 `neutral`；`d3` 若双指数 3 日累计收益均 `> 0` 且 `idx_ret_3d >= +0.012` → `miss`，否则若 `mean(down_pct_{D+1..D+3}) >= 0.55` 或 `idx_ret_3d <= -0.005` → `hit`，其余 `neutral`。
     - `range_structural`：`d1` 若 `|idx_ret_1d| >= 0.018` → `miss`，否则若 `|idx_ret_1d| < 0.010` 且 `D+1` 前五分支与全 A 中位数收益差 `>= 1.0%` → `hit`，其余 `neutral`；`d3` 若 `|idx_ret_3d| >= 0.025` → `miss`，否则若 `|idx_ret_3d| < 0.012` 且 `D+1..D+3` 累计前五分支与全 A 中位数收益差 `>= 1.5%` → `hit`，其余 `neutral`。
   - **第 2 步 `abnormal_ecology`（按 `regime_preference` 枚举求值；旧归档 `None` 跳过；基于 `D` 日收盘客观在场池——进异动组取 `D` 日收盘 `>= 3` 板或正偏离异动状态正常交易股，绕异动组取 `D` 日 `dodge_* / headroom_tight` 且未触严异的领涨前 10 股，客观组为空时回退已校验 `benchmark_symbols`，仍为空或全停牌判 `neutral`）**：
     - `multi_wave`：`d1` 若 `D+1` 昨高标（`>= 3` 板）跌停 `>= 2` 只或最高板高度较 `D` 日回落 `>= 2` 板 → `miss`，否则若 `D+1` 最高高度较 `D` 日持平/拓展且进异动组 `D+1` 等权均值 `> 0` → `hit`，其余 `neutral`；`d3` 若 `D+1..D+3` 最高板高度全程低于 `D` 日且该组 3 日累计等权收益 `<= -0.03` → `miss`，否则若期间最高高度曾持平/拓展且该组 3 日累计等权收益 `> 0` → `hit`，其余 `neutral`。
     - `bypass_group`：`d1` 若绕异动组 `D+1` 等权收益 `<= -0.02` 且跑输进异动组 → `miss`，否则若该组相对全 A 等权超额 `> 0` 且跑赢进异动组 → `hit`，其余 `neutral`；`d3` 若该组 3 日累计等权收益 `<= -0.02` 且最高连板高度较 `D` 日拓展 → `miss`，否则若该组 3 日累计相对全 A 超额 `> 0` 且跑赢进异动组 → `hit`，其余 `neutral`。
     - `contracting`：`d1` 若 `D` 日 `>= 3` 板高标家数 `>= 1`、`D+1` 连板家数较 `D` 日增加且昨高标零跌停并至少 1 只晋级 → `miss`，否则若 `D+1` 连板晋级率 `<= 0.25` 或昨高标大面率 `>= 0.30` → `hit`，其余 `neutral`；`d3` 若 `D+1` 与 `D+2` 连板家数连续两日较前日递增且昨高标组（非空）3 日均值 `> 0` → `miss`，否则若 `D+1..D+3` 平均连板晋级率 `<= 0.25` 或期间最高高度未超过 `D` 日 → `hit`，其余 `neutral`。
   - **第 3 步 `branch_verdict`（逐 `sector_id` 按 `D` 日 PIT/readiness 冻结成分独立算 `d1 / d3`；历史旧日无 PIT/readiness 成分可查时标 `neutral`；`lu(D) == 0` 时 `promo_1d = None` 不触发 `<= 0.25`）**：
     - `"真主线扩张"`：`d1` 若 `D+1` 分支均收益 `<= -0.015` 或相对全 A 等权 `excess_1d <= -0.015` → `miss`，否则若 `excess_1d > 0` 且 `lu(D+1) >= 2` → `hit`，其余 `neutral`；`d3` 若 `excess_3d <= -0.015` → `miss`，否则若 `excess_3d > 0` 且 `D+1..D+3` 至少 1 日 `lu >= 2` → `hit`，其余 `neutral`。
     - `"主线证伪降级轮动"` / `"一波流套利"`：`d1` 若 `lu(D+1) > lu(D)` 且 `excess_1d >= +0.015` → `miss`，否则若 `(promo_1d is not None and promo_1d <= 0.25)` 或 `excess_1d <= 0` → `hit`，其余 `neutral`；`d3` 若 `lu(D) < lu(D+1) < lu(D+2)` 连续两日严格递增且 `excess_3d >= +0.02` → `miss`，否则若 `excess_3d <= 0` → `hit`，其余 `neutral`。
   - **第 4 步 `core_expectation`（逐 `symbol` 仅核销 `d1` 窗口；`stock_excess_1d` 基准优先取切片中该股 `primary_branch` 当日均收益，无主分支时回退全 A 等权；`D+1` 该股全天停牌/停牌核查时直接判 `neutral`）**：
     - `negative_warning`：若 `D+1` 收盘涨停或 `stock_excess_1d >= +0.04` → `miss`；否则若 `stock_excess_1d < 0` 或 `ret_1d < 0` → `hit`；其余 `neutral`（例如分支跌 `-6%`、个股跌 `-1%` 即 `stock_excess_1d = +5% >= +4%` 时唯一判为 `miss`）。
     - `positive_karwei`：若 `D+1` `ret_1d <= -0.03` 或 `stock_excess_1d <= -0.025` → `miss`；否则若 `ret_1d > 0` 且 `stock_excess_1d > 0` → `hit`；其余 `neutral`。
2. **记忆卡 `(card_id, revision)` 幂等胜率归因与策略 A 前端呈现**：
   - 基于 `days` 全量幂等重算 `memory_stats`（不增量重复累加）：**第 1～3 步一旦 `d3 != "pending"`（即 `D+3` 已到期），直接采用 `d3` 的终局结论（含 `"neutral"`，绝不因 `d3 == "neutral"` 倒退回采 1 日短期噪音 `d1`）**，仅在 `d3 == "pending"` 且 `d1 != "pending"` 的过渡期暂按 `d1` 统计；其中第 3 步对非 `"neutral"` 分支按 `hit > miss` 记单日 `hit`、`miss > hit` 记 `miss`、相等或全 `"neutral"` 记 `neutral`；第 4 步按 `d1` 非 `"neutral"` 个股同样以 `hit > miss` / `miss > hit` 折算单日结果。最终 `evaluated_days = hits + misses + neutrals`，有效决胜天数 `decided_days = hits + misses`，`hit_rate = hits / decided_days`（`decided_days == 0` 时为 `None`）。
   - 在 [MemoryPlaybookDrawer.tsx](../frontend/src/components/review/MemoryPlaybookDrawer.tsx) 单卡底部与 `GET /api/market-recap/memories` 响应中直接附带当前 `revision` 的客观核验统计：
     - 当 `decided_days >= 10` 且 `hit_rate >= 0.60` 且状态仍为 `pending / unassessed` 时，展示绿色徽章「实证胜率 X%（N 次）· 建议标记已验证」；
     - 当 `decided_days >= 10` 且 `hit_rate < 0.45` 时，展示红色警示徽章「实证胜率偏低 X%（N 次）· 建议修订或停用」（**策略 A：不后台静默置 `enabled=false`**，交由管理员主动裁决）；
   - 在 [PipelineStageCard.tsx](../frontend/src/components/review/PipelineStageCard.tsx) 浏览历史复盘归档时，顶部直接展示该日 `D+1 / D+3` 客观核销徽章（`已验证命中` / `事后证伪` / `待到期`）。

### 5.4 个股分析器与概念/行业轮动分析器的结构化重构

1. **个股分析器**（[stock_analyzer.py](../backend/app/services/stock_analyzer.py)）：
   - 将底层历史行情加载窗口扩展至至少 **250 个交易日**（并对接各服务层容错封装而非直接将短表塞入指标纯函数），新增 `_build_deterministic_structures(repo, data_dir, symbol, df)`（普通股票完整计算五项，ETF/指数仅算箱体与缺口，科创/北交/ST 异动自动跳过，单模块异常局部跳过不阻断流）：
     ① `box_oscillation`：调用服务层 `get_box_oscillation` 提取当前活跃或最近已确认日线箱体的 `[lower, upper, status, activity.state, breakout]`；
     ② `price_gaps`：截至当日最近 3 个未回补向上/向下价格缺口剩余区间；
     ③ `earnings_breakout`：调用服务层 `get_earnings_breakout(..., include_latest=True)` 提取最近一次业绩断层锚点日期、缺口状态及 9/42 回踩触发记录；
     ④ `evening_report_wave`：构造 250 交易日正式行情字典 + 停牌集调用 `compute_wave` 提取当前波次阶段与 `L0 / H1 / L1` 极值；
     ⑤ `abnormal_rules`：调用 `abnormal_rules.daily_states` + `project_next_day_headroom` 提取异动偏离、10 日重点监控期及次日涨停剩余空间 `severe_headroom_pct`。
   - 序列化给 LLM 的 K 线明细表截断为最近 **`30` 根**（结构与均线基于完整历史算好），要求模型直接引用上述五大确定性结构数值，禁止自行肉眼臆测背离或箱体边界。
   - **消除持仓提示词冲突与口径混算**：重写 `_paper_position_part()`，删除“请给出持有/减仓/加仓的可执行参考”，改为纯客观输出：`{账户, 持仓股数, T+1当前可卖股数(经 paper.sell_capacity 现算而非读静态 positions.json), 不复权成本价, 现价浮盈亏%(raw_close 对不复权成本), 距最近下方支撑/箱体下沿空间%(统一按前复权 close 对前复权支撑/箱体下沿计算)}`。
2. **概念与行业轮动分析器**（[concept_rotation_analyzer.py](../backend/app/services/concept_rotation_analyzer.py)，同时兼容 `kind="concept" | "industry"` 及一/二/三级行业）：
   - 废除 `_compute_rotation_signals()` 中 `rank_std <= 5` 即 `institutional`、`rank_std >= 20` 即 `hot_money` 的伪映射。
   - 复用 `rps_rotation._load_concept_map_df(repo, kind)`（兼容概念与各级行业成员拆分），结合近 `days` 日 **`kline_daily_enriched`**（取 `amount / change_pct / signal_limit_up`）与本地 `data/dragon_tiger/date=*.json` 的 `org.stock_items`（按 `thscode` 代码匹配，遇 `state == "source_unavailable"` 或缺 `org` 键时置 `org_net_buy_hits = None`），计算每个上榜板块的两项客观指标：
     - `core_cap_amount_share`：板块内近 5 日均成交额 `>= 20 亿` 的容量股成交额占板块总成交额比例；
     - `org_net_buy_hits`：窗口内该板块成员登上龙虎榜 `org` 机构净买入（`org_net_value > 0`）的总股次（无可用本地龙虎榜缓存时置 `None`）。
   - 按严格互斥的 `if / elif / else` 三档优先级将每个上榜概念/行业唯一归入单一章节（绝不跨章重复归属）：
     ① **优先判 `capacity_institutional`（“大容量/机构席位驱动”）**：`core_cap_amount_share >= 0.35` 或 `(org_net_buy_hits is not None and org_net_buy_hits >= 3)`（当 `core_cap_amount_share < 0.20` 但满足 `org_net_buy_hits >= 3` 时优先归入本章，并附注“中小盘机构席位抢筹”）；
     ② **否则判 `elastic_speculative`（“中小盘弹性/短线游资博弈”）**：未命中 ①，且 `core_cap_amount_share < 0.20` 且 `(org_net_buy_hits is None or org_net_buy_hits == 0)` 且以中小盘涨停弹性为主（窗口内曾 `signal_limit_up` 成员占领涨前五比例 `>= 50%` 或近 5 日均额 `< 20 亿` 成员贡献主要涨幅）；
     ③ **其余归入 `balanced_mixed`（“容量与弹性均衡共振”）**：落入中间带（如 `0.20 <= core_cap_amount_share < 0.35` 或 `org_net_buy_hits in (1, 2)`），客观陈述混合资金特征而不强贴单一定性；缺本地龙虎榜缓存（`org_net_buy_hits is None`）时在提示词头如实注明仅按容量成交结构划分。

## 6. 代码改动清单、实施顺序与确定性验收测试矩阵

### 6.1 模块改动归属表

| 模块 / 文件 | 责任边界与具体改动内容 |
| --- | --- |
| [backend/app/services/ext_presets.py](../backend/app/services/ext_presets.py)、[services/ext_data.py](../backend/app/services/ext_data.py)、[tickflow/sector_review_reader.py](../backend/app/tickflow/sector_review_reader.py)、[jobs/daily_pipeline.py](../backend/app/jobs/daily_pipeline.py) & [services/evening_report_sandbox.py](../backend/app/services/evening_report_sandbox.py) | 保留步骤 7 前 `cn_today() != today` 硬门禁，向 `commit_prepared_preset` 与 `sync_classifications` 显式传 `target_day`；先写 `timeseries/date={day}/part.parquet` 后写顶层快照（失败从 `.bak` 原子回滚）；`ExtConfig` 显式克隆、`SectorReviewReader` 透出命中 `concept_snapshot_date`；`ready/*.json` `memberships` 聚合宽表回填与 `{exact_pit_days, lagged_pit_days, fallback_days, first_pit_date}` |
| [backend/app/strategy/intraday_features.py](../backend/app/strategy/intraday_features.py)、[services/evening_report_intraday.py](../backend/app/services/evening_report_intraday.py)、[services/evening_report_backtest.py](../backend/app/services/evening_report_backtest.py)、[api/evening_report.py](../backend/app/api/evening_report.py)、[scripts/export_evening_baseline.py](../backend/scripts/export_evening_baseline.py)、[strategy/paper.py](../backend/app/strategy/paper.py) & [evening_report_tracking.py](../backend/app/services/evening_report_tracking.py) | **阶段 A 先行落地**：`intraday_features.py` 新增 4 项盘中特征与 `confirm_intraday_dip_5m_entry / confirm_tail_1430_pullback_entry`；公开同源 `select_gem_washout_1430()`（`240/210` 等效量比、`low_1430`、严异空间拦截）；`paper.py` 新建账户默认印花税改为 `0.0005`；回测扩展至 `D+16` 追索一字跌停（未开板浮亏入分母）、替代式 `25 bps` 滑点、三种正交 `dip_entry` 与前复权折算；API 与基线脚本透传新参数；`_prepare_tracking` 保 symlink 校验与清理 `-wal/-shm` 后 `os.replace` |
| [backend/app/services/market_phase.py](../backend/app/services/market_phase.py)、[market_sentiment.py](../backend/app/services/market_sentiment.py)、[sentiment_observations.py](../backend/app/services/sentiment_observations.py)、[market_eye.py](../backend/app/services/market_eye.py) & [indicators/index_elliott_wave.py](../backend/app/indicators/index_elliott_wave.py) | `sentiment_observations.py` 放开全历史传入 120 日窗口；市场六阶段（含 `ignite` 水位）与情绪 `heat_level / sentiment_state` 统一按 120 日因果分位数定标（`N < 40` 冷启动缩放）；`market_eye.py` 补齐 `active_non_st` 与 `cyb_above_ma5`；波浪基于 `ma20` 列与整轮推动起点 `p0` 在实时 `causal` 输出 `("横盘", "A", "良性回踩")` |
| [backend/app/services/evening_report_rules.py](../backend/app/services/evening_report_rules.py)、[evening_report_store.py](../backend/app/services/evening_report_store.py)、[evening_report_mindset.py](../backend/app/services/evening_report_mindset.py)、[evening_report_observation.py](../backend/app/services/evening_report_observation.py)、[evening_report_slow_climb.py](../backend/app/services/evening_report_slow_climb.py)、[evening_report_gem_washout.py](../backend/app/services/evening_report_gem_washout.py)、[evening_report_consolidation.py](../backend/app/services/evening_report_consolidation.py)、后端文案 & [frontend/src/pages/Review.tsx](../frontend/src/pages/Review.tsx) | **阶段 B 同步切换**：`SELECTION_POLICY_VERSION = "mainline-track-v5"`，同日旧 `v4` 指针允许无错原子切换至 `v5`，同批升版 `export_evening_baseline.py` 白名单并清理前后端 `"v4 晚报"` 硬编码文案；L2 心法连续扣仓、`< 0.15` 防碎仓归零（保 `pre_ok` 原值）、`09:25` 竞价实时跌停定标与反转波浪滞后豁免；S/W 轨定版与 P 池 `consolidation-v2`（区分主线/非主线辨识度与非突破整理日缩量） |
| [backend/app/services/ordinary_minute.py](../backend/app/services/ordinary_minute.py)、[evening_report_intraday.py](../backend/app/services/evening_report_intraday.py)、[evening_report_monitor.py](../backend/app/services/evening_report_monitor.py)、[strategy/paper.py](../backend/app/strategy/paper.py)、[strategy/paper_auto.py](../backend/app/strategy/paper_auto.py)、[api/paper.py](../backend/app/api/paper.py) & [quote_service.py](../backend/app/services/quote_service.py) | 普通分钟池纳入晚报可交易股、`D-1` 首板 `300/301` 及 `user_scope` 锁下带 `evening_stop_price` 持仓股；`09:25 / 14:30` 双时点动态门控与 `recap_risk`；`fills.jsonl` 持久化 `evening_stop_price` 纯函数重放与除权碎股全平；每分钟共享盘中评估器同源驱动管理员 5m 右侧托管提醒与全用户 `paper_auto`（强制 `market` 单、当轮立即 `evaluate_intraday` 撮合、封跌停静默待机待翘板/次日开板即卖） |
| [backend/app/services/recap_memories.py](../backend/app/services/recap_memories.py)、[recap_slices.py](../backend/app/services/recap_slices.py)、[recap_pipeline.py](../backend/app/services/recap_pipeline.py)、[evening_report_jobs.py](../backend/app/services/evening_report_jobs.py)、[api/market_recap.py](../backend/app/api/market_recap.py)、新增 `recap_catalysts.py` & `recap_scorecard.py` | 第 1、2 步必填枚举与 `benchmark_symbols` 校验，第 3、4 步 `sector_id / symbol` 白名单校验与 `polarity` 直接映射影子徽章色调；新增 `DataFactId` 与 `ensure_seeded()` `revision==1` 原位补齐 `M01`–`M06`；切片补齐 `previous_scorecard`、`seal_sequence / prev_seal_sequence`、近 5 日轨迹与 `[as_of-5d, as_of]` 因果截断巨潮预取；双入口同步执行 `sync_scorecard`、已核销窗口不可变冻结与 `d3` 终局记忆归因 |
| [backend/app/services/stock_analyzer.py](../backend/app/services/stock_analyzer.py) & [concept_rotation_analyzer.py](../backend/app/services/concept_rotation_analyzer.py) | 个股分析扩至 250 日经服务层注入五大确定性结构、30 日 K 线明细、前复权支撑距离与 `sell_capacity` 纯客观持仓；轮动分析同时兼容 `concept` 与各级 `industry`，结合 `kline_daily_enriched` 与 `dragon_tiger` `thscode / org_net_value > 0` 按三档互斥规则归类 |
| 前端 [evening.ts](../frontend/src/lib/api/types/evening.ts)、[review.ts](../frontend/src/lib/api/types/review.ts)、[paper.ts](../frontend/src/lib/api/types/paper.ts)、[EveningBacktestWorkbench.tsx](../frontend/src/components/evening-report/EveningBacktestWorkbench.tsx)、[EveningReportContent.tsx](../frontend/src/components/evening-report/EveningReportContent.tsx)、[PipelineStageCard.tsx](../frontend/src/components/review/PipelineStageCard.tsx)、[MemoryPlaybookDrawer.tsx](../frontend/src/components/review/MemoryPlaybookDrawer.tsx) & [AutoRulesPanel.tsx](../frontend/src/pages/paper/AutoRulesPanel.tsx)（含 `SetupCard.tsx`） | 回测工作台暴露 `dip_entry`、`stop_slippage_bps`、`pit_only` 与点时覆盖提示；复盘卡片展示分支三态 `news_catalyst`、当日/前日首封时序与 `d1 / d3` 核销徽章；记忆卡抽屉按策略 A 展示当前 `revision` 胜率徽章；模拟盘自动跟单面板完整补齐 `evening_plan`（池子多选、`evening_cap`、`respect_recap_warnings`） |

### 6.2 推荐六阶段实施顺序（每阶段独立可测、小步合入）

1. **阶段 A（校准度量衡与盘中共享特征）**：步骤 7 `commit_prepared_preset / sync_classifications` 显式传 `target_day` 先分区后顶层原子双写（含回滚）、`ExtConfig` 克隆 + `SectorReviewReader` 命中日期透出与 `ready/` 宽表回填 + `intraday_features.py` 4 项盘中特征与 2 个入场纯函数 + `evening_report_intraday.py` 公开同源 `select_gem_washout_1430()` + `paper.py` 新建账户 `0.0005` 印花税 + 回测 `D+16` 一字跌停止损追索（未开板入分母）、替代式 `25 bps` 滑点、三种正交 `dip_entry`（含 API 与 `export_evening_baseline.py` CLI 参数）+ `tracking.sqlite3` 安全覆盖。
2. **阶段 B（晚报 `v5` 指标去过拟合与版本同步）**：`sentiment_observations.py` 全历史传入 + 120 日滚动分位数市场阶段/温度（含 `sentiment_state` 与 `ignite` 水位联动）+ `market_eye.py` `active_non_st / cyb_above_ma5` + 波浪 `ma20 / p0` 实时良性回踩与冰点反转滞后豁免 + L2 心法连续扣仓、`09:25` 竞价实时跌停与 `< 0.15` 防碎仓归零（保 `pre_ok`）+ S/W/P 池定版切换至 `mainline-track-v5`（含同日旧 `v4` 指针无错切换、`export_evening_baseline.py` 白名单升版及清理 `"v4 晚报"` 文案）。
3. **阶段 C（盘中右侧、托管监控与 `paper_auto` 全用户对齐）**：普通分钟池纳入晚报可交易股、`D-1` 首板 `300/301` 与持仓止损股 + `09:25 / 14:30` 双时点动态门控 + `fills.jsonl` 持久化 `evening_stop_price` 纯函数重放与除权碎股全平 + 每分钟共享盘中评估器同源驱动管理员 5m 右侧托管提醒与全用户 `paper_auto`（强制 `market` 单、当轮立即 `evaluate_intraday` 撮合、跌停锁板静默待机待翘板/次日开板即卖）+ 前后端完整 `evening_plan` 跟单表单。
4. **阶段 D（四步复盘证据链与公告催化）**：第 1、2 步必填枚举与 `benchmark_symbols` 校验 + `UpstreamStageContext` 透传 `branch_verdicts` + `sector_id / symbol` 白名单校验与 `polarity` 影子徽章定色 + 第 2～4 步 `DataFactId` & `ensure_seeded()` `revision==1` 原位补齐 `M01`–`M06` + 当日/前日首封时序与 5 日轨迹 + `previous_scorecard` 冷启动空结构降级 + `[as_of-5d, as_of]` 因果截断巨潮 20s 非阻塞预取与三态 `news_catalyst`。
5. **阶段 E（复盘核销闭环与前端联动）**：`recap_scorecard.sync_scorecard` 双入口同步运行、已核销窗口不可变冻结、全四步客观组/停牌分窗口 `miss > hit > neutral` 判据与 `d3` 终局记忆卡胜率 + `09:25 / 14:30` 逐账户 `recap_risk` 与 `respect_recap_warnings` 联动 + 前端回测工作台、复盘卡片与记忆抽屉胜率徽章。
6. **阶段 F（AI 分析模块重构与基线文档同步）**：`stock_analyzer.py` 250 日服务层五大结构注入、前复权支撑距离与 `sell_capacity` 纯客观持仓 + `concept_rotation_analyzer.py` 概念/行业统一三档互斥资金结构重构 + 全套领域文档回写与 `v5` 实证复跑。

### 6.3 确定性验收标准与测试矩阵

| 验收维度 | 必须通过的确定性自动化用例 |
| --- | --- |
| 点时概念与旧版无错降级 | ① 保留步骤 7 前跨日硬门禁，步骤 7 提交阶段跨零点落盘已预取快照仍严格写 `timeseries/date={T}`，`D1/D2` 概念变化后回放 `D1` 命中 `D1` 且 `concept_coverage` 精确区分 `exact_pit_days` 与 `lagged_pit_days`；② 已存在 `tracking.{old_policy}.sqlite3`（含 `-wal/-shm`）时升版 `v5` 经 `os.replace` 重建零异常，发版当日已有旧 `v4` 指针时自动任务无缝切换至 `v5`；③ 读取历史 `v4` 定稿、旧 `intraday_slots`、缺 `direction_bias / regime_preference / polarity` 旧复盘归档及 `recap_memories.json`（仅 `ensure_seeded` 对 `revision==1` 原位补齐且不升 `revision`）零 HTTP 500 |
| 回测跌停锁死与零穿越低吸 | ① `D+2`、`D+3` 连续一字跌停、`D+4` 开板时按 `D+4` 真实开盘价扣替代式 `25 bps` 滑点与万五印花税/佣金结算，至 `as_of` 未开板标 `"跌停锁死未开板"` 且暂计浮亏纳入 `evaluated` 分母；② `intraday_dip_5m` 先过盘前低开破止损/高开 `>3%` 过滤，瀑布下跌无 5m 阳线站回不误买，缺分钟记 `"分钟数据不足"`；③ `tail_1430` 对 W 轨独立按 `D` 日 `{D}_1430.json.gz` 或 `<=14:30` 分钟重算（前复权折算，无快照因果读 `0925 / D-1` 门控，脱榜股如实保留），对 B/S(`T0`) 按 `D+1` `14:30` `confirm_tail_1430_pullback_entry` 评价 |
| 晚报 `v5` 指标去悬崖 | ① `sentiment_observations` 全历史激活 120 日分位数（`heat_level` 与 `sentiment_state` 同步）；扣核按钮前剩余仓位 `>= 0.30` 时 `9.9%` 与 `10.1%` 处 `position_cap` 变化 `< 0.02`，`< 0.15` 防碎仓归零关闭全轨且保持 `pre_ok` 原值，`09:25` 不因昨日跌停数误熔断；② 上证 5 浪推动后相对 `p0` 回撤 `38%` 且站稳 `ma20` 时实时 `causal` 为 `"良性回踩"`，反转初期前 1～4 日豁免滞后下杀扣仓；③ S 轨双成交额门槛、W 轨 `d1_ratio = 8.0` 拦截、P 池主线/非主线辨识度与突破前整理日缩量均精确判定 |
| `paper_auto` 全用户与托管监控 | ① **非管理员普通用户**启用 `evening_plan (side="auto")` 时，`09:25 / 14:30` 动态门控生效，买单与止损强制 `market` 并当轮立即 `evaluate_intraday` 成交；`D` 日 `14:30` 已买 W 股次日不重买、止损后同日不买回；`evening_stop_price` 由 `fills.jsonl` 纯函数重放保留（手工/其他策略持仓严格为 `None`），除权碎股止损一次性全平，封死跌停静默待机不刷 `expired` 废单、翘板/次日开板立即卖出；② 管理员托管低吸提醒同步升为 5m 右侧且 `09:25` 暂停/剔除负向买入提醒；③ 多账户 `respect_recap_warnings` 隔离不误拦 `positive_karwei`，前端 `AutoRulesPanel` 完整支持创建 `evening_plan` |
| 四步复盘与核销台账 | ① 第 1、2 步强制校验枚举与切片内 `benchmark_symbols`，第 4 步请求必含第 3 步 `branch_verdicts`，影子徽章按 `polarity` 定色（例如 `"弱转强卡位"` 呈正向色）；② `sync_scorecard` 在步骤 16 / 手动运行切片前同步先跑消除竞态，已核销窗口不可被事后重跑覆写；③ 巨潮预取严格按 `[as_of-5d, as_of]` 因果截断不泄未来公告，超时未覆盖分支标 `"fetch_unavailable"` 且 `branch_catalysts_ready=False`；④ `recap_scorecard` 按 `D` 日客观组、全 A 超额、`D+1` 停牌判 `neutral` 核算全四步，`D+3` 到期后记忆卡直接取 `d3` 终局胜率 |
| AI 分析器重构 | ① `stock_analyzer` 扩窗 250 日经服务层注入箱体/缺口/断层/波次/异动结构、K 线仅 30 行，持仓使用 `sell_capacity` 动态可卖数与前复权支撑距离且无任何买卖操作指令；② `concept_rotation_analyzer` 同时支持 `concept` 与 `industry`，按 `dragon_tiger` `thscode / org_net_value > 0` 与 `kline_daily_enriched` 容量占比执行三档互斥归类 |

每阶段合入前必跑验证命令：

```bash
cd backend && uv run pytest -q && uv run ruff check app tests
cd frontend && pnpm test --run && pnpm build
git diff --check
```
