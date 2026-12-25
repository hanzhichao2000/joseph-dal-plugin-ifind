from datetime import UTC, date, datetime

import pytest
from joseph_dal import CoverageCell, select_preflight
from joseph_dal.capability_ids import (
    FUTURE_BAR,
    FUTURE_BAR_MINUTE,
    FUTURE_CONTRACT_CATALOG,
)
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from test_providers import Vendor, discover, ingest_and_stream, make_enumeration

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind.catalog import CatalogRow
from joseph_dal_ifind.client import IfindClient, SectorCatalogSample
from joseph_dal_ifind.contract_day import canonical_contract_product
from joseph_dal_ifind.row_fetch import _cell_key as row_fetch_cell_key
from joseph_dal_ifind.row_fetch import fetch_bars, fetch_contract_day

DAY = date(2026, 12, 4)
CODES = ("IF2612.CFE", "IF2701.CFE")
BINDING = ContractBinding(by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2612", "CFFEX.IF2701")})


def _forbid_transport(monkeypatch):
    monkeypatch.setattr(
        client_module,
        "_post",
        lambda *a, **k: pytest.fail("offline test attempted vendor HTTP transport"),
    )


def test_canonical_daily_product_cell_round_trip(monkeypatch, tmp_path):
    _forbid_transport(monkeypatch)
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    settings = {"ifind_contract_day": {"historical_database": True}}
    reg = discover("ifind_contract_day", settings)
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    with contract_binding_scope(BINDING):
        result, events = ingest_and_stream(reg, FUTURE_BAR, {cell}, tmp_path, expected_events=2)
    revision = result.revisions[0].revision
    assert reg.provider.coverage(revision).cells == {cell}
    assert {row["symbol"] for row in events} == {"CFFEX.IF2612", "CFFEX.IF2701"}
    for row in events:
        assert row["product"] == "CFFEX.IF"
        assert row["subject"] == "CFFEX.IF"
        assert reg.provider.row_spec.cell_key(row) == cell
    assert all("CFFEX." not in str(p.get("codes", "")) for _, p in vendor.calls)


def test_physical_cell_keeps_physical_key_and_canonical_product(monkeypatch, tmp_path):
    _forbid_transport(monkeypatch)
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    settings = {"ifind_contract_day": {"historical_database": True}}
    reg = discover("ifind_contract_day", settings)
    physical_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612")
    product_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    _, events = ingest_and_stream(reg, FUTURE_BAR, {physical_cell}, tmp_path, expected_events=1)
    (row,) = events
    assert row["symbol"] == "CFFEX.IF2612"
    assert row["product"] == "CFFEX.IF"
    assert "subject" not in row
    assert reg.provider.row_spec.cell_key(row) == physical_cell
    assert reg.provider.row_spec.cell_key(row) != product_cell

    register_fetch_spec = row_fetch_cell_key(FUTURE_BAR)
    assert register_fetch_spec(row) == physical_cell
    assert register_fetch_spec({**row, "subject": "CFFEX.IF"}) == product_cell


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


def test_canonical_catalog_cell_round_trip(monkeypatch, tmp_path):
    _forbid_transport(monkeypatch)
    monkeypatch.setattr(IfindClient, "_query", Vendor().query)
    monkeypatch.setattr(
        IfindClient,
        "_fetch_exchange_enumeration",
        lambda self, day, product: make_enumeration(
            day, product, list(CODES) if product == "CFFEX.IF" else []
        ),
    )
    reg = discover(
        "ifind_contract_catalog", {"ifind_contract_catalog": {"trusted_cffex_http": True}}
    )
    cell = CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.IF")
    result, events = ingest_and_stream(
        reg, FUTURE_CONTRACT_CATALOG, {cell}, tmp_path, expected_events=2
    )
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    assert {row["symbol"] for row in events} == {"CFFEX.IF2612", "CFFEX.IF2701"}
    for row in events:
        assert row["product"] == "CFFEX.IF"
        assert reg.provider.row_spec.cell_key(row) == cell


@pytest.mark.parametrize(
    ("product", "code", "canonical_symbol"),
    [("SHFE.rb", "RB2503.SHF", "SHFE.rb2503"), ("DCE.m", "M2503.DCE", "DCE.m2503")],
)
def test_commodity_canonical_catalog_and_physical_product_identity(
    monkeypatch, tmp_path, product, code, canonical_symbol
):
    _forbid_transport(monkeypatch)
    clock = datetime(2026, 12, 4, 9, tzinfo=UTC)
    sample = SectorCatalogSample(
        rows=(
            CatalogRow(
                day=DAY,
                symbol=code,
                product=product,
                listing_date=date(2025, 1, 2),
                maturity_date=date(2027, 3, 1),
                known_at=clock,
                field_known_at={
                    name: clock for name in ("symbol", "product", "listing_date", "maturity_date")
                },
            ),
        ),
        excluded=(),
    )
    seen = []

    def fake_sector(self, day, requested_product):
        seen.append((day, requested_product))
        return sample

    monkeypatch.setattr(IfindClient, "fetch_sector_catalog", fake_sector)
    settings = {
        "ifind_contract_catalog": {
            "source": "ifind_sector",
            "historical_database": False,
        }
    }
    reg = discover("ifind_contract_catalog", settings)
    cell = CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, product)
    result, rows = ingest_and_stream(reg, FUTURE_CONTRACT_CATALOG, {cell}, tmp_path / "cat")
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    assert seen == [(DAY, product)]
    assert rows[0]["product"] == product
    assert rows[0]["symbol"] == canonical_symbol
    assert reg.provider.row_spec.cell_key(rows[0]) == cell


def test_canonical_contract_product_maps_vendor_codes():
    assert canonical_contract_product("IF2612.CFE", reference_date=DAY) == "CFFEX.IF"
    assert canonical_contract_product("RB2503.SHF", reference_date=DAY) == "SHFE.rb"
    assert canonical_contract_product("AG2506.SHF", reference_date=DAY) == "SHFE.ag"
    assert canonical_contract_product("M2503.DCE", reference_date=DAY) == "DCE.m"
    assert canonical_contract_product("CS2503.DCE", reference_date=DAY) == "DCE.cs"


def test_memory_only_canonical_product_demand(monkeypatch, tmp_path):
    _forbid_transport(monkeypatch)
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    reg = discover(
        "ifind_contract_day",
        {"ifind_contract_day": {"historical_database": True}},
    )
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    _, result = select_preflight(
        {cell},
        ["ifind_contract_day"],
        {"ifind_contract_day": reg},
        work_dir=tmp_path / "memory-work",
        provider_settings={"ifind_contract_day": {"cache": False}},
        persist_manifest=False,
        contract_binding=BINDING,
    )
    assert result.manifest["mode"] == "memory"
    rows = [row for _, row in result.events()]
    assert len(rows) == 2
    assert all(r["product"] == "CFFEX.IF" and r["subject"] == "CFFEX.IF" for r in rows)


@pytest.mark.parametrize(
    ("product", "vendor_instrument"),
    [("SHFE.rb", "RB2503.SHF"), ("DCE.m", "M2503.DCE")],
)
@pytest.mark.parametrize("historical_database", [True, False])
def test_commodity_product_batch_cells_refused_by_name_before_credentials(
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
    day_settings = {"ifind_contract_day": {"historical_database": historical_database}}
    min_settings = {"ifind_contract_bars": {"historical_database": historical_database}}
    day_cell = CoverageCell(FUTURE_BAR, DAY, product)
    with pytest.raises(ValueError) as day_exc:
        discover("ifind_contract_day", day_settings).provider.row_spec.fetch(frozenset({day_cell}))
    assert str(day_exc.value) == expected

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
    with pytest.raises(ValueError) as direct_day_exc:
        tuple(
            fetch_contract_day(
                {day_cell},
                client=FakeClient(),
                contracts_by_cell={day_cell: (vendor_instrument,)},
            )
        )
    assert str(direct_day_exc.value) == expected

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
