"""Keep diagnostics must describe the code in the current process."""

import os
from pathlib import Path
import subprocess
import sys
import tomllib

import keep
from keep import cli_app, mcpb
from keep.types import user_agent


def checkout_version():
    project = Path(__file__).resolve().parents[2] / "pyproject.toml"
    return tomllib.loads(project.read_text())["project"]["version"]


def test_editable_version_follows_checkout_with_stale_metadata(tmp_path):
    # A release changes the source and pyproject in place. uv's editable
    # distribution metadata still describes the previous install.
    stale = tmp_path / "keep_skill-0.0.1.dist-info"
    stale.mkdir()
    (stale / "METADATA").write_text("Metadata-Version: 2.1\nName: keep-skill\nVersion: 0.0.1\n")
    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(tmp_path), str(root))))
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "keep-skill"\nversion = "0.0.2"\n')
    result = subprocess.run(
        [sys.executable, "-m", "keep", "--version"],
        cwd=tmp_path, env=env, check=True, text=True, capture_output=True, timeout=30,
    )
    assert result.stdout.strip() == checkout_version()


def test_cli_daemon_and_integrations_agree_on_running_version(cli):
    expected = checkout_version()
    assert keep.__version__ == expected
    assert cli("--version").stdout.strip() == expected
    status, info = cli_app._daemon_request("GET", cli_app._get_port(), "/v1/ready")
    assert status == 200 and info["version"] == expected
    assert user_agent() == f"generalbusiness-ai/keep {expected}"
    assert mcpb.generate_manifest("/example/bin/keep")["version"] == expected
