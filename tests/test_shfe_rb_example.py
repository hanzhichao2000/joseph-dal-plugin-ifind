"""Offline SHFE.rb small-window example with recorded synthetic fixtures."""

from datetime import date, timedelta
from pathlib import Path

import pytest
from joseph_dal import CoverageCell, select_preflight
from joseph_dal.capability_ids import FUTURE_BAR
from joseph_dal.contract_binding import ContractBinding
from joseph_dal.exceptions import DalHostError
from joseph_dal.preflight import GapError
from test_commodity_offline import FIELDS
from test_providers import discover

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind.client import IfindClient

DAY1 = date(2026, 12, 3)
DAY2 = date(2026, 12, 4)
CONTRACTS = ("SHFE.rb2610", "SHFE.rb2701")
CELL1 = CoverageCell(FUTURE_BAR, DAY1, "SHFE.rb")
CELL2 = CoverageCell(FUTURE_BAR, DAY2, "SHFE.rb")
BINDING = ContractBinding(
    by_product_day={("SHFE.rb", DAY1): CONTRACTS, ("SHFE.rb", DAY2): CONTRACTS}
)


class Calls(list):
    missing: set


@pytest.fixture
def calls(monkeypatch):
    recorded = Calls()

    def query(self, endpoint, payload):
        recorded.append((payload["codes"], payload["startdate"]))
        codes = payload["codes"].split(",")
        start = date.fromisoformat(payload["startdate"])
        end = date.fromisoformat(payload["enddate"])
        days = []
        current = start
        while current <= end:
            days.append(current)
            current += timedelta(days=1)
        tables = []
        for code in codes:
            missing_fields = code in missing
            columns = {name: [] for name in FIELDS}
            for day in days:
                row = (
                    {**FIELDS, "amount": [None], "settlement": [None]} if missing_fields else FIELDS
                )
                for name in FIELDS:
                    columns[name].append(row[name][0])
            tables.append(
                {
                    "thscode": code,
                    "time": [day.isoformat() for day in days],
                    "table": columns,
                }
            )
        return {"tables": tables}

    missing = set()
    recorded.missing = missing
    monkeypatch.setattr(IfindClient, "_query", query)
    return recorded


def read_rows(reg, result):
    return [
        row
        for rev in result.revisions
        for _, _, row in reg.provider.iter_events(rev.revision, FUTURE_BAR)
    ]


def admit(tmp_path, cells, name, *, binding=BINDING, cache=True, **kwargs):
    reg = discover("ifind_contract_day", {"ifind_contract_day": {}})
    _, result = select_preflight(
        frozenset(cells),
        ["ifind_contract_day"],
        {"ifind_contract_day": reg},
        work_dir=tmp_path / name,
        cache_dir=tmp_path / "cache" if cache else None,
        contract_binding=binding,
        **kwargs,
    )
    return reg, result


def test_cold_then_warm_then_partial(calls, tmp_path):
    reg, cold = admit(tmp_path, {CELL1}, "cold")
    rows = read_rows(reg, cold)
    assert sorted(r["symbol"] for r in rows) == list(CONTRACTS)
    assert all(r["product"] == "SHFE.rb" and r["subject"] == "SHFE.rb" for r in rows)
    assert {reg.provider.row_spec.cell_key(r) for r in rows} == {CELL1}
    assert sorted(calls) == [("RB2610.SHF,RB2701.SHF", "2026-12-03")]

    calls.clear()
    _, warm = admit(tmp_path, {CELL1}, "warm")
    assert calls == []
    assert warm.revisions[0].revision.record == cold.revisions[0].revision.record

    reg, partial = admit(tmp_path, {CELL1, CELL2}, "partial")
    assert sorted(calls) == [("RB2610.SHF,RB2701.SHF", "2026-12-04")]
    assert len(read_rows(reg, partial)) == 4


def test_conflicting_binding_fails_before_any_vendor_call(calls, tmp_path):
    foreign = ContractBinding(by_product_day={("SHFE.rb", DAY1): ("SHFE.rb2610", "CFFEX.IF2612")})
    with pytest.raises(DalHostError, match="failed acquisition"):
        admit(tmp_path, {CELL1}, "conflict", binding=foreign)
    assert calls == []


def test_still_missing_after_fill_fails_closed_without_plugin_recovery(calls, tmp_path):
    calls.missing.add("RB2701.SHF")
    with pytest.raises(GapError) as exc:
        admit(tmp_path, {CELL1}, "missing")
    assert exc.value.gaps == {CELL1}
    contracts = [code for code, _ in calls]
    assert contracts.count("RB2610.SHF") == contracts.count("RB2701.SHF")


def test_offline_strict_local_reads_pinned_revision_without_vendor_calls(
    calls, tmp_path, monkeypatch
):
    _, cold = admit(tmp_path, {CELL1}, "cold")
    root = Path(cold.revisions[0].revision._root)
    calls.clear()

    def forbid(*a, **k):
        pytest.fail("offline read reached the vendor transport")

    monkeypatch.setattr(IfindClient, "_query", forbid)
    monkeypatch.setattr(client_module, "_post", forbid)
    reg, offline = admit(
        tmp_path, {CELL1}, "offline", cache=False, read_policy="strict_local", revisions=(root,)
    )
    rows = read_rows(reg, offline)
    assert sorted(r["symbol"] for r in rows) == list(CONTRACTS)
    assert calls == []
