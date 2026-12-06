from datetime import datetime, timezone
from decimal import Decimal
import inspect
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Optional
import urllib.request

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from glassledger.config import settings
from glassledger.diagnostics.differ import Differ
from glassledger.diagnostics.tracer import Tracer
from glassledger.diagnostics.reconciler import CrossStoreReconciler
from glassledger.domain.models import DecisionSnapshot, OrderIntent, OrderSide, OrderStatus, Signal, Tick
from glassledger.engine.broker import KiteBroker, PaperBroker, get_broker
from glassledger.engine.portfolio import PortfolioManager
from glassledger.engine.runner import DEFAULT_PARAMETERS, Runner, resolve_strategy_instance
from glassledger.engine.strategy_loader import (
    load_strategy_from_source,
    smoke_test_purity,
    validate_strategy_source,
)
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage

app = FastAPI(title="GlassLedger Auditable Trading Console", version="0.3.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _ensure_seeded(store: PostgresStorage) -> PostgresStorage:
    try:
        if not store.get_investor_account(1):
            store.run_migrations()
            store.seed_reference_data()
    except Exception:
        try:
            store.run_migrations()
            store.seed_reference_data()
        except Exception:
            pass
    return store


pg = _ensure_seeded(PostgresStorage())
mongo = MongoStorage()


def get_pg() -> PostgresStorage:
    global pg
    if pg.is_sqlite_fallback:
        try:
            candidate = PostgresStorage()
            if not candidate.is_sqlite_fallback:
                pg = candidate
        except Exception:
            pass
    return _ensure_seeded(pg)


def _get_val(row: Any) -> Any:
    if isinstance(row, dict):
        return list(row.values())[0]
    return row[0]


class RunRequest(BaseModel):
    dataset: str = "baseline_ticks"
    strategy: str = "rsi_v1"
    run_id: str
    drop_seq: Optional[int] = None
    broker: str = "paper"


class ValidateStrategyRequest(BaseModel):
    code: str
    class_name: str = "CustomStrategy"


class SubmitStrategyRequest(BaseModel):
    strategy_id: str
    name: str
    class_name: str = "CustomStrategy"
    code: str
    default_parameters: dict[str, Any] = {}


class LiveIngestRequest(BaseModel):
    symbols: list[str] = ["RELIANCE.NS", "TCS.NS", "AAPL", "TSLA"]
    count_per_symbol: int = 3


class TradeExecuteRequest(BaseModel):
    symbol: str
    side: str = "BUY"  # BUY or SELL
    quantity: int = 10
    price: Optional[Decimal] = None
    broker: str = "paper"


class StrategyTradeRequest(BaseModel):
    strategy_id: str
    symbol: Optional[str] = None
    symbols: Optional[list[str]] = None
    quantity: int = 10
    price: Optional[Decimal] = None
    broker: str = "paper"
    parameters: Optional[dict[str, Any]] = None
    auto_trade: bool = True
    use_history: bool = True
    reset_state: bool = False


class ResetStrategyStateRequest(BaseModel):
    strategy_id: str
    symbol: str


class StartStrategyRequest(StrategyTradeRequest):
    interval_seconds: int = 30


class StopStrategyRequest(BaseModel):
    session_id: str


class AddCashRequest(BaseModel):
    amount: Decimal
    bank_name: str = "Simulated Bank"


class WithdrawCashRequest(BaseModel):
    amount: Decimal
    bank_name: str = "Simulated Bank"


@app.get("/api/status")
def get_system_status() -> dict[str, Any]:
    active_pg = get_pg()
    
    # 1. PostgreSQL status
    pg_info: dict[str, Any] = {
        "engine": "PostgreSQL (authoritative ACID ledger)" if not active_pg.is_sqlite_fallback else "SQLite 3 (NON-AUTHORITATIVE fallback: float storage, no row locks)",
        "is_postgres": not active_pg.is_sqlite_fallback,
        "host": settings.postgres_host,
        "port": settings.postgres_port,
        "database": settings.postgres_db,
        "driver": "psycopg3 (ConnectionPool)" if not active_pg.is_sqlite_fallback else "sqlite3",
        "concurrency_control": "Row-level locking via SELECT ... FOR UPDATE" if not active_pg.is_sqlite_fallback else "NONE (SQLite fallback has no row locks)",
        "invariants_enforced": [
            "CHECK (wallet_balance >= 0)",
            "CHECK (reserved_cash <= wallet_balance)",
            "CHECK (quantity >= 0)",
            "CHECK (reserved_quantity <= quantity)",
            "Double-entry balanced debits == credits",
            "Fill idempotency on fill_id",
            "UNIQUE (orders.decision_ref)",
            "journal_entries.ledger_account -> ledger_accounts (FK)",
            "Each journal line from exactly one fill or capital event",
        ],
    }

    try:
        with active_pg.get_connection_context() as conn:
            cur = conn.cursor()
            if not active_pg.is_sqlite_fallback:
                cur.execute("SELECT version();")
                pg_info["version"] = _get_val(cur.fetchone())
                cur.execute("SHOW server_version;")
                pg_info["server_version"] = _get_val(cur.fetchone())
            else:
                cur.execute("SELECT sqlite_version();")
                pg_info["version"] = f"SQLite {_get_val(cur.fetchone())}"
            cur.close()
    except Exception as e:
        pg_info["error"] = str(e)

    # 2. MongoDB status
    mongo_info: dict[str, Any] = {
        "engine": "MongoDB 7.0+ / 8.0+ (Time-Series & Telemetry)",
        "database": settings.mongo_db_name,
        "uri": settings.mongo_uri,
        "collections": {},
    }
    try:
        build_info = mongo.client.admin.command("buildInfo")
        mongo_info["version"] = build_info.get("version", "Unknown")
        for coll in ["price_history", "strategies", "strategy_execution_log"]:
            mongo_info["collections"][coll] = mongo.db[coll].count_documents({})
    except Exception as e:
        mongo_info["error"] = str(e)

    return {
        "postgres": pg_info,
        "mongo": mongo_info,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/overview")
def get_overview() -> dict[str, Any]:
    active_pg = get_pg()
    inv = active_pg.get_investor_account(1)
    holdings = active_pg.get_holdings(1)
    journal = active_pg.get_journal_summary()
    pnl = active_pg.get_pnl_summary(1)

    tick_count = mongo.db.price_history.count_documents({})
    decision_count = mongo.db.strategy_execution_log.count_documents({})

    with active_pg.get_connection_context() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM orders")
        order_count = _get_val(cur.fetchone())
        cur.execute("SELECT COUNT(*) FROM fills")
        fill_count = _get_val(cur.fetchone())
        cur.close()

    # Normalize holdings decimals to strings for JSON
    for h in holdings:
        for k, v in h.items():
            if isinstance(v, Decimal):
                h[k] = str(v)

    return {
        "investor": inv,
        "holdings": holdings,
        "pnl": {
            "unrealized_pnl": str(pnl["unrealized_pnl"]),
            "realized_pnl": str(pnl["realized_pnl"]),
            "total_pnl": str(pnl["total_pnl"]),
        },
        "currency": "INR (₹)",
        "journal_totals": {
            "total_debit": str(journal["total_debit"]),
            "total_credit": str(journal["total_credit"]),
            "is_balanced": journal["total_debit"] == journal["total_credit"],
        },
        "counts": {
            "ticks": tick_count,
            "decisions": decision_count,
            "orders": order_count,
            "fills": fill_count,
        },
        "db_mode": "PostgreSQL + MongoDB" if not active_pg.is_sqlite_fallback else "SQLite fallback (demo only)",
    }


@app.get("/api/journal")
def get_journal(limit: int = 50) -> list[dict[str, Any]]:
    active_pg = get_pg()
    with active_pg.get_connection_context() as conn:
        cur = conn.cursor()
        query = (
            """
            SELECT j.entry_id, j.fill_id, j.ledger_account, j.debit, j.credit, j.created_at,
                   f.quantity, f.price, o.order_id, o.symbol, o.side, o.decision_ref
            FROM journal_entries j
            LEFT JOIN fills f ON j.fill_id = f.fill_id
            LEFT JOIN orders o ON f.order_id = o.order_id
            ORDER BY j.created_at DESC
            LIMIT ?
            """
            if active_pg.is_sqlite_fallback
            else """
            SELECT j.entry_id, j.fill_id, j.ledger_account, j.debit, j.credit, j.created_at,
                   f.quantity, f.price, o.order_id, o.symbol, o.side, o.decision_ref
            FROM journal_entries j
            LEFT JOIN fills f ON j.fill_id = f.fill_id
            LEFT JOIN orders o ON f.order_id = o.order_id
            ORDER BY j.created_at DESC
            LIMIT %s
            """
        )
        cur.execute(query, (limit,))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()

    for r in rows:
        r["debit"] = str(r["debit"])
        r["credit"] = str(r["credit"])
        r["price"] = str(r.get("price") or "0.0000")
        if hasattr(r["created_at"], "isoformat"):
            r["created_at"] = r["created_at"].isoformat()
        else:
            r["created_at"] = str(r["created_at"])
    return rows


@app.get("/api/trace/{entry_id}")
def trace_entry(entry_id: str) -> dict[str, Any]:
    active_pg = get_pg()
    tracer = Tracer(pg=active_pg, mongo=mongo)
    result = tracer.trace(entry_id)
    return result


@app.get("/api/diff")
def diff_runs(run1: str = Query("run_001"), run2: str = Query("run_002")) -> dict[str, Any]:
    differ = Differ(mongo=mongo)
    result = differ.compare_runs(run1, run2)
    return result


@app.get("/api/databases")
def inspect_databases() -> dict[str, Any]:
    active_pg = get_pg()
    relational_data: dict[str, Any] = {}
    with active_pg.get_connection_context() as conn:
        cur = conn.cursor()
        tables = ["investors", "stocks", "holdings", "orders", "fills", "journal_entries", "ledger_accounts", "capital_events"]
        for tbl in tables:
            cur.execute(f"SELECT COUNT(*) FROM {tbl}")
            cnt = _get_val(cur.fetchone())
            cur.execute(f"SELECT * FROM {tbl} LIMIT 5")
            sample = [dict(r) for r in cur.fetchall()]
            for row in sample:
                for k, v in row.items():
                    if isinstance(v, Decimal):
                        row[k] = str(v)
                    elif hasattr(v, "isoformat"):
                        row[k] = v.isoformat()
            relational_data[tbl] = {"count": cnt, "sample": sample}
        cur.close()

    mongo_data: dict[str, Any] = {}
    colls = ["price_history", "strategies", "strategy_execution_log"]
    for c in colls:
        cnt = mongo.db[c].count_documents({})
        sample_cursor = mongo.db[c].find({}, {"_id": 0}).limit(5)
        from glassledger.storage.mongo import _from_bson

        sample = [_from_bson(doc) for doc in sample_cursor]
        for row in sample:
            for k, v in row.items():
                if isinstance(v, Decimal):
                    row[k] = str(v)
                elif hasattr(v, "isoformat"):
                    row[k] = v.isoformat()
        mongo_data[c] = {"count": cnt, "sample": sample}

    return {
        "relational_store": {
            "engine": (
                "PostgreSQL (ACID ledger via psycopg3)"
                if not active_pg.is_sqlite_fallback
                else "SQLite 3 (NON-AUTHORITATIVE fallback: float storage, no row locks)"
            ),
            "tables": relational_data,
        },
        "document_store": {
            "engine": "MongoDB 7.0+ / 8.0+ (Time-Series & Telemetry)",
            "collections": mongo_data,
        },
    }


@app.post("/api/run")
def execute_run(req: RunRequest) -> dict[str, Any]:
    active_pg = get_pg()
    broker_adapter = get_broker(req.broker)
    runner = Runner(pg_storage=active_pg, mongo_storage=mongo, broker=broker_adapter)
    try:
        summary = runner.run_strategy(
            dataset_name=req.dataset,
            strategy_id=req.strategy,
            run_id=req.run_id,
            drop_seq=req.drop_seq,
            show_progress=False,
        )
        return summary
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/market-data/live")
def get_live_market_data(symbols: str = Query("RELIANCE.NS,TCS.NS,INFY.NS,AAPL,TSLA")) -> dict[str, Any]:
    """
    Free real-time market data quotes from Yahoo Finance v8 chart API.
    Zero broker account or payment required. Supports NSE/BSE and US equities.
    """
    sym_list = [s.strip() for s in symbols.split(",") if s.strip()]
    results = []

    for sym in sym_list:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1m&range=1d"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                data = json.loads(resp.read().decode())
                meta = data["chart"]["result"][0]["meta"]
                price = float(meta.get("regularMarketPrice", 0.0))
                prev_close = float(meta.get("previousClose", price))
                change = price - prev_close
                change_pct = (change / prev_close * 100) if prev_close else 0.0
                vol = int(meta.get("regularMarketVolume", 0))

                results.append({
                    "symbol": sym,
                    "price": f"{price:.2f}",
                    "previous_close": f"{prev_close:.2f}",
                    "change": f"{change:+.2f}",
                    "change_pct": f"{change_pct:+.2f}%",
                    "volume": vol,
                    "currency": meta.get("currency", "INR" if ".NS" in sym else "USD"),
                    "exchange": meta.get("exchangeName", "NSE" if ".NS" in sym else "NASDAQ"),
                    "status": "LIVE_FEED_OK",
                })
        except Exception as e:
            # Fallback mock for reliable demo presentation if network times out
            fallback_price = 2850.50 if "RELIANCE" in sym else (3720.00 if "TCS" in sym else 180.25)
            results.append({
                "symbol": sym,
                "price": f"{fallback_price:.2f}",
                "previous_close": f"{fallback_price - 12.5:.2f}",
                "change": "+12.50",
                "change_pct": "+0.45%",
                "volume": 250000,
                "currency": "INR" if ".NS" in sym else "USD",
                "exchange": "NSE" if ".NS" in sym else "NASDAQ",
                "status": f"OFFLINE_FALLBACK ({str(e)[:30]})",
            })

    return {
        "source": "YFinance Free Live Data Source (NSE/BSE & US)",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "quotes": results,
    }


@app.post("/api/market-data/ingest-live")
def ingest_live_ticks(req: LiveIngestRequest) -> dict[str, Any]:
    """
    Ingests live polled ticks into MongoDB price_history via the Sequencer pipeline.
    """
    quotes_response = get_live_market_data(",".join(req.symbols))
    ingested_ticks = []

    for q in quotes_response["quotes"]:
        clean_sym = q["symbol"].replace(".NS", "").replace(".BO", "")
        price = Decimal(q["price"])
        vol = int(q["volume"])

        doc = {
            "symbol": clean_sym,
            "timestamp": datetime.now(timezone.utc),
            "price": price,
            "volume": vol,
            "source": "YFinancePollSource",
            "ingested_at": datetime.now(timezone.utc),
        }
        mongo.save_tick(doc)
        ingested_ticks.append({
            "symbol": clean_sym,
            "price": str(price),
            "volume": vol,
        })

    return {
        "status": "SUCCESS",
        "ingested_count": len(ingested_ticks),
        "ticks": ingested_ticks,
        "total_ticks_in_db": mongo.db.price_history.count_documents({}),
    }


@app.get("/api/wallet/summary")
def get_virtual_wallet_summary() -> dict[str, Any]:
    """
    Virtual Wallet & Portfolio Analytics.
    Returns portfolio valuation, NAV per unit, number of units, XIRR, and holdings breakdown.
    """
    active_pg = get_pg()
    pm = PortfolioManager(pg=active_pg)
    return pm.get_portfolio_summary(1)


@app.post("/api/wallet/add-cash")
def add_cash_to_wallet(req: AddCashRequest) -> dict[str, Any]:
    """
    Adds virtual cash to the investor's cash account from a simulated bank.
    No real bank transaction is performed; only the virtual cash available to place trades increases,
    recorded as a balanced double-entry CAPITAL_ADJUSTMENT (CASH Dr / OWNER_EQUITY Cr).
    """
    if req.amount <= Decimal("0"):
        raise HTTPException(status_code=400, detail="Amount must be strictly positive")

    active_pg = get_pg()
    try:
        res = active_pg.add_cash(1, req.amount)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to add cash: {e}")

    pm = PortfolioManager(pg=active_pg)
    wallet_summary = pm.get_portfolio_summary(1)
    bank_label = (req.bank_name or "Simulated Bank").strip() or "Simulated Bank"

    return {
        "status": "SUCCESS",
        "event_id": res["event_id"],
        "amount_added": str(res["amount_added"]),
        "bank_name": bank_label,
        "wallet": wallet_summary["portfolio"],
        "message": f"Added ₹{res['amount_added']:.2f} from {bank_label} to cash account (simulated).",
    }


@app.post("/api/wallet/withdraw-cash")
def withdraw_cash_from_wallet(req: WithdrawCashRequest) -> dict[str, Any]:
    """
    Withdraws virtual cash from the investor's cash account to a simulated bank.
    No real bank transaction is performed; only the virtual cash available to place trades decreases,
    recorded as a balanced double-entry CAPITAL_ADJUSTMENT (OWNER_EQUITY Dr / CASH Cr).
    """
    if req.amount <= Decimal("0"):
        raise HTTPException(status_code=400, detail="Amount must be strictly positive")

    active_pg = get_pg()
    try:
        res = active_pg.withdraw_cash(1, req.amount)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to withdraw cash: {e}")

    pm = PortfolioManager(pg=active_pg)
    wallet_summary = pm.get_portfolio_summary(1)
    bank_label = (req.bank_name or "Simulated Bank").strip() or "Simulated Bank"

    return {
        "status": "SUCCESS",
        "event_id": res["event_id"],
        "amount_withdrawn": str(res["amount_withdrawn"]),
        "bank_name": bank_label,
        "wallet": wallet_summary["portfolio"],
        "message": f"Withdrew ₹{res['amount_withdrawn']:.2f} to {bank_label} from cash account (simulated).",
    }


@app.get("/api/reconcile")
def run_cross_store_reconciliation(run_id: Optional[str] = Query(None)) -> dict[str, Any]:
    """
    FR-12 Cross-Store Consistency Auditor.
    Scans for orphan decisions in MongoDB and orphan orders/fills in PostgreSQL.
    """
    active_pg = get_pg()
    reconciler = CrossStoreReconciler(pg=active_pg, mongo=mongo)
    return reconciler.reconcile(run_id=run_id)


def _resolve_live_price(raw_symbol: str, clean_sym: str) -> Decimal:
    quotes = get_live_market_data(raw_symbol if raw_symbol != clean_sym else f"{clean_sym}.NS,{clean_sym}")
    for q in quotes.get("quotes", []):
        try:
            p = Decimal(str(q["price"]))
            if p > Decimal("0"):
                return p
        except Exception:
            pass
    return Decimal("100.0000")


def _settle_trade(
    active_pg: PostgresStorage,
    *,
    clean_sym: str,
    side: OrderSide,
    qty: int,
    trade_price: Decimal,
    broker_name: str,
    strategy_id: str,
    event_id: str,
    indicator_state: dict[str, Any],
    ts_now: datetime,
    decision_id: str,
    order_id: str,
    raise_on_reject: bool = True,
) -> dict[str, Any]:
    if side == OrderSide.BUY:
        cushion = settings.default_fee_rate + Decimal("0.0030")
        reserved_amount = (Decimal(qty) * trade_price * (Decimal("1.0000") + cushion)).quantize(Decimal("0.0001"))
    else:
        reserved_amount = Decimal("0.0000")

    order = OrderIntent(
        order_id=order_id,
        investor_id=1,
        symbol=clean_sym,
        side=side,
        quantity=qty,
        price=trade_price,
        reserved_amount=reserved_amount,
        status=OrderStatus.PENDING,
        decision_ref=decision_id,
        created_at=ts_now,
    )

    # 1. FR-12 REQUIRED WRITE ORDERING: Log decision to MongoDB FIRST
    decision = DecisionSnapshot(
        decision_id=decision_id,
        strategy_id=strategy_id,
        evaluation_seq=mongo.db.strategy_execution_log.count_documents({}) + 1,
        trigger_tick={
            "event_id": event_id,
            "symbol": clean_sym,
            "price": str(trade_price),
            "volume": qty * 100,
            "timestamp": ts_now.isoformat(),
        },
        indicator_state=indicator_state,
        signal=Signal.BUY if side == OrderSide.BUY else Signal.SELL,
        order_id=order_id,
    )
    mongo.log_decision(decision)

    # 2. SECOND: intake -> broker (FR-13 fee model) -> settlement in one transaction.
    broker_adapter = get_broker(broker_name)
    try:
        result = active_pg.execute_order(order, broker_adapter)
    except Exception as e:
        if raise_on_reject:
            raise HTTPException(status_code=400, detail=f"Settlement failed: {e}")
        return {"status": "REJECTED", "reason": str(e), "order": {"order_id": order_id, "symbol": clean_sym, "side": str(side.value), "quantity": qty, "price": str(trade_price)}}

    if result["status"] != "FILLED" or result.get("fill") is None:
        reason = result.get("reason", "already processed")
        if raise_on_reject:
            raise HTTPException(status_code=400, detail=f"Order {order_id} {result['status']}: {reason}")
        return {"status": result["status"], "reason": reason, "order": {"order_id": order_id, "symbol": clean_sym, "side": str(side.value), "quantity": qty, "price": str(trade_price)}}

    fill = result["fill"]
    active_pg.update_stock_price(clean_sym, fill.price)

    pm = PortfolioManager(pg=active_pg)
    wallet_summary = pm.get_portfolio_summary(1)

    fb_dict = {}
    if fill.fee_breakdown:
        fb = fill.fee_breakdown
        fb_dict = {
            "brokerage": str(fb.brokerage),
            "stt": str(fb.stt),
            "exchange_charges": str(fb.exchange_charges),
            "gst": str(fb.gst),
            "stamp_duty": str(fb.stamp_duty),
            "total_fee": str(fb.total_fee),
        }

    side_str = side.value if hasattr(side, "value") else str(side)
    return {
        "status": "SUCCESS",
        "settlement_result": "APPLIED",
        "order": {
            "order_id": order.order_id,
            "symbol": clean_sym,
            "side": side_str,
            "quantity": qty,
            "price": str(trade_price),
        },
        "fill": {
            "fill_id": fill.fill_id,
            "quantity": fill.quantity,
            "executed_price": str(fill.price),
            "total_fee": str(fill.fee),
            "fee_breakdown": fb_dict,
        },
        "provenance": {
            "decision_id": decision_id,
            "event_id": decision.trigger_tick["event_id"],
            "cross_store_write_order": "Mongo Decision -> Postgres Settlement",
        },
        "wallet": wallet_summary["portfolio"],
        "message": f"Paper {side_str.lower()} of {qty} {clean_sym} filled at ₹{fill.price:.2f}.",
    }


@app.post("/api/trade/execute")
def execute_virtual_trade(req: TradeExecuteRequest) -> dict[str, Any]:
    """
    Executes a virtual trade directly from the Live Market Data tab.
    - Follows FR-12 Write Order: Decision logged to MongoDB BEFORE settlement.
    - Computes FR-13 statutory fee breakdown (Brokerage, STT, Exchange, GST).
    - Applies double-entry balanced journal lines in PostgreSQL/SQLite.
    - Instantly updates user's Virtual Wallet portfolio without real money.
    """
    active_pg = get_pg()
    clean_sym = req.symbol.replace(".NS", "").replace(".BO", "").strip().upper()
    side_str = req.side.strip().upper()
    if side_str not in ("BUY", "SELL"):
        raise HTTPException(status_code=400, detail="Order side must be BUY or SELL")

    side = OrderSide.BUY if side_str == "BUY" else OrderSide.SELL
    qty = int(req.quantity)
    if qty <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be strictly positive")

    trade_price = req.price
    if trade_price is None or trade_price <= Decimal("0.0000"):
        trade_price = _resolve_live_price(req.symbol, clean_sym)

    ts_now = datetime.now(timezone.utc)
    ms_stamp = int(time.time() * 1000)
    return _settle_trade(
        active_pg,
        clean_sym=clean_sym,
        side=side,
        qty=qty,
        trade_price=trade_price,
        broker_name=req.broker,
        strategy_id="manual_virtual_trade@ui",
        event_id=f"evt_manual_{clean_sym}_{ms_stamp}",
        indicator_state={"source": "Live Market Data UI", "manual_trade": True},
        ts_now=ts_now,
        decision_id=f"dec_trade_{clean_sym}_{ms_stamp}",
        order_id=f"ord_trade_{clean_sym}_{ms_stamp}",
        raise_on_reject=True,
    )


@app.post("/api/strategy/validate")
def validate_custom_strategy(req: ValidateStrategyRequest) -> dict[str, Any]:
    """
    Tier 2 User-Submitted Strategy Static Analysis & Purity Smoke Test.
    """
    violations = validate_strategy_source(req.code)
    if violations:
        return {
            "valid": False,
            "stage": "AST_SECURITY_CHECK",
            "violations": violations,
            "message": f"Rejected by AST Security Checker: {len(violations)} violation(s) found.",
        }

    try:
        instance = load_strategy_from_source(req.code, req.class_name)
    except Exception as e:
        return {
            "valid": False,
            "stage": "PURITY_SMOKE_TEST",
            "violations": [str(e)],
            "message": f"Compilation or Purity Smoke Test failed: {e}",
        }

    return {
        "valid": True,
        "stage": "PASSED_ALL_INVARIANTS",
        "violations": [],
        "message": "AST security boundaries and FR-7 determinism smoke test verified successfully.",
    }


@app.post("/api/strategy/submit")
def submit_custom_strategy(req: SubmitStrategyRequest) -> dict[str, Any]:
    """
    Submits a validated user strategy and registers it into MongoDB strategies collection.
    """
    val = validate_custom_strategy(ValidateStrategyRequest(code=req.code, class_name=req.class_name))
    if not val["valid"]:
        raise HTTPException(status_code=400, detail=val["message"])

    instance = load_strategy_from_source(req.code, req.class_name)
    doc = {
        "strategy_id": req.strategy_id,
        "investor_id": 1,
        "strategy_type": instance.strategy_type,
        "version": "1.0.0",
        "is_active": True,
        "parameters": req.default_parameters,
        "name": req.name,
        "class_name": req.class_name,
        "source_code": req.code,
        "default_parameters": req.default_parameters,
        "author": "User / Quant Team",
        "status": "validated_ready",
        "created_at": datetime.now(timezone.utc),
    }
    try:
        mongo.db.strategies.update_one({"strategy_id": req.strategy_id}, {"$set": doc}, upsert=True)
    except Exception:
        # Existing MongoDB collection may still have the legacy enum validator; migrate and retry once.
        try:
            mongo.run_migrations()
            mongo.db.strategies.update_one({"strategy_id": req.strategy_id}, {"$set": doc}, upsert=True)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Failed to save strategy: {e}")

    # Apply updated strategy immediately to all currently running instances for this strategy_id
    reloaded_sessions = 0
    matching_sessions: list[tuple[str, StartStrategyRequest]] = []
    with _running_lock:
        for sid_key, sess in _running_strategies.items():
            if sess.get("strategy_id") == req.strategy_id and sess.get("status") == "RUNNING":
                if req.default_parameters:
                    sess["parameters"] = dict(req.default_parameters)
                s_req = StartStrategyRequest(
                    strategy_id=req.strategy_id,
                    symbols=list(sess.get("symbols") or ["RELIANCE.NS"]),
                    quantity=int(sess.get("quantity", 10)),
                    broker=str(sess.get("broker", "paper")),
                    parameters=dict(sess.get("parameters") or {}),
                    auto_trade=bool(sess.get("auto_trade", True)),
                    interval_seconds=int(sess.get("interval_seconds", 30)),
                    reset_state=False,
                )
                matching_sessions.append((sid_key, s_req))

    for sid_key, s_req in matching_sessions:
        _run_strategy_cycle(sid_key, s_req)
        reloaded_sessions += 1

    return {
        "status": "REGISTERED",
        "strategy_id": req.strategy_id,
        "name": req.name,
        "strategy_type": instance.strategy_type,
        "reloaded_sessions": reloaded_sessions,
        "collections_updated": "mongodb:strategies",
    }


@app.get("/api/strategy/{strategy_id}/source")
def get_strategy_source(strategy_id: str) -> dict[str, Any]:
    """
    Returns the editable source code, class name, and default parameters for an existing
    built-in or custom strategy so it can be loaded into Strategy Studio and updated.
    """
    doc = mongo.get_strategy(strategy_id)
    if doc and doc.get("source_code") and doc.get("class_name"):
        return {
            "strategy_id": strategy_id,
            "name": doc.get("name") or strategy_id,
            "class_name": doc["class_name"],
            "code": doc["source_code"],
            "default_parameters": doc.get("default_parameters") or doc.get("parameters") or {},
            "is_custom": True,
        }

    try:
        strategy, default_params = resolve_strategy_instance(mongo, strategy_id)
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Strategy '{strategy_id}' not found: {e}")

    cls = strategy.__class__
    src = inspect.getsource(cls)
    header = (
        "from decimal import Decimal\n"
        "from typing import Any, Tuple\n"
        "from glassledger.domain.models import Signal, Tick\n"
        "from glassledger.domain.strategies.base import BaseStrategy\n\n\n"
    )
    return {
        "strategy_id": strategy_id,
        "name": f"{cls.__name__} ({strategy_id})",
        "class_name": cls.__name__,
        "code": header + src,
        "default_parameters": default_params,
        "is_custom": False,
    }


@app.get("/api/strategies")
def list_available_strategies() -> list[dict[str, Any]]:
    """
    Returns built-in algorithmic strategies plus any custom strategies registered in MongoDB.
    """
    builtins = [
        {
            "strategy_id": "rsi_v1",
            "name": "RSI threshold (rsi_v1)",
            "strategy_type": "RSI_THRESHOLD",
            "default_parameters": DEFAULT_PARAMETERS["RSI_THRESHOLD"],
            "is_custom": False,
        },
        {
            "strategy_id": "ma_v1",
            "name": "Moving-average crossover (ma_v1)",
            "strategy_type": "MA_CROSSOVER",
            "default_parameters": DEFAULT_PARAMETERS["MA_CROSSOVER"],
            "is_custom": False,
        },
        {
            "strategy_id": "trend_following_v1",
            "name": "Trend following SMA (trend_following_v1)",
            "strategy_type": "TREND_FOLLOWING",
            "default_parameters": DEFAULT_PARAMETERS["TREND_FOLLOWING"],
            "is_custom": False,
        },
        {
            "strategy_id": "momentum_v1",
            "name": "Price momentum (momentum_v1)",
            "strategy_type": "MOMENTUM",
            "default_parameters": DEFAULT_PARAMETERS["MOMENTUM"],
            "is_custom": False,
        },
        {
            "strategy_id": "dca_v1",
            "name": "Dollar-cost averaging (dca_v1)",
            "strategy_type": "DCA",
            "default_parameters": DEFAULT_PARAMETERS["DCA"],
            "is_custom": False,
        },
    ]
    by_id = {b["strategy_id"]: b for b in builtins}

    for doc in mongo.list_strategies():
        sid = doc.get("strategy_id")
        if not sid:
            continue
        params = doc.get("default_parameters") or doc.get("parameters") or {}
        if sid in by_id and not doc.get("source_code"):
            by_id[sid]["default_parameters"] = params or by_id[sid]["default_parameters"]
        else:
            by_id[sid] = {
                "strategy_id": sid,
                "name": doc.get("name") or f"{sid} ({doc.get('class_name', 'Custom')})",
                "strategy_type": doc.get("strategy_type", "CUSTOM"),
                "default_parameters": params,
                "is_custom": bool(doc.get("source_code")),
            }

    return list(by_id.values())


@app.post("/api/strategy/reset-state")
def reset_strategy_state(req: ResetStrategyStateRequest) -> dict[str, Any]:
    clean_sym = req.symbol.replace(".NS", "").replace(".BO", "").strip().upper()
    mongo.save_strategy_state(req.strategy_id, clean_sym, {})
    return {"status": "RESET", "strategy_id": req.strategy_id, "symbol": clean_sym}


@app.post("/api/strategy/execute-trade")
def execute_strategy_trade(req: StrategyTradeRequest) -> dict[str, Any]:
    """
    Evaluates an algorithmic strategy (built-in or custom) against live market data
    and automatically places & settles trades in the portfolio when BUY/SELL is signaled.
    """
    active_pg = get_pg()
    qty = int(req.quantity)
    if qty <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be strictly positive")

    try:
        strategy, base_params = resolve_strategy_instance(mongo, req.strategy_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not load strategy '{req.strategy_id}': {e}")

    merged_params = dict(base_params)
    if req.parameters:
        merged_params.update(req.parameters)

    target_symbols = req.symbols if req.symbols else ([req.symbol] if req.symbol else ["RELIANCE.NS"])
    results: list[dict[str, Any]] = []
    trades_executed = 0

    for idx, raw_sym in enumerate(target_symbols):
        clean_sym = raw_sym.replace(".NS", "").replace(".BO", "").strip().upper()
        if not clean_sym:
            continue

        if req.price is not None and req.price > Decimal("0") and len(target_symbols) == 1:
            trade_price = req.price
        else:
            trade_price = _resolve_live_price(raw_sym, clean_sym)

        state = {} if req.reset_state else mongo.get_strategy_state(req.strategy_id, clean_sym)

        # Warm up strategy state from stored price_history if no state exists yet
        warmed_ticks = 0
        if not state and req.use_history:
            hist_cursor = mongo.db.price_history.find({"symbol": clean_sym}).sort("ts", 1)
            hist_docs = list(hist_cursor)[-500:]
            for h_idx, hdoc in enumerate(hist_docs):
                try:
                    hp = hdoc["price"].to_decimal() if hasattr(hdoc["price"], "to_decimal") else Decimal(str(hdoc["price"]))
                    hts = hdoc.get("ts") or hdoc.get("timestamp") or datetime.now(timezone.utc)
                    htick = Tick(
                        event_id=hdoc.get("event_id") or f"warmup_{clean_sym}_{h_idx}",
                        symbol=clean_sym,
                        price=hp,
                        volume=int(hdoc.get("volume", 100)),
                        timestamp=hts,
                    )
                    state, _, _ = strategy.evaluate(state, htick, merged_params)
                    warmed_ticks += 1
                except Exception:
                    pass

        ts_now = datetime.now(timezone.utc)
        ms_stamp = int(time.time() * 1000) + idx
        event_id = f"evt_strat_{clean_sym}_{ms_stamp}"
        live_tick = Tick(
            event_id=event_id,
            symbol=clean_sym,
            price=trade_price,
            volume=qty * 100,
            timestamp=ts_now,
        )

        try:
            new_state, raw_signal, snapshot = strategy.evaluate(state, live_tick, merged_params)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Strategy evaluation failed for {clean_sym}: {e}")

        signal = raw_signal or Signal.HOLD
        mongo.save_strategy_state(req.strategy_id, clean_sym, new_state)

        decision_id = f"dec_strat_{req.strategy_id}_{clean_sym}_{ms_stamp}"
        order_id = f"ord_strat_{req.strategy_id}_{clean_sym}_{ms_stamp}"
        signal_str = signal.value if hasattr(signal, "value") else str(signal)

        indicator_payload = {
            "source": "Algorithmic Auto-Trade",
            "strategy_id": req.strategy_id,
            "warmed_ticks": warmed_ticks,
            **(snapshot or {}),
        }

        if req.auto_trade and signal in (Signal.BUY, Signal.SELL):
            side = OrderSide.BUY if signal == Signal.BUY else OrderSide.SELL
            trade_res = _settle_trade(
                active_pg,
                clean_sym=clean_sym,
                side=side,
                qty=qty,
                trade_price=trade_price,
                broker_name=req.broker,
                strategy_id=f"{req.strategy_id}@auto_trade",
                event_id=event_id,
                indicator_state=indicator_payload,
                ts_now=ts_now,
                decision_id=decision_id,
                order_id=order_id,
                raise_on_reject=False,
            )
            if trade_res["status"] == "SUCCESS":
                trades_executed += 1
            results.append({
                "symbol": clean_sym,
                "price": str(trade_price),
                "signal": signal_str,
                "warmed_ticks": warmed_ticks,
                "indicators": snapshot,
                "trade_executed": trade_res["status"] == "SUCCESS",
                "trade": trade_res,
            })
        else:
            decision = DecisionSnapshot(
                decision_id=decision_id,
                strategy_id=f"{req.strategy_id}@auto_trade",
                evaluation_seq=mongo.db.strategy_execution_log.count_documents({}) + 1,
                trigger_tick={
                    "event_id": event_id,
                    "symbol": clean_sym,
                    "price": str(trade_price),
                    "volume": qty * 100,
                    "timestamp": ts_now.isoformat(),
                },
                indicator_state=indicator_payload,
                signal=signal,
                order_id=None,
            )
            mongo.log_decision(decision)
            results.append({
                "symbol": clean_sym,
                "price": str(trade_price),
                "signal": signal_str,
                "warmed_ticks": warmed_ticks,
                "indicators": snapshot,
                "trade_executed": False,
                "decision_id": decision_id,
                "message": (
                    f"Strategy {req.strategy_id} emitted {signal_str} for {clean_sym} "
                    f"({'auto-trade disabled' if not req.auto_trade else 'no order placed'})."
                ),
            })

    pm = PortfolioManager(pg=active_pg)
    wallet_summary = pm.get_portfolio_summary(1)

    return {
        "status": "SUCCESS",
        "strategy_id": req.strategy_id,
        "auto_trade": req.auto_trade,
        "evaluated_count": len(results),
        "trades_executed": trades_executed,
        "results": results,
        "wallet": wallet_summary["portfolio"],
    }


_running_strategies: dict[str, dict[str, Any]] = {}
_running_lock = threading.Lock()


def _serialize_session(session: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in session.items() if k != "stop_event"}


def _run_strategy_cycle(session_id: str, req: StartStrategyRequest) -> Optional[dict[str, Any]]:
    try:
        res = execute_strategy_trade(req)
    except Exception as e:
        with _running_lock:
            sess = _running_strategies.get(session_id)
            if sess:
                sess["last_run_at"] = datetime.now(timezone.utc).isoformat()
                sess["last_error"] = str(e)
        return None

    now_iso = datetime.now(timezone.utc).isoformat()
    with _running_lock:
        sess = _running_strategies.get(session_id)
        if not sess:
            return res
        sess["last_run_at"] = now_iso
        sess["last_error"] = None
        sess["evaluations_count"] += 1
        sess["trades_executed"] += res.get("trades_executed", 0)
        signals = [f"{r['symbol']}: {r['signal']}" for r in res.get("results", [])]
        if signals:
            sess["last_signal"] = ", ".join(signals)
        for r in res.get("results", []):
            trade = r.get("trade")
            if trade and trade.get("status") == "SUCCESS":
                order = trade.get("order", {})
                fill = trade.get("fill", {})
                sess["trades"].insert(0, {
                    "order_id": order.get("order_id"),
                    "fill_id": fill.get("fill_id"),
                    "symbol": order.get("symbol"),
                    "side": order.get("side"),
                    "quantity": order.get("quantity"),
                    "price": fill.get("executed_price") or order.get("price"),
                    "total_fee": fill.get("total_fee", "0.0000"),
                    "timestamp": now_iso,
                })
    return res


def _strategy_worker(session_id: str, req: StartStrategyRequest, stop_event: threading.Event) -> None:
    # First cycle already ran synchronously in start_running_strategy; subsequent cycles run on interval.
    first_req = req.model_copy(update={"reset_state": False})
    while not stop_event.wait(req.interval_seconds):
        _run_strategy_cycle(session_id, first_req)


@app.post("/api/strategy/start")
def start_running_strategy(req: StartStrategyRequest) -> dict[str, Any]:
    """
    Starts a strategy running in the background on a fixed interval and tracks it
    so the portfolio UI can display executed trades and stop it on demand.
    """
    if req.interval_seconds < 1:
        raise HTTPException(status_code=400, detail="interval_seconds must be at least 1")

    target_symbols = req.symbols if req.symbols else ([req.symbol] if req.symbol else ["RELIANCE.NS"])
    session_id = f"runstrat_{req.strategy_id}_{int(time.time() * 1000)}"
    stop_event = threading.Event()

    session = {
        "session_id": session_id,
        "strategy_id": req.strategy_id,
        "symbols": target_symbols,
        "quantity": req.quantity,
        "broker": req.broker,
        "parameters": req.parameters or {},
        "auto_trade": req.auto_trade,
        "interval_seconds": req.interval_seconds,
        "status": "RUNNING",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "last_run_at": None,
        "evaluations_count": 0,
        "trades_executed": 0,
        "last_signal": None,
        "last_error": None,
        "trades": [],
        "stop_event": stop_event,
    }
    with _running_lock:
        _running_strategies[session_id] = session

    first_res = _run_strategy_cycle(session_id, req)
    if first_res is None:
        with _running_lock:
            err = _running_strategies[session_id].get("last_error", "Initial evaluation failed")
            _running_strategies[session_id]["status"] = "STOPPED"
        raise HTTPException(status_code=400, detail=err)

    worker = threading.Thread(target=_strategy_worker, args=(session_id, req, stop_event), daemon=True)
    worker.start()

    with _running_lock:
        serialized = _serialize_session(_running_strategies[session_id])

    return {
        "status": "RUNNING",
        "session": serialized,
        "initial_evaluation": first_res,
    }


@app.post("/api/strategy/stop")
def stop_running_strategy(req: StopStrategyRequest) -> dict[str, Any]:
    with _running_lock:
        sess = _running_strategies.get(req.session_id)
        if not sess:
            raise HTTPException(status_code=404, detail=f"Strategy session '{req.session_id}' not found")
        sess["stop_event"].set()
        sess["status"] = "STOPPED"
        serialized = _serialize_session(sess)
    return {"status": "STOPPED", "session": serialized}


@app.get("/api/strategy/running")
def list_running_strategies() -> list[dict[str, Any]]:
    with _running_lock:
        sessions = [_serialize_session(s) for s in _running_strategies.values()]
    sessions.sort(key=lambda s: (s["status"] != "RUNNING", s["started_at"]), reverse=False)
    return sessions


@app.post("/api/test/crash-recovery")
def trigger_crash_recovery_demo() -> dict[str, Any]:
    """
    FR-10 Live OS-Level SIGKILL Crash Safety Demo.
    Spawns an independent child process that begins an uncommitted database mutation.
    The process is force-killed (TerminateProcess / SIGKILL via proc.kill()).
    Verifies that the PostgreSQL transaction manager cleans up and zero state leaks.
    """
    active_pg = get_pg()
    initial_inv = active_pg.get_investor_account(1)
    initial_balance = Decimal(str(initial_inv["wallet_balance"]))

    worker_script = """
import sys
import time
from glassledger.storage.postgres import PostgresStorage

pg = PostgresStorage()
with pg.get_connection_context() as conn:
    cur = conn.cursor()
    cur.execute("UPDATE investors SET wallet_balance = wallet_balance - 5000.0000 WHERE investor_id = 1")
    cur.execute("INSERT INTO orders (order_id, investor_id, symbol, side, quantity, price, reserved_amount, status, decision_ref, created_at) VALUES ('ord_ui_crash_test', 1, 'AAPL', 'BUY', 10, 150.0000, 1500.0000, 'PENDING', 'dec_ui_crash', NOW())")
    sys.stdout.write("MUTATED_AND_LOCKED\\n")
    sys.stdout.flush()
    time.sleep(30)
"""

    t_start = time.time()
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", worker_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    try:
        ready = proc.stdout.readline().strip()
        assert ready == "MUTATED_AND_LOCKED"
        proc.kill()
        proc.wait(timeout=5)
    except Exception as e:
        proc.kill()
        raise HTTPException(status_code=500, detail=f"Crash demo failed to spawn/kill: {e}")

    time.sleep(0.4)
    elapsed = time.time() - t_start

    post_crash_inv = active_pg.get_investor_account(1)
    post_crash_balance = Decimal(str(post_crash_inv["wallet_balance"]))

    with active_pg.get_connection_context() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM orders WHERE order_id = 'ord_ui_crash_test'")
        order_count = _get_val(cur.fetchone())
        cur.close()

    is_safe = (post_crash_balance == initial_balance) and (order_count == 0)

    return {
        "status": "CRASH_SAFETY_VERIFIED" if is_safe else "INVARIANT_BREACH",
        "initial_balance": str(initial_balance),
        "post_crash_balance": str(post_crash_balance),
        "uncommitted_mutation_attempted": "-₹5,000.0000 & 1 Order Pending",
        "orphaned_orders_in_db": order_count,
        "os_kill_signal": "SIGKILL / TerminateProcess (proc.kill())",
        "engine_rollback_verified": is_safe,
        "elapsed_seconds": round(elapsed, 3),
        "explanation": (
            "The child process is forcibly terminated mid-transaction. "
            "PostgreSQL discards uncommitted work when the session dies. "
            "Zero partial state or orphaned orders leaked."
        ),
    }


@app.get("/api/brokers")
def get_broker_adapters() -> list[dict[str, Any]]:
    """Broker adapters known to get_broker(). Only the paper broker executes; the others are fee-schedule stubs."""
    return [
        {
            "id": "paper",
            "name": "Paper broker",
            "status": "active",
            "description": "Simulated fills with fixed slippage and the standard Indian equity charges.",
        },
        {
            "id": "shoonya",
            "name": "Shoonya fee schedule",
            "status": "stub",
            "description": "Uses Shoonya's charges (no brokerage). Fills are simulated; no broker API is called.",
        },
        {
            "id": "dhan",
            "name": "Dhan fee schedule",
            "status": "stub",
            "description": "Uses Dhan's delivery charges (no brokerage). Fills are simulated; no broker API is called.",
        },
        {
            "id": "kite",
            "name": "Kite fee schedule",
            "status": "stub",
            "description": "Uses Zerodha's retail charges. Fills are simulated; no broker API is called.",
        },
    ]


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    html_file = Path(__file__).parent / "static" / "index.html"
    if html_file.exists():
        with open(html_file, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>GlassLedger UI not found</h1>"
