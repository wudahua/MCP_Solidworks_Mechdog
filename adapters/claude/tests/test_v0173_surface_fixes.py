"""v0.17.3 regression tests: surface_boundary near-point edge anchors, raw plane/torus flip diagnostics, subskill sync."""
import json
import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
COMPILER_DIR = os.path.join(REPO_ROOT, "compiler", "solidworks")
if COMPILER_DIR not in sys.path:
    sys.path.insert(0, COMPILER_DIR)

from pycompiler import compiler as pycompiler_mod


class _FakeBoundaryPort:
    """Minimal ExecutionPort stub exercising compile_and_run -> _plan_node for surface_boundary edge anchors."""

    def __init__(self):
        self.calls = []
        self._sv = 1

    def get_state(self):
        return self._sv

    def execute(self, tool, params, expected_state_version):
        self.calls.append((tool, params))
        if tool == "analyze_model" and params.get("analysis_type") == "edges":
            payload = {
                "edges": [
                    {"i": 0, "kind": "line", "mid": [0.025, 0.0, 0.0], "length": 0.05},
                    {"i": 1, "kind": "line", "mid": [0.05, 0.0, 0.015], "length": 0.03},
                    {"i": 2, "kind": "line", "mid": [0.025, 0.0, 0.03], "length": 0.05},
                ]
            }
            return {
                "status": "COMPLETED",
                "state_version": self._sv,
                "cadState": {"features": [json.dumps(payload)]},
            }
        self._sv += 1
        feat_name = {
            "create_sketch": "Sketch1",
            "surface_feature": "Boundary-Surface1" if params.get("feature_type") == "boundary" else "Surface-Extrude1",
        }.get(tool, f"Feat{self._sv}")
        return {
            "status": "COMPLETED",
            "state_version": self._sv,
            "cadState": {"features": [feat_name], "activeDocument": "TestPart.SLDPRT"},
        }


class TestV0173SurfaceFixes(unittest.TestCase):
    def test_surface_boundary_profile_edges_and_direction2_edges_compile_and_run(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0}],
                },
                {"id": "se1", "type": "surface_extrude", "sketch": "sk1", "depth": 0.03},
                {
                    "id": "sb1",
                    "type": "surface_boundary",
                    "profile_edges": [{"near": [0.025, 0.0, 0.0]}],
                    "direction2_edges": [{"near": [0.05, 0.0, 0.015]}],
                },
            ],
        }
        port = _FakeBoundaryPort()
        res = pycompiler_mod.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED")
        self.assertEqual(res.nodes_completed, 3)
        # Verify analyze_model(edges) was called via port.execute (no NameError on 'client'/'resolver')
        edge_queries = [c for c in port.calls if c[0] == "analyze_model" and c[1].get("analysis_type") == "edges"]
        self.assertGreaterEqual(len(edge_queries), 1)
        # Verify resolved edge indices [0] and [1] reached surface_feature(boundary)
        bnd_calls = [c for c in port.calls if c[0] == "surface_feature" and c[1].get("feature_type") == "boundary"]
        self.assertEqual(len(bnd_calls), 1)
        self.assertEqual(json.loads(bnd_calls[0][1]["profile_edge_indices"]), [0])
        self.assertEqual(json.loads(bnd_calls[0][1]["dir2_edge_indices"]), [1])

    def test_surface_subskill_manifest_and_index_in_sync_with_new_nodes(self):
        manifest_path = os.path.join(REPO_ROOT, "cad-planner", "subskills", "surface-loft-knit", "manifest.json")
        index_path = os.path.join(REPO_ROOT, "cad-planner", "subskills", "index.json")
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        with open(index_path, encoding="utf-8") as fh:
            index = json.load(fh)
        idx_entry = next(s for s in index["subskills"] if s["id"] == "surface-loft-knit")
        self.assertEqual(manifest["ir_nodes"], idx_entry["ir_nodes"])
        for required in (
            "surface_boundary", "surface_sweep", "ruled_surface", "trim_surface",
            "split_line", "move_face", "delete_face", "var_fillet", "dome", "delete_body",
        ):
            self.assertIn(required, manifest["ir_nodes"])


if __name__ == "__main__":
    unittest.main()
