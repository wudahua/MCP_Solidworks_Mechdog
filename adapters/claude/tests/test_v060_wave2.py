"""v0.6.0 Wave 2 offline regression tests: IR edge_conditions, face-loop, geometric snap, feature_map paging."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if os.path.join(REPO_ROOT, "adapters", "claude") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))
if os.path.join(REPO_ROOT, "compiler", "solidworks") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "compiler", "solidworks"))

import server  # noqa: E402
from pycompiler import compiler, ir_schema, lowering, resolver  # noqa: E402
from pycompiler.errors import FeatureError  # noqa: E402


class TestV060Wave2(unittest.TestCase):
    def test_ir_schema_accepts_edge_conditions_and_select_all_edges(self):
        graph = {
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.05},
                {
                    "id": "n2",
                    "type": "fillet",
                    "radius": 0.003,
                    "propagate_tangent": False,
                    "edge_conditions": {"face": {"near": [0, 0.05, 0]}, "loop": "outer", "kind": "line"},
                },
                {
                    "id": "n3",
                    "type": "chamfer",
                    "distance": 0.001,
                    "select_all_edges": True,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])

    def test_ir_schema_rejects_conflicting_or_invalid_edge_selection(self):
        bad_both = {
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.05},
                {
                    "id": "n2",
                    "type": "fillet",
                    "radius": 0.003,
                    "edges": [{"near": [0, 0, 0]}],
                    "select_all_edges": True,
                },
            ],
        }
        errs = ir_schema.validate(bad_both)
        self.assertTrue(any("mutually exclusive" in e for e in errs))

        bad_loop = {
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.05},
                {
                    "id": "n2",
                    "type": "fillet",
                    "radius": 0.003,
                    "edge_conditions": {"loop": "outer"},
                },
            ],
        }
        errs2 = ir_schema.validate(bad_loop)
        self.assertTrue(any("requires 'face_index' or 'face'" in e for e in errs2))

    def test_compiler_lowers_fillet_edge_conditions_with_face_anchor(self):
        """Compiler resolves edge_conditions.face -> face_index without calling analyze_model(edges)."""
        calls = []

        class FakePort:
            def __init__(self):
                self.sv = 1

            def execute(self, tool, params, sv):
                calls.append((tool, dict(params)))
                if tool == "analyze_model" and params.get("analysis_type") == "faces":
                    payload = json.dumps({
                        "faces": [
                            {"i": 4, "planar": True, "normal": [0, 1, 0], "point": [0, 0.05, 0], "area": 0.01}
                        ]
                    })
                    return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"features": [payload]}}
                self.sv += 1
                return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"features": ["Fillet1"]}}

        port = FakePort()
        node = {
            "id": "n2",
            "type": "fillet",
            "radius": 0.003,
            "propagate_tangent": False,
            "edge_conditions": {"face": {"near": [0, 0.05, 0]}, "loop": "outer"},
        }
        rec = {}
        ops = compiler._plan_node(port, node, 1, {}, rec=rec)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].tool, "add_edge_feature")
        cond = json.loads(ops[0].params["edge_conditions_json"])
        self.assertEqual(cond, {"face_index": 4, "loop": "outer"})
        self.assertFalse(any(t == "analyze_model" and p.get("analysis_type") == "edges" for t, p in calls))
        self.assertIn("edge_conditions_face", rec["resolution"])

    def test_resolver_controlled_geometric_snap(self):
        """Controlled snap works ONLY with explicit snap_tol + discriminator, and stays fail-closed otherwise."""
        class FakePort:
            def execute(self, tool, params, sv):
                payload = json.dumps({
                    "edges": [
                        {"i": 10, "kind": "line", "mid": [0.005, 0.0, 0.0], "length": 0.05},
                        {"i": 47, "kind": "arc", "mid": [-0.02875, 0.049796, 0.1915], "length": 0.05},
                    ]
                })
                return {"status": "COMPLETED", "cadState": {"features": [payload]}}

        port = FakePort()
        # Without snap_tol -> must fail closed
        with self.assertRaises(FeatureError) as ctx:
            resolver.resolve_edges_by_anchor(
                port, 1, [{"near": [-0.03375, 0.058457, 0.1915], "kind": "arc", "length": 0.05}]
            )
        self.assertEqual(ctx.exception.code, "REFERENCE_UNRESOLVED")

        # With snap_tol=0.02 + kind='arc' + length=0.05 -> snaps cleanly to edge #47
        indices, info = resolver.resolve_edges_by_anchor(
            port, 1, [{"near": [-0.03375, 0.058457, 0.1915], "kind": "arc", "length": 0.05, "snap_tol": 0.02}]
        )
        self.assertEqual(indices, [47])
        self.assertEqual(info["snaps"][0]["disambiguated_by"], "geometric_snap")

        # With snap_tol but NO discriminator -> must still fail closed
        with self.assertRaises(FeatureError) as ctx2:
            resolver.resolve_edges_by_anchor(
                port, 1, [{"near": [-0.03375, 0.058457, 0.1915], "snap_tol": 0.02}]
            )
        self.assertEqual(ctx2.exception.code, "REFERENCE_UNRESOLVED")

    def test_save_analysis_marks_face_type_census_pending(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "LargePart.SLDPRT")
            with open(src, "wb") as fh:
                fh.write(b"fake")

            def fake_call_raw(tool_name, params):
                if tool_name == "open_document":
                    return {"status": "COMPLETED", "cadState": {}}
                if tool_name == "verify_state":
                    return {"status": "COMPLETED", "cadState": {
                        "activeDocument": "LargePart.SLDPRT",
                        "activeDocumentPath": src,
                        "documentType": "PART",
                        "activeSketch": "",
                    }}
                if tool_name == "analyze_model":
                    atype = params.get("analysis_type")
                    if atype == "features":
                        return {"status": "COMPLETED", "cadState": {"features": [
                            json.dumps({"feature_count": 1, "features": [{"name": "F1", "type": "ICE"}], "equations": [], "has_more": False})
                        ]}}
                    if atype == "mass_properties":
                        return {"status": "COMPLETED", "cadState": {"features": [
                            "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0"
                        ]}}
                    if atype == "geometry":
                        return {"status": "COMPLETED", "cadState": {"features": [
                            "bodies=1", "faces=685", "edges=1200", "vertices=800",
                            "face_type_census_skipped=large_part(faces=685)"
                        ]}}
                return {"status": "COMPLETED", "cadState": {}}

            with patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server.save_analysis(src)
            self.assertIn("COMPLETED", out)
            art_path = os.path.join(td, ".solidpilot", "LargePart.SLDPRT.analysis.json")
            with open(art_path, "r", encoding="utf-8") as fh:
                art = json.load(fh)
            self.assertTrue(art["recipe"]["geometry"]["face_type_census_pending"])

    def test_csharp_wave2_contracts(self):
        feat_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Features.cs"
        )
        ana_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"
        )
        with open(feat_cs, "r", encoding="utf-8") as fh:
            f_src = fh.read()
        with open(ana_cs, "r", encoding="utf-8") as fh:
            a_src = fh.read()

        self.assertIn("CreateDefinition((int)swFeatureNameID_e.swFmFillet)", f_src)
        self.assertIn('"face_index", "loop"', f_src)
        self.assertIn('kind == "arc"', f_src)
        self.assertIn("BuildFeatureMap(modelDoc, partDoc, fromFeature, toFeature,", a_src)
        self.assertIn('root["total_features"] = totalInRange;', a_src)


if __name__ == "__main__":
    unittest.main()
