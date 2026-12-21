"""The gateway registration block."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from countersign.interceptor.dispatch import BINDINGS
from countersign.interceptor.registration import (
    RegistrationError,
    is_registered,
    render_block,
    strip_block,
)

pytestmark = pytest.mark.unit

SOCKET = Path("/abs/run/interceptor.sock")
ORIGINAL = '[openshell]\nversion = 2\n\n[openshell.gateway]\ncompute_driver = "docker"\n'


def test_block_is_valid_toml_with_every_binding() -> None:
    doc = tomllib.loads(ORIGINAL + render_block(SOCKET))
    (interceptor,) = doc["openshell"]["gateway"]["interceptors"]
    assert interceptor["name"] == "payer-signature"
    assert interceptor["grpc_endpoint"] == "unix:///abs/run/interceptor.sock"
    assert interceptor["failure_policy"] == "fail_closed"
    assert interceptor["binding_policy"] == "allowlist"
    assert [b["rpc"] for b in interceptor["bindings"]] == [binding.rpc for binding in BINDINGS]
    approve = interceptor["bindings"][0]
    assert approve["phases"] == ["validate"] and approve["failure_policy"] == "fail_closed"
    observe = interceptor["bindings"][-1]
    assert observe["phases"] == ["post_commit"] and observe["failure_policy"] == "fail_open"


def test_register_then_strip_restores_the_original_text() -> None:
    registered = ORIGINAL + render_block(SOCKET)
    assert is_registered(registered) and not is_registered(ORIGINAL)
    assert strip_block(registered) == ORIGINAL
    assert strip_block(ORIGINAL) == ORIGINAL


def test_relative_or_odd_socket_paths_are_refused() -> None:
    with pytest.raises(RegistrationError):
        render_block(Path("run/interceptor.sock"))
    with pytest.raises(RegistrationError):
        render_block(Path('/abs/"x".sock'))
