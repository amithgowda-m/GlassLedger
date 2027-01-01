"""
Making a run understandable: every bar for the interactive chart (no thinning), one bar explained in
plain words with its money movement, round-trip trade stories, and a plain-language summary.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from fastapi import HTTPException

from glassledger.analytics.explain import (
    humanize_reason, rejection_text, round_trips, why_text,
)
from glassledger.domain.models import Tick
from glassledger.storage.mongo import MongoStorage
from glassledger.web import server
from tests.test_backtest_runs import make_dataset, run

D = Decimal


@pytest.fixture(scope="module")
def rsi_run():
    ds = make_dataset(160, start_up=True)          # sells first (rejected), then trades several times
    rid = f"ex_{uuid.uuid4().hex[:8]}"
    run(ds, run_id=rid)
    return rid


@pytest.fixture(scope="module")
def ohlc_run():
    uid = uuid.uuid4().hex[:6]
    name, sym = f"exo_{uid}", f"EX{uid.upper()}"
    ticks, close = [], D("100.00")
    for i in range(120):
        open_ = close
        close = open_ + (D("-1.20") if (i // 15) % 2 == 0 else D("1.20"))
        start = datetime(2025, 3, 3, 3, 45, tzinfo=timezone.utc) + timedelta(minutes=15 * i)
        ticks.append(Tick(event_id=f"{name}_{i:04d}", symbol=sym, price=close, open=open_, high=max(open_, close) + D("0.4"),
                          low=min(open_, close) - D("0.4"), volume=500 + i, timestamp=start + timedelta(minutes=15), bar_start=start))
    MongoStorage().save_ticks(ticks, dataset_name=name)
    rid = f"exo_{uuid.uuid4().hex[:8]}"
    run({"name": name}, run_id=rid)
    return rid


# ---------------------------------------------------------------- chart data

def test_chart_has_every_bar_with_account_state(rsi_run):
    c = server.get_run_chart(rsi_run)
    b = c["bars"]
    assert len(b["seq"]) == 160 and c["has_ohlc"] is False
    assert all(len(b[k]) == 160 for k in ("t", "c", "v", "eq", "dd", "pos", "cash", "sig"))
    assert b["t"] == sorted(b["t"]) and all(isinstance(x, int) for x in b["t"])
    assert b["o"][0] is None                                         # close-only data: no candle body
    filled = [o for o in c["orders"] if o["status"] == "FILLED"]
    assert filled and all(o["seq"] in b["seq"] for o in filled)


def test_chart_uses_candles_and_bar_start_when_available(ohlc_run):
    c = server.get_run_chart(ohlc_run)
    b = c["bars"]
    assert c["has_ohlc"] is True and None not in b["h"]
    first = datetime(2025, 3, 3, 3, 45, tzinfo=timezone.utc)            # candle label = bar start
    assert b["t"][0] == int(first.timestamp())
    assert all(l <= min(o, cl) and h >= max(o, cl) for o, h, l, cl in zip(*(map(float, b[k]) for k in ("o", "h", "l", "c"))))


# ---------------------------------------------------------------- one bar explained

def test_filled_bar_explains_decision_and_money(rsi_run):
    c = server.get_run_chart(rsi_run)
    buy = next(o for o in c["orders"] if o["status"] == "FILLED" and o["side"] == "BUY")
    bar = server.get_run_bar(rsi_run, buy["seq"])
    assert bar["signal"] == "BUY" and "RSI" in bar["why"] and "oversold" in bar["why"]
    money = bar["money"]
    assert set(money["charges"]) >= {"brokerage", "stt", "stamp_duty"}
    assert D(money["cash_after"]) == D(money["cash_before"]) + D(money["cash_change"])
    assert money["shares_after"] == money["shares_before"] + buy["quantity"]
    assert "Bought" in bar["story"]


def test_rejected_and_hold_bars_are_explained(rsi_run):
    c = server.get_run_chart(rsi_run)
    rej = next(o for o in c["orders"] if o["status"] == "REJECTED")
    bar = server.get_run_bar(rsi_run, rej["seq"])
    assert bar["order"]["status"] == "REJECTED" and "no shares" in bar["story"].lower()
    hold_seq = next(s for s, sig in zip(c["bars"]["seq"], c["bars"]["sig"]) if sig == "HOLD")
    hold = server.get_run_bar(rsi_run, hold_seq)
    assert hold["order"] is None and hold["money"] is None and "waited" in hold["story"].lower()
    with pytest.raises(HTTPException) as e:
        server.get_run_bar(rsi_run, 99999)
    assert e.value.status_code == 404


# ---------------------------------------------------------------- stories and summary

def test_round_trips_pair_buys_with_sells():
    t = lambda seq, side, price, fee, pnl=None: {"seq": seq, "side": side, "status": "FILLED", "quantity": 10,
                                                 "fill_price": D(price), "charges": D(fee), "realized_pnl": pnl,
                                                 "bar_time": f"2025-01-02T0{seq % 10}:00:00+00:00", "indicators": {}}
    trips = round_trips([t(1, "BUY", "100", "2"), t(2, "BUY", "90", "2"), t(3, "SELL", "110", "1.5", D("150")),
                         {"seq": 4, "side": "SELL", "status": "REJECTED", "quantity": 10}, t(5, "SELL", "95", "1.5", D("-0"))])
    assert [(x["entry_seq"], x["exit_seq"]) for x in trips] == [(1, 3), (2, 5)]
    # first in, first out: each story uses its own entry and exit price
    assert (trips[0]["gross"], trips[1]["gross"]) == (D("100"), D("50"))
    assert sum(x["gross"] for x in trips) == D("150")                  # = the ledger's realized total once all is closed
    assert trips[0]["charges"] == D("3.5") and trips[0]["net"] == D("96.5")


def test_summary_is_plain_language_with_verdict(rsi_run):
    ex = server.get_run_explain(rsi_run)
    text = " ".join(ex["sentences"])
    assert "₹" in text and "buy" in text.lower() and "hold" in text.lower()
    assert ex["verdict"]["beat_buy_and_hold"] in (True, False)
    assert ex["trips"] and {"why_in", "why_out", "net", "held"} <= set(ex["trips"][0])
    assert {"Drawdown", "Charges", "Buy and hold"} <= set(ex["glossary"])


def test_wording_helpers():
    assert humanize_reason("ORB_VWAP_LONG") == "ORB VWAP long"
    assert humanize_reason("EOD_EXIT") == "EOD exit" and humanize_reason("stop-loss") == "Stop loss"
    assert "RSI" in why_text("RSI_THRESHOLD", {"oversold": "30", "overbought": "70"}, "SELL", {"rsi": "74.2"})
    assert "average" in why_text("MA_CROSSOVER", {"fast_period": 10, "slow_period": 30}, "BUY", {"fast_sma": "101", "slow_sma": "100"})
    assert "Long breakout" in why_text("CUSTOM", {}, "BUY", {"reason": "LONG_BREAKOUT", "rsi": "60"})
    assert "cash" in rejection_text("INSUFFICIENT_FUNDS: Available cash 120.0000 < required 1200.0000").lower()
    assert "short" in rejection_text("SHORT_COVER_SKIPPED: covers a short that was not opened").lower()


def test_refusals_are_counted_by_reason():
    from glassledger.analytics.explain import refusal_summary
    rej = [{"reason": "INSUFFICIENT_HOLDINGS: x"}] * 3 + [{"reason": "INSUFFICIENT_FUNDS: Available cash 1 < required 2"}]
    assert refusal_summary(rej) == ("4 signals were refused: 3 sells with no shares to sell and 1 buy without enough cash. "
                                    "Each is listed with the reason.")


# ---------------------------------------------------------------- tidy run list and home page

def test_archived_runs_leave_the_list_but_keep_their_data(rsi_run):
    ids = lambda **kw: [r["run_id"] for r in server.list_runs(**kw)]
    assert rsi_run in ids()
    server.archive_run(rsi_run, server.ArchiveRequest(archived=True))
    assert rsi_run not in ids() and rsi_run in ids(include_archived=True)
    assert server.get_run_chart(rsi_run)["bars"]["seq"]                 # still opens, data untouched
    server.archive_run(rsi_run, server.ArchiveRequest(archived=False))
    assert rsi_run in ids()
    with pytest.raises(HTTPException):
        server.archive_run("no_such_run", server.ArchiveRequest())


def test_home_figures():
    h = server.get_home()
    assert {"datasets", "symbols", "bars", "runs", "decisions", "fills", "journal_lines", "ledger_balanced"} <= set(h)
    assert h["bars"] >= 160 and h["ledger_balanced"] is True
