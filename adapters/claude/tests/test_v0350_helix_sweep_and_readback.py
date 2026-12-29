"""v0.35.0 unit tests for helix/sweep near-tangent guard, snap, via_boss_then_subtract,
extrude ir_reversed readback, helix auto-mapping, and sweep timeout/recovery guidance.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

import config  # noqa: E402
import execution_client  # noqa: E402
import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
from pycompiler import compile_and_run, ir_schema, lowering  # noqa: E402


def _make_endshaft_thread_graph(*, profile_x=-0.01099996, extra_sweep=None, auto_generated=None):
    sw = {
        "id": "sw_cut",
        "type": "sweep",
        "sketch": "sk_prof",
        "path": "hx1",
        "operation": "cut",
    }
    if extra_sweep:
        sw.update(extra_sweep)
    g = {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "nodes": [
            {
                "id": "sk_hx",
                "type": "sketch",
                "ref": {"datum": "top", "offset": 0.0},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
                "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.022}],
            },
            {
                "id": "hx1",
                "type": "helix",
                "sketch": "sk_hx",
                "defined_by": "pitch_and_revolution",
                "pitch": 0.005,
                "revolutions": 2.0,
                "start_angle": 0.0,
                "clockwise": True,
                "reverse": True,
            },
            {
                "id": "sk_prof",
                "type": "sketch",
                "ref": {"datum": "right", "offset": 0.0},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [
                    {"kind": "line", "x1": profile_x, "y1": 0.0, "x2": -0.00849996, "y2": 0.001},
                    {"kind": "line", "x1": -0.00849996, "y1": 0.001, "x2": -0.00849996, "y2": -0.001},
                    {"kind": "line", "x1": -0.00849996, "y1": -0.001, "x2": profile_x, "y2": -0.002},
                    {"kind": "line", "x1": profile_x, "y1": -0.002, "x2": profile_x, "y2": 0.0},
                ],
            },
            sw,
        ],
    }
    if auto_generated is not None:
        g["auto_generated"] = auto_generated
    return g


class _FakePort:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._sv = 0

    def get_state(self) -> int:
        return self._sv

    def execute(self, tool: str, params: dict, sv: int) -> dict:
        self.calls.append((tool, dict(params)))
        self._sv = sv + 1
        out: dict = {
            "status": "COMPLETED",
            "stateVersion": self._sv,
            "cadState": {"activeDocument": "test.SLDPRT", "features": [{"name": f"feat_{self._sv}"}]},
        }
        if tool == "create_sketch":
            pl = (params.get("plane") or "front").lower()
            if "top" in pl:
                fr = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]}
            elif "right" in pl:
                fr = {"origin": [0.0, 0.0, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [0.0, 1.0, 0.0]}
            else:
                fr = {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
            out["result_geometry"] = {"frame": fr}
        return out


class TestV0350HelixSweepAndReadback(unittest.TestCase):
    def test_near_tangent_detection_and_snap_exact_40nm(self) -> None:
        g = _make_endshaft_thread_graph(profile_x=-0.01099996)
        self.assertEqual(ir_schema.validate(g), [])
        nt = ir_schema.analyze_helical_sweep_near_tangent(g, g["nodes"][3])
        self.assertIsNotNone(nt)
        self.assertAlmostEqual(nt["helix_radius_m"], 0.011, places=12)
        self.assertAlmostEqual(nt["min_gap_m"], 4e-8, places=11)
        # Only vertices on the x=-0.01099996 edge are flagged (not -0.00849996)
        self.assertEqual(len(nt["offending"]), 4)

        snapped_sk, cnt = ir_schema.snap_helical_sweep_profile(g["nodes"][2], nt)
        self.assertEqual(cnt, 4)
        self.assertAlmostEqual(snapped_sk["profile"][0]["x1"], -0.011, places=9)
        self.assertAlmostEqual(snapped_sk["profile"][0]["x2"], -0.00849996, places=9)
        self.assertAlmostEqual(snapped_sk["profile"][3]["x1"], -0.011, places=9)
        self.assertAlmostEqual(snapped_sk["profile"][3]["x2"], -0.011, places=9)

        # Already exact radius -> no near-tangent warning
        g_exact = _make_endshaft_thread_graph(profile_x=-0.011)
        self.assertIsNone(ir_schema.analyze_helical_sweep_near_tangent(g_exact, g_exact["nodes"][3]))

    def test_compile_guard_snap_and_allow_policies(self) -> None:
        # Default guard rejects BEFORE calling any CAD tool
        port_g = _FakePort()
        res_g = compile_and_run(port_g, _make_endshaft_thread_graph(profile_x=-0.01099996))
        self.assertEqual(res_g.status, "FAILED")
        self.assertEqual(res_g.error["code"], "PROFILE_PATH_NEAR_TANGENT_SNAP_REQUIRED")
        self.assertEqual(len(port_g.calls), 0)

        # snap policy modifies working copy vertex to -0.011 and executes cleanly
        port_s = _FakePort()
        res_s = compile_and_run(port_s, _make_endshaft_thread_graph(extra_sweep={"near_tangent_policy": "snap"}))
        self.assertEqual(res_s.status, "COMPLETED", msg=res_s.error)
        self.assertTrue(any("HELIX_NEAR_TANGENT_SNAPPED" in w for w in res_s.warnings), msg=res_s.warnings)
        x_coords = []
        for t, p in port_s.calls:
            if t == "add_sketch_entity" and p.get("entity_type") == "line":
                x_coords.append(p.get("x1"))
            elif t == "add_sketch_entities":
                for seg in p.get("segments") or []:
                    if seg.get("entity_type") == "line":
                        x_coords.append(seg.get("x1"))
        self.assertTrue(any(isinstance(x, float) and abs(x + 0.011) < 1e-9 for x in x_coords), msg=x_coords)

        # allow policy keeps original coordinates and emits warning
        port_a = _FakePort()
        res_a = compile_and_run(port_a, _make_endshaft_thread_graph(extra_sweep={"near_tangent_policy": "allow"}))
        self.assertEqual(res_a.status, "COMPLETED", msg=res_a.error)
        self.assertTrue(any("HELIX_NEAR_TANGENT_ALLOWED" in w for w in res_a.warnings), msg=res_a.warnings)

    def test_via_boss_then_subtract_validation_and_lowering(self) -> None:
        g_ok = _make_endshaft_thread_graph(extra_sweep={"via_boss_then_subtract": True})
        self.assertEqual(ir_schema.validate(g_ok), [])

        g_bad = _make_endshaft_thread_graph(extra_sweep={"operation": "boss", "via_boss_then_subtract": True})
        errs = ir_schema.validate(g_bad)
        self.assertTrue(any("via_boss_then_subtract" in e for e in errs), msg=errs)

        g_bad_pol = _make_endshaft_thread_graph(extra_sweep={"near_tangent_policy": "explode"})
        errs_pol = ir_schema.validate(g_bad_pol)
        self.assertTrue(any("near_tangent_policy" in e for e in errs_pol), msg=errs_pol)

        # Lowering passes flag through when operation=cut
        orig_node_feature = lowering.node_feature
        with mock.patch.object(lowering, "node_feature", lambda nid: f"feat_{nid}"):
            ops = lowering.lower_sweep(g_ok["nodes"][3])
            self.assertTrue(ops[0].params.get("via_boss_then_subtract"))
            self.assertEqual(ops[0].params.get("operation"), "cut")
        self.assertIs(lowering.node_feature, orig_node_feature)
        self.assertEqual(lowering.node_feature("n6"), "__NODE_FEATURE__:n6")

        # Default policy with via_boss_then_subtract=True does not trip guard
        port = _FakePort()
        res = compile_and_run(port, g_ok)
        self.assertEqual(res.status, "COMPLETED", msg=res.error)
        self.assertTrue(any("HELIX_NEAR_TANGENT_ALLOWED" in w for w in res.warnings), msg=res.warnings)

    def test_thin_ir_mapper_maps_helix_and_cut_sweep_with_auto_snap(self) -> None:
        features = {
            "features": [
                {
                    "name": "Sketch6",
                    "type": "ProfileFeature",
                    "sketch": {
                        "plane": {"ref": "Top Plane", "offset": 0.0, "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 0, -1]}},
                        "segments": [{"kind": "arc/circle", "cx": 0.0, "cy": 0.0, "radius": 0.011}],
                        "counts": {"circle": 1},
                    },
                },
                {
                    "name": "Helix/Spiral1",
                    "type": "Helix",
                    "parent_sketch": "Sketch6",
                    "helix": {
                        "defined_by": "pitch_and_revolution",
                        "pitch": 0.005,
                        "revolutions": 42.5,
                        "height": 0.2125,
                        "start_angle": 0.0,
                        "clockwise": True,
                        "reverse": True,
                    },
                },
                {
                    "name": "Sketch7",
                    "type": "ProfileFeature",
                    "sketch": {
                        "plane": {"ref": "Right Plane", "offset": 0.0, "frame": {"origin": [0, 0, 0], "xdir": [0, 0, -1], "ydir": [0, 1, 0]}},
                        "segments": [
                            {"kind": "line", "x1": -0.01099996, "y1": 0.0, "x2": -0.00849996, "y2": 0.001},
                            {"kind": "line", "x1": -0.00849996, "y1": 0.001, "x2": -0.00849996, "y2": -0.001},
                            {"kind": "line", "x1": -0.00849996, "y1": -0.001, "x2": -0.01099996, "y2": -0.002},
                            {"kind": "line", "x1": -0.01099996, "y1": -0.002, "x2": -0.01099996, "y2": 0.0},
                        ],
                        "counts": {"line": 4},
                    },
                },
                {
                    "name": "Cut-Sweep1",
                    "type": "CutSweep",
                    "sweep": {
                        "is_surface": False,
                        "operation": "cut",
                        "profile_sketch": "Sketch7",
                        "path_sketch": "Helix/Spiral1",
                    },
                },
            ]
        }
        def _read_sk(name: str) -> dict:
            for f in features["features"]:
                if f.get("name") == name:
                    sk = f["sketch"]
                    return {"plane": sk["plane"], "sketch": {"segments": sk["segments"], "counts": sk["counts"]}}
            raise KeyError(name)

        g = thin_ir_mapper.map_thin_graph(features, _read_sk)
        self.assertEqual(ir_schema.validate(g), [])
        types = [n["type"] for n in g["nodes"]]
        self.assertEqual(types, ["sketch", "helix", "sketch", "sweep"])
        sw = g["nodes"][3]
        self.assertEqual(sw["operation"], "cut")
        self.assertEqual(sw["path"], g["nodes"][1]["id"])
        self.assertEqual(sw.get("near_tangent_policy"), "snap")

    def test_execution_client_sweep_timeout_and_recovery_hint(self) -> None:
        self.assertGreaterEqual(config.SWEEP_HTTP_TIMEOUT, 600.0)
        seen_timeouts: list[float] = []

        class _FakeClient:
            def __init__(self, timeout=None, **kwargs):
                seen_timeouts.append(timeout.read if hasattr(timeout, "read") else timeout)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, json=None):
                raise httpx.ReadTimeout("timed out")

        with mock.patch.object(execution_client, "_http_client", _FakeClient), mock.patch.object(
            execution_client,
            "await_receipt",
            return_value={
                "status": "RUNNING",
                "operationId": "11111111-1111-1111-1111-111111111111",
                "elapsed_s": 12.3,
                "sldworks_responding": False,
            },
        ):
            with self.assertRaises(execution_client.UnconfirmedOperationError) as ctx:
                execution_client.call_tool(
                    "extrude_feature",
                    "11111111-1111-1111-1111-111111111111",
                    1,
                    {"feature_type": "sweep", "operation": "cut"},
                )
        self.assertEqual(seen_timeouts[0], config.SWEEP_HTTP_TIMEOUT)
        msg = str(ctx.exception)
        self.assertIn("elapsed_s=12.3", msg)
        self.assertIn("sldworks_responding=False", msg)
        self.assertIn("ensure_ready", msg)

        with mock.patch.object(
            execution_client,
            "operation_status",
            return_value={"status": "RUNNING", "operationId": "11111111-1111-1111-1111-111111111111"},
        ):
            out = json.loads(server.get_operation_status("11111111-1111-1111-1111-111111111111"))
        self.assertIn("recovery_hint", out)

    def test_csharp_guards_present(self) -> None:
        analyze_cs = (
            REPO_ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        features_cs = (
            REPO_ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Features.cs"
        ).read_text(encoding="utf-8")
        ctrl_cs = (
            REPO_ROOT / "execution/solidworks/SolidworksExecution/Controllers/ToolController.cs"
        ).read_text(encoding="utf-8")

        self.assertIn('type == "Helix"', analyze_cs)
        self.assertIn('ej["ir_reversed"] = irRev;', analyze_cs)
        self.assertIn('ej["sketch_normal_sign"] = normalSign;', analyze_cs)
        self.assertIn('["operation"] = isCutSweep ? "cut" : "boss",', analyze_cs)
        self.assertIn("via_boss_then_subtract", features_cs)
        self.assertIn("SWBODYCUT", features_cs)
        self.assertIn("sldworks_responding", ctrl_cs)
        self.assertIn("recovery_hint", ctrl_cs)


if __name__ == "__main__":
    unittest.main()
