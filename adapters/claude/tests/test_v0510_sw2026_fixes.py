"""Offline tests for v0.5.10: SW2026 AddComponents3 ActivateDoc3, >300-face fast geometry, pre-overwrite upgrade version guard."""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


class V0510Sw2026FixesTest(unittest.TestCase):
    def test_assembly_write_restores_active_assembly_after_add_components3(self) -> None:
        cs = (ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.AssemblyWrite.cs").read_text(encoding="utf-8")
        add_idx = cs.index("asm.AddComponents3(")
        act_idx = cs.index("_solidWorks.ActivateDoc3(asmTitle,", add_idx)
        self.assertGreater(act_idx, add_idx)

    def test_analyze_geometry_guards_large_parts_over_300_faces(self) -> None:
        cs = (ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn("bool isLargePart = totalFaces > 300;", cs)
        self.assertIn("fastMode: isLargePart", cs)
        self.assertIn("face_type_census_skipped=large_part(faces={totalFaces})", cs)

    def test_upgrade_script_runs_version_gate_before_overwriting_bin_release(self) -> None:
        ps1 = (ROOT / "scripts" / "upgrade_mechdog.ps1").read_text(encoding="utf-8")
        gate_idx = ps1.index("VERSION MISMATCH (pre-overwrite gate)")
        extract_idx = ps1.index("Expand-Archive")
        copy_idx = ps1.index("Copy-Item -Path (Join-Path $ExecSrcDir")
        self.assertLess(gate_idx, extract_idx, "VERSION gate must run BEFORE Expand-Archive")
        self.assertLess(gate_idx, copy_idx, "VERSION gate must run BEFORE Copy-Item overwrites bin\\Release")

    def test_live_smoke_t9_asserts_assembly_active_after_insert(self) -> None:
        py_src = (ROOT / "scripts" / "live_smoke_suite.py").read_text(encoding="utf-8")
        self.assertIn('f"document={asm_doc}" in vs', py_src)


if __name__ == "__main__":
    unittest.main()
