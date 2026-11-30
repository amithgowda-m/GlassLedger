"""
CLI output is plain text (no emojis or hype), `replay` really re-evaluates decisions, runs value
holdings at the last tick close, and `portfolio` reports the same figures as the ledger.
Commands run through the real Typer app against the isolated test databases.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import re
import uuid

import pytest
from typer.testing import CliRunner

from glassledger.cli import app
from glassledger.domain.models import Tick
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage

EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿⬀-⯿️←-⇿⌀-⏿]")
HYPE = re.compile(r"100%|bit-for-bit|FR-\d+|\[OK\]|\[!\]|envelope", re.I)
runner = CliRunner()


def plain(text: str) -> None:
    # A progress bar legitimately ends in a percentage ("... 100%"); ignore that line only.
    text = "\n".join(l for l in text.splitlines() if not re.search(r"\d+%\s*$", l))
    assert not EMOJI.search(text), EMOJI.findall(text)
    assert not HYPE.search(text), HYPE.findall(text)


@pytest.fixture(scope="module")
def dataset():
    """A zig-zag price series that makes rsi_v1 both buy and sell."""
    uid = uuid.uuid4().hex[:6]
    symbol, name = f"CLI{uid.upper()}", f"cli_ds_{uid}"
    t0 = datetime(2025, 1, 2, 4, 0, tzinfo=timezone.utc)
    price, ticks = Decimal("100.00"), []
    for i in range(120):
        step = Decimal("-1.50") if (i // 20) % 2 == 0 else Decimal("1.50")
        price += step
        ticks.append(Tick(event_id=f"{name}_{i:04d}", symbol=symbol, price=price, volume=1000 + i,
                          timestamp=t0 + timedelta(minutes=15 * i)))
    MongoStorage().save_ticks(ticks, dataset_name=name)
    return {"name": name, "symbol": symbol, "last_price": ticks[-1].price}


@pytest.fixture(scope="module")
def run_id(dataset):
    rid = f"cli_{uuid.uuid4().hex[:6]}"
    res = runner.invoke(app, ["run", "--dataset", dataset["name"], "--strategy", "rsi_v1", "--run-id", rid])
    assert res.exit_code == 0, res.output
    return rid


def test_cli_and_diagnostics_sources_have_no_emoji():
    files = [Path("src/glassledger/cli.py"), Path("src/glassledger/engine/runner.py"),
             *Path("src/glassledger/diagnostics").glob("*.py")]
    for f in files:
        assert not EMOJI.search(f.read_text(encoding="utf-8")), f


def test_run_summary_is_plain(dataset):
    rid = f"cli_{uuid.uuid4().hex[:6]}"
    res = runner.invoke(app, ["run", "--dataset", dataset["name"], "--strategy", "rsi_v1", "--run-id", rid])
    assert res.exit_code == 0, res.output
    plain(res.output)
    assert "Run summary" in res.output
    assert "Orders rejected" in res.output


def test_trace_tree_is_plain(run_id):
    pg = PostgresStorage()
    entry = pg._query(
        "SELECT j.entry_id FROM journal_entries j JOIN fills f ON f.fill_id = j.fill_id "
        "WHERE f.order_id LIKE %s AND j.ledger_account = 'CASH' LIMIT 1", (f"ord_{run_id}_%",)
    )[0]["entry_id"]
    res = runner.invoke(app, ["trace", entry])
    assert res.exit_code == 0, res.output
    plain(res.output)
    for label in ("Journal entry", "Fill", "Order", "Decision", "Market tick"):
        assert label in res.output, label


def test_reconcile_panel_is_plain(run_id):
    res = runner.invoke(app, ["reconcile", "--run-id", run_id])
    assert res.exit_code == 0, res.output
    plain(res.output)
    assert "consistent" in res.output.lower()


def test_diff_output_is_plain(dataset, run_id):
    other = f"cli_{uuid.uuid4().hex[:6]}"
    assert runner.invoke(app, ["run", "--dataset", dataset["name"], "--strategy", "rsi_v1",
                               "--run-id", other, "--drop-seq", "30"]).exit_code == 0
    res = runner.invoke(app, ["diff", run_id, other])
    assert res.exit_code == 0, res.output
    plain(res.output)
    assert "First difference" in res.output


def test_replay_reevaluates_and_passes(run_id):
    res = runner.invoke(app, ["replay", run_id])
    assert res.exit_code == 0, res.output
    plain(res.output)
    assert "decisions match" in res.output


def test_replay_detects_a_tampered_decision(dataset):
    rid = f"cli_{uuid.uuid4().hex[:6]}"
    assert runner.invoke(app, ["run", "--dataset", dataset["name"], "--strategy", "rsi_v1", "--run-id", rid]).exit_code == 0
    mongo = MongoStorage()
    victim = f"dec_{rid}_000050"
    mongo.db.strategy_execution_log.update_one({"decision_id": victim}, {"$set": {"indicator_state.rsi": "99.9999"}})
    res = runner.invoke(app, ["replay", rid])
    assert res.exit_code == 1, res.output
    plain(res.output)
    assert "50" in res.output and "mismatch" in res.output.lower()


def test_run_values_holdings_at_last_tick_close(dataset, run_id):
    row = PostgresStorage()._query("SELECT current_price FROM stocks WHERE symbol = %s", (dataset["symbol"],))[0]
    assert Decimal(str(row["current_price"])).quantize(Decimal("0.0001")) == dataset["last_price"].quantize(Decimal("0.0001"))


def test_portfolio_command_matches_ledger(run_id):
    pg = PostgresStorage()
    res = runner.invoke(app, ["portfolio"])
    assert res.exit_code == 0, res.output
    plain(res.output)
    inv = pg.get_investor_account(1)
    pnl = pg.get_pnl_summary(1)
    out = res.output.replace(",", "")
    assert f"{Decimal(str(inv['wallet_balance'])):.2f}" in out
    assert f"{abs(pnl['realized_pnl']):.2f}" in out
    assert f"{abs(pnl['unrealized_pnl']):.2f}" in out
    assert "Debits equal credits" in res.output
