import json
import os
import sys
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_CLAUDE_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.abspath(os.path.join(_CLAUDE_DIR, "..", ".."))
_COMPILER_DIR = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_CLAUDE_DIR, _COMPILER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
from pycompiler.ir_schema import validate  # noqa: E402
from pycompiler.resolver import resolve_component_entity_by_anchor  # noqa: E402


class TestV0913SixCriteriaMateAnchors(unittest.TestCase):
    def test_set_and_origin_anchors_validate_and_resolve_zero_rpc(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "c1",
                    "type": "component",
                    "source": {"path": "a.SLDPRT"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                },
                {
                    "id": "c2",
                    "type": "component",
                    "source": {"path": "b.SLDPRT"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.05, 0, 0, 1],
                },
                {
                    "id": "m1",
                    "type": "mate",
                    "mate_type": "lock",
                    "sides": [
                        {"component": "c1", "anchor": {"kind": "set"}},
                        {"component": "c2", "anchor": {"kind": "set"}},
                    ],
                },
                {
                    "id": "m2",
                    "type": "mate",
                    "mate_type": "distance",
                    "value": 0.05,
                    "sides": [
                        {"component": "@assembly", "anchor": {"kind": "origin"}},
                        {"component": "c2", "anchor": {"kind": "origin"}},
                    ],
                },
            ],
        }
        self.assertEqual(validate(graph), [])

        # @assembly with kind='set' must be rejected
        bad = json.loads(json.dumps(graph))
        bad["nodes"][2]["sides"][0]["component"] = "@assembly"
        self.assertTrue(any("not '@assembly'" in e for e in validate(bad)))

        class ExplodingPort:
            def execute(self, *args, **kwargs):
                raise AssertionError("set/origin anchor must resolve with zero RPCs")

        self.assertEqual(
            resolve_component_entity_by_anchor(ExplodingPort(), 1, "a-1", {"kind": "set"}),
            ("set", 0),
        )
        self.assertEqual(
            resolve_component_entity_by_anchor(ExplodingPort(), 1, "a-1", {"kind": "origin"}),
            ("origin", 0),
        )

    def test_compare_parts_strict_extended_pass_and_fail_on_inertia_prod(self):
        def _run_compare(prod_b):
            calls = []

            def fake_call_raw(tool, params):
                calls.append((tool, params))
                if tool == "analyze_model":
                    at = params.get("analysis_type")
                    if at == "geometry":
                        return {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=6", "edges=12", "vertices=8"]}}
                    if at == "mass_properties":
                        is_b = sum(1 for t, p in calls if t == "analyze_model" and p.get("analysis_type") == "mass_properties") == 2
                        ixy = prod_b if is_b else 0.0
                        return {
                            "status": "COMPLETED",
                            "cadState": {
                                "features": [
                                    "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0",
                                    "mass=1.0", "density=1000",
                                    "Ixx=0.01", "Iyy=0.01", "Izz=0.01",
                                    f"Ixy={ixy}", "Ixz=0", "Iyz=0",
                                ]
                            },
                        }
                return {"status": "COMPLETED", "cadState": {"features": []}}

            with (
                mock.patch.object(server, "_compare_references", return_value=({"title": "A"}, {"title": "B"})),
                mock.patch.object(server, "_read_compare_identity", side_effect=[{"title": "A", "path": "A.SLDPRT", "sha256": None}, {"title": "B", "path": "B.SLDPRT", "sha256": None}]),
                mock.patch.object(server, "_assert_distinct_compare_documents"),
                mock.patch.object(server, "_call_raw", side_effect=fake_call_raw),
            ):
                return server.compare_parts("A", "B", verification_policy="strict_extended")

        ok_out = _run_compare(1e-5)
        self.assertIn("verified_criteria=PASS_STRICT_EXTENDED", ok_out)
        self.assertIn("six_criteria: topo=PASS dV=PASS dA=PASS inertia_diag=PASS inertia_prod=PASS body_volumes=PASS", ok_out)

        fail_out = _run_compare(5e-4)  # > 1e-4 threshold
        self.assertIn("verified_criteria=FAIL", fail_out)
        self.assertIn("inertia_prod=FAIL", fail_out)

    def test_compare_assemblies_configurable_tolerance_and_mate_detail_full(self):
        comps_a = [{"name": "P-1", "path": "C:\\a\\P.SLDPRT", "config": "Default", "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1]}]
        comps_b = [{"name": "P-1", "path": "C:\\b\\P.SLDPRT", "config": "默认", "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 5e-6, 0.0, 0.0, 1]}]
        mates_a = [{"name": "D1", "type": "distance", "alignment": "aligned", "value": 0.02, "entities": [{"kind": "plane"}, {"kind": "origin"}]}]
        mates_b = [{"name": "D1", "type": "distance", "alignment": "aligned", "value": 0.020001, "entities": [{"kind": "plane"}, {"kind": "origin"}]}]
        mass_feats = ["volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0"]

        def _run(pos_tol_m):
            seq = [
                {"status": "COMPLETED", "cadState": {"features": [json.dumps({"components": comps_a})]}},
                {"status": "COMPLETED", "cadState": {"features": [json.dumps({"mates": mates_a})]}},
                {"status": "COMPLETED", "cadState": {"features": mass_feats}},
                {"status": "COMPLETED", "cadState": {"features": [json.dumps({"components": comps_b})]}},
                {"status": "COMPLETED", "cadState": {"features": [json.dumps({"mates": mates_b})]}},
                {"status": "COMPLETED", "cadState": {"features": mass_feats}},
            ]
            with (
                mock.patch.object(server, "_compare_references", return_value=({"title": "A"}, {"title": "B"})),
                mock.patch.object(server, "_read_compare_identity", side_effect=[{"title": "A", "path": "A.SLDASM", "sha256": None}, {"title": "B", "path": "B.SLDASM", "sha256": None}]),
                mock.patch.object(server, "_assert_distinct_compare_documents"),
                mock.patch.object(server, "_call_raw", side_effect=seq),
            ):
                return server.compare_assemblies("A", "B", pos_tol_m=pos_tol_m, mate_detail="full")

        strict_res = _run(1e-6)
        self.assertIn("verified_criteria=FAIL", strict_res)
        self.assertIn("mate_detail: paired=1/1 exact_type_align_kind=1 align_match=1 entity_kind_mismatch=0", strict_res)

        relaxed_res = _run(1e-5)
        self.assertIn("verified_criteria=PASS", relaxed_res)


if __name__ == "__main__":
    unittest.main()
