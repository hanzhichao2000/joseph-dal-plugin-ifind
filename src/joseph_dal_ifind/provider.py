"""DAL's live entry point for an explicitly scoped iFinD sample."""

from datetime import date, datetime
from pathlib import Path

from joseph_api import AuthDeclaration, Credentials, RevisionRecord
from joseph_dal import CapabilityDeclaration, Window, locate

from .client import IfindClient
from .contract_day import ContractDaySample
from .model import SCHEMAS, SOURCE, CandidateSet, validate_interval
from .revision import Sample, SamplePins, publish_sample


class IfindProvider:
    provider_id = SOURCE
    auth = AuthDeclaration(provider=SOURCE, fields=("refresh_token",), allow_environment=True)
    transports = ("live",)
    replay_policy = "never_replay_dispatched"
    capabilities = tuple(
        CapabilityDeclaration(
            capability_id=capability,
            source=SOURCE,
            schema_version=schema,
            history_mode="by_date",
        )
        for capability, schema in SCHEMAS.items()
    )

    def __init__(self, credentials: Credentials) -> None:
        self._client = IfindClient(credentials.field("refresh_token"))
        self._sample: Sample | None = None

    def acquire(
        self,
        trade_date: date,
        start: datetime,
        end: datetime,
        *,
        candidates: CandidateSet,
        contract: str | None = None,
        historical_database: bool = False,
    ) -> Sample:
        self._sample = None
        validate_interval(trade_date, start, end)
        if candidates.trade_date != trade_date:
            raise ValueError("candidate set must be for the requested trade date")
        contracts = self._client.fetch_contracts(candidates)
        if contract is None:
            contract = contracts.contracts[0]
        if contract not in contracts.contracts:
            raise ValueError("requested physical contract is absent from the iFinD trade list")
        bars = self._client.fetch_bars(
            trade_date, contract, start, end, historical_database=historical_database
        )
        self._sample = Sample(contracts=contracts, bars=bars)
        return self._sample

    def acquire_index_constituents(self, index: str, trade_date: date):
        from .index_constituents import acquire

        return acquire(self._client, index, trade_date)

    def acquire_contract_day(
        self, trade_date: date, contract: str, *, historical_database: bool = False
    ) -> ContractDaySample:
        return self._client.fetch_contract_day(
            trade_date, contract, historical_database=historical_database
        )

    def export(self, capability: str, window: Window | None, out_dir: Path) -> RevisionRecord:
        if self._sample is None:
            raise ValueError("acquire a scoped iFinD sample before publication")
        return self._sample.export(capability, window, out_dir)

    def publish(self, root: Path) -> SamplePins:
        if self._sample is None:
            raise ValueError("acquire a scoped iFinD sample before publication")
        return publish_sample(self._sample, root)

    locate = staticmethod(locate)
