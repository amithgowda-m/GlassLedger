from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
import pytest

from glassledger.domain.models import Tick
from glassledger.domain.strategies import get_strategy
from glassledger.engine.strategy_loader import load_strategy_from_source
from glassledger.web.server import (
    AddCashRequest,
    StartStrategyRequest,
    StopStrategyRequest,
    StrategyTradeRequest,
    SubmitStrategyRequest,
    ValidateStrategyRequest,
    WithdrawCashRequest,
    add_cash_to_wallet,
    execute_strategy_trade,
    get_overview,
    get_strategy_source,
    list_available_strategies,
    list_running_strategies,
    start_running_strategy,
    stop_running_strategy,
    submit_custom_strategy,
    validate_custom_strategy,
    withdraw_cash_from_wallet,
)


USER_STRATEGIES_CODE = '''
from decimal import Decimal
from glassledger.domain.models import Signal, Tick
from glassledger.domain.strategies.base import BaseStrategy


class TrendFollowingStrategy(BaseStrategy):
    def evaluate(self, state, event, params):
        new_state = dict(state)
        price = event.price
        period = int(params.get("period", 200))
        if period < 1:
            raise ValueError("period must be positive")
        prices = [Decimal(str(p)) for p in new_state.get("prices", [])]
        prices.append(price)
        prices = prices[-period:]
        new_state["prices"] = [str(p) for p in prices]
        in_position = new_state.get("in_position", False)
        signal = None
        sma = None
        if len(prices) == period:
            sma = sum(prices, Decimal("0")) / Decimal(period)
            if price > sma and not in_position:
                signal = Signal.BUY
                new_state["in_position"] = True
            elif price < sma and in_position:
                signal = Signal.SELL
                new_state["in_position"] = False
        return new_state, signal, {
            "price": str(price),
            "sma": str(sma) if sma is not None else None,
            "period": period,
            "in_position": new_state.get("in_position", False),
        }


class MomentumStrategy(BaseStrategy):
    def evaluate(self, state, event, params):
        new_state = dict(state)
        price = event.price
        lookback = int(params.get("lookback", 60))
        threshold = Decimal(str(params.get("threshold", "0.05")))
        if lookback < 1:
            raise ValueError("lookback must be positive")
        if threshold <= Decimal("-1"):
            raise ValueError("threshold must be greater than -1")
        prices = [Decimal(str(p)) for p in new_state.get("prices", [])]
        prices.append(price)
        prices = prices[-(lookback + 1):]
        new_state["prices"] = [str(p) for p in prices]
        in_position = new_state.get("in_position", False)
        signal = None
        momentum = None
        if len(prices) == lookback + 1:
            previous_price = prices[0]
            if previous_price > 0:
                momentum = (price / previous_price) - Decimal("1")
                if momentum > threshold and not in_position:
                    signal = Signal.BUY
                    new_state["in_position"] = True
                elif momentum <= threshold and in_position:
                    signal = Signal.SELL
                    new_state["in_position"] = False
        return new_state, signal, {
            "price": str(price),
            "momentum": str(momentum) if momentum is not None else None,
            "threshold": str(threshold),
            "lookback": lookback,
            "in_position": new_state.get("in_position", False),
        }


class DollarCostAveragingStrategy(BaseStrategy):
    def evaluate(self, state, event, params):
        new_state = dict(state)
        price = event.price
        interval = int(params.get("interval", 1))
        investment_amount = Decimal(str(params.get("investment_amount", "1000")))
        if interval < 1:
            raise ValueError("interval must be positive")
        if investment_amount <= 0:
            raise ValueError("investment_amount must be positive")
        counter = int(new_state.get("counter", 0))
        counter += 1
        signal = None
        if (counter - 1) % interval == 0:
            signal = Signal.BUY
        new_state["counter"] = counter
        return new_state, signal, {
            "price": str(price),
            "investment_amount": str(investment_amount),
            "interval": interval,
            "counter": counter,
        }
'''


def test_user_strategies_without_strategy_type_compile_and_pass_purity():
    for cls_name in ("TrendFollowingStrategy", "MomentumStrategy", "DollarCostAveragingStrategy"):
        instance = load_strategy_from_source(USER_STRATEGIES_CODE, cls_name)
        assert instance.strategy_type == cls_name.upper()


def test_builtin_new_strategies_registered_and_deterministic():
    tick = Tick(
        event_id="t1",
        symbol="RELIANCE",
        price=Decimal("100.0000"),
        volume=100,
        timestamp=datetime(2026, 1, 1, 9, 30, tzinfo=timezone.utc),
    )
    for sid in ("trend_following_v1", "momentum_v1", "dca_v1"):
        s = get_strategy(sid)
        out1 = s.evaluate({}, tick, {})
        out2 = s.evaluate({}, tick, {})
        assert out1 == out2


def test_api_validate_submit_and_auto_trade_portfolio():
    # 1. Validate user's MomentumStrategy without explicit strategy_type
    val_res = validate_custom_strategy(
        ValidateStrategyRequest(code=USER_STRATEGIES_CODE, class_name="MomentumStrategy")
    )
    assert val_res["valid"] is True

    # 2. Submit custom strategy
    sub_res = submit_custom_strategy(
        SubmitStrategyRequest(
            strategy_id="custom_mom_test",
            name="Custom Momentum Test",
            class_name="MomentumStrategy",
            code=USER_STRATEGIES_CODE,
            default_parameters={"lookback": 1, "threshold": "0.05"},
        )
    )
    assert sub_res["status"] == "REGISTERED"

    # 3. Verify list_available_strategies includes both built-ins and custom strategy
    sids = {s["strategy_id"] for s in list_available_strategies()}
    assert {"rsi_v1", "ma_v1", "trend_following_v1", "momentum_v1", "dca_v1", "custom_mom_test"} <= sids

    # 4. Run custom_mom_test via execute_strategy_trade:
    # Tick 1: price=100 -> HOLD (warming up)
    d1 = execute_strategy_trade(
        StrategyTradeRequest(
            strategy_id="custom_mom_test",
            symbol="INFY",
            quantity=5,
            price=Decimal("100.00"),
            auto_trade=True,
            use_history=False,
            reset_state=True,
        )
    )
    assert d1["trades_executed"] == 0
    assert d1["results"][0]["signal"] == "HOLD"

    # Tick 2: price=110 (+10% > 5%) -> BUY -> automatically settles trade
    d2 = execute_strategy_trade(
        StrategyTradeRequest(
            strategy_id="custom_mom_test",
            symbol="INFY",
            quantity=5,
            price=Decimal("110.00"),
            auto_trade=True,
        )
    )
    assert d2["trades_executed"] == 1
    assert d2["results"][0]["signal"] == "BUY"
    assert d2["results"][0]["trade_executed"] is True
    assert d2["results"][0]["trade"]["order"]["side"] == "BUY"

    # Tick 3: price=100 (-9.09% <= 5%) -> SELL -> automatically settles trade
    d3 = execute_strategy_trade(
        StrategyTradeRequest(
            strategy_id="custom_mom_test",
            symbol="INFY",
            quantity=5,
            price=Decimal("100.00"),
            auto_trade=True,
        )
    )
    assert d3["trades_executed"] == 1
    assert d3["results"][0]["signal"] == "SELL"
    assert d3["results"][0]["trade_executed"] is True
    assert d3["results"][0]["trade"]["order"]["side"] == "SELL"


def test_running_strategy_lifecycle_and_trades():
    # Start dca_v1 in background (first evaluation immediately buys)
    started = start_running_strategy(
        StartStrategyRequest(
            strategy_id="dca_v1",
            symbol="TCS",
            quantity=2,
            price=Decimal("3500.00"),
            auto_trade=True,
            use_history=False,
            reset_state=True,
            interval_seconds=60,
        )
    )
    assert started["status"] == "RUNNING"
    session_id = started["session"]["session_id"]
    assert started["session"]["trades_executed"] == 1
    assert len(started["session"]["trades"]) == 1
    assert started["session"]["trades"][0]["symbol"] == "TCS"
    assert started["session"]["trades"][0]["side"] == "BUY"

    # Listed in /api/strategy/running
    running = list_running_strategies()
    match = [s for s in running if s["session_id"] == session_id]
    assert len(match) == 1
    assert match[0]["status"] == "RUNNING"
    assert len(match[0]["trades"]) == 1

    # Stop the running strategy
    stopped = stop_running_strategy(StopStrategyRequest(session_id=session_id))
    assert stopped["status"] == "STOPPED"
    assert stopped["session"]["status"] == "STOPPED"


def test_add_cash_increases_wallet_and_keeps_ledger_balanced():
    before = get_overview()
    before_bal = Decimal(str(before["investor"]["wallet_balance"]))

    res = add_cash_to_wallet(AddCashRequest(amount=Decimal("25000.00"), bank_name="HDFC Bank (Simulated)"))
    assert res["status"] == "SUCCESS"
    assert Decimal(res["amount_added"]) == Decimal("25000.0000")

    after = get_overview()
    after_bal = Decimal(str(after["investor"]["wallet_balance"]))
    assert after_bal == before_bal + Decimal("25000.0000")
    assert after["journal_totals"]["is_balanced"] is True


def test_withdraw_cash_decreases_wallet_and_blocks_overdraw():
    before = get_overview()
    before_bal = Decimal(str(before["investor"]["wallet_balance"]))

    res = withdraw_cash_from_wallet(
        WithdrawCashRequest(amount=Decimal("5000.00"), bank_name="HDFC Bank (Simulated)")
    )
    assert res["status"] == "SUCCESS"
    assert Decimal(res["amount_withdrawn"]) == Decimal("5000.0000")

    after = get_overview()
    after_bal = Decimal(str(after["investor"]["wallet_balance"]))
    assert after_bal == before_bal - Decimal("5000.0000")
    assert after["journal_totals"]["is_balanced"] is True

    with pytest.raises(HTTPException) as exc_info:
        withdraw_cash_from_wallet(WithdrawCashRequest(amount=after_bal + Decimal("1.00")))
    assert exc_info.value.status_code == 400


def test_add_and_withdraw_cash_do_not_distort_xirr_or_nav():
    from glassledger.engine.portfolio import PortfolioManager
    from glassledger.storage.postgres import PostgresStorage

    pm = PortfolioManager(pg=PostgresStorage())
    before = pm.get_portfolio_summary(1)["portfolio"]
    before_xirr = before["xirr_number"]
    before_nav = Decimal(before["nav_per_unit"])
    before_pnl = Decimal(before["total_pnl"])

    add_cash_to_wallet(AddCashRequest(amount=Decimal("50000.00"), bank_name="HDFC Bank (Simulated)"))
    mid = pm.get_portfolio_summary(1)["portfolio"]
    assert Decimal(mid["total_pnl"]) == before_pnl
    assert abs(mid["xirr_number"] - before_xirr) < 0.05
    assert abs(Decimal(mid["nav_per_unit"]) - before_nav) <= Decimal("0.01")

    withdraw_cash_from_wallet(WithdrawCashRequest(amount=Decimal("50000.00"), bank_name="HDFC Bank (Simulated)"))
    after = pm.get_portfolio_summary(1)["portfolio"]
    assert Decimal(after["total_pnl"]) == before_pnl
    assert abs(Decimal(after["nav_per_unit"]) - before_nav) <= Decimal("0.01")


def test_load_strategy_source_and_hot_reload_running_instances():
    # Load built-in strategy source
    builtin_src = get_strategy_source("dca_v1")
    assert builtin_src["class_name"] == "DollarCostAveragingStrategy"
    assert "class DollarCostAveragingStrategy" in builtin_src["code"]

    # Register a custom strategy that initially emits HOLD, then start it for 2 stocks
    hold_code = """
from glassledger.domain.models import Signal, Tick
from glassledger.domain.strategies.base import BaseStrategy

class HotReloadStrat(BaseStrategy):
    def evaluate(self, state, event, params):
        return dict(state), Signal.HOLD, {"mode": "hold"}
"""
    submit_custom_strategy(
        SubmitStrategyRequest(
            strategy_id="hot_reload_v1",
            name="Hot Reload Test",
            class_name="HotReloadStrat",
            code=hold_code,
        )
    )
    loaded = get_strategy_source("hot_reload_v1")
    assert loaded["is_custom"] is True
    assert "HotReloadStrat" in loaded["code"]

    started = start_running_strategy(
        StartStrategyRequest(
            strategy_id="hot_reload_v1",
            symbols=["TCS", "INFY"],
            quantity=1,
            price=Decimal("100.00"),
            auto_trade=True,
            use_history=False,
            reset_state=True,
            interval_seconds=60,
        )
    )
    session_id = started["session"]["session_id"]
    assert started["session"]["trades_executed"] == 0

    # Update the strategy code to emit BUY -> running instance should reload & execute for both stocks
    buy_code = """
from glassledger.domain.models import Signal, Tick
from glassledger.domain.strategies.base import BaseStrategy

class HotReloadStrat(BaseStrategy):
    def evaluate(self, state, event, params):
        return dict(state), Signal.BUY, {"mode": "buy"}
"""
    updated = submit_custom_strategy(
        SubmitStrategyRequest(
            strategy_id="hot_reload_v1",
            name="Hot Reload Test",
            class_name="HotReloadStrat",
            code=buy_code,
        )
    )
    assert updated["reloaded_sessions"] >= 1

    sessions = [s for s in list_running_strategies() if s["session_id"] == session_id]
    assert len(sessions) == 1
    assert sessions[0]["trades_executed"] == 2
    assert {t["symbol"] for t in sessions[0]["trades"]} == {"TCS", "INFY"}

    stop_running_strategy(StopStrategyRequest(session_id=session_id))
