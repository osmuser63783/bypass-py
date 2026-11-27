# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The engine's caches: dicts that empty themselves when full, so a server that runs for weeks keeps a bounded
amount. Their entries are cheap to work out again, so dropping them all is simpler than tracking their use."""

from __future__ import annotations


class BoundedCache(dict):
    """A dict of at most `limit` entries: adding one more empties it first. Item assignment and setdefault check
    the limit, not update."""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def __setitem__(self, key, value):
        if key not in self and len(self) >= self.limit:
            self.clear()
        super().__setitem__(key, value)

    def setdefault(self, key, default=None):
        if key not in self and len(self) >= self.limit:
            self.clear()
        return super().setdefault(key, default)
