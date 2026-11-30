"""
Replay verification: re-evaluate a recorded run and compare it with what was logged.

For every decision of the run (in evaluation order), the recorded trigger tick is fed back into
the same strategy with the same parameters, and the resulting signal and indicator values are
compared with the decision document. Any difference is reported as a mismatch.

Caveat: parameters are resolved now (strategies collection or name-based default), not read from
the decision log; if a strategy's parameters were edited after the run, replay reports mismatches.
"""
from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Any

from glassledger.domain.models import Tick
from glassledger.domain.strategies import get_strategy
from glassledger.engine.runner import resolve_strategy
from glassledger.storage.mongo import MongoStorage, _from_bson, _to_bson


def _normalize(value: Any) -> str:
    """Stable text form so Decimal/Decimal128/str round-trips compare equal."""
    return json.dumps(_from_bson(_to_bson(value)), sort_keys=True, default=str)


def _tick_from(trigger: dict[str, Any]) -> Tick:
    ts = trigger["timestamp"]
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    start = trigger.get("bar_start")
    if isinstance(start, str):
        start = datetime.fromisoformat(start.replace("Z", "+00:00"))
    if isinstance(start, datetime) and start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return Tick(event_id=trigger["event_id"], symbol=trigger["symbol"], price=Decimal(str(trigger["price"])),
                volume=int(trigger["volume"]), timestamp=ts, open=trigger.get("open"), high=trigger.get("high"),
                low=trigger.get("low"), bar_start=start)


def verify_replay(mongo: MongoStorage, run_id: str) -> dict[str, Any]:
    decisions = [
        _from_bson(d)
        for d in mongo.db.strategy_execution_log.find({"decision_id": {"$regex": f"^dec_{run_id}_"}}, {"_id": 0})
    ]
    decisions.sort(key=lambda d: int(d["evaluation_seq"]))
    if not decisions:
        return {"run_id": run_id, "error": f"No recorded decisions found for run '{run_id}'."}

    base_strategy_id = str(decisions[0]["strategy_id"]).split("@", 1)[0]
    strategy, strategy_type, parameters, fingerprint = resolve_strategy(mongo, base_strategy_id)
    run_doc = mongo.get_backtest_run(run_id)
    code_changed = False
    if run_doc:
        # Use exactly the parameters the run used, and notice if the strategy code changed since.
        parameters = dict(run_doc.get("parameters") or parameters)
        if strategy_type == "CUSTOM":  # constructed with the run's parameters, as the run did
            strategy, _, _, _ = resolve_strategy(mongo, base_strategy_id, parameters)
        code_changed = run_doc.get("strategy_fingerprint") not in (None, fingerprint)

    state: dict[str, Any] = {}
    mismatches: list[dict[str, Any]] = []
    for d in decisions:
        state, signal, snapshot = strategy.evaluate(state, _tick_from(d["trigger_tick"]), parameters)
        recorded_signal, replayed_signal = str(d["signal"]), str(signal)
        if recorded_signal != replayed_signal:
            mismatches.append({"seq": int(d["evaluation_seq"]), "field": "signal",
                               "recorded": recorded_signal, "replayed": replayed_signal})
        if _normalize(d.get("indicator_state", {})) != _normalize(snapshot):
            mismatches.append({"seq": int(d["evaluation_seq"]), "field": "indicator values",
                               "recorded": d.get("indicator_state"), "replayed": snapshot})

    return {
        "run_id": run_id,
        "strategy_id": base_strategy_id,
        "strategy_type": strategy_type,
        "parameters": parameters,
        "parameters_source": "run record" if run_doc else "current strategy config",
        "strategy_code_changed_since_run": code_changed,
        "decisions_checked": len(decisions),
        "mismatches": mismatches,
        "ok": not mismatches,
    }
