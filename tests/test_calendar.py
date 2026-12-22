from datetime import UTC, date, datetime

import pytest
from joseph_dal.capability_ids import TRADING_CALENDAR
from joseph_dal.coverage import CoverageCell

from joseph_dal_ifind.calendar import calendar_source
from joseph_dal_ifind.client import IfindClient, IfindError
from joseph_dal_ifind.row_fetch import fetch_calendar, register_calendar


def stub_client(monkeypatch, dates):
    client = IfindClient("unused")
    calls = []

    def query(endpoint, payload):
        calls.append(payload)
        values = [d for d in dates if payload["startdate"] <= d <= payload["enddate"]]
        table = (
            {"time": values} if payload["functionpara"]["mode"] == "1" else {"count": len(values)}
        )
        return {"errorcode": 0, "tables": table}

    monkeypatch.setattr(client, "_query", query)
    return client, calls


def test_calendar_cross_year_batched_and_observed(monkeypatch):
    client, calls = stub_client(monkeypatch, ["2021-12-30", "2021-12-31", "2022-01-04"])
    result = client.fetch_calendar(date(2021, 12, 31), date(2022, 1, 4))
    assert [row.is_trading for row in result.rows] == [True, False, False, False, True]
    assert all(row.known_at == row.timestamp == result.observed_at for row in result.rows)
    assert result.observed_at >= datetime(2022, 1, 4, tzinfo=UTC)
    assert len(calls) == 6
    assert all(x["marketcode"] == "212020001" for x in calls)
    assert len(result.evidence) == 3


@pytest.mark.parametrize("bad", [None, True, -1, "1", 99])
def test_count_mismatch_or_invalid_fails(monkeypatch, bad):
    client, _ = stub_client(monkeypatch, ["2022-07-22"])
    original = client._query

    def broken(endpoint, payload):
        result = original(endpoint, payload)
        if payload["functionpara"]["mode"] == "2":
            result["tables"]["count"] = bad
        return result

    monkeypatch.setattr(client, "_query", broken)
    with pytest.raises(IfindError):
        client.fetch_calendar(date(2022, 7, 22), date(2022, 7, 22))


@pytest.mark.parametrize(
    "values",
    [
        ["2022-07-22", "2022-07-22"],
        ["2022-07-23", "2022-07-22"],
        ["2022-07-21"],
        [None],
    ],
)
def test_bad_date_lists_fail(monkeypatch, values):
    client, _ = stub_client(monkeypatch, [])

    def query(endpoint, payload):
        return {
            "errorcode": 0,
            "tables": {"time": values}
            if payload["functionpara"]["mode"] == "1"
            else {"count": len(values)},
        }

    monkeypatch.setattr(client, "_query", query)
    with pytest.raises(IfindError):
        client.fetch_calendar(date(2022, 7, 22), date(2022, 7, 23))


def test_empty_weekend_with_previous_session(monkeypatch):
    client, calls = stub_client(monkeypatch, ["2022-07-22", "2022-07-25"])
    result = client.fetch_calendar(date(2022, 7, 23), date(2022, 7, 24))
    assert [r.is_trading for r in result.rows] == [False, False]
    assert len(calls) == 6


def test_no_previous_session_fails_bounded(monkeypatch):
    client, calls = stub_client(monkeypatch, [])
    with pytest.raises(IfindError, match="previous-session"):
        client.fetch_calendar(date(2022, 7, 23), date(2022, 7, 24))
    assert len(calls) <= 60


def test_entries_batch_and_source_isolation(monkeypatch):
    client, calls = stub_client(monkeypatch, ["2022-07-21", "2022-07-22", "2022-07-25"])
    cells = {CoverageCell(TRADING_CALENDAR, date(2022, 7, d), None) for d in (22, 25)}
    rows = list(fetch_calendar(cells, client=client))
    assert [r["day"].day for r in rows] == [22, 25]
    assert len(calls) == 4
    assert register_calendar(client).provider.row_spec.source_identity == calendar_source(
        "212020001"
    )
    assert register_calendar(
        client, marketcode="212020003"
    ).provider.row_spec.source_identity == calendar_source("212020003")
    assert calendar_source("212020001") != calendar_source("212020003")
    assert calendar_source("212020001") not in ("ifind-calendar", "ifind-calendar-rows")
    with pytest.raises(ValueError):
        register_calendar(client, marketcode="unsupported")


def test_future_window_rejected_before_query(monkeypatch):
    from datetime import timedelta

    from joseph_dal_ifind.contract_day import SHANGHAI

    client, calls = stub_client(monkeypatch, [])
    future = datetime.now(SHANGHAI).date() + timedelta(days=2)
    with pytest.raises(ValueError, match="historical"):
        client.fetch_calendar(future, future + timedelta(days=1))
    assert not calls


def test_empty_after_source_coverage_fails_closed(monkeypatch):
    client, calls = stub_client(monkeypatch, ["2022-07-22"])
    with pytest.raises(IfindError, match="following-session"):
        client.fetch_calendar(date(2022, 7, 23), date(2022, 7, 24))
    assert len(calls) <= 60


def test_empty_before_source_coverage_fails_closed(monkeypatch):
    client, _ = stub_client(monkeypatch, ["2022-07-25"])
    with pytest.raises(IfindError, match="previous-session"):
        client.fetch_calendar(date(2022, 7, 23), date(2022, 7, 24))


def test_empty_year_inside_requested_range_needs_evidence_on_both_sides(monkeypatch):
    client, _ = stub_client(monkeypatch, ["2021-12-30", "2021-12-31"])
    with pytest.raises(IfindError, match="following-session"):
        client.fetch_calendar(date(2021, 12, 31), date(2022, 12, 31))
