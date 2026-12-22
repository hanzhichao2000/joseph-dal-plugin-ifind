import json
from hashlib import sha256

import pytest

from joseph_dal_ifind import member_sample as sample


def test_qualified_requests(tmp_path):
    calls = []
    pairs = (("IH2501", "2025-01-02"), ("IH2502", "2025-01-03"))
    mapping = {
        (contract, day, side, rank): (
            f"{side}{rank}",
            str((1000 if side == "long" else 2000) + rank),
            20 - rank,
        )
        for contract, day in pairs
        for side in sample.SIDES
        for rank in range(1, 21)
    }

    def capture(path, payload):
        calls.append(payload)
        fields = {}
        params = []
        for item in payload["indipara"]:
            key = item["indicator"]
            day, value = item["indiparams"]
            side = "long" if key.startswith(("ths_long_", "ths_oi_l")) else "short"
            rank = int(value) if "name" in key else int(value) - (1000 if side == "long" else 2000)
            assert 1 <= rank <= 20
            fields[key] = [
                f"{side}{rank}" if "name" in key else rank if "rank" in key else 20 - rank
            ]
            params.append(
                {
                    "function": key,
                    "params": [{"value": v} for v in ("", day.replace("-", ""), value)],
                }
            )
        raw = json.dumps(
            {
                "errorcode": 0,
                "tables": [{"thscode": payload["codes"], "table": fields}],
                "inputParams": {"params": params},
            }
        ).encode()
        path.write_bytes(raw)
        path.with_suffix(".request.json").write_text(
            json.dumps(
                {
                    "request": payload,
                    "observed_at": "2026-12-15T00:00:00Z",
                    "http_status": 200,
                    "attempts": 1,
                    "retries": 0,
                    "sha256": sha256(raw).hexdigest(),
                }
            )
        )

    reports = sample.normalize(tmp_path, mapping, capture, qualification_digest="a" * 64)
    assert len(calls) == 80
    assert reports == sample.normalize(tmp_path, mapping, qualification_digest="a" * 64)
    for report in reports:
        assert "available_at" not in report
        assert report["evidence_sha256"][0] == "a" * 64
        assert len(report["evidence_sha256"]) == 81
        for side in sample.SIDES:
            assert report[side]["rows"][-1] == {
                "member": "1020" if side == "long" else "2020",
                "quantity": 0,
                "source_rank": 20,
            }
    path = next(tmp_path.glob("*-qty.json"))
    original = json.loads(path.read_bytes())
    receipt = path.with_suffix(".request.json")
    for key, value in [("ths_short_vol_future", None), ("ths_long_vol_rank_future", 21)]:
        data = json.loads(json.dumps(original))
        data["tables"][0]["table"][key] = [value]
        path.write_text(json.dumps(data))
        with pytest.raises(ValueError, match="digest"):
            sample.normalize(tmp_path, mapping)
        meta = json.loads(receipt.read_bytes())
        meta["sha256"] = sha256(path.read_bytes()).hexdigest()
        receipt.write_text(json.dumps(meta))
        with pytest.raises(ValueError, match="rank or quantity"):
            sample.normalize(tmp_path, mapping)


def test_reference_requires_independent_digest(tmp_path):
    path = tmp_path / "mapping.csv"
    path.write_bytes(b"IH2501,2025-01-02,long,1,name,1001,0\n")
    digest = sha256(path.read_bytes()).hexdigest()
    assert sample.reference(path, digest)
    path.write_bytes(b"")
    with pytest.raises(ValueError, match="unqualified"):
        sample.reference(path, digest)
    with pytest.raises(ValueError, match="64 hexadecimal"):
        sample.reference(path, "bad")
