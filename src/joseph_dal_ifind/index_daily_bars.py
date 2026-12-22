"""File-only daily iFinD index observations; historical availability is unknown."""

from joseph_dal import CapabilityDeclaration, locate
from joseph_dal.coverage import Coverage, CoverageCell
from joseph_dal.streaming import open_stream

from .stock_bars import _sample

CAPABILITY = "spot-bar"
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

    @classmethod
    def _sample(cls, revision):
        return _sample(
            revision,
            capability=cls.capability_id,
            source=cls.source,
            schema=cls.schema_version,
            fields=FIELDS,
        )

    @classmethod
    def compatible(cls, revision):
        r = revision.record
        return (r.capability_id, r.source, r.schema_version) == (
            cls.capability_id,
            cls.source,
            cls.schema_version,
        )

    @classmethod
    def coverage(cls, revision):
        symbol, dates, _, table = cls._sample(revision)
        return Coverage(
            cls.source,
            cls.schema_version,
            frozenset(
                CoverageCell(cls.capability_id, day, symbol)
                for i, day in enumerate(dates)
                if all(table[field][i] is not None for field in FIELDS)
            ),
            True,
        )

    @classmethod
    def iter_events(cls, revision, capability):
        if capability != cls.capability_id:
            raise ValueError("unsupported capability")
        symbol, dates, acquired, table = cls._sample(revision)
        for i, day in enumerate(dates):
            if any(table[field][i] is None for field in FIELDS):
                continue
            availability = {
                field: acquired.isoformat() for field in FIELDS if table[field][i] is not None
            }
            row = {name: table[name][i] for name in FIELDS}
            row.update(
                {
                    "symbol": symbol,
                    "date": day.isoformat(),
                    "source": cls.source,
                    "price_basis": "ifind-CPS-1",
                    "known_at": None,
                    "availability": availability,
                    "asset_type": "INDEX",
                    "tradable": False,
                }
            )
            yield CoverageCell(cls.capability_id, day, symbol), acquired, row

    def export(self, capability, window, out_dir):
        raise NotImplementedError("published-only provider")


def open_index_daily_stream(revisions):
    ordered = sorted(revisions, key=lambda item: _index_sample(item.revision)[2])
    return open_stream(ordered, CAPABILITY, IndexDailyBarsProvider())


DAL_PROVIDERS = {IndexDailyBarsProvider.provider_id: IndexDailyBarsProvider}
