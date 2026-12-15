"""Offline unit tests for v0.4.3 edge coordinate matching & compare_parts unmatched_area_ratio."""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import server  # noqa: E402


class TestV043EdgeSelectionAndCompare(unittest.TestCase):
    def test_csharp_edges_json_uses_geometric_matching_and_min_edge_length(self):
        cs_path = os.path.join(
            _REPO_ROOT,
            "execution",
            "solidworks",
            "SolidworksExecution",
            "Services",
            "SolidWorksService.Features.cs",
        )
        with open(cs_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("DistancePointToEdge", src)
        self.assertIn("GetClosestPointOn", src)
        self.assertIn("anchor_matches", src)
        self.assertIn("min_edge_length=", src)

    def test_compare_parts_detail_faces_reports_unmatched_area_ratio(self):
        geom_lines = ["bodies=1", "faces=2", "edges=4", "vertices=4"]
        mass_lines = ["volume=1e-5", "surface_area=6e-4", "cx=0", "cy=0", "cz=0"]
        faces_a = {
            "faces": [
                {"i": 0, "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.0005},
                {"i": 1, "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0.01], "area": 0.0001},
            ]
        }
        faces_b = {
            "faces": [
                {"i": 0, "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.0005},
                {"i": 1, "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0.02], "area": 0.0001},
            ]
        }
        state = {"doc": None}

        def fake_call_raw(tool, params):
            if tool == "activate_document":
                state["doc"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": params["title"], "activeDocumentPath": ""}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["doc"], "activeDocumentPath": "", "documentType": "PART"}}
            if tool == "analyze_model":
                mode = params["analysis_type"]
                if mode == "geometry":
                    return {"status": "COMPLETED", "cadState": {"features": geom_lines}}
                if mode == "mass_properties":
                    return {"status": "COMPLETED", "cadState": {"features": mass_lines}}
                if mode == "faces":
                    payload = faces_a if state["doc"] == "PartA" else faces_b
                    return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
            raise AssertionError(f"unexpected call {tool} {params}")

        with patch.object(server, "_call_raw", side_effect=fake_call_raw):
            out = server.compare_parts("PartA", "PartB", detail="faces")
        # unmatched = 0.0001 (missing) + 0.0001 (extra) = 0.0002; total = 0.0006 + 0.0006 = 0.0012 -> 16.67%
        self.assertIn("unmatched_area_ratio=16.67%", out)


if __name__ == "__main__":
    unittest.main()
