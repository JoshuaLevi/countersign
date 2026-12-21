"""The refusal for a broad access preset names the preset the way the operator typed it."""

from __future__ import annotations

import pytest

from countersign.baseline import endpoint_problems

pytestmark = pytest.mark.unit


def test_a_preset_is_named_in_plain_words() -> None:
    endpoint = {
        "host": "host.docker.internal",
        "port": 18990,
        "protocol": "rest",
        "enforcement": "enforce",
        "access": "NETWORK_ACCESS_PRESET_READ_WRITE",
    }
    problems = endpoint_problems(endpoint, "acct-a")
    assert any("access preset 'read-write' is not limited to one customer's quotes" in p for p in problems)
