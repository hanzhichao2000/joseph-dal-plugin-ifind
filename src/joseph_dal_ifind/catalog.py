"""Validated contract-catalog samples and DAL publication."""

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Annotated, Self

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from pydantic import AwareDatetime, Field, model_validator

from .contract_day import contract_product
from .model import ContractCode, _Payload

CAPABILITY = "contract-catalog"
SCHEMA = "ifind-contract-catalog-1"
SOURCE = "ifind-contract-catalog-window"
Product = Annotated[str, Field(pattern=r"^CFFEX\.[A-Z]{1,3}$")]
_FIELDS = ("symbol", "product", "listing_date", "maturity_date")


class CatalogRow(_Payload):
    day: date
    symbol: ContractCode
    product: Product
    listing_date: date
    maturity_date: date
    known_at: AwareDatetime
    field_known_at: dict[str, AwareDatetime]

    @model_validator(mode="after")
    def validate_row(self) -> Self:
        if self.product != f"CFFEX.{contract_product(self.symbol)}":
            raise ValueError("catalog product differs from the physical contract")
        if self.field_known_at.keys() != set(_FIELDS):
            raise ValueError("expected an independent clock for every catalog field")
        if self.known_at != max(self.field_known_at.values()):
            raise ValueError("catalog row clock must be the latest field clock")
        if self.listing_date > self.day or self.maturity_date < self.day:
            raise ValueError("catalog lifecycle dates do not contain the trade date")
        return self


class CompletenessRow(_Payload):
    day: date
    product: Product
    known_at: AwareDatetime


class CatalogSample(_Payload):
    rows: tuple[CatalogRow, ...] = ()
    completeness: Annotated[tuple[CompletenessRow, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_sample(self) -> Self:
        cells = [(item.day, item.product) for item in self.completeness]
        if len(set(cells)) != len(cells):
            raise ValueError("duplicate catalog completeness cell")
        row_keys = [(row.day, row.symbol) for row in self.rows]
        if len(set(row_keys)) != len(row_keys):
            raise ValueError("duplicate catalog contract row")
        complete = {(item.day, item.product): item.known_at for item in self.completeness}
        for row in self.rows:
            key = (row.day, row.product)
            if key not in complete:
                raise ValueError("catalog row lacks completeness evidence")
            if row.known_at > complete[key]:
                raise ValueError("catalog row is later than its completeness evidence")
        return self

    def export(self, capability, window, out_dir):
        days = {item.day for item in self.completeness}
        if capability != CAPABILITY or window != Window(start=min(days), end=max(days)):
            raise ValueError("export capability or window does not match the catalog sample")
        encode = lambda value: json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        rows = sorted(
            (row.model_dump(mode="json") for row in self.rows),
            key=lambda row: (row["day"], row["symbol"]),
        )
        completeness = sorted(
            (item.model_dump(mode="json") for item in self.completeness),
            key=lambda item: (item["day"], item["product"]),
        )
        payloads = {
            "coverage.json": encode({"completeness": completeness}),
            "publication.json": encode({"closed_through": max(days).isoformat()}),
        }
        for day in days:
            payloads[f"days/{day.isoformat()}.json"] = encode(
                [row for row in rows if row["day"] == day.isoformat()]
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


def publish_catalog(sample: CatalogSample, destination: Path) -> RevisionRecord:
    sample = CatalogSample.model_validate_json(sample.model_dump_json(), strict=True)
    days = {item.day for item in sample.completeness}
    return publish_revision(
        sample,
        CAPABILITY,
        Window(start=min(days), end=max(days)),
        destination,
        receipt_name="receipt.json",
    )
