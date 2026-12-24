from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from joseph_dal import CoverageCell
from joseph_dal.capability_ids import (
    CONTRACT_OBSERVATION,
    EXECUTION_COSTS,
    FUTURE_BAR,
    FUTURE_CONTRACT_CATALOG,
    FUTURE_MEMBER_POSITIONS,
    INDEX_CONSTITUENTS,
    SPOT_BAR_MINUTE,
    TRADING_CALENDAR,
)
from joseph_dal.row_provider import RowProviderError, check_missing
from joseph_dal.schemas import default_registry

from joseph_dal_ifind.client import IfindError
from joseph_dal_ifind.row_fetch import fetch_contract_day, register_fetch

DAY = date(2025, 1, 2)
CELL = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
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
            margin_rate_long=None,
            margin_rate_short=None,
            hedge_margin_rate_long=None,
            hedge_margin_rate_short=None,
            availability={"close": datetime(2025, 1, 2, 9, tzinfo=UTC)},
            provenance={},
        )
        return (
            SimpleNamespace(
                contract=CODE,
                rows=(row,),
                observed_at=None,
                availability_convention=None,
            ),
        )


MARGINS = ("margin_rate_long", "margin_rate_short")
HEDGE = ("hedge_margin_rate_long", "hedge_margin_rate_short")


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
    assert row["missing"] == ["margin_rate_long", "margin_rate_short", *HEDGE, "margin_rate"]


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
    assert set(row["missing"]) == {"amount", "margin_rate", "multiplier", *MARGINS, *HEDGE}


def test_unlabelled_estimate_is_refused_by_dal_admission():
    row = fetch(Client(None))
    row["amount_basis"] = None
    spec = register_fetch(FUTURE_BAR, lambda cells: ()).provider.row_spec
    schema = default_registry().for_capability(FUTURE_BAR)
    with pytest.raises(RowProviderError, match="amount_basis"):
        check_missing(spec, CELL, row, conditional_fields=schema.conditional_fields)


def test_register_fetch_uses_canonical_schema_and_supported_intervals():
    unsupported = "not-a-capability"
    with pytest.raises(ValueError, match="unknown capability"):
        register_fetch(unsupported, lambda cells: ())

    class MinuteSpec:
        pass

    registration = register_fetch(
        SPOT_BAR_MINUTE,
        lambda cells: (),
        supported_intervals=(5,),
    )
    assert registration.provider.row_spec.capability_id == SPOT_BAR_MINUTE
    assert registration.provider.row_spec.supported_intervals == (5,)
    with pytest.raises(ValueError, match="supported intervals"):
        register_fetch(SPOT_BAR_MINUTE, lambda cells: ())
    with pytest.raises(ValueError, match="non-minute capability"):
        register_fetch(FUTURE_BAR, lambda cells: (), supported_intervals=(5,))
    with pytest.raises(ValueError, match="explicit positive interval"):
        registration.provider.row_spec.cell_key(
            {
                "day": DAY,
                "symbol": "000300.SH",
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "volume": 1,
                "bar_timestamp": datetime(2025, 1, 2, 10, tzinfo=UTC),
                "instrument": "000300.SH",
            }
        )
    cell = registration.provider.row_spec.cell_key(
        {
            "day": DAY,
            "interval": 5,
            "instrument": "000300.SH",
            "bar_timestamp": datetime(2025, 1, 2, 10, tzinfo=UTC),
        }
    )
    assert cell == CoverageCell(SPOT_BAR_MINUTE, DAY, "000300.SH", 5)


def test_register_fetch_cell_keys_distinguish_day_only_and_snapshot_identities():
    calendar = register_fetch(TRADING_CALENDAR, lambda cells: ()).provider.row_spec
    assert calendar.cell_key({"day": DAY}) == CoverageCell(TRADING_CALENDAR, DAY, None)
    cost = register_fetch(EXECUTION_COSTS, lambda cells: ()).provider.row_spec
    assert cost.cell_key({"day": DAY}) == CoverageCell(EXECUTION_COSTS, DAY, None)
    assert cost.cell_key({"day": DAY, "symbol": None}) == CoverageCell(EXECUTION_COSTS, DAY, None)
    observation = register_fetch(CONTRACT_OBSERVATION, lambda cells: ()).provider.row_spec
    assert observation.cell_key({"day": DAY, "symbol": "IF2501.CFE"}) == CoverageCell(
        CONTRACT_OBSERVATION, DAY, "IF2501.CFE"
    )
    constituents = register_fetch(INDEX_CONSTITUENTS, lambda cells: ()).provider.row_spec
    assert constituents.cell_key({"day": DAY, "symbol": "index-identity"}) == CoverageCell(
        INDEX_CONSTITUENTS, DAY, "index-identity"
    )
    members = register_fetch(FUTURE_MEMBER_POSITIONS, lambda cells: ()).provider.row_spec
    assert members.cell_key({"day": DAY, "symbol": "CFFEX.IH2501"}) == CoverageCell(
        FUTURE_MEMBER_POSITIONS, DAY, "CFFEX.IH2501"
    )
    catalog = register_fetch(FUTURE_CONTRACT_CATALOG, lambda cells: ()).provider.row_spec
    assert catalog.cell_key({"day": DAY, "product": "CFFEX.IF"}) == CoverageCell(
        FUTURE_CONTRACT_CATALOG, DAY, "CFFEX.IF"
    )


def test_synthetic_ranked_window_counts_near_far_flips():
    window = [((100, 120), (90, 90)), ((100, 80), (90, 110)), ((100, 80), (90, 70))]

    def estimate(leg):
        return leg[0] * 300 * (110 + 90 + 100) / 3

    flips = sum((estimate(near) > estimate(far)) != (near[1] > far[1]) for near, far in window)
    assert flips == 1
