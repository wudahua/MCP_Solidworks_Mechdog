"""v0.8.1 offline regression tests: T5 pre-snapshot, TryReadShell, chamfer-only auto-IR, adaptive paging, D4 busy."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if os.path.join(REPO_ROOT, "adapters", "claude") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))
if os.path.join(REPO_ROOT, "scripts") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
import cad_doctor  # noqa: E402


class TestV081Hotfixes(unittest.TestCase):
    def test_chamfer_only_part_enters_auto_ir(self):
        features = {
            "features": [
                {
                    "name": "Chamfer1",
                    "type": "Chamfer",
                    "chamfer": {"distance": 0.001, "edges": [{"mid": [0.01, 0.0, 0.0]}]},
                }
            ]
        }
        self.assertTrue(thin_ir_mapper.has_auto_features(features))
        ir = thin_ir_mapper.build_auto_ir(features, lambda _n: {}, server._ir_validation_errors)
        self.assertIsNotNone(ir)
        self.assertEqual(ir["verification"]["status"], "unverified")
        self.assertEqual(ir["graph"]["nodes"][0]["type"], "chamfer")

    def test_save_analysis_adaptive_halving_on_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "HeavyPart.SLDPRT")
            with open(src, "wb") as fh:
                fh.write(b"fake")
            seen = []

            def fake_call_raw(tool, params):
                if tool == "open_document":
                    return {"status": "COMPLETED", "cadState": {}}
                if tool == "verify_state":
                    return {"status": "COMPLETED", "cadState": {
                        "activeDocument": "HeavyPart.SLDPRT",
                        "activeDocumentPath": src,
                        "documentType": "PART",
                        "activeSketch": "",
                    }}
                if tool == "analyze_model":
                    atype = params.get("analysis_type")
                    if atype == "features":
                        lim = params.get("limit")
                        seen.append((params.get("offset"), lim))
                        if lim == 128:
                            raise RuntimeError("HTTP timeout after 120s")
                        return {"status": "COMPLETED", "cadState": {"features": [
                            json.dumps({"feature_count": 1, "features": [{"name": "F1", "type": "ICE"}], "equations": [], "has_more": False})
                        ]}}
                    if atype == "mass_properties":
                        return {"status": "COMPLETED", "cadState": {"features": [
                            "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0"
                        ]}}
                    if atype == "geometry":
                        return {"status": "COMPLETED", "cadState": {"features": [
                            "bodies=1", "faces=10", "edges=20", "vertices=12"
                        ]}}
                return {"status": "COMPLETED", "cadState": {}}

            with patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server.save_analysis(src)
            self.assertIn("COMPLETED", out)
            self.assertEqual(seen, [(0, 128), (0, 64)])

    def test_cad_doctor_d4_displays_busy_telemetry(self):
        fake_probe = {
            "listening": True,
            "http_status": 200,
            "health": {
                "status": "UP",
                "comAttached": True,
                "swVersion": "34.0.0",
                "busy": True,
                "busy_tool": "analyze_model(edges)",
                "busy_elapsed_s": 12.5,
                "queue_depth": 1,
            },
        }
        res = cad_doctor.check_port_and_health("http://localhost:5001", _probe_fn=lambda _h, _p, _t: fake_probe)
        self.assertEqual(res.status, cad_doctor.STATUS_WARN)
        self.assertIn("busy=true", res.summary)
        self.assertIn("analyze_model(edges)", res.summary)
        self.assertIn("12.5s", res.summary)

    def test_csharp_v081_contracts(self):
        feat_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Features.cs"
        )
        ana_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"
        )
        ctrl_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Controllers", "ToolController.cs"
        )
        with open(feat_cs, "r", encoding="utf-8") as fh:
            f_src = fh.read()
        with open(ana_cs, "r", encoding="utf-8") as fh:
            a_src = fh.read()
        with open(ctrl_cs, "r", encoding="utf-8") as fh:
            c_src = fh.read()

        self.assertIn("List<JObject> preDiagDescs = null;", f_src)
        self.assertIn("TryReadShell(feat, modelDoc, fj);", a_src)
        self.assertIn("IShellFeatureData", a_src)
        self.assertIn('info["comStatus"] = "unknown_sta_busy_no_snapshot";', c_src)


if __name__ == "__main__":
    unittest.main()
