import copy
import hashlib
import json
from datetime import UTC, date, datetime, timedelta

import pytest

from joseph_dal_ifind.client import IfindClient, IfindError
from joseph_dal_ifind.contract_day import (
    DAY_FIELDS,
    SHANGHAI,
    canonical_physical_symbol,
    contract_product,
    vendor_contract_from_canonical,
)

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


def test_commodity_batch_singleton_client_parity(monkeypatch):
    from joseph_dal_ifind.client import _parse_commodity_day_response

    days = [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 7), date(2026, 12, 9)]
    vendors = ("RB2503.SHF", "RB2505.SHF")
    pairs = sorted((day, code) for day in days for code in vendors)

    batch_calls = []

    def batch_query(self, endpoint, payload):
        batch_calls.append((endpoint, payload))
        assert endpoint == "cmd_history_quotation"
        return _multi_response(payload)

    monkeypatch.setattr(IfindClient, "_query", batch_query)
    batch_samples = IfindClient("fake").fetch_commodity_days(pairs)
    assert len(batch_calls) == 1
    assert batch_calls[0][1] == {
        "codes": "RB2503.SHF,RB2505.SHF",
        "indicators": "open,high,low,close,volume,amount,openInterest,settlement",
        "startdate": "2026-12-01",
        "enddate": "2026-12-09",
        "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
    }
    assert len(batch_samples) == len(pairs)

    singleton_samples = []
    for day, code in pairs:
        raw = response(code, day=day, table=_point_values(code, day))
        singleton_samples.append(_parse_commodity_day_response(raw, day, code, CLOCK))
    singleton_samples_by_pair = {(s.trade_date, s.contract): s for s in singleton_samples}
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


def test_commodity_batch_multiple_contracts_same_day_one_call(monkeypatch):
    codes = ("RB2503.SHF", "AG2506.SHF", "M2503.DCE", "CS2503.DCE")
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        return _multi_response(payload)

    monkeypatch.setattr(IfindClient, "_query", query)
    samples = IfindClient("fake").fetch_commodity_days([(DAY, code) for code in codes])
    assert len(calls) == 1
    payload = calls[0][1]
    assert payload["codes"] == ",".join(sorted(codes))
    assert payload["startdate"] == payload["enddate"] == DAY.isoformat()
    assert len(samples) == len(codes)
    by_contract = {sample.contract: sample for sample in samples}
    assert set(by_contract) == set(codes)
    for code in codes:
        sample = by_contract[code]
        row = sample.rows[0]
        assert sample.trade_date == DAY
        assert row.product == contract_product(code, reference_date=DAY)
        assert row.close == _point_values(code, DAY)["close"][0]
        assert sample.amount == _point_values(code, DAY)["amount"][0]


def test_commodity_batch_sparse_contract_sets_never_cartesian(monkeypatch):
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

    payloads.clear()
    IfindClient("fake").fetch_commodity_days(sorted(requested))
    for payload in payloads:
        codes = set(payload["codes"].split(","))
        start, end = (
            date.fromisoformat(payload["startdate"]),
            date.fromisoformat(payload["enddate"]),
        )
        covered_requested = {
            (d, code) for d, code in requested if code in codes and start <= d <= end
        }
        assert codes in ({a, b}, {a, c}, {a})
        assert covered_requested
        if codes == {a, b}:
            assert end < day2
        if codes == {a, c}:
            assert start == end == day2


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


def test_commodity_batch_later_chunk_failure_fails_closed(monkeypatch):
    day1, day2 = date(2026, 12, 1), date(2026, 12, 2)
    pairs = [(day1, "M2503.DCE"), (day2, "RB2503.SHF")]
    calls = []

    def query(self, endpoint, payload):
        calls.append(payload)
        drop = [(day2, "RB2503.SHF")] if payload["codes"] == "RB2503.SHF" else []
        return _multi_response(payload, drop=drop)

    monkeypatch.setattr(IfindClient, "_query", query)
    with pytest.raises(IfindError):
        IfindClient("fake").fetch_commodity_days(pairs)
    assert len(calls) == 2  # second sparse group was attempted and failed closed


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
