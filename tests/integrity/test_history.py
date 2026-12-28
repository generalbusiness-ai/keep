"""Test version commands through the daemon and check persisted indexes."""

import json

import pytest

from keep import cli_app


def seed_versions(kp):
    for value in ("one", "two", "three"):
        kp.put(value, id="entry")
    assert len(kp.list_versions("entry")) == 2


def test_del_restores_the_previous_version(cli, keeper):
    seed_versions(keeper)
    result = cli("del", "entry")
    assert result.exit_code == 0, result.output
    head = keeper.get("entry")
    archived = [v.summary for v in keeper.list_versions("entry")]
    assert (head and head.summary, archived) == ("two", ["one"])


def test_del_specific_version_is_not_a_successful_noop(cli, keeper):
    seed_versions(keeper)
    result = cli("del", "entry@V{1}")
    assert result.exit_code == 0, result.output
    assert keeper.get("entry").summary == "three"
    assert [v.summary for v in keeper.list_versions("entry")] == ["one"]


def test_del_missing_reports_absence(cli):
    result = cli("del", "does-not-exist")
    assert result.exit_code != 0, result.output


def test_signed_selector_matches_negative_version_option(cli, keeper):
    seed_versions(keeper)
    expected = cli("--json", "get", "entry", "-V", "-1")
    assert expected.exit_code == 0 and json.loads(expected.stdout)["item"]["summary"] == "one"
    actual = cli("--json", "get", "entry@V{-1}")
    assert actual.exit_code == 0, actual.stderr
    assert json.loads(actual.stdout)["item"]["summary"] == "one"


def test_move_to_self_preserves_exported_note(cli, keeper):
    seed_versions(keeper)
    before = keeper.export_data(include_system=False)["documents"]
    assert cli("move", "entry", "--source", "entry").exit_code != 0
    after = keeper.export_data(include_system=False)["documents"]
    # Verify the canonical export rather than a potentially cached read.
    assert [(n["id"], n["summary"], len(n["versions"])) for n in after] == [
        (n["id"], n["summary"], len(n["versions"])) for n in before
    ]


def test_missing_move_source_fails_cli(cli):
    result = cli("move", "new", "--source", "absent")
    assert result.exit_code != 0, result.output


def test_revert_restores_the_speakers_links(keeper):
    keeper.put("first", id="source", tags={"speaker": "Alice"})
    keeper.put("second", id="source", tags={"speaker": "Bob"})
    assert keeper.revert("source").tags["speaker"] == "Alice"

    def said(name):
        ctx = keeper.get_context(name, include_similar=False, include_meta=False)
        return [ref.source_id for ref in ctx.edges.get("said", [])]

    assert (said("Alice"), said("Bob")) == (["source"], [])


def test_moving_the_tip_promotes_the_remaining_source_in_search(keeper):
    keeper.put("first", id="source")
    keeper.put("second", id="source")
    keeper.move("dest", source_id="source", only_current=True)
    assert keeper.get("source").summary == "first"
    vec = keeper._resolve_chroma_collection()
    current = keeper._store.get(vec, "source")
    assert current is not None and current.summary == "first"
    assert keeper._store.get(vec, "dest").summary == "second"
    assert keeper._store.get(vec, "source@v1") is None


def test_delete_permanent_is_explicit_and_checks_absence(keeper, cli):
    seed_versions(keeper)
    assert cli("del", "--permanent", "entry@V{1}").exit_code != 0
    assert len(keeper.list_versions("entry")) == 2
    assert cli("del", "--permanent", "entry").exit_code == 0
    assert keeper.get("entry") is None and not keeper.list_versions("entry")
    assert cli("del", "--permanent", "entry").exit_code != 0


def test_unsupported_undo_never_retries_as_delete(keeper, cli, monkeypatch):
    calls = []

    def unsupported(method, port, path, body=None):
        calls.append((method, path))
        return 400, {"error": "Unknown state undo"}

    monkeypatch.setattr(cli_app, "_daemon_request", unsupported)
    assert cli("del", "entry").exit_code == 1
    assert calls == [("POST", "/v1/flow")]


def test_move_transfers_links_and_promotes_source(keeper):
    keeper.put("first", id="source", tags={"speaker": "Alice"})
    keeper.put("second", id="source", tags={"speaker": "Bob"})
    keeper.put("third", id="dest", tags={"speaker": "Carol"})
    keeper.move("dest", source_id="source", only_current=True)
    for name, wanted in (("Alice", ["source"]), ("Bob", ["dest"]), ("Carol", [])):
        ctx = keeper.get_context(name, include_similar=False, include_meta=False)
        assert [ref.source_id for ref in ctx.edges.get("said", [])] == wanted
    assert keeper.get("dest").summary == "second"
    assert [v.summary for v in keeper.list_versions("dest")] == ["third"]


def test_datastore_rejects_move_to_self(keeper):
    seed_versions(keeper)
    with pytest.raises(ValueError, match="different"):
        keeper._document_store.extract_versions(keeper._resolve_doc_collection(), "entry", "entry")
    assert len(keeper.list_versions("entry")) == 2


def test_version_selectors_fail_closed_and_signed_delete_removes_oldest(keeper, cli):
    seed_versions(keeper)
    for ref in ("entry@V{0}", "entry@V{4}", "entry@V{x}"):
        assert cli("del", ref).exit_code != 0
    assert cli("del", "entry@V{-1}").exit_code == 0
    assert keeper.get("entry").summary == "three"
    assert [v.summary for v in keeper.list_versions("entry")] == ["two"]


def test_unversioned_note_can_be_deleted_once(keeper, cli):
    keeper.put("single", id="example")
    assert cli("del", "example").exit_code == 0
    assert keeper.get("example") is None
    assert keeper.delete("example") is False


def test_missing_source_embedding_is_rebuilt_after_move(keeper):
    seed_versions(keeper)
    vec = keeper._resolve_chroma_collection()
    keeper._store.delete_entries(vec, ["entry", "entry@v2"])
    keeper.move("saved", source_id="entry", only_current=True)
    assert keeper.pending_count() >= 2
    keeper.process_pending(limit=20)
    assert keeper._store.get(vec, "saved").summary == "three"
    assert keeper._store.get(vec, "entry").summary == "two"
