import ast
import copy
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from joseph_dal import discover_batch_providers, select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.exceptions import ProviderDiscoveryError, RevisionVerificationError
from joseph_dal.preflight import GapError
from joseph_dal.verify import admit_receipt_file

import joseph_dal_ifind.capabilities as capabilities_module
from joseph_dal_ifind.capabilities import (
    ContractCatalogProvider,
    ContractObservationProvider,
    publish_observation,
)
from joseph_dal_ifind.contract_day import DAY_FIELDS, ContractDayRow, ContractDaySample, FieldSource
from joseph_dal_ifind.revision import publish_contract_day

DAY = date(2026, 12, 4)
CLOCK = datetime(2026, 12, 4, 8, tzinfo=UTC)


def sample(clock=CLOCK, volume=0):
    values = dict.fromkeys(DAY_FIELDS)
    values.update(close=10, volume=volume, open_interest=0)
    present = {key for key, value in values.items() if value is not None}
    row = ContractDayRow(
        day=DAY,
        product="IF",
        symbol="IF2612.CFE",
        **values,
        availability={key: clock if key in present else None for key in DAY_FIELDS},
        provenance={
            key: FieldSource(endpoint="synthetic", source_field=key, unit="synthetic")
            for key in present
        },
        missing={key: "missing" for key in DAY_FIELDS if key not in present},
    )
    return ContractDaySample(trade_date=DAY, contract=row.symbol, rows=(row,))


def admitted(tmp_path, value):
    root = tmp_path / "source"
    pins = publish_contract_day(value, root)
    return admit_receipt_file(root / "contract-day", "receipt.json", pins.contract_day)


def batch_registrations():
    classes = (ContractCatalogProvider, ContractObservationProvider)
    return discover_batch_providers(
        [capabilities_module],
        provider_ids={provider.provider_id for provider in classes},
        trusted_local_providers={provider.provider_id: provider for provider in classes},
    )


def publish_observation_revision(tmp_path, value, name="out"):
    source = admitted(tmp_path, value)
    record = publish_observation(source, tmp_path / name)
    return tmp_path / name, record


def select_observation(tmp_path, root, cell, **kwargs):
    return select_preflight(
        [cell],
        ["ifind_contract_observation"],
        batch_registrations(),
        work_dir=tmp_path / "work",
        revisions=(root,),
        **kwargs,
    )


def test_observation_receipt_roundtrip_and_zero(tmp_path):
    record = publish_observation(admitted(tmp_path, sample()), tmp_path / "out")
    revision = admit_receipt_file(tmp_path / "out", "receipt.json", record)
    cell = CoverageCell("contract-observation", DAY, "IF2612.CFE")
    assert ContractObservationProvider.coverage(revision).cells == {cell}
    _, clock, row = next(ContractObservationProvider.iter_events(revision, "contract-observation"))
    assert clock == CLOCK
    assert row["volume"]["value"] == 0
    assert row["open_interest"]["value"] == 0
    assert row["volume"]["known_at"] == CLOCK
    assert row["open_interest"]["known_at"] == CLOCK


def test_unknown_clock_fails_closed(tmp_path):
    with pytest.raises(ValueError, match="visibility"):
        publish_observation(admitted(tmp_path, sample(clock=None)), tmp_path / "out")


def test_tampered_revision_rejected(tmp_path):
    source = admitted(tmp_path, sample())
    record = publish_observation(source, tmp_path / "out")
    (tmp_path / "out" / "coverage.json").write_text("{}")
    with pytest.raises(RevisionVerificationError):
        admit_receipt_file(tmp_path / "out", "receipt.json", record)


def test_batch_discovery_registers_file_only_capabilities():
    providers = discover_batch_providers(
        [capabilities_module],
        provider_ids=set(capabilities_module.DAL_PROVIDERS) - {"ifind_execution_costs"},
    )

    assert set(providers) == {
        "ifind_contract_authority",
        "ifind_calendar",
        "ifind_contract_bars",
        "ifind_index_bars",
        "ifind_contract_day",
        "ifind_contract_catalog",
        "ifind_contract_observation",
    }
    assert all(provider.transports == ("file",) for provider in providers.values())


def test_select_preflight_admits_observation_without_live_activation(tmp_path):
    root, _ = publish_observation_revision(tmp_path, sample())
    cell = CoverageCell("contract-observation", DAY, "IF2612.CFE")

    provider_id, result = select_observation(tmp_path, root, cell)

    assert provider_id == "ifind_contract_observation"
    assert result.manifest["status"] == "success"
    assert result.manifest["strict_local_zero_host_live"] is True
    assert result.manifest["host_counters"]["constructor_attempts"] == 0
    assert result.manifest["host_counters"]["dispatch_attempts"] == 0


def test_select_preflight_rejects_coverage_gap(tmp_path):
    root, _ = publish_observation_revision(tmp_path, sample())
    cell = CoverageCell("contract-observation", date(2026, 12, 5), "IF2612.CFE")

    with pytest.raises(GapError, match="uncovered cells"):
        select_observation(tmp_path, root, cell)


def test_select_preflight_rejects_foreign_source(tmp_path):
    root, record = publish_observation_revision(tmp_path, sample())
    foreign = record.model_copy(
        update={
            "source": "tsl",
            "content_digest": record.compute_content_digest(
                record.capability_id, record.schema_version, "tsl", record.files
            ),
        }
    )
    (root / "receipt.json").write_text(foreign.to_json())
    cell = CoverageCell("contract-observation", DAY, "IF2612.CFE")

    with pytest.raises(ValueError, match="identity|source|incompatible"):
        select_observation(tmp_path, root, cell)


def test_select_preflight_rejects_replaced_revision(tmp_path):
    root, _ = publish_observation_revision(tmp_path / "original", sample())
    cell = CoverageCell("contract-observation", DAY, "IF2612.CFE")
    _, result = select_observation(tmp_path / "select", root, cell)
    replacement, _ = publish_observation_revision(tmp_path / "replacement", sample(volume=1))
    manifest = copy.deepcopy(result.manifest)
    manifest["revisions"][0]["root"] = str(replacement)

    with pytest.raises(RevisionVerificationError):
        select_preflight(
            [cell],
            ["ifind_contract_observation"],
            batch_registrations(),
            work_dir=tmp_path / "replay-work",
            manifest=manifest,
        )


def test_offline_providers_have_no_live_or_storage_contract():
    tree = ast.parse(Path(capabilities_module.__file__).read_text())
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imported.update(
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    )
    assert imported.isdisjoint({"client", "joseph_dal_ifind.client", "iFinDPy"})
    for provider in (ContractCatalogProvider, ContractObservationProvider):
        assert not hasattr(provider, "auth")
        assert not hasattr(provider, "offline_declarations")
        instance = provider()
        with pytest.raises(NotImplementedError, match="published-only"):
            instance.export("contract-observation", None, None)


def test_discovery_rejects_storage_declaration_before_activation(monkeypatch):
    class StorageProvider(ContractObservationProvider):
        provider_id = "ifind_storage"
        storage_location_required = True

    monkeypatch.setattr(capabilities_module, "DAL_PROVIDERS", {"ifind_storage": StorageProvider})

    with pytest.raises(ProviderDiscoveryError, match="storage declaration"):
        discover_batch_providers([capabilities_module])


def test_foreign_source_rejected(tmp_path):
    source = admitted(tmp_path, sample())
    source.record = source.record.model_copy(update={"source": "tsl"})
    with pytest.raises(ValueError, match="source"):
        publish_observation(source, tmp_path / "out")
