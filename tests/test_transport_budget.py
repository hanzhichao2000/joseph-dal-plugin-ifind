from contextlib import contextmanager
from datetime import date

import pytest

from joseph_dal_ifind import client, futures_v2, providers


class Budget:
    def __init__(self, limit):
        self.limit = limit
        self.outcomes = []
        self.requests = []

    @contextmanager
    def attempt(self, endpoint, payload):
        self.requests.append((endpoint, payload))
        if len(self.outcomes) == self.limit:
            raise RuntimeError("budget exhausted")
        self.outcomes.append("pending")
        try:
            yield
        except BaseException:
            self.outcomes[-1] = "failed"
            raise
        else:
            self.outcomes[-1] = "ok"


def test_auth_retry_and_next_page_are_each_reserved(monkeypatch):
    budget = Budget(4)
    calls = []

    def post(endpoint, header, token, payload):
        calls.append(endpoint)
        if endpoint == "get_access_token":
            return {"data": {"access_token": "token"}}
        if len(calls) == 2:
            raise client.IfindTimeout("timeout")
        return {"errorcode": 0}

    monkeypatch.setattr(client, "_post_once", post)
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    instance = client.IfindClient("secret", transport_budget=budget)
    instance._query("page", {"page": 1})
    instance._query("page", {"page": 2})
    with pytest.raises(RuntimeError, match="budget exhausted"):
        instance._query("page", {"page": 3})
    assert calls == ["get_access_token", "page", "page", "page"]
    assert budget.outcomes == ["ok", "failed", "ok", "ok"]
    assert budget.requests == [
        ("get_access_token", None),
        ("page", {"page": 1}),
        ("page", {"page": 1}),
        ("page", {"page": 2}),
        ("page", {"page": 3}),
    ]


def test_exhausted_budget_stops_before_auth_send(monkeypatch):
    monkeypatch.setattr(client, "build_opener", lambda *_: pytest.fail("sent"))
    with pytest.raises(RuntimeError, match="budget exhausted"):
        client.IfindClient("secret", transport_budget=Budget(0))._query("page", {})


def test_budget_validation_and_exchange_rejection_precede_credentials():
    credentials = lambda: pytest.fail("credentials resolved")
    with pytest.raises(ValueError, match="attempt"):
        providers._create_calendar(credentials=credentials, transport_budget=object())
    with pytest.raises(ValueError, match="CFFEX"):
        futures_v2.ifind_contract_catalog.create(
            credentials=credentials, transport_budget=Budget(1)
        )
    instance = client.IfindClient("secret", transport_budget=Budget(1))
    with pytest.raises(client.IfindError, match="CFFEX"):
        instance._history_zip(date(2024, 1, 1))


@pytest.mark.parametrize("reject", ["http", "provider"])
@pytest.mark.parametrize("limit", [2, 3, 4])
def test_refresh_rejections_and_budget_exhaustion(monkeypatch, reject, limit):
    from urllib.error import HTTPError

    from test_client import _ScriptedOpener, _token

    denial = (
        HTTPError("https://example.invalid", 401, "Unauthorized", {}, None)
        if reject == "http"
        else {"errorcode": -1302}
    )
    opener = _ScriptedOpener([_token("t1"), denial, _token("t2"), denial])
    monkeypatch.setattr(client, "build_opener", lambda *_: opener)
    budget = Budget(limit)
    expected = client.IfindAuthError if limit == 4 else RuntimeError
    with pytest.raises(expected):
        client.IfindClient("secret", transport_budget=budget)._query("page", {})
    assert len(opener.requests) == limit
    assert budget.outcomes == (["ok", "failed", "ok", "failed"][:limit])


@pytest.mark.parametrize("reject", ["http", "provider"])
def test_failed_refresh_is_charged_and_stops(monkeypatch, reject):
    from urllib.error import HTTPError

    from test_client import _ScriptedOpener, _token

    denial = (
        HTTPError("https://example.invalid", 401, "Unauthorized", {}, None)
        if reject == "http"
        else {"errorcode": -1302}
    )
    opener = _ScriptedOpener([_token("t1"), denial, {"errorcode": 123}])
    monkeypatch.setattr(client, "build_opener", lambda *_: opener)
    budget = Budget(5)
    with pytest.raises(client.IfindError):
        client.IfindClient("secret", transport_budget=budget)._query("page", {})
    assert len(opener.requests) == 3
    assert budget.outcomes == ["ok", "failed", "failed"]


def _factories():
    from joseph_dal_ifind import costs, spot_v2

    return [
        providers.ifind_calendar,
        providers.ifind_contract_bars,
        providers.ifind_index_bars,
        providers.ifind_index_daily_bars,
        providers.ifind_index_constituents,
        spot_v2.ifind_spot_daily_bars,
        futures_v2.ifind_contract_day,
        futures_v2.ifind_execution_terms,
        costs.factory,
    ]


@pytest.mark.parametrize("factory", _factories(), ids=lambda f: f.provider_id)
def test_explicit_none_rejected_at_each_factory_before_credentials(factory, monkeypatch):
    monkeypatch.setattr(client, "build_opener", lambda *_: pytest.fail("sent"))
    with pytest.raises(ValueError, match="attempt"):
        factory.create(credentials=lambda: pytest.fail("credentials"), transport_budget=None)


def test_explicit_none_rejected_at_client_and_transport_before_send(monkeypatch):
    monkeypatch.setattr(client, "build_opener", lambda *_: pytest.fail("sent"))
    with pytest.raises(ValueError, match="attempt"):
        client.IfindClient("secret", transport_budget=None)
    with pytest.raises(ValueError, match="attempt"):
        client._post("endpoint", "header", "secret", transport_budget=None)


@pytest.mark.parametrize("budgeted", [False, True])
@pytest.mark.parametrize("index", range(9))
def test_factories_pass_binding_and_omission_to_client(monkeypatch, budgeted, index):
    from types import SimpleNamespace

    from joseph_dal import CoverageCell
    from joseph_dal.contract_binding import ContractBinding, contract_binding_scope

    day = date(2024, 1, 3)
    cells = [
        CoverageCell("trading-calendar", day, None),
        CoverageCell("future-bar-minute", day, "CFFEX.IF2401", 5),
        CoverageCell("spot-bar-minute", day, "000300.SH", 5),
        CoverageCell("spot-bar", day, "000300.SH"),
        CoverageCell("index-constituents", day, "000300.SH"),
        CoverageCell("spot-bar", day, "NYSE_ARCA.SPY"),
        CoverageCell("future-bar", day, "CFFEX.IF2401"),
        CoverageCell("execution-terms", day, None),
        CoverageCell("execution-costs", day, None),
    ]
    budget = Budget(1)
    settings = {"transport_budget": budget} if budgeted else {}
    if index == 4:
        settings["index_codes"] = {"000300.SH": "000300.SH"}
    credentials = lambda: SimpleNamespace(
        auth_source=SimpleNamespace(as_dict=dict), field=lambda _: "synthetic"
    )
    spec = _factories()[index].create(credentials=credentials, **settings)
    observed = []

    def capture(self, *args, **kwargs):
        observed.append(kwargs["transport_budget"])
        raise RuntimeError("client constructed")

    monkeypatch.setattr(client.IfindClient, "__init__", capture)
    binding = ContractBinding(by_day={day: ("CFFEX.IF2401",)})
    with contract_binding_scope(binding), pytest.raises(RuntimeError, match="client constructed"):
        spec.fetch({cells[index]})
    assert observed == [budget if budgeted else client._BUDGET_UNSET]


def test_calendar_factory_rejects_implicit_expansion_before_send(monkeypatch):
    from types import SimpleNamespace

    from joseph_dal import CoverageCell
    from test_client import _ScriptedOpener, _token

    day = date(2024, 1, 3)
    opener = _ScriptedOpener(
        [
            _token("access-secret"),
            {"errorcode": 0, "tables": {"time": [day.isoformat()]}},
            {"errorcode": 0, "tables": {"count": 1}},
        ]
    )
    monkeypatch.setattr(client, "build_opener", lambda *_: opener)
    seen = []

    class ScopedBudget:
        @contextmanager
        def attempt(self, endpoint, payload):
            seen.append((endpoint, payload))
            if endpoint != "get_access_token" and (
                endpoint != "get_trade_dates"
                or payload["startdate"] != day.isoformat()
                or payload["enddate"] != day.isoformat()
            ):
                raise ValueError("outside authorized window")
            yield

    def credentials():
        return SimpleNamespace(
            auth_source=SimpleNamespace(as_dict=dict), field=lambda _: "refresh-secret"
        )

    spec = providers.ifind_calendar.create(credentials=credentials, transport_budget=ScopedBudget())
    with pytest.raises(ValueError, match="outside authorized window"):
        list(spec.fetch({CoverageCell("trading-calendar", day, None)}).rows)
    assert len(opener.requests) == 3
    assert seen[0] == ("get_access_token", None)
    assert [endpoint for endpoint, _ in seen] == [
        "get_access_token",
        "get_trade_dates",
        "get_trade_dates",
        "get_trade_dates",
    ]
    assert seen[-1][1]["startdate"] == "2023-12-20"
    assert seen[-1][1]["enddate"] == "2023-12-31"
    assert "secret" not in repr(seen)
