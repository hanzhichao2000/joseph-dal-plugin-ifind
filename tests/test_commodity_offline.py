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
    assert canonical_physical_symbol(contract, reference_date=DAY) == canonical
    assert vendor_contract_from_canonical(canonical) == contract
    assert contract_product(contract, reference_date=DAY) == product


@pytest.mark.parametrize(
    ("vendor", "canonical"),
    [("PP2503.DCE", "DCE.pp2503"), ("BU2503.SHF", "SHFE.bu2503")],
)
def test_identity_rejects_unsupported_products(vendor, canonical):
    with pytest.raises(ValueError):
        canonical_physical_symbol(vendor, reference_date=DAY)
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
    unsupported = CoverageCell(FUTURE_BAR, DAY, "DCE.pp2503")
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

    monkeypatch.setattr(client_module, "_commodity_observed_at", lambda: acquisition)
    monkeypatch.setattr(IfindClient, "_query", query)
    canonical = canonical_physical_symbol(contract, reference_date=DAY)
    settings = {
        "ifind_contract_day": {},
        "ifind_contract_observation": {},
    }
    daily_registration = discover("ifind_contract_day", settings)
    daily_cell = CoverageCell(FUTURE_BAR, DAY, canonical)
    _, daily_events = ingest_and_stream(
        daily_registration, FUTURE_BAR, {daily_cell}, tmp_path / "daily"
    )
    daily = daily_events[0]
    assert daily["symbol"] == canonical
    assert daily["product"] == canonical_contract_product(contract, reference_date=DAY)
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

    registration = discover("ifind_contract_day", {"ifind_contract_day": {}})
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
    registration = discover("ifind_contract_day", {"ifind_contract_day": {}})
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
            "contracts_by_day": None,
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


def _weekdays(start, end):
    days = []
    current = start
    while current <= end:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


def _point_values(code, day, base=1000):
    seed = (day.toordinal() * 37 + sum(map(ord, code))) % 500
    return {
        "open": [base + seed],
        "high": [base + 100 + seed],
        "low": [base - 100 + seed],
        "close": [base + 50 + seed],
        "volume": [10 + seed],
        "amount": [1234 + seed],
        "openInterest": [20 + seed],
        "settlement": [base + 20 + seed],
    }


def _multi_response(payload, *, extra=(), drop=(), mutate=None, all_days=None):
    codes = payload["codes"].split(",")
    start = date.fromisoformat(payload["startdate"])
    end = date.fromisoformat(payload["enddate"])
    days = _weekdays(start, end) if all_days is None else all_days
    tables = []
    for code in codes:
        series_days = [d for d in days if (d, code) not in drop]
        columns = {name: [] for name in FIELDS}
        for day in series_days:
            values = _point_values(code, day)
            if mutate is not None:
                mutate(code, day, values)
            for name in FIELDS:
                columns[name].append(values[name][0])
        tables.append(
            {"thscode": code, "time": [d.isoformat() for d in series_days], "table": columns}
        )
    for code, day in extra:
        values = _point_values(code, day)
        tables.append(
            {
                "thscode": code,
                "time": [day.isoformat()],
                "table": {name: values[name] for name in FIELDS},
            }
        )
    return {"tables": tables}


def _commodity_cells(pairs, canonical_by_vendor=None):
    canonical_by_vendor = canonical_by_vendor or {}
    return frozenset(
        CoverageCell(
            FUTURE_BAR,
            day,
            canonical_by_vendor.get(code, canonical_physical_symbol(code, reference_date=DAY)),
        )
        for day, code in pairs
    )


def _row_map(rows):
    return {(row["day"], row["symbol"]): row for row in rows}


def _assert_row_parity(batch_rows, singleton_rows):
    assert set(batch_rows) == set(singleton_rows)
    for key, brow in batch_rows.items():
        srow = singleton_rows[key]
        assert brow["symbol"] == srow["symbol"]
        assert brow["product"] == srow["product"]
        assert brow.get("subject") == srow.get("subject")
        assert brow["day"] == srow["day"]
        for name in (
            *DAY_FIELDS,
            "margin_rate",
            "amount",
            "amount_basis",
            "missing",
        ):
            assert brow[name] == srow[name], (key, name, brow[name], srow[name])
        assert brow["provenance"] == srow["provenance"]
        assert brow["availability_convention"] is None
        assert brow["observed_at"] is not None
        assert brow["known_at"] == brow["timestamp"]
        assert brow["known_at"].utcoffset() is not None
        assert brow["field_known_at"]["close"].utcoffset() is not None
        assert brow["known_at"] >= datetime.combine(
            brow["day"], datetime.min.time(), tzinfo=SHANGHAI
        )


def test_commodity_batch_same_contract_set_range_and_singleton_parity(monkeypatch):
    from joseph_dal_ifind.client import _parse_commodity_day_response

    days = [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 7), date(2026, 12, 9)]
    vendors = ("RB2503.SHF", "RB2505.SHF")
    pairs = sorted((day, code) for day in days for code in vendors)
    cells = _commodity_cells(pairs)
    contracts_by_cell = {cell: (vendor_contract_from_canonical(cell.symbol),) for cell in cells}

    batch_calls = []

    def batch_query(self, endpoint, payload):
        batch_calls.append((endpoint, payload))
        assert endpoint == "cmd_history_quotation"
        return _multi_response(payload)

    monkeypatch.setattr(IfindClient, "_query", batch_query)
    batch_rows = list(
        fetch_contract_day(cells, client=IfindClient("fake"), contracts_by_cell=contracts_by_cell)
    )
    assert len(batch_calls) == 1
    assert batch_calls[0][1] == {
        "codes": "RB2503.SHF,RB2505.SHF",
        "indicators": "open,high,low,close,volume,amount,openInterest,settlement",
        "startdate": "2026-12-01",
        "enddate": "2026-12-09",
        "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
    }
    assert len(batch_rows) == len(pairs)
    assert set(_row_map(batch_rows)) == {
        (d, canonical_physical_symbol(c, reference_date=DAY)) for d, c in pairs
    }

    singleton_samples = []
    for day, code in pairs:
        raw = response(code, day=day, table=_point_values(code, day))
        singleton_samples.append(_parse_commodity_day_response(raw, day, code, CLOCK))
    singleton_samples_by_pair = {(s.trade_date, s.contract): s for s in singleton_samples}
    batch_samples = IfindClient("fake").fetch_commodity_days(pairs)
    assert len(batch_samples) == len(pairs)
    for sample in batch_samples:
        singleton = singleton_samples_by_pair[(sample.trade_date, sample.contract)]
        srow = sample.rows[0]
        orow = singleton.rows[0]
        assert srow.model_dump(exclude={"availability"}) == orow.model_dump(
            exclude={"availability"}
        )
        assert srow.availability.keys() == orow.availability.keys()
        for name in DAY_FIELDS:
            assert (srow.availability[name] is None) == (orow.availability[name] is None)
            if srow.availability[name] is not None:
                assert srow.availability[name] == sample.observed_at
        assert sample.amount == singleton.amount
        assert sample.amount_source == singleton.amount_source
        assert sample.amount_available_at == sample.observed_at
        assert sample.availability_convention is None

    # Unrequested weekdays inside the min/max range (Dec 3, 4, 8) were fetched and filtered out.
    fetched = IfindClient("fake").fetch_commodity_days(pairs)
    assert {(s.trade_date, s.contract) for s in fetched} == set(pairs)

    class PerDaySingletonClient(IfindClient):
        def fetch_commodity_days(self, requests, *, historical_database=False):
            return tuple(
                self.fetch_contract_day(day, code, historical_database=historical_database)
                for day, code in sorted(set(requests))
            )

    singleton_calls = []

    def singleton_query(self, endpoint, payload):
        code = payload["codes"]
        day = date.fromisoformat(payload["startdate"])
        assert payload["startdate"] == payload["enddate"]
        singleton_calls.append((endpoint, payload))
        return response(code, day=day, table=_point_values(code, day))

    monkeypatch.setattr(IfindClient, "_query", singleton_query)
    singleton_rows = list(
        fetch_contract_day(
            cells, client=PerDaySingletonClient("fake"), contracts_by_cell=contracts_by_cell
        )
    )
    assert len(singleton_calls) == 8
    assert _row_map(batch_rows).keys() == _row_map(singleton_rows).keys()
    _assert_row_parity(_row_map(batch_rows), _row_map(singleton_rows))


def test_commodity_batch_multiple_contracts_same_day_one_call(monkeypatch):
    codes = ("RB2503.SHF", "AG2506.SHF", "M2503.DCE", "CS2503.DCE")
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        return _multi_response(payload)

    monkeypatch.setattr(IfindClient, "_query", query)
    cells = _commodity_cells([(DAY, code) for code in codes])
    contracts_by_cell = {cell: (vendor_contract_from_canonical(cell.symbol),) for cell in cells}
    rows = list(
        fetch_contract_day(cells, client=IfindClient("fake"), contracts_by_cell=contracts_by_cell)
    )
    assert len(calls) == 1
    payload = calls[0][1]
    assert payload["codes"] == ",".join(sorted(codes))
    assert payload["startdate"] == payload["enddate"] == DAY.isoformat()
    assert len(rows) == len(codes)
    by_symbol = {row["symbol"]: row for row in rows}
    assert set(by_symbol) == {canonical_physical_symbol(code, reference_date=DAY) for code in codes}
    for code in codes:
        row = by_symbol[canonical_physical_symbol(code, reference_date=DAY)]
        assert row["symbol"] == canonical_physical_symbol(code, reference_date=DAY)
        assert row["product"] == canonical_contract_product(code, reference_date=DAY)
        assert "subject" not in row
        assert row["close"] == _point_values(code, DAY)["close"][0]
        assert row["amount"] == _point_values(code, DAY)["amount"][0]


def test_commodity_batch_sparse_contract_sets_never_cartesian(monkeypatch, tmp_path):
    day1, day2, day3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    a, b, c = "RB2503.SHF", "AG2506.SHF", "M2503.DCE"
    requested = {(day1, a), (day1, b), (day2, a), (day2, c), (day3, a)}
    payloads = []

    def query(self, endpoint, payload):
        payloads.append(payload)
        return _multi_response(payload)

    monkeypatch.setattr(IfindClient, "_query", query)
    samples = IfindClient("fake").fetch_commodity_days(sorted(requested))
    assert {(s.trade_date, s.contract) for s in samples} == requested
    assert len(samples) == len(requested)

    cells = _commodity_cells(requested)
    contracts_by_cell = {cell: (vendor_contract_from_canonical(cell.symbol),) for cell in cells}
    payloads.clear()
    rows = list(
        fetch_contract_day(cells, client=IfindClient("fake"), contracts_by_cell=contracts_by_cell)
    )
    assert {(row["day"], row["symbol"]) for row in rows} == {
        (d, canonical_physical_symbol(code, reference_date=DAY)) for d, code in requested
    }
    for payload in payloads:
        codes = set(payload["codes"].split(","))
        start, end = (
            date.fromisoformat(payload["startdate"]),
            date.fromisoformat(payload["enddate"]),
        )
        covered_requested = {
            (d, code) for d, code in requested if code in codes and start <= d <= end
        }
        # Each request's code set is one exact per-day contract set from the sparse demand.
        assert codes in ({a, b}, {a, c}, {a})
        assert covered_requested
        # A code that only belongs to another sparse day is never requested across both days.
        if codes == {a, b}:
            assert end < day2
        if codes == {a, c}:
            assert start == end == day2

    payloads.clear()
    registration = discover("ifind_contract_day", {"ifind_contract_day": {}})
    _, preflight = select_preflight(
        cells,
        ["ifind_contract_day"],
        {"ifind_contract_day": registration},
        work_dir=tmp_path / "sparse-work",
        persist_manifest=False,
    )
    assert preflight.manifest["status"] == "success"
    revision_cells = set().union(
        *(registration.provider.coverage(r.revision).cells for r in preflight.revisions)
    )
    assert revision_cells == cells
    rev_rows = [
        row
        for rev in preflight.revisions
        for _, _, row in registration.provider.iter_events(rev.revision, FUTURE_BAR)
    ]
    assert {(row["day"], row["symbol"]) for row in rev_rows} == {
        (d, canonical_physical_symbol(code, reference_date=DAY)) for d, code in requested
    }
    assert len(rev_rows) == len(requested)


def test_commodity_batch_over_ten_codes_cross_quarter_deterministic_chunks(monkeypatch):
    codes = tuple(f"RB26{m:02d}.SHF" for m in range(1, 13)) + tuple(
        f"AG26{m:02d}.SHF" for m in range(1, 13)
    )
    days = [
        date(2025, 12, 15),
        date(2025, 12, 31),
        date(2026, 1, 5),
        date(2026, 3, 31),
        date(2026, 4, 1),
        date(2026, 6, 30),
    ]
    pairs = [(day, code) for day in days for code in codes]
    runs = []
    for _ in range(2):
        calls = []

        def query(self, endpoint, payload, recorded=calls):
            recorded.append((endpoint, payload))
            return _multi_response(payload)

        monkeypatch.setattr(IfindClient, "_query", query)
        samples = IfindClient("fake").fetch_commodity_days([*pairs, *pairs[:5]])
        runs.append((calls, samples))

    calls1, samples1 = runs[0]
    calls2, samples2 = runs[1]
    assert [p for _, p in calls1] == [p for _, p in calls2]
    assert len(samples1) == len(samples2) == len(pairs)
    assert {(s.trade_date, s.contract): s.rows[0].close for s in samples1} == {
        (day, code): _point_values(code, day)["close"][0] for day in days for code in codes
    }
    assert len(calls1) == 9  # 3 code chunks (10, 10, 4) x 3 calendar quarters

    covered_rectangles = []
    for endpoint, payload in calls1:
        assert endpoint == "cmd_history_quotation"
        chunk_codes = payload["codes"].split(",")
        assert 1 <= len(chunk_codes) <= 10
        assert chunk_codes == sorted(chunk_codes)
        start, end = (
            date.fromisoformat(payload["startdate"]),
            date.fromisoformat(payload["enddate"]),
        )
        assert start <= end
        assert (start.year, (start.month - 1) // 3) == (end.year, (end.month - 1) // 3)
        assert start in days and end in days
        rect = {(d, code) for d in days if start <= d <= end for code in chunk_codes}
        covered_rectangles.append(rect)
    assert set().union(*covered_rectangles) == set(pairs)
    assert sum(len(rect) for rect in covered_rectangles) == len(pairs)


def test_commodity_batch_deduplicates_and_filters_unrequested(monkeypatch):
    pair = (DAY, "M2503.DCE")
    extra_day = date(2026, 12, 3)
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        # Include an unrequested weekday inside a wider range and an unrequested foreign code.
        raw = _multi_response(payload, extra=[("CU2503.SHF", DAY), ("M2503.DCE", extra_day)])
        # Corrupt values only on unrequested coordinates; they must be ignored.
        for series in raw["tables"]:
            if series["thscode"] == "CU2503.SHF":
                series["table"]["open"][0] = None
            else:
                series["table"]["open"][-1] = (
                    None
                    if series["time"][-1] == extra_day.isoformat()
                    else series["table"]["open"][-1]
                )
        return raw

    monkeypatch.setattr(IfindClient, "_query", query)
    samples = IfindClient("fake").fetch_commodity_days([pair, pair, pair])
    assert len(samples) == 1 and len(calls) == 1
    assert samples[0].trade_date == DAY and samples[0].contract == "M2503.DCE"


@pytest.mark.parametrize(
    "case",
    [
        "missing_day",
        "missing_series",
        "duplicate_time",
        "duplicate_series",
        "bad_field_set",
        "bad_length",
        "bad_price",
        "bad_amount",
        "bad_settle",
        "missing_required",
        "naive_clock",
    ],
)
def test_commodity_batch_parser_fail_closed_on_bad_requested_pair(monkeypatch, case):
    from joseph_dal_ifind.client import _parse_commodity_response

    pairs = ((DAY, "M2503.DCE"), (DAY, "RB2503.SHF"))
    payload = {
        "codes": "M2503.DCE,RB2503.SHF",
        "startdate": DAY.isoformat(),
        "enddate": DAY.isoformat(),
    }
    observed = datetime(2026, 12, 22, 8, 0)

    if case == "naive_clock":
        with pytest.raises(ValueError):
            _parse_commodity_response(_multi_response(payload), set(pairs), observed)
        return

    raw = _multi_response(payload)
    if case == "missing_day":
        raw["tables"][0]["table"]["close"] = []
        raw["tables"][0]["time"] = []
        raw["tables"][0]["table"] = {k: [] for k in FIELDS}
    elif case == "missing_series":
        raw["tables"] = raw["tables"][:1]
    elif case == "duplicate_time":
        series = raw["tables"][0]
        series["time"].append(series["time"][0])
        for name in FIELDS:
            series["table"][name].append(series["table"][name][0])
    elif case == "duplicate_series":
        raw["tables"].append(copy.deepcopy(raw["tables"][0]))
    elif case == "bad_field_set":
        raw["tables"][1]["table"]["unexpected"] = [1]
    elif case == "bad_length":
        raw["tables"][1]["table"]["volume"].append(5)
    elif case == "bad_price":
        raw["tables"][0]["table"]["open"][0] = 0
    elif case == "bad_amount":
        raw["tables"][0]["table"]["amount"][0] = float("nan")
    elif case == "bad_settle":
        raw["tables"][0]["table"]["settlement"][0] = -1
    elif case == "missing_required":
        raw["tables"][1]["table"]["openInterest"][0] = None

    monkeypatch.setattr(IfindClient, "_query", lambda self, ep, p: raw)
    with pytest.raises(IfindError):
        IfindClient("fake").fetch_commodity_days(pairs)

    # row_fetch yields nothing at all when the batch fails closed.
    cells = _commodity_cells(pairs)
    contracts_by_cell = {cell: (vendor_contract_from_canonical(cell.symbol),) for cell in cells}
    produced = []
    with pytest.raises(IfindError):
        for row in fetch_contract_day(
            cells, client=IfindClient("fake"), contracts_by_cell=contracts_by_cell
        ):
            produced.extend([row])
    assert produced == []


def test_commodity_batch_later_chunk_failure_yields_no_rows(monkeypatch):
    day1, day2 = date(2026, 12, 1), date(2026, 12, 2)
    pairs = [(day1, "M2503.DCE"), (day2, "RB2503.SHF")]
    calls = []

    def query(self, endpoint, payload):
        calls.append(payload)
        drop = [(day2, "RB2503.SHF")] if payload["codes"] == "RB2503.SHF" else []
        return _multi_response(payload, drop=drop)

    monkeypatch.setattr(IfindClient, "_query", query)
    cells = _commodity_cells(pairs)
    contracts_by_cell = {cell: (vendor_contract_from_canonical(cell.symbol),) for cell in cells}
    produced = []
    with pytest.raises(IfindError):
        for row in fetch_contract_day(
            cells, client=IfindClient("fake"), contracts_by_cell=contracts_by_cell
        ):
            produced.extend([row])
    assert produced == []
    assert len(calls) == 2  # second sparse group was attempted and failed closed before any yield


def test_commodity_batch_missing_requested_pair_fails_closed(monkeypatch):
    pairs = [(DAY, "M2503.DCE"), (DAY, "RB2503.SHF")]

    def query(self, endpoint, payload):
        return _multi_response(payload, drop=[(DAY, "RB2503.SHF")])

    monkeypatch.setattr(IfindClient, "_query", query)
    with pytest.raises(IfindError):
        IfindClient("fake").fetch_commodity_days(pairs)


@pytest.mark.parametrize(
    "bad_requests,kwargs",
    [
        ([(datetime.now(SHANGHAI).date(), "M2503.DCE")], {}),
        ([(DAY, "M2503.DCE")], {"historical_database": True}),
        ([(DAY, "IF2501.CFE")], {}),
        ([(DAY, "BU2503.SHF")], {}),
        ([(DAY, "PP2503.DCE")], {}),
        ([(DAY, "m2503.dce")], {}),
        ([("2026-12-04", "M2503.DCE")], {}),
        ([(DAY, "M2503.DCE"), (DAY, "BU2503.SHF")], {}),
    ],
)
def test_commodity_batch_validates_all_pairs_before_transport(monkeypatch, bad_requests, kwargs):
    def forbid(self, endpoint, payload):
        pytest.fail("invalid commodity batch reached transport")

    monkeypatch.setattr(IfindClient, "_query", forbid)
    monkeypatch.setattr("joseph_api.resolve_auth", forbid)
    with pytest.raises(ValueError):
        IfindClient("fake").fetch_commodity_days(bad_requests, **kwargs)
    assert IfindClient("fake").fetch_commodity_days([]) == ()


def test_commodity_batch_mixed_cffex_cells_keep_singleton_cffex_path(monkeypatch):
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        if endpoint == "cmd_history_quotation" and payload["indicators"] == "amount":
            return {
                "tables": [
                    {"thscode": code, "time": [DAY.isoformat()], "table": {"amount": [999]}}
                    for code in payload["codes"].split(",")
                ]
            }
        if endpoint == "cmd_history_quotation" and "CPS" in payload["functionpara"]:
            return _multi_response(payload)
        if endpoint == "cmd_history_quotation":
            codes = payload["codes"].split(",")
            return {
                "tables": [
                    {
                        "thscode": code,
                        "time": [DAY.isoformat()],
                        "table": {
                            name: [100] for name in ("open", "high", "low", "close", "volume")
                        },
                    }
                    for code in codes
                ]
            }
        if endpoint == "basic_data_service":
            return {
                "tables": [
                    {
                        "thscode": code,
                        "table": {
                            "ths_open_interest_future": [30],
                            "ths_settle_adj_future": [202],
                            "ths_contract_listed_date_future": ["2026-04-20"],
                            "ths_last_td_date_future": ["20261218"],
                            "ths_contract_multiplier": [300],
                        },
                    }
                    for code in payload["codes"].split(",")
                ]
            }
        raise AssertionError(endpoint)

    monkeypatch.setattr(IfindClient, "_query", query)
    m_cell = CoverageCell(FUTURE_BAR, DAY, "DCE.m2503")
    if_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2501")
    contracts_by_cell = {m_cell: ("M2503.DCE",), if_cell: ("IF2501.CFE",)}
    rows = list(
        fetch_contract_day(
            {m_cell, if_cell},
            client=IfindClient("fake"),
            contracts_by_cell=contracts_by_cell,
        )
    )
    assert len(rows) == 2
    assert _row_map(rows)[(DAY, "CFFEX.IF2501")]["amount"] == 999
    commodity_calls = [
        p for ep, p in calls if ep == "cmd_history_quotation" and p["indicators"] != "amount"
    ]
    assert len(commodity_calls) == 2  # one CFFEX daily + one commodity daily
    basic_calls = [p for ep, p in calls if ep == "basic_data_service"]
    assert len(basic_calls) == 1 and basic_calls[0]["codes"] == "IF2501.CFE"


def test_commodity_preflight_warm_partial_and_day_expansion(monkeypatch, tmp_path):
    from joseph_dal_ifind import providers

    day1, day2 = date(2026, 12, 1), date(2026, 12, 2)
    codes = ("M2503.DCE", "RB2503.SHF")
    symbols = {code: canonical_physical_symbol(code, reference_date=DAY) for code in codes}
    vendor_calls = []

    def query(self, endpoint, payload):
        assert endpoint == "cmd_history_quotation"
        vendor_calls.append(payload)
        return _multi_response(payload)

    monkeypatch.setattr(IfindClient, "_query", query)
    registration = discover("ifind_contract_day", {"ifind_contract_day": {}})
    providers_map = {"ifind_contract_day": registration}
    source = registration.provider.row_spec.source
    assert source == providers._digest_identity(
        "ifind_contract_day",
        {
            "contracts_by_day": None,
            "historical_database": False,
            "commodity_history": providers._commodity_source_identity(),
            "product_identity_version": providers.PRODUCT_IDENTITY_VERSION,
            "cell_source_version": providers.DIRECT_PHYSICAL_IDENTITY_VERSION,
            "margin_rate_version": providers.CONTRACT_DAY_MARGIN_VERSION,
        },
    )
    expected_source = (
        "ifind_contract_day:0f59d5d53c364f904c6ca667b1021211e6260f78af78318e2cf7fd1931df7944"
    )
    assert source == expected_source

    def admit(cells, name):
        return select_preflight(
            frozenset(cells),
            ["ifind_contract_day"],
            providers_map,
            work_dir=tmp_path / f"{name}-work",
            cache_dir=tmp_path / "cache",
            persist_manifest=False,
        )[1]

    def cells_for(days, selected_codes=codes):
        return {
            CoverageCell(FUTURE_BAR, day, symbols[code]) for day in days for code in selected_codes
        }

    cell_a1 = CoverageCell(FUTURE_BAR, day1, symbols["M2503.DCE"])
    cell_b1 = CoverageCell(FUTURE_BAR, day1, symbols["RB2503.SHF"])

    # Cold A on day1, then partial demand {A1, B1} fetches only B1.
    cold_a = admit({cell_a1}, "cold-a")
    assert cold_a.manifest["status"] == "success"
    assert len(vendor_calls) == 1
    assert vendor_calls[0]["codes"] == "M2503.DCE"
    assert vendor_calls[0]["startdate"] == vendor_calls[0]["enddate"] == day1.isoformat()

    vendor_calls.clear()
    partial = admit({cell_a1, cell_b1}, "partial-b")
    assert partial.manifest["status"] == "success"
    assert len(vendor_calls) == 1
    assert vendor_calls[0]["codes"] == "RB2503.SHF"
    assert vendor_calls[0]["startdate"] == vendor_calls[0]["enddate"] == day1.isoformat()
    partial_rows = [
        row
        for rev in partial.revisions
        for _, _, row in registration.provider.iter_events(rev.revision, FUTURE_BAR)
        if row["symbol"] in {symbols["M2503.DCE"], symbols["RB2503.SHF"]} and row["day"] == day1
    ]
    assert {(row["day"], row["symbol"]) for row in partial_rows} == {
        (day1, symbols["M2503.DCE"]),
        (day1, symbols["RB2503.SHF"]),
    }

    # Warm full demand over day1 issues zero vendor calls and reuses the revision record.
    vendor_calls.clear()
    warm = admit({cell_a1, cell_b1}, "warm-day1")
    assert warm.manifest["status"] == "success"
    assert vendor_calls == []
    assert warm.revisions[0].revision.record == partial.revisions[0].revision.record or {
        r.revision.record.revision_id for r in warm.revisions
    } == {r.revision.record.revision_id for r in partial.revisions}

    # One-day expansion over the full day1 set plus day2 fetches only day2 in one batch call.
    vendor_calls.clear()
    expanded_cells = cells_for([day1, day2])
    expanded = admit(expanded_cells, "expand-day2")
    assert expanded.manifest["status"] == "success"
    assert len(vendor_calls) == 1
    assert vendor_calls[0]["codes"] == "M2503.DCE,RB2503.SHF"
    assert vendor_calls[0]["startdate"] == vendor_calls[0]["enddate"] == day2.isoformat()
    assert {r.revision.record.source for r in expanded.revisions} == {source}
    covered = set().union(
        *(registration.provider.coverage(r.revision).cells for r in expanded.revisions)
    )
    assert covered == expanded_cells

    # cache=False serves in memory without reusing the file cache and still batches one fetch.
    vendor_calls.clear()
    _, uncached = select_preflight(
        expanded_cells,
        ["ifind_contract_day"],
        providers_map,
        work_dir=tmp_path / "uncached-work",
        cache_dir=tmp_path / "cache",
        provider_settings={"ifind_contract_day": {"cache": False}},
        persist_manifest=False,
    )
    assert uncached.manifest["status"] == "success"
    assert len(vendor_calls) == 1
    assert {p["codes"] for p in vendor_calls} == {"M2503.DCE,RB2503.SHF"}


def test_commodity_batch_overlapping_groups_require_only_own_group_pairs(monkeypatch):
    a, b, c = "AG2503.SHF", "M2503.DCE", "RB2503.SHF"
    jan5, jan15, jan25 = date(2026, 1, 5), date(2026, 1, 15), date(2026, 1, 25)
    requested = {
        (jan5, a),
        (jan5, b),
        (jan25, a),
        (jan25, b),
        (jan15, a),
        (jan15, c),
    }
    payloads = []

    def query(self, endpoint, payload):
        payloads.append(payload)
        codes = set(payload["codes"].split(","))
        assert codes != {a, b, c}, "different contract-set groups must not merge"
        if codes == {a, b}:
            return _multi_response(payload, all_days=[jan5, jan25])
        if codes == {a, c}:
            return _multi_response(payload, all_days=[jan15])
        raise AssertionError(f"unexpected cross-group request: {payload}")

    monkeypatch.setattr(IfindClient, "_query", query)
    samples = IfindClient("fake").fetch_commodity_days(sorted(requested))
    assert {(s.trade_date, s.contract) for s in samples} == requested
    assert len(samples) == 6
    for sample in samples:
        assert sample.rows[0].close == _point_values(sample.contract, sample.trade_date)["close"][0]
    assert len(payloads) == 2


def test_commodity_batch_duplicate_chunk_key_with_different_close_fails_closed(monkeypatch):
    from joseph_dal_ifind import client as client_module

    a = "AG2503.SHF"
    d1, d2 = date(2026, 1, 5), date(2026, 4, 6)
    pairs = [(d1, a), (d2, a)]

    def query(self, endpoint, payload):
        return _multi_response(payload)

    real_parse = client_module._parse_commodity_response
    first_pair_samples = {}

    def overlapping_parse(response, requested, observed_at):
        parsed = real_parse(response, requested, observed_at)
        if not first_pair_samples:
            first_pair_samples.update(parsed)
            return parsed
        original = first_pair_samples[(d1, a)]
        changed_row = original.rows[0].model_copy(update={"close": original.rows[0].close + 999})
        conflicting = original.model_copy(update={"rows": (changed_row,)})
        return {**parsed, (d1, a): conflicting}

    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr(client_module, "_parse_commodity_response", overlapping_parse)
    with pytest.raises(IfindError, match="duplicate"):
        IfindClient("fake").fetch_commodity_days(pairs)
