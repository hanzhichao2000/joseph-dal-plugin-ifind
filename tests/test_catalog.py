import hashlib
import hmac
from datetime import UTC, date, datetime, timedelta

import pytest

from joseph_dal_ifind.catalog import (
    _ACQUISITION_KEY,
    CatalogEnumeration,
    CatalogRow,
    CatalogSample,
    CompletenessRow,
    _acquisition_payload,
)

DAY = date(2026, 12, 11)
CLOCK = datetime(2026, 12, 11, 10, tzinfo=UTC)


def row(**changes):
    value = {
        "day": DAY.isoformat(),
        "symbol": "IF2612.CFE",
        "product": "CFFEX.IF",
        "listing_date": "2026-04-20",
        "maturity_date": "2026-12-18",
        "known_at": CLOCK.isoformat(),
        "field_known_at": {
            field: CLOCK.isoformat()
            for field in ("symbol", "product", "listing_date", "maturity_date")
        },
    }
    value.update(changes)
    return value


def quote_document(symbols):
    rows = [
        "instrument,openprice,highest,lowest,lastprice,updown,bprice,bamount,sprice,samount,volume,position"
    ]
    rows.extend(
        f"{symbol.removesuffix('.CFE')},100,110,90,100,0,99,1,101,1,10,20" for symbol in symbols
    )
    return "\n".join(rows) + "\n"


def acquisition_proof(value):
    return hmac.new(_ACQUISITION_KEY, _acquisition_payload(value), hashlib.sha256).hexdigest()


def enumeration(document, *, content_length=None):
    value = CatalogEnumeration(
        source="cffex-exchange-quote",
        day=DAY,
        product="CFFEX.IF",
        source_modified_at=CLOCK - timedelta(seconds=2),
        observed_at=CLOCK - timedelta(seconds=1),
        document=document,
        content_length=len(document.encode()) if content_length is None else content_length,
        transport_security="explicit-trusted-plaintext-cffex-http",
    )
    return value.model_copy(update={"acquisition_proof": acquisition_proof(value)})


def test_catalog_sample_validates_independent_field_clocks():
    value = CatalogSample.model_validate(
        {
            "rows": [row()],
            "completeness": [
                {"day": DAY.isoformat(), "product": "CFFEX.IF", "known_at": CLOCK.isoformat()}
            ],
            "enumerations": [enumeration(quote_document(["IF2612.CFE"]))],
        }
    )
    assert value.rows[0].listing_date == date(2026, 4, 20)
    assert value.rows[0].maturity_date == date(2026, 12, 18)
    assert set(value.rows[0].field_known_at) == {
        "symbol",
        "product",
        "listing_date",
        "maturity_date",
    }


@pytest.mark.parametrize("field", ["symbol", "product", "listing_date", "maturity_date"])
def test_missing_field_clock_fails_closed(field):
    value = row()
    value["field_known_at"].pop(field)
    with pytest.raises(ValueError):
        CatalogRow.model_validate(value)


@pytest.mark.parametrize(
    "document",
    [
        "error response",
        quote_document(["IF2612.CFE"]) + "IF2701,1,2\n",
        quote_document(["IC2612.CFE"]),
    ],
)
def test_enumeration_rejects_unrelated_malformed_or_foreign_documents(document):
    with pytest.raises(ValueError):
        enumeration(document)


def test_catalog_row_rejects_unverified_commodity_identity():
    with pytest.raises(ValueError):
        CatalogRow.model_validate(row(symbol="PP2503.DCE", product="DCE.pp"))


def test_enumeration_rejects_response_length_mismatch():
    document = quote_document(["IF2612.CFE"])
    with pytest.raises(ValueError, match="length"):
        enumeration(document, content_length=len(document.encode()) + 1)


def test_enumeration_accepts_well_formed_empty_table():
    result = enumeration(quote_document([]))
    assert result.contracts == ()


def test_publication_rejects_reused_proof_after_document_change():
    original = enumeration(quote_document(["IF2612.CFE"]))
    document = quote_document([])
    altered = original.model_copy(
        update={"document": document, "content_length": len(document.encode())}
    )
    with pytest.raises(ValueError, match="content-bound client acquisition proof"):
        CatalogSample(
            rows=(),
            completeness=(CompletenessRow(day=DAY, product="CFFEX.IF", known_at=CLOCK),),
            enumerations=(altered,),
        )


def test_publication_rejects_enumeration_without_client_proof():
    value = enumeration(quote_document(["IF2612.CFE"]))
    value = value.model_copy(update={"acquisition_proof": None})
    with pytest.raises(ValueError, match="content-bound client acquisition proof"):
        CatalogSample(
            rows=(),
            completeness=(CompletenessRow(day=DAY, product="CFFEX.IF", known_at=CLOCK),),
            enumerations=(value,),
        )
