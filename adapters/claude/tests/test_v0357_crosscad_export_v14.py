"""v0.35.7 offline unit tests: CrossCAD-IR Profile 1.4 exporter & package round-trip."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters.claude import crosscad_export, crosscad_package  # noqa: E402


class TestCrosscadExportV14(unittest.TestCase):
    def test_v14_threads_multipoint_and_face_index_resolution(self) -> None:
        graph = {
            "schema_version": "solidworks-ir/1",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "SK-Base",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "radius": 0.03}],
                },
                {
                    "id": "Pad-Base",
                    "type": "extrude",
                    "sketch": "SK-Base",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.012,
                },
                {
                    "id": "SK-Boss",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.012},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "radius": 0.012}],
                },
                {
                    "id": "Pad-Boss",
                    "type": "extrude",
                    "sketch": "SK-Boss",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.024,
                },
                {
                    "id": "H-Multi",
                    "type": "hole",
                    "points": [
                        [0.022, 0.0, 0.012],
                        [0.0, 0.022, 0.012],
                        [-0.022, 0.0, 0.012],
                        [0.0, -0.022, 0.012],
                    ],
                    "axis": [0.0, 0.0, -1.0],
                    "diameter": 0.006,
                    "through": True,
                },
                {
                    "id": "H-Tap",
                    "type": "hole",
                    "point": [0.0, 0.0, 0.036],
                    "axis": [0.0, 0.0, -1.0],
                    "diameter": 0.0085,
                    "depth": 0.018,
                    "through": False,
                    "thread": {
                        "standard": "ISO_METRIC",
                        "designation": "M10x1.5",
                        "major_diameter": 0.01,
                        "pitch": 0.0015,
                        "depth": 0.014,
                        "handedness": "right",
                    },
                },
                {
                    "id": "TH-Ext",
                    "type": "cosmetic_thread",
                    "placement": "external",
                    "face_index": 1,
                    "start_face_index": 2,
                    "standard": "ISO_METRIC",
                    "designation": "M24x2",
                    "major_diameter": 0.024,
                    "pitch": 0.002,
                    "depth": 0.018,
                    "handedness": "right",
                },
            ],
        }
        artifact = {
            "recipe": {
                "faces": [
                    {"i": 1, "kind": "cylinder", "point": [0.0, 0.012, 0.024], "radius": 0.012},
                    {"i": 2, "kind": "plane", "point": [0.008, 0.0, 0.036], "normal": [0.0, 0.0, 1.0]},
                ]
            }
        }
        res = crosscad_export.tighten_ir_to_profile(graph, profile="1.4", artifact=artifact)
        self.assertTrue(res["ok"], msg=f"gaps={res['gaps']} errors={res['errors']}")
        ir = res["ir"]
        self.assertEqual(ir["schema_version"], "crosscad-ir/1.4")
        self.assertEqual(ir["profile_version"], "1.4.0")
        self.assertEqual(ir["source_cad"], "solidworks")
        by_type = [n for n in ir["nodes"] if n["type"] == "cosmetic_thread"]
        self.assertEqual(len(by_type), 1)
        self.assertNotIn("face_index", by_type[0])
        self.assertNotIn("start_face_index", by_type[0])
        self.assertEqual(by_type[0]["face"]["kind"], "cylinder")
        self.assertEqual(by_type[0]["start_face"]["kind"], "plane")

        # Under profile 1.3, cosmetic_thread must GAP; allow_partial omits it while 1.4 validates hole.points/thread
        res_13 = crosscad_export.tighten_ir_to_profile(graph, profile="1.3", artifact=artifact)
        self.assertFalse(res_13["ok"])
        self.assertTrue(any(g["code"] == "GAP_UNSUPPORTED_NODE_V1" for g in res_13["gaps"]))
        res_13_p = crosscad_export.tighten_ir_to_profile(
            graph, profile="1.3", artifact=artifact, allow_partial=True
        )
        self.assertFalse(res_13_p["ok"])
        self.assertEqual(len(res_13_p["omitted_nodes"]), 1)
        err_msgs = [e.get("message", "") for e in res_13_p["errors"]]
        self.assertTrue(any("hole.points" in m for m in err_msgs))
        self.assertTrue(any("hole.thread" in m for m in err_msgs))
        # Pure <=1.3 nodes + cosmetic_thread omits cosmetic_thread cleanly when allow_partial=True
        graph_13_plus_ct = {
            **graph,
            "nodes": [n for n in graph["nodes"] if n["id"] not in ("H-Multi", "H-Tap")],
        }
        res_13_ok = crosscad_export.tighten_ir_to_profile(
            graph_13_plus_ct, profile="1.3", artifact=artifact, allow_partial=True
        )
        self.assertTrue(res_13_ok["ok"], msg=f"gaps={res_13_ok['gaps']} errors={res_13_ok['errors']}")
        self.assertEqual(len(res_13_ok["omitted_nodes"]), 1)

    def test_v14_rewrite_refs_for_attach_curve_main_tool_and_surface_bodies(self) -> None:
        graph = {
            "schema_version": "crosscad-ir/1.4",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "SK-ArcPath",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [
                        {
                            "kind": "arc_3point",
                            "x1": 0.08,
                            "y1": 0.0,
                            "xm": 0.069282032,
                            "ym": 0.04,
                            "x2": 0.04,
                            "y2": 0.069282032,
                            "driving_radius": True,
                            "lock_center": True,
                            "lock_angles": True,
                        }
                    ],
                },
                {
                    "id": "SK-SweepProf",
                    "type": "sketch",
                    "ref": {"attach": {"kind": "curve_normal", "curve": "SK-ArcPath", "at": "start"}},
                    "frame": {"origin": [0.08, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
                    "profile": [{"kind": "arc_3point", "x1": 0.0, "y1": 0.015, "xm": 0.002, "ym": 0.0, "x2": 0.0, "y2": -0.015}],
                },
                {"id": "SURF-Visor", "type": "surface_sweep", "sketch": "SK-SweepProf", "path": "SK-ArcPath"},
                {
                    "id": "SK-TrimPlane",
                    "type": "sketch",
                    "ref": {"plane": {"origin": [0.0, 0.0, 0.0], "normal": [0.707106781, -0.707106781, 0.0]}},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [0.707106781, 0.707106781, 0.0], "ydir": [0.0, 0.0, 1.0]},
                    "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.2, "height": 0.2}],
                },
                {"id": "SURF-Trim", "type": "surface_planar", "sketch": "SK-TrimPlane"},
                {
                    "id": "TRIM-Visor",
                    "type": "trim_surface",
                    "surface_bodies": ["SURF-Visor"],
                    "trim_tool": "SURF-Trim",
                    "keep": True,
                    "keep_or_remove": "keep",
                    "mutual": False,
                    "pick_points": [[0.07322826, 0.030332138, 0.0]],
                },
                {"id": "THK-1", "type": "thicken", "surface": "TRIM-Visor", "thickness": 0.002, "side": "both"},
                {
                    "id": "SK-Arm",
                    "type": "sketch",
                    "ref": {"attach": {"kind": "point_on_curve", "curve": "SK-ArcPath", "at": 0.75, "normal_offset": 0.003535534}},
                    "frame": {"origin": [0.060104076, 0.056568542, 0.0], "xdir": [0.0, 1.0, 0.0], "ydir": [0.0, 0.0, 1.0]},
                    "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.004, "height": 0.008}],
                },
                {
                    "id": "PAD-Arm",
                    "type": "extrude",
                    "sketch": "SK-Arm",
                    "operation": "boss",
                    "end": "blind",
                    "reversed": True,
                    "depth": 0.044,
                    "merge_result": False,
                },
                {
                    "id": "COMB-1",
                    "type": "combine",
                    "main_body": "THK-1",
                    "tool_bodies": ["PAD-Arm"],
                    "combine_type": "add",
                },
            ],
        }
        res = crosscad_export.tighten_ir_to_profile(graph, profile="1.4")
        self.assertTrue(res["ok"], msg=f"gaps={res['gaps']} errors={res['errors']}")
        by_id = {n["id"]: n for n in res["ir"]["nodes"]}
        self.assertIn("sk_arcpath", by_id)
        self.assertEqual(by_id["sk_sweepprof"]["ref"]["attach"]["curve"], "sk_arcpath")
        self.assertEqual(by_id["sk_arm"]["ref"]["attach"]["curve"], "sk_arcpath")
        self.assertEqual(by_id["trim_visor"]["surface_bodies"], ["surf_visor"])
        self.assertEqual(by_id["comb_1"]["main_body"], "thk_1")
        self.assertEqual(by_id["comb_1"]["tool_bodies"], ["pad_arm"])
        self.assertTrue(by_id["sk_arcpath"]["profile"][0]["driving_radius"])
        self.assertTrue(by_id["sk_arcpath"]["profile"][0]["lock_center"])
        self.assertTrue(by_id["sk_arcpath"]["profile"][0]["lock_angles"])

    def test_v14_negative_guards_and_package_roundtrip(self) -> None:
        base_box = {"id": "b1", "type": "box", "ref": {"datum": "front"}, "width": 0.05, "depth": 0.05, "height": 0.02}
        # Blind cosmetic_thread missing start_face -> reject
        g_missing_sf = {
            "schema_version": "crosscad-ir/1.4",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                base_box,
                {
                    "id": "th1",
                    "type": "cosmetic_thread",
                    "placement": "external",
                    "face": {"kind": "cylinder", "near": [0.005, 0.0, 0.01], "radius": 0.005},
                    "standard": "ISO_METRIC",
                    "designation": "M10x1.5",
                    "major_diameter": 0.01,
                    "pitch": 0.0015,
                    "depth": 0.012,
                },
            ],
        }
        r1 = crosscad_export.tighten_ir_to_profile(g_missing_sf, profile="1.4")
        self.assertFalse(r1["ok"])
        self.assertTrue(any(g["code"] == "CROSSCAD_PROFILE_INVALID" for g in r1["gaps"]))

        # hole with both point and points -> reject
        g_both_pts = {
            "schema_version": "crosscad-ir/1.4",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                base_box,
                {
                    "id": "h1",
                    "type": "hole",
                    "point": [0.0, 0.0, 0.02],
                    "points": [[0.01, 0.0, 0.02]],
                    "axis": [0.0, 0.0, -1.0],
                    "diameter": 0.006,
                    "through": True,
                },
            ],
        }
        r2 = crosscad_export.tighten_ir_to_profile(g_both_pts, profile="1.4")
        self.assertFalse(r2["ok"])
        self.assertTrue(any(g["code"] == "CROSSCAD_PROFILE_INVALID" for g in r2["gaps"]))

        # Package export & verify round-trip under profile="1.4"
        g_ok = {
            "schema_version": "crosscad-ir/1.4",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                base_box,
                {
                    "id": "h_multi",
                    "type": "hole",
                    "points": [[-0.015, -0.015, 0.02], [0.015, 0.015, 0.02]],
                    "axis": [0.0, 0.0, -1.0],
                    "diameter": 0.006,
                    "through": True,
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            pkg_res = crosscad_package.export_crosscad_package(
                tmp,
                parts=[{"part_key": "plate_v14", "ir": g_ok, "baseline": {"volume_m3": 1e-5}}],
                profile="1.4",
                strict_profile=True,
            )
            self.assertEqual(pkg_res["status"], "EXPORTED")
            self.assertEqual(crosscad_package.verify_crosscad_package(tmp), [])
            with open(os.path.join(tmp, "parts", "plate_v14.ir.json"), "r", encoding="utf-8") as fh:
                emitted = json.load(fh)
            self.assertEqual(emitted["schema_version"], "crosscad-ir/1.4")
            self.assertEqual(emitted["profile_version"], "1.4.0")


if __name__ == "__main__":
    unittest.main()
