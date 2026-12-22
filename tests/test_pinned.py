"""Installed, offline pinned-reader behavior for historical iFinD revisions."""

import hashlib
import inspect
import json
import os
import socket
from datetime import UTC, date, datetime, timedelta
from importlib import import_module
from importlib.metadata import entry_points
from pathlib import Path
from types import SimpleNamespace

import joseph_dal
import pytest
from joseph_api import RevisionRecord
from joseph_dal import (
    PROVIDER_ENTRY_POINT_GROUP,
    discover_batch_providers,
    select_preflight,
)
from joseph_dal.coverage import CoverageCell
from joseph_dal.exceptions import RevisionVerificationError
from joseph_dal.preflight import GapError
from joseph_dal.universe_filter import admitted_catalog
from joseph_dal.verify import admit_receipt_file
from legacy_fixtures import legacy_revision
from pinned_fixtures import (
    bar_row,
    calendar_files,
    catalog_files,
    catalog_row,
    contract_day_row,
    cost_row,
    encode,
    observation_row,
    study_files,
    write_revision,
)
from test_calendar import sample as calendar_sample
from test_catalog import publish as catalog_fixture
from test_execution_costs import publish as costs_fixture
from test_stream_providers import historical_bars, historical_day, historical_index_bars

from joseph_dal_ifind import capabilities, pinned
from joseph_dal_ifind.authority import publish_contract_authority
from joseph_dal_ifind.calendar import publish_calendar
from joseph_dal_ifind.capabilities import publish_observation
from joseph_dal_ifind.revision import (
    publish_contract_day,
    publish_index_bars,
    publish_sample,
)

PROVIDER_NAMES = {
    "ifind_pinned_execution_costs",
    "ifind_pinned_contract_authority",
    "ifind_pinned_calendar",
    "ifind_pinned_contract_bars",
    "ifind_pinned_index_bars",
    "ifind_pinned_contract_day",
    "ifind_pinned_contract_catalog",
    "ifind_pinned_contract_observation",
    "ifind_pinned_stock_bars",
    "ifind_pinned_index_daily_bars",
    "ifind_pinned_index_constituents",
    "ifind_pinned_member_positions",
    "ifind_research_calendar",
    "ifind_research_contract_catalog",
    "ifind_study_index_bars_5m",
    "ifind_study_contract_bars_5m",
    "ifind_study_contract_day",
    "ifind_study_contract_observation",
    "ifind_study_execution_costs",
}

IDENTITIES = {
    "ifind_pinned_execution_costs": (
        "ifind-execution-costs-window",
        "1",
        "execution-costs",
        "execution-costs",
    ),
    "ifind_pinned_contract_authority": (
        "ifind-contract-authority",
        "ifind-contract-authority-1",
        "future-contract-authority",
        "contract-authority",
    ),
    "ifind_pinned_calendar": (
        "ifind-calendar",
        "ifind-calendar-1",
        "trading-calendar",
        "trading_calendar",
    ),
    "ifind_pinned_contract_bars": (
        "ifind",
        "ifind-contract-bars-5m-1",
        "future-bar-minute",
        "contract-bars-5m",
    ),
    "ifind_pinned_index_bars": (
        "ifind",
        "ifind-index-bars-5m-1",
        "spot-bar-minute",
        "index-bars-5m",
    ),
    "ifind_pinned_contract_day": (
        "ifind",
        "ifind-contract-day-offline-1",
        "future-bar",
        "contract-day",
    ),
    "ifind_pinned_contract_catalog": (
        "ifind-contract-catalog-window",
        "ifind-contract-catalog-1",
        "future-contract-catalog",
        "contract-catalog",
    ),
    "ifind_pinned_contract_observation": (
        "ifind-contract-observation-window",
        "ifind-contract-observation-1",
        "contract-observation",
        "contract-observation",
    ),
    "ifind_pinned_stock_bars": (
        "ifind-stock-daily",
        "ifind-stock-daily-1",
        "spot-bar",
        "daily_bars",
    ),
    "ifind_pinned_index_daily_bars": (
        "ifind-index-daily",
        "ifind-index-daily-1",
        "spot-bar",
        "index_bars",
    ),
    "ifind_pinned_index_constituents": (
        "ifind-index-constituents",
        "ifind-index-constituents-1",
        "index-constituents",
        "index_constituents",
    ),
    "ifind_pinned_member_positions": (
        "ifind",
        "1",
        "future-member-positions",
        "futures-member-positions",
    ),
    "ifind_research_calendar": (
        "ifind-research-calendar",
        "ifind-research-calendar-1",
        "trading-calendar",
        "trading_calendar",
    ),
    "ifind_research_contract_catalog": (
        "ifind-research-contract-catalog",
        "ifind-research-contract-catalog-1",
        "future-contract-catalog",
        "contract-catalog",
    ),
    "ifind_study_index_bars_5m": (
        "ifind_study_index_bars_5m",
        "ifind_study_index_bars_5m-1",
        "spot-bar-minute",
        "index-bars-5m",
    ),
    "ifind_study_contract_bars_5m": (
        "ifind_study_contract_bars_5m",
        "ifind_study_contract_bars_5m-1",
        "future-bar-minute",
        "contract-bars-5m",
    ),
    "ifind_study_contract_day": (
        "ifind_study_contract_day",
        "ifind_study_contract_day-1",
        "future-bar",
        "contract-day",
    ),
    "ifind_study_contract_observation": (
        "ifind_study_contract_observation",
        "ifind_study_contract_observation-1",
        "contract-observation",
        "contract-observation",
    ),
    "ifind_study_execution_costs": (
        "ifind_study_execution_costs",
        "1",
        "execution-costs",
        "execution-costs",
    ),
}

CANONICAL_PROVIDERS = {
    "ifind_execution_costs": ("capabilities", "execution_costs"),
    "ifind_contract_authority": ("capabilities", "ContractAuthorityProvider"),
    "ifind_calendar": ("capabilities", "CalendarProvider"),
    "ifind_contract_bars": ("capabilities", "ContractBarProvider"),
    "ifind_index_bars": ("capabilities", "IndexBarProvider"),
    "ifind_contract_day": ("capabilities", "ContractDayProvider"),
    "ifind_contract_catalog": ("capabilities", "ContractCatalogProvider"),
    "ifind_contract_observation": ("capabilities", "ContractObservationProvider"),
    "ifind_stock_bars": ("stock_bars", "StockBarsProvider"),
    "ifind_index_daily_bars": ("index_daily_bars", "IndexDailyBarsProvider"),
    "ifind_index_constituents": ("index_constituents", "IndexConstituentsProvider"),
    "ifind_index_constituents_live": (
        "index_constituents_live",
        "LiveIndexConstituentsProvider",
    ),
    "ifind_member_positions": ("member_positions_provider", "MemberPositionsProvider"),
}

_DAL_601 = hasattr(joseph_dal, "admit_capabilities")


def _adapter_id(name):
    return f"{name}-legacy" if name.startswith("ifind_pinned_") else f"{name}-pinned"


def _registrations():
    return discover_batch_providers([pinned], trusted_local_providers=pinned.DAL_PROVIDERS)


def test_discovery_surfaces_same_provider_objects_without_credentials(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("discovery must not use network or credentials")

    import joseph_api

    import joseph_dal_ifind.client  # noqa: F401 - preload stdlib HTTP/SSL imports

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(joseph_api, "resolve_auth", forbidden)

    registrations = _registrations()
    assert set(pinned.DAL_PROVIDERS) == PROVIDER_NAMES
    assert set(registrations) == PROVIDER_NAMES
    assert all(
        registrations[name].provider is pinned.DAL_PROVIDERS[name] for name in PROVIDER_NAMES
    )
    assert all(registrations[name].transports == ("file",) for name in PROVIDER_NAMES)
    entries = {}
    for entry in entry_points(group=PROVIDER_ENTRY_POINT_GROUP):
        if entry.name in PROVIDER_NAMES:
            entries.setdefault(entry.name, []).append(entry)
    for name in sorted(PROVIDER_NAMES):
        (entry,) = entries[name]
        assert entry.value == f"joseph_dal_ifind.pinned:{name}"
        assert entry.load() is pinned.DAL_PROVIDERS[name]
    from joseph_dal.daily import _registrations as installed_registrations

    row_capabilities = {}
    installed = installed_registrations(
        SimpleNamespace(list=False, provider=None, module=None),
        row_capabilities=row_capabilities,
    )
    assert row_capabilities == {"ifind_execution_costs": "execution-costs"}
    for name in PROVIDER_NAMES:
        assert installed[name].provider is pinned.DAL_PROVIDERS[name]
        provider = pinned.DAL_PROVIDERS[name]
        assert provider.requires_expected_record is True
        assert provider.legacy_adapter == {"id": _adapter_id(name)}
        assert not hasattr(provider, "auth")
        assert not hasattr(provider, "offline_declarations")
        with pytest.raises(ValueError, match="read.only"):
            list(provider().acquire(frozenset(), target_dir=Path("unused")))
    for name, (module_name, attribute) in CANONICAL_PROVIDERS.items():
        module = __import__(f"joseph_dal_ifind.{module_name}", fromlist=["DAL_PROVIDERS"])
        provider = getattr(module, attribute)
        assert module.DAL_PROVIDERS[name] is provider
        (entry,) = [
            item for item in entry_points(group=PROVIDER_ENTRY_POINT_GROUP) if item.name == name
        ]
        assert entry.value == f"joseph_dal_ifind.{module_name}:{attribute}"
        assert entry.load() is provider
        assert provider.provider_id == name
        if name != "ifind_execution_costs":
            assert installed[name].provider is provider


def test_installed_execution_costs_entry_point_is_row_capable():
    from joseph_dal.ingest import discover as ingest_discover
    from joseph_dal.row_provider import RowProviderFactory, RowProviderSpec

    (entry,) = [
        item
        for item in entry_points(group=PROVIDER_ENTRY_POINT_GROUP)
        if item.name == "ifind_execution_costs"
    ]
    assert entry.value == "joseph_dal_ifind.capabilities:execution_costs"
    factory = entry.load()
    assert factory is capabilities.execution_costs
    assert isinstance(factory, RowProviderFactory)
    registration = ingest_discover(
        "ifind_execution_costs",
        provider_settings={
            "ifind_execution_costs": {
                "contracts_by_day": {"2026-12-11": ["IF2612.CFE", "IF2701.CFE"]},
                "historical_database": True,
            }
        },
    )
    spec = registration.provider.row_spec
    assert isinstance(spec, RowProviderSpec)
    assert (spec.provider_id, spec.capability_id) == (
        "ifind_execution_costs",
        "execution-costs",
    )
    assert registration.capabilities["execution-costs"].source == spec.source


def test_historical_identities_and_legacy_adapter_registration():
    for name, expected in IDENTITIES.items():
        provider = pinned.DAL_PROVIDERS[name]
        actual = (
            provider.source,
            provider.schema_version,
            provider.capability_id,
            provider.legacy_capability_id,
        )
        assert actual == expected, name
        assert next(iter(provider.capabilities)).capability_id == expected[2]
        assert len(provider.capabilities) == 1
        assert provider.legacy_adapter == {"id": _adapter_id(name)}
    # Even though DAL rejects retired IDs in new declarations, the legacy adapters
    # are discovered under their canonical declarations while keeping original receipts.
    registrations = _registrations()
    assert all(registrations[name].provider.legacy_adapter is not None for name in PROVIDER_NAMES)


def _installed_registration(name):
    (entry,) = [
        item for item in entry_points(group=PROVIDER_ENTRY_POINT_GROUP) if item.name == name
    ]
    provider = entry.load()
    module = import_module(entry.module)
    registrations = discover_batch_providers([module], provider_ids={name})
    assert registrations[name].provider is provider
    return registrations, provider


def _installed_read(tmp_path, tag, provider_name, cell, root, pin):
    if provider_name in pinned.DAL_PROVIDERS:
        registrations = _registrations()
        provider = pinned.DAL_PROVIDERS[provider_name]
    else:
        registrations, provider = _installed_registration(provider_name)
    _, result = select_preflight(
        [cell],
        [provider_name],
        registrations,
        work_dir=tmp_path / f"work-{tag}",
        revisions=(root,),
        expected_record=pin,
        persist_manifest=False,
    )
    revision = result.revisions[0].revision
    assert revision.record == pin
    return (
        provider,
        provider.coverage(revision).cells,
        list(provider.iter_events(revision, cell.capability_id)),
    )


def test_installed_canonical_and_pinned_fresh_receipt_reads(tmp_path):
    calendar_root = tmp_path / "fresh-calendar"
    calendar_record = publish_calendar(calendar_sample(), calendar_root)
    calendar_cell = CoverageCell("trading-calendar", calendar_record.window.start, None)
    _, cells, events = _installed_read(
        tmp_path,
        "calendar-canonical",
        "ifind_calendar",
        calendar_cell,
        calendar_root,
        calendar_record,
    )
    legacy_root, legacy_pin = legacy_revision(
        calendar_root, tmp_path / "legacy-calendar", "trading_calendar"
    )
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "calendar-pinned",
        "ifind_pinned_calendar",
        calendar_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events

    catalog_root, catalog_record = catalog_fixture(tmp_path)
    catalog_day = catalog_record.window.start
    catalog_cell = CoverageCell("future-contract-catalog", catalog_day, "CFFEX.IF")
    _, cells, events = _installed_read(
        tmp_path,
        "catalog-canonical",
        "ifind_contract_catalog",
        catalog_cell,
        catalog_root,
        catalog_record,
    )
    legacy_root, legacy_pin = legacy_revision(
        catalog_root, tmp_path / "legacy-catalog", "contract-catalog"
    )
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "catalog-pinned",
        "ifind_pinned_contract_catalog",
        catalog_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events

    bars_pins = publish_sample(historical_bars(), tmp_path / "bars")
    bars_root = tmp_path / "bars" / "bars"
    bars_cell = CoverageCell("future-bar-minute", bars_pins.bars.window.start, "IF", 5)
    _, cells, events = _installed_read(
        tmp_path,
        "bars-canonical",
        "ifind_contract_bars",
        bars_cell,
        bars_root,
        bars_pins.bars,
    )
    legacy_root, legacy_pin = legacy_revision(
        bars_root, tmp_path / "legacy-bars", "contract-bars-5m"
    )
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "bars-pinned",
        "ifind_pinned_contract_bars",
        bars_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events

    index_pin = publish_index_bars(historical_index_bars(), tmp_path / "index")
    index_cell = CoverageCell("spot-bar-minute", index_pin.window.start, "IF", 5)
    _, cells, events = _installed_read(
        tmp_path,
        "index-canonical",
        "ifind_index_bars",
        index_cell,
        tmp_path / "index",
        index_pin,
    )
    legacy_root, legacy_pin = legacy_revision(
        tmp_path / "index", tmp_path / "legacy-index", "index-bars-5m"
    )
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "index-pinned",
        "ifind_pinned_index_bars",
        index_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events

    day_pins = publish_contract_day(historical_day(), tmp_path / "day")
    day_root = tmp_path / "day" / "contract-day"
    day_pin = day_pins.contract_day
    day_cell = CoverageCell("future-bar", day_pin.window.start, "IF")
    _, cells, events = _installed_read(
        tmp_path,
        "day-canonical",
        "ifind_contract_day",
        day_cell,
        day_root,
        day_pin,
    )
    legacy_root, legacy_pin = legacy_revision(day_root, tmp_path / "legacy-day", "contract-day")
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "day-pinned",
        "ifind_pinned_contract_day",
        day_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events

    observation_source = admit_receipt_file(day_root, "receipt.json", day_pin)
    observation_record = publish_observation(observation_source, tmp_path / "observation")
    observation_cell = CoverageCell(
        "contract-observation",
        historical_day().trade_date,
        historical_day().rows[0].symbol,
    )
    _, cells, events = _installed_read(
        tmp_path,
        "observation-canonical",
        "ifind_contract_observation",
        observation_cell,
        tmp_path / "observation",
        observation_record,
    )
    legacy_root, legacy_pin = legacy_revision(
        tmp_path / "observation",
        tmp_path / "legacy-observation",
        "contract-observation",
    )
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "observation-pinned",
        "ifind_pinned_contract_observation",
        observation_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events

    authority_record = publish_contract_authority(
        [index_pin], [index_pin.window.start], tmp_path / "authority"
    )
    authority_cell = CoverageCell("future-contract-authority", index_pin.window.start, None)
    _, cells, events = _installed_read(
        tmp_path,
        "authority-canonical",
        "ifind_contract_authority",
        authority_cell,
        tmp_path / "authority",
        authority_record,
    )
    legacy_root, legacy_pin = legacy_revision(
        tmp_path / "authority",
        tmp_path / "legacy-authority",
        "contract-authority",
    )
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "authority-pinned",
        "ifind_pinned_contract_authority",
        authority_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events == legacy_events == []


def test_installed_pinned_execution_costs_reader_under_new_name(tmp_path):
    root, record = costs_fixture(tmp_path / "costs-src")
    cell = CoverageCell("execution-costs", record.window.start, None)
    provider, cells, events = _installed_read(
        tmp_path,
        "costs-pinned",
        "ifind_pinned_execution_costs",
        cell,
        root,
        record,
    )
    assert provider.provider_id == "ifind_pinned_execution_costs"
    assert provider.legacy_adapter == {"id": "ifind_pinned_execution_costs-legacy"}
    assert cells == {cell}
    assert events and events[0][0] == cell


def test_installed_canonical_and_pinned_non_eight_fresh_receipt_reads(tmp_path):
    from test_index_constituents import Client
    from test_index_daily_bars import _revision as index_daily_fixture
    from test_member_series import DAY as MEMBER_DAY
    from test_member_series import capture
    from test_stock_bars import _revision as stock_bars_fixture

    from joseph_dal_ifind import index_constituents
    from joseph_dal_ifind.member_series import publish_series

    stock_dir = tmp_path / "stock-src"
    stock_dir.mkdir()
    stock_root = stock_bars_fixture(stock_dir)
    stock_pin = admit_receipt_file(stock_root, "receipt.json").record
    stock_cell = CoverageCell("spot-bar", date(2021, 6, 9), "600009.SH")
    _, cells, events = _installed_read(
        tmp_path,
        "stock-canonical",
        "ifind_stock_bars",
        stock_cell,
        stock_root,
        stock_pin,
    )
    legacy_root, legacy_pin = legacy_revision(stock_root, tmp_path / "legacy-stock", "daily_bars")
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "stock-pinned",
        "ifind_pinned_stock_bars",
        stock_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events

    index_dir = tmp_path / "index-daily-src"
    index_dir.mkdir()
    index_root = index_daily_fixture(index_dir)
    index_pin = admit_receipt_file(index_root, "receipt.json").record
    index_cell = CoverageCell("spot-bar", date(2023, 1, 3), "000016.SH")
    _, cells, events = _installed_read(
        tmp_path,
        "index-daily-canonical",
        "ifind_index_daily_bars",
        index_cell,
        index_root,
        index_pin,
    )
    legacy_root, legacy_pin = legacy_revision(
        index_root, tmp_path / "legacy-index-daily", "index_bars"
    )
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "index-daily-pinned",
        "ifind_pinned_index_daily_bars",
        index_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events

    day = date(2023, 12, 11)
    sample = index_constituents.acquire(Client(["600000.SH"]), "000016.SH", day)
    membership_root = tmp_path / "membership"
    membership_pin = index_constituents.publish(sample, membership_root)
    membership_cell = CoverageCell("index-constituents", day, "000016.SH")
    _, cells, events = _installed_read(
        tmp_path,
        "membership-canonical",
        "ifind_index_constituents",
        membership_cell,
        membership_root,
        membership_pin,
    )
    legacy_root, legacy_pin = legacy_revision(
        membership_root,
        tmp_path / "legacy-membership",
        "index_constituents",
    )
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "membership-pinned",
        "ifind_pinned_index_constituents",
        membership_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events

    raw, receipt = capture("1001", 1)
    member_path = tmp_path / "member.json"
    member_path.write_bytes(raw)
    member_path.with_suffix(".meta").write_text(json.dumps(receipt))
    positions_root = tmp_path / "positions"
    positions_pin = publish_series([member_path], {MEMBER_DAY: "IH2603"}, "a" * 64, positions_root)
    positions_cell = CoverageCell(
        "future-member-positions",
        date.fromisoformat(MEMBER_DAY),
        "CFFEX.IH2603",
    )
    _, cells, events = _installed_read(
        tmp_path,
        "positions-canonical",
        "ifind_member_positions",
        positions_cell,
        positions_root,
        positions_pin,
    )
    legacy_root, legacy_pin = legacy_revision(
        positions_root,
        tmp_path / "legacy-positions",
        "futures-member-positions",
    )
    _, legacy_cells, legacy_events = _installed_read(
        tmp_path,
        "positions-pinned",
        "ifind_pinned_member_positions",
        positions_cell,
        legacy_root,
        legacy_pin,
    )
    assert cells == legacy_cells and events and events == legacy_events


def test_shared_pinned_helper_supports_archive_calendar_layout(tmp_path):
    for name in (
        "_coverage",
        "_clock",
        "_calendar",
        "_calendar_coverage",
        "_calendar_events",
        "_published_end",
        "_end",
        "_register",
        "_window_coverage",
        "_window_events",
    ):
        assert callable(getattr(pinned, name))
    files = calendar_files(
        ["2020-01-01", "2020-01-02"], with_coverage=False, with_publication=False
    )
    files["provenance.json"] = encode({"scope": "fixture"})
    record = write_revision(
        tmp_path / "archive-calendar",
        capability="trading_calendar",
        schema_version="huatai-research-calendar-1",
        source="huatai_research_calendar",
        files=files,
        start=date(2020, 1, 1),
        end=date(2020, 1, 2),
    )
    revision = admit_receipt_file(tmp_path / "archive-calendar", "receipt.json", record)
    rows = pinned._calendar(revision)
    assert [row["day"] for row in rows] == ["2020-01-01", "2020-01-02"]
    coverage = pinned._calendar_coverage(revision)
    assert coverage.complete is True
    assert len(coverage.cells) == 2
    assert pinned._end(revision) == date(2020, 1, 3)
    assert pinned._clock("2020-01-01T18:00:00+08:00") == datetime(2020, 1, 1, 10, tzinfo=UTC)
    for bad_clock in ("2020-01-01T18:00:00", None, 123, {"time": "18:00"}):
        with pytest.raises(ValueError, match="missing iFinD observation timezone"):
            pinned._clock(bad_clock)
    cell = CoverageCell("trading_calendar", date(2020, 1, 1), None)
    with pytest.raises(ValueError, match="duplicate, wrong or out-of-window"):
        pinned._coverage(revision, [cell, cell])
    with pytest.raises(ValueError, match="out-of-window"):
        pinned._coverage(revision, [CoverageCell("trading_calendar", date(2020, 1, 3), None)])


def _calendar_fixture(tmp_path, name="calendar", **overrides):
    days = overrides.pop("days", ["2020-01-01", "2020-01-02", "2020-01-03"])
    files = calendar_files(days, **overrides)
    dates = [date.fromisoformat(day) for day in days]
    record = write_revision(
        tmp_path / name,
        capability="trading_calendar",
        schema_version="ifind-research-calendar-1",
        source="ifind-research-calendar",
        files=files,
        start=dates[0],
        end=dates[-1],
    )
    return tmp_path / name, record, dates


def test_research_calendar_positive_coverage_events_and_boundary(tmp_path):
    root, record, dates = _calendar_fixture(tmp_path)
    cell = CoverageCell("trading-calendar", dates[1], None)
    _, result = select_preflight(
        [cell],
        ["ifind_research_calendar"],
        _registrations(),
        work_dir=tmp_path / "work",
        revisions=(root,),
        expected_record=record,
        persist_manifest=False,
    )
    assert result.manifest["legacy_adapter"] == {"id": "ifind_research_calendar-pinned"}
    revision = result.revisions[0].revision
    assert revision.record == record
    assert (
        revision.record.capability_id,
        revision.record.source,
        revision.record.schema_version,
    ) == ("trading_calendar", "ifind-research-calendar", "ifind-research-calendar-1")
    provider = pinned.DAL_PROVIDERS["ifind_research_calendar"]
    coverage = provider.coverage(revision)
    assert coverage.complete is True
    assert coverage.cells == {CoverageCell("trading-calendar", day, None) for day in dates}
    assert provider.closed_week_before_for_revision(revision) == date(2020, 1, 4)
    events = list(
        provider.iter_events_scoped(revision, "trading-calendar", cells=frozenset({cell}))
    )
    assert len(events) == 1
    event_cell, clock, row = events[0]
    assert event_cell == cell
    assert clock == datetime(2020, 1, 1, 10, tzinfo=UTC)
    assert row["observed_at"] == "2026-12-20T00:00:00+00:00"
    assert row["availability_convention"] == ("ifind-database-calendar-known-not-real-time-arrival")


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("short", "incomplete calendar"),
        ("duplicate", "incomplete calendar"),
        ("naive", "missing iFinD observation timezone"),
        ("coverage", "invalid calendar coverage"),
        ("boundary", "invalid publication boundary"),
        ("timestamp", "clocks differ"),
        ("missing-publication", "incomplete calendar coverage/publication"),
        ("missing-coverage", "incomplete calendar coverage/publication"),
    ],
)
def test_research_calendar_fails_closed(tmp_path, problem, message):
    days = ["2020-01-01", "2020-01-02", "2020-01-03"]
    rows = None
    known_at = "2020-01-01T18:00:00+08:00"
    closed_through = None
    if problem == "short":
        rows = calendar_files(days)["calendar.json"]
        rows = [json.loads(rows)[0], json.loads(rows)[2]]
    elif problem == "duplicate":
        rows = [json.loads(calendar_files(days)["calendar.json"])[0]] * 3
    elif problem == "naive":
        known_at = "2020-01-01T18:00:00"
    elif problem == "boundary":
        closed_through = "2020-01-02"
    files = calendar_files(
        days,
        rows=rows,
        known_at=known_at,
        closed_through=closed_through,
    )
    if problem == "coverage":
        coverage = json.loads(files["coverage.json"])
        coverage["days"] = coverage["days"][:-1]
        files["coverage.json"] = encode(coverage)
    if problem == "timestamp":
        data = json.loads(files["calendar.json"])
        data[1]["timestamp"] = "2020-01-01T19:00:00+08:00"
        files["calendar.json"] = encode(data)
    if problem == "missing-publication":
        files.pop("publication.json")
    if problem == "missing-coverage":
        files.pop("coverage.json")
    record = write_revision(
        tmp_path / "calendar",
        capability="trading_calendar",
        schema_version="ifind-research-calendar-1",
        source="ifind-research-calendar",
        files=files,
        start=date(2020, 1, 1),
        end=date(2020, 1, 3),
    )
    revision = admit_receipt_file(tmp_path / "calendar", "receipt.json", record)
    with pytest.raises(ValueError, match=message):
        pinned.DAL_PROVIDERS["ifind_research_calendar"].coverage(revision)


def _catalog_fixture(tmp_path, name, rows_by_day, completeness, *, start, end):
    files = catalog_files(rows_by_day, completeness)
    record = write_revision(
        tmp_path / name,
        capability="contract-catalog",
        schema_version="ifind-research-contract-catalog-1",
        source="ifind-research-contract-catalog",
        files=files,
        start=start,
        end=end,
    )
    return tmp_path / name, record


def test_research_catalog_preserves_fields_clocks_and_consumer_cutoff(tmp_path):
    day1, day2 = "2020-01-02", "2020-01-03"
    late = "2020-01-02T17:00:00+08:00"
    early = "2020-01-02T16:00:00+08:00"
    rows = [
        catalog_row(day1, "CFFEX.IF", "IF2001.CFE", known_at=late),
        catalog_row(
            day1,
            "CFFEX.IF",
            "IF2003.CFE",
            known_at=early,
            field_known_at=dict.fromkeys(
                ("product", "symbol", "listing_date", "maturity_date"), early
            ),
        ),
    ]
    completeness = [
        {"day": day1, "product": "CFFEX.IF", "known_at": late},
        {"day": day2, "product": "CFFEX.IM", "known_at": "2020-01-03T17:00:00+08:00"},
    ]
    root, record = _catalog_fixture(
        tmp_path,
        "catalog",
        {day1: rows, day2: []},
        completeness,
        start=date(2020, 1, 2),
        end=date(2020, 1, 3),
    )
    cell = CoverageCell("future-contract-catalog", date(2020, 1, 2), "CFFEX.IF")
    _, result = select_preflight(
        [cell],
        ["ifind_research_contract_catalog"],
        _registrations(),
        work_dir=tmp_path / "work",
        revisions=(root,),
        expected_record=record,
        persist_manifest=False,
    )
    assert result.manifest["legacy_adapter"] == {"id": "ifind_research_contract_catalog-pinned"}
    revision = result.revisions[0].revision
    provider = pinned.DAL_PROVIDERS["ifind_research_contract_catalog"]
    coverage = provider.coverage(revision)
    assert coverage.complete is True
    assert coverage.cells == {
        CoverageCell("future-contract-catalog", date(2020, 1, 2), "CFFEX.IF"),
        CoverageCell("future-contract-catalog", date(2020, 1, 3), "CFFEX.IM"),
    }
    events = list(
        provider.iter_events_scoped(revision, "future-contract-catalog", cells=frozenset({cell}))
    )
    assert [event[2]["symbol"] for event in events] == ["IF2003.CFE", "IF2001.CFE"]
    first = events[0][2]
    assert first["product"] == "CFFEX.IF"
    assert first["listing_date"] == date(2019, 1, 1)
    assert first["maturity_date"] == date(2020, 12, 18)
    assert first["known_at"] == datetime.fromisoformat(early)
    assert first["field_known_at"]["listing_date"] == datetime.fromisoformat(early)
    assert events[1][2]["known_at"] == datetime.fromisoformat(late)
    cutoff = datetime(2020, 1, 2, 9, tzinfo=UTC)
    admitted_rows, identities = admitted_catalog(result, cell, cutoff)
    assert len(admitted_rows) == 2 and len(identities) == 1
    assert admitted_rows[1]["known_at"] == datetime.fromisoformat(late)
    assert admitted_rows[1]["field_known_at"]["maturity_date"] == datetime.fromisoformat(late)
    with pytest.raises(ValueError, match="invalid catalog completeness evidence"):
        admitted_catalog(result, cell, cutoff - timedelta(seconds=1))
    preserved = list(
        provider.iter_events_scoped(revision, "future-contract-catalog", cells=frozenset({cell}))
    )
    assert preserved[1][2]["known_at"] == datetime.fromisoformat(late)
    empty_cell = CoverageCell("future-contract-catalog", date(2020, 1, 3), "CFFEX.IM")
    _, empty_result = select_preflight(
        [empty_cell],
        ["ifind_research_contract_catalog"],
        _registrations(),
        work_dir=tmp_path / "empty-work",
        revisions=(root,),
        expected_record=record,
        persist_manifest=False,
    )
    empty_revision = empty_result.revisions[0].revision
    assert (
        list(
            provider.iter_events_scoped(
                empty_revision,
                "future-contract-catalog",
                cells=frozenset({empty_cell}),
            )
        )
        == []
    )
    empty_rows, empty_identities = admitted_catalog(
        empty_result, empty_cell, datetime(2020, 1, 3, 9, tzinfo=UTC)
    )
    assert empty_rows == [] and len(empty_identities) == 1
    for callback in (provider.coverage, provider.iter_events_scoped):
        parameters = set(inspect.signature(callback).parameters)
        assert "cutoff" not in parameters and "expected_record" not in parameters


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("missing-day", "missing catalog day"),
        ("duplicate-cell", "duplicate, wrong or out-of-window"),
        ("naive-completeness", "missing iFinD observation timezone"),
        ("out-of-window", "invalid catalog coverage"),
        ("bad-coverage", "invalid catalog coverage"),
        ("missing-publication", "missing catalog publication"),
        ("missing-listing", "incomplete catalog row"),
        ("missing-field-clock", "incomplete catalog field clocks"),
        ("naive-row-clock", "invalid catalog visibility"),
        ("wrong-row-day", "wrong catalog row day"),
        ("duplicate-row", "duplicate catalog row"),
        ("outside-coverage", "catalog row outside coverage"),
    ],
)
def test_research_catalog_fails_closed(tmp_path, problem, message):
    day1, day2 = "2020-01-02", "2020-01-03"
    clock = "2020-01-02T17:00:00+08:00"
    rows = [catalog_row(day1, "CFFEX.IF", "IF2001.CFE", known_at=clock)]
    completeness = [{"day": day1, "product": "CFFEX.IF", "known_at": clock}]
    rows_by_day = {day1: rows}
    start, end = date(2020, 1, 2), date(2020, 1, 2)
    if problem == "missing-day":
        completeness.append({"day": day2, "product": "CFFEX.IF", "known_at": clock})
        rows_by_day[day2] = []
        start, end = date(2020, 1, 2), date(2020, 1, 3)
    elif problem == "duplicate-cell":
        completeness.append(dict(completeness[0]))
    elif problem == "naive-completeness":
        completeness[0]["known_at"] = "2020-01-02T17:00:00"
    elif problem == "out-of-window":
        completeness[0]["day"] = "2020-01-04"
    elif problem == "bad-coverage":
        pass
    elif problem == "missing-listing":
        rows[0].pop("listing_date")
    elif problem == "missing-field-clock":
        rows[0]["field_known_at"].pop("listing_date")
    elif problem == "naive-row-clock":
        rows[0]["known_at"] = "2020-01-02T17:00:00"
    elif problem == "wrong-row-day":
        rows[0]["day"] = day2
    elif problem == "duplicate-row":
        rows.append(dict(rows[0]))
    elif problem == "outside-coverage":
        rows.append(catalog_row(day1, "CFFEX.IC", "IC2001.CFE", known_at=clock))
    files = catalog_files(rows_by_day, completeness)
    if problem == "missing-day":
        files.pop(f"days/{day2}.json")
    if problem == "bad-coverage":
        files["coverage.json"] = encode({"unexpected": True})
    if problem == "missing-publication":
        files.pop("publication.json")
    record = write_revision(
        tmp_path / "catalog",
        capability="contract-catalog",
        schema_version="ifind-research-contract-catalog-1",
        source="ifind-research-contract-catalog",
        files=files,
        start=start,
        end=end,
    )
    revision = admit_receipt_file(tmp_path / "catalog", "receipt.json", record)
    provider = pinned.DAL_PROVIDERS["ifind_research_contract_catalog"]
    cell = CoverageCell("future-contract-catalog", start, "CFFEX.IF")
    if problem in {
        "missing-listing",
        "missing-field-clock",
        "naive-row-clock",
        "wrong-row-day",
        "duplicate-row",
        "outside-coverage",
    }:
        with pytest.raises(ValueError, match=message):
            list(
                provider.iter_events_scoped(
                    revision, "future-contract-catalog", cells=frozenset({cell})
                )
            )
    else:
        with pytest.raises(ValueError, match=message):
            provider.coverage(revision)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("missing-listing", "incomplete catalog row"),
        ("naive-clock", "invalid catalog visibility"),
        ("missing-field-clock", "incomplete catalog field clocks"),
    ],
)
def test_research_catalog_validates_non_requested_rows_before_skip(tmp_path, change, message):
    day = "2020-01-02"
    clock = "2020-01-02T17:00:00+08:00"
    requested_row = catalog_row(day, "CFFEX.IF", "IF2001.CFE", known_at=clock)
    other_row = catalog_row(day, "CFFEX.IM", "IM2001.CFE", known_at=clock)
    if change == "missing-listing":
        other_row.pop("listing_date")
    elif change == "naive-clock":
        other_row["known_at"] = "2020-01-02T17:00:00"
    elif change == "missing-field-clock":
        other_row["field_known_at"].pop("maturity_date")
    root, record = _catalog_fixture(
        tmp_path,
        change,
        {day: [requested_row, other_row]},
        [
            {"day": day, "product": "CFFEX.IF", "known_at": clock},
            {"day": day, "product": "CFFEX.IM", "known_at": clock},
        ],
        start=date(2020, 1, 2),
        end=date(2020, 1, 2),
    )
    revision = admit_receipt_file(root, "receipt.json", record)
    provider = pinned.DAL_PROVIDERS["ifind_research_contract_catalog"]
    requested = CoverageCell("future-contract-catalog", date(2020, 1, 2), "CFFEX.IF")
    with pytest.raises(ValueError, match=message):
        list(
            provider.iter_events_scoped(
                revision,
                "future-contract-catalog",
                cells=frozenset({requested}),
            )
        )


def _study_fixture(tmp_path, name, capability, cells, rows_by_day, start, end, extra=None):
    source = "ifind_study_" + capability.replace("-", "_")
    schema = "1" if capability == "execution-costs" else source + "-1"
    record = write_revision(
        tmp_path / name,
        capability=capability,
        schema_version=schema,
        source=source,
        files=study_files(cells, rows_by_day, extra=extra),
        start=start,
        end=end,
    )
    return tmp_path / name, record, pinned.DAL_PROVIDERS[source], source


@pytest.mark.parametrize(
    ("capability", "cells", "rows_by_day", "canonical", "interval"),
    [
        (
            "index-bars-5m",
            [["2020-01-02", "IF"]],
            {"2020-01-02": [["IF", bar_row("2020-01-02", "IF", "000300.SH")]]},
            "spot-bar-minute",
            5,
        ),
        (
            "contract-bars-5m",
            [["2020-01-02", "IF"]],
            {"2020-01-02": [["IF", bar_row("2020-01-02", "IF", "CFFEX.IF2001")]]},
            "future-bar-minute",
            5,
        ),
        (
            "contract-day",
            [["2020-01-02", "IF"]],
            {"2020-01-02": [["IF", contract_day_row("2020-01-02", "IF", "CFFEX.IF2001")]]},
            "future-bar",
            None,
        ),
        (
            "contract-observation",
            [["2020-01-02", "IC2001.CFE"]],
            {
                "2020-01-02": [
                    [
                        "IC2001.CFE",
                        observation_row("2020-01-02", "IC2001.CFE"),
                    ]
                ]
            },
            "contract-observation",
            None,
        ),
        (
            "execution-costs",
            [["2020-01-02", None]],
            {"2020-01-02": [[None, cost_row("2020-01-02")]]},
            "execution-costs",
            None,
        ),
    ],
)
def test_study_window_positive_coverage_and_decode(
    tmp_path, capability, cells, rows_by_day, canonical, interval
):
    start = date(2020, 1, 2)
    root, record, provider, source = _study_fixture(
        tmp_path, capability, capability, cells, rows_by_day, start, start
    )
    cell = CoverageCell(canonical, start, cells[0][1], interval)
    _, result = select_preflight(
        [cell],
        [source],
        _registrations(),
        work_dir=tmp_path / "work",
        revisions=(root,),
        expected_record=record,
        persist_manifest=False,
    )
    revision = result.revisions[0].revision
    assert revision.record == record
    assert revision.record.capability_id == capability
    assert revision.record.source == source
    coverage = provider.coverage(revision)
    assert coverage.cells == {cell}
    assert result.manifest["legacy_adapter"] == {"id": f"{source}-pinned"}
    events = list(provider.iter_events_scoped(revision, canonical, cells=frozenset({cell})))
    assert len(events) == 1
    event_cell, clock, row = events[0]
    assert event_cell == cell
    if capability == "contract-observation":
        assert clock == datetime(2020, 1, 2, 9, tzinfo=UTC)
        assert row["close"]["value"] == 10.0
        assert row["close"]["known_at"] == datetime(2020, 1, 2, 9, tzinfo=UTC)
    elif capability == "execution-costs":
        assert clock == datetime(2020, 1, 2, 0, tzinfo=UTC)
        assert row["symbol"] == "CFFEX.IF2001"
        assert row["known_at"] == "2020-01-02T08:00:00+08:00"
    elif capability == "contract-day":
        assert clock == datetime(2020, 1, 2, 9, tzinfo=UTC)
        assert row["timestamp"] == "2020-01-02T09:00:00+00:00"
        assert row["known_at"] == "2020-01-02T17:00:00+08:00"
        assert row["availability"]["settle"] == "2020-01-02T17:00:00+08:00"
    else:
        assert clock == datetime(2020, 1, 2, 1, 35, tzinfo=UTC)
        assert row["timestamp"] == "2020-01-02T01:35:00+00:00"
        assert row["known_at"] == "2020-01-02T09:35:00+08:00"
        assert row["close"] == 10.5


def _study_bars_fixture(tmp_path, name="bars", *, cells=None, rows_by_day=None):
    day = "2020-01-02"
    cells = [["2020-01-02", "IF"]] if cells is None else cells
    rows_by_day = (
        {day: [["IF", bar_row(day, "IF", "CFFEX.IF2001")]]} if rows_by_day is None else rows_by_day
    )
    return _study_fixture(
        tmp_path,
        name,
        "contract-bars-5m",
        cells,
        rows_by_day,
        date(2020, 1, 2),
        date(2020, 1, 2),
    )


def test_mixed_study_window_layout_and_wrong_provider_fail_closed(tmp_path):
    day = "2020-01-02"
    root, record, provider, _ = _study_bars_fixture(
        tmp_path,
        "mixed",
        rows_by_day={day: [["IF", observation_row(day, "IF")]]},
    )
    revision = admit_receipt_file(root, "receipt.json", record)
    cell = CoverageCell("future-bar-minute", date(2020, 1, 2), "IF", 5)
    with pytest.raises(ValueError, match="wrong study-window row"):
        list(provider.iter_events_scoped(revision, "future-bar-minute", cells={cell}))
    index_provider = pinned.DAL_PROVIDERS["ifind_study_index_bars_5m"]
    with pytest.raises(ValueError, match="incompatible|wrong capability"):
        index_provider.coverage(revision)
    with pytest.raises(
        (ValueError, RevisionVerificationError),
        match="identity|incompatible|wrong capability",
    ):
        select_preflight(
            [CoverageCell("spot-bar-minute", date(2020, 1, 2), "IF", 5)],
            ["ifind_study_index_bars_5m"],
            _registrations(),
            work_dir=tmp_path / "work",
            revisions=(root,),
            expected_record=record,
            persist_manifest=False,
        )


@pytest.mark.parametrize(
    ("problem", "message", "stage"),
    [
        ("duplicate-cell", "duplicate, wrong or out-of-window", "coverage"),
        ("out-of-window", "out-of-window", "coverage"),
        ("missing-day", "day files differ", "coverage"),
        ("extra-day", "day files differ", "coverage"),
        ("wrong-day", "wrong study-window row day", "decode"),
        ("malformed", "invalid study-window row layout", "decode"),
        ("duplicate-row", "duplicate study-window row", "decode"),
        ("outside-coverage", "row outside study-window coverage", "decode"),
        ("subject-mismatch", "wrong study-window row subject", "decode"),
        ("naive-clock", "missing iFinD observation timezone", "decode"),
    ],
)
def test_study_window_coverage_and_decode_fail_closed(tmp_path, problem, message, stage):
    day = "2020-01-02"
    cells = [[day, "IF"]]
    rows_by_day = {day: [["IF", bar_row(day, "IF", "CFFEX.IF2001")]]}
    if problem == "duplicate-cell":
        cells = [[day, "IF"], [day, "IF"]]
    elif problem == "out-of-window" or problem == "missing-day":
        cells = [[day, "IF"], ["2020-01-03", "IF"]]
    elif problem == "extra-day":
        rows_by_day = {
            day: [["IF", bar_row(day, "IF", "CFFEX.IF2001")]],
            "2020-01-03": [["IF", bar_row("2020-01-03", "IF", "CFFEX.IF2001")]],
        }
    elif problem == "wrong-day":
        rows_by_day[day][0][1] = bar_row("2020-01-03", "IF", "CFFEX.IF2001")
    elif problem == "malformed":
        rows_by_day[day] = [{"subject": "IF"}]
    elif problem == "duplicate-row":
        rows_by_day[day].append(["IF", bar_row(day, "IF", "CFFEX.IF2001")])
    elif problem == "outside-coverage":
        rows_by_day[day].append(["IH", bar_row(day, "IH", "CFFEX.IH2001")])
    elif problem == "subject-mismatch":
        rows_by_day[day][0][1]["subject"] = "IH"
    elif problem == "naive-clock":
        stamp = "2020-01-02T09:35:00"
        rows_by_day[day][0][1]["known_at"] = stamp
        rows_by_day[day][0][1]["timestamp"] = stamp
    root, record, provider, _ = _study_fixture(
        tmp_path,
        problem,
        "contract-bars-5m",
        cells,
        rows_by_day,
        date(2020, 1, 2),
        date(2020, 1, 2) if problem != "missing-day" else date(2020, 1, 3),
    )
    if problem == "extra-day":
        pass
    revision = admit_receipt_file(root, "receipt.json", record)
    cell = CoverageCell("future-bar-minute", date(2020, 1, 2), "IF", 5)
    if stage == "coverage":
        with pytest.raises(ValueError, match=message):
            provider.coverage(revision)
    else:
        with pytest.raises(ValueError, match=message):
            list(
                provider.iter_events_scoped(revision, "future-bar-minute", cells=frozenset({cell}))
            )


def test_study_window_uncovered_request_fails_closed(tmp_path):
    root, record, provider, source = _study_bars_fixture(tmp_path)
    cell = CoverageCell("future-bar-minute", date(2020, 1, 2), "IF", 5)
    other = CoverageCell("future-bar-minute", date(2020, 1, 2), "IH", 5)
    _, result = select_preflight(
        [cell],
        [source],
        _registrations(),
        work_dir=tmp_path / "work",
        revisions=(root,),
        expected_record=record,
        persist_manifest=False,
    )
    revision = result.revisions[0].revision
    with pytest.raises(ValueError, match="uncovered study-window cells"):
        list(provider.iter_events_scoped(revision, "future-bar-minute", cells={other}))
    with pytest.raises(GapError, match="uncovered cells"):
        select_preflight(
            [other],
            [source],
            _registrations(),
            work_dir=tmp_path / "gap",
            revisions=(root,),
            expected_record=record,
            persist_manifest=False,
        )


def test_study_window_missing_covered_cell_day_fails_closed(tmp_path):
    day = "2020-01-02"
    cells = [[day, "IF"], [day, "IH"]]
    rows_by_day = {day: [["IF", bar_row(day, "IF", "CFFEX.IF2001")]]}
    root, record, provider, source = _study_fixture(
        tmp_path,
        "missing-covered",
        "contract-bars-5m",
        cells,
        rows_by_day,
        date(2020, 1, 2),
        date(2020, 1, 2),
    )
    ih_cell = CoverageCell("future-bar-minute", date(2020, 1, 2), "IH", 5)
    _, result = select_preflight(
        [ih_cell],
        [source],
        _registrations(),
        work_dir=tmp_path / "work",
        revisions=(root,),
        expected_record=record,
        persist_manifest=False,
    )
    revision = result.revisions[0].revision
    for requested in (
        ih_cell,
        CoverageCell("future-bar-minute", date(2020, 1, 2), "IF", 5),
    ):
        with pytest.raises(
            ValueError,
            match="missing study-window rows.*2020-01-02.*IH",
        ):
            list(
                provider.iter_events_scoped(
                    revision,
                    "future-bar-minute",
                    cells=frozenset({requested}),
                )
            )


@pytest.mark.parametrize(
    ("late_problem", "message"),
    [
        ("duplicate-row", "duplicate study-window row"),
        ("malformed-day", "invalid study-window row layout"),
        (
            "missing-covered-cell",
            "missing study-window rows.*2020-01-03.*IH",
        ),
    ],
)
def test_study_window_late_failure_yields_no_events(tmp_path, late_problem, message):
    day1, day2 = "2020-01-02", "2020-01-03"
    cells = [[day1, "IF"], [day2, "IF"]]
    rows = {
        day1: [["IF", bar_row(day1, "IF", "CFFEX.IF2001")]],
        day2: [["IF", bar_row(day2, "IF", "CFFEX.IF2001")]],
    }
    if late_problem == "duplicate-row":
        rows[day2].append(["IF", bar_row(day2, "IF", "CFFEX.IF2001")])
    elif late_problem == "malformed-day":
        rows[day2] = [{"subject": "IF"}]
    else:
        cells.append([day2, "IH"])
    root, record, provider, source = _study_fixture(
        tmp_path,
        late_problem,
        "contract-bars-5m",
        cells,
        rows,
        date(2020, 1, 2),
        date(2020, 1, 3),
    )
    cell1 = CoverageCell("future-bar-minute", date(2020, 1, 2), "IF", 5)
    cell2 = CoverageCell("future-bar-minute", date(2020, 1, 3), "IF", 5)
    _, result = select_preflight(
        [cell1, cell2],
        [source],
        _registrations(),
        work_dir=tmp_path / "work",
        revisions=(root,),
        expected_record=record,
        persist_manifest=False,
    )
    revision = result.revisions[0].revision
    collected = []
    with pytest.raises(ValueError, match=message):
        events = provider.iter_events_scoped(
            revision,
            "future-bar-minute",
            cells=frozenset({cell1, cell2}),
        )
        for event in events:
            collected.append(event)  # noqa: PERF402 - keep events yielded before a failure
    assert collected == []


@pytest.mark.parametrize(
    ("kind", "legacy_capability", "provider_id", "canonical", "symbol"),
    [
        (
            "contract",
            "contract-bars-5m",
            "ifind_pinned_contract_bars",
            "future-bar-minute",
            "IF",
        ),
        (
            "index",
            "index-bars-5m",
            "ifind_pinned_index_bars",
            "spot-bar-minute",
            "IF",
        ),
    ],
)
def test_legacy_implied_interval_five_through_dal_admission(
    tmp_path, kind, legacy_capability, provider_id, canonical, symbol
):
    if kind == "contract":
        pins = publish_sample(historical_bars(), tmp_path / "sample")
        canonical_root = tmp_path / "sample" / "bars"
        source_pin = pins.bars
    else:
        source_pin = publish_index_bars(historical_index_bars(), tmp_path / "index")
        canonical_root = tmp_path / "index"
    legacy_root, legacy_pin = legacy_revision(
        canonical_root, tmp_path / f"legacy-{kind}", legacy_capability
    )
    day = source_pin.window.start
    cell = CoverageCell(canonical, day, symbol, 5)
    _, result = select_preflight(
        [cell],
        [provider_id],
        _registrations(),
        work_dir=tmp_path / "work",
        revisions=(legacy_root,),
        expected_record=legacy_pin,
        persist_manifest=False,
    )
    revision = result.revisions[0].revision
    assert revision.record == legacy_pin
    assert revision.record.capability_id == legacy_capability
    provider = pinned.DAL_PROVIDERS[provider_id]
    assert provider.coverage(revision).cells == {cell}
    events = list(provider.iter_events_scoped(revision, canonical, cells={cell}))
    assert events and events[0][0] == cell
    for bad_interval in (3, 15):
        bad_cell = CoverageCell(canonical, day, symbol, bad_interval)
        with pytest.raises((GapError, ValueError)) as exc:
            select_preflight(
                [bad_cell],
                [provider_id],
                _registrations(),
                work_dir=tmp_path / f"bad-{bad_interval}",
                revisions=(legacy_root,),
                expected_record=legacy_pin,
                persist_manifest=False,
            )
        import joseph_dal.preflight as dal_preflight

        legacy_interval_error = getattr(dal_preflight, "LegacyIntervalError", None)
        if legacy_interval_error is not None:
            assert isinstance(exc.value, legacy_interval_error)
            assert legacy_capability in str(exc.value)
            assert "interval 5" in str(exc.value)
            assert str(bad_interval) in str(exc.value)
        else:
            assert isinstance(exc.value, GapError)
            assert "uncovered cells" in str(exc.value)
            assert f"interval={bad_interval}" in str(exc.value)
    with pytest.raises(ValueError, match="minute interval must be a positive integer, got None"):
        CoverageCell(canonical, day, symbol)
    retired = CoverageCell(legacy_capability, day, symbol)
    with pytest.raises(ValueError, match=f"retired capability.*{canonical}"):
        select_preflight(
            [retired],
            [provider_id],
            _registrations(),
            work_dir=tmp_path / "retired",
            revisions=(legacy_root,),
            expected_record=legacy_pin,
            persist_manifest=False,
        )


def test_independent_expected_record_acceptance_and_rejections_before_decode(tmp_path):
    root, record, _provider, source = _study_bars_fixture(tmp_path)
    day = date(2020, 1, 2)
    cell = CoverageCell("future-bar-minute", day, "IF", 5)
    registrations = _registrations()
    _, result = select_preflight(
        [cell],
        [source],
        registrations,
        work_dir=tmp_path / "work",
        revisions=(root,),
        expected_record=record,
        persist_manifest=False,
    )
    assert result.revisions[0].revision.record == record
    assert list(
        registrations[source].provider.iter_events_scoped(
            result.revisions[0].revision,
            "future-bar-minute",
            cells=frozenset({cell}),
        )
    )
    with pytest.raises(ValueError, match="expected record"):
        select_preflight(
            [cell],
            [source],
            registrations,
            work_dir=tmp_path / "missing",
            revisions=(root,),
            persist_manifest=False,
        )
    with pytest.raises(TypeError, match="expected record"):
        select_preflight(
            [cell],
            [source],
            registrations,
            work_dir=tmp_path / "malformed",
            revisions=(root,),
            expected_record={"source": "ifind"},
            persist_manifest=False,
        )
    wrong_source = record.model_copy(update={"source": "foreign"})
    with pytest.raises(RevisionVerificationError, match="pin mismatch: source"):
        select_preflight(
            [cell],
            [source],
            _registrations(),
            work_dir=tmp_path / "wrong-source",
            revisions=(root,),
            expected_record=wrong_source,
            persist_manifest=False,
        )
    wrong_capability = record.model_copy(update={"capability_id": "future-bar"})
    with pytest.raises(RevisionVerificationError, match="pin mismatch: capability_id"):
        select_preflight(
            [cell],
            [source],
            _registrations(),
            work_dir=tmp_path / "wrong-capability",
            revisions=(root,),
            expected_record=wrong_capability,
            persist_manifest=False,
        )
    for field in ("revision_id", "content_digest"):
        wrong_digest = record.model_copy(update={field: "0" * 64})
        with pytest.raises(RevisionVerificationError, match=f"pin mismatch: {field}"):
            select_preflight(
                [cell],
                [source],
                _registrations(),
                work_dir=tmp_path / f"wrong-{field}",
                revisions=(root,),
                expected_record=wrong_digest,
                persist_manifest=False,
            )
    other_root, _, _, _ = _study_bars_fixture(tmp_path, "other", rows_by_day={"2020-01-02": []})
    with pytest.raises(RevisionVerificationError, match="pin mismatch"):
        select_preflight(
            [cell],
            [source],
            _registrations(),
            work_dir=tmp_path / "wrong-directory",
            revisions=(other_root,),
            expected_record=record,
            persist_manifest=False,
        )
    with pytest.raises(RevisionVerificationError, match="receipt"):
        select_preflight(
            [cell],
            [source],
            _registrations(),
            work_dir=tmp_path / "missing-directory",
            revisions=(tmp_path / "absent",),
            expected_record=record,
            persist_manifest=False,
        )
    # Wrong expected records fail at admission before the malformed day payload could decode.
    malformed_root, malformed_record, _, _ = _study_bars_fixture(
        tmp_path,
        "malformed-expected",
        rows_by_day={"2020-01-02": [["IF", {"malformed": True}]]},
    )
    with pytest.raises(RevisionVerificationError, match="pin mismatch: source"):
        select_preflight(
            [cell],
            [source],
            _registrations(),
            work_dir=tmp_path / "before-decode",
            revisions=(malformed_root,),
            expected_record=malformed_record.model_copy(update={"source": "foreign"}),
            persist_manifest=False,
        )
    _, malformed_result = select_preflight(
        [cell],
        [source],
        _registrations(),
        work_dir=tmp_path / "malformed-decode",
        revisions=(malformed_root,),
        expected_record=malformed_record,
        persist_manifest=False,
    )
    with pytest.raises(ValueError, match="wrong study-window row layout"):
        list(
            registrations[source].provider.iter_events_scoped(
                malformed_result.revisions[0].revision,
                "future-bar-minute",
                cells=frozenset({cell}),
            )
        )


@pytest.mark.skipif(
    not _DAL_601,
    reason="requires DAL #601 generic expected-record path admission",
)
def test_dal_601_expected_record_path_independence(tmp_path):
    from joseph_dal import AdmissionError, AdmissionRequest, admit_capabilities

    root, record, dates = _calendar_fixture(tmp_path, "calendar-601")
    provider_id = "ifind_research_calendar"
    cell = CoverageCell("trading-calendar", dates[1], None)
    expected = tmp_path / "expected.json"
    expected.write_text(record.to_json())

    def request_for(expected_path):
        return AdmissionRequest(
            demands={"trading-calendar": {cell}},
            sources={"trading-calendar": [provider_id]},
            providers=_registrations(),
            work_dir=tmp_path / "work",
            base_dir=tmp_path,
            revisions={"trading-calendar": [root]},
            expected_records={"trading-calendar": expected_path},
        )

    result = admit_capabilities(request_for("expected.json"))
    admitted = result.capability("trading-calendar")
    assert admitted.expected_record == record
    stream = result.stream("trading-calendar")
    try:
        event = stream.next()
        assert event["day"] == dates[1].isoformat()
    finally:
        stream.close()

    cases = [
        (
            "inside",
            lambda: (
                (root / "expected-inside.json").write_text(record.to_json()),
                (root / "expected-inside.json").relative_to(tmp_path),
            )[1],
            "outside its revision",
        ),
        (
            "symlink",
            lambda: (
                (tmp_path / "expected-symlink.json").symlink_to(root / "receipt.json"),
                "expected-symlink.json",
            )[1],
            "outside its revision|independent of the receipt",
        ),
        (
            "hardlink",
            lambda: (
                os.link(root / "receipt.json", tmp_path / "expected-hardlink.json"),
                "expected-hardlink.json",
            )[1],
            "independent of the receipt",
        ),
        (
            "missing",
            "expected-missing.json",
            "missing or unreadable expected record",
        ),
        (
            "malformed",
            lambda: (
                (tmp_path / "expected-malformed.json").write_text("{not json"),
                "expected-malformed.json",
            )[1],
            "malformed expected record",
        ),
        (
            "wrong_source",
            lambda: (
                (tmp_path / "expected-source.json").write_text(
                    record.model_copy(update={"source": "other"}).to_json()
                ),
                "expected-source.json",
            )[1],
            "source mismatch",
        ),
        (
            "wrong_capability",
            lambda: (
                (tmp_path / "expected-capability.json").write_text(
                    record.model_copy(
                        update={"capability_id": "future-contract-authority"}
                    ).to_json()
                ),
                "expected-capability.json",
            )[1],
            "capability mismatch",
        ),
        (
            "wrong_digest",
            lambda: (
                (tmp_path / "expected-digest.json").write_text(
                    record.model_copy(update={"content_digest": "0" * 64}).to_json()
                ),
                "expected-digest.json",
            )[1],
            "content_digest|revision pin mismatch",
        ),
    ]
    for kind, prepare, message in cases:
        expected_path = prepare() if callable(prepare) else prepare
        with pytest.raises(AdmissionError, match=message) as caught:
            admit_capabilities(request_for(expected_path))
        assert "trading-calendar" in str(caught.value), kind


@pytest.mark.skipif(
    not _DAL_601,
    reason="requires DAL #601 generic expected-record path admission",
)
@pytest.mark.parametrize(
    ("kind", "legacy_capability", "provider_id", "target", "symbol"),
    [
        (
            "contract",
            "contract-bars-5m",
            "ifind_pinned_contract_bars",
            "future-bar-minute",
            "IF",
        ),
        (
            "index",
            "index-bars-5m",
            "ifind_pinned_index_bars",
            "spot-bar-minute",
            "IF",
        ),
    ],
)
def test_dal_601_legacy_interval_admission(
    tmp_path, kind, legacy_capability, provider_id, target, symbol
):
    from joseph_dal import AdmissionError, AdmissionRequest, AuthorityContext, admit_capabilities
    from joseph_dal.verify import admit_receipt_file as admit_pin

    from joseph_dal_ifind.authority import publish_contract_authority

    if kind == "contract":
        pins = publish_sample(historical_bars(), tmp_path / "sample")
        canonical_root = tmp_path / "sample" / "bars"
        source_pin = pins.bars
    else:
        source_pin = publish_index_bars(historical_index_bars(), tmp_path / "index")
        canonical_root = tmp_path / "index"
    legacy_root, legacy_pin = legacy_revision(
        canonical_root, tmp_path / f"legacy-{kind}", legacy_capability
    )
    day = source_pin.window.start
    expected = tmp_path / "expected.json"
    expected.write_text(legacy_pin.to_json())
    authority_root = tmp_path / f"authority-{kind}"
    authority_record = publish_contract_authority([legacy_pin], [day], authority_root)
    authority = AuthorityContext(
        admit_pin(authority_root, "receipt.json", authority_record),
        pinned=True,
    )

    def request(cell, requested_capability=target):
        return AdmissionRequest(
            demands={requested_capability: {cell}},
            sources={target: [provider_id]},
            providers=_registrations(),
            work_dir=tmp_path / f"work-{requested_capability}-{cell.interval}",
            base_dir=tmp_path,
            revisions={target: [legacy_root]},
            expected_records={target: expected},
            authority=authority,
        )

    cell = CoverageCell(target, day, symbol, 5)
    result = admit_capabilities(request(cell))
    assert result.capability(target).scope == frozenset({cell})
    assert (
        result.provenance[target]["revisions"][0]["receipt"]["capability_id"] == legacy_capability
    )
    stream = result.stream(target)
    try:
        event = stream.next()
        assert isinstance(event, dict)
        assert event["timestamp"]
    finally:
        stream.close()
    for bad in (3, 1):
        bad_cell = CoverageCell(target, day, symbol, bad)
        with pytest.raises(
            AdmissionError,
            match=f"legacy capability '{legacy_capability}'.*interval 5.*{bad}",
        ):
            admit_capabilities(request(bad_cell))
    alias_cell = CoverageCell(legacy_capability, day, symbol)
    with pytest.raises(
        ValueError,
        match=f"legacy capability '{legacy_capability}'.*missing interval",
    ):
        admit_capabilities(request(alias_cell, requested_capability=legacy_capability))
    alias_with_five = CoverageCell(legacy_capability, day, symbol, 5)
    alias_result = admit_capabilities(
        request(alias_with_five, requested_capability=legacy_capability)
    )
    assert alias_result.capability(target).scope == frozenset({cell})


def test_retained_revisions_read_with_unchanged_hashes(tmp_path):
    retained = os.environ.get("IFIND_RETAINED_ROOT")
    if not retained:
        pytest.skip("set IFIND_RETAINED_ROOT to a retained revision directory")
    root = Path(retained)
    registrations = _registrations()
    folders = {
        "trading_calendar": "ifind_research_calendar",
        "contract-catalog": "ifind_research_contract_catalog",
        "index-bars-5m": "ifind_study_index_bars_5m",
        "contract-bars-5m": "ifind_study_contract_bars_5m",
        "contract-day": "ifind_study_contract_day",
        "contract-observation": "ifind_study_contract_observation",
        "execution-costs": "ifind_study_execution_costs",
        "contract-authority": "ifind_pinned_contract_authority",
    }

    def file_hashes(directory, record):
        result = {
            "receipt.json": hashlib.sha256((directory / "receipt.json").read_bytes()).hexdigest()
        }
        for entry in record.files:
            with (directory / entry.path).open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            assert digest == entry.digest
            result[entry.path] = digest
        return result

    before = {}
    after = {}
    for folder, provider_id in folders.items():
        directory = root / folder
        record = RevisionRecord.model_validate_json((directory / "receipt.json").read_bytes())
        before[folder] = file_hashes(directory, record)
        if folder == "trading_calendar":
            cell = CoverageCell("trading-calendar", record.window.start, None)
        elif folder == "contract-catalog":
            coverage = json.loads((directory / "coverage.json").read_bytes())
            item = coverage["completeness"][0]
            cell = CoverageCell(
                "future-contract-catalog", date.fromisoformat(item["day"]), item["product"]
            )
        elif folder in {
            "index-bars-5m",
            "contract-bars-5m",
            "contract-day",
            "contract-observation",
            "execution-costs",
        }:
            raw_cell = json.loads((directory / "cells.json").read_bytes())[-1]
            capabilities = {
                "index-bars-5m": ("spot-bar-minute", 5),
                "contract-bars-5m": ("future-bar-minute", 5),
                "contract-day": ("future-bar", None),
                "contract-observation": ("contract-observation", None),
                "execution-costs": ("execution-costs", None),
            }
            canonical, interval = capabilities[folder]
            cell = CoverageCell(
                canonical,
                date.fromisoformat(raw_cell[0]),
                raw_cell[1],
                interval,
            )
        else:
            cell = CoverageCell("future-contract-authority", record.window.start, None)
        _, result = select_preflight(
            [cell],
            [provider_id],
            registrations,
            work_dir=tmp_path / folder,
            revisions=(directory,),
            expected_record=record,
            persist_manifest=False,
        )
        revision = result.revisions[0].revision
        assert revision.record == record
        if folder == "contract-authority":
            assert (
                list(registrations[provider_id].provider.iter_events(revision, cell.capability_id))
                == []
            )
        else:
            events = list(
                registrations[provider_id].provider.iter_events_scoped(
                    revision, cell.capability_id, cells=frozenset({cell})
                )
            )
            assert events
        after[folder] = file_hashes(directory, record)
    assert after == before
