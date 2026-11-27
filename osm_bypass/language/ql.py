# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# Parts are ports of Overpass API frontend/map_ql_parser.cc and output_formats/output_popup_factory.cc
#   (Copyright (C) 2008-2018 Roland Olbricht et al., AGPL-3.0-or-later); see NOTICE.md.
"""Parser for a declarative subset of Overpass QL.

Anything outside the subset raises `Unsupported` naming the feature, so a
caller never gets silently different results from the public Overpass.
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import threading

from osm_bypass.language import userregex
from osm_bypass.language.cnum import atof, atoi
from osm_bypass.data.folders import data_option, shell_arg
from dataclasses import dataclass, field


class QLError(Exception):
    pass


class ParseError(QLError):
    def __init__(self, msg: str, text: str, pos: int):
        line = text.count("\n", 0, pos) + 1
        col = pos - (text.rfind("\n", 0, pos) + 1) + 1
        snippet = text[max(0, pos - 20): pos + 20].replace("\n", " ")
        super().__init__(f"{msg} (line {line}, col {col}, near: ...{snippet}...)")
        self.msg, self.line, self.col = msg, line, col


class Unsupported(QLError):
    """A valid Overpass feature this local interpreter deliberately does not implement."""

    def __init__(self, feature: str, hint: str | None = None):
        self.feature, self.hint = feature, hint
        msg = f"Not supported by the local interpreter: {feature}."
        if hint:
            msg += " " + hint
        super().__init__(msg)


class RuntimeQLError(QLError):
    """An error while a parsed query runs (Overpass's runtime_error: a timeout, filters too weak). Overpass
    answers it with HTTP 200: the output printed so far, then the error as a remark (frontend/web_output.cc
    display_error(…, 200)). `overpass` is that remark's text in Overpass's own words, which clients match
    (QuickOSM's timeout regex); the message may say more. Engine._run sets `result` (the answer so far) and
    Engine.run_full `answer` (it rendered with the remark: content_type, body)."""

    def __init__(self, msg: str, overpass: str | None = None):
        super().__init__(msg)
        self.overpass = overpass or msg
        self.result: dict | None = None
        self.answer: dict | None = None


def load_hint(wsen: tuple, library: str | None = None) -> str:
    """The command that loads a box (w, s, e, n): Bypass's own, which takes S,W,N,E, into `library` (its path)
    when given, else into load-area's default library."""
    w, s, e, n = wsen
    cmd = "bypass load-area %.5f,%.5f,%.5f,%.5f" % (s, w, n, e)
    if library:
        folder, name = os.path.split(os.path.abspath(library))
        cmd += f" --library {shell_arg(name.removesuffix('.gol'))}{data_option(folder)}"
    return cmd


class IncompleteData(QLError):
    """The library lacks data the query needs (e.g. a partial load that doesn't hold an area's
    whole outline); answering would be silently wrong."""

    def __init__(self, msg: str, bbox: tuple | None = None, library: str | None = None):
        self.bbox = bbox                    # (w, s, e, n) to load for a complete answer
        if bbox:
            msg += f" Load its full extent: {load_hint(bbox, library)}"
        super().__init__(msg)


# ---------------------------------------------------------------- AST

@dataclass
class Tag:
    key: str
    op: str                  # has | not_has | eq | ne | re | nre
    value: str | None = None
    key_re: bool = False     # key is a regex ([~"k"~"v"])
    icase: bool = False


@dataclass
class Bbox:
    s: float; w: float; n: float; e: float


@dataclass
class Around:
    radius: float
    set: str | None = None                       # None -> explicit coords
    coords: list[tuple[float, float]] = field(default_factory=list)   # (lat, lon)


@dataclass
class InArea:
    set: str = "_"


@dataclass
class Poly:
    coords: list[tuple[float, float]]            # (lat, lon)


@dataclass
class Ids:
    ids: list[int]


@dataclass
class WayCount:
    kind: str                                    # way_cnt | way_link
    set: str
    lo: int
    hi: int | None                               # None -> unbounded


@dataclass
class RelFilter:
    kind: str                                    # r | w | bn | bw | br
    set: str = "_"
    role: str | None = None
    positions: list | None = None                # (w:1), (w:-1), (w:2-4): node positions in the way


@dataclass
class IfFilter:
    expr: tuple


@dataclass
class Pivot:
    set: str = "_"


@dataclass
class AreaIds:
    ids: list[int]


@dataclass
class Query:
    types: str                                   # node way relation nwr nw nr wr area
    inputs: list[str]
    filters: list
    into: str = "_"


@dataclass
class Union:
    items: list[tuple[str, object]]              # ('+'|'-', statement)
    into: str = "_"


@dataclass
class Recurse:
    op: str                                      # < > << >>
    input: str = "_"
    into: str = "_"


@dataclass
class Copy:
    input: str
    into: str = "_"


@dataclass
class Foreach:
    input: str
    var: str
    body: list


@dataclass
class For:
    input: str
    key: tuple
    body: list
    var: str = "_"


@dataclass
class If:
    cond: tuple
    then: list
    orelse: list


@dataclass
class Complete:
    input: str
    into: str
    body: list
    maxnum: int = 4096


@dataclass
class Assign:
    key: str                  # tag key, "::id", "::geom", or "::=" (every key: `::=…`, `set::=…`)
    expr: tuple | None = None
    keys_from: str | None = None   # `set::=…`: the keys of that set's elements; else the element's own


@dataclass
class Make:
    kind: str                 # "make" (once, aggregates) | "convert" (per element)
    type: str
    input: str
    assigns: list
    into: str = "_"


@dataclass
class IsIn:
    input: str | None         # None -> explicit coords
    coords: tuple | None = None
    into: str = "_"


@dataclass
class MapToArea:
    input: str = "_"
    into: str = "_"


@dataclass
class CsvSpec:
    fields: list
    header: bool = True
    sep: str = "\t"


@dataclass
class Out:
    set: str = "_"
    verbosity: str = "body"                      # ids skel body tags count
    geom: str | None = None                      # None center bb geom
    sort: str = "asc"                            # asc qt
    limit: int | None = None
    ids: bool = True                             # False: `noids`
    bbox: tuple | None = None                    # out ... (s,w,n,e): clip geometry
    meta_as_body: bool = False                   # `out meta` answered as `out body` (parse(meta_as_body=True))


@dataclass
class RecurseFilter:
    op: str                   # < << > >> inside a query: `rel(<)`, `node(>.w)`
    set: str = "_"


@dataclass
class Localize:
    input: str = "_"
    mode: str = "l"                              # l | ll | llb
    bbox: tuple | None = None                    # (s, w, n, e)
    into: str = "_"


@dataclass
class Program:
    settings: dict
    statements: list


# ---------------------------------------------------------------- scanner

_TYPES = {"node", "way", "relation", "rel", "nwr", "nw", "nr", "wr", "area", "derived"}
_UNSUPPORTED_STATEMENTS = {
    "retro": "Needs edit history, which Bypass doesn't have.",
    "timeline": "Needs edit history, which Bypass doesn't have.",
    "compare": "Needs edit history, which Bypass doesn't have.",
}
_UNSUPPORTED_FILTERS = {
    "user": "User filters need metadata Bypass doesn't have.",
    "uid": "User filters need metadata Bypass doesn't have.",
    "user_touched": "User filters need metadata Bypass doesn't have.",
    "uid_touched": "User filters need metadata Bypass doesn't have.",
    "newer": "Timestamp filters need metadata Bypass doesn't have.",
    "changed": "Timestamp filters need metadata Bypass doesn't have.",
}
_UNSUPPORTED_SETTINGS = {
    "date": "Needs edit history, which Bypass doesn't have.",
    "diff": "Needs edit history, which Bypass doesn't have.",
    "adiff": "Needs edit history, which Bypass doesn't have.",
}


# A number as Overpass's tokenizer reads it (map_ql_input.cc Tokenizer::get): a digit, or a minus before a digit
# or a dot, then digits, a dot and digits, a lowercase `e`, a minus and digits. So `1E2` is 1 and E2, `1e+2` is
# 1e, + and 2, `.5` is . and 5, and `-2.50` is one token.
NUMBER = r"\d+(?:\.\d*)?(?:e-?\d*)?|-(?=[\d.])\d*(?:\.\d*)?(?:e-?\d*)?"


# A token as Overpass's tokenizer reads it (for "X expected - Y found" and unquoted setting values)
_FOUND = re.compile(rf""""(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[A-Za-z_][A-Za-z_0-9]*|{NUMBER}|->|::|\S""")


class _S:
    def __init__(self, text: str, meta_as_body: bool = False):
        self.t = text
        self.i = 0
        self.meta_as_body = meta_as_body  # `out meta` as `out body` (bypass serve --meta-as-body)
        self.global_bbox = False          # [bbox:] set: a query statement may then have no filter
        self.query_type = ""              # the statement's type, while its filters are read
        self.depth = 0                    # Overpass's nesting depth (_MAX_DEPTH)
        self._line_at = (0, 1)            # (position, its line): statements are read forward, so counted on

    def line(self) -> int:
        """The line of the current position, counting newlines only since the last call (linear in the text)."""
        pos, line = self._line_at
        if self.i < pos:
            pos, line = 0, 1
        line += self.t.count("\n", pos, self.i)
        self._line_at = (self.i, line)
        return line

    def err(self, msg: str, pos: int | None = None):
        raise ParseError(msg, self.t, self.i if pos is None else pos)

    def ws(self):
        t, n = self.t, len(self.t)
        while self.i < n:
            c = t[self.i]
            if c.isspace():
                self.i += 1
            elif t.startswith("//", self.i):
                j = t.find("\n", self.i)
                self.i = n if j < 0 else j + 1
            elif t.startswith("/*", self.i):
                j = t.find("*/", self.i + 2)
                if j < 0:
                    self.err("unterminated comment")
                self.i = j + 2
            else:
                break

    def peek(self, s: str = "") -> bool:
        self.ws()
        return self.t.startswith(s, self.i) if s else self.i < len(self.t)

    def eat(self, s: str) -> bool:
        if self.peek(s):
            self.i += len(s)
            return True
        return False

    def expect(self, s: str):
        if not self.eat(s):
            self.err(f"parse error: '{s}' expected - '{self.found()}' found.")

    def found(self) -> str:
        """The next token, as Overpass names it in "X expected - Y found"; at the end of the query, the last
        one (the tokenizer keeps it)."""
        self.ws()
        m = _FOUND.match(self.t, self.i)
        if m:
            return m.group()
        last = _FOUND.findall(re.sub(r"//[^\n]*|/\*.*?\*/", " ", self.t, flags=re.S))
        return last[-1] if last else ""

    def word(self) -> str:
        self.ws()
        m = re.compile(r"[A-Za-z_][A-Za-z_0-9]*").match(self.t, self.i)
        if not m:
            self.err("expected a word")
        self.i = m.end()
        return m.group()

    def peek_word(self) -> str | None:
        self.ws()
        m = re.compile(r"[A-Za-z_][A-Za-z_0-9]*").match(self.t, self.i)
        return m.group() if m else None

    def number(self) -> float:
        self.ws()
        m = re.compile(r"[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?").match(self.t, self.i)
        if not m:
            self.err("expected a number")
        self.i = m.end()
        return float(m.group())

    def string(self) -> str:
        self.ws()
        q = self.t[self.i:self.i + 1]
        if q not in ('"', "'"):
            self.err("expected a quoted string")
        i = self.i + 1
        while i < len(self.t) and self.t[i] != q:
            i += 2 if self.t[i] == "\\" else 1
        if i >= len(self.t):
            self.err("unterminated string")
        text = decode_escapes(self.t[self.i + 1:i])
        if text is None:
            self.err(BELOW_32)
        self.i = i + 1
        return text

    def bare(self, stop: str) -> str:
        """Unquoted token up to whitespace or one of `stop`."""
        self.ws()
        j = self.i
        while j < len(self.t) and not self.t[j].isspace() and self.t[j] not in stop:
            j += 1
        if j == self.i:
            self.err("expected a value")
        s = self.t[self.i:j]
        self.i = j
        return s

    def stringlike(self, stop: str) -> str:
        self.ws()
        if self.t[self.i:self.i + 1] in ('"', "'"):
            return self.string()
        return self.bare(stop)


# ---------------------------------------------------------------- parser

def uses_areas(statements) -> bool:
    """Does the query use area data, as Overpass decides before running it (dispatch/scripting_core.cc
    determine_area_level): an `area` query (by tags or IDs), an area filter (`(area)`, `(area.a)`, `(area:id)`),
    `is_in` or `map_to_area` anywhere in it, run or not. Its answer's header then has the areas' timestamp."""
    for st in statements:
        if isinstance(st, (IsIn, MapToArea)):
            return True
        if isinstance(st, Query) and (st.types == "area" or any(isinstance(f, (InArea, AreaIds)) for f in st.filters)):
            return True
        if isinstance(st, Union) and uses_areas([x for _, x in st.items]):
            return True
        if isinstance(st, If) and (uses_areas(st.then) or uses_areas(st.orelse)):
            return True
        if isinstance(st, (Foreach, For, Complete)) and uses_areas(st.body):
            return True
    return False


def parse(text: str, meta_as_body: bool = False) -> Program:
    """`meta_as_body`: answer `out meta` (XML `print mode="meta"`) as `out body`, without the metadata, for
    read-only clients that ask for it by habit (Ortho4XP; `bypass serve --meta-as-body`). Off: refused.
    Metadata filters and history (`user`, `newer`, `[date:]`, …) are refused either way."""
    if "{{" in text:
        raise Unsupported("{{…}} Overpass Turbo shortcuts",
                          "Run the query through Engine.run(), which expands them (pass bbox= and center= "
                          "for {{bbox}} and {{center}}), or use the CLI's --bbox/--center.")
    with deep_enough():
        return _parse(text, meta_as_body)


def _parse(text: str, meta_as_body: bool) -> Program:
    from osm_bypass.language import xmlquery
    if xmlquery.is_xml(text):
        q = xmlquery.to_ql(text)
        try:
            return parse(q, meta_as_body)
        except ParseError as e:
            raise QLError(f"{e}. This is in the Overpass QL the XML query translates to: {q}") from None
    s = _S(text, meta_as_body)
    settings = _settings(s)
    s.global_bbox = "bbox" in settings
    stmts = []
    while s.peek():
        stmts.append(_statement(s))
    return Program(settings, stmts)


def _settings(s: _S) -> dict:
    out: dict = {}
    seen = False
    while s.peek("["):
        seen = True
        s.expect("[")
        name = s.word()
        s.expect(":")
        if name in _UNSUPPORTED_SETTINGS:
            raise Unsupported(f"[{name}:…]", _UNSUPPORTED_SETTINGS[name])
        if name not in ("out", "timeout", "maxsize", "bbox"):
            s.err(f'static error: Unknown attribute "{name}" in element "osm-script".')
        if name == "bbox":
            vals = [s.number()]
            for _ in range(3):
                if not s.eat(","):
                    s.err("static error: A bounding box needs four comma-separated values.")
                vals.append(s.number())
            if not all(-90 <= v <= 90 for v in vals[0::2]):
                s.err("static error: Latitudes in bounding boxes must be between -90.0 and 90.0.")
            if not all(-180 <= v <= 180 for v in vals[1::2]):
                s.err("static error: Longitudes in bounding boxes must be between -180.0 and 180.0.")
            # Overpass checks no order here and then reads the box as none (Bbox_Double::valid); refused as
            # its bbox filter is refused
            if vals[2] < vals[0]:
                s.err("static error: In [bbox:south,west,north,east], north must be greater than or equal to south.")
            out["bbox"] = Bbox(*vals)
        else:
            j = _setting_end(s.t, s.i)
            if j < 0:
                s.err("expected ']'")
            raw = s.t[s.i:j].strip()
            value = raw.strip("\"'")
            if name in ("timeout", "maxsize"):            # osm_script.cc reads both statically
                from osm_bypass.language import limits
                if raw[:1] not in "\"'":                  # parse_setup joins the tokens with blanks:
                    value = " ".join(_FOUND.findall(raw))  # 1Gi is "1 Gi", 0x10 is "0 x10" (refused)
                if limits.number_with_suffix(value) <= 0:
                    s.err(limits.static_error("timeout" if name == "timeout" else "element-limit"))
            s.i = j
            out[name] = value
        s.expect("]")
    if seen:
        s.expect(";")
    fmt = out.get("out", "json")
    if fmt.startswith("csv"):
        out["csv"] = _csv_spec(fmt, s)
        out["out"] = "csv"
    elif fmt.startswith("popup"):
        out["popup"] = _popup_spec(fmt[5:], s)
        out["out"] = "popup"
    elif fmt.startswith("custom"):
        raise Unsupported("[out:custom]", "It fills templates stored on the Overpass server (templates/*.wiki), "
                                          "which a local copy does not have. Use json, xml, csv or popup.")
    elif fmt not in ("json", "xml"):
        s.err(f"parse error: Unknown output format: {fmt.split('(')[0]}")
    return out


def _setting_end(t: str, i: int) -> int:
    """Index of the `]` closing a setting, skipping brackets and quotes inside it (popup specs)."""
    depth, q = 0, None
    while i < len(t):
        c = t[i]
        if q:
            if c == "\\":
                i += 1
            elif c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c in "([":
            depth += 1
        elif c in ")]":
            if depth == 0 and c == "]":
                return i
            depth -= 1
        i += 1
    return -1


# Overpass's tokens inside the popup settings (they come from the query's own tokenizer)
_POPUP_TOK = re.compile(rf"""\s*("(?:[^"\\]|\\.)*"?|'(?:[^'\\]|\\.)*'?|[A-Za-z_][A-Za-z0-9_]*|{NUMBER}
    |->|::|==|!=|\|\||&&|<<|<=|>>|>=|\S)""", re.X | re.S)
_AFTER_POPUP = "]"                     # the token after the settings: `[out:popup(…)]`


def _popup_spec(raw: str, s: _S) -> list:
    """output_popup_factory.cc: ("title"; [k=v][k2~re]; [k3]; "title key";) ..., read token by token as
    Overpass does; its first parse error is the error."""
    toks = [m.group(1) for m in _POPUP_TOK.finditer(re.sub(r"//[^\n]*|/\*.*?\*/", " ", raw, flags=re.S))]
    toks.append(_AFTER_POPUP)
    k = 0

    def cur() -> str:
        return toks[min(k, len(toks) - 1)]

    def clear_until_after(*targets, after=True):
        """tokenizer_utils.cc: the token must be one of `targets`."""
        nonlocal k
        if cur() not in targets:
            quoted = [f"'{x}'" for x in targets]
            listed = quoted[0] if len(quoted) == 1 else f"{quoted[0]} or {quoted[1]}" if len(quoted) == 2 \
                else ", ".join(quoted[:-1]) + f", or {quoted[-1]} "        # sic: two blanks before "expected"
            s.err(f"parse error: {listed} expected - '{cur()}' found.")
        k += after

    def text_token(what: str) -> str:
        """get_text_token: a quoted string (decoded), or a token starting with a letter, digit, `_` or -digit."""
        nonlocal k
        tok = cur()
        if tok[:1] in ('"', "'"):
            text = decode_escapes(tok[1:-1])
            if text is None:
                s.err(BELOW_32)
        elif re.match(r"[A-Za-z0-9_]|-\d", tok):
            text = tok
        else:
            s.err(f"parse error: {what} expected - '{tok}' found.")
        k += 1
        return text

    cats = []
    clear_until_after("(", "]", after=False)
    while cur() == "(":
        k += 1
        cat = {"title": text_token("title"), "conjs": [], "title_key": ""}
        clear_until_after(";", ")")
        while cur() == "[":
            conj = []
            while cur() == "[":
                k += 1
                key = text_token("Key")
                value, straight = ".", True
                clear_until_after("!", "~", "=", "!=", "]", after=False)
                if cur() == "!":
                    straight = False
                    k += 1
                    clear_until_after("~", "=", "]", after=False)
                if cur() in ("=", "!="):
                    straight = cur() == "="
                    k += 1
                    value = "^" + text_token("Value") + "$"
                elif cur() == "~":
                    k += 1
                    value = text_token("Value")
                clear_until_after("]")
                conj.append((key, value, straight))
            clear_until_after(";")
            cat["conjs"].append(conj)
        if cur() != ")":
            cat["title_key"] = text_token("title key")
            clear_until_after(";")
        clear_until_after(")")
        cats.append(cat)
    return cats


def _csv_spec(raw: str, s: _S) -> CsvSpec:
    raw = re.sub(r"//[^\n]*|/\*.*?\*/", "", raw, flags=re.S)        # comments inside the spec
    m = re.fullmatch(r"csv\s*\((.*)\)\s*", raw, re.S)
    if not m:
        s.err("expected [out:csv(fields; header; separator)]")
    parts, cur, q = [], [], None
    for c in m.group(1):
        if q:
            cur.append(c)
            if c == q:
                q = None
        elif c in "\"'":
            q = c
            cur.append(c)
        elif c == ";":
            parts.append("".join(cur)); cur = []
        else:
            cur.append(c)
    parts.append("".join(cur))
    fields = []
    if re.search(r"[\u201c\u201d\u2018\u2019]", parts[0]):
        s.err("CSV format specification expected (typographic quotes are not quotes)")
    for f in parts[0].split(","):
        f = f.strip()
        pre = "::" if f.startswith("::") else ""
        f = f[len(pre):].strip()
        if f[:1] in "\"'" and f[-1:] == f[:1]:
            f = decode_escapes(f[1:-1])     # decode_json: "a\tb" is a real tab
            if f is None:
                s.err(BELOW_32)
        elif pre and ":" in f:
            s.err("parse error: ',', ';', or ')'  expected - ':' found.")
        f = pre + f
        if f:
            fields.append(f)
    if not fields:
        s.err("parse error: CSV format specification expected - ')' found.")      # the field list is empty
    header = True
    if len(parts) > 1 and parts[1].strip():
        header = parts[1].strip().lower() != "false"
    sep = "\t"
    if len(parts) > 2 and parts[2].strip():
        sep = parts[2].strip().strip("\"'")
        sep = sep.replace("\\t", "\t")
    return CsvSpec(fields, header, sep)


BELOW_32 = "parse error: Invalid UTF-8 character (value below 32) in escape sequence."


def decode_escapes(body: str) -> str | None:
    r"""The inside of a quoted token, as Overpass's get_text_token and decode_json read it: \n, \t, \u with one to
    four hex digits (decode_text.cc), and \x for any other character x. None for a \u below 32, which Overpass
    refuses (BELOW_32). decode_json's short form is buggy (\u42y is U+0420); this reads it as 0x42."""
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c != "\\" or i + 1 >= len(body):
            out.append(c)
            i += 1
        elif body[i + 1] == "u":
            digits = re.match(r"[0-9a-fA-F]{0,4}", body[i + 2:i + 6]).group()
            value = int(digits, 16) if digits else 0
            if value < 0x20:
                return None
            out.append(chr(value))
            i += 2 + len(digits)
        else:
            out.append({"n": "\n", "t": "\t"}.get(body[i + 1], body[i + 1]))
            i += 2
    return "".join(out)


def _set_name(s: _S) -> str:
    s.expect(".")
    s.ws()
    if not s.peek_word():
        s.err(f"parse error: Variable expected - '{s.found()}' found.")
    return s.word()


def _into(s: _S) -> str:
    if s.eat("->"):
        return _set_name(s)
    return "_"


# map_ql_parser.cc parse_statement: a statement at depth 1024 is refused. Unions, differences, foreach and for
# add 2 to the depth of the statements inside them, complete and if add 1: at most 511 nested unions.
_MAX_DEPTH = 1024
# Those 1023 levels take a few Python frames each, in the parser and in the engine (Python 3.11+ keeps
# Python-to-Python calls off the C stack, so a higher limit is safe).
_RECURSION_LIMIT = 20_000
_deep = {"lock": threading.Lock(), "users": 0, "saved": None}


@contextlib.contextmanager
def deep_enough():
    """Python's recursion limit raised to _RECURSION_LIMIT while a query is parsed or run, and the caller's own
    limit back once the last query running has ended (threads of a program using the Python API can run several
    at once): setting it at import changed it for every program that imports Bypass."""
    with _deep["lock"]:
        if _deep["users"] == 0:
            _deep["saved"] = sys.getrecursionlimit()
            if _deep["saved"] < _RECURSION_LIMIT:
                sys.setrecursionlimit(_RECURSION_LIMIT)
        _deep["users"] += 1
    try:
        yield
    finally:
        with _deep["lock"]:
            _deep["users"] -= 1
            if _deep["users"] == 0:
                sys.setrecursionlimit(_deep["saved"])


def _statement(s: _S):
    """One statement, with `line` (where it starts) for runtime errors: Overpass names the statement and its
    line ('Query timed out in "query" at line 3 …')."""
    s.ws()
    if s.depth >= _MAX_DEPTH:
        s.err("parse error: Nesting of statements is limited to 1023 levels")
    line = s.line()
    st = _statement_body(s)
    st.line = line                  # not a dataclass field: equality and repr stay as they were
    return st


def _statement_body(s: _S):
    """A leading `.set` is the input of out/convert/complete/map_to_area/local/is_in and the recursions; on
    its own (`.a;`, `.a->.b;`) it copies the set."""
    if s.peek("("):
        return _parse_union(s)
    inp = _set_name(s) if s.peek(".") else None
    op = _recursion_op(s)
    if op:
        return _finish(s, lambda into: Recurse(op, inp or "_", into))
    w = s.peek_word()
    handler = _WITH_INPUT.get(w) or (_WITHOUT_INPUT.get(w) if inp is None else None)
    if handler is not None:
        return handler(s, inp)
    if inp is not None:
        return _finish(s, lambda into: Copy(inp, into))
    if w in _TYPES:
        return _query(s)
    if w in _UNSUPPORTED_STATEMENTS:
        raise Unsupported(w, _UNSUPPORTED_STATEMENTS[w])
    s.err(f'parse error: Unknown type "{w if w is not None else s.found()}"')


def _recursion_op(s: _S):
    for op in ("<<", ">>", "<", ">"):
        if s.peek(op):
            s.expect(op)
            return op
    return None


def _finish(s: _S, build):
    """`->.into;` and the statement built with it."""
    into = _into(s)
    s.expect(";")
    return build(into)


def _make_statement(s: _S, inp):
    if inp is not None:                    # make takes no input set (Overpass: static error)
        s.err('static error: Unknown attribute "from" in element "make".')
    return _make(s, "_")


def _complete_statement(s: _S, inp):
    s.word()
    return _complete(s, inp or "_")


def _map_to_area_statement(s: _S, inp):
    s.word()
    return _finish(s, lambda into: MapToArea(inp or "_", into))


def _local_statement(s: _S, inp):
    s.word()
    return _localize(s, inp or "_")


def _is_in_statement(s: _S, inp):
    """`[.set] is_in` (the set's nodes) or `is_in(lat,lon)`."""
    s.word()
    if inp is None and s.eat("("):
        lat = s.number()
        lon = s.number() if s.eat(",") else 1000.0         # Overpass: is_in(1) is a bad longitude
        s.expect(")")
        for name, v, lim in (("lat", lat, 90), ("lon", lon, 180)):
            if not -lim <= v <= lim:
                s.err(f'static error: For the attribute "{name}" of the element "coord-query" the only allowed '
                      f"values are floats between -{lim}.0 and {lim}.0.")
        return _finish(s, lambda into: IsIn(None, (lat, lon), into))
    return _finish(s, lambda into: IsIn(inp or "_", None, into))


def _if_statement(s: _S, inp):
    from osm_bypass.engine.expr import check_operands, parse_expr
    s.word()
    s.expect("(")
    check_operands(s.t, s.i, parenthesized=True)
    ast, end = parse_expr(s.t, s.i, s.t, element=False)
    s.i = end
    s.expect(")")
    then = _body(s, 1)
    orelse = []
    if s.peek_word() == "else":
        s.word()
        orelse = _body(s, 1)
    return If(ast, then, orelse)


_WITH_INPUT = {           # statements that may follow `.set`
    "out": lambda s, inp: _out(s, inp or "_"),
    "make": _make_statement,
    "convert": lambda s, inp: _make(s, inp or "_"),
    "complete": _complete_statement,
    "map_to_area": _map_to_area_statement,
    "local": _local_statement,
    "is_in": _is_in_statement,
}
_WITHOUT_INPUT = {        # statements that take no leading `.set` (loops name their input after the keyword)
    "foreach": lambda s, inp: _loop(s),
    "for": lambda s, inp: _loop(s),
    "if": _if_statement,
}


def _localize(s: _S, inp: str) -> Localize:
    st = Localize(input=inp)
    w = s.peek_word()
    if w is not None and not s.peek("->"):
        st.mode = s.word()
        if st.mode not in ("l", "ll", "llb"):
            s.err('static error: Localize must have one of the values "l", "ll", or "llb". "l" is the default value.')
    if s.eat("("):
        vals = [s.number()]
        for _ in range(3):
            s.expect(",")
            vals.append(s.number())
        s.expect(")")
        so, we, no, ea = vals
        if not (-90 <= so <= 90 and -90 <= no <= 90 and no >= so and -180 <= we <= 180 and -180 <= ea <= 180):
            s.err("static error: invalid bbox for local")
        st.bbox = (so, we, no, ea)
    st.into = _into(s)
    s.expect(";")
    return st


def _parse_union(s: _S) -> Union:
    s.expect("(")
    items = []
    sign = "+"
    difference = False
    while not s.peek(")"):
        if not s.peek():                    # the union is left open at the end of the query
            s.err("parse error: difference always requires two operands" if difference else
                  "parse error: Unexpected end of input.")
        glued = re.match(NUMBER, s.t[s.i:]) if s.peek("-") else None
        if glued and len(glued.group()) > 1:      # `-.a`, `-5`: one token, no statement starts with it
            s.err(f'parse error: Unknown type "{glued.group()}"')
        if s.peek("-"):
            # Overpass: a difference is exactly `( A; - B; )`
            if len(items) != 1 or difference:
                s.err('parse error: Unknown type "-"' if not difference else
                      "parse error: difference always requires two operands")
            s.expect("-")
            sign, difference = "-", True
            continue
        if difference and len(items) == 2:
            s.err("parse error: difference always requires two operands")
        s.depth += 2
        st = _statement(s)
        s.depth -= 2
        items.append((sign, st))
        sign = "+"
    s.expect(")")
    into = _into(s)
    _no_output_inside(s, "difference" if difference else "union", [st for _, st in items])
    s.expect(";")
    return Union(items, into)


def _no_output_inside(s: _S, parent: str, statements: list):
    """union.cc, difference.cc add_statement: a statement with no result set (out, if) is a static error,
    reported when the union or difference is complete."""
    for st in statements:
        name = "print" if isinstance(st, Out) else "if" if isinstance(st, If) else None
        if name:
            s.err(f'static error: Element "{name}" cannot be subelement of element "{parent}".')


def _query(s: _S) -> Query:
    t = s.word()
    t = "relation" if t == "rel" else t
    s.query_type = t
    inputs: list[str] = []
    filters: list = []
    while True:
        if s.peek("."):
            inputs.append(_set_name(s))
        elif s.peek("["):
            tag = _tag(s)
            if tag is not None:
                filters.append(tag)
        elif s.peek("("):
            filters.extend(_paren(s, inputs))
        else:
            break
    for f in filters:                       # recurse.cc: the element types each recursion produces
        kind = getattr(f, "kind", None) if isinstance(f, (RelFilter, WayCount)) else None
        ok = _RECURSION_RESULTS.get(kind)
        if ok and t not in ok[0]:
            s.err(f"parse error: A recursion of type '{kind}' produces {ok[1]}.")
    if t == "derived" and any(isinstance(f, Ids) for f in filters):
        s.err('static error: For the attribute "type" of the element "id-query" the only allowed values are '
              '"node", "way", "relation", or "area".')
    into = _into(s)
    if not filters and not inputs and not s.global_bbox:            # after probe_into, as Overpass
        s.err("parse error: An empty query is not allowed")
    s.expect(";")
    return Query(t, inputs, filters, into)


_RECURSION_RESULTS = {
    "r": ({"node", "way", "relation", "nwr", "nw", "wr", "nr"}, "nodes, ways, or relations"),
    "w": ({"node"}, "nodes"), "way_link": ({"node"}, "nodes"), "way_cnt": ({"node"}, "nodes"),
    "br": ({"relation"}, "relations"), "bw": ({"relation"}, "relations"),
    "bn": ({"way", "relation", "wr"}, "ways or relations"),
}


_UNQUOTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _atof(s: _S) -> float:
    """around.cc reads its arguments as raw tokens through C atof: `latNode1` is 0."""
    s.ws()
    if s.t[s.i:s.i + 1] in ('"', "'"):
        tok = s.string()
    else:
        m = _UNQUOTED.match(s.t, s.i)
        if not m:
            s.err("expected a number")
        s.i = m.end()
        tok = m.group(0)
    return atof(tok)


def _token(s: _S, after: str, what: str = "Value") -> str:
    """A quoted string, or an unquoted identifier or number as Overpass's tokenizer reads them
    (no colons, dashes, dots or non-ASCII letters without quotes)."""
    s.ws()
    if s.t[s.i:s.i + 1] in ('"', "'"):
        return s.string()
    m = _UNQUOTED.match(s.t, s.i)
    if not m:
        c = s.t[s.i:s.i + 1] or "end of input"
        s.err(f"parse error: {what} expected - '{c}' found.")
    s.i = m.end()
    c = s.t[s.i:s.i + 1]
    if c and c not in after and not c.isspace():
        s.err(f"parse error: {after_msg(after)} expected - '{c}' found.")
    return m.group(0)


def after_msg(after: str) -> str:
    return {"]": "']'", "],": "']'", "~": "'~'"}.get(after, "'!', '~', '=', '!=', or ']' ")


def _regex(s: _S, pattern: str) -> str:
    """Overpass compiles regexes as POSIX ERE: Perl-only syntax is a static error there, and POSIX
    bracket classes need translating for Python's re."""
    if "(?" in pattern:
        s.err(f'static error: Invalid regular expression: "{pattern}"')
    translated = _posix_classes(pattern)
    try:
        re.compile(translated)
    except re.error:
        s.err(f'static error: Invalid regular expression: "{pattern}"')
    if not userregex.valid(translated):            # it's matched by the regex module (userregex)
        s.err(f'static error: Invalid regular expression: "{pattern}"')
    return translated


_POSIX = {"alpha": "a-zA-Z", "digit": "0-9", "alnum": "a-zA-Z0-9", "upper": "A-Z", "lower": "a-z",
          "space": " \\t\\n\\r\\f\\v", "blank": " \\t", "punct": "!-/:-@\\[-`{-~", "xdigit": "0-9A-Fa-f",
          "cntrl": "\\x00-\\x1f\\x7f", "print": " -~", "graph": "!-~"}


def _posix_classes(p: str) -> str:
    return re.sub(r"\[:([a-z]+):\]", lambda m: _POSIX.get(m.group(1), m.group(0)), p)


def _tag(s: _S) -> Tag:
    s.expect("[")
    if s.eat("!"):
        key = _nonempty_key(s, _token(s, "]", "Key"))
        s.expect("]")
        return Tag(key, "not_has")
    if s.eat("~"):
        key = _regex(s, _nonempty_key(s, _token(s, "~", "Key")))
        s.expect("~")
        val = _regex(s, _token(s, "],"))
        icase = _icase(s)
        s.expect("]")
        return Tag(key, "re", val, key_re=True, icase=icase)
    key = _token(s, "=!~]", "Key")
    s.ws()
    for tok, op in (("!=", "ne"), ("!~", "nre"), ("=", "eq"), ("~", "re")):
        if s.eat(tok):
            if op in ("re", "nre"):
                val = _regex(s, _token(s, "],"))
                icase = _icase(s)
            else:                              # `,i` only follows a regex: "']' expected - ',' found."
                val, icase = _token(s, "]"), False
            s.expect("]")
            if op in ("eq", "ne") and val == "":
                return None                 # map_ql_parser.cc adds no clause for [k=""] / [k!=""]
            return Tag(_nonempty_key(s, key), op, val, icase=icase)
    s.expect("]")
    return Tag(_nonempty_key(s, key), "has")


def _nonempty_key(s: _S, key: str) -> str:
    """query.cc (Has_Kv_Statement): a tag filter needs a key, or a key regex, that isn't empty."""
    if key == "":
        s.err('static error: For the attribute "k" of the element "has-kv" the only allowed values are non-empty '
              'strings.')
    return key


def _icase(s: _S) -> bool:
    if s.eat(","):
        if s.word() != "i":
            s.err("expected 'i' after ','")
        return True
    return False


def _paren(s: _S, inputs: list[str]) -> list:
    """One parenthesised filter: `(.set)` (an input set), `(<)`, a bbox or ID, or `(name…)`."""
    from osm_bypass.engine.expr import check_operands
    s.expect("(")
    check_operands(s.t, s.i, parenthesized=True)
    s.ws()
    c, nxt = s.t[s.i:s.i + 1], s.t[s.i + 1:s.i + 2]
    flt = None
    if (c == "." and nxt.isdigit()) or (c == "-" and not nxt.isdigit()) or c == "+":
        # statement.cc create_criterion: a bbox or an ID starts with a digit or a minus and a digit
        s.err("parse error: Unknown query clause")
    if c == ".":
        inputs.append(_set_name(s))
    elif c in "<>":
        flt = _recurse_filter(s)
    elif c.isdigit() or c == "-":
        flt = _bbox_or_id(s)
    else:
        w = s.word()
        if w in _UNSUPPORTED_FILTERS:
            raise Unsupported(f"({w}:…)", _UNSUPPORTED_FILTERS[w])
        parse_filter = _NAMED_FILTERS.get(w)
        if parse_filter is None:
            s.err(f"unknown filter {w!r}")
        flt = parse_filter(s, w)
    s.expect(")")
    return [flt] if flt is not None else []


def _optional_set(s: _S, default="_"):
    return _set_name(s) if s.peek(".") else default


def _int_list(s: _S) -> list:
    ids = [int(s.number())]
    while s.eat(","):
        ids.append(int(s.number()))
    return ids


def _recurse_filter(s: _S):
    """`(<)`, `(<<)`, `(>)`, `(>>)`, optionally `.set`."""
    op = "<<" if s.eat("<<") else ">>" if s.eat(">>") else "<" if s.eat("<") else (s.expect(">") or ">")
    return RecurseFilter(op, _optional_set(s))


def _bbox_or_id(s: _S):
    nums = [s.number()]
    while s.eat(","):
        nums.append(s.number())
    if len(nums) == 4:
        for name, v, lim in zip("swne", nums, (90, 180, 90, 180)):
            if not -lim <= v <= lim:
                s.err(f'static error: For the attribute "{name}" of the element "bbox-query" the only allowed '
                      f"values are floats between -{lim}.0 and {lim}.0.")
        if nums[2] < nums[0]:
            s.err('static error: The value of attribute "n" of the element "bbox-query" must always be greater '
                  'or equal than the value of attribute "s".')
        return Bbox(*nums)
    if len(nums) == 1:
        return Ids([_positive_id(s, nums[0])])
    s.err("expected one id or four bbox values")


def _if_filter(s: _S, w):
    from osm_bypass.engine.expr import parse_expr
    s.expect(":")
    ast, end = parse_expr(s.t, s.i, s.t)
    s.i = end
    return IfFilter(ast)


def _positive_id(s: _S, v) -> int:
    if v == 0:
        s.err('static error: For the attribute "ref" of the element "id-query" the only allowed values are '
              "positive integers.")
    return int(v)


def _id_filter(s: _S, w):
    s.expect(":")
    s.ws()
    if not (s.t[s.i:s.i + 1].isdigit() or s.t[s.i:s.i + 1] == "-"):
        _positive_id(s, 0)
    return Ids([_positive_id(s, v) for v in _int_list(s)])


def _around_filter(s: _S, w):
    """`(around:r)` (around `_`), `(around.set:r)`, `(around:r,lat,lon[,lat,lon…])`."""
    setname = _optional_set(s, None)
    s.expect(":")
    s.ws()
    if s.t[s.i:s.i + 1] in (")", ""):
        s.err("parse error: around requires the radius as first argument")
    radius = _atof(s)
    if radius < 0:
        s.err('static error: For the attribute "radius" of the element "around" the only allowed '
              'values are nonnegative floats.')
    coords = []
    if setname is None:
        if not s.eat(","):
            setname = "_"
        else:
            nums = [_atof(s)]
            while s.eat(","):
                nums.append(_atof(s))
            if len(nums) % 2:
                s.err("parse error: around requires an odd number of arguments")
            coords = [_around_point(s, lat, lon) for lat, lon in zip(nums[0::2], nums[1::2])]
    elif s.peek(","):
        s.err("parse error: around requires an odd number of arguments")
    return Around(radius, setname, coords)


def _around_point(s: _S, lat: float, lon: float):
    if not -90 <= lat <= 90:
        s.err('static error: For the attribute "lat" of the element "around" the only '
              'allowed values are floats between -90.0 and 90.0 or an empty value.')
    if not -180 <= lon <= 180:
        s.err('static error: For the attribute "lon" of the element "around" the only '
              'allowed values are floats between -1800.0 and 180.0 or an empty value.')     # sic
    return lat, lon


def _poly_filter(s: _S, w):
    s.expect(":")
    text = s.string()
    bounds = 'static error: For the attribute "bounds" of the element "polygon-query" '
    edges, pos = [], 0
    while True:                            # while (in.good()) { in >> lat; ...; in >> lon; }
        lat, pos, good = _stream_double(text, pos)
        if not good:
            s.err(bounds + "an even number of float values must be provided.")
        lon, pos, good = _stream_double(text, pos)
        edges.append((lat, lon))
        if not good:
            break
    if len(edges) < 3:
        s.err(bounds + "at least 3 lat/lon float value pairs must be provided.")
    if not all(-90 <= la <= 90 for la, _ in edges):
        s.err(bounds + "the only allowed values for latitude are floats between -90.0 and 90.0.")
    if not all(-180 <= lo <= 180 for _, lo in edges):
        s.err(bounds + "the only allowed values for longitude are floats between -180.0 and 180.0.")
    return Poly(edges)


_STREAM_DOUBLE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _stream_double(text: str, pos: int):
    """`istream >> double`: (value, position, stream still good). A failed read gives 0 and a bad
    stream; reaching the end of the text also leaves it not good (eofbit)."""
    while pos < len(text) and text[pos].isspace():
        pos += 1
    m = _STREAM_DOUBLE.match(text, pos)
    if not m:
        return 0.0, pos, False
    return float(m.group()), m.end(), m.end() < len(text)


def _area_filter(s: _S, w):
    """`(area:ID,…)` or `(area[.set])`."""
    if s.eat(":"):
        ids = _int_list(s)
        if len(ids) == 1 and ids[0] <= 0:      # area_query.cc: one ID, read with atoll
            s.err('static error: For the attribute "ref" of the element "area-query" the only allowed values are '
                  "positive integers.")
        return AreaIds(ids)
    return InArea(_optional_set(s))


def _pivot_filter(s: _S, w):
    return Pivot(_optional_set(s))


def _way_count_filter(s: _S, w):
    """`(way_cnt[.set]:lo[-[hi]])`, `(way_link…)`."""
    setname = _optional_set(s)
    s.expect(":")
    s.ws()
    if not (s.t[s.i:s.i + 1].isdigit() or s.t[s.i:s.i + 1] == "-"):
        s.err("static error: lower must be an integer greater or equal 1")
    lo = int(s.number())
    if lo < 1:
        s.err("static error: lower must be an integer greater or equal 1")
    hi: int | None = lo
    if s.eat("-"):
        s.ws()
        hi = int(s.number()) if s.t[s.i:s.i + 1].isdigit() else None
        if hi is not None and hi < lo:
            s.err("static error: upper must be an integer greater or equal lower")
    return WayCount(w, setname, lo, hi)


def _rel_filter(s: _S, w):
    """`(r[.set][:role])`, `(bn…)`, `(bw…)`, `(br…)`; `(w[.set][:positions])`. Roles are raw tokens
    (quotes optional); a way's node positions are `1`, `-1`, `2-4`, comma-separated."""
    setname = _optional_set(s)
    role, positions = None, None
    if s.eat(":"):
        s.ws()
        if w == "r" or s.query_type == "relation":         # recurse.cc: role for relations ...
            role = _token(s, ",)", "Role")
        elif w == "w" or s.query_type == "way":            # ... node positions for ways
            positions = _positions(s)
        elif w == "bn" and s.query_type == "wr":
            s.err("parse error: A recursion of type 'bn' cannot have restrictions.")
        else:
            _token(s, ",)", "Role")                        # bw, br on a wrong type: refused in _query
    return RelFilter(w, setname, role, positions)


_MAX_POSITIONS = 100         # in one (w:…) or (bn:…) list; real queries name one or two (first, last)


def _positions(s: _S) -> list:
    out = _position_list(s)
    if len(out) > _MAX_POSITIONS:
        s.err(f"static error: A positions list can have at most {_MAX_POSITIONS} entries.")
    return out


def _position_list(s: _S) -> list:
    out = []
    while True:
        s.ws()
        start = s.i
        if not re.match(r"[-+]?\d", s.t[s.i:s.i + 2]):    # a word or a quoted string
            out += [(p, p) for p in _atoll_positions(s, _token(s, ",)", "Value"))]
            if not s.eat(","):
                return out
            continue
        a = b = int(s.number())
        if a == 0:
            s.err(f"static error: Invalid pos '{s.t[start:s.i]}' in positions list.")
        nxt = s.t[s.i + 1:s.i + 3]
        if s.peek("-") and (nxt[:1].isdigit() or (nxt[:1] == "-" and nxt[1:2].isdigit())):
            s.expect("-")
            b = int(s.number())
        out.append((a, b))
        if not s.eat(","):
            return out


def _atoll_positions(s: _S, tok: str) -> list:
    """recurse.cc: the tokens after `:` are joined with commas, split again and read with atoll, so a quoted
    "1,-1" is two positions; a piece without leading digits is 0, an invalid position."""
    out = []
    for piece in tok.split(","):
        m = re.match(r"\s*[-+]?\d+", piece)
        if not m or int(m.group()) == 0:
            s.err(f"static error: Invalid pos '{piece}' in positions list.")
        out.append(int(m.group()))
    return out


_NAMED_FILTERS = {
    "if": _if_filter, "pivot": _pivot_filter, "id": _id_filter, "around": _around_filter,
    "poly": _poly_filter, "area": _area_filter, "way_cnt": _way_count_filter, "way_link": _way_count_filter,
    "r": _rel_filter, "w": _rel_filter, "bn": _rel_filter, "bw": _rel_filter, "br": _rel_filter,
}


def _out(s: _S, setname: str) -> Out:
    if s.word() != "out":
        s.err("expected 'out'")
    o = Out(set=setname)
    while True:
        w = s.peek_word()
        if w is not None:
            s.word()
            if w in ("ids", "skel", "body", "tags", "count"):
                o.verbosity = w
            elif w in ("center", "bb", "geom"):
                o.geom = w
            elif w == "noids":
                o.ids = False
            elif w in ("asc", "qt"):
                o.sort = w
            elif w == "quirks":
                s.err('static error: For the attribute "mode" of the element "print" the only allowed values are '
                      '"ids_only", "skeleton", "body", "tags",  "count", or "meta".')
            elif w == "meta" and s.meta_as_body:
                o.verbosity, o.meta_as_body = "body", True
            elif w == "meta":
                raise Unsupported("out meta",
                                  "Version, timestamp, changeset and user are not in the library.")
            else:
                s.err(f'parse error: Invalid parameter for print: "{w}"')
        elif s.peek("") and s.t[s.i:s.i + 1].isdigit():
            o.limit = int(s.number())
        elif s.peek("("):                      # (s,w,n,e): clip printed geometry to this box
            s.expect("(")
            vals = [s.number()]
            for _ in range(3):
                s.expect(",")
                vals.append(s.number())
            s.expect(")")
            so, we, no, ea = (float(v) for v in vals)
            if not (-90 <= so <= 90 and -90 <= no <= 90 and no >= so and -180 <= we <= 180 and -180 <= ea <= 180):
                s.err("static error: invalid bbox for print")
            o.bbox = (so, we, no, ea)
        elif s.peek() and not s.peek(";"):
            s.err(f'parse error: Invalid parameter for print: "{s.found()}"')
        else:
            break
    s.expect(";")
    return o


def _body(s: _S, levels: int) -> list:
    """Statements inside `( ... )` or `{ ... }` after foreach/for (`levels` 2) or complete/if (1)."""
    close = ")" if s.eat("(") else "}" if s.eat("{") else None
    if close is None:
        s.err(f"parse error: '(' or '{{' expected - '{s.found()}' found.")
    stmts = []
    s.depth += levels
    while not s.peek(close):
        if not s.peek():
            s.depth -= levels
            return stmts              # Overpass runs a block left open at the end of the query
        stmts.append(_statement(s))
    s.depth -= levels
    s.expect(close)
    s.eat(";")
    return stmts


def _loop(s: _S):
    kw = s.word()
    inp = _set_name(s) if s.peek(".") else "_"
    var = _into(s)
    if kw == "foreach":
        return Foreach(inp, var, _body(s, 2))
    from osm_bypass.engine.expr import check_operands, parse_expr
    s.expect("(")
    check_operands(s.t, s.i, parenthesized=True)
    ast, end = parse_expr(s.t, s.i, s.t, container_ok=True)
    s.i = end
    s.expect(")")
    return For(inp, ast, _body(s, 2), var)


def _make(s: _S, inp: str) -> Make:
    from osm_bypass.engine.expr import check_operands
    kind = s.word()
    if not s.peek_word():
        if s.peek() and not (s.peek(";") or s.peek("->")):
            s.err(f"parse error: Element class name expected - '{s.found()}' found.")
        s.err("static error: The attribute type must be set to a nonempty string.")
    typ = s.word()
    check_operands(s.t, s.i, parenthesized=False)
    assigns = []
    valued = set()                      # keys given a value so far (a set: a make can list thousands)
    s.ws()
    while not (s.peek(";") or s.peek("->")):
        generic = _GENERIC_KEY.match(s.t, s.i)
        if generic:
            keys_from = generic.group(1)
            if kind == "make" and keys_from is None:
                s.err("parse error: The generic tag set property can only be called from convert")
            s.i = generic.end()
            if "::=" in valued:
                s.err(f"static error: A {kind} statement can have at most one any-key set-prop statement.")
            assigns.append(Assign("::=", _assigned_value(s, kind, "string"), keys_from))
            valued.add("::=")
        elif s.eat("!"):
            # set_prop.cc: `!key` declares the key without a value -- ::=:: then leaves it out
            assigns.append(Assign(s.stringlike("=,;-")))
        else:
            if s.eat("::"):
                key = "::" + s.word()
            else:
                quoted = s.t[s.i:s.i + 1] in "\"'"
                key = s.stringlike("=,;")
                special = re.search(r"[^A-Za-z0-9_]", key)
                if special and not quoted:
                    s.err(f'parse error: if special character "{special.group()}" is present in property name then '
                          "the property name must be in quotes")
            s.expect("=")
            if key.startswith("::") and key not in ("::id", "::geom"):
                s.err('parse error: The only allowed special properties are "id" and "geometry"')
            ast = _assigned_value(s, kind, "geometry" if key == "::geom" else "string")
            if key in ("::id", "::geom") and key in valued:
                what = "the id" if key == "::id" else "the geometry"
                stmt = kind if key == "::id" else "make"          # Overpass says "make" for convert's ::geom
                s.err(f"static error: A {stmt} statement can have at most one set-prop statement of subtype "
                      f"setting {what}.")
            if not key.startswith("::") and key in valued:
                s.err(f'static error: A key cannot be added twice to an element: "{key}"')
            assigns.append(Assign(key, ast))
            valued.add(key)
        if not s.eat(","):
            break
    into = _into(s)
    s.expect(";")
    return Make(kind, typ, inp, assigns, into)


# `::=…` (every key of the element) or `set::=…` (every key in that set), blanks allowed between the
# tokens; `::id=` and `::geom=` are special properties instead (set_prop.cc)
_GENERIC_KEY = re.compile(r"(?:([A-Za-z_][A-Za-z_0-9]*)\s*)?::\s*=")


def _assigned_value(s: _S, kind: str, want: str):
    """The expression right of `=` in make/convert; `::` in it is the value of the key being set."""
    from osm_bypass.engine.expr import parse_expr
    s.ws()
    if s.t[s.i:s.i + 1] in (";", ",", ""):
        s.err("parse error: To set a property it must have a value to the right of the equal sign")
    ast, s.i = parse_expr(s.t, s.i, s.t, want=want, element=kind == "convert")
    return ast


# complete.cc: the maximum loop number, read with atoi
_MAX_COMPLETE_LOOPS, _DEFAULT_COMPLETE_LOOPS = 1048576, 4096


def _complete(s: _S, inp: str) -> Complete:
    """map_ql_parser.cc parse_complete: `complete`, then `(maximum loop number)`, `.from`, `->.into` and the
    body, in that order. A `(` right after `complete` is always the number, never a body."""
    maxnum = _DEFAULT_COMPLETE_LOOPS
    if s.eat("("):
        raw = _text_token(s, "maximum loop number")
        s.expect(")")
        n = atoi(raw)
        if not 1 <= n <= _MAX_COMPLETE_LOOPS:
            s.err('static error: Maximum loop number for complete must be an integer between "1" and '
                  f'"{_MAX_COMPLETE_LOOPS}".')
        maxnum = n
    if s.peek(".") and inp == "_":
        inp = _set_name(s)
    into = _into(s)
    return Complete(inp, into, _body(s, 1), maxnum)


def _text_token(s: _S, what: str) -> str:
    """tokenizer_utils.cc get_text_token: a quoted string (decoded), or a token that starts with a letter, a
    digit, `_`, or a minus and a digit."""
    s.ws()
    if s.t[s.i:s.i + 1] in ('"', "'"):
        return s.string()
    m = re.compile(rf"[A-Za-z_][A-Za-z0-9_]*|{NUMBER}").match(s.t, s.i)
    if not m or (m.group().startswith("-") and not m.group()[1:2].isdigit()):
        s.err(f"parse error: {what} expected - '{s.found()}' found.")
    s.i = m.end()
    return m.group()
