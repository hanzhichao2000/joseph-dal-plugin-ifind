"""Offline and retained-evidence behavior for commodity archive providers."""

import hashlib
import inspect
import json
import os
import socket
from collections import defaultdict
from datetime import UTC, date, datetime
from importlib.metadata import entry_points
from pathlib import Path
from types import SimpleNamespace

import joseph_dal
import pytest
from commodity_archive_fixtures import (
    PRODUCT,
    catalog_row,
    contract_row,
    cost_archive_files,
    cost_row,
    daily_archive_files,
    record_from_root,
    research_bar,
    snapshot_hashes,
    stamp,
    write_archive,
    write_calendar_archive,
    write_cost_archive,
    write_research_day,
)
from joseph_dal import PROVIDER_ENTRY_POINT_GROUP, discover_batch_providers, select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.exceptions import RevisionVerificationError
from joseph_dal.preflight import GapError
from joseph_dal.streaming import ScopedRevision, open_stream
from joseph_dal.verify import admit_receipt_file
from pinned_fixtures import encode, write_revision

from joseph_dal_ifind import commodity_archive

PROVIDER_NAMES = {
    "ifind_archive_day",
    "ifind_archive_catalog",
    "ifind_archive_calendar",
    "ifind_archive_zero_cost_model",
}

IDENTITIES = {
    "ifind_archive_day": (
        "huatai_native",
        "huatai-native-contract-day-1",
        "future-bar",
        "contract-day",
    ),
    "ifind_archive_catalog": (
        "huatai_native",
        "huatai-native-contract-catalog-1",
        "future-contract-catalog",
        "contract-catalog",
    ),
    "ifind_archive_calendar": (
        "huatai_research_calendar",
        "huatai-research-calendar-1",
        "trading-calendar",
        "trading_calendar",
    ),
    "ifind_archive_zero_cost_model": (
        "huatai_zero_cost_model",
        "1",
        "execution-costs",
        "execution-costs",
    ),
}

DAY = date(2022, 3, 4)
NEXT = date(2022, 3, 7)
WARM = date(2022, 3, 3)
LINEAGE_PLACEHOLDER = [
    {
        "capability": "research-futures-day",
        "schema_version": "research-futures-day-1",
        "revision_id": "a" * 64,
        "content_digest": "a" * 64,
        "receipt_sha256": "a" * 64,
    }
]
_DAL_601 = hasattr(joseph_dal, "admit_capabilities")


def registrations():
    return discover_batch_providers(
        [commodity_archive], trusted_local_providers=commodity_archive.DAL_PROVIDERS
    )


def select_archive(
    tmp_path,
    *,
    capability,
    provider_id,
    root,
    record,
    cells,
    name="work",
    expected_record="record",
):
    expected = record if expected_record == "record" else expected_record
    return select_preflight(
        cells,
        [provider_id],
        registrations(),
        work_dir=tmp_path / name,
        revisions=(root,),
        expected_record=expected,
        persist_manifest=False,
    )


def admit(root, record):
    return admit_receipt_file(root, "receipt.json", record)


def turnover_fixture(tmp_path, monkeypatch, *, archive_rows=None, source_bars=None):
    days = [WARM, DAY, NEXT]
    bars = source_bars or {day: [research_bar(day)] for day in days}
    source_root, _source_record, entry = write_research_day(
        tmp_path, "research-day", days=days, bars_by_day=bars
    )
    rows = archive_rows or {day: [contract_row(day)] for day in days}
    files = daily_archive_files(rows, lineage=[entry])
    archive_root, record = write_archive(
        tmp_path,
        "archive-day",
        files,
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=WARM,
        end=NEXT,
    )
    monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    return archive_root, record, source_root, files


def test_discovery_surfaces_same_provider_objects_without_credentials(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("discovery must not use network or credentials")

    import joseph_api

    import joseph_dal_ifind.client  # noqa: F401 - preload stdlib HTTP/SSL imports

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(joseph_api, "resolve_auth", forbidden)

    found = registrations()
    assert set(commodity_archive.DAL_PROVIDERS) == PROVIDER_NAMES
    assert set(found) == PROVIDER_NAMES
    assert all(
        found[name].provider is commodity_archive.DAL_PROVIDERS[name] for name in PROVIDER_NAMES
    )
    assert all(found[name].transports == ("file",) for name in PROVIDER_NAMES)
    entries = {}
    for entry in entry_points(group=PROVIDER_ENTRY_POINT_GROUP):
        if entry.name in PROVIDER_NAMES:
            entries.setdefault(entry.name, []).append(entry)
    for name in sorted(PROVIDER_NAMES):
        (entry,) = entries[name]
        assert entry.value == f"joseph_dal_ifind.commodity_archive:{name}"
        assert entry.load() is commodity_archive.DAL_PROVIDERS[name]
    from joseph_dal.daily import _registrations as installed_registrations

    installed = installed_registrations(SimpleNamespace(list=False, provider=None, module=None))
    for name in PROVIDER_NAMES:
        registration = installed[name]
        assert registration.provider is commodity_archive.DAL_PROVIDERS[name]
        provider = commodity_archive.DAL_PROVIDERS[name]
        assert provider.requires_expected_record is True
        assert provider.legacy_adapter == {"id": f"{name}-pinned"}
        assert not hasattr(provider, "auth")
        assert not hasattr(provider, "offline_declarations")
        with pytest.raises(ValueError, match="read.only"):
            list(provider().acquire(frozenset(), target_dir=Path("unused")))


def test_archive_identities_and_retired_capability_is_not_registered():
    for name, expected in IDENTITIES.items():
        provider = commodity_archive.DAL_PROVIDERS[name]
        actual = (
            provider.source,
            provider.schema_version,
            provider.capability_id,
            provider.legacy_capability_id,
        )
        assert actual == expected, name
        declaration = provider.capabilities[0]
        assert declaration.capability_id == expected[2]
        assert declaration.source == expected[0]
        assert declaration.schema_version == expected[1]
        assert len(provider.capabilities) == 1
        assert provider.capability_id != "research-futures-day"
        assert provider.legacy_capability_id != "research-futures-day"
        assert provider.source != "huatai_research_day"
    assert "research-futures-day" not in PROVIDER_NAMES
    installed = entry_points(group=PROVIDER_ENTRY_POINT_GROUP)
    assert all(
        entry.name in PROVIDER_NAMES or "research-futures-day" not in entry.name
        for entry in installed
    )


def test_retired_capability_demand_is_not_routed(tmp_path):
    with pytest.raises(GapError, match="research-futures-day"):
        select_preflight(
            [CoverageCell("research-futures-day", DAY, PRODUCT)],
            list(commodity_archive.DAL_PROVIDERS),
            registrations(),
            work_dir=tmp_path / "work",
            persist_manifest=False,
        )


def test_callbacks_do_not_receive_consumer_cutoff_or_expected_record():
    for provider in commodity_archive.DAL_PROVIDERS.values():
        for callback in (provider.coverage, provider.iter_events_scoped):
            parameters = set(inspect.signature(callback).parameters)
            assert "cutoff" not in parameters and "expected_record" not in parameters


def test_archive_daily_positive_coverage_turnover_and_field_clocks(tmp_path, monkeypatch):
    days = [WARM, DAY, NEXT]
    bars_by_day = {
        WARM: [research_bar(WARM)],
        DAY: [
            research_bar(DAY),
            research_bar(
                DAY,
                symbol="AP204.CZC",
                source_digest="b" * 64,
                amount=1572.13,
            ),
        ],
        NEXT: [research_bar(NEXT)],
    }
    source_root, _source_record, entry = write_research_day(
        tmp_path, "research-day", days=days, bars_by_day=bars_by_day
    )
    rows = {
        WARM: [contract_row(WARM)],
        DAY: [
            contract_row(DAY),
            contract_row(
                DAY,
                symbol="CZCE.AP2204",
                raw_symbol="AP204.CZC",
                source_digest="b" * 64,
                amount=1572.13,
            ),
        ],
        NEXT: [contract_row(NEXT)],
    }
    files = daily_archive_files(rows, lineage=[entry])
    root, record = write_archive(
        tmp_path,
        "daily",
        files,
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=WARM,
        end=NEXT,
    )
    monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    before_archive = snapshot_hashes(root)
    before_source = snapshot_hashes(source_root)
    cells = {CoverageCell("future-bar", day, PRODUCT) for day in days}
    _, result = select_archive(
        tmp_path,
        capability="future-bar",
        provider_id="ifind_archive_day",
        root=root,
        record=record,
        cells=cells,
        name="daily-work",
    )
    assert result.manifest["legacy_adapter"] == {"id": "ifind_archive_day-pinned"}
    revision = result.revisions[0].revision
    assert revision.record == record
    assert (
        revision.record.capability_id,
        revision.record.source,
        revision.record.schema_version,
    ) == ("contract-day", "huatai_native", "huatai-native-contract-day-1")
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_day"]
    coverage = provider.coverage(revision)
    assert coverage.source == "huatai_native"
    assert coverage.cells == cells
    events = list(
        provider.iter_events_scoped(
            revision, "future-bar", cells=frozenset({CoverageCell("future-bar", DAY, PRODUCT)})
        )
    )
    assert len(events) == 2
    amounts = sorted(event[2]["amount"] for event in events)
    assert amounts == [17.37, 1572.13]
    for cell, clock, row in events:
        assert cell == CoverageCell("future-bar", DAY, PRODUCT)
        assert clock == datetime(2022, 3, 4, 9, tzinfo=UTC)
        assert row["day"] == DAY.isoformat()
        assert row["product"] == PRODUCT
        assert row["subject"] == PRODUCT
        assert row["timestamp"] == row["known_at"] == "2022-03-04T17:00:00+08:00"
        assert row["availability"]["close"] == "2022-03-04T17:00:00+08:00"
        assert row["availability"]["margin_rate"] is None
        assert row["availability"]["amount"] == row["known_at"]
        assert row["availability"]["raw_symbol"] == row["known_at"]
        assert row["raw_symbol"] in ("AP203.CZC", "AP204.CZC")
    all_events = list(provider.iter_events_scoped(revision, "future-bar", cells=frozenset(cells)))
    assert {event[0].day for event in all_events} == set(days)
    assert [event[1] for event in all_events] == sorted(event[1] for event in all_events)
    assert snapshot_hashes(root) == before_archive
    assert snapshot_hashes(source_root) == before_source


def test_archive_catalog_positive_preserves_clocks_and_rows(tmp_path):
    rows = {
        DAY: [
            catalog_row(DAY),
            catalog_row(DAY, symbol="CZCE.AP2204", maturity_date="2022-04-14"),
        ],
        NEXT: [catalog_row(NEXT)],
    }
    files = daily_archive_files(rows, lineage=LINEAGE_PLACEHOLDER)
    root, record = write_archive(
        tmp_path,
        "catalog",
        files,
        capability="contract-catalog",
        schema="huatai-native-contract-catalog-1",
        start=DAY,
        end=NEXT,
    )
    cell = CoverageCell("future-contract-catalog", DAY, PRODUCT)
    _, result = select_archive(
        tmp_path,
        capability="future-contract-catalog",
        provider_id="ifind_archive_catalog",
        root=root,
        record=record,
        cells={cell},
        name="catalog-work",
    )
    assert result.manifest["legacy_adapter"] == {"id": "ifind_archive_catalog-pinned"}
    revision = result.revisions[0].revision
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_catalog"]
    assert provider.coverage(revision).cells == {
        CoverageCell("future-contract-catalog", DAY, PRODUCT),
        CoverageCell("future-contract-catalog", NEXT, PRODUCT),
    }
    events = list(provider.iter_events_scoped(revision, "future-contract-catalog", cells={cell}))
    assert len(events) == 2
    for event_cell, clock, row in events:
        assert event_cell == cell
        assert clock == datetime(2022, 3, 4, 9, tzinfo=UTC)
        assert row["day"] == DAY.isoformat()
        assert row["subject"] == PRODUCT
        assert row["timestamp"] == row["known_at"] == "2022-03-04T17:00:00+08:00"
        assert "field_known_at" not in row


def test_archive_catalog_preserves_declared_field_clocks(tmp_path):
    clock = stamp(DAY)
    row = catalog_row(DAY)
    row["field_known_at"] = dict.fromkeys(
        ("symbol", "product", "listing_date", "maturity_date"), clock
    )
    files = daily_archive_files({DAY: [row]}, lineage=LINEAGE_PLACEHOLDER)
    root, record = write_archive(
        tmp_path,
        "catalog-fields",
        files,
        capability="contract-catalog",
        schema="huatai-native-contract-catalog-1",
        start=DAY,
        end=DAY,
    )
    revision = admit(root, record)
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_catalog"]
    cell = CoverageCell("future-contract-catalog", DAY, PRODUCT)
    events = list(provider.iter_events_scoped(revision, "future-contract-catalog", cells={cell}))
    assert events[0][2]["field_known_at"] == row["field_known_at"]


def test_archive_calendar_positive_and_weekend_coverage(tmp_path):
    days = ["2022-03-04", "2022-03-05", "2022-03-06", "2022-03-07"]
    trading = {"2022-03-04", "2022-03-07"}
    root, record = write_calendar_archive(
        tmp_path,
        "calendar",
        days,
        trading=trading,
        known_at="2022-03-04T18:00:00+08:00",
    )
    cells = {CoverageCell("trading-calendar", date.fromisoformat(day), None) for day in days}
    _, result = select_archive(
        tmp_path,
        capability="trading-calendar",
        provider_id="ifind_archive_calendar",
        root=root,
        record=record,
        cells=cells,
        name="calendar-work",
    )
    assert result.manifest["legacy_adapter"] == {"id": "ifind_archive_calendar-pinned"}
    revision = result.revisions[0].revision
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_calendar"]
    coverage = provider.coverage(revision)
    assert coverage.complete is True
    assert coverage.cells == cells
    events = list(provider.iter_events_scoped(revision, "trading-calendar", cells=frozenset(cells)))
    assert len(events) == 4
    by_day = {event[0].day.isoformat(): event for event in events}
    assert by_day["2022-03-04"][2]["is_trading"] is True
    assert by_day["2022-03-05"][2]["is_trading"] is False
    assert by_day["2022-03-06"][2]["is_trading"] is False
    assert by_day["2022-03-07"][2]["is_trading"] is True
    assert all(event[2]["known_at"] == "2022-03-04T18:00:00+08:00" for event in events)


def test_archive_zero_cost_model_is_explicit_and_preserves_values(tmp_path):
    rows = [
        cost_row(DAY),
        cost_row(DAY, symbol="CZCE.AP2204", multiplier=15.0),
        cost_row(NEXT),
    ]
    root, record = write_cost_archive(
        tmp_path,
        "zero-cost",
        rows,
        start=DAY,
        end=NEXT,
    )
    cells = {
        CoverageCell("execution-costs", DAY, None),
        CoverageCell("execution-costs", NEXT, None),
    }
    _, result = select_archive(
        tmp_path,
        capability="execution-costs",
        provider_id="ifind_archive_zero_cost_model",
        root=root,
        record=record,
        cells=cells,
        name="cost-work",
    )
    assert result.manifest["legacy_adapter"] == {"id": "ifind_archive_zero_cost_model-pinned"}
    revision = result.revisions[0].revision
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_zero_cost_model"]
    assert provider.source == "huatai_zero_cost_model"
    assert provider.schema_version == "1"
    assert provider.provider_id == "ifind_archive_zero_cost_model"
    assert provider.coverage(revision).cells == cells
    events = list(provider.iter_events_scoped(revision, "execution-costs", cells=frozenset(cells)))
    assert len(events) == 3
    for cell, clock, row in events:
        assert cell.capability_id == "execution-costs"
        assert clock == datetime.fromisoformat(row["known_at"]).astimezone(UTC)
        for name in (
            "rate",
            "fixed_per_lot",
            "close_rate",
            "close_today_rate",
            "close_fixed_per_lot",
            "close_today_fixed_per_lot",
        ):
            assert row[name] == 0.0
        assert row["multiplier"] > 0


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("missing-day-file", "missing archive day file"),
        ("missing-index-cell-day", "missing archive index cell"),
        ("missing-index-cell-product", "missing archive index cell"),
        ("missing-day-cell", "missing archive day cell"),
        ("wrong-archive-day", "wrong archive day"),
        ("wrong-subject", "wrong archive contract-day subject"),
        ("duplicate-row", "duplicate archive row"),
        ("duplicate-index-cell", "duplicate"),
        ("out-of-window-index", "out-of-window"),
        ("malformed-row", "invalid archive contract-day product"),
        ("malformed-day-layout", "invalid archive day layout"),
        ("malformed-index", "invalid archive index"),
        ("invalid-day-path", "invalid archive day file path"),
    ],
)
def test_archive_daily_index_and_day_failures(tmp_path, problem, message):
    rows = {DAY: [contract_row(DAY)], NEXT: [contract_row(NEXT)]}
    files = daily_archive_files(rows, lineage=LINEAGE_PLACEHOLDER)
    if problem == "missing-day-file":
        files.pop(f"day/{NEXT.isoformat()}.json")
    elif problem == "missing-index-cell-day":
        files["index.json"]["cells"] = [
            cell for cell in files["index.json"]["cells"] if cell[0] != NEXT.isoformat()
        ]
    elif problem == "missing-index-cell-product":
        files["index.json"]["cells"][0][1] = "CZCE.OTHER"
    elif problem == "missing-day-cell":
        files["index.json"]["cells"].append([DAY.isoformat(), "CZCE.OTHER"])
    elif problem == "wrong-archive-day":
        files[f"day/{DAY.isoformat()}.json"][0]["day"] = NEXT.isoformat()
    elif problem == "wrong-subject":
        files[f"day/{DAY.isoformat()}.json"][0]["subject"] = "CZCE.OTHER"
    elif problem == "duplicate-row":
        files[f"day/{DAY.isoformat()}.json"].append(contract_row(DAY))
    elif problem == "duplicate-index-cell":
        files["index.json"]["cells"].append(list(files["index.json"]["cells"][0]))
    elif problem == "out-of-window-index":
        files["index.json"]["cells"].append(["2022-03-08", PRODUCT])
        files["day/2022-03-08.json"] = [contract_row("2022-03-08")]
    elif problem == "malformed-row":
        files[f"day/{DAY.isoformat()}.json"] = [{"day": DAY.isoformat()}]
    elif problem == "malformed-day-layout":
        files[f"day/{DAY.isoformat()}.json"] = {"rows": []}
    elif problem == "malformed-index":
        files["index.json"] = {"cells": "invalid"}
    elif problem == "invalid-day-path":
        files["day/not-a-day.json"] = []
    root, record = write_archive(
        tmp_path,
        problem,
        files,
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=DAY,
        end=NEXT,
    )
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_day"]
    with pytest.raises(ValueError, match=message):
        provider.coverage(admit(root, record))


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("missing-day-file", "missing archive day file"),
        ("missing-index-cell-day", "missing archive index cell"),
        ("missing-index-cell-product", "missing archive index cell"),
        ("missing-day-cell", "missing archive day cell"),
        ("wrong-archive-day", "wrong archive day"),
        ("duplicate-row", "duplicate archive catalog row"),
        ("malformed-row", "incomplete archive catalog row"),
        ("wrong-subject", "wrong archive catalog row subject"),
        ("invalid-dates", "invalid archive catalog dates"),
        ("naive-clock", "invalid archive catalog clock"),
        ("timestamp-mismatch", "inconsistent archive catalog timestamp clock"),
        ("partial-field-clocks", "incomplete archive catalog field clocks"),
        ("inconsistent-field-clocks", "inconsistent archive catalog field clocks"),
    ],
)
def test_archive_catalog_fail_closed(tmp_path, problem, message):
    rows = {DAY: [catalog_row(DAY)], NEXT: [catalog_row(NEXT)]}
    files = daily_archive_files(rows, lineage=LINEAGE_PLACEHOLDER)
    if problem == "missing-day-file":
        files.pop(f"day/{NEXT.isoformat()}.json")
    elif problem == "missing-index-cell-day":
        files["index.json"]["cells"] = [
            cell for cell in files["index.json"]["cells"] if cell[0] != NEXT.isoformat()
        ]
    elif problem == "missing-index-cell-product":
        files["index.json"]["cells"][0][1] = "CZCE.OTHER"
    elif problem == "missing-day-cell":
        files["index.json"]["cells"].append([DAY.isoformat(), "CZCE.OTHER"])
    elif problem == "wrong-archive-day":
        files[f"day/{DAY.isoformat()}.json"][0]["day"] = NEXT.isoformat()
    elif problem == "duplicate-row":
        files[f"day/{DAY.isoformat()}.json"].append(catalog_row(DAY))
    elif problem == "malformed-row":
        files[f"day/{DAY.isoformat()}.json"][0].pop("listing_date")
    elif problem == "wrong-subject":
        files[f"day/{DAY.isoformat()}.json"][0]["subject"] = "CZCE.OTHER"
    elif problem == "invalid-dates":
        files[f"day/{DAY.isoformat()}.json"][0]["listing_date"] = "2023-01-01"
    elif problem == "naive-clock":
        files[f"day/{DAY.isoformat()}.json"][0]["known_at"] = "2022-03-04T17:00:00"
    elif problem == "timestamp-mismatch":
        files[f"day/{DAY.isoformat()}.json"][0]["timestamp"] = "2022-03-04T17:01:00+08:00"
    elif problem == "partial-field-clocks":
        files[f"day/{DAY.isoformat()}.json"][0]["field_known_at"] = {"symbol": stamp(DAY)}
    elif problem == "inconsistent-field-clocks":
        row = files[f"day/{DAY.isoformat()}.json"][0]
        row["field_known_at"] = {
            "symbol": stamp(DAY),
            "product": stamp(DAY),
            "listing_date": stamp(DAY),
            "maturity_date": "2022-03-04T17:01:00+08:00",
        }
    root, record = write_archive(
        tmp_path,
        problem,
        files,
        capability="contract-catalog",
        schema="huatai-native-contract-catalog-1",
        start=DAY,
        end=NEXT,
    )
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_catalog"]
    with pytest.raises(ValueError, match=message):
        provider.coverage(admit(root, record))


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("missing-day", "incomplete calendar"),
        ("wrong-day", "incomplete calendar"),
        ("duplicate-day", "incomplete calendar"),
        ("naive-clock", "missing iFinD observation timezone"),
        ("timestamp-mismatch", "clocks differ"),
    ],
)
def test_archive_calendar_fail_closed(tmp_path, problem, message):
    days = ["2022-03-04", "2022-03-05", "2022-03-06", "2022-03-07"]
    files = {
        "calendar.json": encode(
            [
                {
                    "day": day,
                    "is_trading": True,
                    "subject": None,
                    "timestamp": "2022-03-04T18:00:00+08:00",
                    "known_at": "2022-03-04T18:00:00+08:00",
                }
                for day in days
            ]
        ),
        "provenance.json": encode({"fixture": True}),
    }
    rows = json.loads(files["calendar.json"])
    if problem == "missing-day":
        rows.pop()
    elif problem == "wrong-day":
        rows[-1]["day"] = "2022-03-08"
    elif problem == "duplicate-day":
        rows[1]["day"] = rows[0]["day"]
    elif problem == "naive-clock":
        rows[0]["known_at"] = "2022-03-04T18:00:00"
        rows[0]["timestamp"] = "2022-03-04T18:00:00"
    elif problem == "timestamp-mismatch":
        rows[0]["timestamp"] = "2022-03-04T19:00:00+08:00"
    files["calendar.json"] = encode(rows)
    root, record = write_archive(
        tmp_path,
        problem,
        files,
        capability="trading_calendar",
        schema="huatai-research-calendar-1",
        source="huatai_research_calendar",
        start=date(2022, 3, 4),
        end=date(2022, 3, 7),
    )
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_calendar"]
    with pytest.raises(ValueError, match=message):
        provider.coverage(admit(root, record))


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("missing-index-cell", "missing archive index cell"),
        ("missing-day-cell", "missing archive day cell"),
        ("duplicate-row", "duplicate archive execution cost row"),
        ("duplicate-index-cell", "duplicate"),
        ("missing-rate", "incomplete archive execution cost row: missing rate"),
        ("negative-rate", "invalid archive execution cost field rate"),
        ("nonzero-rate", "archive zero-cost model cannot carry nonzero rate"),
        ("naive-clock", "invalid archive execution cost clock"),
        ("invalid-day", "invalid archive execution cost day"),
        ("bad-multiplier", "invalid archive execution cost multiplier"),
        ("malformed-layout", "invalid archive execution cost rows"),
        ("malformed-row", "invalid archive execution cost row"),
    ],
)
def test_archive_cost_fail_closed(tmp_path, problem, message):
    rows = [cost_row(DAY), cost_row(NEXT)]
    files = cost_archive_files(rows)
    if problem == "missing-index-cell":
        files["index.json"]["cells"].pop(0)
    elif problem == "missing-day-cell":
        files["index.json"]["cells"].append(["2022-03-03", None])
    elif problem == "duplicate-row":
        files["execution-costs.json"].append(cost_row(DAY))
    elif problem == "duplicate-index-cell":
        files["index.json"]["cells"].append([DAY.isoformat(), None])
    elif problem == "missing-rate":
        files["execution-costs.json"][0].pop("rate")
    elif problem == "negative-rate":
        files["execution-costs.json"][0]["rate"] = -0.1
    elif problem == "nonzero-rate":
        files["execution-costs.json"][0]["rate"] = 0.1
    elif problem == "naive-clock":
        files["execution-costs.json"][0]["known_at"] = "2022-03-04T08:00:00"
    elif problem == "invalid-day":
        files["execution-costs.json"][0]["trading_date"] = "2022-3-4"
    elif problem == "bad-multiplier":
        files["execution-costs.json"][0]["multiplier"] = 0
    elif problem == "malformed-layout":
        files["execution-costs.json"] = {"rows": []}
    elif problem == "malformed-row":
        files["execution-costs.json"][0] = None
    destination = tmp_path / problem
    record = write_revision(
        destination,
        capability="execution-costs",
        schema_version="1",
        source="huatai_zero_cost_model",
        files=files,
        start=date(2022, 3, 3) if problem == "missing-day-cell" else DAY,
        end=NEXT,
        receipt_name="receipt.json",
    )
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_zero_cost_model"]
    with pytest.raises(ValueError, match=message):
        provider.coverage(admit(destination, record))


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("missing-known-at", "invalid archive observation clock"),
        ("naive-known-at", "invalid archive observation clock"),
        ("missing-availability", "missing archive availability clocks"),
        ("missing-field-clock", "missing archive field clock"),
        ("null-field-clock", "missing archive clock for close"),
        ("clock-for-null-field", "inconsistent archive clock for missing field"),
        ("unknown-availability-key", "unknown archive availability clock"),
        ("naive-field-clock", "invalid archive clock for close"),
        ("later-field-clock", "inconsistent archive clock for close"),
        ("timestamp-mismatch", "inconsistent archive timestamp clock"),
    ],
)
def test_archive_visibility_clock_failures(tmp_path, problem, message):
    row = contract_row(DAY)
    if problem == "missing-known-at":
        row.pop("known_at")
    elif problem == "naive-known-at":
        row["known_at"] = "2022-03-04T17:00:00"
    elif problem == "missing-availability":
        row.pop("availability")
    elif problem == "missing-field-clock":
        row["availability"].pop("close")
    elif problem == "null-field-clock":
        row["availability"]["close"] = None
    elif problem == "clock-for-null-field":
        row["availability"]["margin_rate"] = stamp(DAY)
    elif problem == "unknown-availability-key":
        row["availability"]["unknown"] = stamp(DAY)
    elif problem == "naive-field-clock":
        row["availability"]["close"] = "2022-03-04T17:00:00"
    elif problem == "later-field-clock":
        row["availability"]["close"] = "2022-03-04T17:01:00+08:00"
    elif problem == "timestamp-mismatch":
        row["timestamp"] = "2022-03-04T17:01:00+08:00"
    files = daily_archive_files({DAY: [row]}, lineage=LINEAGE_PLACEHOLDER)
    root, record = write_archive(
        tmp_path,
        problem,
        files,
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=DAY,
        end=DAY,
    )
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_day"]
    with pytest.raises(ValueError, match=message):
        provider.coverage(admit(root, record))


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("missing-env", "IFIND_RESEARCH_DAY_ROOT"),
        ("missing-lineage", "receipt-digest-anchored research-futures-day"),
        ("malformed-lineage", "invalid archive lineage"),
        ("bad-lineage-digest", "daily source receipt mismatch"),
        ("wrong-source-capability", "wrong daily source"),
        ("wrong-revision", "daily source lineage identity mismatch"),
        ("wrong-content-digest", "daily source lineage identity mismatch"),
        ("wrong-schema", "daily source lineage identity mismatch"),
        ("missing-source-day", "day/2022-03-07.json"),
        ("amount-mismatch", "turnover source mismatch for amount"),
        ("day-mismatch", "turnover source wrong day"),
        ("known-at-mismatch", "turnover source mismatch for known_at"),
        ("missing-source-bar", "missing turnover source row"),
        ("duplicate-source-bar", "duplicate turnover source row"),
    ],
)
def test_archive_turnover_lineage_failures(tmp_path, monkeypatch, problem, message):
    days = [WARM, DAY, NEXT]
    bars = {day: [research_bar(day)] for day in days}
    source_root, source_record, entry = write_research_day(
        tmp_path, "research-day", days=days, bars_by_day=bars
    )
    rows = {day: [contract_row(day)] for day in days}
    files = daily_archive_files(rows, lineage=[entry])
    _archive_root, record = write_archive(
        tmp_path,
        "archive-day",
        files,
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=WARM,
        end=NEXT,
    )
    monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    if problem == "missing-env":
        monkeypatch.delenv("IFIND_RESEARCH_DAY_ROOT")
    elif problem == "missing-lineage":
        files["lineage.json"] = {"derived_from": []}
    elif problem == "malformed-lineage":
        files["lineage.json"] = {"derived_from": {"capability": "research-futures-day"}}
    elif problem == "bad-lineage-digest":
        files["lineage.json"]["derived_from"][0]["receipt_sha256"] = "0" * 64
    elif problem == "wrong-source-capability":
        source_root, source_record, entry = write_research_day(
            tmp_path,
            "wrong-source",
            days=days,
            bars_by_day=bars,
            capability="contract-day",
            schema="huatai-native-contract-day-1",
            source="huatai_native",
        )
        entry["capability"] = "research-futures-day"
        files["lineage.json"]["derived_from"] = [entry]
        monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    elif problem == "wrong-revision":
        files["lineage.json"]["derived_from"][0]["revision_id"] = "0" * 64
    elif problem == "wrong-content-digest":
        files["lineage.json"]["derived_from"][0]["content_digest"] = "0" * 64
    elif problem == "wrong-schema":
        files["lineage.json"]["derived_from"][0]["schema_version"] = "wrong-schema"
    elif problem == "missing-source-day":
        source_root, source_record, entry = write_research_day(
            tmp_path,
            "short-source",
            days=[WARM, DAY],
            bars_by_day={WARM: bars[WARM], DAY: bars[DAY]},
        )
        files["lineage.json"]["derived_from"] = [entry]
        monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    elif problem == "amount-mismatch":
        files[f"day/{NEXT.isoformat()}.json"][0]["amount"] = 99.0
    elif problem == "day-mismatch":
        # The source bar day is wrong while the archive row still matches its file day.
        files[f"day/{NEXT.isoformat()}.json"][0]["day"] = NEXT.isoformat()
        # Rewrite source day file with a wrong-day bar.
        source_files = {
            f"day/{d.isoformat()}.json": [
                {"day": d.isoformat(), "product": PRODUCT, "bars": [research_bar(d)]}
            ]
            for d in days
        }
        source_files["index.json"] = {"cells": []}
        source_files["provenance.json"] = {"fixture": True}
        source_files[f"day/{NEXT.isoformat()}.json"][0]["bars"][0]["day"] = DAY.isoformat()
        source_root = tmp_path / "day-mismatch-source"
        source_record = write_revision(
            source_root,
            capability="research-futures-day",
            schema_version="research-futures-day-1",
            source="huatai_research_day",
            files=source_files,
            start=WARM,
            end=NEXT,
        )
        receipt_sha = hashlib.sha256((source_root / "receipt.json").read_bytes()).hexdigest()
        entry = {
            "capability": source_record.capability_id,
            "schema_version": source_record.schema_version,
            "revision_id": source_record.revision_id,
            "content_digest": source_record.content_digest,
            "receipt_sha256": receipt_sha,
        }
        files["lineage.json"]["derived_from"] = [entry]
        monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    elif problem == "known-at-mismatch":
        row = files[f"day/{NEXT.isoformat()}.json"][0]
        row["known_at"] = "2022-03-07T17:01:00+08:00"
    elif problem == "missing-source-bar":
        row = files[f"day/{NEXT.isoformat()}.json"][0]
        row["raw_symbol"] = "AP999.CZC"
        row["source_digest"] = "c" * 64
    elif problem == "duplicate-source-bar":
        # Duplicate the source bar for the requested next day.
        source_files = {
            f"day/{d.isoformat()}.json": [
                {"day": d.isoformat(), "product": PRODUCT, "bars": [research_bar(d)]}
            ]
            for d in days
        }
        source_files["index.json"] = {"cells": []}
        source_files["provenance.json"] = {"fixture": True}
        source_files[f"day/{NEXT.isoformat()}.json"][0]["bars"].append(research_bar(NEXT))
        source_root = tmp_path / "duplicate-source"
        source_record = write_revision(
            source_root,
            capability="research-futures-day",
            schema_version="research-futures-day-1",
            source="huatai_research_day",
            files=source_files,
            start=WARM,
            end=NEXT,
        )
        receipt_sha = hashlib.sha256((source_root / "receipt.json").read_bytes()).hexdigest()
        entry = {
            "capability": source_record.capability_id,
            "schema_version": source_record.schema_version,
            "revision_id": source_record.revision_id,
            "content_digest": source_record.content_digest,
            "receipt_sha256": receipt_sha,
        }
        files["lineage.json"]["derived_from"] = [entry]
        monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    # Rewrite the archive after mutations while preserving the original receipt contract.
    destination = tmp_path / "archive-mutated"
    record = write_revision(
        destination,
        capability="contract-day",
        schema_version="huatai-native-contract-day-1",
        source="huatai_native",
        files=files,
        start=WARM,
        end=NEXT,
        receipt_name="receipt.json",
    )
    cell = CoverageCell("future-bar", NEXT, PRODUCT)
    _, result = select_archive(
        tmp_path,
        capability="future-bar",
        provider_id="ifind_archive_day",
        root=destination,
        record=record,
        cells={cell},
        name=f"turnover-{problem}",
    )
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_day"]
    with pytest.raises((ValueError, RevisionVerificationError), match=message):
        list(provider.iter_events_scoped(result.revisions[0].revision, "future-bar", cells={cell}))


def test_archive_turnover_failure_occurs_before_any_event(tmp_path, monkeypatch):
    days = [DAY]
    bars = {
        DAY: [
            research_bar(DAY),
            research_bar(DAY, symbol="AP204.CZC", source_digest="b" * 64, amount=1572.13),
        ]
    }
    source_root, _source_record, entry = write_research_day(
        tmp_path, "research-day", days=days, bars_by_day=bars
    )
    rows = {
        DAY: [
            contract_row(DAY),
            contract_row(
                DAY,
                symbol="CZCE.AP2204",
                raw_symbol="AP204.CZC",
                source_digest="b" * 64,
                amount=999.0,
            ),
        ]
    }
    files = daily_archive_files(rows, lineage=[entry])
    root, record = write_archive(
        tmp_path,
        "archive-before-events",
        files,
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=DAY,
        end=DAY,
    )
    monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    revision = admit(root, record)
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_day"]
    cell = CoverageCell("future-bar", DAY, PRODUCT)
    events = provider.iter_events_scoped(revision, "future-bar", cells=frozenset({cell}))
    with pytest.raises(ValueError, match="turnover source mismatch"):
        next(events)


def test_archive_requested_missing_day_is_a_coverage_gap(tmp_path, monkeypatch):
    days = [DAY]
    source_root, _source_record, entry = write_research_day(tmp_path, "source", days=days)
    files = daily_archive_files({DAY: [contract_row(DAY)]}, lineage=[entry])
    root, record = write_archive(
        tmp_path,
        "gap-daily",
        files,
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=DAY,
        end=DAY,
    )
    monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    with pytest.raises(GapError, match="uncovered cells"):
        select_archive(
            tmp_path,
            capability="future-bar",
            provider_id="ifind_archive_day",
            root=root,
            record=record,
            cells={CoverageCell("future-bar", NEXT, PRODUCT)},
            name="gap-daily-work",
        )
    catalog_files = daily_archive_files({DAY: [catalog_row(DAY)]}, lineage=LINEAGE_PLACEHOLDER)
    catalog_root, catalog_record = write_archive(
        tmp_path,
        "gap-catalog",
        catalog_files,
        capability="contract-catalog",
        schema="huatai-native-contract-catalog-1",
        start=DAY,
        end=DAY,
    )
    with pytest.raises(GapError, match="uncovered cells"):
        select_archive(
            tmp_path,
            capability="future-contract-catalog",
            provider_id="ifind_archive_catalog",
            root=catalog_root,
            record=catalog_record,
            cells={CoverageCell("future-contract-catalog", NEXT, PRODUCT)},
            name="gap-catalog-work",
        )


def test_expected_record_admission_acceptance_and_rejections_before_decode(tmp_path, monkeypatch):
    days = [DAY]
    source_root, _source_record, entry = write_research_day(tmp_path, "source", days=days)
    files = daily_archive_files({DAY: [contract_row(DAY)]}, lineage=[entry])
    files["lineage.json"]["derived_from"][0]["receipt_sha256"] = "0" * 64
    root, record = write_archive(
        tmp_path,
        "expected",
        files,
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=DAY,
        end=DAY,
    )
    monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    cell = CoverageCell("future-bar", DAY, PRODUCT)
    _, result = select_archive(
        tmp_path,
        capability="future-bar",
        provider_id="ifind_archive_day",
        root=root,
        record=record,
        cells={cell},
        name="accepted",
    )
    assert result.revisions[0].revision.record == record
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_day"]
    with pytest.raises(ValueError, match="daily source receipt mismatch"):
        list(provider.iter_events_scoped(result.revisions[0].revision, "future-bar", cells={cell}))
    with pytest.raises(ValueError, match="expected record"):
        select_archive(
            tmp_path,
            capability="future-bar",
            provider_id="ifind_archive_day",
            root=root,
            record=record,
            cells={cell},
            name="missing",
            expected_record=None,
        )
    with pytest.raises(TypeError, match="expected record"):
        select_archive(
            tmp_path,
            capability="future-bar",
            provider_id="ifind_archive_day",
            root=root,
            record=record,
            cells={cell},
            name="malformed",
            expected_record={"source": "huatai_native"},
        )
    wrong_source = record.model_copy(update={"source": "foreign"})
    with pytest.raises(RevisionVerificationError, match="pin mismatch: source"):
        select_archive(
            tmp_path,
            capability="future-bar",
            provider_id="ifind_archive_day",
            root=root,
            record=record,
            cells={cell},
            name="wrong-source",
            expected_record=wrong_source,
        )
    wrong_capability = record.model_copy(update={"capability_id": "future-bar"})
    with pytest.raises(RevisionVerificationError, match="pin mismatch: capability_id"):
        select_archive(
            tmp_path,
            capability="future-bar",
            provider_id="ifind_archive_day",
            root=root,
            record=record,
            cells={cell},
            name="wrong-capability",
            expected_record=wrong_capability,
        )
    wrong_schema = record.model_copy(update={"schema_version": "other"})
    with pytest.raises(RevisionVerificationError, match="pin mismatch: schema_version"):
        select_archive(
            tmp_path,
            capability="future-bar",
            provider_id="ifind_archive_day",
            root=root,
            record=record,
            cells={cell},
            name="wrong-schema",
            expected_record=wrong_schema,
        )
    for field in ("revision_id", "content_digest"):
        wrong_digest = record.model_copy(update={field: "0" * 64})
        with pytest.raises(RevisionVerificationError, match=f"pin mismatch: {field}"):
            select_archive(
                tmp_path,
                capability="future-bar",
                provider_id="ifind_archive_day",
                root=root,
                record=record,
                cells={cell},
                name=f"wrong-{field}",
                expected_record=wrong_digest,
            )
    other_root, _other_record = write_archive(
        tmp_path,
        "other",
        daily_archive_files({DAY: []}, lineage=[entry]),
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=DAY,
        end=DAY,
    )
    with pytest.raises(RevisionVerificationError, match="pin mismatch"):
        select_archive(
            tmp_path,
            capability="future-bar",
            provider_id="ifind_archive_day",
            root=other_root,
            record=record,
            cells={cell},
            name="wrong-directory",
        )
    with pytest.raises(RevisionVerificationError):
        select_archive(
            tmp_path,
            capability="future-bar",
            provider_id="ifind_archive_day",
            root=tmp_path / "absent",
            record=record,
            cells={cell},
            name="missing-directory",
        )


@pytest.mark.skipif(
    not _DAL_601,
    reason="requires DAL #601 generic expected-record path admission",
)
def test_dal_601_expected_record_path_independence(tmp_path):
    from joseph_dal import AdmissionError, AdmissionRequest, admit_capabilities

    files = daily_archive_files({DAY: [catalog_row(DAY)]}, lineage=LINEAGE_PLACEHOLDER)
    root, record = write_archive(
        tmp_path,
        "archive-601",
        files,
        capability="contract-catalog",
        schema="huatai-native-contract-catalog-1",
        start=DAY,
        end=DAY,
    )
    provider_id = "ifind_archive_catalog"
    cell = CoverageCell("future-contract-catalog", DAY, PRODUCT)
    expected = tmp_path / "expected.json"
    expected.write_text(record.to_json())

    def request_for(expected_path):
        return AdmissionRequest(
            demands={"future-contract-catalog": {cell}},
            sources={"future-contract-catalog": [provider_id]},
            providers=registrations(),
            work_dir=tmp_path / "work",
            base_dir=tmp_path,
            revisions={"future-contract-catalog": [root]},
            expected_records={"future-contract-catalog": expected_path},
        )

    result = admit_capabilities(request_for("expected.json"))
    admitted = result.capability("future-contract-catalog")
    assert admitted.expected_record == record
    stream = result.stream("future-contract-catalog")
    try:
        event = stream.next()
        assert event["day"] == DAY.isoformat()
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
                    record.model_copy(update={"capability_id": "future-bar"}).to_json()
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
        assert "future-contract-catalog" in str(caught.value), kind


def test_consumer_cutoff_applies_late_clock_separately(tmp_path, monkeypatch):
    days = [DAY]
    source_root, _source_record, entry = write_research_day(tmp_path, "source", days=days)
    files = daily_archive_files({DAY: [contract_row(DAY)]}, lineage=[entry])
    root, record = write_archive(
        tmp_path,
        "cutoff",
        files,
        capability="contract-day",
        schema="huatai-native-contract-day-1",
        start=DAY,
        end=DAY,
    )
    monkeypatch.setenv("IFIND_RESEARCH_DAY_ROOT", str(source_root))
    cell = CoverageCell("future-bar", DAY, PRODUCT)
    _, result = select_archive(
        tmp_path,
        capability="future-bar",
        provider_id="ifind_archive_day",
        root=root,
        record=record,
        cells={cell},
        name="cutoff-work",
    )
    provider = commodity_archive.DAL_PROVIDERS["ifind_archive_day"]
    revision = result.revisions[0].revision
    scoped = ScopedRevision(revision, frozenset({cell}), provider)
    late_cutoff = datetime.fromisoformat("2022-03-04T16:00:00+08:00")
    stream = open_stream([scoped], "future-bar", cutoff=late_cutoff)
    try:
        assert stream.peek() is None
    finally:
        stream.close()
    admitted_cutoff = datetime.fromisoformat("2022-03-04T17:00:00+08:00")
    stream = open_stream(
        [ScopedRevision(revision, frozenset({cell}), provider)],
        "future-bar",
        cutoff=admitted_cutoff,
    )
    try:
        assert stream.peek() == admitted_cutoff
        event = stream.next()
        assert event["known_at"] == "2022-03-04T17:00:00+08:00"
    finally:
        stream.close()


def _retained_roots():
    names = (
        "IFIND_ARCHIVE_DAY_ROOT",
        "IFIND_ARCHIVE_CATALOG_ROOT",
        "IFIND_ARCHIVE_CALENDAR_ROOT",
        "IFIND_ARCHIVE_ZERO_COST_ROOT",
        "IFIND_RESEARCH_DAY_ROOT",
    )
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        pytest.skip("retained archive roots not configured: " + ", ".join(missing))
    return {
        "day": Path(os.environ["IFIND_ARCHIVE_DAY_ROOT"]),
        "catalog": Path(os.environ["IFIND_ARCHIVE_CATALOG_ROOT"]),
        "calendar": Path(os.environ["IFIND_ARCHIVE_CALENDAR_ROOT"]),
        "cost": Path(os.environ["IFIND_ARCHIVE_ZERO_COST_ROOT"]),
        "research": Path(os.environ["IFIND_RESEARCH_DAY_ROOT"]),
    }


def test_retained_evidence_reads_with_unchanged_hashes(tmp_path):
    roots = _retained_roots()
    before = {name: snapshot_hashes(root) for name, root in roots.items()}
    day_record = record_from_root(roots["day"])
    catalog_record = record_from_root(roots["catalog"])
    calendar_record = record_from_root(roots["calendar"])
    cost_record = record_from_root(roots["cost"])
    day_index = json.loads((roots["day"] / "index.json").read_bytes())
    day_products = defaultdict(set)
    for day, product in day_index["cells"]:
        day_products[day].add(product)
    warm_days = ["2021-02-01", "2022-03-03", "2022-03-04", "2022-03-07"]
    product = min(set.intersection(*(day_products[day] for day in warm_days)))
    day_cells = {CoverageCell("future-bar", date.fromisoformat(day), product) for day in warm_days}
    _, day_result = select_archive(
        tmp_path,
        capability="future-bar",
        provider_id="ifind_archive_day",
        root=roots["day"],
        record=day_record,
        cells=day_cells,
        name="retained-day",
    )
    day_provider = commodity_archive.DAL_PROVIDERS["ifind_archive_day"]
    day_events = list(
        day_provider.iter_events_scoped(
            day_result.revisions[0].revision,
            "future-bar",
            cells=frozenset(day_cells),
        )
    )
    assert {event[0].day.isoformat() for event in day_events} == set(warm_days)
    assert all(event[2]["amount"] is not None for event in day_events)

    catalog_index = json.loads((roots["catalog"] / "index.json").read_bytes())
    catalog_products = defaultdict(set)
    for day, catalog_product in catalog_index["cells"]:
        catalog_products[day].add(catalog_product)
    catalog_product = min(set.intersection(*(catalog_products[day] for day in warm_days)))
    catalog_cells = {
        CoverageCell("future-contract-catalog", date.fromisoformat(day), catalog_product)
        for day in warm_days
    }
    _, catalog_result = select_archive(
        tmp_path,
        capability="future-contract-catalog",
        provider_id="ifind_archive_catalog",
        root=roots["catalog"],
        record=catalog_record,
        cells=catalog_cells,
        name="retained-catalog",
    )
    catalog_provider = commodity_archive.DAL_PROVIDERS["ifind_archive_catalog"]
    catalog_events = list(
        catalog_provider.iter_events_scoped(
            catalog_result.revisions[0].revision,
            "future-contract-catalog",
            cells=frozenset(catalog_cells),
        )
    )
    assert {event[0].day.isoformat() for event in catalog_events} == set(warm_days)

    calendar_days = ["2021-02-01", "2022-03-04", "2022-03-05", "2022-03-06", "2022-03-07"]
    calendar_cells = {
        CoverageCell("trading-calendar", date.fromisoformat(day), None) for day in calendar_days
    }
    _, calendar_result = select_archive(
        tmp_path,
        capability="trading-calendar",
        provider_id="ifind_archive_calendar",
        root=roots["calendar"],
        record=calendar_record,
        cells=calendar_cells,
        name="retained-calendar",
    )
    calendar_provider = commodity_archive.DAL_PROVIDERS["ifind_archive_calendar"]
    calendar_events = list(
        calendar_provider.iter_events_scoped(
            calendar_result.revisions[0].revision,
            "trading-calendar",
            cells=frozenset(calendar_cells),
        )
    )
    calendar_by_day = {event[0].day.isoformat(): event[2] for event in calendar_events}
    assert calendar_by_day["2022-03-04"]["is_trading"] is True
    assert calendar_by_day["2022-03-05"]["is_trading"] is False
    assert calendar_by_day["2022-03-06"]["is_trading"] is False
    assert calendar_by_day["2022-03-07"]["is_trading"] is True

    cost_days = ["2021-02-01", "2022-03-04", "2022-03-07"]
    cost_cells = {
        CoverageCell("execution-costs", date.fromisoformat(day), None) for day in cost_days
    }
    _, cost_result = select_archive(
        tmp_path,
        capability="execution-costs",
        provider_id="ifind_archive_zero_cost_model",
        root=roots["cost"],
        record=cost_record,
        cells=cost_cells,
        name="retained-cost",
    )
    cost_provider = commodity_archive.DAL_PROVIDERS["ifind_archive_zero_cost_model"]
    cost_events = list(
        cost_provider.iter_events_scoped(
            cost_result.revisions[0].revision,
            "execution-costs",
            cells=frozenset(cost_cells),
        )
    )
    assert {event[0].day.isoformat() for event in cost_events} == set(cost_days)
    assert all(
        event[2]["rate"] == 0.0
        and event[2]["fixed_per_lot"] == 0.0
        and event[2]["close_today_rate"] == 0.0
        for event in cost_events
    )
    after = {name: snapshot_hashes(root) for name, root in roots.items()}
    assert after == before
