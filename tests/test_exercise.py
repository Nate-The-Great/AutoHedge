"""Early assignment, exercise and expiry."""

from datetime import datetime
from decimal import Decimal

import pytest
from conftest import SPY_C600, SPY_C610

from autohedge.engine.calendar import NEW_YORK


def finished(desk):
    return [
        r
        for r in desk.store.journal()
        if r["kind"] == "trade_finished"
    ]


def settle(desk, times=4):
    for _ in range(times):
        desk.engine.tick()


def legs(desk):
    return desk.store.open_trades()[0].proposal.legs


def test_assignment_on_a_call_spread_is_closed_shares_first(desk):
    start = desk.broker.cash
    desk.engine.submit(desk.debit_spread(max_loss_usd="500"))
    bought, sold = legs(desk)
    desk.market("SPY", "619.90", "620.00")
    desk.market(SPY_C600, "21.00", "21.10")
    desk.market(SPY_C610, "11.50", "11.60")
    desk.broker.exercise(sold, 1)
    assert desk.broker.positions() == {"SPY": -100, SPY_C600: 1}

    desk.engine.tick()
    settle(desk)
    assert desk.broker.positions() == {}
    [row] = finished(desk)
    # Paid 5.00, shares sold at 610 and bought back at 620, call sold at 21.
    assert Decimal(row["realized_pnl"]) == -500 - 1000 + 2100
    assert desk.broker.cash - start == 600
    sent = [
        r["order"]["legs"][0]["kind"]
        for r in desk.store.journal()
        if r["kind"] == "order_sent" and r["order"]["closing"]
    ]
    assert sent == ["stock", "option"]


def test_partial_assignment_closes_everything_that_is_left(desk):
    start = desk.broker.cash
    desk.engine.submit(desk.debit_spread())
    desk.broker.exercise(legs(desk)[1], 1)
    assert desk.broker.positions() == {
        "SPY": -100,
        SPY_C600: 2,
        SPY_C610: -1,
    }
    settle(desk, times=6)
    assert desk.broker.positions() == {}
    pnl = Decimal(finished(desk)[0]["realized_pnl"])
    assert pnl == desk.broker.cash - start


def test_assignment_on_a_put_credit_spread(desk):
    high, low = "SPY270319P00600000", "SPY270319P00590000"
    desk.market(high, "9.90", "10.00")
    desk.market(low, "5.90", "6.00")
    desk.engine.submit(
        desk.proposal(
            [
                desk.option("sell", "600", right="put"),
                desk.option("buy", "590", right="put"),
            ],
            "-3.90",
        )
    )
    desk.market("SPY", "579.90", "580.00")
    desk.market(high, "21.00", "21.10")
    desk.market(low, "12.00", "12.10")
    desk.broker.exercise(legs(desk)[0], 1)
    assert desk.broker.positions() == {"SPY": 100, low: 1}
    settle(desk)
    assert desk.broker.positions() == {}
    # 390 received, shares bought at 600 and sold at 579.90, put sold at 12.
    assert Decimal(finished(desk)[0]["realized_pnl"]) == -420


def test_new_trades_are_allowed_again_after_an_assignment(desk):
    desk.engine.submit(desk.debit_spread(max_loss_usd="500"))
    desk.broker.exercise(legs(desk)[1], 1)
    settle(desk)
    assert desk.engine.submit(desk.stock()).approved


def test_a_missing_option_without_shares_waits_for_a_person(desk):
    desk.engine.submit(desk.debit_spread(max_loss_usd="500"))
    desk.broker._held[SPY_C610] = 0
    settle(desk)
    assert desk.broker.positions() == {SPY_C600: 1}
    assert "options_exercised_or_expired" not in desk.kinds()
    assert not desk.engine.submit(desk.stock()).approved


def expire(desk, spy):
    desk.now = datetime(2027, 3, 22, 10, tzinfo=NEW_YORK)
    desk.market("SPY", spy, spy)


def test_worthless_expiry(desk):
    desk.engine.submit(desk.call())
    expire(desk, "550.00")
    desk.broker.expire_worthless(SPY_C600)
    settle(desk)
    assert Decimal(finished(desk)[0]["realized_pnl"]) == -1000


def test_expiry_in_the_money_sells_the_shares(desk):
    desk.engine.submit(desk.call())
    leg = legs(desk)[0]
    expire(desk, "620.00")
    desk.broker.exercise(leg, 1)
    settle(desk)
    assert desk.broker.positions() == {}
    assert Decimal(finished(desk)[0]["realized_pnl"]) == 1000


@pytest.mark.parametrize(
    "spy, pnl", [("550.00", -500), ("650.00", 500)]
)
def test_whole_spread_expiring_uses_the_share_price(desk, spy, pnl):
    desk.engine.submit(desk.debit_spread(max_loss_usd="500"))
    expire(desk, spy)
    desk.broker.expire_worthless(SPY_C600)
    desk.broker.expire_worthless(SPY_C610)
    settle(desk)
    assert Decimal(finished(desk)[0]["realized_pnl"]) == pnl
