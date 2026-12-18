# AI 密钥门控与月度用量统计

## 规则与账期

点数限额已永久下线：管理员使用后端配置的 AI 密钥，非管理员账号（`guest`）在设置页自配个人 DeepSeek API Key 后即可无点数限制使用 AI 助手与各项流式分析；查看历史报告和已有结果不依赖 AI 密钥。

账期统一使用北京时间自然月，用于按账号汇总当月调用次数、tokens 与估算金额。跨月结束的任务仍统计在任务启动时的月份。管理员接口、助手工具和动作确认限制继续适用；未绑定用户任务的内部管理员定时任务暂不计入用户用量。

## 责任边界

| 模块 | 职责 |
| --- | --- |
| `services/ai_credit_policy.py` | 入口清单与 DeepSeek Flash 估算报价常量及金额格式化 |
| `services/ai_credits.py` | SQLite 任务台账、请求 ID 幂等去重、用量记录、批量用户月度统计与启动中断恢复 |
| `services/ai_metering.py` | 每次模型请求的 usage 采集、官方报价匹配、首包前重试与截断完整性校验；不干预模型生成参数 |
| `services/ai_prompt_data.py` | 个股与财务分析的无损表格编码，减少重复字段名；数据来源、单位与取数范围由原分析器保持 |
| `services/ai_credit_stream.py` | HTTP 响应前校验密钥并创建任务，绑定调用上下文，提供 NDJSON 心跳、空结果检查、异常映射与响应取消兜底 |
| `api/ai_credits.py`、`api/users.py` | 当前账号 AI 密钥门控状态与管理员用户列表的当月用量视图 |
| `frontend/src/lib/aiGeneration.ts`、`useAiCredits.ts`、`components/AiCreditHint.tsx` | 生成前检查可用性、附带请求幂等标识、按账号共享状态查询与“去配置”引导 |

```text
web 验证会话 → collector 验证会话与密钥配置 → 创建任务（请求 ID 幂等）
  → 绑定任务 → 装配数据 → 逐次请求模型并采集 usage
  → 完整报告归档/助手结束 → 结算任务终态
  → 管理员在用户管理页按账号查看当月用量汇总
```

只有 collector 实际执行生成并记录台账，web 仅转发；`GET /api/ai/credits` 也由 collector 回答。未绑定任务的非管理员模型请求会被底层拒绝，新增入口必须显式接入任务包装。

用户管理直接读取共享台账，仅对当前页账号批量聚合，不需要借用目标用户会话或遍历其个人文件。

## 用量与金额口径

用户管理的“本月 AI 用量”展示当月模型调用次数、已上报的输入／输出／合计 tokens 和估算金额。失败、取消和重试只要已产生模型调用，就保留其已上报用量。

目前可估价的目标是官方 DeepSeek Flash 文本接口（`https://api.deepseek.com`）；输入未命中、缓存命中和输出分别按 2、0.04 和 8 元／百万 tokens 估算（向上取整至微元）。输入／输出 tokens 来自模型实际返回的 usage，输出已包含的思考 tokens 不重复相加。该金额仅作估算参考，不是供应商账单对账结果；官方报价见 [DeepSeek 官方报价说明](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)。

- 没有有效 usage：标记未上报，不填零 tokens。
- 已上报 tokens 但非已配置报价的端点或模型：记录 tokens，金额留空并标明未纳入金额；不阻止模型使用。
- 流式 usage 可能位于空 `choices` 的尾帧，必须继续读取；多帧累计 usage 取最终值，不重复累加。
- 兼容历史台账 `data/auth/ai_credits.sqlite3`：旧记录标记 `legacy`，不将历史预留费用混入实际金额，保留原历史 tokens 统计。
- 任务内关闭 SDK 隐式重试，在适配层保留首包前最多两次网络／限流／服务端异常重试，每次分别记录；已输出文本的流不自动重放。兼容接口不支持 `include_usage` 时移除该参数重试，统计缺失不阻止完整回答。

## 接口与结算

- `GET /api/ai/credits`：返回当前账号的 `period`、`role`、`unlimited`、`using_personal_key`、`requires_personal_key`、`key_configured` 及各入口的 `available / reason`。
- `GET /api/users`：仅管理员，用户列表附 `ai_usage` 当月汇总（`period`、`total_calls`、`prompt_tokens`、`completion_tokens`、`total_tokens`、`estimated_cost_cny`、`unreported_calls`、`unpriced_calls`）。
- 同一用户、同一 `X-AI-Request-ID` 仅允许执行一次，重复提交返回 409；旧客户端未提供时服务端自动分配。
- `error` 后即使还有 `done` 也结算为失败；无有效正文或工具结果的 `done` 补发 `AI_EMPTY_RESULT` 错误；启动恢复将上次中断遗留的 `pending` 任务标记为 `failed`。
