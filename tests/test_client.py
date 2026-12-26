import json
from datetime import date, datetime
from http.client import BadStatusLine, IncompleteRead
from traceback import format_exception
from urllib.error import HTTPError, URLError

import pytest

from joseph_dal_ifind import client
from joseph_dal_ifind.model import CandidateSet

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


def test_index_bar_accepts_exchange_qualified_index_without_futures_product(monkeypatch):
    response = fake_response()
    response["tables"][0]["thscode"] = "399001.SZ"
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: response)
    result = client.IfindClient(SECRET).fetch_index_bars(DAY, "399001.SZ", None, START, END)
    assert result.index == "399001.SZ" and result.product is None


@pytest.mark.parametrize("field", ["open", "high", "low", "close", "volume"])
@pytest.mark.parametrize("missing_kind", ["column", "null_column", "value"])
def test_missing_bar_field_is_named(monkeypatch, field, missing_kind):
    response = fake_response()
    table = response["tables"][0]["table"]
    if missing_kind == "column":
        del table[field]
    elif missing_kind == "null_column":
        table[field] = None
    else:
        table[field][0] = None
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: response)
    with pytest.raises(client.IfindError, match=f"missing.*{field}"):
        client.IfindClient(SECRET).fetch_bars(DAY, CODE, START, END)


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
def test_rejects_invalid_daily_volume(monkeypatch, problem):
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
    with pytest.raises(client.IfindError):
        client.IfindClient(SECRET).fetch_contracts(candidates())


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _ScriptedOpener:
    """Each open() consumes the next scripted step: a dict body or an exception to raise."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return _FakeResponse(json.dumps(step).encode())


def _token(token):
    return {"errorcode": 0, "data": {"access_token": token}}


def _sent_tokens(opener):
    out = []
    for request in opener.requests:
        token = request.get_header("Access_token")
        out.append(("access", token) if token else ("refresh", request.get_header("Refresh_token")))
    return out


def test_new_errors_are_ifind_errors():
    assert issubclass(client.IfindAuthError, client.IfindError)
    assert issubclass(client.IfindTimeout, client.IfindError)


def test_query_refreshes_token_once_when_vendor_rejects_it(monkeypatch):
    opener = _ScriptedOpener(
        [_token("t1"), {"errorcode": -1302}, _token("t2"), {"errorcode": 0, "data": {"tables": []}}]
    )
    monkeypatch.setattr(client, "build_opener", lambda *args: opener)
    instance = client.IfindClient("refresh-secret")
    result = instance._query("basic_data_service", {"codes": CODE})
    assert result == {"errorcode": 0, "data": {"tables": []}}
    assert _sent_tokens(opener) == [
        ("refresh", "refresh-secret"),
        ("access", "t1"),
        ("refresh", "refresh-secret"),
        ("access", "t2"),
    ]
    assert instance._access_token == "t2"


def test_query_refreshes_token_once_on_http_401(monkeypatch):
    opener = _ScriptedOpener(
        [
            _token("t1"),
            HTTPError("https://example.invalid", 401, "Unauthorized", {}, None),
            _token("t2"),
            {"errorcode": 0},
        ]
    )
    monkeypatch.setattr(client, "build_opener", lambda *args: opener)
    client.IfindClient("refresh-secret")._query("basic_data_service", {"codes": CODE})
    assert [kind for kind, _ in _sent_tokens(opener)] == ["refresh", "access", "refresh", "access"]


def test_query_gives_up_after_one_refresh(monkeypatch):
    opener = _ScriptedOpener(
        [_token("t1"), {"errorcode": -1302}, _token("t2"), {"errorcode": -1302}]
    )
    monkeypatch.setattr(client, "build_opener", lambda *args: opener)
    with pytest.raises(client.IfindAuthError):
        client.IfindClient("refresh-secret")._query("basic_data_service", {"codes": CODE})
    assert len(opener.requests) == 4


def test_post_retries_timeouts_then_succeeds(monkeypatch):
    monkeypatch.setattr(client, "_RETRY_DELAYS", (0, 0))
    opener = _ScriptedOpener([URLError(TimeoutError()), URLError(TimeoutError()), {"errorcode": 0}])
    monkeypatch.setattr(client, "build_opener", lambda *args: opener)
    assert client._post("basic_data_service", "access_token", "t1", None) == {"errorcode": 0}
    assert len(opener.requests) == 3


def test_post_gives_up_after_bounded_timeout_retries(monkeypatch):
    monkeypatch.setattr(client, "_RETRY_DELAYS", (0, 0))
    opener = _ScriptedOpener([URLError(TimeoutError()) for _ in range(5)])
    monkeypatch.setattr(client, "build_opener", lambda *args: opener)
    with pytest.raises(client.IfindTimeout) as exc:
        client._post("basic_data_service", "access_token", "t1", None)
    assert len(opener.requests) == 3
    assert exc.value.__cause__ is None and exc.value.__context__ is None


def test_post_does_not_retry_other_transport_errors(monkeypatch):
    opener = _ScriptedOpener([URLError(ConnectionRefusedError()), {"errorcode": 0}])
    monkeypatch.setattr(client, "build_opener", lambda *args: opener)
    with pytest.raises(client.IfindError) as exc:
        client._post("basic_data_service", "access_token", "t1", None)
    assert not isinstance(exc.value, client.IfindTimeout)
    assert len(opener.requests) == 1


def test_post_retries_bare_timeout_error_then_succeeds(monkeypatch):
    monkeypatch.setattr(client, "_RETRY_DELAYS", (0, 0))
    opener = _ScriptedOpener(
        [TimeoutError("timed out"), TimeoutError("timed out"), {"errorcode": 0}]
    )
    monkeypatch.setattr(client, "build_opener", lambda *args: opener)
    assert client._post("basic_data_service", "access_token", "t1", None) == {"errorcode": 0}
    assert len(opener.requests) == 3


def test_post_gives_up_after_bare_timeout_error_retries(monkeypatch):
    monkeypatch.setattr(client, "_RETRY_DELAYS", (0, 0))
    opener = _ScriptedOpener([TimeoutError("timed out") for _ in range(5)])
    monkeypatch.setattr(client, "build_opener", lambda *args: opener)
    with pytest.raises(client.IfindTimeout) as exc:
        client._post("basic_data_service", "access_token", "t1", None)
    assert len(opener.requests) == 3
    assert exc.value.__cause__ is None and exc.value.__context__ is None
