# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# Parts are ports of Overpass API statements/*_operators.cc, string_endomorphisms.cc, aggregators.cc,
#   set_list_operators.cc, explicit_geometry.cc and data/utils.h
#   (Copyright (C) 2008-2018 Roland Olbricht et al., AGPL-3.0-or-later); see NOTICE.md.
"""Overpass QL evaluator expressions: `if:` filters and `make`/`convert` values.

Values are strings, as in Overpass; arithmetic and ordered comparison use numbers
when both sides parse as numbers.
"""

from __future__ import annotations

import functools
import math
import re
from typing import NamedTuple

from osm_bypass.geo import geometry as G
from osm_bypass.language.cnum import CSPACE, I64, strtod
from osm_bypass.language.ql import BELOW_32, NUMBER, ParseError, QLError, Unsupported, decode_escapes


# ---------------------------------------------------------------- AST (tuples)
#  ("lit", str) ("tag", expr) ("call", name, [args]) ("un", op, e)
#  ("bin", op, a, b) ("cond", c, a, b) ("val",)  # _.val in `for`
#  ("prop", set, key)  # any other set key: "" ("generic",)  # `::` in make/convert, see bind_key

_UNSUPPORTED_FUNCS = {"version", "timestamp", "changeset", "uid", "user"}
_COUNT_TYPES = {"nodes", "ways", "relations", "deriveds", "nwr", "nw", "wr", "nr"}
_RAW_TOKEN_ARG = ("is_tag", "count_by_role", "count_distinct_by_role")
_TYPE_WORDS = ("nodes", "ways", "relations", "rels")     # tag_value.cc: rels is relations


class _Fn(NamedTuple):
    """An evaluator function: what Overpass checks about its arguments and where it may be called."""
    eval: str | None               # Overpass's evaluator name in type errors
    aggregate: bool = False        # set.f(...): min, max, sum, ...
    args: int | None = None        # most arguments it takes (None: any)
    at_least: str | None = None    # its error for none: "need" (aggregates) or "one_or_more"
    pure: bool = False             # needs no element
    member: bool = False           # needs a member (inside per_member, per_vertex)
    geometry: bool = False         # returns a geometry
    geometry_args: bool = False    # its arguments are geometries
    tag_only: bool = False         # depends on nothing but the element's tags (and type)
    order_free: bool = False       # an aggregate whose answer doesn't depend on the set's order


_FUNCTIONS = {
    "id": _Fn("eval-id", args=0), "type": _Fn("eval-type", args=0, tag_only=True),
    "lat": _Fn("eval-lat", args=0), "lon": _Fn("eval-lon", args=0),
    "length": _Fn("eval-length", args=0), "is_closed": _Fn("eval-is-closed", args=0),
    "is_tag": _Fn("eval-is-tag", at_least="one_or_more", tag_only=True),
    "number": _Fn("eval-number", args=1, at_least="one_or_more", pure=True, tag_only=True),
    "is_number": _Fn("eval-is-number", args=1, at_least="one_or_more", pure=True, tag_only=True),
    "count_tags": _Fn("eval-prop-count", tag_only=True), "count_members": _Fn("eval-prop-count"),
    "count_distinct_members": _Fn("eval-prop-count"),
    "lrs_in": _Fn("eval-lrs-in", args=2, at_least="one_or_more", pure=True, tag_only=True),
    "lrs_isect": _Fn("eval-lrs-isect", args=2, at_least="one_or_more", pure=True, tag_only=True),
    "lrs_union": _Fn("eval-lrs-union", args=2, at_least="one_or_more", pure=True, tag_only=True),
    "lrs_min": _Fn("eval-lrs-min", args=1, at_least="one_or_more", pure=True, tag_only=True),
    "lrs_max": _Fn("eval-lrs-max", args=1, at_least="one_or_more", pure=True, tag_only=True),
    "keys": _Fn("eval-all-keys", args=0, tag_only=True),
    "per_member": _Fn("eval-per-member", at_least="one_or_more"),
    "pos": _Fn(None, args=0, member=True), "mtype": _Fn(None, args=0, member=True),
    "ref": _Fn(None, args=0, member=True), "role": _Fn(None, args=0, member=True),
    "abs": _Fn("eval-abs", args=1, at_least="one_or_more", pure=True, tag_only=True),
    "suffix": _Fn("eval-suffix", args=1, at_least="one_or_more", pure=True, tag_only=True),
    "date": _Fn("eval-date", args=1, at_least="one_or_more", pure=True, tag_only=True),
    "is_date": _Fn("eval-is-date", args=1, at_least="one_or_more", pure=True, tag_only=True),
    "count_by_role": _Fn("eval-prop-count"), "count_distinct_by_role": _Fn("eval-prop-count"),
    "geom": _Fn("eval-geometry", args=0, geometry=True),
    "center": _Fn("eval-center", args=1, at_least="one_or_more", pure=True, geometry=True, geometry_args=True),
    "trace": _Fn("eval-trace", args=1, at_least="one_or_more", pure=True, geometry=True, geometry_args=True),
    "hull": _Fn("eval-hull", args=1, at_least="one_or_more", pure=True, geometry=True, geometry_args=True),
    "pt": _Fn("eval-point", args=2, at_least="one_or_more", pure=True, geometry=True),
    "lstr": _Fn("eval-linestring", at_least="one_or_more", pure=True, geometry=True, geometry_args=True),
    "poly": _Fn("eval-polygon", at_least="one_or_more", pure=True, geometry=True, geometry_args=True),
    "per_vertex": _Fn("eval-per-vertex", at_least="one_or_more"),
    "angle": _Fn(None, args=0, member=True),
    "min": _Fn("eval-min", aggregate=True, args=1, at_least="need", order_free=True),
    "max": _Fn("eval-umax", aggregate=True, args=1, at_least="need", order_free=True),
    "sum": _Fn("eval-sum", aggregate=True, args=1, at_least="need"),
    "set": _Fn("eval-set", aggregate=True, args=1, at_least="need", order_free=True),
    "count": _Fn("eval-set-count", aggregate=True, order_free=True),
    "u": _Fn("eval-union", aggregate=True, args=1, at_least="need", order_free=True),
    "gcat": _Fn("eval-geom-concat", aggregate=True, args=1, at_least="need", geometry=True, geometry_args=True),
}

# Overpass's argument rules and static errors, checked against 0.7.62: a call without arguments to an aggregate
# "needs an argument", to the at_least="one_or_more" ones "must have one or more arguments"; the others are
# checked while parsing, and after the context (an element, a member). The sets below are views of the table.
_SCALARS = {n for n, f in _FUNCTIONS.items() if not f.aggregate}
_AGGREGATES = {n for n, f in _FUNCTIONS.items() if f.aggregate}
_ORDER_FREE = {n for n, f in _FUNCTIONS.items() if f.order_free}     # sum adds floats, gcat concatenates
_PURE = {n for n, f in _FUNCTIONS.items() if f.pure}
_NEED_ARGUMENT = {n for n, f in _FUNCTIONS.items() if f.at_least == "need"}
_ONE_OR_MORE = {n for n, f in _FUNCTIONS.items() if f.at_least == "one_or_more"}
_NO_ARGUMENTS = {n for n, f in _FUNCTIONS.items() if f.args == 0}
_ONE_ARGUMENT = {n for n, f in _FUNCTIONS.items() if f.args == 1}
_TWO_ARGUMENTS = {n for n, f in _FUNCTIONS.items() if f.args == 2}
_MEMBER_FUNCS = {n for n, f in _FUNCTIONS.items() if f.member}
_GEOM_ARGS = {n for n, f in _FUNCTIONS.items() if f.geometry_args}
_TAG_ONLY_FUNCS = {n for n, f in _FUNCTIONS.items() if f.tag_only}
_GEOM_FUNCS = {n: f.eval for n, f in _FUNCTIONS.items() if f.geometry}    # with their names for error messages
_EVAL_NAMES = {n: f.eval for n, f in _FUNCTIONS.items() if f.eval}         # the evaluators' names in type errors
_OP_NAMES = {"+": "eval-plus", "-": "eval-minus", "*": "eval-times", "/": "eval-divided-by", "==": "eval-equal",
             "!=": "eval-not-equal", "<": "eval-less", "<=": "eval-less-equal", ">": "eval-greater",
             ">=": "eval-greater-equal", "&&": "eval-and", "||": "eval-or"}
_MULTIPLE = "< multiple values found >"
_MISSING = ("missing",)        # an operand Overpass makes no evaluator for (`.5`); never left in an AST


def _is_c_number(token: str) -> bool:
    """try_int64 or try_double (data/utils.h): strtoll or strtod reads the whole token. Number tokens have
    only digits, one dot, `e` and minus signs, where Python's float agrees with strtod."""
    try:
        float(token)
        return True
    except ValueError:
        return False


def _contains(ast, node) -> bool:
    if ast == node:
        return True
    if isinstance(ast, (tuple, list)):
        return any(_contains(x, node) for x in ast if isinstance(x, (tuple, list)))
    return False

_BLANKS = re.compile(r"\s+")


def _skip(text: str, i: int) -> int:
    """Past blanks and `//` and `/* */` comments from i. A `/*` with no `*/` after it isn't a comment (its
    characters are tokens); whether one is still to come is known from the last `*/`, so a run of open `/*`s
    costs one look each, not a scan to the end each."""
    n, last_close = len(text), _last_close(text)
    while i < n:
        m = _BLANKS.match(text, i)
        if m:
            i = m.end()
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i) and last_close >= i + 2:
            i = text.find("*/", i + 2) + 2
        else:
            break
    return i


@functools.lru_cache(maxsize=8)
def _last_close(text: str) -> int:
    """Where the last `*/` starts, or -1 (kept per text: the tokenizer asks once per token)."""
    return text.rfind("*/")
_TOK = re.compile(rf"""(?:
    (?P<num>{NUMBER})
  | (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
  | (?P<op>\|\||&&|==|!=|<=|>=|::|[<>+\-*/%!?:(),\[\].])
  | (?P<id>[A-Za-z_][A-Za-z_0-9:]*)
)""", re.X | re.S)

# check_operands: Overpass's tokens (Tokenizer::get), and the ones its token tree treats as operators
# (tokenizer_utils.cc operator_priority); any other token, a stray `~` or `<<` too, is an operand there.
_TREE_TOKEN = re.compile(rf"""[A-Za-z_][A-Za-z0-9_]*|{NUMBER}|"(?:[^"\\]|\\.)*"?|'(?:[^'\\]|\\.)*'?
    |->|::|==|!=|\|\||&&|<<|<=|>>|>=|.""", re.X | re.S)
_TREE_OPERATORS = {",", "=", "?", ":", "||", "&&", "==", "!=", "<", "<=", ">", ">=", "+", "-", "*", "/", "%",
                   ".", "!", "::"}


def check_operands(text: str, pos: int, parenthesized: bool):
    """Overpass builds one token tree (tokenizer_utils.cc Token_Tree) for a filter in parentheses, the
    properties of make and convert, and the condition of if and for, before it reads any of it. An operand
    right after an operand is then 'Operator expected, but "X"found.', so that error comes before any other in
    the tree (`1E2` is 1 and E2). The tree ends at `;` or `->`, or, when `parenthesized`, at the `)` that
    closes the parenthesis it's in. A minus glued to a number after an operand is a binary minus."""
    have = [False]                 # per open parenthesis: whether its last node has its right-hand side
    i = pos
    while True:
        i = _skip(text, i)
        m = _TREE_TOKEN.match(text, i)
        if not m or m.group() in (";", "->"):
            return
        tok = m.group()
        if tok in ("(", "[", "{"):
            have.append(False)
        elif tok in (")", "]", "}"):
            if len(have) == 1:
                if parenthesized:
                    return
            else:
                have.pop()
            have[-1] = True
        elif tok in _TREE_OPERATORS:
            have[-1] = False
        elif not (tok[0] == "-" and len(tok) > 1 and have[-1]):
            if have[-1]:
                raise ParseError(f'parse error: Operator expected, but "{tok}"found.', text, i)
            have[-1] = True
        i = m.end()


def _binary_minus(toks: list) -> list:
    """Overpass's token tree: a number token with a leading minus (`-2.50`) is a binary minus when an
    operand stands before it (`5-2.50` is 5 - 2.50) and a constant that keeps its text otherwise."""
    out, have = [], [False]
    for kind, val, at in toks:
        if kind == "num" and val.startswith("-") and have[-1]:
            out += [("op", "-", at), ("num", val[1:], at + 1)]
            continue
        out.append((kind, val, at))
        if kind == "op" and val in ("(", "["):
            have.append(False)
        elif kind == "op" and val in (")", "]"):
            if len(have) > 1:
                have.pop()
            have[-1] = True
        else:
            have[-1] = kind != "op"
    return out


def _has_container(ast) -> bool:
    if not isinstance(ast, tuple):
        return False
    if ast[:2] == ("call", "keys"):
        return True
    return any(_has_container(x) for x in ast[1:] if isinstance(x, tuple)) or \
        any(_has_container(a) for x in ast[1:] if isinstance(x, list) for a in x)


def parse_expr(text: str, pos: int = 0, src: str | None = None, container_ok: bool = False,
               want: str = "string", element: bool = True):
    """Parse an expression from `text[pos:]`; returns (ast, end_position).
    keys() is a container in Overpass: only `for (keys())` accepts it. `want` is the type the
    context needs ("string", or "geometry" for `::geom=`); `element` whether it's evaluated per element
    (convert, if:, for) or once (make, the if statement). Overpass checks all three statically, after the
    argument counts and in this order: context, argument words, types."""
    src = text if src is None else src
    toks: list[tuple[str, str, int]] = []
    i, depth = pos, 0
    while True:
        j = _skip(text, i)                      # whitespace and comments are never tokens
        if text.startswith("->", j):            # `make ... ->.set` ends the expression
            break
        m = _TOK.match(text, j)
        if not m:
            break
        kind = m.lastgroup
        val = m.group(kind)
        if kind == "op":
            if val in "([":
                depth += 1
            elif val in ")]":
                if depth == 0:
                    break            # closing paren of the enclosing filter
                depth -= 1
            elif val == ",":
                if depth == 0:
                    break
        toks.append((kind, val, m.start(kind)))
        i = m.end()
    p = _P(_binary_minus(toks), src, i)
    ast = p.ternary()
    if p.k != len(p.toks):
        p.fail("unexpected token")
    if _contains(ast, _MISSING):
        p.fail("parse error: Property assignment needs a right-hand-side value")
    _check_context(ast, element, False, src, pos)
    if _has_container(ast) and not (container_ok and ast[:2] == ("call", "keys")):
        raise ParseError(f'static error: Evaluator for {want} expected, but function "eval-all-keys" is an '
                         "evaluator for container.", src, pos)
    _typecheck(ast, want, src, pos)
    return ast, i


def _check_context(ast, element: bool, member: bool, src, pos):
    """Overpass's static checks after the argument counts: functions that need an element (or a member)
    where there's none, then the word and role arguments; top-down."""
    if not isinstance(ast, tuple) or not ast:
        return
    k = ast[0]
    fail = lambda msg: (_ for _ in ()).throw(ParseError(f"parse error: {msg}", src, pos))
    if k == "tag" and not element:
        fail("t[...] must be called in a context where it can evaluate an element")
    if k in ("call", "setcall"):
        name, args = (ast[1], ast[2]) if k == "call" else (ast[2], ast[3])
        if k == "call" and name in _MEMBER_FUNCS and not member:
            fail(f"{name}(...) must be called in a context where it can evaluate an element's member")
        if k == "call" and name in _SCALARS and name not in _PURE and not element:
            fail(f"{name}(...) must be called in a context where it can evaluate an element")
        words = [a[1] if a[0] == "lit" else None for a in args]
        if name in ("count_members", "count_distinct_members") and any(w not in _TYPE_WORDS for w in words):
            fail(f"{name}(...) can only have one of the words nodes, ways, or relations as an argument")
        if name in ("count_by_role", "count_distinct_by_role"):
            if not args:
                fail(f"{name}() must have the name of the wanted role as argument")
            if len(args) > 2 or args[0][0] != "lit":
                fail(f"{name}() needs a single literal expression as argument for the wanted role")
            if len(args) == 2 and (words[1] not in _TYPE_WORDS or args[1][2:] == ("quoted",)):
                fail(f"{name}(...) can only have one of the words nodes, ways, or relations as second argument")
        if name == "is_tag" and len(args) > 1:
            fail("is_tag(key) needs a simple string as argument")
        if name == "count_tags" and args:
            fail("count_tags(...) does not accept any arguments")
        if name in ("per_member", "per_vertex") and len(args) > 1:
            fail('"," cannot be used as binary operator')
        inner = element or k == "setcall" or name in _AGGREGATES
        for a in args:
            _check_context(a, inner, member or name in ("per_member", "per_vertex"), src, pos)
        return
    for a in ast[1:]:
        _check_context(a, element, member, src, pos)


def eval_name(ast) -> str:
    """The Overpass evaluator an expression is, as its type errors name it."""
    k = ast[0]
    if k == "call":
        return _EVAL_NAMES.get(ast[1], f"eval-{ast[1].replace('_', '-')}")
    if k == "setcall":
        return _EVAL_NAMES.get(ast[2], f"eval-{ast[2].replace('_', '-')}")
    if k == "lit":
        return "eval-fixed"
    if k == "un":
        return "eval-not" if ast[1] == "!" else "eval-fixed" if ast[2][0] == "lit" else "eval-negate"
    if k == "bin":
        return _OP_NAMES.get(ast[1], "eval-fixed")
    if k == "cond":
        return "eval-ternary"
    if k == "tag":
        return "eval-value"
    if k == "generic":
        return "eval-generic"
    return "eval-set-key"                       # _.val, x.key


def _typecheck(ast, want, src, pos):
    """Overpass's static type check: the arguments first, then the expression against what its place
    wants."""
    k = ast[0]
    if k in ("call", "setcall"):
        name, args = (ast[1], ast[2]) if k == "call" else (ast[2], ast[3])
        sub = "geometry" if name in _GEOM_ARGS else "string"
        for x in args:
            if x[0] == "lit" and x[1] in ("nodes", "ways", "relations", "rels", "deriveds", "areas",
                                          "nwr", "nw", "wr", "nr"):
                continue
            _typecheck(x, sub, src, pos)
        got = "geometry" if name in _GEOM_FUNCS else "string"
        if got != want:
            raise ParseError(f'static error: Evaluator for {want} expected, but function "{eval_name(ast)}" '
                             f"is an evaluator for {got}.", src, pos)
        return
    if k == "tag":
        _typecheck(ast[1], "string", src, pos)
    elif k == "un":
        _typecheck(ast[2], "string", src, pos)
    elif k == "bin":
        _typecheck(ast[2], "string", src, pos)
        _typecheck(ast[3], "string", src, pos)
    elif k == "cond":
        for x in ast[1:]:
            _typecheck(x, "string", src, pos)
    if want == "geometry":
        raise ParseError(f'static error: Evaluator for geometry expected, but function "{eval_name(ast)}" is an '
                         "evaluator for string.", src, pos)


class _P:
    def __init__(self, toks, src, end):
        self.toks, self.src, self.k, self.end = toks, src, 0, end

    def fail(self, msg):
        pos = self.toks[self.k][2] if self.k < len(self.toks) else self.end
        raise ParseError(msg, self.src, pos)

    def peek(self):
        return self.toks[self.k] if self.k < len(self.toks) else (None, None, None)

    def take(self, val=None):
        kind, v, _ = self.peek()
        if kind is None or (val is not None and v != val):
            return None
        self.k += 1
        return (kind, v)

    def expect(self, val):
        if not self.take(val):
            self.fail(f"expected {val!r}")

    def ternary(self):
        """Overpass's token tree (tokenizer_utils.cc) gives `?` priority 3 and `:` 4, left-associative:
        `a ? b : c ? d : e` is `(a ? b : c) ? d : e`, and a `?` can't stand between `?` and `:`."""
        c = self.binop(0)
        while self.take("?"):
            a = self.binop(0)
            if not self.take(":"):
                self.fail('parse error: Operator "?" must have a ":" operator as right-hand-side argument')
            c = ("cond", c, a, self.binop(0))
        if self.peek()[1] == ":":
            self.fail('parse error: ":" cannot be used as binary operator')
        return c

    _LEVELS = [("||",), ("&&",), ("==", "!="), ("<", "<=", ">", ">="), ("+", "-"), ("*", "/")]

    def binop(self, lvl):
        if lvl == len(self._LEVELS):
            return self.unary()
        a = self.binop(lvl + 1)
        while True:
            kind, v, _ = self.peek()
            if kind == "op" and v == "%":             # in Overpass's priority table, but no evaluator has it
                self.fail('parse error: "%" cannot be used as binary operator')
            if kind == "op" and v in self._LEVELS[lvl]:
                self.k += 1
                if self.peek()[0] is None:
                    self.fail(f'parse error: "{v}" needs a right hand side argument')
                b = self.binop(lvl + 1)
                for side, operand in (("left", a), ("right", b)):     # binary_operators.cc, lhs first
                    if operand == _MISSING:
                        self.fail(f'parse error: Operator "{v}" needs a {side}-hand-side argument')
                a = ("bin", v, a, b)
            else:
                return a

    def unary(self):
        kind, v, _ = self.peek()
        if kind == "op" and v in ("!", "-"):
            self.k += 1
            self._no_operator_after(v)
            e = self.unary()
            if e == _MISSING:
                self.fail(f'parse error: Operator "{v}" needs a right-hand-side argument')
            return ("un", v, e)
        return self.primary()

    def _no_operator_after(self, op):
        """Overpass's token tree reads `!` or a lone `-` right after a unary operator as a binary operator
        with an empty left side (`!!1`, `! -1`, `- -1`); `-!1` nests, and a minus glued to a number is
        part of the number (`!-1`, `--1`), a "num" token here."""
        kind, v, pos = self.peek()
        if kind != "op":
            return
        if v == "!" and op == "!":
            self.fail('parse error: "!" cannot be used as binary operator')
        if v == "-":
            self.fail(f'parse error: Put quotation marks around "{op}" if it should be a constant and not a tag '
                      "evaluation.")

    def _unquoted(self, v):
        self.fail(f'parse error: Put quotation marks around "{v}" if it should be a constant and not a tag '
                  "evaluation.")

    def primary(self):
        t = self.take()
        if t is None:
            self.fail("parse error: Evaluator expected, but empty token found.")
        kind, v = t
        if kind == "num":
            if not _is_c_number(v):            # tag_value.cc: try_int64 or try_double on the whole token
                self.k -= 1
                self._unquoted(v)
            return ("lit", v)
        if kind == "str":
            text = decode_escapes(v[1:-1])        # decode_json: \n \t \uXXXX, \x is x
            if text is None:
                self.fail(BELOW_32)
            return ("lit", text)
        if kind == "op" and v == "(":
            e = self.ternary()
            self.expect(")")
            return e
        if kind == "op" and v == "::":
            return ("generic",)                  # the current key's value in make/convert (bind_key)
        if kind == "op" and v == "." and self.peek()[0] == "id":
            # Overpass parses `.b.count(ways)` but evaluates it over an empty set (0, "", ...)
            e = self.primary()
            if e[0] != "setcall":
                self.fail("Property assignment needs a right-hand-side value")
            return ("setcall", None, e[2], e[3])
        if kind == "op" and v == ".":
            # `.5`: a `.` with no left side makes no evaluator, and the operator, function or assignment
            # around it reports a missing argument (binary_operators.cc, set_prop.cc)
            if self.peek()[0] in ("num", "str"):
                self.k += 1
            return _MISSING
        if kind == "id":
            return self._name(v)
        self.fail(f"unexpected token {v!r}")

    def _name(self, v):
        """`t[…]`, `set.val`, `[set.]func(…)`, or a type word such as `nodes`."""
        if v == "t" and self.peek()[1] == "[":
            return self._tag_value()
        set_name = None
        if self.peek()[1] == "." and self.k + 1 < len(self.toks) and self.toks[self.k + 1][0] == "id":
            self.k += 1                                       # name.val / name.func(...)
            set_name, v = v, self.take()[1]
            if v == "val":
                return ("val", set_name)
        if self.take("("):
            return self._function_call(v, set_name)
        if set_name is not None:
            return ("prop", set_name, v)          # eval-set-key: only `for` sets a key (val), others are ""
        if v in ("nodes", "ways", "relations", "rels", "deriveds", "areas", "nwr", "nw", "wr", "nr"):
            return ("lit", v)
        self.k -= 1
        self._unquoted(v)

    def _tag_value(self):
        self.expect("[")
        nxt = self.toks[self.k + 1][1] if self.k + 1 < len(self.toks) else None
        if self.peek()[0] == "id" and nxt not in (".", "("):
            # Overpass: "Put quotation marks around ... if it should be a constant"
            self.fail(f'parse error: Put quotation marks around "{self.peek()[1]}" if it should be a constant and '
                      "not a tag evaluation.")
        k = self.ternary()
        self.expect("]")
        return ("tag", k)

    def _function_call(self, v, set_name):
        args = self._arguments(v)
        if v in _UNSUPPORTED_FUNCS:
            raise Unsupported(f"{v}()", "Metadata functions (version, timestamp, changeset, uid, user) aren't "
                                        "available: a library holds no metadata.")
        if v not in _SCALARS and v not in _AGGREGATES:
            self.fail(f'parse error: Function "{v}" not known')
        if set_name is not None and v not in _AGGREGATES:
            self.fail(f"parse error: {v}(...) cannot have an input set")
        if args and v in _NO_ARGUMENTS:
            self.fail(f"parse error: {v}(...) does not accept any arguments")
        if len(args) > 1 and v in _ONE_ARGUMENT or len(args) > 2 and v in _TWO_ARGUMENTS:
            self.fail('parse error: "," cannot be used as binary operator')
        if len(args) == 1 and v in _TWO_ARGUMENTS:
            self.fail(f"parse error: {v}(...) needs two arguments")
        if not args and v in _NEED_ARGUMENT:
            self.fail(f"parse error: {v}(...) needs an argument")
        if not args and v in _ONE_OR_MORE:
            self.fail(f"parse error: {v}(...) must have one or more arguments")
        if _MISSING in args:
            self._missing_argument(v, args.index(_MISSING))
        if v == "count":
            self._check_count_argument(args)
        if set_name is None:
            return ("call", v, args)
        if v not in _AGGREGATES:
            self.fail(f"{v}() cannot be applied to a set")
        return ("setcall", set_name, v, args)

    def _arguments(self, v) -> list:
        """The arguments up to `)`. Some functions read their first argument as a raw token
        (decode_json), so quotes are optional there: is_tag(name), count_by_role(outer, ways)."""
        args = []
        if self.take(")"):
            return args
        while True:
            if (v in _RAW_TOKEN_ARG and not args and self.peek()[0] in ("id", "num")
                    and self.k + 1 < len(self.toks) and self.toks[self.k + 1][1] in (")", ",")):
                args.append(("lit", self.take()[1]))
            elif v in _RAW_TOKEN_ARG and len(args) == 1 and self.peek()[0] == "str":
                # the type is a word: count_by_role("outer", "ways") is refused (_check_context)
                args.append(self.primary() + ("quoted",))
            else:
                args.append(self.ternary())
            if self.take(")"):
                return args
            self.expect(",")

    def _missing_argument(self, v, n):
        """An argument Overpass makes no evaluator for (`abs(.5)`), as each function's maker words it."""
        if v == "pt":
            self.fail(f"parse error: {('First', 'Second')[n]} argument of pt(...) must be an evaluator")
        if v in _TWO_ARGUMENTS:                                      # set_list_operators.h, sic
            self.fail(f"parse error: {('First', 'Second')[n]} argument of {v}(...) must be an evualator")
        if v in ("lstr", "poly"):
            self.fail(f"parse error: Every argument of {v}(...) must be an evaluator")
        if v == "is_tag":
            self.fail("parse error: is_tag(key) needs a simple string as argument")
        if v in ("count_by_role", "count_distinct_by_role"):
            self.fail(f"parse error: {v}() needs a single literal expression as argument for the wanted role")
        self.fail(f"parse error: {v}(...) needs an argument")

    def _check_count_argument(self, args):
        if not args:
            self.fail("parse error: count(...) must have one or more arguments")
        if len(args) != 1 or args[0][0] != "lit" or args[0][1] not in _COUNT_TYPES:
            self.fail('parse error: "count" accepts only one of "nodes", "ways", "relations", "deriveds", '
                      '"nwr", "nw", "wr", or "nr" as type argument.')


# ---------------------------------------------------------------- evaluation

# ---- C number parsing, as Overpass's data/utils.h uses it (strtoll base 0, strtod)

_STRTOLL = re.compile(r"[+-]?(?:0[xX][0-9a-fA-F]+|0[0-7]*|[1-9]\d*)", re.ASCII)
# a plain decimal: optional sign, digits and a point, no exponent, short. C's strtod and strtoll read it as
# Python's float() and int() do (both round correctly), so the emulation below is skipped for it: number()
# and numeric comparisons on tag values and length() results spent 760 s profiled in it on the planet
_PLAIN_DECIMAL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)", re.ASCII)
_PLAIN_MAX = 30


def _try_int64(s: str):
    """strtoll(s, &end, 0) consuming the whole string (leading blanks allowed); saturates."""
    if len(s) < _PLAIN_MAX and _PLAIN_DECIMAL.fullmatch(s):
        if "." in s:
            return None                     # strtoll stops at the point
        b = s.lstrip("+-")
        if len(b) < 19 and (b[0] != "0" or len(b) == 1):
            return int(s)                   # the common case: decimal digits, not octal 0...
    if s == "":
        return None
    i = 0
    while i < len(s) and s[i] in CSPACE:
        i += 1
    m = _STRTOLL.match(s, i)
    if not m or m.end() != len(s):
        return None
    t = m.group(0)
    neg = t.startswith("-")
    b = t.lstrip("+-")
    v = int(b, 16) if b[:2].lower() == "0x" else int(b, 8) if len(b) > 1 and b[0] == "0" else int(b)
    v = -v if neg else v
    return max(I64[0], min(I64[1], v))


def _try_double(s: str):
    """strtod consuming the whole string; errno ignored (as Overpass's try_double)."""
    if len(s) < _PLAIN_MAX and _PLAIN_DECIMAL.fullmatch(s):
        return float(s)                     # a plain decimal: strtod reads it the same
    if s == "":
        return None
    v, end, _ = strtod(s)
    return v if end and end == len(s) else None


def _try_starts_with_double(s: str):
    """strtod of a prefix, rejecting ERANGE (Overpass's try_starts_with_double)."""
    if len(s) < _PLAIN_MAX and _PLAIN_DECIMAL.fullmatch(s):
        return float(s)                     # a short plain decimal is never out of range
    if s == "":
        return None
    v, end, erange = strtod(s)
    return v if end and not erange else None


# The same strings come up again and again (heights, lanes, length() results), and one numeric `(if:)` parses
# each value up to 8 times (is_number, number, the comparison's int64 and double tries): the Burj Khalifa query
# spent a quarter of its 424 s profiled there. The results are immutable, so a bounded memo each.
_MEMO_LIMIT, _MEMO_MAX_LEN, _MISS = 200_000, 64, object()


def _memoised(fn):
    memo: dict = {}

    def parse(s: str):
        v = memo.get(s, _MISS)
        if v is _MISS:
            v = fn(s)
            if len(s) <= _MEMO_MAX_LEN:
                if len(memo) >= _MEMO_LIMIT:
                    memo.clear()
                memo[s] = v
        return v
    parse.__doc__, parse.__wrapped__ = fn.__doc__, fn
    return parse


try_int64 = _memoised(_try_int64)
try_double = _memoised(_try_double)
try_starts_with_double = _memoised(_try_starts_with_double)


def double_suffix(s: str) -> str:
    if s == "":
        return ""
    v, end, erange = strtod(s)
    if end and not erange:
        return s[end:].lstrip(CSPACE)
    return ""


def num(s) -> float | None:
    """Value of a string Overpass's operators treat as numeric (int64, else whole-string double)."""
    if isinstance(s, (int, float)):
        return float(s)
    i = try_int64(s)
    return float(i) if i is not None else try_double(s)


def fmt(x: float) -> str:
    """Overpass's to_string(double): ostream << setprecision(14)."""
    if x != x:
        return "nan"
    if math.isinf(x):
        return "inf" if x > 0 else "-inf"
    return format(x, ".14g")


def truthy(s: str) -> bool:
    """string_represents_boolean_true()."""
    d = try_double(s)
    if d is not None:
        return d != 0
    return s != ""


def _arith(op: str, a: str, b: str) -> str:
    """binary_operators.cc: int64 if both are, else double if both are, else text/NaN."""
    if op != "/":
        ia, ib = try_int64(a), try_int64(b)
        if ia is not None and ib is not None:
            r = ia + ib if op == "+" else ia - ib if op == "-" else ia * ib
            r = (r + 2 ** 63) % 2 ** 64 - 2 ** 63          # int64 wrap-around
            return str(r)
    da, db = try_double(a), try_double(b)
    if da is not None and db is not None:
        if op == "+":
            return fmt(da + db)
        if op == "-":
            return fmt(da - db)
        if op == "*":
            return fmt(da * db)
        if db == 0:
            return fmt(math.copysign(math.inf, da) * math.copysign(1, db) if da != 0 and da == da else math.nan)
        return fmt(da / db)
    return a + b if op == "+" else "NaN"


def _compare(op: str, a: str, b: str) -> bool:
    ia, ib = try_int64(a), try_int64(b)
    if ia is not None and ib is not None:
        x, y = ia, ib
    else:
        da, db = try_double(a), try_double(b)
        if da is not None and db is not None:
            x, y = da, db
        else:
            x, y = a.encode(), b.encode()                  # std::string comparison: bytes
    return {"==": x == y, "!=": x != y, "<": x < y, "<=": x <= y, ">": x > y, ">=": x >= y}[op]


def _b(x: bool) -> str:
    return "1" if x else "0"


class Elem:
    """What the evaluator needs to know about the current element."""

    def tag(self, k: str) -> str | None: ...
    def meta(self, name: str) -> str: ...
    def tags(self) -> dict: ...

    def members(self) -> list:
        """[(type, ref, role)] for way nodes or relation members."""
        return []

    def etype(self) -> str:
        """The element type (what type() returns); subclasses answer it cheaply for count()."""
        return self.meta("type")

    def count_tags(self) -> int:
        return len(self.tags())

    def geometry(self):
        return G.Null()

    def angle(self, i: int) -> str:
        return ""


class UntaggedNode(Elem):
    """Any node without tags, for conditions that read only tags (reads_only_tags)."""

    def tag(self, k: str) -> str | None:
        return None

    def meta(self, name: str) -> str:
        return "node" if name == "type" else ""

    def tags(self) -> dict:
        return {}



def reads_only_tags(ast) -> bool:
    """Does this expression read nothing of the current element but its tags and type? Then every untagged
    node gives it the same value. Other sets' values (`x.u(…)`, `_.val`) are the same for every element."""
    k = ast[0]
    if k in ("lit", "prop", "generic", "val", "setcall"):
        return True
    if k == "tag":
        return reads_only_tags(ast[1])
    if k == "un":
        return reads_only_tags(ast[2])
    if k == "cond":
        return all(reads_only_tags(x) for x in ast[1:4])
    if k == "bin":
        return reads_only_tags(ast[2]) and reads_only_tags(ast[3])
    if k == "call":
        return ast[1] in _TAG_ONLY_FUNCS and all(reads_only_tags(x) for x in ast[2])
    return False


class _MemberCtx(Elem):
    """The element, seen from one member position inside per_member()."""

    def __init__(self, el, i, m):
        self.el, self.i, self.m = el, i, m

    def tag(self, k):
        return self.el.tag(k)

    def tags(self):
        return self.el.tags()

    def members(self):
        return self.el.members()

    def geometry(self):
        return self.el.geometry()

    def meta(self, name):
        if name == "pos":
            return str(self.i + 1)
        if name == "mtype":
            return self.m[0]
        if name == "ref":
            return str(self.m[1])
        if name == "role":
            return self.m[2]
        if name == "angle":
            return self.el.angle(self.i)
        return self.el.meta(name)


def bind_key(ast, key: str):
    """The expression for one key of a make/convert assignment: Overpass passes the key down the evaluator
    tree (set_prop.cc), and `::` (Evaluator_Generic) is that key's value in the element evaluated, so
    `::` becomes t["key"]."""
    if ast == ("generic",):
        return ("tag", ("lit", key))
    if not isinstance(ast, tuple) or not _has_generic(ast):
        return ast
    return tuple([bind_key(x, key) for x in a] if isinstance(a, list) else bind_key(a, key) for a in ast)


def _has_generic(ast) -> bool:
    return ast == ("generic",) or any(_has_generic(x) for x in ast[1:] if isinstance(x, tuple)) or \
        any(_has_generic(a) for x in ast[1:] if isinstance(x, list) for a in x)


def over_missing_set(ast, sets) -> bool:
    """aggregators.cc get_string_task: sum, min, max, set and u over a set that was never assigned (`nosuch.sum(1)`,
    or `.b.sum(1)`, which names a set `.`) make no task: make and convert leave that tag out. count gives 0."""
    return (ast[0] == "setcall" and ast[2] not in ("count", "gcat") and sets is not None
            and (ast[1] is None or not getattr(sets, "exists", lambda name: True)(ast[1])))


def evaluate(ast, el, group=None, val: str = "", sets=None):
    """el: Elem|None, group: list[Elem] for aggregates, sets: name -> (list[Elem], val) for `x.set()`/`x.val`."""
    k = ast[0]
    if k == "lit":
        return ast[1]
    if k in ("prop", "generic"):              # bind_key replaces `::` where a key is set
        return ""
    if k == "val":
        name = ast[1] if len(ast) > 1 else "_"
        if name == "_" or sets is None:
            return val
        return sets(name)[1]
    if k == "setcall":
        if sets is None:
            raise Unsupported(f"{ast[1]}.{ast[2]}()", "Set-qualified aggregates need a query context.")
        if over_missing_set(ast, sets):
            return ""                          # no evaluation task in Overpass: an empty value inside an expression
        members, v = sets(ast[1], ast[2] not in _ORDER_FREE) if ast[1] is not None else ([], "")
        memo = getattr(sets, "memo", None) if ast[1] is not None else None
        if memo is None or not _memoizable(ast, memo):
            return _call(ast[2], ast[3], None, members, v, sets)
        hit = memo.get(id(ast))
        if hit is not None and hit[0] is members and hit[1] == v:
            return hit[2]
        res = _call(ast[2], ast[3], None, members, v, sets)
        if isinstance(res, str):
            memo[id(ast)] = (members, v, res)
        return res
    if k == "tag":
        key = evaluate(ast[1], el, group, val, sets)
        v = el.tag(key) if el is not None else None
        return "" if v is None else v
    if k == "un":
        v = evaluate(ast[2], el, group, val, sets)
        if ast[1] == "!":
            return _b(not truthy(v))
        i = try_int64(v)
        if i is not None:
            return str(-i if i != I64[0] else i)
        d = try_double(v)
        return fmt(-d) if d is not None else "NaN"
    if k == "cond":
        return evaluate(ast[2] if truthy(evaluate(ast[1], el, group, val, sets)) else ast[3], el, group, val, sets)
    if k == "bin":
        op = ast[1]
        a = evaluate(ast[2], el, group, val, sets)
        if op == "&&":
            return _b(truthy(a) and truthy(evaluate(ast[3], el, group, val, sets)))
        if op == "||":
            return _b(truthy(a) or truthy(evaluate(ast[3], el, group, val, sets)))
        b = evaluate(ast[3], el, group, val, sets)
        if op in ("==", "!=", "<", "<=", ">", ">="):
            return _b(_compare(op, a, b))
        return _arith(op, a, b)
    if k == "call":
        return _call(ast[1], ast[2], el, group, val, sets)
    raise AssertionError(ast)




_DBL_MAX = 1.7976931348623157e308


def _numeric_aggregate(name: str, vals: list[str], start: str = "void") -> str:
    """aggregators.cc (min/max/sum) and set_list_operators.cc (lrs_min/lrs_max), line by line:
    the type goes int64 -> double -> string as values fail to parse; min/max start at the extreme
    values and use std::min/std::max, so NaN never replaces a value; sum turns NaN or text into "NaN"."""
    def wrap(x):
        return (x + 2 ** 63) % 2 ** 64 - 2 ** 63
    if name == "sum":
        typ, rl, rd = "int", 0, 0.0
        for v in vals:
            if typ == "int":
                i = try_int64(v)
                if i is not None:
                    rl = wrap(rl + i)
                else:
                    typ = "dbl"
            if typ in ("int", "dbl"):
                d = try_double(v)
                if d is not None:
                    rd += d
                else:
                    typ = "str"
        return str(rl) if typ == "int" else fmt(rd) if typ == "dbl" else "NaN"
    lo = name == "min"
    typ = start
    rl, rd, rs = ((2 ** 63 - 1, _DBL_MAX, "") if lo else (-2 ** 63, -_DBL_MAX, ""))
    pick = (lambda a, b: b if b < a else a) if lo else (lambda a, b: b if a < b else a)   # std::min / std::max
    for v in vals:
        if typ == "void":
            typ = "int"
        if typ == "int":
            i = try_int64(v)
            if i is not None:
                rl = pick(rl, i)
            else:
                typ = "dbl"
        if typ in ("int", "dbl"):
            d = try_double(v)
            if d is not None:
                rd = pick(rd, d)
            else:
                typ = "str"
        if v != "":
            rs = pick(rs.encode(), v.encode()).decode() if rs != "" else v
    return "" if typ == "void" else str(rl) if typ == "int" else fmt(rd) if typ == "dbl" else rs


def _trim(x: str) -> str:
    """Port of Overpass's trim() in set_list_operators.cc, quirks included: an all-blank
    item becomes " ", and substr(from, to+1) keeps trailing blanks after leading ones."""
    frm = 0
    while frm < len(x) and x[frm].isspace():
        frm += 1
    if frm == len(x):
        return " "
    to = len(x) - 1
    while x[to].isspace():
        to -= 1
    return x[frm:frm + to + 1]


def _lrs(s: str) -> list[str]:
    """Overpass's members(): split on ';', trim, sort, unique."""
    if s == "":
        return []
    return sorted(set(_trim(x) for x in s.split(";")))


def _date(s: str, is_date: bool) -> str:
    """Evaluator_Date / Evaluator_Is_Date: the first six digit runs are y, m, d, H, M, S."""
    parts, pos = [], 0
    for _ in range(6):
        while pos < len(s) and not "0" <= s[pos] <= "9":     # C's isdigit: 0-9 only
            pos += 1
        v = 0
        while pos < len(s) and "0" <= s[pos] <= "9":
            v = 10 * v + int(s[pos])
            pos += 1
        parts.append(v)
    y, mo, d, h, mi, se = parts
    bad = y < 1000 or mo > 12 or d > 31 or h > 23 or mi > 59 or se > 60
    if is_date:
        return "0" if bad else "1"
    if bad:
        return "NaD"
    return fmt(y + mo / 16. + d / (16. * 32) + h / (16. * 32 * 32) + mi / (16. * 32 * 32 * 64)
               + se / (16. * 32 * 32 * 64 * 64))


def _geom_call(name, a, el):
    if name == "geom":
        return el.geometry()
    if name == "angle":
        return el.meta("angle")
    if name == "pt":
        la, lo = try_double(a[0]), try_double(a[1])
        if la is not None and -90. <= la <= 90. and lo is not None and -180. <= lo <= 180.:
            return G.Point(la, lo)
        return G.Null()
    if name == "lstr":
        return G.Linestring([(g.center_lat(), g.center_lon()) for g in a if g is not None and g.has_center()])
    if name == "poly":
        fp = G.FreePolygon()
        for g in a:
            if g is not None and g.has_line_geometry():
                fp.add_linestring(g.line())
        return G.rhr_polygon(fp)
    g = a[0]
    if g is None:
        return None
    if name == "center":
        return G.Point(g.center_lat(), g.center_lon()) if g.has_center() else G.Null()
    if name == "trace":
        return G.make_trace(g)
    if name == "hull":
        return G.make_hull(g)
    raise AssertionError(name)


_MTYPES = {"nodes": "node", "ways": "way", "relations": "relation", "rels": "relation"}


def _prop_count(name, args, a, el) -> str:
    """Evaluator_Properties_Count (tag_value.cc)."""
    by_role = name.endswith("by_role")
    role = a[0] if by_role and a else None
    word = (args[1] if by_role and len(args) > 1 else args[0] if not by_role and args else None)
    mtype = _MTYPES.get(word[1]) if word is not None and word[0] == "lit" else None
    t = el.meta("type")
    if t == "way" and not by_role and mtype is None:
        return el.meta(name)
    if t != "relation":
        return "0"
    ms = [m for m in el.members() if (mtype is None or m[0] == mtype) and (role is None or m[2] == role)]
    if name in ("count_members", "count_by_role"):
        return str(len(ms))
    return str(len({(m[0], m[1]) for m in ms}))


_TALLY: list = [None, None]


class CountedGroup(list):
    """An empty group that knows its counts by type: a `make` that only counts a query's set gets GeoDesk's
    counts instead of the set (fastcount.py)."""
    def __init__(self, tally: dict):
        super().__init__()
        self.tally = tally


def counts_only(assigns, name: str) -> bool:
    """Do these `make` assignments read the group only through count(...)? No other aggregate, no generic
    keys, no set call on `name` (set calls on other sets are evaluated over those)."""
    def ok(x) -> bool:
        if isinstance(x, list):                    # arguments
            return all(ok(y) for y in x)
        if not isinstance(x, tuple) or not x:
            return True
        if x[0] == "setcall":
            return x[1] is not None and x[1] != name
        if x[0] == "call" and x[1] in _AGGREGATES and x[1] != "count":
            return False
        if x[0] == "val":
            return False
        return all(ok(y) for y in x[1:])
    return all(a.key != "::=" and ok(a.expr) for a in assigns)


def _type_tally(group) -> dict:
    """Element types counted once per group (a make often asks count(nodes), count(ways), ...)."""
    if isinstance(group, CountedGroup):
        return group.tally
    if _TALLY[0] is not group:
        t: dict = {}
        for e in group:
            k = e.etype()
            t[k] = t.get(k, 0) + 1
        _TALLY[0], _TALLY[1] = group, t
    return _TALLY[1]


def _memoizable(ast, memo) -> bool:
    """Whether a `set.f(…)` call's result depends only on the set's members and value: no other set call
    and no `.val` in its arguments. Its value never depends on the element being tested (it's evaluated
    without one), so (if: number(t["ele"]) == pk.max(number(t["ele"]))) reads the set once, not once per
    element: that was quadratic (a planet argmax ran past 900 s). The memo lives for one run (Ctx.setcalls);
    an entry is used only while the set's ordered member list, rebuilt when the set changes, is the same."""
    key = ("ok", id(ast))
    ok = memo.get(key)
    if ok is None:
        def walk(x):
            if isinstance(x, (list, tuple)):
                if x and x[0] in ("setcall", "val"):
                    return False
                return all(walk(y) for y in x)
            return True
        ok = memo[key] = all(walk(a) for a in ast[3])
    return ok


def _call(name, args, el, group, val, sets=None):
    if name in _AGGREGATES:
        return _aggregate(name, args, group, val, sets)
    if name in ("per_member", "per_vertex"):
        return _per_member_or_vertex(name, args, el, group, val, sets)
    if el is None and name not in _PURE:
        raise QLError(f"parse error: {name}(...) must be called in a context where it can evaluate an element")
    a = [evaluate(x, el, group, val, sets) for x in args]
    if name in _GEOM_FUNCS or name == "angle":
        return _geom_call(name, a, el)
    scalar = _SCALAR_FUNCS.get(name)
    return scalar(a, el, args) if scalar is not None else el.meta(name)


_COUNT_KINDS = {"nodes": {"node"}, "ways": {"way"}, "relations": {"relation"}, "nwr": {"node", "way", "relation"},
                "nw": {"node", "way"}, "wr": {"way", "relation"}, "nr": {"node", "relation"}}


def _aggregate(name, args, group, val, sets):
    """aggregators.cc: count, gcat, min/max/sum, set, u over the group's elements."""
    if group is None:
        raise Unsupported(f"{name}() outside make/for", "Aggregate functions work in `make` and `for` over a set.")
    if name == "count":
        kinds = _COUNT_KINDS.get(args[0][1] if args and args[0][0] == "lit" else "")
        tally = _type_tally(group)
        if kinds is None:                      # count(deriveds)
            return str(sum(n for t, n in tally.items() if t not in ("node", "way", "relation", "area")))
        return str(sum(tally.get(t, 0) for t in kinds))
    if name == "gcat":
        comp = None
        for e in group:
            g = evaluate(args[0], e, None, val, sets)
            if g is not None:
                comp = comp or G.Compound()
                comp.add_component(g)
        return comp
    vals = [evaluate(args[0], e, None, val, sets) for e in group]
    if name in ("min", "max", "sum"):
        return _numeric_aggregate(name, vals)
    distinct = {v for v in vals if v != ""}
    if name == "set":
        return ";".join(sorted(distinct))
    return "" if not distinct else distinct.pop() if len(distinct) == 1 else _MULTIPLE      # u()


def _per_member_or_vertex(name, args, el, group, val, sets):
    """per_member(): the expression for every member (way nodes or relation members), `;`-joined.
    per_vertex(): for the inner vertices of a way (and the first again if it is closed)."""
    if el is None:
        raise QLError(f"parse error: {name}(...) must be called in a context where it can evaluate an element")
    ms = el.members()
    if name == "per_member":
        idx = range(len(ms))
    else:
        if el.meta("type") != "way" or len(ms) <= 2:
            return ""
        idx = list(range(1, len(ms) - 1)) + ([len(ms) - 1] if el.meta("is_closed") == "1" else [])
    return ";".join(evaluate(args[0], _MemberCtx(el, i, ms[i]), group, val, sets) for i in idx)


def _number(a, el, args):
    """number() and abs(): int64 if the whole string is one, else the leading double, else NaN."""
    return _number_or_abs(a[0], False)


def _abs(a, el, args):
    return _number_or_abs(a[0], True)


def _number_or_abs(s: str, absolute: bool) -> str:
    i = try_int64(s)
    if i is not None:
        return str(abs(i) if absolute and i != I64[0] else i)
    d = try_starts_with_double(s)
    if d is None:
        return "NaN"
    return fmt(abs(d) if absolute else d)


def _lrs_min_max(name):
    def f(a, el, args):
        if a[0] == "":
            return ""
        return _numeric_aggregate("min" if name == "lrs_min" else "max", [_trim(x) for x in a[0].split(";")],
                                  start="int")
    return f


_SCALAR_FUNCS = {
    "lrs_in": lambda a, el, args: "0" if a[1] == "" else _b(_trim(a[0]) in {_trim(x) for x in a[1].split(";")}),
    "lrs_isect": lambda a, el, args: ";".join(sorted(set(_lrs(a[0])) & set(_lrs(a[1])))),
    "lrs_union": lambda a, el, args: ";".join(sorted(set(_lrs(a[0])) | set(_lrs(a[1])))),
    "lrs_min": _lrs_min_max("lrs_min"),
    "lrs_max": _lrs_min_max("lrs_max"),
    "is_tag": lambda a, el, args: _b(el.tag(a[0]) is not None),
    "number": _number,
    "abs": _abs,
    "is_number": lambda a, el, args: _b(try_int64(a[0]) is not None or try_starts_with_double(a[0]) is not None),
    "suffix": lambda a, el, args: double_suffix(a[0]),
    "date": lambda a, el, args: _date(a[0], False),
    "is_date": lambda a, el, args: _date(a[0], True),
    "count_tags": lambda a, el, args: str(el.count_tags()),
    "count_members": lambda a, el, args: _prop_count("count_members", args, a, el),
    "count_distinct_members": lambda a, el, args: _prop_count("count_distinct_members", args, a, el),
    "count_by_role": lambda a, el, args: _prop_count("count_by_role", args, a, el),
    "count_distinct_by_role": lambda a, el, args: _prop_count("count_distinct_by_role", args, a, el),
    "keys": lambda a, el, args: ";".join(sorted(set(el.tags()))),
}
