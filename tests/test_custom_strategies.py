"""
User-written strategies can be checked, registered and then backtested exactly like the built-ins:
decisions logged, trades settled on the run's own account, traceable and replayable.
"""
from decimal import Decimal
import uuid

import pytest
from fastapi import HTTPException

from glassledger.analytics.backtest import run_metrics
from glassledger.diagnostics.replay import verify_replay
from glassledger.engine.runner import code_fingerprint
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage
from glassledger.web import server
from tests.test_backtest_runs import make_dataset, run

MEAN_REVERSION = '''
from decimal import Decimal
from glassledger.domain.models import Signal
from glassledger.domain.strategies.base import BaseStrategy


class MeanReversion(BaseStrategy):
    def evaluate(self, state, event, params):
        lookback = int(params.get("lookback", 10))
        band = Decimal(str(params.get("band_pct", "2"))) / 100
        prices = (state.get("prices", []) + [str(event.price)])[-lookback:]
        new_state = {"prices": prices}
        if len(prices) < lookback:
            return new_state, Signal.HOLD, {"mean": None, "count": len(prices)}
        mean = sum(Decimal(p) for p in prices) / len(prices)
        signal = Signal.HOLD
        if event.price < mean * (1 - band):
            signal = Signal.BUY
        elif event.price > mean * (1 + band):
            signal = Signal.SELL
        return new_state, signal, {"mean": str(mean.quantize(Decimal("0.0001"))), "count": len(prices)}
'''


def register(strategy_id: str, code: str = MEAN_REVERSION, params: dict | None = None) -> dict:
    return server.submit_custom_strategy(server.SubmitStrategyRequest(
        strategy_id=strategy_id, name="Mean reversion", class_name="MeanReversion", code=code,
        default_parameters=params or {"lookback": 10, "band_pct": "2"},
    ))


def sid() -> str:
    return f"mr_{uuid.uuid4().hex[:8]}"


def test_registered_strategy_is_stored_with_fingerprint():
    s = sid()
    register(s)
    doc = MongoStorage().get_custom_strategy(s)
    assert doc["source_code"] == MEAN_REVERSION and doc["class_name"] == "MeanReversion"
    assert doc["fingerprint"] == code_fingerprint(MEAN_REVERSION)
    assert doc["parameters"] == {"lookback": 10, "band_pct": "2"}
    assert MongoStorage().get_strategy(s) is None  # built-in strategy collection untouched


def test_custom_strategy_backtests_end_to_end():
    s = sid()
    register(s)
    ds = make_dataset(160)
    summary = run(ds, strategy_id=s, parameters={"band_pct": "3"})
    rd = MongoStorage().get_backtest_run(summary["run_id"])
    assert rd["strategy_type"] == "CUSTOM" and rd["strategy_fingerprint"] == code_fingerprint(MEAN_REVERSION)
    assert rd["parameters"] == {"lookback": 10, "band_pct": "3"}
    assert summary["fills_settled"] > 0
    m = run_metrics(PostgresStorage(), MongoStorage(), summary["run_id"])
    assert m["fills"] == summary["fills_settled"]
    r = verify_replay(MongoStorage(), summary["run_id"])
    assert r["ok"] and not r["strategy_code_changed_since_run"] and r["parameters"]["band_pct"] == "3"


def test_replay_reports_code_changed_after_the_run():
    s = sid()
    register(s)
    summary = run(make_dataset(120), strategy_id=s)
    register(s, code=MEAN_REVERSION.replace("band_pct\", \"2\"", "band_pct\", \"5\""))
    r = verify_replay(MongoStorage(), summary["run_id"])
    assert r["strategy_code_changed_since_run"] is True


def test_none_signal_is_treated_as_hold():
    s = sid()
    register(s, code=MEAN_REVERSION.replace("signal = Signal.HOLD\n", "signal = None\n"))
    summary = run(make_dataset(60), strategy_id=s)
    assert summary["decisions_logged"] == 60


@pytest.mark.parametrize("bad_id", ["rsi_v1", "ma_v1", "Bad-Id", "x", "has space"])
def test_reserved_or_malformed_ids_are_refused(bad_id):
    with pytest.raises(HTTPException) as e:
        register(bad_id)
    assert e.value.status_code == 400


def test_unsafe_code_is_refused():
    with pytest.raises(HTTPException) as e:
        register(sid(), code="import os\n" + MEAN_REVERSION)
    assert e.value.status_code == 400 and "os" in str(e.value.detail)


def test_strategy_list_includes_builtins_and_custom():
    s = sid()
    register(s)
    listed = {x["strategy_id"]: x for x in server.list_strategies()}
    assert listed["rsi_v1"]["kind"] == "built-in" and listed["ma_v1"]["kind"] == "built-in"
    assert listed["rsi_v1"]["parameters"]["period"] == 14
    assert listed[s]["kind"] == "custom" and listed[s]["parameters"] == {"lookback": 10, "band_pct": "2"}
