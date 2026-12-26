from datetime import date

import pytest
from joseph_dal import CoverageCell, select_preflight
from joseph_dal.capability_ids import FUTURE_BAR_MINUTE
from joseph_dal.contract_binding import ContractBinding
from test_providers import Vendor, discover

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind.client import IfindClient

DAY = date(2026, 12, 4)
BINDING = ContractBinding(by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2612", "CFFEX.IF2701")})


@pytest.mark.parametrize(
    ("provider_id", "capability", "symbol", "interval"),
    [
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "CFFEX.IF", 5),
    ],
)
def test_new_format_revisions_warm_serve_canonical_demand(
    monkeypatch, tmp_path, provider_id, capability, symbol, interval
):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(
        client_module,
        "_post",
        lambda *a, **k: pytest.fail("offline warm test attempted vendor HTTP"),
    )
    settings = {provider_id: {"historical_database": True}}
    reg = discover(provider_id, settings)
    cell = CoverageCell(capability, DAY, symbol, interval)
    cache_dir = tmp_path / "cache"

    first = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg},
        work_dir=tmp_path / "first-work",
        cache_dir=cache_dir,
        persist_manifest=False,
        contract_binding=BINDING,
    )[1]
    assert first.manifest["status"] == "success"
    assert vendor.calls
    after_first = len(vendor.calls)

    monkeypatch.setattr(
        IfindClient,
        "_query",
        lambda *a, **k: pytest.fail("warm local_first run contacted vendor"),
    )
    second = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg},
        work_dir=tmp_path / "second-work",
        cache_dir=cache_dir,
        persist_manifest=False,
        contract_binding=BINDING,
    )[1]
    assert after_first > 0
    assert second.manifest["status"] == "success"
    assert [rev.revision.record.revision_id for rev in second.revisions] == [
        rev.revision.record.revision_id for rev in first.revisions
    ]
    rows = [
        row
        for rev in second.revisions
        for _, _, row in reg.provider.iter_events(rev.revision, capability)
    ]
    assert rows
    for row in rows:
        assert row["subject"] == "CFFEX.IF"
        assert reg.provider.row_spec.cell_key(row) == cell
