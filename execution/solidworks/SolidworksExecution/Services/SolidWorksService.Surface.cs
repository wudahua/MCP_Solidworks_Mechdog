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

        // -------------------------------------------------------------------
        // Stage S3 Helpers: Body enumeration, diff capture & Mark selection
        // -------------------------------------------------------------------
        private static HashSet<string> GetBodyNames(IPartDoc partDoc, int swBodyType)
        {
            var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            if (partDoc == null) return names;
            var bodies = partDoc.GetBodies2(swBodyType, true) as object[];
            if (bodies == null) return names;
            foreach (var obj in bodies)
            {
                var b = obj as IBody2;
                if (b != null && !string.IsNullOrEmpty(b.Name))
                    names.Add(b.Name);
            }
            return names;
        }

        private static string FindNewBodyName(IPartDoc partDoc, int swBodyType, HashSet<string> before)
        {
            if (partDoc == null) return null;
            var bodies = partDoc.GetBodies2(swBodyType, true) as object[];
            if (bodies == null) return null;
            string lastNew = null;
            foreach (var obj in bodies)
            {
                var b = obj as IBody2;
                if (b != null && !string.IsNullOrEmpty(b.Name) && !before.Contains(b.Name))
                    lastNew = b.Name;
            }
            return lastNew;
        }

        private static IBody2 FindBodyByName(IPartDoc partDoc, string bodyName, int? preferredType = null)
        {
            if (partDoc == null || string.IsNullOrWhiteSpace(bodyName))
                return null;
            int[] types = preferredType.HasValue
                ? new[] { preferredType.Value, preferredType.Value == (int)swBodyType_e.swSheetBody ? (int)swBodyType_e.swSolidBody : (int)swBodyType_e.swSheetBody }
                : new[] { (int)swBodyType_e.swSheetBody, (int)swBodyType_e.swSolidBody };
            foreach (int bt in types)
            {
                var bodies = partDoc.GetBodies2(bt, true) as object[];
                if (bodies == null) continue;
                foreach (var obj in bodies)
                {
                    var b = obj as IBody2;
                    if (b != null && string.Equals(b.Name, bodyName, StringComparison.OrdinalIgnoreCase))
                        return b;
                }
            }
            return null;
        }

        private static bool SelectBodyByName(IModelDoc2 modelDoc, string bodyName, bool append, int mark, int? preferredType = null)
        {
            var partDoc = modelDoc as IPartDoc;
            var body = FindBodyByName(partDoc, bodyName, preferredType);
            if (body != null)
            {
                var selMgr = modelDoc.ISelectionManager;
                var selData = selMgr.CreateSelectData();
                selData.Mark = mark;
                if (body.Select2(append, selData))
                    return true;
            }
            string selType = preferredType == (int)swBodyType_e.swSolidBody ? "SOLIDBODY" : "SURFACEBODY";
            return modelDoc.Extension.SelectByID2(bodyName, selType, 0, 0, 0, append, mark, null, 0);
        }

        // -------------------------------------------------------------------
        // Stage S3: Surface Feature (extrude / revolve / loft / sweep / planar)
        // -------------------------------------------------------------------
        public ExecutionResponse SurfaceFeature(ToolRequest request)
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
                var partDoc = modelDoc as IPartDoc;
                if (modelDoc == null || partDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_PART", "No active PART document is open in SolidWorks.");

                JObject p = request.Params as JObject;
                string featureType = (p?.Value<string>("feature_type") ?? "").Trim().ToLowerInvariant();
                if (string.IsNullOrEmpty(featureType))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "surface_feature requires feature_type: extrude | revolve | loft | sweep | planar.");

                string activeSketchName = null;
                ISketch activeSk = modelDoc.SketchManager.ActiveSketch as ISketch;
                if (activeSk != null)
                {
                    activeSketchName = ((IFeature)activeSk).Name;
                    modelDoc.SketchManager.InsertSketch(true);
                }

                var beforeSheets = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                string prevLastName = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                var featureMgr = modelDoc.FeatureManager;
                IFeature createdFeat = null;

                if (featureType == "extrude")
                {
                    double depth = p?.Value<double?>("depth") ?? 0.0;
                    if (depth <= 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "surface_feature(extrude) requires depth > 0 (meters).");
                    bool reverse = p?.Value<bool?>("reverse") ?? false;
                    bool midPlane = p?.Value<bool?>("mid_plane") ?? false;
                    bool capEnds = p?.Value<bool?>("cap_ends") ?? false;
                    string sketchName = (p?.Value<string>("sketch_name") ?? activeSketchName ?? "").Trim();
                    if (string.IsNullOrEmpty(sketchName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PROFILE_NOT_FOUND", "surface_feature(extrude) requires an active sketch or sketch_name.");

                    modelDoc.ClearSelection2(true);
                    if (!SelectFeatureOrSketchByName(modelDoc, sketchName, false, 0))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", $"Sketch '{sketchName}' not found.");

                    int endCond = midPlane ? (int)swEndConditions_e.swEndCondMidPlane : (int)swEndConditions_e.swEndCondBlind;
                    featureMgr.FeatureExtruRefSurface3(
                        true, reverse, 0, 0.0,
                        endCond, 0, depth, 0.0,
                        false, false, false, false, 0.0, 0.0,
                        false, false, false, false,
                        capEnds, capEnds, false, false);
                }
                else if (featureType == "revolve")
                {
                    double angleDeg = p?.Value<double?>("angle") ?? 360.0;
                    double angleRad = angleDeg * Math.PI / 180.0;
                    double ax1 = p?.Value<double?>("axis_x1") ?? 0.0;
                    double ay1 = p?.Value<double?>("axis_y1") ?? 0.0;
                    double ax2 = p?.Value<double?>("axis_x2") ?? 0.0;
                    double ay2 = p?.Value<double?>("axis_y2") ?? 0.001;
                    string sketchName = (p?.Value<string>("sketch_name") ?? activeSketchName ?? "").Trim();
                    if (string.IsNullOrEmpty(sketchName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PROFILE_NOT_FOUND", "surface_feature(revolve) requires an active sketch or sketch_name.");

                    modelDoc.ClearSelection2(true);
                    if (!SelectFeatureOrSketchByName(modelDoc, sketchName, false, 0))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", $"Sketch '{sketchName}' not found.");
                    modelDoc.Extension.SelectByID2("", "SKETCHSEGMENT", (ax1 + ax2) / 2.0, (ay1 + ay2) / 2.0, 0, true, 16, null, 0);

                    createdFeat = featureMgr.FeatureRevolve2(
                        true, false, false, false, false, false,
                        0, 0, angleRad, 0.0, false, false,
                        0.0, 0.0, 0, 0.0, 0.0,
                        false, false, false) as IFeature;
                }
                else if (featureType == "loft")
                {
                    string profilesJson = p?.Value<string>("profiles");
                    if (string.IsNullOrWhiteSpace(profilesJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_feature(loft) requires profiles JSON array (>= 2 sketch names).");
                    JArray profileArray;
                    try { profileArray = JArray.Parse(profilesJson); }
                    catch
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "profiles must be a valid JSON array of sketch names.");
                    }
                    if (profileArray.Count < 2)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "surface_feature(loft) requires at least 2 profiles.");

                    JArray guideArray = null;
                    string guidesJson = p?.Value<string>("guide_curves");
                    if (!string.IsNullOrWhiteSpace(guidesJson))
                    {
                        try { guideArray = JArray.Parse(guidesJson); }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "guide_curves must be a valid JSON array of sketch names.");
                        }
                    }

                    bool closedLoft = p?.Value<bool?>("closed_loft") ?? false;
                    bool maintainTangency = p?.Value<bool?>("maintain_tangency") ?? false;
                    string startTanStr = (p?.Value<string>("start_tangency") ?? "none").Trim().ToLowerInvariant();
                    string endTanStr = (p?.Value<string>("end_tangency") ?? "none").Trim().ToLowerInvariant();
                    short startTanCode = startTanStr == "normal_to_profile" ? (short)1 : (short)0;
                    short endTanCode = endTanStr == "normal_to_profile" ? (short)1 : (short)0;

                    bool hasGuides = guideArray != null && guideArray.Count > 0;
                    int profileMark = hasGuides ? 1 : 0;

                    modelDoc.ClearSelection2(true);
                    for (int i = 0; i < profileArray.Count; i++)
                    {
                        string skName = profileArray[i].Value<string>();
                        if (!SelectFeatureOrSketchByName(modelDoc, skName, i > 0, profileMark))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SKETCH_NOT_FOUND", $"Profile sketch '{skName}' not found.");
                    }
                    if (hasGuides)
                    {
                        for (int i = 0; i < guideArray.Count; i++)
                        {
                            string gName = guideArray[i].Value<string>();
                            if (!SelectFeatureOrSketchByName(modelDoc, gName, true, 2))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "GUIDE_CURVE_SELECTION_FAILED", $"Guide curve '{gName}' not found or failed to select at mark=2.");
                        }
                    }

                    modelDoc.InsertLoftRefSurface2(closedLoft, maintainTangency, false, 0.1, startTanCode, endTanCode);
                }
                else if (featureType == "sweep")
                {
                    string pathSketch = (p?.Value<string>("path_sketch") ?? "").Trim();
                    string profSketch = (p?.Value<string>("sketch_name") ?? activeSketchName ?? "").Trim();
                    if (string.IsNullOrEmpty(pathSketch) || string.IsNullOrEmpty(profSketch))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_feature(sweep) requires active profile sketch (or sketch_name) and path_sketch.");

                    JArray guideArray = null;
                    string guidesJson = p?.Value<string>("guide_curves");
                    if (!string.IsNullOrWhiteSpace(guidesJson))
                    {
                        try { guideArray = JArray.Parse(guidesJson); }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "guide_curves must be a valid JSON array of sketch names.");
                        }
                    }

                    modelDoc.ClearSelection2(true);
                    if (!SelectFeatureOrSketchByName(modelDoc, profSketch, false, 1))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PROFILE_NOT_FOUND", $"Profile sketch '{profSketch}' not found.");
                    if (!SelectFeatureOrSketchByName(modelDoc, pathSketch, true, 4))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", $"Path sketch/curve '{pathSketch}' not found.");
                    if (guideArray != null)
                    {
                        for (int i = 0; i < guideArray.Count; i++)
                        {
                            string gName = guideArray[i].Value<string>();
                            if (!SelectFeatureOrSketchByName(modelDoc, gName, true, 2))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "GUIDE_CURVE_SELECTION_FAILED", $"Guide curve '{gName}' not found.");
                        }
                    }

                    createdFeat = featureMgr.InsertSweepSurface2(
                        false, 0, false, false, 0, 0, 0, false, true, 0.0, false) as IFeature;
                }
                else if (featureType == "planar")
                {
                    string sketchName = (p?.Value<string>("sketch_name") ?? activeSketchName ?? "").Trim();
                    if (string.IsNullOrEmpty(sketchName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PROFILE_NOT_FOUND", "surface_feature(planar) requires an active closed planar sketch or sketch_name.");

                    modelDoc.ClearSelection2(true);
                    if (!SelectFeatureOrSketchByName(modelDoc, sketchName, false, 0))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", $"Sketch '{sketchName}' not found.");

                    bool ok = modelDoc.InsertPlanarRefSurface();
                    if (!ok)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PLANAR_SURFACE_FAILED", $"InsertPlanarRefSurface failed for sketch '{sketchName}'. Ensure the sketch is a closed planar loop.");
                }
                else
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", $"Unsupported surface feature_type '{featureType}'. Expected: extrude, revolve, loft, sweep, planar.");
                }

                modelDoc.EditRebuild3();
                IFeature newLast = createdFeat ?? GetLastTopLevelFeature(modelDoc);
                string newSheetName = FindNewBodyName(partDoc, (int)swBodyType_e.swSheetBody, beforeSheets);
                bool featureAdded = newLast != null && !string.Equals(newLast.Name, prevLastName, StringComparison.Ordinal);

                if (createdFeat == null && !featureAdded && string.IsNullOrEmpty(newSheetName))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SURFACE_CREATION_FAILED", $"surface_feature({featureType}) did not create a surface feature or sheet body.");

                // Record the new sheet body's runtime name first so pycompiler node_features binds directly
                // to the IBody2.Name for downstream knit_surface / thicken / mirror_body.
                var featList = new List<string>();
                if (!string.IsNullOrEmpty(newSheetName))
                    featList.Add(newSheetName);
                else if (newLast != null)
                    featList.Add(newLast.Name);
                if (newLast != null && !featList.Contains(newLast.Name))
                    featList.Add($"feature={newLast.Name}");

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
                        Features = featList,
                        StateVersion = newVersion
                    },
                    ResultGeometry = BuildBodySummary(modelDoc),
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", $"SurfaceFeature failed: {ex.Message}");
            }
        }

        // -------------------------------------------------------------------
        // Stage S3: Surface Finish (knit / thicken / mirror_body / combine)
        // -------------------------------------------------------------------
        public ExecutionResponse SurfaceFinishFeature(ToolRequest request)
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
                var partDoc = modelDoc as IPartDoc;
                if (modelDoc == null || partDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_PART", "No active PART document is open in SolidWorks.");

                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                JObject p = request.Params as JObject;
                string operation = (p?.Value<string>("operation") ?? "").Trim().ToLowerInvariant();
                if (string.IsNullOrEmpty(operation))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "surface_finish_feature requires operation: knit | thicken | mirror_body | combine.");

                var beforeSheets = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                var beforeSolids = GetBodyNames(partDoc, (int)swBodyType_e.swSolidBody);
                var featureMgr = modelDoc.FeatureManager;
                IFeature createdFeat = null;

                if (operation == "knit")
                {
                    string bodiesJson = p?.Value<string>("surface_bodies");
                    if (string.IsNullOrWhiteSpace(bodiesJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "knit requires surface_bodies JSON array (>= 1 surface body names).");
                    JArray bodyArr;
                    try { bodyArr = JArray.Parse(bodiesJson); }
                    catch
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "surface_bodies must be a valid JSON array of body names.");
                    }
                    if (bodyArr.Count < 1)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "knit requires at least 1 surface body.");

                    bool trySolid = p?.Value<bool?>("try_to_form_solid") ?? false;
                    bool mergeEnt = p?.Value<bool?>("merge_entities") ?? true;
                    bool gapCtrl = p?.Value<bool?>("gap_control") ?? false;
                    double knitTol = p?.Value<double?>("knit_tolerance") ?? 0.0001;

                    modelDoc.ClearSelection2(true);
                    for (int i = 0; i < bodyArr.Count; i++)
                    {
                        string bName = bodyArr[i].Value<string>();
                        if (!SelectBodyByName(modelDoc, bName, i > 0, 1, (int)swBodyType_e.swSheetBody))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Surface body '{bName}' not found for knit.");
                    }

                    createdFeat = featureMgr.InsertSewRefSurface(gapCtrl, trySolid, mergeEnt, knitTol, knitTol) as IFeature;
                }
                else if (operation == "thicken")
                {
                    string surfaceBody = (p?.Value<string>("surface_body") ?? "").Trim();
                    double thickness = p?.Value<double?>("thickness") ?? 0.0;
                    if (string.IsNullOrEmpty(surfaceBody) || thickness <= 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "thicken requires surface_body and thickness > 0 (meters).");

                    string sideStr = (p?.Value<string>("side") ?? "side1").Trim().ToLowerInvariant();
                    int dirCode = sideStr == "side2" ? 1 : (sideStr == "both" ? 2 : 0);
                    bool fillVol = p?.Value<bool?>("fill_volume") ?? false;
                    bool mergeResult = p?.Value<bool?>("merge_result") ?? true;

                    modelDoc.ClearSelection2(true);
                    if (!SelectBodyByName(modelDoc, surfaceBody, false, 1, (int)swBodyType_e.swSheetBody))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BODY_NOT_FOUND", $"Surface body '{surfaceBody}' not found for thicken.");

                    createdFeat = featureMgr.FeatureBossThicken(thickness, dirCode, 0, fillVol, mergeResult, true, true) as IFeature;
                }
                else if (operation == "mirror_body")
                {
                    string planeName = (p?.Value<string>("plane") ?? "").Trim();
                    string bodiesJson = p?.Value<string>("bodies");
                    if (string.IsNullOrEmpty(planeName) || string.IsNullOrWhiteSpace(bodiesJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "mirror_body requires plane and bodies JSON array.");
                    JArray bodyArr;
                    try { bodyArr = JArray.Parse(bodiesJson); }
                    catch
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "bodies must be a valid JSON array of body names.");
                    }
                    if (bodyArr.Count < 1)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "mirror_body requires at least 1 body.");

                    bool mergeSolids = p?.Value<bool?>("merge_solids") ?? false;
                    bool knitSurfaces = p?.Value<bool?>("knit_surfaces") ?? false;

                    modelDoc.ClearSelection2(true);
                    if (!SelectPlaneFlexible(modelDoc, planeName, false, 2))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PLANE_NOT_FOUND", $"Mirror plane '{planeName}' not found.");

                    for (int i = 0; i < bodyArr.Count; i++)
                    {
                        string bName = bodyArr[i].Value<string>();
                        if (!SelectBodyByName(modelDoc, bName, true, 256, null))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Body '{bName}' not found for mirror_body.");
                    }

                    createdFeat = featureMgr.InsertMirrorFeature2(true, false, mergeSolids, knitSurfaces, 0) as IFeature;
                }
                else if (operation == "combine")
                {
                    string combineType = (p?.Value<string>("combine_type") ?? "add").Trim().ToLowerInvariant();
                    string mainBodyName = (p?.Value<string>("main_body") ?? "").Trim();
                    string toolsJson = p?.Value<string>("tool_bodies");
                    if (string.IsNullOrEmpty(mainBodyName) || string.IsNullOrWhiteSpace(toolsJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "combine requires main_body and tool_bodies JSON array.");

                    JArray toolArr;
                    try { toolArr = JArray.Parse(toolsJson); }
                    catch
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "tool_bodies must be a valid JSON array of solid body names.");
                    }
                    if (toolArr.Count < 1)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "combine requires at least 1 tool body.");

                    int opCode;
                    switch (combineType)
                    {
                        case "add":      opCode = (int)swBodyOperationType_e.SWBODYADD; break;
                        case "subtract": opCode = (int)swBodyOperationType_e.SWBODYCUT; break;
                        case "common":   opCode = (int)swBodyOperationType_e.SWBODYINTERSECT; break;
                        default:
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", $"Unsupported combine_type '{combineType}'. Expected: add, subtract, common.");
                    }

                    modelDoc.ClearSelection2(true);
                    if (opCode == (int)swBodyOperationType_e.SWBODYCUT)
                    {
                        if (!SelectBodyByName(modelDoc, mainBodyName, false, 1, (int)swBodyType_e.swSolidBody))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Main solid body '{mainBodyName}' not found.");
                        for (int i = 0; i < toolArr.Count; i++)
                        {
                            string tName = toolArr[i].Value<string>();
                            if (!SelectBodyByName(modelDoc, tName, true, 2, (int)swBodyType_e.swSolidBody))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BODY_NOT_FOUND", $"Tool solid body '{tName}' not found.");
                        }
                    }
                    else
                    {
                        // SWBODYADD and SWBODYINTERSECT require all bodies selected at Mark=2 and MainBody=null.
                        if (!SelectBodyByName(modelDoc, mainBodyName, false, 2, (int)swBodyType_e.swSolidBody))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Main solid body '{mainBodyName}' not found.");
                        for (int i = 0; i < toolArr.Count; i++)
                        {
                            string tName = toolArr[i].Value<string>();
                            if (!SelectBodyByName(modelDoc, tName, true, 2, (int)swBodyType_e.swSolidBody))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BODY_NOT_FOUND", $"Tool solid body '{tName}' not found.");
                        }
                    }

                    createdFeat = featureMgr.InsertCombineFeature(opCode, null, null) as IFeature;
                }
                else
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", $"Unsupported surface finish operation '{operation}'. Expected: knit, thicken, mirror_body, combine.");
                }

                if (createdFeat == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SURFACE_FINISH_FAILED", $"surface_finish_feature({operation}) returned null.");

                modelDoc.EditRebuild3();
                string newSolidName = FindNewBodyName(partDoc, (int)swBodyType_e.swSolidBody, beforeSolids);
                string newSheetName = FindNewBodyName(partDoc, (int)swBodyType_e.swSheetBody, beforeSheets);
                // If knit(try_to_form_solid=true) produced a closed knitted sheet body without auto-solidifying,
                // attempt FeatureBossThicken(FillVolume=true) as a deterministic solid-closure pass.
                bool solidClosureFallback = false;
                if (operation == "knit" && (p?.Value<bool?>("try_to_form_solid") ?? false)
                    && string.IsNullOrEmpty(newSolidName) && !string.IsNullOrEmpty(newSheetName))
                {
                    modelDoc.ClearSelection2(true);
                    if (SelectBodyByName(modelDoc, newSheetName, false, 1, (int)swBodyType_e.swSheetBody))
                    {
                        var fillFeat = featureMgr.FeatureBossThicken(0.001, 0, 0, true, true, true, true) as IFeature;
                        if (fillFeat != null)
                        {
                            modelDoc.EditRebuild3();
                            createdFeat = fillFeat;
                            newSolidName = FindNewBodyName(partDoc, (int)swBodyType_e.swSolidBody, beforeSolids);
                            solidClosureFallback = true;
                        }
                    }
                }
                var featList = new List<string>();
                if (!string.IsNullOrEmpty(newSolidName))
                    featList.Add(newSolidName);
                else if (!string.IsNullOrEmpty(newSheetName))
                    featList.Add(newSheetName);
                else
                    featList.Add(createdFeat.Name);
                if (!featList.Contains(createdFeat.Name))
                    featList.Add($"feature={createdFeat.Name}");
                if (solidClosureFallback)
                    featList.Add("solid_closure_fallback=true");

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
                        Features = featList,
                        StateVersion = newVersion
                    },
                    ResultGeometry = BuildBodySummary(modelDoc),
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", $"SurfaceFinishFeature failed: {ex.Message}");
            }
        }
    }
}
