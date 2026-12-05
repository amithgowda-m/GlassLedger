from decimal import Decimal
from typing import Any, Tuple
from glassledger.domain.models import Signal, Tick
from glassledger.domain.strategies.base import BaseStrategy


class DollarCostAveragingStrategy(BaseStrategy):
    """
    Periodic investment strategy.

    BUY on the first evaluation and every configured
    number of evaluations thereafter.

    This uses evaluation intervals rather than calendar
    months. A scheduler should invoke it at the desired
    monthly investment frequency.
    """

    @property
    def strategy_type(self) -> str:
        return "DCA"

    def evaluate(
        self,
        state: dict[str, Any],
        event: Tick,
        parameters: dict[str, Any],
    ) -> Tuple[dict[str, Any], Signal, dict[str, Any]]:
        new_state = dict(state)

        price = event.price
        interval = int(parameters.get("interval", 1))
        investment_amount = Decimal(str(parameters.get("investment_amount", "1000")))

        if interval < 1:
            raise ValueError("interval must be positive")

        if investment_amount <= 0:
            raise ValueError("investment_amount must be positive")

        counter = int(new_state.get("counter", 0))
        counter += 1

        signal = Signal.HOLD
        if (counter - 1) % interval == 0:
            signal = Signal.BUY

        new_state["counter"] = counter

        return new_state, signal, {
            "price": str(price),
            "investment_amount": str(investment_amount),
            "interval": interval,
            "counter": counter,
        }
