"""Tests for tag-driven edges (_inverse on tagdocs).

Edge lifecycle:
- A tagdoc `.tag/KEY` with `_inverse: VERB` makes KEY an edge-tag
- When doc-X has `KEY: target_id`, an edge row is created
- `get target_id` shows inverse edges under the VERB heading
- Auto-vivification: targets that don't exist are created as empty docs
- Deleting source/target cleans up edges
- Changing _inverse triggers backfill/cleanup
"""

import pytest
from pathlib import Path

from keep.api import Keeper
from keep.document_store import DocumentStore
from keep.types import EdgeRef, note_display_name


# ---------------------------------------------------------------------------
# note_display_name helper
# ---------------------------------------------------------------------------


class TestNoteDisplayName:
    def test_prefers_last_name_over_title_and_summary(self):
        assert note_display_name(
            {"name": ["Alice", "Alice Smith"], "title": "Engineer"},
            "Longer summary",
        ) == "Alice Smith"

    def test_falls_back_to_last_title(self):
        assert note_display_name(
            {"title": ["Old Title", "Project Plan"]},
            "Summary",
        ) == "Project Plan"

    def test_falls_back_to_summary(self):
        assert note_display_name({}, "Summary text") == "Summary text"

    def test_collapses_newlines_and_truncates(self):
        result = note_display_name({}, "line one\nline two\nline three", max_len=12)
        assert result == "line one…"


# ---------------------------------------------------------------------------
# DocumentStore edge CRUD (real SQLite)
# ---------------------------------------------------------------------------

class TestDocumentStoreEdges:
    """Edge table CRUD on a real SQLite database."""

    @pytest.fixture
    def store(self, tmp_path):
        db_path = tmp_path / "documents.db"
        with DocumentStore(db_path) as s:
            yield s

    def test_upsert_and_get_inverse_edges(self, store):
        store.upsert_edge("default", "conv1@v5", "speaker", "nate", "said", "2025-01-01T00:00:00")
        store.upsert_edge("default", "conv1@v12", "speaker", "nate", "said", "2025-01-02T00:00:00")

        edges = store.get_inverse_edges("default", "nate")
        assert len(edges) == 2
        # Ordered by (inverse, created DESC)
        assert edges[0] == ("said", "conv1@v12", "2025-01-02T00:00:00")
        assert edges[1] == ("said", "conv1@v5", "2025-01-01T00:00:00")

    def test_upsert_edge_keeps_multiple_targets_per_predicate(self, store):
        store.upsert_edge("default", "doc1", "speaker", "alice", "said", "2025-01-01T00:00:00")
        store.upsert_edge("default", "doc1", "speaker", "bob", "said", "2025-01-02T00:00:00")

        # PK includes target_id — both edges coexist.
        edges_alice = store.get_inverse_edges("default", "alice")
        edges_bob = store.get_inverse_edges("default", "bob")
        assert len(edges_alice) == 1
        assert len(edges_bob) == 1

    def test_delete_edges_for_source(self, store):
        store.upsert_edge("default", "doc1", "speaker", "nate", "said", "2025-01-01T00:00:00")
        store.upsert_edge("default", "doc1", "topic", "ai", "discussed_in", "2025-01-01T00:00:00")
        assert store.delete_edges_for_source("default", "doc1") == 2
        assert store.get_inverse_edges("default", "nate") == []

    def test_delete_edges_for_target(self, store):
        store.upsert_edge("default", "doc1", "speaker", "nate", "said", "2025-01-01T00:00:00")
        store.upsert_edge("default", "doc2", "speaker", "nate", "said", "2025-01-02T00:00:00")
        assert store.delete_edges_for_target("default", "nate") == 2
        assert store.get_inverse_edges("default", "nate") == []

    def test_delete_edges_for_predicate(self, store):
        store.upsert_edge("default", "doc1", "speaker", "nate", "said", "2025-01-01T00:00:00")
        store.upsert_edge("default", "doc2", "speaker", "bob", "said", "2025-01-02T00:00:00")
        assert store.delete_edges_for_predicate("default", "speaker") == 2

    def test_backfill_lifecycle(self, store):
        # Not found initially
        assert store.get_backfill_status("default", "speaker") is None

        # Create pending backfill
        store.upsert_backfill("default", "speaker", "said")
        assert store.get_backfill_status("default", "speaker") is None  # completed is NULL

        # Mark complete
        store.upsert_backfill("default", "speaker", "said", completed="2025-01-01T00:00:00")
        assert store.get_backfill_status("default", "speaker") == "2025-01-01T00:00:00"

        # Delete
        store.delete_backfill("default", "speaker")
        assert store.get_backfill_status("default", "speaker") is None

    def test_no_edges_returns_empty(self, store):
        assert store.get_inverse_edges("default", "nonexistent") == []

    def test_cross_collection_isolation(self, store):
        store.upsert_edge("coll_a", "doc1", "speaker", "nate", "said", "2025-01-01T00:00:00")
        assert store.get_inverse_edges("coll_b", "nate") == []
        assert len(store.get_inverse_edges("coll_a", "nate")) == 1

    def test_find_by_inverse_edge(self, store):
        """find_by_inverse_edge returns target IDs for a given inverse + source."""
        store.upsert_edge("default", "survey", "cites", "paper-a", "cited_by", "2025-01-01")
        store.upsert_edge("default", "survey", "cites", "paper-b", "cited_by", "2025-01-01")
        store.upsert_edge("default", "other", "cites", "paper-a", "cited_by", "2025-01-02")

        # cited_by survey → papers that survey cites
        targets = store.find_by_inverse_edge("default", "cited_by", "survey")
        assert set(targets) == {"paper-a", "paper-b"}

        # cited_by other → only paper-a
        targets = store.find_by_inverse_edge("default", "cited_by", "other")
        assert targets == ["paper-a"]

    def test_find_by_inverse_edge_empty(self, store):
        """No matching edges returns empty list."""
        targets = store.find_by_inverse_edge("default", "cited_by", "nonexistent")
        assert targets == []


# ---------------------------------------------------------------------------
# Integration: Keeper edge processing with mocks
# ---------------------------------------------------------------------------

class TestEdgeIntegration:
    """End-to-end edge creation/deletion through Keeper."""

    @pytest.fixture
    def kp(self, mock_providers, tmp_path):
        return Keeper(store_path=tmp_path)

    def _create_tagdoc(self, kp, key, inverse):
        """Create a .tag/KEY tagdoc with _inverse.

        Uses direct document_store write (like system_docs.py) because
        _inverse is a system tag that gets filtered by put().
        """
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()
        tags = {
            "_inverse": inverse,
            "_created": now,
            "_updated": now,
            "_source": "inline",
            "category": "system",
        }
        kp._document_store.upsert(
            collection=doc_coll,
            id=f".tag/{key}",
            summary=f"Tag: {key}",
            tags=tags,
        )

    def test_edge_created_on_put(self, kp):
        """Tag with _inverse tagdoc → edge in table → get target shows inverse."""
        self._create_tagdoc(kp, "speaker", "said")

        kp.put(content="Nate said hello", id="conv1", summary="Greeting",
               tags={"speaker": "nate"})

        ctx = kp.get_context("nate")
        assert ctx is not None
        assert "said" in ctx.edges
        assert len(ctx.edges["said"]) == 1
        assert ctx.edges["said"][0].source_id == "conv1"

    def test_bundled_cites_tagdoc_creates_cited_by_edges(self, kp):
        """The bundled .tag/cites tagdoc wires cites ↔ cited_by edges.

        Regression lock-in for the new system doc: writing a ``cites``
        tag on a source should produce a ``cited_by`` inverse on the
        target, with alias-driven name seeding intact.
        """
        # Trigger system doc migration so .tag/cites is loaded.
        kp.put("migration trigger", id="_cites-test-trigger")
        kp.delete("_cites-test-trigger")

        kp.put(
            content="Survey paper body",
            id="https://arxiv.org/abs/2403.04782",
            summary="Temporal KG Survey",
            tags={
                "cites": "[[https://arxiv.org/abs/2201.08236|TKG Survey 2022]]",
            },
        )

        target = kp.get("https://arxiv.org/abs/2201.08236")
        assert target is not None
        assert target.tags.get("_source") == "auto-vivify"
        name = target.tags.get("name")
        assert name == "TKG Survey 2022" or "TKG Survey 2022" in (name or [])

        ctx = kp.get_context("https://arxiv.org/abs/2201.08236")
        assert "cited_by" in ctx.edges
        assert any(
            e.source_id == "https://arxiv.org/abs/2403.04782"
            for e in ctx.edges["cited_by"]
        )

    def test_bundled_frame_tagdoc_creates_frames_inverse(self, kp):
        """The bundled .tag/frame tagdoc wires frame ↔ frames edges."""
        kp.put("migration trigger", id="_frame-test-trigger")
        kp.delete("_frame-test-trigger")

        kp.put(
            content="Investigate why the daemon is not restarting.",
            id="restart-debug",
            summary="Restart investigation",
            tags={"frame": "debugging?"},
        )

        target = kp.get("debugging?")
        assert target is not None
        assert target.tags.get("_source") == "auto-vivify"

        ctx = kp.get_context("debugging?")
        assert "frames" in ctx.edges
        assert any(edge.source_id == "restart-debug" for edge in ctx.edges["frames"])

    def test_tag_adds_frame_edge_via_flow_tag_path(self, kp):
        """Tagging a note later should normalize edge values and create edges."""
        kp.put("migration trigger", id="_frame-tag-trigger")
        kp.delete("_frame-tag-trigger")

        kp.put("Investigate restart behavior.", id="restart-debug", summary="Restart behavior")
        kp.tag("restart-debug", tags={"frame": "[[repair?|Repair frame]]"})

        target = kp.get("repair?")
        assert target is not None
        name_values = target.tags.get("name")
        assert name_values == "Repair frame" or "Repair frame" in (name_values or [])

        ctx = kp.get_context("repair?")
        assert "frames" in ctx.edges
        assert any(edge.source_id == "restart-debug" for edge in ctx.edges["frames"])

    def test_edge_target_uri_value_is_normalized(self, kp):
        """Edge target values that are HTTP URIs use canonical ID normalization."""
        self._create_tagdoc(kp, "speaker", "said")

        raw_target = "HTTPS://Example.COM:443/a/../b/%41?q=1"
        canonical_target = "https://example.com/b/A?q=1"
        kp.put(content="URI target edge", id="conv1", summary="Edge to URI",
               tags={"speaker": raw_target})

        # Target doc is auto-vivified under canonical URI ID.
        assert kp.get(canonical_target) is not None

        # Inverse edge lookup uses canonical target ID.
        ctx = kp.get_context(canonical_target)
        assert "said" in ctx.edges
        assert len(ctx.edges["said"]) == 1
        assert ctx.edges["said"][0].source_id == "conv1"

    def test_edge_target_unicode_nfc_is_normalized(self, kp):
        """Edge target values normalize to the same NFC canonical form as IDs."""
        self._create_tagdoc(kp, "speaker", "said")

        raw_target = "Cafe\u0301"  # decomposed
        canonical_target = "Café"   # composed NFC
        kp.put(content="Unicode target edge", id="conv2", summary="Edge to unicode",
               tags={"speaker": raw_target})

        assert kp.get(canonical_target) is not None
        ctx = kp.get_context(canonical_target)
        assert "said" in ctx.edges
        assert len(ctx.edges["said"]) == 1
        assert ctx.edges["said"][0].source_id == "conv2"

    def test_auto_vivification(self, kp):
        """Target that doesn't exist is created as empty doc."""
        self._create_tagdoc(kp, "speaker", "said")

        # "nate" doesn't exist yet
        assert kp.get("nate") is None

        kp.put(content="Nate said hello", id="conv1", summary="Greeting",
               tags={"speaker": "nate"})

        # Now "nate" should exist (auto-vivified)
        item = kp.get("nate")
        assert item is not None
        assert item.tags.get("_source") == "auto-vivify"

    def test_labeled_edge_ref_sets_name_on_auto_vivified_target(self, kp):
        self._create_tagdoc(kp, "speaker", "said")

        kp.put(
            content="Message",
            id="conv-labeled",
            summary="Greeting",
            tags={"speaker": "[[contact:telegram:42|Alice]]"},
        )

        item = kp.get("contact:telegram:42")
        assert item is not None
        assert item.tags.get("_source") == "auto-vivify"
        assert item.tags.get("name") == "Alice"

    def test_labeled_edge_ref_updates_existing_auto_vivified_target(self, kp):
        self._create_tagdoc(kp, "speaker", "said")

        kp.put(
            content="First message",
            id="conv-first",
            summary="Greeting",
            tags={"speaker": "contact:telegram:42"},
        )
        kp.put(
            content="Second message",
            id="conv-second",
            summary="Follow-up",
            tags={"speaker": "[[contact:telegram:42|Alice]]"},
        )

        item = kp.get("contact:telegram:42")
        assert item is not None
        assert item.tags.get("name") == "Alice"

    def test_labeled_edge_ref_deduplicates_labels_across_predicates_in_one_pass(self, kp):
        self._create_tagdoc(kp, "speaker", "said")
        self._create_tagdoc(kp, "author", "authored")

        kp.put(
            content="Message",
            id="conv-multi-label",
            summary="Greeting",
            tags={
                "speaker": "[[contact:telegram:42|Alice]]",
                "author": "[[contact:telegram:42|Ali]]",
            },
        )

        item = kp.get("contact:telegram:42")
        assert item is not None
        names = item.tags.get("name")
        assert sorted(names) == ["Ali", "Alice"]

    def test_markdown_link_edge_value_is_normalized_to_canonical_ref(self, kp):
        """`[Title](URL)` on an edge tag stores as `[[URL|Title]]` and routes correctly.

        Mirrors the bug observed in the wild where an agent wrote raw
        markdown link syntax into an edge tag and the literal string
        became the edge target ID.
        """
        self._create_tagdoc(kp, "cites", "cited_by")

        kp.put(
            content="A paper that cites another",
            id="paper-A",
            summary="Citing paper",
            tags={"cites": "[Example Paper](https://example.com/paper)"},
        )

        # The stored tag value should be the canonical labeled-ref form,
        # not the literal markdown blob.
        stored = kp.get("paper-A")
        assert stored is not None
        cites_values = stored.tags.get("cites")
        if isinstance(cites_values, list):
            assert "[[https://example.com/paper|Example Paper]]" in cites_values
        else:
            assert cites_values == "[[https://example.com/paper|Example Paper]]"

        # The edge target is the URL (not the markdown blob).
        target = kp.get("https://example.com/paper")
        assert target is not None
        assert target.tags.get("_source") == "auto-vivify"
        # And the alias seeded the target's name tag.
        name = target.tags.get("name")
        assert name == "Example Paper" or "Example Paper" in (name or [])

        # The literal markdown string should not exist as an item ID.
        assert kp.get("[Example Paper](https://example.com/paper)") is None

        # Inverse edge resolves cleanly.
        ctx = kp.get_context("https://example.com/paper")
        assert "cited_by" in ctx.edges
        assert any(e.source_id == "paper-A" for e in ctx.edges["cited_by"])

    def test_markdown_link_normalization_skipped_for_non_edge_tags(self, kp):
        """Non-edge tags keep markdown link strings verbatim."""
        # No tagdoc → not an edge tag.
        kp.put(
            content="Note with markdown in a content tag",
            id="note-A",
            summary="Note",
            tags={"freeform": "[Example](https://example.com)"},
        )

        stored = kp.get("note-A")
        assert stored.tags.get("freeform") == "[Example](https://example.com)"

    def test_labeled_edge_ref_does_not_mutate_non_autovivified_target(self, kp):
        self._create_tagdoc(kp, "speaker", "said")
        kp.put(
            content="Curated contact note",
            id="contact:telegram:42",
            summary="Curated",
            tags={"topic": "contacts"},
        )

        kp.put(
            content="Message",
            id="conv-curated",
            summary="Greeting",
            tags={"speaker": "[[contact:telegram:42|Alice]]"},
        )

        item = kp.get("contact:telegram:42")
        assert item is not None
        assert "name" not in item.tags

    def test_edge_refs_use_target_display_name(self, kp):
        """Edge display prefers target note name/title over raw summary."""
        self._create_tagdoc(kp, "speaker", "said")

        kp.put(
            content="Alice contact note",
            id="contact:telegram:42",
            summary="Raw summary that should not win",
            tags={"name": "Alice"},
        )
        kp.put(
            content="Message from Alice",
            id="conv1",
            summary="Greeting",
            tags={"speaker": "contact:telegram:42"},
        )

        ctx = kp.get_context("conv1")
        assert "speaker" in ctx.edges
        assert len(ctx.edges["speaker"]) == 1
        assert ctx.edges["speaker"][0].summary == "Alice"

    def test_auto_vivify_created_inherits_source_created(self, kp):
        """Auto-vivified target _created should inherit the source note timestamp."""
        self._create_tagdoc(kp, "speaker", "said")
        doc_coll = kp._resolve_doc_collection()
        source_created = "2024-01-02T03:04:05"
        source_updated = "2024-01-02T03:04:06"

        kp._process_edge_tags(
            "conv-ts",
            {"speaker": "nate", "_created": source_created, "_updated": source_updated},
            {},
            doc_coll,
        )

        item = kp.get("nate")
        assert item is not None
        assert item.tags.get("_source") == "auto-vivify"
        assert item.tags.get("_created") == source_created

    def test_backfill_auto_vivify_created_inherits_source_created(self, kp):
        """Backfill-created targets inherit _created from the referencing source doc."""
        from keep.pending_summaries import PendingSummary

        self._create_tagdoc(kp, "speaker", "said")
        doc_coll = kp._resolve_doc_collection()
        source_created = "2024-02-03T10:11:12"
        source_updated = "2024-02-03T10:11:13"

        kp._document_store.upsert(
            doc_coll,
            "conv-backfill",
            summary="Backfill source",
            tags={
                "speaker": "zoe",
                "_created": source_created,
                "_updated": source_updated,
                "_source": "inline",
            },
        )

        pending = PendingSummary(
            id="_backfill:speaker",
            collection=doc_coll,
            content="",
            queued_at="",
            attempts=1,
            task_type="backfill-edges",
            metadata={"predicate": "speaker", "inverse": "said"},
        )
        original_q = kp._document_store.query_by_tag_key
        kp._document_store.query_by_tag_key = (
            lambda collection, key, limit=100, offset=0, since_date=None, until_date=None:
            original_q(collection, key, limit=offset + limit, since_date=since_date, until_date=until_date)[
                offset:offset + limit
            ]
        )
        kp._process_pending_backfill_edges(pending)

        item = kp.get("zoe")
        assert item is not None
        assert item.tags.get("_source") == "auto-vivify"
        assert item.tags.get("_created") == source_created

    def test_multiple_edges_same_target(self, kp):
        """Multiple docs pointing at the same target show as multiple edges."""
        self._create_tagdoc(kp, "speaker", "said")

        kp.put(content="Nate said hello", id="conv1", summary="Greeting",
               tags={"speaker": "nate"})
        kp.put(content="Nate said goodbye", id="conv2", summary="Farewell",
               tags={"speaker": "nate"})

        ctx = kp.get_context("nate")
        assert len(ctx.edges["said"]) == 2
        source_ids = {e.source_id for e in ctx.edges["said"]}
        assert source_ids == {"conv1", "conv2"}

    def test_delete_source_cleans_edges(self, kp):
        """Deleting source doc removes its edges."""
        self._create_tagdoc(kp, "speaker", "said")
        kp.put(content="Nate said hello", id="conv1", summary="Greeting",
               tags={"speaker": "nate"})

        kp.delete("conv1")

        ctx = kp.get_context("nate")
        assert ctx.edges.get("said", []) == []

    def test_delete_target_cleans_inverse_edges(self, kp):
        """Deleting target doc removes edges pointing at it."""
        self._create_tagdoc(kp, "speaker", "said")
        kp.put(content="Nate said hello", id="conv1", summary="Greeting",
               tags={"speaker": "nate"})

        kp.delete("nate")

        # Edge should be gone even though source still exists
        # (re-create nate to check)
        kp.put(content="", id="nate", summary="")
        ctx = kp.get_context("nate")
        assert ctx.edges.get("said", []) == []

    def test_tag_value_change_replaces_edge(self, kp):
        """Changing tag value via put() replaces the edge (not accumulate)."""
        self._create_tagdoc(kp, "speaker", "said")

        kp.put(content="Someone said hello", id="conv1", summary="Greeting",
               tags={"speaker": "alice"})

        # alice has the edge
        ctx_alice = kp.get_context("alice")
        assert len(ctx_alice.edges.get("said", [])) == 1

        # Change speaker from alice to bob (replace, not add)
        kp.put(content="Someone said hello", id="conv1", summary="Greeting",
               tags={"speaker": "bob"})

        # bob has the edge, alice's edge is removed
        ctx_bob = kp.get_context("bob")
        assert len(ctx_bob.edges.get("said", [])) == 1
        ctx_alice = kp.get_context("alice")
        assert len(ctx_alice.edges.get("said", [])) == 0

    def test_multivalue_edge_tag_creates_all_edges(self, kp):
        """A single put with multiple tag values creates one edge per value."""
        self._create_tagdoc(kp, "speaker", "said")

        kp.put(content="Group discussion", id="conv1", summary="Meeting",
               tags={"speaker": ["alice", "bob", "carol"]})

        # Each target is auto-vivified
        for name in ("alice", "bob", "carol"):
            item = kp.get(name)
            assert item is not None, f"{name} should be auto-vivified"
            assert item.tags.get("_source") == "auto-vivify"

        # Each target has an inverse edge back to conv1
        for name in ("alice", "bob", "carol"):
            ctx = kp.get_context(name)
            assert "said" in ctx.edges, f"{name} missing 'said' edges"
            assert len(ctx.edges["said"]) == 1
            assert ctx.edges["said"][0].source_id == "conv1"

    def test_multivalue_edge_tag_add_and_remove_values(self, kp):
        """Adding/removing values from a multivalue edge tag updates edges."""
        self._create_tagdoc(kp, "speaker", "said")

        kp.put(content="Meeting", id="conv1", summary="Meeting",
               tags={"speaker": ["alice", "bob"]})

        # Both have edges
        for name in ("alice", "bob"):
            ctx = kp.get_context(name)
            assert len(ctx.edges.get("said", [])) == 1

        # Update: remove bob, add carol
        kp.put(content="Meeting", id="conv1", summary="Meeting",
               tags={"speaker": ["alice", "carol"]})

        # alice still has edge, carol now has edge
        for name in ("alice", "carol"):
            ctx = kp.get_context(name)
            assert len(ctx.edges.get("said", [])) == 1, f"{name} should have edge"

        # bob's edge is removed (replace semantics — new values replace old)
        ctx_bob = kp.get_context("bob")
        assert len(ctx_bob.edges.get("said", [])) == 0

    def test_get_context_unions_explicit_and_inverse_edge_refs(self, kp):
        """Query-time edge refs include both explicit and inverse values per key."""
        self._create_tagdoc(kp, "speaker", "said")
        self._create_tagdoc(kp, "said", "speaker")

        kp.put(content="Bob profile", id="bob", summary="Bob entity")
        kp.put(content="Alice profile", id="alice", summary="Alice entity",
               tags={"said": "bob"})
        kp.put(content="Conversation", id="conv1", summary="Gina said hello",
               tags={"speaker": "alice"})

        ctx = kp.get_context("alice")
        refs = ctx.edges.get("said", [])
        by_id = {r.source_id: r for r in refs}

        assert "bob" in by_id      # explicit edge-tag value on alice
        assert "conv1" in by_id    # inverse edge from speaker=alice
        assert by_id["bob"].summary == "Bob entity"
        assert by_id["conv1"].summary == "Gina said hello"

    def test_get_context_dedups_union_refs_by_source_id(self, kp):
        """When explicit+inverse refs collide on key/source_id, context dedups."""
        self._create_tagdoc(kp, "knows", "knows")

        kp.put(content="Alice profile", id="alice", summary="Alice entity",
               tags={"knows": "bob"})
        kp.put(content="Bob profile", id="bob", summary="Bob entity",
               tags={"knows": "alice"})

        ctx = kp.get_context("alice")
        refs = ctx.edges.get("knows", [])
        bob_refs = [r for r in refs if r.source_id == "bob"]
        assert len(bob_refs) == 1
        assert bob_refs[0].summary == "Bob entity"

    def test_removing_one_edge_tag_preserves_others(self, kp):
        """Removing one edge tag must not delete edges from other predicates."""
        self._create_tagdoc(kp, "speaker", "said")
        self._create_tagdoc(kp, "location", "visited_by")

        kp.put(content="Meeting", id="conv1", summary="Meeting notes",
               tags={"speaker": "alice", "location": "office"})

        # Both edges exist
        ctx_alice = kp.get_context("alice")
        assert len(ctx_alice.edges.get("said", [])) == 1
        ctx_office = kp.get_context("office")
        assert len(ctx_office.edges.get("visited_by", [])) == 1

        # Remove speaker tag (set to "") but keep location
        kp.put(content="Meeting", id="conv1", summary="Meeting notes",
               tags={"speaker": "", "location": "office"})

        # office edge should survive
        ctx_office = kp.get_context("office")
        assert len(ctx_office.edges.get("visited_by", [])) == 1
        # alice edge should be gone
        ctx_alice = kp.get_context("alice")
        assert ctx_alice.edges.get("said", []) == []

    def test_sysdoc_target_skipped(self, kp):
        """Targets starting with '.' (sysdoc names) don't create edges."""
        self._create_tagdoc(kp, "speaker", "said")
        kp.put(content="System ref", id="doc1", summary="Ref",
               tags={"speaker": ".meta/todo"})

        # No edge should exist for .meta/todo
        doc_coll = kp._resolve_doc_collection()
        edges = kp._document_store.get_inverse_edges(doc_coll, ".meta/todo")
        assert edges == []

    def test_sysdoc_target_not_autovivified_or_mutated(self, kp):
        """Non-system writes must not mutate dot-prefixed docs via edge processing."""
        self._create_tagdoc(kp, "speaker", "said")
        kp.put(content="original", id=".meta/todo", summary="Meta baseline")

        before = kp.get(".meta/todo")
        assert before is not None
        before_summary = before.summary
        before_created = before.tags.get("_created")

        kp.put(content="System ref", id="doc1", summary="Ref",
               tags={"speaker": ".meta/todo"})

        after = kp.get(".meta/todo")
        assert after is not None
        assert after.summary == before_summary
        assert after.tags.get("_created") == before_created

    def test_no_edge_without_inverse_tagdoc(self, kp):
        """Tags without _inverse tagdoc don't create edges."""
        kp.put(content="Some doc", id="doc1", summary="Doc",
               tags={"topic": "ai"})

        # "ai" should not have edges
        kp.put(content="", id="ai", summary="AI topic")
        ctx = kp.get_context("ai")
        assert ctx.edges == {}

    def test_inverse_removal_cleans_edges(self, kp):
        """Removing _inverse from tagdoc cleans up all edges for that predicate."""
        self._create_tagdoc(kp, "speaker", "said")
        kp.put(content="Nate said hello", id="conv1", summary="Greeting",
               tags={"speaker": "nate"})

        # Verify edge exists
        ctx = kp.get_context("nate")
        assert len(ctx.edges.get("said", [])) == 1

        # Remove _inverse from tagdoc by rewriting without it (direct store write)
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()
        new_tags = {"_created": now, "_updated": now, "_source": "inline"}
        # Get old tags before overwriting
        old_doc = kp._document_store.get(doc_coll, ".tag/speaker")
        old_tags = old_doc.tags if old_doc else {}
        # Detect inverse change before storage
        kp._process_tagdoc_inverse_change(
            ".tag/speaker", new_tags, old_tags, doc_coll,
        )
        kp._document_store.upsert(
            collection=doc_coll,
            id=".tag/speaker",
            summary="Tag: speaker",
            tags=new_tags,
        )

        ctx = kp.get_context("nate")
        assert ctx.edges.get("said", []) == []

    def test_get_context_includes_edge_summaries(self, kp):
        """EdgeRefs include the source document's summary."""
        self._create_tagdoc(kp, "speaker", "said")
        kp.put(content="Nate said something interesting", id="conv1",
               summary="Interesting remark", tags={"speaker": "nate"})

        ctx = kp.get_context("nate")
        assert ctx.edges["said"][0].summary == "Interesting remark"

    def test_get_context_no_edges_when_none(self, kp):
        """get_context returns empty edges dict for doc with no inverse edges."""
        kp.put(content="Just a normal doc", id="doc1", summary="Normal doc")
        ctx = kp.get_context("doc1")
        assert ctx.edges == {}


# ---------------------------------------------------------------------------
# ItemContext serialization
# ---------------------------------------------------------------------------

class TestEdgeRefSerialization:
    """EdgeRef round-trips through to_dict/from_dict."""

    def _create_tagdoc(self, kp, key, inverse):
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()
        kp._document_store.upsert(
            collection=doc_coll, id=f".tag/{key}",
            summary=f"Tag: {key}",
            tags={"_inverse": inverse, "_created": now, "_updated": now, "_source": "inline"},
        )

    def test_round_trip(self, mock_providers, tmp_path):
        kp = Keeper(store_path=tmp_path)
        self._create_tagdoc(kp, "speaker", "said")
        kp.put(content="Hello", id="conv1", summary="Greeting",
               tags={"speaker": "nate"})

        ctx = kp.get_context("nate")
        d = ctx.to_dict()
        ctx2 = type(ctx).from_dict(d)
        assert ctx2.edges == ctx.edges
        assert len(ctx2.edges["said"]) == 1
        assert ctx2.edges["said"][0].source_id == "conv1"


# ---------------------------------------------------------------------------
# Inverse tagdoc materialization
# ---------------------------------------------------------------------------

class TestInverseTagdocMaterialization:
    """When .tag/speaker has _inverse=said, .tag/said must exist with _inverse=speaker."""

    @pytest.fixture
    def kp(self, mock_providers, tmp_path):
        return Keeper(store_path=tmp_path)

    def _get_tagdoc(self, kp, key):
        """Read a tagdoc from the document store."""
        doc_coll = kp._resolve_doc_collection()
        return kp._document_store.get(doc_coll, f".tag/{key}")

    def test_inverse_tagdoc_created(self, kp):
        """Creating .tag/speaker with _inverse=said also creates .tag/said."""
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()
        old_tags = {}
        new_tags = {
            "_inverse": "said",
            "_created": now,
            "_updated": now,
            "category": "system",
        }
        kp._process_tagdoc_inverse_change(".tag/speaker", new_tags, old_tags, doc_coll)

        inverse_doc = self._get_tagdoc(kp, "said")
        assert inverse_doc is not None
        assert inverse_doc.tags["_inverse"] == "speaker"

    def test_inverse_tagdoc_already_correct(self, kp):
        """No error when inverse tagdoc already has the right _inverse."""
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()

        # Pre-create .tag/said with _inverse=speaker
        kp._document_store.upsert(
            doc_coll, ".tag/said", summary="Tag: said",
            tags={"_inverse": "speaker", "_created": now, "_updated": now},
        )

        # Creating .tag/speaker with _inverse=said should not error
        new_tags = {"_inverse": "said", "_created": now, "_updated": now}
        kp._process_tagdoc_inverse_change(".tag/speaker", new_tags, {}, doc_coll)

        # .tag/said is unchanged
        inverse_doc = self._get_tagdoc(kp, "said")
        assert inverse_doc.tags["_inverse"] == "speaker"

    def test_inverse_tagdoc_conflict_raises(self, kp):
        """Error when inverse tagdoc exists with a different _inverse."""
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()

        # Pre-create .tag/said with _inverse=listener (conflicting)
        kp._document_store.upsert(
            doc_coll, ".tag/said", summary="Tag: said",
            tags={"_inverse": "listener", "_created": now, "_updated": now},
        )

        new_tags = {"_inverse": "said", "_created": now, "_updated": now}
        with pytest.raises(ValueError, match="Inverse conflict"):
            kp._process_tagdoc_inverse_change(".tag/speaker", new_tags, {}, doc_coll)

    def test_inverse_tagdoc_added_to_existing_without_inverse(self, kp):
        """Existing tagdoc without _inverse gets _inverse added."""
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()

        # Pre-create .tag/said without _inverse
        kp._document_store.upsert(
            doc_coll, ".tag/said", summary="Tag: said",
            tags={"_created": now, "_updated": now, "category": "system"},
        )

        new_tags = {"_inverse": "said", "_created": now, "_updated": now}
        kp._process_tagdoc_inverse_change(".tag/speaker", new_tags, {}, doc_coll)

        inverse_doc = self._get_tagdoc(kp, "said")
        assert inverse_doc.tags["_inverse"] == "speaker"

    def test_inverse_tagdoc_triggers_backfill(self, kp):
        """Creating inverse tagdoc also queues backfill for the inverse direction."""
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()

        new_tags = {"_inverse": "said", "_created": now, "_updated": now}
        kp._process_tagdoc_inverse_change(".tag/speaker", new_tags, {}, doc_coll)

        # Backfill should be queued for the inverse direction: predicate=said
        assert kp._document_store.backfill_exists(doc_coll, "said")

    def test_bidirectional_edges_work(self, kp):
        """Full flow: tagdoc + inverse tagdoc → edges work in both directions."""
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()

        # Create .tag/speaker with _inverse=said (also materializes .tag/said)
        kp._document_store.upsert(
            doc_coll, ".tag/speaker", summary="Tag: speaker",
            tags={"_inverse": "said", "_created": now, "_updated": now, "category": "system"},
        )
        kp._ensure_inverse_tagdoc("speaker", "said", doc_coll)

        # Tag a doc with speaker=nate → edge: nate gets said:
        kp.put(content="Nate said hello", id="conv1", summary="Greeting",
               tags={"speaker": "nate"})

        ctx_nate = kp.get_context("nate")
        assert "said" in ctx_nate.edges
        assert ctx_nate.edges["said"][0].source_id == "conv1"

        # Tag a doc with said=nate → edge: nate gets speaker:
        kp.put(content="Quote attributed to Nate", id="quote1", summary="A quote",
               tags={"said": "nate"})

        ctx_nate = kp.get_context("nate")
        assert "said" in ctx_nate.edges
        assert "speaker" in ctx_nate.edges
        assert ctx_nate.edges["speaker"][0].source_id == "quote1"


# ---------------------------------------------------------------------------
# Conditional edges (_when on tagdocs)
# ---------------------------------------------------------------------------


class TestConditionalEdges:
    """Tests for _when conditions on edge tagdocs."""

    @pytest.fixture
    def kp(self, mock_providers, tmp_path):
        return Keeper(store_path=tmp_path)

    def _create_tagdoc(self, kp, key, inverse, when=None):
        """Create a .tag/KEY tagdoc with _inverse and optional _when."""
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()
        tags = {
            "_inverse": inverse,
            "_created": now,
            "_updated": now,
            "_source": "inline",
            "category": "system",
        }
        if when:
            tags["_when"] = when
        kp._document_store.upsert(
            collection=doc_coll,
            id=f".tag/{key}",
            summary=f"Tag: {key}",
            tags=tags,
        )

    def test_conditional_edge_created_when_condition_met(self, kp):
        """Edge created when source note meets _when condition."""
        self._create_tagdoc(kp, "sender", "sent_by",
                            when="'email' in item.tags.type")

        kp.put(content="Email from Alice", id="email1", summary="Email",
               tags={"sender": "alice", "type": "email"})

        ctx = kp.get_context("alice")
        assert ctx is not None
        assert "sent_by" in ctx.edges
        assert ctx.edges["sent_by"][0].source_id == "email1"

    def test_conditional_edge_matches_whole_values_across_edits(self, kp):
        """Reuse the same rule as a tag grows into a list and shrinks again."""
        self._create_tagdoc(kp, "sender", "sent_by", when="'email' in item.tags.type")

        def write(kinds):
            kp.put(content=f"Message {kinds}", id="msg", summary="Message",
                   tags={"sender": "alice", "type": kinds})

        write("email-thread")
        assert kp.get("alice") is None
        write(["report", "email"])
        assert kp.get_context("alice").edges["sent_by"][0].source_id == "msg"
        write("email-thread")
        assert "sent_by" not in kp.get_context("alice").edges

    def test_changing_only_when_rebuilds_labeled_links(self, kp):
        """A changed rule applies to notes already using this edge tag."""
        coll = kp._resolve_doc_collection()
        self._create_tagdoc(kp, "sender", "sent_by")
        for kind in ("letter", "email"):
            kp.put(content=kind, id=kind, summary=kind,
                   tags={"sender": "[[alice|Alice]]", "type": kind})
        store = kp._document_store
        store.upsert_backfill(coll, "sender", "sent_by", completed="done")
        old = store.get(coll, ".tag/sender").tags
        condition = "'email' in item.tags.type"
        kp._process_tagdoc_inverse_change(
            ".tag/sender", {**old, "_when": condition}, old, coll,
        )
        self._create_tagdoc(kp, "sender", "sent_by", when=condition)
        assert store.get_backfill_status(coll, "sender") is None
        kp._flush_edge_backfill(coll)
        assert store.get_backfill_status(coll, "sender")
        assert [row[:2] for row in store.get_inverse_edges(coll, "alice")] == [
            ("sent_by", "email"),
        ]
        assert store.get_forward_edges(coll, "letter") == []
        assert len(store.get_forward_edges(coll, "email")) == 1

    def test_conditional_edge_skipped_when_condition_not_met(self, kp):
        """No edge when source note does not meet _when condition."""
        self._create_tagdoc(kp, "sender", "sent_by",
                            when="'email' in item.tags.type")

        kp.put(content="Date range from January", id="doc1", summary="Report",
               tags={"sender": "2026-01-01", "type": "report"})

        # Target should not be auto-vivified
        target = kp.get("2026-01-01")
        assert target is None

        # No edge rows for this predicate
        doc_coll = kp._resolve_doc_collection()
        edges = kp._document_store.get_inverse_edges(doc_coll, "2026-01-01")
        assert len(edges) == 0

    def test_unconditional_edge_still_works(self, kp):
        """Edge without _when condition works as before."""
        self._create_tagdoc(kp, "speaker", "said")

        kp.put(content="Nate said hello", id="conv1", summary="Greeting",
               tags={"speaker": "nate"})

        ctx = kp.get_context("nate")
        assert "said" in ctx.edges
        assert ctx.edges["said"][0].source_id == "conv1"

    def test_conditional_edge_inverse_not_visible(self, kp):
        """Inverse edges absent on target when source doesn't meet condition."""
        self._create_tagdoc(kp, "sender", "sent_by",
                            when="'email' in item.tags.type")

        # Put a non-email note with sender=alice
        kp.put(content="Letter from Alice", id="letter1", summary="Letter",
               tags={"sender": "alice", "type": "letter"})

        # alice should have no sent_by edges
        ctx = kp.get_context("alice")
        assert ctx is None or "sent_by" not in ctx.edges

    def test_condition_on_tags(self, kp):
        """_when can test arbitrary tags via has()."""
        self._create_tagdoc(kp, "sender", "sent_by",
                            when="has(item.tags.priority) && item.tags.priority == 'high'")

        # Matching tag → edge created
        kp.put(content="Urgent from Bob", id="msg1", summary="Urgent",
               tags={"sender": "bob", "priority": "high"})

        ctx = kp.get_context("bob")
        assert ctx is not None
        assert "sent_by" in ctx.edges

        # Non-matching tag → no edge
        kp.put(content="Low priority from Carol", id="msg2", summary="Low",
               tags={"sender": "carol", "priority": "low"})

        ctx_carol = kp.get_context("carol")
        assert ctx_carol is None or "sent_by" not in ctx_carol.edges

    def test_mixed_conditional_and_unconditional(self, kp):
        """Multiple edge tags: one conditional, one not."""
        self._create_tagdoc(kp, "sender", "sent_by",
                            when="'email' in item.tags.type")
        self._create_tagdoc(kp, "talker", "talked")

        # Note has both tags but only meets talker condition (no type=email)
        kp.put(content="Nate from engineering", id="conv1", summary="Chat",
               tags={"sender": "nate", "talker": "nate", "type": "conversation"})

        ctx = kp.get_context("nate")
        assert "talked" in ctx.edges  # unconditional — created
        assert "sent_by" not in ctx.edges  # conditional — not met

    def test_tagdoc_when_change_clears_cache(self, kp):
        """Updating _when on a tagdoc invalidates the cache."""
        self._create_tagdoc(kp, "sender", "sent_by")  # no _when initially

        kp.put(content="From Alice", id="doc1", summary="Doc",
               tags={"sender": "alice"})

        # Edge should exist (unconditional)
        ctx = kp.get_context("alice")
        assert ctx is not None
        assert "sent_by" in ctx.edges

        # Update tagdoc to add restrictive _when, then clear caches
        # (direct store writes bypass the Keeper cache invalidation path)
        self._create_tagdoc(kp, "sender", "sent_by",
                            when="'email' in item.tags.type")
        kp._tagdoc_cache.pop("sender", None)
        kp._cel_cache.clear()

        # New note without type=email should NOT create edge
        kp.put(content="From Bob", id="doc2", summary="Doc2",
               tags={"sender": "bob"})

        ctx_bob = kp.get_context("bob")
        assert ctx_bob is None or "sent_by" not in ctx_bob.edges

    def test_edge_removed_when_source_stops_matching(self, kp):
        """Edges are cleaned up when source note no longer meets _when condition."""
        self._create_tagdoc(kp, "sender", "sent_by",
                            when="'email' in item.tags.type")

        # Write with type=email → edge created
        kp.put(content="Email from Alice", id="msg1", summary="Email",
               tags={"sender": "alice", "type": "email"})
        ctx = kp.get_context("alice")
        assert ctx is not None
        assert "sent_by" in ctx.edges

        # Update: remove type=email → edge should be cleaned up
        kp.put(content="Now a regular doc", id="msg1", summary="Doc",
               tags={"sender": "alice", "type": "document"})
        ctx2 = kp.get_context("alice")
        assert ctx2 is None or "sent_by" not in ctx2.edges


# ---------------------------------------------------------------------------
# Inverse edge find
# ---------------------------------------------------------------------------


class TestInverseEdgeFind:
    """Tests for finding items via inverse edge tags."""

    @pytest.fixture
    def kp(self, mock_providers, tmp_path):
        return Keeper(store_path=tmp_path)

    def _create_tagdoc(self, kp, key, inverse):
        """Create a .tag/KEY tagdoc with _inverse."""
        from keep.types import utc_now
        doc_coll = kp._resolve_doc_collection()
        now = utc_now()
        tags = {
            "_inverse": inverse,
            "_created": now,
            "_updated": now,
            "_source": "inline",
            "category": "system",
        }
        kp._document_store.upsert(
            collection=doc_coll,
            id=f".tag/{key}",
            summary=f"Tag: {key}",
            tags=tags,
        )

    def test_find_by_inverse_edge_tag(self, kp):
        """Find with inverse edge tag returns edge targets."""
        self._create_tagdoc(kp, "cites", "cited_by")

        kp.put(content="Survey paper", id="survey", summary="Survey",
               tags={"cites": "paper-a"})
        kp.put(content="Paper A about ML", id="paper-a", summary="ML Paper")

        # Use _find_direct to avoid flow-layer compat shim
        results = kp._find_direct(query="paper", tags={"cited_by": "survey"})
        assert len(results) >= 1
        assert any(r.id == "paper-a" for r in results)

    def test_find_inverse_nonexistent_predicate(self, kp):
        """Find with a non-inverse tag key works as regular tag filter."""
        # "flavor" has no tagdoc with _inverse — treated as a regular tag
        results = kp._find_direct(query="anything", tags={"flavor": "vanilla"})
        assert results == []
