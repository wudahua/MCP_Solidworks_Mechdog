"""Offline unit tests for v0.17.1 Batch 2 (S3 crosscad-package/1, S2 cone/sphere/custom plane, S1 loft/sweep/rib)."""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO, "compiler", "solidworks"))
sys.path.insert(0, os.path.join(REPO, "adapters", "claude"))

import crosscad_package  # noqa: E402
import thin_ir_mapper  # noqa: E402
from pycompiler import ir_schema, resolver  # noqa: E402
from pycompiler.errors import FeatureError  # noqa: E402


class _FakeFacePort:
    def __init__(self, faces):
        self._faces = faces

    def execute(self, tool, params, state_version):
        return {
            "status": "COMPLETED",
            "stateVersion": state_version,
            "cadState": {"features": [json.dumps({"faces": self._faces})]},
        }


class TestV0171CrossCadBatch2(unittest.TestCase):
    def test_s3_export_and_verify_crosscad_package(self):
        with tempfile.TemporaryDirectory(prefix="ccpkg_test_") as tmp:
            part_ir = {
                "schema_version": "0.8.0-mechdog-draft",
                "units": "meters",
                "nodes": [
                    {"id": "sk1", "type": "sketch", "ref": {"datum": "front"}, "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}, "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.04}]},
                    {"id": "e1", "type": "extrude", "operation": "boss", "sketch": "sk1", "depth": 0.05},
                ],
            }
            asm_ir = {
                "schema_version": "0.8.0-mechdog-draft",
                "units": "meters",
                "document_type": "assembly",
                "nodes": [
                    {
                        "id": "c1", "type": "component",
                        "source": {"path": r"C:\Hardcoded\Path\中文零件-1.SLDPRT"},
                        "fixed": True,
                        "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                    },
                ],
            }
            res = crosscad_package.export_crosscad_package(
                tmp,
                parts=[{"source_name": "中文零件-1.SLDPRT", "part_key": "part_cn_1", "ir": part_ir, "baseline": {"topology": {"bodies": 1, "faces": 3}}}],
                assemblies=[{"source_name": "TopAsm.SLDASM", "ir": asm_ir}],
                source_version="32.4.0",
            )
            self.assertEqual(res["status"], "EXPORTED")
            self.assertEqual(res["parts_count"], 1)
            self.assertEqual(res["assemblies_count"], 1)
            self.assertEqual(crosscad_package.verify_crosscad_package(tmp), [])

            # Verify assembly component path was rewritten to relative part_key (zero hardcoded C:\!)
            with open(os.path.join(tmp, "assemblies", "topasm.ir.json"), encoding="utf-8") as fh:
                asm_out = json.load(fh)
            self.assertEqual(asm_out["schema_version"], "crosscad-ir/1.0")
            self.assertEqual(asm_out["nodes"][0]["source"]["part_key"], "part_cn_1")
            self.assertEqual(asm_out["nodes"][0]["source"]["path"], "parts/part_cn_1.ir.json")

            # Verify tamper detection
            with open(os.path.join(tmp, "parts", "part_cn_1.ir.json"), "a", encoding="utf-8") as fh:
                fh.write(" ")
            errs = crosscad_package.verify_crosscad_package(tmp)
            self.assertTrue(any("sha256 mismatch" in e for e in errs))

    def test_s2_cone_sphere_and_custom_datum_plane_resolution(self):
        faces = [
            {"i": 0, "kind": "plane", "planar": True, "point": [0.0, 0.0, 0.05], "normal": [0.0, 0.0, 1.0]},
            {"i": 1, "kind": "cone", "origin": [0.0, 0.0, 0.0], "axis": [0.0, 0.0, 1.0], "radius": 0.01, "half_angle": math.radians(15.0), "point": [0.01, 0.0, 0.0]},
            {"i": 2, "kind": "sphere", "center": [0.05, 0.0, 0.0], "radius": 0.02, "point": [0.07, 0.0, 0.0]},
        ]
        port = _FakeFacePort(faces)

        # Cone positive match (point on cone axis)
        kind, idx = resolver.resolve_component_entity_by_anchor(
            port, 0, "comp-1", {"kind": "cone", "near": [0.0, 0.0, 0.02], "dir": [0.0, 0.0, 1.0]}
        )
        self.assertEqual((kind, idx), ("face", 1))

        # Cone negative match -> loud FeatureError
        with self.assertRaises(FeatureError):
            resolver.resolve_component_entity_by_anchor(
                port, 0, "comp-1", {"kind": "cone", "near": [0.5, 0.5, 0.5], "dir": [0.0, 0.0, 1.0]}
            )

        # Sphere positive match (surface point + radius)
        kind, idx = resolver.resolve_component_entity_by_anchor(
            port, 0, "comp-1", {"kind": "sphere", "near": [0.07, 0.0, 0.0], "radius": 0.02}
        )
        self.assertEqual((kind, idx), ("face", 2))

        # Sphere wrong radius -> loud FeatureError
        with self.assertRaises(FeatureError):
            resolver.resolve_component_entity_by_anchor(
                port, 0, "comp-1", {"kind": "sphere", "near": [0.07, 0.0, 0.0], "radius": 0.09}
            )

        # Custom non-standard datum_plane fallback via near + dir -> resolves planar face #0
        kind, idx = resolver.resolve_component_entity_by_anchor(
            port, 0, "comp-1", {"kind": "datum_plane", "datum": "Plane1", "near": [0.01, 0.01, 0.05], "dir": [0.0, 0.0, 1.0]}
        )
        self.assertEqual((kind, idx), ("face", 0))

    def test_s1_solid_loft_sweep_rib_mapping(self):
        ensure = lambda name: {"Sketch1": "n1", "Sketch2": "n2"}.get(name)
        loft_n = thin_ir_mapper._solid_loft_node(
            {"name": "Loft1"}, {"parent_curves": ["Sketch1", "Sketch2"], "is_surface": False}, ensure
        )
        self.assertEqual(loft_n, {"type": "loft", "profiles": ["n1", "n2"]})

        sweep_n = thin_ir_mapper._solid_sweep_node(
            {"name": "Sweep1"}, {"profile_sketch": "Sketch1", "path_sketch": "Sketch2"}, ensure
        )
        self.assertEqual(sweep_n, {"type": "sweep", "sketch": "n1", "path": "n2"})

        rib_n = thin_ir_mapper._rib_node(
            {"name": "Rib1"}, {"sketch": "Sketch1", "thickness": 0.005, "side": "both"}, ensure
        )
        self.assertEqual(rib_n, {"type": "rib", "sketch": "n1", "thickness": 0.005, "side": "both"})

        # Fail-closed on twisted sweep
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError):
            thin_ir_mapper._solid_sweep_node(
                {"name": "SweepTwist"}, {"profile_sketch": "Sketch1", "path_sketch": "Sketch2", "twist_angle_deg": 90.0}, ensure
            )


if __name__ == "__main__":
    unittest.main()
