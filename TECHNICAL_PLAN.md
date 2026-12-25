# ERC ETF 离线回测系统技术规划书

> 版本：V1.0 \| 日期：2026-12-24 \| 用途：交给 Trae 指导项目开发

## 1. 项目目标

将现有聚宽多资产 ETF/LOF 动态 ERC 策略迁移为 Windows 本地 Python
离线回测系统。Tushare Pro 提供历史行情；Python
负责策略计算、账户、持仓、模拟成交和回测；本地 Parquet 缓存行情；SQLite
保存本地账本及待同步事件；Cloudflare Worker 提供 HTTPS API；Cloudflare
D1 保存远程账户、持仓、成交、资金流水和净值。

V1.0 只做离线回测，不接真实券商，不执行实盘交易。

## 2. 开发约束

1.  先忠实迁移原策略，后续才讨论优化。
2.  ERC
    算法、协方差算法、目标权重、调仓阈值、资金缩放、交易过滤和费用规则，以用户提供的当前完整聚宽代码为准。
3.  本文已知基准参数不得被 Trae
    擅自修改；若与当前源代码不一致，必须列出差异并请求确认。
4.  不得为了重构而改变策略行为。
5.  不引入不必要的跨日订单状态机。模拟成交由本地 Broker 同步完成；D1
    同步状态与策略调仓状态必须分离。
6.  不得使用未来数据产生历史信号。
7.  每次回测创建全新账户，不读取 D1 旧账户持仓或现金。
8.  每笔模拟成交完成后立即同步 D1；失败时通过本地 Outbox
    重试，不得重新执行成交。
9.  金额使用 Decimal 或整数分记账，明确价格、数量和费用精度。
10. 所有数据、参数、策略版本和交易事件必须可追溯。

## 3. 策略基准

### 3.1 证券池

固定债券资产： - `511260.XSHG`：国债 ETF，固定权重 20%。

ERC 非债资产： - `518880.XSHG`：黄金 - `159985.XSHE`：豆粕 -
`159941.XSHE`：纳指 - `159980.XSHE`：有色 - `159915.XSHE`：创业板 -
`162719.XSHE`：石油 LOF - `515220.XSHG`：煤炭

ERC 资产共同分配剩余 80%。证券代码和类别必须集中配置，不得散落在代码中。

### 3.2 已知策略参数

  参数                                    当前基准
  ---------------- -------------------------------
  固定债券权重                                 20%
  ERC 资产数                                     7
  动态协方差回看                      250 个交易日
  协方差更新间隔                       20 个交易日
  收缩系数                                    0.20
  最低有效样本                                 120
  调仓阈值           0.05（账户总资产的5个百分点）
  投资比例                                   0.995
  佣金率                                    0.0003
  最低佣金                                     5元
  滑点                                       0.002
  整手单位                                   100份
  ADV窗口                                     20日
  ADV容量上限                                  10%

静态协方差矩阵、`VOL_NB`、`CORR_NB`、ERC
求解方法、精确取整和资金缩放顺序，必须从当前完整聚宽代码提取，不得猜测。

### 3.3 必须保持的策略行为

-   固定债券资产不参与 ERC 计算。
-   ERC 权重只分配剩余 80%。
-   调仓阈值是单只资产相对账户总资产的权重偏离 5
    个百分点，不得改成相对目标权重偏离 5%。
-   保留原策略协方差更新和样本不足处理方式。
-   保留原策略先卖后买、资金缩放、整手取整和交易过滤顺序。
-   目标数量等于当前持仓数量时不生成订单；零数量订单不得提交。
-   未触发调仓时不生成或打印理论买卖计划。
-   只有实际触发调仓时才产生交易计划。

## 4. 回测时间与成交模型

V1.0
使用日线行情，用户选择当日开盘价成交。为避免前视偏差，时序固定如下：

1.  T-1 收盘后，使用截至 T-1 的数据更新协方差并计算 T 日信号。
2.  T 日开盘前，依据已知信号和账户状态生成目标持仓计划。
3.  T 日开盘，使用 Tushare 当日开盘价作为成交基准价。
4.  买入成交价暂按 `open * (1 + slippage)`。
5.  卖出成交价暂按 `open * (1 - slippage)`。
6.  每笔成交后更新本地账户并同步 D1。
7.  T 日收盘使用收盘价估值，计算净值和回撤。

原聚宽策略在 10:15
检查调仓，日线开盘成交模型与之不完全等价。迁移报告必须明确这一差异，不得宣称完全复现
10:15 成交。

成交基准价与模拟成交价必须分开保存。复权价格仅用于收益率或统计计算，不能作为实际成交价。停牌日估值、基金分红、拆分、T+0/T+1
规则及各基金涨跌停规则，必须核实并配置，不能一概而论。

## 5. 系统架构

``` text
Tushare Pro
    |
    v
Python Data Provider ---- Parquet行情缓存
    |
    v
Backtest Engine
    |-- Strategy (ERC / covariance / rebalance)
    |-- Broker (模拟成交)
    |-- Account (现金、持仓、净值)
    |-- Valuation (收盘估值)
    |
    +---- SQLite本地账本 / Outbox
                  |
                  | HTTPS + JSON
                  v
          Cloudflare Worker
                  |
                  v
             Cloudflare D1
```

原则： - Python 本地完成所有策略和账户计算。 - D1
不参与行情分析和策略决策。 - Python 不直接连接 D1，只调用 Worker API。 -
行情保存在 Parquet，不上传 D1。 - SQLite
是本地运行账本和待同步事件队列。

## 6. 项目目录

``` text
erc_backtest/
├── README.md
├── TECHNICAL_PLAN.md
├── pyproject.toml
├── requirements.txt
├── .env.example
├── .gitignore
├── main.py
├── config/
│   ├── strategy.yaml
│   ├── backtest.yaml
│   └── instruments.yaml
├── data/
│   ├── tushare_client.py
│   ├── downloader.py
│   ├── data_manager.py
│   ├── validators.py
│   └── cache/
├── strategy/
│   ├── erc.py
│   ├── covariance.py
│   ├── rebalance.py
│   └── strategy.py
├── engine/
│   ├── backtest.py
│   ├── broker.py
│   ├── account.py
│   ├── position.py
│   ├── valuation.py
│   └── models.py
├── storage/
│   ├── local_db.py
│   ├── repositories.py
│   ├── event_queue.py
│   ├── d1_client.py
│   └── sync_manager.py
├── reports/
│   ├── performance.py
│   ├── trade_report.py
│   └── charts.py
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── regression/
│   └── fixtures/
├── cloudflare/
│   ├── wrangler.toml
│   ├── migrations/
│   └── src/
└── docs/
    ├── strategy_baseline.md
    ├── architecture.md
    ├── data_dictionary.md
    ├── api_spec.md
    └── validation_report.md
```

## 7. 数据层设计

### 7.1 Tushare 数据

需要核实账户权限后获取： - 交易日历。 - ETF/LOF
日线开高低收、成交量、成交额。 - 复权因子或复权行情。 - 基金基础信息。 -
停复牌信息。 - 涨跌停价格或所需计算字段。 - ADV 计算所需数据。

所有 Tushare 调用集中在
`data/tushare_client.py`。接口名称、字段、积分要求、频率限制必须以实际账户和官方文档为准。

### 7.2 数据口径

-   原始未复权行情用于模拟成交。
-   复权行情或复权收益率序列用于统计计算。
-   不得使用复权开盘价成交。
-   交易日 T 的信号只能使用 T-1 及以前数据。
-   预热区间至少覆盖 250 个有效交易日，另加指标需要的样本。
-   正式回测开始日示例为 2021-01-04，预热数据不计入回测收益。

### 7.3 缓存与校验

Parquet
文件按证券代码存放。记录数据区间、下载时间、字段、行数和校验摘要。

启动回测前检查： - 证券池完整； - 日期无重复； - OHLC 合理； -
开盘价无关键缺失； - 成交量和成交额非负； - 交易日历完整； -
复权因子合理； - 停牌和涨跌停字段覆盖情况明确。

关键数据缺失时默认停止回测并报告，不得静默填充。

## 8. 策略模块

`strategy/` 只处理信号和目标持仓，不处理 HTTP、D1 或实际现金记账。

-   `erc.py`：原 ERC 权重算法。
-   `covariance.py`：静态/动态协方差。
-   `rebalance.py`：偏离计算、阈值判断、目标数量和交易计划。
-   `strategy.py`：协调策略生命周期。

迁移时必须从当前聚宽代码提取函数和参数。相同输入下，迁移后的策略输出应与原代码一致。若不一致，先定位差异，不得以"优化"为由直接修改。

## 9. 账户和模拟 Broker

### 9.1 Account

维护： - 初始现金； - 当前现金； - 持仓； - 持仓市值； - 总资产； -
净值； - 日收益率； - 历史净值峰值； - 最大回撤。

核心恒等式：

`total_value = cash + position_value`

### 9.2 Position

维护证券代码、数量、成本价、估值价格、市值及必要的可卖数量。

### 9.3 Broker

输入目标数量、当前数量、开盘价、交易状态和账户状态；输出模拟成交或明确未成交原因。

数量差： `delta = target_amount - current_amount`

-   `delta == 0`：不下单。
-   `delta > 0`：买入。
-   `delta < 0`：卖出。
-   卖出不得超过可卖持仓。
-   买入不得超过可用资金。
-   保留原策略的整手和资金缩放规则。

买入：

``` text
fill_price = open_price * (1 + slippage)
gross = quantity * fill_price
commission = max(gross * commission_rate, min_commission)
cash_change = -(gross + commission)
```

卖出：

``` text
fill_price = open_price * (1 - slippage)
gross = quantity * fill_price
commission = max(gross * commission_rate, min_commission)
cash_change = gross - commission
```

金额精度、佣金舍入和数量取整必须集中实现，不能由不同模块各自处理。

未成交原因至少包括：
`SUSPENDED`、`LIMIT_UP`、`LIMIT_DOWN`、`INSUFFICIENT_CASH`、`ZERO_AMOUNT`、`LOT_SIZE`、`ADV_LIMIT`、`MISSING_OPEN_PRICE`。

交易限制和基金产品规则按证券配置，不得默认所有 ETF/LOF 完全相同。

## 10. 本地 SQLite 与 Outbox

本地 SQLite 保存： - `local_runs` - `local_accounts` -
`local_positions` - `local_trades` - `local_cash_ledger` -
`outbox_events` - `local_daily_assets` - `local_rebalance_logs` -
`daily_execution_state`

每笔模拟成交必须在同一个 SQLite 事务中： 1. 写入成交； 2. 写入资金流水；
3. 更新现金； 4. 更新持仓； 5. 更新账户状态； 6. 写入 outbox，状态
`pending`； 7. 提交事务。

提交本地事务后再调用 Worker。Worker 确认成功后将 outbox 标记为
`synced`。

Outbox 字段： - `event_id` - `payload_json` - `status` - `retry_count` -
`last_error` - `created_at` - `synced_at`

同步失败时： - 按退避策略重试； - 达到重试上限后暂停回测； -
保留本地事件； - 重启后先恢复待同步事件； - 不得重复执行模拟成交。

如果请求超时但 D1 实际已写入，重试相同 `event_id`，Worker
必须幂等返回，不得重复记账。

## 11. Cloudflare Worker + D1

### 11.1 Worker 职责

只负责认证、校验、幂等、D1 事务、查询和返回结果。不得在 Worker 中运行
ERC 或回测循环。

### 11.2 建议 API

  路径                               方法   用途
  ---------------------------------- ------ ----------------
  `/api/v1/runs`                     POST   创建回测和账户
  `/api/v1/runs/{run_id}`            GET    查询回测
  `/api/v1/trades`                   POST   同步一笔成交
  `/api/v1/account`                  GET    查询账户
  `/api/v1/positions`                GET    查询持仓
  `/api/v1/daily-assets`             POST   同步每日快照
  `/api/v1/daily-assets`             GET    查询净值
  `/api/v1/rebalance-logs`           POST   同步调仓记录
  `/api/v1/runs/{run_id}/complete`   POST   完成回测
  `/api/v1/runs/{run_id}/fail`       POST   标记失败

### 11.3 D1 表

-   `backtest_runs`
-   `accounts`
-   `positions`
-   `trade_events`
-   `cash_ledger`
-   `daily_assets`
-   `rebalance_logs`
-   `sync_logs`

建议唯一约束： - `run_id` 唯一； - `account_id` 唯一； -
`(account_id, code)` 为持仓联合主键； - `event_id` 唯一； -
`cash_ledger.event_id` 唯一； - `(run_id, trade_date)`
为每日快照唯一键。

### 11.4 交易事件原子同步

每笔交易在 D1 中一次原子提交： 1. 校验 event_id； 2. 写入 trade_events；
3. 写入 cash_ledger； 4. 更新 accounts； 5. 更新 positions； 6.
更新账户版本号。

使用 D1
批量事务能力。唯一约束是防止重复记账的最终防线，不能只依赖先查询再插入。

账户表增加
`version`。交易事件包含顺序号或预期版本，防止乱序覆盖。第一版本地串行执行，不需要复杂并发锁。

### 11.5 安全

-   HTTPS；
-   API Token 或 HMAC 签名；
-   Token 只放本地 `.env` 和 Worker Secret；
-   不提交密钥；
-   SQL 参数绑定；
-   不提供任意 SQL API；
-   校验请求体、日期、证券代码和数值范围。

## 12. 每日估值和报告

每笔交易完成后同步交易和账户状态；每日收盘后使用收盘价估值，保存每日快照。

每日数据包括现金、持仓市值、总资产、净值、日收益率、累计收益、峰值净值、回撤。

报告至少包括： - 总收益率； - 年化收益率； - 最大回撤； - 年化波动率； -
夏普比率及无风险利率口径； - 交易次数； - 买卖次数； - 手续费； -
滑点成本； - 现金占比； - 资产配置变化； - 调仓记录； - 净值曲线。

同时输出 CSV/Parquet 明细，便于二次分析。

## 13. 配置模板

`config/strategy.yaml`：

``` yaml
strategy:
  name: erc_etf
  initial_cash: 1000000
  fixed_asset:
    code: "511260.XSHG"
    weight: 0.20
  erc_assets:
    - "518880.XSHG"
    - "159985.XSHE"
    - "159941.XSHE"
    - "159980.XSHE"
    - "159915.XSHE"
    - "162719.XSHE"
    - "515220.XSHG"
  rebalance:
    threshold: 0.05
    invest_ratio: 0.995
  covariance:
    mode: dynamic
    lookback: 250
    update_interval: 20
    shrinkage: 0.20
    min_samples: 120
  trading:
    commission_rate: 0.0003
    min_commission: 5
    slippage: 0.002
    lot_size: 100
    adv_window: 20
    adv_limit: 0.10
  execution:
    price_type: open
    decision_data_cutoff: previous_close
    sell_before_buy: true
```

`config/backtest.yaml`：

``` yaml
backtest:
  start_date: "2021-01-04"
  end_date: "2023-12-29"
  warmup_trading_days: 300
  frequency: daily
  initial_account_mode: fresh
storage:
  local_db: "runtime/local.db"
  parquet_dir: "data/cache"
sync:
  enabled: true
  sync_after_each_trade: true
  max_retries: 5
  retry_backoff_seconds: [1, 2, 5, 10, 30]
  pause_backtest_on_sync_failure: true
```

模板中的日期和参数可配置；原策略中未确认的静态协方差参数必须补齐后才能声称完成策略迁移。

## 14. 测试和验收

### 14.1 单元测试

ERC/协方差： - 相同输入结果可重复； - 权重合计正确； - 固定资产权重为
20%； - 动态窗口、更新间隔和最小样本规则正确； - 静态回退与原策略一致。

账户/Broker： - 买卖现金变化正确； - 手续费和滑点正确； -
整手取整正确； - 零数量不下单； - 不产生负持仓； - 资金不足缩放正确； -
先卖后买。

交易限制： - 停牌过滤； - 涨停买入过滤； - 跌停卖出过滤； - ADV 限制； -
缺失开盘价处理。

### 14.2 D1 集成测试

-   创建回测和账户；
-   单笔交易写入；
-   重复 event_id 不重复记账；
-   成交、资金流水、账户、持仓一致；
-   网络超时重试；
-   程序重启恢复 outbox；
-   本地与 D1 现金和持仓一致。

### 14.3 回归测试

固定一段行情和参数，比较： - 协方差更新日期； - ERC 目标权重； -
调仓触发日期； - 目标数量； - 买卖顺序； - 成交数量； - 手续费； -
现金余额； - 每日总资产。

### 14.4 聚宽对照

比较初始建仓、协方差更新、ERC
权重、调仓日期、交易数量、费用、现金和每日净值。

必须把差异分类为： - 策略算法； - 行情数据； - 决策时点； - 成交模型； -
费用口径。

由于原聚宽策略 10:15
检查，而本项目采用前一日收盘决策、当日开盘成交，不能要求成交价和最终收益完全相同。

### 14.5 V1.0 验收标准

-   Windows 本地可独立运行；
-   Tushare 数据下载和缓存可用；
-   每次回测创建全新账户；
-   使用 T-1 数据决策、T 日开盘成交；
-   先卖后买；
-   每笔成交后同步 D1；
-   同步失败不丢事件、不重复成交；
-   每日收盘净值正确；
-   本地和 D1 账目一致；
-   报告完整；
-   测试通过。

## 15. 开发阶段

### 阶段 0：策略基准提取

读取当前完整聚宽代码，生成
`docs/strategy_baseline.md`，提取所有参数、证券池、ERC
算法、协方差算法、调仓规则、交易过滤、资金缩放、费用、估值规则和聚宽 API
依赖。列出未知项。此阶段不改写策略代码。

### 阶段 1：本地账户和 Broker

实现账户、持仓、交易模型、模拟成交、本地 SQLite 和单元测试。

### 阶段 2：策略迁移

迁移
ERC、协方差、调仓判断和目标数量逻辑。使用固定输入验证输出与聚宽一致。

### 阶段 3：Tushare 数据层

接入 Tushare、下载行情、建立 Parquet 缓存、数据校验和预热区间。

### 阶段 4：离线回测主循环

实现日线逐日回测、开盘成交、收盘估值、诊断日志和初步报告。

### 阶段 5：Worker + D1

创建 D1 migrations、Worker API、认证、幂等交易同步、本地
outbox、重试和恢复。

### 阶段 6：聚宽对照和发布

完整回测、差异分析、修复迁移问题、固化版本、输出文档和报告。

每个阶段必须先测试验收，再进入下一阶段。禁止一次性生成全部代码后再集中排错。

## 16. Trae 开发纪律

Trae 必须遵守： 1. 开始编码前先阅读本文和当前完整聚宽代码。 2. 阶段 0
先输出基准分析，不立即编写整个项目。 3. 不得擅自改变
ERC、协方差、权重、调仓阈值和交易规则。 4. 不得自行补全未知参数。 5.
不得把 T 日收盘数据用于 T 日开盘前决策。 6. 不得因 D1
同步失败再次执行模拟成交。 7. 不得删除未确认同步的 outbox 事件。 8.
不得把密钥写入源代码或提交 Git。 9.
不得用空实现或伪造数据冒充真实接口完成。 10.
每次修改列出文件、原因、影响范围和测试结果。 11.
发现规划书与源代码冲突时先列出差异并请求确认。 12.
不做与当前阶段无关的大规模重构。

## 17. 首次交给 Trae 的任务提示词

请完整阅读 `TECHNICAL_PLAN.md`。当前只执行阶段 0：策略基准提取。

请读取我提供的当前完整聚宽 ERC ETF 策略代码，提取： 1.
全部参数和默认值； 2. 证券池和固定资产； 3. ERC 权重算法； 4.
静态及动态协方差算法； 5. 协方差更新时间和样本处理； 6.
调仓触发条件及权重偏离定义； 7. 目标持仓数量计算； 8. 卖出、买入顺序；
9. 资金缩放和整手取整； 10. 停牌、涨跌停、ADV 和资金过滤； 11.
佣金、滑点和估值规则； 12. 全部聚宽 API 依赖。

生成 `docs/strategy_baseline.md`、参数表、API
依赖表和待确认问题清单。暂时不要改写策略代码，不要优化参数，不要猜测未知规则。发现本文与源代码不一致时逐项列出，等待确认。

## 18. 待确认事项

  项目                         状态       确认来源
  ---------------------------- ---------- --------------------
  当前聚宽完整代码版本         待核对     用户指定源代码
  静态协方差矩阵               待提取     源代码
  VOL_NB / CORR_NB             待提取     源代码
  ERC 具体求解算法             待提取     源代码
  权重偏离精确公式             待核对     源代码
  资金缩放和取整顺序           待核对     源代码
  Tushare 接口权限             待确认     用户账户
  ETF/LOF 涨跌停和停复牌覆盖   待确认     数据接口和产品规则
  佣金最低收费规则             待核对     原回测配置
  复权和分红处理               已核对     除息日派现已实现；D1 现金已同步（§14.2）
  滑点乘数式定义               本文暂定   用户确认
  Worker 部署域名              已配置     erc-backtest.fhluke997.workers.dev
  聚宽协方差列序错配           已修复     joinquant_erc_strategy_v2.py（reindex 列序）
  D1 accounts.cash 分红同步    已修复     cloudflare/src/index.ts syncDailyAsset（已部署）

## 19. 最终设计结论

V1.0 采用 Windows + Python + Tushare Pro + Parquet + SQLite + Cloudflare
Worker + D1。

每次回测创建全新账户，初始持仓为空。策略信号使用 T-1
及以前数据，当日开盘价作为成交基准。先卖后买，每笔模拟成交完成后立即同步
D1，收盘后计算每日净值。

开发顺序为：策略基准提取、本地账户和 Broker、策略迁移、Tushare
数据层、离线回测、D1 同步、聚宽对照。

最终验收不以"收益率完全相同"为唯一标准，而以策略逻辑忠实迁移、数据时点无前视偏差、逐笔账目可核对、同步可靠且不重复记账为准。
