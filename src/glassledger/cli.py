import sys
from pathlib import Path
from typing import Optional

# Ensure UTF-8 output on Windows consoles
if sys.platform == "win32":
    try:
        if sys.stdout and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        if sys.stderr and hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from glassledger.config import settings
from glassledger.diagnostics.differ import Differ
from glassledger.diagnostics.tracer import Tracer
from glassledger.diagnostics.reconciler import CrossStoreReconciler
from glassledger.domain.models import StrategyConfig, StrategyType
from glassledger.engine.broker import get_broker
from glassledger.engine.runner import Runner
from glassledger.engine.sequencer import Sequencer
from glassledger.storage.mongo import MongoStorage
from glassledger.storage.postgres import PostgresStorage

app = typer.Typer(
    name="glassledger",
    help="GlassLedger: Hybrid-Persistence Paper Trading & Double-Entry Settlement Engine",
    no_args_is_help=True,
)
db_app = typer.Typer(help="Database schema migrations and initialization")
dataset_app = typer.Typer(help="Dataset management and tick ingestion")
app.add_typer(db_app, name="db")
app.add_typer(dataset_app, name="dataset")


def inr(value) -> str:
    """₹ with Indian digit grouping, two decimals and a leading minus sign."""
    from decimal import Decimal

    d = Decimal(str(value)).quantize(Decimal("0.01"))
    body = f"{abs(d):,.2f}"
    whole, frac = body.split(".")
    digits = whole.replace(",", "")
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return ("−₹" if d < 0 else "₹") + f"{whole}.{frac}"


@app.command("portfolio")
def portfolio(
    investor_id: int = typer.Option(1, "--investor", help="Investor ID (1 is the manual paper account)"),
    run: Optional[str] = typer.Option(None, "--run", help="Show the account of this backtest run instead"),
) -> None:
    """Shows cash, holdings, realized and unrealized P&L, and whether debits equal credits."""
    from decimal import Decimal

    pg = PostgresStorage()
    label = f"investor {investor_id}"
    if run:
        doc = MongoStorage().get_backtest_run(run)
        if not doc:
            console.print(f"[bold red]No backtest run '{run}'.[/bold red]")
            raise typer.Exit(1)
        investor_id, label = doc["investor_id"], f"run {run} (investor {doc['investor_id']})"
    inv = pg.get_investor_account(investor_id)
    if not inv:
        console.print(f"[bold red]Investor {investor_id} not found.[/bold red]")
        raise typer.Exit(1)
    holdings = pg.get_holdings(investor_id)
    pnl = pg.get_pnl_summary(investor_id)
    journal = pg.get_journal_summary(investor_id)
    holdings_value = sum((Decimal(str(h["current_valuation"] or 0)) for h in holdings), Decimal("0"))
    cash = Decimal(str(inv["wallet_balance"]))

    table = Table(title=f"Portfolio of {label}")
    table.add_column("")
    table.add_column("", justify="right")
    table.add_row("Cash", inr(cash))
    table.add_row("Reserved cash", inr(inv["reserved_cash"]))
    table.add_row("Holdings at last price", inr(holdings_value))
    table.add_row("Net assets", inr(cash + holdings_value))
    table.add_row("Realized P&L (before charges)", inr(pnl["realized_pnl"]))
    table.add_row("Unrealized P&L", inr(pnl["unrealized_pnl"]))
    table.add_row("Total debits", inr(journal["total_debit"]))
    table.add_row("Total credits", inr(journal["total_credit"]))
    console.print(table)

    if holdings:
        h_table = Table(title="Holdings")
        for col in ("Symbol", "Shares", "Avg. cost", "Last price", "Unrealized P&L"):
            h_table.add_column(col, justify="left" if col == "Symbol" else "right")
        for h in holdings:
            if int(h["quantity"]) == 0:
                continue
            h_table.add_row(h["symbol"], f"{int(h['quantity']):,}", inr(h["avg_buy_price"]),
                            inr(h["current_price"]), inr(h["unrealized_pnl"] or 0))
        console.print(h_table)

    if journal["total_debit"] == journal["total_credit"]:
        console.print("[green]Debits equal credits.[/green]")
    else:
        console.print("[bold red]Debits and credits differ.[/bold red]")
        raise typer.Exit(1)
stocks_app = typer.Typer(help="Reference data for traded symbols")
app.add_typer(stocks_app, name="stocks")


@stocks_app.command("add")
def stocks_add(
    symbol: str = typer.Argument(..., help="Trading symbol, e.g. RELIANCE"),
    company: str = typer.Option(..., "--company", help="Company name"),
    exchange: str = typer.Option("NSE", "--exchange", help="NSE or BSE"),
    sector: str = typer.Option("Equities", "--sector"),
    price: str = typer.Option(..., "--price", help="Initial current_price as a decimal string"),
) -> None:
    """Registers a stock for imported market data. Insert-only: existing rows are never modified."""
    from decimal import Decimal

    pg = PostgresStorage()
    inserted = pg.register_stock(symbol.upper(), company, exchange.upper(), sector, Decimal(price))
    if inserted:
        console.print(f"Added {symbol.upper()} ({company}, {exchange.upper()}).")
    else:
        console.print(f"[yellow]{symbol.upper()} already exists in stocks; left unchanged.[/yellow]")

console = Console(legacy_windows=False)



@db_app.command("reset")
def db_reset(
    yes: bool = typer.Option(False, "--yes", help="Confirm: delete all ledger data, decision logs and backtest run records"),
) -> None:
    """Resets the development ledger to a clean seed. Market-data datasets and strategies (built-in and custom) are kept."""
    if not yes:
        console.print(
            "[bold red]Refusing to reset without confirmation.[/bold red] This deletes every investor, order, "
            "fill and journal line, and the decision log. Run again with --yes."
        )
        raise typer.Exit(2)
    pg = PostgresStorage()
    pg.run_migrations()
    pg.reset_ledger()
    mongo = MongoStorage()
    removed = mongo.db.strategy_execution_log.delete_many({}).deleted_count
    runs_removed = mongo.db.backtest_runs.delete_many({}).deleted_count
    inv = pg.get_investor_account(1)
    console.print(
        Panel(
            f"Ledger reset. Investor 1 starts with {inr(inv['wallet_balance'])} (journaled as opening capital).\n"
            f"Removed {removed:,} decision records and {runs_removed:,} backtest run records. "
            f"Market-data datasets, built-in and custom strategies were kept.",
            title="Reset",
            border_style="green",
        )
    )


@db_app.command("migrate")
def db_migrate() -> None:
    """Applies PostgreSQL migrations, seeds reference data and sets up MongoDB collections."""
    console.print("[cyan]Applying GlassLedger database migrations...[/cyan]")
    
    # 1. PostgreSQL migrations
    pg = PostgresStorage()
    try:
        pg_migration_path = Path("migrations/postgres")
        if not pg_migration_path.exists():
            console.print(f"[red]Error:[/red] Missing {pg_migration_path}")
            raise typer.Exit(1)

        applied = pg.run_migrations(str(pg_migration_path))
        pg.seed_reference_data()
        mode_str = " [bold yellow](NON-AUTHORITATIVE SQLite fallback: float storage, no row locks)[/bold yellow]" if pg.is_sqlite_fallback else ""
        console.print(f"[green]PostgreSQL{mode_str}:[/green] migrations applied: {', '.join(applied) or 'none pending'}; reference data seeded.")
    except Exception as e:
        console.print(f"[bold red]PostgreSQL Migration Failed:[/bold red] {e}")
        console.print("[yellow]Ensure PostgreSQL is running on port 5432 (or via Docker Compose: `docker compose up -d postgres`)[/yellow]")
        raise typer.Exit(1)

    # 2. MongoDB migrations
    mongo = MongoStorage()
    try:
        mongo.run_migrations()
        mode_str = " [bold yellow](NON-AUTHORITATIVE SQLite fallback)[/bold yellow]" if mongo.is_sqlite_fallback else ""
        console.print(f"[green]MongoDB{mode_str}:[/green] collections and validators set up.")

        # If baseline_ticks dataset is empty, auto-seed default baseline ticks & strategies for immediate out-of-the-box readiness
        if len(mongo.get_ticks("baseline_ticks")) == 0:
            synth_path = Path("data/synthetic_ticks.csv")
            if synth_path.exists():
                ticks = Sequencer.load_csv(str(synth_path))
                inserted_count = mongo.save_ticks(ticks, dataset_name="baseline_ticks")
                mongo.save_strategy(
                    StrategyConfig(
                        strategy_id="rsi_v1",
                        investor_id=1,
                        strategy_type=StrategyType.RSI_THRESHOLD,
                        parameters={"period": 14, "oversold": "30.0000", "overbought": "70.0000"},
                    )
                )
                mongo.save_strategy(
                    StrategyConfig(
                        strategy_id="ma_v1",
                        investor_id=1,
                        strategy_type=StrategyType.MA_CROSSOVER,
                        parameters={"fast_period": 10, "slow_period": 30},
                    )
                )
                console.print(f"Seeded {inserted_count} baseline ticks and the default strategies rsi_v1 and ma_v1.")
    except Exception as e:
        console.print(f"[bold red]MongoDB Migration Failed:[/bold red] {e}")
        console.print("[yellow]Ensure MongoDB is running on port 27017 (or via Docker Compose: `docker compose up -d mongo`)[/yellow]")
        raise typer.Exit(1)

    pg_desc = "PostgreSQL" + (" (NON-AUTHORITATIVE SQLite fallback: float storage, no row locks)" if pg.is_sqlite_fallback else " (Port 5432)")
    mongo_desc = "MongoDB" + (" (SQLite fallback: data/glassledger_telemetry.db)" if mongo.is_sqlite_fallback else " (Port 27017)")

    console.print(
        Panel(
            "[bold green]Databases are ready.[/bold green]\n"
            f"Ledger: [cyan]{pg_desc}[/cyan]\n"
            f"Decisions and market data: [cyan]{mongo_desc}[/cyan]",
            border_style="green",
        )
    )


@dataset_app.command("import")
def dataset_import(
    csv_path: str = typer.Argument(..., help="Path to synthetic or historical ticks CSV"),
    name: str = typer.Option("baseline_ticks", "--name", "-n", help="Dataset name in price_history"),
) -> None:
    """Imports ticks from a CSV file into MongoDB (already stored ticks are skipped)."""
    console.print(f"[cyan]Importing ticks from {csv_path} as dataset '{name}'...[/cyan]")
    try:
        ticks = Sequencer.load_csv(csv_path)
        mongo = MongoStorage()
        inserted_count = mongo.save_ticks(ticks, dataset_name=name)
        
        # Seed default strategies for convenience
        mongo.save_strategy(
            StrategyConfig(
                strategy_id="rsi_v1",
                investor_id=1,
                strategy_type=StrategyType.RSI_THRESHOLD,
                parameters={"period": 14, "oversold": "30.0000", "overbought": "70.0000"},
            )
        )
        mongo.save_strategy(
            StrategyConfig(
                strategy_id="ma_v1",
                investor_id=1,
                strategy_type=StrategyType.MA_CROSSOVER,
                parameters={"fast_period": 10, "slow_period": 30},
            )
        )

        console.print(
            Panel(
                f"[bold green]Imported {inserted_count} ticks.[/bold green]\n"
                f"Dataset Identifier: [cyan]{name}[/cyan]\n"
                f"Symbols: [cyan]{sorted(list({t.symbol for t in ticks}))}[/cyan]\n"
                f"Default strategies registered: [magenta]rsi_v1[/magenta], [magenta]ma_v1[/magenta]",
                border_style="green",
            )
        )
    except Exception as e:
        console.print(f"[bold red]Dataset Import Failed:[/bold red] {e}")
        raise typer.Exit(1)


def _parse_params(items: list[str]) -> dict:
    """--param KEY=VALUE pairs; whole numbers become ints, everything else stays text (exact decimals)."""
    out = {}
    for item in items or []:
        if "=" not in item:
            console.print(f"[bold red]Bad --param '{item}':[/bold red] use KEY=VALUE, e.g. --param period=21")
            raise typer.Exit(2)
        key, value = item.split("=", 1)
        value = value.strip()
        out[key.strip()] = int(value) if value.lstrip("-").isdigit() else value
    return out


def _pct(value, signed: bool = True) -> str:
    from decimal import Decimal

    if value is None:
        return "n/a"
    d = Decimal(str(value)).quantize(Decimal("0.01"))
    return f"{'+' if signed and d > 0 else ''}{d}%"


@app.command("run")
def run(
    dataset: str = typer.Option("baseline_ticks", "--dataset", "-d", help="Dataset name in MongoDB"),
    strategy: str = typer.Option("rsi_v1", "--strategy", "-s", help="Strategy id: rsi_v1, ma_v1 or a registered custom strategy"),
    run_id: str = typer.Option(..., "--run-id", "-r", help="New, unique run id (e.g. rsi_p21)"),
    param: list[str] = typer.Option(None, "--param", "-p", help="Strategy parameter override KEY=VALUE (repeatable)"),
    capital: str = typer.Option("100000", "--capital", help="Starting capital of the run's own account (₹)"),
    qty: int = typer.Option(10, "--qty", help="Shares per trade"),
    from_date: Optional[str] = typer.Option(None, "--from", help="First trading date (IST) to backtest, YYYY-MM-DD"),
    to_date: Optional[str] = typer.Option(None, "--to", help="Last trading date (IST) to backtest, YYYY-MM-DD"),
    skip_short_covers: bool = typer.Option(False, "--skip-short-covers",
                                           help="Long-only ledger: skip the BUY that covers a short the ledger could not open"),
    drop_seq: Optional[int] = typer.Option(None, "--drop-seq", help="Skip this sequence number (for comparing runs)"),
    broker: str = typer.Option("paper", "--broker", "-b", help="Broker adapter: 'paper' (default) or a fee-schedule stub"),
) -> None:
    """Backtests a strategy on a stored dataset, on its own account, and prints the results."""
    from decimal import Decimal

    from glassledger.analytics.backtest import run_metrics

    parameters = _parse_params(param)
    console.print(
        Panel(
            f"Run [cyan]{run_id}[/cyan]: [magenta]{strategy}[/magenta] on [green]{dataset}[/green], "
            f"capital {inr(capital)}, {qty} shares per trade"
            + (f", period {from_date or 'start'} to {to_date or 'end'}" if (from_date or to_date) else "")
            + (", skipping short covers" if skip_short_covers else "")
            + (f", parameters {parameters}" if parameters else "")
            + (f", skipping sequence {drop_seq}" if drop_seq else ""),
            title="Backtest",
            border_style="blue",
        )
    )
    try:
        runner = Runner(broker=get_broker(broker))
        summary = runner.run_strategy(
            dataset_name=dataset, strategy_id=strategy, run_id=run_id, drop_seq=drop_seq,
            parameters=parameters, initial_capital=Decimal(capital), quantity=qty,
            start_date=from_date, end_date=to_date, skip_short_covers=skip_short_covers,
        )
        m = run_metrics(runner.pg, runner.mongo, run_id)
    except Exception as e:
        console.print(f"[bold red]Run failed:[/bold red] {e}")
        raise typer.Exit(1)

    table = Table(title=f"Run summary: {run_id}")
    table.add_column("")
    table.add_column("", justify="right")
    table.add_row("Ticks evaluated", f"{summary['ticks_evaluated']:,}")
    table.add_row("Decisions logged (MongoDB)", f"{summary['decisions_logged']:,}")
    table.add_row("Orders placed", f"{summary['orders_placed']:,}")
    table.add_row("Fills settled", f"{summary['fills_settled']:,}")
    table.add_row("Orders rejected", f"{summary.get('orders_rejected', 0):,}")
    table.add_row("Starting capital", inr(m["initial_capital"]))
    table.add_row("Final equity", inr(m["final_equity"]))
    table.add_row("Total return", _pct(m["total_return_pct"]))
    table.add_row("Buy and hold", _pct(m["buy_and_hold_return_pct"]))
    table.add_row("Max drawdown", _pct(m["max_drawdown_pct"]))
    table.add_row("Win rate", _pct(m["win_rate_pct"], signed=False))
    table.add_row("Cash balance", inr(summary["wallet_balance"]))
    table.add_row("Total debits", inr(summary["total_debit"]))
    table.add_row("Total credits", inr(summary["total_credit"]))
    console.print(table)
    console.print(f"Run finished. Details: glassledger report {run_id}")


@app.command("runs")
def runs() -> None:
    """Lists backtest runs with their headline results, newest first."""
    from glassledger.analytics.backtest import run_metrics

    mongo = MongoStorage()
    docs = mongo.list_backtest_runs()
    if not docs:
        console.print("No backtest runs yet. Start one with: glassledger run --run-id <id> ...")
        return
    pg = PostgresStorage()
    table = Table(title="Backtest runs")
    for col in ("Run", "Strategy", "Parameters", "Dataset", "Status", "Return", "Buy & hold", "Max DD", "Sharpe", "Fills", "Win rate"):
        table.add_column(col, justify="left" if col in ("Run", "Strategy", "Parameters", "Dataset", "Status") else "right")
    for d in docs:
        try:
            m = run_metrics(pg, mongo, d["run_id"])
        except Exception:
            m = {}
        params = ", ".join(f"{k}={v}" for k, v in (d.get("parameters") or {}).items())
        table.add_row(d["run_id"], d["strategy_id"], params, d["dataset_name"], d["status"].lower(),
                      _pct(m.get("total_return_pct")), _pct(m.get("buy_and_hold_return_pct")),
                      _pct(m.get("max_drawdown_pct")), str(m.get("sharpe_ratio") if m.get("sharpe_ratio") is not None else "n/a"),
                      f"{m.get('fills', 0):,}", _pct(m.get("win_rate_pct"), signed=False))
    console.print(table)


@app.command("report")
def report(
    run_id: str = typer.Argument(..., help="Backtest run id"),
    trades: int = typer.Option(25, "--trades", help="How many orders to list (0 = all)"),
) -> None:
    """Shows one run in detail: configuration, results and its orders (with trace ids)."""
    from glassledger.analytics.backtest import RunNotFound, run_metrics, run_trades

    mongo, pg = MongoStorage(), PostgresStorage()
    try:
        m = run_metrics(pg, mongo, run_id)
        rows = run_trades(pg, mongo, run_id)
    except RunNotFound as e:
        console.print(f"[bold red]{e}[/bold red]")
        raise typer.Exit(1)
    doc = mongo.get_backtest_run(run_id)

    head = Table(title=f"Backtest {run_id}")
    head.add_column("")
    head.add_column("", justify="right")
    head.add_row("Strategy", f"{m['strategy_id']} ({m['strategy_type']})")
    head.add_row("Parameters", ", ".join(f"{k}={v}" for k, v in m["parameters"].items()) or "none")
    head.add_row("Dataset", f"{m['dataset_name']} ({m['symbol']}, {m['bars']:,} bars)")
    head.add_row("Test period", f"{(m['period_start'] or '')[:16]} to {(m['period_end'] or '')[:16]} (UTC)")
    if doc.get("start_date") or doc.get("end_date"):
        head.add_row("Requested period", f"{doc.get('start_date') or 'start'} to {doc.get('end_date') or 'end'} (IST trading dates)")
    head.add_row("Status", doc["status"].lower() + (f": {doc['status_reason']}" if doc.get("status_reason") else ""))
    head.add_row("Starting capital / shares per trade", f"{inr(m['initial_capital'])} / {doc['quantity_per_trade']}")
    head.add_row("Final equity", inr(m["final_equity"]))
    head.add_row("Total return", _pct(m["total_return_pct"]))
    head.add_row("Buy and hold", _pct(m["buy_and_hold_return_pct"]))
    head.add_row("Max drawdown", _pct(m["max_drawdown_pct"]))
    head.add_row("Sharpe (daily, annualized)", str(m["sharpe_ratio"]) if m["sharpe_ratio"] is not None else "n/a")
    head.add_row("Fills (buys / sells) / rejected", f"{m['fills']} ({m['buys']} / {m['sells']}) / {m['orders_rejected']}")
    head.add_row("Win rate", _pct(m["win_rate_pct"], signed=False))
    head.add_row("Realized P&L (before charges)", inr(m["realized_pnl"]))
    head.add_row("Charges", inr(m["charges"]))
    head.add_row("Unrealized P&L", inr(m["unrealized_pnl"]))
    head.add_row("Time in the market", _pct(m["exposure_pct"], signed=False))
    console.print(head)

    shown = rows if trades == 0 else rows[:trades]
    table = Table(title=f"Trades ({len(shown)} of {len(rows)} orders)")
    for col in ("Seq", "Bar time (UTC)", "Side", "Status", "Qty", "Price", "Charges", "Realized", "Trace id / reason"):
        table.add_column(col, justify="right" if col in ("Seq", "Qty", "Price", "Charges", "Realized") else "left")
    for t in shown:
        filled = t["status"] == "FILLED"
        table.add_row(
            str(t["seq"]), (t["bar_time"] or "")[:16].replace("T", " "), t["side"].capitalize(),
            "Filled" if filled else "Rejected", str(t["quantity"]),
            inr(t["fill_price"]) if filled else inr(t["signal_price"]),
            inr(t["charges"]) if filled else "",
            inr(t["realized_pnl"]) if t["realized_pnl"] is not None else "",
            t["trace_entry_id"] if filled else (t["reason"] or ""),
        )
    console.print(table)
    console.print(f"Trace any trade: glassledger trace <trace id>. Re-check the run: glassledger replay {run_id}")


@app.command("replay")
def replay(
    run_id: str = typer.Argument(..., help="Run ID to replay"),
) -> None:
    """Re-evaluates a recorded run decision by decision and compares the results with the log."""
    from glassledger.diagnostics.replay import verify_replay

    console.print(f"Replaying run '{run_id}'...")
    result = verify_replay(MongoStorage(), run_id)
    if "error" in result:
        console.print(f"[bold red]Replay failed:[/bold red] {result['error']}")
        raise typer.Exit(1)

    table = Table(title=f"Replay of {run_id}")
    table.add_column("")
    table.add_column("", justify="right")
    table.add_row("Strategy", f"{result['strategy_id']} ({result['strategy_type']})")
    table.add_row("Decisions re-evaluated", f"{result['decisions_checked']:,}")
    table.add_row("Mismatches", f"{len(result['mismatches']):,}")
    console.print(table)

    if result["ok"]:
        console.print(
            f"[bold green]All {result['decisions_checked']:,} decisions match:[/bold green] "
            "the same ticks and parameters produce the same signals and indicator values."
        )
        return
    for m in result["mismatches"][:10]:
        console.print(
            f"[bold red]Mismatch at sequence {m['seq']}[/bold red] in {m['field']}: "
            f"recorded {m['recorded']}, replayed {m['replayed']}"
        )
    if len(result["mismatches"]) > 10:
        console.print(f"... and {len(result['mismatches']) - 10} more.")
    raise typer.Exit(1)


@app.command("diff")
def diff(
    run_1: str = typer.Argument(..., help="Baseline Run ID (e.g. run_001)"),
    run_2: str = typer.Argument(..., help="Comparison Run ID (e.g. run_002)"),
) -> None:
    """Compares two runs and reports the first sequence number where they differ."""
    console.print(f"[cyan]Diffing runs '{run_1}' vs '{run_2}'...[/cyan]")
    differ = Differ()
    result = differ.compare_runs(run_1, run_2)
    differ.render_diff(result, console=console)


@app.command("trace")
def trace(
    journal_entry_id: str = typer.Argument(..., help="Journal entry ID, Fill ID, or Order ID to trace"),
) -> None:
    """Follows a journal entry back through its fill, order and decision to the market tick."""
    console.print(f"[cyan]Tracing trade provenance for '{journal_entry_id}'...[/cyan]")
    tracer = Tracer()
    result = tracer.trace(journal_entry_id)
    tracer.render_tree(result, console=console)


@app.command("reconcile")
def reconcile(
    run_id: Optional[str] = typer.Option(None, "--run-id", "-r", help="Optional run identifier filter (e.g. run_001)"),
) -> None:
    """Checks that every order and fill in PostgreSQL links to a decision logged in MongoDB."""
    filter_str = f" for run '{run_id}'" if run_id else ""
    console.print(f"[cyan]Auditing cross-store consistency{filter_str}...[/cyan]")
    reconciler = CrossStoreReconciler()
    report = reconciler.reconcile(run_id=run_id)
    reconciler.render_reconciliation(report, console=console)


@app.command("ui")
def ui(
    host: str = typer.Option("127.0.0.1", "--host", "-h", help="Host address to bind to"),
    port: int = typer.Option(8000, "--port", "-p", help="Port number"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open default web browser automatically"),
) -> None:
    """Starts the web console."""
    import uvicorn
    import webbrowser

    url = f"http://{host}:{port}"
    console.print(
        Panel(
            f"[bold green]Starting the GlassLedger web console[/bold green]\n\n"
            f"Console:  [cyan]{url}[/cyan]\n"
            f"API docs: [cyan]{url}/docs[/cyan]",
            title="Web console",
            border_style="green",
        )
    )
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    uvicorn.run("glassledger.web.server:app", host=host, port=port, log_level="warning", reload=True)


if __name__ == "__main__":
    app()

