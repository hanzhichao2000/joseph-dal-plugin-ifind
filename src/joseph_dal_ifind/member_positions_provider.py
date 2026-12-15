"""Offline entry point for already-published iFinD member-position revisions."""

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from joseph_api import RevisionRecord
from joseph_dal import CapabilityDeclaration, Window, locate
from joseph_dal.coverage import Coverage, CoverageCell
from joseph_dal.verify import AdmittedRevision

from .model import SOURCE

if TYPE_CHECKING:
    from joseph_dal.futures_member_positions import MemberPositionReport


class MemberPositionsProvider:
    provider_id = "ifind_member_positions"
    transports = ("file",)
    replay_policy = "never_replay_dispatched"
    published_only = True
    single_revision = True
    requires_expected_record = True
    capabilities = (
        CapabilityDeclaration(
            capability_id="futures-member-positions",
            source=SOURCE,
            schema_version="1",
            history_mode="by_date",
        ),
    )

    @staticmethod
    def compatible(revision: AdmittedRevision) -> bool:
        record = revision.record
        (declared,) = MemberPositionsProvider.capabilities
        return (record.capability_id, record.source, record.schema_version) == (
            declared.capability_id,
            declared.source,
            declared.schema_version,
        )

    @staticmethod
    def coverage(revision: AdmittedRevision) -> Coverage:
        from joseph_dal.futures_member_positions import member_positions_coverage

        return member_positions_coverage(revision)

    @staticmethod
    def iter_events(
        revision: AdmittedRevision, capability: str
    ) -> "Iterator[tuple[CoverageCell, datetime, MemberPositionReport]]":
        from joseph_dal.futures_member_positions import iter_member_position_events

        return iter_member_position_events(revision, capability)

    def export(self, capability: str, window: Window | None, out_dir: Path) -> RevisionRecord:
        raise NotImplementedError("published member-position revisions cannot acquire data")

    locate = staticmethod(locate)


DAL_PROVIDERS = {MemberPositionsProvider.provider_id: MemberPositionsProvider}
