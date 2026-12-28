"""v0.34.0 unit tests for CrossCAD-IR PR #25 CATIA V5 interop fixes."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

from pycompiler import compiler, ir_schema, resolver  # noqa: E402
from pycompiler.errors import FeatureError  # noqa: E402


class TestPr25CatiaInterop(unittest.TestCase):
    def test_rib_normalization_crosscad_defaults(self) -> None:
        graph = {
            "schema_version": "crosscad-ir/1.2",
            "source_cad": "catia",
            "units": "meters",
            "nodes": [
                {"id": "sk", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.02, "y2": 0}]},
                {"id": "rib_sym", "type": "rib", "sketch": "sk", "thickness": 0.003, "symmetric": True},
                {"id": "rib_side", "type": "rib", "sketch": "sk", "thickness": 0.003, "mode": "from_side", "symmetric": False},
            ],
        }
        norm = ir_schema.normalize_crosscad_ir(graph)
        rib_sym = norm["nodes"][1]
        rib_side = norm["nodes"][2]
        self.assertTrue(rib_sym.get("two_sided"))
        self.assertTrue(rib_sym.get("is_norm_to_sketch"))
        self.assertFalse(rib_side.get("two_sided"))
        self.assertNotIn("is_norm_to_sketch", rib_side)

    def test_single_side_lock_mate_grounds_component(self) -> None:
        graph = {
            "schema_version": "crosscad-ir/1.2",
            "document_type": "assembly",
            "source_cad": "catia",
            "extrude_direction_basis": "sketch_frame",
            "units": "meters",
            "nodes": [
                {
                    "id": "block_1",
                    "type": "component",
                    "source": {"path": "parts/block.ir.json"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                },
                {
                    "id": "mate_lock_1",
                    "type": "mate",
                    "mate_type": "lock",
                    "sides": [{"component": "block_1", "kind": "component"}],
                },
            ],
        }
        norm = ir_schema.normalize_crosscad_ir(graph)
        self.assertTrue(norm["nodes"][0].get("fixed"))
        self.assertEqual(ir_schema.validate(norm), [])
        rec: dict = {}
        ops = compiler._plan_node(None, norm["nodes"][1], 0, {"block_1": "block-1"}, rec=rec)
        self.assertEqual(ops, [])
        self.assertEqual(rec.get("note"), "grounded_via_component_fixed")

    def test_manifest_entry_unpacking_builds_doc_registry(self) -> None:
        import server  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "assemblies").mkdir()
            (root / "parts").mkdir()
            asm_ir = {
                "schema_version": "crosscad-ir/1.2",
                "document_type": "assembly",
                "units": "meters",
                "nodes": [
                    {
                        "id": "block_1",
                        "type": "component",
                        "source": {"path": "parts/block.ir.json"},
                        "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                    }
                ],
            }
            part_ir = {
                "schema_version": "crosscad-ir/1.2",
                "units": "meters",
                "nodes": [{"id": "b", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02}],
            }
            (root / "assemblies" / "block_pin.ir.json").write_text(json.dumps(asm_ir), encoding="utf-8")
            (root / "parts" / "block.ir.json").write_text(json.dumps(part_ir), encoding="utf-8")
            manifest = {
                "package_schema": "crosscad-package/1",
                "kind": "assembly",
                "entry": "assemblies/block_pin.ir.json",
                "parts": [{"id": "block", "path": "parts/block.ir.json"}],
            }
            mpath = root / "manifest.json"
            mpath.write_text(json.dumps(manifest), encoding="utf-8")
            graph_obj, doc_reg, _meta, err = server._unpack_crosscad_package_manifest(manifest, str(mpath))
            self.assertFalse(err)
            self.assertIsInstance(graph_obj, dict)
            self.assertEqual(graph_obj.get("document_type"), "assembly")
            self.assertIn("block", doc_reg)
            resolved_src = graph_obj["nodes"][0]["source"]["path"]
            self.assertEqual(Path(resolved_src).resolve(), (root / "parts" / "block.ir.json").resolve())

    def test_cylinder_anchor_surface_and_axis_center_passes(self) -> None:
        hole_face = {
            "i": 3,
            "kind": "cylinder",
            "origin": [0.0, 0.0, 0.0],
            "axis": [0.0, 0.0, 1.0],
            "radius": 0.005,
            "point": [0.005, 0.0, 0.01],
            "bbox": [-0.005, -0.005, 0.0, 0.005, 0.005, 0.02],
        }
        distant_coaxial = {
            "i": 7,
            "kind": "cylinder",
            "origin": [0.0, 0.0, 0.05],
            "axis": [0.0, 0.0, 1.0],
            "radius": 0.005,
            "point": [0.005, 0.0, 0.06],
            "bbox": [-0.005, -0.005, 0.05, 0.005, 0.005, 0.07],
        }
        concentric_other_radius = {
            "i": 9,
            "kind": "cylinder",
            "origin": [0.0, 0.0, 0.0],
            "axis": [0.0, 0.0, 1.0],
            "radius": 0.010,
            "point": [0.010, 0.0, 0.01],
            "bbox": [-0.010, -0.010, 0.0, 0.010, 0.010, 0.02],
        }

        with mock.patch.object(
            resolver,
            "_analyze_assembly_payload",
            return_value={"faces": [hole_face, distant_coaxial]},
        ):
            # Pass 1: surface point still matches
            self.assertEqual(
                resolver.resolve_component_entity_by_anchor(
                    None, 0, "block-1", {"kind": "cylinder", "near": [0.005, 0.0, 0.01]}, "m1"
                ),
                ("face", 3),
            )
            # Pass 2: axis-center point matches hole_face and excludes distant_coaxial via bbox
            self.assertEqual(
                resolver.resolve_component_entity_by_anchor(
                    None, 0, "block-1", {"kind": "cylinder", "near": [0.0, 0.0, 0.01]}, "m2"
                ),
                ("face", 3),
            )

        with mock.patch.object(
            resolver,
            "_analyze_assembly_payload",
            return_value={"faces": [hole_face, concentric_other_radius]},
        ):
            # Fail closed on distinct coaxial radii without disambiguator
            with self.assertRaises(FeatureError) as ctx:
                resolver.resolve_component_entity_by_anchor(
                    None, 0, "block-1", {"kind": "cylinder", "near": [0.0, 0.0, 0.01]}, "m3"
                )
            self.assertEqual(ctx.exception.code, "REFERENCE_AMBIGUOUS")
            # Radius disambiguates cleanly
            self.assertEqual(
                resolver.resolve_component_entity_by_anchor(
                    None,
                    0,
                    "block-1",
                    {"kind": "cylinder", "near": [0.0, 0.0, 0.01], "radius": 0.005},
                    "m4",
                ),
                ("face", 3),
            )

    def test_cs_loft_aligned_selector_uses_extsketchsegment_and_select4(self) -> None:
        cs_path = (
            REPO_ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Features.cs"
        )
        src = cs_path.read_text(encoding="utf-8")
        self.assertIn("TrySelectAlignedLoftProfiles", src)
        fn_src = src.split("private bool TrySelectAlignedLoftProfiles", 1)[1][:10000]
        self.assertIn('"EXTSKETCHSEGMENT"', fn_src)
        self.assertIn("bestSeg.Select4(i > 0, selData)", fn_src)


if __name__ == "__main__":
    unittest.main()
