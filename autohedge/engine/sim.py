"""A simulated broker, for tests and for trying the engine with no account."""

from collections import Counter
from datetime import datetime, time
from decimal import Decimal
from typing import Callable, Iterable

from autohedge.engine.calendar import NEW_YORK, is_trading_day
from autohedge.engine.models import (
    OPTION_MULTIPLIER,
    ZERO,
    Account,
    Order,
    OrderState,
    OrderStatus,
    Quote,
    market_price,
)


class SimBroker:
    """
    Fills an order as soon as its limit reaches the market, at the market
    price. That is kinder than a real market, so treat its results as a test
    of the engine and not of a strategy. Charges no fees.
    """

    def __init__(self, cash: Decimal, clock: Callable[[], datetime]):
        self.cash = Decimal(cash)
        self.last_equity = self.cash
        # Set to a number to fill at most that many units at a time.
        self.max_fill: int | None = None
        self._clock = clock
        self._quotes: dict[str, Quote] = {}
        self._held: Counter[str] = Counter()
        self._multiplier: dict[str, int] = {}
        self._orders: dict[str, tuple[Order, OrderState]] = {}

    # Controls for a test or demo

    def set_quote(
        self,
        symbol: str,
        bid: str | Decimal,
        ask: str | Decimal,
    ) -> None:
        self._quotes[symbol] = Quote(
            bid=Decimal(bid), ask=Decimal(ask), at=self._clock()
        )
        self._match()

    def end_day(self) -> None:
        for client_id in self._orders:
            self.cancel(client_id)
        self.last_equity = self.account().equity

    # Broker interface

    def is_market_open(self) -> bool:
        now = self._clock().astimezone(NEW_YORK)
        return is_trading_day(now.date()) and time(
            9, 30
        ) <= now.time() < time(16)

    def account(self) -> Account:
        value = sum(
            (
                qty * self._multiplier[s] * self._quotes[s].mid
                for s, qty in self._held.items()
            ),
            ZERO,
        )
        return Account(
            equity=self.cash + value,
            cash=self.cash,
            last_equity=self.last_equity,
        )

    def positions(self) -> dict[str, int]:
        return {s: q for s, q in self._held.items() if q}

    def quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        return {
            s: self._quotes[s] for s in symbols if s in self._quotes
        }

    def submit(self, order: Order) -> OrderState:
        if order.client_id in self._orders:
            raise ValueError(f"duplicate order {order.client_id}")
        self._orders[order.client_id] = (
            order,
            OrderState(
                client_id=order.client_id, status=OrderStatus.OPEN
            ),
        )
        self._match()
        return self._orders[order.client_id][1]

    def order(self, client_id: str) -> OrderState | None:
        found = self._orders.get(client_id)
        return found[1] if found else None

    def cancel(self, client_id: str) -> None:
        order, state = self._orders[client_id]
        if not state.status.done:
            self._orders[client_id] = (
                order,
                state.model_copy(
                    update={"status": OrderStatus.CANCELLED}
                ),
            )

    def _match(self) -> None:
        if not self.is_market_open():
            return
        for client_id, (order, state) in list(self._orders.items()):
            price = market_price(order.legs, self._quotes)
            if (
                state.status.done
                or price is None
                or price > order.limit_price
            ):
                continue
            left = order.qty - state.filled_qty
            qty = min(left, self.max_fill or left)
            for leg in order.legs:
                per = OPTION_MULTIPLIER if leg.kind == "option" else 1
                self._multiplier[leg.symbol] = per
                self._held[leg.symbol] += leg.side.sign * qty
            self.cash -= price * qty * per
            filled = state.filled_qty + qty
            self._orders[client_id] = (
                order,
                OrderState(
                    client_id=client_id,
                    status=(
                        OrderStatus.FILLED
                        if filled == order.qty
                        else OrderStatus.OPEN
                    ),
                    filled_qty=filled,
                    avg_price=(
                        state.avg_price * state.filled_qty
                        + price * qty
                    )
                    / filled,
                ),
            )
