"""Offline iFinD SHFE daily replay, with an explicitly hypothetical clock."""

import hashlib
import json
import math
import re
from datetime import UTC, date, datetime, time

import pyarrow as pa
import pyarrow.parquet as pq
from joseph_api import Bar, RevisionFile, RevisionRecord, RevisionWindow
from joseph_api.enums import Exchange
from joseph_api.symbol_utils import format_internal_symbol
from joseph_dal import CapabilityDeclaration, Window, locate, publish_revision
from joseph_dal.coverage import Coverage, CoverageCell
from joseph_dal.verify import admit_receipt_file

CAPABILITY = "futures_bars"
SOURCE = "ifind"
SCHEMA = "ifind-shfe-daily-replay-1"
FIELDS = ("open", "high", "low", "close", "volume", "amount")
UNITS = {
    "open": "CNY/tonne",
    "high": "CNY/tonne",
    "low": "CNY/tonne",
    "close": "CNY/tonne",
    "volume": "lot",
    "amount": "CNY_10000",
}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _validated(contract, rows, days, fetched_at, unit_profile, provenance):
    if not isinstance(contract, str) or not re.fullmatch(
        r"[A-Z]{1,3}\d{2}(?:0[1-9]|1[0-2])\.SHF", contract
    ):
        raise ValueError("expected physical SHFE contract")
    if not days or any(type(d) is not date for d in days) or list(days) != sorted(set(days)):
        raise ValueError("invalid expected dates")
    if not isinstance(fetched_at, datetime) or fetched_at.utcoffset() != UTC.utcoffset(fetched_at):
        raise ValueError("fetched_at must be UTC")
    if fetched_at < datetime.combine(days[-1], time(7), UTC):
        raise ValueError("capture precedes last close")
    if unit_profile != UNITS:
        raise ValueError("unsupported unit profile")
    if not isinstance(provenance, dict) or not all(
        isinstance(provenance.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", provenance[key])
        for key in ("request_sha256", "source_sha256")
    ):
        raise ValueError("missing provenance hashes")
    if not isinstance(rows, list) or len(rows) != len(days):
        raise ValueError("missing dates")
    for row, day in zip(rows, days, strict=True):
        if (
            not isinstance(row, dict)
            or set(row) != {"date", *FIELDS}
            or row["date"] != day.isoformat()
        ):
            raise ValueError("invalid date or missing fields")
        if any(
            type(row[f]) not in (int, float) or not math.isfinite(row[f]) or row[f] < 0
            for f in FIELDS
        ):
            raise ValueError("invalid values")
        if (
            not 0
            < row["low"]
            <= min(row["open"], row["close"])
            <= max(row["open"], row["close"])
            <= row["high"]
        ):
            raise ValueError("invalid OHLC")


def publish_replay(root, *, contract, rows, expected_days, fetched_at, unit_profile, provenance):
    days = list(expected_days)
    _validated(contract, rows, days, fetched_at, unit_profile, provenance)
    metadata = {
        "contract": contract,
        "calendar": [d.isoformat() for d in days],
        "fetched_at": fetched_at.isoformat(),
        "unit_profile": unit_profile,
        "provenance": provenance,
        "pit": {"mode": "not_applicable"},
        "clock": "experimental: 09:00-15:00 Asia/Shanghai; known_at=bar end, not historical availability",
        "source_rows": rows,
        "row_sha256": [hashlib.sha256(_json(row)).hexdigest() for row in rows],
    }
    window = Window(start=days[0], end=days[-1])

    class Publisher:
        def export(self, capability, requested_window, out_dir):
            if capability != CAPABILITY or requested_window != window:
                raise ValueError("invalid publication request")
            records = [
                {
                    "trade_date": day,
                    "exchange": "SHFE",
                    "exchange_code": contract[:-4],
                    **{field: row[field] for field in FIELDS},
                }
                for day, row in zip(days, rows, strict=True)
            ]
            pq.write_table(pa.Table.from_pylist(records), out_dir / "bars.parquet")
            (out_dir / "metadata.json").write_bytes(_json(metadata))
            files = tuple(
                RevisionFile(path=name, size=len(data), digest=hashlib.sha256(data).hexdigest())
                for name in ("bars.parquet", "metadata.json")
                for data in [(out_dir / name).read_bytes()]
            )
            digest = RevisionRecord.compute_content_digest(CAPABILITY, SCHEMA, SOURCE, files)
            return RevisionRecord(
                capability_id=CAPABILITY,
                schema_version=SCHEMA,
                source=SOURCE,
                revision_id=digest,
                content_digest=digest,
                files=files,
                window=RevisionWindow(start=days[0], end=days[-1]),
            )

    return publish_revision(Publisher(), CAPABILITY, window, root, receipt_name="receipt.json")


def _events(revision):
    record = revision.record
    if (record.capability_id, record.source, record.schema_version) != (CAPABILITY, SOURCE, SCHEMA):
        raise ValueError("incompatible revision")
    metadata = json.loads(revision.read_bytes("metadata.json"))
    with revision.open_verified("bars.parquet") as stream:
        table = pq.ParquetFile(stream).read(use_threads=False)
    contract = metadata["contract"]
    days = [date.fromisoformat(d) for d in metadata["calendar"]]
    raw = table.to_pylist()
    rows = [
        {"date": item["trade_date"].isoformat(), **{f: item[f] for f in FIELDS}} for item in raw
    ]
    _validated(
        contract,
        rows,
        days,
        datetime.fromisoformat(metadata["fetched_at"]),
        metadata["unit_profile"],
        metadata["provenance"],
    )
    if metadata["pit"] != {"mode": "not_applicable"} or record.window != RevisionWindow(
        start=days[0], end=days[-1]
    ):
        raise ValueError("invalid replay metadata")
    source_rows = metadata["source_rows"]
    _validated(
        contract,
        source_rows,
        days,
        datetime.fromisoformat(metadata["fetched_at"]),
        metadata["unit_profile"],
        metadata["provenance"],
    )
    if metadata["row_sha256"] != [
        hashlib.sha256(_json(row)).hexdigest() for row in source_rows
    ] or any(any(a[f] != b[f] for f in FIELDS) for a, b in zip(rows, source_rows, strict=True)):
        raise ValueError("row hash mismatch")
    exchange_code = contract.removesuffix(".SHF")
    if any(item["exchange"] != "SHFE" or item["exchange_code"] != exchange_code for item in raw):
        raise ValueError("contract mismatch")
    symbol = format_internal_symbol(Exchange.SHFE, exchange_code.lower())
    events = []
    for day, item in zip(days, raw, strict=True):
        start = datetime.combine(day, time(1), UTC)
        end = datetime.combine(day, time(7), UTC)
        bar = Bar(
            symbol=symbol,
            exchange="SHFE",
            start=start,
            end=end,
            **{field: item[field] for field in FIELDS if field != "amount"},
            extra={
                "amount": item["amount"],
                "known_at": end.isoformat(),
                "pit_mode": "not_applicable",
                "fetched_at": metadata["fetched_at"],
            },
        )
        events.append((CoverageCell(CAPABILITY, day, symbol), end, bar))
    yield from events


def read_replay(root, *, expected_record):
    if not isinstance(expected_record, RevisionRecord):
        raise TypeError("expected_record must be a RevisionRecord")
    pin = RevisionRecord.model_validate(expected_record.model_dump())
    return _events(admit_receipt_file(root, "receipt.json", pin))


class IfindFuturesReplayProvider:
    provider_id = "ifind_futures_replay"
    source = SOURCE
    schema_version = SCHEMA
    capability_id = CAPABILITY
    read_policy = "strict_local"
    on_gap = "reject"
    transports = ("file",)
    published_only = True
    requires_expected_record = True
    replay_policy = "never_replay_dispatched"
    capabilities = (
        CapabilityDeclaration(
            capability_id=CAPABILITY, source=SOURCE, schema_version=SCHEMA, history_mode="by_date"
        ),
    )
    locate = staticmethod(locate)

    @staticmethod
    def compatible(revision):
        r = revision.record
        return (r.capability_id, r.source, r.schema_version) == (CAPABILITY, SOURCE, SCHEMA)

    @staticmethod
    def coverage(revision):
        return Coverage(SOURCE, SCHEMA, frozenset(cell for cell, _, _ in _events(revision)), True)

    @staticmethod
    def iter_events(revision, capability):
        if capability != CAPABILITY:
            raise ValueError("unsupported capability")
        yield from _events(revision)
