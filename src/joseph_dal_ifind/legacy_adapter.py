"""Read-only DAL adapters for pinned iFinD revisions during migration."""

from joseph_dal.legacy_adapter import LegacyAdapter, register_legacy_adapter

from .capabilities import (
    CalendarProvider,
    ContractAuthorityProvider,
    ContractBarProvider,
    ContractCatalogProvider,
    ContractDayProvider,
    ContractObservationProvider,
    ExecutionCostProvider,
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
        ExecutionCostProvider,
        IndexBarProvider,
        IndexConstituentsProvider,
        IndexDailyBarsProvider,
        MemberPositionsProvider,
    )
}


def legacy_registration(provider_id):
    """Bind existing pinned-layout decoders to DAL's read-only legacy adapter SPI."""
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
