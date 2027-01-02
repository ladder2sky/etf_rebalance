"""实时行情适配器单元测试（全程离线，HTTP 以假响应注入）。"""

from __future__ import annotations

import pytest

from live.realtime import (
    QuoteService,
    make_sina_source,
    make_tencent_source,
    parse_sina,
    parse_tencent,
)

BOND = "511260.XSHG"
ETF = "159915.XSHE"
LOF = "162719.XSHE"


def _sina_payload(symbol: str, price: str, date: str = "2027-01-01", time: str = "15:00:00") -> bytes:
    fields = [""] * 33
    fields[0] = "标的"
    fields[1], fields[2], fields[3] = price, price, price
    fields[30], fields[31] = date, time
    return f'var hq_str_{symbol}="{",".join(fields)}";'.encode("gbk")


def _tencent_payload(symbol: str, price: str, time: str = "20270101150000") -> bytes:
    fields = [""] * 40
    fields[0], fields[1], fields[3] = "1", "标的", price
    fields[30] = time
    return f'v_{symbol}="{"~".join(fields)}";'.encode("gbk")


# ============================ 解析 ============================
def test_parse_sina_fields():
    raw = _sina_payload("sh511260", "10.520")
    got = parse_sina(raw, {"sh511260": BOND})
    assert got == {BOND: (10.520, "2027-01-01 15:00:00")}


def test_parse_sina_skips_zero_price():
    raw = _sina_payload("sh511260", "0.000")
    assert parse_sina(raw, {"sh511260": BOND}) == {}


def test_parse_tencent_fields():
    raw = _tencent_payload("sz159915", "2.031")
    got = parse_tencent(raw, {"sz159915": ETF})
    assert got == {ETF: (2.031, "2027-01-01 15:00:00")}


def test_parse_tencent_unknown_symbol_ignored():
    raw = _tencent_payload("sz000000", "1.0")
    assert parse_tencent(raw, {"sz159915": ETF}) == {}


# ============================ 多源回退 ============================
def _http(routes: dict, calls: list):
    def fetcher(url: str, headers):
        calls.append(url)
        for key, body in routes.items():
            if key in url:
                return body
        raise RuntimeError("unexpected url")

    return fetcher


def test_service_prefers_sina():
    calls: list = []
    body = _sina_payload("sh511260", "10.520") + _sina_payload("sz159915", "2.031")
    svc = QuoteService(
        sources=[
            ("sina", make_sina_source(_http({"sinajs": body}, calls))),
            ("tencent", make_tencent_source(_http({"gtimg": b""}, calls))),
        ]
    )
    batch = svc.fetch([BOND, ETF])
    assert batch.prices == {BOND: 10.520, ETF: 2.031}
    assert batch.sources == {BOND: "sina", ETF: "sina"}
    assert batch.failed == ()
    assert len(calls) == 1  # 新浪全覆盖，不回退


def test_service_falls_back_to_tencent():
    calls: list = []
    sina_body = _sina_payload("sh511260", "10.520")  # 只给债券
    tencent_body = _tencent_payload("sz159915", "2.031")  # 补创业板 + LOF
    svc = QuoteService(
        sources=[
            ("sina", make_sina_source(_http({"sinajs": sina_body}, calls))),
            ("tencent", make_tencent_source(_http({"gtimg": tencent_body}, calls))),
        ]
    )
    batch = svc.fetch([BOND, ETF])
    assert batch.prices == {BOND: 10.520, ETF: 2.031}
    assert batch.sources == {BOND: "sina", ETF: "tencent"}
    assert len(calls) == 2


def test_service_reports_failed_codes():
    svc = QuoteService(
        sources=[
            ("sina", make_sina_source(_http({"sinajs": _sina_payload("sh511260", "10.52")}, []))),
            ("tencent", make_tencent_source(_http({"gtimg": _tencent_payload("sz159915", "2.03")}, []))),
        ]
    )
    batch = svc.fetch([BOND, ETF, LOF])
    assert LOF in batch.failed
    assert set(batch.prices) == {BOND, ETF}


def test_service_source_exception_is_contained():
    def boom(url, headers):
        raise RuntimeError("network down")

    svc = QuoteService(
        sources=[
            ("sina", make_sina_source(boom)),
            ("tencent", make_tencent_source(_http({"gtimg": _tencent_payload("sz162719", "1.234")}, []))),
        ]
    )
    batch = svc.fetch([LOF])
    assert batch.prices == {LOF: 1.234}
    assert batch.sources[LOF] == "tencent"


def test_service_rejects_invalid_code():
    svc = QuoteService(sources=[])
    with pytest.raises(ValueError):
        svc.fetch(["162719.SZ"])


def test_quote_carries_timestamp():
    svc = QuoteService(
        sources=[("sina", make_sina_source(_http({"sinajs": _sina_payload("sh511260", "10.52")}, [])))]
    )
    quote = svc.fetch([BOND]).quotes[BOND]
    assert quote.ts  # 取价时刻非空
    assert quote.quote_time == "2027-01-01 15:00:00"
