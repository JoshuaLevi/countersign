"""When is the agent started? OpenClaw decides that for one home with desk-watch.js, and
``countersign openclaw-rounds`` for all homes together. Both have to say the same."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from countersign.rounds import look

SCRIPT = Path(__file__).resolve().parents[2] / "openclaw" / "desk-watch.js"
HOUR = 3_600_000
Watch = Callable[..., dict[str, Any]]
NOON = 1_797_937_200_000
# OpenClaw runs the script as the body of an async function and gives it these names.
HARNESS = """
const { source, run, state, now } = JSON.parse(process.argv[1]);
const AsyncFunction = (async () => {}).constructor;
const watch = new AsyncFunction("exec", "trigger", "Date", source);
watch(async () => run, Object.freeze({ state }), { now: () => now }).then(
  (result) => console.log(JSON.stringify(result)),
  (error) => console.log(JSON.stringify({ error: error.message })),
);
"""

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js"),
]


def watch_all(news: Sequence[str], state: Any = None, now: int = NOON) -> dict[str, Any]:
    """The rounds' own decision, in the words of OpenClaw's watcher."""
    found = look(news, {item: at / 1000 for item, at in (state or {}).get("seen", {}).items()}, now / 1000)
    seen = {item: at * 1000 for item, at in found.seen.items()}
    return {"fire": bool(found.due), "message": "; ".join(found.due), "state": {"seen": seen}}


def watch_one(news: Sequence[str], state: Any = None, now: int = NOON, **run: Any) -> dict[str, Any]:
    printed = json.dumps({"ok": True, "news": list(news)})
    given = {
        "source": SCRIPT.read_text(encoding="utf-8"), "state": state, "now": now,
        "run": {"status": "completed", "exitCode": 0, "aggregated": printed, **run},
    }  # fmt: skip
    done = subprocess.run(
        ["node", "-e", HARNESS, json.dumps(given)], capture_output=True, text=True, timeout=30, check=True
    )
    return dict(json.loads(done.stdout))


@pytest.fixture(params=[watch_one, watch_all], ids=["one home", "all homes"])
def watch(request: pytest.FixtureRequest) -> Watch:
    return request.param


def test_the_agent_starts_for_news_and_not_twice_for_the_same(watch: Watch) -> None:
    first = watch(["2026-12-18: open"])
    assert first["fire"] is True and "2026-12-18: open" in first["message"]
    assert watch(["2026-12-18: open"], first["state"], NOON + 60_000)["fire"] is False
    assert watch([], first["state"])["fire"] is False
    answer = watch(["2026-12-18: approved"], first["state"], NOON + 60_000)
    assert answer["fire"] is True and "approved" in answer["message"]


@pytest.mark.parametrize("item", ["2026-12-18: open", "2026-12-18: drafted", "2026-12-18: approved"])
def test_what_a_run_left_undone_is_tried_again_after_an_hour(watch: Watch, item: str) -> None:
    """Stripe can be too busy for the whole run. The owner's yes must not wait until tomorrow for that."""
    state = watch([item])["state"]
    assert watch([item], state, NOON + HOUR - 1)["fire"] is False
    again = watch([item], state, NOON + HOUR)
    assert again["fire"] is True and item in again["message"]
    assert watch([item], again["state"], NOON + HOUR + 60_000)["fire"] is False


def test_quiet_looks_do_not_postpone_the_second_try(watch: Watch) -> None:
    state = watch(["2026-12-18: approved"])["state"]
    for minutes in (20, 40):
        state = watch(["2026-12-18: approved"], state, NOON + minutes * 60_000)["state"]
    assert watch(["2026-12-18: approved"], state, NOON + HOUR)["fire"] is True


def test_what_the_agent_may_leave_as_it_is_starts_it_only_once(watch: Watch) -> None:
    news = ["2026-12-18: refused", "2026-12-19: message 1"]
    state = watch(news)["state"]
    assert watch(news, state, NOON + 5 * HOUR)["fire"] is False
    more = watch([news[0], "2026-12-19: message 2"], state, NOON + 5 * HOUR)
    assert more["fire"] is True and "message 2" in more["message"] and "refused" not in more["message"]


def test_a_desk_that_cannot_be_read_is_a_failure_and_not_silence() -> None:
    failures: tuple[dict[str, Any], ...] = (
        {"exitCode": 1, "aggregated": "Stripe cannot be reached"}, {"status": "failed", "message": "no sandbox"},
    )  # fmt: skip
    for run in failures:
        assert "the desk could not be read" in watch_one([], **run)["error"]
