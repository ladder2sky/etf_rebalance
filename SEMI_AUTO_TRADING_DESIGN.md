# ETF/LOF ERC 半自动化交易系统 · 设计文档

> 状态：已评审（设计决策已确认，见 §13）；**已在生产 VPS 完成部署**（部署与运维见 §17，每日运行流程见 §18）
> 定位：在现有离线回测系统之上，叠加"程序算量、人工下单、账本在 D1"的半自动化实盘流程。
> 前置阅读：`TECHNICAL_PLAN.md`、`docs/strategy_baseline.md`、`joinquant_erc_strategy_v2.py`。

---

## 1. 目标与非目标

### 1.1 目标
在现有离线回测系统之上，构建一个**半自动化实盘交易系统**：程序算量、人工下单、账本在 D1。

- 持仓/现金数据保存在 **Cloudflare D1**（云端账本，唯一事实来源）。
- **交易数量由程序计算**（复用现有 `ErcStrategy` + `rebalance` 纯逻辑）。
- **下单由人工在券商软件完成**，程序不接券商接口、不自动报单。
- 由部署在 **VPS** 上的 **MCP 服务** 提供能力，由 **Hermes 智能体** 定时编排并**消息推送**结果。
- 成交后由用户向 Hermes 报告最新持仓，Hermes 调用工具**更新 D1 账本**。

### 1.2 非目标
- 不做自动下单、不接券商 API。
- 不改动回测主流程与策略口径（本系统与回测**账本隔离**）。
- 不在 Worker 内运行 ERC / 行情计算（沿用 §2.1 的职责划分）。

---

## 2. 系统总览

```
                ┌───────────────────────── VPS ─────────────────────────┐
                │                                                       │
                │   [Tushare 客户端] ── 250日前复权收盘价 ──┐            │
                │   [实时行情适配器] ── 调用时刻最新价 ──┐ │            │
                │                                        ▼ ▼            │
                │                         ┌──────────────────────┐      │
                │                         │   MCP Server (Python) │      │
                │                         │  get_target_weights   │      │ 
                │                         │  get_portfolio        │      │
                │                         │  compute_rebalance    │      │
                │                         │  update_positions     │      │
                │                         │  init_account         │      │
                │                         │  get_corporate_actions│      │
                │                         └──────────┬───────────┘      │
                └────────────────────────────────────┼──────────────────┘
                                                     │ HTTPS + Bearer
                                    ┌────────────────▼─────────────────┐
                                    │  Cloudflare Worker (新增端点)     │
                                    │  认证 / 校验 / 幂等 / D1 事务      │
                                    └────────────────┬─────────────────┘
                                                     │
                                              ┌──────▼──────┐
                                              │     D1      │  ← 云端账本（事实来源）
                                              │ accounts    │
                                              │ positions   │
                                              │ strategy_state / edits / plans
                                              └─────────────┘

                                     ┌───────────────────────┐
     用户 ◀── 消息推送 ─────────────│  Hermes 智能体 (cron)  │
      │                             └───────────────────────┘
      └── 下单/报告持仓 ──▶ Hermes（自然语言）──▶ MCP 工具
```

### 2.1 角色与职责

| 角色 | 职责 | 不做 |
|---|---|---|
| **MCP Server**（VPS） | 计算目标权重、实时价估值、调仓计算、落库调用 | 不直连 D1（走 Worker）、不推消息 |
| **Hermes**（VPS） | 定时编排工具调用、把结构化结果转成自然语言推送、接收用户报告并回填 | 不做数值计算、不直接写 D1 |
| **Worker**（CF） | 认证、校验、幂等、D1 事务与读写 | 不跑策略、不拉行情 |
| **D1** | 持有账户/持仓/策略状态/审计日志 | — |
| **用户** | 券商软件下单、报告最新持仓 | — |

### 2.2 代码格式约定（聚宽 vs Tushare）

项目**内部一律使用聚宽格式**作为主键：`XXXXXX.XSHG`（沪）/ `XXXXXX.XSHE`（深）。
Tushare 格式（`.SH`/`.SZ`）**仅在调用 Tushare 接口的边界**出现，由 `data/tushare_client.py`
的 `to_ts_code` / `to_jq_code` 自动转换；映射固化在 `config/instruments.yaml` 的 `jq_code ↔ ts_code`。

理由：现有 Worker 的校验正则 `CODE_RE = ^\d{6}\.(XSHG|XSHE)$`、D1 的 `positions.code`、
策略配置、`StrategyConfig.nonbond` 全部使用聚宽格式。

> **结论：本系统不改格式，继续沿用聚宽格式作为唯一主键。**
> 文档中出现的 `511260.XSHG` / `159915.XSHE` 等**即为最终存储与展示格式，无需转换为 Tushare 格式**。

---

## 3. 关键口径定义（最重要）

本系统的正确性取决于三个口径的清晰区分，**与回测存在有意为之的差异**（见 §9 差异清单）。

### 3.1 目标权重（Target Weights）
- **数据窗口**：仅使用 **T-1 及之前**的数据，无前视。
- **来源**：250 个交易日**前复权**收盘价 → 样本协方差 → 向对角收缩 λ=0.20 → **ERC** 风险平价权重。
- **更新节奏**：第 1 个交易日强制更新，其后**每 20 个交易日**更新一次（沿用 `is_update_day` 口径）；
  非更新日**沿用上次权重**。
- **结构**：国债 `511260.XSHG` 固定 **20%** 不参与 ERC；其余 7 只 ERC 后缩放到 **80%**。
- **失败回退**：动态协方差不可用（样本不足/数值异常）→ 回退**静态协方差与静态 ERC 权重**。

#### 3.1.1 直观理解（为什么这样算）

- **为什么用风险平价（ERC）而非等权**：纳指/创业板波动大、黄金/豆粕波动小；若等权，高波动资产会
  主导组合风险。ERC 让每只资产对组合的**风险贡献相等**，因此低波动资产获得更高权重。
- **为什么要"向对角收缩"**：样本协方差的**非对角项（相关性）**在样本不足时噪声很大。收缩
  `新协方差 = 0.8×样本协方差 + 0.2×对角矩阵` 把相关性往 0 拉、只信各自的方差，估计更稳健。
- **为什么要"每 20 日"更新**：天天重算既浪费算力，又会让权重频繁微动、放大调仓噪声。
- **为什么会"回退静态"**：动态数据一旦异常（不足/NaN/负方差），宁可用预置的稳定常量，也不中断流程。
- **一句话**：静态=永远用 2015–2022 训练集常量；动态=用滚动 250 日实时数据、每 20 日刷新，出错退回静态。

### 3.2 实际权重与总资产（调用时刻实时价）
```
total_value     = cash + Σ ( quantity_i × realtime_price_i )
actual_weight_i = quantity_i × realtime_price_i / total_value
```
- 价格口径：**MCP 被调用时刻的最新成交价**（见 §5 实时行情源）。
- 债券 `511260` 计入总资产与权重比较。

### 3.3 触发与数量
```
deviation_i = |actual_weight_i - target_weight_i × INVEST_RATIO|
触发条件     = max(deviation_i) >= REBAL_THRESHOLD(5%)
```
- `INVEST_RATIO = 0.995`（现金缓冲）。
- 触发后复用现有 `plan_sells` / `plan_buys`：**先卖后买**、资金缩放、整手取整。
- **数量一律由实时价现算**，不由用户输入。

### 3.4 交易日识别与 day_count 的获取

**当日是否开盘**：查本地缓存 `data/cache/calendar.parquet`（源自 Tushare `trade_cal`，字段
`cal_date`/`is_open`/`pretrade_date`）：

```
cal_date == 今天 且 is_open == 1  →  交易日；否则 Hermes 跳过本次运行
```

该过滤即 `data/data_manager.py:DataManager.trading_days()` 的实现（`is_open == 1` → ISO 日期列表）。
VPS 每日用 `download_calendar()` 增量刷新；Tushare `trade_cal` 可提前获取未来一年的日历。

**"第几个交易日"（day_count）**：指**从实盘账户建仓日 `live_start` 起、已经历的交易日数**，
用于协方差的 20 日更新节奏（`is_update_day(day_count, 20)`，见 §3.1）；**不是**自然日序号。

- 定义：`day_count = len( trading_days(live_start … 今天) )`，**首日 = 1**（对齐源码"第 1 日强制更新"）。
- `live_start`：实盘账户建仓日，落库于 D1 `strategy_state`（新增字段）。
- **用日历现算，而非每天简单 +1**：这样即使 Hermes 某日漏跑，day_count 依然正确，更新日永远对齐
  "距 `live_start` 的第 N 个交易日"。
- **T-1 取法**：`trading_days(end=今天)` 的倒数第二个，或日历字段 `pretrade_date`。
- **协方差窗口**：更新日取"截至 T-1 的最近 251 个交易日"的前复权收盘价（`cov_lookback + 1`）。

> 注：回测里 `day_count` 由 `CovarianceProvider` 每次交易日自增；本系统把同一语义**改为由日历计算并落库**，
> 数值应与回测逐日对拍一致。

### 3.5 企业行为（分红 / 拆分）处理

> **用户要求**：涉及分红、分拆等可能引起复权的操作要有明确方案——目标权重做**前复权**计算；
> 涉及分红/拆分的事件要**提醒用户手工核对、更新持仓**。本节复用现有回测实现参考：
> `engine/backtest.py` 的 `build_corporate_events` / `_apply_corporate_action`。
>
> **术语**：本文「**复权事件**」= **现金分红（除息）** 与 **份额拆分（除权/拆分）** 两类
> （两者都会改变复权因子，故名）；「除息」只指第一类。对应英文/表名 `corporate_actions`、
> 工具名 `get_corporate_actions`。

#### 3.5.1 为什么必须处理
系统内**两套价格口径并存**（见 §3.1 / §9）：

- **统计口径（前复权）**：收益率 / 协方差 / 目标权重使用**前复权价** `close_adj = close × adj_factor`；
- **撮合与持仓口径（未复权）**：持仓数量与市值、实际权重、实时价均使用**未复权原始价**。

分红/拆分当日，未复权价会出现"跳空"；若不同步修正**持仓份额或现金**，账本会出现**假性盈亏**，
`total_value` 与实际权重随之失真，进而误触 / 漏触调仓。因此必须在**复权事件日**对份额/现金做等价修正。

#### 3.5.2 事件识别（沿用回测规则）
数据源（与 §5.1 历史行情同批增量拉取）：

- `fund_adj`：复权因子 `adj_factor`（每日）；
- `fund_div`：分红实施记录。归一化见 `data/downloader.py:normalize_dividends`
  （仅保留 `div_proc=='实施'`，同除息日去重）；读取见 `data/data_manager.py:dividend_map`。

判定（**复权事件日 = 复权因子发生变化之日**，即 `f_prev → f_curr` 且 `f_curr ≠ f_prev`）：

| 条件 | 事件 | 参数 |
|---|---|---|
| 该日在 `fund_div` **有**实施记录 | `dividend`（现金分红） | 每份 `div_cash` 元 |
| 该日**无**分红记录但复权因子变化 | `split`（份额拆分） | 比例 `= f_curr / f_prev` |

> 注：ETF 拆分（如 `159941`）在 `fund_div` 中无记录，靠**复权因子变化**判定为 `split`——
> 这正是回测 `build_corporate_events` 的做法，本系统**沿用同一判定**，不新增规则。

#### 3.5.3 回测的处理（参考基准）
在**复权事件日开盘前**应用一次（`_apply_corporate_action`）：

- `split`：`account.apply_split(code, ratio)` → 份额 `× ratio`，成本价 `÷ ratio`；
- `dividend`：`account.apply_dividend(code, cash_per_share)` → `现金 += div_cash × 持仓份额`。

#### 3.5.4 半自动实盘的处理（程序提醒，人工核对回填）
本系统账本由用户手工维护，程序**不自动改份额/现金**，改为"**检测 → 提醒 → 人工核对回填**"闭环：

1. **检测**：每日流程开始前，用 §3.5.2 规则判断**当日（T 日）是否发生复权事件**。
2. **取样**：同时读取**账本当前持仓**（`positions`，含伪标的 `CASH`），随检测结果一并输出。
3. **提醒**：Hermes 推送醒目提示，含三部分——**检测到的事件 + 期望调整量 + 账本当前持仓**：
   ```
   ⚠️ 复权事件提醒（2027-01-06，需人工核对）
   【检测到的事件】
   - 518880.XSHG 现金分红 每份=0.0500：按持仓 300 份派现 15.00 元（现金 +15.00）
   【账本当前持仓（请与券商实际持仓逐项核对）】
   - 159941.XSHG  1000 份    - 511260.XSHG  1900 份    - CASH  5000.00
   ```
   > **拆分兜底（关键）**：份额拆分要到**次日**才能由 `adj_factor` 判定（§13 决策 #21）。
   > 因此用"**账本持仓 ↔ 券商实际持仓**"的人工比对兜底：若某标的**账本份额与券商实际份额不一致**，
   > 说明可能发生了（尚未识别的）拆分/送股，用户据此判断并按实际份额修正。
4. **回填**：券商通常已自动调整份额与现金；用户核对无误后，通过 `update_positions`（§10.4）
   报告真实数量（含伪标的 `CASH`），完成账本更新（现金一致性见 §11）。
5. **不阻断计算**：复权事件提醒**不阻断**调仓计算。若用户在计算前未核对，程序仍按账本现值计算，
   但**必须在结果中标 warning**（`CORPORATE_ACTION_UNCONFIRMED`，见 §12.3），
   提示"Hermes 通知中需注明：存在未核对的**复权事件**，结果可能偏差"。

#### 3.5.5 落库与状态
- 复权事件检测封装为**独立 MCP 工具** `get_corporate_actions`（§10.6），**不集成**进 `get_target_weights`
  （理由：关注点分离、失败隔离、与回测结构一致；见 §13 决策 #20）。
- 新增**可选**表 `corporate_actions`（§7.2）记录检测到的复权事件与核对状态，
  避免重复提醒、支持"已核对/已回填"闭环。
- 至少需缓存最近若干交易日的 `adj_factor` 与 `fund_div`（与 §5.1 历史行情同批增量拉取）。

---

## 4. 日流程时序

```
T-1 收盘后 / T 日盘前
  ① get_corporate_actions(as_of=T-1)    → 复权事件检测 + 输出账本当前持仓；供人工与券商核对
  ② get_target_weights(as_of=T-1)       → 目标权重（必要时更新协方差）

T 日某时刻（例如 10:15 或 13:00）
  ③ get_portfolio()                     → 从 D1 读现金 + 持仓
  ④ compute_rebalance(prices=实时价)     → 实际权重、是否触发、买卖计划
  ⑤ Hermes 推送：「是否调仓 + 各标的买卖数量（含预估金额/手数）」

用户下单（券商软件）
  ⑥ 用户回报：Hermes 先 get_portfolio 回显 → 用户说"把 159915 改成 1500"
  ⑦ update_positions(edits)             → 更新 D1 账本（含现金）
```

> **触发次数**：阈值只在**当日检查一次**（由 Hermes 定时触发），避免日内反复触发。（已确认：每日一次，见 §13 决策记录。）
>
> **复权事件检测（①）的顺序与时点**：
> - **顺序**：放在调仓计算（④）**之前**——当日若有复权事件，用户可先核对回填，使 ④ 基于准确账本；
>   但它**不阻断**计算（见 §3.5.4），若用户来不及回填，仅在结果中标 `CORPORATE_ACTION_UNCONFIRMED`。
> - **时点注意**：**分红**可由 `fund_div` 的 `ex_date` **提前获知**（复权事件日盘前即可判定）；
>   而**份额拆分**只能从 `adj_factor` 变化判定，T 日因子须 **T 日收盘后**才可得，
>   故拆分事件实际在 **T 日收盘后 / T+1 盘前**才被识别，**晚于回测一天**（见 §13 决策 #21）。

---

## 5. 行情数据

### 5.1 历史行情（目标权重用）
- VPS 直连 Tushare，复用 `data/downloader.py` 逻辑缓存到本地 parquet（`data/cache/`）。
- 每日收盘后 cron 增量更新；键：`daily/{jq_code}.parquet`（含 `close_adj`、`adj_factor`）。
- 同时增量更新 `dividends/{jq_code}.parquet`（`ex_date`/`div_cash`），供 §3.5 企业行为检测使用。
- 所需标的 = 7 只 ERC + 国债；预热窗口 `cov_lookback + 1 = 251` 个交易日。

### 5.2 实时行情（实际权重/数量用）
- **首要**：新浪/腾讯行情 HTTP 快照（`hq.sinajs.cn` / `qt.gtimg.cn`），覆盖 ETF 与 LOF（如 `162719`），无重依赖。
- **备选**：AKShare ETF/LOF 实时列表（新浪 → 腾讯 → AKShare 逐源回退）。
- 每只标的取**最新成交价**；任一标的取价失败 → 该标的本次**不参与交易**（保守，见 §6.3）。
- 记录取价时间戳，随计划一并留存审计。

> 已确认（见 §13 决策记录）：实时源优先级 **新浪 → 腾讯 → AKShare**；Tushare 实时行情需 token（当前不足），不使用。

---

## 6. 调仓计算口径

### 6.1 沿用源码顺序
1. `should_rebalance(total_value, current_values)` → `(triggered, max_dev)`。
2. `plan_sells(...)` → 卖单（基于当前持仓 + 实时价 + ADV）。
3. 卖出后重估 → `plan_buys(...)` → 买单（基于**卖出后可用现金** + 实时价）。

### 6.2 半自动下的"先卖后买"处理
回测是单次串行、卖出后以**实际现金**买。半自动下单在**用户侧**，程序无法即时知道卖单成交。
提供两种模式（默认 A）：

- **A. 一次性给全计划（默认）**：程序假设卖单按实时价全部成交，算出**预估可用现金**
  `est_cash = cash + Σ(卖出手数 × 实时价 × (1 - 佣金率))`，据此给出买单。用户一次下完所有单。
- **B. 两步确认**：先给卖单 → 用户执行并更新账本 → 再跑一次输出买单（更贴近回测的资金口径，但需跑两次）。

### 6.3 交易过滤的降级（与回测的差异）
回测的停牌/涨跌停门（`can_buy/can_sell`）与 ADV 上限依赖 T 日行情，实时场景下：
- **停牌/涨跌停**：人工下单场景由用户自行判断，**默认关闭该门**（可配置打开，仅作提示）。
- **ADV 流动性上限**：**默认关闭**（小资金下单量远小于 ADV，无约束意义；可配置打开）。
  已确认见 §13 决策记录 #18。

### 6.4 计划输出结构
```json
{
  "as_of": "2027-01-05T10:15:32+08:00",
  "cov_source": "dynamic",
  "weights": {"511260.XSHG": 0.20, "518880.XSHG": 0.0837, "...": 0.0},
  "total_value": "1042300.55",
  "cash": "52110.00",
  "max_deviation": "0.0612",
  "threshold": "0.05",
  "triggered": true,
  "est_available_cash": "138640.20",
  "buy_factor": "1.000000",
  "sell_orders": [
    {"code": "159915.XSHE", "side": "SELL", "quantity": 400, "price": "2.0310", "est_amount": "812.40"}
  ],
  "buy_orders": [
    {"code": "518880.XSHG", "side": "BUY", "quantity": 300, "price": "6.7250", "est_amount": "2017.50"}
  ]
}
```

---

## 7. 账本设计（复用 Cloudflare D1）

### 7.1 复用现有表（完整说明）

以 **`account_id = run_id = 'live'`** 代表实盘账户（现有约定 `account_id` 恒等于 `run_id`），直接复用现有三张表。
**金额/价格一律用 TEXT 存十进制字符串**（D1 侧不做浮点运算），**数量用 INTEGER**
（依据 `cloudflare/migrations/0001_init.sql`）。

#### 7.1.1 `accounts` —— 账户（现金 / 净值 / 版本）

| 列 | 类型 | 含义 | 实盘取值 |
|---|---|---|---|
| `account_id` | TEXT **PK** | 账户主键 | `'live'` |
| `run_id` | TEXT NOT NULL UNIQUE | 关联运行 | `'live'` |
| `initial_cash` | TEXT | 初始本金（元） | 建仓时本金 |
| `cash` | TEXT | **当前可用现金（元）** | 由 `update_positions` 维护 |
| `total_value` | TEXT | 总资产（元）= cash + Σ(数量×估值价) | 每次计算/快照回写 |
| `nav` | TEXT（默认 `'1'`） | 单位净值 | 实盘可选，策略非必需 |
| `peak_nav` | TEXT（默认 `'1'`） | 峰值净值（算回撤用） | 实盘可选 |
| `version` | INTEGER（默认 0） | **乐观版本号**，写入 +1，防并发冲突 | Worker 自增 |
| `updated_at` | TEXT | 更新时间（ISO8601） | — |

> `cash` 直接决定买入预算，`total_value` 用于算**实际权重**——两者都是调仓计算的关键输入。

#### 7.1.2 `positions` —— 持仓（联合主键）

| 列 | 类型 | 含义 | 实盘取值 |
|---|---|---|---|
| `account_id` | TEXT **PK(联合)** | 账户 | `'live'` |
| `code` | TEXT **PK(联合)** | 标的代码（**聚宽格式**） | 如 `159915.XSHE` |
| `quantity` | INTEGER | **持有数量**（股/份） | 用户报告，`update_positions` 修改 |
| `sellable` | INTEGER | 可卖数量（T+1 下当日买入不可卖） | 半自动默认 = `quantity`（或用户报告） |
| `cost_price` | TEXT | 成本价（元/份） | 用户报告，可留旧值 |
| `valuation_price` | TEXT | 最新估值价（元/份） | 存最近一次实时价，用于算市值 |
| `updated_at` | TEXT | 更新时间 | — |

> 主键 `(account_id, code)` → **每只标的一行**，正是"标的级数量更新"的落点；
> `quantity = 0` 即视为清仓（保留行或删除均可）。

#### 7.1.3 `rebalance_logs` —— 调仓记录（联合主键）

| 列 | 类型 | 含义 |
|---|---|---|
| `run_id` | TEXT **PK(联合)** | `'live'` |
| `trade_date` | TEXT **PK(联合)** | 交易日 `YYYY-MM-DD` |
| `triggered` | INTEGER | 是否触发（0/1） |
| `max_deviation` | TEXT | 最大权重偏离 |
| `threshold` | TEXT | 触发阈值（如 `0.05`） |
| `detail_json` | TEXT | 计划明细 JSON |
| `created_at` | TEXT | 创建时间 |

> ⚠️ 主键 `(run_id, trade_date)` → **每个交易日只保留一条**（upsert 覆盖）。
> 若一天内多次计算需分别留档，用 §7.2 的 `rebalance_plans`（`plan_id` 主键，可多条）。

#### 7.1.4 其余现有表（实盘不直接复用）

| 表 | 用途 | 实盘处理 |
|---|---|---|
| `backtest_runs` | 回测元数据（status/起止日期） | 可建一条 `run_id='live'` 以复用账户初始化流程 |
| `trade_events` | 逐笔成交事件（`event_id` 幂等） | **不走**（半自动改为标的级编辑） |
| `cash_ledger` | 资金流水（`event_id` 唯一） | **不走**（现金由 `update_positions` 直接改 `accounts.cash`） |
| `daily_assets` | 每日快照 / 净值曲线 | **可选**，用于记录实盘净值 |
| `sync_logs` | Worker 审计日志（自动落库） | 无需改动，实盘同样受益 |


### 7.2 新增表（Migration）
```sql
-- 策略状态：支撑 20 日协方差节奏（避免每次重算偏离口径）
CREATE TABLE IF NOT EXISTS strategy_state (
    run_id            TEXT PRIMARY KEY,
    day_count         INTEGER NOT NULL DEFAULT 0,   -- 已推进的交易日数
    last_update_date  TEXT,                          -- 上次协方差更新日
    cov_source        TEXT,                          -- static / dynamic / static_fallback:...
    weights_json      TEXT,                          -- 最近一次目标权重快照
    updated_at        TEXT NOT NULL
);

-- 持仓编辑审计（标的级修改留痕，便于对账）
CREATE TABLE IF NOT EXISTS portfolio_edits (
    edit_id      TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    code         TEXT NOT NULL,      -- 含伪标的 'CASH'
    old_quantity TEXT NOT NULL,      -- 现金时为 old_cash
    new_quantity TEXT NOT NULL,
    source       TEXT NOT NULL,      -- hermes
    note         TEXT,
    created_at   TEXT NOT NULL
);

-- 调仓计划审计（每次 compute_rebalance 留档）
CREATE TABLE IF NOT EXISTS rebalance_plans (
    plan_id      TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    as_of        TEXT NOT NULL,
    triggered    INTEGER NOT NULL,
    max_deviation TEXT,
    plan_json    TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

-- 企业行为（分红/拆分）检测与核对状态（可选，见 §3.5）
CREATE TABLE IF NOT EXISTS corporate_actions (
    action_id      TEXT PRIMARY KEY,
    run_id         TEXT NOT NULL,
    code           TEXT NOT NULL,
    ex_date        TEXT NOT NULL,                    -- 复权事件日（复权因子变化日）
    kind           TEXT NOT NULL,                    -- dividend | split
    cash_per_share TEXT,                             -- dividend：每份派现（元）
    ratio          TEXT,                             -- split：比例 = f_curr/f_prev
    expected_qty   INTEGER,                          -- 提醒时的建议份额（参考）
    status         TEXT NOT NULL DEFAULT 'pending',  -- pending | confirmed
    confirmed_at   TEXT,
    created_at     TEXT NOT NULL,
    UNIQUE (run_id, code, ex_date)
);
```

> 说明：金额字段沿用现有 TEXT 存 Decimal 字符串的约定；数量为 INTEGER。
> `positions` 中不存在的标的按 quantity=0 处理；数量更新为 0 即视为清仓。
> `corporate_actions` 为**可选表**：仅用于避免重复提醒与记录"已核对"闭环，不影响核账口径。

---

## 8. Worker 接口扩展

在现有路由基础上新增（均需 Bearer 认证）：

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/account?run_id=live` | （已有）读账户现金/净值 |
| GET | `/api/v1/positions?run_id=live` | （已有）读持仓 |
| POST | `/api/v1/positions/update` | **新增** 标的级数量更新（含现金伪标的），单事务 + 审计 |
| GET/POST | `/api/v1/strategy-state` | **新增** 读写策略状态（day_count / 协方差来源 / 权重快照） |
| POST | `/api/v1/rebalance-logs` | （已有）调仓计划留档，复用 |
| POST | `/api/v1/plans` | **新增**（可选）存完整调仓计划 JSON |
| GET | `/api/v1/corporate-actions?run_id=live` | **新增（可选）** 读复权事件与核对状态（§3.5） |
| POST | `/api/v1/corporate-actions` | **新增（可选）** 登记/确认复权事件（状态置 `confirmed`） |

### 8.1 `POST /api/v1/positions/update` 请求体
```json
{
  "run_id": "live",
  "updates": [
    {"code": "159915.XSHE", "quantity": 1500},
    {"code": "CASH", "quantity": 52310.00}
  ],
  "note": "1月5日手动成交后回填"
}
```
- 校验：`code` 为 6 位 XSHG/XSHE 或字面量 `CASH`；`quantity` 为非负整数（CASH 为数值字符串）。
- 原子性：`D1 batch` 内更新 `positions` / `accounts.cash` / 写 `portfolio_edits`；`accounts.version += 1`。
- 幂等：可选 `edit_id`（重复即幂等成功）。

---

## 9. 与回测口径的差异清单（必须显式接受）

| # | 维度 | 回测 | 本系统（半自动） | 影响 |
|---|---|---|---|---|
| D1 | 撮合价格 | T 日**开盘价** | 调用时刻**实时价** | 数量略有偏差；整手+资金缩放可吸收 |
| D2 | 买卖资金 | 卖出后用**实际现金**买 | 默认用**预估现金**算买单 | 买单金额可能略偏，属可接受近似 |
| D3 | 交易过滤 | 停牌/涨跌停/ADV 全启用 | 默认关闭停牌/涨跌停，保留 ADV | 人工把关替代程序把关 |
| D4 | 执行时点 | 严格 T 日开盘 | 用户择时下单 | 滑点/成交价由实际成交决定 |
| D5 | 账本 | 本地 SQLite + 同步 D1 | **D1 直接为事实来源** | 不依赖 outbox 重放，改为直写 |
| D6 | 协方差节奏 | 按交易日计数 | 按交易日计数并**落库** | 需持久化 day_count，保证一致 |
| D7 | 企业行为（分红/拆分） | 复权事件日**程序自动**修正份额/现金 | 程序**仅检测并提醒**，人工核对后经 `update_positions` 回填 | 账本由用户手工维护；判定规则沿用回测（见 §3.5） |

> 上表差异是设计取舍，**非缺陷**；但必须在验收时逐条确认。

---

## 10. MCP 工具契约

传输：**已确认采用 SSE/HTTP**（跨进程，部署于 VPS，由 Hermes 远程调用）。所有工具**无副作用或副作用显式**。

### 10.1 `get_target_weights`
```
输入:  { "as_of": "2027-01-04" }        // 可选，默认最近交易日
输出:  {
  "as_of": "2027-01-04",
  "weights": { "511260.XSHG": 0.20, "518880.XSHG": 0.0837, ... },
  "bond": "511260.XSHG", "bond_weight": 0.20,
  "cov_source": "dynamic",
  "updated": true,          // 本次是否发生协方差更新
  "day_count": 41
}
```
副作用：更新 D1 `strategy_state`（day_count / last_update_date / cov_source / weights）。

### 10.2 `get_portfolio`
```
输入:  {}
输出:  {
  "run_id": "live",
  "cash": "52110.00",
  "positions": [
    {"code": "159915.XSHE", "name": "创业板ETF", "quantity": 1100,
     "cost_price": "2.1203", "valuation_price": "2.0110"}
  ]
}
```
纯读，来自 D1（经 Worker）。

### 10.3 `compute_rebalance`
```
输入:  {
  "quotes": { "159915.XSHE": 2.031, ... },   // 可选；缺省则 MCP 自取实时价
  "mode": "one_shot"                          // one_shot(默认) | sells_only | buys_only
}
输出:  见 §6.4 计划结构
```
副作用：写 D1 `rebalance_plans` / `rebalance_logs`（审计）。

### 10.4 `update_positions`
```
输入:  {
  "updates": [
    {"code": "159915.XSHE", "quantity": 1500},
    {"code": "CASH", "quantity": "52310.00"}
  ],
  "note": "1月5日成交回填"
}
输出:  {
  "ok": true,
  "before": {"159915.XSHE": 1100, "CASH": "52110.00"},
  "after":  {"159915.XSHE": 1500, "CASH": "52310.00"},
  "version": 12
}
```
**写前回显**：Hermes 必须先 `get_portfolio` 回显当前值，用户确认后才调用本工具。

### 10.5 `init_account`（建仓初始化，已确认新增）
用于**首次建仓**：输入初始本金，程序算出**目标持仓参考**，输出一组 `portfolio_edits` 草稿。
```
输入:  {
  "initial_cash": "1000000.00",     // 初始本金（元）
  "live_start": "2027-01-05",       // 建仓日（day_count 起点，写入 strategy_state）
  "quotes": { "159915.XSHE": 2.031, ... }   // 可选；缺省则自取实时价
}
输出:  {
  "run_id": "live",
  "initial_cash": "1000000.00",
  "live_start": "2027-01-05",
  "weights": { "511260.XSHG": 0.20, "518880.XSHG": 0.0837, ... },   // 建仓参考目标权重
  "portfolio_edits": [               // 建仓参考（整手取整），非强制写入
    {"code": "CASH", "old_quantity": "0", "new_quantity": "1000000.00"},
    {"code": "511260.XSHG", "old_quantity": "0", "new_quantity": 1900},
    {"code": "518880.XSHG", "old_quantity": "0", "new_quantity": 1200}
  ]
}
```
说明：`init_account` **只生成草稿**（含初始本金与按目标权重折算的整手数量），
用户在券商按草稿建仓后，用 `update_positions` 回填**真实成交数量与现金**，完成账本初始化。
副作用：建 `run_id='live'` 的 `accounts`/`backtest_runs` 记录（写入 `initial_cash`）并初始化 `strategy_state.live_start`。

### 10.6 `get_corporate_actions`（复权事件查询，已确认独立工具）
```
输入:  { "ex_date": "2027-01-06" }     // 可选，默认当日
输出:  {
  "as_of": "2027-01-06",
  "items": [                            // 检测到的复权事件（可能为空）
    {"code": "518880.XSHG", "kind": "dividend", "cash_per_share": "0.0500", "expected_qty": 300},
    {"code": "159941.XSHG", "kind": "split",   "ratio": "1.5000",          "expected_qty": 1500}
  ],
  "positions": [                        // 账本当前持仓快照，供人工与券商核对
    {"code": "159941.XSHG", "quantity": 1000, "sellable": 1000, "cost_price": "1.2340"},
    {"code": "511260.XSHG", "quantity": 1900, "sellable": 1900, "cost_price": "10.5200"},
    {"code": "CASH",        "quantity": "5000.00"}
  ],
  "note": "请核对账本持仓与券商实际持仓是否一致；若份额不一致，可能发生了未识别的拆分，请用 update_positions 回填。"
}
```
纯读（行情 + 账本快照）；实现见 §3.5。输出含**检测事件 + 账本当前持仓**，
Hermes 据此生成"复权事件提醒"，用户**逐项比对券商实际持仓**（兜底未识别/延迟的拆分），
核对后经 `update_positions` 回填。

> 与 `get_portfolio`（§10.2）的区别：`get_portfolio` 供**调仓计算**读取权威账本；
> 本工具附带的 `positions` 只是**供人工比对的只读快照**，不参与计算。

> 另一个可选工具 `get_realtime_quotes(codes)`：单独取价，便于 Hermes 在推送里展示"按当前价"。

---

## 11. 现金一致性（关键约束）

由于持仓更新是**标的级数量修改**，现金必须同步维护，否则 `total_value`、实际权重全错。

处理方式（三选一，建议 A）：
- **A（推荐）**：把**现金视为伪标的 `CASH`**，走同一套"改成多少"流程。用户报"159915 改成 1500、CASH 改成 52310"。
- **B**：编辑某标数量时**同时报成交价**，工具据 `Δquantity × price ± 佣金` 自动调现金。
- **C**：仅改数量，现金另行单独更新（易漏，风险最高）。

> 无论哪种，工具都应在**写前把"数量变动是否会改变总资产"的提示返回**，让用户复核。

---

## 12. 错误处理与通知

### 12.1 设计原则

1. **工具永不抛异常穿透**：所有 MCP 工具一律返回结构化结果——成功 `ok:true`，失败 `ok:false + error`。
   Hermes 无需解析堆栈，只需读 `status` / `error.code` / `retryable` / `hint`。
2. **严格区分 error 与 warning**：
   - `error`（`ok:false`）：本次目标无法完成，**不产生任何交易/写入副作用**，终止。
   - `warning`（`ok:true`）：结果可用但**有降级或部分缺失**（如某标的取价失败、权重回退静态），照常返回。
3. **每个错误携带 `retryable`**：指导 Hermes 是否自动重试，避免盲目重试放大问题。
4. **面向机器可解析 + 面向用户可读**：`code` 给 Hermes 判断，`message` 用人话，`hint` 给建议动作。
5. **Hermes 严禁杜撰**：任一工具 `ok:false` 时，必须如实转达错误，**不得编造调仓建议或谎报已落库**。

### 12.2 统一返回结构

成功（含降级）：
```json
{
  "ok": true,
  "status": "success",              // success | partial | degraded | skipped
  "tool": "compute_rebalance",
  "as_of": "2027-01-05T10:15:32+08:00",
  "data": { "...": "见 §6.4" },
  "warnings": [
    {"code": "QUOTE_PARTIAL", "message": "159915.XSHE 取价失败，本次已跳过该标的",
     "affected": ["159915.XSHE"]}
  ]
}
```

失败：
```json
{
  "ok": false,
  "status": "failed",
  "tool": "get_portfolio",
  "as_of": "2027-01-05T10:15:32+08:00",
  "error": {
    "code": "LEDGER_UNREACHABLE",
    "category": "ledger_read",
    "message": "无法连接 Cloudflare Worker（超时 10s）",
    "retryable": true,
    "affected": [],
    "hint": "稍后重试；若持续失败请检查 VPS 出网与 Worker 状态"
  }
}
```

### 12.3 错误码表

| category | code | 触发条件 | retryable |
|---|---|---|---|
| calendar | `NOT_TRADING_DAY` | 当日非交易日 | —（`status="skipped"`，非错误） |
| calendar | `CALENDAR_MISSING` | 交易日历缓存缺失 | 是 |
| quote | `QUOTE_PARTIAL` | **部分**标的实时价取失败 | 是 |
| quote | `QUOTE_ALL_UNAVAILABLE` | 全部/关键标的取价失败 | 是 |
| history | `HISTORY_UNAVAILABLE` | Tushare 历史行情缺失/失败 | 是 |
| corporate | `CORPORATE_ACTION_UNCONFIRMED` | 存在未核对/未回填的复权事件（分红/拆分） | —（warning，不阻断） |
| ledger_read | `LEDGER_UNREACHABLE` | Worker 不可达 / 超时 | 是 |
| ledger_read | `LEDGER_AUTH_FAILED` | 401 认证失败 | 否 |
| ledger_read | `LEDGER_QUERY_FAILED` | Worker 5xx / D1 查询错误 | 是 |
| ledger_write | `LEDGER_WRITE_FAILED` | 写入失败（超时/5xx） | 是 |
| ledger_write | `LEDGER_WRITE_REJECTED` | 校验失败（400，如数量非法） | 否 |
| ledger_write | `LEDGER_VERSION_CONFLICT` | 并发版本冲突 | 是 |
| state | `STATE_READ_FAILED` / `STATE_WRITE_FAILED` | 策略状态读写异常 | 是 |
| internal | `INTERNAL_ERROR` | 未预期异常 | 否 |

### 12.4 处置矩阵

| code | retryable | MCP 行为 | Hermes 通知等级 | 用户动作 |
|---|---|---|---|---|
| `QUOTE_PARTIAL` | 是 | 跳过受影响标的，其余照算 | ⚠️ 部分成功 | 复核被跳过标的，必要时手动判断 |
| `QUOTE_ALL_UNAVAILABLE` | 是 | 终止，不产生指令 | ❌ 失败 | 稍后重试 / 检查网络 |
| `HISTORY_UNAVAILABLE` | 是 | 回退静态 或 沿用上次权重 | ⚠️ 降级 | 知情即可，不影响下单 |
| `LEDGER_UNREACHABLE` / `QUERY_FAILED` | 是 | 终止 | ❌ 失败 | 稍后重试 / 检查 VPS 出网 |
| `LEDGER_AUTH_FAILED` | 否 | 终止 | ❌ 失败（需人工） | 检查 Worker Token |
| `LEDGER_WRITE_FAILED` | 是 | 终止（幂等，可安全重试） | ❌ 失败 | 重试；**确认未落库**后重报 |
| `LEDGER_WRITE_REJECTED` | 否 | 终止 | ❌ 失败 | 修正后重报 |
| `STATE_*_FAILED` | 是 | 无法定 day_count → 回退静态 或 终止 | ⚠️/❌ | 视情况 |
| `CORPORATE_ACTION_UNCONFIRMED` | — | 照常计算，结果标 warning | ⚠️ 复权提醒 | 到券商核对份额/现金后 `update_positions` 回填 |
| `NOT_TRADING_DAY` | — | 直接返回 `skipped` | ℹ️ 今日休市 | 无需动作 |
| `INTERNAL_ERROR` | 否 | 终止，记日志 | ❌ 失败（需人工） | 报障 |

### 12.5 重试策略（三层）

1. **MCP 内部（瞬时故障）**：单次外部调用有限重试——Tushare 复用 `max_retries=3 + 退避`；
   实时行情**多源切换**（新浪 → 腾讯 → AKShare）。
2. **Hermes 层（可重试错误）**：对 `retryable=true` 至多再试 **3 次**，间隔 **30s / 60s / 120s**；
   仍失败则升级为人工通知。**不可重试错误直接通知，不再重试。**
3. **人工兜底**：重试耗尽或不可重试 → 通知用户并附 `hint`。

### 12.6 部分成功与降级语义

- **`compute_rebalance`**：缺实时价的标的**不生成任何指令**（保持不动），并在 `warnings` 列出；
  通知中必须提示"结果不含 X 标的，请手动复核"——避免用户误以为该标的无需操作。
- **`get_target_weights`**：更新日动态协方差失败 → **沿用上次权重**（warning）；若无上次权重 → **静态权重**（warning）。
- **`get_portfolio`**：纯读，**无部分成功**（要么全成功，要么 `ok:false`）。
- **企业行为（§3.5）**：复权事件提醒**独立于**调仓结果；存在未核对事件时，`compute_rebalance` 结果附加
  `CORPORATE_ACTION_UNCONFIRMED` warning，**不改变**任何买卖指令，仅提示人工复核份额/现金。
  `get_corporate_actions` 的 `items`（行情侧）与 `positions`（账本侧）可**部分成功**——
  账本不可达时 `positions` 置空并附 `LEDGER_UNREACHABLE` warning，`items` 照常返回。

### 12.7 写入一致性与幂等

- `update_positions` 携带 `edit_id`（幂等键）；重复提交安全返回成功。
- Worker 端在**单事务 `D1 batch`** 内更新 `positions` / `accounts.cash` / 写 `portfolio_edits`，
  **要么全写要么全不写**，杜绝"改了一半"。
- 写入成功返回 `version`；Hermes 随后 `get_portfolio` 复核。
- **写失败时通知必须明确"数据库未变更，请重报或重试"**，绝不能让用户误以为已更新。

### 12.8 Hermes 通知规范（模板）

**① 成功**
```
✅ 调仓提示（2027-01-05 10:15，按当时实时价）
触发：是 ｜ 最大偏离 6.1%（阈值 5%）
卖出：159915 400 股 ≈ 812 元
买入：518880 300 股 ≈ 2018 元
```

**② 部分成功 / 降级**（必须醒目标注）
```
⚠️ 调仓提示（含风险，请人工复核）
触发：是 ｜ 最大偏离 6.1%
⚠️ 159915.XSHE 实时价取失败，本次未生成该标的指令
⚠️ 权重来源：静态回退（动态行情缺失）
卖出：…
买入：…
```

**③ 失败**
```
❌ 调仓计算失败，未产生任何交易建议
原因：无法读取持仓（Worker 超时）
建议：稍后重试；若持续失败请检查 VPS 出网
```

**④ 写库失败**
```
❌ 持仓更新失败，数据库未变更，请重报或重试
原因：Worker 写入超时（code: LEDGER_WRITE_FAILED）
```

**⑤ 复权事件提醒（§3.5）**
```
⚠️ 复权事件提醒（2027-01-06，需人工核对）
【检测到的事件】
- 518880.XSHG 现金分红 每份=0.0500：按持仓 300 份派现 15.00 元（现金 +15.00）
【账本当前持仓（请与券商实际持仓逐项核对）】
- 159941.XSHG  1000 份    - 511260.XSHG  1900 份    - CASH  5000.00
若份额与券商不一致，可能发生了未识别的拆分，请用 update_positions 回填（含 CASH）。
若未核对，本次调仓结果可能偏差（code: CORPORATE_ACTION_UNCONFIRMED）。
```

---

## 13. 决策记录（原待确认问题 · 已确认）

> 用户已对全部问题给出答复，**以下均为已确认决策**。逐项记录结论与理由，便于追溯。

### 13.1 数据与行情
1. ✅ **实时行情源** —— 已确认：**新浪 → 腾讯 → AKShare**，逐源回退。
   （Tushare 实时行情需 token，当前不充足，不使用。）
2. ✅ **历史行情 / Tushare 限频** —— 已确认：每日收盘后**增量拉取当日收盘数据**，
   历史数据保存在本地 parquet，不做实时拉历史。
3. ✅ **LOF `162719` 覆盖** —— 已确认：新浪/腾讯/AKShare 都提供其实时价，字段口径一致。

### 13.2 策略口径
4. ✅ **day_count 口径变更** —— 已确认：按**交易日**（非自然日历）现算并落库（§3.4）；
   交易日历由 Tushare 提供。P3 阶段与回测逐日对拍验证。
5. ✅ **触发阈值** —— 已确认：沿用源码 **5%** 偏移阈值。
6. ✅ **触发检查频次** —— 已确认：**每日一次**（避免日内反复触发）。
7. ✅ **先卖后买模式** —— 已确认：**模式 A**（一次性给全计划，预估现金，§6.2-A）。

### 13.3 账本与写入
8. ✅ **现金一致性方案** —— 已确认：**方案 A**（伪标的 `CASH`，§11）。
9. ✅ **D1 表策略** —— 已确认：复用 `run_id='live'` + 新增
   `strategy_state`/`portfolio_edits`/`rebalance_plans`（+ 可选 `corporate_actions`）。
10. ✅ **账户初始化** —— 已确认：**新增 `init_account` tool**（§10.5）。
    输入初始本金，输出包含初始持仓的 `portfolio_edits`；建仓日写入 `strategy_state.live_start`。
11. ✅ **佣金/费用参数** —— 已确认：预估可用现金用 **万 2 + 最低 5 元**。
12. ✅ **对账机制** —— 已确认：**人工复核**，不在代码实现；差异经 `update_positions` 修正。

### 13.4 集成与运维
13. ✅ **MCP 传输** —— 已确认：**SSE/HTTP**（跨进程）。
14. ✅ **认证** —— 已确认：复用 Worker `WORKER_AUTH_TOKEN`，MCP 端做本地鉴权。
15. ✅ **Hermes 重试** —— 已确认：**3 次 / 30s 起递增**（§12.5）。
16. ✅ **`QUOTE_PARTIAL` 处置** —— 已确认：**跳过该标的 + 醒目提示**（§12.6）。
17. ✅ **推送渠道** —— 已确认：**钉钉**（当前 Hermes 已配置钉钉消息交互）。
18. ✅ **交易过滤** —— 已确认：**默认关闭**停牌/涨跌停门；小资金场景 **ADV 上限也关闭**（§6.3）。

### 13.5 企业行为（分红 / 拆分）
19. ✅ **分红/拆分的复权与持仓处理** —— 已确认（详见 §3.5）：
    - 目标权重使用**前复权**价计算；
    - 复权事件（分红/拆分）由程序**检测并提醒**，用户在券商**手工核对**后
      经 `update_positions` 更新持仓与现金（含 `CASH`）。
20. ✅ **复权事件检测的封装形态** —— 已确认：**独立 MCP 工具** `get_corporate_actions`（§10.6），
    **不集成**进 `get_target_weights`。理由：关注点分离（账本维护 vs 风险计算）、失败隔离、
    与回测 `build_corporate_events` 的独立预计算结构一致。
21. ✅ **复权事件检测的调用时序** —— 已确认：Hermes **每个交易日**调用一次，且排在**调仓计算之前**（§4 步骤 ①）；
    该检测**不阻断**调仓计算。注意：**分红**可盘前判定，**份额拆分**因依赖 `adj_factor`（T 日收盘后才有）
    实际在 **T 日收盘后 / T+1 盘前**识别，晚于回测一天。
22. ✅ **拆分延迟的兜底** —— 已确认：接受"拆分晚一天"；`get_corporate_actions`（§10.6）**额外输出账本当前持仓快照**，
    供用户**与券商实际持仓逐项比对**——若份额不一致即可能发生未识别的拆分，据此人工判断并经 `update_positions` 修正。

---

## 14. 分阶段实施计划

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0 | 实时行情适配器（取价 + 时间戳 + 失败兜底）+ 企业行为检测（§3.5） | 8 只标的取价成功率、LOF 覆盖；复权事件识别正确 |
| P1 | D1 Migration：`strategy_state` / `portfolio_edits` / `rebalance_plans` / `corporate_actions` | 迁移可重复执行、幂等 |
| P2 | Worker 新增端点（positions/update、strategy-state、plans、corporate-actions） | 单事务原子性、幂等、认证 |
| P3 | MCP Server：`get_target_weights` / `get_portfolio` | 权重落库与回测同口径（对拍） |
| P4 | MCP Server：`compute_rebalance` / `update_positions` / `init_account` | 计划结构与回测 plan 对拍；写前回显；建仓草稿可用 |
| P5 | Hermes 编排 + 消息推送（含复权事件提醒）+ 用户回报闭环 | 交易日全流程演练（纸面） |
| P6 | 小资金实盘灰度 | 与券商对账一致 |

> 每个阶段独立验收；**禁止跳过对拍**（P3/P4 必须与回测结果数值一致或差异可解释）。

---

## 15. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 实时价取数失败/延迟 | 多源备选 + 时间戳留痕 + 失败标的保守不交易 |
| Hermes 误解析用户意图写错库 | 结构化参数 + 写前回显 + `portfolio_edits` 审计可回滚 |
| 现金与持仓不同步 | 现金伪标的纳入同一编辑流程；总资产变动提示 |
| 协方差节奏漂移 | `day_count` 落库 D1；更新日与回测 `is_update_day` 一致 |
| 前视/口径漂移 | 目标权重严格 T-1 及之前；计划与回测对拍 |
| 凭证泄露 | Token 存 Worker Secret / `.env`，禁止硬编码 |
| D1 单点 | D1 自带备份；本地保留 `rebalance_plans` 副本 |

---

## 16. 复用地图（现有代码 → 本系统）

| 能力 | 现有实现 |
|---|---|
| 目标权重 / ERC / 协方差 | `strategy/strategy.py`、`strategy/covariance.py`、`strategy/erc.py` |
| 触发判断 / 买卖计划 | `strategy/rebalance.py`（`max_deviation` / `plan_sells` / `plan_buys`） |
| 精度与撮合口径 | `engine/models.py`、`engine/broker.py` |
| 日线/复权/ADV | `data/data_manager.py`、`data/downloader.py` |
| 企业行为（分红/拆分）判定与应用 | `engine/backtest.py`（`build_corporate_events` / `_apply_corporate_action`）、`engine/account.py`（`apply_split` / `apply_dividend`）、`data/downloader.py:normalize_dividends`、`data/data_manager.py:dividend_map` |
| D1 读写通道 | `cloudflare/src/index.ts`、`sync/`（可参考，不直接复用 outbox） |
| 账本结构 | `storage/local_db.py`（表结构参考） |

---

## 17. 部署与运维

> 本章面向**复现部署**：按 §17.4 的步骤可在**全新 VPS** 上从零拉起整套系统。
> 文中以占位符表示与部署环境相关的私有信息（见 §17.4.0），**不含任何 IP、域名、账号、Token 明文**。

### 17.1 组件与拓扑

| 组件 | 位置 | 形态 | 职责 |
|---|---|---|---|
| **Cloudflare Worker**（`erc-backtest`） | Cloudflare 边缘 | HTTP API + D1 绑定 | 认证、校验、幂等、D1 事务与读写 |
| **Cloudflare D1**（`etf-rebalance`） | Cloudflare 边缘 | SQLite | 账户/持仓/策略状态/审计（唯一事实来源） |
| **项目 Python 包** | VPS `<PROJECT_DIR>` | venv | 行情、复权、实时价、策略计算（供 MCP 调用） |
| **MCP Server**（`mcp_server.server`） | VPS | systemd **用户级**服务 `erc-mcp.service` | 以 SSE/HTTP 提供 MCP 工具，仅监听回环 `127.0.0.1:8000` |
| **Hermes Agent** | VPS `<HERMES_HOME>` | systemd **系统级**服务 `hermes-gateway.service` | 消息适配 + **cron 调度**；定时编排工具调用、推送、接收回报 |
| **钉钉·群自定义机器人** | 钉钉 | Webhook + 加签 | **主动推送**（cron 结果、提醒） |
| **钉钉·应用机器人** | 钉钉 | Stream 长连接 | 与用户**交互回信**（用户回报持仓） |

要点：
- **计算在 MCP，编排在 Hermes，账本在 D1**（§2.1）：Worker 不跑策略，MCP 不推消息。
- **cron 调度器跑在 `hermes-gateway` 进程内**（Hermes 的 "host gateway"），故 gateway 必须在线，定时任务才会触发。
- **两套钉钉通道各司其职**：应用机器人（Stream）只能"回信"、**不能主动推送**；cron 的主动推送**必须**用群自定义机器人（webhook + 加签）。

### 17.2 VPS 环境要求

| 项 | 要求 | 说明 |
|---|---|---|
| 操作系统 | Ubuntu 22.04 LTS（x86_64）实测；等价 Linux 均可 | 需 systemd |
| 初始化系统 | systemd（系统级 + 用户级） | `loginctl enable-linger <VPS_USER>`：使**用户级服务**在注销后仍运行 |
| Python | **≥ 3.14** | 项目 `pyproject.toml` 为 `requires-python = ">=3.14"`（实测 3.14.9） |
| 依赖安装器 | `uv`（推荐），亦可用 `pip` | Hermes 自带 `uv`：`<HERMES_HOME>/tools/uv-*/uv` |
| Hermes Agent | 最新稳定版 | `hermes` CLI + `<HERMES_HOME>` 运行目录 |
| Node/npm | **VPS 侧不需要** | Worker 由 `wrangler` **从本地机器**部署 |
| 出网 | Cloudflare（API/Worker）、`oapi.dingtalk.com`、Tushare、实时行情源 | 无需对外开放端口（MCP 仅回环） |
| 磁盘 | 项目 + `data/cache`（parquet 行情）+ `runtime/local.db` | 行情缓存随标的数量增长 |

### 17.3 前置准备

1. **Cloudflare**：账号 + 本地机器 `wrangler login`；创建 D1 库；生成强随机 `WORKER_AUTH_TOKEN`。
2. **钉钉**：
   - **群自定义机器人**：群设置 → 智能群助手 → 添加机器人 → 自定义（安全设置选 **加签**）→ 记下 **Webhook URL** 与 **加签密钥**。
   - **应用机器人**：钉钉开放平台创建企业内部应用的机器人 → 记下 **ClientID** / **ClientSecret**，并取得与用户会话的 home channel（chat_id / user_id）。
3. **Tushare Pro**：`TUSHARE_TOKEN`。

### 17.4 部署步骤

#### 17.4.0 占位符约定

| 占位符 | 含义 |
|---|---|
| `<PROJECT_DIR>` | 项目绝对路径（示例 `~/etf_reblance`） |
| `<HERMES_HOME>` | Hermes 主目录（示例 `~/.hermes`） |
| `<VPS_USER>` | 运行 Hermes 的 Linux 用户 |
| `<WORKER_URL>` | Worker 公网地址（`wrangler deploy` 输出） |
| `<D1_DATABASE_NAME>` / `<D1_DATABASE_ID>` | D1 库名 / ID |
| `<WORKER_AUTH_TOKEN>` | Worker Bearer 认证密钥 |
| `<TUSHARE_TOKEN>` | Tushare token |
| `<DINGTALK_WEBHOOK_URL>` / `<DINGTALK_SECRET>` | 群自定义机器人 webhook / 加签密钥 |
| `<DINGTALK_CLIENT_ID>` / `<DINGTALK_CLIENT_SECRET>` | 应用机器人凭据 |
| `<DINGTALK_CHAT_ID>` / `<DINGTALK_USER_ID>` | 与用户会话的 home channel 标识 |

#### 步骤 1 · Cloudflare：D1 + Worker（在**本地机器**执行，需 Node）

```bash
cd cloudflare
npx wrangler d1 create <D1_DATABASE_NAME>                      # 首次；把返回的 database_id 填进 wrangler.toml
npx wrangler d1 migrations apply <D1_DATABASE_NAME> --remote   # 执行 0001_init.sql / 0002_live.sql（幂等）
npx wrangler secret put WORKER_AUTH_TOKEN                      # 粘贴 <WORKER_AUTH_TOKEN>
npx wrangler deploy                                            # 输出 <WORKER_URL>
```

核对：`wrangler.toml` 的 `[[d1_databases]] database_id` 与创建结果一致；迁移脚本均为 `CREATE TABLE IF NOT EXISTS`，可重复执行。

#### 步骤 2 · 项目代码 + venv + 依赖（VPS）

```bash
# 将仓库内容放到 <PROJECT_DIR>（git clone / rsync / scp 均可）
cd <PROJECT_DIR>
uv venv --python 3.14 .venv
uv sync                                    # 依据 uv.lock；或 uv pip install -r requirements.txt
.venv/bin/python -m data.downloader --refresh --end $(date +%Y-%m-%d)   # 首次：拉取历史行情/复权/交易日历
# 注意：--end 为必填参数；增量模式(--refresh)仅拉取缓存末尾之后的数据，缓存缺失时从 DEFAULT_START 全量补全
```

若 VPS 未装 uv / Python：可用 Hermes 自带工具链 `<HERMES_HOME>/tools/uv-*/uv` 与 `<HERMES_HOME>/tools/python-3.14*/bin/python`。

> 首次务必执行一次行情下载：`is_trading_day` 门控与目标权重都依赖 `data/cache` 内的交易日历与日线。

#### 步骤 3 · 项目 `.env`（`<PROJECT_DIR>/.env`，权限 600）

```dotenv
TUSHARE_TOKEN=<TUSHARE_TOKEN>
SYNC_ENABLED=true
CF_WORKER_BASE_URL=https://<WORKER_URL>
CF_WORKER_AUTH_TOKEN=<WORKER_AUTH_TOKEN>
# 以下仅 sync / 运维脚本使用，MCP 实盘链路可不填
CF_HMAC_KEY_ID=
CF_HMAC_SECRET=
CLOUDFLARE_ACCOUNT_ID=
CLOUDFLARE_API_TOKEN=
CF_D1_DATABASE_ID=<D1_DATABASE_ID>
```

#### 步骤 4 · MCP Server（systemd **用户级**）

创建 `~/.config/systemd/user/erc-mcp.service`：

```ini
[Unit]
Description=ERC Live MCP Server (SSE 127.0.0.1:8000)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=<PROJECT_DIR>
EnvironmentFile=<PROJECT_DIR>/.env
Environment=MCP_TRANSPORT=sse
Environment=MCP_HOST=127.0.0.1
Environment=MCP_PORT=8000
Environment=LIVE_CACHE_DIR=<PROJECT_DIR>/data/cache
Environment=LIVE_RUN_ID=live
ExecStart=<PROJECT_DIR>/.venv/bin/python -m mcp_server.server
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
loginctl enable-linger <VPS_USER>
systemctl --user daemon-reload
systemctl --user enable --now erc-mcp
systemctl --user status erc-mcp                                     # active
curl -s -o /dev/null -w %{http_code} http://127.0.0.1:8000/sse      # 期望 200
```

#### 步骤 5 · Hermes 安装与配置

1. 安装 Hermes（官方脚本 / git），确认 `hermes --version` 可用（PATH 无 `hermes` 时用 `~/.local/bin/hermes`）。
2. 编辑 `<HERMES_HOME>/config.yaml`（权限 600）：

```yaml
platforms:
  dingtalk:
    enabled: true
    home_channel:
      platform: dingtalk
      chat_id: <DINGTALK_CHAT_ID>
      name: <DINGTALK_CHAT_ID>
      user_id: <DINGTALK_USER_ID>
mcp_servers:
  erc:
    url: http://127.0.0.1:8000/sse
    enabled: true
```

3. 编辑 `<HERMES_HOME>/.env`（权限 600）：

```dotenv
DINGTALK_CLIENT_ID=<DINGTALK_CLIENT_ID>
DINGTALK_CLIENT_SECRET=<DINGTALK_CLIENT_SECRET>
DINGTALK_HOME_CHANNEL=<DINGTALK_CHAT_ID>
DINGTALK_HOME_CHANNEL_THREAD_ID=<DINGTALK_USER_ID>
DINGTALK_WEBHOOK_URL=<DINGTALK_WEBHOOK_URL>
DINGTALK_SECRET=<DINGTALK_SECRET>
```

> **密钥归属约定（重要）**：钉钉 webhook 与加签密钥**只放 `<HERMES_HOME>/.env`**，**不要**再写进 `config.yaml` 的 `platforms.dingtalk.extra`（避免两份重复）。适配器解析顺序为 `extra` 优先、`.env` 兜底（见步骤 6），故 `.env` 为权威来源。

#### 步骤 6 · 钉钉加签补丁（**必需**）

**背景**：加签的自定义机器人收到**未签名** POST 会返回 `errcode=310000`（`机器人发送签名不匹配`）。Hermes 的 DingTalk 适配器默认**不签名**，须打补丁。

补丁打在 **bundled** 适配器（运行时实际加载的就是它）：
`<HERMES_HOME>/hermes-agent/plugins/platforms/dingtalk/adapter.py`，函数 `_standalone_send`，在取得 `webhook_url` 之后、发起 POST 之前插入：

```python
    webhook_secret = (getattr(pconfig, "extra", {}) or {}).get("webhook_secret") or _get_scoped_secret("DINGTALK_SECRET", "")
    if webhook_secret:
        import base64, hashlib, hmac, time, urllib.parse
        timestamp = str(round(time.time() * 1000))
        string_to_sign = f"{timestamp}\n{webhook_secret}"
        digest = hmac.new(webhook_secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(digest))
        sep = "&" if "?" in webhook_url else "?"
        webhook_url = f"{webhook_url}{sep}timestamp={timestamp}&sign={sign}"
```

签名算法：`sign = urllib.parse.quote_plus(base64(HMAC_SHA256(secret, f"{timestamp}\n{secret}")))`，以 `&timestamp=..&sign=..` 追加到 webhook URL。

> ⚠️ **升级注意**：该补丁位于 **bundled** 目录，`hermes update` 会**覆盖**它；每次升级后须重新打补丁并重启 gateway（步骤 7）。建议向 Hermes 上游反馈加签能力。

#### 步骤 7 · Hermes Gateway（systemd **系统级**）

- 安装时通常已生成 `/etc/systemd/system/hermes-gateway.service`（`User=<VPS_USER>`、`HERMES_HOME=<HERMES_HOME>`、`Restart=always`、`ExecReload=kill -USR1 $MAINPID`）。
- 启用：`sudo systemctl enable --now hermes-gateway`

**无 root 重载（不中断 SSH）**：

```bash
pid=$(systemctl show -p MainPID --value hermes-gateway)
[ -n "$pid" ] && [ "$pid" != "0" ] && kill -USR1 "$pid"     # 优雅 drain → 退出码 75 → Restart=always 自动拉起
```

> ⚠️ 若 `MainPID` 取到 `0`，**切勿** `kill -USR1 0`（会向整个进程组发信号、可能断开 SSH）。有 root 时直接 `sudo systemctl reload hermes-gateway`。

#### 步骤 8 · 创建定时任务（Hermes cron）

`hermes cron create` 的 **schedule 为位置参数**，prompt 作为第二个位置参数：

```bash
hermes cron create "15 20 * * 1-5" "<阶段A prompt>" --name etf_stage_a_weights   --deliver dingtalk --workdir <PROJECT_DIR>
hermes cron create "30 11 * * 1-5" "<阶段B prompt>" --name etf_stage_b_reconcile --deliver dingtalk --workdir <PROJECT_DIR>
hermes cron create "1 13 * * 1-5"  "<阶段C prompt>" --name etf_stage_c_rebalance --deliver dingtalk --workdir <PROJECT_DIR>
```

> 创建后 `hermes cron list` 核对：**只应有 3 条 active**；若出现重复，用 `hermes cron remove <job_id>` 清理。三条 prompt 模板见 **§18.3**。

#### 步骤 9 · 建仓初始化

经 MCP 调用 `init_account`（§10.5）一次性建立实盘账户：
`init_account(initial_cash=<初始本金>, live_start=<建仓日 YYYY-MM-DD>)`
写库：`accounts`（cash/nav）与 `strategy_state`（`live_start`、`day_count=0`）；返回整手建仓草稿（**不自动写入持仓**，由人工下单后经 `update_positions` 回填）。

#### 步骤 10 · 验收清单

| 检查 | 命令 | 期望 |
|---|---|---|
| Worker 路由 | `curl -s -o /dev/null -w %{http_code} https://<WORKER_URL>/api/v1/strategy-state` | `401`（有鉴权即通） |
| MCP 服务 | `systemctl --user is-active erc-mcp` / `curl ... :8000/sse` | `active` / `200` |
| Gateway | `systemctl is-active hermes-gateway` | `active` |
| cron 调度 | `hermes cron status` | `Gateway is running`、`3 active job(s)` |
| cron 清单 | `hermes cron list` | 3 条 active |
| 钉钉推送 | `hermes send -t dingtalk --json "部署自检"` | `{"success": true, ...}` |

### 17.5 运维手册

| 操作 | 命令 |
|---|---|
| 重启 MCP | `systemctl --user restart erc-mcp` |
| 重启 Gateway | `sudo systemctl restart hermes-gateway`（或 `reload`） |
| Gateway 日志 | `journalctl -u hermes-gateway -f` |
| MCP 日志 | `journalctl --user -u erc-mcp -f` |
| 推送投递记录 | `<HERMES_HOME>/cron/deliveries.db`（表 `deliveries`：`status`/`error`） |
| cron 执行历史 | `hermes cron runs` / `hermes cron incidents` |
| 手动触发某任务 | `hermes cron run <job_id>`（paused 任务需先 `resume`） |
| 配置备份 | 备份 `<HERMES_HOME>/config.yaml`、`<HERMES_HOME>/.env`、`<PROJECT_DIR>/.env` |

### 17.6 安全

- 所有密钥仅存于 `<HERMES_HOME>/.env`、`<PROJECT_DIR>/.env`（权限 600）与 Worker Secret（`WORKER_AUTH_TOKEN`）；**不入源码、不入 `config.yaml`、不入库**。
- MCP 服务**只监听回环** `127.0.0.1`，不对外暴露端口。
- Worker 全部写接口要求 `Authorization: Bearer <WORKER_AUTH_TOKEN>`。
- 文档 / 仓库 / 日志中不得出现 IP、域名、账号、Token 明文（本设计文档即遵循此约定）。

---

## 18. 每日运行流程（生产时序）

### 18.1 时刻表

| 任务（cron name） | 时点（工作日） | cron | 动作 |
|---|---|---|---|
| `etf_stage_a_weights` | T-1 盘后 **20:15** | `15 20 * * 1-5` | 更新行情 → 计算目标权重 → 推送 |
| `etf_stage_b_reconcile` | T 日 **11:30** | `30 11 * * 1-5` | 复权事件 + 持仓快照 → 推送核对 |
| `etf_stage_c_rebalance` | T 日 **13:01** | `1 13 * * 1-5` | 实时价 → 计算是否调仓与买卖量 → 推送 |
| 人工下单 | T 日盘中（13:01 推送后） | — | 在券商软件按推送指令手工下单 |
| 用户回报 | T 日成交后 | — | 钉钉回复最新持仓 → Hermes 调 `update_positions` 更新账本 |

> 所有任务**仅工作日（1-5）**触发，按服务器本地时区（`Asia/Shanghai`）计时；任务内再用 `is_trading_day` **门控**，非交易日回复 `[SILENT]`（静默、不推送）。

### 18.2 流程与门控

```
20:15 阶段A ── 更新行情 → is_trading_day 门控 → get_target_weights → 推送「ETF目标权重｜盘后」
11:30 阶段B ── is_trading_day 门控 → get_corporate_actions → get_portfolio → 推送「ETF持仓核对｜T日11:30」
13:01 阶段C ── is_trading_day 门控 → compute_rebalance → 推送「ETF调仓指令｜T日13:01」
下单后     ── 用户钉钉回报 → Hermes 回显 get_portfolio → update_positions → 更新 D1（含 CASH）
```

与 §4 对应：阶段 A/B/C 即 §4 的 ①② / ①③④ / ④⑤，回报闭环即 §4 的 ⑥⑦。

### 18.3 三条 cron prompt（模板）

> 将 `<PROJECT_DIR>` 替换为项目绝对路径。三条 prompt 均含"**禁止新建或修改任何定时任务**"约束，避免 Agent 在运行中改动 cron。

**阶段 A（T-1 盘后 20:15）**

```text
【ETF每日任务-阶段A｜T-1盘后20:15】你是ETF调仓助手；本次是既有定时任务的执行，禁止新建或修改任何定时任务。第1步 更新行情：在终端执行命令 <PROJECT_DIR>/.venv/bin/python -m data.downloader --refresh --end $(date +%Y-%m-%d) 并等待其结束(工作目录已是项目根；--end 为必填，$(date +%Y-%m-%d) 由 shell 展开为今日日期)。若失败，请第一行输出 [CRON_FAILURE] 并用中文简述原因后结束。第2步 交易日门控：调用 erc 的 is_trading_day 工具(不传参数)。若 is_trading_day 为 false，说明今天非交易日，直接回复 [SILENT] 并结束；若为 true 或 null 则继续。第3步 计算权重：调用 erc 的 get_target_weights 工具(不传参数)。第4步 推送：用简短中文 Markdown 输出，标题为 ETF目标权重｜盘后，写明 as_of 与各标的代码、名称、目标权重百分比。整段输出即推送内容。
```

**阶段 B（T 日 11:30）**

```text
【ETF每日任务-阶段B｜T日11:30】你是ETF调仓助手；本次是既有定时任务的执行，禁止新建或修改任何定时任务。第1步 交易日门控：调用 erc 的 is_trading_day 工具(不传参数)。若为 false，直接回复 [SILENT] 并结束。第2步 复权事件：调用 erc 的 get_corporate_actions 工具(不传参数)。第3步 持仓快照：调用 erc 的 get_portfolio 工具(不传参数)。第4步 推送：用简短中文 Markdown 输出，标题为 ETF持仓核对｜T日11:30，列出 as_of、现金、各标的持仓数量与市值、总资产，以及当日复权事件(如有)。任一工具返回 ok 为 false 时如实转达错误，不得杜撰。
```

**阶段 C（T 日 13:01）**

```text
【ETF每日任务-阶段C｜T日13:01】你是ETF调仓助手；本次是既有定时任务的执行，禁止新建或修改任何定时任务。第1步 交易日门控：调用 erc 的 is_trading_day 工具(不传参数)。若为 false，直接回复 [SILENT] 并结束。第2步 计算调仓：调用 erc 的 compute_rebalance 工具(不传参数)。第3步 推送：用简短中文 Markdown 输出。标题为 ETF调仓指令｜T日13:01；无需调仓时说明当前无需调仓；需要调仓时逐条列出卖出与买入的标的、整手数量、预估金额与预估可用现金。若工具返回 ok 为 false，如实转达错误。
```

### 18.4 用户回报闭环

- 用户在钉钉回复持仓变更（自然语言，如"把 159915 改成 1500"）。
- Hermes 先 `get_portfolio` **回显**当前账本 → 用户确认 → 调 `update_positions` 更新 D1。
- 现金以伪标的 `CASH` 一并纳入（§11）；每次修改写入 `portfolio_edits` 审计（§7.2）。

### 18.5 静默与失败语义

- 非交易日（`is_trading_day=false`）：Agent 回复 `[SILENT]`，**不推送**。
- 阶段 A 行情更新失败：首行 `[CRON_FAILURE]` + 原因；失败通知按 `--failure-deliver` 走（默认随 `--deliver`）。
- 工具返回 `ok=false`：如实转达错误，**不得杜撰**（与 §12 一致）。

---

## 19. 术语表

| 术语 | 含义 |
|---|---|
| **ERC** | Equal Risk Contribution，等风险贡献。让每只资产对组合总风险的贡献相等，故低波动资产获得更高权重，区别于等权。 |
| **协方差收缩 λ=0.20** | `新协方差 = 0.8×样本协方差 + 0.2×对角矩阵`。把相关性（非对角）往 0 拉，降低样本噪声，使估计更稳健。 |
| **前复权价** | 消除分红/拆分造成的价格跳变后的价格；仅用于统计（收益率/协方差），**不用于撮合**。 |
| **day_count** | 从实盘账户建仓日 `live_start` 起、已经历的交易日数（首日=1），用于 20 日协方差更新节奏。由交易日历现算并落库。 |
| **ADV** | 本项目指过去 20 个交易日的**平均日成交额（元）**（严格为 Average Daily Turnover）。用于流动性上限：单笔调仓金额 ≤ `ADV × 10%`。 |
| **交易过滤门** | 停牌/涨跌停的可交易判定（`can_buy`/`can_sell`）。半自动下默认关闭，改由人工把关。 |
| **T-1 / T 日** | T-1=上一交易日（决策数据截止）；T=执行日。目标权重仅用 T-1 及之前数据，无前视。 |
| **INVEST_RATIO** | 目标总仓位比例（0.995），即留 0.5% 现金缓冲。 |
| **预估可用现金** | 半自动 A 模式下，按实时价假设卖单全部成交所得的现金，用于计算买单独依据（区别于回测的实际卖出后现金）。 |
| **复权因子（adj_factor）** | Tushare `fund_adj` 提供的每日复权比例，`close_adj = close × adj_factor`；**因子变化日即复权事件日**，用于判定分红/拆分（§3.5）。 |
| **企业行为 / 复权事件** | 分红（`dividend`，现金派现）与拆分（`split`，份额比例变化）。复权事件日未复权价会跳空，需修正份额/现金，否则产生假性盈亏（§3.5）。 |
