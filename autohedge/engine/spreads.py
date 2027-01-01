"""
A simple options rule on the same trend signal as the funds: buy a call spread
when the trend is up, or a put spread when it is down.

A spread buys one option and sells a further one, which makes it cheaper and
fixes the most it can lose at the price paid. Like the fund rule, this is a
baseline to prove the system works, not a claim that it makes money.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol, Sequence

from autohedge.engine.alpaca import Contract
from autohedge.engine.calendar import trading_date
from autohedge.engine.engine import Engine
from autohedge.engine.models import CENT, Proposal, market_price
from autohedge.engine.trend import (
    ORDER_LIFETIME,
    MarketData,
    TrendSignals,
    cooling_off,
)

# The most heavily traded fund options, all priced in whole cents.
FUNDS = ("SPY", "QQQ", "IWM")
EXPIRY_DAYS = 30, 60
# Distance between the two strikes, as a fraction of the fund's price.
WIDTH = Decimal("0.02")
# Close at half of the largest possible loss or gain.
EXIT_AT = Decimal("0.5")


class OptionData(MarketData, Protocol):
    def option_contracts(
        self,
        underlying: str,
        right: str,
        expiry: tuple[date, date],
        strike: tuple[Decimal, Decimal],
    ) -> list[Contract]: ...


class SpreadStrategy:
    def __init__(
        self, data: OptionData, funds: Sequence[str] = FUNDS
    ):
        self._data = data
        self._signals = TrendSignals(data, funds)

    def run(self, engine: Engine, now: datetime) -> None:
        signals = self._signals.today(trading_date(now))
        held = {
            t.proposal.legs[0].underlying: t
            for t in engine.open_trades()
            if t.id.startswith("spread-")
        }
        rights = {"in": "call", "out": "put"}
        for fund, trade in held.items():
            right = rights.get(signals.get(fund, ""))
            if (
                right
                and right != trade.proposal.legs[0].right
                and not trade.closing_reason
            ):
                engine.close(trade.id, "the trend reversed")
        for fund, signal in signals.items():
            if (
                signal in rights
                and fund not in held
                and not cooling_off(engine, f"spread-{fund}-", now)
            ):
                proposal = self._propose(fund, rights[signal], now)
                if proposal:
                    engine.submit(proposal)

    def _propose(
        self, fund: str, right: str, now: datetime
    ) -> Proposal | None:
        quote = self._data.quotes([fund]).get(fund)
        if quote is None or not quote.usable:
            return None
        price = quote.mid
        today = trading_date(now)
        contracts = self._data.option_contracts(
            fund,
            right,
            expiry=tuple(
                today + timedelta(days=d) for d in EXPIRY_DAYS
            ),
            strike=(
                (price * (1 - 2 * WIDTH)).quantize(CENT),
                (price * (1 + 2 * WIDTH)).quantize(CENT),
            ),
        )
        strikes = _busiest_expiry(contracts)
        if not strikes:
            return None
        # Ties go to the lower strike, so that a run can be repeated.
        bought = min(
            strikes, key=lambda c: (abs(c.strike - price), c.strike)
        )
        further = WIDTH * price * (1 if right == "call" else -1)
        sold = min(
            strikes,
            key=lambda c: (
                abs(c.strike - bought.strike - further),
                c.strike,
            ),
        )
        if sold.strike == bought.strike:
            return None

        def leg(side: str, contract: Contract) -> dict:
            return {
                "kind": "option",
                "side": side,
                "underlying": fund,
                "right": right,
                "strike": contract.strike,
                "expiry": contract.expiry,
            }

        draft = {
            "id": f"spread-{fund}-{now:%Y%m%d-%H%M}",
            "legs": [leg("buy", bought), leg("sell", sold)],
            "limit_price": CENT,
            "valid_until": now + ORDER_LIFETIME,
            "reason": (
                f"{fund} is trending "
                f"{'up' if right == 'call' else 'down'}"
            ),
        }
        legs = Proposal.model_validate(draft).legs
        cost = market_price(
            legs, self._data.quotes([x.symbol for x in legs])
        )
        width = abs(bought.strike - sold.strike)
        if cost is None or not CENT < cost < width - CENT:
            return None
        return Proposal.model_validate(
            draft
            | {
                "limit_price": cost,
                "stop_price": (cost * (1 - EXIT_AT)).quantize(CENT),
                "target_price": (
                    cost + (width - cost) * EXIT_AT
                ).quantize(CENT),
            }
        )


def _busiest_expiry(contracts: Sequence[Contract]) -> list[Contract]:
    """The contracts of the expiry with the most open interest."""
    total: dict[date, int] = {}
    for c in contracts:
        total[c.expiry] = total.get(c.expiry, 0) + c.open_interest
    if not total:
        return []
    best = max(total, key=lambda day: (total[day], day))
    return [c for c in contracts if c.expiry == best]
