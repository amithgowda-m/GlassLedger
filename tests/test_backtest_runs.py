"""
Backtest runs without any PostgreSQL schema change: each run trades on its own account (a new
row in the existing investors table) and its configuration, exact parameters and status are kept
in the MongoDB collection backtest_runs. Runs never contaminate each other.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest

from glassledger.domain.models import Tick
from glassledger.engine.broker import PaperBroker
from glassledger.engine.runner import Runner
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage

Q = Decimal("0.0001")


def make_dataset(n: int = 160, symbol: str | None = None, start_up: bool = False) -> dict:
    """Zig-zag prices that make rsi_v1 buy and sell several times (start_up: first leg rises, so RSI sells first)."""
    uid = uuid.uuid4().hex[:6]
    symbol = symbol or f"BT{uid.upper()}"
    name = f"bt_ds_{uid}"
    t0 = datetime(2025, 1, 2, 4, 0, tzinfo=timezone.utc)
    price, ticks = Decimal("100.00"), []
    for i in range(n):
        down = (i // 20) % 2 == 0
        if start_up:
            down = not down
        price += Decimal("-1.50") if down else Decimal("1.50")
        ticks.append(Tick(event_id=f"{name}_{i:04d}", symbol=symbol, price=price, volume=1000 + i,
                          timestamp=t0 + timedelta(minutes=15 * i)))
    MongoStorage().save_ticks(ticks, dataset_name=name)
    return {"name": name, "symbol": symbol, "ticks": ticks}


def run(dataset: dict, run_id: str | None = None, **kwargs) -> dict:
    run_id = run_id or f"bt_{uuid.uuid4().hex[:8]}"
    return Runner(broker=PaperBroker()).run_strategy(
        dataset_name=dataset["name"], strategy_id=kwargs.pop("strategy_id", "rsi_v1"), run_id=run_id,
        show_progress=False, **kwargs,
    )


def run_doc(run_id: str) -> dict:
    return MongoStorage().get_backtest_run(run_id)


@pytest.fixture(scope="module")
def ds():
    return make_dataset()


@pytest.fixture(scope="module")
def pg():
    return PostgresStorage()


def test_each_run_gets_its_own_account(ds, pg):
    a, b = run(ds), run(ds)
    ia, ib = run_doc(a["run_id"])["investor_id"], run_doc(b["run_id"])["investor_id"]
    assert ia != ib and 1 not in (ia, ib)
    # Same strategy, same data, same capital: same outcome, and no bleed-over between runs.
    assert a["wallet_balance"] == b["wallet_balance"]
    for rid, inv in ((a["run_id"], ia), (b["run_id"], ib)):
        owners = pg._query("SELECT DISTINCT investor_id FROM orders WHERE order_id LIKE %s", (f"ord_{rid}_%",))
        assert [o["investor_id"] for o in owners] == [inv]


def test_run_record_keeps_configuration_and_completion(ds, pg):
    s = run(ds, initial_capital=Decimal("250000"), quantity=5)
    d = run_doc(s["run_id"])
    assert (d["strategy_id"], d["strategy_type"], d["dataset_name"], d["symbol"]) == ("rsi_v1", "RSI_THRESHOLD", ds["name"], ds["symbol"])
    assert Decimal(str(d["initial_capital"])).quantize(Q) == Decimal("250000.0000")
    assert d["quantity_per_trade"] == 5 and d["status"] == "COMPLETED"
    assert d["ticks_evaluated"] == len(ds["ticks"]) and d["finished_at"] is not None
    assert d["strategy_fingerprint"] == "builtin:RSI_THRESHOLD"
    opening = pg._query("SELECT amount FROM capital_events WHERE investor_id = %s AND event_type = 'OPENING_BALANCE'",
                        (d["investor_id"],))[0]["amount"]
    assert Decimal(str(opening)).quantize(Q) == Decimal("250000.0000")
    qtys = {o["quantity"] for o in pg._query("SELECT quantity FROM orders WHERE investor_id = %s", (d["investor_id"],))}
    assert qtys == {5}


def test_parameters_are_stored_and_overrides_apply(ds):
    s = run(ds, parameters={"period": 7, "oversold": "25.0000"})
    assert run_doc(s["run_id"])["parameters"] == {"period": 7, "oversold": "25.0000", "overbought": "70.0000"}


def test_orders_belong_to_the_run_account_and_bar(ds, pg):
    s = run(ds)
    inv = run_doc(s["run_id"])["investor_id"]
    rows = pg._query("SELECT order_id, decision_ref FROM orders WHERE investor_id = %s", (inv,))
    assert rows, "the zig-zag dataset must produce orders"
    for o in rows:
        assert o["order_id"].startswith(f"ord_{s['run_id']}_")
        assert o["decision_ref"] == o["order_id"].replace("ord_", "dec_", 1)


def test_reusing_a_run_id_is_refused(ds):
    s = run(ds)
    with pytest.raises(ValueError, match="already exists"):
        run(ds, run_id=s["run_id"])


def test_multi_symbol_dataset_is_refused():
    a, b = make_dataset(40), make_dataset(40)
    MongoStorage().save_ticks(b["ticks"], dataset_name=a["name"])  # two symbols in one dataset
    with pytest.raises(ValueError, match="one symbol"):
        run(a)


def test_failed_run_is_marked_failed(ds):
    rid = f"bt_{uuid.uuid4().hex[:8]}"
    with pytest.raises(RuntimeError):
        run(ds, run_id=rid, fail_before_settlement_seq=5)
    d = run_doc(rid)
    assert d["status"] == "FAILED" and "INJECTED_FAILURE" in d["status_reason"]


def test_summary_reports_the_runs_own_account(ds, pg):
    s = run(ds)
    inv = run_doc(s["run_id"])["investor_id"]
    assert s["investor_id"] == inv
    acct = pg.get_investor_account(inv)
    assert Decimal(s["wallet_balance"]).quantize(Q) == Decimal(str(acct["wallet_balance"])).quantize(Q)
    assert Decimal(s["total_debit"]) == Decimal(s["total_credit"])


def test_postgres_schema_is_unchanged(pg):
    """This feature must not add or alter PostgreSQL tables."""
    if pg.is_sqlite_fallback:
        pytest.skip("checks the live PostgreSQL catalog")
    tables = {r["table_name"] for r in pg._query(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'")}
    assert tables == {"investors", "stocks", "holdings", "orders", "fills", "journal_entries",
                      "ledger_accounts", "capital_events", "schema_migrations"}
