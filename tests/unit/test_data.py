"""阶段 3 数据层单元测试：符号转换、归一化、校验与本地缓存访问（全程离线）。"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from data import validators
from data.data_manager import DataManager, Instrument, load_instruments
from data.downloader import (
    DAILY_COLUMNS,
    DIVIDEND_COLUMNS,
    download_all,
    download_security,
    normalize_daily,
    normalize_dividends,
)
from data.tushare_client import TushareError, to_jq_code, to_ts_code, to_ts_date
from strategy.strategy import BOND, CORR_NB, NONBOND, VOL_NB


# ============================ 符号与日期 ============================
def test_symbol_conversion_roundtrip():
    assert to_ts_code("511260.XSHG") == "511260.SH"
    assert to_ts_code("159985.XSHE") == "159985.SZ"
    assert to_jq_code("515220.SH") == "515220.XSHG"
    for jq in (BOND, *NONBOND):
        assert to_jq_code(to_ts_code(jq)) == jq


def test_symbol_conversion_rejects_unknown():
    with pytest.raises(ValueError):
        to_ts_code("511260.SH")


def test_to_ts_date():
    assert to_ts_date("2021-01-04") == "20210104"
    assert to_ts_date(pd.Timestamp("2021-01-04")) == "20210104"


def test_client_requires_token(monkeypatch):
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    from data.tushare_client import TushareClient

    with pytest.raises(TushareError):
        TushareClient()


# ============================ instruments.yaml 一致性 ============================
def test_instruments_match_strategy_constants():
    insts = load_instruments()
    bond = [i for i in insts if i.role == "bond"]
    erc = [i for i in insts if i.role == "erc"]
    assert [i.jq_code for i in bond] == [BOND]
    assert [i.jq_code for i in erc] == list(NONBOND)
    for i in insts:
        assert i.ts_code == to_ts_code(i.jq_code)
    # 债券不参与 ERC，故 ERC 资产数应等于静态协方差维度
    assert len(erc) == len(VOL_NB) == len(CORR_NB)


# ============================ 归一化 ============================
def _raw(dates, base=10.0):
    return pd.DataFrame({
        "ts_code": "X",
        "trade_date": dates,
        "open": base, "high": base + 0.2, "low": base - 0.2, "close": base + 0.1,
        "pre_close": base, "vol": 1000.0, "amount": 500.0,
    })


def test_normalize_daily_units_and_adj():
    raw = _raw(["20210104", "20210105"])
    # 未按日期排序输入，验证输出升序
    adj = pd.DataFrame({"ts_code": "X", "trade_date": ["20210105", "20210104"],
                        "adj_factor": [1.2, 1.0]})
    df = normalize_daily(raw.sort_values("trade_date", ascending=False), adj, "X")
    assert list(df.columns) == DAILY_COLUMNS
    assert list(df["date"]) == ["2021-01-04", "2021-01-05"]
    assert df["volume"].iloc[0] == 1000.0 * 100      # 手 -> 份
    assert df["amount"].iloc[0] == 500.0 * 1000      # 千元 -> 元
    assert df["adj_factor"].tolist() == [1.0, 1.2]
    assert abs(df["close_adj"].iloc[1] - df["close"].iloc[1] * 1.2) < 1e-12


def test_normalize_daily_missing_adj_defaults_one():
    df = normalize_daily(_raw(["20210104"]), None, "X")
    assert df["adj_factor"].iloc[0] == 1.0


def test_normalize_daily_empty_raises():
    with pytest.raises(TushareError):
        normalize_daily(pd.DataFrame(), None, "X")


def test_normalize_dividends_filters_proc_and_dedups():
    raw = pd.DataFrame({
        "ts_code": "X",
        "ex_date": ["20211227", "20211227", "20221227", "20241224"],
        "div_proc": ["实施", "实施", "实施", "预案"],
        "div_cash": [0.08, 0.08, 0.04, 0.045],
    })
    df = normalize_dividends(raw, "X")
    assert list(df.columns) == DIVIDEND_COLUMNS
    assert list(df["ex_date"]) == ["2021-12-27", "2022-12-27"]
    assert list(df["div_cash"]) == [0.08, 0.04]


def test_normalize_dividends_empty_returns_schema():
    df = normalize_dividends(pd.DataFrame(), "X")
    assert len(df) == 0
    assert list(df.columns) == DIVIDEND_COLUMNS


# ============================ 校验 ============================
def _good_frame(dates=("2021-01-04", "2021-01-05")):
    return pd.DataFrame({
        "date": list(dates),
        "open": [10.0, 10.1], "high": [10.3, 10.4], "low": [9.8, 9.9],
        "close": [10.1, 10.2], "volume": [1e5, 1.1e5], "amount": [5e5, 5.1e5],
    })


def test_validate_daily_ok():
    report = validators.validate_daily(_good_frame(), "X")
    assert report.ok and report.rows == 2


def test_validate_daily_detects_duplicates_and_ohlc():
    df = _good_frame()
    df.loc[1, "date"] = "2021-01-04"
    df.loc[1, "high"] = 1.0  # high < others
    report = validators.validate_daily(df, "X")
    checks = {i.check for i in report.errors}
    assert "duplicate_dates" in checks and "ohlc_range" in checks
    with pytest.raises(validators.ValidationError):
        report.raise_if_invalid()


def test_validate_daily_detects_negative_and_missing_open():
    df = _good_frame()
    df.loc[0, "volume"] = -1.0
    df.loc[1, "open"] = float("nan")
    report = validators.validate_daily(df, "X")
    checks = {i.check for i in report.errors}
    assert "negative" in checks and "open_missing" in checks


def test_validate_daily_coverage():
    report = validators.validate_daily(
        _good_frame(), "X", expected_dates=["2021-01-04", "2021-01-05", "2021-01-06"]
    )
    assert any(i.check == "coverage" for i in report.errors)


def test_validate_calendar():
    cal = pd.DataFrame({"cal_date": ["20210104", "20210105"], "is_open": [1, 1]})
    assert validators.validate_calendar(cal).ok
    bad = pd.DataFrame({"cal_date": ["20210104"], "is_open": [1]})
    assert not validators.validate_calendar(bad, expected_open_days=["20210104", "20210105"]).ok


# ============================ 下载（FakeClient，无网络） ============================
class FakeClient:
    def __init__(self, raw_by_code, adj_by_code, cal, div_by_code=None):
        self._raw = raw_by_code
        self._adj = adj_by_code
        self._cal = cal
        self._div = div_by_code or {}
        self.calls = []

    def fund_daily(self, code, start, end):
        self.calls.append(("fund_daily", code))
        return self._raw[code]

    def fund_adj(self, code, start, end):
        self.calls.append(("fund_adj", code))
        return self._adj[code]

    def fund_div(self, code, start, end):
        self.calls.append(("fund_div", code))
        return self._div.get(code, pd.DataFrame())

    def trade_calendar(self, start, end, exchange="SSE"):
        self.calls.append(("trade_cal", exchange))
        return self._cal


def test_download_security_writes_parquet_and_meta(tmp_path):
    code = "511260.XSHG"
    inst = Instrument(code, "511260.SH", "国债ETF", "bond")
    client = FakeClient(
        raw_by_code={code: _raw(["20210104", "20210105"])},
        adj_by_code={code: pd.DataFrame({"trade_date": ["20210104", "20210105"], "adj_factor": [1.0, 1.0]})},
        cal=pd.DataFrame({"cal_date": ["20210104", "20210105"], "is_open": [1, 1]}),
    )
    meta = download_security(client, inst, "2021-01-04", "2021-01-05", tmp_path)
    path = tmp_path / "daily" / f"{code}.parquet"
    assert path.exists()
    assert meta["rows"] == 2 and meta["validation"]["ok"] is True
    assert len(meta["sha256"]) == 64
    assert meta["dividends"]["rows"] == 0
    reloaded = pd.read_parquet(path)
    assert list(reloaded.columns) == DAILY_COLUMNS


def test_download_security_writes_dividends(tmp_path):
    code = "515220.XSHG"
    inst = Instrument(code, "515220.SH", "煤炭ETF", "erc")
    div = pd.DataFrame({
        "ts_code": code, "ex_date": ["20211227", "20221227"],
        "div_proc": ["实施", "实施"], "div_cash": [0.08, 0.04],
    })
    client = FakeClient(
        raw_by_code={code: _raw(["20211227", "20211228"])},
        adj_by_code={code: pd.DataFrame({"trade_date": ["20211227", "20211228"], "adj_factor": [1.0, 1.0]})},
        cal=pd.DataFrame({"cal_date": ["20211227", "20211228"], "is_open": [1, 1]}),
        div_by_code={code: div},
    )
    meta = download_security(client, inst, "2021-12-27", "2021-12-28", tmp_path)
    div_path = tmp_path / "dividends" / f"{code}.parquet"
    assert div_path.exists()
    assert meta["dividends"]["rows"] == 2
    assert meta["dividends"]["ex_dates"] == ["2021-12-27", "2022-12-27"]


def test_download_all_writes_metadata(tmp_path):
    code = "511260.XSHG"
    inst = Instrument(code, "511260.SH", "国债ETF", "bond")
    client = FakeClient(
        raw_by_code={code: _raw(["20210104", "20210105"])},
        adj_by_code={code: pd.DataFrame({"trade_date": ["20210104", "20210105"], "adj_factor": [1.0, 1.0]})},
        cal=pd.DataFrame({"cal_date": ["20210104", "20210105"], "is_open": [1, 1]}),
    )
    meta = download_all(client, [inst], "2021-01-04", "2021-01-05", tmp_path)
    written = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
    assert written["range"] == {"start": "20210104", "end": "20210105"}
    assert code in written["securities"]
    assert (tmp_path / "calendar.parquet").exists()
    assert meta["unit_conversion"]["vol_to_shares"] == 100


# ============================ DataManager ============================
def _write_cache(tmp_path: Path):
    daily = tmp_path / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    dates = ["2021-01-04", "2021-01-05", "2021-01-06", "2021-01-07", "2021-01-08"]
    for code, base in (("A", 10.0), ("B", 20.0)):
        pd.DataFrame({
            "date": dates,
            "open": [base] * 5,
            "high": [base + 1] * 5, "low": [base - 1] * 5,
            "close": [base + i * 0.1 for i in range(5)],
            "pre_close": [base] * 5,
            "volume": [1e5] * 5, "amount": [1e6] * 5,
            "adj_factor": [1.0] * 5,
            "close_adj": [(base + i * 0.1) * 1.0 for i in range(5)],
        }).to_parquet(daily / f"{code}.parquet", index=False)
    pd.DataFrame({
        "cal_date": ["20210104", "20210105", "20210106", "20210107", "20210108", "20210109"],
        "is_open": [1, 1, 1, 1, 1, 0],
    }).to_parquet(tmp_path / "calendar.parquet", index=False)


def test_data_manager_trading_days_and_panel(tmp_path):
    _write_cache(tmp_path)
    dm = DataManager(tmp_path)
    assert dm.trading_days() == ["2021-01-04", "2021-01-05", "2021-01-06", "2021-01-07", "2021-01-08"]
    panel = dm.close_panel(["A", "B"], "2021-01-05", "2021-01-07")
    assert list(panel.columns) == ["A", "B"]
    assert list(panel.index) == ["2021-01-05", "2021-01-06", "2021-01-07"]
    series = dm.price_series(["A"])
    assert series["A"][0] == 10.0


def test_data_manager_warmup_and_ready(tmp_path):
    _write_cache(tmp_path)
    dm = DataManager(tmp_path)
    assert dm.warmup_start("2021-01-08", 3) == "2021-01-05"
    assert dm.warmup_start("2021-01-04", 3) == "2021-01-04"
    dm.ensure_ready(["A", "B"])
    with pytest.raises(FileNotFoundError):
        dm.ensure_ready(["A", "MISSING"])
