"""Run the rooms card's own tests where node is installed (it is on the CI runners)."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_rooms_card():
    run = subprocess.run(
        ["node", "--test", str(Path(__file__).with_name("card.test.mjs"))],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
