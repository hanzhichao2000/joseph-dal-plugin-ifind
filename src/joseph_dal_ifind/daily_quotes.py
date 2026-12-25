"""Bounded iFinD daily quotes for physical CFFEX/SHFE contracts and spot indices.

SHFE rows with null fields are rejected rather than treated as gaps.
"""

import math
import re
from datetime import date

from .client import DAILY_ENDPOINT, IfindClient, IfindError
from .contract_day import contract_product, validate_closed_trade_date
from .shfe_units import UnitEvidenceRequired, UnitProfile, validate_profile  # noqa: F401

FIELDS = ("open", "high", "low", "close", "volume", "amount")
INDEX_DAILY_FIELDS = FIELDS


def fetch_daily(
    client: IfindClient, symbols: tuple[str, ...], start: date, end: date
) -> list[dict]:
    """Fetch a single inclusive range in native units, with no historical clock inferred."""
    if type(start) is not date or type(end) is not date or start > end:
        raise ValueError("expected an ordered date range")
    validate_closed_trade_date(end)
    if not symbols or not all(isinstance(code, str) for code in symbols):
        raise ValueError("expected physical contracts or spot index codes")
    codes = sorted(set(symbols))
    for code in codes:
        if not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ)", code) and not re.fullmatch(
            r"[A-Z]{1,3}[0-9]{2}(?:0[1-9]|1[0-2])\.SHF", code
        ):
            if code.endswith((".DCE", ".CZC", ".INE")):
                raise ValueError("expected physical CFFEX or SHFE contracts or spot index codes")
            contract_product(code, reference_date=start)
    response = client._query(
        DAILY_ENDPOINT,
        {
            "codes": ",".join(codes),
            "indicators": ",".join(FIELDS),
            "startdate": start.isoformat(),
            "enddate": end.isoformat(),
            "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
        },
    )
    try:
        tables = response["tables"]
        if not isinstance(tables, list):
            raise TypeError
        seen = set()
        rows = []
        for series in tables:
            code, days, table = series["thscode"], series["time"], series["table"]
            if code not in codes or code in seen or not isinstance(days, list):
                raise ValueError
            seen.add(code)
            if days != sorted(set(days)) or any(
                not isinstance(table[f], list) or len(table[f]) != len(days) for f in FIELDS
            ):
                raise ValueError
            for i, day in enumerate(days):
                parsed = date.fromisoformat(day)
                if parsed.isoformat() != day or not start <= parsed <= end:
                    raise ValueError
                values = {field: table[field][i] for field in FIELDS}
                if any(
                    v is not None and (type(v) not in (int, float) or not math.isfinite(v) or v < 0)
                    for v in values.values()
                ):
                    raise ValueError
                if None in values.values():
                    if code.endswith(".SHF"):
                        raise ValueError
                    continue
                if not (
                    0 < values["low"] <= values["open"] <= values["high"]
                    and values["low"] <= values["close"] <= values["high"]
                ):
                    raise ValueError
                rows.append(dict(symbol=code, day=day, known_at=None, **values))
        return sorted(rows, key=lambda row: (row["symbol"], row["day"]))
    except (KeyError, ValueError, TypeError, OverflowError):
        raise IfindError("iFinD returned invalid daily quote tables") from None


def fetch_shfe_daily(
    client, contract, start, end, *, expected_days, normalize=False, unit_profile=None
):
    """Fetch SHFE rows against caller-supplied expected trading days; never infer a calendar."""
    if not isinstance(contract, str) or not re.fullmatch(
        r"[A-Z]{1,3}[0-9]{2}(?:0[1-9]|1[0-2])\.SHF", contract
    ):
        raise ValueError("expected a physical SHFE contract code")
    if type(start) is not date or type(end) is not date or start > end:
        raise ValueError("expected an ordered date range")
    if (
        not isinstance(expected_days, (tuple, list))
        or not expected_days
        or any(type(day) is not date or not start <= day <= end for day in expected_days)
        or list(expected_days) != sorted(set(expected_days))
    ):
        raise ValueError("expected sorted unique trading dates inside the requested range")
    profile = validate_profile(unit_profile, contract, start, end) if normalize else None
    rows = fetch_daily(client, (contract,), start, end)
    returned = [row["day"] for row in rows]
    expected = [day.isoformat() for day in expected_days]
    if returned != expected:
        raise IfindError("iFinD daily quote coverage missing or unexpected dates or fields")
    for row in rows:
        row["source"] = "iFinD cmd_history_quotation; Interval=D; CPS=1; Fill=Omit"
        row["units"] = dict(profile.units) if profile else None
        row["unit_evidence"] = profile.evidence if profile else None
        if profile:
            amount = row["amount"] * 10000
            try:
                finite = math.isfinite(amount)
            except OverflowError:
                finite = False
            if not finite:
                raise IfindError("iFinD normalized amount is not finite")
            row["normalized"] = {
                **{field: row[field] for field in FIELDS},
                "amount": amount,
            }
    return rows
