"""Offline unit tests for BUG-SW-P3-2: _evaluate_crosscad_tier topology metric prefix.

Drop into adapters/claude/tests/test_v0180_crosscad_tier_topology.py.
Automatically picked up by scripts/crosscad_offline_gate.py (unittest discover).
"""
import os
import sys
import unittest

REPO_ROOT = os.environ.get("SW_MCP_REPO_ROOT") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..")
)
ADAPTER_DIR = os.path.join(REPO_ROOT, "adapters", "claude")
if ADAPTER_DIR not in sys.path:
    sys.path.insert(0, ADAPTER_DIR)

import server  # noqa: E402


def _metric(name, status):
    return {"metric": name, "status": status, "expected": 1, "actual": 1}


class TestCrosscadTierTopologyPrefix(unittest.TestCase):
    def test_topology_only_fail_uses_prefixed_names(self):
        baseline = {}
        for key in ("topology.bodies", "topology.faces", "topology.edges", "topology.vertices"):
            report = {"metrics": [_metric("mass.volume_m3", "PASS"), _metric(key, "FAIL")]}
            tier, extra = server._evaluate_crosscad_tier(baseline, report, {}, None)
            self.assertEqual(tier, "geometry_equivalent", f"{key}: {tier} {extra}")

    def test_topology_only_fail_bare_names_still_supported(self):
        report = {"metrics": [_metric("mass.volume_m3", "PASS"), _metric("faces", "FAIL")]}
        tier, _ = server._evaluate_crosscad_tier({}, report, {}, None)
        self.assertEqual(tier, "geometry_equivalent")

    def test_all_pass_is_strict_topology_pass(self):
        report = {"metrics": [_metric("mass.volume_m3", "PASS"), _metric("topology.faces", "PASS")]}
        tier, _ = server._evaluate_crosscad_tier({}, report, {}, None)
        self.assertEqual(tier, "strict_topology_pass")

    def test_approximated_baseline_topology_fail_is_approximated(self):
        report = {"metrics": [_metric("topology.faces", "FAIL")]}
        tier, _ = server._evaluate_crosscad_tier({"approximated": True}, report, {}, None)
        self.assertEqual(tier, "approximated_geometry")

    def test_non_topology_fail_and_unknown_still_fail_closed(self):
        for m in (_metric("mass.volume_m3", "FAIL"), _metric("topology.faces", "UNKNOWN")):
            tier, _ = server._evaluate_crosscad_tier({}, {"metrics": [m]}, {}, None)
            self.assertEqual(tier, "failed")

    def test_extra_inertia_failure_still_fails(self):
        baseline = {"mass_properties": {"inertia_com_kg_m2": {"Ixx": 1.0, "Iyy": 1.0, "Izz": 1.0}}}
        tier, extra = server._evaluate_crosscad_tier(baseline, {"metrics": []}, {"Ixx": 2.0, "Iyy": 1.0, "Izz": 1.0}, None)
        self.assertEqual(tier, "failed")
        self.assertFalse(extra["inertia_diag_ok"])


if __name__ == "__main__":
    unittest.main()
