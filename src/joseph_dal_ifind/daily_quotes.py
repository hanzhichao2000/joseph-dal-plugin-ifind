"""Bounded iFinD daily quote requests for physical CFFEX contracts and spot indices."""

import math
import re
from datetime import date

from .client import DAILY_ENDPOINT, IfindClient, IfindError
from .contract_day import contract_product, validate_closed_trade_date
from .index_daily_bars import FIELDS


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
        if not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ)", code):
            contract_product(code)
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
