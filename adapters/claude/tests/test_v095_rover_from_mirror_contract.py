"""Offline tests for v0.9.5 fixes:
1. FindComponentByName bare top-level guard (ROVER motor-1 vs subasm/motor-1)
2. User-created RefPlane mirror mapping (plane_ref + plane_offset -> {datum, offset} + lowering)
3. width mate alignment normalization in AnalyzeAssembly(mates)
4. find_payload_drift() static AST contract gate
"""

import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "compiler", "solidworks"))
sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))
sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude", "tests"))

from pycompiler import ir_schema, lowering  # noqa: E402
import thin_ir_mapper  # noqa: E402
import test_schema_contract  # noqa: E402


class TestV095MirrorUserPlane(unittest.TestCase):
    def test_mirror_user_plane_ref_and_offset(self):
        feat = {"name": "Mirror1"}
        blk = {
            "plane": "Plane3",
            "plane_ref": "Right Plane",
            "plane_offset": -0.25,
            "features": ["Boss-Extrude1"],
        }
        nd = thin_ir_mapper._mirror_node(feat, blk, {"Boss-Extrude1": "n2"})
        self.assertEqual(nd["plane"], {"datum": "right", "offset": -0.25})

        graph = {
            "schema_version": "1.0",
            "units": "meters",
            "nodes": [
                {"id": "n2", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.1},
                {**nd, "id": "n3"},
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])

        ops = lowering.lower_mirror(nd, ["Boss-Extrude1"])
        self.assertEqual(len(ops), 2)
        self.assertEqual(ops[0].tool, "add_reference_geometry")
        self.assertEqual(ops[0].params["ref_plane_name"], "Right Plane")
        self.assertAlmostEqual(ops[0].params["offset"], -0.25)
        self.assertEqual(ops[1].tool, "create_pattern")
        self.assertEqual(ops[1].params["pattern_type"], "mirror")
        self.assertEqual(ops[1].params["plane"], lowering.FROM_PREV_FEATURE)


class TestV095ContractAndStatic(unittest.TestCase):
    def test_payload_drift_clean(self):
        self.assertEqual(test_schema_contract.find_payload_drift(), [])

    def test_csharp_guards_present(self):
        svc_dir = os.path.join(REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services")
        with open(os.path.join(svc_dir, "SolidWorksService.Assembly.cs"), encoding="utf-8") as fh:
            asm = fh.read()
        with open(os.path.join(svc_dir, "SolidWorksService.Analyze.cs"), encoding="utf-8") as fh:
            an = fh.read()
        self.assertIn("bool isNested = name.IndexOf('/') >= 0;", asm)
        self.assertIn("dn.IndexOf('/') < 0", asm)
        self.assertIn('mj["width_option"] = 0;', asm)
        self.assertIn('mj["raw_alignment"] = rawAlign;', asm)
        self.assertIn('mj["plane_ref"] = defRef;', an)
        self.assertIn('mj["plane_offset"]', an)


if __name__ == "__main__":
    unittest.main()
