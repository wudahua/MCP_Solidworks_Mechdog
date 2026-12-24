"""FEAT239 P0 regressions: extrude precision, reproducible region anchors, and boss/revolve direction."""

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_ADAPTER))
_COMPILER_DIR = os.path.join(_REPO, "compiler", "solidworks")
for _p in (_ADAPTER, _COMPILER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
from pycompiler import lowering  # noqa: E402


def _round_floats(obj, digits):
    if isinstance(obj, float):
        return round(obj, digits)
    if isinstance(obj, list):
        return [_round_floats(v, digits) for v in obj]
    if isinstance(obj, dict):
        return {k: _round_floats(v, digits) for k, v in obj.items()}
    return obj


class TestP01ExtrudePrecision(unittest.TestCase):
    DEPTH = 0.00234375  # 2.34375 mm — non-integer micron, each half of a 4.6875 mm symmetric span.

    def _fixture(self):
        base = 0.00123456789
        w = 0.020123456789
        h = 0.015123456789
        sketch_payload = {
            "plane": {
                "ref": "front",
                "offset": 0.000123456789,
                "frame": {
                    "origin": [0.000111111111, 0.000222222222, 0.0],
                    "xdir": [1.0, 0.0, 0.0],
                    "ydir": [0.0, 1.0, 0.0],
                },
            },
            "sketch": {
                "segments": [
                    {"kind": "line", "x1": base, "y1": base, "x2": base + w, "y2": base},
                    {"kind": "line", "x1": base + w, "y1": base, "x2": base + w, "y2": base + h},
                    {"kind": "line", "x1": base + w, "y1": base + h, "x2": base, "y2": base + h},
                    {"kind": "line", "x1": base, "y1": base + h, "x2": base, "y2": base},
                    {"kind": "arc/circle", "cx": 0.010123456789, "cy": 0.008123456789,
                     "radius": 0.002345678901},
                ]
            },
        }
        features = [
            {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"ref": "front"}},
            {
                "name": "Boss-Extrude1",
                "type": "Extrusion",
                "parent_sketch": "Sketch1",
                "extrude": {
                    "operation": "boss",
                    "end": "blind",
                    "depth": self.DEPTH,
                    "depth2": self.DEPTH,
                    "reversed": False,
                },
            },
        ]
        return features, sketch_payload

    def test_save_analysis_precision12_preserves_symmetric_non_integer_micron_depth(self):
        features, sketch_payload = self._fixture()
        calls = []

        def fake_call_raw(tool_name, params):
            calls.append((tool_name, dict(params)))
            if tool_name == "open_document":
                return {"status": "COMPLETED", "stateVersion": 1}
            if tool_name == "verify_state":
                return {"status": "COMPLETED", "server_instance": "test", "cadState": {"activeSketch": None}}
            if tool_name == "analyze_model":
                atype = params.get("analysis_type")
                if atype == "features":
                    payload = {"features": features, "has_more": False, "equations": []}
                    return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
                if atype == "sketch":
                    prec = params.get("precision")
                    # Simulate the C# Math.Round(v, _analysisPrecision) boundary.
                    rounded = _round_floats(sketch_payload, prec)
                    return {"status": "COMPLETED", "cadState": {"features": [json.dumps(rounded)]}}
                if atype == "geometry":
                    return {"status": "COMPLETED", "cadState": {"features": ["bodies=1"]}}
                if atype == "mass_properties":
                    return {"status": "COMPLETED", "cadState": {"features": [
                        "volume=1.234e-6", "surface_area=0.0002", "cx=0", "cy=0", "cz=0"]}}
            raise AssertionError(f"unexpected call: {tool_name} {params}")

        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "prec_part.SLDPRT")
            with open(src, "wb") as fh:
                fh.write(b"FEAT239-P0-test-part")
            with patch.object(server, "_call_raw", side_effect=fake_call_raw):
                summary = server.save_analysis(src)
            self.assertIn("ir=unverified", summary)
            art_path = os.path.join(tmp, ".solidpilot", "prec_part.SLDPRT.analysis.json")
            with open(art_path, encoding="utf-8") as fh:
                artifact = json.load(fh)

        feature_calls = [p for t, p in calls if t == "analyze_model" and p.get("analysis_type") == "features"]
        self.assertTrue(feature_calls)
        self.assertTrue(all(p.get("precision") == 12 for p in feature_calls), feature_calls)
        sketch_calls = [p for t, p in calls if t == "analyze_model" and p.get("analysis_type") == "sketch"]
        self.assertTrue(sketch_calls)
        self.assertTrue(all(p.get("precision") == 12 for p in sketch_calls), sketch_calls)

        graph = artifact["ir"]["graph"]
        ex_nodes = [n for n in graph["nodes"] if n["type"] == "extrude"]
        self.assertEqual(len(ex_nodes), 1)
        ex = ex_nodes[0]
        self.assertLessEqual(abs(ex["depth"] - self.DEPTH), 1e-12)
        self.assertLessEqual(abs(ex["depth2"] - self.DEPTH), 1e-12)
        self.assertIn("reversed", ex)
        self.assertIs(ex["reversed"], False)

        sk_node = [n for n in graph["nodes"] if n["type"] == "sketch"][0]
        self.assertEqual(sk_node["ref"]["offset"], 0.000123456789)
        circle = [p for p in sk_node["profile"] if p["kind"] == "circle"][0]
        self.assertLessEqual(abs(circle["diameter"] - 2.0 * 0.002345678901), 1e-12)
        p0 = sk_node["profile"][0]
        self.assertLessEqual(abs(p0["x1"] - 0.00123456789), 1e-12)

        # Lowering preserves meter units (no mm conversion) and second-direction depth.
        ex_ops = lowering.lower_extrude(ex)
        params = ex_ops[0].params
        self.assertLessEqual(abs(params["depth"] - self.DEPTH), 1e-12)
        self.assertLessEqual(abs(params["depth2"] - self.DEPTH), 1e-12)
        self.assertIs(params.get("reverse", False), False)

    def test_mid_plane_half_depth_and_python_conversions_keep_precision(self):
        half = 0.00234375
        total = 2.0 * half
        # Simulate precision=12 C# serialization round-trip.
        block = _round_floats({"operation": "boss", "end": "mid_plane", "depth": total, "reversed": False}, 12)
        node = thin_ir_mapper._extrude_node({"name": "MidBoss"}, block)
        self.assertLessEqual(abs(node["depth"] / 2.0 - half), 1e-12)
        self.assertIs(node["reversed"], False)
        lowered = lowering.lower_extrude(node)[0].params
        self.assertEqual(lowered["mid_plane"], True)
        self.assertLessEqual(abs(lowered["depth"] - total), 1e-12)

        # Datum offset / origin in thin_ir_mapper must not round back to 6 decimals.
        sk_frame = {
            "origin": [0.00123456789, 0.000123456789, 0.0],
            "xdir": [1.0, 0.0, 0.0],
            "ydir": [0.0, 0.0, -1.0],
        }
        sketch_node = {"frame": sk_frame, "ref": {"datum": "top"}}
        shift = 0.00123456789
        thin_ir_mapper._apply_extrude_from_condition(
            sketch_node,
            {"from_type": "surface",
             "from_plane_point": [0.00123456789, 0.000123456789 + shift, 0.0],
             "from_plane_normal": [0.0, 1.0, 0.0]},
            "Boss1")
        expected_y = 0.000123456789 + shift
        self.assertAlmostEqual(sk_frame["origin"][1], expected_y, places=17)
        self.assertAlmostEqual(sketch_node["ref"]["offset"], expected_y, places=17)
        self.assertNotEqual(sketch_node["ref"]["offset"], round(expected_y, 6))

        # Pattern spacing, draft angle and revolve angle unit conversion keep full double value.
        lp = thin_ir_mapper._linear_pattern_node(
            {"name": "LPattern1"},
            {"count": 3, "spacing": 0.012345678901, "direction": "x", "features": ["Boss1"]},
            {"Boss1": "n2"})
        self.assertEqual(lp["spacing"], 0.012345678901)
        draft_rad = 0.123456789012
        ex_draft = lowering.lower_extrude({"operation": "boss", "end": "blind", "depth": 0.01,
                                           "draft_angle": draft_rad})[0].params
        self.assertEqual(ex_draft["draft_angle_deg"], math.degrees(draft_rad))
        rev_angle_rad = 0.731234567891
        rev_ops = lowering.lower_revolve({
            "type": "revolve", "operation": "boss", "angle": rev_angle_rad,
            "reversed": False, "revolve_type": "two_direction", "angle2": rev_angle_rad * 0.5,
            "axis": {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.01},
        })
        rev_params = rev_ops[0].params
        self.assertEqual(rev_params["angle"], math.degrees(rev_angle_rad))
        self.assertEqual(rev_params["angle2"], math.degrees(rev_angle_rad * 0.5))


CSHARPHARNESS = r"""
using System;
using System.Collections.Generic;
using SolidworksExecution.Services;

public static class AnchorHarness
{
    static void Check(bool cond, string msg)
    {
        if (!cond) throw new Exception("CHECK FAILED: " + msg);
    }

    static List<double[]> Rect(double x0, double y0, double x1, double y1)
    {
        return new List<double[]> {
            new[] { x0, y0 }, new[] { x1, y0 }, new[] { x1, y1 }, new[] { x0, y1 }
        };
    }

    static List<double[]> CirclePoly(double cx, double cy, double r, int n)
    {
        var pts = new List<double[]>();
        for (int i = 0; i < n; i++)
        {
            double t = 2.0 * Math.PI * i / n;
            pts.Add(new[] { cx + r * Math.Cos(t), cy + r * Math.Sin(t) });
        }
        return pts;
    }

    static void AdjacentRegions()
    {
        var left = Rect(-0.02, 0.0, 0.0, 0.03);
        var right = Rect(0.0, 0.0, 0.025, 0.03);
        double[] pl, pr; double cl, cr; string reason;
        Check(RegionAnchorMath.TryFindStrictInteriorPoint(left, null, out pl, out cl, out reason), "left interior: " + reason);
        Check(RegionAnchorMath.TryFindStrictInteriorPoint(right, null, out pr, out cr, out reason), "right interior: " + reason);
        Check(cl > 0 && cr > 0, "positive clearance adjacent");
        Check(RegionAnchorMath.IsStrictInterior(pl[0], pl[1], left, null, 0.0), "pl in left");
        Check(!RegionAnchorMath.PointInPolygon(right, pl[0], pl[1], 1e-7), "pl not in right");
        Check(!RegionAnchorMath.PointInPolygon(left, pr[0], pr[1], 1e-7), "pr not in left");

        // Selection union area and extrusion volume check.
        double areaL = Math.Abs(RegionAnchorMath.SignedArea(left));
        double areaR = Math.Abs(RegionAnchorMath.SignedArea(right));
        double expectedArea = (0.02 + 0.025) * 0.03;
        Check(Math.Abs(areaL + areaR - expectedArea) < 1e-12, "union area of adjacent regions");
        double depth = 0.0123456789;
        Check(Math.Abs((areaL + areaR) * depth - expectedArea * depth) < 1e-15, "extruded volume consistency");

        // Enumeration permutation must not change which geometric region each anchor selects.
        var orders = new List<int[]> {
            new[] { 0, 1 }, new[] { 1, 0 }
        };
        foreach (int[] ord in orders)
        {
            var outers = new List<List<double[]>> { ord[0] == 0 ? left : right, ord[1] == 0 ? left : right };
            var holes = new List<List<List<double[]>>> { new List<List<double[]>>(), new List<List<double[]>>() };
            int iL = RegionAnchorMath.FindRegionContainingPoint(outers, holes, pl, out reason);
            int iR = RegionAnchorMath.FindRegionContainingPoint(outers, holes, pr, out reason);
            Check(iL >= 0 && iR >= 0 && iL != iR, "distinct regions selected");
            Check(RegionAnchorMath.PointInPolygon(outers[iL], pl[0], pl[1], 1e-7), "pl resolves to containing square under permutation");
            Check(RegionAnchorMath.PointInPolygon(outers[iR], pr[0], pr[1], 1e-7), "pr resolves to containing square under permutation");
        }

        // Point on the shared boundary is ambiguous -> explicit failure, never neighbor guess.
        string boundaryReason;
        int ambiguous = RegionAnchorMath.FindRegionContainingPoint(
            new List<List<double[]>> { left, right },
            new List<List<List<double[]>>> { new List<List<double[]>>(), new List<List<double[]>>() },
            new[] { 0.0, 0.015 }, out boundaryReason);
        Check(ambiguous == -1 && !string.IsNullOrEmpty(boundaryReason), "shared boundary point rejected explicitly");
        Console.WriteLine("PASS adjacent_regions");
    }

    static void RegionWithHoles()
    {
        var outer = Rect(-0.02, -0.015, 0.02, 0.015);
        var hole = CirclePoly(0.003, -0.002, 0.006, 180);
        double[] ip; double clearance; string reason;
        var holes = new List<IList<double[]>> { hole };
        Check(RegionAnchorMath.TryFindStrictInteriorPoint(outer, holes, out ip, out clearance, out reason),
            "interior point outside hole: " + reason);
        Check(RegionAnchorMath.PointInPolygon(outer, ip[0], ip[1], 1e-7), "ip strictly in outer");
        Check(!RegionAnchorMath.PointInPolygon(hole, ip[0], ip[1], 1e-7), "ip outside hole");
        Check(clearance > 1e-4 && RegionAnchorMath.MinClearance(ip[0], ip[1], outer, holes) >= clearance - 1e-12,
            "ip keeps reported boundary clearance");
        Check(clearance > 0.003, "ip chooses ligament with generous clearance");

        // Nearly vanishing ligament fails closed instead of returning a boundary point.
        var outerSmall = Rect(0, 0, 0.01, 0.01);
        var tightHole = Rect(0.00000001, 0.00000001, 0.01 - 0.00000001, 0.01 - 0.00000001);
        double[] ipBad; double clBad;
        bool okBad = RegionAnchorMath.TryFindStrictInteriorPoint(outerSmall,
            new List<IList<double[]>> { tightHole }, out ipBad, out clBad, out reason);
        Check(!okBad && !string.IsNullOrEmpty(reason), "vanishing ligament fails closed");
        Console.WriteLine("PASS region_with_holes");
    }

    static void CircularArcLoop()
    {
        // Semicircle D-loop discretized at 1-degree arc chord steps (mirrors COM extractor).
        const double r = 0.02;
        var poly = new List<double[]>();
        for (int i = 0; i <= 180; i++)
        {
            double t = Math.PI * i / 180.0;
            poly.Add(new[] { r * Math.Cos(t), r * Math.Sin(t) });
        }
        double[] ip; double clearance; string reason;
        Check(RegionAnchorMath.TryFindStrictInteriorPoint(poly, null, out ip, out clearance, out reason),
            "arc loop interior: " + reason);
        double radiusAtIp = Math.Sqrt(ip[0] * ip[0] + ip[1] * ip[1]);
        Check(radiusAtIp < r - clearance, "ip lies inside circular arc radius by at least clearance");
        Check(ip[1] > clearance, "ip lies above diameter edge by at least clearance");
        Console.WriteLine("PASS circular_arc_loop");
    }

    static void SymmetricSamePerimeterRegions()
    {
        var sq0 = Rect(-0.05, -0.01, -0.03, 0.01);
        var sq1 = Rect(-0.01, -0.01, 0.01, 0.01);
        var sq2 = Rect(0.03, -0.01, 0.05, 0.01);
        var squares = new List<List<double[]>> { sq0, sq1, sq2 };
        double[] p0, p1, p2; double c; string reason;
        Check(RegionAnchorMath.TryFindStrictInteriorPoint(sq0, null, out p0, out c, out reason), reason);
        Check(RegionAnchorMath.TryFindStrictInteriorPoint(sq1, null, out p1, out c, out reason), reason);
        Check(RegionAnchorMath.TryFindStrictInteriorPoint(sq2, null, out p2, out c, out reason), reason);
        double perim0 = RegionAnchorMath.LoopPerimeter(sq0);
        Check(Math.Abs(RegionAnchorMath.LoopPerimeter(sq1) - perim0) < 1e-12
            && Math.Abs(RegionAnchorMath.LoopPerimeter(sq2) - perim0) < 1e-12, "perimeters equal");

        var points = new List<double[]> { p0, p1, p2 };
        foreach (int[] perm in new List<int[]> {
            new[]{0,1,2}, new[]{0,2,1}, new[]{1,0,2}, new[]{1,2,0}, new[]{2,0,1}, new[]{2,1,0} })
        {
            var outers = new List<List<double[]>>();
            var holes = new List<List<List<double[]>>>();
            foreach (int k in perm) { outers.Add(squares[k]); holes.Add(new List<List<double[]>>()); }
            for (int want = 0; want < 3; want++)
            {
                int got = RegionAnchorMath.FindRegionContainingPoint(outers, holes, points[want], out reason);
                Check(got >= 0 && RegionAnchorMath.PointInPolygon(outers[got], points[want][0], points[want][1], 1e-7),
                    "symmetric region mapping invariant under permutation");
                Check(perm[got] == want, "selected square identity matches original square index");
            }
        }
        Console.WriteLine("PASS symmetric_same_perimeter_regions");
    }

    public static int Main()
    {
        try
        {
            AdjacentRegions();
            RegionWithHoles();
            CircularArcLoop();
            SymmetricSamePerimeterRegions();
            Console.WriteLine("ALL_HARNESS_TESTS_PASSED");
            return 0;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine(ex.ToString());
            return 1;
        }
    }
}
"""


class TestP02RegionAnchorGeometry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        csc = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
        if not os.path.isfile(csc):
            csc = shutil.which("csc")
        if not csc:
            raise unittest.SkipTest("csc.exe unavailable (requires Windows .NET Framework toolchain)")
        cls._tmp = tempfile.mkdtemp(prefix="feat239_anchor_tests_")
        math_src = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services", "RegionAnchorMath.cs")
        harness_path = os.path.join(cls._tmp, "AnchorHarness.cs")
        with open(harness_path, "w", encoding="ascii") as fh:
            fh.write(CSHARPHARNESS)
        exe = os.path.join(cls._tmp, "anchor_tests.exe")
        proc = subprocess.run(
            [csc, "/nologo", "/target:exe", "/out:" + exe, harness_path, math_src],
            capture_output=True, text=True, timeout=90)
        if proc.returncode != 0:
            raise AssertionError(f"csc failed:\n{proc.stdout}\n{proc.stderr}")
        run = subprocess.run([exe], capture_output=True, text=True, timeout=60)
        if run.returncode != 0 or "ALL_HARNESS_TESTS_PASSED" not in run.stdout:
            raise AssertionError(f"C# RegionAnchorMath harness failed:\n{run.stdout}\n{run.stderr}")
        cls.harness_output = run.stdout

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(getattr(cls, "_tmp", ""), ignore_errors=True)

    def test_csharp_geometry_harness_adjacent_holes_arcs_symmetric_permutations(self):
        self.assertIn("PASS adjacent_regions", self.harness_output)
        self.assertIn("PASS region_with_holes", self.harness_output)
        self.assertIn("PASS circular_arc_loop", self.harness_output)
        self.assertIn("PASS symmetric_same_perimeter_regions", self.harness_output)

    def test_mapper_and_lowering_carry_new_anchor_fields_and_fail_closed_on_unresolved(self):
        anchors = [{
            "center": [0.01, 0.02, 0.0],
            "edge_count": 5,
            "perimeter": 0.12,
            "coordinate_space": "sketch_local",
            "interior_point": [0.011, -0.003],
            "min_clearance": 0.0012,
            "loops": [{"role": "outer", "edges": [
                {"curve_id": "skseg:0", "start_param": 0.0, "end_param": 0.04,
                 "reversed": False, "start_uv": [0.0, 0.0], "end_uv": [0.04, 0.0]}
            ]}],
        }]
        node = {"type": "extrude", "operation": "boss", "end": "blind", "depth": 0.01,
                "region_anchors": anchors}
        ops = lowering.lower_extrude(node)
        params = ops[0].params
        self.assertEqual(json.loads(params["region_indices"]), anchors)

        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._extrude_node(
                {"name": "Cut-Partial"}, {
                    "operation": "cut", "end": "blind", "depth": 0.01, "contour_count": 2,
                    "region_anchor_error": {"code": "anchor_unresolved", "reason": "no strict point"}})
        self.assertEqual(ctx.exception.reason, "anchor_unresolved")
        self.assertIn("no strict point", str(ctx.exception))

        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx2:
            thin_ir_mapper._extrude_node(
                {"name": "Cut-Partial2"}, {
                    "operation": "cut", "end": "blind", "depth": 0.01, "contour_count": 3,
                    "region_anchors": anchors, "region_indices": [0]})
        self.assertEqual(ctx2.exception.reason, "anchor_unresolved")

    def test_ir_schema_validates_legacy_and_extended_anchors(self):
        from pycompiler import ir_schema
        base_node = {
            "id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss",
            "end": "blind", "depth": 0.01,
        }
        sk_node = {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
                   "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.01, "y2": 0}]}
        legacy = [{"center": [0.01, 0.02, 0.0], "edge_count": 4, "perimeter": 0.04}]
        extended = [{
            "interior_point": [0.01, 0.02], "min_clearance": 0.001,
            "loops": [{"role": "outer", "edges": [{"start_uv": [0, 0], "end_uv": [0.01, 0]}]}],
        }]
        bad_ip = [{"center": [0.01, 0.02, 0.0], "interior_point": [0.01]}]
        for ra in (legacy, extended):
            errs = ir_schema.validate({"nodes": [sk_node, dict(base_node, region_anchors=ra)]})
            self.assertFalse([e for e in errs if "region_anchors" in e], errs)
        errs_bad = ir_schema.validate({"nodes": [sk_node, dict(base_node, region_anchors=bad_ip)]})
        self.assertTrue([e for e in errs_bad if "interior_point" in e], errs_bad)

    def test_csharp_source_preserves_legacy_fields_and_reports_anchor_unresolved(self):
        base = os.path.join(_REPO, "execution", "solidworks", "SolidworksExecution", "Services")
        with open(os.path.join(base, "SolidWorksService.Features.cs"), encoding="utf-8") as fh:
            features_src = fh.read()
        with open(os.path.join(base, "SolidWorksService.Analyze.cs"), encoding="utf-8") as fh:
            analyze_src = fh.read()
        self.assertIn("TryGetRegionAnchor(ISketchRegion reg, out double[] center", features_src)
        for token in ('["center"]', '["edge_count"]', '["perimeter"]', '["interior_point"]',
                      '["min_clearance"]', '["sketch_frame"]', '["loops"]',
                      '"role"] = "outer"', '"role"] = "hole"',
                      'RegionAnchorMath.FindRegionContainingPoint'):
            self.assertIn(token, features_src)
        for token in ('["selection_index"]', '["owner_feature"]', '["region_index"]'):
            self.assertIn(token, analyze_src)
        self.assertIn('["code"] = "anchor_unresolved"', analyze_src)
        self.assertNotIn("aarr.Count == matched.Count", analyze_src)
        # Selection never falls back to whole-sketch when an interior-point anchor fails.
        self.assertIn("if (matchedRi < 0)", features_src)


class TestP03DirectionExplicit(unittest.TestCase):
    def _truth(self, sw_reverse_direction, is_cut, normal_sign):
        rev = bool(sw_reverse_direction)
        if is_cut:
            rev = not rev
        if normal_sign < 0:
            rev = not rev
        return rev

    def test_boss_and_cut_normal_sign_matrix_and_ir_retains_boolean(self):
        # Canonical normal convention: false = along profile sketch canonical normal, true = opposite.
        for is_cut in (False, True):
            for sw_rev in (False, True):
                for normal_sign in (1, -1):
                    expected = self._truth(sw_rev, is_cut, normal_sign)
                    block = {
                        "operation": "cut" if is_cut else "boss",
                        "end": "blind",
                        "depth": 0.01,
                        "reversed": expected,
                    }
                    node = thin_ir_mapper._extrude_node({"name": "X"}, block)
                    self.assertIn("reversed", node)
                    self.assertIs(node["reversed"], expected)
                    ops = lowering.lower_extrude(node)
                    params = ops[0].params
                    self.assertEqual(bool(params.get("reverse", False)), expected)
                    if is_cut:
                        self.assertIs(params.get("allow_direction_recovery"), False)


    def test_revolve_reversed_false_retained_and_angle_lowering(self):
        for rev_flag in (False, True):
            for op in ("boss", "cut"):
                self._check_revolve_direction(op, rev_flag)

    def _check_revolve_direction(self, op, rev_flag):
        block = {"operation": op, "revolve_type": "one_direction",
                 "angle": math.pi, "reversed": rev_flag}
        node = thin_ir_mapper._revolve_node({"name": "Rev1"}, block)
        self.assertIn("reversed", node)
        self.assertIs(node["reversed"], rev_flag)
        params = lowering.lower_revolve(
            dict(node, axis={"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.01}))[0].params
        self.assertEqual(params["feature_type"], "revolve")
        self.assertAlmostEqual(params["angle"], 180.0, places=12)

    def test_csharp_emits_reversed_for_all_boss_and_revolve_features(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Analyze.cs")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('ej["reversed"] = rev;', src)
        self.assertIn('rj["reversed"] = rd.ReverseDirection;', src)
        self.assertNotIn('if (rev || isCut) ej["reversed"]', src)
        self.assertNotIn('if (rd.ReverseDirection) rj["reversed"] = true;', src)


if __name__ == "__main__":
    unittest.main()
