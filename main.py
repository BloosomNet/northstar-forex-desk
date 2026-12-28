"""Sandbox entrypoint for Northstar Forex Desk.

Copies PREDICTED.json from MAKEFUN_BOT_DIR (default /bot) to
MAKEFUN_OUTPUT_DIR (default /output), byte for byte. Stdlib only,
no network, deterministic.
"""

import json
import os
import sys
from pathlib import Path


def copy_receipt(bot_dir: Path, output_dir: Path) -> Path:
    source = bot_dir / "PREDICTED.json"
    raw = source.read_bytes()
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("PREDICTED.json must hold a JSON object")
    handle = parsed.get("handle")
    if not isinstance(handle, str) or not handle.strip():
        raise ValueError("PREDICTED.json must hold a non-empty handle")
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / "PREDICTED.json"
    temporary = output_dir / ".PREDICTED.json.tmp"
    temporary.write_bytes(raw)
    os.replace(temporary, destination)
    return destination


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "").strip() or "/bot")
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip() or "/output")
    try:
        destination = copy_receipt(bot_dir, output_dir)
    except Exception as exc:
        print(json.dumps({"event": "error", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps({"event": "copied", "output": str(destination)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
