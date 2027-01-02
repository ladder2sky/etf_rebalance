"""实时行情适配器（设计文档 §5.2）。

多源**逐级回退**：**新浪 → 腾讯 → AKShare**。每只标的取**最新成交价**；
前一源未覆盖的标的交由下一源补齐；全部源都失败的标的记入 ``failed``，
调用方据此**跳过该标的**（保守口径，§6.3）。

- 记录**取价时刻时间戳**（``Quote.ts``，ISO8601，本机时钟）与**行情自身时间**
  （``Quote.quote_time``，源返回的成交时间，可能为空）；
- HTTP 层可注入（``http`` 参数），默认走 ``requests``，便于离线单元测试；
- 源函数**不抛异常**：任一源失败（网络/解析）返回空表，交由下一源兜底。

代码格式沿用项目主键**聚宽格式**（``XXXXXX.XSHG`` / ``XXXXXX.XSHE``，§2.2）。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

CODE_RE = re.compile(r"^(\d{6})\.(XSHG|XSHE)$")

SINA_URL = "https://hq.sinajs.cn/list="
TENCENT_URL = "https://qt.gtimg.cn/q="
SINA_HEADERS: Mapping[str, str] = {
    # 2021 年起新浪行情接口要求带 Referer。
    "Referer": "https://finance.sina.com.cn",
    "User-Agent": "Mozilla/5.0 (compatible; erc-live/0.1)",
}
TENCENT_HEADERS: Mapping[str, str] = {
    "User-Agent": "Mozilla/5.0 (compatible; erc-live/0.1)",
}
HTTP_TIMEOUT = 8.0

#: ``(url, headers) -> bytes``
HttpFetcher = Callable[[str, Mapping[str, str]], bytes]
#: ``codes -> {jq_code: (price, quote_time)}``
Source = Callable[[Sequence[str]], Dict[str, Tuple[float, str]]]

_ASSIGN_RE = re.compile(r'var hq_str_(\w+)="([^"]*)"')
_TENCENT_RE = re.compile(r'v_(\w+)="([^"]*)"')


@dataclass(frozen=True)
class Quote:
    """单只标的的实时快照。"""

    code: str
    price: float
    source: str
    ts: str
    quote_time: str = ""


@dataclass(frozen=True)
class QuoteBatch:
    """一次批量取价的结果。"""

    as_of: str
    quotes: Dict[str, Quote]
    failed: Tuple[str, ...]

    @property
    def prices(self) -> Dict[str, float]:
        return {code: q.price for code, q in self.quotes.items()}

    @property
    def sources(self) -> Dict[str, str]:
        return {code: q.source for code, q in self.quotes.items()}


# ---------------------------- 公共小工具 ----------------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _decode(raw: bytes) -> str:
    """新浪/腾讯行情为 GBK 编码；异常时回退 UTF-8（仅用 ASCII 字段，名称乱码无影响）。"""
    try:
        return raw.decode("gbk")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="ignore")


def _market_prefix(code: str) -> str:
    """聚宽代码 → 交易所前缀（``XSHG`` → ``sh``，``XSHE`` → ``sz``）。"""
    m = CODE_RE.match(code)
    if not m:
        raise ValueError(f"非法聚宽代码: {code!r}")
    return "sh" if m.group(2) == "XSHG" else "sz"


def _validate_codes(codes: Sequence[str]) -> List[str]:
    out: List[str] = []
    for code in codes:
        if not CODE_RE.match(str(code)):
            raise ValueError(f"非法聚宽代码: {code!r}")
        if code not in out:
            out.append(str(code))
    return out


def _clean_price(value) -> Optional[float]:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    return price


def requests_fetcher(url: str, headers: Mapping[str, str]) -> bytes:
    """默认 HTTP 取数（``requests``，带超时）。"""
    import requests  # 延迟导入，便于离线测试替换

    resp = requests.get(url, headers=dict(headers), timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.content


# ---------------------------- 新浪 ----------------------------
def parse_sina(raw: bytes, symbol_to_code: Mapping[str, str]) -> Dict[str, Tuple[float, str]]:
    """解析 ``hq.sinajs.cn`` 返回体。``fields[3]``=最新价，``[30]/[31]``=日期/时间。"""
    text = _decode(raw)
    out: Dict[str, Tuple[float, str]] = {}
    for symbol, payload in _ASSIGN_RE.findall(text):
        code = symbol_to_code.get(symbol)
        if code is None:
            continue
        fields = payload.split(",")
        if len(fields) < 4:
            continue
        price = _clean_price(fields[3])
        if price is None:  # 停牌/未开盘时最新价为 0
            continue
        quote_time = ""
        if len(fields) > 31:
            quote_time = f"{fields[30]} {fields[31]}".strip()
        out[code] = (price, quote_time)
    return out


def make_sina_source(http: HttpFetcher = requests_fetcher) -> Source:
    def source(codes: Sequence[str]) -> Dict[str, Tuple[float, str]]:
        try:
            symbol_to_code = {f"{_market_prefix(c)}{c[:6]}": c for c in codes}
            url = SINA_URL + ",".join(symbol_to_code)
            raw = http(url, SINA_HEADERS)
            return parse_sina(raw, symbol_to_code)
        except Exception:  # 任一源失败静默降级，交由下一源兜底
            return {}

    return source


# ---------------------------- 腾讯 ----------------------------
def parse_tencent(raw: bytes, symbol_to_code: Mapping[str, str]) -> Dict[str, Tuple[float, str]]:
    """解析 ``qt.gtimg.cn`` 返回体。``fields[3]``=最新价，``[30]``=时间（``YYYYMMDDHHMMSS``）。"""
    text = _decode(raw)
    out: Dict[str, Tuple[float, str]] = {}
    for symbol, payload in _TENCENT_RE.findall(text):
        code = symbol_to_code.get(symbol)
        if code is None:
            continue
        fields = payload.split("~")
        if len(fields) < 4:
            continue
        price = _clean_price(fields[3])
        if price is None:
            continue
        quote_time = ""
        if len(fields) > 30 and len(fields[30]) == 14:
            s = fields[30]
            quote_time = f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:{s[12:14]}"
        out[code] = (price, quote_time)
    return out


def make_tencent_source(http: HttpFetcher = requests_fetcher) -> Source:
    def source(codes: Sequence[str]) -> Dict[str, Tuple[float, str]]:
        try:
            symbol_to_code = {f"{_market_prefix(c)}{c[:6]}": c for c in codes}
            url = TENCENT_URL + ",".join(symbol_to_code)
            raw = http(url, TENCENT_HEADERS)
            return parse_tencent(raw, symbol_to_code)
        except Exception:
            return {}

    return source


# ---------------------------- AKShare（备选） ----------------------------
def akshare_source(codes: Sequence[str]) -> Dict[str, Tuple[float, str]]:
    """AKShare ETF/LOF 实时列表（可选依赖，未安装时返回空表）。"""

    def _collect() -> Dict[str, Tuple[float, str]]:
        import akshare as ak  # 可选依赖：未安装则跳过

        found: Dict[str, Tuple[float, str]] = {}
        for name in ("fund_etf_spot_em", "fund_lof_spot_em"):
            fn = getattr(ak, name, None)
            if fn is None:
                continue
            try:
                df = fn()
            except Exception:
                continue
            if df is None or len(df) == 0 or "代码" not in df.columns or "最新价" not in df.columns:
                continue
            for raw_code, raw_price in zip(df["代码"], df["最新价"]):
                price = _clean_price(raw_price)
                if price is None:
                    continue
                found[str(raw_code).zfill(6)] = (price, "")
        return found

    try:
        table = _collect()
    except Exception:
        return {}
    out: Dict[str, Tuple[float, str]] = {}
    for code in codes:
        hit = table.get(code[:6])
        if hit is not None:
            out[code] = hit
    return out


def default_sources(http: HttpFetcher = requests_fetcher) -> Tuple[Tuple[str, Source], ...]:
    return (
        ("sina", make_sina_source(http)),
        ("tencent", make_tencent_source(http)),
        ("akshare", akshare_source),
    )


# ---------------------------- 服务 ----------------------------
class QuoteService:
    """多源回退的批量取价服务。"""

    def __init__(
        self,
        sources: Optional[Sequence[Tuple[str, Source]]] = None,
        http: Optional[HttpFetcher] = None,
    ) -> None:
        if sources is None:
            sources = default_sources(http or requests_fetcher)
        self.sources: Tuple[Tuple[str, Source], ...] = tuple(sources)

    def fetch(self, codes: Sequence[str]) -> QuoteBatch:
        """按源优先级取价，返回已成功的 ``quotes`` 与未取到的 ``failed``（保持入参顺序）。"""
        wanted = _validate_codes(codes)
        now = _now_iso()
        resolved: Dict[str, Quote] = {}
        pending: List[str] = list(wanted)

        for name, source in self.sources:
            if not pending:
                break
            try:
                got = source(tuple(pending))
            except Exception:
                got = {}
            for code in pending:
                hit = got.get(code)
                if hit is None:
                    continue
                price = _clean_price(hit[0])
                if price is None:
                    continue
                resolved[code] = Quote(
                    code=code, price=price, source=name, ts=now,
                    quote_time=str(hit[1] or ""),
                )
            pending = [c for c in pending if c not in resolved]

        return QuoteBatch(as_of=now, quotes=resolved, failed=tuple(pending))


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行自检：``python -m live.realtime [代码...]``（默认取全部证券池）。"""
    import sys

    from data.data_manager import load_instruments

    args = list(sys.argv[1:] if argv is None else argv)
    codes = args or [i.jq_code for i in load_instruments()]
    batch = QuoteService().fetch(codes)
    print(f"as_of={batch.as_of}")
    for code in codes:
        q = batch.quotes.get(code)
        if q is None:
            print(f"  {code}  取价失败")
        else:
            print(f"  {code}  {q.price:.4f}  源={q.source}  行情时间={q.quote_time}")
    ok = len(batch.quotes)
    print(f"成功率 {ok}/{len(codes)}；失败={list(batch.failed)}")
    return 0 if not batch.failed else 1


if __name__ == "__main__":  # pragma: no cover - 手工自检入口
    raise SystemExit(main())
