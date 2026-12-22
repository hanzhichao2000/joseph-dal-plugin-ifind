"""File-only iFinD commodity daily archive providers.

DAL owns independent expected-record admission, source/digest/capability/schema
verification and read-only legacy adapter translation. The callbacks here validate
archive coverage, per-day layout, turnover lineage and visibility clocks before
events are yielded. They never write revisions or receive a consumer cutoff;
consumer admission applies cutoff and late-clock rules.
"""

import json
import math
import os
import re
from datetime import date
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from joseph_api import RevisionRecord
from joseph_dal.coverage import CoverageCell
from joseph_dal.verify import admit_receipt_file

from .pinned import _calendar, _calendar_coverage, _clock, _coverage, _register

_RESEARCH_DAY_ROOT = "IFIND_RESEARCH_DAY_ROOT"
_RESEARCH_DAY_CAPABILITY = "research-futures-day"
_DAY_PATH = re.compile(r"day/(\d{4}-\d{2}-\d{2})\.json")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CONTRACT_DAY_FIELDS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "open_interest",
    "settle",
    "listing_date",
    "maturity_date",
    "multiplier",
    "margin_rate",
)
_CATALOG_FIELDS = ("symbol", "product", "listing_date", "maturity_date")
_COST_FIELDS = (
    "symbol",
    "trading_date",
    "known_at",
    "rate",
    "fixed_per_lot",
    "multiplier",
    "close_rate",
    "close_today_rate",
    "close_fixed_per_lot",
    "close_today_fixed_per_lot",
)
_COST_NUMBERS = (
    "rate",
    "fixed_per_lot",
    "multiplier",
    "close_rate",
    "close_today_rate",
    "close_fixed_per_lot",
    "close_today_fixed_per_lot",
)
_COST_FEE_FIELDS = (
    "rate",
    "fixed_per_lot",
    "close_rate",
    "close_today_rate",
    "close_fixed_per_lot",
    "close_today_fixed_per_lot",
)


def _json(raw, label):
    try:
        return json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid archive {label}") from exc


def _archive_clock(raw, label):
    try:
        return _clock(raw)
    except ValueError as exc:
        raise ValueError(f"invalid archive {label}: {exc}") from exc


def _copy_row(row):
    result = dict(row)
    if isinstance(row.get("availability"), dict):
        result["availability"] = dict(row["availability"])
    if isinstance(row.get("field_known_at"), dict):
        result["field_known_at"] = dict(row["field_known_at"])
    return result


def _research_day_root():
    raw = os.environ.get(_RESEARCH_DAY_ROOT)
    if not raw:
        raise ValueError(f"{_RESEARCH_DAY_ROOT} is required to verify turnover lineage")
    try:
        root = Path(raw).resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"{_RESEARCH_DAY_ROOT} is unavailable") from exc
    if not root.is_dir():
        raise ValueError(f"{_RESEARCH_DAY_ROOT} is not a directory")
    return root


@lru_cache(maxsize=8)
def _daily_source(root, digest, revision_id, content_digest, schema_version):
    root = Path(root)
    try:
        raw = (root / "receipt.json").read_bytes()
    except OSError as exc:
        raise ValueError("daily source receipt is unavailable") from exc
    if sha256(raw).hexdigest() != digest:
        raise ValueError("daily source receipt mismatch")
    try:
        record = RevisionRecord.model_validate_json(raw, strict=True)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"daily source receipt is invalid: {exc}") from exc
    if record.capability_id != _RESEARCH_DAY_CAPABILITY:
        raise ValueError("wrong daily source")
    if (record.revision_id, record.content_digest, record.schema_version) != (
        revision_id,
        content_digest,
        schema_version,
    ):
        raise ValueError("daily source lineage identity mismatch")
    return admit_receipt_file(root, "receipt.json", pin=record)


def _research_lineage(rev):
    payload = _json(rev.read_bytes("lineage.json"), "lineage")
    if type(payload) is not dict or type(payload.get("derived_from")) is not list:
        raise ValueError("invalid archive lineage")
    matches = [
        item
        for item in payload["derived_from"]
        if isinstance(item, dict) and item.get("capability") == _RESEARCH_DAY_CAPABILITY
    ]
    if len(matches) != 1:
        raise ValueError(
            "archive requires one receipt-digest-anchored research-futures-day lineage"
        )
    entry = matches[0]
    required = ("capability", "receipt_sha256", "revision_id", "content_digest", "schema_version")
    if any(type(entry.get(name)) is not str or not entry[name] for name in required):
        raise ValueError("invalid research-futures-day lineage entry")
    if _SHA256.fullmatch(entry["receipt_sha256"]) is None:
        raise ValueError("invalid research-futures-day receipt digest")
    return entry


def _amounts(rev, day):
    entry = _research_lineage(rev)
    source = _daily_source(
        _research_day_root(),
        entry["receipt_sha256"],
        entry["revision_id"],
        entry["content_digest"],
        entry["schema_version"],
    )
    raw = source.read_bytes(f"day/{day.isoformat()}.json")
    groups = _json(raw, f"turnover day {day.isoformat()}")
    if type(groups) is not list:
        raise ValueError("invalid turnover source day")
    bars = {}
    for group in groups:
        if type(group) is not dict or type(group.get("bars")) is not list:
            raise ValueError("invalid turnover source group")
        if "day" in group and group["day"] != day.isoformat():
            raise ValueError(f"turnover source wrong day in {day.isoformat()}")
        for bar in group["bars"]:
            if type(bar) is not dict:
                raise ValueError("invalid turnover source bar")
            symbol = bar.get("symbol")
            digest = bar.get("source_digest")
            if type(symbol) is not str or not symbol or type(digest) is not str or not digest:
                raise ValueError("invalid turnover source bar identity")
            if bar.get("day") != day.isoformat():
                raise ValueError(f"turnover source wrong day in {day.isoformat()}")
            _archive_clock(bar.get("known_at"), "turnover source clock")
            amount = bar.get("amount")
            if type(amount) is bool or not isinstance(amount, (int, float)):
                raise ValueError("invalid turnover source amount")
            if not math.isfinite(amount):
                raise ValueError("invalid turnover source amount")
            key = (symbol, digest)
            if key in bars:
                raise ValueError("duplicate turnover source row")
            bars[key] = bar
    return bars


def _parse_index(rev, raw):
    capability = rev.record.capability_id
    payload = _json(raw, "index")
    if type(payload) is not dict or type(payload.get("cells")) is not list:
        raise ValueError("invalid archive index")
    cells = []
    for item in payload["cells"]:
        if not isinstance(item, (list, tuple)) or len(item) != 2 or type(item[0]) is not str:
            raise ValueError("invalid archive index cell")
        try:
            day = date.fromisoformat(item[0])
        except ValueError as exc:
            raise ValueError("invalid archive index cell day") from exc
        if day.isoformat() != item[0]:
            raise ValueError("invalid archive index cell day")
        product = item[1]
        if capability == "execution-costs":
            if product is not None:
                raise ValueError("invalid archive index cell")
        elif type(product) is not str or not product:
            raise ValueError("invalid archive index cell")
        cells.append(CoverageCell(capability, day, product))
    return cells


def _day_paths(rev):
    paths = {}
    for entry in rev.record.files:
        path = entry.path
        if not path.startswith("day/"):
            continue
        match = _DAY_PATH.fullmatch(path)
        if match is None:
            raise ValueError(f"invalid archive day file path {path!r}")
        try:
            day = date.fromisoformat(match.group(1))
        except ValueError as exc:
            raise ValueError(f"invalid archive day file path {path!r}") from exc
        if day.isoformat() != match.group(1) or day in paths:
            raise ValueError(f"invalid archive day file path {path!r}")
        paths[day] = path
    return paths


def _validate_contract_day_rows(rev, day, rows, expected_products):
    if type(rows) is not list:
        raise ValueError("invalid archive day layout")
    actual_products = set()
    seen_symbols = set()
    seen_raw = set()
    for row in rows:
        if type(row) is not dict:
            raise ValueError("invalid archive contract-day row")
        if row.get("day") != day.isoformat():
            raise ValueError(f"wrong archive day in {day.isoformat()}: {row.get('day')!r}")
        product = row.get("product")
        if type(product) is not str or not product:
            raise ValueError("invalid archive contract-day product")
        if product not in expected_products:
            raise ValueError(f"missing archive index cell for {day.isoformat()} {product}")
        if "subject" in row and row["subject"] != product:
            raise ValueError("wrong archive contract-day subject")
        actual_products.add(product)
        symbol = row.get("symbol")
        if type(symbol) is not str or not symbol:
            raise ValueError("invalid archive contract-day symbol")
        raw_symbol = row.get("raw_symbol")
        if raw_symbol is not None and (type(raw_symbol) is not str or not raw_symbol):
            raise ValueError("invalid archive raw symbol")
        source_digest = row.get("source_digest")
        if source_digest is not None and (type(source_digest) is not str or not source_digest):
            raise ValueError("invalid archive source digest")
        key = (day, symbol)
        if key in seen_symbols:
            raise ValueError(f"duplicate archive row {day.isoformat()} {symbol}")
        seen_symbols.add(key)
        if raw_symbol is not None:
            raw_key = (day, raw_symbol)
            if raw_key in seen_raw:
                raise ValueError(f"duplicate archive raw symbol {day.isoformat()} {raw_symbol}")
            seen_raw.add(raw_key)
        amount = row.get("amount")
        if amount is not None:
            if type(amount) is bool or not isinstance(amount, (int, float)):
                raise ValueError("invalid archive turnover amount")
            if not math.isfinite(amount):
                raise ValueError("invalid archive turnover amount")
            if (
                type(raw_symbol) is not str
                or not raw_symbol
                or type(source_digest) is not str
                or not source_digest
            ):
                raise ValueError("missing archive turnover lineage fields")
        known = _archive_clock(row.get("known_at"), "observation clock")
        availability = row.get("availability")
        if type(availability) is not dict:
            raise ValueError("missing archive availability clocks")
        data_fields = set(_CONTRACT_DAY_FIELDS) & set(row)
        allowed = data_fields | ({"amount", "raw_symbol"} & set(row))
        for name, value in availability.items():
            if type(name) is not str or not name:
                raise ValueError("invalid archive clock field name")
            if name not in allowed:
                raise ValueError(f"unknown archive availability clock {name!r}")
            field_value = row.get(name)
            if value is None:
                if field_value is not None:
                    raise ValueError(f"missing archive clock for {name}")
                continue
            if field_value is None:
                raise ValueError(f"inconsistent archive clock for missing field {name}")
            clock = _archive_clock(value, f"clock for {name}")
            if clock > known:
                raise ValueError(f"inconsistent archive clock for {name}")
        for name in data_fields:
            if row.get(name) is not None and (
                name not in availability or availability[name] is None
            ):
                raise ValueError(f"missing archive field clock for {name}")
        if "timestamp" in row:
            stamp = _archive_clock(row["timestamp"], "timestamp clock")
            if stamp != known:
                raise ValueError("inconsistent archive timestamp clock")
    if actual_products != expected_products:
        missing = sorted(expected_products - actual_products)
        raise ValueError(f"missing archive day cell for {day.isoformat()}: {missing}")


def _validate_catalog_rows(rev, day, rows, expected_products):
    if type(rows) is not list:
        raise ValueError("invalid archive catalog day layout")
    actual_products = set()
    seen = set()
    for row in rows:
        if type(row) is not dict:
            raise ValueError("invalid archive catalog row")
        if row.get("day") != day.isoformat():
            raise ValueError(f"wrong archive day in {day.isoformat()}: {row.get('day')!r}")
        product = row.get("product")
        if type(product) is not str or not product:
            raise ValueError("invalid archive catalog product")
        if product not in expected_products:
            raise ValueError(f"missing archive index cell for {day.isoformat()} {product}")
        actual_products.add(product)
        symbol = row.get("symbol")
        if type(symbol) is not str or not symbol:
            raise ValueError("invalid archive catalog symbol")
        if any(name not in row for name in _CATALOG_FIELDS):
            raise ValueError("incomplete archive catalog row")
        try:
            listing = date.fromisoformat(row["listing_date"])
            maturity = date.fromisoformat(row["maturity_date"])
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid archive catalog dates") from exc
        if listing > maturity:
            raise ValueError("invalid archive catalog dates")
        known = _archive_clock(row.get("known_at"), "catalog clock")
        if "timestamp" in row:
            stamp = _archive_clock(row["timestamp"], "catalog timestamp clock")
            if stamp != known:
                raise ValueError("inconsistent archive catalog timestamp clock")
        if "subject" in row and row["subject"] != product:
            raise ValueError("wrong archive catalog row subject")
        if "field_known_at" in row:
            clocks = row["field_known_at"]
            if type(clocks) is not dict or set(clocks) != set(_CATALOG_FIELDS):
                raise ValueError("incomplete archive catalog field clocks")
            parsed = []
            for name, value in clocks.items():
                if type(name) is not str or not name:
                    raise ValueError("invalid archive catalog field clock name")
                parsed.append(_archive_clock(value, f"catalog field clock for {name}"))
            if known != max(parsed):
                raise ValueError("inconsistent archive catalog field clocks")
        key = (day, symbol)
        if key in seen:
            raise ValueError(f"duplicate archive catalog row {day.isoformat()} {symbol}")
        seen.add(key)
    if actual_products != expected_products:
        missing = sorted(expected_products - actual_products)
        raise ValueError(f"missing archive day cell for {day.isoformat()}: {missing}")


@lru_cache(maxsize=4)
def _validated_daily_cells(rev, raw):
    capability = rev.record.capability_id
    if capability not in ("contract-day", "contract-catalog"):
        raise ValueError(f"unsupported archive capability {capability!r}")
    cells = _coverage(rev, _parse_index(rev, raw)).cells
    day_paths = _day_paths(rev)
    indexed_days = {cell.day for cell in cells}
    expected_products = {
        day: {cell.symbol for cell in cells if cell.day == day} for day in indexed_days
    }
    missing_days = sorted(indexed_days - set(day_paths))
    if missing_days:
        raise ValueError(f"missing archive day file for {missing_days[0].isoformat()}")
    extra_days = sorted(set(day_paths) - indexed_days)
    if extra_days:
        raise ValueError(f"missing archive index cell for day {extra_days[0].isoformat()}")
    for day in sorted(indexed_days):
        rows = _json(rev.read_bytes(day_paths[day]), f"day {day.isoformat()}")
        if capability == "contract-day":
            _validate_contract_day_rows(rev, day, rows, expected_products[day])
        else:
            _validate_catalog_rows(rev, day, rows, expected_products[day])
    return cells


def _validate_cost_rows(rev, cells, raw):
    rows = _json(raw, "execution-costs")
    if type(rows) is not list:
        raise ValueError("invalid archive execution cost rows")
    expected_days = {cell.day for cell in cells}
    actual_days = set()
    seen = set()
    for row in rows:
        if type(row) is not dict:
            raise ValueError("invalid archive execution cost row")
        trading = row.get("trading_date")
        if type(trading) is not str:
            raise ValueError("missing archive execution cost day")
        try:
            day = date.fromisoformat(trading)
        except ValueError as exc:
            raise ValueError("invalid archive execution cost day") from exc
        if day.isoformat() != trading:
            raise ValueError("invalid archive execution cost day")
        if day not in expected_days:
            raise ValueError(f"missing archive index cell for execution cost day {trading}")
        actual_days.add(day)
        missing = [name for name in _COST_FIELDS if name not in row]
        if missing:
            raise ValueError(f"incomplete archive execution cost row: missing {missing[0]}")
        symbol = row["symbol"]
        if type(symbol) is not str or not symbol:
            raise ValueError("invalid archive execution cost symbol")
        _archive_clock(row["known_at"], "execution cost clock")
        for name in _COST_NUMBERS:
            value = row[name]
            if type(value) is bool or not isinstance(value, (int, float)):
                raise ValueError(f"invalid archive execution cost field {name}")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"invalid archive execution cost field {name}")
        if row["multiplier"] <= 0:
            raise ValueError("invalid archive execution cost multiplier")
        for name in _COST_FEE_FIELDS:
            if row[name] != 0:
                raise ValueError(f"archive zero-cost model cannot carry nonzero {name}")
        key = (day, symbol)
        if key in seen:
            raise ValueError(f"duplicate archive execution cost row {trading} {symbol}")
        seen.add(key)
    if actual_days != expected_days:
        missing_days = sorted(expected_days - actual_days)
        if missing_days:
            raise ValueError(
                f"missing archive day cell for execution cost day {missing_days[0].isoformat()}"
            )
    return rows


@lru_cache(maxsize=4)
def _validated_cost_cells(rev, raw):
    cells = _coverage(rev, _parse_index(rev, raw)).cells
    _validate_cost_rows(rev, cells, rev.read_bytes("execution-costs.json"))
    return cells


def _index(rev):
    capability = rev.record.capability_id
    raw = rev.read_bytes("index.json")
    if capability == "execution-costs":
        cells = _validated_cost_cells(rev, raw)
    else:
        cells = _validated_daily_cells(rev, raw)
    return _coverage(rev, cells)


def _events(rev, cells):
    capability = rev.record.capability_id
    if capability not in ("contract-day", "contract-catalog"):
        raise ValueError(f"unsupported archive capability {capability!r}")
    covered = _index(rev).cells
    requested = frozenset(cells)
    if any(cell.capability_id != capability for cell in requested) or not requested <= covered:
        raise ValueError("uncovered archive cells")
    day_paths = _day_paths(rev)
    events = []
    for day in sorted({cell.day for cell in requested}):
        rows = _json(rev.read_bytes(day_paths[day]), f"day {day.isoformat()}")
        expected_products = {cell.symbol for cell in covered if cell.day == day}
        if capability == "contract-day":
            _validate_contract_day_rows(rev, day, rows, expected_products)
            amounts = (
                _amounts(rev, day) if any(row.get("amount") is not None for row in rows) else {}
            )
            for row in rows:
                if row.get("amount") is None:
                    continue
                key = (row.get("raw_symbol"), row.get("source_digest"))
                bar = amounts.get(key)
                if bar is None:
                    raise ValueError(
                        f"missing turnover source row for {day.isoformat()} {key[0]!r}"
                    )
                for name in ("day", "amount", "known_at"):
                    if row.get(name) != bar.get(name):
                        raise ValueError(
                            f"turnover source mismatch for {name} on {day.isoformat()}"
                        )
            for row in rows:
                cell = CoverageCell(capability, day, row["product"])
                if cell not in requested:
                    continue
                out = _copy_row(row)
                if row.get("amount") is not None:
                    bar = amounts[(row["raw_symbol"], row["source_digest"])]
                    stamp = bar["known_at"]
                    out["availability"]["amount"] = stamp
                    out["availability"]["raw_symbol"] = stamp
                out.setdefault("timestamp", row["known_at"])
                out.setdefault("subject", row["product"])
                events.append((_clock(row["known_at"]), cell, out))
        else:
            _validate_catalog_rows(rev, day, rows, expected_products)
            for row in rows:
                cell = CoverageCell(capability, day, row["product"])
                if cell not in requested:
                    continue
                out = _copy_row(row)
                out.setdefault("timestamp", row["known_at"])
                out.setdefault("subject", row["product"])
                events.append((_clock(row["known_at"]), cell, out))
    events.sort(key=lambda item: item[0])
    for clock, cell, row in events:
        yield cell, clock, row


def _dated_events(rev, cells):
    capability = rev.record.capability_id
    requested = frozenset(cells)
    if capability == "trading_calendar":
        covered = _calendar_coverage(rev).cells
        if any(cell.capability_id != capability for cell in requested) or not requested <= covered:
            raise ValueError("uncovered archive calendar cells")
        events = []
        for row in _calendar(rev):
            day = date.fromisoformat(row["day"])
            cell = CoverageCell(capability, day, None)
            if cell in requested:
                events.append((_clock(row["known_at"]), cell, _copy_row(row)))
        events.sort(key=lambda item: item[0])
        for clock, cell, row in events:
            yield cell, clock, row
        return
    if capability != "execution-costs":
        raise ValueError(f"unsupported archive capability {capability!r}")
    covered = _index(rev).cells
    if any(cell.capability_id != capability for cell in requested) or not requested <= covered:
        raise ValueError("uncovered archive execution cost cells")
    rows = _validate_cost_rows(rev, covered, rev.read_bytes("execution-costs.json"))
    events = []
    for row in rows:
        day = date.fromisoformat(row["trading_date"])
        cell = CoverageCell(capability, day, None)
        if cell in requested:
            events.append((_clock(row["known_at"]), cell, _copy_row(row)))
    events.sort(key=lambda item: item[0])
    for clock, cell, row in events:
        yield cell, clock, row


# Keep the original archive IDs. The cost schedule is an explicit zero-fee research model.
DAL_PROVIDERS = {
    name: _register(name, source, schema, capability, coverage, decode, None)
    for name, source, schema, capability, coverage, decode in (
        (
            "ifind_archive_day",
            "huatai_native",
            "huatai-native-contract-day-1",
            "contract-day",
            _index,
            _events,
        ),
        (
            "ifind_archive_catalog",
            "huatai_native",
            "huatai-native-contract-catalog-1",
            "contract-catalog",
            _index,
            _events,
        ),
        (
            "ifind_archive_calendar",
            "huatai_research_calendar",
            "huatai-research-calendar-1",
            "trading_calendar",
            _calendar_coverage,
            _dated_events,
        ),
        (
            "ifind_archive_zero_cost_model",
            "huatai_zero_cost_model",
            "1",
            "execution-costs",
            _index,
            _dated_events,
        ),
    )
}

# Entry points resolve these exact provider objects.
ifind_archive_day = DAL_PROVIDERS["ifind_archive_day"]
ifind_archive_catalog = DAL_PROVIDERS["ifind_archive_catalog"]
ifind_archive_calendar = DAL_PROVIDERS["ifind_archive_calendar"]
ifind_archive_zero_cost_model = DAL_PROVIDERS["ifind_archive_zero_cost_model"]
