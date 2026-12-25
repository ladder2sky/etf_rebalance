"""行情下载 —— 调用 Tushare 归一化后写入 Parquet 缓存，并记录校验摘要（规划书 §7.3）。

缓存布局（``cache_dir`` 默认 ``data/cache``）：

- ``calendar.parquet``：交易日历（``cal_date``/``is_open``/``pretrade_date``）；
- ``daily/{jq_code}.parquet``：未复权日线 + 复权因子 + 统计用复权收盘；
- ``dividends/{jq_code}.parquet``：现金分红实施记录（``ex_date``/``div_cash``）；
- ``metadata.json``：区间、下载时间、字段、行数、文件 sha256 与校验摘要。

单位换算（集中在 :data:`VOL_TO_SHARES` / :data:`AMOUNT_TO_YUAN`）：

- ``vol``（Tushare 手） × 100 = ``volume``（份）；
- ``amount``（Tushare 千元） × 1000 = ``amount``（元）。

成交使用**未复权** ``open``；统计使用 ``close_adj = close × adj_factor``
（收益率对复权比例常数不敏感，故无需"最新因子"基准）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

import pandas as pd

from data import validators
from data.tushare_client import TushareError, to_ts_date

VOL_TO_SHARES = 100      # 手 -> 份
AMOUNT_TO_YUAN = 1000    # 千元 -> 元

DAILY_DIR = "daily"
DIVIDENDS_DIR = "dividends"
CALENDAR_FILE = "calendar.parquet"
META_FILE = "metadata.json"

DAILY_COLUMNS = ["date", "open", "high", "low", "close", "pre_close",
                 "volume", "amount", "adj_factor", "close_adj"]
DIVIDEND_COLUMNS = ["ex_date", "div_cash"]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_daily(raw: pd.DataFrame, adj: Optional[pd.DataFrame], code: str) -> pd.DataFrame:
    """把 Tushare 原始日线与复权因子归一化为缓存规范列。"""
    if raw is None or len(raw) == 0:
        raise TushareError(f"{code} 日线为空")

    df = raw.copy()
    df["date"] = pd.to_datetime(df["trade_date"], format="%Y%m%d").dt.strftime("%Y-%m-%d")

    if adj is not None and len(adj):
        a = adj.copy()
        a["date"] = pd.to_datetime(a["trade_date"], format="%Y%m%d").dt.strftime("%Y-%m-%d")
        df = df.merge(a[["date", "adj_factor"]], on="date", how="left")
    else:
        df["adj_factor"] = 1.0

    df = df.sort_values("date").reset_index(drop=True)

    for col in ("open", "high", "low", "close", "pre_close"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df["volume"] = pd.to_numeric(df["vol"], errors="coerce") * VOL_TO_SHARES
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce") * AMOUNT_TO_YUAN
    df["adj_factor"] = pd.to_numeric(df["adj_factor"], errors="coerce").fillna(1.0)
    df["close_adj"] = df["close"] * df["adj_factor"]

    for col in DAILY_COLUMNS:
        if col not in df.columns:
            df[col] = pd.NA
    return df[DAILY_COLUMNS]


def normalize_dividends(raw: Optional[pd.DataFrame], code: str) -> pd.DataFrame:
    """把 Tushare ``fund_div`` 归一化为分红缓存列（``ex_date``/``div_cash``）。

    仅保留 ``div_proc == '实施'`` 的记录（预案/取消不计）；同一除息日去重。
    ``159941`` 这类份额拆分在 ``fund_div`` 中无记录，归一化结果为空表，
    拆分交由回测层依据复权因子变化判定。
    """
    if raw is None or len(raw) == 0 or "div_proc" not in raw.columns:
        return pd.DataFrame({c: pd.Series(dtype="object" if c == "ex_date" else "float64")
                             for c in DIVIDEND_COLUMNS})

    df = raw.copy()
    df = df[df["div_proc"].astype(str) == "实施"]
    df = df.dropna(subset=["ex_date"])
    df = df[df["ex_date"].astype(str).str.len() == 8]
    if len(df) == 0:
        return pd.DataFrame({c: pd.Series(dtype="object" if c == "ex_date" else "float64")
                             for c in DIVIDEND_COLUMNS})

    df["ex_date"] = pd.to_datetime(df["ex_date"], format="%Y%m%d").dt.strftime("%Y-%m-%d")
    df["div_cash"] = pd.to_numeric(df["div_cash"], errors="coerce")
    df = df[["ex_date", "div_cash"]].dropna().drop_duplicates(subset=["ex_date"])
    return df.sort_values("ex_date").reset_index(drop=True)


def download_security(client, instrument, start, end, cache_dir) -> dict:
    """下载单只证券并写入 Parquet；返回其 metadata 片段。"""
    cache_dir = Path(cache_dir)
    daily_dir = cache_dir / DAILY_DIR
    dividends_dir = cache_dir / DIVIDENDS_DIR
    daily_dir.mkdir(parents=True, exist_ok=True)
    dividends_dir.mkdir(parents=True, exist_ok=True)

    code = instrument.jq_code
    raw = client.fund_daily(code, start, end)
    adj = client.fund_adj(code, start, end)
    df = normalize_daily(raw, adj, code)

    report = validators.validate_daily(df, code)
    report.raise_if_invalid()

    path = daily_dir / f"{code}.parquet"
    df.to_parquet(path, index=False)

    div_df = normalize_dividends(client.fund_div(code, start, end), code)
    div_path = dividends_dir / f"{code}.parquet"
    div_df.to_parquet(div_path, index=False)

    return {
        "ts_code": instrument.ts_code,
        "name": instrument.name,
        "role": instrument.role,
        "rows": int(len(df)),
        "start": report.start,
        "end": report.end,
        "columns": list(df.columns),
        "path": str(path.relative_to(cache_dir)).replace("\\", "/"),
        "sha256": _sha256(path),
        "validation": report.summary(),
        "dividends": {
            "rows": int(len(div_df)),
            "path": str(div_path.relative_to(cache_dir)).replace("\\", "/"),
            "ex_dates": div_df["ex_date"].astype(str).tolist(),
        },
    }


def download_calendar(client, start, end, cache_dir, exchange: str = "SSE") -> dict:
    """下载并缓存交易日历。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    cal = client.trade_calendar(start, end, exchange=exchange)
    cal = cal.sort_values("cal_date").reset_index(drop=True)
    report = validators.validate_calendar(cal)
    report.raise_if_invalid()

    path = cache_dir / CALENDAR_FILE
    cal.to_parquet(path, index=False)
    return {
        "exchange": exchange,
        "rows": int(len(cal)),
        "start": to_ts_date(start),
        "end": to_ts_date(end),
        "path": CALENDAR_FILE,
        "sha256": _sha256(path),
        "validation": report.summary(),
    }


def download_all(client, instruments: Sequence, start, end, cache_dir) -> dict:
    """下载全证券池 + 日历，写入 ``metadata.json``。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    securities = {}
    for inst in instruments:
        securities[inst.jq_code] = download_security(client, inst, start, end, cache_dir)

    calendar_meta = download_calendar(client, start, end, cache_dir)

    meta = {
        "generated_at": _now_iso(),
        "range": {"start": to_ts_date(start), "end": to_ts_date(end)},
        "unit_conversion": {"vol_to_shares": VOL_TO_SHARES, "amount_to_yuan": AMOUNT_TO_YUAN},
        "calendar": calendar_meta,
        "securities": securities,
    }
    (cache_dir / META_FILE).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return meta


def _cli(argv=None) -> int:
    """命令行入口：``python -m data.downloader --start 2021-01-04 --end 2023-12-29``。"""
    import argparse

    from dotenv import load_dotenv

    from data.data_manager import load_instruments
    from data.tushare_client import TushareClient

    load_dotenv()
    parser = argparse.ArgumentParser(description="下载 Tushare 行情到本地 Parquet 缓存")
    parser.add_argument("--start", required=True, help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD")
    parser.add_argument("--cache-dir", default="data/cache")
    parser.add_argument("--probe", action="store_true", help="仅探测接口权限/字段，不下载")
    args = parser.parse_args(argv)

    client = TushareClient()
    instruments = load_instruments()

    if args.probe:
        report = client.probe(instruments[0].jq_code, args.start, args.end)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    meta = download_all(client, instruments, args.start, args.end, args.cache_dir)
    ok = all(s["validation"]["ok"] for s in meta["securities"].values())
    print(f"下载完成: {len(meta['securities'])} 只证券, 校验={'通过' if ok else '存在错误'}")
    for code, s in meta["securities"].items():
        print(f"  {code} rows={s['rows']} {s['start']}~{s['end']} ok={s['validation']['ok']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
