"""A short simulated session. Run with: python -m autohedge.engine.demo"""

from datetime import datetime, timedelta
from decimal import Decimal
from tempfile import TemporaryDirectory

from loguru import logger

from autohedge.engine import Engine, SimBroker, Store
from autohedge.engine.calendar import NEW_YORK


def main() -> None:
    logger.disable("autohedge")
    # Made-up prices on a fixed trading day, so every run is the same.
    now = datetime(2027, 1, 5, 10, tzinfo=NEW_YORK)
    broker = SimBroker(Decimal(100000), lambda: now)
    call, higher_call = "SPY270319C00600000", "SPY270319C00610000"
    broker.set_quote("SPY", "599.90", "600.00")
    broker.set_quote(call, "9.90", "10.00")
    broker.set_quote(higher_call, "5.00", "5.10")

    def option(side: str, strike: int) -> dict:
        return {
            "kind": "option",
            "side": side,
            "underlying": "SPY",
            "right": "call",
            "strike": strike,
            "expiry": "2027-03-19",
        }

    stock = {"kind": "stock", "side": "buy", "underlying": "SPY"}
    ideas = {
        "Buy SPY, stop at 570": ([stock], "600.00", "570.00"),
        "Buy more SPY": ([stock], "600.00", "570.00"),
        "Buy a call spread": (
            [option("buy", 600), option("sell", 610)],
            "5.00",
            None,
        ),
        "Sell an uncovered call": (
            [option("sell", 600)],
            "-9.90",
            None,
        ),
    }

    with TemporaryDirectory() as folder:
        store = Store(f"{folder}/demo.db")
        engine = Engine(broker, store, clock=lambda: now)
        print("Account: $100,000 of simulated money\n")
        for n, (name, (legs, price, stop)) in enumerate(
            ideas.items()
        ):
            decision = engine.submit({
                "id": f"demo-{n}",
                "legs": legs,
                "limit_price": price,
                "stop_price": stop,
                "valid_until": now + timedelta(hours=1),
                "reason": name,
            })
            if decision.approved:
                print(
                    f"APPROVED  {name}: quantity {decision.qty}, "
                    f"planned loss at most ${decision.max_loss:,.0f}"
                )
            else:
                print(
                    f"REFUSED   {name}:"
                    f" {'; '.join(decision.refusals)}"
                )

        print("\nSPY falls to 565")
        broker.set_quote("SPY", "565.00", "565.10")
        engine.tick()
        engine.tick()
        for row in store.journal():
            if row["kind"] == "trade_finished":
                print(
                    f"CLOSED    {row['trade_id']}: {row['reason']}, "
                    f"result ${Decimal(row['realized_pnl']):,.2f}"
                )
        print(f"Still held: {broker.positions()}")
        store.close()


if __name__ == "__main__":
    main()
