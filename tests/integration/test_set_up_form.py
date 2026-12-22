"""The form that puts an owner's device on file, pressed in a real Chrome with a stand-in for the secure chip."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.unit.factories import TENANT_A

from .payer_page import Page, running

BROWSER = Path(__file__).resolve().parents[2] / "scripts" / "browser.mjs"
PLACES = (os.environ.get("CHROME_BINARY", ""), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", shutil.which("google-chrome") or "")
CHROME = next((place for place in PLACES if place and Path(place).exists()), "")
PASSKEY, WEAKER = "Turn on approvals", "Use a key kept in this browser instead"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not CHROME or shutil.which("node") is None, reason="needs Google Chrome and Node.js"),
]


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    with socket.socket() as probe:  # a passkey belongs to an address, so that is chosen first
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with running(tmp_path / "state", port, payer_port=port) as home:
        yield home


def owner(page: Page, folder: Path, code: str, *actions: str) -> list[str]:
    """What the page answered to each thing the owner did."""
    link = f"{page.settings.passkey_origins[0]}/c/{page.token}#invite={code}"
    done = subprocess.run(["node", str(BROWSER), "--profile", str(folder / "chrome"), "--url", link, "--phone", *actions],
                          env={**os.environ, "CHROME_BINARY": CHROME}, capture_output=True, text=True, timeout=240, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    return [line.split(": ", 1)[1] for line in done.stdout.splitlines() if line.startswith("ok    ")]


def test_a_key_that_asks_for_no_face_is_only_offered_when_the_device_could_not_do_better(page: Page, tmp_path: Path) -> None:
    invite = page.links.new_invite(TENANT_A.name)
    said = owner(page, tmp_path, invite.code, "buttons", "stranger", f"setup-fails={invite.digits}", "buttons", f"setup-browser-key={invite.digits}")
    assert (said[0], said[3]) == (PASSKEY, f"{PASSKEY} | {WEAKER}")
    assert "did not confirm it was you" in said[2] and said[4].startswith("Approvals are on.")


def test_another_link_on_the_same_page_asks_the_device_again(page: Page, tmp_path: Path) -> None:
    first, second = page.links.new_invite(TENANT_A.name), page.links.new_invite(TENANT_A.name)
    said = owner(page, tmp_path, first.code, f"setup-passkey={first.digits}", f"invite={second.code}", "notice", "stranger", f"setup-fails={second.digits}")
    assert said[0].startswith("Approvals are on.") and "did not confirm it was you" in said[4]
    assert said[2] == "", "what the page said about the first link stays behind"


def test_the_page_leaves_an_owner_alone_who_is_showing_a_face(page: Page, tmp_path: Path) -> None:
    invite = page.links.new_invite(TENANT_A.name)
    owner(page, tmp_path, invite.code, "takes=8", f"setup-passkey={invite.digits}")
    (enrolled,) = (at for what, at in page.visits if what == "enroll")
    looks = [what for what, at in page.visits if what == "state" and enrolled - 4 < at < enrolled]
    assert looks == [], "a look in between can wipe out that approvals are on"
