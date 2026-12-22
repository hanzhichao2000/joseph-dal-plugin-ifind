"""Small offline fixtures for pinned historical-layout providers."""

import hashlib
import json
from datetime import date
from pathlib import Path

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def write_revision(
    destination,
    *,
    capability,
    schema_version,
    source,
    files,
    start,
    end,
    receipt_name="receipt.json",
):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    entries = []
    for path, data in sorted(files.items()):
        if not isinstance(data, bytes):
            data = encode(data)
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        entries.append(
            RevisionFile(path=path, size=len(data), digest=hashlib.sha256(data).hexdigest())
        )
    files_tuple = tuple(entries)
    digest = RevisionRecord.compute_content_digest(capability, schema_version, source, files_tuple)
    record = RevisionRecord(
        capability_id=capability,
        schema_version=schema_version,
        source=source,
        revision_id=digest,
        content_digest=digest,
        files=files_tuple,
        window=RevisionWindow(start=start, end=end),
    )
    (destination / receipt_name).write_text(record.to_json())
    return record


def calendar_files(
    days,
    *,
    rows=None,
    trading=None,
    known_at="2020-01-01T18:00:00+08:00",
    with_coverage=True,
    with_publication=True,
    observed_at="2026-12-20T00:00:00+00:00",
    convention="ifind-database-calendar-known-not-real-time-arrival",
    closed_through=None,
):
    days = [day if isinstance(day, date) else date.fromisoformat(day) for day in days]
    if rows is None:
        trading = set(days if trading is None else trading)
        rows = [
            {
                "day": day.isoformat(),
                "is_trading": day in trading,
                "subject": None,
                "timestamp": known_at,
                "known_at": known_at,
            }
            for day in days
        ]
    files = {"calendar.json": encode(rows)}
    if with_coverage:
        files["coverage.json"] = encode(
            {
                "start": days[0].isoformat(),
                "end": days[-1].isoformat(),
                "complete": True,
                "days": [day.isoformat() for day in days],
            }
        )
    if with_publication:
        files["publication.json"] = encode(
            {
                "closed_through": closed_through or days[-1].isoformat(),
                "venue": "CFFEX",
                "window": {"start": days[0].isoformat(), "end": days[-1].isoformat()},
                "observed_at": observed_at,
                "availability_convention": convention,
                "source": {
                    "system": "ifind",
                    "function": "get_trade_dates",
                    "observed_at": observed_at,
                    "summary": "offline fixture",
                    "response_digest": "0" * 64,
                },
            }
        )
    return files


def catalog_row(
    day,
    product,
    symbol,
    *,
    listing_date="2019-01-01",
    maturity_date="2020-12-18",
    known_at="2020-01-02T17:00:00+08:00",
    field_known_at=None,
):
    if field_known_at is None:
        field_known_at = dict.fromkeys(
            ("product", "symbol", "listing_date", "maturity_date"), known_at
        )
    return {
        "day": day,
        "subject": product,
        "product": product,
        "symbol": symbol,
        "listing_date": listing_date,
        "maturity_date": maturity_date,
        "known_at": known_at,
        "field_known_at": dict(field_known_at),
    }


def catalog_files(
    rows_by_day,
    completeness,
    *,
    observed_at="2026-12-20T00:00:00+00:00",
    convention="database-post-eod-not-real-time-arrival",
    closed_through=None,
    with_publication=True,
):
    days = sorted(rows_by_day)
    files = {
        "catalog.json": encode({"venue": "CFFEX", "products": [], "source": {"system": "ifind"}}),
        "coverage.json": encode({"completeness": completeness, "rule": "offline fixture"}),
    }
    for day, rows in rows_by_day.items():
        files[f"days/{day}.json"] = encode(rows)
    if with_publication:
        files["publication.json"] = encode(
            {
                "closed_through": closed_through or days[-1],
                "venue": "CFFEX",
                "window": {"start": days[0], "end": days[-1]},
                "observed_at": observed_at,
                "availability_convention": convention,
                "source": {
                    "system": "ifind",
                    "function": "basic_data_service",
                    "observed_at": observed_at,
                    "summary": "offline fixture",
                    "response_digest": "0" * 64,
                },
            }
        )
    return files


def study_files(cells, rows_by_day, *, extra=None):
    files = {"cells.json": encode(cells), "source.json": encode({"fixture": True})}
    for day, rows in rows_by_day.items():
        files[f"{day}.json"] = encode(rows)
    if extra:
        files.update(extra)
    return files


def bar_row(
    day,
    subject,
    symbol,
    stamp="2020-01-02T09:35:00+08:00",
    **changes,
):
    row = {
        "day": day,
        "subject": subject,
        "symbol": symbol,
        "timestamp": stamp,
        "known_at": stamp,
        "open": 10.0,
        "high": 11.0,
        "low": 9.0,
        "close": 10.5,
        "volume": 100.0,
    }
    row.update(changes)
    return row


def contract_day_row(
    day,
    product,
    symbol,
    stamp="2020-01-02T17:00:00+08:00",
    **changes,
):
    row = {
        "day": day,
        "subject": product,
        "product": product,
        "symbol": symbol,
        "timestamp": stamp,
        "known_at": stamp,
        "settle": 10.0,
        "availability": {"settle": stamp, "margin_rate": stamp},
    }
    row.update(changes)
    return row


def observation_row(day, symbol, value=10.0, clock="2020-01-02T17:00:00+08:00"):
    return {
        "symbol": symbol,
        "trading_date": day,
        "close": {"value": value, "known_at": clock},
        "open_interest": {"value": value + 1, "known_at": clock},
        "volume": {"value": value + 2, "known_at": clock},
    }


def cost_row(
    day,
    symbol="CFFEX.IF2001",
    stamp="2020-01-02T08:00:00+08:00",
):
    return {
        "symbol": symbol,
        "trading_date": day,
        "known_at": stamp,
        "rate": 0.000023,
        "fixed_per_lot": 0.0,
        "multiplier": 300.0,
        "close_rate": 0.000023,
        "close_today_rate": 0.00023,
        "close_fixed_per_lot": 0.0,
        "close_today_fixed_per_lot": 0.0,
    }
