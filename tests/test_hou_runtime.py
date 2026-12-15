"""Tests for extract_and_dump in hou_runtime.py.

Since hou_runtime functions require the Houdini `hou` module (only available
inside a Houdini session), we mock `hou` and the three pipeline functions.
"""
import json
import os
import sys
import tempfile
import types
from unittest import mock

import pytest


# ---------------------------------------------------------------------------
# Fixture: fake `hou` module injected into sys.modules before import
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fake_hou(monkeypatch):
    """Inject a minimal fake ``hou`` module so hou_runtime can be imported."""
    fake_hou = types.ModuleType("hou")

    # hou.hipFile
    hip_file = types.SimpleNamespace(
        name=lambda: "TestHip_v01.hiplc",
        path=lambda: "D:/PROJ/TestHip_v01.hiplc",
    )
    fake_hou.hipFile = hip_file
    fake_hou.applicationVersionString = lambda: "21.0.671"

    monkeypatch.setitem(sys.modules, "hou", fake_hou)
    yield fake_hou


# ---------------------------------------------------------------------------
# Shared mock data
# ---------------------------------------------------------------------------

CHAIN = [
    {"name": "box1", "type": "box", "path": "/obj/geo/box1", "is_hda": False, "hda_type": ""},
    {"name": "OUT", "type": "null", "path": "/obj/geo/OUT", "is_hda": False, "hda_type": ""},
]

SEGMENTS = [
    {"name": "box1", "type": "box", "path": "/obj/geo/box1", "kind": "data_transform", "params_non_default": {}},
    {"name": "OUT", "type": "null", "path": "/obj/geo/OUT", "kind": "passthrough", "params_non_default": {}},
]

HASHES = {
    "/obj/geo/box1": {"hash": "aaa", "flags": {"bypass": False}},
    "/obj/geo/OUT": {"hash": "bbb", "flags": {"bypass": False}},
}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestExtractAndDump:
    def test_extract_and_dump_writes_four_files(self):
        """chain.json, segments_enriched.json, hashes_with_flags.json, scene_meta.json are created."""
        from ankr.hou_runtime import extract_and_dump

        with tempfile.TemporaryDirectory() as td:
            with mock.patch("ankr.hou_runtime.list_endnode_chain", return_value=CHAIN), \
                 mock.patch("ankr.hou_runtime.extract_segment_nodes", return_value=SEGMENTS), \
                 mock.patch("ankr.hou_runtime.compute_hashes_and_flags_for_paths", return_value=HASHES):
                result = extract_and_dump("/obj/geo/OUT", td)

            # Four files must exist
            expected_files = ["chain.json", "segments_enriched.json", "hashes_with_flags.json", "scene_meta.json"]
            for fname in expected_files:
                fpath = os.path.join(td, fname)
                assert os.path.isfile(fpath), f"{fname} was not written"

            # Verify chain.json content
            with open(os.path.join(td, "chain.json"), "r", encoding="utf-8") as f:
                chain_data = json.load(f)
            assert chain_data == CHAIN

            # Verify segments_enriched.json content (segmented format)
            with open(os.path.join(td, "segments_enriched.json"), "r", encoding="utf-8") as f:
                seg_data = json.load(f)
            assert len(seg_data) == 1  # single segment (no landmarks)
            assert seg_data[0]["seg_id"] == "seg_01_box1"
            assert seg_data[0]["endnode"] == "/obj/geo/OUT"
            assert len(seg_data[0]["nodes"]) == 2

            # Verify hashes_with_flags.json content
            with open(os.path.join(td, "hashes_with_flags.json"), "r", encoding="utf-8") as f:
                hash_data = json.load(f)
            assert hash_data == HASHES

            # Verify scene_meta.json content
            with open(os.path.join(td, "scene_meta.json"), "r", encoding="utf-8") as f:
                meta = json.load(f)
            assert meta["hipname"] == "TestHip"
            assert meta["hipfile_current"] == "TestHip_v01.hiplc"
            assert meta["hipfile_path"] == "D:/PROJ/TestHip_v01.hiplc"
            assert meta["houdini_version"] == "21.0.671"

    def test_extract_and_dump_returns_summary(self):
        """Return dict has summary fields and does NOT contain bulk data."""
        from ankr.hou_runtime import extract_and_dump

        with tempfile.TemporaryDirectory() as td:
            with mock.patch("ankr.hou_runtime.list_endnode_chain", return_value=CHAIN), \
                 mock.patch("ankr.hou_runtime.extract_segment_nodes", return_value=SEGMENTS), \
                 mock.patch("ankr.hou_runtime.compute_hashes_and_flags_for_paths", return_value=HASHES):
                result = extract_and_dump("/obj/geo/OUT", td)

        assert result["status"] == "ok"
        assert result["node_count"] == 2
        assert result["segment_count"] == 1  # 1 segment (no landmarks)
        assert result["endnode_name"] == "OUT"
        assert result["hipname"] == "TestHip"

        # Must NOT contain bulk data keys
        for key in ("chain", "segments", "enriched", "hashes", "hashes_with_flags"):
            assert key not in result, f"summary must not contain bulk key '{key}'"

    def test_extract_and_dump_hipname_uses_hip_to_folder(self):
        """hipname is derived from hip_to_folder, e.g. 'TestHip_v01.hiplc' -> 'TestHip'."""
        from ankr.hou_runtime import extract_and_dump

        with tempfile.TemporaryDirectory() as td:
            with mock.patch("ankr.hou_runtime.list_endnode_chain", return_value=CHAIN), \
                 mock.patch("ankr.hou_runtime.extract_segment_nodes", return_value=SEGMENTS), \
                 mock.patch("ankr.hou_runtime.compute_hashes_and_flags_for_paths", return_value=HASHES):
                result = extract_and_dump("/obj/geo/OUT", td)

            # hip_to_folder("TestHip_v01.hiplc") should produce "TestHip"
            assert result["hipname"] == "TestHip"

            # Also verify scene_meta was written with the correct hipname
            with open(os.path.join(td, "scene_meta.json"), "r", encoding="utf-8") as f:
                meta = json.load(f)
            assert meta["hipname"] == "TestHip"

    def test_extract_and_dump_writes_landmark_inputs(self):
        """landmark_inputs.json is created with correct content for landmark nodes."""
        from ankr.hou_runtime import extract_and_dump

        chain_with_merge = [
            {"name": "box1", "type": "box", "path": "/obj/geo/box1", "is_hda": False, "hda_type": ""},
            {"name": "merge1", "type": "merge", "path": "/obj/geo/merge1", "is_hda": False, "hda_type": ""},
            {"name": "OUT", "type": "null", "path": "/obj/geo/OUT", "is_hda": False, "hda_type": ""},
        ]
        segments_3 = SEGMENTS + [
            {"name": "merge1", "type": "merge", "path": "/obj/geo/merge1", "kind": "branch", "params_non_default": {}},
        ]
        hashes_3 = dict(HASHES)
        hashes_3["/obj/geo/merge1"] = {"hash": "ccc", "flags": {"bypass": False}}

        expected_landmark_inputs = {
            "/obj/geo/merge1": ["/obj/geo/box1", "/obj/geo/box2"],
        }

        with tempfile.TemporaryDirectory() as td:
            with mock.patch("ankr.hou_runtime.list_endnode_chain", return_value=chain_with_merge), \
                 mock.patch("ankr.hou_runtime.extract_segment_nodes", return_value=segments_3), \
                 mock.patch("ankr.hou_runtime.compute_hashes_and_flags_for_paths", return_value=hashes_3), \
                 mock.patch("ankr.hou_runtime.extract_landmark_inputs", return_value=expected_landmark_inputs):
                result = extract_and_dump("/obj/geo/OUT", td)

            # landmark_inputs.json must exist
            li_path = os.path.join(td, "landmark_inputs.json")
            assert os.path.isfile(li_path), "landmark_inputs.json was not written"

            with open(li_path, "r", encoding="utf-8") as f:
                li_data = json.load(f)
            assert li_data == expected_landmark_inputs

            # Summary should include landmark_input_count
            assert result["landmark_input_count"] == 1


class TestExtractLandmarkInputs:
    def test_extract_landmark_inputs_basic(self, _fake_hou):
        """Merge with 2 inputs returns both paths."""
        inp0 = types.SimpleNamespace(path=lambda: "/obj/geo/box1")
        inp1 = types.SimpleNamespace(path=lambda: "/obj/geo/box2")
        merge_node = types.SimpleNamespace(inputs=lambda: (inp0, inp1))

        _fake_hou.node = lambda p: merge_node if p == "/obj/geo/merge1" else None

        from ankr.hou_runtime import extract_landmark_inputs

        result = extract_landmark_inputs(["/obj/geo/merge1"])
        assert result == {"/obj/geo/merge1": ["/obj/geo/box1", "/obj/geo/box2"]}

    def test_extract_landmark_inputs_with_none(self, _fake_hou):
        """Disconnected slot appears as None."""
        inp0 = types.SimpleNamespace(path=lambda: "/obj/geo/box1")
        merge_node = types.SimpleNamespace(inputs=lambda: (inp0, None))

        _fake_hou.node = lambda p: merge_node if p == "/obj/geo/merge1" else None

        from ankr.hou_runtime import extract_landmark_inputs

        result = extract_landmark_inputs(["/obj/geo/merge1"])
        assert result == {"/obj/geo/merge1": ["/obj/geo/box1", None]}

    def test_extract_landmark_inputs_missing_node(self, _fake_hou):
        """Non-existent node path returns empty dict."""
        _fake_hou.node = lambda p: None

        from ankr.hou_runtime import extract_landmark_inputs

        result = extract_landmark_inputs(["/obj/geo/nonexistent"])
        assert result == {}


# ---------------------------------------------------------------------------
# Smoke coverage for previously-unverified public surface
# ---------------------------------------------------------------------------


def _fake_parm(name="x", value=0.0, is_default=True, expression=None):
    p = types.SimpleNamespace()
    p.name = lambda: name
    p.isAtDefault = lambda: is_default
    p.rawValue = lambda: expression if expression else str(value)
    p.unexpandedString = lambda: expression if expression else str(value)
    p.eval = lambda: value
    return p


def _fake_node(name="n", type_name="null", path="/obj/g/n", parent_input=None):
    n = types.SimpleNamespace()
    n.name = lambda: name
    n.path = lambda: path
    t = types.SimpleNamespace()
    t.name = lambda: type_name
    t.nameComponents = lambda: ("", "", type_name, "")
    t.definition = lambda: None
    n.type = lambda: t
    n.parms = lambda: []
    n.parm = lambda _k: None
    n.isBypassed = lambda: False
    n.isHidden = lambda: False
    n.isLocked = lambda: False
    n.isInsideLockedHDA = lambda: False
    n.isTemplateFlagSet = lambda: False
    n.isDisplayFlagSet = lambda: False
    n.isRenderFlagSet = lambda: False
    n.inputs = lambda: ()
    n.allSubChildren = lambda: []
    return n


class TestComputeHashes:
    def test_compute_hashes_for_paths_skips_missing(self, _fake_hou):
        node = _fake_node()
        _fake_hou.node = lambda p: node if p == "/obj/g/n" else None
        from ankr.hou_runtime import compute_hashes_for_paths
        result = compute_hashes_for_paths(["/obj/g/n", "/obj/g/missing"])
        assert "/obj/g/n" in result
        assert "/obj/g/missing" not in result
        assert isinstance(result["/obj/g/n"], str)
        assert len(result["/obj/g/n"]) == 64  # sha256 hex

    def test_compute_subtree_hashes_requires_real_node(self, _fake_hou):
        _fake_hou.node = lambda p: None
        from ankr.hou_runtime import compute_subtree_hashes
        with pytest.raises(ValueError, match="node not found"):
            compute_subtree_hashes("/obj/missing")


class TestVendorNamespaceConstant:
    def test_chop_no_longer_in_vendor_set(self):
        """Audit S49: `chop` is a context, not a vendor — removed."""
        from ankr.hou_runtime import VENDOR_HDA_NAMESPACES
        assert "chop" not in VENDOR_HDA_NAMESPACES
        # Other vendor namespaces must remain.
        assert {"sidefx", "labs", "kinefx"}.issubset(VENDOR_HDA_NAMESPACES)


class TestWalkHdaDefinitionEarlyExit:
    """walk_hda_definition early-return paths (unknown type / no definition).

    These paths run BEFORE the G3 carve-out's snapshot/restore, so the
    dirty flag must remain untouched by definition. A full integration
    test of the snapshot/restore path requires a real Houdini session
    and is intentionally not faked here — the contract is documented in
    the module docstring.
    """

    def test_unknown_type_returns_error_without_touching_scene(self, _fake_hou):
        sop_cat = types.SimpleNamespace(nodeType=lambda _t: None)
        _fake_hou.sopNodeTypeCategory = lambda: sop_cat
        # If the walker accidentally proceeded past the early exit, it would
        # call hou.node("/obj") — wire a sentinel that raises so we'd notice.
        _fake_hou.node = lambda p: (_ for _ in ()).throw(
            AssertionError(f"walker should not touch /obj on unknown-type path; got {p}")
        )
        from ankr.hou_runtime import walk_hda_definition
        result = walk_hda_definition("acme::nope::1.0")
        assert result["hda_type"] == "acme::nope::1.0"
        assert any("unknown type" in e for e in result["errors"])


# ---------------------------------------------------------------------------
# list_endnode_chain — descend_subnets
# ---------------------------------------------------------------------------


class _FakeType:
    def __init__(self, name, hda=False):
        self._name = name
        self._hda = hda

    def name(self):
        return self._name

    def definition(self):
        return object() if self._hda else None

    def nameComponents(self):
        return ("", "", self._name, "")


class _FakeConn:
    def __init__(self, node, idx=0):
        self._node = node
        self._idx = idx

    def inputNode(self):
        return self._node

    def outputIndex(self):
        return self._idx


class _FakeNode:
    def __init__(self, path, type_name, hda=False, inputs=(), children=()):
        self._path = path
        self._type = _FakeType(type_name, hda)
        self._inputs = list(inputs)
        self._children = list(children)

    def path(self):
        return self._path

    def name(self):
        return self._path.rsplit("/", 1)[-1]

    def type(self):
        return self._type

    def inputs(self):
        return self._inputs

    def inputConnections(self):
        return [_FakeConn(n) for n in self._inputs if n is not None]

    def children(self):
        return self._children

    def parm(self, name):
        return None

    def displayNode(self):
        return None


def _subnet_scene(_fake_hou):
    src = _FakeNode("/obj/g/src", "box")
    inner_a = _FakeNode("/obj/g/sub/a", "xform")
    inner_out = _FakeNode("/obj/g/sub/output0", "output", inputs=[inner_a])
    sub = _FakeNode("/obj/g/sub", "subnet", inputs=[src], children=[inner_a, inner_out])
    hda_inner = _FakeNode("/obj/g/hda/x", "box")
    hda = _FakeNode("/obj/g/hda", "subnet", hda=True, inputs=[sub],
                    children=[hda_inner, _FakeNode("/obj/g/hda/output0", "output", inputs=[hda_inner])])
    end = _FakeNode("/obj/g/OUT", "null", inputs=[hda])
    nodes = {n.path(): n for n in (src, sub, hda, end)}
    _fake_hou.node = lambda p: nodes.get(p)
    return end


def test_chain_default_does_not_enter_subnets(_fake_hou):
    from ankr.hou_runtime import list_endnode_chain

    _subnet_scene(_fake_hou)
    paths = [n["path"] for n in list_endnode_chain("/obj/g/OUT")]
    assert paths == ["/obj/g/src", "/obj/g/sub", "/obj/g/hda", "/obj/g/OUT"]


def test_chain_descend_subnets_walks_inner_nodes_not_hdas(_fake_hou):
    from ankr.hou_runtime import list_endnode_chain

    _subnet_scene(_fake_hou)
    paths = [n["path"] for n in list_endnode_chain("/obj/g/OUT", descend_subnets=True)]
    assert paths == ["/obj/g/src", "/obj/g/sub/a", "/obj/g/sub/output0",
                     "/obj/g/sub", "/obj/g/hda", "/obj/g/OUT"]
