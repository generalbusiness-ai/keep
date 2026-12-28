"""Work must pass through the configured queue and respect claim ownership."""

from contextlib import closing

from keep.api import Keeper
from keep.config import ProviderConfig, StoreConfig


def test_backend_queue_is_used(tmp_path, monkeypatch):
    from keep.backend import NullPendingQueue, StoreBundle
    from tests.conftest import MockChromaStore, MockDocumentStore
    from unittest.mock import Mock

    config = StoreConfig(path=tmp_path, embedding=None, summarization=ProviderConfig("passthrough"))
    queue = Mock()
    bundle = StoreBundle(
        MockDocumentStore(tmp_path / "docs"), MockChromaStore(tmp_path), NullPendingQueue(), False, queue
    )
    monkeypatch.setattr("keep.api.create_stores", lambda cfg: bundle)
    with closing(Keeper(config=config, defer_startup_maintenance=True)) as kp:
        assert kp._get_work_queue() is queue
