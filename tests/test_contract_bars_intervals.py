import json
from dataclasses import dataclass
from datetime import UTC, date, datetime

import pytest
from joseph_dal import CoverageCell
from joseph_dal.batch import _BatchSource
from joseph_dal.capability_ids import FUTURE_BAR_MINUTE
from joseph_dal.exceptions import ProviderDiscoveryError
from joseph_dal.preflight import GapError, SourceSpec, preflight
from test_providers import discover, ingest_and_stream

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind.client import IfindClient, IfindError
from joseph_dal_ifind.row_fetch import fetch_bars

DAY = date(2026, 12, 4)
SYMBOL = "CFFEX.IF2612"
FIVE_MINUTE_SOURCE = (
    "ifind_contract_bars:6796e5f899d7a4e466e1827c9eaccfe76d21a3efcccfa8d854eab50fbd626feb"
)
SETTINGS = {
    "historical_database": True,
    "session_start": "10:01",
    "session_end": "10:03",
}


class BarVendor:
    """Answers high-frequency requests with bars on the requested interval's grid."""

    def __init__(self, *, drop=None, null=None, extra_time=None):
        self.calls = []
        self.drop = drop
        self.null = null
        self.extra_time = extra_time

    def query(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        assert endpoint == "high_frequency"
        step = int(payload["functionpara"]["Interval"])
        start = int(payload["starttime"][14:16])
        end = int(payload["endtime"][14:16])
        minutes = [m for m in range(start, end + 1) if m % step == 0]
        times = [f"{DAY.isoformat()} 10:{m:02d}" for m in minutes]
        if self.extra_time:
            times.append(self.extra_time)
        n = len(times)
        table = {
            "open": [200] * n,
            "high": [203] * n,
            "low": [199] * n,
            "close": [201] * n,
            "volume": [400] * n,
        }
        if self.drop:
            del table[self.drop]
        if self.null:
            table[self.null][0] = None
        return {"tables": [{"thscode": "IF2612.CFE", "time": times, "table": table}]}


@pytest.fixture
def vendor(monkeypatch):
    fake = BarVendor()
    monkeypatch.setattr(IfindClient, "_query", fake.query)
    monkeypatch.setattr(
        client_module, "_post", lambda *a, **k: pytest.fail("offline test attempted HTTP")
    )
    return fake


@dataclass(frozen=True)
class RawCell:
    capability_id: str
    day: date
    symbol: str
    interval: int | None


def cell(interval):
    return CoverageCell(FUTURE_BAR_MINUTE, DAY, SYMBOL, interval)


def fetch(settings, cells):
    registration = discover("ifind_contract_bars", {"ifind_contract_bars": settings})
    return list(registration.provider.row_spec.fetch(cells).rows)


def test_one_minute_cell_requests_and_returns_one_minute_bars(vendor, tmp_path):
    registration = discover("ifind_contract_bars", {"ifind_contract_bars": SETTINGS})
    result, rows = ingest_and_stream(
        registration, FUTURE_BAR_MINUTE, {cell(1)}, tmp_path, expected_events=3
    )
    assert registration.provider.coverage(result.revisions[0].revision).cells == {cell(1)}
    assert [row["bar_timestamp"].strftime("%H:%M") for row in rows] == ["10:01", "10:02", "10:03"]
    assert all(row["interval"] == 1 and row["instrument"] == SYMBOL for row in rows)
    assert {call[1]["functionpara"]["Interval"] for call in vendor.calls} == {"1"}


def test_five_minute_cell_is_unchanged(vendor, tmp_path):
    settings = {**SETTINGS, "session_start": "10:00", "session_end": "10:05"}
    registration = discover("ifind_contract_bars", {"ifind_contract_bars": settings})
    assert registration.provider.row_spec.source == registration.provider.row_spec.source_identity
    _, rows = ingest_and_stream(
        registration, FUTURE_BAR_MINUTE, {cell(5)}, tmp_path, expected_events=2
    )
    assert [row["bar_timestamp"].strftime("%H:%M") for row in rows] == ["10:00", "10:05"]
    assert all(row["interval"] == 5 for row in rows)
    assert {call[1]["functionpara"]["Interval"] for call in vendor.calls} == {"5"}
    default = discover(
        "ifind_contract_bars", {"ifind_contract_bars": {"historical_database": True}}
    )
    assert default.provider.row_spec.source == FIVE_MINUTE_SOURCE


@pytest.mark.parametrize("interval", [3, None])
def test_undeclared_or_missing_interval_fails_before_vendor_call(vendor, interval):
    bad = RawCell(FUTURE_BAR_MINUTE, DAY, SYMBOL, interval)
    with pytest.raises(ValueError, match=f"interval {interval!r}"):
        fetch(SETTINGS, frozenset({bad}))
    assert vendor.calls == []
    with pytest.raises(ValueError, match=f"got interval {interval!r}"):
        list(fetch_bars({bad}, client=None, instruments={}, intervals={}))


def test_bounds_off_the_five_minute_grid_are_accepted_for_one_minute_only(vendor):
    rows = fetch(SETTINGS, frozenset({cell(1)}))
    assert {row["bar_timestamp"].strftime("%H:%M") for row in rows} == {"10:01", "10:02", "10:03"}
    calls = len(vendor.calls)
    with pytest.raises(ValueError, match="five-minute grid"):
        fetch(SETTINGS, frozenset({cell(5)}))
    assert len(vendor.calls) == calls


@pytest.mark.parametrize("bound", ["session_start", "session_end"])
def test_bounds_with_seconds_are_rejected_naming_the_bound(vendor, bound):
    with pytest.raises(ProviderDiscoveryError, match=bound):
        discover("ifind_contract_bars", {"ifind_contract_bars": {**SETTINGS, bound: "10:01:30"}})
    with pytest.raises(ValueError, match="one-minute grid"):
        IfindClient("x").fetch_bars(
            DAY,
            "IF2612.CFE",
            datetime.fromisoformat("2026-12-04T10:01:30+08:00"),
            datetime.fromisoformat("2026-12-04T10:03:00+08:00"),
            interval=1,
        )
    with pytest.raises(ValueError, match="one-minute grid"):
        IfindClient("x").fetch_bars(
            DAY,
            "IF2612.CFE",
            datetime.fromisoformat("2026-12-04T10:01:00+08:00"),
            datetime.fromisoformat("2026-12-04T10:03:00.5+08:00"),
            interval=1,
        )
    assert vendor.calls == []


@pytest.mark.parametrize("field", ["open", "high", "low", "close", "volume"])
@pytest.mark.parametrize("kind", ["missing", "null"])
def test_incomplete_one_minute_bars_name_the_field(monkeypatch, field, kind):
    fake = BarVendor(**{"drop" if kind == "missing" else "null": field})
    monkeypatch.setattr(IfindClient, "_query", fake.query)
    with pytest.raises(IfindError, match=f"missing.*{field}"):
        fetch(SETTINGS, frozenset({cell(1)}))


def test_one_minute_bar_outside_bounds_is_named_and_no_rows_returned(monkeypatch):
    fake = BarVendor(extra_time=f"{DAY.isoformat()} 10:04")
    monkeypatch.setattr(IfindClient, "_query", fake.query)
    with pytest.raises(
        IfindError, match=r"one-minute bars: bar 2026-12-04T10:04:00\+08:00 outside"
    ):
        fetch(SETTINGS, frozenset({cell(1)}))


def test_intervals_do_not_share_revisions_or_cache_entries(vendor, tmp_path):
    registration = discover(
        "ifind_contract_bars",
        {"ifind_contract_bars": {**SETTINGS, "session_start": "10:00", "session_end": "10:05"}},
    )
    admitted = {}
    for interval in (1, 5):
        source = _BatchSource(
            registration,
            registration.capabilities[FUTURE_BAR_MINUTE],
            "local_first",
            tmp_path / "work",
            tmp_path / "target",
            on_gap="reject",
        )
        roots = tuple(source.acquire(frozenset({cell(interval)})))
        result = preflight(
            {cell(interval)}, SourceSpec(source, revisions=roots), persist_manifest=False
        )
        admitted[interval] = (source, roots, result.revisions[0].revision)
    (_, roots1, revision1), (source5, roots5, revision5) = admitted[1], admitted[5]
    assert roots1 != roots5 and roots1[0].name != roots5[0].name
    assert sorted(path.name for path in (tmp_path / "target").iterdir()) == sorted(
        [roots1[0].name, roots5[0].name]
    )
    coverage = registration.provider.coverage
    assert coverage(revision1).cells == {cell(1)}
    assert coverage(revision5).cells == {cell(5)}
    receipts = [json.loads((root / "receipt.json").read_text()) for root in (roots1[0], roots5[0])]
    assert receipts[0] != receipts[1]
    with pytest.raises(GapError):
        preflight({cell(1)}, SourceSpec(source5, revisions=roots5), persist_manifest=False)
    assert {call[1]["functionpara"]["Interval"] for call in vendor.calls} == {"1", "5"}


def test_historical_clock_convention_is_kept_for_one_minute(vendor):
    rows = fetch(SETTINGS, frozenset({cell(1)}))
    assert rows
    for row in rows:
        assert row["known_at"] == row["timestamp"] == row["bar_timestamp"]
        assert row["availability_convention"] == (
            "historical-viewpoint-bar-end-not-real-time-arrival"
        )
        assert row["observed_at"] is not None
        assert datetime.fromisoformat(row["observed_at"]) >= row["bar_timestamp"].astimezone(UTC)
