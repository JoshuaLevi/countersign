"""OpenClaw profile and workspace generation."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from countersign.openclaw_setup import (
    IMAGE_AGENT_BINARIES,
    Layout,
    Runtime,
    SetupError,
    Ticket,
    install,
    load_ticket,
    missing_agent_binaries,
    render_config,
    render_ticket,
    set_ticket_notes,
)
from tests.unit.factories import TENANT_A, TENANT_B, make_settings

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "openclaw" / "workspace"
TICKETS = ROOT / "openclaw" / "tickets.json"
CARD = Ticket("ticket-1001", "norvik-n14-2023", "Replace the laptop SSD.", "Brightside Dental, 12 Dock Street")
RUNTIME = Runtime(Path("/opt/bin/openshell"), Path("/opt/plugins/openshell"), ("vendor/model", "other/model-2"))


def layout(tmp_path: Path) -> Layout:
    return Layout(tmp_path / "workspaces" / "customer-a", tmp_path / "profile-a")


def test_shipped_tickets_file_has_a_card_for_each_demo_customer() -> None:
    card_a, card_b = load_ticket(TICKETS, TENANT_A), load_ticket(TICKETS, TENANT_B)
    assert card_a.reference == "ticket-1001" and card_a.device == "norvik-n14-2023"
    assert card_b.reference == "ticket-1002" and card_a.deliver_to != card_b.deliver_to
    assert card_a.deliver_to.startswith("Brightside Dental") and card_b.deliver_to.startswith("Ferry Lane")


def test_ticket_tells_the_helper_its_own_account_only() -> None:
    ticket = render_ticket(TENANT_A, CARD)
    assert ticket["account"] == "acct-a" and ticket["supplier_url"] == "http://host.docker.internal:18990"
    assert ticket["title"] == TENANT_A.title and "acct-b" not in json.dumps(ticket)


def test_config_confines_every_tool_to_the_customers_sandbox(tmp_path: Path) -> None:
    config = render_config(TENANT_A, layout(tmp_path), RUNTIME)
    sandbox = config["agents"]["defaults"]["sandbox"]
    assert sandbox == {"mode": "all", "backend": "openshell", "scope": "agent", "workspaceAccess": "rw"}
    assert config["tools"]["elevated"] == {"enabled": False}
    assert "group:web" in config["tools"]["deny"] and "browser" in config["tools"]["deny"]
    assert "web_fetch" not in config["tools"]["sandbox"]["tools"]["allow"]
    plugin = config["plugins"]["entries"]["openshell"]["config"]
    assert plugin["providers"] == ["supplier-acct-a"] and plugin["autoProviders"] is False
    # No policy file: supplier access comes only from the customer's provider profile.
    assert "policy" not in plugin
    assert config["agents"]["defaults"]["model"]["primary"] == "relay/vendor/model"


def test_two_customers_get_different_credentials_and_workspaces(tmp_path: Path) -> None:
    config_a = render_config(TENANT_A, layout(tmp_path), RUNTIME)
    other = Layout(tmp_path / "workspaces" / "customer-b", tmp_path / "profile-b")
    config_b = render_config(TENANT_B, other, RUNTIME)
    providers = [c["plugins"]["entries"]["openshell"]["config"]["providers"] for c in (config_a, config_b)]
    assert providers == [["supplier-acct-a"], ["supplier-acct-b"]]
    assert config_a["agents"]["defaults"]["workspace"] != config_b["agents"]["defaults"]["workspace"]


def test_models_are_only_reachable_through_local_endpoints(tmp_path: Path) -> None:
    providers = render_config(TENANT_A, layout(tmp_path), RUNTIME)["models"]["providers"]
    assert set(providers) == {"relay", "scripted"}
    assert providers["relay"]["baseUrl"] == "http://127.0.0.1:18997/v1"
    assert [m["id"] for m in providers["relay"]["models"]] == ["vendor/model", "other/model-2"]
    assert providers["scripted"]["baseUrl"] == "http://127.0.0.1:18998/v1"
    for provider in providers.values():
        assert provider["apiKey"] == "local-endpoint-not-a-secret"


def test_without_hosted_models_the_stand_in_is_the_default(tmp_path: Path) -> None:
    runtime = Runtime(RUNTIME.openshell_binary, RUNTIME.plugin_dir)
    config = render_config(TENANT_A, layout(tmp_path), runtime)
    assert config["agents"]["defaults"]["model"]["primary"] == "scripted/scripted-1"
    assert set(config["models"]["providers"]) == {"scripted"}


def test_odd_model_ids_are_refused(tmp_path: Path) -> None:
    runtime = Runtime(RUNTIME.openshell_binary, RUNTIME.plugin_dir, ("vendor/model; rm -rf /",))
    with pytest.raises(SetupError, match="model id"):
        render_config(TENANT_A, layout(tmp_path), runtime)


def test_install_writes_workspace_and_private_config(tmp_path: Path) -> None:
    place = layout(tmp_path)
    install(TENANT_A, CARD, place, RUNTIME, TEMPLATE)
    install(TENANT_A, CARD, place, RUNTIME, TEMPLATE)  # safe to repeat
    assert (place.workspace / "parts.py").is_file() and (place.workspace / "AGENTS.md").is_file()
    assert (place.workspace / "skills" / "parts-supplier" / "SKILL.md").is_file()
    assert json.loads((place.workspace / "ticket.json").read_text())["reference"] == "ticket-1001"
    assert stat.S_IMODE(place.config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(place.profile_dir.stat().st_mode) == 0o700
    assert json.loads(place.config_file.read_text())["agents"]["defaults"]["workspace"] == str(place.workspace)


def test_generated_files_hold_no_key_material(tmp_path: Path) -> None:
    place = layout(tmp_path)
    install(TENANT_A, CARD, place, RUNTIME, TEMPLATE)
    written = "".join(p.read_text() for p in [place.config_file, *place.workspace.rglob("*")] if p.is_file())
    assert "sk-or-" not in written and "OPENROUTER" not in written


def test_missing_ticket_or_template_is_refused(tmp_path: Path) -> None:
    tickets = tmp_path / "tickets.json"
    tickets.write_text(json.dumps({"default_deliver_to": "x", "tickets": {}}))
    with pytest.raises(SetupError, match="no ticket for customer-a"):
        load_ticket(tickets, TENANT_A)
    tickets.write_text(json.dumps({"default_deliver_to": "x", "tickets": {"customer-a": {"reference": "bad ref", "device": "v", "work": "w"}}}))
    with pytest.raises(SetupError, match="reference"):
        load_ticket(tickets, TENANT_A)
    with pytest.raises(SetupError, match="template"):
        install(TENANT_A, CARD, layout(tmp_path), RUNTIME, tmp_path)


def test_settings_must_list_the_image_interpreter(tmp_path: Path) -> None:
    assert missing_agent_binaries(make_settings(tmp_path)) == IMAGE_AGENT_BINARIES


def test_notes_are_added_to_the_ticket_without_touching_the_rest(tmp_path: Path) -> None:
    where = layout(tmp_path)
    install(TENANT_A, CARD, where, RUNTIME, TEMPLATE)
    before = json.loads((where.workspace / "ticket.json").read_text())
    assert "notes" not in before
    set_ticket_notes(where.workspace, ("Customer called: please keep the old pads.",))
    after = json.loads((where.workspace / "ticket.json").read_text())
    assert after == {**before, "notes": ["Customer called: please keep the old pads."]}
    set_ticket_notes(where.workspace, ())
    assert json.loads((where.workspace / "ticket.json").read_text()) == before


def test_ticket_notes_must_be_short_plain_text(tmp_path: Path) -> None:
    where = layout(tmp_path)
    with pytest.raises(SetupError, match="no ticket"):
        set_ticket_notes(where.workspace, ("x",))
    install(TENANT_A, CARD, where, RUNTIME, TEMPLATE)
    for bad in ("", "   ", "x" * 501, "line one\nline two"):
        with pytest.raises(SetupError, match="note"):
            set_ticket_notes(where.workspace, (bad,))
