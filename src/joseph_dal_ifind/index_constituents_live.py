"""Explicitly authorized, one-coordinate iFinD constituent acquisition."""

import hashlib
import os
from pathlib import Path

from joseph_api import Credentials

from .client import IfindClient
from .index_constituents import BLOCKS, CAPABILITY, IndexConstituentsProvider, acquire, publish
from .provider import IfindProvider


class LiveIndexConstituentsProvider(IndexConstituentsProvider):
    """Fetch one authorized raw gap; retained samples remain historically unqualified."""

    provider_id = "ifind_index_constituents_live"
    transports = ("file", "live")
    published_only = False
    auth = IfindProvider.auth

    def __init__(self, credentials: Credentials):
        self._client = IfindClient(credentials.field("refresh_token"))

    def acquire_index_constituents(self, demand, *, target_dir):
        if len(demand) != 1:
            raise ValueError("one explicitly authorized constituent coordinate is required")
        cell, code = next(iter(demand.items()))
        if (
            cell.capability_id != CAPABILITY
            or cell.symbol not in BLOCKS
            or code != BLOCKS[cell.symbol]
        ):
            raise ValueError("unsupported or mismatched constituent coordinate")
        target_dir = Path(target_dir)
        identity = hashlib.sha256(
            f"{cell.symbol}\n{cell.day.isoformat()}\n{code}".encode()
        ).hexdigest()
        root = target_dir / f"index-{identity}"
        claim = target_dir / f".index-claim-{identity}"
        try:
            fd = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise RuntimeError(
                "coordinate was already dispatched in this target directory"
            ) from None
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        directory_fd = os.open(target_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        sample = acquire(self._client, cell.symbol, cell.day)
        publish(sample, root)
        return (root,)


DAL_PROVIDERS = {LiveIndexConstituentsProvider.provider_id: LiveIndexConstituentsProvider}
