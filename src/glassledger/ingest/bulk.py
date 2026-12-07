"""
Loads every symbol's 1-minute candles as 15-minute OHLC datasets.

- One dataset per symbol covering all its dates (`tcs_15m`); the period is chosen per backtest.
- Raw prices jump at a split/bonus ex-date, so a symbol's history is cut at every ex-date listed in
  the quality report and each piece becomes its own dataset (`abc_15m_2022-01-03_2023-01-31`).
  No dataset therefore contains a fake crash or jump.
- Resumable: a dataset already in the catalog is skipped.
"""
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import re
from typing import Any

from glassledger.domain.models import Tick
from glassledger.ingest.candles import ConversionError, ReportContext, _src, convert

BATCH = 5000


def dataset_slug(symbol: str) -> str:
    s = symbol.lower().replace("&", "_and_")
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


def plan_segments(symbol: str, first: str, last: str, actions: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Date ranges for a symbol's datasets: the whole history, cut before every ex-date inside it."""
    cuts = sorted({a["ex_date"] for a in actions if first < a["ex_date"] <= last})
    slug = dataset_slug(symbol)
    if not cuts:
        return [{"dataset": f"{slug}_15m", "start": first, "end": last}]
    starts = [first] + cuts
    ends = [(date.fromisoformat(c) - timedelta(days=1)).isoformat() for c in cuts] + [last]
    return [{"dataset": f"{slug}_15m_{s}_{e}", "start": s, "end": e} for s, e in zip(starts, ends) if s <= e]


def symbol_date_range(data_dir: Path, symbol: str) -> tuple[str, str]:
    import duckdb

    con = duckdb.connect()
    try:
        lo, hi = con.execute(f"SELECT min(trade_date), max(trade_date) FROM {_src(Path(data_dir), '1m', symbol)}").fetchone()
    finally:
        con.close()
    return str(lo)[:10], str(hi)[:10]


def _to_tick(t: dict[str, str]) -> Tick:
    from datetime import datetime

    return Tick(event_id=t["event_id"], symbol=t["symbol"], price=Decimal(t["price"]), volume=int(t["volume"]),
                timestamp=datetime.fromisoformat(t["timestamp"]), open=t["open"], high=t["high"], low=t["low"],
                bar_start=datetime.fromisoformat(t["bar_start"]))


def load_symbol(pg: Any, mongo: Any, data_dir: Path, symbol: str, ctx: ReportContext,
                existing: set[str]) -> list[dict[str, Any]]:
    """Converts and stores every dataset of one symbol. Returns one result row per dataset."""
    first, last = symbol_date_range(data_dir, symbol)
    results = []
    last_close = None
    for seg in plan_segments(symbol, first, last, ctx.corporate_actions):
        row = {"symbol": symbol, **seg}
        if seg["dataset"] in existing:
            results.append({**row, "status": "skipped (already loaded)"})
            continue
        seg_ctx = replace(ctx, corporate_actions=[a for a in ctx.corporate_actions
                                                  if not (seg["start"] <= a["ex_date"] <= seg["end"])])
        try:
            raw, report = convert(data_dir, symbol, seg["start"], seg["end"], seg_ctx)
        except ConversionError as e:
            results.append({**row, "status": f"refused: {e}"})
            continue
        inserted = 0
        for i in range(0, len(raw), BATCH):
            inserted += mongo.save_ticks([_to_tick(t) for t in raw[i:i + BATCH]], dataset_name=seg["dataset"])
        last_close = Decimal(raw[-1]["price"]) if raw else last_close
        results.append({**row, "status": "loaded", "bars": len(raw), "inserted": inserted,
                        "sessions": report["sessions"], "excluded_days": len(report["excluded_days"])})
    if last_close is not None:
        pg.register_stock(symbol, symbol, "NSE", "Equities", last_close)  # insert-only
    return results
