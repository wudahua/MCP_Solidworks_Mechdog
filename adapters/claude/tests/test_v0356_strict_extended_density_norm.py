"""Offline regression tests for v0.34.4 feedback:
strict_extended / feature_level_strict inertia gates must use density-normalized inertia (I/rho)
when two documents report differing positive densities (e.g. 7800 vs 1000 kg/m^3), while still
disclosing density_mismatch=true(...) and failing closed on real geometric inertia errors.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

import server  # noqa: E402


def _run_mock_compare(
    *,
    geom_a: list[str],
    geom_b: list[str],
    mass_a: list[str],
    mass_b: list[str],
    faces_a: list[dict] | None = None,
    faces_b: list[dict] | None = None,
    detail: str = "summary",
    verification_policy: str = "strict_extended",
    ignore_zero_area_faces: bool = False,
    density_normalized: bool = False,
) -> str:
    mp_calls = 0

    def fake_call_raw(tool, params):
        nonlocal mp_calls
        if tool == "analyze_model":
            at = params.get("analysis_type")
            if at == "geometry":
                is_b = mp_calls >= 1
                return {"status": "COMPLETED", "cadState": {"features": geom_b if is_b else geom_a}}
            if at == "mass_properties":
                is_b = mp_calls >= 1
                mp_calls += 1
                return {"status": "COMPLETED", "cadState": {"features": mass_b if is_b else mass_a}}
            if at == "faces":
                is_b = mp_calls >= 2
                payload = {"faces": faces_b if is_b else faces_a}
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
        return {"status": "COMPLETED", "cadState": {"features": []}}

    with (
        mock.patch.object(server, "_compare_references", return_value=({"title": "A"}, {"title": "B"})),
        mock.patch.object(
            server,
            "_read_compare_identity",
            side_effect=[
                {"title": "A", "path": "A.SLDPRT", "sha256": None},
                {"title": "B", "path": "B.SLDPRT", "sha256": None},
            ],
        ),
        mock.patch.object(server, "_assert_distinct_compare_documents"),
        mock.patch.object(server, "_call_raw", side_effect=fake_call_raw),
    ):
        return server.compare_parts(
            "A.SLDPRT",
            "B.SLDPRT",
            detail=detail,
            verification_policy=verification_policy,
            ignore_zero_area_faces=ignore_zero_area_faces,
            density_normalized=density_normalized,
        )


class TestStrictExtendedDensityNormalization(unittest.TestCase):
    def test_end_shaft_zero_area_sliver_with_density_mismatch_passes(self) -> None:
        faces_common = [
            {"kind": "plane", "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.01},
        ]
        faces_a = faces_common + [
            {"kind": "bspline", "point": [0.001, 0, 0.005], "area": 0.0},
            {"kind": "bspline", "point": [0.002, 0, 0.006], "area": 0.0},
        ]
        out = _run_mock_compare(
            geom_a=["bodies=1", "faces=3", "edges=10", "vertices=8"],
            geom_b=["bodies=1", "faces=1", "edges=4", "vertices=4"],
            mass_a=[
                "volume=0.00100000", "surface_area=0.060000", "cx=0", "cy=0", "cz=0",
                "mass=7.8", "density=7800",
                "Ixx=0.00780000", "Iyy=0.00780000", "Izz=0.00780000",
                "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
            ],
            mass_b=[
                "volume=0.001000052", "surface_area=0.0600024", "cx=0", "cy=0", "cz=0",
                "mass=1.000052", "density=1000",
                "Ixx=0.001000087", "Iyy=0.001000087", "Izz=0.001000087",
                "Ixy=9.666e-10", "Ixz=0.0", "Iyz=0.0",
            ],
            faces_a=faces_a,
            faces_b=faces_common,
            detail="faces",
            verification_policy="strict_extended",
            ignore_zero_area_faces=True,
            density_normalized=False,
        )
        self.assertIn("verified_criteria=PASS_GEOMETRY_EQUIV_ZERO_AREA", out)
        self.assertIn("topo=ZERO_AREA_SLIVER_ONLY(2)", out)
        self.assertIn("inertia_diag=PASS", out)
        self.assertIn("inertia_prod=PASS", out)
        self.assertIn("norm_max_diag=0.0087%", out)
        self.assertIn("norm_max_prod=", out)
        self.assertIn(
            "density_mismatch=true(A=7800,B=1000,ratio=7.8000,inertia_gated_on=I/rho)",
            out,
        )

    def test_exact_topo_differing_density_proportional_products_passes(self) -> None:
        out = _run_mock_compare(
            geom_a=["bodies=1", "faces=6", "edges=12", "vertices=8"],
            geom_b=["bodies=1", "faces=6", "edges=12", "vertices=8"],
            mass_a=[
                "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0",
                "mass=8.5", "density=8500",
                "Ixx=0.085", "Iyy=0.085", "Izz=0.085",
                "Ixy=0.00085", "Ixz=0.0", "Iyz=0.0",
            ],
            mass_b=[
                "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0",
                "mass=1.0", "density=1000",
                "Ixx=0.01", "Iyy=0.01", "Izz=0.01",
                "Ixy=0.0001", "Ixz=0.0", "Iyz=0.0",
            ],
            verification_policy="strict_extended",
            density_normalized=False,
        )
        self.assertIn("verified_criteria=PASS_STRICT_EXTENDED", out)
        self.assertIn("inertia_diag=PASS", out)
        self.assertIn("inertia_prod=PASS", out)
        self.assertIn(
            "density_mismatch=true(A=8500,B=1000,ratio=8.5000,inertia_gated_on=I/rho)",
            out,
        )

    def test_real_geometric_inertia_error_still_fails_closed(self) -> None:
        # Bad normalized diagonal inertia (>1%)
        out_diag = _run_mock_compare(
            geom_a=["bodies=1", "faces=6", "edges=12", "vertices=8"],
            geom_b=["bodies=1", "faces=6", "edges=12", "vertices=8"],
            mass_a=[
                "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0",
                "mass=7.8", "density=7800",
                "Ixx=0.078", "Iyy=0.078", "Izz=0.078",
                "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
            ],
            mass_b=[
                "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0",
                "mass=1.0", "density=1000",
                "Ixx=0.0105", "Iyy=0.01", "Izz=0.01",  # +5% after I/rho
                "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
            ],
            verification_policy="strict_extended",
        )
        self.assertIn("verified_criteria=FAIL", out_diag)
        self.assertIn("inertia_diag=FAIL", out_diag)
        self.assertIn("density_mismatch=true(A=7800,B=1000,ratio=7.8000,inertia_gated_on=I/rho)", out_diag)

        # Bad normalized product of inertia (>1e-4 kg*m^2)
        out_prod = _run_mock_compare(
            geom_a=["bodies=1", "faces=6", "edges=12", "vertices=8"],
            geom_b=["bodies=1", "faces=6", "edges=12", "vertices=8"],
            mass_a=[
                "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0",
                "mass=7.8", "density=7800",
                "Ixx=0.078", "Iyy=0.078", "Izz=0.078",
                "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
            ],
            mass_b=[
                "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0",
                "mass=1.0", "density=1000",
                "Ixx=0.01", "Iyy=0.01", "Izz=0.01",
                "Ixy=5e-5", "Ixz=0.0", "Iyz=0.0",  # 3.9e-4 > 1e-4 after * 7.8
            ],
            verification_policy="strict_extended",
        )
        self.assertIn("verified_criteria=FAIL", out_prod)
        self.assertIn("inertia_prod=FAIL", out_prod)

    def test_same_density_omits_density_mismatch_flag(self) -> None:
        out = _run_mock_compare(
            geom_a=["bodies=1", "faces=6", "edges=12", "vertices=8"],
            geom_b=["bodies=1", "faces=6", "edges=12", "vertices=8"],
            mass_a=[
                "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0",
                "mass=1.0", "density=1000",
                "Ixx=0.01", "Iyy=0.01", "Izz=0.01",
                "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
            ],
            mass_b=[
                "volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0",
                "mass=1.0", "density=1000",
                "Ixx=0.01", "Iyy=0.01", "Izz=0.01",
                "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
            ],
            verification_policy="strict_extended",
        )
        self.assertIn("verified_criteria=PASS_STRICT_EXTENDED", out)
        self.assertNotIn("density_mismatch", out)

    def test_contract_and_docs_note_density_normalized_strict_extended(self) -> None:
        schema = json.loads(
            (REPO_ROOT / "cad-planner" / "contracts" / "analysis-artifact.schema.json").read_text(encoding="utf-8")
        )
        self.assertIn("I/ρ", schema["verified_definition"])
        self.assertIn("density_mismatch=true", schema["verified_definition"])

        recipe_text = (REPO_ROOT / "cad-planner" / "recipe-usage.md").read_text(encoding="utf-8")
        self.assertIn("I/ρ", recipe_text)
        self.assertIn("density_mismatch=true", recipe_text)

        doc = server.compare_parts.__doc__ or ""
        self.assertIn("I/ρ", doc)
        self.assertIn("density_mismatch=true", doc)


if __name__ == "__main__":
    unittest.main()
