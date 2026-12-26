from datetime import UTC, date, datetime

import pytest
from joseph_dal import CoverageCell
from joseph_dal.capability_ids import (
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

from joseph_dal_ifind.row_fetch import register_fetch

DAY = date(2025, 1, 2)
CELL = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")


def test_unlabelled_estimate_is_refused_by_dal_admission():
    row = {"amount": 300000, "amount_basis": None}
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
