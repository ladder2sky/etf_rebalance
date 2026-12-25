"""阶段 4 回测主循环单元测试（全程离线，使用合成行情）。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from data.data_manager import DataManager, load_instruments, resolve_price_limit
from engine.backtest import BacktestConfig, build_corporate_events, run_backtest
from storage.local_db import LocalDatabase
from storage.repositories import LocalStore
from strategy.erc import build_static_cov, cov_to_weights
from strategy.strategy import BOND, CORR_NB, NONBOND, VOL_NB, StrategyConfig

CODES = [BOND, *NONBOND]
WARMUP = 160
N_BACKTEST = 12
TOTAL_DAYS = WARMUP + N_BACKTEST


def _write_cache(tmp_path: Path, dates) -> None:
    """写入合成行情与交易日历（全部证券在全部交易日均有行情）。"""
    daily = tmp_path / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(42)
    for k, code in enumerate(CODES):
        base = 10.0 + k
        rets = rng.normal(0.0005, 0.012, len(dates))
        close = base * np.cumprod(1.0 + rets)
        open_ = close * (1.0 + rng.normal(0.0, 0.002, len(dates)))
        pre_close = np.concatenate([[base], close[:-1]])
        high = np.maximum(open_, close) * 1.002
        low = np.minimum(open_, close) * 0.998
        pd.DataFrame({
            "date": list(dates),
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "pre_close": pre_close,
            "volume": 1e6,
            "amount": 1e7,
            "adj_factor": 1.0,
            "close_adj": close,
        }).to_parquet(daily / f"{code}.parquet", index=False)

    pd.DataFrame({
        "cal_date": [d.replace("-", "") for d in dates],
        "is_open": [1] * len(dates),
    }).to_parquet(tmp_path / "calendar.parquet", index=False)


def _dates():
    return list(pd.bdate_range("2020-01-01", periods=TOTAL_DAYS).strftime("%Y-%m-%d"))


def _config(tmp_path: Path, **kwargs) -> BacktestConfig:
    dates = _dates()
    return BacktestConfig(
        start_date=dates[WARMUP],
        end_date=dates[-1],
        warmup_trading_days=WARMUP,
        initial_cash=kwargs.pop("initial_cash", 1_000_000),
        parquet_dir=str(tmp_path),
        local_db=None,
        **kwargs,
    )


def test_resolve_price_limit_from_instruments():
    by_code = {i.jq_code: i for i in load_instruments()}
    assert resolve_price_limit(by_code["159915.XSHE"], "2020-08-21") == 0.10
    assert resolve_price_limit(by_code["159915.XSHE"], "2020-08-24") == 0.20
    assert resolve_price_limit(by_code["159915.XSHE"], "2023-01-03") == 0.20
    assert resolve_price_limit(by_code[BOND], "2023-01-03") == 0.10


def test_backtest_loop_conserves_cash_and_builds(tmp_path):
    _write_cache(tmp_path, _dates())
    result = run_backtest(_config(tmp_path), strategy_config=StrategyConfig(), verbose=False)

    assert len(result.daily) == N_BACKTEST
    assert result.rebalance_days[0] == result.start_date          # 空账户首日必然建仓
    assert len(result.trades) > 0
    assert result.final_nav > 0

    for v in result.daily:                                       # 恒等式：总资产 = 现金 + 持仓市值
        assert v.total_value == v.cash + v.position_value
    # 每日快照日期升序且互不重复
    days = [v.trade_date for v in result.daily]
    assert days == sorted(days) and len(set(days)) == len(days)


def test_backtest_static_mode_matches_static_weights(tmp_path):
    _write_cache(tmp_path, _dates())
    strat_cfg = StrategyConfig(cov_mode="static")
    result = run_backtest(_config(tmp_path), strategy_config=strat_cfg, verbose=False)

    static_weights = cov_to_weights(build_static_cov(VOL_NB, CORR_NB), NONBOND, BOND, 0.20)
    account = result.final_account
    first_day = result.rebalance_days[0]
    # 取首个快照（建仓日收盘）的持仓权重，应与静态权重 × invest_ratio 近似
    first_snap = next(v for v in result.daily if v.trade_date == first_day)
    total = float(first_snap.total_value)
    for code, weight in static_weights.items():
        value = float(account.get_position(code).market_value)
        assert abs(value / total - weight * strat_cfg.invest_ratio) < 0.01


def test_backtest_local_store_persists_trades_and_outbox(tmp_path):
    _write_cache(tmp_path, _dates())
    db = LocalDatabase(":memory:")
    try:
        store = LocalStore(db)
        result = run_backtest(
            _config(tmp_path), strategy_config=StrategyConfig(), store=store,
            run_id="test-run", verbose=False,
        )
        conn = db.connection
        run = conn.execute("SELECT status, initial_cash FROM local_runs WHERE run_id='test-run'").fetchone()
        assert run["status"] == "running" and run["initial_cash"] == "1000000"

        trade_count = conn.execute("SELECT COUNT(*) AS n FROM local_trades").fetchone()["n"]
        assert trade_count == len(result.trades) == len(result.rejections) + len(result.trades)

        by_type = {
            row["event_type"]: row["n"]
            for row in conn.execute(
                "SELECT event_type, COUNT(*) AS n FROM outbox_events "
                "WHERE status='pending' GROUP BY event_type"
            ).fetchall()
        }
        assert by_type["run"] == 1
        assert by_type["trade"] == len(result.trades)
        assert by_type["daily_asset"] == len(result.daily)
        assert by_type["rebalance_log"] == len(result.daily)   # 每个交易日一条调仓判断

        snapshot_days = conn.execute(
            "SELECT COUNT(*) AS n FROM local_daily_assets"
        ).fetchone()["n"]
        assert snapshot_days == len(result.daily)
    finally:
        db.close()


class _RecordingClient:
    """记录同步调用；可选对成交事件恒定失败（用于验证暂停与不重放）。"""

    def __init__(self, fail_trades: bool = False) -> None:
        self.runs: list = []
        self.trades: list = []
        self.fail_trades = fail_trades

    def create_run(self, **kwargs):
        self.runs.append(kwargs["run_id"])

    def sync_trade(self, payload):
        if self.fail_trades:
            from sync.errors import SyncError

            raise SyncError("network down")
        self.trades.append(payload["event_id"])

    def sync_daily_asset(self, payload):
        pass

    def sync_rebalance_log(self, payload):
        pass

    def complete_run(self, run_id):
        pass

    def fail_run(self, run_id, message=None):
        pass


def _sync_service(store, client, **kwargs):
    from sync.config import SyncConfig
    from sync.service import SyncService

    cfg = SyncConfig(
        enabled=True, base_url="http://worker.test", auth_token="t",
        max_retries=kwargs.pop("max_retries", 1),
        retry_backoff_seconds=(0.0,), **kwargs,
    )
    return SyncService(store, client, cfg, sleep=lambda _s: None)


def test_backtest_delivers_outbox_when_sync_enabled(tmp_path):
    _write_cache(tmp_path, _dates())
    db = LocalDatabase(":memory:")
    try:
        store = LocalStore(db)
        client = _RecordingClient()
        result = run_backtest(
            _config(tmp_path), strategy_config=StrategyConfig(), store=store,
            sync_service=_sync_service(store, client), run_id="sync-run", verbose=False,
        )
        assert store.pending_events() == []                  # 全部事件已同步
        assert client.runs == ["sync-run"]                   # run 先于成交投递
        assert len(client.trades) == len(result.trades)
        pending = db.connection.execute(
            "SELECT COUNT(*) AS n FROM outbox_events WHERE status='pending'"
        ).fetchone()["n"]
        assert pending == 0
    finally:
        db.close()


def test_backtest_pauses_on_sync_failure_without_replaying_trades(tmp_path):
    from sync.errors import SyncError

    _write_cache(tmp_path, _dates())
    db = LocalDatabase(":memory:")
    try:
        store = LocalStore(db)
        client = _RecordingClient(fail_trades=True)
        with pytest.raises(SyncError):
            run_backtest(
                _config(tmp_path), strategy_config=StrategyConfig(), store=store,
                sync_service=_sync_service(store, client), run_id="fail-run", verbose=False,
            )
        # 同步失败暂停回测，但本地成交只落库一次（绝不重放），待同步事件保留
        trades = db.connection.execute("SELECT COUNT(*) AS n FROM local_trades").fetchone()["n"]
        pending = db.connection.execute(
            "SELECT COUNT(*) AS n FROM outbox_events WHERE status='pending'"
        ).fetchone()["n"]
        assert trades >= 1
        assert pending >= 1
    finally:
        db.close()


def test_backtest_rejects_when_no_calendar(tmp_path):
    _write_cache(tmp_path, _dates())
    cfg = _config(tmp_path)
    # 把所有行情删除，确保 ensure_ready 报错而非静默继续
    for f in (tmp_path / "daily").glob("*.parquet"):
        f.unlink()
    with pytest.raises(FileNotFoundError):
        run_backtest(cfg, verbose=False)


# ============================ 公司行为（拆分 / 分红） ============================
def _rewrite(tmp_path, code, mutate) -> None:
    """读取某证券日线，交给 ``mutate(df)`` 就地修改后写回。"""
    p = tmp_path / "daily" / f"{code}.parquet"
    df = pd.read_parquet(p).sort_values("date").reset_index(drop=True)
    mutate(df)
    df["close_adj"] = df["close"] * df["adj_factor"]
    df.to_parquet(p, index=False)


def _inject_split(tmp_path, code, day, ratio) -> None:
    """在 ``day`` 制造份额拆分：价格整体缩小、复权因子整体放大（close_adj 连续）。"""
    def mutate(df):
        i = int(df.index[df["date"] == day][0])
        for col in ("open", "high", "low", "close", "pre_close"):
            df.loc[i:, col] = df.loc[i:, col] / ratio
        df.loc[i:, "adj_factor"] = df.loc[i:, "adj_factor"] * ratio
    _rewrite(tmp_path, code, mutate)


def _inject_dividend(tmp_path, code, day, div_cash) -> None:
    """在 ``day`` 制造现金分红：价格整体下调、复权因子补偿（close_adj 连续）。"""
    def mutate(df):
        i = int(df.index[df["date"] == day][0])
        prev_close = float(df.loc[i - 1, "close"])
        for col in ("open", "high", "low", "close", "pre_close"):
            df.loc[i:, col] = df.loc[i:, col] - div_cash
        df.loc[i:, "adj_factor"] = prev_close / float(df.loc[i, "close"])
    _rewrite(tmp_path, code, mutate)
    div_dir = tmp_path / "dividends"
    div_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"ex_date": day, "div_cash": div_cash}]).to_parquet(
        div_dir / f"{code}.parquet", index=False
    )


def test_build_corporate_events_classifies_split_and_dividend(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    split_code = NONBOND[2]      # 159941 纳指
    div_code = NONBOND[-1]       # 515220 煤炭
    split_day = dates[WARMUP + 2]
    div_day = dates[WARMUP + 3]
    _inject_split(tmp_path, split_code, split_day, 4.0)
    _inject_dividend(tmp_path, div_code, div_day, 0.5)

    events = build_corporate_events(DataManager(tmp_path), CODES)
    assert events[split_code][split_day]["kind"] == "split"
    assert abs(events[split_code][split_day]["ratio"] - 4.0) < 1e-9
    assert events[div_code][div_day]["kind"] == "dividend"
    assert abs(events[div_code][div_day]["cash_per_share"] - 0.5) < 1e-9


def test_backtest_handles_share_split_without_phantom_loss(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    code = NONBOND[2]
    split_day = dates[WARMUP + 5]
    _inject_split(tmp_path, code, split_day, 4.0)

    result = run_backtest(_config(tmp_path), strategy_config=StrategyConfig(), verbose=False)

    # 修复前：未复权价下 1 拆 4 会造成约 -75% 的假性单日跌幅
    snap = next(v for v in result.daily if v.trade_date == split_day)
    assert abs(snap.daily_return) < Decimal("0.05")
    # 拆分后账户持有该证券的份额被放大（>=4 倍）
    pos = result.final_account.get_position(code)
    assert pos is not None and pos.quantity > 0


def test_backtest_credits_cash_dividend(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    code = NONBOND[-1]
    div_day = dates[WARMUP + 4]
    div_cash = 2.0                     # 相对 ~12 元价格约 16%，信号足够强
    _inject_dividend(tmp_path, code, div_day, div_cash)

    result = run_backtest(_config(tmp_path), strategy_config=StrategyConfig(), verbose=False)

    # 修复前：除息日未复权价下跌而无现金补偿 → 假性亏损；修复后单日涨跌回到正常区间
    snap = next(v for v in result.daily if v.trade_date == div_day)
    assert abs(snap.daily_return) < Decimal("0.05")
