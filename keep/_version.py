"""Resolve the running code's version once, before loading the public API."""

from importlib import metadata
from pathlib import Path
import tomllib


def _running_version() -> str:
    # An editable install keeps its original .dist-info after a release or
    # branch switch. Only use a project file next to the imported package.
    # Looking in the working directory would report a caller's project.
    project_file = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if project_file.is_file():
        try:
            with project_file.open("rb") as source:
                project = tomllib.load(source).get("project", {})
            if isinstance(project, dict) and project.get("name") == "keep-skill":
                version = project.get("version")
                if isinstance(version, str) and version:
                    return version
        except (OSError, ValueError):
            pass
    try:
        return metadata.version("keep-skill")
    except metadata.PackageNotFoundError:
        return "0.0.0"


# A running daemon must keep its original version until it restarts.
__version__ = _running_version()
