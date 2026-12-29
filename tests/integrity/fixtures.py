"""End-to-end checks on local SQLite, Chroma and daemon transports."""

import logging
from contextlib import closing

import pytest
from typer.testing import CliRunner

from keep import cli_app, console_support, daemon_client
from keep.api import Keeper
from tests.conftest import MockEmbeddingProvider, _write_test_store_config


@pytest.fixture
def local_project(tmp_path, monkeypatch):
    """Exercise project discovery inside the per-test sandbox."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for key in ("KEEP_CONFIG", "KEEP_STORE_PATH", "KEEP_DAEMON_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(Keeper, "_spawn_processor", lambda *a, **kw: False)
    monkeypatch.setattr(cli_app, "_global_store", None)
    monkeypatch.setattr(daemon_client, "_auth_token", "")
    monkeypatch.setattr(daemon_client, "_auth_token_store", "")


@pytest.fixture
def settings(tmp_path, monkeypatch, local_project):
    path = tmp_path / "settings"
    path.mkdir()
    _write_test_store_config(path)
    monkeypatch.setenv("KEEP_CONFIG", str(path))
    return path


@pytest.fixture
def keeper(settings, monkeypatch):
    """Real SQLite and Chroma, deterministic embeddings, manual queue processing."""
    monkeypatch.setenv("KEEP_STORE_PATH", str(settings))
    with closing(Keeper(store_path=settings)) as kp:
        # Workers release providers between batches. Return the same local
        # test double on subsequent loads as well as on the first call.
        provider = MockEmbeddingProvider()
        kp._embedding_provider = provider
        monkeypatch.setattr(kp, "_get_embedding_provider", lambda: provider)
        kp.ensure_sysdocs()
        kp._pending_queue.clear()
        yield kp


@pytest.fixture
def cli(keeper, monkeypatch):
    """Use an ephemeral loopback HTTP server. Never spawn a separate daemon."""
    monkeypatch.setattr(console_support, "DAEMON_PORT", 0)
    server, port_path, token_path = console_support._start_daemon_query_server(
        keeper, logging.getLogger(__name__), bind_host="127.0.0.1"
    )
    try:
        port = int(port_path.read_text())
        daemon_client._load_token(force=True)
        monkeypatch.setattr(cli_app, "_daemon_get_port", lambda *a, **kw: port)
        monkeypatch.setattr(daemon_client, "get_port", lambda *a, **kw: port)
        runner = CliRunner()

        def run(*args):
            return runner.invoke(cli_app.app, list(args), catch_exceptions=False)

        yield run
    finally:
        server.stop()
        port_path.unlink(missing_ok=True)
        token_path.unlink(missing_ok=True)
