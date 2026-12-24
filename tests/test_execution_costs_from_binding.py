from datetime import date, datetime
from zoneinfo import ZoneInfo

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


@pytest.mark.parametrize("historical_database", [False, True])
def test_bound_costs_keep_rows_clocks_counters_and_warm_cache(
    monkeypatch, tmp_path, historical_database
):
    calls = []

    def query(self, endpoint, payload):
        calls.append(payload["codes"])
        return economic_response(fixed=None)

    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr(
        client_module, "_post", lambda *a, **k: pytest.fail("cost test attempted HTTP")
    )
    reg = discover(
        "ifind_execution_costs",
        {"ifind_execution_costs": {"historical_database": historical_database}},
    )
    cold = select_preflight(
        {CELL},
        ["ifind_execution_costs"],
        {"ifind_execution_costs": reg},
        work_dir=tmp_path / "cold-work",
        cache_dir=tmp_path / "cache",
        contract_binding=BINDING,
        persist_manifest=False,
    )[1]
    assert cold.manifest["status"] == "success"
    assert len(calls) == 1 and calls[0] == "IF2612.CFE,IF2701.CFE"
    assert cold.manifest["source_counters"]["dispatches"] == 1
    rows = [
        row
        for rev in cold.revisions
        for _, _, row in reg.provider.iter_events(rev.revision, EXECUTION_COSTS)
    ]
    assert sorted(r["symbol"] for r in rows) == ["CFFEX.IF2612", "CFFEX.IF2701"]
    for row in rows:
        assert row["rate"] == pytest.approx(0.000023)
        assert row["fixed_per_lot"] == 0.0
        assert row["close_today_fixed_per_lot"] == 0.0
        known_at = (
            datetime.fromisoformat(row["known_at"])
            if isinstance(row["known_at"], str)
            else row["known_at"]
        )
        assert known_at.tzinfo is not None
        if historical_database:
            expected = datetime(2026, 12, 11, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
            assert known_at == expected

    calls.clear()
    warm = select_preflight(
        {CELL},
        ["ifind_execution_costs"],
        {"ifind_execution_costs": reg},
        work_dir=tmp_path / "warm-work",
        cache_dir=tmp_path / "cache",
        contract_binding=BINDING,
        persist_manifest=False,
    )[1]
    assert calls == []
    assert warm.manifest["source_counters"]["dispatches"] == 0
    assert {r.revision.record.revision_id for r in warm.revisions} == {
        r.revision.record.revision_id for r in cold.revisions
    }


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


def test_without_binding_costs_fail_with_migration_diagnostic(monkeypatch):
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *a, **k: pytest.fail("refusal resolved credentials"),
    )
    monkeypatch.setattr(
        IfindClient, "_query", lambda *a, **k: pytest.fail("refusal queried vendor")
    )
    reg = discover("ifind_execution_costs", {"ifind_execution_costs": {}})
    with pytest.raises(ValueError, match="binding|contracts_by_day"):
        reg.provider.row_spec.fetch({CELL})


@pytest.mark.parametrize(
    "binding",
    [
        ContractBinding(by_day={date(2026, 12, 14): ("CFFEX.IF2612",)}),
        ContractBinding(by_day={DAY: ()}),
    ],
)
def test_missing_or_empty_cost_binding_entry_fails_before_credentials(monkeypatch, binding):
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *a, **k: pytest.fail("refusal resolved credentials"),
    )
    monkeypatch.setattr(
        IfindClient, "_query", lambda *a, **k: pytest.fail("refusal queried vendor")
    )
    reg = discover("ifind_execution_costs", {"ifind_execution_costs": {}})
    with contract_binding_scope(binding), pytest.raises(ValueError, match="unconfigured"):
        reg.provider.row_spec.fetch({CELL})
