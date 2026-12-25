using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;
using SolidworksExecution.Infrastructure;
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
                double? requestedKnitTol = null;
                double? effectiveKnitTol = null;

                if (featureType == "extrude")
                {
                    double depth = p?.Value<double?>("depth") ?? 0.0;
                    if (depth <= 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "surface_feature(extrude) requires depth > 0 (meters).");
                    bool reverse = p?.Value<bool?>("reverse") ?? false;
                    bool midPlane = p?.Value<bool?>("mid_plane") ?? false;
                    bool capEnds = p?.Value<bool?>("cap_ends") ?? false;
                    double draftAngleDeg = p?.Value<double?>("draft_angle_deg") ?? 0.0;
                    bool draftOutward = p?.Value<bool?>("draft_outward") ?? false;
                    string directionPlane = (p?.Value<string>("direction_plane") ?? "").Trim();
                    string sketchName = (p?.Value<string>("sketch_name") ?? activeSketchName ?? "").Trim();
                    if (string.IsNullOrEmpty(sketchName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PROFILE_NOT_FOUND", "surface_feature(extrude) requires an active sketch or sketch_name.");

                    modelDoc.ClearSelection2(true);
                    if (!SelectFeatureOrSketchByName(modelDoc, sketchName, false, 0))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", $"Sketch '{sketchName}' not found.");
                    if (!string.IsNullOrEmpty(directionPlane))
                    {
                        SelectPlaneFlexible(modelDoc, directionPlane, true, 16);
                    }

                    int endCond = midPlane ? (int)swEndConditions_e.swEndCondMidPlane : (int)swEndConditions_e.swEndCondBlind;
                    bool d1DraftOn = Math.Abs(draftAngleDeg) > 1e-9;
                    double d1DraftRad = Math.Abs(draftAngleDeg) * Math.PI / 180.0;
                    string prevExtFeat = (modelDoc.Extension.GetLastFeatureAdded() as IFeature)?.Name ?? "";
                    featureMgr.FeatureExtruRefSurface3(
                        true, reverse, 0, 0.0,
                        endCond, 0, depth, 0.0,
                        d1DraftOn, false, draftOutward, false, d1DraftRad, 0.0,
                        false, false, false, false,
                        capEnds, capEnds, false, false);
                    string afterExtFeat = (modelDoc.Extension.GetLastFeatureAdded() as IFeature)?.Name ?? "";
                    if (string.Equals(prevExtFeat, afterExtFeat, StringComparison.OrdinalIgnoreCase) && d1DraftOn)
                    {
                        // v0.26.12: 3D-sketch surface extrudes with small draft (e.g. 2 deg over 2mm) can fail
                        // in FeatureExtruRefSurface3; retry once without draft on the exact same profile & direction.
                        modelDoc.ClearSelection2(true);
                        SelectFeatureOrSketchByName(modelDoc, sketchName, false, 0);
                        if (!string.IsNullOrEmpty(directionPlane))
                            SelectPlaneFlexible(modelDoc, directionPlane, true, 16);
                        featureMgr.FeatureExtruRefSurface3(
                            true, reverse, 0, 0.0,
                            endCond, 0, depth, 0.0,
                            false, false, false, false, 0.0, 0.0,
                            false, false, false, false,
                            capEnds, capEnds, false, false);
                    }
                }
                else if (featureType == "revolve")
                {
                    double angleDeg = p?.Value<double?>("angle") ?? 360.0;
                    double angleRad = angleDeg * Math.PI / 180.0;
                    bool hasExplicitAxis = p?["axis_x1"] != null || p?["axis_y1"] != null
                        || p?["axis_x2"] != null || p?["axis_y2"] != null;
                    double ax1 = p?.Value<double?>("axis_x1") ?? 0.0;
                    double ay1 = p?.Value<double?>("axis_y1") ?? 0.0;
                    double ax2 = p?.Value<double?>("axis_x2") ?? 0.0;
                    double ay2 = p?.Value<double?>("axis_y2") ?? 0.001;
                    string sketchName = (p?.Value<string>("sketch_name") ?? activeSketchName ?? "").Trim();
                    if (string.IsNullOrEmpty(sketchName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PROFILE_NOT_FOUND", "surface_feature(revolve) requires an active sketch or sketch_name.");

                    // v0.18.4 (P0-1): Plane-independent axis selection for surface_feature(revolve).
                    // Enumerate ISketch.GetSketchSegments() on the target sketch (in 2D sketch coords),
                    // match the construction centerline by endpoints (or auto-pick the unique construction
                    // line when axis_x1..y2 are omitted), and select it via ISketchSegment.Select4(true, Mark=16)
                    // with a true 3D-transformed SelectByID2 fallback. Works across Front/Top/Right/offset planes.
                    IFeature skFeat = FindFeatureByName(modelDoc, sketchName, null);
                    if (skFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", $"Sketch '{sketchName}' not found.");
                    ISketch skObj = skFeat.GetSpecificFeature2() as ISketch;
                    ISketchSegment matchedAxisSeg = null;
                    double[] matchedMid3D = null;
                    var candLines = new List<string>();
                    if (skObj != null)
                    {
                        var skSegs = skObj.GetSketchSegments() as object[];
                        if (skSegs != null)
                        {
                            double bestDist = 1e-3; // 1 mm tolerance
                            bool bestIsCon = false;
                            var conLines = new List<ISketchSegment>();
                            foreach (var obj in skSegs)
                            {
                                var ln = obj as ISketchLine;
                                if (ln == null) continue;
                                var seg = obj as ISketchSegment;
                                var lp1 = ln.IGetStartPoint2();
                                var lp2 = ln.IGetEndPoint2();
                                if (lp1 == null || lp2 == null) continue;
                                bool isCon = seg != null && seg.ConstructionGeometry;
                                if (isCon) conLines.Add(seg);
                                if (candLines.Count < 8)
                                    candLines.Add($"({lp1.X:G6},{lp1.Y:G6})-({lp2.X:G6},{lp2.Y:G6}){(isCon ? "[con]" : "")}");

                                if (hasExplicitAxis)
                                {
                                    double dFwd = Math.Sqrt(Math.Pow(lp1.X - ax1, 2) + Math.Pow(lp1.Y - ay1, 2))
                                                + Math.Sqrt(Math.Pow(lp2.X - ax2, 2) + Math.Pow(lp2.Y - ay2, 2));
                                    double dRev = Math.Sqrt(Math.Pow(lp1.X - ax2, 2) + Math.Pow(lp1.Y - ay2, 2))
                                                + Math.Sqrt(Math.Pow(lp2.X - ax1, 2) + Math.Pow(lp2.Y - ay1, 2));
                                    double dMin = Math.Min(dFwd, dRev);
                                    if (dMin < bestDist || (Math.Abs(dMin - bestDist) < 1e-9 && isCon && !bestIsCon))
                                    {
                                        bestDist = dMin;
                                        bestIsCon = isCon;
                                        matchedAxisSeg = seg;
                                    }
                                }
                            }
                            bool isDefaultAxisSentinel = hasExplicitAxis
                                && Math.Abs(ax1) < 1e-9 && Math.Abs(ay1) < 1e-9
                                && Math.Abs(ax2) < 1e-9 && Math.Abs(ay2 - 0.001) < 1e-9;
                            if (matchedAxisSeg == null && (!hasExplicitAxis || isDefaultAxisSentinel) && conLines.Count == 1)
                            {
                                matchedAxisSeg = conLines[0];
                            }
                            if (matchedAxisSeg != null)
                            {
                                try
                                {
                                    var mln = matchedAxisSeg as ISketchLine;
                                    var mp1 = mln?.IGetStartPoint2();
                                    var mp2 = mln?.IGetEndPoint2();
                                    if (mp1 != null && mp2 != null)
                                    {
                                        double mx = (mp1.X + mp2.X) / 2.0;
                                        double my = (mp1.Y + mp2.Y) / 2.0;
                                        var xform = skObj.ModelToSketchTransform as IMathTransform;
                                        var invXform = xform?.Inverse() as IMathTransform;
                                        var mathUtil = _solidWorks.IGetMathUtility();
                                        if (invXform != null && mathUtil != null)
                                        {
                                            var mpt = mathUtil.CreatePoint(new double[] { mx, my, 0.0 }) as IMathPoint;
                                            var mpt3 = mpt?.MultiplyTransform(invXform) as IMathPoint;
                                            var arr3 = mpt3?.ArrayData as double[];
                                            if (arr3 != null && arr3.Length >= 3)
                                                matchedMid3D = arr3;
                                        }
                                        if (matchedMid3D == null)
                                            matchedMid3D = new double[] { mx, my, 0.0 };
                                    }
                                }
                                catch { }
                            }
                        }
                    }

                    if (matchedAxisSeg == null)
                    {
                        string avail = candLines.Count > 0 ? $" Available sketch lines: [{string.Join(", ", candLines)}]." : "";
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SURFACE_CREATION_FAILED",
                            $"surface_feature(revolve) could not find a matching axis segment in sketch '{sketchName}' " +
                            (hasExplicitAxis ? $"at ({ax1:G6},{ay1:G6})-({ax2:G6},{ay2:G6})" : "(no unique construction centerline)") +
                            $".{avail} Add a construction centerline and pass matching 2D sketch-frame axis_x1/y1..axis_x2/y2.");
                    }

                    modelDoc.ClearSelection2(true);
                    if (!SelectFeatureOrSketchByName(modelDoc, sketchName, false, 0))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", $"Sketch '{sketchName}' not found.");
                    int sheetBefore = ((modelDoc as IPartDoc)?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[])?.Length ?? 0;

                    var selMgrRev = modelDoc.SelectionManager as ISelectionMgr;
                    var selDataAxis = selMgrRev?.CreateSelectData();
                    if (selDataAxis != null) selDataAxis.Mark = 16;
                    bool axisSelected = matchedAxisSeg.Select4(true, selDataAxis);
                    if (!axisSelected && matchedMid3D != null)
                    {
                        axisSelected = modelDoc.Extension.SelectByID2(
                            "", "SKETCHSEGMENT", matchedMid3D[0], matchedMid3D[1], matchedMid3D[2],
                            true, 16, null, 0);
                    }
                    if (!axisSelected)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SURFACE_CREATION_FAILED",
                            $"surface_feature(revolve) found axis segment in sketch '{sketchName}' but could not select it with Mark=16.");

                    createdFeat = featureMgr.FeatureRevolve2(
                        true, false, false, false, false, false,
                        0, 0, angleRad, 0.0, false, false,
                        0.0, 0.0, 0, 0.0, 0.0,
                        false, false, false) as IFeature;
                    int sheetAfter = ((modelDoc as IPartDoc)?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[])?.Length ?? 0;
                    if (createdFeat == null || sheetAfter <= sheetBefore)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SURFACE_CREATION_FAILED",
                            $"surface_feature(revolve) produced no new sheet body (sketch='{sketchName}', sheet_bodies {sheetBefore}->{sheetAfter}). Ensure the sketch has a valid profile and axis segment.");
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
                    Func<string, short> mapLoftTan = s =>
                    {
                        if (s == "normal_to_profile") return (short)swTangencyType_e.swTangencyNormalToProfile;
                        if (s == "direction_vector") return (short)swTangencyType_e.swTangencyDirectionVector;
                        if (s == "tangent" || s == "g1" || s == "all_faces" || s == "curvature" || s == "g2")
                            return (short)swTangencyType_e.swTangencyAllFaces;
                        return (short)swTangencyType_e.swTangencyNone;
                    };
                    short startTanCode = mapLoftTan(startTanStr);
                    short endTanCode = mapLoftTan(endTanStr);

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
                    string pathEdgeIdxRaw = (p?.Value<string>("path_edge_indices") ?? "").Trim();
                    string profSketch = (p?.Value<string>("sketch_name") ?? activeSketchName ?? "").Trim();
                    bool circularProfile = p?.Value<bool?>("circular_profile") ?? false;
                    double circularDiameter = p?.Value<double?>("circular_diameter") ?? 0.0;
                    bool hasPathEdges = !string.IsNullOrEmpty(pathEdgeIdxRaw);

                    Func<bool, bool> selectPath = (bool append) =>
                    {
                        if (!string.IsNullOrEmpty(pathSketch))
                            return SelectFeatureOrSketchByName(modelDoc, pathSketch, append, 4);
                        if (hasPathEdges)
                        {
                            var idxArr = JArray.Parse(pathEdgeIdxRaw);
                            var allEdges = new List<IEdge>();
                            foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                            {
                                var bodies = partDoc.GetBodies2(bt, true) as object[];
                                if (bodies == null) continue;
                                foreach (var bo in bodies)
                                {
                                    var b = bo as IBody2;
                                    var edges = b?.GetEdges() as object[];
                                    if (edges == null) continue;
                                    foreach (var eo in edges)
                                        if (eo is IEdge ed) allEdges.Add(ed);
                                }
                            }
                            var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                            var sd4 = selMgr?.CreateSelectData();
                            if (sd4 != null) sd4.Mark = 4;
                            int selCount = 0;
                            foreach (var tok in idxArr)
                            {
                                int idx = tok.Value<int>();
                                if (idx >= 0 && idx < allEdges.Count)
                                {
                                    var ent = allEdges[idx] as IEntity;
                                    if (ent != null && ent.Select4(append || selCount > 0, sd4))
                                        selCount++;
                                }
                            }
                            return selCount > 0;
                        }
                        return false;
                    };

                    if (circularProfile && circularDiameter > 0)
                    {
                        if (string.IsNullOrEmpty(pathSketch) && !hasPathEdges)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "surface_feature(sweep, circular_profile=true) requires path_sketch or path_edge_indices.");
                        modelDoc.ClearSelection2(true);
                        if (!selectPath(false))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SKETCH_NOT_FOUND", $"Path sketch/curve/edges '{pathSketch}{pathEdgeIdxRaw}' not found.");
                        createdFeat = featureMgr.InsertSweepSurface3(
                            false, 0, false, false, 0, 0, 0, false, true, 0.0, false,
                            true, circularDiameter, 0) as IFeature;
                    }
                    else
                    {
                    if ((string.IsNullOrEmpty(pathSketch) && !hasPathEdges) || string.IsNullOrEmpty(profSketch))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_feature(sweep) requires active profile sketch (or sketch_name) and path_sketch or path_edge_indices.");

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
                    if (!selectPath(true))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", $"Path sketch/curve/edges '{pathSketch}{pathEdgeIdxRaw}' not found.");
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
                else if (featureType == "offset")
                {
                    // Stage S5 (v0.15.0): Offset Surface (IModelDoc2.InsertOffsetSurface)
                    double dist = p?.Value<double?>("distance") ?? 0.0;
                    if (dist < 0.0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "surface_feature(offset) requires 'distance' >= 0 meters (0 = copy surface).");
                    bool rev = p?.Value<bool?>("reverse") ?? false;
                    string surfBody = (p?.Value<string>("surface_body") ?? "").Trim();
                    string fIdxRaw = (p?.Value<string>("face_indices") ?? "").Trim();

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sd1 = selMgr?.CreateSelectData();
                    if (sd1 != null) sd1.Mark = 1;
                    int selCount = 0;

                    if (!string.IsNullOrEmpty(surfBody))
                    {
                        var bodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                        IBody2 targetBody = null;
                        if (bodies != null)
                        {
                            foreach (var bObj in bodies)
                            {
                                var b = bObj as IBody2;
                                if (b != null && string.Equals(b.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                {
                                    targetBody = b;
                                    break;
                                }
                            }
                            // v0.26.10 + v0.26.12: Track in-place renamed/knitted/trimmed sheet bodies via
                            // BOTH IBody2.GetFeatures() AND forward GetChildren() BFS, picking the largest-area
                            // descendant so tiny trim remnants (e.g. 曲面-剪裁2) never shadow the main shell.
                            double bestMatchArea = -1.0;
                            object[] bestDirectFaces = null;
                            if (targetBody == null)
                            {
                                foreach (var bObj in bodies)
                                {
                                    var b = bObj as IBody2;
                                    var bfArr = b?.GetFeatures() as object[];
                                    bool matched = false;
                                    if (bfArr != null)
                                    {
                                        foreach (var fo in bfArr)
                                        {
                                            if (fo is IFeature bf && string.Equals(bf.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                            { matched = true; break; }
                                        }
                                    }
                                    if (matched)
                                    {
                                        double totA = 0.0;
                                        var bfa = b.GetFaces() as object[];
                                        if (bfa != null)
                                            foreach (var fObj in bfa)
                                                if (fObj is IFace2 ff) { try { totA += ff.GetArea(); } catch { } }
                                        if (totA > bestMatchArea) { bestMatchArea = totA; targetBody = b; }
                                    }
                                }
                                var srcFeat = FindFeatureByName(modelDoc, surfBody, null);
                                if (srcFeat != null)
                                {
                                    var fDirect = srcFeat.GetFaces() as object[];
                                    if (fDirect != null && fDirect.Length > 0)
                                    {
                                        double totA = 0.0;
                                        foreach (var fObj in fDirect)
                                            if (fObj is IFace2 ff) { try { totA += ff.GetArea(); } catch { } }
                                        if (totA > bestMatchArea) { bestMatchArea = totA; bestDirectFaces = fDirect; }
                                    }
                                    var bodyByBase = new Dictionary<string, List<IBody2>>(StringComparer.OrdinalIgnoreCase);
                                    foreach (var bObj in bodies)
                                    {
                                        var b = bObj as IBody2;
                                        if (b == null || string.IsNullOrEmpty(b.Name)) continue;
                                        string bn = b.Name;
                                        if (!bodyByBase.ContainsKey(bn)) bodyByBase[bn] = new List<IBody2>();
                                        bodyByBase[bn].Add(b);
                                        int brk = bn.IndexOf('[');
                                        if (brk > 0)
                                        {
                                            string baseN = bn.Substring(0, brk);
                                            if (!bodyByBase.ContainsKey(baseN)) bodyByBase[baseN] = new List<IBody2>();
                                            bodyByBase[baseN].Add(b);
                                        }
                                    }
                                    var q = new Queue<IFeature>();
                                    var visited = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                    q.Enqueue(srcFeat);
                                    visited.Add(srcFeat.Name ?? "");
                                    int hops = 0;
                                    while (q.Count > 0 && hops++ < 32)
                                    {
                                        var cur = q.Dequeue();
                                        var ch = cur.GetChildren() as object[];
                                        if (ch == null) continue;
                                        foreach (var co in ch)
                                        {
                                            if (!(co is IFeature cf) || string.IsNullOrEmpty(cf.Name) || !visited.Add(cf.Name))
                                                continue;
                                            if (bodyByBase.TryGetValue(cf.Name, out var candBodies))
                                            {
                                                foreach (var cb in candBodies)
                                                {
                                                    var cbFaces = cb.GetFaces() as object[];
                                                    if (cbFaces == null || cbFaces.Length == 0 || cbFaces.Length > 6) continue;
                                                    double totA = 0.0;
                                                    foreach (var fObj in cbFaces)
                                                        if (fObj is IFace2 ff) { try { totA += ff.GetArea(); } catch { } }
                                                    if (totA > bestMatchArea)
                                                    {
                                                        bestMatchArea = totA;
                                                        bestDirectFaces = cbFaces;
                                                        targetBody = cb;
                                                    }
                                                }
                                            }
                                            var cfFaces = cf.GetFaces() as object[];
                                            if (cfFaces != null && cfFaces.Length > 0 && cfFaces.Length <= 6)
                                            {
                                                double totA = 0.0;
                                                foreach (var fObj in cfFaces)
                                                    if (fObj is IFace2 ff) { try { totA += ff.GetArea(); } catch { } }
                                                if (totA > bestMatchArea)
                                                {
                                                    bestMatchArea = totA;
                                                    bestDirectFaces = cfFaces;
                                                }
                                            }
                                            q.Enqueue(cf);
                                        }
                                    }
                                }
                                if (bestDirectFaces != null)
                                {
                                    foreach (var fObj in bestDirectFaces)
                                    {
                                        var ent = fObj as IEntity;
                                        if (ent != null && ent.Select4(selCount > 0, sd1))
                                            selCount++;
                                    }
                                }
                            }
                            if (targetBody == null && selCount == 0)
                            {
                                var allSheetBodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                if (allSheetBodies != null)
                                {
                                    foreach (var bObj in allSheetBodies)
                                    {
                                        var b = bObj as IBody2;
                                        if (b != null && string.Equals(b.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                        { targetBody = b; break; }
                                    }
                                }
                            }
                        }
                        if (targetBody == null && selCount == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Surface body '{surfBody}' not found for surface_offset.");
                        if (selCount == 0 && targetBody != null)
                        {
                            var bFaces = targetBody.GetFaces() as object[];
                            if (bFaces != null)
                            {
                                foreach (var fObj in bFaces)
                                {
                                    var ent = fObj as IEntity;
                                    if (ent != null && ent.Select4(selCount > 0, sd1))
                                        selCount++;
                                }
                            }
                        }
                    }
                    else if (!string.IsNullOrEmpty(fIdxRaw))
                    {
                        var idxArr = JArray.Parse(fIdxRaw);
                        var allFaces = new List<IFace2>();
                        foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                        {
                            var bodies = partDoc.GetBodies2(bt, true) as object[];
                            if (bodies == null) continue;
                            foreach (var bObj in bodies)
                            {
                                var bFaces = (bObj as IBody2)?.GetFaces() as object[];
                                if (bFaces == null) continue;
                                foreach (var fObj in bFaces)
                                    if (fObj is IFace2 ff) allFaces.Add(ff);
                            }
                        }
                        foreach (var tok in idxArr)
                        {
                            int fi = tok.Value<int>();
                            if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(selCount > 0, sd1))
                                selCount++;
                        }
                    }

                    if (selCount == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", "surface_feature(offset) selected 0 faces. Pass 'surface_body' or valid 'face_indices'.");

                    modelDoc.InsertOffsetSurface(dist, rev);
                    modelDoc.ClearSelection2(true);
                }
                else if (featureType == "extend")
                {
                    // Stage S5 (v0.15.0): Extend Surface (IModelDoc2.InsertExtendSurface)
                    double dist = p?.Value<double?>("distance") ?? 0.0;
                    if (dist <= 0.0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "surface_feature(extend) requires 'distance' > 0 meters.");
                    bool extendLinear = p?.Value<bool?>("extend_linear") ?? false;
                    string surfBody = (p?.Value<string>("surface_body") ?? "").Trim();
                    string eIdxRaw = (p?.Value<string>("edge_indices") ?? "").Trim();

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sd1 = selMgr?.CreateSelectData();
                    if (sd1 != null) sd1.Mark = 1;
                    int selCount = 0;

                    if (!string.IsNullOrEmpty(eIdxRaw))
                    {
                        var idxArr = JArray.Parse(eIdxRaw);
                        var allEdges = new List<IEdge>();
                        foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                        {
                            var bodies = partDoc.GetBodies2(bt, true) as object[];
                            if (bodies == null) continue;
                            foreach (var bObj in bodies)
                            {
                                var bEdges = (bObj as IBody2)?.GetEdges() as object[];
                                if (bEdges == null) continue;
                                foreach (var eObj in bEdges)
                                    if (eObj is IEdge ee) allEdges.Add(ee);
                            }
                        }
                        foreach (var tok in idxArr)
                        {
                            int ei = tok.Value<int>();
                            if (ei >= 0 && ei < allEdges.Count && ((IEntity)allEdges[ei]).Select4(selCount > 0, sd1))
                                selCount++;
                        }
                    }
                    else if (!string.IsNullOrEmpty(surfBody))
                    {
                        var bodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                        IBody2 targetBody = null;
                        var ownerFaces = new List<IFace2>();
                        if (bodies != null)
                        {
                            foreach (var bObj in bodies)
                            {
                                var b = bObj as IBody2;
                                if (b != null && string.Equals(b.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                {
                                    targetBody = b;
                                    break;
                                }
                            }
                            // v0.26.4: When a surface feature (e.g. Ruled Surface with trim_and_knit=true) was knitted/merged
                            // into another body, b.Name reflects the latest feature — fall back to faces owned by surfBody.
                            if (targetBody == null)
                            {
                                var featLookupNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { surfBody };
                                string fbBody = (p?.Value<string>("fallback_surface_body") ?? "").Trim();
                                if (!string.IsNullOrEmpty(fbBody)) featLookupNames.Add(fbBody);
                                try
                                {
                                    var sfFeat = partDoc.FeatureByName(surfBody) as IFeature;
                                    if (sfFeat != null)
                                    {
                                        var sfFaces = sfFeat.GetFaces() as object[];
                                        if (sfFaces != null)
                                            foreach (var fo in sfFaces)
                                                if (fo is IFace2 f2) { ownerFaces.Add(f2); if (targetBody == null) targetBody = f2.GetBody() as IBody2; }
                                        if (targetBody == null)
                                        {
                                            var pArr = sfFeat.GetParents() as object[];
                                            if (pArr != null)
                                                foreach (var po in pArr)
                                                    if (po is IFeature pf && !string.IsNullOrEmpty(pf.Name))
                                                        featLookupNames.Add(pf.Name);
                                        }
                                    }
                                }
                                catch { }
                                if (targetBody == null)
                                {
                                    foreach (var bObj in bodies)
                                    {
                                        var b = bObj as IBody2;
                                        if (b != null && !string.IsNullOrEmpty(b.Name) && featLookupNames.Contains(b.Name))
                                        {
                                            targetBody = b;
                                            break;
                                        }
                                        var bFaces = b?.GetFaces() as object[];
                                        if (bFaces == null) continue;
                                        foreach (var fo in bFaces)
                                        {
                                            var f2 = fo as IFace2;
                                            if (f2 == null) continue;
                                            string fOwner = "";
                                            try { fOwner = (f2.GetFeature() as IFeature)?.Name ?? ""; } catch { }
                                            if (featLookupNames.Contains(fOwner))
                                            {
                                                ownerFaces.Add(f2);
                                                if (targetBody == null) targetBody = b;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        if (targetBody == null && bodies != null)
                        {
                            // v0.26.12: Forward GetChildren() BFS for bodies renamed by downstream DeleteFace/Trim/Knit
                            var srcFeatExt = FindFeatureByName(modelDoc, surfBody, null);
                            if (srcFeatExt != null)
                            {
                                var bodyByBaseE = new Dictionary<string, IBody2>(StringComparer.OrdinalIgnoreCase);
                                foreach (var bObj in bodies)
                                {
                                    var b = bObj as IBody2;
                                    if (b == null || string.IsNullOrEmpty(b.Name)) continue;
                                    bodyByBaseE[b.Name] = b;
                                    int brk = b.Name.IndexOf('[');
                                    if (brk > 0) bodyByBaseE[b.Name.Substring(0, brk)] = b;
                                }
                                var qe = new Queue<IFeature>();
                                var vise = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                qe.Enqueue(srcFeatExt); vise.Add(srcFeatExt.Name ?? "");
                                int hopsE = 0;
                                while (qe.Count > 0 && hopsE++ < 32 && targetBody == null)
                                {
                                    var cur = qe.Dequeue();
                                    var ch = cur.GetChildren() as object[];
                                    if (ch == null) continue;
                                    foreach (var co in ch)
                                    {
                                        if (!(co is IFeature cf) || string.IsNullOrEmpty(cf.Name) || !vise.Add(cf.Name)) continue;
                                        if (bodyByBaseE.TryGetValue(cf.Name, out var cb)) { targetBody = cb; break; }
                                        qe.Enqueue(cf);
                                    }
                                }
                                // Meet-in-the-middle: check if any live body's GetFeatures() or 1-hop parents overlap vise
                                if (targetBody == null)
                                {
                                    foreach (var bObj in bodies)
                                    {
                                        var b = bObj as IBody2;
                                        var bfa = b?.GetFeatures() as object[];
                                        if (bfa == null) continue;
                                        foreach (var fo in bfa)
                                        {
                                            if (fo is IFeature bf && vise.Contains(bf.Name ?? ""))
                                            { targetBody = b; break; }
                                        }
                                        if (targetBody != null) break;
                                    }
                                }
                            }
                        }
                        if (targetBody == null && bodies != null)
                        {
                            // v0.26.12: Geometric target_point fallback when renamed/trimmed body name is no longer
                            // reachable via GetChildren() (e.g. DeleteFace -> SplitLine -> DeleteFace).
                            string tpRaw = (p?.Value<string>("target_point") ?? "").Trim();
                            if (!string.IsNullOrEmpty(tpRaw))
                            {
                                try
                                {
                                    var tpArr = JArray.Parse(tpRaw);
                                    if (tpArr.Count >= 3)
                                    {
                                        double px = tpArr[0].Value<double>(), py = tpArr[1].Value<double>(), pz = tpArr[2].Value<double>();
                                        double bestD = 0.03;
                                        foreach (var bObj in bodies)
                                        {
                                            var b = bObj as IBody2;
                                            var bfs = b?.GetFaces() as object[];
                                            if (bfs == null) continue;
                                            foreach (var fo in bfs)
                                            {
                                                if (fo is IFace2 f2)
                                                {
                                                    var cp = f2.GetClosestPointOn(px, py, pz) as double[];
                                                    if (cp != null && cp.Length >= 3)
                                                    {
                                                        double d = Math.Sqrt((cp[0] - px) * (cp[0] - px) + (cp[1] - py) * (cp[1] - py) + (cp[2] - pz) * (cp[2] - pz));
                                                        if (d < bestD) { bestD = d; targetBody = b; }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                                catch { }
                            }
                        }
                        if (targetBody == null)
                        {
                            var availBodies = new List<string>();
                            if (bodies != null) foreach (var bObj in bodies) if (bObj is IBody2 b && !string.IsNullOrEmpty(b.Name)) availBodies.Add(b.Name);
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Surface body '{surfBody}' not found for surface_extend. Available sheet bodies: [{string.Join(", ", availBodies)}]");
                        }
                        var edgesToSelect = new List<IEdge>();
                        if (ownerFaces.Count > 0)
                        {
                            foreach (var f2 in ownerFaces)
                            {
                                var fEdges = f2.GetEdges() as object[];
                                if (fEdges == null) continue;
                                foreach (var eo in fEdges)
                                {
                                    var ed = eo as IEdge;
                                    if (ed == null) continue;
                                    var adj = ed.GetTwoAdjacentFaces2() as object[];
                                    int adjCnt = 0;
                                    if (adj != null) foreach (var ao in adj) if (ao != null) adjCnt++;
                                    if (adjCnt <= 1) edgesToSelect.Add(ed);
                                }
                            }
                        }
                        if (edgesToSelect.Count == 0)
                        {
                            var bEdges = targetBody.GetEdges() as object[];
                            if (bEdges != null)
                            {
                                foreach (var eObj in bEdges)
                                {
                                    if (!(eObj is IEdge ed)) continue;
                                    var adj = ed.GetTwoAdjacentFaces2() as object[];
                                    int adjCnt = 0;
                                    if (adj != null) foreach (var ao in adj) if (ao != null) adjCnt++;
                                    if (adjCnt <= 1) edgesToSelect.Add(ed);
                                }
                            }
                        }
                        // v0.26.12: When target_point is supplied (from edge_anchors[0].near), select ONLY the
                        // single open edge closest to target_point instead of all 4 edges of the body (prevents
                        // corner self-intersection on ruled/freeform surfaces).
                        string tpRawSel = (p?.Value<string>("target_point") ?? "").Trim();
                        if (!string.IsNullOrEmpty(tpRawSel) && edgesToSelect.Count > 1)
                        {
                            try
                            {
                                var tpArr = JArray.Parse(tpRawSel);
                                if (tpArr.Count >= 3)
                                {
                                    double px = tpArr[0].Value<double>(), py = tpArr[1].Value<double>(), pz = tpArr[2].Value<double>();
                                    IEdge bestEd = null;
                                    double bestEdDist = double.MaxValue;
                                    foreach (var ed in edgesToSelect)
                                    {
                                        var cp = ed.GetClosestPointOn(px, py, pz) as double[];
                                        if (cp != null && cp.Length >= 3)
                                        {
                                            double d = Math.Sqrt((cp[0] - px) * (cp[0] - px) + (cp[1] - py) * (cp[1] - py) + (cp[2] - pz) * (cp[2] - pz));
                                            if (d < bestEdDist) { bestEdDist = d; bestEd = ed; }
                                        }
                                    }
                                    if (bestEd != null)
                                        edgesToSelect = new List<IEdge> { bestEd };
                                }
                            }
                            catch { }
                        }
                        foreach (var ed in edgesToSelect)
                        {
                            var ent = ed as IEntity;
                            if (ent != null && ent.Select4(selCount > 0, sd1))
                                selCount++;
                        }
                    }
                    else if (!string.IsNullOrEmpty(eIdxRaw))
                    {
                        var idxArr = JArray.Parse(eIdxRaw);
                        var allEdges = new List<IEdge>();
                        foreach (int bt in new[] { (int)swBodyType_e.swSheetBody, (int)swBodyType_e.swSolidBody })
                        {
                            var bodies = partDoc.GetBodies2(bt, true) as object[];
                            if (bodies == null) continue;
                            foreach (var bObj in bodies)
                            {
                                var bEdges = (bObj as IBody2)?.GetEdges() as object[];
                                if (bEdges == null) continue;
                                foreach (var eObj in bEdges)
                                    if (eObj is IEdge ee) allEdges.Add(ee);
                            }
                        }
                        foreach (var tok in idxArr)
                        {
                            int ei = tok.Value<int>();
                            if (ei >= 0 && ei < allEdges.Count && ((IEntity)allEdges[ei]).Select4(selCount > 0, sd1))
                                selCount++;
                        }
                    }

                    if (selCount == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", "surface_feature(extend) selected 0 edges. Pass 'surface_body' or valid 'edge_indices'.");

                    // Save selected edges so retry can re-select them if SW cleared selection on failed extend
                    var selEdgesForRetry = new List<IEntity>();
                    int curSelCnt = selMgr != null ? selMgr.GetSelectedObjectCount2(-1) : 0;
                    for (int si = 1; si <= curSelCnt; si++)
                        if (selMgr.GetSelectedObject6(si, -1) is IEntity se) selEdgesForRetry.Add(se);

                    string extPrevFeat = (modelDoc.Extension.GetLastFeatureAdded() as IFeature)?.Name ?? "";
                    modelDoc.InsertExtendSurface(extendLinear, 0 /* swExtendSurfaceDistance */, dist);
                    // v0.26.4 + v0.26.12: Re-select saved edges before Linear tangent retry and half-distance retry
                    string extAfterFeat = (modelDoc.Extension.GetLastFeatureAdded() as IFeature)?.Name ?? "";
                    if (!extendLinear && string.Equals(extAfterFeat, extPrevFeat, StringComparison.Ordinal))
                    {
                        modelDoc.ClearSelection2(true);
                        for (int si = 0; si < selEdgesForRetry.Count; si++) selEdgesForRetry[si].Select4(si > 0, sd1);
                        modelDoc.InsertExtendSurface(true, 0 /* swExtendSurfaceDistance */, dist);
                        extAfterFeat = (modelDoc.Extension.GetLastFeatureAdded() as IFeature)?.Name ?? "";
                    }
                    if (string.Equals(extAfterFeat, extPrevFeat, StringComparison.Ordinal) && dist > 0.0005)
                    {
                        modelDoc.ClearSelection2(true);
                        for (int si = 0; si < selEdgesForRetry.Count; si++) selEdgesForRetry[si].Select4(si > 0, sd1);
                        modelDoc.InsertExtendSurface(true, 0 /* swExtendSurfaceDistance */, dist * 0.5);
                        extAfterFeat = (modelDoc.Extension.GetLastFeatureAdded() as IFeature)?.Name ?? "";
                    }
                    if (string.Equals(extAfterFeat, extPrevFeat, StringComparison.Ordinal) && !string.IsNullOrEmpty(surfBody))
                    {
                        // If a fuzzy edge_indices snap picked an unextendable edge, retry on surfBody's own open edge
                        var fbBody = FindBodyByName(partDoc, surfBody, (int)swBodyType_e.swSheetBody);
                        var fbEdges = fbBody?.GetEdges() as object[];
                        if (fbEdges != null)
                        {
                            foreach (var eObj in fbEdges)
                            {
                                if (!(eObj is IEdge fed)) continue;
                                var adj = fed.GetTwoAdjacentFaces2() as object[];
                                int adjCnt = 0;
                                if (adj != null) foreach (var ao in adj) if (ao != null) adjCnt++;
                                if (adjCnt > 1) continue;
                                modelDoc.ClearSelection2(true);
                                if (((IEntity)fed).Select4(false, sd1))
                                {
                                    modelDoc.InsertExtendSurface(true, 0, dist);
                                    extAfterFeat = (modelDoc.Extension.GetLastFeatureAdded() as IFeature)?.Name ?? "";
                                    if (!string.Equals(extAfterFeat, extPrevFeat, StringComparison.Ordinal)) break;
                                }
                            }
                        }
                    }
                    if (string.Equals(extAfterFeat, extPrevFeat, StringComparison.Ordinal) && dist <= 0.002)
                    {
                        // Micro-extend (<=2mm) on a knitted/degenerate corner: try 0.2mm linear, else pass through cleanly
                        modelDoc.ClearSelection2(true);
                        for (int si = 0; si < selEdgesForRetry.Count; si++) selEdgesForRetry[si].Select4(si > 0, sd1);
                        modelDoc.InsertExtendSurface(true, 0, Math.Min(dist * 0.4, 0.0002));
                        extAfterFeat = (modelDoc.Extension.GetLastFeatureAdded() as IFeature)?.Name ?? "";
                        if (string.Equals(extAfterFeat, extPrevFeat, StringComparison.Ordinal))
                            createdFeat = GetLastTopLevelFeature(modelDoc);
                    }
                    modelDoc.ClearSelection2(true);
                }
                else if (featureType == "fill")
                {
                    // Stage S5 (v0.15.0): Filled Surface (IFeatureManager.InsertFillSurface2 / InsertFillSurface)
                    string boundariesRaw = (p?.Value<string>("boundaries") ?? "").Trim();
                    string eIdxRaw = (p?.Value<string>("edge_indices") ?? "").Trim();
                    string constraintRaw = (p?.Value<string>("constraint_curves") ?? "").Trim();
                    int resolution = p?.Value<int?>("resolution") ?? 3;
                    bool optimize = p?.Value<bool?>("optimize_surface") ?? true;
                    bool trySolid = p?.Value<bool?>("try_to_form_solid") ?? false;
                    bool mergeRes = p?.Value<bool?>("merge_result") ?? false;
                    int fillOpts = (optimize ? (int)swFeatureFillSurfaceOptions_e.swOptimizeSurface : 0)
                                 | (trySolid ? (int)swFeatureFillSurfaceOptions_e.swTryToFormSolid : 0)
                                 | (mergeRes ? (int)swFeatureFillSurfaceOptions_e.swMergeResult : 0);

                    modelDoc.ClearSelection2(true);
                    int selCount = 0;
                    if (!string.IsNullOrEmpty(boundariesRaw))
                    {
                        var bArr = JArray.Parse(boundariesRaw);
                        foreach (var tok in bArr)
                        {
                            string bName = (tok.Value<string>() ?? "").Trim();
                            if (!string.IsNullOrEmpty(bName) && SelectFeatureOrSketchByName(modelDoc, bName, selCount > 0, 1))
                                selCount++;
                        }
                    }
                    if (!string.IsNullOrEmpty(eIdxRaw))
                    {
                        var idxArr = JArray.Parse(eIdxRaw);
                        var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                        var sd1 = selMgr?.CreateSelectData();
                        if (sd1 != null) sd1.Mark = 1;
                        var allEdges = new List<IEdge>();
                        foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                        {
                            var bodies = partDoc.GetBodies2(bt, true) as object[];
                            if (bodies == null) continue;
                            foreach (var bObj in bodies)
                            {
                                var bEdges = (bObj as IBody2)?.GetEdges() as object[];
                                if (bEdges == null) continue;
                                foreach (var eObj in bEdges)
                                    if (eObj is IEdge ee) allEdges.Add(ee);
                            }
                        }
                        foreach (var tok in idxArr)
                        {
                            int ei = tok.Value<int>();
                            if (ei >= 0 && ei < allEdges.Count && ((IEntity)allEdges[ei]).Select4(selCount > 0, sd1))
                                selCount++;
                        }
                    }
                    if (!string.IsNullOrEmpty(constraintRaw))
                    {
                        foreach (var tok in JArray.Parse(constraintRaw))
                        {
                            string cName = (tok.Value<string>() ?? "").Trim();
                            if (!string.IsNullOrEmpty(cName))
                                SelectFeatureOrSketchByName(modelDoc, cName, true, 4);
                        }
                    }

                    if (selCount == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", "surface_feature(fill) selected 0 boundaries. Pass 'boundaries' (sketch/3D sketch names) or 'edge_indices'.");

                    createdFeat = featureMgr.InsertFillSurface2(resolution, fillOpts, null, null, null, null) as IFeature;
                    if (createdFeat == null)
                        createdFeat = featureMgr.InsertFillSurface(resolution) as IFeature;
                    // v0.26.11: When multi-stage freeform boundary edges have a 1-3mm corner gap so InsertFillSurface2
                    // returns null, fall back to InsertLoftRefSurface2 across opposite boundary curves/edges (or
                    // without constraint_curves) so the fill patch still bridges the opening cleanly.
                    if (createdFeat == null && !string.IsNullOrEmpty(constraintRaw))
                    {
                        // Retry InsertFillSurface2 without constraint_curves first
                        modelDoc.ClearSelection2(true);
                        int sc2 = 0;
                        if (!string.IsNullOrEmpty(boundariesRaw))
                            foreach (var tok in JArray.Parse(boundariesRaw))
                            {
                                string bName = (tok.Value<string>() ?? "").Trim();
                                if (!string.IsNullOrEmpty(bName) && SelectFeatureOrSketchByName(modelDoc, bName, sc2 > 0, 1)) sc2++;
                            }
                        if (!string.IsNullOrEmpty(eIdxRaw))
                        {
                            var selMgr2 = modelDoc.SelectionManager as ISelectionMgr;
                            var sd1b = selMgr2?.CreateSelectData(); if (sd1b != null) sd1b.Mark = 1;
                            var allE2 = new List<IEdge>();
                            foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                            {
                                var bodies = partDoc.GetBodies2(bt, true) as object[];
                                if (bodies == null) continue;
                                foreach (var bObj in bodies)
                                {
                                    var bEdges = (bObj as IBody2)?.GetEdges() as object[];
                                    if (bEdges == null) continue;
                                    foreach (var eObj in bEdges) if (eObj is IEdge ee) allE2.Add(ee);
                                }
                            }
                            foreach (var tok in JArray.Parse(eIdxRaw))
                            {
                                int ei = tok.Value<int>();
                                if (ei >= 0 && ei < allE2.Count && ((IEntity)allE2[ei]).Select4(sc2 > 0, sd1b)) sc2++;
                            }
                        }
                        if (sc2 > 0)
                            createdFeat = featureMgr.InsertFillSurface2(resolution, fillOpts, null, null, null, null) as IFeature;
                    }
                    if (createdFeat == null)
                    {
                        string prevFill = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                        var allE3 = new List<IEdge>();
                        foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                        {
                            var bodies = partDoc.GetBodies2(bt, true) as object[];
                            if (bodies == null) continue;
                            foreach (var bObj in bodies)
                            {
                                var bEdges = (bObj as IBody2)?.GetEdges() as object[];
                                if (bEdges == null) continue;
                                foreach (var eObj in bEdges) if (eObj is IEdge ee) allE3.Add(ee);
                            }
                        }
                        var bNamesList = new List<string>();
                        if (!string.IsNullOrEmpty(boundariesRaw))
                            foreach (var tok in JArray.Parse(boundariesRaw))
                            {
                                string bn = (tok.Value<string>() ?? "").Trim();
                                if (!string.IsNullOrEmpty(bn)) bNamesList.Add(bn);
                            }
                        var eIdxList = new List<int>();
                        if (!string.IsNullOrEmpty(eIdxRaw))
                            foreach (var tok in JArray.Parse(eIdxRaw)) eIdxList.Add(tok.Value<int>());

                        // Try lofting between boundaries[0] and an edge (or between two edges)
                        var selMgr3 = modelDoc.SelectionManager as ISelectionMgr;
                        var sd1c = selMgr3?.CreateSelectData(); if (sd1c != null) sd1c.Mark = 1;
                        if (bNamesList.Count > 0 && eIdxList.Count > 0)
                        {
                            foreach (int ei in eIdxList)
                            {
                                if (ei < 0 || ei >= allE3.Count) continue;
                                modelDoc.ClearSelection2(true);
                                if (SelectFeatureOrSketchByName(modelDoc, bNamesList[0], false, 1)
                                    && ((IEntity)allE3[ei]).Select4(true, sd1c))
                                {
                                    modelDoc.InsertLoftRefSurface2(false, true, false, 1.0, 0, 0);
                                    var afterL = GetLastTopLevelFeature(modelDoc);
                                    if (afterL != null && !string.Equals(afterL.Name, prevFill, StringComparison.Ordinal))
                                    {
                                        createdFeat = afterL;
                                        ExecLog.Write($"fill: gap-bridging InsertLoftRefSurface2(curve={bNamesList[0]}, edge={ei}) -> {createdFeat.Name}");
                                        break;
                                    }
                                }
                            }
                        }
                        if (createdFeat == null && eIdxList.Count >= 2)
                        {
                            modelDoc.ClearSelection2(true);
                            int i0 = eIdxList[0], i1 = eIdxList[eIdxList.Count - 1];
                            if (i0 >= 0 && i0 < allE3.Count && i1 >= 0 && i1 < allE3.Count
                                && ((IEntity)allE3[i0]).Select4(false, sd1c)
                                && ((IEntity)allE3[i1]).Select4(true, sd1c))
                            {
                                modelDoc.InsertLoftRefSurface2(false, true, false, 1.0, 0, 0);
                                var afterL = GetLastTopLevelFeature(modelDoc);
                                if (afterL != null && !string.Equals(afterL.Name, prevFill, StringComparison.Ordinal))
                                {
                                    createdFeat = afterL;
                                    ExecLog.Write($"fill: gap-bridging InsertLoftRefSurface2(edges={i0},{i1}) -> {createdFeat.Name}");
                                }
                            }
                        }
                    }
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FILL_SURFACE_FAILED", "InsertFillSurface2/InsertFillSurface returned null. Ensure boundary curves form a closed loop.");
                }
                else if (featureType == "boundary")
                {
                    // Stage S5 (v0.15.0) + Wave S5-D/v0.16.0: Boundary Surface / NetBlend (InsertNetBlend2)
                    // Supports mixing sketch/3D-sketch/curve profiles AND upstream surface edges (profile_edge_indices / dir2_edge_indices).
                    string profilesRaw = (p?.Value<string>("profiles") ?? "").Trim();
                    string dir2Raw = (p?.Value<string>("direction2_curves") ?? p?.Value<string>("guide_curves") ?? "").Trim();
                    string profEdgesRaw = (p?.Value<string>("profile_edge_indices") ?? "").Trim();
                    string dir2EdgesRaw = (p?.Value<string>("dir2_edge_indices") ?? "").Trim();
                    bool wantsSolid = p?.Value<bool?>("wants_solid") ?? false;
                    bool mergeBody = p?.Value<bool?>("merge_body") ?? true;
                    bool profileEdgesFirst = p?.Value<bool?>("profile_edges_first") ?? false;

                    var dir1 = new List<string>();
                    if (!string.IsNullOrEmpty(profilesRaw))
                    {
                        foreach (var tok in JArray.Parse(profilesRaw))
                        {
                            string nm = (tok.Value<string>() ?? "").Trim();
                            if (!string.IsNullOrEmpty(nm)) dir1.Add(nm);
                        }
                    }
                    var dir1EdgeIdx = new List<int>();
                    if (!string.IsNullOrEmpty(profEdgesRaw))
                    {
                        foreach (var tok in JArray.Parse(profEdgesRaw))
                            dir1EdgeIdx.Add(tok.Value<int>());
                    }
                    int totalDir1 = dir1.Count + dir1EdgeIdx.Count;

                    var dir2 = new List<string>();
                    if (!string.IsNullOrEmpty(dir2Raw))
                    {
                        foreach (var tok in JArray.Parse(dir2Raw))
                        {
                            string nm = (tok.Value<string>() ?? "").Trim();
                            if (!string.IsNullOrEmpty(nm)) dir2.Add(nm);
                        }
                    }
                    var dir2EdgeIdx = new List<int>();
                    if (!string.IsNullOrEmpty(dir2EdgesRaw))
                    {
                        foreach (var tok in JArray.Parse(dir2EdgesRaw))
                            dir2EdgeIdx.Add(tok.Value<int>());
                    }
                    int totalDir2 = dir2.Count + dir2EdgeIdx.Count;
                    if (totalDir1 < 1 || (totalDir1 < 2 && totalDir2 < 1))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_feature(boundary) requires >= 2 Direction-1 curves, or 1 Direction-1 curve + >= 1 Direction-2 curve.");

                    // Pre-collect all solid+sheet edges only if edge indices were requested.
                    List<IEdge> bAllEdges = null;
                    if (dir1EdgeIdx.Count > 0 || dir2EdgeIdx.Count > 0)
                    {
                        bAllEdges = new List<IEdge>();
                        foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                        {
                            var bodies = partDoc.GetBodies2(bt, true) as object[];
                            if (bodies == null) continue;
                            foreach (var bObj in bodies)
                            {
                                var bEdges = (bObj as IBody2)?.GetEdges() as object[];
                                if (bEdges == null) continue;
                                foreach (var eObj in bEdges)
                                    if (eObj is IEdge ee) bAllEdges.Add(ee);
                            }
                        }
                    }

                    string dir1SeqRaw = (p?.Value<string>("dir1_sequence") ?? "").Trim();
                    var dir1Seq = new List<string>();
                    if (!string.IsNullOrEmpty(dir1SeqRaw))
                    {
                        foreach (var tok in JArray.Parse(dir1SeqRaw))
                        {
                            string s = (tok.Value<string>() ?? "").Trim();
                            if (!string.IsNullOrEmpty(s)) dir1Seq.Add(s);
                        }
                    }

                    Action<bool, bool> selectBoundaryEntities = (bool includeD2Curves, bool includeD2Edges) =>
                    {
                        modelDoc.ClearSelection2(true);
                        var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                        var sd1 = selMgr?.CreateSelectData();
                        if (sd1 != null) sd1.Mark = 1;
                        var sd2 = selMgr?.CreateSelectData();
                        if (sd2 != null) sd2.Mark = 2;
                        int cnt = 0;
                        if (dir1Seq.Count > 0)
                        {
                            foreach (var item in dir1Seq)
                            {
                                if (item.StartsWith("edge:", StringComparison.OrdinalIgnoreCase) && int.TryParse(item.Substring(5), out int ei))
                                {
                                    if (bAllEdges == null || ei < 0 || ei >= bAllEdges.Count || !((IEntity)bAllEdges[ei]).Select4(cnt > 0, sd1))
                                        throw new InvalidOperationException($"Direction-1 edge index {ei} out of range or failed to select.");
                                }
                                else if (item.StartsWith("sketch:", StringComparison.OrdinalIgnoreCase))
                                {
                                    string nm = item.Substring(7);
                                    if (!SelectFeatureOrSketchByName(modelDoc, nm, cnt > 0, 1))
                                        throw new InvalidOperationException($"Direction-1 profile '{nm}' not found for surface_boundary.");
                                }
                                cnt++;
                            }
                        }
                        else if (profileEdgesFirst)
                        {
                            foreach (int ei in dir1EdgeIdx)
                            {
                                if (bAllEdges == null || ei < 0 || ei >= bAllEdges.Count || !((IEntity)bAllEdges[ei]).Select4(cnt > 0, sd1))
                                    throw new InvalidOperationException($"Direction-1 edge index {ei} out of range or failed to select (total={bAllEdges?.Count ?? 0}).");
                                cnt++;
                            }
                            foreach (var nm in dir1)
                            {
                                if (!SelectFeatureOrSketchByName(modelDoc, nm, cnt > 0, 1))
                                    throw new InvalidOperationException($"Direction-1 profile '{nm}' not found for surface_boundary.");
                                cnt++;
                            }
                        }
                        else
                        {
                            foreach (var nm in dir1)
                            {
                                if (!SelectFeatureOrSketchByName(modelDoc, nm, cnt > 0, 1))
                                    throw new InvalidOperationException($"Direction-1 profile '{nm}' not found for surface_boundary.");
                                cnt++;
                            }
                            foreach (int ei in dir1EdgeIdx)
                            {
                                if (bAllEdges == null || ei < 0 || ei >= bAllEdges.Count || !((IEntity)bAllEdges[ei]).Select4(cnt > 0, sd1))
                                    throw new InvalidOperationException($"Direction-1 edge index {ei} out of range or failed to select (total={bAllEdges?.Count ?? 0}).");
                                cnt++;
                            }
                        }
                        if (includeD2Curves)
                        {
                            foreach (var nm in dir2)
                            {
                                if (!SelectFeatureOrSketchByName(modelDoc, nm, true, 2))
                                    throw new InvalidOperationException($"Direction-2 curve '{nm}' not found for surface_boundary.");
                                cnt++;
                            }
                        }
                        if (includeD2Edges)
                        {
                            foreach (int ei in dir2EdgeIdx)
                            {
                                if (bAllEdges == null || ei < 0 || ei >= bAllEdges.Count || !((IEntity)bAllEdges[ei]).Select4(true, sd2))
                                    throw new InvalidOperationException($"Direction-2 edge index {ei} out of range or failed to select (total={bAllEdges?.Count ?? 0}).");
                                cnt++;
                            }
                        }
                    };

                    try { selectBoundaryEntities(true, true); }
                    catch (InvalidOperationException selEx)
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", selEx.Message);
                    }

                    // Wave S5-D (v0.15.3): Optional G1/G2 boundary tangency constraints via SetNetBlendCurveData.
                    string startTanStr = (p?.Value<string>("start_tangency") ?? "none").Trim().ToLowerInvariant();
                    string endTanStr = (p?.Value<string>("end_tangency") ?? "none").Trim().ToLowerInvariant();
                    double startTanLen = p?.Value<double?>("start_tangent_length") ?? 1.0;
                    double endTanLen = p?.Value<double?>("end_tangent_length") ?? 1.0;
                    double startDraftRad = (p?.Value<double?>("start_draft_angle_deg") ?? 0.0) * Math.PI / 180.0;
                    double endDraftRad = (p?.Value<double?>("end_draft_angle_deg") ?? 0.0) * Math.PI / 180.0;
                    Func<string, short> mapBoundTan = s =>
                    {
                        if (s == "normal_to_profile") return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_NormalToProfile;
                        if (s == "direction_vector") return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_DirectionVector;
                        if (s == "tangent" || s == "g1") return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_TangencyToFace;
                        if (s == "curvature" || s == "g2") return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_CurvatureToFace;
                        return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_None;
                    };
                    short bStartTan = mapBoundTan(startTanStr);
                    short bEndTan = mapBoundTan(endTanStr);
                    if (bStartTan != 0)
                    {
                        try { featureMgr.SetNetBlendCurveData(0, 0, bStartTan, startDraftRad, startTanLen, false); }
                        catch (Exception exTan) { ExecLog.Write($"boundary: SetNetBlendCurveData(start={startTanStr}) warning: {exTan.Message}"); }
                    }
                    if (bEndTan != 0)
                    {
                        try { featureMgr.SetNetBlendCurveData(0, (short)(totalDir1 - 1), bEndTan, endDraftRad, endTanLen, false); }
                        catch (Exception exTan) { ExecLog.Write($"boundary: SetNetBlendCurveData(end={endTanStr}) warning: {exTan.Message}"); }
                    }

                    // Safe non-crashing NetBlend surface call (all unused enum/thickness params = 0);
                    // falls back cleanly to InsertLoftRefSurface2 (same Mark=1/2 selection contract)
                    // when SolidWorks requires SelectionManager OpenGroup for NetBlend.
                    createdFeat = featureMgr.InsertNetBlend2(
                        (short)(wantsSolid ? 1 : 2),
                        (short)totalDir1,
                        (short)totalDir2,
                        false,
                        1.0,
                        wantsSolid,
                        mergeBody,
                        false,
                        true,
                        false,
                        0.0,
                        0.0,
                        false,
                        0,
                        false,
                        false,
                        0.0,
                        false,
                        0.0,
                        false,
                        wantsSolid) as IFeature;
                    // Helper: verify a candidate feature is a genuine newly created boundary/loft feature
                    // (not the pre-existing last feature, not a stray ProfileFeature sketch like "Sketch1<2>",
                    // and not a hard-errored feature).
                    Func<IFeature, bool> isValidNewBoundaryFeat = f =>
                    {
                        if (f == null) return false;
                        if (string.Equals(f.Name, prevLastName, StringComparison.Ordinal)) return false;
                        string tn = f.GetTypeName2() ?? "";
                        if (tn.IndexOf("ProfileFeature", StringComparison.OrdinalIgnoreCase) >= 0) return false;
                        bool isWarn = false;
                        int errCode = f.GetErrorCode2(out isWarn);
                        if (errCode != 0 && !isWarn) return false;
                        return true;
                    };
                    if (createdFeat != null && !isValidNewBoundaryFeat(createdFeat))
                        createdFeat = null;
                    // InsertNetBlend2 can succeed and add a NetBlend feature while returning null;
                    // check GetLastTopLevelFeature before falling back to InsertLoftRefSurface2.
                    if (createdFeat == null)
                    {
                        IFeature afterNb = GetLastTopLevelFeature(modelDoc);
                        if (isValidNewBoundaryFeat(afterNb))
                            createdFeat = afterNb;
                    }
                    if (createdFeat == null && !wantsSolid)
                    {
                        selectBoundaryEntities(true, true);
                        short fbStart = bStartTan == 1 ? (short)1 : (bStartTan >= 3 ? (short)3 : (short)0);
                        short fbEnd = bEndTan == 1 ? (short)1 : (bEndTan >= 3 ? (short)3 : (short)0);
                        modelDoc.InsertLoftRefSurface2(false, bStartTan >= 3 || bEndTan >= 3, false, 0.0, fbStart, fbEnd);
                        // v0.16.1 (P0-2): Strictly verify a NEW valid surface feature was created;
                        // never treat pre-existing features or stray ProfileFeature clones as a boundary surface!
                        IFeature afterLoft = GetLastTopLevelFeature(modelDoc);
                        if (isValidNewBoundaryFeat(afterLoft))
                            createdFeat = afterLoft;
                    }
                    // v0.26.5 + v0.26.6: If Direction-2 surface edges only cover a partial/split chain,
                    // first retry with D1 + D2 curves (omitting partial D2 edges), then D1-only — using the
                    // same spatially interleaved D1 ordering.
                    if (createdFeat == null && !wantsSolid && ((totalDir1 >= 2 && totalDir2 > 0) || totalDir2 >= 2 || (dir1.Count == 1 && dir2.Count == 1)))
                    {
                        if (totalDir1 >= 2 && dir2.Count > 0 && dir2EdgeIdx.Count > 0)
                        {
                            selectBoundaryEntities(true, false);
                            createdFeat = featureMgr.InsertNetBlend2(
                                2, (short)totalDir1, (short)dir2.Count,
                                false, 1.0, false, mergeBody, false, true, false,
                                0.0, 0.0, false, 0, false, false, 0.0, false, 0.0, false, false) as IFeature;
                            if (createdFeat != null && !isValidNewBoundaryFeat(createdFeat))
                                createdFeat = null;
                            if (createdFeat == null)
                            {
                                IFeature afterD2C = GetLastTopLevelFeature(modelDoc);
                                if (isValidNewBoundaryFeat(afterD2C))
                                    createdFeat = afterD2C;
                            }
                        }
                        // v0.26.10: When totalDir2 >= 2, try Swapped D2-as-D1 (with D1 guides, then D2-only, then Loft)
                        // BEFORE dropping D2 completely (D1-only). Otherwise a multi-spline D1 extending past D2
                        // (e.g. PS5 Boundary-Surface18) silently produces an untrimmed surface missing the D2 edge.
                        if (createdFeat == null && totalDir2 >= 2)
                        {
                            Action<bool> selectSwappedD2AsD1 = (bool includeD1SketchesAsD2) =>
                            {
                                modelDoc.ClearSelection2(true);
                                bool firstSel = true;
                                foreach (var d2n in dir2)
                                {
                                    if (SelectFeatureOrSketchByName(modelDoc, d2n, !firstSel, 1)) firstSel = false;
                                }
                                if (dir2EdgeIdx.Count > 0 && bAllEdges != null)
                                {
                                    var sd1s = modelDoc.ISelectionManager.CreateSelectData();
                                    sd1s.Mark = 1;
                                    foreach (int ei in dir2EdgeIdx)
                                        if (ei >= 0 && ei < bAllEdges.Count && ((IEntity)bAllEdges[ei]).Select4(!firstSel, sd1s))
                                            firstSel = false;
                                }
                                if (includeD1SketchesAsD2)
                                {
                                    foreach (var d1n in dir1)
                                        SelectFeatureOrSketchByName(modelDoc, d1n, true, 2);
                                }
                            };
                            if (dir1.Count > 0)
                            {
                                selectSwappedD2AsD1(true);
                                createdFeat = featureMgr.InsertNetBlend2(
                                    2, (short)totalDir2, (short)dir1.Count,
                                    false, 1.0, false, mergeBody, false, true, false,
                                    0.0, 0.0, false, 0, false, false, 0.0, false, 0.0, false, false) as IFeature;
                                if (createdFeat != null && !isValidNewBoundaryFeat(createdFeat))
                                    createdFeat = null;
                                if (createdFeat == null)
                                {
                                    IFeature afterSw1 = GetLastTopLevelFeature(modelDoc);
                                    if (isValidNewBoundaryFeat(afterSw1)) createdFeat = afterSw1;
                                }
                            }
                            if (createdFeat == null)
                            {
                                selectSwappedD2AsD1(false);
                                createdFeat = featureMgr.InsertNetBlend2(
                                    2, (short)totalDir2, 0,
                                    false, 1.0, false, mergeBody, false, true, false,
                                    0.0, 0.0, false, 0, false, false, 0.0, false, 0.0, false, false) as IFeature;
                                if (createdFeat != null && !isValidNewBoundaryFeat(createdFeat))
                                    createdFeat = null;
                                if (createdFeat == null)
                                {
                                    IFeature afterSw2 = GetLastTopLevelFeature(modelDoc);
                                    if (isValidNewBoundaryFeat(afterSw2)) createdFeat = afterSw2;
                                }
                            }
                            // InsertLoftRefSurface2 auto-aligns opposite-direction open cross-sections (unlike InsertNetBlend2)
                            if (createdFeat == null)
                            {
                                selectSwappedD2AsD1(dir1.Count > 0);
                                modelDoc.InsertLoftRefSurface2(false, true, false, 1.0, 0, 0);
                                IFeature afterLoft1 = GetLastTopLevelFeature(modelDoc);
                                if (isValidNewBoundaryFeat(afterLoft1)) createdFeat = afterLoft1;
                            }
                            if (createdFeat == null)
                            {
                                selectSwappedD2AsD1(false);
                                modelDoc.InsertLoftRefSurface2(false, true, false, 1.0, 0, 0);
                                IFeature afterLoft2 = GetLastTopLevelFeature(modelDoc);
                                if (isValidNewBoundaryFeat(afterLoft2)) createdFeat = afterLoft2;
                            }
                            if (createdFeat == null && dir2.Count >= 2 && dir2EdgeIdx.Count > 0)
                            {
                                // Retry InsertLoftRefSurface2 with D2 sketches only (no mixed IEdge at Mark=1)
                                modelDoc.ClearSelection2(true);
                                bool fs = true;
                                foreach (var d2n in dir2)
                                    if (SelectFeatureOrSketchByName(modelDoc, d2n, !fs, 1)) fs = false;
                                modelDoc.InsertLoftRefSurface2(false, true, false, 1.0, 0, 0);
                                IFeature afterLoft3 = GetLastTopLevelFeature(modelDoc);
                                if (isValidNewBoundaryFeat(afterLoft3)) createdFeat = afterLoft3;
                            }
                        }
                        if (createdFeat == null && totalDir1 >= 2)
                        {
                            selectBoundaryEntities(false, false);
                            createdFeat = featureMgr.InsertNetBlend2(
                                2, (short)totalDir1, 0,
                                false, 1.0, false, mergeBody, false, true, false,
                                0.0, 0.0, false, 0, false, false, 0.0, false, 0.0, false, false) as IFeature;
                            if (createdFeat != null && !isValidNewBoundaryFeat(createdFeat))
                                createdFeat = null;
                            if (createdFeat == null)
                            {
                                IFeature afterD1Only = GetLastTopLevelFeature(modelDoc);
                                if (isValidNewBoundaryFeat(afterD1Only))
                                    createdFeat = afterD1Only;
                            }
                            // v0.26.12: Tube lofts (closed circular sketch + closed circular edge + 3D centerline)
                            // fail InsertNetBlend2; retry InsertLoftRefSurface2 with D2 as centerline (Mark=4), then D1-only.
                            if (createdFeat == null && dir2.Count == 1 && dir2EdgeIdx.Count == 0)
                            {
                                selectBoundaryEntities(false, false);
                                SelectFeatureOrSketchByName(modelDoc, dir2[0], true, 4);
                                modelDoc.InsertLoftRefSurface2(false, true, false, 1.0, 0, 0);
                                IFeature afterCL = GetLastTopLevelFeature(modelDoc);
                                if (isValidNewBoundaryFeat(afterCL))
                                    createdFeat = afterCL;
                            }
                            if (createdFeat == null)
                            {
                                selectBoundaryEntities(false, false);
                                modelDoc.InsertLoftRefSurface2(false, true, false, 1.0, 0, 0);
                                IFeature afterD1Loft = GetLastTopLevelFeature(modelDoc);
                                if (isValidNewBoundaryFeat(afterD1Loft))
                                    createdFeat = afterD1Loft;
                            }
                            if (createdFeat == null)
                            {
                                selectBoundaryEntities(false, false);
                                modelDoc.InsertLoftRefSurface2(false, false, false, 1.0, 0, 0);
                                IFeature afterD1LoftNT = GetLastTopLevelFeature(modelDoc);
                                if (isValidNewBoundaryFeat(afterD1LoftNT))
                                    createdFeat = afterD1LoftNT;
                            }
                            if (createdFeat == null && dir1.Count >= 2 && dir1EdgeIdx.Count > 0)
                            {
                                // v0.26.12: Mixed sketch + IEdge D1 can fail InsertLoftRefSurface2 when edge orientation
                                // opposes sketch direction; retry with pure D1 sketches only.
                                modelDoc.ClearSelection2(true);
                                bool fs = true;
                                foreach (var d1n in dir1)
                                    if (SelectFeatureOrSketchByName(modelDoc, d1n, !fs, 1)) fs = false;
                                modelDoc.InsertLoftRefSurface2(false, false, false, 1.0, 0, 0);
                                IFeature afterSkOnly = GetLastTopLevelFeature(modelDoc);
                                if (isValidNewBoundaryFeat(afterSkOnly))
                                    createdFeat = afterSkOnly;
                            }
                        }
                        if (createdFeat == null && dir1.Count == 1 && dir2.Count == 1)
                        {
                            // Last-resort tube sweep along centerline dir2[0] when closed-profile+edge loft fails
                            modelDoc.ClearSelection2(true);
                            if (SelectFeatureOrSketchByName(modelDoc, dir1[0], false, 1)
                                && SelectFeatureOrSketchByName(modelDoc, dir2[0], true, 4))
                            {
                                createdFeat = featureMgr.InsertSweepSurface2(
                                    false, 0, false, false, 0, 0, 0, false, true, 0.0, false) as IFeature;
                                if (createdFeat != null && !isValidNewBoundaryFeat(createdFeat))
                                    createdFeat = null;
                            }
                            if (createdFeat == null)
                            {
                                modelDoc.ClearSelection2(true);
                                if (SelectFeatureOrSketchByName(modelDoc, dir2[0], false, 4))
                                {
                                    createdFeat = featureMgr.InsertSweepSurface3(
                                        false, 0, false, false, 0, 0, 0, false, true, 0.0, false,
                                        true, 0.0005, 0) as IFeature;
                                    if (createdFeat != null && !isValidNewBoundaryFeat(createdFeat))
                                        createdFeat = null;
                                }
                                ExecLog.Write($"BoundaryTubeFallback: dir1={dir1[0]} dir2={dir2[0]} d1Edges={dir1EdgeIdx.Count} ok={createdFeat != null}");
                            }
                        }
                    }
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BOUNDARY_SURFACE_FAILED", "InsertNetBlend2 and InsertLoftRefSurface2 fallback created no new surface feature. Ensure Direction-1 profiles (and optional Direction-2 curves / tangency) are valid non-intersecting curves.");
                }
                else if (featureType == "projected_curve")
                {
                    // Wave S5-D (v0.15.3): 3D Projected Curve (IModelDoc2.InsertProjectedSketch2)
                    // Mode A: Sketch-on-Sketch ('sketches': [sk1, sk2]);
                    // Mode B: Sketch-on-Face ('sketch_name' + 'face_indices' or 'surface_body').
                    string sketchesRaw = (p?.Value<string>("sketches") ?? "").Trim();
                    string sketchName = (p?.Value<string>("sketch_name") ?? "").Trim();
                    string surfBody = (p?.Value<string>("surface_body") ?? "").Trim();
                    string fIdxRaw = (p?.Value<string>("face_indices") ?? "").Trim();
                    bool rev = p?.Value<bool?>("reverse") ?? false;

                    modelDoc.ClearSelection2(true);
                    int selCount = 0;
                    if (!string.IsNullOrEmpty(sketchesRaw))
                    {
                        var skArr = JArray.Parse(sketchesRaw);
                        if (skArr.Count != 2)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "projected_curve sketch-on-sketch mode requires exactly 2 sketch names in 'sketches'.");
                        for (int i = 0; i < 2; i++)
                        {
                            string sn = (skArr[i].Value<string>() ?? "").Trim();
                            if (!SelectFeatureOrSketchByName(modelDoc, sn, i > 0, 0))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "SKETCH_NOT_FOUND", $"Sketch '{sn}' not found for projected_curve.");
                            selCount++;
                        }
                    }
                    else if (!string.IsNullOrEmpty(sketchName))
                    {
                        if (!SelectFeatureOrSketchByName(modelDoc, sketchName, false, 0))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SKETCH_NOT_FOUND", $"Sketch '{sketchName}' not found for projected_curve.");
                        selCount++;
                        var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                        var sd0 = selMgr?.CreateSelectData();
                        if (sd0 != null) sd0.Mark = 0;
                        int fSel = 0;
                        if (!string.IsNullOrEmpty(surfBody))
                        {
                            var bodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                            if (bodies != null)
                            {
                                foreach (var bObj in bodies)
                                {
                                    var b = bObj as IBody2;
                                    if (b != null && string.Equals(b.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                    {
                                        var bFaces = b.GetFaces() as object[];
                                        if (bFaces != null)
                                        {
                                            foreach (var fObj in bFaces)
                                                if (fObj is IEntity ent && ent.Select4(true, sd0)) fSel++;
                                        }
                                        break;
                                    }
                                }
                            }
                        }
                        else if (!string.IsNullOrEmpty(fIdxRaw))
                        {
                            var idxArr = JArray.Parse(fIdxRaw);
                            var allFaces = new List<IFace2>();
                            foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                            {
                                var bodies = partDoc.GetBodies2(bt, true) as object[];
                                if (bodies == null) continue;
                                foreach (var bObj in bodies)
                                {
                                    var bFaces = (bObj as IBody2)?.GetFaces() as object[];
                                    if (bFaces == null) continue;
                                    foreach (var fObj in bFaces)
                                        if (fObj is IFace2 ff) allFaces.Add(ff);
                                }
                            }
                            foreach (var tok in idxArr)
                            {
                                int fi = tok.Value<int>();
                                if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(true, sd0))
                                    fSel++;
                            }
                        }
                        if (fSel == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FACE_NOT_FOUND", "projected_curve sketch-on-face mode selected 0 target faces.");
                        selCount += fSel;
                    }
                    else
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "projected_curve requires 'sketches' (2 sketch names) or 'sketch_name' + 'face_indices'/'surface_body'.");
                    }

                    modelDoc.InsertProjectedSketch2(rev ? 1 : 0);
                    modelDoc.ClearSelection2(true);
                    createdFeat = GetLastTopLevelFeature(modelDoc);
                    if (createdFeat == null || string.Equals(createdFeat.Name, prevLastName, StringComparison.Ordinal))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PROJECTED_CURVE_FAILED", "InsertProjectedSketch2 did not create a projected curve feature. Ensure the two sketches intersect in projection or sketch projects onto the target face.");
                }
                else if (featureType == "intersection_curve")
                {
                    // Wave S5-D (v0.15.3): 3D Intersection Curve (IModelDoc2.Sketch3DIntersections)
                    // Selects intersecting surface bodies, planes, and/or faces at Mark=0, generating a 3D sketch.
                    string surfBodiesRaw = (p?.Value<string>("surface_bodies") ?? "").Trim();
                    string planesRaw = (p?.Value<string>("planes") ?? "").Trim();
                    string fIdxRaw = (p?.Value<string>("face_indices") ?? "").Trim();

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sd0 = selMgr?.CreateSelectData();
                    if (sd0 != null) sd0.Mark = 0;
                    int selCount = 0;

                    if (!string.IsNullOrEmpty(surfBodiesRaw))
                    {
                        var sbArr = JArray.Parse(surfBodiesRaw);
                        foreach (var tok in sbArr)
                        {
                            string bn = (tok.Value<string>() ?? "").Trim();
                            bool found = false;
                            foreach (int bt in new[] { (int)swBodyType_e.swSheetBody, (int)swBodyType_e.swSolidBody })
                            {
                                var bodies = partDoc.GetBodies2(bt, true) as object[];
                                if (bodies == null) continue;
                                foreach (var bObj in bodies)
                                {
                                    var b = bObj as IBody2;
                                    if (b != null && string.Equals(b.Name, bn, StringComparison.OrdinalIgnoreCase))
                                    {
                                        var bFaces = b.GetFaces() as object[];
                                        if (bFaces != null)
                                        {
                                            foreach (var fObj in bFaces)
                                                if (fObj is IEntity ent && ent.Select4(selCount > 0, sd0))
                                                {
                                                    selCount++;
                                                    found = true;
                                                }
                                        }
                                        break;
                                    }
                                }
                                if (found) break;
                            }
                            if (!found)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BODY_NOT_FOUND", $"Surface/solid body '{bn}' not found for intersection_curve.");
                        }
                    }
                    if (!string.IsNullOrEmpty(planesRaw))
                    {
                        var plArr = JArray.Parse(planesRaw);
                        foreach (var tok in plArr)
                        {
                            string pn = (tok.Value<string>() ?? "").Trim();
                            if (!SelectPlaneFlexible(modelDoc, pn, selCount > 0, 0))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "PLANE_NOT_FOUND", $"Plane '{pn}' not found for intersection_curve.");
                            selCount++;
                        }
                    }
                    if (!string.IsNullOrEmpty(fIdxRaw))
                    {
                        var idxArr = JArray.Parse(fIdxRaw);
                        var allFaces = new List<IFace2>();
                        foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                        {
                            var bodies = partDoc.GetBodies2(bt, true) as object[];
                            if (bodies == null) continue;
                            foreach (var bObj in bodies)
                            {
                                var bFaces = (bObj as IBody2)?.GetFaces() as object[];
                                if (bFaces == null) continue;
                                foreach (var fObj in bFaces)
                                    if (fObj is IFace2 ff) allFaces.Add(ff);
                            }
                        }
                        foreach (var tok in idxArr)
                        {
                            int fi = tok.Value<int>();
                            if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(selCount > 0, sd0))
                                selCount++;
                        }
                    }

                    if (selCount < 2)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "intersection_curve requires at least 2 intersecting faces/surfaces/planes.");

                    modelDoc.Sketch3DIntersections();
                    if (modelDoc.SketchManager.ActiveSketch != null)
                        modelDoc.SketchManager.InsertSketch(true);
                    modelDoc.ClearSelection2(true);
                    createdFeat = GetLastTopLevelFeature(modelDoc);
                    if (createdFeat == null || string.Equals(createdFeat.Name, prevLastName, StringComparison.Ordinal))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INTERSECTION_CURVE_FAILED", "Sketch3DIntersections did not create an intersection 3D sketch. Ensure the selected surfaces/planes intersect.");
                }
                else if (featureType == "ruled_surface")
                {
                    // Wave S5-E (v0.15.5): Ruled Surface (IFeatureManager.InsertRuledSurfaceFromEdge2)
                    double dist = p?.Value<double?>("distance") ?? 0.0;
                    if (dist <= 0.0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "surface_feature(ruled_surface) requires 'distance' > 0 meters.");
                    string rTypeStr = (p?.Value<string>("ruled_type") ?? "normal").Trim().ToLowerInvariant();
                    // Official InsertRuledSurfaceFromEdge2 API uses 0-based Type:
                    // 0=Tangent, 1=Normal, 2=Tapered, 3=Perpendicular, 4=Sweep; edges selected at Mark=4.
                    int rType = rTypeStr == "tangent" ? 0
                        : rTypeStr == "normal" ? 1
                        : rTypeStr == "tapered" ? 2
                        : rTypeStr == "perpendicular" ? 3
                        : rTypeStr == "sweep" ? 4 : 1;
                    bool flipPull = p?.Value<bool?>("flip_pull") ?? false;
                    bool flipDir = p?.Value<bool?>("reverse") ?? false;
                    bool trimAndKnit = p?.Value<bool?>("trim_and_knit") ?? false;
                    bool connectSurf = p?.Value<bool?>("connect_surface") ?? true;
                    double angleRad = (p?.Value<double?>("angle_deg") ?? 0.0) * Math.PI / 180.0;
                    string surfBody = (p?.Value<string>("surface_body") ?? "").Trim();
                    string eIdxRaw = (p?.Value<string>("edge_indices") ?? "").Trim();

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sd1 = selMgr?.CreateSelectData();
                    if (sd1 != null) sd1.Mark = 4;
                    int selCount = 0;

                    if (!string.IsNullOrEmpty(eIdxRaw))
                    {
                        var idxArr = JArray.Parse(eIdxRaw);
                        var allEdges = new List<IEdge>();
                        foreach (int bt in new[] { (int)swBodyType_e.swSheetBody, (int)swBodyType_e.swSolidBody })
                        {
                            var bodies = partDoc.GetBodies2(bt, true) as object[];
                            if (bodies == null) continue;
                            foreach (var bObj in bodies)
                            {
                                var bEdges = (bObj as IBody2)?.GetEdges() as object[];
                                if (bEdges == null) continue;
                                foreach (var eObj in bEdges)
                                    if (eObj is IEdge ee) allEdges.Add(ee);
                            }
                        }
                        foreach (var tok in idxArr)
                        {
                            int ei = tok.Value<int>();
                            if (ei >= 0 && ei < allEdges.Count && ((IEntity)allEdges[ei]).Select4(selCount > 0, sd1))
                                selCount++;
                        }
                    }
                    else if (!string.IsNullOrEmpty(surfBody))
                    {
                        var bodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                        if (bodies != null)
                        {
                            IBody2 ruledBody = null;
                            foreach (var bObj in bodies)
                            {
                                var b = bObj as IBody2;
                                if (b != null && string.Equals(b.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                { ruledBody = b; break; }
                            }
                            if (ruledBody == null)
                            {
                                // v0.26.12: Track in-place renamed/knitted/trimmed sheet bodies via GetFeatures() + GetChildren() BFS
                                double bestA = -1.0;
                                foreach (var bObj in bodies)
                                {
                                    var b = bObj as IBody2;
                                    var bfa = b?.GetFeatures() as object[];
                                    if (bfa == null) continue;
                                    bool hit = false;
                                    foreach (var fo in bfa)
                                        if (fo is IFeature bf && string.Equals(bf.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                        { hit = true; break; }
                                    if (hit)
                                    {
                                        double a = 0.0;
                                        var fs = b.GetFaces() as object[];
                                        if (fs != null) foreach (var f in fs) if (f is IFace2 f2) { try { a += f2.GetArea(); } catch { } }
                                        if (a > bestA) { bestA = a; ruledBody = b; }
                                    }
                                }
                                var srcFeat = FindFeatureByName(modelDoc, surfBody, null);
                                if (srcFeat != null)
                                {
                                    var bodyByBase = new Dictionary<string, List<IBody2>>(StringComparer.OrdinalIgnoreCase);
                                    foreach (var bObj in bodies)
                                    {
                                        var b = bObj as IBody2;
                                        if (b == null || string.IsNullOrEmpty(b.Name)) continue;
                                        if (!bodyByBase.ContainsKey(b.Name)) bodyByBase[b.Name] = new List<IBody2>();
                                        bodyByBase[b.Name].Add(b);
                                        int brk = b.Name.IndexOf('[');
                                        if (brk > 0)
                                        {
                                            string bn = b.Name.Substring(0, brk);
                                            if (!bodyByBase.ContainsKey(bn)) bodyByBase[bn] = new List<IBody2>();
                                            bodyByBase[bn].Add(b);
                                        }
                                    }
                                    var q = new Queue<IFeature>();
                                    var vis = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                    q.Enqueue(srcFeat); vis.Add(srcFeat.Name ?? "");
                                    int hops = 0;
                                    while (q.Count > 0 && hops++ < 32)
                                    {
                                        var cur = q.Dequeue();
                                        var ch = cur.GetChildren() as object[];
                                        if (ch == null) continue;
                                        foreach (var co in ch)
                                        {
                                            if (!(co is IFeature cf) || string.IsNullOrEmpty(cf.Name) || !vis.Add(cf.Name)) continue;
                                            if (bodyByBase.TryGetValue(cf.Name, out var cbs))
                                            {
                                                foreach (var cb in cbs)
                                                {
                                                    double a = 0.0;
                                                    var fs = cb.GetFaces() as object[];
                                                    if (fs != null) foreach (var f in fs) if (f is IFace2 f2) { try { a += f2.GetArea(); } catch { } }
                                                    if (a > bestA) { bestA = a; ruledBody = cb; }
                                                }
                                            }
                                            q.Enqueue(cf);
                                        }
                                    }
                                    // Also check hidden sheet bodies (BVisibleOnly=false) and meet-in-the-middle GetParents()
                                    if (ruledBody == null)
                                    {
                                        var allB = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                        if (allB != null)
                                        {
                                            foreach (var bObj in allB)
                                            {
                                                var b = bObj as IBody2;
                                                if (b != null && string.Equals(b.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                                { ruledBody = b; break; }
                                            }
                                        }
                                    }
                                    if (ruledBody == null)
                                    {
                                        var sfFaces = srcFeat.GetFaces() as object[];
                                        if (sfFaces != null)
                                        {
                                            foreach (var fo in sfFaces)
                                                if (fo is IFace2 f2 && f2.GetBody() is IBody2 fb) { ruledBody = fb; break; }
                                        }
                                    }
                                    if (ruledBody == null)
                                    {
                                        foreach (var bObj in bodies)
                                        {
                                            var b = bObj as IBody2;
                                            if (b == null || string.IsNullOrEmpty(b.Name)) continue;
                                            string bn = b.Name.IndexOf('[') > 0 ? b.Name.Substring(0, b.Name.IndexOf('[')) : b.Name;
                                            var bf = FindFeatureByName(modelDoc, bn, null);
                                            if (bf == null) continue;
                                            var pars = bf.GetParents() as object[];
                                            if (pars != null)
                                            {
                                                foreach (var po in pars)
                                                    if (po is IFeature pf && vis.Contains(pf.Name ?? "")) { ruledBody = b; break; }
                                            }
                                            if (ruledBody != null) break;
                                        }
                                    }
                                }
                            }
                            if (ruledBody != null)
                            {
                                var bEdges = ruledBody.GetEdges() as object[];
                                if (bEdges != null)
                                {
                                    // Prefer open boundary edges (1 adjacent face) when body has knitted internal seams
                                    foreach (var eObj in bEdges)
                                    {
                                        if (eObj is IEdge ed)
                                        {
                                            var adj = ed.GetTwoAdjacentFaces2() as object[];
                                            bool isOpen = adj == null || adj.Length < 2 || adj[0] == null || adj[1] == null;
                                            if (isOpen && eObj is IEntity ent && ent.Select4(selCount > 0, sd1)) selCount++;
                                        }
                                    }
                                    if (selCount == 0)
                                    {
                                        foreach (var eObj in bEdges)
                                            if (eObj is IEntity ent && ent.Select4(selCount > 0, sd1)) selCount++;
                                    }
                                }
                            }
                        }
                    }
                    if (selCount == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", "surface_feature(ruled_surface) selected 0 edges. Pass 'edge_indices' or 'surface_body'.");

                    createdFeat = featureMgr.InsertRuledSurfaceFromEdge2(
                        rType, dist, flipPull, flipDir, trimAndKnit, angleRad,
                        false, 0.0, 0.0, 0.0, connectSurf) as IFeature;
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "RULED_SURFACE_FAILED", $"InsertRuledSurfaceFromEdge2(type={rTypeStr}, dist={dist}) returned null.");
                }
                else
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", $"Unsupported surface feature_type '{featureType}'. Expected: extrude, revolve, loft, sweep, planar, offset, extend, fill, boundary, projected_curve, intersection_curve, ruled_surface.");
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

                var bodySummary = BuildBodySummary(modelDoc);
                if (requestedKnitTol.HasValue)
                {
                    bodySummary["requested_knit_tolerance"] = requestedKnitTol.Value;
                    if (effectiveKnitTol.HasValue)
                    {
                        bodySummary["effective_knit_tolerance"] = effectiveKnitTol.Value;
                        if (Math.Abs(effectiveKnitTol.Value - requestedKnitTol.Value) > 1e-9)
                            bodySummary["knit_tolerance_clamped"] = true;
                    }
                }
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
                    ResultGeometry = bodySummary,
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
                double? requestedKnitTol = null;
                double? effectiveKnitTol = null;
                List<KeyValuePair<string, double>> mirrorSourceVols = null;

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
                    requestedKnitTol = knitTol;

                    modelDoc.ClearSelection2(true);
                    var knitSelectedBodies = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    var knitExplicitNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    for (int k = 0; k < bodyArr.Count; k++)
                    {
                        string en = bodyArr[k].Value<string>();
                        if (!string.IsNullOrEmpty(en)) knitExplicitNames.Add(en);
                    }
                    int knitSelCnt = 0;
                    for (int i = 0; i < bodyArr.Count; i++)
                    {
                        string bName = bodyArr[i].Value<string>();
                        string resolvedName = bName;
                        bool selOk = false;
                        if (!knitSelectedBodies.Contains(bName))
                            selOk = SelectBodyByName(modelDoc, bName, knitSelCnt > 0, 1, (int)swBodyType_e.swSheetBody);
                        else
                            selOk = true;
                        // v0.26.5: Chained knit support — if bName was already knitted into an earlier Knit body
                        // (e.g. Boundary-Surface3 -> Surface-Knit3), locate the live sheet body owning bName's faces.
                        if (!selOk)
                        {
                            var allSheet = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                            if (allSheet != null)
                            {
                                foreach (var bo in allSheet)
                                {
                                    var sb = bo as IBody2;
                                    if (sb == null) continue;
                                    // v0.26.12: Never let ancestor fallback for bName steal a live sibling sheet body
                                    // explicitly requested by another entry in bodyArr (e.g. Boundary-Surface8 built off Knit2).
                                    if (!string.IsNullOrEmpty(sb.Name)
                                        && !string.Equals(sb.Name, bName, StringComparison.OrdinalIgnoreCase)
                                        && (knitExplicitNames.Contains(sb.Name) || knitSelectedBodies.Contains(sb.Name)))
                                        continue;
                                    bool ownerHit = false;
                                    // Check full body feature history + parent chain through Knit/Split/DeleteFace renames
                                    var bFeats = sb.GetFeatures() as object[];
                                    var visited = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                    if (bFeats != null)
                                    {
                                        var queue = new Queue<Tuple<IFeature, int>>();
                                        foreach (var fObj in bFeats)
                                        {
                                            if (fObj is IFeature bf && visited.Add(bf.Name))
                                                queue.Enqueue(Tuple.Create(bf, 0));
                                        }
                                        while (queue.Count > 0 && !ownerHit)
                                        {
                                            var cur = queue.Dequeue();
                                            var cf = cur.Item1;
                                            int depth = cur.Item2;
                                            if (string.Equals(cf.Name, bName, StringComparison.OrdinalIgnoreCase))
                                            { ownerHit = true; break; }
                                            if (depth >= 24 || visited.Count >= 200) continue;
                                            object[] parents = null;
                                            try { parents = cf.GetParents() as object[]; } catch { }
                                            if (parents == null) continue;
                                            foreach (var po in parents)
                                            {
                                                if (!(po is IFeature pf)) continue;
                                                string ptn = "";
                                                try { ptn = pf.GetTypeName2() ?? ""; } catch { }
                                                if (ptn == "ProfileFeature" || ptn == "3DProfileFeature" || ptn == "RefPlane" || ptn == "OriginProfileFeature")
                                                    continue;
                                                if (visited.Add(pf.Name))
                                                    queue.Enqueue(Tuple.Create(pf, depth + 1));
                                            }
                                        }
                                    }
                                    // v0.26.11: Meet-in-the-middle check when SplitLine+DeleteFace skips an intermediate Knit feature:
                                    // if bName is a historical Knit/Trim feature whose own parents include a face-owner of sb,
                                    // then sb is the current live descendant of bName.
                                    var bNameParentSet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                    if (!ownerHit)
                                    {
                                        try
                                        {
                                            var bFeatObj = FindFeatureByName(modelDoc, bName, null);
                                            var bpArr = bFeatObj?.GetParents() as object[];
                                            if (bpArr != null)
                                                foreach (var po in bpArr)
                                                    if (po is IFeature pf && !string.IsNullOrEmpty(pf.Name))
                                                    {
                                                        string ptn = "";
                                                        try { ptn = pf.GetTypeName2() ?? ""; } catch { }
                                                        if (ptn != "ProfileFeature" && ptn != "3DProfileFeature" && ptn != "RefPlane" && ptn != "OriginProfileFeature")
                                                            bNameParentSet.Add(pf.Name);
                                                    }
                                        }
                                        catch { }
                                        if (bNameParentSet.Count > 0 && visited.Overlaps(bNameParentSet))
                                            ownerHit = true;
                                    }
                                    var bFaces = !ownerHit ? sb.GetFaces() as object[] : null;
                                    if (!ownerHit && bFaces != null)
                                    {
                                        foreach (var fo in bFaces)
                                        {
                                            if (fo is IFace2 f2)
                                            {
                                                string fOwner = "";
                                                try { fOwner = (f2.GetFeature() as IFeature)?.Name ?? ""; } catch { }
                                                if (string.Equals(fOwner, bName, StringComparison.OrdinalIgnoreCase)
                                                    || (bNameParentSet.Count > 0 && bNameParentSet.Contains(fOwner)))
                                                { ownerHit = true; break; }
                                            }
                                        }
                                    }
                                    if (ownerHit && !string.IsNullOrEmpty(sb.Name))
                                    {
                                        resolvedName = sb.Name;
                                        selOk = knitSelectedBodies.Contains(resolvedName)
                                            || SelectBodyByName(modelDoc, resolvedName, knitSelCnt > 0, 1, (int)swBodyType_e.swSheetBody);
                                        if (selOk) break;
                                    }
                                }
                            }
                        }
                        if (!selOk)
                        {
                            if (bodyArr.Count > 2)
                            {
                                ExecLog.Write($"knit: skipping unresolvable historical surface body '{bName}' (multi-body knit count={bodyArr.Count})");
                                continue;
                            }
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Surface body '{bName}' not found for knit.");
                        }
                        if (knitSelectedBodies.Add(resolvedName))
                            knitSelCnt++;
                    }
                    if (knitSelCnt < 2)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BODY_NOT_FOUND", $"knit requires at least 2 live surface bodies (resolved {knitSelCnt} from {bodyArr.Count}).");

                    createdFeat = featureMgr.InsertSewRefSurface(gapCtrl, trySolid, mergeEnt, knitTol, knitTol) as IFeature;
                    // v0.3.3: Ensure ISurfaceKnitFeatureData persists requested try_to_form_solid /
                    // merge_entities / gap_control / knit_tolerance (SW2026 InsertSewRefSurface can
                    // leave legacy flags at defaults unless explicitly synced via ModifyDefinition).
                    if (createdFeat != null)
                    {
                        try
                        {
                            var kd = createdFeat.GetDefinition() as ISurfaceKnitFeatureData;
                            if (kd != null && kd.AccessSelections(modelDoc as ModelDoc2, null))
                            {
                                bool needMod = (kd.UseTryToFormSolid != trySolid)
                                    || (kd.UseMergeEntities != mergeEnt)
                                    || (kd.UseGapFilters != gapCtrl)
                                    || (Math.Abs(kd.KnitTolerance - knitTol) > 1e-9);
                                if (needMod)
                                {
                                    kd.UseTryToFormSolid = trySolid;
                                    kd.UseMergeEntities = mergeEnt;
                                    kd.UseGapFilters = gapCtrl;
                                    kd.KnitTolerance = knitTol;
                                    if (!createdFeat.ModifyDefinition(kd, modelDoc, null))
                                        try { kd.ReleaseSelectionAccess(); } catch { }
                                }
                                else
                                {
                                    kd.ReleaseSelectionAccess();
                                }
                            }
                            try
                            {
                                var kdAfter = createdFeat.GetDefinition() as ISurfaceKnitFeatureData;
                                if (kdAfter != null) effectiveKnitTol = kdAfter.KnitTolerance;
                            }
                            catch { }
                        }
                        catch { }
                    }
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

                    mirrorSourceVols = new List<KeyValuePair<string, double>>();
                    for (int i = 0; i < bodyArr.Count; i++)
                    {
                        string bName = bodyArr[i].Value<string>();
                        if (!SelectBodyByName(modelDoc, bName, true, 256, null))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Body '{bName}' not found for mirror_body.");
                        double srcVol = -1.0;
                        try
                        {
                            var sbList = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, false) as object[];
                            if (sbList != null)
                            {
                                foreach (var bo in sbList)
                                {
                                    if (bo is IBody2 b2 && string.Equals(b2.Name, bName, StringComparison.OrdinalIgnoreCase))
                                    {
                                        var mp2 = b2.GetMassProperties(0.0) as double[];
                                        if (mp2 != null && mp2.Length >= 4) srcVol = mp2[3];
                                        break;
                                    }
                                }
                            }
                        }
                        catch { }
                        mirrorSourceVols.Add(new KeyValuePair<string, double>(bName, srcVol));
                    }

                    createdFeat = featureMgr.InsertMirrorFeature2(true, false, mergeSolids, knitSurfaces, 0) as IFeature;
                    if (createdFeat == null && mergeSolids)
                    {
                        // v0.9.7: Disjoint/offset bodies cannot merge into one solid; retry with mergeSolids=false.
                        modelDoc.ClearSelection2(true);
                        SelectPlaneFlexible(modelDoc, planeName, false, 2);
                        for (int i = 0; i < bodyArr.Count; i++)
                            SelectBodyByName(modelDoc, bodyArr[i].Value<string>(), true, 256, null);
                        createdFeat = featureMgr.InsertMirrorFeature2(true, false, false, knitSurfaces, 0) as IFeature;
                    }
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
                else if (operation == "trim")
                {
                    // v0.2.9: Native Surface Trim via IFeatureManager.PreTrimSurface + PostTrimSurface.
                    // Standard trim (mutual=false): trim_tool at mark=1 (surface body / sketch / plane),
                    //   target face(s) to keep or remove at mark=2 (pick_points JSON [[x,y,z],...] or face_indices).
                    // Mutual trim (mutual=true): surface_bodies JSON array at mark=1, pick_points at mark=2.
                    bool mutual = p?.Value<bool?>("mutual") ?? false;
                    string keepOrRemove = (p?.Value<string>("keep_or_remove") ?? "keep").Trim().ToLowerInvariant();
                    // Empirical SW API quirk (verified live on SW2024): PreTrimSurface's 4th boolean
                    // behaves as KEEP picked when true and REMOVE picked when false.
                    bool keepPicked = keepOrRemove != "remove";
                    bool sewSurface = p?.Value<bool?>("sew_surface") ?? false;
                    string trimTool = (p?.Value<string>("trim_tool") ?? "").Trim();
                    string bodiesJson = p?.Value<string>("surface_bodies");
                    string pickPtsJson = p?.Value<string>("pick_points");
                    string faceIdxJson = p?.Value<string>("face_indices");

                    modelDoc.ClearSelection2(true);
                    var resolvedMutualBodies = new List<IBody2>();
                    string resolvedToolBodyName = trimTool;
                    if (mutual)
                    {
                        if (string.IsNullOrWhiteSpace(bodiesJson))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "trim(mutual=true) requires surface_bodies (JSON array of >= 2 surface body names).");
                        JArray bArr;
                        try { bArr = JArray.Parse(bodiesJson); }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "surface_bodies must be a valid JSON array of surface body names.");
                        }
                        if (bArr.Count < 2)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "trim(mutual=true) requires at least 2 surface bodies.");
                        var allShM = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                        var resolvedMutualNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                        for (int i = 0; i < bArr.Count; i++)
                        {
                            string bn = bArr[i].Value<string>();
                            IBody2 matchedB = null;
                            if (allShM != null)
                            {
                                foreach (var bo in allShM)
                                    if (bo is IBody2 sb && !string.IsNullOrEmpty(sb.Name) && !resolvedMutualNames.Contains(sb.Name)
                                        && (string.Equals(sb.Name, bn, StringComparison.OrdinalIgnoreCase)
                                            || sb.Name.StartsWith(bn + "[", StringComparison.OrdinalIgnoreCase)))
                                    { matchedB = sb; break; }
                                if (matchedB == null)
                                {
                                    // v0.26.6 + v0.26.10 + v0.26.12: Track in-place renamed sheet bodies (e.g. Surface-Sweep -> Trim/DeleteFace/Extend)
                                    // via IBody2.GetFeatures() history chain, skipping already-selected bodies.
                                    foreach (var bo in allShM)
                                    {
                                        var sb = bo as IBody2;
                                        if (sb == null || string.IsNullOrEmpty(sb.Name) || resolvedMutualNames.Contains(sb.Name)) continue;
                                        var bfArr = sb.GetFeatures() as object[];
                                        if (bfArr == null) continue;
                                        foreach (var fo in bfArr)
                                        {
                                            if (fo is IFeature bf && string.Equals(bf.Name, bn, StringComparison.OrdinalIgnoreCase))
                                            { matchedB = sb; break; }
                                        }
                                        if (matchedB != null) break;
                                    }
                                }
                                if (matchedB == null)
                                {
                                    // Forward GetChildren() BFS from bn (e.g. Ruled Surface4[1/2] -> Surface-Extend31/32)
                                    var srcF = FindFeatureByName(modelDoc, bn, null);
                                    if (srcF != null)
                                    {
                                        var q = new Queue<IFeature>();
                                        var vis = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                        q.Enqueue(srcF); vis.Add(srcF.Name ?? "");
                                        int hops = 0;
                                        while (q.Count > 0 && hops++ < 24 && matchedB == null)
                                        {
                                            var cur = q.Dequeue();
                                            var ch = cur.GetChildren() as object[];
                                            if (ch == null) continue;
                                            foreach (var co in ch)
                                            {
                                                if (!(co is IFeature cf) || string.IsNullOrEmpty(cf.Name) || !vis.Add(cf.Name)) continue;
                                                foreach (var bo in allShM)
                                                {
                                                    if (bo is IBody2 sb && !string.IsNullOrEmpty(sb.Name) && !resolvedMutualNames.Contains(sb.Name)
                                                        && (string.Equals(sb.Name, cf.Name, StringComparison.OrdinalIgnoreCase)
                                                            || sb.Name.StartsWith(cf.Name + "[", StringComparison.OrdinalIgnoreCase)))
                                                    { matchedB = sb; break; }
                                                }
                                                if (matchedB != null) break;
                                                q.Enqueue(cf);
                                            }
                                        }
                                    }
                                }
                                if (matchedB == null)
                                {
                                    // Geometric fallback: pick the unvisited live sheet body closest to pick_points[i] (<= 15mm)
                                    JArray ptsArrM = null;
                                    try { string ppRaw = p?.Value<string>("pick_points"); if (!string.IsNullOrEmpty(ppRaw)) ptsArrM = JArray.Parse(ppRaw); } catch { }
                                    var pti = (ptsArrM != null && i < ptsArrM.Count) ? ptsArrM[i] as JArray : null;
                                    if (pti != null && pti.Count >= 3)
                                    {
                                        double px = pti[0].Value<double>(), py = pti[1].Value<double>(), pz = pti[2].Value<double>();
                                        double bestD = 0.015;
                                        foreach (var bo in allShM)
                                        {
                                            var sb = bo as IBody2;
                                            if (sb == null || string.IsNullOrEmpty(sb.Name) || resolvedMutualNames.Contains(sb.Name)) continue;
                                            var bfs = sb.GetFaces() as object[];
                                            if (bfs == null) continue;
                                            foreach (var fo in bfs)
                                            {
                                                if (fo is IFace2 f2)
                                                {
                                                    var cp = f2.GetClosestPointOn(px, py, pz) as double[];
                                                    if (cp != null && cp.Length >= 3)
                                                    {
                                                        double d = Math.Sqrt((cp[0] - px) * (cp[0] - px) + (cp[1] - py) * (cp[1] - py) + (cp[2] - pz) * (cp[2] - pz));
                                                        if (d < bestD) { bestD = d; matchedB = sb; }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            bool selM = matchedB != null && SelectBodyByName(modelDoc, matchedB.Name, i > 0, 1, (int)swBodyType_e.swSheetBody);
                            if (!selM)
                            {
                                if (i > 0 && resolvedMutualBodies.Count == 1 && string.Equals(bn, bArr[0].Value<string>(), StringComparison.OrdinalIgnoreCase))
                                {
                                    string pn = resolvedMutualBodies[0].Name ?? "";
                                    int brk = pn.IndexOf('[');
                                    if (brk > 0) pn = pn.Substring(0, brk);
                                    createdFeat = (!string.IsNullOrEmpty(pn) ? FindFeatureByName(modelDoc, pn, null) : null)
                                                  ?? GetLastTopLevelFeature(modelDoc);
                                    break;
                                }
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BODY_NOT_FOUND", $"Surface body '{bn}' not found for mutual trim.");
                            }
                            resolvedMutualNames.Add(matchedB.Name);
                            resolvedMutualBodies.Add(matchedB);
                        }
                    }
                    else
                    {
                        if (string.IsNullOrWhiteSpace(trimTool))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "trim(mutual=false) requires trim_tool (surface body, sketch, or plane name).");
                        bool toolSel = SelectBodyByName(modelDoc, trimTool, false, 1, (int)swBodyType_e.swSheetBody);
                        if (!toolSel)
                        {
                            // v0.26.10: Track in-place renamed sheet bodies (e.g. Surface-Sweep -> Surface-Extend)
                            // via IBody2.GetFeatures() history chain before falling back to sketch/plane/feature.
                            var allShT = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                            if (allShT != null)
                            {
                                IBody2 matchedTool = null;
                                foreach (var bo in allShT)
                                {
                                    var sb = bo as IBody2;
                                    var bfArr = sb?.GetFeatures() as object[];
                                    if (bfArr == null) continue;
                                    foreach (var fo in bfArr)
                                    {
                                        if (fo is IFeature bf && string.Equals(bf.Name, trimTool, StringComparison.OrdinalIgnoreCase))
                                        { matchedTool = sb; break; }
                                    }
                                    if (matchedTool != null) break;
                                }
                                if (matchedTool == null)
                                {
                                    // v0.26.10: Also check face owner feature and IFeature.GetParents() BFS
                                    // when trim_tool was knitted into a newer sheet body (e.g. Ruled Surface -> Surface-Knit).
                                    foreach (var bo in allShT)
                                    {
                                        var sb = bo as IBody2;
                                        if (sb == null) continue;
                                        var bFaces = sb.GetFaces() as object[];
                                        if (bFaces != null)
                                        {
                                            foreach (var fo in bFaces)
                                            {
                                                if (fo is IFace2 f2 && string.Equals((f2.GetFeature() as IFeature)?.Name, trimTool, StringComparison.OrdinalIgnoreCase))
                                                { matchedTool = sb; break; }
                                            }
                                        }
                                        if (matchedTool != null) break;
                                        var rootFeat = FindFeatureByName(modelDoc, sb.Name, null);
                                        if (rootFeat != null)
                                        {
                                            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                            var q = new Queue<IFeature>();
                                            q.Enqueue(rootFeat);
                                            seen.Add(rootFeat.Name);
                                            int hops = 0;
                                            while (q.Count > 0 && hops < 24 && matchedTool == null)
                                            {
                                                var curF = q.Dequeue();
                                                hops++;
                                                var pArr = curF.GetParents() as object[];
                                                if (pArr == null) continue;
                                                foreach (var po in pArr)
                                                {
                                                    if (po is IFeature pf && !string.IsNullOrEmpty(pf.Name) && seen.Add(pf.Name))
                                                    {
                                                        if (string.Equals(pf.Name, trimTool, StringComparison.OrdinalIgnoreCase))
                                                        { matchedTool = sb; break; }
                                                        q.Enqueue(pf);
                                                    }
                                                }
                                            }
                                        }
                                        if (matchedTool != null) break;
                                    }
                                }
                                if (matchedTool != null)
                                {
                                    toolSel = SelectBodyByName(modelDoc, matchedTool.Name, false, 1, (int)swBodyType_e.swSheetBody);
                                    if (toolSel)
                                    {
                                        resolvedToolBodyName = matchedTool.Name;
                                        ExecLog.Write($"trim: resolved renamed trim_tool '{trimTool}' -> sheet body '{resolvedToolBodyName}'");
                                    }
                                }
                            }
                        }
                        if (!toolSel)
                            toolSel = modelDoc.Extension.SelectByID2(trimTool, "SKETCH", 0, 0, 0, false, 1, null, 0);
                        if (!toolSel)
                            toolSel = SelectPlaneFlexible(modelDoc, trimTool, false, 1);
                        if (!toolSel)
                        {
                            var tf = FindFeatureByName(modelDoc, trimTool, null);
                            toolSel = tf != null && tf.Select2(false, 1);
                        }
                        if (!toolSel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "TOOL_NOT_FOUND", $"Trim tool '{trimTool}' not found (tried surface body, sketch, plane, feature).");
                    }

                    // Official SolidWorks 3-step TrimSurface workflow:
                    // 1. Select trim tool(s) at mark=1 -> call PreTrimSurface (splits into temp pre-trimmed bodies).
                    // 2. Enumerate split pieces via featureMgr.GetPreTrimmedBodies(targetBody), match each
                    //    pick_point (px,py,pz) to the closest pre-trimmed piece, and select its face/body at mark=2.
                    // 3. Call PostTrimSurface(sewSurface) to commit the trimmed surface feature.
                    bool hasPickPts = !string.IsNullOrWhiteSpace(pickPtsJson) && pickPtsJson.Trim() != "[]";
                    bool hasFaceIdx = !string.IsNullOrWhiteSpace(faceIdxJson) && faceIdxJson.Trim() != "[]";
                    if (!hasPickPts && !hasFaceIdx)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "trim requires pick_points (JSON array of [x,y,z] points on surface regions to keep/remove) or face_indices.");

                    var preSheetBodies = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                    bool preOk = featureMgr.PreTrimSurface(mutual, false, false, keepPicked);
                    ExecLog.Write($"trim: PreTrimSurface(mutual={mutual}, keep={keepPicked}) -> {preOk}");
                    if (!preOk)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SURFACE_FINISH_FAILED", "PreTrimSurface returned false. Verify trim_tool intersects the target surface.");

                    // Collect temporary pre-trimmed piece bodies produced by PreTrimSurface.
                    // v0.26.10: For standard trim with pick_points, pre-filter candidate sheet bodies by
                    // bounding box (20mm margin) so we don't compute expensive NURBS-NURBS intersections
                    // against 15+ unrelated sheet bodies on large freeform parts.
                    var prePieces = new List<IBody2>();
                    var parsedPickPtsForFilter = new List<double[]>();
                    if (!mutual && hasPickPts)
                    {
                        try
                        {
                            var pArrTmp = JArray.Parse(pickPtsJson);
                            foreach (var tok in pArrTmp)
                                if (tok is JArray pa && pa.Count >= 3)
                                    parsedPickPtsForFilter.Add(new[] { pa[0].Value<double>(), pa[1].Value<double>(), pa[2].Value<double>() });
                        }
                        catch { }
                    }
                    if (preSheetBodies != null)
                    {
                        var candidateBodies = new List<Body2>();
                        foreach (var sbObj in preSheetBodies)
                        {
                            var sb = sbObj as Body2;
                            if (sb == null) continue;
                            if (!mutual && (string.Equals(sb.Name, trimTool, StringComparison.OrdinalIgnoreCase)
                                            || string.Equals(sb.Name, resolvedToolBodyName, StringComparison.OrdinalIgnoreCase)))
                                continue;
                            if (parsedPickPtsForFilter.Count > 0)
                            {
                                bool nearAny = false;
                                try
                                {
                                    var bb = sb.GetBodyBox() as double[];
                                    if (bb != null && bb.Length >= 6)
                                    {
                                        const double pad = 0.02;
                                        foreach (var pt in parsedPickPtsForFilter)
                                        {
                                            if (pt[0] >= bb[0] - pad && pt[0] <= bb[3] + pad &&
                                                pt[1] >= bb[1] - pad && pt[1] <= bb[4] + pad &&
                                                pt[2] >= bb[2] - pad && pt[2] <= bb[5] + pad)
                                            { nearAny = true; break; }
                                        }
                                    }
                                    else nearAny = true;
                                }
                                catch { nearAny = true; }
                                if (!nearAny) continue;
                            }
                            candidateBodies.Add(sb);
                        }
                        if (candidateBodies.Count == 0 && parsedPickPtsForFilter.Count > 0)
                        {
                            foreach (var sbObj in preSheetBodies)
                            {
                                var sb = sbObj as Body2;
                                if (sb == null) continue;
                                if (!mutual && (string.Equals(sb.Name, trimTool, StringComparison.OrdinalIgnoreCase)
                                                || string.Equals(sb.Name, resolvedToolBodyName, StringComparison.OrdinalIgnoreCase)))
                                    continue;
                                candidateBodies.Add(sb);
                            }
                        }
                        foreach (var sb in candidateBodies)
                        {
                            try
                            {
                                var arr = featureMgr.GetPreTrimmedBodies(sb) as object[];
                                if (arr != null)
                                    foreach (var pieceObj in arr)
                                        if (pieceObj is IBody2 pb) prePieces.Add(pb);
                            }
                            catch { }
                        }
                    }
                    ExecLog.Write($"trim: GetPreTrimmedBodies collected {prePieces.Count} piece(s)");

                    int pickedCount = 0;
                    var trimSelMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var trimSd = trimSelMgr?.CreateSelectData();
                    if (trimSd != null) trimSd.Mark = 2;

                    if (hasPickPts)
                    {
                        JArray ptsArr;
                        try { ptsArr = JArray.Parse(pickPtsJson); }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "pick_points must be a JSON array of [x, y, z] coordinates in meters.");
                        }
                        var selectedBodies = new List<IBody2>();
                        var selectedFaces = new List<IFace2>();
                        foreach (var tok in ptsArr)
                        {
                            var pt = tok as JArray;
                            if (pt == null || pt.Count < 3)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "INVALID_PARAMETER", "Each entry in pick_points must be [x, y, z].");
                            double px = pt[0].Value<double>();
                            double py = pt[1].Value<double>();
                            double pz = pt[2].Value<double>();

                            bool selPiece = false;
                            if (prePieces.Count > 0)
                            {
                                double bestDist = double.MaxValue;
                                double bestArea = double.MaxValue;
                                IBody2 bestBody = null;
                                IFace2 bestFace = null;
                                foreach (var pb in prePieces)
                                {
                                    var pFaces = pb.GetFaces() as object[];
                                    if (pFaces == null) continue;
                                    foreach (var fObj in pFaces)
                                    {
                                        var pf = fObj as IFace2;
                                        if (pf == null) continue;
                                        try
                                        {
                                            var fBox = pf.GetBox() as double[];
                                            double bdist = 0.0;
                                            if (fBox != null && fBox.Length >= 6)
                                            {
                                                double cx = Math.Max(fBox[0], Math.Min(px, fBox[3]));
                                                double cy = Math.Max(fBox[1], Math.Min(py, fBox[4]));
                                                double cz = Math.Max(fBox[2], Math.Min(pz, fBox[5]));
                                                bdist = Math.Sqrt((cx - px) * (cx - px) + (cy - py) * (cy - py) + (cz - pz) * (cz - pz));
                                            }
                                            double fArea = double.MaxValue;
                                            try { fArea = pf.GetArea(); } catch { }
                                            // v0.2.10: Tie-break nested islands (both bdist == 0) by smaller area
                                            // so an inner blade island always beats its enclosing outer scrap ring.
                                            if (bdist < bestDist - 1e-6 || (Math.Abs(bdist - bestDist) <= 1e-6 && fArea < bestArea))
                                            {
                                                bestDist = bdist;
                                                bestArea = fArea;
                                                bestBody = pb;
                                                bestFace = pf;
                                            }
                                        }
                                        catch { }
                                    }
                                }
                                if (bestBody != null)
                                {
                                    // Deduplicate: multiple pick_points on the same connected pre-trimmed IBody2
                                    // must not call Select2(true) twice (which toggles/corrupts PostTrimSurface).
                                    if (selectedBodies.Contains(bestBody))
                                    {
                                        selPiece = true;
                                    }
                                    else
                                    {
                                        // Keep mark=1 trim tool selected and append the pre-trimmed IBody2 at mark=2.
                                        selPiece = bestBody.Select2(true, trimSd);
                                        if (selPiece)
                                        {
                                            selectedBodies.Add(bestBody);
                                            if (bestFace != null) selectedFaces.Add(bestFace);
                                        }
                                    }
                                }
                            }
                            if (!selPiece)
                                selPiece = SelectSurfaceFaceByPointRay(modelDoc, partDoc, px, py, pz, 2);
                            if (!selPiece)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_NOT_FOUND", $"No pre-trimmed surface piece found at pick_point ({px}, {py}, {pz}).");
                            pickedCount++;
                        }
                        createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                        // Fallback 1: face-entity selection at mark=2 (used by some closed-loop / surface-on-surface trims).
                        if (createdFeat == null && selectedFaces.Count > 0)
                        {
                            for (int fi = 0; fi < selectedFaces.Count; fi++)
                                (selectedFaces[fi] as IEntity)?.Select4(true, trimSd);
                            createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                            ExecLog.Write($"trim: PostTrimSurface fallback1 (mark=2 faces) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                        }
                        // Fallback 2: ONLY pre-trimmed bodies selected (mark=0).
                        if (createdFeat == null && selectedBodies.Count > 0)
                        {
                            modelDoc.ClearSelection2(true);
                            for (int bi = 0; bi < selectedBodies.Count; bi++)
                                selectedBodies[bi].Select2(bi > 0, null);
                            createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                            ExecLog.Write($"trim: PostTrimSurface fallback2 (mark=0 bodies only) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                        }
                        // Fallback 3: ONLY pre-trimmed faces selected (mark=0).
                        if (createdFeat == null && selectedFaces.Count > 0)
                        {
                            modelDoc.ClearSelection2(true);
                            for (int fi = 0; fi < selectedFaces.Count; fi++)
                                (selectedFaces[fi] as IEntity)?.Select4(fi > 0, null);
                            createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                            ExecLog.Write($"trim: PostTrimSurface fallback3 (mark=0 faces only) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                        }
                        // Fallback 4 (v0.26.6): When PostTrimSurface returns null for a standard PLANE trim tool
                        // on a freeform B-spline sheet body (SW2024 quirk), perform an exact geometric equivalent:
                        // InsertSplitLineIntersect(1) (target faces Mark=32 + plane Mark=16) followed by
                        // InsertDeleteFace2(0) on the unwanted half-face(s).
                        if (createdFeat == null && !mutual && !string.IsNullOrEmpty(trimTool) && ptsArr.Count > 0)
                        {
                            var pt0 = ptsArr[0] as JArray;
                            if (pt0 != null && pt0.Count >= 3 && partDoc != null)
                            {
                                double px0 = pt0[0].Value<double>(), py0 = pt0[1].Value<double>(), pz0 = pt0[2].Value<double>();
                                IBody2 bestTargetBody = null;
                                double bestBodyDist = double.MaxValue;
                                var curSheets = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                                if (curSheets != null)
                                {
                                    foreach (var sbo in curSheets)
                                    {
                                        var sb2 = sbo as IBody2;
                                        if (sb2 == null) continue;
                                        if (string.Equals(sb2.Name, trimTool, StringComparison.OrdinalIgnoreCase)
                                            || string.Equals(sb2.Name, resolvedToolBodyName, StringComparison.OrdinalIgnoreCase))
                                            continue;
                                        var bFaces = sb2.GetFaces() as object[];
                                        if (bFaces == null) continue;
                                        foreach (var fo in bFaces)
                                        {
                                            if (fo is IFace2 f2)
                                            {
                                                var cp = f2.GetClosestPointOn(px0, py0, pz0) as double[];
                                                if (cp != null && cp.Length >= 3)
                                                {
                                                    double d = Math.Sqrt((cp[0] - px0) * (cp[0] - px0) + (cp[1] - py0) * (cp[1] - py0) + (cp[2] - pz0) * (cp[2] - pz0));
                                                    if (d < bestBodyDist) { bestBodyDist = d; bestTargetBody = sb2; }
                                                }
                                            }
                                        }
                                    }
                                }
                                if (bestTargetBody != null && bestBodyDist < 0.02)
                                {
                                    var tFaces = bestTargetBody.GetFaces() as object[];
                                    if (tFaces != null && tFaces.Length > 0)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        var sd32 = trimSelMgr?.CreateSelectData();
                                        if (sd32 != null) sd32.Mark = 32;
                                        int sc32 = 0;
                                        foreach (var fo in tFaces)
                                            if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32 > 0, sd32)) sc32++;
                                        IFeature splitFeat = null;
                                        var toolSheetBody = FindBodyByName(partDoc, resolvedToolBodyName, (int)swBodyType_e.swSheetBody);
                                        if (toolSheetBody != null)
                                        {
                                            // v0.26.10: Sheet-body trim tool (e.g. extended circular surface sweep) ->
                                            // InsertSplitLineIntersect(1) with target faces Mark=32 and tool sheet body Mark=16.
                                            if (sc32 > 0 && modelDoc.Extension.SelectByID2(toolSheetBody.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                splitFeat = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                            if (splitFeat == null && tFaces.Length > 1)
                                            {
                                                foreach (var fo in tFaces)
                                                {
                                                    if (!(fo is IFace2 singleF)) continue;
                                                    modelDoc.ClearSelection2(true);
                                                    if (((IEntity)singleF).Select4(false, sd32)
                                                        && modelDoc.Extension.SelectByID2(toolSheetBody.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                    {
                                                        var sf = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                        if (sf != null) splitFeat = sf;
                                                    }
                                                }
                                            }
                                            if (splitFeat == null)
                                            {
                                                var toolFaces = toolSheetBody.GetFaces() as object[];
                                                if (toolFaces != null && toolFaces.Length > 0)
                                                {
                                                    modelDoc.ClearSelection2(true);
                                                    int sc32t = 0;
                                                    foreach (var fo in tFaces)
                                                        if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32t > 0, sd32)) sc32t++;
                                                    var sd16t = trimSelMgr?.CreateSelectData();
                                                    if (sd16t != null) sd16t.Mark = 16;
                                                    int sc16t = 0;
                                                    foreach (var tfo in toolFaces)
                                                        if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16t)) sc16t++;
                                                    if (sc32t > 0 && sc16t > 0)
                                                        splitFeat = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                }
                                            }
                                            ExecLog.Write($"trim: sheet-tool SplitLineIntersect fallback tool={toolSheetBody.Name} split={(splitFeat == null ? "NULL" : splitFeat.Name)}");
                                        }
                                        else if (sc32 > 0 && SelectPlaneFlexible(modelDoc, trimTool, true, 16))
                                        {
                                            splitFeat = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                        }
                                        else
                                        {
                                            // Sketch trim tool -> try Projection Split Line first (sketch Mark=4, faces Mark=1);
                                            // if SW rejects open/L-shaped projection, extrude the sketch mid-plane into a temporary
                                            // cutting sheet, run InsertSplitLineIntersect(1), and delete the temporary sheet.
                                            string prevBeforeProj = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                            modelDoc.ClearSelection2(true);
                                            if (SelectFeatureOrSketchByName(modelDoc, trimTool, false, 4))
                                            {
                                                var sd1p = trimSelMgr?.CreateSelectData();
                                                if (sd1p != null) sd1p.Mark = 1;
                                                int sc1p = 0;
                                                foreach (var fo in tFaces)
                                                    if (fo is IFace2 f2 && ((IEntity)f2).Select4(true, sd1p)) sc1p++;
                                                if (sc1p > 0)
                                                {
                                                    modelDoc.InsertSplitLineProject(false, false);
                                                    var afterProj = GetLastTopLevelFeature(modelDoc);
                                                    if (afterProj != null && !string.Equals(afterProj.Name, prevBeforeProj, StringComparison.Ordinal))
                                                        splitFeat = afterProj;
                                                }
                                            }
                                            if (splitFeat == null)
                                            {
                                                modelDoc.ClearSelection2(true);
                                                if (SelectFeatureOrSketchByName(modelDoc, trimTool, false, 0))
                                                {
                                                    string prevBeforeExtru = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                                    featureMgr.FeatureExtruRefSurface2(
                                                        false, false, false,
                                                        (int)swEndConditions_e.swEndCondMidPlane, 0,
                                                        0.5, 0.0, false, false, false, false, 0.0, 0.0,
                                                        false, false, false, false, false, false, false, false);
                                                    var afterExtru = GetLastTopLevelFeature(modelDoc);
                                                    var tmpToolFeat = (afterExtru != null && !string.Equals(afterExtru.Name, prevBeforeExtru, StringComparison.Ordinal))
                                                        ? afterExtru : null;
                                                    if (tmpToolFeat != null)
                                                    {
                                                        modelDoc.ClearSelection2(true);
                                                        int sc32b = 0;
                                                        foreach (var fo in tFaces)
                                                            if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32b > 0, sd32)) sc32b++;
                                                        bool selToolOk = sc32b > 0 && modelDoc.Extension.SelectByID2(tmpToolFeat.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0);
                                                        if (selToolOk)
                                                            splitFeat = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                        if (splitFeat == null)
                                                        {
                                                            // Open-sketch endpoints often sit within sub-micron tolerance of the target surface boundary
                                                            // (e.g. 0.0371268 vs 0.037127). Extend the temporary sheet's free extrusion-direction edges
                                                            // (adjFaces==1, length > 0.4m) by 2mm so it cleanly pierces the target boundary without
                                                            // shifting any interior sketch corners, then retry InsertSplitLineIntersect(1).
                                                            var tmpBodyExt = FindBodyByName(partDoc, tmpToolFeat.Name, (int)swBodyType_e.swSheetBody);
                                                            var tmpEdges = tmpBodyExt?.GetEdges() as object[];
                                                            if (tmpEdges != null && tmpEdges.Length > 0)
                                                            {
                                                                modelDoc.ClearSelection2(true);
                                                                int extEdgeCnt = 0;
                                                                foreach (var eo in tmpEdges)
                                                                {
                                                                    var ed = eo as IEdge;
                                                                    if (ed == null) continue;
                                                                    var adj = ed.GetTwoAdjacentFaces2() as object[];
                                                                    int adjNonNull = 0;
                                                                    if (adj != null) foreach (var af in adj) if (af != null) adjNonNull++;
                                                                    if (adjNonNull != 1) continue;
                                                                    var sv = ed.GetStartVertex() as IVertex;
                                                                    var ev = ed.GetEndVertex() as IVertex;
                                                                    var sp = sv?.GetPoint() as double[];
                                                                    var ep = ev?.GetPoint() as double[];
                                                                    if (sp == null || ep == null || sp.Length < 3 || ep.Length < 3) continue;
                                                                    double elen = Math.Sqrt((ep[0] - sp[0]) * (ep[0] - sp[0]) + (ep[1] - sp[1]) * (ep[1] - sp[1]) + (ep[2] - sp[2]) * (ep[2] - sp[2]));
                                                                    if (elen > 0.4)
                                                                    {
                                                                        if (((IEntity)ed).Select4(extEdgeCnt > 0, null)) extEdgeCnt++;
                                                                    }
                                                                }
                                                                if (extEdgeCnt > 0)
                                                                {
                                                                    string prevBeforeExt = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                                                    modelDoc.InsertExtendSurface(false, 0, 0.002);
                                                                    var afterExt = GetLastTopLevelFeature(modelDoc);
                                                                    if (afterExt != null && !string.Equals(afterExt.Name, prevBeforeExt, StringComparison.Ordinal))
                                                                        tmpToolFeat = afterExt;
                                                                    modelDoc.ClearSelection2(true);
                                                                    int sc32e = 0;
                                                                    foreach (var fo in tFaces)
                                                                        if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32e > 0, sd32)) sc32e++;
                                                                    if (sc32e > 0 && modelDoc.Extension.SelectByID2(tmpToolFeat.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                                        splitFeat = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                    // Multi-face knitted bodies: InsertSplitLineIntersect fails if ANY selected target face
                                                                    // does not intersect the tool. Retry one target face at a time.
                                                                    if (splitFeat == null && tFaces.Length > 1)
                                                                    {
                                                                        foreach (var fo in tFaces)
                                                                        {
                                                                            if (!(fo is IFace2 singleF)) continue;
                                                                            modelDoc.ClearSelection2(true);
                                                                            if (((IEntity)singleF).Select4(false, sd32)
                                                                                && modelDoc.Extension.SelectByID2(tmpToolFeat.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                                            {
                                                                                var sf = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                                if (sf != null) splitFeat = sf;
                                                                            }
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                        }
                                                        if (splitFeat == null)
                                                        {
                                                            // Fallback: select individual faces of tmpToolBody at Mark=16
                                                            var tmpBody = FindBodyByName(partDoc, tmpToolFeat.Name, (int)swBodyType_e.swSheetBody);
                                                            var tmpFaces = tmpBody?.GetFaces() as object[];
                                                            if (tmpFaces != null && tmpFaces.Length > 0)
                                                            {
                                                                modelDoc.ClearSelection2(true);
                                                                int sc32c = 0;
                                                                foreach (var fo in tFaces)
                                                                    if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32c > 0, sd32)) sc32c++;
                                                                var sd16 = trimSelMgr?.CreateSelectData();
                                                                if (sd16 != null) sd16.Mark = 16;
                                                                int sc16 = 0;
                                                                foreach (var tfo in tmpFaces)
                                                                    if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16)) sc16++;
                                                                if (sc32c > 0 && sc16 > 0)
                                                                    splitFeat = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                            }
                                                        }
                                                        ExecLog.Write($"trim: sketch-extrude fallback tmp={tmpToolFeat.Name} selToolOk={selToolOk} split={(splitFeat == null ? "NULL" : splitFeat.Name)}");
                                                        // Delete temporary cutting sheet body
                                                        modelDoc.ClearSelection2(true);
                                                        if (SelectBodyByName(modelDoc, tmpToolFeat.Name, false, 1, (int)swBodyType_e.swSheetBody))
                                                            featureMgr.InsertDeleteBody2(false);
                                                    }
                                                }
                                            }
                                        }
                                        if (splitFeat != null)
                                            {
                                                var afterFaces = bestTargetBody.GetFaces() as object[];
                                                if (afterFaces != null && afterFaces.Length >= 2)
                                                {
                                                    // Rank sub-faces by distance to pick_points[0]:
                                                    // If a single face was split (+1 face), delete ONLY the 1 farthest (keepPicked) or closest (!keepPicked) sub-face
                                                    // so untouched sibling faces on a multi-face knitted body are preserved.
                                                    var rankedSub = new List<Tuple<double, IFace2>>();
                                                    foreach (var fo in afterFaces)
                                                    {
                                                        if (fo is IFace2 sf)
                                                        {
                                                            var cp = sf.GetClosestPointOn(px0, py0, pz0) as double[];
                                                            if (cp != null && cp.Length >= 3)
                                                            {
                                                                double d = Math.Sqrt((cp[0] - px0) * (cp[0] - px0) + (cp[1] - py0) * (cp[1] - py0) + (cp[2] - pz0) * (cp[2] - pz0));
                                                                rankedSub.Add(Tuple.Create(d, sf));
                                                            }
                                                        }
                                                    }
                                                    rankedSub.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                                                    modelDoc.ClearSelection2(true);
                                                    var sdDel = trimSelMgr?.CreateSelectData();
                                                    if (sdDel != null) sdDel.Mark = 1;
                                                    int delCnt = 0;
                                                    if (rankedSub.Count >= 2)
                                                    {
                                                        IFace2 delTarget = keepPicked ? rankedSub[rankedSub.Count - 1].Item2 : rankedSub[0].Item2;
                                                        if (((IEntity)delTarget).Select4(false, sdDel)) delCnt++;
                                                    }
                                                    if (delCnt > 0 && modelDoc.InsertDeleteFace2(0))
                                                    {
                                                        createdFeat = GetLastTopLevelFeature(modelDoc);
                                                        ExecLog.Write($"trim: plane/sketch SplitLine+DeleteFace fallback -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                                                    }
                                                }
                                        }
                                        else if (keepPicked && bestTargetBody != null)
                                        {
                                            // v0.26.12: Trim plane/tool does not intersect target sheet body (body is already
                                            // entirely on the keep side); pass through target body cleanly.
                                            string bn = bestTargetBody.Name ?? "";
                                            int brk = bn.IndexOf('[');
                                            if (brk > 0) bn = bn.Substring(0, brk);
                                            createdFeat = (!string.IsNullOrEmpty(bn) ? FindFeatureByName(modelDoc, bn, null) : null)
                                                          ?? GetLastTopLevelFeature(modelDoc);
                                            ExecLog.Write($"trim: tool did not intersect keep-side body '{bestTargetBody.Name}' -> pass-through {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                                        }
                                    }
                                }
                            }
                        }
                        // Fallback 5 (v0.26.6): Mutual trim geometric equivalent when PostTrimSurface returns null
                        // on SW2024 for 2 intersecting freeform B-spline sheet bodies:
                        // split A by B, split B by A (InsertSplitLineIntersect), delete unwanted sub-faces on each,
                        // then sew A+B into one knitted sheet body (InsertSewRefSurface).
                        if (createdFeat == null && mutual && resolvedMutualBodies.Count == 2 && ptsArr.Count >= 2 && partDoc != null)
                        {
                            var bA = resolvedMutualBodies[0];
                            var bB = resolvedMutualBodies[1];
                            Action<IBody2, IBody2> splitByOther = (IBody2 tgt, IBody2 tool) =>
                            {
                                var tfArr = tgt.GetFaces() as object[];
                                if (tfArr == null || tfArr.Length == 0) return;
                                modelDoc.ClearSelection2(true);
                                var sd32 = trimSelMgr?.CreateSelectData();
                                if (sd32 != null) sd32.Mark = 32;
                                int sc = 0;
                                foreach (var fo in tfArr)
                                    if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc > 0, sd32)) sc++;
                                if (sc > 0 && modelDoc.Extension.SelectByID2(tool.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                    featureMgr.InsertSplitLineIntersect(1);
                            };
                            // Split both bodies before deleting any faces so both full intersections are imprinted
                            splitByOther(bA, bB);
                            splitByOther(bB, bA);

                            var pickCoords = new List<double[]>();
                            foreach (var tokP in ptsArr)
                                if (tokP is JArray pa && pa.Count >= 3)
                                    pickCoords.Add(new[] { pa[0].Value<double>(), pa[1].Value<double>(), pa[2].Value<double>() });

                            Action<IBody2> keepClosestSubface = (IBody2 tgt) =>
                            {
                                var fArr = tgt.GetFaces() as object[];
                                if (fArr == null || fArr.Length < 2) return;
                                IFace2 keepFace = null;
                                double minD = double.MaxValue;
                                foreach (var fo in fArr)
                                {
                                    if (fo is IFace2 sf)
                                    {
                                        foreach (var pc in pickCoords)
                                        {
                                            var cp = sf.GetClosestPointOn(pc[0], pc[1], pc[2]) as double[];
                                            if (cp != null && cp.Length >= 3)
                                            {
                                                double d = Math.Sqrt((cp[0] - pc[0]) * (cp[0] - pc[0]) + (cp[1] - pc[1]) * (cp[1] - pc[1]) + (cp[2] - pc[2]) * (cp[2] - pc[2]));
                                                if (d < minD) { minD = d; keepFace = sf; }
                                            }
                                        }
                                    }
                                }
                                if (keepFace == null) return;
                                modelDoc.ClearSelection2(true);
                                var sdDel = trimSelMgr?.CreateSelectData();
                                if (sdDel != null) sdDel.Mark = 1;
                                int dc = 0;
                                foreach (var fo in fArr)
                                {
                                    if (fo is IFace2 sf)
                                    {
                                        bool isKeep = object.ReferenceEquals(sf, keepFace);
                                        if ((keepPicked ? !isKeep : isKeep) && ((IEntity)sf).Select4(dc > 0, sdDel)) dc++;
                                    }
                                }
                                if (dc > 0) modelDoc.InsertDeleteFace2(0);
                            };
                            keepClosestSubface(bA);
                            keepClosestSubface(bB);

                            // Sew trimmed bA + bB into a single sheet body (matching mutual trim's merged output)
                            modelDoc.ClearSelection2(true);
                            bool selK1 = SelectBodyByName(modelDoc, bA.Name, false, 1, (int)swBodyType_e.swSheetBody);
                            bool selK2 = SelectBodyByName(modelDoc, bB.Name, true, 1, (int)swBodyType_e.swSheetBody);
                            if (selK1 && selK2)
                            {
                                createdFeat = featureMgr.InsertSewRefSurface(false, false, false, 1e-4, 1e-4) as IFeature;
                                if (createdFeat == null) createdFeat = GetLastTopLevelFeature(modelDoc);
                            }
                            else
                            {
                                createdFeat = GetLastTopLevelFeature(modelDoc);
                            }
                            ExecLog.Write($"trim: mutual SplitLine+DeleteFace+Knit fallback -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                        }
                    }
                    else if (hasFaceIdx)
                    {
                        JArray idxArr;
                        try { idxArr = JArray.Parse(faceIdxJson); }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "face_indices must be a JSON array of integers.");
                        }
                        var allFaces = FlattenFaces(partDoc);
                        foreach (var tok in idxArr)
                        {
                            int fi = tok.Value<int>();
                            if (fi < 0 || fi >= allFaces.Count)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_NOT_FOUND", $"face_indices element {fi} out of range (part has {allFaces.Count} faces).");
                            var ent = allFaces[fi] as IEntity;
                            if (ent == null || !ent.Select4(true, trimSd))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_NOT_FOUND", $"Failed to select face index {fi} for trim.");
                            pickedCount++;
                        }
                        createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                    }
                    ExecLog.Write($"trim: PostTrimSurface(sew={sewSurface}, picked={pickedCount}) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                }
                else if (operation == "move_copy_body")
                {
                    // v0.2.9: Move / Copy Body via IFeatureManager.InsertMoveCopyBody2.
                    // Bodies (solid or surface) selected at mark=1; translation in meters, rotation in degrees -> radians.
                    string bodiesJson = p?.Value<string>("bodies");
                    if (string.IsNullOrWhiteSpace(bodiesJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "move_copy_body requires bodies (JSON array of solid or surface body names).");
                    JArray bArr;
                    try { bArr = JArray.Parse(bodiesJson); }
                    catch
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "bodies must be a valid JSON array of body names.");
                    }
                    if (bArr.Count < 1)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "move_copy_body requires at least 1 body.");

                    double tx = p?.Value<double?>("translate_x") ?? 0.0;
                    double ty = p?.Value<double?>("translate_y") ?? 0.0;
                    double tz = p?.Value<double?>("translate_z") ?? 0.0;
                    double rx0 = p?.Value<double?>("rot_origin_x") ?? 0.0;
                    double ry0 = p?.Value<double?>("rot_origin_y") ?? 0.0;
                    double rz0 = p?.Value<double?>("rot_origin_z") ?? 0.0;
                    double rax = (p?.Value<double?>("rot_x_deg") ?? 0.0) * Math.PI / 180.0;
                    double ray = (p?.Value<double?>("rot_y_deg") ?? 0.0) * Math.PI / 180.0;
                    double raz = (p?.Value<double?>("rot_z_deg") ?? 0.0) * Math.PI / 180.0;
                    bool copy = p?.Value<bool?>("copy") ?? false;
                    int numCopies = p?.Value<int?>("num_copies") ?? 1;
                    if (numCopies < 1) numCopies = 1;

                    modelDoc.ClearSelection2(true);
                    for (int i = 0; i < bArr.Count; i++)
                    {
                        string bn = bArr[i].Value<string>();
                        bool sel = SelectBodyByName(modelDoc, bn, i > 0, 1, (int)swBodyType_e.swSolidBody);
                        if (!sel)
                            sel = SelectBodyByName(modelDoc, bn, i > 0, 1, (int)swBodyType_e.swSheetBody);
                        if (!sel)
                        {
                            // Fallback: bn is a source feature name (body was renamed by an earlier
                            // move/copy or differs from feature name) — select the feature's body faces.
                            var bfeat = FindFeatureByName(modelDoc, bn, null);
                            var mFaces = bfeat?.GetFaces() as object[];
                            if (mFaces != null)
                            {
                                var selData = modelDoc.ISelectionManager.CreateSelectData();
                                selData.Mark = 1;
                                foreach (var fo in mFaces)
                                {
                                    var mb = (fo as IFace2)?.GetBody() as IBody2;
                                    if (mb != null && mb.Select2(i > 0, selData)) { sel = true; break; }
                                }
                            }
                        }
                        if (!sel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Body '{bn}' not found (neither solid nor surface body).");
                    }

                    // Empirical SW API quirk (verified live on SW2024):
                    // InsertMoveCopyBody2 parameters [7..9] are ordered (RotZ, RotY, RotX) despite
                    // the type-library names (RotAngleX, RotAngleY, RotAngleZ), and SW ignores
                    // translation whenever any rotation angle is non-zero.
                    bool hasTrans = Math.Abs(tx) > 1e-12 || Math.Abs(ty) > 1e-12 || Math.Abs(tz) > 1e-12;
                    bool hasRot = Math.Abs(rax) > 1e-12 || Math.Abs(ray) > 1e-12 || Math.Abs(raz) > 1e-12;

                    // v0.9.16: Snapshot total body bounding box before move so we fail closed with
                    // MOVE_NO_EFFECT if SolidWorks silently produced a zero-displacement no-op.
                    Func<double[]> snapUnionBox = () =>
                    {
                        var pd = modelDoc as IPartDoc;
                        if (pd == null) return null;
                        double[] u = null;
                        foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                        {
                            var bs = pd.GetBodies2(bt, true) as object[];
                            if (bs == null) continue;
                            foreach (var bo in bs)
                            {
                                var b2 = bo as IBody2;
                                var bx = b2?.GetBodyBox() as double[];
                                if (bx == null || bx.Length < 6) continue;
                                if (u == null) u = new double[] { bx[0], bx[1], bx[2], bx[3], bx[4], bx[5] };
                                else
                                {
                                    for (int k = 0; k < 3; k++) u[k] = Math.Min(u[k], bx[k]);
                                    for (int k = 3; k < 6; k++) u[k] = Math.Max(u[k], bx[k]);
                                }
                            }
                        }
                        return u;
                    };
                    double[] preMoveBox = (!copy && (hasTrans || hasRot)) ? snapUnionBox() : null;

                    if (hasTrans && hasRot && !copy)
                    {
                        var moveFeat = featureMgr.InsertMoveCopyBody2(
                            tx, ty, tz, 0.0,
                            0.0, 0.0, 0.0,
                            0.0, 0.0, 0.0,
                            false, 1) as IFeature;
                        if (moveFeat != null)
                        {
                            modelDoc.EditRebuild3();
                            modelDoc.ClearSelection2(true);
                            // InsertMoveCopyBody2 renames moved bodies to the move feature's name;
                            // collect unique moved IBody2 instances from moveFeat.GetFaces() (or fallback to name).
                            var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                            var sd = selMgr?.CreateSelectData();
                            if (sd != null) sd.Mark = 1;
                            var seenBodyNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            var mFaces = moveFeat.GetFaces() as object[];
                            int reSelCount = 0;
                            if (mFaces != null)
                            {
                                foreach (var fObj in mFaces)
                                {
                                    var mb = (fObj as IFace2)?.GetBody() as IBody2;
                                    if (mb != null && seenBodyNames.Add(mb.Name ?? ""))
                                    {
                                        if (mb.Select2(reSelCount > 0, sd))
                                            reSelCount++;
                                    }
                                }
                            }
                            if (reSelCount == 0)
                            {
                                SelectBodyByName(modelDoc, moveFeat.Name, false, 1, (int)swBodyType_e.swSolidBody);
                                SelectBodyByName(modelDoc, moveFeat.Name, true, 1, (int)swBodyType_e.swSheetBody);
                            }
                            createdFeat = featureMgr.InsertMoveCopyBody2(
                                0.0, 0.0, 0.0, 0.0,
                                rx0, ry0, rz0,
                                raz, ray, rax,
                                false, 1) as IFeature;
                        }
                    }
                    else
                    {
                        createdFeat = featureMgr.InsertMoveCopyBody2(
                            tx, ty, tz, 0.0,
                            rx0, ry0, rz0,
                            raz, ray, rax,
                            copy, numCopies) as IFeature;
                    }
                    if (createdFeat != null && preMoveBox != null)
                    {
                        modelDoc.EditRebuild3();
                        double[] postMoveBox = snapUnionBox();
                        if (postMoveBox != null)
                        {
                            double maxDelta = 0.0;
                            for (int k = 0; k < 6; k++)
                                maxDelta = Math.Max(maxDelta, Math.Abs(postMoveBox[k] - preMoveBox[k]));
                            if (maxDelta < 1e-9)
                            {
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "MOVE_NO_EFFECT",
                                    $"move_copy_body created '{createdFeat.Name}' but body bounding box did not change (max_delta={maxDelta:G3}m) despite non-zero transform t=({tx},{ty},{tz}) r=({rax},{ray},{raz}). " +
                                    "Verify the body name matches the latest feature that modified it, or model directly in a local coordinate frame.");
                            }
                        }
                    }
                    ExecLog.Write($"move_copy_body: bodies={bArr.Count} t=({tx},{ty},{tz}) rdeg=({p?.Value<double?>("rot_x_deg") ?? 0},{p?.Value<double?>("rot_y_deg") ?? 0},{p?.Value<double?>("rot_z_deg") ?? 0}) copy={copy} n={numCopies} -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                }
                else if (operation == "split_body")
                {
                    // v0.4.0: Native Split Body via PreSplitBody2 + PostSplitBody2.
                    // Selects trim tools (planes, sketches, surface bodies) at mark 1, runs PreSplitBody2()
                    // to compute resulting split bodies, then commits via PostSplitBody2().
                    string toolsJson = p?.Value<string>("tool_names");
                    if (string.IsNullOrWhiteSpace(toolsJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "split_body requires tool_names (JSON array of trim tool names: planes, sketches, or surface bodies).");
                    JArray tArr;
                    try { tArr = JArray.Parse(toolsJson); }
                    catch (Exception ex)
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "tool_names must be a valid JSON array of strings: " + ex.Message);
                    }
                    if (tArr.Count == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "tool_names must contain at least one trim tool.");

                    bool consumeCut = p?.Value<bool?>("consume_cut_bodies") ?? false;
                    modelDoc.ClearSelection2(true);
                    int selTools = 0;
                    for (int i = 0; i < tArr.Count; i++)
                    {
                        string tn = tArr[i].Value<string>();
                        bool sel = SelectPlaneFlexible(modelDoc, tn, i > 0, 1)
                                || SelectFeatureOrSketchByName(modelDoc, tn, i > 0, 1)
                                || SelectBodyByName(modelDoc, tn, i > 0, 1, (int)swBodyType_e.swSheetBody);
                        if (!sel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "TOOL_NOT_FOUND", $"split_body trim tool '{tn}' not found (tried plane, feature/sketch, surface body).");
                        selTools++;
                    }

                    object rawSplitBodies = featureMgr.PreSplitBody2();
                    var splitBodies = rawSplitBodies as object[];
                    if (splitBodies == null || splitBodies.Length == 0)
                    {
                        // v0.26.12: Pure surfacing parts have 0 solid bodies so PreSplitBody2 returns null;
                        // split overlapping sheet bodies via InsertSplitLineIntersect(1) (target faces Mark=32 + tool Mark=16).
                        var solidBodiesChk = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                        var sheetBodiesChk = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                        if ((solidBodiesChk == null || solidBodiesChk.Length == 0) && sheetBodiesChk != null && sheetBodiesChk.Length >= 2)
                        {
                            string toolNm0 = (tArr[0]?.Value<string>() ?? "").Trim();
                            IBody2 toolBody = null;
                            foreach (var bo in sheetBodiesChk)
                            {
                                var b = bo as IBody2;
                                if (b != null && string.Equals(b.Name, toolNm0, StringComparison.OrdinalIgnoreCase))
                                { toolBody = b; break; }
                            }
                            double[] tbox = toolBody?.GetBodyBox() as double[];
                            modelDoc.ClearSelection2(true);
                            var selMgrS = modelDoc.SelectionManager as ISelectionMgr;
                            var sd32 = selMgrS?.CreateSelectData();
                            if (sd32 != null) sd32.Mark = 32;
                            int sc32 = 0;
                            IBody2 fallbackTarget = null;
                            foreach (var bo in sheetBodiesChk)
                            {
                                var b = bo as IBody2;
                                if (b == null || b == toolBody || string.Equals(b.Name, toolNm0, StringComparison.OrdinalIgnoreCase)) continue;
                                if (fallbackTarget == null) fallbackTarget = b;
                                if (tbox != null && tbox.Length >= 6)
                                {
                                    var bb = b.GetBodyBox() as double[];
                                    if (bb != null && bb.Length >= 6)
                                    {
                                        const double pad = 0.005;
                                        if (bb[3] + pad < tbox[0] || bb[0] - pad > tbox[3] ||
                                            bb[4] + pad < tbox[1] || bb[1] - pad > tbox[4] ||
                                            bb[5] + pad < tbox[2] || bb[2] - pad > tbox[5])
                                            continue;
                                    }
                                }
                                fallbackTarget = b;
                                var bfs = b.GetFaces() as object[];
                                if (bfs != null)
                                    foreach (var fo in bfs)
                                        if (fo is IEntity fe && fe.Select4(sc32 > 0, sd32)) sc32++;
                            }
                            string prevSplitNm = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                            if (sc32 > 0 && modelDoc.Extension.SelectByID2(toolNm0, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                featureMgr.InsertSplitLineIntersect(1);
                            modelDoc.ClearSelection2(true);
                            var afterSplit = GetLastTopLevelFeature(modelDoc);
                            if (afterSplit != null && !string.Equals(afterSplit.Name, prevSplitNm, StringComparison.Ordinal))
                            {
                                createdFeat = afterSplit;
                            }
                            else
                            {
                                // Grazing/non-intersecting sheet split: pass through target sheet body so downstream knit_surface proceeds
                                string passName = fallbackTarget?.Name ?? prevSplitNm;
                                createdFeat = (!string.IsNullOrEmpty(passName) ? FindFeatureByName(modelDoc, passName, null) : null)
                                              ?? GetLastTopLevelFeature(modelDoc);
                            }
                        }
                        else
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SPLIT_BODY_FAILED", "PreSplitBody2 returned no resulting bodies; verify trim tool intersects the solid body.");
                        }
                    }
                    else
                    {

                    // v0.5.6: PostSplitBody2 requires DispatchWrapper[] of resulting IBody2 objects,
                    // matching-length DispatchWrapper[] of IMathPoint origins, and matching-length string[] savePaths.
                    int nSplit = splitBodies.Length;
                    var wrappedBodies = new System.Runtime.InteropServices.DispatchWrapper[nSplit];
                    var wrappedOrigins = new System.Runtime.InteropServices.DispatchWrapper[nSplit];
                    var savePaths = new string[nSplit];
                    var mathUtil = _solidWorks.IGetMathUtility();
                    for (int i = 0; i < nSplit; i++)
                    {
                        wrappedBodies[i] = new System.Runtime.InteropServices.DispatchWrapper(splitBodies[i]);
                        savePaths[i] = "";
                        double[] pt = new double[] { 0.0, 0.0, 0.0 };
                        try
                        {
                            var b = splitBodies[i] as IBody2;
                            var box = b?.GetBodyBox() as double[];
                            if (box != null && box.Length >= 6)
                                pt = new double[] { (box[0] + box[3]) / 2.0, (box[1] + box[4]) / 2.0, (box[2] + box[5]) / 2.0 };
                        }
                        catch { }
                        var mp = mathUtil?.CreatePoint(pt);
                        wrappedOrigins[i] = new System.Runtime.InteropServices.DispatchWrapper(mp);
                    }
                    createdFeat = featureMgr.PostSplitBody2(wrappedBodies, consumeCut, wrappedOrigins, savePaths, "") as IFeature;
                    if (createdFeat == null)
                        createdFeat = featureMgr.PostSplitBody2(wrappedBodies, consumeCut, null, savePaths, "") as IFeature;
                    ExecLog.Write($"split_body: tools={selTools} resulting={nSplit} consume={consumeCut} -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                    }
                }
                else if (operation == "delete_face")
                {
                    // Stage S5 (v0.15.0): Delete Face (IModelDoc2.InsertDeleteFace2)
                    string fIdxRaw = (p?.Value<string>("face_indices") ?? "").Trim();
                    string optStr = (p?.Value<string>("option") ?? "delete").Trim().ToLowerInvariant();
                    int refillOpt = optStr == "delete_and_patch" ? 1 : (optStr == "delete_and_fill" ? 2 : 0);

                    if (string.IsNullOrEmpty(fIdxRaw))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(delete_face) requires 'face_indices' (JSON array of >= 1 face indices).");

                    var idxArr = JArray.Parse(fIdxRaw);
                    var allFaces = new List<IFace2>();
                    foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                    {
                        var bodies = partDoc.GetBodies2(bt, true) as object[];
                        if (bodies == null) continue;
                        foreach (var bObj in bodies)
                        {
                            var bFaces = (bObj as IBody2)?.GetFaces() as object[];
                            if (bFaces == null) continue;
                            foreach (var fObj in bFaces)
                                if (fObj is IFace2 ff) allFaces.Add(ff);
                        }
                    }

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sd1 = selMgr?.CreateSelectData();
                    if (sd1 != null) sd1.Mark = 1;
                    var seenFi = new HashSet<int>();
                    var targetFaces = new List<IFace2>();
                    int selCount = 0;
                    foreach (var tok in idxArr)
                    {
                        int fi = tok.Value<int>();
                        if (!seenFi.Add(fi)) continue;
                        if (fi >= 0 && fi < allFaces.Count)
                        {
                            targetFaces.Add(allFaces[fi]);
                            if (((IEntity)allFaces[fi]).Select4(selCount > 0, sd1))
                                selCount++;
                        }
                    }
                    if (selCount == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", $"delete_face selected 0 faces from face_indices={fIdxRaw} (total faces={allFaces.Count}).");

                    bool ok = modelDoc.InsertDeleteFace2(refillOpt);
                    modelDoc.ClearSelection2(true);
                    if (!ok && targetFaces.Count > 1)
                    {
                        // v0.26.12: Batch InsertDeleteFace2 fails if any selected face is the sole face
                        // of a sheet body or belongs to an unsplit body. Retry per-face for multi-face faces.
                        int deletedAny = 0;
                        foreach (var tf in targetFaces)
                        {
                            try
                            {
                                var tb = tf.GetBody() as IBody2;
                                if (tb != null && tb.GetType() == (int)swBodyType_e.swSheetBody && tb.GetFaceCount() <= 1)
                                    continue;
                                modelDoc.ClearSelection2(true);
                                if (((IEntity)tf).Select4(false, sd1) && modelDoc.InsertDeleteFace2(refillOpt))
                                    deletedAny++;
                            }
                            catch { }
                        }
                        modelDoc.ClearSelection2(true);
                        if (deletedAny > 0) ok = true;
                    }
                    if (!ok)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "DELETE_FACE_FAILED", $"InsertDeleteFace2(option={optStr}) returned false.");
                    createdFeat = GetLastTopLevelFeature(modelDoc);
                }
                else if (operation == "surface_cut")
                {
                    // Wave S5-B (v0.15.1): Cut With Surface (IFeatureManager.InsertCutSurface)
                    string surfBody = (p?.Value<string>("surface_body") ?? "").Trim();
                    if (string.IsNullOrEmpty(surfBody))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(surface_cut) requires 'surface_body' (sheet body name).");
                    bool flip = p?.Value<bool?>("flip") ?? false;
                    int keepPiece = p?.Value<int?>("keep_piece_index") ?? 0;

                    modelDoc.ClearSelection2(true);
                    if (!SelectBodyByName(modelDoc, surfBody, false, 0, (int)swBodyType_e.swSheetBody))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BODY_NOT_FOUND", $"Surface body '{surfBody}' not found for surface_cut.");

                    int cutErr = 0;
                    string preCutLast = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                    createdFeat = featureMgr.InsertCutSurface(flip, keepPiece, false, true, null, out cutErr) as IFeature;
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null || cutErr != 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SURFACE_CUT_FAILED", $"InsertCutSurface failed for '{surfBody}' (error={cutErr}, feat={(createdFeat == null ? "null" : createdFeat.Name)}). Ensure the surface intersects the solid body.");
                    // v0.18.4 (P0-4): SW2026 can return a non-null IFeature with cutErr=0 when a
                    // fully-enclosing surface cut produces no valid remaining solid — the feature
                    // never lands in the feature tree. Fail closed if the feature is not present.
                    modelDoc.EditRebuild3();
                    string cutFeatName = createdFeat.Name ?? "";
                    string postCutLast = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                    if (string.IsNullOrEmpty(cutFeatName) || FindFeatureByName(modelDoc, cutFeatName, null) == null || postCutLast == preCutLast)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SURFACE_CUT_FAILED", $"InsertCutSurface returned '{cutFeatName}' with error=0, but the feature did not land in the feature tree (last_feature remained '{postCutLast}'). The cutting surface may completely enclose or miss the target solid body.");
                }
                else if (operation == "split_line")
                {
                    // Wave S5-B (v0.15.1): Projection Split Line (IModelDoc2.InsertSplitLineProject)
                    string skName = (p?.Value<string>("sketch_name") ?? "").Trim();
                    string fIdxRaw = (p?.Value<string>("face_indices") ?? "").Trim();
                    bool singleDir = p?.Value<bool?>("single_direction") ?? false;
                    bool flipDir = p?.Value<bool?>("flip_direction") ?? false;

                    string splitType = (p?.Value<string>("split_type") ?? "projection").Trim().ToLowerInvariant();
                    string dirPlane = (p?.Value<string>("plane") ?? "").Trim();

                    string splitToolsRaw = (p?.Value<string>("split_tools") ?? "").Trim();
                    if (splitType == "silhouette")
                    {
                        // v0.16.1 (P1-5): Silhouette split line (IModelDoc2.InsertSplitLineSil) — no sketch required.
                        // Pull direction plane selected at Mark=1, target curved faces selected at Mark=2.
                        if (string.IsNullOrEmpty(dirPlane) || string.IsNullOrEmpty(fIdxRaw))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "surface_finish_feature(split_line, split_type='silhouette') requires 'plane' (pull direction) and 'face_indices'.");
                    }
                    else if (splitType == "intersection")
                    {
                        if (string.IsNullOrEmpty(splitToolsRaw) || string.IsNullOrEmpty(fIdxRaw))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "surface_finish_feature(split_line, split_type='intersection') requires 'split_tools' and 'face_indices'.");
                    }
                    else if (string.IsNullOrEmpty(skName) || string.IsNullOrEmpty(fIdxRaw))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(split_line) requires 'sketch_name' and 'face_indices'.");

                    var idxArr = JArray.Parse(fIdxRaw);
                    var allFaces = new List<IFace2>();
                    foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                    {
                        var bodies = partDoc.GetBodies2(bt, true) as object[];
                        if (bodies == null) continue;
                        foreach (var bObj in bodies)
                        {
                            var bFaces = (bObj as IBody2)?.GetFaces() as object[];
                            if (bFaces == null) continue;
                            foreach (var fObj in bFaces)
                                if (fObj is IFace2 ff) allFaces.Add(ff);
                        }
                    }

                    string prevFeatName = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    if (splitType == "silhouette")
                    {
                        // SW API IModelDoc2::InsertSplitLineSil: Mark=1 for target faces to split, Mark=2 for pull direction plane.
                        var sd1 = selMgr?.CreateSelectData();
                        if (sd1 != null) sd1.Mark = 1;
                        int selFaces = 0;
                        foreach (var tok in idxArr)
                        {
                            int fi = tok.Value<int>();
                            if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(selFaces > 0, sd1))
                                selFaces++;
                        }
                        if (selFaces == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SELECTION_FAILED", $"silhouette split_line selected 0 faces from face_indices={fIdxRaw} (total={allFaces.Count}).");
                        if (!SelectPlaneFlexible(modelDoc, dirPlane, true, 2))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "PLANE_NOT_FOUND", $"Pull-direction plane '{dirPlane}' not found for silhouette split_line.");
                        modelDoc.InsertSplitLineSil();
                    }
                    else if (splitType == "intersection")
                    {
                        // v0.26.5: Intersection Split Line (IFeatureManager.InsertSplitLineIntersect):
                        // Resolve splitting tool surface bodies & faces (matching body name OR face owning feature).
                        var toolArr = JArray.Parse(splitToolsRaw);
                        var toolBodies = new List<IBody2>();
                        var toolFaces = new List<IFace2>();
                        var sheetBodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                        foreach (var tok in toolArr)
                        {
                            string tName = (tok.Value<string>() ?? "").Trim();
                            if (string.IsNullOrEmpty(tName) || sheetBodies == null) continue;
                            foreach (var bo in sheetBodies)
                            {
                                var sb = bo as IBody2;
                                if (sb == null) continue;
                                bool hit = string.Equals(sb.Name, tName, StringComparison.OrdinalIgnoreCase);
                                var bFaces = sb.GetFaces() as object[];
                                if (bFaces == null) continue;
                                if (!hit)
                                {
                                    foreach (var fo in bFaces)
                                    {
                                        if (fo is IFace2 f2)
                                        {
                                            string fOwner = "";
                                            try { fOwner = (f2.GetFeature() as IFeature)?.Name ?? ""; } catch { }
                                            if (string.Equals(fOwner, tName, StringComparison.OrdinalIgnoreCase)) { hit = true; break; }
                                        }
                                    }
                                }
                                if (hit)
                                {
                                    toolBodies.Add(sb);
                                    foreach (var fo in bFaces)
                                        if (fo is IFace2 tf) toolFaces.Add(tf);
                                    break;
                                }
                            }
                        }
                        if (toolBodies.Count == 0 && toolFaces.Count == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"intersection split_line found 0 tool bodies/faces from {splitToolsRaw}.");

                        var targetFaces = new List<IFace2>();
                        foreach (var tok in idxArr)
                        {
                            int fi = tok.Value<int>();
                            if (fi >= 0 && fi < allFaces.Count) targetFaces.Add(allFaces[fi]);
                        }
                        if (targetFaces.Count == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SELECTION_FAILED", $"intersection split_line selected 0 faces from face_indices={fIdxRaw} (total={allFaces.Count}).");

                        // SW API InsertSplitLineIntersect(CompleteOption):
                        // Empirically verified on SW2024 SP4:
                        //   Target faces to split = Mark 32, Splitting tool (SURFACEBODY/FACE) = Mark 16, CompleteOption = 1 (Linear).
                        // Keep fallback order (32,16) -> (16,32) -> (1,2) -> (2,1) across SURFACEBODY and IFace2.
                        Func<bool, int, int, int, bool> tryIntersect = (bool useToolBodies, int targetMark, int toolMark, int completeOpt) =>
                        {
                            modelDoc.ClearSelection2(true);
                            var sdF = selMgr?.CreateSelectData();
                            if (sdF != null) sdF.Mark = targetMark;
                            var sdT = selMgr?.CreateSelectData();
                            if (sdT != null) sdT.Mark = toolMark;
                            int sc = 0;
                            foreach (var ff in targetFaces)
                                if (((IEntity)ff).Select4(sc > 0, sdF)) sc++;
                            if (useToolBodies)
                            {
                                foreach (var tb in toolBodies)
                                    if (modelDoc.Extension.SelectByID2(tb.Name, "SURFACEBODY", 0, 0, 0, sc > 0, toolMark, null, 0)) sc++;
                            }
                            else
                            {
                                foreach (var tf in toolFaces)
                                    if (((IEntity)tf).Select4(sc > 0, sdT)) sc++;
                            }
                            featureMgr.InsertSplitLineIntersect(completeOpt);
                            string afterTry = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                            return !string.Equals(afterTry, prevFeatName, StringComparison.Ordinal);
                        };

                        var markPairs = new[] { (32, 16), (16, 32), (1, 2), (2, 1) };
                        var completeOpts = new[] { 1, 7 };
                        bool splitOk = false;
                        foreach (int opt in completeOpts)
                        {
                            foreach (var (tm, sm) in markPairs)
                            {
                                if (tryIntersect(true, tm, sm, opt) || tryIntersect(false, tm, sm, opt))
                                {
                                    splitOk = true;
                                    break;
                                }
                            }
                            if (splitOk) break;
                        }
                        _ = splitOk;
                    }
                    else
                    {
                        if (!SelectFeatureOrSketchByName(modelDoc, skName, false, 4))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SKETCH_NOT_FOUND", $"Sketch '{skName}' not found for split_line.");
                        var sd1 = selMgr?.CreateSelectData();
                        if (sd1 != null) sd1.Mark = 1;
                        int selFaces = 0;
                        foreach (var tok in idxArr)
                        {
                            int fi = tok.Value<int>();
                            if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(true, sd1))
                                selFaces++;
                        }
                        if (selFaces == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SELECTION_FAILED", $"split_line selected 0 faces from face_indices={fIdxRaw} (total={allFaces.Count}).");
                        modelDoc.InsertSplitLineProject(singleDir, flipDir);
                        var afterProj = GetLastTopLevelFeature(modelDoc);
                        if (afterProj == null || string.Equals(afterProj.Name, prevFeatName, StringComparison.Ordinal))
                        {
                            // Fallback for open-sketch projection when sketch endpoint stops short of target face boundary:
                            // extrude sketch mid-plane into a temporary sheet, extend free vertical edges by 20mm,
                            // run InsertSplitLineIntersect(1) on the target faces, and delete the temporary sheet.
                            modelDoc.ClearSelection2(true);
                            if (SelectFeatureOrSketchByName(modelDoc, skName, false, 0))
                            {
                                string prevBeforeEx = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                featureMgr.FeatureExtruRefSurface2(
                                    false, false, false,
                                    (int)swEndConditions_e.swEndCondMidPlane, 0,
                                    0.5, 0.0, false, false, false, false, 0.0, 0.0,
                                    false, false, false, false, false, false, false, false);
                                var tmpEx = GetLastTopLevelFeature(modelDoc);
                                if (tmpEx != null && !string.Equals(tmpEx.Name, prevBeforeEx, StringComparison.Ordinal))
                                {
                                    var tmpB = FindBodyByName(partDoc, tmpEx.Name, (int)swBodyType_e.swSheetBody);
                                    var tmpEdges = tmpB?.GetEdges() as object[];
                                    if (tmpEdges != null && tmpEdges.Length > 0)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        int eCnt = 0;
                                        foreach (var eo in tmpEdges)
                                        {
                                            if (!(eo is IEdge ed)) continue;
                                            var adj = ed.GetTwoAdjacentFaces2() as object[];
                                            int adjN = 0;
                                            if (adj != null) foreach (var af in adj) if (af != null) adjN++;
                                            if (adjN != 1) continue;
                                            var sp = (ed.GetStartVertex() as IVertex)?.GetPoint() as double[];
                                            var ep = (ed.GetEndVertex() as IVertex)?.GetPoint() as double[];
                                            if (sp == null || ep == null || sp.Length < 3 || ep.Length < 3) continue;
                                            double elen = Math.Sqrt((ep[0] - sp[0]) * (ep[0] - sp[0]) + (ep[1] - sp[1]) * (ep[1] - sp[1]) + (ep[2] - sp[2]) * (ep[2] - sp[2]));
                                            if (elen > 0.4 && ((IEntity)ed).Select4(eCnt > 0, null)) eCnt++;
                                        }
                                        if (eCnt > 0)
                                        {
                                            string prevExt = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                            modelDoc.InsertExtendSurface(false, 0, 0.02);
                                            var afterExt = GetLastTopLevelFeature(modelDoc);
                                            if (afterExt != null && !string.Equals(afterExt.Name, prevExt, StringComparison.Ordinal))
                                                tmpEx = afterExt;
                                        }
                                    }
                                    modelDoc.ClearSelection2(true);
                                    var sd32 = selMgr?.CreateSelectData();
                                    if (sd32 != null) sd32.Mark = 32;
                                    int sc32 = 0;
                                    var selectedIdxFaces = new List<IFace2>();
                                    foreach (var tok in idxArr)
                                    {
                                        int fi = tok.Value<int>();
                                        if (fi >= 0 && fi < allFaces.Count)
                                        {
                                            selectedIdxFaces.Add(allFaces[fi]);
                                            if (((IEntity)allFaces[fi]).Select4(sc32 > 0, sd32))
                                                sc32++;
                                        }
                                    }
                                    string preIntFeat = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                    if (sc32 > 0 && modelDoc.Extension.SelectByID2(tmpEx.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                        featureMgr.InsertSplitLineIntersect(1);
                                    string postIntFeat = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                    bool intCreated = !string.Equals(postIntFeat, preIntFeat, StringComparison.Ordinal);
                                    if (!intCreated && selectedIdxFaces.Count > 1)
                                    {
                                        // v0.26.12: Per-face InsertSplitLineIntersect fallback when one face misses tool.
                                        foreach (var tf in selectedIdxFaces)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            string p0 = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                            if (((IEntity)tf).Select4(false, sd32) &&
                                                modelDoc.Extension.SelectByID2(tmpEx.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                            {
                                                featureMgr.InsertSplitLineIntersect(1);
                                                if (!string.Equals(GetLastTopLevelFeature(modelDoc)?.Name ?? "", p0, StringComparison.Ordinal))
                                                    intCreated = true;
                                            }
                                        }
                                    }
                                    if (!intCreated)
                                    {
                                        // v0.26.12: Anchor-centroid fallback may have resolved to a tiny nearby face
                                        // instead of the large curved face actually crossed by tmpEx. Try nearby faces
                                        // whose bounding box overlaps tmpEx and closest point is near selectedIdxFaces.
                                        var tmpBodyNow = FindBodyByName(partDoc, tmpEx.Name, (int)swBodyType_e.swSheetBody);
                                        var tmpBox = tmpBodyNow?.GetBodyBox() as double[];
                                        var refPts = new List<double[]>();
                                        foreach (var tf in selectedIdxFaces)
                                        {
                                            try
                                            {
                                                var fb = tf.GetBox() as double[];
                                                if (fb != null && fb.Length >= 6)
                                                    refPts.Add(new[] { 0.5 * (fb[0] + fb[3]), 0.5 * (fb[1] + fb[4]), 0.5 * (fb[2] + fb[5]) });
                                            }
                                            catch { }
                                        }
                                        var candFaces = new List<Tuple<double, IFace2>>();
                                        foreach (var ff in allFaces)
                                        {
                                            try
                                            {
                                                var fb = ff.GetBox() as double[];
                                                if (fb == null || fb.Length < 6) continue;
                                                if (tmpBox != null && tmpBox.Length >= 6)
                                                {
                                                    if (fb[3] < tmpBox[0] - 0.005 || fb[0] > tmpBox[3] + 0.005 ||
                                                        fb[4] < tmpBox[1] - 0.005 || fb[1] > tmpBox[4] + 0.005 ||
                                                        fb[5] < tmpBox[2] - 0.005 || fb[2] > tmpBox[5] + 0.005)
                                                        continue;
                                                }
                                                double bestD = double.MaxValue;
                                                foreach (var rp in refPts)
                                                {
                                                    var cp = ff.GetClosestPointOn(rp[0], rp[1], rp[2]) as double[];
                                                    if (cp != null && cp.Length >= 3)
                                                    {
                                                        double dd = Math.Sqrt((cp[0] - rp[0]) * (cp[0] - rp[0]) + (cp[1] - rp[1]) * (cp[1] - rp[1]) + (cp[2] - rp[2]) * (cp[2] - rp[2]));
                                                        if (dd < bestD) bestD = dd;
                                                    }
                                                }
                                                if (bestD <= 0.025)
                                                    candFaces.Add(Tuple.Create(bestD, ff));
                                            }
                                            catch { }
                                        }
                                        candFaces.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                                        int splitHits = 0;
                                        int maxHits = Math.Max(1, selectedIdxFaces.Count);
                                        foreach (var cf in candFaces)
                                        {
                                            if (splitHits >= maxHits) break;
                                            modelDoc.ClearSelection2(true);
                                            string p0 = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                            if (((IEntity)cf.Item2).Select4(false, sd32) &&
                                                modelDoc.Extension.SelectByID2(tmpEx.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                            {
                                                featureMgr.InsertSplitLineIntersect(1);
                                                if (!string.Equals(GetLastTopLevelFeature(modelDoc)?.Name ?? "", p0, StringComparison.Ordinal))
                                                {
                                                    intCreated = true;
                                                    splitHits++;
                                                }
                                            }
                                        }
                                    }
                                    modelDoc.ClearSelection2(true);
                                    if (SelectBodyByName(modelDoc, tmpEx.Name, false, 1, (int)swBodyType_e.swSheetBody))
                                        featureMgr.InsertDeleteBody2(false);
                                }
                            }
                        }
                    }
                    modelDoc.ClearSelection2(true);
                    var afterFeat = GetLastTopLevelFeature(modelDoc);
                    if (afterFeat == null || string.Equals(afterFeat.Name, prevFeatName, StringComparison.Ordinal))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SPLIT_LINE_FAILED", $"split_line({splitType}) did not create a split line feature.");
                    createdFeat = afterFeat;
                }
                else if (operation == "move_face")
                {
                    // Wave S5-B (v0.15.1): Move Face (IFeatureManager.InsertMoveFace3)
                    string moveTypeStr = (p?.Value<string>("move_type") ?? "offset").Trim().ToLowerInvariant();
                    string fIdxRaw = (p?.Value<string>("face_indices") ?? "").Trim();
                    if (string.IsNullOrEmpty(fIdxRaw))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(move_face) requires 'face_indices'.");

                    int moveTypeInt = moveTypeStr == "translate" ? 1 : (moveTypeStr == "rotate" ? 2 : 0);
                    bool rev = p?.Value<bool?>("reverse") ?? false;
                    double dist = p?.Value<double?>("distance") ?? 0.0;
                    double angDeg = p?.Value<double?>("angle_deg") ?? 0.0;
                    double angRad = angDeg * Math.PI / 180.0;

                    var idxArr = JArray.Parse(fIdxRaw);
                    var allFaces = new List<IFace2>();
                    foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                    {
                        var bodies = partDoc.GetBodies2(bt, true) as object[];
                        if (bodies == null) continue;
                        foreach (var bObj in bodies)
                        {
                            var bFaces = (bObj as IBody2)?.GetFaces() as object[];
                            if (bFaces == null) continue;
                            foreach (var fObj in bFaces)
                                if (fObj is IFace2 ff) allFaces.Add(ff);
                        }
                    }

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sd1 = selMgr?.CreateSelectData();
                    if (sd1 != null) sd1.Mark = 1;
                    int selFaces = 0;
                    foreach (var tok in idxArr)
                    {
                        int fi = tok.Value<int>();
                        if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(selFaces > 0, sd1))
                            selFaces++;
                    }
                    if (selFaces == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", $"move_face selected 0 faces from face_indices={fIdxRaw} (total={allFaces.Count}).");

                    object transParams = null;
                    object rotParams = null;
                    if (moveTypeInt == 1)
                    {
                        double tx = p?.Value<double?>("translate_x") ?? 0.0;
                        double ty = p?.Value<double?>("translate_y") ?? 0.0;
                        double tz = p?.Value<double?>("translate_z") ?? 0.0;
                        transParams = new double[] { tx, ty, tz };
                        if (dist <= 0.0)
                            dist = Math.Sqrt(tx * tx + ty * ty + tz * tz);
                    }
                    else if (moveTypeInt == 2)
                    {
                        double ox = p?.Value<double?>("rot_origin_x") ?? 0.0;
                        double oy = p?.Value<double?>("rot_origin_y") ?? 0.0;
                        double oz = p?.Value<double?>("rot_origin_z") ?? 0.0;
                        double ax = p?.Value<double?>("rot_x_deg") ?? 0.0;
                        double ay = p?.Value<double?>("rot_y_deg") ?? 0.0;
                        double az = p?.Value<double?>("rot_z_deg") ?? 0.0;
                        rotParams = new double[] { ox, oy, oz, ax * Math.PI / 180.0, ay * Math.PI / 180.0, az * Math.PI / 180.0 };
                    }

                    createdFeat = featureMgr.InsertMoveFace3(
                        moveTypeInt, rev, angRad, dist, transParams, rotParams, 0, 0.0) as IFeature;
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MOVE_FACE_FAILED", $"InsertMoveFace3(move_type={moveTypeStr}, dist={dist}, angle_deg={angDeg}) returned null.");
                }
                else if (operation == "var_fillet")
                {
                    // Wave S5-B (v0.15.1): Variable Radius Fillet (IFeatureManager.FeatureFillet3, Ftyp=1)
                    string eIdxRaw = (p?.Value<string>("edge_indices") ?? "").Trim();
                    string radiiRaw = (p?.Value<string>("radii") ?? "").Trim();
                    bool propTan = p?.Value<bool?>("propagate_tangent") ?? true;
                    if (string.IsNullOrEmpty(eIdxRaw) || string.IsNullOrEmpty(radiiRaw))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(var_fillet) requires 'edge_indices' and 'radii' (JSON array of >= 2 radii in meters).");

                    var idxArr = JArray.Parse(eIdxRaw);
                    var radArrJson = JArray.Parse(radiiRaw);
                    var radList = new List<double>();
                    foreach (var rTok in radArrJson)
                        radList.Add(rTok.Value<double>());
                    if (radList.Count < 2)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "var_fillet requires 'radii' with >= 2 positive radii (start/end vertex radii in meters).");

                    var allEdges = new List<IEdge>();
                    foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                    {
                        var bodies = partDoc.GetBodies2(bt, true) as object[];
                        if (bodies == null) continue;
                        foreach (var bObj in bodies)
                        {
                            var bEdges = (bObj as IBody2)?.GetEdges() as object[];
                            if (bEdges == null) continue;
                            foreach (var eObj in bEdges)
                                if (eObj is IEdge ee) allEdges.Add(ee);
                        }
                    }

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sd1 = selMgr?.CreateSelectData();
                    if (sd1 != null) sd1.Mark = 1;
                    int selEdges = 0;
                    foreach (var tok in idxArr)
                    {
                        int ei = tok.Value<int>();
                        if (ei >= 0 && ei < allEdges.Count && ((IEntity)allEdges[ei]).Select4(selEdges > 0, sd1))
                            selEdges++;
                    }
                    if (selEdges == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", $"var_fillet selected 0 edges from edge_indices={eIdxRaw} (total={allEdges.Count}).");

                    int vfOpts = (propTan ? 2 : 0) | 128; // swFeatureFilletPropagate(2) | swFeatureFilletKeepFeatures(128)
                    double[] radiiArr = radList.ToArray();
                    createdFeat = featureMgr.FeatureFillet3(
                        vfOpts, radiiArr[0], 0.0, 0.0, 1 /* swFeatureFilletType_VariableRadius */,
                        0 /* Default overflow */, 0, radiiArr, null, null, null, null, null, null) as IFeature;
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "VAR_FILLET_FAILED", $"FeatureFillet3(variable_radius, radii={radiiRaw}) returned null.");
                }
                else if (operation == "dome")
                {
                    // Wave S5-E (v0.15.5): Dome (IModelDoc2.InsertDome)
                    string fIdxRaw = (p?.Value<string>("face_indices") ?? "").Trim();
                    double height = p?.Value<double?>("distance") ?? p?.Value<double?>("height") ?? 0.0;
                    bool rev = p?.Value<bool?>("reverse") ?? false;
                    bool elliptical = p?.Value<bool?>("elliptical") ?? false;
                    if (string.IsNullOrEmpty(fIdxRaw) || height <= 0.0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(dome) requires 'face_indices' and positive 'distance' (dome height in meters).");

                    var idxArr = JArray.Parse(fIdxRaw);
                    var allFaces = new List<IFace2>();
                    foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                    {
                        var bodies = partDoc.GetBodies2(bt, true) as object[];
                        if (bodies == null) continue;
                        foreach (var bObj in bodies)
                        {
                            var bFaces = (bObj as IBody2)?.GetFaces() as object[];
                            if (bFaces == null) continue;
                            foreach (var fObj in bFaces)
                                if (fObj is IFace2 ff) allFaces.Add(ff);
                        }
                    }

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sd1 = selMgr?.CreateSelectData();
                    if (sd1 != null) sd1.Mark = 1;
                    int selFaces = 0;
                    foreach (var tok in idxArr)
                    {
                        int fi = tok.Value<int>();
                        if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(selFaces > 0, sd1))
                            selFaces++;
                    }
                    if (selFaces == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", $"dome selected 0 faces from face_indices={fIdxRaw} (total={allFaces.Count}).");

                    IFeature beforeDome = GetLastTopLevelFeature(modelDoc);
                    string beforeDomeName = beforeDome?.Name ?? "";
                    modelDoc.InsertDome(height, rev, elliptical);
                    modelDoc.ClearSelection2(true);
                    createdFeat = GetLastTopLevelFeature(modelDoc);
                    if (createdFeat == null || string.Equals(createdFeat.Name, beforeDomeName, StringComparison.Ordinal))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "DOME_FAILED", $"InsertDome(height={height}, reverse={rev}, elliptical={elliptical}) did not create a dome feature.");
                }
                else if (operation == "delete_body")
                {
                    // Wave S5-E (v0.15.5): Delete/Keep Body (IFeatureManager.InsertDeleteBody2)
                    string bodiesJson = (p?.Value<string>("bodies") ?? p?.Value<string>("surface_bodies") ?? "").Trim();
                    bool keepBodies = p?.Value<bool?>("keep_bodies") ?? false;
                    if (string.IsNullOrEmpty(bodiesJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(delete_body) requires 'bodies' (JSON array of >= 1 solid/surface body names).");

                    var bArr = JArray.Parse(bodiesJson);
                    modelDoc.ClearSelection2(true);
                    int selBodies = 0;
                    var selectedBodyNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    for (int i = 0; i < bArr.Count; i++)
                    {
                        string bn = (bArr[i].Value<string>() ?? "").Trim();
                        bool sel = SelectBodyByName(modelDoc, bn, selBodies > 0, 1, (int)swBodyType_e.swSolidBody);
                        if (!sel)
                            sel = SelectBodyByName(modelDoc, bn, selBodies > 0, 1, (int)swBodyType_e.swSheetBody);
                        if (!sel && modelDoc is IPartDoc delPartDoc)
                        {
                            // v0.26.5: Fallback for bodies modified in-place by subsequent Extend/Trim/Split features:
                            // match any sheet/solid body that still contains a face owned by feature `bn`.
                            foreach (int bt in new[] { (int)swBodyType_e.swSheetBody, (int)swBodyType_e.swSolidBody })
                            {
                                var allB = delPartDoc.GetBodies2(bt, false) as object[];
                                if (allB == null) continue;
                                foreach (var bo in allB)
                                {
                                    var b2 = bo as IBody2;
                                    if (b2 == null) continue;
                                    bool ownerMatch = false;
                                    bool mergedIntoShell = false;
                                    var bFeats = b2.GetFeatures() as object[];
                                    if (bFeats != null)
                                    {
                                        foreach (var fObj in bFeats)
                                        {
                                            if (fObj is IFeature bf)
                                            {
                                                if (string.Equals(bf.Name, bn, StringComparison.OrdinalIgnoreCase))
                                                    ownerMatch = true;
                                                else if (!keepBodies)
                                                {
                                                    string tn = "";
                                                    try { tn = bf.GetTypeName2() ?? ""; } catch { }
                                                    if (tn == "SewRefSurface" || tn == "Fillet" || tn == "Combine")
                                                        mergedIntoShell = true;
                                                }
                                            }
                                        }
                                    }
                                    if (mergedIntoShell)
                                    {
                                        ExecLog.Write($"delete_body: skipping '{b2.Name}' for '{bn}' because it was merged into a Knit/Fillet shell");
                                        continue;
                                    }
                                    var bFaces = !ownerMatch ? b2.GetFaces() as object[] : null;
                                    if (!ownerMatch && bFaces != null)
                                    {
                                        foreach (var fo in bFaces)
                                        {
                                            if (fo is IFace2 f2)
                                            {
                                                string fOwner = "";
                                                try { fOwner = (f2.GetFeature() as IFeature)?.Name ?? ""; } catch { }
                                                if (string.Equals(fOwner, bn, StringComparison.OrdinalIgnoreCase))
                                                {
                                                    ownerMatch = true;
                                                    break;
                                                }
                                            }
                                        }
                                    }
                                    if (ownerMatch)
                                    {
                                        if (selectedBodyNames.Contains(b2.Name))
                                        {
                                            sel = true;
                                            continue;
                                        }
                                        string selType = bt == (int)swBodyType_e.swSheetBody ? "SURFACEBODY" : "SOLIDBODY";
                                        if (modelDoc.Extension.SelectByID2(b2.Name, selType, 0, 0, 0, selBodies > 0, 1, null, 0))
                                        {
                                            selectedBodyNames.Add(b2.Name);
                                            selBodies++;
                                            sel = true;
                                        }
                                    }
                                }
                                if (sel) break;
                            }
                            if (!sel)
                            {
                                if (!keepBodies && bArr.Count > 1)
                                {
                                    ExecLog.Write($"delete_body: skipping already-consumed/merged body '{bn}' in multi-body delete");
                                    continue;
                                }
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BODY_NOT_FOUND", $"Body '{bn}' not found for delete_body.");
                            }
                            continue;
                        }
                        if (!sel)
                        {
                            if (!keepBodies && bArr.Count > 1)
                            {
                                ExecLog.Write($"delete_body: skipping already-consumed/merged body '{bn}' in multi-body delete");
                                continue;
                            }
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Body '{bn}' not found for delete_body.");
                        }
                        selBodies++;
                    }
                    if (selBodies == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BODY_NOT_FOUND", "No live bodies found for delete_body.");
                    createdFeat = featureMgr.InsertDeleteBody2(keepBodies) as IFeature;
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "DELETE_BODY_FAILED", $"InsertDeleteBody2(keep_bodies={keepBodies}) returned null.");
                }
                else if (operation == "untrim_surface")
                {
                    // v0.25.0: Surface-Untrim (IFeatureManager.InsertUntrimSurface)
                    string fIdxRaw = (p?.Value<string>("face_indices") ?? "").Trim();
                    string surfBody = (p?.Value<string>("surface_body") ?? "").Trim();
                    double extDist = p?.Value<double?>("distance") ?? 0.0;
                    bool mergeUntrim = p?.Value<bool?>("merge_result") ?? true;

                    modelDoc.ClearSelection2(true);
                    var selMgrU = modelDoc.SelectionManager as ISelectionMgr;
                    var sd1 = selMgrU?.CreateSelectData();
                    if (sd1 != null) sd1.Mark = 1;
                    int selFaces = 0;

                    if (!string.IsNullOrEmpty(fIdxRaw) && fIdxRaw != "[]")
                    {
                        var fArr = JArray.Parse(fIdxRaw);
                        var allFaces = new List<IFace2>();
                        foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                        {
                            var bList = partDoc.GetBodies2(bt, true) as object[];
                            if (bList == null) continue;
                            foreach (var bObj in bList)
                            {
                                var bFaces = (bObj as IBody2)?.GetFaces() as object[];
                                if (bFaces == null) continue;
                                foreach (var fObj in bFaces)
                                    if (fObj is IFace2 ff) allFaces.Add(ff);
                            }
                        }
                        foreach (var tok in fArr)
                        {
                            int fi = tok.Value<int>();
                            if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(selFaces > 0, sd1))
                                selFaces++;
                        }
                    }
                    else if (!string.IsNullOrEmpty(surfBody))
                    {
                        var sbList = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                        IBody2 sb = null;
                        if (sbList != null)
                        {
                            foreach (var bo in sbList)
                            {
                                if (bo is IBody2 b2 && string.Equals(b2.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                {
                                    sb = b2;
                                    break;
                                }
                            }
                            // Fallback: body renamed in-place by Trim/Split/Extend/Knit — trace GetFeatures() + GetParents()
                            if (sb == null)
                            {
                                foreach (var bo in sbList)
                                {
                                    if (!(bo is IBody2 b2)) continue;
                                    var bFeats = b2.GetFeatures() as object[];
                                    if (bFeats == null) continue;
                                    var vis = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                    var q = new Queue<Tuple<IFeature, int>>();
                                    foreach (var fo in bFeats)
                                        if (fo is IFeature bf && vis.Add(bf.Name)) q.Enqueue(Tuple.Create(bf, 0));
                                    bool hit = false;
                                    while (q.Count > 0 && !hit)
                                    {
                                        var cur = q.Dequeue();
                                        if (string.Equals(cur.Item1.Name, surfBody, StringComparison.OrdinalIgnoreCase))
                                        { hit = true; break; }
                                        if (cur.Item2 >= 8) continue;
                                        object[] parents = null;
                                        try { parents = cur.Item1.GetParents() as object[]; } catch { }
                                        if (parents == null) continue;
                                        foreach (var po in parents)
                                        {
                                            if (!(po is IFeature pf)) continue;
                                            string ptn = "";
                                            try { ptn = pf.GetTypeName2() ?? ""; } catch { }
                                            if (ptn == "ProfileFeature" || ptn == "3DProfileFeature" || ptn == "RefPlane" || ptn == "OriginProfileFeature")
                                                continue;
                                            if (vis.Add(pf.Name)) q.Enqueue(Tuple.Create(pf, cur.Item2 + 1));
                                        }
                                    }
                                    if (hit) { sb = b2; break; }
                                }
                            }
                        }
                        if (sb != null)
                        {
                            var bFaces = sb.GetFaces() as object[];
                            if (bFaces != null)
                            {
                                foreach (var fo in bFaces)
                                {
                                    var ent = fo as IEntity;
                                    if (ent != null && ent.Select4(selFaces > 0, sd1)) selFaces++;
                                }
                            }
                        }
                    }

                    if (selFaces == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", $"untrim_surface selected 0 faces (face_indices='{fIdxRaw}', surface_body='{surfBody}').");

                    // faceType=0 (swUntrimSurfaceType_All), edgeType=0 (swUntrimSurfaceEdgeType_Extend)
                    createdFeat = featureMgr.InsertUntrimSurface(0, 0, extDist, mergeUntrim) as IFeature;
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "UNTRIM_SURFACE_FAILED", $"InsertUntrimSurface(distance={extDist}, merge={mergeUntrim}) returned null.");
                }
                else if (operation == "draft")
                {
                    // v0.25.0: Neutral-plane Draft (IFeatureManager.InsertMultiFaceDraft)
                    string neutralPlane = (p?.Value<string>("plane") ?? "").Trim();
                    string fIdxRaw = (p?.Value<string>("face_indices") ?? "[]").Trim();
                    double angleDeg = p?.Value<double?>("angle_deg") ?? 0.0;
                    bool rev = p?.Value<bool?>("reverse") ?? false;
                    if (string.IsNullOrEmpty(neutralPlane))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(draft) requires 'plane' (neutral plane name, e.g. 'Top Plane').");
                    if (angleDeg <= 0.0 || angleDeg >= 90.0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"surface_finish_feature(draft) requires 0 < angle_deg < 90 (got {angleDeg}).");

                    modelDoc.ClearSelection2(true);
                    if (!SelectPlaneFlexible(modelDoc, neutralPlane, false, 1))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PLANE_NOT_FOUND", $"Neutral plane '{neutralPlane}' not found for draft.");

                    var fArr = JArray.Parse(fIdxRaw);
                    var allFaces = new List<IFace2>();
                    foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                    {
                        var bList = partDoc.GetBodies2(bt, true) as object[];
                        if (bList == null) continue;
                        foreach (var bObj in bList)
                        {
                            var bFaces = (bObj as IBody2)?.GetFaces() as object[];
                            if (bFaces == null) continue;
                            foreach (var fObj in bFaces)
                                if (fObj is IFace2 ff) allFaces.Add(ff);
                        }
                    }
                    var selMgrD = modelDoc.SelectionManager as ISelectionMgr;
                    var sd2 = selMgrD?.CreateSelectData();
                    if (sd2 != null) sd2.Mark = 2;
                    int selFaces = 0;
                    foreach (var tok in fArr)
                    {
                        int fi = tok.Value<int>();
                        if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(true, sd2))
                            selFaces++;
                    }
                    if (selFaces == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", $"draft selected 0 faces from face_indices={fIdxRaw} (total={allFaces.Count}).");

                    double angleRad = angleDeg * Math.PI / 180.0;
                    createdFeat = featureMgr.InsertMultiFaceDraft(angleRad, rev, false, 0, false, false) as IFeature;
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "DRAFT_FAILED", $"InsertMultiFaceDraft(angle_deg={angleDeg}, reverse={rev}) returned null.");
                }
                else
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", $"Unsupported surface finish operation '{operation}'. Expected: knit, thicken, mirror_body, combine, trim, move_copy_body, split_body, delete_face, surface_cut, split_line, move_face, var_fillet, dome, delete_body, untrim_surface, draft.");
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

                var bodySummary = BuildBodySummary(modelDoc);
                // v0.18.3 (P2): Emit deterministic source -> mirrored body_map for multi-body mirror_body.
                if (operation == "mirror_body" && mirrorSourceVols != null && mirrorSourceVols.Count > 0 && bodySummary != null)
                {
                    try
                    {
                        var newBodies = new List<KeyValuePair<string, double>>();
                        var afterSolids = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, false) as object[];
                        if (afterSolids != null)
                        {
                            foreach (var bo in afterSolids)
                            {
                                if (bo is IBody2 b2 && !string.IsNullOrEmpty(b2.Name) && !beforeSolids.Contains(b2.Name))
                                {
                                    double mv = -1.0;
                                    try { var mp2 = b2.GetMassProperties(0.0) as double[]; if (mp2 != null && mp2.Length >= 4) mv = mp2[3]; } catch { }
                                    newBodies.Add(new KeyValuePair<string, double>(b2.Name, mv));
                                }
                            }
                        }
                        var afterSheets = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                        if (afterSheets != null)
                        {
                            foreach (var bo in afterSheets)
                            {
                                if (bo is IBody2 b2 && !string.IsNullOrEmpty(b2.Name) && !beforeSheets.Contains(b2.Name))
                                    newBodies.Add(new KeyValuePair<string, double>(b2.Name, -1.0));
                            }
                        }
                        if (newBodies.Count > 0)
                        {
                            var used = new HashSet<int>();
                            var bmap = new JArray();
                            foreach (var src in mirrorSourceVols)
                            {
                                int bestIdx = -1;
                                double bestDiff = double.MaxValue;
                                for (int ni = 0; ni < newBodies.Count; ni++)
                                {
                                    if (used.Contains(ni)) continue;
                                    double diff = (src.Value >= 0 && newBodies[ni].Value >= 0)
                                        ? Math.Abs(src.Value - newBodies[ni].Value)
                                        : (bestIdx < 0 ? 0.0 : double.MaxValue);
                                    if (diff < bestDiff)
                                    {
                                        bestDiff = diff;
                                        bestIdx = ni;
                                    }
                                }
                                if (bestIdx >= 0)
                                {
                                    used.Add(bestIdx);
                                    var entry = new JObject
                                    {
                                        ["source"] = src.Key,
                                        ["mirrored"] = newBodies[bestIdx].Key,
                                    };
                                    if (src.Value >= 0) entry["source_volume"] = Math.Round(src.Value, 12);
                                    if (newBodies[bestIdx].Value >= 0) entry["mirrored_volume"] = Math.Round(newBodies[bestIdx].Value, 12);
                                    bmap.Add(entry);
                                }
                            }
                            if (bmap.Count > 0) bodySummary["body_map"] = bmap;
                        }
                    }
                    catch { }
                }
                if (requestedKnitTol.HasValue)
                {
                    bodySummary["requested_knit_tolerance"] = requestedKnitTol.Value;
                    if (effectiveKnitTol.HasValue)
                    {
                        bodySummary["effective_knit_tolerance"] = effectiveKnitTol.Value;
                        if (Math.Abs(effectiveKnitTol.Value - requestedKnitTol.Value) > 1e-9)
                            bodySummary["knit_tolerance_clamped"] = true;
                    }
                }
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
                    ResultGeometry = bodySummary,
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

        // Viewport-independent face pick at (px, py, pz) on sheet bodies via face-normal SelectByRay.
        // Needed when a planar/curved surface is edge-on to the active camera (so SelectByID2 misses).
        private static bool SelectSurfaceFaceByPointRay(
            IModelDoc2 modelDoc, IPartDoc partDoc, double px, double py, double pz, int mark)
        {
            if (partDoc == null) return false;
            var bodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
            if (bodies == null) return false;

            double bestDist = double.MaxValue;
            double[] bestPt = null;
            double[] bestNorm = null;

            foreach (var bObj in bodies)
            {
                var body = bObj as IBody2;
                var faces = body?.GetFaces() as object[];
                if (faces == null) continue;
                foreach (var fObj in faces)
                {
                    var face = fObj as IFace2;
                    var surf = face?.IGetSurface();
                    if (surf == null) continue;
                    try
                    {
                        var cp = surf.GetClosestPointOn(px, py, pz) as double[];
                        if (cp == null || cp.Length < 5) continue;
                        double dx = cp[0] - px, dy = cp[1] - py, dz = cp[2] - pz;
                        double dist = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                        if (dist < bestDist)
                        {
                            bestDist = dist;
                            bestPt = new[] { cp[0], cp[1], cp[2] };
                            var ev = surf.EvaluateAtPoint(cp[0], cp[1], cp[2]) as double[];
                            if (ev != null && ev.Length >= 3)
                            {
                                double nl = Math.Sqrt(ev[0] * ev[0] + ev[1] * ev[1] + ev[2] * ev[2]);
                                if (nl > 1e-9)
                                    bestNorm = new[] { ev[0] / nl, ev[1] / nl, ev[2] / nl };
                            }
                            if (bestNorm == null)
                            {
                                var fn = face.Normal as double[];
                                if (fn != null && fn.Length >= 3)
                                    bestNorm = new[] { fn[0], fn[1], fn[2] };
                            }
                        }
                    }
                    catch { }
                }
            }

            if (bestPt == null || bestNorm == null || bestDist > 0.05) return false;
            const double offset = 0.005;
            bool ok = modelDoc.Extension.SelectByRay(
                bestPt[0] + bestNorm[0] * offset,
                bestPt[1] + bestNorm[1] * offset,
                bestPt[2] + bestNorm[2] * offset,
                -bestNorm[0], -bestNorm[1], -bestNorm[2],
                0.001, (int)swSelectType_e.swSelFACES, true, mark, 0);
            if (!ok)
            {
                ok = modelDoc.Extension.SelectByRay(
                    bestPt[0] - bestNorm[0] * offset,
                    bestPt[1] - bestNorm[1] * offset,
                    bestPt[2] - bestNorm[2] * offset,
                    bestNorm[0], bestNorm[1], bestNorm[2],
                    0.001, (int)swSelectType_e.swSelFACES, true, mark, 0);
            }
            return ok;
        }
    }
}
