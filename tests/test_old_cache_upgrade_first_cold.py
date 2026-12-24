from datetime import date

from joseph_dal import CoverageCell, select_preflight
from joseph_dal.capability_ids import FUTURE_BAR
from test_legacy_cache_not_merged import (
    DAY_SETTINGS,
    LEGACY_DAY_SOURCE,
    PRODUCT_BINDING,
    publish_legacy_day,
    tree_digests,
)
from test_providers import Vendor, discover

from joseph_dal_ifind.client import IfindClient

DAY = date(2026, 12, 4)


def test_legacy_only_cache_fetches_fresh_under_new_identity(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
    legacy_root, _ = publish_legacy_day(monkeypatch, tmp_path, cache_dir)
    before = tree_digests(legacy_root)

    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    new_reg = discover("ifind_contract_day", DAY_SETTINGS)
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")

    cold = select_preflight(
        {cell},
        ["ifind_contract_day"],
        {"ifind_contract_day": new_reg},
        work_dir=tmp_path / "cold-work",
        cache_dir=cache_dir,
        persist_manifest=False,
        contract_binding=PRODUCT_BINDING,
    )[1]
    assert cold.manifest["status"] == "success"
    assert vendor.calls, "legacy-only cache must not satisfy the canonical demand"
    assert {rev.revision.record.source for rev in cold.revisions} == {
        new_reg.provider.row_spec.source
    }
    assert new_reg.provider.row_spec.source != LEGACY_DAY_SOURCE
    rows = [
        row
        for rev in cold.revisions
        for _, _, row in new_reg.provider.iter_events(rev.revision, FUTURE_BAR)
    ]
    assert len(rows) == 2
    assert all(r["product"] == "CFFEX.IF" and r["subject"] == "CFFEX.IF" for r in rows)
    assert tree_digests(legacy_root) == before

    call_count = len(vendor.calls)
    warm = select_preflight(
        {cell},
        ["ifind_contract_day"],
        {"ifind_contract_day": new_reg},
        work_dir=tmp_path / "warm-work",
        cache_dir=cache_dir,
        persist_manifest=False,
        contract_binding=PRODUCT_BINDING,
    )[1]
    assert warm.manifest["status"] == "success"
    assert len(vendor.calls) == call_count
    assert {rev.revision.record.revision_id for rev in warm.revisions} == {
        rev.revision.record.revision_id for rev in cold.revisions
    }
    assert tree_digests(legacy_root) == before
