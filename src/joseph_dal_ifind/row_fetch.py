"""Row fetches under development; legacy readers remain the compatibility surface."""

import math

from joseph_dal.schemas import (
    AMOUNT_ESTIMATOR_ID,
    AMOUNT_ESTIMATOR_INPUTS,
    AMOUNT_ESTIMATOR_VERSION,
)

from .client import DAILY_ENDPOINT, IfindError, _daily_tables, _single_value
from .contract_day import DAY_FIELDS, contract_product


def probe_turnover(client, day, contracts):
    """Request turnover separately; a malformed or failed request is not absence evidence."""
    response = client._query(
        DAILY_ENDPOINT,
        {
            "codes": ",".join(contracts),
            "indicators": "amount",
            "startdate": day.isoformat(),
            "enddate": day.isoformat(),
            "functionpara": {"Interval": "D", "Fill": "Omit"},
        },
    )
    try:
        tables = _daily_tables(response, contracts, day.isoformat())
        result = {}
        for code in contracts:
            table = tables[code]
            value = _single_value(table, "amount") if "amount" in table else None
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value) or value < 0
            ):
                raise ValueError("invalid turnover")
            result[code] = value
        return result
    except (KeyError, TypeError, ValueError, OverflowError):
        raise IfindError("iFinD returned invalid turnover probe data") from None


def fetch_contract_day(cells, *, client, contracts_by_cell, historical_database=False):
    """Fetch contract-day rows for explicit product cells and caller-resolved contracts."""
    for cell in sorted(cells, key=lambda c: (c.day, c.symbol)):
        if cell.capability_id != "contract-day" or cell.day is None or not cell.symbol:
            raise ValueError("expected dated contract-day product cells")
        contracts = tuple(sorted(set(contracts_by_cell[cell])))
        if not contracts or any(contract_product(code) != cell.symbol for code in contracts):
            raise ValueError("contracts must match the requested product")
        turnover = probe_turnover(client, cell.day, contracts)
        samples = client.fetch_contract_days(
            cell.day, contracts, historical_database=historical_database
        )
        if {sample.contract for sample in samples} != set(contracts) or len(samples) != len(
            contracts
        ):
            raise ValueError("contract-day response does not match requested contracts")
        for sample in samples:
            source = sample.rows[0]
            if source.day != cell.day or source.symbol != sample.contract:
                raise ValueError("contract-day response has mismatched coordinates")
            row = {name: getattr(source, name) for name in DAY_FIELDS}
            row.update(
                day=cell.day,
                symbol=f"CFFEX.{source.symbol.removesuffix('.CFE')}",
                product=source.product,
                margin_rate=source.margin_rate,
                known_at=max(
                    (v for v in source.availability.values() if v is not None), default=None
                ),
            )
            amount = turnover[source.symbol]
            basis = "vendor_reported" if amount is not None else None
            metadata = dict.fromkeys(
                (
                    "amount_derived_from",
                    "amount_estimator",
                    "amount_estimator_version",
                    "amount_exact",
                )
            )
            if amount is None and all(
                row.get(name) is not None for name in AMOUNT_ESTIMATOR_INPUTS
            ):
                amount = (
                    row["volume"]
                    * row["multiplier"]
                    * (row["high"] + row["low"] + row["close"])
                    / 3
                )
                if not math.isfinite(amount):
                    raise ValueError("estimated amount is not finite")
                basis = "estimated"
                metadata.update(
                    amount_derived_from=list(AMOUNT_ESTIMATOR_INPUTS),
                    amount_estimator=AMOUNT_ESTIMATOR_ID,
                    amount_estimator_version=AMOUNT_ESTIMATOR_VERSION,
                    amount_exact=False,
                )
            row.update(amount=amount, amount_basis=basis, **metadata)
            missing = [name for name in (*DAY_FIELDS, "margin_rate", "amount") if row[name] is None]
            if missing:
                row["missing"] = missing
            yield row
