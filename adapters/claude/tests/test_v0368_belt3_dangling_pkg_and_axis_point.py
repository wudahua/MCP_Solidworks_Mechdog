#!/usr/bin/env python3
"""v0.36.8 regression tests for R1/R2/R3:
- R1: export_crosscad_package never emits assemblies with dangling component refs
      (prunes component/mate/belt_chain when allow_partial=True; fail-closed when allow_partial=False).
- R2: Belt3-27 curve_pattern body index stability (compiler preserves int indices;
      C# SelectSolidBodiesForPattern sorts solid bodies by feature-tree creation order).
- R3: ReadMates & _build_assembly_ir_from_recipe preserve/transform optional axis_point
      on cylinder/cone anchors cleanly under crosscad-ir v1.4.6.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "adapters" / "claude"))
sys.path.insert(0, str(ROOT / "compiler" / "solidworks"))

import crosscad_export  # noqa: E402
import crosscad_package  # noqa: E402
import server  # noqa: E402
from pycompiler import compiler  # noqa: E402


def _has_crosscad_ir() -> bool:
    try:
        import crosscad_ir  # noqa: F401
        return True
    except ImportError:
        return False


def _valid_box_part_ir() -> dict:
    return {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "document_type": "part",
        "nodes": [
            {
                "id": "n1",
                "type": "sketch",
                "ref": {"datum": "front"},
                "profile": [
                    {"kind": "rectangle", "cx": 0.0, "cy": 0.0, "w": 0.04, "h": 0.04},
                ],
            },
            {
                "id": "n2",
                "type": "extrude",
                "sketch": "n1",
                "operation": "boss",
                "end": "blind",
                "depth": 0.02,
            },
        ],
    }


def _skipped_twist_spring_ir() -> dict:
    return {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "document_type": "part",
        "nodes": [
            {
                "id": "n1",
                "type": "sketch",
                "ref": {"datum": "front"},
                "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.05}],
            },
            {
                "id": "n2",
                "type": "sketch",
                "ref": {"datum": "top"},
                "profile": [{"kind": "circle", "cx": 0.01, "cy": 0.0, "diameter": 0.004}],
            },
            {
                "id": "n3",
                "type": "sweep",
                "sketch": "n2",
                "path": "n1",
                "twist_ctrl": "specify_twist_value",
                "twist_angle": 12.566370614,
            },
        ],
    }


def _asm_with_valid_and_skipped_ir() -> dict:
    return {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "document_type": "assembly",
        "nodes": [
            {
                "id": "c1",
                "type": "component",
                "source": {"part_key": "block", "path": "block.SLDPRT"},
                "fixed": True,
                "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
            },
            {
                "id": "c2",
                "type": "component",
                "source": {"part_key": "spring", "path": "spring.SLDPRT"},
                "fixed": False,
                "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.05, 0, 0, 1],
            },
            {
                "id": "m1",
                "type": "mate",
                "mate_type": "coincident",
                "alignment": "closest",
                "sides": [
                    {
                        "component": "c1",
                        "anchor": {"near": [0.02, 0.0, 0.01], "kind": "plane", "dir": [1.0, 0.0, 0.0]},
                    },
                    {
                        "component": "c2",
                        "anchor": {"near": [0.0, 0.0, 0.01], "kind": "plane", "dir": [-1.0, 0.0, 0.0]},
                    },
                ],
            },
            {
                "id": "c3",
                "type": "component",
                "source": {"part_key": "plate", "path": "plate.SLDPRT"},
                "fixed": False,
                "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.02, 1],
            },
            {
                "id": "m2",
                "type": "mate",
                "mate_type": "coincident",
                "alignment": "closest",
                "sides": [
                    {
                        "component": "c1",
                        "anchor": {"near": [0.005, 0.0, 0.02], "kind": "plane", "dir": [0.0, 0.0, 1.0]},
                    },
                    {
                        "component": "c3",
                        "anchor": {"near": [0.005, 0.0, 0.0], "kind": "plane", "dir": [0.0, 0.0, -1.0]},
                    },
                ],
            },
            {
                "id": "bc1",
                "type": "belt_chain",
                "pulleys": [
                    {"component": "c1", "anchor": {"near": [0.0, 0.0, 0.0], "kind": "cylinder", "dir": [0, 0, 1], "radius": 0.01, "origin_anchor_verified": True}},
                    {"component": "c2", "anchor": {"near": [0.0, 0.0, 0.0], "kind": "cylinder", "dir": [0, 0, 1], "radius": 0.01, "origin_anchor_verified": True}},
                ],
                "engage_belt": True,
            },
        ],
    }


class TestV0368R1DanglingPackageRefs(unittest.TestCase):
    def test_allow_partial_prunes_dangling_component_and_verifies_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = crosscad_package.export_crosscad_package(
                output_dir=td,
                parts=[
                    {"source_name": "block.SLDPRT", "part_key": "block", "ir": _valid_box_part_ir()},
                    {"source_name": "plate.SLDPRT", "part_key": "plate", "ir": _valid_box_part_ir()},
                    {"source_name": "spring.SLDPRT", "part_key": "spring", "ir": _skipped_twist_spring_ir()},
                ],
                assemblies=[
                    {"source_name": "demo.SLDASM", "part_key": "demo", "ir": _asm_with_valid_and_skipped_ir()},
                ],
                profile="1.4",
                allow_partial=True,
                strict_profile=True,
            )
            self.assertEqual(res["status"], "PARTIAL_EXPORT")
            self.assertEqual(res["parts_count"], 2)
            self.assertEqual(res["skipped_parts_count"], 1)
            self.assertEqual(res["assemblies_count"], 1)

            compat = json.loads((Path(td) / "compatibility.json").read_text(encoding="utf-8"))
            self.assertTrue(compat["parts"]["spring"]["l0_rebuildable"])
            self.assertEqual(compat["parts"]["spring"]["skip_reason"], "profile_gap")
            asm_compat = compat["assemblies"]["demo"]
            self.assertTrue(asm_compat["partial"])
            self.assertEqual([c["id"] for c in asm_compat["pruned_components"]], ["c2"])
            self.assertEqual(sorted(m["id"] for m in asm_compat["pruned_mates"]), ["bc1", "m1"])

            asm_ir = json.loads((Path(td) / "assemblies" / "demo.ir.json").read_text(encoding="utf-8"))
            ids = {n["id"] for n in asm_ir["nodes"]}
            self.assertEqual(ids, {"c1", "c3", "m2"})

            if _has_crosscad_ir():
                errs = crosscad_package.verify_crosscad_package(td, profile="1.4", check_dof=True)
                self.assertEqual(errs, [], msg=f"verify failed: {errs}")
                import crosscad_ir  # noqa: PLC0415
                raw_v = crosscad_ir.verify_package(td, profile="1.4", check_dof=True)
                self.assertTrue(raw_v.ok, msg=f"crosscad_ir.verify_package failed: {raw_v}")
                self.assertIsNotNone(raw_v.dof_audit)

    def test_strict_no_partial_fails_closed_on_dangling_component(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = crosscad_package.export_crosscad_package(
                output_dir=td,
                parts=[
                    {"source_name": "block.SLDPRT", "part_key": "block", "ir": _valid_box_part_ir()},
                    {"source_name": "spring.SLDPRT", "part_key": "spring", "ir": _skipped_twist_spring_ir()},
                ],
                assemblies=[
                    {"source_name": "demo.SLDASM", "part_key": "demo", "ir": _asm_with_valid_and_skipped_ir()},
                ],
                profile="1.4",
                allow_partial=False,
                strict_profile=True,
            )
            self.assertEqual(res["assemblies_count"], 0)
            self.assertEqual(res["skipped_assemblies_count"], 1)
            self.assertFalse((Path(td) / "assemblies" / "demo.ir.json").exists())
            compat = json.loads((Path(td) / "compatibility.json").read_text(encoding="utf-8"))
            self.assertEqual(compat["assemblies"]["demo"]["status"], "SKIPPED_INVALID")
            codes = {g.get("code") for g in compat["assemblies"]["demo"]["gaps"]}
            self.assertIn("PACKAGE_COMPONENT_REF_BROKEN", codes)


class TestV0368R2Belt3CurvePatternBodyStability(unittest.TestCase):
    def test_compiler_preserves_int_body_index_and_resolves_node_id(self) -> None:
        nf = {"n1": "草图1", "n11": "倒角4", 1: "SHOULD_NOT_BE_USED"}
        node_idx = {
            "id": "s7",
            "type": "curve_pattern",
            "curve": "n1",
            "bodies": [1],
            "count": 57,
            "equal_spacing": True,
            "tangent_to_curve": True,
            "offset_curve": True,
        }
        ops_idx = compiler._plan_node(port=0, node=node_idx, state_version=1, node_features=nf)
        self.assertEqual(json.loads(ops_idx[0].params["bodies_json"]), [1])

        node_str = dict(node_idx, bodies=["n11"])
        ops_str = compiler._plan_node(port=0, node=node_str, state_version=1, node_features=nf)
        self.assertEqual(json.loads(ops_str[0].params["bodies_json"]), ["倒角4"])

    def test_csharp_orders_solid_bodies_by_feature_creation_order(self) -> None:
        feat_cs = (
            ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Features.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("var orderedSolidBodies = solidBodies", feat_cs)
        self.assertIn("target = orderedSolidBodies[idx];", feat_cs)
        self.assertIn("featOrder.TryGetValue(bf.Name, out int fo)", feat_cs)
        self.assertIn("unique feature-owner match", feat_cs)

        an_cs = (
            ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        self.assertIn('cj["access_selections_ok"] = false;', an_cs)


class TestV0368R3CylinderAxisPoint(unittest.TestCase):
    def test_csharp_preserves_raw_axis_point_before_surface_pick_override(self) -> None:
        asm_cs = (
            ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Assembly.cs"
        ).read_text(encoding="utf-8")
        ap_pos = asm_cs.find('ej["axis_point"] = new JArray')
        cp_pos = asm_cs.find("mFace.GetClosestPointOn(mx, my, mz)")
        self.assertGreater(ap_pos, 0)
        self.assertGreater(cp_pos, ap_pos)

    def test_build_assembly_ir_transforms_axis_point_and_passes_v146(self) -> None:
        # Component translated by (+0.1, +0.2, +0.3), rotated 0 deg.
        recipe = {
            "components": [
                {
                    "name": "shaft-1",
                    "path": "C:/tmp/shaft.SLDPRT",
                    "fixed": True,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0.2, 0.3, 1.0],
                },
                {
                    "name": "hub-1",
                    "path": "C:/tmp/hub.SLDPRT",
                    "fixed": False,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0.2, 0.3, 1.0],
                },
            ],
            "mates": {
                "mates": [
                    {
                        "name": "Concentric1",
                        "type": "concentric",
                        "entities": [
                            {
                                "component": "shaft-1",
                                "kind": "cylinder",
                                "params": [0.11, 0.2, 0.3, 0.0, 0.0, 1.0, 0.01],
                                "axis_point": [0.1, 0.2, 0.3],
                                "params_source": "face_closest_point",
                            },
                            {
                                "component": "hub-1",
                                "kind": "cylinder",
                                "params": [0.11, 0.2, 0.3, 0.0, 0.0, 1.0, 0.01],
                                "axis_point": [0.1, 0.2, 0.3],
                                "params_source": "face_closest_point",
                            },
                        ],
                    }
                ]
            },
        }
        asm_res = server._build_assembly_ir_from_recipe(
            {"components": recipe["components"]}, recipe["mates"], [],
        )
        self.assertIsNotNone(asm_res)
        asm_ir = asm_res["graph"]
        mate_node = [n for n in asm_ir["nodes"] if n["type"] == "mate"][0]
        anc0 = mate_node["sides"][0]["anchor"]
        self.assertEqual(anc0["axis_point"], [0.0, 0.0, 0.0])
        self.assertAlmostEqual(anc0["near"][0], 0.01, places=6)

        exp = crosscad_export.tighten_ir_to_profile(asm_ir, profile="1.4", allow_partial=False)
        self.assertTrue(exp["ok"], msg=f"tighten failed: {exp}")
        out_mate = [n for n in exp["ir"]["nodes"] if n["type"] == "mate"][0]
        self.assertEqual(out_mate["sides"][0]["anchor"]["axis_point"], [0.0, 0.0, 0.0])


if __name__ == "__main__":
    unittest.main()
