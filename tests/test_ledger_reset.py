"""`glassledger db reset --yes` returns the ledger to a clean seed and keeps market data."""
from datetime import datetime, timezone
from decimal import Decimal
import uuid

from typer.testing import CliRunner

from glassledger.cli import app
from glassledger.domain.models import OrderIntent, OrderSide, Tick
from glassledger.engine.broker import PaperBroker
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage

runner = CliRunner()


def test_reset_refuses_without_confirmation():
    res = runner.invoke(app, ["db", "reset"])
    assert res.exit_code != 0
    assert "--yes" in res.output


def test_reset_clears_runs_keeps_market_data_and_reseeds():
    pg, mongo = PostgresStorage(), MongoStorage()
    uid = uuid.uuid4().hex[:6]
    dataset = f"reset_ds_{uid}"
    mongo.save_ticks([Tick(event_id=f"{dataset}_1", symbol="RSTX", price=Decimal("10.00"), volume=1,
                           timestamp=datetime(2025, 1, 2, 4, 0, tzinfo=timezone.utc))], dataset_name=dataset)
    pg.execute_order(OrderIntent(order_id=f"ord_rst_{uid}", investor_id=1, symbol="INFY", side=OrderSide.BUY,
                                 quantity=1, price=Decimal("100.0000"), reserved_amount=Decimal("110.0000"),
                                 decision_ref=f"dec_rst_{uid}"), PaperBroker())
    mongo.db.strategy_execution_log.insert_one({"decision_id": f"dec_rst_{uid}", "strategy_id": "x", "evaluation_seq": 1,
                                                "trigger_tick": {}, "indicator_state": {}, "signal": "HOLD"})
    mongo.create_backtest_run({"run_id": f"rst_run_{uid}", "investor_id": 1, "strategy_id": "x", "status": "COMPLETED"})
    mongo.save_custom_strategy({"strategy_id": f"rst_custom_{uid}", "class_name": "X", "source_code": "x"})
    stocks_before = pg._query("SELECT COUNT(*) AS n FROM stocks")[0]["n"]
    strategies_before = mongo.db.strategies.count_documents({})
    custom_before = mongo.db.custom_strategies.count_documents({})

    res = runner.invoke(app, ["db", "reset", "--yes"])
    assert res.exit_code == 0, res.output

    for table in ("orders", "fills", "holdings"):
        assert pg._query(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"] == 0, table
    assert [r["investor_id"] for r in pg._query("SELECT investor_id FROM investors")] == [1]
    inv = pg.get_investor_account(1)
    assert Decimal(str(inv["wallet_balance"])) == Decimal("100000.0000")
    assert Decimal(str(inv["reserved_cash"])) == Decimal("0")
    lines = pg._query("SELECT ledger_account, debit, credit FROM journal_entries ORDER BY ledger_account")
    assert [(l["ledger_account"], Decimal(str(l["debit"])), Decimal(str(l["credit"]))) for l in lines] == [
        ("CASH", Decimal("100000.0000"), Decimal("0")),
        ("OWNER_EQUITY", Decimal("0"), Decimal("100000.0000")),
    ]
    assert pg._query("SELECT COUNT(*) AS n FROM stocks")[0]["n"] == stocks_before          # reference data kept
    assert mongo.db.strategy_execution_log.count_documents({}) == 0                       # run records cleared
    assert mongo.db.price_history.count_documents({"dataset_name": dataset}) == 1        # market data kept
    assert mongo.db.strategies.count_documents({}) == strategies_before                   # strategy configs kept
    assert mongo.db.backtest_runs.count_documents({}) == 0                                # run records cleared
    assert mongo.db.custom_strategies.count_documents({}) == custom_before                # user strategies kept
