from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

try:
    from enum import StrEnum
except ImportError:
    class StrEnum(str, Enum):
        def __str__(self) -> str:
            return str(self.value)


class Signal(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class StrategyType(StrEnum):
    MA_CROSSOVER = "MA_CROSSOVER"
    RSI_THRESHOLD = "RSI_THRESHOLD"
    TREND_FOLLOWING = "TREND_FOLLOWING"
    MOMENTUM = "MOMENTUM"
    DCA = "DCA"
    CUSTOM = "CUSTOM"


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(StrEnum):
    PENDING = "PENDING"
    FILLED = "FILLED"
    REJECTED = "REJECTED"
    CANCELED = "CANCELED"


class JournalAccount(StrEnum):
    CASH = "CASH"
    SECURITIES_AT_COST = "SECURITIES_AT_COST"
    REALIZED_GAIN_LOSS = "REALIZED_GAIN_LOSS"
    OWNER_EQUITY = "OWNER_EQUITY"
    FEE_EXPENSE = "FEE_EXPENSE"
    BROKERAGE_EXPENSE = "BROKERAGE_EXPENSE"
    STT_EXPENSE = "STT_EXPENSE"
    EXCHANGE_FEE_EXPENSE = "EXCHANGE_FEE_EXPENSE"
    GST_EXPENSE = "GST_EXPENSE"
    STAMP_DUTY_EXPENSE = "STAMP_DUTY_EXPENSE"



class BaseDomainModel(BaseModel):
    model_config = ConfigDict(
        use_enum_values=True,
        arbitrary_types_allowed=True,
    )


IST = timezone(timedelta(hours=5, minutes=30))


class Tick(BaseDomainModel):
    """
    One market bar. `price` is the close and `timestamp` the bar END in UTC (a strategy never sees an
    unfinished bar). open/high/low and bar_start are present for datasets built with OHLC and None otherwise.
    Candle-style names are available for strategies: close, open, high, low, volume and datetime
    (the bar START in IST, the usual candle label).
    """
    event_id: str
    symbol: str
    price: Decimal
    volume: int
    timestamp: datetime
    open: Optional[Decimal] = None
    high: Optional[Decimal] = None
    low: Optional[Decimal] = None
    bar_start: Optional[datetime] = None

    @field_validator("price", mode="before")
    @classmethod
    def validate_price(cls, v: Any) -> Decimal:
        if isinstance(v, float):
            raise TypeError("Float is forbidden for price; use Decimal or str")
        d = Decimal(str(v))
        if d <= Decimal("0"):
            raise ValueError("Price must be strictly positive")
        return d

    @field_validator("open", "high", "low", mode="before")
    @classmethod
    def validate_ohlc(cls, v: Any) -> Optional[Decimal]:
        if v is None or v == "":
            return None
        if isinstance(v, float):
            raise TypeError("Float is forbidden for open/high/low; use Decimal or str")
        d = Decimal(str(v))
        if d <= Decimal("0"):
            raise ValueError("open/high/low must be strictly positive")
        return d

    @model_validator(mode="after")
    def check_candle(self) -> "Tick":
        if self.high is not None and self.low is not None:
            body = [x for x in (self.open, self.price) if x is not None]
            if self.low > self.high or any(x > self.high or x < self.low for x in body):
                raise ValueError(f"Inconsistent bar {self.event_id}: open/close must lie between low and high")
        return self

    @property
    def close(self) -> Decimal:
        return self.price

    @property
    def has_ohlc(self) -> bool:
        return self.open is not None and self.high is not None and self.low is not None

    @property
    def datetime(self) -> datetime:
        """Candle label: the bar START in IST (falls back to the bar end when the start is unknown)."""
        ts = self.bar_start or self.timestamp
        return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(IST)


class StrategyConfig(BaseDomainModel):
    strategy_id: str
    investor_id: int
    strategy_type: StrategyType
    version: str = "1.0.0"
    is_active: bool = True
    parameters: dict[str, Any] = Field(default_factory=dict)


class DecisionSnapshot(BaseDomainModel):
    decision_id: str
    strategy_id: str
    evaluation_seq: int
    trigger_tick: dict[str, Any]
    indicator_state: dict[str, Any]
    signal: Signal
    order_id: Optional[str] = None


class OrderIntent(BaseDomainModel):
    order_id: str
    investor_id: int
    symbol: str
    side: OrderSide
    quantity: int
    price: Decimal
    reserved_amount: Decimal
    status: OrderStatus = OrderStatus.PENDING
    decision_ref: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("quantity")
    @classmethod
    def validate_quantity(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("Quantity must be greater than zero")
        return v

    @field_validator("price", "reserved_amount", mode="before")
    @classmethod
    def validate_monetary(cls, v: Any) -> Decimal:
        if isinstance(v, float):
            raise TypeError("Float is forbidden; use Decimal or str")
        return Decimal(str(v))


class FeeBreakdown(BaseDomainModel):
    brokerage: Decimal = Decimal("0.0000")
    stt: Decimal = Decimal("0.0000")
    exchange_charges: Decimal = Decimal("0.0000")
    gst: Decimal = Decimal("0.0000")
    stamp_duty: Decimal = Decimal("0.0000")
    total_fee: Decimal = Decimal("0.0000")

    @field_validator("brokerage", "stt", "exchange_charges", "gst", "stamp_duty", "total_fee", mode="before")
    @classmethod
    def validate_monetary(cls, v: Any) -> Decimal:
        if isinstance(v, float):
            raise TypeError("Float is forbidden; use Decimal or str")
        return Decimal(str(v))


class FillExecution(BaseDomainModel):
    fill_id: str
    order_id: str
    quantity: int
    price: Decimal
    fee: Decimal = Decimal("0.0000")
    fee_breakdown: Optional[FeeBreakdown] = None
    executed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("price", "fee", mode="before")
    @classmethod
    def validate_monetary(cls, v: Any) -> Decimal:
        if isinstance(v, float):
            raise TypeError("Float is forbidden; use Decimal or str")
        return Decimal(str(v))


class JournalPosting(BaseDomainModel):
    """One journal line. It originates from exactly one of a fill or a capital event."""
    entry_id: str
    fill_id: Optional[str] = None
    capital_event_id: Optional[str] = None
    ledger_account: JournalAccount
    debit: Decimal = Decimal("0.0000")
    credit: Decimal = Decimal("0.0000")
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("debit", "credit", mode="before")
    @classmethod
    def validate_monetary(cls, v: Any) -> Decimal:
        if isinstance(v, float):
            raise TypeError("Float is forbidden; use Decimal or str")
        return Decimal(str(v))
