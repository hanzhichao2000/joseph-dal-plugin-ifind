import hashlib
import hmac
import json
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import entry_points
from types import SimpleNamespace

import pytest
from joseph_api import RevisionFile, RevisionRecord
from joseph_dal import (
    PROVIDER_ENTRY_POINT_GROUP,
    CoverageCell,
    discover_batch_providers,
    publish_revision,
)
from joseph_dal.admission import (
    AdmissionContext,
    AdmissionError,
    AdmissionRequest,
    admit_capabilities,
    resolve_authority,
)
from joseph_dal.batch import _BatchSource
from joseph_dal.capability_ids import (
    CONTRACT_OBSERVATION,
    EXECUTION_COSTS,
    FUTURE_BAR,
    FUTURE_BAR_MINUTE,
    FUTURE_CONTRACT_AUTHORITY,
    FUTURE_CONTRACT_CATALOG,
    FUTURE_MEMBER_POSITIONS,
    INDEX_CONSTITUENTS,
    SPOT_BAR,
    SPOT_BAR_MINUTE,
    TRADING_CALENDAR,
)
from joseph_dal.exceptions import ProviderDiscoveryError, RevisionVerificationError
from joseph_dal.execution_costs import ExecutionCostInputs
from joseph_dal.index_constituents import (
    IndexConstituentCoordinate,
    IndexDirectory,
    IndexMapping,
    read_index_constituents,
)
from joseph_dal.preflight import SourceSpec, preflight
from joseph_dal.republication import authority_lineage, validate_authority
from joseph_dal.row_provider import RowProviderError, RowProviderFactory
from joseph_dal.schemas import default_registry
from joseph_dal.streaming import open_stream
from joseph_dal.verify import admit_receipt_file
from test_client_economics import CODES, economic_response
from test_member_series import DAY as MEMBER_DAY
from test_member_series import capture

from joseph_dal_ifind import client, providers
from joseph_dal_ifind.calendar import CalendarRow
from joseph_dal_ifind.catalog import (
    _ACQUISITION_KEY,
    CatalogEnumeration,
    _acquisition_payload,
)
from joseph_dal_ifind.client import IfindClient

DAY = date(2026, 12, 4)
CODE = "IF2612.CFE"
INDEX = "000300.SH"
CAT_DAY = date(2026, 12, 4)
CONST_DAY = date(2020, 1, 2)
CUTOFF = datetime(2026, 12, 4, 10, tzinfo=UTC)
EXPECTED = {
    "ifind_calendar": TRADING_CALENDAR,
    "ifind_contract_day": FUTURE_BAR,
    "ifind_contract_catalog": FUTURE_CONTRACT_CATALOG,
    "ifind_contract_observation": CONTRACT_OBSERVATION,
    "ifind_execution_costs": EXECUTION_COSTS,
    "ifind_contract_bars": FUTURE_BAR_MINUTE,
    "ifind_index_bars": SPOT_BAR_MINUTE,
    "ifind_contract_authority": FUTURE_CONTRACT_AUTHORITY,
    "ifind_index_daily_bars": SPOT_BAR,
    "ifind_index_constituents": INDEX_CONSTITUENTS,
    "ifind_member_positions": FUTURE_MEMBER_POSITIONS,
}


def discover(provider_id, settings=None, *, explicit=None):
    return discover_batch_providers(
        [providers],
        provider_ids={provider_id},
        schemas=default_registry(),
        provider_settings=settings,
        explicit=explicit or {"refresh_token": "fake"},
        controlled=True,
    )[provider_id]


def ingest_and_stream(reg, capability, cells, tmp_path, *, expected_events=1):
    source = _BatchSource(
        reg,
        reg.capabilities[capability],
        "local_first",
        tmp_path / "work",
        tmp_path / "target",
        on_gap="reject",
    )
    roots = tuple(source.acquire(frozenset(cells)))
    assert len(roots) == 1
    result = preflight(cells, SourceSpec(source, revisions=roots), persist_manifest=False)
    assert result.manifest["status"] == "success"
    stream = open_stream(result.revisions, capability, reg.provider)
    events = []
    while stream.peek() is not None:
        events.append(stream.next())
    assert len(events) == expected_events
    return result, events


class Vendor:
    def __init__(self):
        self.calls = []

    def query(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        if endpoint == "data_pool":
            return {"tables": [{"table": {"p03291_f002": ["600000.SH", "000001.SZ"]}}]}
        if endpoint == "high_frequency":
            code = payload["codes"]
            times = [f"{DAY.isoformat()} 10:00", f"{DAY.isoformat()} 10:05"]
            return {
                "tables": [
                    {
                        "thscode": code,
                        "time": times,
                        "table": {
                            "open": [200, 201],
                            "high": [203, 204],
                            "low": [199, 200],
                            "close": [201, 202],
                            "volume": [400, 350],
                        },
                    }
                ]
            }
        if endpoint == "cmd_history_quotation":
            indicators = payload["indicators"]
            codes = payload["codes"].split(",")
            if indicators == "amount":
                return {
                    "tables": [
                        {
                            "thscode": code,
                            "time": [DAY.isoformat()],
                            "table": {"amount": [1234]},
                        }
                        for code in codes
                    ]
                }
            if indicators == "open,high,low,close,volume,amount":
                code = payload["codes"]
                return {
                    "tables": [
                        {
                            "thscode": code,
                            "time": [DAY.isoformat()],
                            "table": {
                                "open": [4000],
                                "high": [4050],
                                "low": [3990],
                                "close": [4040],
                                "volume": [100],
                                "amount": [120000],
                            },
                        }
                    ]
                }
            return {
                "tables": [
                    {
                        "thscode": code,
                        "time": [DAY.isoformat()],
                        "table": {
                            "open": [200],
                            "high": [203],
                            "low": [199],
                            "close": [201],
                            "volume": [0],
                        },
                    }
                    for code in codes
                ]
            }
        if endpoint == "basic_data_service":
            indicators = [item["indicator"] for item in payload["indipara"]]
            codes = payload["codes"].split(",")
            if "ths_transaction_procedure_rate_future" in indicators:
                return economic_response(fixed=None)
            if "ths_open_interest_future" not in indicators:
                return {
                    "tables": [
                        {
                            "thscode": code,
                            "table": {
                                "ths_contract_listed_date_future": ["2026-04-20"],
                                "ths_last_td_date_future": ["20261218"],
                            },
                        }
                        for code in codes
                    ]
                }
            return {
                "tables": [
                    {
                        "thscode": code,
                        "table": {
                            "ths_open_interest_future": [0],
                            "ths_settle_adj_future": [202],
                            "ths_contract_listed_date_future": ["2026-04-20"],
                            "ths_last_td_date_future": ["20261218"],
                            "ths_contract_multiplier": [300],
                            "ths_contract_long_deposit_future": [12.0],
                            "ths_contract_short_deposit_future": [14.0],
                            "ths_hedging_contract_long_deposit_future": [0.1],
                            "ths_hedging_contract_short_deposit_future": [0.08],
                        },
                    }
                    for code in codes
                ]
            }
        raise AssertionError((endpoint, payload))


def make_enumeration(day, product, symbols):
    rows = [
        "instrument,openprice,highest,lowest,lastprice,updown,bprice,bamount,sprice,samount,volume,position"
    ]
    rows.extend(
        f"{symbol.removesuffix('.CFE')},100,110,90,100,0,99,1,101,1,10,20" for symbol in symbols
    )
    document = "\n".join(rows) + "\n"
    value = CatalogEnumeration(
        source="cffex-exchange-quote",
        day=day,
        product=product,
        source_modified_at=datetime(2026, 12, 4, 8, tzinfo=UTC),
        observed_at=datetime(2026, 12, 4, 9, tzinfo=UTC),
        document=document,
        content_length=len(document.encode()),
        transport_security="explicit-trusted-plaintext-cffex-http",
    )
    proof = hmac.new(_ACQUISITION_KEY, _acquisition_payload(value), hashlib.sha256).hexdigest()
    return value.model_copy(update={"acquisition_proof": proof})


def test_entry_points_discover_same_objects_without_settings_or_credentials(monkeypatch):
    plugin_eps = [
        ep
        for ep in entry_points(group=PROVIDER_ENTRY_POINT_GROUP)
        if ep.value.startswith("joseph_dal_ifind.")
    ]
    assert {ep.name for ep in plugin_eps} == set(EXPECTED)
    for ep in plugin_eps:
        declared = ep.load()
        assert declared is providers.DAL_PROVIDERS[ep.name]
        assert isinstance(declared, RowProviderFactory)
        assert declared.provider_id == ep.name
        assert declared.capability_id == EXPECTED[ep.name]

    monkeypatch.setattr(
        "joseph_api.resolve_auth", lambda *a, **kw: pytest.fail("discovery read credentials")
    )
    monkeypatch.setattr(
        client, "_post", lambda *a, **kw: pytest.fail("discovery contacted the vendor")
    )
    registrations = discover_batch_providers(
        [providers], schemas=default_registry(), controlled=True
    )
    assert set(registrations) == set(EXPECTED)
    for name, registration in registrations.items():
        declaration = registration.capabilities[EXPECTED[name]]
        assert declaration.capability_id == EXPECTED[name]
        assert declaration.schema_version == "1"
        if name == "ifind_contract_bars":
            assert registration.provider.row_spec.supported_intervals == (1, 5)
        elif name == "ifind_index_bars":
            assert registration.provider.row_spec.supported_intervals == (5,)
    assert registrations["ifind_contract_authority"].transports == ("file",)
    assert registrations["ifind_member_positions"].transports == ("file",)


@pytest.mark.parametrize(
    ("provider_id", "capability", "cell", "message"),
    [
        (
            "ifind_contract_day",
            FUTURE_BAR,
            CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF"),
            "contracts_by_day",
        ),
        (
            "ifind_contract_bars",
            FUTURE_BAR_MINUTE,
            CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5),
            "contracts_by_day",
        ),
        (
            "ifind_execution_costs",
            EXECUTION_COSTS,
            CoverageCell(EXECUTION_COSTS, DAY, None),
            "contracts_by_day",
        ),
        (
            "ifind_index_constituents",
            INDEX_CONSTITUENTS,
            CoverageCell(INDEX_CONSTITUENTS, CONST_DAY, INDEX),
            "index_codes",
        ),
        (
            "ifind_member_positions",
            FUTURE_MEMBER_POSITIONS,
            CoverageCell(FUTURE_MEMBER_POSITIONS, date.fromisoformat(MEMBER_DAY), "CFFEX.IH2501"),
            "paths, mapping and qualification_digest",
        ),
    ],
)
def test_unconfigured_settings_validate_before_credentials_or_io(
    monkeypatch, provider_id, capability, cell, message
):
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *a, **kw: pytest.fail("unconfigured fetch read credentials"),
    )
    registration = discover(provider_id)
    with pytest.raises(ValueError, match=message):
        registration.provider.row_spec.fetch(frozenset({cell}))


@pytest.mark.parametrize(
    "provider_id", ["ifind_contract_day", "ifind_contract_bars", "ifind_execution_costs"]
)
def test_contract_plan_identity_is_stable_and_rejects_duplicates(provider_id):
    def source(codes):
        settings = {provider_id: {"contracts_by_day": {DAY.isoformat(): codes}}}
        return discover(provider_id, settings).provider.row_spec.source_identity

    codes = ["IF2612.CFE", "IC2612.CFE"]
    assert source(codes) == source(codes[::-1])
    assert source(codes) != source(codes[:1])
    with pytest.raises(ProviderDiscoveryError):
        source(codes[:1] * 2)


def test_invalid_contract_plan_date_preserves_factory_errors():
    settings = {"contracts_by_day": {"invalid": ["IF2612.CFE"]}}
    with pytest.raises(ValueError, match="ISO dates"):
        providers._create_contract_day(credentials=None, **settings)
    with pytest.raises(TypeError, match="ISO dates"):
        providers.costs._create(credentials=None, **settings)


@pytest.mark.parametrize(
    ("provider_id", "settings"),
    [
        ("ifind_contract_day", {"contracts_by_day": ["IF2612.CFE"]}),
        ("ifind_contract_bars", {"session_start": "25:00"}),
        ("ifind_index_bars", {"session_end": "09:10", "session_start": "09:20"}),
        ("ifind_execution_costs", {"historical_database": "yes"}),
        ("ifind_index_constituents", {"index_codes": {"x": "bad"}}),
        ("ifind_member_positions", {"paths": "not-a-list"}),
    ],
)
def test_provided_invalid_settings_rejected_at_discovery(provider_id, settings):
    with pytest.raises(ProviderDiscoveryError):
        discover(provider_id, {provider_id: settings})


@pytest.mark.parametrize(
    ("provider_id", "capability", "cell"),
    [
        (
            "ifind_contract_bars",
            FUTURE_BAR_MINUTE,
            CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 3),
        ),
        ("ifind_index_bars", SPOT_BAR_MINUTE, CoverageCell(SPOT_BAR_MINUTE, DAY, INDEX, 3)),
    ],
)
def test_minute_interval_rejection_via_dal_validation(provider_id, capability, cell):
    registration = discover(provider_id)
    with pytest.raises((RowProviderError, ValueError), match="unsupported minute interval"):
        preflight({cell}, SourceSpec(registration.provider), persist_manifest=False)
    with pytest.raises(ValueError, match="minute interval"):
        CoverageCell(capability, DAY, cell.symbol)


def test_minute_contract_bars_decode_with_explicit_interval(monkeypatch, tmp_path):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    settings = {
        "ifind_contract_bars": {
            "contracts_by_day": {DAY.isoformat(): [CODE]},
            "historical_database": True,
        }
    }
    registration = discover("ifind_contract_bars", settings)
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)
    result, events = ingest_and_stream(
        registration, FUTURE_BAR_MINUTE, {cell}, tmp_path, expected_events=2
    )
    revision = result.revisions[0].revision
    assert registration.provider.coverage(revision).cells == {cell}
    assert all(row["interval"] == 5 and row["subject"] == "CFFEX.IF" for row in events)
    assert {row["instrument"] for row in events} == {"CFFEX.IF2612"}
    for row in events:
        assert all(row[field] is not None for field in ("open", "high", "low", "close", "volume"))
        assert row["known_at"] == row["bar_timestamp"]
        assert (
            row["availability_convention"] == "historical-viewpoint-bar-end-not-real-time-arrival"
        )
    assert any(call[0] == "high_frequency" for call in vendor.calls)


def test_minute_index_bars_are_exchange_qualified_and_not_tradable_spot(monkeypatch, tmp_path):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    settings = {"ifind_index_bars": {"historical_database": True}}
    registration = discover("ifind_index_bars", settings)
    cell = CoverageCell(SPOT_BAR_MINUTE, DAY, INDEX, 5)
    result, events = ingest_and_stream(
        registration, SPOT_BAR_MINUTE, {cell}, tmp_path, expected_events=2
    )
    revision = result.revisions[0].revision
    assert registration.provider.coverage(revision).cells == {cell}
    for row in events:
        assert row["instrument"] == INDEX and row["interval"] == 5
        assert row["asset_type"] == "INDEX" and row["tradable"] is False
    bare = discover("ifind_index_bars", {"ifind_index_bars": {"historical_database": True}})
    with pytest.raises(ValueError, match="exchange-qualified"):
        bare.provider.row_spec.fetch({CoverageCell(SPOT_BAR_MINUTE, DAY, "000300", 5)})


def test_contract_day_provider_terms_amount_and_historical_clock(monkeypatch, tmp_path):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    settings = {
        "ifind_contract_day": {
            "contracts_by_day": {DAY.isoformat(): [CODE]},
            "historical_database": True,
        }
    }
    registration = discover("ifind_contract_day", settings)
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    _, events = ingest_and_stream(registration, FUTURE_BAR, {cell}, tmp_path)
    row = events[0]
    assert row["product"] == "CFFEX.IF" and row["symbol"] == "CFFEX.IF2612"
    assert row["amount"] == 1234 and row["amount_basis"] == "vendor_reported"
    assert row["known_at"] == datetime.fromisoformat("2026-12-04T17:00:00+08:00")
    assert row["listing_date"] == date(2026, 4, 20)
    assert row["maturity_date"] == date(2026, 12, 18)
    assert row["multiplier"] == 300.0 and row["margin_rate"] is None
    assert "margin_rate" in row["missing"]
    margins = ("margin_rate_long", "margin_rate_short")
    margins += ("hedge_margin_rate_long", "hedge_margin_rate_short")
    assert [row[name] for name in margins] == [0.12, 0.14, 0.1, 0.08]
    assert all(row["field_known_at"][name] == row["known_at"] for name in margins)
    assert not set(margins) & set(row["missing"])
    previous = providers._digest_identity(
        "ifind_contract_day",
        {
            "contracts_by_day": providers._plan_identity(
                providers._parse_plan(settings["ifind_contract_day"]["contracts_by_day"])
            ),
            "historical_database": True,
            "commodity_history": providers._commodity_source_identity(),
            "product_identity_version": providers.PRODUCT_IDENTITY_VERSION,
            "cell_source_version": providers.DIRECT_PHYSICAL_IDENTITY_VERSION,
        },
    )
    assert registration.provider.row_spec.source_identity != previous


def test_contract_observation_provider_keeps_field_clocks(monkeypatch, tmp_path):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    settings = {"ifind_contract_observation": {"historical_database": True}}
    registration = discover("ifind_contract_observation", settings)
    cell = CoverageCell(CONTRACT_OBSERVATION, DAY, "CFFEX.IF2612")
    _, events = ingest_and_stream(registration, CONTRACT_OBSERVATION, {cell}, tmp_path)
    row = events[0]
    assert row["symbol"] == "CFFEX.IF2612"
    assert row["open_interest"] == 0 and row["volume"] == 0.0
    assert row["known_at"] == datetime.fromisoformat("2026-12-04T17:00:00+08:00")
    assert set(row["field_known_at"]) == {"open_interest", "volume", "close"}
    assert registration.provider.row_spec.cell_key(row) == cell
    assert {payload.get("codes") for _, payload in vendor.calls} == {CODE}


def test_contract_observation_rejects_raw_vendor_cell_before_credentials(monkeypatch):
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *a, **k: pytest.fail("raw observation cell resolution read credentials"),
    )
    registration = discover(
        "ifind_contract_observation",
        {"ifind_contract_observation": {"historical_database": True}},
    )
    with pytest.raises(ValueError, match="canonical physical|raw vendor"):
        registration.provider.row_spec.fetch(
            frozenset({CoverageCell(CONTRACT_OBSERVATION, DAY, CODE)})
        )


def test_contract_catalog_provider_and_complete_empty_cell(monkeypatch, tmp_path):
    monkeypatch.setattr(IfindClient, "_query", Vendor().query)
    monkeypatch.setattr(
        IfindClient,
        "_fetch_exchange_enumeration",
        lambda self, day, product: make_enumeration(
            day, product, [CODE] if product == "CFFEX.IF" else []
        ),
    )
    settings = {"ifind_contract_catalog": {"trusted_cffex_http": True}}
    registration = discover("ifind_contract_catalog", settings)
    cell = CoverageCell(FUTURE_CONTRACT_CATALOG, CAT_DAY, "CFFEX.IF")
    _, events = ingest_and_stream(registration, FUTURE_CONTRACT_CATALOG, {cell}, tmp_path)
    row = events[0]
    assert row["product"] == "CFFEX.IF" and row["symbol"] == "CFFEX.IF2612"
    assert row["listing_date"] == date(2026, 4, 20)
    assert row["maturity_date"] == date(2026, 12, 18)
    assert row["known_at"].tzinfo is not None
    empty_cell = CoverageCell(FUTURE_CONTRACT_CATALOG, CAT_DAY, "CFFEX.IM")
    empty_reg = discover("ifind_contract_catalog", settings)
    source = _BatchSource(
        empty_reg,
        empty_reg.capabilities[FUTURE_CONTRACT_CATALOG],
        "local_first",
        tmp_path / "empty-work",
        tmp_path / "empty-target",
        on_gap="reject",
    )
    (root,) = tuple(source.acquire(frozenset({empty_cell})))
    result = preflight(
        {empty_cell},
        SourceSpec(source, revisions=(root,)),
        persist_manifest=False,
    )
    assert result.revisions[0].revision is not None
    assert (
        list(empty_reg.provider.iter_events(result.revisions[0].revision, FUTURE_CONTRACT_CATALOG))
        == []
    )


def _catalog_preflight(monkeypatch, tmp_path, cells):
    monkeypatch.setattr(IfindClient, "_query", Vendor().query)
    monkeypatch.setattr(
        IfindClient,
        "_fetch_exchange_enumeration",
        lambda self, day, product: make_enumeration(
            day, product, [CODE] if product == "CFFEX.IF" else []
        ),
    )
    registration = discover(
        "ifind_contract_catalog", {"ifind_contract_catalog": {"trusted_cffex_http": True}}
    )
    source = _BatchSource(
        registration,
        registration.capabilities[FUTURE_CONTRACT_CATALOG],
        "local_first",
        tmp_path / "work",
        tmp_path / "target",
        on_gap="reject",
    )
    roots = tuple(source.acquire(frozenset(cells)))
    return preflight(set(cells), SourceSpec(source, revisions=roots), persist_manifest=False)


def test_catalog_completeness_reaches_dal_admission(monkeypatch, tmp_path):
    from joseph_dal.universe_filter import admitted_catalog

    dated = CoverageCell(FUTURE_CONTRACT_CATALOG, CAT_DAY, "CFFEX.IF")
    empty = CoverageCell(FUTURE_CONTRACT_CATALOG, CAT_DAY, "CFFEX.IM")
    result = _catalog_preflight(monkeypatch, tmp_path, {dated, empty})
    cutoff = datetime.now(UTC) + timedelta(days=1)
    rows, _ = admitted_catalog(result, dated, cutoff)
    assert [row["symbol"] for row in rows] == ["CFFEX.IF2612"]
    assert admitted_catalog(result, empty, cutoff)[0] == []
    with pytest.raises(ValueError, match="invalid catalog completeness evidence"):
        admitted_catalog(result, dated, datetime(2026, 12, 4, 0, tzinfo=UTC))


def test_catalog_completeness_missing_row_fails_closed():
    from joseph_dal_ifind import row_fetch

    cell = CoverageCell(FUTURE_CONTRACT_CATALOG, CAT_DAY, "CFFEX.IF")
    other = CoverageCell(FUTURE_CONTRACT_CATALOG, CAT_DAY, "CFFEX.IM")
    enumeration = make_enumeration(CAT_DAY, "CFFEX.IF", [])
    sample = SimpleNamespace(
        rows=(),
        completeness=(
            SimpleNamespace(day=CAT_DAY, product="CFFEX.IM", known_at=datetime.now(UTC)),
        ),
        enumerations=(enumeration,),
    )
    client_stub = SimpleNamespace(fetch_catalog=lambda day, product, **kwargs: sample)
    with pytest.raises(ValueError, match="exactly one completeness row"):
        row_fetch.fetch_catalog_result({cell}, client=client_stub)
    assert other.symbol == "CFFEX.IM"


def test_contract_catalog_source_identity_is_versioned():
    registration = discover("ifind_contract_catalog")
    legacy = providers._digest_identity("ifind_contract_catalog", {"historical_database": False})
    assert registration.provider.row_spec.source != legacy


def test_calendar_provider_decodes_calendar_rows(monkeypatch, tmp_path):
    known = datetime(2026, 12, 3, 18, tzinfo=day_tz())
    row = CalendarRow(day=DAY, is_trading=True, timestamp=known, known_at=known)
    sample = SimpleNamespace(
        rows=(row,),
        observed_at=datetime(2026, 12, 5, tzinfo=UTC),
        availability_convention="observed",
        marketcode="212020001",
        evidence=(),
    )
    monkeypatch.setattr(IfindClient, "fetch_calendar", lambda self, start, end, **kwargs: sample)
    registration = discover("ifind_calendar", {"ifind_calendar": {}})
    cell = CoverageCell(TRADING_CALENDAR, DAY, None)
    _, events = ingest_and_stream(registration, TRADING_CALENDAR, {cell}, tmp_path)
    assert events[0]["is_trading"] is True
    assert datetime.fromisoformat(events[0]["timestamp"]) == known


def day_tz():
    from datetime import timezone

    return timezone(timedelta(hours=8))


def test_execution_costs_provider_rows_reach_cost_inputs(monkeypatch, tmp_path):
    monkeypatch.setattr(IfindClient, "_query", Vendor().query)
    settings = {
        "ifind_execution_costs": {
            "contracts_by_day": {DAY.isoformat(): list(CODES)},
            "historical_database": True,
        }
    }
    registration = discover("ifind_execution_costs", settings)
    cell = CoverageCell(EXECUTION_COSTS, DAY, None)
    result, events = ingest_and_stream(
        registration, EXECUTION_COSTS, {cell}, tmp_path, expected_events=2
    )
    costs = ExecutionCostInputs(result.revisions[0].revision)
    assert costs.fee("CFFEX.IF2612", DAY, datetime(2026, 12, 4, 2, tzinfo=UTC)).rate == 0.000023
    assert all("provenance" in row for row in events)


def test_spot_bar_index_daily_is_index_identity_and_distinct_from_tradable(monkeypatch, tmp_path):
    monkeypatch.setattr(IfindClient, "_query", Vendor().query)
    registration = discover("ifind_index_daily_bars")
    cell = CoverageCell(SPOT_BAR, DAY, INDEX)
    _, events = ingest_and_stream(registration, SPOT_BAR, {cell}, tmp_path)
    row = events[0]
    assert row["symbol"] == INDEX and row["asset_type"] == "INDEX"
    assert row["tradable"] is False and row["known_at"].tzinfo is not None
    assert set(row["missing"]) == {"adj_close", "dividend", "split", "payment"}
    with pytest.raises(ValueError, match="exchange-qualified"):
        registration.provider.row_spec.fetch({CoverageCell(SPOT_BAR, DAY, "000300")})


def test_index_constituents_provider_snapshot_identity_and_gap(monkeypatch, tmp_path):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    settings = {"ifind_index_constituents": {"index_codes": {INDEX: INDEX}}}
    registration = discover("ifind_index_constituents", settings)
    cell = CoverageCell(INDEX_CONSTITUENTS, CONST_DAY, INDEX)
    _, events = ingest_and_stream(registration, INDEX_CONSTITUENTS, {cell}, tmp_path)
    row = events[0]
    assert row["symbol"] == INDEX and row["provider_code"] == "001005290"
    assert row["membership"]["complete"] is False
    assert row["membership"]["known_at"] is None
    assert row["weights"] is None and row["missing"] == ["weights"]
    assert row["known_at"].tzinfo is not None
    other = discover(
        "ifind_index_constituents",
        {"ifind_index_constituents": {"index_codes": {INDEX: "000016.SH"}}},
    )
    assert other.provider.row_spec.source != registration.provider.row_spec.source


def test_member_positions_provider_reads_retained_files_without_live_calls(tmp_path):
    raw, receipt = capture("1001", 1)
    path = tmp_path / "member.json"
    path.write_bytes(raw)
    path.with_suffix(".meta").write_text(json.dumps(receipt))
    settings = {
        "ifind_member_positions": {
            "paths": [str(path)],
            "mapping": {MEMBER_DAY: "IH2501"},
            "qualification_digest": "a" * 64,
        }
    }
    registration = discover("ifind_member_positions", settings)
    cell = CoverageCell(FUTURE_MEMBER_POSITIONS, date.fromisoformat(MEMBER_DAY), "CFFEX.IH2501")
    _, events = ingest_and_stream(registration, FUTURE_MEMBER_POSITIONS, {cell}, tmp_path)
    row = events[0]
    assert row["symbol"] == "CFFEX.IH2501"
    assert row["long"]["outcome"] == "unproven"
    assert set(row["missing"]) == {"report_at", "available_at", "availability_evidence_sha256"}
    assert row["known_at"].tzinfo is not None


def test_authority_fixture_passes_and_mismatches_fail(tmp_path):
    source_root = tmp_path / "source"
    source_record = publish_revision(
        _FileExport(b"source", "future-bar", "1", "fixture", "source"),
        FUTURE_BAR,
        None,
        source_root,
        receipt_name="receipt.json",
    )
    lineage = authority_lineage([source_record])
    root = tmp_path / "authority"
    record = _publish_authority(root, lineage, source="ifind-contract-authority")
    providers_found = discover_batch_providers(
        [providers], schemas=default_registry(), controlled=True
    )
    context = resolve_authority(
        sources={FUTURE_CONTRACT_AUTHORITY: ["ifind_contract_authority"]},
        providers=providers_found,
        revisions={FUTURE_CONTRACT_AUTHORITY: [root]},
        base_dir=tmp_path,
        cache_dir=tmp_path / "cache",
    )
    assert context is not None
    assert context.revision.record == record
    assert context.provenance()["capability"] == FUTURE_CONTRACT_AUTHORITY

    source = admit_receipt_file(source_root, "receipt.json", source_record)
    authority = admit_receipt_file(root, "receipt.json", record)
    validate_authority(authority, [source], path="lineage.json")

    wrong_source = tmp_path / "wrong-source"
    _publish_authority(wrong_source, lineage, source="foreign-authority")
    with pytest.raises((AdmissionError, RevisionVerificationError, ValueError), match="match"):
        resolve_authority(
            sources={FUTURE_CONTRACT_AUTHORITY: ["ifind_contract_authority"]},
            providers=providers_found,
            revisions={FUTURE_CONTRACT_AUTHORITY: [wrong_source]},
            base_dir=tmp_path,
            cache_dir=tmp_path / "cache",
        )

    wrong_capability = tmp_path / "wrong-capability"
    _publish_authority(
        wrong_capability,
        lineage,
        capability=FUTURE_BAR,
        source="ifind-contract-authority",
    )
    with pytest.raises((AdmissionError, RevisionVerificationError, ValueError), match="authority"):
        resolve_authority(
            sources={FUTURE_CONTRACT_AUTHORITY: ["ifind_contract_authority"]},
            providers=providers_found,
            revisions={FUTURE_CONTRACT_AUTHORITY: [wrong_capability]},
            base_dir=tmp_path,
            cache_dir=tmp_path / "cache",
        )

    malformed = tmp_path / "malformed"
    _publish_authority(malformed, b'{"derived_from":[]}', source="ifind-contract-authority")
    with pytest.raises((AdmissionError, RevisionVerificationError, ValueError), match="lineage"):
        resolve_authority(
            sources={FUTURE_CONTRACT_AUTHORITY: ["ifind_contract_authority"]},
            providers=providers_found,
            revisions={FUTURE_CONTRACT_AUTHORITY: [malformed]},
            base_dir=tmp_path,
            cache_dir=tmp_path / "cache",
        )

    unlisted_root = tmp_path / "unlisted"
    other_source = tmp_path / "other-source"
    other_record = publish_revision(
        _FileExport(b"other", "future-bar", "1", "fixture", "other"),
        FUTURE_BAR,
        None,
        other_source,
        receipt_name="receipt.json",
    )
    _publish_authority(
        unlisted_root,
        authority_lineage([other_record]),
        source="ifind-contract-authority",
    )
    unlisted = admit_receipt_file(unlisted_root, "receipt.json")
    with pytest.raises(RevisionVerificationError, match="not listed"):
        validate_authority(unlisted, [source], path="lineage.json")


class _FileExport:
    def __init__(self, data, capability, schema_version, source, revision_id):
        self.data = data
        self.capability = capability
        self.schema_version = schema_version
        self.source = source
        self.revision_id = revision_id

    def export(self, capability, window, out_dir):
        (out_dir / "data").write_bytes(self.data)
        files = (
            RevisionFile(
                path="data", size=len(self.data), digest=hashlib.sha256(self.data).hexdigest()
            ),
        )
        digest = RevisionRecord.compute_content_digest(
            self.capability, self.schema_version, self.source, files
        )
        return RevisionRecord(
            capability_id=self.capability,
            schema_version=self.schema_version,
            source=self.source,
            revision_id=self.revision_id,
            content_digest=digest,
            files=files,
        )


def _publish_authority(root, lineage, *, source, capability=FUTURE_CONTRACT_AUTHORITY):
    class AuthorityExport:
        def export(self, requested_capability, window, out_dir):
            (out_dir / "lineage.json").write_bytes(lineage)
            files = (
                RevisionFile(
                    path="lineage.json",
                    size=len(lineage),
                    digest=hashlib.sha256(lineage).hexdigest(),
                ),
            )
            digest = RevisionRecord.compute_content_digest(capability, "1", source, files)
            return RevisionRecord(
                capability_id=capability,
                schema_version="1",
                source=source,
                revision_id="authority",
                content_digest=digest,
                files=files,
            )

    return publish_revision(AuthorityExport(), capability, None, root, receipt_name="receipt.json")


def test_authority_admission_binds_lineage_to_admitted_source(monkeypatch, tmp_path):
    monkeypatch.setattr(IfindClient, "_query", Vendor().query)
    settings = {
        "ifind_contract_day": {
            "contracts_by_day": {DAY.isoformat(): [CODE]},
            "historical_database": True,
        }
    }
    day_reg = discover("ifind_contract_day", settings)
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    source = _BatchSource(
        day_reg,
        day_reg.capabilities[FUTURE_BAR],
        "local_first",
        tmp_path / "source-work",
        tmp_path / "source-target",
        on_gap="reject",
    )
    (source_root,) = tuple(source.acquire(frozenset({cell})))
    source_record = admit_receipt_file(source_root, "receipt.json").record

    authority_root = tmp_path / "authority"
    _publish_authority(
        authority_root,
        authority_lineage([source_record]),
        source="ifind-contract-authority",
    )
    registrations = discover_batch_providers(
        [providers],
        schemas=default_registry(),
        provider_settings=settings,
        explicit={"refresh_token": "fake"},
        controlled=True,
    )
    request = AdmissionRequest(
        demands={FUTURE_BAR: {cell}},
        sources={
            FUTURE_BAR: ["ifind_contract_day"],
            FUTURE_CONTRACT_AUTHORITY: ["ifind_contract_authority"],
        },
        providers=registrations,
        work_dir=tmp_path / "admit",
        revisions={
            FUTURE_BAR: [source_root],
            FUTURE_CONTRACT_AUTHORITY: [authority_root],
        },
    )
    result = admit_capabilities(request)
    assert result.authority is not None
    assert result.capability(FUTURE_BAR).scope == frozenset({cell})

    other_root = tmp_path / "other-source"
    other_record = publish_revision(
        _FileExport(b"other", FUTURE_BAR, "1", "fixture", "other"),
        FUTURE_BAR,
        None,
        other_root,
        receipt_name="receipt.json",
    )
    unlisted_root = tmp_path / "unlisted-authority"
    _publish_authority(
        unlisted_root,
        authority_lineage([other_record]),
        source="ifind-contract-authority",
    )
    request_unlisted = AdmissionRequest(
        demands={FUTURE_BAR: {cell}},
        sources={
            FUTURE_BAR: ["ifind_contract_day"],
            FUTURE_CONTRACT_AUTHORITY: ["ifind_contract_authority"],
        },
        providers=registrations,
        work_dir=tmp_path / "admit-unlisted",
        revisions={
            FUTURE_BAR: [source_root],
            FUTURE_CONTRACT_AUTHORITY: [unlisted_root],
        },
    )
    with pytest.raises(AdmissionError, match="not listed"):
        admit_capabilities(request_unlisted)


def test_index_constituents_pinned_dal_reader_decodes_standard_rows(monkeypatch, tmp_path):
    monkeypatch.setattr(IfindClient, "_query", Vendor().query)
    settings = {"ifind_index_constituents": {"index_codes": {INDEX: INDEX}}}
    registration = discover("ifind_index_constituents", settings)
    cell = CoverageCell(INDEX_CONSTITUENTS, CONST_DAY, INDEX)
    source = _BatchSource(
        registration,
        registration.capabilities[INDEX_CONSTITUENTS],
        "local_first",
        tmp_path / "work",
        tmp_path / "target",
        on_gap="reject",
    )
    (root,) = tuple(source.acquire(frozenset({cell})))
    directory = IndexDirectory(
        version="1",
        mappings=(
            IndexMapping(
                index_id=INDEX,
                issuer="TEST",
                venue="SSE",
                source=registration.capabilities[INDEX_CONSTITUENTS].source,
                code="001005290",
                valid_from=date(2000, 1, 1),
            ),
        ),
    )
    coordinate = IndexConstituentCoordinate(
        index=INDEX, session=CONST_DAY, cutoff=datetime(2024, 1, 1, tzinfo=UTC)
    )
    result = read_index_constituents(
        [coordinate],
        directory,
        registration,
        work_dir=tmp_path / "read",
        revisions=(root,),
    )
    assert result.cells[0].gap == "incomplete_membership"
    assert result.cells[0].members == ()


@pytest.mark.parametrize(
    ("provider_id", "capability", "cells"),
    [
        (
            "ifind_contract_day",
            FUTURE_BAR,
            [CoverageCell(FUTURE_BAR, DAY, "DCE.i2503")],
        ),
        (
            "ifind_contract_day",
            FUTURE_BAR,
            [CoverageCell(FUTURE_BAR, DAY, "SHFE.cu2503")],
        ),
        (
            "ifind_contract_day",
            FUTURE_BAR,
            [
                CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612"),
                CoverageCell(FUTURE_BAR, DAY, "DCE.i2503"),
            ],
        ),
        (
            "ifind_contract_observation",
            CONTRACT_OBSERVATION,
            [CoverageCell(CONTRACT_OBSERVATION, DAY, "DCE.i2503")],
        ),
        (
            "ifind_contract_observation",
            CONTRACT_OBSERVATION,
            [CoverageCell(CONTRACT_OBSERVATION, DAY, "SHFE.cu2503")],
        ),
        (
            "ifind_contract_observation",
            CONTRACT_OBSERVATION,
            [
                CoverageCell(CONTRACT_OBSERVATION, DAY, "CFFEX.IF2612"),
                CoverageCell(CONTRACT_OBSERVATION, DAY, "DCE.i2503"),
            ],
        ),
        (
            "ifind_contract_catalog",
            FUTURE_CONTRACT_CATALOG,
            [CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "DCE.m")],
        ),
        (
            "ifind_contract_catalog",
            FUTURE_CONTRACT_CATALOG,
            [CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "SHFE.rb")],
        ),
        (
            "ifind_contract_catalog",
            FUTURE_CONTRACT_CATALOG,
            [
                CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.IF"),
                CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "DCE.m"),
            ],
        ),
    ],
)
def test_unverified_commodity_production_requests_fail_before_side_effects(
    monkeypatch, provider_id, capability, cells
):
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *a, **k: pytest.fail("unverified production request resolved credentials"),
    )
    monkeypatch.setattr(
        providers,
        "IfindClient",
        lambda *a, **k: pytest.fail("unverified production request constructed a real client"),
    )
    monkeypatch.setattr(
        client,
        "_post",
        lambda *a, **k: pytest.fail("unverified production request used transport"),
    )
    settings = {
        "ifind_contract_day": {
            "contracts_by_day": {
                DAY.isoformat(): [
                    "IF2612.CFE",
                    "M2503.DCE",
                    "RB2503.SHF",
                    "I2503.DCE",
                    "CU2503.SHF",
                ]
            }
        },
        "ifind_contract_observation": {},
        "ifind_contract_catalog": {"trusted_cffex_http": True},
    }
    registration = discover(provider_id, settings)
    with pytest.raises(ValueError, match="CFFEX|canonical|unsupported"):
        registration.provider.row_spec.fetch(frozenset(cells))


@pytest.mark.parametrize("cell_symbol", ["CFFEX.IF2612", "CFFEX.IF"])
def test_cffex_only_request_ignores_unused_commodity_configuration(
    monkeypatch, tmp_path, cell_symbol
):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    registration = discover(
        "ifind_contract_day",
        {
            "ifind_contract_day": {
                "contracts_by_day": {DAY.isoformat(): ["IF2612.CFE", "M2503.DCE", "RB2503.SHF"]},
                "historical_database": True,
            }
        },
    )
    cell = CoverageCell(FUTURE_BAR, DAY, cell_symbol)
    _, events = ingest_and_stream(registration, FUTURE_BAR, {cell}, tmp_path)
    assert events[0]["symbol"] == "CFFEX.IF2612"
    if cell_symbol == "CFFEX.IF":
        assert events[0]["subject"] == "CFFEX.IF"
    else:
        assert "subject" not in events[0]


@pytest.mark.parametrize("provider_id", ["ifind_contract_bars", "ifind_execution_costs"])
def test_other_cffex_providers_do_not_accept_commodity_plans(provider_id):
    with pytest.raises(
        (ValueError, ProviderDiscoveryError), match="CFFEX|physical|invalid settings"
    ):
        discover(
            provider_id,
            {provider_id: {"contracts_by_day": {DAY.isoformat(): ["M2503.DCE"]}}},
        )


@pytest.mark.parametrize("contract", ["I2503.DCE", "CU2503.SHF"])
def test_real_client_rejects_unverified_commodity_before_query(monkeypatch, contract):
    monkeypatch.setattr(
        IfindClient,
        "_query",
        lambda *a, **k: pytest.fail("unverified commodity reached the real client query"),
    )
    with pytest.raises(ValueError, match="CFFEX|unsupported"):
        IfindClient("fake").fetch_contract_day(DAY, contract)
    with pytest.raises(ValueError, match="CFFEX|unsupported"):
        IfindClient("fake").fetch_contract_days(DAY, (contract,))


def test_contract_day_rejects_raw_vendor_symbol_before_credentials(monkeypatch):
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *a, **k: pytest.fail("raw vendor symbol resolution read credentials"),
    )
    settings = {
        "ifind_contract_day": {
            "contracts_by_day": {DAY.isoformat(): [CODE]},
            "historical_database": True,
        }
    }
    registration = discover("ifind_contract_day", settings)
    with pytest.raises(ValueError, match="canonical physical|raw vendor"):
        registration.provider.row_spec.fetch(frozenset({CoverageCell(FUTURE_BAR, DAY, CODE)}))


def test_dual_contract_catalog_projection_and_product_and_physical_daily_cells(
    monkeypatch, tmp_path
):
    codes = (CODE, "IF2701.CFE")
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(
        client,
        "_post",
        lambda *a, **k: pytest.fail("offline regression contacted the vendor"),
    )
    monkeypatch.setattr(
        IfindClient,
        "_fetch_exchange_enumeration",
        lambda self, day, product: make_enumeration(
            day, product, list(codes) if product == "CFFEX.IF" else []
        ),
    )
    settings = {
        "ifind_contract_catalog": {"trusted_cffex_http": True},
        "ifind_contract_day": {
            "contracts_by_day": {DAY.isoformat(): list(codes)},
            "historical_database": True,
        },
        "ifind_contract_observation": {"historical_database": True},
    }
    registrations = discover_batch_providers(
        [providers],
        schemas=default_registry(),
        provider_settings=settings,
        explicit={"refresh_token": "fake"},
        controlled=True,
    )
    catalog_cell = CoverageCell(FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.IF")
    request = AdmissionRequest(
        demands={FUTURE_CONTRACT_CATALOG: {catalog_cell}},
        sources={
            FUTURE_CONTRACT_CATALOG: ["ifind_contract_catalog"],
            FUTURE_BAR: ["ifind_contract_day"],
            CONTRACT_OBSERVATION: ["ifind_contract_observation"],
        },
        providers=registrations,
        work_dir=tmp_path / "admission",
        cache_dir=tmp_path / "cache",
        context=AdmissionContext(
            project_catalog_to_future_bar=True,
            project_catalog_to_observation=True,
            session_days=frozenset({DAY}),
        ),
    )
    admitted = admit_capabilities(request)
    physical_cells = frozenset(
        CoverageCell(FUTURE_BAR, DAY, symbol) for symbol in ("CFFEX.IF2612", "CFFEX.IF2701")
    )
    observation_cells = frozenset(
        CoverageCell(CONTRACT_OBSERVATION, DAY, symbol)
        for symbol in ("CFFEX.IF2612", "CFFEX.IF2701")
    )
    assert admitted.derived_demands[FUTURE_BAR] == physical_cells
    assert admitted.derived_demands[CONTRACT_OBSERVATION] == observation_cells
    assert admitted.capability(FUTURE_BAR).scope == physical_cells
    assert admitted.capability(CONTRACT_OBSERVATION).scope == observation_cells

    stream = admitted.stream(FUTURE_BAR)
    physical_rows = []
    while stream.peek() is not None:
        physical_rows.append(stream.next())
    assert len(physical_rows) == 2
    assert {row["symbol"] for row in physical_rows} == {cell.symbol for cell in physical_cells}
    assert {row["product"] for row in physical_rows} == {"CFFEX.IF"}
    assert all("subject" not in row for row in physical_rows)

    observation_stream = admitted.stream(CONTRACT_OBSERVATION)
    observation_rows = []
    while observation_stream.peek() is not None:
        observation_rows.append(observation_stream.next())
    assert len(observation_rows) == 2
    assert {row["symbol"] for row in observation_rows} == {
        cell.symbol for cell in observation_cells
    }
    post_eod = datetime.fromisoformat("2026-12-04T17:00:00+08:00")
    observation_reg = registrations["ifind_contract_observation"]
    for row in observation_rows:
        assert row["known_at"] == post_eod
        assert set(row["field_known_at"]) == {"open_interest", "volume", "close"}
        assert all(clock == post_eod for clock in row["field_known_at"].values())
        assert observation_reg.provider.row_spec.cell_key(row) == CoverageCell(
            CONTRACT_OBSERVATION, DAY, row["symbol"]
        )
    daily_by_symbol = {row["symbol"]: row for row in physical_rows}
    observations_by_symbol = {row["symbol"]: row for row in observation_rows}
    assert (
        set(daily_by_symbol)
        == set(observations_by_symbol)
        == {
            "CFFEX.IF2612",
            "CFFEX.IF2701",
        }
    )
    for symbol in daily_by_symbol:
        assert daily_by_symbol[symbol]["known_at"] == post_eod
        assert observations_by_symbol[symbol]["known_at"] == post_eod
        assert observations_by_symbol[symbol]["open_interest"] == 0
        assert observations_by_symbol[symbol]["volume"] == 0.0
        assert observations_by_symbol[symbol]["close"] == 201.0
    assert ".CFE" not in " ".join(str(row["symbol"]) for row in (*physical_rows, *observation_rows))
    assert all("CFFEX." not in repr(payload) for _, payload in vendor.calls)

    reg = registrations["ifind_contract_day"]
    source = _BatchSource(
        reg,
        reg.capabilities[FUTURE_BAR],
        "local_first",
        tmp_path / "physical-work",
        tmp_path / "physical-target",
        on_gap="reject",
    )
    (root,) = tuple(source.acquire(physical_cells))
    revision = admit_receipt_file(root, "receipt.json")
    for cell in physical_cells:
        scoped = list(
            reg.provider.iter_events_scoped(revision, FUTURE_BAR, cells=frozenset({cell}))
        )
        assert len(scoped) == 1
        emitted_cell, _, row = scoped[0]
        assert emitted_cell == cell
        assert row["symbol"] == cell.symbol
        assert row["product"] == "CFFEX.IF"
        assert "subject" not in row
        assert reg.provider.row_spec.cell_key(row) == cell

    product_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    _, product_rows = ingest_and_stream(
        reg, FUTURE_BAR, {product_cell}, tmp_path / "product", expected_events=2
    )
    assert {row["symbol"] for row in product_rows} == {"CFFEX.IF2612", "CFFEX.IF2701"}
    assert all(
        row["product"] == "CFFEX.IF" and row["subject"] == "CFFEX.IF" for row in product_rows
    )
    for row in product_rows:
        assert reg.provider.row_spec.cell_key(row) == product_cell


def test_authority_required_context_rejects_missing_authority_but_ordinary_read_accepts(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(IfindClient, "_query", Vendor().query)
    settings = {
        "ifind_contract_day": {
            "contracts_by_day": {DAY.isoformat(): [CODE]},
            "historical_database": True,
        }
    }
    registration = discover("ifind_contract_day", settings)
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612")
    source = _BatchSource(
        registration,
        registration.capabilities[FUTURE_BAR],
        "local_first",
        tmp_path / "work",
        tmp_path / "target",
        on_gap="reject",
    )
    (root,) = tuple(source.acquire(frozenset({cell})))
    registrations = discover_batch_providers(
        [providers],
        schemas=default_registry(),
        provider_settings=settings,
        explicit={"refresh_token": "fake"},
        controlled=True,
    )
    ordinary = admit_capabilities(
        AdmissionRequest(
            demands={FUTURE_BAR: {cell}},
            sources={FUTURE_BAR: ["ifind_contract_day"]},
            providers=registrations,
            work_dir=tmp_path / "ordinary",
            revisions={FUTURE_BAR: [root]},
        )
    )
    assert ordinary.authority is None
    assert ordinary.capability(FUTURE_BAR).scope == frozenset({cell})
    with pytest.raises(AdmissionError, match="configure dal.sources.future-contract-authority"):
        admit_capabilities(
            AdmissionRequest(
                demands={FUTURE_BAR: {cell}},
                sources={FUTURE_BAR: ["ifind_contract_day"]},
                providers=registrations,
                work_dir=tmp_path / "required",
                revisions={FUTURE_BAR: [root]},
                context=AdmissionContext(authority_binding="futures"),
            )
        )


def test_calendar_cache_market_isolation_and_warm_reuse(monkeypatch, tmp_path):
    from joseph_dal.batch import select_preflight

    calls = []

    def query(self, endpoint, payload):
        calls.append((payload["marketcode"], payload["functionpara"]["mode"]))
        values = [
            d
            for d in ("2022-07-15", "2022-07-18")
            if payload["startdate"] <= d <= payload["enddate"]
        ]
        table = (
            {"time": values} if payload["functionpara"]["mode"] == "1" else {"count": len(values)}
        )
        return {"errorcode": 0, "tables": table}

    monkeypatch.setattr(IfindClient, "_query", query)
    cell = CoverageCell(TRADING_CALENDAR, date(2022, 7, 18), None)

    def run(market):
        reg = discover("ifind_calendar", {"ifind_calendar": {"marketcode": market}})
        return select_preflight(
            {cell},
            ["ifind_calendar"],
            {"ifind_calendar": reg},
            work_dir=tmp_path / "work",
            cache_dir=tmp_path / "cache",
            persist_manifest=False,
        )[1]

    first = run("212020001")
    assert first.manifest["status"] == "success" and len(calls) == 4
    assert run("212020001").manifest["status"] == "success" and len(calls) == 4
    assert run("212020003").manifest["status"] == "success" and len(calls) == 8
    assert {item[0] for item in calls[4:]} == {"212020003"}


@pytest.mark.parametrize("entry", ["factory", "direct"])
def test_calendar_both_entries_reject_old_cache_expand_and_uncached(entry, monkeypatch, tmp_path):
    from dataclasses import replace

    from joseph_dal.batch import select_preflight
    from joseph_dal.row_registration import register_row_provider

    from joseph_dal_ifind.row_fetch import register_calendar

    calls = []

    def query(self, endpoint, payload):
        calls.append(payload)
        dates = [
            d
            for d in ("2022-07-15", "2022-07-18", "2022-07-19")
            if payload["startdate"] <= d <= payload["enddate"]
        ]
        table = {"time": dates} if payload["functionpara"]["mode"] == "1" else {"count": len(dates)}
        return {"errorcode": 0, "tables": table}

    monkeypatch.setattr(IfindClient, "_query", query)
    reg = (
        discover("ifind_calendar", {"ifind_calendar": {}})
        if entry == "factory"
        else register_calendar(IfindClient("unused"))
    )
    old_identity = "ifind-calendar" if entry == "factory" else "ifind-calendar-rows"
    old = register_row_provider(
        replace(reg.provider.row_spec, source_identity=old_identity),
        registry=default_registry(),
    )
    provider_id = reg.provider_id
    first = CoverageCell(TRADING_CALENDAR, date(2022, 7, 18), None)
    second = CoverageCell(TRADING_CALENDAR, date(2022, 7, 19), None)

    def run(registration, cells, *, cache=True, suffix=""):
        return select_preflight(
            cells,
            [provider_id],
            {provider_id: registration},
            work_dir=tmp_path / ("work" + suffix),
            cache_dir=tmp_path / ("cache" + suffix),
            provider_settings={provider_id: {"cache": cache}},
            persist_manifest=False,
        )[1]

    assert run(old, {first}).manifest["status"] == "success"
    assert len(calls) == 4
    assert run(reg, {first}).manifest["status"] == "success"
    assert len(calls) == 8  # old source did not satisfy the new source
    assert run(reg, {first}).manifest["status"] == "success"
    assert len(calls) == 8
    assert run(reg, {first, second}).manifest["status"] == "success"
    assert len(calls) == 12  # expansion acquired only the uncovered cell
    memory = run(reg, {first}, cache=False, suffix="-memory")
    assert len(calls) == 16 and memory.manifest["status"] == "success"
    assert not (tmp_path / "cache-memory").exists()
    assert not (tmp_path / "work-memory").exists()
    assert len(list(memory.events())) == 1
