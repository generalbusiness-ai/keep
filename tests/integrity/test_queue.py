"""Work must pass through the configured queue and respect claim ownership."""

from contextlib import closing

import pytest
from typer.testing import CliRunner

from keep import cli_app, daemon_client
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


def test_older_worker_cannot_erase_newer_reindex(keeper, monkeypatch):
    """Place a write between the read and write phases of a real reindex."""
    queue = keeper._pending_queue
    coll = keeper._resolve_doc_collection()
    vec = keeper._resolve_chroma_collection()
    provider = keeper._embedding_provider
    original = provider.embed_batch
    keeper.put("older", id="history")
    queue.clear()
    queue.enqueue("history", coll, "older", task_type="reindex")

    def edit_during_provider_call(texts, **kwargs):
        vectors = original(texts, **kwargs)
        if "older" in texts:
            keeper.put("newer", id="history")
            queue.enqueue("history", coll, "newer", task_type="reindex")
            assert keeper._store.get(vec, "history").summary == "newer"
        return vectors

    monkeypatch.setattr(provider, "embed_batch", edit_during_provider_call)
    result = keeper.process_pending(limit=5)
    assert result["failed"] == 0
    assert keeper.get("history").summary == "newer"
    assert keeper._store.get(vec, "history").summary == "newer" or queue.count() > 0


def test_unrelated_claim_does_not_purge_in_flight_work(tmp_path):
    from keep.work_queue import WorkQueue

    with closing(WorkQueue(tmp_path / "work.db")) as queue:
        queue.enqueue("task", {"x": 1})
        queue.enqueue("task", {"x": 2})
        assert len(queue.claim("worker", limit=1)) == 1
        assert queue.purge() == 1


def test_work_batch_preserves_priority(tmp_path):
    from keep.work_queue import WorkQueue

    with closing(WorkQueue(tmp_path / "work.db")) as queue:
        for priority in (9, 3, 0):
            queue.enqueue("task", {"priority": priority}, priority=priority)
        assert [job.priority for job in queue.claim("worker", limit=3)] == [0, 3, 9]


def test_queue_listing_does_not_start_a_daemon(settings, monkeypatch):
    """The guide says --list only inspects local state."""
    starts = []
    monkeypatch.setenv("KEEP_STORE_PATH", str(settings))
    monkeypatch.setattr(daemon_client, "get_port", lambda store: starts.append(store) or 0)
    result = CliRunner().invoke(cli_app.app, ["daemon", "--list"], catch_exceptions=False)
    assert result.exit_code == 0, result.stderr
    assert not starts


def test_daemon_purge_includes_pending_reindex(settings, monkeypatch):
    """Keep active leases, but clear unclaimed work in both local queues."""
    monkeypatch.setenv("KEEP_STORE_PATH", str(settings))
    with closing(Keeper(store_path=settings)) as kp:
        kp._pending_queue.clear()
        kp._pending_queue.enqueue("sample", kp._resolve_doc_collection(), "text", task_type="reindex")
        kp._get_work_queue().enqueue("task", {"id": "sample"})
    result = CliRunner().invoke(cli_app.app, ["daemon", "--purge"], catch_exceptions=False)
    assert result.exit_code == 0, result.stderr
    with closing(Keeper(store_path=settings, defer_startup_maintenance=True)) as kp:
        pending = kp._pending_queue.peek("sample", kp._resolve_doc_collection(), "reindex")
        assert pending is None, result.stderr
        assert kp._get_work_queue().count() == 0


@pytest.mark.parametrize("action", ["complete", "fail", "abandon", "mark_delegated", "release_claim"])
def test_old_claim_never_changes_a_newer_job(keeper, action):
    queue = keeper._pending_queue
    args = ("note", "default", "reindex")
    queue.enqueue("note", "default", "old", task_type="reindex")
    old, = queue.dequeue()
    queue.enqueue("note", "default", "new", task_type="reindex")
    new, = queue.dequeue()
    assert old.claim_token and old.claim_token != new.claim_token
    if action == "release_claim":
        queue.release_claim(old)
    else:
        extra = {"remote_task_id": "remote"} if action == "mark_delegated" else {}
        getattr(queue, action)(*args, claim_token=old.claim_token, **extra)
    assert queue.owns_claim(new)
    assert queue.stats()["processing"] == 1
    queue.complete(*args, claim_token=new.claim_token)
    assert queue.stats()["total"] == 0


def test_purge_keeps_delegated_failed_and_active_tasks(keeper):
    queue = keeper._pending_queue
    for name in ("active", "remote", "failed", "waiting"):
        queue.enqueue(name, "default", name)
    active, remote, failed = queue.dequeue(limit=3)
    queue.mark_delegated("remote", "default", "summarize", "task", claim_token=remote.claim_token)
    queue.abandon("failed", "default", claim_token=failed.claim_token)
    assert queue.purge() == 1
    assert queue.owns_claim(active)
    assert queue.list_delegated()[0].claim_token == remote.claim_token
    assert queue.list_failed()[0]["id"] == "failed"
    assert queue.stats()["total"] == 3


@pytest.mark.parametrize("kind", ["head", "part", "version"])
def test_edit_without_another_enqueue_retries_latest_content(keeper, kind, monkeypatch):
    from keep.document_store import PartInfo
    from tests.test_data_export import _make_doc

    store = keeper._document_store
    queue = keeper._pending_queue
    coll = keeper._resolve_doc_collection()
    key = {"head": "note", "part": "note@p1", "version": "note@v1"}[kind]
    meta = {"head": {}, "part": {"part_num": 1}, "version": {"version": 1}}[kind]
    store.import_batch(coll, [_make_doc(
        "note", "head",
        versions=[{"version": 1, "summary": "version", "created_at": "2026-01-01"}],
        parts=[{"part_num": 1, "summary": "part", "created_at": "2026-01-01"}],
    )])
    queue.enqueue(key, coll, kind, task_type="reindex", metadata={"base_id": "note", **meta})
    provider = keeper._embedding_provider
    original = provider.embed_batch

    def edit(texts, **kw):
        if kind == "part":
            store.upsert_single_part(coll, "note", PartInfo(1, "edited", {}, "2026-01-02"))
        elif kind == "version":
            store.replace_version_content(coll, "note", 1, "edited", {})
        else:
            store.upsert(coll, "note", "edited", {})
        return original(texts, **kw)

    monkeypatch.setattr(provider, "embed_batch", edit)
    assert keeper.process_pending()["failed"] == 0
    assert queue.count() == 1
    assert keeper._store.get(keeper._resolve_chroma_collection(), key) is None
    monkeypatch.setattr(provider, "embed_batch", original)
    assert keeper.process_pending()["processed"] == 1
    assert keeper._store.get(keeper._resolve_chroma_collection(), key).summary == "edited"
    assert queue.count() == 0


def test_shutdown_releases_unstarted_claims(keeper):
    queue = keeper._pending_queue
    queue.enqueue("note", "default", "one", task_type="reindex")
    keeper.process_pending(shutdown_check=lambda: True)
    assert queue.count() == 1
    assert queue.stats()["max_attempts"] == 0


def test_retry_dead_letters_in_both_queues(keeper):
    queue = keeper._get_work_queue()
    pending = keeper._pending_queue
    job = queue.enqueue("task", {"id": "example"})
    queue._conn.execute("UPDATE continue_work SET max_attempts = 1")
    queue.claim("test")
    queue.fail(job, "test", "interrupted")
    pending.enqueue("note", "default", "embedding", task_type="reindex")
    item, = pending.dequeue()
    pending.abandon(item.id, item.collection, item.task_type, claim_token=item.claim_token)
    assert keeper.retry_pending() == (1, 1)
    assert queue.claim("test")[0].work_id == job
    assert pending.dequeue()[0].id == "note"
