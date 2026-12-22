"""One-day iFinD index constituent observations, without inferred availability clocks."""

import hashlib
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from time import monotonic

from joseph_api import RevisionFile, RevisionRecord
from joseph_dal import CapabilityDeclaration, publish_revision
from joseph_dal.coverage import Coverage, CoverageCell
from joseph_dal.host import locate
from joseph_dal.index_constituents import IndexConstituentObservation, IndexConstituentSnapshot
from joseph_dal.verify import admit_receipt_file

CAPABILITY = "index-constituents"
SOURCE = "ifind-index-constituents"
SCHEMA = "ifind-index-constituents-1"
# Block mappings supported by dated observations and independent comparisons.
BLOCKS = {"000016.SH": "001005260", "000300.SH": "001005290"}
_SECURITY = re.compile(r"\d{6}\.(?:SH|SZ|BJ)\Z")


def acquire(client, index: str, day: date):
    """Acquire one explicit historical coordinate; never retry a dispatched request."""
    if index not in BLOCKS or type(day) is not date:
        raise ValueError("unsupported index or date")
    block = BLOCKS[index]
    start = monotonic()
    result = client._query(
        "data_pool",
        {
            "reportname": "p03291",
            "functionpara": {
                "date": day.strftime("%Y%m%d"),
                "blockname": block,
                "iv_type": "allcontract",
            },
            "outputpara": "p03291_f002",
        },
    )
    elapsed = monotonic() - start
    try:
        tables = result["tables"]
        if not isinstance(tables, list) or len(tables) != 1:
            raise ValueError
        members = tables[0]["table"]["p03291_f002"]
        if (
            not isinstance(members, list)
            or not members
            or any(not isinstance(code, str) or not _SECURITY.fullmatch(code) for code in members)
            or len(set(members)) != len(members)
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("iFinD returned invalid constituent data") from None
    acquired = datetime.now(UTC)
    observation = IndexConstituentObservation.model_validate(
        {
            "provider_code": block,
            "membership": {
                "snapshot_date": day,
                "effective_from": day,
                "effective_through": day,
                "acquired_at": acquired,
                "known_at": None,
                "evidence_ref": "membership.json#receipt",
                "members": tuple(sorted(members)),
                "complete": False,
            },
            "weights": None,
        }
    )
    return {
        "index": index,
        "day": day.isoformat(),
        "observation": observation.model_dump(mode="json"),
        "receipt": {
            "report": "p03291",
            "block": block,
            "calls": 1,
            "retries": 0,
            "rows": len(members),
            "seconds": elapsed,
            "acquired_at": acquired.isoformat(),
        },
    }


def _validate_sample(sample):
    index, day = sample["index"], date.fromisoformat(sample["day"])
    observation = IndexConstituentObservation.model_validate_json(json.dumps(sample["observation"]))
    membership = observation.membership
    if (
        index not in BLOCKS
        or observation.provider_code != BLOCKS[index]
        or not isinstance(membership, IndexConstituentSnapshot)
        or membership.snapshot_date != day
        or membership.effective_from != day
        or membership.effective_through != day
        or membership.complete
        or membership.known_at is not None
        or observation.weights is not None
        or not membership.members
        or any(not _SECURITY.fullmatch(code) for code in membership.members)
    ):
        raise ValueError("invalid or unqualified constituent sample")
    return observation


def publish(sample, destination: Path):
    """Publish a private sample for retrospective reads and DAL admission."""
    _validate_sample(sample)
    payload = json.dumps(sample, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()

    class Publisher:
        def export(self, capability, window, staging):
            (staging / "membership.json").write_bytes(payload)
            files = (
                RevisionFile(
                    path="membership.json",
                    size=len(payload),
                    digest=hashlib.sha256(payload).hexdigest(),
                ),
            )
            digest = RevisionRecord.compute_content_digest(CAPABILITY, SCHEMA, SOURCE, files)
            return RevisionRecord(
                capability_id=CAPABILITY,
                source=SOURCE,
                schema_version=SCHEMA,
                revision_id="ifind-" + digest,
                files=files,
                content_digest=digest,
            )

    return publish_revision(Publisher(), CAPABILITY, None, destination, receipt_name="receipt.json")


def _sample(revision):
    sample = json.loads(revision.read_bytes("membership.json"))
    _validate_sample(sample)
    return sample


class IndexConstituentsProvider:
    provider_id = "ifind_index_constituents"
    source = SOURCE
    schema_version = SCHEMA
    capability_id = CAPABILITY
    transports = ("file",)
    published_only = True
    replay_policy = "never_replay_dispatched"
    capabilities = (
        CapabilityDeclaration(
            capability_id=CAPABILITY, source=SOURCE, schema_version=SCHEMA, history_mode="by_date"
        ),
    )
    locate = staticmethod(locate)

    @classmethod
    def compatible(cls, revision):
        r = revision.record
        return (r.capability_id, r.source, r.schema_version) == (
            cls.capability_id,
            cls.source,
            cls.schema_version,
        )

    @classmethod
    def coverage(cls, revision):
        s = _sample(revision)
        return Coverage(
            cls.source,
            cls.schema_version,
            frozenset({CoverageCell(cls.capability_id, date.fromisoformat(s["day"]), s["index"])}),
            True,
        )

    @classmethod
    def iter_events(cls, revision, capability):
        if capability != cls.capability_id:
            raise ValueError("unsupported capability")
        s = _sample(revision)
        obs = IndexConstituentObservation.model_validate_json(json.dumps(s["observation"]))
        yield (
            CoverageCell(cls.capability_id, date.fromisoformat(s["day"]), s["index"]),
            obs.membership.acquired_at,
            obs,
        )

    def export(self, capability, window, out_dir):
        raise NotImplementedError("published-only provider")


def read_published(root: Path, *, index: str, day: date, expected_revision_id: str):
    """Read a pinned source observation retrospectively; no point-in-time claim."""
    revision = admit_receipt_file(Path(root), "receipt.json")
    record = revision.record
    if (
        (record.capability_id, record.source, record.schema_version) != (CAPABILITY, SOURCE, SCHEMA)
        or record.revision_id != "ifind-" + record.content_digest
        or record.revision_id != expected_revision_id
    ):
        raise ValueError("incompatible or unpinned constituent revision")
    sample = _sample(revision)
    if sample["index"] != index or sample["day"] != day.isoformat():
        return None
    return _validate_sample(sample)


DAL_PROVIDERS = {IndexConstituentsProvider.provider_id: IndexConstituentsProvider}
