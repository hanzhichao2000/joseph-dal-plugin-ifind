"""Validate retained QuantAPI date_sequence responses for qualified IH positions."""

import json
import re
from collections import defaultdict
from datetime import datetime
from hashlib import sha256

from joseph_api import RevisionFile, RevisionRecord
from joseph_dal import publish_revision

from .model import SOURCE

SIDES = ("long", "short")
FIELDS = [f"ths_{side}_vol{suffix}_future" for suffix in ("", "_rank") for side in SIDES]


def verify_table(raw, receipt):
    if (
        receipt["url"] != "https://quantapi.51ifind.com/api/v1/date_sequence"
        or receipt["sha256"] != sha256(raw).hexdigest()
    ):
        raise ValueError("invalid source or digest")
    req = receipt["request"]
    data = json.loads(raw)
    if data["errorcode"] != 0 or req["functionpara"] != {
        "Days": "Tradedays",
        "Fill": "Blank",
        "Interval": "D",
    }:
        raise ValueError("unsuccessful or filled series")
    code = req["indipara"][0]["indiparams"][1]
    if not code.isdecimal() or req["indipara"] != [
        {"indicator": f, "indiparams": ["", code]} for f in FIELDS
    ]:
        raise ValueError("wrong member parameters")
    params = data["inputParams"]["params"]
    if [p["function"] for p in params] != FIELDS or any(
        {v["name"]: v["value"] for v in p["params"]}
        != {"THSCODE": "", "FDATE": "", "UNAME": code, "FDIR": ""}
        for p in params
    ):
        raise ValueError("member echo mismatch")
    tables = data["tables"]
    if sorted(t["thscode"] for t in tables) != sorted(set(req["codes"].split(","))):
        raise ValueError("missing or duplicate contract")
    for t in tables:
        days = t["time"]
        if (
            not days
            or sorted(set(days)) != days
            or days[0] < req["startdate"]
            or days[-1] > req["enddate"]
            or any(len(t["table"][k]) != len(days) for k in FIELDS)
        ):
            raise ValueError("invalid series coordinates")
    return code, tables


def normalize(paths, mapping, qualification_digest):
    """Retain partial sides as unproven. No fill or derived ranks."""
    rows = defaultdict(list)
    clocks = defaultdict(list)
    digests = defaultdict(set)
    seen = set()
    for path in sorted(paths):
        meta = path.with_suffix(".meta").read_bytes()
        receipt = json.loads(meta)
        clock = datetime.fromisoformat(receipt["observed_at"])
        if clock.utcoffset() is None:
            raise ValueError("naive capture timestamp")
        code, tables = verify_table(path.read_bytes(), receipt)
        for table in tables:
            for i, day in enumerate(table["time"]):
                if day not in mapping or mapping[day] + ".CFE" != table["thscode"]:
                    continue
                if (day, code) in seen:
                    raise ValueError("overlapping member series")
                seen.add((day, code))
                clocks[day].append(clock)
                digests[day].update((receipt["sha256"], sha256(meta).hexdigest()))
                for side in SIDES:
                    rank = table["table"][f"ths_{side}_vol_rank_future"][i]
                    quantity = table["table"][f"ths_{side}_vol_future"][i]
                    if rank is None:
                        if quantity is not None:
                            raise ValueError("position quantity without source rank")
                        continue
                    if type(rank) is not int or rank < 1:
                        raise ValueError("invalid rank")
                    if rank <= 20:
                        rows[day, side].append(
                            {"member": code, "quantity": quantity, "source_rank": rank}
                        )
    reports = []
    for day, symbol in sorted(mapping.items()):
        if not re.fullmatch(r"IH[0-9]{2}(?:0[1-9]|1[0-2])", symbol) or not clocks[day]:
            raise ValueError("missing IH observation")
        report = {
            "symbol": "CFFEX." + symbol,
            "trading_date": day,
            "observed_at": max(clocks[day]).isoformat(),
            "evidence_sha256": sorted(digests[day] | {qualification_digest}),
        }
        for side in SIDES:
            items = sorted(rows[day, side], key=lambda r: r["source_rank"])
            full = [r["source_rank"] for r in items] == list(range(1, 21)) and all(
                r["quantity"] is not None for r in items
            )
            report[side] = {
                "outcome": "top20" if full else "unproven",
                "unit": "contracts",
                "ranking": "source",
                "rows": items,
            }
        reports.append(report)
    return reports


def publish_series(paths, mapping, qualification_digest, destination):
    from joseph_dal.futures_member_positions import (
        CAPABILITY,
        PAYLOAD,
        SCHEMA_VERSION,
        MemberPositionReport,
    )

    reports = normalize(paths, mapping, qualification_digest)
    for report in reports:
        MemberPositionReport.model_validate_json(json.dumps(report))
    data = json.dumps(reports, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()

    class Export:
        @staticmethod
        def export(capability, window, out_dir):
            (out_dir / PAYLOAD).write_bytes(data)
            files = (RevisionFile(path=PAYLOAD, digest=sha256(data).hexdigest(), size=len(data)),)
            digest = RevisionRecord.compute_content_digest(
                capability, SCHEMA_VERSION, SOURCE, files
            )
            return RevisionRecord(
                capability_id=capability,
                schema_version=SCHEMA_VERSION,
                source=SOURCE,
                revision_id=digest,
                files=files,
                content_digest=digest,
            )

    return publish_revision(Export(), CAPABILITY, None, destination, receipt_name="receipt.json")
