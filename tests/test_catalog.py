import json
from datetime import UTC, date, datetime, timedelta

import pytest
from joseph_dal import select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.universe_filter import admitted_catalog
from joseph_dal.verify import admit_receipt_file
from test_capabilities import batch_registrations

from joseph_dal_ifind.catalog import CatalogSample, publish_catalog

DAY = date(2026, 12, 11)
CLOCK = datetime(2026, 12, 11, 10, tzinfo=UTC)
CELL = CoverageCell("contract-catalog", DAY, "CFFEX.IF")
EMPTY = CoverageCell("contract-catalog", DAY, "CFFEX.IM")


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
        enumerations.append(
            {
                "source": "cffex-exchange-quote",
                "day": item["day"],
                "product": item["product"],
                "source_modified_at": (CLOCK - timedelta(seconds=2)).isoformat(),
                "observed_at": (CLOCK - timedelta(seconds=1)).isoformat(),
                "document": "2026年12月11日 " + " ".join(symbols),
            }
        )
    sample = CatalogSample.model_validate_json(
        json.dumps({"rows": rows, "completeness": completeness, "enumerations": enumerations}),
        strict=True,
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
