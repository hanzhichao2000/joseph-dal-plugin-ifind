"""Canonical iFinD row decoders and DAL row-provider helpers."""

import math
import re
from datetime import UTC, date, datetime

from joseph_dal.capability_ids import (
    CONTRACT_OBSERVATION,
    EXECUTION_COSTS,
    FUTURE_BAR,
    FUTURE_BAR_MINUTE,
    FUTURE_CONTRACT_CATALOG,
    FUTURE_MEMBER_POSITIONS,
    INDEX_CONSTITUENTS,
    SPOT_BAR,
    SPOT_BAR_MINUTE,
    TRADING_CALENDAR,
)
from joseph_dal.coverage import CoverageCell
from joseph_dal.row_provider import RowFetchResult, RowProviderSpec
from joseph_dal.row_registration import register_row_provider
from joseph_dal.schemas import (
    AMOUNT_ESTIMATOR_ID,
    AMOUNT_ESTIMATOR_INPUTS,
    AMOUNT_ESTIMATOR_VERSION,
    default_registry,
    validate_capability_id,
)

from .catalog import SECTOR_BLOCKS
from .client import DAILY_ENDPOINT, IfindError, _daily_tables, _single_value
from .contract_day import (
    CANONICAL_PRODUCT,
    DAY_FIELDS,
    OPTIONAL_DAY_FIELDS,
    SHANGHAI,
    bound_canonical_contracts,
    bound_vendor_contracts,
    canonical_contract_product,
    canonical_physical_symbol,
    contract_product,
    reject_bare_product,
    reject_commodity_product_batch,
    validate_daily_contract,
    vendor_contract_from_canonical,
)
from .index_identity import INDEX_PRODUCTS, validate_index_symbol

_DAILY_MISSING = ("adj_close", "dividend", "split", "payment")


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError("expected a canonical ISO date")
        return parsed
    raise ValueError("row requires a canonical date")


def _lookup_day(mapping, day):
    if day in mapping:
        return mapping[day]
    if day.isoformat() in mapping:
        return mapping[day.isoformat()]
    return None


def _row_clock(value, default):
    if value is None:
        return default
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("row clock must be timezone-aware")
    return value


def probe_turnover(client, day, contracts):
    """Request turnover separately; a malformed or failed request is not absence evidence."""
    response = client._query(
        DAILY_ENDPOINT,
        {
            "codes": ",".join(contracts),
            "indicators": "amount",
            "startdate": day.isoformat(),
            "enddate": day.isoformat(),
            "functionpara": {"Interval": "D", "Fill": "Omit"},
        },
    )
    try:
        tables = _daily_tables(response, contracts, day.isoformat())
        result = {}
        for code in contracts:
            table = tables[code]
            value = _single_value(table, "amount") if "amount" in table else None
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value) or value < 0
            ):
                raise ValueError("invalid turnover")
            result[code] = value
        return result
    except (KeyError, TypeError, ValueError, OverflowError):
        raise IfindError("iFinD returned invalid turnover probe data") from None


def fetch_contract_day(cells, *, client, contracts_by_cell, historical_database=False):
    """Fetch future-bar rows for product-batch or canonical physical daily cells."""
    cells = frozenset(cells)
    defer = False
    for cell in cells:
        if (
            cell.capability_id != FUTURE_BAR
            or cell.day is None
            or not isinstance(cell.symbol, str)
            or not cell.symbol
        ):
            raise ValueError("expected dated future-bar product or canonical physical cells")
        if isinstance(cell.symbol, str):
            reject_bare_product(cell.symbol)
        contracts = tuple(sorted(set(contracts_by_cell.get(cell, ()))))
        if bound_vendor_contracts(cell) is None:
            reject_commodity_product_batch(cell.symbol)
        if CANONICAL_PRODUCT.fullmatch(cell.symbol):
            if not contracts or (
                bound_vendor_contracts(cell) is None
                and any(not code.endswith(".CFE") for code in contracts)
            ):
                raise ValueError("commodity product-batch cells are unsupported")
            defer = defer or any(not code.endswith(".CFE") for code in contracts)
            if any(
                canonical_contract_product(code, reference_date=cell.day) != cell.symbol
                for code in contracts
            ):
                raise ValueError("contracts must match the requested product")
        else:
            vendor = vendor_contract_from_canonical(cell.symbol)
            defer = defer or not vendor.endswith(".CFE")
            if contracts != (vendor,):
                raise ValueError("physical daily cell requires exactly its configured contract")
            validate_daily_contract(cell.day, vendor, historical_database=historical_database)
    commodity_pairs = sorted(
        {
            (cell.day, code)
            for cell in cells
            for code in contracts_by_cell.get(cell, ())
            if not code.endswith(".CFE")
        }
    )
    commodity_samples = {}
    if commodity_pairs:
        fetched = client.fetch_commodity_days(
            commodity_pairs, historical_database=historical_database
        )
        for sample in fetched:
            key = (sample.trade_date, sample.contract)
            if key in commodity_samples:
                raise ValueError("duplicate commodity sample from batch client")
            commodity_samples[key] = sample
        if set(commodity_samples) != set(commodity_pairs):
            raise ValueError("commodity batch response does not match requested pairs")
    buffered = []
    for cell in sorted(cells, key=lambda c: (c.day, c.symbol or "")):
        if (
            cell.capability_id != FUTURE_BAR
            or cell.day is None
            or not isinstance(cell.symbol, str)
            or not cell.symbol
        ):
            raise ValueError(
                "expected dated future-bar product or canonical physical cells such as CFFEX.IF2612"
            )
        contracts = tuple(sorted(set(contracts_by_cell.get(cell, ()))))
        canonical_by_vendor = None
        if CANONICAL_PRODUCT.fullmatch(cell.symbol):
            binding = "product"
            product = cell.symbol
            if not contracts or any(
                canonical_contract_product(code, reference_date=cell.day) != product
                for code in contracts
            ):
                raise ValueError("contracts must match the requested product")
            if len({code.rsplit(".", 1)[-1] for code in contracts}) != 1:
                raise ValueError("ambiguous product cell across exchanges")
            canonical_by_vendor = bound_canonical_contracts(cell)
        else:
            vendor = vendor_contract_from_canonical(cell.symbol)
            binding = "physical"
            product = canonical_contract_product(vendor, reference_date=cell.day)
            if contracts != (vendor,):
                raise ValueError("physical daily cell requires exactly its configured contract")
        turnover = (
            probe_turnover(client, cell.day, contracts)
            if all(code.endswith(".CFE") for code in contracts)
            else {}
        )
        if all(code.endswith(".CFE") for code in contracts):
            samples = client.fetch_contract_days(
                cell.day, contracts, historical_database=historical_database
            )
        else:
            samples = tuple(commodity_samples[(cell.day, code)] for code in contracts)
        if {sample.contract for sample in samples} != set(contracts) or len(samples) != len(
            contracts
        ):
            raise ValueError("contract day response does not match requested contracts")
        for sample in samples:
            source = sample.rows[0]
            if source.day != cell.day or source.symbol != sample.contract:
                raise ValueError("contract day response has mismatched coordinates")
            if binding == "physical":
                symbol = cell.symbol
            elif canonical_by_vendor is not None:
                symbol = canonical_by_vendor[sample.contract]
            elif sample.contract.endswith(".CZC"):
                raise ValueError(
                    "Zhengzhou product cells require a DAL catalog binding for identity"
                )
            else:
                symbol = canonical_physical_symbol(sample.contract, reference_date=cell.day)
            if (
                source.product != contract_product(source.symbol, reference_date=cell.day)
                or canonical_contract_product(source.symbol, reference_date=cell.day) != product
            ):
                raise ValueError("contract day response product mismatch")
            row = {name: getattr(source, name) for name in DAY_FIELDS}
            active = [*DAY_FIELDS, *OPTIONAL_DAY_FIELDS]
            if historical_database:
                clocks = {
                    name: source.availability.get(name)
                    for name in active
                    if getattr(source, name) is not None
                }
                if any(clock is None or clock.utcoffset() is None for clock in clocks.values()):
                    raise ValueError("contract day visibility is unavailable")
            else:
                observed = _row_clock(sample.observed_at, datetime.now(UTC))
                clocks = {
                    name: _row_clock(source.availability.get(name), observed)
                    for name in active
                    if getattr(source, name) is not None
                }
            known_at = max(
                clocks.values(), default=_row_clock(sample.observed_at, datetime.now(UTC))
            )
            row.update(
                day=cell.day,
                symbol=symbol,
                product=product,
                **{name: getattr(source, name) for name in OPTIONAL_DAY_FIELDS},
                known_at=known_at,
                timestamp=known_at,
                field_known_at=clocks,
                provenance={
                    name: value.model_dump(mode="json") for name, value in source.provenance.items()
                },
                observed_at=(
                    sample.observed_at.astimezone(UTC).isoformat()
                    if sample.observed_at is not None
                    else None
                ),
                availability_convention=sample.availability_convention,
                response_sha256=getattr(sample, "response_sha256", None),
            )
            if source.symbol.endswith(".CFE"):
                amount = turnover[source.symbol]
            else:
                amount = sample.amount
                if amount is not None:
                    amount_clock = _row_clock(sample.amount_available_at, None)
                    known_at = max(known_at, amount_clock)
                    row["known_at"] = row["timestamp"] = known_at
                    row["provenance"]["amount"] = sample.amount_source.model_dump(mode="json")
            basis = "vendor_reported" if amount is not None else None
            metadata = dict.fromkeys(
                (
                    "amount_derived_from",
                    "amount_estimator",
                    "amount_estimator_version",
                    "amount_exact",
                )
            )
            if (
                source.symbol.endswith(".CFE")
                and amount is None
                and all(row.get(name) is not None for name in AMOUNT_ESTIMATOR_INPUTS)
            ):
                amount = (
                    row["volume"]
                    * row["multiplier"]
                    * (row["high"] + row["low"] + row["close"])
                    / 3
                )
                if not math.isfinite(amount):
                    raise ValueError("estimated amount is not finite")
                basis = "estimated"
                metadata.update(
                    amount_derived_from=list(AMOUNT_ESTIMATOR_INPUTS),
                    amount_estimator=AMOUNT_ESTIMATOR_ID,
                    amount_estimator_version=AMOUNT_ESTIMATOR_VERSION,
                    amount_exact=False,
                )
            row.update(amount=amount, amount_basis=basis, **metadata)
            if amount is not None:
                row["field_known_at"] = {**row["field_known_at"], "amount": known_at}
            missing = [
                name for name in (*DAY_FIELDS, *OPTIONAL_DAY_FIELDS, "amount") if row[name] is None
            ]
            if binding == "product":
                row["subject"] = product
            if missing:
                row["missing"] = missing
            if defer:
                buffered.append(row)
            else:
                yield row
    if defer:
        yield from buffered


def fetch_calendar(cells, *, client, marketcode="212020001"):
    """Fetch a bounded calendar range once and emit only requested days."""
    cells = frozenset(cells)
    for cell in cells:
        if cell.capability_id != TRADING_CALENDAR or cell.day is None or cell.symbol is not None:
            raise ValueError("expected dated calendar cells without symbols")
    if not cells:
        return
    days = {cell.day for cell in cells}
    sample = client.fetch_calendar(min(days), max(days), marketcode=marketcode)
    for source in sample.rows:
        if source.day in days:
            yield {
                "day": source.day,
                "symbol": None,
                "timestamp": source.timestamp,
                "known_at": source.known_at,
                "field_known_at": {"is_trading": source.known_at},
                "is_trading": source.is_trading,
                "observed_at": sample.observed_at,
                "availability_convention": sample.availability_convention,
                "calendar_marketcode": sample.marketcode,
                "calendar_evidence": [item.model_dump(mode="json") for item in sample.evidence],
            }


_CONTRACT_BAR_INTERVALS = {FUTURE_BAR_MINUTE: (1, 5), SPOT_BAR_MINUTE: (5,)}


def fetch_bars(cells, *, client, instruments, intervals, historical_database=False):
    """Fetch explicit instrument and interval mappings for minute cells."""
    demands = []
    for cell in sorted(cells, key=lambda c: (c.day, c.symbol or "", c.interval or 0)):
        if (
            cell.capability_id not in (FUTURE_BAR_MINUTE, SPOT_BAR_MINUTE)
            or not cell.symbol
            or not cell.day
            or cell.interval not in _CONTRACT_BAR_INTERVALS.get(cell.capability_id, ())
        ):
            raise ValueError(
                "expected dated product cells with a supported explicit interval; "
                f"got interval {cell.interval!r}"
            )
        if cell not in instruments:
            raise ValueError("missing instrument mapping for requested cell")
        if cell not in intervals:
            raise ValueError("missing interval mapping for requested cell")
        instrument = instruments[cell]
        start, end = intervals[cell]
        if cell.capability_id == FUTURE_BAR_MINUTE:
            reject_bare_product(cell.symbol)
            reject_commodity_product_batch(cell.symbol)
            if re.fullmatch(r"CFFEX\.[A-Z]{1,3}", cell.symbol):
                if canonical_contract_product(instrument, reference_date=cell.day) != cell.symbol:
                    raise ValueError("contract does not match product")
            else:
                vendor = vendor_contract_from_canonical(cell.symbol)
                validate_daily_contract(cell.day, vendor, historical_database=historical_database)
                if not vendor.endswith(".CFE"):
                    raise ValueError("unsupported DCE/SHFE production acquisition; expected CFFEX")
                if instrument != vendor:
                    raise ValueError("contract does not match physical cell")
        else:
            if not isinstance(instrument, str) or instrument != cell.symbol:
                raise ValueError("index instrument mapping differs from requested cell")
            validate_index_symbol(instrument)
        demands.append((cell, instrument, start, end))

    for cell, instrument, start, end in demands:
        if cell.capability_id == FUTURE_BAR_MINUTE:
            sample = client.fetch_bars(
                cell.day,
                instrument,
                start,
                end,
                historical_database=historical_database,
                interval=cell.interval,
            )
        else:
            product = INDEX_PRODUCTS.get(instrument)
            sample = client.fetch_index_bars(
                cell.day,
                instrument,
                product,
                start,
                end,
                historical_database=historical_database,
            )
        yield from minute_rows(cell, instrument, sample, historical_database)


def minute_rows(cell, instrument, sample, historical_database):
    if cell.capability_id == FUTURE_BAR_MINUTE:
        symbol = canonical_physical_symbol(instrument, reference_date=cell.day)
        subject = cell.symbol if re.fullmatch(r"CFFEX\.[A-Z]{1,3}", cell.symbol) else None
    else:
        symbol = instrument
        subject = None
    if sample.trade_date != cell.day:
        raise ValueError("bar response does not match requested day")
    if historical_database and (
        sample.availability_convention != "historical-viewpoint-bar-end-not-real-time-arrival"
    ):
        raise ValueError("bar-end visibility convention is required")
    if cell.capability_id == FUTURE_BAR_MINUTE and sample.contract != instrument:
        raise ValueError("bar response has mismatched instrument")
    if cell.capability_id == SPOT_BAR_MINUTE and sample.index != instrument:
        raise ValueError("index-bar response has mismatched coordinates")
    for bar in sample.rows:
        if sample.availability_convention == "historical-viewpoint-bar-end-not-real-time-arrival":
            clock = bar.timestamp
        else:
            observed = _row_clock(sample.observed_at, datetime.now(UTC))
            clock = max(observed, bar.timestamp)
        row = {
            "day": cell.day,
            "symbol": symbol,
            "instrument": symbol,
            "bar_timestamp": bar.timestamp,
            "timestamp": clock,
            "known_at": clock,
            "interval": cell.interval,
            "observed_at": (
                sample.observed_at.astimezone(UTC).isoformat()
                if sample.observed_at is not None
                else None
            ),
            "availability_convention": sample.availability_convention,
            **{name: getattr(bar, name) for name in ("open", "high", "low", "close", "volume")},
        }
        if cell.capability_id == FUTURE_BAR_MINUTE:
            if subject is not None:
                row["subject"] = subject
            row["product"] = canonical_contract_product(instrument, reference_date=cell.day)
        else:
            row["asset_type"] = "INDEX"
            row["tradable"] = False
        yield row


def _catalog_row(source):
    row = {**source.model_dump(), "timestamp": source.known_at}
    row["symbol"] = canonical_physical_symbol(
        source.symbol, reference_date=source.day, maturity_date=source.maturity_date
    )
    return row


def validate_catalog_cells(cells, *, source="exchange"):
    cells = frozenset(cells)
    for cell in cells:
        if isinstance(cell.symbol, str):
            reject_bare_product(cell.symbol)
    if source == "exchange":
        for cell in cells:
            if (
                cell.capability_id != FUTURE_CONTRACT_CATALOG
                or cell.day is None
                or not isinstance(cell.symbol, str)
                or re.fullmatch(r"CFFEX\.[A-Z]{1,3}", cell.symbol) is None
            ):
                raise ValueError("expected dated CFFEX catalog product cells")
    elif source == "ifind_sector":
        for cell in cells:
            if cell.capability_id != FUTURE_CONTRACT_CATALOG or cell.day is None:
                raise ValueError("expected dated historical iFinD sector catalog cells")
            if not isinstance(cell.symbol, str) or CANONICAL_PRODUCT.fullmatch(cell.symbol) is None:
                raise ValueError("expected dated historical iFinD sector catalog cells")
            if cell.symbol not in SECTOR_BLOCKS:
                raise ValueError(
                    f"no verified iFinD sector catalog block for product {cell.symbol}"
                )
            if cell.day >= datetime.now(SHANGHAI).date():
                raise ValueError("expected dated historical iFinD sector catalog cells")
    else:
        raise ValueError("unsupported catalog source")
    return cells


def _catalog_samples(cells, *, client, historical_database, source, completeness=None):
    """Yield (cell, row) per row; (cell, None) marks a sector cell emptied by lifecycle.

    For the exchange source, `completeness` (when given) collects each requested cell's
    validated completeness `known_at` from the same sample.
    """
    cells = validate_catalog_cells(cells, source=source)
    for cell in sorted(cells, key=lambda c: (c.day, c.symbol or "")):
        if source == "ifind_sector":
            sample = client.fetch_sector_catalog(cell.day, cell.symbol)
            rows = sample.rows
        else:
            sample = client.fetch_catalog(
                cell.day, cell.symbol, historical_database=historical_database
            )
            rows = sample.rows
            if completeness is not None:
                known = [
                    item.known_at
                    for item in sample.completeness
                    if (item.day, item.product) == (cell.day, cell.symbol)
                ]
                if len(known) != 1:
                    raise ValueError("catalog sample needs exactly one completeness row per cell")
                completeness[cell] = known[0]
        for row in rows:
            if (row.day, row.product) != (cell.day, cell.symbol):
                raise ValueError("catalog response contains an unrequested cell")
            yield cell, row
        if source == "ifind_sector" and not rows:
            if not sample.excluded:
                raise ValueError("empty sector sample without lifecycle evidence")
            yield cell, None


def fetch_catalog(cells, *, client, historical_database=False, source="exchange"):
    """Yield future-contract-catalog rows; completeness is returned by fetch_catalog_result."""
    for _, row in _catalog_samples(
        cells, client=client, historical_database=historical_database, source=source
    ):
        if row is not None:
            yield _catalog_row(row)


def fetch_catalog_result(cells, *, client, historical_database=False, source="exchange"):
    """Return rows, covered-empty cells and, for the exchange source, per-cell completeness."""
    cells = validate_catalog_cells(cells, source=source)
    rows = []
    covered = set()
    empty = set()
    completeness = {}
    for cell, row in _catalog_samples(
        cells,
        client=client,
        historical_database=historical_database,
        source=source,
        completeness=completeness,
    ):
        if row is None:
            empty.add(cell)
            continue
        covered.add(cell)
        rows.append(_catalog_row(row))
    if source == "ifind_sector":
        return RowFetchResult(rows, frozenset(empty))
    if completeness.keys() != cells:
        raise ValueError("catalog completeness must cover every requested cell")
    return RowFetchResult(rows, frozenset(cells - covered), completeness=completeness)


def fetch_execution_costs(cells, *, client, resolved_by_day, historical_database=False):
    """Fetch execution costs only for explicitly resolved contracts on requested days."""
    from .costs import _cost_row

    for cell in sorted(cells, key=lambda c: c.day):
        if cell.capability_id != EXECUTION_COSTS or cell.day is None or cell.symbol is not None:
            raise ValueError("expected dated execution-cost cells without symbols")
        configured = _lookup_day(resolved_by_day, cell.day)
        if configured is None:
            raise ValueError("unconfigured execution-cost demand")
        contracts = tuple(sorted(set(configured)))
        if not contracts:
            raise ValueError("expected explicit contracts")
        sample = client.fetch_execution_costs(
            cell.day, contracts, historical_database=historical_database
        )
        if len(sample.rows) != len(contracts) or {row.symbol for row in sample.rows} != set(
            contracts
        ):
            raise ValueError("cost response differs from requested contracts")
        provenance = {item.symbol: item for item in sample.provenance}
        for source in sample.rows:
            if source.trading_date != cell.day:
                raise ValueError("cost response contains an unrequested day")
            yield _cost_row(source, provenance[source.symbol].model_dump(mode="json"))


def fetch_index_constituents(cells, *, client, index_codes):
    """Resolve index coordinates before invoking the existing dated acquisition."""
    import json

    from joseph_dal.index_constituents import IndexConstituentObservation

    from .index_constituents import BLOCKS, acquire

    for cell in sorted(cells, key=lambda c: (c.day, c.symbol or "")):
        if cell.capability_id != INDEX_CONSTITUENTS or cell.day is None or not cell.symbol:
            raise ValueError("expected dated constituent index cells")
        if cell.symbol not in index_codes:
            raise ValueError("unconfigured constituent index mapping")
        index = index_codes[cell.symbol]
        if BLOCKS.get(index) is None:
            raise ValueError("unsupported resolved index")
        sample = acquire(client, index, cell.day)
        observation = IndexConstituentObservation.model_validate_json(
            json.dumps(sample["observation"])
        )
        acquired_at = datetime.fromisoformat(sample["receipt"]["acquired_at"])
        membership = observation.membership.model_dump(mode="python")
        weights = (
            observation.weights.model_dump(mode="python")
            if observation.weights is not None
            else None
        )
        row = {
            "day": cell.day,
            "symbol": cell.symbol,
            "timestamp": acquired_at,
            "known_at": acquired_at,
            "field_known_at": {"membership": acquired_at},
            "provider_code": observation.provider_code,
            "membership": membership,
            "weights": weights,
            "field_evidence": {"acquisition_receipt": sample["receipt"]},
        }
        if weights is None:
            row["missing"] = ["weights"]
        yield row


def fetch_observations(cells, *, client, historical_database=False):
    """Fetch contract observations while preserving the source field clocks."""
    cells = frozenset(cells)
    defer = False
    for cell in cells:
        if cell.capability_id != CONTRACT_OBSERVATION or cell.day is None or not cell.symbol:
            raise ValueError("expected dated contract-observation cells with canonical symbols")
        vendor = vendor_contract_from_canonical(cell.symbol)
        defer = defer or not vendor.endswith(".CFE")
        validate_daily_contract(cell.day, vendor, historical_database=historical_database)
    buffered = []
    for cell in sorted(cells, key=lambda c: (c.day, c.symbol or "")):
        if cell.capability_id != CONTRACT_OBSERVATION or cell.day is None or not cell.symbol:
            raise ValueError(
                "expected dated contract-observation cells with a canonical physical "
                "CFFEX symbol such as CFFEX.IF2612"
            )
        vendor = vendor_contract_from_canonical(cell.symbol)
        product = contract_product(vendor, reference_date=cell.day)
        sample = client.fetch_contract_day(
            cell.day, vendor, historical_database=historical_database
        )
        source = sample.rows[0]
        if (
            source.day != cell.day
            or source.symbol != vendor
            or canonical_physical_symbol(source.symbol, reference_date=cell.day) != cell.symbol
            or source.product != product
        ):
            raise ValueError("observation response contains an unrequested cell")
        names = ("open_interest", "volume", "close")
        if any(getattr(source, name) is None for name in names):
            raise ValueError("observation requires values")
        if historical_database:
            clocks = {name: source.availability.get(name) for name in names}
            if any(clock is None or clock.utcoffset() is None for clock in clocks.values()):
                raise ValueError("observation requires source visibility clocks")
        else:
            observed = _row_clock(sample.observed_at, datetime.now(UTC))
            clocks = {name: _row_clock(source.availability.get(name), observed) for name in names}
        clock = max(clocks.values())
        row = {
            "day": cell.day,
            "symbol": cell.symbol,
            "timestamp": clock,
            "known_at": clock,
            **{name: getattr(source, name) for name in names},
            "field_known_at": clocks,
            "provenance": {name: source.provenance[name].model_dump(mode="json") for name in names},
            "observed_at": (
                sample.observed_at.astimezone(UTC).isoformat()
                if sample.observed_at is not None
                else None
            ),
            "response_sha256": getattr(sample, "response_sha256", None),
            "availability_convention": sample.availability_convention,
        }
        if defer:
            buffered.append(row)
        else:
            yield row
    if defer:
        yield from buffered


def fetch_index_daily(cells, *, client):
    """Fetch bounded daily index quotations using their local acquisition time."""
    from .daily_quotes import fetch_daily

    ordered = tuple(sorted(cells, key=lambda c: (c.day, c.symbol or "")))
    for cell in ordered:
        if cell.capability_id != SPOT_BAR or cell.day is None or not cell.symbol:
            raise ValueError("expected dated spot-bar index cells")
        validate_index_symbol(cell.symbol)
    for cell in ordered:
        rows = fetch_daily(client, (cell.symbol,), cell.day, cell.day)
        observed_at = datetime.now(UTC)
        for row in rows:
            if (row["day"], row["symbol"]) != (cell.day.isoformat(), cell.symbol):
                raise ValueError("index quotation contains an unrequested cell")
            yield {
                **{
                    name: row[name] for name in ("open", "high", "low", "close", "volume", "amount")
                },
                "day": cell.day,
                "symbol": cell.symbol,
                "timestamp": observed_at,
                "known_at": observed_at,
                "field_known_at": {
                    name: observed_at
                    for name in ("open", "high", "low", "close", "volume", "amount")
                },
                "asset_type": "INDEX",
                "tradable": False,
                "price_basis": "ifind-CPS-1",
                "source": "iFinD cmd_history_quotation; Interval=D; CPS=1; Fill=Omit",
                "missing": list(_DAILY_MISSING),
            }


def fetch_member_positions(cells, *, paths, mapping, qualification_digest):
    """Normalize captured member series for explicitly requested physical contracts."""
    import json

    from joseph_dal.futures_member_positions import MemberPositionReport

    from .member_series import normalize

    requested = {}
    for cell in cells:
        if cell.capability_id != FUTURE_MEMBER_POSITIONS or cell.day is None or not cell.symbol:
            raise ValueError("expected dated member-position cells")
        symbol = mapping[cell.day.isoformat()]
        expected = symbol if symbol.startswith("CFFEX.") else f"CFFEX.{symbol}"
        if cell.symbol != expected:
            raise ValueError("member mapping differs from requested cell")
        requested[cell.day.isoformat()] = expected.removeprefix("CFFEX.")
    for raw in normalize(paths, requested, qualification_digest):
        report = MemberPositionReport.model_validate_json(json.dumps(raw), strict=True)
        if report.cell not in cells:
            raise ValueError("member report contains an unrequested cell")
        row = report.model_dump(mode="json")
        row.update(
            day=report.trading_date,
            timestamp=report.observed_at,
            known_at=report.observed_at,
            field_known_at={
                name: report.observed_at
                for name in ("observed_at", "evidence_sha256", "long", "short")
            },
        )
        missing = [
            name
            for name in ("report_at", "available_at", "availability_evidence_sha256")
            if row[name] is None
        ]
        if missing:
            row["missing"] = missing
        yield row


def _cell_key(capability):
    def cell_key(row):
        day = _as_date(row.get("day", row.get("trading_date")))
        if capability in (TRADING_CALENDAR, EXECUTION_COSTS):
            if row.get("symbol") not in (None, ""):
                raise ValueError(f"{capability} rows require a day-only cell")
            return CoverageCell(capability, day, None)
        if capability == FUTURE_CONTRACT_CATALOG:
            symbol = row.get("product") or row.get("cell_symbol")
            if not isinstance(symbol, str) or not symbol:
                raise ValueError("catalog rows require product identity")
            return CoverageCell(capability, day, symbol)
        if capability == FUTURE_BAR:
            symbol = (
                row.get("subject")
                if row.get("subject") is not None
                else row.get("symbol") or row.get("cell_symbol")
            )
            if not isinstance(symbol, str) or not symbol:
                raise ValueError("future-bar rows require cell identity")
            return CoverageCell(capability, day, symbol)
        if capability in (FUTURE_BAR_MINUTE, SPOT_BAR_MINUTE):
            if capability == FUTURE_BAR_MINUTE:
                if row.get("subject") is not None:
                    symbol = row["subject"]
                else:
                    symbol = row.get("symbol") or row.get("cell_symbol") or row.get("product")
            else:
                symbol = row.get("instrument") or row.get("symbol") or row.get("cell_symbol")
            if not isinstance(symbol, str) or not symbol:
                raise ValueError("minute rows require symbol identity")
            interval = row.get("interval")
            if type(interval) is not int or interval <= 0:
                raise ValueError("minute rows require an explicit positive interval")
            return CoverageCell(capability, day, symbol, interval)
        if capability == SPOT_BAR:
            symbol = row.get("symbol") or row.get("instrument")
            if not isinstance(symbol, str) or not symbol:
                raise ValueError("spot-bar rows require symbol identity")
            return CoverageCell(capability, day, symbol)
        symbol = row.get("symbol") or row.get("cell_symbol")
        if capability == CONTRACT_OBSERVATION and (not isinstance(symbol, str) or not symbol):
            raise ValueError("observation rows require symbol identity")
        if capability == INDEX_CONSTITUENTS and (not isinstance(symbol, str) or not symbol):
            raise ValueError("constituent rows require snapshot symbol identity")
        if capability == FUTURE_MEMBER_POSITIONS and (not isinstance(symbol, str) or not symbol):
            raise ValueError("member-position rows require snapshot symbol identity")
        return CoverageCell(capability, day, symbol)

    return cell_key


def register_fetch(capability, fetch, *, source_identity=None, supported_intervals=()):
    """Bind a caller-configured fetch to the DAL-owned canonical schema and cell mapping."""
    canonical = validate_capability_id(capability)
    registry = default_registry()
    schema = registry.for_capability(canonical)

    def fetch_result(cells):
        result = fetch(cells)
        return result if isinstance(result, RowFetchResult) else RowFetchResult(result)

    spec = RowProviderSpec(
        provider_id=f"ifind_rows_{canonical.replace('-', '_')}",
        capability_id=canonical,
        fields=schema.fields,
        pit_fields=schema.pit_fields,
        cell_key=_cell_key(canonical),
        source_identity=source_identity,
        fetch=fetch_result,
        supported_intervals=tuple(supported_intervals),
    )
    return register_row_provider(spec, registry=registry)


def register_calendar(client, *, marketcode="212020001"):
    """Create a DAL row registration for an explicitly supplied calendar client."""
    from functools import partial

    from .calendar import calendar_source

    return register_fetch(
        TRADING_CALENDAR,
        partial(fetch_calendar, client=client, marketcode=marketcode),
        source_identity=calendar_source(marketcode),
    )


def register_constituents(client, *, index_codes):
    """Preconfigure a resolved constituent row provider without loading credentials."""
    import hashlib
    import json
    from functools import partial

    from .index_constituents import BLOCKS

    mapping = dict(index_codes)
    if not mapping or any(
        not isinstance(key, str) or not key or value not in BLOCKS for key, value in mapping.items()
    ):
        raise ValueError("expected supported resolved index mappings")
    digest = hashlib.sha256(
        json.dumps(mapping, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return register_fetch(
        INDEX_CONSTITUENTS,
        partial(fetch_index_constituents, client=client, index_codes=mapping),
        source_identity=f"ifind-index-constituents-{digest}",
    )
