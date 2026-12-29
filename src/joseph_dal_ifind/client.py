"""Minimal transport and response mapping for the official iFinD HTTPS API."""

import hashlib
import hmac
import io
import json
import math
import re
import time
import zipfile
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .calendar import (
    CalendarEvidence,
    CalendarRow,
    CalendarSample,
    calendar_source,
)
from .catalog import (
    _ACQUISITION_KEY,
    SECTOR_BLOCKS,
    SECTOR_FIELDS,
    SECTOR_OUTPUTPARA,
    CatalogEnumeration,
    CatalogRow,
    CatalogSample,
    CompletenessRow,
    _acquisition_payload,
    sector_contract_code,
)
from .contract_day import (
    DAY_FIELDS,
    SHANGHAI,
    ContractDayRow,
    ContractDaySample,
    FieldSource,
    contract_product,
    post_eod_availability,
    preopen_availability,
    validate_closed_trade_date,
    validate_daily_contract,
)
from .costs import CostProvenance, ExecutionCostRow, ExecutionCostSample
from .index_identity import INDEX_PRODUCTS
from .model import Bars, CandidateSet, ContractList, IndexBars, PriceBar, validate_interval
from .transport_budget import _BUDGET_UNSET, validate_transport_budget

BASE_URL = "https://quantapi.51ifind.com/api/v1/"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
FIELDS = ("open", "high", "low", "close", "volume")
COMMODITY_DAILY_FIELDS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "openInterest",
    "settlement",
)
COMMODITY_MAPPING_VERSION = "ifind-commodity-single-day-v1"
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
# Field -> (indicator, divisor to a ratio of notional). The speculative indicators report
# percent (12.0 = 12%); the hedging indicators already report a ratio (0.12 = 12%).
MARGIN_RATE_FIELDS = {
    "margin_rate_long": ("ths_contract_long_deposit_future", 100),
    "margin_rate_short": ("ths_contract_short_deposit_future", 100),
    "hedge_margin_rate_long": ("ths_hedging_contract_long_deposit_future", 1),
    "hedge_margin_rate_short": ("ths_hedging_contract_short_deposit_future", 1),
}
BASIC_DAY_FIELDS.update(
    {name: (field, ("TD",), "ratio") for name, (field, _) in MARGIN_RATE_FIELDS.items()}
)


class IfindError(RuntimeError):
    """Safe-to-display iFinD failure without credentials or raw vendor data."""


class IfindAuthError(IfindError):
    """The vendor rejected the access token (HTTP 401 or provider status -1302)."""


class IfindTimeout(IfindError):
    """The vendor request timed out."""


_TIMEOUT_ATTEMPTS = 3
_RETRY_DELAYS = (0.5, 1.0)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_once(endpoint: str, header: str, token: str, payload: dict | None) -> dict:
    request = Request(
        BASE_URL + endpoint,
        data=json.dumps(payload).encode("utf-8") if payload is not None else b"",
        headers={"Content-Type": "application/json", header: token},
        method="POST",
    )
    failure = None
    try:
        with build_opener(_NoRedirect()).open(request, timeout=20) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise IfindError(f"iFinD {endpoint} exceeded the response size limit")
        data = json.loads(body)
    except HTTPError as exc:
        if exc.code == 401:
            failure = "auth"
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            failure = "timeout"
    except TimeoutError:
        failure = "timeout"
    except (HTTPException, OSError, ValueError, TypeError):
        pass
    else:
        if isinstance(data, dict):
            code = data.get("errorcode")
            if type(code) is int:
                if code == 0:
                    return data
                if code == -1302:
                    raise IfindAuthError(
                        f"iFinD {endpoint} rejected the access token (status -1302)"
                    )
                raise IfindError(f"iFinD {endpoint} failed with provider status {code}")
    if failure == "auth":
        raise IfindAuthError(f"iFinD {endpoint} rejected the access token (HTTP 401)")
    if failure == "timeout":
        raise IfindTimeout(f"iFinD {endpoint} timed out")
    raise IfindError(f"iFinD {endpoint} request failed or returned an invalid response")


def _post(
    endpoint: str,
    header: str,
    token: str,
    payload: dict | None = None,
    *,
    transport_budget=_BUDGET_UNSET,
) -> dict:
    validate_transport_budget(transport_budget)
    for attempt in range(_TIMEOUT_ATTEMPTS):
        try:
            if transport_budget is _BUDGET_UNSET:
                return _post_once(endpoint, header, token, payload)
            with transport_budget.attempt(endpoint, payload):
                return _post_once(endpoint, header, token, payload)
        except IfindTimeout:
            if attempt + 1 >= _TIMEOUT_ATTEMPTS:
                raise
            time.sleep(_RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)])
    raise IfindError(f"iFinD {endpoint} timed out")


class _HistoryArchive(NamedTuple):
    url: str
    body: bytes
    sha256: str
    observed_at: datetime


class SectorCatalogSample(NamedTuple):
    """Sector rows live on the trade date plus the lifecycle-excluded codes with reasons."""

    rows: tuple[CatalogRow, ...]
    excluded: tuple[tuple[str, str], ...]


def _catalog_lifecycle_dates(table: dict) -> tuple[date, date]:
    listing = _single_value(table, "ths_contract_listed_date_future")
    maturity = _single_value(table, "ths_last_td_date_future")
    if not isinstance(listing, str) or not isinstance(maturity, str):
        raise TypeError("missing catalog dates")
    return date.fromisoformat(listing), datetime.strptime(maturity, "%Y%m%d").date()


_BAR_GRIDS = {1: "one-minute", 5: "five-minute"}


class IfindClient:
    def __init__(
        self,
        refresh_token: str,
        *,
        trusted_cffex_http: bool = False,
        reuse_history_archive: bool = False,
        historical_enumeration: bool = False,
        transport_budget=_BUDGET_UNSET,
    ) -> None:
        validate_transport_budget(transport_budget)
        self._transport_budget = transport_budget
        self._historical_enumeration = historical_enumeration
        self._reuse_history_archive = reuse_history_archive
        self._history_archive: _HistoryArchive | None = None
        self._refresh_token = refresh_token
        self._trusted_cffex_http = trusted_cffex_http
        self._access_token: str | None = None

    def _send(self, endpoint, header, token, payload=None):
        if self._transport_budget is _BUDGET_UNSET:
            return _post(endpoint, header, token, payload)
        return _post(endpoint, header, token, payload, transport_budget=self._transport_budget)

    def _fetch_access_token(self) -> str:
        response = self._send("get_access_token", "refresh_token", self._refresh_token)
        data = response.get("data")
        token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise IfindError("iFinD did not return an access token")
        return token

    def _query(self, endpoint: str, payload: dict) -> dict:
        if self._access_token is None:
            self._access_token = self._fetch_access_token()
        try:
            return self._send(endpoint, "access_token", self._access_token, payload)
        except IfindAuthError:
            self._access_token = self._fetch_access_token()
            return self._send(endpoint, "access_token", self._access_token, payload)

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

    def fetch_contract_day(
        self, trade_date: date, contract: str, *, historical_database: bool = False
    ) -> ContractDaySample:
        product = validate_daily_contract(
            trade_date, contract, historical_database=historical_database
        )
        if not contract.endswith(".CFE"):
            day = trade_date.isoformat()
            response = self._query(
                DAILY_ENDPOINT,
                {
                    "codes": contract,
                    "indicators": ",".join(COMMODITY_DAILY_FIELDS),
                    "startdate": day,
                    "enddate": day,
                    "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
                },
            )
            return _parse_commodity_day_response(
                response, trade_date, contract, _commodity_observed_at()
            )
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
                return self._fetch_day_metadata(
                    trade_date, contract, product, daily_values, historical_database
                )
        raise IfindError("iFinD returned empty, invalid or mismatched daily quotes")

    def fetch_commodity_days(
        self,
        requests,
        *,
        historical_database: bool = False,
    ) -> tuple[ContractDaySample, ...]:
        """Fetch deduplicated (day, commodity vendor contract) pairs in bounded chunks."""
        pairs = set()
        for item in requests:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise ValueError("expected (day, vendor contract) pairs")
            day, contract = item
            if not isinstance(contract, str) or contract.endswith(".CFE"):
                raise ValueError("commodity acquisition requires commodity physical contracts")
            validate_daily_contract(day, contract, historical_database=historical_database)
            pairs.add((day, contract))
        if not pairs:
            return ()

        codes_by_day: dict[date, set[str]] = {}
        for day, code in sorted(pairs):
            codes_by_day.setdefault(day, set()).add(code)
        groups: dict[tuple[str, ...], set[date]] = {}
        for day, codes in sorted(codes_by_day.items()):
            key = tuple(sorted(codes))
            groups.setdefault(key, set()).add(day)

        samples_by_pair: dict[tuple[date, str], ContractDaySample] = {}
        for group_codes, group_days in sorted(groups.items()):
            code_chunks = [
                group_codes[index : index + 10] for index in range(0, len(group_codes), 10)
            ]
            quarter_days: dict[tuple[int, int], list[date]] = {}
            for day in sorted(group_days):
                quarter_days.setdefault((day.year, (day.month - 1) // 3), []).append(day)
            windows = [(days[0], days[-1]) for _, days in sorted(quarter_days.items())]
            for start, end in windows:
                for chunk_codes in code_chunks:
                    chunk_requested = {
                        (day, code)
                        for day in group_days
                        if start <= day <= end
                        for code in chunk_codes
                    } & pairs
                    response = self._query(
                        DAILY_ENDPOINT,
                        {
                            "codes": ",".join(chunk_codes),
                            "indicators": ",".join(COMMODITY_DAILY_FIELDS),
                            "startdate": start.isoformat(),
                            "enddate": end.isoformat(),
                            "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
                        },
                    )
                    try:
                        parsed = _parse_commodity_response(
                            response, chunk_requested, _commodity_observed_at()
                        )
                    except (KeyError, TypeError, ValueError, OverflowError):
                        raise IfindError(
                            "iFinD returned invalid or mismatched commodity daily data"
                        ) from None
                    if samples_by_pair.keys() & parsed.keys():
                        raise IfindError(
                            "iFinD returned duplicate commodity daily coordinates"
                        ) from None
                    samples_by_pair.update(parsed)
        if set(samples_by_pair) != pairs:
            raise IfindError("iFinD returned incomplete commodity daily coverage")
        return tuple(samples_by_pair[pair] for pair in sorted(pairs))

    def _fetch_day_metadata(
        self,
        trade_date: date,
        contract: str,
        product: str,
        daily_values: dict[str, object],
        historical_database: bool,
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
            return self._parse_contract_day(
                trade_date, contract, product, daily_values, table, historical_database
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
        raise IfindError("iFinD returned invalid or mismatched contract day values")

    def fetch_contract_days(
        self,
        trade_date: date,
        contracts: tuple[str, ...],
        *,
        historical_database: bool = False,
    ) -> tuple[ContractDaySample, ...]:
        codes = tuple(sorted(set(contracts)))
        if any(not code.endswith(".CFE") for code in codes):
            if len(codes) != 1:
                raise ValueError("commodity acquisition requires exactly one physical contract")
            return (
                self.fetch_contract_day(
                    trade_date, codes[0], historical_database=historical_database
                ),
            )
        validate_closed_trade_date(trade_date)
        day = trade_date.isoformat()
        daily = self._query(
            DAILY_ENDPOINT,
            {
                "codes": ",".join(codes),
                "indicators": ",".join(FIELDS),
                "startdate": day,
                "enddate": day,
                "functionpara": {"Interval": "D", "Fill": "Omit"},
            },
        )
        basic = self._query(
            BASIC_ENDPOINT,
            {
                "codes": ",".join(codes),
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
            daily_tables = _daily_tables(daily, codes, day)
            basic_tables = _basic_tables(basic, codes, day)
            samples = []
            for code in codes:
                daily_values = {name: _single_value(daily_tables[code], name) for name in FIELDS}
                if all(value is None for value in daily_values.values()):
                    raise ValueError("empty contract day quotes")
                samples.append(
                    self._parse_contract_day(
                        trade_date,
                        code,
                        contract_product(code, reference_date=trade_date),
                        daily_values,
                        basic_tables[code],
                        historical_database,
                    )
                )
            return tuple(samples)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise IfindError("iFinD returned invalid or incomplete contract day rows") from None

    @staticmethod
    def _parse_contract_day(
        trade_date: date,
        contract: str,
        product: str,
        daily_values: dict[str, object],
        table: dict,
        historical_database: bool,
    ) -> ContractDaySample:
        try:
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
                    elif name in MARGIN_RATE_FIELDS:
                        value = float(value) / MARGIN_RATE_FIELDS[name][1]
                    source[name] = FieldSource(
                        endpoint=BASIC_ENDPOINT, source_field=field, unit=unit
                    )
                values[name] = value
            observed_at = datetime.now(UTC)
            row = ContractDayRow.model_validate(
                {
                    "day": trade_date,
                    "product": product,
                    "symbol": contract,
                    "availability": (
                        {
                            name: post_eod_availability(trade_date)[name]
                            if values.get(name) is not None
                            else None
                            for name in DAY_FIELDS
                        }
                        if historical_database
                        else dict.fromkeys(DAY_FIELDS)
                    ),
                    "provenance": source,
                    "missing": {name: "missing" for name, value in values.items() if value is None},
                    **values,
                },
                strict=True,
            )
            return ContractDaySample(
                trade_date=trade_date,
                contract=contract,
                rows=(row,),
                availability_convention=(
                    "database-post-eod-not-real-time-arrival" if historical_database else None
                ),
                observed_at=observed_at if historical_database else None,
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
        raise IfindError("iFinD returned invalid or mismatched contract day values")

    def fetch_execution_costs(
        self,
        trade_date: date,
        contracts: tuple[str, ...],
        *,
        historical_database: bool = False,
    ) -> ExecutionCostSample:
        day = trade_date.isoformat()
        codes = tuple(sorted(contracts))
        fields = (
            "ths_contract_multiplier",
            "ths_transaction_procedure_rate_future",
            "ths_transaction_procedure_fee_future",
            "ths_to_transaction_procedure_rate_future",
            "ths_to_transaction_procedure_fee_future",
        )
        response = self._query(
            BASIC_ENDPOINT,
            {
                "codes": ",".join(codes),
                "indipara": [{"indicator": field, "indiparams": [day]} for field in fields],
            },
        )
        observed_at = datetime.now(UTC)
        known_at = preopen_availability(trade_date) if historical_database else observed_at
        try:
            tables = _basic_tables(response, codes)
            rows = []
            provenance = []
            for code in codes:
                table = tables[code]
                raw_rate = _native_number(table, fields[1])
                raw_fixed = _optional_native_number(table, fields[2])
                raw_close_today_rate = _native_number(table, fields[3])
                raw_close_today_fixed = _optional_native_number(table, fields[4])
                raw_multiplier = _native_number(table, fields[0])
                rate = raw_rate / 1000
                close_today_rate = raw_close_today_rate / 1000
                fixed = 0.0 if raw_fixed is None else raw_fixed
                close_today_fixed = 0.0 if raw_close_today_fixed is None else raw_close_today_fixed
                rows.append(
                    ExecutionCostRow(
                        symbol=code,
                        trading_date=trade_date,
                        known_at=known_at,
                        rate=rate,
                        fixed_per_lot=fixed,
                        multiplier=raw_multiplier,
                        close_rate=rate,
                        close_today_rate=close_today_rate,
                        close_fixed_per_lot=fixed,
                        close_today_fixed_per_lot=close_today_fixed,
                    )
                )
                provenance.append(
                    CostProvenance(
                        symbol=code,
                        trading_date=trade_date,
                        observed_at=observed_at,
                        availability_convention=(
                            "effective-day-pre-open-not-real-time-arrival"
                            if historical_database
                            else "observed-clock"
                        ),
                        raw_rate=raw_rate,
                        raw_close_today_rate=raw_close_today_rate,
                        raw_multiplier=raw_multiplier,
                        raw_fixed_per_lot=raw_fixed,
                        raw_close_today_fixed_per_lot=raw_close_today_fixed,
                        rate_mapping="native/1000",
                        fixed_fee_mapping="null-to-zero" if raw_fixed is None else "native",
                        close_today_fixed_fee_mapping=(
                            "null-to-zero" if raw_close_today_fixed is None else "native"
                        ),
                    )
                )
            return ExecutionCostSample(rows=tuple(rows), provenance=tuple(provenance))
        except (KeyError, TypeError, ValueError, OverflowError):
            raise IfindError(
                "iFinD returned invalid or incomplete execution-cost fields, including fixed fee"
            ) from None

    def _fetch_exchange_enumeration(self, trade_date: date, product: str) -> CatalogEnumeration:
        if self._transport_budget is not _BUDGET_UNSET:
            raise IfindError("transport_budget does not support CFFEX enumeration")
        code = product.removeprefix("CFFEX.")
        if not re.fullmatch(r"[A-Z]{1,3}", code):
            raise ValueError("invalid CFFEX product")
        url = f"http://www.cffex.com.cn/quote_{code}.txt"
        try:
            if not self._trusted_cffex_http:
                raise ValueError("CFFEX plaintext transport requires explicit trust")
            with build_opener(_NoRedirect()).open(url, timeout=20) as response:
                if response.status != 200 or not response.headers.get(
                    "Content-Type", ""
                ).startswith("text/plain"):
                    raise ValueError("invalid CFFEX quote response")
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ValueError("CFFEX quote response exceeded the size limit")
                document = body.decode()
                content_length = int(response.headers["Content-Length"])
                source_modified_at = parsedate_to_datetime(response.headers["Last-Modified"])
            value = CatalogEnumeration(
                source="cffex-exchange-quote",
                day=trade_date,
                product=product,
                source_modified_at=source_modified_at,
                observed_at=datetime.now(UTC),
                document=document,
                content_length=content_length,
                transport_security="explicit-trusted-plaintext-cffex-http",
            )
            proof = hmac.new(
                _ACQUISITION_KEY, _acquisition_payload(value), hashlib.sha256
            ).hexdigest()
            return value.model_copy(update={"acquisition_proof": proof})
        except (
            HTTPException,
            OSError,
            UnicodeError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
        ):
            raise IfindError("iFinD could not acquire a valid CFFEX enumeration") from None

    def _history_zip(self, day: date) -> _HistoryArchive:
        if self._transport_budget is not _BUDGET_UNSET:
            raise IfindError("transport_budget does not support CFFEX enumeration")
        if not self._trusted_cffex_http:
            raise ValueError("CFFEX plaintext transport requires explicit trust")
        url = f"http://www.cffex.com.cn/sj/historysj/{day:%Y%m}/zip/{day:%Y%m}.zip"
        cached = self._history_archive
        if self._reuse_history_archive and cached is not None and cached.url == url:
            if hashlib.sha256(cached.body).hexdigest() != cached.sha256:
                raise ValueError("CFFEX archive digest mismatch")
            return cached
        with build_opener(_NoRedirect()).open(url, timeout=30) as response:
            if response.status != 200:
                raise ValueError("invalid CFFEX archive response")
            body = response.read(MAX_ARCHIVE_BYTES + 1)
            if len(body) > MAX_ARCHIVE_BYTES:
                raise ValueError("CFFEX archive exceeded the size limit")
        return _HistoryArchive(url, body, hashlib.sha256(body).hexdigest(), datetime.now(UTC))

    def _fetch_history_enumeration(self, trade_date: date, product: str) -> CatalogEnumeration:
        code = product.removeprefix("CFFEX.")
        if not re.fullmatch(r"[A-Z]{1,3}", code):
            raise ValueError("invalid CFFEX product")
        csv_name = f"{trade_date:%Y%m%d}_1.csv"
        try:
            source = self._history_zip(trade_date)
            with zipfile.ZipFile(io.BytesIO(source.body)) as archive:
                csv_bytes = archive.read(csv_name)
                source_modified_at = datetime(*archive.getinfo(csv_name).date_time, tzinfo=SHANGHAI)
            document = csv_bytes.decode("gb18030")
            value = CatalogEnumeration(
                source="cffex-history-daily-csv",
                day=trade_date,
                product=product,
                source_modified_at=source_modified_at,
                observed_at=source.observed_at
                if self._reuse_history_archive
                else datetime.now(UTC),
                document=document,
                content_length=len(csv_bytes),
                transport_security="explicit-trusted-plaintext-cffex-http",
                document_format="historical-daily-csv",
                document_encoding="gb18030",
                archive_url=source.url,
                archive_sha256=source.sha256,
                csv_name=csv_name,
            )
            if self._reuse_history_archive:
                self._history_archive = source
            proof = hmac.new(
                _ACQUISITION_KEY, _acquisition_payload(value), hashlib.sha256
            ).hexdigest()
            return value.model_copy(update={"acquisition_proof": proof})
        except (
            HTTPException,
            OSError,
            UnicodeError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
            zipfile.BadZipFile,
        ):
            raise IfindError(
                "iFinD could not acquire a valid CFFEX historical enumeration"
            ) from None

    def fetch_calendar(
        self, start: date, end: date, *, marketcode: str = "212020001"
    ) -> CalendarSample:
        calendar_source(marketcode)
        if start > end:
            raise ValueError("invalid calendar window")
        last_closed_day = datetime.now(SHANGHAI).date() - timedelta(days=1)
        if end > last_closed_day:
            raise ValueError("calendar window must contain only historical dates")
        evidence = []
        trading = set()
        empty_windows = []

        def query_window(first, last, *, track_empty=False):
            cursor = first
            while cursor <= last:
                stop = min(last, date(cursor.year, 12, 31))
                base = {
                    "marketcode": marketcode,
                    "startdate": cursor.isoformat(),
                    "enddate": stop.isoformat(),
                }
                responses = []
                for mode in ("1", "2"):
                    payload = {
                        **base,
                        "functionpara": {
                            "mode": mode,
                            "dateType": "0",
                            "period": "D",
                            "dateFormat": "0",
                        },
                    }
                    response = self._query("get_trade_dates", payload)
                    if not isinstance(response, dict) or response.get("errorcode") != 0:
                        raise IfindError("invalid calendar response")
                    responses.append(response)
                try:
                    values = responses[0]["tables"]["time"]
                    count = responses[1]["tables"]["count"]
                    if not isinstance(values, list) or type(count) is not int or count < 0:
                        raise ValueError("invalid calendar fields")
                    days = [date.fromisoformat(value) for value in values]
                    if (
                        any(
                            not isinstance(value, str) or day.isoformat() != value
                            for value, day in zip(values, days, strict=True)
                        )
                        or days != sorted(set(days))
                        or len(days) != count
                        or any(day < cursor or day > stop for day in days)
                    ):
                        raise ValueError("invalid calendar dates")
                except (KeyError, TypeError, ValueError) as exc:
                    raise IfindError("invalid calendar response") from exc
                trading.update(days)
                if track_empty and not days:
                    empty_windows.append((cursor, stop))
                digest = lambda obj: hashlib.sha256(
                    json.dumps(
                        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    ).encode()
                ).hexdigest()
                evidence.append(
                    CalendarEvidence(
                        start=cursor,
                        end=stop,
                        list_digest=digest(responses[0]),
                        count_digest=digest(responses[1]),
                    )
                )
                cursor = stop + timedelta(days=1)

        query_window(start, end, track_empty=True)
        left_edge, right_edge = start, end

        def ensure_before(day):
            nonlocal left_edge
            floor = day - timedelta(days=366)
            while not any(floor <= value < day for value in trading) and left_edge > floor:
                prior = max(floor, left_edge - timedelta(days=14))
                query_window(prior, left_edge - timedelta(days=1))
                left_edge = prior
            if not any(floor <= value < day for value in trading):
                raise IfindError("calendar lacks previous-session evidence")

        def ensure_after(day):
            nonlocal right_edge
            ceiling = min(day + timedelta(days=366), last_closed_day)
            while not any(day < value <= ceiling for value in trading) and right_edge < ceiling:
                following = min(ceiling, right_edge + timedelta(days=14))
                query_window(right_edge + timedelta(days=1), following)
                right_edge = following
            if not any(day < value <= ceiling for value in trading):
                raise IfindError("calendar lacks following-session evidence")

        ensure_before(start)
        for first, last in empty_windows:
            ensure_before(first)
            ensure_after(last)
        observed = datetime.now(UTC)
        rows = tuple(
            CalendarRow(
                day=day,
                is_trading=day in trading,
                timestamp=observed,
                known_at=observed,
            )
            for day in (start + timedelta(days=n) for n in range((end - start).days + 1))
        )
        return CalendarSample(
            rows=rows,
            marketcode=marketcode,
            evidence=tuple(evidence),
            observed_at=observed,
        )

    def fetch_catalog(
        self, trade_date: date, product: str, *, historical_database: bool = False
    ) -> CatalogSample:
        enumeration = (
            self._fetch_history_enumeration(trade_date, product)
            if historical_database or self._historical_enumeration
            else self._fetch_exchange_enumeration(trade_date, product)
        )
        if not isinstance(enumeration, CatalogEnumeration):
            raise TypeError("catalog completeness requires exchange enumeration evidence")
        if (enumeration.day, enumeration.product) != (trade_date, product):
            raise ValueError("exchange enumeration coordinates differ from the catalog request")
        day = trade_date.isoformat()
        codes = enumeration.contracts
        response = self._query_catalog_lifecycle(codes, day)
        observed_at = datetime.now(UTC)
        declared = (
            post_eod_availability(trade_date)["close"] if historical_database else observed_at
        )
        try:
            rows = self._parse_catalog_rows(response, codes, trade_date, product, declared)
            completeness = CompletenessRow(
                day=trade_date,
                product=product,
                known_at=(
                    declared
                    if historical_database
                    else max(observed_at, enumeration.observed_at, enumeration.source_modified_at)
                ),
            )
            return CatalogSample(
                rows=tuple(rows), completeness=(completeness,), enumerations=(enumeration,)
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            raise IfindError("iFinD returned invalid or incomplete catalog fields") from None

    def _query_catalog_lifecycle(self, codes, day):
        if not codes:
            return {"tables": []}
        return self._query(
            BASIC_ENDPOINT,
            {
                "codes": ",".join(codes),
                "indipara": [
                    {"indicator": "ths_contract_listed_date_future", "indiparams": []},
                    {"indicator": "ths_last_td_date_future", "indiparams": [day]},
                ],
            },
        )

    def _parse_catalog_rows(self, response, codes, trade_date, product, declared):
        tables = _basic_tables(response, codes) if codes else {}
        rows = []
        for code in codes:
            listing, maturity = _catalog_lifecycle_dates(tables[code])
            rows.append(self._catalog_row(code, listing, maturity, trade_date, product, declared))
        return tuple(rows)

    def _catalog_row(self, code, listing, maturity, trade_date, product, declared):
        return CatalogRow(
            day=trade_date,
            symbol=code,
            product=product,
            listing_date=listing,
            maturity_date=maturity,
            known_at=declared,
            field_known_at=dict.fromkeys(
                ("symbol", "product", "listing_date", "maturity_date"),
                declared,
            ),
        )

    def _sector_catalog_rows(self, response, codes, trade_date, product, declared):
        """Keep contracts whose lifecycle contains the trade date; record the rest.

        The vendor answers a date before a listing (a product's launch or the next
        contract on an expiry day) with rows that are not listed yet.
        """
        tables = _basic_tables(response, codes)
        rows = []
        excluded = []
        for code in codes:
            listing, maturity = _catalog_lifecycle_dates(tables[code])
            if listing > trade_date:
                excluded.append((code, "pre_listing"))
            elif maturity < trade_date:
                excluded.append((code, "expired"))
            else:
                rows.append(
                    self._catalog_row(code, listing, maturity, trade_date, product, declared)
                )
        return SectorCatalogSample(tuple(rows), tuple(excluded))

    def fetch_sector_catalog(self, trade_date: date, product: str) -> SectorCatalogSample:
        if type(trade_date) is not date:
            raise TypeError("sector catalog trade date must be a date")
        if product not in SECTOR_BLOCKS:
            raise ValueError("unsupported iFinD sector catalog product")
        if trade_date >= datetime.now(SHANGHAI).date():
            raise ValueError("iFinD sector catalog requires a historical date")
        blockname = SECTOR_BLOCKS[product]
        response = self._query(
            "data_pool",
            {
                "reportname": "p03291",
                "functionpara": {
                    "date": trade_date.strftime("%Y%m%d"),
                    "blockname": blockname,
                    "iv_type": "allcontract",
                },
                "outputpara": SECTOR_OUTPUTPARA,
            },
        )
        try:
            contracts = _parse_sector_table(response, trade_date, product)
            basic_response = self._query_catalog_lifecycle(contracts, trade_date.isoformat())
            observed_at = datetime.now(UTC)
            return self._sector_catalog_rows(
                basic_response, contracts, trade_date, product, observed_at
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            raise IfindError("iFinD returned invalid or incomplete catalog fields") from None

    def _fetch_minute_batch(self, codes, windows, interval, *, index, historical_database):
        """Decode an exact rectangle of code/day pairs planned by the provider."""
        params = {"Interval": str(interval), "CPS": "no", "Fill": "Original"}
        start, end = windows[0][0], windows[-1][1]
        if len(windows) > 1:
            params.update(startTime=start.strftime("%H:%M:%S"), endTime=end.strftime("%H:%M:%S"))
        response = self._query(
            "high_frequency",
            {
                "codes": ",".join(codes),
                "indicators": ",".join(FIELDS),
                "starttime": start.strftime("%Y-%m-%d %H:%M:%S"),
                "endtime": end.strftime("%Y-%m-%d %H:%M:%S"),
                "functionpara": params,
            },
        )
        observed = datetime.now(UTC) if historical_database else None
        samples = {}
        try:
            tables = response["tables"]
            if not isinstance(tables, list) or len(tables) != len(codes):
                raise ValueError
            seen = set()
            for series in tables:
                code = series["thscode"]
                if code not in codes or code in seen:
                    raise ValueError
                seen.add(code)
                times = series["time"]
                fields = [series["table"][name] for name in FIELDS]
                if not all(isinstance(column, list) for column in (times, *fields)):
                    raise ValueError
                days = {left.date(): [] for left, _ in windows}
                for stamp, *values in zip(times, *fields, strict=True):
                    bar = PriceBar(
                        timestamp=_exchange_time(stamp), **dict(zip(FIELDS, values, strict=True))
                    )
                    days[bar.timestamp.date()].append(bar)
                for left, right in windows:
                    day = left.date()
                    args = {
                        "trade_date": day,
                        "start": left,
                        "end": right,
                        "rows": tuple(days[day]),
                        "availability_convention": (
                            "historical-viewpoint-bar-end-not-real-time-arrival"
                            if historical_database
                            else None
                        ),
                        "observed_at": observed,
                    }
                    samples[day, code] = (
                        IndexBars(index=code, product=INDEX_PRODUCTS.get(code), **args)
                        if index
                        else Bars(contract=code, interval=interval, **args)
                    )
        except (KeyError, TypeError, ValueError, OverflowError):
            raise IfindError("iFinD returned invalid or incomplete minute batch") from None
        return samples

    def fetch_bars(
        self,
        trade_date: date,
        contract: str,
        start: datetime,
        end: datetime,
        *,
        historical_database: bool = False,
        interval: int = 5,
    ) -> Bars:
        if interval not in (1, 5):
            raise ValueError(f"unsupported contract-bar interval {interval!r}; expected 1 or 5")
        validate_interval(trade_date, start, end, interval)
        response = self._query(
            "high_frequency",
            {
                "codes": contract,
                "indicators": ",".join(FIELDS),
                "starttime": start.strftime("%Y-%m-%d %H:%M:%S"),
                "endtime": end.strftime("%Y-%m-%d %H:%M:%S"),
                "functionpara": {"Interval": str(interval), "CPS": "no", "Fill": "Original"},
            },
        )
        detail = ""
        try:
            (series,) = response["tables"]
            if series["thscode"] != contract:
                raise ValueError("unexpected contract")
            times = series["time"]
            table = series["table"]
            if isinstance(table, dict):
                missing = [
                    field
                    for field in FIELDS
                    if table.get(field) is None
                    or (isinstance(table[field], list) and any(v is None for v in table[field]))
                ]
                if missing:
                    raise IfindError(f"iFinD returned missing bar fields: {', '.join(missing)}")
            fields = [table[field] for field in FIELDS]
            if not isinstance(times, list) or any(
                not isinstance(column, list) for column in fields
            ):
                raise TypeError("unexpected column shape")
            rows = tuple(
                PriceBar(timestamp=_exchange_time(time), **dict(zip(FIELDS, values, strict=True)))
                for time, *values in zip(times, *fields, strict=True)
            )
            outside = next(
                (bar.timestamp for bar in rows if not start <= bar.timestamp <= end), None
            )
            if outside is not None:
                detail = f": bar {outside.isoformat()} outside requested bounds"
                raise ValueError("bar outside requested interval")
            return Bars(
                trade_date=trade_date,
                contract=contract,
                interval=interval,
                start=start,
                end=end,
                rows=rows,
                availability_convention=(
                    "historical-viewpoint-bar-end-not-real-time-arrival"
                    if historical_database
                    else None
                ),
                observed_at=datetime.now(UTC) if historical_database else None,
            )
        except (KeyError, TypeError, ValueError):
            pass
        raise IfindError(
            f"iFinD returned invalid or mismatched {_BAR_GRIDS[interval]} bars{detail}"
        )

    def fetch_index_bars(
        self,
        trade_date: date,
        index: str,
        product: str,
        start: datetime,
        end: datetime,
        *,
        historical_database: bool = False,
    ) -> IndexBars:
        validate_interval(trade_date, start, end)
        response = self._query(
            "high_frequency",
            {
                "codes": index,
                "indicators": ",".join(FIELDS),
                "starttime": start.strftime("%Y-%m-%d %H:%M:%S"),
                "endtime": end.strftime("%Y-%m-%d %H:%M:%S"),
                "functionpara": {"Interval": "5", "CPS": "no", "Fill": "Original"},
            },
        )
        try:
            (series,) = response["tables"]
            if series["thscode"] != index:
                raise ValueError("unexpected index")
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
            return IndexBars(
                trade_date=trade_date,
                index=index,
                product=product,
                start=start,
                end=end,
                rows=rows,
                availability_convention=(
                    "historical-viewpoint-bar-end-not-real-time-arrival"
                    if historical_database
                    else None
                ),
                observed_at=datetime.now(UTC) if historical_database else None,
            )
        except (KeyError, TypeError, ValueError):
            pass
        raise IfindError("iFinD returned invalid or mismatched index bars")


def _commodity_observed_at() -> datetime:
    return datetime.now(UTC)


def _parse_commodity_day_response(
    response: dict, trade_date: date, contract: str, observed_at: datetime
) -> ContractDaySample:
    """Parse one restricted historical response with an independently supplied acquisition clock."""
    try:
        validate_daily_contract(trade_date, contract)
        tables = response["tables"]
        if not isinstance(tables, list) or len(tables) != 1:
            raise ValueError("expected exactly one commodity table")
        series = tables[0]
        if series["thscode"] != contract or series["time"] != [trade_date.isoformat()]:
            raise ValueError("commodity response coordinates differ from the request")
        samples = _parse_commodity_response(response, {(trade_date, contract)}, observed_at)
        return samples[(trade_date, contract)]
    except (KeyError, TypeError, ValueError, OverflowError):
        raise IfindError("iFinD returned invalid or mismatched commodity daily data") from None


def _parse_commodity_response(
    response: dict,
    requested: set[tuple[date, str]] | frozenset[tuple[date, str]],
    observed_at: datetime,
) -> dict[tuple[date, str], ContractDaySample]:
    if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        raise ValueError("commodity acquisition clock must be timezone-aware")
    products = {pair: validate_daily_contract(*pair) for pair in requested}
    response_sha256 = hashlib.sha256(
        json.dumps(response, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    tables = response["tables"]
    if not isinstance(tables, list):
        raise TypeError("expected commodity tables")
    samples: dict[tuple[date, str], ContractDaySample] = {}
    for series in tables:
        if not isinstance(series, dict):
            raise TypeError("expected commodity series object")
        code = series["thscode"]
        times = series["time"]
        table = series["table"]
        if not isinstance(code, str) or not isinstance(times, list) or not isinstance(table, dict):
            raise TypeError("invalid commodity series shape")
        if table.keys() != set(COMMODITY_DAILY_FIELDS):
            raise ValueError("commodity response fields differ from the request")
        if any(
            not isinstance(table[name], list) or len(table[name]) != len(times)
            for name in COMMODITY_DAILY_FIELDS
        ):
            raise ValueError("commodity field length differs from time axis")
        days = []
        for text in times:
            if not isinstance(text, str):
                raise TypeError("commodity time entry must be a date string")
            day = date.fromisoformat(text)
            if day.isoformat() != text:
                raise ValueError("commodity time entry must be a canonical ISO date")
            days.append(day)
        for index, day in enumerate(days):
            pair = (day, code)
            if pair not in products:
                continue
            if pair in samples:
                raise ValueError("duplicate requested commodity coordinate")
            raw = {name: table[name][index] for name in COMMODITY_DAILY_FIELDS}
            samples[pair] = _commodity_sample_from_values(
                day, code, products[pair], raw, observed_at, response_sha256
            )
    if samples.keys() != set(products):
        raise ValueError("missing requested commodity coordinates")
    return samples


def _commodity_sample_from_values(
    trade_date: date,
    contract: str,
    product: str,
    raw: dict[str, object],
    observed_at: datetime,
    response_sha256: str,
) -> ContractDaySample:
    if any(raw[name] is None for name in (*FIELDS, "openInterest")):
        raise ValueError("commodity response is missing required values")
    numbers = {name: _native_value(value) for name, value in raw.items() if value is not None}
    if any(numbers[name] <= 0 for name in ("open", "high", "low", "close")):
        raise ValueError("commodity prices must be positive")
    if raw["settlement"] is not None and numbers["settlement"] <= 0:
        raise ValueError("commodity settlement must be positive")
    if any(numbers[name] < 0 for name in ("volume", "openInterest")):
        raise ValueError("commodity volume or open interest is negative")
    amount = numbers.get("amount")
    if amount is not None and amount < 0:
        raise ValueError("commodity amount is negative")
    values = {
        "open": numbers["open"],
        "high": numbers["high"],
        "low": numbers["low"],
        "close": numbers["close"],
        "volume": numbers["volume"],
        "open_interest": numbers["openInterest"],
        "settle": numbers.get("settlement"),
        "listing_date": None,
        "maturity_date": None,
        "multiplier": None,
        **dict.fromkeys(MARGIN_RATE_FIELDS),
    }
    source_fields = {
        "open": "open",
        "high": "high",
        "low": "low",
        "close": "close",
        "volume": "volume",
        "open_interest": "openInterest",
        "settle": "settlement",
    }
    row = ContractDayRow(
        day=trade_date,
        product=product,
        symbol=contract,
        **values,
        availability={
            name: observed_at if values[name] is not None else None for name in DAY_FIELDS
        },
        provenance={
            name: FieldSource(endpoint=DAILY_ENDPOINT, source_field=source, unit="ifind-native")
            for name, source in source_fields.items()
            if values[name] is not None
        },
        missing={name: "missing" for name, value in values.items() if value is None},
    )
    return ContractDaySample(
        trade_date=trade_date,
        contract=contract,
        rows=(row,),
        observed_at=observed_at,
        amount=amount,
        amount_source=(
            FieldSource(endpoint=DAILY_ENDPOINT, source_field="amount", unit="ifind-native")
            if amount is not None
            else None
        ),
        amount_available_at=observed_at if amount is not None else None,
        response_sha256=response_sha256,
    )


def _daily_tables(response: dict, contracts: tuple[str, ...], day: str) -> dict[str, dict]:
    if not contracts or len(set(contracts)) != len(contracts):
        raise ValueError("expected a nonempty unique candidate set")
    tables = response["tables"]
    if not isinstance(tables, list):
        raise TypeError("expected daily-data tables")
    result = {}
    for series in tables:
        code = series["thscode"]
        if code not in contracts or code in result or series["time"] != [day]:
            raise ValueError("unexpected or duplicate daily-data contract")
        result[code] = series["table"]
    if result.keys() != set(contracts):
        raise ValueError("incomplete daily-data candidate coverage")
    return result


def _basic_tables(
    response: dict, contracts: tuple[str, ...], day: str | None = None
) -> dict[str, dict]:
    if not contracts or len(set(contracts)) != len(contracts):
        raise ValueError("expected a nonempty unique candidate set")
    tables = response["tables"]
    if not isinstance(tables, list):
        raise TypeError("expected basic-data tables")
    result = {}
    for series in tables:
        code = series["thscode"]
        table = series["table"]
        if code not in contracts or code in result or not isinstance(table, dict):
            raise ValueError("unexpected or duplicate basic-data contract")
        if day is not None and series.get("time") not in (None, [day]):
            raise ValueError("unexpected basic-data date")
        result[code] = table
    if result.keys() != set(contracts):
        raise ValueError("incomplete basic-data candidate coverage")
    return result


def _parse_sector_table(response: dict, trade_date: date, product: str) -> tuple[str, ...]:
    tables = response["tables"]
    if not isinstance(tables, list) or len(tables) != 1:
        raise ValueError("expected one sector table")
    table = tables[0]["table"]
    if not isinstance(table, dict) or set(table) != set(SECTOR_FIELDS):
        raise ValueError("invalid sector table fields")
    if (
        any(not isinstance(table[name], list) for name in SECTOR_FIELDS)
        or len({len(table[name]) for name in SECTOR_FIELDS}) != 1
    ):
        raise ValueError("invalid sector table columns")
    raw_codes = table[SECTOR_FIELDS[1]]
    dates = table[SECTOR_FIELDS[0]]
    if not raw_codes:
        raise ValueError("empty sector contract list")
    day_text = trade_date.strftime("%Y/%m/%d")
    if any(not isinstance(value, str) or value != day_text for value in dates):
        raise ValueError("sector constituent date differs from the requested date")
    if len(set(raw_codes)) != len(raw_codes):
        raise ValueError("duplicate sector contract code")
    contracts = []
    for code in raw_codes:
        parsed = sector_contract_code(code, product, reference_date=trade_date)
        if parsed is not None:
            contracts.append(parsed)
    if not contracts:
        raise ValueError("empty sector contract list after mixed exclusion")
    return tuple(sorted(contracts))


def _optional_native_number(table: dict, field: str) -> float | None:
    if _single_value(table, field) is None:
        return None
    return _native_number(table, field)


def _native_number(table: dict, field: str) -> float:
    return _native_value(_single_value(table, field))


def _native_value(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("expected a finite native numeric field")
    return float(value)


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
