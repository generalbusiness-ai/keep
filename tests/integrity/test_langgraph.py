"""LangGraph behavior against the actual queue, document store and vector store."""

import pytest

from keep.langchain import KeepStore


@pytest.fixture
def graph(keeper):
    return KeepStore(keeper=keeper, namespace_keys=["group", "project"])


def test_graph_namespaces_and_compound_keys_stay_distinct(graph):
    graph.put(("team",), "project/fact", {"content": "compound key"})
    graph.put(("team", "project"), "fact", {"content": "nested namespace"})
    assert graph.get(("team",), "project/fact").value["content"] == "compound key"
    assert graph.get(("team", "project"), "fact").value["content"] == "nested namespace"


def test_graph_pagination_respects_offset(graph):
    for key in ["a", "b", "c"]:
        graph.put(("projects",), key, {"content": key})
    pages = [graph.search(("projects",), limit=1, offset=i) for i in range(3)]
    assert sorted(result.key for page in pages for result in page) == ["a", "b", "c"]


def test_graph_index_false_stores_content_without_embedding(keeper, graph):
    graph.put(("test",), "no-index", {"content": "skip search"}, index=False)
    assert graph.get(("test",), "no-index").value["content"] == "skip search"
    vec = keeper._resolve_chroma_collection()
    assert keeper._store.get(vec, "test/no-index") is None


def test_opt_out_removes_vectors_and_survives_maintenance(keeper, graph):
    address = ("test",)
    key = "flip"
    vec = keeper._resolve_chroma_collection()
    note = "test/flip"
    for body in ["first", "second"]:
        graph.put(address, key, {"content": body})
    assert keeper._store.get(vec, note)
    assert keeper._store.get(vec, note + "@v1")
    keeper.enqueue_reindex()
    graph.put(address, key, {"content": "second"}, index=False)
    assert keeper.get(note).tags["_no_index"] == "true"
    assert keeper.process_pending(limit=100)["failed"] == 0
    assert not keeper._pending_queue.count()
    assert keeper.enqueue_reindex()["enqueued"] == 0
    assert keeper.reconcile(fix=True)["missing_from_index"] == 0
    assert not keeper._store.get(vec, note)
    assert not keeper._store.get(vec, note + "@v1")
    assert not graph.search(address, query="second")
    assert graph.search(address)[0].key == key
    graph.put(address, key, {"content": "second"}, index=True)
    assert keeper._store.get(vec, note)
    assert "_no_index" not in keeper.get(note).tags


def test_legacy_compound_key_keeps_its_history(keeper, graph):
    keeper._upsert(
        "team/project/fact", "original", tags={"group": "team"},
        system_tags={"_source": "langchain"},
    )
    assert graph.get(("team", "project"), "fact") is None
    graph.put(("team", "project"), "fact", {"content": "other"})
    assert graph.get(("team",), "project/fact").value["content"] == "original"
    graph.put(("team",), "project/fact", {"content": "updated"})
    assert keeper.get("team/project/fact").summary == "updated"
    assert keeper.list_versions("team/project/fact")[0].summary == "original"
    graph.delete(("team",), "project/fact")
    assert graph.get(("team", "project"), "fact").value["content"] == "other"


def test_ambiguous_legacy_key_requires_explicit_identity(keeper):
    store = KeepStore(keeper=keeper, namespace_keys=["group"])
    keeper._upsert(
        "team/project/fact", "original", tags={"group": "team"},
        system_tags={"_source": "langchain"},
    )
    with pytest.raises(ValueError, match="Ambiguous legacy"):
        store.put(("team", "project"), "fact", {"content": "second"})
    assert keeper.get("team/project/fact").summary == "original"
    store.identify_legacy_key(("team",), "project/fact")
    assert store.get(("team",), "project/fact").value["content"] == "original"
    assert store.get(("team", "project"), "fact") is None
    assert store.list_namespaces() == [("team",)]


def test_full_address_and_user_scope_survive_filtering(keeper):
    alice = KeepStore(keeper=keeper, namespace_keys=["group"], user_id="alice")
    bob = KeepStore(keeper=keeper, namespace_keys=["group"], user_id="bob")
    ns = ("company", "a/b", "東京")
    for store, body in [(alice, "first"), (bob, "second")]:
        for key in ["a/b", "a%2Fb", "x@v2"]:
            store.put(ns, key, {"content": body})
    assert alice.get(ns, "a/b").value["content"] == "first"
    assert bob.get(ns, "a/b").value["content"] == "second"
    assert [s.namespace for s in alice.search(ns)] == [ns, ns, ns]
    assert {s.key for s in bob.search(ns)} == {"a/b", "a%2Fb", "x@v2"}
    bob.put(("other",), "only", {"content": "other"})
    assert alice.list_namespaces() == [ns]
    assert bob.list_namespaces() == [ns, ("other",)]
    assert not alice.search(("company", "different"))


def test_regular_note_is_never_replaced_by_graph(keeper, graph):
    keeper.put("regular", id="project/code", tags={"group": "project"})
    assert graph.get(("project",), "code") is None
    graph.put(("project",), "code", {"content": "managed"})
    assert graph.get(("project",), "code").value["content"] == "managed"
    assert [r.value["content"] for r in graph.search(("project",))] == ["managed"]
    graph.delete(("project",), "code")
    assert keeper.get("project/code").summary == "regular"


def test_semantic_pagination_and_replacement(graph):
    for key in ["a", "b", "c"]:
        graph.put(("q",), key, {"content": f"coffee {key}", "type": "bean"})
    pages = [graph.search(("q",), query="coffee", limit=1, offset=i) for i in range(3)]
    assert sorted(result.key for page in pages for result in page) == ["a", "b", "c"]
    graph.put(("q",), "a", {"content": "coffee a", "score": 2})
    graph.put(("q",), "a", {"content": "coffee a", "score": 3})
    assert graph.get(("q",), "a").value == {"content": "coffee a", "score": 3}
    assert {r.key for r in graph.search(("q",), filter={"type": "bean"})} == {"b", "c"}


def test_selected_fields_do_not_replace_original_text(graph):
    value = {"content": "original", "other": "for search", "group": "data"}
    graph.put(("notes",), "a", value, index=["other"])
    assert graph.get(("notes",), "a").value == value
    assert graph.search(("notes",))[0].value == value


def test_no_embedding_requested_for_excluded_content(graph, keeper, monkeypatch):
    provider = keeper._embedding_provider

    def disallow(*args, **kwargs):
        pytest.fail("index=False must skip embedding")

    monkeypatch.setattr(provider, "embed", disallow)
    monkeypatch.setattr(provider, "embed_batch", disallow)
    graph.put(("none",), "note", {"content": "first"}, index=False)
    graph.put(("none",), "note", {"content": "second"}, index=False)
    assert graph.get(("none",), "note").value == {"content": "second"}
    assert keeper.enqueue_reindex()["enqueued"] == 0
    assert keeper.reconcile(fix=True)["fixed"] == 0
