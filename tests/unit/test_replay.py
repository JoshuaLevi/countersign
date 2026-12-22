"""The page that replays the run in the video shows what was recorded, and leaves nothing out."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

DOCS = Path(__file__).resolve().parents[2] / "docs"
PAGE = DOCS / "replay"
EVIDENCE = DOCS / "evidence"
CUT = "…"
EMPTY = frozenset({"br", "img", "input", "link", "meta", "wbr"})
BLOCKS = frozenset({"br", "div", "li", "p"})
STRIPE = "_provider_stripe_dock_street_14:"
RULE = re.compile(r"method: (\w+)\s+path: (\S+)")

Row = tuple[str, str, str, str]


@dataclass
class Node:
    tag: str
    attrs: dict[str, str]
    inside: list[Node | str] = field(default_factory=list)

    def every(self, tag: str = "", kind: str = "", attr: str = "") -> Iterator[Node]:
        for child in self.inside:
            if isinstance(child, str):
                continue
            classes = child.attrs.get("class", "").split()
            if tag in ("", child.tag) and (not kind or kind in classes) and (not attr or attr in child.attrs):
                yield child
            yield from child.every(tag, kind, attr)

    def one(self, tag: str = "", kind: str = "") -> Node:
        return next(self.every(tag, kind))

    def raw(self) -> str:
        around = " " if self.tag in BLOCKS else ""
        return around + "".join(part if isinstance(part, str) else part.raw() for part in self.inside) + around

    def text(self) -> str:
        return " ".join(self.raw().split())


class Tree(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.open = [Node("page", {})]
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag, {name: value or "" for name, value in attrs})
        self.open[-1].inside.append(node)
        if tag not in EMPTY:
            self.open.append(node)

    def handle_endtag(self, tag: str) -> None:
        assert self.open.pop().tag == tag, f"</{tag}> closes something else"

    def handle_data(self, data: str) -> None:
        self.open[-1].inside.append(data)


def page() -> Node:
    tree = Tree((PAGE / "index.html").read_text(encoding="utf-8"))
    assert len(tree.open) == 1
    return tree.open[0]


def steps() -> list[Node]:
    return list(page().every("section", "step"))


def recorded(source: str) -> list[str]:
    """The texts of a file with evidence: one for every event of the agent, otherwise the whole file."""
    text = (EVIDENCE / source).read_text(encoding="utf-8")
    if not source.endswith("agent.json"):
        return [" ".join(text.split())]
    events = [event["words"] for turn in json.loads(text) for event in turn["events"]]
    return [" ".join(words.replace("\\n", " ").replace('\\"', '"').split()) for words in events]


def stands_in(shown: str, text: str) -> bool:
    """Every piece between two cuts stands in the text, in the same order."""
    at = 0
    for piece in shown.split(CUT):
        found = text.find(piece.strip(), at)
        if found < 0:
            return False
        at = found + len(piece.strip())
    return True


def log() -> list[Row]:
    """What `countersign watch` printed: time, answer, who, words."""
    text = (EVIDENCE / "video" / "watch.txt").read_text(encoding="utf-8")
    blocks = re.findall(r"^(\S{8})  (.{3})  (\S+)\n((?:  .*\n)+)", text, re.MULTILINE)
    assert len(blocks) == len(re.findall(r"^\S", text, re.MULTILINE))
    return [(time, mark.strip(), who, " ".join(words.split())) for time, mark, who, words in blocks]


def shown_log(step: Node) -> list[Row]:
    rows = []
    for row in step.one("ol", "log").every("li"):
        if row.attrs.get("class") != "quiet":
            strong, code = row.one("strong"), row.one("code")
            rows.append((row.one("time").text(), row.one("b").text(), strong.text(), code.text()))
    return rows


def base_rules() -> set[tuple[str, str]]:
    """What the agent may do at Stripe when no charge is open."""
    policy = (EVIDENCE / "video" / "policy.txt").read_text(encoding="utf-8")
    return set(RULE.findall(policy.split(STRIPE, 1)[1].split("binaries:", 1)[0]))


def history() -> tuple[dict[int, set[tuple[str, str]]], dict[int, str]]:
    """What each version of the policy adds, and when it went in."""
    text = (EVIDENCE / "policy-history.txt").read_text(encoding="utf-8")
    listed = re.findall(r"^(\d+) .* (\d\d:\d\d:\d\d)$", text, re.MULTILINE)
    parts = re.split(r"^# Version (\d+) is ", text, flags=re.MULTILINE)[1:]
    added = {int(version): set(RULE.findall(part)) for version, part in zip(parts[::2], parts[1::2], strict=True)}
    return added, {int(version): time for version, time in listed}


def same_rule(shown: tuple[str, str], real: tuple[str, str]) -> bool:
    start, _, end = shown[1].partition(CUT)
    return shown[0] == real[0] and (shown[1] == real[1] or bool(end) and real[1].startswith(start) and real[1].endswith(end))


def shown_rules(step: Node, *states: str) -> list[tuple[str, str]]:
    rules = step.one("ul", "rules").every("li")
    wanted = [rule for rule in rules if (rule.attrs["class"].partition("rule--")[2] or "open") in states]
    return [(rule.one("b").text(), rule.one("code").text()) for rule in wanted]


def version_of(step: Node) -> int:
    return int(step.one("div", "gate").one("small").text().removeprefix("policy version "))


def test_the_page_has_every_step_with_a_heading_and_a_tile() -> None:
    found = steps()
    tiles = [tile.attrs["href"] for tile in page().one("nav").every("a")]

    assert len(found) == 16
    assert tiles == [f"#{step.attrs['id']}" for step in found]
    assert all(step.one("h2").text() and step.one("div", "words").one("p").text() for step in found)


def test_recorded_words_stand_in_the_evidence_word_for_word() -> None:
    quotes = [node for step in steps() for node in step.every(attr="data-from")]
    wrong = [
        node.text()
        for node in quotes
        if not any(stands_in(node.text(), text) for text in recorded(node.attrs["data-from"]))
    ]

    assert len(quotes) > 50
    assert wrong == []


def test_every_line_on_a_slate_says_where_it_was_recorded() -> None:
    for step in steps():
        for line in step.one("div", "who").every("li"):
            assert list(line.every(attr="data-from")), line.text()


def test_the_whole_log_is_on_the_page_in_order() -> None:
    assert [row for step in steps() for row in shown_log(step)] == log()


def test_the_open_rules_are_those_of_that_version_of_the_policy() -> None:
    added, _ = history()
    for step in steps():
        real = base_rules() | added.get(version_of(step), set())
        shown = shown_rules(step, "open", "used", "added")

        assert len(shown) == len(real), step.attrs["id"]
        assert all(any(same_rule(rule, one) for one in real) for rule in shown), step.attrs["id"]


def test_a_rule_that_is_missing_or_gone_was_not_open() -> None:
    added, _ = history()
    denied = " ".join(words for *_, words in log() if words.startswith("DENIED"))
    for step in steps():
        assert all(f"{method} {path}" in denied for method, path in shown_rules(step, "missing"))
        for rule in shown_rules(step, "gone"):
            assert any(same_rule(rule, one) for one in added[version_of(step) - 1])


def test_every_step_shows_the_version_that_was_in_use_at_that_moment() -> None:
    _, times = history()
    for step in steps():
        at = step.one("div", "words").one("time").text()
        in_use = max(version for version, since in times.items() if at == "afterwards" or since <= at)

        assert version_of(step) == in_use, step.attrs["id"]


def test_every_step_shows_a_picture_that_exists_and_is_described() -> None:
    for step in steps():
        picture = step.one("img")

        assert (PAGE / picture.attrs["src"]).is_file()
        assert len(picture.attrs["alt"]) > 40


def test_the_signature_that_the_reader_can_check_is_the_recorded_one() -> None:
    [form] = [form for step in steps() for form in step.every("form")]
    lines = json.loads((EVIDENCE / "video" / "signature.json").read_text(encoding="utf-8"))
    signed = json.loads((EVIDENCE / "video" / "signed.json").read_text(encoding="utf-8"))

    assert json.loads(form.one("script").raw()) == lines
    assert form.one("input").attrs["value"] == f"{signed['charge']['amount_minor'] / 100:.2f}"
    assert "hidden" in form.attrs  # until the browser can do it


def test_the_page_loads_nothing_from_elsewhere() -> None:
    whole = page()
    scripts = [node.attrs["src"] for node in whole.every("script", attr="src")]
    style = (PAGE / "replay.css").read_text(encoding="utf-8")
    script = "".join((PAGE / name).read_text(encoding="utf-8") for name in scripts)
    loaded = [node.attrs["src"] for node in whole.every(attr="src")]
    loaded += [node.attrs["href"] for node in whole.every("link") if not node.attrs["href"].startswith("data:")]
    loaded += re.findall(r'url\("([^"]+)"\)', style)

    assert scripts == ["replay.js", "check.js"]
    assert all((PAGE / name).is_file() for name in loaded)
    assert "@import" not in style
    assert not re.search(r"https?:|fetch\(|XMLHttpRequest|import\(|console\.", script)
