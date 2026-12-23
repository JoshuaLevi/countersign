"""What several of these tests need from the machine they run on."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture
def short_folder() -> Iterator[Path]:
    """For sockets: their path has room for about 100 characters, and pytest's folders are longer."""
    folder = Path(tempfile.mkdtemp(prefix="cs-"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)
