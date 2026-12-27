"""Validated vendor response models and credential declarations for iFinD."""

import hashlib
import re
from datetime import date, datetime, timedelta
from typing import Annotated, Literal, Self

from joseph_api import AuthDeclaration
from joseph_api.enums import Exchange
from joseph_api.instruments import normalize_symbol_case
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

SOURCE = "ifind"
AUTH = AuthDeclaration(provider=SOURCE, fields=("refresh_token",), allow_environment=True)

# iFinD vendor suffix -> joseph-api exchange. Only iFinD-specific knowledge lives here;
# product case, digit pattern and Zhengzhou three-digit year expansion are joseph-api's.
SUFFIX_EXCHANGE = {
    "CFE": Exchange.CFFEX,
    "SHF": Exchange.SHFE,
    "DCE": Exchange.DCE,
    "CZC": Exchange.CZCE,
    "INE": Exchange.INE,
}
EXCHANGE_SUFFIX = {exchange.value: suffix for suffix, exchange in SUFFIX_EXCHANGE.items()}

# Verified iFinD sector blocks per enabled product; bound execution terms do not require a block.
# Each entry was resolved through the vendor's block search and a p03291 membership check.
SECTOR_BLOCKS = {
    "CFFEX.IF": "091004001",
    "CFFEX.IH": "091004003",
    "CFFEX.IC": "091004004",
    "CFFEX.IM": "091004007",
    "CFFEX.T": "091004011",
    "CFFEX.TF": "091004012",
    "CFFEX.TS": "091004013",
    "CFFEX.TL": "091004014",
    "SHFE.rb": "091002006",
    "SHFE.ag": "091002010",
    "SHFE.al": "091002001",
    "SHFE.au": "091002024",
    "SHFE.cu": "091002003",
    "SHFE.zn": "091002009",
    "DCE.m": "091001006",
    "DCE.cs": "091001016",
    "DCE.i": "091001011",
    "DCE.p": "091001007",
    "DCE.y": "091001009",
    "CZCE.MA": "091003008",
    "CZCE.TA": "091003005",
}


def _has_exchange_spec(exchange: Exchange) -> bool:
    """joseph-api validates shape only for exchanges whose spec it declares."""
    try:
        normalize_symbol_case("000000", exchange)
    except ValueError:
        return True
    return False


_UNSPECIFIED = sorted(e.value for e in SUFFIX_EXCHANGE.values() if not _has_exchange_spec(e))
if _UNSPECIFIED:
    raise ImportError(
        f"iFinD suffix registered for exchanges without a joseph-api symbol spec: {_UNSPECIFIED}"
    )

_MONTH = r"(?:0[1-9]|1[0-2])"
_SUFFIXES = "|".join(SUFFIX_EXCHANGE)
_EXCHANGES = "|".join(EXCHANGE_SUFFIX)
VENDOR_CONTRACT = re.compile(rf"^([A-Z]{{1,3}})([0-9]{{2}}{_MONTH}|[0-9]{_MONTH})\.({_SUFFIXES})$")
CANONICAL_CONTRACT = re.compile(rf"^(?:{_EXCHANGES})\.[A-Za-z]{{1,3}}[0-9]{{4}}$")
CANONICAL_PRODUCT = re.compile(rf"^(?:{_EXCHANGES})\.[A-Za-z]{{1,3}}$")

ContractCode = Annotated[str, Field(pattern=r"^[A-Z]{1,3}[0-9]{4}\.CFE$")]
PhysicalContractCode = Annotated[str, Field(pattern=VENDOR_CONTRACT.pattern)]
IndexCode = Annotated[str, Field(pattern=r"^[0-9]{6}\.(?:SH|SZ|BJ)$")]
Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
_INDEX_PRODUCTS = {"IF": "000300.SH", "IC": "000905.SH", "IM": "000852.SH"}


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CandidateSet(_Payload):
    trade_date: date
    basis: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    contracts: Annotated[tuple[ContractCode, ...], Field(min_length=1)]

    @field_validator("contracts")
    @classmethod
    def order_contracts(cls, contracts: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(contracts)) != len(contracts):
            raise ValueError("duplicate physical contract")
        return tuple(sorted(contracts))

    def digest(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode("utf-8")).hexdigest()


class ContractList(_Payload):
    trade_date: date
    exchange: Literal["CFFEX"] = "CFFEX"
    coverage: Literal["trade-observed"] = "trade-observed"
    candidates: CandidateSet
    candidate_digest: str
    contracts: Annotated[tuple[ContractCode, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if self.candidates.trade_date != self.trade_date:
            raise ValueError("candidate set must be for the requested trade date")
        if self.candidate_digest != self.candidates.digest():
            raise ValueError("candidate set digest mismatch")
        if tuple(sorted(set(self.contracts))) != self.contracts:
            raise ValueError("traded contracts must be unique and sorted")
        if not set(self.contracts).issubset(self.candidates.contracts):
            raise ValueError("traded contracts must come from the candidate set")
        return self


class PriceBar(_Payload):
    timestamp: datetime
    open: Number
    high: Number
    low: Number
    close: Number
    volume: Annotated[Number, Field(ge=0)]

    @model_validator(mode="after")
    def validate_prices(self) -> Self:
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError("invalid OHLC price bounds")
        return self


class Bars(_Payload):
    trade_date: date
    exchange: Literal["CFFEX"] = "CFFEX"
    contract: ContractCode
    interval: Literal[1, 5] = 5
    start: datetime
    end: datetime
    timestamp_label: Literal["bar-end"] = "bar-end"
    volume_unit: Literal["ifind-native"] = "ifind-native"
    availability_convention: (
        Literal["historical-viewpoint-bar-end-not-real-time-arrival"] | None
    ) = None
    observed_at: AwareDatetime | None = None
    rows: Annotated[tuple[PriceBar, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        validate_interval(self.trade_date, self.start, self.end, self.interval)
        previous = None
        for row in self.rows:
            check_clock(self.trade_date, row.timestamp, self.interval)
            if not self.start <= row.timestamp <= self.end:
                raise ValueError("bar outside requested interval")
            if previous is not None and row.timestamp <= previous:
                raise ValueError("bar timestamps must be unique and increasing")
            previous = row.timestamp
        return self

    @model_validator(mode="after")
    def validate_visibility(self) -> Self:
        if self.availability_convention is not None and (
            self.observed_at is None or self.observed_at < max(row.timestamp for row in self.rows)
        ):
            raise ValueError("historical bars require an actual observation after the final bar")
        return self


class IndexBars(_Payload):
    trade_date: date
    index: IndexCode
    product: Literal["IF", "IC", "IM"] | None = None
    start: datetime
    end: datetime
    timestamp_label: Literal["bar-end"] = "bar-end"
    volume_unit: Literal["ifind-native"] = "ifind-native"
    availability_convention: (
        Literal["historical-viewpoint-bar-end-not-real-time-arrival"] | None
    ) = None
    observed_at: AwareDatetime | None = None
    rows: Annotated[tuple[PriceBar, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        validate_interval(self.trade_date, self.start, self.end)
        previous = None
        for row in self.rows:
            check_clock(self.trade_date, row.timestamp)
            if not self.start <= row.timestamp <= self.end:
                raise ValueError("bar outside requested interval")
            if previous is not None and row.timestamp <= previous:
                raise ValueError("bar timestamps must be unique and increasing")
            previous = row.timestamp
        return self

    @model_validator(mode="after")
    def validate_visibility(self) -> Self:
        if self.product is not None and self.index != _INDEX_PRODUCTS[self.product]:
            raise ValueError("index identity does not match its futures product")
        if self.availability_convention is not None and (
            self.observed_at is None or self.observed_at < max(row.timestamp for row in self.rows)
        ):
            raise ValueError(
                "historical index bars require an actual observation after the final bar"
            )
        return self


_GRID_NAMES = {1: "one-minute", 5: "five-minute"}


def check_clock(trade_date: date, timestamp: datetime, interval: int = 5) -> None:
    if timestamp.utcoffset() != timedelta(hours=8) or timestamp.date() != trade_date:
        raise ValueError("time must be on the trade date in China Standard Time (+08:00)")
    if timestamp.minute % interval or timestamp.second or timestamp.microsecond:
        raise ValueError(f"time must be aligned to the {_GRID_NAMES[interval]} grid")


def validate_interval(trade_date: date, start: datetime, end: datetime, interval: int = 5) -> None:
    check_clock(trade_date, start, interval)
    check_clock(trade_date, end, interval)
    if start >= end:
        raise ValueError("bar start must precede end")
