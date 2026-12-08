"""Offline tests for validate_ir and attach_ir hash/verification discipline."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER = os.path.dirname(_HERE)
if _ADAPTER not in sys.path:
    sys.path.insert(0, _ADAPTER)

import server  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402


def _graph():
    return {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "nodes": [{"id": "n1", "type": "box", "ref": {"datum": "top"},
                   "width": 0.1, "depth": 0.1, "height": 0.02}],
    }


def _front_plane():
    return {"ref": "Front Plane", "frame": {
        "origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}}


def _sketch_feature(name="草图1"):
    return {"name": name, "type": "ProfileFeature",
            "sketch": {"counts": {"line": 1}}, "plane": _front_plane()}


def _sketch_detail(segments):
    return {"name": "草图1", "plane": _front_plane(),
            "sketch": {"segments": segments}}


def _thin_tree(block, feature_type="ExtruThin"):
    return {"features": [
        {"name": "前视基准面", "type": "RefPlane"},
        _sketch_feature(),
        {"name": "薄壁1", "type": feature_type, "extrude": block},
    ]}


def _run_save_analysis(features, details):
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "part.SLDPRT"
        source.write_bytes(b"source")
        calls = []

        def fake_call(tool, params):
            calls.append((tool, dict(params)))
            if tool == "open_document":
                return {"status": "COMPLETED"}
            if tool == "verify_state":
                return {
                    "status": "COMPLETED",
                    "operationId": "op-verify",
                    "stateVersion": 1,
                    "server_instance": "test-server-1",
                    "cadState": {
                        "activeDocument": "part.SLDPRT",
                        "activeDocumentPath": str(source),
                        "activeConfiguration": "Default",
                        "is_dirty": False,
                        "solidworks_version": "32.4.0",
                        "update_stamp": 10,
                    },
                }
            if tool != "analyze_model":
                raise AssertionError("unexpected tool: " + tool)
            kind = params.get("analysis_type")
            if kind == "features":
                payload = json.dumps(features, ensure_ascii=False)
            elif kind == "mass_properties":
                payload = None
                items = ["volume=0.000001", "surface_area=0.001", "cx=0", "cy=0", "cz=0"]
            elif kind == "geometry":
                payload = None
                items = ["bodies=1", "faces=6", "edges=12", "vertices=8"]
            elif kind == "sketch":
                payload = json.dumps(details[params["name"]], ensure_ascii=False)
            else:
                raise AssertionError("unexpected analysis_type: " + str(kind))
            if payload is not None:
                items = [payload]
            return {"status": "COMPLETED", "cadState": {"features": items}}

        with mock.patch.object(server, "_call_raw", side_effect=fake_call):
            result = server.save_analysis(str(source))
        artifact = Path(tmp) / ".solidpilot" / "part.SLDPRT.analysis.json"
        return result, json.loads(artifact.read_text(encoding="utf-8")), calls


class IrToolTests(unittest.TestCase):
    def test_validate_ir_valid_and_invalid(self):
        valid = server.validate_ir(json.dumps(_graph()))
        self.assertIn("VALID", valid)
        self.assertIn("nodes=1", valid)
        invalid_graph = _graph()
        invalid_graph["nodes"][0]["width"] = -1
        invalid = server.validate_ir(json.dumps(invalid_graph))
        self.assertIn("INVALID", invalid)
        self.assertIn("width", invalid)
        self.assertIn("INVALID_JSON", server.validate_ir("{"))

    def test_attach_ir_writes_unverified_atomically_and_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "part.SLDPRT"
            source.write_bytes(b"source")
            artifact = Path(tmp) / "part.SLDPRT.analysis.json"
            original = {
                "identity": {
                    "source_path": str(source),
                    "source_hash": "sha256:" + hashlib.sha256(b"source").hexdigest(),
                },
                "document_type": "part",
                "ir": None,
            }
            artifact.write_text(json.dumps(original), encoding="utf-8")
            result = server.attach_ir(str(artifact), json.dumps(_graph()))
            self.assertIn("COMPLETED", result)
            self.assertTrue(Path(str(artifact) + ".bak").is_file())
            saved = json.loads(artifact.read_text(encoding="utf-8"))
            self.assertEqual(saved["ir"]["verification"]["status"], "unverified")
            self.assertEqual(saved["ir"]["graph"]["nodes"][0]["id"], "n1")
            self.assertEqual(saved["ir"]["ir_schema_version"], "0.8.0-mechdog-draft")

    def test_stale_source_and_type_mismatch_never_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "part.SLDPRT"
            source.write_bytes(b"changed")
            artifact = Path(tmp) / "part.analysis.json"
            original = {
                "identity": {
                    "source_path": str(source),
                    "source_hash": "sha256:" + hashlib.sha256(b"original").hexdigest(),
                },
                "document_type": "part",
                "ir": None,
            }
            artifact.write_text(json.dumps(original), encoding="utf-8")
            with self.assertRaises(ToolError) as ctx:
                server.attach_ir(str(artifact), json.dumps(_graph()))
            self.assertIn("SOURCE_STALE", str(ctx.exception))
            self.assertEqual(json.loads(artifact.read_text(encoding="utf-8")), original)
            self.assertFalse(Path(str(artifact) + ".bak").exists())

    def test_assembly_part_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "part.SLDPRT"
            source.write_bytes(b"source")
            artifact = Path(tmp) / "part.analysis.json"
            artifact.write_text(json.dumps({
                "identity": {"source_path": str(source),
                             "source_hash": "sha256:" + hashlib.sha256(b"source").hexdigest()},
                "document_type": "assembly",
                "ir": None,
            }), encoding="utf-8")
            with self.assertRaises(ToolError) as ctx:
                server.attach_ir(str(artifact), json.dumps(_graph()))
            self.assertIn("DOCUMENT_TYPE_MISMATCH", str(ctx.exception))

    def test_thin_ir_maps_all_extrude_modes_deterministically(self):
        line = {"kind": "line", "x1": -0.02, "y1": 0.0, "x2": 0.02, "y2": 0.0}
        for thin_type in ("one_direction", "opposite_direction", "mid_plane", "two_direction"):
            with self.subTest(thin_type=thin_type):
                block = {"end": "blind", "depth": 0.01, "thin": True,
                         "thin_type": thin_type, "thin_thickness": 0.002}
                if thin_type == "two_direction":
                    block.update(thin_thickness=0.001, thin_thickness2=0.002)
                reads = []
                ir = server.thin_ir_mapper.build_thin_ir(
                    _thin_tree(block),
                    lambda name: reads.append(name) or _sketch_detail([line]),
                    server._ir_validation_errors)
                self.assertEqual(ir["verification"]["status"], "unverified")
                self.assertEqual(ir["generator"]["kind"], "deterministic")
                self.assertEqual(reads, ["草图1"])
                nodes = ir["graph"]["nodes"]
                self.assertEqual([node["id"] for node in nodes], ["n1", "n2"])
                self.assertEqual(nodes[0]["frame"], _front_plane()["frame"])
                self.assertEqual(nodes[0]["profile"], [line])
                self.assertEqual(nodes[1]["operation"], "boss")
                for key in ("thin", "thin_type", "thin_thickness"):
                    self.assertEqual(nodes[1][key], block[key])
                self.assertEqual("thin_thickness2" in nodes[1], thin_type == "two_direction")

    def test_thin_ir_maps_normal_base_and_cut_circle(self):
        base_lines = [
            {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.04, "y2": 0.0},
            {"kind": "line", "x1": 0.04, "y1": 0.0, "x2": 0.04, "y2": 0.04},
            {"kind": "line", "x1": 0.04, "y1": 0.04, "x2": 0.0, "y2": 0.04},
            {"kind": "line", "x1": 0.0, "y1": 0.04, "x2": 0.0, "y2": 0.0},
        ]
        circle = {"kind": "arc/circle", "cx": 0.02, "cy": 0.02, "radius": 0.01}
        features = {"features": [
            _sketch_feature("草图1"),
            {"name": "拉伸1", "type": "Extrusion",
             "extrude": {"end": "blind", "depth": 0.02}},
            _sketch_feature("草图2"),
            {"name": "薄壁切除1", "type": "CutThin", "extrude": {
                "end": "blind", "depth": 0.01, "reversed": False, "thin": True,
                "thin_type": "mid_plane", "thin_thickness": 0.002}},
        ]}
        details = {"草图1": _sketch_detail(base_lines), "草图2": _sketch_detail([circle])}
        ir = server.thin_ir_mapper.build_thin_ir(
            features, lambda name: details[name], server._ir_validation_errors)
        self.assertEqual(ir["verification"]["status"], "unverified")
        nodes = ir["graph"]["nodes"]
        self.assertEqual(len(nodes), 4)
        self.assertEqual(nodes[1]["operation"], "boss")
        self.assertNotIn("thin", nodes[1])
        self.assertEqual(nodes[3]["operation"], "cut")
        self.assertIs(nodes[3]["reversed"], False)
        self.assertEqual(nodes[2]["profile"][0], {
            "kind": "circle", "cx": 0.02, "cy": 0.02, "diameter": 0.02})

    def test_thin_ir_revolve_uses_exact_construction_axis(self):
        segments = [
            {"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.02, "y2": 0.01},
            {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.01,
             "construction": True},
        ]
        features = {"features": [_sketch_feature(), {
            "name": "旋转薄壁1", "type": "RevolutionThin", "revolve": {
                "operation": "boss", "angle": 6.283185, "thin": True,
                "thin_type": "mid_plane", "thin_thickness": 0.002}}]}
        ir = server.thin_ir_mapper.build_thin_ir(
            features, lambda name: _sketch_detail(segments), server._ir_validation_errors)
        self.assertEqual(ir["verification"]["status"], "unverified")
        revolve = ir["graph"]["nodes"][1]
        self.assertEqual(revolve["axis"], {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.01})
        self.assertTrue(ir["graph"]["nodes"][0]["profile"][1]["construction"])

    def test_auto_ir_maps_ordinary_revolve_boss_and_cut_chain(self):
        segments = [
            {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.02, "y2": 0.0},
            {"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.02, "y2": 0.02},
            {"kind": "line", "x1": 0.02, "y1": 0.02, "x2": 0.01, "y2": 0.02},
            {"kind": "line", "x1": 0.01, "y1": 0.02, "x2": 0.01, "y2": 0.0},
            {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.02,
             "construction": True},
        ]
        features = {"features": [
            _sketch_feature("草图1"),
            {"name": "旋转1", "type": "Revolution", "revolve": {
                "operation": "boss", "angle": 6.283185, "revolve_type": "one_direction"}},
            _sketch_feature("草图2"),
            {"name": "切除旋转1", "type": "RevCut", "revolve": {
                "operation": "cut", "angle": 3.141593, "revolve_type": "one_direction"}},
        ]}
        details = {"草图1": _sketch_detail(segments), "草图2": _sketch_detail(segments)}
        ir = server.thin_ir_mapper.build_auto_ir(
            features, lambda name: details[name], server._ir_validation_errors)
        self.assertEqual(ir["verification"]["status"], "unverified")
        nodes = ir["graph"]["nodes"]
        self.assertEqual(len(nodes), 4)
        self.assertEqual([nodes[1]["operation"], nodes[3]["operation"]], ["boss", "cut"])
        self.assertEqual(nodes[1]["angle"], 6.283185)
        self.assertEqual(nodes[3]["angle"], 3.141593)
        for node in (nodes[1], nodes[3]):
            self.assertNotIn("thin", node)
            self.assertEqual(node["axis"], {
                "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.02})

    def test_save_analysis_persists_ordinary_revolve_ir(self):
        segments = [
            {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.01, "y2": 0.01},
            {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.01,
             "construction": True},
        ]
        features = {"features": [_sketch_feature(), {
            "name": "旋转1", "type": "Revolution", "revolve": {
                "operation": "boss", "angle": 6.283185, "revolve_type": "one_direction"}}]}
        result, artifact, calls = _run_save_analysis(features, {"草图1": _sketch_detail(segments)})
        self.assertIn("ir=unverified", result)
        self.assertIn("ir_nodes=2", result)
        node = artifact["ir"]["graph"]["nodes"][1]
        self.assertEqual(node["operation"], "boss")
        self.assertNotIn("thin", node)
        self.assertEqual(server._ir_validation_errors(artifact["ir"]["graph"]), [])
        self.assertEqual([call[1].get("analysis_type") for call in calls].count("sketch"), 1)

    def test_auto_ir_rejects_unsupported_revolve_directions(self):
        line = {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.01, "y2": 0.01}
        axis = {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.01,
                "construction": True}
        for revolve_type, reversed_flag in (
                ("mid_plane", False), ("two_direction", False), ("one_direction", True)):
            with self.subTest(revolve_type=revolve_type, reversed=reversed_flag):
                block = {"operation": "boss", "angle": 3.141593,
                         "revolve_type": revolve_type}
                if reversed_flag:
                    block["reversed"] = True
                features = {"features": [_sketch_feature(), {
                    "name": "旋转1", "type": "Revolution", "revolve": block}]}
                ir = server.thin_ir_mapper.build_auto_ir(
                    features, lambda name: _sketch_detail([line, axis]),
                    server._ir_validation_errors)
                self.assertIsNone(ir["graph"])
                self.assertEqual(ir["verification"]["status"], "failed")
                self.assertEqual(ir["verification"]["detail"]["reason"], "VOCABULARY_GAP")
                self.assertIn("only non-reversed one-direction",
                              ir["verification"]["detail"]["missing"][0])

    def test_save_analysis_persists_complete_unverified_thin_ir(self):
        line = {"kind": "line", "x1": -0.02, "y1": 0.0, "x2": 0.02, "y2": 0.0}
        features = _thin_tree({"end": "blind", "depth": 0.01, "thin": True,
                               "thin_type": "mid_plane", "thin_thickness": 0.002})
        result, artifact, calls = _run_save_analysis(features, {"草图1": _sketch_detail([line])})
        self.assertIn("ir=unverified", result)
        self.assertIn("ir_nodes=2", result)
        self.assertEqual(artifact["ir"]["verification"]["status"], "unverified")
        self.assertEqual(server._ir_validation_errors(artifact["ir"]["graph"]), [])
        self.assertEqual([call[1].get("analysis_type") for call in calls].count("sketch"), 1)

    def test_thin_ir_failure_is_closed_and_non_thin_stays_null(self):
        features = _thin_tree({"end": "blind", "depth": 0.01, "thin": True,
                               "thin_type": "mid_plane", "thin_thickness": 0.002})
        features["features"].append({"name": "圆角1", "type": "Fillet"})
        line = {"kind": "line", "x1": -0.02, "y1": 0.0, "x2": 0.02, "y2": 0.0}
        result, artifact, _ = _run_save_analysis(features, {"草图1": _sketch_detail([line])})
        self.assertIn("ir=failed", result)
        self.assertIn("ir_nodes=0", result)
        self.assertIsNone(artifact["ir"]["graph"])
        verification = artifact["ir"]["verification"]
        self.assertEqual(verification["status"], "failed")
        self.assertEqual(verification["detail"]["reason"], "VOCABULARY_GAP")
        self.assertIn("圆角1", verification["detail"]["missing"][0])

        ordinary = {"features": [_sketch_feature(), {
            "name": "拉伸1", "type": "Extrusion",
            "extrude": {"end": "blind", "depth": 0.02}}]}
        result, artifact, calls = _run_save_analysis(ordinary, {})
        self.assertNotIn("ir=", result)
        self.assertIsNone(artifact["ir"])
        self.assertFalse(any(call[1].get("analysis_type") == "sketch" for call in calls))


if __name__ == "__main__":
    unittest.main()
