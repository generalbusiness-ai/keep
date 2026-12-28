"""Utility functions for locating paths.

Config and store discovery follows this priority:

Config discovery:
1. KEEP_CONFIG envvar (path to .keep/ directory)
2. The store directory, if a store was named explicitly
3. Tree-walk from cwd up to ~, find first .keep/keep.toml
4. ~/.keep/ default

Store resolution:
1. --store CLI option (passed to Keeper)
2. KEEP_STORE_PATH envvar
3. store.path in config file
4. Config directory itself (backwards compat)
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from .const import DOCUMENTS_DB, MISPLACED_NOTES_FILE, PLANNER_STATS_DB

if TYPE_CHECKING:
    from .config import StoreConfig

logger = logging.getLogger(__name__)


def find_config_dir(start_path: Optional[Path] = None) -> Path:
    """Find config directory by tree-walking from start_path up to home.

    Looks for .keep/keep.toml at each directory level, stopping at home.
    Returns the .keep/ directory containing the config, or ~/.keep/ if none found.

    Args:
        start_path: Path to start searching from. Defaults to cwd.

    Returns:
        Path to the .keep/ config directory.
    """
    if start_path is None:
        start_path = Path.cwd()

    home = Path.home()
    current = start_path.resolve()

    while True:
        candidate = current / ".keep" / "keep.toml"
        if candidate.exists():
            return current / ".keep"

        # Stop at home or filesystem root
        if current == home or current == current.parent:
            break
        current = current.parent

    # Default: ~/.keep/
    return home / ".keep"


def get_config_dir() -> Path:
    """Get the config directory.

    Priority:
    1. KEEP_CONFIG environment variable
    2. Tree-walk from cwd up to ~ (find_config_dir)

    Returns:
        Path to the .keep/ config directory.
    """
    env = os.environ.get("KEEP_CONFIG")
    if env:
        return Path(env).expanduser().resolve()
    return find_config_dir()


def resolve_config_dir(store_override: str | Path | None = None) -> Path:
    """Get the config directory to use with an optional explicit store.

    ``KEEP_CONFIG`` always wins. Without it, an explicitly named store doubles
    as its own config directory (backwards compat), so the tree-walk only
    applies when no store was named.

    Args:
        store_override: Store named by ``--store`` or a ``store_path`` argument.

    Returns:
        Path to the directory holding (or to hold) keep.toml.
    """
    named = store_override or os.environ.get("KEEP_STORE_PATH")
    if named and not os.environ.get("KEEP_CONFIG"):
        return Path(named).expanduser().resolve()
    return get_config_dir()


def resolve_store_path(override: str | Path | None = None) -> Path:
    """Resolve the data directory without loading providers or creating configs."""
    import tomllib

    named = override or os.environ.get("KEEP_STORE_PATH")
    if named:
        return Path(named).expanduser().resolve()
    config_dir = resolve_config_dir()
    try:
        with (config_dir / "keep.toml").open("rb") as fp:
            configured = tomllib.load(fp).get("store", {}).get("path")
    except FileNotFoundError:
        configured = None
    # Never switch databases on a malformed or unreadable config.
    return Path(configured).expanduser().resolve() if configured else config_dir.resolve()


def find_misplaced_notes(store_path: Path, configured_path: Path) -> Optional[Path]:
    """Find notes that an older version saved outside the requested store.

    Through 0.163.8, a store named by ``--store`` or ``KEEP_STORE_PATH`` got its
    logs and planner statistics, but its notes database was opened in the
    directory that keep.toml pointed at. That leaves a recognizable trace: the
    store has planner statistics but no notes database, and the configured
    directory has one. A store that has never been opened has neither file.

    This only reads. The notes are never moved automatically, because the other
    directory may be a store in its own right, and copying it could put private
    notes into a shared one.

    Args:
        store_path: The store that was asked for.
        configured_path: Where keep.toml alone would put the store.

    Returns:
        The directory holding the misplaced notes, or None.
    """
    marker = store_path / MISPLACED_NOTES_FILE
    try:
        recorded = marker.read_text(encoding="utf-8").strip()
    except OSError:
        recorded = ""
    if recorded:
        return Path(recorded)

    configured = configured_path.expanduser().resolve()
    if (
        configured != store_path.resolve()
        and (store_path / PLANNER_STATS_DB).exists()
        and not (store_path / DOCUMENTS_DB).exists()
        and (configured / DOCUMENTS_DB).exists()
    ):
        return configured
    return None


def record_misplaced_notes(store_path: Path, configured_path: Path) -> None:
    """Warn about misplaced notes, and remember where they are.

    Opening the store creates its notes database, which erases the evidence that
    ``find_misplaced_notes`` looks for. Call this first: it saves the location in
    a marker file so ``keep doctor`` keeps reporting it until the user deletes it.
    """
    source = find_misplaced_notes(store_path, configured_path)
    if source is None:
        return
    marker = store_path / MISPLACED_NOTES_FILE
    logger.warning(
        "Earlier versions saved notes for the store %s in %s instead. "
        "Run `keep doctor` with the same store settings to see how to copy them. "
        "Delete %s to dismiss this warning.",
        store_path, source, marker,
    )
    if not marker.exists():
        try:
            marker.write_text(f"{source}\n", encoding="utf-8")
        except OSError as e:
            logger.warning("Could not record the location of misplaced notes: %s", e)


def get_default_store_path(config: Optional[StoreConfig] = None) -> Path:
    """Get the default store path.

    Priority:
    1. KEEP_STORE_PATH environment variable
    2. store.path setting in config file
    3. Config directory itself (backwards compat)

    Args:
        config: Optional loaded config to check for store.path setting.

    Returns:
        Path to the store directory (may not exist yet).
    """
    # Check environment variable first
    env_path = os.environ.get("KEEP_STORE_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()

    # Check config for explicit store.path
    if config and config.store_path:
        return Path(config.store_path).expanduser().resolve()

    if config and config.config_dir:
        return config.config_dir.resolve()
    return get_config_dir()


def validate_path_within_home(path: Path) -> Path:
    """Resolve a path and verify it falls within the user's home directory.

    Args:
        path: Path to validate (will be resolved to absolute).

    Returns:
        The resolved absolute path.

    Raises:
        ValueError: If the resolved path is outside the home directory.
    """
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    if not resolved.is_relative_to(home):
        raise ValueError(f"Path outside home directory: {resolved}")
    return resolved
