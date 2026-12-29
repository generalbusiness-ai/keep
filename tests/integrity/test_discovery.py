"""Verify that the daemon uses the store selected by each client."""

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from keep import cli_app, console_support, daemon_client, paths
from keep.api import Keeper
from tests.conftest import MockEmbeddingProvider, _write_test_store_config


pytestmark = pytest.mark.usefixtures("local_project")


def read_ids(root):
    """Observe committed notes independently of the API and the vector cache."""
    file = root / "documents.db"
    if not file.exists():
        return []
    with closing(sqlite3.connect(file)) as db:
        return [row[0] for row in db.execute("SELECT id FROM documents WHERE id NOT LIKE '.%' ORDER BY id")]


def test_daemon_can_find_project_store(tmp_path, monkeypatch):
    """Let the CLI choose its directory and verify where the write lands."""
    home = tmp_path / ".keep"
    project = tmp_path / "project"
    local = project / ".keep"
    for directory in (home, local):
        directory.mkdir(parents=True)
        _write_test_store_config(directory)
    nested = project / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    monkeypatch.setattr(console_support, "DAEMON_PORT", 0)
    assert paths.get_config_dir() == local
    runner = CliRunner()
    info = runner.invoke(cli_app.app, ["--json", "config"], catch_exceptions=False)
    assert info.exit_code == 0 and Path(json.loads(info.stdout)["store"]) == local
    hosts = []

    def start_in_process(selected):
        # Test the real daemon discovery path without launching a detached process.
        assert selected in (home, local)
        kp = Keeper(store_path=selected)
        kp._embedding_provider = MockEmbeddingProvider()
        kp.ensure_sysdocs()
        try:
            server, port, token = console_support._start_daemon_query_server(
                kp, logging.getLogger(__name__), bind_host="127.0.0.1"
            )
        except Exception:
            kp.close()
            raise
        hosts.append((kp, server, port, token))

    monkeypatch.setattr(daemon_client, "start_daemon", start_in_process)
    try:
        put = runner.invoke(cli_app.app, ["put", "project note", "--id", "local"], catch_exceptions=False)
        assert put.exit_code == 0, put.output
    finally:
        for kp, server, port, token in hosts:
            server.stop()
            kp.close()
            port.unlink(missing_ok=True)
            token.unlink(missing_ok=True)
    assert (read_ids(local), read_ids(home)) == (["local"], [])


def test_response_timeout_never_repeats_a_committed_move(keeper, monkeypatch):
    """Fault at the HTTP boundary after each real flow completes."""
    keeper.put("original", id="now")
    keeper.put("next", id="now")
    calls = []

    class LostReply:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path, data, headers):
            outcome = keeper.run_flow(**json.loads(data))
            calls.append(outcome.status)

        def getresponse(self):
            raise TimeoutError("simulated reply lost after commit")

        def close(self):
            pass

    monkeypatch.setattr(daemon_client.http.client, "HTTPConnection", LostReply)
    monkeypatch.setattr(daemon_client, "get_port", lambda *a, **kw: 20001)
    with pytest.raises(TimeoutError):
        daemon_client.http_request_with_discovery_retry(
            "POST",
            20001,
            "/v1/flow",
            {"state": "move", "params": {"name": "archive", "source": "now"}},
        )
    assert (len(calls), keeper.get("archive").summary) == (1, "next")


def test_env_store_config_agrees_across_entry_points(tmp_path, monkeypatch):
    """All clients should use the named store when only KEEP_STORE_PATH is set."""
    from keep import mcp

    default = tmp_path / ".keep"
    target = tmp_path / "alternate"
    for directory in (default, target):
        directory.mkdir()
        _write_test_store_config(directory)
    monkeypatch.setenv("KEEP_STORE_PATH", str(target))
    result = CliRunner().invoke(cli_app.app, ["--json", "config"])
    assert result.exit_code == 0, result.stderr
    cli_dir = Path(json.loads(result.stdout)["file"]).parent
    with closing(Keeper(defer_startup_maintenance=True)) as kp:
        dirs = (kp.config.config_dir, cli_dir, mcp._resolve_config_dir())
    assert dirs[1:] == (target, target)
    assert dirs == (target, target, target)


def test_project_with_redirected_data_inherits_config(tmp_path, monkeypatch):
    """Resolving store.path must not cause the child to use a new configuration."""
    directory = tmp_path / ".keep"
    target = tmp_path / "data"
    directory.mkdir()
    (directory / "keep.toml").write_text(f'[store]\npath = "{target}"\n')
    captured = {}

    def launch(cmd, **kwargs):
        captured["store"] = cmd[-1]
        captured["config"] = kwargs["env"]["KEEP_CONFIG"]
        # Publish the normal discovery files without detaching a worker.
        (target / daemon_client.DAEMON_PORT_FILE).write_text("1234")

    monkeypatch.setattr(daemon_client.subprocess, "Popen", launch)
    monkeypatch.setattr(daemon_client, "check_health", lambda port: True)
    assert daemon_client.get_port() == 1234
    assert captured == {"store": str(target), "config": str(directory)}
