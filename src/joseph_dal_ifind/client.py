"""Minimal transport and response mapping for the official iFinD HTTPS API."""

import json
import math
from datetime import date, datetime
from http.client import HTTPException
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from .model import Bars, CandidateSet, ContractList, PriceBar, validate_interval

BASE_URL = "https://quantapi.51ifind.com/api/v1/"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
FIELDS = ("open", "high", "low", "close", "volume")
SHANGHAI = ZoneInfo("Asia/Shanghai")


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
