"""Houdini-side collector for HDA interface contracts (`ankr hda`).

Reads HDA *definitions* straight from library files via
`hou.hda.definitionsInFile` — no install, no instance, no scene mutation
(G3 holds without a carve-out). Optionally inspects live instances of the
installed types for definition divergence.

Runs under any Houdini Python (hython or an interactive session). It imports
nothing from `ankr` and only the standard library besides `hou`, so it is
safe on Houdini builds whose Python lacks PyYAML/pydantic.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

_MULTIPARM_FOLDER_TYPES = {"MultiparmBlock", "ScrollingMultiparmBlock", "TabbedMultiparmBlock"}
_IO_LABEL_RE = re.compile(r'^\s*(input|output)label\s+(\d+)\s+"((?:[^"\\]|\\.)*)"', re.M)


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _jsonable(value):
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def serialize_parm_template(pt) -> dict:
    """Portable dict for one hou.ParmTemplate (recurses into folders)."""
    ptype = pt.type().name()
    info: dict = {"name": pt.name(), "label": pt.label(), "type": ptype}
    n = _safe(pt.numComponents)
    if n is not None:
        info["num_components"] = n
    if hasattr(pt, "defaultValue"):
        dv = _safe(pt.defaultValue)
        if dv is not None:
            info["default"] = _jsonable(dv)
    if hasattr(pt, "menuItems"):
        items = _safe(pt.menuItems, ())
        if items:
            info["menu_items"] = list(items)
    cb = _safe(pt.scriptCallback, "")
    if cb:
        info["callback"] = cb
        lang = _safe(lambda: pt.scriptCallbackLanguage().name())
        if lang:
            info["callback_language"] = lang
    conds = _safe(pt.conditionals, {}) or {}
    if conds:
        info["conditionals"] = {k.name(): v for k, v in conds.items()}
    if _safe(pt.isHidden, False):
        info["hidden"] = True
    help_text = _safe(pt.help, "")
    if help_text:
        info["help"] = help_text
    if ptype == "Folder":
        ftype = _safe(lambda: pt.folderType().name(), "")
        info["folder_type"] = ftype
        info["multiparm"] = ftype in _MULTIPARM_FOLDER_TYPES
        info["children"] = [serialize_parm_template(c) for c in _safe(pt.parmTemplates, ())]
    return info


def parse_io_labels(dialog_script: str) -> dict:
    """Extract `inputlabel N "..."` / `outputlabel N "..."` from a DialogScript."""
    labels: dict = {"input": {}, "output": {}}
    for kind, idx, text in _IO_LABEL_RE.findall(dialog_script or ""):
        labels[kind][int(idx)] = text.replace('\\"', '"')
    return {k: [v[i] for i in sorted(v)] for k, v in labels.items()}


def serialize_definition(definition) -> dict:
    """Portable contract dict for one hou.HDADefinition."""
    sections = _safe(definition.sections, {}) or {}
    section_sizes = {name: _safe(lambda s=s: s.size(), 0) for name, s in sections.items()}

    def _section_text(name: str) -> str | None:
        sec = sections.get(name)
        return _safe(sec.contents) if sec is not None else None

    io = parse_io_labels(_section_text("DialogScript") or "")
    try:  # raises "Node type is not installed" for uninstalled definitions
        parms = [serialize_parm_template(pt) for pt in definition.parmTemplateGroup().parmTemplates()]
        parms_error = None
    except Exception as e:
        parms, parms_error = [], f"{type(e).__name__}: {e}".strip()
    return {
        "type_name": definition.nodeTypeName(),
        "category": _safe(lambda: definition.nodeTypeCategory().name(), ""),
        "label": _safe(definition.description, ""),
        "version": _safe(definition.version, ""),
        "library": _safe(definition.libraryFilePath, ""),
        "modified_time": _safe(definition.modificationTime, 0),
        "min_inputs": _safe(definition.minNumInputs, 0),
        "max_inputs": _safe(definition.maxNumInputs, 0),
        "max_outputs": _safe(definition.maxNumOutputs, 1),
        "input_labels": io["input"],
        "output_labels": io["output"],
        "parms": parms,
        "parms_error": parms_error,
        "sections": section_sizes,
        "python_module": _section_text("PythonModule"),
        "comment": _safe(definition.comment, ""),
    }


def live_instances(category: str, type_name: str) -> list[dict]:
    """Instances of an installed type in the current session (read-only)."""
    import hou

    cat = _safe(lambda: hou.nodeTypeCategories()[category])
    node_type = _safe(lambda: hou.nodeType(cat, type_name)) if cat else None
    if node_type is None:
        return []
    out = []
    for node in _safe(node_type.instances, ()) or ():
        out.append({
            "path": node.path(),
            "matches_definition": bool(_safe(node.matchesCurrentDefinition, True)),
            "locked": bool(_safe(node.isLockedHDA, True)),
        })
    return out


def collect_contracts(library_files: list[str], *, include_live: bool = False, install: bool = False) -> dict:
    """Read every definition in `library_files`. Never raises per file.

    Parameter templates are only readable for *installed* definitions. Pass
    `install=True` from a throwaway hython session (what `ankr hda scan` does);
    never from a user's live session, where installing changes its state.
    """
    import hou

    contracts: list[dict] = []
    errors: list[dict] = []
    for lib in library_files:
        try:
            if install:
                hou.hda.installFile(str(lib))
            definitions = hou.hda.definitionsInFile(str(lib))
        except Exception as e:  # unreadable / unlicensed file
            errors.append({"library": str(lib), "error": f"{type(e).__name__}: {e}"})
            continue
        for d in definitions:
            try:
                c = serialize_definition(d)
            except Exception as e:
                errors.append({"library": str(lib), "error": f"{type(e).__name__}: {e}"})
                continue
            if include_live:
                c["instances"] = live_instances(c["category"], c["type_name"])
            contracts.append(c)
    return {
        "houdini_version": _safe(hou.applicationVersionString, ""),
        "live": include_live,
        "contracts": contracts,
        "errors": errors,
    }


def dump_contracts(request_path: str) -> str:
    """Entry for hython: read `{libraries, out, include_live, install}` JSON, write the dump."""
    req = json.loads(Path(request_path).read_text(encoding="utf-8"))
    result = collect_contracts(req["libraries"], include_live=bool(req.get("include_live")),
                               install=bool(req.get("install")))
    Path(req["out"]).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return req["out"]
