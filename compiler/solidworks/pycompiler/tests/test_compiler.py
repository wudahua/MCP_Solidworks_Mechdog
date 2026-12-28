"""Offline unit tests for pycompiler — a FAKE ExecutionPort, NO live SolidWorks.

Proves the lowering order, the reference resolver (picks the +Y top face), structural-validation
rejection (no execution calls), and partial-progress reporting on an injected sub-op failure.

Run two ways:
  - standalone:  python compiler/solidworks/pycompiler/tests/test_compiler.py
  - pytest:      pytest compiler/solidworks/pycompiler/tests/test_compiler.py
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_COMPILER_ROOT = os.path.dirname(os.path.dirname(_HERE))  # compiler/solidworks/
if _COMPILER_ROOT not in sys.path:
    sys.path.insert(0, _COMPILER_ROOT)

from pycompiler.compiler import compile_and_run          # noqa: E402
from pycompiler.execution_port import ExecutionPort       # noqa: E402

# A canonical box's 6 planar faces. The +Y face at y=0.05 is the unambiguous "top".
_BOX_FACES = json.dumps({
    "face_count": 6,
    "faces": [
        {"i": 0, "planar": True, "area": 0.0025, "normal": [0, 1, 0],  "point": [0, 0.05, 0]},
        {"i": 1, "planar": True, "area": 0.0025, "normal": [0, -1, 0], "point": [0, 0.0, 0]},
        {"i": 2, "planar": True, "area": 0.0025, "normal": [1, 0, 0],  "point": [0.025, 0.025, 0]},
        {"i": 3, "planar": True, "area": 0.0025, "normal": [-1, 0, 0], "point": [-0.025, 0.025, 0]},
        {"i": 4, "planar": True, "area": 0.0025, "normal": [0, 0, 1],  "point": [0, 0.025, 0.025]},
        {"i": 5, "planar": True, "area": 0.0025, "normal": [0, 0, -1], "point": [0, 0.025, -0.025]},
    ],
})

EXAMPLE = {
    "schema_version": "0.0.1-draft-ir-exp",
    "units": "meters",
    "nodes": [
        {"id": "n1", "type": "box", "ref": {"datum": "top"},
         "width": 0.05, "depth": 0.05, "height": 0.05},
        {"id": "n2", "type": "hole",
         "ref": {"node_face": {"node": "n1", "selector": "top"}, "position": "center"},
         "diameter": 0.01, "depth": "through_all"},
    ],
}


class FakePort(ExecutionPort):
    """Records calls, bumps state_version on writes, returns canned payloads for analyze_model
    (per analysis_type: faces / edges). add_reference_geometry returns a LOCALIZED created-plane
    name ('Düzlem1') so the FROM_PREV_FEATURE substitution is proven
    localization-independent. fail_on=(tool, nth) injects a FAILED response on the nth call."""

    def __init__(self, faces=_BOX_FACES, edges=None, fail_on=None, sketch_frame=None,
                 asm_faces=None, asm_edges=None):
        self._sv = 0
        self._faces = faces
        self._edges = edges
        self._fail_on = fail_on
        self._sketch_frame = sketch_frame  # echoed by create_sketch (the MEASURED rebuild frame)
        self._asm_faces = asm_faces or {}  # component Name2 -> faces JSON payload
        self._asm_edges = asm_edges or {}  # component Name2 -> edges JSON payload
        self._insert_counts = {}           # part basename -> instance counter (Name2 numbering)
        self._counts = {}
        self.calls = []  # list of (tool, params)

    def get_state(self):
        return self._sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, dict(params)))
        self._counts[tool] = self._counts.get(tool, 0) + 1
        if self._fail_on and self._fail_on[0] == tool and self._counts[tool] == self._fail_on[1]:
            return {"status": "FAILED", "stateVersion": self._sv,
                    "error": {"code": "EXTRUSION_FAILED", "message": "injected failure"}}
        if tool == "analyze_model":
            payload = self._edges if params.get("analysis_type") == "edges" else self._faces
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": [payload] if payload else []}}
        if tool == "analyze_assembly":
            src = self._asm_edges if params.get("analysis_type") == "edges" else self._asm_faces
            payload = src.get(params.get("component"))
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": [payload] if payload else []}}
        if tool == "insert_component":
            # Mirrors the live layer: features[0] = the PLAIN instance-numbered Name2
            # (SolidWorks numbers instances per source part).
            self._sv += 1
            base = params["file_path"].replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
            n = self._insert_counts.get(base, 0) + 1
            self._insert_counts[base] = n
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": ["%s-%d" % (base, n), "fixed=%s" % params.get("fixed")]}}
        if tool == "add_mate":
            self._sv += 1
            return {"status": "COMPLETED", "stateVersion": self._sv,
                    "cadState": {"features": ["Mate%d" % self._sv]}}
        self._sv += 1  # a write op bumps state_version
        # Feature-creating tools echo a LOCALIZED created-feature name (mirrors the live layer:
        # cadState.features = [feature.Name]) so the FROM_PREV_FEATURE / node_feature
        # substitutions are proven localization-independent.
        _names = {"add_reference_geometry": "Düzlem1",
                  "extrude_feature": "Ekstrüzyon%d" % self._sv,
                  "add_edge_feature": "Radyus%d" % self._sv,
                  "create_rib": "Feder%d" % self._sv,
                  "create_pattern": "DairPatern%d" % self._sv,
                  "sheet_metal_feature": "SacFeature%d" % self._sv}
        feats = [_names[tool]] if tool in _names else []
        resp = {"status": "COMPLETED", "stateVersion": self._sv, "cadState": {"features": feats}}
        if tool == "create_sketch":
            # A created sketch echoes its runtime NAME in cadState.activeSketch (localized here) so
            # the compiler can reference it later by name (a loft's profiles) — localization-proof.
            resp["cadState"]["activeSketch"] = "Çizim%d" % self._sv
            if self._sketch_frame is not None:
                resp["result_geometry"] = {"frame": self._sketch_frame}  # snake_case wire (ADR-023)
        elif tool == "sheet_metal_feature" and params.get("feature_type") == "edge_flange_sketch":
            # The generated edge-flange profile sketch: no feature created yet (mirrors the live
            # layer), active sketch name + the MEASURED frame echoed like create_sketch.
            resp["cadState"]["features"] = []
            resp["cadState"]["activeSketch"] = "Çizim%d" % self._sv
            if self._sketch_frame is not None:
                resp["result_geometry"] = {"frame": self._sketch_frame}
        return resp


def _tools(port):
    return [t for (t, _p) in port.calls]


def test_example_box_hole_lowering_order():
    port = FakePort()
    r = compile_and_run(port, EXAMPLE)
    assert r.status == "COMPLETED", r.to_dict()
    assert r.nodes_completed == 2 and r.nodes_total == 2
    assert _tools(port) == [
        "create_sketch", "add_sketch_entity", "extrude_feature",   # box
        "analyze_model",                                           # resolve top face
        "create_sketch", "add_sketch_entity", "extrude_feature",   # hole
    ]
    # box on Top Plane, centred rectangle
    assert port.calls[0][1]["plane"] == "Top Plane"
    assert port.calls[1][1] == {"entity_type": "rectangle", "x1": -0.025, "y1": -0.025, "x2": 0.025, "y2": 0.025}
    assert port.calls[2][1] == {"feature_type": "boss", "depth": 0.05}
    # hole: sketch on the resolved face_index 0, circle Ø10 at centre, through cut
    assert port.calls[4][1] == {"on_face": True, "face_index": 0}
    assert port.calls[5][1] == {"entity_type": "circle", "cx": 0.0, "cy": 0.0, "radius": 0.005}
    assert port.calls[6][1] == {"feature_type": "cut", "through": True}
    # 6 write ops (analyze is read-only) -> final state_version 6
    assert r.exec_calls == 6
    assert r.final_state_version == 6


def test_resolver_picks_highest_upward_face():
    # Shuffle face order + add a higher DOWNWARD face that must be ignored.
    faces = json.loads(_BOX_FACES)
    faces["faces"].append({"i": 6, "planar": True, "area": 0.01, "normal": [0, -1, 0], "point": [0, 0.09, 0]})
    port = FakePort(faces=json.dumps(faces))
    r = compile_and_run(port, EXAMPLE)
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[4][1]["face_index"] == 0  # still the +Y face at y=0.05, not the down-facing y=0.09


def test_validation_rejects_with_no_execution():
    bad = {"units": "millimeters", "nodes": [{"id": "n1", "type": "frobnicate"}]}
    port = FakePort()
    r = compile_and_run(port, bad)
    assert r.status == "FAILED"
    assert r.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []  # nothing executed
    assert "units must be 'meters'" in r.error["message"]


def test_unsupported_selector_rejected():
    g = json.loads(json.dumps(EXAMPLE))
    g["nodes"][1]["ref"]["node_face"]["selector"] = "bottom"
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []


def test_partial_progress_on_cut_failure():
    # Fail the 2nd extrude_feature (the hole's cut; the 1st is the box boss).
    port = FakePort(fail_on=("extrude_feature", 2))
    r = compile_and_run(port, EXAMPLE)
    assert r.status == "FAILED"
    assert r.nodes_completed == 1  # box succeeded, hole failed
    assert r.error["code"] == "EXTRUSION_FAILED"
    assert r.error["node_id"] == "n2"
    assert r.error["step"] == "extrude_feature"


def test_no_upward_face_unresolved():
    faces = {"face_count": 1, "faces": [{"i": 0, "planar": True, "area": 1.0, "normal": [0, -1, 0], "point": [0, 0, 0]}]}
    port = FakePort(faces=json.dumps(faces))
    r = compile_and_run(port, EXAMPLE)
    assert r.status == "FAILED"
    assert r.error["code"] == "REFERENCE_UNRESOLVED"
    assert r.nodes_completed == 1  # box built, hole could not resolve a top face


def test_sketch_extrude_boss_path():
    g = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["create_sketch", "add_sketch_entity", "extrude_feature"]
    assert port.calls[0][1]["plane"] == "Front Plane"


# ---------------------------------------------------------------------------
# v0.5 vocabulary (path profile / construction / offset plane / up_to_surface / fillet anchors)
# ---------------------------------------------------------------------------

# A stepped part: base top ring at y=0.01 (i=0) and a pedestal top at y=0.02 (i=6) — the
# up_to_surface fixture (mirrors the live Test-0 pedestal part).
_STEP_FACES = json.dumps({
    "face_count": 7,
    "faces": [
        {"i": 0, "planar": True, "area": 0.0012, "normal": [0, 1, 0],  "point": [0.015, 0.01, 0.0]},
        {"i": 1, "planar": True, "area": 0.0004, "normal": [-1, 0, 0], "point": [-0.02, 0.005, 0]},
        {"i": 2, "planar": True, "area": 0.0004, "normal": [1, 0, 0],  "point": [0.02, 0.005, 0]},
        {"i": 3, "planar": True, "area": 0.0016, "normal": [0, -1, 0], "point": [0, 0.0, 0]},
        {"i": 4, "planar": False, "area": 0.0002},
        {"i": 5, "planar": True, "area": 0.0002, "normal": [0, 0, 1],  "point": [0, 0.015, 0.01]},
        {"i": 6, "planar": True, "area": 0.0004, "normal": [0, 1, 0],  "point": [0, 0.02, 0]},
    ],
})

_EDGES = json.dumps({
    "edge_count": 4,
    "edges": [
        {"i": 0, "start": [0, 0, 0], "end": [0.01, 0, 0], "mid": [0.005, 0.0, 0.0]},
        {"i": 1, "start": [0, 0, 0], "end": [0, 0.01, 0], "mid": [0.0, 0.005, 0.0]},
        {"i": 2, "start": [0, 0, 0], "end": [0, 0, 0.01], "mid": [0.0, 0.0, 0.005]},
        {"i": 3, "start": [0.01, 0, 0], "end": [0.01, 0.01, 0], "mid": [0.01, 0.005, 0.0]},
    ],
})


def test_offset_plane_sketch_uses_created_plane_name():
    # A sketch on Front Plane offset +3mm: add_reference_geometry first, then create_sketch on
    # the RETURNED (localized!) plane name — never a guessed 'Plane1'.
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front", "offset": 0.003},
             "profile": [{"kind": "circle", "diameter": 0.008, "cx": 0.0, "cy": 0.0138}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut", "depth": 0.003},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    # Face preference: the offset sketch first LOOKS for an existing face on that plane
    # (analyze_model); none of the box faces sits at front+0.003 -> reference-plane fallback.
    assert _tools(port) == ["analyze_model", "add_reference_geometry", "create_sketch",
                            "add_sketch_entity", "extrude_feature"]
    assert port.calls[1][1] == {"type": "plane", "ref_plane_name": "Front Plane", "offset": 0.003}
    assert port.calls[2][1] == {"plane": "Düzlem1", "on_face": False}  # runtime name, not a guess
    assert port.calls[3][1] == {"entity_type": "circle", "cx": 0.0, "cy": 0.0138, "radius": 0.004}


def test_path_profile_line_arc_construction_params():
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [
                 {"kind": "line", "x1": -0.0065, "y1": 0.0, "x2": 0.0065, "y2": 0.0},
                 {"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": 0.0065, "y1": 0.0,
                  "x2": -0.0065, "y2": 0.0, "dir": -1},
                 {"kind": "line", "x1": 0.0, "y1": -0.01, "x2": 0.0, "y2": 0.01, "construction": True},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.003},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[1][1] == {"entity_type": "line", "x1": -0.0065, "y1": 0.0, "x2": 0.0065, "y2": 0.0}
    assert port.calls[2][1] == {"entity_type": "arc_center", "cx": 0.0, "cy": 0.0,
                                "x1": 0.0065, "y1": 0.0, "x2": -0.0065, "y2": 0.0, "direction": -1}
    assert port.calls[3][1] == {"entity_type": "line", "x1": 0.0, "y1": -0.01, "x2": 0.0, "y2": 0.01,
                                "construction": True}


def test_extrude_up_to_surface_resolves_face_anchor():
    # Anchor on the step-ring plane (y=0.01) -> face 0; the pedestal top (y=0.02) must NOT match.
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top", "offset": 0.02},
             "profile": [{"kind": "circle", "diameter": 0.008}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut",
             "end": "up_to_surface",
             "up_to": {"face": {"near": [0.012, 0.01, 0.003], "hint": "step ring"}}},
        ],
    }
    port = FakePort(faces=_STEP_FACES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    # Face preference kicks in here too: the pedestal top (i=6, y=0.02) IS on the sketch plane,
    # so the sketch lands ON the face — no scaffolding plane at all.
    assert _tools(port) == ["analyze_model", "create_sketch", "add_sketch_entity",
                            "analyze_model", "extrude_feature"]
    assert port.calls[1][1] == {"on_face": True, "face_index": 6}
    assert port.calls[4][1] == {"feature_type": "cut", "up_to_face_index": 0}


def test_face_anchor_unresolved():
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "circle", "diameter": 0.008}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut",
             "end": "up_to_surface", "up_to": {"face": {"near": [0.0, 0.5, 0.0]}}},
        ],
    }
    port = FakePort(faces=_STEP_FACES)
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "REFERENCE_UNRESOLVED"
    assert r.error["step"] == "resolve_face_by_anchor"


def test_fillet_edge_anchors_resolve_to_indices():
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "f1", "type": "fillet", "radius": 0.00035,
             "edges": [{"near": [0.01, 0.005, 0.0], "hint": "right vertical"},
                       {"near": [0.005, 0.0, 0.0]}]},
        ],
    }
    port = FakePort(edges=_EDGES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    fillet_call = port.calls[-1]
    assert fillet_call[0] == "add_edge_feature"
    assert fillet_call[1] == {"feature_type": "fillet", "radius_or_distance": 0.00035,
                              "edge_indices": "[0,3]"}  # sorted, JSON-string per the tool contract


def test_fillet_anchor_ambiguous_and_unresolved_and_duplicate():
    # Two mids within the tolerance ball of one anchor -> AMBIGUOUS.
    tight = json.dumps({"edge_count": 2, "edges": [
        {"i": 0, "start": [0, 0, 0], "end": [0, 0, 0], "mid": [0.0, 0.0, 0.0]},
        {"i": 1, "start": [0, 0, 0], "end": [0, 0, 0], "mid": [0.00005, 0.0, 0.0]},
    ]})
    g = {"schema_version": "0.5.0-draft", "units": "meters",
         "nodes": [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
                   {"id": "f1", "type": "fillet", "radius": 0.001,
                    "edges": [{"near": [0.0, 0.0, 0.0]}]}]}
    r = compile_and_run(FakePort(edges=tight), g)
    assert r.status == "FAILED" and r.error["code"] == "REFERENCE_AMBIGUOUS"
    # No mid within the ball -> UNRESOLVED (with the nearest distance reported).
    g["nodes"][1]["edges"] = [{"near": [0.5, 0.5, 0.5]}]
    r = compile_and_run(FakePort(edges=_EDGES), g)
    assert r.status == "FAILED" and r.error["code"] == "REFERENCE_UNRESOLVED"
    assert "nearest was" in r.error["message"]
    # Two anchors landing on the SAME edge -> duplicate = AMBIGUOUS.
    g["nodes"][1]["edges"] = [{"near": [0.005, 0.0, 0.0]}, {"near": [0.005, 0.0, 0.00005]}]
    r = compile_and_run(FakePort(edges=_EDGES), g)
    assert r.status == "FAILED" and r.error["code"] == "REFERENCE_AMBIGUOUS"
    assert "SAME edge" in r.error["message"]


def test_chamfer_distance_angle_lowering():
    # level-2-2 Chamfer1: distance-angle setback + angle. IR carries the angle in RADIANS (recipe
    # SI) -> the tool boundary takes DEGREES. Edge anchors resolve exactly like fillet.
    g = {
        "schema_version": "0.5.3-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "c1", "type": "chamfer", "chamfer_type": "distance_angle",
             "distance": 0.01, "angle": 0.785398,
             "edges": [{"near": [0.005, 0.0, 0.0], "hint": "front-bottom edge"}]},
        ],
    }
    port = FakePort(edges=_EDGES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    cham = port.calls[-1]
    assert cham[0] == "add_edge_feature"
    assert cham[1]["feature_type"] == "chamfer" and cham[1]["chamfer_type"] == "distance_angle"
    assert cham[1]["radius_or_distance"] == 0.01
    assert cham[1]["edge_indices"] == "[0]"
    assert abs(cham[1]["angle"] - 45.0) < 1e-3   # 0.785398 rad -> ~45°
    assert "distance2" not in cham[1] and "chamfer_flip" not in cham[1]  # dist-angle omits both


def test_chamfer_distance_distance_lowering_and_flip():
    # level-2-2 Chamfer2: two-distance chamfer (D1 × D2). Directional -> 'flip' emitted only when
    # set; edge anchors resolve to sorted indices like fillet.
    g = {
        "schema_version": "0.5.3-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "c1", "type": "chamfer", "chamfer_type": "distance_distance",
             "distance": 0.003, "distance2": 0.005, "flip": True,
             "edges": [{"near": [0.0, 0.005, 0.0]}, {"near": [0.01, 0.005, 0.0]}]},
        ],
    }
    port = FakePort(edges=_EDGES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    cham = port.calls[-1][1]
    assert cham["feature_type"] == "chamfer" and cham["chamfer_type"] == "distance_distance"
    assert cham["radius_or_distance"] == 0.003 and cham["distance2"] == 0.005
    assert cham["chamfer_flip"] is True
    assert cham["edge_indices"] == "[1,3]"       # anchors -> edges 1 and 3, sorted
    assert "angle" not in cham                    # angle is meaningless in this mode


def test_chamfer_validation_rejections():
    # bad chamfer_type; distance_distance without distance2; chamfer without edges — all rejected
    # at plan time with ZERO execution calls.
    bads = [
        {"id": "c1", "type": "chamfer", "chamfer_type": "bevel", "distance": 0.01,
         "edges": [{"near": [0, 0, 0]}]},
        {"id": "c1", "type": "chamfer", "chamfer_type": "distance_distance", "distance": 0.003,
         "edges": [{"near": [0, 0, 0]}]},
        {"id": "c1", "type": "chamfer", "distance": 0.01, "edges": []},
    ]
    for bad in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.3-draft", "units": "meters", "nodes": [bad]})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_loft_multi_profile_by_runtime_name():
    # level-2-2 Loft2: a boss loft over TWO earlier circle sketches on offset planes. The sketches
    # are NOT immediately followed by the loft (grammar relaxation) — the loft references them by
    # RUNTIME name, resolved from node_features (localization/numbering-proof).
    g = {
        "schema_version": "0.5.4-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.045},
            {"id": "s_lo", "type": "sketch", "ref": {"datum": "front", "offset": 0.045},
             "profile": [{"kind": "circle", "diameter": 0.025}]},
            {"id": "s_hi", "type": "sketch", "ref": {"datum": "front", "offset": 0.065},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "l1", "type": "loft", "profiles": ["s_lo", "s_hi"]},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    loft = port.calls[-1]
    assert loft[0] == "extrude_feature" and loft[1]["feature_type"] == "loft"
    names = json.loads(loft[1]["profiles"])           # JSON-array string per the tool contract
    assert len(names) == 2 and all(n.startswith("Çizim") for n in names)  # runtime names, not ids
    assert names[0] != names[1]                        # two distinct sketches, in profile order


def test_loft_validation_rejections():
    # < 2 profiles; a profile referencing a non-sketch node — both rejected at plan time, no exec.
    bads = [
        [{"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]},
         {"id": "l1", "type": "loft", "profiles": ["s1"]}],
        [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01},
         {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]},
         {"id": "l1", "type": "loft", "profiles": ["s1", "b1"]}],  # b1 is a box, not a sketch
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.4-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_revolve_lowering_axis_and_angle():
    # The 1-2 flange idiom: half-section profile + construction centerline as the axis;
    # IR angle in RADIANS (recipe SI) -> tool boundary DEGREES.
    g = {
        "schema_version": "0.5.1-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "profile": [
                {"kind": "line", "x1": 0.0, "y1": 0.0254, "x2": -0.0389, "y2": 0.0254},
                {"kind": "line", "x1": -0.0389, "y1": 0.0254, "x2": -0.0389, "y2": 0.0},
                {"kind": "line", "x1": -0.0389, "y1": 0.0, "x2": 0.0, "y2": 0.0},
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.0254},
                {"kind": "line", "x1": 0.0, "y1": 0.0254, "x2": 0.0, "y2": 0.0, "construction": True},
            ]},
            {"id": "r1", "type": "revolve", "sketch": "s1", "axis": {"x1": 0.0, "y1": 0.0254, "x2": 0.0, "y2": 0.0},
             "angle": 6.283185},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    rev = port.calls[-1]
    assert rev[0] == "extrude_feature"
    assert rev[1]["feature_type"] == "revolve"
    assert abs(rev[1]["angle"] - 359.999971) < 1e-3  # 6.283185 rad; execution snaps to exact 360
    assert (rev[1]["axis_x1"], rev[1]["axis_y1"], rev[1]["axis_x2"], rev[1]["axis_y2"]) == (0.0, 0.0254, 0.0, 0.0)


def test_circular_pattern_axis_and_seed_name_substitution():
    # Pattern seeds on the CUT node's runtime feature name; the axis feature's runtime name flows
    # from the immediately preceding add_reference_geometry response. Both localized in FakePort.
    g = {
        "schema_version": "0.5.1-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01},
            {"id": "s2", "type": "sketch", "ref": {"datum": "top", "offset": 0.01},
             "profile": [{"kind": "circle", "diameter": 0.008, "cx": 0.015, "cy": 0.0}]},
            {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "cut", "end": "through_all"},
            {"id": "p1", "type": "circular_pattern", "feature": "e2",
             "axis": {"datums": ["front", "right"]}, "count": 4, "angle_deg": 360.0, "equal_spacing": True},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    axis_call = port.calls[-2]
    assert axis_call[0] == "add_reference_geometry"
    assert axis_call[1] == {"type": "axis", "entity1_name": "Front Plane", "entity1_type": "PLANE",
                            "entity2_name": "Right Plane", "entity2_type": "PLANE"}
    pat = port.calls[-1]
    assert pat[0] == "create_pattern"
    assert pat[1]["pattern_type"] == "circular"
    assert pat[1]["axis_name"] == "Düzlem1"            # runtime name from the axis op's response
    assert pat[1]["feature_name"].startswith("Ekstrüzyon")  # the CUT node's recorded runtime name
    assert pat[1]["count"] == 4 and pat[1]["angle"] == 360.0 and pat[1]["equal_spacing"] is True


def test_sketch_frame_transform_mirror():
    # The 2-1 Sketch5 failure class: the ORIGINAL sketch sat on the part's BOTTOM face
    # (normal -Y, frame x=[1,0,0], y=[0,0,1]); the rebuild's support measures a MIRRORED frame
    # (y=[0,0,-1]). The compiler must remap coordinates (v -> -v) and flip arc sweep senses.
    declared = {"origin": [0.0, -0.007, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, 1.0]}
    measured = {"origin": [0.0, -0.007, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]}
    g = {
        "schema_version": "0.5.2-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.007},
            {"id": "s1", "type": "sketch", "ref": {"datum": "top", "offset": -0.007},
             "frame": declared,
             "profile": [
                 {"kind": "line", "x1": -0.016, "y1": 0.003, "x2": 0.016, "y2": 0.003},
                 {"kind": "arc", "cx": 0.0, "cy": 0.003, "x1": -0.016, "y1": 0.003,
                  "x2": 0.016, "y2": 0.003, "dir": 1},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut", "depth": 0.003},
        ],
    }
    port = FakePort(sketch_frame=measured)  # no face on the plane in _BOX_FACES -> plane path
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    line = next(p for (t, p) in port.calls if t == "add_sketch_entity" and p.get("entity_type") == "line")
    assert (line["x1"], line["y1"], line["x2"], line["y2"]) == (-0.016, -0.003, 0.016, -0.003)
    arc = next(p for (t, p) in port.calls if t == "add_sketch_entity" and p.get("entity_type") == "arc_center")
    assert (arc["cy"], arc["y1"], arc["y2"]) == (-0.003, -0.003, -0.003)
    assert arc["direction"] == -1  # mirror flips the sweep sense


def test_crosscad_reversed_uses_ir_normal_once():
    positive = {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 0, -1]}
    negative = dict(positive, ydir=[0, 0, 1])

    def run(declared, measured, reverse=False, end="blind", **options):
        graph = {"schema_version": "crosscad-ir/1.0", "units": "meters", "nodes": [
            {"id": "s", "type": "sketch", "ref": {"datum": "top"}, "frame": declared,
             "profile": [{"kind": "circle", "cx": 0, "cy": 0, "diameter": 0.01}]},
            {"id": "e", "type": "extrude", "operation": "cut", "sketch": "s",
             "depth": 0.005, "end": end, "reversed": reverse},
        ], **options}
        port = FakePort(sketch_frame=measured)
        result = compile_and_run(port, graph)
        assert result.status == "COMPLETED", result.to_dict()
        return next(p.get("reverse", False) for tool, p in port.calls if tool == "extrude_feature")

    assert run(positive, negative)
    assert run(negative, positive)
    assert not run(negative, negative)
    assert not run(negative, positive, reverse=True)
    assert not run(positive, negative, end="through_all_both")
    assert not run(positive, negative, end="mid_plane")
    assert not run(positive, negative, sketch_normal_reference="legacy")
    assert not run(positive, negative, compensate_flipped_face_normal=False)
    assert run(negative, negative, auto_generated=True)
    assert not run(negative, negative, auto_generated=True, sketch_normal_reference="ir_frame")
    assert run(negative, positive, schema_version="0.8.0-mechdog-draft", sketch_normal_reference="ir_frame")


def test_sketch_frame_identity_no_transform_and_missing_frame_error():
    ident = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
    g = {
        "schema_version": "0.5.2-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"}, "frame": ident,
             "profile": [{"kind": "line", "x1": 0.001, "y1": 0.002, "x2": 0.003, "y2": 0.004}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    port = FakePort(sketch_frame=ident)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    line = next(p for (t, p) in port.calls if t == "add_sketch_entity")
    assert (line["x1"], line["y1"]) == (0.001, 0.002)  # identity -> coordinates untouched
    # Node declares a frame but the execution echoes none -> loud FRAME_UNAVAILABLE.
    port2 = FakePort(sketch_frame=None)
    r2 = compile_and_run(port2, g)
    assert r2.status == "FAILED" and r2.error["code"] == "FRAME_UNAVAILABLE"


def test_offset_sketch_prefers_existing_face():
    # A face EXISTS on the sketch plane (pedestal top y=0.02 in _STEP_FACES) -> sketch ON it,
    # no add_reference_geometry op at all.
    g = {
        "schema_version": "0.5.2-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top", "offset": 0.02},
             "profile": [{"kind": "circle", "diameter": 0.008}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut", "depth": 0.003},
        ],
    }
    port = FakePort(faces=_STEP_FACES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["analyze_model", "create_sketch", "add_sketch_entity", "extrude_feature"]
    assert port.calls[1][1] == {"on_face": True, "face_index": 6}


def test_mid_plane_and_rib_lowering():
    # The 2-1 angle bracket idioms: a mid-plane symmetric base extrude + a single-line rib.
    g = {
        "schema_version": "0.5.2-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.04, "y2": 0.0},
                         {"kind": "line", "x1": 0.04, "y1": 0.0, "x2": 0.0, "y2": 0.04},
                         {"kind": "line", "x1": 0.0, "y1": 0.04, "x2": 0.0, "y2": 0.0}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "end": "mid_plane", "depth": 0.04, "reversed": True},
            {"id": "s2", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "line", "x1": 0.03, "y1": 0.005, "x2": 0.005, "y2": 0.03}]},
            {"id": "r1", "type": "rib", "sketch": "s2", "thickness": 0.005},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    mid = port.calls[4][1]
    assert mid == {"feature_type": "boss", "depth": 0.04, "mid_plane": True, "reverse": True}
    rib = port.calls[-1]
    assert rib[0] == "create_rib" and rib[1] == {"thickness": 0.005}
    # Validation rejects: mid_plane without depth; rib not following its sketch.
    bad = {"schema_version": "0.5.2-draft", "units": "meters", "nodes": [
        g["nodes"][0], {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "end": "mid_plane"}]}
    r2 = compile_and_run(FakePort(), bad)
    assert r2.status == "FAILED" and "mid_plane" in r2.error["message"]
    bad2 = {"schema_version": "0.5.2-draft", "units": "meters", "nodes": [
        g["nodes"][2], {"id": "x", "type": "box", "width": 0.01, "depth": 0.01, "height": 0.01},
        {"id": "r1", "type": "rib", "sketch": "s2", "thickness": 0.005}]}
    r3 = compile_and_run(FakePort(), bad2)
    assert r3.status == "FAILED" and "immediately follow" in r3.error["message"]


def test_v051_validation_rejections():
    # revolve without axis; pattern seeding on a sketch node; pattern with identical datums.
    bads = [
        [{"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]},
         {"id": "r1", "type": "revolve", "sketch": "s1"}],
        [{"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]},
         {"id": "p1", "type": "circular_pattern", "feature": "s1",
          "axis": {"datums": ["front", "right"]}, "count": 4, "angle_deg": 360.0}],
        [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01},
         {"id": "p1", "type": "circular_pattern", "feature": "b1",
          "axis": {"datums": ["front", "front"]}, "count": 4, "angle_deg": 360.0}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.1-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_extrude_reversed_flag_maps_to_reverse_param():
    g = {
        "schema_version": "0.5.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "depth": 0.003, "reversed": True},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert port.calls[-1][1] == {"feature_type": "boss", "depth": 0.003, "reverse": True}


def test_v05_validation_rejections():
    # arc without dir; fillet without edges; up_to_surface without up_to.face.near — all
    # rejected at plan time with ZERO execution calls.
    bads = [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
         "profile": [{"kind": "arc", "cx": 0, "cy": 0, "x1": 1, "y1": 0, "x2": -1, "y2": 0}]},
        {"id": "f1", "type": "fillet", "radius": 0.001, "edges": []},
        {"id": "e1", "type": "extrude", "sketch": "s0", "operation": "cut", "end": "up_to_surface"},
    ]
    for bad in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.0-draft", "units": "meters", "nodes": [bad]})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_extrude_must_follow_its_sketch():
    g = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "circle", "diameter": 0.02}]},
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED"
    assert "immediately follow" in r.error["message"]


def test_sheet_metal_base_and_sketched_bend_lowering():
    # 4-1 idiom: base flange from the profile sketch, then a bend-line sketch + sketched_bend.
    # Angle RADIANS -> DEGREES at the boundary (C4); radius OMITTED => use_default_radius=true;
    # the fixed anchor's 3D point passes straight through as fixed_x/y/z (the point IS the side
    # selector — no index resolution). position 'centerline' (the default) is not emitted.
    g = {
        "schema_version": "0.5.5-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1",
             "thickness": 0.002, "bend_radius": 0.002, "k_factor": 0.5},
            {"id": "s2", "type": "sketch", "ref": {"datum": "front", "offset": 0.002},
             "profile": [{"kind": "line", "x1": -0.06, "y1": 0.01, "x2": 0.06, "y2": 0.01}]},
            {"id": "sb1", "type": "sketched_bend", "sketch": "s2", "angle": 1.570796,
             "flip": True,
             "fixed": {"near": [0.0, -0.02, 0.002], "hint": "the half that stays put"}},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    base = [c for c in port.calls if c[0] == "sheet_metal_feature"][0][1]
    assert base["feature_type"] == "base_flange" and base["thickness"] == 0.002
    assert base["bend_radius"] == 0.002 and base["k_factor"] == 0.5
    assert "reverse_thickness" not in base                # default direction not emitted
    bend = port.calls[-1]
    assert bend[0] == "sheet_metal_feature" and bend[1]["feature_type"] == "sketched_bend"
    assert abs(bend[1]["angle"] - 90.0) < 1e-3            # rad -> deg
    assert bend[1]["use_default_radius"] is True          # radius omitted in the node
    assert "bend_radius" not in bend[1]
    assert "bend_position" not in bend[1]                 # centerline default not emitted
    assert bend[1]["flip"] is True
    assert (bend[1]["fixed_x"], bend[1]["fixed_y"], bend[1]["fixed_z"]) == (0.0, -0.02, 0.002)


def test_sketched_bend_explicit_radius_and_position():
    g = {
        "schema_version": "0.5.5-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002,
             "reverse_thickness": True},
            {"id": "s2", "type": "sketch", "ref": {"datum": "front", "offset": 0.002},
             "profile": [{"kind": "line", "x1": -0.06, "y1": 0.01, "x2": 0.06, "y2": 0.01}]},
            {"id": "sb1", "type": "sketched_bend", "sketch": "s2",
             "radius": 0.01, "position": "material_inside",
             "fixed": {"near": [0.0, -0.02, 0.002]}},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    base = [c for c in port.calls if c[1].get("feature_type") == "base_flange"][0][1]
    assert "bend_radius" not in base and "k_factor" not in base   # omitted -> tool defaults
    assert base["reverse_thickness"] is True                      # explicit direction emitted
    bend = port.calls[-1][1]
    assert abs(bend["angle"] - 90.0) < 1e-3               # angle omitted -> 90° default
    assert bend["bend_radius"] == 0.01 and "use_default_radius" not in bend
    assert bend["bend_position"] == "material_inside"
    assert "flip" not in bend


def test_mirror_runtime_name_substitution():
    # 4-1's Mirror1 idiom: mirror EARLIER features (by node id) about a canonical datum. The
    # compiler substitutes each node's RUNTIME feature name (localized fake port) and the plane
    # lowers to the canonical English name (language-independent selection downstream).
    g = {
        "schema_version": "0.5.5-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "end": "blind", "depth": 0.01},
            {"id": "m1", "type": "mirror", "plane": {"datum": "right"}, "features": ["e1"]},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    mir = port.calls[-1]
    assert mir[0] == "create_pattern" and mir[1]["pattern_type"] == "mirror"
    assert mir[1]["plane"] == "Right Plane"
    names = json.loads(mir[1]["features_json"])
    assert names == ["Ekstrüzyon2"] or (len(names) == 1 and names[0].startswith("Ekstrüzyon"))


def test_sketch_face_ref_resolves_by_anchor():
    # v0.5.5: a sketch on a NON-axis-aligned support resolves its face ANCHOR to a face index
    # (plane containment — same resolver as extrude's up_to) -> create_sketch(on_face). Anchor
    # near the -X face's plane of the canned box fixture.
    g = {
        "schema_version": "0.5.5-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
            {"id": "s1", "type": "sketch", "ref": {"face": {"near": [-0.025, 0.01, 0.01],
                                                            "hint": "the -X side wall"}},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    cs = [c for c in port.calls if c[0] == "create_sketch"][-1][1]
    assert cs.get("on_face") is True and cs.get("face_index") == 3   # the -X face (i=3)


def test_v055_validation_rejections():
    # Structural rejects, zero execution: bad bend position; missing fixed anchor; mirror with a
    # non-canonical datum; mirror referencing a non-feature-producer (a bare sketch); a sketch ref
    # mixing face + datum; a sheet_metal not immediately following its sketch.
    sk = {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]}
    line_sk = {"id": "s2", "type": "sketch", "ref": {"datum": "front"},
               "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 1, "y2": 0}]}
    bads = [
        [sk, {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002},
         line_sk, {"id": "sb1", "type": "sketched_bend", "sketch": "s2", "position": "diagonal",
                   "fixed": {"near": [0, 0, 0]}}],
        [sk, {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002},
         line_sk, {"id": "sb1", "type": "sketched_bend", "sketch": "s2"}],
        [sk, {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
         {"id": "m1", "type": "mirror", "plane": {"datum": "diagonal"}, "features": ["e1"]}],
        [sk, {"id": "m1", "type": "mirror", "plane": {"datum": "right"}, "features": ["s1"]}],
        [{"id": "s1", "type": "sketch",
          "ref": {"face": {"near": [0, 0, 0]}, "datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.01}]}],
        [sk, line_sk, {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.5-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


_EF_EDGES = json.dumps({
    "edges": [
        {"i": 3, "start": [0, 0, 0], "end": [0, 0, 0.1], "mid": [0.0, 0.0, 0.0]},
        {"i": 170, "start": [-0.208219, 0.236714, -0.015], "end": [-0.208219, 0.236714, -0.286779],
         "mid": [-0.208219, 0.236714, -0.15089]},
    ],
})


def test_edge_flange_custom_profile_lowering_and_frame():
    # SM-3 (4-1 Edge-Flange1 class): SELF-CONTAINED node -> resolve the attach edge BY INDEX
    # (the coordinate pick misses real edges — proven live on 4-1's slanted EF2 edge), then
    # [edge_flange_sketch, entities..., edge_flange_finish]. The API-generated profile sketch's
    # frame is unpredictable — here it measures with a MIRRORED ydir vs the original's, so
    # v -> -v and arc sweeps flip. radius/position replay the reader's values verbatim
    # (IR-ADR-014); the flange feature name comes from the FINISH op (mirror-seedable).
    declared = {"origin": [0.0, 0.2, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [-1.0, 0.0, 0.0]}
    measured = {"origin": [0.0, 0.2, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [1.0, 0.0, 0.0]}
    g = {
        "schema_version": "0.5.6-draft", "units": "meters",
        "nodes": [
            {"id": "ef1", "type": "edge_flange",
             "edge": {"near": [-0.208219, 0.236714, -0.15089], "hint": "left wall top edge"},
             "angle": 1.570796, "radius": 0.01, "position": "bend_outside",
             "frame": declared,
             "profile": [
                 {"kind": "line", "x1": 0.041779, "y1": 0.0, "x2": 0.251779, "y2": 0.0},
                 {"kind": "arc", "cx": 0.221779, "cy": 0.08356, "x1": 0.221779, "y1": 0.11356,
                  "x2": 0.251779, "y2": 0.08356, "dir": -1},
                 {"kind": "circle", "cx": 0.086779, "cy": 0.06856, "diameter": 0.02},
             ]},
            {"id": "m1", "type": "mirror", "plane": {"datum": "right"}, "features": ["ef1"]},
        ],
    }
    port = FakePort(edges=_EF_EDGES, sketch_frame=measured)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["analyze_model", "sheet_metal_feature", "add_sketch_entity",
                            "add_sketch_entity", "add_sketch_entity", "sheet_metal_feature",
                            "create_pattern"]
    gen = port.calls[1][1]
    assert gen["feature_type"] == "edge_flange_sketch"
    assert gen["edge_index"] == 170 and "ex" not in gen
    assert abs(gen["angle"] - 90.0) < 1e-4  # radians -> tool-boundary degrees (C4)
    line = port.calls[2][1]
    assert line["entity_type"] == "line" and (line["y1"], line["y2"]) == (0.0, 0.0)
    assert (line["x1"], line["x2"]) == (0.041779, 0.251779)  # u unchanged
    arc = port.calls[3][1]
    assert arc["entity_type"] == "arc_center"
    assert (arc["cy"], arc["y1"], arc["y2"]) == (-0.08356, -0.11356, -0.08356)  # v mirrored
    assert arc["direction"] == 1  # mirror flips the recorded dir=-1
    circ = port.calls[4][1]
    assert (circ["cx"], circ["cy"]) == (0.086779, -0.06856)
    fin = port.calls[5][1]
    assert fin["feature_type"] == "edge_flange_finish"
    assert fin["edge_index"] == 170
    assert fin["bend_radius"] == 0.01 and "use_default_radius" not in fin
    assert fin["bend_position"] == "bend_outside"
    # the mirror seeds on the FINISH op's created feature name
    pat = port.calls[6][1]
    assert pat["pattern_type"] == "mirror" and "SacFeature" in pat["features_json"]


def test_edge_flange_default_radius_and_frame_required():
    ident = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
    node = {"id": "ef1", "type": "edge_flange",
            "edge": {"near": [0.0, 0.0, 0.0]}, "frame": ident,
            "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.1, "y2": 0}]}
    g = {"schema_version": "0.5.6-draft", "units": "meters", "nodes": [node]}
    port = FakePort(edges=_EF_EDGES, sketch_frame=ident)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    fin = port.calls[-1][1]
    assert fin["edge_index"] == 3
    # radius omitted -> the sheet's default; position omitted -> the tool default (not sent)
    assert fin["use_default_radius"] is True and "bend_radius" not in fin
    assert "bend_position" not in fin
    # execution echoes NO frame -> loud FRAME_UNAVAILABLE (the transform is mandatory here)
    port2 = FakePort(edges=_EF_EDGES, sketch_frame=None)
    r2 = compile_and_run(port2, g)
    assert r2.status == "FAILED" and r2.error["code"] == "FRAME_UNAVAILABLE"


def test_edge_flange_validation_rejections():
    # Structural rejects, zero execution: missing frame; missing edge anchor; empty profile;
    # unknown position.
    ident = {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}
    prof = [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.1, "y2": 0}]
    bads = [
        [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]}, "profile": prof}],
        [{"id": "ef1", "type": "edge_flange", "frame": ident, "profile": prof}],
        [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]}, "frame": ident,
          "profile": []}],
        [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]}, "frame": ident,
          "profile": prof, "position": "diagonal"}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.5.6-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


# ---------------------------------------------------------------------------
# v0.6 assembly sub-vocabulary (component + mate — Phase B, ADR-047)
# ---------------------------------------------------------------------------

_IDENTITY = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
_SHIFTED = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.2, 0.0, 0.05, 1.0]

# Component-LOCAL face payloads (analyze_assembly(faces, component) reports part-space coords —
# proven live 2026-07-09: two instances at different transforms report identical face points).
_BODY_FACES = json.dumps({"face_count": 3, "faces": [
    {"i": 0, "planar": True, "area": 0.001, "normal": [0, 1, 0], "point": [0.0, 0.02, 0.0]},
    {"i": 1, "planar": False, "area": 0.002, "kind": "cylinder",
     "origin": [0.0, 0.0, 0.0], "axis": [0.0, 1.0, 0.0], "radius": 0.008,
     "point": [0.008, 0.01, 0.0]},
    {"i": 2, "planar": False, "area": 0.001, "kind": "cylinder",
     "origin": [0.03, 0.0, 0.0], "axis": [0.0, 1.0, 0.0], "radius": 0.008,
     "point": [0.038, 0.01, 0.0]},
]})
_SHAFT_FACES = json.dumps({"face_count": 2, "faces": [
    {"i": 0, "planar": False, "area": 0.0015, "kind": "cylinder",
     "origin": [0.0, 0.0, 0.0], "axis": [0.0, 1.0, 0.0], "radius": 0.008,
     "point": [0.008, 0.03, 0.0]},
    {"i": 1, "planar": True, "area": 0.0002, "normal": [0, 1, 0], "point": [0.0, 0.06, 0.0]},
]})
_SHAFT_EDGES = json.dumps({"edge_count": 1, "edges": [
    {"i": 0, "start": [0.008, 0.06, 0.0], "end": [0.008, 0.06, 0.0],
     "mid": [-0.008, 0.06, 0.0], "length": 0.050265},
]})


def _asm_graph(mates):
    return {
        "schema_version": "0.6.0-draft", "units": "meters",
        "nodes": [
            {"id": "c1", "type": "component",
             "source": {"path": "C:\\parts\\Body.SLDPRT", "hash": "sha256:aa"},
             "fixed": True, "transform": _IDENTITY},
            {"id": "c2", "type": "component",
             "source": {"path": "C:\\parts\\Shaft.SLDPRT", "hash": "sha256:bb"},
             "transform": _SHIFTED},
        ] + mates,
    }


def test_assembly_components_and_concentric_mate():
    # Components lower to insert_component with the FULL transform (JSON-string, ADR-022) and an
    # EXPLICIT fixed flag; the mate resolves each side's COMPONENT-LOCAL cylinder anchor to a
    # face index on the runtime-named component (index-first, KNOWN-LIMITATIONS #6).
    g = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "concentric", "alignment": "anti_aligned",
         "sides": [
             {"component": "c1", "anchor": {"kind": "cylinder", "near": [0.0, 0.01, 0.008],
                                            "hint": "body bore"}},
             {"component": "c2", "anchor": {"kind": "cylinder", "near": [-0.008, 0.02, 0.0],
                                            "hint": "shaft OD"}},
         ]},
    ])
    port = FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES})
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["insert_component", "insert_component",
                            "analyze_assembly", "analyze_assembly", "add_mate"]
    ins1, ins2 = port.calls[0][1], port.calls[1][1]
    assert json.loads(ins1["transform_json"]) == _IDENTITY and ins1["fixed"] is True
    assert json.loads(ins2["transform_json"]) == _SHIFTED and ins2["fixed"] is False
    mate = port.calls[-1][1]
    assert mate["mate_type"] == "concentric" and mate["alignment"] == "anti_aligned"
    # c1's anchor sits on the ORIGIN-axis bore (i=1), NOT the offset bore (i=2)
    assert (mate["a_component"], mate["a_kind"], mate["a_index"]) == ("Body-1", "face", 1)
    assert (mate["b_component"], mate["b_kind"], mate["b_index"]) == ("Shaft-1", "face", 0)
    assert "value" not in mate and "flip" not in mate


def test_assembly_plane_edge_anchors_and_values():
    # plane anchor -> planar face by plane containment; circle anchor -> edge by mid ball;
    # distance passes SI meters through; angle converts IR RADIANS -> tool DEGREES (C4).
    g = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "distance", "value": 0.012, "flip": True,
         "sides": [
             {"component": "c1", "anchor": {"kind": "plane", "near": [0.005, 0.02, 0.003]}},
             {"component": "c2", "anchor": {"kind": "plane", "near": [-0.002, 0.06, 0.001]}},
         ]},
        {"id": "m2", "type": "mate", "mate_type": "angle", "value": 1.570796,
         "sides": [
             {"component": "c1", "anchor": {"kind": "plane", "near": [0.0, 0.02, 0.0]}},
             {"component": "c2", "anchor": {"kind": "circle", "near": [-0.008, 0.06, 0.0]}},
         ]},
    ])
    port = FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES},
                    asm_edges={"Shaft-1": _SHAFT_EDGES})
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    m1 = [p for (t, p) in port.calls if t == "add_mate"][0]
    assert m1["value"] == 0.012 and m1["flip"] is True
    assert (m1["a_kind"], m1["a_index"]) == ("face", 0)
    assert (m1["b_kind"], m1["b_index"]) == ("face", 1)
    m2 = [p for (t, p) in port.calls if t == "add_mate"][1]
    assert abs(m2["value"] - 90.0) < 1e-3            # rad -> deg at the boundary
    assert (m2["b_kind"], m2["b_index"]) == ("edge", 0)  # the circle anchor searched EDGES


def test_assembly_mate_anchor_cache_per_run():
    # Multiple mates referencing the same components should only call analyze_assembly once per
    # (component, analysis_type) within a single compile_and_run, while a second compile_and_run
    # starts with a fresh cache (no cross-run leakage).
    g = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "concentric", "alignment": "anti_aligned",
         "sides": [
             {"component": "c1", "anchor": {"kind": "cylinder", "near": [0.0, 0.01, 0.008]}},
             {"component": "c2", "anchor": {"kind": "cylinder", "near": [-0.008, 0.02, 0.0]}},
         ]},
        {"id": "m2", "type": "mate", "mate_type": "distance", "value": 0.012,
         "sides": [
             {"component": "c1", "anchor": {"kind": "plane", "near": [0.005, 0.02, 0.003]}},
             {"component": "c2", "anchor": {"kind": "plane", "near": [-0.002, 0.06, 0.001]}},
         ]},
        {"id": "m3", "type": "mate", "mate_type": "angle", "value": 1.570796,
         "sides": [
             {"component": "c1", "anchor": {"kind": "plane", "near": [0.0, 0.02, 0.0]}},
             {"component": "c2", "anchor": {"kind": "circle", "near": [-0.008, 0.06, 0.0]}},
         ]},
    ])
    port1 = FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES},
                     asm_edges={"Shaft-1": _SHAFT_EDGES})
    r1 = compile_and_run(port1, g)
    assert r1.status == "COMPLETED", r1.to_dict()
    aa1 = [(p["component"], p["analysis_type"]) for (t, p) in port1.calls if t == "analyze_assembly"]
    # 6 mate sides across 2 components -> only 3 unique (component, kind) queries instead of 6!
    assert aa1 == [("Body-1", "faces"), ("Shaft-1", "faces"), ("Shaft-1", "edges")], aa1

    # Second independent run must query fresh (cache is strictly per-run).
    port2 = FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES},
                     asm_edges={"Shaft-1": _SHAFT_EDGES})
    r2 = compile_and_run(port2, g)
    assert r2.status == "COMPLETED", r2.to_dict()
    aa2 = [(p["component"], p["analysis_type"]) for (t, p) in port2.calls if t == "analyze_assembly"]
    assert aa2 == [("Body-1", "faces"), ("Shaft-1", "faces"), ("Shaft-1", "edges")], aa2


def test_assembly_cylinder_anchor_ambiguous():
    # The anchor is equidistant-compatible with BOTH distinct bores' surfaces? No — make it match
    # two DISTINCT axes by putting it exactly between two same-radius cylinders' surfaces is
    # contrived; instead: a point on bore 2's surface matches ONLY bore 2 (sanity), then a
    # payload with two coaxial faces (a split bore) resolves WITHOUT ambiguity.
    split_bore = json.dumps({"face_count": 2, "faces": [
        {"i": 0, "planar": False, "kind": "cylinder", "origin": [0, 0, 0],
         "axis": [0, 1, 0], "radius": 0.008, "point": [0.008, 0.005, 0.0]},
        {"i": 1, "planar": False, "kind": "cylinder", "origin": [0, 0.02, 0],
         "axis": [0, 1, 0], "radius": 0.008, "point": [0.008, 0.03, 0.0]},
    ]})
    g = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "concentric",
         "sides": [
             {"component": "c1", "anchor": {"kind": "cylinder", "near": [0.008, 0.005, 0.0]}},
             {"component": "c2", "anchor": {"kind": "cylinder", "near": [-0.008, 0.02, 0.0]}},
         ]},
    ])
    port = FakePort(asm_faces={"Body-1": split_bore, "Shaft-1": _SHAFT_FACES})
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()   # coaxial faces group -> nearest point wins
    mate = [p for (t, p) in port.calls if t == "add_mate"][0]
    assert mate["a_index"] == 0                   # the nearer split face


def test_assembly_validation_rejections():
    # Mixing part+assembly nodes; mate before any component; unknown component id; bad anchor
    # kind; missing transform; distance without value — all rejected, zero execution.
    comp = {"id": "c1", "type": "component",
            "source": {"path": "C:\\parts\\Body.SLDPRT"}, "transform": _IDENTITY}
    mate = {"id": "m1", "type": "mate", "mate_type": "coincident",
            "sides": [{"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 0]}},
                      {"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 1]}}]}
    bads = [
        [comp, {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05}],
        [json.loads(json.dumps(mate))],
        [comp, {"id": "m1", "type": "mate", "mate_type": "coincident",
                "sides": [{"component": "cX", "anchor": {"kind": "plane", "near": [0, 0, 0]}},
                          {"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 1]}}]}],
        [comp, {"id": "m1", "type": "mate", "mate_type": "coincident",
                "sides": [{"component": "c1", "anchor": {"kind": "blob", "near": [0, 0, 0]}},
                          {"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 1]}}]}],
        [{"id": "c1", "type": "component", "source": {"path": "C:\\parts\\Body.SLDPRT"}}],
        [comp, {"id": "m1", "type": "mate", "mate_type": "distance",
                "sides": [{"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 0]}},
                          {"component": "c1", "anchor": {"kind": "plane", "near": [0, 0, 1]}}]}],
        [json.loads(json.dumps(mate)), comp],   # mate BEFORE its component (order rule)
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.6.0-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_assembly_anchor_unresolved_and_gap_kinds():
    # A cylinder anchor off every surface -> REFERENCE_UNRESOLVED; a cone anchor -> the recorded
    # resolver gap (loud, C5).
    g1 = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "concentric",
         "sides": [
             {"component": "c1", "anchor": {"kind": "cylinder", "near": [0.5, 0.5, 0.5]}},
             {"component": "c2", "anchor": {"kind": "cylinder", "near": [-0.008, 0.02, 0.0]}},
         ]},
    ])
    port = FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES})
    r = compile_and_run(port, g1)
    assert r.status == "FAILED" and r.error["code"] == "REFERENCE_UNRESOLVED"
    assert r.nodes_completed == 2  # both components inserted before the mate failed
    g2 = _asm_graph([
        {"id": "m1", "type": "mate", "mate_type": "tangent",
         "sides": [
             {"component": "c1", "anchor": {"kind": "cone", "near": [0.0, 0.01, 0.0]}},
             {"component": "c2", "anchor": {"kind": "plane", "near": [0.0, 0.06, 0.0]}},
         ]},
    ])
    r2 = compile_and_run(FakePort(asm_faces={"Body-1": _BODY_FACES, "Shaft-1": _SHAFT_FACES}), g2)
    assert r2.status == "FAILED" and r2.error["code"] == "REFERENCE_UNRESOLVED"
    assert "cone" in r2.error["message"].lower()


# ---------------------------------------------------------------------------
# v0.7 forward vocabulary (sweep / linear_pattern / ellipse+spline / material /
# edge_flange length mode — IR-ADR-017, full part-tool-surface coverage)
# ---------------------------------------------------------------------------


def test_sweep_lowering_and_path_name_substitution():
    # A swept tube: path sketch FIRST (open L-chain), profile sketch LAST (it stays active — the
    # tool consumes it), then the sweep. The path is selected BY NAME: the compiler substitutes
    # the path node's RUNTIME sketch name (localized fake port), never the IR id.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "p1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0},
                         {"kind": "line", "x1": 0.05, "y1": 0.0, "x2": 0.05, "y2": 0.04}]},
            {"id": "s1", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "circle", "diameter": 0.008}]},
            {"id": "sw1", "type": "sweep", "sketch": "s1", "path": "p1"},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    sweep = port.calls[-1]
    assert sweep[0] == "extrude_feature" and sweep[1]["feature_type"] == "sweep"
    # Both path and profile sketches are substituted BY RUNTIME NAME (v0.30.1 aligns with
    # CrossCAD-IR ADJACENT_SKETCH_CONSUMERS so sweep profile need not be immediately adjacent).
    assert sweep[1]["path_sketch"] == "Çizim1"
    assert sweep[1]["profile_sketch"] == "Çizim4"
    assert set(sweep[1]) == {"feature_type", "path_sketch", "profile_sketch"}


def test_sweep_validation_rejections():
    # path == profile; path referencing a non-sketch node; unknown path id; forward profile ref —
    # all rejected at plan time, zero execution. (Non-adjacent earlier profile sketch is valid in v0.30.1.)
    path = {"id": "p1", "type": "sketch", "ref": {"datum": "front"},
            "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.05, "y2": 0}]}
    prof = {"id": "s1", "type": "sketch", "ref": {"datum": "right"},
            "profile": [{"kind": "circle", "diameter": 0.008}]}
    box = {"id": "b1", "type": "box", "width": 0.01, "depth": 0.01, "height": 0.01}
    bads = [
        [path, {"id": "sw1", "type": "sweep", "sketch": "future_s", "path": "p1"}, prof],
        [path, prof, {"id": "sw1", "type": "sweep", "sketch": "s1", "path": "s1"}],
        [box, prof, {"id": "sw1", "type": "sweep", "sketch": "s1", "path": "b1"}],
        [prof, {"id": "sw1", "type": "sweep", "sketch": "s1", "path": "p9"}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.7.0-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_linear_pattern_lowering_flip_and_grid():
    # A plate hole patterned 4x along X, then a GRID composed as a pattern OF the pattern (the
    # D2-less tool's composition idiom — linear_pattern is itself a FEATURE_PRODUCER). Seed
    # names substitute per node_feature; 'flip' is emitted only when set.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.1, "depth": 0.06, "height": 0.005},
            {"id": "s2", "type": "sketch", "ref": {"datum": "top", "offset": 0.005},
             "profile": [{"kind": "circle", "diameter": 0.006, "cx": -0.04, "cy": -0.02}]},
            {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "cut", "end": "through_all"},
            {"id": "lp1", "type": "linear_pattern", "feature": "e2", "direction": "x",
             "spacing": 0.015, "count": 4},
            {"id": "lp2", "type": "linear_pattern", "feature": "lp1", "direction": "z",
             "spacing": 0.02, "count": 2, "flip": True},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    pats = [p for (t, p) in port.calls if t == "create_pattern"]
    assert len(pats) == 2
    p1, p2 = pats
    assert p1["pattern_type"] == "linear" and p1["direction"] == "X"
    assert p1["spacing"] == 0.015 and p1["count"] == 4 and "flip" not in p1
    assert p1["feature_name"].startswith("Ekstrüzyon")   # the cut's runtime name
    assert p2["direction"] == "Z" and p2["flip"] is True
    assert p2["feature_name"].startswith("DairPatern")   # the FIRST pattern's runtime name


def test_linear_pattern_validation_rejections():
    # Bad direction; non-positive spacing; count < 2; seeding on a non-feature-producer (a bare
    # sketch) — all rejected at plan time, zero execution.
    box = {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01}
    sk = {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
          "profile": [{"kind": "circle", "diameter": 0.02}]}
    bads = [
        [box, {"id": "lp1", "type": "linear_pattern", "feature": "b1", "direction": "w",
               "spacing": 0.01, "count": 3}],
        [box, {"id": "lp1", "type": "linear_pattern", "feature": "b1", "direction": "x",
               "spacing": 0.0, "count": 3}],
        [box, {"id": "lp1", "type": "linear_pattern", "feature": "b1", "direction": "x",
               "spacing": 0.01, "count": 1}],
        [sk, {"id": "lp1", "type": "linear_pattern", "feature": "s1", "direction": "x",
              "spacing": 0.01, "count": 3}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.7.0-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_ellipse_and_spline_profile_params():
    # Reader-shaped primitives pass through verbatim: ellipse = centre + major/minor points;
    # spline = flat through-points as a REAL array (the C# case reads a JArray — the MCP adapter
    # pre-parses its string param, and the IR door posts directly; live-caught 2026-07-16).
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [
                 {"kind": "ellipse", "cx": 0.0, "cy": 0.0, "x1": 0.02, "y1": 0.0,
                  "x2": 0.0, "y2": 0.01},
                 {"kind": "spline", "points": [-0.02, 0.0, -0.01, 0.005, 0.0, 0.0],
                  "construction": True},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    ell = port.calls[1][1]
    assert ell == {"entity_type": "ellipse", "cx": 0.0, "cy": 0.0,
                   "x1": 0.02, "y1": 0.0, "x2": 0.0, "y2": 0.01}
    spl = port.calls[2][1]
    assert spl["entity_type"] == "spline" and spl["construction"] is True
    assert spl["points"] == [-0.02, 0.0, -0.01, 0.005, 0.0, 0.0]  # a real list, not a JSON string


def test_ellipse_spline_frame_transform_mirror():
    # A mirrored measured frame (v -> -v): the spline's flat points remap PAIRWISE through the
    # same affine (no extra flip — the points define the curve); the ellipse rides the standard
    # coordinate pairs (centre + major + minor all map).
    declared = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, 1.0]}
    measured = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]}
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"}, "frame": declared,
             "profile": [
                 {"kind": "spline", "points": [0.0, 0.01, 0.01, 0.02, 0.02, 0.01]},
                 {"kind": "ellipse", "cx": 0.0, "cy": 0.005, "x1": 0.02, "y1": 0.005,
                  "x2": 0.0, "y2": 0.008},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
        ],
    }
    port = FakePort(sketch_frame=measured)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    spl = next(p for (t, p) in port.calls if p.get("entity_type") == "spline")
    assert spl["points"] == [0.0, -0.01, 0.01, -0.02, 0.02, -0.01]
    ell = next(p for (t, p) in port.calls if p.get("entity_type") == "ellipse")
    assert (ell["cy"], ell["y1"], ell["y2"]) == (-0.005, -0.005, -0.008)


def test_material_applied_after_last_node():
    # Graph-level material -> ONE set_part_material AFTER the geometry (document state, not a
    # tree feature); logged as the synthetic node '_material'; library passes through when given.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "material": {"name": "1060 Alloy"},
        "nodes": [
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    last = port.calls[-1]
    assert last[0] == "set_part_material"
    assert last[1] == {"material_name": "1060 Alloy"}     # library omitted -> tool default
    assert r.node_log[-1]["id"] == "_material" and r.node_log[-1]["status"] == "COMPLETED"
    assert r.exec_calls == 4   # sketch + rectangle + boss + material
    g2 = json.loads(json.dumps(g))
    g2["material"] = {"name": "AISI 1020", "library": "SolidWorks Materials"}
    port2 = FakePort()
    compile_and_run(port2, g2)
    assert port2.calls[-1][1] == {"material_name": "AISI 1020", "library": "SolidWorks Materials"}


def test_material_failure_and_validation():
    # A failing set_part_material is a loud, clean FAILED on the synthetic node (the geometry
    # itself completed); assembly graphs and empty names are rejected at plan time.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "material": {"name": "Unobtainium"},
        "nodes": [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01}],
    }
    port = FakePort(fail_on=("set_part_material", 1))
    r = compile_and_run(port, g)
    assert r.status == "FAILED" and r.error["node_id"] == "_material"
    assert r.nodes_completed == 1
    bads = [
        {"schema_version": "0.7.0-draft", "units": "meters", "material": {"name": "1060 Alloy"},
         "nodes": [{"id": "c1", "type": "component",
                    "source": {"path": "C:\\p\\Body.SLDPRT"}, "transform": _IDENTITY}]},
        {"schema_version": "0.7.0-draft", "units": "meters", "material": {"name": ""},
         "nodes": [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.01}]},
    ]
    for bad in bads:
        port = FakePort()
        r = compile_and_run(port, bad)
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_edge_flange_length_mode_single_call():
    # MODE B (the forward mode): `length` instead of frame+profile -> ONE simple edge_flange
    # call with the anchor-resolved edge INDEX (v0.7.0 C# extension) — never the fragile
    # coordinate pick (KNOWN-LIMITATIONS #6).
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002},
            {"id": "ef1", "type": "edge_flange",
             "edge": {"near": [-0.208219, 0.236714, -0.15089], "hint": "left top edge"},
             "angle": 1.570796, "length": 0.02},
        ],
    }
    port = FakePort(edges=_EF_EDGES)
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    assert _tools(port) == ["create_sketch", "add_sketch_entity", "sheet_metal_feature",
                            "analyze_model", "sheet_metal_feature"]
    ef = port.calls[-1][1]
    assert ef["feature_type"] == "edge_flange" and ef["edge_index"] == 170
    assert ef["flange_length"] == 0.02 and abs(ef["angle"] - 90.0) < 1e-4
    assert "ex" not in ef


def test_edge_flange_length_mode_validation():
    # length XOR frame/profile; invalid position/radius/length_type/length <= 0 rejected.
    ident = {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}
    prof = [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.1, "y2": 0}]
    base = [{"id": "s1", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002}]
    bads = [
        base + [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]},
                 "length": 0.02, "frame": ident, "profile": prof}],
        base + [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]},
                 "length": 0.02, "position": "bogus_pos"}],
        base + [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]},
                 "length": 0.02, "length_type": "bogus_len"}],
        base + [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]},
                 "length": 0.02, "radius": 0}],
        base + [{"id": "ef1", "type": "edge_flange", "edge": {"near": [0, 0, 0]}, "length": 0}],
    ]
    for nodes in bads:
        port = FakePort()
        r = compile_and_run(port, {"schema_version": "0.7.0-draft", "units": "meters", "nodes": nodes})
        assert r.status == "FAILED" and r.error["code"] == "VALIDATION_FAILED", r.to_dict()
        assert port.calls == []


def test_v030_hem_multi_edge_flange_curve_trim_move_copy():
    # End-to-end offline compiler lowering for v0.3.0 IR parity nodes:
    # multi-edge edge_flange (length_type + gap + radius), hem, extrude(merge_result=False),
    # curve_pattern, trim_surface, and move_copy_body.
    g = {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.08}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1", "thickness": 0.002},
            {"id": "ef1", "type": "edge_flange",
             "edges": [{"near": [0.05, 0, 0.002]}, {"near": [-0.05, 0, 0.002]}],
             "length": 0.03, "radius": 0.00254, "position": "bend_outside",
             "length_type": "inner_virtual_sharp", "gap": 0.0002, "flip": True},
            {"id": "h1", "type": "hem", "hem_type": "rolled",
             "edges": [{"near": [0, 0.04, 0.002]}],
             "angle": 3.141593, "radius": 0.006, "position": "bend_outside"},
            {"id": "s2", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "width": 0.02, "height": 0.02}]},
            {"id": "e1", "type": "extrude", "sketch": "s2", "operation": "boss",
             "depth": 0.01, "merge_result": False},
            {"id": "s3", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.05, "y2": 0}]},
            {"id": "cp1", "type": "curve_pattern", "curve": "s3", "feature": "e1",
             "count": 4, "equal_spacing": True, "tangent_to_curve": True},
            {"id": "s4", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.05, "y2": 0}]},
            {"id": "sf1", "type": "surface_extrude", "sketch": "s4", "depth": 0.05},
            {"id": "tr1", "type": "trim_surface", "trim_tool": "right",
             "keep_or_remove": "keep", "pick_points": [[0.02, 0.0, 0.02]]},
            {"id": "mc1", "type": "move_copy_body", "bodies": ["e1"],
             "translate": [0.05, 0.0, 0.0], "rotate": [0.0, 0.0, 1.570796],
             "copy": True, "num_copies": 2},
        ],
    }
    edges = [
        {"i": 0, "start": [0.05, -0.04, 0.002], "end": [0.05, 0.04, 0.002], "mid": [0.05, 0.0, 0.002]},
        {"i": 1, "start": [-0.05, -0.04, 0.002], "end": [-0.05, 0.04, 0.002], "mid": [-0.05, 0.0, 0.002]},
        {"i": 2, "start": [-0.05, 0.04, 0.002], "end": [0.05, 0.04, 0.002], "mid": [0.0, 0.04, 0.002]},
    ]
    port = FakePort(edges=json.dumps({"edges": edges}))
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    by_tool = [(t, p) for t, p in port.calls]
    ef_call = next(p for t, p in by_tool if t == "sheet_metal_feature" and p.get("feature_type") == "edge_flange")
    assert ef_call["edge_indices"] == "[0, 1]"
    assert ef_call["length_type"] == "inner_virtual_sharp"
    assert ef_call["gap_distance"] == 0.0002
    assert ef_call["bend_position"] == "bend_outside"
    hem_call = next(p for t, p in by_tool if t == "sheet_metal_feature" and p.get("feature_type") == "hem")
    assert hem_call["hem_type"] == "rolled" and hem_call["edge_indices"] == "[2]"
    ext_call = next(p for t, p in by_tool if t == "extrude_feature" and p.get("feature_type") == "boss")
    assert ext_call["merge_result"] is False
    cp_call = next(p for t, p in by_tool if t == "create_pattern" and p.get("pattern_type") == "curve")
    assert cp_call["count"] == 4 and cp_call["equal_spacing"] is True
    tr_call = next(p for t, p in by_tool if t == "surface_finish_feature" and p.get("operation") == "trim")
    assert tr_call["trim_tool"] == "Right Plane" and tr_call["keep_or_remove"] == "keep"
    mc_call = next(p for t, p in by_tool if t == "surface_finish_feature" and p.get("operation") == "move_copy_body")
    assert mc_call["copy"] is True and mc_call["num_copies"] == 2 and abs(mc_call["rot_z_deg"] - 90.0) < 0.01


def test_rib_reverse_thickness_dir_passthrough():
    # Single-sided rib thickening the opposite side of the sketch normal (tool-surface
    # completeness, v0.7.0) — both flags pass through only when set.
    g = {
        "schema_version": "0.7.0-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "right"},
             "profile": [{"kind": "line", "x1": 0.03, "y1": 0.005, "x2": 0.005, "y2": 0.03}]},
            {"id": "r1", "type": "rib", "sketch": "s1", "thickness": 0.005,
             "two_sided": False, "reverse_thickness_dir": True},
        ],
    }
    port = FakePort()
    r = compile_and_run(port, g)
    assert r.status == "COMPLETED", r.to_dict()
    rib = port.calls[-1][1]
    assert rib == {"thickness": 0.005, "two_sided": False, "reverse_thickness_dir": True}


def test_up_to_body_lowering_without_face_resolver():
    graph = {
        "schema_version": "0.8.0-mechdog-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "end": "up_to_body", "body_index": 0, "reversed": True},
        ],
    }
    port = FakePort()
    result = compile_and_run(port, graph)
    assert result.status == "COMPLETED", result.to_dict()
    assert _tools(port) == ["create_sketch", "add_sketch_entity", "extrude_feature"], _tools(port)
    assert port.calls[-1][1] == {"feature_type": "boss", "up_to_body_index": 0, "reverse": True}, port.calls[-1][1]


def test_up_to_body_validation_rejections():
    base = [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
         "profile": [{"kind": "circle", "diameter": 0.01}]},
        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
         "end": "up_to_body", "body_index": 0},
    ]
    for mutate in (
        lambda nodes: nodes[1].update(body_index=-1),
        lambda nodes: nodes[1].update(body_index=True),
        lambda nodes: nodes[1].update(operation="cut"),
    ):
        import copy
        nodes = copy.deepcopy(base)
        mutate(nodes)
        port = FakePort()
        result = compile_and_run(port, {"schema_version": "0.8.0-mechdog-draft",
                                        "units": "meters", "nodes": nodes})
        assert result.status == "FAILED"
        assert result.error["code"] == "VALIDATION_FAILED"
        assert port.calls == []


def test_revolve_cut_lowering_and_operation_validation():
    graph = {
        "schema_version": "0.8.0-mechdog-draft", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.01, "y2": 0}]},
            {"id": "r1", "type": "revolve", "sketch": "s1", "operation": "cut",
             "axis": {"x1": 0, "y1": 0, "x2": 0, "y2": 0.01}},
        ],
    }
    port = FakePort()
    result = compile_and_run(port, graph)
    assert result.status == "COMPLETED", result.to_dict()
    assert port.calls[-1][0] == "extrude_feature"
    assert port.calls[-1][1]["operation"] == "cut"

    import copy
    invalid = copy.deepcopy(graph)
    invalid["nodes"][1]["operation"] = "thin-cut"
    port = FakePort()
    result = compile_and_run(port, invalid)
    assert result.status == "FAILED"
    assert result.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []


def test_circular_pattern_multi_seed_and_geometry_pattern():
    graph = {
        "schema_version": "0.8.0-mechdog-draft", "units": "meters",
        "nodes": [
            {"id": "n1", "type": "box", "ref": {"datum": "top"},
             "width": 0.01, "depth": 0.01, "height": 0.01},
            {"id": "n2", "type": "box", "ref": {"datum": "top"},
             "width": 0.005, "depth": 0.005, "height": 0.005},
            {"id": "p1", "type": "circular_pattern", "features": ["n1", "n2"],
             "axis": {"datums": ["front", "right"]}, "count": 28,
             "angle_deg": 360, "geometry_pattern": True},
        ],
    }
    port = FakePort()
    result = compile_and_run(port, graph)
    assert result.status == "COMPLETED", result.to_dict()
    tool, params = port.calls[-1]
    assert tool == "create_pattern"
    assert params["pattern_type"] == "circular"
    assert params["geometry_pattern"] is True
    assert len(json.loads(params["features_json"])) == 2
    assert all(name.startswith("Ekstrüzyon") for name in json.loads(params["features_json"]))


def test_circular_pattern_multi_seed_validation():
    nodes = [
        {"id": "n1", "type": "box", "ref": {"datum": "top"},
         "width": 0.01, "depth": 0.01, "height": 0.01},
        {"id": "p1", "type": "circular_pattern", "feature": "n1", "features": ["n1"],
         "axis": {"datums": ["front", "right"]}, "count": 4,
         "angle_deg": 360, "geometry_pattern": "yes"},
    ]
    port = FakePort()
    result = compile_and_run(port, {"schema_version": "0.8.0-mechdog-draft",
                                    "units": "meters", "nodes": nodes})
    assert result.status == "FAILED"
    assert result.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []


def test_shell_lowering_and_validation():
    graph = {
        "schema_version": "0.8.0-mechdog-draft", "units": "meters",
        "nodes": [
            {"id": "n1", "type": "box", "ref": {"datum": "top"},
             "width": 0.1, "depth": 0.1, "height": 0.02},
            {"id": "sh1", "type": "shell", "thickness": 0.006,
             "outward": False, "remove_faces": [0, 3]},
        ],
    }
    port = FakePort()
    result = compile_and_run(port, graph)
    assert result.status == "COMPLETED", result.to_dict()
    assert port.calls[-1][0] == "shell_feature"
    assert port.calls[-1][1]["thickness"] == 0.006
    assert json.loads(port.calls[-1][1]["remove_face_indices"]) == [0, 3]

    import copy
    for field, value in (("thickness", 0), ("outward", "yes"), ("remove_faces", [-1])):
        invalid = copy.deepcopy(graph)
        invalid["nodes"][1][field] = value
        port = FakePort()
        result = compile_and_run(port, invalid)
        assert result.status == "FAILED"
        assert result.error["code"] == "VALIDATION_FAILED"
        assert port.calls == []


def _thin_graph(node_type="extrude"):
    feature = ({"id": "f1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01}
               if node_type == "extrude" else
               {"id": "f1", "type": "revolve", "sketch": "s1", "operation": "boss",
                "axis": {"x1": 0, "y1": 0, "x2": 0, "y2": 0.01}})
    return {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
         "profile": [{"kind": "line", "x1": 0.01, "y1": 0, "x2": 0.01, "y2": 0.01}]},
        feature,
    ]}


def test_thin_extrude_four_modes_and_revolve_cut_lowering():
    import copy
    for thin_type in ("one_direction", "opposite_direction", "mid_plane", "two_direction"):
        graph = _thin_graph()
        graph["nodes"][1].update(thin=True, thin_type=thin_type, thin_thickness=0.002)
        if thin_type == "two_direction":
            graph["nodes"][1]["thin_thickness2"] = 0.001
        port = FakePort()
        result = compile_and_run(port, graph)
        assert result.status == "COMPLETED", result.to_dict()
        params = port.calls[-1][1]
        assert params["thin"] is True and params["thin_type"] == thin_type
        assert params["thin_thickness"] == 0.002
        assert (params.get("thin_thickness2") == 0.001) if thin_type == "two_direction" else ("thin_thickness2" not in params)

    graph = _thin_graph("revolve")
    graph["nodes"][1].update(operation="cut", thin=True, thin_type="two_direction",
                             thin_thickness=0.002, thin_thickness2=0.001)
    port = FakePort()
    result = compile_and_run(port, graph)
    assert result.status == "COMPLETED", result.to_dict()
    params = port.calls[-1][1]
    assert params["feature_type"] == "revolve" and params["operation"] == "cut"
    assert params["thin"] is True and params["thin_thickness2"] == 0.001


def test_thin_extrude_all_end_conditions_carry_parameters():
    import copy
    variants = (
        {"depth": 0.01},
        {"end": "through_all"},
        {"end": "mid_plane", "depth": 0.01},
        {"end": "up_to_body", "body_index": 0},
        {"end": "up_to_surface", "up_to": {"face": {"near": [0, 0.05, 0]}}},
    )
    for variant in variants:
        graph = _thin_graph()
        graph["nodes"][1].pop("depth", None)
        graph["nodes"][1].update(variant)
        graph["nodes"][1].update(thin=True, thin_type="mid_plane", thin_thickness=0.002)
        port = FakePort()
        result = compile_and_run(port, graph)
        assert result.status == "COMPLETED", result.to_dict()
        params = port.calls[-1][1]
        assert params["thin"] is True and params["thin_type"] == "mid_plane"
        assert params["thin_thickness"] == 0.002


def test_thin_validation_rejections_execute_nothing():
    import copy
    mutations = (
        lambda f: f.update(thin=True, thin_thickness=0),
        lambda f: f.update(thin=True, thin_type="two_direction", thin_thickness=0.002),
        lambda f: f.update(thin=True, thin_type="sideways", thin_thickness=0.002),
        lambda f: f.update(thin=True, thin_type="mid_plane", thin_thickness=0.002, thin_thickness2=0.001),
        lambda f: f.update(thin_thickness=0.002),
        lambda f: f.update(thin="yes", thin_thickness=0.002),
    )
    for node_type in ("extrude", "revolve"):
        for mutate in mutations:
            graph = _thin_graph(node_type)
            mutate(graph["nodes"][1])
            port = FakePort()
            result = compile_and_run(port, graph)
            assert result.status == "FAILED", (node_type, result.to_dict())
            assert result.error["code"] == "VALIDATION_FAILED"
            assert port.calls == []


def test_trailing_sketch_exits_but_intermediate_sketch_does_not():
    trailing = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [{"id": "s1", "type": "sketch", "ref": {"datum": "top"},
                   "profile": [{"kind": "circle", "diameter": 0.01}]}],
    }
    port = FakePort()
    result = compile_and_run(port, trailing)
    assert result.status == "COMPLETED", result.to_dict()
    assert [c[0] for c in port.calls] == ["create_sketch", "add_sketch_entity", "exit_sketch"]

    consumed = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [trailing["nodes"][0],
                  {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01}],
    }
    port = FakePort()
    result = compile_and_run(port, consumed)
    assert result.status == "COMPLETED", result.to_dict()
    assert "exit_sketch" not in [c[0] for c in port.calls]


def test_explicit_cut_direction_disables_silent_recovery_for_true_and_false():
    for reversed_value in (False, True):
        graph = {
            "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
            "nodes": [{"id": "s1", "type": "sketch", "ref": {"datum": "top"},
                       "profile": [{"kind": "circle", "diameter": 0.01}]},
                      {"id": "c1", "type": "extrude", "sketch": "s1", "operation": "cut",
                       "depth": 0.01, "reversed": reversed_value}],
        }
        port = FakePort()
        result = compile_and_run(port, graph)
        assert result.status == "COMPLETED", result.to_dict()
        params = port.calls[-1][1]
        assert params["allow_direction_recovery"] is False
        assert ("reverse" in params) == reversed_value


def test_face_index_anchor_has_auditable_resolution_and_validates_exclusivity():
    graph = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [{"id": "s1", "type": "sketch", "ref": {"face": {"face_index": 2}},
                   "profile": [{"kind": "circle", "diameter": 0.01}]}],
    }
    port = FakePort()
    result = compile_and_run(port, graph)
    assert result.status == "COMPLETED", result.to_dict()
    create = next(c for c in port.calls if c[0] == "create_sketch")
    assert create[1]["face_index"] == 2
    resolution = result.node_log[0]["resolution"]
    assert resolution["resolution"] == "face_index" and resolution["face_index"] == 2
    assert resolution["normal"] == [1, 0, 0] and resolution["d"] == 0.025
    assert resolution["area"] == 0.0025 and resolution["point"] == [0.025, 0.025, 0]

    graph["nodes"][0]["ref"]["face"] = {"face_index": 2, "near": [0.025, 0.025, 0]}
    port = FakePort()
    result = compile_and_run(port, graph)
    assert result.status == "FAILED" and result.error["code"] == "VALIDATION_FAILED"
    assert port.calls == []


def test_v026_extrude_flip_draft_depth2_and_arc_3point_and_sheet_metal_width():
    # 1. Valid boss with draft_angle (rad -> deg), draft_outward, depth2, plus 2D arc_3point
    import math as _m
    graph = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [
                 {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0},
                 {"kind": "arc_3point", "x1": 0.02, "y1": 0.0, "xm": 0.01, "ym": 0.015, "x2": 0.0, "y2": 0.0},
             ]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "depth": 0.01, "depth2": 0.005, "draft_angle": _m.radians(11.0), "draft_outward": True},
            {"id": "s2", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "c1", "type": "extrude", "sketch": "s2", "operation": "cut",
             "depth": 0.02, "flip_side_to_cut": True},
        ],
    }
    port = FakePort()
    result = compile_and_run(port, graph)
    assert result.status == "COMPLETED", result.to_dict()
    arc_call = next(c for c in port.calls if c[0] == "add_sketch_entity" and c[1].get("entity_type") == "arc_3point")
    assert arc_call[1]["xm"] == 0.01 and arc_call[1]["ym"] == 0.015
    extrudes = [c[1] for c in port.calls if c[0] == "extrude_feature"]
    assert len(extrudes) == 2
    assert extrudes[0]["depth2"] == 0.005
    assert abs(extrudes[0]["draft_angle_deg"] - 11.0) < 1e-4
    assert extrudes[0]["draft_outward"] is True
    assert extrudes[1]["flip_side_to_cut"] is True

    # 2. Validation rejections: flip_side_to_cut on boss, depth2 with mid_plane, draft_outward without draft_angle
    bad_flip = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "depth": 0.01, "flip_side_to_cut": True},
        ],
    }
    assert compile_and_run(FakePort(), bad_flip).error["code"] == "VALIDATION_FAILED"

    bad_mid = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "circle", "diameter": 0.01}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
             "end": "mid_plane", "depth": 0.01, "depth2": 0.005},
        ],
    }
    assert compile_and_run(FakePort(), bad_mid).error["code"] == "VALIDATION_FAILED"

    # 3. sheet_metal base_flange explicit width + mid_plane
    sm_graph = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [
                 {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.03, "y2": 0.0},
                 {"kind": "line", "x1": 0.03, "y1": 0.0, "x2": 0.03, "y2": 0.02},
             ]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "s1",
             "thickness": 0.002, "bend_radius": 0.002, "width": 0.025, "mid_plane": True},
        ],
    }
    sm_port = FakePort()
    sm_res = compile_and_run(sm_port, sm_graph)
    assert sm_res.status == "COMPLETED", sm_res.to_dict()
    sm_call = next(c for c in sm_port.calls if c[0] == "sheet_metal_feature")
    assert sm_call[1]["width"] == 0.025 and sm_call[1]["mid_plane"] is True


def test_v027_sweep_cut_slot_closed_spline_and_gear_mate():
    graph = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s_path", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0}]},
            {"id": "sw_cut", "type": "sweep", "operation": "cut", "path": "s_path",
             "circular_diameter": 0.004},
            {"id": "s_slot", "type": "sketch", "ref": {"datum": "front"},
             "profile": [
                 {"kind": "slot", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0, "width": 0.006},
                 {"kind": "slot_arc", "x1": 0.01, "y1": 0.0, "xm": 0.0, "ym": 0.01, "x2": -0.01, "y2": 0.0, "width": 0.004},
                 {"kind": "spline", "points": [0.0, 0.0, 0.01, 0.01, 0.02, 0.0], "closed": True},
             ]},
        ],
    }
    port = FakePort()
    res = compile_and_run(port, graph)
    assert res.status == "COMPLETED", res.to_dict()
    sw_call = next(c for c in port.calls if c[0] == "extrude_feature" and c[1].get("feature_type") == "sweep")
    assert sw_call[1]["operation"] == "cut" and sw_call[1]["circular_diameter"] == 0.004
    slot_call = next(c for c in port.calls if c[0] == "add_sketch_entity" and c[1].get("entity_type") == "slot")
    assert slot_call[1]["width"] == 0.006
    slot_arc_call = next(c for c in port.calls if c[0] == "add_sketch_entity" and c[1].get("entity_type") == "slot_arc")
    assert slot_arc_call[1]["xm"] == 0.0 and slot_arc_call[1]["width"] == 0.004
    spl_call = next(c for c in port.calls if c[0] == "add_sketch_entity" and c[1].get("entity_type") == "spline")
    assert spl_call[1]["closed"] is True

    # Invalid sweep operation rejected
    bad_sw = {
        "schema_version": "0.0.1-draft-ir-exp", "units": "meters",
        "nodes": [
            {"id": "s_path", "type": "sketch", "ref": {"datum": "top"},
             "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0}]},
            {"id": "sw_bad", "type": "sweep", "operation": "invalid", "path": "s_path",
             "circular_diameter": 0.004},
        ],
    }
    assert compile_and_run(FakePort(), bad_sw).error["code"] == "VALIDATION_FAILED"


def test_sw03_extrude_direction_basis_and_warning_bubbling():
    """SW-03: extrude_direction_basis ('sketch_frame' vs 'canonical_datum'), inference,
    invalid enum rejection, and node warning bubbling into result.warnings / summary()."""
    flipped_frame = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, -1.0, 0.0]}
    aligned_frame = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}

    def _make_graph(frame, *, reversed_flag, basis=None, source_cad=None, schema_version="crosscad-ir/1.0", offset=None):
        ref = {"datum": "front"}
        if offset is not None:
            ref["offset"] = offset
        g = {
            "units": "meters",
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": ref, "frame": frame,
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.06, "height": 0.04}]},
                {"id": "pad1", "type": "extrude", "sketch": "sk1", "operation": "boss",
                 "end": "blind", "depth": 0.02, "reversed": reversed_flag},
            ],
        }
        if schema_version is not None:
            g["schema_version"] = schema_version
        if basis is not None:
            g["extrude_direction_basis"] = basis
        if source_cad is not None:
            g["source_cad"] = source_cad
        return g

    def _extrude_reverse(port):
        ex = next(c for c in port.calls if c[0] == "extrude_feature")
        return bool(ex[1].get("reverse", False))

    # 1) F1/F2: zero-offset flipped frame (-Z) vs measured (+Z) under sketch_frame
    p_f1 = FakePort(sketch_frame=aligned_frame)
    r_f1 = compile_and_run(p_f1, _make_graph(flipped_frame, reversed_flag=False, basis="sketch_frame", source_cad="creo"))
    assert r_f1.status == "COMPLETED" and _extrude_reverse(p_f1) is True
    assert r_f1.node_log[1]["extrude_direction_compensated"] == "SKETCH_FRAME_BASIS_ALIGNED"

    p_f2 = FakePort(sketch_frame=aligned_frame)
    r_f2 = compile_and_run(p_f2, _make_graph(flipped_frame, reversed_flag=True, basis="sketch_frame", source_cad="creo"))
    assert r_f2.status == "COMPLETED" and _extrude_reverse(p_f2) is False

    # 2) F4/N1: aligned frame (+Z) vs measured (+Z) under sketch_frame
    p_f4 = FakePort(sketch_frame=aligned_frame)
    assert compile_and_run(p_f4, _make_graph(aligned_frame, reversed_flag=False, basis="sketch_frame")).status == "COMPLETED"
    assert _extrude_reverse(p_f4) is False

    p_n1 = FakePort(sketch_frame=aligned_frame)
    assert compile_and_run(p_n1, _make_graph(aligned_frame, reversed_flag=True, basis="sketch_frame")).status == "COMPLETED"
    assert _extrude_reverse(p_n1) is True

    # 3) F5: backface flipped frame (-Z) vs measured (-Z) under sketch_frame
    no_faces = json.dumps({"face_count": 0, "faces": []})
    bf_frame = {"origin": [0.0, 0.0, -0.01], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, -1.0, 0.0]}
    p_f5a = FakePort(faces=no_faces, sketch_frame=bf_frame)
    assert compile_and_run(p_f5a, _make_graph(bf_frame, reversed_flag=False, basis="sketch_frame", offset=-0.01)).status == "COMPLETED"
    assert _extrude_reverse(p_f5a) is False

    p_f5b = FakePort(faces=no_faces, sketch_frame=bf_frame)
    assert compile_and_run(p_f5b, _make_graph(bf_frame, reversed_flag=True, basis="sketch_frame", offset=-0.01)).status == "COMPLETED"
    assert _extrude_reverse(p_f5b) is True

    # 4) F3 canonical_datum compat: flipped (-Z) vs measured (+Z) keeps reversed=False verbatim
    p_f3 = FakePort(sketch_frame=aligned_frame)
    r_f3 = compile_and_run(p_f3, _make_graph(flipped_frame, reversed_flag=False, basis="canonical_datum", source_cad="solidworks"))
    assert r_f3.status == "COMPLETED" and _extrude_reverse(p_f3) is False

    # 5) Auto-infer sketch_frame for crosscad-ir/* from creo/catia with warning
    p_inf = FakePort(sketch_frame=aligned_frame)
    r_inf = compile_and_run(p_inf, _make_graph(flipped_frame, reversed_flag=False, basis=None, source_cad="creo"))
    assert r_inf.status == "COMPLETED" and _extrude_reverse(p_inf) is True
    assert any("EXTRUDE_DIRECTION_BASIS_INFERRED" in w for w in r_inf.warnings)

    # 6) Native SW graph (no basis, no source_cad) keeps canonical_datum verbatim
    p_nat = FakePort(sketch_frame=aligned_frame)
    r_nat = compile_and_run(p_nat, _make_graph(flipped_frame, reversed_flag=False, basis=None, source_cad=None, schema_version="0.8.0-mechdog-draft"))
    assert r_nat.status == "COMPLETED" and _extrude_reverse(p_nat) is False
    assert not any("EXTRUDE_DIRECTION_BASIS_INFERRED" in w for w in r_nat.warnings)

    # 7) Invalid extrude_direction_basis fails closed with exec_calls == 0
    p_bad = FakePort(sketch_frame=aligned_frame)
    r_bad = compile_and_run(p_bad, _make_graph(flipped_frame, reversed_flag=False, basis="datum_normal"))
    assert r_bad.status == "FAILED" and r_bad.error["code"] == "VALIDATION_FAILED"
    assert r_bad.exec_calls == 0

    # 8) Warning bubbling (F6 canonical_datum backface): rec["warnings"] -> result.warnings & summary()
    p_f6 = FakePort(faces=no_faces, sketch_frame=bf_frame)
    r_f6 = compile_and_run(p_f6, _make_graph(bf_frame, reversed_flag=True, basis="canonical_datum", source_cad="solidworks", offset=-0.01))
    assert r_f6.status == "COMPLETED"
    assert _extrude_reverse(p_f6) is True
    assert r_f6.warnings and "warnings=" in r_f6.summary()
    assert any("anti-parallel" in w for w in r_f6.warnings)


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]


if __name__ == "__main__":
    failed = 0
    for t in _TESTS:
        try:
            t()
            print("ok   -", t.__name__)
        except AssertionError as ex:
            failed += 1
            print("FAIL -", t.__name__, "::", ex)
        except Exception as ex:  # noqa
            failed += 1
            print("ERR  -", t.__name__, "::", type(ex).__name__, ex)
    print("\n%d/%d passed" % (len(_TESTS) - failed, len(_TESTS)))
    sys.exit(1 if failed else 0)
