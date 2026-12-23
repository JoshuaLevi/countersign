"""What a live day needs besides the agents: our own commands and scripts, and a phone for every owner."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from countersign import cli, wiring
from countersign.config import Settings, Tenant
from countersign.links import DIGITS, LINKS_FILE_NAME, LinkStore

from .report import ROOT


class Crew:
    def __init__(self, settings: Settings, config: Path, folder: Path) -> None:
        self.settings, self.config, self.folder = settings, config, folder
        self.device = f"live test phone {time.strftime('%H%M%S')}"
        self.links = LinkStore(settings.state_dir / LINKS_FILE_NAME)

    def script(self, name: str, *arguments: str) -> str:
        env = {**os.environ, "COUNTERSIGN_CONFIG": str(self.config)}
        command = [str(ROOT / "scripts" / name), *arguments]
        done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
        if done.returncode:
            raise SystemExit(f"{name} {' '.join(arguments)} failed:\n{(done.stdout + done.stderr)[-900:]}")
        return done.stdout

    def countersign(self, *arguments: str) -> None:
        """A command of our own, without its output: some of it is a secret link."""
        with open(self.folder / "commands.log", "a", encoding="utf-8") as log:
            code = subprocess.run(
                [sys.executable, "-m", cli.__name__, "--config", str(self.config), *arguments],
                stdout=log, stderr=log, check=False, cwd=ROOT,
            ).returncode  # fmt: skip
        if code:
            said = (self.folder / "commands.log").read_text(encoding="utf-8").splitlines()[-1:]
            raise SystemExit(f"countersign {arguments[0]} failed: {' '.join(said)}")

    def set_up(self, tenant: Tenant) -> str:
        """The owner opens the set-up link. The link alone is not enough: it takes the six digits too."""
        invite = self.links.new_invite(tenant.name)
        wrong = f"{(int(invite.digits) + 1) % 10**DIGITS:0{DIGITS}}"
        right = f"setup-passkey={invite.digits}"
        return self.phone(tenant, f"setup-fails={wrong}", right, code=invite.code)[right]

    def phone(self, tenant: Tenant, *actions: str, code: str = "", shots: Path | None = None) -> dict[str, str]:
        """The owner picks up the phone and does these things; what the page answered to each."""
        page = f"{self.settings.passkey_origins[0]}/c/{self.links.page_token(tenant.name)}"
        link = f"{page}#invite={code}" if code else page
        command = [
            "node", str(ROOT / "scripts" / "browser.mjs"), "--profile", str(self.folder / tenant.name),
            "--url", link, "--label", self.device, "--phone", *(("--shots", str(shots)) if shots else ()), *actions,
        ]  # fmt: skip
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        said = dict(line[6:].split(": ", 1) for line in done.stdout.splitlines() if line.startswith("ok    "))
        if done.returncode:
            said_last = (done.stdout + done.stderr)[-600:].replace(link, "its page").replace(page, "its page")
            raise SystemExit(f"the phone of {tenant.title} got stuck: {said_last}")
        return {action: said.get(action, "") for action in actions}

    def put_away(self, tenants: Sequence[Tenant]) -> None:
        """Take the phones that this day set up off file again."""
        for tenant in tenants:
            keys = wiring.payer_keys(self.settings).keys(tenant.name)
            if any(key.label == self.device for key in keys):
                self.countersign("remove-device", tenant.name, self.device)
