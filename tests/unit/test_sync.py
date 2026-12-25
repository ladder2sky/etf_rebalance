"""同步层单元测试（规划书 §10 / §11 / §14.2 本地部分，全程离线，无真实网络调用）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
import requests

from engine.account import Account
from engine.broker import Broker
from engine.models import Fill, TradeState
from storage.local_db import LocalDatabase
from storage.repositories import LocalStore, OutboxEvent
from sync.client import SyncClient
from sync.config import SyncConfig
from sync.errors import SyncError
from sync.service import SyncService

STATE = TradeState(paused=False, high_limit=Decimal("4.400"), low_limit=Decimal("3.600"))


# --------------------------------------------------------------------------- #
# HTTP 客户端
# --------------------------------------------------------------------------- #
class _Resp:
    def __init__(self, status: int, payload=None) -> None:
        self.status_code = status
        self._payload = payload
        self.content = b"{}" if payload is not None else b""

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class _FakeSession:
    """记录调用并按顺序返回预置响应的假会话。"""

    def __init__(self, responses=None, error: Exception | None = None) -> None:
        self.calls: list = []
        self._responses = list(responses or [])
        self._error = error

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self._error is not None:
            raise self._error
        if self._responses:
            return self._responses.pop(0)
        return _Resp(200, {"status": "ok"})


def _client(session: _FakeSession, **cfg) -> SyncClient:
    base = dict(enabled=True, base_url="https://worker.example/", auth_token="secret-token")
    base.update(cfg)
    return SyncClient(SyncConfig(**base), session=session)


def test_client_sends_bearer_auth_and_payload():
    session = _FakeSession([_Resp(200, {"status": "ok", "run_id": "r1"})])
    _client(session).create_run(
        run_id="r1", initial_cash="1000000",
        strategy_name="erc_etf", strategy_version="0.1.0",
        start_date="2021-01-04", end_date="2023-12-29",
    )
    method, url, kwargs = session.calls[0]
    assert method == "POST"
    assert url == "https://worker.example/api/v1/runs"
    assert kwargs["headers"]["authorization"] == "Bearer secret-token"
    assert kwargs["json"]["run_id"] == "r1"
    assert kwargs["json"]["initial_cash"] == "1000000"


def test_client_http_error_raises_sync_error_with_status():
    session = _FakeSession([_Resp(401, {"error": "unauthorized", "message": "bad token"})])
    with pytest.raises(SyncError) as excinfo:
        _client(session).get_run("r1")
    assert excinfo.value.status == 401
    assert "unauthorized" in str(excinfo.value)


def test_client_network_error_is_wrapped():
    session = _FakeSession(error=requests.ConnectionError("boom"))
    with pytest.raises(SyncError):
        _client(session).get_account("r1")


def test_client_get_uses_query_params():
    session = _FakeSession([_Resp(200, {"positions": []})])
    _client(session).get_positions("r1")
    _, url, kwargs = session.calls[0]
    assert url == "https://worker.example/api/v1/positions"
    assert kwargs["params"] == {"run_id": "r1"}


# --------------------------------------------------------------------------- #
# 同步服务（outbox 状态机）
# --------------------------------------------------------------------------- #
class _FakeClient:
    """可编排失败的假客户端。"""

    def __init__(self, fail_event_ids=(), fail_count: int = 0) -> None:
        self.fail = {eid: fail_count for eid in fail_event_ids}
        self.runs: list = []
        self.trades: list = []
        self.daily: list = []
        self.rebalance: list = []
        self.completed: list = []
        self.failed: list = []

    def create_run(self, **kwargs):
        self.runs.append(kwargs)
        return {"status": "ok"}

    def _gate(self, payload):
        eid = payload["event_id"]
        if self.fail.get(eid, 0) > 0:
            self.fail[eid] -= 1
            raise SyncError("network down")

    def sync_trade(self, payload):
        self._gate(payload)
        self.trades.append(payload["event_id"])

    def sync_daily_asset(self, payload):
        self.daily.append(payload["run_id"])

    def sync_rebalance_log(self, payload):
        self.rebalance.append(payload["run_id"])

    def complete_run(self, run_id):
        self.completed.append(run_id)

    def fail_run(self, run_id, message=None):
        self.failed.append((run_id, message))


@pytest.fixture()
def store():
    db = LocalDatabase(":memory:")
    yield LocalStore(db)
    db.close()


def _fill(acc, target_amount=1000, price="4.000") -> Fill:
    fill = Broker().execute(
        code="518880.XSHG", target_amount=target_amount,
        open_price=Decimal(price), trade_state=STATE, account=acc,
    )
    assert isinstance(fill, Fill)
    return fill


def _service(store, client, **cfg) -> SyncService:
    base = dict(
        enabled=True, base_url="https://w.example", auth_token="t",
        max_retries=3, retry_backoff_seconds=(0.0, 0.0, 0.0),
    )
    base.update(cfg)
    return SyncService(store, client, SyncConfig(**base), sleep=lambda _s: None)


def test_flush_delivers_run_then_trade_and_marks_synced(store):
    client = _FakeClient()
    service = _service(store, client)
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    acc = Account(initial_cash=Decimal("1000000"))
    fill = _fill(acc)
    acc.apply_fill(fill)
    event_id = store.record_trade(run_id="r1", trade_date=date(2021, 1, 4), fill=fill, account=acc)

    delivered = service.flush_pending()

    assert delivered == 2                      # run + trade
    assert [r["run_id"] for r in client.runs] == ["r1"]
    assert client.trades == [event_id]
    assert store.pending_events() == []
    statuses = store.db.connection.execute(
        "SELECT status FROM outbox_events"
    ).fetchall()
    assert all(row["status"] == "synced" for row in statuses)


def test_flush_retries_then_succeeds(store):
    client = _FakeClient(fail_event_ids=["evt-1"], fail_count=2)
    service = _service(store, client)
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    acc = Account(initial_cash=Decimal("1000000"))
    fill = _fill(acc)
    acc.apply_fill(fill)
    store.record_trade(run_id="r1", trade_date="2021-01-04", fill=fill, account=acc, event_id="evt-1")

    delivered = service.flush_pending()

    assert delivered == 2
    assert client.trades == ["evt-1"]
    row = store.db.connection.execute(
        "SELECT status, retry_count FROM outbox_events WHERE event_id='evt-1'"
    ).fetchone()
    assert row["status"] == "synced"
    assert row["retry_count"] == 2


def test_flush_pauses_and_keeps_pending_on_persistent_failure(store):
    client = _FakeClient(fail_event_ids=["evt-1"], fail_count=99)
    service = _service(store, client, pause_backtest_on_sync_failure=True)
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    acc = Account(initial_cash=Decimal("1000000"))
    fill = _fill(acc)
    acc.apply_fill(fill)
    store.record_trade(run_id="r1", trade_date="2021-01-04", fill=fill, account=acc, event_id="evt-1")

    with pytest.raises(SyncError):
        service.flush_pending()

    row = store.db.connection.execute(
        "SELECT status FROM outbox_events WHERE event_id='evt-1'"
    ).fetchone()
    assert row["status"] == "pending"          # 未确认同步的事件必须保留
    # run 事件已在前一步成功，trade 仍待重试
    assert store.db.connection.execute("SELECT COUNT(*) AS n FROM local_trades").fetchone()["n"] == 1


def test_flush_continues_when_pause_disabled(store):
    client = _FakeClient(fail_event_ids=["evt-1"], fail_count=99)
    service = _service(store, client, pause_backtest_on_sync_failure=False)
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    acc = Account(initial_cash=Decimal("1000000"))
    fill = _fill(acc)
    acc.apply_fill(fill)
    store.record_trade(run_id="r1", trade_date="2021-01-04", fill=fill, account=acc, event_id="evt-1")

    delivered = service.flush_pending()        # 不抛异常

    assert delivered == 1                      # 仅 run 事件成功
    row = store.db.connection.execute(
        "SELECT status, retry_count FROM outbox_events WHERE event_id='evt-1'"
    ).fetchone()
    assert row["status"] == "pending" and row["retry_count"] >= 1


def test_recovery_resumes_pending_after_restart(store):
    # 第一次运行：Worker 不可用，事件保留 pending
    client = _FakeClient(fail_event_ids=["evt-1"], fail_count=99)
    service = _service(store, client, pause_backtest_on_sync_failure=False)
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    acc = Account(initial_cash=Decimal("1000000"))
    fill = _fill(acc)
    acc.apply_fill(fill)
    store.record_trade(run_id="r1", trade_date="2021-01-04", fill=fill, account=acc, event_id="evt-1")
    service.flush_pending()
    assert [e.event_id for e in store.pending_events()] == ["evt-1"]

    # 模拟重启：同一本地库复用，换一个可用的客户端补投
    recovered = _FakeClient()
    delivered = _service(store, recovered).flush_pending()
    assert delivered == 1 and recovered.trades == ["evt-1"]
    assert store.pending_events() == []


def test_dispatch_unknown_event_type_raises(store):
    service = _service(store, _FakeClient())
    with pytest.raises(SyncError):
        service._dispatch(
            OutboxEvent(event_id="x", run_id="r1", event_type="unknown", payload={})
        )
