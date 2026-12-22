"""Receipt-bound iFinD contract authority for offline batch lineage."""

import hashlib
import json
from pathlib import Path

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from joseph_dal.republication import authority_lineage

CAPABILITY = "future-contract-authority"
SCHEMA = "ifind-contract-authority-1"
SOURCE = "ifind-contract-authority"


def validate_lineage_payload(raw: bytes) -> None:
    payload = json.loads(raw)
    if not isinstance(payload, dict) or set(payload) != {"derived_from"}:
        raise ValueError("invalid authority lineage")
    entries = payload["derived_from"]
    keys = {
        "capability_id",
        "schema_version",
        "source",
        "revision_id",
        "content_digest",
        "record_digest",
    }
    if (
        not isinstance(entries, list)
        or not entries
        or any(
            not isinstance(entry, dict)
            or set(entry) != keys
            or any(not isinstance(value, str) or not value for value in entry.values())
            for entry in entries
        )
    ):
        raise ValueError("invalid authority lineage")
    if len({tuple(entry[key] for key in sorted(keys)) for entry in entries}) != len(entries):
        raise ValueError("duplicate authority lineage")


class _AuthorityExport:
    def __init__(self, records, days):
        self.records = tuple(records)
        self.days = tuple(sorted(set(days)))

    def export(self, capability, window, out_dir):
        if capability != CAPABILITY or window != Window(start=min(self.days), end=max(self.days)):
            raise ValueError("export capability or window does not match contract authority")
        payloads = {
            "lineage.json": authority_lineage(self.records),
            "authority-window.json": json.dumps(
                {
                    "start": min(self.days).isoformat(),
                    "end": max(self.days).isoformat(),
                    "days": [day.isoformat() for day in self.days],
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode(),
        }
        files = []
        for path, data in sorted(payloads.items()):
            destination = out_dir / path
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
            window=RevisionWindow(start=min(self.days), end=max(self.days)),
        )


def publish_contract_authority(records, days, destination: Path) -> RevisionRecord:
    days = tuple(sorted(set(days)))
    if not days:
        raise ValueError("contract authority requires at least one day")
    return publish_revision(
        _AuthorityExport(records, days),
        CAPABILITY,
        Window(start=min(days), end=max(days)),
        destination,
        receipt_name="receipt.json",
    )
