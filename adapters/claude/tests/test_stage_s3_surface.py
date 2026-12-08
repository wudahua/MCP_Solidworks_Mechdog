"""Offline unit tests for Stage S3 native surface modeling, knit/thicken/mirror_body/combine,
pure-surface validation semantics, and bilingual MCP discovery."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", ".."))
_COMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
_PLANNER_ROOT = os.path.join(_REPO_ROOT, "cad-planner")

for _p in (_ADAPTER_DIR, _COMPILER_ROOT, _PLANNER_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler import compiler, ir_schema  # noqa: E402
from validation.engine import validate_against_spec, validate_roundtrip_evidence  # noqa: E402
import discovery  # noqa: E402
import server  # noqa: E402


class _FakeSurfacePort:
    """In-memory mock ExecutionPort that echoes deterministic runtime sketch/body names."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._sketch_seq = 0
        self._body_seq = 0

    def get_state(self) -> int:
        return 0

    def execute(self, tool: str, params: dict, state_version: int) -> dict:
        self.calls.append((tool, dict(params)))
        if tool == "analyze_model":
            return {"status": "COMPLETED", "stateVersion": state_version, "cadState": {"features": ["{\"faces\":[]}"]}}
        nv = state_version + 1
        cad_state: dict = {"stateVersion": nv, "features": []}
        if tool == "create_sketch":
            self._sketch_seq += 1
            cad_state["activeSketch"] = f"Sketch{self._sketch_seq}"
        elif tool == "create_3d_sketch":
            self._sketch_seq += 1
            cad_state["activeSketch"] = f"3DSketch{self._sketch_seq}"
        elif tool == "add_reference_geometry":
            self._sketch_seq += 1
            cad_state["features"] = [f"Plane{self._sketch_seq}"]
        elif tool == "surface_feature":
            self._body_seq += 1
            ft = params.get("feature_type", "surf")
            cad_state["features"] = [f"Surface-{ft}{self._body_seq}"]
        elif tool == "surface_finish_feature":
            self._body_seq += 1
            op = params.get("operation", "finish")
            cad_state["features"] = [f"Body-{op}{self._body_seq}"]
        return {"status": "COMPLETED", "stateVersion": nv, "cadState": cad_state}


class StageS3SurfaceIRAndCompilerTests(unittest.TestCase):
    def test_surface_extrude_and_thicken_pipeline(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [
                        {"kind": "arc", "cx": 0.0, "cy": 0.0, "x1": 0.02, "y1": 0.0, "x2": -0.02, "y2": 0.0, "dir": 1},
                    ],
                },
                {
                    "id": "sf1",
                    "type": "surface_extrude",
                    "sketch": "s1",
                    "depth": 0.05,
                    "mid_plane": True,
                },
                {
                    "id": "th1",
                    "type": "thicken",
                    "surface": "sf1",
                    "thickness": 0.003,
                    "side": "both",
                    "merge_result": True,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        port = _FakeSurfacePort()
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)

        sf_call = [p for t, p in port.calls if t == "surface_feature"][0]
        self.assertEqual(sf_call["feature_type"], "extrude")
        self.assertAlmostEqual(sf_call["depth"], 0.05)
        self.assertTrue(sf_call["mid_plane"])

        th_call = [p for t, p in port.calls if t == "surface_finish_feature"][0]
        self.assertEqual(th_call["operation"], "thicken")
        self.assertEqual(th_call["surface_body"], "Surface-extrude1")
        self.assertAlmostEqual(th_call["thickness"], 0.003)
        self.assertEqual(th_call["side"], "both")

    def test_frigate_style_surface_loft_planar_knit_mirror_combine(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s_bow",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "circle", "diameter": 0.02}],
                },
                {
                    "id": "s_stern",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.08},
                    "profile": [{"kind": "circle", "diameter": 0.04}],
                },
                {
                    "id": "g1",
                    "type": "sketch_3d",
                    "profile": [{"kind": "line", "x1": 0.01, "y1": 0.0, "z1": 0.0, "x2": 0.02, "y2": 0.0, "z2": 0.08}],
                },
                {
                    "id": "hull_side",
                    "type": "surface_loft",
                    "profiles": ["s_bow", "s_stern"],
                    "guide_curves": ["g1"],
                    "maintain_tangency": True,
                },
                {"id": "cap_bow", "type": "surface_planar", "sketch": "s_bow"},
                {"id": "cap_stern", "type": "surface_planar", "sketch": "s_stern"},
                {
                    "id": "hull_half",
                    "type": "knit_surface",
                    "surfaces": ["hull_side", "cap_bow", "cap_stern"],
                    "try_to_form_solid": True,
                    "knit_tolerance": 0.0001,
                },
                {
                    "id": "hull_other",
                    "type": "mirror_body",
                    "plane": {"datum": "right"},
                    "bodies": ["hull_half"],
                    "merge_solids": False,
                },
                {
                    "id": "hull_full",
                    "type": "combine",
                    "combine_type": "add",
                    "main_body": "hull_half",
                    "tool_bodies": ["hull_other"],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        port = _FakeSurfacePort()
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)

        surf_calls = [p for t, p in port.calls if t == "surface_feature"]
        self.assertEqual([c["feature_type"] for c in surf_calls], ["loft", "planar", "planar"])
        self.assertEqual(json.loads(surf_calls[0]["profiles"]), ["Sketch1", "Sketch3"])
        self.assertEqual(json.loads(surf_calls[0]["guide_curves"]), ["3DSketch4"])
        self.assertEqual(surf_calls[1]["sketch_name"], "Sketch1")
        self.assertEqual(surf_calls[2]["sketch_name"], "Sketch3")

        finish_calls = [p for t, p in port.calls if t == "surface_finish_feature"]
        self.assertEqual([c["operation"] for c in finish_calls], ["knit", "mirror_body", "combine"])
        self.assertEqual(
            json.loads(finish_calls[0]["surface_bodies"]),
            ["Surface-loft1", "Surface-planar2", "Surface-planar3"],
        )
        self.assertTrue(finish_calls[0]["try_to_form_solid"])
        self.assertEqual(finish_calls[1]["plane"], "Right Plane")
        self.assertEqual(json.loads(finish_calls[1]["bodies"]), ["Body-knit4"])
        self.assertEqual(finish_calls[2]["main_body"], "Body-knit4")
        self.assertEqual(json.loads(finish_calls[2]["tool_bodies"]), ["Body-mirror_body5"])

    def test_stage_s3_validation_rejects_bad_references(self):
        bad_graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.02},
                {"id": "k1", "type": "knit_surface", "surfaces": ["b1"]},
                {"id": "t1", "type": "thicken", "surface": "b1", "thickness": -0.002, "side": "invalid"},
                {"id": "c1", "type": "combine", "combine_type": "xor", "main_body": "b1", "tool_bodies": ["b1"]},
            ],
        }
        errs = ir_schema.validate(bad_graph)
        self.assertGreaterEqual(len(errs), 5)


class StageS3PureSurfaceValidationTests(unittest.TestCase):
    def test_pure_surface_spec_marks_volume_not_applicable(self):
        spec = {
            "expected": {
                "bodies": 0,
                "surface_body_count": 1,
                "volume_m3": 0.0,
                "surface_area_m2": 0.01,
                "cg": {"x": 0.0, "y": 0.0, "z": 0.0},
            }
        }
        actual = {
            "geometry": {"bodies": 0, "surface_body_count": 1},
            "mass_properties": {"volume_m3": None, "surface_area_m2": 0.01, "cg": {}},
        }
        report = validate_against_spec(spec, actual)
        self.assertEqual(report["verdict"], "PASS")
        by_name = {m["metric"]: m for m in report["metrics"]}
        self.assertEqual(by_name["mass.volume_m3"]["status"], "NOT_APPLICABLE")
        self.assertEqual(by_name["mass.cg.x"]["status"], "NOT_APPLICABLE")
        self.assertEqual(by_name["mass.surface_area_m2"]["status"], "PASS")

    def test_solid_spec_still_fails_when_only_surface_exists(self):
        spec = {"expected": {"bodies": 1, "volume_m3": 1e-4}}
        actual = {
            "geometry": {"bodies": 0, "surface_body_count": 1},
            "mass_properties": {"volume_m3": 0.0},
        }
        report = validate_against_spec(spec, actual)
        self.assertEqual(report["verdict"], "FAIL")

    def test_pure_surface_roundtrip_marks_volume_not_applicable(self):
        source_artifact = {
            "identity": {"source_path": "C:/tmp/src_surf.SLDPRT"},
            "evidence": {"document": {"title": "src_surf.SLDPRT"}},
            "recipe": {
                "geometry": {
                    "bodies": 0, "surface_body_count": 2, "faces": 2, "edges": 6, "vertices": 4,
                    "bounding_box": {
                        "min_x": 0.0, "min_y": 0.0, "min_z": 0.0,
                        "max_x": 0.1, "max_y": 0.05, "max_z": 0.02,
                        "dx": 0.1, "dy": 0.05, "dz": 0.02,
                    },
                },
                "mass_properties": {"volume_m3": None, "surface_area_m2": 0.012, "cg": {}},
                "features": {"features": [{"name": "Surface-Extrude1", "type": "RefSurfExtrude"}]},
            },
        }
        actual = {
            "document": {"path": "C:/tmp/rebuilt_surf.SLDPRT", "title": "rebuilt_surf.SLDPRT"},
            "server_instance": "srv-1",
            "operations": {
                "verify_state": {"operation_id": "op1", "server_instance": "srv-1"},
                "geometry": {"operation_id": "op2", "server_instance": "srv-1"},
                "mass_properties": {"operation_id": "op3", "server_instance": "srv-1"},
                "features": {"operation_id": "op4", "server_instance": "srv-1"},
            },
            "geometry": {
                "bodies": 0, "surface_body_count": 2, "faces": 2, "edges": 6, "vertices": 4,
                "bounding_box": {
                    "min_x": 0.0, "min_y": 0.0, "min_z": 0.0,
                    "max_x": 0.1, "max_y": 0.05, "max_z": 0.02,
                    "dx": 0.1, "dy": 0.05, "dz": 0.02,
                },
            },
            "mass_properties": {"volume_m3": None, "surface_area_m2": 0.012, "cg": {}},
            "features": {"features": [{"name": "Surface-Extrude1", "type": "RefSurfExtrude"}]},
        }
        report = validate_roundtrip_evidence(source_artifact, actual)
        self.assertEqual(report["verdict"], "PASS", report)
        by_name = {m["metric"]: m for m in report["metrics"]}
        self.assertEqual(by_name["mass.volume_m3"]["status"], "NOT_APPLICABLE")
        self.assertEqual(by_name["mass.cg.z"]["status"], "NOT_APPLICABLE")

    def test_roundtrip_compares_extracted_surface_and_helix_feature_params(self):
        feats = [
            {"name": "Helix1", "type": "Helix", "helix": {"defined_by": "pitch_and_revolution", "pitch": 0.008, "revolutions": 2.5}},
            {"name": "Surface-Extrude1", "type": "RefSurfExtrude", "surface_extrude": {"depth": 0.04}},
            {"name": "Thicken1", "type": "Thicken", "thicken": {"thickness": 0.003, "side": "side1"}},
            {"name": "Combine1", "type": "Combine", "combine": {"combine_type": "add"}},
        ]
        base_geo = {
            "bodies": 1, "faces": 6, "edges": 12, "vertices": 8,
            "bounding_box": {"min_x": 0, "min_y": 0, "min_z": 0, "max_x": 0.1, "max_y": 0.1, "max_z": 0.1, "dx": 0.1, "dy": 0.1, "dz": 0.1},
        }
        base_mass = {"volume_m3": 1e-4, "surface_area_m2": 0.02, "cg": {"x": 0.05, "y": 0.05, "z": 0.05}}
        src = {
            "identity": {"source_path": "C:/tmp/src_ext.SLDPRT"},
            "evidence": {"document": {"title": "src_ext.SLDPRT"}},
            "recipe": {"geometry": base_geo, "mass_properties": base_mass, "features": {"features": feats}},
        }
        act = {
            "document": {"path": "C:/tmp/act_ext.SLDPRT", "title": "act_ext.SLDPRT"},
            "server_instance": "srv-1",
            "operations": {
                k: {"operation_id": f"op-{k}", "server_instance": "srv-1"}
                for k in ("verify_state", "geometry", "mass_properties", "features")
            },
            "geometry": base_geo,
            "mass_properties": base_mass,
            "features": {"features": feats},
        }
        rep_ok = validate_roundtrip_evidence(src, act)
        self.assertEqual(rep_ok["verdict"], "PASS", rep_ok)
        by_name = {m["metric"]: m for m in rep_ok["metrics"]}
        self.assertEqual(by_name["feature[0].helix.pitch"]["status"], "PASS")
        self.assertEqual(by_name["feature[1].surface_extrude.depth"]["status"], "PASS")
        self.assertEqual(by_name["feature[2].thicken.thickness"]["status"], "PASS")
        self.assertEqual(by_name["feature[3].combine.combine_type"]["status"], "PASS")

        # Mutate thicken thickness -> must FAIL
        act_bad = json.loads(json.dumps(act))
        act_bad["features"]["features"][2]["thicken"]["thickness"] = 0.005
        rep_bad = validate_roundtrip_evidence(src, act_bad)
        self.assertEqual(rep_bad["verdict"], "FAIL")


class StageS3DiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._catalog = discovery.apply_discovery_mode(
            server.mcp, mode="search", normalize_fn=server._normalize_tool_surface
        )

    def tearDown(self) -> None:
        discovery.restore_full_surface(server.mcp, self._catalog)

    def test_chinese_surface_keywords_discover_stage_s3_tools(self):
        search_tool = server.mcp._tool_manager.get_tool("mechdog_search_tools")
        for query, expected in (
            ("缝合", "surface_finish_feature"),
            ("加厚", "surface_finish_feature"),
            ("体镜像", "surface_finish_feature"),
            ("平面曲面", "surface_feature"),
        ):
            res = json.loads(
                asyncio.run(search_tool.run({"query": query, "category": "surface", "limit": 5}, context=None, convert_result=False))
            )
            names = [item["name"] for item in res["tools"]]
            self.assertIn(expected, names, f"query={query!r} returned {names}")


if __name__ == "__main__":
    unittest.main()
