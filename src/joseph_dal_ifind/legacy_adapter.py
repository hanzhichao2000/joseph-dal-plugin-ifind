"""Read-only DAL adapters for pinned iFinD revisions during migration."""

import json
from datetime import UTC, date, datetime, timedelta

from joseph_dal.coverage import Coverage, CoverageCell
from joseph_dal.legacy_adapter import LegacyAdapter, register_legacy_adapter

from .capabilities import (
    CalendarProvider,
    ContractAuthorityProvider,
    ContractBarProvider,
    ContractCatalogProvider,
    ContractDayProvider,
    ContractObservationProvider,
    IndexBarProvider,
)
from .index_constituents import IndexConstituentsProvider
from .index_daily_bars import IndexDailyBarsProvider
from .member_positions_provider import MemberPositionsProvider

PROVIDERS = {
    cls.provider_id: cls
    for cls in (
        CalendarProvider,
        ContractAuthorityProvider,
        ContractBarProvider,
        ContractCatalogProvider,
        ContractDayProvider,
        ContractObservationProvider,
        IndexBarProvider,
        IndexConstituentsProvider,
        IndexDailyBarsProvider,
        MemberPositionsProvider,
    )
}


def legacy_registration(provider_id):
    """Bind existing pinned-layout decoders to DAL's read-only legacy adapter SPI."""
    if provider_id == "ifind_execution_costs":
        from .costs import CAPABILITY, SCHEMA, SOURCE

        return register_legacy_adapter(
            LegacyAdapter(
                adapter_id=f"{provider_id}-legacy",
                provider_id=provider_id,
                source=SOURCE,
                schema_version=SCHEMA,
                capability_id=CAPABILITY,
                coverage=_cost_coverage,
                decode=_decode_costs,
                closed_week_before_for_revision=_cost_cutoff,
            )
        )
    provider = PROVIDERS[provider_id]
    (declaration,) = provider.capabilities

    def decode(revision, cells):
        scoped = getattr(provider, "iter_events_scoped", None)
        if scoped is not None:
            yield from scoped(revision, declaration.capability_id, cells=cells)
        else:
            yield from (
                event
                for event in provider.iter_events(revision, declaration.capability_id)
                if event[0] in cells
            )

    def covered_empty(revision):
        if provider._empty_metadata(revision) is None:
            return frozenset()
        return provider.coverage(revision).cells

    return register_legacy_adapter(
        LegacyAdapter(
            adapter_id=f"{provider_id}-legacy",
            provider_id=provider_id,
            source=declaration.source,
            schema_version=declaration.schema_version,
            capability_id=declaration.capability_id,
            coverage=provider.coverage,
            decode=decode,
            covered_empty=covered_empty if provider is ContractDayProvider else None,
            closed_week_before_for_revision=getattr(
                provider, "closed_week_before_for_revision", None
            ),
        )
    )


def _cost_coverage(revision):
    from .costs import CAPABILITY, SCHEMA, SOURCE

    record = revision.record
    if (record.capability_id, record.source, record.schema_version) != (
        CAPABILITY,
        SOURCE,
        SCHEMA,
    ) or record.window is None:
        raise ValueError("incompatible cost revision")
    days = json.loads(revision.read_bytes("coverage.json"))["days"]
    cells = frozenset(CoverageCell(CAPABILITY, date.fromisoformat(day), None) for day in days)
    paths = {item.path for item in record.files}
    if (
        len(cells) != len(days)
        or not {"execution-costs.json", "acquisition-provenance.json"} <= paths
        or any(
            not record.window.start <= cell.day <= record.window.end
            or f"days/{cell.day}.json" not in paths
            for cell in cells
        )
    ):
        raise ValueError("invalid cost coverage")
    return Coverage(SOURCE, SCHEMA, cells, True)


def _decode_costs(revision, cells):
    if not cells <= _cost_coverage(revision).cells:
        raise ValueError("uncovered cost cells")
    for cell in sorted(cells, key=lambda c: c.day):
        for row in json.loads(revision.read_bytes(f"days/{cell.day}.json")):
            clock = datetime.fromisoformat(row["known_at"])
            if clock.utcoffset() is None or row["trading_date"] != cell.day.isoformat():
                raise ValueError("invalid cost visibility")
            yield cell, clock.astimezone(UTC), row


def _cost_cutoff(revision):
    _cost_coverage(revision)
    end = revision.record.window.end
    if json.loads(revision.read_bytes("publication.json"))["closed_through"] != end.isoformat():
        raise ValueError("invalid publication boundary")
    return end + timedelta(days=1)
