"""Every risk limit, shown to block a trade that breaks it."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from conftest import SPY_C600
from pydantic import ValidationError

from autohedge.engine import Proposal, RiskLimits
from autohedge.engine.calendar import (
    is_trading_day,
    trading_days_until,
)
from autohedge.engine.limits import DEFAULT_LIMITS_FILE
from autohedge.engine.models import Account


def refused(decision, text):
    assert not decision.approved
    assert any(
        text in r for r in decision.refusals
    ), decision.refusals


# Sizing


def test_stock_size_is_capped_by_position_size(desk):
    # 1% risk over a $30 stop allows 33 shares; 10% of equity allows 16.
    d = desk.engine.submit(desk.stock())
    assert (d.approved, d.qty, d.strategy) == (True, 16, "long_stock")


def test_stock_size_is_capped_by_loss_to_stop(desk):
    d = desk.engine.submit(desk.stock(stop="500.00"))
    assert (d.qty, d.max_loss) == (10, 1000)


@pytest.mark.parametrize(
    "make, limit, strategy, qty, unit_loss",
    [
        ("call", "2.00", "long_call", 5, 200),
        ("debit_spread", "3.00", "call_debit_spread", 3, 300),
        ("credit_spread", "-6.00", "call_credit_spread", 2, 400),
    ],
)
def test_option_size_uses_the_full_possible_loss(
    desk, make, limit, strategy, qty, unit_loss
):
    if make == "call":
        desk.market(SPY_C600, "1.95", "2.00")
    elif make == "debit_spread":
        desk.market(SPY_C600, "7.90", "8.00")
    else:
        desk.market(SPY_C600, "11.10", "11.20")
    d = desk.engine.submit(getattr(desk, make)(limit))
    assert (d.strategy, d.qty, d.unit_loss) == (
        strategy,
        qty,
        unit_loss,
    )


def test_agent_can_ask_for_less_risk_but_not_more(desk):
    less = desk.stock(stop="500.00", max_loss_usd="250")
    assert desk.engine.submit(less).qty == 2
    more = desk.stock(stop="500.00", max_loss_usd="50000")
    assert desk.engine.submit(more).qty <= 10


# Limits on size


def test_max_loss_per_trade(desk):
    desk.market(SPY_C600, "10.90", "11.00")
    refused(desk.engine.submit(desk.call("11.00")), "loss per trade")


def test_max_open_options_risk(desk):
    desk.market(SPY_C600, "7.98", "8.00")
    for _ in range(12):  # $800 each, up to 10% of $100,000
        assert desk.engine.submit(desk.call("8.00")).approved
    refused(desk.engine.submit(desk.call("8.00")), "options risk")


def test_max_stock_position_adds_up_across_trades(desk):
    assert desk.engine.submit(desk.stock()).approved
    refused(desk.engine.submit(desk.stock()), "stock position size")


def test_unfilled_orders_count_towards_limits(desk):
    assert desk.engine.submit(desk.stock("599.00")).approved
    assert desk.broker.positions() == {}
    refused(desk.engine.submit(desk.stock()), "stock position size")


def test_cash(desk):
    desk.broker.account = lambda: Account(
        equity=100000, cash=500, last_equity=100000
    )
    refused(desk.engine.submit(desk.stock()), "available cash")


def test_credit_spread_reserves_its_full_width(desk):
    desk.market(SPY_C600, "11.10", "11.20")
    assert desk.engine.submit(desk.credit_spread("-6.00")).qty == 2
    context = desk.engine._context(
        Proposal.model_validate(desk.stock()), desk.now
    )
    assert context.reserved_cash == 2000


# Limits on the account


def test_daily_loss(desk):
    desk.broker.last_equity = Decimal("102041")  # down 2% today
    refused(desk.engine.submit(desk.stock()), "daily loss")


def test_drawdown(desk):
    desk.store.put("peak_equity", 111112)
    refused(desk.engine.submit(desk.stock()), "drawdown")


def test_halt(desk):
    desk.engine.halt("testing")
    refused(desk.engine.submit(desk.stock()), "halted: testing")


def test_unexplained_position(desk):
    desk.broker._held["SPY"] = 5
    desk.broker._multiplier["SPY"] = 1
    refused(desk.engine.submit(desk.stock()), "do not match")


# Limits on strategy


def test_uncovered_short_option(desk):
    p = desk.proposal([desk.option("sell")], "-9.90")
    refused(desk.engine.submit(p), "uncovered short")


def test_short_stock(desk):
    leg = {"kind": "stock", "side": "sell", "underlying": "SPY"}
    refused(desk.engine.submit(desk.proposal([leg], "-600")), "short")


def test_stock_without_a_stop(desk):
    refused(desk.engine.submit(desk.stock(stop=None)), "need a stop")


@pytest.mark.parametrize(
    "second, text",
    [
        (
            {"side": "buy", "strike": "610"},
            "one bought leg and one sold",
        ),
        ({"side": "sell", "strike": "600"}, "different strikes"),
        (
            {"side": "sell", "strike": "610", "expiry": "2027-04-16"},
            "same stock, expiry",
        ),
        (
            {"side": "sell", "strike": "610", "right": "put"},
            "same stock, expiry",
        ),
    ],
)
def test_malformed_spreads(desk, second, text):
    p = desk.proposal([desk.option(), desk.option(**second)], "5.00")
    refused(desk.engine.submit(p), text)


def test_stock_and_option_together(desk):
    leg = {"kind": "stock", "side": "buy", "underlying": "SPY"}
    p = desk.proposal([leg, desk.option("sell")], "590")
    refused(desk.engine.submit(p), "must be option spreads")


@pytest.mark.parametrize(
    "make, limit, text",
    [
        ("debit_spread", "-5.00", "wrong sign"),
        ("credit_spread", "4.80", "wrong sign"),
        ("debit_spread", "10.00", "smaller than the spread's width"),
        (
            "credit_spread",
            "-10.00",
            "smaller than the spread's width",
        ),
    ],
)
def test_spread_price_must_make_sense(desk, make, limit, text):
    refused(desk.engine.submit(getattr(desk, make)(limit)), text)


# Limits on expiry and quotes


def test_option_close_to_expiry(desk):
    # January 12 is 5 trading days after January 5, and 13 is 6.
    for day, blocked in ("2027-01-12", True), ("2027-01-13", False):
        leg = desk.option(expiry=day)
        desk.market(
            f"SPY{day[2:].replace('-', '')}C00600000", "1.98", "2.00"
        )
        d = desk.engine.submit(desk.proposal([leg], "2.00"))
        assert d.approved is not blocked
        if blocked:
            refused(d, "too close to expiry")


def test_wide_bid_ask_spread(desk):
    desk.market("SPY", "590.00", "600.00")
    refused(desk.engine.submit(desk.stock()), "spread too wide")
    desk.market(SPY_C600, "8.00", "10.00")
    refused(desk.engine.submit(desk.call()), "spread too wide")


def test_price_far_past_the_market(desk):
    refused(desk.engine.submit(desk.stock("610.00")), "too far past")


def test_stale_missing_and_broken_quotes(desk):
    desk.now += timedelta(seconds=61)
    refused(desk.engine.submit(desk.stock()), "stale")
    refused(
        desk.engine.submit(desk.stock(symbol="QQQ")),
        "no usable quote",
    )
    desk.market("SPY", "601.00", "600.00")
    refused(desk.engine.submit(desk.stock()), "no usable quote")


def test_market_closed(desk):
    desk.now = desk.now.replace(hour=17)
    refused(desk.engine.submit(desk.stock()), "market is closed")


def test_expired_and_repeated_proposals(desk):
    late = desk.stock(valid_until=desk.now)
    refused(desk.engine.submit(late), "has expired")
    p = desk.stock()
    assert desk.engine.submit(p).approved
    refused(desk.engine.submit(p), "already handled")


def test_already_at_its_stop(desk):
    desk.market("SPY", "569.00", "570.00")
    refused(
        desk.engine.submit(desk.stock()), "already be at its stop"
    )


# The proposal format


@pytest.mark.parametrize(
    "change",
    [
        {"qty": 500},
        {"limit_price": "NaN"},
        {"limit_price": "Infinity"},
        {"limit_price": "0"},
        {"stop_price": "601.00"},
        {"max_loss_usd": "-1"},
        {"legs": []},
        {"valid_until": "2027-01-05T12:00:00"},  # no time zone
        {"id": "../x"},
        {"reason": ""},
    ],
)
def test_bad_proposals_are_dropped_and_journaled(desk, change):
    d = desk.engine.submit({**desk.stock(), **change})
    assert not d.approved and d.refusals
    assert desk.kinds() == ["proposal_dropped"]


# The limits file


def test_limits_cannot_be_changed_or_left_out(tmp_path):
    limits = RiskLimits.load()
    with pytest.raises(ValidationError):
        limits.max_loss_per_trade = Decimal(1)
    text = DEFAULT_LIMITS_FILE.read_text()
    for bad in (
        text.replace("max_drawdown = 0.10", ""),
        text.replace("max_drawdown = 0.10", "max_drawdown = 10"),
        text + "\nmax_typo = 0.1\n",
    ):
        path = tmp_path / "limits.toml"
        path.write_text(bad)
        with pytest.raises(ValidationError):
            RiskLimits.load(path)


# Trading days


def test_holidays():
    closed = [
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03",
        "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
        "2026-11-26", "2026-12-25", "2027-03-26", "2027-06-18",
        "2027-07-05", "2027-12-24",
    ]  # fmt: skip
    for day in closed:
        assert not is_trading_day(date.fromisoformat(day)), day
    assert is_trading_day(date(2027, 12, 31))
    in_2026 = trading_days_until(
        date(2025, 12, 31), date(2026, 12, 31)
    )
    assert in_2026 == 251
