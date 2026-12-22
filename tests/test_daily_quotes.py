from datetime import date, datetime
from unittest.mock import Mock

import pytest

from joseph_dal_ifind.client import IfindClient, IfindError
from joseph_dal_ifind.daily_quotes import fetch_daily

START = date(2024, 12, 2)
END = date(2024, 12, 4)
FUTURE = "IF2412.CFE"
INDEX = "000300.SH"


def sample(code):
    return {
        "thscode": code,
        "time": ["2024-12-02", "2024-12-04"],
        "table": {
            "open": [4010, 4080],
            "high": [4060, 4080],
            "low": [4000, 4040],
            "close": [4040, 4070],
            "volume": [100, 120],
            "amount": [120123456, 145987654],
        },
    }


def test_range_batch_native_amount_unknown_clock():
    client = Mock(spec=IfindClient)
    client._query.return_value = {"tables": [sample(FUTURE), sample(INDEX)]}
    rows = fetch_daily(client, (FUTURE, INDEX, FUTURE), START, END)
    client._query.assert_called_once_with(
        "cmd_history_quotation",
        {
            "codes": "000300.SH,IF2412.CFE",
            "indicators": "open,high,low,close,volume,amount",
            "startdate": "2024-12-02",
            "enddate": "2024-12-04",
            "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
        },
    )
    assert [(r["symbol"], r["day"]) for r in rows] == [
        (code, day) for code in (INDEX, FUTURE) for day in ("2024-12-02", "2024-12-04")
    ]
    assert rows[-1] == {
        "symbol": FUTURE,
        "day": "2024-12-04",
        "open": 4080,
        "high": 4080,
        "low": 4040,
        "close": 4070,
        "volume": 120,
        "amount": 145987654,
        "known_at": None,
    }


def test_legacy_daily_helper_does_not_expand_to_dce():
    client = Mock(spec=IfindClient)
    with pytest.raises(ValueError, match="physical|CFFEX|SHFE"):
        fetch_daily(client, ("M2503.DCE",), START, END)
    client._query.assert_not_called()


def test_shfe_physical_raw_values_and_sample_evidence():
    from joseph_dal_ifind.daily_quotes import fetch_shfe_daily

    client = Mock(spec=IfindClient)
    data = sample("XX2505.SHF")
    data["time"] = ["2025-04-14", "2025-04-15"]
    client._query.return_value = {"tables": [data]}
    days = (date(2025, 4, 14), date(2025, 4, 15))
    rows = fetch_shfe_daily(client, "XX2505.SHF", days[0], days[-1], expected_days=days)
    assert rows[0]["amount"] == 120123456
    assert rows[0]["units"] is None
    assert rows[0]["unit_evidence"] is None
    assert "normalized" not in rows[0]


def test_shfe_missing_expected_day_is_error():
    from joseph_dal_ifind.daily_quotes import fetch_shfe_daily

    client = Mock(spec=IfindClient)
    data = sample("XX2505.SHF")
    data["time"] = ["2025-04-14", "2025-04-16"]
    client._query.return_value = {"tables": [data]}
    days = tuple(date(2025, 4, d) for d in (14, 15, 16))
    with pytest.raises(IfindError, match="missing"):
        fetch_shfe_daily(client, "XX2505.SHF", days[0], days[-1], expected_days=days)


def test_shfe_normalization_requires_explicit_matching_profile():
    from joseph_dal_ifind.daily_quotes import UnitEvidenceRequired, fetch_shfe_daily

    client = Mock(spec=IfindClient)
    data = sample("XX2505.SHF")
    data["time"] = ["2025-04-14", "2025-04-15"]
    client._query.return_value = {"tables": [data]}
    days = (date(2025, 4, 14), date(2025, 4, 15))
    with pytest.raises(UnitEvidenceRequired):
        fetch_shfe_daily(
            client, "XX2505.SHF", days[0], days[-1], expected_days=days, normalize=True
        )


def test_missing_symbol_day_and_turnover_stay_missing():
    client = Mock(spec=IfindClient)
    part = sample(FUTURE)
    part["table"]["amount"][0] = None
    client._query.return_value = {"tables": [part]}
    rows = fetch_daily(client, (FUTURE, INDEX), START, END)
    assert [(r["symbol"], r["day"]) for r in rows] == [(FUTURE, "2024-12-04")]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t.append(t[0]),
        lambda t: t[0].update(thscode=INDEX),
        lambda t: t[0].update(time=["2024-12-04", "2024-12-04"]),
        lambda t: t[0]["time"].append("2024-12-05"),
        lambda t: t[0]["time"].__setitem__(0, "2024-12-01"),
        lambda t: t[0]["table"].pop("amount"),
        lambda t: t[0]["table"].update(amount=[True, 120]),
        lambda t: t[0]["table"].update(amount=[float("nan"), 120]),
        lambda t: t[0]["table"].update(volume=[-1, 0]),
        lambda t: t[0]["table"].update(low=[5000, 4900]),
    ],
)
def test_reject_inconsistent_response_without_retry(mutate):
    client = Mock(spec=IfindClient)
    tables = [sample(FUTURE)]
    mutate(tables)
    client._query.return_value = {"tables": tables}
    with pytest.raises(IfindError, match="invalid daily quote tables"):
        fetch_daily(client, (FUTURE,), START, END)
    client._query.assert_called_once()


@pytest.mark.parametrize(
    "codes,start,end",
    [
        ((), START, END),
        (("IF-M1",), START, END),
        (("IF2413.CFE",), START, END),
        ((FUTURE,), END, START),
        ((INDEX,), datetime(2024, 12, 2), END),
        ((INDEX,), START, date.max),
    ],
)
def test_reject_bad_request_before_call(codes, start, end):
    client = Mock(spec=IfindClient)
    with pytest.raises(ValueError):
        fetch_daily(client, codes, start, end)
    client._query.assert_not_called()


@pytest.mark.parametrize("change", ["contract", "range", "units", "unverified", "evidence"])
def test_shfe_profile_must_match(change):
    from joseph_dal_ifind.daily_quotes import UnitEvidenceRequired, UnitProfile, fetch_shfe_daily

    days = (date(2025, 4, 14), date(2025, 4, 15))
    units = {
        "open": "CNY/tonne",
        "high": "CNY/tonne",
        "low": "CNY/tonne",
        "close": "CNY/tonne",
        "volume": "lot",
        "amount": "CNY_10000",
    }
    options = {
        "contract": "XX2505.SHF",
        "start": days[0],
        "end": days[1],
        "units": units,
        "evidence": "synthetic evidence",
        "verified": True,
    }
    if change == "contract":
        options["contract"] = "AL2505.SHF"
    if change == "range":
        options["end"] = days[0]
    if change == "units":
        options["units"] = {**units, "amount": "CNY"}
    if change == "unverified":
        options["verified"] = False
    if change == "evidence":
        options["evidence"] = ""
    client = Mock(spec=IfindClient)
    with pytest.raises(UnitEvidenceRequired):
        fetch_shfe_daily(
            client,
            "XX2505.SHF",
            *days,
            expected_days=days,
            normalize=True,
            unit_profile=UnitProfile(**options),
        )
    client._query.assert_not_called()


def test_shfe_explicit_profile_normalizes_without_overwriting_raw():
    from joseph_dal_ifind.daily_quotes import UnitProfile, fetch_shfe_daily

    days = (date(2025, 4, 14), date(2025, 4, 15))
    units = {
        "open": "CNY/tonne",
        "high": "CNY/tonne",
        "low": "CNY/tonne",
        "close": "CNY/tonne",
        "volume": "lot",
        "amount": "CNY_10000",
    }
    profile = UnitProfile("XX2505.SHF", *days, units, "synthetic evidence", True)
    client = Mock(spec=IfindClient)
    data = sample("XX2505.SHF")
    data["time"] = [d.isoformat() for d in days]
    client._query.return_value = {"tables": [data]}
    row = fetch_shfe_daily(
        client, "XX2505.SHF", *days, expected_days=days, normalize=True, unit_profile=profile
    )[0]
    assert row["amount"] == 120123456
    assert row["normalized"]["amount"] == 1201234560000
    assert row["unit_evidence"] == "synthetic evidence"


@pytest.mark.parametrize(
    "mutation", ["wrong_contract", "duplicate", "nan", "inf", "null", "bad_ohlc"]
)
def test_shfe_invalid_response_fails(mutation):
    from joseph_dal_ifind.daily_quotes import fetch_shfe_daily

    days = (date(2025, 4, 14), date(2025, 4, 15))
    data = sample("XX2505.SHF")
    data["time"] = [d.isoformat() for d in days]
    if mutation == "wrong_contract":
        data["thscode"] = "AL2505.SHF"
    if mutation == "duplicate":
        data["time"][1] = data["time"][0]
    if mutation == "nan":
        data["table"]["volume"][0] = float("nan")
    if mutation == "inf":
        data["table"]["amount"][0] = float("inf")
    if mutation == "null":
        data["table"]["amount"][0] = None
    if mutation == "bad_ohlc":
        data["table"]["high"][0] = 1
    client = Mock(spec=IfindClient)
    client._query.return_value = {"tables": [data]}
    with pytest.raises(IfindError):
        fetch_shfe_daily(client, "XX2505.SHF", *days, expected_days=days)


@pytest.mark.parametrize("code", ["RB2500.SHF", "RB2513.SHF", "rb2505.SHF", "XX2505.DCE", "RB.SHF"])
def test_shfe_invalid_contract_before_query(code):
    from joseph_dal_ifind.daily_quotes import fetch_shfe_daily

    day = date(2025, 4, 14)
    client = Mock(spec=IfindClient)
    with pytest.raises(ValueError):
        fetch_shfe_daily(client, code, day, day, expected_days=(day,))
    client._query.assert_not_called()


def test_shfe_generic_helper_does_not_silently_drop_missing_rows():
    client = Mock(spec=IfindClient)
    data = sample("XX2505.SHF")
    data["table"]["amount"][0] = None
    client._query.return_value = {"tables": [data]}
    with pytest.raises(IfindError):
        fetch_daily(client, ("XX2505.SHF",), START, END)


@pytest.mark.parametrize("amount,overflow", [(1e308, True), (1e304, False)])
def test_shfe_normalized_amount_must_remain_finite(amount, overflow):
    from joseph_dal_ifind.daily_quotes import UnitProfile, fetch_shfe_daily

    days = (date(2025, 4, 14), date(2025, 4, 15))
    units = dict.fromkeys(("open", "high", "low", "close"), "CNY/tonne")
    units.update(volume="lot", amount="CNY_10000")
    profile = UnitProfile("XX2505.SHF", *days, units, "synthetic evidence", True)
    data = sample("XX2505.SHF")
    data["time"] = [d.isoformat() for d in days]
    data["table"]["amount"][0] = amount
    client = Mock(spec=IfindClient)
    client._query.return_value = {"tables": [data]}
    if overflow:
        with pytest.raises(IfindError, match="normalized amount"):
            fetch_shfe_daily(
                client,
                "XX2505.SHF",
                *days,
                expected_days=days,
                normalize=True,
                unit_profile=profile,
            )
    else:
        rows = fetch_shfe_daily(
            client, "XX2505.SHF", *days, expected_days=days, normalize=True, unit_profile=profile
        )
        assert rows[0]["normalized"]["amount"] == amount * 10000


def test_shfe_profile_snapshot_survives_mutation_during_query():
    from joseph_dal_ifind.daily_quotes import UnitProfile, fetch_shfe_daily

    days = (date(2025, 4, 14), date(2025, 4, 15))
    units = dict.fromkeys(("open", "high", "low", "close"), "CNY/tonne")
    units.update(volume="lot", amount="CNY_10000")
    profile = UnitProfile("XX2505.SHF", *days, units, "synthetic evidence", True)
    data = sample("XX2505.SHF")
    data["time"] = [d.isoformat() for d in days]
    client = Mock(spec=IfindClient)

    def query(*args, **kwargs):
        units["amount"] = "CNY"
        return {"tables": [data]}

    client._query.side_effect = query
    rows = fetch_shfe_daily(
        client, "XX2505.SHF", *days, expected_days=days, normalize=True, unit_profile=profile
    )
    assert rows[0]["units"]["amount"] == "CNY_10000"
    assert rows[0]["normalized"]["amount"] == rows[0]["amount"] * 10000
