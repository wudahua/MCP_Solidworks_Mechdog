"""v0.20.2 large STEP assembly & multibody stability hardening offline tests."""
import json
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_ADAPTER_DIR, "..", ".."))
_COMPILER_DIR = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for d in (_ADAPTER_DIR, _COMPILER_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

import server  # noqa: E402
from pycompiler import lowering  # noqa: E402


class TestV0202LargeAsmAndMultibody(unittest.TestCase):
    def test_lower_extrude_forwards_target_bodies(self):
        node = {
            "id": "c1",
            "type": "extrude",
            "operation": "cut",
            "sketch": "s1",
            "end": "through_all_both",
            "target_bodies": ["Boss-Extrude1"],
        }
        ops = lowering.lower_extrude(node)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].params.get("target_bodies"), ["Boss-Extrude1"])

    def test_compare_parts_strict_extended_single_body_not_unknown_when_topo_differs(self):
        state = {"active": None}

        def fake_raw(tool, params):
            if tool == "activate_document":
                state["active"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "geometry":
                # Same 1 body, 11 faces, 10 edges; seam vertices 10 vs 0
                verts = "vertices=10" if state["active"] == "Orig" else "vertices=0"
                return {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=11", "edges=10", verts]}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return {"status": "COMPLETED", "cadState": {"features": [
                    "volume=1.0", "surface_area=6.0", "cx=0", "cy=0", "cz=0",
                    "Ixx=1.0", "Iyy=1.0", "Izz=1.0", "Ixy=0", "Ixz=0", "Iyz=0",
                ]}}
            raise AssertionError(f"unexpected {tool}")

        orig = server._call_raw
        server._call_raw = fake_raw
        try:
            res = server.compare_parts("Orig", "Rebuilt", verification_policy="strict_extended")
        finally:
            server._call_raw = orig
        self.assertIn("topo=FAIL", res)
        self.assertIn("body_volumes=PASS(max_dV=0.0000%)", res)
        self.assertNotIn("max_dV=?", res)

    def test_compare_assemblies_flat_components_uses_components_flat(self):
        state = {"active": None}
        seen_types = []
        comp_list = [{"name": "p1-1", "path": r"C:\x\p1.SLDPRT", "config": "Default", "fixed": True,
                      "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]}]

        def fake_raw(tool, params):
            if tool == "activate_document":
                state["active"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "analyze_assembly" and params.get("analysis_type") in ("components", "components_flat"):
                seen_types.append(params["analysis_type"])
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"components": comp_list})]}}
            if tool == "analyze_assembly" and params.get("analysis_type") == "mates":
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"mates": []})]}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return {"status": "COMPLETED", "cadState": {"features": ["volume=1.0", "surface_area=6.0"]}}
            raise AssertionError(f"unexpected {tool}")

        orig = server._call_raw
        server._call_raw = fake_raw
        try:
            res = server.compare_assemblies("StepAsm", "RebuiltAsm", flat_components=True)
        finally:
            server._call_raw = orig
        self.assertEqual(seen_types, ["components_flat", "components_flat"])
        self.assertIn("verified_criteria=PASS", res)


if __name__ == "__main__":
    unittest.main()
