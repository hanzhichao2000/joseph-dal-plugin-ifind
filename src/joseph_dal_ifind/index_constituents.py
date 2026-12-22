"""One-day iFinD index constituent observations without inferred historical clocks."""

import json
import re
from datetime import UTC, date, datetime
from time import monotonic

from joseph_dal.index_constituents import IndexConstituentObservation, IndexConstituentSnapshot

SOURCE = "ifind-index-constituents"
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


def validate_sample(sample):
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


_validate_sample = validate_sample
