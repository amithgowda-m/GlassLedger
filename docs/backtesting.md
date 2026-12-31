# Backtesting

GlassLedger backtests a strategy over a stored tick dataset. Every result can be traced to the bar and decision that produced it.

## What a run does
For each bar of the dataset, in order:
1. **The strategy** (a pure function) returns BUY, SELL or HOLD plus its indicator values.
2. **The decision** is written to MongoDB `strategy_execution_log` first.
3. **For BUY or SELL**, an order is placed and settled in one PostgreSQL transaction:
   - cash or shares are reserved, then the paper broker fills it;
   - journal lines are posted;
   - if cash or shares are short, the order is recorded as **REJECTED** with the reason.

## Separate accounts per run
**Each run trades on its own account**: a new investor with its own starting capital. Runs never affect each other or the manual paper account (investor 1).

## Where things are stored
- **Run record**, in MongoDB `backtest_runs`: strategy, exact parameters, code fingerprint, dataset, capital, shares per trade, status, timing.
- **Decisions**, in MongoDB `strategy_execution_log`: one per bar (`dec_<run>_<bar>`).
- **Money**, in PostgreSQL `orders`, `fills`, `journal_entries`, `holdings` and `investors`, under the run's `investor_id`.

**No PostgreSQL tables were added or changed for backtesting**; a test asserts this. Results are derived from the existing ledger and the decision log rather than stored.

## Running
**Web console:** open the **Backtests** tab, choose a strategy and dataset, edit the parameters (JSON), and start. Then select a run to see:
- its metrics;
- a price chart with buy/sell markers, an equity curve and drawdown;
- every order, with a **Trace** link;
- a **Replay check**, a **Consistency check** and **Compare** with another run.

**Period:** the **From** and **To** fields (pre-filled with what the dataset covers) limit the run to bars whose IST trading date lies in that range, both ends included. Leave either empty for an open-ended period. Buy and hold and every other number cover the chosen period only. A period with no bars is refused with the dataset's actual coverage.

A direct link opens a run: `http://127.0.0.1:8000/?tab=backtests&run=<run_id>`.

**CLI:**
```powershell
glassledger run --dataset reliance_2025_15m --strategy rsi_v1 --run-id rsi_p21 --param period=21 --capital 100000 --qty 10
glassledger run --dataset reliance_2025_15m --strategy rsi_v1 --run-id rsi_q2 --from 2025-04-01 --to 2025-06-30
glassledger runs                         # all runs with return, buy and hold, drawdown, Sharpe, win rate
glassledger report rsi_p21               # one run: configuration, results, every order with its trace id
glassledger trace <trace id>             # one trade back to its decision and bar
glassledger replay rsi_p21               # re-run every decision with the stored parameters and compare
glassledger reconcile --run-id rsi_p21   # every order and fill links to a logged decision
glassledger portfolio --run rsi_p21      # the run's account
```

## Writing your own strategy
**Strategies tab:** write a class, then **Check code**, then **Register strategy**. It then appears in the Backtests strategy list. A strategy subclasses `BaseStrategy`:

```python
from decimal import Decimal
from glassledger.domain.models import Signal
from glassledger.domain.strategies.base import BaseStrategy


class MyStrategy(BaseStrategy):
    def evaluate(self, state, event, params):
        # event: the bar (event.price is a Decimal, event.timestamp, event.symbol)
        # state: whatever you returned last time; params: the run's parameters
        new_state = dict(state)
        signal = Signal.HOLD          # BUY, SELL or HOLD (None also means HOLD)
        indicators = {}               # shown in the decision log, the trace and the order table
        return new_state, signal, indicators
```

Rules for strategy code (also shown on the Strategies tab under **Rules for strategy code**):
1. One class that inherits `BaseStrategy` and defines `evaluate(self, state, event, params)`. If the class name field doesn't match and the code has exactly one strategy class, that class is used.
2. `evaluate` returns three values: `new_state` (a dict), the signal (`Signal.BUY`, `SELL`, `HOLD`, or `None` for hold) and a dict of indicator values.
3. On the first bar `state` is `{}`: use `state.get("prices", [])`.
4. Parameters come from the default parameters (JSON); read them with `params.get("lookback", 20)` and convert with `int(...)` or `Decimal(str(...))`.
5. `event.price` is a `Decimal`: write `Decimal("0.98")`, never `0.98`.
6. Imports: `decimal`, `math`, `typing`, `__future__` and the two GlassLedger contracts above. Helper functions and constants above the class are fine.
7. No file, network, OS or clock access and no random numbers (the bar's own time, `event.timestamp`, is fine). Keep memory in `new_state`, not in class variables.

How the check works: the code is test-run on 50 synthetic 15-minute bars with your default parameters, twice from an empty state, and both runs must match. Errors show the line number and a hint (Decimal vs float, a missing parameter or state key, a wrong return value).

**Paste repair:** code that doesn't compile is repaired for curly quotes, non-breaking or zero-width spaces, typographic minus signs, tabs, Markdown code fences and shared indentation. Each correction is listed, the editor shows the corrected code, and that corrected code is what's registered and run. Code that already compiles is never changed.

The code's SHA-256 fingerprint is stored with every run, and **Replay check** reports if the code changed after the run.

**Safety:** registered code runs inside the application process. The checks block obvious misuse, but this is **not** a sandbox for untrusted code. Use it for your own strategies on your own machine.

## OHLC bars and candle-style strategies
Datasets converted with `scripts/convert_candles.py` now carry **open, high and low** next to the close, plus the bar start (`*_ohlc` datasets; older datasets are close only, and the dataset list says which). A bar then offers candle-style names, so strategies written for OHLC candles run as written:
- `bar.open`, `bar.high`, `bar.low`, `bar.close` (= `bar.price`), `bar.volume`;
- `bar.datetime`: the bar **start** in IST, the usual candle label (09:15 for the first 15-minute bar). The bar is still evaluated only once it is finished (`bar.timestamp` is the bar end in UTC);
- a class whose `__init__(self, params=None)` takes an argument receives the parameters (defaults merged with the run's overrides);
- `evaluate(self, *args, **kwargs)` works: it is called as `evaluate(state, bar, params)`.

A strategy that reads `bar.high` on a close-only dataset stops with a message saying the dataset has no open/high/low.

**Strategies that also go short.** The ledger is long-only: a SELL with no shares is rejected. The strategy then believes it is short, and its later BUY to cover would **open a long instead**, which corrupts the results. Tick **Skip the BUY that covers a short** on the Backtests form (CLI `--skip-short-covers`): that BUY is then recorded as rejected with `SHORT_COVER_SKIPPED`, so the run shows the strategy's long side only. Without it, results of such strategies are not meaningful.

## Reading a run (web console)
Opening a run shows, top to bottom:
- **The run in plain words**: a verdict (made or lost money, beat buy and hold or not), a few sentences on trades, charges, the worst fall and refused signals, and a glossary of the terms. Generated from the recorded data by fixed rules (`analytics/explain.py`), not by a language model.
- **The chart**: candles (or the close line for close-only datasets) with volume and buy/sell arrows, account value and drawdown below, all on one time axis. Scroll to zoom, drag to pan; 1D/1W/1M/3M/All set the range. Times are IST, and a candle is labelled with its bar's start time. Every bar is drawn (no thinning). Charts use TradingView Lightweight Charts 4.2.3 (Apache 2.0), bundled in `web/static/vendor` with its license, so no internet is needed.
- **Bar inspector**: hover any bar for its prices, the decision, shares, cash and account value at that moment. Click a bar for the full explanation: why the strategy acted (from its recorded indicator values), what happened, and the money (shares × price, each charge, cash and shares before and after), with a link to trace the fill in the ledger.
- **Replay the run**: reveals the run bar by bar as if the market were live, at 1× to 100× (1× = 4 bars a second), with a play-by-play list of trades. Space plays and pauses; the arrow keys step one bar; the slider jumps anywhere.
- **Every trade in plain words**: each buy paired with the sell that closed it (first in, first out), with the reason in and out, holding time, and net after charges. "Show on chart" zooms to it.

Link to a run, or to one bar of it: `/?run=<run_id>` or `/?run=<run_id>&bar=<n>`.

API: `GET /api/runs/{id}/chart` (every bar as columns: times in epoch seconds UTC, OHLC, volume, equity, drawdown, position, cash, signal; plus the orders), `GET /api/runs/{id}/bars/{n}` (one bar explained, with its charge breakdown from the journal lines), `GET /api/runs/{id}/explain` (summary, verdict, round trips, glossary).

## How the numbers are computed
- **Equity** at each bar = the run's cash + shares held × that bar's close. Its first point is the starting capital. The last point equals the account's cash plus shares at the last close (tested).
- **Total return** = final equity ÷ starting capital − 1. **Buy and hold** = last close ÷ first close − 1, for the same symbol and period.
- **Max drawdown**: the largest fall of equity from its running peak.
- **Sharpe ratio**: mean ÷ standard deviation of daily returns (last equity of each IST day), × √252, risk-free rate 0.
- **Win rate**: the share of filled sells with a positive realized gain. Realized P&L is before charges (charges are separate expense lines).
- **Time in the market**: the share of bars with shares held.

## Limits to keep in mind
- **Fills:** an order is filled at the signal bar's close (minus slippage on sells, plus on buys). Filling at the next bar's open would be stricter.
- **Sizing:** a fixed number of shares per trade; long only; no position sizing.
- **Indicators start fresh at the period's first bar.** A run from 1 April does not see March's bars, so RSI(14) needs 14 bars to warm up, as at the start of a dataset.
- **One symbol per run.** Datasets with several symbols are refused.
- **Speed:** every bar is written to both databases. That's good for audit, but slow for sweeping thousands of parameter combinations.
