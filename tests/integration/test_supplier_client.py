"""The host-side supplier client against the real supplier HTTP app."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from countersign.httpkit import make_server
from countersign.supplier.app import build_router
from countersign.supplier.catalogue import Catalogue
from countersign.supplier.client import SupplierClient, SupplierClientError
from countersign.supplier.store import QuoteStore

pytestmark = pytest.mark.integration

KEYS = {"acct-a": "key-a-0123456789", "acct-b": "key-b-0123456789"}
CATALOGUE = Path(__file__).resolve().parents[2] / "data" / "catalogue.json"
NOW = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)


@pytest.fixture
def running() -> Iterator[tuple[str, QuoteStore]]:
    counter = iter(range(1, 1000))
    store = QuoteStore(Catalogue.load(CATALOGUE), ttl_seconds=1800, clock=lambda: NOW,
                       new_id=lambda prefix: f"{prefix}_{next(counter):04d}")
    server = make_server(("127.0.0.1", 0), build_router(store, KEYS), max_body_bytes=65536,
                         access_log=lambda _: None)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", store
    finally:
        server.shutdown()
        server.server_close()


def test_quote_is_fetched_and_checked_against_its_digest(running: tuple[str, QuoteStore]) -> None:
    url, store = running
    record = store.create_quote("acct-a", [("SD-1042", 1)], "Brightside Dental, 12 Dock Street", "ticket-1001")
    view = SupplierClient(url, KEYS).quote("acct-a", record.digest)
    assert view.order == record.order and view.status == "open"
    store.place_order("acct-a", record.digest)
    assert SupplierClient(url, KEYS).quote("acct-a", record.digest).status == "ordered"


def test_unknown_or_foreign_quotes_are_errors(running: tuple[str, QuoteStore]) -> None:
    url, store = running
    record = store.create_quote("acct-a", [("SD-1042", 1)], "Brightside Dental, 12 Dock Street", "ticket-1001")
    client = SupplierClient(url, KEYS)
    with pytest.raises(SupplierClientError, match="404"):
        client.quote("acct-a", "0" * 64)
    with pytest.raises(SupplierClientError, match="404"):
        client.quote("acct-b", record.digest)
    with pytest.raises(SupplierClientError, match="no supplier key"):
        client.quote("acct-z", record.digest)


def test_wrong_key_and_dead_supplier_are_errors(running: tuple[str, QuoteStore]) -> None:
    url, _ = running
    with pytest.raises(SupplierClientError, match="401"):
        SupplierClient(url, {"acct-a": "wrong"}).quote("acct-a", "0" * 64)
    with pytest.raises(SupplierClientError, match="unreachable"):
        SupplierClient("http://127.0.0.1:9", KEYS, timeout_seconds=1).quote("acct-a", "0" * 64)
