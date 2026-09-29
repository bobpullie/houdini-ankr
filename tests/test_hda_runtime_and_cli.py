"""Tests for `ankr.hda_runtime` (fake hou) and `ankr hda` CLI rendering."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from ankr import hda_runtime
from ankr.cli import app
from ankr.commands.hda import discover_libraries, render_registry


# ---------------------------------------------------------------------------
# Fake hou objects
# ---------------------------------------------------------------------------


class _Named:
    def __init__(self, name):
        self._n = name

    def name(self):
        return self._n


class _Pt:
    def __init__(self, name, ptype, default=None, children=None, folder_type="Tabs", callback=""):
        self._name, self._type, self._default = name, ptype, default
        self._children, self._ft, self._cb = children or [], folder_type, callback

    def name(self): return self._name
    def label(self): return self._name.title()
    def type(self): return _Named(self._type)
    def numComponents(self): return 1
    def defaultValue(self): return self._default
    def scriptCallback(self): return self._cb
    def scriptCallbackLanguage(self): return _Named("Python")
    def conditionals(self): return {}
    def isHidden(self): return False
    def help(self): return ""
    def folderType(self): return _Named(self._ft)
    def parmTemplates(self): return tuple(self._children)


class _Section:
    def __init__(self, text): self._t = text
    def contents(self): return self._t
    def size(self): return len(self._t)


class _Def:
    def __init__(self, installed=True):
        self.installed = installed

    def nodeTypeName(self): return "studio::Thing::1.0"
    def nodeTypeCategory(self): return _Named("Sop")
    def description(self): return "Thing"
    def version(self): return "1.0"
    def libraryFilePath(self): return "/libs/thing.hda"
    def modificationTime(self): return 10
    def minNumInputs(self): return 1
    def maxNumInputs(self): return 2
    def maxNumOutputs(self): return 1
    def comment(self): return ""

    def sections(self):
        return {
            "DialogScript": _Section('inputlabel 1 "Geo"\ninputlabel 2 "Guide \\"B\\""\n'),
            "PythonModule": _Section("def go(kwargs):\n    pass\n"),
        }

    def parmTemplateGroup(self):
        if not self.installed:
            raise RuntimeError("Node type is not installed.")
        return types.SimpleNamespace(parmTemplates=lambda: (
            _Pt("go", "Button", callback="hou.phm().go(kwargs)"),
            _Pt("f", "Folder", children=[_Pt("size", "Float", default=(1.0, 2.0))]),
        ))


@pytest.fixture
def fake_hou(monkeypatch):
    state = {"installed": []}
    hou = types.ModuleType("hou")
    hou.hda = types.SimpleNamespace(
        installFile=lambda p: state["installed"].append(p),
        definitionsInFile=lambda p: [_Def(installed=p in state["installed"])],
    )
    hou.applicationVersionString = lambda: "22.0.0"
    monkeypatch.setitem(sys.modules, "hou", hou)
    return state


def test_parse_io_labels_handles_escaped_quotes() -> None:
    labels = hda_runtime.parse_io_labels('inputlabel 2 "B \\"x\\""\ninputlabel 1 "A"\noutputlabel 1 "Out"')
    assert labels == {"input": ["A", 'B "x"'], "output": ["Out"]}


def test_collect_without_install_reports_unreadable_parms(fake_hou) -> None:
    out = hda_runtime.collect_contracts(["/libs/thing.hda"])
    c = out["contracts"][0]
    assert c["parms"] == [] and "not installed" in c["parms_error"]
    assert fake_hou["installed"] == []


def test_collect_with_install_serializes_contract(fake_hou) -> None:
    out = hda_runtime.collect_contracts(["/libs/thing.hda"], install=True)
    c = out["contracts"][0]
    assert out["houdini_version"] == "22.0.0" and c["parms_error"] is None
    assert c["input_labels"] == ["Geo", 'Guide "B"']
    assert c["parms"][0]["callback"] == "hou.phm().go(kwargs)"
    folder = c["parms"][1]
    assert folder["multiparm"] is False and folder["children"][0]["default"] == [1.0, 2.0]
    assert c["python_module"].startswith("def go")


def test_collect_records_unreadable_library(monkeypatch) -> None:
    hou = types.ModuleType("hou")

    def boom(_):
        raise RuntimeError("Couldn't add library")

    hou.hda = types.SimpleNamespace(installFile=boom, definitionsInFile=boom)
    hou.applicationVersionString = lambda: "x"
    monkeypatch.setitem(sys.modules, "hou", hou)
    out = hda_runtime.collect_contracts(["/bad.hda"], install=True)
    assert out["contracts"] == [] and "Couldn't add library" in out["errors"][0]["error"]


# ---------------------------------------------------------------------------
# Registry rendering + CLI
# ---------------------------------------------------------------------------


def _dump(**parm_overrides) -> dict:
    parm = {"name": "size", "label": "Size", "type": "Float", "num_components": 1, "default": [1.0]}
    parm.update(parm_overrides)
    return {"houdini_version": "22.0", "errors": [], "contracts": [
        {"type_name": "studio::Thing::1.0", "category": "Sop", "label": "Thing", "library": "/l.hda",
         "modified_time": 0, "min_inputs": 1, "max_inputs": 1, "max_outputs": 1,
         "input_labels": ["Geo"], "output_labels": [], "parms": [parm], "parms_error": None,
         "sections": {}, "python_module": None, "comment": ""},
        {"type_name": "sidefx::vendor::1.0", "category": "Sop", "label": "V", "library": "/v.hda",
         "modified_time": 0, "min_inputs": 0, "max_inputs": 0, "max_outputs": 1, "input_labels": [],
         "output_labels": [], "parms": [], "parms_error": None, "sections": {}, "python_module": None,
         "comment": ""},
    ]}


def test_render_registry_first_scan_then_drift(tmp_path: Path) -> None:
    reg = tmp_path / "reg"
    first = render_registry(_dump(), reg)
    assert first["contracts"] == 1  # vendor namespace filtered
    assert (reg / "studio__Thing__1.0.md").exists() and (reg / "index.md").exists()
    assert not (reg / "CHANGELOG.md").exists()

    second = render_registry(_dump(name="scale"), reg)
    assert second["breaking"] == 1
    log = (reg / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "`size` removed" in log and "`scale` added" in log


def test_render_registry_removes_pages_of_vanished_types(tmp_path: Path) -> None:
    reg = tmp_path / "reg"
    render_registry(_dump(), reg)
    empty = {"houdini_version": "22.0", "errors": [], "contracts": []}
    render_registry(empty, reg)
    assert not (reg / "studio__Thing__1.0.md").exists()


def test_partial_render_keeps_unscanned_types(tmp_path: Path) -> None:
    reg = tmp_path / "reg"
    render_registry(_dump(), reg)
    only_other = {"houdini_version": "22.0", "errors": [], "contracts": [
        dict(_dump()["contracts"][0], type_name="studio::Other::1.0")]}
    summary = render_registry(only_other, reg, partial=True)
    assert summary["contracts"] == 2 and summary["breaking"] == 0
    assert (reg / "studio__Thing__1.0.md").exists()


def test_discover_libraries(tmp_path: Path) -> None:
    for n in ("a.hda", "b.hdalc", "notes.txt"):
        (tmp_path / n).write_text("x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "c.hda").write_text("x")
    found = [p.name for p in discover_libraries([tmp_path, tmp_path / "sub" / "c.hda"])]
    assert found == ["a.hda", "b.hdalc", "c.hda"]


def test_cli_render_exit_codes(tmp_path: Path) -> None:
    cfg = tmp_path / "ankr.config.yaml"
    cfg.write_text(yaml.safe_dump({"project": {"name": "p", "root": str(tmp_path)}}), encoding="utf-8")
    dump = tmp_path / "dump.json"
    dump.write_text(json.dumps(_dump()), encoding="utf-8")
    runner = CliRunner()

    ok = runner.invoke(app, ["hda", "render", "--dump", str(dump), "-c", str(cfg)])
    assert ok.exit_code == 0, ok.output
    assert (tmp_path / "docs" / "ankr" / "hda_registry" / "index.md").exists()

    dump.write_text(json.dumps(_dump(name="renamed")), encoding="utf-8")
    lax = runner.invoke(app, ["hda", "render", "--dump", str(dump), "-c", str(cfg)])
    assert lax.exit_code == 0
    dump.write_text(json.dumps(_dump(name="renamed_again")), encoding="utf-8")
    strict = runner.invoke(app, ["hda", "render", "--dump", str(dump), "-c", str(cfg), "--strict"])
    assert strict.exit_code == 1


def test_cli_render_fails_on_error_findings(tmp_path: Path) -> None:
    cfg = tmp_path / "ankr.config.yaml"
    cfg.write_text(yaml.safe_dump({"project": {"name": "p", "root": str(tmp_path)}}), encoding="utf-8")
    d = _dump(type="Button", callback="hou.phm().missing(kwargs)", callback_language="Python")
    dump = tmp_path / "dump.json"
    dump.write_text(json.dumps(d), encoding="utf-8")
    res = CliRunner().invoke(app, ["hda", "render", "--dump", str(dump), "-c", str(cfg)])
    assert res.exit_code == 1 and "callback-missing-function" in res.output
