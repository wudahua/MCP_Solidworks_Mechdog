"""Offline positive & counterexample tests for Stage 2 (Durable Reference & Pre-Write Guard)."""
import copy
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from mcp.server.mcpserver.exceptions import ToolError

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_COMPILER_DIR = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_ADAPTER_DIR, _COMPILER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
from pycompiler import durable_reference as dr  # noqa: E402

_EXEC_ROOT = Path(_REPO_ROOT) / "execution" / "solidworks" / "SolidworksExecution"


def _make_evidence(
    *,
    width: float = 0.04,
    depth: float = 0.025,
    split_top_face: bool = False,
    delete_top_face: bool = False,
    owner_name: str = "Boss-Extrude1",
):
    owner = {"name": owner_name, "type": "Extrusion"}
    faces = [
        {
            "i": 0, "errors": [], "kind": "plane", "owner": owner,
            "normal": [0.0, 0.0, -1.0], "area": width * 0.03, "point": [0.0, 0.0, 0.0],
            "adjacent_normals": [[1.0, 0.0, 0.0], [-1.0, 0.0, 0.0]], "adjacent_indices": [1, 2],
        },
        {
            "i": 1, "errors": [], "kind": "plane", "owner": owner,
            "normal": [1.0, 0.0, 0.0], "area": 0.03 * depth, "point": [width / 2, 0.0, depth / 2],
            "adjacent_normals": [[0.0, 0.0, -1.0]], "adjacent_indices": [0],
        },
        {
            "i": 2, "errors": [], "kind": "plane", "owner": owner,
            "normal": [-1.0, 0.0, 0.0], "area": 0.03 * depth, "point": [-width / 2, 0.0, depth / 2],
            "adjacent_normals": [[0.0, 0.0, -1.0]], "adjacent_indices": [0],
        },
    ]
    if not delete_top_face:
        top_face = {
            "i": 3, "errors": [], "kind": "plane", "owner": owner,
            "normal": [0.0, 0.0, 1.0], "area": width * 0.03, "point": [0.0, 0.0, depth],
            "adjacent_normals": [[1.0, 0.0, 0.0], [-1.0, 0.0, 0.0]], "adjacent_indices": [1, 2],
        }
        faces.append(top_face)
        if split_top_face:
            twin = copy.deepcopy(top_face)
            twin["i"] = 4
            twin["point"] = [0.001, 0.0, depth]
            faces.append(twin)

    edges = [
        {
            "i": 0, "errors": [], "kind": "line",
            "start": [width / 2, -0.015, depth], "end": [width / 2, 0.015, depth],
            "direction": [0.0, 1.0, 0.0], "point": [width / 2, 0.0, depth], "length": 0.03,
            "owner": {"name": f"{owner_name}|{owner_name}", "type": "Extrusion|Extrusion"},
            "adjacent_owners": [owner, owner],
            "adjacent_normals": [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0] if not delete_top_face else [0.0, 0.0, -1.0]],
            "adjacent_indices": [1, 3 if not delete_top_face else 0],
        }
    ]
    raw_faces = [
        {"i": f["i"], "planar": True, "area": f["area"], "normal": f["normal"], "point": f["point"]}
        for f in faces
    ]
    raw_edges = [
        {"i": e["i"], "start": e["start"], "end": e["end"], "mid": e["point"]}
        for e in edges
    ]
    topology = {"faces": faces, "edges": edges}
    payload = json.dumps(topology, separators=(",", ":"))
    snap_sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return {
        "schema_version": "r8-evidence/1",
        "complete": True,
        "field_status": "extracted",
        "provenance_scope": "current_face_owner; edge_adjacent_owner_pair",
        "face_count": len(faces),
        "edge_count": len(edges),
        "faces": faces,
        "edges": edges,
        "raw_faces": raw_faces,
        "raw_edges": raw_edges,
        "snapshot_payload": payload,
        "binding": {
            "server_instance": "srv-stage2",
            "state_version": 5,
            "document_id": "doc-guid-1",
            "path": r"C:\tmp\part.SLDPRT",
            "title": "part.SLDPRT",
            "configuration": "Default",
            "solidworks_version": "32.4.0",
            "update_stamp": 100,
            "units": "m",
            "coordinate_system": "model",
            "snapshot_sha256": snap_sha,
            "source_sha256": "b" * 64,
        },
    }


def _face_request(source_ev, target_depth=0.025, target_width=0.04, owner_name="Boss-Extrude1"):
    owner = {"name": owner_name, "type": "Extrusion"}
    src_c = {
        "owner": owner,
        "direction": [0.0, 0.0, 1.0],
        "point_ranges": [[-0.05, 0.05], [-0.05, 0.05], [0.020, 0.030]],
        "measure_range": [0.0005, 0.005],
        "adjacent_normals": [[1.0, 0.0, 0.0], [-1.0, 0.0, 0.0]],
    }
    tgt_c = copy.deepcopy(src_c)
    tgt_c["point_ranges"][2] = [target_depth - 0.005, target_depth + 0.005]
    tgt_c["measure_range"] = [target_width * 0.02, target_width * 0.04]
    return {
        "schema_version": "r8-request/1",
        "entity_kind": "face",
        "role": "top_mounting_face",
        "source": source_ev,
        "source_index": 3,
        "source_constraints": src_c,
        "constraints": tgt_c,
    }


class Stage2DurableReferenceTests(unittest.TestCase):
    def test_csharp_reference_identity_and_guard_contracts(self):
        id_src = (_EXEC_ROOT / "Infrastructure" / "ReferenceDocumentIdentity.cs").read_text(encoding="utf-8")
        self.assertIn("Guid.NewGuid()", id_src)
        self.assertIn("compareObjects(_document, document)", id_src)

        ref_src = (_EXEC_ROOT / "Services" / "SolidWorksService.Reference.cs").read_text(encoding="utf-8")
        self.assertIn("GetBodies2((int)swBodyType_e.swSolidBody, false)", ref_src)
        self.assertIn("BuildFaceJson(face, i)", ref_src)
        self.assertIn("BuildEdgeJson(edge, i)", ref_src)
        self.assertIn("CheckReferenceGuard", ref_src)
        self.assertIn("ActiveSketch != null", ref_src)

        # Guard must run BEFORE auto-exiting active sketch in both CreateSketch and AddEdgeFeature
        sketch_src = (_EXEC_ROOT / "Services" / "SolidWorksService.Sketch.cs").read_text(encoding="utf-8")
        self.assertLess(sketch_src.index("CheckReferenceGuard(p, modelDoc)"), sketch_src.index("InsertSketch(true)"))
        feat_src = (_EXEC_ROOT / "Services" / "SolidWorksService.Features.cs").read_text(encoding="utf-8")
        add_edge_slice = feat_src[feat_src.index("public ExecutionResponse AddEdgeFeature"):]
        self.assertLess(add_edge_slice.index("CheckReferenceGuard(p, modelDoc)"), add_edge_slice.index("InsertSketch(true)"))

    def test_resolve_face_positive_unchanged_and_resized(self):
        src = _make_evidence(width=0.04, depth=0.025)
        req = _face_request(src, target_depth=0.040, target_width=0.06)
        resized = _make_evidence(width=0.06, depth=0.040)
        res = dr.resolve_reference(req, resized)
        self.assertEqual(res["status"], "RESOLVED")
        self.assertEqual(res["selected"], {"entity_kind": "face", "index": 3})

    def test_split_ambiguity_returns_ambiguous_and_executes_zero_writes(self):
        src = _make_evidence()
        split = _make_evidence(split_top_face=True)
        req = _face_request(src)
        port = mock.Mock()
        out = dr.execute_reference(port, req, split, "create_sketch", {"plane": ""})
        self.assertEqual(out["resolution"]["status"], "AMBIGUOUS")
        self.assertIsNone(out["execution"])
        port.execute.assert_not_called()

    def test_deleted_target_wrong_owner_and_tampered_snapshot_are_unresolved(self):
        src = _make_evidence()
        req = _face_request(src)

        deleted = _make_evidence(delete_top_face=True)
        self.assertEqual(dr.resolve_reference(req, deleted)["status"], "UNRESOLVED")

        wrong_owner = _make_evidence(owner_name="OtherExtrude")
        self.assertEqual(dr.resolve_reference(req, wrong_owner)["status"], "UNRESOLVED")

        tampered = _make_evidence()
        tampered["binding"]["snapshot_sha256"] = "0" * 64
        self.assertEqual(dr.resolve_reference(req, tampered)["status"], "UNRESOLVED")

        incomplete_raw = _make_evidence()
        incomplete_raw["raw_faces"].pop()
        self.assertEqual(dr.resolve_reference(req, incomplete_raw)["status"], "UNRESOLVED")

    def test_mcp_resolve_durable_reference_and_guard_forwarding(self):
        src = _make_evidence()
        req = _face_request(src)
        raw_out = server.resolve_durable_reference(json.dumps(req), json.dumps(src))
        parsed = json.loads(raw_out)
        self.assertEqual(parsed["status"], "RESOLVED")
        self.assertEqual(parsed["selected"], {"entity_kind": "face", "index": 3})
        self.assertEqual(parsed["reference_guard"], src["binding"])

        # Malformed reference_guard_json fails closed with ToolError
        with self.assertRaises(ToolError) as ctx:
            server.create_sketch(on_face=True, face_index=3, reference_guard_json="{bad-json")
        self.assertIn("INVALID_PARAMETER", str(ctx.exception))

        with self.assertRaises(ToolError) as ctx2:
            server.add_edge_feature(feature_type="chamfer", radius_or_distance=0.001, edge_indices="[0]", reference_guard_json="[]")
        self.assertIn("INVALID_PARAMETER", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
