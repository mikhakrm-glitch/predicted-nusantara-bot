"""Sandbox entrypoint for predicted-crypto-race-02 (Python 3.13, stdlib only).

Copies PREDICTED.json from MAKEFUN_BOT_DIR (/bot) to MAKEFUN_OUTPUT_DIR (/output)
with world-readable 0644 permissions and deterministic byte-identical output.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys


def copy_bind_receipt(bot_dir: Path, output_dir: Path) -> int:
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    if not src.is_file():
        print(f"Missing bind receipt file: {src}", file=sys.stderr)
        return 1
    payload = src.read_bytes()
    if len(payload) > 16384:
        print(f"PREDICTED.json exceeds 16384 bytes: {len(payload)}", file=sys.stderr)
        return 1
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except Exception as exc:
        print(f"Invalid PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    if not isinstance(parsed, dict) or not parsed.get("handle") or not parsed.get("order") or not parsed.get("receipt"):
        print("PREDICTED.json missing handle, order, or receipt", file=sys.stderr)
        return 1
    output_dir.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(payload)
    try:
        os.chmod(dst, 0o644)
    except OSError:
        pass
    return 0


def main() -> int:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    return copy_bind_receipt(bot_dir, output_dir)


if __name__ == "__main__":
    raise SystemExit(main())
