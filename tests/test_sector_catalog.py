"""Synthetic tests for the explicit iFinD sector contract catalog source."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from joseph_dal import CoverageCell
from joseph_dal.batch import select_preflight
from joseph_dal.capability_ids import FUTURE_CONTRACT_CATALOG
from joseph_dal.exceptions import ProviderDiscoveryError
from joseph_dal.row_provider import RowFetchResult
from test_providers import discover, ingest_and_stream, make_enumeration

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind import providers as provider_module
from joseph_dal_ifind.catalog import (
    SECTOR_BLOCKS,
    SECTOR_MIXED_TOKENS,
    SECTOR_OUTPUTPARA,
    sector_contract_code,
)
from joseph_dal_ifind.client import IfindClient, IfindError

DAY = date(2026, 12, 4)
DAY_TEXT = "20261204"
F001_DAY = "2026/12/04"
SHANGHAI = ZoneInfo("Asia/Shanghai")
SUFFIX = {"CFFEX": "CFE", "SHFE": "SHF", "DCE": "DCE", "CZCE": "CZC"}
CASES = {
    "CFFEX.IF": {
        "block": "091004001",
        "contracts": ("IF2612.CFE", "IF2701.CFE"),
        "canonical": ("CFFEX.IF2612", "CFFEX.IF2701"),
        "lifecycle": {
            "IF2612.CFE": ("2026-01-15", "20261218"),
            "IF2701.CFE": ("2026-04-20", "20270115"),
        },
    },
    "CFFEX.IH": {
        "block": "091004003",
        "contracts": ("IH2612.CFE", "IH2701.CFE"),
        "canonical": ("CFFEX.IH2612", "CFFEX.IH2701"),
        "lifecycle": {
            "IH2612.CFE": ("2026-01-15", "20261218"),
            "IH2701.CFE": ("2026-04-20", "20270115"),
        },
    },
    "CFFEX.IC": {
        "block": "091004004",
        "contracts": ("IC2612.CFE", "IC2701.CFE"),
        "canonical": ("CFFEX.IC2612", "CFFEX.IC2701"),
        "lifecycle": {
            "IC2612.CFE": ("2026-01-15", "20261218"),
            "IC2701.CFE": ("2026-04-20", "20270115"),
        },
    },
    "CFFEX.IM": {
        "block": "091004007",
        "contracts": ("IM2612.CFE", "IM2701.CFE"),
        "canonical": ("CFFEX.IM2612", "CFFEX.IM2701"),
        "lifecycle": {
            "IM2612.CFE": ("2026-01-15", "20261218"),
            "IM2701.CFE": ("2026-04-20", "20270115"),
        },
    },
    "CFFEX.T": {
        "block": "091004011",
        "contracts": ("T2612.CFE", "T2703.CFE"),
        "canonical": ("CFFEX.T2612", "CFFEX.T2703"),
        "lifecycle": {
            "T2612.CFE": ("2026-01-15", "20261218"),
            "T2703.CFE": ("2026-04-20", "20270319"),
        },
    },
    "CFFEX.TF": {
        "block": "091004012",
        "contracts": ("TF2612.CFE", "TF2703.CFE"),
        "canonical": ("CFFEX.TF2612", "CFFEX.TF2703"),
        "lifecycle": {
            "TF2612.CFE": ("2026-01-15", "20261218"),
            "TF2703.CFE": ("2026-04-20", "20270319"),
        },
    },
    "CFFEX.TS": {
        "block": "091004013",
        "contracts": ("TS2612.CFE", "TS2703.CFE"),
        "canonical": ("CFFEX.TS2612", "CFFEX.TS2703"),
        "lifecycle": {
            "TS2612.CFE": ("2026-01-15", "20261218"),
            "TS2703.CFE": ("2026-04-20", "20270319"),
        },
    },
    "CFFEX.TL": {
        "block": "091004014",
        "contracts": ("TL2612.CFE", "TL2703.CFE"),
        "canonical": ("CFFEX.TL2612", "CFFEX.TL2703"),
        "lifecycle": {
            "TL2612.CFE": ("2026-01-15", "20261218"),
            "TL2703.CFE": ("2026-04-20", "20270319"),
        },
    },
    "SHFE.rb": {
        "block": "091002006",
        "contracts": ("RB2612.SHF", "RB2701.SHF"),
        "canonical": ("SHFE.rb2612", "SHFE.rb2701"),
        "lifecycle": {
            "RB2612.SHF": ("2026-01-15", "20261215"),
            "RB2701.SHF": ("2026-04-20", "20270115"),
        },
    },
    "SHFE.ag": {
        "block": "091002010",
        "contracts": ("AG2612.SHF", "AG2701.SHF"),
        "canonical": ("SHFE.ag2612", "SHFE.ag2701"),
        "lifecycle": {
            "AG2612.SHF": ("2026-01-15", "20261215"),
            "AG2701.SHF": ("2026-04-20", "20270115"),
        },
    },
    "DCE.m": {
        "block": "091001006",
        "contracts": ("M2612.DCE", "M2701.DCE"),
        "canonical": ("DCE.m2612", "DCE.m2701"),
        "lifecycle": {
            "M2612.DCE": ("2026-01-15", "20261215"),
            "M2701.DCE": ("2026-04-20", "20270115"),
        },
    },
    "DCE.cs": {
        "block": "091001016",
        "contracts": ("CS2612.DCE", "CS2701.DCE"),
        "canonical": ("DCE.cs2612", "DCE.cs2701"),
        "lifecycle": {
            "CS2612.DCE": ("2026-01-15", "20261215"),
            "CS2701.DCE": ("2026-04-20", "20270115"),
        },
    },
    "SHFE.al": {
        "block": "091002001",
        "contracts": ("AL2701.SHF", "AL2705.SHF"),
        "canonical": ("SHFE.al2701", "SHFE.al2705"),
        "lifecycle": {
            "AL2701.SHF": ("2026-01-15", "20270115"),
            "AL2705.SHF": ("2026-04-20", "20270515"),
        },
    },
    "SHFE.au": {
        "block": "091002024",
        "contracts": ("AU2701.SHF", "AU2706.SHF"),
        "canonical": ("SHFE.au2701", "SHFE.au2706"),
        "lifecycle": {
            "AU2701.SHF": ("2026-01-15", "20270115"),
            "AU2706.SHF": ("2026-04-20", "20270615"),
        },
    },
    "SHFE.cu": {
        "block": "091002003",
        "contracts": ("CU2701.SHF", "CU2705.SHF"),
        "canonical": ("SHFE.cu2701", "SHFE.cu2705"),
        "lifecycle": {
            "CU2701.SHF": ("2026-01-15", "20270115"),
            "CU2705.SHF": ("2026-04-20", "20270515"),
        },
    },
    "SHFE.zn": {
        "block": "091002009",
        "contracts": ("ZN2701.SHF", "ZN2705.SHF"),
        "canonical": ("SHFE.zn2701", "SHFE.zn2705"),
        "lifecycle": {
            "ZN2701.SHF": ("2026-01-15", "20270115"),
            "ZN2705.SHF": ("2026-04-20", "20270515"),
        },
    },
    "DCE.i": {
        "block": "091001011",
        "contracts": ("I2701.DCE", "I2705.DCE"),
        "canonical": ("DCE.i2701", "DCE.i2705"),
        "lifecycle": {
            "I2701.DCE": ("2026-01-15", "20270115"),
            "I2705.DCE": ("2026-04-20", "20270515"),
        },
    },
    "DCE.p": {
        "block": "091001007",
        "contracts": ("P2701.DCE", "P2705.DCE"),
        "canonical": ("DCE.p2701", "DCE.p2705"),
        "lifecycle": {
            "P2701.DCE": ("2026-01-15", "20270115"),
            "P2705.DCE": ("2026-04-20", "20270515"),
        },
    },
    "DCE.y": {
        "block": "091001009",
        "contracts": ("Y2701.DCE", "Y2705.DCE"),
        "canonical": ("DCE.y2701", "DCE.y2705"),
        "lifecycle": {
            "Y2701.DCE": ("2026-01-15", "20270115"),
            "Y2705.DCE": ("2026-04-20", "20270515"),
        },
    },
    "CZCE.MA": {
        "block": "091003008",
        "contracts": ("MA701.CZC", "MA705.CZC"),
        "canonical": ("CZCE.MA2701", "CZCE.MA2705"),
        "lifecycle": {
            "MA701.CZC": ("2026-01-15", "20270114"),
            "MA705.CZC": ("2026-04-20", "20270514"),
        },
    },
    "CZCE.TA": {
        "block": "091003005",
        "contracts": ("TA701.CZC", "TA705.CZC"),
        "canonical": ("CZCE.TA2701", "CZCE.TA2705"),
        "lifecycle": {
            "TA701.CZC": ("2026-01-15", "20270114"),
            "TA705.CZC": ("2026-04-20", "20270514"),
        },
    },
}
ALL_LIFECYCLE = {
    code: dates for case in CASES.values() for code, dates in case["lifecycle"].items()
}


def vendor_affixes(product):
    exchange, symbol = product.split(".", 1)
    return symbol.upper(), SUFFIX[exchange]


def mixed_codes(product):
    vendor, suffix = vendor_affixes(product)
    return [f"{vendor}{token}.{suffix}" for token in sorted(SECTOR_MIXED_TOKENS)]


def basic_response(codes):
    tables = []
    for code in codes:
        listing, maturity = ALL_LIFECYCLE[code]
        tables.append(
            {
                "thscode": code,
                "table": {
                    "ths_contract_listed_date_future": [listing],
                    "ths_last_td_date_future": [maturity],
                },
            }
        )
    return {"tables": tables}


def p03291_response(blockname, codes, *, day_text=F001_DAY):
    count = len(codes)
    return {
        "tables": [
            {
                "table": {
                    "p03291_f001": [day_text] * count,
                    "p03291_f002": list(codes),
                    "p03291_f003": [blockname] * count,
                    "p03291_f004": ["constituent"] * count,
                }
            }
        ]
    }


class SectorVendor:
    def __init__(self):
        self.calls = []

    def query(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        if endpoint == "data_pool":
            blockname = payload["functionpara"]["blockname"]
            product = next(name for name, block in SECTOR_BLOCKS.items() if block == blockname)
            requested = datetime.strptime(payload["functionpara"]["date"], "%Y%m%d").date()
            return p03291_response(
                blockname,
                [*CASES[product]["contracts"], *mixed_codes(product)],
                day_text=requested.strftime("%Y/%m/%d"),
            )
        if endpoint == "basic_data_service":
            return basic_response(payload["codes"].split(","))
        raise AssertionError(f"unexpected vendor endpoint: {endpoint}")


def test_sector_mapping_and_contract_code_validation():
    assert SECTOR_BLOCKS == {product: case["block"] for product, case in CASES.items()}
    assert set(CASES) == {
        "CFFEX.IF",
        "CFFEX.IH",
        "CFFEX.IC",
        "CFFEX.IM",
        "CFFEX.T",
        "CFFEX.TF",
        "CFFEX.TS",
        "CFFEX.TL",
        "SHFE.rb",
        "SHFE.ag",
        "SHFE.al",
        "SHFE.au",
        "SHFE.cu",
        "SHFE.zn",
        "DCE.m",
        "DCE.cs",
        "DCE.i",
        "DCE.p",
        "DCE.y",
        "CZCE.MA",
        "CZCE.TA",
    }
    assert "CFFEX.XX" not in SECTOR_BLOCKS
    assert "SHFE.bu" not in SECTOR_BLOCKS and "CZCE.SR" not in SECTOR_BLOCKS
    assert SECTOR_MIXED_TOKENS == {"00", "01", "02", "03", "8888", "ZL", "ZL1", "ZL2"}
    assert SECTOR_OUTPUTPARA == "p03291_f001,p03291_f002,p03291_f003,p03291_f004"
    for product, case in CASES.items():
        for code in case["contracts"]:
            assert sector_contract_code(code, product, reference_date=DAY) == code
        for code in mixed_codes(product):
            assert sector_contract_code(code, product, reference_date=DAY) is None
        vendor, suffix = vendor_affixes(product)
        foreign = "IC2612.CFE" if product == "CFFEX.IF" else "IF2612.CFE"
        for bad in (f"{vendor}ZL3.{suffix}", f"{vendor}10.{suffix}", foreign, "BAD", ""):
            with pytest.raises(ValueError):
                sector_contract_code(bad, product, reference_date=DAY)
    with pytest.raises(ValueError):
        sector_contract_code(None, "CFFEX.IC", reference_date=DAY)


@pytest.mark.parametrize("product", tuple(CASES))
def test_sector_provider_acquisition_and_dal_stream(monkeypatch, tmp_path, product):
    vendor = SectorVendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(
        IfindClient,
        "_fetch_exchange_enumeration",
        lambda *args, **kwargs: pytest.fail("sector source called exchange enumeration"),
    )
    monkeypatch.setattr(
        IfindClient,
        "_fetch_history_enumeration",
        lambda *args, **kwargs: pytest.fail("sector source called exchange history"),
    )
    registration = discover(
        "ifind_contract_catalog",
        {"ifind_contract_catalog": {"source": "ifind_sector"}},
    )
    case = CASES[product]
    cell = CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, product)
    result, events = ingest_and_stream(
        registration, FUTURE_CONTRACT_CATALOG, {cell}, tmp_path, expected_events=2
    )
    assert result.manifest["status"] == "success"
    assert [event["symbol"] for event in events] == list(case["canonical"])
    assert {event["product"] for event in events} == {product}
    assert all(event["known_at"].utcoffset() is not None for event in events)
    assert vendor.calls == [
        (
            "data_pool",
            {
                "reportname": "p03291",
                "functionpara": {
                    "date": DAY_TEXT,
                    "blockname": case["block"],
                    "iv_type": "allcontract",
                },
                "outputpara": "p03291_f001,p03291_f002,p03291_f003,p03291_f004",
            },
        ),
        (
            "basic_data_service",
            {
                "codes": ",".join(case["contracts"]),
                "indipara": [
                    {"indicator": "ths_contract_listed_date_future", "indiparams": []},
                    {"indicator": "ths_last_td_date_future", "indiparams": [DAY.isoformat()]},
                ],
            },
        ),
    ]


def test_sector_provider_result_has_no_covered_empty(monkeypatch):
    vendor = SectorVendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    registration = discover(
        "ifind_contract_catalog",
        {"ifind_contract_catalog": {"source": "ifind_sector"}},
    )
    cell = CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "DCE.m")
    result = registration.provider.row_spec.fetch(frozenset({cell}))
    assert isinstance(result, RowFetchResult)
    assert result.covered_empty == frozenset()
    rows = list(result.rows)
    assert [row["symbol"] for row in rows] == ["DCE.m2612", "DCE.m2701"]
    assert registration.provider.row_spec.cell_key(rows[0]) == cell


def test_sector_observed_clock_captured_after_basic_response(monkeypatch):
    initial = datetime(2026, 12, 5, 8, 0, tzinfo=UTC)
    later = initial + timedelta(seconds=5)

    class AdvancingDatetime(datetime):
        current = initial

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is None else cls.current.astimezone(tz)

    def query(self, endpoint, payload):
        if endpoint == "data_pool":
            case = CASES["SHFE.rb"]
            return p03291_response(case["block"], [*case["contracts"], *mixed_codes("SHFE.rb")])
        AdvancingDatetime.current = later
        return basic_response(payload["codes"].split(","))

    monkeypatch.setattr(client_module, "datetime", AdvancingDatetime)
    monkeypatch.setattr(IfindClient, "_query", query)
    rows = IfindClient("fake").fetch_sector_catalog(DAY, "SHFE.rb").rows
    assert [row.known_at for row in rows] == [later, later]
    assert all(set(row.field_known_at.values()) == {later} for row in rows)


def test_sector_historical_guards_and_exchange_compatibility(monkeypatch):
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        raise AssertionError("unsupported sector request dispatched")

    monkeypatch.setattr(IfindClient, "_query", query)
    today = datetime.now(SHANGHAI).date()
    for day in (today, today + timedelta(days=1)):
        with pytest.raises(ValueError, match="historical date"):
            IfindClient("fake").fetch_sector_catalog(day, "CFFEX.IC")
    with pytest.raises(ValueError, match="unsupported iFinD sector"):
        IfindClient("fake").fetch_sector_catalog(DAY, "SHFE.bu")
    assert calls == []

    with pytest.raises(ProviderDiscoveryError, match="invalid settings"):
        discover(
            "ifind_contract_catalog",
            {
                "ifind_contract_catalog": {
                    "source": "ifind_sector",
                    "historical_database": True,
                }
            },
        )
    exchange_historical = discover(
        "ifind_contract_catalog",
        {
            "ifind_contract_catalog": {
                "historical_database": True,
                "trusted_cffex_http": True,
            }
        },
    )
    assert exchange_historical.provider.row_spec.source_identity == (
        provider_module._digest_identity(
            "ifind_contract_catalog", {"historical_database": True, "catalog_completeness": 1}
        )
    )

    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *args, **kwargs: pytest.fail("historical sector cell resolved credentials"),
    )
    monkeypatch.setattr(
        provider_module,
        "IfindClient",
        lambda *args, **kwargs: pytest.fail("historical sector cell constructed a client"),
    )
    registration = discover(
        "ifind_contract_catalog",
        {"ifind_contract_catalog": {"source": "ifind_sector"}},
    )
    future = CoverageCell(FUTURE_CONTRACT_CATALOG, today + timedelta(days=1), "CFFEX.IC")
    with pytest.raises(ValueError, match="sector catalog"):
        registration.provider.row_spec.fetch(frozenset({future}))


@pytest.mark.parametrize(
    "cells",
    [
        (CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.XX"),),
        (CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "DCE.bb"),),
        (CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "SHFE.bu"),),
        (CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "DCE.pp"),),
        (
            CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.IC"),
            CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "SHFE.bu"),
        ),
        (CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "000300.SH"),),
    ],
)
def test_sector_invalid_cells_fail_before_credentials(monkeypatch, cells):
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *args, **kwargs: pytest.fail("invalid sector cell resolved credentials"),
    )
    monkeypatch.setattr(
        provider_module,
        "IfindClient",
        lambda *args, **kwargs: pytest.fail("invalid sector cell constructed a client"),
    )
    registration = discover(
        "ifind_contract_catalog",
        {"ifind_contract_catalog": {"source": "ifind_sector"}},
    )
    with pytest.raises(ValueError, match="sector catalog"):
        registration.provider.row_spec.fetch(frozenset(cells))


@pytest.mark.parametrize(
    "problem",
    [
        "empty",
        "only_mixed",
        "foreign",
        "unknown",
        "lowercase",
        "unrecognized_mixed",
        "duplicate",
        "bad_date",
        "bad_date_format",
        "missing_field",
        "extra_field",
        "length_mismatch",
        "bad_column",
        "empty_tables",
        "missing_tables",
    ],
)
def test_sector_p03291_rejects_invalid_response(monkeypatch, problem):
    case = CASES["DCE.cs"]
    blockname = case["block"]
    contracts = list(case["contracts"])
    mixed = mixed_codes("DCE.cs")
    response = p03291_response(blockname, [*contracts, *mixed])
    if problem == "empty":
        response = p03291_response(blockname, [])
    elif problem == "only_mixed":
        response = p03291_response(blockname, mixed)
    elif problem == "foreign":
        response = p03291_response(blockname, ["M2612.DCE"])
    elif problem == "unknown":
        response = p03291_response(blockname, ["UNKNOWN"])
    elif problem == "lowercase":
        response = p03291_response(blockname, ["cs2612.DCE"])
    elif problem == "unrecognized_mixed":
        response = p03291_response(blockname, ["CSZL3.DCE"])
    elif problem == "duplicate":
        response = p03291_response(blockname, [contracts[0], contracts[0]])
    elif problem == "bad_date":
        response = p03291_response(blockname, contracts, day_text="2022/03/04")
    elif problem == "bad_date_format":
        response = p03291_response(blockname, contracts, day_text=DAY_TEXT)
    elif problem == "missing_field":
        response["tables"][0]["table"].pop("p03291_f004")
    elif problem == "extra_field":
        response["tables"][0]["table"]["p03291_f005"] = ["extra"] * len(contracts)
    elif problem == "length_mismatch":
        response["tables"][0]["table"]["p03291_f001"] = [F001_DAY]
    elif problem == "bad_column":
        response["tables"][0]["table"]["p03291_f003"] = "not-a-list"
    elif problem == "empty_tables":
        response = {"tables": []}
    elif problem == "missing_tables":
        response = {}

    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        if endpoint == "data_pool":
            return response
        raise AssertionError("invalid p03291 response dispatched a basic query")

    monkeypatch.setattr(IfindClient, "_query", query)
    with pytest.raises(IfindError, match="invalid or incomplete catalog fields"):
        IfindClient("fake").fetch_sector_catalog(DAY, "DCE.cs")
    assert [endpoint for endpoint, _ in calls] == ["data_pool"]


@pytest.mark.parametrize(
    "problem",
    [
        "missing_contract",
        "wrong_basic_code",
        "bad_maturity",
    ],
)
def test_sector_basic_lifecycle_failures_fail_closed(monkeypatch, problem):
    case = CASES["CFFEX.IC"]
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        if endpoint == "data_pool":
            return p03291_response(case["block"], list(case["contracts"]))
        if endpoint == "basic_data_service":
            response = basic_response(payload["codes"].split(","))
            if problem == "missing_contract":
                response["tables"].pop()
            elif problem == "wrong_basic_code":
                response["tables"][0]["thscode"] = "IF9999.CFE"
            elif problem == "bad_maturity":
                response["tables"][0]["table"]["ths_last_td_date_future"] = ["2026-12-18"]
            return response
        raise AssertionError(endpoint)

    monkeypatch.setattr(IfindClient, "_query", query)
    with pytest.raises(IfindError, match="invalid or incomplete catalog fields"):
        IfindClient("fake").fetch_sector_catalog(DAY, "CFFEX.IC")
    assert [endpoint for endpoint, _ in calls] == ["data_pool", "basic_data_service"]


def test_sector_basic_query_uses_requested_target_day(monkeypatch):
    vendor = SectorVendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    target = date(2026, 12, 11)
    rows = IfindClient("fake").fetch_sector_catalog(target, "DCE.m").rows
    assert vendor.calls[0][1]["functionpara"]["date"] == "20261211"
    assert vendor.calls[1][1]["indipara"] == [
        {"indicator": "ths_contract_listed_date_future", "indiparams": []},
        {"indicator": "ths_last_td_date_future", "indiparams": ["2026-12-11"]},
    ]
    assert [row.symbol for row in rows] == ["M2612.DCE", "M2701.DCE"]


IM_LISTING_DAY = date(2022, 7, 22)
IM_LIFECYCLE = {
    "IM2208.CFE": ("2022-07-22", "20220819"),
    "IM2209.CFE": ("2022-07-22", "20220916"),
    "IM2212.CFE": ("2022-07-22", "20221216"),
    "IM2303.CFE": ("2022-07-22", "20230317"),
}


def _fixed_lifecycle_vendor(monkeypatch, product, lifecycle):
    """p03291 answers every requested date with the same codes; lifecycle dates are fixed."""
    blockname = CASES[product]["block"]
    calls = []

    def query(self, endpoint, payload):
        calls.append(endpoint)
        if endpoint == "data_pool":
            assert payload["functionpara"]["blockname"] == blockname
            requested = datetime.strptime(payload["functionpara"]["date"], "%Y%m%d").date()
            return p03291_response(
                blockname,
                [*lifecycle, *mixed_codes(product)],
                day_text=requested.strftime("%Y/%m/%d"),
            )
        if endpoint == "basic_data_service":
            return {
                "tables": [
                    {
                        "thscode": code,
                        "table": {
                            "ths_contract_listed_date_future": [listed],
                            "ths_last_td_date_future": [maturity],
                        },
                    }
                    for code, (listed, maturity) in lifecycle.items()
                ]
            }
        raise AssertionError(endpoint)

    monkeypatch.setattr(IfindClient, "_query", query)
    return calls


def test_sector_expiry_day_drops_pre_listed_and_expired_rows(monkeypatch):
    """The 2022-07-15 IF answer: IF2207 expires that day and IF2303 only lists on 2022-07-18."""
    lifecycle = {
        "IF2206.CFE": ("2021-08-23", "20220617"),
        "IF2207.CFE": ("2021-08-20", "20220715"),
        "IF2208.CFE": ("2022-06-20", "20220819"),
        "IF2209.CFE": ("2022-04-18", "20220916"),
        "IF2212.CFE": ("2022-01-24", "20221216"),
        "IF2303.CFE": ("2022-07-18", "20230317"),
    }
    calls = _fixed_lifecycle_vendor(monkeypatch, "CFFEX.IF", lifecycle)
    sample = IfindClient("fake").fetch_sector_catalog(date(2022, 7, 15), "CFFEX.IF")
    assert [row.symbol for row in sample.rows] == [
        "IF2207.CFE",
        "IF2208.CFE",
        "IF2209.CFE",
        "IF2212.CFE",
    ]
    assert sample.excluded == (("IF2206.CFE", "expired"), ("IF2303.CFE", "pre_listing"))
    assert [row.maturity_date for row in sample.rows if row.symbol == "IF2207.CFE"] == [
        date(2022, 7, 15)
    ]
    assert calls == ["data_pool", "basic_data_service"]


@pytest.mark.parametrize(
    "day, listed",
    [(date(2022, 7, 21), False), (IM_LISTING_DAY, True), (date(2022, 7, 25), True)],
)
def test_sector_pre_listing_rows_become_an_explicit_empty_sample(monkeypatch, day, listed):
    """p03291 answers the day before IM's listing with the same IM rows."""
    calls = _fixed_lifecycle_vendor(monkeypatch, "CFFEX.IM", IM_LIFECYCLE)
    sample = IfindClient("fake").fetch_sector_catalog(day, "CFFEX.IM")
    assert calls == ["data_pool", "basic_data_service"]
    if not listed:
        assert sample.rows == ()
        assert sample.excluded == tuple((code, "pre_listing") for code in IM_LIFECYCLE)
        return
    assert [row.symbol for row in sample.rows] == list(IM_LIFECYCLE)
    assert {row.listing_date for row in sample.rows} == {IM_LISTING_DAY}
    assert all(row.day == day for row in sample.rows)
    assert sample.excluded == ()


def test_sector_unlisted_cell_is_covered_empty_through_provider(monkeypatch, tmp_path):
    _fixed_lifecycle_vendor(monkeypatch, "CFFEX.IM", IM_LIFECYCLE)
    registration = discover(
        "ifind_contract_catalog",
        {"ifind_contract_catalog": {"source": "ifind_sector"}},
    )
    unlisted = CoverageCell(FUTURE_CONTRACT_CATALOG, date(2022, 7, 21), "CFFEX.IM")
    listed = CoverageCell(FUTURE_CONTRACT_CATALOG, IM_LISTING_DAY, "CFFEX.IM")
    result = registration.provider.row_spec.fetch(frozenset({unlisted, listed}))
    assert result.covered_empty == frozenset({unlisted})
    assert [row["symbol"] for row in result.rows] == [f"CFFEX.{code[:-4]}" for code in IM_LIFECYCLE]
    assert result.rows[0]["listing_date"] == IM_LISTING_DAY
    preflight, events = ingest_and_stream(
        registration, FUTURE_CONTRACT_CATALOG, {unlisted}, tmp_path, expected_events=0
    )
    assert preflight.manifest["status"] == "success"
    assert events == []


def test_sector_source_identity_exchange_compatibility_and_cache_isolation(monkeypatch, tmp_path):
    exchange_identity = provider_module._digest_identity(
        "ifind_contract_catalog", {"historical_database": False, "catalog_completeness": 1}
    )
    default = discover("ifind_contract_catalog")
    explicit = discover(
        "ifind_contract_catalog",
        {"ifind_contract_catalog": {"source": "exchange"}},
    )
    assert default.provider.row_spec.source_identity == exchange_identity
    assert explicit.provider.row_spec.source_identity == exchange_identity
    with pytest.raises(ProviderDiscoveryError, match="invalid settings"):
        discover(
            "ifind_contract_catalog",
            {"ifind_contract_catalog": {"source": "implicit_fallback"}},
        )

    vendor = SectorVendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(
        IfindClient,
        "_fetch_exchange_enumeration",
        lambda self, day, product: make_enumeration(day, product, ["IC2612.CFE"]),
    )
    exchange_registration = discover(
        "ifind_contract_catalog",
        {"ifind_contract_catalog": {"trusted_cffex_http": True}},
    )
    sector_registration = discover(
        "ifind_contract_catalog",
        {"ifind_contract_catalog": {"source": "ifind_sector"}},
    )
    assert sector_registration.provider.row_spec.source_identity != exchange_identity
    cell = CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.IC")
    cache_dir = tmp_path / "cache"
    _, exchange_result = select_preflight(
        {cell},
        ["ifind_contract_catalog"],
        {"ifind_contract_catalog": exchange_registration},
        work_dir=tmp_path / "exchange-work",
        cache_dir=cache_dir,
        read_policy="local_first",
    )
    assert any(endpoint == "basic_data_service" for endpoint, _ in vendor.calls)
    assert all(endpoint != "data_pool" for endpoint, _ in vendor.calls)
    assert (
        exchange_result.revisions[0].revision.record.source
        == exchange_registration.provider.row_spec.source_identity
    )

    vendor.calls.clear()
    _, sector_result = select_preflight(
        {cell},
        ["ifind_contract_catalog"],
        {"ifind_contract_catalog": sector_registration},
        work_dir=tmp_path / "sector-work",
        cache_dir=cache_dir,
        read_policy="local_first",
    )
    assert [endpoint for endpoint, _ in vendor.calls] == [
        "data_pool",
        "basic_data_service",
    ]
    assert (
        sector_result.revisions[0].revision.record.source
        == sector_registration.provider.row_spec.source_identity
    )

    vendor.calls.clear()
    _, warm_result = select_preflight(
        {cell},
        ["ifind_contract_catalog"],
        {"ifind_contract_catalog": sector_registration},
        work_dir=tmp_path / "sector-warm",
        cache_dir=cache_dir,
        read_policy="local_first",
    )
    assert vendor.calls == []
    assert (
        warm_result.revisions[0].revision.record.revision_id
        == sector_result.revisions[0].revision.record.revision_id
    )
