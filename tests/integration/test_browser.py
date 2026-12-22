"""scripts/browser.mjs plays the owner's phone in the live checks; here with a stand-in for Chrome."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHROME = Path(__file__).with_name("hasty_chrome.mjs")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js"),
]


def test_what_the_owner_did_counts_when_chrome_is_gone_before_it_says_goodbye(tmp_path: Path) -> None:
    command = ["node", str(ROOT / "scripts" / "browser.mjs"), "--profile", str(tmp_path), "--url", "http://127.0.0.1:9/"]
    done = subprocess.run(
        [*command, "wait-text=14"], env={**os.environ, "CHROME_BINARY": str(CHROME)},
        capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    assert (done.returncode, done.stdout) == (0, "ok    wait-text=14: shown\n"), done.stderr
