import hashlib
import hmac
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from joseph_api import RevisionFile, RevisionRecord
from joseph_dal import select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.universe_filter import admitted_catalog
from joseph_dal.verify import admit_receipt_file
from test_capabilities import batch_registrations

from joseph_dal_ifind.capabilities import ContractCatalogProvider
from joseph_dal_ifind.catalog import (
    _ACQUISITION_KEY,
    CatalogEnumeration,
    CatalogSample,
    CompletenessRow,
    _acquisition_payload,
    publish_catalog,
)

DAY = date(2026, 12, 11)
CLOCK = datetime(2026, 12, 11, 10, tzinfo=UTC)
CELL = CoverageCell("future-contract-catalog", DAY, "CFFEX.IF")
EMPTY = CoverageCell("future-contract-catalog", DAY, "CFFEX.IM")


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


def publish(tmp_path, *, rows=None, completeness=None):
    rows = [row()] if rows is None else rows
    completeness = (
        [{"day": DAY.isoformat(), "product": "CFFEX.IF", "known_at": CLOCK.isoformat()}]
        if completeness is None
        else completeness
    )
    enumerations = []
    for item in completeness:
        symbols = [
            value["symbol"]
            for value in rows
            if value["day"] == item["day"] and value["product"] == item["product"]
        ]
        document = quote_document(symbols)
        value = CatalogEnumeration(
            source="cffex-exchange-quote",
            day=DAY,
            product=item["product"],
            source_modified_at=CLOCK - timedelta(seconds=2),
            observed_at=CLOCK - timedelta(seconds=1),
            document=document,
            content_length=len(document.encode()),
            transport_security="explicit-trusted-plaintext-cffex-http",
        )
        enumerations.append(
            value.model_copy(update={"acquisition_proof": acquisition_proof(value)})
        )
    sample = CatalogSample.model_validate(
        {"rows": rows, "completeness": completeness, "enumerations": enumerations}
    )
    record = publish_catalog(sample, tmp_path / "catalog")
    return tmp_path / "catalog", record


def select(tmp_path, root, cell=CELL):
    return select_preflight(
        [cell],
        ["ifind_contract_catalog"],
        batch_registrations(),
        work_dir=tmp_path / "work",
        revisions=(root,),
    )


def test_catalog_rows_and_independent_field_clocks(tmp_path):
    root, record = publish(tmp_path)

    provider_id, result = select(tmp_path, root)

    assert provider_id == "ifind_contract_catalog"
    assert result.revisions[0].revision.record.revision_id == record.revision_id
    rows, identities = admitted_catalog(result, CELL, CLOCK)
    assert len(identities) == 1
    assert rows[0]["listing_date"] == date(2026, 4, 20)
    assert rows[0]["maturity_date"] == date(2026, 12, 18)
    assert set(rows[0]["field_known_at"]) == {
        "symbol",
        "product",
        "listing_date",
        "maturity_date",
    }


def test_complete_empty_catalog_is_not_missing_coverage(tmp_path):
    root, _ = publish(
        tmp_path,
        rows=[],
        completeness=[
            {"day": DAY.isoformat(), "product": "CFFEX.IM", "known_at": CLOCK.isoformat()}
        ],
    )

    _, result = select(tmp_path, root, EMPTY)

    rows, identities = admitted_catalog(result, EMPTY, CLOCK)
    assert rows == [] and len(identities) == 1
    coverage = result.revisions[0].revision
    completeness = json.loads(coverage.read_bytes("coverage.json"))["completeness"]
    assert len(completeness) == 1
    assert completeness[0]["day"] == DAY.isoformat()
    assert completeness[0]["product"] == "CFFEX.IM"
    assert datetime.fromisoformat(completeness[0]["known_at"]) == CLOCK


def test_late_completeness_clock_is_rejected(tmp_path):
    root, _ = publish(tmp_path)
    _, result = select(tmp_path, root)

    with pytest.raises(ValueError, match="invalid catalog completeness"):
        admitted_catalog(result, CELL, CLOCK - timedelta(microseconds=1))


@pytest.mark.parametrize("field", ["symbol", "product", "listing_date", "maturity_date"])
def test_missing_field_clock_fails_closed(tmp_path, field):
    value = row()
    value["field_known_at"].pop(field)

    with pytest.raises(ValueError):
        publish(tmp_path, rows=[value])


def test_incomplete_candidate_evidence_has_no_coverage(tmp_path):
    root, _ = publish(tmp_path)

    with pytest.raises(ValueError, match="uncovered cells"):
        select(tmp_path, root, EMPTY)


def test_catalog_events_are_ordered_by_visibility_not_symbol(tmp_path):
    earlier = CLOCK - timedelta(hours=1)
    second = row(
        symbol="IF2701.CFE",
        known_at=earlier.isoformat(),
        field_known_at={
            field: earlier.isoformat()
            for field in ("symbol", "product", "listing_date", "maturity_date")
        },
    )
    root, _ = publish(tmp_path, rows=[row(), second])
    _, result = select(tmp_path, root)

    rows, _ = admitted_catalog(result, CELL, CLOCK)

    assert [item["symbol"] for item in rows] == ["IF2701.CFE", "IF2612.CFE"]


def test_catalog_revision_admits_empty_day_shard(tmp_path):
    root, record = publish(
        tmp_path,
        rows=[],
        completeness=[
            {"day": DAY.isoformat(), "product": "CFFEX.IM", "known_at": CLOCK.isoformat()}
        ],
    )

    revision = admit_receipt_file(root, "receipt.json", record)

    assert json.loads(revision.read_bytes(f"days/{DAY.isoformat()}.json")) == []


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


def test_provider_defaults_pre_pr4_catalog_metadata(tmp_path):
    root, record = publish(tmp_path)
    path = root / "enumeration.json"
    metadata = json.loads(path.read_text())
    for key in (
        "document_format",
        "document_encoding",
        "archive_url",
        "archive_sha256",
        "csv_name",
    ):
        metadata[0].pop(key)
    data = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode()
    path.write_bytes(data)
    files = tuple(
        RevisionFile(
            path=entry.path,
            size=len(data) if entry.path == "enumeration.json" else entry.size,
            digest=hashlib.sha256(data).hexdigest()
            if entry.path == "enumeration.json"
            else entry.digest,
        )
        for entry in record.files
    )
    digest = RevisionRecord.compute_content_digest(
        record.capability_id, record.schema_version, record.source, files
    )
    record = record.model_copy(
        update={"files": files, "revision_id": digest, "content_digest": digest}
    )
    (root / "receipt.json").write_text(record.to_json())

    revision = admit_receipt_file(root, "receipt.json", record)

    assert ContractCatalogProvider.coverage(revision).cells == {CELL}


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


def test_publish_revalidates_a_copied_sample(tmp_path):
    original = enumeration(quote_document([]))
    valid = CatalogSample(
        rows=(),
        completeness=(CompletenessRow(day=DAY, product="CFFEX.IF", known_at=CLOCK),),
        enumerations=(original,),
    )
    document = quote_document(["IF2612.CFE"])
    altered = original.model_copy(
        update={"document": document, "content_length": len(document.encode())}
    )
    copied = valid.model_copy(update={"enumerations": (altered,)})

    with pytest.raises(ValueError, match="content-bound client acquisition proof"):
        publish_catalog(copied, tmp_path / "catalog")


def test_publication_rejects_enumeration_without_client_proof():
    value = enumeration(quote_document(["IF2612.CFE"]))
    value = value.model_copy(update={"acquisition_proof": None})

    with pytest.raises(ValueError, match="content-bound client acquisition proof"):
        CatalogSample(
            rows=(),
            completeness=(CompletenessRow(day=DAY, product="CFFEX.IF", known_at=CLOCK),),
            enumerations=(value,),
        )
