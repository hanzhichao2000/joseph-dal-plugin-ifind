"""Validated execution-cost acquisition samples and DAL publication."""

import hashlib
import json
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Literal, Self

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from joseph_dal.republication import publish_files, revision_identity
from joseph_dal.verify import AdmittedRevision, admit_receipt_file
from pydantic import AwareDatetime, Field, model_validator

from .capabilities import _normalized_symbol
from .contract_day import contract_product, preopen_availability
from .model import ContractCode, Number, _Payload

CAPABILITY = "execution-costs"
SCHEMA = "1"
SOURCE = "ifind-execution-costs-window"
Nonnegative = Annotated[Number, Field(ge=0)]
Positive = Annotated[Number, Field(gt=0)]


def _encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


class ExecutionCostRow(_Payload):
    symbol: ContractCode
    trading_date: date
    known_at: AwareDatetime
    rate: Nonnegative
    fixed_per_lot: Nonnegative
    multiplier: Positive
    close_rate: Nonnegative
    close_today_rate: Nonnegative
    close_fixed_per_lot: Nonnegative
    close_today_fixed_per_lot: Nonnegative


class CostProvenance(_Payload):
    symbol: ContractCode
    trading_date: date
    observed_at: AwareDatetime
    availability_convention: Literal[
        "observed-clock", "effective-day-pre-open-not-real-time-arrival"
    ]
    raw_rate: Number
    raw_close_today_rate: Number
    raw_multiplier: Number
    raw_fixed_per_lot: Number | None
    raw_close_today_fixed_per_lot: Number | None
    rate_mapping: Literal["native/1000"]
    fixed_fee_mapping: Literal["native", "null-to-zero"]
    close_today_fixed_fee_mapping: Literal["native", "null-to-zero"]


class ExecutionCostSample(_Payload):
    rows: Annotated[tuple[ExecutionCostRow, ...], Field(min_length=1)]
    provenance: Annotated[tuple[CostProvenance, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_rows(self) -> Self:
        keys = [(row.symbol, row.trading_date, row.known_at) for row in self.rows]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate execution-cost row")
        provenance = {(item.symbol, item.trading_date): item for item in self.provenance}
        if len(provenance) != len(self.provenance) or provenance.keys() != {
            (row.symbol, row.trading_date) for row in self.rows
        }:
            raise ValueError("execution-cost provenance must match every row")
        for row in self.rows:
            item = provenance[(row.symbol, row.trading_date)]
            expected_clock = (
                item.observed_at
                if item.availability_convention == "observed-clock"
                else preopen_availability(row.trading_date)
            )
            if row.known_at != expected_clock:
                raise ValueError("execution-cost clock differs from its declared convention")
            if row.close_rate != row.rate or (
                row.rate,
                row.close_today_rate,
                row.multiplier,
            ) != (
                item.raw_rate / 1000,
                item.raw_close_today_rate / 1000,
                item.raw_multiplier,
            ):
                raise ValueError("execution-cost values differ from raw provenance")
            for raw, mapping, value in (
                (
                    item.raw_fixed_per_lot,
                    item.fixed_fee_mapping,
                    row.fixed_per_lot,
                ),
                (
                    item.raw_close_today_fixed_per_lot,
                    item.close_today_fixed_fee_mapping,
                    row.close_today_fixed_per_lot,
                ),
            ):
                if raw is None:
                    if mapping != "null-to-zero" or value != 0:
                        raise ValueError("invalid null fixed-fee normalization")
                elif mapping != "native" or value != raw:
                    raise ValueError("fixed fee differs from raw provenance")
            if row.close_fixed_per_lot != row.fixed_per_lot:
                raise ValueError("close fixed fee differs from open fixed-fee provenance")
            if (row.fixed_per_lot == 0 and row.rate == 0) or (
                row.close_today_fixed_per_lot == 0 and row.close_today_rate == 0
            ):
                raise ValueError("fixed fee and proportional rate cannot both be zero")
        return self

    def export(self, capability, window, out_dir):
        self.validate_rows()
        days = {row.trading_date for row in self.rows}
        if capability != CAPABILITY or window != Window(start=min(days), end=max(days)):
            raise ValueError("export capability or window does not match the cost sample")
        ordered = sorted(
            (row.model_dump(mode="json") for row in self.rows),
            key=lambda row: (row["trading_date"], row["known_at"], row["symbol"]),
        )
        payloads = {
            "execution-costs.json": _encode(ordered),
            "acquisition-provenance.json": _encode(
                sorted(
                    (item.model_dump(mode="json") for item in self.provenance),
                    key=lambda item: (item["trading_date"], item["observed_at"], item["symbol"]),
                )
            ),
            "coverage.json": _encode({"days": sorted(day.isoformat() for day in days)}),
            "publication.json": _encode({"closed_through": max(days).isoformat()}),
        }
        for day in days:
            payloads[f"days/{day.isoformat()}.json"] = _encode(
                [row for row in ordered if row["trading_date"] == day.isoformat()]
            )
        files = []
        for path, data in sorted(payloads.items()):
            destination = out_dir / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            files.append(
                RevisionFile(path=path, size=len(data), digest=hashlib.sha256(data).hexdigest())
            )
        digest = RevisionRecord.compute_content_digest(capability, SCHEMA, SOURCE, files)
        return RevisionRecord(
            capability_id=capability,
            schema_version=SCHEMA,
            source=SOURCE,
            revision_id=digest,
            content_digest=digest,
            files=tuple(files),
            window=RevisionWindow(start=min(days), end=max(days)),
        )


def publish_execution_costs(sample: ExecutionCostSample, destination: Path) -> RevisionRecord:
    sample = ExecutionCostSample.model_validate_json(sample.model_dump_json(), strict=True)
    days = {row.trading_date for row in sample.rows}
    return publish_revision(
        sample,
        CAPABILITY,
        Window(start=min(days), end=max(days)),
        destination,
        receipt_name="receipt.json",
    )


def publish_daily_execution_costs(
    sources: Mapping[Path, RevisionRecord],
    destination: Path,
    *,
    trading_day: date,
    expected_products: set[str] | frozenset[str],
) -> RevisionRecord:
    """Combine pinned raw receipts into one pre-open consumer revision per trading day."""
    if not sources or not expected_products:
        raise ValueError("daily fees require pinned inputs and expected products")
    products = set()
    rows = {}
    provenance = []
    lineage = []
    daily_file = f"days/{trading_day}.json"
    for root, pin in sources.items():
        if not isinstance(pin, RevisionRecord):
            raise TypeError("a trusted revision record is required for each source")
        raw = admit_receipt_file(root, "receipt.json", pin)
        sample = _read_daily_sample(raw, trading_day)
        mapping = {}
        for row in sample.rows:
            products.add(contract_product(row.symbol))
            if row.known_at > preopen_availability(trading_day):
                raise ValueError("execution costs unavailable at pre-open")
            symbol = _normalized_symbol(row.symbol)
            if symbol in rows:
                raise ValueError("duplicate consumer symbol for trading day")
            mapping[row.symbol] = symbol
            rows[symbol] = {**row.model_dump(mode="json"), "symbol": symbol}
        provenance.extend(item.model_dump(mode="json") for item in sample.provenance)
        lineage.append({"original": revision_identity(raw.record), "symbol_map": mapping})
    if products != expected_products:
        raise ValueError("execution-cost products differ from expected products")

    payload = _encode(
        sorted(rows.values(), key=lambda r: (datetime.fromisoformat(r["known_at"]), r["symbol"]))
    )
    return publish_files(
        raw,
        CAPABILITY,
        Window(start=trading_day, end=trading_day),
        destination,
        payload={name: name for name in ("coverage.json", "publication.json")},
        metadata={
            "execution-costs.json": payload,
            daily_file: payload,
            "acquisition-provenance.json": _encode(sorted(provenance, key=lambda p: p["symbol"])),
            "projection-lineage.json": _encode(
                sorted(lineage, key=lambda item: min(item["symbol_map"]))
            ),
        },
        source_name=SOURCE,
        schema_version=SCHEMA,
        receipt_name="receipt.json",
    )


def _read_daily_sample(raw: AdmittedRevision, trading_day: date) -> ExecutionCostSample:
    record = raw.record
    if (record.capability_id, record.schema_version, record.source) != (CAPABILITY, SCHEMA, SOURCE):
        raise ValueError("expected a raw execution-cost revision")
    if record.window != RevisionWindow(start=trading_day, end=trading_day):
        raise ValueError("execution-cost window differs from trading day")
    day = trading_day.isoformat()
    rows = raw.read_bytes("execution-costs.json")
    provenance = raw.read_bytes("acquisition-provenance.json")
    # Require the canonical raw publisher format. Duplicate JSON keys or divergent
    # daily rows must not become a different valid projection after decoding.
    if (
        raw.read_bytes(f"days/{day}.json") != rows
        or raw.read_bytes("coverage.json") != _encode({"days": [day]})
        or raw.read_bytes("publication.json") != _encode({"closed_through": day})
        or rows != _encode(json.loads(rows))
        or provenance != _encode(json.loads(provenance))
    ):
        raise ValueError("inconsistent daily fee payload or coverage")
    sample = ExecutionCostSample.model_validate_json(
        _encode({"rows": json.loads(rows), "provenance": json.loads(provenance)}), strict=True
    )
    if any(row.trading_date != trading_day for row in sample.rows):
        raise ValueError("execution-cost row differs from trading day")
    return sample
