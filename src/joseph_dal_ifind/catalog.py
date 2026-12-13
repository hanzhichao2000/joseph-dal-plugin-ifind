"""Validated contract-catalog samples and DAL publication.

Acquisition proof is an in-process guard against accidental publication outside
``IfindClient`` acquisition. Private constants and helpers are not a security
boundary against other code deliberately using internal APIs in the same process.
"""

import hashlib
import hmac
import json
import math
import re
import secrets
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, Self

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from pydantic import AwareDatetime, Field, model_validator

from .contract_day import SHANGHAI, contract_product
from .model import ContractCode, _Payload

CAPABILITY = "contract-catalog"
SCHEMA = "ifind-contract-catalog-1"
SOURCE = "ifind-contract-catalog-window"
Product = Annotated[str, Field(pattern=r"^CFFEX\.[A-Z]{1,3}$")]
_FIELDS = ("symbol", "product", "listing_date", "maturity_date")
_QUOTE_HEADER = (
    "instrument,openprice,highest,lowest,lastprice,updown,"
    "bprice,bamount,sprice,samount,volume,position"
)
_ACQUISITION_KEY = secrets.token_bytes(32)


class CatalogEnumeration(_Payload):
    source: Literal["cffex-exchange-quote"]
    day: date
    product: Product
    source_modified_at: AwareDatetime
    observed_at: AwareDatetime
    document: Annotated[str, Field(min_length=1)]
    content_length: Annotated[int, Field(gt=0)]
    transport_security: Literal["explicit-trusted-plaintext-cffex-http"]
    acquisition_proof: Annotated[str | None, Field(default=None, exclude=True, repr=False)]

    @model_validator(mode="after")
    def validate_document(self) -> Self:
        if self.source_modified_at.astimezone(SHANGHAI).date() != self.day:
            raise ValueError("exchange enumeration does not carry the requested date")
        if self.observed_at < self.source_modified_at:
            raise ValueError("exchange enumeration observation precedes its source clock")
        if len(self.document.encode()) != self.content_length:
            raise ValueError("exchange enumeration response length mismatch")
        lines = self.document.splitlines()
        if not lines or lines[0] != _QUOTE_HEADER:
            raise ValueError("invalid CFFEX quote document")
        product = self.product.removeprefix("CFFEX.")
        for line in lines[1:]:
            values = line.split(",")
            if len(values) != 12 or not re.fullmatch(rf"{re.escape(product)}[0-9]{{4}}", values[0]):
                raise ValueError("invalid or foreign CFFEX quote row")
            try:
                numbers = [float(value) for value in values[1:]]
            except (TypeError, ValueError, OverflowError):
                raise ValueError("invalid CFFEX quote numeric field") from None
            if not all(math.isfinite(value) for value in numbers):
                raise ValueError("non-finite CFFEX quote numeric field")
        return self

    @property
    def contracts(self) -> tuple[str, ...]:
        return tuple(
            sorted({f"{line.split(',', 1)[0]}.CFE" for line in self.document.splitlines()[1:]})
        )

    @property
    def content_digest(self) -> str:
        return hashlib.sha256(self.document.encode()).hexdigest()


def _acquisition_payload(value: CatalogEnumeration) -> bytes:
    return json.dumps(
        {
            "source": value.source,
            "day": value.day.isoformat(),
            "product": value.product,
            "source_modified_at": value.source_modified_at.isoformat(),
            "observed_at": value.observed_at.isoformat(),
            "document": value.document,
            "content_length": value.content_length,
            "transport_security": value.transport_security,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _valid_acquisition_proof(value: CatalogEnumeration) -> bool:
    if not value.acquisition_proof:
        return False
    expected = hmac.new(_ACQUISITION_KEY, _acquisition_payload(value), hashlib.sha256).hexdigest()
    return hmac.compare_digest(value.acquisition_proof, expected)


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
    enumerations: Annotated[tuple[CatalogEnumeration, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_sample(self) -> Self:
        cells = [(item.day, item.product) for item in self.completeness]
        if len(set(cells)) != len(cells):
            raise ValueError("duplicate catalog completeness cell")
        row_keys = [(row.day, row.symbol) for row in self.rows]
        if len(set(row_keys)) != len(row_keys):
            raise ValueError("duplicate catalog contract row")
        complete = {(item.day, item.product): item.known_at for item in self.completeness}
        enumerations = {(item.day, item.product): item for item in self.enumerations}
        if any(not _valid_acquisition_proof(item) for item in self.enumerations):
            raise ValueError("catalog publication requires content-bound client acquisition proof")
        if len(enumerations) != len(self.enumerations) or enumerations.keys() != complete.keys():
            raise ValueError("every catalog cell requires exactly one exchange enumeration")
        for key, item in enumerations.items():
            expected = set(item.contracts)
            actual = {row.symbol for row in self.rows if (row.day, row.product) == key}
            if actual != expected:
                raise ValueError("catalog rows differ from the exchange enumeration")
            if max(item.observed_at, item.source_modified_at) > complete[key]:
                raise ValueError("catalog enumeration is later than its completeness evidence")
        for row in self.rows:
            key = (row.day, row.product)
            if row.known_at > complete[key]:
                raise ValueError("catalog row is later than its completeness evidence")
        return self

    def export(self, capability, window, out_dir):
        self.validate_sample()
        days = {item.day for item in self.completeness}
        if capability != CAPABILITY or window != Window(start=min(days), end=max(days)):
            raise ValueError("export capability or window does not match the catalog sample")
        encode = lambda value: json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        rows = sorted(
            (row.model_dump(mode="json") for row in self.rows),
            key=lambda row: (row["known_at"], row["day"], row["symbol"]),
        )
        completeness = sorted(
            (item.model_dump(mode="json") for item in self.completeness),
            key=lambda item: (item["day"], item["product"]),
        )
        payloads = {
            "coverage.json": encode({"completeness": completeness}),
            "publication.json": encode({"closed_through": max(days).isoformat()}),
        }
        enumeration_records = []
        for item in sorted(self.enumerations, key=lambda value: (value.day, value.product)):
            path = f"enumerations/{item.day.isoformat()}-{item.product}.txt"
            payloads[path] = item.document.encode()
            enumeration_records.append(
                {
                    "source": item.source,
                    "day": item.day.isoformat(),
                    "product": item.product,
                    "source_modified_at": item.source_modified_at.isoformat(),
                    "observed_at": item.observed_at.isoformat(),
                    "content_digest": item.content_digest,
                    "content_length": item.content_length,
                    "transport_security": item.transport_security,
                    "contracts": item.contracts,
                    "path": path,
                }
            )
        payloads["enumeration.json"] = encode(enumeration_records)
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
    days = {item.day for item in sample.completeness}
    return publish_revision(
        sample,
        CAPABILITY,
        Window(start=min(days), end=max(days)),
        destination,
        receipt_name="receipt.json",
    )
