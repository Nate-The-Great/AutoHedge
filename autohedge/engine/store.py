"""
The engine's records, in one SQLite file: trades, their orders, halt state,
and a journal that can only be added to.
"""

import json
import sqlite3
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from autohedge.engine.models import (
    Decision,
    Order,
    OrderState,
    OrderStatus,
    Proposal,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    trade_id TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS journal_trade ON journal (trade_id);
CREATE TRIGGER IF NOT EXISTS journal_no_update BEFORE UPDATE ON journal
    BEGIN SELECT RAISE(ABORT, 'the journal is append-only'); END;
CREATE TRIGGER IF NOT EXISTS journal_no_delete BEFORE DELETE ON journal
    BEGIN SELECT RAISE(ABORT, 'the journal is append-only'); END;
CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY,
    proposal TEXT NOT NULL,
    decision TEXT NOT NULL,
    closing_reason TEXT,
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS orders (
    client_id TEXT PRIMARY KEY,
    trade_id TEXT NOT NULL REFERENCES trades (id),
    purpose TEXT NOT NULL CHECK (purpose IN ('entry', 'exit')),
    created_at TEXT NOT NULL,
    spec TEXT NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exercises (
    trade_id TEXT NOT NULL REFERENCES trades (id),
    at TEXT NOT NULL,
    changes TEXT NOT NULL,
    cash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@dataclass(frozen=True)
class StoredOrder:
    trade_id: str
    purpose: str
    created_at: datetime
    spec: Order
    state: OrderState

    @property
    def live(self) -> bool:
        return not self.state.status.done

    @property
    def unfilled(self) -> int:
        return (
            self.spec.qty - self.state.filled_qty if self.live else 0
        )


@dataclass(frozen=True)
class Exercise:
    """Options that left the account by assignment, exercise or expiry."""

    changes: dict[str, int]  # change in the quantity held, by symbol
    cash: Decimal


@dataclass(frozen=True)
class Trade:
    id: str
    proposal: Proposal
    decision: Decision
    closing_reason: str | None
    orders: tuple[StoredOrder, ...]
    exercises: tuple[Exercise, ...] = ()

    @property
    def entry(self) -> StoredOrder:
        return next(o for o in self.orders if o.purpose == "entry")

    @property
    def exits(self) -> tuple[StoredOrder, ...]:
        return tuple(o for o in self.orders if o.purpose == "exit")

    @property
    def holdings(self) -> dict[str, int]:
        """Signed quantity held for this trade, by symbol."""
        held: Counter[str] = Counter()
        for o in self.orders:
            for leg in o.spec.legs:
                held[leg.symbol] += leg.side.sign * o.state.filled_qty
        for e in self.exercises:
            held.update(e.changes)
        return {symbol: qty for symbol, qty in held.items() if qty}

    @property
    def open_qty(self) -> int:
        """Shares or contracts of the original position still held."""
        held = self.holdings
        return max(
            abs(held.get(leg.symbol, 0)) for leg in self.proposal.legs
        )

    @property
    def finished(self) -> bool:
        return not self.holdings and not any(
            o.live for o in self.orders
        )

    @property
    def realized_pnl(self) -> Decimal:
        """Cash in minus cash out. Final once the trade is finished."""
        return sum(
            (
                -o.state.avg_price
                * o.state.filled_qty
                * o.spec.multiplier
                for o in self.orders
            ),
            sum((e.cash for e in self.exercises), Decimal(0)),
        )


class Store:
    def __init__(self, path: Path | str):
        self._lock = threading.RLock()
        self._depth = 0
        self._db = sqlite3.connect(
            str(path),
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Exclusive across threads and processes. Nested uses join in."""
        with self._lock:
            if self._depth == 0:
                self._db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self._db.execute("ROLLBACK")
                raise
            self._depth -= 1
            if self._depth == 0:
                self._db.execute("COMMIT")

    # Journal

    def log(
        self,
        at: datetime,
        kind: str,
        trade_id: str | None = None,
        **data: Any,
    ) -> None:
        with self.transaction():
            self._db.execute(
                "INSERT INTO journal (at, kind, trade_id, data) "
                "VALUES (?, ?, ?, ?)",
                (
                    at.isoformat(),
                    kind,
                    trade_id,
                    json.dumps(data, default=str),
                ),
            )

    def journal(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT at, kind, trade_id, data FROM journal ORDER"
                " BY id"
            ).fetchall()
        return [
            {
                "at": at,
                "kind": kind,
                "trade_id": trade_id,
                **json.loads(data),
            }
            for at, kind, trade_id, data in rows
        ]

    def seen(self, trade_id: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM journal WHERE trade_id = ? LIMIT 1",
                (trade_id,),
            ).fetchone()
        return row is not None

    def last_exit(self, id_prefix: str) -> datetime | None:
        with self._lock:
            rows = self._db.execute(
                "SELECT at, data FROM journal "
                "WHERE kind = 'trade_finished' "
                "AND substr(trade_id, 1, ?) = ? ORDER BY id DESC",
                (len(id_prefix), id_prefix),
            ).fetchall()
        for at, data in rows:
            if json.loads(data)["filled"]:
                return datetime.fromisoformat(at)
        return None

    # Trades and orders

    def add_trade(
        self, proposal: Proposal, decision: Decision
    ) -> None:
        with self.transaction():
            self._db.execute(
                "INSERT INTO trades (id, proposal, decision) "
                "VALUES (?, ?, ?)",
                (
                    proposal.id,
                    proposal.model_dump_json(),
                    decision.model_dump_json(),
                ),
            )

    def add_order(
        self, trade_id: str, purpose: str, at: datetime, order: Order
    ) -> None:
        state = OrderState(
            client_id=order.client_id, status=OrderStatus.SUBMITTING
        )
        with self.transaction():
            self._db.execute(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)",
                (
                    order.client_id,
                    trade_id,
                    purpose,
                    at.isoformat(),
                    order.model_dump_json(),
                    state.model_dump_json(),
                ),
            )

    def update_order(self, state: OrderState) -> None:
        with self.transaction():
            self._db.execute(
                "UPDATE orders SET state = ? WHERE client_id = ?",
                (state.model_dump_json(), state.client_id),
            )

    def add_exercise(
        self, trade_id: str, at: datetime, exercise: Exercise
    ) -> None:
        with self.transaction():
            self._db.execute(
                "INSERT INTO exercises VALUES (?, ?, ?, ?)",
                (
                    trade_id,
                    at.isoformat(),
                    json.dumps(exercise.changes),
                    str(exercise.cash),
                ),
            )

    def set_closing(self, trade_id: str, reason: str) -> None:
        with self.transaction():
            self._db.execute(
                "UPDATE trades SET closing_reason = ? WHERE id = ?",
                (reason, trade_id),
            )

    def set_closed(self, trade_id: str) -> None:
        with self.transaction():
            self._db.execute(
                "UPDATE trades SET closed = 1 WHERE id = ?",
                (trade_id,),
            )

    def open_trades(self) -> list[Trade]:
        with self._lock:
            trades = self._db.execute(
                "SELECT id, proposal, decision, closing_reason "
                "FROM trades WHERE closed = 0 ORDER BY rowid"
            ).fetchall()
            orders: dict[str, list[StoredOrder]] = {}
            for row in self._db.execute(
                "SELECT o.trade_id, o.purpose, o.created_at, o.spec,"
                " o.state FROM orders o JOIN trades t ON t.id ="
                " o.trade_id WHERE t.closed = 0 ORDER BY o.rowid"
            ):
                orders.setdefault(row[0], []).append(
                    StoredOrder(
                        trade_id=row[0],
                        purpose=row[1],
                        created_at=datetime.fromisoformat(row[2]),
                        spec=Order.model_validate_json(row[3]),
                        state=OrderState.model_validate_json(row[4]),
                    )
                )
            exercises: dict[str, list[Exercise]] = {}
            for trade_id, changes, cash in self._db.execute(
                "SELECT e.trade_id, e.changes, e.cash FROM exercises"
                " e JOIN trades t ON t.id = e.trade_id WHERE"
                " t.closed = 0"
            ):
                exercises.setdefault(trade_id, []).append(
                    Exercise(json.loads(changes), Decimal(cash))
                )
        return [
            Trade(
                id=trade_id,
                proposal=Proposal.model_validate_json(proposal),
                decision=Decision.model_validate_json(decision),
                closing_reason=reason,
                orders=tuple(orders[trade_id]),
                exercises=tuple(exercises.get(trade_id, ())),
            )
            for trade_id, proposal, decision, reason in trades
        ]

    # Small pieces of state that must survive a restart

    def get(self, key: str) -> Any:
        with self._lock:
            row = self._db.execute(
                "SELECT value FROM state WHERE key = ?", (key,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key: str, value: Any) -> None:
        with self.transaction():
            self._db.execute(
                "INSERT INTO state VALUES (?, ?) ON CONFLICT (key) "
                "DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, default=str)),
            )
