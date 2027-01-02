"""Standard DAL row-provider factories for iFinD inputs.

Every entry point in ``DAL_PROVIDERS`` is the same object exposed through the
``joseph_dal.providers`` entry-point group. Discovery constructs specifications
without resolving credentials or contacting iFinD; settings-dependent fetches
validate their demand before credentials are resolved.
"""

import hashlib
import json
import math
import re
from datetime import date, datetime, time
from pathlib import Path

from joseph_dal.capability_ids import (
    FUTURE_BAR_MINUTE,
    FUTURE_CONTRACT_AUTHORITY,
    FUTURE_MEMBER_POSITIONS,
    INDEX_CONSTITUENTS,
    SPOT_BAR,
    SPOT_BAR_MINUTE,
    TRADING_CALENDAR,
)
from joseph_dal.coverage import CoverageCell
from joseph_dal.row_provider import RowFetchResult, RowProviderFactory, RowProviderSpec
from joseph_dal.schemas import default_registry

from . import costs
from .client import _BUDGET_UNSET, IfindClient, validate_transport_budget
from .contract_day import (
    SHANGHAI,
    bound_vendor_contracts,
    reject_bare_product,
    reject_commodity_product_batch,
    validate_daily_contract,
    vendor_contract_from_canonical,
)
from .index_constituents import BLOCKS
from .index_identity import validate_index_symbol
from .model import AUTH, validate_interval
from .row_fetch import (
    fetch_bars,
    fetch_calendar,
    fetch_index_constituents,
    fetch_index_daily,
    fetch_member_positions,
    minute_rows,
)

PRODUCT_IDENTITY_VERSION = "exchange-qualified-product-v1"
DIRECT_PHYSICAL_IDENTITY_VERSION = "direct-physical-cells-v1"
CONTRACT_DAY_MARGIN_VERSION = "directional-margin-rates-v2"
_SESSION_TIME = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$")
COMMODITY_V2_MESSAGE = (
    "unsupported {what}: commodity acquisition is not available on the V2 path (CFFEX only); "
    "use the originally locked plugin version for the previous behavior"
)


def _schema(capability):
    return default_registry().for_capability(capability)


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest_identity(provider_id, settings):
    return f"{provider_id}:" + hashlib.sha256(_encode(settings)).hexdigest()


def _require_bool(value, name):
    if type(value) is not bool:
        raise ValueError(f"{name} must be a bool")
    return value


def _require_cffex_production(contract):
    if not contract.endswith(".CFE"):
        raise ValueError(COMMODITY_V2_MESSAGE.format(what=f"contract {contract!r}"))


def _parse_time(value, name):
    if not isinstance(value, str) or _SESSION_TIME.fullmatch(value) is None:
        raise ValueError(f"{name} must be an HH:MM or HH:MM:SS string")
    parsed = time.fromisoformat(value)
    if parsed.tzinfo is not None or parsed.second or parsed.microsecond:
        raise ValueError(f"{name} must be a local whole-minute time")
    return parsed


def _session_bounds(day, start, end, interval=5):
    start_at = datetime.combine(day, start, SHANGHAI)
    end_at = datetime.combine(day, end, SHANGHAI)
    validate_interval(day, start_at, end_at, interval)
    return start_at, end_at


def _lazy_credentials(credentials):
    state = {}

    def resolve_token():
        if "token" not in state:
            resolved = credentials()
            state["auth_source"] = resolved.auth_source.as_dict()
            state["token"] = resolved.field("refresh_token")
        return state["token"]

    return resolve_token, lambda: state.get("auth_source")


def _spec(
    provider_id,
    capability,
    fetch,
    *,
    source,
    cell_key,
    supported_intervals=(),
    transports=("live", "file"),
    auth_source=None,
):
    schema = _schema(capability)
    return RowProviderSpec(
        provider_id=provider_id,
        capability_id=capability,
        fields=schema.fields,
        pit_fields=schema.pit_fields,
        cell_key=cell_key,
        source_identity=source,
        fetch=fetch,
        transports=transports,
        supported_intervals=tuple(supported_intervals),
        auth_source=auth_source,
    )


def _day_only_key(capability):
    def key(row):
        day = row["day"]
        day = day.date() if isinstance(day, datetime) else day
        if isinstance(day, str):
            day = date.fromisoformat(day)
        return CoverageCell(capability, day, None)

    return key


def _create_calendar(*, credentials, marketcode="212020001", transport_budget=_BUDGET_UNSET):
    validate_transport_budget(transport_budget)
    from .calendar import calendar_source

    source = calendar_source(marketcode)
    resolve_token, auth_source = _lazy_credentials(credentials)

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return RowFetchResult(())
        for cell in cells:
            if (
                cell.capability_id != TRADING_CALENDAR
                or cell.day is None
                or cell.symbol is not None
            ):
                raise ValueError("expected dated trading-calendar cells without symbols")
        client = IfindClient(resolve_token(), transport_budget=transport_budget)
        return RowFetchResult(fetch_calendar(cells, client=client, marketcode=marketcode))

    return _spec(
        "ifind_calendar",
        TRADING_CALENDAR,
        fetch,
        source=source,
        cell_key=_day_only_key(TRADING_CALENDAR),
        auth_source=auth_source,
    )


CONTRACT_BAR_INTERVALS = (1, 5)


def _validate_minute_batch_size(size):
    if type(size) is not int or not 1 <= size <= 16:
        raise ValueError("minute_batch_size must be an integer from 1 to 16")


def _minute_batches(demands, size):
    """Group equal daily rosters only. Never bridge an unrequested date."""
    by_interval = {}
    for cell, codes, bounds in demands:
        days = by_interval.setdefault(cell.interval, {})
        days.setdefault(cell.day, (bounds, set()))[1].update(codes)
    for interval, days in sorted(by_interval.items()):
        pending = sorted(days, reverse=True)
        while pending:
            first = pending.pop()
            bounds, roster = days[first]
            windows = [bounds]
            # A cross-date range includes intermediate sessions. Restrict it to
            # full daytime equity sessions, never a custom slice or bond future.
            full = bounds[0].time() == time(9, 30) and bounds[1].time() == time(15)
            equity = all(
                not code.endswith(".CFE") or code[:2] in {"IF", "IH", "IC", "IM"} for code in roster
            )
            while full and equity and pending and (len(windows) + 1) * len(roster) <= size:
                day = pending[-1]
                if (day - windows[-1][0].date()).days != 1 or days[day][1] != roster:
                    break
                windows.append(days[pending.pop()][0])
            codes = sorted(roster)
            for offset in range(0, len(codes), size):
                yield interval, codes[offset : offset + size], windows


def _minute_result(client, demands, size, historical_database):
    if size == 1:
        return RowFetchResult(
            [
                row
                for cell, contracts, bounds in demands
                for contract in contracts
                for row in fetch_bars(
                    frozenset({cell}),
                    client=client,
                    instruments={cell: contract},
                    intervals={cell: bounds},
                    historical_database=historical_database,
                )
            ]
        )
    index = demands[0][0].capability_id == SPOT_BAR_MINUTE
    targets = {}
    rows = []
    for cell, contracts, _ in demands:
        for contract in contracts:
            bucket = []
            rows.append(bucket)
            targets.setdefault((cell.interval, cell.day, contract), []).append((cell, bucket))
    for interval, codes, windows in _minute_batches(demands, size):
        batch = client._fetch_minute_batch(
            codes, windows, interval, index=index, historical_database=historical_database
        )
        for (day, code), sample in batch.items():
            for cell, bucket in targets[interval, day, code]:
                bucket.extend(minute_rows(cell, code, sample, historical_database))
    return RowFetchResult([row for bucket in rows for row in bucket])


def _create_contract_bars(
    *,
    credentials,
    contracts_by_day=None,
    session_start="09:30",
    session_end="15:00",
    historical_database=False,
    minute_batch_size=1,
    transport_budget=_BUDGET_UNSET,
):
    validate_transport_budget(transport_budget)
    if contracts_by_day is not None:
        raise ValueError(
            "contracts_by_day is retired; use DAL catalog binding for product/day-only "
            "cost cells or canonical physical cells for direct daily/minute acquisition"
        )
    _require_bool(historical_database, "historical_database")
    _validate_minute_batch_size(minute_batch_size)
    start = _parse_time(session_start, "session_start")
    end = _parse_time(session_end, "session_end")
    _session_bounds(date(2000, 1, 3), start, end, min(CONTRACT_BAR_INTERVALS))
    identity = {
        "contracts_by_day": None,
        "session_start": start.isoformat(timespec="minutes"),
        "session_end": end.isoformat(timespec="minutes"),
        "historical_database": historical_database,
        "product_identity_version": PRODUCT_IDENTITY_VERSION,
        "cell_source_version": DIRECT_PHYSICAL_IDENTITY_VERSION,
    }
    if not historical_database:
        identity["observation_clock"] = "minute-response-v1"
    source = _digest_identity("ifind_contract_bars", identity)
    resolve_token, auth_source = _lazy_credentials(credentials)

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return RowFetchResult(())
        for cell in cells:
            if isinstance(cell.symbol, str):
                reject_bare_product(cell.symbol)
            if bound_vendor_contracts(cell) is None:
                reject_commodity_product_batch(cell.symbol)
        demands = []
        for cell in sorted(cells, key=lambda c: (c.day, c.symbol or "", c.interval or 0)):
            if (
                cell.capability_id != FUTURE_BAR_MINUTE
                or cell.day is None
                or not isinstance(cell.symbol, str)
                or not cell.symbol
                or cell.interval not in CONTRACT_BAR_INTERVALS
            ):
                raise ValueError(
                    "ifind_contract_bars requires canonical CFFEX product or physical cells "
                    "such as CFFEX.IF or CFFEX.IF2612 and interval 1 or 5; "
                    f"got interval {cell.interval!r}"
                )
            bounds = _session_bounds(cell.day, start, end, cell.interval)
            bound = bound_vendor_contracts(cell)
            if bound is not None:
                if not bound:
                    raise ValueError(f"no bound contracts for {cell.symbol} on {cell.day}")
                for vendor in bound:
                    validate_daily_contract(
                        cell.day, vendor, historical_database=historical_database
                    )
                    _require_cffex_production(vendor)
                demands.append((cell, bound, bounds))
            elif re.fullmatch(r"CFFEX\.[A-Z]{1,3}", cell.symbol):
                raise ValueError(
                    f"unconfigured {cell.symbol} product cell: DAL catalog binding "
                    "(current_contract_binding) is required after contracts_by_day "
                    "retirement; migrate to catalog binding or canonical physical cells"
                )
            else:
                vendor = vendor_contract_from_canonical(cell.symbol)
                validate_daily_contract(cell.day, vendor, historical_database=historical_database)
                _require_cffex_production(vendor)
                demands.append((cell, (vendor,), bounds))
        client = IfindClient(resolve_token(), transport_budget=transport_budget)
        return _minute_result(client, demands, minute_batch_size, historical_database)

    def cell_key(row):
        day = row["day"].date() if isinstance(row["day"], datetime) else row["day"]
        if isinstance(day, str):
            day = date.fromisoformat(day)
        symbol = row.get("subject") if row.get("subject") is not None else row["symbol"]
        return CoverageCell(FUTURE_BAR_MINUTE, day, symbol, row["interval"])

    return _spec(
        "ifind_contract_bars",
        FUTURE_BAR_MINUTE,
        fetch,
        source=source,
        cell_key=cell_key,
        supported_intervals=CONTRACT_BAR_INTERVALS,
        auth_source=auth_source,
    )


INDEX_BAR_INTERVALS = (5,)


def index_minute_coverage(symbol, interval, expected, *, rows=None, require_amount=False):
    """Audit a caller-declared grid from admitted index rows, without acquisition."""
    validate_index_symbol(symbol)
    if type(interval) is not int or interval not in INDEX_BAR_INTERVALS:
        return {"status": "unsupported", "scope": "adapter", "vendor": "unverified"}
    if require_amount:
        return {"status": "unverified", "field": "amount", "adapter": "unsupported"}
    grid = tuple(expected)
    if not grid or any(not isinstance(t, datetime) or t.utcoffset() is None for t in grid):
        raise ValueError("expected a nonempty aware bar grid")
    missing = set(grid)
    if len(missing) != len(grid):
        raise ValueError("duplicate expected time")
    if rows is None:
        return {"status": "unverified"}
    for row in rows:
        end, known = row.get("bar_timestamp"), row.get("known_at")
        if (
            row.get("instrument") != symbol
            or row.get("interval") != interval
            or row.get("asset_type") != "INDEX"
            or row.get("tradable") is not False
            or end not in missing
            or not isinstance(known, datetime)
            or known.utcoffset() is None
            or known < end
            or any(
                type(row.get(k)) not in (int, float) or not math.isfinite(row[k])
                for k in ("open", "high", "low", "close", "volume")
            )
        ):
            raise ValueError("invalid, duplicate or unexpected index bar")
        missing.remove(end)
    return {"status": "gap" if missing else "ready", "missing": tuple(sorted(missing))}


def _create_index_bars(
    *,
    credentials,
    session_start="09:30",
    session_end="15:00",
    historical_database=False,
    minute_batch_size=1,
    transport_budget=_BUDGET_UNSET,
):
    validate_transport_budget(transport_budget)
    _require_bool(historical_database, "historical_database")
    _validate_minute_batch_size(minute_batch_size)
    start = _parse_time(session_start, "session_start")
    end = _parse_time(session_end, "session_end")
    _session_bounds(date(2000, 1, 3), start, end)
    source = _digest_identity(
        "ifind_index_bars",
        {
            "session_start": start.isoformat(timespec="minutes"),
            "session_end": end.isoformat(timespec="minutes"),
            "historical_database": historical_database,
            "index_identity_policy": "verified-v1",
        },
    )
    resolve_token, auth_source = _lazy_credentials(credentials)

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return RowFetchResult(())
        demands = []
        for cell in sorted(cells, key=lambda c: (c.day, c.symbol or "", c.interval or 0)):
            if (
                cell.capability_id != SPOT_BAR_MINUTE
                or cell.day is None
                or not isinstance(cell.symbol, str)
                or cell.interval not in INDEX_BAR_INTERVALS
            ):
                raise ValueError(
                    f"unsupported ifind_index_bars request at interval {cell.interval!r}; "
                    "expected exchange-qualified index symbols and interval 5"
                )
            validate_index_symbol(cell.symbol)
            bounds = _session_bounds(cell.day, start, end)
            demands.append((cell, (cell.symbol,), bounds))
        client = IfindClient(resolve_token(), transport_budget=transport_budget)
        return _minute_result(client, demands, minute_batch_size, historical_database)

    def cell_key(row):
        day = row["day"].date() if isinstance(row["day"], datetime) else row["day"]
        if isinstance(day, str):
            day = date.fromisoformat(day)
        return CoverageCell(SPOT_BAR_MINUTE, day, row["instrument"], row["interval"])

    return _spec(
        "ifind_index_bars",
        SPOT_BAR_MINUTE,
        fetch,
        source=source,
        cell_key=cell_key,
        supported_intervals=INDEX_BAR_INTERVALS,
        auth_source=auth_source,
    )


def _create_index_daily(
    *,
    credentials,
    trusted_cffex_http=False,
    reuse_history_archive=False,
    transport_budget=_BUDGET_UNSET,
):
    validate_transport_budget(transport_budget)
    _require_bool(trusted_cffex_http, "trusted_cffex_http")
    _require_bool(reuse_history_archive, "reuse_history_archive")
    resolve_token, auth_source = _lazy_credentials(credentials)
    source = _digest_identity("ifind_index_daily", {"index_identity_policy": "verified-v1"})

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return RowFetchResult(())
        for cell in sorted(cells, key=lambda c: (c.day, c.symbol or "")):
            if (
                cell.capability_id != SPOT_BAR
                or cell.day is None
                or not isinstance(cell.symbol, str)
            ):
                raise ValueError("spot-bar index observations require exchange-qualified symbols")
            validate_index_symbol(cell.symbol)
        client = IfindClient(
            resolve_token(),
            trusted_cffex_http=trusted_cffex_http,
            reuse_history_archive=reuse_history_archive,
            transport_budget=transport_budget,
        )
        return RowFetchResult(fetch_index_daily(cells, client=client))

    def cell_key(row):
        day = row["day"].date() if isinstance(row["day"], datetime) else row["day"]
        if isinstance(day, str):
            day = date.fromisoformat(day)
        return CoverageCell(SPOT_BAR, day, row["symbol"])

    return _spec(
        "ifind_index_daily_bars",
        SPOT_BAR,
        fetch,
        source=source,
        cell_key=cell_key,
        auth_source=auth_source,
    )


def _parse_index_codes(index_codes):
    if index_codes is None:
        return None
    if not isinstance(index_codes, dict):
        raise TypeError("index_codes must map requested symbols to supported iFinD index codes")
    if not index_codes:
        return {}
    mapping = {}
    for key, value in index_codes.items():
        if not isinstance(key, str) or not key or not isinstance(value, str):
            raise ValueError("index_codes keys and values must be nonempty strings")
        if value not in BLOCKS:
            raise ValueError(f"unsupported iFinD index code in index_codes: {value!r}")
        mapping[key] = value
    return mapping


def _create_index_constituents(*, credentials, index_codes=None, transport_budget=_BUDGET_UNSET):
    validate_transport_budget(transport_budget)
    mapping = _parse_index_codes(index_codes)
    source = _digest_identity(
        "ifind_index_constituents", {"index_codes": mapping if mapping is not None else None}
    )
    resolve_token, auth_source = _lazy_credentials(credentials)

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return RowFetchResult(())
        for cell in cells:
            if (
                cell.capability_id != INDEX_CONSTITUENTS
                or cell.day is None
                or not isinstance(cell.symbol, str)
                or not cell.symbol
            ):
                raise ValueError("expected dated index-constituents snapshot cells")
        if not mapping:
            raise ValueError("ifind_index_constituents is unconfigured: set index_codes")
        for cell in cells:
            if cell.symbol not in mapping:
                raise ValueError(
                    f"ifind_index_constituents has no configured mapping for {cell.symbol!r}"
                )
        client = IfindClient(resolve_token(), transport_budget=transport_budget)
        return RowFetchResult(fetch_index_constituents(cells, client=client, index_codes=mapping))

    def cell_key(row):
        day = row["day"].date() if isinstance(row["day"], datetime) else row["day"]
        if isinstance(day, str):
            day = date.fromisoformat(day)
        return CoverageCell(INDEX_CONSTITUENTS, day, row["symbol"])

    return _spec(
        "ifind_index_constituents",
        INDEX_CONSTITUENTS,
        fetch,
        source=source,
        cell_key=cell_key,
        auth_source=auth_source,
    )


def _parse_paths(paths):
    if paths is None:
        return None
    if not isinstance(paths, (list, tuple)):
        raise TypeError("paths must be a list of retained raw response paths")
    normalized = []
    for item in paths:
        if not isinstance(item, (str, Path)) or not str(item):
            raise ValueError("paths must contain nonempty filesystem paths")
        normalized.append(str(item))
    return tuple(normalized)


def _parse_member_mapping(mapping):
    if mapping is None:
        return None
    if not isinstance(mapping, dict):
        raise TypeError("mapping must map ISO trading dates to physical contract codes")
    normalized = {}
    for text, contract in mapping.items():
        if not isinstance(text, str) or not isinstance(contract, str) or not contract:
            raise ValueError("mapping must map ISO trading dates to contract codes")
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise ValueError("mapping dates must be ISO dates") from None
        if day.isoformat() != text:
            raise ValueError("mapping dates must be canonical ISO dates")
        normalized[text] = contract
    return normalized


def _create_member_positions(*, paths=None, mapping=None, qualification_digest=None):
    normalized_paths = _parse_paths(paths)
    normalized_mapping = _parse_member_mapping(mapping)
    if qualification_digest is not None and (
        not isinstance(qualification_digest, str) or not qualification_digest.strip()
    ):
        raise ValueError("qualification_digest must be a nonempty string")
    source = _digest_identity(
        "ifind_member_positions",
        {
            "paths": list(normalized_paths) if normalized_paths is not None else None,
            "mapping": normalized_mapping,
            "qualification_digest": qualification_digest,
        },
    )

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return RowFetchResult(())
        for cell in cells:
            if (
                cell.capability_id != FUTURE_MEMBER_POSITIONS
                or cell.day is None
                or not isinstance(cell.symbol, str)
                or not cell.symbol
            ):
                raise ValueError("expected dated member-position snapshot cells")
        if normalized_paths is None or normalized_mapping is None or not qualification_digest:
            raise ValueError(
                "ifind_member_positions is unconfigured: set paths, mapping and qualification_digest"
            )
        if not normalized_paths:
            raise ValueError("ifind_member_positions paths must not be empty")
        return RowFetchResult(
            fetch_member_positions(
                cells,
                paths=[Path(item) for item in normalized_paths],
                mapping=normalized_mapping,
                qualification_digest=qualification_digest,
            )
        )

    def cell_key(row):
        day = row.get("day", row.get("trading_date"))
        day = day.date() if isinstance(day, datetime) else day
        if isinstance(day, str):
            day = date.fromisoformat(day)
        return CoverageCell(FUTURE_MEMBER_POSITIONS, day, row["symbol"])

    return _spec(
        "ifind_member_positions",
        FUTURE_MEMBER_POSITIONS,
        fetch,
        source=source,
        cell_key=cell_key,
        transports=("file",),
    )


def _create_authority():
    def fetch(cells):
        raise ValueError("ifind_contract_authority is a file-only authority provider")

    return _spec(
        "ifind_contract_authority",
        FUTURE_CONTRACT_AUTHORITY,
        fetch,
        source="ifind-contract-authority",
        cell_key=_day_only_key(FUTURE_CONTRACT_AUTHORITY),
        transports=("file",),
    )


ifind_calendar = RowProviderFactory(
    "ifind_calendar", TRADING_CALENDAR, _create_calendar, credential_declaration=AUTH
)
ifind_execution_costs = costs.factory
ifind_contract_bars = RowProviderFactory(
    "ifind_contract_bars",
    FUTURE_BAR_MINUTE,
    _create_contract_bars,
    credential_declaration=AUTH,
)
ifind_index_bars = RowProviderFactory(
    "ifind_index_bars",
    SPOT_BAR_MINUTE,
    _create_index_bars,
    credential_declaration=AUTH,
)
ifind_contract_authority = RowProviderFactory(
    "ifind_contract_authority", FUTURE_CONTRACT_AUTHORITY, _create_authority
)
ifind_index_daily_bars = RowProviderFactory(
    "ifind_index_daily_bars",
    SPOT_BAR,
    _create_index_daily,
    credential_declaration=AUTH,
)
ifind_index_constituents = RowProviderFactory(
    "ifind_index_constituents",
    INDEX_CONSTITUENTS,
    _create_index_constituents,
    credential_declaration=AUTH,
)
ifind_member_positions = RowProviderFactory(
    "ifind_member_positions",
    FUTURE_MEMBER_POSITIONS,
    _create_member_positions,
)

DAL_PROVIDERS = {
    provider.provider_id: provider
    for provider in (
        ifind_calendar,
        ifind_execution_costs,
        ifind_contract_bars,
        ifind_index_bars,
        ifind_contract_authority,
        ifind_index_daily_bars,
        ifind_index_constituents,
        ifind_member_positions,
    )
}
