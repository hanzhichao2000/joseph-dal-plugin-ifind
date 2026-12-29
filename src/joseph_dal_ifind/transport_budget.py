"""Explicit optional transport-budget binding."""

_BUDGET_UNSET = object()


def validate_transport_budget(transport_budget):
    if transport_budget is not _BUDGET_UNSET and not callable(
        getattr(transport_budget, "attempt", None)
    ):
        raise ValueError("transport_budget must provide attempt()")
