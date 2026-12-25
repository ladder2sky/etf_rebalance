"""离线回测主循环（规划书 §4 / §12 / §15 阶段 4）。

时序（无前视偏差，规划书 §4）：

1. **T-1 收盘后**：用截至 T-1 的数据更新协方差并计算 T 日信号；
2. **T 日开盘前**：依已知信号与账户状态生成目标持仓计划；
3. **T 日开盘**：以 Tushare 当日开盘价为基准价成交（先卖后买、资金缩放、整手取整）；
4. **T 日收盘**：以收盘价估值，保存每日快照。

口径：
- 成交用**未复权原始价**（``open``），统计/协方差用**前复权价**（``close_adj``）；
- 成交基准价（``base_price``）与含滑点成交价（``fill_price``）分开记录；
- 涨跌停价按比例由 ``pre_close`` 推算，比例来自 ``config/instruments.yaml``（按日期可覆盖）；
- 当日无行情记录视为停牌（不交易）。

本模块只做编排；策略、成交、账户、估值、落库分别复用 ``strategy`` / ``engine`` / ``storage``。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Dict, List, Mapping, Optional, Sequence, Tuple
from uuid import uuid4

import pandas as pd

from data.data_manager import (
    DEFAULT_CACHE_DIR,
    DataManager,
    Instrument,
    load_instruments,
    resolve_price_limit,
)
from engine.account import Account
from engine.broker import Broker
from engine.models import (
    ONE,
    ZERO,
    Fill,
    Rejection,
    TradeConfig,
    TradeState,
    quantize_money,
    quantize_price,
    to_decimal,
)
from engine.valuation import DailyValuation, Valuator
from storage.repositories import LocalStore
from strategy.covariance import is_update_day
from strategy.strategy import ErcStrategy, StrategyConfig

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型注解，避免运行时依赖
    from sync.service import SyncService

logger = logging.getLogger("backtest")

BUY = "BUY"
SELL = "SELL"


def build_trade_config(strategy_mapping: Mapping[str, object]) -> TradeConfig:
    """从 ``config/strategy.yaml`` 的 ``trading`` 段构造费用/滑点/整手配置。"""
    s = strategy_mapping.get("strategy", strategy_mapping)
    trd = s.get("trading", {})  # type: ignore[union-attr]
    return TradeConfig(
        commission_rate=to_decimal(trd.get("commission_rate", "0.0003")),  # type: ignore[union-attr]
        min_commission=to_decimal(trd.get("min_commission", "5")),  # type: ignore[union-attr]
        slippage=to_decimal(trd.get("slippage", "0.002")),  # type: ignore[union-attr]
        lot_size=int(trd.get("lot_size", 100)),  # type: ignore[union-attr]
    )


@dataclass(frozen=True)
class BacktestConfig:
    """回测运行配置（对齐规划书 §13 ``config/backtest.yaml``）。"""

    start_date: str
    end_date: str
    warmup_trading_days: int = 300
    initial_cash: Decimal = Decimal("1000000")
    parquet_dir: str = str(DEFAULT_CACHE_DIR)
    local_db: Optional[str] = "runtime/local.db"
    strategy_name: str = "erc_etf"
    strategy_version: str = "0.1.0"
    risk_free_rate: float = 0.0

    @classmethod
    def from_mapping(
        cls, backtest_mapping: Mapping[str, object], strategy_mapping: Mapping[str, object]
    ) -> "BacktestConfig":
        b = backtest_mapping.get("backtest", backtest_mapping)
        st = backtest_mapping.get("storage", {})  # type: ignore[union-attr]
        s = strategy_mapping.get("strategy", strategy_mapping)
        return cls(
            start_date=str(b["start_date"]),  # type: ignore[index]
            end_date=str(b["end_date"]),  # type: ignore[index]
            warmup_trading_days=int(b.get("warmup_trading_days", 300)),  # type: ignore[union-attr]
            initial_cash=to_decimal(s.get("initial_cash", "1000000")),  # type: ignore[union-attr]
            parquet_dir=str(st.get("parquet_dir", DEFAULT_CACHE_DIR)),  # type: ignore[union-attr]
            local_db=st.get("local_db", "runtime/local.db"),  # type: ignore[union-attr]
            strategy_name=str(s.get("name", "erc_etf")),  # type: ignore[union-attr]
            risk_free_rate=float(b.get("risk_free_rate", 0.0)),  # type: ignore[union-attr]
        )


@dataclass(frozen=True)
class TradeRecord:
    """一笔成交的扁平记录（用于报告）。"""

    trade_date: str
    code: str
    side: str
    quantity: int
    base_price: Decimal
    fill_price: Decimal
    gross: Decimal
    commission: Decimal
    cash_change: Decimal

    @property
    def slippage_cost(self) -> Decimal:
        return quantize_money(abs(self.fill_price - self.base_price) * self.quantity)


@dataclass
class BacktestResult:
    """一次回测的全部输出。"""

    run_id: str
    initial_cash: Decimal
    start_date: str
    end_date: str
    daily: List[DailyValuation] = field(default_factory=list)
    trades: List[TradeRecord] = field(default_factory=list)
    rejections: List[Tuple[str, Rejection]] = field(default_factory=list)
    rebalance_days: List[str] = field(default_factory=list)
    final_account: Optional[Account] = None

    @property
    def final_nav(self) -> Decimal:
        return self.daily[-1].nav if self.daily else ONE

    @property
    def total_commission(self) -> Decimal:
        return quantize_money(sum((t.commission for t in self.trades), ZERO))

    @property
    def total_slippage(self) -> Decimal:
        return quantize_money(sum((t.slippage_cost for t in self.trades), ZERO))

    def daily_frame(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "trade_date": v.trade_date,
                    "cash": v.cash,
                    "position_value": v.position_value,
                    "total_value": v.total_value,
                    "nav": v.nav,
                    "daily_return": v.daily_return,
                    "cumulative_return": v.cumulative_return,
                    "peak_nav": v.peak_nav,
                    "drawdown": v.drawdown,
                }
                for v in self.daily
            ]
        )

    def trade_frame(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "trade_date": t.trade_date,
                    "code": t.code,
                    "side": t.side,
                    "quantity": t.quantity,
                    "base_price": t.base_price,
                    "fill_price": t.fill_price,
                    "gross": t.gross,
                    "commission": t.commission,
                    "cash_change": t.cash_change,
                    "slippage_cost": t.slippage_cost,
                }
                for t in self.trades
            ]
        )


class MarketData:
    """按日期索引的只读行情访问层（成交用未复权价，统计用前复权价）。"""

    def __init__(self, data_manager: DataManager, codes: Sequence[str]) -> None:
        self.records: Dict[str, Dict[str, dict]] = {}
        self.close_adj: Dict[str, pd.Series] = {}
        self.amount: Dict[str, pd.Series] = {}
        for code in codes:
            df = data_manager.daily(code).sort_values("date")
            indexed = df.set_index("date")
            self.records[code] = indexed.to_dict("index")
            self.close_adj[code] = pd.to_numeric(indexed["close_adj"], errors="coerce").astype(float)
            self.amount[code] = pd.to_numeric(indexed["amount"], errors="coerce").astype(float)

    def row(self, code: str, trade_date: str) -> Optional[dict]:
        """返回该日行情记录；缺失（停牌/未上市）返回 ``None``。"""
        return self.records[code].get(trade_date)

    def covariance_prices(
        self, cutoff_date: str, count: int, codes: Sequence[str]
    ) -> Optional[Dict[str, List[float]]]:
        """取截至 ``cutoff_date`` 的每只证券最近 ``count`` 个非停牌前复权收盘价并按日对齐。

        与源码 ``get_price(count=..., skip_paused=True, fq='pre')`` + ``concat`` + ``dropna`` 等价。
        任一证券无数据时返回 ``None``（触发静态回退）。
        """
        series: Dict[str, pd.Series] = {}
        for code in codes:
            s = self.close_adj[code].dropna()
            s = s[s.index <= cutoff_date]
            if len(s) == 0:
                return None
            series[code] = s.iloc[-count:]
        frame = pd.DataFrame(series).dropna(how="any")
        return {code: frame[code].tolist() for code in frame.columns}

    def adv(self, code: str, cutoff_date: str, window: int) -> Optional[float]:
        """过去 ``window`` 个交易日平均成交额（元）；不足或全缺失返回 ``None``。"""
        s = self.amount[code].dropna()
        s = s[s.index <= cutoff_date].tail(window)
        if len(s) == 0:
            return None
        value = float(s.mean())
        return value if value > 0 else None


def _account_inputs(account: Account, codes: Sequence[str]) -> Tuple[Dict[str, float], Dict[str, int]]:
    values: Dict[str, float] = {}
    amounts: Dict[str, int] = {}
    for code in codes:
        pos = account.get_position(code)
        values[code] = float(pos.market_value) if pos is not None else 0.0
        amounts[code] = pos.quantity if pos is not None else 0
    return values, amounts


def build_corporate_events(
    dm: DataManager, codes: Sequence[str]
) -> Dict[str, Dict[str, dict]]:
    """预计算公司行为事件：``{code: {除息日: event}}``。

    规则（依据 ``fund_adj`` 复权因子变化 + ``fund_div`` 实施记录）：

    - 复权因子变化日**有现金分红实施记录**（``ex_date`` 匹配）→ ``dividend``（派现）；
    - 复权因子变化日**无分红记录** → ``split``（份额拆分），比例 = ``f_curr / f_prev``。

    成交与估值仍使用未复权价；本事件仅用于在除息日修正持仓份额与现金，
    消除未复权价口径下的假性盈亏。
    """
    events: Dict[str, Dict[str, dict]] = {}
    for code in codes:
        df = dm.daily(code).sort_values("date").reset_index(drop=True)
        adj = pd.to_numeric(df["adj_factor"], errors="coerce")
        dates = df["date"].astype(str).tolist()
        div_map = dm.dividend_map(code)
        for i in range(1, len(df)):
            f_prev, f_curr = adj.iloc[i - 1], adj.iloc[i]
            if pd.isna(f_prev) or pd.isna(f_curr) or f_prev <= 0 or f_curr == f_prev:
                continue
            day = dates[i]
            if day in div_map:
                events.setdefault(code, {})[day] = {
                    "kind": "dividend", "cash_per_share": div_map[day],
                }
            else:
                events.setdefault(code, {})[day] = {
                    "kind": "split", "ratio": float(f_curr) / float(f_prev),
                }
    return events


def _apply_corporate_action(account: Account, code: str, event: dict, day: str) -> None:
    """在除息日开盘前应用一次公司行为（拆分调份额 / 分红派现）。"""
    pos = account.get_position(code)
    if pos is None or pos.quantity <= 0:
        return
    if event["kind"] == "split":
        before = pos.quantity
        account.apply_split(code, event["ratio"])
        logger.info(
            "[公司行为] %s %s 份额拆分 比例=%.6f 份额 %d -> %d",
            day, code, event["ratio"], before, pos.quantity,
        )
    else:
        amount = account.apply_dividend(code, event["cash_per_share"])
        logger.info(
            "[公司行为] %s %s 现金分红 每份=%.4f 持仓=%d 派现=%.2f",
            day, code, event["cash_per_share"], pos.quantity, float(amount),
        )


def _make_gate(
    trade_states: Mapping[str, TradeState],
    prices: Mapping[str, Optional[float]],
    side: str,
    enabled: bool,
):
    """构造 ``_can_sell`` / ``_can_buy`` 等价门（无法确认状态时保守拒绝）。"""

    def gate(code: str) -> bool:
        if not enabled:
            return True
        state = trade_states[code]
        if state.paused is None or state.paused:
            return False
        price = prices.get(code)
        if price is None:
            return False
        if side == SELL:
            if state.low_limit is None:
                return False
            return price > float(state.low_limit)
        if state.high_limit is None:
            return False
        return price < float(state.high_limit)

    return gate


def run_backtest(
    config: BacktestConfig,
    *,
    strategy_config: Optional[StrategyConfig] = None,
    trade_config: Optional[TradeConfig] = None,
    data_manager: Optional[DataManager] = None,
    store: Optional[LocalStore] = None,
    sync_service: Optional["SyncService"] = None,
    run_id: Optional[str] = None,
    verbose: bool = True,
) -> BacktestResult:
    """执行一次日线离线回测，返回 :class:`BacktestResult`。

    ``store`` 为 ``None`` 时不做本地落库（便于测试）。

    ``sync_service``（阶段 5）非空时，在每次本地入库**提交之后**按 outbox 顺序
    投递同步事件；同步失败由 :class:`SyncService` 退避重试或暂停回测，
    **绝不**因此重放本地成交（规划书 §10 / §16）。
    """
    run_id = run_id or uuid4().hex[:12]
    dm = data_manager or DataManager(config.parquet_dir)
    strat_cfg = strategy_config or StrategyConfig()
    trade_cfg = trade_config or TradeConfig()

    instruments = load_instruments()
    by_code: Dict[str, Instrument] = {i.jq_code: i for i in instruments}
    codes: List[str] = [strat_cfg.bond, *strat_cfg.nonbond]
    dm.ensure_ready(codes)

    warmup_start = dm.warmup_start(config.start_date, config.warmup_trading_days)
    calendar = dm.trading_days(warmup_start, config.end_date)
    backtest_days = [d for d in calendar if config.start_date <= d <= config.end_date]
    if not backtest_days:
        raise ValueError(f"回测区间 [{config.start_date}, {config.end_date}] 内无交易日")
    prev_of = {day: calendar[i - 1] for i, day in enumerate(calendar) if i > 0}

    market = MarketData(dm, codes)
    corporate_events = build_corporate_events(dm, codes)

    account = Account(initial_cash=config.initial_cash)
    broker = Broker(trade_cfg, enable_trade_filter=strat_cfg.enable_trade_filter)
    valuator = Valuator(account)
    strategy = ErcStrategy(strat_cfg)

    result = BacktestResult(
        run_id=run_id,
        initial_cash=config.initial_cash,
        start_date=config.start_date,
        end_date=config.end_date,
    )

    if store is not None:
        store.create_run(
            run_id=run_id,
            initial_cash=config.initial_cash,
            strategy_name=config.strategy_name,
            strategy_version=config.strategy_version,
            start_date=config.start_date,
            end_date=config.end_date,
        )
        # 建仓事件提交后立即同步，确保 run 先于其成交落库（规划书 §10）。
        if sync_service is not None:
            sync_service.flush_pending()

    logger.info(
        "回测开始 run_id=%s 区间=%s~%s 预热起点=%s 交易日=%d",
        run_id, config.start_date, config.end_date, warmup_start, len(backtest_days),
    )

    for day in backtest_days:
        prev_day = prev_of[day]

        # ---- 0) 除息日公司行为：先修正持仓份额/现金，再做 T 日任何估值与交易 ----
        for code in codes:
            event = corporate_events.get(code, {}).get(day)
            if event is not None:
                _apply_corporate_action(account, code, event, day)

        # ---- 1) 开盘前：更新协方差（仅更新日提供 T-1 及以前的窗口）----
        next_count = strategy.day_count + 1
        need_update = strat_cfg.cov_mode == "dynamic" and is_update_day(
            next_count, strat_cfg.cov_update_days
        )
        prices = (
            market.covariance_prices(prev_day, strat_cfg.cov_lookback + 1, strat_cfg.nonbond)
            if need_update
            else None
        )
        source = strategy.update_covariance(prices)
        if source is not None:
            logger.info("[协方差] %s 截止=%s 来源=%s", day, prev_day, source)

        # ---- T 日行情快照与交易状态 ----
        open_prices: Dict[str, Optional[float]] = {}
        close_prices: Dict[str, Optional[float]] = {}
        trade_states: Dict[str, TradeState] = {}
        for code in codes:
            row = market.row(code, day)
            if row is None:  # 当日无行情记录 → 停牌/未上市，保守不交易
                open_prices[code] = None
                close_prices[code] = None
                trade_states[code] = TradeState(paused=True)
                continue
            o = row.get("open")
            c = row.get("close")
            open_prices[code] = float(o) if o is not None and o > 0 else None
            close_prices[code] = float(c) if c is not None and c > 0 else None
            pre_close = row.get("pre_close")
            if pre_close is not None and pre_close > 0:
                ratio = Decimal(str(resolve_price_limit(by_code[code], day)))
                base = to_decimal(pre_close)
                trade_states[code] = TradeState(
                    paused=False,
                    high_limit=quantize_price(base * (ONE + ratio)),
                    low_limit=quantize_price(base * (ONE - ratio)),
                )
            else:  # 无法确认涨跌停 → 保守拒绝（Broker 会以 MISSING_LIMIT_PRICE 拒绝）
                trade_states[code] = TradeState(paused=False)

        # ---- 以开盘价估值，用于偏离与目标计算 ----
        valuator.mark_close(open_prices)
        total = float(account.total_value)
        current_values, current_amounts = _account_inputs(account, codes)

        triggered, max_dev = strategy.should_rebalance(total, current_values)
        if verbose:
            _log_snapshot(
                day, total, account.cash, strategy.weights, current_values, current_amounts,
                strat_cfg.invest_ratio,
            )
            logger.info(
                "[再平衡判断] 最大权重偏离=%.4f%% 触发阈值=%.4f%%",
                max_dev * 100.0, strat_cfg.rebalance_threshold * 100.0,
            )

        if store is not None:
            store.record_rebalance_log(
                run_id=run_id, trade_date=day, triggered=triggered,
                max_deviation=max_dev, threshold=strat_cfg.rebalance_threshold,
                detail={
                    "invest_ratio": float(strat_cfg.invest_ratio),
                    "weights": {code: float(w) for code, w in strategy.weights.items()},
                },
            )

        if total <= 0:
            logger.warning("[每日诊断] 总资产非正，跳过本日调仓")
        elif triggered:
            logger.info("[再平衡判断] 触发调仓，先卖后买")
            _do_rebalance(
                day=day, prev_day=prev_day, strategy=strategy, strat_cfg=strat_cfg,
                broker=broker, account=account, valuator=valuator, market=market,
                codes=codes, open_prices=open_prices, trade_states=trade_states,
                current_values=current_values, current_amounts=current_amounts,
                total=total, store=store, run_id=run_id, result=result,
                sync_service=sync_service,
            )
        else:
            logger.info("[再平衡判断] 未达到阈值，本日不下单")

        # ---- T 日收盘估值与快照 ----
        valuator.mark_close(close_prices)
        snapshot = valuator.snapshot(day)
        result.daily.append(snapshot)
        if store is not None:
            store.save_daily_asset(run_id=run_id, valuation=snapshot)
            # 非逐笔模式下，每日收盘统一投递当日事件（规划书 §10）。
            if sync_service is not None and not sync_service.config.sync_after_each_trade:
                sync_service.flush_pending()

    result.final_account = account
    if store is not None and sync_service is not None:
        sync_service.flush_pending()
    logger.info(
        "回测结束 run_id=%s 末期净值=%s 成交笔数=%d 调仓日=%d",
        run_id, result.final_nav, len(result.trades), len(result.rebalance_days),
    )
    return result


def _do_rebalance(
    *,
    day: str,
    prev_day: str,
    strategy: ErcStrategy,
    strat_cfg: StrategyConfig,
    broker: Broker,
    account: Account,
    valuator: Valuator,
    market: MarketData,
    codes: Sequence[str],
    open_prices: Mapping[str, Optional[float]],
    trade_states: Mapping[str, TradeState],
    current_values: Mapping[str, float],
    current_amounts: Mapping[str, int],
    total: float,
    store: Optional[LocalStore],
    run_id: str,
    result: BacktestResult,
    sync_service: Optional["SyncService"] = None,
) -> None:
    """触发后的一轮再平衡：计算并执行卖单，再按卖出后现金计算并执行买单。"""
    adv_map = {code: market.adv(code, prev_day, strat_cfg.adv_window) for code in codes}
    can_sell = _make_gate(trade_states, open_prices, SELL, strat_cfg.enable_trade_filter)
    can_buy = _make_gate(trade_states, open_prices, BUY, strat_cfg.enable_trade_filter)

    # ---- 第一步：卖出 ----
    sell_orders = strategy.plan_sells(
        total_value=total,
        current_values=current_values,
        current_amounts=current_amounts,
        prices=open_prices,
        can_sell=can_sell,
        adv=adv_map,
    )
    if sell_orders:
        logger.info("[实际卖出计划] 共%d笔", len(sell_orders))
        for order in sell_orders:
            logger.info(
                "[实际卖出计划] %s 卖出数量=%d 单价=%.4f 目标剩余数量=%d",
                order.code, order.quantity, order.price, order.target_amount,
            )
    else:
        logger.info("[实际卖出计划] 无可执行卖单")

    sell_submitted = 0
    for order in sell_orders:
        if _execute(
            broker, account, day=day, code=order.code, target_amount=order.target_amount,
            price=open_prices.get(order.code), state=trade_states[order.code],
            store=store, run_id=run_id, result=result,
            sync_service=sync_service,
        ):
            sell_submitted += 1
    logger.info("[卖出执行结果] 计划=%d笔 成功提交=%d笔", len(sell_orders), sell_submitted)

    # ---- 卖出后重新读取状态（不把预计卖出金额计入现金，以账户实际现金为准）----
    valuator.mark_close(open_prices)
    total = float(account.total_value)
    current_values, current_amounts = _account_inputs(account, codes)
    available_cash = float(account.cash)

    # ---- 第二步：买入 ----
    buy_plan = strategy.plan_buys(
        total_value=total,
        current_values=current_values,
        current_amounts=current_amounts,
        prices=open_prices,
        available_cash=available_cash,
        can_buy=can_buy,
        adv=adv_map,
    )
    logger.info(
        "[买入资金诊断] 总资产=%.2f 可用资金=%.2f 可支配资金=%.2f 原始买入缺口=%.2f",
        total, available_cash, buy_plan.spendable_cash, buy_plan.raw_buy_need,
    )
    logger.info("[买入资金缩放] 缩放系数=%.6f", buy_plan.factor)
    if buy_plan.orders:
        logger.info("[实际买入计划] 共%d笔", len(buy_plan.orders))
        for order in buy_plan.orders:
            logger.info(
                "[实际买入计划] %s 买入数量=%d 单价=%.4f 目标持仓数量=%d",
                order.code, order.quantity, order.price, order.target_amount,
            )
    else:
        logger.info("[实际买入计划] 现金缩放及整手取整后无有效买单")

    buy_submitted = 0
    for order in buy_plan.orders:
        if _execute(
            broker, account, day=day, code=order.code, target_amount=order.target_amount,
            price=open_prices.get(order.code), state=trade_states[order.code],
            store=store, run_id=run_id, result=result,
            sync_service=sync_service,
        ):
            buy_submitted += 1
    logger.info("[买入执行结果] 计划=%d笔 成功提交=%d笔", len(buy_plan.orders), buy_submitted)
    logger.info("[本日调仓结束] 不保留跨日调仓状态")

    result.rebalance_days.append(day)


def _execute(
    broker: Broker,
    account: Account,
    *,
    day: str,
    code: str,
    target_amount: int,
    price: Optional[float],
    state: TradeState,
    store: Optional[LocalStore],
    run_id: str,
    result: BacktestResult,
    sync_service: Optional["SyncService"] = None,
) -> bool:
    """对单只证券执行到目标数量的委托；成交则落库并记录。返回是否成交。"""
    outcome = broker.execute(
        code=code, target_amount=target_amount, open_price=price, trade_state=state, account=account
    )
    if isinstance(outcome, Fill):
        account.apply_fill(outcome)
        if store is not None:
            store.record_trade(run_id=run_id, trade_date=day, fill=outcome, account=account)
            # 逐笔模式：每笔成交提交后立即同步（规划书 §13 sync_after_each_trade）。
            if sync_service is not None and sync_service.config.sync_after_each_trade:
                sync_service.flush_pending()
        result.trades.append(
            TradeRecord(
                trade_date=day, code=outcome.code, side=outcome.side.value,
                quantity=outcome.quantity, base_price=outcome.base_price,
                fill_price=outcome.fill_price, gross=outcome.gross,
                commission=outcome.commission, cash_change=outcome.cash_change,
            )
        )
        return True
    logger.info("[未成交] %s %s 原因=%s %s", day, code, outcome.reason.value, outcome.detail)
    result.rejections.append((day, outcome))
    return False


def _log_snapshot(
    day: str,
    total: float,
    cash: Decimal,
    weights: Mapping[str, float],
    current_values: Mapping[str, float],
    current_amounts: Mapping[str, int],
    invest_ratio: float,
) -> None:
    """每日诊断快照（与源码 ``_log_daily_snapshot`` 一致，不生成买卖计划）。"""
    target_total = total * invest_ratio
    logger.info("========== [每日诊断] %s ==========", day)
    logger.info(
        "[账户] 总资产=%.2f 可用资金=%.2f 目标投资资产=%.2f 现金缓冲目标=%.2f",
        total, float(cash), target_total, total - target_total,
    )
    for code, target_weight in weights.items():
        current_value = current_values.get(code, 0.0)
        actual_weight = current_value / total if total > 0 else 0.0
        account_target_weight = target_weight * invest_ratio
        logger.info(
            "[持仓权重] %s 持仓数量=%d 持仓市值=%.2f 实际权重=%.4f%% "
            "目标权重(账户口径)=%.4f%% ERC配置权重=%.4f%% 目标市值=%.2f 偏离=%.4f%%",
            code, current_amounts.get(code, 0), current_value, actual_weight * 100.0,
            account_target_weight * 100.0, target_weight * 100.0, target_total * target_weight,
            (actual_weight - account_target_weight) * 100.0,
        )
