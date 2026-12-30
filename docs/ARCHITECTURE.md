---
generated_by: repo-map-first
authority_status: observed
---

# 当前架构与数据流

小帅工作台仅维护通过浏览器访问的 Linux 服务器版，由 React 前端、FastAPI 后端和服务器文件数据层组成。后端分为网页服务与唯一采集服务，采集服务持有调度、实时监控与任务执行，并把部分研究计算交给独立进程。本文描述源码中的主要关系；目录定位见 [仓库地图](REPO_MAP.md)，数据契约和修改要求见 [CONTRIBUTING.md](../CONTRIBUTING.md)。

## 系统关系

```mermaid
flowchart TD
    UI[React 页面与共享查询] --> WEB[web API 与认证]
    WEB --> LOCAL[只读仓库与 QuoteMirror]
    WEB -->|显式采集 配置 任务与AI| COLLECTOR[collector 唯一执行者]
    COLLECTOR --> PROVIDER[行情 Provider 与专有数据源]
    COLLECTOR --> DOMAIN[指标 策略 监控 调度]
    COLLECTOR --> WORKER[研究 worker 与AI服务]
    COLLECTOR --> NOTIFY[通知适配器]
    DOMAIN --> FILES[共享 DATA_DIR]
    WORKER --> FILES
    LOCAL --> FILES
    COLLECTOR -->|快照与更新事件| BRIDGE[shared_runtime]
    BRIDGE --> LOCAL
    BRIDGE -->|web SSE| UI
```

图表示主要控制和依赖关系，不是所有 Python import 的严格分层：当前 `api/` 也会直接组合领域对象，`strategy/paper.py` 等领域模块存在自己的文件读写。`tickflow/repository.py` 名字带有供应商标识，但其中仓库承担多个数据源共享的存储和读取职责。

## 启停与运行边界

[main.py](../backend/app/main.py) 的 `create_app` 根据 `SERVICE_ROLE` 创建角色，默认 `web`；[collector.py](../backend/app/collector.py) 显式创建 collector。collector 的 `lifespan` 取得共享目录独占锁，再初始化数据仓库、挖掘恢复、指标预热、数据源、行情、盘口、普通分时、可选全量分钟、调度、策略及监控引擎。任务恢复和关闭清理仅由 collector 执行。

web 的 `_web_lifespan` 创建只读 `DataStore`、`KlineRepository` 和 [QuoteMirror](../backend/app/services/shared_runtime.py)，加载后台计算后的行情快照，并与 collector 建立一条事件连接。web 不启动供应商轮询、监控执行、调度或任务恢复；缺少快照时返回已有空态。两个进程各有内存仓库和缓存，通过共享 `DATA_DIR` 和更新事件同步。

[collector_proxy.py](../backend/app/services/collector_proxy.py) 明确区分本地读与执行者路径。日线／分钟批量 POST 仍留在 web；配置、策略、监控、采集、回测和 AI 等操作，以及执行者持有的任务／配置查询转交 collector。代理不自动重试，collector 不可用时执行请求返回 503。collector 只绑定本机或私有容器网络，不作为浏览器公开入口。

财务 `GET /api/financials/status` 只在 web 读取本地表覆盖画像；任务和同步时间由 collector 的 `/api/financials/execution-status` 回答。执行状态不可用时，本地报表、搜索与历史报告仍可浏览。

网页服务重启不会取消 collector 的运行中任务。collector 重启时，已有 `JobStore` 恢复逻辑将被中断任务记为失败；这不等于自动续跑。容器部署为两个独立服务和共享卷，开发模式另有 Vite；各自健康状态由 `/health` 提供，具体启动与备份步骤见 [部署文档](deployment.md)。

## 历史数据与指标

盘后管道由 collector 默认在北京时间 16:00 自动发起，也可由数据页通过 [api/pipeline.py](../backend/app/api/pipeline.py) 手动发起。自动入口 [postmarket.py](../backend/app/services/postmarket.py) 只在本地日历确认的交易日运行，未完成时当天每 15 分钟重试；成功任务按持久化记录去重，手动取消后当天暂停。自动管道同步完整维表、正式日线、除权因子、指标和核心指数，通过当日覆盖与数值验收后，顺序提交分类、增量计算环境／情绪／主线，再结算模拟盘、处理可选分钟／盘口／榜单并发布复盘；ETF 与分钟保持原开关，A 股／核心指数／环境是自动任务固定范围。依赖、完成条件和边界见 [盘后同步顺序约定](postmarket-pipeline.md)。collector 内的任务管理负责去重、唯一写入槽、进度与协作式取消；管道执行协调实时行情暂停，完成或失败后的清理路径刷新仓库缓存；仅写独立财务表的长任务不暂停实时行情。单股日线／分钟获取、指数同步与候选财务核验复用同一 `JobStore`，接口返回 `job_id`，查询与取消仍走 `/api/pipeline/jobs`。

自动盘后及数据页“更新日常数据”“补齐历史”的股票池读取本轮维表的 `is_current` 标记。手动入口以 `with_analysis=True` 进入 `daily_pipeline.run_now`，补历史再传入 `override_start_date`；共用严格维表同步和 `postmarket.stock_universe`，本轮维表无有效数据时停止。TickFlow 元数据同步在严格模式额外读取 `CN_Equity_A` 完整成员名单，标记退市、合并等历史非当前成员；名单不可用或成员缺少维表信息时，在写维表前失败。历史记录仍保留，普通盘前同步不继承旧成员证据；自定义源可声明 `ext.is_current`，缺省状态继续兼容。停牌股保留在当前股票池，正式日线覆盖仍需当日停牌证据，不按缺行豁免。

自动任务取得正式日线后，`postmarket.reconcile_daily_status` 仅为未解释的缺行调用独立的 [交易状态适配器](../backend/app/data_providers/trading_status.py)，按目标日期核对东方财富停复牌区间与 IPO 日程。确认的全天停牌和尚未上市分别计入 `DailyCoverage.halted/not_listed`；当日上市／复牌、盘中临停、未知日期及实际取数失败仍须正式日线。状态分页、日期或网络异常阻止指标与环境计算。适配器每轮重新请求，沿用任务取消检查，不改变行情来源、仓库、generation 或发布缓存；状态结果仅随本次验收摘要保存。

[pipeline_prefetch.py](../backend/app/services/pipeline_prefetch.py) 在自动任务的日线与因子就绪后，以最多两个工作线程预取近端核心指数、概念／行业分类、竞价风向标和龙虎榜，与股票指标计算重叠。核心指数预取窗口最多 14 个自然日，三只可选异动基准在提交阶段按各自正式收盘日期单独同步，深历史沿用分批路径；预取线程不访问仓库写入、DuckDB 或指标计算，主线程按原验收依赖等待并提交。取消时停止未开始的预取，等待在途请求退出再释放任务槽。环境前的缓存刷新和任务边界最终刷新保留，自动成功路径不在复盘发布前重复全量加载股票指标。供应商限频继续生效，TickFlow 首批也等待进程内预约槽；预算不跨进程共享。

数据源选择来自 [preferences.py](../backend/app/services/preferences.py)。`TickFlowProvider` 定义在 `data_providers/tickflow_provider.py`，但当前日线、除权、分钟和实时主链仍由 `kline_sync.py`、`quote_service.py` 等服务调用 `tickflow/client.py` 的 SDK 客户端；不能把适配类当作这些流程的统一入口。YAML 源和 `plugin.yaml` 插件由 [custom/loader.py](../backend/app/data_providers/custom/loader.py) 发现并供自定义源分支调用。字段、时间和资产类型在取数边界归一化后落入共享存储。能力矩阵由 [CAPABILITY_REGISTRY](../backend/app/data_providers/capabilities.py) 与各源声明构建，前端通过 `usable` 判断当前能力。

历史完整性检查与修复仍由 [data_integrity.py](../backend/app/services/data_integrity.py) 和显式同步／修复任务负责，手动盘后管道使用已有检查流程；查询和实时开关不再通过自动修复门禁触发补数。该历史检查模块的日历获取逻辑与调度使用的持久化本地日历是不同路径，涉及其口径变化时仍须核对 `test_data_integrity.py`。

[DataStore](../backend/app/tickflow/repository.py) 创建目录并维护 DuckDB `:memory:` 视图，行情主要按日期分区存成 Parquet。股票、ETF 和指数使用各自目录，分钟线也按资产区分。DuckDB 是本地文件的查询层，当前没有独立数据库服务。

enriched 在磁盘上保存基础行情窄表，字段以 [ENRICHED_STORAGE_COLS](../backend/app/indicators/pipeline.py) 和 [存储 schema](../backend/app/parquet.py) 为准。完整指标由 `KlineRepository` 读取历史窗口并通过 `compute_enriched_history_window` 等函数重建；最新日、历史窗口和实时递推状态在内存中复用。因此，磁盘字段清单和 API 可返回的完整指标列并不相同。

[enriched_generation.py](../backend/app/enriched_generation.py) 协调 enriched 发布、读写版本和矩阵缓存所依赖的数据 generation。修改写入路径时，应沿现有发布机制检查视图、仓库快照和研究缓存，不能把写完一个文件等同于所有读者已刷新。

发布持有跨进程文件锁直到提交或异常收尾，不能依据心跳超时抢占仍在计算的写入者。替换分区前先记录写入状态；异常退出释放执行归属，已部分修改的数据继续阻止读取，交由后续完整重建恢复。collector 启动只释放能够确认尚未写入的遗留发布。全量重建的日期覆盖保护只检查原始日线仍存在的日期；日线已不存在的旧指标分区保留并记录告警，不再阻止其余数据重建。

历史日 K 自检由管理员显式启动，collector 共用数据任务槽执行，报告 GET 只读小文件。`daily_health.py` 持久区分原始数据异常、基础指标待重算和共享统计待重算；扫描缩小范围不会消除旧异常。`repair_daily.py` 先暂存校验全部目标，再备份并按标的／日期替换原始行，使用完整历史重算受影响指标并更新已有市场统计。精准修补发布有独立用途标记，只允许续修自己的中断写入；其他未完成发布沿既有完整恢复约定。共享数据修订会失效各用户派生缓存，既有回测和晚报归档不重写；操作和恢复约定见[盘后约定](postmarket-pipeline.md#历史日-k-自检与精准修补)。

ETF 显式同步遇到未完成发布时，先使用本地 ETF 日线与因子按每批 100 个标的重建，在全部日期写入成功后统一提交。批次间复用原进度／取消回调；失败仍保留未完成状态，下一次同步重新恢复。恢复成功即刷新视图并失效 ETF 指标缓存，不依赖后续网络取数成功；无本地源数据时明确失败，GET 和普通实时写入不启动完整恢复。

量比的全量重算与实时递推共用 [volume_ratio.py](../backend/app/indicators/volume_ratio.py)，使用各行同日北京时间 `quote_ts` 折算累计成交量，午休不累加交易分钟。正式日线无快照时间时按全天成交量计算；实时调用缺少时间时才使用显式传入的已交易分钟数。历史快照重算不依赖执行时钟。日线策略矩阵在内存、Parquet 直读、磁盘缓存和实时更新中保留独立时间因子，使 `vol_ratio_5d` 过滤不依赖是否开启该字段评分；原始成交量及其他研究因子定义保持不变。302 与 300／301 使用相同创业板分类和限价规则，689 纳入科创板；回测矩阵版本失效后重新构建相应限价与锁板标记。

## 集合竞价与工作台导航

交易日北京时间 09:25:20，collector 调度 [auction_board.py](../backend/app/services/auction_board.py) 按实时能力路由读取全市场股票快照。交易日历、采集完成时刻和供应商逐行时间戳共同决定哪些记录可以进入当天的竞价归档。成交量用手，成交额用元，竞价涨幅用小数。竞价量比使用此前五个有效交易日的成交量均值。缺少五日样本的股票仍可查看竞价价量。

共享归档位于 `auction_snapshots/date=YYYY-MM-DD/data.parquet`。web 按日读取，并联查同日原始日线、上一交易日晚报和当前账号的自选分组。状态、手动采集与定时开关由 collector 应答。采集成功发布 `auction_snapshot`；盘后正式日线更新时，页面重新读取承接表现。独立盘前任务和盘后风向标分别调度，盘后依赖顺序见[盘后约定](postmarket-pipeline.md)。

侧栏与菜单设置共用 [navigation.ts](../frontend/src/lib/navigation.ts) 的内置页面、工作流分组与默认顺序。菜单显隐、组内次序和个股信息条指标保存为账号偏好，侧栏分组折叠状态按当前浏览器账号保存。

## ETF资金与占比参考

独立的「重点ETF资金看板」入口为 `/etf-flow`，调用 `api/etf_flow.py`、`services/etf_flow.py` 与 `services/etf_flow_sync.py`。日线和分钟复用路由与仓库，单位净值复用 `fund_nav`，份额及分类目录由 `data_providers/etf_public.py` 对接公开交易所数据。固定20只池与宽基分类池分别统计，日度支持2024起历史，分钟按实际取得范围统计；原始采集中间进度与最终展示快照分开原子保存，覆盖元数据按快照版本缓存。缺失保持空值并返回覆盖数；首次手动同步后加入普通分钟池，交易日晚20:00起独立补充。该页面底部另展示下述四ETF市值比例，两者数据集独立，详见[数据和缓存约定](etf-flow-board.md)。

ETF资金页面底部固定展示“国家队持仓占比参考”，随页面观察日期筛选并响应刷新操作；市场看板不再加载该模块。分子为 510300.SH、510330.SH、159919.SZ、510310.SH 的同日场内份额 × 单位净值之和，分母为沪深300流通市值；内部 `ratio` 为小数制，前端按百分比显示一条曲线。它是四只ETF的规模代理，包含所有持有人，并非国家队账户真实持仓；不纳入场外份额、联接基金或其他ETF。沪市份额适配器将万份转换为份，深市复用官方 Excel 入库的份额，分母将上交所月报亿元转换为元；不得替换为自由流通市值、累计净值或市价。

`services/etf_reference.py` 持有滚动一年窗口，只有分母公布且四只ETF份额、净值与中证指数交易日期完整对齐后才原子发布 `data/market_reference/csi300_etf.json`（含计算输入、分母和结果）。分母免费官方来源按月发布，因此末日允许落后于ETF最新日期，不前填或估算未发布分母。每日刷新最新已发布月份及单位净值，只补缺少的历史份额；失败不覆盖已验证快照。`last_check.json` 持久化每日盘后检查结果；每天北京时间16:00开始检查，执行槽忙时每整点补查至23:00。collector盘后启动可补查，盘前启动不自动取数；盘前手动检查或旧版早间检查不抵消当天盘后检查，盘后完成后重启不重复检查，显式手动请求可重试。自动调度还读取共享 JobStore 中本 ETF 任务的 `outcome=cancelled` 终态，将取消完成时间转为北京时间；当天手动取消后不自动重提，容量排队期间取消与进程重启同样有效，次日恢复，管理员显式强制重试保留。仅异常类型不能证明是手动取消，超时失败不命中此规则；不新增取消状态副本。collector 独立调度、执行槽和取消沿用现有任务边界，详见[独立任务约定](postmarket-pipeline.md#开关与独立任务)。

`GET /api/index/etf-reference?as_of=YYYY-MM-DD` 只读本地，历史日期只返回截止当日数据。成功更新发布 `etf_reference` 数据事件以失效前端查询；更新失败仍显示旧曲线与实际截至日。单位净值通过独立 `fund_nav_provider` 偏好路由，默认 Fuyao；不可用时任务失败并保留旧数据。

中证指数走势图端点会在非交易日查询起点补同日行情锚点，因此交易日期适配器向前多查一天，再严格裁回目标窗口，避免周末或节假日边界被当成交易日。仍须完整核验所有目标交易日，不忽略真实市值缺口。失败时 `last_check.json` 记录固定中文 `failure_stage`（不暴露供应商异常中的地址或凭据），并发布数据事件；首次无快照的看板显示采集失败和未完成环节。数据页“高级维护 → 更新持仓占比参考”调用既有强制重试接口，使用共享任务进度和互锁，任务终态刷新对应查询。

### 分母核对记录（2026-10-28）

同日（2026-09-30）上交所月报 `CPT_NGT` 为 504119.48 亿元；中证沪深300官方单张披露成分股总市值 529979 亿元、指数市值 247560 亿元、深市权重 38.6%。单张脚注注明指数指标使用个股“计算用股本”。中证官网 `index-feature/000300` 的 `calMkvSum` 在页面映射为“指数自由流通市值”，计算用股本包含分级靠档处理，不能将其与原始自由流通股本逐股求和混称。月报[指标说明](https://www.sse.com.cn/aboutus/publication/monthly/explain/)将流通市值定义为非限售股份按市价计值，故当前分母不是中证指数计算用股本市值，也不是成分股总市值。

统计范围仍有文字证据缺口：月报通用说明写“本所”，[沪深300表](https://www.sse.com.cn/aboutus/publication/monthly/index/)未单独列出全样本范围说明。数值上，深市计算市值约 95558.16 亿元，故沪市成分股总市值最多为 434420.84 亿元，低于该表的 504119.48 亿元，可排除“该字段仅含沪市成分股”的解释；这属于同日跨来源数值校验，不能当作官方逐股覆盖证明。当前保留已约定的月报历史口径；当取得表级官方范围声明或按当日完整300只样本逐股复算时，重新核验并关闭该缺口，不以字段名或数值接近宣称已经证明全样本。

核验时官方9月返回21行、10月返回0行；本地228个点的分子与分母均同日对齐，输入和结果末日都是9月30日。每天检查不等于每天产生新点，10月不沿用9月末分母。原始官方单张与核验数据按运行数据约定保存在本地 `data/exports/csi300-denominator-audit-20261028/`，不随代码发布复制。

## 板块复盘

独立「板块复盘」页 `/sector-review` 经 `api/sector_review.py` 访问 web 本机的 `services/sector_review.py`，事件共振与调整逆势共享 `sector_review_rules.py`。`KlineRepository.sector_review_reader()` 提供窄列读取边界：正式原始日线校验 OHLC、成交字段和 `quote_ts`，股票收益使用与原始收盘一致的 enriched 前复权 close；不访问实时缓存、不预热指标、不迁移配置、不采集和归档。

成员按事前21个连续交易日收盘及20日成交额形成，之后固定；缺失不补零、不删成员重新归一。当前分类回看历史的限制常显，ETF 未配置单独降级。版本键包含目录、日期／窗口、分类、日历、股票／指数／ETF文件签名、已有发布标记和规则；同键单飞、有界缓存，读取中版本变化丢弃并重试。重叠概念的临时聚合按10个日期分批以限制内存，股票历史仍一次批量读取。成员分页携带摘要版本，修订后返回409。前端随日线、分类、日历及配置发布失效，不随实时报价高频重算；collector日历成功持久化后发布独立 `calendar` 数据更新通知。设计与验证边界见 [设计基线](sector-review-design.md) 和 [实现记录](sector-review-implementation.md)。

## 每日晚报与四段式复盘闭环

`/evening-report` 按交易日读取已发布的共享定稿（现行口径 `mainline-track-v5 / evening-v5`）：顶部展示双指数实时浪态（`index_elliott_wave.py` 实时 `causal` 识别上升推动后首段 `≤50%` 且站稳 `MA20` 的 `("横盘", "A", "良性回踩")`）、L2 心法网关决策（6 档路由、`pre_ok` 闸门、连续线性核按钮扣仓与 `<15%` 防碎仓截断后的 `position_cap`、反转波浪滞后豁免与开放轨道）及入围分支，正文依次展示主线三池（A 进攻、B 低吸、C 观察，合计最多 15 只，C 池符合条件的总龙另附精简关注标签）、双横向轨（W 创业板首板洗盘 `gem-washout-v2` 最多 3 只、S 趋势慢爬 `slow-climb-v2` 最多 5 只）与独立观察区 P 池（强势整理观察池 `consolidation-v2`，叠加近 10 日活跃概念/辨识度与非突破整理日缩量双过滤，仅做形态观察，不生成交易预案或托管监控）。筛选和排序只作用于这份名单。选股口径、存储、页面、回测与观察历史见[每日晚报规格](evening-report.md)。

盘后管道负责正式行情与共享指标的验收，晚报作为只读下游。步骤 7 对 `ext_gn_ths / ext_hy_ths` 显式绑定 `target_day` 并按“先 `timeseries/date={D}/part.parquet`、后顶层快照”原子双写（顶层失败从 `.bak` 回滚），为沙盒回放提供点时（PIT）概念归档；步骤 8 由 `sentiment_observations.py` 传入全历史驱动 120 日因果分位数情绪与六阶段定标，提取触板股微观特征（`limit_up_micro.py`）、预热入围候选财报并保存 D 的就绪记录及盘眼快照（含 `breadth.active_non_st` 与 `index_context.cyb_above_ma5`）；独立晚报任务在既有写入槽内核对交易日和股票指标代次，由 L1 客观盘眼（`market_eye.py`）→ L2 心法网关（`evening_report_mindset.py`）→ 分支四维 Top5 → 点时财报排雷（`evening_report_risk_screen.py`）与席位画像（`dragon_tiger_seats.py`）→ 五大生态位与 A/B/C 分池、横向 W-v2/S-v2 轨及 P-v2 池（`evening_report_consolidation.py`）一次计算，不读取上一份定稿状态；`evening_report_wave.py` 计算波次，`indicators/abnormal_rules.py` 共享逐日异动推演与次日剩余空间预测（`project_next_day_headroom`）。沙盒回测（`evening_report_sandbox.py` & `evening_report_backtest.py`）复用 `SectorReviewReader` 按点时优先级读取概念并披露 `concept_coverage` / 支持 `pit_only`，加载 `D+16` 窗口实现一字跌停/停牌止损顺延（未开板暂计浮亏入分母）、替代式 `25 bps` 破位滑点与三种正交 `dip_entry`（`intraday_dip_5m` / `tail_1430` / `support_touch`）。

报告按交易日原子发布，一日一份（发版当日若早些时候已落盘旧口径指针，`EveningReportStore.save()` 允许直接原子切至 `v5`；`evening_report_tracking.py` 升版迁移保留符号链接防护并清理 `-wal/-shm` 后 `os.replace` 重建库）。定稿后为管理员刷新 D+1 托管监控（`evening_report_monitor.py`：低吸提醒升级为与 `paper_auto` 共享的 `confirm_intraday_dip_5m_entry` 5m 右侧企稳）。盘中 `09:25` 盘前网关与 `14:30` 尾盘先手槽由 `evening_report_intraday.py` 独立落盘至 `intraday_slots/` 与 `market_eye/slot=<slot>/`（与 `reports/` 物理隔离）：`09:25` 改以当日竞价实时封跌停非 ST 家数定标 `limit_down`，并只读关联前日复盘归档派生 `recap_risk`，通过 `apply_0925_gate` 同步暂停熔断或负向个股托管买入规则（保留 `evening_stop_*` 止损提醒）；`14:30` 实时重算 `decision` 门控并调用共享 `select_gem_washout_1430` 与 `confirm_tail_1430_pullback_entry`。盘中 `09:30..14:29` 由 `QuoteService` 每分钟共享晚报盘中评估器（`paper_auto.evaluate_evening_intraday_for_user`）与 `14:30` `execute_evening_1430_for_all_accounts` 复用 `user_runtimes.background_active()` 隔离驱动全活跃用户 `evening_plan` 跟单（强制 `order_type="market"` 当轮立即 `paper.evaluate_intraday()` 撮合、支持逐账户 `respect_recap_warnings`、`fills.jsonl` 持久化 `evening_stop_price` 纯函数重放与除权碎股全平、封死跌停静默待机待翘板/次日开板即卖）。

晚报与盘后形成**四段式白盒复盘闭环（`recap-pipeline-v2`）**：`recap_pipeline.py` 在构建第 1 步切片前（以及步骤 13 盘后复盘发布后、步骤 15 `evening_tracking` 完成后）均幂等同步调用 `recap_scorecard.sync_scorecard()` 核销截至当日已到期的 `D+1 / D+3` 复盘裁决（纯本地正式日线与点时概念，零 LLM，已核销窗口不可变冻结），将近 3 日客观核销 `previous_scorecard` 回注切片；第 3 步切片前经 `recap_catalysts.prefetch_recap_announcements()` 以 20s 预算按 `[as_of−5d, as_of]` 因果窗口非阻塞预取巨潮官方公告（区分三态 `news_catalyst` 并预留 `ext_news_catalyst`）；4 步独立上下文会话强制校验必填枚举与 `sector_id / symbol` 白名单、经 `UpstreamStageContext` 透传 `branch_verdicts` 给第 4 步并按 `polarity` 确定性映射晚报影子徽章色调；`recap_scorecard` 按 `d3` 终局结论幂等重算记忆卡 `(card_id, revision)` 客观胜率并以**策略 A**（前端 `MemoryPlaybookDrawer` 徽章提示，不静默关停）辅助管理员治理。此外，`stock_analyzer.py` 扩窗 250 日经服务层注入箱体/缺口/业绩断层/波次/异动五大确定性结构与 `sell_capacity` 纯客观持仓（K 线明细截断 30 根），`concept_rotation_analyzer.py` 兼容概念与各级行业并按 `kline_daily_enriched` 容量占比与 `dragon_tiger` 机构净买入执行三档互斥归类。调度、跨午夜完成及失败边界见[盘后约定](postmarket-pipeline.md#每日晚报的就绪定稿与回看)。

## 实时行情与事件流

collector 的 [QuoteService](../backend/app/services/quote_service.py) 默认每 30 秒按路由与交易时段拉取标准行情，在允许写入的阶段更新当日日线和 enriched；`compute_enriched_today` 优先使用历史聚合状态递推。完成缓存更新后，服务评估统一监控规则、更新策略实时结果、驱动模拟盘撮合，并每分钟通过共享晚报盘中评估器（`paper_auto.evaluate_evening_intraday_for_user`）隔离驱动全活跃用户的 `evening_plan` 5m 右侧买单与跨日止损单（下单当轮立即补调 `paper.evaluate_intraday()` 撮合）。取数锁和监控评估锁分开管理。

选股缓存响应通过 [screener_quotes.py](../backend/app/services/screener_quotes.py) 在副本上合入同日行情展示字段；评分、入选信号和历史结果保持原计算口径。冷行情缓存不触发同步指标重算，展示投影不写回个人策略缓存。前端行情事件刷新当前日期明细，继续复用共享行情，不为列表各行单独采集。

[OrdinaryMinuteService](../backend/app/services/ordinary_minute.py) 每 30 秒按共享配置中的自选、启用监控标的、核心四指数，以及最新已发布 `v5` 晚报可交易池（`A/B/W/S-T0`）、`D−1` 非 ST 创业板首板（`300/301`）与各活跃用户带 `evening_stop_price` 的模拟盘持仓股构建采集池，分别写入股票、ETF、指数分钟分区；页面浏览不改变采集池。可选全市场 [MinuteRefreshService](../backend/app/services/minute_refresh.py) 与普通分时共用采集锁，生效时普通分时跳过其股票部分，避免重复采集。[DepthService](../backend/app/services/depth_service.py) 独立管理五档盘口和封单数据。核心展示指数定义集中在 [index_const.py](../backend/app/services/index_const.py)。

日线、普通／批量分钟及指数行情 GET 只读取本机数据；分钟接口继续接受 `live` 参数，但不再直接访问供应商。数据页的分钟维护使用后台任务，前端复用现有任务查询与取消机制、`useCollectorJob` 显示进度和错误。单日分时空态另提供所有登录用户可用的“采集该日分钟数据”按钮，显式调用 `POST /api/kline/minute/fetch`，只补所选标的和日期；页面打开与普通刷新仍只读本地。请求复用 collector 的 `JobStore`，相同标的、资产和日期的在途请求共享任务；取得分钟采集锁后再次检查本地数据，已有结果直接复用，避免任务完成后的迟到请求重复取数。其他数据任务占用执行槽时返回忙碌提示。`GET /api/kline/minute/fetch/{job_id}` 仅提供本类任务的进度，不开放管理员任务列表或取消接口。成功后沿分钟分区、仓库刷新、共享发布及前端分钟查询失效链路更新图表，空结果和失败允许重试。

[trading_day.py](../backend/app/services/trading_day.py) 的 `sync_calendar` 由 collector 启动与定时器调用，将 fuyao 日历保存到 `calendar/trading_days.json`。`is_trading_day` 只读文件，未覆盖日期返回未知；调度和轮询要求日历明确为交易日，不再请求行情时间戳或猜测工作日。常规连续竞价为北京时间 09:30–11:30、13:00–15:00，午休／休市暂停；实时行情保留 15:00–15:30 的收盘快照确认，确认成功即停止，15:30 起实时轮询停止，正式盘后同步由独立的 16:00 管道执行。启动时读取持久化自动采集开关，关闭服务不清除该偏好，非交易时段启动也可等待下一交易时段自动恢复。盘前股票基础资料仍在 09:10 自动同步，collector 晚启动时在日历维护后检查并补跑当天未完成的更新；以非空维表的北京日期 `as_of` 去重，休市、日期未知或未到配置时点时跳过；盘口启动只恢复本地快照，盘后管道按能力更新，数据页保留手动补采。日历与能力诊断仍属于基础维护，不等同于同步业务数据。

收盘确认逐标的同时比较收盘边界与当天原始分区已存 `quote_ts`，股票、ETF 和指数只合并已确认且不早于本地快照的记录；未确认标的保留原分区和缓存。批量分钟在每次分区写入完成后记录实际写入，任务随后取消或失败仍刷新并发布已保存结果。

[dragon_tiger.py](../backend/app/services/dragon_tiger.py) 和 [auction_benchmark.py](../backend/app/services/auction_benchmark.py) 的取数由 collector 后台执行，当日及历史结果保存到本机；对应 GET 与 AI 上下文只读保存结果。专有榜单仍使用 fuyao 方法，不混入标准能力路由，未配置或无本地结果时返回原空态。

普通分钟的 `ordinary_minute_enabled` 为独立持久化开关，默认开启；关闭后常驻线程等待，不开始下一轮或下一资产的自动请求，已开始的请求完成落盘。它不跟随实时行情总开关，不阻止显式分钟任务。维表和榜单当前没有各自的启停偏好，ETF 主要按全量同步范围执行。全量流程保留日 K／除权之后重算指标的依赖。

[shared_runtime.py](../backend/app/services/shared_runtime.py) 的 `publish_quotes` 原子保存 `runtime/quotes.zip`，包含后台已计算的行情表、指数、状态与必要盘口信息；`publish_data_update` 保存更新标记并发出 `data_updated`。web 的 `bridge_events` 先安装快照或刷新本地视图／缓存，再广播给页面。重连的 `hello` 会补读共享结果并发送全数据集失效，浏览器不必因网页重启重新发起采集。

缓存重建和扩展数据维护先刷新 collector 仓库，再发布共享结果；仓库的生命周期回调在发布前预热 ETF／指数本地指标。扩展表和分钟更新同时清除维度分时缓存；环境与主线重算分别通知对应数据集，前端按查询键失效已有页面结果。

[review_publication.py](../backend/app/services/review_publication.py) 在盘后管道成功后保存 `market_recap/date=YYYY-MM-DD.json`。`GET /api/market-recap/publication?date=...` 默认北京时间当日，返回 `as_of`、`published`、`published_at`、`overview`；未发布时 overview 为 null，复盘页显示“该日市场摘要尚未发布”。市场快照发布独立于四步研判。复盘页按所选研判日期查询市场快照和龙虎榜。财务、个股 AI 流经 [analysis_archive.py](../backend/app/services/analysis_archive.py) 在 collector 归档，完成事件含 `archived: true` 与 `report_id`，前端刷新历史而不重复保存。


页面事件入口为 `/api/intraday/stream`，由 `api/intraday.py` 与 `QuoteService` 管理订阅。collector 经内部事件连接传入 web，`Layout` 的 `useQuoteStream` 处理行情、告警与 `data_updated`，按数据集失效查询并合并焦点日 K；重连后补读数据与任务状态。

## 策略与研究执行

[StrategyEngine](../backend/app/strategy/engine.py) 从内置及用户策略目录加载模块，统一基础过滤、策略过滤、评分和排序。它接收同文件定义的 `StrategyDataContext` 等数据上下文，支持表达式、矩阵、叠加与分钟策略模式。[market_data.py](../backend/app/strategy/market_data.py) 另提供策略可访问的指数和 ETF 日 K 只读函数。选股服务负责准备数据与历史窗口，参数持久化在 `strategy/config.py`，结果缓存由 `services/strategy_cache.py` 管理。

内置“业绩断层回踩”（`earnings_breakout_pullback`）使用既有历史过滤策略契约，经 `market_data.get_earnings_breakout_signals` 调用共享业绩断层服务。利润表版本与完整前序日线各批量读取一次，随后在内存中逐股复用主图算法；调用方同日行情覆盖存储行，`ScreenerService` 也在历史上下文中用当前快照替换同日旧行。引擎只输出所选交易日出现“缺口”或“中点”的股票，两者同时触发只列一次；默认没有额外基础过滤、评分或数量截断。计算仍为只读，显式运行前由共享按需服务准备候选利润表，结果沿用当次选股快照缓存，财务或行情更新后显式重跑读取新输入。该策略声明 `realtime_supported=false`，前端隐藏监控入口，监控保存接口拒绝、实时评估器跳过，避免在行情热路径扫描完整历史；日线回测候选使用相同历史过滤函数，不新增成交或卖出规则。

显式断层命令通过 `EarningsPriceSnapshot` 在本次 `StrategyDataContext` 中传递完整价格及回踩价格指标，财务候选准备和最终筛选共用；历史过滤调用以 `ContextVar` 作用域绑定并在退出时恢复，不建立跨用户或跨命令长驻缓存。复用校验数据目录、截止日、股票池和最终输入 OHLCV：新增股票补读，日期或目录变化重新读取，历史/实时覆盖变化重新计算受影响股票。利润表版本仍在准备结束后读取，保持新采集数据与公告生效口径。

独立“业绩断层跳空”（`earnings_breakout_gap`）通过 `market_data.get_earnings_gap_signals` 复用同一服务的批量加载与计算，只选所选交易日的 `earnings_gap`，对应主图“断”标记：当时可用的同源正式报表净利润为正且同比增长，并在该报表首次可用日后首个交易日形成最低价高于前一交易K线最高价的完整向上缺口。它不要求回踩或PSY、多空线、阳线等回踩附加条件，不把普通高开或非财报事件日的缺口当作业绩断层。两个策略拥有独立稳定ID、结果与配置，均仅手动日线筛选；缺少当时财务依据不补信号，后续修订不重激活或抹掉既定事件，K线指标继续保留。

跳空策略卡片沿用普通选股的缓存读取与缺失计算入口，重复点击或刷新页面后查看已缓存结果不会启动候选核验。管理员在最新交易日点击独立「核验／重新核验」按钮时，显式提交 `POST /api/screener/earnings-gap/verify`：`services/earnings_gap_review.py` 先只读价格扫描完整向上缺口，再通过 `financial_sync.sync_candidate_income` 仅更新候选股扶摇利润表，最后复用上述财报事件时间与利润条件核验。任务沿用 JobStore、统一财务写入槽、限频、冷却与取消，不暂停行情；执行与每次写入前重新核实会话和管理员身份。部分更新不改全市场股票池、同步断点或上次全市场成功时间。GET 与轮询只读；普通策略、回测和研究任务在 collector 准备依赖后计算，此管理员候选命令仍仅适用于最新交易日。

候选核验快照保存在个人策略结果缓存的 `verification` 中，区分已确认、待核验和利润条件未通过。只有已确认股票进入 `rows`、当日曾命中及策略聚合；前端仅展示确认结果与任务状态，未确认候选及其计数保留在后台，不作为选股结果展示。普通同日重算保留最近显式核验快照，跨日清除。休市期间的可用日期映射到之后首个交易日，日期级数据无法证明具体夜间披露时刻；仍沿用供应商更新日与本地观察日规则，已建基线后在跳空当日才观察到的新版本不能倒填为当天确认，即使本次查询成功也可能持续待核验。后续修订不抹除既定事件。

晚报回测工作台使用双指数波浪及晚报专用统计接口，详见[回测口径](evening-report.md#晚报回测工作台)。选股评分与信号创建共用 `GET /api/screener/scoring-columns`，财报可用时间由 [factors/fundamentals.py](../backend/app/factors/fundamentals.py) 对齐。

## 多用户计算与缓存

策略页只在用户点击策略或组合标签时提交 `POST /api/screener/tasks/{strategy_id}`。`services/screener_tasks.py` 按当前用户、资产、周期和策略 ID 复用在途任务，组合内部子策略共享本次上下文，不创建额外页面任务。入队后立即 HTTP 202 返回状态；缓存命中或尚不允许更新时返回 HTTP 200。进入页面、切换日期、保存参数、修改策略池和数据更新事件均不提交计算。

北京时间 16:00 前只展示历史结果；之后手动点击，读取不晚于所选日期的最近正式盘后发布。`review_publication.py` 在原市场复盘发布中附加正式日线与指标文件引用，读取时核对引用和发布完整性，不以实时 generation 变化触发重算。升级前没有引用的发布只在点击时验证本地正式分区，不回写旧发布。参数、权重、子策略配置／定义、正式输入版本发生变化后才重算；分钟策略另核对目标日分钟分区，禁止错用其他日期。没有可用正式发布时保留上次结果，不启动数据采集。盘后管道仍只准备共享行情与复盘，不自动计算个人策略。

`services/screener_snapshots.py` 在个人 `user_data/screener_snapshots.json` 按资产、周期、日期和策略保存手动快照，与实时监控结果隔离。旧 `strategy_cache.json` 可作为展示回退；第一次写入或配置清缓存前保留旧结果。失效标记不删除历史，查看历史也不挤掉当天结果。参数保存由完整输入版本比较，重载相同定义不会强制重算。任务固定提交时的定义与子策略参数，发布前重新检查配置和数据版本，取消或输入变化后的迟到结果不覆盖旧快照。显式业绩候选核验也更新对应个人快照，核验明细仍仅按需读取。

前端 `useScreenerRunStatus` 通过一次 `GET /api/screener/tasks` 批量读取全部标签状态和轻量摘要，有在途任务时每 2 秒查询；刷新或重新进入页面直接从 collector 恢复，避免每张卡片独立轮询。每个标签独立显示 loading 并保留原计数；当前策略可独立取消。查询断网或提交响应丢失只恢复查询，不自动重提。所有接口和结果校验用户归属，股票、ETF 和日期查询键隔离。

自定义筛选、分钟选股与手动单策略任务共用 `strategy_run_queue.py` 的单工作线程、公平有界队列和 `HeavyJobLimiter` 单槽独占限流器。资源等待最多 300 秒，与提交 HTTP 超时独立；`DELETE /api/screener/run-status/{run_id}` 取消排队任务立即释放名额，执行中在安全检查点退出后释放。终态摘要最多保留 30 分钟、全进程最多 256 份，不保留 Future 或异常调用栈。

`services/task_scheduler.py` 为选股队列提供有界调度（默认最多 32 个未结束任务、每用户最多 4 个，按用户轮转、等待任务不创建独立线程，取消未执行任务立即释放名额；超限返回 429 与重试提示）。该限制在 collector 进程内生效，沿用单 collector 部署约定。

`services/snapshot_cache.py` 合并同键冷缓存构建，计算在锁外执行，异常不缓存，刷新期间完成的旧构建不能重新发布。市场总览按数据目录／日期缓存 5 秒、最多 16 项；选股历史按目录／资产／日期／窗口／generation 缓存 120 秒、最多 10 项。个人策略 JSON 使用按文件锁和文件版本 memo；摘要轮询复用已解析摘要，不重复解析完整股票列表，文件原子替换后自动失效，返回对象与共享快照隔离。memo 上限 32 份且源文件总大小不超过 32 MiB（不等同于 Python 对象内存上限）。

财务当前表和版本表按路径、inode、纳秒 mtime、大小复用只读快照（60 秒、最多 10 项）；按需批次一次判断整池已有数据，已当日检查且无待补期的股票直接复用。缺失数据保留同股同表单飞、供应商限频、写前互斥重读合并及版本追加，不改变财报时间口径。原子写入使下次读取命中新版本，损坏文件仍报错。

实时监控仅为有有效监控规则或模拟盘账户的用户建立后台运行时，离线用户的已配置任务继续运行；仅登录浏览的空闲账号不触发引擎初始化。运行时初始化按用户加锁，同轮公共 enriched 快照和原始价映射只准备一次，用户规则、信号与订单仍分别求值。启动挖掘恢复直接处理持久任务记录，不预先为全部账号创建策略引擎。

## 重要状态归属

下列路径相对于实际 `DATA_DIR`；开发默认目录为项目根 `data/`。

| 状态或数据 | 持久化及内存所有者 |
| --- | --- |
| 日线、分钟、除权、维表、财务 | 对应 Parquet 目录；`DataStore` 视图及 `KlineRepository` 的最新日、历史窗口和实时聚合缓存 |
| 专有榜单与调度日历 | `dragon_tiger/date=YYYY-MM-DD.json`、`auction_benchmark/date=YYYY-MM-DD.json` 保存当日及历史榜单；`calendar/trading_days.json` 保存调度日历，collector 更新、各查询只读 |
| 跨服务行情与复盘 | `runtime/quotes.zip` 保存行情快照；`runtime/data_update.json` 保存更新标记；`market_recap/date=YYYY-MM-DD.json` 保存已发布复盘 |
| 采集任务 | `job_store/<id>.json` 保存创建／运行／终态，运行中进度由 collector 内存持有；`tasks` 独立记录主阶段及预取子任务的进度、状态与耗时，`stage_timings` 记录阶段累计耗时，`outcome` 区分成功／失败／手动取消；web 查询与取消转发到 collector |
| 策略源码、参数与结果 | `users/<user_id>/strategies/{custom,ai,composite}` 保存个人策略；维护者可信模板位于 `strategies/templates`；`strategy/config.py` 管个人参数；`users/<user_id>/user_data/strategy_cache.json` 管个人结果，监控引擎还保存盘中结果 |
| 自选、规则、告警与偏好 | 对应服务管理用户文件；告警在 `users/<user_id>/user_data/alerts.jsonl`，运行中规则与冷却状态由监控引擎管理 |
| 自定义因子 | `users/<user_id>/user_data/custom_factors/`；`factors/store.py` 持久化，`factors/registry.py` 管运行时注册 |
| 扩展数据 | `ext_data/<config_id>/` 下配置与 Parquet（`ext_gn_ths / ext_hy_ths` 另按交易日原子双写 `timeseries/date=YYYY-MM-DD/part.parquet` 点时分区）；`ExtConfigStore`、扩展因子和仓库各有派生缓存 |
| 四步复盘、公告催化与核销台账 | `recap_memories.json` 保存全局记忆卡；`recap_pipeline/{YYYY-MM-DD}.json` 保存 `recap-pipeline-v2` 归档；`recap_scorecard/scorecard.json` 保存不可变冻结的 `D+1/D+3` 核销与记忆卡胜率；`announcements/recap_history/{YYYY-MM-DD}/` 保存历史日巨潮公告因果快照 |
| 模拟盘 | `users/<user_id>/paper/accounts/<account_id>/`；`fills.jsonl` 是成交事实源（晚报自动买单持久化可选字段 `evening_stop_price`），持仓、除权折算与止损价由 `replay_positions` 纯函数台账重放推导 |
| 账号与会话 | `auth/auth.sqlite3` 保存用户、有效会话与登录事件；`services/auth.py` 管认证权威 |
| 浏览器查询与界面状态 | `main.tsx` 的 TanStack Query；`queryPersist.ts` 只持久化白名单慢变查询，四步复盘长任务另由 `recapPipelineStore.ts` 管理 |

这些缓存没有一个统一失效开关。一个写操作可能需要同步仓库、enriched generation、策略结果、扩展因子和前端查询；具体范围应沿真实调用链确认。

财务全市场同步在 `financial_sync._get_symbols` 核对请求股票池。实现可选 `get_financial_universe` 的 provider 提供当前 canonical 代码范围；Fuyao 使用全市场快照清单，因此不会请求其清单外的历史代码，也会纳入基础维表尚未收录的代码。服务将核对时间、源名称、数量与双向差异保存到 `financials/universe.json`，不修改基础维表或删除历史报表。未实现该方法的源沿用本地维表；清单异常或为空时停止同步，后续报表请求仍保留原有失败、限流和取消语义。清单存在不代表每股每期都有报表，实际覆盖以落库结果为准。

`financial_sync.FINANCIAL_SYNC_TABLES` 只限制保留的内部批次兼容路径，其范围为利润表。当前页面和计算任务经 `financial_demand` 按需获取各自所需表；支持范围由数据源能力决定。评分缺少输入时不可计算，不静默重分权重。

财务同步通过 `services/financial_versions.py` 先原子保存完整版本至 `financials/versions/{table}/part.parquet`，再保存每期最新完整浏览记录并发布原有 `financials` 更新通知。首次获取的可信更新日期允许保守回填；开始观察后新增版本使用更新日与本地观察日的较晚者，重复内容不改变首次观察时间。报表每轮重查源可返回的历史窗口，股本沿用增量。旧浏览表保留，但不推测来源或历史版本时间；升级后重新同步建立版本基线。`factors/fundamentals.py` 只读版本库，按同源输入重建指标时间线，再以最新可用报告期门控面板与策略矩阵；日期当日不可用，缺失不参与评分入选或产生分数离场，独立卖出与风控保持。扶摇无日期指标仅从观察后使用，估值反推 BPS 不作为财报 BPS。版本明细不进入现有浏览表 DuckDB glob，财务因子在策略数据准备阶段按需附加。字段及剩余覆盖限制见 `docs/plugin-development.md` 的财务版本时间契约。

业绩断层作为可选主图指标，由 `GET /api/kline/earnings-breakout` 组合本地版本库、交易日历和前复权日线。`services/earnings_breakout.py` 每个正式报告期只在首次可用日之后的首个市场交易日尝试一次，净利润及上年同期比较值均来自当天已可用的同源完整版本；旧期晚到不会顶替新期，修订不重新激活旧报告，也不改变旧事件的财务依据。`indicators/earnings_breakout.py` 以该事件为锚点计算缺口和 9/42 回踩，缺口跌破只影响之后信号。当前不另存事件副本，回放直接利用追加版本库；没有原版本、比较期或日历覆盖则留空，不以最新浏览数据回填。财报事件与晚报共用本地标准交易日历，持续保留已确认的交易日。图表启用后才查询，盘中每 30 秒读取本地数据；日线及 `financials` 更新使对应查询失效。

未回补价格缺口为日 K 图默认展示的独立图层，无开关。`GET /api/kline/gaps` 经 `services/price_gaps.py` 只读截止日前的全部已存日线（股票、ETF、指数按仓库资产路由）并合并同日实时尾部；`indicators/price_gaps.py` 按相邻交易 K 线的最高／最低价确定向上和向下缺口，利用截止日内后续价格极值收窄剩余区间，触及远端边界后移除。此结果是截止日的展示状态，不是逐日策略信号。前端随日 K 图读取，当前日每 30 秒刷新，日线落盘使 `kline-gaps` 查询失效；历史截止日之后的数据不参与回补判断。价格带从形成日或窗口左侧延伸到右侧，完全回补不删除既有业绩断层／回踩历史标记。显示覆盖范围由接口的 `history_start` 与 `as_of` 明示，不虚构未保存的旧缺口。

日／周／月箱体展示由个股共享 K 线和指数页通过 `useBoxOscillation`、`BoxOscillationControls` 复用 `GET /api/kline/boxes`。`services/box_oscillation.py` 按资产路由只读全部已存前复权 OHLCV，利用交易日内 `quote_ts` 与北京时间定版窗口检查完成状态；周／月聚合后重算均线等图表指标，只把已完成周期交给 `indicators/box_oscillation.py`。纯算法按右侧窗口确认拐点、独立访问及交替往返成立，固定边界后分别推进各箱体的突破／回箱事件，保持嵌套结构独立。突破后保留已结束结构并单独记录历史回访，同范围新框须有结束后的新触点。显示区间仅裁剪K线及候选，不丢弃已确认历史；结构身份与活跃性独立：`box_activity.py` 从已确认触点因果派生完整往返、新鲜度、活跃／证据减弱／历史参考及可填充区段，不新增持久化。日／周／月证据年龄窗口分别为20／60、12／26、8／18根；默认主图只从活跃且收盘在箱内的结构中选一框，日线仍要求至少15根结构长度。填充不跨沉寂或越界待确认区间；历史参考主动开启，以日期对齐点线展示，只有实际展示的边界参与缩放。显示区间裁剪不改变历史确认日；异常价格与未完成历史快照隔断识别，停牌不补点。识别用独立ATR上限约束触碰容差、离开距离和突破缓冲，确认前复核并冻结实际阈值。`EChartsCandlestick` 在独立图层区分结构跨度与实际活跃区段，日线专属标记在周／月关闭；选中聚合 K 线时按其最后有效交易日读取分时和实际日线前收。第一版不另存识别结果或后端缓存；前端键包含标的、周期和起止日，日线、日历更新失效，参数与限制见 [箱体震荡设计](box-oscillation-design.md)。

## 账号与个人数据边界

web 与 collector 均通过 `auth_access.py` 验证 SQLite 会话，建立不可变 `UserContext`；账号库保存用户、会话及登录事件，角色仅保留 `admin`（唯一）与 `guest`。非共享账号只允许一个 7 天会话，新登录撤销旧会话；共享账号（`is_shared=true`，仅限 `guest`）以会话散列 `digest` 为主键允许多人同时在线，登录时顺带清理过期会话，不可自行改密（403），管理员重置密码不强制改密且撤销全部会话，关闭共享撤销全部会话。停用、重置密码及非共享改密会撤销该账号会话；旧库升级时自动将 `role='pro'` 迁为 `guest`、删除 `pro_expires_on` 列并迁移 `sessions` 表保留既有会话。策略参数 `PATCH /api/strategies/config` 在 `strategy/config.py` 中通过 `path_lock` 串行“读取—修改—写回”，避免共享账号并发修改互相覆盖。

监控中心、信号库和持仓提醒仅对 admin 开放：前端隐藏菜单及关联入口，直接 URL 由 `AdminOnly` 拦截；后端统一限制监控规则、自定义信号、告警记录和持仓提醒接口，AI 助手的持仓提醒查询也遵守相同角色约束；模拟盘的独立接口不变。

选股叠加条件继续通过 `GET /api/custom-signals/options` 读取共享字段元数据，此例外不开放个人信号定义或写入。

策略页读取 `GET /api/settings/minute-refresh/status` 判断分钟数据 freshness，所有已登录用户均可查询。Guest 只获得 `available`、`healthy`，服务未初始化时返回 `available=false`；采集源、运行参数、轮次和错误详情仅向管理员返回，采集配置写入仍限管理员。

概念／行业轮动的 AI 分析通过 `POST /api/rps/rotation-analyze` 向所有已登录用户开放（guest 和 admin）；前端共用 `RpsRotationDialog`，web 与 collector 使用相同权限规则。该例外不放宽其他 RPS 写入或管理员操作。

AI 点数和模型用量通过独立事务账本 `auth/ai_credits.sqlite3` 管理：`ai_credit_policy.py` 定义可调整规则，`ai_credits.py` 持久化月度任务、价格快照、模型 usage 和终态（读取旧规则时自动去除历史 `pro` 键）；`ai_credit_stream.py` 在 collector 的实际执行边界预留及结算点数，`ai_metering.py` 逐次记录调用用量并按已配置报价估算金额。当前默认只按点数限制使用，费用不拦截、不收紧生成参数；缺失 usage 或报价明确标记，不把预留当实际消耗。web 只转发，额度查询同样由 collector 回答；前端读取服务端入口价格与可用状态，不自行扣点。游客默认按北京时间自然月 60 点（运营需要不限量时由管理员将 `monthly_points.guest` 调至上限 1,000,000），助手 3 点、报告 5 点，管理员零点任务可统计手动生成的用量，原功能权限保留。管理员用户列表按当前页账号批量汇总月度点数、tokens 和金额估算。失败退点但保留已上报模型用量；collector 启动恢复中断任务，web 不恢复。规则更新带版本比较，已有任务继续使用启动快照。详见 [AI 点数与用量统计](ai-credits.md)。

`UserRuntimeRegistry` 在规则装载和角色变化时限制普通监控，非管理员不运行普通监控及持仓派生的价格／日期提醒；旧规则文件保留，停权规则的实时结果和触发状态不继续使用。普通分钟采集池也按相同权限过滤监控标的。模拟盘按各账户启用的策略自动规则建立内部策略事件来源，复用统一监控引擎求值，不依赖用户开启监控中心；内部事件只进入模拟盘自动下单，不写普通监控告警、不叠加选股实时结果，也不作为策略告警推送。模拟盘下单与成交仍沿用个人记录与通知链路，策略配置失效同时刷新公开监控和模拟盘内部状态。

账号彻底删除经 `api/users.py` → `services/user_deletion.py` 在 collector 执行。账号库先持久化 `deletion_pending` 并撤销会话；`user_scope` 为已配置账号库的个人操作持有跨进程共享文件锁，选股队列、挖掘任务及研究子进程在实际执行时重新进入该作用域。删除持有独占锁前先等待已有操作退出，防止删除后旧任务重建目录。等待超时或清理失败保留停用账号供重试，禁止恢复为可用账号；成功时才移除账号记录。删除范围是该用户目录、会话和登录事件、独立 AI 账本中的任务／调用／异常记录。个人偏好、策略结果与参数、信号、因子、自选分组、运行实例及选股状态按用户失效，`user_deleted` 内部事件通知 web 清理同一用户缓存。`auth/user-locks` 的空锁文件仅用于进程协调，不保存个人内容。

共享行情和系统配置仍在公共数据目录，个人文件位于 `data/users/<user_id>/`。`user_runtime.py` 按用户建立运行时，文件存储从 `user_context.py` / `private_storage.py` 解析归属，缺少归属时拒绝个人数据访问。管理员账号不具备读取其他用户个人数据的替代身份入口。首次启动迁移仅把旧个人文件复制给初始管理员，保留源文件、拒绝符号链接且不覆盖已有目标。

后台任务、助手确认、报告归档和个人事件继承用户归属；助手执行与流式归档会重新核验会话。晚报后的四步研判使用配置开关的管理员身份，执行前检查账号仍为有效管理员。外部通知只允许有效管理员，其他用户保留自己的站内记录与提示。策略引擎通过 `strategy/code_validator.py` 的 `validate_safety()` 执行 AST 安全校验。网页不能保存或执行用户 Python 策略，也不能启用本地 CLI；服务端受信任策略仍由维护者管理。

前端认证边界在业务页面挂载前验证会话，之后不定时轮询、不因页面聚焦或可见性变化额外检查，也不由本地到期计时器退出。业务请求返回 401 时统一锁定会话并显示登录界面；403 权限不足和普通网络错误不退出。EventSource 无法直接读取 HTTP 状态，仅在连接报错时按需核验会话，明确的会话失效事件则直接锁定；跨标签页的本地登录／退出通知仍即时同步。请求携带预期用户 ID 仅用于检测跨标签页 Cookie 变化，服务端身份始终来自有效会话。缓存和本地状态按账号分区，并在退出或身份切换时清理运行中订阅与任务引用。

## 前端与扩展边界

自选和策略列表共用的 `MiniIntraday` 在存在有效成交量时显示底部量柱，按图宽合并相邻分钟，缺失或无效成交量不生成柱。迷你日 K 的 `daily-batch` 仅对不足请求根数的标的增加两轮有界历史读取，分别向前扩展 120、480 个自然日；股票保持批量读取，ETF／指数走各自仓库，截止日期不变。只补读已保存数据，不触发供应商采集；更久或尚未保存的历史允许不足。

核心前端请求和类型集中在 [lib/api.ts](../frontend/src/lib/api.ts)，查询键与共享查询主要在 `queryKeys.ts`、`useSharedQueries.ts`。页面路由按需加载，`Layout` 负责跨页面状态与行情订阅。慢变查询可由 localStorage 恢复，但挂载后仍按查询策略刷新；快变行情不在持久化白名单。

个股分析的 `AnalysisKChart` 与普通日 K 详情共用 `lib/bullBearLine.ts` 绘制多空线，默认开启并提供独立技术指标开关，不加入关键价位或告警枚举。数值直接来自日 K 的 `bull_bear_line`（典型价格的 10 周期 EMA），前端只负责逐段红涨绿跌和平走红色展示，缺值不跨段连接，最新行缺值时不沿用旧值。

行业／概念页的 `SectorRotationCard` 经 `/api/sector-rotation` 读取本地最新日期的分钟聚合，普通分钟历史和盘中全量分钟落盘共用这份输入。`sector_rotation.py` 从当日全部已出现板块构建候选，最新桶缺行情时保留历史曲线、当前涨幅／排名／综合分置空；`coverage` 返回分类总数、当日已覆盖数、最新桶已覆盖数。前端据此展示覆盖不足与未更新状态，引导数据页补采，不将上一交易日混入当前日期；结果沿用既有 30 秒缓存和分钟更新查询失效。

首页由 [router.tsx](../frontend/src/router.tsx) 在认证边界通过后挂载 `Layout` 和 `Dashboard`。页面只读取后端配置。Key 由 [secrets_store.py](../backend/app/secrets_store.py) 读取本地凭据及环境后备值，路由由 [preferences.py](../backend/app/services/preferences.py) 读取。TickFlow / AI 密钥仅由后端配置，settings API 只暴露配置状态，拒绝网页替换或清除；能力路由和 AI 非密钥选项通过设置页修改。

采集、共享数据重算和缓存维护主要集中在 [Data.tsx](../frontend/src/pages/Data.tsx)：指数日 K、单标的分钟、概念／行业预设、历史环境与主线、实时采集开关与手动获取、五档盘口更新、共享缓存重建均复用现有接口。[Regime.tsx](../frontend/src/pages/Regime.tsx) 在历史查询成功但结果为空时，也提供管理员“环境分析”按钮，复用 `POST /api/regime/recompute` 根据全部本地历史生成环境、情绪周期与主线，完成后按既有数据集查询前缀失效缓存；加载失败时仅提供读取重试，普通用户提示联系管理员。管道任务通过 `active_id` 恢复；分钟维护与候选财务核验复用 `useCollectorJob`，单股财务获取使用独立的按需请求。盘后同步默认由 collector 在交易日 16:00 发起，数据页保留手动入口；盘前基础资料与交易日历维护保持原调度。数据维护与共享系统设置由后端校验 admin 权限；各账号仍可修改自己的个人偏好。

数据页按任务真实状态展示多个并行子任务、中文阶段、批次日志、耗时和最后更新时间；总百分比按阶段推进，不表示剩余时间。结束详情保留到用户关闭，也可从历史重开；同页已关闭 ID 不受陈旧 `active_id` 自动恢复影响。数据状态高频轮询依据实际运行状态和指标预热，查看终态详情不加快轮询，也不冻结任务列表更新。进度查询失败保留任务并提供重新获取入口。管理员侧边栏按真实终态区分成功、失败和手动取消，不把任务停止一律显示为成功。

历史数据卡的“检查并补齐历史”使用 [history_completion.py](../backend/app/services/history_completion.py) 检查固定区间的股票、核心指数和已启用 ETF，按标的和日期保留有效日线，以正式来源核对并暂存缺口，再交给精准修补服务备份和合并。任务复用指标生成、环境与主线计算及共享更新事件，终态区分实际补齐与仍待核实的覆盖。“自选日期补齐”继续走区间重拉。详见 [历史日 K 自检与精准修补](postmarket-pipeline.md#历史日-k-自检与精准修补)。

页面常用操作按“更新日常数据”“补齐历史”“同步分钟历史数据”组织。前两者固定包含股票、核心指数、除权因子、指标、分类、环境／情绪周期和主线，分钟历史独立更新；ETF 保留可选范围。重拉日期同步重算股票指标及环境，下游主线覆盖受影响日期，结果为空也移除旧主线。两个手动任务共用 `_submit_job` 与 `finalize_market_data`，完成或部分失败均刷新仓库、共享快照和对应查询。成功摘要区分分析日期、正式收盘和雷达历史覆盖，历史不够不伪装成可用；不替代自动盘后的当日完整性验收。单项同步与重算收纳到高级维护及数据卡片。财务维护仅显示本地覆盖并导航到个股财务页，不提供全市场更新或断点续采按钮；既有底层批次同步保留供内部兼容，不由页面或调度启动。板块分类动作 `POST /api/ext-data/presets/sync` 复用既有预设转换，概念与行业两路纯取数并发、顺序写入，共用 JobStore、写入槽、容量与取消机制；执行退出时对实际写入统一刷新并发布，部分失败或取消也保留已保存结果且任务终态如实报告。原单表接口保持可用。扩展 PullScheduler 使用独立定时路径。

内置分类取数通过 `plugins/fuyao/provider.py::get_classifications` 批量反查，每批最多100只，复用 Fuyao 凭据与请求预算。当前维表中的每只证券须有唯一响应分组；两表各自完整准备后，对 `ext_gn_ths / ext_hy_ths` 显式绑定 `target_day` 并按“先原子写入 `timeseries/date={day}/part.parquet`（保留 `.bak`）、再替换顶层快照”双写（顶层失败从 `.bak` 原子回滚，空分类清除旧关系），失败保留旧快照。启动只迁移旧出厂URL和创建缺失配置，不取数；通用拉取／预览识别这两个内置配方，自定义URL继续使用通用请求路径。新行业保留源名称，旧层级继续可读；主线在成员过滤前合并旧二级路径并按股票去重，完整代码与六位别名不重复计人数。已保存历史不因换源重写；晚报用关系语义版本隔离旧身份连续性，沙盒回放优先读点时 `timeseries` 分区并披露覆盖率。详见[分类接入契约](plugin-development.md#内置概念与行业分类)。

财务由 [financial_demand.py](../backend/app/services/financial_demand.py) 统一编排。仅管理员可调用 `POST /api/financials/fetch` 获取一股一表（guest 仅浏览本地已有数据，前端隐藏抓取按钮；分钟补采 `POST /api/kline/minute/fetch` 和公告刷新 `POST /api/stock-analysis/announcements/refresh` 同样仅限管理员，前端对 guest 隐藏入口并跳过公告自动刷新），默认按北京时间当天向前两年的报告期范围取数；传入本地 GET 返回的 `history_start` 作为 `before` 时，仅查询该边界之前的一年（含起日、不含 `before`）。各表独立向前补采，已有更长历史继续保留。`GET /api/financials/collection-options` 由 collector 返回当前源支持的表。单股请求在工作线程完成，页面显示等待、错误和成功后的本地刷新。同数据目录、数据源、股票、表、日期范围及部分成功模式共享在途结果，以 `financials/demand/{table}/{symbol}.json` 保存源、检查日期、历史查询边界和待补报告期；近两年同日复用，更早区间完整成功后复用，重启后保留边界。空历史年度返回零行并允许继续向前查询；网络、限流等取数错误不移动边界。供应商明确报告缺失季度时，页面可保存其余完整报告并返回 `complete=false`、`missing_periods`；缺期持久化后由本地 GET 展示，阻止对应范围误命中完整缓存，向前补采的游标保持至该年度补齐。计算入口仍要求完整结果。网络在锁外，提交在共享财务写锁内重新读取、保存完整版本、合并浏览表并原子替换，再保存边界、发布 `financials` 更新并失效存储统计及前端查询，不修改全市场断点或完成时间。Fuyao 三大报表使用日期范围接口，核心指标根据区间内已披露报告逐期获取，历史指标不使用当前估值反推 BPS；不支持股本。其他源可用可选 `financial_tables` 限制表范围。显式计算任务仍按原依赖窗口准备历史，不把页面近两年成功记录当作整段计算历史已齐全。

显式策略命令从有效参数、评分、叠加条件及组合子策略解析财务依赖，按股票池准备对应表，再按既有版本生效时间附加因子。断层策略先筛价格缺口，跳空只准备所选日期的候选，回踩先检查共同价格条件，再准备历史缺口候选。渐进批量执行将财务失败隔离到依赖策略。因子研究、公式试算与保存前试算按面板中的股票与注册表递归依赖准备输入；回测、优化、步进和挖掘在 `run_worker_task` 的父 collector 中准备，独立 worker 不取数。源未提供所需数据时明确报错；历史窗口与历史版本可得性受源限制，计算继续沿用点时门控，缺失不填零。财务 GET、普通刷新和实时行情／监控路径不触发采集。

手动采集先通过 `POST /api/data/sync-check` 查询 collector 本地证据，不请求供应商、不创建任务。`collection_status.py` 比较既有任务结果中保存的路由／范围、任务终态、本地非空结果及已收盘交易日；默认未启用的可选步骤不算失败，缺能力或失败步骤不算完成。旧任务未保存这些参数时不作重复判断，盘中行情和日历未知时不声称最新。财务／扩展表没有供应商版本证据，提示只描述已完成任务或已保存的本地结果；盘口提示明确快照可能来自盘中。前端统一确认框提供取消／重新拉取，检查失败明确显示错误，确认才调用原采集接口。此交互与执行层分开，后端定时任务无需弹窗或确认参数。

模块预检查包含全市场分钟与概念／行业组合：分钟仅在同源、同范围的收盘后任务成功且有本地结果时提示已执行；分类需两表都有今天保存的非空结果，缺一表时直接发起同步。提示不证明上游未修订或全部标的覆盖。全市场分钟任务提交时固定本次实际天数，沿用原 API 与请求标识，并在已有结果中附加范围证据。

业务页的刷新只重新读取本地结果，保留研究计算、AI 分析和业务操作；单日分时缺数时仅管理员可通过独立按钮显式补采。财务浏览、历史报告、基于本地财务的 AI 分析和本地分钟成交研究不依赖当前供应商采集能力；能力检查留在采集入口。回测与挖掘只提示共享环境数据缺口，不在业务页面补算。概念和行业页面只读取后台保存的预设结果。助手选股读取已有数据。个股财务查询和业绩断层核验仅对管理员在普通股票缺少对应报表时复用 collector 的单股单飞补拉，非管理员跳过抓取仅读本地数据。

定制模块通过独立注册表接线。前端当前开放 `layout.navigation.extra`、`stock-preview.footer`、`watchlist.toolbar`，类型以 [FrontendSlotContextMap](../frontend/src/extensions/types.ts) 为准；版本字段在扩展清单 `apiVersion` 上。前端在构建路由前完成校验并冻结注册表。后端提供路由、启动钩子和 [NotificationFormatter](../backend/app/extensions/contracts.py)，加载器隔离注册失败；应用构建时完成注册并冻结，核心服务初始化后再运行可选启动钩子，钩子不能追加注册。

AI 助手由 `frontend/src/custom/assistant/` 和 `backend/app/custom/assistant/` 接入，调用现有查询和动作能力，写动作经过确认流程。其后端请求会注入 `app.state` 中的核心服务，前端使用自己的流式客户端和会话 store；`AiConfigEntry.tsx` 通过 DOM 与 portal 锚定设置入口。添加自选成功的实时工具事件由常驻 `AssistantLauncher` 订阅，失效自选清单及各参数的 enriched 查询，使已打开的自选页立即更新；失败和历史足迹不触发刷新。

助手按领域在 `custom/assistant/catalog/` 注册工具和规则卡。默认游客可用 19 个、管理员可用全部 25 个。页面、证券和晚报日期随最新用户消息发送。每轮首次成功读取领域数据时附带规则卡，也可经 `get_domain_skill` 单独读取。管理员可在「设置 → AI → 助手工具权限」在游客／管理员两档间调整各工具的最低角色；持仓提醒固定仅管理员可用。添加自选默认向游客开放，仍须确认。配置经管理员专用 `GET/PUT /api/custom/assistant/tool-permissions` 原子保存至本环境的 `data/user_data/assistant_tool_permissions.json`，不随代码发布覆盖。每轮模型请求仅提供当前有权使用的工具 schema 与提示，确认前及实际执行前按最新会话和配置重验；读取旧配置时把历史 `pro` 角色映射为 `guest`、保留既有角色、新工具采用默认角色、退役工具忽略；配置损坏时普通账号工具停用，管理员保留修复入口。

扩展类型、注册入口与验证方式见 [扩展说明](secondary-development.md)。

## 外部系统与核对范围

预发部署由 GitHub CI 连接服务器 SSH 执行：`develop` 用于本地测试，`main` 检查成功后发布指定源码至 `releases/<SHA>/`，运行根目录独立保留数据与环境配置。HTTPS 模式由 Caddy 接管公网 80/443，通过专用网络反代 web；web 精确信任固定代理 IP，collector 仍仅在内部网络。证书与 ACME 账号使用稳定持久卷，Caddyfile 与代理镜像随 release 记录；应用、代理与可信证书验收成功后更新 `current`，失败恢复旧服务与代理配置。runner 再作公网 HTTPS 检查。发布链只传输代码，数据同步另行处理；服务恢复不代表运行数据回滚。入口与验证见 [仓库地图](REPO_MAP.md#关键调用链) 和[部署指南](deployment.md#docker-https-与-caddy)。

外部依赖包括行情供应商或用户 HTTP 源、模型 API 与通知通道。OCR 涉及 Tesseract 等机器能力，详情在对应模块与配置文档。

本文用于定位职责与数据流，不代表真实行情源、模型服务、通知投递或全部平台均已验证。修改入口、职责、数据流或缓存归属时同步相关段落。
