import hashlib
import json
from datetime import date, datetime
from http.client import BadStatusLine, IncompleteRead
from traceback import format_exception

import pytest
from joseph_api import resolve_auth

from joseph_dal_ifind import client
from joseph_dal_ifind.cli import main
from joseph_dal_ifind.model import CandidateSet
from joseph_dal_ifind.provider import IfindProvider
from joseph_dal_ifind.revision import Sample, SamplePins

DAY = date(2026, 12, 4)
CODE = "IF2612.CFE"
START = datetime.fromisoformat("2026-12-04T10:00:00+08:00")
END = datetime.fromisoformat("2026-12-04T10:20:00+08:00")
SECRET = "synthetic-test-value-only"


def fake_response():
    return {
        "tables": [
            {
                "thscode": CODE,
                "time": ["2026-12-04 10:00", "2026-12-04 10:05"],
                "table": {
                    "open": [200, 201],
                    "high": [203, 203],
                    "low": [199, 199],
                    "close": [201, 201],
                    "volume": [400, 320],
                },
            }
        ]
    }


def test_request_and_exchange_clock(monkeypatch):
    def post(endpoint, header, token, payload=None):
        if endpoint == "get_access_token":
            assert (header, token, payload) == ("refresh_token", SECRET, None)
            return {"data": {"access_token": "short-lived-token"}}
        assert (endpoint, header, token) == ("high_frequency", "access_token", "short-lived-token")
        assert payload == {
            "codes": CODE,
            "indicators": "open,high,low,close,volume",
            "starttime": "2026-12-04 10:00:00",
            "endtime": "2026-12-04 10:20:00",
            "functionpara": {"Interval": "5", "CPS": "no", "Fill": "Original"},
        }
        return fake_response()

    monkeypatch.setattr(client, "_post", post)
    result = client.IfindClient(SECRET).fetch_bars(DAY, CODE, START, END)
    assert result.timestamp_label == "bar-end"
    assert result.rows[0].timestamp == START
    assert result.rows[0].volume == 400


def test_historical_bar_convention(monkeypatch):
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: fake_response())
    result = client.IfindClient(SECRET).fetch_bars(DAY, CODE, START, END, historical_database=True)
    assert result.availability_convention == ("historical-viewpoint-bar-end-not-real-time-arrival")
    assert result.observed_at is not None and result.observed_at >= result.rows[-1].timestamp


def test_historical_index_bar_convention(monkeypatch):
    response = fake_response()
    response["tables"][0]["thscode"] = "000300.SH"
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: response)
    result = client.IfindClient(SECRET).fetch_index_bars(
        DAY, "000300.SH", "IF", START, END, historical_database=True
    )
    assert result.index == "000300.SH"
    assert result.product == "IF"
    assert result.availability_convention == ("historical-viewpoint-bar-end-not-real-time-arrival")
    assert result.observed_at is not None and result.observed_at >= result.rows[-1].timestamp


@pytest.mark.parametrize("problem", ["identity", "clock", "length", "price", "duplicate", "empty"])
def test_invalid_vendor_bars(monkeypatch, problem):
    result = fake_response()
    series = result["tables"][0]
    if problem == "identity":
        series["thscode"] = "IF2701.CFE"
    elif problem == "clock":
        series["time"][0] = "2026-12-04 09:55"
    elif problem == "length":
        series["table"]["open"].pop()
    elif problem == "price":
        series["table"]["close"][0] = SECRET
    elif problem == "duplicate":
        series["time"][1] = series["time"][0]
    else:
        result["tables"].clear()
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: result)
    with pytest.raises(client.IfindError, match="invalid or mismatched") as exc:
        client.IfindClient(SECRET).fetch_bars(DAY, CODE, START, END)
    assert SECRET not in "".join(format_exception(exc.value))


@pytest.mark.parametrize(
    "failure", [ValueError(SECRET), BadStatusLine(SECRET), IncompleteRead(SECRET.encode())]
)
def test_transport_failure_does_not_include_secrets(monkeypatch, failure):
    class FailedOpener:
        def open(self, *args, **kwargs):
            raise failure

    monkeypatch.setattr(client, "build_opener", lambda *args: FailedOpener())
    with pytest.raises(client.IfindError) as exc:
        client.IfindClient(SECRET).fetch_bars(DAY, CODE, START, END)
    assert SECRET not in "".join(format_exception(exc.value))
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None


def daily_response():
    return {
        "tables": [
            {"thscode": "T2612.CFE", "time": [DAY.isoformat()], "table": {"volume": [0]}},
            {"thscode": CODE, "time": [DAY.isoformat()], "table": {"volume": [400]}},
        ]
    }


def candidates():
    return CandidateSet(
        trade_date=DAY, basis="dated synthetic candidates", contracts=("T2612.CFE", CODE)
    )


def test_daily_volume_with_explicit_candidate_scope(monkeypatch):
    def query(self, endpoint, payload):
        assert endpoint == "cmd_history_quotation"
        assert payload == {
            "codes": f"{CODE},T2612.CFE",
            "indicators": "volume",
            "startdate": DAY.isoformat(),
            "enddate": DAY.isoformat(),
            "functionpara": {"Interval": "D", "Fill": "Omit"},
        }
        return daily_response()

    monkeypatch.setattr(client.IfindClient, "_query", query)
    scope = candidates()
    result = client.IfindClient(SECRET).fetch_contracts(scope)
    assert result.coverage == "trade-observed"
    assert result.candidates == scope
    assert result.candidate_digest == scope.digest()
    assert result.contracts == (CODE,)


@pytest.mark.parametrize(
    "problem", ["missing", "null", "negative", "duplicate", "wrong-day", "foreign", "zero", "nan"]
)
def test_rejects_invalid_daily_volume_without_publishing(monkeypatch, tmp_path, problem):
    result = daily_response()
    series = result["tables"]
    if problem == "missing":
        series.pop()
    elif problem == "duplicate":
        series.append(series[0])
    elif problem == "wrong-day":
        series[0]["time"] = ["2026-12-03"]
    elif problem == "foreign":
        series[0]["thscode"] = "T2703.CFE"
    else:
        series[1]["table"]["volume"] = [
            {"null": None, "negative": -1, "zero": 0, "nan": float("nan")}[problem]
        ]
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: result)
    provider = IfindProvider(
        resolve_auth(IfindProvider.auth, explicit={"refresh_token": SECRET}, home=tmp_path)
    )
    with pytest.raises(client.IfindError):
        provider.acquire(DAY, START, END, candidates=candidates())
    root = tmp_path / "sample"
    with pytest.raises(ValueError, match="acquire a scoped iFinD sample"):
        provider.publish(root)
    assert not root.exists()


def test_cli_publish_and_pinned_replay(monkeypatch, tmp_path, capsys):
    query = {"cmd_history_quotation": daily_response(), "high_frequency": fake_response()}
    monkeypatch.setattr(
        client.IfindClient, "_query", lambda self, endpoint, payload: query[endpoint]
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("JOSEPH_IFIND_REFRESH_TOKEN", SECRET)
    scope = candidates()
    input_file = tmp_path / "candidates.json"
    input_file.write_text(scope.model_dump_json())
    root = tmp_path / "sample"
    assert (
        main(
            [
                "publish",
                str(root),
                "--trade-date",
                DAY.isoformat(),
                "--start",
                "10:00",
                "--end",
                "10:20",
                "--candidates",
                str(input_file),
                "--contract",
                CODE,
            ]
        )
        == 0
    )
    pins_json = capsys.readouterr().out
    assert SECRET not in pins_json
    published = json.loads(pins_json)
    assert SamplePins.model_validate(published["pins"]).contract == CODE
    expected_digest = published["pins_sha256"]
    assert expected_digest == hashlib.sha256((root / "pins.json").read_bytes()).hexdigest()
    for path in root.rglob("*.json"):
        assert SECRET.encode() not in path.read_bytes()
    monkeypatch.delenv("JOSEPH_IFIND_REFRESH_TOKEN")
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: pytest.fail("queried iFinD"))
    with pytest.raises(SystemExit) as missing:
        main(["replay", str(root)])
    assert missing.value.code == 2
    assert main(["replay", str(root), "--expected-pins-sha256", expected_digest]) == 0
    replayed = Sample.model_validate_json(capsys.readouterr().out)
    assert replayed.contracts.contracts == (CODE,)
    assert replayed.contracts.candidates == scope
    assert replayed.bars.contract == CODE
    assert replayed.bars.rows[0].close == 201
