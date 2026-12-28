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


def test_historical_t_product_allows_other_t_prefixes():
    document = (
        historical_document()
        .replace("IF2208", "TF2208")
        .replace("IF2209", "T2209")
        .replace("小计", "TS2212")
    )
    value = historical_enumeration(document, product="CFFEX.T")
    assert value.contracts == ("T2209.CFE",)


@pytest.mark.parametrize("width", [14, 15])
def test_historical_filter_reads_only_the_code_of_unrelated_rows(width):
    class Row(str):
        def split(self, sep=None, maxsplit=-1):
            if self.startswith(("IC", "小计")) and maxsplit != 1:
                pytest.fail("non-target fields were split")
            return super().split(sep, maxsplit)

    class Document(str):
        def splitlines(self, keepends=False):
            return list(map(Row, super().splitlines(keepends)))

    document = historical_document().replace("IF2209", "IC2209")
    if width == 15:
        document = document.replace(",Delta", ",隐含波动率(%),Delta").replace(",12,--", ",12,--,--")
    original = historical_enumeration(document)
    watched = original.model_copy(update={"document": Document(document)})
    watched.validate_document()
    assert watched.contracts == ("IF2208.CFE",)
    assert _acquisition_payload(watched) == _acquisition_payload(original)


def test_historical_target_still_requires_full_row():
    with pytest.raises(ValueError, match="historical row width"):
        historical_enumeration(historical_document() + "\nIF2212,1")


def test_historical_15_column_header_and_rows():
    header = "合约代码,今开盘,最高价,最低价,成交量,成交金额,持仓量,持仓变化,今收盘,今结算,前结算,涨跌1,涨跌2,隐含波动率(%),Delta"
    document = header + "\nIF2208,1,2,3,4,5,6,7,8,9,10,11,12,--,--"
    assert historical_enumeration(document).contracts == ("IF2208.CFE",)


@pytest.mark.parametrize("header_width,row_width", [(14, 15), (15, 14)])
def test_historical_rejects_cross_width_rows(header_width, row_width):
    header = historical_document().splitlines()[0]
    if header_width == 15:
        header = header.replace(",Delta", ",隐含波动率(%),Delta")
    document = header + "\nIF2208," + ",".join(["1"] * (row_width - 1))
    with pytest.raises(ValueError, match="historical row width"):
        historical_enumeration(document)


def test_historical_rejects_other_15_column_header():
    header = historical_document().splitlines()[0].replace(",Delta", ",其他,Delta")
    with pytest.raises(ValueError, match="historical daily document"):
        historical_enumeration(header + "\nIF2208," + ",".join(["1"] * 14))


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


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("bad_day", [None, 20, 23])
def test_history_same_month_uses_each_daily_header(monkeypatch, reverse, bad_day):
    documents = {}
    for day, width in zip((20, 23), (14, 15) if reverse else (15, 14), strict=True):
        header = historical_document().splitlines()[0]
        if width == 15:
            header = header.replace(",Delta", ",隐含波动率(%),Delta")
        row_width = 29 - width if day == bad_day else width
        documents[day] = header + "\nIF2001," + ",".join(["1"] * (row_width - 1))

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for day, document in documents.items():
            info = zipfile.ZipInfo(f"201912{day}_1.csv", date_time=(2019, 12, 31, 16, 0, 0))
            archive.writestr(info, document.encode("gb18030"))
    body = buffer.getvalue()
    calls = []

    class Response:
        status = 200

        def read(self, limit):
            return body[:limit]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, url, timeout):
            calls.append(url)
            return Response()

    monkeypatch.setattr(client, "build_opener", lambda *args: Opener())
    session = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    for day in sorted(documents, key=lambda day: day == bad_day):
        if day == bad_day:
            with pytest.raises(client.IfindError, match="valid CFFEX historical enumeration"):
                session._fetch_history_enumeration(date(2019, 12, day), "CFFEX.IF")
        else:
            sample = session._fetch_history_enumeration(date(2019, 12, day), "CFFEX.IF")
            assert sample.document == documents[day]
            assert sample.contracts == ("IF2001.CFE",)
    assert len(calls) == 1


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


def test_history_reuse_across_products(history_opens):
    session = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    samples = [
        session._fetch_history_enumeration(HISTORY_DAY, "CFFEX." + name)
        for name in ("IF", "IH", "IC", "IM")
    ]
    assert history_opens == [7]
    assert samples[0].contracts == ("IF2208.CFE", "IF2209.CFE")
    assert samples[1].contracts == ()
    assert samples[0].acquisition_proof != samples[1].acquisition_proof
    session._trusted_cffex_http = False
    with pytest.raises(client.IfindError):
        session._fetch_history_enumeration(HISTORY_DAY, "CFFEX.IF")
    session._trusted_cffex_http = True
    session._history_archive = session._history_archive._replace(sha256="0" * 64)
    with pytest.raises(client.IfindError):
        session._fetch_history_enumeration(HISTORY_DAY, "CFFEX.IF")


def test_history_reuse_one_month_per_client_and_off_by_default(history_opens):
    session = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    for month in (7, 8, 7):
        session._fetch_history_enumeration(date(2022, month, 20), "CFFEX.IF")
    assert history_opens == [7, 8, 7]
    other = client.IfindClient("unused", trusted_cffex_http=True, reuse_history_archive=True)
    other._fetch_history_enumeration(HISTORY_DAY, "CFFEX.IF")
    default = client.IfindClient("unused", trusted_cffex_http=True)
    default._fetch_history_enumeration(HISTORY_DAY, "CFFEX.IF")
    default._fetch_history_enumeration(HISTORY_DAY, "CFFEX.IF")
    assert history_opens == [7, 8, 7, 7, 7, 7]
