"""Validated execution-cost acquisition samples and DAL publication."""

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Annotated, Self

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from pydantic import AwareDatetime, Field, model_validator

from .model import ContractCode, Number, _Payload

CAPABILITY = "execution-costs"
SCHEMA = "1"
SOURCE = "ifind-execution-costs-window"
Nonnegative = Annotated[Number, Field(ge=0)]
Positive = Annotated[Number, Field(gt=0)]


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


class ExecutionCostSample(_Payload):
    rows: Annotated[tuple[ExecutionCostRow, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_rows(self) -> Self:
        keys = [(row.symbol, row.trading_date, row.known_at) for row in self.rows]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate execution-cost row")
        return self

    def export(self, capability, window, out_dir):
        days = {row.trading_date for row in self.rows}
        if capability != CAPABILITY or window != Window(start=min(days), end=max(days)):
            raise ValueError("export capability or window does not match the cost sample")
        encode = lambda value: json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        ordered = sorted(
            (row.model_dump(mode="json") for row in self.rows),
            key=lambda row: (row["trading_date"], row["known_at"], row["symbol"]),
        )
        payloads = {
            "execution-costs.json": encode(ordered),
            "coverage.json": encode({"days": sorted(day.isoformat() for day in days)}),
            "publication.json": encode({"closed_through": max(days).isoformat()}),
        }
        for day in days:
            payloads[f"days/{day.isoformat()}.json"] = encode(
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
