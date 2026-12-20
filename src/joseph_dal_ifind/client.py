"""Minimal transport and response mapping for the official iFinD HTTPS API."""

import hashlib
import hmac
import io
import json
import math
import re
import zipfile
from datetime import UTC, date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import NamedTuple
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .calendar import (
    CalendarArchive,
    CalendarArchiveEntry,
    CalendarRow,
    CalendarSample,
    _directory_digest,
)
from .catalog import (
    _ACQUISITION_KEY,
    CatalogEnumeration,
    CatalogRow,
    CatalogSample,
    CompletenessRow,
    _acquisition_payload,
)
from .contract_day import (
    SHANGHAI,
    ContractDayRow,
    ContractDaySample,
    FieldSource,
    contract_product,
    post_eod_availability,
    post_eod_clock,
    preopen_availability,
    validate_closed_trade_date,
)
from .costs import CostProvenance, ExecutionCostRow, ExecutionCostSample
from .model import Bars, CandidateSet, ContractList, IndexBars, PriceBar, validate_interval

BASE_URL = "https://quantapi.51ifind.com/api/v1/"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
FIELDS = ("open", "high", "low", "close", "volume")
DAILY_ENDPOINT = "cmd_history_quotation"
BASIC_ENDPOINT = "basic_data_service"
MARGIN_AMOUNT = "ths_trade_deposit_future"
MARGIN_PERCENT = "ths_contract_short_deposit_future"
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


class _HistoryArchive(NamedTuple):
    url: str
    body: bytes
    sha256: str
    observed_at: datetime


class IfindClient:
    def __init__(
        self,
        refresh_token: str,
        *,
        trusted_cffex_http: bool = False,
        reuse_history_archive: bool = False,
    ) -> None:
        self._reuse_history_archive = reuse_history_archive
        self._history_archive: _HistoryArchive | None = None
        self._refresh_token = refresh_token
        self._trusted_cffex_http = trusted_cffex_http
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

    def fetch_contract_day(
        self, trade_date: date, contract: str, *, historical_database: bool = False
    ) -> ContractDaySample:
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
                return self._fetch_day_metadata(
                    trade_date, contract, product, daily_values, historical_database
                )
        raise IfindError("iFinD returned empty, invalid or mismatched daily quotes")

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
        raise IfindError("iFinD returned invalid or mismatched contract-day values")

    def fetch_contract_days(
        self,
        trade_date: date,
        contracts: tuple[str, ...],
        *,
        historical_database: bool = False,
        include_margin: bool = False,
    ) -> tuple[ContractDaySample, ...]:
        if type(include_margin) is not bool:
            raise TypeError("include_margin must be a boolean")
        codes = tuple(sorted(set(contracts)))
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
                ]
                + [
                    {"indicator": field, "indiparams": [day]}
                    for field in ((MARGIN_AMOUNT, MARGIN_PERCENT) if include_margin else ())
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
                    raise ValueError("empty contract-day quotes")
                samples.append(
                    self._parse_contract_day(
                        trade_date,
                        code,
                        contract_product(code),
                        daily_values,
                        basic_tables[code],
                        historical_database,
                        include_margin=include_margin,
                    )
                )
            return tuple(samples)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise IfindError("iFinD returned invalid or incomplete contract-day rows") from None

    @staticmethod
    def _parse_contract_day(
        trade_date: date,
        contract: str,
        product: str,
        daily_values: dict[str, object],
        table: dict,
        historical_database: bool,
        *,
        include_margin: bool = False,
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
                    source[name] = FieldSource(
                        endpoint=BASIC_ENDPOINT, source_field=field, unit=unit
                    )
                values[name] = value
            if include_margin:
                amount = _native_number(table, MARGIN_AMOUNT)
                rate = _native_number(table, MARGIN_PERCENT) / 100
                settle = _native_number(table, BASIC_DAY_FIELDS["settle"][0])
                multiplier = _native_number(table, BASIC_DAY_FIELDS["multiplier"][0])
                if min(amount, rate, settle, multiplier) <= 0 or not math.isclose(
                    amount, settle * multiplier * rate, rel_tol=1e-9
                ):
                    raise ValueError("inconsistent contract margin")
                values["margin_rate"] = rate
                source["margin_rate"] = FieldSource(
                    endpoint=BASIC_ENDPOINT, source_field=MARGIN_PERCENT, unit="ratio"
                )
            observed_at = datetime.now(UTC)
            clock = post_eod_clock(trade_date) if historical_database else None
            row = ContractDayRow.model_validate(
                {
                    "day": trade_date,
                    "product": product,
                    "symbol": contract,
                    "availability": {
                        name: clock if value is not None else None for name, value in values.items()
                    },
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
        raise IfindError("iFinD returned invalid or mismatched contract-day values")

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

    def fetch_calendar(self, start: date, end: date) -> CalendarSample:
        archives = []
        captures = []
        try:
            if start > end or end >= date.today().replace(day=1):
                raise ValueError("select a bounded closed historical calendar window")
            month = (start - timedelta(days=1)).replace(day=1)
            while month <= end:
                source = self._history_zip(month)
                captures.append(source.observed_at)
                with zipfile.ZipFile(io.BytesIO(source.body)) as archive:
                    infos = [
                        info
                        for info in archive.infolist()
                        if re.fullmatch(r"[0-9]{8}_1\.csv", info.filename)
                    ]
                    if not infos:
                        raise ValueError("CFFEX calendar archive has no daily files")
                    entries = tuple(
                        sorted(
                            (
                                CalendarArchiveEntry(
                                    path=info.filename,
                                    sha256=hashlib.sha256(archive.read(info)).hexdigest(),
                                    size=info.file_size,
                                    crc32=f"{info.CRC:08x}",
                                    compressed_size=info.compress_size,
                                    header_offset=info.header_offset,
                                    source_modified_at=datetime(*info.date_time, tzinfo=SHANGHAI),
                                )
                                for info in infos
                            ),
                            key=lambda entry: entry.path,
                        )
                    )
                    trading_days = tuple(
                        sorted(
                            date(
                                int(entry.path[:4]),
                                int(entry.path[4:6]),
                                int(entry.path[6:8]),
                            )
                            for entry in entries
                        )
                    )
                    source_modified_at = max(entry.source_modified_at for entry in entries)
                archives.append(
                    CalendarArchive(
                        month=month,
                        url=source.url,
                        sha256=source.sha256,
                        source_modified_at=source_modified_at,
                        trading_days=trading_days,
                        entries=entries,
                        directory_sha256=_directory_digest(entries),
                        zip_bytes=source.body,
                    )
                )
                if self._reuse_history_archive:
                    self._history_archive = source
                month = date(
                    month.year + (month.month == 12), 1 if month.month == 12 else month.month + 1, 1
                )
            trading = {value for archive in archives for value in archive.trading_days}

            def calendar_row(day: date) -> CalendarRow:
                previous_sessions = [value for value in trading if value < day]
                if not previous_sessions:
                    raise ValueError("calendar lacks previous-session evidence")
                previous_session = max(previous_sessions)
                clock = datetime.combine(previous_session, time(18, 0), SHANGHAI)
                return CalendarRow(
                    day=day, is_trading=day in trading, timestamp=clock, known_at=clock
                )

            rows = tuple(
                calendar_row(day)
                for day in (
                    start + timedelta(days=offset) for offset in range((end - start).days + 1)
                )
            )
            return CalendarSample(
                rows=rows,
                archives=tuple(archives),
                observed_at=max(captures) if self._reuse_history_archive else datetime.now(UTC),
            )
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
            raise IfindError("iFinD could not acquire a valid CFFEX calendar") from None

    def fetch_catalog(
        self, trade_date: date, product: str, *, historical_database: bool = False
    ) -> CatalogSample:
        enumeration = (
            self._fetch_history_enumeration(trade_date, product)
            if historical_database
            else self._fetch_exchange_enumeration(trade_date, product)
        )
        if not isinstance(enumeration, CatalogEnumeration):
            raise TypeError("catalog completeness requires exchange enumeration evidence")
        if (enumeration.day, enumeration.product) != (trade_date, product):
            raise ValueError("exchange enumeration coordinates differ from the catalog request")
        day = trade_date.isoformat()
        codes = enumeration.contracts
        response = (
            self._query(
                BASIC_ENDPOINT,
                {
                    "codes": ",".join(codes),
                    "indipara": [
                        {"indicator": "ths_contract_listed_date_future", "indiparams": []},
                        {"indicator": "ths_last_td_date_future", "indiparams": [day]},
                    ],
                },
            )
            if codes
            else {"tables": []}
        )
        observed_at = datetime.now(UTC)
        declared = (
            post_eod_availability(trade_date)["close"] if historical_database else observed_at
        )
        try:
            tables = _basic_tables(response, codes) if codes else {}
            rows = []
            for code in codes:
                table = tables[code]
                listing = _single_value(table, "ths_contract_listed_date_future")
                maturity = _single_value(table, "ths_last_td_date_future")
                if not isinstance(listing, str) or not isinstance(maturity, str):
                    raise TypeError("missing catalog dates")
                rows.append(
                    CatalogRow(
                        day=trade_date,
                        symbol=code,
                        product=product,
                        listing_date=date.fromisoformat(listing),
                        maturity_date=datetime.strptime(maturity, "%Y%m%d").date(),
                        known_at=declared,
                        field_known_at=dict.fromkeys(
                            ("symbol", "product", "listing_date", "maturity_date"),
                            declared,
                        ),
                    )
                )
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

    def fetch_bars(
        self,
        trade_date: date,
        contract: str,
        start: datetime,
        end: datetime,
        *,
        historical_database: bool = False,
    ) -> Bars:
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
            return Bars(
                trade_date=trade_date,
                contract=contract,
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
        raise IfindError("iFinD returned invalid or mismatched five-minute bars")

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


def _optional_native_number(table: dict, field: str) -> float | None:
    if _single_value(table, field) is None:
        return None
    return _native_number(table, field)


def _native_number(table: dict, field: str) -> float:
    value = _single_value(table, field)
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
