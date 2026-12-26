import hashlib
import json
from datetime import timedelta

import pytest
from joseph_dal import CoverageCell, discover_batch_providers, schemas, select_preflight
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from joseph_dal.schemas import default_registry
from test_client_economics import (
    DAY,
    catalog_response,
    enumeration,
)
from test_client_economics import (
    history_opens as history_opens,  # noqa: PLC0414
)
from test_physical_cells_without_plan import RecordingVendor

from joseph_dal_ifind.client import MARGIN_RATE_FIELDS, IfindClient

pytestmark = pytest.mark.skipif(not hasattr(schemas, "EXECUTION_TERMS"), reason="requires v2 DAL")
A, B = "CFFEX.IF2612", "CFFEX.IF2701"
BIND = ContractBinding(by_product_day={("CFFEX.IF", DAY): (A, B)})
BAR = "ifind_contract_day"
CAT = "ifind_contract_catalog"
TERMS = "ifind_execution_terms"


def discover(name, **settings):
    from joseph_dal_ifind import futures_v2

    return discover_batch_providers(
        [futures_v2],
        schemas=default_registry(),
        provider_ids={name},
        provider_settings={name: settings},
    )[name]


@pytest.fixture
def vendor(monkeypatch):
    vendor = RecordingVendor()

    def query(self, endpoint, payload):
        data = vendor.query(endpoint, payload)
        if "amount" in payload.get("indicators", "").split(","):
            for item in data["tables"]:
                item["table"]["amount"] = [1234]
        return data

    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr(
        "joseph_dal_ifind.client._post", lambda *a, **kw: pytest.fail("live transport")
    )
    return vendor


def test_sparse_union_warm_and_replay(tmp_path, vendor):
    reg = discover(BAR)
    cells = {CoverageCell("future-bar", DAY, s) for s in ("CFFEX.IF", A)}
    cells.add(CoverageCell("future-bar", DAY - timedelta(days=1), B))

    def prepare():
        return select_preflight(
            cells,
            [BAR],
            {BAR: reg},
            work_dir=tmp_path / "work",
            cache_dir=tmp_path / "cache",
            contract_binding=BIND,
        )[1]

    result = prepare()
    assert len(vendor.calls) == 4
    assert [p["codes"] for _, p in vendor.calls if "indicators" in p] == [
        "IF2701.CFE",
        "IF2612.CFE,IF2701.CFE",
    ]
    rows = [
        r
        for rev in result.revisions
        for _, _, r in reg.provider.iter_events(rev.revision, "future-bar")
    ]
    assert len(rows) == 4
    assert all(
        "multiplier" not in row and "margin_rate_long" not in row and row["amount"] == 1234
        for row in rows
    )
    assert all(row["known_at"].date() > DAY and row["field_known_at"]["close"] for row in rows)
    vendor.calls.clear()
    prepare()
    _, replay = select_preflight(
        cells,
        [BAR],
        {BAR: reg},
        work_dir=tmp_path / "replay",
        manifest=result.manifest,
        read_policy="strict_local",
        contract_binding=BIND,
    )
    assert replay.manifest["status"] == "success"
    assert not vendor.calls


def test_terms_no_quotes_or_null_defaults(tmp_path, monkeypatch, vendor):
    reg = discover(TERMS)

    unknown = True

    def query(self, endpoint, payload):
        data = vendor.query(endpoint, payload)
        for item in data["tables"]:
            item["table"].update(
                {field: [0.12 * scale] for field, scale in MARGIN_RATE_FIELDS.values()}
            )
        if unknown:
            data["tables"][0]["table"]["ths_transaction_procedure_fee_future"] = [None]
        return data

    monkeypatch.setattr(IfindClient, "_query", query)
    with contract_binding_scope(BIND):
        rows = list(reg.provider.row_spec.fetch({CoverageCell("execution-terms", DAY, None)}).rows)
    assert len(vendor.calls) == 1 and vendor.calls[0][0] == "basic_data_service"
    assert all(
        row["rate"] == pytest.approx(0.000023)
        and row["margin_rate_long"] == row["hedge_margin_rate_short"] == 0.12
        and "multiplier" not in row
        for row in rows
    )
    assert rows[0]["fixed_per_lot"] == 0 and rows[1]["fixed_per_lot"] is None
    assert "fixed_per_lot" in rows[1]["missing"]
    unknown = False
    result = select_preflight(
        {CoverageCell("execution-terms", DAY, None)},
        [TERMS],
        {TERMS: reg},
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
        contract_binding=BIND,
    )[1]
    assert result.manifest["status"] == "success"


def test_catalog_pinned_tick(tmp_path, monkeypatch, vendor):
    path = tmp_path / "ticks.json"
    data = [
        {"day": DAY.isoformat(), "symbol": s, "tick_size": 0.2, "known_at": "2026-12-10T03:00:00Z"}
        for s in (A, B)
    ]
    path.write_text(json.dumps(data))
    pin = hashlib.sha256(path.read_bytes()).hexdigest()
    reg = discover(CAT, tick_path=str(path), tick_sha256=pin)
    monkeypatch.setattr(IfindClient, "_fetch_exchange_enumeration", lambda *args: enumeration())

    def query(self, endpoint, payload):
        if len(payload["indipara"]) == 2:
            return catalog_response()
        return vendor.query(endpoint, payload)

    monkeypatch.setattr(IfindClient, "_query", query)
    cell = CoverageCell("future-contract-catalog", DAY, "CFFEX.IF")
    result = reg.provider.row_spec.fetch({cell})
    assert cell in result.completeness
    assert all(
        row["tick_size"] == 0.2 and row["multiplier"] == 300 and row["tick_sha256"] == pin
        for row in result.rows
    )
    prepared = select_preflight(
        {cell}, [CAT], {CAT: reg}, work_dir=tmp_path / "work", cache_dir=tmp_path / "cache"
    )[1]
    assert prepared.manifest["status"] == "success"
    vendor.calls.clear()
    path.write_text("[]")
    with pytest.raises(ValueError, match="digest"):
        reg.provider.row_spec.fetch({cell})
    assert not vendor.calls


def test_failed_day_retried_without_refetch_of_prepared_day(tmp_path, monkeypatch, vendor):
    reg = discover(BAR)
    first = CoverageCell("future-bar", DAY - timedelta(days=1), B)
    second = CoverageCell("future-bar", DAY, A)

    def prepare(cells):
        return select_preflight(
            cells, [BAR], {BAR: reg}, work_dir=tmp_path / "work", cache_dir=tmp_path / "cache"
        )[1]

    prepare({first})

    def fail(self, endpoint, payload):
        assert payload["codes"] == "IF2612.CFE"
        raise RuntimeError("fixture failure")

    with monkeypatch.context() as patch:
        patch.setattr(IfindClient, "_query", fail)
        from joseph_dal.exceptions import DalHostError

        with pytest.raises(DalHostError):
            prepare({first, second})
    vendor.calls.clear()
    assert prepare({first, second}).manifest["status"] == "success"
    assert [p["codes"] for _, p in vendor.calls] == ["IF2612.CFE"] * 2


def test_bare_product_rejected_before_binding_or_io(monkeypatch):
    from joseph_dal_ifind import futures_v2

    def refuse(*args, **kwargs):
        pytest.fail("bare product reached binding, credentials or vendor")

    monkeypatch.setattr(futures_v2, "bound_vendor_contracts", refuse)
    monkeypatch.setattr(futures_v2, "current_contract_binding", refuse)
    monkeypatch.setattr("joseph_api.resolve_auth", refuse)
    monkeypatch.setattr(futures_v2, "IfindClient", refuse)
    reg = discover(BAR)
    with pytest.raises(ValueError, match=r"bare product 'IF'.*'CFFEX\.IF'"):
        reg.provider.row_spec.fetch({CoverageCell("future-bar", DAY, "IF")})


@pytest.mark.parametrize(
    "name,settings",
    [
        (CAT, {"historical_enumeration": True}),
        (CAT, {"historical_enumeration": "true", "trusted_cffex_http": True}),
        (BAR, {"historical_enumeration": True, "trusted_cffex_http": True}),
        (TERMS, {"historical_enumeration": True, "trusted_cffex_http": True}),
    ],
)
def test_archive_requires_trusted_catalog(name, settings):
    from joseph_dal.exceptions import ProviderDiscoveryError

    with pytest.raises(ProviderDiscoveryError, match="historical_enumeration"):
        discover(name, **settings)


def test_archive_observation_clock_and_fetch_reuse(tmp_path, monkeypatch, vendor, history_opens):
    from datetime import UTC, datetime

    from test_client_economics import HISTORY_DAY, historical_catalog_response

    from joseph_dal_ifind.client import IfindError

    days = (HISTORY_DAY - timedelta(days=1), HISTORY_DAY)
    path = tmp_path / "ticks.json"
    path.write_text(
        json.dumps(
            [
                {
                    "day": day.isoformat(),
                    "symbol": s,
                    "tick_size": 0.2,
                    "known_at": "2022-07-01T03:00:00Z",
                }
                for day in days
                for s in ("CFFEX.IF2208", "CFFEX.IF2209")
            ]
        )
    )
    options = {
        "tick_path": str(path),
        "tick_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "trusted_cffex_http": True,
    }
    default = discover(CAT, **options).provider.row_spec.source_identity
    assert (
        discover(CAT, **options, historical_enumeration=False).provider.row_spec.source_identity
        == default
    )
    spec = discover(CAT, **options, historical_enumeration=True).provider.row_spec
    assert spec.source_identity != default

    def query(self, endpoint, payload):
        if len(payload["indipara"]) == 2:
            return historical_catalog_response()
        return vendor.query(endpoint, payload)

    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr(
        IfindClient, "_fetch_exchange_enumeration", lambda *a: pytest.fail("quote fallback")
    )
    cells = {CoverageCell("future-contract-catalog", day, "CFFEX.IF") for day in days}
    start = datetime.now(UTC)
    result = spec.fetch(cells)
    assert history_opens == [7]
    assert len(result.rows) == 4
    assert all(
        row["field_known_at"]["listing_date"] >= start
        and datetime.fromisoformat(row["observed_at"]) >= start
        for row in result.rows
    )
    assert all(result.completeness[cell] >= start for cell in cells)
    spec.fetch(cells)
    assert history_opens == [7, 7]
    with pytest.raises(IfindError):
        spec.fetch(
            {CoverageCell("future-contract-catalog", HISTORY_DAY - timedelta(days=2), "CFFEX.IF")}
        )
    research = discover(CAT, **options, historical_database=True)
    assert research.provider.row_spec.source_identity not in {default, spec.source_identity}
    result = research.provider.row_spec.fetch(cells)
    for cell in cells:
        assert result.completeness[cell].isoformat() == f"{cell.day}T09:00:00+08:00"
    for row in result.rows:
        assert row["availability_basis"] == "caller-attested-research"
        assert row["availability_convention"].startswith("assumed-preopen")
        assert datetime.fromisoformat(row["source_completeness_at"]) >= start
        assert datetime.fromisoformat(row["observed_at"]) >= start
        assert row["field_known_at"]["tick_size"] == datetime.fromisoformat("2022-07-01T03:00:00Z")
        assert (
            row["known_at"]
            == row["timestamp"]
            == row["field_known_at"]["multiplier"]
            == row["field_known_at"]["listing_date"]
        )
        assert row["known_at"].isoformat() == f"{row['day']}T09:00:00+08:00"
    prepared = select_preflight(
        cells, [CAT], {CAT: research}, work_dir=tmp_path / "work", cache_dir=tmp_path / "cache"
    )[1]
    assert prepared.manifest["status"] == "success"
    ticks = json.loads(path.read_bytes())
    late = datetime.fromisoformat("2022-07-19T12:00:00+08:00")
    ticks[0]["known_at"] = late.isoformat()
    path.write_text(json.dumps(ticks))
    options["tick_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    delayed = discover(CAT, **options, historical_database=True).provider.row_spec.fetch(cells)
    assert (
        delayed.completeness[CoverageCell("future-contract-catalog", days[0], "CFFEX.IF")] == late
    )
    assert max(row["known_at"] for row in delayed.rows if row["day"] == days[0]) == late


@pytest.mark.parametrize("name", [BAR, TERMS, CAT])
def test_research_requires_boolean_and_archive_trust(name):
    from joseph_dal.exceptions import ProviderDiscoveryError

    with pytest.raises(ProviderDiscoveryError, match="historical_database"):
        discover(name, historical_database="true")
    if name == CAT:
        with pytest.raises(ProviderDiscoveryError, match="historical_database"):
            discover(name, historical_database=True, tick_path="unused", tick_sha256="0" * 64)


@pytest.mark.parametrize("name,hour", [(BAR, 17), (TERMS, 9)])
def test_research_fields_preserve_observed_times(tmp_path, vendor, name, hour):
    from datetime import UTC, datetime

    reg = discover(name, historical_database=True)
    assert reg.provider.row_spec.source_identity != discover(name).provider.row_spec.source_identity
    cell = (
        CoverageCell("future-bar", DAY, A)
        if name == BAR
        else CoverageCell("execution-terms", DAY, None)
    )
    start = datetime.now(UTC)
    with contract_binding_scope(BIND):
        result = reg.provider.row_spec.fetch({cell})
    assert result.rows
    for row in result.rows:
        assert row["availability_basis"] == "caller-attested-research"
        assert row["availability_convention"].startswith("assumed-")
        assert datetime.fromisoformat(row["observed_at"]) >= start
        assert all(
            datetime.fromisoformat(v) >= start for v in row["source_field_known_at"].values()
        )
        assert set(row["field_known_at"].values()) == {row["known_at"]}
        assert row["timestamp"] == row["known_at"]
        assert row["known_at"].isoformat() == f"{DAY}T{hour:02}:00:00+08:00"
    prepared = select_preflight(
        {cell},
        [name],
        {name: reg},
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
        contract_binding=BIND,
    )[1]
    assert prepared.manifest["status"] == "success"


def test_research_rejects_relabel_and_early_data():
    from joseph_dal_ifind.futures_v2 import _research_row

    with pytest.raises(ValueError, match="relabel"):
        _research_row({"availability_basis": "caller-attested-research"}, "future-bar")
    with pytest.raises(ValueError, match="precedes"):
        _research_row({"day": DAY, "observed_at": f"{DAY}T16:59:59+08:00"}, "future-bar")


def test_empty_research_catalog_keeps_observed_completeness(monkeypatch):
    from datetime import UTC, datetime

    from joseph_dal.row_provider import RowFetchResult

    from joseph_dal_ifind import futures_v2

    cell = CoverageCell("future-contract-catalog", DAY, "CFFEX.IF")
    stamp = datetime(2026, 12, 20, tzinfo=UTC)
    empty = RowFetchResult([], frozenset({cell}), completeness={cell: stamp})
    monkeypatch.setattr(futures_v2, "fetch_catalog_result", lambda *a, **kw: empty)
    result = futures_v2._catalog(None, {cell}, {}, "pin", True)
    assert result.covered_empty == {cell}
    assert result.completeness == {cell: stamp}


def _pinned_tick(tmp_path):
    path = tmp_path / "ticks.json"
    path.write_text(
        json.dumps(
            [
                {
                    "day": DAY.isoformat(),
                    "symbol": A,
                    "tick_size": 0.2,
                    "known_at": "2026-12-10T03:00:00Z",
                }
            ]
        )
    )
    return str(path), hashlib.sha256(path.read_bytes()).hexdigest()


def test_v2_entry_points_resolve_to_registered_factories(tmp_path):
    from importlib.metadata import entry_points

    from joseph_dal import PROVIDER_ENTRY_POINT_GROUP
    from joseph_dal.ingest import discover as ingest_discover

    from joseph_dal_ifind import futures_v2, providers

    eps = {
        ep.name: ep
        for ep in entry_points(group=PROVIDER_ENTRY_POINT_GROUP)
        if ep.value.startswith("joseph_dal_ifind.")
    }
    retired = {"ifind_contract_day", "ifind_contract_catalog", "ifind_contract_observation"}
    assert "ifind_contract_observation" not in eps
    assert not retired & set(providers.DAL_PROVIDERS)
    tick_path, pin = _pinned_tick(tmp_path)
    for name, settings in (
        ("ifind_contract_day", {}),
        ("ifind_contract_catalog", {"tick_path": tick_path, "tick_sha256": pin}),
    ):
        ep = eps[name]
        assert ep.module == "joseph_dal_ifind.futures_v2"
        assert ep.load() is futures_v2.DAL_PROVIDERS[name]
        registration = ingest_discover(name, provider_settings={name: settings})
        capability = registration.capabilities[futures_v2.DAL_PROVIDERS[name].capability_id]
        assert capability.schema_version == "2"


def test_commodity_cells_are_rejected_with_lock_guidance(vendor, tmp_path):
    day = discover(BAR)
    for symbol in ("SHFE.rb2503", "DCE.pp2503", "SHFE.rb", "INE.sc2503"):
        with (
            pytest.raises(ValueError, match="originally locked plugin version"),
            contract_binding_scope(BIND),
        ):
            list(day.provider.row_spec.fetch({CoverageCell("future-bar", DAY, symbol)}).rows)
    tick_path, pin = _pinned_tick(tmp_path)
    cat = discover(CAT, tick_path=tick_path, tick_sha256=pin)
    with pytest.raises(ValueError, match="originally locked plugin version"):
        cat.provider.row_spec.fetch({CoverageCell("future-contract-catalog", DAY, "SHFE.rb")})
    assert not vendor.calls


def test_bare_catalog_cell_is_rejected_before_vendor_calls(vendor, tmp_path):
    tick_path, pin = _pinned_tick(tmp_path)
    cat = discover(CAT, tick_path=tick_path, tick_sha256=pin)
    with pytest.raises(ValueError, match="retired") as exc:
        cat.provider.row_spec.fetch({CoverageCell("future-contract-catalog", DAY, "IF")})
    assert "CFFEX.IF" in str(exc.value)
    assert not vendor.calls
