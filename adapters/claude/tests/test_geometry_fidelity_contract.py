"""Offline contract guards for up_to_body and configurable geometry precision."""
import asyncio
import os
import sys
import unittest
from unittest.mock import Mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_ADAPTER))
if _ADAPTER not in sys.path:
    sys.path.insert(0, _ADAPTER)

import server  # noqa: E402


class GeometryFidelityContractTests(unittest.TestCase):
    def test_precision_is_optional_six_by_default_and_forwarded(self):
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        schema = tools["analyze_model"].input_schema["properties"]["precision"]
        self.assertEqual(schema["default"], 6)
        self.assertEqual(schema["minimum"], 6)
        self.assertEqual(schema["maximum"], 12)
        original = server._call
        call = Mock(return_value="COMPLETED")
        server._call = call
        try:
            server.analyze_model("sketch", name="Sketch1", precision=9)
        finally:
            server._call = original
        self.assertEqual(call.call_args.args[1]["precision"], 9)
        self.assertEqual(call.call_args.args[1]["name"], "Sketch1")

    def test_precision_source_resets_and_plane_d_uses_raw_inputs(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Analyze.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for expected in (
            'p?.Value<int?>("precision") ?? 6', "precision < 6 || precision > 12",
            "Math.Round(v, _analysisPrecision)", "finally", "_analysisPrecision = 6",
            'fj["d"] = R6(', "n[0] * planePoint[0]",
        ):
            self.assertIn(expected, source)

    def test_profile_normal_uses_true_sketch_z_axis(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Analyze.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertGreaterEqual(source.count("double nx = d[6], ny = d[7], nz = d[8];"), 2)
        self.assertNotIn("double nx = d[2], ny = d[5], nz = d[8];", source)

    def test_analysis_and_feature_edit_preserve_real_document_type(self):
        services = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
        )
        with open(os.path.join(services, "SolidWorksService.Analyze.cs"), encoding="utf-8") as fh:
            analyze = fh.read()
        with open(os.path.join(services, "SolidWorksService.Features.cs"), encoding="utf-8") as fh:
            features = fh.read()
        self.assertIn("private static string DocumentTypeName(IModelDoc2 modelDoc)", analyze)
        self.assertIn('modelDoc is IDrawingDoc ? "DRAWING"', analyze)
        self.assertIn('modelDoc is IAssemblyDoc ? "ASSEMBLY"', analyze)
        self.assertEqual(analyze.count("DocumentType = DocumentTypeName(modelDoc)"), 2)
        edit_start = features.index("public ExecutionResponse EditFeature(ToolRequest request)")
        edit_end = features.index("private IFeature FeatureCutOnce", edit_start)
        self.assertIn("DocumentType = DocumentTypeName(modelDoc)", features[edit_start:edit_end])

    def test_up_to_body_tool_and_source_contract(self):
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        schema = tools["extrude_feature"].input_schema["properties"]["up_to_body_index"]
        self.assertEqual(schema["default"], -1)
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Features.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for expected in (
            '"up_to_body_index"', "swEndCondUpToBody", '"SOLIDBODY"',
            "bool useFeatScope = upToBody ? false : true", "SelectBodyByIndex",
            '"create_up_to_body"',
        ):
            self.assertIn(expected, source)

    def test_shell_tool_surface_and_execution_source(self):
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        props = tools["shell_feature"].input_schema["properties"]
        self.assertEqual(set(props), {"thickness", "outward", "remove_face_indices"})
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Features.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for expected in (
            "public ExecutionResponse ShellFeature", "InsertFeatureShell(thickness, outward)",
            'stage: "select_remove_faces"', 'stage: "create_shell"',
            "_guard.RegisterCompleted(request.OperationId, response)",
        ):
            self.assertIn(expected, source)

    def test_thin_tool_schema_and_parameter_forwarding(self):
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        props = tools["extrude_feature"].input_schema["properties"]
        for name in ("thin", "thin_type", "thin_thickness", "thin_thickness2"):
            self.assertIn(name, props)
        self.assertEqual(
            set(props["thin_type"]["enum"]),
            {"one_direction", "opposite_direction", "mid_plane", "two_direction"},
        )
        original = server._call
        call = Mock(return_value="COMPLETED")
        server._call = call
        try:
            server.extrude_feature(
                feature_type="revolve", operation="cut", thin=True,
                thin_type="two_direction", thin_thickness=0.002, thin_thickness2=0.001,
            )
            server.extrude_feature(depth=0.01)
        finally:
            server._call = original
        thin_params = call.call_args_list[0].args[1]
        self.assertEqual(thin_params["thin"], True)
        self.assertEqual(thin_params["thin_type"], "two_direction")
        self.assertEqual(thin_params["thin_thickness"], 0.002)
        self.assertEqual(thin_params["thin_thickness2"], 0.001)
        self.assertEqual(thin_params["operation"], "cut")
        ordinary_params = call.call_args_list[1].args[1]
        self.assertTrue(all(k not in ordinary_params for k in (
            "thin", "thin_type", "thin_thickness", "thin_thickness2")))

    def test_revolve_reader_uses_normalized_ir_fields_and_direction_guards(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Analyze.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for expected in (
            "IExtrudeFeatureData2", "ed2.IsThinFeature()", "ed2.GetWallThickness(true)",
            "IRevolveFeatureData2", "if (rd.IsThinFeature())", "rd.GetWallThickness(true)",
            "private JObject ReadRevolve(IFeature feat)",
            'rj["operation"] = rd.IsBossFeature() ? "boss" : "cut"',
            'rj["angle"] = R6(rd.GetRevolutionAngle(true))',
            'rj["revolve_type"] = RevolveTypeName(rd.Type)',
            'if (rd.ReverseDirection) rj["reversed"] = true',
            "swRevolveTypeOneDirection360Degrees", "swRevolveTypeTwoDirection360Degrees",
            'target["thin"] = true', 'target["thin_type"] = ThinWallTypeName(thinType)',
            'target["thin_thickness"] = R6(thickness1)',
            'target["thin_thickness2"] = R6(thickness2)',
        ):
            self.assertIn(expected, source)
        self.assertNotIn("ReadThinRevolve", source)
        self.assertNotIn("rd == null || !rd.IsThinFeature()", source)

    def test_cut_reader_normalizes_native_direction_to_tool_contract(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Analyze.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for expected in (
            "ReadExtrude(feat, type, modelDoc)",
            "private JObject ReadExtrude(IFeature feat, string featureType, IModelDoc2 modelDoc = null)",
            'featureType == "Cut" || featureType == "CutThin"',
            "ed2.IsBossFeature()",
            "if (isCut) rev = !rev;",
            'if (rev || isCut) ej["reversed"] = rev;',
        ):
            self.assertIn(expected, source)

    def test_thin_execution_uses_official_methods_and_guards(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Features.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for expected in (
            "FeatureExtrusionThin2(", "FeatureCutThin2(", "FeatureRevolve2(",
            "singleRevDir, true, thin, revolveCut", "thin ? thinTypeValue : 0",
            "thin_thickness2 is only valid", "Thin cut on sheet metal requires Normal Cut",
            "FeatureCutThinOnce(featureMgr, !dir", "FeatureExtrusionThinOnce(featureMgr",
            "thickness1, thickness2, 0.0, thinType, 0, false",
        ):
            self.assertIn(expected, source)


if __name__ == "__main__":
    unittest.main()
