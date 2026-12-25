"""Verified exchange-qualified index identities for iFinD index providers."""

import re

INDEX_CODE = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")

# Bounded, verified exchange-qualified index identities. This is not a complete
# index directory; unknown or unverified symbols fail closed.
KNOWN_INDEX_SYMBOLS = frozenset(
    {
        "000001.SH",
        "000016.SH",
        "000300.SH",
        "000688.SH",
        "000852.SH",
        "000905.SH",
        "399001.SZ",
        "399006.SZ",
    }
)


def validate_index_symbol(symbol):
    """Return a verified index symbol or raise on format or identity failure."""
    if not isinstance(symbol, str) or INDEX_CODE.fullmatch(symbol) is None:
        raise ValueError("index symbols must be exchange-qualified")
    if symbol not in KNOWN_INDEX_SYMBOLS:
        raise ValueError("unverified iFinD index identity")
    return symbol


INDEX_PRODUCTS = {"000300.SH": "IF", "000905.SH": "IC", "000852.SH": "IM"}
