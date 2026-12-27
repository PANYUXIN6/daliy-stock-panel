# 第一步复盘的跨周期证据与记忆卡

[四张候选卡](recap-index-cards.json)仅供评估，全部为 `enabled=false`。模板不参与启动时的默认卡初始化。切片提供可观察的事实，历史脚本检验一组固定条件。当前没有把这些条件接入交易或自动决策。

## 先看一次判断怎么产生

`recap_slices.build_stage_slice` 在交易日 D 的收盘后装配 `index_style`。原有入口仍要求当日有晚报、收盘盘眼或概念主线中的至少一个。只读本地数据，盘中和盘后补采由采集端负责。第一步切片版本为 `index-style-v2`。

| 供 AI 核对的字段 | 取值与边界 |
| --- | --- |
| `market_amount` | 正式股票日线，沪深、含 ST、剔除停牌，不含北交所和 ETF。单位为元。两市缺一、存在未定版交易记录或金额异常时留空，不用盘眼总额拼接。均额和经验分位包含 D，分位为不高于 D 的天数占比。完整交易日历覆盖前一年且本年无缺口才给年内最低值。 |
| `indices` | 四个核心指数的连续正式日线、均线及单日变化、区间高低、收盘相对位置和上下影线。上证与创业板展示 20 日，另两指展示两日。波段和箱体最多用 250 个交易日，保留极值日和确认日。回撤从已确认上行段的高点量到其后最低价，另报按收盘测算的值。 |
| `breadth_history` | 仅比较同 `method_version`、同 `exclude_st` 的完整市场环境样本。涨跌家数、强跌、跌停、昨日涨停股大亏率和均线上方占比用各自原分母。百分数统一转为比例，0.01 表示 1%。前 5 和前 20 日均值不含 D。 |
| `intraday` | 读最后六个交易日的指数分钟线，检查每个时刻，按北京时间分上午和下午。兼容 240 根起点或终点标签、另带 09:30 集合竞价的 241 根终点标签。末价与正式日线相差超过 0.01 点时断开。仅将上证与深成指的分钟成交额合计用于同半日比较。 |
| `attack` | 当日和昨日概念前五、昨日标杆去重后的今日反馈、前五日每天有效且日均成交至少 20 亿元的容量样本。分支成分分别取对应日冻结快照。缺历史成分时只保留可核实的排名或标杆，反馈给出有效数与样本数。 |
| `previous_view` | 仅接入上一交易日第一步成功归档的观点及 `invalidation`。旧归档缺字段允许为空。该信息用来检验观点，不能充当独立行情证据。 |

小时线结束时刻依次为 10:30、11:30、14:00、15:00。日线和小时线各自比较本根收盘与四根前收盘。连续九根严格偏低且能确定起点时记一次低九，相等中断，第十根不重复。这里是明确的序列定义，未实现其他软件的全部序列规则。至少五个连续完整交易日才能判定当日全部小时触发情况。收盘时的计数与盘中触发分开保留。`triggers=null` 表示无法核实，`[]` 表示未触发。

## 离线复核

在 `backend/` 下运行，修改截止日或数据目录可以对不同快照复验。命令只输出 JSON，不启动流水线、调用模型或改写记忆。

```bash
.venv/bin/python -m scripts.evaluate_recap_index --data-dir ../data --as-of 2026-12-24
```

用 D 收盘可见的信息分组，再检查上证 D+1 至 D+5 是否跌破 D 的最低价、D+5 收盘是否高于 D 收盘、五日变动率中位数。对照组满足同一行的前提，但没有同时满足该行全部附加条件。缺必要数据的样本不充当对照。下表阈值用于本轮检验，未做参数寻优。

| 分组 | 共同前提 | 附加条件 |
| --- | --- | --- |
| 1 缩量 | 日低距含 D 的 20 日最低 ≤2%，沪深缩量且 60 日分位 ≤20% | 低点下移不超过 1%，收盘相对位置抬高，下跌占比下降 |
| 2 二次探底 | 已确认上行段之后，今日低点与高点后至昨日的最低点相差 ≤1% | 相比前次低点，量缩、收盘相对位置抬高、下跌占比下降 |
| 3 窗口 | 接近 20 日低点且日线或小时线触发低九 | 60 日成交额分位 ≤20%，收盘相对位置抬高，下跌占比下降 |
| 3 双周期 | 接近 20 日低点且日线触发低九 | 同日小时线也触发低九 |
| 4 启动 | 前五日至少一次接近 D 对应的 20 日低点，D 收涨 | 低点抬高，收盘越过昨日高点，创业板收涨，下跌占比下降 |
| 4 升级 | 已满足启动条件，有主线和昨日标杆数据 | 站上 MA20，成交额超 20 日均额，连续两天前五的概念中至少一个涨停数增加，昨日标杆平均上涨 |

“接近”统一按距含 D 的 20 日最低不超过 2% 处理。`1_without_location` 和 `3_dual_without_location` 是去掉该位置限制的补充检验。`unscored` 单列尚缺后续行情的观察，不计入统计。以实际返回的 `through` 核对日历截止日。

`all` 保留所有已到期观察日。`non_overlapping` 在每行中按日期先后保留第一个符合共同前提的样本，并跳过它的五日观察期，再按命中与对照分别统计。该方法减轻连续行情重复计数，也可能跳过后到的信号。各组可能相互重叠，不能跨卡相加。样本是关联观察，无法直接估计模型引用卡片的收益、精确买点、浪型必然性或盘中成交结果。

## 线上同步与验收

1. **先发布代码。** 在 `develop` 验证，通过评审后按项目流程合入 `main`，确认 CI 与远端采集端、服务端版本。卡片保存在各自环境的全局记忆库里，随代码发布的模板不会自动导入。不要覆盖线上 `data/recap_memories.json`、用户配置或历史归档。
2. **让线上独立补齐数据。** 先更新交易日历、正式股票和指数日线、除权因子和基础指标，再核对环境历史、概念主线和当日冻结成分。短期至少留出 60 个连续交易日，完整显示 120 日分位、波段和年内最低值需相应历史，第一步最多读取 260 日。旧日线快照异常走数据维护自检与精准修补。
3. **核验四指数收盘分钟。** 自动盘后管道（`postmarket=True` 且非 `evening_only`）在 `paper_settle` 之后自动执行 `sync_index_minute`，按本地已确认交易日历核验四指数最近 6 个交易日共 24 组数据并在时间预算内精准补采、先验真后整组替换（不依赖全市场股票分钟开关）。如需手工补采历史缺口，仍可通过管理员维护入口逐一提交 `POST /api/kline/sync_minute_single`（例如 `{"symbol":"000001.SH","days":6}`）。
4. **先查重再受控导入候选卡。** [recap-index-cards.json](recap-index-cards.json) 仅供研发/运维侧受控导入，页面抽屉不提供 JSON 导入入口。由于 `POST /api/market-recap/memories/batch` 每次都会生成新 `M_<8位hex>` ID、**没有自动查重能力**，导入前必须先调用 `GET /api/market-recap/memories?stage=index_style`，按 **`title` + `source_note`** 逐一比对查重：
   - 仅将线上缺失的卡片打包为 `{"cards":[...]}` 发给 `POST /api/market-recap/memories/batch`，保留 `verification_status: "pending"`、`enabled: false`、`invalidation_condition` 与 `data_requirements`；
   - 已有同 `title + source_note` 且内容一致的卡片跳过，切勿重复提交；
   - 若存在人工编辑或同名异版，先人工比对差异，再按线上返回 ID 调用 `PUT /api/market-recap/memories/{card_id}` 更新；
   - 完成后再次调用 `GET /api/market-recap/memories?stage=index_style` 核对四张卡处于「待验证 · 未启用」状态。
5. **日后决定试用时逐张启用。** 经确认后才对选定卡调用 `PUT /api/market-recap/memories/{card_id}`，提交 `{"enabled":true}`（验证状态保持 `pending`，待积累样本后再由人工标记 `verified`；实质修改已验证卡逻辑会自动递增 `revision`、回落 `pending` 并自动停用）。已有归档重跑第一步时用 `POST /api/market-recap/pipeline/rerun`，参数如 `{"as_of":"2026-12-24","stage":"index_style","reuse_slice":false}`（`reuse_slice=true` 时按旧切片实际数据分级降级，不借用最新行情）。
6. **分别核对数据、分级注入与引用。** 通过 `GET /api/market-recap/pipeline/archive?date=YYYY-MM-DD` 查看 `archive.stages.index_style`：
   - 先核对 `data_slice.version`、成交额缺日、广度口径、拐点确认日、`intraday.indices` 下各指数缺口和时刻；
   - 再核对 `injected_memories_snapshot`（每张卡冻结当时的 `revision`、`verification_status`、`invalidation_condition`、`injection_status: "full" | "degraded"`、`missing_data`、`runtime_constraint`）与同级 `skipped_memories`（必备数据不足时被程序化跳过，且绝不进入 `output.cited_memory_ids` 白名单）；
   - 停用时调用同一 `PUT` 传 `{"enabled":false}`，或设为 `{"verification_status":"deprecated"}` 自动停用，既有归档快照保持原样。
