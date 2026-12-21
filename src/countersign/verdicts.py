"""What a check answers: yes or no, a short code for the log, and a reason a person can read."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps


@dataclass(frozen=True)
class Decision:
    allowed: bool
    code: str
    reason: str


def allow(code: str, reason: str) -> Decision:
    return Decision(True, code, reason)


def deny(code: str, reason: str) -> Decision:
    return Decision(False, code, reason)


class Refused(Exception):
    """A check that ends in a no. ``code`` is fit for a log line or an agent."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason

    def decision(self) -> Decision:
        return deny(self.code, self.reason)


def answers[**P](check: Callable[P, Decision]) -> Callable[P, Decision]:
    """A refusal raised anywhere inside the check becomes its answer."""

    @wraps(check)
    def answered(*args: P.args, **kwargs: P.kwargs) -> Decision:
        try:
            return check(*args, **kwargs)
        except Refused as refused:
            return refused.decision()

    return answered
