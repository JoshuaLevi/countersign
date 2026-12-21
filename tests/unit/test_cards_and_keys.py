"""The private files of this host: which card belongs to whom, and the Stripe test key."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from countersign.cards import CARDS_FILE_NAME, CardError, CardOnFile, CardStore
from countersign.files import FileError, exclusive, read_json, write_json
from countersign.stripe.keys import (
    KEY_FILE_NAME,
    OFFLINE_PREFIX,
    KeyFileError,
    load_key,
    new_offline_key,
    read_key_file,
    save_key,
)

from .factories import CARD_A, CARD_B, TENANT_A, TENANT_B

pytestmark = pytest.mark.unit

KEY = "rkcs_test_0123456789abcdef"


def test_cards_are_kept_per_customer_and_replaced_one_at_a_time(tmp_path: Path) -> None:
    store = CardStore(tmp_path)
    store.save([CARD_A, CARD_B])
    newer = CardOnFile(TENANT_A.name, CARD_A.customer, "pm_newer00000", "Visa ending 1111", "usd")
    store.save([newer])
    assert store.card(TENANT_A.name) == newer and store.card(TENANT_B.name) == CARD_B
    with pytest.raises(CardError, match="stripe-setup"):
        store.card("nobody")


@pytest.mark.parametrize(
    "change",
    [
        {"customer": "somebody"}, {"payment_method": "4242424242424242"}, {"currency": "jpy"},
        {"label": ""}, {"label": "Visa\u202e ending"}, {"extra": "x"},
    ],
)  # fmt: skip
def test_a_card_file_that_makes_no_sense_is_refused(tmp_path: Path, change: dict[str, str]) -> None:
    CardStore(tmp_path).save([CARD_A])
    path = tmp_path / CARDS_FILE_NAME
    doc = json.loads(path.read_text())
    path.write_text(json.dumps({"cards": [{**doc["cards"][0], **change}]}))
    with pytest.raises(CardError):
        CardStore(tmp_path).card(TENANT_A.name)


@pytest.mark.parametrize("text", ["{", "[]", '{"cards": 1}'])
def test_a_damaged_card_file_is_refused(tmp_path: Path, text: str) -> None:
    (tmp_path / CARDS_FILE_NAME).write_text(text)
    with pytest.raises(CardError):
        CardStore(tmp_path).card(TENANT_A.name)


def test_the_key_is_kept_in_a_private_file(tmp_path: Path) -> None:
    save_key(tmp_path, KEY)
    assert load_key(tmp_path) == KEY
    assert stat.S_IMODE((tmp_path / KEY_FILE_NAME).stat().st_mode) == 0o600


@pytest.mark.parametrize("line", [f"STRIPE_TEST_KEY={KEY}", f"STRIPE_TEST_KEY = '{KEY}'"])
def test_the_key_is_read_from_an_environment_file(tmp_path: Path, line: str) -> None:
    source = tmp_path / ".env.stripe"
    source.write_text(f"OTHER=1\n{line}\n")
    assert read_key_file(source) == KEY


LIVE_KEYS = ["sk_live_0123456789abcdef", "rk_live_0123456789", "pk_test_0123456789", "sk_test_"]


@pytest.mark.parametrize("key", LIVE_KEYS)
def test_only_a_test_key_is_accepted_and_a_refused_key_is_not_repeated(tmp_path: Path, key: str) -> None:
    source = tmp_path / ".env.stripe"
    source.write_text(f"STRIPE_TEST_KEY={key}\n")
    with pytest.raises(KeyFileError, match="only a Stripe test key") as refused:
        read_key_file(source)
    assert key not in str(refused.value)
    with pytest.raises(KeyFileError):
        save_key(tmp_path, key)
    write_json(tmp_path / KEY_FILE_NAME, {"key": key})
    with pytest.raises(KeyFileError):
        load_key(tmp_path)


def test_a_missing_or_damaged_key_file_says_what_to_do(tmp_path: Path) -> None:
    with pytest.raises(KeyFileError, match="stripe-setup"):
        load_key(tmp_path)
    with pytest.raises(KeyFileError, match="cannot read"):
        read_key_file(tmp_path / "absent")
    (tmp_path / "empty").write_text("")
    with pytest.raises(KeyFileError, match="no line STRIPE_TEST_KEY"):
        read_key_file(tmp_path / "empty")
    (tmp_path / KEY_FILE_NAME).write_text("{")
    with pytest.raises(KeyFileError, match="corrupt"):
        load_key(tmp_path)


def test_the_offline_key_is_new_every_time_and_recognisable() -> None:
    first, second = new_offline_key(), new_offline_key()
    assert first != second and first.startswith(OFFLINE_PREFIX)


def test_a_failed_write_leaves_the_old_file_and_no_litter(tmp_path: Path) -> None:
    path = tmp_path / "doc.json"
    write_json(path, {"a": 1})
    with pytest.raises(TypeError):
        write_json(path, {"a": object()})
    assert read_json(path) == {"a": 1}
    blocked = tmp_path / "file" / "doc.json"
    (tmp_path / "file").write_text("not a folder")
    with pytest.raises(FileError, match="cannot write"):
        write_json(blocked, {})
    with pytest.raises(FileError, match="cannot lock"), exclusive(blocked):
        pass
    assert read_json(tmp_path / "absent.json") is None
