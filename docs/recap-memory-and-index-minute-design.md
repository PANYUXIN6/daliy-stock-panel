# 盘后四指数分钟自动补采与复盘记忆卡分级注入设计

2026-12-27 · 开发架构设计（评审定稿）。现行盘后顺序以 [postmarket-pipeline.md](postmarket-pipeline.md) 为准，第一步跨周期证据与候选卡见 [recap-index.md](recap-index.md)。

**核心思路：采集层尽力保证四指数分钟齐全且写入前先验真；AI 复盘层在数据残缺时按实际数据降级并限制结论强度，仅在必备证据全缺时跳过卡片。** 长期记忆卡的产品界面围绕复盘思路本身设计，隐藏 JSON 等底层传输格式。

## 1. 目标、原则与总体分层

### 1.1 要解决的两个真实缺口

1. **四指数分钟收盘无自动完整性保障**：现有普通分时仅在盘中轮询（末轮常停在 14:59，偶发盘中断档），盘后步骤 10 `sync_minute` 只同步股票分钟表 `kline_minute` 且受全市场分钟开关控制，未核验与补采 `kline_index_minute`。
2. **记忆卡注入缺少数据完备性门控与结论限制**：现有流水线将某环节全部 `enabled=true` 的记忆卡无差别送入模型，未检查卡片所依赖的日线、分钟线、实际探底日比较数据或广度是否齐全，也未约束模型在缺数时不得越界得出结论。

### 1.2 核心产品与架构原则

- **三个独立问题彻底解耦**：**数据是否齐全**（客观输入完备性）、**记忆卡是否适用**（当日行情是否触发形态前提）、**判断是否有效**（历史样本验证状态）相互独立，架构上绝不混为一谈。
- **分级结论限制**：缺少核心证据时，禁止得出对应结论（必要时跳过整卡）；缺少辅助或高阶层级证据时，允许继续在已有数据范围内分析，并显式降低判断强度。
- **60 分钟线由 1 分钟线合成**：沿用 [recap_minutes.py](../backend/app/services/recap_minutes.py) 的既有规则，核验全部 240/241 根 1 分钟线后按午休切分 `10:30 / 11:30 / 14:00 / 15:00` 四根小时线，不单独采集 60 分钟周期。
- **采集层有界非阻塞**：四指数分钟补采挂在自动盘后管道中、早于四步复盘启动，带整体时间预算与写入前验收；失败、超时或上游历史缺口不拖垮主管道与晚报，交由复盘层降级处理。
- **记忆卡产品面去技术化**：前端「长期记忆卡」抽屉围绕**标题、长期状态、适用场景、复盘思路、反证条件**呈现，仅保留新增记忆、AI 蒸馏、编辑记忆、启用/停用（并预留未来「验证记录」所需版本与快照字段）；不在页面暴露 JSON 导入/导出或内部字段键名。
- **范围边界（Non-Goals）**：不改动手动「更新日常数据」（`with_analysis=True`）不碰分钟的约定；本期不实现「验证记录」统计面板；不自动启用 [recap-index-cards.json](recap-index-cards.json) 中的四张候选卡。

### 1.3 两层联动数据流

```text
[第一层：盘后数据采集层 (collector)]
  步骤 1–6 维表 / 正式日线 / 因子 / 指标 / 四指数正式日线验收
    -> 步骤 7–9 分类 / 环境 / 主线 / 晚报就绪 / 模拟盘结算
    -> 新增 sync_index_minute (仅 postmarket=True 且非 evening_only，默认整体预算 120s)
         ① 按本地已确认日历取截至 D 的最近 6 个交易日，共 4×6=24 组
         ② 复用 recap_minutes.session + 正式日线收盘差 <= 0.01 逐组核验
         ③ 仅对缺口(标的, 日期)在剩余预算内补采(raw_basis=True)
         ④ 写入前先验证新数据完整且收盘对齐 -> 按(指数, 交易日)整组替换落盘
            (不完整的新数据绝不覆盖原记录) -> 刷新视图 -> 按组数汇报摘要
    -> 步骤 10–13 可选股票分钟 / 盘口 / 榜单 / 复盘快照发布 -> 释放执行槽
    -> 步骤 14 独立每日晚报 -> 步骤 16 可选四步白盒复盘

[第二层：AI 复盘分级注入层 (recap_slices + recap_memories + recap_pipeline)]
  build_stage_slice(D, stage) 生成客观切片
    -> select_stage_memories(stage, data_slice, enabled_cards)
         ├─ 必备与增强数据齐全       -> full 完整参与
         ├─ 必备满足但部分维度缺失   -> degraded 部分数据缺失 + 逐项结论限制指令
         └─ 必备数据不满足           -> skipped 因数据不足跳过 (记入 skipped_memories)
    -> 全新 2-message 上下文研判 -> 原子归档 data/recap_pipeline/{D}.json (含 revision 快照)
    -> /review 抽屉展示长期状态；白盒证据区展示当次使用状态与结论限制
```

## 2. 第一层：盘后四指数分钟自动核验与补采

### 2.1 在盘后管道中的位置与触发边界

在 [daily_pipeline.py](../backend/app/jobs/daily_pipeline.py) 的 `run_now()` 中，新增阶段 `sync_index_minute`，固定排在**步骤 9（`paper_settle` 模拟盘结算）之后、步骤 10（`sync_minute` 可选全市场股票分钟）之前**。

| 触发入口 | 是否执行 `sync_index_minute` | 原因 |
| --- | --- | --- |
| 自动盘后管道（`postmarket=True, evening_only=False`） | **执行**（不依赖全市场股票分钟开关） | 步骤 6 已验收四指数正式日线，步骤 8 已写晚报就绪；在本轮主管道退出前落盘，步骤 16 四步复盘启动时即已就绪 |
| 手动准备晚报（`postmarket=True, evening_only=True`） | **不执行** | 晚报不依赖四指数分钟线，维持步骤 8 后即止的既有契约 |
| 手动「更新日常数据」/「补齐历史」（`with_analysis=True`） | **不执行** | 遵循 [postmarket-pipeline.md](postmarket-pipeline.md) 分钟历史与手动日线更新解耦的既有约定 |
| 无分钟能力（`ordinary_minute.minute_allowed(capset) == False`） | **跳过**（记录 `skipped`） | 与其他可选能力一致，缺能力明确跳过不报错 |

### 2.2 完整性核验口径（与复盘切片单一权威对齐）

核验对象固定为 [index_const.py](../backend/app/services/index_const.py) 定义的 `CORE_INDEX_SYMBOLS`（`000001.SH`、`399001.SZ`、`399006.SZ`、`000680.SH`），窗口为本地已确认交易日历截至当日 `D` 的**最近 6 个交易日**（60 分钟低九需连续 5 个完整交易日，切片按 6 日读取以覆盖跨日边界）。

- **严禁复用**仅查首尾时间戳的 `kline_sync.minute_session_covered`，它无法识别盘中分钟断档。
- **直接复用** [recap_minutes.py](../backend/app/services/recap_minutes.py) 的 `session()` 与 [recap_index.py](../backend/app/services/recap_index.py) 的正式指数日线 `daily_history(..., indices=True)`，对 4 指数 × 最近 6 日逐一核对，命中以下任一条件即判为缺口：
  1. **分钟不完整**：不满足 240 根起/终点标签或 241 根含 `09:30` 集合竞价的完整北京时间序列（涵盖只采到 `14:59` 缺收盘、`11:30`/`15:00` 缺尾、盘中任意单分钟断档、秒/微秒非零或 `close` 非正/NaN）；
  2. **缺正式日线**：当日无正式 `kline_index_daily`（`quote_ts IS NULL`）可对照（此类不发起无意义的分钟补采，记缺口原因）；
  3. **日线与分钟收盘不符**：当日最后一根有效分钟 `close` 与正式日线 `close` 偏差超过容差 `0.01 + 1e-9` 点（避免 IEEE 754 浮点误差将恰好相差 `0.01` 的样本如 `3583.73 - 3583.72` 误判为缺口）。

### 2.3 精准补采的三项硬约束：先校验再整组替换、时间预算、按组数汇报

1. **零多余请求**：24 组 `(symbol, day)` 全部核验通过时，直接返回 `status="complete"`，零网络调用。
2. **先校验新数据，再按 `(指数, 交易日)` 整体替换落盘**：
   - **为何不能直接复用按 `(symbol, datetime)` 合并写入**：现有 [kline_sync.py:958](../backend/app/services/kline_sync.py#L958) 的 `_write_minute_partition` 采用「旧行 + 新行按 `(symbol, datetime)` 去重合并」。若原分区存有起点时间标签且缺 1 根（239 根），补采返回另一套合法的 241 根终点时间标签，两者合并后会变成 **242 根**，导致完整性校验仍然失败。
   - **正确写入协议**：拉取缺口数据（指数强制 `raw_basis=True` 不复权，自定义源沿用 `asset_type="index"` 路由并经北京墙钟归一）后，先在内存中对每个待补 `(symbol, day)` 执行 `recap_minutes.session()` + 正式日线收盘差 `<= 0.01 + 1e-9` 验收：
     - **验收通过的 `(symbol, day)`**：仅在落盘临界区持 `MINUTE_COLLECTION_LOCK` + `repo._write_lock`，对该日期分区内先**剔除旧的 `symbol` 全部记录**、再写入验收通过的新记录并原子替换文件，**保留同一分区其他标的的数据**；落盘后立即 `_refresh_single_view(repo, "kline_index_minute")` 并发布 `["minute"]`（同时确保 [job_runner.py](../backend/app/services/job_runner.py) 的 `finalize_market_data` 在本轮实际修复了至少 1 组指数分钟时包含 `"minute"`）。
     - **验收不通过的 `(symbol, day)`**：拒绝写入，**绝不覆盖原记录**，计入 `still_missing` 与 `gaps` 并记 WARNING。
3. **整体时间预算（默认 120 秒）、倒序优先与取消优先**：
   - 现有 [kline_sync.py:61](../backend/app/services/kline_sync.py#L61) 的 `_sdk_call_with_deadline` 默认守护超时为 `_SDK_CALL_DEADLINE_S = 600.0` 秒，且 [kline_sync.py:1104](../backend/app/services/kline_sync.py#L1104) 存在分批请求、限速等待、超时继续下一批以及自定义源失败后回退 TickFlow 的路径。
   - 整个补采任务共享唯一单调时钟绝对截止时间 `deadline = time.monotonic() + budget_s`（默认 `120.0` 秒），并遵守六项执行约束：
     - **按交易日倒序补采**：优先补采当天 `D` 及最近交易日，再向前处理历史缺口，最大限度保障卡 03 所需的近 5 日连续小时线；
     - **全链路重算剩余时间**：每次网络请求、分批限速等待、自定义源失败回退 TickFlow 之前均重新计算 `remaining = deadline - time.monotonic()`，并透传给 `_sdk_call_with_deadline(..., timeout_s=remaining)`（限速等待超过剩余预算直接中止而非死等）；
     - **预算耗尽即止损**：`remaining <= 0` 后严禁发起下一批请求或触发回退，记录 `timed_out=True` 与剩余缺口，立即放行后续管道步骤；
     - **写盘前二次复查**：网络请求返回后、持锁正式写盘前再次检查取消信号与 `deadline`；
     - **丢弃迟到结果**：已放弃等待的 daemon 线程即使后续返回也直接丢弃，不产生延迟写盘；
     - **取消信号最高优先**：`JobCancelledError`（`BaseException`）必须直接向上传播，不得被异常或超时逻辑吞掉。
4. **按「组数」汇报摘要，不拿分区写入行数冒充补采量**：
   - 底层分区写入函数返回的是合并后整张分区文件的行数（含未改动标的），不能代表本次补齐的分钟记录数。
   - `result["index_minute"]` 与任务日志统一按 `(指数, 交易日)` 组数统计：`expected_pairs`、`initially_complete`、`repaired_pairs`、`still_missing`、`timed_out`、`gaps`。任务摘要呈现为：「核心指数分钟数据：应核验 24 组，原有完整 21 组，补齐 2 组，仍缺 1 组。」
5. **非阻塞失败边界**：
   - `postmarket.run_scheduled` 按 `job["status"] == "succeeded"` 对当日去重；若把历史单日上游永久缺 1 分钟算作主管道失败，会导致 16:00–23:45 每 15 分钟重跑全市场日线/指标/环境管道。因此补采失败、超时或仍有缺口仅记 WARNING 与 `gaps`，不写入 `stage_errors`，不阻断复盘快照发布与晚报派生，由第二层 AI 复盘按残缺数据降级处理。

## 3. 第二层：记忆卡模型与按数据分级注入架构

### 3.1 记忆卡数据模型、四态验证状态与版本管理（向后兼容 `data/recap_memories.json`）

保留现有字段名以兼容既有接口与落盘文件，新增四个可选字段，彻底分离**启停状态**、**验证状态**与**内容版本**：

| 字段 | 类型与约束 | 产品语义 / 默认值 | 兼容说明 |
| --- | --- | --- | --- |
| `stage` / `title` / `condition` / `principle` | 既有 | 所属环节 / 标题（≤60 字）/ **适用场景**（≤300 字）/ **复盘思路**（≤500 字） | 不变，前端文案统一为「适用场景」「复盘思路」 |
| `invalidation_condition` | `str = ""`（≤300 字） | **反证条件**（否定该判断的盘面特征） | 旧卡缺失按 `""` 兼容 |
| `verification_status` | `"unassessed" \| "pending" \| "verified" \| "deprecated"` | **验证状态**（与 `enabled` 独立解耦）：未验证 / 待验证 / 已验证 / 已弃用 | **存量旧卡与内置 6 张种子卡 `M01`–`M06` 默认 `unassessed`（未验证），绝不伪标 `verified`** |
| `revision` | `int >= 1`（默认 `1`） | **判断逻辑版本号**（供未来按 `(card_id, revision)` 评估改版前后有效性） | 旧卡缺失按 `1` 兼容；仅修改逻辑字段时递增 |
| `data_requirements` | `CardDataRequirements \| None = None` | **数据依赖声明**（默认 `None` 无门槛） | 旧卡与种子卡默认 `None`，照常完整参与 |

**验证状态与启停联动规则（后端强约束）：**

| 内部状态 | 页面文案 | 含义 | 默认与流转约束 |
| --- | --- | --- | --- |
| `unassessed` | 未验证 | 存量旧卡或尚未开展验证的经验 | 历史文件缺字段及 6 张种子卡 `M01`–`M06` 保留原 `enabled`，验证状态为 `unassessed` |
| `pending` | 待验证 | 已提出、正在积累或验证样本 | **手动新增、AI 蒸馏批量入库、四张候选卡模板**均默认 `verification_status="pending"`、`enabled=false` |
| `verified` | 已验证 | 具备明确历史验证依据 | 若实质性修改判断逻辑，除显式置 `deprecated` 外，自动回落为 `pending` 且**自动停用（`enabled=false`）** |
| `deprecated` | 已弃用 | 不再适合当前复盘体系 | 置为 `deprecated` 时自动联动 `enabled=false`；禁止对 `deprecated` 卡片单独开启 `enabled=true` |

**修改操作对状态与启停的影响矩阵：**

| 操作 | 验证状态 | 启用状态 | `revision` |
| --- | --- | --- | --- |
| 新增记忆 / AI 蒸馏入库 | `pending`（待验证） | `false`（未启用） | `1` |
| 修改标题、来源备注 | 保持 | 保持 | 保持 |
| 实质修改**已验证**卡的判断逻辑 | 回落 `pending` | **自动停用（`false`）** | `+1` |
| 实质修改**未验证/待验证**卡的判断逻辑 | 保持 | 保持 | `+1` |
| 手动启用待验证卡 | `pending` | `true`（已启用） | 保持 |
| 设置为已弃用 | `deprecated` | 自动停用（`false`） | 保持 |

**`revision` 版本号递增规则**：仅当实质判断逻辑字段集合 `{stage, condition, principle, invalidation_condition, data_requirements}` 任一发生变更时 `revision += 1`；单纯切换 `enabled`、更新 `verification_status`、修改 `source_note` 或微调 `title` 不递增版本号。编辑卡片切换所属 `stage` 时，必须按新 `stage` 重新校验原有 `data_requirements`，不兼容则拒绝保存防止跨环节误配。当次归档的 `injected_memories_snapshot` 与 `skipped_memories` 均冻结保存当时的 `revision` 与 `verification_status`。

### 3.2 分级注入模型与细化原子数据能力注册表

`CardDataRequirements` 维持三集合结构，不引入 JSONPath 或脚本表达式：

```python
class CardDataRequirements(BaseModel):
    all_of: list[DataFactId] = Field(default_factory=list)   # 全部必备：缺任一项 -> skipped
    any_of: list[DataFactId] = Field(default_factory=list)   # 多周期/多通道至少满足其一：全缺 -> skipped，单缺 -> degraded
    optional: list[DataFactId] = Field(default_factory=list) # 增强/高阶证据：缺失不跳过 -> degraded 并施加明确结论限制
```

校验以纯函数直接检查当日 `data_slice`（零 I/O），严格区分**“底层数据缺失”**与**“当日行情未触发形态”**。以下注册表对齐 [recap_index.py](../backend/app/services/recap_index.py)、[recap_minutes.py](../backend/app/services/recap_minutes.py) 与 [evaluate_recap_index.py](../backend/scripts/evaluate_recap_index.py)：

| `DataFactId` | 适用环节 | 精确完备性判定（基于 `data_slice`） | 缺失时的结论限制（注入给模型） |
| --- | --- | --- | --- |
| `sh_daily_2d` | `index_style` | `indices["000001.SH"].continuous_days >= 2` 且近两日高低收齐全 | 缺少上证今昨正式日线，无法判断止跌与低点变化 |
| `sh_daily_nine` | `index_style` | `indices["000001.SH"].continuous_days >= 14` 且 `daily_nine` 非空（对齐 [recap_index.py:205](../backend/app/services/recap_index.py#L205)；`left_censored` 单独保留用于解释序列起点是否完整，不作为缺数判据，避免将 10 连涨/连跌误判为缺数据） | 上证连续日线不足 14 日，日线低九不可用，禁止判断日线时间窗口或双周期共振，输出须注明日线序列缺失 |
| `sh_position_20d` | `index_style` | `indices["000001.SH"].continuous_days >= 20` 且 `levels["20"]`、`ma["20"]` 非空 | 缺少上证 20 日连续日线，禁止确认处于 20 日低点支撑区域或站上 MA20 |
| `sh_structure_ready` | `index_style` | `indices["000001.SH"].structure` 非空（连续日线 ≥15 日；当日无回调/无二次探底属行情未触发，非缺数据） | 缺少上证连续日线波段结构输入，无法分析反弹后回撤结构 |
| `sh_low_tests_comparable` | `index_style` | **四步条件检查**：① `structure` 完整；② `len(structure.low_tests) == 2`；③ 两次低点满足 1% 距离条件 `abs(second.low / first.low - 1) <= 0.01`（历史 128 次双 `low_tests` 中有 46 次相距超 1% 不属二次探底）；④ **形态成立后**再核对实际两次探底日 `first` 与 `second` 的 `close_position`、`amount`、`breadth.down_pct` 均非空（未形成二次探底形态时视为不适用、不计缺数） | 二次探底形态已成立，但实际两次探底日的量能/收盘位置/同口径广度对比数据不全，允许分析回撤结构，**禁止确认承接改善** |
| `sh_intraday_5d` | `index_style` | `intraday.indices["000001.SH"].triggers is not None`（`[]` 为数据齐未触发，`None` 为分钟缺口或收盘偏离） | 上证 60 分钟线缺失（附 `gaps` 日期与原因），禁止判断小时线低九或双周期共振，输出须注明小时线缺失 |
| `intraday_session_amount` | `index_style` | `intraday.change_pct.am` 与 `pm` 均非空 | 缺少上下午分时段指数成交额对比，不拆分日内缩量节奏 |
| `cyb_daily_2d` | `index_style` | `indices["399006.SZ"].continuous_days >= 2` 且当日涨跌幅非空 | 缺少创业板日线表现，禁止确认市场共振启动 |
| `market_amount_20d` | `index_style` | `market_amount.today` 与 `market_amount.mean["20"]` 均非空 | 缺少沪深 20 日均额，禁止确认放量突破均额（行情升级受限） |
| `market_amount_60d` | `index_style` | `market_amount.today`、`prev` 与 `percentile["60"]` 均非空 | 缺少沪深 60 日成交额分位，禁止确认近期极致缩量 |
| `market_amount_ytd` | `index_style` | `market_amount.ytd_low` 非空（全年至今无缺日且覆盖上年） | 年初至今成交额覆盖不全，仅可评价 60 日分位，**禁止宣称年内地量** |
| `breadth_2d` | `index_style` | `breadth_history.last10` 末两日 `values.down_pct` 均非空 | 缺少同口径今昨两日市场广度，禁止确认下跌面收窄或广度共振 |
| `breadth_loss_metrics` | `index_style` | 当日 `breadth_history` 的 `strong_down_pct`、`limit_down`、`prev_lu_big_loss_rate` 均非空 | 缺少极端亏钱效应反证指标，输出须注明强跌/跌停/昨涨停大亏率缺失 |
| `attack_mainline_2d` | `index_style` | `attack.top5_by_day` 今昨均非空、重叠概念 `limit_up_count` 非空，且 `attack.prior_leaders` 非空满足 **`valid == sample > 0`**（对齐 [evaluate_recap_index.py:85](../backend/scripts/evaluate_recap_index.py#L85)） | 缺少完整主线扩散或昨日标杆全样本反馈，禁止确认行情升级 |
| `previous_view` | `index_style` | `previous_view` 非空 | 缺少上一交易日第一步观点，跳过前日观点回检 |
| `evening_report` | 全环节 | `evening_report_available is True` | 当日无正式 v4 晚报定稿，当前基于降级切片判断 |

创建/更新卡片时，Pydantic 校验 `data_requirements` 中所有 ID 必须已注册且允许用于该卡片的 `stage`，防止跨环节误配导致卡片永久不可注入。

### 3.3 三态判定规则与四张候选卡分层配置

对每张 `enabled=true` 的卡片，按以下确定性规则判定当次参与状态：

1. **因数据不足跳过（`skipped`）**：`all_of` 中存在任一缺失项，**或** `any_of` 非空且其全部项均缺失。卡片不进入 LLM 上下文、不进入 `cited_memory_ids` 白名单，记入 `skipped_memories`（含 `revision`）并写结构化日志。
2. **部分数据缺失（`degraded`）**：满足准入门槛，但 `any_of` 中存在未满足项 **或** `optional` 中存在缺失项。卡片照常注入，并按每个缺失项合成确定的中文结论限制列表 `runtime_constraint`，明确禁止越界结论。
3. **完整参与（`full`）**：`data_requirements` 为空，或 `all_of`、`any_of`、`optional` 全部满足。

**四张候选卡与内置种子卡的数据依赖矩阵**（[recap-index-cards.json](recap-index-cards.json) 保持 `enabled=false`、`verification_status="pending"`、`revision=1`，并拆分 `invalidation_condition`）：

| 卡片 | `all_of`（必备） | `any_of`（至少其一） | `optional`（缺失时降级并限制对应结论） |
| --- | --- | --- | --- |
| **01 极致缩量与下跌效率衰减** | `sh_position_20d`, `market_amount_60d`, `breadth_2d` | — | `market_amount_ytd`, `breadth_loss_metrics`, `intraday_session_amount` |
| **02 反弹后的调整结构与二次探底** | `sh_structure_ready` | — | `sh_low_tests_comparable`（条件检查实际两次探底日） |
| **03 多维度转折窗口识别** | — | `sh_daily_nine`, `sh_intraday_5d` | `sh_position_20d`, `market_amount_60d`, `breadth_2d` |
| **04 止跌、启动与行情升级分级确认** | `sh_daily_2d` | — | `sh_position_20d`, `cyb_daily_2d`, `breadth_2d`, `market_amount_20d`, `attack_mainline_2d`, `previous_view` |
| **内置种子卡 `M01`–`M06` / 存量卡** | —（`data_requirements=None`） | — | — |

**四张卡关键边界细则：**

- **卡 01**：具备 `market_amount_60d` 仅可评价近期（60 日）缩量分位；缺 `market_amount_ytd` 时禁止宣称“年内地量”；缺 `breadth_loss_metrics` 或 `intraday_session_amount` 时仅降低辅助反证或日内节奏判断强度。
- **卡 02**：历史 79 个二次探底样本中 36 个（45.6%）前低发生在昨天之前，且 128 次双 `low_tests` 中有 46 次两低点相距超 1%。因此按四步顺序判定：① `structure` 完整 → ② 存在两条 `low_tests`（[recap_index.py:269](../backend/app/services/recap_index.py#L269)）→ ③ 满足 `abs(second.low / first.low - 1) <= 0.01` → ④ 再检查实际两次探底日的成交额、收盘位置和同口径广度；未满 1% 距离属未形成二次探底，即使此前某日缺成交额也不报缺数；形态成立但比较数据不全时允许分析回撤结构，**禁止确认承接改善**。
- **卡 03**：拆开 `sh_daily_nine`（`continuous_days >= 14 and daily_nine is not None`）、`sh_intraday_5d`（60m 序列）与 `sh_position_20d`（≥20 日位置）：
  - 日线低九 + 60m 低九全齐 → 可判断是否双周期共振；单缺其一 → 仅判断另一周期时间窗口并注明缺失周期；两者均缺 → 跳过整卡。
  - 缺 `sh_position_20d` → 禁止确认处于 20 日低点支撑区域。
  - **时间信号与位置条件分记**：即使出现双周期低九（如 2026-12-24 距 20 日低点 2.90% > 2%），模型须分别记录时间信号与 20 日位置距离，保留严格条件边界，不得把观察到时间信号直接解释为全部条件满足。
- **卡 04（四级递进结论上限，对齐 [evaluate_recap_index.py:71](../backend/scripts/evaluate_recap_index.py#L71)）**：
  - 仅具 `sh_daily_2d` → 最高允许**止跌观察**（低点变化、收盘位置）；
  - 叠加 `cyb_daily_2d` + `breadth_2d`（缺 `sh_position_20d`）→ 最高允许**短期反弹、指数共振观察**（**禁止确认启动**）；
  - 再叠加 `sh_position_20d` 且满足原始行情前提（前五日至少一天距 20 日最低 ≤2%、当日收涨）→ 方可进入**启动确认**；
  - 再叠加 `market_amount_20d` + `attack_mainline_2d`（且昨日标杆 `valid == sample > 0`）→ 方可进入**行情升级确认**（任一缺失最高停留在启动确认，禁止升级）。

### 3.4 提示词、归档与流式事件契约

- **流水线执行顺序**（[recap_pipeline.py](../backend/app/services/recap_pipeline.py) 的 `stream_pipeline_run` 与 `stream_pipeline_rerun`）：先装配 `data_slice`，再调用 `recap_memories.select_stage_memories(stage, data_slice, data_dir=base)` 得到 `(injected, skipped)`。
- **LLM 注入载荷**（`build_stage_messages`）：每张注入卡包含 `id`、`title`、`condition`、`principle`、`invalidation_condition`（非空时）；若当次为 `degraded`，附带 `data_status: "degraded"`、`missing_data`（中文标签列表）和 `runtime_constraint`（逐项结论限制）。系统提示词要求：遇到 `degraded` 卡片时严格遵守 `runtime_constraint`，不得脑补缺失维度或越级下结论，并在要点中注明缺口；时间信号与位置条件须分开陈述。
- **归档与 NDJSON 事件向后兼容**：
  - `stage_slice` 事件与 `data/recap_pipeline/{YYYY-MM-DD}.json` 的 `stages[stage]` 保留既有 `injected_memories_snapshot`（每张冻结快照包含当时的 `revision`、`verification_status`，以及当次运行态 `injection_status: "full" | "degraded"`、`missing_data: list[str]`、`runtime_constraint: str | None`），并新增同级可选列表 `skipped_memories: list[{id, revision, verification_status, title, missing_data, reason}]`（历史归档缺字段默认按 `[]` / `revision=1` 兼容）。
  - `cited_memory_ids` 白名单仅来自 `injected_memories_snapshot`；被跳过的卡片不会进入白名单。

## 4. 前端产品体验与交互边界

### 4.1 严格区分「长期状态」与「当次使用情况」

防止用户因为某日缺少分钟或广度数据，就误以为记忆卡被永久停用：

| 界面位置 | 展示语义 | 合法状态标签 |
| --- | --- | --- |
| **长期记忆卡抽屉**（[MemoryPlaybookDrawer.tsx](../frontend/src/components/review/MemoryPlaybookDrawer.tsx)） | 卡片本身的长期属性 | 验证状态：`未验证` / `待验证` / `已验证` / `已弃用`；启停状态：`已启用` / `未启用`（两个独立标签） |
| **当日复盘白盒证据区**（[PipelineStageCard.tsx](../frontend/src/components/review/PipelineStageCard.tsx)） | 该卡片在本次复盘中的实际执行情况 | `完整参与`、`部分数据缺失`（附中文结论限制说明）、`因数据不足跳过`（附缺失项原因）、`已被 AI 引用`（可附冻结版本如 `v2`） |

### 4.2 「长期记忆卡」抽屉：围绕复盘思路，屏蔽技术格式

抽屉只面向复盘方法论本身，**不出现 JSON 导入/导出按钮，不暴露内部依赖键名（如 `sh_intraday_5d`）**。

- **单卡阅读结构**：
  - 顶行：标题 + 两个独立长期状态标签（例如 `待验证` `未启用`、`未验证` `已启用`、`已验证` `已启用`、`已弃用` `未启用`），右侧仅保留管理员启停开关、编辑、删除（`已弃用` 卡片的启用开关禁用并提示原因）。
  - 正文三段清晰分层（反证条件为空时不占空行）：**适用场景**（`condition`）、**复盘思路**（`principle`）、**反证条件**（`invalidation_condition`）。
  - 底部元信息：来源备注（如有）及可选的版本号（如 `v2`，`revision > 1` 时展示）。
- **抽屉保留的核心操作**：
  1. **新增记忆**：表单含所属环节、标题、适用场景、复盘思路、反证条件（可选）、来源备注，**默认 `verification_status="pending"`（待验证）且 `enabled=false`（未启用）**；打开/关闭彻底重置临时表单，隔离新建态与编辑态。
  2. **AI 蒸馏**：抽屉顶部提供「AI 蒸馏」入口拉起既有 [DistillDraftModal.tsx](../frontend/src/components/review/DistillDraftModal.tsx)（同时保留复盘页右上角入口）。**必须修正现有 [DistillDraftModal.tsx:168](../frontend/src/components/review/DistillDraftModal.tsx#L168) 批量保存时硬编码 `enabled: true` 的行为**：蒸馏入库统一默认写入 `verification_status: "pending"`、`enabled: false`，并支持预览与编辑提炼出的 `invalidation_condition`，避免未经审核的新经验立即参与后续 AI 复盘。
  3. **编辑记忆**：支持修订适用场景、复盘思路、反证条件、验证状态与来源备注；保留原 `data_requirements` 不丢失（切换所属环节时按新环节重验数据依赖）。当修改已验证卡的判断逻辑时，提示用户保存后将递增版本、回落「待验证」并**自动停用**，避免变更后未经确认即影响每日复盘。
  4. **启用 / 停用**：独立开关控制是否参与后续 AI 复盘；设为「已弃用」自动联动停用。
  5. **验证记录（预留演进位，本期不建空壳面板）**：未来按 `(card.id, revision)` 聚合归档快照、引用记录与事后行情复验结果，展示每版思路的历史适用情况与有效性。

### 4.3 候选卡线上同步与任务进度展示

- **受控导入（先查重、再批量提交）**：[recap-index-cards.json](recap-index-cards.json) 仅供研发/运维侧使用。现有 `POST /api/market-recap/memories/batch` 每次都会生成新 `M_<8位hex>` ID、**没有自动查重能力**；线上导入前必须先调用 `GET /api/market-recap/memories?stage=index_style` 按 `title + source_note` 比对查重，仅提交缺失卡片（保留 `verification_status="pending"`、`enabled=false`），已有同名异版需先人工核对后按线上 ID 更新。导入完成后，线上抽屉即自动以业务思路卡片呈现。
- **盘后任务进度**（[ActiveJobCard.tsx](../frontend/src/components/data/ActiveJobCard.tsx)）：`STAGE_LABELS` 补充 `sync_index_minute: '核验并补采核心指数分钟 K'`，任务摘要按组数直接展示「核心指数分钟数据：应核验 24 组，原有完整 X 组，补齐 Y 组，仍缺 Z 组」，不展示混淆口径的分区写入行数。

## 5. 代码放置、改动清单与分阶段实施顺序

沿现有职责边界最小化落地，不引入新服务层或新存储目录：

| 模块 / 文件 | 职责归属与改动内容 |
| --- | --- |
| [backend/app/services/recap_minutes.py](../backend/app/services/recap_minutes.py) | 抽离共享只读核验函数 `inspect_core_index_minutes(data_dir, days, bars)` 与单日验收辅助，供复盘切片与盘后核验/写前验收共用单一权威口径 |
| [backend/app/services/kline_sync.py](../backend/app/services/kline_sync.py) | 为 `sync_minute_batch`（及自定义分钟源调用）支持透传剩余超时 `timeout_s` 至 `_sdk_call_with_deadline`；新增按 `(symbol, day)` 整组替换分区记录的原子写盘函数（保留同分区其余标的） |
| [backend/app/services/ordinary_minute.py](../backend/app/services/ordinary_minute.py) | `collect_minutes` 对 `asset == "index"` 强制 `raw_basis=True`；新增 `ensure_core_index_minutes(repo, capset, as_of, *, lookback_days=6, budget_s=120.0, on_progress=None, check_cancel=None)` 执行“核验 → 预算内补采 → 写入前验收 → 整组替换 → 按组数汇总” |
| [backend/app/jobs/daily_pipeline.py](../backend/app/jobs/daily_pipeline.py) & [backend/app/services/job_runner.py](../backend/app/services/job_runner.py) | 在步骤 9 与步骤 10 之间挂载 `sync_index_minute`（仅 `postmarket=True` 且非 `evening_only`），失败或超时软降级记录 `result["index_minute"]`；本轮有实际修复组时通知 `finalize_market_data(..., include_minute=True)` |
| [backend/app/services/recap_memories.py](../backend/app/services/recap_memories.py) & [backend/app/api/market_recap.py](../backend/app/api/market_recap.py) | 扩展 `invalidation_condition`、四态 `verification_status`、`revision` 递增与启停联动、`data_requirements` 契约校验；实现细粒度原子能力注册表与 `select_stage_memories`；更新蒸馏提示词以提取反证条件 |
| [backend/app/services/recap_pipeline.py](../backend/app/services/recap_pipeline.py) | `stream_pipeline_run` / `stream_pipeline_rerun` 改用 `select_stage_memories`，向 LLM 透传 `invalidation_condition` 与逐项结论限制，向归档与 `stage_slice` 冻结保存 `revision`、`verification_status`、当次状态与 `skipped_memories` |
| [frontend/src/lib/api/types/review.ts](../frontend/src/lib/api/types/review.ts) & [frontend/src/lib/recapPipelineStore.ts](../frontend/src/lib/recapPipelineStore.ts) | 同步 `MemoryCard`（含 `verification_status`、`revision`、`invalidation_condition`）、`SkippedMemory`、`RecapStageResult` 与流事件类型（兼容历史归档） |
| [frontend/src/components/review/MemoryPlaybookDrawer.tsx](../frontend/src/components/review/MemoryPlaybookDrawer.tsx) & [DistillDraftModal.tsx](../frontend/src/components/review/DistillDraftModal.tsx) | 抽屉按「标题 / 长期状态 / 适用场景 / 复盘思路 / 反证条件」重构且隐藏 JSON；修正 [DistillDraftModal.tsx:168](../frontend/src/components/review/DistillDraftModal.tsx#L168) 批量保存默认 `enabled: false` 与 `verification_status: "pending"` |
| [frontend/src/components/review/PipelineStageCard.tsx](../frontend/src/components/review/PipelineStageCard.tsx) & [ActiveJobCard.tsx](../frontend/src/components/data/ActiveJobCard.tsx) | 白盒区展示当次使用情况（完整参与 / 部分数据缺失 / 因数据不足跳过 / 已被 AI 引用）；任务进度卡按组数展示核心指数分钟摘要 |
| [docs/postmarket-pipeline.md](postmarket-pipeline.md)、[docs/recap-index.md](recap-index.md)、[docs/recap-index-cards.json](recap-index-cards.json)、[docs/REPO_MAP.md](REPO_MAP.md) | 同步盘后顺序、四张模板卡的新字段（保持 `enabled=false`、`verification_status="pending"`）、批量查重导入说明与模块地图 |

### 推荐五阶段实施顺序

| 阶段 | 工作内容 |
| --- | --- |
| **A** | 四指数分钟自动核验、补采、写入前验收与整组替换、120 秒整体时间预算与取消、按组数汇报摘要，同步 `postmarket-pipeline.md` 与管道回归 |
| **B** | 记忆卡细粒度原子能力注册表、四张卡数据依赖配置、分级注入引擎与逐项结论限制，接入 `recap_pipeline.py` |
| **C** | 四态 `verification_status`、`revision` 版本号递增、已弃用自动停用与已验证改版回落规则、冻结快照兼容 |
| **D** | 前端长期记忆卡抽屉（思路视图 + 长期状态 + `DistillDraftModal` 默认停用修正）、白盒证据区（当次使用情况）与任务摘要 |
| **E** | 按 `title + source_note` 查重后，将四张候选卡以「待验证 · 未启用」导入实际环境进行端到端验收 |

## 6. 验收标准与测试矩阵

| 维度 | 必须通过的确定性用例 |
| --- | --- |
| 四指数分钟核验与写前验收 | ① 14:59 缺收盘（终点标签）、盘中单分钟断档、收盘与日线差 `> 0.01 + 1e-9` 均判缺；② **240 根合法起点标签（末时刻 14:59）判定完整**，不能因无 15:00 误拒；③ **分钟与日线收盘恰好相差 0.01 点**（如 `3583.73` vs `3583.72`）判定通过，规避浮点误差；④ **239 根起点旧数据 + 241 根终点新数据**走整组替换而非合并变 242 根，且保留同分区其他标的；⑤ 补采本身不完整时拒绝覆盖原分区；⑥ 24 组全齐时零网络调用 |
| 盘后调度、预算、取消与摘要 | ① `minute_sync_enabled=False` 时自动盘后仍执行，`evening_only=True` 与 `with_analysis=True` 不执行；② 6 日均有缺口时**按交易日倒序优先补采最近交易日**；③ 共享 `deadline` 预算耗尽后禁止再发批次或触发回退，写盘前复查预算与取消，迟到结果直接丢弃，记录 `timed_out=True` 且不拖垮主管道与晚报；④ `JobCancelledError` 立即中断不被吞；⑤ 摘要按 `expected_pairs / initially_complete / repaired_pairs / still_missing` 准确汇报 |
| 四张候选卡数据依赖与降级 | ① **卡 01**：缺 `market_amount_ytd` 时禁宣称年内地量，缺 `breadth_loss_metrics` 降级注明；② **卡 02**：前低在 `D-3` 且满足 1% 距离时检查实际两探底日，两低点相距超 1% 时即使前低日缺成交额也不报缺数，形态成立但缺比较数据时禁判承接改善；③ **卡 03**：13 日不可用，14 日无论 `left_censored` 真假均可用 `sh_daily_nine` 但缺 20 日位置（禁判支撑区），20 日全齐，覆盖日线/小时线四象限；④ **卡 04**：四级递进上限（止跌观察 → 短期反弹/指数共振观察 → 20 日位置+原始前提启动确认 → 行情升级确认且 `valid == sample`）；⑤ 复用旧切片 `reuse_slice=True` 重跑按旧切片实际数据降级，不借用最新行情；⑥ 数据完整但行情未触发时允许参与分析，不应伪标为已成立信号；⑦ 内置 `M01`–`M06` 默认完整参与 |
| 验证状态、版本与兼容性 | ① 历史旧 JSON 缺新字段默认 `verification_status="unassessed"`、`revision=1`、`invalidation_condition=""` 且保留原 `enabled`；② 新增与蒸馏默认 `pending` + `enabled=false`；③ 置 `deprecated` 自动停用且禁止单独开启；④ 实质修改 `verified` 卡逻辑字段递增 `revision`、回落 `pending` 且**自动停用（`enabled=false`）**，仅改标题/来源/启停不变版本；⑤ 编辑卡片切换所属 `stage` 时按新环节重验 `data_requirements`，不兼容则拒绝；⑥ 归档快照与 `skipped_memories` 冻结当时 `revision` |
| 前端交互与构建 | ① 抽屉展示长期状态与「适用场景 / 复盘思路 / 反证条件」，无 JSON 入口，蒸馏批量保存传 `enabled: false`；② 白盒面板清晰区分当次「完整参与 / 部分数据缺失 / 因数据不足跳过 / 已被 AI 引用」，且**降级参与并被 AI 引用时同时展示降级与引用双标签**；③ `pnpm build`、Vitest、`uv run pytest`、`uv run ruff check` 与 `git diff --check` 全绿 |
