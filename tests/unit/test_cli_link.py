"""The `countersign link` command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from countersign.links import LINKS_FILE_NAME, LinkStore

from .commands import run, write_settings

pytestmark = pytest.mark.unit

@pytest.fixture
def config(tmp_path: Path) -> Path:
    return write_settings(tmp_path)


def test_link_is_stable_and_points_at_the_local_page(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "link", "dock-street-14") == 0
    first = capsys.readouterr().out.strip()
    assert run(config, "link", "dock-street-14") == 0
    assert capsys.readouterr().out.strip() == first
    # By name, not by number: a passkey can only be created on a named site.
    assert first.startswith("http://localhost:18991/c/") and "#" not in first
    token = first.rsplit("/", 1)[1]
    store = LinkStore(config.parent / "state" / LINKS_FILE_NAME)
    assert store.tenant_for(token) == "dock-street-14"


def test_an_invite_is_a_link_and_apart_from_it_six_digits(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store, codes = LinkStore(config.parent / "state" / LINKS_FILE_NAME), []
    for _ in range(2):
        assert run(config, "link", "dock-street-14", "--invite", "--base", "https://pay.example.test/") == 0
        url, words = capsys.readouterr().out.splitlines()
        assert url.startswith("https://pay.example.test/c/")
        code, digits = url.split("#invite=")[1], "".join(char for char in words if char.isdecimal())
        assert len(digits) == 6 and digits not in url and "not in the message with the link" in words
        store.consume_invite("dock-street-14", code, digits)
        codes.append(code)
    assert codes[0] != codes[1]


def test_the_link_uses_the_first_listed_page_address(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = json.loads(config.read_text())
    settings["payer_origins"] = ["https://pay.blue-heron.example", "http://localhost:18991"]
    config.write_text(json.dumps(settings))
    assert run(config, "link", "dock-street-14") == 0
    assert capsys.readouterr().out.startswith("https://pay.blue-heron.example/c/")


def test_plain_http_on_the_network_is_refused(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "link", "dock-street-14", "--base", "http://192.168.1.20:18991") == 1
    assert "https" in capsys.readouterr().err


def test_unknown_customer_is_an_error(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(config, "link", "nobody") == 1
    assert "nobody" in capsys.readouterr().err
