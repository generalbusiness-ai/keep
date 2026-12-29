"""Backup, restore and interrupted I/O, exercised through public paths."""

import json
import sqlite3
from contextlib import closing

import httpx
import pytest
from typer.testing import CliRunner

from keep import cli_app
from keep.api import Keeper
from keep.config import ProviderConfig, StoreConfig
from keep.remote import RemoteKeeper
from tests.test_data_export import _make_doc


def payload(*notes):
    return {"format": "keep-export", "version": 3, "documents": list(notes)}


def read_ids(root):
    """Observe committed notes independently of the API and the vector cache."""
    file = root / "documents.db"
    if not file.exists():
        return []
    with closing(sqlite3.connect(file)) as db:
        return [row[0] for row in db.execute("SELECT id FROM documents WHERE id NOT LIKE '.%' ORDER BY id")]


@pytest.mark.parametrize("bad", ["tag", "timestamp", "missing_document_array"])
def test_failed_replace_preserves_existing_notes(settings, bad):
    note = _make_doc("bad", "malformed")
    incoming = payload(_make_doc("valid", "would be inserted first"), note)
    if bad == "tag":
        note["tags"] = {"bad!key": "x"}
    elif bad == "timestamp":
        del note["created_at"]
    else:
        del incoming["documents"]
    with closing(Keeper(store_path=settings, defer_startup_maintenance=True)) as kp:
        kp.import_data(payload(_make_doc("prior", "earlier")))
        assert read_ids(settings) == ["prior"]
        rejected = False
        try:
            kp.import_data(incoming, mode="replace")
        except (ValueError, KeyError, TypeError):
            rejected = True
    assert (rejected, read_ids(settings)) == (True, ["prior"])


def test_long_history_export_includes_every_version(keeper):
    versions = [{"version": n, "summary": str(n), "created_at": "2026-12-01"} for n in range(1, 10002)]
    keeper._document_store.import_batch(
        keeper._resolve_doc_collection(), [_make_doc("journal", "current", versions=versions)]
    )
    data = keeper.export_data(include_system=False)
    exported = data["documents"][0]["versions"]
    assert data["store_info"]["version_count"] == 10001
    assert (len(exported), min(v["version"] for v in exported)) == (10001, 1)


HEADER = {
    "format": "keep-export",
    "version": 3,
    "exported_at": "2026-01-02",
    "store_info": {"document_count": 2, "version_count": 0, "part_count": 0},
}


def test_interrupted_export_preserves_last_good_file(tmp_path, monkeypatch):
    output = tmp_path / "backup.json"
    previous = json.dumps(payload(_make_doc("prior", "last good backup")))
    output.write_text(previous)

    class InterruptedSource:
        closed = False

        def export_iter(self, **options):
            yield HEADER
            yield _make_doc("first", "only the first of two")
            raise OSError("simulated interrupted export")

        def close(self):
            self.closed = True

    source = InterruptedSource()
    monkeypatch.setattr(cli_app, "_get_export_host", lambda: source)
    result = CliRunner().invoke(cli_app.app, ["data", "export", str(output)], catch_exceptions=True)
    assert result.exit_code != 0
    assert (output.read_text() == previous, source.closed) == (True, True)


class Chunked(httpx.SyncByteStream):
    """Force real streaming behavior, unlike a preloaded httpx response."""

    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        for row in self.rows:
            yield (json.dumps(row) + "\n").encode()


def remote_export(path, content_type, rows):
    cfg = StoreConfig(path=path, embedding=None, summarization=ProviderConfig("passthrough"))
    with closing(RemoteKeeper("https://unused.invalid", "", config=cfg)) as remote:
        remote._client.close()
        remote._client = httpx.Client(
            base_url="https://unused.invalid",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"Content-Type": content_type},
                    stream=Chunked(rows),
                )
            ),
        )
        return remote.export_data()


def test_streamed_json_fallback_loads_body(tmp_path):
    notes = [_make_doc("one", "1"), _make_doc("two", "2")]
    data = remote_export(tmp_path, "application/json", [{**HEADER, "documents": notes}])
    assert data["documents"] == notes


def test_complete_ndjson_loads_both_notes(tmp_path):
    notes = [_make_doc("one", "1"), _make_doc("two", "2")]
    data = remote_export(tmp_path, "application/x-ndjson", [HEADER, *notes])
    assert data["documents"] == notes


def test_short_ndjson_is_rejected(tmp_path):
    with pytest.raises((ValueError, RuntimeError, httpx.StreamError)):
        remote_export(tmp_path, "application/x-ndjson", [HEADER, _make_doc("one", "1")])


@pytest.mark.parametrize("error", [
    "duplicate", "equivalent_ids", "part_as_head", "bad_date", "bad_id", "duplicate_version", "negative_part",
    "count", "version_count", "part_count", "missing_summary",
])
def test_bad_backup_cannot_replace_notes(keeper, error):
    doc = _make_doc("new", "incoming")
    incoming = payload(doc)
    if error == "duplicate":
        incoming["documents"].append(doc.copy())
    elif error == "equivalent_ids":
        doc["id"] = "caf\u00e9"
        incoming["documents"].append(dict(doc, id="cafe\u0301"))
    elif error == "part_as_head":
        doc["id"] = "parent@P{1}"
    elif error == "bad_date":
        doc["updated_at"] = "yesterday"
    elif error == "bad_id":
        doc["id"] = " "
    elif error == "duplicate_version":
        doc["versions"] = [{"version": 1, "summary": "", "created_at": "2026-01-01"}] * 2
    elif error == "negative_part":
        doc["parts"] = [{"part_num": -1, "summary": "", "created_at": "2026-01-01"}]
    elif error == "missing_summary":
        del doc["summary"]
    else:
        incoming["store_info"] = {"document_count" if error == "count" else error: 3}
    keeper.put("keep this", id="prior")
    before = keeper.export_data(include_system=False)
    with pytest.raises(ValueError):
        keeper.import_data(incoming, mode="replace")
    assert keeper.export_data(include_system=False)["documents"] == before["documents"]
    assert keeper._store.get(keeper._resolve_chroma_collection(), "prior").summary == "keep this"


def test_insert_failure_rolls_back_deletion_history_and_outbox(keeper):
    keeper.put("first", id="prior")
    keeper.put("second", id="prior")
    db = keeper._document_store
    db._conn.execute("""
        CREATE TEMP TRIGGER fail_insert BEFORE INSERT ON documents WHEN new.id = 'fail'
        BEGIN SELECT RAISE(ABORT, 'injected failure'); END
    """)
    before = keeper.export_data()
    depth = db.sync_outbox_depth()
    queue = keeper._pending_queue.list_pending()
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        keeper.import_data(payload(_make_doc("ok", "first"), _make_doc("fail", "next")), mode="replace")
    assert keeper.export_data()["documents"] == before["documents"]
    assert db.sync_outbox_depth() == depth
    assert keeper._pending_queue.list_pending() == queue
    assert db.pending_restore("default") is None


def test_restore_recovers_interrupted_indexing(settings, monkeypatch):
    with closing(Keeper(settings, defer_startup_maintenance=True)) as kp:
        kp.import_data(payload(_make_doc("old", "prior")))
        kp._get_work_queue().enqueue("obsolete", {"id": "old"})

        def interrupt(_):
            raise OSError("queue offline")

        monkeypatch.setattr(kp._pending_queue, "enqueue_batch", interrupt)
        with pytest.raises(RuntimeError, match="Notes were replaced"):
            kp.import_data(payload(_make_doc("new", "restored")), mode="replace")
        assert kp._document_store.pending_restore("default")
        assert read_ids(settings) == ["new"]
        # This work was queued after the commit and must survive recovery.
        kp._pending_queue.enqueue("latest", "default", "post-restore")

    with closing(Keeper(settings, defer_startup_maintenance=True)) as reopened:
        assert reopened._document_store.pending_restore("default") is None
        queued = {row["work_id"] for row in reopened._pending_queue.list_pending()}
        assert {"new", "latest"} <= queued
        assert "old" not in queued
        assert reopened._get_work_queue().count() == 0


def test_export_snapshot_is_independent_of_later_writes(keeper):
    keeper.put("initial", id="one")
    rows = keeper.export_iter(include_system=False)
    assert next(rows)["store_info"]["document_count"] == 1
    keeper.put("revised", id="one")
    keeper.put("new", id="two")
    assert [(n["id"], n["summary"]) for n in rows] == [("one", "initial")]
    assert keeper.get("one").summary == "revised"


def test_round_trip_preserves_hashes_versions_parts_and_labels(keeper):
    doc = _make_doc("one", "current", tags={"topic": ["blue", "red"]}, versions=[
        {"version": 4, "summary": "former", "tags": {}, "created_at": "2026-01-01"},
    ], parts=[{"part_num": 1, "summary": "a part", "tags": {}, "created_at": "2026-01-02"}])
    doc.update(content_hash="short", content_hash_full="full")
    keeper.import_data(payload(doc))
    backup = keeper.export_data(include_system=False)
    assert backup["documents"][0]["content_hash_full"] == "full"
    keeper.import_data(payload(), mode="replace")
    assert keeper.export_data(include_system=False)["documents"] == []
    assert keeper.import_data(backup, mode="replace")["queued"] == 3
    assert keeper.export_data(include_system=False)["documents"] == backup["documents"]


def test_export_queries_grow_by_batch(keeper, monkeypatch):
    db = keeper._document_store
    db.import_batch("default", [_make_doc(str(i), "test") for i in range(401)])
    statements = []
    open_conn = db._open_connection

    def traced_open():
        conn = open_conn()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(db, "_open_connection", traced_open)
    assert len(keeper.export_data(include_system=False)["documents"]) == 401
    reads = [s for s in statements if s.lstrip().upper().startswith(("SELECT", "WITH"))]
    assert len(reads) <= 8  # one count, one note cursor, two queries per batch


@pytest.mark.parametrize("target", ["file", "stdout"])
def test_cli_rejects_clean_but_short_stream(tmp_path, monkeypatch, target):
    class ShortStream:
        def export_iter(self, **options):
            yield HEADER
            yield _make_doc("one", "not enough")

        def close(self):
            pass

    monkeypatch.setattr(cli_app, "_get_export_host", ShortStream)
    output = tmp_path / "notes.json"
    output.write_text("previous")
    result = CliRunner().invoke(
        cli_app.app, ["data", "export", str(output) if target == "file" else "-"],
    )
    assert result.exit_code == 1
    assert "Incomplete export" in result.stderr
    assert output.read_text() == "previous"
    assert not list(tmp_path.glob(".keep-export-*"))


def test_cli_checks_invalid_replacement_after_confirmation(settings, tmp_path):
    with closing(Keeper(settings, defer_startup_maintenance=True)) as kp:
        kp.import_data(payload(_make_doc("prior", "keep")))
    path = tmp_path / "backup.json"
    path.write_text(json.dumps(payload(_make_doc("bad", "error", tags={"bad!key": "x"}))))
    result = CliRunner().invoke(cli_app.app, ["data", "import", str(path), "-m", "replace"], input="y\n")
    assert result.exit_code == 1
    assert "bad!key" in result.stderr
    assert read_ids(settings) == ["prior"]


def test_merge_normalizes_ids_before_checking_existing_notes(keeper):
    keeper.put("existing", id="caf\u00e9")
    stats = keeper.import_data(payload(_make_doc("cafe\u0301", "from backup")), mode="merge")
    assert stats["skipped"] == 1
    assert stats["imported"] == 0
    assert keeper.get("caf\u00e9").summary == "existing"


def test_cli_confirms_and_reports_exact_counts_for_one_note(settings, tmp_path):
    """Verify the counts a person sees before and after replacing their store."""
    with closing(Keeper(settings, defer_startup_maintenance=True)) as kp:
        kp.import_data(payload(_make_doc("prior", "keep until confirmed")))
    incoming = payload(_make_doc("one", "current", versions=[
        {"version": 2, "summary": "previous", "created_at": "2026-01-01"},
    ]))
    path = tmp_path / "backup.json"
    path.write_text(json.dumps(incoming))
    runner = CliRunner()
    args = ["data", "import", str(path), "--mode", "replace"]
    declined = runner.invoke(cli_app.app, args, input="n\n")
    assert declined.exit_code == 0 and read_ids(settings) == ["prior"]
    assert "import 1 note from" in declined.stdout
    confirmed = runner.invoke(cli_app.app, args, input="y\n")
    assert confirmed.exit_code == 0 and read_ids(settings) == ["one"]
    assert "Imported 1 note (1 version, 0 parts)" in confirmed.stderr
    exported = runner.invoke(cli_app.app, ["data", "export", str(path)])
    assert exported.exit_code == 0
    assert "Exported 1 note (1 version, 0 parts)" in exported.stderr
    note, = json.loads(path.read_text())["documents"]
    assert (note["summary"], note["versions"][0]["summary"]) == ("current", "previous")


def test_replace_without_system_notes_keeps_live_daemon_and_links(keeper, settings, cli):
    """The CLI opens its own store. The daemon must work before any restart."""
    keeper.put("old value", id="old")
    keeper.put("original", id="quote", tags={"speaker": "Alice"})
    keeper.put("revision", id="quote", tags={"speaker": "Bob"})
    backup = keeper.export_data(include_system=False)
    assert not any(note["id"].startswith(".") for note in backup["documents"])
    with closing(Keeper(settings, defer_startup_maintenance=True)) as writer:
        stats = writer.import_data(backup, mode="replace")
        assert stats["imported"] == len(backup["documents"])
        assert not any(
            row["work_id"].startswith(".state/") for row in writer._pending_queue.list_pending()
        )
    result = cli("--json", "get", "quote")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["item"]["summary"] == "revision"
    db = keeper._document_store
    assert db.get_inverse_edges("default", "Bob")[0][:2] == ("said", "quote")
    assert db.get_inverse_version_edges("default", "Alice")[0][:2] == ("said", "quote")
    result = cli("del", "quote")
    assert result.exit_code == 0 and keeper.get("quote").summary == "original", result.output
    result = cli("del", "--permanent", "old")
    assert result.exit_code == 0 and keeper.get("old") is None, result.output


def test_replace_refreshes_tag_definitions_in_live_daemon(keeper, settings, cli):
    """A cached miss in the daemon must not hide an imported relationship."""
    keeper.put("before", id="old", tags={"reviewer": "Alice"})
    assert not keeper._get_tagdoc_tags("reviewer", "default")
    system = [d for d in keeper.export_data()["documents"] if d["id"].startswith(".")]
    incoming = payload(
        *system,
        _make_doc(".tag/reviewer", "Reviewer", tags={"_inverse": "reviewed"}),
        _make_doc("Alice", "Reader"),
    )
    with closing(Keeper(settings, defer_startup_maintenance=True)) as writer:
        writer.import_data(incoming, mode="replace")
    result = cli("put", "after", "--id", "new", "-t", "reviewer=Alice")
    assert result.exit_code == 0, result.output
    assert keeper._document_store.find_by_inverse_edge("default", "reviewed", "new") == ["Alice"]


def test_upgrading_other_bundled_notes_preserves_edited_prompt(keeper):
    """A package change elsewhere must not reset an unchanged prompt override."""
    note_id = ".prompt/agent/reflect"
    original = keeper.get(note_id)
    keeper.put("My own reflection instructions", id=note_id)
    assert keeper.get(note_id).summary != original.summary
    assert keeper.get(note_id).tags.get("bundled_hash") == original.tags["bundled_hash"]
    keeper._config.system_docs_hash = "previous-release"
    keeper._migrate_system_documents()
    assert keeper.get(note_id).summary == "My own reflection instructions"
    assert keeper.list_versions(note_id)[0].summary == original.summary


def test_restore_custom_prompt_on_fresh_store_preserves_body(settings):
    """Older exports may have no hash linking an override to its original base."""
    note_id = ".prompt/agent/reflect"
    backup = payload(_make_doc(note_id, "Read this before reflecting", tags={"context": "prompt"}))
    with closing(Keeper(settings, defer_startup_maintenance=True)) as kp:
        stats = kp.import_data(backup, mode="replace")
        assert stats["queued"] == 0
        assert kp.get(note_id).summary == "Read this before reflecting"
    with closing(Keeper(settings, defer_startup_maintenance=True)) as reopened:
        reopened.ensure_sysdocs()
        assert reopened.get(note_id).summary == "Read this before reflecting"


def test_live_search_reloads_stopwords_after_restore(keeper, settings):
    """An open FTS reader must honor a restored .stop note on the next search."""
    assert "keepfixture" not in keeper._document_store.get_stopwords()
    with closing(Keeper(settings, defer_startup_maintenance=True)) as writer:
        writer.import_data(payload(_make_doc(".stop", "keepfixture")), mode="replace")
    assert "keepfixture" in keeper._document_store.get_stopwords()


@pytest.mark.parametrize("pairs", [
    [("author", "works"), ("works", "editor")],
    [("author", "works"), ("editor", "works")],
    [("author", "said")],  # The bundled definition links "said" to "speaker".
])
def test_conflicting_inverse_definitions_fail_before_replacement(keeper, pairs):
    keeper.put("earlier", id="prior")
    incoming = payload(*[
        _make_doc(f".tag/{key}", "Relationship", tags={"_inverse": inverse})
        for key, inverse in pairs
    ])
    with pytest.raises(ValueError, match="Inverse conflict"):
        keeper.import_data(incoming, mode="replace")
    assert keeper.get("prior").summary == "earlier"
    assert keeper._document_store.pending_restore("default") is None


def test_cli_backups_do_not_start_background_reconciliation(settings, tmp_path, monkeypatch):
    """A second CLI process should leave index maintenance to the daemon."""
    calls = []
    monkeypatch.setattr(Keeper, "_check_store_consistency", lambda *a, **kw: calls.append("scan"))
    path = tmp_path / "notes.json"
    path.write_text(json.dumps(payload(_make_doc("one", "note"))))
    runner = CliRunner()
    result = runner.invoke(cli_app.app, ["data", "import", str(path)])
    assert result.exit_code == 0, result.output
    result = runner.invoke(cli_app.app, ["data", "export", str(path)])
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text())["documents"][0]["id"] == "one"
    assert calls == []
