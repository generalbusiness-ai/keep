"""Exercise real daemon registrations, independent cursors, and restart recovery."""

from pathlib import Path

import pytest

from keep import cli_app, markdown_mirrors
from keep.markdown_mirrors import load_markdown_mirrors, poll_markdown_mirrors


def test_second_mirror_preserves_pending_first_mirror_edit(cli, keeper, tmp_path, monkeypatch):
    port = cli_app._daemon_get_port()

    def sync(folder):
        code, body = cli_app._daemon_request(
            "POST",
            port,
            "/v1/admin/markdown-export",
            {"root": str(tmp_path / folder), "sync": True, "interval": "PT1S"},
        )
        assert code == 200, body

    keeper.put("before edit", id="plain")
    sync("first")
    first = tmp_path / "first" / "plain.md"
    assert "before edit" in first.read_text()
    keeper.put("after edit", id="plain")
    sync("second")
    assert "after edit" in (tmp_path / "second" / "plain.md").read_text()
    # Skip the debounce wait without fabricating a pending change.
    monkeypatch.setattr(
        markdown_mirrors.MarkdownMirrorEntry, "is_due", lambda entry, now: entry.enabled and bool(entry.pending_since)
    )
    stats = poll_markdown_mirrors(keeper)
    assert stats["errors"] == 0
    assert "after edit" in first.read_text(), stats


def test_relative_sync_path_is_resolved_by_caller(cli, keeper, tmp_path):
    """Run the CLI in another process so the working directories differ."""
    import os
    import subprocess
    import sys

    caller = tmp_path / "client"
    caller.mkdir()
    keeper.put("before edit", id="plain")
    # Pin discovery to the existing loopback server as in the parent fixture.
    script = """
import sys
from keep import cli_app, daemon_client
from keep.api import Keeper
Keeper._spawn_processor = lambda *a, **kw: False
port = int(sys.argv.pop(1))
daemon_client._load_token(force=True)
daemon_client.get_port = cli_app._daemon_get_port = lambda *a, **kw: port
cli_app.main()
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(cli_app.__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, "-c", script, str(cli_app._daemon_get_port()), "data", "export", "vault", "--sync"],
        cwd=caller,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert proc.returncode == 0, proc.stderr
    assert (caller / "vault" / "plain.md").exists()
    assert [Path(entry.root) for entry in load_markdown_mirrors(keeper)] == [caller / "vault"]


def _register(keeper, root, *, interval="PT1H"):
    cursor = markdown_mirrors.baseline_cursor(keeper)
    markdown_mirrors.run_markdown_export_once(keeper, root, include_system=False, allow_existing=True)
    return markdown_mirrors.add_markdown_mirror(keeper, root, completed_cursor=cursor, interval=interval)


def _due(monkeypatch):
    monkeypatch.setattr(
        markdown_mirrors.MarkdownMirrorEntry, "is_due",
        lambda entry, now: entry.enabled and bool(entry.pending_since),
    )


@pytest.mark.parametrize("poll_during_export", [False, True])
def test_edit_during_cli_baseline_is_replayed(cli, keeper, tmp_path, monkeypatch, poll_during_export):
    keeper.put("before", id="sample")
    root = tmp_path / "vault"
    export = markdown_mirrors.run_markdown_export_once

    def change_during_export(*args, **kwargs):
        result = export(*args, **kwargs)
        keeper.put("edited during export", id="sample")
        if poll_during_export:
            poll_markdown_mirrors(keeper)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(markdown_mirrors, "run_markdown_export_once", change_during_export)
        result = cli("data", "export", str(root), "--sync")
    assert result.exit_code == 0, result.stderr
    assert "before" in (root / "sample.md").read_text()
    _due(monkeypatch)
    assert poll_markdown_mirrors(keeper)["exported"] == 1
    assert "edited during export" in (root / "sample.md").read_text()


def test_failed_registry_write_leaves_outbox_for_retry(keeper, tmp_path, monkeypatch):
    keeper.put("before", id="example")
    root = tmp_path / "mirror"
    _register(keeper, root)
    keeper.put("new body", id="example")
    store = keeper._document_store
    events = store.list_sync_outbox_since()
    assert events

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(markdown_mirrors, "save_markdown_mirrors", fail_write)
        with pytest.raises(OSError, match="disk full"):
            poll_markdown_mirrors(keeper)
    assert store.list_sync_outbox_since() == events
    assert poll_markdown_mirrors(keeper)["exported"] == 0
    assert store.sync_outbox_depth() == 0
    assert load_markdown_mirrors(keeper)[0].pending_since
    _due(monkeypatch)
    assert poll_markdown_mirrors(keeper)["exported"] == 1
    assert "new body" in (root / "example.md").read_text()


def test_replayed_rows_keep_durable_plan_after_ack_failure(keeper, tmp_path, monkeypatch):
    keeper.put("before", id="example")
    root = tmp_path / "mirror"
    _register(keeper, root)
    keeper.put("after", id="example")
    store = keeper._document_store

    def interrupted(ids):
        assert load_markdown_mirrors(keeper)[0].pending_since
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(store, "complete_sync_outbox", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            poll_markdown_mirrors(keeper)

    def fail_replan(*args, **kwargs):
        pytest.fail("Already scheduled rows must not be planned twice")

    monkeypatch.setattr(markdown_mirrors, "_plan_markdown_mirror_update", fail_replan)
    _due(monkeypatch)
    assert poll_markdown_mirrors(keeper)["exported"] == 1
    assert poll_markdown_mirrors(keeper)["exported"] == 0
    assert "after" in (root / "example.md").read_text()
    assert store.sync_outbox_depth() == 0


def test_change_feed_reports_fully_compacted_window(keeper):
    start = markdown_mirrors.baseline_cursor(keeper)
    keeper.put("edit", id="example")
    end = markdown_mirrors.baseline_cursor(keeper)
    assert int(end) > int(start)
    markdown_mirrors.clear_sync_outbox(keeper)
    assert markdown_mirrors.baseline_cursor(keeper) == end
    assert keeper.export_changes(cursor=start)["compacted"]
    assert not keeper.export_changes(cursor=end)["compacted"]


def test_new_mirror_during_poll_keeps_both_registrations(keeper, tmp_path, monkeypatch):
    keeper.put("before", id="example")
    first = tmp_path / "first"
    second = tmp_path / "second"
    _register(keeper, first)
    keeper.put("after", id="example")
    plan = markdown_mirrors._plan_markdown_mirror_update

    def register_while_planning(*args):
        _register(keeper, second)
        return plan(*args)

    with monkeypatch.context() as patch:
        patch.setattr(markdown_mirrors, "_plan_markdown_mirror_update", register_while_planning)
        poll_markdown_mirrors(keeper)
    assert [e.root for e in load_markdown_mirrors(keeper)] == [str(first), str(second)]
    _due(monkeypatch)
    assert poll_markdown_mirrors(keeper)["exported"] == 1
    for root in (first, second):
        assert "after" in (root / "example.md").read_text()
