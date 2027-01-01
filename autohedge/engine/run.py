"""
Runs the engine on an Alpaca paper account.

    python -m autohedge.engine.run            work through market hours
    python -m autohedge.engine.run --strategy options
    python -m autohedge.engine.run status     what is held, and any halt
    python -m autohedge.engine.run halt       close everything and stop
    python -m autohedge.engine.run resume     allow trading again
"""

import argparse
import time
from datetime import datetime, timezone
from datetime import time as clock_time
from pathlib import Path
from typing import Callable, Protocol

from loguru import logger

from autohedge.engine.alpaca import AlpacaPaper
from autohedge.engine.broker import Broker
from autohedge.engine.calendar import NEW_YORK
from autohedge.engine.engine import Engine
from autohedge.engine.spreads import SpreadStrategy
from autohedge.engine.store import Store
from autohedge.engine.trend import TrendStrategy

DEFAULT_DB = Path.home() / ".autohedge" / "paper.db"
SECONDS_BETWEEN_PASSES = 60
MINUTES_BETWEEN_STRATEGY_RUNS = 15
# Prices are jumpy just after the open and just before the close.
STRATEGY_HOURS = clock_time(10), clock_time(15, 30)


STRATEGIES = {"funds": TrendStrategy, "options": SpreadStrategy}


class Strategy(Protocol):
    def run(self, engine: Engine, now: datetime) -> None: ...


class Runner:
    def __init__(
        self, broker: Broker, engine: Engine, strategy: Strategy
    ):
        self._broker = broker
        self._engine = engine
        self._strategy = strategy
        self._was_open = False
        self._last_slot: tuple | None = None

    def run_once(self, now: datetime) -> None:
        """One pass. An error is logged and the next pass tries again."""
        try:
            is_open = self._broker.is_market_open()
            if is_open or self._was_open:
                # The extra pass after the close picks up expired orders.
                self._engine.tick()
            if self._was_open and not is_open:
                self._engine.log_day_end()
            self._was_open = is_open
            if is_open:
                self._run_strategy(now.astimezone(NEW_YORK))
        except Exception:
            logger.exception("This pass failed; trying again shortly")

    def _run_strategy(self, now: datetime) -> None:
        slot = (
            now.date(),
            now.hour,
            now.minute // MINUTES_BETWEEN_STRATEGY_RUNS,
        )
        first, last = STRATEGY_HOURS
        if slot == self._last_slot or not first <= now.time() < last:
            return
        self._strategy.run(self._engine, now)
        self._last_slot = slot


def _print_status(engine: Engine) -> None:
    status = engine.status()
    print(f"Equity:  ${status.account.equity:,.2f}")
    print(f"Cash:    ${status.account.cash:,.2f}")
    print(f"Halted:  {status.halt_reason or 'no'}")
    print(
        "Records match the broker:"
        f" {'yes' if status.reconciled else 'NO'}"
    )
    for trade in status.trades:
        held = ", ".join(
            f"{qty} {symbol}"
            for symbol, qty in trade.holdings.items()
        )
        print(
            f"  {trade.id}: {held or 'order waiting'}, "
            f"stop {trade.proposal.stop_price}"
        )


def main(
    argv: list[str] | None = None,
    connect: Callable[[], AlpacaPaper] = AlpacaPaper.from_env,
) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m autohedge.engine.run",
        description=(
            "Run the trading engine on an Alpaca paper account."
        ),
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="start",
        choices=["start", "status", "halt", "resume"],
    )
    parser.add_argument(
        "--strategy",
        choices=STRATEGIES,
        default="funds",
        help="what to trade (default: funds)",
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args(argv)

    broker = connect()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    engine = Engine(broker, Store(args.db))
    if args.command == "halt":
        engine.halt("stopped by hand")
        print(
            "Trading is halted. Positions close while the market is"
            " open"
        )
        print("and the runner is running.")
    elif args.command == "resume":
        engine.resume()
        print("Trading can start again.")
    elif args.command == "status":
        _print_status(engine)
    else:
        runner = Runner(
            broker, engine, STRATEGIES[args.strategy](broker)
        )
        logger.info("Paper trading. Press Ctrl+C to stop.")
        try:
            while True:
                runner.run_once(datetime.now(timezone.utc))
                time.sleep(SECONDS_BETWEEN_PASSES)
        except KeyboardInterrupt:
            logger.info(
                "Stopped. Open positions are not being watched."
            )


if __name__ == "__main__":
    main()
