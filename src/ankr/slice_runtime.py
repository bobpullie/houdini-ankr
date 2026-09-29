"""Houdini-side collector for a network slice between two nodes (`ankr slice`).

The slice is every node that is both downstream of FROM and upstream of TO
(inclusive) inside one network. For each node it records wiring, flags,
non-default parms, VEX, attribute/group references in string parms, references
to nodes outside the slice, and — when `cook=True` — the geometry signature
(attributes, groups, counts) the node outputs.

Read-only: reading `node.geometry()` cooks, but nothing is created, changed or
saved. Imports nothing from `ankr` and only the standard library besides `hou`,
so it runs on Houdini Pythons without PyYAML (paste-able into a live session).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

_REF_PARM_RE = re.compile(r"group|attrib|attr", re.I)
_TOKEN_RE = re.compile(r"[A-Za-z_][\w:]*")
_MAX_VALUE_LEN = 120


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _short(value):
    if isinstance(value, tuple):
        return [_short(v) for v in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    text = str(value)
    return text if len(text) <= _MAX_VALUE_LEN else text[:_MAX_VALUE_LEN - 3] + "..."


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------


def _upstream(node, parent) -> set:
    seen, stack = set(), [node]
    while stack:
        n = stack.pop()
        if n.path() in seen:
            continue
        seen.add(n.path())
        stack += [i for i in n.inputs() if i is not None and i.parent() == parent]
    return seen


def _downstream(node, parent) -> set:
    seen, stack = set(), [node]
    while stack:
        n = stack.pop()
        if n.path() in seen:
            continue
        seen.add(n.path())
        stack += [o for o in n.outputs() if o.parent() == parent]
    return seen


def _topo_order(nodes: dict) -> list:
    """Kahn's algorithm over in-slice edges; ties broken by path for determinism."""
    indeg = {p: 0 for p in nodes}
    children: dict = {p: [] for p in nodes}
    for p, n in nodes.items():
        for i in n.inputs():
            if i is not None and i.path() in nodes:
                indeg[p] += 1
                children[i.path()].append(p)
    ready = sorted(p for p, d in indeg.items() if d == 0)
    order = []
    while ready:
        p = ready.pop(0)
        order.append(p)
        for c in sorted(children[p]):
            indeg[c] -= 1
            if indeg[c] == 0:
                ready.append(c)
        ready.sort()
    return order


# ---------------------------------------------------------------------------
# Per-node facts
# ---------------------------------------------------------------------------


def geometry_signature(geo) -> dict:
    def attribs(items):
        return {a.name(): [a.dataType().name(), a.size()] for a in items}

    return {
        "attribs": {
            "point": attribs(_safe(geo.pointAttribs, ()) or ()),
            "prim": attribs(_safe(geo.primAttribs, ()) or ()),
            "vertex": attribs(_safe(geo.vertexAttribs, ()) or ()),
            "detail": attribs(_safe(geo.globalAttribs, ()) or ()),
        },
        "groups": {
            "point": sorted(g.name() for g in _safe(geo.pointGroups, ()) or ()),
            "prim": sorted(g.name() for g in _safe(geo.primGroups, ()) or ()),
            "edge": sorted(g.name() for g in _safe(geo.edgeGroups, ()) or ()),
            "vertex": sorted(g.name() for g in _safe(geo.vertexGroups, ()) or ()),
        },
        "counts": {
            "points": _safe(lambda: geo.intrinsicValue("pointcount"), 0),
            "prims": _safe(lambda: geo.intrinsicValue("primitivecount"), 0),
        },
    }


def _node_signature(node):
    geo = _safe(node.geometry)
    return geometry_signature(geo) if geo is not None else None


def _parm_facts(node, region: set) -> tuple[dict, dict, dict, list]:
    """(non_default, name_refs, expressions, external_refs) for one node."""
    import hou

    non_default: dict = {}
    name_refs: dict = {}
    expressions: dict = {}  # VEX-like strings outside `snippet` (group/attrib expressions)
    external: list = []
    for parm in _safe(node.parms, ()) or ():
        name = parm.name()
        tmpl = _safe(parm.parmTemplate)
        is_string = tmpl is not None and _safe(lambda: tmpl.type() == hou.parmTemplateType.String, False)
        if not _safe(parm.isAtDefault, True):
            expr = _safe(parm.expression)
            non_default[name] = {"expr": expr} if expr else _short(_safe(parm.eval))
        if is_string and name != "snippet":
            raw = _safe(parm.unexpandedString, "") or ""
            if "@" in raw:
                expressions[name] = raw
            if raw and _REF_PARM_RE.search(name):
                tokens = [t for t in _TOKEN_RE.findall(raw) if not t.isdigit()]
                if tokens:
                    name_refs[name] = tokens
            if _safe(lambda: tmpl.stringType() == hou.stringParmType.NodeReference, False):
                target = _safe(parm.evalAsNode)
                if target is not None and target.path() not in region:
                    external.append({"parm": name, "kind": "node", "target": target.path()})
        ref = _safe(parm.getReferencedParm)
        if ref is not None and ref.node() != node and ref.node().path() not in region:
            external.append({"parm": name, "kind": "channel", "target": ref.path()})
    return non_default, name_refs, expressions, external


def _custom_hda_library(node_type) -> str:
    """Library path of a user HDA; "" for plain nodes and HDAs shipped with Houdini."""
    import hou

    definition = _safe(node_type.definition)
    if definition is None:
        return ""
    lib = (_safe(definition.libraryFilePath, "") or "").replace("\\", "/")
    hfs = (_safe(lambda: hou.text.expandString("$HFS"), "") or "").replace("\\", "/").rstrip("/")
    if not lib or (hfs and lib.lower().startswith(hfs.lower() + "/")):
        return ""
    return lib


def _node_record(node, region: set, cook: bool) -> dict:
    def flag(fn_name):
        fn = getattr(node, fn_name, None)
        return bool(_safe(fn, False)) if fn else False

    non_default, name_refs, expressions, external = _parm_facts(node, region)
    snippet = node.parm("snippet")
    ntype = node.type()
    rec = {
        "path": node.path(),
        "name": node.name(),
        "type": ntype.name(),
        "hda_library": _custom_hda_library(ntype),
        "inputs": [i.path() if i is not None else None for i in node.inputs()],
        "flags": {"bypass": flag("isBypassed"), "display": flag("isDisplayFlagSet"),
                  "render": flag("isRenderFlagSet"), "template": flag("isTemplateFlagSet"),
                  "lock": flag("isHardLocked")},
        "non_default_parms": non_default,
        "name_refs": name_refs,
        "expressions": expressions,
        "external_refs": external,
        "vex": (_safe(snippet.unexpandedString, "") or "") if snippet is not None else "",
    }
    if cook:
        rec["geometry"] = _node_signature(node)
    # read after cooking: a cook is what surfaces most errors
    rec["errors"] = list(_safe(node.errors, ()) or ())
    rec["warnings"] = list(_safe(node.warnings, ()) or ())
    return rec


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def collect_slice(from_path: str, to_path: str, *, cook: bool = True) -> dict:
    """Collect the slice FROM → TO. Raises ValueError on bad endpoints."""
    import hou

    a, b = hou.node(from_path), hou.node(to_path)
    if a is None or b is None:
        raise ValueError(f"node not found: {from_path if a is None else to_path}")
    parent = a.parent()
    if b.parent() != parent:
        raise ValueError(f"FROM and TO must share a network ({parent.path()} vs {b.parent().path()})")
    region_paths = _downstream(a, parent) & _upstream(b, parent)
    if a.path() not in region_paths:
        raise ValueError(f"{to_path} is not downstream of {from_path}")
    nodes = {p: hou.node(p) for p in region_paths}
    order = _topo_order(nodes)

    records = [_node_record(nodes[p], region_paths, cook) for p in order]

    entries = []  # every wire entering the slice from outside
    for rec in records:
        for idx, src in enumerate(rec["inputs"]):
            if src is None or src in region_paths:
                continue
            src_node = hou.node(src)
            entries.append({
                "into": rec["path"], "input_index": idx, "source": src,
                "via_from": rec["path"] == a.path(),
                "geometry": _node_signature(src_node) if (cook and src_node is not None) else None,
            })
    return {
        "from": a.path(),
        "to": b.path(),
        "network": parent.path(),
        "hip": _safe(hou.hipFile.path, ""),
        "houdini_version": _safe(hou.applicationVersionString, ""),
        "cooked": cook,
        "nodes": records,
        "entries": entries,
    }


def dump_slice(request_path: str) -> str:
    """Entry for hython: `{hip?, from, to, cook, out}` JSON → dump file. Never saves the hip."""
    import hou

    req = json.loads(Path(request_path).read_text(encoding="utf-8"))
    if req.get("hip"):
        hou.hipFile.load(req["hip"], suppress_save_prompt=True, ignore_load_warnings=True)
    result = collect_slice(req["from"], req["to"], cook=bool(req.get("cook", True)))
    Path(req["out"]).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return req["out"]
