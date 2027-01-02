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
from datetime import datetime, timedelta, timezone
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

# 缓存缺失（首次落地）时的默认起始日，与历史全量下载口径一致。
DEFAULT_START = "2019-09-01"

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


def _day_after(iso: str) -> str:
    """ISO 日期次日（``2021-01-04`` -> ``2021-01-05``）。"""
    return (datetime.strptime(str(iso)[:10], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")


def _ts_day_after(ts: str) -> str:
    """``YYYYMMDD`` 次日（用于日历增量）。"""
    return (datetime.strptime(str(ts)[:8], "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")


def _ts_to_iso(ts: str) -> str:
    """``YYYYMMDD`` -> ``YYYY-MM-DD``。"""
    return datetime.strptime(str(ts)[:8], "%Y%m%d").strftime("%Y-%m-%d")


def _read_parquet(path: Path) -> Optional[pd.DataFrame]:
    """读取已落库的缓存；缺失或损坏时返回 ``None``（按缺失处理，回退全量区间）。"""
    if not path.exists():
        return None
    try:
        df = pd.read_parquet(path)
    except Exception:  # noqa: BLE001 - 缓存损坏不致命，按缺失重下
        return None
    return df if len(df) else None


def _merge(existing: Optional[pd.DataFrame], fresh: Optional[pd.DataFrame], key: str) -> Optional[pd.DataFrame]:
    """按 ``key`` 合并新旧数据：去重保留新值、按 ``key`` 升序；两处皆空返回 ``None``。"""
    parts = [p for p in (existing, fresh) if p is not None and len(p)]
    if not parts:
        return None
    if len(parts) == 1:
        merged = parts[0].copy()
    else:
        old, new = parts
        columns = list(new.columns)
        for col in columns:
            if col not in old.columns:
                old = old.assign(**{col: pd.NA})
        merged = pd.concat([old[columns], new], ignore_index=True)
    return merged.drop_duplicates(subset=[key], keep="last").sort_values(key).reset_index(drop=True)


def refresh_security(
    client, instrument, end, cache_dir, *, default_start: str = DEFAULT_START
) -> dict:
    """**增量**刷新单只证券的日线与分红：只拉取缓存末尾之后的数据并合并。

    与 :func:`download_security` 的区别：不覆盖历史，先读已有 Parquet 取末尾日期，
    仅请求 ``[末尾次日, end]``；按 ``date``（分红按 ``ex_date``）去重后升序覆写。
    缓存缺失时从 ``default_start`` 全量补全。
    """
    cache_dir = Path(cache_dir)
    daily_dir = cache_dir / DAILY_DIR
    dividends_dir = cache_dir / DIVIDENDS_DIR
    daily_dir.mkdir(parents=True, exist_ok=True)
    dividends_dir.mkdir(parents=True, exist_ok=True)
    code = instrument.jq_code

    # ---------- 日线 ----------
    daily_path = daily_dir / f"{code}.parquet"
    existing = _read_parquet(daily_path)
    start = default_start if existing is None else _day_after(str(existing["date"].max()))

    fresh: Optional[pd.DataFrame] = None
    if start <= end:
        raw = client.fund_daily(code, start, end)
        if raw is not None and len(raw):
            fresh = normalize_daily(raw, client.fund_adj(code, start, end), code)

    daily = _merge(existing, fresh, "date")
    if daily is None:
        raise TushareError(f"{code} 无可用日线数据（缓存缺失且区间 {start}~{end} 无返回）")

    report = validators.validate_daily(daily, code)
    report.raise_if_invalid()
    daily.to_parquet(daily_path, index=False)

    # ---------- 分红 ----------
    div_path = dividends_dir / f"{code}.parquet"
    existing_div = _read_parquet(div_path)
    div_start = default_start if existing_div is None else _day_after(str(existing_div["ex_date"].max()))

    fresh_div: Optional[pd.DataFrame] = None
    if div_start <= end:
        candidate = normalize_dividends(client.fund_div(code, div_start, end), code)
        fresh_div = candidate if len(candidate) else None

    div = _merge(existing_div, fresh_div, "ex_date")
    if div is None:
        div = normalize_dividends(None, code)
    div.to_parquet(div_path, index=False)

    return {
        "ts_code": instrument.ts_code,
        "name": instrument.name,
        "role": instrument.role,
        "rows": int(len(daily)),
        "start": report.start,
        "end": report.end,
        "columns": list(daily.columns),
        "path": str(daily_path.relative_to(cache_dir)).replace("\\", "/"),
        "sha256": _sha256(daily_path),
        "validation": report.summary(),
        "refreshed_from": start,
        "dividends": {
            "rows": int(len(div)),
            "path": str(div_path.relative_to(cache_dir)).replace("\\", "/"),
            "ex_dates": div["ex_date"].astype(str).tolist(),
        },
    }


def refresh_calendar(
    client, end, cache_dir, *, default_start: str = DEFAULT_START, exchange: str = "SSE"
) -> dict:
    """**增量**刷新交易日历：只拉取缓存末尾之后的日历，合并去重后覆写。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / CALENDAR_FILE

    existing = _read_parquet(path)
    start = to_ts_date(default_start) if existing is None else _ts_day_after(str(existing["cal_date"].max()))
    end_ts = to_ts_date(end)

    fresh: Optional[pd.DataFrame] = None
    if start <= end_ts:
        cal = client.trade_calendar(start, end_ts, exchange=exchange)
        if cal is not None and len(cal):
            fresh = cal.sort_values("cal_date").reset_index(drop=True)

    calendar = _merge(existing, fresh, "cal_date")
    if calendar is None:
        raise TushareError("交易日历缓存缺失且无返回数据")

    report = validators.validate_calendar(calendar)
    report.raise_if_invalid()
    calendar.to_parquet(path, index=False)

    return {
        "exchange": exchange,
        "rows": int(len(calendar)),
        "start": str(calendar["cal_date"].min()),
        "end": str(calendar["cal_date"].max()),
        "path": CALENDAR_FILE,
        "sha256": _sha256(path),
        "validation": report.summary(),
    }


def refresh_all(
    client, instruments: Sequence, end, cache_dir, *, default_start: str = DEFAULT_START
) -> dict:
    """**增量**刷新全证券池 + 日历，并更新 ``metadata.json``。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    securities = {
        inst.jq_code: refresh_security(client, inst, end, cache_dir, default_start=default_start)
        for inst in instruments
    }
    calendar_meta = refresh_calendar(client, end, cache_dir, default_start=default_start)

    starts = [s["start"] for s in securities.values() if s.get("start")]
    meta = {
        "generated_at": _now_iso(),
        "range": {
            "start": to_ts_date(min(starts)) if starts else to_ts_date(default_start),
            "end": to_ts_date(end),
        },
        "unit_conversion": {"vol_to_shares": VOL_TO_SHARES, "amount_to_yuan": AMOUNT_TO_YUAN},
        "calendar": calendar_meta,
        "securities": securities,
    }
    (cache_dir / META_FILE).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return meta


def _cli(argv=None) -> int:
    """命令行入口：``python -m data.downloader --start 2021-01-04 --end 2023-12-29``。

    增量模式：``python -m data.downloader --refresh --end 2026-12-31``
    （只拉取缓存末尾之后的数据；缓存缺失时从 ``--start`` 或 ``DEFAULT_START`` 补全）。
    """
    import argparse

    from dotenv import load_dotenv

    from data.data_manager import load_instruments
    from data.tushare_client import TushareClient

    load_dotenv()
    parser = argparse.ArgumentParser(description="下载 Tushare 行情到本地 Parquet 缓存")
    parser.add_argument("--start", help="起始日期 YYYY-MM-DD（全量必填；增量时作为补历史的起点）")
    parser.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD")
    parser.add_argument("--cache-dir", default="data/cache")
    parser.add_argument("--refresh", action="store_true", help="增量刷新：只拉取缓存末尾之后的数据")
    parser.add_argument("--probe", action="store_true", help="仅探测接口权限/字段，不下载")
    args = parser.parse_args(argv)

    client = TushareClient()
    instruments = load_instruments()

    if args.probe:
        code = instruments[0].jq_code
        report = client.probe(code, args.start or DEFAULT_START, args.end)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.refresh:
        meta = refresh_all(
            client, instruments, args.end, args.cache_dir,
            default_start=args.start or DEFAULT_START,
        )
        label = "增量刷新"
    else:
        if not args.start:
            parser.error("--start 为必填（除非使用 --refresh）")
        meta = download_all(client, instruments, args.start, args.end, args.cache_dir)
        label = "全量下载"

    ok = all(s["validation"]["ok"] for s in meta["securities"].values())
    print(f"{label}完成: {len(meta['securities'])} 只证券, 校验={'通过' if ok else '存在错误'}")
    for code, s in meta["securities"].items():
        print(f"  {code} rows={s['rows']} {s['start']}~{s['end']} ok={s['validation']['ok']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
