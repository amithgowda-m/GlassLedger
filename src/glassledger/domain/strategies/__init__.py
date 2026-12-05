from glassledger.domain.strategies.base import BaseStrategy
from glassledger.domain.strategies.rsi import RSIStrategy
from glassledger.domain.strategies.ma_crossover import MACrossoverStrategy
from glassledger.domain.strategies.trend_following import TrendFollowingStrategy
from glassledger.domain.strategies.momentum import MomentumStrategy
from glassledger.domain.strategies.dca import DollarCostAveragingStrategy

STRATEGY_REGISTRY: dict[str, type[BaseStrategy]] = {
    "RSI_THRESHOLD": RSIStrategy,
    "MA_CROSSOVER": MACrossoverStrategy,
    "TREND_FOLLOWING": TrendFollowingStrategy,
    "MOMENTUM": MomentumStrategy,
    "DCA": DollarCostAveragingStrategy,
    "rsi_v1": RSIStrategy,
    "ma_v1": MACrossoverStrategy,
    "trend_following_v1": TrendFollowingStrategy,
    "momentum_v1": MomentumStrategy,
    "dca_v1": DollarCostAveragingStrategy,
}


def get_strategy(strategy_type_or_alias: str) -> BaseStrategy:
    strategy_cls = STRATEGY_REGISTRY.get(strategy_type_or_alias)
    if not strategy_cls:
        raise ValueError(
            f"Unknown strategy: '{strategy_type_or_alias}'. Available: {list(STRATEGY_REGISTRY.keys())}"
        )
    return strategy_cls()


__all__ = [
    "BaseStrategy",
    "RSIStrategy",
    "MACrossoverStrategy",
    "TrendFollowingStrategy",
    "MomentumStrategy",
    "DollarCostAveragingStrategy",
    "STRATEGY_REGISTRY",
    "get_strategy",
]
