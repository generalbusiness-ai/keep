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


def test_removing_unversioned_note_clears_part_vectors(keeper, cli):
    keeper.put("one", id="single")
    keeper._append_incremental_parts("single", "default", [{"summary": "detail"}])
    vec = keeper._resolve_chroma_collection()
    assert keeper._store.get(vec, "single@p1")
    assert cli("del", "single").exit_code == 0
    assert keeper._store.get(vec, "single@p1") is None
    assert keeper.get("single@P{1}") is None


def test_part_cleanup_preserves_email_like_history(keeper):
    note_id = "sam@project.example"
    for body in ("first", "second", "third"):
        keeper.put(body, id=note_id)
    assert keeper.revert(note_id).summary == "second"
    vec = keeper._resolve_chroma_collection()
    assert keeper._store.get(vec, f"{note_id}@v1").summary == "first"


@pytest.mark.parametrize("has_history", [False, True])
def test_concurrent_edit_cannot_be_erased_by_undo(keeper, monkeypatch, has_history):
    if has_history:
        keeper.put("oldest", id="editing")
    keeper.put("first", id="editing")
    original = keeper._document_store.max_version
    injected = False

    def concurrent_put(collection, note_id):
        nonlocal injected
        observed = original(collection, note_id)
        if not injected and note_id == "editing":
            injected = True
            keeper.put("newer", id=note_id)
        return observed

    monkeypatch.setattr(keeper._document_store, "max_version", concurrent_put)
    with pytest.raises(ValueError, match="changed"):
        keeper.revert("editing")
    assert keeper.get("editing").summary == "newer"
    assert keeper.get_version("editing", 1).summary == "first"
    assert keeper._store.get(keeper._resolve_chroma_collection(), "editing").summary == "newer"


@pytest.mark.parametrize("options, retained", [
    ({}, 0), ({"delete_versions": True}, 0), ({"delete_versions": False}, 2),
])
def test_delete_state_matches_api_default_and_explicit_choice(keeper, options, retained):
    seed_versions(keeper)
    result = keeper.run_flow("delete", params={"id": "entry", **options})
    assert result.bindings["result"] == {"deleted": "entry"}
    assert keeper.get("entry") is None
    assert len(keeper.list_versions("entry")) == retained


@pytest.mark.parametrize("flag", ["false", 0, None])
def test_delete_state_rejects_ambiguous_history_flag(keeper, flag):
    seed_versions(keeper)
    result = keeper.run_flow("delete", params={"id": "entry", "delete_versions": flag})
    assert "error" in result.bindings["result"]
    assert keeper.get("entry").summary == "three"
    assert len(keeper.list_versions("entry")) == 2


def test_task_actions_report_the_actual_history_change(keeper):
    from keep.actions import get_action
    from keep.task_workflows import _KeeperActionContext

    seed_versions(keeper)
    context = _KeeperActionContext(keeper, collection="default")
    result = get_action("undo").run({"id": "entry"}, context)
    assert result["reverted"] and keeper.get("entry").summary == "two"
    assert get_action("delete").run({"id": "entry"}, context) == {"deleted": "entry"}
    assert not keeper.list_versions("entry")
    assert get_action("delete").run({"id": "entry"}, context) == {"deleted": False}


def test_part_replacement_only_deletes_exact_parent(keeper):
    from keep.task_workflows import _apply_mutations

    for note_id in ("a", "app"):
        keeper.put("main", id=note_id)
        keeper._append_incremental_parts(note_id, "default", [{"summary": note_id}])
    _apply_mutations(keeper, "default", {"mutations": [{"op": "delete_prefix", "prefix": "app@p"}]})
    assert keeper.get_part("a", 1).summary == "a"
    assert keeper.get_part("app", 1) is None
    vec = keeper._resolve_chroma_collection()
    assert keeper._store.get(vec, "a@p1").summary == "a"
    assert keeper._store.get(vec, "app@p1") is None


def test_part_cache_follows_incremental_and_background_analysis(keeper):
    from keep.task_workflows import _apply_mutations

    note_id = "sam@project.example"
    keeper.put("main", id=note_id)
    params = {"prefix": f"{note_id}@p"}
    cache = keeper._context_cache
    cache.store("find", params, {"results": []})
    keeper._append_incremental_parts(note_id, "default", [{"summary": "first"}])
    assert cache.check("find", params, None) is None
    for change in [
        {"op": "put_item", "id": f"{note_id}@p2", "summary": "second"},
        {"op": "delete_prefix", "prefix": f"{note_id}@p"},
    ]:
        cache.store("find", params, {"results": [{"id": f"{note_id}@p1"}]})
        _apply_mutations(keeper, "default", {"mutations": [change]})
        assert cache.check("find", params, None) is None
