"""Validated execution-cost samples and row acquisition."""

import hashlib
import json
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, Self

from joseph_api import RevisionRecord, RevisionWindow
from joseph_dal.coverage import CoverageCell
from joseph_dal.republication import revision_identity
from joseph_dal.row_provider import RowProviderFactory, RowProviderSpec
from joseph_dal.schemas import EXECUTION_COSTS
from joseph_dal.verify import AdmittedRevision, admit_receipt_file
from pydantic import AwareDatetime, Field, model_validator

from .contract_day import _normalized_symbol, contract_product, preopen_availability
from .model import AUTH, ContractCode, Number, _Payload

CAPABILITY = "execution-costs"
SCHEMA = "1"
SOURCE = "ifind-execution-costs-window"
Nonnegative = Annotated[Number, Field(ge=0)]
Positive = Annotated[Number, Field(gt=0)]


def _encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


class ExecutionCostRow(_Payload):
    symbol: ContractCode
    trading_date: date
    known_at: AwareDatetime
    rate: Nonnegative
    fixed_per_lot: Nonnegative
    multiplier: Positive
    close_rate: Nonnegative
    close_today_rate: Nonnegative
    close_fixed_per_lot: Nonnegative
    close_today_fixed_per_lot: Nonnegative


class CostProvenance(_Payload):
    symbol: ContractCode
    trading_date: date
    observed_at: AwareDatetime
    availability_convention: Literal[
        "observed-clock", "effective-day-pre-open-not-real-time-arrival"
    ]
    raw_rate: Number
    raw_close_today_rate: Number
    raw_multiplier: Number
    raw_fixed_per_lot: Number | None
    raw_close_today_fixed_per_lot: Number | None
    rate_mapping: Literal["native/1000"]
    fixed_fee_mapping: Literal["native", "null-to-zero"]
    close_today_fixed_fee_mapping: Literal["native", "null-to-zero"]


class ExecutionCostSample(_Payload):
    rows: Annotated[tuple[ExecutionCostRow, ...], Field(min_length=1)]
    provenance: Annotated[tuple[CostProvenance, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_rows(self) -> Self:
        keys = [(row.symbol, row.trading_date, row.known_at) for row in self.rows]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate execution-cost row")
        provenance = {(item.symbol, item.trading_date): item for item in self.provenance}
        if len(provenance) != len(self.provenance) or provenance.keys() != {
            (row.symbol, row.trading_date) for row in self.rows
        }:
            raise ValueError("execution-cost provenance must match every row")
        for row in self.rows:
            item = provenance[(row.symbol, row.trading_date)]
            expected_clock = (
                item.observed_at
                if item.availability_convention == "observed-clock"
                else preopen_availability(row.trading_date)
            )
            if row.known_at != expected_clock:
                raise ValueError("execution-cost clock differs from its declared convention")
            if row.close_rate != row.rate or (
                row.rate,
                row.close_today_rate,
                row.multiplier,
            ) != (
                item.raw_rate / 1000,
                item.raw_close_today_rate / 1000,
                item.raw_multiplier,
            ):
                raise ValueError("execution-cost values differ from raw provenance")
            for raw, mapping, value in (
                (
                    item.raw_fixed_per_lot,
                    item.fixed_fee_mapping,
                    row.fixed_per_lot,
                ),
                (
                    item.raw_close_today_fixed_per_lot,
                    item.close_today_fixed_fee_mapping,
                    row.close_today_fixed_per_lot,
                ),
            ):
                if raw is None:
                    if mapping != "null-to-zero" or value != 0:
                        raise ValueError("invalid null fixed-fee normalization")
                elif mapping != "native" or value != raw:
                    raise ValueError("fixed fee differs from raw provenance")
            if row.close_fixed_per_lot != row.fixed_per_lot:
                raise ValueError("close fixed fee differs from open fixed-fee provenance")
            if (row.fixed_per_lot == 0 and row.rate == 0) or (
                row.close_today_fixed_per_lot == 0 and row.close_today_rate == 0
            ):
                raise ValueError("fixed fee and proportional rate cannot both be zero")
        return self


def daily_cost_rows(
    sources: Mapping[Path, RevisionRecord],
    *,
    trading_day: date,
    expected_products: set[str] | frozenset[str],
) -> RowProviderSpec:
    """Project pinned raw receipts into pre-open consumer rows for one day."""
    if not sources or not expected_products:
        raise ValueError("daily fees require pinned inputs and expected products")
    products = set()
    rows = {}
    lineage = []
    for root, pin in sources.items():
        if not isinstance(pin, RevisionRecord):
            raise TypeError("a trusted revision record is required for each source")
        raw = admit_receipt_file(root, "receipt.json", pin)
        sample = _read_daily_sample(raw, trading_day)
        evidence = {item.symbol: item.model_dump(mode="json") for item in sample.provenance}
        original = revision_identity(raw.record)
        for row in sample.rows:
            products.add(contract_product(row.symbol))
            if row.known_at > preopen_availability(trading_day):
                raise ValueError("execution costs unavailable at pre-open")
            symbol = _normalized_symbol(row.symbol)
            if symbol in rows:
                raise ValueError("duplicate consumer symbol for trading day")
            rows[symbol] = _cost_row(row, evidence[row.symbol], original)
        lineage.append(original)
    if products != expected_products:
        raise ValueError("execution-cost products differ from expected products")

    def fetch(cells):
        if cells != {CoverageCell(CAPABILITY, trading_day, None)}:
            raise ValueError("expected one matching cost day")
        return [rows[symbol] for symbol in sorted(rows)]

    return _spec(fetch, sorted(lineage, key=lambda r: r["record_digest"]), ("file",))


def _cost_row(row, evidence, original=None):
    data = row.model_dump(mode="json")
    provenance = {"acquisition": evidence}
    if original is not None:
        provenance["original"] = original
    data.update(
        day=row.trading_date,
        symbol=_normalized_symbol(row.symbol),
        timestamp=row.known_at,
        provenance=provenance,
    )
    return data


def _spec(fetch, identity, transports, *, auth_source=None):
    return RowProviderSpec(
        provider_id="ifind_execution_costs",
        capability_id=CAPABILITY,
        fields=EXECUTION_COSTS.fields,
        pit_fields=EXECUTION_COSTS.pit_fields,
        cell_key=lambda row: CoverageCell(CAPABILITY, row["day"], None),
        source_identity="ifind_execution_costs:" + hashlib.sha256(_encode(identity)).hexdigest(),
        fetch=fetch,
        transports=transports,
        auth_source=auth_source,
    )


def _create(*, credentials, contracts_by_day, historical_database=False):
    if (
        type(historical_database) is not bool
        or not isinstance(contracts_by_day, dict)
        or not contracts_by_day
    ):
        raise ValueError("expected contracts_by_day and boolean historical_database")
    plan = {}
    for text, codes in contracts_by_day.items():
        day = date.fromisoformat(text)
        if (
            day.isoformat() != text
            or not isinstance(codes, list)
            or not codes
            or len(set(codes)) != len(codes)
        ):
            raise ValueError("contracts_by_day requires unique contracts per ISO date")
        for code in codes:
            contract_product(code)
        plan[day] = tuple(sorted(codes))

    def fetch(cells):
        from .client import IfindClient
        from .row_fetch import fetch_execution_costs

        if not cells:
            return ()
        if any(
            cell.day not in plan or cell.capability_id != CAPABILITY or cell.symbol is not None
            for cell in cells
        ):
            raise ValueError("unconfigured execution-cost demand")
        client = IfindClient(credentials().field("refresh_token"))
        return fetch_execution_costs(
            cells, client=client, contracts_by_day=plan, historical_database=historical_database
        )

    return _spec(
        fetch,
        {
            "contracts": {day.isoformat(): codes for day, codes in plan.items()},
            "historical_database": historical_database,
        },
        ("live", "file"),
        auth_source=lambda: credentials().auth_source.as_dict(),
    )


factory = RowProviderFactory(
    "ifind_execution_costs", CAPABILITY, _create, credential_declaration=AUTH
)


def _read_daily_sample(raw: AdmittedRevision, trading_day: date) -> ExecutionCostSample:
    record = raw.record
    if (record.capability_id, record.schema_version, record.source) != (CAPABILITY, SCHEMA, SOURCE):
        raise ValueError("expected a raw execution-cost revision")
    if record.window != RevisionWindow(start=trading_day, end=trading_day):
        raise ValueError("execution-cost window differs from trading day")
    day = trading_day.isoformat()
    rows = raw.read_bytes("execution-costs.json")
    provenance = raw.read_bytes("acquisition-provenance.json")
    # Require the canonical raw publisher format. Duplicate JSON keys or divergent
    # daily rows must not become a different valid projection after decoding.
    if (
        raw.read_bytes(f"days/{day}.json") != rows
        or raw.read_bytes("coverage.json") != _encode({"days": [day]})
        or raw.read_bytes("publication.json") != _encode({"closed_through": day})
        or rows != _encode(json.loads(rows))
        or provenance != _encode(json.loads(provenance))
    ):
        raise ValueError("inconsistent daily fee payload or coverage")
    sample = ExecutionCostSample.model_validate_json(
        _encode({"rows": json.loads(rows), "provenance": json.loads(provenance)}), strict=True
    )
    if any(row.trading_date != trading_day for row in sample.rows):
        raise ValueError("execution-cost row differs from trading day")
    return sample
