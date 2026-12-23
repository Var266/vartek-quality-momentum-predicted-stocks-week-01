#!/usr/bin/env python3
"""Sandbox entrypoint for the predicted-stocks-week-01 entry.

The make.fun sandbox is network-isolated and never trades. Live trading
happens outside it: bot.py runs on the operator's machine against
predicted.gg during the five NYSE sessions, and bind.py produces
PREDICTED.json, the signed receipt identifying the bound agent.

This entrypoint therefore does exactly one thing: copy PREDICTED.json
byte-for-byte into the output directory so the graders can read the
receipt and score the account from predicted.gg's own records.

Lookup order:
  1. $MAKEFUN_BOT_DIR/PREDICTED.json   (default /bot)
  2. PREDICTED.json beside this file   (fallback for a plain checkout)

Destination: $MAKEFUN_OUTPUT_DIR/PREDICTED.json (default /output).
Exit 0 on success, 1 with a stderr message otherwise.
"""

import os
import shutil
import sys

RECEIPT = "PREDICTED.json"


def locate(bot_dir):
    primary = os.path.join(bot_dir, RECEIPT)
    if os.path.isfile(primary):
        return primary
    beside = os.path.join(os.path.dirname(os.path.abspath(__file__)), RECEIPT)
    return beside if os.path.isfile(beside) else None


def main():
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "/bot")
    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    source = locate(bot_dir)
    if source is None:
        print(f"error: {RECEIPT} not found in {bot_dir} or beside main.py",
              file=sys.stderr)
        return 1
    destination = os.path.join(output_dir, RECEIPT)
    try:
        os.makedirs(output_dir, exist_ok=True)
        # copyfile moves raw bytes: no newline translation, no reformat.
        shutil.copyfile(source, destination)
    except OSError as exc:
        print(f"error: could not copy {source} to {destination}: {exc}",
              file=sys.stderr)
        return 1
    print(f"copied {source} -> {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
