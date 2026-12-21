"""The mock supplier over real HTTP on a local port."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from countersign.httpkit import make_server
from countersign.supplier.app import build_router
from countersign.supplier.catalogue import Catalogue, Part
from countersign.supplier.store import QuoteStore

pytestmark = pytest.mark.integration

KEYS = {"acct-a": "test-key-a", "acct-b": "test-key-b"}
QUOTE_BODY = {
    "items": [{"sku": "SD-1042", "quantity": 1}, {"sku": "TP-0500", "quantity": 2}],
    "delivery_address": "Brightside Dental, 12 Dock Street",
    "reference": "ticket-1001",
}


@pytest.fixture
def base_url() -> Iterator[str]:
    catalogue = Catalogue(
        "Northside Parts",
        "USD",
        (
            Part("SD-1042", "Laptop SSD 1 TB", ("norvik-n14-2023",), 6450, ""),
            Part("TP-0500", "Laptop thermal paste", ("universal",), 1000, ""),
        ),
    )
    counter = iter(range(1, 10_000))
    store = QuoteStore(
        catalogue,
        ttl_seconds=1800,
        clock=lambda: datetime.now(UTC),
        new_id=lambda prefix: f"{prefix}_{next(counter):06d}",
    )
    server = make_server(("127.0.0.1", 0), build_router(store, KEYS), max_body_bytes=65536)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def call(
    base_url: str, method: str, path: str, key: str | None = None, body: Any = None
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base_url + path, data=data, method=method)
    if key is not None:
        request.add_header("Authorization", f"Bearer {key}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def new_quote(base_url: str, account: str = "acct-a") -> dict[str, Any]:
    status, payload = call(base_url, "POST", f"/accounts/{account}/quotes", KEYS[account], QUOTE_BODY)
    assert status == 201, payload
    return payload["data"]


def test_health_needs_no_key(base_url: str) -> None:
    assert call(base_url, "GET", "/health") == (200, {"ok": True, "data": {"status": "ok"}, "error": None})


def test_catalogue_requires_a_key(base_url: str) -> None:
    status, payload = call(base_url, "GET", "/catalogue/parts")
    assert status == 401 and payload["ok"] is False
    assert payload["error"]["code"] == "missing_credentials"
    status, payload = call(base_url, "GET", "/catalogue/parts", "wrong")
    assert status == 401 and payload["error"]["code"] == "invalid_credentials"


def test_catalogue_search(base_url: str) -> None:
    status, payload = call(base_url, "GET", "/catalogue/parts?fits=norvik-n14-2023&q=laptop%20ssd", KEYS["acct-a"])
    assert status == 200
    assert [part["sku"] for part in payload["data"]["parts"]] == ["SD-1042"]
    status, payload = call(base_url, "GET", "/catalogue/parts/TP-0500", KEYS["acct-a"])
    assert status == 200 and payload["data"]["unit_price_minor"] == 1000
    assert call(base_url, "GET", "/catalogue/parts/NOPE", KEYS["acct-a"])[0] == 404


def test_quote_then_order_then_replay(base_url: str) -> None:
    quote = new_quote(base_url)
    assert quote["order"]["total_minor"] == 8450
    assert quote["total"] == "USD 84.50"
    assert quote["order_path"] == f"/accounts/acct-a/orders/{quote['digest']}"

    status, payload = call(base_url, "GET", f"/accounts/acct-a/quotes/{quote['digest']}", KEYS["acct-a"])
    assert status == 200 and payload["data"]["status"] == "open"

    status, payload = call(base_url, "POST", quote["order_path"], KEYS["acct-a"])
    assert status == 201 and payload["data"]["status"] == "ordered"
    assert payload["data"]["order_id"].startswith("ord_")

    status, payload = call(base_url, "POST", quote["order_path"], KEYS["acct-a"])
    assert status == 409 and payload["error"]["code"] == "quote_already_ordered"

    status, payload = call(base_url, "GET", "/accounts/acct-a/orders", KEYS["acct-a"])
    assert status == 200 and len(payload["data"]["orders"]) == 1


def test_a_key_only_works_for_its_own_account(base_url: str) -> None:
    quote = new_quote(base_url, "acct-a")
    for method, path in [
        ("GET", f"/accounts/acct-a/quotes/{quote['digest']}"),
        ("POST", quote["order_path"]),
        ("POST", "/accounts/acct-a/quotes"),
        ("GET", "/accounts/acct-a/orders"),
    ]:
        status, payload = call(base_url, method, path, KEYS["acct-b"], QUOTE_BODY if method == "POST" else None)
        assert status == 403, (method, path)
        assert payload["error"]["code"] == "wrong_account"
    # Account B cannot reach A's quote through its own prefix either.
    status, _ = call(base_url, "POST", f"/accounts/acct-b/orders/{quote['digest']}", KEYS["acct-b"])
    assert status == 404


@pytest.mark.parametrize(
    "body",
    [
        {"items": [{"sku": "NOPE", "quantity": 1}], "delivery_address": "x", "reference": "ticket-1"},
        {"items": [{"sku": "SD-1042", "quantity": 0}], "delivery_address": "x", "reference": "ticket-1"},
        {"items": [{"sku": "SD-1042"}], "delivery_address": "x", "reference": "ticket-1"},
        {"items": "SD-1042", "delivery_address": "x", "reference": "ticket-1"},
        {"delivery_address": "x", "reference": "ticket-1"},
        ["not", "an", "object"],
    ],
)
def test_invalid_quote_bodies_get_422(base_url: str, body: Any) -> None:
    status, payload = call(base_url, "POST", "/accounts/acct-a/quotes", KEYS["acct-a"], body)
    assert status == 422 and payload["ok"] is False


def test_malformed_json_gets_400(base_url: str) -> None:
    request = urllib.request.Request(
        base_url + "/accounts/acct-a/quotes", data=b"{not json", method="POST"
    )
    request.add_header("Authorization", f"Bearer {KEYS['acct-a']}")
    with pytest.raises(urllib.error.HTTPError) as info:
        urllib.request.urlopen(request, timeout=5)
    assert info.value.code == 400


def test_oversized_body_gets_413(base_url: str) -> None:
    status, payload = call(
        base_url, "POST", "/accounts/acct-a/quotes", KEYS["acct-a"], {"pad": "x" * 70_000}
    )
    assert status == 413 and payload["error"]["code"] == "body_too_large"


def test_unknown_route_and_wrong_method(base_url: str) -> None:
    assert call(base_url, "GET", "/nope", KEYS["acct-a"])[0] == 404
    assert call(base_url, "DELETE", "/catalogue/parts", KEYS["acct-a"])[0] == 405


def test_simultaneous_order_requests_place_exactly_one(base_url: str) -> None:
    quote = new_quote(base_url)
    start = threading.Barrier(16)
    statuses: list[int] = []
    lock = threading.Lock()

    def attempt() -> None:
        start.wait()
        status, _ = call(base_url, "POST", quote["order_path"], KEYS["acct-a"])
        with lock:
            statuses.append(status)

    threads = [threading.Thread(target=attempt) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(statuses) == [201] + [409] * 15
    _, payload = call(base_url, "GET", "/accounts/acct-a/orders", KEYS["acct-a"])
    assert len(payload["data"]["orders"]) == 1
