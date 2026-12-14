"""File-only iFinD daily stock observations from pinned private revisions."""

import json
import math
import re
from datetime import UTC, date, datetime, timedelta

from joseph_dal import CapabilityDeclaration, locate
from joseph_dal.coverage import Coverage, CoverageCell
from joseph_dal.streaming import open_stream

CAPABILITY = "daily_bars"
SOURCE = "ifind-stock-daily"
SCHEMA = "ifind-stock-daily-1"
FIELDS = ("preClose", "open", "high", "low", "close", "volume", "amount")
_SYMBOL = re.compile(r"\d{6}\.(?:SH|SZ|BJ)\Z")


def _sample(revision):
    record = revision.record
    if (record.capability_id, record.source, record.schema_version) != (CAPABILITY, SOURCE, SCHEMA):
        raise ValueError("incompatible iFinD stock revision")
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
        ):
            raise ValueError
        for field in FIELDS:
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

    @staticmethod
    def compatible(revision):
        record = revision.record
        return (record.capability_id, record.source, record.schema_version) == (
            CAPABILITY,
            SOURCE,
            SCHEMA,
        )

    @staticmethod
    def closed_week_before_for_revision(revision):
        if revision.record.window is None:
            raise ValueError("stock revision has no window")
        return revision.record.window.end + timedelta(days=1)

    @staticmethod
    def coverage(revision):
        symbol, dates, _, table = _sample(revision)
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
        symbol, dates, acquired, table = _sample(revision)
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


def open_stock_bars_stream(revisions):
    """Open a chronological stream even when preflight revisions arrive out of order."""
    ordered = sorted(revisions, key=lambda item: _sample(item.revision)[2])
    return open_stream(ordered, CAPABILITY, StockBarsProvider())


DAL_PROVIDERS = {StockBarsProvider.provider_id: StockBarsProvider}
