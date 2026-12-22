import hashlib
import json
from datetime import date

import pytest
from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import discover_batch_providers, select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.exceptions import RevisionVerificationError
from joseph_dal.republication import validate_authority
from joseph_dal.verify import admit_receipt_file
from test_revision import DAY
from test_stream_providers import historical_index_bars

from joseph_dal_ifind import capabilities
from joseph_dal_ifind.authority import publish_contract_authority
from joseph_dal_ifind.capabilities import ContractAuthorityProvider
from joseph_dal_ifind.revision import publish_index_bars


def test_authority_lineage_and_offline_coverage(tmp_path):
    source = publish_index_bars(historical_index_bars(), tmp_path / "source")
    record = publish_contract_authority([source], [DAY], tmp_path / "authority")
    cell = CoverageCell("future-contract-authority", DAY, None)
    provider_id, result = select_preflight(
        [cell],
        ["ifind_contract_authority"],
        discover_batch_providers([capabilities], provider_ids={"ifind_contract_authority"}),
        work_dir=tmp_path / "work",
        revisions=(tmp_path / "authority",),
    )

    assert provider_id == "ifind_contract_authority"
    assert result.revisions[0].revision.record.revision_id == record.revision_id
    admitted_source = admit_receipt_file(tmp_path / "source", "receipt.json", source)
    validate_authority(
        result.revisions[0].revision,
        [admitted_source],
        path="lineage.json",
    )


def rewrite_revision(root, record, path, data):
    (root / path).write_bytes(data)
    files = tuple(
        RevisionFile(
            path=entry.path,
            size=len(data) if entry.path == path else entry.size,
            digest=hashlib.sha256(data).hexdigest() if entry.path == path else entry.digest,
        )
        for entry in record.files
    )
    digest = RevisionRecord.compute_content_digest(
        record.capability_id, record.schema_version, record.source, files
    )
    record = record.model_copy(
        update={"files": files, "revision_id": digest, "content_digest": digest}
    )
    (root / "receipt.json").write_text(record.to_json())
    return record


def test_authority_rejects_window_endpoint_drift(tmp_path):
    source = publish_index_bars(historical_index_bars(), tmp_path / "source")
    record = publish_contract_authority([source], [DAY], tmp_path / "authority")
    record = record.model_copy(
        update={"window": RevisionWindow(start=date(2026, 12, 3), end=date(2026, 12, 5))}
    )
    data = json.dumps(
        {"start": "2026-12-03", "end": "2026-12-05", "days": [DAY.isoformat()]}
    ).encode()
    record = rewrite_revision(tmp_path / "authority", record, "authority-window.json", data)
    revision = admit_receipt_file(tmp_path / "authority", "receipt.json", record)
    with pytest.raises(ValueError, match="endpoints"):
        ContractAuthorityProvider.coverage(revision)


def test_authority_rejects_malformed_lineage_at_coverage(tmp_path):
    source = publish_index_bars(historical_index_bars(), tmp_path / "source")
    record = publish_contract_authority([source], [DAY], tmp_path / "authority")
    record = rewrite_revision(
        tmp_path / "authority", record, "lineage.json", b'{"derived_from":[]}'
    )
    revision = admit_receipt_file(tmp_path / "authority", "receipt.json", record)
    with pytest.raises(ValueError, match="lineage"):
        ContractAuthorityProvider.coverage(revision)


def test_authority_rejects_unlisted_source(tmp_path):
    source = publish_index_bars(historical_index_bars(), tmp_path / "source")
    publish_contract_authority([source], [DAY], tmp_path / "authority")
    _, result = select_preflight(
        [CoverageCell("future-contract-authority", DAY, None)],
        ["ifind_contract_authority"],
        discover_batch_providers([capabilities], provider_ids={"ifind_contract_authority"}),
        work_dir=tmp_path / "work",
        revisions=(tmp_path / "authority",),
    )

    with pytest.raises(RevisionVerificationError, match="not listed"):
        validate_authority(
            result.revisions[0].revision,
            [result.revisions[0].revision],
            path="lineage.json",
        )
