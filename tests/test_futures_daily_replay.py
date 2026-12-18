import subprocess
import sys
import types
from datetime import UTC, date, datetime

import pytest
from joseph_dal import discover_batch_providers, select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.exceptions import RevisionVerificationError

from joseph_dal_ifind.futures_daily_replay import (
    IfindFuturesReplayProvider,
    publish_replay,
    read_replay,
)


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
    assert cell.symbol == "SHFE.rb2505"
    from joseph_api.symbol_utils import parse_internal_symbol

    exchange, code = parse_internal_symbol(bar.symbol)
    assert exchange.value == "SHFE"
    assert f"{code.upper()}.SHF" == sample["contract"]
    assert stamp == bar.end == datetime(2025, 4, 11, 7, tzinfo=UTC)
    assert (bar.open, bar.high, bar.low, bar.close, bar.volume) == (3069, 3069, 3023, 3050, 278852)
    assert bar.extra["amount"] == 848839.555
    assert bar.extra["pit_mode"] == "not_applicable"
    assert bar.extra["known_at"] == stamp.isoformat()


@pytest.mark.parametrize("pin", [None, {}, "invalid"])
def test_reader_rejects_invalid_pin_at_entry(tmp_path, sample, pin):
    publish_replay(tmp_path / "revision", **sample)
    with pytest.raises((TypeError, ValueError)):
        read_replay(tmp_path / "revision", expected_record=pin)


def test_bad_late_contract_never_yields(sample):
    import json

    import pyarrow as pa
    import pyarrow.parquet as pq

    from joseph_dal_ifind.futures_daily_replay import _events

    class Revision:
        record = type(
            "Record",
            (),
            {
                "capability_id": "futures_bars",
                "source": "ifind",
                "schema_version": "ifind-shfe-daily-replay-1",
            },
        )()

        def read_bytes(self, name):
            return json.dumps(self.metadata).encode()

        def open_verified(self, name):
            from contextlib import nullcontext

            return nullcontext(pa.BufferReader(self.parquet))

    import hashlib

    from joseph_api import RevisionWindow

    from joseph_dal_ifind.futures_daily_replay import _json

    row = sample["rows"][0]
    second = {**row, "date": "2025-04-14"}
    rows = [row, second]
    rev = Revision()
    rev.record.window = RevisionWindow(start=date(2025, 4, 11), end=date(2025, 4, 14))
    rev.metadata = {
        "contract": sample["contract"],
        "calendar": [r["date"] for r in rows],
        "fetched_at": sample["fetched_at"].isoformat(),
        "unit_profile": sample["unit_profile"],
        "provenance": sample["provenance"],
        "pit": {"mode": "not_applicable"},
        "source_rows": rows,
        "row_sha256": [hashlib.sha256(_json(r)).hexdigest() for r in rows],
    }
    records = [
        {
            "trade_date": date.fromisoformat(r["date"]),
            "exchange": "SHFE",
            "exchange_code": code,
            **{k: v for k, v in r.items() if k != "date"},
        }
        for r, code in zip(rows, ["RB2505", "AL2505"], strict=True)
    ]
    sink = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(records), sink)
    rev.parquet = sink.getvalue()
    events = _events(rev)
    with pytest.raises(ValueError):
        next(events)


def test_publisher_process_exits(tmp_path, sample):
    import json

    serializable = {
        **sample,
        "expected_days": [d.isoformat() for d in sample["expected_days"]],
        "fetched_at": sample["fetched_at"].isoformat(),
    }
    source = tmp_path / "sample.json"
    source.write_text(json.dumps(serializable))
    script = (
        "import json, pathlib, sys; from datetime import date, datetime; "
        "from joseph_dal_ifind.futures_daily_replay import publish_replay; "
        "s=json.loads(pathlib.Path(sys.argv[1]).read_text()); "
        "s['expected_days']=[date.fromisoformat(d) for d in s['expected_days']]; "
        "s['fetched_at']=datetime.fromisoformat(s['fetched_at']); "
        "publish_replay(sys.argv[2], **s); print('published', flush=True)"
    )
    for i in range(8):
        subprocess.run(
            [sys.executable, "-c", script, str(source), str(tmp_path / str(i))],
            check=True,
            timeout=3,
        )


def test_reader_process_exits(tmp_path, sample):
    root = tmp_path / "revision"
    pin = publish_replay(root, **sample)
    pin_path = tmp_path / "pin.json"
    pin_path.write_text(pin.model_dump_json())
    script = (
        "import pathlib, sys; "
        "from joseph_api import RevisionRecord; "
        "from joseph_dal_ifind.futures_daily_replay import read_replay; "
        "pin = RevisionRecord.model_validate_json(pathlib.Path(sys.argv[2]).read_text()); "
        "assert len(list(read_replay(sys.argv[1], expected_record=pin))) == 1"
    )
    for _ in range(8):
        subprocess.run(
            [sys.executable, "-c", script, str(root), str(pin_path)], check=True, timeout=3
        )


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


def _batch_select(tmp_path, root, expected_record):
    plugin = types.ModuleType("ifind_replay_batch_plugin")
    plugin.DAL_PROVIDERS = {"ifind_futures_replay": IfindFuturesReplayProvider}
    return select_preflight(
        [CoverageCell("futures_bars", date(2025, 4, 11), "SHFE.rb2505")],
        ["ifind_futures_replay"],
        discover_batch_providers([plugin]),
        work_dir=tmp_path,
        revisions=(root,),
        expected_record=expected_record,
    )


def test_batch_admission_rejects_missing_expected_record(tmp_path, sample):
    publish_replay(tmp_path / "revision", **sample)
    with pytest.raises(ValueError, match="expected record"):
        _batch_select(tmp_path / "work", tmp_path / "revision", None)


def test_batch_admission_rejects_wrong_expected_record(tmp_path, sample):
    publish_replay(tmp_path / "revision", **sample)
    sample["rows"][0]["close"] = 3049
    other = publish_replay(tmp_path / "other", **sample)
    with pytest.raises(RevisionVerificationError):
        _batch_select(tmp_path / "work", tmp_path / "revision", other)


def test_batch_admission_accepts_matching_expected_record(tmp_path, sample):
    pin = publish_replay(tmp_path / "revision", **sample)
    provider_id, result = _batch_select(tmp_path / "work", tmp_path / "revision", pin)
    assert provider_id == "ifind_futures_replay"
    assert not result.gaps and len(result.revisions) == 1
