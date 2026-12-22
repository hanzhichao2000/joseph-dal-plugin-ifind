"""Stage, publish and replay independently pinned iFinD DAL revisions."""

import hashlib
import json
import os
import re
import tempfile
from datetime import date
from pathlib import Path
from typing import Self

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from joseph_dal.exceptions import RevisionVerificationError
from joseph_dal.republication import publish_files, revision_identity
from joseph_dal.verify import admit_receipt_file
from pydantic import model_validator

from .contract_day import (
    CONTRACT_DAY,
    CONTRACT_DAY_SCHEMA,
    ContractDaySample,
    validate_closed_trade_date,
)
from .model import (
    CONTRACT_BARS,
    CONTRACT_LIST,
    INDEX_BARS,
    SCHEMAS,
    SOURCE,
    Bars,
    ContractCode,
    ContractList,
    IndexBars,
    _Payload,
)

RECEIPT = "receipt.json"
DATA = "data.json"
PINS = "pins.json"
DAY_REVISION_DIR = "contract-day"
DAY_PINS = "contract-day-pins.json"


class Sample(_Payload):
    contracts: ContractList
    bars: Bars

    @model_validator(mode="after")
    def validate_pair(self) -> Self:
        if self.contracts.trade_date != self.bars.trade_date:
            raise ValueError("list and bars trade dates differ")
        if self.bars.contract not in self.contracts.contracts:
            raise ValueError("selected bar contract is missing from the list")
        return self

    def export(self, capability: str, window: Window | None, out_dir: Path) -> RevisionRecord:
        if capability == CONTRACT_LIST:
            payload: ContractList | Bars = self.contracts
        elif capability == CONTRACT_BARS:
            payload = self.bars
        else:
            raise ValueError("unsupported iFinD capability")
        return _stage_payload(payload, capability, window, out_dir)


class _Pins(_Payload):
    trade_date: date
    contract: ContractCode

    def to_bytes(self) -> bytes:
        return self.model_dump_json().encode("utf-8")

    def sha256(self) -> str:
        return hashlib.sha256(self.to_bytes()).hexdigest()


class SamplePins(_Pins):
    contracts: RevisionRecord
    bars: RevisionRecord


class ContractDayPins(_Pins):
    contract_day: RevisionRecord


class _ContractDayExport:
    def __init__(self, sample: ContractDaySample):
        self._sample = sample

    def export(self, capability: str, window: Window | None, out_dir: Path) -> RevisionRecord:
        if capability != CONTRACT_DAY:
            raise ValueError("unsupported iFinD contract-day capability")
        return _stage_payload(self._sample, capability, window, out_dir)


class _IndexBarsExport:
    def __init__(self, sample: IndexBars):
        self._sample = sample

    def export(self, capability: str, window: Window | None, out_dir: Path) -> RevisionRecord:
        if capability != INDEX_BARS:
            raise ValueError("unsupported iFinD index-bar capability")
        return _stage_payload(self._sample, capability, window, out_dir)


def _stage_payload(
    payload: ContractList | Bars | ContractDaySample | IndexBars,
    capability: str,
    window: Window | None,
    out_dir: Path,
) -> RevisionRecord:
    if window != Window(start=payload.trade_date, end=payload.trade_date):
        raise ValueError("export capability or window does not match the configured sample")
    data = payload.model_dump_json().encode("utf-8")
    fd = os.open(out_dir / DATA, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    files = (RevisionFile(path=DATA, digest=hashlib.sha256(data).hexdigest(), size=len(data)),)
    schema = CONTRACT_DAY_SCHEMA if capability == CONTRACT_DAY else SCHEMAS[capability]
    content_digest = RevisionRecord.compute_content_digest(capability, schema, SOURCE, files)
    return RevisionRecord(
        capability_id=capability,
        schema_version=schema,
        source=SOURCE,
        revision_id=content_digest,
        content_digest=content_digest,
        files=files,
        window=RevisionWindow(start=payload.trade_date, end=payload.trade_date),
    )


def publish_sample(sample: Sample, root: Path) -> SamplePins:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    day = sample.contracts.trade_date
    window = Window(start=day, end=day)
    contracts = publish_revision(
        sample, CONTRACT_LIST, window, root / "contracts", receipt_name=RECEIPT
    )
    bars = publish_revision(sample, CONTRACT_BARS, window, root / "bars", receipt_name=RECEIPT)
    pins = SamplePins(trade_date=day, contract=sample.bars.contract, contracts=contracts, bars=bars)
    _save_pins(root, pins.to_bytes())
    return pins


def publish_index_bars(sample: IndexBars, root: Path) -> RevisionRecord:
    sample = IndexBars.model_validate_json(sample.model_dump_json(), strict=True)
    day = sample.trade_date
    return publish_revision(
        _IndexBarsExport(sample),
        INDEX_BARS,
        Window(start=day, end=day),
        root,
        receipt_name=RECEIPT,
    )


def _save_pins(root: Path, data: bytes, *, name: str = PINS) -> None:
    # Publish complete pins at once, without replacing a winner.
    with tempfile.TemporaryDirectory(dir=root, prefix=".pins-") as tmp:
        candidate = Path(tmp) / name
        candidate.write_bytes(data)
        candidate.chmod(0o600)
        try:
            os.link(candidate, root / name)
        except FileExistsError:
            if (root / name).read_bytes() != data:
                raise RevisionVerificationError("existing sample pins differ") from None


def _read_payload(root: Path, capability: str, pin: RevisionRecord) -> bytes:
    schema = CONTRACT_DAY_SCHEMA if capability == CONTRACT_DAY else SCHEMAS[capability]
    if (pin.source, pin.capability_id, pin.schema_version) != (SOURCE, capability, schema):
        raise RevisionVerificationError("unexpected iFinD source, capability or schema")
    return admit_receipt_file(root, RECEIPT, pin).read_bytes(DATA)


def _read_pins(root: Path, expected_pins_sha256: str, *, name: str = PINS) -> bytes:
    if not isinstance(expected_pins_sha256, str) or not re.fullmatch(
        r"[0-9a-fA-F]{64}", expected_pins_sha256
    ):
        raise RevisionVerificationError("expected pins SHA-256 must be 64 hexadecimal characters")
    data = (root / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_pins_sha256.lower():
        raise RevisionVerificationError("sample pins SHA-256 mismatch")
    return data


def replay_sample(root: Path, *, expected_pins_sha256: str) -> Sample:
    pins = SamplePins.model_validate_json(_read_pins(root, expected_pins_sha256), strict=True)
    contracts = ContractList.model_validate_json(
        _read_payload(root / "contracts", CONTRACT_LIST, pins.contracts), strict=True
    )
    bars = Bars.model_validate_json(
        _read_payload(root / "bars", CONTRACT_BARS, pins.bars), strict=True
    )
    for pin in (pins.contracts, pins.bars):
        if pin.window != RevisionWindow(start=pins.trade_date, end=pins.trade_date):
            raise RevisionVerificationError("pinned window differs from sample trade date")
    if contracts.trade_date != pins.trade_date or bars.contract != pins.contract:
        raise RevisionVerificationError("verified revisions do not match the pinned sample")
    return Sample(contracts=contracts, bars=bars)


def publish_contract_day(sample: ContractDaySample, root: Path) -> ContractDayPins:
    # Recheck mappings that can be mutated after Pydantic constructed the frozen models.
    sample = ContractDaySample.model_validate_json(sample.model_dump_json(), strict=True)
    validate_closed_trade_date(sample.trade_date)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    day = sample.trade_date
    pin = publish_revision(
        _ContractDayExport(sample),
        CONTRACT_DAY,
        Window(start=day, end=day),
        root / DAY_REVISION_DIR,
        receipt_name=RECEIPT,
    )
    pins = ContractDayPins(trade_date=day, contract=sample.contract, contract_day=pin)
    _save_pins(root, pins.to_bytes(), name=DAY_PINS)
    return pins


def publish_empty_contract_day(source_catalog_root: Path, destination: Path) -> RevisionRecord:
    source = admit_receipt_file(source_catalog_root, RECEIPT)
    if source.record.capability_id != "future-contract-catalog" or source.record.source != (
        "ifind-contract-catalog-window"
    ):
        raise ValueError("empty contract-day requires an iFinD catalog source")
    coverage = json.loads(source.read_bytes("coverage.json"))
    completeness = coverage["completeness"]
    if len(completeness) != 1:
        raise ValueError("empty contract-day requires one complete catalog cell")
    item = completeness[0]
    day = item["day"]
    product = item["product"]
    if json.loads(source.read_bytes(f"days/{day}.json")) != []:
        raise ValueError("catalog source is not complete empty")
    metadata = {
        "day": day,
        "product": product,
        "reason": "no-listed-contract-in-official-enumeration",
        "known_at": item["known_at"],
        "source": revision_identity(source.record),
    }
    return publish_files(
        source,
        CONTRACT_DAY,
        Window(start=date.fromisoformat(day), end=date.fromisoformat(day)),
        destination,
        payload={},
        metadata={
            "empty.json": json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode(),
            "publication.json": json.dumps(
                {"closed_through": day, "empty": True}, sort_keys=True, separators=(",", ":")
            ).encode(),
        },
        source_name=SOURCE,
        schema_version=CONTRACT_DAY_SCHEMA,
        receipt_name=RECEIPT,
    )


def replay_contract_day(root: Path, *, expected_pins_sha256: str) -> ContractDaySample:
    pins = ContractDayPins.model_validate_json(
        _read_pins(root, expected_pins_sha256, name=DAY_PINS), strict=True
    )
    pin = pins.contract_day
    if pin.window != RevisionWindow(start=pins.trade_date, end=pins.trade_date):
        raise RevisionVerificationError("pinned window differs from sample trade date")
    sample = ContractDaySample.model_validate_json(
        _read_payload(root / DAY_REVISION_DIR, CONTRACT_DAY, pin), strict=True
    )
    if (sample.trade_date, sample.contract) != (pins.trade_date, pins.contract):
        raise RevisionVerificationError(
            "verified contract-day revision differs from the pinned sample"
        )
    return sample
