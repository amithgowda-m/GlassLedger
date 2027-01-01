"""
Plain-language explanations of a backtest, for people who are not traders:
why a strategy acted on a bar, why an order was refused, each buy-and-sell pair as a story, and a
short summary with a verdict. Everything is derived from what the run recorded (decision log and
ledger); nothing here changes or recomputes the ledger.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Optional

IST = timezone(timedelta(hours=5, minutes=30))
ZERO = Decimal("0")

GLOSSARY = {
    "Equity": "What the account is worth at a moment: cash plus the shares held, valued at that bar's price.",
    "Drawdown": "How far the account has fallen from its best value so far. -8% means it was 8% below its peak.",
    "Buy and hold": "The simple alternative: buy on the first bar and do nothing until the last one.",
    "Charges": "Brokerage, STT, exchange fee, GST and stamp duty paid on every buy and sell.",
    "Round trip": "One complete trade: a buy and the sell that closes it.",
    "Win rate": "The share of round trips that made money before charges.",
    "Sharpe ratio": "Return per unit of ups and downs. Above 1 is good; below 0 means it lost money.",
    "Bar": "One 15-minute slice of the trading day: its open, high, low and close price and the volume traded.",
}


def _d(v: Any) -> Optional[Decimal]:
    try:
        return None if v in (None, "") else Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def inr(v: Any) -> str:
    """₹1,23,456.78 (Indian digit grouping)."""
    d = _d(v)
    if d is None:
        return "n/a"
    sign = "-" if d < 0 else ""
    whole, frac = f"{abs(d):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = ",".join(re.findall(r"\d{1,2}", head[::-1]))[::-1] if head else ""
        whole = f"{head},{tail}"
    return f"{sign}₹{whole}.{frac}"


def pct(v: Any, signed: bool = True) -> str:
    d = _d(v)
    if d is None:
        return "n/a"
    d = d.quantize(Decimal("0.01"))
    return f"{'+' if signed and d > 0 else ''}{d}%"


def when(ts: Any) -> str:
    """'24 Jan 2025, 15:00' in IST."""
    if not ts:
        return "?"
    dt = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    dt = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(IST)
    return f"{dt.day} {dt:%b %Y, %H:%M}"


def day(ts: Any) -> str:
    """'24 Jan 2025' (IST trading day)."""
    return when(ts).split(",")[0]


REFUSAL_KINDS = [
    ("INSUFFICIENT_HOLDINGS", "sell{s} with no shares to sell"),
    ("INSUFFICIENT_FUNDS", "buy{s} without enough cash"),
    ("SHORT_COVER_SKIPPED", "buy{s} that would have closed a short sale that never happened"),
]


def refusal_summary(rejected: list[dict[str, Any]]) -> str:
    """'63 signals were refused: 60 sells with no shares to sell and 3 buys without enough cash.'"""
    parts, counted = [], 0
    for prefix, phrase in REFUSAL_KINDS:
        k = sum(1 for t in rejected if str(t.get("reason") or "").startswith(prefix))
        if k:
            parts.append(f"{k} {phrase.format(s='s' if k != 1 else '')}")
            counted += k
    if len(rejected) > counted:
        parts.append(f"{len(rejected) - counted} for other reasons")
    joined = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    n = len(rejected)
    return f"{n} signal{'s were' if n != 1 else ' was'} refused: {joined}. Each is listed with the reason."


ACRONYMS = {"EOD", "VWAP", "EMA", "SMA", "RSI", "ORB", "ATR", "ADX", "MACD", "OHLC", "SL", "TP", "NSE"}


def humanize_reason(code: Any) -> str:
    """'EOD_EXIT' -> 'EOD exit', 'LONG_BREAKOUT' -> 'Long breakout'; trading acronyms stay in capitals."""
    words = re.sub(r"[_\-]+", " ", str(code)).split()
    out = [w.upper() if w.upper() in ACRONYMS else w.lower() for w in words]
    if out and out[0] not in ACRONYMS:
        out[0] = out[0][:1].upper() + out[0][1:]
    return " ".join(out)


def _num(v: Any, digits: int = 2) -> str:
    d = _d(v)
    return "n/a" if d is None else f"{d:.{digits}f}"


def why_text(strategy_type: str, params: dict[str, Any], signal: str, ind: dict[str, Any]) -> str:
    """Why the strategy gave this signal, in plain words, from its recorded indicator values."""
    signal = str(signal)
    ind = ind or {}
    if signal == "HOLD":
        if strategy_type == "RSI_THRESHOLD" and ind.get("rsi") is not None:
            return (f"RSI was {_num(ind['rsi'], 1)}, between the oversold level {_num(params.get('oversold', 30), 0)} "
                    f"and the overbought level {_num(params.get('overbought', 70), 0)}, so there was nothing to do.")
        reason = ind.get("reason")
        return f"No signal{f' ({humanize_reason(reason)})' if reason else ''}: the strategy waited."
    if strategy_type == "RSI_THRESHOLD" and ind.get("rsi") is not None:
        if signal == "BUY":
            return (f"RSI fell to {_num(ind['rsi'], 1)}, below the oversold level {_num(params.get('oversold', 30), 0)}: "
                    "the price had dropped a lot in a short time, so the strategy expected a bounce and bought.")
        return (f"RSI rose to {_num(ind['rsi'], 1)}, above the overbought level {_num(params.get('overbought', 70), 0)}: "
                "the price had risen a lot in a short time, so the strategy expected a pull-back and sold.")
    if strategy_type == "MA_CROSSOVER" and ind.get("fast_sma") and ind.get("slow_sma"):
        fast, slow = params.get("fast_period", "fast"), params.get("slow_period", "slow")
        if signal == "BUY":
            return (f"The {fast}-bar average price ({inr(ind['fast_sma'])}) crossed above the {slow}-bar average "
                    f"({inr(ind['slow_sma'])}): recent prices turned higher than the longer trend, a sign of an up-move.")
        return (f"The {fast}-bar average price ({inr(ind['fast_sma'])}) crossed below the {slow}-bar average "
                f"({inr(ind['slow_sma'])}): recent prices fell under the longer trend, a sign of a down-move.")
    if strategy_type == "TREND_FOLLOWING" and ind.get("sma"):
        side = "above" if signal == "BUY" else "below"
        return f"The price moved {side} its {ind.get('period', params.get('period', ''))}-bar average ({inr(ind['sma'])})."
    if strategy_type == "MOMENTUM" and ind.get("momentum") is not None:
        m = _d(ind["momentum"]) or ZERO
        return (f"Over the last {ind.get('lookback', params.get('lookback', ''))} bars the price changed by "
                f"{pct(m * 100)}; the strategy {'buys above' if signal == 'BUY' else 'sells below'} its threshold.")
    if strategy_type == "DCA":
        return f"A regular purchase: the strategy buys every {ind.get('interval', params.get('interval', ''))} bar(s), whatever the price."
    # user-written strategies: their own reason code, plus a few indicator values
    parts = []
    if ind.get("reason"):
        parts.append(f"{humanize_reason(ind['reason'])}.")
    shown = [(k, v) for k, v in ind.items() if k != "reason" and isinstance(v, (str, int, float, Decimal)) and len(str(v)) < 24][:5]
    if shown:
        parts.append("Values at the decision: " + ", ".join(f"{k} {v}" for k, v in shown) + ".")
    return " ".join(parts) or f"The strategy signalled {signal}."


def rejection_text(reason: Any) -> str:
    r = str(reason or "")
    if r.startswith("INSUFFICIENT_HOLDINGS"):
        return ("It wanted to sell, but the account held no shares to sell. GlassLedger never sells shares the "
                "account does not own, so the order was refused.")
    if r.startswith("INSUFFICIENT_FUNDS"):
        m = re.search(r"Available cash ([\d.]+).*?required ([\d.]+)", r)
        extra = f" It needed {inr(m.group(2))} but only {inr(m.group(1))} was free." if m else ""
        return f"It wanted to buy, but there was not enough cash.{extra} The order was refused."
    if r.startswith("SHORT_COVER_SKIPPED"):
        return ("This buy would have closed a short sale that never happened (the ledger cannot short), so it was "
                "skipped instead of opening a position by mistake.")
    if r.startswith("BROKER_REJECTED"):
        return f"The broker refused the order: {r.split(':', 1)[-1].strip()}."
    return f"The order was refused: {r}." if r else "The order was refused."


def round_trips(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Pairs filled buys with the sells that close them, first in first out, splitting lots when sizes differ.
    gross = (exit - entry) x shares; charges = the buy's and the sell's charges for those shares.
    Over a run whose position ends flat, the gross of all trips equals the ledger's realized total.
    Open lots at the end are returned with exit_seq None.
    """
    lots: list[dict[str, Any]] = []
    trips: list[dict[str, Any]] = []
    for t in sorted((t for t in trades if t.get("status") == "FILLED"), key=lambda t: t["seq"]):
        qty = int(t["quantity"])
        fee = _d(t.get("charges")) or ZERO
        if t["side"] == "BUY":
            lots.append({"seq": t["seq"], "time": t.get("bar_time"), "price": _d(t["fill_price"]), "qty": qty,
                         "fee_per_share": fee / qty if qty else ZERO, "ind": t.get("indicators") or {}})
            continue
        left, sell_fee_ps = qty, (fee / qty if qty else ZERO)
        while left and lots:
            lot = lots[0]
            n = min(left, lot["qty"])
            gross = (_d(t["fill_price"]) - lot["price"]) * n
            charges = (lot["fee_per_share"] + sell_fee_ps) * n
            trips.append({"entry_seq": lot["seq"], "exit_seq": t["seq"], "entry_time": lot["time"], "exit_time": t.get("bar_time"),
                          "entry_price": lot["price"], "exit_price": _d(t["fill_price"]), "quantity": n,
                          "gross": gross, "charges": charges, "net": gross - charges,
                          "entry_indicators": lot["ind"], "exit_indicators": t.get("indicators") or {}})
            lot["qty"] -= n
            left -= n
            if lot["qty"] == 0:
                lots.pop(0)
    for lot in lots:
        trips.append({"entry_seq": lot["seq"], "exit_seq": None, "entry_time": lot["time"], "exit_time": None,
                      "entry_price": lot["price"], "exit_price": None, "quantity": lot["qty"], "gross": None,
                      "charges": lot["fee_per_share"] * lot["qty"], "net": None,
                      "entry_indicators": lot["ind"], "exit_indicators": {}})
    return trips


def _held(a: Any, b: Any) -> str:
    if not a or not b:
        return "still open at the end"
    da = datetime.fromisoformat(str(a).replace("Z", "+00:00"))
    db = datetime.fromisoformat(str(b).replace("Z", "+00:00"))
    secs = (db - da).total_seconds()
    if secs < 24 * 3600 and da.astimezone(IST).date() == db.astimezone(IST).date():
        mins = int(secs // 60)
        return f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"
    days = (db.astimezone(IST).date() - da.astimezone(IST).date()).days
    return f"{days} day{'s' if days != 1 else ''}"


def explain_run(run: dict[str, Any], m: dict[str, Any], trades: list[dict[str, Any]]) -> dict[str, Any]:
    stype, params = run.get("strategy_type") or "", run.get("parameters") or {}
    trips = round_trips(trades)
    closed = [t for t in trips if t["exit_seq"] is not None]
    wins = [t for t in closed if t["gross"] > 0]
    ret, bh = _d(m.get("total_return_pct")) or ZERO, _d(m.get("buy_and_hold_return_pct")) or ZERO
    profit = (_d(m.get("final_equity")) or ZERO) - (_d(run.get("initial_capital")) or ZERO)
    charges = _d(m.get("charges")) or ZERO
    rejected = [t for t in trades if t.get("status") == "REJECTED"]

    s = [f"The strategy started with {inr(run.get('initial_capital'))} on {run.get('symbol')}, "
         f"from {day(m.get('period_start'))} to {day(m.get('period_end'))} ({m.get('bars', 0):,} price bars)."]
    if closed:
        s.append(f"It completed {len(closed)} round trip{'s' if len(closed) != 1 else ''} of {run.get('quantity_per_trade')} "
                 f"shares: {len(wins)} made money and {len(closed) - len(wins)} lost.")
        best, worst = max(closed, key=lambda t: t["net"]), min(closed, key=lambda t: t["net"])
        if len(closed) > 1:
            s.append(f"The best trade {'made' if best['net'] >= 0 else 'lost'} {inr(abs(best['net']))} after charges "
                     f"(bought {when(best['entry_time'])}); the worst {'made' if worst['net'] >= 0 else 'lost'} "
                     f"{inr(abs(worst['net']))} (bought {when(worst['entry_time'])}).")
    else:
        s.append("It did not complete a single buy-and-sell.")
    s.append(f"It ended with {inr(m.get('final_equity'))}, a {'gain' if profit >= 0 else 'loss'} of "
             f"{inr(abs(profit))} ({pct(ret)}).")
    s.append(f"Simply buying on the first bar and holding would have returned {pct(bh)}, so the strategy did "
             f"{'better' if ret > bh else 'worse'} than simply holding the shares.")
    if charges > 0:
        before = profit + charges            # the result before any charges were paid
        if before > 0:
            s.append(f"Before charges the trades made {inr(before)}; charges on every buy and sell took {inr(charges)} of that "
                     f"({charges / before * 100:.0f}%).")
        else:
            s.append(f"Charges on every buy and sell came to {inr(charges)}, on top of {inr(abs(before))} lost on the prices.")
    s.append(f"At its worst the account was {pct(abs(_d(m.get('max_drawdown_pct')) or ZERO), signed=False)} below its best value so far.")
    if rejected:
        s.append(refusal_summary(rejected))

    stories = []
    for t in trips:
        why_in = why_text(stype, params, "BUY", t["entry_indicators"])
        if t["exit_seq"] is None:
            stories.append({**t, "held": "still open at the end", "why_in": why_in, "why_out": None,
                            "text": f"Bought {t['quantity']} at {inr(t['entry_price'])} on {when(t['entry_time'])}; still held at the end."})
            continue
        stories.append({**t, "held": _held(t["entry_time"], t["exit_time"]), "why_in": why_in,
                        "why_out": why_text(stype, params, "SELL", t["exit_indicators"]),
                        "result": "win" if t["net"] > 0 else "loss",
                        "text": (f"Bought {t['quantity']} at {inr(t['entry_price'])} on {when(t['entry_time'])} and sold at "
                                 f"{inr(t['exit_price'])} on {when(t['exit_time'])} ({_held(t['entry_time'], t['exit_time'])}). "
                                 f"{'Made' if t['gross'] >= 0 else 'Lost'} {inr(abs(t['gross']))} on the price, paid {inr(t['charges'])} "
                                 f"in charges: {'a net gain' if t['net'] >= 0 else 'a net loss'} of {inr(abs(t['net']))}.")})
    verdict = {
        "beat_buy_and_hold": bool(ret > bh),
        "made_money": bool(profit > 0),
        "headline": (f"{'Made' if profit > 0 else 'Lost'} {inr(abs(profit))} ({pct(ret)}); "
                     f"buy and hold {pct(bh)}: {'beat' if ret > bh else 'did not beat'} buy and hold."),
    }
    return {"sentences": s, "verdict": verdict, "trips": stories, "glossary": GLOSSARY}


def bar_story(signal: str, order: Optional[dict[str, Any]], money: Optional[dict[str, Any]], qty: int) -> str:
    if signal == "HOLD" or order is None:
        return "The strategy waited: no buy or sell on this bar."
    if order["status"] == "REJECTED":
        return rejection_text(order.get("reason"))
    verb = "Bought" if order["side"] == "BUY" else "Sold"
    text = (f"{verb} {order['quantity']} shares at {inr(order['fill_price'])} each "
            f"({inr(_d(order['fill_price']) * order['quantity'])}), plus {inr(order['charges'])} in charges.")
    if money:
        text += (f" Cash went from {inr(money['cash_before'])} to {inr(money['cash_after'])}; shares held went from "
                 f"{money['shares_before']} to {money['shares_after']}.")
    if order["side"] == "SELL" and order.get("realized_pnl") is not None:
        r = _d(order["realized_pnl"]) or ZERO
        text += f" Compared with the average buying price, the shares sold {'gained' if r >= 0 else 'lost'} {inr(abs(r))}."
    return text
