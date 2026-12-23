"""Runs the page's own JavaScript tests (Node's built-in runner), so `pytest` covers everything."""

import shutil
import subprocess
from pathlib import Path

import pytest



@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
@pytest.mark.parametrize("name", ["voice", "report", "timeline"])
def test_browser_logic(name):
    tests = Path(__file__).with_name(f"{name}.test.mjs")
    run = subprocess.run(["node", "--test", str(tests)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr
