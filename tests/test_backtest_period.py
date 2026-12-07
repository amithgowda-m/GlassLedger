"""
Choosing the backtest period: a run uses only the bars whose IST trading date lies between
start_date and end_date (inclusive). Metrics, including buy-and-hold, cover that period only.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from fastapi import HTTPException
from typer.testing import CliRunner

from glassledger.analytics.backtest import run_metrics
from glassledger.cli import app
from glassledger.domain.models import Tick
from glassledger.engine.broker import PaperBroker
from glassledger.engine.runner import Runner
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage
from glassledger.web import server

IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture(scope="module")
def ds():
    """Five trading days (2025-03-03 .. 2025-03-07), 25 fifteen-minute bars each, zig-zag prices."""
    uid = uuid.uuid4().hex[:6]
    name, symbol = f"period_ds_{uid}", f"PD{uid.upper()}"
    ticks, price, i = [], Decimal("100.00"), 0
    for d in range(5):
        day = date(2025, 3, 3) + timedelta(days=d)
        for b in range(25):
            price += Decimal("-1.00") if (i // 12) % 2 == 0 else Decimal("1.00")
            end = datetime(day.year, day.month, day.day, 9, 30, tzinfo=IST) + timedelta(minutes=15 * b)
            ticks.append(Tick(event_id=f"{name}_{i:04d}", symbol=symbol, price=price, volume=100, timestamp=end.astimezone(timezone.utc)))
            i += 1
    MongoStorage().save_ticks(ticks, dataset_name=name)
    return {"name": name, "ticks": ticks}


def run(ds, **kw):
    rid = f"per_{uuid.uuid4().hex[:8]}"
    return Runner(broker=PaperBroker()).run_strategy(
        dataset_name=ds["name"], strategy_id="rsi_v1", run_id=rid, show_progress=False, **kw)


def ticks_between(ds, start: date, end: date):
    return [t for t in ds["ticks"] if start <= t.timestamp.astimezone(IST).date() <= end]


def test_run_uses_only_bars_in_the_period(ds):
    s = run(ds, start_date="2025-03-04", end_date="2025-03-06")
    inside = ticks_between(ds, date(2025, 3, 4), date(2025, 3, 6))
    assert s["ticks_evaluated"] == len(inside) == 75
    doc = MongoStorage().get_backtest_run(s["run_id"])
    assert (doc["start_date"], doc["end_date"]) == ("2025-03-04", "2025-03-06")
    m = run_metrics(PostgresStorage(), MongoStorage(), s["run_id"])
    assert m["bars"] == 75
    first, last = inside[0].price, inside[-1].price
    assert m["buy_and_hold_return_pct"].quantize(Decimal("0.0001")) == ((last / first - 1) * 100).quantize(Decimal("0.0001"))
    assert datetime.fromisoformat(m["period_start"]).astimezone(IST).date() == date(2025, 3, 4)
    assert datetime.fromisoformat(m["period_end"]).astimezone(IST).date() == date(2025, 3, 6)


def test_open_ended_periods(ds):
    from_only = run(ds, start_date="2025-03-06")
    to_only = run(ds, end_date="2025-03-03")
    assert from_only["ticks_evaluated"] == 50 and to_only["ticks_evaluated"] == 25
    whole = run(ds)
    assert whole["ticks_evaluated"] == 125
    doc = MongoStorage().get_backtest_run(whole["run_id"])
    assert doc["start_date"] is None and doc["end_date"] is None


def test_period_outside_the_dataset_is_refused_with_coverage(ds):
    with pytest.raises(ValueError, match="covers 2025-03-03 to 2025-03-07"):
        run(ds, start_date="2024-01-01", end_date="2024-12-31")


def test_reversed_or_malformed_period_is_refused(ds):
    with pytest.raises(ValueError, match="start date"):
        run(ds, start_date="2025-03-06", end_date="2025-03-04")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        run(ds, start_date="03/04/2025")


def test_cli_from_and_to(ds):
    rid = f"per_cli_{uuid.uuid4().hex[:6]}"
    res = CliRunner().invoke(app, ["run", "--dataset", ds["name"], "--strategy", "rsi_v1", "--run-id", rid,
                                   "--from", "2025-03-05", "--to", "2025-03-07"], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    assert "2025-03-05 to 2025-03-07" in res.output
    assert MongoStorage().get_backtest_run(rid)["ticks_evaluated"] == 75
    rep = CliRunner().invoke(app, ["report", rid], env={"COLUMNS": "200"})
    assert rep.exit_code == 0, rep.output
    assert "Requested period" in rep.output and "2025-03-05 to 2025-03-07" in rep.output


def test_api_period_and_dataset_coverage(ds):
    rid = f"per_api_{uuid.uuid4().hex[:6]}"
    res = server.execute_run(server.RunRequest(run_id=rid, strategy="rsi_v1", dataset=ds["name"],
                                               start_date="2025-03-03", end_date="2025-03-04"))
    assert res["ticks_evaluated"] == 50
    listed = {r["run_id"]: r for r in server.list_runs()}[rid]
    assert (listed["start_date"], listed["end_date"]) == ("2025-03-03", "2025-03-04")
    cov = {d["dataset_name"]: d for d in server.list_datasets()}[ds["name"]]
    assert (cov["first_date"], cov["last_date"]) == ("2025-03-03", "2025-03-07")
    with pytest.raises(HTTPException) as e:
        server.execute_run(server.RunRequest(run_id=f"x_{rid}", strategy="rsi_v1", dataset=ds["name"],
                                             start_date="2030-01-01"))
    assert e.value.status_code == 400 and "covers" in e.value.detail
