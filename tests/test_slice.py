"""Tests for `ankr slice` — analysis, drift, markdown, graph walk, CLI render."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import yaml
from typer.testing import CliRunner

from ankr import slice_contract as sc
from ankr import slice_runtime
from ankr.cli import app
from ankr.commands.slice import render_slice, slice_name


def _sig(point=None, prim=None, groups=None, pts=8, prims=6) -> dict:
    return {
        "attribs": {"point": {"P": ["Float", 3], **(point or {})}, "prim": prim or {}, "vertex": {}, "detail": {}},
        "groups": {"point": [], "prim": groups or [], "edge": [], "vertex": []},
        "counts": {"points": pts, "prims": prims},
    }


def _node(name, inputs, geometry, **kw) -> dict:
    return {"path": f"/obj/geo1/{name}", "name": name, "type": kw.pop("type", "null"), "hda_library": "",
            "inputs": inputs, "flags": kw.pop("flags", {}), "non_default_parms": kw.pop("parms", {}),
            "name_refs": kw.pop("name_refs", {}), "expressions": kw.pop("expressions", {}),
            "external_refs": kw.pop("external_refs", []), "vex": kw.pop("vex", ""),
            "errors": kw.pop("errors", []), "warnings": [], "geometry": geometry}


def _dump() -> dict:
    entry = _sig(point={"weight": ["Float", 1], "id": ["Int", 1]}, groups=["base"])
    a = _node("A", ["/obj/geo1/src"], _sig(point={"weight": ["Float", 1], "id": ["Int", 1],
                                                 "mask": ["Float", 1]}, groups=["base"]),
              type="attribwrangle", vex="f@mask = @weight > 0;")
    g = _node("grp", ["/obj/geo1/A"], _sig(point={"weight": ["Float", 1], "id": ["Int", 1], "mask": ["Float", 1]},
                                         groups=["base", "top"]),
              type="groupexpression", expressions={"snippet1": "@mask > 0"}, parms={"groupname1": "top"})
    b = _node("B", ["/obj/geo1/grp"], _sig(point={"weight": ["Float", 1], "mask": ["Float", 1],
                                                  "Cd": ["Float", 3]}, groups=["top"]),
              type="attribwrangle", vex="v@Cd = set(@mask, @missing, 0);", name_refs={"group": ["base"]})
    return {"from": "/obj/geo1/A", "to": "/obj/geo1/B", "network": "/obj/geo1", "hip": "x.hip",
            "houdini_version": "22.0", "cooked": True, "nodes": [a, g, b],
            "entries": [{"into": "/obj/geo1/A", "input_index": 0, "source": "/obj/geo1/src",
                         "via_from": True, "geometry": entry}]}


# ---------------------------------------------------------------------------
# analyze
# ---------------------------------------------------------------------------


def test_contract_requires_provides_removes() -> None:
    a = sc.analyze(_dump())
    assert a["requires"] == {"group prim:base": ["B"], "point:weight": ["A"]}
    assert set(a["provides"]) == {"point:Cd", "point:mask"}
    assert set(a["removes"]) == {"point:id"}
    assert a["groups_provides"] == ["prim:top"] and a["groups_removes"] == ["prim:base"]


def test_attribute_created_inside_is_not_required() -> None:
    # `mask` is read by grp and B but created by A — never a requirement.
    assert not any(k.endswith(":mask") for k in sc.analyze(_dump())["requires"])


def test_per_node_lifecycle() -> None:
    walk = {w["name"]: w for w in sc.analyze(_dump())["walk"]}
    assert walk["A"]["added"] == ["point:mask"]
    assert walk["grp"]["groups_added"] == ["prim:top"] and walk["grp"]["reads"] == ["mask"]
    assert walk["B"]["removed"] == ["point:id"] and walk["B"]["added"] == ["point:Cd"]


def test_vex_read_of_absent_attribute_warns() -> None:
    f = [x for x in sc.analyze(_dump())["findings"] if x["code"] == "vex-reads-missing"]
    assert len(f) == 1 and "@missing" in f[0]["message"] and f[0]["node"] == "/obj/geo1/B"


def test_side_input_external_ref_cook_error_bypass() -> None:
    d = _dump()
    d["entries"].append({"into": "/obj/geo1/B", "input_index": 1, "source": "/obj/geo1/other",
                         "via_from": False, "geometry": _sig()})
    d["nodes"][1]["external_refs"] = [{"parm": "objpath1", "kind": "node", "target": "/obj/else/OUT"}]
    d["nodes"][2]["errors"] = ["Error: Invalid group\ndetail line"]
    d["nodes"][0]["flags"] = {"bypass": True}
    codes = {x["code"]: x for x in sc.analyze(d)["findings"]}
    assert codes["side-input"]["severity"] == sc.INFO
    assert codes["external-ref"]["severity"] == sc.WARNING and "/obj/else/OUT" in codes["external-ref"]["message"]
    assert codes["cook-error"]["message"] == "Error: Invalid group"
    assert "bypassed" in codes


def test_uncooked_dump_has_no_contract() -> None:
    d = _dump()
    d["cooked"] = False
    for n in d["nodes"]:
        n["geometry"] = None
    for e in d["entries"]:
        e["geometry"] = None
    a = sc.analyze(d)
    assert a["requires"] == {} and a["provides"] == {}
    assert any(f["code"] == "not-cooked" for f in a["findings"])


def test_empty_output_warns() -> None:
    d = _dump()
    d["nodes"][2]["geometry"] = _sig(pts=0, prims=0)
    assert any(f["code"] == "empty-output" for f in sc.analyze(d)["findings"])


# ---------------------------------------------------------------------------
# drift + markdown
# ---------------------------------------------------------------------------


def test_diff_grades_contract_changes() -> None:
    old = sc.analyze(_dump())
    d = _dump()
    d["nodes"][2]["vex"] = "v@Cd = set(@mask, @id, 0);"          # new requirement: id
    d["nodes"][2]["geometry"]["attribs"]["point"].pop("Cd")         # Cd no longer provided
    d["nodes"][2]["geometry"]["attribs"]["point"]["N"] = ["Float", 3]
    msgs = {(c.kind, c.message) for c in sc.diff_analysis(old, sc.analyze(d))}
    assert ("breaking", "now requires `point:id` from its input") in msgs
    assert ("breaking", "no longer provides `point:Cd`") in msgs
    assert ("change", "now provides `point:N`") in msgs


def test_render_slice_md() -> None:
    md = sc.render_slice_md(sc.analyze(_dump()))
    assert md.startswith("---\nfrom: /obj/geo1/A")
    assert "`point:weight` ← A" in md and "`point:Cd`" in md
    assert "| 3 | `B` | attribwrangle |" in md
    assert "```c\nv@Cd = set(@mask, @missing, 0);" in md


# ---------------------------------------------------------------------------
# runtime graph walk (fake nodes)
# ---------------------------------------------------------------------------


class _N:
    def __init__(self, path, parent):
        self._path, self._parent, self._inputs, self._outputs = path, parent, [], []

    def path(self): return self._path
    def parent(self): return self._parent
    def inputs(self): return tuple(self._inputs)
    def outputs(self): return tuple(self._outputs)


def _wire(src, dst):
    dst._inputs.append(src)
    src._outputs.append(dst)


def test_region_is_between_from_and_to() -> None:
    net = object()
    n = {k: _N(f"/g/{k}", net) for k in ("src", "a", "b", "c", "side", "after", "branch")}
    for src, dst in (("src", "a"), ("a", "b"), ("b", "c"), ("side", "c"), ("c", "after"), ("a", "branch")):
        _wire(n[src], n[dst])
    region = slice_runtime._downstream(n["a"], net) & slice_runtime._upstream(n["c"], net)
    assert region == {"/g/a", "/g/b", "/g/c"}
    order = slice_runtime._topo_order({p: next(x for x in n.values() if x.path() == p) for p in region})
    assert order == ["/g/a", "/g/b", "/g/c"]


# ---------------------------------------------------------------------------
# render_slice + CLI
# ---------------------------------------------------------------------------


def test_render_slice_writes_folder_index_and_changelog(tmp_path: Path) -> None:
    root = tmp_path / "slices"
    first = render_slice(_dump(), root)
    assert first["folder"].name == slice_name(_dump()) == "geo1__A__B"
    assert (first["folder"] / "slice.md").exists() and (root / "index.md").exists()
    assert not (first["folder"] / "CHANGELOG.md").exists()
    d = copy.deepcopy(_dump())
    d["nodes"][2]["geometry"]["attribs"]["point"].pop("Cd")
    second = render_slice(d, root)
    assert any(c.kind == sc.BREAKING for c in second["changes"])
    assert "no longer provides" in (first["folder"] / "CHANGELOG.md").read_text(encoding="utf-8")


def test_cli_render_exit_code_on_cook_error(tmp_path: Path) -> None:
    cfg = tmp_path / "ankr.config.yaml"
    cfg.write_text(yaml.safe_dump({"project": {"name": "p", "root": str(tmp_path)}}), encoding="utf-8")
    dump = tmp_path / "slice.json"
    dump.write_text(json.dumps(_dump()), encoding="utf-8")
    runner = CliRunner()
    ok = runner.invoke(app, ["slice", "render", "--dump", str(dump), "-c", str(cfg), "--name", "s1"])
    assert ok.exit_code == 0, ok.output
    assert (tmp_path / "docs" / "ankr" / "slices" / "s1" / "slice.md").exists()
    d = _dump()
    d["nodes"][0]["errors"] = ["Error: boom"]
    dump.write_text(json.dumps(d), encoding="utf-8")
    bad = runner.invoke(app, ["slice", "render", "--dump", str(dump), "-c", str(cfg), "--name", "s1"])
    assert bad.exit_code == 1


def test_second_input_only_attribs_are_not_reported_removed() -> None:
    d = _dump()
    d["entries"].append({"into": "/obj/geo1/B", "input_index": 1, "source": "/obj/geo1/ref",
                         "via_from": False, "geometry": _sig(point={"refonly": ["Float", 1]})})
    d["nodes"][2]["inputs"].append("/obj/geo1/ref")
    walk = {w["name"]: w for w in sc.analyze(d)["walk"]}
    assert "point:refonly" not in walk["B"]["removed"]


def test_side_input_attribs_are_not_counted_as_removed() -> None:
    d = _dump()
    d["entries"].append({"into": "/obj/geo1/B", "input_index": 1, "source": "/obj/geo1/ref",
                         "via_from": False, "geometry": _sig(point={"refonly": ["Float", 1]})})
    d["nodes"][2]["inputs"].append("/obj/geo1/ref")
    assert "point:refonly" not in sc.analyze(d)["removes"]
