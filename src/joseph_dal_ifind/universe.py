"""Compatibility entry point for the DAL futures filter."""

from joseph_dal.futures_universe import FuturesUniverseFilter


class IfindFuturesUniverseFilter(FuturesUniverseFilter):
    """Keep the installed name and class while DAL owns selection and symbol normalization."""
