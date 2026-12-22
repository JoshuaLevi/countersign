"""Setting up from the command line: Stripe, the guard, sandboxes and the gateway's file."""

from __future__ import annotations

import io
import json
import shlex
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from countersign import cli_setup, wiring
from countersign.cards import CardStore
from countersign.config import Processor, Settings
from countersign.gateway import GatewayAddress
from countersign.guard.trust import GatewayTrust, load_trust
from countersign.signing_base import b64url_encode
from countersign.storage import MandateStore
from countersign.stripe.keys import load_key, save_key

from .commands import cards_on_file, run, write_settings
from .factories import CARD_A, TENANT_A
from .test_stripe_setup import CardDesk
from .worlds import World

pytestmark = pytest.mark.unit

KEY = "sk_test_0123456789"
OFFLINE = {"host": "host.openshell.internal", "port": 18990, "local_url": "http://127.0.0.1:18990"}
TRUST = GatewayTrust("openshell-gateway:openshell", "kid-1", b64url_encode(b"k" * 32))


@pytest.fixture
def config(tmp_path: Path) -> Path:
    return write_settings(tmp_path)


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    here = GatewayAddress("127.0.0.1:17670", *(tmp_path / name for name in ("ca", "crt", "key")))
    monkeypatch.setattr(GatewayAddress, "from_openshell_cli", staticmethod(lambda: here))
    monkeypatch.setattr(cli_setup, "fetch_trust", lambda address: TRUST)


def test_stripe_setup_keeps_the_key_and_shows_only_the_cards(
    config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stripe = CardDesk()
    monkeypatch.setattr(wiring, "stripe_client", lambda settings: stripe)
    source = tmp_path / ".env.stripe"
    source.write_text(f"STRIPE_TEST_KEY={KEY}\n")
    assert run(config, "stripe-setup", "--key-file", str(source)) == 0
    shown = capsys.readouterr().out
    assert load_key(tmp_path / "state") == KEY and KEY not in shown
    assert f"{TENANT_A.name}: Visa ending 4242, USD" in shown
    first = CardStore(tmp_path / "state").card(TENANT_A.name)
    assert run(config, "stripe-setup", "--fresh") == 0  # the key is on file already
    assert CardStore(tmp_path / "state").card(TENANT_A.name) != first


def test_a_new_card_ends_the_standing_permission_that_was_signed_for_the_old_one(
    config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(wiring, "stripe_client", lambda settings: CardDesk())
    save_key(tmp_path / "state", KEY)
    store = MandateStore(tmp_path / "state" / "mandates")
    world = World(tmp_path / "state")
    world.allow_in_advance()
    assert run(config, "stripe-setup") == 0 and store.signed(TENANT_A.name) is not None
    assert run(config, "stripe-setup", "--fresh") == 0 and store.signed(TENANT_A.name) is None
    assert "standing permission withdrawn" in capsys.readouterr().out
    assert "mandate_withdrawn" in (tmp_path / "state" / wiring.PAYER_LEDGER_NAME).read_text()


def test_the_offline_set_up_goes_with_offline_settings_only(
    config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(config, "stripe-setup", "--offline") == 1
    assert run(config, "stripe-setup") == 1
    errors = capsys.readouterr().err
    assert "local stand-in" in errors and "--key-file" in errors
    offline = write_settings(tmp_path, processor=OFFLINE)
    assert run(offline, "stripe-setup", "--offline") == 0
    key = load_key(tmp_path / "state")
    assert run(offline, "stripe-setup", "--offline") == 0
    assert load_key(tmp_path / "state") == key  # running sandboxes hold it


def test_a_company_with_a_stand_in_can_go_to_stripe_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Everything stays the same but Stripe, and the state: cards and evidence of one are nothing to the other."""
    monkeypatch.chdir(tmp_path)
    offline = write_settings(tmp_path, processor=OFFLINE)
    assert run(offline, "at-stripe") == 0
    moved = Path(capsys.readouterr().out.strip())
    assert moved == tmp_path / "run" / f"{offline.stem}.stripe.json"
    before, after = Settings.load(offline), Settings.load(moved)
    assert after.processor == Processor("api.stripe.com", 443) and after.state_dir != before.state_dir
    assert replace(after, processor=before.processor, state_dir=before.state_dir) == before
    assert run(moved, "at-stripe") == 1 and "no stand-in" in capsys.readouterr().err


def test_a_real_key_is_not_used_for_the_stand_in(tmp_path: Path) -> None:
    save_key(tmp_path / "state", KEY)
    assert run(write_settings(tmp_path, processor=OFFLINE), "stripe-setup", "--offline") == 0
    assert load_key(tmp_path / "state") != KEY


def test_guard_setup_makes_a_certificate_and_remembers_the_gateway(
    config: Path, tmp_path: Path, gateway: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(config, "guard-setup", "--address", "192.0.2.10") == 0
    assert load_trust(tmp_path / "state") == TRUST
    shown = capsys.readouterr().out
    assert "192.0.2.10:18995" in shown and TRUST.issuer in shown


def test_the_gateway_block_is_added_once_and_removed_cleanly(
    config: Path, gateway: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = '[openshell]\nversion = 2\n\n[openshell.gateway]\ncompute_driver = "docker"\n'

    def block(action: str, text: str = before) -> tuple[int, str]:
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        code = run(config, "gateway-block", action, "--socket", "/tmp/run/interceptor.sock")
        return code, capsys.readouterr().out

    assert block("add")[0] == 1  # the guard has no address yet
    assert run(config, "guard-setup", "--address", "192.0.2.10") == 0
    capsys.readouterr()
    _, once = block("add")
    _, twice = block("add", once)
    assert once == twice and before in once
    doc = tomllib.loads(once)["openshell"]
    assert doc["gateway"]["compute_driver"] == "docker"
    assert doc["gateway"]["interceptors"][0]["failure_policy"] == "fail_closed"
    assert doc["supervisor"]["middleware"][0]["grpc_endpoint"] == "https://192.0.2.10:18995"
    assert block("check", once)[0] == 0 and block("check")[0] == 1
    assert block("remove", once)[1].rstrip("\n") == before.rstrip("\n")
    _, only = block("only")
    assert only in once and "compute_driver" not in only


def test_the_scripts_ask_where_the_gateway_is(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPENSHELL_GATEWAY_TOML", "/srv/gateway.toml")
    monkeypatch.setenv("OPENSHELL_GATEWAY_RESTART", "service gateway restart")
    assert run(config, "gateway-block", "where") == 0
    assert capsys.readouterr().out == "/srv/gateway.toml\nservice gateway restart\n"


def test_show_prints_what_the_scripts_need_and_no_key(
    config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(config, "show", TENANT_A.name) == 1  # no card yet
    cards_on_file(tmp_path)
    save_key(tmp_path / "state", KEY)
    capsys.readouterr()
    assert run(config, "show", TENANT_A.name) == 0
    shown = capsys.readouterr().out
    values = dict(shlex.split(line)[0].split("=", 1) for line in shown.splitlines())
    assert values["TITLE"] == "14 Dock Street" and values["STRIPE_CUSTOMER"] == CARD_A.customer
    assert Path(values["POLICY_FILE"]).is_absolute() and KEY not in shown


def test_a_sandbox_is_only_made_for_a_customer_with_a_card(
    config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    made: list[Any] = []
    monkeypatch.setattr(cli_setup, "provision", lambda cli, settings, tenant, key, image: made.append((tenant.name, key)))
    monkeypatch.setattr(cli_setup, "teardown", lambda cli, tenant: made.append(("removed", tenant.name)))
    assert run(config, "provision", TENANT_A.name) == 1 and made == []
    cards_on_file(tmp_path)
    save_key(tmp_path / "state", KEY)
    assert run(config, "provision", TENANT_A.name) == 0
    assert run(config, "teardown", TENANT_A.name) == 0
    assert made == [(TENANT_A.name, KEY), ("removed", TENANT_A.name)]
    assert KEY not in capsys.readouterr().out


def test_a_missing_settings_file_is_an_error_not_a_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(tmp_path / "absent.json", "ledger") == 1
    assert "cannot read settings" in capsys.readouterr().err


def test_the_offline_settings_in_the_repository_match_the_real_ones() -> None:
    root = Path(__file__).resolve().parents[2]
    real, offline = (
        json.loads((root / name).read_text()) for name in ("countersign.json", "countersign.offline.json")
    )
    differing = {key for key in real | offline if real.get(key) != offline.get(key)}
    assert differing == {"state_dir", "processor"} and offline["processor"] == OFFLINE
    assert real["processor"] == {"host": "api.stripe.com", "port": 443}
