"""Print what one OpenClaw agent turn reported: text, model, duration, tokens."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ERROR_TAIL_CHARS = 600


def main(argv: list[str]) -> int:
    result_file, error_file = Path(argv[1]), Path(argv[2])
    try:
        doc = json.loads(result_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        tail = error_file.read_text(encoding="utf-8", errors="replace")[-ERROR_TAIL_CHARS:]
        print(f"the turn produced no result. Last error output:\n{tail}", file=sys.stderr)
        return 1
    # A turn that went through a running OpenClaw gateway has its outcome one level down.
    doc = doc.get("result") or doc
    meta = doc.get("meta", {})
    agent = meta.get("agentMeta", {})
    for payload in doc.get("payloads", []):
        print(payload.get("text") or "")
    seconds = round(meta.get("durationMs", 0) / 1000)
    tokens = (agent.get("usage") or {}).get("total")
    print(f"[model {agent.get('provider')}/{agent.get('model')}, {seconds}s, {tokens} tokens]")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
