from datetime import date

import pytest
from joseph_dal import CoverageCell
from joseph_dal.capability_ids import FUTURE_BAR_MINUTE
from test_providers import discover, ingest_and_stream

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind.client import IfindClient

LISTING_DAY = date(2026, 12, 21)
MATURITY_TEXT = "20270319"
CANONICAL = "CFFEX.IF2703"
VENDOR = "IF2703.CFE"


class ListingDayVendor:
    """Answers direct bar/metadata endpoints only; never serves a catalog."""

    def __init__(self, listing_day=LISTING_DAY):
        self.listing_day = listing_day
        self.calls = []

    def query(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        assert endpoint != "data_pool", "physical fetch must not read sector catalog"
        if endpoint == "high_frequency":
            day_text = payload["starttime"][:10]
            return {
                "tables": [
                    {
                        "thscode": payload["codes"],
                        "time": [f"{day_text} 09:35", f"{day_text} 09:40"],
                        "table": {
                            "open": [4100, 4102],
                            "high": [4103, 4105],
                            "low": [4098, 4100],
                            "close": [4102, 4104],
                            "volume": [120, 90],
                        },
                    }
                ]
            }
        raise AssertionError((endpoint, payload))


@pytest.fixture
def listing_vendor(monkeypatch):
    vendor = ListingDayVendor()

    def forbid_post(*a, **k):
        raise AssertionError("offline listing-day test attempted vendor HTTP transport")

    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(client_module, "_post", forbid_post)
    return vendor


@pytest.mark.parametrize("historical_database", [True, False])
def test_listing_day_minute_physical_cell_fetches_directly_without_plan(
    listing_vendor, tmp_path, historical_database
):
    settings = {"ifind_contract_bars": {"historical_database": historical_database}}
    reg = discover("ifind_contract_bars", settings)
    cell = CoverageCell(FUTURE_BAR_MINUTE, LISTING_DAY, CANONICAL, 5)
    result, rows = ingest_and_stream(reg, FUTURE_BAR_MINUTE, {cell}, tmp_path, expected_events=2)
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    assert {row["bar_timestamp"].strftime("%H:%M") for row in rows} == {"09:35", "09:40"}
    for row in rows:
        assert row["symbol"] == CANONICAL and row["instrument"] == CANONICAL
        assert row["product"] == "CFFEX.IF"
        assert "subject" not in row
        assert row["interval"] == 5
        assert row["bar_timestamp"].date() == LISTING_DAY
        assert row["known_at"].tzinfo is not None
        assert reg.provider.row_spec.cell_key(row) == cell
        if historical_database:
            assert row["known_at"] == row["bar_timestamp"]
            assert (
                row["availability_convention"]
                == "historical-viewpoint-bar-end-not-real-time-arrival"
            )
    assert {ep for ep, _ in listing_vendor.calls} == {"high_frequency"}
    assert all(
        p["codes"] == VENDOR and p["functionpara"]["Interval"] == "5"
        for _, p in listing_vendor.calls
    )
    assert all(p["starttime"][:10] == LISTING_DAY.isoformat() for _, p in listing_vendor.calls)
