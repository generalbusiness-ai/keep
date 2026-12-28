"""Tests for where a store's notes are saved.

The store and the config directory are resolved separately (see "Store path
resolution" in docs/KEEP-CONFIG.md). These tests open real local databases,
because the bug they guard against was the storage factory and the Keeper
disagreeing about the directory: logs went to one place and notes to another.
"""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from keep.api import Keeper
from keep.config import load_config
from keep.const import DOCUMENTS_DB, MISPLACED_NOTES_FILE, PENDING_SUMMARIES_DB, PLANNER_STATS_DB
from keep.paths import find_misplaced_notes
from tests.conftest import _write_test_store_config


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """Separate home, config, and store directories, with no store settings."""
    root = tmp_path.resolve()
    home = root / "home"
    paths = {
        "home": home,
        "default": home / ".keep",
        "conf": root / "conf",
        "store": root / "store",
        "other": root / "other",
    }
    for path in paths.values():
        path.mkdir(parents=True)
    # find_config_dir() walks up from cwd to home, so isolate both.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(home)
    monkeypatch.delenv("KEEP_CONFIG")
    monkeypatch.delenv("KEEP_STORE_PATH")
    # Detached daemons are not needed here, and would outlive their directories.
    monkeypatch.setattr(Keeper, "_spawn_processor", lambda self: False)
    return paths


def _write_config(directory: Path, store_path: Path | None = None) -> None:
    """Write a test keep.toml, optionally with an explicit store.path."""
    _write_test_store_config(directory)
    if store_path is not None:
        toml = directory / "keep.toml"
        toml.write_text(toml.read_text().replace("[store]", f'[store]\npath = "{store_path}"', 1))


def _open(store_path: Path | None = None) -> Keeper:
    return Keeper(store_path=store_path, defer_startup_maintenance=True)


def _dirs_with_notes(dirs: dict[str, Path]) -> set[str]:
    return {name for name, path in dirs.items() if (path / DOCUMENTS_DB).exists()}


# (config directory, store.path in its keep.toml, --store, KEEP_STORE_PATH) -> store
PRECEDENCE = [
    pytest.param("conf", None, None, None, "conf", id="config-dir-is-the-store"),
    pytest.param("conf", "other", None, None, "other", id="store.path"),
    pytest.param("conf", None, None, "store", "store", id="env"),
    pytest.param("conf", "other", None, "store", "store", id="env-beats-store.path"),
    pytest.param("conf", None, "store", None, "store", id="explicit"),
    pytest.param("conf", "other", "store", None, "store", id="explicit-beats-store.path"),
    pytest.param("conf", None, "store", "other", "store", id="explicit-beats-env"),
    pytest.param("default", None, None, "store", "store", id="default-config-env"),
    pytest.param("default", "other", None, None, "other", id="default-config-store.path"),
    pytest.param("store", "other", "store", None, "store", id="explicit-beats-its-own-store.path"),
]


@pytest.mark.parametrize("config, toml_path, explicit, env, expected", PRECEDENCE)
def test_everything_is_saved_in_the_resolved_store(
    dirs, monkeypatch, config, toml_path, explicit, env, expected,
):
    """All of a store's databases go in the one directory the docs promise."""
    _write_config(dirs[config], dirs[toml_path] if toml_path else None)
    if config == "conf":
        monkeypatch.setenv("KEEP_CONFIG", str(dirs["conf"]))
    if env:
        monkeypatch.setenv("KEEP_STORE_PATH", str(dirs[env]))

    _open(dirs[explicit] if explicit else None).close()

    assert _dirs_with_notes(dirs) == {expected}
    for name in (PENDING_SUMMARIES_DB, PLANNER_STATS_DB, "chroma"):
        assert (dirs[expected] / name).exists(), name
    # A fresh store must not be mistaken for one an older version split.
    assert not list(dirs["home"].parent.rglob(MISPLACED_NOTES_FILE))


def test_stores_sharing_a_config_do_not_share_notes(dirs, monkeypatch):
    """One KEEP_CONFIG can serve several stores without mixing their notes."""
    _write_config(dirs["conf"])
    monkeypatch.setenv("KEEP_CONFIG", str(dirs["conf"]))

    first = _open(dirs["store"])
    try:
        first.put("Only in the first store.", id="note:first")
    finally:
        first.close()

    second = _open(dirs["other"])
    try:
        assert second.get("note:first") is None
    finally:
        second.close()

    reopened = _open(dirs["store"])
    try:
        assert reopened.get("note:first") is not None
    finally:
        reopened.close()
    assert _dirs_with_notes(dirs) == {"store", "other"}


def test_explicit_store_is_not_written_to_the_shared_config(dirs, monkeypatch):
    """--store applies to one command; saving config must not make it stick."""
    _write_config(dirs["conf"], dirs["other"])
    monkeypatch.setenv("KEEP_CONFIG", str(dirs["conf"]))

    kp = _open(dirs["store"])
    try:
        kp._mark_chroma_tag_markers_verified()  # any call that saves the config
    finally:
        kp.close()

    saved = load_config(dirs["conf"])
    assert saved.chroma_tag_markers_verified
    assert saved.path == dirs["other"]


def test_cli_settings_come_from_the_config_the_store_uses(dirs, monkeypatch):
    """With KEEP_CONFIG set, --store changes the store but not the settings."""
    from keep.cli_app import app

    _write_config(dirs["conf"])
    toml = dirs["conf"] / "keep.toml"
    toml.write_text(toml.read_text().replace("[store]", "[store]\nmax_inline_length = 10", 1))
    monkeypatch.setenv("KEEP_CONFIG", str(dirs["conf"]))

    result = CliRunner().invoke(app, ["--store", str(dirs["store"]), "put", "more than ten characters"])

    assert result.exit_code != 0
    assert "max 10" in result.output
    assert not (dirs["store"] / "keep.toml").exists()


@pytest.fixture
def hosted():
    """A stand-in hosted service that records who sent what, and refuses it."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            requests.append((self.headers.get("Authorization"), body.decode()))
            reply = json.dumps({"detail": "refused by test"}).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        do_GET = do_POST

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", requests
    server.shutdown()
    server.server_close()


# (is KEEP_CONFIG set, directories with a [remote] section, KEEP_LOCAL_ONLY) -> account
ROUTING = [
    pytest.param(True, ["conf"], False, "conf", id="config-account-applies-to-named-store"),
    pytest.param(True, ["store"], False, None, id="store-account-ignored-when-config-is-set"),
    pytest.param(True, ["conf", "store"], False, "conf", id="config-account-beats-store-account"),
    pytest.param(False, ["store"], False, "store", id="store-account-without-KEEP_CONFIG"),
    pytest.param(True, ["conf"], True, None, id="local-only-beats-any-account"),
]


@pytest.mark.parametrize("config_set, accounts, local_only, expected", ROUTING)
def test_where_a_note_for_a_named_store_is_sent(
    dirs, monkeypatch, hosted, config_set, accounts, local_only, expected,
):
    """The CLI and MCP server agree on which account, if any, gets a note."""
    from keep import cli_app, mcp

    url, requests = hosted
    for name in ("conf", "store"):
        _write_config(dirs[name])
        if name in accounts:
            with open(dirs[name] / "keep.toml", "a") as f:
                f.write(f'\n[remote]\napi_url = "{url}"\napi_key = "key-of-{name}"\n')
    if config_set:
        monkeypatch.setenv("KEEP_CONFIG", str(dirs["conf"]))
    if not local_only:
        monkeypatch.delenv("KEEP_LOCAL_ONLY")
    local = []

    def local_daemon(store):
        local.append(store)
        raise SystemExit(3)

    monkeypatch.setattr(cli_app, "_daemon_get_port", local_daemon)

    CliRunner().invoke(cli_app.app, ["--store", str(dirs["store"]), "put", "a private note"])

    # `keep --store PATH mcp` hands the store to the server this way.
    monkeypatch.setenv("KEEP_STORE_PATH", str(dirs["store"]))
    mcp_remote, _ = mcp._load_remote_config()

    if expected is None:
        assert requests == []
        assert local
        assert mcp_remote is None
    else:
        assert {auth for auth, _ in requests} == {f"Bearer key-of-{expected}"}
        assert "a private note" in requests[0][1]
        assert local == []
        assert mcp_remote.api_key == f"key-of-{expected}"


class TestMisplacedNotes:
    """Stores that 0.163.8 or earlier split across two directories."""

    @pytest.fixture
    def split(self, dirs, monkeypatch):
        """Recreate the old layout: notes in conf, everything else in store."""
        _write_config(dirs["conf"])
        monkeypatch.setenv("KEEP_CONFIG", str(dirs["conf"]))
        kp = _open()
        try:
            kp.put("Saved by an older version.", id="note:old")
        finally:
            kp.close()
        (dirs["store"] / PLANNER_STATS_DB).touch()
        return dirs

    def test_warns_and_leaves_the_notes_alone(self, split, caplog):
        """Opening a split store reports the other directory, and copies nothing."""
        with caplog.at_level(logging.WARNING, logger="keep.paths"):
            kp = _open(split["store"])
        try:
            assert kp.get("note:old") is None
        finally:
            kp.close()

        assert str(split["conf"]) in caplog.text
        assert "keep doctor" in caplog.text
        original = _open()
        try:
            assert original.get("note:old") is not None
        finally:
            original.close()

    def test_warning_lasts_until_dismissed(self, split, caplog):
        """The first open creates a database here, which must not end the warning."""
        for _ in range(2):
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="keep.paths"):
                _open(split["store"]).close()
            assert str(split["conf"]) in caplog.text

        (split["store"] / MISPLACED_NOTES_FILE).unlink()
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="keep.paths"):
            _open(split["store"]).close()
        assert caplog.text == ""

    @pytest.mark.parametrize("opened_first", [False, True])
    def test_doctor_explains_how_to_recover(self, split, monkeypatch, opened_first):
        """Doctor names both directories, before and after the store is opened."""
        from keep.cli_app import app

        # Doctor can probe Ollama and download models. Keep it off the network.
        monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:1")
        monkeypatch.setattr("keep.config._ollama_has_model", lambda *a, **k: True)
        if opened_first:
            _open(split["store"]).close()

        result = CliRunner().invoke(app, ["--store", str(split["store"]), "doctor"], terminal_width=200)

        assert "Misplaced notes" in result.output
        assert f"--store {split['conf']} data export" in result.output
        assert f"--store {split['store']} data import" in result.output
        assert "KEEP_LOCAL_ONLY" not in result.output
        # Doctor reads the config that the store really uses.
        assert not (split["store"] / "keep.toml").exists()

    def test_doctor_recovery_stays_local_with_a_hosted_account(self, split, monkeypatch, hosted):
        """Doctor offers a local copy, so its commands must not upload notes."""
        from keep.cli_app import app

        url, _ = hosted
        with open(split["conf"] / "keep.toml", "a") as f:
            f.write(f'\n[remote]\napi_url = "{url}"\napi_key = "key"\n')
        monkeypatch.delenv("KEEP_LOCAL_ONLY")
        monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:1")
        monkeypatch.setattr("keep.config._ollama_has_model", lambda *a, **k: True)

        result = CliRunner().invoke(app, ["--store", str(split["store"]), "doctor"], terminal_width=200)

        assert f"KEEP_LOCAL_ONLY=1 keep --store {split['conf']} data export" in result.output
        assert f"KEEP_LOCAL_ONLY=1 keep --store {split['store']} data import" in result.output
        assert url in result.output

    def test_doctor_does_not_start_a_daemon(self, split, monkeypatch):
        """Doctor's temporary store must not leave a daemon behind it."""
        from keep.cli_app import app

        started = []
        monkeypatch.setattr(Keeper, "_spawn_processor", lambda self: started.append(self._store_path))
        monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:1")
        monkeypatch.setattr("keep.config._ollama_has_model", lambda *a, **k: True)

        result = CliRunner().invoke(app, ["--store", str(split["store"]), "doctor"])

        assert "Round-trip" in result.output
        assert [path for path in started if "keep_doctor_" in str(path)] == []

    def test_not_reported_without_evidence_of_a_split(self, dirs):
        """A new store beside an existing one is normal, not a split."""
        (dirs["conf"] / DOCUMENTS_DB).touch()
        assert find_misplaced_notes(dirs["store"], dirs["conf"]) is None

        # Both directories already hold notes: they are two separate stores.
        (dirs["store"] / PLANNER_STATS_DB).touch()
        (dirs["store"] / DOCUMENTS_DB).touch()
        assert find_misplaced_notes(dirs["store"], dirs["conf"]) is None
