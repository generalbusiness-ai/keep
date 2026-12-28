"""Tests for Keeper class.

These tests use a real Keeper with real embedding providers.
They are skipped when no embedding provider is available (no API keys,
no local ML extras). Run with `keep-skill[local]` installed or with
an API key set to enable these tests.
"""

import tempfile
from pathlib import Path

import pytest

from keep.api import Keeper
from tests.conftest import _cleanup_daemons_under


def _has_embedding_provider() -> bool:
    """Check if an embedding provider can be configured."""
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            kp = Keeper(store_path=Path(tmpdir))
            if kp._config.embedding is None:
                kp.close()
                return False
            kp.close()
            return True
        except Exception:
            return False


pytestmark = [
    pytest.mark.slow,  # Uses real providers — excluded from default test run
    pytest.mark.skipif(
        not _has_embedding_provider(),
        reason="No embedding provider available (install keep-skill[local] or set API key)",
    ),
]


@pytest.fixture(scope="module")
def keeper(tmp_path_factory):
    """Create a single Keeper instance for all tests in module.

    Uses module scope to load the model only once.

    Writes through this Keeper auto-start a detached daemon for its store. The
    per-test cleanup in conftest only looks under each test's own ``tmp_path``,
    so this fixture has to reap that daemon itself. The store must also live in
    pytest's temp tree: ``_cleanup_daemons_under`` ignores processes elsewhere.
    """
    root = tmp_path_factory.mktemp("keeper-store")
    kp = Keeper(store_path=root)
    try:
        yield kp
    finally:
        kp.close()
        _cleanup_daemons_under(root)


class TestKeeperBasics:
    """Basic Keeper operations."""

    def test_put_returns_item(self, keeper: Keeper) -> None:
        """put() returns an Item with id and summary."""
        item = keeper.put("Test content for remember.")

        assert item.id is not None
        assert item.summary is not None
        assert len(item.summary) > 0

    def test_put_with_explicit_id(self, keeper: Keeper) -> None:
        """put() with explicit id uses that id."""
        item = keeper.put("Content with explicit id.", id="test:explicit")

        assert item.id == "test:explicit"

    def test_put_with_tags(self, keeper: Keeper) -> None:
        """put() stores provided tags."""
        item = keeper.put(
            "Content with tags.",
            id="test:tagged",
            tags={"category": "test", "priority": "high"},
        )

        assert item.tags["category"] == "test"
        assert item.tags["priority"] == "high"

    def test_get_retrieves_item(self, keeper: Keeper) -> None:
        """get() retrieves a stored item by id."""
        keeper.put("Retrievable content.", id="test:retrieve")

        item = keeper.get("test:retrieve")

        assert item is not None
        assert item.id == "test:retrieve"

    def test_get_returns_none_for_missing(self, keeper: Keeper) -> None:
        """get() returns None for non-existent id."""
        item = keeper.get("nonexistent:id")

        assert item is None

    def test_exists_true_for_stored(self, keeper: Keeper) -> None:
        """exists() returns True for stored item."""
        keeper.put("Existence test.", id="test:exists")

        assert keeper.exists("test:exists") is True

    def test_exists_false_for_missing(self, keeper: Keeper) -> None:
        """exists() returns False for missing item."""
        assert keeper.exists("nonexistent:missing") is False

    def test_delete_removes_item(self, keeper: Keeper) -> None:
        """delete() removes an item."""
        keeper.put("To be deleted.", id="test:delete")
        assert keeper.exists("test:delete") is True

        keeper.delete("test:delete")

        assert keeper.exists("test:delete") is False

    def test_count_returns_item_count(self, keeper: Keeper) -> None:
        """count() returns number of items."""
        initial = keeper.count()

        keeper.put("Count test 1.", id="test:count1")
        keeper.put("Count test 2.", id="test:count2")

        assert keeper.count() >= initial + 2


class TestKeeperFind:
    """Keeper find/search operations."""

    def test_find_returns_results(self, keeper: Keeper) -> None:
        """find() returns matching items."""
        keeper.put(
            "The quick brown fox jumps over the lazy dog.",
            id="test:fox",
        )

        results = keeper.find("fox jumping")

        assert len(results) > 0
        assert any(r.id == "test:fox" for r in results)

    def test_find_results_have_scores(self, keeper: Keeper) -> None:
        """find() results include similarity scores."""
        keeper.put("Scored content for testing.", id="test:scored")

        results = keeper.find("scored content")

        assert len(results) > 0
        assert results[0].score is not None

    def test_find_respects_limit(self, keeper: Keeper) -> None:
        """find() respects limit parameter."""
        results = keeper.find("test", limit=2)

        assert len(results) <= 2

    def test_find_since_includes_versioned_items(self, keeper: Keeper) -> None:
        """find() with since keeps items missing _updated_date.

        Regression test for the bug where _filter_by_date ran before
        SQLite enrichment, dropping version refs whose ChromaDB entry
        lacks _updated_date.
        """
        keeper.put("Alpha content about dogs and cats.", id="test:alpha")
        # Update to create a version
        keeper.put("Beta content about dogs and cats.", id="test:alpha")

        results = keeper.find("dogs and cats", since="P1D")
        assert any(r.id == "test:alpha" for r in results)


class TestKeeperUpdate:
    """Keeper update (tag merge) behavior."""

    def test_put_merges_tags(self, keeper: Keeper) -> None:
        """put() merges tags on update."""
        keeper.put(
            "Original content.",
            id="test:merge",
            tags={"a": "1", "b": "2"},
        )

        keeper.put(
            "Updated content.",
            id="test:merge",
            tags={"b": "updated", "c": "3"},
        )

        item = keeper.get("test:merge")
        assert item.tags["a"] == "1"  # preserved
        assert item.tags["b"] == "updated"  # updated
        assert item.tags["c"] == "3"  # added

    def test_put_changed_flag_new_content(self, keeper: Keeper) -> None:
        """put() sets changed=True for new content."""
        item = keeper.put("Brand new content.", id="test:changed-new")
        assert item.changed is True

    def test_put_changed_flag_updated_content(self, keeper: Keeper) -> None:
        """put() sets changed=True when content changes."""
        keeper.put("Original.", id="test:changed-update")
        item = keeper.put("Different content.", id="test:changed-update")
        assert item.changed is True

    def test_put_changed_flag_unchanged(self, keeper: Keeper) -> None:
        """put() sets changed=False when content is identical."""
        keeper.put("Same content.", id="test:changed-same")
        item = keeper.put("Same content.", id="test:changed-same")
        assert item.changed is False

    def test_put_changed_flag_tags_only(self, keeper: Keeper) -> None:
        """put() sets changed=False when only tags change (content unchanged)."""
        keeper.put("Stable content.", id="test:changed-tags")
        item = keeper.put("Stable content.", id="test:changed-tags", tags={"new": "tag"})
        assert item.changed is False
