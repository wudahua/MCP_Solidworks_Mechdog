"""Regression tests for v0.35.2 B_adapter_export & evaluator inertia density fixes."""
from __future__ import annotations

import math
import pathlib
import sys
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
for _p in (
    str(REPO),
    str(REPO / "adapters" / "claude"),
    str(REPO / "compiler" / "solidworks"),
    str(REPO / "scripts"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import crosscad_export
import evaluate_crosscad_rebuild as ecr
import thin_ir_mapper as tim


class TestV0352ExportV14AndEvaluator(unittest.TestCase):
    def test_evaluator_normalizes_sw_mass_density_against_creo_baseline(self):
        # Creo baseline at 1000 kg/m3 (kg*m^2)
        baseline = {
            "source_cad": "creo",
            "volume_m3": 1.0e-4,
            "surface_area_m2": 0.015,
            "center_of_mass_m": [0.0, 0.0, 0.01],
            "inertia_com_kg_m2": {"Ixx": 1.0e-5, "Iyy": 2.0e-5, "Izz": 3.0e-5, "Ixy": 0.0, "Ixz": 0.0, "Iyz": 0.0},
            "tight_bbox_m": {"min": [-0.05, -0.02, 0.0], "max": [0.05, 0.02, 0.02]},
        }
        geom = {
            "bbox_min_x": -0.05, "bbox_min_y": -0.02, "bbox_min_z": 0.0,
            "bbox_max_x": 0.05, "bbox_max_y": 0.02, "bbox_max_z": 0.02,
        }
        # Same density 1000 kg/m3: mass = 0.1 kg, SW reports kg*m^2 directly
        mass_sw = {
            "volume": 1.0e-4,
            "surface_area": 0.015,
            "mass": 0.1,
            "cx": 0.0, "cy": 0.0, "cz": 0.01,
            "principal_moments": [1.0e-5, 2.0e-5, 3.0e-5],
            "principal_axes": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
        }
        m = ecr.evaluate_model_metrics(baseline, mass_sw, geom)
        self.assertEqual(m["tier"], "core_strict")
        self.assertAlmostEqual(m["density_kg_m3"], 1000.0, places=6)
        self.assertAlmostEqual(m["principal_moments_max_rel_error"], 0.0, places=9)

        # Different density (steel 7850 kg/m3): mass = 0.785 kg, inertia scales by 7.85x
        mass_steel = {
            "volume": 1.0e-4,
            "surface_area": 0.015,
            "mass": 0.785,
            "cx": 0.0, "cy": 0.0, "cz": 0.01,
            "principal_moments": [7.85e-5, 1.57e-4, 2.355e-4],
            "principal_axes": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
        }
        m_steel = ecr.evaluate_model_metrics(baseline, mass_steel, geom)
        self.assertEqual(m_steel["tier"], "core_strict")
        self.assertAlmostEqual(m_steel["density_kg_m3"], 7850.0, places=4)
        self.assertAlmostEqual(m_steel["principal_moments_max_rel_error"], 0.0, places=9)

    def test_thin_ir_mapper_cosmetic_thread_and_closed_spline(self):
        # Blind external cosmetic thread from explicit callout + anchors
        feat_ext = {
            "name": "装饰螺纹线2",
            "type": "CosmeticThread",
            "in_folder": "凸台-拉伸2",
            "dimensions": [
                {"name": "D2@装饰螺纹线2@p.Part", "value_si": 0.032},
                {"name": "D1@装饰螺纹线2@p.Part", "value_si": 0.014},
            ],
            "cosmetic_thread": {
                "placement": "external",
                "diameter": 0.032,
                "blind_depth": 0.014,
                "end_condition": 1,
                "callout": "M32x2",
                "through": False,
                "face": {"kind": "cylinder", "near": [0.016, 0.0, 0.037], "radius": 0.016},
                "start_face": {"kind": "plane", "near": [0.012, 0.0, 0.046], "normal": [0.0, 0.0, 1.0]},
            },
        }
        node = tim._cosmetic_thread_node(feat_ext, feat_ext["cosmetic_thread"])
        self.assertEqual(node["type"], "cosmetic_thread")
        self.assertEqual(node["placement"], "external")
        self.assertEqual(node["designation"], "M32x2")
        self.assertAlmostEqual(node["major_diameter"], 0.032)
        self.assertAlmostEqual(node["pitch"], 0.002)
        self.assertAlmostEqual(node["depth"], 0.014)
        self.assertEqual(node["start_face"]["kind"], "plane")

        # Missing start_face on blind thread fails closed
        bad = dict(feat_ext["cosmetic_thread"])
        bad.pop("start_face")
        with self.assertRaises(tim.ThinIrMappingError) as ctx:
            tim._cosmetic_thread_node(feat_ext, bad)
        self.assertEqual(ctx.exception.reason, "RESOLVER_GAP")

        # Closed spline deduplicates closing point and sets closed=True
        seg = {
            "kind": "spline",
            "points": [0.0, 0.007, -0.005, 0.003, -0.005, -0.003, 0.0, -0.007, 0.005, -0.003, 0.005, 0.003, 0.0, 0.007],
        }
        prim = tim._profile_primitive(seg, "sk3")
        self.assertTrue(prim.get("closed"))
        self.assertEqual(len(prim["points"]), 12)

    def test_thin_ir_mapper_sweep_emits_path_before_profile(self):
        emitted = []

        def _fake_ensure(name):
            nid = f"sk_{name}"
            emitted.append(name)
            return nid

        feat = {"name": "曲面-扫描1"}
        blk = {"is_surface": True, "path_sketch": "草图1", "profile_sketch": "草图2"}
        node = tim._surface_sweep_node(feat, blk, _fake_ensure, feature_order_index={"草图1": 0, "草图2": 3})
        self.assertEqual(emitted, ["草图1", "草图2"])
        self.assertEqual(node["path"], "sk_草图1")
        self.assertEqual(node["sketch"], "sk_草图2")

    def test_crosscad_export_v14_draft_driving_radius_and_ref_attach(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [
                        {"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": 0.07, "y1": 0.0, "x2": 0.035, "y2": 0.060621778, "dir": 1},
                        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.14, "y2": 0.0, "construction": True},
                        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.07, "y2": 0.121243557, "construction": True},
                    ],
                },
                {
                    "id": "n2",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "frame": {"origin": [0.07, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
                    "profile": [
                        {"kind": "line", "x1": -0.01, "y1": 0.0, "x2": 0.01, "y2": 0.0},
                    ],
                },
                {
                    "id": "n3",
                    "type": "sketch",
                    "ref": {
                        "plane": {
                            "origin": [0.071014083, 0.041, 0.0],
                            "xdir": [0.0, 0.0, -1.0],
                            "ydir": [-0.5, 0.866025404, 0.0],
                        }
                    },
                    "frame": {
                        "origin": [0.071014083, 0.041, 0.0],
                        "xdir": [0.0, 0.0, -1.0],
                        "ydir": [-0.5, 0.866025404, 0.0],
                    },
                    "profile": [
                        {
                            "kind": "spline",
                            "points": [0.0, 0.007, -0.0052, 0.0035, -0.0052, -0.0035, 0.0, -0.007, 0.0052, -0.0035, 0.0052, 0.0035, 0.0, 0.007],
                        }
                    ],
                },
                {
                    "id": "n4",
                    "type": "draft",
                    "plane": "Front Plane",
                    "angle_deg": 3.0,
                    "reverse": False,
                    "faces": [{"kind": "plane", "near": [0.045, 0.0, 0.014], "normal": [1.0, 0.0, 0.0]}],
                },
            ],
        }
        artifact = {
            "recipe": {
                "features": {
                    "features": [
                        {
                            "name": "草图1",
                            "type": "ProfileFeature",
                            "dimensions": [{"name": "D1@草图1", "value_si": 0.07}],
                            "plane": {"frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}, "ref": "Front Plane", "support_kind": "ref_plane"},
                        },
                        {
                            "name": "点2",
                            "type": "RefPoint",
                            "ref_point": {"point": [0.07, 0.0, 0.0], "parent_features": ["草图1"]},
                        },
                        {
                            "name": "基准面1",
                            "type": "RefPlane",
                            "ref_plane": {"parent_features": ["点2", "草图1"], "origin": [0.07, 0.0, 0.0], "normal": [0.0, 1.0, 0.0]},
                        },
                        {
                            "name": "草图2",
                            "type": "ProfileFeature",
                            "plane": {"frame": {"origin": [0.07, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]}, "ref": "Top Plane", "support_kind": "ref_plane", "support_name": "基准面1"},
                        },
                        {
                            "name": "点4",
                            "type": "RefPoint",
                            "dimensions": [{"name": "D1@点4", "value_si": 50.0}],
                            "ref_point": {"point": [0.060621778, 0.035, 0.0], "parent_features": ["草图1"]},
                        },
                        {
                            "name": "基准面4",
                            "type": "RefPlane",
                            "dimensions": [{"name": "D1@基准面4", "value_si": 0.012}],
                            "ref_plane": {"parent_features": ["点4", "草图1"], "origin": [0.071014083, 0.041, 0.0], "normal": [0.866025404, 0.5, 0.0]},
                        },
                        {
                            "name": "草图3",
                            "type": "ProfileFeature",
                            "plane": {"frame": {"origin": [0.071014083, 0.041, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [-0.5, 0.866025404, 0.0]}, "support_kind": "ref_plane", "support_name": "基准面4"},
                        },
                    ]
                }
            }
        }
        res = crosscad_export.tighten_ir_to_profile(graph, profile="1.4", artifact=artifact)
        self.assertTrue(res["ok"], res)
        nodes = {n["id"]: n for n in res["ir"]["nodes"]}

        # n1: driving_radius arc_3point with lock_center/lock_angles
        p1 = nodes["n1"]["profile"]
        self.assertEqual(len(p1), 1)
        self.assertEqual(p1[0]["kind"], "arc_3point")
        self.assertTrue(p1[0]["driving_radius"])
        self.assertTrue(p1[0]["lock_center"])
        self.assertTrue(p1[0]["lock_angles"])

        # n2: curve_normal attach
        self.assertEqual(nodes["n2"]["ref"]["attach"], {"kind": "curve_normal", "curve": "n1", "at": "start"})

        # n3: point_on_curve attach + closed spline (6 unique points)
        att3 = nodes["n3"]["ref"]["attach"]
        self.assertEqual(att3["kind"], "point_on_curve")
        self.assertEqual(att3["curve"], "n1")
        self.assertAlmostEqual(att3["at"], 0.5, places=6)
        self.assertAlmostEqual(att3["normal_offset"], 0.012, places=5)
        self.assertTrue(nodes["n3"]["profile"][0]["closed"])
        self.assertEqual(len(nodes["n3"]["profile"][0]["points"]), 12)

        # n4: draft Layer 1 canonical fields
        d4 = nodes["n4"]
        self.assertEqual(d4["neutral_plane"], {"datum": "front"})
        self.assertEqual(d4["pull_direction"], [0.0, 0.0, 1.0])
        self.assertAlmostEqual(d4["angle"], math.radians(3.0), places=9)
        self.assertEqual(d4["faces"][0]["kind"], "plane")

    def test_analyze_cs_v0352_readback_contracts(self):
        src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        self.assertIn('else if (type == "CosmeticThread")', src)
        self.assertIn("ICosmeticThreadFeatureData", src)
        self.assertIn('fj["ref_point"] = rpj;', src)
        self.assertIn('fj["ref_plane"] = rplj;', src)
        self.assertIn('pj["support_name"]', src)
        self.assertIn('if (spClosed) ej["closed"] = true;', src)


if __name__ == "__main__":
    unittest.main()
