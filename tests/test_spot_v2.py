from datetime import date
from types import SimpleNamespace

import pytest
from joseph_dal import CoverageCell

from joseph_dal_ifind.client import IfindClient
from joseph_dal_ifind.spot_v2 import _decode, create

DAY = date(2024, 1, 3)


def credentials():
    return SimpleNamespace(auth_source=SimpleNamespace(as_dict=dict), field=lambda _: "synthetic")


def test_batch_and_missing(monkeypatch):
    calls = []

    def query(self, endpoint, payload):
        body = payload["reqBody"]
        calls.append((endpoint, body))
        fields = body["indicators"].split(",")
        return {
            "tables": [
                {
                    "thscode": code,
                    "time": [DAY.isoformat()],
                    "table": {
                        field: [100 if field not in ("volume", "amt") else 1000] for field in fields
                    },
                }
                for code in body["codes"].split(",")
            ]
        }

    monkeypatch.setattr(IfindClient, "_query", query)
    spec = create(credentials=credentials)
    cells = {
        CoverageCell("spot-bar", DAY, "NYSE_ARCA.SPY"),
        CoverageCell("spot-bar", DAY, "NASDAQ.BND"),
    }
    rows = spec.fetch(cells).rows
    assert len(rows) == 2 and len(calls) == 2
    assert calls[1][1]["functionpara"]["CPS"] == "1"
    assert all(row["adj_close"] == 100 and "amount" not in row for row in rows)
    assert all(row["known_at"].date() > DAY for row in rows)
    with pytest.raises(ValueError, match="missing ETF"):
        spec.fetch(cells | {CoverageCell("spot-bar", date(2024, 1, 4), "NYSE_ARCA.SPY")})


def test_bad_responses():
    table = {"thscode": "SPY.P", "time": [DAY.isoformat()], "table": {"close": [None]}}
    with pytest.raises(ValueError, match="missing"):
        _decode({"tables": [table]}, ["SPY.P"], ("close",))
    table["table"]["close"] = [1]
    with pytest.raises(ValueError, match="duplicate"):
        _decode({"tables": [table, table]}, ["SPY.P"], ("close",))
    with pytest.raises(ValueError, match="identity"):
        _decode({"tables": [table]}, ["BIL.P"], ("close",))


def test_unrequested_empty_rows_and_year_batches(monkeypatch):
    calls = []

    def query(self, endpoint, payload):
        body = payload["reqBody"]
        calls.append(body)
        day = body["startdate"]
        fields = body["indicators"].split(",")
        return {
            "tables": [
                {
                    "thscode": "SPY.P",
                    "time": [day, day[:4] + "-12-31"],
                    "table": {field: [100, None] for field in fields},
                }
            ]
        }

    monkeypatch.setattr(IfindClient, "_query", query)
    cells = {CoverageCell("spot-bar", date(y, 1, 3), "NYSE_ARCA.SPY") for y in (2023, 2024)}
    assert len(create(credentials=credentials).fetch(cells).rows) == 2
    assert len(calls) == 4


def test_adjusted_missing_rejected(monkeypatch):
    def query(self, endpoint, payload):
        body = payload["reqBody"]
        fields = body["indicators"].split(",")
        return {
            "tables": [
                {
                    "thscode": "SPY.P",
                    "time": [DAY.isoformat()],
                    "table": {
                        field: [None if "CPS" in body["functionpara"] else 100] for field in fields
                    },
                }
            ]
        }

    monkeypatch.setattr(IfindClient, "_query", query)
    with pytest.raises(ValueError, match="missing"):
        create(credentials=credentials).fetch({CoverageCell("spot-bar", DAY, "NYSE_ARCA.SPY")})


def test_discovery_and_invalid_cells():
    from joseph_dal import discover_batch_providers
    from joseph_dal.schemas import default_registry

    from joseph_dal_ifind import spot_v2

    found = discover_batch_providers(
        [spot_v2], schemas=default_registry(), provider_ids={spot_v2.NAME}
    )
    assert spot_v2.NAME in found
    spec = create(credentials=credentials)
    for cell in (
        CoverageCell("spot-bar", DAY, "NASDAQ.SPY"),
        CoverageCell("spot-bar", date(2024, 1, 6), "NYSE_ARCA.SPY"),
    ):
        with pytest.raises(ValueError):
            spec.fetch({cell})


def test_bnd_old_code_calibration(monkeypatch):
    calls = []

    def query(self, endpoint, payload):
        body = payload["reqBody"]
        calls.append(body)
        fields = body["indicators"].split(",")
        day = body["startdate"]
        return {
            "tables": [
                {
                    "thscode": code,
                    "time": [day],
                    "table": {
                        field: [200 if code == "BND.O" and "CPS" in body["functionpara"] else 100]
                        for field in fields
                    },
                }
                for code in body["codes"].split(",")
            ]
        }

    monkeypatch.setattr(IfindClient, "_query", query)
    row = (
        create(credentials=credentials)
        .fetch({CoverageCell("spot-bar", date(2018, 7, 25), "NASDAQ.BND")})
        .rows[0]
    )
    assert row["close"] == 100 and row["adj_close"] == 200
    assert len(calls) == 3 and calls[1]["codes"] == "BND-1.P"
    assert calls[0]["codes"] == "BND-1.P,BND.O"


def test_calibration_precedes_cross_month_observations(monkeypatch):
    def query(self, endpoint, payload):
        body = payload["reqBody"]
        fields = body["indicators"].split(",")
        days = (
            [body["startdate"]]
            if body["startdate"] == "2018-07-26"
            else ["2017-01-03", "2017-02-03", "2017-03-03"]
        )
        return {
            "tables": [
                {
                    "thscode": code,
                    "time": days,
                    "table": {field: [100] * len(days) for field in fields},
                }
                for code in body["codes"].split(",")
            ]
        }

    monkeypatch.setattr(IfindClient, "_query", query)
    cells = {
        CoverageCell("spot-bar", date(2017, month, 3), symbol)
        for month in (1, 2, 3)
        for symbol in ("NASDAQ.BND", "NYSE_ARCA.SPY")
    }
    rows = create(credentials=credentials).fetch(cells).rows
    timestamps = [r["timestamp"] for r in rows]
    assert timestamps == sorted(timestamps)
