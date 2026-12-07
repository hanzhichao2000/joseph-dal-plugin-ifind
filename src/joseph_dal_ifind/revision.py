"""Stage, publish and replay the two independently pinned DAL revisions."""

import hashlib
import os
import re
import tempfile
from datetime import date
from pathlib import Path
from typing import Self

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from joseph_dal.exceptions import RevisionVerificationError
from joseph_dal.verify import admit_receipt_file
from pydantic import model_validator

from .model import (
    CONTRACT_BARS,
    CONTRACT_LIST,
    SCHEMAS,
    SOURCE,
    Bars,
    ContractCode,
    ContractList,
    _Payload,
)

RECEIPT = "receipt.json"
DATA = "data.json"
PINS = "pins.json"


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


class SamplePins(_Payload):
    trade_date: date
    contract: ContractCode
    contracts: RevisionRecord
    bars: RevisionRecord

    def to_bytes(self) -> bytes:
        return self.model_dump_json().encode("utf-8")

    def sha256(self) -> str:
        return hashlib.sha256(self.to_bytes()).hexdigest()


def _stage_payload(
    payload: ContractList | Bars, capability: str, window: Window | None, out_dir: Path
) -> RevisionRecord:
    expected = CONTRACT_LIST if isinstance(payload, ContractList) else CONTRACT_BARS
    if capability != expected or window != Window(start=payload.trade_date, end=payload.trade_date):
        raise ValueError("export capability or window does not match the configured sample")
    data = payload.model_dump_json().encode("utf-8")
    fd = os.open(out_dir / DATA, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    files = (RevisionFile(path=DATA, digest=hashlib.sha256(data).hexdigest(), size=len(data)),)
    schema = SCHEMAS[capability]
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


def _save_pins(root: Path, data: bytes) -> None:
    # Publish the complete independent pin pair at once, without replacing a winner.
    with tempfile.TemporaryDirectory(dir=root, prefix=".pins-") as tmp:
        candidate = Path(tmp) / PINS
        candidate.write_bytes(data)
        candidate.chmod(0o600)
        try:
            os.link(candidate, root / PINS)
        except FileExistsError:
            if (root / PINS).read_bytes() != data:
                raise RevisionVerificationError("existing sample pins differ") from None


def _read_payload(root: Path, capability: str, pin: RevisionRecord) -> bytes:
    if (pin.source, pin.capability_id, pin.schema_version) != (
        SOURCE,
        capability,
        SCHEMAS[capability],
    ):
        raise RevisionVerificationError("unexpected iFinD source, capability or schema")
    return admit_receipt_file(root, RECEIPT, pin).read_bytes(DATA)


def replay_sample(root: Path, *, expected_pins_sha256: str) -> Sample:
    if not isinstance(expected_pins_sha256, str) or not re.fullmatch(
        r"[0-9a-fA-F]{64}", expected_pins_sha256
    ):
        raise RevisionVerificationError("expected pins SHA-256 must be 64 hexadecimal characters")
    data = (root / PINS).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_pins_sha256.lower():
        raise RevisionVerificationError("sample pins SHA-256 mismatch")
    pins = SamplePins.model_validate_json(data, strict=True)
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
