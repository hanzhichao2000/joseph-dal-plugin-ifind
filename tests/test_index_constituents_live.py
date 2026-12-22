from datetime import UTC, date, datetime

import pytest
from joseph_api import resolve_auth
from joseph_dal.batch import discover_batch_providers
from joseph_dal.coverage import CoverageCell
from joseph_dal.index_constituents import (
    IndexConstituentCoordinate,
    IndexDirectory,
    IndexMapping,
    read_index_constituents,
)

from joseph_dal_ifind import index_constituents_live as module
from joseph_dal_ifind.client import IfindClient


def _directory():
    return IndexDirectory(
        version="1",
        mappings=(
            IndexMapping(
                index_id="000016.SH",
                issuer="SSE",
                venue="SSE",
                source="ifind-index-constituents",
                code="001005260",
                valid_from=date(2004, 1, 1),
            ),
        ),
    )


def _coordinate(day):
    return IndexConstituentCoordinate(
        index="000016.SH", session=day, cutoff=datetime(2024, 1, 1, tzinfo=UTC)
    )


def _registration():
    return discover_batch_providers([module], explicit={"refresh_token": "fake"})[
        module.LiveIndexConstituentsProvider.provider_id
    ]


def test_cold_authorized_exact_gap_and_offline_pinned_replay(tmp_path, monkeypatch):
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        return {"tables": [{"table": {"p03291_f002": ["600000.SH", "600519.SH"]}}]}

    monkeypatch.setattr(IfindClient, "_query", query)
    day1, day2 = date(2023, 12, 11), date(2023, 12, 12)
    authorized = {CoverageCell("index-constituents", day1, "000016.SH")}
    args = ([_coordinate(day1), _coordinate(day2)], _directory(), _registration())
    cold = read_index_constituents(*args, work_dir=tmp_path / "cold", authorized=authorized)
    assert len(calls) == 1
    assert calls[0][1]["functionpara"]["date"] == "20231211"
    assert [cell.gap for cell in cold.cells] == ["incomplete_membership", "missing"]

    def forbidden(*args, **kwargs):
        raise AssertionError("pinned replay must not activate the provider or transport")

    monkeypatch.setattr(module.LiveIndexConstituentsProvider, "__init__", forbidden)
    monkeypatch.setattr(IfindClient, "_query", forbidden)
    warm = read_index_constituents(*args, work_dir=tmp_path / "warm", pin=cold.pin)
    assert len(calls) == 1
    assert warm.cells == cold.cells
    assert warm.pin == cold.pin


def test_duplicate_dispatch_refused_and_coordinate_validated(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        IfindClient,
        "_query",
        lambda self, endpoint, payload: (
            calls.append(payload) or {"tables": [{"table": {"p03291_f002": ["600000.SH"]}}]}
        ),
    )
    creds = resolve_auth(
        module.LiveIndexConstituentsProvider.auth, explicit={"refresh_token": "fake"}
    )
    provider = module.LiveIndexConstituentsProvider(creds)
    cell = CoverageCell("index-constituents", date(2023, 12, 11), "000016.SH")
    assert len(provider.acquire_index_constituents({cell: "001005260"}, target_dir=tmp_path)) == 1
    with pytest.raises(RuntimeError, match="already dispatched"):
        provider.acquire_index_constituents({cell: "001005260"}, target_dir=tmp_path)
    with pytest.raises(ValueError, match="mismatched"):
        provider.acquire_index_constituents({cell: "001005290"}, target_dir=tmp_path)
    assert len(calls) == 1


def test_uncertain_dispatch_is_not_retried(tmp_path, monkeypatch):
    calls = []

    def uncertain(self, endpoint, payload):
        calls.append(payload)
        raise RuntimeError("source status unknown")

    monkeypatch.setattr(IfindClient, "_query", uncertain)
    creds = resolve_auth(
        module.LiveIndexConstituentsProvider.auth, explicit={"refresh_token": "fake"}
    )
    provider = module.LiveIndexConstituentsProvider(creds)
    cell = CoverageCell("index-constituents", date(2023, 12, 11), "000016.SH")
    with pytest.raises(RuntimeError, match="source status unknown"):
        provider.acquire_index_constituents({cell: "001005260"}, target_dir=tmp_path)
    with pytest.raises(RuntimeError, match="already dispatched"):
        provider.acquire_index_constituents({cell: "001005260"}, target_dir=tmp_path)
    assert len(calls) == 1
