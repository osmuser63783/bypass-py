# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# Parts are ports of Overpass API frontend/user_interface.cc, dispatch/scripting_core.cc,
#   statements/statement.cc, statement_dump.cc and the XML constructors and dump_compact_ql of
#   statements/*.{cc,h} (Copyright (C) 2008-2018 Roland Olbricht et al., AGPL-3.0-or-later); see NOTICE.md.
"""Overpass XML queries (`<osm-script>…`), translated to Overpass QL, which Bypass then runs.

Overpass reads a request as XML when its first non-space character is `<`. Each element becomes the
statement Overpass would build from it, written out as Overpass itself writes it with
`osm3s_query --dump-compact-ql`. The attributes are checked as Overpass's constructors check them, with
the same messages ("line 3: static error: Unknown attribute …").

Ported: osm-script, union, difference, foreach, complete, item, recurse, print, query with has-kv,
bbox-query, area-query, around, polygon-query, id-query, pivot, map-to-area, coord-query, localize.
The other elements (make, convert, if, the eval-* evaluators, …) raise Unsupported: send those queries
as QL. Metadata and history (newer, user, changed, date/from on osm-script) are refused like their QL.

Two places where the dump isn't what Overpass runs, so the translation differs from it:
`<query type="nw">` dumps as `nwr` but selects nodes and ways (`nw` here), and `case="ignore"` on an
exact value dumps `,i`, which QL rejects, while Overpass ignores it there (it only applies to regexes).
"""

from __future__ import annotations

from xml.parsers import expat

from osm_bypass.language.cnum import atof, atoll, strtod
from osm_bypass.engine.expr import fmt
from osm_bypass.language.limits import number_with_suffix
from osm_bypass.language.ql import QLError, Unsupported


class XMLQueryError(QLError):
    """Overpass's parse or static errors for an XML query, one per line."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("\n".join(errors))


def is_xml(text: str) -> bool:
    """scripting_core.cc: XML if the first non-space character is '<'."""
    return text.lstrip(" \t\n\v\f\r").startswith("<")


def normalize(text: str) -> str:
    """user_interface.cc normalize_input: add the declaration, and the root unless there is one."""
    rest = text.lstrip(" \t\n\v\f\r")
    if rest.startswith("<") and not rest.startswith("<?"):
        if "<osm-script" not in text:
            return '<?xml version="1.0" encoding="UTF-8"?>\n<osm-script>\n' + rest + "\n</osm-script>\n"
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + rest
    return text


# ---------------------------------------------------------------- reading the XML

class _El:
    __slots__ = ("name", "attrs", "line", "children", "text")

    def __init__(self, name, attrs, line):
        self.name, self.attrs, self.line, self.children, self.text = name, attrs, line, [], ""


def _read(text: str) -> list:
    """Top-level elements, as Overpass's expat wrapper builds them. Like Overpass it never finishes the
    parse (isfinal=False), so an unclosed root still counts, and a child is added at its end tag."""
    roots, stack = [], []
    p = expat.ParserCreate("UTF-8")
    p.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def start(name, attrs):
        el = _El(name, attrs, p.CurrentLineNumber)
        if not stack:
            roots.append(el)
        stack.append(el)

    def end(name):
        el = stack.pop()
        if stack:
            stack[-1].children.append(el)

    def chars(data):
        if stack:
            stack[-1].text += data

    def doctype(*_):
        raise XMLQueryError([f"line {p.CurrentLineNumber}: parse error: DOCTYPE is not allowed"])

    p.StartElementHandler, p.EndElementHandler, p.CharacterDataHandler = start, end, chars
    p.StartDoctypeDeclHandler = doctype
    try:
        p.Parse(text.encode("utf-8"), False)
    except expat.ExpatError as e:
        raise XMLQueryError([f"line {e.lineno}: parse error: {expat.ErrorString(e.code)}"]) from None
    return roots


# ---------------------------------------------------------------- translating

# XML elements of statements that aren't translated from XML (send them as Overpass QL)
_NOT_TRANSLATED = {"make", "convert", "if", "else", "for", "compare", "retro", "timeline", "make-area",
                   "filter", "set-prop"}
_METADATA = {"newer", "user", "changed"}
_IN_QUERY = {"has-kv", "item", "recurse", "bbox-query", "area-query", "around", "polygon-query", "id-query",
             "pivot"} | _METADATA
_NO_RESULT = {"print", "has-kv", "newer", "osm-script", "foreach"}     # get_result_name() == ""

_RECURSE = {   # XML type: (QL in parentheses, target type of the standalone statement)
    "relation-relation": ("r", "relation"), "relation-backwards": ("br", "relation"),
    "relation-way": ("r", "way"), "relation-node": ("r", "node"), "relation-nwr": ("r", "nwr"),
    "relation-nw": ("r", "nw"), "relation-wr": ("r", "wr"), "relation-nr": ("r", "nr"),
    "way-node": ("w", "node"), "way-link": ("way_link", "node"), "way-count": ("way_cnt", "node"),
    "way-relation": ("bw", "relation"), "node-relation": ("bn", "relation"), "node-way": ("bn", "way"),
    "node-wr": ("bn", "wr"), "down": (">", ""), "down-rel": (">>", ""), "up": ("<", ""), "up-rel": ("<<", ""),
}
_ROLE_TYPES = {"relation-relation", "relation-backwards", "relation-way", "relation-node", "relation-nwr",
               "relation-nw", "relation-wr", "relation-nr", "node-relation", "way-relation"}
_QUERY_TYPES = {"node", "way", "relation", "derived", "nwr", "nw", "wr", "nr", "area"}
_UINT_MAX = 2 ** 32 - 1


def _escape_cstr(s: str) -> str:
    out = []
    for c in s:
        out.append({'"': '\\"', "\\": "\\\\", "\n": "\\n", "\t": "\\t", "\r": "\\r"}.get(c)
                   or ("?" if ord(c) < 32 else c))
    return "".join(out)


def _to(into: str) -> str:
    return "" if into == "_" else "->." + into


class _Translator:
    def __init__(self):
        self.errors: list[str] = []

    def err(self, el: _El, msg: str):
        self.errors.append(f"line {el.line}: static error: {msg}")

    def attrs(self, el: _El, defaults: dict) -> dict:
        """eval_attributes_array: unknown attributes are static errors, in sorted order."""
        a = dict(defaults)
        for k in sorted(el.attrs):
            if k in a:
                a[k] = el.attrs[k]
            else:
                self.err(el, f'Unknown attribute "{k}" in element "{el.name}".')
        return a

    def no_text(self, el: _El):
        if el.text.strip(" \t\n\v\f\r"):
            self.err(el, f'Element "{el.name}" must not contain text.')

    # ---- statements

    def program(self, roots: list) -> str:
        out = []
        for el in roots:
            if el.name == "osm-script":
                out.append(self.osm_script(el))
            else:
                out.append(self.statement(el))
        return "".join(out)

    def osm_script(self, el: _El) -> str:
        a = self.attrs(el, {"bbox": "", "timeout": "180", "element-limit": "536870912", "output": "xml",
                            "output-config": "", "date": "", "from": "", "augmented": ""})
        for k in ("timeout", "element-limit"):
            if number_with_suffix(a[k]) <= 0:
                self.err(el, f'For the attribute "{k}" of the element "osm-script" the only allowed values are '
                             'positive integers optionally with suffix "ki", "Mi", or "Gi".')
        given = el.attrs
        s = ""
        if "bbox" in given:
            s += f"[bbox:{given['bbox']}]"
        if "element-limit" in given:
            s += f"[maxsize:{given['element-limit']}]"
        if "timeout" in given:
            s += f"[timeout:{given['timeout']}]"
        if "output" in given:
            s += f"[out:{given['output']}{given.get('output-config', '')}]"
        if a["augmented"] not in ("", "deletions"):
            self.err(el, 'The only allowed values for "augmented" are an empty value or "deletions".')
        if a["augmented"] and not a["from"]:
            self.err(el, 'The attribute "augmented" can only be set if the attribute "from" is set.')
        if "from" in given:
            kind = "adiff" if given.get("augmented") == "deletions" else "diff"
            s += f'[{kind}:"{given["from"]}' + (f'","{given["date"]}' if "date" in given else "") + '"]'
        elif "date" in given:
            s += f'[date:"{given["date"]}"]'
        if given:
            s += ";"
        self.no_text(el)
        for c in el.children:
            if c.name == "newer":
                self.err(c, f'"{c.name}" can appear only inside "query" statements.')
            else:
                s += self.statement(c)
        return s

    def statement(self, el: _El) -> str:
        f = getattr(self, "st_" + el.name.replace("-", "_"), None)
        if f is not None:
            return f(el)
        if el.name == "has-kv":
            self.has_kv(el)                 # checked, but outside a query it does nothing
            return ""
        if el.name in _IN_QUERY:
            self.err(el, f'Element "{el.name}" cannot be subelement of element "osm-script".')
            return ""
        if el.name in _NOT_TRANSLATED or el.name.startswith("eval-"):
            raise Unsupported(f"the Overpass XML element <{el.name}>",
                              "Send this query as Overpass QL instead.")
        if el.name == "osm-script":
            raise Unsupported("an <osm-script> inside another")
        self.err(el, f'Unknown tag "{el.name}" in line {el.line}.')
        return ""

    def block(self, el: _El, results_only: bool) -> list:
        """The substatements of union, difference, foreach and complete."""
        self.no_text(el)
        out = []
        for c in el.children:
            if c.name == "newer":
                self.err(c, '"newer" can appear only inside "query" statements.')
            elif results_only and c.name in _NO_RESULT:
                self.err(c, f'Element "{c.name}" cannot be subelement of element "{el.name}".')
            else:
                out.append(self.statement(c))
        return out

    def st_union(self, el):
        a = self.attrs(el, {"into": "_"})
        return "(" + "".join(self.block(el, True)) + ")" + _to(a["into"]) + ";"

    def st_difference(self, el):
        a = self.attrs(el, {"into": "_"})
        parts = self.block(el, True)
        if len(parts) > 2:
            self.err(el, "A set difference always requires exactly two substatements: the set of elements "
                         "to copy to the result minus the set of elements to leave out in the result.")
        return "(" + "-".join(parts) + ")" + _to(a["into"]) + ";"

    def st_foreach(self, el):
        a = self.attrs(el, {"from": "_", "into": "_"})
        return ("foreach" + ("" if a["from"] == "_" else "." + a["from"]) + _to(a["into"])
                + "{" + "".join(self.block(el, False)) + "}")

    def st_complete(self, el):
        a = self.attrs(el, {"from": "_", "into": "_", "maxnum": ""})
        n = 4096
        if a["maxnum"]:
            m = atoll(a["maxnum"])
            if m <= 0 or m > 1048576:
                self.err(el, 'Maximum loop number for complete must be an integer between "1" and "1048576".')
            else:
                n = m
        return ("complete" + (f"({n})" if n != 4096 else "") + ("" if a["from"] == "_" else "." + a["from"])
                + _to(a["into"]) + "{" + "".join(self.block(el, False)) + "}")

    def item(self, el):
        a = self.attrs(el, {"from": "_", "into": "_", "set": "_"})
        if a["set"] == "_":
            return a["from"], a["into"]
        if a["from"] == "_" and a["into"] == "_":
            return a["set"], a["set"]
        self.err(el, 'The attribute "set" of the element "item" can only be set if the attributes "from" '
                     'and "into" are both empty.')
        return a["from"], a["into"]

    def st_item(self, el):
        src, into = self.item(el)
        self.no_text(el)
        return "." + src + _to(into) + ";"

    def recurse(self, el):
        a = self.attrs(el, {"from": "_", "into": "_", "pos": "", "lower": "", "upper": "", "role": "",
                            "role-restricted": "no", "type": ""})
        t = a["type"]
        if t not in _RECURSE:
            self.err(el, 'For the attribute "type" of the element "recurse" the only allowed values are '
                         '"relation-relation", "relation-backwards","relation-way", "relation-node", '
                         '"way-node", "way-relation","node-relation", "node-way", "down", "down-rel", '
                         '"up", or "up-rel".')
            return a, "", ""
        rep, target = _RECURSE[t]
        role = None
        if a["role"] or a["role-restricted"] == "yes":
            if t not in _ROLE_TYPES:
                self.err(el, 'A role can only be specified for values "relation-relation", "relation-backwards",'
                             '"relation-way", "relation-node", "way-relation",or "node-relation".')
            else:
                role = a["role"]
        pos = []
        if a["pos"]:
            if t not in ("way-node", "node-way"):
                self.err(el, 'A role can only be specified for values "way-node" or "node-way",')
            else:
                for p in a["pos"].split(","):
                    pos.append(atoll(p))
                    if pos[-1] == 0:
                        self.err(el, f"Invalid pos '{p}' in positions list.")
                pos.sort()
        lower, upper = 1, 0
        if a["lower"] or a["upper"]:
            lower, upper = atoll(a["lower"]), atoll(a["upper"])
            if lower <= 0:
                self.err(el, "lower must be an integer greater or equal 1")
            if not a["upper"]:
                upper = _UINT_MAX
            elif upper < lower:
                self.err(el, "upper must be an integer greater or equal lower")
        inner = (rep + ("" if a["from"] == "_" or not target else "." + a["from"])
                 + (":" if role is not None or pos else "")
                 + (f'"{_escape_cstr(role)}"' if role is not None else "")
                 + ",".join(str(p) for p in pos)
                 + (f":{lower}-" + ("" if upper == _UINT_MAX else str(upper)) if lower < upper else "")
                 + (f":{lower}" if lower == upper else ""))
        return a, inner, target

    def st_recurse(self, el):
        a, inner, target = self.recurse(el)
        self.no_text(el)
        if target:
            return f"{target}({inner})" + _to(a["into"]) + ";"
        return ("" if a["from"] == "_" else "." + a["from"] + " ") + inner + _to(a["into"]) + ";"

    def st_print(self, el):
        a = self.attrs(el, {"from": "_", "ids": "yes", "mode": "body", "order": "id", "limit": "",
                            "geometry": "skeleton", "s": "", "n": "", "w": "", "e": ""})
        modes = {"ids_only": " ids", "skeleton": " skel", "tags": " tags", "body": "", "meta": " meta",
                 "count": " count"}
        if a["mode"] not in modes:
            self.err(el, 'For the attribute "mode" of the element "print" the only allowed values are '
                         '"ids_only", "skeleton", "body", "tags",  "count", or "meta".')
        if a["order"] not in ("id", "quadtile"):
            self.err(el, 'For the attribute "order" of the element "print" the only allowed values are "id" '
                         'or "quadtile".')
        geoms = {"skeleton": "", "full": " geom", "bounds": " bb", "center": " center"}
        if a["geometry"] not in geoms:
            self.err(el, 'For the attribute "geometry" of the element "print" the only allowed values are '
                         '"skeleton", "full", "bounds", or "center".')
        if a["ids"] not in ("yes", "no"):
            self.err(el, 'For the attribute "ids" of the element "print" the only allowed values are "yes" or '
                         '"no".')
        box = ""
        if any(a[k] for k in "snwe"):
            s, n, w, e = (atof(a[k]) for k in "snwe")
            self._lat(el, "print", "s", s)
            self._lat(el, "print", "n", n)
            if n < s:
                self.err(el, 'The value of attribute "n" of the element "print" must always be greater or '
                             'equal than the value of attribute "s".')
            self._lon(el, "print", "w", w)
            self._lon(el, "print", "e", e)
            box = f"({fmt(s)},{fmt(w)},{fmt(n)},{fmt(e)})"
        self.no_text(el)
        limit = atoll(a["limit"]) % 2 ** 32 if a["limit"] else _UINT_MAX
        return (("" if a["from"] == "_" else "." + a["from"] + " ") + "out" + modes.get(a["mode"], " ids")
                + ("" if a["order"] != "quadtile" else " qt") + ("" if limit == _UINT_MAX else f" {limit}")
                + geoms.get(a["geometry"], "") + (" noids" if a["ids"] == "no" else "") + box + ";")

    def _lat(self, el, name, attr, v, extra=""):
        if v < -90.0 or v > 90.0:
            self.err(el, f'For the attribute "{attr}" of the element "{name}" the only allowed values are floats '
                         f'between -90.0 and 90.0{extra}.')

    def _lon(self, el, name, attr, v, extra=""):
        if v < -180.0 or v > 180.0:
            self.err(el, f'For the attribute "{attr}" of the element "{name}" the only allowed values are floats '
                         f'between -180.0 and 180.0{extra}.')

    # ---- query and its filters

    def st_query(self, el):
        a = self.attrs(el, {"into": "_", "type": ""})
        t = a["type"]
        if t not in _QUERY_TYPES:
            self.err(el, 'For the attribute "type" of the element "query" the only allowed values are "node", '
                         '"way", "relation", "nwr", "nw", "wr", "nr", or "area".')
            t = "area"
        self.no_text(el)
        items, others = "", ""
        for c in el.children:
            if c.name == "item":
                src, _ = self.item(c)
                items += "." + src
            elif c.name == "has-kv":
                others += self.has_kv(c)
            elif c.name in _METADATA:
                raise Unsupported(f"metadata and history (<{c.name}> in an XML query)")
            elif c.name in _IN_QUERY:
                others += getattr(self, "in_" + c.name.replace("-", "_"))(c)
            else:
                self.err(c, f'Element "{c.name}" cannot be subelement of element "query".')
        return t + items + others + _to(a["into"]) + ";"

    def has_kv(self, el):
        a = self.attrs(el, {"k": "", "regk": "", "v": "", "regv": "", "modv": "", "case": "sensitive"})
        key, value = a["k"], a["v"]
        if not key and not a["regk"]:
            self.err(el, 'For the attribute "k" of the element "has-kv" the only allowed values are non-empty '
                         'strings.')
        if a["case"] not in ("ignore", "sensitive"):
            self.err(el, 'For the attribute "case" of the element "has-kv" the only allowed values are '
                         '"sensitive" or "ignore".')
        icase = a["case"] == "ignore"
        key_re = val_re = False
        if a["regk"]:
            if key:
                self.err(el, 'In the element "has-kv" only one of the attributes "k" and "regk" can be nonempty.')
            if value:
                self.err(el, 'In the element "has-kv" the attribute "regk" must be combined with "regv".')
            key, key_re = a["regk"], True
        if a["regv"]:
            if value:
                self.err(el, 'In the element "has-kv" only one of the attributes "v" and "regv" can be nonempty.')
            value, val_re = a["regv"], True
        straight = True
        if a["modv"] == "not":
            if a["regk"]:
                self.err(el, 'In the element "has-kv" regular expressions on keys cannot be combined with '
                             'negation.')
            else:
                straight = False
        elif a["modv"]:
            self.err(el, 'In the element "has-kv" the attribute "modv" can only be empty or std::set to "not".')
        self.no_text(el)
        if key_re and not val_re:
            raise Unsupported('<has-kv regk="…"> without regv')
        return ("[" + ('~"' if key_re else '"') + _escape_cstr(key) + '"'
                + (("" if straight else "!") + ('~"' if val_re else '="') + _escape_cstr(value) + '"'
                   if value else "")
                + (",i" if icase and (key_re or val_re) else "") + "]")

    def in_item(self, el):
        src, _ = self.item(el)
        return "." + src

    def in_recurse(self, el):
        return "(" + self.recurse(el)[1] + ")"

    def bbox(self, el):
        a = self.attrs(el, {"into": "_", "s": "", "n": "", "w": "", "e": ""})
        s, n, w, e = (atof(a[k]) for k in "snwe")
        for k, v in (("s", s), ("n", n)):
            if v < -90.0 or v > 90.0 or not a[k]:
                self.err(el, f'For the attribute "{k}" of the element "bbox-query" the only allowed values are '
                             'floats between -90.0 and 90.0.')
            if k == "n" and n < s:
                self.err(el, 'The value of attribute "n" of the element "bbox-query" must always be greater '
                             'or equal than the value of attribute "s".')
        for k, v in (("w", w), ("e", e)):
            if v < -180.0 or v > 180.0 or not a[k]:
                self.err(el, f'For the attribute "{k}" of the element "bbox-query" the only allowed values are '
                             'floats between -180.0 and 180.0.')
        self.no_text(el)
        return a, f"({fmt(s)},{fmt(w)},{fmt(n)},{fmt(e)})"

    def area(self, el):
        a = self.attrs(el, {"from": "_", "into": "_", "ref": ""})
        ref = atoll(a["ref"])
        if ref <= 0 and a["ref"]:
            self.err(el, 'For the attribute "ref" of the element "area-query" the only allowed values are '
                         'positive integers.')
        self.no_text(el)
        return a, ("(area" + ("" if a["from"] == "_" else "." + a["from"]) + (f":{ref}" if ref > 0 else "")
                   + ")")

    def around(self, el):
        a = self.attrs(el, {"from": "_", "into": "_", "radius": "", "lat": "", "lon": "", "polyline": ""})
        radius = atof(a["radius"])
        if radius < 0 or not a["radius"]:
            self.err(el, 'For the attribute "radius" of the element "around" the only allowed values are '
                         'nonnegative floats.')
        lat, lon, points = 100.0, 0.0, []
        if a["lat"]:
            lat = atof(a["lat"])
            self._lat(el, "around", "lat", lat, " or an empty value")
        if a["lon"]:
            lon = atof(a["lon"])
            if lon < -180.0 or lon > 180.0:
                self.err(el, 'For the attribute "lon" of the element "around" the only allowed values are floats '
                             'between -1800.0 and 180.0 or an empty value.')
        if a["polyline"]:
            if a["lat"] or a["lon"]:
                self.err(el, 'In "around", the attribute "polyline" cannot be used if "lat" or "lon" are used.')
            nums = a["polyline"].split(",")
            for i in range(0, len(nums) - 1, 2):
                points.append((atof(nums[i]), atof(nums[i + 1])))
            if points and not -90.0 <= points[-1][0] <= 90.0:
                self.err(el, 'For a latitude entry in the attribute "polyline" of the element "around" the only '
                             'allowed values are floats between -90.0 and 90.0 or an empty value.')
            if points and not -180.0 <= points[-1][1] <= 180.0:
                self.err(el, 'For a latitude entry in the attribute "polyline" of the element "around" the only '
                             'allowed values are floats between -1800.0 and 180.0 or an empty value.')
        elif lat < 100.0:
            points.append((lat, lon))
        self.no_text(el)
        return a, ("(around" + ("" if a["from"] == "_" else "." + a["from"]) + ":" + fmt(radius)
                   + "".join(f",{fmt(p)},{fmt(q)}" for p, q in points) + ")")

    def polygon(self, el):
        a = self.attrs(el, {"into": "_", "bounds": ""})
        edges = []
        reader = _Stream(a["bounds"])
        while reader.good():
            lat = reader.double()
            if not reader.good():
                self.err(el, 'For the attribute "bounds" of the element "polygon-query" an even number of float '
                             'values must be provided.')
                break
            edges.append((lat, reader.double()))
        if len(edges) < 3:
            self.err(el, 'For the attribute "bounds" of the element "polygon-query" at least 3 lat/lon float '
                         'value pairs must be provided.')
        for lat, lon in edges:
            if not -90.0 <= lat <= 90.0:
                self.err(el, 'For the attribute "bounds" of the element "polygon-query" the only allowed values '
                             'for latitude are floats between -90.0 and 90.0.')
            if not -180.0 <= lon <= 180.0:
                self.err(el, 'For the attribute "bounds" of the element "polygon-query" the only allowed values '
                             'for longitude are floats between -180.0 and 180.0.')
        self.no_text(el)
        return a, '(poly:"' + "  ".join(f"{fmt(p)} {fmt(q)}" for p, q in edges) + '")'

    def ids(self, el):
        extra = {k: "" for k in el.attrs if k.startswith("ref_")}
        a = self.attrs(el, {"into": "_", "type": "", "ref": "", "lower": "", "upper": "", **extra})
        if a["type"] not in ("node", "way", "relation", "area", ""):
            self.err(el, 'For the attribute "type" of the element "id-query" the only allowed values are "node", '
                         '"way", "relation", or "area".')
        refs = []
        ref = atoll(a["ref"]) % 2 ** 64
        if ref > 0:
            refs.append(ref)
        for k in sorted(extra):
            ref = atoll(a[k]) % 2 ** 64
            if ref > 0:
                refs.append(ref)
        lower, upper = atoll(a["lower"]) % 2 ** 64, atoll(a["upper"]) % 2 ** 64
        if ref <= 0:
            if lower == 0 or upper == 0:
                self.err(el, 'For the attribute "ref" of the element "id-query" the only allowed values are '
                             'positive integers.')
            upper += 1
        else:
            lower, upper = ref, ref + 1
        if lower > 0 and upper > 0:
            if upper - lower > 1_000_000:
                raise Unsupported("an <id-query> range of more than a million IDs")
            refs.extend(range(lower, upper))
        refs = sorted(set(refs))
        self.no_text(el)
        if not a["type"]:
            raise Unsupported("<id-query> without a type")
        return a, "(" + ("id:" if len(refs) > 1 else "") + ",".join(map(str, refs)) + ")"

    def in_bbox_query(self, el):
        return self.bbox(el)[1]

    def in_area_query(self, el):
        return self.area(el)[1]

    def in_around(self, el):
        return self.around(el)[1]

    def in_polygon_query(self, el):
        return self.polygon(el)[1]

    def in_id_query(self, el):
        return self.ids(el)[1]

    def in_pivot(self, el):
        a = self.attrs(el, {"from": "_", "into": "_"})
        self.no_text(el)
        return "(pivot" + ("" if a["from"] == "_" else "." + a["from"]) + ")"

    def _node(self, pair):
        a, inner = pair
        return "node" + inner + _to(a["into"]) + ";"

    def st_bbox_query(self, el):
        return self._node(self.bbox(el))

    def st_area_query(self, el):
        return self._node(self.area(el))

    def st_around(self, el):
        return self._node(self.around(el))

    def st_polygon_query(self, el):
        return self._node(self.polygon(el))

    def st_id_query(self, el):
        a, inner = self.ids(el)
        return a["type"] + inner + _to(a["into"]) + ";"

    def st_pivot(self, el):
        a = self.attrs(el, {"from": "_", "into": "_"})
        self.no_text(el)
        return "node(pivot" + ("" if a["from"] == "_" else "." + a["from"]) + ")" + _to(a["into"]) + ";"

    def st_map_to_area(self, el):
        a = self.attrs(el, {"from": "_", "into": "_"})
        self.no_text(el)
        return ("" if a["from"] == "_" else "." + a["from"] + " ") + "map_to_area" + _to(a["into"]) + ";"

    def st_coord_query(self, el):
        a = self.attrs(el, {"from": "_", "into": "_", "lat": "", "lon": ""})
        pt = ""
        if a["lat"] or a["lon"]:
            lat, lon = atof(a["lat"]), atof(a["lon"])
            if not -90.0 <= lat <= 90.0 or not a["lat"]:
                self.err(el, 'For the attribute "lat" of the element "coord-query" the only allowed values are '
                             'floats between -90.0 and 90.0.')
            if not -180.0 <= lon <= 180.0 or not a["lon"]:
                self.err(el, 'For the attribute "lon" of the element "coord-query" the only allowed values are '
                             'floats between -180.0 and 180.0.')
            pt = f"({fmt(lat)},{fmt(lon)})"
        self.no_text(el)
        return ("" if a["from"] == "_" else "." + a["from"] + " ") + "is_in" + pt + _to(a["into"]) + ";"

    def st_localize(self, el):
        a = self.attrs(el, {"from": "_", "into": "_", "type": "l", "s": "", "n": "", "w": "", "e": ""})
        modes = {"l": "", "ll": " ll", "llb": " llb"}
        if a["type"] not in modes:
            self.err(el, 'For the attribute "type" of the element "localize" the only allowed values are "l", '
                         '"ll", or "llb".')
        box = ""
        if any(a[k] for k in "snwe"):
            box = "(" + ",".join(fmt(atof(a[k])) for k in "swne") + ")"
        self.no_text(el)
        return (("" if a["from"] == "_" else "." + a["from"] + " ") + "local" + modes.get(a["type"], "") + box
                + _to(a["into"]) + ";")

    def st_newer(self, el):
        self.err(el, '"newer" can appear only inside "query" statements.')
        return ""

    def st_user(self, el):
        raise Unsupported("metadata and history (<user> in an XML query)")

    st_changed = st_user


class _Stream:
    """`std::istringstream >> double` as polygon_query.cc reads its bounds (good() after each read)."""

    def __init__(self, s: str):
        self.s, self.i, self.fail, self.eof = s, 0, False, False

    def good(self) -> bool:
        return not self.fail and not self.eof

    def double(self) -> float:
        while self.i < len(self.s) and self.s[self.i] in " \t\n\v\f\r":
            self.i += 1
        v, end, _ = strtod(self.s[self.i:])
        if not end:
            self.fail = True
            self.eof = self.i >= len(self.s)
            return 0.0
        self.i += end
        self.eof = self.i >= len(self.s)
        return v


def to_ql(text: str) -> str:
    """The Overpass QL for an Overpass XML query; XMLQueryError with Overpass's messages if invalid."""
    t = _Translator()
    ql_text = t.program(_read(normalize(text)))
    if t.errors:
        raise XMLQueryError(t.errors)
    return ql_text
