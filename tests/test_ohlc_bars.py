"""
Bars carry open, high and low next to the close, so strategies written for OHLC candles run as written:
bar.open/high/low/close/volume/datetime, settings read in __init__(params), evaluate(*args).
Long-only ledger: an optional run mode skips the cover of a short that could not be opened.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest

from glassledger.domain.models import Tick
from glassledger.engine.broker import PaperBroker
from glassledger.engine.runner import Runner
from glassledger.engine.sequencer import Sequencer
from glassledger.engine.strategy_loader import check_strategy
from glassledger.ingest.candles import aggregate_15m, bars_to_ticks, write_csv
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage
from glassledger.web import server
from tests.test_candle_converter import session_1m

IST = timezone(timedelta(hours=5, minutes=30))
D = Decimal


# ---------------------------------------------------------------- model and converter

def test_converter_keeps_open_high_low_and_bar_start():
    bars = aggregate_15m(session_1m("2025-01-02"))
    ticks = bars_to_ticks("TEST", bars)
    t, b = ticks[0], bars[0]
    assert (t["open"], t["high"], t["low"], t["price"]) == tuple(f"{x:.4f}" for x in (b["open"], b["high"], b["low"], b["close"]))
    assert t["bar_start"] == "2025-01-02T03:45:00+00:00" and t["timestamp"] == "2025-01-02T04:00:00+00:00"


def test_csv_round_trip_with_ohlc_and_old_csv_still_loads(tmp_path):
    ticks = bars_to_ticks("TEST", aggregate_15m(session_1m("2025-01-02")))
    write_csv(ticks, tmp_path / "x.csv")
    t = Sequencer.load_csv(tmp_path / "x.csv")[0]
    assert t.high is not None and t.low <= t.close <= t.high and t.bar_start == datetime(2025, 1, 2, 3, 45, tzinfo=timezone.utc)
    old = tmp_path / "old.csv"
    old.write_text("event_id,symbol,price,volume,timestamp\ne1,X,10.00,5,2025-01-02T04:00:00+00:00\n", encoding="utf-8")
    t = Sequencer.load_csv(old)[0]
    assert (t.open, t.high, t.low, t.bar_start) == (None, None, None, None)


def test_tick_exposes_candle_names_in_ist():
    t = Tick(event_id="e", symbol="X", price=D("101.5"), open=D("100"), high=D("102"), low=D("99.5"), volume=10,
             timestamp=datetime(2025, 1, 2, 4, 0, tzinfo=timezone.utc), bar_start=datetime(2025, 1, 2, 3, 45, tzinfo=timezone.utc))
    assert t.close == D("101.5")
    assert str(t.datetime)[:16] == "2025-01-02 09:15"          # candle label: bar start, IST
    no_start = Tick(event_id="e", symbol="X", price=D("1"), volume=1, timestamp=datetime(2025, 1, 2, 4, 0, tzinfo=timezone.utc))
    assert str(no_start.datetime)[:16] == "2025-01-02 09:30"   # falls back to bar end


@pytest.mark.parametrize("kw", [{"high": D("100")}, {"low": D("102")}, {"high": 103.0}])
def test_inconsistent_or_float_ohlc_is_refused(kw):
    base = {"event_id": "e", "symbol": "X", "price": D("101"), "open": D("100.5"), "high": D("102"), "low": D("99"),
            "volume": 1, "timestamp": datetime(2025, 1, 2, 4, 0, tzinfo=timezone.utc)}
    with pytest.raises((ValueError, TypeError)):
        Tick(**{**base, **kw})


# ---------------------------------------------------------------- storage and runs

def ohlc_dataset(days=3, pattern=None):
    """15m OHLC bars over `days` sessions. pattern(i) -> close move; ranges +-0.5 around open/close."""
    uid = uuid.uuid4().hex[:6]
    name, symbol = f"ohlc_ds_{uid}", f"OH{uid.upper()}"
    ticks, close = [], D("100.00")
    i = 0
    for d in range(days):
        day = datetime(2025, 3, 3 + d, 3, 45, tzinfo=timezone.utc)
        for b in range(25):
            open_ = close
            close = open_ + (pattern(i) if pattern else (D("0.40") if (i // 6) % 2 == 0 else D("-0.35")))
            start = day + timedelta(minutes=15 * b)
            ticks.append(Tick(event_id=f"{name}_{i:04d}", symbol=symbol, price=close, open=open_,
                              high=max(open_, close) + D("0.50"), low=min(open_, close) - D("0.50"), volume=1000 + i,
                              timestamp=start + timedelta(minutes=15), bar_start=start))
            i += 1
    MongoStorage().save_ticks(ticks, dataset_name=name)
    return name, ticks


def test_mongo_round_trip_keeps_ohlc():
    name, ticks = ohlc_dataset(1)
    loaded = MongoStorage().get_ticks(name)
    assert [(t.open, t.high, t.low, t.close, t.bar_start) for t in loaded] == \
           [(t.open, t.high, t.low, t.close, t.bar_start) for t in ticks]
    cov = {d["dataset_name"]: d for d in server.list_datasets()}[name]
    assert cov["has_ohlc"] is True


AS_WRITTEN = '''
import math


class Candles(BaseStrategy):
    def __init__(self, params=None):
        cfg = params if isinstance(params, dict) else {}
        self.lookback = int(cfg.get("lookback", 3))

    def evaluate(self, *args, **kwargs):
        if len(args) >= 2:
            incoming, bar = args[0], args[1]
        else:
            incoming, bar = {}, args[0]
        st = dict(incoming)
        high, low, close, open_p = float(bar.high), float(bar.low), float(bar.close), float(bar.open)
        dt = str(bar.datetime)
        rng = high - low
        closes = (st.get("closes", []) + [close])[-self.lookback:]
        st["closes"] = closes
        snap = {"time": dt[11:16], "range": str(round(rng, 2)), "lookback": self.lookback,
                "upper": str(round((close - low) / rng, 2)) if rng > 0 else "0"}
        if len(closes) < self.lookback:
            return st, Signal.HOLD, snap
        if not st.get("long") and close > max(closes[:-1]) and close > open_p:
            st["long"] = True
            return st, Signal.BUY, snap
        if st.get("long") and close < min(closes[:-1]):
            st["long"] = False
            return st, Signal.SELL, snap
        return st, Signal.HOLD, snap
'''


def register(code, params, cls="Candles"):
    sid = f"ohlc_{uuid.uuid4().hex[:8]}"
    server.submit_custom_strategy(server.SubmitStrategyRequest(strategy_id=sid, name=cls, class_name=cls, code=code,
                                                               default_parameters=params))
    return sid


def run(name, sid, **kw):
    rid = f"oh_{uuid.uuid4().hex[:8]}"
    s = Runner(broker=PaperBroker()).run_strategy(dataset_name=name, strategy_id=sid, run_id=rid, show_progress=False, **kw)
    return rid, s


def decisions(rid):
    docs = list(MongoStorage().db.strategy_execution_log.find({"decision_id": {"$regex": f"^dec_{rid}_"}}, {"_id": 0}))
    return sorted(docs, key=lambda d: d["evaluation_seq"])


def test_candle_strategy_runs_as_written_with_constructor_parameters():
    assert check_strategy(AS_WRITTEN, "Candles", {"lookback": 3})["valid"]
    name, _ = ohlc_dataset(3)
    sid = register(AS_WRITTEN, {"lookback": 3})
    rid, s = run(name, sid)
    assert s["fills_settled"] > 0
    docs = decisions(rid)
    assert docs[0]["indicator_state"]["time"] == "09:15" and docs[0]["indicator_state"]["lookback"] == 3
    assert {"open", "high", "low", "bar_start"} <= set(docs[0]["trigger_tick"])
    rid2, _ = run(name, sid, parameters={"lookback": 5})             # a run override reaches __init__ too
    assert decisions(rid2)[0]["indicator_state"]["lookback"] == 5
    from glassledger.diagnostics.replay import verify_replay
    for r in (rid, rid2):                                              # replay rebuilds OHLC bars and constructor params
        rep = verify_replay(MongoStorage(), r)
        assert rep["mismatches"] == [] and rep["decisions_checked"] == 75, rep


def test_candle_strategy_on_close_only_data_fails_with_a_clear_message():
    uid = uuid.uuid4().hex[:6]
    name = f"close_only_{uid}"
    MongoStorage().save_ticks([Tick(event_id=f"{name}_{i}", symbol=f"CO{uid.upper()}", price=D("100") + i, volume=5,
                                    timestamp=datetime(2025, 3, 3, 4, 0, tzinfo=timezone.utc) + timedelta(minutes=15 * i))
                               for i in range(5)], dataset_name=name)
    sid = register(AS_WRITTEN, {"lookback": 3})
    with pytest.raises(ValueError, match="no open/high/low"):
        run(name, sid)


SHORTER = '''
class Shorter(BaseStrategy):
    def evaluate(self, state, event, params):
        n = state.get("n", 0) + 1
        if n == 3:
            return {"n": n}, Signal.SELL, {"why": "short entry"}
        if n == 6:
            return {"n": n}, Signal.BUY, {"why": "short cover"}
        return {"n": n}, Signal.HOLD, {}
'''


def test_short_cover_is_skipped_only_when_asked():
    name, _ = ohlc_dataset(1)
    sid = register(SHORTER, {}, cls="Shorter")
    rid, s = run(name, sid, skip_short_covers=True)
    assert s["fills_settled"] == 0 and s["orders_rejected"] == 2
    pg = PostgresStorage()
    cover = pg._query("SELECT status, status_reason FROM orders WHERE order_id = %s", (f"ord_{rid}_000006",))[0]
    assert cover["status"] == "REJECTED" and "short" in cover["status_reason"].lower()
    assert MongoStorage().get_backtest_run(rid)["skip_short_covers"] is True
    _, default = run(name, sid)                                       # default behaviour unchanged: the BUY fills
    assert default["fills_settled"] == 1
