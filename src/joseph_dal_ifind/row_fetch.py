"""Row fetches under development; legacy readers remain the compatibility surface."""

import math
from datetime import UTC, datetime

from joseph_dal.schemas import (
    AMOUNT_ESTIMATOR_ID,
    AMOUNT_ESTIMATOR_INPUTS,
    AMOUNT_ESTIMATOR_VERSION,
)

from .client import DAILY_ENDPOINT, IfindError, _daily_tables, _single_value
from .contract_day import DAY_FIELDS, contract_product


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
    """Fetch contract-day rows for explicit product cells and caller-resolved contracts."""
    for cell in sorted(cells, key=lambda c: (c.day, c.symbol)):
        if cell.capability_id != "future-bar" or cell.day is None or not cell.symbol:
            raise ValueError("expected dated contract-day product cells")
        contracts = tuple(sorted(set(contracts_by_cell[cell])))
        if not contracts or any(contract_product(code) != cell.symbol for code in contracts):
            raise ValueError("contracts must match the requested product")
        turnover = probe_turnover(client, cell.day, contracts)
        samples = client.fetch_contract_days(
            cell.day, contracts, historical_database=historical_database
        )
        if {sample.contract for sample in samples} != set(contracts) or len(samples) != len(
            contracts
        ):
            raise ValueError("contract-day response does not match requested contracts")
        for sample in samples:
            source = sample.rows[0]
            if source.day != cell.day or source.symbol != sample.contract:
                raise ValueError("contract-day response has mismatched coordinates")
            row = {name: getattr(source, name) for name in DAY_FIELDS}
            row.update(
                day=cell.day,
                symbol=f"CFFEX.{source.symbol.removesuffix('.CFE')}",
                product=source.product,
                margin_rate=source.margin_rate,
                known_at=max(
                    (v for v in source.availability.values() if v is not None), default=None
                ),
            )
            row["timestamp"] = row["known_at"] or datetime.now(UTC)
            amount = turnover[source.symbol]
            basis = "vendor_reported" if amount is not None else None
            metadata = dict.fromkeys(
                (
                    "amount_derived_from",
                    "amount_estimator",
                    "amount_estimator_version",
                    "amount_exact",
                )
            )
            if amount is None and all(
                row.get(name) is not None for name in AMOUNT_ESTIMATOR_INPUTS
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
            missing = [name for name in (*DAY_FIELDS, "margin_rate", "amount") if row[name] is None]
            if missing:
                row["missing"] = missing
            yield row


def fetch_calendar(cells, *, client):
    """Return only requested calendar days from a validated archive-backed sample."""
    for cell in sorted(cells, key=lambda c: c.day):
        if cell.capability_id != "trading-calendar" or cell.day is None or cell.symbol is not None:
            raise ValueError("expected dated calendar cells without symbols")
        sample = client.fetch_calendar(cell.day, cell.day)
        for source in sample.rows:
            if source.day != cell.day:
                raise ValueError("calendar response contains an unrequested day")
            yield {
                "day": source.day,
                "symbol": None,
                "timestamp": source.timestamp,
                "known_at": source.known_at,
                "is_trading": source.is_trading,
                "observed_at": sample.observed_at,
                "availability_convention": sample.availability_convention,
            }


def fetch_bars(cells, *, client, instruments, intervals, historical_database=False):
    """Fetch explicit instrument and interval mappings for five-minute product cells."""
    for cell in sorted(cells, key=lambda c: (c.day, c.symbol)):
        if (
            cell.capability_id not in ("future-bar-minute", "spot-bar-minute")
            or not cell.symbol
            or not cell.day
        ):
            raise ValueError("expected dated five-minute product cells")
        instrument = instruments[cell]
        start, end = intervals[cell]
        if cell.capability_id == "future-bar-minute":
            if contract_product(instrument) != cell.symbol:
                raise ValueError("contract does not match product")
            sample = client.fetch_bars(
                cell.day, instrument, start, end, historical_database=historical_database
            )
            symbol = f"CFFEX.{instrument.removesuffix('.CFE')}"
        else:
            sample = client.fetch_index_bars(
                cell.day,
                instrument,
                cell.symbol,
                start,
                end,
                historical_database=historical_database,
            )
            symbol = instrument
        if sample.trade_date != cell.day:
            raise ValueError("bar response does not match requested day")
        if sample.availability_convention != "historical-viewpoint-bar-end-not-real-time-arrival":
            raise ValueError("bar-end visibility convention is required")
        if cell.capability_id == "future-bar-minute" and sample.contract != instrument:
            raise ValueError("bar response has mismatched instrument")
        if cell.capability_id == "spot-bar-minute" and (sample.index, sample.product) != (
            instrument,
            cell.symbol,
        ):
            raise ValueError("index-bar response has mismatched coordinates")
        for bar in sample.rows:
            yield {
                "day": cell.day,
                "subject": cell.symbol,
                "symbol": symbol,
                "timestamp": bar.timestamp,
                "known_at": bar.timestamp,
                "bar_timestamp": bar.timestamp,
                "instrument": symbol,
                "observed_at": sample.observed_at,
                "availability_convention": sample.availability_convention,
                **{name: getattr(bar, name) for name in ("open", "high", "low", "close", "volume")},
            }


def fetch_catalog(cells, *, client, historical_database=False):
    """Fetch contract rows without claiming completeness in the row-store protocol."""
    for cell in sorted(cells, key=lambda c: (c.day, c.symbol)):
        if cell.capability_id != "future-contract-catalog" or cell.day is None or not cell.symbol:
            raise ValueError("expected dated catalog product cells")
        sample = client.fetch_catalog(
            cell.day, cell.symbol, historical_database=historical_database
        )
        for source in sample.rows:
            if (source.day, source.product) != (cell.day, cell.symbol):
                raise ValueError("catalog response contains an unrequested cell")
            yield {**source.model_dump(), "timestamp": source.known_at}


def fetch_execution_costs(cells, *, client, contracts_by_day, historical_database=False):
    """Fetch execution costs only for explicitly resolved contracts on requested days."""
    from .costs import _cost_row

    for cell in sorted(cells, key=lambda c: c.day):
        if cell.capability_id != "execution-costs" or cell.day is None or cell.symbol is not None:
            raise ValueError("expected dated execution-cost cells without symbols")
        contracts = tuple(sorted(set(contracts_by_day[cell.day])))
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
    from .index_constituents import BLOCKS, acquire

    for cell in sorted(cells, key=lambda c: (c.day, c.symbol)):
        if cell.capability_id != "index-constituents" or cell.day is None or not cell.symbol:
            raise ValueError("expected dated constituent index cells")
        index = index_codes[cell.symbol]
        if BLOCKS.get(index) is None:
            raise ValueError("unsupported resolved index")
        sample = acquire(client, index, cell.day)
        observation = sample["observation"]
        yield {
            "day": cell.day,
            "symbol": cell.symbol,
            "timestamp": sample["receipt"]["acquired_at"],
            "known_at": None,
            "provider_code": observation["provider_code"],
            "membership": observation["membership"],
            "weights": None,
            "missing": ["weights"],
            "acquisition_receipt": sample["receipt"],
        }


def register_calendar(client):
    """Create a DAL row registration for an explicitly supplied calendar client."""
    from joseph_dal.coverage import CoverageCell
    from joseph_dal.row_provider import RowFetchResult, RowProviderSpec
    from joseph_dal.row_registration import register_row_provider
    from joseph_dal.schemas import TRADING_CALENDAR, default_registry

    spec = RowProviderSpec(
        provider_id="ifind_calendar_rows",
        capability_id=TRADING_CALENDAR.capability_id,
        fields=TRADING_CALENDAR.fields,
        pit_fields=TRADING_CALENDAR.pit_fields,
        cell_key=lambda row: CoverageCell(TRADING_CALENDAR.capability_id, row["day"], None),
        fetch=lambda cells: RowFetchResult(fetch_calendar(cells, client=client)),
    )
    return register_row_provider(spec, registry=default_registry())


def fetch_observations(cells, *, client, historical_database=False):
    """Fetch contract observations while preserving the source field clocks."""
    for cell in sorted(cells, key=lambda c: (c.day, c.symbol)):
        if cell.capability_id != "contract-observation" or cell.day is None or not cell.symbol:
            raise ValueError("expected dated contract observation cells")
        contract_product(cell.symbol)
        sample = client.fetch_contract_day(
            cell.day, cell.symbol, historical_database=historical_database
        )
        source = sample.rows[0]
        if (source.day, source.symbol) != (cell.day, cell.symbol):
            raise ValueError("observation response contains an unrequested cell")
        names = ("open_interest", "volume", "close")
        if any(
            getattr(source, name) is None or source.availability[name] is None for name in names
        ):
            raise ValueError("observation requires values and source visibility clocks")
        clock = max(source.availability[name] for name in names)
        yield {
            "day": cell.day,
            "symbol": cell.symbol,
            "timestamp": clock,
            "known_at": clock,
            **{name: getattr(source, name) for name in names},
            "field_known_at": {name: source.availability[name] for name in names},
        }


def fetch_index_daily(cells, *, client):
    """Fetch bounded daily index quotations with the acquisition time as event time."""
    from .daily_quotes import fetch_daily

    for cell in sorted(cells, key=lambda c: (c.day, c.symbol)):
        if cell.capability_id != "spot-bar" or cell.day is None or not cell.symbol:
            raise ValueError("expected dated index bars cells")
        rows = fetch_daily(client, (cell.symbol,), cell.day, cell.day)
        observed_at = datetime.now(UTC)
        for row in rows:
            if (row["day"], row["symbol"]) != (cell.day.isoformat(), cell.symbol):
                raise ValueError("index quotation contains an unrequested cell")
            yield {
                **row,
                "day": cell.day,
                "timestamp": observed_at,
                "known_at": None,
                "price_basis": "ifind-CPS-1",
            }


def register_fetch(capability, fetch, *, source_identity=None):
    """Bind a caller-configured fetch to the DAL-owned schema and cell mapping."""
    from joseph_dal.coverage import CoverageCell
    from joseph_dal.row_provider import RowFetchResult, RowProviderSpec
    from joseph_dal.row_registration import register_row_provider
    from joseph_dal.schemas import default_registry

    registry = default_registry()
    schema = registry.for_capability(capability)
    supported = {
        "future-bar",
        "future-contract-catalog",
        "future-bar-minute",
        "spot-bar-minute",
        "contract-observation",
        "spot-bar",
        "index-constituents",
        "trading-calendar",
        "future-member-positions",
    }
    if capability not in supported:
        raise ValueError("unsupported iFinD row fetch capability")

    def cell_key(row):
        if capability == "trading-calendar":
            symbol = None
        elif capability in {"future-bar", "future-contract-catalog"}:
            symbol = row["product"]
        elif capability in {"future-bar-minute", "spot-bar-minute"}:
            symbol = row["subject"]
        else:
            symbol = row["symbol"]
        interval = 5 if capability in {"future-bar-minute", "spot-bar-minute"} else None
        return CoverageCell(capability, row["day"], symbol, interval)

    def fetch_result(cells):
        result = fetch(cells)
        return result if isinstance(result, RowFetchResult) else RowFetchResult(result)

    spec = RowProviderSpec(
        provider_id=f"ifind_rows_{capability.replace('-', '_')}",
        capability_id=capability,
        fields=schema.fields,
        pit_fields=schema.pit_fields,
        cell_key=cell_key,
        source_identity=source_identity,
        fetch=fetch_result,
        supported_intervals=(5,) if capability in {"future-bar-minute", "spot-bar-minute"} else (),
    )
    return register_row_provider(spec, registry=registry)


def fetch_member_positions(cells, *, paths, mapping, qualification_digest):
    """Normalize captured member series for explicitly requested physical contracts."""
    import json

    from joseph_dal.futures_member_positions import MemberPositionReport

    from .member_series import normalize

    requested = {}
    for cell in cells:
        if cell.capability_id != "future-member-positions" or cell.day is None or not cell.symbol:
            raise ValueError("expected dated member-position cells")
        symbol = mapping[cell.day.isoformat()]
        if cell.symbol != f"CFFEX.{symbol}":
            raise ValueError("member mapping differs from requested cell")
        requested[cell.day.isoformat()] = symbol
    for raw in normalize(paths, requested, qualification_digest):
        report = MemberPositionReport.model_validate_json(json.dumps(raw), strict=True)
        if report.cell not in cells:
            raise ValueError("member report contains an unrequested cell")
        row = report.model_dump(mode="json")
        row.update(
            day=report.trading_date, timestamp=report.observed_at, known_at=report.available_at
        )
        missing = [
            name
            for name in ("report_at", "available_at", "availability_evidence_sha256")
            if row[name] is None
        ]
        if missing:
            row["missing"] = missing
        yield row


def register_constituents(client, *, index_codes):
    """Preconfigure a resolved constituent provider without loading credentials."""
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
        "index-constituents",
        partial(fetch_index_constituents, client=client, index_codes=mapping),
        source_identity=f"ifind-index-constituents-{digest}",
    )
