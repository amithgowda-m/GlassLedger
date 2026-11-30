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

Rules checked before registration:
- imports are limited to `decimal`, `math`, `typing` and the two GlassLedger contracts above;
- no file, network or clock access;
- the same input must give the same output.

The code's SHA-256 fingerprint is stored with every run, and **Replay check** reports if the code changed after the run.

**Safety:** registered code runs inside the application process. The checks block obvious misuse, but this is **not** a sandbox for untrusted code. Use it for your own strategies on your own machine.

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
