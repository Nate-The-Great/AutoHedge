"""
Alpaca paper trading. The paper address is fixed on purpose: this module
cannot reach a live account, whatever keys it is given.

Option prices on the free plan are "indicative": close to the real market's
quotes, but not the same.
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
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
OPTIONS_DATA_URL = "https://data.alpaca.markets/v1beta1/options"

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


@dataclass(frozen=True)
class Contract:
    expiry: date
    strike: Decimal
    open_interest: int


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
        symbols = sorted(symbols)
        stocks = [s for s in symbols if _STOCK.match(s)]
        options = [s for s in symbols if not _STOCK.match(s)]
        raw: dict[str, Any] = {}
        if stocks:
            raw |= self._get(
                f"{DATA_URL}/stocks/quotes/latest",
                symbols=",".join(stocks),
                feed="iex",
            )["quotes"]
        if options:
            raw |= self._get(
                f"{OPTIONS_DATA_URL}/quotes/latest",
                symbols=",".join(options),
                feed="indicative",
            )["quotes"]
        # Orders are priced in whole cents, so round against ourselves.
        return {
            symbol: Quote(
                bid=Decimal(q["bp"]).quantize(CENT, ROUND_DOWN),
                ask=Decimal(q["ap"]).quantize(CENT, ROUND_UP),
                at=_timestamp(q["t"]),
            )
            for symbol, q in raw.items()
        }

    def submit(self, order: Order) -> OrderState:
        body: dict[str, Any] = {
            "qty": str(order.qty),
            "type": "limit",
            "time_in_force": "day",
            "client_order_id": order.client_id,
        }
        if len(order.legs) == 1:
            [leg] = order.legs
            body |= {
                "symbol": leg.symbol,
                "side": leg.side.value,
                "limit_price": str(abs(order.limit_price)),
            }
        else:
            # Alpaca signs a spread's price as we do: a credit is negative.
            effect = "close" if order.closing else "open"
            body |= {
                "order_class": "mleg",
                "limit_price": str(order.limit_price),
                "legs": [
                    {
                        "symbol": leg.symbol,
                        "ratio_qty": "1",
                        "side": leg.side.value,
                        "position_intent": (
                            f"{leg.side.value}_to_{effect}"
                        ),
                    }
                    for leg in order.legs
                ],
            }
        response = self._http.post(f"{PAPER_URL}/orders", json=body)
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

    def option_contracts(
        self,
        underlying: str,
        right: str,
        expiry: tuple[date, date],
        strike: tuple[Decimal, Decimal],
    ) -> list[Contract]:
        """Contracts that can be traded, within both ranges."""
        params = {
            "underlying_symbols": underlying,
            "status": "active",
            "type": right,
            "expiration_date_gte": expiry[0].isoformat(),
            "expiration_date_lte": expiry[1].isoformat(),
            "strike_price_gte": str(strike[0]),
            "strike_price_lte": str(strike[1]),
            "limit": "1000",
        }
        found = []
        while True:
            raw = self._get(
                f"{PAPER_URL}/options/contracts", **params
            )
            found += [
                Contract(
                    expiry=date.fromisoformat(c["expiration_date"]),
                    strike=Decimal(c["strike_price"]),
                    open_interest=int(c.get("open_interest") or 0),
                )
                for c in raw["option_contracts"]
                # Skip contracts changed by a split or merger, which do not
                # stand for 100 ordinary shares.
                if c["tradable"]
                and c["size"] == "100"
                and c["root_symbol"] == underlying
            ]
            if not raw.get("next_page_token"):
                return found
            params["page_token"] = raw["next_page_token"]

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
            "end": end.isoformat(),  # includes that day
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
    # A spread reports its price by leg; a simple order is its own only leg.
    price = sum(
        (
            (1 if leg["side"] == "buy" else -1)
            * Decimal(leg["filled_avg_price"] or ZERO)
            for leg in raw.get("legs") or [raw]
        ),
        ZERO,
    )
    return OrderState(
        client_id=raw["client_order_id"],
        status=_FINAL.get(raw["status"], OrderStatus.OPEN),
        filled_qty=int(Decimal(raw["filled_qty"] or 0)),
        avg_price=price,
    )
