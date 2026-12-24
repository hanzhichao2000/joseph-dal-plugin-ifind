from datetime import date

import pytest
from joseph_dal import CoverageCell, select_preflight
from joseph_dal.capability_ids import FUTURE_BAR, FUTURE_BAR_MINUTE
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from test_physical_cells_without_plan import RecordingVendor
from test_providers import discover

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind import providers
from joseph_dal_ifind.client import IfindClient

DAY = date(2026, 12, 4)
BOUND = ("CFFEX.IF2612", "CFFEX.IF2701")
BINDING = ContractBinding(by_product_day={("CFFEX.IF", DAY): BOUND})


@pytest.fixture
def vendor(monkeypatch):
    recording = RecordingVendor()
    monkeypatch.setattr(IfindClient, "_query", recording.query)
    return recording


@pytest.fixture
def forbid_credentials_and_transport(monkeypatch):
    def fail(*a, **k):
        pytest.fail("refusal touched credentials, client construction or transport")

    monkeypatch.setattr("joseph_api.resolve_auth", fail)
    monkeypatch.setattr(providers, "IfindClient", fail)
    monkeypatch.setattr(IfindClient, "_query", fail)
    monkeypatch.setattr(client_module, "_post", fail)


def admit(provider_id, cells, tmp_path, binding=BINDING):
    reg = discover(provider_id, {provider_id: {}})
    _, result = select_preflight(
        frozenset(cells),
        [provider_id],
        {provider_id: reg},
        work_dir=tmp_path / "work",
        provider_settings={provider_id: {"cache": False}},
        persist_manifest=False,
        contract_binding=binding,
    )
    return reg, [row for _, row in result.events()]


def test_daily_product_cell_fetches_bound_contracts_without_plan(vendor, tmp_path):
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    reg, rows = admit("ifind_contract_day", {cell}, tmp_path)
    assert sorted(r["symbol"] for r in rows) == list(BOUND)
    assert all(r["product"] == "CFFEX.IF" and r["subject"] == "CFFEX.IF" for r in rows)
    assert {reg.provider.row_spec.cell_key(r) for r in rows} == {cell}
    requested = {c for _, p in vendor.calls for c in p["codes"].split(",")}
    assert requested == {"IF2612.CFE", "IF2701.CFE"}


@pytest.mark.parametrize("interval", [1, 5])
def test_minute_product_cell_fetches_bound_contracts_at_cell_interval(vendor, tmp_path, interval):
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", interval)
    reg, rows = admit("ifind_contract_bars", {cell}, tmp_path)
    assert len(rows) == 4
    assert {r["symbol"] for r in rows} == set(BOUND)
    assert all(r["interval"] == interval and r["subject"] == "CFFEX.IF" for r in rows)
    assert {reg.provider.row_spec.cell_key(r) for r in rows} == {cell}
    assert {p["codes"] for e, p in vendor.calls if e == "high_frequency"} == {
        "IF2612.CFE",
        "IF2701.CFE",
    }


@pytest.mark.parametrize(
    ("provider_id", "cell"),
    [
        ("ifind_contract_day", CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")),
        ("ifind_contract_bars", CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)),
    ],
)
@pytest.mark.parametrize("bad", ["CFFEX.IF99", "CFFEX.IC2612"])
def test_unmappable_or_foreign_bound_contract_fails_before_any_call(
    forbid_credentials_and_transport, provider_id, cell, bad
):
    reg = discover(provider_id, {provider_id: {}})
    binding = ContractBinding(by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2612", bad)})
    with contract_binding_scope(binding), pytest.raises(ValueError, match=bad):
        reg.provider.row_spec.fetch({cell})


def test_commodity_minute_product_cell_is_refused_before_credentials(
    forbid_credentials_and_transport,
):
    reg = discover("ifind_contract_bars", {"ifind_contract_bars": {}})
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "SHFE.rb", 5)
    binding = ContractBinding(by_product_day={("SHFE.rb", DAY): ("SHFE.rb2612",)})
    with contract_binding_scope(binding), pytest.raises(ValueError, match="CFFEX"):
        reg.provider.row_spec.fetch({cell})


def test_physical_cell_keeps_physical_key_with_a_binding_active(vendor, tmp_path):
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612")
    reg, rows = admit("ifind_contract_day", {cell}, tmp_path)
    (row,) = rows
    assert row["symbol"] == "CFFEX.IF2612" and "subject" not in row
    assert reg.provider.row_spec.cell_key(row) == cell


def test_without_binding_product_cells_fail_with_migration_diagnostic(
    forbid_credentials_and_transport,
):
    for provider_id, capability, interval in (
        ("ifind_contract_day", FUTURE_BAR, None),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, 5),
    ):
        reg = discover(provider_id, {provider_id: {}})
        with pytest.raises(ValueError) as exc:
            reg.provider.row_spec.fetch({CoverageCell(capability, DAY, "CFFEX.IF", interval)})
        assert "binding" in str(exc.value) and "contracts_by_day" in str(exc.value)
    reg = discover("ifind_contract_day", {"ifind_contract_day": {}})
    with pytest.raises(ValueError, match="commodity product-batch"):
        reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR, DAY, "SHFE.rb")})
