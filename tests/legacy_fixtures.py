"""Helpers for deriving historical capability-identity fixtures from current pins."""

import shutil
from pathlib import Path

from joseph_api import RevisionRecord


def legacy_revision(source_root, destination, capability):
    source_root = Path(source_root)
    destination = Path(destination)
    record = RevisionRecord.model_validate_json((source_root / "receipt.json").read_bytes())
    destination.mkdir(parents=True, exist_ok=True)
    for entry in record.files:
        source = source_root / entry.path
        target = destination / entry.path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    digest = RevisionRecord.compute_content_digest(
        capability, record.schema_version, record.source, record.files
    )
    legacy = record.model_copy(
        update={"capability_id": capability, "revision_id": digest, "content_digest": digest}
    )
    (destination / "receipt.json").write_text(legacy.to_json())
    return destination, legacy
