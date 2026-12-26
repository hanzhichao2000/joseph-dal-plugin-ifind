import hashlib
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from joseph_dal import CoverageCell, select_preflight
from joseph_dal.capability_ids import FUTURE_BAR_MINUTE
from joseph_dal.contract_binding import ContractBinding
from joseph_dal.row_registration import register_row_provider
from joseph_dal.schemas import default_registry
from test_providers import Vendor, discover

from joseph_dal_ifind.client import IfindClient
from joseph_dal_ifind.row_fetch import fetch_bars

DAY = date(2026, 12, 4)
CODES = ["IF2612.CFE", "IF2701.CFE"]
MINUTE_SETTINGS = {"ifind_contract_bars": {"historical_database": True}}
PRODUCT_BINDING = ContractBinding(
    by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2612", "CFFEX.IF2701")}
)
LEGACY_MINUTE_SOURCE = (
    "ifind_contract_bars:315c9683ad18c03fa42f2ef40885209ddd08600189cc7c9c31ecf883f3e47a88"
)


def publish_legacy_minute(monkeypatch, tmp_path, cache_dir):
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


def test_local_first_never_covers_legacy_minute_revisions(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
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
