"""
The risk gate. Plain code with no language model, no network and no side
effects: the same inputs always give the same decision.
"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, Decimal

from autohedge.engine.calendar import trading_date, trading_days_until
from autohedge.engine.limits import RiskLimits
from autohedge.engine.models import (
    CENT,
    OPTION_MULTIPLIER,
    ZERO,
    Account,
    Decision,
    OptionLeg,
    Proposal,
    Quote,
    Side,
    age_seconds,
    market_price,
    mid_value,
)


@dataclass(frozen=True)
class Context:
    """The facts a decision rests on. None of them come from an agent."""

    now: datetime
    market_open: bool
    account: Account
    peak_equity: Decimal
    quotes: dict[str, Quote]
    halt_reason: str | None = None
    # False when the broker's positions differ from the engine's records.
    reconciled: bool = True
    already_seen: bool = False
    # Dollars, counting unfilled entry orders as if they had filled.
    open_options_risk: Decimal = ZERO
    reserved_cash: Decimal = ZERO
    stock_exposure: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class _Shape:
    strategy: str
    unit_loss: Decimal
    unit_cash: Decimal


def daily_loss_hit(account: Account, limits: RiskLimits) -> bool:
    return account.equity <= account.last_equity * (
        1 - limits.max_daily_loss
    )


def drawdown_hit(
    account: Account, peak: Decimal, limits: RiskLimits
) -> bool:
    return account.equity <= peak * (1 - limits.max_drawdown)


def _classify(p: Proposal) -> _Shape | str:
    """Work out the strategy and its worst loss from the legs themselves."""
    price = p.limit_price
    if len(p.legs) == 1:
        leg = p.legs[0]
        if leg.side is Side.SELL:
            return (
                "uncovered short options are not allowed"
                if p.is_option
                else "short selling stock is not allowed"
            )
        if price < 0:
            return "a purchase needs a positive limit_price"
        if p.is_option:
            cost = price * OPTION_MULTIPLIER
            return _Shape(f"long_{leg.right}", cost, cost)
        if p.stop_price is None:
            return "stock trades need a stop_price"
        if p.stop_price <= 0:
            return "stock trades need a stop_price above zero"
        return _Shape("long_stock", price - p.stop_price, price)

    a, b = p.legs
    if not (isinstance(a, OptionLeg) and isinstance(b, OptionLeg)):
        return "two-leg trades must be option spreads"
    if a.side is b.side:
        return "a spread needs one bought leg and one sold leg"
    if (a.underlying, a.right, a.expiry) != (
        b.underlying,
        b.right,
        b.expiry,
    ):
        return (
            "spread legs must share the same stock, expiry and "
            "call or put type"
        )
    if a.strike == b.strike:
        return "spread legs must have different strikes"
    long, short = (a, b) if a.side is Side.BUY else (b, a)
    width = abs(a.strike - b.strike)
    is_debit = (long.strike < short.strike) == (a.right == "call")
    if is_debit != (price > 0):
        return "limit_price has the wrong sign for this spread"
    if abs(price) >= width:
        return "limit_price must be smaller than the spread's width"
    if is_debit:
        cost = price * OPTION_MULTIPLIER
        return _Shape(f"{a.right}_debit_spread", cost, cost)
    return _Shape(
        f"{a.right}_credit_spread",
        (width + price) * OPTION_MULTIPLIER,
        width * OPTION_MULTIPLIER,
    )


def _check_account(ctx: Context, limits: RiskLimits) -> list[str]:
    out = []
    if ctx.halt_reason:
        out.append(f"trading is halted: {ctx.halt_reason}")
    if not ctx.reconciled:
        out.append(
            "broker positions do not match the engine's records"
        )
    if not ctx.market_open:
        out.append("the market is closed")
    if ctx.account.equity <= 0 or ctx.account.last_equity <= 0:
        out.append("account equity is not positive")
    if daily_loss_hit(ctx.account, limits):
        out.append("daily loss limit reached")
    if drawdown_hit(ctx.account, ctx.peak_equity, limits):
        out.append("drawdown limit reached")
    return out


def _check_market(
    p: Proposal, ctx: Context, limits: RiskLimits
) -> list[str]:
    out = []
    max_spread = (
        limits.max_option_spread
        if p.is_option
        else limits.max_stock_spread
    )
    for leg in p.legs:
        quote = ctx.quotes.get(leg.symbol)
        if quote is None or not quote.usable:
            out.append(f"no usable quote for {leg.symbol}")
            continue
        # A quote from the future means a broken clock, so distrust it too.
        if abs(age_seconds(quote, ctx.now)) > (
            limits.max_quote_age_seconds
        ):
            out.append(f"quote for {leg.symbol} is stale")
        if quote.ask - quote.bid > max_spread * quote.mid:
            out.append(f"bid-ask spread too wide for {leg.symbol}")
    if out:
        return out

    market = market_price(p.legs, ctx.quotes)
    slack = max(CENT, abs(market) * limits.max_price_through_market)
    if p.limit_price > market + slack:
        out.append("limit_price is too far past the market price")
    value = mid_value(p.legs, ctx.quotes)
    if p.stop_price is not None and value <= p.stop_price:
        out.append("the position would already be at its stop_price")
    return out


def _check_expiry(
    p: Proposal, ctx: Context, limits: RiskLimits
) -> list[str]:
    if not p.is_option:
        return []
    left = trading_days_until(trading_date(ctx.now), p.legs[0].expiry)
    if left <= limits.close_options_days_before_expiry:
        return ["the option is too close to expiry"]
    return []


def evaluate(
    p: Proposal, ctx: Context, limits: RiskLimits
) -> Decision:
    """Approve a proposal with a quantity, or refuse it with every reason."""
    refusals = _check_account(ctx, limits)
    if ctx.already_seen:
        refusals.append("a proposal with this id was already handled")
    if p.valid_until <= ctx.now:
        refusals.append("the proposal has expired")

    shape = _classify(p)
    if isinstance(shape, str):
        return Decision(approved=False, refusals=(*refusals, shape))
    refusals += _check_expiry(p, ctx, limits)
    refusals += _check_market(p, ctx, limits)

    equity = ctx.account.equity
    if equity <= 0:
        return Decision(
            approved=False,
            strategy=shape.strategy,
            refusals=tuple(refusals),
        )

    # Each limit allows some number of shares or contracts. The smallest wins.
    trade_budget = equity * limits.max_loss_per_trade
    if p.max_loss_usd is not None:
        trade_budget = min(trade_budget, p.max_loss_usd)
    room = {
        "loss per trade": trade_budget / shape.unit_loss,
        "available cash": (
            ctx.account.cash - ctx.reserved_cash
        ) / shape.unit_cash,
    }
    if p.is_option:
        room["open options risk"] = (
            equity * limits.max_open_options_risk
            - ctx.open_options_risk
        ) / shape.unit_loss
    else:
        held = ctx.stock_exposure.get(p.legs[0].underlying, ZERO)
        room["stock position size"] = (
            equity * limits.max_stock_position - held
        ) / shape.unit_cash
    refusals += [
        f"{name} limit leaves no room for this trade"
        for name, units in room.items()
        if units < 1
    ]
    if refusals:
        return Decision(
            approved=False,
            strategy=shape.strategy,
            refusals=tuple(refusals),
        )

    qty = int(min(room.values()).to_integral_value(ROUND_DOWN))
    return Decision(
        approved=True,
        qty=qty,
        strategy=shape.strategy,
        unit_loss=shape.unit_loss,
        max_loss=qty * shape.unit_loss,
        unit_cash=shape.unit_cash,
    )
