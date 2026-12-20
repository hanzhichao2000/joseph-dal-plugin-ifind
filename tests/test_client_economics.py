import hashlib
import hmac
import io
import zipfile
from datetime import UTC, date, datetime
from typing import ClassVar

import pytest

from joseph_dal_ifind import client
from joseph_dal_ifind.catalog import (
    _ACQUISITION_KEY,
    CatalogEnumeration,
    _acquisition_payload,
)

DAY = date(2026, 12, 11)
HISTORY_DAY = date(2022, 7, 20)
CODES = ("IF2612.CFE", "IF2701.CFE")


def economic_response(fixed=0.0, rate=0.023, multiplier=300.0):
    fields = {
        "ths_contract_multiplier": [multiplier],
        "ths_transaction_procedure_rate_future": [rate],
        "ths_transaction_procedure_fee_future": [fixed],
        "ths_to_transaction_procedure_rate_future": [rate * 10 if rate is not None else None],
        "ths_to_transaction_procedure_fee_future": [fixed],
    }
    return {
        "errorcode": 0,
        "tables": [{"thscode": code, "table": dict(fields)} for code in reversed(CODES)],
    }


def catalog_response():
    return {
        "errorcode": 0,
        "tables": [
            {
                "thscode": code,
                "table": {
                    "ths_contract_listed_date_future": ["2026-04-20"],
                    "ths_last_td_date_future": ["20261218"],
                },
            }
            for code in CODES
        ],
    }


def quote_document():
    return (
        "instrument,openprice,highest,lowest,lastprice,updown,bprice,bamount,sprice,samount,volume,position\n"
        "IF2612,100,110,90,100,0,99,1,101,1,10,20\n"
        "IF2701,100,110,90,100,0,99,1,101,1,10,20\n"
    )


def enumeration():
    document = quote_document()
    value = CatalogEnumeration(
        source="cffex-exchange-quote",
        day=DAY,
        product="CFFEX.IF",
        source_modified_at=datetime.fromisoformat("2026-12-11T08:52:56+00:00"),
        observed_at=datetime.fromisoformat("2026-12-13T00:00:00+00:00"),
        document=document,
        content_length=len(document.encode()),
        transport_security="explicit-trusted-plaintext-cffex-http",
    )
    proof = hmac.new(_ACQUISITION_KEY, _acquisition_payload(value), hashlib.sha256).hexdigest()
    return value.model_copy(update={"acquisition_proof": proof})


def historical_document():
    header = "合约代码,今开盘,最高价,最低价,成交量,成交金额,持仓量,持仓变化,今收盘,今结算,前结算,涨跌1,涨跌2,Delta"
    return (
        header
        + "\nIF2208,1,2,3,4,5,6,7,8,9,10,11,12,--"
        + "\nIF2209,1,2,3,4,5,6,7,8,9,10,11,12,--"
        + "\n小计,1,2,3,4,5,6,7,8,9,10,11,12,--"
    )


def historical_enumeration(document=None, product="CFFEX.IF"):
    document = historical_document() if document is None else document
    value = CatalogEnumeration(
        source="cffex-history-daily-csv",
        day=HISTORY_DAY,
        product=product,
        source_modified_at=datetime(2022, 7, 29, tzinfo=UTC),
        observed_at=datetime.now(UTC),
        document=document,
        content_length=len(document.encode("gb18030")),
        transport_security="explicit-trusted-plaintext-cffex-http",
        document_format="historical-daily-csv",
        document_encoding="gb18030",
        archive_url="http://www.cffex.com.cn/sj/historysj/202207/zip/202207.zip",
        archive_sha256="a" * 64,
        csv_name="20220720_1.csv",
    )
    proof = hmac.new(_ACQUISITION_KEY, _acquisition_payload(value), hashlib.sha256).hexdigest()
    return value.model_copy(update={"acquisition_proof": proof})


def historical_catalog_response():
    return {
        "errorcode": 0,
        "tables": [
            {
                "thscode": code,
                "table": {
                    "ths_contract_listed_date_future": ["2021-08-20"],
                    "ths_last_td_date_future": ["20220819"],
                },
            }
            for code in ("IF2208.CFE", "IF2209.CFE")
        ],
    }


def test_batched_cost_mapping_normalizes_units_and_keeps_explicit_zero(monkeypatch):
    def query(self, endpoint, payload):
        assert endpoint == client.BASIC_ENDPOINT
        assert payload["codes"] == ",".join(CODES)
        assert len(payload["indipara"]) == 5
        return economic_response()

    monkeypatch.setattr(client.IfindClient, "_query", query)

    sample = client.IfindClient("unused").fetch_execution_costs(DAY, CODES)

    assert [row.symbol for row in sample.rows] == list(CODES)
    for row in sample.rows:
        assert row.known_at is not None
        assert row.rate == 0.000023
        assert row.close_rate == 0.000023
        assert row.close_today_rate == pytest.approx(0.00023)
        assert row.fixed_per_lot == row.close_fixed_per_lot == 0.0
        assert row.close_today_fixed_per_lot == 0.0
        assert row.multiplier == 300.0


def test_null_fixed_fee_normalizes_to_zero_with_raw_provenance(monkeypatch):
    monkeypatch.setattr(
        client.IfindClient,
        "_query",
        lambda *args: economic_response(fixed=None),
    )

    sample = client.IfindClient("unused").fetch_execution_costs(DAY, CODES)

    for row, provenance in zip(sample.rows, sample.provenance, strict=True):
        assert row.fixed_per_lot == row.close_fixed_per_lot == 0.0
        assert row.close_today_fixed_per_lot == 0.0
        assert row.rate == 0.000023
        assert row.close_today_rate == pytest.approx(0.00023)
        assert provenance.raw_fixed_per_lot is None
        assert provenance.raw_close_today_fixed_per_lot is None
        assert provenance.fixed_fee_mapping == "null-to-zero"
        assert provenance.close_today_fixed_fee_mapping == "null-to-zero"


def test_historical_cost_clock_is_distinct_from_observation(monkeypatch):
    monkeypatch.setattr(
        client.IfindClient,
        "_query",
        lambda *args: economic_response(fixed=None),
    )

    sample = client.IfindClient("unused").fetch_execution_costs(
        DAY, CODES, historical_database=True
    )

    for row, provenance in zip(sample.rows, sample.provenance, strict=True):
        assert row.known_at.isoformat() == "2026-12-11T09:00:00+08:00"
        assert provenance.observed_at > row.known_at
        assert provenance.availability_convention == (
            "effective-day-pre-open-not-real-time-arrival"
        )


@pytest.mark.parametrize(
    "response",
    [
        economic_response(fixed=0.0, rate=0.0),
        economic_response(fixed=None, rate=None),
        economic_response(fixed=0.0, rate=None),
        economic_response(fixed=None, rate=0.0),
        economic_response(fixed=-1.0),
        economic_response(rate=-0.023),
        economic_response(rate=float("nan")),
        economic_response(multiplier=0.0),
    ],
)
def test_invalid_economic_pairs_fail_closed(monkeypatch, response):
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: response)

    with pytest.raises(client.IfindError, match="invalid or incomplete"):
        client.IfindClient("unused").fetch_execution_costs(DAY, CODES)


def test_batched_catalog_requires_every_complete_candidate(monkeypatch):
    monkeypatch.setattr(
        client.IfindClient,
        "_fetch_exchange_enumeration",
        lambda *args: enumeration(),
    )
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: catalog_response())

    sample = client.IfindClient("unused", trusted_cffex_http=True).fetch_catalog(DAY, "CFFEX.IF")

    assert len(sample.rows) == 2
    assert len(sample.completeness) == 1
    assert sample.completeness[0].product == "CFFEX.IF"
    assert all(row.known_at == sample.completeness[0].known_at for row in sample.rows)


def test_batched_catalog_rejects_missing_candidate(monkeypatch):
    response = catalog_response()
    response["tables"].pop()
    monkeypatch.setattr(
        client.IfindClient,
        "_fetch_exchange_enumeration",
        lambda *args: enumeration(),
    )
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: response)

    with pytest.raises(client.IfindError, match="invalid or incomplete"):
        client.IfindClient("unused", trusted_cffex_http=True).fetch_catalog(DAY, "CFFEX.IF")


def test_caller_supplied_subset_cannot_assert_catalog_completeness(monkeypatch):
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: catalog_response())

    with pytest.raises(TypeError):
        client.IfindClient("unused", trusted_cffex_http=True).fetch_catalog(
            DAY, "CFFEX.IF", CODES[:1]
        )


def test_cffex_plaintext_transport_requires_explicit_trust(monkeypatch):
    monkeypatch.setattr(
        client, "build_opener", lambda *args: pytest.fail("unexpected network access")
    )

    with pytest.raises(client.IfindError):
        client.IfindClient("unused")._fetch_exchange_enumeration(DAY, "CFFEX.IF")


def test_cffex_response_metadata_is_read_from_transport(monkeypatch):
    body = quote_document().encode()

    class Response:
        status = 200
        headers: ClassVar[dict[str, str]] = {
            "Content-Type": "text/plain",
            "Content-Length": str(len(body)),
            "Last-Modified": "Fri, 11 Dec 2026 08:52:56 GMT",
        }

        def read(self, limit):
            return body[:limit]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(client, "build_opener", lambda *args: Opener())

    result = client.IfindClient("unused", trusted_cffex_http=True)._fetch_exchange_enumeration(
        DAY, "CFFEX.IF"
    )

    assert result.contracts == CODES
    assert result.content_length == len(body)


def test_repacked_historical_member_keeps_its_timestamp_and_trade_day():
    raw = historical_enumeration().model_dump()
    raw["source_modified_at"] = datetime(2022, 9, 1, tzinfo=UTC)
    raw["observed_at"] = datetime(2022, 9, 2, tzinfo=UTC)
    item = CatalogEnumeration.model_validate(raw)
    assert item.source_modified_at == raw["source_modified_at"]
    assert item.observed_at == raw["observed_at"]
    assert item.day == HISTORY_DAY
    assert item.contracts == ("IF2208.CFE", "IF2209.CFE")
    for change in (
        {"source_modified_at": datetime(2022, 7, 19, tzinfo=UTC)},
        {"observed_at": datetime(2022, 8, 31, tzinfo=UTC)},
        {"archive_url": raw["archive_url"].replace("202207", "202209")},
        {"csv_name": "20220719_1.csv"},
    ):
        with pytest.raises(ValueError):
            CatalogEnumeration.model_validate(raw | change)


def test_historical_volatility_column_requires_exact_header_and_row_width():
    header_only = historical_document().replace("Delta", "隐含波动率(%),Delta")
    wide = header_only.replace(",--", ",--,--")
    assert historical_enumeration(wide).contracts == ("IF2208.CFE", "IF2209.CFE")
    for invalid in (header_only, wide.replace("隐含波动率(%)", "unknown")):
        with pytest.raises(ValueError, match="historical"):
            historical_enumeration(invalid)


def test_historical_t_product_allows_other_t_prefixes():
    document = (
        historical_document()
        .replace("IF2208", "TF2208")
        .replace("IF2209", "T2209")
        .replace("小计", "TS2212")
    )
    value = historical_enumeration(document, product="CFFEX.T")
    assert value.contracts == ("T2209.CFE",)


def test_historical_malformed_target_product_row_is_rejected():
    document = historical_document().replace("IF2209", "IF2207X")

    with pytest.raises(ValueError, match="historical row"):
        historical_enumeration(document)


def test_historical_catalog_uses_post_eod_and_archive_evidence(monkeypatch):
    monkeypatch.setattr(
        client.IfindClient,
        "_fetch_history_enumeration",
        lambda *args: historical_enumeration(),
    )
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: historical_catalog_response())

    sample = client.IfindClient("unused", trusted_cffex_http=True).fetch_catalog(
        HISTORY_DAY, "CFFEX.IF", historical_database=True
    )

    assert [row.symbol for row in sample.rows] == ["IF2208.CFE", "IF2209.CFE"]
    assert all(row.known_at.isoformat() == "2022-07-20T17:00:00+08:00" for row in sample.rows)
    assert sample.completeness[0].known_at.isoformat() == "2022-07-20T17:00:00+08:00"
    assert sample.enumerations[0].archive_sha256 == "a" * 64
    assert sample.enumerations[0].observed_at > sample.completeness[0].known_at


@pytest.mark.parametrize("hour,minute,valid", [(17, 0, True), (18, 0, True), (16, 59, False)])
def test_historical_catalog_completeness_lower_bound(monkeypatch, hour, minute, valid):
    from joseph_dal_ifind.catalog import CatalogSample

    monkeypatch.setattr(
        client.IfindClient, "_fetch_history_enumeration", lambda *args: historical_enumeration()
    )
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: historical_catalog_response())
    sample = client.IfindClient("unused", trusted_cffex_http=True).fetch_catalog(
        HISTORY_DAY, "CFFEX.IF", historical_database=True
    )
    clock = datetime.fromisoformat(f"2022-07-20T{hour:02}:{minute:02}:00+08:00")
    complete = sample.completeness[0].model_copy(update={"known_at": clock})
    raw = {"rows": sample.rows, "completeness": (complete,), "enumerations": sample.enumerations}
    if valid:
        assert CatalogSample.model_validate(raw).completeness[0].known_at == clock
    else:
        with pytest.raises(ValueError) as exc:
            CatalogSample.model_validate(raw)
        assert "17:00:00" in str(exc.value) and "16:59:00" in str(exc.value)


def test_historical_archive_transport_reads_daily_csv(monkeypatch):
    document = historical_document().encode("gb18030")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("20220720_1.csv", date_time=(2022, 7, 29, 16, 19, 0))
        archive.writestr(info, document)
    body = buffer.getvalue()

    class Response:
        status = 200
        headers: ClassVar[dict[str, str]] = {"Last-Modified": "Fri, 29 Jul 2022 08:19:00 GMT"}

        def read(self, limit):
            return body[:limit]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(client, "build_opener", lambda *args: Opener())

    result = client.IfindClient("unused", trusted_cffex_http=True)._fetch_history_enumeration(
        HISTORY_DAY, "CFFEX.IF"
    )

    assert result.contracts == ("IF2208.CFE", "IF2209.CFE")
    assert result.archive_sha256 == hashlib.sha256(body).hexdigest()
    assert result.content_length == len(document)
    assert result.acquisition_proof is not None


@pytest.fixture
def history_opens(monkeypatch):
    calls = []

    class Response:
        status = 200

        def __init__(self, month):
            self.month = month

        def read(self, limit):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                for day in (19, 20):
                    info = zipfile.ZipInfo(
                        f"2022{self.month:02d}{day}_1.csv",
                        date_time=(2022, self.month, 28 if self.month == 2 else 29, 16, 19, 0),
                    )
                    archive.writestr(info, historical_document().encode("gb18030"))
            return buffer.getvalue()[:limit]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, url, timeout):
            month = int(url[-6:-4])
            calls.append(month)
            return Response(month)

    monkeypatch.setattr(client, "build_opener", lambda *args: Opener())
    return calls


def test_history_reuse_shared_across_calendar_and_products(history_opens):
    session = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    calendar = session.fetch_calendar(HISTORY_DAY, HISTORY_DAY)
    samples = [
        session._fetch_history_enumeration(HISTORY_DAY, "CFFEX." + name)
        for name in ("IF", "IH", "IC", "IM")
    ]
    assert history_opens == [7]
    assert all(item.archive_sha256 == calendar.archives[0].sha256 for item in samples)
    assert all(item.archive_url == calendar.archives[0].url for item in samples)
    assert {item.observed_at for item in samples} == {calendar.observed_at}
    assert samples[0].contracts == ("IF2208.CFE", "IF2209.CFE")
    assert samples[1].contracts == ()
    assert samples[0].acquisition_proof != samples[1].acquisition_proof
    other = session._fetch_history_enumeration(date(2022, 7, 19), "CFFEX.IF")
    assert other.csv_name == "20220719_1.csv"
    assert history_opens == [7]


def test_calendar_observed_at_never_predates_earlier_archive_with_clock_skew(
    history_opens, monkeypatch
):
    class Clock(datetime):
        captures = iter((datetime(2024, 2, 1, tzinfo=UTC), datetime(2024, 1, 1, tzinfo=UTC)))

        @classmethod
        def now(cls, tz=None):
            return next(cls.captures)

    monkeypatch.setattr(client, "datetime", Clock)
    session = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    session.fetch_calendar(date(2022, 1, 20), date(2022, 1, 20))
    result = session.fetch_calendar(date(2022, 1, 20), date(2022, 2, 20))

    assert history_opens == [1, 2]
    assert result.observed_at == datetime(2024, 2, 1, tzinfo=UTC)
    result.validate_sample()


def test_calendar_observed_at_never_predates_reused_archive(history_opens, monkeypatch):
    january_capture = datetime(2024, 1, 1, tzinfo=UTC)
    february_capture = datetime(2024, 2, 1, tzinfo=UTC)

    class Clock(datetime):
        captures = iter((january_capture, february_capture))

        @classmethod
        def now(cls, tz=None):
            return next(cls.captures)

    monkeypatch.setattr(client, "datetime", Clock)
    session = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    january = session.fetch_calendar(date(2022, 1, 20), date(2022, 1, 20))
    result = session.fetch_calendar(date(2022, 1, 20), date(2022, 2, 20))

    assert history_opens == [1, 2]
    assert result.archives[0].sha256 == january.archives[0].sha256
    assert result.observed_at >= january_capture
    assert result.observed_at == february_capture
    assert result.observed_at >= max(archive.source_modified_at for archive in result.archives)
    result.validate_sample()


def test_history_reuse_one_month_per_client_and_off_by_default(history_opens):
    session = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    for month in (7, 8, 7):
        session._fetch_history_enumeration(date(2022, month, 20), "CFFEX.IF")
        session.fetch_calendar(date(2022, month, 20), date(2022, month, 20))
    assert history_opens == [7, 8, 7]
    other = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    other.fetch_calendar(HISTORY_DAY, HISTORY_DAY)
    assert history_opens == [7, 8, 7, 7]
    default = client.IfindClient("unused", trusted_cffex_http=True)
    default.fetch_calendar(HISTORY_DAY, HISTORY_DAY)
    default._fetch_history_enumeration(HISTORY_DAY, "CFFEX.IF")
    assert history_opens == [7, 8, 7, 7, 7, 7]


def test_history_reuse_preserves_trust_guard_and_rejects_corruption(history_opens):
    session = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    session.fetch_calendar(HISTORY_DAY, HISTORY_DAY)
    session._trusted_cffex_http = False
    with pytest.raises(client.IfindError):
        session._fetch_history_enumeration(HISTORY_DAY, "CFFEX.IF")
    session._trusted_cffex_http = True
    session._history_archive = session._history_archive._replace(sha256="0" * 64)
    with pytest.raises(client.IfindError):
        session._fetch_history_enumeration(HISTORY_DAY, "CFFEX.IF")
    with pytest.raises(client.IfindError):
        session.fetch_calendar(HISTORY_DAY, HISTORY_DAY)
    assert history_opens == [7]
