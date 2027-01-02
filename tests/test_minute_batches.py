from datetime import date, timedelta

import pytest
from joseph_dal import CoverageCell
from joseph_dal.capability_ids import FUTURE_BAR_MINUTE, SPOT_BAR_MINUTE
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from test_providers import discover, ingest_and_stream

from joseph_dal_ifind.client import IfindClient, IfindError

DAY = date(2024, 1, 2)
CONTRACTS = ("CFFEX.IF2401", "CFFEX.IH2401")
INDEXES = ("000300.SH", "000905.SH")
FUTURES = "ifind_contract_bars"
SPOT = "ifind_index_bars"


def registration(size, name=FUTURES, **settings):
    return discover(
        name, {name: {"historical_database": True, "minute_batch_size": size, **settings}}
    )


def cells(days, codes=CONTRACTS, interval=5):
    return {
        CoverageCell(
            SPOT_BAR_MINUTE if code.endswith(".SH") else FUTURE_BAR_MINUTE,
            DAY + timedelta(days=i),
            code,
            interval,
        )
        for i in days
        for code in codes
    }


class Vendor:
    def __init__(self):
        self.calls = []
        self.mutate = lambda tables: None

    def query(self, endpoint, payload):
        assert endpoint == "high_frequency"
        assert payload["functionpara"]["Fill"] == "Original"
        self.calls.append(payload)
        first, last = (date.fromisoformat(payload[k][:10]) for k in ("starttime", "endtime"))
        times = [f"{first + timedelta(days=i)} 09:35" for i in range((last - first).days + 1)]
        tables = []
        for code in reversed(payload["codes"].split(",")):
            values = [sum(map(ord, code)) + int(t[8:10]) for t in times]
            tables.append(
                {
                    "thscode": code,
                    "time": times.copy(),
                    "table": {
                        name: values.copy() for name in ("open", "high", "low", "close", "volume")
                    },
                }
            )
        self.mutate(tables)
        return {"tables": tables}


@pytest.fixture
def vendor(monkeypatch):
    v = Vendor()
    monkeypatch.setattr(IfindClient, "_query", v.query)
    return v


@pytest.mark.parametrize(
    "name,codes,interval", [(FUTURES, CONTRACTS, 1), (FUTURES, CONTRACTS, 5), (SPOT, INDEXES, 5)]
)
def test_same_rows_one_call_instead_of_four(vendor, name, codes, interval):
    requested = cells(range(2), codes, interval)

    def read(size):
        rows = registration(size, name).provider.row_spec.fetch(requested).rows
        assert all(r["known_at"] == r["bar_timestamp"] and r["observed_at"] for r in rows)
        return [{k: v for k, v in r.items() if k != "observed_at"} for r in rows]

    old = read(1)
    assert len(vendor.calls) == 4
    vendor.calls.clear()
    assert read(16) == old
    assert len(old) == 4 and len(vendor.calls) == 1
    assert vendor.calls[0]["functionpara"]["Interval"] == str(interval)


def test_sparse_dates_rollover_interval_and_cap(vendor):
    requested = cells([0, 1, 3, 4]) | cells([2], CONTRACTS[:1]) | cells([0, 1], interval=1)
    rows = registration(4).provider.row_spec.fetch(requested).rows
    assert len(rows) == len(requested)
    assert [(p["starttime"][:10], p["endtime"][:10], p["codes"]) for p in vendor.calls] == [
        ("2024-01-02", "2024-01-03", "IF2401.CFE,IH2401.CFE"),
        ("2024-01-02", "2024-01-03", "IF2401.CFE,IH2401.CFE"),
        ("2024-01-04", "2024-01-04", "IF2401.CFE"),
        ("2024-01-05", "2024-01-06", "IF2401.CFE,IH2401.CFE"),
    ]
    vendor.calls.clear()
    registration(2).provider.row_spec.fetch(cells([0, 1, 3], (*CONTRACTS, "CFFEX.IC2401")))
    assert len(vendor.calls) == 6
    assert all(
        len(p["codes"].split(",")) <= 2 and p["starttime"][:10] == p["endtime"][:10]
        for p in vendor.calls
    )


def test_slice_never_crosses_dates(vendor):
    registration(16, session_end="09:40").provider.row_spec.fetch(cells([0, 1]))
    assert len(vendor.calls) == 2
    assert all(p["endtime"].endswith("09:40:00") for p in vendor.calls)


def test_binding_reuses_physical_and_preserves_coverage(vendor, tmp_path):
    binding = ContractBinding(by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2401", "CFFEX.IF2402")})
    requested = cells([0], ("CFFEX.IF", "CFFEX.IF2401"))
    reg = registration(16)
    with contract_binding_scope(binding):
        _, rows = ingest_and_stream(reg, FUTURE_BAR_MINUTE, requested, tmp_path, expected_events=3)
    assert {reg.provider.row_spec.cell_key(row) for row in rows} == requested
    assert [p["codes"] for p in vendor.calls] == ["IF2401.CFE,IF2402.CFE"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t.pop(),
        lambda t: t[0].update(thscode=t[1]["thscode"]),
        lambda t: t[0].update(thscode="IC2401.CFE"),
        lambda t: t[0]["table"]["close"].pop(),
        lambda t: t[0]["time"].__setitem__(1, t[0]["time"][0]),
        lambda t: t[0]["time"].__setitem__(1, "2024-01-04 09:35"),
        lambda t: t[0]["time"].__setitem__(1, "2024-01-02 09:40"),
        lambda t: t[0]["time"].__setitem__(1, "2024-01-03 09:36"),
    ],
)
def test_reject_corruption_without_reissuing(vendor, mutate):
    vendor.mutate = mutate
    with pytest.raises(IfindError):
        registration(16).provider.row_spec.fetch(cells([0, 1]))
    assert len(vendor.calls) == 1


@pytest.mark.parametrize("size", [True, 0, 17, 1.5])
def test_invalid_size_before_http(vendor, size):
    from joseph_dal.exceptions import ProviderDiscoveryError

    with pytest.raises(ProviderDiscoveryError):
        registration(size)
    assert not vendor.calls


def test_batch_clock_is_not_delayed_by_later_requests(vendor, monkeypatch):
    from datetime import UTC, datetime

    from joseph_dal_ifind import client

    class Clock(datetime):
        fromisoformat = staticmethod(datetime.fromisoformat)

        @staticmethod
        def now(tz):
            return datetime(2025, 1, len(vendor.calls), tzinfo=UTC)

    monkeypatch.setattr(client, "datetime", Clock)
    rows = registration(2, historical_database=False).provider.row_spec.fetch(cells([0, 1])).rows
    assert [row["known_at"].day for row in rows] == [1, 1, 2, 2]


@pytest.mark.parametrize("size", [1, 16])
@pytest.mark.parametrize("interval", [1, 5])
def test_late_response_and_research_bar_end(vendor, monkeypatch, size, interval):
    from datetime import UTC, datetime, timedelta

    from joseph_dal_ifind import client

    end = datetime(2024, 1, 2, 1, 35, tzinfo=UTC)
    cutoff = end + timedelta(minutes=1)
    received = cutoff + timedelta(minutes=2)

    class Clock(datetime):
        fromisoformat = staticmethod(datetime.fromisoformat)

        @classmethod
        def now(cls, tz):
            return received

    monkeypatch.setattr(client, "datetime", Clock)
    requested = cells([0], interval=interval)
    for research in (False, True):
        spec = registration(size, historical_database=research).provider.row_spec
        rows = spec.fetch(requested).rows
        assert len(rows) == 2
        for row in rows:
            assert row["bar_timestamp"] == end
            assert row["observed_at"] == received.isoformat()
            assert row["known_at"] == row["timestamp"] == (end if research else received)
            assert (row["known_at"] <= cutoff) is research
            assert row["availability_convention"] == (
                "historical-viewpoint-bar-end-not-real-time-arrival" if research else None
            )


def test_full_session_params(vendor):
    registration(16).provider.row_spec.fetch(cells([0, 1]))
    params = vendor.calls[0]["functionpara"]
    assert (params["startTime"], params["endTime"]) == ("09:30:00", "15:00:00")


def test_observed_fetch_rejects_research_sample_or_missing_clock(vendor):
    from datetime import time

    from joseph_dal_ifind.providers import _session_bounds
    from joseph_dal_ifind.row_fetch import minute_rows

    (cell,) = cells([0], CONTRACTS[:1])
    code = "IF2401.CFE"

    sample = IfindClient("unused").fetch_bars(
        DAY, code, *_session_bounds(DAY, time(9, 30), time(15)), historical_database=True
    )
    with pytest.raises(ValueError, match="research"):
        list(minute_rows(cell, code, sample, False))
    unstamped = sample.model_copy(update={"observed_at": None, "availability_convention": None})
    with pytest.raises(ValueError, match="observation"):
        list(minute_rows(cell, code, unstamped, False))
