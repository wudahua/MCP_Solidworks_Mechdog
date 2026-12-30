"""v0.35.0 regression tests: multi-split lineage, horseshoe boundary collinearity guard,
surface_offset nearest-face fallback with surface set, mirror_body point hints,
checkpoint multi-body suffix & absorbed-surface resume, and untrim non-absorbed rollback."""
from __future__ import annotations

import hashlib
import json
import math
import pathlib
import sys
import tempfile
import unittest
import uuid

REPO = pathlib.Path(__file__).resolve().parents[3]
for _p in (REPO, REPO / "compiler" / "solidworks", REPO / "adapters" / "claude"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from pycompiler import compiler as pycompiler_mod  # noqa: E402

SURFACE_CS = (
    REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Surface.cs"
)
SERVICE_CS = (
    REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.cs"
)
FEATURES_CS = (
    REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Features.cs"
)


class _StubSurfacePort:
    """Deterministic ExecutionPort stub for compiler surfacing planning tests."""

    def __init__(self, *, faces_payload=None, feature_name_by_op=None):
        self.calls: list[tuple[str, dict]] = []
        self._sv = 1
        self._sk_idx = 0
        self._sk3d_idx = 0
        self._faces_payload = faces_payload or {"faces": []}
        self._feature_name_by_op = dict(feature_name_by_op or {})

    def get_state(self):
        return self._sv

    def execute(self, tool, params, expected_state_version):
        self.calls.append((tool, dict(params)))
        if tool == "analyze_model":
            atype = params.get("analysis_type")
            payload = self._faces_payload if atype == "faces" else {"edges": [], "features": []}
            return {
                "status": "COMPLETED",
                "state_version": self._sv,
                "cadState": {"features": [json.dumps(payload)]},
            }
        self._sv += 1
        res_geom = None
        if tool == "create_sketch":
            self._sk_idx += 1
            feat_name = f"Sketch{self._sk_idx}"
            res_geom = {
                "frame": {
                    "origin": [0.0, 0.0, 0.0],
                    "xdir": [1.0, 0.0, 0.0],
                    "ydir": [0.0, 1.0, 0.0],
                }
            }
        elif tool == "create_3d_sketch":
            self._sk3d_idx += 1
            feat_name = f"3DSketch{self._sk3d_idx}"
        elif tool in ("add_3d_sketch_entity", "exit_sketch"):
            feat_name = f"3DSketch{self._sk3d_idx}"
        elif tool == "surface_feature":
            ft = params.get("feature_type", "surf")
            feat_name = self._feature_name_by_op.get(ft, f"Surface-{ft}-{self._sv}")
        elif tool == "add_edge_feature":
            # Simulate multi-sheet cosmetic fillet pass-through returning same body name
            feat_name = self._feature_name_by_op.get("fillet", "圆角153")
        else:
            feat_name = f"Feat{self._sv}"
        resp = {
            "status": "COMPLETED",
            "state_version": self._sv,
            "cadState": {"features": [feat_name], "activeDocument": "TestPart.SLDPRT"},
        }
        if res_geom is not None:
            resp["result_geometry"] = res_geom
        return resp


class _ResumeSuffixPort:
    supports_live_reconcile = True

    def __init__(self, live_features):
        self.sv = 10
        self.live_features = list(live_features)
        self.write_calls = []

    def get_state(self):
        return self.sv

    def get_server_info(self):
        return {"stateVersion": self.sv, "server_instance": "srv-1"}

    def probe_resume_model(self, state_version, is_assembly=False):
        return {
            "server_instance": "srv-1",
            "state_version": self.sv,
            "active_document": "ps5_stage.SLDPRT",
            "document_type": "PART",
            "active_sketch": None,
            "features": list(self.live_features),
            "components": [],
            "error": None,
        }

    def execute_with_id(self, tool, params, state_version, operation_id=None, on_op_id=None):
        op_id = operation_id or str(uuid.uuid4())
        if on_op_id is not None:
            on_op_id(op_id)
        if not tool.startswith("analyze_"):
            self.write_calls.append((tool, dict(params)))
        self.sv += 1
        return {
            "status": "COMPLETED",
            "operationId": op_id,
            "stateVersion": self.sv,
            "server_instance": "srv-1",
            "cadState": {"activeDocument": "ps5_stage.SLDPRT", "features": ["圆角1"]},
        }


class TestV0350SurfaceConvergence(unittest.TestCase):
    def test_checkpoint_resume_accepts_multibody_bracket_suffix_in_node_features(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "direct_edge_coords": True,
            "nodes": [
                {"id": "b1", "type": "box", "ref": {"datum": "top"}, "width": 0.04, "depth": 0.04, "height": 0.01},
                {"id": "f1", "type": "fillet", "radius": 0.001, "edges": [{"near": [0.02, 0.02, 0.005]}]},
            ],
        }
        norm = pycompiler_mod.normalize_crosscad_ir(graph)
        sha = hashlib.sha256(
            json.dumps(norm, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            ckpt = str(pathlib.Path(td) / "ckpt.json")
            pathlib.Path(ckpt).write_text(
                json.dumps({
                    "checkpoint_schema": 2,
                    "graph_sha256": sha,
                    "document": "ps5_stage.SLDPRT",
                    "server_instance": "srv-1",
                    "completed_nodes": 1,
                    "nodes_total": 2,
                    "last_completed_id": "b1",
                    "node_features": {"b1": "删除面8[1]"},
                }),
                encoding="utf-8",
            )
            port = _ResumeSuffixPort([{"name": "删除面8", "type": "DeleteFace"}])
            res = pycompiler_mod.compile_and_run(port, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(res.status, "COMPLETED", res.summary())
            self.assertEqual(len(port.write_calls), 1)

    def test_checkpoint_resume_tolerates_absorbed_intermediate_ruled_surface(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "direct_edge_coords": True,
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0}],
                },
                {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.01},
                {"id": "n3", "type": "ruled_surface", "surface": "n2", "ruled_type": "tangent", "distance": 0.002},
                {"id": "n4", "type": "untrim_surface", "surface": "n2"},
                {"id": "n5", "type": "box", "ref": {"datum": "top"}, "width": 0.02, "depth": 0.02, "height": 0.01},
                {"id": "n6", "type": "fillet", "radius": 0.001, "edges": [{"near": [0.01, 0.01, 0.005]}]},
            ],
        }
        norm = pycompiler_mod.normalize_crosscad_ir(graph)
        sha = hashlib.sha256(
            json.dumps(norm, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            ckpt = str(pathlib.Path(td) / "ckpt_ruled.json")
            pathlib.Path(ckpt).write_text(
                json.dumps({
                    "checkpoint_schema": 2,
                    "graph_sha256": sha,
                    "document": "ps5_stage.SLDPRT",
                    "server_instance": "srv-1",
                    "completed_nodes": 5,
                    "nodes_total": 6,
                    "last_completed_id": "n5",
                    "node_features": {
                        "n1": "草图1",
                        "n2": "曲面-拉伸1",
                        "n3": "直纹曲面1",
                        "n4": "曲面-拉伸1",
                        "n5": "凸台-拉伸1",
                    },
                }),
                encoding="utf-8",
            )
            # 直纹曲面1 was absorbed by untrim_surface n4, while n1, n2, n4, and last_completed n5 are all present
            port = _ResumeSuffixPort([
                {"name": "草图1", "type": "ProfileFeature"},
                {"name": "曲面-拉伸1", "type": "ExtruRefSurface"},
                {"name": "凸台-拉伸1", "type": "Extrusion"},
            ])
            res = pycompiler_mod.compile_and_run(port, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(res.status, "COMPLETED", res.summary())
            self.assertEqual(len(port.write_calls), 1)

    def test_surface_boundary_collinearity_guard_preserves_horseshoe_radial_order(self):
        # 5 radial 3D-sketch profiles arranged on a 270 deg horseshoe arc of radius 18 mm -> max_perp >> 0.35 * span
        nodes = []
        angles_deg = [0.0, 67.5, 135.0, 202.5, 270.0]
        r = 0.018
        for idx, ang in enumerate(angles_deg, start=1):
            rad = math.radians(ang)
            cx, cz = r * math.cos(rad), r * math.sin(rad)
            nodes.append({
                "id": f"sk{idx}",
                "type": "sketch_3d",
                "profile": [{"kind": "spline", "points": [cx, 0.0, cz, cx + 0.003, 0.002, cz]}],
            })
        nodes.append({
            "id": "sb_horseshoe",
            "type": "surface_boundary",
            "profiles": ["sk1", "sk2", "sk3", "sk4", "sk5"],
        })
        graph = {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": nodes}
        port = _StubSurfacePort()
        res = pycompiler_mod.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.summary())
        bnd_calls = [c for c in port.calls if c[0] == "surface_feature" and c[1].get("feature_type") == "boundary"]
        self.assertEqual(len(bnd_calls), 1)
        self.assertEqual(
            json.loads(bnd_calls[0][1]["profiles"]),
            ["3DSketch1", "3DSketch2", "3DSketch3", "3DSketch4", "3DSketch5"],
        )

    def test_surface_boundary_collinear_scrambled_ribs_still_sort_spatially(self):
        # 3 collinear parallel 3D-sketch ribs scrambled as X = [0.0, 0.04, 0.02] -> max_perp == 0 <= 0.35 * span -> sorted [1, 3, 2]
        nodes = []
        for idx, cx in enumerate((0.0, 0.04, 0.02), start=1):
            nodes.append({
                "id": f"sk{idx}",
                "type": "sketch_3d",
                "profile": [{"kind": "spline", "points": [cx, 0.0, 0.0, cx, 0.01, 0.0]}],
            })
        nodes.append({
            "id": "sb_ribs",
            "type": "surface_boundary",
            "profiles": ["sk1", "sk2", "sk3"],
        })
        graph = {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": nodes}
        port = _StubSurfacePort()
        res = pycompiler_mod.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.summary())
        bnd_calls = [c for c in port.calls if c[0] == "surface_feature" and c[1].get("feature_type") == "boundary"]
        self.assertEqual(json.loads(bnd_calls[0][1]["profiles"]), ["3DSketch1", "3DSketch3", "3DSketch2"])

    def test_surface_offset_runs_nearest_face_fallback_even_when_surface_is_set(self):
        # Anchor at [-0.002, -0.0156, 0.0081]; live face 1 is 9 mm away (beyond strict resolve_face_by_anchor 5 mm tol, within 25 mm fallback)
        faces_payload = {
            "faces": [
                {"i": 0, "area": 0.0040, "point": [-0.055, -0.030, -0.030], "normal": [0.0, 1.0, 0.0]},
                {"i": 1, "area": 0.0005, "point": [-0.002, -0.0156, 0.0170], "normal": [0.0, 1.0, 0.0]},
            ]
        }
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "profile": [{"kind": "line", "x1": -0.01, "y1": 0.0, "x2": 0.0, "y2": 0.0}],
                },
                {"id": "se1", "type": "surface_extrude", "sketch": "sk1", "depth": 0.02},
                {
                    "id": "so1",
                    "type": "surface_offset",
                    "surface": "se1",
                    "face_anchors": [{"near": [-0.002, -0.0156, 0.0081], "normal": [0.0, 1.0, 0.0]}],
                    "distance": 0.001,
                },
            ],
        }
        port = _StubSurfacePort(faces_payload=faces_payload)
        res = pycompiler_mod.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.summary())
        off_calls = [c for c in port.calls if c[0] == "surface_feature" and c[1].get("feature_type") == "offset"]
        self.assertEqual(len(off_calls), 1)
        self.assertEqual(json.loads(off_calls[0][1]["face_indices"]), [1])

    def test_surface_offset_preserves_small_face_when_surface_is_set_inside_large_aabb(self):
        # Small D-pad/button face i=1 (area=8e-6 < 1.5e-5) inside huge faceplate i=0 AABB (area=3.8e-3)
        # must NOT be hijacked onto face i=0 when node["surface"] is explicitly set (PS5 n810 / n667 regression).
        faces_payload = {
            "faces": [
                {
                    "i": 0,
                    "area": 0.0038,
                    "point": [-0.062, -0.017, -0.022],
                    "bbox": [-0.081, -0.052, -0.048, -0.026, -0.008, 0.053],
                    "normal": [0.0, 1.0, 0.0],
                },
                {
                    "i": 1,
                    "area": 8.0e-6,
                    "point": [-0.0511, -0.0103, -0.0255],
                    "bbox": [-0.052, -0.011, -0.027, -0.050, -0.009, -0.024],
                    "normal": [-0.7071, 0.0, 0.7071],
                },
            ]
        }
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "profile": [{"kind": "line", "x1": -0.06, "y1": -0.03, "x2": -0.04, "y2": -0.02}],
                },
                {"id": "se1", "type": "surface_extrude", "sketch": "sk1", "depth": 0.01},
                {
                    "id": "so_dpad",
                    "type": "surface_offset",
                    "surface": "se1",
                    "face_anchors": [{"near": [-0.0511, -0.0103, -0.0255], "normal": [-0.7071, 0.0, 0.7071]}],
                    "distance": 0.0006,
                },
            ],
        }
        port = _StubSurfacePort(faces_payload=faces_payload)
        res = pycompiler_mod.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.summary())
        off_calls = [c for c in port.calls if c[0] == "surface_feature" and c[1].get("feature_type") == "offset"]
        self.assertEqual(len(off_calls), 1)
        self.assertEqual(json.loads(off_calls[0][1]["face_indices"]), [1])

    def test_mirror_body_preserves_distinct_targets_and_emits_body_point_hints(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "direct_edge_coords": True,
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "profile": [{"kind": "line", "x1": -0.05, "y1": 0.0, "x2": -0.02, "y2": 0.0}],
                },
                {"id": "se_a", "type": "surface_extrude", "sketch": "sk1", "depth": 0.02},
                {
                    "id": "sk2",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "profile": [{"kind": "line", "x1": -0.03, "y1": 0.01, "x2": -0.01, "y2": 0.01}],
                },
                {"id": "se_b", "type": "surface_extrude", "sketch": "sk2", "depth": 0.03},
                # Two distinct nodes that happen to receive the same pass-through feature/body name
                {"id": "fil_a", "type": "fillet", "radius": 0.001, "edges": [{"near": [-0.045, -0.012, -0.020]}]},
                {"id": "fil_b", "type": "fillet", "radius": 0.001, "edges": [{"near": [-0.015, -0.030, 0.035]}]},
                {
                    "id": "mir1",
                    "type": "mirror_body",
                    "plane": {"datum": "right"},
                    "bodies": ["fil_a", "fil_b"],
                },
            ],
        }
        port = _StubSurfacePort()
        res = pycompiler_mod.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.summary())
        mir_calls = [
            c for c in port.calls
            if c[0] == "surface_finish_feature" and c[1].get("operation") == "mirror_body"
        ]
        self.assertEqual(len(mir_calls), 1)
        bodies = json.loads(mir_calls[0][1]["bodies"])
        hints = json.loads(mir_calls[0][1]["body_point_hints"])
        self.assertEqual(bodies, ["圆角153", "圆角153"])
        self.assertEqual(hints, [[[-0.045, -0.012, -0.02]], [[-0.015, -0.03, 0.035]]])

    def test_csharp_v0350_surfacing_convergence_contracts(self):
        surf_src = SURFACE_CS.read_text(encoding="utf-8")
        svc_src = SERVICE_CS.read_text(encoding="utf-8")
        feat_src = FEATURES_CS.read_text(encoding="utf-8")

        self.assertIn("_bodyMultiLineage", surf_src)
        self.assertIn("SeedBodyLineageFromPart", surf_src)
        self.assertIn("ResolveAllLiveBodiesViaLineage", surf_src)
        self.assertIn("SeedBodyLineageFromPart(openedPartDoc)", svc_src)
        self.assertIn("bodiesSpatiallyTouch", surf_src)
        self.assertIn("body_point_hints", surf_src)
        self.assertIn("finishPassThroughBodyName", surf_src)
        self.assertIn("beforeSplitEdgeSegs", surf_src)
        self.assertIn("single-pick barrier-BFS SplitLine+DeleteFace", surf_src)
        self.assertIn("isSmallOffsetRibbonBody", surf_src)
        self.assertIn("PostTrimSurface inverted polarity detected", surf_src)
        self.assertIn("beforeFallbackSheets", surf_src)
        self.assertIn("skArcRot.IGetCenterPoint2()", surf_src)
        self.assertIn("boundary: aligned try A2 seg-select4 loft", surf_src)
        self.assertIn("_offsetSiblingGroups", surf_src)
        self.assertIn("selectedPickBaselineDists", surf_src)
        self.assertIn("invKeepSet", surf_src)
        self.assertIn("openEdgesTouch", surf_src)
        self.assertIn("isPureOffsetOrExtendSubpatch", surf_src)
        self.assertIn("tryHoleRim3PtPlaneSplit", surf_src)
        self.assertIn("tryTempExtendedToolSplit", surf_src)
        self.assertIn("beforeTmp.UnionWith(tempHiddenTrimBodyNames)", surf_src)
        self.assertIn("ffBudgetMs = 20000", feat_src)
        self.assertIn("openEdgeSamplesWithFaces", surf_src)
        self.assertIn("post-native mutual cleanup deleted", surf_src)
        self.assertIn("bnIsPureSurfaceFeat", surf_src)
        self.assertIn("edgePassThroughBodyName", feat_src)
        self.assertIn("ffPassBodyName", feat_src)
        self.assertNotIn("DeleteSelection2((int)swDeleteSelectionOptions_e.swDelete_Absorbed)", surf_src)
        port_src = (REPO / "adapters" / "claude" / "ir_execution_port.py").read_text(encoding="utf-8")
        self.assertIn('cur_payload.get("has_more")', port_src)
        comp_src = (REPO / "compiler" / "solidworks" / "pycompiler" / "compiler.py").read_text(encoding="utf-8")
        self.assertIn("_CLEAN_INTERNAL_SUBFEATURE_TYPES", comp_src)


if __name__ == "__main__":
    unittest.main()
