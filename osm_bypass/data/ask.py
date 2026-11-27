# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The question before a download, the same for every command: in a terminal y/N; elsewhere it says how to
confirm. What is fetched, and how big, is said by the caller first, whether it asks or not."""

from __future__ import annotations

import sys


def confirm(what: str, yes: bool, error) -> None:
    """Return if the user agrees to `what` (or `yes` was given); otherwise raise `error(message)`: without a
    terminal it says how to confirm, and a no is "Cancelled."."""
    if yes:
        return
    if not sys.stdin.isatty():
        raise error(f"{what}. Run in a terminal to confirm, or pass --yes.")
    try:
        answer = input(f"{what}. Continue? [y/N] ")
    except (EOFError, KeyboardInterrupt):          # Ctrl-D or Ctrl-C at the prompt: a no
        print(file=sys.stderr)
        raise error("Cancelled.") from None
    if answer.strip().lower() not in ("y", "yes"):
        raise error("Cancelled.")
