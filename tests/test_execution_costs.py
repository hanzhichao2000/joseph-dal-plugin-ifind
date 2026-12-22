import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

import pytest
from joseph_dal import CoverageCell, discover_batch_providers, select_preflight
from joseph_dal.batch import _BatchSource
from joseph_dal.exceptions import DalHostError, ProviderDiscoveryError
from joseph_dal.execution_costs import ExecutionCostInputs
from joseph_dal.preflight import SourceSpec, preflight
from joseph_dal.schemas import default_registry
from joseph_dal.streaming import open_stream
from test_client_economics import CODES, economic_response

from joseph_dal_ifind import client, costs, providers
from joseph_dal_ifind.client import IfindClient

DAY = date(2026, 12, 11)
CLOCK = datetime(2026, 12, 11, 10, tzinfo=UTC)
PREOPEN = datetime(2026, 12, 11, 1, tzinfo=UTC)
CELL = CoverageCell("execution-costs", DAY, None)


def row(**changes):
    value = {
        "symbol": "IF2612.CFE",
        "trading_date": DAY.isoformat(),
        "known_at": CLOCK.isoformat(),
        "rate": 0.000023,
        "fixed_per_lot": 0.0,
        "multiplier": 300.0,
        "close_rate": 0.000023,
        "close_today_rate": 0.00023,
        "close_fixed_per_lot": 0.0,
        "close_today_fixed_per_lot": 0.0,
    }
    value.update(changes)
    return value


def provenance(**changes):
    value = {
        "symbol": "IF2612.CFE",
        "trading_date": DAY.isoformat(),
        "observed_at": CLOCK.isoformat(),
        "availability_convention": "observed-clock",
        "raw_rate": 0.023,
        "raw_close_today_rate": 0.23,
        "raw_multiplier": 300.0,
        "raw_fixed_per_lot": 0.0,
        "raw_close_today_fixed_per_lot": 0.0,
        "rate_mapping": "native/1000",
        "fixed_fee_mapping": "native",
        "close_today_fixed_fee_mapping": "native",
    }
    value.update(changes)
    return value


def validate_sample(rows=None, provenance_rows=None):
    rows = [row()] if rows is None else rows
    provenance_rows = [provenance()] if provenance_rows is None else provenance_rows
    return costs.ExecutionCostSample.model_validate_json(
        json.dumps({"rows": rows, "provenance": provenance_rows}), strict=True
    )


def test_execution_cost_sample_validation_and_provenance():
    value = validate_sample()
    assert value.rows[0].close_rate == value.rows[0].rate == 0.000023
    assert value.provenance[0].rate_mapping == "native/1000"


def test_null_fixed_fee_provenance_preserves_raw_null_to_zero():
    raw = provenance(
        raw_fixed_per_lot=None,
        raw_close_today_fixed_per_lot=None,
        fixed_fee_mapping="null-to-zero",
        close_today_fixed_fee_mapping="null-to-zero",
    )
    value = validate_sample([row(fixed_per_lot=0.0, close_today_fixed_per_lot=0.0)], [raw])
    assert value.provenance[0].raw_fixed_per_lot is None
    assert value.rows[0].fixed_per_lot == 0.0


@pytest.mark.parametrize(
    "changes",
    [
        {"close_fixed_per_lot": 5.0},
        {"rate": 0.0, "close_rate": 0.0},
        {"close_today_rate": 0.0},
        {"fixed_per_lot": -0.01},
        {"multiplier": 0.0},
        {"rate": float("inf")},
        {"known_at": "2026-12-11T10:00:00"},
    ],
)
def test_invalid_fee_pair_or_economics_rejected(changes):
    with pytest.raises(ValueError):
        validate_sample([row(**changes)])


def discover(settings=None, *, explicit=None, provider_ids=None, monkeypatch=None):
    return discover_batch_providers(
        [providers],
        provider_ids=provider_ids,
        schemas=default_registry(),
        provider_settings=settings,
        explicit=explicit or {"refresh_token": "fake"},
        controlled=True,
    )


def test_discovery_with_empty_settings_does_not_resolve_credentials(monkeypatch):
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *a, **kw: pytest.fail("discovery resolved credentials"),
    )
    regs = discover(provider_ids={"ifind_execution_costs"})
    reg = regs["ifind_execution_costs"]
    assert reg.provider_id == "ifind_execution_costs"
    assert reg.provider.row_spec.capability_id == "execution-costs"
    with pytest.raises(ValueError, match="contracts_by_day"):
        reg.provider.row_spec.fetch({CELL})


def test_invalid_settings_rejected_at_discovery():
    with pytest.raises(ProviderDiscoveryError, match="invalid settings"):
        discover(
            {"ifind_execution_costs": {"contracts_by_day": ["IF2612.CFE"]}},
            provider_ids={"ifind_execution_costs"},
        )
    with pytest.raises(ProviderDiscoveryError, match="invalid settings"):
        discover(
            {"ifind_execution_costs": {"historical_database": "yes"}},
            provider_ids={"ifind_execution_costs"},
        )


def test_unconfigured_demand_fails_before_credentials(monkeypatch):
    resolver = Mock()
    monkeypatch.setattr("joseph_api.resolve_auth", resolver)
    settings = {
        "ifind_execution_costs": {
            "contracts_by_day": {DAY.isoformat(): list(CODES)},
            "historical_database": True,
        }
    }
    reg = discover(settings, provider_ids={"ifind_execution_costs"})["ifind_execution_costs"]
    with pytest.raises(ValueError, match="unconfigured execution-cost demand"):
        reg.provider.row_spec.fetch(
            {CoverageCell("execution-costs", DAY + timedelta(days=1), None)}
        )
    resolver.assert_not_called()


def test_cost_factory_ingest_preflight_stream_and_replay(tmp_path, monkeypatch):
    resolver = Mock()
    resolver.return_value = type(
        "Credentials",
        (),
        {
            "auth_source": Mock(
                as_dict=lambda: {"kind": "explicit", "path": None, "keys_present": []}
            ),
            "field": lambda self, name: "fake-token",
        },
    )()
    monkeypatch.setattr("joseph_api.resolve_auth", resolver)
    settings = {
        "ifind_execution_costs": {
            "contracts_by_day": {DAY.isoformat(): list(CODES)},
            "historical_database": True,
        }
    }
    discovered = discover(settings, provider_ids={"ifind_execution_costs"})
    reg = discovered["ifind_execution_costs"]

    def query(self, endpoint, payload):
        assert payload["codes"] == ",".join(CODES)
        return economic_response(fixed=None)

    monkeypatch.setattr(client.IfindClient, "_query", query)
    source = _BatchSource(
        reg,
        reg.capabilities["execution-costs"],
        "local_first",
        tmp_path / "work",
        tmp_path / "target",
        on_gap="reject",
    )
    (root,) = tuple(source.acquire(frozenset({CELL})))
    result = preflight({CELL}, SourceSpec(source, revisions=(root,)), persist_manifest=False)
    revision = result.revisions[0].revision
    events = list(reg.provider.iter_events(revision, "execution-costs"))
    assert len(events) == 2
    for _, _, item in events:
        evidence = item["provenance"]["acquisition"]
        assert evidence["raw_fixed_per_lot"] is None
        assert evidence["fixed_fee_mapping"] == "null-to-zero"
        assert evidence["observed_at"] != item["known_at"]
    inputs = ExecutionCostInputs(revision)
    for symbol in ("CFFEX.IF2612", "CFFEX.IF2701"):
        fee = inputs.fee(symbol, DAY, PREOPEN)
        assert fee.rate == 0.000023
        with pytest.raises(ValueError, match="unavailable"):
            inputs.fee(symbol, DAY, PREOPEN - timedelta(microseconds=1))
    resolver.assert_called_once_with(
        costs.AUTH, registry=None, explicit={"refresh_token": "fake"}, controlled=True
    )

    resolver.reset_mock()
    replay_reg = discover(settings, provider_ids={"ifind_execution_costs"})["ifind_execution_costs"]
    _, replay = select_preflight(
        [CELL],
        ["ifind_execution_costs"],
        {"ifind_execution_costs": replay_reg},
        work_dir=tmp_path / "replay",
        revisions=(root,),
        expected_record=revision.record,
    )
    resolver.assert_not_called()
    stream = open_stream(replay.revisions, "execution-costs")
    count = 0
    while stream.peek() is not None:
        stream.next()
        count += 1
    assert count == 2


def test_historical_cost_clock_is_distinct_from_observation(monkeypatch):
    monkeypatch.setattr(client.IfindClient, "_query", lambda *args: economic_response(fixed=None))
    sample = IfindClient("unused").fetch_execution_costs(DAY, CODES, historical_database=True)
    for row_item, item in zip(sample.rows, sample.provenance, strict=True):
        assert row_item.known_at.isoformat() == "2026-12-11T09:00:00+08:00"
        assert item.observed_at > row_item.known_at
        assert item.availability_convention == "effective-day-pre-open-not-real-time-arrival"


def test_cost_source_identity_changes_with_settings():
    base = discover(
        {
            "ifind_execution_costs": {
                "contracts_by_day": {DAY.isoformat(): list(CODES)},
                "historical_database": False,
            }
        },
        provider_ids={"ifind_execution_costs"},
    )["ifind_execution_costs"]
    changed = discover(
        {
            "ifind_execution_costs": {
                "contracts_by_day": {DAY.isoformat(): ["IF2612.CFE"]},
                "historical_database": False,
            }
        },
        provider_ids={"ifind_execution_costs"},
    )["ifind_execution_costs"]
    historical = discover(
        {
            "ifind_execution_costs": {
                "contracts_by_day": {DAY.isoformat(): list(CODES)},
                "historical_database": True,
            }
        },
        provider_ids={"ifind_execution_costs"},
    )["ifind_execution_costs"]
    assert base.provider.row_spec.source != changed.provider.row_spec.source
    assert base.provider.row_spec.source != historical.provider.row_spec.source


def test_unconfigured_preflight_fails_before_credentials(monkeypatch, tmp_path):
    resolver = Mock()
    monkeypatch.setattr("joseph_api.resolve_auth", resolver)
    reg = discover(provider_ids={"ifind_execution_costs"})["ifind_execution_costs"]
    with pytest.raises(DalHostError, match="acquisition"):
        select_preflight(
            [CELL],
            ["ifind_execution_costs"],
            {"ifind_execution_costs": reg},
            work_dir=tmp_path / "work",
            cache_dir=tmp_path / "cache",
        )
    resolver.assert_not_called()
