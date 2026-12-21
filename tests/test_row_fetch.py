from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from joseph_dal.coverage import CoverageCell

from joseph_dal_ifind.client import IfindError
from joseph_dal_ifind.row_fetch import fetch_contract_day

DAY = date(2025, 1, 2)
CELL = CoverageCell("contract-day", DAY, "IF")
CODE = "IF2501.CFE"


class Client:
    def __init__(self, amount):
        self.amount = amount
        self.requests = []

    def _query(self, endpoint, payload):
        self.requests.append((endpoint, payload))
        return {
            "tables": [
                {"thscode": CODE, "time": [DAY.isoformat()], "table": {"amount": [self.amount]}}
            ]
        }

    def fetch_contract_days(self, day, contracts, *, historical_database):
        assert self.requests and day == DAY and contracts == (CODE,)
        row = SimpleNamespace(
            day=DAY,
            symbol=CODE,
            product="IF",
            open=100,
            high=110,
            low=90,
            close=100,
            volume=10,
            open_interest=30,
            settle=100,
            listing_date=date(2024, 1, 1),
            maturity_date=date(2025, 1, 17),
            multiplier=300,
            margin_rate=None,
            availability={"close": datetime(2025, 1, 2, 9, tzinfo=UTC)},
        )
        return (SimpleNamespace(contract=CODE, rows=(row,)),)


def fetch(client):
    return next(fetch_contract_day({CELL}, client=client, contracts_by_cell={CELL: (CODE,)}))


def test_probe_then_estimate_and_missing():
    client = Client(None)
    row = fetch(client)
    assert client.requests[0][1]["indicators"] == "amount"
    assert row["amount"] == 300000
    assert row["amount_basis"] == "estimated"
    assert row["amount_derived_from"] == ["volume", "multiplier", "high", "low", "close"]
    assert (row["amount_estimator"], row["amount_estimator_version"], row["amount_exact"]) == (
        "typical_price_notional",
        "1",
        False,
    )
    assert row["missing"] == ["margin_rate"]


def test_reported_and_invalid_turnover():
    row = fetch(Client(1234))
    assert row["amount"] == 1234 and row["amount_basis"] == "vendor_reported"
    assert row["amount_exact"] is None and row["amount_derived_from"] is None
    with pytest.raises(IfindError, match="turnover"):
        fetch(Client(float("nan")))


def test_missing_amount_is_diagnosed_when_multiplier_unavailable():
    class MissingMultiplier(Client):
        def fetch_contract_days(self, *args, **kwargs):
            samples = super().fetch_contract_days(*args, **kwargs)
            samples[0].rows[0].multiplier = None
            return samples

    row = fetch(MissingMultiplier(None))
    assert row["amount"] is None and row["amount_basis"] is None
    assert set(row["missing"]) == {"amount", "margin_rate", "multiplier"}
