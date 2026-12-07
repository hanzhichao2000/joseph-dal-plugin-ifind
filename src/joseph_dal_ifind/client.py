"""Minimal transport and response mapping for the official iFinD HTTPS API."""

import json
import math
from datetime import date, datetime
from http.client import HTTPException
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .contract_day import (
    DAY_FIELDS,
    SHANGHAI,
    ContractDayRow,
    ContractDaySample,
    FieldSource,
    contract_product,
    validate_closed_trade_date,
)
from .model import Bars, CandidateSet, ContractList, PriceBar, validate_interval

BASE_URL = "https://quantapi.51ifind.com/api/v1/"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
FIELDS = ("open", "high", "low", "close", "volume")
DAILY_ENDPOINT = "cmd_history_quotation"
BASIC_ENDPOINT = "basic_data_service"
# Key, date argument template, and retained unit from the verified iFinD field mapping.
BASIC_DAY_FIELDS = {
    "open_interest": ("ths_open_interest_future", ("TD",), "ifind-native"),
    "settle": ("ths_settle_adj_future", ("TD", "0", "TD"), "ifind-native"),
    "listing_date": ("ths_contract_listed_date_future", (), "calendar-date"),
    "maturity_date": ("ths_last_td_date_future", ("TD",), "calendar-date"),
    "multiplier": ("ths_contract_multiplier", ("TD",), "ifind-native"),
}


class IfindError(RuntimeError):
    """Safe-to-display iFinD failure without credentials or raw vendor data."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post(endpoint: str, header: str, token: str, payload: dict | None = None) -> dict:
    request = Request(
        BASE_URL + endpoint,
        data=json.dumps(payload).encode("utf-8") if payload is not None else b"",
        headers={"Content-Type": "application/json", header: token},
        method="POST",
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=20) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise IfindError(f"iFinD {endpoint} exceeded the response size limit")
        data = json.loads(body)
    except (HTTPException, OSError, ValueError, TypeError):
        pass
    else:
        if isinstance(data, dict):
            code = data.get("errorcode")
            if type(code) is int:
                if code == 0:
                    return data
                raise IfindError(f"iFinD {endpoint} failed with provider status {code}")
    raise IfindError(f"iFinD {endpoint} request failed or returned an invalid response")


class IfindClient:
    def __init__(self, refresh_token: str) -> None:
        self._refresh_token = refresh_token
        self._access_token: str | None = None

    def _query(self, endpoint: str, payload: dict) -> dict:
        if self._access_token is None:
            response = _post("get_access_token", "refresh_token", self._refresh_token)
            data = response.get("data")
            token = data.get("access_token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token:
                raise IfindError("iFinD did not return an access token")
            self._access_token = token
        return _post(endpoint, "access_token", self._access_token, payload)

    def fetch_contracts(self, candidates: CandidateSet) -> ContractList:
        day = candidates.trade_date.isoformat()
        response = self._query(
            "cmd_history_quotation",
            {
                "codes": ",".join(candidates.contracts),
                "indicators": "volume",
                "startdate": day,
                "enddate": day,
                "functionpara": {"Interval": "D", "Fill": "Omit"},
            },
        )
        traded = _traded_contracts(response, candidates.contracts, day)
        if not traded:
            raise IfindError("no iFinD candidates had positive volume on the requested trade date")
        return ContractList(
            trade_date=candidates.trade_date,
            candidates=candidates,
            candidate_digest=candidates.digest(),
            contracts=traded,
        )

    def fetch_contract_day(self, trade_date: date, contract: str) -> ContractDaySample:
        product = contract_product(contract)
        validate_closed_trade_date(trade_date)
        day = trade_date.isoformat()
        daily = self._query(
            DAILY_ENDPOINT,
            {
                "codes": contract,
                "indicators": ",".join(FIELDS),
                "startdate": day,
                "enddate": day,
                "functionpara": {"Interval": "D", "Fill": "Omit"},
            },
        )
        try:
            series = _contract_table(daily, contract)
            if series["time"] != [day]:
                raise ValueError("unexpected daily date")
            daily_values = {name: _single_value(series["table"], name) for name in FIELDS}
        except (KeyError, TypeError, ValueError):
            pass
        else:
            if any(value is not None for value in daily_values.values()):
                return self._fetch_day_metadata(trade_date, contract, product, daily_values)
        raise IfindError("iFinD returned empty, invalid or mismatched daily quotes")

    def _fetch_day_metadata(
        self, trade_date: date, contract: str, product: str, daily_values: dict[str, object]
    ) -> ContractDaySample:
        day = trade_date.isoformat()
        basic = self._query(
            BASIC_ENDPOINT,
            {
                "codes": contract,
                "indipara": [
                    {
                        "indicator": field,
                        "indiparams": [day if arg == "TD" else arg for arg in args],
                    }
                    for field, args, _ in BASIC_DAY_FIELDS.values()
                ],
            },
        )
        try:
            basic_series = None if basic["tables"] == [] else _contract_table(basic, contract)
            if basic_series is not None and basic_series.get("time") not in (None, [day]):
                raise ValueError("unexpected basic-data date")
            table = {} if basic_series is None else basic_series["table"]
            values = dict(daily_values)
            source = {
                name: FieldSource(endpoint=DAILY_ENDPOINT, source_field=name, unit="ifind-native")
                for name, value in daily_values.items()
                if value is not None
            }
            for name, (field, _, unit) in BASIC_DAY_FIELDS.items():
                value = _single_value(table, field)
                if value is not None:
                    if name == "listing_date":
                        value = date.fromisoformat(value)
                    elif name == "maturity_date":
                        value = datetime.strptime(value, "%Y%m%d").date()
                    source[name] = FieldSource(
                        endpoint=BASIC_ENDPOINT, source_field=field, unit=unit
                    )
                values[name] = value
            row = ContractDayRow.model_validate(
                {
                    "day": trade_date,
                    "product": product,
                    "symbol": contract,
                    "availability": dict.fromkeys(DAY_FIELDS),
                    "provenance": source,
                    "missing": {name: "missing" for name, value in values.items() if value is None},
                    **values,
                },
                strict=True,
            )
            return ContractDaySample(trade_date=trade_date, contract=contract, rows=(row,))
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
        raise IfindError("iFinD returned invalid or mismatched contract-day values")

    def fetch_bars(self, trade_date: date, contract: str, start: datetime, end: datetime) -> Bars:
        validate_interval(trade_date, start, end)
        response = self._query(
            "high_frequency",
            {
                "codes": contract,
                "indicators": ",".join(FIELDS),
                "starttime": start.strftime("%Y-%m-%d %H:%M:%S"),
                "endtime": end.strftime("%Y-%m-%d %H:%M:%S"),
                "functionpara": {"Interval": "5", "CPS": "no", "Fill": "Original"},
            },
        )
        try:
            (series,) = response["tables"]
            if series["thscode"] != contract:
                raise ValueError("unexpected contract")
            times = series["time"]
            fields = [series["table"][field] for field in FIELDS]
            if not isinstance(times, list) or any(
                not isinstance(column, list) for column in fields
            ):
                raise TypeError("unexpected column shape")
            rows = tuple(
                PriceBar(timestamp=_exchange_time(time), **dict(zip(FIELDS, values, strict=True)))
                for time, *values in zip(times, *fields, strict=True)
            )
            return Bars(trade_date=trade_date, contract=contract, start=start, end=end, rows=rows)
        except (KeyError, TypeError, ValueError):
            pass
        raise IfindError("iFinD returned invalid or mismatched five-minute bars")


def _contract_table(response: dict, contract: str) -> dict:
    tables = response["tables"]
    if not isinstance(tables, list):
        raise TypeError("expected contract tables")
    (series,) = tables
    if series["thscode"] != contract or not isinstance(series["table"], dict):
        raise ValueError("unexpected contract table")
    return series


def _single_value(table: dict, field: str) -> object:
    if field not in table:
        return None
    column = table[field]
    if not isinstance(column, list) or len(column) != 1:
        raise ValueError("expected exactly one value for the requested field")
    return column[0]


def _traded_contracts(response: dict, candidates: tuple[str, ...], day: str) -> tuple[str, ...]:
    observed: set[str] = set()
    traded: list[str] = []
    expected = set(candidates)
    try:
        tables = response["tables"]
        if not isinstance(tables, list):
            raise TypeError("expected daily series")
        for series in tables:
            code = series["thscode"]
            if code not in expected or code in observed or series["time"] != [day]:
                raise ValueError("unexpected daily code or timestamp")
            volumes = series["table"]["volume"]
            if not isinstance(volumes, list) or len(volumes) != 1:
                raise ValueError("expected exactly one daily volume")
            volume = volumes[0]
            if type(volume) not in (int, float) or not math.isfinite(volume) or volume < 0:
                raise ValueError("invalid daily volume")
            observed.add(code)
            if volume > 0:
                traded.append(code)
        if observed == expected:
            return tuple(sorted(traded))
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    raise IfindError("iFinD daily volume is incomplete or invalid for the dated candidate set")


def _exchange_time(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is not None:
        raise ValueError("expected a bare iFinD local timestamp")
    return timestamp.replace(tzinfo=SHANGHAI)
