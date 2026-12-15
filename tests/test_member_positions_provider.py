from importlib.metadata import entry_points

import pytest
from joseph_dal import PROVIDER_ENTRY_POINT_GROUP, discover_batch_providers

from joseph_dal_ifind import member_positions_provider


def test_installed_member_positions_reader_is_published_only(tmp_path):
    reader = member_positions_provider.MemberPositionsProvider
    name = reader.provider_id
    (entry,) = entry_points(group=PROVIDER_ENTRY_POINT_GROUP, name=name)
    assert entry.load() is reader

    (capability,) = reader.capabilities
    registration = discover_batch_providers(
        [member_positions_provider], trusted_local_providers={name: reader}
    )[name]
    assert registration.activate("strict_local").capabilities == (capability,)
    assert registration.transports == ("file",)
    assert not hasattr(reader, "auth")
    assert reader.published_only and reader.requires_expected_record and reader.single_revision
    with pytest.raises(NotImplementedError, match="cannot acquire"):
        reader().export(capability.capability_id, None, tmp_path)
