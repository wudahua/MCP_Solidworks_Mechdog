"""Unit tests for the 4 incremental capabilities absorbed from PR #4 (by @118119019 / xiechangbin):
1. creo-analysis/1 envelope & crosscad-package/1 manifest unpackers + source.doc_key closure
2. Layer 1 frozen sketch constraint & dimension bypass
3. region_anchors rotated-frame transform + point_2d / excluded_regions aliases
4. var_fillet Layer 1 control_points / canonical_endpoint_order with zero double-flip
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
for p in (str(REPO_ROOT), str(REPO_ROOT / "adapters" / "claude"), str(REPO_ROOT / "compiler" / "solidworks")):
    if p not in sys.path:
        sys.path.insert(0, p)

from adapters.claude import server  # noqa: E402
from pycompiler import compiler, ir_schema, lowering  # noqa: E402

IDENT_FRAME = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
ROT90_FRAME = {"origin": [0.0, 0.0, 0.0], "xdir": [0.0, 1.0, 0.0], "ydir": [-1.0, 0.0, 0.0]}


class _ScriptedPort:
    def __init__(self, measured_frame=None):
        self.calls = []
        self._sv = 0
        self._measured_frame = measured_frame or IDENT_FRAME

    def get_state(self):
        return self._sv

    def execute(self, tool, params, sv):
        self._sv += 1
        self.calls.append((tool, dict(params)))
        resp = {
            "status": "COMPLETED",
            "stateVersion": self._sv,
            "cadState": {"activeDocument": "Part1", "features": [f"Feat{self._sv}"]},
        }
        if tool == "create_sketch":
            resp["result_geometry"] = {"frame": self._measured_frame}
        return resp


class TestPR4CrossCadConsumer(unittest.TestCase):
    def test_creo_analysis_envelope_integrity_closure_and_cycle(self):
        part_ir = {
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.04, "depth": 0.03, "height": 0.01},
            ],
        }
        asm_ir = {
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "c1",
                    "type": "component",
                    "source": {"doc_key": "part_a"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                    "fixed": True,
                }
            ],
        }
        payload = {
            "root": "asm_root",
            "documents": {
                "part_a": {"ir": {"graph": part_ir}},
                "asm_root": {"ir": {"graph": asm_ir}},
            },
        }
        canon = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(canon).hexdigest()
        env = {"schema_version": "creo-analysis/1", "payload": payload, "integrity": {"payload_sha256": digest}}
        root_g, reg, meta, err = server._unpack_creo_analysis_envelope(env)
        self.assertEqual(err, "")
        self.assertEqual(meta["closure"], ["part_a", "asm_root"])
        self.assertEqual(server._validate_doc_closure(root_g, reg, meta), [])

        # Tampered digest fails closed
        bad_env = dict(env, integrity={"payload_sha256": "0" * 64})
        _, _, _, bad_err = server._unpack_creo_analysis_envelope(bad_env)
        self.assertIn("ENVELOPE_INTEGRITY_FAILED", bad_err)

        # Cycle detected cleanly
        cyc_payload = {
            "root": "a",
            "documents": {
                "a": {"ir": {"graph": {"nodes": [{"id": "c1", "type": "component", "source": {"doc_key": "b"}, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]}]}}},
                "b": {"ir": {"graph": {"nodes": [{"id": "c2", "type": "component", "source": {"doc_key": "a"}, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]}]}}},
            },
        }
        _, _, _, cyc_err = server._unpack_creo_analysis_envelope({"schema_version": "creo-analysis/1", "payload": cyc_payload})
        self.assertIn("DOC_KEY_CYCLE", cyc_err)

    def test_crosscad_package_manifest_crlf_and_traversal_guard(self):
        ir_obj = {
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [{"id": "b1", "type": "box", "width": 0.02, "depth": 0.02, "height": 0.01}],
        }
        lf_bytes = (json.dumps(ir_obj, indent=2) + "\n").encode("utf-8")
        lf_sha = hashlib.sha256(lf_bytes).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            ir_path = os.path.join(td, "model.ir.json")
            with open(ir_path, "wb") as fh:
                fh.write(lf_bytes.replace(b"\n", b"\r\n"))
            man = {
                "package_schema": "crosscad-package/1",
                "ir_file": "model.ir.json",
                "parts": [{"part_key": "p1", "ir_path": "model.ir.json", "sha256": lf_sha}],
            }
            man_path = os.path.join(td, "manifest.json")
            with open(man_path, "w", encoding="utf-8") as fh:
                json.dump(man, fh)
            root_g, reg, meta, err = server._unpack_crosscad_package_manifest(man, man_path)
            self.assertEqual(err, "")
            self.assertEqual(meta["docs"], 1)
            self.assertIn("p1", reg)
            self.assertEqual(len(root_g["nodes"]), 1)

            bad_man = {"package_schema": "crosscad-package/1", "ir_file": "../escape.json"}
            _, _, _, trav_err = server._unpack_crosscad_package_manifest(bad_man, man_path)
            self.assertIn("path traversal rejected", trav_err)

    def test_layer1_frozen_sketch_bypasses_constraints_and_dimensions(self):
        graph = {
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "frame": ROT90_FRAME,
                    "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.04, "height": 0.02}],
                    "constraints": [{"type": "horizontal", "entities": [0]}],
                    "dimensions": [{"type": "radius", "value": 0.01, "entity": 0}],
                },
            ],
        }
        port = _ScriptedPort(measured_frame=IDENT_FRAME)
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.to_dict())
        tools = [t for t, _ in port.calls]
        self.assertNotIn("add_sketch_constraint", tools)
        self.assertNotIn("add_dimension", tools)
        self.assertTrue(any("FROZEN_SKETCH_CONSTRAINTS_BYPASSED" in w for w in res.warnings))

    def test_region_anchors_point2d_excluded_regions_and_frame_transform(self):
        graph = {
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "frame": ROT90_FRAME,
                    "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.08, "height": 0.06}],
                },
                {
                    "id": "ex1",
                    "type": "extrude",
                    "sketch": "sk1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                    "region_anchors": [
                        {
                            "point_2d": [0.01, 0.0],
                            "excluded_regions": [{"point_2d": [0.0, 0.02]}],
                        }
                    ],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        port = _ScriptedPort(measured_frame=IDENT_FRAME)
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.to_dict())
        ext_calls = [p for t, p in port.calls if t == "extrude_feature"]
        self.assertEqual(len(ext_calls), 1)
        ra = json.loads(ext_calls[0]["region_indices"])[0]
        # ROT90_FRAME xdir=[0,1,0], ydir=[-1,0,0]: [0.01, 0] -> [0, 0.01]; [0, 0.02] -> [-0.02, 0]
        self.assertEqual(ra["source_interior_point"], [0.01, 0.0])
        self.assertAlmostEqual(ra["interior_point"][0], 0.0, places=9)
        self.assertAlmostEqual(ra["interior_point"][1], 0.01, places=9)
        self.assertEqual(ra["source_exclude_points"], [[0.0, 0.02]])
        self.assertAlmostEqual(ra["exclude_points"][0][0], -0.02, places=9)
        self.assertAlmostEqual(ra["exclude_points"][0][1], 0.0, places=9)

    def test_var_fillet_lowering_emits_control_points_without_double_flip(self):
        cps = [
            {"ratio": 0.0, "radius": 0.001},
            {"ratio": 0.5, "radius": 0.0025},
            {"ratio": 1.0, "radius": 0.003},
        ]
        op = lowering.lower_var_fillet({
            "edge_indices": [4],
            "control_points": cps,
            "_reverse_radii": True,  # ignored by C# because control_points is authoritative
        })[0]
        self.assertTrue(op.params["canonical_endpoint_order"])
        emitted_cps = json.loads(op.params["control_points"])
        self.assertEqual(emitted_cps, cps)
        self.assertEqual(json.loads(op.params["radii"]), [0.003, 0.0025, 0.001])

        op_se = lowering.lower_var_fillet({
            "edge_indices": [2],
            "start_radius": 0.001,
            "end_radius": 0.004,
            "_reverse_radii": True,
        })[0]
        self.assertTrue(op_se.params["canonical_endpoint_order"])
        self.assertEqual(
            json.loads(op_se.params["control_points"]),
            [{"ratio": 0.0, "radius": 0.001}, {"ratio": 1.0, "radius": 0.004}],
        )

    def test_csharp_pr4_source_contracts(self):
        feat_cs = (REPO_ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Features.cs").read_text(encoding="utf-8")
        surf_cs = (REPO_ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Surface.cs").read_text(encoding="utf-8")
        self.assertIn("CircleParams", feat_cs)
        self.assertIn("excluded_regions", feat_cs)
        self.assertIn("IVariableFilletFeatureData2", surf_cs)
        self.assertIn("canonical_endpoint_order", surf_cs)
        self.assertIn("SetControlPointRadiusAtIndex", surf_cs)

    def test_mechdog_artifact_dir_and_legacy_solidpilot_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            cad_file = os.path.join(td, "sample.SLDPRT")
            legacy_dir = os.path.join(td, ".solidpilot")
            primary_dir = os.path.join(td, ".mechdog")
            os.makedirs(legacy_dir, exist_ok=True)
            legacy_art = os.path.join(legacy_dir, "sample.SLDPRT.analysis.json")
            with open(legacy_art, "w", encoding="utf-8") as fh:
                fh.write("{}")

            # Only legacy exists -> read fallback returns legacy path
            self.assertEqual(server._find_existing_artifact(cad_file), legacy_art)

            # Once .mechdog exists -> primary .mechdog path wins
            os.makedirs(primary_dir, exist_ok=True)
            primary_art = os.path.join(primary_dir, "sample.SLDPRT.analysis.json")
            with open(primary_art, "w", encoding="utf-8") as fh:
                fh.write("{}")
            self.assertEqual(server._find_existing_artifact(cad_file), primary_art)
            self.assertEqual(server._artifact_dir_for(td), primary_dir)


if __name__ == "__main__":
    unittest.main()
