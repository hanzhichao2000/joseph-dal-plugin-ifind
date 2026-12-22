import hashlib
import json
from datetime import date, datetime, timedelta
from importlib.metadata import version

import pytest
from joseph_api import RevisionFile, RevisionRecord
from joseph_dal.coverage import CatalogCompleteness, Coverage, CoverageCell
from joseph_dal.futures_universe import FuturesUniverseFilter
from joseph_dal.preflight import SourceSpec, preflight
from joseph_dal.universe_filter import DataError, Resolved, activate_filters
from test_capabilities import CLOCK, DAY, publish_observation_revision, sample, select_observation

from joseph_dal_ifind.universe import IfindFuturesUniverseFilter

NEXT_DAY = DAY + timedelta(days=1)
CUTOFF = CLOCK
CATALOG_CELL = CoverageCell("future-contract-catalog", DAY, "CFFEX.IF")
OBSERVATION_CELL = CoverageCell("contract-observation", DAY, "IF2612.CFE")


class Catalog:
    source = "catalog-test"
    schema_version = "1"
    read_policy = "strict_local"

    @staticmethod
    def coverage(revision):
        payload = json.loads(revision.read_bytes("data.json"))
        completeness = CatalogCompleteness(
            CATALOG_CELL,
            revision.record.revision_id,
            revision.record.content_digest,
            datetime.fromisoformat(payload["complete_known_at"]),
        )
        return Coverage(
            Catalog.source,
            Catalog.schema_version,
            frozenset({CATALOG_CELL}),
            True,
            complete=True,
            catalog_completeness=(completeness,),
        )

    @staticmethod
    def iter_events(revision, capability):
        row = json.loads(revision.read_bytes("data.json"))["row"]
        for field in ("listing_date", "maturity_date"):
            row[field] = date.fromisoformat(row[field])
        row["known_at"] = datetime.fromisoformat(row["known_at"])
        row["field_known_at"] = {
            field: datetime.fromisoformat(clock) for field, clock in row["field_known_at"].items()
        }
        yield CATALOG_CELL, row["known_at"], row


def admitted_catalog(tmp_path):
    root = tmp_path / "catalog"
    root.mkdir(parents=True)
    row = {
        "symbol": "IF2612.CFE",
        "product": "CFFEX.IF",
        "listing_date": "2020-01-01",
        "maturity_date": "2027-12-17",
        "known_at": CUTOFF.isoformat(),
        "field_known_at": {
            field: CUTOFF.isoformat()
            for field in ("symbol", "product", "listing_date", "maturity_date")
        },
    }
    payload = json.dumps(
        {"complete_known_at": CUTOFF.isoformat(), "row": row}, sort_keys=True
    ).encode()
    (root / "data.json").write_bytes(payload)
    files = (
        RevisionFile(
            path="data.json", size=len(payload), digest=hashlib.sha256(payload).hexdigest()
        ),
    )
    record = RevisionRecord(
        capability_id="future-contract-catalog",
        schema_version="1",
        source="catalog-test",
        revision_id="catalog",
        content_digest=RevisionRecord.compute_content_digest(
            "future-contract-catalog", "1", "catalog-test", files
        ),
        files=files,
    )
    (root / "receipt.json").write_text(record.to_json())
    return preflight({CATALOG_CELL}, SourceSpec(Catalog(), revisions=(root,)))


def resolve_observation(tmp_path, value, plugin_type=FuturesUniverseFilter):
    root, _ = publish_observation_revision(tmp_path / "observation", value)
    _, observations = select_observation(tmp_path / "selection", root, OBSERVATION_CELL)
    return plugin_type().resolve(
        NEXT_DAY,
        DAY,
        {
            "catalog": admitted_catalog(tmp_path),
            "observations": observations,
            "cutoff": CUTOFF,
        },
        "CFFEX.IF*1",
        "instance",
        {},
    )


def test_installed_universe_filters_activate_from_their_owners():
    built_in = activate_filters(["futures"])
    ifind = activate_filters(["ifind_futures"])

    assert type(built_in["futures"]) is FuturesUniverseFilter
    assert type(ifind["ifind_futures"]) is IfindFuturesUniverseFilter


@pytest.mark.parametrize("names", [["futures", "ifind_futures"], ["ifind_futures", "futures"]])
def test_futures_filters_cannot_be_activated_together(names):
    with pytest.raises(ValueError, match="duplicate selector ownership"):
        activate_filters(names)


def test_real_universe_consumer_accepts_genuine_zero(tmp_path):
    result = resolve_observation(tmp_path, sample(clock=CUTOFF, volume=0))

    assert isinstance(result, Resolved)
    assert result.contract == "CFFEX.IF2612"
    assert result.receipt.plugin_version == version("joseph-dal")


def test_ifind_adapter_normalizes_resolved_symbol(tmp_path):
    result = resolve_observation(
        tmp_path,
        sample(clock=CUTOFF, volume=0),
        plugin_type=IfindFuturesUniverseFilter,
    )

    assert isinstance(result, Resolved)
    assert result.contract == "CFFEX.IF2612"
    assert result.receipt.plugin_version == version("joseph-dal")


@pytest.mark.parametrize("field", ["open_interest", "volume", "close"])
def test_real_universe_consumer_rejects_each_late_field(tmp_path, field):
    value = sample(clock=CUTOFF)
    row = value.rows[0]
    availability = dict(row.availability)
    availability[field] = CUTOFF + timedelta(seconds=1)
    value = value.model_copy(
        update={"rows": (row.model_copy(update={"availability": availability}),)}
    )

    result = resolve_observation(tmp_path, value)

    assert isinstance(result, DataError)
