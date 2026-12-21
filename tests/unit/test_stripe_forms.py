"""One request body must have one meaning, whoever reads it."""

import pytest

from countersign.stripe.forms import FormError, encode_form, parse_form

pytestmark = pytest.mark.unit


def test_reads_plain_pairs():
    assert parse_form(b"amount=6400&currency=usd") == {"amount": "6400", "currency": "usd"}


def test_decodes_text_and_bracketed_keys():
    body = b"description=New+filter%2C+two+O-rings&metadata%5Bvisit%5D=2026-12-18"
    assert parse_form(body) == {
        "description": "New filter, two O-rings",
        "metadata[visit]": "2026-12-18",
    }


def test_empty_body_has_no_fields():
    assert parse_form(b"") == {}


@pytest.mark.parametrize(
    ("body", "why"),
    [
        (b"confirm=false&confirm=true", "twice"),
        (b"confirm=false&c%6Fnfirm=true", "twice"),
        (b"amount", "key=value"),
        (b"amount=1&", "key=value"),
        (b"=1", "empty name"),
        (b"a=b=c", "key=value"),
        (b"a=%zz", "escape"),
        (b"a=%4", "escape"),
        (b"a=%ff", "UTF-8"),
        ("a=é".encode(), "ASCII"),
        (b"a=1;b=2", "separator"),
        (b"a=x y", "separator"),
        (b"a=x\x00", "separator"),
    ],
)
def test_refuses_anything_two_readers_could_read_differently(body, why):
    with pytest.raises(FormError, match=why):
        parse_form(body)


def test_refuses_too_many_fields():
    body = "&".join(f"k{n}=v" for n in range(100)).encode()
    with pytest.raises(FormError, match="too many"):
        parse_form(body)


def test_written_forms_read_back_the_same():
    fields = {"metadata[items]": '[{"amount":100,"text":"Ångström & co = 50%"}]', "amount": "100"}
    body = encode_form(fields)
    assert parse_form(body) == fields
    assert body == encode_form(dict(reversed(fields.items()))), "one spelling per content"
