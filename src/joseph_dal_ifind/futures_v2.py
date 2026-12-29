"""V2 futures factories: CFFEX with opt-in research clocks, plus commodity catalog and D1 daily."""

import hashlib
import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from joseph_dal.contract_binding import current_contract_binding
from joseph_dal.row_provider import RowFetchResult, RowProviderFactory, RowProviderSpec
from joseph_dal.schemas import default_registry

from .client import (
    _BUDGET_UNSET,
    BASIC_DAY_FIELDS,
    BASIC_ENDPOINT,
    DAILY_ENDPOINT,
    FIELDS,
    MARGIN_RATE_FIELDS,
    IfindClient,
    _basic_tables,
    _daily_tables,
    _native_number,
    _native_value,
    _optional_native_number,
    validate_transport_budget,
)
from .commodity_v2 import COMMODITY_DAL_PROVIDERS
from .contract_day import (
    bound_vendor_contracts,
    canonical_contract_product,
    canonical_physical_symbol,
    decode_vendor_contract,
    encode_vendor_contract,
    post_eod_clock,
    preopen_availability,
    reject_bare_product,
    validate_closed_trade_date,
    vendor_contract_from_canonical,
)
from .model import AUTH
from .providers import (
    COMMODITY_V2_MESSAGE,
    _day_only_key,
    _digest_identity,
    _lazy_credentials,
    _require_cffex_production,
)
from .row_fetch import _cell_key, fetch_catalog_result, validate_catalog_cells

_BAR = "future-bar"
_CAT = "future-contract-catalog"
_TERMS = "execution-terms"
_AMOUNT_CNY = {
    "source_units": "万元",
    "units": "CNY",
    "transform": "amount * 10000",
    "conversion_version": "cffex-amount-cny-v1",
}
# The ordinary closing fee uses the same procedure indicators as opening,
# following the existing execution-cost mapping. Fixed fees stay per lot.
_FEES = {
    "rate": ("ths_transaction_procedure_rate_future", 1000),
    "fixed_per_lot": ("ths_transaction_procedure_fee_future", 1),
    "close_today_rate": ("ths_to_transaction_procedure_rate_future", 1000),
    "close_today_fixed_per_lot": ("ths_to_transaction_procedure_fee_future", 1),
}
_TERMS_MAPPING = {
    **_FEES,
    "close_rate": _FEES["rate"],
    "close_fixed_per_lot": _FEES["fixed_per_lot"],
    **MARGIN_RATE_FIELDS,
}
_FEE_MAPPING_VERSION = "paired-fees-v2"
_FEE_PAIRS = (
    ("fixed_per_lot", "rate"),
    ("close_fixed_per_lot", "close_rate"),
    ("close_today_fixed_per_lot", "close_today_rate"),
)


def _basic(client, day, codes, fields):
    response = client._query(
        BASIC_ENDPOINT,
        {
            "codes": ",".join(codes),
            "indipara": [
                {
                    "indicator": field,
                    "indiparams": [day.isoformat() if arg == "TD" else arg for arg in args],
                }
                for field, args in fields.items()
            ],
        },
    )
    return _basic_tables(response, codes, day.isoformat()), datetime.now(UTC)


def _stamp(day, code, values, clocks, provenance, *, bound_symbol=None):
    known = max(clocks.values())
    return {
        **values,
        "day": day,
        "symbol": bound_symbol or canonical_physical_symbol(code, reference_date=day),
        "known_at": known,
        "timestamp": known,
        "field_known_at": clocks,
        "observed_at": known.isoformat(),
        "provenance": provenance,
        "missing": [key for key, value in values.items() if value is None],
    }


def _bars(client, day, codes):
    # One exact code set per trading date. No turnover probe or economics lookup.
    response = client._query(
        DAILY_ENDPOINT,
        {
            "codes": ",".join(codes),
            "indicators": ",".join((*FIELDS, "amount")),
            "startdate": day.isoformat(),
            "enddate": day.isoformat(),
            "functionpara": {"Interval": "D", "Fill": "Omit"},
        },
    )
    quotes = _daily_tables(response, codes, day.isoformat())
    observed = datetime.now(UTC)
    fields = {name: BASIC_DAY_FIELDS[name] for name in ("open_interest", "settle")}
    basic, stamp = _basic(client, day, codes, {field: args for field, args, _ in fields.values()})
    for code in codes:
        values = {name: _optional_native_number(quotes[code], name) for name in (*FIELDS, "amount")}
        if all(values[k] is None for k in FIELDS):
            raise ValueError(f"empty daily quote {day} {code}")
        if any(values[k] is not None and values[k] < 0 for k in ("volume", "amount")):
            raise ValueError("negative volume or amount")
        if values["amount"] is not None:
            values["amount"] *= 10000
        prices = [values[k] for k in ("open", "high", "low", "close") if values[k] is not None]
        if prices and (
            values["low"] not in (None, min(prices)) or values["high"] not in (None, max(prices))
        ):
            raise ValueError("invalid daily price range")
        clocks = {k: observed for k, v in values.items() if v is not None}
        provenance = {
            k: {"endpoint": DAILY_ENDPOINT, "source_field": k, "unit": "ifind-native"}
            for k in clocks
        }
        if values["amount"] is not None:
            provenance["amount"].update(_AMOUNT_CNY, unit="CNY")
        for name, (field, _, unit) in fields.items():
            values[name] = _optional_native_number(basic[code], field)
            if values[name] is not None:
                clocks[name] = stamp
                provenance[name] = {"endpoint": BASIC_ENDPOINT, "source_field": field, "unit": unit}
        if values["open_interest"] is not None and values["open_interest"] < 0:
            raise ValueError("negative open interest")
        row = _stamp(day, code, values, clocks, provenance)
        row.update(
            product=canonical_contract_product(code, reference_date=day),
            amount_basis="vendor_reported" if values["amount"] is not None else None,
            amount_exact=None,
            amount_estimator=None,
            amount_estimator_version=None,
            amount_derived_from=None,
        )
        yield code, row


def _normalize_fee_pairs(values, provenance, code):
    # A positive component supports only its own explicitly null counterpart.
    for fixed, rate in _FEE_PAIRS:
        if not (values[fixed] or values[rate]):
            raise ValueError(f"no positive fee component for {fixed} and {rate} on {code}")
        for name, other, label in (
            (fixed, rate, "fixed_fee_mapping"),
            (rate, fixed, "rate_mapping"),
        ):
            if values[name] is None:
                values[name] = 0.0
                provenance[name].update(
                    {
                        label: "null-to-zero",
                        "paired_field": other,
                        "mapping_version": _FEE_MAPPING_VERSION,
                    }
                )
            else:
                provenance[name][label] = "native"


def _terms_symbol(code, day):
    # The normalizer chooses the first delivery month strictly after its
    # reference. Include the current month for still-listed CZCE contracts.
    reference = day.replace(day=1) - timedelta(days=1) if code.endswith(".CZC") else day
    exchange, product, digits = decode_vendor_contract(code, reference)
    return f"{exchange.value}.{product}{digits}"


def _terms(client, day, codes):
    symbols = {code: _terms_symbol(code, day) for code in codes}
    fields = {field: ("TD",) for field, _ in _TERMS_MAPPING.values()}
    basic, stamp = _basic(client, day, codes, fields)
    for code in codes:
        values = {"effective_from": day, "effective_to": day}
        provenance = {}
        for name, (field, divisor) in _TERMS_MAPPING.items():
            if name not in MARGIN_RATE_FIELDS and field not in basic[code]:
                raise ValueError(f"missing {name} indicator for {code}")
            raw = _optional_native_number(basic[code], field)
            if raw is not None and (
                raw < 0 or (name in MARGIN_RATE_FIELDS and not 0 < raw <= divisor)
            ):
                raise ValueError(f"invalid {name} for {code}")
            values[name] = None if raw is None else raw / divisor
            provenance[name] = {
                "endpoint": BASIC_ENDPOINT,
                "source_field": field,
                "raw": raw,
                "divisor": divisor,
                "unit": "per_lot" if name.endswith("per_lot") else "ratio",
            }
        _normalize_fee_pairs(values, provenance, code)
        yield (
            code,
            _stamp(
                day,
                code,
                values,
                {k: stamp for k, v in values.items() if v is not None},
                provenance,
                bound_symbol=symbols[code],
            ),
        )


# Canonical symbols are `<EXCHANGE>.<product>`; every exchange other than CFFEX is a
# commodity cell on this path. Raw vendor codes (`IF2612.CFE`) carry the exchange after
# the dot and fall through to the raw-symbol rejection.
_COMMODITY_EXCHANGES = frozenset({"SHFE", "DCE", "CZCE", "INE", "GFEX"})


def _is_commodity_symbol(symbol):
    return isinstance(symbol, str) and symbol.split(".", 1)[0] in _COMMODITY_EXCHANGES


def _plan(cap, cells):
    plan = defaultdict(lambda: defaultdict(list))
    binding = current_contract_binding() if cap == _TERMS else None
    for cell in cells:
        if cell.capability_id != cap or type(cell.day) is not date:
            raise ValueError(f"expected dated {cap} cells")
        if _is_commodity_symbol(cell.symbol):
            raise ValueError(COMMODITY_V2_MESSAGE.format(what=f"daily cell {cell!r}"))
        validate_closed_trade_date(cell.day)
        if cap == _TERMS:
            if cell.symbol is not None or not binding or not binding.for_cell(cell):
                raise ValueError("execution-terms requires day-only catalog binding")
            codes = []
            for symbol in binding.for_cell(cell):
                code = encode_vendor_contract(symbol)
                if _terms_symbol(code, cell.day) != symbol:
                    raise ValueError(f"ambiguous execution-terms contract {symbol}")
                codes.append(code)
        else:
            if not isinstance(cell.symbol, str):
                raise ValueError("daily bar requires a contract or product")
            reject_bare_product(cell.symbol)
            codes = bound_vendor_contracts(cell)
            if codes is None:
                codes = (vendor_contract_from_canonical(cell.symbol),)
            if not codes:
                raise ValueError("empty product binding")
        for code in codes:
            if cap != _TERMS:
                _require_cffex_production(code)
            plan[cell.day][code].append(cell)
    return plan


def _ticks(path, pin):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("tick_size evidence digest mismatch")
    result = {}
    for item in json.loads(raw):
        code = vendor_contract_from_canonical(item["symbol"])
        _require_cffex_production(code)
        key = (date.fromisoformat(item["day"]), code)
        tick = _native_value(item["tick_size"])
        known = datetime.fromisoformat(item["known_at"])
        if key in result or tick <= 0 or known.utcoffset() is None or known > datetime.now(UTC):
            raise ValueError(f"invalid tick_size evidence for {key}")
        result[key] = (tick, known)
    return result


_RESEARCH_CLOCKS = {
    _BAR: "assumed-post-eod-1700-shanghai-v1",
    _TERMS: "assumed-preopen-0900-shanghai-v1",
    _CAT: "assumed-preopen-0900-shanghai-pinned-tick-v1",
}


def _research_row(row, cap):
    """Project validated observations for replay, retaining actual acquisition evidence."""
    if row.get("availability_basis") or row.get("availability_convention"):
        raise ValueError("cannot relabel a row with an existing availability convention")
    day = row["day"]
    assumption = post_eod_clock(day) if cap == _BAR else preopen_availability(day)
    if datetime.fromisoformat(row["observed_at"]) < assumption:
        raise ValueError("observation precedes the assumed research cutoff")
    original = row["field_known_at"]
    clocks = {key: value if key == "tick_size" else assumption for key, value in original.items()}
    known = max(clocks.values())
    return {
        **row,
        "availability_convention": _RESEARCH_CLOCKS[cap],
        "availability_basis": "caller-attested-research",
        "known_at": known,
        "timestamp": known,
        "field_known_at": clocks,
        "source_field_known_at": {key: value.isoformat() for key, value in original.items()},
    }


def _catalog(client, cells, ticks, pin, historical_database):
    result = fetch_catalog_result(cells, client=client)
    groups = defaultdict(dict)
    for row in result.rows:
        code = vendor_contract_from_canonical(row["symbol"])
        day = row["day"]
        if (day, code) not in ticks or code in groups[day]:
            raise ValueError(f"missing tick_size or duplicate contract {day} {code}")
        groups[day][code] = row
    rows = []
    field, args, unit = BASIC_DAY_FIELDS["multiplier"]
    for day, group in sorted(groups.items()):
        basic, stamp = _basic(client, day, tuple(sorted(group)), {field: args})
        for code, row in group.items():
            multiplier = _native_number(basic[code], field)
            if multiplier <= 0:
                raise ValueError(f"invalid multiplier for {code}")
            tick, known = ticks[day, code]
            clocks = {**row["field_known_at"], "multiplier": stamp, "tick_size": known}
            rows.append(
                {
                    **row,
                    "multiplier": multiplier,
                    "tick_size": tick,
                    "tick_sha256": pin,
                    "field_known_at": clocks,
                    "known_at": max(clocks.values()),
                    "timestamp": max(clocks.values()),
                    "observed_at": stamp.isoformat(),
                    "provenance": {
                        "tick_size": {"sha256": pin},
                        "multiplier": {"source_field": field, "unit": unit},
                    },
                }
            )
    completeness = result.completeness
    if historical_database:
        # Keep archive validation on its original clock. Only the resulting
        # research view assumes that the roster was available before trading.
        by_key = {(cell.day, cell.symbol): cell for cell in completeness}
        # Empty scopes have no row on which to preserve the source clock.
        completeness = {
            cell: clock if cell in result.covered_empty else preopen_availability(cell.day)
            for cell, clock in completeness.items()
        }
        rows = [_research_row(row, _CAT) for row in rows]
        for row in rows:
            cell = by_key[row["day"], row["product"]]
            row["source_completeness_at"] = result.completeness[cell].isoformat()
            completeness[cell] = max(completeness[cell], row["known_at"])
    return RowFetchResult(rows, result.covered_empty, completeness=completeness)


def _factory(name, cap):
    def create(
        *,
        credentials,
        tick_path=None,
        tick_sha256=None,
        trusted_cffex_http=False,
        historical_enumeration=False,
        historical_database=False,
        transport_budget=_BUDGET_UNSET,
    ):
        validate_transport_budget(transport_budget)
        if transport_budget is not _BUDGET_UNSET and cap == _CAT:
            raise ValueError("transport_budget does not support CFFEX catalog enumeration")
        if type(historical_database) is not bool:
            raise ValueError("historical_database must be a boolean")
        if cap == _CAT and historical_database:
            if trusted_cffex_http is not True:
                raise ValueError("historical_database catalog requires trusted_cffex_http=True")
            if type(historical_enumeration) is not bool:
                raise ValueError("historical_enumeration must be a boolean")
            historical_enumeration = True
        if type(historical_enumeration) is not bool or (
            historical_enumeration and (cap != _CAT or trusted_cffex_http is not True)
        ):
            raise ValueError(
                "historical_enumeration requires a catalog and explicit trusted_cffex_http=True"
            )
        identity = {"futures_v2": 1, "tick_sha256": tick_sha256}
        if cap == _TERMS:
            identity["mapping_version"] = _FEE_MAPPING_VERSION
        if cap == _BAR:
            identity["amount_unit"] = _AMOUNT_CNY
        if historical_database:
            identity["availability_convention"] = _RESEARCH_CLOCKS[cap]
        if historical_enumeration:
            identity["enumeration"] = "cffex-history-daily-csv"
        if type(trusted_cffex_http) is not bool or (cap != _CAT and trusted_cffex_http):
            raise ValueError("trusted_cffex_http requires an explicit catalog boolean")
        if cap == _CAT:
            if not tick_path or not tick_sha256:
                raise ValueError("catalog requires pinned tick_size evidence")
        elif tick_path is not None or tick_sha256 is not None:
            raise ValueError("tick evidence is only valid for catalog")
        schema = default_registry().for_capability(cap)
        token, auth_source = _lazy_credentials(credentials)

        def fetch(cells):
            cells = frozenset(cells)
            if not cells:
                return RowFetchResult(())
            if cap == _CAT:
                for cell in cells:
                    if _is_commodity_symbol(cell.symbol):
                        raise ValueError(COMMODITY_V2_MESSAGE.format(what=f"catalog cell {cell!r}"))
                    if isinstance(cell.symbol, str):
                        reject_bare_product(cell.symbol)
                validate_catalog_cells(cells)
                for cell in cells:
                    validate_closed_trade_date(cell.day)
                ticks = _ticks(tick_path, tick_sha256)
                return _catalog(
                    IfindClient(
                        token(),
                        trusted_cffex_http=trusted_cffex_http,
                        historical_enumeration=historical_enumeration,
                        reuse_history_archive=historical_enumeration,
                    ),
                    cells,
                    ticks,
                    tick_sha256,
                    historical_database,
                )
            plan = _plan(cap, cells)
            if (
                historical_database
                and cap == _BAR
                and post_eod_clock(max(plan)) > datetime.now(UTC)
            ):
                raise ValueError("daily research requires the post-EOD cutoff to have passed")
            client = IfindClient(token(), transport_budget=transport_budget)
            rows = []
            for day, group in sorted(plan.items()):
                acquire = _bars if cap == _BAR else _terms
                for code, row in acquire(client, day, tuple(sorted(group))):
                    if historical_database:
                        row = _research_row(row, cap)
                    for cell in group[code]:
                        if cap == _BAR and cell.symbol != row["symbol"]:
                            rows.append({**row, "subject": cell.symbol})
                        else:
                            rows.append(row)
            return RowFetchResult(rows)

        return RowProviderSpec(
            provider_id=name,
            capability_id=cap,
            fields=schema.fields,
            pit_fields=schema.pit_fields,
            fetch=fetch,
            cell_key=_day_only_key(cap) if cap == _TERMS else _cell_key(cap),
            auth_source=auth_source,
            source_identity=_digest_identity(name, identity),
        )

    return RowProviderFactory(name, cap, create, credential_declaration=AUTH)


DAL_PROVIDERS = {
    name: _factory(name, cap)
    for name, cap in (
        ("ifind_contract_day", _BAR),
        ("ifind_contract_catalog", _CAT),
        ("ifind_execution_terms", _TERMS),
    )
}
DAL_PROVIDERS.update(COMMODITY_DAL_PROVIDERS)
# The installed entry points load these names; joseph_dal.ingest requires them to be
# the same objects as DAL_PROVIDERS[name].
ifind_execution_terms = DAL_PROVIDERS["ifind_execution_terms"]
ifind_contract_day = DAL_PROVIDERS["ifind_contract_day"]
ifind_contract_catalog = DAL_PROVIDERS["ifind_contract_catalog"]
ifind_commodity_contract_catalog = DAL_PROVIDERS["ifind_commodity_contract_catalog"]
ifind_commodity_contract_day = DAL_PROVIDERS["ifind_commodity_contract_day"]
