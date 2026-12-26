"""Evidence-driven V2 commodity catalog and D1 commodity daily reader for iFinD."""

import hashlib
import json
import logging
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from joseph_dal.coverage import CoverageCell
from joseph_dal.row_provider import RowFetchResult, RowProviderFactory, RowProviderSpec
from joseph_dal.schemas import default_registry

from .client import COMMODITY_DAILY_FIELDS, DAILY_ENDPOINT, IfindClient
from .contract_day import (
    SHANGHAI,
    bound_canonical_contracts,
    canonical_contract_product,
    canonical_physical_symbol,
    reject_bare_product,
    vendor_contract_from_canonical,
)
from .model import AUTH, CANONICAL_CONTRACT, CANONICAL_PRODUCT, EXCHANGE_SUFFIX, SECTOR_BLOCKS
from .providers import _digest_identity, _lazy_credentials
from .row_fetch import _cell_key

CAT_CAPABILITY = "future-contract-catalog"
BAR_CAPABILITY = "future-bar"
logger = logging.getLogger(__name__)

CAT_PROVIDER_ID = "ifind_commodity_contract_catalog"
BAR_PROVIDER_ID = "ifind_commodity_contract_day"

NO_TRADING_REASON = "expired_null_ohlc_no_trading"
UNSUPPORTED_EVIDENCE_REASON = "缺 typed listing/maturity/multiplier/tick_size 证据"
_CAT_VALUE_FIELDS = ("listing_date", "maturity_date", "multiplier", "tick_size")
_BAR_VALUE_FIELDS = ("open", "high", "low", "close", "volume", "open_interest", "settle", "amount")
_BLOCK_ID = re.compile(r"^0910[0-9]{5}$")
_DAILY_SOURCE_FIELD = {
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "volume": "volume",
    "open_interest": "openInterest",
    "settle": "settlement",
    "amount": "amount",
}


@dataclass(frozen=True)
class CommodityCatalogBuild:
    rows: list[dict]
    covered_empty: frozenset[CoverageCell]
    completeness: dict[CoverageCell, datetime]
    evidence: dict[CoverageCell, dict]
    unsupported: dict[str, dict[str, Any]]

    def fetch_result(self) -> RowFetchResult:
        return RowFetchResult(self.rows, self.covered_empty, completeness=self.completeness)


@dataclass(frozen=True)
class CommodityDailyBatch:
    rows: list[dict]
    no_trading: dict[CoverageCell, dict[str, Any]]
    rejected: dict[CoverageCell, str]

    def fetch_result(self) -> RowFetchResult:
        return RowFetchResult(self.rows)


def _iso_date(value: Any, label: str) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{label} must be a canonical ISO date: {value!r}") from None
        if parsed.isoformat() != value:
            raise ValueError(f"{label} must be a canonical ISO date: {value!r}")
        return parsed
    raise ValueError(f"{label} must be a date: {value!r}")


def _optional_date(value: Any, label: str) -> date | None:
    return None if value is None else _iso_date(value, label)


def _aware_clock(value: Any, label: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{label} must be an ISO datetime: {value!r}") from None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware datetime")
    return value


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _optional_positive(value: Any, label: str) -> float | None:
    if value is None:
        return None
    number = _number(value)
    if number is None or number <= 0:
        raise ValueError(f"mapping {label} must be a positive finite number: {value!r}")
    return number


def validate_commodity_block_mapping(data: Any) -> dict:
    """Validate and normalize pinned sector block mapping evidence (no vendor calls)."""
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("block mapping evidence requires integer version 1")
    captured = _aware_clock(data.get("captured_at"), "mapping captured_at")
    check_date = _iso_date(data.get("check_date"), "mapping check_date")
    mixed_raw = data.get("mixed_tokens")
    if not isinstance(mixed_raw, (list, tuple)) or any(
        not isinstance(token, str) or not token for token in mixed_raw
    ):
        raise ValueError("mapping mixed_tokens must be a list of non-empty strings")
    mixed_tokens = tuple(sorted(set(mixed_raw)))
    products_raw = data.get("products")
    if not isinstance(products_raw, dict) or not products_raw:
        raise ValueError("block mapping evidence requires a non-empty products object")

    products = {}
    for product, entry in sorted(products_raw.items()):
        if not isinstance(product, str) or not product:
            raise ValueError(f"invalid mapping product key {product!r}")
        if product.startswith("GFEX."):
            raise ValueError(f"GFEX is unregistered in this plugin (D3): {product!r}")
        if CANONICAL_PRODUCT.fullmatch(product) is None:
            raise ValueError(f"mapping product must be canonical exchange-qualified: {product!r}")
        exchange = product.split(".", 1)[0]
        if exchange not in EXCHANGE_SUFFIX or exchange == "CFFEX":
            raise ValueError(f"unregistered or non-commodity exchange in product {product!r}")
        if not isinstance(entry, dict):
            raise TypeError(f"mapping product entry must be an object: {product}")
        block_id = entry.get("block_id")
        if not isinstance(block_id, str) or _BLOCK_ID.fullmatch(block_id) is None:
            raise ValueError(
                f"product {product} requires a verified 0910 block id, got {block_id!r}"
            )
        block_path = entry.get("block_path")
        if block_path is not None and (
            not isinstance(block_path, str)
            or not block_path.startswith("商品与期货->")
            or len(block_path.split("->")) != 3
        ):
            raise ValueError(f"product {product} block_path must be a three-segment commodity path")
        prod_clock = (
            _aware_clock(entry["captured_at"], f"{product} captured_at")
            if entry.get("captured_at") is not None
            else captured
        )
        prod_listing = _optional_date(entry.get("listing_date"), f"{product} listing_date")
        mixed_observed = entry.get("mixed_observed") or ()
        if not isinstance(mixed_observed, (list, tuple)) or any(
            not isinstance(code, str) or not code for code in mixed_observed
        ):
            raise ValueError(f"{product} mixed_observed must list observed code strings")

        contracts_raw = entry.get("contracts")
        if not isinstance(contracts_raw, (list, tuple)) or not contracts_raw:
            raise ValueError(f"product {product} mapping contracts must be a non-empty list")
        contracts = []
        seen = set()
        for item in contracts_raw:
            if not isinstance(item, dict) or not isinstance(item.get("vendor"), str):
                raise TypeError(f"{product} contract entries require a vendor code string")
            vendor = item["vendor"]
            maturity = _optional_date(item.get("maturity_date"), f"{vendor} maturity_date")
            listing = _optional_date(item.get("listing_date"), f"{vendor} listing_date")
            # canonical_physical_symbol validates suffix registration, month shape and
            # joseph-api normalization, and cross-checks CZCE three-digit codes against maturity.
            canonical_physical_symbol(vendor, reference_date=check_date, maturity_date=maturity)
            if canonical_contract_product(vendor, reference_date=check_date) != product:
                raise ValueError(
                    f"mapping contract {vendor!r} does not belong to product {product}"
                )
            if vendor in seen:
                raise ValueError(f"duplicate mapping contract {vendor!r} in {product}")
            seen.add(vendor)
            if listing is not None and maturity is not None and listing > maturity:
                raise ValueError(f"{vendor} listing_date follows maturity_date")
            contracts.append(
                {
                    "vendor": vendor,
                    "listing_date": listing,
                    "maturity_date": maturity,
                    "multiplier": _optional_positive(item.get("multiplier"), "multiplier"),
                    "tick_size": _optional_positive(item.get("tick_size"), "tick_size"),
                }
            )
        products[product] = {
            "block_id": block_id,
            "block_path": block_path,
            "listing_date": prod_listing,
            "captured_at": prod_clock,
            "mixed_observed": tuple(mixed_observed),
            "contracts": tuple(contracts),
        }
    return {
        "version": 1,
        "check_date": check_date,
        "captured_at": captured,
        "mixed_tokens": mixed_tokens,
        "products": products,
    }


def load_commodity_block_mapping(path: str | Path, mapping_sha256: str) -> dict:
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != mapping_sha256:
        raise ValueError("block mapping evidence digest mismatch")
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("block mapping evidence must be UTF-8 JSON") from None
    return validate_commodity_block_mapping(data)


def _validate_catalog_cell(cell) -> None:
    if cell.capability_id != CAT_CAPABILITY or type(cell.day) is not date:
        raise ValueError(f"expected dated {CAT_CAPABILITY} cells")
    symbol = cell.symbol
    reject_bare_product(symbol)
    if not isinstance(symbol, str):
        raise TypeError(f"expected canonical commodity catalog product cell, got {symbol!r}")
    if symbol.startswith("GFEX."):
        raise ValueError(f"GFEX is unregistered in this plugin (D3): {symbol!r}")
    if CANONICAL_PRODUCT.fullmatch(symbol) is None:
        raise ValueError(f"expected canonical commodity catalog product cell, got {symbol!r}")
    exchange = symbol.split(".", 1)[0]
    if exchange not in EXCHANGE_SUFFIX or exchange == "CFFEX":
        raise ValueError(f"unsupported commodity catalog exchange in {symbol!r}")
    if cell.day >= datetime.now(SHANGHAI).date():
        raise ValueError(f"commodity catalog requires a date before Shanghai today: {cell.day}")


def build_commodity_catalog(mapping: dict, cells, *, mapping_sha256: str) -> CommodityCatalogBuild:
    """Build v2 catalog rows, explicit pre-listing empty cells and completeness clocks."""
    mapping = validate_commodity_block_mapping(mapping)
    cells = frozenset(cells)
    for cell in cells:
        _validate_catalog_cell(cell)
        if cell.symbol not in SECTOR_BLOCKS:
            raise ValueError(f"commodity product {cell.symbol!r} is not an enabled product")
        if cell.symbol not in mapping["products"]:
            raise ValueError(f"no verified commodity block mapping for product {cell.symbol!r}")

    by_product = defaultdict(list)
    for cell in sorted(cells, key=lambda item: (item.day, item.symbol)):
        by_product[cell.symbol].append(cell)

    rows = []
    covered_empty = set()
    completeness = {}
    evidence = {}
    unsupported = {}
    for product, product_cells in sorted(by_product.items()):
        entry = mapping["products"][product]
        base_evidence = {
            "block_id": entry["block_id"],
            "block_path": entry["block_path"],
            "check_date": mapping["check_date"].isoformat(),
            "mapping_sha256": mapping_sha256,
            "mixed_tokens": list(mapping["mixed_tokens"]),
            "mixed_observed": list(entry["mixed_observed"]),
        }
        missing_fields = [
            name
            for name in _CAT_VALUE_FIELDS
            if any(contract[name] is None for contract in entry["contracts"])
        ]
        if missing_fields:
            unsupported[product] = {
                "product": product,
                "status": "unsupported",
                "reason": UNSUPPORTED_EVIDENCE_REASON,
                "missing_fields": list(missing_fields),
                "block_id": entry["block_id"],
                "cells": list(product_cells),
            }
            logger.warning(
                "commodity catalog product %s unsupported: %s (missing_fields=%s)",
                product,
                UNSUPPORTED_EVIDENCE_REASON,
                ",".join(missing_fields),
            )
            for cell in product_cells:
                evidence[cell] = {
                    **base_evidence,
                    "status": "unsupported",
                    "reason": UNSUPPORTED_EVIDENCE_REASON,
                    "missing_fields": list(missing_fields),
                    "excluded": [],
                }
            continue

        clock = entry["captured_at"]
        for cell in product_cells:
            excluded = []
            cell_rows = []
            product_pre_listing = (
                entry["listing_date"] is not None and cell.day < entry["listing_date"]
            )
            for contract in entry["contracts"]:
                vendor = contract["vendor"]
                if product_pre_listing:
                    excluded.append((vendor, "pre_listing"))
                    continue
                listing, maturity = contract["listing_date"], contract["maturity_date"]
                if listing is not None and cell.day < listing:
                    excluded.append((vendor, "pre_listing"))
                    continue
                if maturity is not None and cell.day > maturity:
                    excluded.append((vendor, "matured"))
                    continue
                symbol = canonical_physical_symbol(
                    vendor, reference_date=cell.day, maturity_date=maturity
                )
                if symbol[:-4] != product:
                    raise ValueError(f"canonical symbol {symbol} differs from product {product}")
                values = {
                    "product": product,
                    "listing_date": listing,
                    "maturity_date": maturity,
                    "multiplier": contract["multiplier"],
                    "tick_size": contract["tick_size"],
                }
                field_known_at = {k: clock for k, v in values.items() if v is not None}
                known = max(field_known_at.values())
                cell_rows.append(
                    {
                        **values,
                        "day": cell.day,
                        "symbol": symbol,
                        "timestamp": known,
                        "known_at": known,
                        "field_known_at": field_known_at,
                        "observed_at": clock.isoformat(),
                        "provenance": {
                            k: {
                                "source": "sector-block-mapping",
                                "block_id": entry["block_id"],
                                "check_date": mapping["check_date"].isoformat(),
                            }
                            for k in field_known_at
                        },
                        "missing": [k for k in _CAT_VALUE_FIELDS if values[k] is None],
                        "block_id": entry["block_id"],
                        "mapping_sha256": mapping_sha256,
                    }
                )
            if not cell_rows:
                covered_empty.add(cell)
            completeness[cell] = clock
            item_evidence = {
                **base_evidence,
                "status": "supported",
                "excluded": list(excluded),
                "completeness_at": clock.isoformat(),
            }
            if not cell_rows:
                item_evidence["empty_reason"] = (
                    "pre_listing"
                    if excluded and all(reason == "pre_listing" for _, reason in excluded)
                    else "no_active_contracts"
                )
            evidence[cell] = item_evidence
            rows.extend(cell_rows)
    return CommodityCatalogBuild(
        rows, frozenset(covered_empty), completeness, evidence, unsupported
    )


def _create_commodity_catalog(
    *,
    mapping_path: str | None = None,
    mapping_sha256: str | None = None,
) -> RowProviderSpec:
    if not isinstance(mapping_path, str) or not mapping_path:
        raise ValueError("mapping_path must be a non-empty path string")
    if not isinstance(mapping_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", mapping_sha256) is None:
        raise ValueError("mapping_sha256 must be a lowercase hex SHA-256 digest")
    schema = default_registry().for_capability(CAT_CAPABILITY)

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return RowFetchResult(())
        mapping = load_commodity_block_mapping(mapping_path, mapping_sha256)
        return build_commodity_catalog(mapping, cells, mapping_sha256=mapping_sha256).fetch_result()

    return RowProviderSpec(
        provider_id=CAT_PROVIDER_ID,
        capability_id=CAT_CAPABILITY,
        fields=schema.fields,
        pit_fields=schema.pit_fields,
        fetch=fetch,
        cell_key=_cell_key(CAT_CAPABILITY),
        source_identity=_digest_identity(
            CAT_PROVIDER_ID,
            {"commodity_v2_catalog": 1, "mapping_sha256": mapping_sha256},
        ),
        evidence_ref={"mapping_sha256": mapping_sha256},
    )


def _daily_values(raw: dict) -> dict:
    return {
        "open": raw.get("open"),
        "high": raw.get("high"),
        "low": raw.get("low"),
        "close": raw.get("close"),
        "volume": raw.get("volume"),
        "open_interest": raw["open_interest"]
        if "open_interest" in raw
        else raw.get("openInterest"),
        "settle": raw["settle"] if "settle" in raw else raw.get("settlement"),
        "amount": raw.get("amount"),
    }


def classify_commodity_daily_row(
    raw: dict, *, day: date, symbol: str, product: str, observed_at: datetime
) -> tuple[str, Any]:
    """Classify one vendor daily row: ok bar, no-trading exclusion, or cell rejection detail.

    Close and settlement validity is checked first: a null-OHLC / zero-open-interest
    shell is only a no-trading day when both close and settlement are valid.
    """
    values = _daily_values(raw)
    close_v = _number(values["close"])
    if close_v is None or close_v <= 0:
        return "rejected", f"invalid close {values['close']!r}"
    settle_v = _number(values["settle"])
    if settle_v is None or settle_v <= 0:
        return "rejected", f"invalid settlement {values['settle']!r}"

    volume_v = _number(values["volume"])
    if values["volume"] is not None and (volume_v is None or volume_v < 0):
        return "rejected", f"volume inconsistent with close/settlement: {values['volume']!r}"
    oi_v = _number(values["open_interest"])
    if values["open_interest"] is not None and (oi_v is None or oi_v < 0):
        return (
            "rejected",
            f"open_interest inconsistent with close/settlement: {values['open_interest']!r}",
        )

    parsed_ohlc = {}
    for name in ("open", "high", "low"):
        num = _number(values[name]) if values[name] is not None else None
        if values[name] is not None and (num is None or num <= 0):
            return "rejected", f"invalid {name} price {values[name]!r}"
        parsed_ohlc[name] = num
    prices = [v for v in (*parsed_ohlc.values(), close_v) if v is not None]
    if prices and (
        (parsed_ohlc["low"] is not None and parsed_ohlc["low"] != min(prices))
        or (parsed_ohlc["high"] is not None and parsed_ohlc["high"] != max(prices))
    ):
        return "rejected", "invalid daily price range"

    amount_v = _number(values["amount"])
    if values["amount"] is not None and (amount_v is None or amount_v < 0):
        return "rejected", f"invalid amount {values['amount']!r}"

    if values["open"] is None and values["high"] is None and values["low"] is None and oi_v == 0:
        return (
            "no_trading",
            {
                "day": day,
                "symbol": symbol,
                "status": "no_trading",
                "reason": NO_TRADING_REASON,
                "close": close_v,
                "settle": settle_v,
                "volume": volume_v,
                "open_interest": oi_v,
                "observed_at": observed_at,
            },
        )

    out = {
        **parsed_ohlc,
        "close": close_v,
        "volume": volume_v,
        "open_interest": oi_v,
        "settle": settle_v,
        "amount": amount_v,
    }
    field_known_at = {k: observed_at for k, v in out.items() if v is not None}
    known = max(field_known_at.values())
    row = {
        **out,
        "day": day,
        "symbol": symbol,
        "product": product,
        "known_at": known,
        "timestamp": known,
        "field_known_at": field_known_at,
        "observed_at": observed_at.isoformat(),
        "provenance": {
            k: {
                "endpoint": DAILY_ENDPOINT,
                "source_field": _DAILY_SOURCE_FIELD[k],
                "unit": "ifind-native",
            }
            for k in field_known_at
        },
        "amount_basis": "vendor_reported" if amount_v is not None else None,
        "amount_exact": None,
        "amount_estimator": None,
        "amount_estimator_version": None,
        "amount_derived_from": None,
    }
    row["missing"] = [
        name
        for name in (
            "product",
            *_BAR_VALUE_FIELDS,
            "amount_basis",
            "amount_derived_from",
            "amount_estimator",
            "amount_estimator_version",
            "amount_exact",
        )
        if row.get(name) is None
    ]
    return "ok", row


def _canonical_from_vendor_row(raw: dict, day: date) -> str:
    canonical = raw.get("symbol")
    if isinstance(canonical, str) and CANONICAL_CONTRACT.fullmatch(canonical):
        vendor_contract_from_canonical(canonical)
        return canonical
    code = raw.get("code") or raw.get("thscode") or canonical
    if not isinstance(code, str):
        raise TypeError("daily vendor row requires a contract code")
    maturity = _optional_date(raw.get("maturity_date"), "maturity_date")
    return canonical_physical_symbol(code, reference_date=day, maturity_date=maturity)


def parse_commodity_daily_batch(
    rows, *, observed_at: datetime | None = None
) -> CommodityDailyBatch:
    """Parse vendor daily rows offline with D1 per-cell semantics (never abort the batch on values)."""
    stamp = _aware_clock(datetime.now(UTC) if observed_at is None else observed_at, "observed_at")
    accepted = {}
    no_trading = {}
    rejected = {}
    for raw in rows:
        if not isinstance(raw, dict):
            raise TypeError("daily vendor rows must be mappings")
        day = _iso_date(raw.get("day"), "daily row day")
        symbol = _canonical_from_vendor_row(raw, day)
        cell = CoverageCell(BAR_CAPABILITY, day, symbol)
        if cell in accepted or cell in no_trading or cell in rejected:
            accepted.pop(cell, None)
            no_trading.pop(cell, None)
            rejected[cell] = f"{symbol} {day.isoformat()}: duplicate daily rows for cell"
            continue
        kind, payload = classify_commodity_daily_row(
            raw, day=day, symbol=symbol, product=symbol[:-4], observed_at=stamp
        )
        if kind == "ok":
            accepted[cell] = payload
        elif kind == "no_trading":
            no_trading[cell] = payload
        else:
            rejected[cell] = f"{symbol} {day.isoformat()}: {payload}"
    return CommodityDailyBatch(list(accepted.values()), no_trading, rejected)


def _vendor_rows_for_day(response: Any, vendor_codes: tuple[str, ...], day: date) -> dict:
    if not isinstance(response, dict) or not isinstance(response.get("tables"), list):
        raise TypeError("vendor daily response tables missing")
    by_vendor = defaultdict(list)
    day_text = day.isoformat()
    for series in response["tables"]:
        code = series.get("thscode") if isinstance(series, dict) else None
        if code not in vendor_codes:
            continue
        times = series.get("time")
        table = series.get("table")
        if (
            not isinstance(times, list)
            or not isinstance(table, dict)
            or any(
                not isinstance(table.get(name), list) or len(table[name]) != len(times)
                for name in COMMODITY_DAILY_FIELDS
            )
        ):
            raise ValueError(f"vendor daily table shape invalid for {code}")
        for index, stamp in enumerate(times):
            if stamp == day_text and date.fromisoformat(stamp) == day:
                values = {name: table[name][index] for name in COMMODITY_DAILY_FIELDS}
                by_vendor[code].append(values)
    return by_vendor


def _create_commodity_daily(*, credentials) -> RowProviderSpec:
    resolve_token, auth_source = _lazy_credentials(credentials)
    schema = default_registry().for_capability(BAR_CAPABILITY)

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return RowFetchResult(())
        plan = defaultdict(lambda: defaultdict(list))
        for cell in sorted(cells, key=lambda item: (item.day, str(item.symbol))):
            if cell.capability_id != BAR_CAPABILITY or type(cell.day) is not date:
                raise ValueError(f"expected dated {BAR_CAPABILITY} cells")
            symbol = cell.symbol
            reject_bare_product(symbol)
            if not isinstance(symbol, str):
                raise TypeError(f"commodity daily cell requires a symbol: {symbol!r}")
            if symbol.startswith("GFEX.") or symbol.endswith(".GFE"):
                raise ValueError(f"GFEX is unregistered in this plugin (D3): {symbol!r}")
            if cell.day >= datetime.now(SHANGHAI).date():
                raise ValueError(
                    f"commodity daily requires a date before Shanghai today: {cell.day}"
                )
            pairs = bound_canonical_contracts(cell)
            if pairs is not None:
                if not pairs:
                    raise ValueError(f"no bound contracts for {cell.symbol} on {cell.day}")
                targets = [(vendor, canon) for vendor, canon in sorted(pairs.items())]
            else:
                vendor = vendor_contract_from_canonical(symbol)
                targets = [(vendor, symbol)]
            for vendor, canonical in targets:
                if vendor.endswith(".CFE"):
                    raise ValueError(f"commodity daily excludes CFFEX contract {vendor!r}")
                subject = symbol if symbol != canonical else None
                plan[cell.day][vendor].append((canonical, cell, subject))

        client = IfindClient(resolve_token())
        out_rows = []
        emitted_cells = set()
        for day, vendor_map in sorted(plan.items(), key=lambda item: item[0]):
            codes = tuple(sorted(vendor_map))
            try:
                response = client._query(
                    DAILY_ENDPOINT,
                    {
                        "codes": ",".join(codes),
                        "indicators": ",".join(COMMODITY_DAILY_FIELDS),
                        "startdate": day.isoformat(),
                        "enddate": day.isoformat(),
                        "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
                    },
                )
                observed = datetime.now(UTC)
                by_vendor = _vendor_rows_for_day(response, codes, day)
            except (TypeError, ValueError, KeyError) as error:
                logger.warning("commodity daily response invalid for %s: %s", day, error)
                continue
            for vendor, targets in sorted(vendor_map.items()):
                found = by_vendor.get(vendor, [])
                for canonical, cell, subject in targets:
                    if len(found) != 1:
                        logger.warning(
                            "commodity daily cell %s rejected: expected one vendor row for %s, got %d",
                            cell,
                            vendor,
                            len(found),
                        )
                        continue
                    kind, payload = classify_commodity_daily_row(
                        found[0],
                        day=day,
                        symbol=canonical,
                        product=canonical[:-4],
                        observed_at=observed,
                    )
                    if kind == "ok" and cell not in emitted_cells:
                        row = dict(payload)
                        if subject is not None:
                            row["subject"] = subject
                        out_rows.append(row)
                        emitted_cells.add(cell)
                    elif kind == "no_trading" and cell not in emitted_cells:
                        logger.info(
                            "commodity daily cell %s excluded as no-trading (uncovered gap): %s",
                            cell,
                            payload["reason"],
                        )
                    elif kind == "rejected":
                        logger.warning("commodity daily cell %s rejected: %s", cell, payload)
        return RowFetchResult(out_rows)

    return RowProviderSpec(
        provider_id=BAR_PROVIDER_ID,
        capability_id=BAR_CAPABILITY,
        fields=schema.fields,
        pit_fields=schema.pit_fields,
        fetch=fetch,
        cell_key=_cell_key(BAR_CAPABILITY),
        auth_source=auth_source,
        source_identity=_digest_identity(BAR_PROVIDER_ID, {"commodity_v2_daily": 1, "rule": "D1"}),
    )


COMMODITY_DAL_PROVIDERS = {
    CAT_PROVIDER_ID: RowProviderFactory(CAT_PROVIDER_ID, CAT_CAPABILITY, _create_commodity_catalog),
    BAR_PROVIDER_ID: RowProviderFactory(
        BAR_PROVIDER_ID, BAR_CAPABILITY, _create_commodity_daily, credential_declaration=AUTH
    ),
}
