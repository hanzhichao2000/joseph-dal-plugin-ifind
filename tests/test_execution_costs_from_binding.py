from datetime import date

import pytest
from joseph_dal import CoverageCell, select_preflight
from joseph_dal.capability_ids import EXECUTION_COSTS
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from test_client_economics import economic_response
from test_providers import discover

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind.client import IfindClient

DAY = date(2026, 12, 11)
CELL = CoverageCell(EXECUTION_COSTS, DAY, None)
BINDING = ContractBinding(by_day={DAY: ("CFFEX.IF2612", "CFFEX.IF2701")})


def test_day_only_cost_cell_fetches_bound_contracts_without_fee_plan(monkeypatch, tmp_path):
    calls = []

    def query(self, endpoint, payload):
        calls.append(payload["codes"])
        return economic_response()

    monkeypatch.setattr(IfindClient, "_query", query)
    reg = discover("ifind_execution_costs", {"ifind_execution_costs": {}})
    _, result = select_preflight(
        frozenset({CELL}),
        ["ifind_execution_costs"],
        {"ifind_execution_costs": reg},
        work_dir=tmp_path / "work",
        provider_settings={"ifind_execution_costs": {"cache": False}},
        persist_manifest=False,
        contract_binding=BINDING,
    )
    rows = [row for _, row in result.events()]
    assert sorted(r["symbol"] for r in rows) == ["CFFEX.IF2612", "CFFEX.IF2701"]
    assert calls == ["IF2612.CFE,IF2701.CFE"]


@pytest.mark.parametrize("bad", ["CFFEX.IF99", "SHFE.rb2612"])
def test_unmappable_bound_cost_contract_fails_before_credentials(monkeypatch, bad):
    def fail(*a, **k):
        pytest.fail("refusal touched credentials, client construction or transport")

    monkeypatch.setattr("joseph_api.resolve_auth", fail)
    monkeypatch.setattr(IfindClient, "_query", fail)
    monkeypatch.setattr(client_module, "_post", fail)
    reg = discover("ifind_execution_costs", {"ifind_execution_costs": {}})
    binding = ContractBinding(by_day={DAY: ("CFFEX.IF2612", bad)})
    with contract_binding_scope(binding), pytest.raises(ValueError, match=bad):
        reg.provider.row_spec.fetch({CELL})


def test_without_binding_costs_still_require_a_plan():
    reg = discover("ifind_execution_costs", {"ifind_execution_costs": {}})
    with pytest.raises(ValueError, match="contracts_by_day"):
        reg.provider.row_spec.fetch({CELL})
