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
SUFFIX = {"CFFEX": "CFE", "SHFE": "SHF", "DCE": "DCE"}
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
        "SHFE.rb",
        "SHFE.ag",
        "DCE.m",
        "DCE.cs",
    }
    assert "CFFEX.T" not in SECTOR_BLOCKS and "SHFE.cu" not in SECTOR_BLOCKS
    assert SECTOR_MIXED_TOKENS == {"00", "01", "02", "03", "8888", "ZL", "ZL1", "ZL2"}
    assert SECTOR_OUTPUTPARA == "p03291_f001,p03291_f002,p03291_f003,p03291_f004"
    for product, case in CASES.items():
        for code in case["contracts"]:
            assert sector_contract_code(code, product) == code
        for code in mixed_codes(product):
            assert sector_contract_code(code, product) is None
        vendor, suffix = vendor_affixes(product)
        foreign = "IC2612.CFE" if product == "CFFEX.IF" else "IF2612.CFE"
        for bad in (f"{vendor}ZL3.{suffix}", f"{vendor}10.{suffix}", foreign, "BAD", ""):
            with pytest.raises(ValueError):
                sector_contract_code(bad, product)
    with pytest.raises(ValueError):
        sector_contract_code(None, "CFFEX.IC")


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
    rows = IfindClient("fake").fetch_sector_catalog(DAY, "SHFE.rb")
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
        IfindClient("fake").fetch_sector_catalog(DAY, "CFFEX.T")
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
        provider_module._digest_identity("ifind_contract_catalog", {"historical_database": True})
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
        (CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.T"),),
        (CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.TS"),),
        (CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "SHFE.cu"),),
        (CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "DCE.i"),),
        (
            CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.IC"),
            CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "SHFE.cu"),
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
        "listing_after_day",
        "maturity_before_day",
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
            elif problem == "listing_after_day":
                response["tables"][0]["table"]["ths_contract_listed_date_future"] = ["2026-12-05"]
            elif problem == "maturity_before_day":
                response["tables"][0]["table"]["ths_last_td_date_future"] = ["20261203"]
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
    rows = IfindClient("fake").fetch_sector_catalog(target, "DCE.m")
    assert vendor.calls[0][1]["functionpara"]["date"] == "20261211"
    assert vendor.calls[1][1]["indipara"] == [
        {"indicator": "ths_contract_listed_date_future", "indiparams": []},
        {"indicator": "ths_last_td_date_future", "indiparams": ["2026-12-11"]},
    ]
    assert [row.symbol for row in rows] == ["M2612.DCE", "M2701.DCE"]


@pytest.mark.parametrize(
    "day, accepted",
    [(date(2022, 7, 21), False), (date(2022, 7, 22), True), (date(2022, 7, 25), True)],
)
def test_sector_im_listing_boundary_rejects_rows_listed_after_day(monkeypatch, day, accepted):
    """p03291 answers the pre-listing day with the same IM rows; lifecycle gates them."""
    contracts = ("IM2208.CFE", "IM2209.CFE", "IM2212.CFE", "IM2303.CFE")
    lifecycle = {
        "IM2208.CFE": ("2022-07-22", "20220819"),
        "IM2209.CFE": ("2022-07-22", "20220916"),
        "IM2212.CFE": ("2022-07-22", "20221216"),
        "IM2303.CFE": ("2022-07-22", "20230317"),
    }
    calls = []

    def query(self, endpoint, payload):
        calls.append(endpoint)
        if endpoint == "data_pool":
            assert payload["functionpara"]["blockname"] == "091004007"
            return p03291_response(
                "091004007",
                [*contracts, *mixed_codes("CFFEX.IM")],
                day_text=day.strftime("%Y/%m/%d"),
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
    client = IfindClient("fake")
    if not accepted:
        with pytest.raises(IfindError, match="invalid or incomplete catalog fields"):
            client.fetch_sector_catalog(day, "CFFEX.IM")
    else:
        rows = client.fetch_sector_catalog(day, "CFFEX.IM")
        assert [row.symbol for row in rows] == list(contracts)
        assert {row.listing_date for row in rows} == {date(2022, 7, 22)}
        assert all(row.day == day for row in rows)
    assert calls == ["data_pool", "basic_data_service"]


def test_sector_source_identity_exchange_compatibility_and_cache_isolation(monkeypatch, tmp_path):
    exchange_identity = provider_module._digest_identity(
        "ifind_contract_catalog", {"historical_database": False}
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
