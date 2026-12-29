"""Check the watch registry after actual directory and file commands."""

import json
import subprocess

import pytest

from keep import cli_app
from keep.watches import list_watches, poll_watches, save_watches


def test_one_time_directory_put_does_not_create_watch(cli, keeper, tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "example.md").write_text("sample")
    assert list_watches(keeper) == []
    result = cli("put", str(folder))
    assert result.exit_code == 0, result.output
    assert [entry.source for entry in list_watches(keeper)] == []


def test_empty_directory_watch_can_be_removed(cli, keeper, tmp_path):
    folder = tmp_path / "watched"
    folder.mkdir()
    note = folder / "sample.md"
    note.write_text("first")
    assert cli("put", str(folder), "--watch").exit_code == 0
    assert len(list_watches(keeper)) == 1
    note.rename(tmp_path / "moved.md")
    result = cli("put", str(folder), "--unwatch")
    assert result.exit_code == 0 and not list_watches(keeper), result.stderr


def test_directory_respects_configured_limit(cli, keeper, settings, tmp_path):
    config_file = settings / "keep.toml"
    config_file.write_text(config_file.read_text().replace("[store]", "[store]\nmax_dir_files = 1"))
    keeper.config.max_dir_files = 1
    folder = tmp_path / "limited"
    folder.mkdir()
    for name in ["one", "two"]:
        (folder / f"{name}.md").write_text(name)
    result = cli("put", str(folder))
    assert result.exit_code != 0, result.stderr
    assert not any(n["id"].startswith(folder.as_uri()) for n in keeper.export_data(include_system=False)["documents"])


@pytest.mark.parametrize("directory", [True, False])
@pytest.mark.parametrize("missing", [True, False])
def test_unwatch_does_not_reimport_or_require_source(cli, keeper, tmp_path, directory, missing):
    folder = tmp_path / "watched folder"
    folder.mkdir()
    note = folder / "sample.md"
    note.write_text("first")
    source = folder if directory else note
    assert cli("put", str(source), "--watch").exit_code == 0
    assert len(list_watches(keeper)) == 1
    before = keeper.export_data(include_system=False)["documents"]
    note.write_text("second")
    if missing:
        source.rename(tmp_path / "gone")
    result = cli("--json", "put", str(source), "--unwatch")
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["unwatch"]
    assert not list_watches(keeper)
    assert keeper.export_data(include_system=False)["documents"] == before


def test_plain_put_preserves_existing_watch_settings(cli, keeper, tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "sample.md").write_text("first")
    assert cli("put", str(folder), "--watch", "-r", "--interval", "PT5M").exit_code == 0
    assert cli("put", str(folder)).exit_code == 0
    watch, = list_watches(keeper)
    assert watch.recurse and watch.interval == "PT5M"


def test_limit_applies_after_exclusions_in_one_walk(cli, keeper, settings, tmp_path, monkeypatch):
    config = settings / "keep.toml"
    config.write_text(config.read_text().replace("[store]", "[store]\nmax_dir_files = 1"))
    keeper.put("*.skip", id=".ignore")
    folder = tmp_path / "files"
    folder.mkdir()
    (folder / "one.md").write_text("one")
    (folder / "two.skip").write_text("two")
    (folder / "three.md").write_text("three")
    walks = []
    original = cli_app._list_directory_files

    def observed(path, **kwargs):
        walks.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(cli_app, "_list_directory_files", observed)
    result = cli("--json", "put", folder.as_uri(), "-x", "three*")
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["indexed"] == 1
    assert walks == [folder]
    assert keeper.get((folder / "one.md").as_uri()) is not None
    assert keeper.get((folder / "two.skip").as_uri()) is None


def test_git_import_skips_link_and_does_not_index_target_twice(cli, tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    target = folder / "target.txt"
    target.write_text("original")
    (folder / "copy.txt").symlink_to(target)
    result = cli("--json", "put", str(folder))
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["indexed"] == 1


def test_watch_accepts_percent_characters_and_equivalent_paths(cli, keeper, tmp_path):
    note = tmp_path / "literal %20.txt"
    note.write_text("a space and a percent sign")
    assert cli("put", str(note), "--watch").exit_code == 0
    assert keeper.get(note.as_uri()) is not None
    assert cli("put", note.as_uri(), "--unwatch").exit_code == 0
    assert not list_watches(keeper)


@pytest.mark.parametrize("source", ["-", "plain text"])
def test_watch_needs_source(cli, source):
    result = cli("put", source, "--watch")
    assert result.exit_code != 0 and "requires a file" in result.stderr


def test_watch_retries_after_exceeding_limit(cli, keeper, tmp_path):
    folder = tmp_path / "watched"
    folder.mkdir()
    (folder / "first.txt").write_text("first")
    assert cli("put", str(folder), "--watch").exit_code == 0
    second = folder / "second.txt"
    second.write_text("second")
    keeper.config.max_dir_files = 1
    assert poll_watches(keeper)["errors"] == 1
    assert keeper.get(second.as_uri()) is None
    keeper.config.max_dir_files = 2
    entries = list_watches(keeper)
    entries[0].last_checked = ""
    save_watches(keeper, entries)
    assert poll_watches(keeper)["changed"] == 1
    assert keeper.get(second.as_uri()) is not None
