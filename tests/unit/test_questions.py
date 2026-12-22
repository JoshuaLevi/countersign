"""The owner of the card asks about a bill, and the agent answers above that same bill."""

from __future__ import annotations

from pathlib import Path

import pytest

from countersign.config import Tenant
from countersign.ledger import Ledger
from countersign.questions import MOST_QUESTIONS, QuestionDesk, QuestionError
from countersign.storage import QuestionStore

from .factories import PAYMENT_ID, TENANT_A, TENANT_B, charge_rule, make_charge
from .test_approvals import Desk
from .worlds import CHUNK

pytestmark = pytest.mark.unit

NOTE = "The heater works again."
WHY = "Is labor not part of my plan?"
BECAUSE = "Your plan covers the first 30 minutes. This repair took 2.5 hours."


class Counter(Desk):
    """The customer's page with the agent at the other end of the line."""

    def __init__(self, state: Path) -> None:
        super().__init__(state)
        self.delivered: list[tuple[str, str, str]] = []
        self.unreachable = ""
        self.questions = QuestionDesk(
            store=QuestionStore(state / "questions"), pending=self.service.pending, deliver=self.deliver,
            ledger=Ledger(self.ledger_path), clock=self.clock,
        )  # fmt: skip
        self.propose(make_charge(), note=NOTE)

    def deliver(self, tenant: Tenant, visit: str, text: str) -> None:
        if self.unreachable:
            raise QuestionError(self.unreachable)
        self.delivered.append((tenant.name, visit, text))

    def answers(self, text: str, chunk_id: str) -> None:
        """The agent asks for the same charge again; OpenShell drops the older request."""
        self.ask(charge_rule(PAYMENT_ID), chunk_id=chunk_id, note=text)

    def talk(self) -> tuple[str, list[dict[str, str | None]]]:
        view = self.questions.talk(self.waiting())
        return view["agent_note"], view["questions"]


@pytest.fixture
def counter(tmp_path: Path) -> Counter:
    return Counter(tmp_path)


def test_without_questions_there_is_only_the_agents_note(counter: Counter) -> None:
    assert counter.talk() == (NOTE, [])


def test_a_question_reaches_the_agent_as_a_message_and_opens_nothing(counter: Counter) -> None:
    counter.questions.ask(TENANT_A, CHUNK, WHY)
    assert counter.delivered == [
        (TENANT_A.name, "2026-12-18", f"Question from the owner, on their phone: {WHY}")
    ]  # fmt: skip
    assert counter.talk() == (NOTE, [{"question": WHY, "answer": None}])
    assert counter.gateway.approved == [] and counter.waiting().statement.charge == make_charge()
    ((kind, record),) = counter.records()
    assert (kind, record["payment_id"], record["question"]) == ("question", PAYMENT_ID, WHY)


def test_the_answer_is_the_note_on_the_request_that_replaced_the_first(counter: Counter) -> None:
    counter.questions.ask(TENANT_A, CHUNK, WHY)
    counter.answers(BECAUSE, "chunk-2")
    assert counter.talk() == (NOTE, [{"question": WHY, "answer": BECAUSE}])
    counter.questions.ask(TENANT_A, "chunk-2", "And is it safe now?")
    assert counter.talk()[1] == [
        {"question": WHY, "answer": BECAUSE}, {"question": "And is it safe now?", "answer": None},
    ]  # fmt: skip
    counter.answers("Devon tested it three times.", "chunk-3")
    assert [turn["answer"] for turn in counter.talk()[1]] == [BECAUSE, "Devon tested it three times."]


def test_one_question_at_a_time_and_only_a_few_per_bill(counter: Counter) -> None:
    counter.questions.ask(TENANT_A, CHUNK, WHY)
    with pytest.raises(QuestionError, match="still looking up"):
        counter.questions.ask(TENANT_A, CHUNK, "Hello?")
    for number in range(2, MOST_QUESTIONS + 1):
        counter.answers(BECAUSE, f"chunk-{number}")
        counter.questions.ask(TENANT_A, f"chunk-{number}", f"Question {number}?")
        assert not counter.questions.talk(counter.waiting())["may_ask"]  # one at a time
    counter.answers(BECAUSE, "chunk-last")
    assert not counter.questions.talk(counter.waiting())["may_ask"]  # answered, but it was the last one
    with pytest.raises(QuestionError, match="call the office"):
        counter.questions.ask(TENANT_A, "chunk-last", "One more?")
    assert len(counter.delivered) == MOST_QUESTIONS


def test_a_question_that_cannot_be_delivered_is_not_shown_as_asked(counter: Counter) -> None:
    counter.unreachable = "the agent has no desk"
    with pytest.raises(QuestionError, match="no desk"):
        counter.questions.ask(TENANT_A, CHUNK, WHY)
    assert counter.talk() == (NOTE, []) and not counter.ledger_path.exists()


def test_only_a_bill_that_waits_for_this_customer_can_be_asked_about(counter: Counter) -> None:
    for tenant, chunk in ((TENANT_A, "chunk-unknown"), (TENANT_B, CHUNK)):
        with pytest.raises(QuestionError, match="no longer waiting"):
            counter.questions.ask(tenant, chunk, WHY)
    counter.yes()
    with pytest.raises(QuestionError, match="no longer waiting"):
        counter.questions.ask(TENANT_A, CHUNK, WHY)
    assert counter.delivered == []
