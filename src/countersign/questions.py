"""The owner of a card asks about a bill; the agent answers above that same bill.

A question reaches the agent as a message on the visit, the way an office
forwards a call. OpenClaw's watcher sees the message and starts the agent,
which looks the answer up and asks for the same charge again with the answer
as its note. OpenShell drops the older request, so the owner keeps one bill to
decide about. A question opens nothing. Only a signature does.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from countersign.approvals import PendingCharge, Unsignable
from countersign.config import Tenant
from countersign.ledger import Ledger
from countersign.moments import format_time
from countersign.storage import Question, QuestionStore, StorageError

MOST_QUESTIONS = 3
FROM_OWNER = "Question from the owner, on their phone: "

Pending = Callable[[Tenant], tuple[Sequence[PendingCharge], Sequence[Unsignable]]]
Deliver = Callable[[Tenant, str, str], None]  # (customer, visit, message)


class QuestionError(Exception):
    """The question was not passed on; the message is safe to show to the customer."""


@dataclass
class QuestionDesk:
    store: QuestionStore
    pending: Pending
    deliver: Deliver
    ledger: Ledger
    clock: Callable[[], datetime]
    _one_at_a_time: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def ask(self, tenant: Tenant, chunk_id: str, text: str) -> None:
        """Pass a question about a waiting bill on to the agent."""
        with self._one_at_a_time:
            item = next((i for i in self.pending(tenant)[0] if i.proposal.chunk_id == chunk_id), None)
            if item is None:
                raise QuestionError("this request is no longer waiting")
            charge, earlier = item.statement.charge, self._asked(item)
            if self._open(item, earlier):
                raise QuestionError("the agent is still looking up your last question")
            if len(earlier) >= MOST_QUESTIONS:
                raise QuestionError("the agent cannot settle this; say no, or call the office")
            question = Question(chunk_id, item.proposal.rationale, text, format_time(self.clock()))
            self.deliver(tenant, charge.visit, FROM_OWNER + text)
            try:
                self.store.add(charge.payment_id, question)
            except StorageError as exc:
                raise QuestionError("your question was sent, but it could not be kept here") from exc
            self.ledger.append(
                "question",
                {
                    "tenant": tenant.name, "payment_id": charge.payment_id, "chunk_id": chunk_id,
                    "question": text,
                },
            )  # fmt: skip

    def _asked(self, item: PendingCharge) -> tuple[Question, ...]:
        try:
            return self.store.questions(item.statement.charge.payment_id)
        except StorageError as exc:
            raise QuestionError("earlier questions are unreadable") from exc

    @staticmethod
    def _open(item: PendingCharge, asked: Sequence[Question]) -> bool:
        """The last question is about the very request that still waits: nobody answered it yet."""
        return bool(asked) and asked[-1].chunk_id == item.proposal.chunk_id

    def talk(self, item: PendingCharge) -> dict[str, Any]:
        """The agent's first note on this bill, and every question with its answer so far.

        An answer is the note on the request that replaced the one the question was about.
        """
        asked, note = self._asked(item), item.proposal.rationale
        unanswered = self._open(item, asked)
        answers = [*(later.note for later in asked[1:]), None if unanswered else note]
        return {
            "agent_note": asked[0].note if asked else note,
            "questions": [
                {"question": question.text, "answer": answer}
                for question, answer in zip(asked, answers, strict=False)
            ],
            "may_ask": not unanswered and len(asked) < MOST_QUESTIONS,
        }
