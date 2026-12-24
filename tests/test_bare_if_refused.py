from datetime import date

import pytest
from joseph_dal import CoverageCell
from joseph_dal.capability_ids import (
    FUTURE_BAR,
    FUTURE_BAR_MINUTE,
    FUTURE_CONTRACT_CATALOG,
)
from test_providers import discover

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind.client import IfindClient
from joseph_dal_ifind.row_fetch import fetch_bars, fetch_contract_day

DAY = date(2026, 12, 4)


@pytest.fixture
def no_credentials_or_vendor(monkeypatch):
    calls = []

    def fail_auth(*a, **k):
        raise AssertionError("bare product request resolved credentials")

    def fail_client(*a, **k):
        raise AssertionError("bare product request constructed an IfindClient")

    def fail_query(*a, **k):
        raise AssertionError("bare product request reached vendor transport")

    monkeypatch.setattr("joseph_api.resolve_auth", fail_auth)
    monkeypatch.setattr("joseph_dal_ifind.providers.IfindClient", fail_client)
    monkeypatch.setattr(client_module, "_post", fail_query)
    monkeypatch.setattr(IfindClient, "_query", fail_query)
    return calls


@pytest.mark.parametrize(
    ("provider_id", "capability", "bare", "replacement", "interval"),
    [
        ("ifind_contract_day", FUTURE_BAR, "IF", "CFFEX.IF", None),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "IF", "CFFEX.IF", 5),
        ("ifind_contract_catalog", FUTURE_CONTRACT_CATALOG, "IF", "CFFEX.IF", None),
        ("ifind_contract_day", FUTURE_BAR, "m", "DCE.m", None),
        ("ifind_contract_day", FUTURE_BAR, "rb", "SHFE.rb", None),
        ("ifind_contract_day", FUTURE_BAR, "ag", "SHFE.ag", None),
        ("ifind_contract_day", FUTURE_BAR, "cs", "DCE.cs", None),
    ],
)
@pytest.mark.parametrize("configured", [True, False])
def test_bare_product_cells_refused_before_credentials(
    no_credentials_or_vendor,
    provider_id,
    capability,
    bare,
    replacement,
    interval,
    configured,
):
    settings = {}
    if configured:
        if provider_id == "ifind_contract_catalog":
            settings = {provider_id: {"trusted_cffex_http": True}}
        else:
            settings = {
                provider_id: {
                    "contracts_by_day": {DAY.isoformat(): ["IF2612.CFE"]},
                    "historical_database": True,
                }
            }
    reg = discover(provider_id, settings)
    cell = CoverageCell(capability, DAY, bare, interval)
    with pytest.raises(ValueError) as exc:
        reg.provider.row_spec.fetch(frozenset({cell}))
    message = str(exc.value)
    assert bare in message
    assert replacement in message
    assert "retired" in message or "deprecated" in message


@pytest.mark.parametrize("bare,replacement", [("IF", "CFFEX.IF"), ("m", "DCE.m")])
def test_direct_row_fetch_refuses_bare_products_without_client_calls(bare, replacement):
    class RecordingClient:
        def __init__(self):
            self.calls = 0

        def _query(self, *a, **k):
            self.calls += 1
            raise AssertionError("unexpected query")

    client = RecordingClient()
    day_cell = CoverageCell(FUTURE_BAR, DAY, bare)
    with pytest.raises(ValueError) as day_exc:
        tuple(
            fetch_contract_day(
                {day_cell}, client=client, contracts_by_cell={day_cell: ("IF2612.CFE",)}
            )
        )
    assert bare in str(day_exc.value) and replacement in str(day_exc.value)

    minute_cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, bare, 5)
    with pytest.raises(ValueError) as min_exc:
        tuple(
            fetch_bars(
                {minute_cell},
                client=client,
                instruments={minute_cell: "IF2612.CFE"},
                intervals={minute_cell: (None, None)},
            )
        )
    assert bare in str(min_exc.value) and replacement in str(min_exc.value)
    assert client.calls == 0
