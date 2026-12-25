"""Exchange conventions come from joseph-api; the plugin owns only the iFinD suffix table,
the product allowlist and the verified sector blocks (iFinD #43)."""

from datetime import date

import pytest
from joseph_api.enums import Exchange
from joseph_api.instruments import normalize_exchange_symbol
from joseph_dal.capability_ids import FUTURE_BAR, FUTURE_CONTRACT_CATALOG
from joseph_dal.coverage import CoverageCell

from joseph_dal_ifind.catalog import SECTOR_BLOCKS, sector_contract_code
from joseph_dal_ifind.client import IfindClient, IfindError
from joseph_dal_ifind.contract_day import (
    canonical_contract_product,
    canonical_physical_symbol,
    contract_product,
    vendor_contract_from_canonical,
)
from joseph_dal_ifind.model import SUFFIX_EXCHANGE
from joseph_dal_ifind.row_fetch import fetch_catalog_result, fetch_contract_day

DAY = date(2026, 12, 4)
VERIFIED_BLOCKS = {
    "CZCE.MA": "091003008",
    "CZCE.TA": "091003005",
    "DCE.i": "091001011",
    "DCE.p": "091001007",
    "DCE.y": "091001009",
    "SHFE.al": "091002001",
    "SHFE.au": "091002024",
    "SHFE.cu": "091002003",
    "SHFE.zn": "091002009",
}


def test_verified_blocks_are_registered():
    assert {product: SECTOR_BLOCKS[product] for product in VERIFIED_BLOCKS} == VERIFIED_BLOCKS
    assert set(SUFFIX_EXCHANGE) == {"CFE", "SHF", "DCE", "CZC", "INE"}


@pytest.mark.parametrize(
    ("vendor", "canonical", "product"),
    [
        ("MA707.CZC", "CZCE.MA2707", "CZCE.MA"),
        ("TA701.CZC", "CZCE.TA2701", "CZCE.TA"),
        ("AL2701.SHF", "SHFE.al2701", "SHFE.al"),
        ("I2701.DCE", "DCE.i2701", "DCE.i"),
    ],
)
def test_three_and_four_digit_vendor_codes_map_to_canonical_identity(vendor, canonical, product):
    assert canonical_physical_symbol(vendor, reference_date=DAY) == canonical
    assert canonical_contract_product(vendor, reference_date=DAY) == product
    assert contract_product(vendor, reference_date=DAY) == canonical.split(".", 1)[1][:-4]
    assert vendor_contract_from_canonical(canonical) == vendor


@pytest.mark.parametrize(
    ("vendor", "canonical"),
    [
        ("IF2612.CFE", "CFFEX.IF2612"),
        ("RB2503.SHF", "SHFE.rb2503"),
        ("AG2506.SHF", "SHFE.ag2506"),
        ("M2503.DCE", "DCE.m2503"),
        ("CS2503.DCE", "DCE.cs2503"),
    ],
)
def test_existing_four_digit_identities_are_unchanged(vendor, canonical):
    assert canonical_physical_symbol(vendor, reference_date=DAY) == canonical
    assert vendor_contract_from_canonical(canonical) == vendor


def test_zhengzhou_decade_roll_follows_the_shared_normalizer():
    passed = date(2027, 2, 1)
    assert canonical_physical_symbol("MA701.CZC", reference_date=DAY) == "CZCE.MA2701"
    assert canonical_physical_symbol("MA701.CZC", reference_date=passed) == "CZCE.MA3701"
    for reference in (DAY, passed):
        expected = normalize_exchange_symbol("MA701", Exchange.CZCE, reference)
        assert (
            canonical_physical_symbol("MA701.CZC", reference_date=reference) == f"CZCE.{expected}"
        )


@pytest.mark.parametrize(
    ("vendor", "diagnostic"),
    [
        ("ABC707.CZC", "CZCE symbol"),
        ("RB705.SHF", "SHFE symbol"),
    ],
)
def test_shape_rejected_by_the_exchange_spec_names_the_symbol(vendor, diagnostic):
    with pytest.raises(ValueError, match=diagnostic):
        canonical_physical_symbol(vendor, reference_date=DAY)


def test_three_digit_code_requires_a_date():
    with pytest.raises(TypeError, match="reference_date"):
        canonical_physical_symbol("MA707.CZC", reference_date="2026-12-04")


@pytest.mark.parametrize("vendor", ["si2703.GFE", "XX2703.XYZ", "MA2707.CZC7"])
def test_unregistered_suffix_is_named(vendor):
    with pytest.raises(ValueError, match="unsupported iFinD suffix"):
        canonical_physical_symbol(vendor, reference_date=DAY)


def test_vendor_codes_keep_ifind_uppercase_convention():
    with pytest.raises(ValueError, match="physical futures contract"):
        canonical_physical_symbol("ma707.czc", reference_date=DAY)


@pytest.mark.parametrize("vendor", ["si2703.GFE", "XX2703.XYZ"])
def test_canonical_identity_is_rejected_for_unregistered_exchanges(vendor):
    exchange, code = vendor.split(".", 1)
    with pytest.raises(ValueError, match="canonical physical symbol"):
        vendor_contract_from_canonical(f"{exchange}.{code}")


def test_ine_is_registered_but_no_product_is_enabled():
    assert SUFFIX_EXCHANGE["INE"] is Exchange.INE
    with pytest.raises(ValueError, match="unsupported commodity product INE.bc"):
        canonical_physical_symbol("BC2703.INE", reference_date=DAY)
    with pytest.raises(ValueError, match="unsupported commodity product INE.bc"):
        vendor_contract_from_canonical("INE.bc2703")


def test_unverified_zhengzhou_product_is_rejected_before_any_vendor_call(monkeypatch):
    monkeypatch.setattr(
        IfindClient, "_query", lambda *a, **k: pytest.fail("unverified product reached the vendor")
    )
    with pytest.raises(ValueError, match="unsupported commodity product CZCE.SR"):
        canonical_physical_symbol("SR701.CZC", reference_date=DAY)
    cell = CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CZCE.SR")
    with pytest.raises(
        ValueError, match=r"no verified iFinD sector catalog block for product CZCE.SR"
    ):
        fetch_catalog_result(
            frozenset({cell, CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "SHFE.rb")}),
            client=IfindClient("fake"),
            source="ifind_sector",
        )


def test_zhengzhou_sector_codes_exclude_mixed_and_reject_foreign():
    assert sector_contract_code("MA701.CZC", "CZCE.MA", reference_date=DAY) == "MA701.CZC"
    for mixed in ("MA8888.CZC", "MAZL.CZC", "MA00.CZC"):
        assert sector_contract_code(mixed, "CZCE.MA", reference_date=DAY) is None
    with pytest.raises(ValueError):
        sector_contract_code("TA01.CZC", "CZCE.MA", reference_date=DAY)
    with pytest.raises(ValueError, match="different product"):
        sector_contract_code("TA701.CZC", "CZCE.MA", reference_date=DAY)
    with pytest.raises(ValueError, match="malformed"):
        sector_contract_code("MAZL3.CZC", "CZCE.MA", reference_date=DAY)


def _daily_payload(payload, days, drop=()):
    tables = []
    for code in payload["codes"].split(","):
        series_days = [d for d in days if (d, code) not in drop]
        tables.append(
            {
                "thscode": code,
                "time": [d.isoformat() for d in series_days],
                "table": {
                    "open": [200] * len(series_days),
                    "high": [203] * len(series_days),
                    "low": [199] * len(series_days),
                    "close": [201] * len(series_days),
                    "volume": [10] * len(series_days),
                    "amount": [1234] * len(series_days),
                    "openInterest": [20] * len(series_days),
                    "settlement": [202] * len(series_days),
                },
            }
        )
    return {"tables": tables}


def test_zhengzhou_daily_rows_carry_canonical_identity(monkeypatch):
    days = [date(2026, 12, 1), date(2026, 12, 2)]
    cells = frozenset(CoverageCell(FUTURE_BAR, day, "CZCE.MA2701") for day in days)
    contracts_by_cell = {cell: ("MA701.CZC",) for cell in cells}
    seen = []

    def query(self, endpoint, payload):
        seen.append(payload)
        return _daily_payload(payload, days)

    monkeypatch.setattr(IfindClient, "_query", query)
    rows = list(
        fetch_contract_day(cells, client=IfindClient("fake"), contracts_by_cell=contracts_by_cell)
    )
    assert len(seen) == 1 and seen[0]["codes"] == "MA701.CZC"
    assert [(r["day"], r["symbol"], r["product"]) for r in rows] == [
        (day, "CZCE.MA2701", "CZCE.MA") for day in days
    ]
    assert all("MA701" not in str(r["symbol"]) for r in rows)


def test_incomplete_zhengzhou_daily_range_fails_closed(monkeypatch):
    days = [date(2026, 12, 1), date(2026, 12, 2)]
    cells = frozenset(CoverageCell(FUTURE_BAR, day, "CZCE.MA2701") for day in days)
    contracts_by_cell = {cell: ("MA701.CZC",) for cell in cells}
    monkeypatch.setattr(
        IfindClient,
        "_query",
        lambda self, endpoint, payload: _daily_payload(
            payload, days, drop={(days[1], "MA701.CZC")}
        ),
    )
    with pytest.raises(IfindError):
        list(
            fetch_contract_day(
                cells, client=IfindClient("fake"), contracts_by_cell=contracts_by_cell
            )
        )
