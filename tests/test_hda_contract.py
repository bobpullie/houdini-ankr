"""Tests for `ankr.hda_contract` — checks, drift diff, markdown (pure, no hou)."""
from __future__ import annotations

import copy

from ankr import hda_contract as hc


def _contract(**overrides) -> dict:
    base = {
        "type_name": "studio::Scatter::1.0",
        "category": "Sop",
        "label": "Scatter",
        "library": "/libs/sop_studio.Scatter.hda",
        "modified_time": 0,
        "min_inputs": 1,
        "max_inputs": 2,
        "max_outputs": 1,
        "input_labels": ["Surface", "Mask"],
        "output_labels": [],
        "parms": [
            {"name": "count", "label": "Count", "type": "Int", "num_components": 1, "default": [100]},
            {"name": "mode", "label": "Mode", "type": "Menu", "num_components": 1, "default": 0,
             "menu_items": ["even", "random"]},
            {"name": "main", "label": "Main", "type": "Folder", "folder_type": "Tabs", "multiparm": False,
             "children": [
                 {"name": "seed", "label": "Seed", "type": "Float", "num_components": 1, "default": [0.0],
                  "conditionals": {"DisableWhen": "{ mode == 0 }"}},
                 {"name": "rebuild", "label": "Rebuild", "type": "Button", "num_components": 1,
                  "callback": "hou.phm().rebuild(kwargs)", "callback_language": "Python"},
             ]},
            {"name": "items", "label": "Items", "type": "Folder", "folder_type": "MultiparmBlock",
             "multiparm": True, "default": 0,
             "children": [{"name": "weight#", "label": "Weight", "type": "Float", "num_components": 1}]},
        ],
        "parms_error": None,
        "sections": {"DialogScript": 100, "PythonModule": 50},
        "python_module": (
            "def rebuild(kwargs):\n"
            "    node = kwargs['node']\n"
            "    n = node.evalParm('count')\n"
            "    w = node.parm('weight3')\n"
        ),
        "comment": "",
    }
    base.update(overrides)
    return base


def _codes(findings) -> list[str]:
    return [f.code for f in findings]


def test_clean_contract_has_no_findings() -> None:
    assert hc.check_contract(_contract()) == []


def test_empty_definition_parms_warn() -> None:
    assert _codes(hc.check_contract(_contract(parms=[], python_module=None))) == ["no-parameters"]


def test_unreadable_parms_skip_parm_checks() -> None:
    c = _contract(parms=[], parms_error="OperationFailed: Node type is not installed.")
    assert _codes(hc.check_contract(c)) == ["parms-unreadable"]


def test_callback_to_missing_function_is_error() -> None:
    c = _contract(python_module="def other(kwargs):\n    pass\n")
    f = hc.check_contract(c)
    assert "callback-missing-function" in _codes(f)
    assert all(x.severity == hc.ERROR for x in f if x.code == "callback-missing-function")


def test_callback_without_python_module_is_error() -> None:
    f = hc.check_contract(_contract(python_module=None))
    assert any("missing PythonModule" in x.message for x in f)


def test_python_module_syntax_error() -> None:
    f = hc.check_contract(_contract(python_module="def rebuild(:\n"))
    assert _codes(f) == ["pymodule-syntax"]


def test_condition_on_renamed_parm_warns() -> None:
    c = _contract()
    c["parms"][2]["children"][0]["conditionals"] = {"HideWhen": "{ use_seed == 0 }"}
    f = hc.check_contract(c)
    assert _codes(f) == ["condition-unknown-parm"] and "use_seed" in f[0].message


def test_python_module_reads_undeclared_parm() -> None:
    c = _contract(python_module="def rebuild(kwargs):\n    kwargs['node'].parm('old_count').eval()\n")
    f = hc.check_contract(c)
    assert _codes(f) == ["pymodule-unknown-parm"] and "old_count" in f[0].message


def test_child_node_parm_reads_are_ignored() -> None:
    src = "def rebuild(kwargs):\n    kwargs['node'].node('inner').parm('radius').set(1)\n"
    assert hc.check_contract(_contract(python_module=src)) == []


def test_multiparm_instances_resolve() -> None:
    # `weight3` in the default module must match the `weight#` template.
    assert "pymodule-unknown-parm" not in _codes(hc.check_contract(_contract()))


def test_duplicate_types_across_libraries() -> None:
    a = _contract()
    b = _contract(library="/other/sop_studio.Scatter.hda")
    findings = hc.check_all([a, b])
    assert "duplicate-type" in _codes(findings["studio::Scatter::1.0"])


def test_diverged_instance_warns() -> None:
    c = _contract(instances=[{"path": "/obj/geo1/scatter1", "matches_definition": False, "locked": False}])
    f = hc.check_contract(c)
    assert _codes(f) == ["instance-diverged"] and "/obj/geo1/scatter1" in f[0].message


def test_diff_grades_breaking_and_non_breaking() -> None:
    old = _contract()
    new = copy.deepcopy(old)
    new["parms"] = [p for p in new["parms"] if p["name"] != "count"]          # removed → breaking
    new["parms"][0]["menu_items"] = ["even"]                                   # item removed → breaking
    new["parms"][1]["children"][0]["default"] = [7.0]                          # default → change
    new["parms"].append({"name": "jitter", "label": "Jitter", "type": "Float", "num_components": 1})
    new["min_inputs"] = 2                                                      # stricter → breaking
    kinds = {(c.kind, c.message.split(" ")[0]) for c in hc.diff_contract(old, new)}
    msgs = " | ".join(c.message for c in hc.diff_contract(old, new))
    assert ("breaking", "parm") in kinds and "`count` removed" in msgs
    assert "menu items removed" in msgs and "min inputs 1 → 2" in msgs
    assert "`seed` default" in msgs and "`jitter` added" in msgs
    breaking = [c for c in hc.diff_contract(old, new) if c.kind == hc.BREAKING]
    assert len(breaking) == 3


def test_diff_all_new_and_removed_types() -> None:
    a, b = _contract(), _contract(type_name="studio::Other::1.0")
    out = hc.diff_all([a], [b])
    assert out["studio::Scatter::1.0"][0].kind == hc.BREAKING
    assert out["studio::Other::1.0"][0].message == "new type"


def test_render_contract_md_sections() -> None:
    c = _contract()
    md = hc.render_contract_md(c, hc.check_contract(c), None)
    assert md.startswith("---\ntype: studio::Scatter::1.0")
    assert "- in 0: Surface" in md and "- in 1: Mask" in md
    assert "| Main | `seed` |" in md and "DisableWhen" in md
    assert "`rebuild` → `hou.phm().rebuild(kwargs)`" in md
    assert "`weight#`" in md and "multiparm" in md


def test_render_index_links_and_counts() -> None:
    c = _contract(python_module=None)
    findings = hc.check_all([c])
    md = hc.render_index_md([c], findings, {}, houdini_version="22.0", errors=[
        {"library": "/x.hda", "error": "OperationFailed\nsecond line"}])
    assert "[studio::Scatter::1.0](studio__Scatter__1.0.md)" in md
    assert "1 errors" in md
    assert "OperationFailed second line" in md


def test_contract_slug_is_filesystem_safe() -> None:
    assert hc.contract_slug("ns.dev::My Node::2.1") == "ns.dev__My__Node__2.1"
