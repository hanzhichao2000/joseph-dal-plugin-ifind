"""Installed, offline pinned-reader behavior for historical iFinD revisions."""

import hashlib
import inspect
import json
import os
import socket
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import entry_points
from pathlib import Path
from types import SimpleNamespace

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
from test_stream_providers import historical_bars, historical_index_bars

from joseph_dal_ifind import pinned
from joseph_dal_ifind.revision import publish_index_bars, publish_sample

PROVIDER_NAMES = {
    "ifind_execution_costs",
    "ifind_contract_authority",
    "ifind_calendar",
    "ifind_contract_bars",
    "ifind_index_bars",
    "ifind_contract_day",
    "ifind_contract_catalog",
    "ifind_contract_observation",
    "ifind_research_calendar",
    "ifind_research_contract_catalog",
    "ifind_study_index_bars_5m",
    "ifind_study_contract_bars_5m",
    "ifind_study_contract_day",
    "ifind_study_contract_observation",
    "ifind_study_execution_costs",
}

IDENTITIES = {
    "ifind_execution_costs": (
        "ifind-execution-costs-window",
        "1",
        "execution-costs",
        "execution-costs",
    ),
    "ifind_contract_authority": (
        "ifind-contract-authority",
        "ifind-contract-authority-1",
        "future-contract-authority",
        "contract-authority",
    ),
    "ifind_calendar": (
        "ifind-calendar",
        "ifind-calendar-1",
        "trading-calendar",
        "trading_calendar",
    ),
    "ifind_contract_bars": (
        "ifind",
        "ifind-contract-bars-5m-1",
        "future-bar-minute",
        "contract-bars-5m",
    ),
    "ifind_index_bars": (
        "ifind",
        "ifind-index-bars-5m-1",
        "spot-bar-minute",
        "index-bars-5m",
    ),
    "ifind_contract_day": (
        "ifind",
        "ifind-contract-day-offline-1",
        "future-bar",
        "contract-day",
    ),
    "ifind_contract_catalog": (
        "ifind-contract-catalog-window",
        "ifind-contract-catalog-1",
        "future-contract-catalog",
        "contract-catalog",
    ),
    "ifind_contract_observation": (
        "ifind-contract-observation-window",
        "ifind-contract-observation-1",
        "contract-observation",
        "contract-observation",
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

    installed = installed_registrations(SimpleNamespace(list=False, provider=None, module=None))
    for name in PROVIDER_NAMES:
        assert installed[name].provider is pinned.DAL_PROVIDERS[name]
        provider = pinned.DAL_PROVIDERS[name]
        assert provider.requires_expected_record is True
        assert provider.legacy_adapter == {"id": provider.legacy_adapter["id"]}
        assert not hasattr(provider, "auth")
        assert not hasattr(provider, "offline_declarations")
        with pytest.raises(ValueError, match="read.only"):
            list(provider().acquire(frozenset(), target_dir=Path("unused")))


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
    # Even though DAL rejects retired IDs in new declarations, the legacy adapters
    # are discovered under their canonical declarations while keeping original receipts.
    registrations = _registrations()
    assert all(registrations[name].provider.legacy_adapter is not None for name in PROVIDER_NAMES)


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
    with pytest.raises(ValueError, match="missing iFinD observation timezone"):
        pinned._clock("2020-01-01T18:00:00")
    cell = CoverageCell("trading_calendar", date(2020, 1, 1), None)
    with pytest.raises(ValueError, match="duplicate"):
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
        ("duplicate-cell", "duplicate"),
        ("naive-completeness", "missing iFinD observation timezone"),
        ("out-of-window", "invalid catalog coverage"),
        ("bad-coverage", "invalid catalog coverage"),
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
    with pytest.raises((ValueError, RevisionVerificationError)):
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
        ("duplicate-cell", "duplicate", "coverage"),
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


@pytest.mark.parametrize(
    ("kind", "legacy_capability", "provider_id", "canonical", "symbol"),
    [
        ("contract", "contract-bars-5m", "ifind_contract_bars", "future-bar-minute", "IF"),
        ("index", "index-bars-5m", "ifind_index_bars", "spot-bar-minute", "IF"),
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
        assert "uncovered cells" in str(exc.value) or "interval" in str(exc.value)
    with pytest.raises(ValueError, match="minute interval"):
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
    with pytest.raises(RevisionVerificationError):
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
    with pytest.raises(ValueError):
        list(
            registrations[source].provider.iter_events_scoped(
                malformed_result.revisions[0].revision,
                "future-bar-minute",
                cells=frozenset({cell}),
            )
        )


def test_expected_record_path_independence_requires_dal_601(tmp_path):
    # Current DAL main (418482ab) accepts an expected RevisionRecord object only.
    # DAL #601 owns path-based independent expected-record admission, including
    # inside-revision, symlink and hardlink rejection before decode.
    pytest.skip("generic DAL #601 expected-record path admission is not available")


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
        "contract-authority": "ifind_contract_authority",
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
            raw_cell = json.loads((directory / "cells.json").read_bytes())[0]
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
