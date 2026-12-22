from datetime import date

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
def test_acquire_validates_and_keeps_unknown_historical_clock(index, block):
    client = Client(["600000.SH", "000001.SZ"])
    day = date(2020, 1, 2)
    sample = subject.acquire(client, index, day)
    assert client.calls[0][1]["functionpara"] == {
        "date": "20200102",
        "blockname": block,
        "iv_type": "allcontract",
    }
    assert len(client.calls) == 1
    observation = sample["observation"]
    assert observation["provider_code"] == block
    assert observation["membership"]["members"] == ["000001.SZ", "600000.SH"]
    assert observation["membership"]["known_at"] is None
    assert observation["membership"]["complete"] is False
    assert observation["weights"] is None
    assert subject.validate_sample(sample).provider_code == block


@pytest.mark.parametrize("members", [[], ["bad"], ["600000.SH", "600000.SH"]])
def test_rejects_empty_invalid_or_duplicate_members(members):
    with pytest.raises(ValueError, match="invalid constituent"):
        subject.acquire(Client(members), "000016.SH", date(2020, 1, 2))


def test_rejects_unsupported_index_before_dispatch():
    client = Client([])
    with pytest.raises(ValueError, match="unsupported"):
        subject.acquire(client, "000905.SH", date(2020, 1, 2))
    assert not client.calls


def test_validation_rejects_forged_pit_claim():
    sample = subject.acquire(Client(["600000.SH"]), "000016.SH", date(2020, 1, 2))
    sample["observation"]["membership"]["complete"] = True
    sample["observation"]["membership"]["known_at"] = "2020-01-01T00:00:00Z"
    with pytest.raises(ValueError, match="unqualified"):
        subject.validate_sample(sample)
