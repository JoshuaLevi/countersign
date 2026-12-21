"""The `countersign link` command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from countersign import cli
from countersign.links import LINKS_FILE_NAME, LinkStore

pytestmark = pytest.mark.unit

CONFIG = {
    "state_dir": "state",
    "agent_binaries": ["/usr/bin/bash"],
    "statement_ttl_seconds": 600,
    "supplier": {"host": "host.docker.internal", "port": 18990, "local_url": "http://127.0.0.1:18990"},
    "tenants": [
        {"name": "customer-a", "sandbox": "job-a", "account": "acct-a", "title": "Brightside Dental"},
    ],
}


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "countersign.json"
    path.write_text(json.dumps(CONFIG))
    return path


def run(config: Path, *args: str) -> int:
    return cli.main(["--config", str(config), *args])


def test_link_is_stable_and_points_at_the_local_page(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "link", "customer-a") == 0
    first = capsys.readouterr().out.strip()
    assert run(config, "link", "customer-a") == 0
    assert capsys.readouterr().out.strip() == first
    # By name, not by number: a passkey can only be created on a named site.
    assert first.startswith("http://localhost:18991/c/") and "#" not in first
    token = first.rsplit("/", 1)[1]
    store = LinkStore(config.parent / "state" / LINKS_FILE_NAME)
    assert store.tenant_for(token) == "customer-a"


def test_invite_link_carries_a_fresh_one_time_code(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(config, "link", "customer-a", "--invite", "--base", "https://pay.example.test/")
    first = capsys.readouterr().out.strip()
    run(config, "link", "customer-a", "--invite", "--base", "https://pay.example.test/")
    second = capsys.readouterr().out.strip()
    assert first.startswith("https://pay.example.test/c/")
    code_one, code_two = first.split("#invite=")[1], second.split("#invite=")[1]
    assert code_one != code_two
    store = LinkStore(config.parent / "state" / LINKS_FILE_NAME)
    assert store.consume_invite("customer-a", code_one)
    assert not store.consume_invite("customer-a", code_one)


def test_the_link_uses_the_first_listed_page_address(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = json.loads(config.read_text())
    settings["payer_origins"] = ["https://pay.harbor-it.example", "http://localhost:18991"]
    config.write_text(json.dumps(settings))
    assert run(config, "link", "customer-a") == 0
    assert capsys.readouterr().out.startswith("https://pay.harbor-it.example/c/")


def test_plain_http_on_the_network_is_refused(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "link", "customer-a", "--base", "http://192.168.1.20:18991") == 1
    assert "https" in capsys.readouterr().err


def test_unknown_customer_is_an_error(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "link", "nobody") == 1
    assert "nobody" in capsys.readouterr().err
