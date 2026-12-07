"""CLI for backtests: run with parameters, list runs, a per-run report, and a run's portfolio."""
from decimal import Decimal
import re
import uuid

import pytest
from typer.testing import CliRunner

from glassledger.cli import app
from glassledger.storage.mongo import MongoStorage
from tests.test_backtest_runs import make_dataset
from tests.test_cli_output import plain

cli = CliRunner()


@pytest.fixture(scope="module")
def ran():
    ds = make_dataset(200, start_up=True)
    rid = f"cli_bt_{uuid.uuid4().hex[:6]}"
    res = cli.invoke(app, ["run", "--dataset", ds["name"], "--strategy", "rsi_v1", "--run-id", rid,
                           "--param", "period=10", "--param", "oversold=25.0000",
                           "--capital", "50000", "--qty", "20"])
    assert res.exit_code == 0, res.output
    return {"run_id": rid, "output": res.output, "ds": ds}


def test_run_accepts_parameters_capital_and_quantity(ran):
    doc = MongoStorage().get_backtest_run(ran["run_id"])
    assert doc["parameters"]["period"] == 10 and doc["parameters"]["oversold"] == "25.0000"
    assert Decimal(str(doc["initial_capital"])) == Decimal("50000") and doc["quantity_per_trade"] == 20


def test_run_summary_shows_results(ran):
    out = ran["output"]
    plain(out)
    for label in ("Run summary", "Total return", "Buy and hold", "Max drawdown", "Win rate", "Orders rejected"):
        assert label in out, label


def test_runs_lists_the_run(ran):
    res = cli.invoke(app, ["runs"], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    plain(res.output)
    assert ran["run_id"] in res.output and "rsi_v1" in res.output


def test_report_shows_metrics_and_trades(ran):
    res = cli.invoke(app, ["report", ran["run_id"]], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    plain(res.output)
    for label in ("period", "Total return", "Max drawdown", "Sharpe", "Trades"):
        assert label in res.output, label
    assert "Rejected" in res.output and "INSUFFICIENT_HOLDINGS" in res.output


def test_report_unknown_run_fails_cleanly():
    res = cli.invoke(app, ["report", "nope_nope"])
    assert res.exit_code == 1 and "No backtest run" in res.output


def test_bad_param_syntax_is_refused():
    res = cli.invoke(app, ["run", "--run-id", f"x_{uuid.uuid4().hex[:6]}", "--param", "period"])
    assert res.exit_code != 0 and "KEY=VALUE" in res.output


def test_portfolio_of_a_run(ran):
    res = cli.invoke(app, ["portfolio", "--run", ran["run_id"]], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    plain(res.output)
    assert "Debits equal credits" in res.output
    assert re.search(rf"run {re.escape(ran['run_id'])}", res.output)
