"""
Explains option positions that changed without an order.

The holder of an option you sold can exercise it on any day, and options that
reach expiry are exercised or disappear. The broker only shows the result: the
option is gone, and shares may have appeared or been taken.
"""

from datetime import date
from decimal import Decimal
from itertools import combinations
from typing import Mapping

from autohedge.engine.models import (
    OPTION_MULTIPLIER,
    ZERO,
    OptionLeg,
    Quote,
)
from autohedge.engine.store import Exercise, Trade


def explain(
    trade: Trade,
    difference: Mapping[str, int],
    today: date,
    underlying: Quote | None,
) -> Exercise | None:
    """
    Match ``difference`` (what the broker holds minus what the engine
    expects) to an exercise or expiry of this trade's options. Returns None
    when nothing fits, so that a person can look.
    """
    held = trade.holdings
    gone: list[tuple[OptionLeg, int]] = []
    for leg in trade.proposal.legs:
        have = held.get(leg.symbol, 0)
        change = difference.get(leg.symbol, 0)
        if (
            leg.kind == "option"
            and have * change < 0
            and abs(change) <= abs(have)
        ):
            gone.append((leg, change))
    if not gone:
        return None

    expired = today > gone[0][0].expiry
    shares = difference.get(gone[0][0].underlying, 0)
    matches = [
        exercised
        for n in range(len(gone) + 1)
        for exercised in combinations(gone, n)
        # Before expiry an option can only leave by being exercised, and the
        # shares must show it. Otherwise it may be a fill not yet reported.
        if sum(_shares(*x) for x in exercised) == shares
        and (expired or (shares and len(exercised) == len(gone)))
    ]
    if not matches:
        return None
    # A spread can expire with both legs used or neither, and look the same.
    # The share price then decides which result to report.
    exercised = min(
        matches,
        key=lambda legs: sum(
            _in_the_money(leg, underlying) != ((leg, change) in legs)
            for leg, change in gone
        ),
    )
    changes = {leg.symbol: change for leg, change in gone}
    if shares:
        changes[gone[0][0].underlying] = shares
    cash = sum(
        (
            -_shares(leg, change) * leg.strike
            for leg, change in exercised
        ),
        ZERO,
    )
    return Exercise(changes=changes, cash=Decimal(cash))


def _shares(leg: OptionLeg, change: int) -> int:
    """Shares received when ``change`` contracts leave by exercise."""
    # Holding a call (change is negative as it goes) brings shares in.
    direction = -1 if leg.right == "call" else 1
    return change * direction * OPTION_MULTIPLIER


def _in_the_money(leg: OptionLeg, underlying: Quote | None) -> bool:
    if underlying is None or not underlying.usable:
        return False
    if leg.right == "call":
        return underlying.mid > leg.strike
    return underlying.mid < leg.strike
