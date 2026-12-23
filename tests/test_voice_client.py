"""Runs the browser voice logic's own tests (Node's built-in runner), so `pytest` covers everything."""

import shutil
import subprocess
from pathlib import Path

import pytest

TESTS = Path(__file__).with_name("voice.test.mjs")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_browser_voice_logic():
    run = subprocess.run(["node", "--test", str(TESTS)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr
