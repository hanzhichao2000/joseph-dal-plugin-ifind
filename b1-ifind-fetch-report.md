# B1 iFinD fetch report

- Base: `17e8d3350e9dacc50137d85b98463921e139c5e3`.
- Head: the local commit containing this report (resolve with `git rev-parse HEAD`).
- Candidate DAL reference and editable overlay: `76ea3060e11ca5839720cbf0b15e9260454a33e9`.
- Status: partial; no capability is complete end-to-end or registered with ingest.

An experimental contract-day fetch requests the `amount` indicator separately,
then reuses the existing contract-day acquisition/parser. A fake proves the probe
precedes acquisition. A reported amount has conditional metadata set to None; an
absent amount is estimated using volume, multiplier and (high + low + close) / 3,
with the estimator identity, version, inputs and `amount_exact=False`. Missing
amount and margin are named; non-finite probe values fail. The probe treats request
and malformed-response errors as failures rather than as evidence of absence.
The indicator and its units have not been verified against the live vendor.

Focused tests: `.venv/bin/pytest -q tests/test_row_fetch.py tests/test_contract_day.py`
passed (49 tests). `.venv/bin/ruff check src tests` and `.venv/bin/ruff format
--check src tests` passed. The environment used the locked install, then a no-deps
editable overlay of the candidate; dependency pins were not changed. No live
acquisition or credentials were used. Ranked-window selection flip counts against
a vendor baseline are unavailable; no equality or zero flips is claimed.

Still required: scoped parity and complete fetch implementations for catalog,
bars, observations, resolved constituents, positions, execution costs, calendar,
authority and futures bars; contract-day end-to-end parity and admission; meaningful
ranking acceptance; and live vendor and unit verification. The candidate DAL's
row acquisition rejects multiple rows in one coverage cell, lacks several approved
schemas, and does not validate amount basis/estimator labels. B0 owns the shared
host fixes; unlabelled estimate refusal has not been demonstrated. Retaining all
legacy publish/acquire/read surfaces and deferring adapter binding and deletion is
intentional. No reingestion, lineage rebuild, external publication or push occurred.
