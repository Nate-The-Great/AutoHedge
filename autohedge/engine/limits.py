"""Risk limits, read from a file that only a person edits."""

import sys
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

DEFAULT_LIMITS_FILE = Path(__file__).with_name("limits.toml")

Fraction = Annotated[Decimal, Field(gt=0, le=1)]


class RiskLimits(BaseModel):
    """Every limit is required, so a deleted line is an error, not "no limit"."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_loss_per_trade: Fraction
    max_open_options_risk: Fraction
    max_stock_position: Fraction
    max_daily_loss: Fraction
    max_drawdown: Fraction
    close_options_days_before_expiry: int = Field(ge=1)
    max_stock_spread: Fraction
    max_option_spread: Fraction
    max_price_through_market: Fraction
    max_quote_age_seconds: int = Field(gt=0)

    @classmethod
    def load(
        cls, path: Path | str = DEFAULT_LIMITS_FILE
    ) -> "RiskLimits":
        text = Path(path).read_text(encoding="utf-8")
        return cls(**tomllib.loads(text, parse_float=Decimal))
