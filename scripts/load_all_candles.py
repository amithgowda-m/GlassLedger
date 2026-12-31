"""
Loads every symbol in data/candles/candles_1m as 15-minute OHLC datasets in MongoDB.

  python scripts/load_all_candles.py                 # all symbols
  python scripts/load_all_candles.py TCS INFY        # only these
  python scripts/load_all_candles.py --dry-run       # show the datasets that would be made

One dataset per symbol (`tcs_15m`), cut at split/bonus ex-dates from the latest quality report
(`abc_15m_<start>_<end>`). Resumable: datasets already loaded are skipped. Stops before the disk
holding MongoDB's data drops below --min-free-gb. A log of every dataset goes to data/imports/.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import time

from glassledger.ingest.bulk import load_symbol, plan_segments, symbol_date_range
from glassledger.ingest.candles import latest_report, load_report
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage

DATA_DIR = Path("data/candles")
REPORTS_DIR = Path("data/reports")
LOG_DIR = Path("data/imports")


def mongo_data_drive(mongo: MongoStorage) -> str:
    try:
        path = mongo.db.client.admin.command("getCmdLineOpts")["parsed"]["storage"]["dbPath"]
        return str(Path(path).anchor or path)
    except Exception:
        return "C:\\" if sys.platform == "win32" else "/"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("symbols", nargs="*", help="symbols to load (default: all)")
    p.add_argument("--min-free-gb", type=float, default=5.0, help="stop if MongoDB's disk has less free space than this")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)

    all_symbols = sorted(d.name.split("=", 1)[1] for d in (DATA_DIR / "candles_1m").iterdir() if d.name.startswith("symbol="))
    symbols = [s for s in all_symbols if not args.symbols or s in set(args.symbols)]
    report = latest_report(REPORTS_DIR)
    print(f"{len(symbols)} symbols; quality report: {report}")

    if args.dry_run:
        for sym in symbols:
            first, last = symbol_date_range(DATA_DIR, sym)
            for seg in plan_segments(sym, first, last, load_report(report, sym).corporate_actions):
                print(f"  {seg['dataset']:<40} {seg['start']} .. {seg['end']}")
        return 0

    pg, mongo = PostgresStorage(), MongoStorage()
    if mongo.is_sqlite_fallback:
        print("MongoDB is not reachable; refusing to bulk-load into the fallback.", file=sys.stderr)
        return 2
    drive = mongo_data_drive(mongo)
    existing = {e["dataset_name"] for e in mongo.get_dataset_catalog()}
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"load_all_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.jsonl"
    totals = {"loaded": 0, "skipped": 0, "refused": 0, "bars": 0}
    started = time.time()
    with open(log_path, "w", encoding="utf-8") as log:
        for n, sym in enumerate(symbols, 1):
            free_gb = shutil.disk_usage(drive).free / 1e9
            if free_gb < args.min_free_gb:
                print(f"STOPPED before {sym}: only {free_gb:.1f} GB free on {drive} (minimum {args.min_free_gb} GB). "
                      "Re-run later to continue; loaded datasets are skipped.")
                break
            try:
                rows = load_symbol(pg, mongo, DATA_DIR, sym, load_report(report, sym), existing)
            except Exception as e:  # one bad symbol must not stop the rest
                rows = [{"symbol": sym, "status": f"error: {type(e).__name__}: {e}"}]
            for r in rows:
                log.write(json.dumps(r) + "\n")
                key = "loaded" if r["status"] == "loaded" else "skipped" if r["status"].startswith("skipped") else "refused"
                totals[key] += 1
                totals["bars"] += r.get("bars", 0)
            log.flush()
            summary = ", ".join(f"{r.get('dataset', sym)}: {r['status']}" + (f" ({r['bars']:,} bars)" if r.get("bars") else "") for r in rows)
            elapsed = time.time() - started
            print(f"[{n}/{len(symbols)}] {summary}   ({elapsed / 60:.1f} min, {free_gb:.1f} GB free)", flush=True)

    print(f"Done: {totals['loaded']} datasets loaded ({totals['bars']:,} bars), {totals['skipped']} skipped, "
          f"{totals['refused']} refused or failed. Log: {log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
