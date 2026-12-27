# 策略指南

选股、回测与监控共用策略引擎和评分口径。页面只运行已加载的受信任策略，以及声明式信号和叠加策略。

## 内置策略

内置策略位于 `backend/app/strategy/builtin/`，每个文件定义元信息、参数与计算入口。趋势、形态、量价、涨停、反转和波动等策略在选股页按资产类型展示；实际清单以页面和引擎注册结果为准。

## 声明式信号与叠加策略

- 自定义信号由字段、运算符和值组成，支持手动组合多个条件；保存后进入统一信号计算通道。
- 叠加策略引用现有策略和信号，沿用参数、基础过滤与评分契约。个人目录中的声明只按字面量解析，不执行任意 Python 表达式。
- 日线、分钟策略分别声明周期；分钟策略依赖所需区间的本地分钟数据，不能把日线数据当作分钟数据运行。

信号定义和个人叠加策略随当前账号保存。目录分别为 `data/users/<user_id>/user_data/custom_signals/` 与 `data/users/<user_id>/strategies/composite/`。

## Python 策略维护

网页中的 Python 策略生成、编辑、保存和发布入口已关闭。维护者部署受信任模板到 `data/strategies/templates/`；引擎读取内置目录、该共享模板目录及当前用户的声明式叠加目录。历史个人 `custom/`、`ai/` Python 文件保留存档，不会因文件存在而自动执行。

维护策略时核对 `META`、资产类型、执行后端、参数、评分方向、数据依赖及进出场时序。常见入口包括 `basic_filter`、`filter_history`、矩阵策略和分钟过滤，各自契约以引擎校验及相邻实现为准。

策略源码的 AST 安全校验由 `strategy/code_validator.py` 的 `validate_safety()` 提供。人工维护可参阅[策略开发指南](../backend/app/strategy/prompts/strategy-guide.md)。

## 参数与验证

修改参数后重新运行，核对持久化配置、引擎实例、结果缓存和监控状态。策略 ID 是稳定标识，复制和导入不能覆盖已有文件。

### 价格与涨跌停规则

- 分钟仓库返回前复权价格，涨跌停判断须还原原始价。除权日参考价使用前复权昨收除以当日复权比例，防止后续除权事件污染早期除权日的限价。
- 创业板在 2020-08-24 前采用 10% 限幅（风险警示 5%），此后采用 20%；标量、Polars 与 NumPy 路径统一。

相关验证位于 `backend/tests/test_price_limits.py` 和 `backend/tests/test_gem_pre_registration_limits.py`。
