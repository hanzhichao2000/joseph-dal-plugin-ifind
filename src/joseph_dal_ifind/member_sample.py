"""Acquire or publish the two qualified QuantAPI contract days."""

import argparse
import csv
import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.request import Request, build_opener

from joseph_api import RevisionFile, RevisionRecord, resolve_auth
from joseph_dal import publish_revision

from .client import (
    BASE_URL,
    BASIC_ENDPOINT,
    MAX_RESPONSE_BYTES,
    IfindError,
    _NoRedirect,
    _post,
)
from .model import SOURCE
from .provider import IfindProvider

# Private qualification table binds each source name and member code to the
# independently checked exchange rank and quantity in contracts.
REFERENCE = "b5763c8a0a5446d138bdb17fdaf0eedf0047e57e33835e8c0f9808d60e44ead4"
DAYS = (("IH2603", "2026-03-18"), ("IH2606", "2026-03-19"))
SIDES = ("long", "short")


def reference(path):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != REFERENCE:
        raise ValueError("unqualified member mapping")
    return {
        (s, d, side, int(i)): (name, code, int(q))
        for s, d, side, i, name, code, q in csv.reader(raw.decode().splitlines())
    }


def live_capture(directory):
    directory.mkdir(mode=0o700)
    secret = resolve_auth(IfindProvider.auth).field("refresh_token")
    token = _post("get_access_token", "refresh_token", secret)["data"]["access_token"]
    if not isinstance(token, str) or not token:
        raise IfindError("missing access token")
    opener = build_opener(_NoRedirect())

    def capture(path, payload):
        request = Request(
            BASE_URL + BASIC_ENDPOINT,
            json.dumps(payload).encode(),
            {"Content-Type": "application/json", "access_token": token},
        )
        with opener.open(request, timeout=20) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if (
            response.status != 200
            or len(raw) > MAX_RESPONSE_BYTES
            or token.encode() in raw
            or secret.encode() in raw
        ):
            raise IfindError("invalid member response")
        meta = {
            "request": payload,
            "observed_at": datetime.now(UTC).isoformat(),
            "sha256": sha256(raw).hexdigest(),
            "http_status": 200,
            "attempts": 1,
            "retries": 0,
        }
        with path.open("xb") as stream:
            stream.write(raw)
        with path.with_suffix(".request.json").open("x") as stream:
            json.dump(meta, stream)

    return capture


def read_response(path, payload, evidence, clocks):
    raw = path.read_bytes()
    receipt = path.with_suffix(".request.json").read_bytes()
    meta = json.loads(receipt)
    digest = sha256(raw).hexdigest()
    if (
        meta["sha256"] != digest
        or meta["request"] != payload
        or meta["http_status"] != 200
        or meta["attempts"] != 1
        or meta["retries"] != 0
    ):
        raise ValueError("member request or digest mismatch")
    result = json.loads(raw)
    if result["errorcode"] != 0 or len(result["tables"]) != 1:
        raise ValueError("unsuccessful member query")
    table = result["tables"][0]
    if table["thscode"] != payload["codes"]:
        raise ValueError("wrong physical contract")
    values = {}
    for field, echo in zip(payload["indipara"], result["inputParams"]["params"], strict=True):
        key = field["indicator"]
        day, param = field["indiparams"]
        args = [p["value"] for p in echo["params"]]
        if echo["function"] != key or args[1:3] != [day.replace("-", ""), param]:
            raise ValueError("wrong date, field or member parameter")
        (value,) = table["table"][key]
        values[key] = value
    observed = datetime.fromisoformat(meta["observed_at"])
    if observed.utcoffset() is None:
        raise ValueError("missing observation offset")
    clocks.append(observed)
    evidence.extend([digest, sha256(receipt).hexdigest()])
    return values


def normalize(directory, mapping, capture=None):
    reports = []
    for contract, day in DAYS:
        symbol = contract + ".CFE"
        evidence = [REFERENCE]
        clocks = []
        rows = {side: [] for side in SIDES}
        for rank in range(1, 21):
            expected = {side: mapping[contract, day.replace("-", ""), side, rank] for side in SIDES}
            names = [("ths_oi_" + side[0] + "name_future", str(rank)) for side in SIDES]
            qty = [
                (f"ths_{side}_vol{suffix}_future", expected[side][1])
                for side in SIDES
                for suffix in ("_rank", "")
            ]
            for tag, fields in (("names", names), ("qty", qty)):
                payload = {
                    "codes": symbol,
                    "indipara": [{"indicator": k, "indiparams": [day, v]} for k, v in fields],
                }
                path = directory / f"{symbol}-{rank:02}-{tag}.json"
                if capture:
                    capture(path, payload)
                values = read_response(path, payload, evidence, clocks)
                for side in SIDES:
                    name, code, quantity = expected[side]
                    if tag == "names":
                        if values[f"ths_oi_{side[0]}name_future"] != name:
                            raise ValueError("member name mismatch")
                        continue
                    actual = values[f"ths_{side}_vol_future"]
                    position = values[f"ths_{side}_vol_rank_future"]
                    if (
                        type(position) is not int
                        or position != rank
                        or type(actual) is not int
                        or actual != quantity
                    ):
                        raise ValueError("unqualified rank or quantity")
                    rows[side].append({"member": code, "source_rank": position, "quantity": actual})
        reports.append(
            dict(
                symbol="CFFEX." + contract,
                trading_date=day,
                observed_at=max(clocks).isoformat(),
                evidence_sha256=evidence,
                **{
                    side: {
                        "outcome": "top20",
                        "unit": "contracts",
                        "ranking": "source",
                        "rows": data,
                    }
                    for side, data in rows.items()
                },
            )
        )
    return reports


def publish(directory, mapping_path, destination):
    from joseph_dal.futures_member_positions import (
        CAPABILITY,
        PAYLOAD,
        SCHEMA_VERSION,
        MemberPositionReport,
    )

    reports = normalize(directory, reference(mapping_path))
    for report in reports:
        MemberPositionReport.model_validate_json(json.dumps(report))
    data = json.dumps(reports, sort_keys=True, allow_nan=False).encode()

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mapping", type=Path)
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--acquire", action="store_true")
    mode.add_argument("--publish", type=Path)
    args = parser.parse_args()
    if args.acquire:
        mapping = reference(args.mapping)
        normalize(args.directory, mapping, live_capture(args.directory))
    else:
        print(publish(args.directory, args.mapping, args.publish).to_json())


if __name__ == "__main__":
    main()
