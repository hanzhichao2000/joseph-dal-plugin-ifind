import hashlib
import hmac
from datetime import date, datetime
from typing import ClassVar

import pytest

from joseph_dal_ifind import client
from joseph_dal_ifind.catalog import (
    _ACQUISITION_KEY,
    CatalogEnumeration,
    _acquisition_payload,
)

DAY = date(2026, 12, 11)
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
    assert result.acquisition_proof is not None
