from decimal import Decimal
from pathlib import Path
from typing import Any, Optional
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn

from glassledger.config import settings
from glassledger.domain.models import (
    DecisionSnapshot,
    OrderIntent,
    OrderSide,
    OrderStatus,
    Signal,
    Tick,
)
from glassledger.domain.strategies import BaseStrategy, get_strategy
from glassledger.engine.broker import BrokerAdapter, get_broker
from glassledger.engine.sequencer import Sequencer
from glassledger.engine.strategy_loader import load_strategy_from_source
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage


DEFAULT_PARAMETERS = {
    "RSI_THRESHOLD": {"period": 14, "oversold": "30.0000", "overbought": "70.0000"},
    "MA_CROSSOVER": {"fast_period": 10, "slow_period": 30},
    "TREND_FOLLOWING": {"period": 200},
    "MOMENTUM": {"lookback": 60, "threshold": "0.05"},
    "DCA": {"interval": 1, "investment_amount": "1000"},
}


def resolve_strategy(mongo: MongoStorage, strategy_id: str) -> tuple[str, dict[str, Any]]:
    """
    Strategy type and parameters for a strategy id: from the strategies collection if registered,
    otherwise a default chosen by built-in alias/name.
    Used by both the runner and replay, so a replay evaluates exactly what the run evaluated.
    """
    doc = mongo.get_strategy(strategy_id)
    if doc:
        stype = doc.get("strategy_type") or doc.get("class_name") or strategy_id
        params = doc.get("parameters") or doc.get("default_parameters") or {}
        return stype, params
    try:
        builtin = get_strategy(strategy_id)
        stype = builtin.strategy_type
        return stype, dict(DEFAULT_PARAMETERS.get(stype, {}))
    except ValueError:
        strategy_type = "RSI_THRESHOLD" if "rsi" in strategy_id.lower() else "MA_CROSSOVER"
        return strategy_type, dict(DEFAULT_PARAMETERS[strategy_type])


def resolve_strategy_instance(mongo: MongoStorage, strategy_id: str) -> tuple[BaseStrategy, dict[str, Any]]:
    """
    Resolves a BaseStrategy instance and its parameters from either MongoDB (including
    user-submitted custom strategies with source_code) or the built-in STRATEGY_REGISTRY.
    """
    doc = mongo.get_strategy(strategy_id)
    if doc:
        params = doc.get("parameters") or doc.get("default_parameters") or {}
        if doc.get("source_code") and doc.get("class_name"):
            instance = load_strategy_from_source(doc["source_code"], doc["class_name"])
            return instance, dict(params)
        stype = doc.get("strategy_type") or strategy_id
        return get_strategy(stype), dict(params)
    strategy_type, params = resolve_strategy(mongo, strategy_id)
    return get_strategy(strategy_type), params


class Runner:
    def __init__(
        self,
        pg_storage: Optional[PostgresStorage] = None,
        mongo_storage: Optional[MongoStorage] = None,
        broker: Optional[BrokerAdapter] = None,
    ):
        self.pg = pg_storage or PostgresStorage()
        self.mongo = mongo_storage or MongoStorage()
        self.broker = broker or get_broker(settings.default_broker)

    def run_strategy(
        self,
        dataset_name: str,
        strategy_id: str,
        run_id: str,
        drop_seq: Optional[int] = None,
        fail_before_settlement_seq: Optional[int] = None,
        show_progress: bool = True,
    ) -> dict[str, Any]:
        """
        Executes a deterministic trading run over the dataset.
        Enforces FR-12 Write Ordering: Mongo decision envelope logged FIRST,
        followed by PostgreSQL atomic order reservation and settlement.
        """
        strategy, parameters = resolve_strategy_instance(self.mongo, strategy_id)
        ticks = self.mongo.get_ticks(dataset_name)
        if not ticks:
            # Auto-bootstrap baseline_ticks if synthetic_ticks.csv exists
            synth_path = Path("data/synthetic_ticks.csv")
            if dataset_name in ("baseline_ticks", "default") and synth_path.exists():
                loaded_ticks = Sequencer.load_csv(str(synth_path))
                self.mongo.save_ticks(loaded_ticks, dataset_name=dataset_name)
                ticks = self.mongo.get_ticks(dataset_name)

        if not ticks:
            raise ValueError(
                f"No ticks found in MongoDB for dataset: '{dataset_name}'. "
                f"Seed default ticks with `glassledger db migrate` or import via "
                f"`glassledger dataset import data/synthetic_ticks.csv --name {dataset_name}`."
            )

        state: dict[str, Any] = {}
        ticks_evaluated = 0
        decisions_logged = 0
        orders_placed = 0
        fills_settled = 0
        orders_rejected = 0

        # Run stream with optional dropped tick injection
        tick_stream = Sequencer.stream_ticks(ticks, drop_seq=drop_seq)

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            disable=not show_progress,
        ) as progress:
            task = progress.add_task(f"Running {strategy_id} on {dataset_name}", total=len(ticks))

            for seq, tick in tick_stream:
                # 1. Pure VM evaluation
                new_state, signal, snapshot = strategy.evaluate(state, tick, parameters)
                signal = signal or Signal.HOLD
                state = new_state
                ticks_evaluated += 1

                decision_id = f"dec_{run_id}_{seq:06d}"
                order_id: Optional[str] = None
                side: Optional[OrderSide] = None
                order: Optional[OrderIntent] = None

                if signal in (Signal.BUY, Signal.SELL):
                    order_id = f"ord_{run_id}_{seq:06d}"
                    side = OrderSide.BUY if signal == Signal.BUY else OrderSide.SELL
                    qty = 10  # Standard lot size

                    if side == OrderSide.BUY:
                        # Estimate reservation with fee and slippage cushion
                        estimated_price = tick.price + settings.default_slippage
                        cost = Decimal(qty) * estimated_price
                        reserved_amount = (cost * (Decimal("1.0000") + settings.default_fee_rate)).quantize(Decimal("0.0001"))
                    else:
                        reserved_amount = Decimal("0.0000")

                    order = OrderIntent(
                        order_id=order_id,
                        investor_id=1,
                        symbol=tick.symbol,
                        side=side,
                        quantity=qty,
                        price=tick.price,
                        reserved_amount=reserved_amount,
                        status=OrderStatus.PENDING,
                        decision_ref=decision_id,
                    )

                # 2. FR-12 REQUIRED WRITE ORDERING: Write decision to Mongo FIRST
                decision = DecisionSnapshot(
                    decision_id=decision_id,
                    strategy_id=f"{strategy_id}@{run_id}",
                    evaluation_seq=seq,
                    trigger_tick={
                        "event_id": tick.event_id,
                        "symbol": tick.symbol,
                        "price": str(tick.price),
                        "volume": tick.volume,
                        "timestamp": tick.timestamp.isoformat(),
                    },
                    indicator_state=snapshot,
                    signal=signal,
                    order_id=order_id,
                )
                self.mongo.log_decision(decision)
                decisions_logged += 1

                # FR-12 Failure injection hook between writes
                if fail_before_settlement_seq is not None and seq == fail_before_settlement_seq:
                    raise RuntimeError(
                        f"INJECTED_FAILURE_AFTER_MONGO_BEFORE_POSTGRES: Simulated crash at seq {seq}"
                    )

                # 3. SECOND: intake -> broker -> settlement in one PostgreSQL transaction.
                #    Insufficient funds/holdings or a broker refusal becomes a REJECTED order
                #    (reservations released), so the run continues and provenance is kept.
                if order is not None:
                    result = self.pg.execute_order(order, self.broker)
                    if not result.get("replayed"):
                        orders_placed += 1
                        if result["status"] == "FILLED":
                            fills_settled += 1
                        elif result["status"] == "REJECTED":
                            orders_rejected += 1

                progress.update(task, advance=1)

        # Mark each traded symbol at the close of its last replayed tick, so holdings are
        # valued at the latest bar rather than at the last order price.
        last_price: dict[str, Decimal] = {}
        for t in ticks:
            last_price[t.symbol] = t.price
        for symbol, price in last_price.items():
            self.pg.update_stock_price(symbol, price)

        investor = self.pg.get_investor_account(1)
        holdings = self.pg.get_holdings(1)
        journal = self.pg.get_journal_summary()

        return {
            "run_id": run_id,
            "dataset_name": dataset_name,
            "strategy_id": strategy_id,
            "ticks_evaluated": ticks_evaluated,
            "decisions_logged": decisions_logged,
            "orders_placed": orders_placed,
            "fills_settled": fills_settled,
            "orders_rejected": orders_rejected,
            "wallet_balance": str(investor.get("wallet_balance", "0.0000")),
            "reserved_cash": str(investor.get("reserved_cash", "0.0000")),
            "total_debit": str(journal.get("total_debit", "0.0000")),
            "total_credit": str(journal.get("total_credit", "0.0000")),
            "holdings": holdings,
        }
