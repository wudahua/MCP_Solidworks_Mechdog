"""Offline unit & contract tests for CrossCAD-IR v1.2.0 & FEAT-257 consumer fixes (v0.27.x)."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
ADAPTER_DIR = os.path.join(REPO, "adapters", "claude")
COMPILER_DIR = os.path.join(REPO, "compiler", "solidworks")
for _d in (ADAPTER_DIR, COMPILER_DIR):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import server  # noqa: E402
from pycompiler import compiler, ir_schema, lowering, resolver  # noqa: E402


def _canon_sha256(obj) -> str:
    data = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _std_frame(origin=None, xdir=None, ydir=None):
    return {
        "origin": list(origin or [0.0, 0.0, 0.0]),
        "xdir": list(xdir or [1.0, 0.0, 0.0]),
        "ydir": list(ydir or [0.0, 1.0, 0.0]),
    }


def _simple_part_graph(schema="crosscad-ir/1.2", basis="sketch_frame", frame=None, reversed_flag=False):
    g = {
        "schema_version": schema,
        "units": "meters",
        "nodes": [
            {
                "id": "sk1",
                "type": "sketch",
                "ref": {"datum": "front"},
                "frame": frame or _std_frame(),
                "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.04, "height": 0.02}],
            },
            {
                "id": "e1",
                "type": "extrude",
                "sketch": "sk1",
                "operation": "boss",
                "end": "blind",
                "depth": 0.01,
                "reversed": reversed_flag,
            },
        ],
    }
    if basis is not None:
        g["extrude_direction_basis"] = basis
    return g


class _MockPort:
    def __init__(self, *, measured_frame=None, edges_payload=None):
        self.calls = []
        self.sv = 0
        self.active = "RootAsm"
        self.measured_frame = measured_frame or _std_frame()
        self.edges_payload = edges_payload or []
        self.saved_paths = []
        self.inserted_paths = []

    def get_state(self):
        return self.sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, dict(params)))
        if tool == "verify_state":
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active}}
        if tool == "open_new_part":
            self.sv += 1
            self.active = f"Part{self.sv}"
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active, "features": []}}
        if tool == "open_new_assembly":
            self.sv += 1
            self.active = f"Asm{self.sv}"
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active, "features": []}}
        if tool == "save_document":
            self.saved_paths.append(params["file_path"])
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active}}
        if tool == "close_document":
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": ""}}
        if tool == "activate_document":
            self.active = params["title"]
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active}}
        if tool == "insert_component":
            self.sv += 1
            self.inserted_paths.append(params["file_path"])
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"activeDocument": self.active, "features": [f"comp-{len(self.inserted_paths)}"]},
            }
        if tool == "analyze_model" and params.get("analysis_type") == "edges":
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"features": [json.dumps({"edges": self.edges_payload})]},
            }
        self.sv += 1
        cad_state = {"activeDocument": self.active, "features": [f"Feat{self.sv}"]}
        if tool == "create_sketch":
            cad_state["activeSketch"] = "Sketch1"
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": cad_state,
            "result_geometry": {"frame": dict(self.measured_frame)},
        }


class TestV0271CrosscadV120Feat257(unittest.TestCase):
    # ------------------------------------------------------------------
    # Group 1: creo-analysis/1, crosscad-package/1, and doc_key closure
    # ------------------------------------------------------------------
    def test_creo_analysis_envelope_unpack_integrity_and_dockey_closure(self):
        part_a = _simple_part_graph(schema="crosscad-ir/1.1", basis="sketch_frame")
        asm_root = {
            "schema_version": "crosscad-ir/1.1",
            "profile_version": "1.2.0",
            "units": "meters",
            "nodes": [
                {
                    "id": "c1", "type": "component", "fixed": True,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                    "source": {"doc_key": "part_a"},
                },
                {
                    "id": "c2", "type": "component", "fixed": True,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0, 0, 1],
                    "source": {"doc_key": "part_a"},
                },
            ],
        }
        payload = {
            "root": "asm_root",
            "documents": {
                "part_a": {"kind": "part", "ir": {"graph": part_a}},
                "asm_root": {"kind": "assembly", "ir": {"graph": asm_root}},
            },
        }
        envelope = {
            "schema_version": "creo-analysis/1",
            "integrity": {"algorithm": "sha256", "payload_sha256": _canon_sha256(payload)},
            "payload": payload,
        }
        with tempfile.TemporaryDirectory() as tmp:
            fpath = os.path.join(tmp, "cluster.creo.analysis.json")
            raw_bytes = json.dumps(envelope, indent=2).encode("utf-8")
            with open(fpath, "wb") as fh:
                fh.write(raw_bytes)
            sha_before = hashlib.sha256(raw_bytes).hexdigest()

            val_msg = server.validate_ir(graph_file=fpath)
            self.assertTrue(val_msg.startswith("VALID"), val_msg)
            self.assertIn("envelope=creo-analysis/1", val_msg)
            self.assertIn("root=asm_root", val_msg)

            # Build via mock port: part_a should be built ONCE and reused for c2
            root_g, reg, _meta, err = server._unpack_creo_analysis_envelope(envelope, fpath)
            self.assertEqual(err, "")
            port = _MockPort()
            res = compiler.compile_and_run(port, root_g, doc_registry=reg)
            self.assertEqual(res.status, "COMPLETED", res.error)
            self.assertEqual(len(port.saved_paths), 1)
            self.assertEqual(len(port.inserted_paths), 2)
            self.assertEqual(port.inserted_paths[0], port.inserted_paths[1])

            # Confirm source file completely untouched
            with open(fpath, "rb") as fh:
                sha_after = hashlib.sha256(fh.read()).hexdigest()
            self.assertEqual(sha_before, sha_after)

        # Tampered payload hash must be rejected
        bad_env = json.loads(json.dumps(envelope))
        bad_env["integrity"]["payload_sha256"] = "0" * 64
        _, _, _, bad_err = server._unpack_creo_analysis_envelope(bad_env)
        self.assertIn("ENVELOPE_INTEGRITY_FAILED", bad_err)

    def test_dockey_cycle_rejected(self):
        asm_a = {
            "schema_version": "crosscad-ir/1.1", "units": "meters",
            "nodes": [{"id": "c1", "type": "component", "fixed": True,
                       "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                       "source": {"doc_key": "asm_b"}}],
        }
        asm_b = {
            "schema_version": "crosscad-ir/1.1", "units": "meters",
            "nodes": [{"id": "c1", "type": "component", "fixed": True,
                       "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                       "source": {"doc_key": "asm_a"}}],
        }
        payload = {
            "root": "asm_a",
            "documents": {
                "asm_a": {"kind": "assembly", "ir": {"graph": asm_a}},
                "asm_b": {"kind": "assembly", "ir": {"graph": asm_b}},
            },
        }
        env = {"schema_version": "creo-analysis/1", "payload": payload}
        _, _, _, err = server._unpack_creo_analysis_envelope(env)
        self.assertIn("DOC_KEY_CYCLE", err)

    def test_crosscad_package_manifest_unpack_crlf_and_traversal_guard(self):
        part_g = _simple_part_graph(schema="crosscad-ir/1.0", basis="sketch_frame")
        with tempfile.TemporaryDirectory() as tmp:
            parts_dir = os.path.join(tmp, "parts")
            os.makedirs(parts_dir)
            part_path = os.path.join(parts_dir, "plate.ir.json")
            lf_bytes = json.dumps(part_g, indent=2).encode("utf-8")
            lf_sha = hashlib.sha256(lf_bytes).hexdigest()
            # Write CRLF bytes to verify LF-normalized SHA-256 compatibility
            with open(part_path, "wb") as fh:
                fh.write(lf_bytes.replace(b"\n", b"\r\n"))

            manifest = {
                "package_schema": "crosscad-package/1",
                "root": "parts/plate.ir.json",
                "parts": [{"id": "plate", "path": "parts/plate.ir.json", "sha256": lf_sha}],
            }
            mpath = os.path.join(tmp, "manifest.json")
            with open(mpath, "w", encoding="utf-8") as fh:
                json.dump(manifest, fh)
            val_msg = server.validate_ir(graph_file=mpath)
            self.assertTrue(val_msg.startswith("VALID"), val_msg)
            self.assertIn("package=crosscad-package/1", val_msg)

            # Path traversal must be rejected
            bad_manifest = {"package_schema": "crosscad-package/1", "root": "../outside.json"}
            _, _, _, err = server._unpack_crosscad_package_manifest(bad_manifest, mpath)
            self.assertIn("PACKAGE_INVALID", err)

            # Bad SHA-256 must be rejected
            bad_sha_manifest = {
                "package_schema": "crosscad-package/1",
                "root": "parts/plate.ir.json",
                "parts": [{"id": "plate", "path": "parts/plate.ir.json", "sha256": "f" * 64}],
            }
            _, _, _, err = server._unpack_crosscad_package_manifest(bad_sha_manifest, mpath)
            self.assertIn("PACKAGE_INTEGRITY_FAILED", err)

    # ------------------------------------------------------------------
    # Group 2: region_anchors rotated frame transform & point_2d/excluded_regions
    # ------------------------------------------------------------------
    def test_region_anchors_rotated_frame_and_point2d_excluded_regions(self):
        rot_frame = {"origin": [0.02, 0.01, 0.0], "xdir": [0.0, 1.0, 0.0], "ydir": [-1.0, 0.0, 0.0]}
        g = {
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk1", "type": "sketch", "ref": {"datum": "front"}, "frame": rot_frame,
                    "profile": [
                        {"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.06, "height": 0.04},
                        {"kind": "rectangle", "cx": 0.025, "cy": 0.0, "width": 0.05, "height": 0.02},
                    ],
                },
                {
                    "id": "e1", "type": "extrude", "sketch": "sk1", "operation": "boss",
                    "end": "blind", "depth": 0.01, "reversed": False,
                    "region_anchors": [
                        {
                            "point_2d": [-0.025, 0.015],
                            "excluded_regions": [{"point_2d": [0.015, 0.0]}],
                            "near": [0.0, -0.9, 1.5],
                        }
                    ],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(g), [])
        port = _MockPort(measured_frame=_std_frame())
        res = compiler.compile_and_run(port, g)
        self.assertEqual(res.status, "COMPLETED", res.error)
        ext_params = next(p for t, p in port.calls if t == "extrude_feature")
        anchors = json.loads(ext_params["region_indices"])
        # World = (0.02, 0.01, 0) + u*(0, 1, 0) + v*(-1, 0, 0) = (0.02 - v, 0.01 + u, 0)
        # (-0.025, 0.015) -> (0.005, -0.015); (0.015, 0.0) -> (0.02, 0.025)
        self.assertEqual(anchors[0]["source_interior_point"], [-0.025, 0.015])
        self.assertEqual(anchors[0]["interior_point"], [0.005, -0.015])
        self.assertEqual(anchors[0]["source_exclude_points"], [[0.015, 0.0]])
        self.assertEqual(anchors[0]["exclude_points"], [[0.02, 0.025]])

    # ------------------------------------------------------------------
    # Group 3: Profile 1.2 offline fail-closed rejection (zero CAD calls)
    # ------------------------------------------------------------------
    def test_profile_12_negatives_and_extension_negotiation_zero_cad(self):
        cases = [
            (
                "FAKE_ZERO_ANCHOR",
                {
                    "schema_version": "crosscad-ir/1.0", "units": "meters",
                    "nodes": [
                        {"id": "s1", "type": "sketch", "frame": _std_frame(),
                         "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.04, "height": 0.04}]},
                        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
                        {"id": "f1", "type": "fillet", "radius": 0.002, "edges": [{"kind": "line", "near": [0.0, 0.0, 0.0]}]},
                    ],
                },
            ),
            (
                "MISSING_EXTRUDE_DIRECTION_BASIS",
                {
                    "schema_version": "crosscad-ir/1.2", "units": "meters",
                    "nodes": [
                        {"id": "s1", "type": "sketch", "frame": _std_frame(),
                         "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.04, "height": 0.04}]},
                        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
                    ],
                },
            ),
            (
                "EXTENSION_UNDECLARED",
                {
                    "schema_version": "crosscad-ir/1.2", "units": "meters",
                    "extrude_direction_basis": "sketch_frame",
                    "extensions": {"creo": {"omitted_features": ["Draft.1"]}},
                    "nodes": [
                        {"id": "s1", "type": "sketch", "frame": _std_frame(),
                         "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.04, "height": 0.04}]},
                    ],
                },
            ),
            (
                "EXTENSION_REQUIRED_UNSUPPORTED",
                {
                    "schema_version": "crosscad-ir/1.2", "units": "meters",
                    "extrude_direction_basis": "sketch_frame",
                    "extensions": {"creo": {"note": "mandatory"}},
                    "extensions_used": ["creo"],
                    "extensions_required": ["creo"],
                    "nodes": [
                        {"id": "s1", "type": "sketch", "frame": _std_frame(),
                         "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.04, "height": 0.04}]},
                        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "end": "blind", "depth": 0.01, "reversed": False},
                    ],
                },
            ),
            (
                "TOPOLOGY_INDEX_IN_EXCHANGE",
                {
                    "schema_version": "crosscad-ir/1.2", "units": "meters",
                    "extrude_direction_basis": "sketch_frame",
                    "nodes": [
                        {"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.01},
                        {"id": "f1", "type": "fillet", "radius": 0.002, "edges": [{"edge_index": 0}]},
                    ],
                },
            ),
            (
                "CROSSCAD_PROFILE_INVALID",
                {
                    "schema_version": "crosscad-ir/1.2", "units": "meters",
                    "extrude_direction_basis": "sketch_frame",
                    "nodes": [
                        {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
                        {"id": "blend", "type": "var_fillet", "edges": [{"near": [0.04, 0.03, 0.01]}], "radii": [0.001, 0.002]},
                    ],
                },
            ),
            (
                "CROSSCAD_PROFILE_INVALID",
                {
                    "schema_version": "crosscad-ir/1.2", "units": "meters",
                    "extrude_direction_basis": "sketch_frame",
                    "nodes": [
                        {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
                        {"id": "sk", "type": "sketch", "ref": {"datum": "front", "offset": 0.015},
                         "frame": _std_frame(origin=[0, 0, 0.015]),
                         "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.1, "height": 0.1}]},
                        {"id": "pl", "type": "surface_planar", "sketch": "sk"},
                        {"id": "ct", "type": "surface_cut", "surface": "pl", "flip_side": True, "side": "positive"},
                    ],
                },
            ),
        ]
        for expected_code, bad_graph in cases:
            with patch.object(server, "_call_raw", side_effect=AssertionError("CAD must not be called")):
                val_out = server.validate_ir(graph=json.dumps(bad_graph))
                self.assertTrue(val_out.startswith("INVALID"), f"{expected_code}: {val_out}")
                self.assertIn(expected_code, val_out, f"Expected {expected_code} in: {val_out}")
                text, ok, _ = server._run_graph(bad_graph, fresh_document=True)
                self.assertFalse(ok)
                self.assertIn("VALIDATION_FAILED", text)
                self.assertIn(expected_code, text)

    # ------------------------------------------------------------------
    # Group 4: normalize_crosscad_ir 1.0|1.1|1.2 + extrude_direction_basis
    # ------------------------------------------------------------------
    def test_extrude_direction_basis_12_flipped_frame(self):
        flipped = _std_frame(ydir=[0.0, -1.0, 0.0])  # n_f = -Z
        for ver in ("crosscad-ir/1.0", "crosscad-ir/1.1", "crosscad-ir/1.2"):
            g_sf = _simple_part_graph(schema=ver, basis="sketch_frame", frame=flipped, reversed_flag=False)
            p_sf = _MockPort(measured_frame=_std_frame())  # native n = +Z
            r_sf = compiler.compile_and_run(p_sf, g_sf)
            self.assertEqual(r_sf.status, "COMPLETED", r_sf.error)
            ep_sf = next(p for t, p in p_sf.calls if t == "extrude_feature")
            self.assertTrue(ep_sf["reverse"], f"{ver} sketch_frame flipped+revFalse must set reverse=True")

            g_cd = _simple_part_graph(schema=ver, basis="canonical_datum", frame=flipped, reversed_flag=True)
            p_cd = _MockPort(measured_frame=_std_frame())
            r_cd = compiler.compile_and_run(p_cd, g_cd)
            self.assertEqual(r_cd.status, "COMPLETED", r_cd.error)
            ep_cd = next(p for t, p in p_cd.calls if t == "extrude_feature")
            self.assertTrue(ep_cd["reverse"], f"{ver} canonical_datum keeps explicit reverse=True")

            g_cd_f = _simple_part_graph(schema=ver, basis="canonical_datum", frame=flipped, reversed_flag=False)
            p_cd_f = _MockPort(measured_frame=_std_frame())
            r_cd_f = compiler.compile_and_run(p_cd_f, g_cd_f)
            self.assertEqual(r_cd_f.status, "COMPLETED", r_cd_f.error)
            ep_cd_f = next(p for t, p in p_cd_f.calls if t == "extrude_feature")
            self.assertFalse(ep_cd_f.get("reverse", False), f"{ver} canonical_datum keeps reverse=False")

    # ------------------------------------------------------------------
    # Group 5: box default front, surface_cut.side, edge dist fallback, var_fillet control_points
    # ------------------------------------------------------------------
    def test_box_default_datum_front_only_for_layer1(self):
        l1 = {"schema_version": "crosscad-ir/1.2", "units": "meters", "extrude_direction_basis": "sketch_frame",
              "nodes": [{"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02}]}
        l1_norm = ir_schema.normalize_crosscad_ir(l1)
        self.assertEqual(l1_norm["nodes"][0]["ref"]["datum"], "front")
        self.assertEqual(lowering.lower_box(l1_norm["nodes"][0])[0].params["plane"], "Front Plane")

        l1_top = {"schema_version": "crosscad-ir/1.2", "units": "meters", "extrude_direction_basis": "sketch_frame",
                  "nodes": [{"id": "b1", "type": "box", "ref": {"datum": "top"}, "width": 0.08, "depth": 0.06, "height": 0.02}]}
        self.assertEqual(ir_schema.normalize_crosscad_ir(l1_top)["nodes"][0]["ref"]["datum"], "top")

        l0 = {"schema_version": "0.8.0-mechdog-draft", "units": "meters",
              "nodes": [{"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02}]}
        self.assertIsNone(ir_schema.normalize_crosscad_ir(l0)["nodes"][0].get("ref"))
        self.assertEqual(lowering.lower_box(l0["nodes"][0])[0].params["plane"], "Top Plane")

    def test_surface_cut_side_and_flipped_normal(self):
        ops_pos = lowering.lower_surface_cut({"id": "c1", "surface": "p1", "side": "positive"}, "Plane1")
        self.assertTrue(ops_pos[0].params["flip"])
        ops_neg = lowering.lower_surface_cut({"id": "c2", "surface": "p1", "side": "negative"}, "Plane1")
        self.assertFalse(ops_neg[0].params["flip"])

        # Flipped sketch frame normal (-Z vs SW native +Z) inverts flip
        g = {
            "schema_version": "crosscad-ir/1.2", "units": "meters", "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
                {"id": "sk", "type": "sketch", "ref": {"datum": "front", "offset": 0.015},
                 "frame": _std_frame(origin=[0, 0, 0.015], ydir=[0, -1, 0]),
                 "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.1, "height": 0.1}]},
                {"id": "pl", "type": "surface_planar", "sketch": "sk"},
                {"id": "ct", "type": "surface_cut", "surface": "pl", "side": "positive"},
            ],
        }
        port = _MockPort(measured_frame=_std_frame(origin=[0, 0, 0.015]))
        res = compiler.compile_and_run(port, g)
        self.assertEqual(res.status, "COMPLETED", res.error)
        sc_params = next(p for t, p in port.calls if t == "surface_finish_feature" and p.get("operation") == "surface_cut")
        self.assertFalse(sc_params["flip"])

    def test_edge_anchor_point_to_segment_fallback_and_corner_ambiguity(self):
        edges = [
            {"i": 0, "kind": "line", "start": [0.04, 0.03, 0.0], "end": [0.04, -0.03, 0.0], "mid": [0.04, 0.0, 0.0], "length": 0.06},
            {"i": 3, "kind": "line", "start": [0.04, 0.03, 0.0], "end": [0.04, 0.03, 0.015], "mid": [0.04, 0.03, 0.0075], "length": 0.015},
        ]
        port = _MockPort(edges_payload=edges)
        idx, info = resolver.resolve_edges_by_anchor(port, 0, [{"near": [0.04, 0.03, 0.007]}], node_id="blend")
        self.assertEqual(idx, [3])
        self.assertEqual(info["snaps"][0]["disambiguated_by"], "point_to_edge_distance")

        # Corner vertex touching both edge 0 and edge 3 must fail as ambiguous
        with self.assertRaises(Exception) as ctx:
            resolver.resolve_edges_by_anchor(port, 0, [{"near": [0.04, 0.03, 0.0]}], node_id="blend")
        self.assertIn("ambiguous", str(ctx.exception).lower())

    def test_var_fillet_control_points_and_start_end_radius(self):
        node_cp = {
            "id": "blend", "type": "var_fillet", "edge_indices": [3],
            "control_points": [{"radius": 0.001, "ratio": 0.0}, {"radius": 0.002, "ratio": 1.0}],
        }
        op_cp = lowering.lower_var_fillet(node_cp)[0]
        self.assertTrue(op_cp.params["canonical_endpoint_order"])
        self.assertEqual(json.loads(op_cp.params["radii"]), [0.001, 0.002])
        self.assertEqual(len(json.loads(op_cp.params["control_points"])), 2)

        node_ends = {
            "id": "blend", "type": "var_fillet", "edge_indices": [3],
            "start_radius": 0.001, "end_radius": 0.002,
        }
        op_ends = lowering.lower_var_fillet(node_ends)[0]
        self.assertTrue(op_ends.params["canonical_endpoint_order"])
        self.assertEqual(json.loads(op_ends.params["control_points"]), [
            {"ratio": 0.0, "radius": 0.001},
            {"ratio": 1.0, "radius": 0.002},
        ])

        # Verify valid Layer 1 graph with 3D point control points passes validation
        g_pt = {
            "schema_version": "crosscad-ir/1.2", "units": "meters", "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
                {"id": "blend", "type": "var_fillet", "edges": [{"near": [0.04, 0.03, 0.007]}],
                 "control_points": [
                     {"radius": 0.001, "point": [0.04, 0.03, 0.0]},
                     {"radius": 0.002, "point": [0.04, 0.03, 0.015]},
                 ]},
            ],
        }
        self.assertEqual(ir_schema.validate(g_pt), [])

    def test_layer1_frozen_sketch_bypasses_rotated_constraints_and_dimensions(self):
        rot = _std_frame(xdir=[0.0, -1.0, 0.0], ydir=[1.0, 0.0, 0.0])
        g = {
            "schema_version": "crosscad-ir/1.1",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": rot,
                    "profile": [
                        {"kind": "line", "x1": 0.025, "y1": -0.04, "x2": 0.025, "y2": 0.04},
                        {"kind": "line", "x1": 0.025, "y1": 0.04, "x2": -0.025, "y2": 0.04},
                        {"kind": "line", "x1": -0.025, "y1": 0.04, "x2": -0.025, "y2": -0.04},
                        {"kind": "line", "x1": -0.025, "y1": -0.04, "x2": 0.025, "y2": -0.04},
                    ],
                    "constraints": [{"type": "vertical", "entity_index1": 0}],
                    "dimensions": [{"type": "radius", "entity_index": 0, "value": 0.005}],
                },
                {
                    "id": "n2", "type": "extrude", "sketch": "n1",
                    "operation": "boss", "end": "blind", "depth": 0.012, "reversed": False,
                },
            ],
        }
        port = _MockPort(measured_frame=_std_frame())
        res = compiler.compile_and_run(port, g)
        self.assertEqual(res.status, "COMPLETED", res.error)
        tools = [t for t, _ in port.calls]
        self.assertNotIn("add_sketch_constraint", tools)
        self.assertNotIn("add_dimension", tools)
        self.assertEqual(res.node_log[0].get("bypassed_sketch_constraints"), 2)


if __name__ == "__main__":
    unittest.main()
