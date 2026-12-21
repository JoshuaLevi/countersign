"""The block that registers the interceptor and the guard with the gateway."""

from __future__ import annotations

import dataclasses
import tomllib
from pathlib import Path

import pytest

from countersign.interceptor.dispatch import BINDINGS
from countersign.registration import (
    GuardEndpoint,
    RegistrationError,
    is_registered,
    render_block,
    strip_block,
)

pytestmark = pytest.mark.unit

SOCKET = Path("/abs/run/interceptor.sock")
GUARD = GuardEndpoint("charge-guard", "192.0.2.10", 18995, Path("/abs/state/guard/tls/ca.crt"))
ORIGINAL = '[openshell]\nversion = 2\n\n[openshell.gateway]\ncompute_driver = "docker"\n'


def test_the_interceptor_is_registered_for_every_binding() -> None:
    doc = tomllib.loads(ORIGINAL + render_block(SOCKET, GUARD))
    (interceptor,) = doc["openshell"]["gateway"]["interceptors"]
    assert interceptor["name"] == "payer-signature"
    assert interceptor["grpc_endpoint"] == "unix:///abs/run/interceptor.sock"
    assert (interceptor["failure_policy"], interceptor["binding_policy"]) == ("fail_closed", "allowlist")
    assert [b["rpc"] for b in interceptor["bindings"]] == [binding.rpc for binding in BINDINGS]
    assert interceptor["bindings"][0]["phases"] == ["validate"]
    assert {b["failure_policy"] for b in interceptor["bindings"][:-1]} == {"fail_closed"}


def test_the_guard_is_registered_for_requests_before_the_key_is_added() -> None:
    (guard,) = tomllib.loads(ORIGINAL + render_block(SOCKET, GUARD))["openshell"]["supervisor"]["middleware"]
    assert guard == {
        "name": "charge-guard", "grpc_endpoint": "https://192.0.2.10:18995",
        "tls_ca_cert_path": "/abs/state/guard/tls/ca.crt", "binding_policy": "exact",
        "bindings": ["http_request_pre_credentials"], "max_payload_bytes": 65536, "timeout": "5s",
    }  # fmt: skip
    six = render_block(SOCKET, dataclasses.replace(GUARD, address="fd7a:115c::1"))
    assert "https://[fd7a:115c::1]:18995" in six


def test_register_then_strip_restores_the_original_text() -> None:
    registered = ORIGINAL + render_block(SOCKET, GUARD)
    assert is_registered(registered) and not is_registered(ORIGINAL)
    assert strip_block(registered) == ORIGINAL and strip_block(ORIGINAL) == ORIGINAL


def test_the_block_of_the_earlier_version_is_removed_too() -> None:
    earlier = (
        "# >>> countersign payer-signature interceptor (managed by scripts/gateway-ctl.sh)\n"
        '[[openshell.gateway.interceptors]]\nname = "payer-signature"\n'
        "# <<< countersign payer-signature interceptor\n"
    )
    assert is_registered(ORIGINAL + earlier) and strip_block(ORIGINAL + earlier) == ORIGINAL


def test_relative_or_odd_paths_and_addresses_are_refused() -> None:
    for socket in (Path("run/interceptor.sock"), Path('/abs/"x".sock')):
        with pytest.raises(RegistrationError):
            render_block(socket, GUARD)
    for change in ({"ca_cert": Path("tls/ca.crt")}, {"address": 'x"\n'}, {"address": "a/b"}):
        with pytest.raises(RegistrationError):
            render_block(SOCKET, dataclasses.replace(GUARD, **change))
