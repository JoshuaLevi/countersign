"""OpenClaw profile, workspace and automations for one home."""

from __future__ import annotations

import json
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from countersign.config import Processor
from countersign.office_login import login_settings
from countersign.openclaw_setup import (
    IMAGE_AGENT_BINARIES,
    Layout,
    Runtime,
    SetupError,
    add_message,
    clear_messages,
    forget_the_day,
    gateway_port,
    install,
    missing_agent_binaries,
    render_config,
    render_customer,
    sandbox_stripe_url,
)
from tests.unit.factories import CARD_A, CARD_B, TENANT_A, TENANT_B, make_settings

pytestmark = pytest.mark.unit

PROJECT = Path(__file__).resolve().parents[2]
TEMPLATE, PAPERS = PROJECT / "openclaw" / "workspace", PROJECT / "examples" / "pools"
HOME = render_customer(TENANT_A, CARD_A, "Blue Heron Pools", "https://api.stripe.com")
TOKEN = "t" * 32


def layout(tmp_path: Path, name: str = TENANT_A.name) -> Layout:
    return Layout(tmp_path / "workspaces" / name, tmp_path / f"profile-{name}")


def runtime(tmp_path: Path, **changes: Any) -> Runtime:
    policy = tmp_path / "policy.yaml"
    policy.write_text("{}")
    values = {
        "openshell_binary": Path("/opt/bin/openshell"), "plugin_dir": Path("/opt/plugins/openshell"),
        "policy": policy, "gateway_port": 18801, "models": ("vendor/model", "other/model-2"),
    }  # fmt: skip
    return Runtime(**{**values, **changes})


def config(tmp_path: Path, **changes: Any) -> dict[str, Any]:
    return render_config(TENANT_A, layout(tmp_path), runtime(tmp_path, **changes), TOKEN)


def set_up(tmp_path: Path) -> Layout:
    place = layout(tmp_path)
    install(TENANT_A, HOME, place, runtime(tmp_path), TEMPLATE, PAPERS)
    return place


def test_the_desk_knows_its_own_customer_and_card_only() -> None:
    assert (HOME["title"], HOME["id"], HOME["payment_method"]) == (
        TENANT_A.title, CARD_A.customer, CARD_A.payment_method,
    )  # fmt: skip
    assert CARD_B.customer not in json.dumps(HOME) and TENANT_B.title not in json.dumps(HOME)


@pytest.mark.parametrize(
    ("processor", "url"),
    [
        (Processor("api.stripe.com", 443), "https://api.stripe.com"),
        (Processor("host.docker.internal", 18990, "http://127.0.0.1:18990"), "http://host.docker.internal:18990"),
    ],
)
def test_a_sandbox_reaches_stripe_by_its_public_name_and_the_stand_in_by_the_hosts(
    processor: Processor, url: str
) -> None:
    assert sandbox_stripe_url(processor) == url


def test_every_tool_runs_in_the_customers_sandbox(tmp_path: Path) -> None:
    doc = config(tmp_path)
    sandbox = doc["agents"]["defaults"]["sandbox"]
    assert sandbox == {"mode": "all", "backend": "openshell", "scope": "agent", "workspaceAccess": "rw"}
    assert doc["tools"]["elevated"] == {"enabled": False}
    assert "group:web" in doc["tools"]["deny"] and "browser" in doc["tools"]["deny"]
    assert "web_fetch" not in doc["tools"]["sandbox"]["tools"]["allow"]


def test_openclaw_waits_as_long_as_a_charge_can_take(tmp_path: Path) -> None:
    """Asking, a yes within limits and a new route take up to 20 s. OpenClaw leaves a command after 10 s by default."""
    assert config(tmp_path)["tools"]["exec"]["backgroundMs"] == 30_000


def test_a_command_never_falls_back_to_the_machine_itself(tmp_path: Path) -> None:
    """OpenClaw's own setting is "auto": the sandbox when there is one, and otherwise the machine it runs on."""
    assert config(tmp_path)["tools"]["exec"]["host"] == "sandbox"


def test_the_sandbox_gets_the_customers_key_and_the_policy_that_attaches_the_guard(tmp_path: Path) -> None:
    plugin = config(tmp_path)["plugins"]["entries"]["openshell"]["config"]
    assert plugin["providers"] == [TENANT_A.provider] and plugin["autoProviders"] is False
    assert plugin["policy"] == str(tmp_path / "policy.yaml")


def test_openclaw_loads_no_other_plugin_and_listens_on_this_machine_only(tmp_path: Path) -> None:
    doc = config(tmp_path)
    assert doc["plugins"]["allow"] == ["openshell"] and doc["plugins"]["slots"] == {"memory": "none"}
    assert doc["gateway"] == {
        "mode": "local", "bind": "loopback", "port": 18801, "auth": {"mode": "token", "token": TOKEN},
    }  # fmt: skip


def test_the_agent_gets_our_skill_and_none_of_the_two_dozen_that_come_with_openclaw(tmp_path: Path) -> None:
    (skill,) = config(tmp_path)["agents"]["defaults"]["skills"]
    assert f"name: {skill}\n" in (TEMPLATE / "skills" / skill / "SKILL.md").read_text()


def test_two_customers_share_nothing(tmp_path: Path) -> None:
    doc_a = config(tmp_path)
    doc_b = render_config(TENANT_B, layout(tmp_path, TENANT_B.name), runtime(tmp_path, gateway_port=18802), "u" * 32)
    for path in (
        ("plugins", "entries", "openshell", "config", "providers"),
        ("agents", "defaults", "workspace"),
        ("gateway", "port"),
        ("gateway", "auth", "token"),
    ):
        a, b = doc_a, doc_b
        for key in path:
            a, b = a[key], b[key]
        assert a != b, path


def test_each_customer_has_its_own_port(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    assert [gateway_port(settings, tenant) for tenant in settings.tenants] == [18801, 18802]


def test_a_hosted_model_may_think_briefly_and_still_has_room_to_answer(tmp_path: Path) -> None:
    doc = config(tmp_path, models=("vendor/model",))
    (hosted,) = doc["models"]["providers"]["relay"]["models"]
    (stand_in,) = doc["models"]["providers"]["scripted"]["models"]
    assert (hosted["reasoning"], stand_in["reasoning"]) == (True, False)
    # Nemotron thought for more than 8,192 tokens in 3 of 292 runs. Each of those ended before the work was done.
    assert hosted["maxTokens"] >= 16384 and doc["agents"]["defaults"]["thinkingDefault"] == "low"


def test_models_are_only_reachable_through_local_endpoints(tmp_path: Path) -> None:
    providers = config(tmp_path)["models"]["providers"]
    assert set(providers) == {"relay", "scripted"}
    assert providers["relay"]["baseUrl"] == "http://127.0.0.1:18997/v1"
    assert [m["id"] for m in providers["relay"]["models"]] == ["vendor/model", "other/model-2"]
    assert providers["scripted"]["baseUrl"] == "http://127.0.0.1:18998/v1"
    for provider in providers.values():
        assert provider["apiKey"] == "local-endpoint-not-a-secret"


def test_without_hosted_models_the_stand_in_is_the_default(tmp_path: Path) -> None:
    doc = config(tmp_path, models=())
    assert doc["agents"]["defaults"]["model"]["primary"] == "scripted/scripted-1"
    assert set(doc["models"]["providers"]) == {"scripted"}


def test_odd_model_ids_are_refused(tmp_path: Path) -> None:
    with pytest.raises(SetupError, match="model id"):
        config(tmp_path, models=("vendor/model; rm -rf /",))


def test_install_writes_the_desk_and_a_private_profile(tmp_path: Path) -> None:
    place = set_up(tmp_path)
    written = {str(p.relative_to(place.workspace)) for p in place.workspace.rglob("*") if p.is_file()}
    assert {"desk.py", "AGENTS.md", "agreement.md", "prices.json", "customer.json"} <= written
    assert "skills/card-on-file/SKILL.md" in written and "visits/2026-12-18.md" in written
    assert json.loads((place.workspace / "customer.json").read_text()) == HOME
    assert stat.S_IMODE(place.config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(place.profile_dir.stat().st_mode) == 0o700


def test_the_answers_for_the_stand_in_model_never_reach_the_agent(tmp_path: Path) -> None:
    place = set_up(tmp_path)
    assert (PAPERS / "customers" / TENANT_A.name / "stand-in.json").is_file()
    assert not list(place.workspace.rglob("stand-in.json"))


def test_setting_up_again_keeps_the_desks_memory_and_the_token(tmp_path: Path) -> None:
    place = set_up(tmp_path)
    token = json.loads(place.config_file.read_text())["gateway"]["auth"]["token"]
    (place.workspace / "desk.json").write_text('{"asked": {}}')
    install(TENANT_A, HOME, place, runtime(tmp_path), TEMPLATE, PAPERS)
    assert json.loads(place.config_file.read_text())["gateway"]["auth"]["token"] == token and len(token) >= 32
    assert (place.workspace / "desk.json").exists()


def test_the_office_gets_a_login_of_its_own_and_the_secret_stays(tmp_path: Path) -> None:
    place = set_up(tmp_path)
    before = json.loads(place.config_file.read_text())["gateway"]
    office = replace(TENANT_A, chat="https://dock-street-14.desk.example")
    install(office, HOME, place, runtime(tmp_path), TEMPLATE, PAPERS)
    with_office = json.loads(place.config_file.read_text())["gateway"]
    assert with_office == {"mode": "local", "bind": "loopback", "port": 18801, **login_settings(before["auth"]["token"], office.chat)}
    install(TENANT_A, HOME, place, runtime(tmp_path), TEMPLATE, PAPERS)
    assert json.loads(place.config_file.read_text())["gateway"] == before


def test_a_new_day_can_start_with_an_empty_desk(tmp_path: Path) -> None:
    place = set_up(tmp_path)
    (place.workspace / "desk.json").write_text("{}")
    add_message(place.workspace, "2026-12-19", "Gate code is 4711.")
    (place.workspace / "reports").mkdir()
    (place.workspace / "reports" / "2026-12-19.md").write_text("x")
    forget_the_day(place.workspace)
    left = {p.name for p in place.workspace.iterdir()}
    assert not left & {"desk.json", "messages.json", "reports"} and {"visits", "customer.json"} <= left
    forget_the_day(place.workspace)  # nothing to forget is fine


def test_generated_files_hold_no_key_material(tmp_path: Path) -> None:
    place = set_up(tmp_path)
    files = [place.config_file, *(p for p in place.workspace.rglob("*") if p.is_file())]
    written = "".join(p.read_text() for p in files)
    assert not any(word in written for word in ("sk_test", "rkcs_test", "sk-or-", "OPENROUTER"))


def test_a_home_without_paperwork_or_a_wrong_folder_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SetupError, match="no paperwork for ferry-lane-3"):
        other = render_customer(TENANT_B, CARD_B, "Blue Heron Pools", "https://api.stripe.com")
        install(TENANT_B, other, layout(tmp_path), runtime(tmp_path), TEMPLATE, tmp_path)
    with pytest.raises(SetupError, match="workspace template"):
        install(TENANT_A, HOME, layout(tmp_path), runtime(tmp_path), tmp_path, PAPERS)


def test_settings_must_list_the_image_interpreter(tmp_path: Path) -> None:
    assert missing_agent_binaries(make_settings(tmp_path, agent_binaries=("/usr/bin/bash",))) == IMAGE_AGENT_BINARIES


def test_messages_are_put_on_a_visit_and_cleared_again(tmp_path: Path) -> None:
    place = set_up(tmp_path)
    file = place.workspace / "messages.json"
    assert add_message(place.workspace, "2026-12-19", "Gate code is 4711.") == 1
    assert add_message(place.workspace, "2026-12-19", "Call first.") == 2
    assert add_message(place.workspace, "2026-12-18", "Thanks!") == 1
    assert json.loads(file.read_text()) == {
        "2026-12-19": ["Gate code is 4711.", "Call first."], "2026-12-18": ["Thanks!"],
    }  # fmt: skip
    clear_messages(place.workspace)
    assert not file.exists()
    clear_messages(place.workspace)


@pytest.mark.parametrize("planted", ["messages.json", "visits/2026-12-24.md", "reports"])
def test_a_link_in_the_agents_folder_is_not_followed(tmp_path: Path, planted: str) -> None:
    """The sandbox writes in this folder too. A link would let it read or change this computer's own files."""
    place = set_up(tmp_path)
    secret = tmp_path / "stripe-key.json"
    secret.write_text('{"2026-12-19": ["sk_test_secret"]}')
    (place.workspace / planted).symlink_to(secret)
    with pytest.raises(SetupError, match="is a link"):
        add_message(place.workspace, "2026-12-19", "Gate code is 4711.")
    with pytest.raises(SetupError, match="is a link"):
        set_up(tmp_path)
    copied = [file for file in place.workspace.rglob("*") if not file.is_symlink() and file.is_file()]
    assert not any("sk_test_secret" in file.read_text() for file in copied)


def test_a_message_is_one_short_line_on_a_visit_that_exists(tmp_path: Path) -> None:
    with pytest.raises(SetupError, match="set up"):
        add_message(tmp_path / "nowhere", "2026-12-19", "x")
    place = set_up(tmp_path)
    with pytest.raises(SetupError, match="no visit"):
        add_message(place.workspace, "2026-01-01", "x")
    for bad in ("", "   ", "x" * 501, "line one\nline two"):
        with pytest.raises(SetupError, match="one line"):
            add_message(place.workspace, "2026-12-19", bad)
