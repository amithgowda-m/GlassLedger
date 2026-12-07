"""
Web API for backtests: start a run with parameters, list runs with metrics, and drill into one run's
equity curve, trades and replay check. Money is returned as exact decimal strings, never floats.
Endpoint functions are called directly (no HTTP client needed).
"""
from decimal import Decimal
import json
import uuid

import pytest
from fastapi import HTTPException

from glassledger.web import server
from tests.test_backtest_runs import make_dataset


def no_floats(obj) -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float in API output: {obj}")
    if isinstance(obj, dict):
        for v in obj.values():
            no_floats(v)
    if isinstance(obj, list):
        for v in obj:
            no_floats(v)


@pytest.fixture(scope="module")
def started():
    ds = make_dataset(200, start_up=True)
    rid = f"api_{uuid.uuid4().hex[:8]}"
    res = server.execute_run(server.RunRequest(
        run_id=rid, strategy="rsi_v1", dataset=ds["name"], parameters={"period": 10},
        initial_capital="50000", quantity=20,
    ))
    return {"ds": ds, "run_id": rid, "result": res}


def test_start_run_with_parameters(started):
    res = started["result"]
    assert res["run_id"] == started["run_id"] and res["status"] == "COMPLETED"
    assert res["parameters"]["period"] == 10
    assert res["metrics"]["initial_capital"] == "50000.0000"
    no_floats(res)
    json.dumps(res)  # serialisable as-is


def test_starting_a_duplicate_run_is_a_clear_400(started):
    with pytest.raises(HTTPException) as e:
        server.execute_run(server.RunRequest(run_id=started["run_id"], strategy="rsi_v1", dataset=started["ds"]["name"]))
    assert e.value.status_code == 400 and "already exists" in e.value.detail


def test_datasets_listing(started):
    ds = {d["dataset_name"]: d for d in server.list_datasets()}
    mine = ds[started["ds"]["name"]]
    assert mine["ticks"] == 200 and mine["symbols"] == [started["ds"]["symbol"]]
    assert mine["first"] < mine["last"]


def test_runs_listing_has_metrics(started):
    runs = {r["run_id"]: r for r in server.list_runs()}
    r = runs[started["run_id"]]
    for key in ("strategy_id", "dataset_name", "status", "total_return_pct", "buy_and_hold_return_pct",
                "max_drawdown_pct", "sharpe_ratio", "fills", "win_rate_pct", "final_equity"):
        assert key in r, key
    no_floats(r)


def test_run_detail(started):
    d = server.get_run_detail(started["run_id"])
    assert d["run"]["parameters"]["period"] == 10 and d["run"]["quantity_per_trade"] == 20
    assert Decimal(d["metrics"]["final_equity"]) > 0
    no_floats(d)


def test_equity_endpoint_keeps_every_trade_bar(started):
    eq = server.get_run_equity(started["run_id"], max_points=50)
    trades = server.get_run_trades(started["run_id"])
    trade_seqs = {t["seq"] for t in trades}
    seqs = {p["seq"] for p in eq["points"]}
    assert trade_seqs <= seqs, "downsampling must keep the bars where orders happened"
    assert eq["total_points"] == 200 and len(eq["points"]) <= 50 + len(trade_seqs) + 1
    assert eq["points"][-1]["seq"] == 200
    no_floats(eq)


def test_trades_endpoint(started):
    trades = server.get_run_trades(started["run_id"])
    assert any(t["status"] == "REJECTED" for t in trades) and any(t["status"] == "FILLED" for t in trades)
    filled = next(t for t in trades if t["status"] == "FILLED")
    assert filled["trace_entry_id"].startswith("j_csh_fill_ord_")
    no_floats(trades)


def test_replay_endpoint(started):
    r = server.get_run_replay(started["run_id"])
    assert r["ok"] is True and r["decisions_checked"] == 200 and r["parameters"]["period"] == 10


def test_unknown_run_is_404():
    with pytest.raises(HTTPException) as e:
        server.get_run_detail("does_not_exist")
    assert e.value.status_code == 404
