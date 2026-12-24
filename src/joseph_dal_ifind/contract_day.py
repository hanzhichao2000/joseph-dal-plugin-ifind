"""Validated row model for a single supported physical futures contract and day."""

import re
from datetime import date, datetime, time
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from joseph_dal.contract_binding import current_contract_binding
from pydantic import AwareDatetime, Field, model_validator

from .model import Number, PhysicalContractCode, _Payload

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


PHYSICAL_DAILY_SYMBOL = re.compile(
    r"^(CFFEX|DCE|SHFE)\.([A-Za-z]{1,3})([0-9]{2}(?:0[1-9]|1[0-2]))$"
)
VENDOR_DAILY_SYMBOL = re.compile(r"^([A-Z]{1,3})([0-9]{2}(?:0[1-9]|1[0-2]))\.(CFE|DCE|SHF)$")
_EXCHANGE_SUFFIX = {"CFE": "CFFEX", "DCE": "DCE", "SHF": "SHFE"}
_SUFFIX_EXCHANGE = {value: key for key, value in _EXCHANGE_SUFFIX.items()}
_COMMODITY_PRODUCTS = {"SHFE": {"rb", "ag"}, "DCE": {"m", "cs"}}
CANONICAL_PRODUCT = re.compile(r"^(CFFEX|SHFE|DCE)\.[A-Za-z]{1,3}$")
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


def _parse_vendor_contract(contract: str) -> tuple[str, str, str]:
    match = VENDOR_DAILY_SYMBOL.fullmatch(contract)
    if match is None:
        raise ValueError("expected a supported physical futures contract")
    product, year_month, suffix = match.groups()
    exchange = _EXCHANGE_SUFFIX[suffix]
    normalized = product if exchange == "CFFEX" else product.lower()
    if exchange != "CFFEX" and normalized not in _COMMODITY_PRODUCTS[exchange]:
        raise ValueError("unsupported commodity product")
    return exchange, normalized, year_month


def canonical_physical_symbol(contract: str) -> str:
    """Normalize a supported vendor contract to its canonical physical identity."""
    exchange, product, year_month = _parse_vendor_contract(contract)
    return f"{exchange}.{product}{year_month}"


def vendor_contract_from_canonical(symbol: str) -> str:
    """Map a supported canonical physical identity to its vendor contract."""
    match = PHYSICAL_DAILY_SYMBOL.fullmatch(symbol)
    if match is None:
        raise ValueError("expected a supported canonical physical symbol; raw symbols are rejected")
    exchange, product, year_month = match.groups()
    if (exchange == "CFFEX" and not product.isupper()) or (
        exchange != "CFFEX" and product not in _COMMODITY_PRODUCTS.get(exchange, set())
    ):
        raise ValueError("unsupported canonical physical symbol")
    vendor_product = product if exchange == "CFFEX" else product.upper()
    return f"{vendor_product}{year_month}.{_SUFFIX_EXCHANGE[exchange]}"


def contract_product(contract: str) -> str:
    return _parse_vendor_contract(contract)[1]


def _parse_plan(contracts_by_day, *, execution_costs=False):
    """Normalize the optional vendor plan before computing the source identity."""
    if contracts_by_day is None:
        return None
    if not isinstance(contracts_by_day, dict):
        raise TypeError("contracts_by_day must map ISO dates to contract lists")
    if not contracts_by_day:
        return {}
    plan = {}
    for text, codes in contracts_by_day.items():
        if not isinstance(text, str):
            raise TypeError("contracts_by_day keys must be ISO dates")
        try:
            day = date.fromisoformat(text)
        except ValueError:
            # Preserve the exception types used by the two discovery paths.
            error = TypeError if execution_costs else ValueError
            raise error("contracts_by_day keys must be ISO dates") from None
        if day.isoformat() != text:
            raise ValueError("contracts_by_day keys must be canonical ISO dates")
        if (
            not isinstance(codes, (list, tuple))
            or not codes
            or any(not isinstance(code, str) for code in codes)
            or len(set(codes)) != len(codes)
        ):
            raise ValueError("contracts_by_day requires unique contracts per ISO date")
        for code in codes:
            if code.endswith(".CFE"):
                contract_product(code)
            elif execution_costs:
                raise ValueError("execution costs require physical CFFEX futures contracts")
        plan[day] = tuple(sorted(codes))
    return plan


def _plan_identity(plan):
    if plan is None:
        return None
    return {day.isoformat(): list(codes) for day, codes in sorted(plan.items())}


def canonical_contract_product(contract: str) -> str:
    """Map a supported vendor physical contract to its canonical product identity."""
    exchange, product, _ = _parse_vendor_contract(contract)
    return f"{exchange}.{product}"


def bare_product_replacement(symbol: str) -> str | None:
    if not isinstance(symbol, str) or not symbol or "." in symbol:
        return None
    if symbol in _BARE_COMMODITY_PRODUCTS:
        return _BARE_COMMODITY_PRODUCTS[symbol]
    if re.fullmatch(r"[A-Z]{1,3}", symbol):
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


def bound_vendor_contracts(cell) -> tuple[str, ...] | None:
    """Vendor codes for the contracts DAL bound to this cell; None when it has no binding."""
    binding = current_contract_binding()
    if binding is None or not isinstance(cell.symbol, str):
        return None
    if CANONICAL_PRODUCT.fullmatch(cell.symbol) is None:
        return None
    bound = binding.for_cell(cell)
    if bound is None:
        return None
    vendors = tuple(vendor_contract_from_binding(contract) for contract in bound)
    for contract, vendor in zip(bound, vendors, strict=True):
        if canonical_contract_product(vendor) != cell.symbol:
            raise ValueError(f"bound contract {contract!r} does not belong to {cell.symbol}")
    return vendors


def vendor_contract_from_binding(contract: str) -> str:
    try:
        return vendor_contract_from_canonical(contract)
    except ValueError:
        raise ValueError(f"bound contract {contract!r} cannot be mapped to a vendor code") from None


def validate_daily_contract(
    trade_date: date, contract: str, *, historical_database: bool = False
) -> str:
    product = contract_product(contract)
    if contract.endswith(".CFE"):
        return product
    if historical_database:
        raise ValueError("commodity historical-database clocks are unsupported")
    if type(trade_date) is not date or trade_date >= datetime.now(SHANGHAI).date():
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
