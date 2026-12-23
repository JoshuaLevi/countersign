"""A service other than Stripe: what an agent does there by itself, and what needs somebody's yes.

The settings name both as "METHOD /path". A star stands for one part of a path, two stars at the end
for one part or more. A request that needs a yes comes with the words that its owner reads, and every
star has to be in those words: what differs between two requests is never hidden from whoever signs.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import combinations
from typing import Any

ONE, MORE = "*", "**"
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})
# Nothing that a policy reads as a pattern, nothing encoded, and no parts that climb up.
PART = re.compile(r"[A-Za-z0-9._~-]+")
CLIMBS = frozenset({".", ".."})
MAX_PATH = 300
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,18}[a-z0-9])?")  # ends up in OpenShell's names, like a customer's
KEY = re.compile(r"[A-Z][A-Z0-9_]{2,60}")
PLACE = re.compile(r"\{([^{}]*)\}")
MAX_WORDS = 200
GRAPHQL = "graphql"
FIELDS = frozenset({"name", "host", "port", "local_url", "key", "open", "needs_a_yes"})


class ServiceError(ValueError):
    """The settings about a service leave something out, or say two things at once."""


def parts_of(path: str) -> tuple[str, ...] | None:
    """The parts of one exact path; ``None`` when it could be read in more than one way."""
    if len(path) > MAX_PATH or not path.startswith("/"):
        return None
    parts = tuple(path[1:].split("/"))
    exact = all(PART.fullmatch(part) and part not in CLIMBS for part in parts)
    return parts if exact else None


@dataclass(frozen=True)
class Pattern:
    method: str
    parts: tuple[str, ...]

    @staticmethod
    def parse(text: Any) -> Pattern:
        method, _, path = text.partition(" ") if isinstance(text, str) else ("", "", "")
        parts = tuple(path[1:].split("/")) if path.startswith("/") else ()
        known = all(part in (ONE, MORE) or (PART.fullmatch(part) and part not in CLIMBS) for part in parts)
        if method not in METHODS or not parts or not known:
            raise ServiceError(f"{text!r} must be written as METHOD /path, where a star is a whole part of the path")
        if MORE in parts[:-1]:
            raise ServiceError(f"{text!r}: two stars only work at the end of a path")
        return Pattern(method, parts)

    @property
    def path(self) -> str:
        return "/" + "/".join(self.parts)

    @property
    def stars(self) -> int:
        return sum(part in (ONE, MORE) for part in self.parts)

    def match(self, method: str, path: str) -> tuple[str, ...] | None:
        """What each star stands for in this request, or ``None`` when it is another request."""
        parts, more = parts_of(path), self.parts[-1] == MORE
        fixed = self.parts[:-1] if more else self.parts
        if method != self.method or parts is None or len(parts) < len(self.parts):
            return None
        if not more and len(parts) != len(fixed):
            return None
        pairs = tuple(zip(fixed, parts, strict=False))
        if any(wanted not in (ONE, part) for wanted, part in pairs):
            return None
        found = tuple(part for wanted, part in pairs if wanted == ONE)
        return (*found, "/".join(parts[len(fixed) :])) if more else found

    def overlaps(self, other: Pattern) -> bool:
        """Is there a request that both describe?"""
        if self.method != other.method:
            return False
        for mine, theirs in zip(self.parts, other.parts, strict=False):
            if MORE in (mine, theirs):
                return True
            if ONE not in (mine, theirs) and mine != theirs:
                return False
        return len(self.parts) == len(other.parts)

    def __str__(self) -> str:
        return f"{self.method} {self.path}"


@dataclass(frozen=True)
class Ask:
    """A kind of request that needs a yes. In its words "{1}" is what the first star stands for."""

    pattern: Pattern
    words: str

    @staticmethod
    def parse(text: Any, words: Any) -> Ask:
        pattern = Pattern.parse(text)
        if not isinstance(words, str) or not 1 <= len(words.strip()) <= MAX_WORDS or not words.isprintable():
            raise ServiceError(f"{pattern}: say what it does in one line of at most {MAX_WORDS} characters")
        named, stars = set(PLACE.findall(words)), {str(n + 1) for n in range(pattern.stars)}
        if unknown := sorted(named - stars):
            raise ServiceError(f"{pattern}: its words name {{{unknown[0]}}}, which stands for nothing")
        if hidden := sorted(stars - named):
            raise ServiceError(f"{pattern}: its words must name everything that varies; {words!r} leaves out {{{hidden[0]}}}")
        return Ask(pattern, words.strip())

    def says(self, method: str, path: str) -> str:
        """The words for one request; empty when this is about something else."""
        found = self.pattern.match(method, path)
        if found is None:
            return ""
        return PLACE.sub(lambda place: found[int(place.group(1)) - 1], self.words)


@dataclass(frozen=True)
class Service:
    name: str
    host: str
    port: int
    key: str  # the environment variable in which a sandbox finds its placeholder for the key
    open: tuple[Pattern, ...]
    needs_a_yes: tuple[Ask, ...]
    local_url: str = ""  # where a stand-in on this machine plays the service

    def is_open(self, method: str, path: str) -> bool:
        return any(pattern.match(method, path) is not None for pattern in self.open)

    def says(self, method: str, path: str) -> str:
        """What this request does, in the words its owner signs; empty when no yes covers it."""
        return next((words for ask in self.needs_a_yes if (words := ask.says(method, path))), "")

    @staticmethod
    def from_dict(doc: Any) -> Service:
        """The address is checked where the rest of the settings are read."""
        if not isinstance(doc, Mapping):
            raise ServiceError("service must be an object")
        if surprise := sorted(set(doc) - FIELDS):
            raise ServiceError(f"service has no setting {surprise[0]!r}")
        for field, shape in (("name", NAME), ("key", KEY)):
            if not isinstance(doc.get(field), str) or not shape.fullmatch(doc[field]):
                raise ServiceError(f"service.{field} must match {shape.pattern}")
        opened, asks = _open(doc.get("open", [])), _asks(doc.get("needs_a_yes"))
        for ask in asks:
            if both := next((pattern for pattern in opened if pattern.overlaps(ask.pattern)), None):
                raise ServiceError(f"a request would be both open and in need of a yes: {both} and {ask.pattern}")
        address = doc.get("host", ""), doc.get("port", 0)
        return Service(doc["name"], *address, doc["key"], opened, asks, doc.get("local_url", ""))


def _open(value: Any) -> tuple[Pattern, ...]:
    if not isinstance(value, list):
        raise ServiceError("service.open must be a list of requests")
    patterns = tuple(Pattern.parse(item) for item in value)
    for pattern in patterns:
        if GRAPHQL in {part.lower() for part in pattern.parts}:
            raise ServiceError(f"{pattern} is one address for everything: it doesn't show what a request does")
    return patterns


def _asks(value: Any) -> tuple[Ask, ...]:
    if not isinstance(value, Mapping) or not value:
        raise ServiceError("service.needs_a_yes must name at least one request and what it does")
    asks = tuple(Ask.parse(text, words) for text, words in value.items())
    for one, other in combinations(asks, 2):
        if one.pattern.overlaps(other.pattern):
            raise ServiceError(f"a request would be described twice: {one.pattern} and {other.pattern}")
    return asks
