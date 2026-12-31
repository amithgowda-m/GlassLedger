"""
Backtest results for one run, computed from what the run actually recorded:

  - MongoDB strategy_execution_log: one decision per bar (price, time, signal, indicators);
  - PostgreSQL orders / fills / journal_entries of the run's own account (investor_id).

Nothing here is stored; every figure is re-derived from the ledger and the decision log, so it
always agrees with them. Money stays Decimal; only the Sharpe ratio uses float arithmetic.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
from typing import Any, Optional

from glassledger.storage.mongo import MongoStorage, _from_bson
from glassledger.storage.postgres import PostgresStorage

IST = timezone(timedelta(hours=5, minutes=30))
ZERO = Decimal("0")


class RunNotFound(Exception):
    pass


def _dec(v: Any) -> Decimal:
    return Decimal(str(v if v is not None else "0"))


def _seq_of(order_id: str) -> int:
    return int(order_id.rsplit("_", 1)[1])


def _parse_time(ts: Any) -> datetime:
    if isinstance(ts, datetime):
        dt = ts
    else:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def get_run(mongo: MongoStorage, run_id: str) -> dict[str, Any]:
    doc = mongo.get_backtest_run(run_id)
    if not doc:
        raise RunNotFound(f"No backtest run '{run_id}'.")
    return doc


def _bars(mongo: MongoStorage, run_id: str, only_signals: bool = False) -> list[dict[str, Any]]:
    flt: dict[str, Any] = {"decision_id": {"$regex": f"^dec_{run_id}_"}}
    if only_signals:
        flt["signal"] = {"$in": ["BUY", "SELL"]}
    docs = [_from_bson(d) for d in mongo.db.strategy_execution_log.find(flt, {"_id": 0})]
    docs.sort(key=lambda d: int(d["evaluation_seq"]))
    return docs


def _fill_rows(pg: PostgresStorage, investor_id: int) -> list[dict[str, Any]]:
    """Every order of the account with its fill (if any), cash movement and realized P&L."""
    return pg._query(
        """
        SELECT o.order_id, o.side, o.quantity AS order_qty, o.price AS order_price, o.status, o.status_reason,
               f.fill_id, f.quantity AS fill_qty, f.price AS fill_price, f.fee,
               (SELECT SUM(j.debit - j.credit) FROM journal_entries j
                 WHERE j.fill_id = f.fill_id AND j.ledger_account = 'CASH') AS cash_change,
               (SELECT SUM(j.credit - j.debit) FROM journal_entries j
                 WHERE j.fill_id = f.fill_id AND j.ledger_account = 'REALIZED_GAIN_LOSS') AS realized
        FROM orders o
        LEFT JOIN fills f ON f.order_id = o.order_id
        WHERE o.investor_id = %s
        """,
        (investor_id,),
    )


def run_trades(pg: PostgresStorage, mongo: MongoStorage, run_id: str) -> list[dict[str, Any]]:
    """Every order of the run in bar order: filled ones with price, charges and gain; rejected ones with the reason."""
    run = get_run(mongo, run_id)
    bars = {int(d["evaluation_seq"]): d for d in _bars(mongo, run_id, only_signals=True)}
    trades = []
    for r in _fill_rows(pg, run["investor_id"]):
        seq = _seq_of(r["order_id"])
        bar = bars.get(seq, {})
        tick = bar.get("trigger_tick", {})
        filled = r["fill_id"] is not None
        trades.append({
            "seq": seq,
            "bar_time": _parse_time(tick["timestamp"]).isoformat() if tick.get("timestamp") else None,
            "side": r["side"],
            "status": r["status"],
            "reason": r["status_reason"],
            "quantity": int(r["fill_qty"] if filled else r["order_qty"]),
            "signal_price": _dec(tick.get("price", r["order_price"])),
            "fill_price": _dec(r["fill_price"]) if filled else None,
            "charges": _dec(r["fee"]) if filled else None,
            "cash_change": _dec(r["cash_change"]) if filled else None,
            "realized_pnl": _dec(r["realized"]) if filled and r["realized"] is not None else (ZERO if filled and r["side"] == "SELL" else None),
            "indicators": bar.get("indicator_state", {}),
            "order_id": r["order_id"],
            "decision_id": f"dec_{run_id}_{seq:06d}",
            "trace_entry_id": f"j_csh_{r['fill_id']}" if filled else None,
        })
    trades.sort(key=lambda t: t["seq"])
    return trades


def run_equity(pg: PostgresStorage, mongo: MongoStorage, run_id: str) -> list[dict[str, Any]]:
    """
    One point per bar: price, cash, shares held, equity (cash + shares x price) and drawdown from the peak,
    plus the bar itself (open/high/low when the dataset has them, volume, bar start) for charting.
    """
    run = get_run(mongo, run_id)
    flows: dict[int, tuple[Decimal, int]] = {}
    for r in _fill_rows(pg, run["investor_id"]):
        if r["fill_id"] is None:
            continue
        qty = int(r["fill_qty"]) * (1 if r["side"] == "BUY" else -1)
        flows[_seq_of(r["order_id"])] = (_dec(r["cash_change"]), qty)

    cash, position = _dec(run["initial_capital"]), 0
    peak: Optional[Decimal] = None
    curve = []
    for d in _bars(mongo, run_id):
        seq = int(d["evaluation_seq"])
        price = _dec(d["trigger_tick"]["price"])
        if seq in flows:
            cash += flows[seq][0]
            position += flows[seq][1]
        equity = cash + position * price
        peak = equity if peak is None or equity > peak else peak
        tick = d["trigger_tick"]
        curve.append({
            "seq": seq,
            "time": _parse_time(tick["timestamp"]).isoformat(),
            "bar_start": _parse_time(tick["bar_start"]).isoformat() if tick.get("bar_start") else None,
            "open": _dec(tick["open"]) if tick.get("open") is not None else None,
            "high": _dec(tick["high"]) if tick.get("high") is not None else None,
            "low": _dec(tick["low"]) if tick.get("low") is not None else None,
            "volume": int(tick.get("volume") or 0),
            "price": price,
            "signal": str(d["signal"]),
            "cash": cash,
            "position": position,
            "equity": equity,
            "drawdown_pct": ((equity / peak) - 1) * 100 if peak else ZERO,
        })
    return curve


def run_metrics(pg: PostgresStorage, mongo: MongoStorage, run_id: str) -> dict[str, Any]:
    run = get_run(mongo, run_id)
    curve = run_equity(pg, mongo, run_id)
    trades = run_trades(pg, mongo, run_id)
    initial = _dec(run["initial_capital"])
    filled = [t for t in trades if t["status"] == "FILLED"]
    sells = [t for t in filled if t["side"] == "SELL"]
    final_equity = curve[-1]["equity"] if curve else initial

    # Daily returns from the last equity of each IST trading day; Sharpe annualized with sqrt(252), risk-free 0.
    day_close: "OrderedDict[str, Decimal]" = OrderedDict()
    for p in curve:
        day_close[datetime.fromisoformat(p["time"]).astimezone(IST).date().isoformat()] = p["equity"]
    closes = [float(initial)] + [float(v) for v in day_close.values()]
    rets = [b / a - 1 for a, b in zip(closes, closes[1:]) if a]
    sharpe = None
    if len(rets) >= 2:
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
        sharpe = round(mean / sd * math.sqrt(252), 2) if sd > 0 else None

    holdings = pg.get_holdings(run["investor_id"])
    first_price = curve[0]["price"] if curve else None
    last_price = curve[-1]["price"] if curve else None
    return {
        "run_id": run_id,
        "status": run["status"],
        "strategy_id": run["strategy_id"],
        "strategy_type": run["strategy_type"],
        "parameters": run.get("parameters", {}),
        "dataset_name": run["dataset_name"],
        "symbol": run.get("symbol"),
        "bars": len(curve),
        "period_start": curve[0]["time"] if curve else None,
        "period_end": curve[-1]["time"] if curve else None,
        "initial_capital": initial,
        "final_equity": final_equity,
        "total_return_pct": (final_equity / initial - 1) * 100,
        "buy_and_hold_return_pct": (last_price / first_price - 1) * 100 if first_price else ZERO,
        "max_drawdown_pct": min((p["drawdown_pct"] for p in curve), default=ZERO),
        "sharpe_ratio": sharpe,
        "orders": len(trades),
        "fills": len(filled),
        "buys": sum(1 for t in filled if t["side"] == "BUY"),
        "sells": len(sells),
        "orders_rejected": sum(1 for t in trades if t["status"] == "REJECTED"),
        "win_rate_pct": (Decimal(sum(1 for t in sells if (t["realized_pnl"] or ZERO) > 0)) / len(sells) * 100) if sells else ZERO,
        "realized_pnl": sum((t["realized_pnl"] or ZERO for t in sells), ZERO),
        "unrealized_pnl": sum((_dec(h["unrealized_pnl"]) for h in holdings), ZERO),
        "charges": sum((t["charges"] or ZERO for t in filled), ZERO),
        "exposure_pct": (Decimal(sum(1 for p in curve if p["position"] > 0)) / len(curve) * 100) if curve else ZERO,
        "final_position": curve[-1]["position"] if curve else 0,
    }
