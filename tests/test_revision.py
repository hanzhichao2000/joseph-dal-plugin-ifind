import hashlib
import os
import stat
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pytest
from joseph_dal.exceptions import RevisionVerificationError
from joseph_dal.verify import admit_receipt_file

from joseph_dal_ifind.model import Bars, CandidateSet, ContractList, PriceBar
from joseph_dal_ifind.revision import Sample, SamplePins, publish_sample, replay_sample

DAY = date(2026, 12, 4)
CODE = "IF2612.CFE"


def sample(basis="synthetic test candidates"):
    scope = CandidateSet(trade_date=DAY, basis=basis, contracts=(CODE,))
    return Sample(
        contracts=ContractList(
            trade_date=DAY, candidates=scope, candidate_digest=scope.digest(), contracts=(CODE,)
        ),
        bars=Bars(
            trade_date=DAY,
            contract=CODE,
            start=datetime.fromisoformat("2026-12-04T10:00:00+08:00"),
            end=datetime.fromisoformat("2026-12-04T10:20:00+08:00"),
            rows=(
                PriceBar(
                    timestamp=datetime.fromisoformat("2026-12-04T10:00:00+08:00"),
                    open=201,
                    high=205,
                    low=198,
                    close=204,
                    volume=400,
                ),
            ),
        ),
    )


def _pins_digest(root: Path) -> str:
    return hashlib.sha256((root / "pins.json").read_bytes()).hexdigest()


def test_round_trip(tmp_path):
    expected = sample()
    pins = publish_sample(expected, tmp_path)
    assert pins.sha256() == _pins_digest(tmp_path)
    assert replay_sample(tmp_path, expected_pins_sha256=pins.sha256().upper()) == expected
    assert pins.contracts.revision_id != pins.bars.revision_id


def test_payloads_are_private_under_existing_shared_root(tmp_path):
    root = tmp_path / "shared"
    root.mkdir()
    root.chmod(0o755)
    previous_umask = os.umask(0o002)
    try:
        publish_sample(sample(), root)
    finally:
        os.umask(previous_umask)
    assert stat.S_IMODE(root.stat().st_mode) == 0o755
    for revision in ("contracts", "bars"):
        assert stat.S_IMODE((root / revision / "data.json").stat().st_mode) == 0o600


def test_tampering(tmp_path):
    pins = publish_sample(sample(), tmp_path)
    (tmp_path / "contracts" / "data.json").write_text("{}")
    with pytest.raises(RevisionVerificationError, match="size or digest mismatch"):
        replay_sample(tmp_path, expected_pins_sha256=pins.sha256())


def test_missing_receipt_does_not_fall_back(tmp_path):
    pins = publish_sample(sample(), tmp_path)
    (tmp_path / "bars" / "receipt.json").unlink()
    with pytest.raises(RevisionVerificationError, match="cannot open revision receipt"):
        replay_sample(tmp_path, expected_pins_sha256=pins.sha256())


def test_pin_differs_from_receipt(tmp_path):
    pins = publish_sample(sample(), tmp_path)
    wrong_pin = pins.bars.model_copy(update={"revision_id": "wrong-pin"})
    (tmp_path / "pins.json").write_text(
        pins.model_copy(update={"bars": wrong_pin}).model_dump_json()
    )
    with pytest.raises(RevisionVerificationError, match="pin mismatch"):
        replay_sample(tmp_path, expected_pins_sha256=_pins_digest(tmp_path))


@pytest.mark.parametrize("change", [{"source": "foreign"}, {"schema_version": "unknown"}])
def test_matching_pin_and_receipt_are_incompatible(tmp_path, change):
    pins = publish_sample(sample(), tmp_path)
    wrong_pin = pins.bars.model_copy(update=change)
    wrong_digest = wrong_pin.compute_content_digest(
        wrong_pin.capability_id, wrong_pin.schema_version, wrong_pin.source, wrong_pin.files
    )
    wrong_pin = wrong_pin.model_copy(update={"content_digest": wrong_digest})
    (tmp_path / "bars" / "receipt.json").write_text(wrong_pin.to_json())
    assert admit_receipt_file(tmp_path / "bars", "receipt.json", wrong_pin).record == wrong_pin
    (tmp_path / "pins.json").write_text(
        pins.model_copy(update={"bars": wrong_pin}).model_dump_json()
    )
    with pytest.raises(RevisionVerificationError, match="unexpected iFinD source"):
        replay_sample(tmp_path, expected_pins_sha256=_pins_digest(tmp_path))


def test_swapped_capabilities_are_incompatible(tmp_path):
    pins = publish_sample(sample(), tmp_path)
    (tmp_path / "contracts").rename(tmp_path / "other")
    (tmp_path / "bars").rename(tmp_path / "contracts")
    (tmp_path / "other").rename(tmp_path / "bars")
    assert admit_receipt_file(tmp_path / "contracts", "receipt.json", pins.bars).record == pins.bars
    swapped = pins.model_copy(update={"contracts": pins.bars, "bars": pins.contracts})
    (tmp_path / "pins.json").write_text(swapped.model_dump_json())
    with pytest.raises(RevisionVerificationError, match="unexpected iFinD source"):
        replay_sample(tmp_path, expected_pins_sha256=_pins_digest(tmp_path))


def test_cannot_replace_fixed_revision(tmp_path):
    sample_root = tmp_path
    first = publish_sample(sample(), sample_root)
    assert publish_sample(sample(), sample_root) == first
    with pytest.raises(RevisionVerificationError, match="pin mismatch"):
        publish_sample(sample("different basis"), sample_root)
    assert replay_sample(sample_root, expected_pins_sha256=first.sha256()) == sample()


def test_replay_fresh_process_with_no_live_client_or_credentials(tmp_path):
    expected = sample()
    pins = publish_sample(expected, tmp_path)
    script = """
import socket
import sys

class BlockLiveClient:
    def find_spec(self, fullname, *args):
        if fullname in ('joseph_dal_ifind.client', 'joseph_dal_ifind.provider'):
            raise AssertionError('live client was imported')

sys.meta_path.insert(0, BlockLiveClient())
socket.create_connection = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('network'))
from joseph_dal_ifind.cli import main
raise SystemExit(main(['replay', sys.argv[1], '--expected-pins-sha256', sys.argv[2]]))
"""
    env = {key: value for key, value in os.environ.items() if key in {"PATH", "PYTHONPATH"}}
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), pins.sha256()],
        env=env,
        check=True,
        capture_output=True,
    )
    assert Sample.model_validate_json(result.stdout) == expected


@pytest.mark.parametrize("mismatch", ["trade-date", "contract"])
def test_rejects_pair_with_individually_valid_inputs(tmp_path, mismatch):
    original = sample()
    if mismatch == "trade-date":
        other_day = date(2026, 12, 3)
        other_scope = CandidateSet(trade_date=other_day, basis="other day", contracts=(CODE,))
        other_list = ContractList(
            trade_date=other_day,
            candidates=other_scope,
            candidate_digest=other_scope.digest(),
            contracts=(CODE,),
        )
        other_bars = Bars(
            trade_date=other_day,
            contract=CODE,
            start=original.bars.start.replace(day=3),
            end=original.bars.end.replace(day=3),
            rows=tuple(
                row.model_copy(update={"timestamp": row.timestamp.replace(day=3)})
                for row in original.bars.rows
            ),
        )
    else:
        other_code = "IF2701.CFE"
        other_scope = CandidateSet(trade_date=DAY, basis="other contract", contracts=(other_code,))
        other_list = ContractList(
            trade_date=DAY,
            candidates=other_scope,
            candidate_digest=other_scope.digest(),
            contracts=(other_code,),
        )
        other_bars = original.bars.model_copy(update={"contract": other_code})
    root = tmp_path / "sample"
    alternate = tmp_path / "alternate"
    original_pins = publish_sample(original, root)
    alternate_pins = publish_sample(Sample(contracts=other_list, bars=other_bars), alternate)
    (root / "bars").rename(tmp_path / "original-bars")
    (alternate / "bars").rename(root / "bars")
    (root / "pins.json").write_text(
        original_pins.model_copy(update={"bars": alternate_pins.bars}).model_dump_json()
    )
    with pytest.raises(RevisionVerificationError, match="sample"):
        replay_sample(root, expected_pins_sha256=_pins_digest(root))


def test_replaced_sample_is_rejected_by_original_digest(tmp_path):
    root = tmp_path / "sample"
    expected = publish_sample(sample(), root).sha256()
    swapped = sample("replacement candidate basis")
    alternate = tmp_path / "alternate"
    swapped_digest = publish_sample(swapped, alternate).sha256()
    root.rename(tmp_path / "original")
    alternate.rename(root)

    assert replay_sample(root, expected_pins_sha256=swapped_digest) == swapped
    with pytest.raises(RevisionVerificationError, match="sample pins SHA-256 mismatch"):
        replay_sample(root, expected_pins_sha256=expected)


def test_pins_digest_checked_before_parsing(tmp_path, monkeypatch):
    pins = publish_sample(sample(), tmp_path)
    (tmp_path / "pins.json").write_bytes(b"corrupt")
    monkeypatch.setattr(
        SamplePins, "model_validate_json", lambda *a, **kw: pytest.fail("parsed pins")
    )
    with pytest.raises(RevisionVerificationError, match="sample pins SHA-256 mismatch"):
        replay_sample(tmp_path, expected_pins_sha256=pins.sha256())


@pytest.mark.parametrize("digest", ["", "0" * 63, "g" * 64, "0" * 64 + "\n"])
def test_invalid_digest_is_rejected_before_sample_access(tmp_path, digest):
    with pytest.raises(RevisionVerificationError, match="64 hexadecimal characters"):
        replay_sample(tmp_path / "nonexistent", expected_pins_sha256=digest)
