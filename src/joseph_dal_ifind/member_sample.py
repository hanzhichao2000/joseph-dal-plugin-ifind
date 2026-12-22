"""Capture and normalize retained QuantAPI member-position contract days."""

import argparse
import csv
import json
import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.request import Request, build_opener

from joseph_api import resolve_auth

from .client import (
    BASE_URL,
    BASIC_ENDPOINT,
    MAX_RESPONSE_BYTES,
    IfindError,
    _NoRedirect,
    _post,
)
from .model import AUTH

SIDES = ("long", "short")


def reference(path, expected_sha256):
    """Load a caller-qualified member mapping after checking its digest."""
    if (
        not isinstance(expected_sha256, str)
        or re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256) is None
    ):
        raise ValueError("expected mapping SHA-256 must be 64 hexadecimal characters")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected_sha256.lower():
        raise ValueError("unqualified member mapping")
    return {
        (s, d, side, int(i)): (name, code, int(q))
        for s, d, side, i, name, code, q in csv.reader(raw.decode().splitlines())
    }


def live_capture(directory):
    directory.mkdir(mode=0o700)
    secret = resolve_auth(AUTH).field("refresh_token")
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


def normalize(directory, mapping, capture=None, *, qualification_digest=None):
    pairs = sorted({(contract, day) for contract, day, _side, _rank in mapping})
    reports = []
    for contract, day in pairs:
        symbol = contract + ".CFE"
        evidence = [qualification_digest] if qualification_digest is not None else []
        clocks = []
        rows = {side: [] for side in SIDES}
        for rank in range(1, 21):
            expected = {side: mapping[contract, day, side, rank] for side in SIDES}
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mapping", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--acquire", action="store_true")
    parser.add_argument("--mapping-sha256", help="independently verified mapping digest")
    args = parser.parse_args()
    if not args.acquire or not args.mapping_sha256:
        parser.error("--acquire and --mapping-sha256 are required")
    mapping = reference(args.mapping, args.mapping_sha256)
    normalize(args.directory, mapping, live_capture(args.directory))


if __name__ == "__main__":
    main()
