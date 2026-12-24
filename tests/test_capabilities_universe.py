import pytest
from joseph_dal.futures_universe import FuturesUniverseFilter
from joseph_dal.universe_filter import activate_filters

from joseph_dal_ifind.universe import IfindFuturesUniverseFilter


def test_installed_universe_filters_activate_from_their_owners():
    built_in = activate_filters(["futures"])
    ifind = activate_filters(["ifind_futures"])

    assert type(built_in["futures"]) is FuturesUniverseFilter
    assert type(ifind["ifind_futures"]) is IfindFuturesUniverseFilter


@pytest.mark.parametrize("names", [["futures", "ifind_futures"], ["ifind_futures", "futures"]])
def test_futures_filters_cannot_be_activated_together(names):
    with pytest.raises(ValueError, match="duplicate selector ownership"):
        activate_filters(names)


def test_ifind_uses_dal_selection_and_explanation():
    plugin = activate_filters(["ifind_futures"])["ifind_futures"]
    assert type(plugin).resolve is FuturesUniverseFilter.resolve
    assert type(plugin).explain_window is FuturesUniverseFilter.explain_window
