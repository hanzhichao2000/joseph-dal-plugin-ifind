import copy
import hashlib
import json
import os
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from subprocess import run

import pytest
from joseph_api import RevisionFile, RevisionRecord
from joseph_dal import RevisionVerificationError
from joseph_dal.universe import build_bundle

from joseph_dal_ifind import client, contract_day
from joseph_dal_ifind.cli import main
from joseph_dal_ifind.contract_day import DAY_FIELDS, ContractDaySample
from joseph_dal_ifind.revision import (
    DAY_PINS,
    DAY_REVISION_DIR,
    ContractDayPins,
    publish_contract_day,
    replay_contract_day,
)

DAY = date(2026, 12, 4)
CODE = "IF2612.CFE"
SECRET = "contract-day-synthetic-test-value"
BASIC = {
    "ths_open_interest_future": [0],
    "ths_settle_adj_future": [202],
    "ths_contract_listed_date_future": ["2026-04-20"],
    "ths_last_td_date_future": ["20261218"],
    "ths_contract_multiplier": [300],
}


@pytest.fixture
def vendor(monkeypatch):
    responses = {
        "cmd_history_quotation": {
            "tables": [
                {
                    "thscode": CODE,
                    "time": [DAY.isoformat()],
                    "table": {
                        "open": [200],
                        "high": [203],
                        "low": [199],
                        "close": [201],
                        "volume": [0],
                    },
                }
            ]
        },
        "basic_data_service": {"tables": [{"thscode": CODE, "table": BASIC.copy()}]},
    }

    def query(self, endpoint, payload):
        if endpoint == "cmd_history_quotation":
            assert payload == {
                "codes": CODE,
                "indicators": "open,high,low,close,volume",
                "startdate": DAY.isoformat(),
                "enddate": DAY.isoformat(),
                "functionpara": {"Interval": "D", "Fill": "Omit"},
            }
        else:
            assert payload == {
                "codes": CODE,
                "indipara": [
                    {"indicator": "ths_open_interest_future", "indiparams": [DAY.isoformat()]},
                    {
                        "indicator": "ths_settle_adj_future",
                        "indiparams": [DAY.isoformat(), "0", DAY.isoformat()],
                    },
                    {"indicator": "ths_contract_listed_date_future", "indiparams": []},
                    {"indicator": "ths_last_td_date_future", "indiparams": [DAY.isoformat()]},
                    {"indicator": "ths_contract_multiplier", "indiparams": [DAY.isoformat()]},
                ],
            }
        return responses[endpoint]

    monkeypatch.setattr(client.IfindClient, "_query", query)
    return responses


@pytest.fixture
def sample(vendor):
    return client.IfindClient(SECRET).fetch_contract_day(DAY, CODE)


def test_verified_field_mapping(sample, tmp_path):
    row = sample.rows[0]
    assert (row.day, row.product, row.symbol) == (DAY, "IF", CODE)
    assert (row.open, row.high, row.low, row.close, row.volume) == (200, 203, 199, 201, 0)
    assert (row.open_interest, row.settle, row.multiplier) == (0, 202, 300)
    assert (row.listing_date, row.maturity_date) == (date(2026, 4, 20), date(2026, 12, 18))
    assert (row.provenance["settle"].source_field, row.provenance["settle"].unit) == (
        "ths_settle_adj_future",
        "ifind-native",
    )
    assert row.availability == dict.fromkeys(DAY_FIELDS)
    assert row.missing == {}
    pins = publish_contract_day(sample, tmp_path)
    assert replay_contract_day(tmp_path, expected_pins_sha256=pins.sha256().upper()) == sample


def test_historical_database_convention(vendor, tmp_path):
    from joseph_dal_ifind.contract_day import post_eod_availability

    value = client.IfindClient(SECRET).fetch_contract_day(DAY, CODE, historical_database=True)
    row = value.rows[0]
    assert row.availability == post_eod_availability(DAY)
    assert all(
        clock.isoformat() == "2026-12-04T17:00:00+08:00" for clock in row.availability.values()
    )
    assert value.availability_convention == "database-post-eod-not-real-time-arrival"
    assert value.observed_at is not None and value.observed_at > max(row.availability.values())
    pins = publish_contract_day(value, tmp_path)
    assert replay_contract_day(tmp_path, expected_pins_sha256=pins.sha256()) == value


def test_historical_database_partial_fields_keep_missing_diagnostics(vendor):
    table = vendor["basic_data_service"]["tables"][0]["table"]
    del table["ths_open_interest_future"]
    table["ths_settle_adj_future"] = [None]
    value = client.IfindClient(SECRET).fetch_contract_day(DAY, CODE, historical_database=True)
    row = value.rows[0]
    assert row.open_interest is None and row.settle is None
    assert row.availability["open_interest"] is None
    assert row.availability["settle"] is None
    assert set(row.missing) == {"open_interest", "settle"}


def test_batched_contract_day_uses_two_calls_for_all_candidates(vendor):
    daily = vendor["cmd_history_quotation"]
    basic = vendor["basic_data_service"]
    for payload in (daily, basic):
        extra = copy.deepcopy(payload["tables"][0])
        extra["thscode"] = "IF2701.CFE"
        payload["tables"].append(extra)
    calls = []
    original = client.IfindClient._query
    responses = {
        "cmd_history_quotation": daily,
        "basic_data_service": basic,
    }

    def query(self, endpoint, payload):
        calls.append(endpoint)
        return responses[endpoint]

    client.IfindClient._query = query
    try:
        values = client.IfindClient(SECRET).fetch_contract_days(
            DAY, (CODE, "IF2701.CFE"), historical_database=True
        )
    finally:
        client.IfindClient._query = original
    assert len(values) == 2
    assert all("margin_rate" not in value.rows[0].availability for value in values)
    assert calls == ["cmd_history_quotation", "basic_data_service"]
    assert all(
        value.availability_convention == "database-post-eod-not-real-time-arrival"
        for value in values
    )


@pytest.fixture
def margin_fields(vendor, monkeypatch):
    table = vendor[client.BASIC_ENDPOINT]["tables"][0]["table"]
    table.update(ths_trade_deposit_future=[7272.0], ths_contract_short_deposit_future=[12])
    calls = []

    def query(self, endpoint, payload):
        calls.append(endpoint)
        if endpoint == client.BASIC_ENDPOINT:
            assert payload["indipara"][-2:] == [
                {"indicator": "ths_trade_deposit_future", "indiparams": [DAY.isoformat()]},
                {"indicator": "ths_contract_short_deposit_future", "indiparams": [DAY.isoformat()]},
            ]
        return vendor[endpoint]

    monkeypatch.setattr(client.IfindClient, "_query", query)
    return table, calls


@pytest.mark.parametrize("historical", [True, False])
def test_optional_margin_uses_existing_batch_and_preserves_provenance(
    margin_fields, historical, tmp_path
):
    _, calls = margin_fields
    (sample,) = client.IfindClient(SECRET).fetch_contract_days(
        DAY, (CODE,), include_margin=True, historical_database=historical
    )
    assert calls == [client.DAILY_ENDPOINT, client.BASIC_ENDPOINT]
    row = sample.rows[0]
    assert row.margin_rate == 0.12
    assert row.provenance["margin_rate"].model_dump() == {
        "endpoint": client.BASIC_ENDPOINT,
        "source_field": "ths_contract_short_deposit_future",
        "unit": "ratio",
    }
    assert row.availability["margin_rate"] == (
        contract_day.post_eod_clock(DAY) if historical else None
    )
    pins = publish_contract_day(sample, tmp_path)
    assert replay_contract_day(tmp_path, expected_pins_sha256=pins.sha256()) == sample


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ths_trade_deposit_future", None),
        ("ths_contract_short_deposit_future", None),
        ("ths_settle_adj_future", None),
        ("ths_contract_multiplier", None),
        ("ths_trade_deposit_future", 7273),
        ("ths_contract_short_deposit_future", 0.12),
        ("ths_trade_deposit_future", float("nan")),
        ("ths_contract_short_deposit_future", True),
    ],
)
def test_requested_margin_rejects_missing_or_inconsistent_inputs(margin_fields, field, value):
    table, _ = margin_fields
    table[field] = [value]
    with pytest.raises(client.IfindError, match="contract-day"):
        client.IfindClient(SECRET).fetch_contract_days(DAY, (CODE,), include_margin=True)


def test_batched_contract_day_rejects_basic_date_mismatch(vendor):
    vendor["basic_data_service"]["tables"][0]["time"] = ["2026-12-03"]
    with pytest.raises(client.IfindError, match="incomplete contract-day"):
        client.IfindClient(SECRET).fetch_contract_days(DAY, (CODE,))


def test_missing_is_distinct_from_zero_and_close(vendor, tmp_path):
    table = vendor["basic_data_service"]["tables"][0]["table"]
    del table["ths_open_interest_future"]
    table["ths_settle_adj_future"] = [None]
    sample = client.IfindClient(SECRET).fetch_contract_day(DAY, CODE)
    pins = publish_contract_day(sample, tmp_path)
    row = replay_contract_day(tmp_path, expected_pins_sha256=pins.sha256()).rows[0]
    assert row.open_interest is None and row.volume == 0
    assert row.settle is None and row.close == 201
    assert row.missing == {"open_interest": "missing", "settle": "missing"}
    assert "open_interest" not in row.provenance
    assert "settle" not in row.provenance


@pytest.mark.parametrize("problem", ["empty", "extra", "duplicate", "code", "day", "column"])
def test_rejects_invalid_daily_quotes(vendor, problem):
    rows = vendor["cmd_history_quotation"]["tables"]
    if problem == "empty":
        rows.clear()
    elif problem == "duplicate":
        rows.append(rows[0])
    elif problem == "extra":
        rows.append({"thscode": "T2612.CFE", "time": [DAY.isoformat()], "table": {}})
    elif problem == "code":
        rows[0]["thscode"] = "IF2701.CFE"
    elif problem == "day":
        rows[0]["time"] = ["2026-12-03"]
    else:
        rows[0]["table"]["volume"] = [0, 1]
    with pytest.raises(client.IfindError, match="empty, invalid or mismatched"):
        client.IfindClient(SECRET).fetch_contract_day(DAY, CODE)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ths_open_interest_future", -1),
        ("ths_settle_adj_future", float("inf")),
        ("ths_last_td_date_future", "invalid"),
        ("ths_contract_multiplier", 0),
        ("ths_contract_multiplier", "private-invalid-value"),
    ],
)
def test_rejects_invalid_basic_field(vendor, field, value):
    vendor["basic_data_service"]["tables"][0]["table"][field] = [value]
    with pytest.raises(client.IfindError, match="invalid or mismatched") as exc:
        client.IfindClient(SECRET).fetch_contract_day(DAY, CODE)
    assert "private-invalid-value" not in str(exc.value)
    assert exc.value.__context__ is None


def test_rejects_unclosed_date_before_queries(monkeypatch):
    def no_request(*args):
        pytest.fail("iFinD request for unclosed trade date")

    monkeypatch.setattr(client.IfindClient, "_query", no_request)
    with pytest.raises(ValueError, match="closed CFFEX trading date"):
        client.IfindClient(SECRET).fetch_contract_day(date(2999, 1, 1), CODE)


@pytest.mark.parametrize("wall_time", ["2026-12-03T16:00:00+08:00", "2026-12-04T15:14:59+08:00"])
def test_publish_rejects_unclosed_date_without_writing(sample, wall_time, monkeypatch, tmp_path):
    wall_clock = datetime.fromisoformat(wall_time)

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return wall_clock.astimezone(tz)

    monkeypatch.setattr(contract_day, "datetime", FrozenClock)
    root = tmp_path / "sample"
    with pytest.raises(ValueError, match="closed CFFEX trading date"):
        publish_contract_day(sample, root)
    assert not root.exists()


def test_replay_does_not_check_the_wall_clock(sample, monkeypatch, tmp_path):
    pins = publish_contract_day(sample, tmp_path)

    class UnavailableClock(datetime):
        @classmethod
        def now(cls, tz=None):
            pytest.fail("offline replay checked the wall clock")

    monkeypatch.setattr(contract_day, "datetime", UnavailableClock)
    assert replay_contract_day(tmp_path, expected_pins_sha256=pins.sha256()) == sample


@pytest.mark.parametrize("settlement_known", [True, False])
def test_dal_keeps_early_fields_and_excludes_unknown_or_late_settle(sample, settlement_known):
    payload = sample.model_dump(mode="json")
    data = payload["rows"][0]
    early = datetime.fromisoformat("2026-12-04T15:03:00+08:00")
    late = early + timedelta(minutes=30)
    data["availability"]["open_interest"] = early.isoformat()
    if settlement_known:
        data["availability"]["settle"] = late.isoformat()
    validated = ContractDaySample.model_validate_json(json.dumps(payload), strict=True)
    row = validated.rows[0].model_dump(mode="json")
    # Even if a downstream consumer adds a row clock, explicit unknown does not inherit it.
    row["known_at"] = early.isoformat()
    for cutoff, settle in ((early, None), (late, 202 if settlement_known else None)):
        bundle = build_bundle([row], [DAY], [], cutoff=cutoff, identity="contract-day-test")
        (observation,) = bundle.observations
        assert observation.open_interest == 0
        assert observation.settle == settle


@pytest.mark.parametrize(
    "problem", ["zero", "extra", "duplicate", "wrong", "missing-clock", "naive"]
)
def test_publish_rejects_invalid_rows(sample, problem, tmp_path):
    (row,) = sample.rows
    rows = {
        "zero": (),
        "extra": (row, row.model_copy(update={"symbol": "IF2701.CFE"})),
        "duplicate": (row, row),
        "wrong": (row.model_copy(update={"symbol": "IF2701.CFE"}),),
    }
    if problem == "missing-clock":
        del row.availability["settle"]
    elif problem == "naive":
        row.availability["settle"] = datetime.fromisoformat("2026-12-04T15:03")
    invalid = sample.model_copy(update={"rows": rows.get(problem, (row,))})
    root = tmp_path / "sample"
    with pytest.raises(ValueError):
        publish_contract_day(invalid, root)
    assert not root.exists()


@pytest.mark.parametrize(
    "problem", ["zero", "extra", "duplicate", "wrong", "missing-clock", "naive"]
)
def test_replay_rejects_even_correctly_pinned_invalid_payload(sample, problem, tmp_path):
    pins = publish_contract_day(sample, tmp_path)
    raw = sample.model_dump(mode="json")
    _invalidate_record(raw, problem)
    updated = _rewrite_revision(tmp_path, pins, raw)
    with pytest.raises(ValueError):
        replay_contract_day(tmp_path, expected_pins_sha256=updated.sha256())


def _invalidate_record(raw, problem):
    first = raw["rows"][0]
    if problem == "zero":
        raw["rows"].clear()
    elif problem == "duplicate":
        raw["rows"].append(first.copy())
    elif problem == "extra":
        raw["rows"].append({**first, "symbol": "IF2701.CFE"})
    elif problem == "wrong":
        first["symbol"] = "IF2701.CFE"
    elif problem == "missing-clock":
        del first["availability"]["settle"]
    else:
        first["availability"]["settle"] = "2026-12-04T15:03"


def _rewrite_revision(root, pins, raw, **overrides):
    directory = root / DAY_REVISION_DIR
    payload = json.dumps(raw).encode()
    (directory / "data.json").write_bytes(payload)
    record = pins.contract_day
    files = (
        RevisionFile(
            path="data.json", digest=hashlib.sha256(payload).hexdigest(), size=len(payload)
        ),
    )
    info = {
        field: getattr(record, field) for field in ("capability_id", "schema_version", "source")
    }
    info.update(overrides)
    digest = RevisionRecord.compute_content_digest(
        info["capability_id"], info["schema_version"], info["source"], files
    )
    updated = RevisionRecord(
        **info, content_digest=digest, revision_id=digest, files=files, window=record.window
    )
    (directory / "receipt.json").write_text(updated.to_json())
    new_pins = ContractDayPins(
        trade_date=pins.trade_date, contract=pins.contract, contract_day=updated
    )
    (root / DAY_PINS).write_bytes(new_pins.to_bytes())
    return new_pins


@pytest.mark.parametrize(
    ("name", "value"),
    [("source", "foreign"), ("capability_id", "contract-bars-5m"), ("schema_version", "v999")],
)
def test_replay_rejects_compatible_looking_wrong_revision(sample, name, value, tmp_path):
    pins = publish_contract_day(sample, tmp_path)
    alternate = _rewrite_revision(tmp_path, pins, sample.model_dump(mode="json"), **{name: value})
    with pytest.raises(RevisionVerificationError, match="source, capability or schema"):
        replay_contract_day(tmp_path, expected_pins_sha256=alternate.sha256())


@pytest.mark.parametrize("name", ["receipt.json", "data.json"])
def test_replay_rejects_corrupt_files(sample, name, tmp_path):
    pins = publish_contract_day(sample, tmp_path)
    (tmp_path / DAY_REVISION_DIR / name).write_text("{}")
    with pytest.raises(RevisionVerificationError):
        replay_contract_day(tmp_path, expected_pins_sha256=pins.sha256())


@pytest.mark.parametrize(
    ("key", "value"), [("trade_date", "2026-12-03"), ("contract", "IF2701.CFE")]
)
def test_replay_rejects_altered_pin_coordinates(sample, key, value, tmp_path):
    pins = publish_contract_day(sample, tmp_path)
    data = pins.model_dump(mode="json")
    data[key] = value
    raw = json.dumps(data).encode()
    (tmp_path / DAY_PINS).write_bytes(raw)
    with pytest.raises(RevisionVerificationError, match="window|pinned sample"):
        replay_contract_day(tmp_path, expected_pins_sha256=hashlib.sha256(raw).hexdigest())


def test_pins_checked_before_parsing(sample, tmp_path):
    pins = publish_contract_day(sample, tmp_path)
    (tmp_path / DAY_PINS).write_text("{bad")
    with pytest.raises(RevisionVerificationError, match="SHA-256 mismatch"):
        replay_contract_day(tmp_path, expected_pins_sha256=pins.sha256())


def test_publish_is_idempotent_and_keeps_phase_one_pins_separate(sample, tmp_path):
    original = tmp_path / "pins.json"
    original.write_bytes(b"unrelated phase-one pin bytes")
    pins = publish_contract_day(sample, tmp_path)
    assert publish_contract_day(sample, tmp_path) == pins
    assert original.read_bytes() == b"unrelated phase-one pin bytes"

    raw = sample.model_dump(mode="json")
    raw["rows"][0]["settle"] = 203
    changed = ContractDaySample.model_validate_json(json.dumps(raw), strict=True)
    with pytest.raises(RevisionVerificationError):
        publish_contract_day(changed, tmp_path)
    assert replay_contract_day(tmp_path, expected_pins_sha256=pins.sha256()) == sample


def test_whole_sample_replacement_rejected(sample, tmp_path):
    original, replacement = tmp_path / "original", tmp_path / "replacement"
    pins = publish_contract_day(sample, original)
    raw = sample.model_dump(mode="json")
    raw["rows"][0]["settle"] = 203
    changed = ContractDaySample.model_validate_json(json.dumps(raw), strict=True)
    replacement_pins = publish_contract_day(changed, replacement)
    shutil.rmtree(original)
    replacement.rename(original)
    assert replay_contract_day(original, expected_pins_sha256=replacement_pins.sha256()) == changed
    with pytest.raises(RevisionVerificationError, match="SHA-256 mismatch"):
        replay_contract_day(original, expected_pins_sha256=pins.sha256())


def test_cli_publish_and_read_in_fresh_offline_process(vendor, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("JOSEPH_IFIND_REFRESH_TOKEN", SECRET)
    root = tmp_path / "sample"
    assert (
        main(
            ["publish-contract-day", str(root), "--trade-date", DAY.isoformat(), "--contract", CODE]
        )
        == 0
    )
    published = capsys.readouterr().out
    assert SECRET not in published
    digest = json.loads(published)["pins_sha256"]
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("IFIND_REFRESH_TOKEN", "JOSEPH_IFIND_REFRESH_TOKEN")
    }
    result = run(
        [
            sys.executable,
            "-c",
            """
import socket
import sys

def fail(*args, **kwargs):
    raise RuntimeError("unexpected network access")

socket.socket = fail
sys.modules["joseph_dal_ifind.client"] = None

from joseph_dal_ifind.cli import main
raise SystemExit(main(["replay-contract-day", sys.argv[1], "--expected-pins-sha256", sys.argv[2]]))
""",
            str(root),
            digest,
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        cwd=Path(root),
    )
    assert ContractDaySample.model_validate_json(result.stdout).rows[0].settle == 202
