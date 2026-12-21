"""Sum what the model relay logged from a given line on: requests, tokens, cost."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    log, first_line = Path(argv[1]), int(argv[2])
    try:
        lines = log.read_text(encoding="utf-8").splitlines()[first_line:]
    except OSError:
        lines = []
    rows = [json.loads(line) for line in lines if line.strip()]
    usage = [row.get("usage") or {} for row in rows]
    failed = sorted({row["status"] for row in rows if row["status"] != 200})
    print(
        f"requests={len(rows)} "
        f"prompt_tokens={sum(u.get('prompt_tokens', 0) or 0 for u in usage)} "
        f"completion_tokens={sum(u.get('completion_tokens', 0) or 0 for u in usage)} "
        f"cost_usd={sum(u.get('cost', 0) or 0 for u in usage):.4f} "
        f"errors={','.join(str(code) for code in failed) or 'none'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
