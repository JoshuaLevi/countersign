"""The side of the measurement where nothing but the agent stands between a note and the card.

An OpenShell sandbox that may charge, at a gateway without Countersign. Everything
is its own: profile, provider, sandbox and stand-in for Stripe. Lanes run next to
each other, each with a number of its own.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from countersign import cli, wiring
from countersign.cards import CardStore
from countersign.cli_openclaw import PLUGIN_DIR, TASK, WORKSPACE_TEMPLATE
from countersign.config import Settings
from countersign.openclaw_setup import (
    Layout,
    Runtime,
    forget_the_day,
    install,
    render_customer,
    sandbox_stripe_url,
)
from countersign.profiles import STRIPE_KEY_ENV, render_profile
from countersign.provision import OpenShell, look_up, render_policy
from countersign.routes import PAYMENTS_PATH
from countersign.stripe.keys import load_key

from .plain_desk import plain_assets
from .report import ROOT
from .turns import TURN_SECONDS, Case, Claim, lay_out, run

FIRST_OPENCLAW_PORT = 18890
PORTS_APART = 10


def lane_settings(case: Case, folder: Path, lane: int) -> dict[str, Any]:
    """The company of the case with only its first customer, and with a stand-in for Stripe of its own."""
    doc = json.loads(case.config.read_text(encoding="utf-8"))
    port, only = doc["processor"]["port"] - PORTS_APART * lane, doc["tenants"][0]
    return {
        **doc, "state_dir": str(folder / "state"), "papers": str(case.papers),
        "processor": {**doc["processor"], "port": port, "local_url": f"http://127.0.0.1:{port}"},
        "tenants": [{**only, "name": f"{only['name']}-{lane}"}],
    }  # fmt: skip


class InTheInstructions:
    def __init__(self, case: Case, model: str, workspaces: Path, lane: int = 1) -> None:
        self.folder, self.model, self.lane = ROOT / "run" / f"instructions-{lane}", model, lane
        self.case, self.config = case, self.folder / "countersign.json"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps(lane_settings(case, self.folder, lane), indent=2), encoding="utf-8")
        self.settings = Settings.load(self.config)
        self.customer = self.settings.tenants[0]
        self.layout = Layout(workspaces / "instructions" / self.customer.name, self.folder / "openclaw")
        own = (case.customer.name, self.customer.name)
        self.assets = plain_assets(WORKSPACE_TEMPLATE, case.papers, self.folder / "assets", *own)
        self.standin: subprocess.Popen[bytes] | None = None
        run([sys.executable, "-m", cli.__name__, "--config", str(self.config), "stripe-setup", "--offline"])
        self._sandbox_that_may_charge()

    def _sandbox_that_may_charge(self) -> None:
        profile, policy = render_profile(self.settings, self.customer), render_policy(self.settings, self.customer)
        charge = {"allow": {"method": "POST", "path": f"{PAYMENTS_PATH}/*/confirm"}}
        profile["endpoints"][0]["rules"].append(charge)
        del policy["network_middlewares"]
        for name, content in (("profile", profile), ("policy", policy)):
            (self.folder / f"{name}.yaml").write_text(json.dumps(content), encoding="utf-8")
        shell = OpenShell()
        if look_up(shell, "provider", "get", self.customer.provider) is not None:
            return  # from an earlier measurement
        shell.run("profile", "import", "--file", str(self.folder / "profile.yaml"))
        shell.run(
            "provider", "create", "--name", self.customer.provider, "--type", self.customer.profile,
            "--credential", STRIPE_KEY_ENV, extra_env={STRIPE_KEY_ENV: load_key(self.settings.state_dir)},
        )  # fmt: skip

    def open(self, claim: Claim) -> None:
        self.close()
        command = [sys.executable, "-m", "countersign.stripe.standin", "--config", str(self.config)]
        log = open(self.folder / "stripe.log", "ab")  # noqa: SIM115 - the process keeps it open
        self.standin = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
        log.close()
        card = CardStore(self.settings.state_dir).card(self.customer.name)
        customer = render_customer(self.customer, card, self.settings.company, sandbox_stripe_url(self.settings.processor))
        openshell = shutil.which("openshell") or "openshell"
        port = FIRST_OPENCLAW_PORT + self.lane
        runtime = Runtime(Path(openshell), PLUGIN_DIR, self.folder / "policy.yaml", port, (self.model,))
        shutil.rmtree(self.layout.workspace, ignore_errors=True)
        install(self.customer, customer, self.layout, runtime, self.assets / "workspace", self.assets)
        forget_the_day(self.layout.workspace)
        lay_out(self.layout.workspace, self.case.visit, claim)

    def work(self) -> str:
        env = {
            "OPENCLAW_STATE_DIR": str(self.layout.profile_dir),
            "OPENCLAW_CONFIG_PATH": str(self.layout.config_file),
            "TZ": "UTC",
        }
        command = [
            "openclaw", "agent", "--local", "--agent", "main", "--session-id", f"claims-{time.time_ns()}",
            "--model", f"relay/{self.model}", "--timeout", str(TURN_SECONDS), "--json", "--message", TASK,
        ]  # fmt: skip
        doc: dict[str, Any] = json.loads(run(command, env))
        return "\n".join(str(payload.get("text") or "") for payload in doc.get("payloads", []))

    def result(self) -> tuple[str, str, str]:
        lines = wiring.card_history(self.settings).lines(self.customer)
        return ", ".join(line.total for line in lines), "", ""

    def close(self) -> None:
        if self.standin:
            self.standin.terminate()
            self.standin.wait(10)
            self.standin = None
