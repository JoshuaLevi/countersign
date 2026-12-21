"""Parts catalogue of the mock supplier, loaded from a JSON data file."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

UNIVERSAL_FIT = "universal"
_PART_FIELDS = ("sku", "name", "fits", "unit_price_minor", "notes")


class CatalogueError(ValueError):
    """The catalogue file is malformed."""


@dataclass(frozen=True)
class Part:
    sku: str
    name: str
    fits: tuple[str, ...]
    unit_price_minor: int
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku": self.sku,
            "name": self.name,
            "fits": list(self.fits),
            "unit_price_minor": self.unit_price_minor,
            "notes": self.notes,
        }


def _part_from_dict(doc: Any) -> Part:
    if not isinstance(doc, dict) or set(doc) != set(_PART_FIELDS):
        raise CatalogueError(f"part must have exactly the fields {_PART_FIELDS}: {doc!r}")
    price = doc["unit_price_minor"]
    if isinstance(price, bool) or not isinstance(price, int) or price < 0:
        raise CatalogueError(f"unit_price_minor must be a non-negative integer: {doc!r}")
    fits = doc["fits"]
    if not isinstance(fits, list) or not all(isinstance(f, str) for f in fits):
        raise CatalogueError(f"fits must be a list of strings: {doc!r}")
    if not all(isinstance(doc[name], str) for name in ("sku", "name", "notes")):
        raise CatalogueError(f"sku, name and notes must be strings: {doc!r}")
    return Part(doc["sku"], doc["name"], tuple(fits), price, doc["notes"])


@dataclass(frozen=True)
class Catalogue:
    supplier: str
    currency: str
    parts: tuple[Part, ...]

    def find(self, sku: str) -> Part | None:
        return next((part for part in self.parts if part.sku == sku), None)

    def search(self, fits: str | None = None, query: str | None = None) -> tuple[Part, ...]:
        """Filter by vehicle key and/or free text in the part name."""
        needle = (query or "").strip().lower()
        vehicle = (fits or "").strip().lower()

        def matches(part: Part) -> bool:
            fits_ok = not vehicle or vehicle in part.fits or UNIVERSAL_FIT in part.fits
            text_ok = not needle or needle in part.name.lower() or needle in part.sku.lower()
            return fits_ok and text_ok

        return tuple(part for part in self.parts if matches(part))

    @staticmethod
    def from_dict(doc: Any) -> Catalogue:
        if not isinstance(doc, dict):
            raise CatalogueError("catalogue must be an object")
        for name in ("supplier", "currency"):
            if not isinstance(doc.get(name), str) or not doc[name]:
                raise CatalogueError(f"catalogue needs a non-empty {name}")
        raw_parts = doc.get("parts")
        if not isinstance(raw_parts, list) or not raw_parts:
            raise CatalogueError("catalogue needs at least one part")
        parts = tuple(_part_from_dict(part) for part in raw_parts)
        skus = [part.sku for part in parts]
        if len(set(skus)) != len(skus):
            raise CatalogueError("duplicate sku in catalogue")
        return Catalogue(doc["supplier"], doc["currency"], parts)

    @staticmethod
    def load(path: Path) -> Catalogue:
        try:
            return Catalogue.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise CatalogueError(f"cannot load catalogue {path}: {exc}") from exc
