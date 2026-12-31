"""Orders, exits, halts, restarts and failures."""

import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from conftest import SPY_C600, SPY_C610

from autohedge.engine import Engine, Store
from autohedge.engine.calendar import NEW_YORK


def finished(desk):
    return [
        row
        for row in desk.store.journal()
        if row["kind"] == "trade_finished"
    ]


def settle(desk):
    desk.engine.tick()
    desk.engine.tick()


def test_stop_closes_a_stock_and_reports_the_loss(desk):
    desk.engine.submit(desk.stock())
    assert desk.broker.positions() == {"SPY": 16}
    settle(desk)
    assert desk.broker.positions() == {"SPY": 16}
    desk.market("SPY", "569.00", "569.10")
    settle(desk)
    assert desk.broker.positions() == {}
    [row] = finished(desk)
    assert row["reason"] == "stop price reached"
    assert Decimal(row["realized_pnl"]) == -496
    assert desk.broker.account().equity == 99504


def test_target_closes_a_credit_spread(desk):
    desk.market(SPY_C600, "11.10", "11.20")
    desk.engine.submit(
        desk.credit_spread("-6.00", target_price="-3.00")
    )
    assert desk.broker.positions() == {SPY_C600: -2, SPY_C610: 2}
    desk.market(SPY_C600, "4.90", "5.00")
    desk.market(SPY_C610, "2.50", "2.60")
    settle(desk)
    assert desk.broker.positions() == {}
    assert Decimal(finished(desk)[0]["realized_pnl"]) == 700


def test_options_are_closed_before_expiry(desk):
    desk.engine.submit(desk.debit_spread("5.00"))
    assert desk.broker.positions()
    desk.now = datetime(2027, 3, 11, 10, tzinfo=NEW_YORK)
    desk.wait()
    settle(desk)  # 6 trading days left
    assert desk.broker.positions()
    desk.wait(days=1)
    settle(desk)
    assert desk.broker.positions() == {}
    assert finished(desk)[0]["reason"] == "close to expiry"


def test_worthless_option_is_offered_at_a_cent(desk):
    desk.engine.submit(desk.call(stop_price="5.00"))
    desk.market(SPY_C600, "0", "0.05")
    settle(desk)
    [trade] = desk.store.open_trades()
    assert trade.exits[0].spec.limit_price == Decimal("-0.01")


def test_drawdown_closes_everything_and_stays_halted(desk):
    desk.engine.submit(desk.stock())
    desk.engine.submit(desk.call())
    desk.broker.cash -= 10000
    settle(desk)
    assert desk.broker.positions() == {}
    assert "halted" in desk.kinds()
    desk.broker.cash += 10000
    assert not desk.engine.submit(desk.stock()).approved
    desk.engine.resume()
    desk.broker.last_equity = desk.broker.account().equity
    assert desk.engine.submit(desk.stock()).approved


def test_kill_switch_survives_a_restart(desk):
    desk.engine.submit(desk.stock("599.00"))
    desk.engine.halt("stop now")
    store = Store(desk.path)
    engine = Engine(desk.broker, store, clock=desk.clock)
    decision = engine.submit(desk.stock())
    assert "trading is halted: stop now" in decision.refusals
    assert (
        store.open_trades() == []
    )  # the waiting order was cancelled


def test_daily_loss_cancels_waiting_entries_but_keeps_positions(desk):
    desk.engine.submit(desk.stock(max_loss_usd="60"))
    desk.engine.submit(desk.stock("599.00"))
    desk.broker.last_equity = Decimal(103000)
    settle(desk)
    assert desk.broker.positions() == {"SPY": 2}
    assert len(desk.store.open_trades()) == 1


def test_entry_is_cancelled_when_the_proposal_expires(desk):
    desk.engine.submit(desk.stock("599.00"))
    desk.wait(hours=2)
    settle(desk)
    assert desk.store.open_trades() == []


def test_partial_fills_close_exactly_what_was_filled(desk):
    desk.broker.max_fill = 5
    desk.engine.submit(desk.stock())
    assert desk.broker.positions() == {"SPY": 5}
    desk.engine.close("t1", "test")
    for _ in range(4):
        desk.engine.tick()
    assert desk.broker.positions() == {}
    assert finished(desk)[0]["filled"] == 5


def test_exit_is_repriced_when_the_market_falls_away(desk):
    desk.broker.max_fill = 4
    desk.engine.submit(desk.stock(max_loss_usd="300"))
    desk.wait()  # 10 shares: 4, then the rest as quotes refresh
    assert desk.broker.positions() == {"SPY": 10}
    desk.engine.close("t1", "test")
    desk.engine.tick()
    desk.broker.max_fill = None
    desk.market("SPY", "550.00", "550.10")
    settle(desk)
    assert desk.broker.positions() == {}
    assert "t1-exit-2" in desk.broker._orders


def test_never_sells_more_than_the_broker_holds(desk):
    desk.engine.submit(desk.stock())
    desk.broker._held["SPY"] = 0  # sold by hand elsewhere
    desk.engine.close("t1", "test")
    settle(desk)
    assert desk.broker.positions() == {}
    assert "alert" in desk.kinds()


def test_no_exit_on_stale_quotes(desk):
    desk.engine.submit(desk.stock())
    desk.market("SPY", "560.00", "560.10")
    desk.now += timedelta(minutes=5)
    desk.engine.tick()
    assert desk.broker.positions() == {"SPY": 16}
    assert desk.kinds().count("alert") == 1
    desk.engine.tick()
    assert desk.kinds().count("alert") == 1


def test_order_that_arrived_despite_an_error_is_found(desk):
    real = desk.broker.submit

    def arrives_then_fails(order):
        real(order)
        raise TimeoutError

    desk.broker.submit = arrives_then_fails
    desk.engine.submit(desk.stock())
    desk.broker.submit = real
    assert "order_unknown" in desk.kinds()
    desk.engine.tick()
    assert desk.store.open_trades()[0].open_qty == 16


def test_order_that_never_arrived_is_given_up_later(desk):
    real = desk.broker.submit

    def fails(order):
        raise TimeoutError

    desk.broker.submit = fails
    desk.engine.submit(desk.stock())
    desk.broker.submit = real
    # Until it is known to be lost, it still uses up its room.
    assert not desk.engine.submit(desk.stock()).approved
    desk.wait(minutes=6)
    desk.engine.tick()
    assert desk.engine.submit(desk.stock()).approved


def test_simultaneous_proposals_cannot_share_the_same_room(desk):
    desk.broker.max_fill = None
    proposals = [desk.stock() for _ in range(6)]
    engines = [
        Engine(desk.broker, Store(desk.path), clock=desk.clock)
        for _ in proposals
    ]
    results = []
    threads = [
        threading.Thread(
            target=lambda e=e, p=p: results.append(e.submit(p))
        )
        for e, p in zip(engines, proposals)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(d.approved for d in results) == 1


def test_journal_cannot_be_rewritten(desk):
    desk.engine.submit(desk.stock())
    for sql in "DELETE FROM journal", "UPDATE journal SET kind = 'x'":
        with pytest.raises(sqlite3.IntegrityError):
            desk.store._db.execute(sql)


def test_engine_does_not_load_the_agent_framework():
    code = (
        "import sys, autohedge.engine; "
        "sys.exit('swarms' in sys.modules)"
    )
    assert (
        subprocess.run([sys.executable, "-c", code]).returncode == 0
    )
