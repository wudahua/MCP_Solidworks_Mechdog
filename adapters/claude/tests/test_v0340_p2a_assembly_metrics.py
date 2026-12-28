"""v0.34.0 unit tests for P2-A assembly_metrics and sw_multi_mate_bracket_assembly fixture."""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import crosscad_ir as cx  # noqa: E402
import evaluate_crosscad_rebuild as ecr  # noqa: E402
from crosscad_ir.evidence import sha256_file  # noqa: E402

FIXTURE_DIR = REPO_ROOT / "adapters" / "claude" / "tests" / "fixtures" / "sw_multi_mate_bracket_assembly"


class TestP2AAssemblyMetrics(unittest.TestCase):
    def test_component_pose_errors_exact_and_rotated(self) -> None:
        ir_graph = {
            "nodes": [
                {
                    "id": "base_1",
                    "type": "component",
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1],
                    "rotation_order": "row_major",
                },
                {
                    "id": "arm_1",
                    "type": "component",
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.01, 0.0, 0.02, 1],
                    "rotation_order": "row_major",
                },
                {
                    "id": "lock_1",
                    "type": "mate",
                    "mate_type": "lock",
                    "sides": [{"component": "base_1", "kind": "component"}],
                },
            ]
        }
        # arm_1 shifted by +0.003m in X and rotated +90 deg around Z
        comps_payload = {
            "rotation_order": "row_major",
            "components": [
                {
                    "name": "base-1",
                    "fixed": True,
                    "suppression_state": "resolved",
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1],
                },
                {
                    "name": "arm-1",
                    "fixed": False,
                    "suppression_state": "resolved",
                    "transform": [0, -1, 0, 1, 0, 0, 0, 0, 1, 0.013, 0.0, 0.02, 1],
                },
            ],
        }
        res = ecr.compute_component_pose_errors(
            ir_graph, comps_payload, node_features={"base_1": "base-1", "arm_1": "arm-1"}
        )
        self.assertEqual(res["matched_count"], 2)
        self.assertEqual(res["expected_count"], 2)
        self.assertTrue(res["entries"][0]["fixed_expected"])
        self.assertTrue(res["entries"][0]["fixed_actual"])
        self.assertEqual(res["entries"][0]["translation_error_m"], 0.0)
        self.assertEqual(res["entries"][0]["rotation_error_deg"], 0.0)
        self.assertAlmostEqual(res["entries"][1]["translation_error_m"], 0.003, places=9)
        self.assertAlmostEqual(res["entries"][1]["rotation_error_deg"], 90.0, places=6)
        self.assertAlmostEqual(res["max_translation_error_m"], 0.003, places=9)
        self.assertAlmostEqual(res["max_rotation_error_deg"], 90.0, places=6)

    def test_parse_transform_column_major_transpose(self) -> None:
        # 90 deg around Z in column-major order
        xf_col = [0, 1, 0, -1, 0, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1]
        r_mat, t_vec = ecr._parse_transform(xf_col, rotation_order="column_major")
        self.assertEqual(t_vec, [0.0, 0.0, 0.0])
        self.assertAlmostEqual(r_mat[0][1], -1.0, places=9)
        self.assertAlmostEqual(r_mat[1][0], 1.0, places=9)

    def test_constraint_summary_counts_solved_failed_gaps(self) -> None:
        ir_graph = {
            "nodes": [
                {"id": "m1", "type": "mate", "mate_type": "lock"},
                {"id": "m2", "type": "mate", "mate_type": "concentric"},
                {"id": "m3", "type": "mate", "mate_type": "distance"},
                {"id": "m4", "type": "mate", "mate_type": "angle"},
            ]
        }
        node_log = [
            {"id": "m1", "status": "COMPLETED"},
            {"id": "m2", "status": "COMPLETED_RECONCILED"},
            {"id": "m3", "status": "FAILED", "error": "OVER_CONSTRAINED"},
            {"id": "m4", "status": "SKIPPED", "note": "GAP"},
        ]
        mates_payload = {
            "mates": [
                {"name": "Concentric1", "mate_type": "concentric", "suppressed": False},
                {"name": "Distance1", "mate_type": "distance", "error": "broken"},
            ]
        }
        csum = ecr.compute_constraint_summary(ir_graph, node_log, mates_payload=mates_payload)
        self.assertEqual(csum["target_total"], 4)
        self.assertEqual(csum["solved"], 2)
        self.assertEqual(csum["failed"], 1)
        self.assertEqual(len(csum["gaps"]), 2)
        self.assertEqual(csum["by_type"]["concentric"], 1)
        self.assertEqual(csum["live_mate_count"], 2)
        self.assertEqual(len(csum["live_errors"]), 1)

    def test_part_sha256_map_lf_normalization_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "parts").mkdir()
            p = root / "parts" / "a.ir.json"
            p.write_bytes(b'{\r\n  "a": 1\r\n}\r\n')
            expected = sha256_file(p)
            manifest_ok = {"parts": [{"path": "parts/a.ir.json", "sha256": expected}]}
            r_ok = ecr.compute_part_sha256_map(root, manifest=manifest_ok)
            self.assertTrue(r_ok["verified"])
            self.assertEqual(r_ok["part_sha256_map"]["parts/a.ir.json"], expected)

            manifest_bad = {"parts": [{"path": "parts/a.ir.json", "sha256": "0" * 64}]}
            r_bad = ecr.compute_part_sha256_map(root, manifest=manifest_bad)
            self.assertFalse(r_bad["verified"])
            self.assertEqual(len(r_bad["mismatches"]), 1)

    def test_multi_mate_bracket_fixture_validates_and_matches_hashes(self) -> None:
        manifest_path = FIXTURE_DIR / "manifest.json"
        self.assertTrue(manifest_path.is_file(), "manifest.json missing")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["package_schema"], "crosscad-package/1")
        self.assertEqual(manifest["kind"], "assembly")
        self.assertEqual(manifest["component_count"], 3)
        self.assertEqual(manifest["mate_count"], 7)

        self.assertEqual(manifest["entry_sha256"], sha256_file(FIXTURE_DIR / manifest["entry"]))
        bl_path = FIXTURE_DIR / manifest["baseline_file"]
        self.assertEqual(manifest["baseline_sha256"], sha256_file(bl_path))

        psha = ecr.compute_part_sha256_map(FIXTURE_DIR, manifest=manifest)
        self.assertTrue(psha["verified"], msg=psha["mismatches"])

        for rel in (
            "assemblies/multi_mate_bracket.ir.json",
            "parts/base_plate.ir.json",
            "parts/spacer_block.ir.json",
            "parts/stop_block.ir.json",
        ):
            doc = json.loads((FIXTURE_DIR / rel).read_text(encoding="utf-8"))
            rep = cx.validate(doc)
            self.assertTrue(rep.ok, msg=f"{rel}: {rep.errors}")
            self.assertEqual(rep.gaps, [])

        # Confirm analytic volume matches baseline.json to < 1e-6 relative
        bl = json.loads(bl_path.read_text(encoding="utf-8"))
        v_base = 0.10 * 0.06 * 0.015 - math.pi * (0.006**2) * 0.015 - math.pi * (0.004**2) * 0.015
        v_spacer = 0.04 * 0.03 * 0.02 - math.pi * (0.006**2) * 0.02
        v_stop = 0.02 * 0.02 * 0.02 - math.pi * (0.004**2) * 0.02
        v_ana = v_base + v_spacer + v_stop
        self.assertLess(abs(float(bl["volume_m3"]) - v_ana) / v_ana, 1e-6)

    def test_pr38_crosscad_evidence_assembly_metrics_schema_alignment(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("crosscad_evidence", SCRIPTS_DIR / "crosscad_evidence.py")
        assert spec and spec.loader
        ev_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ev_mod)

        ir_graph = {
            "nodes": [
                {
                    "id": "base_1",
                    "type": "component",
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1],
                    "rotation_order": "row_major",
                },
                {
                    "id": "arm_1",
                    "type": "component",
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.01, 0.0, 0.02, 1],
                    "rotation_order": "row_major",
                },
                {"id": "m1", "type": "mate", "mate_type": "lock"},
                {"id": "m2", "type": "mate", "mate_type": "concentric"},
                {"id": "m3", "type": "mate", "mate_type": "distance"},
                {"id": "m4", "type": "mate", "mate_type": "angle"},
            ]
        }
        comps_payload = {
            "rotation_order": "row_major",
            "components": [
                {"name": "base-1", "fixed": True, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1]},
                {"name": "arm-1", "fixed": False, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.01, 0.0, 0.02, 1]},
            ],
        }
        node_log = [
            {"id": "m1", "status": "COMPLETED"},
            {"id": "m2", "status": "COMPLETED_RECONCILED"},
            {"id": "m3", "status": "FAILED", "error": "OVER_CONSTRAINED"},
            {"id": "m4", "status": "SKIPPED", "note": "GAP"},
        ]
        manifest = json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))
        raw_am = ecr.build_assembly_metrics(
            FIXTURE_DIR,
            ir_graph,
            node_log,
            comps_payload,
            node_features={"base_1": "base-1", "arm_1": "arm-1"},
            manifest=manifest,
        )
        am = ecr.to_crosscad_evidence_assembly_metrics(raw_am)
        self.assertEqual(set(am.keys()), {"component_pose_errors", "constraint_summary", "part_sha256_map"})
        # Component pose entries match PR #38 schema & no duplicates
        seen = set()
        for entry in am["component_pose_errors"]:
            self.assertEqual(
                set(entry.keys()),
                {"component", "translation_abs_m", "rotation_deg", "expected_origin_m", "actual_origin_m"},
            )
            self.assertNotIn(entry["component"], seen)
            seen.add(entry["component"])
            self.assertEqual(entry["translation_abs_m"], 0.0)
            self.assertEqual(entry["rotation_deg"], 0.0)
        # Constraint summary invariants match PR #38 _verify_assembly_metrics
        cs = am["constraint_summary"]
        self.assertEqual(
            set(cs.keys()),
            {"total", "solved", "failed", "gapped", "failed_ids", "gap_ids", "mate_types"},
        )
        self.assertEqual(cs["total"], 4)
        self.assertEqual(cs["solved"], 2)
        self.assertEqual(cs["failed"], 1)
        self.assertEqual(cs["gapped"], 1)
        self.assertEqual(cs["failed_ids"], ["m3"])
        self.assertEqual(cs["gap_ids"], ["m4"])
        self.assertLessEqual(cs["solved"] + cs["failed"] + cs["gapped"], cs["total"])
        self.assertEqual(cs["mate_types"], ["angle", "concentric", "distance", "lock"])
        # All part_sha256_map values are lowercase 64-hex
        self.assertGreaterEqual(len(am["part_sha256_map"]), 3)
        for digest in am["part_sha256_map"].values():
            self.assertRegex(digest, r"^[0-9a-f]{64}$")

        # Verify build_evidence_payload forwards optional assembly_metrics
        ev = ev_mod.build_evidence_payload(
            repo_root=FIXTURE_DIR,
            fixture_rel="assemblies/multi_mate_bracket.ir.json",
            source_cad="solidworks",
            target_cad_version="SolidWorks 32.4.0",
            server_version="0.33.3",
            crosscad_ir_version="1.2.1",
            verify_mode="final_reload",
            cmp_result={"verdict": "PASS_CORE_STRICT", "metrics": {}},
            warnings=[],
            gaps=[],
            operator="unit-test",
            assembly_metrics=am,
        )
        self.assertEqual(ev["assembly_metrics"], am)

    def test_pr40_datum_plane_dir_inference_and_nested_child_id_mapping(self) -> None:
        compiler_dir = REPO_ROOT / "compiler" / "solidworks"
        if str(compiler_dir) not in sys.path:
            sys.path.insert(0, str(compiler_dir))
        from unittest import mock
        from pycompiler import compiler as comp_mod
        from pycompiler.ir_schema import normalize_crosscad_ir, validate

        asm_ir = {
            "schema_version": "crosscad-ir/1.2",
            "document_type": "assembly",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {"id": "base_1", "type": "component", "source": {"path": "parts/base.sldprt"}, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                {"id": "sub_1", "type": "component", "source": {"path": "assemblies/sub.sldasm"}, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0.01, 1]},
                {
                    "id": "m_yz", "type": "mate", "mate_type": "coincident",
                    "sides": [
                        {"component": "base_1", "kind": "datum_plane", "anchor": {"kind": "datum_plane", "near": [0, 0, 0], "dir": [1, 0, 0]}},
                        {"component": "sub_1/blk_1", "kind": "datum_plane", "anchor": {"kind": "datum_plane", "near": [0, 0, 0], "dir": [1, 0, 0]}},
                    ],
                },
                {
                    "id": "m_zx", "type": "mate", "mate_type": "coincident",
                    "sides": [
                        {"component": "base_1", "kind": "datum_plane", "anchor": {"kind": "datum_plane", "near": [0, 0, 0], "dir": [0, 1, 0]}},
                        {"component": "sub_1/blk_1", "kind": "datum_plane", "anchor": {"kind": "datum_plane", "near": [0, 0, 0], "dir": [0, 1, 0]}},
                    ],
                },
                {
                    "id": "m_xy", "type": "mate", "mate_type": "distance", "value": 0.01,
                    "sides": [
                        {"component": "base_1", "kind": "datum_plane", "anchor": {"kind": "datum_plane", "near": [0, 0, 0], "dir": [0, 0, 1]}},
                        {"component": "sub_1/blk_1", "kind": "datum_plane", "anchor": {"kind": "datum_plane", "near": [0, 0, 0], "dir": [0, 0, 1]}},
                    ],
                },
            ],
        }
        norm = normalize_crosscad_ir(asm_ir)
        self.assertEqual(norm["nodes"][2]["sides"][0]["anchor"]["datum"], "right")
        self.assertEqual(norm["nodes"][3]["sides"][0]["anchor"]["datum"], "top")
        self.assertEqual(norm["nodes"][4]["sides"][0]["anchor"]["datum"], "front")
        self.assertEqual(validate(asm_ir), [])

        # Confirm nested child IR node id translates to runtime Name2, while raw runtime names pass through unchanged.
        seen_comps = []

        def _fake_resolve(_port, _sv, comp_name, _anc, **_kw):
            seen_comps.append(comp_name)
            return "datum_plane", 0

        with mock.patch.object(comp_mod, "resolve_component_entity_by_anchor", side_effect=_fake_resolve):
            comp_mod._plan_node(
                None,
                norm["nodes"][2],
                0,
                {"base_1": "base-1", "sub_1": "sub_1_abc-1"},
                nested_child_features={"sub_1": {"blk_1": "sub_block_xyz-1"}},
            )
            comp_mod._plan_node(
                None,
                {
                    "id": "m_raw", "type": "mate", "mate_type": "coincident",
                    "sides": [
                        {"component": "base_1", "kind": "datum_plane", "anchor": {"kind": "datum_plane", "datum": "front"}},
                        {"component": "sub_1/PCB_txt-1", "kind": "datum_plane", "anchor": {"kind": "datum_plane", "datum": "front"}},
                    ],
                },
                0,
                {"base_1": "base-1", "sub_1": "sub_1_abc-1"},
                nested_child_features={"sub_1": {"blk_1": "sub_block_xyz-1"}},
            )
        self.assertEqual(
            seen_comps,
            ["base-1", "sub_1_abc-1/sub_block_xyz-1", "base-1", "sub_1_abc-1/PCB_txt-1"],
        )


if __name__ == "__main__":
    unittest.main()
