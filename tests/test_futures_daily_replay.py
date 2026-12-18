from datetime import UTC, date, datetime

import pytest
from joseph_dal.exceptions import RevisionVerificationError

from joseph_dal_ifind.futures_daily_replay import publish_replay, read_replay


@pytest.fixture
def sample():
    return {
        "contract": "RB2505.SHF",
        "rows": [
            {
                "date": "2025-04-11",
                "open": 3069,
                "high": 3069,
                "low": 3023,
                "close": 3050,
                "volume": 278852,
                "amount": 848839.555,
            }
        ],
        "expected_days": [date(2025, 4, 11)],
        "fetched_at": datetime(2026, 12, 18, tzinfo=UTC),
        "unit_profile": {
            "open": "CNY/tonne",
            "high": "CNY/tonne",
            "low": "CNY/tonne",
            "close": "CNY/tonne",
            "volume": "lot",
            "amount": "CNY_10000",
        },
        "provenance": {"request_sha256": "a" * 64, "source_sha256": "b" * 64},
    }


def test_replay_retains_values_and_assumed_clock(tmp_path, sample):
    pin = publish_replay(tmp_path / "revision", **sample)
    events = list(read_replay(tmp_path / "revision", expected_record=pin))
    assert len(events) == 1
    cell, stamp, bar = events[0]
    assert cell.symbol == "SHFE.RB2505"
    assert stamp == bar.end == datetime(2025, 4, 11, 7, tzinfo=UTC)
    assert (bar.open, bar.high, bar.low, bar.close, bar.volume) == (3069, 3069, 3023, 3050, 278852)
    assert bar.extra["amount"] == 848839.555
    assert bar.extra["pit_mode"] == "not_applicable"
    assert bar.extra["known_at"] == stamp.isoformat()


def test_deterministic_and_wrong_pin(tmp_path, sample):
    one = publish_replay(tmp_path / "one", **sample)
    two = publish_replay(tmp_path / "two", **sample)
    assert one == two
    sample["rows"][0]["close"] = 3049
    other = publish_replay(tmp_path / "other", **sample)
    with pytest.raises(RevisionVerificationError):
        list(read_replay(tmp_path / "one", expected_record=other))


@pytest.mark.parametrize("defect", ["contract", "missing_date", "date", "field"])
def test_invalid_inputs_rejected(tmp_path, sample, defect):
    if defect == "contract":
        sample["contract"] = "RB2505.CFE"
    elif defect == "missing_date":
        sample["rows"] = []
    elif defect == "date":
        sample["rows"][0]["date"] = "2025-04-14"
    else:
        del sample["rows"][0]["amount"]
    with pytest.raises(ValueError):
        publish_replay(tmp_path / "revision", **sample)
