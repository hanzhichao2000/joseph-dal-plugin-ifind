"""Explicit US ETF daily bars from iFinD THS_HQ."""

import math
from datetime import UTC, date, datetime

from joseph_dal.row_provider import RowFetchResult, RowProviderFactory, RowProviderSpec
from joseph_dal.schemas import default_registry

from .client import _BUDGET_UNSET, IfindClient, validate_transport_budget
from .model import AUTH
from .providers import _digest_identity, _lazy_credentials
from .row_fetch import _cell_key

MAPPING = {
    "NYSE_ARCA.SPY": "SPY.P",
    "NYSE_ARCA.VEU": "VEU.P",
    "NASDAQ.BND": "BND.O",
    "NYSE_ARCA.BIL": "BIL.P",
}
NAME = "ifind_spot_daily_bars"
BND_SWITCH = date(2018, 7, 26)


def _code(cell):
    if cell.symbol == "NASDAQ.BND" and cell.day < BND_SWITCH:
        return "BND-1.P"
    return MAPPING[cell.symbol]


def _decode(response, codes, fields, requested=None):
    result = {}
    tables = response.get("tables")
    if not isinstance(tables, list):
        raise TypeError("invalid history tables")
    for table in tables:
        code, days, values = table.get("thscode"), table.get("time"), table.get("table")
        if code not in codes or not isinstance(days, list) or not isinstance(values, dict):
            raise ValueError("unexpected history identity")
        for field in fields:
            if not isinstance(values.get(field), list) or len(values[field]) != len(days):
                raise ValueError("invalid history field")
        for index, day in enumerate(days):
            key = (code, date.fromisoformat(day))
            if key in result:
                raise ValueError("duplicate history record")
            if requested is not None and key not in requested:
                continue
            row = {}
            for field in fields:
                value = values[field][index]
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                ):
                    raise ValueError("missing or invalid history value")
                row[field] = value
            result[key] = row
    return result


def create(*, credentials, transport_budget=_BUDGET_UNSET):
    validate_transport_budget(transport_budget)
    token, auth_source = _lazy_credentials(credentials)
    schema = default_registry().for_capability("spot-bar")

    def fetch(cells):
        cells = frozenset(cells)
        if not cells:
            return RowFetchResult(())
        for cell in cells:
            if (
                cell.capability_id != "spot-bar"
                or type(cell.day) is not date
                or cell.symbol not in MAPPING
            ):
                raise ValueError("unsupported ETF daily cell")
            if cell.day.weekday() >= 5:
                raise ValueError("ETF session must be a trading day")
        client = IfindClient(token(), transport_budget=transport_budget)

        def request(group, fields, adjusted=False):
            codes = sorted({_code(c) for c in group})
            start, end = min(c.day for c in group), max(c.day for c in group)
            params = {"Interval": "D", "Fill": "Omit"}
            if adjusted:
                params["CPS"] = "1"
            result = client._query(
                "history_data",
                {
                    "reqBody": {
                        "codes": ",".join(codes),
                        "indicators": ",".join(fields),
                        "startdate": start.isoformat(),
                        "enddate": end.isoformat(),
                        "functionpara": params,
                    }
                },
            )
            return _decode(result, codes, fields, {(_code(c), c.day) for c in group}), datetime.now(
                UTC
            )

        factor, calibration_at = 1.0, None
        if any(c.symbol == "NASDAQ.BND" and c.day < BND_SWITCH for c in cells):
            codes = ("BND-1.P", "BND.O")
            result = client._query(
                "history_data",
                {
                    "reqBody": {
                        "codes": ",".join(codes),
                        "indicators": "close",
                        "startdate": BND_SWITCH.isoformat(),
                        "enddate": BND_SWITCH.isoformat(),
                        "functionpara": {"Interval": "D", "Fill": "Omit", "CPS": "1"},
                    }
                },
            )
            calibration_at = datetime.now(UTC)
            anchor = _decode(result, codes, ("close",))
            try:
                old, new = (anchor[(code, BND_SWITCH)]["close"] for code in codes)
            except KeyError as exc:
                raise ValueError("missing BND calibration") from exc
            if old <= 0 or new <= 0:
                raise ValueError("invalid BND calibration")
            factor = new / old
        raw, adj, raw_times, adj_times = {}, {}, {}, {}
        for year in sorted({c.day.year for c in cells}):
            group = {c for c in cells if c.day.year == year}
            part, stamp = request(group, ("open", "high", "low", "close", "volume"))
            raw.update(part)
            raw_times.update({key: stamp for key in part})
            part, stamp = request(group, ("close",), True)
            adj.update(part)
            adj_times.update({key: stamp for key in part})
        rows = []
        for cell in sorted(cells, key=lambda c: (c.day, c.symbol)):
            key = (_code(cell), cell.day)
            if key not in raw or key not in adj:
                raise ValueError(f"missing ETF daily record for {cell.symbol} {cell.day}")
            values = raw[key]
            raw_at, adj_at = raw_times[key], adj_times[key]
            if (
                any(v < 0 for v in values.values() if v is not None)
                or any(values[k] <= 0 for k in ("open", "high", "low", "close"))
                or adj[key]["close"] <= 0
                or values["low"] > min(values[k] for k in ("open", "close"))
                or values["high"] < max(values[k] for k in ("open", "close"))
                or values["low"] > values["high"]
            ):
                raise ValueError("invalid ETF daily values")
            old_bnd = cell.symbol == "NASDAQ.BND" and cell.day < BND_SWITCH
            if old_bnd:
                adj_at = max(adj_at, calibration_at)
            clocks = {k: raw_at for k in ("open", "high", "low", "close", "volume")}
            clocks["adj_close"] = adj_at
            rows.append(
                {
                    "day": cell.day,
                    "symbol": cell.symbol,
                    "open": values["open"],
                    "high": values["high"],
                    "low": values["low"],
                    "close": values["close"],
                    "volume": values["volume"],
                    "adj_close": adj[key]["close"] * (factor if old_bnd else 1),
                    "dividend": None,
                    "split": None,
                    "payment": None,
                    "tradable": True,
                    "asset_type": "ETF",
                    "missing": ["dividend", "split", "payment"],
                    "known_at": max(raw_at, adj_at),
                    "timestamp": max(raw_at, adj_at),
                    "field_known_at": clocks,
                    "observed_at": max(raw_at, adj_at).isoformat(),
                }
            )
        return RowFetchResult(rows)

    return RowProviderSpec(
        provider_id=NAME,
        capability_id="spot-bar",
        fields=tuple(f for f in schema.fields if f != "amount"),
        pit_fields=tuple(f for f in schema.pit_fields if f != "amount"),
        fetch=fetch,
        cell_key=_cell_key("spot-bar"),
        auth_source=auth_source,
        source_identity=_digest_identity(
            NAME,
            {
                "mapping": MAPPING,
                "basis": "ths-hq-raw-cps1-bnd-anchor-2018-07-26-v2",
                "bnd_old": "BND-1.P",
                "bnd_anchor": "new-over-old-cps1",
                "session": "America/New_York",
            },
        ),
    )


ifind_spot_daily_bars = RowProviderFactory(NAME, "spot-bar", create, credential_declaration=AUTH)

DAL_PROVIDERS = {NAME: ifind_spot_daily_bars}
