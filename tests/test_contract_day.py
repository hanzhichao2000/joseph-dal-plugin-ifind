import copy
import json
from datetime import date, datetime, timedelta

import pytest
from joseph_dal.ranked_futures import (
    Contract,
    ContractBar,
    ContractMapping,
    MarketDay,
    RankedFuturesError,
    point_in_time_window,
)

from joseph_dal_ifind import client
from joseph_dal_ifind.contract_day import (
    DAY_FIELDS,
    ContractDaySample,
    canonical_physical_symbol,
    post_eod_availability,
    vendor_contract_from_canonical,
)

DAY = date(2026, 12, 4)
CODE = "IF2612.CFE"
SECRET = "synthetic-test-value"
BASIC = {
    "ths_open_interest_future": [0],
    "ths_settle_adj_future": [202],
    "ths_contract_listed_date_future": ["2026-04-20"],
    "ths_last_td_date_future": ["20261218"],
    "ths_contract_multiplier": [300],
    "ths_contract_long_deposit_future": [12.0],
    "ths_contract_short_deposit_future": [14.0],
    "ths_hedging_contract_long_deposit_future": [0.1],
    "ths_hedging_contract_short_deposit_future": [0.08],
}
MARGIN_INDICATORS = (
    "ths_contract_long_deposit_future",
    "ths_contract_short_deposit_future",
    "ths_hedging_contract_long_deposit_future",
    "ths_hedging_contract_short_deposit_future",
)
MARGIN_FIELDS = (
    "margin_rate_long",
    "margin_rate_short",
    "hedge_margin_rate_long",
    "hedge_margin_rate_short",
)


@pytest.fixture
def vendor(monkeypatch):
    responses = {
        "cmd_history_quotation": {
            "tables": [
                {
                    "thscode": CODE,
                    "time": [DAY.isoformat()],
                    "table": {
                        "open": [200],
                        "high": [203],
                        "low": [199],
                        "close": [201],
                        "volume": [0],
                    },
                }
            ]
        },
        "basic_data_service": {"tables": [{"thscode": CODE, "table": BASIC.copy()}]},
    }

    def query(self, endpoint, payload):
        if endpoint == "cmd_history_quotation":
            assert payload == {
                "codes": CODE,
                "indicators": "open,high,low,close,volume",
                "startdate": DAY.isoformat(),
                "enddate": DAY.isoformat(),
                "functionpara": {"Interval": "D", "Fill": "Omit"},
            }
        else:
            assert payload == {
                "codes": CODE,
                "indipara": [
                    {"indicator": "ths_open_interest_future", "indiparams": [DAY.isoformat()]},
                    {
                        "indicator": "ths_settle_adj_future",
                        "indiparams": [DAY.isoformat(), "0", DAY.isoformat()],
                    },
                    {"indicator": "ths_contract_listed_date_future", "indiparams": []},
                    {"indicator": "ths_last_td_date_future", "indiparams": [DAY.isoformat()]},
                    {"indicator": "ths_contract_multiplier", "indiparams": [DAY.isoformat()]},
                    *(
                        {"indicator": name, "indiparams": [DAY.isoformat()]}
                        for name in MARGIN_INDICATORS
                    ),
                ],
            }
        return responses[endpoint]

    monkeypatch.setattr(client.IfindClient, "_query", query)
    return responses


@pytest.fixture
def sample(vendor):
    return client.IfindClient(SECRET).fetch_contract_day(DAY, CODE)


def test_verified_field_mapping(sample):
    row = sample.rows[0]
    assert (row.day, row.product, row.symbol) == (DAY, "IF", CODE)
    assert (row.open, row.high, row.low, row.close, row.volume) == (200, 203, 199, 201, 0)
    assert (row.open_interest, row.settle, row.multiplier) == (0, 202, 300)
    assert (row.listing_date, row.maturity_date) == (date(2026, 4, 20), date(2026, 12, 18))
    assert (row.provenance["settle"].source_field, row.provenance["settle"].unit) == (
        "ths_settle_adj_future",
        "ifind-native",
    )
    assert row.availability == dict.fromkeys(DAY_FIELDS)
    assert row.missing == {}
    assert row.margin_rate is None and "margin_rate" not in row.provenance
    assert [getattr(row, name) for name in MARGIN_FIELDS] == [0.12, 0.14, 0.1, 0.08]
    for name, indicator in zip(MARGIN_FIELDS, MARGIN_INDICATORS, strict=True):
        assert (row.provenance[name].source_field, row.provenance[name].unit) == (
            indicator,
            "ratio",
        )


def test_speculative_percent_and_hedging_ratio_scales(vendor):
    table = vendor["basic_data_service"]["tables"][0]["table"]
    table.update(
        ths_contract_long_deposit_future=[7.0],
        ths_contract_short_deposit_future=[7.0],
        ths_hedging_contract_long_deposit_future=[0.06],
        ths_hedging_contract_short_deposit_future=[0.06],
    )
    row = client.IfindClient(SECRET).fetch_contract_day(DAY, CODE).rows[0]
    assert [getattr(row, name) for name in MARGIN_FIELDS] == [0.07, 0.07, 0.06, 0.06]


def test_historical_database_convention(vendor):
    value = client.IfindClient(SECRET).fetch_contract_day(DAY, CODE, historical_database=True)
    row = value.rows[0]
    assert row.availability == post_eod_availability(DAY)
    assert all(
        clock.isoformat() == "2026-12-04T17:00:00+08:00" for clock in row.availability.values()
    )
    assert all(row.availability[name] == post_eod_availability(DAY)[name] for name in MARGIN_FIELDS)
    assert value.availability_convention == "database-post-eod-not-real-time-arrival"
    assert value.observed_at is not None and value.observed_at > max(row.availability.values())


@pytest.mark.parametrize("vendor_value", [None, "absent"])
def test_missing_vendor_margin_keeps_row_and_names_only_that_field(vendor, vendor_value):
    table = vendor["basic_data_service"]["tables"][0]["table"]
    if vendor_value is None:
        table["ths_hedging_contract_short_deposit_future"] = [None]
    else:
        del table["ths_hedging_contract_short_deposit_future"]
    value = client.IfindClient(SECRET).fetch_contract_day(DAY, CODE, historical_database=True)
    row = value.rows[0]
    assert row.hedge_margin_rate_short is None and row.multiplier == 300
    assert (row.margin_rate_short, row.hedge_margin_rate_long) == (0.14, 0.1)
    assert row.missing == {"hedge_margin_rate_short": "missing"}
    assert row.availability["hedge_margin_rate_short"] is None


def test_historical_database_partial_fields_keep_missing_diagnostics(vendor):
    table = vendor["basic_data_service"]["tables"][0]["table"]
    del table["ths_open_interest_future"]
    table["ths_settle_adj_future"] = [None]
    value = client.IfindClient(SECRET).fetch_contract_day(DAY, CODE, historical_database=True)
    row = value.rows[0]
    assert row.open_interest is None and row.settle is None
    assert row.availability["open_interest"] is None
    assert row.availability["settle"] is None
    assert set(row.missing) == {"open_interest", "settle"}


def test_batched_contract_day_uses_two_calls_for_all_candidates(vendor):
    daily = vendor["cmd_history_quotation"]
    basic = vendor["basic_data_service"]
    for payload in (daily, basic):
        extra = copy.deepcopy(payload["tables"][0])
        extra["thscode"] = "IF2701.CFE"
        payload["tables"].append(extra)
    calls = []
    responses = {
        "cmd_history_quotation": daily,
        "basic_data_service": basic,
    }

    def query(self, endpoint, payload):
        calls.append(endpoint)
        return responses[endpoint]

    client.IfindClient._query = query
    try:
        values = client.IfindClient(SECRET).fetch_contract_days(
            DAY, (CODE, "IF2701.CFE"), historical_database=True
        )
    finally:
        client.IfindClient._query = original_query
    assert len(values) == 2
    assert calls == ["cmd_history_quotation", "basic_data_service"]
    assert all(
        value.availability_convention == "database-post-eod-not-real-time-arrival"
        for value in values
    )


original_query = client.IfindClient._query


def test_batched_contract_day_rejects_basic_date_mismatch(vendor):
    vendor["basic_data_service"]["tables"][0]["time"] = ["2026-12-03"]
    with pytest.raises(client.IfindError, match="incomplete contract day"):
        client.IfindClient(SECRET).fetch_contract_days(DAY, (CODE,))


def test_missing_is_distinct_from_zero_and_close(vendor):
    table = vendor["basic_data_service"]["tables"][0]["table"]
    del table["ths_open_interest_future"]
    table["ths_settle_adj_future"] = [None]
    sample = client.IfindClient(SECRET).fetch_contract_day(DAY, CODE)
    row = sample.rows[0]
    assert row.open_interest is None and row.volume == 0
    assert row.settle is None and row.close == 201
    assert row.missing == {"open_interest": "missing", "settle": "missing"}
    assert "open_interest" not in row.provenance
    assert "settle" not in row.provenance


@pytest.mark.parametrize("problem", ["empty", "extra", "duplicate", "code", "day", "column"])
def test_rejects_invalid_daily_quotes(vendor, problem):
    rows = vendor["cmd_history_quotation"]["tables"]
    if problem == "empty":
        rows.clear()
    elif problem == "duplicate":
        rows.append(rows[0])
    elif problem == "extra":
        rows.append({"thscode": "T2612.CFE", "time": [DAY.isoformat()], "table": {}})
    elif problem == "code":
        rows[0]["thscode"] = "IF2701.CFE"
    elif problem == "day":
        rows[0]["time"] = ["2026-12-03"]
    else:
        rows[0]["table"]["volume"] = [0, 1]
    with pytest.raises(client.IfindError, match="empty, invalid or mismatched"):
        client.IfindClient(SECRET).fetch_contract_day(DAY, CODE)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ths_open_interest_future", -1),
        ("ths_settle_adj_future", float("inf")),
        ("ths_last_td_date_future", "invalid"),
        ("ths_contract_multiplier", 0),
        ("ths_contract_multiplier", "invalid-sentinel-value"),
    ],
)
def test_rejects_invalid_basic_field(vendor, field, value):
    vendor["basic_data_service"]["tables"][0]["table"][field] = [value]
    with pytest.raises(client.IfindError, match="invalid or mismatched") as exc:
        client.IfindClient(SECRET).fetch_contract_day(DAY, CODE)
    assert "invalid-sentinel-value" not in str(exc.value)
    assert exc.value.__context__ is None


def test_rejects_unclosed_date_before_queries(monkeypatch):
    def no_request(*args):
        pytest.fail("iFinD request for unclosed trade date")

    monkeypatch.setattr(client.IfindClient, "_query", no_request)
    with pytest.raises(ValueError, match="closed CFFEX trading date"):
        client.IfindClient(SECRET).fetch_contract_day(date(2999, 1, 1), CODE)


def test_historical_day_rejects_early_clock_with_bound_and_value(sample):
    raw = sample.model_dump(mode="json")
    raw["availability_convention"] = "database-post-eod-not-real-time-arrival"
    raw["observed_at"] = "2026-12-05T00:00:00+00:00"
    raw["rows"][0]["availability"] = dict.fromkeys(DAY_FIELDS, "2026-12-04T17:00:00+08:00")
    raw["rows"][0]["availability"]["close"] = "2026-12-04T16:59:00+08:00"
    with pytest.raises(ValueError) as exc:
        ContractDaySample.model_validate_json(json.dumps(raw))
    assert "17:00:00" in str(exc.value)
    assert "16:59:00" in str(exc.value)


def test_dal_open_interest_selection_respects_field_clock(vendor):
    sample = client.IfindClient(SECRET).fetch_contract_day(DAY, CODE)
    row = sample.rows[0]
    early = datetime.fromisoformat("2026-12-04T15:03:00+08:00")
    late = early + timedelta(minutes=30)
    digest = "a" * 64
    contract = Contract(CODE, DAY - timedelta(days=1), DAY + timedelta(days=30))

    def select(clock, cutoff, value):
        bar = ContractBar(
            symbol=CODE,
            day=DAY,
            open=row.open,
            high=row.high,
            low=row.low,
            close=row.close,
            volume=1,
            amount=1,
            known_at=early,
            source_digest=digest,
            open_interest=value,
            availability={"open_interest": clock},
        )
        market = MarketDay("IF", DAY, cutoff, (contract,), early, digest, (bar,))
        mapping = ContractMapping({CODE: "IF"}, early, digest)
        return point_in_time_window(
            [DAY],
            {DAY: market},
            1,
            rule="ratio",
            contract_products={DAY: mapping},
            open_interest_min_days=0,
        )

    assert select(early, early, row.open_interest).physical_bar.open_interest == 0
    with pytest.raises(RankedFuturesError) as exc:
        select(late, early, 10)
    assert (exc.value.reason, exc.value.field) == ("late", "open_interest")
    assert select(late, late, 10).physical_bar.open_interest == 10


@pytest.mark.parametrize(
    ("vendor", "canonical"), [("PP2503.DCE", "DCE.pp2503"), ("BU2503.SHF", "SHFE.bu2503")]
)
def test_production_identity_rejects_unverified_commodity(vendor, canonical):
    with pytest.raises(ValueError):
        canonical_physical_symbol(vendor, reference_date=DAY)
    with pytest.raises(ValueError):
        vendor_contract_from_canonical(canonical)


def test_contract_day_sample_rejects_unverified_commodity(sample):
    raw = sample.model_dump(mode="json")
    raw["contract"] = "PP2503.DCE"
    raw["rows"][0]["symbol"] = "PP2503.DCE"
    raw["rows"][0]["product"] = "pp"
    with pytest.raises(ValueError):
        ContractDaySample.model_validate(raw)
