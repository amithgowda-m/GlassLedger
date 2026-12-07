"""
Backtest results: equity curve, trade list and metrics are derived from the ledger (PostgreSQL)
and the decision log (MongoDB), and must agree with the run's account to the paisa.
"""
from decimal import Decimal
import uuid

import pytest

from glassledger.analytics.backtest import run_equity, run_metrics, run_trades
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage
from tests.test_backtest_runs import make_dataset, run

Q = Decimal("0.0001")


@pytest.fixture(scope="module")
def done():
    ds = make_dataset(200, start_up=True)  # RSI sells first, with no shares held -> a rejected order
    s = run(ds, quantity=50, initial_capital=Decimal("10000"))
    return {"ds": ds, "summary": s, "pg": PostgresStorage(), "mongo": MongoStorage()}


def test_equity_curve_ends_at_cash_plus_position_value(done):
    pg, s, ds = done["pg"], done["summary"], done["ds"]
    curve = run_equity(pg, done["mongo"], s["run_id"])
    assert len(curve) == len(ds["ticks"])
    last = curve[-1]
    inv = pg.get_investor_account(s["investor_id"])
    held = pg._query("SELECT quantity FROM holdings WHERE investor_id = %s", (s["investor_id"],))
    qty = held[0]["quantity"] if held else 0
    expected = Decimal(str(inv["wallet_balance"])) + qty * ds["ticks"][-1].price
    assert last["equity"].quantize(Q) == expected.quantize(Q)
    assert last["position"] == qty
    assert curve[0]["equity"].quantize(Q) == Decimal("10000").quantize(Q)


def test_drawdown_is_never_positive_and_matches_running_peak(done):
    curve = run_equity(done["pg"], done["mongo"], done["summary"]["run_id"])
    peak = Decimal("0")
    for p in curve:
        peak = max(peak, p["equity"])
        assert p["drawdown_pct"] <= 0
        assert abs(p["drawdown_pct"] - (p["equity"] / peak - 1) * 100) < Decimal("0.0001")


def test_trade_list_matches_the_ledger(done):
    pg, s = done["pg"], done["summary"]
    trades = run_trades(pg, done["mongo"], s["run_id"])
    filled = [t for t in trades if t["status"] == "FILLED"]
    rejected = [t for t in trades if t["status"] == "REJECTED"]
    assert len(filled) == s["fills_settled"] and len(rejected) == s["orders_rejected"]
    assert rejected and all(t["reason"] for t in rejected), "selling with no shares must be rejected"
    assert all("INSUFFICIENT_HOLDINGS" in t["reason"] for t in rejected if t["side"] == "SELL")
    realized = sum((t["realized_pnl"] or Decimal("0")) for t in filled)
    journal = pg._query(
        """SELECT COALESCE(SUM(j.credit - j.debit), 0) AS n FROM journal_entries j
           JOIN fills f ON f.fill_id = j.fill_id JOIN orders o ON o.order_id = f.order_id
           WHERE o.investor_id = %s AND j.ledger_account = 'REALIZED_GAIN_LOSS'""", (s["investor_id"],))[0]["n"]
    assert realized.quantize(Q) == Decimal(str(journal)).quantize(Q)
    entry_ids = {r["entry_id"] for r in pg._query("SELECT entry_id FROM journal_entries")}
    for t in filled:
        assert t["trace_entry_id"] in entry_ids
        assert t["bar_time"] and t["seq"] > 0


def test_metrics_are_consistent(done):
    pg, mongo, s, ds = done["pg"], done["mongo"], done["summary"], done["ds"]
    m = run_metrics(pg, mongo, s["run_id"])
    curve = run_equity(pg, mongo, s["run_id"])
    assert m["final_equity"].quantize(Q) == curve[-1]["equity"].quantize(Q)
    assert m["total_return_pct"].quantize(Q) == ((m["final_equity"] / m["initial_capital"] - 1) * 100).quantize(Q)
    assert m["max_drawdown_pct"] == min(p["drawdown_pct"] for p in curve)
    assert m["fills"] == s["fills_settled"] and m["orders_rejected"] == s["orders_rejected"]
    assert m["buys"] + m["sells"] == m["fills"]
    assert 0 <= m["win_rate_pct"] <= 100 and 0 <= m["exposure_pct"] <= 100
    first, last = ds["ticks"][0].price, ds["ticks"][-1].price
    assert m["buy_and_hold_return_pct"].quantize(Q) == ((last / first - 1) * 100).quantize(Q)
    pnl = pg.get_pnl_summary(s["investor_id"])
    assert m["realized_pnl"].quantize(Q) == Decimal(str(pnl["realized_pnl"])).quantize(Q)
    assert m["charges"] > 0


def test_run_without_trades_has_flat_equity():
    ds = make_dataset(10)  # too short for RSI(14) to signal
    s = run(ds)
    m = run_metrics(PostgresStorage(), MongoStorage(), s["run_id"])
    assert m["fills"] == 0 and m["final_equity"] == m["initial_capital"]
    assert m["total_return_pct"] == 0 and m["max_drawdown_pct"] == 0
