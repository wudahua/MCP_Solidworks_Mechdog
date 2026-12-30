"""Offline unit tests for v0.34.3 hybrid BaseBody & from_offset feedback fixes (N1/N2/N3/N5/N6)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

import server  # noqa: E402
import thin_ir_mapper  # noqa: E402


class TestV0355FromOffsetHybridAndDiag(unittest.TestCase):
    def test_n1_from_offset_negative_and_missing_fail_closed(self) -> None:
        node = thin_ir_mapper._extrude_node(
            {"name": "Cut1", "type": "ICE"},
            {
                "operation": "cut",
                "end": "blind",
                "depth": 0.0073,
                "from_type": "offset",
                "from_offset": -0.036,
                "from_offset_reverse": False,
            },
        )
        self.assertAlmostEqual(node["from_offset"], 0.036, places=9)
        self.assertIs(node["from_offset_reverse"], True)

        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._extrude_node(
                {"name": "CutBad", "type": "ICE"},
                {"operation": "cut", "end": "blind", "depth": 0.0073, "from_type": "offset"},
            )
        self.assertEqual(ctx.exception.reason, "RESOLVER_GAP")

    def test_n1_features_cs_preserves_start_offset_in_all_retries(self) -> None:
        src = (
            REPO_ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Features.cs"
        ).read_text(encoding="utf-8")
        # Ensure ISketchRegion('all') boss fallback no longer hardcodes swStartSketchPlane, 0, false
        idx_boss = src.index('boss: ISketchRegion(\'all\'')
        snippet = src[idx_boss - 900 : idx_boss]
        self.assertIn("startCond, fromOffset,", snippet)
        self.assertNotIn("swStartConditions_e.swStartSketchPlane, 0,", snippet)

    def test_n2_featureworks_rescans_tree_after_rollback(self) -> None:
        src = (
            REPO_ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.FeatureWorks.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("Re-scan active tree up to and including rollbackTo", src)
        self.assertIn("full_tree_downstream_native_count", src)
        self.assertIn("scope_rolled_back", src)
        self.assertIn("bsplineCount > 0 || otherCount > 0", src)

    def test_n3_hybrid_enrichment_emits_downstream_ir_draft_with_placeholder(self) -> None:
        features = {
            "features": [
                {"name": "输入3", "type": "BaseBody"},
                {
                    "name": "草图1",
                    "type": "ProfileFeature",
                    "sketch": {"plane": {"ref": "Front Plane", "offset": 0.0}},
                },
                {
                    "name": "凸台-拉伸1",
                    "type": "Extrusion",
                    "extrude": {"operation": "boss", "end": "blind", "depth": 0.01},
                    "parent_sketch": "草图1",
                },
            ]
        }

        def _fake_sketch(_name: str) -> dict:
            return {
                "plane": {
                    "ref": "Front Plane",
                    "offset": 0.0,
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                },
                "sketch": {
                    "segments": [
                        {"kind": "line", "x1": -0.01, "y1": -0.01, "x2": 0.01, "y2": -0.01},
                        {"kind": "line", "x1": 0.01, "y1": -0.01, "x2": 0.01, "y2": 0.01},
                        {"kind": "line", "x1": 0.01, "y1": 0.01, "x2": -0.01, "y2": 0.01},
                        {"kind": "line", "x1": -0.01, "y1": 0.01, "x2": -0.01, "y2": -0.01},
                    ]
                },
            }

        res = thin_ir_mapper.build_auto_ir(features, _fake_sketch, lambda _g: [])
        self.assertIsNone(res["graph"])
        self.assertEqual(res["verification"]["status"], "failed")
        draft = res["verification"]["detail"].get("downstream_ir_draft")
        self.assertIsInstance(draft, dict)
        self.assertEqual(draft["status"], "DRAFT_REQUIRES_BASEBODY_REPLACEMENT")
        self.assertEqual(draft["placeholder_node_ids"], ["n1"])
        types = [n["type"] for n in draft["graph"]["nodes"]]
        self.assertEqual(types, ["__PLACEHOLDER_IMPORTED_BODY__", "sketch", "extrude"])

    def test_n6_server_info_cold_start_connection_state(self) -> None:
        with mock.patch.object(server, "get_health", side_effect=RuntimeError("not started")):
            info = json.loads(server.server_info())
        self.assertFalse(info["execution_server_up"])
        self.assertFalse(info["com_attached"])
        self.assertEqual(info["connection_state"], "lazy_not_started")
        self.assertIn("connection_note", info)

        with mock.patch.object(
            server,
            "get_health",
            return_value={"status": "UP", "comAttached": True, "swVersion": "34.0.0", "stateVersion": 1},
        ):
            info_up = json.loads(server.server_info())
        self.assertEqual(info_up["connection_state"], "connected")
        self.assertNotIn("connection_note", info_up)


if __name__ == "__main__":
    unittest.main()
