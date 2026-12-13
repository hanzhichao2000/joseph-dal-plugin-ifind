import pytest
from joseph_dal import discover_batch_providers, select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.exceptions import RevisionVerificationError
from joseph_dal.republication import validate_authority
from joseph_dal.verify import admit_receipt_file
from test_revision import DAY
from test_stream_providers import historical_index_bars

from joseph_dal_ifind import capabilities
from joseph_dal_ifind.authority import publish_contract_authority
from joseph_dal_ifind.revision import publish_index_bars


def test_authority_lineage_and_offline_coverage(tmp_path):
    source = publish_index_bars(historical_index_bars(), tmp_path / "source")
    record = publish_contract_authority([source], [DAY], tmp_path / "authority")
    cell = CoverageCell("contract-authority", DAY, None)
    provider_id, result = select_preflight(
        [cell],
        ["ifind_contract_authority"],
        discover_batch_providers([capabilities]),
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


def test_authority_rejects_unlisted_source(tmp_path):
    source = publish_index_bars(historical_index_bars(), tmp_path / "source")
    publish_contract_authority([source], [DAY], tmp_path / "authority")
    _, result = select_preflight(
        [CoverageCell("contract-authority", DAY, None)],
        ["ifind_contract_authority"],
        discover_batch_providers([capabilities]),
        work_dir=tmp_path / "work",
        revisions=(tmp_path / "authority",),
    )

    with pytest.raises(RevisionVerificationError, match="not listed"):
        validate_authority(
            result.revisions[0].revision,
            [result.revisions[0].revision],
            path="lineage.json",
        )
