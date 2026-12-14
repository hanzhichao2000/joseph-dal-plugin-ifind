import json
from datetime import UTC, date, datetime, timedelta

import pytest
from joseph_dal import select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.exceptions import RevisionVerificationError
from joseph_dal.execution_costs import ExecutionCostInputs
from joseph_dal.republication import revision_identity
from joseph_dal.verify import admit_receipt_file
from test_capabilities import batch_registrations

from joseph_dal_ifind.costs import (
    ExecutionCostSample,
    publish_daily_execution_costs,
    publish_execution_costs,
)

DAY = date(2026, 12, 11)
CLOCK = datetime(2026, 12, 11, 10, tzinfo=UTC)
CELL = CoverageCell("execution-costs", DAY, None)


def row(**changes):
    value = {
        "symbol": "IF2612.CFE",
        "trading_date": DAY.isoformat(),
        "known_at": CLOCK.isoformat(),
        "rate": 0.000023,
        "fixed_per_lot": 0.0,
        "multiplier": 300.0,
        "close_rate": 0.000023,
        "close_today_rate": 0.00023,
        "close_fixed_per_lot": 0.0,
        "close_today_fixed_per_lot": 0.0,
    }
    value.update(changes)
    return value


def publish(tmp_path, rows=None, *, null_fixed=False):
    tmp_path.mkdir(exist_ok=True)
    rows = [row()] if rows is None else rows
    provenance = [
        {
            "symbol": value["symbol"],
            "trading_date": value["trading_date"],
            "observed_at": value["known_at"],
            "availability_convention": "observed-clock",
            "raw_rate": value["rate"] * 1000 if value["rate"] is not None else None,
            "raw_close_today_rate": (
                value["close_today_rate"] * 1000 if value["close_today_rate"] is not None else None
            ),
            "raw_multiplier": value["multiplier"],
            "raw_fixed_per_lot": None if null_fixed else value["fixed_per_lot"],
            "raw_close_today_fixed_per_lot": (
                None if null_fixed else value["close_today_fixed_per_lot"]
            ),
            "rate_mapping": "native/1000",
            "fixed_fee_mapping": (
                "null-to-zero" if null_fixed or value["fixed_per_lot"] is None else "native"
            ),
            "close_today_fixed_fee_mapping": (
                "null-to-zero"
                if null_fixed or value["close_today_fixed_per_lot"] is None
                else "native"
            ),
        }
        for value in rows
    ]
    sample = ExecutionCostSample.model_validate_json(
        json.dumps({"rows": rows, "provenance": provenance}), strict=True
    )
    record = publish_execution_costs(sample, tmp_path / "costs")
    return tmp_path / "costs", record


def select(tmp_path, root):
    return select_preflight(
        [CELL],
        ["ifind_execution_costs"],
        batch_registrations(),
        work_dir=tmp_path / "work",
        revisions=(root,),
    )


def test_real_cost_consumer_reads_all_components_and_explicit_zero(tmp_path):
    root, record = publish(tmp_path)

    provider_id, result = select(tmp_path, root)

    assert provider_id == "ifind_execution_costs"
    assert result.revisions[0].revision.record.revision_id == record.revision_id
    provenance = json.loads(result.revisions[0].revision.read_bytes("acquisition-provenance.json"))
    assert len(provenance) == 1
    assert provenance[0]["fixed_fee_mapping"] == "native"
    assert provenance[0]["close_today_fixed_fee_mapping"] == "native"
    cost = ExecutionCostInputs(result.revisions[0].revision).fee("IF2612.CFE", DAY, CLOCK)
    assert (
        cost.rate,
        cost.fixed_per_lot,
        cost.multiplier,
        cost.close_rate,
        cost.close_today_rate,
        cost.close_fixed_per_lot,
        cost.close_today_fixed_per_lot,
    ) == (0.000023, 0.0, 300.0, 0.000023, 0.00023, 0.0, 0.0)
    with pytest.raises(ValueError, match="missing or unavailable"):
        ExecutionCostInputs(result.revisions[0].revision).fee(
            "IF2612.CFE", DAY, CLOCK - timedelta(microseconds=1)
        )


def test_null_fixed_fee_revision_preserves_raw_provenance(tmp_path):
    root, _ = publish(tmp_path, null_fixed=True)

    _, result = select(tmp_path, root)

    provenance = json.loads(result.revisions[0].revision.read_bytes("acquisition-provenance.json"))
    assert provenance[0]["raw_fixed_per_lot"] is None
    assert provenance[0]["raw_close_today_fixed_per_lot"] is None
    assert provenance[0]["fixed_fee_mapping"] == "null-to-zero"
    assert provenance[0]["close_today_fixed_fee_mapping"] == "null-to-zero"
    cost = ExecutionCostInputs(result.revisions[0].revision).fee("IF2612.CFE", DAY, CLOCK)
    assert cost.fixed_per_lot == cost.close_fixed_per_lot == 0.0
    assert cost.close_today_fixed_per_lot == 0.0


def test_close_fixed_fee_must_match_open_fixed_provenance(tmp_path):
    with pytest.raises(ValueError, match="close fixed fee"):
        publish(tmp_path, [row(close_fixed_per_lot=5.0)])


@pytest.mark.parametrize(
    "field",
    [
        "known_at",
        "rate",
        "fixed_per_lot",
        "multiplier",
        "close_rate",
        "close_today_rate",
        "close_fixed_per_lot",
        "close_today_fixed_per_lot",
    ],
)
def test_missing_required_cost_value_or_clock_fails_closed(tmp_path, field):
    with pytest.raises(ValueError):
        publish(tmp_path, [row(**{field: None})])


def test_coverage_gap_does_not_fallback(tmp_path):
    root, _ = publish(tmp_path)

    with pytest.raises(ValueError, match="uncovered cells"):
        select_preflight(
            [CoverageCell("execution-costs", DAY + timedelta(days=1), None)],
            ["ifind_execution_costs"],
            batch_registrations(),
            work_dir=tmp_path / "work",
            revisions=(root,),
        )


def test_replaced_payload_is_rejected(tmp_path):
    root, record = publish(tmp_path)
    path = root / "days" / f"{DAY.isoformat()}.json"
    path.write_text(json.dumps([row(rate=0.000024)]))

    with pytest.raises(RevisionVerificationError, match="size|digest"):
        admit_receipt_file(root, "receipt.json", record)


PREOPEN = datetime(2026, 12, 11, 1, tzinfo=UTC)


def source(tmp_path, **changes):
    return publish(
        tmp_path, [row(**({"known_at": PREOPEN.isoformat()} | changes))], null_fixed=True
    )


def test_published_fee_resolves_consumer_symbol(tmp_path):
    raw, pin = source(tmp_path)
    root = tmp_path / "daily"
    record = publish_daily_execution_costs(
        {raw: pin}, root, trading_day=DAY, expected_products={"IF"}
    )
    _, result = select(tmp_path, root)
    revision = result.revisions[0].revision
    assert revision.record == record
    costs = ExecutionCostInputs(revision)
    fee = costs.fee("CFFEX.IF2612", DAY, PREOPEN)
    assert fee.rate == fee.close_rate == 0.000023
    assert fee.close_today_rate == 0.00023
    assert fee.fixed_per_lot == fee.close_fixed_per_lot == fee.close_today_fixed_per_lot == 0
    assert fee.multiplier == 300.0
    with pytest.raises(ValueError, match="missing or unavailable"):
        costs.fee("CFFEX.IF2612", DAY, PREOPEN - timedelta(microseconds=1))
    assert json.loads(revision.read_bytes("acquisition-provenance.json")) == json.loads(
        (raw / "acquisition-provenance.json").read_bytes()
    )
    original = ExecutionCostInputs(admit_receipt_file(raw, "receipt.json", pin))
    assert original.fee("IF2612.CFE", DAY, PREOPEN).rate == fee.rate


def test_same_day_if_ic_fees_survive_admission(tmp_path):
    first, pin1 = source(tmp_path / "first")
    second, pin2 = source(
        tmp_path / "second", symbol="IC2612.CFE", multiplier=200.0, rate=0.00003, close_rate=0.00003
    )
    sources = {first: pin1, second: pin2}
    root = tmp_path / "daily"
    record = publish_daily_execution_costs(
        sources, root, trading_day=DAY, expected_products={"IC", "IF"}
    )
    assert (
        publish_daily_execution_costs(
            dict(reversed(sources.items())), root, trading_day=DAY, expected_products={"IF", "IC"}
        )
        == record
    )
    _, result = select(tmp_path, root)
    assert len(result.revisions) == 1
    revision = result.revisions[0].revision
    costs = ExecutionCostInputs(revision)
    assert costs.fee("CFFEX.IF2612", DAY, PREOPEN).multiplier == 300
    ic = costs.fee("CFFEX.IC2612", DAY, PREOPEN)
    assert ic.multiplier == 200 and ic.rate == 0.00003
    assert revision.read_bytes(f"days/{DAY}.json") == revision.read_bytes("execution-costs.json")
    lineage = json.loads(revision.read_bytes("projection-lineage.json"))
    assert lineage == [
        {"original": revision_identity(pin2), "symbol_map": {"IC2612.CFE": "CFFEX.IC2612"}},
        {"original": revision_identity(pin1), "symbol_map": {"IF2612.CFE": "CFFEX.IF2612"}},
    ]


@pytest.mark.parametrize("products", [set(), {"IC"}, {"IF", "IC"}])
def test_daily_costs_require_exact_product_set(tmp_path, products):
    root = tmp_path / "daily"
    with pytest.raises(ValueError, match="products"):
        publish_daily_execution_costs(
            dict([source(tmp_path)]), root, trading_day=DAY, expected_products=products
        )
    assert not root.exists()


def test_daily_costs_reject_collisions_replaced_pins_and_wrong_day(tmp_path):
    first, pin1 = source(tmp_path / "first")
    second, pin2 = source(tmp_path / "second", multiplier=500.0)
    root = tmp_path / "daily"
    with pytest.raises(ValueError, match="duplicate"):
        publish_daily_execution_costs(
            {first: pin1, second: pin2}, root, trading_day=DAY, expected_products={"IF"}
        )
    with pytest.raises(RevisionVerificationError):
        publish_daily_execution_costs(
            {first: pin2}, root, trading_day=DAY, expected_products={"IF"}
        )
    with pytest.raises(ValueError, match="day"):
        publish_daily_execution_costs(
            {first: pin1}, root, trading_day=DAY + timedelta(days=1), expected_products={"IF"}
        )
    assert not root.exists()


def test_daily_costs_do_not_backdate_late_observations(tmp_path):
    root, record = publish(tmp_path)
    with pytest.raises(ValueError, match="pre-open"):
        publish_daily_execution_costs(
            {root: record}, tmp_path / "daily", trading_day=DAY, expected_products={"IF"}
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"rate": 0.0, "close_rate": 0.0},
        {"close_today_rate": 0.0},
        {"rate": None, "close_rate": None},
        {"close_today_rate": None},
        {"fixed_per_lot": -0.01},
        {"multiplier": 0.0},
        {"rate": float("inf")},
        {"close_rate": float("nan")},
    ],
)
def test_invalid_fee_pair_or_economics_rejected(tmp_path, changes):
    with pytest.raises(ValueError):
        publish(tmp_path, [row(**changes)], null_fixed=True)
