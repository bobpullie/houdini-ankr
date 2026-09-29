"""HDA interface contracts — checks, drift diff, and markdown rendering.

Pure Python (no `hou`). Input is the dump produced by `ankr.hda_runtime`.

A *contract* is what downstream users of an HDA depend on: its inputs and
outputs, its parameter names/types/defaults, and the callbacks that make its
buttons work. Checks catch definition-level defects that only surface on a
*fresh* instance; the diff flags breaking changes between two scans.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, asdict
from datetime import datetime

ERROR, WARNING, INFO = "error", "warning", "info"
BREAKING, CHANGE = "breaking", "change"

_VALUE_PARM_TYPES = {"Int", "Float", "String", "Toggle", "Menu", "Ramp", "Data", "Button"}
_MODULE_CALL_RE = re.compile(r"(?:hdaModule\(\)|phm\(\))\s*\.\s*([A-Za-z_]\w*)")
_PARM_LITERAL_RE = re.compile(
    r"\.(?:parm|evalParm|parmTuple|evalParmTuple)\(\s*[rbuf]?[\"']([^\"']+)[\"']\s*\)")
_COND_TOKEN_RE = re.compile(r"([A-Za-z_][\w#]*)\s*(?:==|!=|<=|>=|<|>|=~)")


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    message: str


@dataclass(frozen=True)
class Change:
    kind: str
    message: str


# ---------------------------------------------------------------------------
# Parameter helpers
# ---------------------------------------------------------------------------


def iter_parms(parms: list[dict], path: tuple[str, ...] = ()):
    """Yield `(folder_path, parm)` depth-first, folders included."""
    for p in parms:
        yield path, p
        if p.get("type") == "Folder":
            yield from iter_parms(p.get("children", []), path + (p.get("label") or p["name"],))


def value_parms(contract: dict) -> dict[str, dict]:
    """Name → parm for every non-folder parm, plus multiparm count parms."""
    out: dict[str, dict] = {}
    for _, p in iter_parms(contract.get("parms", [])):
        if p.get("type") in ("Folder", "FolderSet"):
            if p.get("multiparm"):
                out[p["name"]] = p
            continue
        if p.get("type") in ("Separator", "Label"):
            continue
        out[p["name"]] = p
    return out


def _parm_name_matcher(names: set[str]):
    """Match literal names, and multiparm instances (`item#` ↔ `item3`)."""
    patterns = [re.compile("^" + re.escape(n).replace("\\#", r"\d+") + "$") for n in names if "#" in n]

    def known(name: str) -> bool:
        if name in names:
            return True
        return any(p.match(name) for p in patterns)

    return known


def module_functions(source: str | None) -> tuple[set[str], str | None]:
    """Top-level names defined by a PythonModule, and a syntax error if any."""
    if not source:
        return set(), None
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return set(), f"line {e.lineno}: {e.msg}"
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(t.id for t in targets if isinstance(t, ast.Name))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
    return names, None


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def check_contract(contract: dict, *, duplicate_libraries: list[str] | None = None) -> list[Finding]:
    """Definition-level defects that a fresh instance would expose."""
    findings: list[Finding] = []
    parms = value_parms(contract)
    known = _parm_name_matcher(set(parms))

    if contract.get("parms_error"):
        findings.append(Finding(
            "parms-unreadable", WARNING,
            f"Parameter templates could not be read ({contract['parms_error']}); "
            "parameter checks skipped. Scan with the library installed."))
        parms, known = {}, None
    elif not parms:
        findings.append(Finding(
            "no-parameters", WARNING,
            "Definition has 0 parameters. If the working instance shows parameters, the "
            "definition was updated without its parm template group — new instances will be empty."))

    functions, syntax_error = module_functions(contract.get("python_module"))
    if syntax_error:
        findings.append(Finding("pymodule-syntax", ERROR, f"PythonModule does not parse ({syntax_error})."))

    for name, p in parms.items():
        cb = p.get("callback", "")
        if cb and p.get("callback_language", "Python") == "Python" and not syntax_error:
            for fn in _MODULE_CALL_RE.findall(cb):
                if fn not in functions:
                    where = "PythonModule" if contract.get("python_module") else "missing PythonModule"
                    findings.append(Finding(
                        "callback-missing-function", ERROR,
                        f"`{name}` callback calls `{fn}()` which is not defined in {where}."))
        for cond_type, expr in (p.get("conditionals") or {}).items():
            for ref in _COND_TOKEN_RE.findall(expr):
                if known and not known(ref):
                    findings.append(Finding(
                        "condition-unknown-parm", WARNING,
                        f"`{name}` {cond_type} condition references unknown parm `{ref}`."))

    source = (contract.get("python_module") or "") if known else ""
    seen: set[str] = set()
    for line in source.splitlines():
        if ".node(" in line or ".parent(" in line:
            continue  # likely a child/other node's parm — out of this contract
        for ref in _PARM_LITERAL_RE.findall(line):
            if "{" in ref or "%" in ref or ref in seen or known(ref):
                continue
            seen.add(ref)
            findings.append(Finding(
                "pymodule-unknown-parm", WARNING,
                f"PythonModule reads parm `{ref}` which the definition does not declare."))

    if duplicate_libraries:
        findings.append(Finding(
            "duplicate-type", WARNING,
            "Type is defined in several libraries (load order decides which wins): "
            + ", ".join(duplicate_libraries)))

    diverged = [i["path"] for i in contract.get("instances", []) if not i.get("matches_definition", True)]
    if diverged:
        findings.append(Finding(
            "instance-diverged", WARNING,
            "Instances no longer match the definition (edits there will not propagate): "
            + ", ".join(diverged)))
    return findings


def check_all(contracts: list[dict]) -> dict[str, list[Finding]]:
    libs_by_type: dict[str, list[str]] = {}
    for c in contracts:
        libs_by_type.setdefault(c["type_name"], []).append(c.get("library", ""))
    return {
        c["type_name"]: check_contract(
            c, duplicate_libraries=libs_by_type[c["type_name"]] if len(libs_by_type[c["type_name"]]) > 1 else None)
        for c in contracts
    }


# ---------------------------------------------------------------------------
# Drift diff
# ---------------------------------------------------------------------------


def diff_contract(old: dict, new: dict) -> list[Change]:
    """What changed between two scans of the same type, graded for consumers."""
    changes: list[Change] = []
    op, np_ = value_parms(old), value_parms(new)
    for name in sorted(set(op) - set(np_)):
        changes.append(Change(BREAKING, f"parm `{name}` removed"))
    for name in sorted(set(np_) - set(op)):
        changes.append(Change(CHANGE, f"parm `{name}` added"))
    for name in sorted(set(op) & set(np_)):
        a, b = op[name], np_[name]
        if a.get("type") != b.get("type") or a.get("num_components") != b.get("num_components"):
            changes.append(Change(BREAKING, f"parm `{name}` type {a.get('type')}[{a.get('num_components')}]"
                                            f" → {b.get('type')}[{b.get('num_components')}]"))
        removed_items = set(a.get("menu_items", [])) - set(b.get("menu_items", []))
        if removed_items:
            changes.append(Change(BREAKING, f"parm `{name}` menu items removed: {sorted(removed_items)}"))
        if a.get("default") != b.get("default"):
            changes.append(Change(CHANGE, f"parm `{name}` default {a.get('default')!r} → {b.get('default')!r}"))
    if new.get("min_inputs", 0) > old.get("min_inputs", 0):
        changes.append(Change(BREAKING, f"min inputs {old.get('min_inputs')} → {new.get('min_inputs')}"))
    if new.get("max_inputs", 0) < old.get("max_inputs", 0):
        changes.append(Change(BREAKING, f"max inputs {old.get('max_inputs')} → {new.get('max_inputs')}"))
    if new.get("max_outputs", 1) < old.get("max_outputs", 1):
        changes.append(Change(BREAKING, f"outputs {old.get('max_outputs')} → {new.get('max_outputs')}"))
    if old.get("python_module") != new.get("python_module"):
        changes.append(Change(CHANGE, "PythonModule changed"))
    return changes


def diff_all(old: list[dict], new: list[dict]) -> dict[str, list[Change]]:
    o = {c["type_name"]: c for c in old}
    n = {c["type_name"]: c for c in new}
    out: dict[str, list[Change]] = {}
    for t in sorted(set(o) | set(n)):
        if t not in n:
            out[t] = [Change(BREAKING, "type no longer found in scanned libraries")]
        elif t not in o:
            out[t] = [Change(CHANGE, "new type")]
        else:
            ch = diff_contract(o[t], n[t])
            if ch:
                out[t] = ch
    return out


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def contract_slug(type_name: str) -> str:
    return re.sub(r"[^\w.-]+", "__", type_name).strip("_")


def _fmt_default(p: dict) -> str:
    d = p.get("default")
    if d is None:
        return ""
    if isinstance(d, list) and len(d) == 1:
        d = d[0]
    text = repr(d) if isinstance(d, str) else str(d)
    return text if len(text) <= 40 else text[:37] + "..."


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _parm_notes(p: dict) -> str:
    notes = []
    if p.get("multiparm"):
        notes.append("multiparm")
    if p.get("menu_items"):
        items = p["menu_items"]
        notes.append("menu: " + ", ".join(items[:6]) + (" …" if len(items) > 6 else ""))
    if p.get("callback"):
        notes.append("callback")
    for k, v in (p.get("conditionals") or {}).items():
        notes.append(f"{k}: `{v}`")
    if p.get("hidden"):
        notes.append("hidden")
    return "; ".join(notes)


def render_contract_md(contract: dict, findings: list[Finding], changes: list[Change] | None = None) -> str:
    c = contract
    functions, _ = module_functions(c.get("python_module"))
    modified = datetime.fromtimestamp(c.get("modified_time") or 0).strftime("%Y-%m-%d %H:%M")
    lines = [
        "---",
        f"type: {c['type_name']}",
        f"category: {c.get('category', '')}",
        f"library: {c.get('library', '')}",
        f"modified: {modified}",
        f"errors: {sum(f.severity == ERROR for f in findings)}",
        f"warnings: {sum(f.severity == WARNING for f in findings)}",
        "---",
        "",
        f"# {c.get('label') or c['type_name']}",
        "",
        f"`{c['type_name']}` · {c.get('category', '')} · inputs {c.get('min_inputs', 0)}–{c.get('max_inputs', 0)}"
        f" · outputs {c.get('max_outputs', 1)} · {len(value_parms(c))} parms",
        "",
    ]
    if c.get("comment"):
        lines += [c["comment"].strip(), ""]

    lines += ["## Findings", ""]
    lines += [f"- **{f.severity}** `{f.code}` — {f.message}" for f in findings] or ["- none"]
    lines.append("")
    if changes:
        lines += ["## Changes since last scan", ""]
        lines += [f"- **{ch.kind}** — {ch.message}" for ch in changes]
        lines.append("")

    lines += ["## Inputs / outputs", ""]
    for kind, labels, count in (("in", c.get("input_labels", []), c.get("max_inputs", 0)),
                                ("out", c.get("output_labels", []), c.get("max_outputs", 1))):
        for i in range(count):
            label = labels[i] if i < len(labels) else ""
            lines.append(f"- {kind} {i}: {label or '(unlabeled)'}")
    lines.append("")

    lines += ["## Parameters", "", "| folder | name | label | type | default | notes |", "|---|---|---|---|---|---|"]
    for folder, p in iter_parms(c.get("parms", [])):
        if p.get("type") == "Folder" and not p.get("multiparm"):
            continue
        ptype = p.get("type", "")
        if p.get("num_components", 1) not in (None, 1) and ptype in _VALUE_PARM_TYPES:
            ptype += f"[{p['num_components']}]"
        lines.append(f"| {_cell(' / '.join(folder))} | `{p['name']}` | {_cell(p.get('label', ''))} | {ptype} "
                     f"| {_cell(_fmt_default(p))} | {_cell(_parm_notes(p))} |")
    lines.append("")

    callbacks = [(n, p["callback"]) for n, p in value_parms(c).items() if p.get("callback")]
    if callbacks:
        lines += ["## Callbacks", ""]
        lines += [f"- `{n}` → `{_cell(cb)}`" for n, cb in callbacks]
        lines.append("")
    if functions:
        lines += ["## PythonModule", "", ", ".join(f"`{f}`" for f in sorted(functions)), ""]
    if c.get("instances"):
        lines += ["## Live instances", ""]
        lines += [f"- `{i['path']}`" + ("" if i.get("matches_definition", True) else " — **diverged**")
                  for i in c["instances"]]
        lines.append("")
    lines += ["## Sections", "", ", ".join(f"`{k}` ({v} B)" for k, v in sorted(c.get("sections", {}).items())), ""]
    return "\n".join(lines)


def render_index_md(contracts: list[dict], findings: dict[str, list[Finding]],
                    changes: dict[str, list[Change]], *, houdini_version: str, errors: list[dict]) -> str:
    total_e = sum(f.severity == ERROR for fs in findings.values() for f in fs)
    total_w = sum(f.severity == WARNING for fs in findings.values() for f in fs)
    breaking = sum(ch.kind == BREAKING for chs in changes.values() for ch in chs)
    lines = [
        "# HDA contract registry",
        "",
        f"{len(contracts)} definitions · {total_e} errors · {total_w} warnings · "
        f"{breaking} breaking changes since last scan · Houdini {houdini_version}",
        "",
        "| type | category | parms | in | out | E | W | changes | modified |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for c in sorted(contracts, key=lambda c: c["type_name"].lower()):
        fs = findings.get(c["type_name"], [])
        chs = changes.get(c["type_name"], [])
        ch_txt = (f"**{sum(x.kind == BREAKING for x in chs)} breaking**" if any(x.kind == BREAKING for x in chs)
                  else (str(len(chs)) if chs else ""))
        modified = datetime.fromtimestamp(c.get("modified_time") or 0).strftime("%Y-%m-%d")
        lines.append(
            f"| [{c['type_name']}]({contract_slug(c['type_name'])}.md) | {c.get('category', '')} "
            f"| {len(value_parms(c))} | {c.get('max_inputs', 0)} | {c.get('max_outputs', 1)} "
            f"| {sum(f.severity == ERROR for f in fs) or ''} | {sum(f.severity == WARNING for f in fs) or ''} "
            f"| {ch_txt} | {modified} |")
    removed = [t for t, chs in changes.items() if any("no longer found" in x.message for x in chs)]
    if removed:
        lines += ["", "## Removed since last scan", ""] + [f"- `{t}`" for t in removed]
    if errors:
        lines += ["", "## Unreadable libraries", ""] + [f"- `{e['library']}` — {_cell(e['error'])}" for e in errors]
    return "\n".join(lines) + "\n"


def findings_to_json(findings: dict[str, list[Finding]]) -> dict:
    return {t: [asdict(f) for f in fs] for t, fs in findings.items()}
