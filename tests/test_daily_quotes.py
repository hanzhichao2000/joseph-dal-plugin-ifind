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
