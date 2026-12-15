"""Run production network policy, projection and interaction checks via Node."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "script", ["test_network.cjs", "test_network_edit.cjs", "test_network_3d_layout.cjs"]
)
def test_network_scene_node(script):
    if not shutil.which("node"):
        pytest.skip("Node.js is required for network scene checks")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["node", "--loader", "./tests/scene-kit-loader.mjs", str(root / "tests/js" / script)],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
