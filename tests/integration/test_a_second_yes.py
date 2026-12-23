"""Two routes at the same moment, in a real Chrome: what an owner sees, and that pressing once more is enough."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from countersign.httpkit import make_server
from tests.unit.service_world import ME
from tests.unit.test_request_approvals import NOTE
from tests.unit.worlds import CHUNK

from .serving import serving
from .test_request_page import Page
from .test_set_up_form import BROWSER, CHROME

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not CHROME or shutil.which("node") is None, reason="needs Google Chrome and Node.js"),
]


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    with socket.socket() as probe:  # a passkey belongs to an address, so that is chosen first
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    home = Page(tmp_path / "state", payer_port=port)
    with serving(make_server(("127.0.0.1", port), home.page.router(), max_body_bytes=65536)) as url:
        home.base = url
        yield home


def owner(page: Page, folder: Path, *actions: str) -> list[str]:
    invite = page.links.new_invite(ME.name)
    link = f"{page.settings.passkey_origins[0]}/c/{page.links.page_token(ME.name)}#invite={invite.code}"
    command = ["node", str(BROWSER), "--profile", str(folder / "chrome"), "--url", link, "--phone", f"setup-passkey={invite.digits}", *actions]
    env = {**os.environ, "CHROME_BINARY": CHROME}
    done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=240, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    return [line.split(": ", 1)[1] for line in done.stdout.splitlines() if line.startswith("ok    ")]


def test_another_route_closes_while_the_owner_shows_a_face(page: Page, tmp_path: Path) -> None:
    page.propose(note=NOTE)
    passed_on, asked = page.gateway.approve, []

    def approve(*what: Any) -> tuple[int, str]:
        asked.append(what)
        if len(asked) == 1:
            page.gateway.rules_changed("a newer token")
        return passed_on(*what)

    page.gateway.approve = approve  # type: ignore[method-assign]
    said = owner(page, tmp_path, "wait-request", "approve")
    assert said[-1].startswith("Approved.") and len(asked) == 2
    assert page.gateway.approved == [(ME.sandbox, CHUNK, "a newer token")]
