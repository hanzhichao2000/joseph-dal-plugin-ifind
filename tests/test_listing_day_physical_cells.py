from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from joseph_dal import CoverageCell
from joseph_dal.capability_ids import FUTURE_BAR, FUTURE_BAR_MINUTE
from test_commodity_offline import response as commodity_response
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
        if endpoint == "cmd_history_quotation":
            day_text = payload["startdate"]
            return {
                "tables": [
                    {
                        "thscode": code,
                        "time": [day_text],
                        "table": {
                            "open": [4100],
                            "high": [4105],
                            "low": [4098],
                            "close": [4104],
                            "volume": [1000],
                        },
                    }
                    for code in payload["codes"].split(",")
                ]
            }
        if endpoint == "basic_data_service":
            day_text = LISTING_DAY.isoformat()
            return {
                "tables": [
                    {
                        "thscode": code,
                        "table": {
                            "ths_open_interest_future": [50],
                            "ths_settle_adj_future": [4103],
                            "ths_contract_listed_date_future": [day_text],
                            "ths_last_td_date_future": [MATURITY_TEXT],
                            "ths_contract_multiplier": [300],
                        },
                    }
                    for code in payload["codes"].split(",")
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
def test_listing_day_daily_physical_cell_fetches_directly_without_plan(
    listing_vendor, tmp_path, historical_database
):
    settings = {"ifind_contract_day": {"historical_database": historical_database}}
    reg = discover("ifind_contract_day", settings)
    cell = CoverageCell(FUTURE_BAR, LISTING_DAY, CANONICAL)
    result, rows = ingest_and_stream(reg, FUTURE_BAR, {cell}, tmp_path, expected_events=1)
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    (row,) = rows
    assert row["symbol"] == CANONICAL and row["product"] == "CFFEX.IF"
    assert "subject" not in row
    assert row["listing_date"] == LISTING_DAY
    assert row["maturity_date"] == date(2027, 3, 19)
    assert reg.provider.row_spec.cell_key(row) == cell
    if historical_database:
        post_eod = datetime(
            LISTING_DAY.year,
            LISTING_DAY.month,
            LISTING_DAY.day,
            17,
            0,
            tzinfo=ZoneInfo("Asia/Shanghai"),
        )
        assert row["known_at"] == post_eod and datetime.fromisoformat(row["timestamp"]) == post_eod
        assert all(clock == post_eod for clock in row["field_known_at"].values())
        assert row["availability_convention"] == "database-post-eod-not-real-time-arrival"
    else:
        assert row["known_at"].tzinfo is not None
        assert row["availability_convention"] is None
    assert {ep for ep, _ in listing_vendor.calls} <= {
        "cmd_history_quotation",
        "basic_data_service",
    }
    assert all(
        "CFFEX." not in str(p["codes"]) and p["codes"] == VENDOR for _, p in listing_vendor.calls
    )
    assert all(
        p.get("startdate", LISTING_DAY.isoformat()) == LISTING_DAY.isoformat()
        for _, p in listing_vendor.calls
    )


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


@pytest.mark.parametrize(
    ("symbol", "vendor_code", "product"),
    [("SHFE.rb2705", "RB2705.SHF", "SHFE.rb"), ("DCE.m2705", "M2705.DCE", "DCE.m")],
)
def test_listing_day_commodity_physical_daily_fetches_directly_without_plan(
    monkeypatch, tmp_path, symbol, vendor_code, product
):
    calls = []
    acquisition = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)
    listing_day = date(2026, 12, 21)

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        return commodity_response(payload["codes"], day=date.fromisoformat(payload["startdate"]))

    parse = client_module._parse_commodity_day_response

    def patched(response_obj, day, code, observed):
        return parse(response_obj, day, code, acquisition)

    monkeypatch.setattr(client_module, "_parse_commodity_day_response", patched)
    monkeypatch.setattr(IfindClient, "_query", query)
    reg = discover("ifind_contract_day", {"ifind_contract_day": {}})
    cell = CoverageCell(FUTURE_BAR, listing_day, symbol)
    result, rows = ingest_and_stream(reg, FUTURE_BAR, {cell}, tmp_path, expected_events=1)
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    (row,) = rows
    assert row["symbol"] == symbol and row["product"] == product
    assert "subject" not in row
    assert reg.provider.row_spec.cell_key(row) == cell
    assert row["known_at"].tzinfo is not None
    assert row["known_at"] >= acquisition
    assert {ep for ep, _ in calls} == {"cmd_history_quotation"}
    assert all(p["codes"] == vendor_code for _, p in calls)
