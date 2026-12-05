from decimal import Decimal
from typing import Any, Tuple
from glassledger.domain.models import Signal, Tick
from glassledger.domain.strategies.base import BaseStrategy


class TrendFollowingStrategy(BaseStrategy):
    """
    Long-term moving average trend-following strategy.

    BUY when price is above the SMA.
    SELL when price falls below the SMA.
    """

    @property
    def strategy_type(self) -> str:
        return "TREND_FOLLOWING"

    def evaluate(
        self,
        state: dict[str, Any],
        event: Tick,
        parameters: dict[str, Any],
    ) -> Tuple[dict[str, Any], Signal, dict[str, Any]]:
        new_state = dict(state)

        price = event.price
        period = int(parameters.get("period", 200))

        if period < 1:
            raise ValueError("period must be positive")

        prices = [Decimal(str(p)) for p in new_state.get("prices", [])]
        prices.append(price)
        prices = prices[-period:]

        new_state["prices"] = [str(p) for p in prices]

        in_position = new_state.get("in_position", False)
        signal = Signal.HOLD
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
