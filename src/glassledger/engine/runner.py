from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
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
DEFAULT_CAPITAL = Decimal("100000.0000")
DEFAULT_QUANTITY = 10


def code_fingerprint(source_code: str) -> str:
    return "sha256:" + hashlib.sha256(source_code.encode("utf-8")).hexdigest()


def resolve_strategy(mongo: MongoStorage, strategy_id: str,
                     parameters: Optional[dict[str, Any]] = None) -> tuple[BaseStrategy, str, dict[str, Any], str]:
    """
    Returns (strategy instance, strategy type, default parameters, fingerprint) for a strategy id:
      1. a user-written strategy in custom_strategies (code is validated and loaded),
      2. a strategy registered in strategies (built-in or source_code),
      3. otherwise a built-in from STRATEGY_REGISTRY or name-based fallback.
    The fingerprint identifies the exact code that ran, so a later replay can detect changes.
    A custom strategy whose __init__ takes an argument is constructed with the defaults merged with `parameters`.
    """
    from glassledger.engine.strategy_loader import load_strategy_from_source

    custom = mongo.get_custom_strategy(strategy_id)
    if custom:
        defaults = dict(custom.get("parameters") or custom.get("default_parameters") or {})
        instance = load_strategy_from_source(custom["source_code"], custom["class_name"], {**defaults, **(parameters or {})})
        return instance, "CUSTOM", defaults, code_fingerprint(custom["source_code"])

    doc = mongo.get_strategy(strategy_id)
    if doc:
        defaults = dict(doc.get("parameters") or doc.get("default_parameters") or {})
        if doc.get("source_code") and doc.get("class_name"):
            instance = load_strategy_from_source(doc["source_code"], doc["class_name"], {**defaults, **(parameters or {})})
            return instance, "CUSTOM", defaults, code_fingerprint(doc["source_code"])
        strategy_type = doc.get("strategy_type") or strategy_id
        params = defaults or dict(DEFAULT_PARAMETERS.get(strategy_type, {}))
        return get_strategy(strategy_type), strategy_type, dict(params), f"builtin:{strategy_type}"

    try:
        builtin = get_strategy(strategy_id)
        strategy_type = builtin.strategy_type
        params = dict(DEFAULT_PARAMETERS.get(strategy_type, {}))
        return builtin, strategy_type, params, f"builtin:{strategy_type}"
    except ValueError:
        strategy_type = "RSI_THRESHOLD" if "rsi" in strategy_id.lower() else "MA_CROSSOVER"
        params = dict(DEFAULT_PARAMETERS[strategy_type])
        return get_strategy(strategy_type), strategy_type, params, f"builtin:{strategy_type}"


def resolve_strategy_instance(mongo: MongoStorage, strategy_id: str) -> tuple[BaseStrategy, dict[str, Any]]:
    """
    Resolves a BaseStrategy instance and its parameters from either MongoDB (including
    user-submitted custom strategies) or the built-in STRATEGY_REGISTRY.
    """
    strategy, _, params, _ = resolve_strategy(mongo, strategy_id)
    return strategy, params


IST = timezone(timedelta(hours=5, minutes=30))


def _parse_day(value: Optional[str], label: str) -> Optional[date]:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ValueError(f"{label} '{value}' must be a date in YYYY-MM-DD format.")


def ist_date(ts: datetime) -> date:
    """Trading date (IST) of a tick timestamp; naive timestamps are UTC."""
    return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(IST).date()


def filter_period(ticks: list[Tick], dataset_name: str, start_date: Optional[str], end_date: Optional[str]) -> list[Tick]:
    """Keeps ticks whose IST trading date lies in [start_date, end_date]; either end may be open."""
    start, end = _parse_day(start_date, "From (start date)"), _parse_day(end_date, "To (end date)")
    if start and end and start > end:
        raise ValueError(f"The start date {start} is after the end date {end}.")
    if not start and not end:
        return ticks
    kept = [t for t in ticks if (not start or ist_date(t.timestamp) >= start) and (not end or ist_date(t.timestamp) <= end)]
    if not kept:
        first, last = min(ist_date(t.timestamp) for t in ticks), max(ist_date(t.timestamp) for t in ticks)
        raise ValueError(
            f"No bars between {start or 'the start'} and {end or 'the end'}: dataset '{dataset_name}' covers {first} to {last}."
        )
    return kept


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

    def _load_ticks(self, dataset_name: str) -> list[Tick]:
        ticks = self.mongo.get_ticks(dataset_name)
        if not ticks:
            # Auto-bootstrap baseline_ticks if synthetic_ticks.csv exists
            synth_path = Path("data/synthetic_ticks.csv")
            if dataset_name in ("baseline_ticks", "default") and synth_path.exists():
                self.mongo.save_ticks(Sequencer.load_csv(str(synth_path)), dataset_name=dataset_name)
                ticks = self.mongo.get_ticks(dataset_name)
        if not ticks:
            raise ValueError(
                f"No ticks found in MongoDB for dataset: '{dataset_name}'. "
                f"Seed default ticks with `glassledger db migrate` or import via "
                f"`glassledger dataset import data/synthetic_ticks.csv --name {dataset_name}`."
            )
        return ticks

    def run_strategy(
        self,
        dataset_name: str,
        strategy_id: str,
        run_id: str,
        drop_seq: Optional[int] = None,
        fail_before_settlement_seq: Optional[int] = None,
        show_progress: bool = True,
        parameters: Optional[dict[str, Any]] = None,
        initial_capital: Decimal = DEFAULT_CAPITAL,
        quantity: int = DEFAULT_QUANTITY,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        skip_short_covers: bool = False,
    ) -> dict[str, Any]:
        """
        Runs a strategy over a stored tick dataset as one backtest:
          - the run trades on its own new account (investor) funded with initial_capital;
          - its configuration, exact parameters and status are kept in MongoDB backtest_runs;
          - for every tick the decision is logged in MongoDB FIRST, then any order is settled
            in one PostgreSQL transaction (insufficient funds or shares -> REJECTED order).
        """
        if self.mongo.get_backtest_run(run_id) or self.mongo.db.strategy_execution_log.find_one(
            {"decision_id": {"$regex": f"^dec_{run_id}_"}}
        ):
            raise ValueError(f"Run id '{run_id}' already exists; choose a new run id.")
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        initial_capital = Decimal(str(initial_capital))
        if initial_capital <= 0:
            raise ValueError("initial_capital must be positive")

        strategy, strategy_type, base_params, fingerprint = resolve_strategy(self.mongo, strategy_id)
        run_parameters = {**base_params, **(parameters or {})}
        if strategy_type == "CUSTOM" and parameters:
            # constructed again so a strategy that reads settings in __init__(params) sees this run's values
            strategy, _, _, _ = resolve_strategy(self.mongo, strategy_id, run_parameters)

        _parse_day(start_date, "From (start date)"), _parse_day(end_date, "To (end date)")
        ticks = filter_period(self._load_ticks(dataset_name), dataset_name, start_date, end_date)
        symbols = sorted({t.symbol for t in ticks})
        if len(symbols) != 1:
            raise ValueError(
                f"Dataset '{dataset_name}' contains {len(symbols)} symbols ({', '.join(symbols[:5])}); "
                "a backtest run trades exactly one symbol."
            )

        investor_id = self.pg.create_investor(
            name=f"Backtest {run_id}"[:100], email=f"{run_id}@backtest.local", opening_balance=initial_capital
        )
        started = datetime.now(timezone.utc)
        self.mongo.create_backtest_run({
            "run_id": run_id,
            "investor_id": investor_id,
            "strategy_id": strategy_id,
            "strategy_type": strategy_type,
            "strategy_fingerprint": fingerprint,
            "parameters": run_parameters,
            "dataset_name": dataset_name,
            "start_date": start_date or None,
            "end_date": end_date or None,
            "symbol": symbols[0],
            "initial_capital": initial_capital,
            "quantity_per_trade": quantity,
            "drop_seq": drop_seq,
            "skip_short_covers": bool(skip_short_covers),
            "broker": type(self.broker).__name__,
            "status": "RUNNING",
            "status_reason": None,
            "ticks_evaluated": 0,
            "started_at": started,
            "finished_at": None,
        })

        state: dict[str, Any] = {}
        untraded_short = False  # long-only ledger: a SELL refused for lack of shares was a short entry
        counts = {"ticks_evaluated": 0, "decisions_logged": 0, "orders_placed": 0,
                  "fills_settled": 0, "orders_rejected": 0}

        try:
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                TaskProgressColumn(),
                disable=not show_progress,
            ) as progress:
                task = progress.add_task(f"Running {strategy_id} on {dataset_name}", total=len(ticks))

                for seq, tick in Sequencer.stream_ticks(ticks, drop_seq=drop_seq):
                    # 1. Pure strategy evaluation
                    try:
                        state, signal, snapshot = strategy.evaluate(state, tick, run_parameters)
                    except Exception as e:
                        hint = ("" if tick.has_ohlc else
                                " Note: this dataset has no open/high/low (close-only bars); a strategy that reads"
                                " bar.open/high/low needs a dataset converted with OHLC.")
                        raise ValueError(
                            f"Strategy failed at bar {seq} ({tick.timestamp:%Y-%m-%d %H:%M} UTC): "
                            f"{type(e).__name__}: {e}.{hint}"
                        ) from e
                    signal = signal or Signal.HOLD  # a strategy may return None for "do nothing"
                    counts["ticks_evaluated"] += 1

                    decision_id = f"dec_{run_id}_{seq:06d}"
                    order_id: Optional[str] = None
                    order: Optional[OrderIntent] = None

                    if signal in (Signal.BUY, Signal.SELL):
                        order_id = f"ord_{run_id}_{seq:06d}"
                        side = OrderSide.BUY if signal == Signal.BUY else OrderSide.SELL
                        if side == OrderSide.BUY:
                            # Reserve the estimated cost plus a slippage and fee cushion
                            estimated_price = tick.price + settings.default_slippage
                            cost = Decimal(quantity) * estimated_price
                            reserved_amount = (cost * (Decimal("1.0000") + settings.default_fee_rate)).quantize(Decimal("0.0001"))
                        else:
                            reserved_amount = Decimal("0.0000")
                        order = OrderIntent(
                            order_id=order_id,
                            investor_id=investor_id,
                            symbol=tick.symbol,
                            side=side,
                            quantity=quantity,
                            price=tick.price,
                            reserved_amount=reserved_amount,
                            status=OrderStatus.PENDING,
                            decision_ref=decision_id,
                        )

                    # 2. Write ordering: the decision goes to MongoDB FIRST
                    self.mongo.log_decision(DecisionSnapshot(
                        decision_id=decision_id,
                        strategy_id=f"{strategy_id}@{run_id}",
                        evaluation_seq=seq,
                        trigger_tick={
                            "event_id": tick.event_id,
                            "symbol": tick.symbol,
                            "price": str(tick.price),
                            "volume": tick.volume,
                            "timestamp": tick.timestamp.isoformat(),
                            **({"open": str(tick.open), "high": str(tick.high), "low": str(tick.low)} if tick.has_ohlc else {}),
                            **({"bar_start": tick.bar_start.isoformat()} if tick.bar_start else {}),
                        },
                        indicator_state=snapshot,
                        signal=signal,
                        order_id=order_id,
                    ))
                    counts["decisions_logged"] += 1

                    # Failure injection hook between the two writes (tests)
                    if fail_before_settlement_seq is not None and seq == fail_before_settlement_seq:
                        raise RuntimeError(
                            f"INJECTED_FAILURE_AFTER_MONGO_BEFORE_POSTGRES: Simulated crash at seq {seq}"
                        )

                    # 3. Then intake -> broker -> settlement in one PostgreSQL transaction
                    if order is not None and skip_short_covers and untraded_short and order.side == OrderSide.BUY:
                        # This BUY covers a short the ledger could not open: skip it instead of opening a long.
                        self.pg.record_skipped_order(order, "SHORT_COVER_SKIPPED: covers a short that was not opened (long-only ledger)")
                        untraded_short = False
                        counts["orders_placed"] += 1
                        counts["orders_rejected"] += 1
                        order = None
                    if order is not None:
                        result = self.pg.execute_order(order, self.broker)
                        if (order.side == OrderSide.SELL and result["status"] == "REJECTED"
                                and "INSUFFICIENT_HOLDINGS" in str(result.get("reason", ""))):
                            untraded_short = True
                        if not result.get("replayed"):
                            counts["orders_placed"] += 1
                            if result["status"] == "FILLED":
                                counts["fills_settled"] += 1
                            elif result["status"] == "REJECTED":
                                counts["orders_rejected"] += 1

                    progress.update(task, advance=1)
        except BaseException as e:
            self.mongo.update_backtest_run(run_id, {
                "status": "FAILED", "status_reason": str(e)[:255],
                "finished_at": datetime.now(timezone.utc), **counts,
            })
            raise

        # Mark the symbol at the close of its last tick, so holdings are valued at the latest bar.
        self.pg.update_stock_price(symbols[0], ticks[-1].price)
        self.mongo.update_backtest_run(run_id, {
            "status": "COMPLETED", "finished_at": datetime.now(timezone.utc), **counts,
        })

        investor = self.pg.get_investor_account(investor_id)
        holdings = self.pg.get_holdings(investor_id)
        journal = self.pg.get_journal_summary(investor_id)
        return {
            "run_id": run_id,
            "investor_id": investor_id,
            "dataset_name": dataset_name,
            "strategy_id": strategy_id,
            "strategy_type": strategy_type,
            "parameters": run_parameters,
            **counts,
            "wallet_balance": str(investor.get("wallet_balance", "0.0000")),
            "reserved_cash": str(investor.get("reserved_cash", "0.0000")),
            "total_debit": str(journal.get("total_debit", "0.0000")),
            "total_credit": str(journal.get("total_credit", "0.0000")),
            "holdings": holdings,
        }
