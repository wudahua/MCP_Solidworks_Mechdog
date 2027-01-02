"""Phase 9 / CrossCAD-IR v1.4.6 tests: official crosscad-package/1 Schema compliance,
package verify (--strict-export/--strict-intent/--strict-fields/--check-dof), gap sync,
and offline 6-DOF assembly dof-audit."""
from __future__ import annotations

import inspect
import json
import pathlib
import re
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
ADAPTER_DIR = REPO / "adapters" / "claude"
COMPILER_DIR = REPO / "compiler" / "solidworks"
for p in (str(REPO), str(ADAPTER_DIR), str(COMPILER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import crosscad_ir  # noqa: E402
from adapters.claude import crosscad_package  # noqa: E402
from pycompiler import compiler  # noqa: E402


def _part_baseline(vol: float, mn: list[float], mx: list[float]) -> dict:
    return {
        "volume_m3": vol,
        "tight_bbox_m": {
            "min": mn,
            "max": mx,
            "basis": "solidworks_GetExtremePoint_tight",
        },
        "mass_properties": {
            "volume_m3": vol,
        },
    }


def _plate_ir() -> dict:
    return {
        "schema_version": "crosscad-ir/1.4",
        "units": "meters",
        "extrude_direction_basis": "sketch_frame",
        "nodes": [
            {
                "id": "sk1",
                "type": "sketch",
                "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [
                    {"kind": "line", "x1": -0.02, "y1": -0.02, "x2": 0.02, "y2": -0.02},
                    {"kind": "line", "x1": 0.02, "y1": -0.02, "x2": 0.02, "y2": 0.02},
                    {"kind": "line", "x1": 0.02, "y1": 0.02, "x2": -0.02, "y2": 0.02},
                    {"kind": "line", "x1": -0.02, "y1": 0.02, "x2": -0.02, "y2": -0.02},
                ],
            },
            {
                "id": "ext1",
                "type": "extrude",
                "sketch": "sk1",
                "operation": "boss",
                "end": "blind",
                "depth": 0.01,
                "reversed": False,
            },
        ],
    }


def _pin_ir() -> dict:
    return {
        "schema_version": "crosscad-ir/1.4",
        "units": "meters",
        "extrude_direction_basis": "sketch_frame",
        "nodes": [
            {
                "id": "sk1",
                "type": "sketch",
                "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
            },
            {
                "id": "ext1",
                "type": "extrude",
                "sketch": "sk1",
                "operation": "boss",
                "end": "blind",
                "depth": 0.03,
                "reversed": False,
            },
        ],
    }


class TestV0366V146PackageVerifyAndDofAudit(unittest.TestCase):
    def test_v146_locked_and_apis_present(self):
        self.assertEqual(crosscad_ir.__version__, "1.4.6")
        self.assertTrue(callable(getattr(crosscad_ir, "verify_package", None)))
        self.assertTrue(callable(getattr(crosscad_ir, "audit_assembly_dof", None)))
        req = (REPO / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("CrossCAD-IR.git@0cb6515bfc054290b5e79dcd9318bb594b6570cf", req)

    def test_single_part_package_passes_strict_verify_package(self):
        plate = _plate_ir()
        bl = _part_baseline(1.6e-5, [-0.02, -0.02, 0.0], [0.02, 0.02, 0.01])
        with tempfile.TemporaryDirectory() as td:
            res = crosscad_package.export_crosscad_package(
                td,
                parts=[{"source_name": "plate.SLDPRT", "part_key": "plate", "ir": plate, "baseline": bl}],
                profile="1.4",
                strict_profile=True,
                source_version="32.4.0",
            )
            self.assertEqual(res["status"], "EXPORTED")
            manifest = json.loads((pathlib.Path(td) / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["kind"], "part")
            self.assertEqual(manifest["ir_file"], "parts/plate.ir.json")
            self.assertEqual(manifest["node_count"], 2)
            self.assertNotIn("build_order", manifest)
            self.assertNotIn("ir_schema", manifest)
            self.assertEqual(set(manifest["parts"][0].keys()), {"path", "sha256", "baseline_path", "baseline_sha256"})

            rep = crosscad_ir.verify_package(td, strict_export=True, strict_intent=True, strict_fields=True)
            self.assertTrue(rep.ok, rep.to_dict())
            self.assertEqual(rep.errors, [])
            self.assertEqual(rep.warnings, [])
            self.assertEqual(
                crosscad_package.verify_crosscad_package(td, strict_export=True, strict_intent=True, strict_fields=True),
                [],
            )

    def test_two_part_assembly_passes_verify_package_and_dof_audit(self):
        plate = _plate_ir()
        pin = _pin_ir()
        bl_plate = _part_baseline(1.6e-5, [-0.02, -0.02, 0.0], [0.02, 0.02, 0.01])
        bl_pin = _part_baseline(2.356194e-6, [-0.005, -0.005, 0.0], [0.005, 0.005, 0.03])
        bl_asm = _part_baseline(1.8356194e-5, [-0.02, -0.02, 0.0], [0.02, 0.02, 0.04])
        asm_ir = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "document_type": "assembly",
            "nodes": [
                {
                    "id": "c_plate",
                    "type": "component",
                    "source": {"part_key": "plate", "path": "parts/plate.ir.json"},
                    "fixed": True,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1.0],
                },
                {
                    "id": "c_pin",
                    "type": "component",
                    "source": {"part_key": "pin", "path": "parts/pin.ir.json"},
                    "fixed": False,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.01, 1.0],
                },
                {
                    "id": "m_coinc",
                    "type": "mate",
                    "mate_type": "coincident",
                    "alignment": "anti_aligned",
                    "sides": [
                        {"component": "c_plate", "anchor": {"kind": "plane", "near": [0.01, 0.01, 0.01], "dir": [0.0, 0.0, 1.0]}},
                        {"component": "c_pin", "anchor": {"kind": "plane", "near": [0.003, 0.0, 0.0], "dir": [0.0, 0.0, -1.0]}},
                    ],
                },
                {
                    "id": "m_conc",
                    "type": "mate",
                    "mate_type": "concentric",
                    "sides": [
                        {"component": "c_plate", "anchor": {"kind": "cylinder", "near": [0.005, 0.0, 0.005], "dir": [0.0, 0.0, 1.0], "radius": 0.005}},
                        {"component": "c_pin", "anchor": {"kind": "cylinder", "near": [0.005, 0.0, 0.015], "dir": [0.0, 0.0, 1.0], "radius": 0.005}},
                    ],
                },
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            res = crosscad_package.export_crosscad_package(
                td,
                parts=[
                    {"source_name": "plate.SLDPRT", "part_key": "plate", "ir": plate, "baseline": bl_plate},
                    {"source_name": "pin.SLDPRT", "part_key": "pin", "ir": pin, "baseline": bl_pin},
                ],
                assemblies=[{"source_name": "pin_asm.SLDASM", "part_key": "pin_asm", "ir": asm_ir, "baseline": bl_asm}],
                profile="1.4",
                strict_profile=True,
                source_version="32.4.0",
            )
            self.assertEqual(res["status"], "EXPORTED", res)
            manifest = json.loads((pathlib.Path(td) / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["kind"], "assembly")
            self.assertEqual(manifest["entry"], "assemblies/pin_asm.ir.json")
            self.assertEqual(manifest["component_count"], 2)
            self.assertEqual(manifest["mate_count"], 2)
            self.assertEqual(set(manifest["assemblies"][0].keys()), {"path", "sha256"})

            rep = crosscad_ir.verify_package(
                td, strict_export=True, strict_intent=True, strict_fields=True, check_dof=True,
            )
            self.assertTrue(rep.ok, rep.to_dict())
            self.assertEqual(rep.errors, [])
            self.assertEqual(rep.warnings, [])
            self.assertEqual(
                crosscad_package.verify_crosscad_package(
                    td, strict_export=True, strict_intent=True, strict_fields=True, check_dof=True,
                ),
                [],
            )

            dof = crosscad_ir.audit_assembly_dof(td)
            self.assertTrue(dof.ok, dof.to_dict())
            self.assertEqual(dof.system_dof, 1, dof.to_dict())
            self.assertEqual(dof.isolated_axial_spin_dof, 1, dof.to_dict())
            self.assertEqual(dof.coupled_mechanism_dof, 0, dof.to_dict())
            self.assertEqual(dof.geometric_inconsistencies, [])
            self.assertEqual(dof.unresolved_mates, [])

            # Verify compiler._load_manifest_key_map handles schema-strict manifest (path without ir_path/part_key)
            kmap = compiler._load_manifest_key_map(td)
            self.assertEqual(kmap.get("plate"), "parts/plate.ir.json")
            self.assertEqual(kmap.get("pin"), "parts/pin.ir.json")
            self.assertEqual(kmap.get("pin_asm"), "assemblies/pin_asm.ir.json")

    def test_partial_export_keeps_manifest_and_compat_gaps_synced(self):
        plate = _plate_ir()
        plate["nodes"].append({"id": "sl1", "type": "split_line", "face_anchors": [{"near": [0.0, 0.0, 0.01]}], "tool": "sk1"})
        bl = _part_baseline(1.6e-5, [-0.02, -0.02, 0.0], [0.02, 0.02, 0.01])
        with tempfile.TemporaryDirectory() as td:
            res = crosscad_package.export_crosscad_package(
                td,
                parts=[{"source_name": "plate.SLDPRT", "part_key": "plate", "ir": plate, "baseline": bl}],
                profile="1.4",
                strict_profile=True,
                allow_partial=True,
            )
            self.assertEqual(res["status"], "EXPORTED")
            manifest = json.loads((pathlib.Path(td) / "manifest.json").read_text(encoding="utf-8"))
            compat = json.loads((pathlib.Path(td) / "compatibility.json").read_text(encoding="utf-8"))
            self.assertTrue(len(manifest["gaps"]) >= 1)
            self.assertEqual(manifest["gaps"], compat["gaps"])
            rep = crosscad_ir.verify_package(td, strict_export=True, strict_fields=True)
            self.assertTrue(rep.ok, rep.to_dict())
            self.assertFalse(any(w["code"] == "PACKAGE_GAPS_OUT_OF_SYNC" for w in rep.warnings), rep.warnings)

    def test_negative_undeclared_manifest_field_and_sha_tamper_rejected(self):
        plate = _plate_ir()
        bl = _part_baseline(1.6e-5, [-0.02, -0.02, 0.0], [0.02, 0.02, 0.01])
        with tempfile.TemporaryDirectory() as td:
            crosscad_package.export_crosscad_package(
                td,
                parts=[{"source_name": "plate.SLDPRT", "part_key": "plate", "ir": plate, "baseline": bl}],
                profile="1.4",
                strict_profile=True,
            )
            mpath = pathlib.Path(td) / "manifest.json"
            orig_manifest = json.loads(mpath.read_text(encoding="utf-8"))

            bad_field = dict(orig_manifest, undeclared_extra="oops")
            mpath.write_text(json.dumps(bad_field, indent=2) + "\n", encoding="utf-8")
            errs1 = crosscad_package.verify_crosscad_package(td)
            self.assertTrue(any("PACKAGE_MANIFEST_INVALID" in e for e in errs1), errs1)

            bad_sha = dict(orig_manifest, ir_sha256="0" * 64)
            mpath.write_text(json.dumps(bad_sha, indent=2) + "\n", encoding="utf-8")
            errs2 = crosscad_package.verify_crosscad_package(td)
            self.assertTrue(any("PACKAGE_SHA256_MISMATCH" in e for e in errs2), errs2)

    def test_forward_recipe_sketch_intent_guidance_and_example(self):
        from adapters.claude import server  # noqa: PLC0415
        from pycompiler import ir_schema, lowering  # noqa: PLC0415

        # Top-level API default stays 'frozen' for backward compatibility / replay safety.
        sig = inspect.signature(server.submit_feature_graph)
        self.assertEqual(sig.parameters["sketch_mode"].default, "frozen")

        # Docstring and tool-schemas.json document automatic apply_sketch_intent routing.
        self.assertIn("apply_sketch_intent", server.submit_feature_graph.__doc__ or "")
        schemas = json.loads((REPO / "execution" / "solidworks" / "contracts" / "tool-schemas.json").read_text(encoding="utf-8"))
        self.assertIn("apply_sketch_intent", schemas["submit_feature_graph"]["input"]["params"]["sketch_mode"])

        # Forward recipe explains all 3 tiers and embeds a valid minimal hybrid sketch example.
        fwd = server.get_recipe(section="forward")
        for tok in ("apply_sketch_intent", '"hybrid"', "fully_defined", "frozen"):
            self.assertIn(tok, fwd)
        m = re.search(r"```json\s*(\{.*?\})\s*```", fwd, re.S)
        self.assertIsNotNone(m, "forward recipe missing fenced json example")
        sk_node = json.loads(m.group(1))
        graph = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                sk_node,
                {
                    "id": "n2",
                    "type": "extrude",
                    "sketch": sk_node["id"],
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                    "reversed": False,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_sketch(sk_node)
        self.assertTrue(
            any(op.tool == "add_sketch_constraint" and op.params.get("constraint_type") == "apply_sketch_intent" for op in ops),
            ops,
        )
        vrep = crosscad_ir.verify_export(graph, profile="1.4", strict_intent=True, strict_fields=True)
        self.assertTrue(vrep["ok"], vrep)


if __name__ == "__main__":
    unittest.main()
