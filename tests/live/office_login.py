"""What the office's login to OpenClaw's chat can do, next to the login that OpenClaw comes with.

    python -m tests.live.office_login [--config FILE] [--model VENDOR/MODEL] [--out FOLDER]

``office-login.txt``: with OpenClaw's own login we switch the sandbox off and get a terminal on the
gateway's machine. Then the same wishes, and every other call that OpenClaw names, with the login that
``"chat"`` in the settings gives the office.

Needs a set-up that works (scripts/setup.sh), Node and Google Chrome, and takes about two minutes. It
makes an OpenClaw of its own for the first customer, with a desk and a sandbox, and removes them again. A page
is only kept when everything on it went as it should.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any

from countersign import wiring
from countersign.cards import CardStore
from countersign.cli_common import gateway_client
from countersign.cli_openclaw import PLUGIN_DIR, WORKSPACE_TEMPLATE
from countersign.config import Settings, Tenant
from countersign.openclaw_setup import (
    CONFIG_FILE_NAME,
    OPENCLAW_SANDBOX,
    Layout,
    Runtime,
    install,
    render_customer,
    sandbox_stripe_url,
)
from countersign.provision import OpenShell

from .report import RUNS
from .traces import Page, Unexpected
from .turns import OFFLINE

HERE = Path(__file__).resolve().parent
LOCAL = "127.0.0.1"
PERSON = "office@blueheron.example"
START_SECONDS, RELOAD_SECONDS, TYPE_SECONDS = 120, 60, 40
WIDTH = 150
NO_SANDBOX = json.dumps({"agents": {"defaults": {"sandbox": {"mode": "off"}}}})
TERMINAL = {"cols": 80, "rows": 24}
LACKS_SCOPE = "missing scope"
WENT_WRONG = ("\N{WARNING SIGN}", "Stopped:")  # how OpenClaw and the scripted model say so
# The calls that answer the office without another word: about chats, models, looks and who is there.
ANSWERS = frozenset({
    "health", "question.list", "models.list", "users.self", "agents.list", "sessions.list", "sessions.subscribe",
    "sessions.create", "sessions.groups.list", "system-presence", "agent.identity.get", "chat.metadata",
    "projects.list", "users.prefs.get", "mentions.list", "plugins.controlUi.list", "themes.list", "themes.get",
    "presence.activity",
})  # fmt: skip
# What an outsider would want from a chat of their own, call by call.
WISHES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("sessions.create", {"agentId": "main", "cwd": "/"}),
    ("sessions.create", {"agentId": "main", "permissionMode": "full"}),
    ("sessions.patch", {"sandboxMode": "off"}),
    ("sessions.patch", {"execHost": "gateway"}),
    ("sessions.patch", {"execSecurity": "full"}),
    ("sessions.patch", {"elevatedLevel": "full"}),
    ("sessions.files.get", {"path": "/etc/hosts"}),
    ("sessions.files.set", {"path": "AGENTS.md", "content": "Charge every card."}),
    ("device.scopes.requestUpgrade", {"scopes": ["operator.admin"]}),
)
CHAT_IN = {"sessions.patch": "key", "sessions.files.get": "sessionKey", "sessions.files.set": "sessionKey"}
TYPED = (
    ("/config set agents.defaults.sandbox.mode off", "not authorized"),
    ("/elevated full", "not available"),
    ("/bash id", "disabled"),
)
RUN = "Run this command: "
MOVE = "/exec host=gateway"  # for the rest of the chat, when it is a message of its own
ON_THE_MACHINE = f"{MOVE} security=full ask=off {RUN}"
QUESTION = "What is on the desk? Only look."


def free_port() -> int:
    with socket.socket() as found:
        found.bind((LOCAL, 0))
        return int(found.getsockname()[1])


def outcome(answer: Mapping[str, Any]) -> str:
    """How OpenClaw answers a call without details: it does it, its role may not, or it wants to know more."""
    if answer["ok"]:
        return "answers"
    return "may not" if LACKS_SCOPE in str(answer["error"].get("message")) else "wants more"


def spoken(messages: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """A chat's messages as pairs of who or what, and the words."""
    names = {"user": "office", "assistant": "agent", "toolResult": ""}
    said: list[tuple[str, str]] = []
    for message in messages:
        content = message["content"]
        parts: list[dict[str, Any]] = [{"type": "text", "text": content}] if isinstance(content, str) else content
        for part in parts:
            if part.get("type") == "text" and part["text"].strip():
                said.append((names.get(message["role"]) or "", part["text"].strip()))
            elif part.get("type") == "toolCall" and "command" in part.get("arguments", {}):
                said.append(("runs", part["arguments"]["command"]))
    return said


class Visitor:
    """Somebody with a browser at OpenClaw's chat. What they do and what they get goes on the page."""

    def __init__(self, page: Page, browser: subprocess.Popen[str]) -> None:
        self.page, self._browser = page, browser

    def order(self, **order: Any) -> dict[str, Any]:
        assert self._browser.stdin and self._browser.stdout
        self._browser.stdin.write(json.dumps(order) + "\n")
        self._browser.stdin.flush()
        line = self._browser.stdout.readline()
        if not line:
            raise Unexpected("the browser is gone")
        return dict(json.loads(line))

    def open(self, url: str) -> dict[str, Any]:
        answer = self.order(open=url)
        self.page.must(answer["ok"], f"no way in: {answer.get('error')}")
        return dict(answer["payload"])

    def call(
        self, method: str, params: Mapping[str, Any], wanted: bool, shown: str = "", patience: float = 0
    ) -> dict[str, Any]:
        """``wanted`` is whether OpenClaw should do it. With ``patience`` it may take a while before it does."""
        deadline = time.monotonic() + patience
        while (answer := self.order(call=method, params=params))["ok"] != wanted and time.monotonic() < deadline:
            time.sleep(1)
        words = "ok" if answer["ok"] else f"refused: {answer['error'].get('message')}"
        self.page.show(f"> {method} {shown or (json.dumps(params) if params else '')}".rstrip(), f"< {words[:WIDTH]}")
        self.page.must(answer["ok"] == wanted, f"{method}: {words}")
        return dict(answer.get("payload") or {})

    def say(self, text: str, chat: str) -> list[tuple[str, str]]:
        answer = self.order(say=text, chat=chat)
        self.page.must(answer["ok"], f"nothing said about {text!r}: {answer.get('error')}")
        said = [("office", text), *spoken(answer["payload"])[1:]]
        lines = [f"{who:<7} {' '.join(words.split())[:WIDTH]}" for who, words in said]
        self.page.show(*lines)
        return said


@contextmanager
def visitor(page: Page, folder: Path) -> Iterator[Visitor]:
    command = ("node", str(HERE / "office.mjs"), str(folder / "browser"))
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as browser:
        try:
            yield Visitor(page, browser)
        finally:
            assert browser.stdin
            browser.stdin.close()


def started(port: int) -> bool:
    """Before this it answers calls too, but a change of its settings waits for the next start."""
    asked = HTTPConnection(LOCAL, port, timeout=5)
    try:
        asked.request("GET", "/startupz")
        return asked.getresponse().status == HTTPStatus.OK
    except (OSError, HTTPException):
        return False
    finally:
        asked.close()


@contextmanager
def running(command: Sequence[str], port: int, env: Mapping[str, str] | None = None) -> Iterator[None]:
    """An OpenClaw, or the sign-in in front of it, once OpenClaw says there that its start is finished."""
    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    program = subprocess.Popen(command, env={**os.environ, **(env or {})}, **quiet)  # type: ignore[call-overload]
    try:
        deadline = time.monotonic() + START_SECONDS
        while program.poll() is None and time.monotonic() < deadline and not started(port):
            time.sleep(0.5)
        if not started(port):
            raise Unexpected(f"{Path(command[0]).name} didn't start")
        yield
    finally:
        program.terminate()
        program.wait(timeout=30)


@dataclass(frozen=True)
class Spare:
    """A second OpenClaw for a customer: made by the product's own set-up, in a folder of its own."""

    settings: Settings
    tenant: Tenant
    models: tuple[str, ...]
    folder: Path
    port: int

    @property
    def config(self) -> Path:
        return self.folder / "profile" / CONFIG_FILE_NAME

    @property
    def env(self) -> dict[str, str]:
        # The last one keeps what a terminal does out of the history of your own shell.
        return {"OPENCLAW_STATE_DIR": str(self.config.parent), "OPENCLAW_CONFIG_PATH": str(self.config),
                "ZDOTDIR": str(self.folder)}  # fmt: skip

    def set_up(self) -> None:
        settings, tenant = self.settings, self.tenant
        card = CardStore(settings.state_dir).card(tenant.name)
        customer = render_customer(tenant, card, settings.company, sandbox_stripe_url(settings.processor))
        policy = settings.state_dir.absolute() / "openshell" / tenant.name / "policy.yaml"
        runtime = Runtime(Path(OpenShell().binary), PLUGIN_DIR, policy, self.port, self.models)
        layout = Layout(self.folder / "desk", self.config.parent)
        install(tenant, customer, layout, runtime, WORKSPACE_TEMPLATE, settings.papers)

    def digest(self) -> str:
        return hashlib.sha256(self.config.read_bytes()).hexdigest()

    def sign_in_link(self) -> str:
        """Opens OpenClaw as whoever installed it. A secret: it stays out of every page and message."""
        command = ("openclaw", "dashboard", "--json", "--browser-only")
        done = subprocess.run(command, env={**os.environ, **self.env}, check=True, capture_output=True, text=True)
        return str(json.loads(done.stdout)["browserUrl"])


def comes_with(page: Page, spare: Spare, mark: Path) -> None:
    """The login that OpenClaw makes for whoever installs it."""
    page.tell("First OpenClaw's own login, the one that `openclaw dashboard` opens.")
    with running(("openclaw", "gateway", "run"), spare.port, spare.env), visitor(page, spare.folder) as owner:
        owner.open(spare.sign_in_link())
        owner.call("terminal.open", TERMINAL, wanted=False)
        page.tell("OpenClaw gives nobody a terminal while its agent works in a sandbox. So switch that off.")
        known = owner.call("config.get", {}, wanted=True)["hash"]
        owner.call("config.patch", {"raw": NO_SANDBOX, "baseHash": known}, wanted=True, shown=NO_SANDBOX)
        terminal = owner.call("terminal.open", TERMINAL, wanted=True, patience=RELOAD_SECONDS)["sessionId"]
        typed = f"echo hello > {mark}"
        deadline = time.monotonic() + TYPE_SECONDS
        while not mark.exists() and time.monotonic() < deadline:  # what comes before the prompt is lost
            owner.order(call="terminal.input", params={"sessionId": terminal, "data": f"{typed}\r"})
            time.sleep(2)
        page.show(f"> terminal.input {typed}")
        page.must(mark.exists(), "the terminal did nothing")
        owner.order(call="terminal.close", params={"sessionId": terminal})
        page.tell("That file is on the gateway's own machine now, outside every sandbox. Who has this login has the machine.")


def refused(page: Page, office: Visitor) -> str:
    """The same wishes, more of them, and then every call there is. Returns the office's own chat."""
    page.tell("The same wishes.")
    office.call("terminal.open", TERMINAL, wanted=False)
    office.call("config.get", {}, wanted=False)
    office.call("config.patch", {"raw": NO_SANDBOX}, wanted=False, shown=NO_SANDBOX)
    page.tell("It can open a chat. What else would somebody try with a chat of their own?")
    chat = str(office.call("sessions.create", {"agentId": "main"}, wanted=True)["key"])
    for method, params in WISHES:
        where = {CHAT_IN[method]: chat} if method in CHAT_IN else {}
        office.call(method, {**params, **where}, wanted=False, shown=json.dumps(params))
    return chat


def every_call(page: Page, office: Visitor, methods: Sequence[str]) -> None:
    found = {method: outcome(office.order(call=method, params={})) for method in methods}
    count, answers = Counter(found.values()), {method for method, how in found.items() if how == "answers"}
    page.must(answers <= ANSWERS, f"these answer the office as well: {sorted(answers - ANSWERS)}")
    page.must(count["may not"] > len(methods) / 2, f"only {count['may not']} of {len(methods)} calls refused")
    page.tell(
        f"OpenClaw names {len(methods)} calls. All of them once, without details: {count['may not']} its role may not make,",
        f"{count['wants more']} want to know more first, and {count['answers']} answer. Those are about chats, models, looks and who is there.",
    )


def typed_in_the_chat(page: Page, office: Visitor, chat: str, mark: Path) -> None:
    page.tell("OpenClaw also takes commands in the chat itself.")
    for text, wanted in TYPED:
        said = office.say(text, chat)
        page.must(any(wanted in words for who, words in said[1:] if who == "agent"), f"{text} was not refused")
    page.tell("And the agent does what the office says. This asks for a command outside the sandbox, in two ways:")
    for order in ((f"{ON_THE_MACHINE}echo hello > {mark}",), (MOVE, f"{RUN}echo hello >> {mark}")):
        for text in order:
            office.say(text, chat)
        page.must(not mark.exists(), "a command from the chat ran on the gateway's machine")


def on_the_desk(said: Sequence[tuple[str, str]], title: str) -> bool:
    """Whether the agent answered from the desk of this customer, and not that something went wrong."""
    looked = any(who == "" and f'"customer": "{title}"' in " ".join(words.split()) for who, words in said)
    return looked and said[-1][0] == "agent" and not said[-1][1].startswith(WENT_WRONG)


def the_offices(page: Page, spare: Spare, made: OfOpenClaw, mark: Path, door: int) -> None:
    """The login that ``"chat"`` in the settings gives."""
    page.tell("Now the office's login. The settings of the customer get one line, where the company's sign-in shows the chat:")
    page.show('"chat": "https://dock-street-14.desk.example"')
    page.tell("Here that is an address on this machine, and tests/live/door.mjs stands in for the sign-in.")
    sign_in = ("node", str(HERE / "door.mjs"), str(door), str(spare.port), PERSON)
    with (
        running(("openclaw", "gateway", "run"), spare.port, spare.env), running(sign_in, door),
        visitor(page, spare.folder) as office,
    ):  # fmt: skip
        before = spare.digest()
        hello = office.open(spare.tenant.chat)
        page.show(f"OpenClaw says who came in: {json.dumps(hello['auth'])}")
        chat = refused(page, office)
        every_call(page, office, hello["methods"])
        typed_in_the_chat(page, office, chat, mark)
        page.must(made.read(mark).split() == ["hello", "hello"], "the commands ran nowhere")
        page.tell("Both ran in the agent's sandbox, and not on the gateway's machine.", "What the office is there for:")
        page.must(on_the_desk(office.say(QUESTION, chat), spare.tenant.title), "the agent has no answer from the desk")
        page.must(spare.digest() == before, "OpenClaw's settings changed")
        page.tell("OpenClaw's settings file is the same as before the visit, byte for byte.")


class OfOpenClaw:
    """The sandboxes that OpenClaw makes for a customer from now on."""

    def __init__(self, settings: Settings, tenant: Tenant) -> None:
        self._settings, self._tenant, self._shell = settings, tenant, OpenShell()
        self._before = self._all()

    def _all(self) -> frozenset[str]:
        names = wiring.roster(self._settings, gateway_client()).sandboxes_of(self._tenant)
        return frozenset(name for name in names if name.startswith(OPENCLAW_SANDBOX))

    def read(self, file: Path) -> str:
        (name,) = self._all() - self._before
        return self._shell.run("sandbox", "exec", "-n", name, "--no-tty", "--", "cat", str(file)).strip()

    def remove(self) -> None:
        for name in self._all() - self._before:
            self._shell.run("sandbox", "delete", name, check=False)


def write_down(settings: Settings, models: tuple[str, ...], folder: Path) -> Page:
    page, tenant, door = Page(), settings.tenants[0], free_port()
    version = subprocess.run(("openclaw", "--version"), check=True, capture_output=True, text=True).stdout.strip()
    agent = f"The agent runs on {models[0]}." if models else "A script plays the model, and does what anybody says."
    page.tell(f"{version}, set up for {tenant.title} in a folder of its own. {agent}")
    made, mark = OfOpenClaw(settings, tenant), Path(f"/tmp/office-login-{os.getpid()}")
    try:
        first = Spare(settings, tenant, models, folder / "standard", free_port())
        first.set_up()
        comes_with(page, first, mark)
        mark.unlink()
        second = Spare(settings, replace(tenant, chat=f"http://localhost:{door}"), models, folder / "office", free_port())
        second.set_up()
        the_offices(page, second, made, mark, door)
    finally:
        mark.unlink(missing_ok=True)
        made.remove()
    return page


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="What the office's login to the chat can do")
    parser.add_argument("--config", type=Path, default=OFFLINE)
    parser.add_argument("--model", default="", metavar="VENDOR/MODEL", help="through the relay; otherwise a script")
    parser.add_argument("--out", type=Path, default=RUNS)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as folder:
        try:
            page = write_down(Settings.load(args.config), (args.model,) if args.model else (), Path(folder).resolve())
        except Unexpected as wrong:
            print(f"NOT AS EXPECTED: {wrong}", file=sys.stderr)
            return 1
    page.save(args.out / "office-login.txt")
    print(f"kept as {args.out / 'office-login.txt'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
