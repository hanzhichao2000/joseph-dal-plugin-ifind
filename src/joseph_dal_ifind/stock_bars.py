"""File-only iFinD daily stock observations from pinned private revisions."""

import json
import math
import re
from datetime import UTC, date, datetime, time, timedelta

from joseph_dal import CapabilityDeclaration, locate
from joseph_dal.coverage import Coverage, CoverageCell
from joseph_dal.streaming import open_stream

CAPABILITY = "spot-bar"
SOURCE = "ifind-stock-daily"
SCHEMA = "ifind-stock-daily-1"
FIELDS = ("preClose", "open", "high", "low", "close", "volume", "amount")
_SYMBOL = re.compile(r"\d{6}\.(?:SH|SZ|BJ)\Z")


def _sample(revision, *, capability=CAPABILITY, source=SOURCE, schema=SCHEMA, fields=FIELDS):
    record = revision.record
    if (record.capability_id, record.source, record.schema_version) != (capability, source, schema):
        raise ValueError("incompatible iFinD daily-bar revision")
    sample = json.loads(revision.read_bytes("data.json"))
    try:
        symbol = sample["symbol"]
        start, end = date.fromisoformat(sample["start"]), date.fromisoformat(sample["end"])
        acquired = datetime.fromisoformat(sample["acquired_at"])
        dates = [date.fromisoformat(day) for day in sample["dates"]]
        table = sample["table"]
        if (
            not isinstance(symbol, str)
            or not _SYMBOL.fullmatch(symbol)
            or sample["source"] != "ifind"
            or sample["endpoint"] != "cmd_history_quotation"
            or sample["known_at"] is not None
            or sample["functionpara"] != {"Interval": "D", "CPS": "1", "Fill": "Omit"}
            or acquired.utcoffset() != timedelta(0)
            or record.window is None
            or (record.window.start, record.window.end) != (start, end)
            or not dates
            or dates != sorted(set(dates))
            or any(not start <= day <= end for day in dates)
            or acquired < datetime.combine(max(dates), time(7), tzinfo=UTC)
        ):
            raise ValueError
        for field in fields:
            values = table[field]
            if not isinstance(values, list) or len(values) != len(dates):
                raise ValueError
            if any(
                value is not None and (type(value) not in (int, float) or not math.isfinite(value))
                for value in values
            ):
                raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid iFinD stock observation") from None
    return symbol, dates, acquired.astimezone(UTC), table


class StockBarsProvider:
    provider_id = "ifind_stock_bars"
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
        record = revision.record
        return (record.capability_id, record.source, record.schema_version) == (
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
            row = {name: table[name][i] for name in FIELDS}
            row.update(
                {
                    "symbol": symbol,
                    "date": day.isoformat(),
                    "source": cls.source,
                    "price_basis": "ifind-CPS-1",
                    "known_at": None,
                }
            )
            yield CoverageCell(cls.capability_id, day, symbol), acquired, row

    def export(self, capability, window, out_dir):
        raise NotImplementedError("published-only provider")


def open_stock_bars_stream(revisions):
    """Open a chronological stream even when preflight revisions arrive out of order."""
    ordered = sorted(revisions, key=lambda item: _sample(item.revision)[2])
    return open_stream(ordered, CAPABILITY, StockBarsProvider())


DAL_PROVIDERS = {StockBarsProvider.provider_id: StockBarsProvider}
