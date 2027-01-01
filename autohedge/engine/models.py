"""
Records passed between the agents, the risk gate and the broker.

Prices are signed and per share. A positive price is money paid (stock, a
long option, a debit spread) and a negative price is money received (a credit
spread). Profit per share is therefore always ``value - entry_price``.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Literal, Union

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

ZERO = Decimal(0)
CENT = Decimal("0.01")
OPTION_MULTIPLIER = 100

Symbol = Annotated[str, Field(pattern=r"^[A-Z]{1,5}(\.[A-Z])?$")]
Price = Annotated[Decimal, Field(decimal_places=2, max_digits=10)]


class Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1


class StockLeg(Record):
    kind: Literal["stock"] = "stock"
    side: Side
    underlying: Symbol

    @property
    def symbol(self) -> str:
        return self.underlying


class OptionLeg(Record):
    kind: Literal["option"] = "option"
    side: Side
    underlying: Symbol
    right: Literal["call", "put"]
    strike: Annotated[
        Decimal, Field(gt=0, lt=100000, decimal_places=3)
    ]
    expiry: date

    @property
    def symbol(self) -> str:
        """OCC symbol, such as SPY270319C00600000."""
        root = self.underlying.replace(".", "")
        return (
            f"{root}{self.expiry:%y%m%d}{self.right[0].upper()}"
            f"{int(self.strike * 1000):08d}"
        )


Leg = Annotated[
    Union[StockLeg, OptionLeg], Field(discriminator="kind")
]


class Proposal(Record):
    """
    A trade an agent would like to open. It carries no quantity: the risk
    gate works that out. Anything that does not fit this shape is dropped.
    """

    id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    legs: Annotated[
        tuple[Leg, ...], Field(min_length=1, max_length=2)
    ]
    limit_price: Price
    # Exit when the position's value reaches either price.
    stop_price: Price | None = None
    target_price: Price | None = None
    # Lets an agent ask for less risk than the limits allow, never more.
    max_loss_usd: Annotated[Decimal, Field(gt=0)] | None = None
    # An entry order still open at this time is cancelled.
    valid_until: AwareDatetime
    reason: Annotated[str, Field(min_length=1, max_length=4000)]

    @model_validator(mode="after")
    def _check_prices(self) -> "Proposal":
        if self.limit_price == 0:
            raise ValueError("limit_price must not be zero")
        if (
            self.stop_price is not None
            and self.stop_price >= self.limit_price
        ):
            raise ValueError("stop_price must be below limit_price")
        if (
            self.target_price is not None
            and self.target_price <= self.limit_price
        ):
            raise ValueError("target_price must be above limit_price")
        return self

    @property
    def is_option(self) -> bool:
        return self.legs[0].kind == "option"

    @property
    def multiplier(self) -> int:
        return OPTION_MULTIPLIER if self.is_option else 1


class Quote(Record):
    bid: Decimal
    ask: Decimal
    at: AwareDatetime

    @property
    def usable(self) -> bool:
        """Good enough to open a trade on."""
        return ZERO < self.bid <= self.ask

    @property
    def priced(self) -> bool:
        """Good enough to close on: a near-worthless option has no bid."""
        return ZERO <= self.bid <= self.ask and self.ask > 0

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2


class Account(Record):
    equity: Decimal
    cash: Decimal
    # Equity at the previous market close, as reported by the broker.
    last_equity: Decimal


class OrderStatus(str, Enum):
    SUBMITTING = (  # recorded here, not yet confirmed there
        "submitting"
    )
    OPEN = "open"
    FILLED = "filled"
    CANCELLED = "cancelled"  # may still have filled in part
    REJECTED = "rejected"

    @property
    def done(self) -> bool:
        return self in (
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.REJECTED,
        )


class Order(Record):
    """A day limit order. ``limit_price`` is signed for the whole order."""

    client_id: str
    legs: tuple[Leg, ...]
    qty: Annotated[int, Field(gt=0)]
    limit_price: Decimal
    closing: bool = False

    @property
    def multiplier(self) -> int:
        return (
            OPTION_MULTIPLIER if self.legs[0].kind == "option" else 1
        )


class OrderState(Record):
    client_id: str
    status: OrderStatus
    filled_qty: Annotated[int, Field(ge=0)] = 0
    avg_price: Decimal = ZERO


class Decision(Record):
    approved: bool
    qty: int = 0
    strategy: str = ""
    # Dollars at risk for one share or contract, and for the whole trade.
    unit_loss: Decimal = ZERO
    max_loss: Decimal = ZERO
    # Cash to set aside for one share or contract.
    unit_cash: Decimal = ZERO
    refusals: tuple[str, ...] = ()


def market_price(
    legs: tuple[Leg, ...], quotes: dict[str, Quote]
) -> Decimal | None:
    """Signed price to trade ``legs`` right now, or None without quotes."""
    total = ZERO
    for leg in legs:
        quote = quotes.get(leg.symbol)
        if quote is None or not quote.priced:
            return None
        total += quote.ask if leg.side is Side.BUY else -quote.bid
    return total


def mid_value(
    legs: tuple[Leg, ...], quotes: dict[str, Quote]
) -> Decimal | None:
    """Signed value of holding ``legs``, at mid prices."""
    total = ZERO
    for leg in legs:
        quote = quotes.get(leg.symbol)
        if quote is None or not quote.priced:
            return None
        total += leg.side.sign * quote.mid
    return total


def reverse(legs: tuple[Leg, ...]) -> tuple[Leg, ...]:
    """The legs that close ``legs``."""
    return tuple(
        leg.model_copy(
            update={
                "side": (
                    Side.SELL if leg.side is Side.BUY else Side.BUY
                )
            }
        )
        for leg in legs
    )


def age_seconds(quote: Quote, now: datetime) -> float:
    return (now - quote.at).total_seconds()
