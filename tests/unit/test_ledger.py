"""The evidence log is append-only and tamper-evident."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from countersign.ledger import Ledger, LedgerError, _entry_hash, ledger_safe, verify

pytestmark = pytest.mark.unit


def test_entries_are_chained(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    ledger = Ledger(path)
    first = ledger.append("decision", {"allowed": False, "code": "unsigned"})
    second = ledger.append("decision", {"allowed": True, "code": "payer_signed"})
    assert first["seq"] == 1 and second["seq"] == 2
    assert second["prev"] == first["hash"]
    check = verify(path)
    assert check.ok and check.entries == 2


def test_chain_continues_after_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    Ledger(path).append("a", {})
    entry = Ledger(path).append("b", {})
    assert entry["seq"] == 2
    assert verify(path).ok


def test_an_entry_that_cannot_be_written_is_an_error(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "logs" / "ledger.jsonl")
    (tmp_path / "logs").write_text("a file where the folder should be")
    with pytest.raises(LedgerError, match="cannot write"):
        ledger.append("decision", {})


def test_editing_a_line_breaks_the_chain(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    ledger = Ledger(path)
    for code in ("unsigned", "unsigned", "payer_signed"):
        ledger.append("decision", {"code": code})
    lines = path.read_text().splitlines()
    doctored = json.loads(lines[1])
    doctored["record"]["code"] = "payer_signed"
    path.write_text("\n".join([lines[0], json.dumps(doctored, sort_keys=True), lines[2]]) + "\n")
    check = verify(path)
    assert not check.ok and check.entries == 1 and "line 2" in check.message


def test_deleting_a_line_breaks_the_chain(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    ledger = Ledger(path)
    for index in range(3):
        ledger.append("decision", {"n": index})
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0], lines[2]]) + "\n")
    assert not verify(path).ok


def _with_its_own_hash(entry: dict[str, object]) -> str:
    """A line as a careful forger writes it: the hash fits the new content."""
    return json.dumps({**entry, "hash": _entry_hash(entry)}, sort_keys=True)


def test_a_line_rewritten_with_a_fitting_hash_still_breaks_the_chain(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    ledger = Ledger(path)
    for code in ("unsigned", "unsigned", "payer_signed"):
        ledger.append("decision", {"code": code})
    lines = path.read_text().splitlines()
    second = json.loads(lines[1])
    path.write_text("\n".join([lines[0], _with_its_own_hash({**second, "record": {"code": "payer_signed"}}), lines[2]]))
    check = verify(path)
    assert not check.ok and "line 3" in check.message  # the next line names the old hash
    path.write_text("\n".join([lines[0], _with_its_own_hash({**second, "seq": 7})]))
    assert not verify(path).ok


def test_only_this_user_can_read_a_log(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    Ledger(path).append("a", {})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_missing_ledger_is_reported(tmp_path: Path) -> None:
    assert not verify(tmp_path / "nope.jsonl").ok


def test_protobuf_style_values_are_made_safe() -> None:
    assert ledger_safe({"port": 18990.0, "ratio": 0.75, "items": (1, 2.0), 3: None}) == {
        "port": 18990,
        "ratio": "0.75",
        "items": [1, 2],
        "3": None,
    }


def test_two_writers_on_one_file_keep_one_chain(tmp_path: Path) -> None:
    """The payer page and the command line both write the payer ledger."""
    path = tmp_path / "ledger.jsonl"
    page, command_line = Ledger(path), Ledger(path)
    page.append("signature", {"n": 1})
    command_line.append("signature", {"n": 2})
    page.append("route_closed", {"n": 3})
    command_line.append("route_closed", {"n": 4})
    check = verify(path)
    assert check.ok and check.entries == 4, check.message
    assert [json.loads(line)["seq"] for line in path.read_text().splitlines()] == [1, 2, 3, 4]


def test_writers_in_separate_processes_keep_one_chain(tmp_path: Path) -> None:
    import subprocess
    import sys

    path = tmp_path / "ledger.jsonl"
    script = (
        "import sys; from pathlib import Path; from countersign.ledger import Ledger\n"
        "ledger = Ledger(Path(sys.argv[1]))\n"
        "for n in range(25): ledger.append('note', {'writer': sys.argv[2], 'n': n})\n"
    )
    writers = [subprocess.Popen([sys.executable, "-c", script, str(path), name]) for name in ("a", "b", "c")]
    assert [writer.wait(timeout=30) for writer in writers] == [0, 0, 0]
    check = verify(path)
    assert check.ok and check.entries == 75, check.message
