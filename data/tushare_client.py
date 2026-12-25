"""Tushare Pro 客户端 —— 集中本项目全部 Tushare 调用（规划书 §7.1）。

约定：

- 密钥读取环境变量 ``TUSHARE_TOKEN``（由上层用 python-dotenv 载入 ``.env``）；
- 日期参数使用 Tushare 口径 ``YYYYMMDD`` 字符串；
- 证券代码：项目内部统一聚宽格式（``.XSHG``/``.XSHE``/``.XBSE``），与 Tushare
  格式（``.SH``/``.SZ``/``.BJ``）之间用 :func:`to_ts_code` / :func:`to_jq_code` 转换；
- ``fund_daily`` 的 ``vol`` 单位为**手**（1 手 = 100 份），``amount`` 单位为**千元**；
  换算为基准单位（份、元）在 :mod:`data.downloader` 中集中完成。

接口与字段以实际账户权限和 Tushare 官方文档为准；:meth:`TushareClient.probe`
用于在真实账户下探测可用性。
"""

from __future__ import annotations

import os
import time
from typing import Optional

import pandas as pd

_SUFFIX_TO_TS = {"XSHG": "SH", "XSHE": "SZ", "XBSE": "BJ"}
_SUFFIX_TO_JQ = {v: k for k, v in _SUFFIX_TO_TS.items()}


def to_ts_code(jq_code: str) -> str:
    """聚宽代码 -> Tushare 代码（``511260.XSHG`` -> ``511260.SH``）。"""
    code, _, suffix = jq_code.rpartition(".")
    if suffix not in _SUFFIX_TO_TS:
        raise ValueError(f"无法识别的聚宽后缀: {jq_code}")
    return f"{code}.{_SUFFIX_TO_TS[suffix]}"


def to_jq_code(ts_code: str) -> str:
    """Tushare 代码 -> 聚宽代码。"""
    code, _, suffix = ts_code.rpartition(".")
    if suffix not in _SUFFIX_TO_JQ:
        raise ValueError(f"无法识别的 Tushare 后缀: {ts_code}")
    return f"{code}.{_SUFFIX_TO_JQ[suffix]}"


def to_ts_date(value) -> str:
    """把 ``date``/``datetime``/ISO 字符串统一为 ``YYYYMMDD``。"""
    if hasattr(value, "strftime"):
        return value.strftime("%Y%m%d")
    return str(value).replace("-", "")[:8]


class TushareError(RuntimeError):
    """Tushare 调用失败（缺密钥、网络错误或接口不可用）。"""


class TushareClient:
    """Tushare Pro 轻量封装，带有限重试。"""

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        max_retries: int = 3,
        retry_sleep: float = 1.0,
    ) -> None:
        self._token = token or os.environ.get("TUSHARE_TOKEN") or None
        if not self._token:
            raise TushareError("缺少 TUSHARE_TOKEN：请在 .env 中配置")
        self.max_retries = max_retries
        self.retry_sleep = retry_sleep
        self._pro = None

    @property
    def pro(self):
        if self._pro is None:
            import tushare as ts

            self._pro = ts.pro_api(self._token)
        return self._pro

    def _call(self, api: str, **kwargs) -> pd.DataFrame:
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return getattr(self.pro, api)(**kwargs)
            except Exception as exc:  # noqa: BLE001 - 网络/权限错误统一重试
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(self.retry_sleep * attempt)
        raise TushareError(f"Tushare 接口 {api} 调用失败: {last_exc}")

    # ---------- 交易日历 ----------
    def trade_calendar(self, start, end, exchange: str = "SSE") -> pd.DataFrame:
        return self._call(
            "trade_cal", exchange=exchange,
            start_date=to_ts_date(start), end_date=to_ts_date(end),
        )

    # ---------- 场内基金未复权日线 ----------
    def fund_daily(self, jq_code: str, start, end) -> pd.DataFrame:
        return self._call(
            "fund_daily", ts_code=to_ts_code(jq_code),
            start_date=to_ts_date(start), end_date=to_ts_date(end),
        )

    # ---------- 基金复权因子 ----------
    def fund_adj(self, jq_code: str, start, end) -> pd.DataFrame:
        return self._call(
            "fund_adj", ts_code=to_ts_code(jq_code),
            start_date=to_ts_date(start), end_date=to_ts_date(end),
        )

    # ---------- 基金分红（含拆分/分红实施记录） ----------
    def fund_div(self, jq_code: str, start, end) -> pd.DataFrame:
        return self._call(
            "fund_div", ts_code=to_ts_code(jq_code),
            start_date=to_ts_date(start), end_date=to_ts_date(end),
        )

    # ---------- 场内基金基础信息 ----------
    def fund_basic(self, market: str = "E") -> pd.DataFrame:
        return self._call("fund_basic", market=market)

    # ---------- 停复牌 ----------
    def suspend(self, jq_code: str, start, end) -> pd.DataFrame:
        return self._call(
            "suspend_d", ts_code=to_ts_code(jq_code),
            start_date=to_ts_date(start), end_date=to_ts_date(end),
        )

    # ---------- 权限/字段探测 ----------
    def probe(self, jq_code: str, start, end) -> dict:
        """在真实账户下探测各接口可用性与返回字段（用于阶段验收）。"""
        probes = {
            "trade_cal": lambda: self.trade_calendar(start, start),
            "fund_daily": lambda: self.fund_daily(jq_code, start, end),
            "fund_adj": lambda: self.fund_adj(jq_code, start, end),
            "fund_div": lambda: self.fund_div(jq_code, start, end),
            "fund_basic": lambda: self.fund_basic(),
            "suspend_d": lambda: self.suspend(jq_code, start, end),
        }
        report: dict = {}
        for name, fn in probes.items():
            try:
                df = fn()
                report[name] = {"ok": True, "rows": int(len(df)), "columns": list(df.columns)}
            except Exception as exc:  # noqa: BLE001
                report[name] = {"ok": False, "error": str(exc)}
        return report
