"""Offline regression tests for SW2026 s09 circular-spline edge anchor & benchmark script fixes."""
from __future__ import annotations

import json
import pathlib
import sys
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
COMPILER_DIR = REPO / "compiler" / "solidworks"
SCRIPTS_DIR = REPO / "scripts"
SERVICES_DIR = REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services"

for p in (REPO, COMPILER_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from pycompiler.errors import FeatureError  # noqa: E402
from pycompiler.resolver import resolve_edges_by_anchor  # noqa: E402


class _FakePort:
    def __init__(self, edges: list[dict]):
        self._edges = edges

    def execute(self, tool_name: str, params: dict, state_version: int):
        assert tool_name == "analyze_model"
        return {
            "status": "COMPLETED",
            "stateVersion": state_version,
            "cadState": {"features": [json.dumps({"edges": self._edges})]},
        }


class TestV0333Sw2026S09AndBenchmark(unittest.TestCase):
    def _sw2026_s09_edges(self, with_center_meta: bool = False) -> list[dict]:
        top_edge = {
            "i": 12,
            "kind": "spline",
            "start": [-0.023, 0.0, 0.012],
            "end": [-0.023, 0.0, 0.012],
            "mid": [-0.033, 0.0, 0.012],
            "chord_length": 0.0,
            "length": 0.031416,
        }
        if with_center_meta:
            top_edge["center"] = [-0.028, 0.0, 0.012]
            top_edge["radius"] = 0.005
            top_edge["axis"] = [0.0, 0.0, 1.0]
        bottom_edge = {
            "i": 13,
            "kind": "circle",
            "start": [-0.023, 0.0, 0.0],
            "end": [-0.023, 0.0, 0.0],
            "mid": [-0.033, 0.0, 0.0],
            "chord_length": 0.0,
            "length": 0.031416,
            "center": [-0.028, 0.0, 0.0],
            "radius": 0.005,
            "axis": [0.0, 0.0, 1.0],
        }
        line_edge = {
            "i": 7,
            "kind": "line",
            "start": [-0.05, -0.025, 0.012],
            "end": [-0.05, 0.025, 0.012],
            "mid": [-0.05, 0.0, 0.012],
            "chord_length": 0.05,
            "length": 0.05,
        }
        return [line_edge, top_edge, bottom_edge]

    def test_s09_sw2026_closed_spline_seam_anchor_without_center_meta(self):
        port = _FakePort(self._sw2026_s09_edges(with_center_meta=False))
        idxs, info = resolve_edges_by_anchor(port, 0, [{"near": [-0.023, 0.0, 0.012]}], node_id="ch1")
        self.assertEqual(idxs, [12])
        self.assertEqual(info["edge_indices"], [12])

    def test_s09_sw2026_closed_spline_90deg_rim_anchor_with_and_without_meta(self):
        for with_meta in (False, True):
            with self.subTest(with_meta=with_meta):
                port = _FakePort(self._sw2026_s09_edges(with_center_meta=with_meta))
                idxs, _ = resolve_edges_by_anchor(port, 0, [{"near": [-0.028, 0.005, 0.012]}], node_id="ch1")
                self.assertEqual(idxs, [12])

    def test_closed_spline_fallback_stays_fail_closed(self):
        # 1. Opposite face anchor (z=0.0) must NOT match top spline (z=0.012).
        top_only = [e for e in self._sw2026_s09_edges(with_center_meta=True) if e["i"] == 12]
        port_top = _FakePort(top_only)
        with self.assertRaises(FeatureError) as ctx:
            resolve_edges_by_anchor(port_top, 0, [{"near": [-0.028, 0.005, 0.0]}], node_id="ch1")
        self.assertEqual(ctx.exception.code, "REFERENCE_UNRESOLVED")

        # 2. Open spline must NOT trigger closed-spline seam/rim fallback.
        open_spline = [{
            "i": 20,
            "kind": "spline",
            "start": [0.0, 0.0, 0.0],
            "end": [0.01, 0.0, 0.0],
            "mid": [0.005, 0.004, 0.0],
            "chord_length": 0.01,
            "length": 0.014,
        }]
        port_open = _FakePort(open_spline)
        with self.assertRaises(FeatureError) as ctx2:
            resolve_edges_by_anchor(port_open, 0, [{"near": [0.0, 0.0, 0.0]}], node_id="ch1")
        self.assertEqual(ctx2.exception.code, "REFERENCE_UNRESOLVED")

    def test_csharp_build_edge_json_detects_closed_circular_spline(self):
        src = (SERVICES_DIR / "SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        start = src.index("private JObject BuildEdgeJson(")
        end = src.index("private JObject BuildFaceJson(", start)
        body = src[start:end]
        for token in (
            'chord <= 1e-6 && len > 0.0 && (edgeKind == "spline" || edgeKind == "other")',
            "edge.Evaluate2(uMin + (uMax - uMin) * 0.25, 0)",
            'ej["center"] = new JArray(R6(cx), R6(cy), R6(cz));',
            'ej["radius"] = R6(rad);',
            'ej["axis"] = new JArray(R6(nx / nLen), R6(ny / nLen), R6(nz / nLen));',
        ):
            self.assertIn(token, body)

    def test_step_benchmark_and_upgrade_script_contracts(self):
        bench = (SCRIPTS_DIR / "step_industrial_benchmark.py").read_text(encoding="utf-8")
        self.assertNotIn("with tempfile.TemporaryDirectory(", bench)
        self.assertIn("tempfile.mkdtemp(", bench)
        self.assertIn("shutil.rmtree(work_dir, ignore_errors=True)", bench)
        self.assertIn("def _detect_sw_version()", bench)
        self.assertIn("execution_client.get_health()", bench)
        self.assertIn("--skip-external", bench)
        self.assertIn("--external-dir", bench)
        self.assertIn('"MISSING_FILE"', bench)
        self.assertNotIn('sw_version="32.4.0"', bench)
        self.assertNotIn('"sw_version": "32.4.0"', bench)
        # Ensure _close_all_docs() runs before rmtree in finally
        fin_idx = bench.index("finally:")
        close_idx = bench.index("_close_all_docs()", fin_idx)
        rmtree_idx = bench.index("shutil.rmtree(work_dir", fin_idx)
        self.assertLess(close_idx, rmtree_idx)

        upg = (SCRIPTS_DIR / "upgrade_mechdog.ps1").read_text(encoding="utf-8")
        self.assertIn("[switch]$SkipPipSync", upg)
        self.assertIn("requirements.txt", upg)
        self.assertIn("-m pip install -r", upg)


if __name__ == "__main__":
    unittest.main()
