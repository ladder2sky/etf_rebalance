# 策略基准提取（阶段 0）

> 版本：V1.0 | 日期：2026-12-24
> 来源：`joinquant_erc_strategy.py`（聚宽 JoinQuant 原始回测代码，730 行）
> 目的：忠实提取原策略全部参数、算法、规则与 API 依赖，作为后续本地离线回测迁移的唯一基准。
> 纪律：本文件不改写策略代码、不优化参数、不猜测未知规则。差异与未知项集中列于第 16、17 节。

---

## 1. 策略概览

| 项 | 内容 |
|---|---|
| 类型 | ETF/LOF 多标的 **ERC 风险平价** + **±5% 阈值再平衡** |
| 固定资产 | `511260.XSHG` 国泰上证10年期国债ETF，固定权重 **20%**，**不参与 ERC** |
| 非债资产 | 7 只，用协方差矩阵做 ERC，权重缩放到剩余 **80%** |
| 协方差 | `static` / `dynamic` 开关，默认 **dynamic**（滚动 250 日，每 20 交易日更新） |
| 再平衡 | 任一标的目标权重偏离 **≥ 5%** 触发；先卖后买 |
| 交易过滤 | 停牌、有效涨跌停、100 份整手、20 日均成交额容量上限 |
| 现金缓冲 | 源码：目标总仓位 **99.5%**；卖出后按 **可用现金×0.99** 买入（**迁移口径：去掉 ×0.99**，见 §16 D2） |
| 下单接口 | 仅 `order_target(code, 股数)`，**不使用** `order_target_value` |
| 基准 | `000300.XSHG`；`use_real_price = True` |
| 日志 | 每交易日打印持仓/权重/资金诊断；**仅触发调仓时**打印买卖计划 |
| 状态 | 每日调仓独立执行，**不保留跨日调仓状态**，不依赖 `open_orders` |
| 回退 | 动态协方差更新失败时，明确回退**静态协方差 + 静态 ERC 权重** |

---

## 2. 参数表（全部，含默认值）

### 2.1 资产与权重

| 常量 | 值 | 说明 |
|---|---|---|
| `BOND` | `'511260.XSHG'` | 固定债券资产（国泰上证10年期国债ETF） |
| `BOND_WEIGHT` | `0.20` | 国债固定权重 20%，不参与 ERC |
| `NONBOND` | 见 §3 | 7 只 ERC 非债资产，共同分配剩余 80% |

### 2.2 再平衡与成本

| 常量 | 值 | 说明 |
|---|---|---|
| `REBAL_THRESHOLD` | `0.05` | 最大权重偏离触发阈值（账户总资产口径） |
| `COMMISSION` | `0.0003` | 佣金率（开/平仓均用此值） |
| `MIN_COMMISSION` | `5.0` | 最低佣金（元） |
| `SLIPPAGE` | `0.002` | 滑点（传入 `FixedSlippage`，量纲见 §14 与差异 D1） |
| `INVEST_RATIO` | `0.995` | 目标总仓位比例，现金缓冲 0.5% |

### 2.3 协方差

| 常量 | 值 | 说明 |
|---|---|---|
| `COV_MODE` | `'dynamic'` | `'static'` 或 `'dynamic'` |
| `COV_LOOKBACK` | `250` | 回看收益样本数（取价数量为 `250+1=251`） |
| `COV_MIN_OBS` | `120` | 最低有效样本数 |
| `COV_UPDATE_DAYS` | `20` | 动态协方差更新间隔（交易日） |
| `SHRINKAGE` | `0.20` | 收缩系数，向对角阵收缩 |

### 2.4 交易过滤

| 常量 | 值 | 说明 |
|---|---|---|
| `ENABLE_TRADE_FILTER` | `True` | 交易过滤总开关 |
| `ADV_LOOKBACK` | `20` | 日均成交额回看天数 |
| `MAX_TRADE_ADV_RATIO` | `0.10` | 单次交易相对 ADV 的容量上限 |

### 2.5 静态协方差常量

`VOL_NB`（7 只非债资产，训练集 2015–2022 年化波动率）：

| 序号 | 代码 | 名称 | `VOL_NB` |
|---|---|---|---|
| 0 | `518880.XSHG` | 黄金 | 0.130074 |
| 1 | `159985.XSHE` | 豆粕 | 0.213570 |
| 2 | `159941.XSHE` | 纳指 | 0.234574 |
| 3 | `159980.XSHE` | 有色 | 0.213395 |
| 4 | `159915.XSHE` | 创业板 | 0.347430 |
| 5 | `162719.XSHE` | 石油LOF | 0.349355 |
| 6 | `515220.XSHG` | 煤炭 | 0.382337 |

`CORR_NB`（7×7 相关系数矩阵，训练集 2015–2022，行/列顺序同 `VOL_NB`）：

| | 黄金 | 豆粕 | 纳指 | 有色 | 创业板 | 石油 | 煤炭 |
|---|---|---|---|---|---|---|---|
| 黄金 | 1.0000 | 0.0928 | -0.0471 | 0.1977 | -0.0068 | 0.0981 | 0.0899 |
| 豆粕 | 0.0928 | 1.0000 | 0.0607 | 0.2493 | 0.0248 | 0.2357 | 0.1676 |
| 纳指 | -0.0471 | 0.0607 | 1.0000 | 0.2823 | 0.3164 | 0.2602 | 0.1759 |
| 有色 | 0.1977 | 0.2493 | 0.2823 | 1.0000 | 0.2326 | 0.3908 | 0.3850 |
| 创业板 | -0.0068 | 0.0248 | 0.3164 | 0.2326 | 1.0000 | 0.1130 | 0.1871 |
| 石油 | 0.0981 | 0.2357 | 0.2602 | 0.3908 | 0.1130 | 1.0000 | 0.2463 |
| 煤炭 | 0.0899 | 0.1676 | 0.1759 | 0.3850 | 0.1871 | 0.2463 | 1.0000 |

---

## 3. 证券池

| 代码 | 名称 | 角色 |
|---|---|---|
| `511260.XSHG` | 国债 ETF | 固定权重 20%，**不参与 ERC** |
| `518880.XSHG` | 黄金 | ERC |
| `159985.XSHE` | 豆粕 | ERC |
| `159941.XSHE` | 纳指 | ERC |
| `159980.XSHE` | 有色 | ERC |
| `159915.XSHE` | 创业板 | ERC |
| `162719.XSHE` | 石油 LOF | ERC |
| `515220.XSHG` | 煤炭 | ERC |

> 代码与类别在源码中以模块级常量集中定义（`BOND` / `NONBOND`），无散落。

---

## 4. ERC 权重算法（`_erc_weights`）

输入：`cov`（n×n 协方差，此处 n=7，为 `list[list]` 或 ndarray `.tolist()`）。
输出：归一化权重列表（和 = 1）。

伪代码（**严格逐行等价**）：

```
n = len(cov)
w = [1.0/n] * n
for _ in range(100000):                 # 迭代上限 10 万次
    c = 0.0
    for i in range(n):
        s = 0.0
        for j in range(n):
            s += cov[i][j] * w[j]       # 使用当前（含本步已更新）w
        c += w[i] * s
    c = c / n                           # 组合方差 / n

    old = list(w)                       # 快照，用于收敛判断
    for i in range(n):
        a = cov[i][i]
        s = 0.0
        for j in range(n):
            s += cov[i][j] * w[j]
        b = s - a * w[i]                # 排除自身项
        w[i] = (-b + sqrt(b*b + 4.0*a*c)) / (2.0*a)   # 二次方程正根

    delta = max_i |w[i] - old[i]|
    if delta < 1e-15:                   # 收敛阈值
        break

return [x / sum(w) for x in w]          # 归一化
```

关键迁移约束：
1. **迭代上限 100000**、**收敛阈值 1e-15** 必须保留。
2. `c` 在更新 `w` **之前**基于旧 `w` 计算；`w[i]` 在 i 循环中**就地更新**（后续 i 使用已更新的 `w[j]`，j<i），属 Gauss-Seidel 式定点迭代。迁移时必须保持**同一更新顺序**，否则结果不同。
3. `b` 定义：`b = (Σ_j cov[i][j]*w[j]) - cov[i][i]*w[i]`，即排除自身方差项。
4. 分母用 `2*a`（a 为对角方差），取正根。
5. 末尾按 `sum(w)` 归一化。

---

## 5. 静态协方差（`_build_static_cov`）

```
STATIC_COV[i][j] = VOL_NB[i] * CORR_NB[i][j] * VOL_NB[j]
```

即由年化波动率与相关系数重构协方差矩阵。`initialize` 时构建，并据此计算初始权重 `W`。

---

## 6. 权重合成（`_cov_to_weights`）

```
w_nb = ERC(cov)                        # 7 维，和=1
weights = { BOND: BOND_WEIGHT }        # 0.20
for i in range(7):
    weights[NONBOND[i]] = (1 - BOND_WEIGHT) * w_nb[i]   # 0.80 * w_nb[i]
```

- 固定资产权重固定 `0.20`，不进入 ERC。
- 非债资产 ERC 权重缩放到 `0.80`。
- 权重合计 = 1.0。

---

## 7. 动态协方差（`update_cov_if_needed`）

触发方式：`run_daily(..., time='before_open')`，每交易日开盘前执行。

流程：

1. 若 `COV_MODE != 'dynamic'`，直接返回（使用静态）。
2. `day_count += 1`；当 `day_count == 1`（**回测第 1 个交易日立即更新**）或 `day_count % 20 == 0` 时执行更新；否则返回。
3. 对每只 `NONBOND` 取价：
   - `get_price(code, end_date=context.previous_date, count=COV_LOOKBACK+1=251, frequency='daily', fields=['close'], skip_paused=True, fq='pre', panel=False)`
   - 要求 `len(df) >= COV_MIN_OBS+1 = 121`，否则抛错。
4. 按列拼接（`pd.concat(axis=1)`）后 `dropna()`；要求对齐后 `len(px) >= 121`。
5. `ret = px.pct_change()`，将 ±inf 置 NaN 后 `dropna()`；要求 `len(ret) >= COV_MIN_OBS = 120`。
6. `cov = ret.cov().values * 252.0`（年化）。
7. 校验：全部有限；对角线方差 `> 0`。
8. 收缩（`SHRINKAGE = 0.20 > 0`）：`cov = (1-0.20)*cov + 0.20*diag(cov)`（向对角阵收缩）。
9. 计算新权重 `new_weights = _cov_to_weights(cov.tolist())`；校验所有值有限且 `>= 0`。
10. 成功：`W = new_weights`，`G['cov_source'] = 'dynamic'`。
11. **任一步失败**：`G['cov'] = STATIC_COV`，`W = _cov_to_weights(STATIC_COV)`，`G['cov_source'] = 'static_fallback'`，并记录 warning。

> 数据口径：使用 **前复权收盘价**（`fq='pre'`）计算收益率；`skip_paused=True` 跳过停牌。

---

## 8. 再平衡触发逻辑（`check_and_rebalance`，`10:15`）

1. `total = context.portfolio.total_value`；若 `<= 0` 跳过本日。
2. `get_current_data()`；打印每日诊断快照。
3. 计算最大偏离：

```
max_dev = 0
for code, target_weight in W.items():          # 含 BOND
    current_value = pos.value if 有持仓 else 0.0
    actual_weight = current_value / total      # 账户总资产口径
    dev = abs(actual_weight - target_weight * INVEST_RATIO)
    max_dev = max(max_dev, dev)
```

4. **触发条件**：`max_dev < REBAL_THRESHOLD (0.05)` → **不调仓**（打印"未达到阈值"并返回）；否则触发调仓。

> **权重偏离定义（关键）**：`|实际权重 − 目标权重×0.995|`，两者均为**账户总资产口径**。等价于「单只资产相对账户总资产的权重偏离 5 个百分点」，**不是**相对目标权重的 5%。
> 触发后对**全部资产**（含债券）重新计算目标并调仓，**并非**仅调偏离最大的那只。

---

## 9. 卖出执行（先卖）

触发后：

```
target_total = total * INVEST_RATIO
sell_orders = []
for code, target_weight in W.items():
    current_amount = pos.total_amount if 有持仓 else 0
    current_value  = pos.value       if 有持仓 else 0.0
    target_value   = target_total * target_weight

    if current_value <= target_value or current_amount <= 0:
        continue                                  # 未超配
    if ENABLE_TRADE_FILTER and not _can_sell(code, ...):
        continue                                  # 交易状态限制跳过
    capped_target = _liquidity_cap(code, target_value, current_value, ...)
    if capped_target >= current_value:
        continue                                  # 流动性未收紧
    price = _get_valid_price(code, d, context)
    target_amount = _target_amount(capped_target, price)
    if target_amount is None:
        continue                                  # 无有效价格
    qty = max(0, current_amount - target_amount)
    if qty <= 0:
        continue
    sell_orders.append((code, target_amount, qty, price, qty*price, capped_target))

# 逐笔提交 order_target(code, target_amount)
```

> `_order_target_by_value(code, capped_target, price, ctx)` 内部由 `capped_target` 与 `price` 重新计算 `target_amount`，与上式一致。

---

## 10. 买入执行（后买）

卖出提交后：

```
total        = context.portfolio.total_value          # 重新读取
target_total = total * INVEST_RATIO
available_cash = max(0.0, context.portfolio.available_cash)
spendable_cash = available_cash * 0.99                # ★ 额外 1% 现金折扣

buy_candidates = []
for code, target_weight in W.items():
    current_value = pos.value if 有持仓 else 0.0
    target_value  = target_total * target_weight
    if current_value >= target_value: continue        # 未低配
    has_buy_gap = True
    if ENABLE_TRADE_FILTER and not _can_buy(code, ...): continue
    capped_target = _liquidity_cap(code, target_value, current_value, ...)
    if capped_target > current_value:
        buy_candidates.append((code, current_value, capped_target))

raw_buy_need = Σ (capped_target - current_value)

if not buy_candidates: ...; return
if spendable_cash <= 1.0: ...; return

factor = 1.0
if raw_buy_need > spendable_cash:
    factor = spendable_cash / raw_buy_need              # 资金缩放系数

for code, current_value, capped_target in buy_candidates:
    scaled_target = current_value + (capped_target - current_value) * factor
    target_amount = _target_amount(scaled_target, price)
    qty = target_amount - current_amount
    if qty <= 0: continue
    # 提交 order_target(code, target_amount)
```

> 现金约束：先卖后买；买入总额受 `available_cash × 0.99` 约束，超出时按 `factor` **等比例缩放**所有买入目标；缩放后再**整手取整**。
> 注释说明：不把预计卖出金额直接加到现金，以聚宽当前 `available_cash` 为准；订单提交后即视为已执行，**不建立跨日等待状态**。

---

## 11. 目标数量与下单（`_order_target_by_value` / `_target_amount`）

```
if price is None or price <= 0 or not finite(price):
    return False                                    # 无有效价格跳过
if target_value <= 1e-6:
    target_amount = 0
else:
    target_amount = int(target_value / price / 100.0) * 100   # 截断至整手

if target_amount <= 0 and current_amount <= 0:
    return False                                    # 目标不足一手且无持仓 → 跳过

delta_amount = target_amount - current_amount
if delta_amount == 0:
    return False                                    # 已达目标，不下单

order = order_target(code, target_amount)           # 目标总持仓数量语义
```

关键规则：
- 目标份额 = `int(target_value / price / 100) * 100`（**向零截断 / 取整到 100 的整数倍**）。
- 目标不足一手且当前无持仓 → **不生成订单**。
- `delta == 0` → **不生成订单**；零数量订单不提交。
- 下单用 `order_target(code, target_amount)`（**目标总持股**），非 `order_target_value`。

---

## 12. 交易过滤

### 12.1 停牌 / 涨跌停（`_can_sell` / `_can_buy`）

```
d = 当前行情对象（无法获取 → 保守跳过）
paused = d.paused
if paused is None: 跳过（无法确认停牌状态）
if paused: 跳过（paused=True）

price = last_price or day_open
if price is None: 跳过（无当日有效价格）

# 卖出：
low_limit = d.low_limit
if low_limit is None: 跳过（无法确认跌停价）
if price <= low_limit: 跳过（跌停）

# 买入：
high_limit = d.high_limit
if high_limit is None: 跳过（无法确认涨停价）
if price >= high_limit: 跳过（涨停）
```

> 过滤只接受**当日行情价格**（`last_price` 优先，其次 `day_open`），**不使用昨收价**判断涨跌停。
> 无法确认状态时一律**保守不交易**。

### 12.2 流动性上限（`_liquidity_cap`）

```
if not ENABLE_TRADE_FILTER: return target_val
delta = target_val - cur_val
if |delta| < 1e-9: return target_val

adv = 过去 ADV_LOOKBACK(20) 日 'money'（成交额）均值
      # get_price(end_date=previous_date, count=20, fields=['money'], skip_paused=True, fq='pre')
if adv is None:
    log.warning(...); return cur_val                # 数据不可用 → 不扩大交易
max_delta = adv * MAX_TRADE_ADV_RATIO(0.10)
if |delta| > max_delta:
    截断到 cur_val ± max_delta（下限 0）
else:
    return target_val
```

> 成交额数据不可用时**不扩大交易**，退回当前值，以保留流动性约束。

---

## 13. 费用与估值

- `set_order_cost(OrderCost(open_tax=0, close_tax=0, open_commission=0.0003, close_commission=0.0003, min_commission=5.0), type='fund')`
  - 基金类型：**无印花税**；开/平仓佣金率均 0.0003；最低佣金 5 元。
- `set_slippage(FixedSlippage(0.002))`（量纲见差异 D1）。
- `set_option('use_real_price', True)`：交易使用**真实（未复权）价格**。
- 估值：`pos.value`（聚宽按最新价市值）；`portfolio.total_value`、`available_cash`。

---

## 14. 时序与调度

| 时点 | 动作 |
|---|---|
| `initialize` | 设置基准/成本/滑点；构建静态协方差；计算初始 `W`；注册两个 daily 任务 |
| `before_open`（每交易日） | `update_cov_if_needed`：按 1/20 日周期更新动态协方差，失败回退静态 |
| `10:15`（每交易日） | `check_and_rebalance`：打印诊断 → 判断偏离 → 先卖后买 |

- 每日独立执行；**无跨日订单状态机**；不依赖 `open_orders` 或订单回调。
- 首次动态更新发生在**回测第 1 个交易日**（`day_count==1`）。
- 空账户首日：各资产实际权重 0，`max_dev = max(target_weight*0.995)`（国债约 19.9%）≥ 5% → **首日必然触发建仓**。

---

## 15. 聚宽 API 依赖表

| API / 对象 | 用途 | 迁移映射（本地替代） |
|---|---|---|
| `from jqdata import *` | `Security` 等 | 自定义代码规范化函数 |
| `set_benchmark('000300.XSHG')` | 基准 | 报告基准配置 |
| `set_option('use_real_price', True)` | 真实价格 | 未复权行情成交 |
| `log.set_level('order', 'warning')` | 日志级别 | logging |
| `set_order_cost(OrderCost(...), type='fund')` | 费用 | Broker 费用模型 |
| `set_slippage(FixedSlippage(...))` | 滑点 | Broker 成交价模型（迁移按**比例 0.2%**，见 §16 D1） |
| `run_daily(func, time=...)` | 定时调度 | 回测主循环日度调度 |
| `get_price(code, ...)` | 历史行情 | `data/*` + Parquet |
| `get_current_data()` | 当日行情对象 | 当日行情快照 |
| `Security(code)` | 证券对象/键兼容 | 代码规范化 |
| `order_target(code, amount)` | 目标持仓下单 | Broker 模拟成交 |
| `context.portfolio.total_value` | 总资产 | Account |
| `context.portfolio.available_cash` | 可用资金 | Account |
| `context.portfolio.positions` | 持仓 | Position 表 |
| `context.previous_date` | 前一交易日 | 交易日历 |
| `context.current_dt` | 当前时间 | 回测时钟 |
| `log.info/warning/error` | 日志 | logging |

> 未使用：`order_target_value`、`order`、`run_weekly/monthly`、`group`、`set_universe`、`取消订单`相关接口。

---

## 16. 与技术规划书（TECHNICAL_PLAN.md）的差异清单

> 按规划书 §2.3 / §16.11 要求，逐项列出差异。**"迁移口径"列为用户 2026-12-24 确认的最终结论**，作为阶段 1+ 实现依据。

| 编号 | 类别 | 规划书表述 | 源代码事实 | 迁移口径（已确认） |
|---|---|---|---|---|
| **D1** | **成交模型（关键）** | §4：买入 `open*(1+0.002)`、卖出 `open*(1-0.002)`，即 **0.2% 比例滑点** | `set_slippage(FixedSlippage(0.002))`，为**固定价差滑点（元/股量纲）**，非比例 | **按比例 0.2%**：买入 `open×(1+0.002)`、卖出 `open×(1-0.002)`；**不采用**固定价差 |
| **D2** | 现金折扣（规划书缺项） | §13 只定义 `invest_ratio: 0.995` | 买入另有 `spendable_cash = available_cash * 0.99`（**额外 1% 折扣**） | **不叠加**：**移除** `×0.99`，买入现金约束以 `INVEST_RATIO=0.995` 为准 |
| **D3** | 协方差首更时点 | §3.2 "协方差更新间隔 20 个交易日" | `day_count==1` 时**第 1 个交易日立即更新**，此后每 20 日 | **忠实保留**：首交易日强制更新，且在**建仓前**完成 |
| **D4** | 回看口径 | §3.2 "动态协方差回看 250 个交易日" | 取价 `count=251` → **250 个收益率** | 采用（250 收益 / 251 价格） |
| **D5** | 决策/成交时点 | §4：T-1 决策、T 日开盘成交 | 源码在 **10:15** 检查、按当时市价成交 | 按规划书：T-1 决策、T 日开盘价成交；差异需在迁移报告分类标注 |
| **D6** | 参考价口径 | §9.3 用开盘价计算目标数量 | `_get_valid_price`：`last_price`→`day_open`→昨收(`fq='pre'`) | **统一用当日开盘价**；暂**不做昨收兜底**，视实际情况再定 |
| **D7** | 估值口径 | §12 收盘价估值 | 10:15 用 `pos.value`（最新价） | 按规划书：T 日**收盘价估值** |
| **D8** | 交易过滤价 | §9.3 列 `LIMIT_UP/DOWN` | 用 `last_price/day_open` 与 `low/high_limit` 比较，无复权说明 | **以 Tushare 为准**；先核实数据源是原始价还是前复权价，必要时转前复权 |
| **D9** | 基准 | 未提及 | `set_benchmark('000300.XSHG')` | **以源码为准**：基准 `000300.XSHG` |
| **D10** | 每日日志 | §3.3 "未触发时不打印理论买卖计划" | 每交易日仍打印**诊断快照**；仅触发时打印**买卖计划** | 一致；保留诊断日志并区分于买卖计划 |
| **D11** | 费用类型 | §9.3 佣金/最低佣金 | `type='fund'`，无印花税 | 采用：基金类型、**无印花税** |
| **D12** | 动态失败回退 | §3.3 "保留原策略样本不足处理" | 具体为**回退静态协方差 + 静态 ERC 权重** | 一致；保留回退行为 |
| **D13** | 首日建仓 | 未明确 | 空账户首日 `max_dev≈19.9%` → **必然触发建仓** | **确认**：首交易日必然建仓，且协方差首更在建仓前 |

---

## 17. 已确认结论（用户 2026-12-24）

> 阶段 0 全部待确认问题已答复，作为阶段 1+ 实现依据。

| # | 问题 | 结论 |
|---|---|---|
| 1 | **D1 滑点口径（关键）** | 按**比例 0.2%**：买入 `open×(1+0.002)`、卖出 `open×(1-0.002)`；不采用固定价差 |
| 2 | **D2 买入现金折扣** | **不叠加**；以 `INVEST_RATIO=0.995` 为准，**移除** `available_cash×0.99` |
| 3 | 静态协方差参数 | 采用**源码口径**（`VOL_NB`/`CORR_NB` 常量，源自 2015–2022 训练集）；不需额外说明 |
| 4 | **D3 动态协方差首更** | **忠实保留** `day_count==1` 首交易日强制更新；首日建仓前完成 |
| 5 | **D6 参考价兜底** | **统一用当日开盘价**；暂**不实现**昨收兜底，视实际情况再定 |
| 6 | **D8 涨跌停/停复牌** | 以 **Tushare** 为准；需核实数据源为原始价还是前复权价，必要时**转换前复权** |
| 7 | 分红/拆分 | 转换为**前复权价格**处理 |
| 8 | **D13 首日建仓** | 确认：空账户首交易日必然建仓 |
| 9 | T+0/T+1 可卖数量 | 同源码：回测场景下**卖出即成交**，不区分可卖数量 |
| 10 | 成交价 vs 基准价 | **分开记录**，便于还原实际模拟成交成本 |
| 11 | **D9 基准** | 以源码为准：`000300.XSHG` |
| 12 | 资金缩放顺序 | 确认：`现金约束 → 等比例 factor 缩放 → 整手截断`；其中现金约束**去掉 ×0.99**，由 `INVEST_RATIO` 控制 |

---

## 18. 下一步

阶段 0 交付物（本文件、参数表、API 依赖表、差异清单、已确认结论）完成，第 16/17 节差异已由用户确认。
**下一步进入阶段 1**：本地账户与模拟 Broker（账户、持仓、交易模型、模拟成交、本地 SQLite 与单元测试）。
本阶段未改写任何策略代码。
