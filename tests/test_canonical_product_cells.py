from datetime import date, datetime

import pytest
from joseph_dal import CoverageCell
from joseph_dal.capability_ids import FUTURE_BAR_MINUTE
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from test_providers import Vendor, discover, ingest_and_stream

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind.client import IfindClient
from joseph_dal_ifind.contract_day import canonical_contract_product
from joseph_dal_ifind.row_fetch import fetch_bars

DAY = date(2026, 12, 4)
CODES = ("IF2612.CFE", "IF2701.CFE")
BINDING = ContractBinding(by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2612", "CFFEX.IF2701")})


def _forbid_transport(monkeypatch):
    monkeypatch.setattr(
        client_module,
        "_post",
        lambda *a, **k: pytest.fail("offline test attempted vendor HTTP transport"),
    )


def test_canonical_minute_product_cell_round_trip(monkeypatch, tmp_path):
    _forbid_transport(monkeypatch)
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    settings = {"ifind_contract_bars": {"historical_database": True}}
    reg = discover("ifind_contract_bars", settings)
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)
    with contract_binding_scope(BINDING):
        result, events = ingest_and_stream(
            reg, FUTURE_BAR_MINUTE, {cell}, tmp_path, expected_events=4
        )
    revision = result.revisions[0].revision
    assert reg.provider.coverage(revision).cells == {cell}
    assert {row["instrument"] for row in events} == {"CFFEX.IF2612", "CFFEX.IF2701"}
    for row in events:
        assert row["subject"] == "CFFEX.IF"
        assert row["product"] == "CFFEX.IF"
        assert row["interval"] == 5
        assert reg.provider.row_spec.cell_key(row) == cell
    codes = [p["codes"] for ep, p in vendor.calls if ep == "high_frequency"]
    assert sorted(codes) == list(CODES)


def test_canonical_contract_product_maps_vendor_codes():
    assert canonical_contract_product("IF2612.CFE", reference_date=DAY) == "CFFEX.IF"
    assert canonical_contract_product("RB2503.SHF", reference_date=DAY) == "SHFE.rb"
    assert canonical_contract_product("AG2506.SHF", reference_date=DAY) == "SHFE.ag"
    assert canonical_contract_product("M2503.DCE", reference_date=DAY) == "DCE.m"
    assert canonical_contract_product("CS2503.DCE", reference_date=DAY) == "DCE.cs"


@pytest.mark.parametrize(
    ("product", "vendor_instrument"),
    [("SHFE.rb", "RB2503.SHF"), ("DCE.m", "M2503.DCE")],
)
@pytest.mark.parametrize("historical_database", [True, False])
def test_commodity_minute_product_batch_cells_refused_by_name_before_credentials(
    monkeypatch, product, vendor_instrument, historical_database
):
    def forbidden(*a, **k):
        pytest.fail("commodity product-batch refusal touched credentials or client")

    monkeypatch.setattr("joseph_api.resolve_auth", forbidden)
    monkeypatch.setattr("joseph_dal_ifind.providers.IfindClient", forbidden)
    monkeypatch.setattr(client_module, "IfindClient", forbidden)
    monkeypatch.setattr(IfindClient, "_query", forbidden)
    monkeypatch.setattr(client_module, "_post", forbidden)

    expected = (
        f"commodity product-batch cell {product} is not yet supported; "
        "use its canonical physical contract cells"
    )
    min_settings = {"ifind_contract_bars": {"historical_database": historical_database}}
    min_cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, product, 5)
    with pytest.raises(ValueError) as min_exc:
        discover("ifind_contract_bars", min_settings).provider.row_spec.fetch(frozenset({min_cell}))
    assert str(min_exc.value) == expected

    from joseph_dal_ifind.contract_day import SHANGHAI

    class FakeClient:
        def _query(self, *a, **k):
            pytest.fail("direct helper refusal queried vendor")

    start = datetime(2026, 12, 4, 9, 30, tzinfo=SHANGHAI)
    end = datetime(2026, 12, 4, 10, 30, tzinfo=SHANGHAI)
    with pytest.raises(ValueError) as direct_min_exc:
        tuple(
            fetch_bars(
                {min_cell},
                client=FakeClient(),
                instruments={min_cell: vendor_instrument},
                intervals={min_cell: (start, end)},
            )
        )
    assert str(direct_min_exc.value) == expected
