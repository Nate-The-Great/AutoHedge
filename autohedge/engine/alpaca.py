"""
Alpaca paper trading. The paper address is fixed on purpose: this module
cannot reach a live account, whatever keys it is given.

Stocks and ETFs only for now. Option symbols get no quotes here, so the risk
gate refuses option proposals.
"""

import json
import os
import re
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any, Iterable

import httpx
from loguru import logger

from autohedge.engine.models import (
    CENT,
    ZERO,
    Account,
    Order,
    OrderState,
    OrderStatus,
    Quote,
)

PAPER_URL = "https://paper-api.alpaca.markets/v2"
DATA_URL = "https://data.alpaca.markets/v2"

_STOCK = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")

# Any status not listed is treated as still open, which is the safe guess.
_FINAL = {
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "expired": OrderStatus.CANCELLED,
    "replaced": OrderStatus.CANCELLED,
    "rejected": OrderStatus.REJECTED,
}
# Alpaca looked at the order and said no. Other errors leave it unknown.
_REFUSED = {400, 403, 422}


class AlpacaPaper:
    def __init__(
        self,
        key_id: str,
        secret_key: str,
        transport: httpx.BaseTransport | None = None,
    ):
        self._http = httpx.Client(
            headers={
                "APCA-API-KEY-ID": key_id,
                "APCA-API-SECRET-KEY": secret_key,
            },
            timeout=10,
            transport=transport,
        )

    @classmethod
    def from_env(cls) -> "AlpacaPaper":
        names = "ALPACA_PAPER_KEY_ID", "ALPACA_PAPER_SECRET_KEY"
        missing = [n for n in names if not os.getenv(n)]
        if missing:
            raise SystemExit(
                f"Set {' and '.join(missing)} in .env first."
            )
        return cls(*(os.environ[n] for n in names))

    # Broker interface

    def is_market_open(self) -> bool:
        return self._get(f"{PAPER_URL}/clock")["is_open"]

    def account(self) -> Account:
        raw = self._get(f"{PAPER_URL}/account")
        account = Account(
            equity=Decimal(raw["equity"]),
            cash=Decimal(raw["cash"]),
            last_equity=Decimal(raw["last_equity"]),
        )
        if account.equity <= 0:
            # Acting on a bad reading would trip the drawdown halt and sell
            # everything, so fail this pass and look again on the next.
            raise RuntimeError(
                f"Alpaca reported equity of {account.equity}"
            )
        return account

    def positions(self) -> dict[str, int]:
        # Rounding away from zero keeps a stray fraction of a share visible.
        return {
            p["symbol"]: int(
                Decimal(p["qty"]).to_integral_value(ROUND_UP)
            )
            for p in self._get(f"{PAPER_URL}/positions")
        }

    def quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        stocks = sorted(s for s in symbols if _STOCK.match(s))
        if not stocks:
            return {}
        raw = self._get(
            f"{DATA_URL}/stocks/quotes/latest",
            symbols=",".join(stocks),
            feed="iex",
        )
        # Orders are priced in whole cents, so round against ourselves.
        return {
            symbol: Quote(
                bid=Decimal(q["bp"]).quantize(CENT, ROUND_DOWN),
                ask=Decimal(q["ap"]).quantize(CENT, ROUND_UP),
                at=_timestamp(q["t"]),
            )
            for symbol, q in raw["quotes"].items()
        }

    def submit(self, order: Order) -> OrderState:
        [leg] = order.legs
        if leg.kind != "stock":
            raise ValueError("options are not supported here yet")
        response = self._http.post(
            f"{PAPER_URL}/orders",
            json={
                "symbol": leg.symbol,
                "side": leg.side.value,
                "qty": str(order.qty),
                "type": "limit",
                "limit_price": str(abs(order.limit_price)),
                "time_in_force": "day",
                "client_order_id": order.client_id,
            },
        )
        if response.status_code in _REFUSED:
            # A repeated client_order_id is also refused, in which case the
            # first order is the one that counts.
            existing = self.order(order.client_id)
            if existing:
                return existing
            logger.warning(
                "Alpaca refused {}: {}",
                order.client_id,
                response.text,
            )
            return OrderState(
                client_id=order.client_id, status=OrderStatus.REJECTED
            )
        return _order_state(_parse(response))

    def order(self, client_id: str) -> OrderState | None:
        raw = self._find(client_id)
        return _order_state(raw) if raw else None

    def cancel(self, client_id: str) -> None:
        raw = self._find(client_id)
        if raw is None or raw["status"] in _FINAL:
            return
        response = self._http.delete(
            f"{PAPER_URL}/orders/{raw['id']}"
        )
        if (
            response.status_code != 422
        ):  # 422: it finished in the meantime
            response.raise_for_status()

    # Data for strategies

    def daily_closes(
        self, symbols: Iterable[str], start: date, end: date
    ) -> dict[str, dict[date, Decimal]]:
        """
        Closing prices from all US exchanges, adjusted for splits and
        dividends. The free plan allows this for data over 15 minutes old,
        so ``end`` should be an earlier day.
        """
        params = {
            "symbols": ",".join(symbols),
            "timeframe": "1Day",
            "start": start.isoformat(),
            "end": (end + timedelta(days=1)).isoformat(),
            "adjustment": "all",
            "feed": "sip",
            "limit": "10000",
        }
        closes: dict[str, dict[date, Decimal]] = {}
        while True:
            raw = self._get(f"{DATA_URL}/stocks/bars", **params)
            for symbol, bars in (raw["bars"] or {}).items():
                for bar in bars:
                    # A daily bar is stamped midnight New York time, which
                    # is the same date in UTC.
                    day = _timestamp(bar["t"]).date()
                    if day <= end:
                        closes.setdefault(symbol, {})[day] = Decimal(
                            bar["c"]
                        )
            if not raw.get("next_page_token"):
                return closes
            params["page_token"] = raw["next_page_token"]

    # Requests

    def _get(self, url: str, **params: str) -> Any:
        return _parse(self._http.get(url, params=params))

    def _find(self, client_id: str) -> dict[str, Any] | None:
        response = self._http.get(
            f"{PAPER_URL}/orders:by_client_order_id",
            params={"client_order_id": client_id},
        )
        return (
            None if response.status_code == 404 else _parse(response)
        )


def _parse(response: httpx.Response) -> Any:
    response.raise_for_status()
    return json.loads(response.text, parse_float=Decimal)


def _timestamp(text: str) -> datetime:
    """Alpaca sends nanoseconds, which Python 3.10 cannot read."""
    text = re.sub(r"\.(\d+)", lambda m: f".{m[1][:6]:0<6}", text)
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _order_state(raw: dict[str, Any]) -> OrderState:
    sign = 1 if raw["side"] == "buy" else -1
    return OrderState(
        client_id=raw["client_order_id"],
        status=_FINAL.get(raw["status"], OrderStatus.OPEN),
        filled_qty=int(Decimal(raw["filled_qty"] or 0)),
        avg_price=sign * Decimal(raw["filled_avg_price"] or ZERO),
    )
