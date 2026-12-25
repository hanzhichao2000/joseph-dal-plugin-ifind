"""Exchange conventions come from joseph-api; the plugin owns only the iFinD suffix table,
the product allowlist and the verified sector blocks (iFinD #43)."""

from datetime import date

import pytest
from joseph_api.enums import Exchange
from joseph_api.instruments import normalize_exchange_symbol
from joseph_dal.capability_ids import CONTRACT_OBSERVATION, FUTURE_BAR, FUTURE_CONTRACT_CATALOG
from joseph_dal.coverage import CoverageCell

from joseph_dal_ifind.catalog import SECTOR_BLOCKS, sector_contract_code
from joseph_dal_ifind.client import IfindClient, IfindError
from joseph_dal_ifind.contract_day import (
    bound_canonical_contracts,
    canonical_contract_product,
    canonical_physical_symbol,
    contract_product,
    vendor_contract_from_canonical,
)
from joseph_dal_ifind.model import SUFFIX_EXCHANGE
from joseph_dal_ifind.row_fetch import fetch_catalog_result, fetch_contract_day, fetch_observations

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


# Zhengzhou delivery-month identity (the date rule alone rolls a contract in its delivery month).
DELIVERY_DAY = date(2021, 5, 10)  # MA105 (May 2021) is live until 2021-05-19


def test_delivery_month_zhengzhou_year_is_anchored_to_maturity():
    assert (
        canonical_physical_symbol(
            "MA105.CZC", reference_date=DELIVERY_DAY, maturity_date=date(2021, 5, 19)
        )
        == "CZCE.MA2105"
    )
    assert canonical_physical_symbol("MA105.CZC", reference_date=DELIVERY_DAY) == "CZCE.MA3105"
    with pytest.raises(ValueError, match="does not match its maturity date"):
        canonical_physical_symbol(
            "MA106.CZC", reference_date=DELIVERY_DAY, maturity_date=date(2021, 5, 19)
        )
    assert (
        canonical_physical_symbol(
            "RB2105.SHF", reference_date=DELIVERY_DAY, maturity_date=date(2021, 5, 19)
        )
        == "SHFE.rb2105"
    )


def test_sector_rows_keep_delivery_month_identity(monkeypatch):
    lifecycle = {
        "MA105.CZC": ("2020-05-20", "20210519"),
        "MA109.CZC": ("2020-09-15", "20210914"),
        "MA205.CZC": ("2021-05-20", "20220518"),
    }

    def query(self, endpoint, payload):
        if endpoint == "data_pool":
            codes = list(lifecycle)
            return {
                "tables": [
                    {
                        "table": {
                            "p03291_f001": [DELIVERY_DAY.strftime("%Y/%m/%d")] * len(codes),
                            "p03291_f002": codes,
                            "p03291_f003": ["甲醇"] * len(codes),
                            "p03291_f004": ["甲醇"] * len(codes),
                        }
                    }
                ]
            }
        if endpoint == "basic_data_service":
            return {
                "tables": [
                    {
                        "thscode": code,
                        "table": {
                            "ths_contract_listed_date_future": [listing],
                            "ths_last_td_date_future": [maturity],
                        },
                    }
                    for code, (listing, maturity) in lifecycle.items()
                ]
            }
        raise AssertionError(endpoint)

    monkeypatch.setattr(IfindClient, "_query", query)
    cell = CoverageCell(FUTURE_CONTRACT_CATALOG, DELIVERY_DAY, "CZCE.MA")
    result = fetch_catalog_result(
        frozenset({cell}), client=IfindClient("fake"), source="ifind_sector"
    )
    assert sorted(r["symbol"] for r in result.rows) == ["CZCE.MA2105", "CZCE.MA2109"]


def test_daily_physical_cell_keeps_identity_in_delivery_month(monkeypatch):
    cells = frozenset({CoverageCell(FUTURE_BAR, DELIVERY_DAY, "CZCE.MA2105")})
    contracts_by_cell = {cell: ("MA105.CZC",) for cell in cells}
    monkeypatch.setattr(
        IfindClient,
        "_query",
        lambda self, endpoint, payload: _daily_payload(payload, [DELIVERY_DAY]),
    )
    rows = list(
        fetch_contract_day(cells, client=IfindClient("fake"), contracts_by_cell=contracts_by_cell)
    )
    assert [(r["day"], r["symbol"], r["product"]) for r in rows] == [
        (DELIVERY_DAY, "CZCE.MA2105", "CZCE.MA")
    ]


def test_bound_canonical_contracts_map_vendor_to_canonical(monkeypatch):
    cell = CoverageCell(FUTURE_BAR, DELIVERY_DAY, "CZCE.MA")

    class Binding:
        def for_cell(self, requested):
            assert requested == cell
            return ("CZCE.MA2105", "CZCE.MA2109")

    monkeypatch.setattr("joseph_dal_ifind.contract_day.current_contract_binding", lambda: Binding())
    assert bound_canonical_contracts(cell) == {
        "MA105.CZC": "CZCE.MA2105",
        "MA109.CZC": "CZCE.MA2109",
    }


def _observation_sample(vendor, day):
    from joseph_dal_ifind.client import _parse_commodity_day_response

    table = {
        "open": [200],
        "high": [203],
        "low": [199],
        "close": [201],
        "volume": [10],
        "amount": [1234],
        "openInterest": [20],
        "settlement": [202],
    }
    raw = {"tables": [{"thscode": vendor, "time": [day.isoformat()], "table": table}]}
    from datetime import UTC, datetime

    return _parse_commodity_day_response(raw, day, vendor, datetime(2026, 12, 22, 8, 0, tzinfo=UTC))


def test_observation_path_keeps_delivery_month_identity(monkeypatch):
    cells = frozenset({CoverageCell(CONTRACT_OBSERVATION, DELIVERY_DAY, "CZCE.MA2105")})
    monkeypatch.setattr(
        IfindClient,
        "fetch_contract_day",
        lambda self, day, vendor, historical_database=False: _observation_sample(vendor, day),
    )
    rows = list(fetch_observations(cells, client=IfindClient("fake")))
    assert [(r["day"], r["symbol"], r["close"]) for r in rows] == [
        (DELIVERY_DAY, "CZCE.MA2105", 201)
    ]


def test_observation_path_still_rejects_retired_and_non_physical_cells():
    for symbol in ("MA", "CZCE.MA"):
        cell = CoverageCell(CONTRACT_OBSERVATION, DELIVERY_DAY, symbol)
        with pytest.raises(ValueError):
            list(fetch_observations(frozenset({cell}), client=IfindClient("fake")))
