"""v0.21.0 offline unit tests:
1. P1-10: resume=True component idempotency in pycompiler/compiler.py.
2. P1-3b/c: compare_parts(congruence_check="coincidence_transform") + C# CheckCoincidence wiring.
3. P1-2: quiddity_adapter.py explicit frame, duplicate hole dedup, snap_tol discriminator,
   and pycompiler/resolver.py snap_tol-without-discriminator diagnostic note.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "adapters" / "claude"))
sys.path.insert(0, str(ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(ROOT / "cad-planner"))

import server  # noqa: E402
from pycompiler import compiler, resolver  # noqa: E402
from pycompiler.errors import FeatureError  # noqa: E402
from step_reverse import quiddity_adapter  # noqa: E402


class _MockResumePort:
    def __init__(self, existing_components):
        self.sv = 10
        self.existing_components = existing_components
        self.calls = []

    def get_state(self):
        return self.sv

    def execute(self, tool, params, sv):
        self.calls.append((tool, params))
        if tool == "analyze_assembly":
            payload = {"components": self.existing_components}
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"documentType": "ASSEMBLY", "features": [json.dumps(payload)]},
            }
        if tool == "insert_component":
            self.sv += 1
            stem = os.path.splitext(os.path.basename(params.get("file_path") or "Part"))[0]
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"documentType": "ASSEMBLY", "features": [f"{stem}-1"]},
            }
        self.sv += 1
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"documentType": "ASSEMBLY", "features": []},
        }


class TestV0210ResumeIdempotency(unittest.TestCase):
    def test_resume_skips_already_inserted_uncheckpointed_component(self):
        graph = {
            "ir_version": "0.1",
            "units": "meters",
            "kind": "assembly",
            "nodes": [
                {
                    "id": "c1",
                    "type": "component",
                    "source": {"path": r"C:\parts\Bracket.SLDPRT"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1.0],
                },
                {
                    "id": "c2",
                    "type": "component",
                    "source": {"path": r"C:\parts\Bolt.SLDPRT"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.05, 0.0, 0.0, 1.0],
                },
                {
                    "id": "c3",
                    "type": "component",
                    "source": {"path": r"C:\parts\Washer.SLDPRT"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.10, 0.0, 0.0, 1.0],
                },
            ],
        }
        norm_graph = compiler.normalize_crosscad_ir(graph)
        graph_sha = hashlib.sha256(
            json.dumps(norm_graph, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        # Live assembly already has Bracket-1 (checkpointed) AND Bolt-1 (inserted before crash, not checkpointed).
        port = _MockResumePort([
            {
                "name": "Bracket-1",
                "path": r"C:\parts\Bracket.SLDPRT",
                "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1.0],
            },
            {
                "name": "Bolt-1",
                "path": r"C:\parts\Bolt.SLDPRT",
                "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.05, 0.0, 0.0, 1.0],
            },
        ])

        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "asm.ckpt.json")
            with open(ckpt, "w", encoding="utf-8") as fh:
                json.dump({
                    "graph_sha256": graph_sha,
                    "completed_nodes": 1,
                    "total_nodes": 3,
                    "node_features": {"c1": "Bracket-1"},
                    "active_document": "Assem1",
                }, fh)

            res = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(res.status, "COMPLETED", msg=str(res.error))
            self.assertEqual(res.nodes_completed, 3)
            statuses = {e["id"]: e["status"] for e in res.node_log}
            self.assertEqual(statuses["c1"], "SKIPPED_RESUMED")
            self.assertEqual(statuses["c2"], "SKIPPED_IDEMPOTENT")
            self.assertEqual(statuses["c3"], "COMPLETED")
            # Only Washer.SLDPRT should have been inserted!
            inserts = [p for t, p in port.calls if t == "insert_component"]
            self.assertEqual(len(inserts), 1)
            self.assertIn("Washer.SLDPRT", inserts[0]["file_path"])
            feats_by_id = {e["id"]: e.get("feature_name") for e in res.node_log}
            self.assertEqual(feats_by_id.get("c2"), "Bolt-1")


class TestV0210CompareCongruence(unittest.TestCase):
    def test_compare_parts_congruence_upgrades_seam_vertex_only_diff(self):
        # doc_a: 1-11-10-10, doc_b: 1-11-10-0 (identical V/A, only periodic seam vertices differ)
        call_seq = {"geo": 0, "mass": 0}

        def fake_call_raw(tool, params):
            if tool == "analyze_model":
                at = params.get("analysis_type")
                if at == "geometry":
                    call_seq["geo"] += 1
                    verts = 10 if call_seq["geo"] == 1 else 0
                    return {
                        "status": "COMPLETED",
                        "cadState": {
                            "features": [
                                f"bodies=1", "faces=11", "edges=10", f"vertices={verts}"
                            ]
                        },
                    }
                if at == "mass_properties":
                    call_seq["mass"] += 1
                    return {
                        "status": "COMPLETED",
                        "cadState": {
                            "features": [
                                "volume=0.000100", "surface_area=0.015000",
                                "cx=0.0", "cy=0.0", "cz=0.0",
                            ]
                        },
                    }
            if tool == "check_coincidence":
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "features": [json.dumps({
                            "doc_a": "OrigPart",
                            "doc_b": "RebuiltPart",
                            "body_count_a": 1,
                            "body_count_b": 1,
                            "total_bodies": 1,
                            "matched_bodies": 1,
                            "congruent": True,
                            "max_translation_m": 0.0,
                            "all_identity_pose": True,
                        })]
                    },
                }
            raise AssertionError(f"unexpected tool call: {tool} {params}")

        with mock.patch.object(server, "_call_raw", side_effect=fake_call_raw), \
             mock.patch.object(server, "_compare_references", return_value=(
                 {"kind": "title", "value": "OrigPart"},
                 {"kind": "title", "value": "RebuiltPart"},
             )), \
             mock.patch.object(server, "_read_compare_identity", side_effect=[
                 {"title": "OrigPart", "path": "", "sha256": None},
                 {"title": "RebuiltPart", "path": "", "sha256": None},
             ]), \
             mock.patch.object(server, "_assert_distinct_compare_documents", return_value=None):
            out = server.compare_parts(
                "OrigPart", "RebuiltPart", congruence_check="coincidence_transform"
            )
            self.assertIn("verified_criteria=PASS_CONGRUENT", out)
            self.assertIn("coincidence_transform=CONGRUENT(matched=1/1, max_trans=0.000000m, identity=true)", out)
            self.assertIn("seam_vertex_only_congruent=true", out)


class TestV0210QuiddityAndResolver(unittest.TestCase):
    def test_quiddity_fillet_chamfer_always_emit_kind_with_snap_tol(self):
        rec = {
            "fillets": [
                {"radius": 2.0, "at": [10.0, 0.0, 5.0], "turned": True, "faces": [1]},
                {"radius": 3.0, "at": [0.0, 20.0, 5.0], "turned": False, "faces": [2]},
            ],
            "fillet_groups": [],
            "chamfers": [
                {"leg1": 1.5, "leg2": 1.5, "angle": 45.0, "at": [5.0, 5.0, 0.0], "turned": True},
                {"leg1": 1.0, "leg2": 1.0, "angle": 45.0, "at": [1.0, 2.0, 0.0]},
            ],
        }
        fnodes, cnodes = quiddity_adapter._extract_fillet_chamfer_nodes(rec)
        self.assertEqual(len(fnodes), 2)
        self.assertEqual(fnodes[0]["edges"][0]["kind"], "circle")
        self.assertEqual(fnodes[1]["edges"][0]["kind"], "line")
        self.assertEqual(len(cnodes), 2)
        self.assertEqual(cnodes[0]["edges"][0]["kind"], "circle")
        self.assertEqual(cnodes[1]["edges"][0]["kind"], "line")

    def test_quiddity_prismatic_dedups_holes_and_emits_explicit_frame(self):
        rec = {
            "plates": [{
                "thickness": 10.0,
                "z_lo": 0.0, "z_hi": 10.0,
                "body_key": [0.0, 0.0, 0.0, 50.0, 50.0, 10.0],
            }],
            "holes": [
                {"axis": [0, 1, 0], "location": [15.0, 0.0, 20.0], "diameter": 6.0, "depth": 10.0, "bottom": "through"},
                {"axis": [0, 1, 0], "location": [15.0, 10.0, 20.0], "diameter": 6.0, "depth": 10.0, "bottom": "through"},
            ],
        }
        nodes, _ = quiddity_adapter._build_prismatic_ir_nodes(rec, [], [])
        hole_sketches = [n for n in nodes if n["type"] == "sketch" and n["profile"][0]["kind"] == "circle"]
        self.assertEqual(len(hole_sketches), 1)
        sk = hole_sketches[0]
        self.assertEqual(sk["ref"]["datum"], "top")
        self.assertEqual(sk["frame"], {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]})

    def test_resolver_warns_when_snap_tol_lacks_discriminator(self):
        edges_payload = {
            "edges": [
                {"i": 0, "mid": [0.05, 0.0, 0.0], "start": [0.0, 0.0, 0.0], "end": [0.1, 0.0, 0.0], "kind": "line", "length": 0.1}
            ]
        }

        class _EdgePort:
            def execute(self, tool, params, sv):
                return {
                    "status": "COMPLETED",
                    "stateVersion": sv,
                    "cadState": {"features": [json.dumps(edges_payload)]},
                }

        with self.assertRaises(FeatureError) as ctx:
            resolver.resolve_edges_by_anchor(
                _EdgePort(),
                1,
                [{"near": [0.052, 0.0, 0.0], "snap_tol": 0.005}],
                node_id="f1",
            )
        self.assertEqual(ctx.exception.code, "REFERENCE_UNRESOLVED")
        self.assertIn("snap_tol=0.005 was ignored", str(ctx.exception))


class TestV0210CSharpWiring(unittest.TestCase):
    def test_csharp_check_coincidence_wired(self):
        tc = (ROOT / "execution/solidworks/SolidworksExecution/Controllers/ToolController.cs").read_text(encoding="utf-8")
        an = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn('case "check_coincidence":', tc)
        self.assertIn("public ExecutionResponse CheckCoincidence(ToolRequest request)", an)
        self.assertIn("GetCoincidenceTransform2", an)


if __name__ == "__main__":
    unittest.main()
