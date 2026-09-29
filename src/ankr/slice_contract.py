"""Network slice analysis — interface contract, per-node attribute lifecycle, checks, drift.

Pure Python (no `hou`). Input is the dump produced by `ankr.slice_runtime`.

The *contract* of a slice is what it takes from the geometry entering it and
what it hands on at its exit:

- **requires** — entry attributes/groups the slice actually reads (evidence:
  VEX in wrangles, `@attr` in expression parms such as group expressions,
  attribute/group names in string parms), excluding anything the slice
  created itself upstream of the reader.
- **provides** — attributes/groups present at the exit but not at the entry.
- **removes** — attributes/groups of the main stream (wired into FROM) gone at the exit.
- **retyped** — present at both ends with a different storage type or size.

Requirements are evidence-based: a node that consumes an attribute without
naming it (e.g. a hard-coded `Cd` inside a compiled SOP) is not seen.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from .vex_analyzer import analyze_vex

ERROR, WARNING, INFO = "error", "warning", "info"
BREAKING, CHANGE = "breaking", "change"

ATTRIB_CLASSES = ("point", "prim", "vertex", "detail")
GROUP_CLASSES = ("point", "prim", "edge", "vertex")
# VEX globals / implicit bindings that are never geometry attributes worth tracking
VEX_BUILTINS = {
    "P", "ptnum", "primnum", "vtxnum", "numpt", "numprim", "numvtx", "elemnum", "numelem",
    "Frame", "Time", "TimeInc", "SimTime", "SimFrame",
}


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    message: str
    node: str = ""


@dataclass(frozen=True)
class Change:
    kind: str
    message: str


# ---------------------------------------------------------------------------
# Signature helpers
# ---------------------------------------------------------------------------


def attrib_map(sig: dict | None) -> dict[str, list]:
    """`class:name` → [type, size]."""
    if not sig:
        return {}
    return {f"{cls}:{name}": v for cls in ATTRIB_CLASSES for name, v in sig.get("attribs", {}).get(cls, {}).items()}


def group_set(sig: dict | None) -> set[str]:
    if not sig:
        return set()
    return {f"{cls}:{g}" for cls in GROUP_CLASSES for g in sig.get("groups", {}).get(cls, [])}


def _names(keys) -> set[str]:
    return {k.split(":", 1)[1] for k in keys}


def _union_sig(sigs: list[dict | None]) -> tuple[dict[str, list], set[str]]:
    attrs: dict[str, list] = {}
    groups: set[str] = set()
    for s in sigs:
        attrs.update(attrib_map(s))
        groups |= group_set(s)
    return attrs, groups


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def analyze(dump: dict) -> dict:
    """Derive contract, per-node lifecycle, and findings from a slice dump."""
    nodes = dump.get("nodes", [])
    cooked = bool(dump.get("cooked"))
    by_path = {n["path"]: n for n in nodes}
    entry_by_wire = {(e["into"], e["input_index"]): e for e in dump.get("entries", [])}
    findings: list[Finding] = []

    entry_attrs, entry_groups = _union_sig([e.get("geometry") for e in dump.get("entries", [])])
    # "removes" is judged on the main stream (wires into FROM); side inputs that a
    # node simply does not pass on were never part of the slice's stream.
    main_attrs, main_groups = _union_sig([e.get("geometry") for e in dump.get("entries", []) if e.get("via_from")])
    exit_sig = by_path.get(dump.get("to", ""), {}).get("geometry")
    exit_attrs, exit_groups = attrib_map(exit_sig), group_set(exit_sig)

    created_attr_names: set[str] = set()
    created_group_names: set[str] = set()
    requires: dict[str, set[str]] = {}          # "attrib:name" / "group:name" → reader nodes
    walk: list[dict] = []

    for n in nodes:
        input_sigs = []
        for idx, src in enumerate(n.get("inputs", [])):
            if src is None:
                continue
            if src in by_path:
                input_sigs.append(by_path[src].get("geometry"))
            elif (n["path"], idx) in entry_by_wire:
                input_sigs.append(entry_by_wire[(n["path"], idx)].get("geometry"))
        in_attrs, in_groups = _union_sig(input_sigs)
        # Lifecycle compares against the stream the node passes on: its first input,
        # except for merges, which pass on every input.
        merges = n.get("type", "").startswith("merge")
        base_attrs, base_groups = (in_attrs, in_groups) if merges else _union_sig(input_sigs[:1])
        out_attrs, out_groups = attrib_map(n.get("geometry")), group_set(n.get("geometry"))
        in_names, in_group_names = _names(in_attrs), _names(in_groups)

        vex = analyze_vex(n.get("vex") or "")
        expr_reads: set[str] = set()
        for text in (n.get("expressions") or {}).values():
            expr_reads |= set(analyze_vex(text)["reads"])
        all_reads = set(vex["reads"]) | expr_reads
        attr_reads = {r for r in all_reads if not r.startswith(("group_", "opinput")) and r not in VEX_BUILTINS}
        group_reads = {r[len("group_"):] for r in all_reads if r.startswith("group_")} | set(vex["groups_read"])

        ref_attrs: set[str] = set()
        ref_groups: set[str] = set()
        for parm, tokens in (n.get("name_refs") or {}).items():
            target = ref_groups if "group" in parm.lower() else ref_attrs
            target.update(tokens)

        if cooked and n.get("geometry") is not None:
            for r in sorted(attr_reads - in_names - set(vex["writes"])):
                findings.append(Finding(
                    "vex-reads-missing", WARNING,
                    f"VEX reads `@{r}` but no input carries that attribute (it evaluates to zero/empty).",
                    n["path"]))
            for name in (attr_reads | (ref_attrs & in_names)) - created_attr_names - {"P"}:
                for key in (k for k in entry_attrs if k.split(":", 1)[1] == name):
                    requires.setdefault(key, set()).add(n["name"])
            for g in (group_reads | (ref_groups & in_group_names)) - created_group_names:
                for key in (k for k in entry_groups if k.split(":", 1)[1] == g):
                    requires.setdefault(f"group {key}", set()).add(n["name"])

        added = sorted(set(out_attrs) - set(base_attrs)) if cooked else []
        removed = sorted(set(base_attrs) - set(out_attrs)) if cooked and input_sigs else []
        g_added = sorted(out_groups - base_groups) if cooked else []
        g_removed = sorted(base_groups - out_groups) if cooked and input_sigs else []
        created_attr_names |= _names(added)
        created_group_names |= _names(g_added)

        for err in n.get("errors") or []:
            findings.append(Finding("cook-error", ERROR, err.strip().splitlines()[0], n["path"]))
        for ref in n.get("external_refs") or []:
            findings.append(Finding(
                "external-ref", WARNING,
                f"`{ref['parm']}` references `{ref['target']}` outside the slice ({ref['kind']}) — hidden dependency.",
                n["path"]))
        if (n.get("flags") or {}).get("bypass"):
            findings.append(Finding("bypassed", INFO, "Node is bypassed.", n["path"]))

        counts = ((n.get("geometry") or {}).get("counts") or {})
        walk.append({
            "path": n["path"], "name": n["name"], "type": n["type"], "hda_library": n.get("hda_library", ""),
            "flags": n.get("flags", {}), "points": counts.get("points"), "prims": counts.get("prims"),
            "added": added, "removed": removed, "groups_added": g_added, "groups_removed": g_removed,
            "reads": sorted(attr_reads), "vex_writes": sorted(vex["writes"]),
            "non_default_parms": n.get("non_default_parms", {}), "vex": n.get("vex", ""),
        })

    for e in dump.get("entries", []):
        if not e.get("via_from"):
            findings.append(Finding(
                "side-input", INFO,
                f"Input {e['input_index']} is wired from `{e['source']}` outside the slice.", e["into"]))
    if not cooked:
        findings.append(Finding("not-cooked", INFO,
                                "Collected without cooking — attribute contract and lifecycle unavailable."))
    elif exit_sig is not None:
        entry_pts = sum(((e.get("geometry") or {}).get("counts") or {}).get("points") or 0
                        for e in dump.get("entries", []))
        exit_counts = exit_sig.get("counts") or {}
        if entry_pts and not exit_counts.get("points") and not exit_counts.get("prims"):
            findings.append(Finding("empty-output", WARNING, "Slice outputs empty geometry from non-empty input.",
                                    dump.get("to", "")))

    both = set(entry_attrs) & set(exit_attrs)
    return {
        "from": dump.get("from"), "to": dump.get("to"), "network": dump.get("network"),
        "hip": dump.get("hip"), "houdini_version": dump.get("houdini_version"), "cooked": cooked,
        "node_count": len(nodes),
        "node_types": [n["type"] for n in nodes],
        "requires": {k: sorted(v) for k, v in sorted(requires.items())},
        "provides": {k: exit_attrs[k] for k in sorted(set(exit_attrs) - set(entry_attrs))},
        "removes": {k: main_attrs[k] for k in sorted(set(main_attrs) - set(exit_attrs))},
        "retyped": {k: [entry_attrs[k], exit_attrs[k]] for k in sorted(both) if entry_attrs[k] != exit_attrs[k]},
        "groups_provides": sorted(exit_groups - entry_groups),
        "groups_removes": sorted(main_groups - exit_groups),
        "entries": [{k: e[k] for k in ("into", "input_index", "source", "via_from")}
                    for e in dump.get("entries", [])],
        "walk": walk,
        "findings": [asdict(f) for f in findings],
    }


# ---------------------------------------------------------------------------
# Drift
# ---------------------------------------------------------------------------


def diff_analysis(old: dict, new: dict) -> list[Change]:
    changes: list[Change] = []
    for k in sorted(set(new["requires"]) - set(old["requires"])):
        changes.append(Change(BREAKING, f"now requires `{k}` from its input"))
    for k in sorted(set(old["requires"]) - set(new["requires"])):
        changes.append(Change(CHANGE, f"no longer requires `{k}`"))
    for k in sorted(set(old["provides"]) - set(new["provides"])):
        changes.append(Change(BREAKING, f"no longer provides `{k}`"))
    for k in sorted(set(new["provides"]) - set(old["provides"])):
        changes.append(Change(CHANGE, f"now provides `{k}`"))
    for k in sorted(set(old["provides"]) & set(new["provides"])):
        if old["provides"][k] != new["provides"][k]:
            changes.append(Change(BREAKING, f"`{k}` type {old['provides'][k]} → {new['provides'][k]}"))
    for g in sorted(set(old["groups_provides"]) - set(new["groups_provides"])):
        changes.append(Change(BREAKING, f"no longer provides group `{g}`"))
    for g in sorted(set(new["groups_provides"]) - set(old["groups_provides"])):
        changes.append(Change(CHANGE, f"now provides group `{g}`"))
    if old.get("node_types") != new.get("node_types"):
        changes.append(Change(CHANGE, f"node sequence changed ({old.get('node_count')} → {new.get('node_count')} nodes)"))
    return changes


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def _cell(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _fmt_keys(keys) -> str:
    return ", ".join(f"`{k}`" for k in keys) if keys else "—"


def _fmt_parms(parms: dict, limit: int = 6) -> str:
    items = []
    for k, v in list(parms.items())[:limit]:
        v = v.get("expr") if isinstance(v, dict) else v
        text = str(v)
        items.append(f"{k}={text if len(text) <= 30 else text[:27] + '...'}")
    more = len(parms) - limit
    return ", ".join(items) + (f" (+{more})" if more > 0 else "")


def render_slice_md(a: dict, changes: list[Change] | None = None, *, vex_line_limit: int = 40) -> str:
    fs = a["findings"]
    lines = [
        "---",
        f"from: {a['from']}",
        f"to: {a['to']}",
        f"network: {a['network']}",
        f"hip: {a.get('hip') or ''}",
        f"houdini: {a.get('houdini_version') or ''}",
        f"nodes: {a['node_count']}",
        f"cooked: {str(a['cooked']).lower()}",
        f"errors: {sum(f['severity'] == ERROR for f in fs)}",
        f"warnings: {sum(f['severity'] == WARNING for f in fs)}",
        "---",
        "",
        f"# Slice `{a['from'].rsplit('/', 1)[-1]}` → `{a['to'].rsplit('/', 1)[-1]}`",
        "",
        f"`{a['network']}` · {a['node_count']} nodes",
        "",
        "## Contract",
        "",
        "| | |",
        "|---|---|",
        "| **requires** (read from input) | "
        + (", ".join(f"`{k}` ← {', '.join(v)}" for k, v in a["requires"].items()) or "—") + " |",
        f"| **provides** (new at exit) | {_fmt_keys(a['provides'])} |",
        f"| **removes** (input attribs gone at exit) | {_fmt_keys(a['removes'])} |",
        f"| **retyped** | {_fmt_keys(a['retyped'])} |",
        f"| **groups provided** | {_fmt_keys(a['groups_provides'])} |",
        f"| **groups removed** | {_fmt_keys(a['groups_removes'])} |",
        "",
        "Inputs: " + ("; ".join(f"`{e['source']}` → `{e['into'].rsplit('/', 1)[-1]}`[{e['input_index']}]"
                                + ("" if e["via_from"] else " *(side)*") for e in a["entries"]) or "none"),
        "",
        "## Findings",
        "",
    ]
    lines += [f"- **{f['severity']}** `{f['code']}`" + (f" `{f['node'].rsplit('/', 1)[-1]}`" if f["node"] else "")
              + f" — {f['message']}" for f in fs] or ["- none"]
    lines.append("")
    if changes:
        lines += ["## Changes since last scan", ""] + [f"- **{c.kind}** — {c.message}" for c in changes] + [""]

    lines += ["## Node walk", "", "| # | node | type | pts / prims | + attribs | − attribs | ± groups | notes |",
              "|---|---|---|---|---|---|---|---|"]
    for i, w in enumerate(a["walk"], 1):
        flags = [k for k, v in (w["flags"] or {}).items() if v and k in ("bypass", "lock", "display")]
        notes = []
        if w["hda_library"]:
            notes.append("HDA")
        if flags:
            notes.append("/".join(flags))
        if w["reads"]:
            notes.append("reads " + ", ".join(f"@{r}" for r in w["reads"]))
        if w["non_default_parms"] and not w["vex"]:
            notes.append(_fmt_parms(w["non_default_parms"]))
        groups = " ".join([f"+{g}" for g in w["groups_added"]] + [f"−{g}" for g in w["groups_removed"]])
        counts = "" if w["points"] is None else f"{w['points']} / {w['prims']}"
        lines.append(f"| {i} | `{w['name']}` | {w['type']} | {counts} | {_cell(', '.join(w['added']))} "
                     f"| {_cell(', '.join(w['removed']))} | {_cell(groups)} | {_cell('; '.join(notes))} |")
    lines.append("")

    wrangles = [w for w in a["walk"] if w["vex"]]
    if wrangles:
        lines += ["## VEX", ""]
        for w in wrangles:
            code = w["vex"].rstrip().splitlines()
            shown = code[:vex_line_limit]
            lines += [f"### `{w['name']}`", "", "```c", *shown]
            if len(code) > vex_line_limit:
                lines.append(f"// … {len(code) - vex_line_limit} more lines")
            lines += ["```", ""]
    return "\n".join(lines)


def render_slices_index(analyses: dict[str, dict]) -> str:
    lines = ["# Network slices", "", "| slice | network | nodes | requires | provides | E | W |",
             "|---|---|---|---|---|---|---|"]
    for name, a in sorted(analyses.items()):
        fs = a.get("findings", [])
        lines.append(
            f"| [{name}]({name}/slice.md) | `{a.get('network')}` | {a.get('node_count')} "
            f"| {len(a.get('requires', {}))} | {len(a.get('provides', {}))} "
            f"| {sum(f['severity'] == ERROR for f in fs) or ''} | {sum(f['severity'] == WARNING for f in fs) or ''} |")
    return "\n".join(lines) + "\n"
