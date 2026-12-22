"""File-only iFinD pinned readers for retained historical revisions.

Provider callbacks in this module validate revision layout, coverage and clocks.
DAL owns independent expected-record admission, canonical capability identities
and legacy minute-interval rules; callbacks must not duplicate those checks.
"""

import json
import re
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache

from joseph_dal.coverage import CatalogCompleteness, Coverage, CoverageCell
from joseph_dal.legacy_adapter import LegacyAdapter, register_legacy_adapter

from .capabilities import DAL_PROVIDERS as READERS
from .capabilities import ContractCatalogProvider
from .legacy_adapter import legacy_registration

_DAY_FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.json")
_CATALOG_FIELDS = ("symbol", "product", "listing_date", "maturity_date")
_OBSERVATION_FIELDS = ("close", "open_interest", "volume")


def _clock(raw):
    if type(raw) is not str:
        raise ValueError("missing iFinD observation timezone")
    try:
        value = datetime.fromisoformat(raw)
    except TypeError as exc:
        raise ValueError("missing iFinD observation timezone") from exc
    if value.utcoffset() is None:
        raise ValueError("missing iFinD observation timezone")
    return value.astimezone(UTC)


def _window(rev):
    window = rev.record.window
    if window is None:
        raise ValueError("iFinD pinned revision requires a window")
    return window


def _coverage(rev, cells, **kwargs):
    values = list(cells)
    window = _window(rev)
    if len(values) != len(set(values)) or any(
        not isinstance(cell, CoverageCell)
        or cell.capability_id != rev.record.capability_id
        or cell.day is None
        or not window.start <= cell.day <= window.end
        for cell in values
    ):
        raise ValueError("duplicate, wrong or out-of-window iFinD coverage")
    return Coverage(rev.record.source, rev.record.schema_version, frozenset(values), True, **kwargs)


def _publication(rev):
    publication = json.loads(rev.read_bytes("publication.json"))
    if type(publication) is not dict:
        raise ValueError("invalid iFinD publication")
    if publication.get("closed_through") != _window(rev).end.isoformat():
        raise ValueError("invalid publication boundary")
    _clock(publication.get("observed_at"))
    convention = publication.get("availability_convention")
    if not isinstance(convention, str) or not convention:
        raise ValueError("invalid publication availability convention")
    return publication


def _calendar_rows(rev):
    rows = json.loads(rev.read_bytes("calendar.json"))
    if type(rows) is not list:
        raise ValueError("invalid calendar rows")
    window = _window(rev)
    expected = (window.end - window.start).days + 1
    if len(rows) != expected:
        raise ValueError("incomplete calendar")
    for offset, row in enumerate(rows):
        day = window.start + timedelta(days=offset)
        if not isinstance(row, dict) or row.get("day") != day.isoformat():
            raise ValueError("incomplete calendar")
        if type(row.get("is_trading")) is not bool:
            raise ValueError("invalid calendar trading flag")
        if "subject" in row and row["subject"] is not None:
            raise ValueError("invalid calendar subject")
        clock = _clock(row.get("known_at"))
        if "timestamp" in row and _clock(row["timestamp"]) != clock:
            raise ValueError("calendar event and availability clocks differ")
    return rows


def _calendar(rev):
    """Shared calendar row validator used by the pinned research providers."""
    return _calendar_rows(rev)


def _verify_calendar_declarations(rev, rows):
    paths = {entry.path for entry in rev.record.files}
    window = _window(rev)
    expected = [row["day"] for row in rows]
    has_coverage = "coverage.json" in paths
    has_publication = "publication.json" in paths
    research = (
        rev.record.source == "ifind-research-calendar"
        or rev.record.schema_version == "ifind-research-calendar-1"
    )
    if research and not (has_coverage and has_publication):
        raise ValueError("incomplete calendar coverage/publication")
    if has_coverage != has_publication:
        raise ValueError("inconsistent calendar coverage/publication")
    if has_coverage:
        coverage = json.loads(rev.read_bytes("coverage.json"))
        if (
            not isinstance(coverage, dict)
            or coverage.get("start") != window.start.isoformat()
            or coverage.get("end") != window.end.isoformat()
            or coverage.get("complete") is not True
            or coverage.get("days") != expected
        ):
            raise ValueError("invalid calendar coverage")
    if has_publication:
        _publication(rev)


def _calendar_coverage(rev):
    rows = _calendar(rev)
    _verify_calendar_declarations(rev, rows)
    return _coverage(
        rev,
        [
            CoverageCell(rev.record.capability_id, date.fromisoformat(row["day"]), None)
            for row in rows
        ],
        complete=True,
    )


def _calendar_events(rev, cells):
    rows = _calendar(rev)
    covered = _calendar_coverage(rev).cells
    cells = frozenset(cells)
    if not cells <= covered:
        raise ValueError("uncovered calendar cells")
    publication = _publication(rev)
    for row in rows:
        cell = CoverageCell(rev.record.capability_id, date.fromisoformat(row["day"]), None)
        if cell in cells:
            yield (
                cell,
                _clock(row["known_at"]),
                {
                    **row,
                    "observed_at": publication["observed_at"],
                    "availability_convention": publication["availability_convention"],
                },
            )


def _published_end(rev):
    _publication(rev)
    return _end(rev)


def _end(rev):
    return _window(rev).end + timedelta(days=1)


def _window_coverage(rev):
    return _window_index(rev, rev.read_bytes("cells.json"))


def _symbol_is_valid(capability, symbol):
    if capability == "execution-costs":
        return symbol is None
    return isinstance(symbol, str) and bool(symbol)


@lru_cache(maxsize=8)
def _window_index(rev, raw):
    record = rev.record
    capability = record.capability_id
    manifest = json.loads(raw)
    if type(manifest) is not list:
        raise ValueError("invalid iFinD window cells")
    cells = []
    for item in manifest:
        if not isinstance(item, (list, tuple)) or len(item) != 2 or not isinstance(item[0], str):
            raise ValueError("invalid iFinD window cell layout")
        day = date.fromisoformat(item[0])
        if not _symbol_is_valid(capability, item[1]):
            raise ValueError("invalid iFinD window cell symbol")
        cells.append(CoverageCell(capability, day, item[1]))
    coverage = _coverage(rev, cells)
    days = {cell.day for cell in coverage.cells}
    paths = {entry.path for entry in record.files}
    day_paths = {path for path in paths if _DAY_FILE.fullmatch(path)}
    expected_paths = {f"{day.isoformat()}.json" for day in days}
    if day_paths != expected_paths:
        raise ValueError("iFinD window day files differ from coverage cells")
    return coverage


def _require_day(rows, day, capability):
    if type(rows) is not list:
        raise ValueError("invalid study-window day layout")
    cells = set()
    seen = set()
    for entry in rows:
        if (
            not isinstance(entry, (list, tuple))
            or len(entry) != 2
            or not isinstance(entry[1], dict)
        ):
            raise ValueError("invalid study-window row layout")
        row_subject, row = entry
        if not _symbol_is_valid(capability, row_subject):
            raise ValueError("invalid study-window row subject")
        cell = CoverageCell(capability, day, row_subject)
        cells.add(cell)
        if capability == "contract-observation":
            if row.get("trading_date") != day.isoformat():
                raise ValueError("wrong study-window observation day")
            if row.get("symbol") != row_subject:
                raise ValueError("wrong study-window observation symbol")
            clocks = []
            for name in _OBSERVATION_FIELDS:
                field = row.get(name)
                if not isinstance(field, dict) or field.get("value") is None:
                    raise ValueError("incomplete study-window observation")
                clock = _clock(field.get("known_at"))
                field["known_at"] = clock
                clocks.append(clock)
            key = (row_subject, row.get("trading_date"), row.get("symbol"))
            if key in seen:
                raise ValueError("duplicate study-window observation")
            seen.add(key)
            stamp = max(clocks)
        else:
            required = {
                "execution-costs": {"symbol", "trading_date", "known_at"},
                "contract-day": {"day", "product", "symbol", "known_at"},
                "index-bars-5m": {"day", "symbol", "known_at", "open", "close"},
                "contract-bars-5m": {
                    "day",
                    "symbol",
                    "known_at",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                },
            }[capability]
            if not required <= set(row):
                raise ValueError("wrong study-window row layout")
            if "day" in row and row["day"] != day.isoformat():
                raise ValueError("wrong study-window row day")
            if "trading_date" in row and row["trading_date"] != day.isoformat():
                raise ValueError("wrong study-window row day")
            if capability == "execution-costs":
                if not isinstance(row.get("trading_date"), str):
                    raise ValueError("missing study-window cost day")
                if not isinstance(row.get("symbol"), str) or not row["symbol"]:
                    raise ValueError("missing study-window cost symbol")
                if row_subject is not None:
                    raise ValueError("wrong study-window cost subject")
                key = (row["symbol"], row["trading_date"])
            elif capability == "contract-day":
                if row.get("day") != day.isoformat() or row.get("product") != row_subject:
                    raise ValueError("wrong study-window contract-day row")
                if "subject" in row and row["subject"] != row_subject:
                    raise ValueError("wrong study-window contract-day subject")
                availability = row.get("availability")
                if availability is not None:
                    if not isinstance(availability, dict):
                        raise ValueError("invalid study-window availability")
                    for value in availability.values():
                        if value is not None:
                            _clock(value)
                key = (row_subject, row.get("timestamp"), row.get("symbol"))
            else:
                if row.get("day") != day.isoformat():
                    raise ValueError("wrong study-window row day")
                if "subject" in row and row["subject"] != row_subject:
                    raise ValueError("wrong study-window row subject")
                key = (row_subject, row.get("timestamp"), row.get("symbol"))
            if key in seen:
                raise ValueError("duplicate study-window row")
            seen.add(key)
            stamp = _clock(row.get("known_at"))
            if "timestamp" in row:
                row["timestamp"] = _clock(row["timestamp"]).isoformat()
        yield cell, stamp, row


def _window_events(rev, cells):
    capability = rev.record.capability_id
    covered = _window_index(rev, rev.read_bytes("cells.json"))
    requested = frozenset(cells)
    if (
        any(cell.capability_id != capability for cell in requested)
        or not requested <= covered.cells
    ):
        raise ValueError("uncovered study-window cells")
    by_day = sorted({cell.day for cell in requested})
    decoded = []
    for day in by_day:
        rows = json.loads(rev.read_bytes(f"{day.isoformat()}.json"))
        covered_day = {cell for cell in covered.cells if cell.day == day}
        observed = set()
        seen_keys = set()
        day_events = []
        for cell, stamp, row in _require_day(rows, day, capability):
            if cell not in covered_day:
                raise ValueError(
                    f"row outside study-window coverage: {capability}/{day.isoformat()}/{cell.symbol}"
                )
            observed.add(cell)
            key = (cell, row.get("timestamp"), row.get("symbol"), row.get("trading_date"))
            if key in seen_keys:
                raise ValueError(
                    f"duplicate study-window row: {capability}/{day.isoformat()}/{cell.symbol}"
                )
            seen_keys.add(key)
            if cell in requested:
                day_events.append((cell, stamp, row))
        missing = sorted(
            covered_day - observed,
            key=lambda cell: (cell.day, cell.symbol or ""),
        )
        if missing:
            names = ", ".join(f"{capability}/{day.isoformat()}/{cell.symbol}" for cell in missing)
            raise ValueError(f"missing study-window rows for covered cell/day: {names}")
        decoded.extend(day_events)
    yield from decoded


class _Catalog(ContractCatalogProvider):
    source = "ifind-research-contract-catalog"
    schema = source + "-1"
    capability = "contract-catalog"

    @classmethod
    def coverage(cls, rev):
        if not cls.compatible(rev) or rev.record.window is None:
            raise ValueError("incompatible catalog")
        if "publication.json" not in {entry.path for entry in rev.record.files}:
            raise ValueError("missing catalog publication")
        _publication(rev)
        return cls._verified(rev, rev.read_bytes("coverage.json"))

    @classmethod
    @lru_cache(maxsize=1)
    def _verified(cls, rev, raw):
        payload = json.loads(raw)
        if type(payload) is not dict or type(payload.get("completeness")) is not list:
            raise ValueError("invalid catalog coverage")
        paths = {entry.path for entry in rev.record.files}
        window = _window(rev)
        evidence = []
        declared_days = set()
        for item in payload["completeness"]:
            if (
                not isinstance(item, dict)
                or {"day", "product", "known_at"} - set(item)
                or not isinstance(item["day"], str)
                or not isinstance(item["product"], str)
                or not item["product"]
            ):
                raise ValueError("invalid catalog completeness")
            day = date.fromisoformat(item["day"])
            if not window.start <= day <= window.end:
                raise ValueError("invalid catalog coverage")
            if f"days/{day}.json" not in paths:
                raise ValueError("missing catalog day")
            declared_days.add(day.isoformat())
            cell = CoverageCell(cls.capability, day, item["product"])
            evidence.append(
                CatalogCompleteness(
                    cell,
                    rev.record.revision_id,
                    rev.record.content_digest,
                    _clock(item["known_at"]),
                )
            )
        day_paths = {
            path.removeprefix("days/").removesuffix(".json")
            for path in paths
            if path.startswith("days/") and path.endswith(".json")
        }
        if day_paths != declared_days:
            raise ValueError("invalid catalog coverage")
        return _coverage(
            rev,
            [item.cell for item in evidence],
            complete=True,
            catalog_completeness=tuple(evidence),
        )

    @classmethod
    def iter_events_scoped(cls, revision, capability, *, cells):
        if capability != cls.capability or not cls.compatible(revision):
            raise ValueError("unsupported catalog capability")
        covered = cls.coverage(revision).cells
        requested = frozenset(cells)
        if not requested <= covered:
            raise ValueError("uncovered catalog cells")
        events = []
        for day in sorted({cell.day for cell in requested}):
            rows = json.loads(revision.read_bytes(f"days/{day.isoformat()}.json"))
            if type(rows) is not list:
                raise ValueError("invalid catalog day layout")
            seen = set()
            for row in rows:
                if type(row) is not dict:
                    raise ValueError("invalid catalog row")
                if "day" in row and row["day"] != day.isoformat():
                    raise ValueError("wrong catalog row day")
                if "subject" in row and row["subject"] != row.get("product"):
                    raise ValueError("wrong catalog row subject")
                for field in _CATALOG_FIELDS:
                    value = row.get(field)
                    if not isinstance(value, str) or not value:
                        raise ValueError("incomplete catalog row")
                cell = CoverageCell(cls.capability, day, row["product"])
                if cell not in covered:
                    raise ValueError("catalog row outside coverage")
                key = (cell, row["symbol"])
                if key in seen:
                    raise ValueError("duplicate catalog row")
                seen.add(key)
                try:
                    listing = date.fromisoformat(row["listing_date"])
                    maturity = date.fromisoformat(row["maturity_date"])
                except (TypeError, ValueError):
                    raise ValueError("invalid catalog listing dates") from None
                if listing > maturity:
                    raise ValueError("invalid catalog listing dates")
                try:
                    known_at = datetime.fromisoformat(row["known_at"])
                except (TypeError, ValueError):
                    raise ValueError("invalid catalog visibility") from None
                if known_at.utcoffset() is None:
                    raise ValueError("invalid catalog visibility")
                clocks = row.get("field_known_at")
                if not isinstance(clocks, dict) or any(
                    field not in clocks for field in _CATALOG_FIELDS
                ):
                    raise ValueError("incomplete catalog field clocks")
                field_clocks = {}
                for key_name, value in clocks.items():
                    if not isinstance(key_name, str) or not key_name:
                        raise ValueError("invalid catalog field clock name")
                    try:
                        clock = datetime.fromisoformat(value)
                    except (TypeError, ValueError):
                        raise ValueError("invalid catalog visibility") from None
                    if clock.utcoffset() is None:
                        raise ValueError("invalid catalog visibility")
                    field_clocks[key_name] = clock
                decoded = {
                    **row,
                    "listing_date": listing,
                    "maturity_date": maturity,
                    "known_at": known_at,
                    "field_known_at": field_clocks,
                }
                if cell not in requested:
                    continue
                events.append((known_at, cell, decoded))
        events.sort(key=lambda item: (item[0], item[1].day, item[1].symbol, item[2]["symbol"]))
        for clock, cell, row in events:
            yield cell, clock.astimezone(UTC), row


def _register(name, source, schema, cap, coverage, decode, boundary):
    adapter = LegacyAdapter(
        name + "-pinned",
        name,
        source,
        schema,
        cap,
        coverage,
        decode,
        closed_week_before_for_revision=boundary,
    )
    return register_legacy_adapter(adapter).provider


_PINNED_READERS = ["ifind_pinned_" + name.removeprefix("ifind_") for name in READERS] + [
    "ifind_pinned_stock_bars",
    "ifind_pinned_index_daily_bars",
    "ifind_pinned_index_constituents",
    "ifind_pinned_member_positions",
]
DAL_PROVIDERS = {name: legacy_registration(name).provider for name in _PINNED_READERS}
DAL_PROVIDERS["ifind_research_calendar"] = _register(
    "ifind_research_calendar",
    "ifind-research-calendar",
    "ifind-research-calendar-1",
    "trading_calendar",
    _calendar_coverage,
    _calendar_events,
    _published_end,
)
DAL_PROVIDERS["ifind_research_contract_catalog"] = _register(
    "ifind_research_contract_catalog",
    _Catalog.source,
    _Catalog.schema,
    _Catalog.capability,
    _Catalog.coverage,
    lambda rev, cells: _Catalog.iter_events_scoped(rev, _Catalog.capability, cells=cells),
    _published_end,
)
for capability in (
    "index-bars-5m",
    "contract-bars-5m",
    "contract-day",
    "contract-observation",
    "execution-costs",
):
    name = "ifind_study_" + capability.replace("-", "_")
    schema = "1" if capability == "execution-costs" else name + "-1"
    DAL_PROVIDERS[name] = _register(
        name, name, schema, capability, _window_coverage, _window_events, _end
    )

# Entry points resolve these exact provider objects.
ifind_pinned_execution_costs = DAL_PROVIDERS["ifind_pinned_execution_costs"]
ifind_pinned_contract_authority = DAL_PROVIDERS["ifind_pinned_contract_authority"]
ifind_pinned_calendar = DAL_PROVIDERS["ifind_pinned_calendar"]
ifind_pinned_contract_bars = DAL_PROVIDERS["ifind_pinned_contract_bars"]
ifind_pinned_index_bars = DAL_PROVIDERS["ifind_pinned_index_bars"]
ifind_pinned_contract_day = DAL_PROVIDERS["ifind_pinned_contract_day"]
ifind_pinned_contract_catalog = DAL_PROVIDERS["ifind_pinned_contract_catalog"]
ifind_pinned_contract_observation = DAL_PROVIDERS["ifind_pinned_contract_observation"]
ifind_pinned_stock_bars = DAL_PROVIDERS["ifind_pinned_stock_bars"]
ifind_pinned_index_daily_bars = DAL_PROVIDERS["ifind_pinned_index_daily_bars"]
ifind_pinned_index_constituents = DAL_PROVIDERS["ifind_pinned_index_constituents"]
ifind_pinned_member_positions = DAL_PROVIDERS["ifind_pinned_member_positions"]
ifind_research_calendar = DAL_PROVIDERS["ifind_research_calendar"]
ifind_research_contract_catalog = DAL_PROVIDERS["ifind_research_contract_catalog"]
ifind_study_index_bars_5m = DAL_PROVIDERS["ifind_study_index_bars_5m"]
ifind_study_contract_bars_5m = DAL_PROVIDERS["ifind_study_contract_bars_5m"]
ifind_study_contract_day = DAL_PROVIDERS["ifind_study_contract_day"]
ifind_study_contract_observation = DAL_PROVIDERS["ifind_study_contract_observation"]
ifind_study_execution_costs = DAL_PROVIDERS["ifind_study_execution_costs"]
