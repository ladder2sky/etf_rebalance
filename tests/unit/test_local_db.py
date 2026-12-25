"""本地 SQLite 账本测试（规划书 §10 / §14.2 本地部分）。"""

import sqlite3
from datetime import date
from decimal import Decimal

import pytest

from engine.account import Account
from engine.broker import Broker
from engine.models import Fill, TradeState
from storage.local_db import LocalDatabase
from storage.repositories import LocalStore

STATE = TradeState(paused=False, high_limit=Decimal("4.400"), low_limit=Decimal("3.600"))


@pytest.fixture()
def store():
    db = LocalDatabase(":memory:")
    yield LocalStore(db)
    db.close()


def _make_fill(acc, target_amount, open_price="4.000"):
    fill = Broker().execute(
        code="518880.XSHG",
        target_amount=target_amount,
        open_price=Decimal(open_price),
        trade_state=STATE,
        account=acc,
    )
    assert isinstance(fill, Fill)
    return fill


def test_create_run_creates_account(store):
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    row = store.db.connection.execute(
        "SELECT initial_cash, cash, total_value, version FROM local_accounts WHERE run_id='r1'"
    ).fetchone()
    assert row["cash"] == "1000000"
    assert row["version"] == 0


def test_record_trade_writes_all_rows_atomically(store):
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    acc = Account(initial_cash=Decimal("1000000"))
    fill = _make_fill(acc, target_amount=1000)
    acc.apply_fill(fill)
    event_id = store.record_trade(run_id="r1", trade_date=date(2021, 1, 4), fill=fill, account=acc)

    conn = store.db.connection
    trade = conn.execute("SELECT * FROM local_trades WHERE event_id=?", (event_id,)).fetchone()
    assert trade["quantity"] == 1000
    assert trade["fill_price"] == "4.0080"
    assert trade["cash_change"] == "-4013.00"

    ledger = conn.execute("SELECT * FROM local_cash_ledger WHERE event_id=?", (event_id,)).fetchone()
    assert ledger["balance_after"] == "995987.00"

    account = conn.execute("SELECT cash, version FROM local_accounts WHERE run_id='r1'").fetchone()
    assert account["cash"] == "995987.00"
    assert account["version"] == 1

    pos = conn.execute("SELECT quantity, sellable FROM local_positions WHERE run_id='r1' AND code='518880.XSHG'").fetchone()
    assert pos["quantity"] == 1000

    outbox = conn.execute("SELECT status, event_type FROM outbox_events WHERE event_id=?", (event_id,)).fetchone()
    assert outbox["status"] == "pending"
    assert outbox["event_type"] == "trade"


def test_duplicate_event_id_rolls_back(store):
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    acc = Account(initial_cash=Decimal("1000000"))
    fill = _make_fill(acc, target_amount=1000)
    acc.apply_fill(fill)
    store.record_trade(run_id="r1", trade_date="2021-01-04", fill=fill, account=acc, event_id="evt-1")

    acc2 = Account(initial_cash=Decimal("1000000"))
    fill2 = _make_fill(acc2, target_amount=1000)
    acc2.apply_fill(fill2)
    with pytest.raises(sqlite3.IntegrityError):
        store.record_trade(run_id="r1", trade_date="2021-01-05", fill=fill2, account=acc2, event_id="evt-1")

    count = store.db.connection.execute("SELECT COUNT(*) AS n FROM local_trades").fetchone()["n"]
    assert count == 1


def test_save_daily_asset_upsert(store):
    from engine.valuation import Valuator

    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    acc = Account(initial_cash=Decimal("1000000"))
    valuator = Valuator(acc)
    snap = valuator.snapshot(date(2021, 1, 4))
    store.save_daily_asset(run_id="r1", valuation=snap)
    store.save_daily_asset(run_id="r1", valuation=valuator.snapshot(date(2021, 1, 4)))
    rows = store.db.connection.execute("SELECT COUNT(*) AS n FROM local_daily_assets").fetchone()["n"]
    assert rows == 1


# ============================ Outbox 状态机（规划书 §10） ============================
def test_create_run_enqueues_run_event_before_trades(store):
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    acc = Account(initial_cash=Decimal("1000000"))
    fill = _make_fill(acc, target_amount=1000)
    acc.apply_fill(fill)
    store.record_trade(run_id="r1", trade_date="2021-01-04", fill=fill, account=acc)

    events = store.pending_events()
    assert [e.event_type for e in events] == ["run", "trade"]      # run 必须先于 trade
    assert events[0].event_id == "run:r1"
    assert events[0].payload["initial_cash"] == "1000000"


def test_save_daily_asset_enqueues_daily_event(store):
    from engine.valuation import Valuator

    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    valuator = Valuator(Account(initial_cash=Decimal("1000000")))
    store.save_daily_asset(run_id="r1", valuation=valuator.snapshot(date(2021, 1, 4)))
    store.save_daily_asset(run_id="r1", valuation=valuator.snapshot(date(2021, 1, 4)))

    daily = [e for e in store.pending_events() if e.event_type == "daily_asset"]
    assert len(daily) == 1                                          # 唯一 event_id 覆盖，不重复入队
    assert daily[0].event_id == "daily:r1:2021-01-04"
    assert daily[0].payload["trade_date"] == "2021-01-04"


def test_record_rebalance_log_writes_and_enqueues(store):
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    store.record_rebalance_log(
        run_id="r1", trade_date="2021-01-04", triggered=True,
        max_deviation=0.12, threshold=0.05, detail={"weights": {"518880.XSHG": 0.6}},
    )
    row = store.db.connection.execute("SELECT * FROM local_rebalance_logs").fetchone()
    assert row["triggered"] == 1 and row["max_deviation"] == "0.12"

    events = [e for e in store.pending_events() if e.event_type == "rebalance_log"]
    assert len(events) == 1 and events[0].payload["triggered"] is True


def test_mark_synced_and_record_failure_transitions(store):
    store.create_run(run_id="r1", initial_cash=Decimal("1000000"))
    assert [e.event_id for e in store.pending_events()] == ["run:r1"]

    store.record_sync_failure("run:r1", "network down")
    row = store.db.connection.execute(
        "SELECT status, retry_count, last_error FROM outbox_events WHERE event_id='run:r1'"
    ).fetchone()
    assert row["status"] == "pending" and row["retry_count"] == 1
    assert row["last_error"] == "network down"

    store.mark_synced("run:r1")
    row = store.db.connection.execute(
        "SELECT status, synced_at FROM outbox_events WHERE event_id='run:r1'"
    ).fetchone()
    assert row["status"] == "synced" and row["synced_at"] is not None
    assert store.pending_events() == []
