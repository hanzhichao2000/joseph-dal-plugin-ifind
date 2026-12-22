"""Offline fixtures for retained commodity archive layouts."""

import hashlib
import json
from datetime import date
from pathlib import Path

from joseph_api import RevisionRecord
from pinned_fixtures import calendar_files, encode, write_revision

PRODUCT = "CZCE.AP"
PRODUCT_2 = "SHFE.rb"
SYMBOL = "CZCE.AP2203"
RAW_SYMBOL = "AP203.CZC"
SOURCE_DIGEST = "a" * 64
SOURCE_DIGEST_2 = "b" * 64
CONTRACT_FIELDS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "open_interest",
    "settle",
    "multiplier",
    "listing_date",
    "maturity_date",
    "margin_rate",
)


def iso(day):
    return day.isoformat() if isinstance(day, date) else day


def stamp(day):
    return f"{iso(day)}T17:00:00+08:00"


def contract_row(
    day,
    *,
    product=PRODUCT,
    symbol=SYMBOL,
    raw_symbol=RAW_SYMBOL,
    amount=17.37,
    source_digest=SOURCE_DIGEST,
    known_at=None,
    **changes,
):
    day = iso(day)
    if known_at is None:
        known_at = stamp(day)
    availability = {name: (None if name == "margin_rate" else known_at) for name in CONTRACT_FIELDS}
    row = {
        "day": day,
        "product": product,
        "symbol": symbol,
        "raw_symbol": raw_symbol,
        "source_digest": source_digest,
        "amount": amount,
        "known_at": known_at,
        "open": 10.0,
        "high": 11.0,
        "low": 9.0,
        "close": 10.5,
        "volume": 100.0,
        "open_interest": 200.0,
        "settle": 10.0,
        "multiplier": 10.0,
        "listing_date": "2021-03-15",
        "maturity_date": "2022-03-14",
        "margin_rate": None,
        "availability": availability,
        "provenance": {
            "close": {
                "endpoint": "cmd_history_quotation",
                "source_field": "close",
                "source_sha256": source_digest,
            }
        },
    }
    row.update(changes)
    return row


def catalog_row(
    day,
    *,
    product=PRODUCT,
    symbol=SYMBOL,
    known_at=None,
    listing_date="2021-03-15",
    maturity_date="2022-03-14",
    **changes,
):
    day = iso(day)
    row = {
        "day": day,
        "known_at": stamp(day) if known_at is None else known_at,
        "listing_date": listing_date,
        "maturity_date": maturity_date,
        "product": product,
        "symbol": symbol,
    }
    row.update(changes)
    return row


def cost_row(day, *, symbol=SYMBOL, known_at=None, multiplier=10.0, **changes):
    day = iso(day)
    row = {
        "symbol": symbol,
        "trading_date": day,
        "known_at": f"{day}T08:00:00+08:00" if known_at is None else known_at,
        "rate": 0.0,
        "fixed_per_lot": 0.0,
        "multiplier": multiplier,
        "close_rate": 0.0,
        "close_today_rate": 0.0,
        "close_fixed_per_lot": 0.0,
        "close_today_fixed_per_lot": 0.0,
    }
    row.update(changes)
    return row


def research_bar(
    day, *, symbol=RAW_SYMBOL, source_digest=SOURCE_DIGEST, amount=17.37, known_at=None
):
    day = iso(day)
    return {
        "day": day,
        "symbol": symbol,
        "source_digest": source_digest,
        "amount": amount,
        "known_at": stamp(day) if known_at is None else known_at,
        "open": 10.0,
        "high": 11.0,
        "low": 9.0,
        "close": 10.5,
        "volume": 100.0,
        "open_interest": 200.0,
    }


def write_research_day(
    tmp_path,
    name="research-day",
    *,
    days,
    bars_by_day=None,
    capability="research-futures-day",
    schema="research-futures-day-1",
    source="huatai_research_day",
):
    days = [iso(day) for day in days]
    if bars_by_day is None:
        bars_by_day = {day: [research_bar(day)] for day in days}
    bars_by_day = {iso(day): bars for day, bars in bars_by_day.items()}
    files = {"index.json": {"cells": []}, "provenance.json": {"fixture": True}}
    for day in days:
        groups = [
            {
                "day": day,
                "product": PRODUCT,
                "bars": list(bars_by_day.get(day, [])),
            }
        ]
        files[f"day/{day}.json"] = groups
        files["index.json"]["cells"].extend([[day, PRODUCT]])
    record = write_revision(
        tmp_path / name,
        capability=capability,
        schema_version=schema,
        source=source,
        files=files,
        start=date.fromisoformat(min(days)),
        end=date.fromisoformat(max(days)),
    )
    root = tmp_path / name
    receipt_sha = hashlib.sha256((root / "receipt.json").read_bytes()).hexdigest()
    entry = {
        "capability": record.capability_id,
        "schema_version": record.schema_version,
        "revision_id": record.revision_id,
        "content_digest": record.content_digest,
        "receipt_sha256": receipt_sha,
    }
    return root, record, entry


def daily_archive_files(rows_by_day, *, cells=None, lineage=None):
    files = {}
    if cells is None:
        cells = sorted(
            {(iso(day), row["product"]) for day, rows in rows_by_day.items() for row in rows}
        )
    files["index.json"] = {"cells": [[day, product] for day, product in cells]}
    files["lineage.json"] = (
        {"note": "offline fixture"} if lineage is None else {"derived_from": lineage}
    )
    for day, rows in rows_by_day.items():
        files[f"day/{iso(day)}.json"] = rows
    return files


def write_archive(
    tmp_path,
    name,
    files,
    *,
    capability,
    schema,
    source="huatai_native",
    start,
    end,
):
    destination = tmp_path / name
    record = write_revision(
        destination,
        capability=capability,
        schema_version=schema,
        source=source,
        files=files,
        start=start,
        end=end,
    )
    return destination, record


def write_catalog_archive(tmp_path, name, rows_by_day, *, cells=None, lineage=None, start, end):
    files = daily_archive_files(rows_by_day, cells=cells, lineage=lineage)
    return write_archive(
        tmp_path,
        name,
        files,
        capability="contract-catalog",
        schema="huatai-native-contract-catalog-1",
        start=start,
        end=end,
    )


def write_calendar_archive(tmp_path, name, days, *, start=None, end=None, **overrides):
    days = [iso(day) for day in days]
    if "trading" in overrides and overrides["trading"] is not None:
        overrides["trading"] = [
            day if isinstance(day, date) else date.fromisoformat(day)
            for day in overrides["trading"]
        ]
    files = calendar_files(days, with_coverage=False, with_publication=False, **overrides)
    files["provenance.json"] = {"fixture": True}
    dates = [date.fromisoformat(day) for day in days]
    return write_archive(
        tmp_path,
        name,
        files,
        capability="trading_calendar",
        schema="huatai-research-calendar-1",
        source="huatai_research_calendar",
        start=dates[0] if start is None else start,
        end=dates[-1] if end is None else end,
    )


def cost_archive_files(rows, *, cells=None):
    days = sorted({row["trading_date"] for row in rows})
    if cells is None:
        cells = [[day, None] for day in days]
    return {
        "index.json": {"cells": cells},
        "execution-costs.json": rows,
        "provenance.json": {
            "model": "user-authorized fixed zero BP and zero fixed fees; not supplier fees"
        },
    }


def write_cost_archive(tmp_path, name, rows, *, cells=None, start, end):
    return write_archive(
        tmp_path,
        name,
        cost_archive_files(rows, cells=cells),
        capability="execution-costs",
        schema="1",
        source="huatai_zero_cost_model",
        start=start,
        end=end,
    )


def snapshot_hashes(root):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def record_from_root(root):
    return RevisionRecord.model_validate_json((Path(root) / "receipt.json").read_bytes())


def decode(value):
    return json.loads(value)


def encoded(value):
    return encode(value)
