"""v0.36.7 regression tests covering the three v0.36.6 field feedback reports:
1) Report 2: fillet/chamfer keep_features relocation to extensions.solidworks, SW Layer-0 auto-IR
   root metadata stripping, direct script CLI execution, EMPTY_EXPORT on all-skipped partial export,
   profile pass-through in --verify, and CROSSCAD_IR_MISSING fail-closed guard.
2) Report 1: coincident/concentric auto-IR alignment='closest', pose_check mismatch_count & warning,
   batch/deferred rebuild set_component_transform/set_component_fixed, POSE_REVERTED_BY_SOLVER,
   analyze_assembly(features) + ReadMates raw_alignment/flipped/suppressed/mate_group.
3) Report 3: CreatePattern pre/post BuildBodySummary zero-instance rollback + PATTERN_NO_INSTANCES.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = pathlib.Path(__file__).resolve().parents[3]
ADAPTER_DIR = REPO / "adapters" / "claude"
for p in (str(REPO), str(ADAPTER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from adapters.claude import crosscad_export, crosscad_package, server, thin_ir_mapper  # noqa: E402


def _make_auto_ir_fillet_artifact(td: pathlib.Path) -> tuple[pathlib.Path, dict]:
    features = {
        "features": [
            {
                "name": "Sketch1",
                "type": "ProfileFeature",
                "sketch": {"counts": {"circle": 1}},
            },
            {
                "name": "Boss-Extrude1",
                "type": "Extrusion",
                "parent_sketch": "Sketch1",
                "extrude": {"operation": "boss", "end": "blind", "depth": 0.02, "reversed": False},
            },
            {
                "name": "Fillet1",
                "type": "Fillet",
                "fillet": {
                    "radius": 0.002,
                    "keep_features": False,
                    "edges": [{"mid": [0.015, 0.0, 0.02], "kind": "circle", "length": 0.094248}],
                },
            },
            {
                "name": "Chamfer1",
                "type": "Chamfer",
                "chamfer": {
                    "chamfer_type": "distance_angle",
                    "distance": 0.001,
                    "angle": 0.785398,
                    "keep_features": True,
                    "edges": [{"mid": [0.015, 0.0, 0.0], "kind": "circle", "length": 0.094248}],
                },
            },
            {
                "name": "ConstRefSketch",
                "type": "ProfileFeature",
                "sketch": {
                    "counts": {"line": 1},
                    "segments": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0, "construction": True}],
                },
            },
        ]
    }
    sk_detail = {
        "plane": {
            "ref": "Front Plane",
            "offset": 0.0,
            "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
        },
        "sketch": {"segments": [{"kind": "arc/circle", "cx": 0.0, "cy": 0.0, "radius": 0.015}]},
    }
    ir_res = thin_ir_mapper.build_auto_ir(features, lambda _nm: sk_detail, server._ir_validation_errors)
    art = {
        "identity": {"source_path": str(td / "bushing_auto.SLDPRT"), "source_hash": "sha256:abc"},
        "recipe": {
            "geometry": {"bodies": 1, "faces": 5, "edges": 4, "vertices": 0, "bbox_method": "extreme_point_tight"},
            "bbox": {"min_x": -0.015, "min_y": -0.015, "min_z": 0.0, "max_x": 0.015, "max_y": 0.015, "max_z": 0.02},
            "mass_properties": {"volume": 1.38e-5, "surface_area": 0.003},
        },
        "ir": ir_res,
    }
    art_path = td / "bushing_auto.SLDPRT.analysis.json"
    art_path.write_text(json.dumps(art, ensure_ascii=False, indent=2), encoding="utf-8")
    return art_path, art


class TestV0367FeedbackFixes(unittest.TestCase):
    def test_auto_ir_keep_features_exports_and_direct_cli_works(self):
        with tempfile.TemporaryDirectory() as td_str:
            td = pathlib.Path(td_str)
            art_path, art = _make_auto_ir_fillet_artifact(td)
            raw_nodes = art["ir"]["graph"]["nodes"]
            self.assertIs(raw_nodes[2].get("keep_features"), False)
            self.assertIs(raw_nodes[3].get("keep_features"), True)
            self.assertIn("ignored_sketches", art["ir"]["graph"])

            pkg_dir = td / "pkg"
            # Direct script invocation (NOT `-m`) must NOT fail with relative ImportError.
            script = str(REPO / "adapters" / "claude" / "crosscad_package.py")
            p_exp = subprocess.run(
                [sys.executable, script, "--out", str(pkg_dir), "--part-artifact", str(art_path),
                 "--profile", "1.4", "--strict-profile", "--allow-partial"],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p_exp.returncode, 0, f"stdout={p_exp.stdout}\nstderr={p_exp.stderr}")
            exp_obj = json.loads(p_exp.stdout)
            self.assertEqual(exp_obj["status"], "EXPORTED", exp_obj)
            self.assertEqual(exp_obj["parts_count"], 1)

            exported_ir = json.loads((pkg_dir / "parts" / "bushing_auto.ir.json").read_text(encoding="utf-8"))
            self.assertNotIn("keep_features", exported_ir["nodes"][2])
            self.assertNotIn("keep_features", exported_ir["nodes"][3])
            self.assertIs(exported_ir["nodes"][2]["extensions"]["solidworks"]["keep_features"], False)
            self.assertIs(exported_ir["nodes"][3]["extensions"]["solidworks"]["keep_features"], True)
            self.assertIn("solidworks", exported_ir["extensions_used"])

            p_ver = subprocess.run(
                [sys.executable, script, "--out", str(pkg_dir), "--verify",
                 "--profile", "1.4", "--strict-export", "--strict-intent", "--strict-fields", "--check-dof"],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(p_ver.returncode, 0, f"stdout={p_ver.stdout}\nstderr={p_ver.stderr}")
            self.assertIn("VERIFY OK", p_ver.stdout)

            # Verify --profile is actually forwarded by main() to verify_crosscad_package (not silently ignored).
            with patch.object(crosscad_package, "verify_crosscad_package", return_value=[]) as mock_ver:
                rc = crosscad_package.main([
                    "--out", str(pkg_dir), "--verify",
                    "--profile", "1.2", "--strict-export", "--strict-fields",
                ])
            self.assertEqual(rc, 0)
            mock_ver.assert_called_once_with(
                str(pkg_dir),
                profile="1.2",
                strict_export=True,
                strict_intent=False,
                strict_fields=True,
                check_dof=False,
            )

    def test_empty_export_writes_no_invalid_manifest_and_syncs_errors(self):
        bad_ir = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "mystery_vendor_key": 123,
            "nodes": [{"id": "b1", "type": "box", "width": 0.01, "depth": 0.01, "height": 0.01}],
        }
        with tempfile.TemporaryDirectory() as td_str:
            td = pathlib.Path(td_str)
            res = crosscad_package.export_crosscad_package(
                str(td),
                parts=[{"source_name": "bad.SLDPRT", "part_key": "bad", "ir": bad_ir}],
                profile="1.4",
                strict_profile=True,
                allow_partial=True,
            )
            self.assertEqual(res["status"], "EMPTY_EXPORT", res)
            self.assertFalse((td / "manifest.json").exists())
            self.assertFalse((td / "hashes.json").exists())
            compat = json.loads((td / "compatibility.json").read_text(encoding="utf-8"))
            self.assertEqual(compat["parts"]["bad"]["status"], "SKIPPED_INVALID")
            self.assertTrue(len(compat["gaps"]) >= 1, compat)

    def test_verify_crosscad_package_fails_closed_when_crosscad_ir_missing(self):
        with tempfile.TemporaryDirectory() as td_str:
            td = pathlib.Path(td_str)
            art_path, _ = _make_auto_ir_fillet_artifact(td)
            pkg = td / "pkg"
            res = crosscad_package.export_crosscad_package(
                str(pkg),
                parts=[{"artifact_path": str(art_path)}],
                profile="1.4",
                strict_profile=True,
            )
            self.assertEqual(res["status"], "EXPORTED", res)
            with patch.dict(sys.modules, {"crosscad_ir": None}):
                errs = crosscad_package.verify_crosscad_package(
                    str(pkg), strict_export=True, strict_fields=True,
                )
            self.assertTrue(any("CROSSCAD_IR_MISSING" in e for e in errs), errs)

    def test_assembly_auto_ir_defaults_coincident_concentric_alignment_closest(self):
        comps = {
            "components": [
                {"name": "p1-1", "path": r"C:\tmp\p1.SLDPRT", "fixed": True, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                {"name": "p2-1", "path": r"C:\tmp\p2.SLDPRT", "fixed": False, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0, 0, 1]},
            ]
        }
        mates = {
            "mates": [
                {
                    "name": "Coinc1",
                    "type": "coincident",
                    "alignment": "anti_aligned",
                    "entities": [
                        {"component": "p1-1", "kind": "plane", "params": [0.01, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0]},
                        {"component": "p2-1", "kind": "plane", "params": [0.09, 0.0, 0.0, -1.0, 0.0, 0.0, 0.0, 0.0]},
                    ],
                },
                {
                    "name": "Conc1",
                    "type": "concentric",
                    "alignment": "aligned",
                    "entities": [
                        {"component": "p1-1", "kind": "cylinder", "params": [0.01, 0.01, 0.0, 0.0, 0.0, 1.0, 0.005, 0.0]},
                        {"component": "p2-1", "kind": "cylinder", "params": [0.11, 0.01, 0.0, 0.0, 0.0, 1.0, 0.005, 0.0]},
                    ],
                },
                {
                    "name": "Dist1",
                    "type": "distance",
                    "alignment": "anti_aligned",
                    "value": 0.02,
                    "entities": [
                        {"component": "p1-1", "kind": "plane", "params": [0.01, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0]},
                        {"component": "p2-1", "kind": "plane", "params": [0.09, 0.0, 0.0, -1.0, 0.0, 0.0, 0.0, 0.0]},
                    ],
                },
            ]
        }
        ir_block = server._build_assembly_ir_from_recipe(comps, mates, [])
        self.assertIsNotNone(ir_block)
        m_nodes = {n["id"]: n for n in ir_block["graph"]["nodes"] if n.get("type") == "mate"}
        self.assertEqual(m_nodes["m1"]["alignment"], "closest")
        self.assertEqual(m_nodes["m2"]["alignment"], "closest")
        self.assertEqual(m_nodes["m3"]["alignment"], "anti_aligned")

    def test_pose_check_reports_full_mismatch_count(self):
        nodes = [
            {"id": f"c{i}", "type": "component", "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1.0]}
            for i in range(8)
        ]
        cmap = {f"c{i}": f"p-{i}" for i in range(8)}
        actual = [
            {"name": f"p-{i}", "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.05, 0.0, 0.0, 1.0]}
            for i in range(8)
        ]
        chk = server._compute_assembly_pose_check({"nodes": nodes}, cmap, actual)
        self.assertEqual(chk["status"], "mismatched")
        self.assertEqual(chk["mismatch_count"], 8)
        self.assertEqual(len(chk["mismatches"]), 8)

    def test_csharp_guards_for_pattern_zero_instances_and_assembly_diagnostics(self):
        feat_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Features.cs"
        ).read_text(encoding="utf-8")
        aw_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.AssemblyWrite.cs"
        ).read_text(encoding="utf-8")
        asm_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Assembly.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("PATTERN_NO_INSTANCES", feat_src)
        self.assertIn("prePatternSummary", feat_src)
        self.assertIn("POSE_REVERTED_BY_SOLVER", aw_src)
        self.assertIn("transforms_json", aw_src)
        self.assertIn("components_json", aw_src)
        self.assertIn("ReadAssemblyFeatures", asm_src)
        self.assertIn("IBeltChainFeatureData", asm_src)
        self.assertIn('mj["flipped"]', asm_src)
        self.assertIn('mj["mate_group"]', asm_src)


if __name__ == "__main__":
    unittest.main()
