"""What Stripe said a moment ago: good enough to show, never to decide.

A page that is open and a clerk that keeps an eye on what is waiting would ask
Stripe the same thing every few seconds. They look here instead, so that
Stripe's limits stay free for the gateway interceptor and the guard. Those two
always ask Stripe itself, at the moment they decide.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from countersign.cards import CardOnFile
from countersign.stripe.client import StripeError
from countersign.stripe.payments import Payment

SHOWN_FOR_SECONDS = 15.0


class Stripe(Protocol):
    def payment(self, payment_id: str) -> Payment: ...
    def payments(self, card: CardOnFile, limit: int = 50) -> tuple[Payment, ...]: ...
    def cancel(self, payment_id: str) -> Payment: ...


@dataclass
class RecentPayments:
    """Asks the same question once per ``seconds``; a failure counts as an answer too."""

    stripe: Stripe
    seconds: float = SHOWN_FOR_SECONDS
    clock: Callable[[], float] = time.monotonic
    _seen: dict[str, tuple[float, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _recent(self, name: str, ask: Callable[[], Any]) -> Any:
        with self._lock:
            now = self.clock()
            self._seen = {key: seen for key, seen in self._seen.items() if now - seen[0] < self.seconds}
            if name not in self._seen:
                try:
                    answer = ask()
                except StripeError as exc:
                    answer = exc
                self._seen = {**self._seen, name: (now, answer)}
            answer = self._seen[name][1]
        if isinstance(answer, StripeError):
            raise StripeError(answer.code, str(answer), answer.status)
        return answer

    def payment(self, payment_id: str) -> Payment:
        return self._recent(f"payment {payment_id}", lambda: self.stripe.payment(payment_id))

    def payments(self, card: CardOnFile, limit: int = 50) -> tuple[Payment, ...]:
        return self._recent(f"{limit} of {card.customer}", lambda: self.stripe.payments(card, limit))

    def cancel(self, payment_id: str) -> Payment:
        try:
            return self.stripe.cancel(payment_id)
        finally:
            self.forget()

    def forget(self) -> None:
        """Something changed at Stripe: the next look is a new one."""
        with self._lock:
            self._seen = {}
