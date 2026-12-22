"""How the measurement of memory adds up what the machine reports."""

from __future__ import annotations

import pytest

from tests.live.footprint import Part, container_mb, per_customer, processes_in, table, tree_mb

pytestmark = pytest.mark.unit

# pid, parent, kilobytes: an OpenClaw gateway with two workers, one of which has a child, and a stranger.
PS = """
    1     0   9000
  100     1 204800
  101   100  10240
  102   100  20480
  103   102   5120
  200     1  51200
"""
STATS = """openshell-default--oc-first-1a2b-supervisor\t76.5MiB / 7.75GiB
openshell-default--oc-first-1a2b\t25.5MiB / 7.75GiB
openshell-default--oc-second-3c4d\t1.5GiB / 7.75GiB
somebody-elses-database\t512KiB / 7.75GiB
"""


def test_a_process_counts_with_everything_it_started() -> None:
    assert tree_mb(processes_in(PS), 100) == 235.0
    assert tree_mb(processes_in(PS), 200) == 50.0


def test_a_process_that_is_gone_is_an_error_and_not_zero() -> None:
    with pytest.raises(LookupError, match="999"):
        tree_mb(processes_in(PS), 999)


def test_a_sandbox_counts_with_its_supervisor_and_nobody_elses_container() -> None:
    assert container_mb(STATS, ("oc-first",)) == 102.0
    assert container_mb(STATS, ("oc-second",)) == 1536.0


def test_a_sandbox_that_does_not_run_is_an_error_and_not_zero() -> None:
    with pytest.raises(LookupError, match="oc-third"):
        container_mb(STATS, ("oc-third",))


def test_one_customer_is_the_average_and_the_shared_parts_are_left_out() -> None:
    parts = (Part("OpenShell's gateway", 60.0), Part("OpenClaw", 200.0, "a"), Part("sandbox", 40.0, "a"), Part("OpenClaw", 300.0, "b"))
    assert per_customer(parts) == 270.0


def test_the_table_ends_with_what_is_shared_and_what_a_customer_adds() -> None:
    shown = table((Part("OpenShell's gateway", 60.4), Part("OpenClaw", 200.0, "14 Dock Street"), Part("sandbox", 40.2, "14 Dock Street")))
    assert shown.splitlines() == [
        "  OpenShell's gateway                      60 MB",
        "  OpenClaw, 14 Dock Street                200 MB",
        "  sandbox, 14 Dock Street                  40 MB",
        "shared by all customers                    60 MB",
        "for every customer                        240 MB",
    ]
