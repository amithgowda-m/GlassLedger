from decimal import Decimal
from typing import Any, Tuple
from glassledger.domain.models import Signal, Tick
from glassledger.domain.strategies.base import BaseStrategy


class MomentumStrategy(BaseStrategy):
    """
    Price momentum strategy.

    BUY when the lookback return exceeds the threshold.
    SELL when momentum falls below the threshold.
    """

    @property
    def strategy_type(self) -> str:
        return "MOMENTUM"

    def evaluate(
        self,
        state: dict[str, Any],
        event: Tick,
        parameters: dict[str, Any],
    ) -> Tuple[dict[str, Any], Signal, dict[str, Any]]:
        new_state = dict(state)

        price = event.price
        lookback = int(parameters.get("lookback", 60))
        threshold = Decimal(str(parameters.get("threshold", "0.05")))

        if lookback < 1:
            raise ValueError("lookback must be positive")

        if threshold <= Decimal("-1"):
            raise ValueError("threshold must be greater than -1")

        prices = [Decimal(str(p)) for p in new_state.get("prices", [])]
        prices.append(price)
        prices = prices[-(lookback + 1):]

        new_state["prices"] = [str(p) for p in prices]

        in_position = new_state.get("in_position", False)
        signal = Signal.HOLD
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
