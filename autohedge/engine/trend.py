"""
A simple trend rule for large index funds: hold a fund while it trades above
its 200-day average price, and stay out while it trades below.

It is a plain baseline to compare the agents against later, not a claim that
it makes money.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Mapping, Protocol, Sequence

from autohedge.engine.calendar import (
    is_trading_day,
    trading_date,
    trading_days_until,
)
from autohedge.engine.engine import Engine
from autohedge.engine.models import CENT, Quote

# US large, tech-heavy and small companies; foreign companies; US government
# bonds; gold.
FUNDS = ("SPY", "QQQ", "IWM", "EFA", "IEF", "GLD")

AVERAGE_DAYS = 200
# The price must clear the average by this much, so that hovering around it
# does not cause a string of small losing trades.
BUFFER = Decimal("0.01")
# Sell if a fund falls this far below its purchase price.
STOP_DISTANCE = Decimal("0.10")
# Trading days to stay out of a fund after a trade in it ends.
COOL_OFF_DAYS = 5
ORDER_LIFETIME = timedelta(minutes=10)


class MarketData(Protocol):
    def quotes(self, symbols: Sequence[str]) -> dict[str, Quote]: ...

    def daily_closes(
        self, symbols: Sequence[str], start: date, end: date
    ) -> dict[str, dict[date, Decimal]]: ...


def signal(closes: Sequence[Decimal]) -> str:
    """'in', 'out', or 'hold' (leave things as they are). Oldest first."""
    if len(closes) < AVERAGE_DAYS:
        return "hold"
    average = sum(closes[-AVERAGE_DAYS:]) / AVERAGE_DAYS
    if closes[-1] > average * (1 + BUFFER):
        return "in"
    if closes[-1] < average * (1 - BUFFER):
        return "out"
    return "hold"


def previous_trading_day(day: date) -> date:
    day -= timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


class TrendSignals:
    """Each fund's signal from the previous close, worked out once a day."""

    def __init__(self, data: MarketData, funds: Sequence[str]):
        self._data = data
        self._funds = tuple(funds)
        self._latest: tuple[date, Mapping[str, str]] | None = None

    def today(self, today: date) -> Mapping[str, str]:
        if self._latest and self._latest[0] == today:
            return self._latest[1]
        last = previous_trading_day(today)
        closes = self._data.daily_closes(
            self._funds,
            # 200 trading days take about 290 calendar days.
            start=last - timedelta(days=AVERAGE_DAYS * 2),
            end=last,
        )
        signals = {
            fund: signal([price for _, price in sorted(days.items())])
            for fund, days in closes.items()
            if last in days  # never act on old data
        }
        if len(signals) == len(self._funds):
            self._latest = today, signals
        return signals


def cooling_off(
    engine: Engine, id_prefix: str, now: datetime
) -> bool:
    ended = engine.last_exit(id_prefix)
    return ended is not None and (
        trading_days_until(trading_date(ended), trading_date(now))
        < COOL_OFF_DAYS
    )


class TrendStrategy:
    def __init__(
        self, data: MarketData, funds: Sequence[str] = FUNDS
    ):
        self._data = data
        self._funds = tuple(funds)
        self._signals = TrendSignals(data, funds)

    def run(self, engine: Engine, now: datetime) -> None:
        """Close funds whose trend has ended and propose new entries."""
        signals = self._signals.today(trading_date(now))
        held = {
            t.proposal.legs[0].underlying: t
            for t in engine.open_trades()
            if t.id.startswith("trend-")
        }
        for fund, trade in held.items():
            if (
                signals.get(fund) == "out"
                and not trade.closing_reason
            ):
                engine.close(trade.id, "price fell below its average")

        wanted = [
            fund
            for fund in self._funds
            if signals.get(fund) == "in"
            and fund not in held
            and not cooling_off(
                engine, f"trend-{fund.replace('.', '_')}-", now
            )
        ]
        quotes = self._data.quotes(wanted) if wanted else {}
        for fund in wanted:
            if fund not in quotes or not quotes[fund].usable:
                continue
            price = quotes[fund].ask
            engine.submit({
                # The same minute gives the same id, so a restart cannot
                # repeat an order.
                "id": (
                    f"trend-{fund.replace('.', '_')}-{now:%Y%m%d-%H%M}"
                ),
                "legs": [{
                    "kind": "stock",
                    "side": "buy",
                    "underlying": fund,
                }],
                "limit_price": price,
                "stop_price": (price * (1 - STOP_DISTANCE)).quantize(
                    CENT
                ),
                "valid_until": now + ORDER_LIFETIME,
                "reason": (
                    f"{fund} is above its {AVERAGE_DAYS}-day average"
                ),
            })
