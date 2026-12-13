"""Provider-specific consumer symbol normalization for iFinD futures."""

import re

from joseph_dal.universe_filter import Resolved
from joseph_dal_universe_futures import FuturesUniverseFilter


class IfindFuturesUniverseFilter(FuturesUniverseFilter):
    def resolve(self, day, previous_day, admitted_inputs, selector, instance, config):
        result = super().resolve(day, previous_day, admitted_inputs, selector, instance, config)
        if isinstance(result, Resolved) and (
            match := re.fullmatch(r"([A-Z]{1,3}[0-9]{4})\.CFE", result.contract)
        ):
            return Resolved(f"CFFEX.{match.group(1)}", result.receipt)
        return result
