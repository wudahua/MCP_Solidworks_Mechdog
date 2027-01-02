"""SW-05 + SW-04 + L1 Adapter + SW-09 offline tests:
1. server_info()['crosscad'] capability declaration
2. crosscad_export.tighten_ir_to_profile (GAP, partial omit, frame derivation, topo conversion,
   fake zero anchor, v1.2 dialect rules, canonical_datum -> sketch_frame flip, self-check)
3. crosscad_package.export_crosscad_package(..., profile='1.2', strict_profile=True)
4. crosscad_adapter offline L1 evaluation + full CrossCAD-IR L1 conformance (when local repo exists)
5. scripts/crosscad_evidence.py analytic baselines & crosscad-evidence/1 verification roundtrip
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
for p in (REPO, REPO / "adapters" / "claude", REPO / "compiler" / "solidworks"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from adapters.claude import crosscad_adapter, crosscad_export, crosscad_package, server  # noqa: E402


def _load_evidence_module():
    spec = importlib.util.spec_from_file_location("crosscad_evidence", REPO / "scripts" / "crosscad_evidence.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestV0300CrossCadM2ExportAndEvidence(unittest.TestCase):
    def test_sw05_server_info_crosscad_block(self):
        info = json.loads(server.server_info())
        cc = info.get("crosscad")
        self.assertIsInstance(cc, dict)
        self.assertEqual(cc["profiles_supported"], ["1.4", "1.3", "1.2", "1.1", "1.0"])
        self.assertEqual(cc["export_default"], "1.2")
        self.assertEqual(cc["extensions_namespace"], "solidworks")
        self.assertEqual(cc["conformance_level"], "L1")
        import crosscad_ir as _cc_ir
        self.assertEqual(cc["package_version"], getattr(_cc_ir, "__version__", None))
        ver_parts = tuple(int(x) for x in cc["package_version"].split(".")[:3] if x.isdigit())
        self.assertGreaterEqual(ver_parts, (1, 2, 1))

    def test_sw04_tighten_ir_rules_and_self_check(self):
        # 1) Unsupported node -> GAP_UNSUPPORTED_NODE_V1 (or omitted with allow_partial=True)
        g_unsup = {
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.05, "depth": 0.04, "height": 0.02},
                {"id": "d1", "type": "dome", "face_indices": [0], "height": 0.005},
            ],
        }
        r_gap = crosscad_export.tighten_ir_to_profile(g_unsup, profile="1.2", allow_partial=False)
        self.assertFalse(r_gap["ok"])
        self.assertTrue(any(g["code"] == "GAP_UNSUPPORTED_NODE_V1" for g in r_gap["gaps"]))

        r_part = crosscad_export.tighten_ir_to_profile(g_unsup, profile="1.2", allow_partial=True)
        self.assertTrue(r_part["ok"], r_part)
        self.assertEqual(r_part["ir"]["schema_version"], "crosscad-ir/1.2")
        self.assertEqual(r_part["ir"]["extrude_direction_basis"], "sketch_frame")
        self.assertEqual(r_part["ir"]["nodes"][0]["ref"]["datum"], "top")
        self.assertIn("solidworks", r_part["ir"]["extensions_used"])
        self.assertEqual(len(r_part["ir"]["extensions"]["solidworks"]["omitted_features"]), 1)

        # 2) Missing frame derived from datum+offset; circle radius -> diameter; flipped extrude converted
        g_flip = {
            "units": "meters",
            "nodes": [
                {
                    "id": "SK-1", "type": "sketch", "ref": {"datum": "front"},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, -1, 0]},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "radius": 0.01}],
                },
                {
                    "id": "PAD-1", "type": "extrude", "sketch": "SK-1",
                    "operation": "boss", "end": "blind", "depth": 0.02, "reversed": False,
                },
                {
                    "id": "SK-2", "type": "sketch", "ref": {"datum": "top", "offset": 0.01},
                    "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.02, "height": 0.02}],
                },
            ],
        }
        r_flip = crosscad_export.tighten_ir_to_profile(g_flip, profile="1.2")
        self.assertTrue(r_flip["ok"], r_flip)
        n0, n1, n2 = r_flip["ir"]["nodes"]
        self.assertEqual(n0["id"], "sk_1")
        self.assertEqual(n1["sketch"], "sk_1")
        self.assertTrue(n1["reversed"])  # canonical_datum (-Z flipped) -> sketch_frame
        self.assertAlmostEqual(n0["profile"][0]["diameter"], 0.02)
        self.assertNotIn("radius", n0["profile"][0])
        self.assertEqual(n2["frame"]["origin"], [0.0, 0.01, 0.0])

        # 3) Missing frame without datum -> MISSING_SKETCH_FRAME
        g_nofr = {
            "units": "meters",
            "nodes": [{"id": "s1", "type": "sketch", "ref": {"face": {"near": [0.01, 0.02, 0.03]}},
                       "profile": [{"kind": "circle", "cx": 0, "cy": 0, "diameter": 0.01}]}],
        }
        self.assertTrue(any(g["code"] == "MISSING_SKETCH_FRAME" for g in crosscad_export.tighten_ir_to_profile(g_nofr)["gaps"]))

        # 4) Topology index resolved from artifact, or rejected with TOPOLOGY_INDEX_IN_EXCHANGE
        g_topo = {
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
                {"id": "f1", "type": "fillet", "radius": 0.002, "edge_indices": [3]},
            ],
        }
        self.assertTrue(any(g["code"] == "TOPOLOGY_INDEX_IN_EXCHANGE" for g in crosscad_export.tighten_ir_to_profile(g_topo)["gaps"]))
        art = {"recipe": {"edges": [{"i": 3, "kind": "line", "mid": [0.04, 0.03, 0.01], "length": 0.02}]}}
        r_res = crosscad_export.tighten_ir_to_profile(g_topo, profile="1.2", artifact=art)
        self.assertTrue(r_res["ok"], r_res)
        self.assertNotIn("edge_indices", r_res["ir"]["nodes"][1])
        self.assertEqual(r_res["ir"]["nodes"][1]["edges"][0]["near"], [0.04, 0.03, 0.01])

        # 5) Fake zero anchor rejected
        g_zero = {
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
                {"id": "f1", "type": "fillet", "radius": 0.002, "edges": [{"near": [0.0, 0.0, 0.0]}]},
            ],
        }
        self.assertTrue(any(g["code"] == "FAKE_ZERO_ANCHOR" for g in crosscad_export.tighten_ir_to_profile(g_zero)["gaps"]))

        # 6) v1.2 surface_cut(flip) -> calibrated side & var_fillet 2-elem radii -> control_points
        g_v12 = {
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
                {"id": "s1", "type": "sketch", "ref": {"datum": "front", "offset": 0.015},
                 "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.1, "height": 0.1}]},
                {"id": "p1", "type": "surface_planar", "sketch": "s1"},
                {"id": "c1", "type": "surface_cut", "surface": "p1", "flip": True},
                {"id": "v1", "type": "var_fillet", "edges": [{"near": [0.04, 0.03, 0.007]}], "radii": [0.001, 0.002]},
            ],
        }
        r_v12 = crosscad_export.tighten_ir_to_profile(g_v12, profile="1.2")
        self.assertTrue(r_v12["ok"], r_v12)
        self.assertEqual(r_v12["ir"]["nodes"][3]["side"], "positive")
        self.assertNotIn("flip", r_v12["ir"]["nodes"][3])
        self.assertNotIn("radii", r_v12["ir"]["nodes"][4])
        self.assertEqual(len(r_v12["ir"]["nodes"][4]["control_points"]), 2)

        # 7) var_fillet >2 radii without ratios -> GAP
        g_v3 = dict(g_v12, nodes=list(g_v12["nodes"][:-1]) + [
            {"id": "v1", "type": "var_fillet", "edges": [{"near": [0.04, 0.03, 0.007]}], "radii": [0.001, 0.0015, 0.002]},
        ])
        self.assertTrue(any(g["code"] == "GAP_VAR_FILLET_MULTI_RADII_NO_RATIOS" for g in crosscad_export.tighten_ir_to_profile(g_v3)["gaps"]))

    def test_sw04_export_crosscad_package_strict_v12(self):
        with tempfile.TemporaryDirectory() as td:
            good_ir = {"units": "meters", "nodes": [{"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02}]}
            bad_ir = {"units": "meters", "nodes": [
                {"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02},
                {"id": "f1", "type": "fillet", "radius": 0.002, "edge_indices": [0]},
            ]}
            res = crosscad_package.export_crosscad_package(
                td,
                parts=[
                    {"source_name": "good.SLDPRT", "part_key": "good", "ir": good_ir},
                    {"source_name": "bad.SLDPRT", "part_key": "bad", "ir": bad_ir},
                ],
                profile="1.2",
                strict_profile=True,
            )
            self.assertEqual(res["status"], "PARTIAL_EXPORT")
            self.assertEqual(res["parts_count"], 1)
            self.assertEqual(res["skipped_parts_count"], 1)
            self.assertTrue(os.path.isfile(os.path.join(td, "parts", "good.ir.json")))
            self.assertFalse(os.path.exists(os.path.join(td, "parts", "bad.ir.json")))
            compat = json.loads(pathlib.Path(td, "compatibility.json").read_text(encoding="utf-8"))
            self.assertEqual(compat["parts"]["bad"]["status"], "SKIPPED_INVALID")

    def test_l1_adapter_offline_and_local_conformance(self):
        ok_res = crosscad_adapter.evaluate_l1({
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [{"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02}],
        })
        self.assertTrue(ok_res["accepted"])
        self.assertFalse(ok_res["native_called"])
        self.assertFalse(ok_res["compiled"])

        bad_res = crosscad_adapter.evaluate_l1({
            "schema_version": "crosscad-ir/9.9",
            "units": "meters",
            "nodes": [{"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02}],
        })
        self.assertFalse(bad_res["accepted"])
        self.assertIn("UNSUPPORTED_SCHEMA_VERSION", bad_res["codes"])

        cc_root = pathlib.Path(r"D:\CrossCAD-IR\CrossCAD-IR")
        manifest_path = cc_root / "conformance" / "manifest.json"
        if not manifest_path.is_file():
            self.skipTest("local D:\\CrossCAD-IR\\CrossCAD-IR not present")
        # Inspect installed crosscad-ir version before prepending cc_root so
        # v1.5 draft fixtures in a newer local checkout don't break v1.4.x lock.
        import crosscad_ir as _installed_ir
        installed_ir_ver = str(getattr(_installed_ir, "__version__", ""))
        prev_cwd = os.getcwd()
        prev_pypath = os.environ.get("PYTHONPATH")
        cc_src = str(cc_root)
        if (cc_root / "crosscad_ir").is_dir():
            if cc_src not in sys.path:
                sys.path.insert(0, cc_src)
            os.environ["PYTHONPATH"] = cc_src if not prev_pypath else (cc_src + os.pathsep + prev_pypath)
        from crosscad_ir import conformance as cc_conf
        adapter_script = REPO / "adapters" / "claude" / "crosscad_adapter.py"
        try:
            os.chdir(str(cc_root))
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            fixtures = manifest_data.get("fixtures", [])
            has_v15 = any(str(f.get("id", "")).startswith(("v15_", "invalid_v15_")) for f in fixtures)
            if installed_ir_ver.startswith("1.4.") and has_v15:
                filtered = dict(manifest_data)
                filtered["fixtures"] = [
                    f for f in fixtures
                    if not str(f.get("id", "")).startswith(("v15_", "invalid_v15_"))
                ]
                with tempfile.TemporaryDirectory() as td:
                    tmp_manifest = pathlib.Path(td) / "manifest_v14.json"
                    tmp_manifest.write_text(json.dumps(filtered, ensure_ascii=False, indent=2), encoding="utf-8")
                    rep = cc_conf.run_conformance(
                        level="L1",
                        cad="sw",
                        manifest_path=tmp_manifest,
                        adapter_cmd=f'"{sys.executable}" "{adapter_script}"',
                    )
            else:
                rep = cc_conf.run_conformance(
                    level="L1",
                    cad="sw",
                    manifest_path=manifest_path,
                    adapter_cmd=f'"{sys.executable}" "{adapter_script}"',
                )
        finally:
            os.chdir(prev_cwd)
            if prev_pypath is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = prev_pypath
        self.assertTrue(rep["ok"], rep)
        self.assertGreaterEqual(rep["passed"], 58)

    def test_sw09_evidence_payload_and_verifier_roundtrip(self):
        cc_root = pathlib.Path(r"D:\CrossCAD-IR\CrossCAD-IR")
        if not (cc_root / "conformance" / "valid" / "frame" / "F1_creo_sketchframe_flipped_revFalse.ir.json").is_file():
            self.skipTest("local D:\\CrossCAD-IR\\CrossCAD-IR not present")
        from crosscad_ir import baseline as cc_bl, evidence as cc_ev
        ev_mod = _load_evidence_module()
        exp = ev_mod.expected_baseline_for("F1", density=1000.0)
        cmp_res = cc_bl.compare(exp, exp, tier="core_strict")
        self.assertEqual(cmp_res["verdict"], "PASS_CORE_STRICT")
        payload = ev_mod.build_evidence_payload(
            repo_root=cc_root,
            fixture_rel="conformance/valid/frame/F1_creo_sketchframe_flipped_revFalse.ir.json",
            source_cad="creo",
            target_cad_version="SolidWorks 32.4.0",
            server_version="0.29.0",
            crosscad_ir_version="1.2.0",
            verify_mode="final_reload",
            cmp_result=cmp_res,
            warnings=[],
            gaps=[],
            operator="test:offline",
            notes="offline roundtrip check",
        )
        with tempfile.TemporaryDirectory() as td:
            ep = pathlib.Path(td) / "ev.json"
            ep.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self.assertEqual(cc_ev.verify_file(ep, repo_root=cc_root), [])


if __name__ == "__main__":
    unittest.main()
