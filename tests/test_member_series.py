import json
from hashlib import sha256

import pytest

from joseph_dal_ifind.member_series import FIELDS, normalize, verify_table

DAY = "2026-03-18"


def capture(code, rank):
    params = [
        {
            "function": f,
            "params": [
                {"name": k, "value": v}
                for k, v in (("THSCODE", ""), ("FDATE", ""), ("UNAME", code), ("FDIR", ""))
            ],
        }
        for f in FIELDS
    ]
    raw = json.dumps(
        {
            "errorcode": 0,
            "inputParams": {"params": params},
            "tables": [
                {
                    "thscode": "IH2603.CFE",
                    "time": [DAY],
                    "table": dict(
                        zip(FIELDS, [[20 - rank], [rank - 1], [rank], [21 - rank]], strict=True)
                    ),
                }
            ],
        }
    ).encode()
    receipt = {
        "url": "https://quantapi.51ifind.com/api/v1/date_sequence",
        "observed_at": "2026-12-15T00:00:00Z",
        "sha256": sha256(raw).hexdigest(),
        "request": {
            "functionpara": {"Fill": "Blank", "Days": "Tradedays", "Interval": "D"},
            "codes": "IH2603.CFE",
            "startdate": DAY,
            "enddate": DAY,
            "indipara": [{"indicator": f, "indiparams": ["", code]} for f in FIELDS],
        },
    }
    return raw, receipt


def test_coverage_and_rank_identity(tmp_path):
    paths = []
    for rank in range(1, 21):
        raw, receipt = capture(str(1000 + rank), rank)
        path = tmp_path / f"{rank}.json"
        path.write_bytes(raw)
        path.with_suffix(".meta").write_text(json.dumps(receipt))
        paths.append(path)
    mapping = {DAY: "IH2603"}
    (report,) = normalize(paths, mapping, "a" * 64)
    assert report["long"]["outcome"] == report["short"]["outcome"] == "top20"
    assert report["long"]["rows"][0]["member"] == "1001"
    assert report["short"]["rows"][0]["member"] == "1020"
    assert report["short"]["rows"][-1]["quantity"] == 0
    assert "available_at" not in report
    (partial,) = normalize(paths[:-1], mapping, "a" * 64)
    assert partial["long"]["outcome"] == "unproven"
    with pytest.raises(ValueError, match="overlapping"):
        normalize(paths + paths, mapping, "a" * 64)
    with pytest.raises(ValueError, match="missing IH"):
        normalize(paths, {DAY: "IH2606"}, "a" * 64)


@pytest.mark.parametrize("change", ["fill", "code", "date", "digest", "member"])
def test_reject_unqualified_series(change):
    raw, receipt = capture("1001", 1)
    req = receipt["request"]
    if change == "fill":
        req["functionpara"]["Fill"] = "Previous"
    if change == "code":
        req["codes"] = "IH2606.CFE"
    if change == "date":
        req["startdate"] = "2026-03-19"
    if change == "digest":
        raw += b" "
    if change == "member":
        for p in req["indipara"]:
            p["indiparams"][1] = "1002"
    with pytest.raises(ValueError):
        verify_table(raw, receipt)


@pytest.mark.parametrize("symbol", ["IHX2603", "IH2613", "IH2603"])
def test_reject_wrong_root_month_or_quantity_without_rank(tmp_path, symbol):
    raw, receipt = capture("1010", 10)
    payload = json.loads(raw)
    receipt["request"]["codes"] = payload["tables"][0]["thscode"] = symbol + ".CFE"
    if symbol == "IH2603":
        payload["tables"][0]["table"]["ths_long_vol_rank_future"] = [None]
    raw = json.dumps(payload).encode()
    receipt["sha256"] = sha256(raw).hexdigest()
    path = tmp_path / "row.json"
    path.write_bytes(raw)
    path.with_suffix(".meta").write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="without source rank|missing IH"):
        normalize([path], {DAY: symbol}, "a" * 64)
