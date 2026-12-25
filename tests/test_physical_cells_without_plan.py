from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from joseph_dal import CoverageCell, select_preflight
from joseph_dal.batch import _BatchSource
from joseph_dal.capability_ids import (
    EXECUTION_COSTS,
    FUTURE_BAR,
    FUTURE_BAR_MINUTE,
)
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from joseph_dal.preflight import SourceSpec, preflight
from joseph_dal.row_registration import register_row_provider
from joseph_dal.schemas import default_registry
from test_client_economics import economic_response
from test_commodity_offline import response as commodity_response
from test_legacy_cache_not_merged import tree_digests
from test_providers import Vendor, discover, ingest_and_stream

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind import providers
from joseph_dal_ifind.client import IfindClient
from joseph_dal_ifind.row_fetch import _cell_key as row_fetch_cell_key
from joseph_dal_ifind.row_fetch import fetch_bars, fetch_contract_day

DAY = date(2026, 12, 4)
OTHER_DAY = date(2026, 12, 7)
PLAN = {DAY.isoformat(): ["IF2612.CFE", "IF2701.CFE"]}
RETIRED_MESSAGE = (
    "contracts_by_day is retired; use DAL catalog binding for product/day-only cost cells "
    "or canonical physical cells for direct daily/minute acquisition"
)
BASELINE_NO_PLAN_SOURCES = {
    "ifind_contract_day": (
        "ifind_contract_day:0f59d5d53c364f904c6ca667b1021211e6260f78af78318e2cf7fd1931df7944"
    ),
    "ifind_contract_bars": (
        "ifind_contract_bars:3a52fc43ba6e4c7062f71e094a3853ff829cb9106addf9baa20283fb5878dc2b"
    ),
    "ifind_execution_costs": (
        "ifind-execution-costs:728f1fa56e3e0bf51d480277c6113493126d71a050f1827bdfddabb6ba43b986"
    ),
}
# Plan-based source identities written by the pre-retirement build for PLAN with
# historical_database=True. Hardcoded so this test never derives them from current factories.
OLD_PLAN_SOURCES = {
    "ifind_contract_day": (
        "ifind_contract_day:49fb931c57f8e84013bbd223c3548e5b4ed1d93911fa496c7aef6b0c320f9601"
    ),
    "ifind_contract_bars": (
        "ifind_contract_bars:40c2b546fee5fc520969b9527d07388b43f6db868570e2be120467e0bb070a70"
    ),
    "ifind_execution_costs": (
        "ifind-execution-costs:86f39479047d60ece1b050f5ce1fd680a930f2e7d112fc8015ac04c1feb62d7f"
    ),
}


class RecordingVendor:
    def __init__(self):
        self.calls = []

    def query(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        if endpoint == "high_frequency":
            day_text = payload["starttime"][:10]
            return {
                "tables": [
                    {
                        "thscode": payload["codes"],
                        "time": [f"{day_text} 10:00", f"{day_text} 10:05"],
                        "table": {
                            "open": [200, 201],
                            "high": [203, 204],
                            "low": [199, 200],
                            "close": [201, 202],
                            "volume": [400, 350],
                        },
                    }
                ]
            }
        if endpoint == "cmd_history_quotation":
            codes = payload["codes"].split(",")
            day_text = payload["startdate"]
            if payload["indicators"] == "amount":
                return {
                    "tables": [
                        {"thscode": c, "time": [day_text], "table": {"amount": [1234]}}
                        for c in codes
                    ]
                }
            return {
                "tables": [
                    {
                        "thscode": c,
                        "time": [day_text],
                        "table": {
                            "open": [200],
                            "high": [203],
                            "low": [199],
                            "close": [201],
                            "volume": [100],
                        },
                    }
                    for c in codes
                ]
            }
        if endpoint == "basic_data_service":
            codes = payload["codes"].split(",")
            if "ths_transaction_procedure_rate_future" in [
                item["indicator"] for item in payload.get("indipara", [])
            ]:
                return economic_response()
            return {
                "tables": [
                    {
                        "thscode": c,
                        "table": {
                            "ths_open_interest_future": [10],
                            "ths_settle_adj_future": [202],
                            "ths_contract_listed_date_future": ["2026-04-20"],
                            "ths_last_td_date_future": ["20261218"],
                            "ths_contract_multiplier": [300],
                        },
                    }
                    for c in codes
                ]
            }
        raise AssertionError((endpoint, payload))


@pytest.fixture
def recording_vendor(monkeypatch):
    vendor = RecordingVendor()

    def forbid_transport(*a, **k):
        raise AssertionError("offline test attempted vendor HTTP transport")

    def forbid_costs(*a, **k):
        raise AssertionError("physical bar fetch attempted execution-cost lookup")

    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(IfindClient, "fetch_execution_costs", forbid_costs)
    monkeypatch.setattr(client_module, "_post", forbid_transport)
    return vendor


@pytest.fixture
def forbid_credentials_and_transport(monkeypatch):
    def fail(*a, **k):
        pytest.fail("validation failure touched credentials, client construction or transport")

    monkeypatch.setattr("joseph_api.resolve_auth", fail)
    monkeypatch.setattr(providers, "IfindClient", fail)
    monkeypatch.setattr(client_module, "IfindClient", fail)
    monkeypatch.setattr(IfindClient, "_query", fail)
    monkeypatch.setattr(client_module, "_post", fail)


@pytest.mark.parametrize("historical_database", [True, False])
def test_daily_physical_cell_fetches_without_plan(recording_vendor, tmp_path, historical_database):
    provider_settings = {
        "ifind_contract_day": {"historical_database": historical_database},
    }
    reg = discover("ifind_contract_day", provider_settings)
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612")
    result, rows = ingest_and_stream(reg, FUTURE_BAR, {cell}, tmp_path, expected_events=1)
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    (row,) = rows
    assert row["symbol"] == "CFFEX.IF2612"
    assert row["product"] == "CFFEX.IF"
    assert "subject" not in row
    assert reg.provider.row_spec.cell_key(row) == cell
    assert row_fetch_cell_key(FUTURE_BAR)(row) == cell
    assert row["known_at"].tzinfo is not None
    if historical_database:
        post_eod = datetime.fromisoformat("2026-12-04T17:00:00+08:00")
        assert row["known_at"] == post_eod
        assert row["availability_convention"] == "database-post-eod-not-real-time-arrival"
        assert all(v == post_eod for v in row["field_known_at"].values())
    else:
        assert row["availability_convention"] is None
    codes = {
        p["codes"]
        for ep, p in recording_vendor.calls
        if ep in ("cmd_history_quotation", "basic_data_service")
    }
    assert codes == {"IF2612.CFE"}
    assert all("CFFEX." not in str(p) for _, p in recording_vendor.calls)


@pytest.mark.parametrize("historical_database", [True, False])
@pytest.mark.parametrize("interval", [1, 5])
def test_minute_physical_cell_fetches_without_plan(
    recording_vendor, tmp_path, historical_database, interval
):
    provider_settings = {"historical_database": historical_database}
    reg = discover("ifind_contract_bars", {"ifind_contract_bars": provider_settings})
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF2612", interval)
    result, rows = ingest_and_stream(reg, FUTURE_BAR_MINUTE, {cell}, tmp_path, expected_events=2)
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    for row in rows:
        assert row["symbol"] == "CFFEX.IF2612"
        assert row["instrument"] == "CFFEX.IF2612"
        assert row["product"] == "CFFEX.IF"
        assert "subject" not in row
        assert row["interval"] == interval
        assert reg.provider.row_spec.cell_key(row) == cell
        assert row_fetch_cell_key(FUTURE_BAR_MINUTE)(row) == cell
        assert row["known_at"].tzinfo is not None
        if historical_database:
            assert row["known_at"] == row["bar_timestamp"]
            assert (
                row["availability_convention"]
                == "historical-viewpoint-bar-end-not-real-time-arrival"
            )
    hf_calls = [p for ep, p in recording_vendor.calls if ep == "high_frequency"]
    assert hf_calls and all(p["codes"] == "IF2612.CFE" for p in hf_calls)
    assert all(p["functionpara"]["Interval"] == str(interval) for p in hf_calls)
    assert all(
        p["starttime"].endswith("09:30:00") and p["endtime"].endswith("15:00:00") for p in hf_calls
    )


def test_minute_physical_cell_honours_custom_session_bounds(recording_vendor, tmp_path):
    settings = {
        "ifind_contract_bars": {
            "session_start": "10:00",
            "session_end": "10:10",
            "historical_database": True,
        }
    }
    reg = discover("ifind_contract_bars", settings)
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF2612", 5)
    _, rows = ingest_and_stream(reg, FUTURE_BAR_MINUTE, {cell}, tmp_path, expected_events=2)
    assert {row["bar_timestamp"].strftime("%H:%M") for row in rows} == {"10:00", "10:05"}
    hf_calls = [p for ep, p in recording_vendor.calls if ep == "high_frequency"]
    assert all(
        p["starttime"].endswith("10:00:00") and p["endtime"].endswith("10:10:00") for p in hf_calls
    )


@pytest.mark.parametrize(
    ("canonical", "vendor"),
    [
        ("SHFE.rb2503", "RB2503.SHF"),
        ("SHFE.ag2506", "AG2506.SHF"),
        ("DCE.m2503", "M2503.DCE"),
        ("DCE.cs2503", "CS2503.DCE"),
    ],
)
def test_restricted_commodity_physical_daily_without_plan(monkeypatch, tmp_path, canonical, vendor):
    calls = []
    acquisition = datetime(2026, 12, 4, 18, 0, tzinfo=UTC)

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        assert endpoint == "cmd_history_quotation"
        return commodity_response(payload["codes"], day=date.fromisoformat(payload["startdate"]))

    parse = client_module._parse_commodity_day_response
    monkeypatch.setattr(
        client_module,
        "_parse_commodity_day_response",
        lambda r, d, c, observed: parse(r, d, c, acquisition),
    )
    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr(
        client_module,
        "_post",
        lambda *a, **k: pytest.fail("offline test attempted vendor HTTP"),
    )
    reg = discover("ifind_contract_day", {"ifind_contract_day": {}})
    cell = CoverageCell(FUTURE_BAR, DAY, canonical)
    result, rows = ingest_and_stream(reg, FUTURE_BAR, {cell}, tmp_path, expected_events=1)
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    (row,) = rows
    assert row["symbol"] == canonical
    assert row["product"] == canonical[: canonical.rfind(".") + 1] + canonical.split(".")[1][:-4]
    assert "subject" not in row
    assert reg.provider.row_spec.cell_key(row) == cell
    assert row["known_at"].tzinfo is not None
    assert calls
    assert all(p["codes"] == vendor for _, p in calls)


@pytest.mark.parametrize(
    "provider_id",
    ["ifind_contract_day", "ifind_contract_bars", "ifind_execution_costs"],
)
@pytest.mark.parametrize(
    "plan",
    [
        {},
        {DAY.isoformat(): ["IF2612.CFE"]},
        {DAY.isoformat(): ["IF2612.CFE", "IF2701.CFE"]},
        {"not-a-date": ["IF2612.CFE"]},
        [],
        "IF2612.CFE",
        0,
        False,
    ],
)
def test_non_none_contracts_by_day_fails_with_exact_migration_diagnostic(
    forbid_credentials_and_transport, provider_id, plan
):
    factory = providers.DAL_PROVIDERS[provider_id]
    with pytest.raises(ValueError) as exc:
        factory.create(credentials=None, contracts_by_day=plan)
    assert str(exc.value) == RETIRED_MESSAGE

    create = {
        "ifind_contract_day": providers._create_contract_day,
        "ifind_contract_bars": providers._create_contract_bars,
        "ifind_execution_costs": providers.costs._create,
    }[provider_id]
    with pytest.raises(ValueError) as direct_exc:
        create(credentials=None, contracts_by_day=plan)
    assert str(direct_exc.value) == RETIRED_MESSAGE


@pytest.mark.parametrize(
    "provider_id",
    ["ifind_contract_day", "ifind_contract_bars", "ifind_execution_costs"],
)
@pytest.mark.parametrize("plan", [{}, PLAN])
def test_non_none_contracts_by_day_fails_discovery_before_credentials(
    forbid_credentials_and_transport, provider_id, plan
):
    from joseph_dal import discover_batch_providers
    from joseph_dal.exceptions import ProviderDiscoveryError

    with pytest.raises(ProviderDiscoveryError) as exc:
        discover_batch_providers(
            [providers],
            provider_ids={provider_id},
            schemas=default_registry(),
            provider_settings={provider_id: {"contracts_by_day": plan}},
            explicit={"refresh_token": "fake"},
            controlled=True,
        )
    assert "contracts_by_day" in str(exc.value)


@pytest.mark.parametrize("provider_id", ["ifind_contract_day", "ifind_contract_bars"])
def test_physical_cells_with_non_none_plan_fail_at_discovery(
    forbid_credentials_and_transport, provider_id
):
    with pytest.raises(ValueError) as exc:
        providers.DAL_PROVIDERS[provider_id].create(
            credentials=None, contracts_by_day={DAY.isoformat(): ["IF2701.CFE"]}
        )
    assert str(exc.value) == RETIRED_MESSAGE


@pytest.mark.parametrize(
    ("provider_id", "capability", "interval", "bound_too"),
    [
        ("ifind_contract_day", FUTURE_BAR, None, False),
        ("ifind_contract_day", FUTURE_BAR, None, True),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, 1, False),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, 5, False),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, 5, True),
    ],
)
def test_product_cells_without_binding_or_without_cell_entry_fail_before_credentials(
    forbid_credentials_and_transport, provider_id, capability, interval, bound_too
):
    reg = discover(provider_id, {provider_id: {}})
    cell = CoverageCell(capability, DAY, "CFFEX.IF", interval)
    bindings = [None]
    if bound_too:
        bindings.append(ContractBinding(by_product_day={("CFFEX.IH", DAY): ("CFFEX.IH2612",)}))
        bindings.append(
            ContractBinding(by_product_day={("CFFEX.IF", OTHER_DAY): ("CFFEX.IF2612",)})
        )
    for binding in bindings:
        with contract_binding_scope(binding), pytest.raises(ValueError) as exc:
            reg.provider.row_spec.fetch({cell})
        message = str(exc.value)
        assert "binding" in message and ("migrate" in message or "retired" in message)


def test_execution_costs_without_binding_or_cell_entry_fail_before_credentials(
    forbid_credentials_and_transport,
):
    reg = discover("ifind_execution_costs", {"ifind_execution_costs": {}})
    cell = CoverageCell(EXECUTION_COSTS, DAY, None)
    for binding in (
        None,
        ContractBinding(by_day={OTHER_DAY: ("CFFEX.IF2612",)}),
        ContractBinding(by_day={DAY: ()}),
    ):
        with (
            contract_binding_scope(binding),
            pytest.raises(ValueError, match="binding|contracts_by_day"),
        ):
            reg.provider.row_spec.fetch({cell})


@pytest.mark.parametrize(
    ("provider_id", "capability", "symbol", "interval", "pattern"),
    [
        ("ifind_contract_day", FUTURE_BAR, "IF2612.CFE", None, "canonical physical|raw vendor"),
        ("ifind_contract_day", FUTURE_BAR, "IF", None, "retired"),
        ("ifind_contract_day", FUTURE_BAR, "SHFE.rb", None, "commodity product-batch"),
        ("ifind_contract_day", FUTURE_BAR, "DCE.pp2503", None, "canonical|physical|unsupported"),
        (
            "ifind_contract_bars",
            FUTURE_BAR_MINUTE,
            "IF2612.CFE",
            5,
            "canonical physical|raw vendor",
        ),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "IF", 5, "retired"),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "SHFE.rb", 5, "commodity product-batch"),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "CFFEX.IF2612", 3, "interval"),
    ],
)
def test_invalid_physical_and_bare_cells_fail_before_credentials_without_plan(
    forbid_credentials_and_transport, provider_id, capability, symbol, interval, pattern
):
    reg = discover(provider_id, {})
    cell = CoverageCell(capability, DAY, symbol, interval)
    with pytest.raises(ValueError, match=pattern):
        reg.provider.row_spec.fetch({cell})


def test_minute_commodity_physical_cell_and_commodity_clock_rules_fail_before_credentials(
    forbid_credentials_and_transport,
):
    min_reg = discover("ifind_contract_bars", {"ifind_contract_bars": {}})
    with pytest.raises(ValueError, match="CFFEX"):
        min_reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR_MINUTE, DAY, "SHFE.rb2503", 5)})

    day_reg = discover("ifind_contract_day", {"ifind_contract_day": {"historical_database": True}})
    with pytest.raises(ValueError, match="commodity historical-database"):
        day_reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR, DAY, "SHFE.rb2503")})

    today_reg = discover("ifind_contract_day", {"ifind_contract_day": {}})
    shanghai_today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    with pytest.raises(ValueError, match="before Shanghai today"):
        today_reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR, shanghai_today, "DCE.m2503")})


def test_bound_product_cells_and_mixed_batches_keep_canonical_behavior(monkeypatch, tmp_path):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(client_module, "_post", lambda *a, **k: pytest.fail("vendor HTTP"))
    binding = ContractBinding(by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2612", "CFFEX.IF2701")})
    day_reg = discover("ifind_contract_day", {"ifind_contract_day": {"historical_database": True}})
    product_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    physical_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612")
    with contract_binding_scope(binding):
        _, daily_rows = ingest_and_stream(
            day_reg,
            FUTURE_BAR,
            {product_cell, physical_cell},
            tmp_path / "mixed-day",
            expected_events=3,
        )
    by_cell = {}
    for row in daily_rows:
        by_cell.setdefault(day_reg.provider.row_spec.cell_key(row), []).append(row)
    assert set(by_cell) == {product_cell, physical_cell}
    assert all(
        r["subject"] == "CFFEX.IF" and r["product"] == "CFFEX.IF" for r in by_cell[product_cell]
    )
    assert len(by_cell[physical_cell]) == 1 and "subject" not in by_cell[physical_cell][0]

    min_reg = discover(
        "ifind_contract_bars", {"ifind_contract_bars": {"historical_database": True}}
    )
    min_product = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)
    min_physical = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF2612", 5)
    with contract_binding_scope(binding):
        _, minute_rows = ingest_and_stream(
            min_reg,
            FUTURE_BAR_MINUTE,
            {min_product, min_physical},
            tmp_path / "mixed-minute",
            expected_events=6,
        )
    by_min_cell = {}
    for row in minute_rows:
        by_min_cell.setdefault(min_reg.provider.row_spec.cell_key(row), []).append(row)
    assert set(by_min_cell) == {min_product, min_physical}
    assert all(r["subject"] == "CFFEX.IF" for r in by_min_cell[min_product])
    assert all("subject" not in r and r["product"] == "CFFEX.IF" for r in by_min_cell[min_physical])


def test_no_plan_source_identity_snapshots_and_semantic_inputs(monkeypatch):
    expected = dict(BASELINE_NO_PLAN_SOURCES)
    for provider_id, baseline_source in expected.items():
        reg = discover(provider_id, {provider_id: {}})
        assert reg.provider.row_spec.source_identity == baseline_source
        with contract_binding_scope(
            ContractBinding(
                by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2612",)},
                by_day={DAY: ("CFFEX.IF2612",)},
            )
        ):
            assert reg.provider.row_spec.source_identity == baseline_source

    day_hist = discover("ifind_contract_day", {"ifind_contract_day": {"historical_database": True}})
    min_hist = discover(
        "ifind_contract_bars", {"ifind_contract_bars": {"historical_database": True}}
    )
    cost_hist = discover(
        "ifind_execution_costs", {"ifind_execution_costs": {"historical_database": True}}
    )
    for reg in (day_hist, min_hist, cost_hist):
        assert reg.provider.row_spec.source_identity != BASELINE_NO_PLAN_SOURCES[reg.provider_id]
    min_start = discover(
        "ifind_contract_bars",
        {"ifind_contract_bars": {"session_start": "09:35", "session_end": "14:55"}},
    )
    assert (
        min_start.provider.row_spec.source_identity
        != BASELINE_NO_PLAN_SOURCES["ifind_contract_bars"]
    )
    monkeypatch.setattr(providers, "COMMODITY_MAPPING_VERSION", "different-mapping-version")
    changed_day = discover("ifind_contract_day", {"ifind_contract_day": {}})
    assert (
        changed_day.provider.row_spec.source_identity
        != BASELINE_NO_PLAN_SOURCES["ifind_contract_day"]
    )


@pytest.mark.parametrize(
    ("provider_id", "capability", "symbol", "interval", "expected_rows"),
    [
        ("ifind_contract_day", FUTURE_BAR, "CFFEX.IF2612", None, 1),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "CFFEX.IF2612", 5, 2),
    ],
)
def test_no_plan_cold_warm_and_expansion_reuse_only_no_plan_cache(
    monkeypatch, tmp_path, provider_id, capability, symbol, interval, expected_rows
):
    vendor = RecordingVendor()

    def forbid_transport(*a, **k):
        raise AssertionError("offline no-plan test attempted vendor HTTP")

    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(client_module, "_post", forbid_transport)
    cell1 = CoverageCell(capability, DAY, symbol, interval)
    cell2 = CoverageCell(capability, OTHER_DAY, symbol, interval)
    cache_dir = tmp_path / "cache"
    settings = {provider_id: {"historical_database": True}}
    reg1 = discover(provider_id, settings)
    no_plan_source = reg1.provider.row_spec.source

    first = select_preflight(
        {cell1},
        [provider_id],
        {provider_id: reg1},
        work_dir=tmp_path / "first-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert first.manifest["status"] == "success"
    calls_after_first = len(vendor.calls)
    assert calls_after_first > 0
    assert first.manifest["source_counters"]["dispatches"] > 0
    first_rows = [
        row
        for rev in first.revisions
        for _, _, row in reg1.provider.iter_events(rev.revision, capability)
    ]
    assert len(first_rows) == expected_rows
    assert all(row["symbol"] == symbol for row in first_rows)
    assert {r.revision.record.source for r in first.revisions} == {no_plan_source}

    warm = select_preflight(
        {cell1},
        [provider_id],
        {provider_id: reg1},
        work_dir=tmp_path / "warm-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert len(vendor.calls) == calls_after_first
    assert warm.manifest["source_counters"]["dispatches"] == 0
    assert [r.revision.record.revision_id for r in warm.revisions] == [
        r.revision.record.revision_id for r in first.revisions
    ]

    expanded = select_preflight(
        {cell1, cell2},
        [provider_id],
        {provider_id: reg1},
        work_dir=tmp_path / "expanded-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert expanded.manifest["status"] == "success"
    assert len(vendor.calls) > calls_after_first
    new_day_text = OTHER_DAY.isoformat()
    expansion_calls = [
        p
        for ep, p in vendor.calls[calls_after_first:]
        if ep in ("cmd_history_quotation", "high_frequency") and p.get("indicators") != "amount"
    ]
    assert expansion_calls
    for payload in expansion_calls:
        day_text = payload.get("startdate") or payload["starttime"][:10]
        assert day_text == new_day_text
    assert all(r.revision.record.source == no_plan_source for r in expanded.revisions)
    covered = set().union(*(reg1.provider.coverage(r.revision).cells for r in expanded.revisions))
    assert covered == {cell1, cell2}

    # Re-discovering with the same no-plan settings (or an active binding) keeps the same
    # source identity and warm revision.
    reg2 = discover(provider_id, settings)
    assert reg2.provider.row_spec.source == no_plan_source
    calls_before_bound_warm = len(vendor.calls)
    with contract_binding_scope(
        ContractBinding(by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2701",)})
    ):
        bound_warm = select_preflight(
            {cell1},
            [provider_id],
            {provider_id: reg2},
            work_dir=tmp_path / "bound-warm-work",
            cache_dir=cache_dir,
            persist_manifest=False,
        )[1]
    assert len(vendor.calls) == calls_before_bound_warm
    assert [r.revision.record.revision_id for r in bound_warm.revisions] == [
        r.revision.record.revision_id for r in first.revisions
    ]


def test_no_plan_and_old_plan_revisions_share_cache_without_mixing_or_pin_crossing(
    monkeypatch, tmp_path
):
    for provider_id, capability, interval in (
        ("ifind_contract_day", FUTURE_BAR, None),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, 5),
    ):
        vendor = RecordingVendor()
        monkeypatch.setattr(IfindClient, "_query", vendor.query)
        old_root, new_reg, _legacy_reg, old_source, _record = _publish_old_plan_revision(
            monkeypatch, tmp_path / f"setup-{provider_id}", provider_id, minute=bool(interval)
        )
        assert old_source != new_reg.provider.row_spec.source
        monkeypatch.setattr(IfindClient, "_query", vendor.query)
        old_before = tree_digests(old_root)
        cache_dir = old_root.parent.parent
        cell = CoverageCell(capability, DAY, "CFFEX.IF2612", interval)

        local = select_preflight(
            {cell},
            [provider_id],
            {provider_id: new_reg},
            work_dir=tmp_path / f"local-work-{provider_id}",
            cache_dir=cache_dir,
            persist_manifest=False,
        )[1]
        assert local.manifest["status"] == "success"
        assert vendor.calls
        assert all(r.revision._root != old_root for r in local.revisions)
        assert {r.revision.record.source for r in local.revisions} == {
            new_reg.provider.row_spec.source
        }
        new_root = Path(local.revisions[0].revision._root)
        new_before = tree_digests(new_root)

        def forbid(*a, **k):
            raise AssertionError("strict_local pin check attempted network/vendor access")

        monkeypatch.setattr(IfindClient, "_query", forbid)
        monkeypatch.setattr(client_module, "_post", forbid)

        own_pin = select_preflight(
            {cell},
            [provider_id],
            {provider_id: new_reg},
            work_dir=tmp_path / f"own-pin-work-{provider_id}",
            cache_dir=None,
            read_policy="strict_local",
            revisions=(new_root,),
            persist_manifest=False,
        )[1]
        assert own_pin.manifest["strict_local_zero_host_live"] is True
        assert own_pin.manifest["source_counters"]["dispatches"] == 0

        with pytest.raises(ValueError, match="revision identity mismatch"):
            preflight(
                {cell},
                SourceSpec(
                    _BatchSource(
                        new_reg,
                        new_reg.capabilities[capability],
                        "strict_local",
                        tmp_path / f"pin-work-{provider_id}",
                        tmp_path / f"pin-target-{provider_id}",
                        on_gap="reject",
                    ),
                    revisions=(old_root,),
                ),
                persist_manifest=False,
            )
        assert tree_digests(old_root) == old_before
        assert tree_digests(new_root) == new_before


def _publish_old_plan_revision(monkeypatch, tmp_path, provider_id, *, minute):
    monkeypatch.setattr(IfindClient, "_query", RecordingVendor().query)
    capability = FUTURE_BAR_MINUTE if minute else FUTURE_BAR
    settings = {provider_id: {"historical_database": True}}
    new_reg = discover(provider_id, settings)
    spec = new_reg.provider.row_spec
    old_source = OLD_PLAN_SOURCES[provider_id]
    assert spec.source != old_source
    cell = CoverageCell(capability, DAY, "CFFEX.IF2612", 5 if minute else None)
    if minute:
        tz = ZoneInfo("Asia/Shanghai")
        rows = list(
            fetch_bars(
                {cell},
                client=IfindClient("fake"),
                instruments={cell: "IF2612.CFE"},
                intervals={
                    cell: (
                        datetime(2026, 12, 4, 9, 30, tzinfo=tz),
                        datetime(2026, 12, 4, 15, 0, tzinfo=tz),
                    )
                },
                historical_database=True,
            )
        )
    else:
        rows = list(
            fetch_contract_day(
                {cell},
                client=IfindClient("fake"),
                contracts_by_cell={cell: ("IF2612.CFE",)},
                historical_database=True,
            )
        )

    def cell_key(row):
        day = row["day"]
        day = day.date() if isinstance(day, datetime) else day
        symbol = row.get("subject") if row.get("subject") is not None else row["symbol"]
        return CoverageCell(capability, day, symbol, row.get("interval"))

    legacy_spec = replace(
        spec,
        source_identity=old_source,
        fetch=lambda requested: [r for r in rows if cell_key(r) in set(requested)],
        cell_key=cell_key,
    )
    legacy_reg = register_row_provider(legacy_spec, registry=default_registry())
    result = select_preflight(
        {cell},
        [provider_id],
        {provider_id: legacy_reg},
        work_dir=tmp_path / f"legacy-work-{provider_id}",
        cache_dir=tmp_path / f"legacy-cache-{provider_id}",
        persist_manifest=False,
    )[1]
    legacy_root = Path(result.revisions[0].revision._root)
    assert legacy_root.is_dir()
    record = result.revisions[0].revision.record
    return legacy_root, new_reg, legacy_reg, old_source, record


@pytest.mark.parametrize("provider_id", ["ifind_contract_day", "ifind_contract_bars"])
def test_old_plan_pins_untouched_and_readable_only_with_writing_source(
    monkeypatch, tmp_path, provider_id
):
    from joseph_dal.preflight import IncompatibleRevisionError

    capability = FUTURE_BAR if provider_id == "ifind_contract_day" else FUTURE_BAR_MINUTE
    interval = None if capability == FUTURE_BAR else 5
    cell = CoverageCell(capability, DAY, "CFFEX.IF2612", interval)
    legacy_root, new_reg, writing_reg, old_source, record = _publish_old_plan_revision(
        monkeypatch, tmp_path / "publish", provider_id, minute=interval is not None
    )
    assert new_reg.provider.row_spec.source != old_source
    assert record.source == old_source
    pin_file = tmp_path / f"{provider_id}-pin.json"
    pin_file.write_text(record.to_json(), encoding="utf-8")
    root_before = tree_digests(legacy_root)
    pin_before = pin_file.read_bytes()

    def forbid(*a, **k):
        raise AssertionError("strict_local pin read attempted credentials or network")

    monkeypatch.setattr("joseph_api.resolve_auth", forbid)
    monkeypatch.setattr(IfindClient, "_query", forbid)
    monkeypatch.setattr(client_module, "_post", forbid)

    with pytest.raises(IncompatibleRevisionError, match="revision identity mismatch"):
        select_preflight(
            {cell},
            [provider_id],
            {provider_id: new_reg},
            work_dir=tmp_path / "new-strict-work",
            cache_dir=None,
            read_policy="strict_local",
            revisions=(legacy_root,),
            expected_record=record,
            persist_manifest=False,
        )
    assert tree_digests(legacy_root) == root_before
    assert pin_file.read_bytes() == pin_before

    _, offline = select_preflight(
        {cell},
        [provider_id],
        {provider_id: writing_reg},
        work_dir=tmp_path / "writing-strict-work",
        cache_dir=None,
        read_policy="strict_local",
        revisions=(legacy_root,),
        expected_record=record,
        persist_manifest=False,
    )
    assert offline.manifest["status"] == "success"
    assert offline.manifest["strict_local_zero_host_live"] is True
    assert offline.manifest["source_counters"]["dispatches"] == 0
    rows = [
        row
        for rev in offline.revisions
        for _, _, row in writing_reg.provider.iter_events(rev.revision, capability)
    ]
    assert len(rows) == (2 if interval else 1)
    assert all(r["symbol"] == "CFFEX.IF2612" for r in rows)
    assert tree_digests(legacy_root) == root_before
    assert pin_file.read_bytes() == pin_before


@pytest.mark.parametrize("provider_id", ["ifind_contract_day", "ifind_contract_bars"])
def test_no_plan_local_first_misses_old_plan_source_cache(monkeypatch, tmp_path, provider_id):
    capability = FUTURE_BAR if provider_id == "ifind_contract_day" else FUTURE_BAR_MINUTE
    interval = None if capability == FUTURE_BAR else 5
    legacy_root, new_reg, _writing_reg, old_source, _record = _publish_old_plan_revision(
        monkeypatch, tmp_path / "legacy", provider_id, minute=interval is not None
    )
    before = tree_digests(legacy_root)
    vendor = RecordingVendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    cell = CoverageCell(capability, DAY, "CFFEX.IF2612", interval)
    cache_dir = legacy_root.parent.parent

    cold = select_preflight(
        {cell},
        [provider_id],
        {provider_id: new_reg},
        work_dir=tmp_path / f"cold-work-{provider_id}",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert cold.manifest["status"] == "success"
    assert vendor.calls
    assert all(r.revision._root != legacy_root for r in cold.revisions)
    assert {r.revision.record.source for r in cold.revisions} == {new_reg.provider.row_spec.source}
    assert new_reg.provider.row_spec.source != old_source
    assert tree_digests(legacy_root) == before

    calls_after_cold = len(vendor.calls)
    warm = select_preflight(
        {cell},
        [provider_id],
        {provider_id: new_reg},
        work_dir=tmp_path / f"warm-work-{provider_id}",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert len(vendor.calls) == calls_after_cold
    assert {r.revision.record.revision_id for r in warm.revisions} == {
        r.revision.record.revision_id for r in cold.revisions
    }
    assert tree_digests(legacy_root) == before
