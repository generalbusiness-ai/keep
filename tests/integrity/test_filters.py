"""Filters must agree across real flows, CLI formats, index and SQL."""

import json

import pytest

from keep import cli_app
from tests.test_data_export import _make_doc


@pytest.fixture
def tagged(keeper):
    keeper.put("alpha salmon one", id="first", tags={"project": "work", "topic": ["a", "b"]})
    keeper.put("alpha salmon two", id="second", tags={"topic": "b"})


@pytest.mark.parametrize("extra", [[], ["--json"]], ids=["text", "json"])
def test_get_applies_filter_before_rendering(cli, tagged, extra):
    result = cli(*extra, "get", "first", "-t", "project=personal")
    assert result.exit_code != 0
    assert "alpha salmon" not in result.stdout


def test_get_matches_one_member_of_a_multivalue_tag(cli, tagged):
    result = cli("get", "first", "-t", "topic=a")
    assert result.exit_code == 0, result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["find", "salmon", "-t", "project"],
        ["list", "-t", "project"],
        ["list", "-t", "topic=a", "-t", "topic=b"],
    ],
    ids=["find-existence", "list-existence", "list-repeated-key"],
)
def test_filters_return_only_the_expected_note(cli, tagged, args):
    result = cli("--json", *args)
    assert result.exit_code == 0, result.stderr
    assert [n["id"] for n in json.loads(result.stdout)["notes"]] == ["first"]


def test_tag_preserves_both_requested_values(cli, tagged, keeper):
    result = cli("tag", "first", "-t", "category=one", "-t", "category=two")
    assert result.exit_code == 0, result.stderr
    assert keeper.get("first").tags["category"] == ["one", "two"]


def test_json_get_multiple_is_a_single_json_value(cli, tagged):
    result = cli("--json", "get", "first", "second")
    assert result.exit_code == 0, result.stderr
    data = json.loads(result.stdout)
    assert "first" in str(data) and "second" in str(data)


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"prefix": "fir*", "tags": {"project": "work"}}, ["first"]),
        ({"prefix": "first", "tag_keys": ["topic"]}, ["first"]),
        ({"since": "2099-01-01", "tag_keys": ["topic"], "tags": {"project": "work"}}, []),
        ({"tags": {"topic": ["a", "b"]}}, ["first"]),
    ],
    ids=["glob-with-tag", "prefix-with-key", "time-with-key-and-value", "both-values"],
)
def test_api_filter_combinations(keeper, tagged, filters, expected):
    assert sorted(note.id for note in keeper.list_items(**filters)) == expected


@pytest.mark.parametrize("section", ["--parts", "--meta", "--history", "--similar"])
@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_get_filters_every_view(cli, tagged, section, extra):
    result = cli(*extra, "get", "first", "-t", "project=other", section)
    assert result.exit_code == 1
    assert not result.stdout


def test_mixed_get_outputs_one_json_array(cli, tagged):
    result = cli("--json", "get", "first", "second", "-t", "PROJECT=WORK")
    assert result.exit_code == 0
    assert [r["item"]["id"] for r in json.loads(result.stdout)] == ["first"]


def test_repeated_tags_on_write_and_remove(cli, keeper):
    assert cli("put", "body", "--id", "x", "-t", "Topic=a", "-t", "topic=b").exit_code == 0
    assert keeper.get("x").tags["topic"] == ["a", "b"]
    assert cli("tag", "x", "-t", "topic=c", "-R", "topic=b", "-R", "topic=a").exit_code == 0
    assert keeper.get("x").tags["topic"] == "c"


def test_list_and_search_filter_before_limit(keeper):
    notes = [_make_doc(f"other-{n:03}", "salmon", tags={"topic": "red"}) for n in range(500)]
    notes.append(_make_doc("wanted_1", "salmon", tags={"topic": ["red", "blue"], "project": "x"},
                           updated_at="2024-01-01"))
    keeper._document_store.import_batch("default", notes)
    filters = dict(tags={"topic": ["red", "blue"]}, tag_keys=["project"], limit=1)
    assert [i.id for i in keeper.list_items(prefix="wanted_?", **filters)] == ["wanted_1"]
    assert [i.id for i in keeper.find("salmon", **filters)] == ["wanted_1"]
    assert [i.id for i in keeper.find("salmon", scope="*1", **filters)] == ["wanted_1"]


def test_list_action_error_is_not_an_empty_list(cli, monkeypatch):
    monkeypatch.setattr(cli_app, "_post", lambda *a, **kw: {
        "status": "done", "data": {"results": {"error": "tag lookup failed"}},
    })
    result = cli("--json", "list", "-t", "project")
    assert result.exit_code == 1
    assert "tag lookup failed" in result.stderr
    assert result.stdout == ""


def test_scoped_search_preserves_literal_at_signs(keeper):
    keeper.put("unrelated", id="lee")
    keeper.put("salmon", id="lee@venue.example", tags={"project": "trip"})
    results = keeper.find("salmon", scope="lee@*", tag_keys=["project"])
    assert [r.id for r in results] == ["lee@venue.example"]


def test_search_key_only_does_not_return_a_stale_current_vector(keeper, tagged):
    # Simulate the interval after the canonical edit and before index repair.
    keeper._document_store.update_tags("default", "first", {"topic": "a"})
    assert not keeper.find("salmon", tag_keys=["project"])


def test_public_find_preserves_combined_selectors(keeper, tagged):
    for query in (None, "salmon"):
        assert [r.id for r in keeper.find(query, tags={"topic": "b"}, tag_keys=["Project"])] == ["first"]


def test_ids_for_parts_history_and_empty_lists_are_reusable(cli, keeper):
    from keep.document_store import PartInfo
    from keep.types import utc_now

    keeper.put("first body", id="journal")
    keeper.put("second body", id="journal")
    keeper._document_store.upsert_parts(
        keeper._resolve_doc_collection(), "journal",
        [PartInfo(n, f"part {n}", {}, utc_now()) for n in (1, 2)],
    )
    parts = cli("--ids", "get", "journal", "--parts")
    assert parts.stdout.splitlines() == ["journal@P{1}", "journal@P{2}"]
    notes = cli("--json", "get", *parts.stdout.splitlines())
    assert [ctx["item"]["summary"] for ctx in json.loads(notes.stdout)] == ["part 1", "part 2"]
    history = cli("--ids", "get", "journal", "--history")
    assert history.stdout.splitlines() == ["journal@V{0}", "journal@V{1}"]
    assert cli("--ids", "get", "journal", "-V", "1").stdout.strip() == "journal@V{1}"
    assert cli("--ids", "get", "now").stdout.strip() == "now"
    assert cli("--ids", "list", "-t", "unmatched-tag").stdout == ""
    assert cli("--ids", "get", "now", "--parts").stdout == ""
