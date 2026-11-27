# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The User-Agent of every request Bypass makes: its name and version, and what the request is for, so a data
provider can see who asks and why (Geofabrik asked for one that names the program)."""

from __future__ import annotations

import functools
import urllib.request

from osm_bypass import __version__


def user_agent(purpose: str) -> str:
    return f"osm-bypass/{__version__} ({purpose})"


@functools.cache
def _tls():
    """Certificates checked by the system's own trust store, as a browser checks them (truststore). Python's ssl
    reads only the roots already on disk; Windows fetches some of its trusted roots when they're first needed,
    so a chain whose root Windows hasn't fetched yet (Open Planet Data's: SSL.com's 2022 ECC root) fails there
    with "unable to get local issuer certificate" where a browser opens it."""
    import ssl
    import truststore
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def urlopen(req, timeout: float):
    """urllib.request.urlopen with the system's certificate check (every download Bypass makes goes through it)."""
    return urllib.request.urlopen(req, timeout=timeout, context=_tls())
