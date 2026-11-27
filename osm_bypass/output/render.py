# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# Parts are ports of Overpass API output_formats/output_{json,xml,csv,popup}.cc
#   (Copyright (C) 2008-2018 Roland Olbricht et al., AGPL-3.0-or-later); see NOTICE.md.
"""Render the Overpass-shaped result dict as XML or CSV."""

from __future__ import annotations

import re

from html import escape as _h
from xml.sax.saxutils import escape

from osm_bypass.language.ql import CsvSpec, Unsupported

_META_FIELDS = {"::version", "::timestamp", "::changeset", "::uid", "::user"}


_COORD_KEYS = {"lat", "lon", "minlat", "minlon", "maxlat", "maxlon"}


def _c(v) -> str:
    """Coordinates as Overpass prints them in XML/CSV: fixed 7 decimals."""
    return f"{float(v):.7f}"


# escape_xml.cc: & " < > as entities, \n \t \r as &#x..;, any other character below 32 as ?; ' stays as it is
_XML_ATTR = {ord("&"): "&amp;", ord('"'): "&quot;", ord("<"): "&lt;", ord(">"): "&gt;",
             **{c: ("&#x%02x;" % c if c in (9, 10, 13) else "?") for c in range(32)}}


def _a(**kw) -> str:
    """Attributes as Overpass writes them: always in double quotes (quoteattr chose '…' for a value with a ")."""
    return "".join(f' {k}="{(_c(v) if k in _COORD_KEYS else str(v)).translate(_XML_ATTR)}"'
                   for k, v in kw.items() if v is not None)


def _xml_geometry(g, mode: str, indent: str) -> list[str]:
    """print_geometry() in output_xml.cc, for derived elements."""
    if mode == "geom" and g.has_components():
        out = []
        for c in g.components():
            if c is not None:
                out.append(f"{indent}<group>")
                out.extend(_xml_geometry(c, mode, indent + "  "))
                out.append(f"{indent}</group>")
        return out
    if mode == "geom" and g.has_line_geometry():
        return [f"{indent}<vertex{_a(lat=la, lon=lo)}/>" for la, lo in g.line()]
    if mode == "geom" and g.has_multiline_geometry():
        out = []
        for ln in g.multiline():
            out.append(f"{indent}<linestring>")
            out.extend(f"{indent}  <vertex{_a(lat=la, lon=lo)}/>" for la, lo in ln)
            out.append(f"{indent}</linestring>")
        return out
    if mode == "geom" and g.has_center():
        return [f"{indent}<point{_a(lat=g.center_lat(), lon=g.center_lon())}/>"]
    if mode in ("geom", "bb") and g.has_bbox():
        return [f"    <bounds{_a(minlat=g.south(), minlon=g.west(), maxlat=g.north(), maxlon=g.east())}/>"]
    if mode in ("geom", "bb", "center") and g.has_center():
        return [f"{indent}<center{_a(lat=g.center_lat(), lon=g.center_lon())}/>"]
    return []


def xml_note_comments(res: dict) -> list[str]:
    """Bypass's notes (an answer cut by the library's edge, cut relations, ...) as XML comments before the
    elements. Not a <remark>: overpy raises on any remark, Overpass Turbo treats one as a failed answer, and
    osmdata stops on more than one. XML parsers (SAX, expat in GDAL/OGR, libxml2 in R's xml2) skip comments, and
    at the top they can't push a runtime remark out of the last 10 lines QuickOSM reads."""
    notes = (res.get("bypass") or {}).get("notes") or []
    return [f"  <!-- Bypass: {re.sub('-{2,}', '-', n).rstrip('-')} -->" for n in notes]


def to_xml(res: dict, bbox=None) -> str:
    """Overpass's XML (output_xml.cc). A valid global [bbox:] is printed as <bounds> first, as
    Osm_Script_Statement::execute does (print_global_bbox; the other formats leave it out). A streamed answer
    (stream.py) is the same lines, written as they're made, with the notes' comments at the end instead."""
    out = xml_head(res, bbox) + xml_note_comments(res)
    out.extend(xml_elements(res["elements"]))
    out.extend(xml_tail(res))
    return "\n".join(out) + "\n"


def xml_head(res: dict, bbox=None) -> list[str]:
    """The lines before the elements: declaration, <osm>, the copyright note, <meta>, a global bbox."""
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           f"<osm{_a(version=res['version'], generator=res['generator'])}>",
           f"  <note>{res['osm3s']['copyright']}</note>"]
    base, areas = res["osm3s"].get("timestamp_osm_base"), res["osm3s"].get("timestamp_areas_base")
    if base:                                        # output_xml.cc: after the note, before a global bbox
        out.append(f"  <meta{_a(osm_base=base, areas=areas)}/>")
    if bbox is not None and -90 <= bbox.s <= bbox.n <= 90 and -180 <= bbox.w <= 180 and -180 <= bbox.e <= 180:
        out.append(f'  <bounds minlat="{bbox.s:.7f}" minlon="{bbox.w:.7f}" maxlat="{bbox.n:.7f}" '
                   f'maxlon="{bbox.e:.7f}"/>')
    return out


def xml_tail(res: dict) -> list[str]:
    """The lines after the elements: a runtime error's remark, then </osm>."""
    out = []
    if "remark" in res:            # a runtime error, last (output_xml.cc display_error; Overpass doesn't escape it)
        out.append(f"<remark> {escape(res['remark'])} </remark>")
    out.append("</osm>")
    return out


def xml_elements(elements) -> list[str]:
    """The lines of these elements."""
    out: list[str] = []
    for e in elements:
        t = e["type"]
        if t == "node" and len(e) == 4 and "id" in e and "lat" in e and "lon" in e:
            # an untagged node, the bulk of `(._;>;); out body;` (QuickOSM): numbers only, so _a escapes
            # nothing (7 GB of XML for a Benelux box took 563 s)
            out.append(f'  <node id="{e["id"]}" lat="{float(e["lat"]):.7f}" lon="{float(e["lon"]):.7f}"/>')
            continue
        attrs = _a(id=e.get("id"), lat=e.get("lat"), lon=e.get("lon"))
        kids: list[str] = []
        b = e.get("bounds")
        if b:
            kids.append(f"    <bounds{_a(minlat=b['minlat'], minlon=b['minlon'], maxlat=b['maxlat'], maxlon=b['maxlon'])}/>")
        c = e.get("center")
        if c:
            kids.append(f"    <center{_a(lat=c['lat'], lon=c['lon'])}/>")
        if t == "way" and "_geom" not in e:     # (a `convert way` element: its geometry is printed below)
            geo = e.get("geometry")
            refs = e.get("nodes")
            n = max(len(refs or []), len(geo or []))
            if refs and not geo:               # node refs only (out body): numbers, as above
                kids.extend(f'    <nd ref="{r}"/>' for r in refs)
                n = 0
            for i in range(n):
                gi = geo[i] if geo and i < len(geo) else None
                kids.append(f"    <nd{_a(ref=refs[i] if refs else None, lat=gi['lat'] if gi else None, lon=gi['lon'] if gi else None)}/>")
        for m in e.get("members", []):
            if "geometry" in m:
                inner = "".join(f"<nd{_a(lat=p['lat'], lon=p['lon'])}/>" if p else "<nd/>" for p in m["geometry"])
                kids.append(f"    <member{_a(type=m['type'], ref=m['ref'], role=m['role'])}>{inner}</member>")
            else:
                kids.append(f"    <member{_a(type=m['type'], ref=m['ref'], role=m['role'], lat=m.get('lat'), lon=m.get('lon'))}/>")
        if "_geom" in e:
            kids.extend(_xml_geometry(*e["_geom"], "    "))
        for k, v in e.get("tags", {}).items():
            kids.append(f"    <tag{_a(k=k, v=v)}/>")
        if kids:
            out.append(f"  <{t}{attrs}>")
            out.extend(kids)
            out.append(f"  </{t}>")
        else:
            out.append(f"  <{t}{attrs}/>")
    return out


def _csv(v: str) -> str:
    """Overpass's escape_csv: quote when the value has a comma, quote or newline."""
    if "," in v or '"' in v or "\n" in v:
        return '"' + v.replace('"', '""') + '"'
    return v


def to_csv(res: dict, spec: CsvSpec) -> str:
    lines = csv_head(spec) + csv_rows(res["elements"], spec)
    return "\n".join(lines) + "\n" if lines else ""          # Overpass: no header, no rows -> nothing


def csv_head(spec: CsvSpec) -> list[str]:
    """The header line, if the spec asks for one (and the check that the fields can be answered)."""
    for f in spec.fields:
        if f in _META_FIELDS:
            raise Unsupported(f"csv field {f}", "Version, timestamp, changeset and user are not stored locally.")
    return [spec.sep.join(_csv("@" + f[2:] if f.startswith("::") else f) for f in spec.fields)] if spec.header else []


def csv_rows(elements, spec: CsvSpec) -> list[str]:
    rows = []
    for e in elements:
        row = []
        for f in spec.fields:
            tags = e.get("tags", {})
            if f == "::id":
                v = e.get("id")
            elif f == "::type":
                v = e["type"]
            elif f in ("::lat", "::lon"):
                key = "lat" if f == "::lat" else "lon"
                v = e.get(key, e.get("center", {}).get(key))
                if v is None and "_geom" in e and e["_geom"][0].has_center():   # derived with ::geom
                    g = e["_geom"][0]
                    v = g.center_lat() if key == "lat" else g.center_lon()
                v = _c(v) if v is not None else None
            elif f == "::count":
                v = tags.get("total") if e["type"] == "count" else None
            elif f.startswith("::count:"):
                v = tags.get(f[len("::count:"):]) if e["type"] == "count" else None
            else:
                v = tags.get(f)          # out count rows too: Overpass prints their tags by name
            row.append("" if v is None else _csv(str(v)))
        rows.append(spec.sep.join(row))
    return rows


_HTML_HEAD = ('<?xml version="1.0" encoding="UTF-8"?>\n'
              '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN"\n'
              '    "http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">\n'
              '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">\n'
              '<head>\n'
              '  <meta http-equiv="content-type" content="text/html; charset=utf-8" lang="en"/>\n'
              '  <title>OSM3S Response</title>\n'
              '</head>\n'
              '<body>\n')


def to_popup(res: dict, cats: list) -> str:
    """output_popup.cc: elements go into the first category with a matching filter group.
    Quirk kept: a group of [..][..] filters matches when any one of them matches."""
    from osm_bypass.language import userregex
    outs = ["\n<h2>" + _h(c["title"]) + "</h2>" for c in cats]
    comp = [[[(k, userregex.compile(v), st) for k, v, st in conj] for conj in c["conjs"]] for c in cats]

    def tf(f, tags):
        k, rx, st = f
        if tags is None:
            return False
        for tk, tv in tags:
            if tk == k and rx.search(tv):
                return st
        return not st

    for e in res["elements"]:
        t = e["type"]
        if t not in ("node", "way", "relation"):
            continue
        tags = sorted(e["tags"].items()) if "tags" in e else None
        for i, c in enumerate(cats):
            if any(any(tf(f, tags) for f in conj) for conj in comp[i]):
                outs[i] += _popup_item(t, e.get("id"), tags, c["title_key"])
                break
    return _HTML_HEAD + "".join(outs) + "\n</body>\n</html>\n"


# the only links kept: a browser skips leading controls and spaces, and tabs inside "java\tscript:"
_WEB_LINK = re.compile(r"[\x00-\x20]*https?://", re.I)


def _popup_item(t, id_, tags, title_key) -> str:
    """Overpass writes tag values into the HTML as they are; Bypass escapes them, so a name can't carry script."""
    link = ""
    if tags:
        for _, v in tags:
            if "www." in v:
                link = "http://" + v
        for _, v in tags:
            if "http://" in v:
                link = v
        for _, v in tags:
            if "https://" in v:
                link = v
    link = _h(link) if _WEB_LINK.match(link) else ""     # Overpass also links "see https://…" and javascript:
    r = "\n<p>"
    if tags:
        for k, v in tags:
            if k == title_key:
                if link:
                    r += f'<a href="{link}" target="_blank">'
                r += f"<strong>{_h(v)}</strong>"
                if link:
                    r += "</a>"
                r += "<br/>\n"
                break
    if r == "\n<p>":
        if link:
            r += f'<a href="{link}" target="_blank">'
        r += f"<strong>{t.capitalize()} {_h(str(id_))}</strong>"
        if link:
            r += "</a>"
        r += "<br/>\n"
    for k, v in tags or []:
        r += f"{_h(k)}: {_h(v)}<br/>\n"
    return r + "<p/>\n"
