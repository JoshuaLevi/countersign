"""``services.sh`` and the bell must mean the same OpenClaw profile."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from countersign.payer.bell import PROFILE

pytestmark = pytest.mark.unit

SERVICES = Path(__file__).parents[2] / "scripts" / "services.sh"


def test_the_service_starts_the_profile_that_the_messages_go_out_from() -> None:
    (named,) = re.findall(r"^MESSAGES_PROFILE=([\w-]+)", SERVICES.read_text(encoding="utf-8"), re.MULTILINE)
    assert named == PROFILE
