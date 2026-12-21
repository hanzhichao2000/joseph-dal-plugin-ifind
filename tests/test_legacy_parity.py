"""Pinned legacy-layout compatibility against the existing verified readers."""

import json
from datetime import UTC, date, datetime

import pytest
from joseph_dal.coverage import CoverageCell
from joseph_dal.verify import admit_receipt_file
from test_catalog import publish as catalog_fixture
from test_execution_costs import publish as costs_fixture
from test_index_constituents import Client
from test_index_daily_bars import _revision as index_daily_fixture
from test_member_series import DAY as MEMBER_DAY
from test_member_series import capture
from test_stream_providers import historical_bars, historical_day, historical_index_bars

from joseph_dal_ifind import index_constituents
from joseph_dal_ifind.authority import publish_contract_authority
from joseph_dal_ifind.capabilities import publish_observation
from joseph_dal_ifind.legacy_adapter import PROVIDERS, legacy_registration
from joseph_dal_ifind.member_series import publish_series
from joseph_dal_ifind.revision import (
    publish_contract_day,
    publish_empty_contract_day,
    publish_index_bars,
    publish_sample,
)


def assert_parity(name, root, pin):
    revision = admit_receipt_file(root, "receipt.json", pin)
    original = PROVIDERS[name]
    adapter = legacy_registration(name).provider
    capability = original.capabilities[0].capability_id
    coverage = original.coverage(revision)
    assert adapter.coverage(revision) == coverage
    for cell in coverage.cells:
        expected = [
            event for event in original.iter_events(revision, capability) if event[0] == cell
        ]
        assert (
            list(adapter.iter_events_scoped(revision, capability, cells=frozenset({cell})))
            == expected
        )
    other = CoverageCell(capability, date(2000, 1, 1), "not-requested")
    if not hasattr(original, "iter_events_scoped"):
        assert (
            list(adapter.iter_events_scoped(revision, capability, cells=frozenset({other}))) == []
        )
    cutoff = getattr(original, "closed_week_before_for_revision", None)
    if cutoff is not None:
        assert adapter.closed_week_before_for_revision(revision) == cutoff(revision)
    with pytest.raises(ValueError, match="read.only"):
        list(adapter().acquire(frozenset(), target_dir=root))
    return revision


def test_contract_and_observation_pins(tmp_path):
    pins = publish_sample(historical_bars(), tmp_path / "bar")
    assert_parity("ifind_contract_bars", tmp_path / "bar" / "bars", pins.bars)
    pins = publish_contract_day(historical_day(), tmp_path / "day")
    root = tmp_path / "day" / "contract-day"
    revision = assert_parity("ifind_contract_day", root, pins.contract_day)
    assert legacy_registration("ifind_contract_day").provider.covered_empty(revision) == frozenset()
    record = publish_observation(revision, tmp_path / "observation")
    assert_parity("ifind_contract_observation", tmp_path / "observation", record)


def test_catalog_cost_daily_index_and_membership_pins(tmp_path):
    root, record = catalog_fixture(tmp_path)
    assert_parity("ifind_contract_catalog", root, record)
    root, record = costs_fixture(tmp_path)
    cost_provider = legacy_registration("ifind_execution_costs").provider
    cost_revision = admit_receipt_file(root, "receipt.json", record)
    [(cell, clock, row)] = cost_provider.iter_events(cost_revision, "execution-costs")
    assert cell.day.isoformat() == row["trading_date"]
    assert clock == datetime.fromisoformat(row["known_at"])
    assert cost_provider.closed_week_before_for_revision(cost_revision) > cell.day
    root = index_daily_fixture(tmp_path)
    pin = admit_receipt_file(root, "receipt.json").record
    assert_parity("ifind_index_daily_bars", root, pin)
    day = date(2023, 12, 11)
    raw = index_constituents.acquire(Client(["600000.SH"]), "000016.SH", day)
    root = tmp_path / "membership"
    pin = index_constituents.publish(raw, root)
    assert_parity("ifind_index_constituents", root, pin)


def test_member_positions_pin(tmp_path):
    raw, receipt = capture("1001", 1)
    path = tmp_path / "member.json"
    path.write_bytes(raw)
    path.with_suffix(".meta").write_text(json.dumps(receipt))
    root = tmp_path / "positions"
    record = publish_series([path], {MEMBER_DAY: "IH2603"}, "a" * 64, root)
    assert_parity("ifind_member_positions", root, record)


def test_authority_preserves_metadata_only_coverage(tmp_path):
    pin = publish_index_bars(historical_index_bars(), tmp_path / "index")
    root = tmp_path / "authority"
    record = publish_contract_authority([pin], [historical_index_bars().trade_date], root)
    revision = assert_parity("ifind_contract_authority", root, record)
    assert (
        list(
            legacy_registration("ifind_contract_authority").provider.iter_events(
                revision, "contract-authority"
            )
        )
        == []
    )


def test_contract_day_empty_callback(tmp_path):
    source, _ = catalog_fixture(
        tmp_path,
        rows=[],
        completeness=[
            {
                "day": "2026-12-11",
                "product": "CFFEX.IM",
                "known_at": datetime(2026, 12, 11, 10, tzinfo=UTC).isoformat(),
            }
        ],
    )
    root = tmp_path / "empty"
    pin = publish_empty_contract_day(source, root)
    revision = assert_parity("ifind_contract_day", root, pin)
    cell = CoverageCell("contract-day", date(2026, 12, 11), "IM")
    registration = legacy_registration("ifind_contract_day")
    assert registration.provider.covered_empty(revision) == frozenset({cell})


def test_pin_container_requires_independent_hash_before_adapter(tmp_path):
    from joseph_dal.exceptions import RevisionVerificationError

    from joseph_dal_ifind.revision import SamplePins, replay_sample

    root = tmp_path / "sample"
    pins = publish_sample(historical_bars(), root)
    assert replay_sample(root, expected_pins_sha256=pins.sha256()) == historical_bars()
    pin_data = (root / "pins.json").read_bytes()
    decoded = SamplePins.model_validate_json(pin_data, strict=True)
    assert decoded == pins
    assert_parity("ifind_contract_bars", root / "bars", decoded.bars)
    (root / "pins.json").write_bytes(pin_data + b" ")
    with pytest.raises(RevisionVerificationError, match="pins SHA-256"):
        replay_sample(root, expected_pins_sha256=pins.sha256())


def test_legacy_empty_host_proof(tmp_path):
    from joseph_dal.batch import _BatchSource
    from joseph_dal.preflight import SourceSpec, preflight

    catalog, _ = catalog_fixture(
        tmp_path,
        rows=[],
        completeness=[
            {
                "day": "2026-12-11",
                "product": "CFFEX.IM",
                "known_at": datetime(2026, 12, 11, 10, tzinfo=UTC).isoformat(),
            }
        ],
    )
    root = tmp_path / "empty"
    pin = publish_empty_contract_day(catalog, root)
    revision = admit_receipt_file(root, "receipt.json", pin)
    cell = CoverageCell("contract-day", date(2026, 12, 11), "IM")
    registration = legacy_registration("ifind_contract_day")
    source = _BatchSource(
        registration,
        registration.capabilities[cell.capability_id],
        "strict_local",
        tmp_path,
        tmp_path,
    )
    assert source.covered_empty(revision) == frozenset({cell})
    result = preflight(
        {cell}, SourceSpec(source, revisions=(root,)), expected_record=pin, persist_manifest=False
    )
    admitted = result.revisions[0].revision
    assert source.covered_empty(admitted) == frozenset({cell})
    assert (
        list(source.iter_events_scoped(admitted, cell.capability_id, cells=frozenset({cell}))) == []
    )
    assert result.manifest["legacy_adapter"] == {"id": "ifind_contract_day-legacy"}
