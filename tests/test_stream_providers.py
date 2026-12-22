import json
from datetime import UTC, date, datetime

import pytest
from joseph_dal import discover_batch_providers, select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.exceptions import DalHostError
from test_capabilities import sample as contract_day_sample
from test_catalog import publish as publish_catalog_fixture
from test_revision import DAY
from test_revision import sample as bar_sample

from joseph_dal_ifind import capabilities
from joseph_dal_ifind.capabilities import (
    ContractBarProvider,
    ContractDayProvider,
    IndexBarProvider,
)
from joseph_dal_ifind.contract_day import DAY_FIELDS, FieldSource, post_eod_availability
from joseph_dal_ifind.model import IndexBars, PriceBar
from joseph_dal_ifind.revision import (
    publish_contract_day,
    publish_empty_contract_day,
    publish_index_bars,
    publish_sample,
)


def select(tmp_path, capability, provider_id, root, symbol, day=DAY):
    interval = 5 if capability in {"future-bar-minute", "spot-bar-minute"} else None
    return select_preflight(
        [CoverageCell(capability, day, symbol, interval)],
        [provider_id],
        discover_batch_providers([capabilities], provider_ids={provider_id}),
        work_dir=tmp_path / "work",
        revisions=(root,),
    )


def historical_bars():
    value = bar_sample()
    return value.model_copy(
        update={
            "bars": value.bars.model_copy(
                update={
                    "availability_convention": (
                        "historical-viewpoint-bar-end-not-real-time-arrival"
                    ),
                    "observed_at": datetime(2026, 12, 13, tzinfo=UTC),
                }
            )
        }
    )


def historical_day():
    value = contract_day_sample()
    row = value.rows[0]
    row = row.model_copy(
        update={
            "open": 10.0,
            "high": 10.0,
            "low": 10.0,
            "settle": 10.0,
            "listing_date": date(2026, 1, 1),
            "maturity_date": date(2026, 12, 18),
            "multiplier": 300.0,
            "availability": post_eod_availability(DAY),
            "missing": {},
            "provenance": {
                name: FieldSource(endpoint="synthetic", source_field=name, unit="synthetic")
                for name in DAY_FIELDS
            },
        }
    )
    return value.model_copy(
        update={
            "rows": (row,),
            "availability_convention": "database-post-eod-not-real-time-arrival",
            "observed_at": datetime(2026, 12, 13, tzinfo=UTC),
        }
    )


def test_historical_bars_use_bar_end_and_normalized_symbol(tmp_path):
    pins = publish_sample(historical_bars(), tmp_path)

    provider_id, result = select(
        tmp_path, "future-bar-minute", "ifind_contract_bars", tmp_path / "bars", "IF"
    )

    assert provider_id == "ifind_contract_bars"
    cell, known_at, row = next(
        ContractBarProvider.iter_events(result.revisions[0].revision, "future-bar-minute")
    )
    assert cell.symbol == "IF"
    assert row["symbol"] == "CFFEX.IF2612"
    assert row["timestamp"].endswith("+00:00")
    assert (
        known_at
        == datetime.fromisoformat(row["timestamp"])
        == datetime.fromisoformat("2026-12-04T10:00:00+08:00")
    )
    assert pins.bars.revision_id == result.revisions[0].revision.record.revision_id
    assert row["observed_at"] == "2026-12-13T00:00:00+00:00"
    assert row["availability_convention"] == ("historical-viewpoint-bar-end-not-real-time-arrival")


def test_historical_contract_day_keeps_actual_observation_separate(tmp_path):
    publish_contract_day(historical_day(), tmp_path)

    provider_id, result = select(
        tmp_path, "future-bar", "ifind_contract_day", tmp_path / "contract-day", "IF"
    )

    assert provider_id == "ifind_contract_day"
    cell, known_at, row = next(
        ContractDayProvider.iter_events(result.revisions[0].revision, "future-bar")
    )
    assert cell.symbol == "IF"
    assert row["symbol"] == "CFFEX.IF2612"
    assert row["known_at"] == "2026-12-04T17:00:00+08:00"
    assert row["observed_at"] == "2026-12-13T00:00:00+00:00"
    assert known_at == datetime.fromisoformat(row["known_at"])


@pytest.mark.parametrize("clock", ["17:00:00", "18:00:00"])
def test_historical_day_accepts_declared_clocks_and_visibility(tmp_path, clock):
    from joseph_dal_ifind.contract_day import ContractDaySample

    raw = historical_day().model_dump(mode="json")
    raw["rows"][0]["availability"] = dict.fromkeys(DAY_FIELDS, f"2026-12-04T{clock}+08:00")
    sample = ContractDaySample.model_validate_json(json.dumps(raw))
    publish_contract_day(sample, tmp_path)
    _, result = select(
        tmp_path, "future-bar", "ifind_contract_day", tmp_path / "contract-day", "IF"
    )
    _, known_at, row = next(
        ContractDayProvider.iter_events(result.revisions[0].revision, "future-bar")
    )
    assert row["availability"]["close"] == f"2026-12-04T{clock}+08:00"
    for cutoff, visible in [
        ("15:00:00", False),
        ("17:00:00", clock == "17:00:00"),
        ("21:00:00", True),
    ]:
        assert (known_at <= datetime.fromisoformat(f"2026-12-04T{cutoff}+08:00")) is visible


def test_historical_day_rejects_early_clock_with_bound_and_value():
    from joseph_dal_ifind.contract_day import ContractDaySample

    raw = historical_day().model_dump(mode="json")
    raw["rows"][0]["availability"]["close"] = "2026-12-04T16:59:00+08:00"
    with pytest.raises(ValueError) as exc:
        ContractDaySample.model_validate_json(json.dumps(raw))
    assert "17:00:00" in str(exc.value)
    assert "16:59:00" in str(exc.value)


def test_provider_rejects_early_clock_without_sample_validator(tmp_path, monkeypatch):
    from joseph_dal.verify import admit_receipt_file
    from test_contract_day import _rewrite_revision

    from joseph_dal_ifind.contract_day import ContractDaySample

    sample = historical_day()
    pins = publish_contract_day(sample, tmp_path)
    raw = sample.model_dump(mode="json")
    raw["rows"][0]["availability"]["close"] = "2026-12-04T16:59:00+08:00"
    pins = _rewrite_revision(tmp_path, pins, raw)
    revision = admit_receipt_file(tmp_path / "contract-day", "receipt.json", pins.contract_day)
    validate = ContractDaySample.model_validate_json

    def bypass_sample_convention(payload, **kwargs):
        data = json.loads(payload)
        convention = data.pop("availability_convention")
        return validate(json.dumps(data), **kwargs).model_copy(
            update={"availability_convention": convention}
        )

    monkeypatch.setattr(ContractDaySample, "model_validate_json", bypass_sample_convention)
    with pytest.raises(ValueError) as exc:
        list(ContractDayProvider.iter_events(revision, "future-bar"))
    assert "17:00:00" in str(exc.value)
    assert "16:59:00" in str(exc.value)


@pytest.mark.parametrize("margin", ["legacy", "present", "missing"])
def test_contract_day_optional_margin_revision_replays(tmp_path, margin):
    value = historical_day().model_dump(mode="json")
    row = value["rows"][0]
    row.pop("margin_rate", None)
    if margin != "legacy":
        row["margin_rate"] = 0.12 if margin == "present" else None
        row["availability"]["margin_rate"] = (
            "2026-12-04T17:00:00+08:00" if margin == "present" else None
        )
        if margin == "present":
            row["provenance"]["margin_rate"] = {
                "endpoint": "synthetic",
                "source_field": "margin_rate",
                "unit": "ratio",
            }
        else:
            row["missing"]["margin_rate"] = "unsupported"
    from joseph_dal_ifind.contract_day import ContractDaySample
    from joseph_dal_ifind.revision import replay_contract_day

    sample = ContractDaySample.model_validate_json(json.dumps(value))
    pins = publish_contract_day(sample, tmp_path)
    assert replay_contract_day(tmp_path, expected_pins_sha256=pins.sha256()) == sample
    _, result = select(
        tmp_path, "future-bar", "ifind_contract_day", tmp_path / "contract-day", "IF"
    )
    revision = result.revisions[0].revision
    cell = next(iter(ContractDayProvider.coverage(revision).cells))
    _, _, event = next(ContractDayProvider.iter_events_scoped(revision, "future-bar", cells={cell}))
    if margin == "legacy":
        assert "margin_rate" not in event and "margin_rate" not in event["availability"]
    else:
        assert event["margin_rate"] == row["margin_rate"]
        assert event["availability"]["margin_rate"] == row["availability"]["margin_rate"]


@pytest.mark.parametrize(
    "problem",
    [
        "availability",
        "provenance",
        "null_clock",
        "wrong_clock",
        "extra_availability",
        "extra_provenance",
        "extra_missing",
        "null_missing",
    ],
)
def test_contract_day_rejects_inconsistent_optional_margin(problem):
    from joseph_dal_ifind.contract_day import ContractDaySample

    value = historical_day().model_dump(mode="json")
    row = value["rows"][0]
    row["margin_rate"] = 0.12
    row["availability"]["margin_rate"] = "2026-12-04T17:00:00+08:00"
    row["provenance"]["margin_rate"] = {
        "endpoint": "synthetic",
        "source_field": "margin_rate",
        "unit": "ratio",
    }
    if problem == "availability":
        del row["availability"]["margin_rate"]
    elif problem == "provenance":
        del row["provenance"]["margin_rate"]
    elif problem in {"null_clock", "null_missing"}:
        row["margin_rate"] = None
        del row["provenance"]["margin_rate"]
        if problem == "null_clock":
            row["missing"]["margin_rate"] = "unsupported"
        else:
            row["availability"]["margin_rate"] = None
    elif problem == "wrong_clock":
        row["availability"]["margin_rate"] = "2026-12-04T16:59:00+08:00"
    else:
        target = problem.removeprefix("extra_")
        row[target]["unknown"] = {
            "availability": None,
            "provenance": row["provenance"]["margin_rate"],
            "missing": "missing",
        }[target]
    with pytest.raises(ValueError):
        ContractDaySample.model_validate_json(json.dumps(value))


def test_complete_empty_contract_day_has_coverage_and_no_events(tmp_path):
    (tmp_path / "source").mkdir()
    source, _ = publish_catalog_fixture(
        tmp_path / "source",
        rows=[],
        completeness=[
            {
                "day": date(2026, 12, 11).isoformat(),
                "product": "CFFEX.IM",
                "known_at": datetime(2026, 12, 11, 10, tzinfo=UTC).isoformat(),
            }
        ],
    )
    publish_empty_contract_day(source, tmp_path / "empty-day")

    provider_id, result = select(
        tmp_path,
        "future-bar",
        "ifind_contract_day",
        tmp_path / "empty-day",
        "IM",
        date(2026, 12, 11),
    )

    assert provider_id == "ifind_contract_day"
    assert list(ContractDayProvider.iter_events(result.revisions[0].revision, "future-bar")) == []


def test_unknown_contract_day_clock_is_not_served(tmp_path):
    publish_contract_day(contract_day_sample(clock=None), tmp_path)
    _, result = select(
        tmp_path, "future-bar", "ifind_contract_day", tmp_path / "contract-day", "IF"
    )

    with pytest.raises(ValueError, match="visibility is unavailable"):
        next(ContractDayProvider.iter_events(result.revisions[0].revision, "future-bar"))


def historical_index_bars():
    return IndexBars(
        trade_date=DAY,
        index="000300.SH",
        product="IF",
        start=datetime.fromisoformat("2026-12-04T10:00:00+08:00"),
        end=datetime.fromisoformat("2026-12-04T10:20:00+08:00"),
        rows=(
            PriceBar(
                timestamp=datetime.fromisoformat("2026-12-04T10:00:00+08:00"),
                open=201,
                high=205,
                low=198,
                close=204,
                volume=400,
            ),
        ),
        availability_convention="historical-viewpoint-bar-end-not-real-time-arrival",
        observed_at=datetime(2026, 12, 13, tzinfo=UTC),
    )


def test_historical_index_bars_use_product_coverage_and_index_symbol(tmp_path):
    publish_index_bars(historical_index_bars(), tmp_path / "index")

    provider_id, result = select(
        tmp_path, "spot-bar-minute", "ifind_index_bars", tmp_path / "index", "IF"
    )

    assert provider_id == "ifind_index_bars"
    cell, known_at, row = next(
        IndexBarProvider.iter_events(result.revisions[0].revision, "spot-bar-minute")
    )
    assert cell.symbol == "IF"
    assert row["subject"] == "IF"
    assert row["symbol"] == "000300.SH"
    assert known_at == datetime.fromisoformat(row["known_at"])
    assert row["observed_at"] == "2026-12-13T00:00:00+00:00"


def test_index_identity_must_match_product():
    value = historical_index_bars().model_copy(update={"index": "000905.SH", "product": "IF"})
    with pytest.raises(ValueError, match="index identity"):
        IndexBars.model_validate(value.model_dump())


def test_nonhistorical_index_revision_fails_during_preflight(tmp_path):
    value = historical_index_bars().model_copy(
        update={"availability_convention": None, "observed_at": None}
    )
    publish_index_bars(value, tmp_path / "index")

    with pytest.raises(DalHostError, match="failed coverage check"):
        select(tmp_path, "spot-bar-minute", "ifind_index_bars", tmp_path / "index", "IF")


def test_bar_coverage_gap_fails_closed(tmp_path):
    publish_sample(historical_bars(), tmp_path)

    with pytest.raises(ValueError, match="uncovered cells"):
        select(
            tmp_path,
            "future-bar-minute",
            "ifind_contract_bars",
            tmp_path / "bars",
            "CFFEX.IC",
        )
