#!/usr/bin/env python3
"""v0.17.5 Cross-CAD offline gate (R9 worktree cleanliness + full contract/unit suite).

Runs all core offline suites (adapter unittest discover, pycompiler, IR schema contract,
drawing contract, MCP tool schema contract) plus the v0.17.x Cross-CAD test modules,
and asserts that `git status --porcelain` is identical before and after the run.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

COMMANDS: list[tuple[str, list[str]]] = [
    (
        "adapters_unittest_discover",
        ["-m", "unittest", "discover", "-s", str(ROOT / "adapters" / "claude" / "tests"), "-p", "test_*.py"],
    ),
    (
        "test_compiler",
        [str(ROOT / "compiler/solidworks/pycompiler/tests/test_compiler.py")],
    ),
    (
        "test_ir_schema_contract",
        [str(ROOT / "compiler/solidworks/pycompiler/tests/test_ir_schema_contract.py")],
    ),
    (
        "test_draw_contract",
        [str(ROOT / "cad-planner/drawing/tests/test_draw_contract.py")],
    ),
    (
        "test_schema_contract",
        [str(ROOT / "adapters/claude/tests/test_schema_contract.py")],
    ),
    (
        "crosscad_batch1_v0170",
        [str(ROOT / "adapters/claude/tests/test_v0170_crosscad_batch1.py")],
    ),
    (
        "crosscad_batch2_v0171",
        [str(ROOT / "adapters/claude/tests/test_v0171_crosscad_batch2.py")],
    ),
    (
        "crosscad_polish_v0172",
        [str(ROOT / "adapters/claude/tests/test_v0172_crosscad_polish.py")],
    ),
    (
        "surface_fixes_v0173",
        [str(ROOT / "adapters/claude/tests/test_v0173_surface_fixes.py")],
    ),
    (
        "anchor_and_gate_v0175",
        [str(ROOT / "adapters/claude/tests/test_v0175_anchor_and_gate.py")],
    ),
    (
        "freeform_refs_v0180",
        [str(ROOT / "adapters/claude/tests/test_v0180_freeform_refs.py")],
    ),
    (
        "view_and_docs_v0181",
        [str(ROOT / "adapters/claude/tests/test_v0181_view_and_docs.py")],
    ),
    (
        "emergency_fixes_v0182",
        [str(ROOT / "adapters/claude/tests/test_v0182_emergency_fixes.py")],
    ),
    (
        "ux_polish_v0183",
        [str(ROOT / "adapters/claude/tests/test_v0183_ux_polish.py")],
    ),
    (
        "regression_fixes_v0184",
        [str(ROOT / "adapters/claude/tests/test_v0184_regression_fixes.py")],
    ),
    (
        "visual_and_compliance_v0190",
        [str(ROOT / "adapters/claude/tests/test_v0190_visual_and_compliance.py")],
    ),
    (
        "freeform_auto_ir_v0200",
        [str(ROOT / "adapters/claude/tests/test_v0200_freeform_auto_ir.py")],
    ),
    (
        "crosscad_p3_v0201",
        [str(ROOT / "adapters/claude/tests/test_v0201_crosscad_package_replay.py")],
    ),
    (
        "large_asm_and_multibody_v0202",
        [str(ROOT / "adapters/claude/tests/test_v0202_large_asm_and_multibody.py")],
    ),
    (
        "congruence_resume_quiddity_v0210",
        [str(ROOT / "adapters/claude/tests/test_v0210_congruence_resume_quiddity.py")],
    ),
    (
        "step_phase4_v0220",
        [str(ROOT / "adapters/claude/tests/test_v0220_step_phase4.py")],
    ),
    (
        "batch_freeform_multiview_v0230",
        [str(ROOT / "adapters/claude/tests/test_v0230_batch_freeform_multiview.py")],
    ),
    (
        "large_freeform_ps5_v0240",
        [str(ROOT / "adapters/claude/tests/test_v0240_large_freeform_ps5.py")],
    ),
    (
        "ps5_full_ir_closure_v0250",
        [str(ROOT / "adapters/claude/tests/test_v0250_ps5_full_ir_closure.py")],
    ),
    (
        "feat239_p0_precision_anchor_direction",
        [str(ROOT / "adapters/claude/tests/test_feat239_p0_precision_anchor_direction.py")],
    ),
    (
        "crosscad_p1_pattern_movecopy_roundtrip",
        [str(ROOT / "adapters/claude/tests/test_crosscad_p1_pattern_movecopy_roundtrip.py")],
    ),
    (
        "conic_and_tilted_plane_v0261",
        [str(ROOT / "adapters/claude/tests/test_v0261_conic_and_tilted_plane.py")],
    ),
    (
        "3d_surface_extrude_v0262",
        [str(ROOT / "adapters/claude/tests/test_v0262_3d_surface_extrude.py")],
    ),
    (
        "style_spline_and_netblend_edge_v0263",
        [str(ROOT / "adapters/claude/tests/test_v0263_style_spline_and_netblend_edge.py")],
    ),
    (
        "trim_extend_circular_sweep_v0264",
        [str(ROOT / "adapters/claude/tests/test_v0264_trim_extend_circular_sweep.py")],
    ),
    (
        "intersection_split_and_chained_knit_v0265",
        [str(ROOT / "adapters/claude/tests/test_v0265_intersection_split_and_chained_knit.py")],
    ),
    (
        "sheet_mirror_trim_and_boundary_v0266",
        [str(ROOT / "adapters/claude/tests/test_v0266_sheet_mirror_trim_and_boundary.py")],
    ),
    (
        "untrim_loft_split_and_d2_ordering_v0267",
        [str(ROOT / "adapters/claude/tests/test_v0267_untrim_loft_split_and_d2_ordering.py")],
    ),
    (
        "feedback_fixes_v0268",
        [str(ROOT / "adapters/claude/tests/test_v0268_feedback_fixes.py")],
    ),
    (
        "higher_accuracy_mass_and_safe_close_v0269",
        [str(ROOT / "adapters/claude/tests/test_v0269_higher_accuracy_mass_and_safe_close.py")],
    ),
    (
        "face_fillet_and_surface_trim_v02610",
        [str(ROOT / "adapters/claude/tests/test_v02610_face_fillet_and_surface_trim.py")],
    ),
    (
        "surface_fill_and_deep_knit_v02611",
        [str(ROOT / "adapters/claude/tests/test_v02611_surface_fill_and_deep_knit.py")],
    ),
    (
        "ps5_white_surface_edges_v02612",
        [str(ROOT / "adapters/claude/tests/test_v02612_ps5_white_surface_edges.py")],
    ),
    (
        "ps5_full_controller_v02613",
        [str(ROOT / "adapters/claude/tests/test_v02613_ps5_full_controller.py")],
    ),
    (
        "trim_fidelity_and_ps5_rework_v0270",
        [str(ROOT / "adapters/claude/tests/test_v0270_trim_fidelity_and_ps5_rework.py")],
    ),
    (
        "surface_convergence_and_offset_direction_v0271",
        [str(ROOT / "adapters/claude/tests/test_v0271_surface_convergence.py")],
    ),
    (
        "sw2026_feedback_fixes_v0272",
        [str(ROOT / "adapters/claude/tests/test_v0272_sw2026_feedback_fixes.py")],
    ),
    (
        "wave2_capabilities_v0280",
        [str(ROOT / "adapters/claude/tests/test_v0280_wave2_capabilities.py")],
    ),
    (
        "crosscad_m1_import_v0290",
        [str(ROOT / "adapters/claude/tests/test_v0290_crosscad_m1_import.py")],
    ),
    (
        "crosscad_m2_export_and_evidence_v0300",
        [str(ROOT / "adapters/claude/tests/test_v0300_crosscad_m2_export_and_evidence.py")],
    ),
    (
        "pr4_crosscad_consumer_v0311",
        [str(ROOT / "adapters/claude/tests/test_v0311_pr4_crosscad_consumer.py")],
    ),
    (
        "creo_ir_operation_receipts",
        [str(ROOT / "adapters/claude/tests/test_operation_receipts.py")],
    ),
    (
        "creo_ir_checkpoint_resume",
        [str(ROOT / "adapters/claude/tests/test_idempotent_checkpoint_resume.py")],
    ),
    (
        "creo_ir_fillet_policy",
        [str(ROOT / "adapters/claude/tests/test_fillet_policy_coverage.py")],
    ),
    (
        "creo_ir_face_and_readback",
        [str(ROOT / "adapters/claude/tests/test_face_resolver_and_readback.py")],
    ),
    (
        "creo_ir_mass_and_tight_bbox",
        [str(ROOT / "adapters/claude/tests/test_mass_and_tight_bbox.py")],
    ),
    (
        "creo_ir_package_patch_slicing",
        [str(ROOT / "adapters/claude/tests/test_ir_package_patch_and_slicing.py")],
    ),
    (
        "creo_ir_acceptance_helpers",
        [str(ROOT / "adapters/claude/tests/test_undercarriage_acceptance_helpers.py")],
    ),
    (
        "creo_ir_remaining_tasks_03_04_05_10",
        [str(ROOT / "adapters/claude/tests/test_sw_remaining_tasks_03_04_05_10.py")],
    ),
    (
        "step_industrial_fixes_v0330",
        [str(ROOT / "adapters/claude/tests/test_v0330_step_industrial_fixes.py")],
    ),
    (
        "pr25_catia_interop_v0340",
        [str(ROOT / "adapters/claude/tests/test_v0340_pr25_catia_interop.py")],
    ),
    (
        "p2a_assembly_metrics_v0340",
        [str(ROOT / "adapters/claude/tests/test_v0340_p2a_assembly_metrics.py")],
    ),
    (
        "p2b_profile13_calibration_v0340",
        [str(ROOT / "adapters/claude/tests/test_v0340_p2b_profile13_calibration.py")],
    ),
    (
        "feedback_fixes_v0332",
        [str(ROOT / "adapters/claude/tests/test_v0332_feedback_fixes.py")],
    ),
    (
        "sw2026_s09_and_benchmark_v0333",
        [str(ROOT / "adapters/claude/tests/test_v0333_sw2026_s09_and_benchmark.py")],
    ),
    (
        "profile13_l1_and_replay_v0350",
        [str(ROOT / "adapters/claude/tests/test_v0350_profile13_l1_and_replay.py")],
    ),
    (
        "helix_sweep_and_readback_v0350",
        [str(ROOT / "adapters/claude/tests/test_v0350_helix_sweep_and_readback.py")],
    ),
    (
        "surface_convergence_v0350",
        [str(ROOT / "adapters/claude/tests/test_v0350_surface_convergence.py")],
    ),
    (
        "basebody_reverse_and_guards_v0341",
        [str(ROOT / "adapters/claude/tests/test_v0351_basebody_reverse_and_guards.py")],
    ),
    (
        "crosscad_export_v14_v0357",
        [str(ROOT / "adapters/claude/tests/test_v0357_crosscad_export_v14.py")],
    ),
    (
        "export_v14_and_evaluator_v0352",
        [str(ROOT / "adapters/claude/tests/test_v0352_export_v14_and_evaluator.py")],
    ),
    (
        "surface_p0_p1_guards_v0354",
        [str(ROOT / "adapters/claude/tests/test_v0354_surface_p0_guards.py")],
    ),
    (
        "sw2026_watering_can_fixes_v0355",
        [str(ROOT / "adapters/claude/tests/test_v0355_sw2026_watering_can_fixes.py")],
    ),
    (
        "phase8_step1_v143_and_pkg_asm_v0360",
        [str(ROOT / "adapters/claude/tests/test_v0360_phase8_step1_v143_and_pkg_asm.py")],
    ),
    (
        "phase8_step82_sketch_intent_v0360",
        [str(ROOT / "adapters/claude/tests/test_v0360_phase8_step82_sketch_intent.py")],
    ),
    (
        "v0361_contract_and_mutual_trim_guards",
        [str(ROOT / "adapters/claude/tests/test_v0361_contract_and_mutual_trim_guards.py")],
    ),
    (
        "v0363_sandbox_rollback_and_contract_sync",
        [str(ROOT / "adapters/claude/tests/test_v0363_sandbox_rollback_and_contract_sync.py")],
    ),
    (
        "v0363_phase85_v144_leak_guards_and_sw_fixes",
        [str(ROOT / "adapters/claude/tests/test_v0363_phase85_v144_leak_guards_and_sw_fixes.py")],
    ),
    (
        "v0364_tracked_skateboard_fixes",
        [str(ROOT / "adapters/claude/tests/test_v0364_tracked_skateboard_fixes.py")],
    ),
    (
        "v0365_json_compat_and_p6_m2_fixes",
        [str(ROOT / "adapters/claude/tests/test_v0365_json_compat_and_p6_m2_fixes.py")],
    ),
    (
        "v0366_v146_package_verify_and_dof_audit",
        [str(ROOT / "adapters/claude/tests/test_v0366_v146_package_verify_and_dof_audit.py")],
    ),
    (
        "v0367_feedback_fixes",
        [str(ROOT / "adapters/claude/tests/test_v0367_feedback_fixes.py")],
    ),
    (
        "v15_profile_stage3",
        [str(ROOT / "adapters/claude/tests/test_v15_profile_stage3.py")],
    ),
    (
        "v0368_belt3_dangling_pkg_and_axis_point",
        [str(ROOT / "adapters/claude/tests/test_v0368_belt3_dangling_pkg_and_axis_point.py")],
    ),
]


def _porcelain(root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain=v1", "--untracked-files=all"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git status failed")
    return sorted(line for line in proc.stdout.splitlines() if line.strip())


def run_gate(*, json_out: Path | None = None) -> dict:
    is_git_repo = (ROOT / ".git").exists()
    before = _porcelain(ROOT) if is_git_repo else []
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"

    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    results: list[dict] = []
    started = time.monotonic()
    all_ok = True

    for name, args in COMMANDS:
        t0 = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-B", *args],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        ok = proc.returncode == 0
        all_ok = all_ok and ok
        tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-4:])
        results.append(
            {
                "name": name,
                "ok": ok,
                "returncode": proc.returncode,
                "duration_seconds": round(time.monotonic() - t0, 3),
                "summary_tail": tail,
            }
        )
        print(f"[{'PASS' if ok else 'FAIL'}] {name} ({time.monotonic() - t0:.2f}s)")
        if not ok:
            print(proc.stdout)
            print(proc.stderr, file=sys.stderr)

    single_proc_cmd = (
        ["-m", "pytest", "-q"]
        if importlib.util.find_spec("pytest") is not None
        else [
            "-c",
            (
                "import importlib.util, pathlib, sys, unittest\n"
                "root = pathlib.Path('.').resolve()\n"
                "suite = unittest.defaultTestLoader.discover(str(root / 'adapters/claude/tests'), pattern='test_*.py')\n"
                "res = unittest.TextTestRunner(verbosity=1).run(suite)\n"
                "if not res.wasSuccessful(): sys.exit(1)\n"
                "for rel in (\n"
                "    'compiler/solidworks/pycompiler/tests/test_compiler.py',\n"
                "    'compiler/solidworks/pycompiler/tests/test_ir_schema_contract.py',\n"
                "    'cad-planner/drawing/tests/test_draw_contract.py',\n"
                "):\n"
                "    p = root / rel\n"
                "    spec = importlib.util.spec_from_file_location(p.stem, p)\n"
                "    mod = importlib.util.module_from_spec(spec)\n"
                "    spec.loader.exec_module(mod)\n"
                "    for name, fn in sorted(vars(mod).items()):\n"
                "        if name.startswith('test_') and callable(fn):\n"
                "            fn()\n"
                "print('SINGLE_PROCESS_FALLBACK_OK')\n"
            ),
        ]
    )
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-B", *single_proc_cmd],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    ok = proc.returncode == 0
    all_ok = all_ok and ok
    tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-4:])
    results.append(
        {
            "name": "single_process_full_pytest",
            "ok": ok,
            "returncode": proc.returncode,
            "duration_seconds": round(time.monotonic() - t0, 3),
            "summary_tail": tail,
        }
    )
    print(f"[{'PASS' if ok else 'FAIL'}] single_process_full_pytest ({time.monotonic() - t0:.2f}s)")
    if not ok:
        print(proc.stdout)
        print(proc.stderr, file=sys.stderr)

    if is_git_repo:
        after = _porcelain(ROOT)
        before_set, after_set = set(before), set(after)
        worktree_unchanged = before == after
        results.append(
            {
                "name": "worktree_clean_after_tests",
                "ok": worktree_unchanged,
                "added": sorted(after_set - before_set),
                "removed": sorted(before_set - after_set),
                "preexisting_status_entries": len(before),
            }
        )
        print(f"[{'PASS' if worktree_unchanged else 'FAIL'}] worktree_clean_after_tests")
    else:
        worktree_unchanged = True
        results.append(
            {
                "name": "worktree_clean_after_tests",
                "ok": True,
                "skipped": "not_a_git_repo",
            }
        )
        print("[SKIP] worktree_clean_after_tests (not a git repository)")

    report = {
        "ok": all_ok and worktree_unchanged,
        "repo_root": str(ROOT),
        "sw_version": version,
        "python": sys.executable,
        "duration_seconds": round(time.monotonic() - started, 3),
        "steps": results,
    }
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps({"ok": report["ok"], "sw_version": version, "steps": len(results)}, ensure_ascii=False))
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()
    return 0 if run_gate(json_out=args.json_out)["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
