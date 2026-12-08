using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;
using SolidworksExecution.Models;

namespace SolidworksExecution.Services
{
    public partial class SolidWorksService
    {
        /// <summary>
        /// Select a 2D sketch, 3D sketch, or curve/helix feature by runtime name with an explicit Mark.
        /// Prefers IFeature.Select2 (type-agnostic across Sketch / 3DProfileFeature / Helix),
        /// falling back to Extension.SelectByID2("SKETCH").
        /// </summary>
        private static bool SelectFeatureOrSketchByName(IModelDoc2 modelDoc, string name, bool append, int mark)
        {
            if (modelDoc == null || string.IsNullOrWhiteSpace(name))
                return false;

            IFeature feat = modelDoc.FirstFeature() as IFeature;
            while (feat != null)
            {
                if (string.Equals(feat.Name, name, StringComparison.OrdinalIgnoreCase))
                {
                    if (feat.Select2(append, mark))
                        return true;
                }
                feat = feat.GetNextFeature() as IFeature;
            }
            return modelDoc.Extension.SelectByID2(name, "SKETCH", 0, 0, 0, append, mark, null, 0);
        }

        private static IFeature GetLastTopLevelFeature(IModelDoc2 modelDoc)
        {
            IFeature last = null;
            IFeature cur = modelDoc?.FirstFeature() as IFeature;
            while (cur != null)
            {
                last = cur;
                cur = cur.GetNextFeature() as IFeature;
            }
            return last;
        }

        // -------------------------------------------------------------------
        // Stage S1: 3D Sketch (Insert3DSketch)
        // -------------------------------------------------------------------
        public ExecutionResponse Create3DSketch(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);
            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION",
                    $"Expected state_version {_guard.GetCurrentStateVersion()}, got {request.StateVersion}.");
            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document is open in SolidWorks.");

                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                modelDoc.ClearSelection2(true);
                modelDoc.SketchManager.Insert3DSketch(true);

                ISketch active = modelDoc.SketchManager.ActiveSketch as ISketch;
                if (active == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_3D_FAILED", "Insert3DSketch did not enter an active 3D sketch.");

                string sketchName = ((IFeature)active).Name;
                int newVersion = request.StateVersion + 1;
                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = newVersion,
                    CadState = new CadState
                    {
                        ActiveDocument = modelDoc.GetTitle(),
                        ActiveDocumentPath = modelDoc.GetPathName(),
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = sketchName,
                        Features = new List<string> { sketchName },
                        StateVersion = newVersion
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", $"Create3DSketch failed: {ex.Message}");
            }
        }

        // -------------------------------------------------------------------
        // Stage S1: Add 3D Sketch Entity (line / spline / arc_3point / point)
        // -------------------------------------------------------------------
        public ExecutionResponse Add3DSketchEntity(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);
            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION",
                    $"Expected state_version {_guard.GetCurrentStateVersion()}, got {request.StateVersion}.");
            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document is open in SolidWorks.");

                ISketch active = modelDoc.SketchManager.ActiveSketch as ISketch;
                if (active == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_SKETCH", "No active 3D sketch. Call create_3d_sketch first.");
                if (!active.Is3D())
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NOT_3D_SKETCH", "Active sketch is 2D. Call create_3d_sketch before add_3d_sketch_entity.");

                string sketchName = ((IFeature)active).Name;
                JObject p = request.Params as JObject;
                string entityType = (p?.Value<string>("entity_type") ?? "").Trim().ToLowerInvariant();
                bool construction = p?.Value<bool?>("construction") ?? false;

                bool created = false;
                ISketchSegment createdSeg = null;
                switch (entityType)
                {
                    case "line":
                    {
                        double? x1 = p?.Value<double?>("x1"), y1 = p?.Value<double?>("y1"), z1 = p?.Value<double?>("z1");
                        double? x2 = p?.Value<double?>("x2"), y2 = p?.Value<double?>("y2"), z2 = p?.Value<double?>("z2");
                        if (x1 == null || y1 == null || z1 == null || x2 == null || y2 == null || z2 == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "3D line requires x1, y1, z1, x2, y2, z2 (meters).");
                        createdSeg = modelDoc.SketchManager.CreateLine(
                            x1.Value, y1.Value, z1.Value, x2.Value, y2.Value, z2.Value);
                        created = createdSeg != null;
                        break;
                    }
                    case "spline":
                    {
                        var ptsTok = p?["points"] as JArray;
                        if (ptsTok == null || ptsTok.Count < 6 || ptsTok.Count % 3 != 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "3D spline requires 'points': flat [x1,y1,z1,x2,y2,z2,...] (>= 2 points, multiple of 3).");
                        var pointData = new double[ptsTok.Count];
                        for (int i = 0; i < ptsTok.Count; i++)
                            pointData[i] = ptsTok[i].Value<double>();
                        var spl = modelDoc.SketchManager.CreateSpline2(pointData, false);
                        createdSeg = spl as ISketchSegment;
                        created = spl != null;
                        break;
                    }
                    case "arc_3point":
                    {
                        double? x1 = p?.Value<double?>("x1"), y1 = p?.Value<double?>("y1"), z1 = p?.Value<double?>("z1");
                        double? x2 = p?.Value<double?>("x2"), y2 = p?.Value<double?>("y2"), z2 = p?.Value<double?>("z2");
                        double? xm = p?.Value<double?>("xm"), ym = p?.Value<double?>("ym"), zm = p?.Value<double?>("zm");
                        if (x1 == null || y1 == null || z1 == null || x2 == null || y2 == null || z2 == null
                            || xm == null || ym == null || zm == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "3D arc_3point requires x1, y1, z1, x2, y2, z2, xm, ym, zm (meters).");
                        createdSeg = modelDoc.SketchManager.Create3PointArc(
                            x1.Value, y1.Value, z1.Value, x2.Value, y2.Value, z2.Value, xm.Value, ym.Value, zm.Value);
                        created = createdSeg != null;
                        break;
                    }
                    case "point":
                    {
                        double? x = p?.Value<double?>("x"), y = p?.Value<double?>("y"), z = p?.Value<double?>("z");
                        if (x == null || y == null || z == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "3D point requires x, y, z (meters).");
                        var pt = modelDoc.SketchManager.CreatePoint(x.Value, y.Value, z.Value);
                        created = pt != null;
                        break;
                    }
                    default:
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "UNSUPPORTED_ENTITY_TYPE",
                            $"3D entity_type '{entityType}' is not supported. Supported: line, spline, arc_3point, point.");
                }

                if (!created)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "ENTITY_CREATION_FAILED", $"Failed to create 3D sketch entity '{entityType}'.");

                if (construction && createdSeg != null)
                    createdSeg.ConstructionGeometry = true;

                int newVersion = request.StateVersion + 1;
                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = newVersion,
                    CadState = new CadState
                    {
                        ActiveDocument = modelDoc.GetTitle(),
                        ActiveDocumentPath = modelDoc.GetPathName(),
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = sketchName,
                        Features = new List<string> { entityType },
                        StateVersion = newVersion
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", $"Add3DSketchEntity failed: {ex.Message}");
            }
        }

        // -------------------------------------------------------------------
        // Stage S1: Helix / Spiral (IModelDoc2.InsertHelix)
        // -------------------------------------------------------------------
        public ExecutionResponse CreateHelix(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);
            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION",
                    $"Expected state_version {_guard.GetCurrentStateVersion()}, got {request.StateVersion}.");
            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document is open in SolidWorks.");

                JObject p = request.Params as JObject;
                string definedBy = (p?.Value<string>("defined_by") ?? "pitch_and_revolution").Trim().ToLowerInvariant();
                int helixDef;
                switch (definedBy)
                {
                    case "pitch_and_revolution":
                        helixDef = (int)swHelixDefinedBy_e.swHelixDefinedByPitchAndRevolution;
                        break;
                    case "height_and_revolution":
                        helixDef = (int)swHelixDefinedBy_e.swHelixDefinedByHeightAndRevolution;
                        break;
                    case "height_and_pitch":
                        helixDef = (int)swHelixDefinedBy_e.swHelixDefinedByHeightAndPitch;
                        break;
                    default:
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER",
                            $"Unsupported defined_by '{definedBy}'. Expected: pitch_and_revolution, height_and_revolution, height_and_pitch.");
                }

                double height = p?.Value<double?>("height") ?? 0.0;
                double pitch = p?.Value<double?>("pitch") ?? 0.0;
                double revolutions = p?.Value<double?>("revolutions") ?? 0.0;
                double startAngleDeg = p?.Value<double?>("start_angle_deg") ?? 0.0;
                bool clockwise = p?.Value<bool?>("clockwise") ?? false;
                bool reverse = p?.Value<bool?>("reverse") ?? false;
                double taperAngleDeg = p?.Value<double?>("taper_angle_deg") ?? 0.0;
                bool taperOutward = p?.Value<bool?>("taper_outward") ?? false;
                string baseSketch = (p?.Value<string>("base_sketch") ?? "").Trim();

                if (helixDef == (int)swHelixDefinedBy_e.swHelixDefinedByPitchAndRevolution && (pitch <= 0 || revolutions <= 0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "pitch_and_revolution requires pitch > 0 and revolutions > 0.");
                if (helixDef == (int)swHelixDefinedBy_e.swHelixDefinedByHeightAndRevolution && (height <= 0 || revolutions <= 0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "height_and_revolution requires height > 0 and revolutions > 0.");
                if (helixDef == (int)swHelixDefinedBy_e.swHelixDefinedByHeightAndPitch && (height <= 0 || pitch <= 0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "height_and_pitch requires height > 0 and pitch > 0.");

                string targetSketch = baseSketch;
                ISketch active = modelDoc.SketchManager.ActiveSketch as ISketch;
                if (active != null)
                {
                    if (string.IsNullOrEmpty(targetSketch))
                        targetSketch = ((IFeature)active).Name;
                    modelDoc.SketchManager.InsertSketch(true);
                }

                if (string.IsNullOrEmpty(targetSketch))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "create_helix requires an active circle sketch or base_sketch name.");

                modelDoc.ClearSelection2(true);
                if (!SelectFeatureOrSketchByName(modelDoc, targetSketch, false, 0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_NOT_FOUND", $"Base circle sketch '{targetSketch}' not found.");

                IFeature prevLast = GetLastTopLevelFeature(modelDoc);
                string prevLastName = prevLast?.Name ?? "";

                bool tapered = Math.Abs(taperAngleDeg) > 1e-9;
                double taperRad = Math.Abs(taperAngleDeg) * Math.PI / 180.0;
                double startRad = startAngleDeg * Math.PI / 180.0;

                modelDoc.InsertHelix(
                    reverse,
                    clockwise,
                    tapered,
                    taperOutward,
                    helixDef,
                    height,
                    pitch,
                    revolutions,
                    taperRad,
                    startRad);

                IFeature newLast = GetLastTopLevelFeature(modelDoc);
                if (newLast == null || string.Equals(newLast.Name, prevLastName, StringComparison.Ordinal))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "HELIX_FAILED",
                        $"InsertHelix did not create a helix feature from sketch '{targetSketch}'. Ensure the sketch contains a single circle.");

                modelDoc.EditRebuild3();
                int newVersion = request.StateVersion + 1;
                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = newVersion,
                    CadState = new CadState
                    {
                        ActiveDocument = modelDoc.GetTitle(),
                        ActiveDocumentPath = modelDoc.GetPathName(),
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = new List<string> { newLast.Name },
                        StateVersion = newVersion
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", $"CreateHelix failed: {ex.Message}");
            }
        }
    }
}
