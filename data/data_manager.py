"""数据管理 —— 读取 Parquet 缓存、证券池配置、面板对齐与预热区间（规划书 §7）。

只读缓存，不做网络访问；下载由 :mod:`data.downloader` 完成。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence, Tuple

import pandas as pd
import yaml

INSTRUMENTS_PATH = Path("config/instruments.yaml")
DEFAULT_CACHE_DIR = Path("data/cache")

BOND_ROLE = "bond"
ERC_ROLE = "erc"


@dataclass(frozen=True)
class Instrument:
    jq_code: str
    ts_code: str
    name: str
    role: str
    price_limit: float = 0.10
    # (生效日 ISO, 比例) 列表，用于按日期覆盖 price_limit
    price_limit_rules: Tuple[Tuple[str, float], ...] = ()


def load_instruments(path: Path | str = INSTRUMENTS_PATH) -> list:
    """从 ``config/instruments.yaml`` 载入证券池（唯一事实来源）。"""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    items = data.get("instruments", []) if isinstance(data, dict) else []
    out = []
    for it in items:
        rules = tuple(
            (str(r["effective_from"]), float(r["ratio"]))
            for r in it.get("price_limit_rules", [])
        )
        out.append(
            Instrument(
                jq_code=str(it["jq_code"]),
                ts_code=str(it["ts_code"]),
                name=str(it.get("name", "")),
                role=str(it["role"]),
                price_limit=float(it.get("price_limit", 0.10)),
                price_limit_rules=rules,
            )
        )
    return out


def resolve_price_limit(instrument: Instrument, trade_date: str) -> float:
    """返回该证券在 ``trade_date`` 生效的涨跌幅比例（默认 ``price_limit``）。"""
    ratio = instrument.price_limit
    best: Optional[str] = None
    for effective_from, rule_ratio in instrument.price_limit_rules:
        if trade_date >= effective_from and (best is None or effective_from > best):
            best = effective_from
            ratio = rule_ratio
    return ratio


class DataManager:
    """本地行情缓存的只读访问层。"""

    def __init__(self, cache_dir: Path | str = DEFAULT_CACHE_DIR) -> None:
        self.cache_dir = Path(cache_dir)

    # ---------- 交易日历 ----------
    def calendar(self) -> pd.DataFrame:
        path = self.cache_dir / "calendar.parquet"
        if not path.exists():
            raise FileNotFoundError(f"缺少交易日历缓存: {path}")
        return pd.read_parquet(path)

    def trading_days(self, start: Optional[str] = None, end: Optional[str] = None) -> list:
        """返回 ISO 日期（``YYYY-MM-DD``）的开放交易日列表。"""
        cal = self.calendar()
        open_days = cal.loc[cal["is_open"] == 1, "cal_date"].astype(str)
        iso = pd.to_datetime(open_days, format="%Y%m%d").dt.strftime("%Y-%m-%d")
        days = sorted(iso.tolist())
        if start is not None:
            days = [d for d in days if d >= start]
        if end is not None:
            days = [d for d in days if d <= end]
        return days

    # ---------- 日线 ----------
    def daily(self, jq_code: str) -> pd.DataFrame:
        path = self.cache_dir / "daily" / f"{jq_code}.parquet"
        if not path.exists():
            raise FileNotFoundError(f"缺少行情缓存: {path}")
        return pd.read_parquet(path)

    # ---------- 分红 ----------
    def dividends(self, jq_code: str) -> pd.DataFrame:
        """现金分红实施记录（``ex_date``/``div_cash``）；缺失时返回空表。"""
        path = self.cache_dir / "dividends" / f"{jq_code}.parquet"
        if not path.exists():
            return pd.DataFrame({"ex_date": pd.Series(dtype="object"),
                                 "div_cash": pd.Series(dtype="float64")})
        return pd.read_parquet(path)

    def dividend_map(self, jq_code: str) -> dict:
        """返回 ``{ex_date: div_cash}``（每份现金分红，元）。"""
        df = self.dividends(jq_code)
        if len(df) == 0:
            return {}
        return {str(e): float(c) for e, c in zip(df["ex_date"], df["div_cash"])}

    def missing_codes(self, codes: Iterable[str]) -> list:
        return [c for c in codes if not (self.cache_dir / "daily" / f"{c}.parquet").exists()]

    def ensure_ready(self, codes: Iterable[str]) -> None:
        """启动回测前检查证券池缓存完整（缺失即停止，不得静默填充）。"""
        missing = self.missing_codes(codes)
        if missing:
            raise FileNotFoundError(f"以下证券缺少行情缓存，回测停止: {missing}")

    # ---------- 面板 ----------
    def close_panel(
        self,
        codes: Sequence[str],
        start: Optional[str] = None,
        end: Optional[str] = None,
        *,
        adjusted: bool = True,
    ) -> pd.DataFrame:
        """对齐收盘价面板（index=date, columns=code）。

        ``adjusted=True`` 使用 ``close_adj``（复权，仅供统计）；
        ``adjusted=False`` 使用 ``close``（未复权，仅供观察）。
        """
        col = "close_adj" if adjusted else "close"
        frames = {}
        for code in codes:
            df = self.daily(code)
            frames[code] = df.set_index("date")[col]
        panel = pd.DataFrame(frames).sort_index()
        if start is not None:
            panel = panel[panel.index >= start]
        if end is not None:
            panel = panel[panel.index <= end]
        return panel

    def price_series(
        self,
        codes: Sequence[str],
        start: Optional[str] = None,
        end: Optional[str] = None,
        *,
        adjusted: bool = True,
    ) -> dict:
        """返回 ``{code: [价格...]}``，供动态协方差使用。"""
        panel = self.close_panel(codes, start, end, adjusted=adjusted)
        return {code: panel[code].tolist() for code in panel.columns}

    # ---------- 预热 ----------
    def warmup_start(self, start: str, n_days: int) -> str:
        """回测起始日前 ``n_days`` 个交易日（不足时返回最早可用日）。"""
        before = [d for d in self.trading_days(end=start) if d < start]
        if not before:
            return start
        return before[max(0, len(before) - n_days)]
