"""Offline unit tests for v0.15.0: Stage S5 high-order freeform surfaces (offset, extend, fill, boundary, delete_face)."""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", ".."))
_PYCOMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_ADAPTER_DIR, _PYCOMPILER_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from pycompiler import compiler as pycompiler, ir_schema, lowering  # noqa: E402
import server  # noqa: E402


class _FakeSurfacePort:
    def __init__(self):
        self.sv = 0
        self.calls = []

    def get_state(self):
        return {"stateVersion": self.sv, "activeDocument": "SurfPart"}

    def execute(self, tool, params, state_version):
        self.calls.append((tool, params))
        self.sv += 1
        name = f"{tool}_{self.sv}"
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"activeDocument": "SurfPart", "features": [name]},
        }


class StageS5SurfacesV0150Tests(unittest.TestCase):
    def test_validate_and_compile_all_5_stage_s5_nodes(self):
        g = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1", "type": "sketch", "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0}],
                },
                {
                    "id": "sk2", "type": "sketch", "ref": {"datum": "front", "offset": 0.03, "prefer_plane": True},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.01, "x2": 0.05, "y2": 0.01}],
                },
                {
                    "id": "sb1", "type": "surface_boundary",
                    "profiles": ["sk1", "sk2"],
                },
                {
                    "id": "so1", "type": "surface_offset",
                    "surface": "sb1", "distance": 0.005, "reversed": False,
                },
                {
                    "id": "se1", "type": "surface_extend",
                    "surface": "so1", "distance": 0.010, "extend_linear": True,
                },
                {
                    "id": "sk3", "type": "sketch", "ref": {"datum": "top"},
                    "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.04, "height": 0.04}],
                },
                {
                    "id": "sf1", "type": "surface_fill",
                    "boundaries": ["sk3"], "resolution": 3,
                },
                {
                    "id": "df1", "type": "delete_face",
                    "face_indices": [0], "option": "delete_and_patch",
                },
            ],
        }
        errs = ir_schema.validate(g)
        self.assertEqual(errs, [], f"Unexpected IR errors: {errs}")

        port = _FakeSurfacePort()
        res = pycompiler.compile_and_run(port, g)
        self.assertEqual(res.status, "COMPLETED", res.error)
        sf_calls = [(t, p) for t, p in port.calls if t in ("surface_feature", "surface_finish_feature")]
        ftypes = [p.get("feature_type") or p.get("operation") for _, p in sf_calls]
        self.assertEqual(ftypes, ["boundary", "offset", "extend", "fill", "delete_face"])

    def test_validation_rejects_invalid_stage_s5_nodes(self):
        g_bad = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "so_bad", "type": "surface_offset", "distance": -0.01},
                {"id": "se_bad", "type": "surface_extend", "distance": 0.0},
                {"id": "sf_bad", "type": "surface_fill"},
                {"id": "sb_bad", "type": "surface_boundary", "profiles": ["missing"]},
                {"id": "df_bad", "type": "delete_face", "face_indices": [], "option": "invalid_opt"},
            ],
        }
        errs = ir_schema.validate(g_bad)
        self.assertGreaterEqual(len(errs), 6, errs)

    def test_server_forwarding_stage_s5(self):
        captured = []

        def fake_call(tool, params):
            captured.append((tool, params))
            return "OK"

        with patch.object(server, "_call", side_effect=fake_call):
            server.surface_feature(feature_type="offset", distance=0.005, surface_body="Surface-1")
            server.surface_feature(feature_type="extend", distance=0.010, surface_body="Surface-1", extend_linear=True)
            server.surface_feature(feature_type="fill", boundaries='["Sketch1"]', resolution=4)
            server.surface_feature(feature_type="boundary", profiles='["Sketch1","Sketch2"]', direction2_curves='["3DSketch1"]')
            server.surface_finish_feature(operation="delete_face", face_indices="[0]", option="delete_and_fill")

        self.assertEqual(len(captured), 5)
        self.assertEqual(captured[0][1]["feature_type"], "offset")
        self.assertEqual(captured[1][1]["extend_linear"], True)
        self.assertEqual(captured[2][1]["boundaries"], '["Sketch1"]')
        self.assertEqual(captured[3][1]["direction2_curves"], '["3DSketch1"]')
        self.assertEqual(captured[4][1]["operation"], "delete_face")
        self.assertEqual(captured[4][1]["option"], "delete_and_fill")


if __name__ == "__main__":
    unittest.main()
