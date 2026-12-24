"""v0.5.13 offline regression tests for performance optimizations and safety guards."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if os.path.join(REPO_ROOT, "adapters", "claude") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))
if os.path.join(REPO_ROOT, "compiler", "solidworks") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "compiler", "solidworks"))
if os.path.join(REPO_ROOT, "scripts") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import server  # noqa: E402
from pycompiler import resolver  # noqa: E402
import cad_doctor  # noqa: E402


class TestV0513PerfAndGuards(unittest.TestCase):
    def test_save_analysis_page_limit_8_and_partial_flag(self):
        """save_analysis uses limit=8 and marks partial=True + PARTIAL_FEATURES=true on page 2 failure."""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "BigPart.SLDPRT")
            with open(src, "wb") as fh:
                fh.write(b"fake-sldprt-bytes")

            seen_limits = []

            def fake_call_raw(tool_name, params):
                if tool_name == "open_document":
                    return {"status": "COMPLETED", "cadState": {}}
                if tool_name == "verify_state":
                    return {"status": "COMPLETED", "cadState": {
                        "activeDocument": "BigPart.SLDPRT",
                        "activeDocumentPath": src,
                        "documentType": "PART",
                        "activeSketch": "",
                    }}
                if tool_name == "analyze_model":
                    atype = params.get("analysis_type")
                    if atype == "features":
                        seen_limits.append((params.get("offset"), params.get("limit")))
                        if params.get("offset", 0) == 0:
                            payload = json.dumps({
                                "feature_count": 2,
                                "total_features": 10,
                                "offset": 0,
                                "limit": 8,
                                "has_more": True,
                                "features": [{"name": "F1", "type": "ICE"}, {"name": "F2", "type": "ICE"}],
                                "equations": [],
                            })
                            return {"status": "COMPLETED", "cadState": {"features": [payload]}}
                        return {"status": "COMPLETED", "cadState": {"features": ["NOT-VALID-JSON"]}}
                    if atype == "mass_properties":
                        return {"status": "COMPLETED", "cadState": {"features": [
                            "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0"
                        ]}}
                    if atype == "geometry":
                        return {"status": "COMPLETED", "cadState": {"features": [
                            "bodies=1", "faces=685", "edges=1200", "vertices=800"
                        ]}}
                return {"status": "COMPLETED", "cadState": {}}

            with patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server.save_analysis(src)

            self.assertIn("PARTIAL_FEATURES=true", out)
            self.assertEqual(seen_limits[0], (0, 128))
            art_path = os.path.join(td, ".solidpilot", "BigPart.SLDPRT.analysis.json")
            with open(art_path, "r", encoding="utf-8") as fh:
                art = json.load(fh)
            feats = art["recipe"]["features"]
            self.assertTrue(feats["partial"])
            self.assertEqual(feats["failed_offsets"], [2])
            self.assertEqual(len(feats["features"]), 2)
            self.assertIn("raw_failed_page", feats)

    def test_save_assembly_analysis_paginates_mates(self):
        """_save_assembly_analysis auto-paginates analyze_assembly(mates) until has_more=False."""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "BigAsm.SLDASM")
            with open(src, "wb") as fh:
                fh.write(b"fake-sldasm-bytes")

            mate_calls = []

            def fake_call_raw(tool_name, params):
                if tool_name == "open_document":
                    return {"status": "COMPLETED", "cadState": {}}
                if tool_name == "analyze_assembly":
                    if params.get("analysis_type") == "components":
                        payload = json.dumps({"component_count": 1, "components": [{"name": "P1-1", "path": ""}]})
                        return {"status": "COMPLETED", "cadState": {"features": [payload]}}
                    if params.get("analysis_type") == "mates":
                        off = params.get("offset", 0)
                        lim = params.get("limit", 25)
                        mate_calls.append((off, lim))
                        if off == 0:
                            payload = json.dumps({
                                "mate_count": 2,
                                "total_mates": 3,
                                "offset": 0,
                                "limit": 25,
                                "has_more": True,
                                "mates": [{"name": "M1"}, {"name": "M2"}],
                            })
                        else:
                            payload = json.dumps({
                                "mate_count": 1,
                                "total_mates": 3,
                                "offset": 2,
                                "limit": 25,
                                "has_more": False,
                                "mates": [{"name": "M3"}],
                            })
                        return {"status": "COMPLETED", "cadState": {"features": [payload]}}
                if tool_name == "analyze_model":
                    return {"status": "COMPLETED", "cadState": {"features": [
                        "volume=0.01", "surface_area=0.2", "cx=0", "cy=0", "cz=0"
                    ]}}
                return {"status": "COMPLETED", "cadState": {}}

            with patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server.save_analysis(src)

            self.assertIn("COMPLETED", out)
            self.assertEqual(mate_calls, [(0, 25), (2, 25)])
            art_path = os.path.join(td, ".solidpilot", "BigAsm.SLDASM.analysis.json")
            with open(art_path, "r", encoding="utf-8") as fh:
                art = json.load(fh)
            self.assertEqual(art["recipe"]["mates"]["mate_count"], 3)
            self.assertEqual([m["name"] for m in art["recipe"]["mates"]["mates"]], ["M1", "M2", "M3"])

    def test_compare_parts_does_not_false_aggregate_distinct_bspline_faces(self):
        """Two distinct B-spline faces at different locations with equal area must NOT cancel in agg_area_diff."""
        faces_a = [
            {"i": 0, "kind": "bspline", "planar": False, "area": 0.01, "point": [0.0, 0.0, 0.0]},
            {"i": 1, "kind": "plane", "planar": True, "area": 0.05, "normal": [0, 0, 1], "point": [0, 0, 0]},
        ]
        faces_b = [
            {"i": 0, "kind": "bspline", "planar": False, "area": 0.01, "point": [0.2, 0.2, 0.2]},
            {"i": 1, "kind": "plane", "planar": True, "area": 0.05, "normal": [0, 0, 1], "point": [0, 0, 0]},
        ]
        with tempfile.TemporaryDirectory() as td:
            pa = os.path.join(td, "A.SLDPRT")
            pb = os.path.join(td, "B.SLDPRT")
            with open(pa, "wb") as f:
                f.write(b"a")
            with open(pb, "wb") as f:
                f.write(b"b")

            id_a = {"title": "A.SLDPRT", "path": pa, "title_key": "a", "sha256": "aaaa" * 16}
            id_b = {"title": "B.SLDPRT", "path": pb, "title_key": "b", "sha256": "bbbb" * 16}
            call_idx = {"geometry": 0, "mass_properties": 0, "faces": 0}

            def fake_call_raw(tool_name, params):
                if tool_name == "analyze_model":
                    atype = params.get("analysis_type")
                    idx = call_idx[atype]
                    call_idx[atype] = idx + 1
                    if atype == "geometry":
                        # Differing face count (2 vs 3) so topology_exact=False and agg_area_diff runs
                        fc = 2 if idx == 0 else 3
                        return {"status": "COMPLETED", "cadState": {"features": [
                            f"bodies=1", f"faces={fc}", "edges=4", "vertices=4"
                        ]}}
                    if atype == "mass_properties":
                        return {"status": "COMPLETED", "cadState": {"features": [
                            "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0"
                        ]}}
                    if atype == "faces":
                        payload = json.dumps({"faces": faces_a if idx == 0 else faces_b})
                        return {"status": "COMPLETED", "cadState": {"features": [payload]}}
                return {"status": "COMPLETED", "cadState": {}}

            with patch.object(server, "_read_compare_identity", side_effect=[id_a, id_b]), \
                 patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server.compare_parts(pa, pb, detail="faces")

            self.assertNotIn("geometry_equivalent=true", out)
            self.assertIn("agg_area_diff=", out)

    def test_cad_doctor_toml_fallback_py39_compat(self):
        """_load_toml_fallback parses Codex config.toml sections and inline tables without tomllib."""
        sample = """
# Codex config
model = "o3"

[mcp_servers.MCP_Solidworks_Mechdog]
command = "python.exe"
args = ["server.py"]

[mcp_servers.MCP_Solidworks_Mechdog.env]
EXECUTION_EXE_PATH = "D:\\\\MCP\\\\MCP_Solidworks_Mechdog.exe"
MECHDOG_MCP_DISCOVERY = "search"

[mcp_servers.other]
env = { EXECUTION_BASE_URL = "http://localhost:5001", FLAG = true }
"""
        parsed = cad_doctor._load_toml_fallback(sample)
        srv = parsed["mcp_servers"]["MCP_Solidworks_Mechdog"]
        self.assertEqual(srv["command"], "python.exe")
        self.assertEqual(srv["env"]["EXECUTION_EXE_PATH"], r"D:\MCP\MCP_Solidworks_Mechdog.exe")
        self.assertEqual(srv["env"]["MECHDOG_MCP_DISCOVERY"], "search")
        self.assertEqual(parsed["mcp_servers"]["other"]["env"]["EXECUTION_BASE_URL"], "http://localhost:5001")
        self.assertIs(parsed["mcp_servers"]["other"]["env"]["FLAG"], True)

    def test_resolver_edges_cache_reuses_within_state_version(self):
        """_analyze_payload caches 'edges' per (port, state_version) and refreshes on new state_version."""
        class FakePort:
            def __init__(self):
                self.calls = 0

            def execute(self, tool, params, state_version):
                self.calls += 1
                return {
                    "status": "COMPLETED",
                    "cadState": {"features": [json.dumps({"edges": [{"i": 0, "mid": [0, 0, 0], "sv": state_version}]})]},
                }

        port = FakePort()
        d1 = resolver._analyze_payload(port, 5, "edges", "n1", "step")
        d2 = resolver._analyze_payload(port, 5, "edges", "n2", "step")
        d3 = resolver._analyze_payload(port, 6, "edges", "n3", "step")
        self.assertEqual(port.calls, 2)
        self.assertEqual(d1["edges"][0]["sv"], 5)
        self.assertEqual(d2["edges"][0]["sv"], 5)
        self.assertEqual(d3["edges"][0]["sv"], 6)

    def test_csharp_source_contracts_v0513(self):
        """Verify v0.5.13 C# guards in SolidWorksService.Analyze.cs and Features.cs."""
        analyze_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"
        )
        features_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Features.cs"
        )
        with open(analyze_cs, "r", encoding="utf-8") as fh:
            a_src = fh.read()
        with open(features_cs, "r", encoding="utf-8") as fh:
            f_src = fh.read()

        self.assertIn("(!paged || offset == 0) ? ReadEquations(modelDoc) : new JArray()", a_src)
        self.assertIn('ej["length"] = R6(chord);', a_src)
        self.assertIn('ej["length"] = R6(arcLen);', a_src)
        self.assertIn("face.GetBox() as double[]", f_src)
        self.assertIn("if (minExtent < double.MaxValue && wEst > minExtent)", f_src)


if __name__ == "__main__":
    unittest.main()
