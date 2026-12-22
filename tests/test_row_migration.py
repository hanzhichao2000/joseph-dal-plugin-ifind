import json
from datetime import timedelta

import pytest
from joseph_dal import cli
from joseph_dal.batch import _BatchSource
from joseph_dal.coverage import CoverageCell
from joseph_dal.preflight import SourceSpec, preflight
from legacy_fixtures import legacy_revision
from test_calendar import DAY, sample

from joseph_dal_ifind.calendar import publish_calendar
from joseph_dal_ifind.capabilities import CalendarProvider
from joseph_dal_ifind.legacy_adapter import legacy_registration
from joseph_dal_ifind.row_fetch import fetch_calendar, register_calendar


def test_calendar_legacy_adapter_pin_and_scoped_parity(tmp_path):
    root = tmp_path / "calendar"
    pin = publish_calendar(sample(), root)
    legacy_root, legacy_pin = legacy_revision(root, tmp_path / "legacy", "trading_calendar")
    cell = CoverageCell("trading-calendar", DAY, None)
    registration = legacy_registration("ifind_calendar")
    source = _BatchSource(
        registration,
        registration.capabilities[cell.capability_id],
        "strict_local",
        tmp_path,
        tmp_path,
    )
    result = preflight(
        {cell},
        SourceSpec(source, revisions=(legacy_root,)),
        expected_record=legacy_pin,
        persist_manifest=False,
    )
    revision = result.revisions[0].revision
    from joseph_dal.verify import admit_receipt_file

    canonical = admit_receipt_file(root, "receipt.json", pin)
    old = [
        event
        for event in CalendarProvider.iter_events(canonical, "trading-calendar")
        if event[0] == cell
    ]
    assert (
        list(source.iter_events_scoped(revision, "trading-calendar", cells=frozenset({cell})))
        == old
    )
    assert result.manifest["legacy_adapter"] == {"id": "ifind_calendar-legacy"}
    with pytest.raises(ValueError, match="read.only"):
        list(registration.provider().acquire(frozenset({cell}), target_dir=tmp_path))


def test_calendar_row_fetch_and_dal_ingest(tmp_path, monkeypatch, capsys):
    original = sample()

    class Client:
        def fetch_calendar(self, start, end):
            assert start == end
            return original.model_copy(
                update={"rows": tuple(row for row in original.rows if row.day == start)}
            )

    client = Client()
    cell = CoverageCell("trading-calendar", DAY, None)
    other = CoverageCell("trading-calendar", DAY + timedelta(days=1), None)
    rows = list(fetch_calendar({cell}, client=client))
    assert len(rows) == 1 and rows[0]["is_trading"] == original.rows[0].is_trading
    assert rows[0]["timestamp"] == original.rows[0].timestamp
    registration = register_calendar(client)
    monkeypatch.setattr("joseph_dal.ingest.discover", lambda name: registration)
    monkeypatch.chdir(tmp_path)
    assert (
        cli.main(
            [
                "ingest",
                "--provider",
                "ifind_calendar_rows",
                "--capability",
                "trading-calendar",
                "--cells",
                json.dumps([{"day": DAY.isoformat(), "symbol": None}]),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["record"]["capability_id"] == "trading-calendar"
    assert (tmp_path / result["root"] / "receipt.json").exists()
    assert other.day != rows[0]["day"]


def test_index_bars_fetch_and_legacy_adapter_parity(tmp_path):
    from joseph_dal.verify import admit_receipt_file
    from test_stream_providers import historical_index_bars

    from joseph_dal_ifind.capabilities import IndexBarProvider
    from joseph_dal_ifind.revision import publish_index_bars
    from joseph_dal_ifind.row_fetch import fetch_bars

    bars = historical_index_bars()
    root = tmp_path / "index"
    pin = publish_index_bars(bars, root)
    revision = admit_receipt_file(root, "receipt.json", pin)
    cell = CoverageCell("spot-bar-minute", bars.trade_date, bars.product, 5)

    class Client:
        def fetch_index_bars(self, day, index, product, start, end, *, historical_database):
            assert (day, index, product, start, end) == (
                bars.trade_date,
                bars.index,
                bars.product,
                bars.start,
                bars.end,
            )
            assert historical_database
            return bars

    rows = list(
        fetch_bars(
            {cell},
            client=Client(),
            instruments={cell: bars.index},
            intervals={cell: (bars.start, bars.end)},
            historical_database=True,
        )
    )
    legacy = list(IndexBarProvider.iter_events_scoped(revision, cell.capability_id, cells={cell}))
    legacy_root, legacy_pin = legacy_revision(root, tmp_path / "legacy", "index-bars-5m")
    legacy_revision_admitted = admit_receipt_file(legacy_root, "receipt.json", legacy_pin)
    registration = legacy_registration("ifind_index_bars")
    assert (
        list(
            registration.provider.iter_events_scoped(
                legacy_revision_admitted, cell.capability_id, cells=frozenset({cell})
            )
        )
        == legacy
    )
    assert len(rows) == len(legacy)
    for row, (_, clock, old) in zip(rows, legacy, strict=True):
        assert row["timestamp"] == clock
        for field in ("symbol", "subject", "open", "high", "low", "close", "volume"):
            assert row[field] == old[field]
        assert row["availability_convention"] == old["availability_convention"]


def test_member_positions_capture_fetch_uses_requested_cell(tmp_path):
    from datetime import date

    from test_member_series import DAY as MEMBER_DAY
    from test_member_series import capture

    from joseph_dal_ifind.row_fetch import fetch_member_positions

    raw, receipt = capture("1001", 1)
    path = tmp_path / "member.json"
    path.write_bytes(raw)
    path.with_suffix(".meta").write_text(json.dumps(receipt))
    cell = CoverageCell("future-member-positions", date.fromisoformat(MEMBER_DAY), "CFFEX.IH2603")
    rows = list(
        fetch_member_positions(
            {cell}, paths=[path], mapping={MEMBER_DAY: "IH2603"}, qualification_digest="a" * 64
        )
    )
    assert len(rows) == 1 and rows[0]["symbol"] == cell.symbol
    assert rows[0]["long"]["outcome"] == "unproven"
    assert rows[0]["known_at"] is None
    assert "available_at" in rows[0]["missing"]


def test_preconstructed_constituent_ingest_uses_resolved_mapping(tmp_path, monkeypatch, capsys):
    from test_index_constituents import Client

    from joseph_dal_ifind.row_fetch import register_constituents

    client = Client(["600000.SH", "000001.SZ"])
    registration = register_constituents(client, index_codes={"index-id": "000016.SH"})
    different = register_constituents(Client(["600000.SH"]), index_codes={"index-id": "000300.SH"})
    assert registration.provider.row_spec.source != different.provider.row_spec.source
    monkeypatch.setattr("joseph_dal.ingest.discover", lambda name: registration)
    monkeypatch.chdir(tmp_path)
    assert (
        cli.main(
            [
                "ingest",
                "--provider",
                registration.provider_id,
                "--capability",
                "index-constituents",
                "--cells",
                json.dumps([{"day": "2023-12-11", "symbol": "index-id"}]),
            ]
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["record"]["capability_id"] == "index-constituents"
    assert (tmp_path / output["root"] / "receipt.json").exists()
    assert len(client.calls) == 1
    from joseph_dal.verify import admit_receipt_file

    root = tmp_path / output["root"]
    revision = admit_receipt_file(root, "receipt.json")
    ((cell, stamp, row),) = list(registration.provider.iter_events(revision, "index-constituents"))
    assert cell.symbol == "index-id" and row["provider_code"] == "001005260"
    assert row["membership"]["members"] == ["000001.SZ", "600000.SH"]
    assert row["membership"]["complete"] is False and row["known_at"] is None
    assert row["missing"] == ["weights"] and stamp.utcoffset() is not None
