"""Verified offline row model for a single physical CFFEX contract and day."""

import re
from datetime import date, datetime, time
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, model_validator

from .model import ContractCode, Number, _Payload

SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_POST_EOD_TIME = time(17, 0)
DAY_FIELDS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "open_interest",
    "settle",
    "listing_date",
    "maturity_date",
    "multiplier",
)
OPTIONAL_DAY_FIELDS = ("margin_rate",)

Nonnegative = Annotated[Number, Field(ge=0)]
Positive = Annotated[Number, Field(gt=0)]
Nonempty = Annotated[str, Field(min_length=1)]


def post_eod_clock(trade_date: date) -> datetime:
    """Declare a backtest assumption for unknown publication time, not measured arrival."""
    return datetime.combine(trade_date, DEFAULT_POST_EOD_TIME, SHANGHAI)


def post_eod_availability(trade_date: date) -> dict[str, datetime]:
    return dict.fromkeys(DAY_FIELDS, post_eod_clock(trade_date))


def preopen_availability(trade_date: date) -> datetime:
    return datetime.combine(trade_date, time(9, 0), SHANGHAI)


def validate_closed_trade_date(trade_date: date) -> None:
    now = datetime.now(SHANGHAI)
    # The latest regular CFFEX close is 15:15 Shanghai time.
    if trade_date > now.date() or (trade_date == now.date() and now.time() < time(15, 15)):
        raise ValueError("select a closed CFFEX trading date")


PHYSICAL_DAILY_SYMBOL = re.compile(r"^CFFEX\.([A-Z]{1,3}[0-9]{4})$")


def canonical_physical_symbol(contract: str) -> str:
    """Normalize an iFinD CFFEX contract code to the canonical physical daily identity."""
    suffix = contract.removesuffix(".CFE")
    if suffix == contract or re.fullmatch(r"[A-Z]{1,3}[0-9]{2}(?:0[1-9]|1[0-2])", suffix) is None:
        raise ValueError(
            "expected a canonical physical CFFEX daily symbol such as CFFEX.IF2612; "
            "raw vendor symbols are not accepted"
        )
    return f"CFFEX.{suffix}"


def vendor_contract_from_canonical(symbol: str) -> str:
    """Map canonical CFFEX.IF2612 to the raw vendor contract IF2612.CFE."""
    match = PHYSICAL_DAILY_SYMBOL.fullmatch(symbol)
    if match is None:
        raise ValueError(
            "expected a canonical physical CFFEX daily symbol such as CFFEX.IF2612; "
            "raw vendor symbols are not accepted"
        )
    vendor = f"{match.group(1)}.CFE"
    contract_product(vendor)
    return vendor


def contract_product(contract: str) -> str:
    match = re.fullmatch(r"([A-Z]{1,3})[0-9]{2}(?:0[1-9]|1[0-2])\.CFE", contract)
    if match is None:
        raise ValueError("expected a physical CFFEX futures contract")
    return match[1]


class FieldSource(_Payload):
    endpoint: Nonempty
    source_field: Nonempty
    unit: Nonempty


class ContractDayRow(_Payload):
    day: date
    product: str
    symbol: ContractCode
    open: Number | None
    high: Number | None
    low: Number | None
    close: Number | None
    volume: Nonnegative | None
    open_interest: Nonnegative | None
    settle: Number | None
    listing_date: date | None
    maturity_date: date | None
    multiplier: Positive | None
    margin_rate: Positive | None = None
    availability: dict[str, AwareDatetime | None]
    provenance: dict[str, FieldSource]
    missing: dict[str, Literal["missing", "unsupported"]]

    def active_fields(self) -> tuple[str, ...]:
        return DAY_FIELDS + tuple(
            name
            for name in OPTIONAL_DAY_FIELDS
            if getattr(self, name) is not None
            or name in self.availability
            or name in self.provenance
            or name in self.missing
        )

    @model_validator(mode="after")
    def validate_row(self) -> Self:
        if self.product != contract_product(self.symbol):
            raise ValueError("product differs from the physical contract")
        active = self.active_fields()
        if self.availability.keys() != set(active):
            raise ValueError("expected an availability entry for every contract day field")
        present = {name for name in active if getattr(self, name) is not None}
        absent = set(active) - present
        if self.provenance.keys() != present or self.missing.keys() != absent:
            raise ValueError(
                "value provenance and missing diagnostics must match the sample fields"
            )
        if any(self.availability[name] is not None for name in absent):
            raise ValueError("missing values cannot carry visibility timestamps")
        prices = [
            value for value in (self.open, self.high, self.low, self.close) if value is not None
        ]
        if self.low is not None and self.low > min(prices):
            raise ValueError("invalid low price")
        if self.high is not None and self.high < max(prices):
            raise ValueError("invalid high price")
        if self.listing_date is not None and self.listing_date > self.day:
            raise ValueError("listing date follows trade date")
        if self.maturity_date is not None and self.maturity_date < self.day:
            raise ValueError("maturity date precedes trade date")
        return self


class ContractDaySample(_Payload):
    trade_date: date
    contract: ContractCode
    rows: Annotated[tuple[ContractDayRow, ...], Field(min_length=1, max_length=1)]
    availability_convention: Literal["database-post-eod-not-real-time-arrival"] | None = None
    observed_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_coordinates(self) -> Self:
        (row,) = self.rows
        if (row.day, row.symbol) != (self.trade_date, self.contract):
            raise ValueError("contract day row does not match the selected contract and trade date")
        if self.availability_convention is not None:
            clock = post_eod_clock(row.day)
            if self.observed_at is None or self.observed_at < clock:
                raise ValueError("historical contract day sample requires actual observation")
            for name in row.active_fields():
                value = row.availability[name]
                if getattr(row, name) is not None and (value is None or value < clock):
                    raise ValueError(
                        f"contract day {name} availability must be at or after {clock.isoformat()}; "
                        f"got {value.isoformat() if value is not None else value}"
                    )
        return self


def _normalized_symbol(contract: str) -> str:
    return f"CFFEX.{contract.removesuffix('.CFE')}"
