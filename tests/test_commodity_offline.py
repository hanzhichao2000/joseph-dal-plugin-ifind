import copy
import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from joseph_dal import select_preflight
from joseph_dal.capability_ids import CONTRACT_OBSERVATION, FUTURE_BAR
from joseph_dal.coverage import CoverageCell
from joseph_dal.preflight import GapError
from joseph_dal.ranked_futures import (
    Contract,
    ContractBar,
    MarketDay,
    RankedFuturesError,
    rank_turnover,
)
from test_providers import discover, ingest_and_stream

from joseph_dal_ifind import providers as provider_module
from joseph_dal_ifind.client import IfindClient, IfindError
from joseph_dal_ifind.contract_day import (
    DAY_FIELDS,
    SHANGHAI,
    canonical_contract_product,
    canonical_physical_symbol,
    contract_product,
    vendor_contract_from_canonical,
)
from joseph_dal_ifind.row_fetch import fetch_contract_day, fetch_observations

DAY = date(2026, 12, 4)
CLOCK = datetime(2026, 12, 22, 8, 0, tzinfo=UTC)
CONTRACTS = ("RB2503.SHF", "AG2506.SHF", "M2503.DCE", "CS2503.DCE")
FIELDS = {
    "open": [200],
    "high": [203],
    "low": [199],
    "close": [201],
    "volume": [10],
    "amount": [1234],
    "openInterest": [20],
    "settlement": [202],
}


def response(contract, *, day=DAY, table=None):
    return {
        "tables": [
            {
                "thscode": contract,
                "time": [day.isoformat()],
                "table": {name: list(values) for name, values in (table or FIELDS).items()},
            }
        ]
    }


@pytest.mark.parametrize(
    ("contract", "canonical", "product"),
    [
        ("IF2612.CFE", "CFFEX.IF2612", "IF"),
        ("RB2503.SHF", "SHFE.rb2503", "rb"),
        ("AG2506.SHF", "SHFE.ag2506", "ag"),
        ("M2503.DCE", "DCE.m2503", "m"),
        ("CS2503.DCE", "DCE.cs2503", "cs"),
    ],
)
def test_supported_identity_round_trip(contract, canonical, product):
    assert canonical_physical_symbol(contract) == canonical
    assert vendor_contract_from_canonical(canonical) == contract
    assert contract_product(contract) == product


@pytest.mark.parametrize(
    ("vendor", "canonical"),
    [("I2503.DCE", "DCE.i2503"), ("CU2503.SHF", "SHFE.cu2503")],
)
def test_identity_rejects_unsupported_products(vendor, canonical):
    with pytest.raises(ValueError):
        canonical_physical_symbol(vendor)
    with pytest.raises(ValueError):
        vendor_contract_from_canonical(canonical)


@pytest.mark.parametrize("contract", CONTRACTS)
def test_history_parser_preserves_fields_provenance_and_acquisition_clock(contract):
    from joseph_dal_ifind.client import _parse_commodity_day_response

    raw = response(contract)
    sample = _parse_commodity_day_response(raw, DAY, contract, CLOCK)
    assert (
        sample.response_sha256
        == hashlib.sha256(
            json.dumps(raw, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()
    )
    row = sample.rows[0]
    assert sample.contract == contract
    assert sample.observed_at == CLOCK
    assert sample.amount == 1234
    assert sample.amount_source.source_field == "amount"
    assert sample.amount_available_at == CLOCK
    assert row.symbol == contract
    assert row.open_interest == 20
    assert row.settle == 202
    assert row.provenance["open_interest"].source_field == "openInterest"
    assert row.provenance["settle"].source_field == "settlement"
    assert row.availability["close"] == CLOCK
    assert row.availability["settle"] == CLOCK
    assert set(row.missing) == {
        "listing_date",
        "maturity_date",
        "multiplier",
        "margin_rate_long",
        "margin_rate_short",
        "hedge_margin_rate_long",
        "hedge_margin_rate_short",
    }
    assert set(row.availability) == set(DAY_FIELDS)


def test_history_parser_allows_missing_amount_without_estimation():
    from joseph_dal_ifind.client import _parse_commodity_day_response

    table = {**FIELDS, "amount": [None], "settlement": [None]}
    sample = _parse_commodity_day_response(
        response("M2503.DCE", table=table), DAY, "M2503.DCE", CLOCK
    )
    row = sample.rows[0]
    assert sample.amount is None
    assert sample.amount_source is None
    assert sample.amount_available_at is None
    assert row.settle is None
    assert row.availability["settle"] is None
    assert row.missing["settle"] == "missing"


@pytest.mark.parametrize("contract", CONTRACTS)
def test_real_client_uses_single_day_history_query(monkeypatch, contract):
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        return response(contract)

    monkeypatch.setattr(IfindClient, "_query", query)
    sample = IfindClient("fake").fetch_contract_day(DAY, contract)
    assert sample.rows[0].symbol == contract
    assert sample.amount == 1234
    assert sample.observed_at is not None
    assert calls == [
        (
            "cmd_history_quotation",
            {
                "codes": contract,
                "indicators": "open,high,low,close,volume,amount,openInterest,settlement",
                "startdate": DAY.isoformat(),
                "enddate": DAY.isoformat(),
                "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
            },
        )
    ]


def test_direct_unsupported_or_product_batch_request_has_zero_queries(monkeypatch):
    client = IfindClient("fake")
    queries = []

    def count_query(endpoint, payload):
        queries.append((endpoint, payload))
        return {"tables": []}

    monkeypatch.setattr(client, "_query", count_query)
    unsupported = CoverageCell(FUTURE_BAR, DAY, "DCE.i2503")
    product = CoverageCell(FUTURE_BAR, DAY, "m")
    for cell, contracts in ((unsupported, ("I2503.DCE",)), (product, ("M2503.DCE",))):
        with pytest.raises((ValueError, IfindError)):
            tuple(
                fetch_contract_day(
                    frozenset({cell}), client=client, contracts_by_cell={cell: contracts}
                )
            )
    assert queries == []


@pytest.mark.parametrize(
    "problem",
    [
        "code",
        "day",
        "duplicate",
        "missing",
        "nonfinite",
        "negative_settlement",
        "length",
        "extra",
        "naive_clock",
        "today",
    ],
)
def test_history_parser_rejects_invalid_response(problem):
    from joseph_dal_ifind.client import _parse_commodity_day_response

    contract = "M2503.DCE"
    day = datetime.now(SHANGHAI).date() if problem == "today" else DAY
    value = response(contract, day=day)
    observed = CLOCK
    if problem == "code":
        value["tables"][0]["thscode"] = "CS2503.DCE"
    elif problem == "day":
        value["tables"][0]["time"] = ["2020-01-02"]
    elif problem == "duplicate":
        value["tables"].append(copy.deepcopy(value["tables"][0]))
    elif problem == "missing":
        value["tables"][0]["table"]["openInterest"] = [None]
    elif problem == "nonfinite":
        value["tables"][0]["table"]["amount"] = [float("inf")]
    elif problem == "negative_settlement":
        value["tables"][0]["table"]["settlement"] = [-1]
    elif problem == "length":
        value["tables"][0]["table"]["volume"] = [1, 2]
    elif problem == "extra":
        value["tables"][0]["table"]["unexpected"] = [1]
    elif problem == "naive_clock":
        observed = datetime(2026, 12, 22, 8, 0)
    with pytest.raises(IfindError):
        _parse_commodity_day_response(value, day, contract, observed)


def test_real_client_rejects_today_history_mode_and_multi_contract_before_query(monkeypatch):
    queries = []

    def query(self, endpoint, payload):
        queries.append((endpoint, payload))
        return response("M2503.DCE")

    monkeypatch.setattr(IfindClient, "_query", query)
    client = IfindClient("fake")
    with pytest.raises(ValueError):
        client.fetch_contract_day(datetime.now(SHANGHAI).date(), "M2503.DCE")
    with pytest.raises(ValueError):
        client.fetch_contract_day(DAY, "M2503.DCE", historical_database=True)
    with pytest.raises(ValueError):
        client.fetch_contract_days(DAY, ("M2503.DCE", "CS2503.DCE"))
    assert queries == []


def test_daily_later_commodity_failure_produces_no_rows(monkeypatch):
    def query(self, endpoint, payload):
        return response("M2503.DCE") if payload["codes"] == "M2503.DCE" else {"tables": []}

    monkeypatch.setattr(IfindClient, "_query", query)
    dce = CoverageCell(FUTURE_BAR, DAY, "DCE.m2503")
    shfe = CoverageCell(FUTURE_BAR, DAY, "SHFE.rb2503")
    produced = []
    with pytest.raises(IfindError):
        for row in fetch_contract_day(
            frozenset({dce, shfe}),
            client=IfindClient("fake"),
            contracts_by_cell={dce: ("M2503.DCE",), shfe: ("RB2503.SHF",)},
        ):
            produced.extend([row])
    assert produced == []


def test_observation_later_commodity_failure_produces_no_rows(monkeypatch):
    def query(self, endpoint, payload):
        return response("M2503.DCE") if payload["codes"] == "M2503.DCE" else {"tables": []}

    monkeypatch.setattr(IfindClient, "_query", query)
    cells = frozenset(
        {
            CoverageCell(CONTRACT_OBSERVATION, DAY, "DCE.m2503"),
            CoverageCell(CONTRACT_OBSERVATION, DAY, "SHFE.rb2503"),
        }
    )
    produced = []
    with pytest.raises(IfindError):
        for row in fetch_observations(cells, client=IfindClient("fake")):
            produced.extend([row])
    assert produced == []


@pytest.mark.parametrize("contract", CONTRACTS)
def test_commodity_providers_ingest_daily_and_observation(monkeypatch, tmp_path, contract):
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        return response(contract)

    from joseph_dal_ifind import client as client_module

    acquisition = datetime(2026, 12, 4, 18, tzinfo=SHANGHAI)

    parse = client_module._parse_commodity_day_response
    monkeypatch.setattr(
        client_module,
        "_parse_commodity_day_response",
        lambda response, day, code, observed: parse(response, day, code, acquisition),
    )
    monkeypatch.setattr(IfindClient, "_query", query)
    canonical = canonical_physical_symbol(contract)
    settings = {
        "ifind_contract_day": {"contracts_by_day": {DAY.isoformat(): [contract]}},
        "ifind_contract_observation": {},
    }
    daily_registration = discover("ifind_contract_day", settings)
    daily_cell = CoverageCell(FUTURE_BAR, DAY, canonical)
    _, daily_events = ingest_and_stream(
        daily_registration, FUTURE_BAR, {daily_cell}, tmp_path / "daily"
    )
    daily = daily_events[0]
    assert daily["symbol"] == canonical
    assert daily["product"] == canonical_contract_product(contract)
    assert daily["amount"] == 1234
    assert daily["amount_basis"] == "vendor_reported"
    assert daily["amount_estimator"] is None
    assert daily["provenance"]["amount"]["source_field"] == "amount"
    assert daily["field_known_at"]["amount"] == daily["known_at"]
    assert daily["known_at"].tzinfo is not None
    assert {
        "listing_date",
        "maturity_date",
        "multiplier",
        "margin_rate",
        "margin_rate_long",
        "margin_rate_short",
        "hedge_margin_rate_long",
        "hedge_margin_rate_short",
    } <= set(daily["missing"])
    assert "amount" not in daily["missing"]
    bar = ContractBar(
        symbol=canonical,
        day=DAY,
        open=daily["open"],
        high=daily["high"],
        low=daily["low"],
        close=daily["close"],
        volume=daily["volume"],
        amount=daily["amount"],
        known_at=daily["known_at"],
        source_digest=daily["response_sha256"],
        open_interest=daily["open_interest"],
        availability=daily["field_known_at"],
    )
    before = daily["known_at"] - timedelta(seconds=1)
    market = MarketDay(
        product=daily["product"],
        day=DAY,
        cutoff=before,
        roster=(Contract(canonical, DAY - timedelta(days=1), DAY + timedelta(days=1)),),
        roster_known_at=before,
        roster_digest="a" * 64,
        bars=(bar,),
    )
    with pytest.raises(RankedFuturesError) as exc:
        rank_turnover(market, 1)
    assert (exc.value.reason, exc.value.field) == ("late", "known_at")
    decision = rank_turnover(replace(market, cutoff=daily["known_at"]), 1)
    assert decision.bar.open_interest == 20

    observation_registration = discover("ifind_contract_observation", settings)
    observation_cell = CoverageCell(CONTRACT_OBSERVATION, DAY, canonical)
    _, observation_events = ingest_and_stream(
        observation_registration,
        CONTRACT_OBSERVATION,
        {observation_cell},
        tmp_path / "observation",
    )
    observation = observation_events[0]
    assert observation["symbol"] == canonical
    assert observation["close"] == 201
    assert observation["volume"] == 10
    assert observation["open_interest"] == 20
    assert observation["known_at"].tzinfo is not None
    assert set(observation["field_known_at"]) == {"open_interest", "volume", "close"}
    assert observation["provenance"]["open_interest"]["source_field"] == "openInterest"
    assert observation["provenance"]["volume"]["source_field"] == "volume"
    assert observation["provenance"]["close"]["source_field"] == "close"
    assert datetime.fromisoformat(observation["observed_at"]) == observation["known_at"]
    assert observation["response_sha256"] == daily["response_sha256"]
    assert len(calls) == 2
    assert all(call[0] == "cmd_history_quotation" for call in calls)
    assert all("openInterest" in call[1]["indicators"] for call in calls)


def test_commodity_missing_amount_is_not_estimated_and_fails_admission_closed(
    monkeypatch, tmp_path
):
    table = {**FIELDS, "amount": [None], "settlement": [None]}

    def query(self, endpoint, payload):
        return response("M2503.DCE", table=table)

    monkeypatch.setattr(IfindClient, "_query", query)
    cell = CoverageCell(FUTURE_BAR, DAY, "DCE.m2503")
    (row,) = fetch_contract_day(
        {cell}, client=IfindClient("token"), contracts_by_cell={cell: ("M2503.DCE",)}
    )
    assert row["amount"] is None
    assert row["amount_basis"] is None
    assert row["amount_estimator"] is None
    assert row["settle"] is None
    assert {"amount", "settle"} <= set(row["missing"])

    registration = discover(
        "ifind_contract_day",
        {"ifind_contract_day": {"contracts_by_day": {DAY.isoformat(): ["M2503.DCE"]}}},
    )
    with pytest.raises(GapError) as exc:
        ingest_and_stream(registration, FUTURE_BAR, {cell}, tmp_path)
    assert exc.value.gaps == {cell}
    assert exc.value.payload["missing_cells"]


def test_commodity_dal_cache_reuses_same_physical_revision(monkeypatch, tmp_path):
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        return response("M2503.DCE")

    monkeypatch.setattr(IfindClient, "_query", query)
    registration = discover(
        "ifind_contract_day",
        {"ifind_contract_day": {"contracts_by_day": {DAY.isoformat(): ["M2503.DCE"]}}},
    )
    cell = CoverageCell(FUTURE_BAR, DAY, "DCE.m2503")
    providers = {"ifind_contract_day": registration}
    first = select_preflight(
        frozenset({cell}),
        ["ifind_contract_day"],
        providers,
        work_dir=tmp_path / "first",
        cache_dir=tmp_path / "cache",
    )
    second = select_preflight(
        frozenset({cell}),
        ["ifind_contract_day"],
        providers,
        work_dir=tmp_path / "second",
        cache_dir=tmp_path / "cache",
    )
    assert first[1].revisions[0].revision.record == second[1].revisions[0].revision.record
    assert len(calls) == 1
    identity = registration.provider.row_spec.source_identity
    source = provider_module._commodity_source_identity()
    assert source["mapping_version"] == "ifind-commodity-single-day-v1"
    assert source["endpoint"] == "cmd_history_quotation"
    assert "openInterest" in source["indicators"]
    assert identity == provider_module._digest_identity(
        "ifind_contract_day",
        {
            "contracts_by_day": {DAY.isoformat(): ["M2503.DCE"]},
            "historical_database": False,
            "commodity_history": source,
            "product_identity_version": provider_module.PRODUCT_IDENTITY_VERSION,
            "cell_source_version": provider_module.DIRECT_PHYSICAL_IDENTITY_VERSION,
            "margin_rate_version": provider_module.CONTRACT_DAY_MARGIN_VERSION,
        },
    )
    plan_bound_identity = provider_module._digest_identity(
        "ifind_contract_day",
        {
            "contracts_by_day": {DAY.isoformat(): ["M2503.DCE"]},
            "historical_database": False,
            "commodity_history": source,
            "product_identity_version": provider_module.PRODUCT_IDENTITY_VERSION,
        },
    )
    legacy_identity = provider_module._digest_identity(
        "ifind_contract_day",
        {
            "contracts_by_day": {DAY.isoformat(): ["M2503.DCE"]},
            "historical_database": False,
            "commodity_history": source,
        },
    )
    assert identity != plan_bound_identity
    assert identity != legacy_identity
