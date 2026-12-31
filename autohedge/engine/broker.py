"""The one interface every trading venue implements."""

from typing import Iterable, Protocol

from autohedge.engine.models import Account, Order, OrderState, Quote


class Broker(Protocol):
    def is_market_open(self) -> bool: ...

    def account(self) -> Account: ...

    def positions(self) -> dict[str, int]:
        """Signed quantity held, by symbol. Leaves out zero positions."""
        ...

    def quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        """Current quotes. Leaves out symbols that have none."""
        ...

    def submit(self, order: Order) -> OrderState:
        """
        Place a day limit order. An exception means the outcome is unknown,
        not that the order failed. A second order with the same client_id
        must be refused rather than placed twice.
        """
        ...

    def order(self, client_id: str) -> OrderState | None:
        """Current state, or None if the broker never received it."""
        ...

    def cancel(self, client_id: str) -> None: ...
