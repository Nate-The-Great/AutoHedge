"""The Alpaca connection, strategy and runner, against a stand-in API."""

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest

from autohedge.engine import Engine, SimBroker, Store
from autohedge.engine.alpaca import AlpacaPaper, _timestamp
from autohedge.engine.calendar import NEW_YORK, is_trading_day
from autohedge.engine.models import (
    OptionLeg,
    Order,
    OrderStatus,
    Side,
    StockLeg,
)
from autohedge.engine.run import Runner, main
from autohedge.engine.spreads import SpreadStrategy
from autohedge.engine.trend import TrendStrategy, signal

STATUS = {
    OrderStatus.OPEN: "new",
    OrderStatus.FILLED: "filled",
    OrderStatus.CANCELLED: "canceled",
}


class FakeAlpaca:
    """Answers in Alpaca's format, with SimBroker deciding the fills."""

    def __init__(self):
        # A Tuesday, 10:00 in New York.
        self.now = datetime(2027, 1, 5, 10, tzinfo=NEW_YORK)
        self.sim = SimBroker(Decimal(100000), lambda: self.now)
        self.orders = {}
        self.trend = (
            {}
        )  # fund -> last close, over a flat history of 100
        self.requests = []
        self.contracts = []
        self.listed = {}
        self.fills = {}
        self.fail = None  # (method, path ending, status code)
        self.client = AlpacaPaper(
            "id", "secret", transport=httpx.MockTransport(self.handle)
        )

    def price(self, symbol, bid, ask):
        self.sim.set_quote(symbol, bid, ask)

    def handle(self, request):
        assert request.url.host in (
            "paper-api.alpaca.markets",
            "data.alpaca.markets",
        )
        assert request.headers["APCA-API-KEY-ID"] == "id"
        assert request.headers["APCA-API-SECRET-KEY"] == "secret"
        self.requests.append(request)
        path = request.url.path.removeprefix("/v2")
        if self.fail:
            method, ending, code = self.fail
            if request.method == method and path.endswith(ending):
                return httpx.Response(code, json={"message": "no"})
        code, body = self.answer(request, path, request.url.params)
        # Decimals become JSON numbers, as in Alpaca's market data.
        return httpx.Response(
            code, text=json.dumps(body, default=float)
        )

    def answer(self, request, path, params):
        if path == "/clock":
            return 200, {"is_open": self.sim.is_market_open()}
        if path == "/account":
            a = self.sim.account()
            return 200, {k: str(v) for k, v in a.model_dump().items()}
        if path == "/positions":
            return 200, [
                {"symbol": s, "qty": str(q)}
                for s, q in self.sim.positions().items()
            ]
        if path == "/stocks/quotes/latest":
            assert params["feed"] == "iex"
            return 200, {"quotes": self.quotes(params)}
        if path == "/v1beta1/options/quotes/latest":
            assert params["feed"] == "indicative"
            return 200, {"quotes": self.quotes(params)}
        if path == "/options/contracts":
            return 200, {
                "option_contracts": [
                    c
                    for c in self.contracts
                    if c["type"] == params["type"]
                    and c["underlying_symbol"]
                    == params["underlying_symbols"]
                ],
                "next_page_token": None,
            }
        if path == "/stocks/bars":
            return self.bars(params)
        if path == "/orders":
            return self.new_order(json.loads(request.content))
        if path == "/orders:by_client_order_id":
            found = self.orders.get(params["client_order_id"])
            return (200, self.render(found)) if found else (404, {})
        if request.method == "DELETE":
            [body] = [
                o
                for o in self.orders.values()
                if path.endswith(o["id"])
            ]
            self.sim.cancel(body["client_order_id"])
            return 200, {}
        raise AssertionError(f"unexpected request: {path}")

    def quotes(self, params):
        stamp = self.now.astimezone(timezone.utc)
        return {
            s: {
                "t": f"{stamp:%Y-%m-%dT%H:%M:%S}.123456789Z",
                "bp": q.bid,
                "ap": q.ask,
            }
            for s, q in self.sim.quotes(
                params["symbols"].split(",")
            ).items()
        }

    def option(self, leg, bid, ask, open_interest=10):
        """List a contract and give it a price."""
        self.price(leg.symbol, bid, ask)
        self.contracts.append({
            "symbol": leg.symbol,
            "tradable": True,
            "size": "100",
            "root_symbol": leg.underlying,
            "underlying_symbol": leg.underlying,
            "type": leg.right,
            "expiration_date": leg.expiry.isoformat(),
            "strike_price": str(leg.strike),
            "open_interest": str(open_interest),
        })
        self.listed[leg.symbol] = leg

    def leg(self, side, symbol):
        if symbol in self.listed:
            return self.listed[symbol].model_copy(
                update={"side": Side(side)}
            )
        return StockLeg(side=side, underlying=symbol)

    def new_order(self, body):
        if body["client_order_id"] in self.orders:
            return 422, {"message": "client_order_id must be unique"}
        assert (
            body["type"] == "limit" and body["time_in_force"] == "day"
        )
        spread = body.get("order_class") == "mleg"
        price = Decimal(body["limit_price"])
        if spread:
            legs = body["legs"]
            for x in legs:
                assert x["ratio_qty"] == "1"
                assert x["position_intent"].startswith(
                    x["side"] + "_to_"
                )
        else:
            legs = [body]
            assert price > 0
            price *= 1 if body["side"] == "buy" else -1
        body["id"] = str(uuid4())
        self.orders[body["client_order_id"]] = body
        self.sim.submit(
            Order(
                client_id=body["client_order_id"],
                legs=tuple(
                    self.leg(x["side"], x["symbol"]) for x in legs
                ),
                qty=int(body["qty"]),
                limit_price=price,
            )
        )
        return 200, self.render(body)

    def render(self, body):
        state = self.sim.order(body["client_order_id"])
        out = {
            **body,
            "status": STATUS[state.status],
            "filled_qty": str(state.filled_qty),
            "filled_avg_price": (
                str(abs(state.avg_price))
                if state.filled_qty
                else None
            ),
        }
        if "legs" in body:
            out["side"] = ""
            out["legs"] = [
                {**x, "filled_avg_price": self.fills.get(x["symbol"])}
                for x in body["legs"]
            ]
            if state.filled_qty and not self.fills:
                # Alpaca reports each leg's own price.
                for x, mine in zip(out["legs"], body["legs"]):
                    q = self.sim._quotes[mine["symbol"]]
                    x["filled_avg_price"] = str(
                        q.ask if mine["side"] == "buy" else q.bid
                    )
        return out

    def bars(self, params):
        """Two pages, to exercise paging."""
        assert (
            params["feed"] == "sip" and params["adjustment"] == "all"
        )
        day = date.fromisoformat(params["start"])
        end = date.fromisoformat(params["end"])
        if end >= self.now.date():
            # What the free plan does when the range reaches today.
            return 403, {"message": "subscription does not permit"}
        days = []
        while day <= end:
            if is_trading_day(day):
                days.append(day)
            day += timedelta(days=1)
        half = len(days) // 2
        second = "page_token" in params
        page = days[half:] if second else days[:half]
        return 200, {
            "bars": {
                fund: [
                    {
                        "t": f"{d}T05:00:00Z",
                        "c": last if d == days[-1] else 100,
                    }
                    for d in page
                ]
                for fund, last in self.trend.items()
            },
            "next_page_token": None if second else "more",
        }


@pytest.fixture
def alpaca():
    return FakeAlpaca()


@pytest.fixture
def engine(alpaca, tmp_path):
    return Engine(
        alpaca.client,
        Store(tmp_path / "p.db"),
        clock=lambda: alpaca.now,
    )


@pytest.fixture
def runner(alpaca, engine):
    strategy = TrendStrategy(alpaca.client, ["SPY", "GLD"])
    alpaca.trend = {"SPY": 110, "GLD": 90}
    alpaca.price("SPY", "109.98", "110.00")
    alpaca.price("GLD", "89.98", "90.00")
    return Runner(alpaca.client, engine, strategy)


def buy(client_id="a", qty=3, limit="100.00"):
    return Order(
        client_id=client_id,
        legs=(StockLeg(side="buy", underlying="SPY"),),
        qty=qty,
        limit_price=Decimal(limit),
    )


def test_order_round_trip(alpaca):
    alpaca.price("SPY", "99.98", "100.00")
    state = alpaca.client.submit(buy())
    assert (state.status, state.filled_qty, state.avg_price) == (
        OrderStatus.FILLED,
        3,
        100,
    )
    assert alpaca.client.positions() == {"SPY": 3}
    sell = buy("b", limit="-99.98").model_copy(
        update={"legs": (StockLeg(side="sell", underlying="SPY"),)}
    )
    assert alpaca.client.submit(sell).avg_price == Decimal("-99.98")
    assert alpaca.client.positions() == {}


def test_repeated_order_returns_the_first(alpaca):
    alpaca.price("SPY", "99.98", "100.00")
    alpaca.client.submit(buy())
    assert alpaca.client.submit(buy()).filled_qty == 3
    assert alpaca.client.positions() == {"SPY": 3}


def test_cancel(alpaca):
    alpaca.price("SPY", "99.98", "100.00")
    alpaca.client.submit(buy(limit="95.00"))
    alpaca.client.cancel("a")
    assert alpaca.client.order("a").status is OrderStatus.CANCELLED
    alpaca.client.cancel("a")
    alpaca.client.cancel("never sent")
    assert alpaca.client.order("never sent") is None


def test_refused_order_is_rejected_but_a_server_error_is_unknown(
    alpaca,
):
    alpaca.fail = "POST", "/orders", 403
    assert alpaca.client.submit(buy()).status is OrderStatus.REJECTED
    for code in 429, 500:
        alpaca.fail = "POST", "/orders", code
        with pytest.raises(httpx.HTTPStatusError):
            alpaca.client.submit(buy())


def test_quotes_round_against_us(alpaca):
    alpaca.price("SPY", "99.985", "100.005")
    alpaca.price("SPY270319C00600000", "1.00", "1.10")
    quotes = alpaca.client.quotes(["SPY", "SPY270319C00600000"])
    assert quotes["SPY270319C00600000"].ask == Decimal("1.10")
    assert quotes["SPY"].bid == Decimal("99.98")
    assert quotes["SPY"].ask == Decimal("100.01")


def test_timestamps():
    nine = _timestamp("2027-01-05T15:00:00.123456789Z")
    two = _timestamp("2027-01-05T15:00:00.12Z")
    assert (nine.microsecond, two.microsecond) == (123456, 120000)
    assert _timestamp("2027-01-05T05:00:00Z").hour == 5


def test_bad_equity_reading_does_not_sell_everything(alpaca, runner):
    runner.run_once(alpaca.now)
    held = alpaca.sim.positions()
    real, alpaca.sim.account = alpaca.sim.account, lambda: real_zero
    real_zero = real().model_copy(update={"equity": Decimal(0)})
    runner.run_once(alpaca.now)
    alpaca.sim.account = real
    runner.run_once(alpaca.now)
    assert held and alpaca.sim.positions() == held


def test_signal():
    flat = [Decimal(100)] * 199
    assert signal(flat) == "hold"
    assert signal([*flat, Decimal(110)]) == "in"
    assert signal([*flat, Decimal(100)]) == "hold"
    assert signal([*flat, Decimal(90)]) == "out"


def test_buys_only_funds_in_an_uptrend_and_only_once(alpaca, runner):
    for _ in range(40):
        runner.run_once(alpaca.now)
        alpaca.now += timedelta(minutes=1)
        alpaca.price("SPY", "109.98", "110.00")
    # $1,000 at risk over an $11 stop distance: 90 shares.
    assert alpaca.sim.positions() == {"SPY": 90}
    assert len(alpaca.orders) == 1


def test_sells_when_the_trend_ends_then_cools_off(
    alpaca, engine, runner
):
    runner.run_once(alpaca.now)
    assert alpaca.sim.positions()

    def next_day(days):
        alpaca.now += timedelta(days=days)
        alpaca.price("SPY", "109.98", "110.00")
        for _ in range(3):
            runner.run_once(alpaca.now)

    alpaca.trend["SPY"] = 90
    next_day(1)  # Wednesday
    assert alpaca.sim.positions() == {}
    alpaca.trend["SPY"] = 110
    next_day(1)  # Thursday: in an uptrend again, but too soon
    assert alpaca.sim.positions() == {}
    next_day(
        6
    )  # the next Wednesday, five trading days after the sale
    assert "SPY" in alpaca.sim.positions()


def test_does_nothing_without_yesterdays_close(alpaca, runner):
    alpaca.trend = {}
    runner.run_once(alpaca.now)
    assert alpaca.orders == {}


def test_waits_for_strategy_hours_and_logs_the_day(
    alpaca, engine, runner
):
    alpaca.now = alpaca.now.replace(hour=9, minute=45)
    runner.run_once(alpaca.now)
    assert alpaca.orders == {}
    alpaca.now = alpaca.now.replace(hour=16, minute=1)
    runner.run_once(alpaca.now)
    runner.run_once(alpaca.now)
    rows = [
        r for r in engine._store.journal() if r["kind"] == "day_end"
    ]
    assert len(rows) == 1 and rows[0]["reconciled"] is True


def test_an_outage_does_not_stop_the_runner(alpaca, runner):
    alpaca.fail = "GET", "/clock", 500
    runner.run_once(alpaca.now)
    alpaca.fail = None
    runner.run_once(alpaca.now)
    assert alpaca.sim.positions() == {"SPY": 90}


def test_commands(alpaca, tmp_path, capsys):
    db = ["--db", str(tmp_path / "x" / "cli.db")]
    for command, expected in [
        ("halt", "halted"),
        ("status", "Halted:  stopped by hand"),
        ("resume", "start again"),
        ("status", "Halted:  no"),
    ]:
        main([command, *db], connect=lambda: alpaca.client)
        assert expected in capsys.readouterr().out


def test_keys_are_required(monkeypatch):
    monkeypatch.delenv("ALPACA_PAPER_KEY_ID", raising=False)
    monkeypatch.delenv("ALPACA_PAPER_SECRET_KEY", raising=False)
    with pytest.raises(SystemExit, match="ALPACA_PAPER_KEY_ID"):
        AlpacaPaper.from_env()


# Options


def put(strike, expiry=date(2027, 2, 19)):
    return OptionLeg(
        side="buy",
        underlying="IWM",
        right="put",
        strike=Decimal(strike),
        expiry=expiry,
    )


@pytest.fixture
def options(alpaca, engine):
    """IWM at 100 in a downtrend, with two expiries of puts listed."""
    alpaca.trend = {"IWM": 90}
    alpaca.price("IWM", "99.99", "100.01")
    for strike, bid, ask in [
        ("96", "1.00", "1.02"),
        ("98", "1.60", "1.62"),
        ("100", "2.58", "2.60"),
        ("102", "3.70", "3.74"),
    ]:
        alpaca.option(put(strike), bid, ask, open_interest=500)
        alpaca.option(put(strike, date(2027, 2, 12)), bid, ask)
    return Runner(
        alpaca.client, engine, SpreadStrategy(alpaca.client, ["IWM"])
    )


def test_downtrend_buys_a_put_spread_in_the_busiest_expiry(
    alpaca, engine, options
):
    options.run_once(alpaca.now)
    # Costs 2.60 - 1.60 = 1.00 a share, so $1,000 of risk buys 10.
    assert alpaca.sim.positions() == {
        "IWM270219P00100000": 10,
        "IWM270219P00098000": -10,
    }
    [trade] = engine.open_trades()
    assert trade.decision.strategy == "put_debit_spread"
    assert (
        trade.proposal.stop_price,
        trade.proposal.target_price,
    ) == (
        Decimal("0.50"),
        Decimal("1.50"),
    )
    options.run_once(alpaca.now)
    assert len(alpaca.orders) == 1


def test_spread_closes_when_the_trend_reverses(
    alpaca, engine, options
):
    options.run_once(alpaca.now)
    alpaca.now += timedelta(days=1)
    alpaca.trend["IWM"] = 110
    for symbol, q in list(alpaca.sim._quotes.items()):
        alpaca.price(symbol, q.bid, q.ask)
    for _ in range(3):
        options.run_once(alpaca.now)
    assert alpaca.sim.positions() == {}
    closing = [
        o
        for o in alpaca.orders.values()
        if "-exit-" in o["client_order_id"]
    ]
    assert Decimal(closing[0]["limit_price"]) == Decimal("-0.96")
    assert {x["position_intent"] for x in closing[0]["legs"]} == {
        "sell_to_close",
        "buy_to_close",
    }


def test_no_spread_without_a_trend_or_contracts(alpaca, options):
    alpaca.trend = {"IWM": 100}
    options.run_once(alpaca.now)
    alpaca.now += timedelta(days=1)
    alpaca.trend = {"IWM": 90}
    alpaca.contracts = []
    options.run_once(alpaca.now)
    assert alpaca.orders == {}


def test_spread_price_comes_from_its_legs(alpaca):
    alpaca.option(put("100"), "2.58", "2.60")
    alpaca.option(put("98"), "1.60", "1.62")
    credit = Order(
        client_id="c",
        legs=(
            put("100").model_copy(update={"side": Side.SELL}),
            put("98"),
        ),
        qty=1,
        limit_price=Decimal("-0.96"),
    )
    assert alpaca.client.submit(credit).avg_price == Decimal("-0.96")
