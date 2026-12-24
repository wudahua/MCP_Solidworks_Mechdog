"""CrossCAD P1 round-trip regressions: linear pattern direction/multi-seed, MoveCopyBody IR mapping,
and solid loft / open-path sweep save-reload-IR round trips.

Offline tests always run (no live SolidWorks needed). Live tests require SW_LIVE_TEST=1 and a rebuilt
SolidWorksExecution listening on SW_LIVE_EXEC_URL (default http://localhost:5011); they only touch
temporary copies in a temp directory and never modify original sample files.

Known unrecovered fields (also reported in graph['unrecovered_fields'] when applicable):
- loft: guide curves that are non-sketch curves or fail sketch resolution; tangency modes other than
  none / normal_to_profile / default (e.g. tangency_to_face, direction_vector, g1/g2) are NOT replayed
  by CreateExtrude (Features.cs maps those codes back to 0/none); tangent lengths for non-tangency ends.
- sweep: maintain_tangency=True (lower_sweep does not replay it), unresolvable/non-sketch guide curves,
  and unverified twist parameters (twisted sweep without twist_verified/twist_control_type fails closed).
- MoveCopyBody: only pure translation (transform_type=1) and single-axis rotation (transform_type=2)
  are mapped; multi-axis rotation fails closed with VOCABULARY_GAP. `copy` flag means "keep original body".
- AyakXYZ eccentric loft is limited by Creo's coaxial constraint and is explicitly out of scope here.
"""

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import uuid

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_ADAPTER))
_COMPILER_DIR = os.path.join(_REPO, "compiler", "solidworks")
for _p in (_ADAPTER, _COMPILER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import thin_ir_mapper  # noqa: E402
from pycompiler import ir_schema  # noqa: E402
from pycompiler.compiler import compile_and_run  # noqa: E402
from pycompiler.tests.test_compiler import FakePort  # noqa: E402

_PATTERN_MATH_SRC = os.path.join(
    _REPO, "execution", "solidworks", "SolidworksExecution", "Services", "PatternDirectionMath.cs")

CSHARP_PATTERN_HARNESS = r"""
using System;
using SolidworksExecution.Services;

public static class PatternMathHarness
{
    static void Check(bool cond, string msg)
    {
        if (!cond) throw new Exception("CHECK FAILED: " + msg);
    }
    static void Close(double[] a, double[] b, double tol, string msg)
    {
        Check(a != null && b != null && a.Length == b.Length, msg + " length");
        for (int i = 0; i < a.Length; i++)
            Check(Math.Abs(a[i] - b[i]) <= tol, msg + " idx " + i + " got " + a[i] + " want " + b[i]);
    }

    public static void Main()
    {
        // NormalizeUnit rejects zero vector; cleans negative zero.
        Check(PatternDirectionMath.NormalizeUnit(0, 0, 0) == null, "zero vec rejected");
        var u = PatternDirectionMath.NormalizeUnit(0, 0, -5.0);
        Close(u, new[] { 0.0, 0.0, -1.0 }, 1e-12, "normalize -Z");
        Check(!BitConverter.ToString(BitConverter.GetBytes(u[0])).Equals(BitConverter.ToString(BitConverter.GetBytes(-0.0))), "no -0.0 x");

        // RotateVector rotates by column-major 3x3 and IGNORES translation in d[9..11].
        // Rotation of +90 deg about Z: x->y, y->-x? Standard +90 about Z: x=[0,1,0], y=[-1,0,0].
        var arr = new double[] { 0, 1, 0, -1, 0, 0, 0, 0, 1, 99.0, 88.0, 77.0 };
        Close(PatternDirectionMath.RotateVector(arr, 1, 0, 0), new[] { 0.0, 1.0, 0.0 }, 1e-12, "rot x->y");
        Close(PatternDirectionMath.RotateVector(arr, 0, 1, 0), new[] { -1.0, 0.0, 0.0 }, 1e-12, "rot y->-x");
        // Diagonal sketch (-0.01, +0.01, 0) in sketch space with -45 deg in-plane rotation
        var diagArr = new double[] { 0.7071067811865475, -0.7071067811865475, 0,
                                    0.7071067811865475, 0.7071067811865475, 0,
                                    0, 0, 1, 0.05, 0.05, 0 };
        double[] rd = PatternDirectionMath.RotateVector(diagArr, -1.0, -1.0, 0.0);
        Close(rd, new[] { -1.0, 0.0, 0.0 }, 1e-12, "sketch (-1,-1) rotated to -X unit (translation ignored)");

        // PrincipalAxisWithSign keeps positive AND negative signs.
        int s;
        Check(PatternDirectionMath.PrincipalAxisWithSign(1, 0, 0, out s) == "x" && s == 1, "+X");
        Check(PatternDirectionMath.PrincipalAxisWithSign(-1, 0, 0, out s) == "x" && s == -1, "-X");
        Check(PatternDirectionMath.PrincipalAxisWithSign(0, 1, 0, out s) == "y" && s == 1, "+Y");
        Check(PatternDirectionMath.PrincipalAxisWithSign(0, -1, 0, out s) == "y" && s == -1, "-Y");
        Check(PatternDirectionMath.PrincipalAxisWithSign(0, 0, 1, out s) == "z" && s == 1, "+Z");
        Check(PatternDirectionMath.PrincipalAxisWithSign(0, 0, -1, out s) == "z" && s == -1, "-Z");
        Check(PatternDirectionMath.PrincipalAxisWithSign(0.70710678, 0.70710678, 0, out s) == null && s == 0, "non-principal null");

        // TranslationOf uses d[9..11] and ignores rotation columns.
        var trArr = new double[] { 0, 1, 0, -1, 0, 0, 0, 0, 1, 0.0, 0.0, -0.0075 };
        Close(PatternDirectionMath.TranslationOf(trArr), new[] { 0.0, 0.0, -1.0 }, 1e-12, "translation -Z unit");
        Check(PatternDirectionMath.TranslationOf(new double[] { 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0 }) == null, "identity has no displacement dir");

        // RefPlane normal +Z with reverse=true: instance displacement (0,0,-1) wins for sign.
        Close(PatternDirectionMath.ResolveEffectiveDirection(new[] { 0.0, 0.0, 1.0 }, new[] { 0.0, 0.0, -1.0 }),
              new[] { 0.0, 0.0, -1.0 }, 1e-12, "ref plane normal +Z with rev=true resolves to -Z");
        // Geometric edge vector [-0.707, 0.707, 0] agrees with instance dir -> kept.
        Close(PatternDirectionMath.ResolveEffectiveDirection(new[] { -0.70710678, 0.70710678, 0 }, new[] { -0.70710678, 0.70710678, 0 }),
              new[] { -0.7071067811865475, 0.7071067811865475, 0.0 }, 1e-9, "agreeing geometric dir kept");
        // Missing geometric dir (e.g. RefAxis) falls back to instance dir.
        Close(PatternDirectionMath.ResolveEffectiveDirection(null, new[] { 0.0, 1.0, 0.0 }),
              new[] { 0.0, 1.0, 0.0 }, 1e-12, "fallback to instance dir");

        Console.WriteLine("PASS pattern_direction_math_harness");
        Console.WriteLine("ALL_HARNESS_TESTS_PASSED");
    }
}
"""


class TestPatternDirectionMathCSharp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        csc = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
        if not os.path.isfile(csc):
            csc = shutil.which("csc")
        if not csc:
            raise unittest.SkipTest("csc.exe unavailable (requires Windows .NET Framework toolchain)")
        cls._tmp = tempfile.mkdtemp(prefix="p1_pattern_math_")
        harness_path = os.path.join(cls._tmp, "PatternMathHarness.cs")
        with open(harness_path, "w", encoding="ascii") as fh:
            fh.write(CSHARP_PATTERN_HARNESS)
        exe = os.path.join(cls._tmp, "pattern_math_tests.exe")
        proc = subprocess.run(
            [csc, "/nologo", "/target:exe", "/out:" + exe, harness_path, _PATTERN_MATH_SRC],
            capture_output=True, text=True, timeout=90)
        if proc.returncode != 0:
            raise AssertionError(f"csc failed:\n{proc.stdout}\n{proc.stderr}")
        run = subprocess.run([exe], capture_output=True, text=True, timeout=60)
        if run.returncode != 0 or "ALL_HARNESS_TESTS_PASSED" not in run.stdout:
            raise AssertionError(f"C# PatternDirectionMath harness failed:\n{run.stdout}\n{run.stderr}")
        cls.harness_output = run.stdout

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(getattr(cls, "_tmp", ""), ignore_errors=True)

    def test_csharp_pattern_direction_math(self):
        self.assertIn("PASS pattern_direction_math_harness", self.harness_output)


def _linear_node(block, fmap=None):
    return thin_ir_mapper._linear_pattern_node(
        {"name": "LP1"}, block, fmap if fmap is not None else {"Seed1": "n4", "Seed2": "n6"})


class TestLinearPatternP1Offline(unittest.TestCase):
    def test_principal_directions_preserve_sign_from_direction_vec(self):
        cases = [
            ([1.0, 0.0, 0.0], "x", False),
            ([-1.0, 0.0, 0.0], "x", True),
            ([0.0, 1.0, 0.0], "y", False),
            ([0.0, -1.0, 0.0], "y", True),
            ([0.0, 0.0, 1.0], "z", False),
            ([0.0, 0.0, -1.0], "z", True),
        ]
        for vec, axis, neg in cases:
            for block_flip in (False, True):
                with self.subTest(vec=vec, block_flip=block_flip):
                    blk = {"count": 4, "spacing": 0.0025, "direction_vec": vec,
                           "features": ["Seed1"]}
                    if block_flip:
                        blk["flip"] = True
                    nd = _linear_node(blk)
                    self.assertEqual(nd["direction"], axis)
                    self.assertEqual(nd.get("flip", False), neg,
                                     "direction_vec already includes reverse; must not double-apply block flip")
                    self.assertEqual(nd["feature"], "n4")
                    self.assertNotIn("features", nd)
                    self.assertAlmostEqual(nd["spacing"], 0.0025, places=15)

    def test_multi_seed_outputs_features_and_compiles_runtime_names(self):
        blk = {"count": 3, "spacing": 0.01, "direction_vec": [0, 0, -1],
               "features": ["Seed1", "Seed2"]}
        nd = _linear_node(blk)
        self.assertEqual(nd["features"], ["n4", "n6"])
        self.assertNotIn("feature", nd)
        self.assertEqual(nd["direction"], "z")
        self.assertTrue(nd["flip"])

        graph = {
            "schema_version": "0.8.0-mechdog-draft", "units": "meters",
            "nodes": [
                {"id": "n1", "type": "box", "ref": {"datum": "top"},
                 "width": 0.01, "depth": 0.01, "height": 0.01},
                {"id": "n2", "type": "box", "ref": {"datum": "top"},
                 "width": 0.005, "depth": 0.005, "height": 0.005},
                {"id": "lp", "type": "linear_pattern", "features": ["n1", "n2"],
                 "direction": "z", "flip": True, "spacing": 0.03, "count": 2},
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        port = FakePort()
        res = compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.to_dict())
        tool, params = port.calls[-1]
        self.assertEqual(tool, "create_pattern")
        self.assertEqual(params["pattern_type"], "linear")
        self.assertEqual(params["direction"], "Z")
        self.assertTrue(params["flip"])
        self.assertEqual(params["count"], 2)
        names = json.loads(params["features_json"])
        self.assertEqual(len(names), 2)
        self.assertTrue(all(n.startswith("Ekstrüzyon") for n in names), names)
        self.assertNotIn("feature_name", params)

    def test_ir_schema_linear_multi_seed_mutual_exclusion(self):
        base = {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": [
            {"id": "b1", "type": "box", "ref": {"datum": "top"},
             "width": 0.01, "depth": 0.01, "height": 0.01},
            {"id": "lp", "type": "linear_pattern", "feature": "b1", "features": ["b1"],
             "direction": "x", "spacing": 0.01, "count": 2},
        ]}
        errs = ir_schema.validate(base)
        self.assertTrue(any("mutually exclusive" in e for e in errs), errs)

    def test_non_principal_direction_vec_fails_closed_with_vector(self):
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            _linear_node({"count": 3, "spacing": 0.01,
                          "direction_vec": [math.sqrt(0.5), math.sqrt(0.5), 0.0],
                          "features": ["Seed1"]})
        self.assertEqual(ctx.exception.reason, "VOCABULARY_GAP")
        msg = str(ctx.exception)
        self.assertIn("0.707106781187", msg)
        self.assertIn("not supported by canonical x/y/z", msg)

    def test_sample_last_instance_offset_math_14lu_3lu(self):
        # Sample data measured on SW 2026 from ILinearPatternFeatureData:
        #   14lu: count=7, D1Spacing=0.00125 m, GetTransform(6) translation = (0,0,-0.0075)
        #   3lu:  count=4, D1Spacing=0.00254 m, GetTransform(3) translation = (0,0,-0.00762)
        for count, spacing, expected_z in ((7, 0.00125, -0.0075), (4, 0.00254, -0.00762)):
            seed = (0.0, 0.0, 0.0)
            unit = (0.0, 0.0, -1.0)
            last = tuple(seed[i] + (count - 1) * spacing * unit[i] for i in range(3))
            self.assertAlmostEqual(last[2], expected_z, places=12)
            nd = _linear_node({"count": count, "spacing": spacing,
                               "direction_vec": list(unit), "features": ["Seed1"]})
            axis = 2 if nd["direction"] == "z" else None
            self.assertIsNotNone(axis)
            eff = -1.0 if nd.get("flip") else 1.0
            last_from_ir = (count - 1) * nd["spacing"] * eff * (1.0 if axis == 2 else 0.0)
            self.assertAlmostEqual(last_from_ir, expected_z, places=12)

    def test_legacy_block_without_direction_vec_keeps_flip(self):
        nd = _linear_node({"count": 4, "spacing": 0.02, "direction": "x",
                           "flip": True, "features": ["Seed1"]})
        self.assertEqual(nd["direction"], "x")
        self.assertTrue(nd["flip"])


class TestMoveCopyBodyP1Offline(unittest.TestCase):
    def test_pure_translation_maps_exact_precision_and_copy_flag(self):
        blk = {
            "transform_type": 1,
            "transform_xyz": [0.012345678912, -0.02, 0.0],
            "rot_origin": [0.0, 0.0, 0.0],
            "copy": False,
            "num_copies": 1,
            "bodies": ["Boss-Extrude1"],
        }
        nd = thin_ir_mapper._move_copy_body_node({"name": "MC1"}, blk, {"Boss-Extrude1": "n2"})
        self.assertEqual(nd["type"], "move_copy_body")
        self.assertEqual(nd["bodies"], ["n2"])
        self.assertEqual(nd["translate"], [0.012345678912, -0.02, 0.0])
        self.assertNotIn("rotate", nd)
        self.assertFalse(nd["copy"])
        self.assertEqual(nd["num_copies"], 1)

    def test_single_axis_rotations_and_body_sources_resolution(self):
        cases = [
            ([0.06108652382, 0.0, 0.0], 0),    # 0xyz: +3.5 deg about X
            ([0.0, -0.25, 0.0], 1),            # negative angle about Y
            ([0.0, 0.0, 0.4], 2),              # positive angle about Z
        ]
        for vec, axis_idx in cases:
            for copy in (False, True):
                with self.subTest(vec=vec, copy=copy):
                    blk = {
                        "transform_type": 2, "transform_xyz": vec,
                        "rot_origin": [0.005, 0.01, -0.002],
                        "copy": copy, "num_copies": 2,
                        "bodies": ["BodyDisplayName"],
                        "body_sources": {"BodyDisplayName": "Cut-Extrude3"},
                    }
                    nd = thin_ir_mapper._move_copy_body_node({"name": "MC"}, blk, {"Cut-Extrude3": "n16"})
                    self.assertEqual(nd["bodies"], ["n16"])
                    self.assertEqual(nd["rotate"], vec)
                    self.assertNotIn("translate", nd)
                    self.assertEqual(nd["rot_origin"], [0.005, 0.01, -0.002])
                    self.assertEqual(nd["copy"], copy)
                    self.assertEqual(nd["num_copies"], 2)
                    non_zero = [i for i, v in enumerate(nd["rotate"]) if abs(v) > 1e-9]
                    self.assertEqual(non_zero, [axis_idx])

    def test_move_copy_rejects_multi_axis_and_unresolved_body(self):
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._move_copy_body_node(
                {"name": "MC"}, {"transform_type": 2, "transform_xyz": [0.1, 0.2, 0.0],
                                 "bodies": ["B"]}, {"B": "n1"})
        self.assertEqual(ctx.exception.reason, "VOCABULARY_GAP")

        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx2:
            thin_ir_mapper._move_copy_body_node(
                {"name": "MC"}, {"transform_type": 1, "transform_xyz": [0.01, 0, 0],
                                 "bodies": ["MissingBody"]}, {})
        self.assertEqual(ctx2.exception.reason, "RESOLVER_GAP")

    def test_move_copy_graph_schema_and_compiler_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft", "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "ref": {"datum": "top"},
                 "width": 0.02, "depth": 0.01, "height": 0.01},
                {"id": "mc", "type": "move_copy_body", "bodies": ["b1"],
                 "rotate": [0.06108652382, 0.0, 0.0], "rot_origin": [0.0, 0.0, 0.0],
                 "copy": False, "num_copies": 1},
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        port = FakePort()
        res = compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.to_dict())
        mops = [p for t, p in port.calls if t == "surface_finish_feature"]
        self.assertEqual(len(mops), 1)
        p = mops[0]
        self.assertEqual(p["operation"], "move_copy_body")
        self.assertEqual(p["copy"], False)
        self.assertAlmostEqual(p["rot_x_deg"], 3.5, places=5)
        self.assertAlmostEqual(p["rot_y_deg"], 0.0, places=6)
        self.assertAlmostEqual(p["rot_z_deg"], 0.0, places=6)
        self.assertEqual(len(json.loads(p["bodies"])), 1)
        # Pure translation lowering
        from pycompiler import lowering
        tp = lowering.lower_move_copy_body({
            "bodies": ["b1"], "translate": [0.01, 0.0, -0.02], "copy": True}, ["F1"])[0].params
        self.assertAlmostEqual(tp["translate_x"], 0.01, places=12)
        self.assertAlmostEqual(tp["translate_z"], -0.02, places=12)
        self.assertTrue(tp["copy"])

    def test_rigid_rotation_inertia_and_centroid_formula(self):
        # Pure math check: for rigid rotation R about origin o, c' = o + R(c-o) and I' = R I R^T
        # (principal moments are invariant under rotation about COM; axes rotate by R).
        th = 0.06108652382
        c, s = math.cos(th), math.sin(th)
        R = [[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]]
        I = [[4e-6, 1e-7, 0.0], [1e-7, 3e-6, -2e-7], [0.0, -2e-7, 5e-6]]
        tr_before = I[0][0] + I[1][1] + I[2][2]
        # I' = R * I * R^T
        tmp = [[sum(R[i][k] * I[k][j] for k in range(3)) for j in range(3)] for i in range(3)]
        Ip = [[sum(tmp[i][k] * R[j][k] for k in range(3)) for j in range(3)] for i in range(3)]
        tr_after = Ip[0][0] + Ip[1][1] + Ip[2][2]
        self.assertAlmostEqual(tr_before, tr_after, places=18)
        self.assertAlmostEqual(Ip[0][1], Ip[1][0], places=18)
        # Vector along X rotated by +3.5 deg about X stays along X
        v = [1.0, 0.0, 0.0]
        vr = [sum(R[i][k] * v[k] for k in range(3)) for i in range(3)]
        self.assertAlmostEqual(vr[0], 1.0, places=12)
        self.assertAlmostEqual(vr[1], 0.0, places=12)


def _fake_sketch_read(name):
    seg = {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0}
    return {
        "plane": {"ref": "Front Plane", "frame": {
            "origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}},
        "sketch": {"segments": [seg], "counts": {"line": 1}},
    }


def _sketch_feat(name):
    return {
        "name": name, "type": "ProfileFeature",
        "sketch": {"counts": {"line": 1}, "segments": [{"kind": "line"}]},
    }


class TestLoftSweepP1Offline(unittest.TestCase):
    def test_loft_two_profiles_and_unrecovered_fields(self):
        node = thin_ir_mapper._solid_loft_node(
            {"name": "Loft1"},
            {"is_surface": False, "parent_curves": ["S1", "S2"],
             "start_tangency": "none", "end_tangency": "none",
             "start_tangent_length": 0.1, "end_tangent_length": 0.1},
            lambda n: {"S1": "n1", "S2": "n2"}.get(n),
        )
        self.assertEqual(node, {"type": "loft", "profiles": ["n1", "n2"]})

        graph = thin_ir_mapper.map_thin_graph({
            "features": [
                _sketch_feat("S1"), _sketch_feat("S2"),
                {"name": "Loft1", "type": "Blend", "loft": {
                    "is_surface": False, "parent_curves": ["S1", "S2"],
                    "guide_curve_count": 2,  # guides reported by count but names unavailable
                    "start_tangency": "none", "end_tangency": "direction_vector",
                    "merge_result": True}},
            ],
        }, _fake_sketch_read)
        self.assertEqual(ir_schema.validate(graph), [])
        self.assertIn("unrecovered_fields", graph)
        entry = graph["unrecovered_fields"][0]
        self.assertEqual(entry["type"], "loft")
        self.assertIn("guide_curves", entry["fields"])
        self.assertIn("end_tangency", entry["fields"])

    def test_sweep_node_order_path_then_profile_then_sweep(self):
        graph = thin_ir_mapper.map_thin_graph({
            "features": [
                _sketch_feat("ProfSketch"), _sketch_feat("PathSketch"),
                {"name": "Sweep1", "type": "Sweep", "sweep": {
                    "is_surface": False, "profile_sketch": "ProfSketch",
                    "path_sketch": "PathSketch", "maintain_tangency": True,
                    "guide_curves": [], "merge_result": True}},
            ],
        }, _fake_sketch_read)
        self.assertEqual(ir_schema.validate(graph), [])
        types_tail = [n["type"] for n in graph["nodes"][-3:]]
        self.assertEqual(types_tail, ["sketch", "sketch", "sweep"])
        sw = graph["nodes"][-1]
        prof_node = graph["nodes"][-2]
        path_node = graph["nodes"][-3]
        # Profile sketch node must immediately precede sweep (ir_schema + active sketch rule).
        self.assertEqual(sw["sketch"], prof_node["id"])
        self.assertEqual(sw["path"], path_node["id"])
        self.assertNotEqual(sw["sketch"], sw["path"])
        self.assertIn("unrecovered_fields", graph)
        self.assertIn("maintain_tangency", graph["unrecovered_fields"][0]["fields"])


# ---------------------------------------------------------------------------
# Live round-trip tests (SW 2026 via rebuilt SolidWorksExecution on 5011).
# ---------------------------------------------------------------------------

LIVE_URL = os.environ.get("SW_LIVE_EXEC_URL", "http://localhost:5011")
LIVE_ENABLED = os.environ.get("SW_LIVE_TEST") == "1"
_SRC_SAMPLES = r"D:\crosscad_p5_runtime\feat239_live\sw_phase\sources"


def _http_post_json(url, payload, timeout=240):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_get_json(url, timeout=15):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _live_call(tool, params=None):
    st = _http_get_json(LIVE_URL.rstrip("/") + "/api/tool/state")
    body = {
        "operationId": "p1test-" + uuid.uuid4().hex,
        "stateVersion": st.get("stateVersion", 0),
        "tool": tool,
        "params": params or {},
    }
    resp = _http_post_json(LIVE_URL.rstrip("/") + "/api/tool/execute", body)
    if resp.get("status") != "COMPLETED":
        raise AssertionError(f"{tool} failed: {json.dumps(resp.get('error') or resp, ensure_ascii=False)[:600]}")
    return resp


class HttpExecutionPort:
    """ExecutionPort backed directly by LIVE_URL (independent of server.py module-level URL)."""

    def get_state(self):
        return _http_get_json(LIVE_URL.rstrip("/") + "/api/tool/state").get("stateVersion", 0)

    def execute(self, tool, params, state_version):
        body = {
            "operationId": "p1comp-" + uuid.uuid4().hex,
            "stateVersion": state_version,
            "tool": tool,
            "params": params or {},
        }
        return _http_post_json(LIVE_URL.rstrip("/") + "/api/tool/execute", body)


def _live_features(precision=12):
    items = _live_call("analyze_model", {"analysis_type": "features", "precision": precision})["cadState"]["features"]
    return json.loads(items[0])


def _live_sketch(name):
    items = _live_call("analyze_model", {
        "analysis_type": "sketch", "name": name, "precision": 12})["cadState"]["features"]
    return json.loads(items[0])


def _live_auto_ir(feats):
    return thin_ir_mapper.build_auto_ir(feats, _live_sketch, ir_schema.validate)


def _sym3x3_eigen(mat):
    """Jacobi eigen decomposition for symmetric 3x3 -> (eigenvalues sorted, eigenvectors columns)."""
    a = [list(row) for row in mat]
    v = [[1.0 if i == j else 0.0 for j in range(3)] for i in range(3)]
    for _ in range(50):
        p, q = 0, 1
        max_off = abs(a[0][1])
        for (i, j) in ((0, 2), (1, 2)):
            if abs(a[i][j]) > max_off:
                p, q = i, j
                max_off = abs(a[i][j])
        if max_off < 1e-24:
            break
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        theta = 0.5 * math.atan2(2.0 * apq, aqq - app)
        c, s = math.cos(theta), math.sin(theta)
        for k in range(3):
            akp, akq = a[k][p], a[k][q]
            a[k][p] = c * akp - s * akq
            a[k][q] = s * akp + c * akq
        for k in range(3):
            apk, aqk = a[p][k], a[q][k]
            a[p][k] = c * apk - s * aqk
            a[q][k] = s * apk + c * aqk
        for k in range(3):
            vkp, vkq = v[k][p], v[k][q]
            v[k][p] = c * vkp - s * vkq
            v[k][q] = s * vkp + c * vkq
    vals = [a[0][0], a[1][1], a[2][2]]
    order = sorted(range(3), key=lambda i: vals[i])
    out_vals = [vals[i] for i in order]
    out_vecs = [[v[r][i] for r in range(3)] for i in order]
    return out_vals, out_vecs


def _live_mass_summary():
    items = _live_call("analyze_model", {"analysis_type": "mass_properties"})["cadState"]["features"]
    kv = {}
    for it in items:
        if isinstance(it, str) and "=" in it:
            k, val = it.split("=", 1)
            try:
                kv[k] = float(val)
            except ValueError:
                pass
    vol = kv["volume"]
    cg = [kv["cx"], kv["cy"], kv["cz"]]
    # tensor_* keys are standard physics inertia (off-diagonals already negated by server).
    I = [
        [kv["Ixx"], kv.get("tensor_Ixy", -kv["Ixy"]), kv.get("tensor_Ixz", -kv["Ixz"])],
        [kv.get("tensor_Ixy", -kv["Ixy"]), kv["Iyy"], kv.get("tensor_Iyz", -kv["Iyz"])],
        [kv.get("tensor_Ixz", -kv["Ixz"]), kv.get("tensor_Iyz", -kv["Iyz"]), kv["Izz"]],
    ]
    vals, vecs = _sym3x3_eigen(I)
    return {"volume": vol, "cg": cg, "I": I, "principal_values": vals, "principal_axes": vecs}


def _assert_mass_close(tc, before, after, vol_rel_tol=1e-6, cg_tol=1e-7):
    v_rel = abs(after["volume"] - before["volume"]) / before["volume"]
    tc.assertLess(v_rel, vol_rel_tol, f"volume rel diff {v_rel} (before={before['volume']}, after={after['volume']})")
    cg_d = math.sqrt(sum((a - b) ** 2 for a, b in zip(before["cg"], after["cg"])))
    tc.assertLess(cg_d, cg_tol, f"centroid shift {cg_d} m (before={before['cg']}, after={after['cg']})")
    return v_rel, cg_d


def _feature_name_of(resp):
    cd = resp.get("cadState") or {}
    feats = cd.get("features") or []
    for f in feats:
        if isinstance(f, str) and f and not f.startswith("{") and "=" not in f:
            return f
    for k in ("activeFeature", "featureName"):
        if isinstance(cd.get(k), str) and cd.get(k):
            return cd[k]
    raise AssertionError(f"no created feature name in response: {str(cd)[:300]}")


@unittest.skipUnless(LIVE_ENABLED, "set SW_LIVE_TEST=1 (and rebuilt executor on port 5011) for live SW tests")
class TestCrossCadP1LiveRoundtrip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        h = _http_get_json(LIVE_URL.rstrip("/") + "/health", timeout=10)
        if not h.get("comAttached"):
            raise unittest.SkipTest(f"SolidWorks not attached at {LIVE_URL}: {h}")
        cls._tmp = tempfile.mkdtemp(prefix="sw_p1_live_rt_")

    @classmethod
    def tearDownClass(cls):
        try:
            _live_call("close_document", {"save": False})
        except Exception:
            pass
        shutil.rmtree(getattr(cls, "_tmp", ""), ignore_errors=True)

    def _copy_sample(self, src_name, tag):
        dst = os.path.join(self._tmp, f"{tag}_{src_name}")
        if os.path.exists(dst):
            os.remove(dst)
        shutil.copy2(os.path.join(_SRC_SAMPLES, src_name), dst)
        _live_call("open_document", {"file_path": dst})
        return dst

    def test_14lu_3lu_linear_pattern_direction_last_instance_and_roundtrip(self):
        cases = [
            ("14lu", "14lu_smt_pin.SLDPRT", 7, 0.00125, -0.0075),
            ("3lu", "3lu_pin_pin_90_derece_pin_baglants.SLDPRT", 4, 0.00254, -0.00762),
        ]
        for tag, src_name, count, spacing, exp_z in cases:
            with self.subTest(sample=tag):
                path = self._copy_sample(src_name, tag)
                mass0 = _live_mass_summary()
                # Save-reload on a temp copy, then analyze features.
                reloaded_path = os.path.join(self._tmp, f"{tag}_reloaded.SLDPRT")
                _live_call("save_document", {"file_path": reloaded_path})
                _live_call("close_document", {"document": reloaded_path, "save": False})
                _live_call("open_document", {"file_path": reloaded_path})

                feats = _live_features(precision=12)
                lp_blocks = [f["linear_pattern"] for f in feats["features"]
                             if isinstance(f.get("linear_pattern"), dict)]
                self.assertTrue(lp_blocks, f"{tag}: no linear_pattern block read")
                blk = lp_blocks[0]
                self.assertEqual(blk["count"], count)
                self.assertAlmostEqual(blk["spacing"], spacing, places=12)
                self.assertEqual(blk["direction"], "z")
                self.assertTrue(blk["flip"])
                self.assertEqual(blk["direction_vec"], [0.0, 0.0, -1.0])
                self.assertAlmostEqual(blk["last_instance_offset"][2], exp_z, places=12)
                self.assertAlmostEqual(blk["last_instance_offset"][0], 0.0, places=12)
                self.assertAlmostEqual(blk["last_instance_offset"][1], 0.0, places=12)

                ir = _live_auto_ir(feats)
                self.assertIsNotNone(ir.get("graph"), f"{tag} IR failed: {ir.get('verification')}")
                lp_nodes = [n for n in ir["graph"]["nodes"] if n["type"] == "linear_pattern"]
                self.assertEqual(len(lp_nodes), 1)
                lp = lp_nodes[0]
                self.assertEqual(lp["direction"], "z")
                self.assertTrue(lp.get("flip"))
                self.assertEqual(lp["count"], count)
                self.assertAlmostEqual(lp["spacing"], spacing, places=12)

                _live_call("open_new_part", {"close_previous": False})
                comp = compile_and_run(HttpExecutionPort(), ir["graph"])
                self.assertEqual(comp.status, "COMPLETED", comp.to_dict())
                m_re = _live_mass_summary()
                _assert_mass_close(self, mass0, m_re, vol_rel_tol=1e-6, cg_tol=1e-7)

                rf = _live_features(precision=12)
                rblk = [f["linear_pattern"] for f in rf["features"]
                        if isinstance(f.get("linear_pattern"), dict)][0]
                self.assertEqual(rblk["direction_vec"], [0.0, 0.0, -1.0])
                # Last instance (index count-1) position relative to seed = last_instance_offset.
                self.assertAlmostEqual(rblk["last_instance_offset"][2], exp_z, places=12)
                self.assertEqual(rblk["count"], count)

    def test_0xyz_move_copy_body_roundtrip_centroid_and_principal_axes(self):
        path = self._copy_sample("ortabacakservotutucu0xyz.SLDPRT", "0xyz")
        mass0 = _live_mass_summary()
        feats = _live_features(precision=12)
        ir = _live_auto_ir(feats)
        self.assertIsNotNone(ir.get("graph"), f"0xyz IR failed: {ir.get('verification')}")
        mc_nodes = [n for n in ir["graph"]["nodes"] if n["type"] == "move_copy_body"]
        self.assertEqual(len(mc_nodes), 1)
        mc = mc_nodes[0]
        self.assertAlmostEqual(mc["rotate"][0], 0.0610865238, places=9)
        self.assertAlmostEqual(mc["rotate"][1], 0.0, places=12)
        self.assertAlmostEqual(mc["rotate"][2], 0.0, places=12)
        self.assertFalse(mc["copy"])
        self.assertEqual(mc["rot_origin"], [0.0, 0.0, 0.0])
        self.assertEqual(len(mc["bodies"]), 1)

        _live_call("open_new_part", {"close_previous": False})
        comp = compile_and_run(HttpExecutionPort(), ir["graph"])
        self.assertEqual(comp.status, "COMPLETED", comp.to_dict())
        m_re = _live_mass_summary()
        v_rel, cg_d = _assert_mass_close(self, mass0, m_re, vol_rel_tol=1e-6, cg_tol=1e-7)

        # Principal moments & principal axes of inertia (sorted by eigenvalue; axis sign is ± equivalent).
        b_vals, a_vals = mass0["principal_values"], m_re["principal_values"]
        for bv, av in zip(b_vals, a_vals):
            self.assertAlmostEqual(bv, av, delta=max(abs(bv) * 1e-5, 1e-13))
        min_dots = []
        for bv_axis, av_axis in zip(mass0["principal_axes"], m_re["principal_axes"]):
            dot = abs(sum(x * y for x, y in zip(bv_axis, av_axis)))
            min_dots.append(dot)
            self.assertGreater(dot, 0.999999, f"principal axis misaligned: |dot|={dot}")

        # Save the rebuild summary in temp dir log for inspection (not committed).
        with open(os.path.join(self._tmp, "0xyz_metrics.json"), "w", encoding="utf-8") as fh:
            json.dump({"vol_rel_err": v_rel, "cg_dist_m": cg_d,
                       "principal_values_before": b_vals, "principal_values_after": a_vals,
                       "principal_axis_abs_dots": min_dots,
                       "mass_before": {k: mass0[k] for k in ("volume", "cg")},
                       "mass_after": {k: m_re[k] for k in ("volume", "cg")}}, fh, indent=2)

    def test_loft_two_profiles_generate_save_reload_ir_and_rebuild(self):
        _live_call("open_new_part", {"close_previous": False})
        # Sketch 1 on Front Plane (circle r=4mm at origin).
        _live_call("create_sketch", {"plane": "Front Plane", "on_face": False})
        _live_call("add_sketch_entity", {"entity_type": "circle", "cx": 0.0, "cy": 0.0, "radius": 0.004})
        _live_call("exit_sketch")
        # Offset plane 20mm along +Z normal of Front Plane, sketch 2 circle r=2.5mm offset in X.
        pl = _live_call("add_reference_geometry", {
            "type": "plane", "ref_plane_name": "Front Plane", "offset": 0.02})
        pl_name = _feature_name_of(pl)
        _live_call("create_sketch", {"plane": pl_name, "on_face": False})
        _live_call("add_sketch_entity", {"entity_type": "circle", "cx": 0.002, "cy": 0.0, "radius": 0.0025})
        _live_call("exit_sketch")
        fs = _live_features(precision=12)
        sk_names = [f["name"] for f in fs["features"] if f.get("type") == "ProfileFeature"]
        self.assertGreaterEqual(len(sk_names), 2, sk_names)
        profs = sk_names[:2]
        _live_call("extrude_feature", {
            "feature_type": "loft", "profiles": json.dumps(profs),
            "start_tangency": "none", "end_tangency": "none"})

        saved = os.path.join(self._tmp, "loft_live_rt.SLDPRT")
        _live_call("save_document", {"file_path": saved})
        _live_call("close_document", {"document": saved, "save": False})
        _live_call("open_document", {"file_path": saved})

        m_before = _live_mass_summary()
        feats = _live_features(precision=12)
        ir = _live_auto_ir(feats)
        self.assertIsNotNone(ir.get("graph"), f"loft roundtrip IR failed: {ir.get('verification')}")
        loft_nodes = [n for n in ir["graph"]["nodes"] if n["type"] == "loft"]
        self.assertEqual(len(loft_nodes), 1)
        self.assertEqual(len(loft_nodes[0]["profiles"]), 2)
        # Clean ruled loft (no guides / no special tangency) must have NO unrecovered fields.
        self.assertFalse(ir["graph"].get("unrecovered_fields"), ir["graph"].get("unrecovered_fields"))

        _live_call("open_new_part", {"close_previous": False})
        comp = compile_and_run(HttpExecutionPort(), ir["graph"])
        self.assertEqual(comp.status, "COMPLETED", comp.to_dict())
        m_after = _live_mass_summary()
        _assert_mass_close(self, m_before, m_after, vol_rel_tol=1e-5, cg_tol=1e-6)

    def test_sweep_open_path_generate_save_reload_ir_and_rebuild(self):
        _live_call("open_new_part", {"close_previous": False})
        _live_call("create_sketch", {"plane": "Front Plane", "on_face": False})
        _live_call("add_sketch_entity", {"entity_type": "circle", "cx": 0.0, "cy": 0.0, "radius": 0.003})
        _live_call("exit_sketch")
        _live_call("create_sketch", {"plane": "Top Plane", "on_face": False})
        _live_call("add_sketch_entity", {
            "entity_type": "line", "x1": 0.0, "y1": 0.0, "x2": 0.03, "y2": 0.01})
        _live_call("exit_sketch")
        fs0 = _live_features(precision=12)
        sk_names = [f["name"] for f in fs0["features"] if f.get("type") == "ProfileFeature"]
        self.assertGreaterEqual(len(sk_names), 2, sk_names)
        prof_sk, path_sk = sk_names[0], sk_names[1]
        _live_call("extrude_feature", {
            "feature_type": "sweep", "operation": "boss",
            "path_sketch": path_sk, "sketch_name": prof_sk})

        saved = os.path.join(self._tmp, "sweep_live_rt.SLDPRT")
        _live_call("save_document", {"file_path": saved})
        _live_call("close_document", {"document": saved, "save": False})
        _live_call("open_document", {"file_path": saved})

        m_before = _live_mass_summary()
        feats = _live_features(precision=12)
        sw_blocks = [f["sweep"] for f in feats["features"] if isinstance(f.get("sweep"), dict)]
        self.assertTrue(sw_blocks and sw_blocks[0].get("path_sketch") == path_sk, sw_blocks)
        self.assertEqual(sw_blocks[0].get("profile_sketch"), prof_sk)
        ir = _live_auto_ir(feats)
        self.assertIsNotNone(ir.get("graph"), f"sweep roundtrip IR failed: {ir.get('verification')}")
        sw_nodes = [n for n in ir["graph"]["nodes"] if n["type"] == "sweep"]
        self.assertEqual(len(sw_nodes), 1)
        self.assertEqual(ir_schema.validate(ir["graph"]), [])
        self.assertFalse(ir["graph"].get("unrecovered_fields"), ir["graph"].get("unrecovered_fields"))

        _live_call("open_new_part", {"close_previous": False})
        comp = compile_and_run(HttpExecutionPort(), ir["graph"])
        self.assertEqual(comp.status, "COMPLETED", comp.to_dict())
        m_after = _live_mass_summary()
        _assert_mass_close(self, m_before, m_after, vol_rel_tol=1e-5, cg_tol=1e-6)


if __name__ == "__main__":
    unittest.main()
