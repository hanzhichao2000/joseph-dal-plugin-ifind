"""Validated execution-cost rows and the standard DAL row-provider factory."""

import hashlib
import json
from datetime import date
from typing import Annotated, Literal, Self

from joseph_dal.capability_ids import EXECUTION_COSTS as CAPABILITY
from joseph_dal.contract_binding import current_contract_binding
from joseph_dal.coverage import CoverageCell
from joseph_dal.row_provider import RowProviderFactory, RowProviderSpec
from joseph_dal.schemas import EXECUTION_COSTS as EXECUTION_COSTS_SCHEMA
from pydantic import AwareDatetime, Field, model_validator

from .contract_day import (
    _normalized_symbol,
    contract_product,
    preopen_availability,
    vendor_contract_from_binding,
)
from .model import AUTH, ContractCode, Number, _Payload

Nonnegative = Annotated[Number, Field(ge=0)]
Positive = Annotated[Number, Field(gt=0)]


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


def _encode_identity(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _canonical_plan(contracts_by_day):
    if contracts_by_day is None:
        return None
    if not isinstance(contracts_by_day, dict):
        raise TypeError("contracts_by_day must map ISO dates to contract lists")
    if not contracts_by_day:
        return {}
    plan = {}
    for text, codes in contracts_by_day.items():
        if not isinstance(text, str):
            raise TypeError("contracts_by_day keys must be ISO dates")
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise TypeError("contracts_by_day keys must be ISO dates") from None
        if day.isoformat() != text:
            raise ValueError("contracts_by_day keys must be canonical ISO dates")
        if (
            not isinstance(codes, (list, tuple))
            or not codes
            or any(not isinstance(code, str) for code in codes)
            or len(set(codes)) != len(codes)
        ):
            raise ValueError("contracts_by_day requires unique contracts per ISO date")
        for code in codes:
            if not code.endswith(".CFE"):
                raise ValueError("execution costs require physical CFFEX futures contracts")
            contract_product(code)
        plan[day] = tuple(sorted(codes))
    return plan


def _plan_identity(plan):
    if plan is None:
        return None
    return {day.isoformat(): list(codes) for day, codes in sorted(plan.items())}


def _source_identity(plan, historical_database):
    identity = {
        "contracts_by_day": _plan_identity(plan),
        "historical_database": historical_database,
    }
    return "ifind-execution-costs:" + hashlib.sha256(_encode_identity(identity)).hexdigest()


def _create(*, credentials, contracts_by_day=None, historical_database=False):
    if type(historical_database) is not bool:
        raise ValueError("historical_database must be a bool")
    plan = _canonical_plan(contracts_by_day)
    source = _source_identity(plan, historical_database)
    state = {}

    def resolve_token():
        if "token" not in state:
            resolved = credentials()
            state["auth_source"] = resolved.auth_source.as_dict()
            state["token"] = resolved.field("refresh_token")
        return state["token"]

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return ()
        binding = current_contract_binding()
        if not plan and binding is None:
            raise ValueError("ifind_execution_costs is unconfigured: set contracts_by_day")
        resolved = {}
        for cell in cells:
            if cell.capability_id != CAPABILITY or cell.day is None or cell.symbol is not None:
                raise ValueError("unconfigured execution-cost demand")
            bound = binding.for_cell(cell) if binding is not None else None
            if bound is not None:
                vendors = tuple(vendor_contract_from_binding(code) for code in bound)
                for code, vendor in zip(bound, vendors, strict=True):
                    if not vendor.endswith(".CFE"):
                        raise ValueError(
                            f"bound contract {code!r} cannot be mapped to a CFFEX vendor code"
                        )
                resolved[cell.day] = vendors
            elif plan and cell.day in plan:
                resolved[cell.day] = plan[cell.day]
            else:
                raise ValueError("unconfigured execution-cost demand")
        from .client import IfindClient
        from .row_fetch import fetch_execution_costs

        client = IfindClient(resolve_token())
        return fetch_execution_costs(
            cells,
            client=client,
            contracts_by_day=resolved,
            historical_database=historical_database,
        )

    return RowProviderSpec(
        provider_id="ifind_execution_costs",
        capability_id=CAPABILITY,
        fields=EXECUTION_COSTS_SCHEMA.fields,
        pit_fields=EXECUTION_COSTS_SCHEMA.pit_fields,
        cell_key=lambda row: CoverageCell(CAPABILITY, row["day"], None),
        source_identity=source,
        fetch=fetch,
        transports=("live", "file"),
        auth_source=lambda: state.get("auth_source"),
    )


factory = RowProviderFactory(
    "ifind_execution_costs", CAPABILITY, _create, credential_declaration=AUTH
)
