"""
Runs trades from proposal to close. This is the only code that talks to the
broker: agents hand in proposals and never hold a broker connection.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping

from loguru import logger
from pydantic import ValidationError

from autohedge.engine.broker import Broker
from autohedge.engine.calendar import trading_date, trading_days_until
from autohedge.engine.exercise import explain
from autohedge.engine.gate import (
    Context,
    daily_loss_hit,
    drawdown_hit,
    evaluate,
)
from autohedge.engine.limits import RiskLimits
from autohedge.engine.models import (
    CENT,
    ZERO,
    Account,
    Decision,
    Leg,
    Order,
    OrderStatus,
    Proposal,
    Quote,
    Side,
    StockLeg,
    age_seconds,
    market_price,
    mid_value,
    reverse,
)
from autohedge.engine.store import Store, StoredOrder, Trade

# How long an order may be missing at the broker before it counts as lost.
LOST_ORDER_AFTER = timedelta(minutes=5)


@dataclass(frozen=True)
class Status:
    account: Account
    trades: tuple[Trade, ...]
    halt_reason: str | None
    reconciled: bool


class Engine:
    def __init__(
        self,
        broker: Broker,
        store: Store,
        limits: RiskLimits | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(
            timezone.utc
        ),
    ):
        self._broker = broker
        self._store = store
        self._limits = limits or RiskLimits.load()
        self._clock = clock

    # What agents may call

    def submit(
        self, proposal: Proposal | Mapping[str, Any]
    ) -> Decision:
        """Judge a proposal and, if it passes, place the entry order."""
        now = self._clock()
        try:
            if not isinstance(proposal, Proposal):
                proposal = Proposal.model_validate(proposal)
        except ValidationError as e:
            problems = tuple(
                f"{'.'.join(map(str, x['loc'])) or 'proposal'}:"
                f" {x['msg']}"
                for x in e.errors()
            )
            self._store.log(
                now,
                "proposal_dropped",
                raw=str(proposal)[:4000],
                problems=problems,
            )
            return Decision(approved=False, refusals=problems)

        # The decision and its order record are one locked step, so two
        # proposals arriving together cannot both use the same room.
        with self._store.transaction():
            self._sync_orders(now)
            context = self._context(proposal, now)
            decision = evaluate(proposal, context, self._limits)
            self._store.log(
                now,
                (
                    "proposal_approved"
                    if decision.approved
                    else "proposal_refused"
                ),
                proposal.id,
                proposal=proposal.model_dump(mode="json"),
                decision=decision.model_dump(mode="json"),
                equity=context.account.equity,
                quotes={
                    k: v.model_dump(mode="json")
                    for k, v in context.quotes.items()
                },
            )
            if not decision.approved:
                return decision
            order = Order(
                client_id=f"{proposal.id}-entry",
                legs=proposal.legs,
                qty=decision.qty,
                limit_price=proposal.limit_price,
            )
            self._store.add_trade(proposal, decision)
            self._store.add_order(proposal.id, "entry", now, order)
        self._send(order, proposal.id)
        return decision

    def open_trades(self) -> list[Trade]:
        return self._store.open_trades()

    def last_exit(self, id_prefix: str) -> datetime | None:
        """When a trade that really held something last ended."""
        return self._store.last_exit(id_prefix)

    # What the scheduler calls

    def tick(self) -> None:
        """
        One pass of the position monitor. Call it every minute or so while
        the market is open. It needs no language model.
        """
        now = self._clock()
        self._sync_orders(now)
        account = self._broker.account()
        self._check_drawdown(account, now)
        self._is_reconciled(now)
        halt = self._store.get("halt")
        stop_entries = bool(halt) or daily_loss_hit(
            account, self._limits
        )

        for trade in self._store.open_trades():
            if trade.entry.live and (
                stop_entries
                or trade.closing_reason
                or trade.proposal.valid_until <= now
            ):
                self._cancel(trade.entry, now)

        if self._broker.is_market_open():
            for trade in self._store.open_trades():
                self._manage(trade, halt, now)
        self._is_reconciled(now)

    def log_day_end(self) -> None:
        """Journal the day's result, and whether the records still match."""
        status = self.status()
        self._store.log(
            self._clock(),
            "day_end",
            equity=status.account.equity,
            reconciled=status.reconciled,
            positions=self._broker.positions(),
        )

    # What a person calls

    def status(self) -> Status:
        now = self._clock()
        self._sync_orders(now)
        halt = self._store.get("halt")
        return Status(
            account=self._broker.account(),
            trades=tuple(self._store.open_trades()),
            halt_reason=halt["reason"] if halt else None,
            reconciled=self._is_reconciled(now),
        )

    def halt(self, reason: str, close_positions: bool = True) -> None:
        """The kill switch. Takes effect now and survives a restart."""
        now = self._clock()
        self._store.put(
            "halt",
            {"reason": reason, "close_positions": close_positions},
        )
        self._store.log(
            now,
            "halted",
            reason=reason,
            close_positions=close_positions,
        )
        self.tick()

    def resume(self) -> None:
        """Lift a halt and measure drawdown from today's equity."""
        equity = self._broker.account().equity
        with self._store.transaction():
            self._store.put("halt", None)
            self._store.put("peak_equity", equity)
            self._store.log(self._clock(), "resumed", equity=equity)

    def close(self, trade_id: str, reason: str) -> None:
        """Close one trade at the next tick."""
        if trade_id not in {t.id for t in self._store.open_trades()}:
            raise KeyError(f"no open trade {trade_id}")
        self._start_closing(trade_id, reason, self._clock())

    # Facts for the gate

    def _context(self, p: Proposal, now: datetime) -> Context:
        account = self._broker.account()
        self._check_drawdown(account, now)
        trades = self._store.open_trades()
        symbols = {leg.symbol for leg in p.legs}
        quotes = self._broker.quotes(symbols)

        options_risk = reserved = ZERO
        stocks: dict[str, Decimal] = {}
        for t in trades:
            pending = t.entry.unfilled
            reserved += pending * t.decision.unit_cash
            if t.proposal.is_option:
                options_risk += (
                    pending + t.open_qty
                ) * t.decision.unit_loss
                if t.decision.strategy.endswith("credit_spread"):
                    reserved += t.open_qty * t.decision.unit_cash
            else:
                symbol = t.proposal.legs[0].symbol
                price = t.proposal.limit_price
                if symbol in quotes:
                    price = max(price, quotes[symbol].ask)
                stocks[symbol] = (
                    stocks.get(symbol, ZERO)
                    + (pending + t.open_qty) * price
                )
        halt = self._store.get("halt")
        return Context(
            now=now,
            market_open=self._broker.is_market_open(),
            account=account,
            peak_equity=Decimal(self._store.get("peak_equity")),
            quotes=quotes,
            halt_reason=halt["reason"] if halt else None,
            reconciled=self._is_reconciled(now),
            already_seen=self._store.seen(p.id),
            open_options_risk=options_risk,
            reserved_cash=reserved,
            stock_exposure=stocks,
        )

    def _check_drawdown(
        self, account: Account, now: datetime
    ) -> None:
        """Track the peak, and halt for good once the drop is too large."""
        stored = self._store.get("peak_equity")
        peak = max(
            Decimal(stored) if stored else ZERO, account.equity
        )
        self._store.put("peak_equity", peak)
        halt = self._store.get("halt")
        if drawdown_hit(account, peak, self._limits) and not (
            halt and halt["close_positions"]
        ):
            reason = (
                f"equity {account.equity:.2f} is down too far "
                f"from its peak of {peak:.2f}"
            )
            self._store.put(
                "halt", {"reason": reason, "close_positions": True}
            )
            self._store.log(
                now, "halted", reason=reason, close_positions=True
            )

    def _is_reconciled(self, now: datetime) -> bool:
        """Do the broker's positions match what the engine thinks it holds?"""
        ours = self._expected_positions()
        theirs = self._broker.positions()
        if ours != theirs and self._record_exercises(
            ours, theirs, now
        ):
            ours = self._expected_positions()
        if ours == theirs:
            self._alert("positions", None, now)
            return True
        self._alert(
            "positions",
            f"broker holds {theirs}, the engine expects {ours}",
            now,
        )
        return False

    def _expected_positions(self) -> dict[str, int]:
        total: Counter[str] = Counter()
        for t in self._store.open_trades():
            total.update(t.holdings)
        return {symbol: qty for symbol, qty in total.items() if qty}

    def _record_exercises(
        self,
        ours: dict[str, int],
        theirs: dict[str, int],
        now: datetime,
    ) -> bool:
        """Record assignments and expiries, and close what they leave."""
        difference = Counter(theirs)
        difference.subtract(ours)
        found = False
        with self._store.transaction():
            for trade in self._store.open_trades():
                if not trade.proposal.is_option:
                    continue
                underlying = trade.proposal.legs[0].underlying
                exercise = explain(
                    trade,
                    difference,
                    trading_date(now),
                    self._broker.quotes([underlying]).get(underlying),
                )
                if exercise is None:
                    continue
                found = True
                difference.subtract(exercise.changes)
                self._store.add_exercise(trade.id, now, exercise)
                self._store.log(
                    now,
                    "options_exercised_or_expired",
                    trade.id,
                    changes=exercise.changes,
                    cash=exercise.cash,
                )
                if not trade.closing_reason:
                    self._start_closing(
                        trade.id, "options exercised or expired", now
                    )
        return found

    # Orders

    def _send(self, order: Order, trade_id: str) -> None:
        now = self._clock()
        try:
            state = self._broker.submit(order)
        except Exception as e:
            # It may or may not have arrived. Never send it again: it keeps
            # counting against the limits until _sync_orders finds out.
            logger.error(
                "Order {} outcome unknown: {}", order.client_id, e
            )
            self._store.log(
                now,
                "order_unknown",
                trade_id,
                client_id=order.client_id,
                error=str(e),
            )
            return
        with self._store.transaction():
            self._store.update_order(state)
            self._store.log(
                now,
                "order_sent",
                trade_id,
                order=order.model_dump(mode="json"),
                state=state.model_dump(mode="json"),
            )

    def _sync_orders(self, now: datetime) -> None:
        with self._store.transaction():
            for trade in self._store.open_trades():
                for order in trade.orders:
                    if order.live:
                        self._sync_order(order, now)
            for trade in self._store.open_trades():
                if trade.finished:
                    self._store.set_closed(trade.id)
                    self._store.log(
                        now,
                        "trade_finished",
                        trade.id,
                        filled=trade.entry.state.filled_qty,
                        reason=trade.closing_reason,
                        realized_pnl=trade.realized_pnl,
                    )

    def _sync_order(self, order: StoredOrder, now: datetime) -> None:
        state = self._broker.order(order.spec.client_id)
        if state is None:
            if (
                order.state.status is not OrderStatus.SUBMITTING
                or now - order.created_at < LOST_ORDER_AFTER
            ):
                return
            state = order.state.model_copy(
                update={"status": OrderStatus.REJECTED}
            )
        if state != order.state:
            self._store.update_order(state)
            self._store.log(
                now,
                "order_update",
                order.trade_id,
                state=state.model_dump(mode="json"),
            )

    def _cancel(self, order: StoredOrder, now: datetime) -> None:
        try:
            self._broker.cancel(order.spec.client_id)
        except Exception as e:
            logger.error(
                "Cancel {} failed: {}", order.spec.client_id, e
            )
        self._sync_order(order, now)

    # Exits

    def _manage(
        self, trade: Trade, halt: dict | None, now: datetime
    ) -> None:
        if not trade.holdings and not any(
            o.live for o in trade.exits
        ):
            return
        p = trade.proposal
        quotes = {
            k: q
            for k, q in self._broker.quotes(
                {leg.symbol for leg in p.legs} | set(trade.holdings)
            ).items()
            if abs(age_seconds(q, now))
            <= self._limits.max_quote_age_seconds
        }
        # After an exercise only what is left needs a price.
        value = mid_value(
            self._what_to_close(trade) if trade.exercises else p.legs,
            quotes,
        )
        self._alert(
            f"quotes:{trade.id}",
            (
                "no fresh quotes for an open trade"
                if value is None
                else None
            ),
            now,
            trade.id,
        )
        if not trade.closing_reason:
            reason = self._exit_reason(trade, value, halt, now)
            if not reason:
                return
            self._start_closing(trade.id, reason, now)
        if value is None or trade.entry.live:
            return  # tried again next tick
        self._work_exit(trade, quotes, now)

    def _exit_reason(
        self,
        trade: Trade,
        value: Decimal | None,
        halt: dict | None,
        now: datetime,
    ) -> str | None:
        p = trade.proposal
        if halt and halt["close_positions"]:
            return f"halted: {halt['reason']}"
        if p.is_option and (
            trading_days_until(trading_date(now), p.legs[0].expiry)
            <= self._limits.close_options_days_before_expiry
        ):
            return "close to expiry"
        if value is None:
            return None
        if p.stop_price is not None and value <= p.stop_price:
            return "stop price reached"
        if p.target_price is not None and value >= p.target_price:
            return "target price reached"
        return None

    def _start_closing(
        self, trade_id: str, reason: str, now: datetime
    ) -> None:
        with self._store.transaction():
            self._store.set_closing(trade_id, reason)
            self._store.log(now, "closing", trade_id, reason=reason)

    def _work_exit(
        self, trade: Trade, quotes: dict[str, Quote], now: datetime
    ) -> None:
        legs = self._what_to_close(trade)
        for order in trade.exits:
            if not order.live:
                continue
            if (
                order.spec.legs == legs
                and order.spec.limit_price
                >= self._exit_price(trade.proposal, legs, quotes)
            ):
                return  # still priced to fill
            self._cancel(order, now)

        with self._store.transaction():
            # Read again: the cancelled order may have filled in part.
            trade = next(
                t
                for t in self._store.open_trades()
                if t.id == trade.id
            )
            if not trade.holdings or any(o.live for o in trade.exits):
                return
            legs = self._what_to_close(trade)
            # Never close more than the broker says is there, which would
            # open a new position in the other direction.
            ours, theirs = trade.holdings, self._broker.positions()
            qty = min(
                min(
                    -leg.side.sign * ours.get(leg.symbol, 0),
                    -leg.side.sign * theirs.get(leg.symbol, 0),
                )
                for leg in legs
            )
            if qty <= 0:
                return
            order = Order(
                client_id=f"{trade.id}-exit-{len(trade.exits) + 1}",
                legs=legs,
                qty=qty,
                limit_price=self._exit_price(
                    trade.proposal, legs, quotes
                ),
                closing=True,
            )
            self._store.add_order(trade.id, "exit", now, order)
        self._send(order, trade.id)

    @staticmethod
    def _what_to_close(trade: Trade) -> tuple[Leg, ...]:
        """
        The legs of the next closing order. After an exercise the shares go
        first: until then, any option still held limits the loss on them.
        """
        everything = reverse(trade.proposal.legs)
        if not trade.exercises:
            return everything
        underlying = trade.proposal.legs[0].underlying
        held = trade.holdings
        if shares := held.get(underlying):
            side = Side.SELL if shares > 0 else Side.BUY
            return (StockLeg(side=side, underlying=underlying),)
        left = tuple(x for x in everything if x.symbol in held)
        return left or everything

    @staticmethod
    def _exit_price(
        p: Proposal, legs: tuple[Leg, ...], quotes: dict[str, Quote]
    ) -> Decimal:
        """Price to close now, kept within what the position can be worth."""
        price = market_price(legs, quotes)
        if len(legs) == 1:
            if legs[0].side is Side.BUY:
                return price
            return min(price, -CENT)
        if p.limit_price > 0:
            return min(price, -CENT)
        width = abs(p.legs[0].strike - p.legs[1].strike)
        return min(max(price, CENT), width)

    # Alerts

    def _alert(
        self,
        key: str,
        message: str | None,
        now: datetime,
        trade_id: str | None = None,
    ) -> None:
        """Journal a problem when it starts or changes, not every tick."""
        key = f"alert:{key}"
        if self._store.get(key) == message:
            return
        self._store.put(key, message)
        if message:
            logger.warning(message)
            self._store.log(now, "alert", trade_id, message=message)
