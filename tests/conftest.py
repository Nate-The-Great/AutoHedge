from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from autohedge.engine import Engine, SimBroker, Store
from autohedge.engine.calendar import NEW_YORK

SPY_C600 = "SPY270319C00600000"
SPY_C610 = "SPY270319C00610000"


class Desk:
    """An engine on a simulated broker, with a clock the test moves."""

    def __init__(self, path, cash="100000"):
        self.path = path
        # A Tuesday, 10:00 in New York.
        self.now = datetime(2027, 1, 5, 10, tzinfo=NEW_YORK)
        self.broker = SimBroker(Decimal(cash), self.clock)
        self.store = Store(path)
        self.engine = Engine(
            self.broker, self.store, clock=self.clock
        )
        self.market("SPY", "599.90", "600.00")
        self.market(SPY_C600, "9.90", "10.00")
        self.market(SPY_C610, "5.00", "5.10")
        self._ids = 0

    def clock(self):
        return self.now

    def market(self, symbol, bid, ask):
        self.broker.set_quote(symbol, bid, ask)

    def wait(self, **delta):
        """Move time on, with every quote refreshed at its old price."""
        self.now += timedelta(**delta)
        for symbol, q in list(self.broker._quotes.items()):
            self.market(symbol, q.bid, q.ask)

    def proposal(self, legs, limit_price, **extra):
        self._ids += 1
        return {
            "id": f"t{self._ids}",
            "legs": legs,
            "limit_price": limit_price,
            "valid_until": self.now + timedelta(hours=1),
            "reason": "test",
            **extra,
        }

    def stock(
        self, limit="600.00", stop="570.00", symbol="SPY", **extra
    ):
        leg = {"kind": "stock", "side": "buy", "underlying": symbol}
        return self.proposal([leg], limit, stop_price=stop, **extra)

    def option(
        self,
        side="buy",
        strike="600",
        expiry="2027-03-19",
        right="call",
    ):
        return {
            "kind": "option",
            "side": side,
            "underlying": "SPY",
            "right": right,
            "strike": strike,
            "expiry": expiry,
        }

    def call(self, limit="10.00", **extra):
        return self.proposal([self.option()], limit, **extra)

    def debit_spread(self, limit="5.00", **extra):
        return self.proposal(
            [self.option(), self.option("sell", "610")],
            limit,
            **extra,
        )

    def credit_spread(self, limit="-4.80", **extra):
        return self.proposal(
            [self.option("sell"), self.option("buy", "610")],
            limit,
            **extra,
        )

    def kinds(self):
        return [row["kind"] for row in self.store.journal()]


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path / "trades.db")
