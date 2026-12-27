"""Validated row model for a single supported physical futures contract and day."""

import re
from datetime import date, datetime, time
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from joseph_api.enums import Exchange
from joseph_api.instruments import normalize_exchange_symbol, normalize_symbol_case
from joseph_dal.contract_binding import current_contract_binding
from pydantic import AwareDatetime, Field, model_validator

from .model import (
    CANONICAL_CONTRACT,
    CANONICAL_PRODUCT,
    EXCHANGE_SUFFIX,
    SECTOR_BLOCKS,
    SUFFIX_EXCHANGE,
    VENDOR_CONTRACT,
    Number,
    PhysicalContractCode,
    _Payload,
)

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
    "margin_rate_long",
    "margin_rate_short",
    "hedge_margin_rate_long",
    "hedge_margin_rate_short",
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


_BARE_COMMODITY_PRODUCTS = {
    "rb": "SHFE.rb",
    "ag": "SHFE.ag",
    "m": "DCE.m",
    "cs": "DCE.cs",
    "RB": "SHFE.rb",
    "AG": "SHFE.ag",
    "M": "DCE.m",
    "CS": "DCE.cs",
}
_FOUR_DIGIT_CODE = re.compile(r"^[A-Za-z]{1,3}[0-9]{4}$")


def _require_enabled(exchange: Exchange, product: str) -> None:
    if exchange is not Exchange.CFFEX and f"{exchange.value}.{product}" not in SECTOR_BLOCKS:
        raise ValueError(f"unsupported commodity product {exchange.value}.{product}")


def _reject_vendor_contract(contract) -> None:
    suffix = None
    if isinstance(contract, str) and "." in contract:
        suffix = contract.rsplit(".", 1)[1].upper()
    if suffix is not None and suffix not in SUFFIX_EXCHANGE:
        raise ValueError(
            f"unsupported iFinD suffix {suffix!r} in {contract!r}; "
            f"registered exchanges: {sorted(EXCHANGE_SUFFIX)}"
        )
    raise ValueError("expected a supported physical futures contract")


def decode_vendor_contract(
    contract: str, reference_date: date, maturity_date: date | None = None
) -> tuple[Exchange, str, str]:
    """Return (exchange, product, YYMM) for a vendor code, with joseph-api deciding shape.

    A three-digit Zhengzhou year is anchored to the contract's own maturity date when the
    caller knows it; joseph-api's reference-date rule is only correct before the delivery
    month starts (it would roll a contract in its delivery month forward by ten years).
    """
    match = VENDOR_CONTRACT.fullmatch(contract) if isinstance(contract, str) else None
    if match is None:
        _reject_vendor_contract(contract)
    if type(reference_date) is not date:
        raise TypeError("reference_date must be a date")
    product, digits, suffix = match.groups()
    exchange = SUFFIX_EXCHANGE[suffix]
    anchored = (
        maturity_date is not None
        and exchange is Exchange.CZCE
        and len(digits) == 3
        and type(maturity_date) is date
    )
    try:
        if anchored:
            normalized = normalize_symbol_case(f"{product}{maturity_date:%y%m}", exchange)
            if normalized[-3:] != digits:
                raise ValueError(
                    f"vendor contract {contract!r} does not match its maturity date "
                    f"{maturity_date.isoformat()}"
                )
        else:
            normalized = normalize_exchange_symbol(f"{product}{digits}", exchange, reference_date)
    except ValueError as error:
        raise ValueError(
            f"vendor contract {contract!r} is not a valid {exchange.value} symbol: {error}"
        ) from None
    code = _FOUR_DIGIT_CODE.fullmatch(normalized)
    if code is None:
        raise ValueError(f"vendor contract {contract!r} did not normalize to a four-digit code")
    return exchange, normalized[:-4], normalized[-4:]


def _parse_vendor_contract(
    contract: str, reference_date: date, maturity_date: date | None = None
) -> tuple[Exchange, str, str]:
    exchange, product, digits = decode_vendor_contract(contract, reference_date, maturity_date)
    _require_enabled(exchange, product)
    return exchange, product, digits


def canonical_physical_symbol(
    contract: str, *, reference_date: date, maturity_date: date | None = None
) -> str:
    """Normalize a supported vendor contract to its canonical physical identity."""
    exchange, product, year_month = _parse_vendor_contract(contract, reference_date, maturity_date)
    return f"{exchange.value}.{product}{year_month}"


def _encode_contract(symbol: str) -> tuple[Exchange, str, str]:
    match = CANONICAL_CONTRACT.fullmatch(symbol) if isinstance(symbol, str) else None
    if match is None:
        raise ValueError("expected a supported canonical physical symbol; raw symbols are rejected")
    exchange_name, code = symbol.split(".", 1)
    exchange = Exchange(exchange_name)
    try:
        normalized = normalize_symbol_case(code, exchange)
    except ValueError as error:
        raise ValueError(
            f"canonical physical symbol {symbol!r} is not a valid {exchange.value} symbol: {error}"
        ) from None
    digits = normalized[-3:] if exchange is Exchange.CZCE else normalized[-4:]
    vendor = f"{normalized[:-4].upper()}{digits}.{EXCHANGE_SUFFIX[exchange.value]}"
    return exchange, normalized[:-4], vendor


def encode_vendor_contract(symbol: str) -> str:
    """Translate a known physical symbol independently of sector discovery."""
    return _encode_contract(symbol)[2]


def vendor_contract_from_canonical(symbol: str) -> str:
    """Map a physical identity under the existing catalog and daily product policy."""
    exchange, product, vendor = _encode_contract(symbol)
    _require_enabled(exchange, product)
    return vendor


def contract_product(contract: str, *, reference_date: date) -> str:
    return _parse_vendor_contract(contract, reference_date)[1]


def canonical_contract_product(contract: str, *, reference_date: date) -> str:
    """Map a supported vendor physical contract to its canonical product identity."""
    exchange, product, _ = _parse_vendor_contract(contract, reference_date)
    return f"{exchange.value}.{product}"


def bare_product_replacement(symbol: str) -> str | None:
    if not isinstance(symbol, str) or not symbol or "." in symbol:
        return None
    if symbol in _BARE_COMMODITY_PRODUCTS:
        return _BARE_COMMODITY_PRODUCTS[symbol]
    if re.fullmatch(r"[A-Za-z]{1,3}", symbol):
        for product in SECTOR_BLOCKS:
            exchange, code = product.split(".", 1)
            if exchange == "CZCE" and code.upper() == symbol.upper():
                return product
        return f"CFFEX.{symbol}"
    return None


def reject_bare_product(symbol: str) -> None:
    replacement = bare_product_replacement(symbol)
    if replacement is not None:
        raise ValueError(
            f"bare product {symbol!r} is retired for new acquisition; "
            f"migrate to canonical exchange-qualified product {replacement!r}"
        )


def reject_commodity_product_batch(symbol: str) -> None:
    if (
        isinstance(symbol, str)
        and CANONICAL_PRODUCT.fullmatch(symbol) is not None
        and not symbol.startswith("CFFEX.")
    ):
        raise ValueError(
            f"commodity product-batch cell {symbol} is not yet supported; "
            "use its canonical physical contract cells"
        )


def bound_canonical_contracts(cell) -> dict[str, str] | None:
    """Vendor code -> canonical contract for the contracts DAL bound to this cell; None if unbound."""
    binding = current_contract_binding()
    if binding is None or not isinstance(cell.symbol, str):
        return None
    if CANONICAL_PRODUCT.fullmatch(cell.symbol) is None:
        return None
    bound = binding.for_cell(cell)
    if bound is None:
        return None
    pairs = {}
    for contract in bound:
        vendor = vendor_contract_from_binding(contract)
        if canonical_contract_product(vendor, reference_date=cell.day) != cell.symbol:
            raise ValueError(f"bound contract {contract!r} does not belong to {cell.symbol}")
        if vendor in pairs:
            raise ValueError(
                f"bound contracts {pairs[vendor]!r} and {contract!r} share vendor code {vendor!r}"
            )
        pairs[vendor] = contract
    return pairs


def bound_vendor_contracts(cell) -> tuple[str, ...] | None:
    """Vendor codes for the contracts DAL bound to this cell; None when it has no binding."""
    pairs = bound_canonical_contracts(cell)
    return None if pairs is None else tuple(pairs)


def vendor_contract_from_binding(contract: str) -> str:
    try:
        return vendor_contract_from_canonical(contract)
    except ValueError:
        raise ValueError(f"bound contract {contract!r} cannot be mapped to a vendor code") from None


def validate_daily_contract(
    trade_date: date, contract: str, *, historical_database: bool = False
) -> str:
    if type(trade_date) is not date:
        raise ValueError("commodity acquisition requires a date before Shanghai today")
    exchange, product, _ = _parse_vendor_contract(contract, trade_date)
    if exchange is Exchange.CFFEX:
        return product
    if historical_database:
        raise ValueError("commodity historical-database clocks are unsupported")
    if trade_date >= datetime.now(SHANGHAI).date():
        raise ValueError("commodity acquisition requires a date before Shanghai today")
    return product


class FieldSource(_Payload):
    endpoint: Nonempty
    source_field: Nonempty
    unit: Nonempty


class ContractDayRow(_Payload):
    day: date
    product: str
    symbol: PhysicalContractCode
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
    margin_rate_long: Positive | None
    margin_rate_short: Positive | None
    hedge_margin_rate_long: Positive | None
    hedge_margin_rate_short: Positive | None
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
        if self.product != contract_product(self.symbol, reference_date=self.day):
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
    contract: PhysicalContractCode
    rows: Annotated[tuple[ContractDayRow, ...], Field(min_length=1, max_length=1)]
    availability_convention: Literal["database-post-eod-not-real-time-arrival"] | None = None
    observed_at: AwareDatetime | None = None
    amount: Nonnegative | None = None
    amount_source: FieldSource | None = None
    amount_available_at: AwareDatetime | None = None
    response_sha256: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$")] = None

    @model_validator(mode="after")
    def validate_coordinates(self) -> Self:
        (row,) = self.rows
        if (row.day, row.symbol) != (self.trade_date, self.contract):
            raise ValueError("contract day row does not match the selected contract and trade date")
        if self.contract.endswith(".CFE"):
            if any(
                value is not None
                for value in (self.amount, self.amount_source, self.amount_available_at)
            ):
                raise ValueError("CFFEX samples use the separate turnover probe")
        else:
            if (
                self.availability_convention is not None
                or self.observed_at is None
                or self.response_sha256 is None
            ):
                raise ValueError(
                    "commodity samples require acquisition clocks and response evidence"
                )
            if (self.amount is None) != (self.amount_source is None):
                raise ValueError("commodity amount provenance must match its value")
            if self.amount is None:
                if self.amount_available_at is not None:
                    raise ValueError("missing commodity amount cannot carry a clock")
            elif self.amount_available_at is None or self.amount_available_at < self.observed_at:
                raise ValueError("commodity amount clock precedes acquisition")
            for name in row.active_fields():
                if getattr(row, name) is not None:
                    clock = row.availability[name]
                    if clock is None or clock < self.observed_at:
                        raise ValueError("commodity field clock precedes acquisition")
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
