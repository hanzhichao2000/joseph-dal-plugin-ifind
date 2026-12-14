"""File-only daily iFinD index observations; historical availability is unknown."""

from joseph_dal import CapabilityDeclaration, locate
from joseph_dal.coverage import Coverage, CoverageCell
from joseph_dal.streaming import open_stream

from .stock_bars import _sample

CAPABILITY = "index_bars"
SOURCE = "ifind-index-daily"
SCHEMA = "ifind-index-daily-1"
FIELDS = ("open", "high", "low", "close", "volume", "amount")


def _index_sample(revision):
    return _sample(revision, capability=CAPABILITY, source=SOURCE, schema=SCHEMA, fields=FIELDS)


class IndexDailyBarsProvider:
    provider_id = "ifind_index_daily_bars"
    source = SOURCE
    schema_version = SCHEMA
    capability_id = CAPABILITY
    transports = ("file",)
    read_policy = "strict_local"
    on_gap = "reject"
    published_only = True
    replay_policy = "never_replay_dispatched"
    capabilities = (
        CapabilityDeclaration(
            capability_id=CAPABILITY, source=SOURCE, schema_version=SCHEMA, history_mode="by_date"
        ),
    )
    locate = staticmethod(locate)

    @staticmethod
    def compatible(revision):
        r = revision.record
        return (r.capability_id, r.source, r.schema_version) == (CAPABILITY, SOURCE, SCHEMA)

    @staticmethod
    def coverage(revision):
        symbol, dates, _, table = _index_sample(revision)
        return Coverage(
            SOURCE,
            SCHEMA,
            frozenset(
                CoverageCell(CAPABILITY, day, symbol)
                for i, day in enumerate(dates)
                if all(table[field][i] is not None for field in FIELDS)
            ),
            True,
        )

    @staticmethod
    def iter_events(revision, capability):
        if capability != CAPABILITY:
            raise ValueError("unsupported capability")
        symbol, dates, acquired, table = _index_sample(revision)
        for i, day in enumerate(dates):
            if any(table[field][i] is None for field in FIELDS):
                continue
            row = {name: table[name][i] for name in FIELDS}
            row.update(
                {
                    "symbol": symbol,
                    "date": day.isoformat(),
                    "source": SOURCE,
                    "price_basis": "ifind-CPS-1",
                    "known_at": None,
                }
            )
            yield CoverageCell(CAPABILITY, day, symbol), acquired, row

    def export(self, capability, window, out_dir):
        raise NotImplementedError("published-only provider")


def open_index_daily_stream(revisions):
    ordered = sorted(revisions, key=lambda item: _index_sample(item.revision)[2])
    return open_stream(ordered, CAPABILITY, IndexDailyBarsProvider())


DAL_PROVIDERS = {IndexDailyBarsProvider.provider_id: IndexDailyBarsProvider}
