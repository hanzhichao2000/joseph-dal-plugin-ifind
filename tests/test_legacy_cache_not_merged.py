import hashlib
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from joseph_dal import CoverageCell, select_preflight
from joseph_dal.batch import _BatchSource
from joseph_dal.capability_ids import FUTURE_BAR, FUTURE_BAR_MINUTE
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from joseph_dal.preflight import SourceSpec, preflight
from joseph_dal.row_registration import register_row_provider
from joseph_dal.schemas import default_registry
from test_providers import Vendor, discover

from joseph_dal_ifind.client import IfindClient
from joseph_dal_ifind.row_fetch import fetch_bars, fetch_contract_day

DAY = date(2026, 12, 4)
CODES = ["IF2612.CFE", "IF2701.CFE"]
DAY_SETTINGS = {"ifind_contract_day": {"historical_database": True}}
MINUTE_SETTINGS = {"ifind_contract_bars": {"historical_database": True}}
PRODUCT_BINDING = ContractBinding(
    by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2612", "CFFEX.IF2701")}
)
LEGACY_DAY_SOURCE = (
    "ifind_contract_day:5fb8b5f9096f48271efcc9967451e7d1d2113ddaf9ad4f9df9a30ac74d0cafed"
)
LEGACY_MINUTE_SOURCE = (
    "ifind_contract_bars:315c9683ad18c03fa42f2ef40885209ddd08600189cc7c9c31ecf883f3e47a88"
)


def _day_stamp(row):
    value = row["day"]
    if isinstance(value, datetime):
        return value.date()
    return date.fromisoformat(value) if isinstance(value, str) else value


def publish_legacy_day(monkeypatch, tmp_path, cache_dir, *, physical=False):
    monkeypatch.setattr(IfindClient, "_query", Vendor().query)
    new_reg = discover("ifind_contract_day", DAY_SETTINGS)
    spec = new_reg.provider.row_spec
    assert spec.source != LEGACY_DAY_SOURCE
    source_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612" if physical else "CFFEX.IF")
    contracts = {"CFFEX.IF": tuple(CODES), "CFFEX.IF2612": (CODES[0],)}
    canonical_rows = list(
        fetch_contract_day(
            {source_cell},
            client=IfindClient("fake"),
            contracts_by_cell={source_cell: contracts[source_cell.symbol]},
            historical_database=True,
        )
    )
    if physical:
        legacy_rows = [
            {k: v for k, v in r.items() if k != "subject"} | {"product": "IF"}
            for r in canonical_rows
        ]
        legacy_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612")
    else:
        legacy_rows = [{**r, "product": "IF", "subject": "IF"} for r in canonical_rows]
        legacy_cell = CoverageCell(FUTURE_BAR, DAY, "IF")

    def legacy_cell_key(row):
        return CoverageCell(FUTURE_BAR, _day_stamp(row), legacy_cell.symbol)

    legacy_spec = replace(
        spec,
        source_identity=LEGACY_DAY_SOURCE,
        fetch=lambda cells: [row for row in legacy_rows if legacy_cell_key(row) in set(cells)],
        cell_key=legacy_cell_key,
    )
    legacy_reg = register_row_provider(legacy_spec, registry=default_registry())
    result = select_preflight(
        {legacy_cell},
        ["ifind_contract_day"],
        {"ifind_contract_day": legacy_reg},
        work_dir=tmp_path / f"legacy-work-{legacy_cell.symbol}",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    legacy_root = result.revisions[0].revision._root
    assert legacy_root is not None
    return Path(legacy_root), new_reg


def publish_legacy_minute(monkeypatch, tmp_path, cache_dir):
    from datetime import datetime

    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    new_reg = discover("ifind_contract_bars", MINUTE_SETTINGS)
    spec = new_reg.provider.row_spec
    assert spec.source != LEGACY_MINUTE_SOURCE
    canonical_cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)
    canonical_rows = list(
        fetch_bars(
            {canonical_cell},
            client=IfindClient("fake"),
            instruments={canonical_cell: CODES[0]},
            intervals={
                canonical_cell: (
                    datetime(2026, 12, 4, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
                    datetime(2026, 12, 4, 15, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
                )
            },
            historical_database=True,
        )
    )
    legacy_rows = [{**r, "subject": "IF"} for r in canonical_rows]
    legacy_cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "IF", 5)

    def legacy_cell_key(row):
        return CoverageCell(FUTURE_BAR_MINUTE, DAY, "IF", row["interval"])

    legacy_spec = replace(
        spec,
        source_identity=LEGACY_MINUTE_SOURCE,
        fetch=lambda cells: [row for row in legacy_rows if legacy_cell_key(row) in set(cells)],
        cell_key=legacy_cell_key,
    )
    legacy_reg = register_row_provider(legacy_spec, registry=default_registry())
    result = select_preflight(
        {legacy_cell},
        ["ifind_contract_bars"],
        {"ifind_contract_bars": legacy_reg},
        work_dir=tmp_path / "legacy-minute-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    return Path(result.revisions[0].revision._root), new_reg


def tree_digests(root: Path):
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name not in (".dal-access", ".dal-verified")
    }


def _read_all(reg, capability, result):
    rows = []
    for rev in result.revisions:
        for _, _, row in reg.provider.iter_events(rev.revision, capability):
            rows.append(row)
    return rows


def test_local_first_never_covers_or_merges_legacy_product_revision(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
    legacy_root, new_reg = publish_legacy_day(monkeypatch, tmp_path, cache_dir)
    before = tree_digests(legacy_root)

    canonical_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    result = select_preflight(
        {canonical_cell},
        ["ifind_contract_day"],
        {"ifind_contract_day": new_reg},
        work_dir=tmp_path / "canonical-work",
        cache_dir=cache_dir,
        persist_manifest=False,
        contract_binding=PRODUCT_BINDING,
    )[1]
    rows = _read_all(new_reg, FUTURE_BAR, result)
    assert rows and all(r["product"] == "CFFEX.IF" and r["subject"] == "CFFEX.IF" for r in rows)
    sources = {rev.revision.record.source for rev in result.revisions}
    assert sources == {new_reg.provider.row_spec.source}
    assert LEGACY_DAY_SOURCE not in sources
    assert all(rev.revision._root != legacy_root for rev in result.revisions)
    assert tree_digests(legacy_root) == before


def test_local_first_never_covers_legacy_physical_or_minute_revisions(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
    legacy_physical_root, new_day_reg = publish_legacy_day(
        monkeypatch, tmp_path, cache_dir, physical=True
    )
    before_physical = tree_digests(legacy_physical_root)
    physical_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612")
    day_result = select_preflight(
        {physical_cell},
        ["ifind_contract_day"],
        {"ifind_contract_day": new_day_reg},
        work_dir=tmp_path / "physical-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    physical_rows = _read_all(new_day_reg, FUTURE_BAR, day_result)
    assert len(physical_rows) == 1 and physical_rows[0]["product"] == "CFFEX.IF"
    assert all(rev.revision._root != legacy_physical_root for rev in day_result.revisions)
    assert tree_digests(legacy_physical_root) == before_physical

    legacy_min_root, new_min_reg = publish_legacy_minute(monkeypatch, tmp_path, cache_dir)
    before_min = tree_digests(legacy_min_root)
    min_cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)
    min_result = select_preflight(
        {min_cell},
        ["ifind_contract_bars"],
        {"ifind_contract_bars": new_min_reg},
        work_dir=tmp_path / "minute-work",
        cache_dir=cache_dir,
        persist_manifest=False,
        contract_binding=PRODUCT_BINDING,
    )[1]
    min_rows = _read_all(new_min_reg, FUTURE_BAR_MINUTE, min_result)
    assert min_rows and all(r["subject"] == "CFFEX.IF" for r in min_rows)
    assert all(rev.revision._root != legacy_min_root for rev in min_result.revisions)
    assert tree_digests(legacy_min_root) == before_min


def test_explicit_legacy_pin_not_read_under_new_identity(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
    legacy_root, new_reg = publish_legacy_day(monkeypatch, tmp_path, cache_dir)
    before = tree_digests(legacy_root)
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    source = _BatchSource(
        new_reg,
        new_reg.capabilities[FUTURE_BAR],
        "strict_local",
        tmp_path / "pinned-work",
        tmp_path / "pinned-target",
        on_gap="reject",
    )
    with contract_binding_scope(PRODUCT_BINDING), pytest.raises(ValueError):
        preflight(
            {cell},
            SourceSpec(source, revisions=(legacy_root,)),
            persist_manifest=False,
        )
    assert tree_digests(legacy_root) == before
