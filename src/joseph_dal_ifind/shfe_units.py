from dataclasses import dataclass
from datetime import date


class UnitEvidenceRequired(ValueError):
    """Normalization requires an explicitly scoped and verified unit profile."""


@dataclass(frozen=True)
class UnitProfile:
    contract: str
    start: date
    end: date
    units: dict[str, str]
    evidence: str
    verified: bool


def validate_profile(profile, contract, start, end):
    required = {
        "open": "CNY/tonne",
        "high": "CNY/tonne",
        "low": "CNY/tonne",
        "close": "CNY/tonne",
        "volume": "lot",
        "amount": "CNY_10000",
    }
    if not isinstance(profile, UnitProfile) or not isinstance(profile.units, dict):
        raise UnitEvidenceRequired("matching verified unit evidence is required")
    profile = UnitProfile(
        profile.contract,
        profile.start,
        profile.end,
        dict(profile.units),
        profile.evidence,
        profile.verified,
    )
    if not (
        isinstance(profile, UnitProfile)
        and profile.verified is True
        and profile.contract == contract
        and type(profile.start) is date
        and type(profile.end) is date
        and profile.start <= start <= end <= profile.end
        and profile.units == required
        and isinstance(profile.evidence, str)
        and profile.evidence.strip()
    ):
        raise UnitEvidenceRequired("matching verified unit evidence is required")
    return profile
