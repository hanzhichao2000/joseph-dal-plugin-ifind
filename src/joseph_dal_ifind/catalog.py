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

from .contract_day import SHANGHAI, contract_product, post_eod_availability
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
_HISTORY_HEADER = "合约代码,今开盘,最高价,最低价,成交量,成交金额,持仓量,持仓变化,今收盘,今结算,前结算,涨跌1,涨跌2,Delta"
_HISTORY_HEADERS = {_HISTORY_HEADER, _HISTORY_HEADER.removesuffix("Delta") + "隐含波动率(%),Delta"}
_ACQUISITION_KEY = secrets.token_bytes(32)


class CatalogEnumeration(_Payload):
    source: Literal["cffex-exchange-quote", "cffex-history-daily-csv"]
    day: date
    product: Product
    source_modified_at: AwareDatetime
    observed_at: AwareDatetime
    document: Annotated[str, Field(min_length=1)]
    content_length: Annotated[int, Field(gt=0)]
    transport_security: Literal["explicit-trusted-plaintext-cffex-http"]
    document_format: Literal["current-quote", "historical-daily-csv"] = "current-quote"
    document_encoding: Literal["utf-8", "gb18030"] = "utf-8"
    archive_url: str | None = None
    archive_sha256: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$")] = None
    csv_name: str | None = None
    acquisition_proof: Annotated[str | None, Field(default=None, exclude=True, repr=False)]

    @model_validator(mode="after")
    def validate_document(self) -> Self:
        source_day = self.source_modified_at.astimezone(SHANGHAI).date()
        if self.source == "cffex-exchange-quote" and source_day != self.day:
            raise ValueError("exchange enumeration does not carry the requested date")
        # Repacked ZIP members can be newer than their trading month. The archive
        # URL and exact CSV name below identify the month and day.
        if self.source == "cffex-history-daily-csv" and source_day < self.day:
            raise ValueError("historical archive member predates the requested day")
        if self.observed_at < self.source_modified_at:
            raise ValueError("exchange enumeration observation precedes its source clock")
        if len(self.document.encode(self.document_encoding)) != self.content_length:
            raise ValueError("exchange enumeration response length mismatch")
        lines = self.document.splitlines()
        if self.document_format == "current-quote":
            if (
                self.source != "cffex-exchange-quote"
                or self.document_encoding != "utf-8"
                or self.archive_url is not None
                or self.archive_sha256 is not None
                or self.csv_name is not None
                or not lines
                or lines[0] != _QUOTE_HEADER
            ):
                raise ValueError("invalid CFFEX quote document")
        else:
            expected_url = (
                f"http://www.cffex.com.cn/sj/historysj/{self.day:%Y%m}/zip/{self.day:%Y%m}.zip"
            )
            if (
                self.source != "cffex-history-daily-csv"
                or self.document_encoding != "gb18030"
                or self.archive_url != expected_url
                or self.archive_sha256 is None
                or self.csv_name != f"{self.day:%Y%m%d}_1.csv"
                or not lines
                or lines[0] not in _HISTORY_HEADERS
            ):
                raise ValueError("invalid CFFEX historical daily document")
        width = len(lines[0].split(","))
        product = self.product.removeprefix("CFFEX.")
        for line in lines[1:]:
            values = line.split(",")
            if self.document_format == "historical-daily-csv":
                values[0] = values[0].strip()
                if not re.fullmatch(rf"{re.escape(product)}[0-9]{{4}}", values[0]):
                    if any(
                        values[0].startswith(prefix)
                        for prefix in ("IF", "IC", "IM", "IH", "IO", "MO", "HO", "TS", "TF", "TL")
                        if prefix != product
                    ):
                        continue
                    if values[0].startswith(product):
                        raise ValueError("malformed target product in CFFEX historical row")
                    if values[0].startswith("小计") or values[0].startswith("合计"):
                        continue
                    if values[0] and (
                        values[0][:2]
                        in {
                            "IF",
                            "IC",
                            "IM",
                            "IH",
                            "IO",
                            "MO",
                            "HO",
                            "TS",
                            "TF",
                            "TL",
                        }
                        or values[0].startswith("T")
                    ):
                        continue
                    raise ValueError("invalid CFFEX historical row")
                if len(values) != width:
                    raise ValueError("invalid CFFEX historical row width")
                continue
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
        product = self.product.removeprefix("CFFEX.")
        if self.document_format == "historical-daily-csv":
            return tuple(
                sorted(
                    {
                        f"{line.split(',', 1)[0].strip()}.CFE"
                        for line in self.document.splitlines()[1:]
                        if re.fullmatch(
                            rf"{re.escape(product)}[0-9]{{4}}", line.split(",", 1)[0].strip()
                        )
                    }
                )
            )
        return tuple(
            sorted({f"{line.split(',', 1)[0]}.CFE" for line in self.document.splitlines()[1:]})
        )

    @property
    def content_digest(self) -> str:
        return hashlib.sha256(self.document.encode(self.document_encoding)).hexdigest()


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
            "document_format": value.document_format,
            "document_encoding": value.document_encoding,
            "archive_url": value.archive_url,
            "archive_sha256": value.archive_sha256,
            "csv_name": value.csv_name,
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
            if item.source == "cffex-history-daily-csv":
                clock = post_eod_availability(key[0])["close"]
                if complete[key] < clock:
                    raise ValueError(
                        f"historical catalog completeness must be at or after {clock.isoformat()}; "
                        f"got {complete[key].isoformat()}"
                    )
            elif max(item.observed_at, item.source_modified_at) > complete[key]:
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
            payloads[path] = item.document.encode(item.document_encoding)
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
                    "document_format": item.document_format,
                    "document_encoding": item.document_encoding,
                    "archive_url": item.archive_url,
                    "archive_sha256": item.archive_sha256,
                    "csv_name": item.csv_name,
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
