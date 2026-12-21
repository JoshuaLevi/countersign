"""Capability links for the payer page."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from countersign.links import LinkError, LinkStore

pytestmark = pytest.mark.unit


def test_page_token_is_stable_private_and_per_customer(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    store = LinkStore(path)
    token = store.page_token("customer-a")
    assert len(token) >= 40 and store.page_token("customer-a") == token
    assert LinkStore(path).page_token("customer-a") == token
    assert store.page_token("customer-b") != token
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_token_resolves_to_its_customer_only(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "links.json")
    token_a, token_b = store.page_token("customer-a"), store.page_token("customer-b")
    assert store.tenant_for(token_a) == "customer-a"
    assert store.tenant_for(token_b) == "customer-b"
    assert store.tenant_for("guess") is None and store.tenant_for("") is None


def test_invite_works_exactly_once_and_only_for_its_customer(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "links.json")
    code = store.new_invite("customer-a")
    assert not store.consume_invite("customer-b", code)
    assert not store.consume_invite("customer-a", "wrong")
    assert store.consume_invite("customer-a", code)
    assert not store.consume_invite("customer-a", code)


def test_invite_codes_are_not_stored_in_the_clear(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    code = LinkStore(path).new_invite("customer-a")
    assert code not in path.read_text()


def test_new_invite_keeps_the_page_token(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "links.json")
    token = store.page_token("customer-a")
    first, second = store.new_invite("customer-a"), store.new_invite("customer-a")
    assert store.page_token("customer-a") == token
    assert store.consume_invite("customer-a", second) and store.consume_invite("customer-a", first)


def test_broken_link_file_is_an_error_not_an_open_door(tmp_path: Path) -> None:
    path = tmp_path / "links.json"
    path.write_text("{broken")
    with pytest.raises(LinkError):
        LinkStore(path).tenant_for("anything")
