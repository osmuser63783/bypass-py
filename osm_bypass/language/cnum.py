# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""C's number parsing, as Overpass reads numbers from queries and tag values: strtod, strtoll with base 0, atof,
atoi and atoll, with their leading blanks, partial reads and saturation."""

from __future__ import annotations

import math
import re

CSPACE = " \t\n\v\f\r"
STRTOD = re.compile(r"""[+-]?(?:
      0[xX](?:[0-9a-fA-F]+\.?[0-9a-fA-F]*|\.[0-9a-fA-F]+)(?:[pP][+-]?\d+)?
    | (?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?
    | (?i:inf(?:inity)?)
    | (?i:nan(?:\([0-9A-Za-z_]*\))?)
)""", re.X | re.ASCII)                      # C's digits are 0-9 only: "١٢" is no number there
I64 = (-2 ** 63, 2 ** 63 - 1)


def strtod(s: str):
    """(value, end, erange) like C strtod; end == 0 when nothing was parsed."""
    i = 0
    while i < len(s) and s[i] in CSPACE:
        i += 1
    m = STRTOD.match(s, i)
    if not m:
        return 0.0, 0, False
    t = m.group(0)
    body = t.lstrip("+-")
    neg = t.startswith("-")
    low = body.lower()
    if low.startswith("inf"):
        return (-math.inf if neg else math.inf), m.end(), False
    if low.startswith("nan"):
        return math.nan, m.end(), False
    if low.startswith("0x"):
        h = body[2:]
        if "p" not in h.lower():
            h += "p0"
        try:
            v = float.fromhex(("-" if neg else "") + "0x" + h)
        except OverflowError:
            return (-math.inf if neg else math.inf), m.end(), True
    else:
        v = float(t)
    mant = re.split(r"[eEpP]", body)[0]
    nonzero = any(c not in "0.xX" for c in mant)
    erange = math.isinf(v) or (nonzero and (v == 0 or abs(v) < 2.2250738585072014e-308))
    return v, m.end(), erange


def strtoll0(s: str):
    """C's strtoll(s, &end, 0): leading space, a sign, then 0x hex, 0 octal or decimal digits.
    Returns (value, rest) or (None, s) when there are no digits."""
    i, n = 0, len(s)
    while i < n and s[i] in CSPACE:
        i += 1
    sign = 1
    if i < n and s[i] in "+-":
        sign = -1 if s[i] == "-" else 1
        i += 1
    base, digits = 10, "0123456789"
    if s[i:i + 2].lower() == "0x" and i + 2 < n and s[i + 2] in "0123456789abcdefABCDEF":
        base, digits, i = 16, "0123456789abcdefABCDEF", i + 2
    elif s[i:i + 1] == "0":
        base, digits = 8, "01234567"
    j = i
    while j < n and s[j] in digits:
        j += 1
    if j == i:
        return None, s
    return sign * int(s[i:j], base), s[j:]


def atoi(text: str) -> int:
    """C atoi: blanks, a sign and digits; anything else ends it (0 if there are no digits)."""
    m = re.match(r"\s*([-+]?\d+)", text, re.ASCII)
    return int(m.group(1)) if m else 0


def atof(s: str) -> float:
    """C atof: strtod's value, 0 if nothing was read."""
    v, end, _ = strtod(s)
    return v if end else 0.0


def atoll(s: str) -> int:
    """C atoll: blanks, a sign and decimal digits, saturating at the 64-bit range; 0 if there are no digits."""
    i = 0
    while i < len(s) and s[i] in CSPACE:
        i += 1
    j = i + (1 if s[i:i + 1] in ("+", "-") else 0)
    while j < len(s) and "0" <= s[j] <= "9":
        j += 1
    try:
        return max(I64[0], min(I64[1], int(s[i:j])))
    except ValueError:
        return 0
