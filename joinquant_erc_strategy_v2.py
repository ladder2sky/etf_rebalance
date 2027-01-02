# -*- coding: utf-8 -*-
"""
聚宽(JoinQuant)策略 v2：
ETF/LOF 多标的 ERC 风险平价 + ±5% 阈值再平衡

v2 修复说明：
    - 修复动态协方差“列序错配”缺陷。原 v1 中 `pd.concat(closes, axis=1)`
      在 pandas(<3.0) 下会对 dict 键排序，使价格面板列序变为代码字典序；
      而 `_cov_to_weights` 按 NONBOND 定义顺序回填 ERC 权重，导致各标的
      持仓权重发生错位（实测最大偏差可达 ~13pp）。
    - v2 在构造价格面板后显式重排列为 NONBOND 定义顺序（reindex columns），
      并断言列序，确保协方差矩阵的行列与权重映射严格一致。
    - 除上述修复外，其余逻辑（ERC、静态协方差、再平衡、交易过滤、
      费用/滑点、现金缓冲）与 v1 完全一致，未做任何策略口径改动。

说明：
    - 国债 511260 固定权重 20%，不参与 ERC；
    - 其余 7 只非债资产用协方差矩阵做 ERC，再缩放到 80%；
    - 协方差支持 static / dynamic 开关：
        COV_MODE = 'static'  : 使用 VOL_NB / CORR_NB 常量
        COV_MODE = 'dynamic' : 滚动 250 日收益率协方差，每 20 个交易日更新
    - 再平衡规则：任一标的目标权重偏离 >= 5% 触发；
    - 交易过滤：停牌、有效涨跌停、100 份整手、20 日均成交额容量上限；
    - 现金缓冲：目标总仓位 99.5%，先提交卖单，再按账户实际可用现金买入；
    - 下单只使用 order_target(code, 股数)，不使用 order_target_value；\n    - 每个交易日打印持仓、权重和资金诊断；仅触发调仓时打印买卖计划；\n    - 每日调仓独立执行，不保留跨日调仓状态，不依赖 open_orders。
    - 动态协方差更新失败时，明确回退静态协方差和静态 ERC 权重。
"""

from jqdata import *
import pandas as pd
import numpy as np


# ============================ 策略参数 ============================
BOND = '511260.XSHG'          # 国泰上证10年期国债ETF
BOND_WEIGHT = 0.20            # 国债固定 20%，不参与 ERC

NONBOND = ['518880.XSHG',     # 黄金
           '159985.XSHE',     # 豆粕
           '159941.XSHE',     # 纳指
           '159980.XSHE',     # 有色
           '159915.XSHE',     # 创业板
           '162719.XSHE',     # 石油LOF
           '515220.XSHG']     # 煤炭

# 静态模式：训练集(2015–2022)年化波动率
VOL_NB = [0.130074,
          0.213570,
          0.234574,
          0.213395,
          0.347430,
          0.349355,
          0.382337]

# 静态模式：训练集(2015–2022)相关系数
CORR_NB = [
    [1.0000,  0.0928, -0.0471,  0.1977, -0.0068,  0.0981,  0.0899],
    [0.0928,  1.0000,  0.0607,  0.2493,  0.0248,  0.2357,  0.1676],
    [-0.0471, 0.0607,  1.0000,  0.2823,  0.3164,  0.2602,  0.1759],
    [0.1977,  0.2493,  0.2823,  1.0000,  0.2326,  0.3908,  0.3850],
    [-0.0068, 0.0248,  0.3164,  0.2326,  1.0000,  0.1130,  0.1871],
    [0.0981,  0.2357,  0.2602,  0.3908,  0.1130,  1.0000,  0.2463],
    [0.0899,  0.1676,  0.1759,  0.3850,  0.1871,  0.2463,  1.0000],
]

# 再平衡与成本
REBAL_THRESHOLD = 0.05
COMMISSION = 0.0003
MIN_COMMISSION = 5.0
SLIPPAGE = 0.002
INVEST_RATIO = 0.995

# 协方差开关
COV_MODE = 'dynamic'          # 'static' 或 'dynamic'
COV_LOOKBACK = 250
COV_MIN_OBS = 120
COV_UPDATE_DAYS = 20
SHRINKAGE = 0.20

# 交易过滤
ENABLE_TRADE_FILTER = True
ADV_LOOKBACK = 20
MAX_TRADE_ADV_RATIO = 0.10


# ============================ 全局状态 ============================
W = {}
STATIC_COV = None
G = {}


# ============================ 工具函数 ============================
def _get_position(context, code):
    positions = context.portfolio.positions
    if code in positions:
        return positions[code]
    return None


def _get_current_data_item(current_data, code):
    """兼容不同聚宽版本 get_current_data() 的键格式。"""
    if current_data is None:
        return None

    try:
        d = current_data.get(code)
        if d is not None:
            return d
    except Exception:
        pass

    try:
        sec = Security(code)
        d = current_data.get(sec)
        if d is not None:
            return d
    except Exception:
        pass

    try:
        return current_data[code]
    except Exception:
        pass

    return None


def _diag_current_data_once(current_data):
    if G.get('diag_printed', False):
        return
    G['diag_printed'] = True
    try:
        keys = list(current_data.keys())
        sample = [(repr(k), type(k).__name__) for k in keys[:8]]
        log.info('current_data keys 样本: %s' % sample)
    except Exception as e:
        log.info('current_data keys 读取失败: %s' % str(e))


def _to_float(v):
    """将行情字段转换为有效正数；拒绝 NaN、无穷大和非正数。"""
    try:
        x = float(v)
        if np.isfinite(x) and x > 0:
            return x
    except Exception:
        pass
    return None


def _get_valid_price(code, d, context):
    """
    获取用于估算目标份额的参考价格。
    优先级：最新价 -> 当日开盘价 -> 前一交易日收盘价。
    每个候选价格都必须是有限且大于 0 的数值。
    注意：昨收仅作为行情字段异常时的兜底，并不代表当前可成交价格。
    """
    if d is not None:
        p = _to_float(getattr(d, 'last_price', None))
        if p is not None:
            return p

        p = _to_float(getattr(d, 'day_open', None))
        if p is not None:
            return p

    try:
        df = get_price(code,
                       end_date=context.previous_date,
                       count=1,
                       frequency='daily',
                       fields=['close'],
                       skip_paused=True,
                       fq='pre',
                       panel=False)
        if df is not None and len(df) > 0:
            if isinstance(df, pd.DataFrame) and 'close' in df.columns:
                p = _to_float(df['close'].iloc[-1])
            elif isinstance(df, pd.DataFrame):
                p = _to_float(df.iloc[-1, 0])
            else:
                p = _to_float(df)
            if p is not None:
                return p
    except Exception as e:
        log.warning('获取昨收价格失败 %s: %s' % (code, str(e)))

    return None


def _can_sell(code, current_data, context):
    """行情状态无法确认时采取保守策略：不卖出。"""
    d = _get_current_data_item(current_data, code)
    if d is None:
        log.warning('跳过卖出 %s：无法获取当前行情对象' % code)
        _diag_current_data_once(current_data)
        return False

    paused = getattr(d, 'paused', None)
    if paused is None:
        log.warning('跳过卖出 %s：无法确认停牌状态' % code)
        return False
    if paused:
        log.info('跳过卖出原因 %s: paused=True' % code)
        return False

    # 交易过滤只接受当日行情价格，不使用昨收价判断是否跌停。
    price = (_to_float(getattr(d, 'last_price', None)) or
             _to_float(getattr(d, 'day_open', None)))
    low_limit = _to_float(getattr(d, 'low_limit', None))
    if price is None:
        log.warning('跳过卖出 %s：无法获取当日有效价格' % code)
        return False
    if low_limit is None:
        log.warning('跳过卖出 %s：无法确认跌停价' % code)
        return False
    if price <= low_limit:
        log.info('跳过卖出原因 %s: 跌停 price=%s low_limit=%s' %
                 (code, price, low_limit))
        return False
    return True


def _can_buy(code, current_data, context):
    """行情状态无法确认时采取保守策略：不买入。"""
    d = _get_current_data_item(current_data, code)
    if d is None:
        log.warning('跳过买入 %s：无法获取当前行情对象' % code)
        _diag_current_data_once(current_data)
        return False

    paused = getattr(d, 'paused', None)
    if paused is None:
        log.warning('跳过买入 %s：无法确认停牌状态' % code)
        return False
    if paused:
        log.info('跳过买入原因 %s: paused=True' % code)
        return False

    # 交易过滤只接受当日行情价格，不使用昨收价判断是否涨停。
    price = (_to_float(getattr(d, 'last_price', None)) or
             _to_float(getattr(d, 'day_open', None)))
    high_limit = _to_float(getattr(d, 'high_limit', None))
    if price is None:
        log.warning('跳过买入 %s：无法获取当日有效价格' % code)
        return False
    if high_limit is None:
        log.warning('跳过买入 %s：无法确认涨停价' % code)
        return False
    if price >= high_limit:
        log.info('跳过买入原因 %s: 涨停 price=%s high_limit=%s' %
                 (code, price, high_limit))
        return False
    return True


def _get_adv(code, context):
    try:
        df = get_price(code,
                       end_date=context.previous_date,
                       count=ADV_LOOKBACK,
                       frequency='daily',
                       fields=['money'],
                       skip_paused=True,
                       fq='pre',
                       panel=False)
        if df is None or len(df) == 0:
            return None
        if isinstance(df, pd.DataFrame) and 'money' in df.columns:
            val = float(df['money'].mean())
        elif isinstance(df, pd.DataFrame):
            val = float(df.iloc[:, 0].mean())
        else:
            val = float(df)
        if val > 0 and not np.isnan(val):
            return val
        return None
    except Exception:
        return None


def _liquidity_cap(code, target_val, cur_val, context):
    """成交额数据不可用时不扩大交易，避免失去流动性约束。"""
    if not ENABLE_TRADE_FILTER:
        return target_val

    delta = target_val - cur_val
    if abs(delta) < 1e-9:
        return target_val

    adv = _get_adv(code, context)
    if adv is None:
        log.warning('跳过交易调整 %s：无法获取过去%d日平均成交额' %
                    (code, ADV_LOOKBACK))
        return cur_val

    max_delta = adv * MAX_TRADE_ADV_RATIO
    if abs(delta) > max_delta:
        if delta > 0:
            capped = cur_val + max_delta
        else:
            capped = max(0.0, cur_val - max_delta)
        log.info('流动性限额 %s: 原目标=%.2f 限制后目标=%.2f 日均成交额=%.2f' %
                 (code, target_val, capped, adv))
        return capped
    return target_val


def _order_debug_info(order):
    """只读取并记录订单对象的常见字段，不改变订单处理逻辑。"""
    if order is None:
        return 'order=None'
    fields = ['id', 'order_id', 'status', 'filled', 'amount', 'price',
              'avg_cost', 'security', 'add_time', 'is_buy']
    parts = []
    for name in fields:
        try:
            value = getattr(order, name, None)
            if value is not None:
                parts.append('%s=%s' % (name, value))
        except Exception:
            pass
    return ', '.join(parts) if parts else '订单对象无可读取的常见状态字段(type=%s)' % type(order).__name__


def _order_target_by_value(code, target_value, price, context):
    """根据目标市值计算目标份额并下单；返回是否成功创建订单。"""
    pos = _get_position(context, code)
    current_amount = int(pos.total_amount) if pos is not None else 0

    if price is None or price <= 0 or not np.isfinite(price):
        log.warning('无法获取有效价格，跳过下单: %s target=%.2f price=%s' %
                    (code, target_value, str(price)))
        return False

    if target_value <= 1e-6:
        target_amount = 0
    else:
        target_amount = int(target_value / price / 100.0) * 100

    # 目标不足一手时，如果已有持仓则目标股数为0，避免残留无法调整的持仓。
    if target_amount <= 0 and current_amount <= 0:
        log.info('目标金额不足100份，跳过下单: %s target=%.2f price=%.4f' %
                 (code, target_value, price))
        return False

    delta_amount = target_amount - current_amount
    log.info('下单诊断: %s 当前持仓=%d 目标金额=%.2f 参考价格=%.4f '
             '目标股数=%d 调整数量=%d' %
             (code, current_amount, target_value, price, target_amount, delta_amount))

    if delta_amount == 0:
        log.info('无需交易: %s 当前持仓已达到目标数量=%d' %
                 (code, current_amount))
        return False

    try:
        order = order_target(code, target_amount)
        if order is None:
            log.warning('订单未创建或未返回订单对象: %s target_amount=%d' %
                        (code, target_amount))
            return False
        log.info('订单已提交: %s 当前=%d 目标=%d 调整=%d | %s' %
                 (code, current_amount, target_amount, delta_amount,
                  _order_debug_info(order)))
        return True
    except Exception as e:
        log.error('下单异常: %s 当前=%d 目标=%d 调整=%d 错误=%s' %
                  (code, current_amount, target_amount, delta_amount, str(e)))
        return False


def _target_amount(target_value, price):
    """按100份整手规则计算目标份额，仅用于诊断和计划展示。"""
    if price is None or price <= 0 or not np.isfinite(price):
        return None
    if target_value <= 1e-6:
        return 0
    return int(target_value / price / 100.0) * 100


# ============================ ERC ============================
def _erc_weights(cov):
    n = len(cov)
    w = [1.0 / n] * n

    for _ in range(100000):
        c = 0.0
        for i in range(n):
            s = 0.0
            for j in range(n):
                s += cov[i][j] * w[j]
            c += w[i] * s
        c = c / n

        old = list(w)
        for i in range(n):
            a = cov[i][i]
            s = 0.0
            for j in range(n):
                s += cov[i][j] * w[j]
            b = s - a * w[i]
            w[i] = (-b + (b * b + 4.0 * a * c) ** 0.5) / (2.0 * a)

        delta = 0.0
        for i in range(n):
            d = w[i] - old[i]
            if d < 0:
                d = -d
            if d > delta:
                delta = d
        if delta < 1e-15:
            break

    s = sum(w)
    return [x / s for x in w]


def _build_static_cov():
    n = len(NONBOND)
    cov = []
    for i in range(n):
        row = []
        for j in range(n):
            row.append(VOL_NB[i] * CORR_NB[i][j] * VOL_NB[j])
        cov.append(row)
    return cov


def _cov_to_weights(cov):
    """
    把协方差矩阵转成目标权重。

    注意：cov 的行列顺序必须与 NONBOND 定义顺序严格一致，
    否则 w_nb[i] 会被错误地赋给 NONBOND[i]（v1 列序错配缺陷的根源）。
    """
    assert len(cov) == len(NONBOND), \
        '协方差维度(%d)与 NONBOND 数量(%d)不一致' % (len(cov), len(NONBOND))
    w_nb = _erc_weights(cov)
    weights = {BOND: BOND_WEIGHT}
    for i in range(len(NONBOND)):
        weights[NONBOND[i]] = (1.0 - BOND_WEIGHT) * w_nb[i]
    return weights


# ============================ 初始化 ============================
def initialize(context):
    set_benchmark('000300.XSHG')
    set_option('use_real_price', True)
    log.set_level('order', 'warning')  # 改为 warning，不要用 error

    set_order_cost(OrderCost(open_tax=0, close_tax=0,
                             open_commission=COMMISSION,
                             close_commission=COMMISSION,
                             min_commission=MIN_COMMISSION), type='fund')
    set_slippage(FixedSlippage(SLIPPAGE))

    global W, STATIC_COV, G
    STATIC_COV = _build_static_cov()
    G = {
        'day_count': 0,
        'cov': STATIC_COV,
        'diag_printed': False,
    }
    W = _cov_to_weights(STATIC_COV)

    run_daily(update_cov_if_needed, time='before_open')
    run_daily(check_and_rebalance, time='13:00')


# ============================ 动态协方差 ============================
def update_cov_if_needed(context):
    """按周期更新动态协方差；任何更新失败均明确回退静态 ERC 权重。"""
    global W

    if COV_MODE != 'dynamic':
        return

    G['day_count'] = G.get('day_count', 0) + 1
    if G['day_count'] != 1 and G['day_count'] % COV_UPDATE_DAYS != 0:
        return

    try:
        closes = {}
        for code in NONBOND:
            df = get_price(code,
                           end_date=context.previous_date,
                           count=COV_LOOKBACK + 1,
                           frequency='daily',
                           fields=['close'],
                           skip_paused=True,
                           fq='pre',
                           panel=False)
            if df is None or len(df) < COV_MIN_OBS + 1:
                raise ValueError('动态协方差数据不足: %s' % code)
            if isinstance(df, pd.DataFrame) and 'close' in df.columns:
                series = df['close']
            elif isinstance(df, pd.DataFrame) and df.shape[1] >= 1:
                series = df.iloc[:, 0]
            else:
                raise ValueError('动态协方差数据格式异常: %s' % code)
            closes[code] = pd.to_numeric(series, errors='coerce')

        # 【v2 修复】显式按 NONBOND 定义顺序重排列。
        # pd.concat(dict, axis=1) 在 pandas(<3.0) 下会按键排序，
        # 使列序变为代码字典序，与 _cov_to_weights 的 NONBOND 顺序回填错位。
        px = pd.concat(closes, axis=1).reindex(columns=NONBOND).dropna()
        assert list(px.columns) == NONBOND, \
            '价格面板列序与 NONBOND 不一致: %s' % list(px.columns)
        if len(px) < COV_MIN_OBS + 1:
            raise ValueError('价格对齐后观测不足: %d' % len(px))

        ret = px.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
        if len(ret) < COV_MIN_OBS:
            raise ValueError('收益率有效样本不足: %d' % len(ret))

        cov = ret.cov().values * 252.0
        if not np.all(np.isfinite(cov)):
            raise ValueError('协方差矩阵包含非有限数值')
        if np.any(np.diag(cov) <= 0):
            raise ValueError('协方差矩阵存在非正方差')

        if SHRINKAGE > 0:
            diag = np.diag(np.diag(cov))
            cov = (1.0 - SHRINKAGE) * cov + SHRINKAGE * diag

        cov_list = cov.tolist()
        new_weights = _cov_to_weights(cov_list)
        if not all(np.isfinite(v) and v >= 0 for v in new_weights.values()):
            raise ValueError('ERC 权重计算结果异常')

        W = new_weights
        G['cov'] = cov_list
        G['cov_source'] = 'dynamic'
        log.info('动态ERC协方差更新成功，样本数=%d' % len(ret))

    except Exception as e:
        G['cov'] = STATIC_COV
        W = _cov_to_weights(STATIC_COV)
        G['cov_source'] = 'static_fallback'
        log.warning('动态协方差更新失败，已回退静态协方差及静态ERC权重: %s' % str(e))


# ============================ 每日持仓诊断与再平衡 ============================
def _log_daily_snapshot(context, current_data):
    """每个交易日打印账户、持仓、实际权重和目标权重，不生成买卖计划。"""
    total = float(context.portfolio.total_value)
    available_cash = float(context.portfolio.available_cash)
    target_total = total * INVEST_RATIO

    log.info('========== [每日诊断] %s ==========' % str(context.current_dt))
    log.info('[账户] 总资产=%.2f 可用资金=%.2f 目标投资资产=%.2f 现金缓冲目标=%.2f' %
             (total, available_cash, target_total, total - target_total))

    for code, target_weight in W.items():
        pos = _get_position(context, code)
        current_amount = int(pos.total_amount) if pos is not None else 0
        current_value = float(pos.value) if pos is not None else 0.0
        actual_weight = current_value / total if total > 0 else 0.0
        target_value = target_total * target_weight
        account_target_weight = target_weight * INVEST_RATIO

        log.info('[持仓权重] %s 持仓数量=%d 持仓市值=%.2f 实际权重=%.4f%% '
                 '目标权重(账户口径)=%.4f%% ERC配置权重=%.4f%% '
                 '目标市值=%.2f 偏离=%.4f%%' %
                 (code, current_amount, current_value, actual_weight * 100.0,
                  account_target_weight * 100.0, target_weight * 100.0,
                  target_value, (actual_weight - account_target_weight) * 100.0))

    return total, available_cash

def check_and_rebalance(context):
    """
    每个交易日独立执行：
    1. 打印账户、持仓、实际权重和目标权重；
    2. 检查5%权重偏离阈值；
    3. 触发时先提交卖出订单；
    4. 重新读取账户可用资金，再按现金约束提交买入订单；
    5. 不保存跨交易日调仓状态，不依赖订单回报回调或 open_orders。
    """
    global W

    total = float(context.portfolio.total_value)
    if total <= 0:
        log.warning('[每日诊断] 总资产非正，跳过本日调仓')
        return

    current_data = get_current_data()
    _log_daily_snapshot(context, current_data)

    max_dev = 0.0
    for code, target_weight in W.items():
        pos = _get_position(context, code)
        current_value = float(pos.value) if pos is not None else 0.0
        actual_weight = current_value / total
        # target_weight 是投资组合内部权重；乘 INVEST_RATIO 后才是账户总资产口径权重。
        dev = abs(actual_weight - target_weight * INVEST_RATIO)
        if dev > max_dev:
            max_dev = dev

    log.info('[再平衡判断] 最大权重偏离=%.4f%% 触发阈值=%.4f%%' %
             (max_dev * 100.0, REBAL_THRESHOLD * 100.0))

    if max_dev < REBAL_THRESHOLD:
        log.info('[再平衡判断] 未达到阈值，本日不下单')
        return

    log.info('[再平衡判断] 触发调仓，开始计算实际可执行订单')

    # ---------- 第一步：计算并执行卖出 ----------
    target_total = total * INVEST_RATIO
    sell_orders = []

    for code, target_weight in W.items():
        pos = _get_position(context, code)
        current_amount = int(pos.total_amount) if pos is not None else 0
        current_value = float(pos.value) if pos is not None else 0.0
        target_value = target_total * target_weight

        if current_value <= target_value or current_amount <= 0:
            continue

        if ENABLE_TRADE_FILTER and not _can_sell(code, current_data, context):
            log.info('[实际卖出计划] %s 因交易状态限制，本日跳过' % code)
            continue

        capped_target = _liquidity_cap(code, target_value, current_value, context)
        if capped_target >= current_value:
            continue

        d = _get_current_data_item(current_data, code)
        price = _get_valid_price(code, d, context)
        target_amount = _target_amount(capped_target, price)
        if target_amount is None:
            log.warning('[实际卖出计划] %s 无有效价格，跳过' % code)
            continue

        qty = max(0, current_amount - target_amount)
        if qty <= 0:
            continue

        sell_orders.append((code, target_amount, qty, price, qty * price,
                            capped_target))

    if sell_orders:
        log.info('[实际卖出计划] 共%d笔' % len(sell_orders))
        for code, target_amount, qty, price, amount, target_value in sell_orders:
            log.info('[实际卖出计划] %s 卖出数量=%d 单价=%.4f 预计金额=%.2f '
                     '目标剩余数量=%d' %
                     (code, qty, price, amount, target_amount))
    else:
        log.info('[实际卖出计划] 无可执行卖单')

    sell_submitted = 0
    for code, target_amount, qty, price, amount, target_value in sell_orders:
        if _order_target_by_value(code, target_value, price, context):
            sell_submitted += 1

    log.info('[卖出执行结果] 计划=%d笔 成功提交=%d笔' %
             (len(sell_orders), sell_submitted))

    # 不把预计卖出金额直接加到现金中；以聚宽账户当前 available_cash 为准。
    # 按用户当前回测环境的撮合设定，订单提交后即按已执行处理，不建立跨日等待状态。
    total = float(context.portfolio.total_value)
    target_total = total * INVEST_RATIO
    available_cash = max(0.0, float(context.portfolio.available_cash))
    spendable_cash = available_cash * 0.99

    # ---------- 第二步：根据最新持仓和可用现金计算买入 ----------
    buy_candidates = []
    has_buy_gap = False

    for code, target_weight in W.items():
        pos = _get_position(context, code)
        current_value = float(pos.value) if pos is not None else 0.0
        target_value = target_total * target_weight

        if current_value >= target_value:
            continue

        has_buy_gap = True
        if ENABLE_TRADE_FILTER and not _can_buy(code, current_data, context):
            log.info('[实际买入计划] %s 因交易状态限制，本日跳过' % code)
            continue

        capped_target = _liquidity_cap(code, target_value, current_value, context)
        if capped_target > current_value:
            buy_candidates.append((code, current_value, capped_target))

    raw_buy_need = sum(capped - current_value
                       for _, current_value, capped in buy_candidates)

    log.info('[买入资金诊断] 总资产=%.2f 可用资金=%.2f 可支配资金=%.2f '
             '原始买入缺口=%.2f' %
             (total, available_cash, spendable_cash, raw_buy_need))

    if not buy_candidates:
        if has_buy_gap:
            log.info('[买入执行结果] 存在低配资产，但均受交易状态或流动性限制')
        else:
            log.info('[买入执行结果] 无低配资产')
        log.info('========== [每日诊断结束] ==========')
        return

    if spendable_cash <= 1.0:
        log.info('[买入执行结果] 可用资金不足，不提交买单')
        log.info('========== [每日诊断结束] ==========')
        return

    factor = 1.0
    if raw_buy_need > spendable_cash:
        factor = spendable_cash / raw_buy_need

    scaled_buys = []
    for code, current_value, capped_target in buy_candidates:
        scaled_target = current_value + (capped_target - current_value) * factor
        pos = _get_position(context, code)
        current_amount = int(pos.total_amount) if pos is not None else 0
        d = _get_current_data_item(current_data, code)
        price = _get_valid_price(code, d, context)
        target_amount = _target_amount(scaled_target, price)

        if target_amount is None:
            log.warning('[实际买入计划] %s 无有效价格，跳过' % code)
            continue

        qty = target_amount - current_amount
        if qty <= 0:
            continue

        scaled_buys.append((code, scaled_target, target_amount, qty,
                            price, qty * price))

    log.info('[买入资金缩放] 缩放系数=%.6f' % factor)

    if scaled_buys:
        log.info('[实际买入计划] 共%d笔' % len(scaled_buys))
        for code, target_value, target_amount, qty, price, amount in scaled_buys:
            log.info('[实际买入计划] %s 买入数量=%d 单价=%.4f 预计金额=%.2f '
                     '目标持仓数量=%d' %
                     (code, qty, price, amount, target_amount))
    else:
        log.info('[实际买入计划] 现金缩放及整手取整后无有效买单')

    buy_submitted = 0
    for code, target_value, target_amount, qty, price, amount in scaled_buys:
        if _order_target_by_value(code, target_value, price, context):
            buy_submitted += 1

    log.info('[买入执行结果] 计划=%d笔 成功提交=%d笔' %
             (len(scaled_buys), buy_submitted))
    log.info('[本日调仓结束] 不保留跨日调仓状态')
    log.info('========== [每日诊断结束] ==========')
