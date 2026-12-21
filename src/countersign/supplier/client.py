"""Host-side client for the supplier API.

Used by the payer page to show the customer what an order route really buys.
The response is not taken on trust: the order must hash to the digest that the
route names, otherwise it is rejected.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from countersign.orders import Order, OrderError

DEFAULT_TIMEOUT_SECONDS = 5.0


class SupplierClientError(Exception):
    """The supplier could not be reached or returned something unusable."""


@dataclass(frozen=True)
class QuoteView:
    order: Order
    status: str


class SupplierClient:
    def __init__(
        self,
        base_url: str,
        keys: Mapping[str, str],
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._keys = dict(keys)
        self._timeout = timeout_seconds

    def _get(self, account: str, path: str) -> Any:
        key = self._keys.get(account)
        if key is None:
            raise SupplierClientError(f"no supplier key configured for account {account}")
        request = urllib.request.Request(self._base_url + path, method="GET")
        request.add_header("Authorization", f"Bearer {key}")
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise SupplierClientError(f"supplier answered HTTP {exc.code} for {path}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise SupplierClientError(f"supplier unreachable: {exc}") from exc
        if not isinstance(payload, dict) or not payload.get("ok"):
            raise SupplierClientError("supplier returned an error envelope")
        return payload.get("data")

    def placed_orders(self, account: str) -> tuple[str, ...]:
        """Digests of the orders this account has actually placed."""
        data = self._get(account, f"/accounts/{account}/orders")
        try:
            return tuple(str(record["digest"]) for record in data["orders"])
        except (KeyError, TypeError) as exc:
            raise SupplierClientError(f"supplier returned a malformed order list: {exc}") from exc

    def quote(self, account: str, digest: str) -> QuoteView:
        """Fetch a quote and prove it is the one the digest names."""
        data = self._get(account, f"/accounts/{account}/quotes/{digest}")
        try:
            order = Order.from_dict(data["order"])
            status = str(data["status"])
        except (OrderError, KeyError, TypeError) as exc:
            raise SupplierClientError(f"supplier returned a malformed quote: {exc}") from exc
        if order.digest() != digest or order.account != account:
            raise SupplierClientError("supplier returned a different order than the route names")
        return QuoteView(order, status)
