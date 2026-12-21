"""Quote and order state of the mock supplier.

Creating a quote costs nothing. Placing an order consumes one quote, exactly
once: that single-use guarantee belongs to the supplier, not to OpenShell.
OpenShell decides whether the route to ``place_order`` exists at all.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from countersign.orders import LineItem, Order, order_total
from countersign.supplier.catalogue import Catalogue

MAX_LINES = 50
MAX_QUANTITY_PER_LINE = 1000
MAX_ADDRESS_LENGTH = 200
REFERENCE_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
STATUS_OPEN = "open"
STATUS_ORDERED = "ordered"


class SupplierError(Exception):
    """A request the supplier refuses; carries an HTTP status and a stable code."""

    status = 400
    code = "bad_request"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidRequest(SupplierError):
    status = 422
    code = "invalid_request"


class UnknownPart(InvalidRequest):
    code = "unknown_part"


class UnknownQuote(SupplierError):
    status = 404
    code = "unknown_quote"


class QuoteAlreadyOrdered(SupplierError):
    status = 409
    code = "quote_already_ordered"


class QuoteExpired(SupplierError):
    status = 410
    code = "quote_expired"


@dataclass(frozen=True)
class QuoteRecord:
    order: Order
    digest: str
    status: str
    order_id: str | None = None
    ordered_at: str | None = None


def _timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_timestamp(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


class QuoteStore:
    """In-memory quotes and orders, safe for concurrent requests."""

    def __init__(
        self,
        catalogue: Catalogue,
        *,
        ttl_seconds: int,
        clock: Callable[[], datetime],
        new_id: Callable[[str], str],
    ) -> None:
        self._catalogue = catalogue
        self._ttl = timedelta(seconds=ttl_seconds)
        self._clock = clock
        self._new_id = new_id
        self._lock = threading.Lock()
        self._quotes: dict[str, QuoteRecord] = {}

    @property
    def catalogue(self) -> Catalogue:
        return self._catalogue

    def _line_items(self, lines: list[tuple[str, int]]) -> tuple[LineItem, ...]:
        if not lines or len(lines) > MAX_LINES:
            raise InvalidRequest(f"a quote needs between 1 and {MAX_LINES} lines")
        items = []
        for sku, quantity in lines:
            valid = isinstance(quantity, int) and not isinstance(quantity, bool)
            if not valid or not 1 <= quantity <= MAX_QUANTITY_PER_LINE:
                raise InvalidRequest(
                    f"quantity for {sku!r} must be between 1 and {MAX_QUANTITY_PER_LINE}"
                )
            part = self._catalogue.find(sku) if isinstance(sku, str) else None
            if part is None:
                raise UnknownPart(f"no such part: {sku!r}")
            items.append(LineItem(part.sku, part.name, quantity, part.unit_price_minor))
        return tuple(items)

    def create_quote(
        self, account: str, lines: list[tuple[str, int]], delivery_address: str, reference: str
    ) -> QuoteRecord:
        """Price a shopping list from the catalogue and store it as an open quote."""
        items = self._line_items(lines)
        address = delivery_address.strip() if isinstance(delivery_address, str) else ""
        if not address or len(address) > MAX_ADDRESS_LENGTH:
            raise InvalidRequest(f"delivery_address must be 1-{MAX_ADDRESS_LENGTH} characters")
        if not isinstance(reference, str) or not REFERENCE_PATTERN.match(reference):
            raise InvalidRequest("reference must match [A-Za-z0-9._-]{1,64}")
        now = self._clock()
        order = Order(
            quote_id=self._new_id("q"),
            account=account,
            supplier=self._catalogue.supplier,
            currency=self._catalogue.currency,
            items=items,
            delivery_address=address,
            reference=reference,
            total_minor=order_total(items),
            created_at=_timestamp(now),
            expires_at=_timestamp(now + self._ttl),
        )
        record = QuoteRecord(order=order, digest=order.digest(), status=STATUS_OPEN)
        with self._lock:
            self._quotes = {**self._quotes, record.digest: record}
        return record

    def _lookup(self, account: str, digest: str) -> QuoteRecord:
        record = self._quotes.get(digest) if DIGEST_PATTERN.match(digest or "") else None
        # A quote of another account is reported exactly like a missing one,
        # so digests cannot be probed across accounts.
        if record is None or record.order.account != account:
            raise UnknownQuote("no such quote for this account")
        return record

    def get_quote(self, account: str, digest: str) -> QuoteRecord:
        with self._lock:
            return self._lookup(account, digest)

    def place_order(self, account: str, digest: str) -> QuoteRecord:
        """Consume a quote. Check and state change happen under one lock."""
        with self._lock:
            record = self._lookup(account, digest)
            if record.status == STATUS_ORDERED:
                raise QuoteAlreadyOrdered(f"quote already ordered as {record.order_id}")
            now = self._clock()
            if now > _parse_timestamp(record.order.expires_at):
                raise QuoteExpired("quote expired; request a new one")
            placed = replace(
                record,
                status=STATUS_ORDERED,
                order_id=self._new_id("ord"),
                ordered_at=_timestamp(now),
            )
            self._quotes = {**self._quotes, digest: placed}
            return placed

    def list_orders(self, account: str) -> tuple[QuoteRecord, ...]:
        with self._lock:
            records = tuple(self._quotes.values())
        return tuple(
            r for r in records if r.status == STATUS_ORDERED and r.order.account == account
        )
