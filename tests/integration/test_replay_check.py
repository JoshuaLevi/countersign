"""The page that replays the video lets the reader change the amount: docs/replay/check.js checks the owner's
signature in the browser. Here it runs in Node.js, next to what Countersign's own code says."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from countersign.audit import VERIFIED, recheck
from countersign.signing import SoftwareSigner

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "docs" / "replay" / "check.js"
SIGNED = ROOT / "docs" / "evidence" / "video" / "signature.json"
CENTS = 38_500
# The page isn't there: only the part that does the checking runs.
HARNESS = """
const { source, phone, yes, amounts } = JSON.parse(process.argv[1]);
const document = { querySelector: () => null };
const names = { atob, btoa, crypto, document, TextDecoder, TextEncoder, Uint8Array };
const holds = require("node:vm").runInNewContext(`${source}\\nholds;`, names);
Promise.all(amounts.map((cents) => holds(phone, yes, cents))).then((all) => console.log(JSON.stringify(all)));
"""

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js"),
]


def lines() -> tuple[dict[str, Any], dict[str, Any]]:
    """Two lines of Countersign's own log: the phone that was put on file, and its signature."""
    phone, yes = json.loads(SIGNED.read_text(encoding="utf-8"))
    return phone, yes


def in_the_browser(phone: dict[str, Any], yes: dict[str, Any], *amounts: int) -> list[dict[str, bool]]:
    given = {"source": SCRIPT.read_text(encoding="utf-8"), "phone": phone, "yes": yes, "amounts": amounts}
    done = subprocess.run(["node", "-e", HARNESS, json.dumps(given)], capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0, done.stderr
    return list(json.loads(done.stdout))


def test_the_recorded_amount_fits_and_one_cent_more_or_less_does_not() -> None:
    phone, yes = lines()
    [check] = recheck((phone, yes))

    assert check.outcome == VERIFIED
    assert in_the_browser(phone["record"], yes["record"], CENTS, CENTS + 1, CENTS - 1, 0) == [
        {"phone": True, "bill": True},
        {"phone": True, "bill": False},
        {"phone": True, "bill": False},
        {"phone": True, "bill": False},
    ]


def test_another_phone_did_not_sign_it() -> None:
    phone, yes = lines()
    another = {**phone["record"], "public_key": SoftwareSigner.generate().public_jwk()}

    assert in_the_browser(another, yes["record"], CENTS) == [{"phone": False, "bill": True}]
