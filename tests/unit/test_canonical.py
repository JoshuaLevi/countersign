"""Canonical JSON is the byte format every digest and signature is computed over."""

import pytest

from countersign.canonical import (
    NonCanonicalError,
    canonical_json,
    digest_of,
    parse_canonical,
    sha256_hex,
)

pytestmark = pytest.mark.unit


def test_keys_are_sorted_and_output_is_compact() -> None:
    assert canonical_json({"b": 1, "a": [1, 2]}) == b'{"a":[1,2],"b":1}'


def test_nested_objects_are_sorted_too() -> None:
    assert canonical_json({"z": {"b": 1, "a": 2}}) == b'{"z":{"a":2,"b":1}}'


def test_unicode_is_kept_as_utf8() -> None:
    assert canonical_json({"city": "Zürich"}) == '{"city":"Zürich"}'.encode()


@pytest.mark.parametrize("bad", [1.5, float("nan"), {"a": 0.1}, [1, 2.0]])
def test_floats_are_rejected(bad: object) -> None:
    # Money travels as integer minor units; a float would not survive a
    # round trip through another language byte for byte.
    with pytest.raises(NonCanonicalError):
        canonical_json(bad)


def test_non_string_keys_are_rejected() -> None:
    with pytest.raises(NonCanonicalError):
        canonical_json({1: "a"})


def test_unsupported_types_are_rejected() -> None:
    with pytest.raises(NonCanonicalError):
        canonical_json({"a": {1, 2}})


def test_digest_is_stable_across_key_order() -> None:
    assert digest_of({"a": 1, "b": 2}) == digest_of({"b": 2, "a": 1})


def test_digest_is_sha256_of_canonical_bytes() -> None:
    assert digest_of({"a": 1}) == sha256_hex(b'{"a":1}')
    assert len(digest_of({"a": 1})) == 64


def test_parse_canonical_round_trips() -> None:
    data = canonical_json({"b": [True, None, "x"], "a": 3})
    assert parse_canonical(data) == {"a": 3, "b": [True, None, "x"]}


@pytest.mark.parametrize(
    "data",
    [
        b'{"b":1,"a":2}',  # unsorted
        b'{"a": 1}',  # whitespace
        b'{"a":1,"a":2}',  # duplicate key
        b'{"a":1.0}',  # float
        b"not json",
        b"\xff\xfe",  # not utf-8
    ],
)
def test_parse_canonical_rejects_anything_not_byte_identical(data: bytes) -> None:
    with pytest.raises(NonCanonicalError):
        parse_canonical(data)
