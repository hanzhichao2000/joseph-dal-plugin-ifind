import hashlib
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from joseph_dal import (
    CoverageCell,
    MemoryPreflight,
    discover_batch_providers,
    schemas,
    select_preflight,
)
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from joseph_dal.row_provider import RowFetchResult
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

from joseph_dal_ifind import futures_v2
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
        "multiplier" not in row and "margin_rate_long" not in row and row["amount"] == 1234 * 10000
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


def _terms_rows(monkeypatch, vendor, *, fee, rate, close_today_fee, close_today_rate):
    def query(self, endpoint, payload):
        data = vendor.query(endpoint, payload)
        for item in data["tables"]:
            item["table"].update(
                {field: [0.12 * scale] for field, scale in MARGIN_RATE_FIELDS.values()}
            )
            item["table"].update(
                {
                    "ths_transaction_procedure_fee_future": [fee],
                    "ths_transaction_procedure_rate_future": [rate],
                    "ths_to_transaction_procedure_fee_future": [close_today_fee],
                    "ths_to_transaction_procedure_rate_future": [close_today_rate],
                }
            )
        return data

    monkeypatch.setattr(IfindClient, "_query", query)
    reg = discover(TERMS)
    with contract_binding_scope(BIND):
        rows = list(reg.provider.row_spec.fetch({CoverageCell("execution-terms", DAY, None)}).rows)
    return reg, rows


FIXED_FEE_FIELDS = ("fixed_per_lot", "close_fixed_per_lot", "close_today_fixed_per_lot")


def test_terms_null_fixed_fee_normalizes_to_zero_with_rate(tmp_path, monkeypatch, vendor):
    reg, rows = _terms_rows(
        monkeypatch,
        vendor,
        fee=None,
        rate=0.023,
        close_today_fee=None,
        close_today_rate=0.23,
    )
    assert len(vendor.calls) == 1 and vendor.calls[0][0] == "basic_data_service"
    assert all(
        row["rate"] == pytest.approx(0.000023)
        and row["close_today_rate"] == pytest.approx(0.00023)
        and row["margin_rate_long"] == row["hedge_margin_rate_short"] == 0.12
        and "multiplier" not in row
        for row in rows
    )
    for row in rows:
        for name in FIXED_FEE_FIELDS:
            assert row[name] == 0 and name not in row["missing"]
            assert row["field_known_at"][name]
            assert row["provenance"][name]["raw"] is None
            assert row["provenance"][name]["fixed_fee_mapping"] == "null-to-zero"
    result = select_preflight(
        {CoverageCell("execution-terms", DAY, None)},
        [TERMS],
        {TERMS: reg},
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
        contract_binding=BIND,
    )[1]
    assert result.manifest["status"] == "success"


def test_terms_explicit_zero_fixed_fee_stays_native(monkeypatch, vendor):
    _, rows = _terms_rows(
        monkeypatch,
        vendor,
        fee=0.0,
        rate=0.023,
        close_today_fee=0.0,
        close_today_rate=0.23,
    )
    for row in rows:
        for name in FIXED_FEE_FIELDS:
            assert row[name] == 0 and name not in row["missing"]
            assert row["provenance"][name]["raw"] == 0.0
            assert row["provenance"][name]["fixed_fee_mapping"] == "native"


def test_terms_per_lot_only_fee_infers_zero_rate(monkeypatch, vendor):
    _, rows = _terms_rows(
        monkeypatch,
        vendor,
        fee=3.0,
        rate=None,
        close_today_fee=3.0,
        close_today_rate=None,
    )
    for row in rows:
        for name in FIXED_FEE_FIELDS:
            assert row[name] == 3.0
            assert row["provenance"][name]["fixed_fee_mapping"] == "native"
        for name in ("rate", "close_rate", "close_today_rate"):
            assert row[name] == 0.0 and name not in row["missing"]
            assert row["provenance"][name]["raw"] is None
            assert row["provenance"][name]["rate_mapping"] == "null-to-zero"
            assert row["field_known_at"][name]


@pytest.mark.parametrize(
    ("fee", "rate"),
    [(None, None), (0.0, 0.0), (0.0, None), (None, 0.0)],
)
def test_terms_rejects_invalid_open_fee_pair(monkeypatch, vendor, fee, rate):
    with pytest.raises(ValueError, match="fixed_per_lot"):
        _terms_rows(
            monkeypatch,
            vendor,
            fee=fee,
            rate=rate,
            close_today_fee=None,
            close_today_rate=0.23,
        )


def test_terms_close_today_fee_pair_is_guarded_independently(monkeypatch, vendor):
    with pytest.raises(ValueError, match="close_today_fixed_per_lot"):
        _terms_rows(
            monkeypatch,
            vendor,
            fee=None,
            rate=0.023,
            close_today_fee=None,
            close_today_rate=None,
        )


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
    # The scoped producer must not reinterpret a legacy file-pinned revision.
    from joseph_dal.row_registration import register_row_provider

    scope = {
        "day": DAY.isoformat(),
        "product": cell.symbol,
        "contracts": [A, B],
        "tick_path": str(path),
        "tick_sha256": pin,
    }
    scoped = futures_v2.prepare_catalog_scopes(scopes=[scope])
    monkeypatch.setattr(futures_v2, "_lazy_credentials", lambda _: (lambda: "test", dict))
    spec = scoped.create_provider(credentials=None)
    assert spec.source != reg.provider.row_spec.source
    assert spec.cache_default is False
    fresh = register_row_provider(spec, registry=default_registry())
    vendor.calls.clear()
    memory = select_preflight(
        {cell}, [CAT], {CAT: fresh}, work_dir=tmp_path / "memory", persist_manifest=False
    )[1]
    assert vendor.calls and isinstance(memory, MemoryPreflight)
    vendor.calls.clear()
    path.write_text("[]")
    replay = select_preflight(
        {cell},
        [CAT],
        {CAT: reg},
        work_dir=tmp_path / "replay",
        read_policy="strict_local",
        manifest=prepared.manifest,
    )[1]
    assert replay.manifest["status"] == "success"
    assert [r.revision.record for r in replay.revisions] == [
        r.revision.record for r in prepared.revisions
    ]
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


@pytest.mark.parametrize("research", [False, True])
def test_daily_missing_basic_values_keep_response_clock(monkeypatch, research):
    from joseph_dal_ifind import futures_v2

    vendor = RecordingVendor()
    quote = datetime.combine(DAY, datetime.min.time(), UTC) + timedelta(hours=10)
    basic = quote + timedelta(minutes=5)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return basic if len(vendor.calls) == 2 else quote

    def query(self, endpoint, payload):
        response = vendor.query(endpoint, payload)
        if endpoint == "basic_data_service":
            response["tables"][0]["table"] = {
                "ths_open_interest_future": [None],
                "ths_settle_adj_future": [None],
            }
        return response

    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr(futures_v2, "datetime", Clock)
    spec = discover(BAR, historical_database=research).provider.row_spec
    (row,) = spec.fetch({CoverageCell("future-bar", DAY, A)}).rows
    assert len(vendor.calls) == 2
    assert row["observed_at"] == basic.isoformat()
    assert row["known_at"] == (futures_v2.post_eod_clock(DAY) if research else quote)
    assert row["field_known_at"]["close"] == row["known_at"]
    if research:
        assert row["source_field_known_at"]["close"] == quote.isoformat()
    for key in ("open_interest", "settle"):
        assert key in row["missing"] and key not in row["field_known_at"]


def test_research_daily_rejects_early_field_despite_late_row_observation():
    from joseph_dal_ifind import futures_v2 as mod

    day = date(2026, 12, 10)
    cutoff = mod.post_eod_clock(day)
    row = {
        "day": day,
        "observed_at": (cutoff + timedelta(hours=1)).isoformat(),
        "field_known_at": {
            "close": cutoff - timedelta(minutes=1),
            "settle": cutoff + timedelta(hours=1),
        },
    }
    with pytest.raises(ValueError, match="field observation precedes"):
        mod._research_row(row, "future-bar")
    row["field_known_at"]["close"] = cutoff + timedelta(minutes=1)
    projected = mod._research_row(row, "future-bar")
    assert projected["known_at"] == cutoff
    assert projected["observed_at"] == row["observed_at"]
    assert (
        projected["source_field_known_at"]["close"] == (cutoff + timedelta(minutes=1)).isoformat()
    )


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

    import joseph_dal_ifind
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
        ("ifind_execution_terms", {}),
        ("ifind_contract_day", {}),
        ("ifind_contract_catalog", {"tick_path": tick_path, "tick_sha256": pin}),
    ):
        ep = eps[name]
        assert ep.module == "joseph_dal_ifind.futures_v2"
        assert ep.load() is futures_v2.DAL_PROVIDERS[name]
        assert joseph_dal_ifind.DAL_PROVIDERS[name] is ep.load()
        registration = ingest_discover(name, provider_settings={name: settings})
        capability = registration.capabilities[futures_v2.DAL_PROVIDERS[name].capability_id]
        assert capability.schema_version == ("1" if name == "ifind_execution_terms" else "2")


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


IC_DAY = date(2023, 11, 27)
IC_SYMBOL = "CFFEX.IC2312"
IC_CELL = CoverageCell("future-bar", IC_DAY, IC_SYMBOL)
V012_BAR_SOURCE = (
    "ifind_contract_day:ba090f939bcc9f788f24047a4f3f18a25e58c750dc31622ede69e35e869bef9f"
)
V012_BAR_RESEARCH_SOURCE = (
    "ifind_contract_day:116a6e91629bd3f1e57139120ed20ea038f8750288ebb019ead2192a423bb120"
)
V012_CAT_SOURCE = (
    "ifind_contract_catalog:4ff1ea8b284b3e1a67bfdbf268d4e809a670313eb760d1df29bc00b3c6d338cd"
)
V012_TERMS_SOURCE = (
    "ifind_execution_terms:ba090f939bcc9f788f24047a4f3f18a25e58c750dc31622ede69e35e869bef9f"
)
_AMOUNT_FIELDS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "settle",
    "open_interest",
    "amount",
    "amount_basis",
)


def _ic_vendor(monkeypatch, amount):
    vendor = RecordingVendor()

    def query(self, endpoint, payload):
        data = vendor.query(endpoint, payload)
        if "amount" in payload.get("indicators", "").split(","):
            for item in data["tables"]:
                item["table"]["amount"] = [amount]
        return data

    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr(
        "joseph_dal_ifind.client._post", lambda *a, **kw: pytest.fail("live transport")
    )
    return vendor


def _check_row_missing(reg, row, expected):
    from joseph_dal.row_provider import check_missing

    schema = default_registry().for_capability("future-bar")
    assert (
        check_missing(
            reg.provider.row_spec, IC_CELL, row, conditional_fields=schema.conditional_fields
        )
        == expected
    )


def test_cffex_amount_normalized_to_cny(monkeypatch):
    from decimal import Decimal

    vendor = _ic_vendor(monkeypatch, 4832940.564)
    reg = discover(BAR)
    result = reg.provider.row_spec.fetch({IC_CELL})
    assert len(result.rows) == 1 and result.covered_empty == frozenset()
    row = result.rows[0]
    assert Decimal(str(row["amount"])) == Decimal("48329405640.000")
    assert row["amount"] == 48329405640.0
    assert {k: row[k] for k in ("open", "high", "low", "close", "volume")} == {
        "open": 200,
        "high": 203,
        "low": 199,
        "close": 201,
        "volume": 100,
    }
    assert row["settle"] == 202 and row["open_interest"] == 10
    assert row["symbol"] == IC_SYMBOL and row["product"] == "CFFEX.IC"
    assert row["amount_basis"] == "vendor_reported" and row["amount_exact"] is None
    prov = row["provenance"]["amount"]
    assert prov["unit"] == "CNY" and prov["units"] == "CNY"
    assert prov["source_units"] == "万元"
    assert prov["transform"] == "amount * 10000"
    assert prov["conversion_version"] == "cffex-amount-cny-v1"
    assert prov["source_field"] == "amount"
    assert row["provenance"]["close"]["unit"] == "ifind-native"
    assert "amount" not in row["missing"]
    _check_row_missing(reg, row, ())
    assert len(vendor.calls) == 2


def test_cffex_amount_null_remains_missing(monkeypatch):
    _ic_vendor(monkeypatch, None)
    reg = discover(BAR)
    result = reg.provider.row_spec.fetch({IC_CELL})
    assert len(result.rows) == 1
    row = result.rows[0]
    assert row["amount"] is None
    assert row["amount_basis"] is None
    assert "amount" in row["missing"]
    assert "amount" not in row["provenance"]
    _check_row_missing(reg, row, ("amount",))


def test_cffex_amount_warm_read_and_identity(monkeypatch, tmp_path):
    vendor = _ic_vendor(monkeypatch, 4832940.564)
    spec = discover(BAR).provider.row_spec
    assert spec.source_identity != V012_BAR_SOURCE
    research_spec = discover(BAR, historical_database=True).provider.row_spec
    assert research_spec.source_identity != V012_BAR_RESEARCH_SOURCE
    assert research_spec.source_identity != spec.source_identity
    assert (
        discover(CAT, tick_path="unused", tick_sha256="0" * 64).provider.row_spec.source_identity
        == V012_CAT_SOURCE
    )
    assert discover(TERMS).provider.row_spec.source_identity != V012_TERMS_SOURCE

    first = spec.fetch({IC_CELL}).rows[0]
    second = spec.fetch({IC_CELL}).rows[0]
    assert {k: first[k] for k in _AMOUNT_FIELDS} == {k: second[k] for k in _AMOUNT_FIELDS}
    assert first["provenance"]["amount"] == second["provenance"]["amount"]

    reg = discover(BAR)
    cold = select_preflight(
        {IC_CELL},
        [BAR],
        {BAR: reg},
        work_dir=tmp_path / "cold-work",
        cache_dir=tmp_path / "cache",
    )[1]
    assert cold.manifest["status"] == "success"
    cold_rows = [
        r
        for rev in cold.revisions
        for _, _, r in reg.provider.iter_events(rev.revision, "future-bar")
    ]
    assert len(cold_rows) == 1 and cold_rows[0]["amount"] == 48329405640.0
    vendor.calls.clear()
    warm = select_preflight(
        {IC_CELL},
        [BAR],
        {BAR: reg},
        work_dir=tmp_path / "warm-work",
        cache_dir=tmp_path / "cache",
    )[1]
    assert warm.manifest["status"] == "success" and not vendor.calls
    warm_rows = [
        r
        for rev in warm.revisions
        for _, _, r in reg.provider.iter_events(rev.revision, "future-bar")
    ]
    assert warm_rows == cold_rows

    vendor.calls.clear()
    pinned = select_preflight(
        {IC_CELL},
        [BAR],
        {BAR: reg},
        work_dir=tmp_path / "pin-work",
        manifest=cold.manifest,
        read_policy="strict_local",
    )[1]
    assert pinned.manifest["status"] == "success" and not vendor.calls


def test_cffex_amount_legacy_pin_not_merged_or_rewritten(monkeypatch, tmp_path):
    from dataclasses import replace

    from joseph_dal.row_registration import register_row_provider
    from test_legacy_cache_not_merged import tree_digests

    _ic_vendor(monkeypatch, 4832940.564)
    new_reg = discover(BAR)
    new_spec = new_reg.provider.row_spec

    def legacy_fetch(cells):
        rows = list(new_spec.fetch(cells).rows)
        for row in rows:
            row["amount"] = 4832940.564
            row["provenance"] = {k: v for k, v in row["provenance"].items() if k != "amount"} | {
                "amount": {
                    "endpoint": "cmd_history_quotation",
                    "source_field": "amount",
                    "unit": "ifind-native",
                }
            }
        return rows

    legacy_spec = replace(
        new_spec,
        source_identity=V012_BAR_SOURCE,
        fetch=legacy_fetch,
    )
    legacy_reg = register_row_provider(legacy_spec, registry=default_registry())
    cache_dir = tmp_path / "cache"
    legacy = select_preflight(
        {IC_CELL},
        [BAR],
        {BAR: legacy_reg},
        work_dir=tmp_path / "legacy-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    legacy_root = legacy.revisions[0].revision._root
    before = tree_digests(legacy_root)

    current = select_preflight(
        {IC_CELL},
        [BAR],
        {BAR: new_reg},
        work_dir=tmp_path / "new-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert current.manifest["status"] == "success"
    assert legacy_root not in {r.revision._root for r in current.revisions}
    rows = [
        r
        for rev in current.revisions
        for _, _, r in new_reg.provider.iter_events(rev.revision, "future-bar")
    ]
    assert len(rows) == 1 and rows[0]["amount"] == 48329405640.0
    assert tree_digests(legacy_root) == before

    old_pin_rows = [
        r
        for rev in legacy.revisions
        for _, _, r in legacy_reg.provider.iter_events(rev.revision, "future-bar")
    ]
    assert len(old_pin_rows) == 1 and old_pin_rows[0]["amount"] == 4832940.564


def test_cffex_amount_expansion_and_cache_false(monkeypatch, tmp_path):
    vendor = _ic_vendor(monkeypatch, 4832940.564)
    day2 = IC_DAY + timedelta(days=1)
    cell1, cell2 = IC_CELL, CoverageCell("future-bar", day2, IC_SYMBOL)
    cache_dir = tmp_path / "cache"

    cold = select_preflight(
        {cell1},
        [BAR],
        {BAR: discover(BAR)},
        work_dir=tmp_path / "w1",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert cold.manifest["status"] == "success" and len(vendor.calls) == 2

    vendor.calls.clear()
    expanded = select_preflight(
        {cell1, cell2},
        [BAR],
        {BAR: discover(BAR)},
        work_dir=tmp_path / "w2",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert expanded.manifest["status"] == "success"
    assert len(vendor.calls) == 2
    quote_calls = [p for _, p in vendor.calls if "startdate" in p]
    assert len(quote_calls) == 1 and quote_calls[0]["startdate"] == day2.isoformat()
    basic_dates = {item["indiparams"][0] for _, p in vendor.calls for item in p.get("indipara", [])}
    assert basic_dates == {day2.isoformat()}

    vendor.calls.clear()
    no_cache_dir = tmp_path / "cache-false"
    memory = select_preflight(
        {cell1},
        [BAR],
        {BAR: discover(BAR)},
        work_dir=tmp_path / "w3",
        cache_dir=no_cache_dir,
        provider_settings={BAR: {"cache": False}},
        persist_manifest=False,
    )[1]
    assert memory.manifest["status"] == "success"
    assert memory.manifest["cache"]["effective"] is False
    assert len(vendor.calls) == 2
    assert not list(no_cache_dir.glob("provider-*"))
    rows = [row for _, row in memory.events()]
    assert len(rows) == 1 and rows[0]["amount"] == 48329405640.0
    assert rows[0]["provenance"]["amount"]["units"] == "CNY"

    vendor.calls.clear()
    still_warm = select_preflight(
        {cell1},
        [BAR],
        {BAR: discover(BAR)},
        work_dir=tmp_path / "w4",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert still_warm.manifest["status"] == "success" and not vendor.calls


def _fee_table(fixed, rate, today_fixed, today_rate):
    return {
        "ths_transaction_procedure_fee_future": [fixed],
        "ths_transaction_procedure_rate_future": [rate],
        "ths_to_transaction_procedure_fee_future": [today_fixed],
        "ths_to_transaction_procedure_rate_future": [today_rate],
        **{field: [0.12 * divisor] for field, divisor in MARGIN_RATE_FIELDS.values()},
    }


def test_bound_terms_one_batch_and_warm_replay(tmp_path, monkeypatch, vendor):
    from joseph_dal_ifind.contract_day import vendor_contract_from_canonical
    from joseph_dal_ifind.model import SECTOR_BLOCKS

    symbols = tuple(product + "2612" for product in SECTOR_BLOCKS)
    assert {"CFFEX.IH2612", "CFFEX.IC2612", "CFFEX.IM2612", "CFFEX.T2612", "SHFE.rb2612"} <= set(
        symbols
    )
    contracts = {vendor_contract_from_canonical(s): s for s in symbols}
    # Physical bindings outside the sector catalog must not require block IDs.
    extra = {
        "XY2612.CFE": "CFFEX.XY2612",
        "NI2612.SHF": "SHFE.ni2612",
        "PP2612.DCE": "DCE.pp2612",
        "SR612.CZC": "CZCE.SR2612",
        "SC2612.INE": "INE.sc2612",
    }
    assert all(s[:-4] not in SECTOR_BLOCKS for s in extra.values())
    contracts.update(extra)
    symbols += tuple(extra.values())
    binding = ContractBinding(by_day={DAY: symbols})
    calls = []

    def query(self, endpoint, payload):
        codes = payload["codes"].split(",")
        assert endpoint == "basic_data_service"
        assert codes == sorted(contracts)
        calls.append(codes)
        return {
            "tables": [
                {
                    "thscode": code,
                    "table": _fee_table(None, 0.023, None, 0.23)
                    if code.startswith("I") and code.endswith(".CFE")
                    else _fee_table(3, None, 1, None),
                }
                for code in codes
            ]
        }

    monkeypatch.setattr(IfindClient, "_query", query)
    reg = discover(TERMS)
    demand = {CoverageCell("execution-terms", DAY, None)}
    with contract_binding_scope(binding):
        rows = list(reg.provider.row_spec.fetch(demand).rows)
    assert len(calls) == 1
    assert {r["symbol"] for r in rows} == set(symbols)
    for row in rows:
        by_rate = row["symbol"].startswith("CFFEX.I")
        for fixed, rate in zip(
            FIXED_FEE_FIELDS, ("rate", "close_rate", "close_today_rate"), strict=True
        ):
            name, other, label = (
                (fixed, rate, "fixed_fee_mapping") if by_rate else (rate, fixed, "rate_mapping")
            )
            assert row[name] == 0 and row[other] > 0
            assert row["field_known_at"][name] == row["field_known_at"][other]
            prov = row["provenance"][name]
            assert prov["raw"] is None and prov[label] == "null-to-zero"
            assert prov["paired_field"] == other and prov["mapping_version"] == "paired-fees-v2"
    calls.clear()
    for step in ("cold", "warm"):
        result = select_preflight(
            demand,
            [TERMS],
            {TERMS: reg},
            work_dir=tmp_path / step,
            cache_dir=tmp_path / "cache",
            contract_binding=binding,
        )[1]
        assert result.manifest["status"] == "success"
        assert len(calls) == 1


@pytest.mark.parametrize(
    "code", ["IH2612.CFE", "IC2612.CFE", "IM2612.CFE", "T2612.CFE", "RB2612.SHF"]
)
@pytest.mark.parametrize("pair", [(None, None), (0, 0), (0, None), (None, 0)])
@pytest.mark.parametrize("today", [False, True])
def test_each_fee_pair_requires_positive_evidence(monkeypatch, code, pair, today):
    from joseph_dal_ifind import futures_v2

    table = _fee_table(1, 0.023, *pair) if today else _fee_table(*pair, 1, 0.023)
    monkeypatch.setattr(futures_v2, "_basic", lambda *_: ({code: table}, datetime.now(UTC)))
    with pytest.raises(
        ValueError, match="close_today_fixed_per_lot" if today else "for fixed_per_lot"
    ):
        list(futures_v2._terms(None, DAY, [code]))


@pytest.mark.parametrize("code", ["IH2612.CFE", "IC2612.CFE", "IM2612.CFE"])
def test_terms_native_and_missing_indicator(monkeypatch, code):
    from joseph_dal_ifind import futures_v2

    table = _fee_table(2, 0.023, 0, 0.23)
    monkeypatch.setattr(futures_v2, "_basic", lambda *_: ({code: table}, datetime.now(UTC)))
    _, row = next(futures_v2._terms(None, DAY, [code]))
    assert row["fixed_per_lot"] == row["close_fixed_per_lot"] == 2
    assert row["close_today_fixed_per_lot"] == 0
    assert all(row["provenance"][f]["fixed_fee_mapping"] == "native" for f in FIXED_FEE_FIELDS)
    del table["ths_transaction_procedure_fee_future"]
    with pytest.raises(ValueError, match="missing fixed_per_lot indicator"):
        list(futures_v2._terms(None, DAY, [code]))


@pytest.mark.parametrize(
    "symbol", ["GFEX.si2612", "DCE.pp2613", "INE.sc", "SC2612.INE", "SHFE.NI2612"]
)
def test_unmappable_terms_contract_rejected_before_transport(vendor, symbol):
    with (
        contract_binding_scope(ContractBinding(by_day={DAY: (symbol,)})),
        pytest.raises(ValueError),
    ):
        discover(TERMS).provider.row_spec.fetch({CoverageCell("execution-terms", DAY, None)})
    assert not vendor.calls


@pytest.mark.parametrize("contracts", [("CZCE.MA3612",), ("CZCE.MA2612", "CZCE.MA3612")])
def test_terms_rejects_wrong_decade_before_transport(vendor, contracts):
    with (
        contract_binding_scope(ContractBinding(by_day={DAY: contracts})),
        pytest.raises(ValueError, match="ambiguous"),
    ):
        discover(TERMS).provider.row_spec.fetch({CoverageCell("execution-terms", DAY, None)})
    assert not vendor.calls


def test_terms_mapping_versions_both_clock_modes():
    from joseph_dal_ifind.providers import _digest_identity

    for research in (False, True):
        identity = {"futures_v2": 1, "tick_sha256": None}
        if research:
            identity["availability_convention"] = "assumed-preopen-0900-shanghai-v1"
        actual = discover(TERMS, historical_database=research).provider.row_spec.source_identity
        assert actual != _digest_identity(TERMS, identity)
        assert actual == _digest_identity(TERMS, {**identity, "mapping_version": "paired-fees-v2"})


SCOPE_DAY = "2024-05-20"
SCOPE_PRODUCT = "CFFEX.IF"
SCOPE_SYMBOL = "CFFEX.IF2406"


def _scope_ticks(tmp_path, *, value=0.2, name="ticks.json", pretty=False):
    path = tmp_path / name
    path.write_text(
        json.dumps(
            [
                {
                    "day": SCOPE_DAY,
                    "symbol": SCOPE_SYMBOL,
                    "tick_size": value,
                    "known_at": "2024-05-01T00:00:00+00:00",
                }
            ],
            indent=2 if pretty else None,
        )
    )
    return {
        "day": SCOPE_DAY,
        "product": SCOPE_PRODUCT,
        "contracts": [SCOPE_SYMBOL],
        "tick_path": str(path),
        "tick_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _scope_parent(tmp_path, prepared):
    path = tmp_path / "manifest.json"
    path.write_bytes(prepared.manifest_bytes)
    return {
        "frozen_manifest": path,
        "frozen_manifest_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def test_append_preserves_old_pin_and_rejects_change(tmp_path):
    first = _scope_ticks(tmp_path)
    original = futures_v2.prepare_catalog_scopes(scopes=[first])
    previous = _scope_parent(tmp_path, original)
    reformatted = _scope_ticks(tmp_path, name="other.json", pretty=True)
    result = futures_v2.prepare_catalog_scopes(scopes=[reformatted], **previous)
    assert result.manifest_bytes == original.manifest_bytes
    provider = result.create_provider(credentials=None)
    assert provider.cache_default is False
    with pytest.raises(ValueError, match="authorized"):
        provider.fetch(
            {CoverageCell("future-contract-catalog", date.fromisoformat(SCOPE_DAY), SCOPE_PRODUCT)}
        )
    with pytest.raises(ValueError, match="changed"):
        futures_v2.prepare_catalog_scopes(scopes=[_scope_ticks(tmp_path, value=0.3)], **previous)
    with pytest.raises(ValueError, match="digest"):
        futures_v2.prepare_catalog_scopes(
            scopes=[], frozen_manifest=previous["frozen_manifest"], frozen_manifest_sha256="0" * 64
        )
    with pytest.raises(ValueError, match="rule"):
        futures_v2.prepare_catalog_scopes(scopes=[], trusted_cffex_http=True, **previous)


def test_rebuild_requires_parent_and_existing_scope(tmp_path):
    first = _scope_ticks(tmp_path)
    with pytest.raises(ValueError, match="parent"):
        futures_v2.prepare_catalog_scopes(scopes=[first], mode="rebuild")
    previous = _scope_parent(tmp_path, futures_v2.prepare_catalog_scopes(scopes=[first]))
    revised = _scope_ticks(tmp_path, value=0.3)
    rebuilt = futures_v2.prepare_catalog_scopes(scopes=[revised], mode="rebuild", **previous)
    assert json.loads(rebuilt.manifest_bytes)["scopes"][0]["members"][0]["tick_size"] == 0.3
    new = dict(revised, day="2024-05-21", contracts=[])
    with pytest.raises(ValueError, match="cannot add"):
        futures_v2.prepare_catalog_scopes(scopes=[new], mode="rebuild", **previous)


def test_fetch_checks_members_and_revalidates_file(tmp_path, monkeypatch):
    source = _scope_ticks(tmp_path)
    prepared = futures_v2.prepare_catalog_scopes(scopes=[source])
    monkeypatch.setattr(futures_v2, "_lazy_credentials", lambda _: (lambda: "test", dict))
    provider = prepared.create_provider(credentials=None)
    cell = CoverageCell("future-contract-catalog", date.fromisoformat(SCOPE_DAY), SCOPE_PRODUCT)
    monkeypatch.setattr(futures_v2, "IfindClient", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        futures_v2,
        "_catalog",
        lambda *args: RowFetchResult(
            [{"day": cell.day, "product": SCOPE_PRODUCT, "symbol": SCOPE_SYMBOL}],
            completeness={cell: datetime.now(UTC)},
        ),
    )
    assert next(iter(provider.fetch({cell}).rows))["symbol"] == SCOPE_SYMBOL
    monkeypatch.setattr(
        futures_v2,
        "_catalog",
        lambda *args: RowFetchResult(
            [], covered_empty=frozenset({cell}), completeness={cell: datetime.now(UTC)}
        ),
    )
    with pytest.raises(ValueError, match="members"):
        provider.fetch({cell})
    (tmp_path / "ticks.json").write_text("[]")
    with pytest.raises(ValueError, match="digest"):
        provider.fetch({cell})


def test_multiple_files_cannot_override_other_scope(tmp_path, monkeypatch):
    first = _scope_ticks(tmp_path)
    other_day = "2024-05-21"
    path = tmp_path / "overlap.json"
    path.write_text(
        json.dumps(
            [
                {
                    "day": SCOPE_DAY,
                    "symbol": SCOPE_SYMBOL,
                    "tick_size": 99,
                    "known_at": "2024-05-01T00:00:00+00:00",
                },
                {
                    "day": other_day,
                    "symbol": SCOPE_SYMBOL,
                    "tick_size": 0.4,
                    "known_at": "2024-05-01T00:00:00+00:00",
                },
            ]
        )
    )
    second = {
        "day": other_day,
        "product": SCOPE_PRODUCT,
        "contracts": [SCOPE_SYMBOL],
        "tick_path": str(path),
        "tick_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    prepared = futures_v2.prepare_catalog_scopes(scopes=[first, second])
    monkeypatch.setattr(futures_v2, "_lazy_credentials", lambda _: (lambda: "test", dict))
    monkeypatch.setattr(futures_v2, "IfindClient", lambda *args, **kwargs: None)
    cells = {
        CoverageCell("future-contract-catalog", date.fromisoformat(day), SCOPE_PRODUCT)
        for day in (SCOPE_DAY, other_day)
    }

    def catalog(client, cells, ticks, pins, historical):
        assert ticks[date.fromisoformat(SCOPE_DAY), "IF2406.CFE"][0] == 0.2
        assert ticks[date.fromisoformat(other_day), "IF2406.CFE"][0] == 0.4
        assert (
            pins[date.fromisoformat(SCOPE_DAY), SCOPE_PRODUCT]["tick_sha256"]
            == first["tick_sha256"]
        )
        assert (
            pins[date.fromisoformat(other_day), SCOPE_PRODUCT]["tick_sha256"]
            == second["tick_sha256"]
        )
        now = datetime.now(UTC)
        return RowFetchResult(
            [
                {
                    "day": c.day,
                    "product": c.symbol,
                    "symbol": SCOPE_SYMBOL,
                }
                for c in cells
            ],
            completeness={c: now for c in cells},
        )

    monkeypatch.setattr(futures_v2, "_catalog", catalog)
    assert len(prepared.create_provider(credentials=None).fetch(cells).rows) == 2


def test_scope_clock_and_members_cannot_change_during_append(tmp_path):
    first = _scope_ticks(tmp_path)
    original = futures_v2.prepare_catalog_scopes(scopes=[first])
    previous = _scope_parent(tmp_path, original)
    path = tmp_path / "ticks.json"
    path.write_text(path.read_text().replace("00:00:00", "01:00:00"))
    updated = dict(first, tick_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    for changed in (updated, dict(updated, contracts=[])):
        with pytest.raises(ValueError, match="changed"):
            futures_v2.prepare_catalog_scopes(scopes=[changed], **previous)
    rebuilt = futures_v2.prepare_catalog_scopes(scopes=[updated], mode="rebuild", **previous)
    assert rebuilt.manifest_bytes != original.manifest_bytes
    assert (
        rebuilt.create_provider(credentials=None).source
        == original.create_provider(credentials=None).source
    )
    with pytest.raises(ValueError, match="canonical"):
        futures_v2.prepare_catalog_scopes(scopes=[dict(updated, day="20240520")], **previous)


def test_catalog_scope_identity_binds_production_layout(tmp_path):
    prepared = futures_v2.prepare_catalog_scopes(scopes=[_scope_ticks(tmp_path)])
    assert json.loads(prepared.manifest_bytes)["rules"]["layout"] == {
        "timezone": "Asia/Shanghai",
        "units": "index-points/CNY-per-point",
        "transform": "identity",
        "symbol_mapping": "canonical-cffex-v1",
    }
    from joseph_dal_ifind.providers import _digest_identity

    rules = json.loads(prepared.manifest_bytes)["rules"]
    spec = prepared.create_provider(credentials={})
    assert spec.source_identity == _digest_identity(
        "ifind_contract_catalog", {"catalog_scopes": 1, **rules}
    )


def test_catalog_parent_rejects_changed_production_layout(tmp_path):
    prepared = futures_v2.prepare_catalog_scopes(scopes=[_scope_ticks(tmp_path)])
    parent = json.loads(prepared.manifest_bytes)
    parent["rules"]["layout"]["units"] = "other-units"
    raw = futures_v2._encode(parent)
    path = tmp_path / "changed-parent.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="parent manifest rule mismatch"):
        futures_v2.prepare_catalog_scopes(
            scopes=[], frozen_manifest=path, frozen_manifest_sha256=hashlib.sha256(raw).hexdigest()
        )


def test_catalog_rejects_contract_from_another_product(tmp_path):
    scope = _scope_ticks(tmp_path)
    scope["product"] = "CFFEX.IH"
    with pytest.raises(ValueError, match="contract does not belong to scope"):
        futures_v2.prepare_catalog_scopes(scopes=[scope])


@pytest.mark.parametrize("field", ["units", "symbol_mapping"])
def test_scoped_ticks_reject_undeclared_semantics(tmp_path, field):
    source = _scope_ticks(tmp_path)
    path = tmp_path / "ticks.json"
    tick = json.loads(path.read_bytes())[0]
    tick[field] = "conflict"
    path.write_text(json.dumps([tick]))
    source["tick_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="tick fields"):
        futures_v2.prepare_catalog_scopes(scopes=[source])


def test_controlled_ordinary_catalog_binds_enumeration_and_latest_clock(tmp_path, monkeypatch):
    from types import SimpleNamespace

    cell = CoverageCell("future-contract-catalog", DAY, "CFFEX.IF")
    listing = datetime(2026, 12, 14, tzinfo=UTC)
    multiplier = listing + timedelta(days=1)
    source = enumeration()
    raw = futures_v2._encode(
        [
            {
                "day": DAY.isoformat(),
                "symbol": symbol,
                "tick_size": 0.2,
                "known_at": listing.isoformat(),
            }
            for symbol in (A, B)
        ]
    )
    path = tmp_path / "tick.json"
    path.write_bytes(raw)
    entry = {
        "day": DAY.isoformat(),
        "product": cell.symbol,
        "contracts": [A, B],
        "tick_path": str(path),
        "tick_sha256": hashlib.sha256(raw).hexdigest(),
    }
    monkeypatch.setattr(futures_v2, "_lazy_credentials", lambda _: (lambda: "test", dict))
    monkeypatch.setattr(IfindClient, "_fetch_exchange_enumeration", lambda *a: source)
    monkeypatch.setattr(IfindClient, "_query_catalog_lifecycle", lambda *a: catalog_response())

    def basic(client, day, codes, fields):
        return {code: {"ths_contract_multiplier": [300]} for code in codes}, multiplier

    monkeypatch.setattr(futures_v2, "_basic", basic)
    original = IfindClient.fetch_catalog

    def fetch(client, day, product, **kwargs):
        sample = original(client, day, product, **kwargs)
        return SimpleNamespace(
            rows=tuple(
                row.model_copy(
                    update={
                        "known_at": listing,
                        "field_known_at": dict.fromkeys(row.field_known_at, listing),
                    }
                )
                for row in sample.rows
            ),
            completeness=(SimpleNamespace(day=day, product=product, known_at=listing),),
            enumerations=sample.enumerations,
        )

    monkeypatch.setattr(IfindClient, "fetch_catalog", fetch)
    prepared = futures_v2.prepare_catalog_scopes(scopes=[entry], trusted_cffex_http=True)
    result = prepared.create_provider(credentials=None).fetch({cell})
    assert result.completeness[cell] == multiplier
    for row in result.rows:
        assert row["source_completeness_at"] == listing.isoformat()
        assert row["provenance"]["enumeration"]["sha256"] == source.content_digest
        assert row["provenance"]["enumeration"]["observed_at"] == source.observed_at.isoformat()


def test_scoped_empty_requires_independent_enumeration_pin(tmp_path, monkeypatch):
    entry = dict(_scope_ticks(tmp_path), contracts=[])
    with pytest.raises(ValueError, match="pinned enumeration"):
        futures_v2.prepare_catalog_scopes(scopes=[entry])
    cell = CoverageCell("future-contract-catalog", date.fromisoformat(SCOPE_DAY), SCOPE_PRODUCT)
    stamp = datetime(2025, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(futures_v2, "_lazy_credentials", lambda _: (lambda: "test", dict))
    monkeypatch.setattr(futures_v2, "IfindClient", lambda *a, **kw: None)

    def empty(cells, *, client, enumerations):
        enumerations[cell] = {"archive_sha256": None, "sha256": "a" * 64}
        return RowFetchResult([], frozenset(cells), completeness={cell: stamp})

    monkeypatch.setattr(futures_v2, "fetch_catalog_result", empty)

    def fetch(digest):
        prepared = futures_v2.prepare_catalog_scopes(
            scopes=[dict(entry, enumeration_sha256=digest)]
        )
        return prepared.create_provider(credentials=None).fetch({cell})

    with pytest.raises(ValueError, match="matching enumeration"):
        fetch("b" * 64)
    result = fetch("a" * 64)
    assert result.covered_empty == {cell}
    assert result.completeness == {cell: stamp}
