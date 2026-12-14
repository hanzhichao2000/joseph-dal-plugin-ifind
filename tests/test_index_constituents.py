from datetime import UTC, date, datetime

import pytest

from joseph_dal_ifind import index_constituents as subject


class Client:
    def __init__(self, members):
        self.members = members
        self.calls = []

    def _query(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        return {"tables": [{"table": {"p03291_f002": self.members}}]}


@pytest.mark.parametrize(
    ("index", "block"), [("000016.SH", "001005260"), ("000300.SH", "001005290")]
)
def test_acquire_publish_and_readback(tmp_path, index, block):
    client = Client(["600000.SH", "000001.SZ"])
    day = date(2023, 12, 11)
    sample = subject.acquire(client, index, day)
    assert client.calls[0][1]["functionpara"] == {
        "date": "20231211",
        "blockname": block,
        "iv_type": "allcontract",
    }
    assert len(client.calls) == 1
    root = tmp_path / "sample"
    record = subject.publish(sample, root)
    obs = subject.read_published(
        root, index=index, day=day, expected_revision_id=record.revision_id
    )
    assert obs.membership.members == ("000001.SZ", "600000.SH")
    assert obs.membership.known_at is None
    assert obs.membership.complete is False
    assert (
        subject.read_published(
            root, index=index, day=date(2023, 12, 12), expected_revision_id=record.revision_id
        )
        is None
    )


@pytest.mark.parametrize("members", [[], ["bad"], ["600000.SH", "600000.SH"]])
def test_rejects_empty_invalid_or_duplicate_members(members):
    with pytest.raises(ValueError, match="invalid constituent"):
        subject.acquire(Client(members), "000016.SH", date(2023, 12, 11))


def test_rejects_unsupported_index_before_dispatch():
    client = Client([])
    with pytest.raises(ValueError, match="unsupported"):
        subject.acquire(client, "000905.SH", date(2023, 12, 11))
    assert not client.calls


@pytest.mark.parametrize(
    ("index", "block"), [("000016.SH", "001005260"), ("000300.SH", "001005290")]
)
def test_dal_reader_fails_closed_and_replays(tmp_path, index, block):
    from joseph_dal.batch import discover_batch_providers
    from joseph_dal.exceptions import ProviderDiscoveryError
    from joseph_dal.index_constituents import (
        IndexConstituentCoordinate,
        IndexDirectory,
        IndexMapping,
        read_index_constituents,
    )

    sample = subject.acquire(Client(["600000.SH"]), index, date(2023, 12, 11))
    root = tmp_path / "sample"
    subject.publish(sample, root)
    registration = discover_batch_providers(
        [subject],
        trusted_local_providers={
            subject.IndexConstituentsProvider.provider_id: subject.IndexConstituentsProvider
        },
    )[subject.IndexConstituentsProvider.provider_id]
    directory = IndexDirectory(
        version="1",
        mappings=(
            IndexMapping(
                index_id=index,
                issuer="SSE" if index == "000016.SH" else "CSI",
                venue="SSE",
                source=subject.SOURCE,
                code=block,
                valid_from=date(2004, 1, 1),
            ),
        ),
    )
    coordinate = IndexConstituentCoordinate(
        index=index, session=date(2023, 12, 11), cutoff=datetime(2024, 1, 1, tzinfo=UTC)
    )
    args = ([coordinate], directory, registration)
    result = read_index_constituents(*args, work_dir=tmp_path / "work", revisions=(root,))
    assert result.cells[0].gap == "incomplete_membership"
    assert result.cells[0].members == ()
    assert (
        read_index_constituents(*args, work_dir=tmp_path / "replay", pin=result.pin).cells
        == result.cells
    )
    with pytest.raises(ProviderDiscoveryError, match="closed_week_before_for_revision"):
        read_index_constituents(
            *args, work_dir=tmp_path / "cachework", cache_dir=tmp_path / "cache"
        )


def test_admitted_observation_rejects_forged_pit_claim():
    import json

    sample = subject.acquire(Client(["600000.SH"]), "000016.SH", date(2023, 12, 11))
    sample["observation"]["membership"]["complete"] = True
    sample["observation"]["membership"]["known_at"] = "2023-12-10T00:00:00Z"

    class Revision:
        def read_bytes(self, _):
            return json.dumps(sample).encode()

    with pytest.raises(ValueError, match="unqualified"):
        list(subject.IndexConstituentsProvider.iter_events(Revision(), subject.CAPABILITY))


def test_readback_checks_pin_and_content(tmp_path):
    from joseph_dal.exceptions import RevisionVerificationError

    day = date(2023, 12, 11)
    sample = subject.acquire(Client(["600000.SH"]), "000016.SH", day)
    root = tmp_path / "sample"
    record = subject.publish(sample, root)
    with pytest.raises(ValueError, match="unpinned"):
        subject.read_published(root, index="000016.SH", day=day, expected_revision_id="other")
    (root / "membership.json").write_text("{}")
    with pytest.raises(RevisionVerificationError):
        subject.read_published(
            root, index="000016.SH", day=day, expected_revision_id=record.revision_id
        )
