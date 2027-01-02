using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;
using SolidworksExecution.Infrastructure;
using SolidworksExecution.Models;


namespace SolidworksExecution.Services
{
    // SolidWorksService partial: sketch lifecycle and 2D geometry (create/edit sketch, entities, dimensions, constraints).
    public partial class SolidWorksService
    {

        public ExecutionResponse CreateSketch(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var p = request.Params as JObject;
                string planeName = p != null ? p.Value<string>("plane") : null;
                bool onFace = p?.Value<bool?>("on_face") ?? false;

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                string guardError = CheckReferenceGuard(p, modelDoc);
                if (guardError != null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "REFERENCE_GUARD_REJECTED", guardError, stage: "reference_guard");

                // Auto-exit any active sketch so multi-sketch workflows (sweep needs a path + a profile,
                // loft needs multiple profiles) work without a dedicated exit-sketch tool. Previously this
                // returned SKETCH_ALREADY_ACTIVE; finishing the open sketch before starting a new one is the
                // sensible behaviour and all existing flows call create_sketch with no sketch active anyway.
                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                modelDoc.ClearSelection2(true);
                if (onFace)
                {
                    // Sketch on a model FACE. Two ways to pick the face:
                    //   (a) face_index — the i-th face from analyze_model(faces). ROBUST: reuses the same
                    //       GetBodies2(swSolidBody,true) → GetFaces() enumeration and selects the IFace2
                    //       directly, bypassing the coordinate pick that is ambiguous on a revolve end-cap
                    //       (the flat circular cap's centroid sits on the revolve axis/origin → FACE_NOT_FOUND).
                    //   (b) face_x/y/z — a 3D point lying ON the planar face (interior, not on an edge).
                    // Plane-name selection can't reach model faces, so this is what enables features on
                    // existing geometry (e.g. a recess/hub/keyway on a gear face, or a bore on a shaft end).
                    int? faceIndex = p?.Value<int?>("face_index");
                    if (faceIndex != null)
                    {
                        var partDoc = modelDoc as IPartDoc;
                        var allFaces = new List<IFace2>();
                        object[] bodies = partDoc?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                        if (bodies != null)
                            foreach (var b in bodies)
                            {
                                var body = b as IBody2;
                                if (body == null) continue;
                                object[] fs = body.GetFaces() as object[];
                                if (fs == null) continue;
                                foreach (var f in fs) { var fa = f as IFace2; if (fa != null) allFaces.Add(fa); }
                            }
                        int fi = faceIndex.Value;
                        if (fi < 0 || fi >= allFaces.Count)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FACE_NOT_FOUND",
                                $"Face index {fi} out of range (part has {allFaces.Count} faces). Call analyze_model(faces) for valid indices.");
                        var ent = allFaces[fi] as IEntity;
                        bool faceSel = ent != null && ent.Select4(false, null);
                        if (!faceSel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FACE_NOT_FOUND", $"Failed to select face index {fi}.");
                    }
                    else
                    {
                        double fx = p?.Value<double?>("face_x") ?? 0.0;
                        double fy = p?.Value<double?>("face_y") ?? 0.0;
                        double fz = p?.Value<double?>("face_z") ?? 0.0;
                        bool faceSel = modelDoc.Extension.SelectByID2("", "FACE", fx, fy, fz, false, 0, null, 0);
                        if (!faceSel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FACE_NOT_FOUND",
                                $"No face found at ({fx}, {fy}, {fz}). Provide a point lying ON the target planar face (interior, not on an edge), or use face_index from analyze_model(faces).");
                    }
                }
                else
                {
                    if (string.IsNullOrEmpty(planeName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "plane is required (or set on_face=true with face_x/face_y/face_z).");
                    bool selected = SelectPlaneFlexible(modelDoc, planeName, false, 0);
                    if (!selected)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PLANE_NOT_FOUND", $"Plane '{planeName}' not found");
                }

                if (onFace)
                {
                    try
                    {
                        var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                        int selCount = selMgr?.GetSelectedObjectCount2(-1) ?? -1;
                        ExecLog.Write($"create_sketch on_face: selectedCount={selCount} before InsertSketch");
                    }
                    catch { }
                }

                modelDoc.SketchManager.InsertSketch(true);

                var activeSketch = modelDoc.SketchManager.ActiveSketch;
                if (onFace)
                    ExecLog.Write($"create_sketch on_face: activeSketch={(activeSketch != null)} after InsertSketch");
                if (activeSketch == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_CREATION_FAILED", "Sketch was not created or is not active after InsertSketch. The face may be non-planar, or the selection was lost — try analyze_model(faces) and a different face_index.");

                string activeSketchName = (activeSketch as IFeature)?.Name ?? "Sketch";

                // Echo the NEW sketch's MEASURED plane + frame (same reader analyze uses). The
                // caller (IR compiler) compares this against the original sketch's recorded frame
                // and transforms 2D coordinates — the deterministic fix for the support-normal /
                // in-plane-axis mismatch class (2-1 Sketch5). Best-effort: never fails the create.
                object sketchPlaneEcho = null;
                try { sketchPlaneEcho = ReadSketchPlane(activeSketch); } catch { }

                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = "PART",
                        ActiveSketch = activeSketchName,
                        Features = new List<string>(),
                        Dimensions = new List<string>()
                    },
                    ResultGeometry = sketchPlaneEcho,
                    Error = null
                };

                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message);
            }
        }

        public ExecutionResponse ExitSketch(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);
            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");
            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");
            try
            {
                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                var active = modelDoc.SketchManager.ActiveSketch;
                if (active == null)
                {
                    // Read-only/no-change completion: safe to call at a graph boundary and does not
                    // advance state_version when there was no sketch to close.
                    return new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = _guard.GetCurrentStateVersion(),
                        CadState = new CadState
                        {
                            StateVersion = _guard.GetCurrentStateVersion(),
                            ActiveDocument = modelDoc.GetTitle(),
                            ActiveDocumentPath = modelDoc.GetPathName(),
                            DocumentType = modelDoc is IDrawingDoc ? "DRAWING" : modelDoc is IAssemblyDoc ? "ASSEMBLY" : "PART",
                            ActiveSketch = null,
                            Features = new List<string>(),
                            Dimensions = new List<string>()
                        },
                        Error = null
                    };
                }

                string sketchName = (active as IFeature)?.Name ?? "Sketch";
                modelDoc.SketchManager.InsertSketch(true);
                if (modelDoc.SketchManager.ActiveSketch != null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_EXIT_FAILED", $"Sketch '{sketchName}' is still active after InsertSketch(true).",
                        stage: "exit_sketch");
                if (!modelDoc.EditRebuild3())
                {
                    bool sketchHasHardError = false;
                    try
                    {
                        var skFeatChk = !string.IsNullOrEmpty(sketchName) ? FindFeatureByName(modelDoc, sketchName, null) : null;
                        if (skFeatChk != null)
                        {
                            bool isW = false;
                            int ec = skFeatChk.GetErrorCode2(out isW);
                            sketchHasHardError = (ec != 0 && !isW);
                        }
                    }
                    catch { }
                    if (sketchHasHardError)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_REBUILD_FAILED", $"Sketch '{sketchName}' exited, but the document rebuild returned false.",
                            stage: "rebuild_after_exit");
                    ExecLog.Write($"exit_sketch: EditRebuild3 returned false after exiting '{sketchName}', but sketch itself has no hard error; continuing.");
                }

                int completedStateVersion = _guard.GetCurrentStateVersion() + 1;
                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = completedStateVersion,
                    CadState = new CadState
                    {
                        StateVersion = completedStateVersion,
                        ActiveDocument = modelDoc.GetTitle(),
                        ActiveDocumentPath = modelDoc.GetPathName(),
                        DocumentType = modelDoc is IDrawingDoc ? "DRAWING" : modelDoc is IAssemblyDoc ? "ASSEMBLY" : "PART",
                        ActiveSketch = null,
                        Features = new List<string> { sketchName },
                        Dimensions = new List<string>()
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message, stage: "exit_sketch", hresult: ex.HResult);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message, stage: "exit_sketch");
            }
        }

        // The single-entity CREATE core shared by add_sketch_entity and add_sketch_entities (Batch-3):
        // one switch, never forked. Creates ONE entity record (entity_type + its params, incl. the
        // per-record construction flag) in the ACTIVE sketch. Returns null on success (createdSeg /
        // createdSegs populated) or "CODE|message" on failure — the caller maps it into its own
        // response shape. The caller owns the AddToDB bracket (ADR-042) and the guard preamble.
        private string CreateSketchEntityCore(IModelDoc2 modelDoc, JObject p, string entityType,
            string sketchName, out ISketchSegment createdSeg, out object[] createdSegs)
        {
            createdSeg = null;
            createdSegs = null;
            bool created = false;
            switch (entityType.ToLowerInvariant())
            {
                case "rectangle":
                {
                    double? x1 = p?.Value<double?>("x1");
                    double? y1 = p?.Value<double?>("y1");
                    double? x2 = p?.Value<double?>("x2");
                    double? y2 = p?.Value<double?>("y2");
                    if (x1 == null || y1 == null || x2 == null || y2 == null)
                        return "MISSING_PARAMETER|rectangle requires x1, y1, x2, y2.";
                    var segs = modelDoc.SketchManager.CreateCornerRectangle(
                        x1.Value, y1.Value, 0, x2.Value, y2.Value, 0) as object[];
                    createdSegs = segs;
                    created = segs != null && segs.Length > 0;
                    break;
                }
                case "circle":
                {
                    double? cx = p?.Value<double?>("cx");
                    double? cy = p?.Value<double?>("cy");
                    double? radius = p?.Value<double?>("radius");
                    if (cx == null || cy == null || radius == null)
                        return "MISSING_PARAMETER|circle requires cx, cy, radius.";
                    var arc = modelDoc.SketchManager.CreateCircleByRadius(cx.Value, cy.Value, 0, radius.Value);
                    createdSeg = arc as ISketchSegment;
                    created = arc != null;
                    break;
                }
                case "line":
                {
                    double? x1 = p?.Value<double?>("x1");
                    double? y1 = p?.Value<double?>("y1");
                    double? x2 = p?.Value<double?>("x2");
                    double? y2 = p?.Value<double?>("y2");
                    if (x1 == null || y1 == null || x2 == null || y2 == null)
                        return "MISSING_PARAMETER|line requires x1, y1, x2, y2.";
                    var seg = modelDoc.SketchManager.CreateLine(x1.Value, y1.Value, 0, x2.Value, y2.Value, 0);
                    createdSeg = seg as ISketchSegment;
                    created = seg != null;
                    break;
                }
                case "arc":
                case "arc_3point":
                {
                    // 3-point arc: start (x1,y1), end (x2,y2), mid-arc point (xm,ym) — unambiguous for
                    // exact 180° semicircles and >180° major arcs because (xm,ym) lies ON the arc.
                    double? x1 = p?.Value<double?>("x1");
                    double? y1 = p?.Value<double?>("y1");
                    double? x2 = p?.Value<double?>("x2");
                    double? y2 = p?.Value<double?>("y2");
                    double? xm = p?.Value<double?>("xm");
                    double? ym = p?.Value<double?>("ym");
                    if (x1 == null || y1 == null || x2 == null || y2 == null || xm == null || ym == null)
                        return $"MISSING_PARAMETER|{entityType} requires x1, y1 (start), x2, y2 (end), xm, ym (mid-arc point).";
                    var arc = modelDoc.SketchManager.Create3PointArc(
                        x1.Value, y1.Value, 0,
                        x2.Value, y2.Value, 0,
                        xm.Value, ym.Value, 0);
                    createdSeg = arc as ISketchSegment;
                    created = arc != null;
                    // v0.4.2: Check shallow 3-point arc fit residual against requested (xm, ym) and log warning.
                    if (arc is ISketchArc skArc)
                    {
                        try
                        {
                            var cp = skArc.IGetCenterPoint2();
                            double rActual = skArc.GetRadius();
                            if (cp != null && rActual > 0)
                            {
                                double dMid = Math.Sqrt(Math.Pow(xm.Value - cp.X, 2) + Math.Pow(ym.Value - cp.Y, 2));
                                double residual = Math.Abs(dMid - rActual);
                                if (residual > 1e-5)
                                    ExecLog.Write($"WARNING shallow_arc_fit_residual_m={residual:E3} r_actual={rActual:G9} — recommend entity_type='arc_center' when exact center/radius is known.");
                            }
                        }
                        catch { }
                    }
                    break;
                }
                case "arc_center":
                {
                    // Center-based arc: exact center (cx,cy) + start (x1,y1), end (x2,y2), direction
                    // (+1 CCW, -1 CW). Guarantees the radius; numerically stable for shallow arcs.
                    double? cx = p?.Value<double?>("cx");
                    double? cy = p?.Value<double?>("cy");
                    double? x1 = p?.Value<double?>("x1");
                    double? y1 = p?.Value<double?>("y1");
                    double? x2 = p?.Value<double?>("x2");
                    double? y2 = p?.Value<double?>("y2");
                    if (cx == null || cy == null || x1 == null || y1 == null || x2 == null || y2 == null)
                        return "MISSING_PARAMETER|arc_center requires cx, cy (center), x1, y1 (start), x2, y2 (end).";
                    // direction: +1 CCW / -1 CW, applied VERBATIM when given. When OMITTED (or 0),
                    // pick the MINOR (<=180°) arc deterministically — a corner round / fillet arc is
                    // virtually always the minor one, and a wrong sign silently draws the 270°
                    // complement (live benchmark failure: R2 90° corner came out as the other side).
                    // Callers that really want the major arc pass the explicit sign (the analyze/IR
                    // round-trip always does — its 'dir' is read from the original geometry).
                    double dirRaw = p?.Value<double?>("direction") ?? 0.0;
                    short direction;
                    if (Math.Abs(dirRaw) >= 0.5)
                        direction = (short)(dirRaw >= 0 ? 1 : -1);
                    else
                    {
                        double a1 = Math.Atan2(y1.Value - cy.Value, x1.Value - cx.Value);
                        double a2 = Math.Atan2(y2.Value - cy.Value, x2.Value - cx.Value);
                        double ccwSweep = a2 - a1;
                        while (ccwSweep < 0) ccwSweep += 2 * Math.PI;
                        while (ccwSweep >= 2 * Math.PI) ccwSweep -= 2 * Math.PI;
                        direction = (short)(ccwSweep <= Math.PI ? 1 : -1);
                    }
                    // Endpoints passed VERBATIM (shared exactly with neighbours — the closed contour is
                    // preserved). The caller's AddToDB bracket keeps SW inference off the exact radius.
                    // Pre-snap (cx, cy) onto the perpendicular bisector of (x1,y1)-(x2,y2) when 6-decimal
                    // rounding creates a tiny |r1 - r2| <= 0.1mm mismatch: SW CreateArc otherwise silently
                    // creates 3 stray sketch points instead of an arc! Both endpoints stay 100% verbatim.
                    double arcCx = cx.Value, arcCy = cy.Value;
                    {
                        double r1 = Math.Sqrt((x1.Value - arcCx) * (x1.Value - arcCx) + (y1.Value - arcCy) * (y1.Value - arcCy));
                        double r2 = Math.Sqrt((x2.Value - arcCx) * (x2.Value - arcCx) + (y2.Value - arcCy) * (y2.Value - arcCy));
                        double dx = x2.Value - x1.Value, dy = y2.Value - y1.Value;
                        double len2 = dx * dx + dy * dy;
                        if (len2 > 1e-18 && Math.Abs(r1 - r2) > 1e-8 && Math.Abs(r1 - r2) <= 1e-4)
                        {
                            double mx = 0.5 * (x1.Value + x2.Value), my = 0.5 * (y1.Value + y2.Value);
                            double t = ((arcCx - mx) * (-dy) + (arcCy - my) * dx) / len2;
                            arcCx = mx + t * (-dy);
                            arcCy = my + t * dx;
                        }
                    }
                    var arc = modelDoc.SketchManager.CreateArc(
                        arcCx, arcCy, 0,
                        x1.Value, y1.Value, 0,
                        x2.Value, y2.Value, 0,
                        direction);
                    createdSeg = arc;
                    created = arc != null;
                    break;
                }
                case "ellipse":
                {
                    // Center-based ellipse: cx,cy (center), x1,y1 (major-axis point), x2,y2 (minor-axis point).
                    double? cx = p?.Value<double?>("cx");
                    double? cy = p?.Value<double?>("cy");
                    double? x1 = p?.Value<double?>("x1");
                    double? y1 = p?.Value<double?>("y1");
                    double? x2 = p?.Value<double?>("x2");
                    double? y2 = p?.Value<double?>("y2");
                    if (cx == null || cy == null || x1 == null || y1 == null || x2 == null || y2 == null)
                        return "MISSING_PARAMETER|ellipse requires cx, cy (center), x1, y1 (major-axis point), x2, y2 (minor-axis point).";
                    var ell = modelDoc.SketchManager.CreateEllipse(
                        cx.Value, cy.Value, 0,
                        x1.Value, y1.Value, 0,
                        x2.Value, y2.Value, 0);
                    createdSeg = ell as ISketchSegment;
                    created = ell != null;
                    break;
                }
                case "spline":
                {
                    // v0.13.0: Exact B-Spline via control_points + order + knots (ISplineParamData -> CreateSplinesByEqnParams2).
                    var cpTok = p?["control_points"] as JArray;
                    if (cpTok != null && cpTok.Count >= 4)
                    {
                        int order = p?.Value<int?>("order") ?? 4;
                        int inDim = p?.Value<int?>("dimension") ?? 2;
                        if (inDim != 2 && inDim != 3) inDim = 2;
                        if (cpTok.Count % inDim != 0)
                            return $"INVALID_PARAMETER|spline control_points length ({cpTok.Count}) must be a multiple of dimension ({inDim}).";
                        int nCp = cpTok.Count / inDim;
                        var wTok = p?["weights"] as JArray;
                        bool hasWeights = wTok != null && wTok.Count == nCp;
                        var spd = modelDoc.SketchManager.CreateSplineParamData() as SplineParamData;
                        if (spd == null)
                            return "SPLINE_PARAM_DATA_FAILED|CreateSplineParamData returned null.";
                        bool periodic = p?.Value<bool?>("periodic") ?? false;
                        if (hasWeights)
                        {
                            // v0.19.0: Rational NURBS — SolidWorks ISplineParamData Dimension=4 expects
                            // homogeneous control points [x*w, y*w, z*w, w].
                            var cp4 = new double[nCp * 4];
                            for (int i = 0; i < nCp; i++)
                            {
                                double w = wTok[i].Value<double>();
                                if (w <= 0) w = 1.0;
                                double px = cpTok[i * inDim].Value<double>();
                                double py = cpTok[i * inDim + 1].Value<double>();
                                double pz = (inDim == 3) ? cpTok[i * inDim + 2].Value<double>() : 0.0;
                                cp4[i * 4] = px * w;
                                cp4[i * 4 + 1] = py * w;
                                cp4[i * 4 + 2] = pz * w;
                                cp4[i * 4 + 3] = w;
                            }
                            spd.Dimension = 4;
                            spd.Order = order;
                            spd.Periodic = periodic ? 1 : 0;
                            spd.ControlPointsCount = nCp;
                            spd.SetControlPoints(cp4);
                        }
                        else
                        {
                            var cp3 = new double[nCp * 3];
                            for (int i = 0; i < nCp; i++)
                            {
                                cp3[i * 3] = cpTok[i * inDim].Value<double>();
                                cp3[i * 3 + 1] = cpTok[i * inDim + 1].Value<double>();
                                cp3[i * 3 + 2] = (inDim == 3) ? cpTok[i * inDim + 2].Value<double>() : 0.0;
                            }
                            spd.Dimension = 3;
                            spd.Order = order;
                            spd.Periodic = periodic ? 1 : 0;
                            spd.ControlPointsCount = nCp;
                            spd.SetControlPoints(cp3);
                        }
                        var knTok = p?["knots"] as JArray;
                        if (knTok != null && knTok.Count >= nCp + order)
                        {
                            var knotsArr = new double[knTok.Count];
                            for (int i = 0; i < knTok.Count; i++) knotsArr[i] = knTok[i].Value<double>();
                            spd.SetKnotPoints(knotsArr);
                        }
                        object splEqn = modelDoc.SketchManager.CreateSplinesByEqnParams2(spd);
                        createdSeg = splEqn as ISketchSegment;
                        if (createdSeg == null && splEqn is object[] arr && arr.Length > 0)
                            createdSeg = arr[0] as ISketchSegment;
                        created = splEqn != null;
                        break;
                    }

                    // Through-point NURBS spline: 'points' = flat [x1,y1,x2,y2,...] (>= 2 points), z=0.
                    // v0.2.7 (#6): optional closed=true closes the loop; uses CreateSpline3 with SimulateNaturalEnds=true.
                    var ptsTok = p?["points"] as JArray;
                    if (ptsTok == null || ptsTok.Count < 4 || ptsTok.Count % 2 != 0)
                        return "MISSING_PARAMETER|spline requires 'points' (flat [x1,y1,...]) or 'control_points' + 'order' + 'knots'.";
                    bool closed = p?.Value<bool?>("closed") ?? false;
                    int nPts = ptsTok.Count / 2;
                    bool needClosePt = closed && nPts >= 3 && (
                        Math.Abs(ptsTok[0].Value<double>() - ptsTok[(nPts - 1) * 2].Value<double>()) > 1e-9 ||
                        Math.Abs(ptsTok[1].Value<double>() - ptsTok[(nPts - 1) * 2 + 1].Value<double>()) > 1e-9);
                    int totalPts = needClosePt ? nPts + 1 : nPts;
                    var pointData = new double[totalPts * 3];
                    for (int i = 0; i < nPts; i++)
                    {
                        pointData[i * 3] = ptsTok[i * 2].Value<double>();
                        pointData[i * 3 + 1] = ptsTok[i * 2 + 1].Value<double>();
                        pointData[i * 3 + 2] = 0.0;
                    }
                    if (needClosePt)
                    {
                        pointData[nPts * 3] = pointData[0];
                        pointData[nPts * 3 + 1] = pointData[1];
                        pointData[nPts * 3 + 2] = 0.0;
                    }
                    object splStatus = null;
                    object spl = null;
                    try { spl = modelDoc.SketchManager.CreateSpline3(pointData, null, null, !closed, out splStatus); }
                    catch { spl = null; }
                    if (spl == null)
                        spl = modelDoc.SketchManager.CreateSpline(pointData);
                    createdSeg = spl as ISketchSegment;
                    created = spl != null;
                    break;
                }
                case "slot":
                {
                    // v0.2.7 (#6): Straight slot via CreateSketchSlot(line=0, lengthType, width, x1,y1,0, x2,y2,0, 0,0,0, 1, false)
                    double? x1 = p?.Value<double?>("x1");
                    double? y1 = p?.Value<double?>("y1");
                    double? x2 = p?.Value<double?>("x2");
                    double? y2 = p?.Value<double?>("y2");
                    double? width = p?.Value<double?>("width");
                    if (x1 == null || y1 == null || x2 == null || y2 == null || width == null || width.Value <= 0)
                        return "MISSING_PARAMETER|slot requires x1, y1, x2, y2 and width (> 0 meters).";
                    string lenTypeStr = (p?.Value<string>("slot_length_type") ?? "center_to_center").ToLowerInvariant();
                    int lenType = lenTypeStr == "overall"
                        ? (int)swSketchSlotLengthType_e.swSketchSlotLengthType_FullLength
                        : (int)swSketchSlotLengthType_e.swSketchSlotLengthType_CenterCenter;
                    var slotObj = modelDoc.SketchManager.CreateSketchSlot(
                        (int)swSketchSlotCreationType_e.swSketchSlotCreationType_line,
                        lenType, width.Value,
                        x1.Value, y1.Value, 0.0,
                        x2.Value, y2.Value, 0.0,
                        0.0, 0.0, 0.0,
                        1, false);
                    created = slotObj != null;
                    break;
                }
                case "slot_arc":
                {
                    // v0.2.7 (#6): 3-point arc slot via CreateSketchSlot(3pointarc=3, center_to_center, width, start, end, mid, 1, false)
                    double? x1 = p?.Value<double?>("x1");
                    double? y1 = p?.Value<double?>("y1");
                    double? x2 = p?.Value<double?>("x2");
                    double? y2 = p?.Value<double?>("y2");
                    double? xm = p?.Value<double?>("xm");
                    double? ym = p?.Value<double?>("ym");
                    double? width = p?.Value<double?>("width");
                    if (x1 == null || y1 == null || x2 == null || y2 == null || xm == null || ym == null || width == null || width.Value <= 0)
                        return "MISSING_PARAMETER|slot_arc requires x1, y1 (start), x2, y2 (end), xm, ym (mid-arc point) and width (> 0 meters).";
                    var slotObj = modelDoc.SketchManager.CreateSketchSlot(
                        (int)swSketchSlotCreationType_e.swSketchSlotCreationType_3pointarc,
                        (int)swSketchSlotLengthType_e.swSketchSlotLengthType_CenterCenter,
                        width.Value,
                        x1.Value, y1.Value, 0.0,
                        x2.Value, y2.Value, 0.0,
                        xm.Value, ym.Value, 0.0,
                        1, false);
                    created = slotObj != null;
                    break;
                }
                case "point":
                {
                    // Standalone 2D sketch point (e.g., loft convergence point such as Frigate Sketch69).
                    double? x = p?.Value<double?>("x");
                    double? y = p?.Value<double?>("y");
                    if (x == null || y == null)
                        return "MISSING_PARAMETER|point requires x and y (meters).";
                    var pt = modelDoc.SketchManager.CreatePoint(x.Value, y.Value, 0.0);
                    createdSeg = null;
                    created = pt != null;
                    break;
                }
                case "fillet":
                {
                    // Sketch fillet: rounds the corner between two segments meeting at vertex (vx, vy).
                    double? vx = p?.Value<double?>("vx");
                    double? vy = p?.Value<double?>("vy");
                    double? radius = p?.Value<double?>("radius");
                    if (vx == null || vy == null || radius == null)
                        return "MISSING_PARAMETER|fillet requires vx, vy (vertex coordinates) and radius.";
                    modelDoc.ClearSelection2(true);
                    bool vertexSelected = modelDoc.Extension.SelectByID2(
                        "", "SKETCHPOINT", vx.Value, vy.Value, 0, false, 0, null, 0);
                    if (!vertexSelected)
                        return $"VERTEX_NOT_FOUND|No sketch vertex found at or near ({vx.Value}, {vy.Value}).";
                    var fillet = modelDoc.SketchManager.CreateFillet(radius.Value,
                        (int)swConstrainedCornerAction_e.swConstrainedCornerDeleteGeometry);
                    createdSeg = fillet as ISketchSegment;
                    created = fillet != null;
                    if (created) RegenerateSketchInPlace(modelDoc, sketchName);
                    break;
                }
                case "chamfer":
                {
                    // Sketch chamfer: cuts the corner between two adjacent segments at vertex (vx, vy).
                    double? vx = p?.Value<double?>("vx");
                    double? vy = p?.Value<double?>("vy");
                    double? distance = p?.Value<double?>("distance");
                    if (vx == null || vy == null || distance == null)
                        return "MISSING_PARAMETER|chamfer requires vx, vy (vertex coordinates) and distance.";
                    modelDoc.ClearSelection2(true);
                    bool vertexSelected = modelDoc.Extension.SelectByID2(
                        "", "SKETCHPOINT", vx.Value, vy.Value, 0, false, 0, null, 0);
                    if (!vertexSelected)
                        return $"VERTEX_NOT_FOUND|No sketch vertex found at or near ({vx.Value}, {vy.Value}).";
                    var chamfer = modelDoc.SketchManager.CreateChamfer(
                        (int)swSketchChamferType_e.swSketchChamfer_DistanceEqual,
                        distance.Value, distance.Value);
                    createdSeg = chamfer as ISketchSegment;
                    created = chamfer != null;
                    if (created) RegenerateSketchInPlace(modelDoc, sketchName);
                    break;
                }
                default:
                    return $"UNSUPPORTED_ENTITY_TYPE|entity_type '{entityType}' is not supported. Supported: rectangle, circle, line, arc, arc_3point, arc_center, ellipse, spline, slot, slot_arc, point, fillet, chamfer.";
            }

            if (!created)
                return $"ENTITY_CREATION_FAILED|Failed to create sketch entity of type '{entityType}'.";

            // construction=true converts the created segment(s) to construction/reference geometry
            // (centerlines, symmetry axes, hole-position scaffolding). Applied post-create because
            // SketchManager has no construction-aware create calls.
            bool asConstruction = p?.Value<bool?>("construction") ?? false;
            if (asConstruction)
            {
                try
                {
                    if (createdSeg != null) createdSeg.ConstructionGeometry = true;
                    if (createdSegs != null)
                        foreach (var o in createdSegs)
                        {
                            var s = o as ISketchSegment;
                            if (s != null) s.ConstructionGeometry = true;
                        }
                }
                catch (Exception ex)
                {
                    return $"CONSTRUCTION_FLAG_FAILED|Entity created but could not be converted to construction geometry: {ex.Message}";
                }
            }
            return null;
        }

        // Batch-3: add_sketch_entities — N entity records in ONE call. The single-entity tool's calls
        // were the largest call-count item in both level-2-2 benchmark runs (62 and 16 calls); a batch
        // cuts both the round-trips and the per-call context echo. Same JSON-string idiom as ADR-022
        // (the adapter parses `segments` into a JArray of records, each = add_sketch_entity's params).
        // NOT transactional (IR-ADR-001 failure isolation): on the first failing record the run STOPS
        // and reports FAILED with the record index + how many records were already created (they remain
        // in the sketch — the caller decides whether to continue, fix, or discard). state_version bumps
        // only on COMPLETED. The echo is a compact per-type count, NOT per-segment result_geometry —
        // read the sketch back with analyze_model(sketch) when exact readback is needed.
        public ExecutionResponse AddSketchEntities(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var p = request.Params as JObject;
                var segsTok = p?["segments"] as JArray;
                if (segsTok == null || segsTok.Count == 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "segments is required: a JSON array of entity records, each with entity_type + its add_sketch_entity params.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                var activeSketch = modelDoc.SketchManager.ActiveSketch;
                if (activeSketch == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_NOT_ACTIVE", "No active sketch. Call create_sketch first.");
                string sketchName = (activeSketch as IFeature)?.Name ?? "Sketch";

                int done = 0;
                var counts = new Dictionary<string, int>();
                // ONE AddToDB + DisplayWhenAdded=false + inference-disabled bracket around the
                // whole batch (ADR-042 — frozen-exact coordinates, no pixel-tolerance snapping,
                // model-edge inference, or per-segment redraws) and ONE GraphicsRedraw2 at the end.
                var sm = modelDoc.SketchManager;
                bool prevAddToDb = sm.AddToDB;
                bool prevDisplayWhenAdded = sm.DisplayWhenAdded;
                bool prevAutoInference = sm.AutoInference;
                bool prevInferenceMode = sm.InferenceMode;
                bool prevInferFromModel = false;
                bool hadInferFromModel = false;
                if (_solidWorks != null)
                {
                    try
                    {
                        prevInferFromModel = _solidWorks.GetUserPreferenceToggle((int)swUserPreferenceToggle_e.swSketchInferFromModel);
                        _solidWorks.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swSketchInferFromModel, false);
                        hadInferFromModel = true;
                    }
                    catch { }
                }
                sm.AddToDB = true;
                sm.DisplayWhenAdded = false;
                try { sm.AutoInference = false; } catch { }
                try { sm.InferenceMode = false; } catch { }
                try
                {
                    for (int i = 0; i < segsTok.Count; i++)
                    {
                        var sp = segsTok[i] as JObject;
                        string et = sp?.Value<string>("entity_type");
                        if (sp == null || string.IsNullOrEmpty(et))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER",
                                $"segments[{i}] must be an object with entity_type. {done} segment(s) before it were created and remain in the sketch.");

                        ISketchSegment seg; object[] segs;
                        string err = CreateSketchEntityCore(modelDoc, sp, et, sketchName, out seg, out segs);
                        if (err != null)
                        {
                            var parts = err.Split(new[] { '|' }, 2);
                            string code = parts[0];
                            string msg = parts.Length > 1 ? parts[1] : err;
                            ExecLog.Write($"add_sketch_entities: FAILED at segments[{i}] ({et}) after {done} created — {code}");
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), code,
                                $"segments[{i}] ({et}): {msg} {done} segment(s) before it were created and remain in the sketch.");
                        }
                        done++;
                        string key = et.ToLowerInvariant();
                        counts[key] = counts.TryGetValue(key, out var c) ? c + 1 : 1;
                    }
                }
                finally
                {
                    try { sm.InferenceMode = prevInferenceMode; } catch { }
                    try { sm.AutoInference = prevAutoInference; } catch { }
                    if (hadInferFromModel && _solidWorks != null)
                    {
                        try { _solidWorks.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swSketchInferFromModel, prevInferFromModel); } catch { }
                    }
                    sm.DisplayWhenAdded = prevDisplayWhenAdded;
                    sm.AddToDB = prevAddToDb;
                }
                modelDoc.GraphicsRedraw2();

                ExecLog.Write($"add_sketch_entities: created {done} segment(s) in {sketchName}");

                var countsJson = new JObject();
                foreach (var kv in counts) countsJson[kv.Key] = kv.Value;

                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = "PART",
                        ActiveSketch = sketchName,
                        Features = new List<string>(),
                        Dimensions = new List<string>()
                    },
                    ResultGeometry = new JObject
                    {
                        ["segment_count"] = done,
                        ["counts"] = countsJson
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message);
            }
        }

        // v0.4.2: delete_sketch_entity — remove a single segment by 0-based index or clear all segments
        // in the active sketch without deleting the sketch feature itself.
        public ExecutionResponse DeleteSketchEntity(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var p = request.Params as JObject;
                int entityIndex = p?.Value<int?>("entity_index") ?? -1;
                bool clearAll = p?.Value<bool?>("clear_all") ?? false;
                if (!clearAll && entityIndex < 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "Provide entity_index (>= 0) or clear_all=true.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                var activeSketch = modelDoc.SketchManager.ActiveSketch as ISketch;
                if (activeSketch == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_SKETCH", "delete_sketch_entity requires an active sketch in edit mode.");

                var rawSegs = activeSketch.GetSketchSegments() as object[];
                var segs = new List<ISketchSegment>();
                if (rawSegs != null)
                    foreach (var s in rawSegs) if (s is ISketchSegment ss) segs.Add(ss);

                if (segs.Count == 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_EMPTY", "Active sketch has no sketch segments to delete.");

                modelDoc.ClearSelection2(true);
                int toDelete = 0;
                if (clearAll)
                {
                    foreach (var s in segs)
                        if (s.Select4(true, null)) toDelete++;
                }
                else
                {
                    if (entityIndex >= segs.Count)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INDEX_OUT_OF_RANGE", $"entity_index {entityIndex} out of range (active sketch has {segs.Count} segments).");
                    if (segs[entityIndex].Select4(false, null)) toDelete = 1;
                }

                bool deleted = toDelete > 0 && modelDoc.Extension.DeleteSelection2(0);
                if (!deleted)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DELETE_FAILED", "Failed to delete selected sketch segment(s).");

                int remaining = (activeSketch.GetSketchSegments() as object[])?.Length ?? 0;
                int sv = _guard.GetCurrentStateVersion() + 1;
                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = sv,
                    CadState = new CadState
                    {
                        StateVersion = sv,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = GetDocTypeString(modelDoc),
                        ActiveSketch = (activeSketch as IFeature)?.Name,
                        Features = new List<string> { $"deleted={toDelete}", $"remaining={remaining}" },
                        Dimensions = new List<string>()
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message, hresult: ex.HResult);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message);
            }
        }

        public ExecutionResponse AddSketchEntity(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var p = request.Params as JObject;
                string entityType = p?.Value<string>("entity_type");
                if (string.IsNullOrEmpty(entityType))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "entity_type is required (rectangle, circle, line).");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                var activeSketch = modelDoc.SketchManager.ActiveSketch;
                if (activeSketch == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_NOT_ACTIVE", "No active sketch. Call create_sketch first.");

                // The entity switch lives in CreateSketchEntityCore — ONE switch shared with
                // add_sketch_entities (Batch-3), never forked. The core also applies the per-record
                // construction flag. Captured segment(s) feed the result_geometry echo below
                // (read back from SW, never the input, so snapping/inference drift is visible).
                //
                // AddToDB for the WHOLE create (generalizes ADR-022's arc_center-only toggle): all
                // coordinates arrive frozen-exact (analyze round-trip / IR lowering), so SW's input
                // inference/snapping must never touch them. Found live on the 1-2 flange rebuild: a
                // 1.59mm line (raised-face step) built fine in one document, then CreateLine returned
                // NULL for the same coords in the next — the pixel-based snap tolerance depends on the
                // window's zoom, so short segments nondeterministically collapse without AddToDB.
                ISketchSegment createdSeg;
                object[] createdSegs;
                string coreErr;
                // v0.18.4 (P0-2) + v0.36.4 (P1): ALWAYS keep AddToDB=true and inference OFF during creation
                // even when merge_endpoints=true! Previously AddToDB=false let viewport pixel-snap collapse
                // sub-0.2mm arcs (Belt3-27/Belt4-28) and shift lines (Belt1-23). Endpoints are merged
                // deterministically below via sgMERGEPOINTS (fallback sgCOINCIDENT) at 1e-6 m tolerance.
                bool mergeEndpoints = p?.Value<bool?>("merge_endpoints") ?? false;
                var smAll = modelDoc.SketchManager;
                bool prevAddToDbAll = smAll.AddToDB;
                bool prevDisplayWhenAddedAll = smAll.DisplayWhenAdded;
                bool prevAutoInferenceAll = smAll.AutoInference;
                bool prevInferenceModeAll = smAll.InferenceMode;
                bool prevInferFromModelAll = false;
                bool hadInferFromModelAll = false;
                smAll.AddToDB = true;
                smAll.DisplayWhenAdded = false;
                if (_solidWorks != null)
                {
                    try
                    {
                        prevInferFromModelAll = _solidWorks.GetUserPreferenceToggle((int)swUserPreferenceToggle_e.swSketchInferFromModel);
                        _solidWorks.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swSketchInferFromModel, false);
                        hadInferFromModelAll = true;
                    }
                    catch { }
                }
                try { smAll.AutoInference = false; } catch { }
                try { smAll.InferenceMode = false; } catch { }
                try
                {
                    coreErr = CreateSketchEntityCore(modelDoc, p, entityType,
                        (activeSketch as IFeature)?.Name, out createdSeg, out createdSegs);
                }
                finally
                {
                    try { smAll.InferenceMode = prevInferenceModeAll; } catch { }
                    try { smAll.AutoInference = prevAutoInferenceAll; } catch { }
                    if (hadInferFromModelAll && _solidWorks != null)
                    {
                        try { _solidWorks.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swSketchInferFromModel, prevInferFromModelAll); } catch { }
                    }
                    smAll.DisplayWhenAdded = prevDisplayWhenAddedAll;
                    smAll.AddToDB = prevAddToDbAll;
                }
                if (coreErr != null)
                {
                    var coreParts = coreErr.Split(new[] { '|' }, 2);
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        coreParts[0], coreParts.Length > 1 ? coreParts[1] : coreErr);
                }

                // v0.18.4 (P0-2): Also explicitly constrain coincident endpoints on newly added segment
                // when merge_endpoints=true so continuous chains never depend on viewport zoom level.
                if (mergeEndpoints && createdSeg != null)
                {
                    try
                    {
                        ISketchPoint newP1 = null, newP2 = null;
                        if (createdSeg is ISketchLine nl) { newP1 = nl.IGetStartPoint2(); newP2 = nl.IGetEndPoint2(); }
                        else if (createdSeg is ISketchArc na) { newP1 = na.IGetStartPoint2(); newP2 = na.IGetEndPoint2(); }
                        var newPts = new List<ISketchPoint>();
                        if (newP1 != null) newPts.Add(newP1);
                        if (newP2 != null) newPts.Add(newP2);
                        if (newPts.Count > 0)
                        {
                            var allSegs = activeSketch.GetSketchSegments() as object[];
                            if (allSegs != null)
                            {
                                foreach (var np in newPts)
                                {
                                    bool matched = false;
                                    foreach (var o in allSegs)
                                    {
                                        if (ReferenceEquals(o, createdSeg)) continue;
                                        ISketchPoint ep1 = null, ep2 = null;
                                        if (o is ISketchLine el) { ep1 = el.IGetStartPoint2(); ep2 = el.IGetEndPoint2(); }
                                        else if (o is ISketchArc ea) { ep1 = ea.IGetStartPoint2(); ep2 = ea.IGetEndPoint2(); }
                                        foreach (var ep in new[] { ep1, ep2 })
                                        {
                                            if (ep == null) continue;
                                            double dx = np.X - ep.X, dy = np.Y - ep.Y;
                                            if (dx * dx + dy * dy <= 1e-12) // 1e-6 m tolerance
                                            {
                                                modelDoc.ClearSelection2(true);
                                                if (np.Select4(false, null) && ep.Select4(true, null))
                                                {
                                                    modelDoc.SketchAddConstraints("sgMERGEPOINTS");
                                                    bool stillDistinct = true;
                                                    try { stillDistinct = !ReferenceEquals(np, ep); } catch { }
                                                    if (stillDistinct)
                                                    {
                                                        modelDoc.ClearSelection2(true);
                                                        if (np.Select4(false, null) && ep.Select4(true, null))
                                                            modelDoc.SketchAddConstraints("sgCOINCIDENT");
                                                    }
                                                }
                                                modelDoc.ClearSelection2(true);
                                                matched = true;
                                                break;
                                            }
                                        }
                                        if (matched) break;
                                    }
                                }
                            }
                        }
                    }
                    catch { }
                }

                string activeSketchName = (activeSketch as IFeature)?.Name ?? "Sketch";

                // In-band echo of the REAL created geometry (Task 2). Read back from SW (never the
                // input), so AddToDB snapping / inference drift is visible to the caller without a
                // separate analyze pass. Best-effort; a read failure must not fail the create.
                object resultGeom = null;
                try
                {
                    if (createdSeg != null)
                    {
                        resultGeom = ReadSegment(createdSeg);
                    }
                    else if (createdSegs != null)
                    {
                        var arr = new JArray();
                        foreach (var o in createdSegs)
                        {
                            var rs = ReadSegment(o as ISketchSegment);
                            if (rs != null) arr.Add(rs);
                        }
                        resultGeom = new JObject { ["kind"] = "rectangle", ["segments"] = arr };
                    }
                }
                catch { resultGeom = null; }

                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = "PART",
                        ActiveSketch = activeSketchName,
                        Features = new List<string>(),
                        Dimensions = new List<string>()
                    },
                    ResultGeometry = resultGeom,
                    Error = null
                };

                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message);
            }
        }

        // v0.9.14: Transform 2D sketch coordinates (sx, sy) into 3D model-space coordinates via
        // ISketch.ModelToSketchTransform.Inverse() so AddDimension2 / SelectByID2 work identically
        // on Front, Top, Right, offset planes, inclined faces, and flipped sketch frames.
        private double[] SketchToModelPoint(ISketch sketch, double sx, double sy)
        {
            try
            {
                var m2s = sketch?.ModelToSketchTransform;
                var s2m = m2s?.Inverse() as IMathTransform;
                var mu = _solidWorks?.IGetMathUtility();
                if (s2m != null && mu != null)
                {
                    var pt = mu.CreatePoint(new double[] { sx, sy, 0.0 }) as IMathPoint;
                    if (pt != null)
                    {
                        var mp = pt.MultiplyTransform(s2m) as IMathPoint;
                        var arr = mp?.ArrayData as double[];
                        if (arr != null && arr.Length >= 3)
                            return new double[] { arr[0], arr[1], arr[2] };
                    }
                }
            }
            catch { }
            return new double[] { sx, sy, 0.0 };
        }

        private static string SketchConstrainedStatusName(ISketch sketch)
        {
            if (sketch == null) return "unknown";
            try
            {
                // Exact SolidWorks swConstrainedStatus_e values (verified from SolidWorks.Interop.swconst.dll):
                // 1=swUnknownConstraint, 2=swUnderConstrained, 3=swFullyConstrained,
                // 4=swOverConstrained, 5=swNoSolution, 6=swInvalidSolution, 7=swAutosolveOff.
                int st = sketch.GetConstrainedStatus();
                switch (st)
                {
                    case 1: return "unknown";
                    case 2: return "under_defined";
                    case 3: return "fully_defined";
                    case 4: return "over_defined";
                    case 5: return "no_solution";
                    case 6: return "invalid_solution";
                    case 7: return "autosolve_off";
                    default: return $"status_{st}";
                }
            }
            catch { return "unknown"; }
        }

        private static bool GetSegmentMidAndDist2D(ISketchSegment seg, double px, double py,
            out double dist, out double midX, out double midY)
        {
            dist = double.MaxValue;
            midX = px; midY = py;
            if (seg == null) return false;
            try
            {
                int segType = seg.GetType();
                if (segType == 0) // line
                {
                    var ln = seg as ISketchLine;
                    var a = ln?.IGetStartPoint2();
                    var b = ln?.IGetEndPoint2();
                    if (a == null || b == null) return false;
                    midX = 0.5 * (a.X + b.X);
                    midY = 0.5 * (a.Y + b.Y);
                    double vx = b.X - a.X, vy = b.Y - a.Y;
                    double l2 = vx * vx + vy * vy;
                    double t = l2 > 1e-18 ? Math.Max(0.0, Math.Min(1.0, ((px - a.X) * vx + (py - a.Y) * vy) / l2)) : 0.0;
                    double cx = a.X + t * vx, cy = a.Y + t * vy;
                    dist = Math.Sqrt((px - cx) * (px - cx) + (py - cy) * (py - cy));
                    return true;
                }
                if (segType == 1) // arc / circle
                {
                    var ar = seg as ISketchArc;
                    var c = ar?.IGetCenterPoint2();
                    if (c == null) return false;
                    double r = ar.GetRadius();
                    double dr = Math.Sqrt((px - c.X) * (px - c.X) + (py - c.Y) * (py - c.Y));
                    dist = Math.Abs(dr - r);
                    var sp = ar.IGetStartPoint2();
                    var ep = ar.IGetEndPoint2();
                    if (sp != null && ep != null && (Math.Abs(sp.X - ep.X) > 1e-9 || Math.Abs(sp.Y - ep.Y) > 1e-9))
                    {
                        // Partial arc: place midpoint on the arc mid-angle
                        double a1 = Math.Atan2(sp.Y - c.Y, sp.X - c.X);
                        double a2 = Math.Atan2(ep.Y - c.Y, ep.X - c.X);
                        int dir = 1;
                        try { dir = ar.GetRotationDir(); } catch { }
                        double sweep = dir >= 0 ? (a2 - a1) : (a1 - a2);
                        while (sweep <= 0) sweep += 2.0 * Math.PI;
                        double am = dir >= 0 ? (a1 + 0.5 * sweep) : (a1 - 0.5 * sweep);
                        midX = c.X + r * Math.Cos(am);
                        midY = c.Y + r * Math.Sin(am);
                    }
                    else
                    {
                        // Full circle
                        midX = c.X + r;
                        midY = c.Y;
                    }
                    return true;
                }
            }
            catch { }
            return false;
        }

        private static ISketchSegment ResolveSketchSegment(ISketch sketch, int entityIndex, double? px, double? py,
            out int resolvedIdx, out double nearestDist, out double midX, out double midY, out string errCode, out string errMsg)
        {
            resolvedIdx = -1;
            nearestDist = double.MaxValue;
            midX = px ?? 0.0;
            midY = py ?? 0.0;
            errCode = null;
            errMsg = null;

            var rawSegs = sketch?.GetSketchSegments() as object[];
            if (rawSegs == null || rawSegs.Length == 0)
            {
                errCode = "SEGMENT_NOT_FOUND";
                errMsg = "Active sketch contains 0 segments.";
                return null;
            }
            if (entityIndex >= 0)
            {
                if (entityIndex >= rawSegs.Length)
                {
                    errCode = "SEGMENT_NOT_FOUND";
                    errMsg = $"entity_index={entityIndex} out of range (active sketch has {rawSegs.Length} segments: 0..{rawSegs.Length - 1}).";
                    return null;
                }
                var seg = rawSegs[entityIndex] as ISketchSegment;
                if (seg == null)
                {
                    errCode = "SEGMENT_NOT_FOUND";
                    errMsg = $"Segment at entity_index={entityIndex} is null.";
                    return null;
                }
                double d;
                GetSegmentMidAndDist2D(seg, px ?? 0.0, py ?? 0.0, out d, out midX, out midY);
                resolvedIdx = entityIndex;
                nearestDist = 0.0;
                return seg;
            }
            if (px == null || py == null)
            {
                errCode = "MISSING_PARAMETER";
                errMsg = "Either entity_index (>=0) or (px, py) sketch coordinates are required.";
                return null;
            }

            ISketchSegment bestSeg = null;
            int bestIdx = -1;
            double bestDist = double.MaxValue;
            double bestMx = px.Value, bestMy = py.Value;
            for (int i = 0; i < rawSegs.Length; i++)
            {
                var seg = rawSegs[i] as ISketchSegment;
                if (seg == null) continue;
                double d, mx, my;
                if (GetSegmentMidAndDist2D(seg, px.Value, py.Value, out d, out mx, out my) && d < bestDist)
                {
                    bestDist = d;
                    bestIdx = i;
                    bestSeg = seg;
                    bestMx = mx;
                    bestMy = my;
                }
            }
            nearestDist = bestDist;
            if (bestSeg == null || bestDist > 0.02) // 20mm generous 2D sketch-space pick radius
            {
                errCode = "SEGMENT_NOT_FOUND";
                errMsg = $"No sketch segment within 20mm of sketch coords ({px.Value:G6}, {py.Value:G6}) " +
                         $"(nearest_index={bestIdx}, nearest_dist={bestDist:G4}m, total_segments={rawSegs.Length}).";
                return null;
            }
            resolvedIdx = bestIdx;
            midX = bestMx;
            midY = bestMy;
            return bestSeg;
        }

        public ExecutionResponse AddDimension(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var p = request.Params as JObject;
                double? px = p?.Value<double?>("px");
                double? py = p?.Value<double?>("py");
                double? value = p?.Value<double?>("value");
                int entityIndex = p?.Value<int?>("entity_index") ?? -1;
                int entityIndex2 = p?.Value<int?>("entity_index2") ?? -1;
                double labelOffsetX = p?.Value<double?>("label_offset_x") ?? 0.0;
                double labelOffsetY = p?.Value<double?>("label_offset_y") ?? -0.015;

                if (entityIndex < 0 && (px == null || py == null))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "Either entity_index (>=0) or (px, py) sketch coordinates are required.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                var activeSketch = modelDoc.SketchManager.ActiveSketch;
                if (activeSketch == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_NOT_ACTIVE", "No active sketch. Call create_sketch or edit_sketch first.");

                string activeSketchName = (activeSketch as IFeature)?.Name ?? "Sketch";

                modelDoc.ClearSelection2(true);
                modelDoc.GraphicsRedraw2();

                int idx1, idx2 = -1;
                double dist1, midX1, midY1, midX2 = 0, midY2 = 0;
                string errCode, errMsg;
                var seg1 = ResolveSketchSegment(activeSketch, entityIndex, px, py,
                    out idx1, out dist1, out midX1, out midY1, out errCode, out errMsg);
                if (seg1 == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode, errMsg);

                ISketchSegment seg2 = null;
                if (entityIndex2 >= 0)
                {
                    double dist2;
                    seg2 = ResolveSketchSegment(activeSketch, entityIndex2, null, null,
                        out idx2, out dist2, out midX2, out midY2, out errCode, out errMsg);
                    if (seg2 == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode, "entity_index2: " + errMsg);
                }

                // Suppress the "input dimension value" dialog — otherwise SolidWorks blocks waiting for user input
                bool prevInputDimVal = _solidWorks.GetUserPreferenceToggle(
                    (int)swUserPreferenceToggle_e.swInputDimValOnCreate);
                _solidWorks.SetUserPreferenceToggle(
                    (int)swUserPreferenceToggle_e.swInputDimValOnCreate, false);

                IDisplayDimension dim = null;
                double[] labelModel = null;
                try
                {
                    bool sel1 = seg1.Select4(false, null);
                    bool sel2 = seg2 == null || seg2.Select4(true, null);
                    if (!sel1 || !sel2)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SEGMENT_NOT_FOUND",
                            $"ISketchSegment.Select4 failed (entity_index={idx1}, sel1={sel1}, entity_index2={idx2}, sel2={sel2}).");

                    double anchorX = seg2 != null ? 0.5 * (midX1 + midX2) : (entityIndex >= 0 ? midX1 : px.Value);
                    double anchorY = seg2 != null ? 0.5 * (midY1 + midY2) : (entityIndex >= 0 ? midY1 : py.Value);

                    // v0.9.14: Transform 2D sketch label position to 3D model space via ModelToSketchTransform.Inverse()
                    // so AddDimension2 works identically on Front, Top, Right, offset, and face sketches.
                    labelModel = SketchToModelPoint(activeSketch, anchorX + labelOffsetX, anchorY + labelOffsetY);
                    dim = modelDoc.AddDimension2(labelModel[0], labelModel[1], labelModel[2]) as IDisplayDimension;
                    if (dim == null)
                    {
                        // Retry once with opposite label offset in case the first placement overlapped geometry
                        labelModel = SketchToModelPoint(activeSketch, anchorX - labelOffsetX, anchorY - labelOffsetY);
                        dim = modelDoc.AddDimension2(labelModel[0], labelModel[1], labelModel[2]) as IDisplayDimension;
                    }
                }
                finally
                {
                    _solidWorks.SetUserPreferenceToggle(
                        (int)swUserPreferenceToggle_e.swInputDimValOnCreate, prevInputDimVal);
                }

                if (dim == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DIMENSION_CREATION_FAILED",
                        $"AddDimension2 returned null on sketch '{activeSketchName}' (entity_index={idx1}, entity_index2={idx2}, " +
                        $"label_model=[{labelModel[0]:G5},{labelModel[1]:G5},{labelModel[2]:G5}]). " +
                        "The segment may already be driven/over-constrained or non-dimensionable.");

                // Drive the dimension to the requested value when explicitly positive
                var swDim = dim.GetDimension2(0) as SolidWorks.Interop.sldworks.IDimension;
                double finalVal = value ?? 0.0;
                string dimName = "";
                if (swDim != null)
                {
                    if (value.HasValue && value.Value > 0.0)
                        swDim.SystemValue = value.Value;
                    finalVal = swDim.SystemValue;
                    dimName = swDim.FullName ?? "";
                }

                string skStatus = SketchConstrainedStatusName(activeSketch);
                var existingDims = new List<string>
                {
                    $"entity_index={idx1}",
                    $"name={dimName}",
                    $"value={finalVal:G9}",
                    $"sketch_status={skStatus}",
                    $"is_fully_defined={(skStatus == "fully_defined").ToString().ToLowerInvariant()}"
                };
                if (skStatus == "over_defined" || skStatus == "no_solution")
                {
                    existingDims.Add($"WARNING=OVER_DEFINED_SKETCH(status={skStatus})");
                }

                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = "PART",
                        ActiveSketch = activeSketchName,
                        Features = new List<string>(),
                        Dimensions = existingDims
                    },
                    Error = null
                };

                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message);
            }
        }

        private static string IntentSketchIdKey(object idObj)
        {
            try
            {
                if (idObj is int[] ia && ia.Length >= 2) return $"{ia[0]}:{ia[1]}";
                if (idObj is Array arr && arr.Length >= 2) return $"{arr.GetValue(0)}:{arr.GetValue(1)}";
            }
            catch { }
            return null;
        }

        private static Dictionary<string, double[]> SnapshotSketchPointCoords(ISketch sk)
        {
            var map = new Dictionary<string, double[]>(StringComparer.Ordinal);
            try
            {
                var pts = sk.GetSketchPoints2() as object[];
                if (pts == null) return map;
                foreach (var po in pts)
                {
                    if (!(po is ISketchPoint pt)) continue;
                    string k = IntentSketchIdKey(pt.GetID());
                    if (!string.IsNullOrEmpty(k))
                        map[k] = new[] { pt.X, pt.Y, pt.Z };
                }
            }
            catch { }
            return map;
        }

        private static double MaxSketchPointDisplacement(Dictionary<string, double[]> before, ISketch sk)
        {
            double maxD = 0.0;
            try
            {
                var pts = sk.GetSketchPoints2() as object[];
                if (pts == null) return 0.0;
                foreach (var po in pts)
                {
                    if (!(po is ISketchPoint pt)) continue;
                    string k = IntentSketchIdKey(pt.GetID());
                    if (string.IsNullOrEmpty(k) || !before.TryGetValue(k, out var bxyz)) continue;
                    double dx = pt.X - bxyz[0], dy = pt.Y - bxyz[1], dz = pt.Z - bxyz[2];
                    double d = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                    if (d > maxD) maxD = d;
                }
            }
            catch { }
            return maxD;
        }

        private static string SketchRelationFingerprint(ISketchRelation sr)
        {
            int relType = -1;
            try { relType = sr.GetRelationType(); } catch { }
            var entityKeys = new List<string>();
            try
            {
                var ents = sr.GetEntities() as object[];
                var entTypes = sr.GetEntitiesType() as int[];
                int count = ents != null ? ents.Length : (entTypes != null ? entTypes.Length : 0);
                for (int i = 0; i < count; i++)
                {
                    object e = ents != null && i < ents.Length ? ents[i] : null;
                    int et = entTypes != null && i < entTypes.Length ? entTypes[i] : -1;
                    string ek = null;
                    if (e is ISketchSegment seg)
                    {
                        string k = IntentSketchIdKey(seg.GetID());
                        if (!string.IsNullOrEmpty(k)) ek = "seg:" + k;
                    }
                    else if (e is ISketchPoint pt)
                    {
                        string k = IntentSketchIdKey(pt.GetID());
                        if (!string.IsNullOrEmpty(k)) ek = "pt:" + k;
                    }
                    else if (e is IFeature feat)
                    {
                        string fn = feat.Name;
                        if (!string.IsNullOrEmpty(fn)) ek = "feat:" + fn;
                    }
                    entityKeys.Add(ek ?? ("t:" + et));
                }
            }
            catch { }
            entityKeys.Sort(StringComparer.Ordinal);
            return $"{relType}|{string.Join(",", entityKeys)}";
        }

        private static Dictionary<string, int> SnapshotSketchRelationFingerprints(
            ISketchRelationManager rm,
            out int totalCount)
        {
            var counts = new Dictionary<string, int>(StringComparer.Ordinal);
            totalCount = 0;
            if (rm == null) return counts;
            try
            {
                var rels = rm.GetRelations(0) as object[];
                if (rels == null) return counts;
                foreach (var o in rels)
                {
                    if (!(o is ISketchRelation sr)) continue;
                    string fp = SketchRelationFingerprint(sr);
                    counts[fp] = counts.TryGetValue(fp, out var c) ? c + 1 : 1;
                    totalCount++;
                }
            }
            catch { }
            return counts;
        }

        private static int DeleteNewlyAddedRelations(
            ISketchRelationManager rm,
            Dictionary<string, int> beforeCounts)
        {
            if (rm == null) return 0;
            int deleted = 0;
            try
            {
                var ar = rm.GetRelations(0) as object[];
                if (ar == null || ar.Length == 0) return 0;
                var fps = new string[ar.Length];
                var afterCounts = new Dictionary<string, int>(StringComparer.Ordinal);
                for (int i = 0; i < ar.Length; i++)
                {
                    if (!(ar[i] is ISketchRelation sr)) continue;
                    string fp = SketchRelationFingerprint(sr);
                    fps[i] = fp;
                    afterCounts[fp] = afterCounts.TryGetValue(fp, out var c) ? c + 1 : 1;
                }
                var extraNeeded = new Dictionary<string, int>(StringComparer.Ordinal);
                foreach (var kv in afterCounts)
                {
                    int bc = beforeCounts != null && beforeCounts.TryGetValue(kv.Key, out var bVal) ? bVal : 0;
                    if (kv.Value > bc)
                        extraNeeded[kv.Key] = kv.Value - bc;
                }
                if (extraNeeded.Count == 0) return 0;
                for (int i = ar.Length - 1; i >= 0; i--)
                {
                    string fp = fps[i];
                    if (fp == null) continue;
                    if (!extraNeeded.TryGetValue(fp, out var need) || need <= 0) continue;
                    try
                    {
                        if (ar[i] is SketchRelation srDel)
                        {
                            rm.DeleteRelation(srDel);
                            deleted++;
                            extraNeeded[fp] = need - 1;
                        }
                    }
                    catch { }
                }
            }
            catch { }
            return deleted;
        }

        private static double RestoreSketchPointCoords(
            IModelDoc2 modelDoc,
            ISketch sk,
            Dictionary<string, double[]> beforePts)
        {
            if (beforePts == null || beforePts.Count == 0) return 0.0;
            bool prevAddToDb = false;
            bool changedDb = false;
            try
            {
                var skMgr = modelDoc.SketchManager;
                if (skMgr != null)
                {
                    prevAddToDb = skMgr.AddToDB;
                    skMgr.AddToDB = true;
                    changedDb = true;
                }
                for (int pass = 0; pass < 3; pass++)
                {
                    bool anyMoved = false;
                    var pts = sk.GetSketchPoints2() as object[];
                    if (pts == null) break;
                    foreach (var po in pts)
                    {
                        if (!(po is ISketchPoint pt)) continue;
                        string k = IntentSketchIdKey(pt.GetID());
                        if (string.IsNullOrEmpty(k) || !beforePts.TryGetValue(k, out var bxyz)) continue;
                        double dx = pt.X - bxyz[0], dy = pt.Y - bxyz[1], dz = pt.Z - bxyz[2];
                        if (Math.Sqrt(dx * dx + dy * dy + dz * dz) > 1e-11)
                        {
                            try
                            {
                                pt.SetCoords(bxyz[0], bxyz[1], bxyz[2]);
                                anyMoved = true;
                            }
                            catch { }
                        }
                    }
                    if (!anyMoved) break;
                }
            }
            catch { }
            finally
            {
                if (changedDb)
                {
                    try { modelDoc.SketchManager.AddToDB = prevAddToDb; } catch { }
                }
            }
            return MaxSketchPointDisplacement(beforePts, sk);
        }

        private ISketchPoint FindSketchOriginPoint(IModelDoc2 modelDoc)
        {
            try
            {
                var f = modelDoc.FirstFeature() as IFeature;
                int g = 0;
                string originName = null;
                while (f != null && g++ < 200)
                {
                    if (string.Equals(f.GetTypeName2(), "OriginProfileFeature", StringComparison.OrdinalIgnoreCase))
                    {
                        originName = f.Name;
                        break;
                    }
                    f = f.GetNextFeature() as IFeature;
                }
                modelDoc.ClearSelection2(true);
                bool got = false;
                if (!string.IsNullOrEmpty(originName))
                {
                    got = modelDoc.Extension.SelectByID2($"Point1@{originName}", "EXTSKETCHPOINT", 0, 0, 0, false, 0, null, 0)
                       || modelDoc.Extension.SelectByID2($"点1@{originName}", "EXTSKETCHPOINT", 0, 0, 0, false, 0, null, 0);
                }
                if (!got) got = modelDoc.Extension.SelectByID2("", "EXTSKETCHPOINT", 0, 0, 0, false, 0, null, 0);
                if (got)
                {
                    var sm = modelDoc.SelectionManager as ISelectionMgr;
                    var pt = sm?.GetSelectedObject6(1, -1) as ISketchPoint;
                    modelDoc.ClearSelection2(true);
                    return pt;
                }
            }
            catch { }
            return null;
        }

        private static bool TryComputeVirtualSharp(
            Dictionary<string, ISketchSegment> eidMap,
            JObject vsObj,
            out string cacheKey,
            out ISketchSegment seg1,
            out ISketchSegment seg2,
            out double vx,
            out double vy)
        {
            cacheKey = "";
            seg1 = null;
            seg2 = null;
            vx = 0.0;
            vy = 0.0;
            if (vsObj == null) return false;
            string eid1 = (vsObj.Value<string>("eid1") ?? "").Trim();
            string eid2 = (vsObj.Value<string>("eid2") ?? "").Trim();
            if (string.IsNullOrEmpty(eid1) || string.IsNullOrEmpty(eid2) || eid1 == eid2) return false;
            if (!eidMap.TryGetValue(eid1, out seg1) || !(seg1 is ISketchLine ln1)) return false;
            if (!eidMap.TryGetValue(eid2, out seg2) || !(seg2 is ISketchLine ln2)) return false;
            var p1a = ln1.IGetStartPoint2();
            var p1b = ln1.IGetEndPoint2();
            var p2a = ln2.IGetStartPoint2();
            var p2b = ln2.IGetEndPoint2();
            if (p1a == null || p1b == null || p2a == null || p2b == null) return false;
            double d1x = p1b.X - p1a.X, d1y = p1b.Y - p1a.Y;
            double d2x = p2b.X - p2a.X, d2y = p2b.Y - p2a.Y;
            double l1 = Math.Sqrt(d1x * d1x + d1y * d1y);
            double l2 = Math.Sqrt(d2x * d2x + d2y * d2y);
            if (l1 <= 1e-12 || l2 <= 1e-12) return false;
            double denom = d1x * d2y - d1y * d2x;
            double sinTheta = Math.Abs(denom) / (l1 * l2);
            if (sinTheta <= 1e-4) return false;
            double t = ((p2a.X - p1a.X) * d2y - (p2a.Y - p1a.Y) * d2x) / denom;
            vx = p1a.X + t * d1x;
            vy = p1a.Y + t * d1y;
            if (double.IsNaN(vx) || double.IsInfinity(vx) || double.IsNaN(vy) || double.IsInfinity(vy))
                return false;
            cacheKey = string.CompareOrdinal(eid1, eid2) <= 0 ? $"{eid1}|{eid2}" : $"{eid2}|{eid1}";
            return true;
        }

        private static void WeldCoincidentLineEndpoints(IModelDoc2 modelDoc, List<ISketchSegment> liveSegs)
        {
            if (modelDoc == null || liveSegs == null || liveSegs.Count < 2) return;
            var pts = new List<ISketchPoint>();
            foreach (var seg in liveSegs)
            {
                if (seg is ISketchLine ln)
                {
                    var sp = ln.GetStartPoint2() as ISketchPoint;
                    var ep = ln.GetEndPoint2() as ISketchPoint;
                    if (sp != null) pts.Add(sp);
                    if (ep != null) pts.Add(ep);
                }
            }
            var used = new HashSet<int>();
            for (int i = 0; i < pts.Count; i++)
            {
                if (used.Contains(i)) continue;
                for (int j = i + 1; j < pts.Count; j++)
                {
                    if (used.Contains(j)) continue;
                    double dx = pts[i].X - pts[j].X;
                    double dy = pts[i].Y - pts[j].Y;
                    if (dx * dx + dy * dy <= 1e-14) // <= 1e-7 m
                    {
                        modelDoc.ClearSelection2(true);
                        if (pts[i].Select4(false, null) && pts[j].Select4(true, null))
                        {
                            try { modelDoc.SketchAddConstraints("sgMERGEPOINTS"); } catch { }
                            used.Add(j);
                        }
                        modelDoc.ClearSelection2(true);
                    }
                }
            }
        }

        private static bool SelectIntentRef(
            IModelDoc2 modelDoc,
            Dictionary<string, ISketchSegment> eidMap,
            ISketchPoint originPt,
            Dictionary<string, ISketchPoint> vsCache,
            List<KeyValuePair<string, ISketchPoint>> createdVsInItem,
            JObject refObj,
            bool append,
            out double rx,
            out double ry,
            out int auxDelta)
        {
            rx = 0.0;
            ry = 0.0;
            auxDelta = 0;
            if (refObj == null) return false;
            if (refObj["virtual_sharp"] is JObject vsObj)
            {
                string cacheKey;
                ISketchSegment s1, s2;
                double vx, vy;
                if (!TryComputeVirtualSharp(eidMap, vsObj, out cacheKey, out s1, out s2, out vx, out vy))
                    return false;
                ISketchPoint vsPt;
                if (!vsCache.TryGetValue(cacheKey, out vsPt) || vsPt == null)
                {
                    var sm = modelDoc.SketchManager;
                    bool prevAddToDb = sm.AddToDB;
                    sm.AddToDB = true;
                    try { vsPt = sm.CreatePoint(vx, vy, 0.0) as ISketchPoint; }
                    finally { sm.AddToDB = prevAddToDb; }
                    if (vsPt == null) return false;
                    // Constrain construction point to both lines' infinite extensions
                    int cAdded = 0;
                    modelDoc.ClearSelection2(true);
                    if (vsPt.Select4(false, null) && s1.Select4(true, null))
                    {
                        try { modelDoc.SketchAddConstraints("sgCOINCIDENT"); cAdded++; } catch { }
                    }
                    modelDoc.ClearSelection2(true);
                    if (vsPt.Select4(false, null) && s2.Select4(true, null))
                    {
                        try { modelDoc.SketchAddConstraints("sgCOINCIDENT"); cAdded++; } catch { }
                    }
                    modelDoc.ClearSelection2(true);
                    vsCache[cacheKey] = vsPt;
                    createdVsInItem?.Add(new KeyValuePair<string, ISketchPoint>(cacheKey, vsPt));
                    auxDelta = 1 + cAdded; // 1 virtual point + 2 coincident relations = 3
                }
                rx = vsPt.X;
                ry = vsPt.Y;
                return vsPt.Select4(append, null);
            }
            string eid = refObj.Value<string>("eid") ?? "";
            string role = (refObj.Value<string>("point") ?? "whole").Trim().ToLowerInvariant();
            if (eid == "@origin")
            {
                if (originPt == null) return false;
                return originPt.Select4(append, null);
            }
            if (!eidMap.TryGetValue(eid, out var seg) || seg == null) return false;

            if (role == "whole" || role == "mid")
            {
                if (seg is ISketchLine ln)
                {
                    var a = ln.IGetStartPoint2();
                    var b = ln.IGetEndPoint2();
                    if (a != null && b != null) { rx = 0.5 * (a.X + b.X); ry = 0.5 * (a.Y + b.Y); }
                }
                else if (seg is ISketchArc ar)
                {
                    var c = ar.IGetCenterPoint2();
                    if (c != null) { rx = c.X; ry = c.Y; }
                }
                return seg.Select4(append, null);
            }

            ISketchPoint pt = null;
            if (seg is ISketchLine ln2)
            {
                if (role == "start") pt = ln2.GetStartPoint2() as ISketchPoint;
                else if (role == "end") pt = ln2.GetEndPoint2() as ISketchPoint;
            }
            else if (seg is ISketchArc ar2)
            {
                if (role == "center") pt = ar2.GetCenterPoint2() as ISketchPoint;
                else if (role == "start") pt = ar2.GetStartPoint2() as ISketchPoint;
                else if (role == "end") pt = ar2.GetEndPoint2() as ISketchPoint;
            }
            if (pt == null) return false;
            rx = pt.X;
            ry = pt.Y;
            return pt.Select4(append, null);
        }

        private static int IntentConstraintPriority(string ctype)
        {
            switch (ctype)
            {
                case "coincident":
                case "point_on": return 0;
                case "horizontal":
                case "vertical": return 1;
                case "tangent":
                case "parallel":
                case "perpendicular": return 2;
                case "fix": return 4;
                default: return 3;
            }
        }

        private ExecutionResponse ApplySketchIntentSandboxed(
            ToolRequest request,
            IModelDoc2 modelDoc,
            ISketch activeSketch,
            string activeSketchName,
            string intentJson)
        {
            if (string.IsNullOrWhiteSpace(intentJson))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "MISSING_PARAMETER", "apply_sketch_intent requires non-empty intent_json.");

            JObject intentObj;
            try { intentObj = JObject.Parse(intentJson); }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_PARAMETER", $"intent_json is invalid JSON: {ex.Message}");
            }

            // Frozen governance safety threshold: NEVER allow widening above 1e-6 m.
            const double FrozenMaxDispM = 1e-6;
            double reqTol = intentObj.Value<double?>("rollback_tol_m") ?? FrozenMaxDispM;
            double tolM = Math.Min(FrozenMaxDispM, Math.Max(1e-9, reqTol));

            var liveSegsRaw = activeSketch.GetSketchSegments() as object[];
            var liveSegs = new List<ISketchSegment>();
            if (liveSegsRaw != null)
            {
                foreach (var o in liveSegsRaw)
                    if (o is ISketchSegment s) liveSegs.Add(s);
            }

            var eidMap = new Dictionary<string, ISketchSegment>(StringComparer.Ordinal);
            var eidsArr = intentObj["eids"] as JArray;
            if (eidsArr != null)
            {
                for (int i = 0; i < eidsArr.Count && i < liveSegs.Count; i++)
                {
                    string eid = eidsArr[i]?.Value<string>() ?? "";
                    if (!string.IsNullOrEmpty(eid)) eidMap[eid] = liveSegs[i];
                }
            }
            var originPt = FindSketchOriginPoint(modelDoc);
            var vsCache = new Dictionary<string, ISketchPoint>(StringComparer.Ordinal);
            bool hasVirtualSharp = intentJson.IndexOf("\"virtual_sharp\"", StringComparison.Ordinal) >= 0;
            if (hasVirtualSharp)
                WeldCoincidentLineEndpoints(modelDoc, liveSegs);
            int auxiliaryAdded = 0;

            var constraints = new List<JObject>();
            if (intentObj["constraints"] is JArray cArr)
            {
                foreach (var tok in cArr)
                    if (tok is JObject co) constraints.Add(co);
            }
            constraints.Sort((a, b) =>
                IntentConstraintPriority((a.Value<string>("type") ?? "").ToLowerInvariant())
                    .CompareTo(IntentConstraintPriority((b.Value<string>("type") ?? "").ToLowerInvariant())));

            int cAttempted = 0, cRetained = 0, cRolledBack = 0;
            var warnings = new List<string>();
            var rm = activeSketch.RelationManager;

            foreach (var con in constraints)
            {
                string ct = (con.Value<string>("type") ?? "").Trim().ToLowerInvariant();
                var refs = con["refs"] as JArray;
                if (string.IsNullOrEmpty(ct) || refs == null || refs.Count == 0) continue;
                cAttempted++;

                bool allPts = true;
                foreach (var rt in refs)
                {
                    string pr = (rt as JObject)?.Value<string>("point") ?? "whole";
                    if (pr == "whole") { allPts = false; break; }
                }

                string swCode = null;
                switch (ct)
                {
                    case "coincident":
                    case "point_on": swCode = "sgCOINCIDENT"; break;
                    case "horizontal": swCode = (refs.Count == 2 && allPts) ? "sgHORIZONTALPOINTS2D" : "sgHORIZONTAL2D"; break;
                    case "vertical": swCode = (refs.Count == 2 && allPts) ? "sgVERTICALPOINTS2D" : "sgVERTICAL2D"; break;
                    case "tangent": swCode = "sgTANGENT"; break;
                    case "parallel": swCode = "sgPARALLEL"; break;
                    case "perpendicular": swCode = "sgPERPENDICULAR"; break;
                    case "concentric": swCode = "sgCONCENTRIC"; break;
                    case "collinear": swCode = "sgCOLINEAR"; break;
                    case "midpoint": swCode = "sgATMIDDLE"; break;
                    case "symmetric": swCode = "sgSYMMETRIC"; break;
                    case "equal_length":
                    case "equal_radius":
                    case "equal": swCode = "sgSAMELENGTH"; break;
                    case "fix": swCode = "sgFIXED"; break;
                    default:
                        cRolledBack++;
                        continue;
                }

                var beforePts = SnapshotSketchPointCoords(activeSketch);
                int beforeCount;
                var beforeRelCounts = SnapshotSketchRelationFingerprints(rm, out beforeCount);
                var createdVsInItem = new List<KeyValuePair<string, ISketchPoint>>();
                int itemAux = 0;

                modelDoc.ClearSelection2(true);
                bool selOk = true;
                for (int ri = 0; ri < refs.Count; ri++)
                {
                    double rx, ry;
                    int ad;
                    if (!SelectIntentRef(modelDoc, eidMap, originPt, vsCache, createdVsInItem, refs[ri] as JObject, ri > 0, out rx, out ry, out ad))
                    {
                        selOk = false;
                        break;
                    }
                    itemAux += ad;
                }
                if (!selOk)
                {
                    foreach (var kv in createdVsInItem)
                    {
                        vsCache.Remove(kv.Key);
                        try
                        {
                            modelDoc.ClearSelection2(true);
                            if (kv.Value.Select4(false, null)) modelDoc.EditDelete();
                        }
                        catch { }
                    }
                    DeleteNewlyAddedRelations(rm, beforeRelCounts);
                    cRolledBack++;
                    warnings.Add($"WARNING=CONSTRAINT_ROLLED_BACK(type={ct},reason=select_failed)");
                    continue;
                }
                auxiliaryAdded += itemAux;

                try { modelDoc.SketchAddConstraints(swCode); }
                catch { }
                modelDoc.ClearSelection2(true);

                int afterCount;
                var afterRelCounts = SnapshotSketchRelationFingerprints(rm, out afterCount);
                bool relAdded = afterCount > beforeCount;
                if (!relAdded)
                {
                    foreach (var kv in afterRelCounts)
                    {
                        int bc = beforeRelCounts.TryGetValue(kv.Key, out var bVal) ? bVal : 0;
                        if (kv.Value > bc) { relAdded = true; break; }
                    }
                }
                string stAfter = SketchConstrainedStatusName(activeSketch);
                double maxDisp = MaxSketchPointDisplacement(beforePts, activeSketch);

                bool badAfter = stAfter == "over_defined" || stAfter == "no_solution" || stAfter == "invalid_solution" || maxDisp > tolM;
                if (badAfter)
                {
                    DeleteNewlyAddedRelations(rm, beforeRelCounts);
                    foreach (var kv in createdVsInItem)
                    {
                        vsCache.Remove(kv.Key);
                        try
                        {
                            modelDoc.ClearSelection2(true);
                            if (kv.Value.Select4(false, null)) modelDoc.EditDelete();
                        }
                        catch { }
                    }
                    auxiliaryAdded -= itemAux;
                    double residual = RestoreSketchPointCoords(modelDoc, activeSketch, beforePts);
                    cRolledBack++;
                    warnings.Add($"WARNING=CONSTRAINT_ROLLED_BACK(type={ct},status={stAfter},disp={maxDisp:G4})");
                    if (residual > tolM)
                        warnings.Add($"WARNING=CONSTRAINT_ROLLBACK_RESIDUAL(type={ct},residual={residual:G4})");
                }
                else if (relAdded)
                {
                    cRetained++;
                }
                else
                {
                    cRolledBack++;
                }
            }

            // 2) Driving dimensions inside single-item rollback sandbox
            int dAttempted = 0, dRetained = 0, dRolledBack = 0;
            var sketchFeat = activeSketch as IFeature;
            bool prevInputDimVal = _solidWorks.GetUserPreferenceToggle(
                (int)swUserPreferenceToggle_e.swInputDimValOnCreate);
            _solidWorks.SetUserPreferenceToggle(
                (int)swUserPreferenceToggle_e.swInputDimValOnCreate, false);
            try
            {
                if (intentObj["dimensions"] is JArray dArr)
                {
                    foreach (var tok in dArr)
                    {
                        if (!(tok is JObject dim)) continue;
                        string dt = (dim.Value<string>("type") ?? "").Trim().ToLowerInvariant();
                        double val = dim.Value<double?>("value") ?? 0.0;
                        var refs = dim["refs"] as JArray;
                        if (val <= 0.0 || refs == null || refs.Count == 0) continue;
                        dAttempted++;

                        var beforePts = SnapshotSketchPointCoords(activeSketch);
                        int beforeDimRelCount;
                        var beforeDimRels = SnapshotSketchRelationFingerprints(rm, out beforeDimRelCount);
                        var createdVsInDim = new List<KeyValuePair<string, ISketchPoint>>();
                        int dimAux = 0;
                        modelDoc.ClearSelection2(true);
                        bool selOk = true;
                        double sumX = 0.0, sumY = 0.0;
                        // Create any virtual_sharp points BEFORE clearing selection for final dimension pair.
                        var dimTargets = new List<Tuple<JObject, double, double>>();
                        for (int ri = 0; ri < refs.Count; ri++)
                        {
                            var rObj = refs[ri] as JObject;
                            if (rObj != null && rObj["virtual_sharp"] is JObject vsPre)
                            {
                                double rx, ry;
                                int ad;
                                if (!SelectIntentRef(modelDoc, eidMap, originPt, vsCache, createdVsInDim, rObj, false, out rx, out ry, out ad))
                                {
                                    selOk = false;
                                    break;
                                }
                                dimAux += ad;
                                dimTargets.Add(Tuple.Create(rObj, rx, ry));
                            }
                            else
                            {
                                dimTargets.Add(Tuple.Create(rObj, 0.0, 0.0));
                            }
                        }
                        if (selOk)
                        {
                            modelDoc.ClearSelection2(true);
                            for (int ri = 0; ri < refs.Count; ri++)
                            {
                                double rx, ry;
                                int ad;
                                if (!SelectIntentRef(modelDoc, eidMap, originPt, vsCache, createdVsInDim, refs[ri] as JObject, ri > 0, out rx, out ry, out ad))
                                {
                                    selOk = false;
                                    break;
                                }
                                dimAux += ad;
                                sumX += rx;
                                sumY += ry;
                            }
                        }
                        if (!selOk)
                        {
                            DeleteNewlyAddedRelations(rm, beforeDimRels);
                            foreach (var kv in createdVsInDim)
                            {
                                vsCache.Remove(kv.Key);
                                try
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (kv.Value.Select4(false, null)) modelDoc.EditDelete();
                                }
                                catch { }
                            }
                            dRolledBack++;
                            warnings.Add($"WARNING=DIMENSION_ROLLED_BACK(type={dt},reason=select_failed)");
                            continue;
                        }
                        auxiliaryAdded += dimAux;

                        double lx = sumX / refs.Count + 0.008;
                        double ly = sumY / refs.Count + 0.008;
                        if (dim["position"] is JArray posArr && posArr.Count >= 2)
                        {
                            lx = posArr[0].Value<double>();
                            ly = posArr[1].Value<double>();
                        }
                        var lm = SketchToModelPoint(activeSketch, lx, ly);

                        IDisplayDimension createdDd = null;
                        try
                        {
                            if (dt == "horizontal_distance")
                                createdDd = modelDoc.AddHorizontalDimension2(lm[0], lm[1], lm[2]) as IDisplayDimension;
                            else if (dt == "vertical_distance")
                                createdDd = modelDoc.AddVerticalDimension2(lm[0], lm[1], lm[2]) as IDisplayDimension;
                            else
                                createdDd = modelDoc.AddDimension2(lm[0], lm[1], lm[2]) as IDisplayDimension;
                        }
                        catch { }

                        if (createdDd == null)
                        {
                            DeleteNewlyAddedRelations(rm, beforeDimRels);
                            foreach (var kv in createdVsInDim)
                            {
                                vsCache.Remove(kv.Key);
                                try
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (kv.Value.Select4(false, null)) modelDoc.EditDelete();
                                }
                                catch { }
                            }
                            auxiliaryAdded -= dimAux;
                            dRolledBack++;
                            warnings.Add($"WARNING=DIMENSION_ROLLED_BACK(type={dt},reason=create_null)");
                            continue;
                        }

                        var swDim = createdDd.GetDimension2(0) as SolidWorks.Interop.sldworks.IDimension;
                        double origSysVal = swDim != null ? swDim.SystemValue : 0.0;
                        if (swDim != null)
                        {
                            double targetVal = val;
                            if (dt == "diameter" && Math.Abs(swDim.SystemValue * 2.0 - val) < 1e-5)
                                targetVal = val * 0.5;
                            else if (dt == "radius" && Math.Abs(swDim.SystemValue - 2.0 * val) < 1e-5)
                                targetVal = val * 2.0;
                            if (Math.Abs(swDim.SystemValue - targetVal) > 1e-9)
                            {
                                try { swDim.SystemValue = targetVal; } catch { }
                            }
                        }

                        string stAfter = SketchConstrainedStatusName(activeSketch);
                        double maxDisp = MaxSketchPointDisplacement(beforePts, activeSketch);
                        if (stAfter == "over_defined" || stAfter == "no_solution" || stAfter == "invalid_solution" || maxDisp > tolM)
                        {
                            try
                            {
                                if (swDim != null && Math.Abs(swDim.SystemValue - origSysVal) > 1e-12)
                                {
                                    try { swDim.SystemValue = origSysVal; } catch { }
                                }
                                modelDoc.ClearSelection2(true);
                                var ann = createdDd.GetAnnotation() as IAnnotation;
                                bool delSel = ann != null && ann.Select3(false, null);
                                if (!delSel && swDim != null && !string.IsNullOrEmpty(swDim.FullName))
                                    delSel = modelDoc.Extension.SelectByID2(swDim.FullName, "DIMENSION", 0, 0, 0, false, 0, null, 0);
                                if (delSel) modelDoc.EditDelete();
                            }
                            catch { }
                            DeleteNewlyAddedRelations(rm, beforeDimRels);
                            foreach (var kv in createdVsInDim)
                            {
                                vsCache.Remove(kv.Key);
                                try
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (kv.Value.Select4(false, null)) modelDoc.EditDelete();
                                }
                                catch { }
                            }
                            auxiliaryAdded -= dimAux;
                            double residual = RestoreSketchPointCoords(modelDoc, activeSketch, beforePts);
                            dRolledBack++;
                            warnings.Add($"WARNING=DIMENSION_ROLLED_BACK(type={dt},status={stAfter},disp={maxDisp:G4})");
                            if (residual > tolM)
                                warnings.Add($"WARNING=DIMENSION_ROLLBACK_RESIDUAL(type={dt},residual={residual:G4})");
                        }
                        else
                        {
                            dRetained++;
                        }
                        modelDoc.ClearSelection2(true);
                    }
                }
            }
            finally
            {
                _solidWorks.SetUserPreferenceToggle(
                    (int)swUserPreferenceToggle_e.swInputDimValOnCreate, prevInputDimVal);
            }

            string finalStatus = SketchConstrainedStatusName(activeSketch);
            var metrics = new JObject
            {
                ["sketch_status"] = finalStatus,
                ["is_fully_defined"] = finalStatus == "fully_defined",
                ["constraints_attempted"] = cAttempted,
                ["constraints_retained"] = cRetained,
                ["constraints_rolled_back"] = cRolledBack,
                ["dimensions_attempted"] = dAttempted,
                ["dimensions_retained"] = dRetained,
                ["dimensions_rolled_back"] = dRolledBack,
                ["auxiliary_added"] = auxiliaryAdded,
            };
            var featOut = new List<string>
            {
                $"sketch_status={finalStatus}",
                $"is_fully_defined={(finalStatus == "fully_defined").ToString().ToLowerInvariant()}",
                $"design_intent_metrics={metrics.ToString(Newtonsoft.Json.Formatting.None)}",
            };
            featOut.AddRange(warnings);
            var resp = new ExecutionResponse
            {
                OperationId = request.OperationId,
                Status = "COMPLETED",
                Verified = true,
                StateVersion = _guard.GetCurrentStateVersion() + 1,
                CadState = new CadState
                {
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    ActiveDocument = modelDoc.GetTitle(),
                    DocumentType = "PART",
                    ActiveSketch = activeSketchName,
                    Features = featOut,
                    Dimensions = new List<string>(),
                },
                Error = null,
            };
            _guard.RegisterCompleted(request.OperationId, resp);
            return resp;
        }

        public ExecutionResponse AddSketchConstraint(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var p = request.Params as JObject;
                string constraintType = p?.Value<string>("constraint_type");
                if (string.IsNullOrEmpty(constraintType))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "constraint_type is required (horizontal, vertical, coincident, parallel, perpendicular, tangent, equal, midpoint, concentric, collinear, fix, fully_define, auto_dimension).");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                var activeSketch = modelDoc.SketchManager.ActiveSketch;
                if (activeSketch == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_NOT_ACTIVE", "No active sketch. Call create_sketch or edit_sketch first.");

                string activeSketchName = (activeSketch as IFeature)?.Name ?? "Sketch";
                string ctNorm = constraintType.Trim().ToLowerInvariant();

                // Phase 8 Step 8.2: Two-stage sandboxed design-intent applier (single-item 1e-6 m rollback).
                if (ctNorm == "apply_sketch_intent")
                {
                    return ApplySketchIntentSandboxed(request, modelDoc, activeSketch, activeSketchName, p?.Value<string>("intent_json") ?? "");
                }

                // v0.9.14: Native SolidWorks FullyDefineSketch / AutoDimension across Front/Top/Right/offset planes.
                if (ctNorm == "fully_define" || ctNorm == "auto_dimension")
                {
                    bool useRelations = ctNorm == "fully_define";
                    modelDoc.ClearSelection2(true);
                    // Obtain the sketch origin EXTSKETCHPOINT dispatch object (works in EN/ZH/TR/etc. via
                    // OriginProfileFeature.Name or locale-independent coordinate pick at (0,0,0)).
                    object originRaw = null;
                    object originDatum = null;
                    try
                    {
                        var f = modelDoc.FirstFeature() as IFeature;
                        int g = 0;
                        string originName = null;
                        while (f != null && g++ < 200)
                        {
                            if (string.Equals(f.GetTypeName2(), "OriginProfileFeature", StringComparison.OrdinalIgnoreCase))
                            {
                                originName = f.Name;
                                break;
                            }
                            f = f.GetNextFeature() as IFeature;
                        }
                        bool gotOrig = false;
                        if (!string.IsNullOrEmpty(originName))
                        {
                            gotOrig = modelDoc.Extension.SelectByID2($"Point1@{originName}", "EXTSKETCHPOINT", 0, 0, 0, false, 0, null, 0)
                                   || modelDoc.Extension.SelectByID2($"点1@{originName}", "EXTSKETCHPOINT", 0, 0, 0, false, 0, null, 0);
                        }
                        if (!gotOrig)
                        {
                            gotOrig = modelDoc.Extension.SelectByID2("", "EXTSKETCHPOINT", 0, 0, 0, false, 0, null, 0);
                        }
                        if (gotOrig)
                        {
                            var sm = modelDoc.SelectionManager as ISelectionMgr;
                            originRaw = sm?.GetSelectedObject6(1, -1);
                            if (originRaw != null)
                                originDatum = new System.Runtime.InteropServices.DispatchWrapper(originRaw);
                            modelDoc.ClearSelection2(true);
                        }
                    }
                    catch { }
                    // ISketchManager.FullyDefineSketch(EntitiesToFullyDefine, UseRelations, RelationsToApply,
                    // UseDimensions, HorizontalDimScheme, HorizontalDatumDisp, VerticalDimScheme, VerticalDatumDisp,
                    // HorizontalDimPlacement, VerticalDimPlacement)
                    int fdsStatus = modelDoc.SketchManager.FullyDefineSketch(
                        true,
                        useRelations,
                        1023,
                        true,
                        1, originRaw ?? originDatum,
                        1, originRaw ?? originDatum,
                        1, 1);
                    string skStatus = SketchConstrainedStatusName(activeSketch);
                    // Fallback 1: if FullyDefineSketch still left translational DOFs, try AutoDimension2 with
                    // Mark=8 (swAutodimMarkOriginDatum) on the origin sketch point.
                    if (skStatus == "under_defined" && originRaw is ISketchPoint origPt)
                    {
                        try
                        {
                            modelDoc.ClearSelection2(true);
                            var sm2 = modelDoc.SelectionManager as ISelectionMgr;
                            var sd8 = sm2?.CreateSelectData();
                            if (sd8 != null) sd8.Mark = 8; // swAutodimMarkOriginDatum
                            if (origPt.Select4(false, sd8))
                            {
                                activeSketch.AutoDimension2(1, 1, 1, 1, 1);
                                skStatus = SketchConstrainedStatusName(activeSketch);
                            }
                        }
                        catch { }
                    }
                    // Fallback 2 (v0.13.2): if still under_defined (common in SW2024/SW2026 when FullyDefineSketch
                    // dimensions size but omits origin-to-profile X/Y location dims), explicitly anchor a
                    // representative sketch point (circle center or first segment start point) to the origin.
                    if (skStatus == "under_defined" && originRaw is ISketchPoint origPt2)
                    {
                        bool prevInputDimVal = _solidWorks.GetUserPreferenceToggle(
                            (int)swUserPreferenceToggle_e.swInputDimValOnCreate);
                        try
                        {
                            _solidWorks.SetUserPreferenceToggle(
                                (int)swUserPreferenceToggle_e.swInputDimValOnCreate, false);
                            ISketchPoint anchorPt = null;
                            var segsObj = activeSketch.GetSketchSegments() as object[];
                            if (segsObj != null)
                            {
                                // Prefer an arc/circle center point first, else first line start point
                                foreach (var sObj in segsObj)
                                {
                                    if (sObj is ISketchArc arc)
                                    {
                                        anchorPt = arc.GetCenterPoint2() as ISketchPoint;
                                        if (anchorPt != null) break;
                                    }
                                }
                                if (anchorPt == null)
                                {
                                    foreach (var sObj in segsObj)
                                    {
                                        if (sObj is ISketchLine ln)
                                        {
                                            anchorPt = ln.GetStartPoint2() as ISketchPoint;
                                            if (anchorPt != null) break;
                                        }
                                    }
                                }
                            }
                            if (anchorPt != null)
                            {
                                double ax = anchorPt.X;
                                double ay = anchorPt.Y;
                                if (Math.Abs(ax) < 1e-7 && Math.Abs(ay) < 1e-7)
                                {
                                    modelDoc.ClearSelection2(true);
                                    origPt2.Select4(false, null);
                                    anchorPt.Select4(true, null);
                                    modelDoc.SketchAddConstraints("sgCOINCIDENT");
                                }
                                else
                                {
                                    if (Math.Abs(ax) >= 1e-7)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        origPt2.Select4(false, null);
                                        anchorPt.Select4(true, null);
                                        double[] mp = SketchToModelPoint(activeSketch, ax * 0.5, ay - 0.015);
                                        modelDoc.AddHorizontalDimension2(mp[0], mp[1], mp[2]);
                                    }
                                    else
                                    {
                                        modelDoc.ClearSelection2(true);
                                        origPt2.Select4(false, null);
                                        anchorPt.Select4(true, null);
                                        modelDoc.SketchAddConstraints("sgVERTICALPOINTS2D");
                                    }
                                    if (Math.Abs(ay) >= 1e-7)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        origPt2.Select4(false, null);
                                        anchorPt.Select4(true, null);
                                        double[] mp = SketchToModelPoint(activeSketch, ax - 0.015, ay * 0.5);
                                        modelDoc.AddVerticalDimension2(mp[0], mp[1], mp[2]);
                                    }
                                    else
                                    {
                                        modelDoc.ClearSelection2(true);
                                        origPt2.Select4(false, null);
                                        anchorPt.Select4(true, null);
                                        modelDoc.SketchAddConstraints("sgHORIZONTALPOINTS2D");
                                    }
                                }
                                modelDoc.ClearSelection2(true);
                                skStatus = SketchConstrainedStatusName(activeSketch);
                            }
                        }
                        catch { }
                        finally
                        {
                            _solidWorks.SetUserPreferenceToggle(
                                (int)swUserPreferenceToggle_e.swInputDimValOnCreate, prevInputDimVal);
                        }
                    }
                    int relCount = 0;
                    try { relCount = activeSketch.RelationManager?.GetRelationsCount(0) ?? 0; } catch { }
                    bool isFullyDefined = skStatus == "fully_defined";
                    var fdFeatures = new List<string>
                    {
                        $"mode={ctNorm}",
                        $"fully_define_status={fdsStatus}",
                        $"sketch_status={skStatus}",
                        $"is_fully_defined={isFullyDefined.ToString().ToLowerInvariant()}",
                        $"constraint_count={relCount}"
                    };
                    if (ctNorm == "fully_define" && !isFullyDefined)
                    {
                        fdFeatures.Add($"WARNING=SKETCH_NOT_FULLY_DEFINED(status={skStatus})");
                    }
                    var responseFd = new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        CadState = new CadState
                        {
                            StateVersion = _guard.GetCurrentStateVersion() + 1,
                            ActiveDocument = modelDoc.GetTitle(),
                            DocumentType = "PART",
                            ActiveSketch = activeSketchName,
                            Features = fdFeatures,
                            Dimensions = new List<string>()
                        },
                        Error = null
                    };
                    _guard.RegisterCompleted(request.OperationId, responseFd);
                    return responseFd;
                }

                int entityIndex1 = p?.Value<int?>("entity_index1") ?? p?.Value<int?>("entity_index") ?? -1;
                int entityIndex2 = p?.Value<int?>("entity_index2") ?? -1;
                double? px1 = p?.Value<double?>("px1");
                double? py1 = p?.Value<double?>("py1");
                double? px2 = p?.Value<double?>("px2");
                double? py2 = p?.Value<double?>("py2");
                string entityType1 = p?.Value<string>("entity_type1") ?? "SKETCHSEGMENT";
                string entityType2 = p?.Value<string>("entity_type2") ?? "SKETCHSEGMENT";
                string entityName1 = (p?.Value<string>("entity_name1") ?? "").Trim();
                string entityName2 = (p?.Value<string>("entity_name2") ?? "").Trim();

                string swConstraintId;
                bool needsTwoEntities = false;
                switch (ctNorm)
                {
                    case "horizontal":          swConstraintId = "sgHORIZONTAL";    break;
                    case "vertical":            swConstraintId = "sgVERTICAL";      break;
                    case "fix":                 swConstraintId = "sgFIXED";         break;
                    case "fix_center":          swConstraintId = "sgFIXED";         break;
                    case "lock_arc_polar":      swConstraintId = "sgFIXED";         break;
                    case "anchor_to_ref_point": swConstraintId = "sgCOINCIDENT";    break;
                    case "coincident":          swConstraintId = "sgCOINCIDENT";    needsTwoEntities = true; break;
                    case "pierce":              swConstraintId = "sgPIERCE";        needsTwoEntities = true; break;
                    case "parallel":            swConstraintId = "sgPARALLEL";      needsTwoEntities = true; break;
                    case "perpendicular":       swConstraintId = "sgPERPENDICULAR"; needsTwoEntities = true; break;
                    case "tangent":             swConstraintId = "sgTANGENT";       needsTwoEntities = true; break;
                    case "equal":               swConstraintId = "sgSAMELENGTH";    needsTwoEntities = true; break;
                    case "midpoint":            swConstraintId = "sgATMIDDLE";      needsTwoEntities = true; break;
                    case "concentric":          swConstraintId = "sgCONCENTRIC";    needsTwoEntities = true; break;
                    case "collinear":           swConstraintId = "sgCOLINEAR";      needsTwoEntities = true; break;
                    default:
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "UNSUPPORTED_CONSTRAINT_TYPE",
                            $"constraint_type '{constraintType}' is not supported. Supported: horizontal, vertical, fix, fix_center, lock_arc_polar, anchor_to_ref_point, coincident, pierce, parallel, perpendicular, tangent, equal, midpoint, concentric, collinear, fully_define, auto_dimension.");
                }

                if (ctNorm == "lock_arc_polar")
                {
                    // RFC-003 (Profile 1.4.0) P0-A5-1: lock arc center + fixed polar rays along start/end radii
                    // so a single driving radius dimension controls R while center & angles remain invariant.
                    bool lockCenter = p?.Value<bool?>("lock_center") ?? true;
                    bool lockAngles = p?.Value<bool?>("lock_angles") ?? true;
                    int riP; double rdP, rmxP, rmyP; string ecP, emP;
                    var pArc = ResolveSketchSegment(activeSketch, entityIndex1, px1, py1, out riP, out rdP, out rmxP, out rmyP, out ecP, out emP) as ISketchArc;
                    if (pArc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "ENTITY_NOT_FOUND", $"lock_arc_polar requires an arc segment (entity_index1={entityIndex1}).");
                    var cPt = pArc.GetCenterPoint2() as ISketchPoint;
                    var sPt = pArc.GetStartPoint2() as ISketchPoint;
                    var ePt = pArc.GetEndPoint2() as ISketchPoint;
                    if (cPt == null || sPt == null || ePt == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "ENTITY_NOT_FOUND", "lock_arc_polar could not read arc center/start/end points.");
                    if (lockCenter)
                    {
                        modelDoc.ClearSelection2(true);
                        if (!cPt.Select4(false, null))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SELECTION_FAILED", "Could not select arc center point for lock_arc_polar.");
                        modelDoc.SketchAddConstraints("sgFIXED");
                    }
                    if (lockAngles)
                    {
                        double cx = cPt.X, cy = cPt.Y;
                        double sx = sPt.X, sy = sPt.Y;
                        double ex = ePt.X, ey = ePt.Y;
                        var smPolar = modelDoc.SketchManager;
                        bool prevAddToDb = smPolar.AddToDB;
                        ISketchSegment rayStart = null;
                        ISketchSegment rayEnd = null;
                        try
                        {
                            smPolar.AddToDB = true;
                            rayStart = smPolar.CreateLine(cx, cy, 0.0, cx + 2.0 * (sx - cx), cy + 2.0 * (sy - cy), 0.0);
                            rayEnd = smPolar.CreateLine(cx, cy, 0.0, cx + 2.0 * (ex - cx), cy + 2.0 * (ey - cy), 0.0);
                            if (rayStart != null) rayStart.ConstructionGeometry = true;
                            if (rayEnd != null) rayEnd.ConstructionGeometry = true;
                        }
                        finally
                        {
                            smPolar.AddToDB = prevAddToDb;
                        }
                        if (rayStart == null || rayEnd == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SKETCH_OPERATION_FAILED", "lock_arc_polar failed to create construction polar rays.");
                        modelDoc.ClearSelection2(true);
                        if (rayStart.Select4(false, null)) modelDoc.SketchAddConstraints("sgFIXED");
                        modelDoc.ClearSelection2(true);
                        if (rayEnd.Select4(false, null)) modelDoc.SketchAddConstraints("sgFIXED");
                        modelDoc.ClearSelection2(true);
                        if (sPt.Select4(false, null) && rayStart.Select4(true, null))
                            modelDoc.SketchAddConstraints("sgCOINCIDENT");
                        modelDoc.ClearSelection2(true);
                        if (ePt.Select4(false, null) && rayEnd.Select4(true, null))
                            modelDoc.SketchAddConstraints("sgCOINCIDENT");
                    }
                    modelDoc.ClearSelection2(true);
                    string pStatus = SketchConstrainedStatusName(activeSketch);
                    var respP = new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        CadState = new CadState
                        {
                            StateVersion = _guard.GetCurrentStateVersion() + 1,
                            ActiveDocument = modelDoc.GetTitle(),
                            DocumentType = "PART",
                            ActiveSketch = activeSketchName,
                            Features = new List<string> { $"sketch_status={pStatus}", $"lock_center={lockCenter.ToString().ToLowerInvariant()}", $"lock_angles={lockAngles.ToString().ToLowerInvariant()}" },
                            Dimensions = new List<string>()
                        },
                        Error = null
                    };
                    _guard.RegisterCompleted(request.OperationId, respP);
                    return respP;
                }

                if (ctNorm == "anchor_to_ref_point")
                {
                    // RFC-003 (Profile 1.4.0) P0-A5-2: tie sketch profile rigidly to an upstream DATUMPOINT
                    // so changing the driving curve regenerates attached profiles without drifting or disconnecting.
                    if (string.IsNullOrEmpty(entityName1))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "anchor_to_ref_point requires entity_name1 (DATUMPOINT name).");
                    double ax = px1 ?? 0.0, ay = py1 ?? 0.0;
                    var smAnc = modelDoc.SketchManager;
                    bool prevAddToDbAnc = smAnc.AddToDB;
                    ISketchPoint anchorPt = null;
                    try
                    {
                        smAnc.AddToDB = true;
                        anchorPt = smAnc.CreatePoint(ax, ay, 0.0);
                    }
                    finally
                    {
                        smAnc.AddToDB = prevAddToDbAnc;
                    }
                    if (anchorPt == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_OPERATION_FAILED", "anchor_to_ref_point failed to create sketch anchor point.");
                    modelDoc.ClearSelection2(true);
                    bool ancSel = anchorPt.Select4(false, null)
                        && modelDoc.Extension.SelectByID2(entityName1, "DATUMPOINT", 0, 0, 0, true, 0, null, 0);
                    if (!ancSel)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "ENTITY_NOT_FOUND", $"anchor_to_ref_point could not select DATUMPOINT '{entityName1}'.");
                    modelDoc.SketchAddConstraints("sgCOINCIDENT");

                    // Inspect non-construction segments to preserve rigid shape across associative rebuilds.
                    var segsObj = activeSketch.GetSketchSegments() as object[];
                    var solidSegs = new List<ISketchSegment>();
                    var solidArcs = new List<ISketchArc>();
                    var solidLines = new List<ISketchLine>();
                    if (segsObj != null)
                    {
                        foreach (var o in segsObj)
                        {
                            var seg = o as ISketchSegment;
                            if (seg == null || seg.ConstructionGeometry) continue;
                            solidSegs.Add(seg);
                            if (seg is ISketchArc a) solidArcs.Add(a);
                            else if (seg is ISketchLine l) solidLines.Add(l);
                        }
                    }

                    bool prevInputDimValAnc = _solidWorks.GetUserPreferenceToggle(
                        (int)swUserPreferenceToggle_e.swInputDimValOnCreate);
                    _solidWorks.SetUserPreferenceToggle(
                        (int)swUserPreferenceToggle_e.swInputDimValOnCreate, false);
                    string anchorMode = "point_only";
                    try
                    {
                        if (solidSegs.Count == 1 && solidArcs.Count == 1)
                        {
                            anchorMode = "single_arc";
                            var arc = solidArcs[0];
                            var aStart = arc.GetStartPoint2() as ISketchPoint;
                            var aEnd = arc.GetEndPoint2() as ISketchPoint;
                            var aCtr = arc.GetCenterPoint2() as ISketchPoint;
                            if (aStart != null && aEnd != null && aCtr != null)
                            {
                                double sx = aStart.X, sy = aStart.Y, ex = aEnd.X, ey = aEnd.Y;
                                double cx = aCtr.X, cy = aCtr.Y;
                                ISketchSegment chord = null;
                                ISketchSegment bis = null;
                                bool pDb = smAnc.AddToDB;
                                try
                                {
                                    smAnc.AddToDB = true;
                                    chord = smAnc.CreateLine(sx, sy, 0.0, ex, ey, 0.0);
                                    if (chord != null) chord.ConstructionGeometry = true;
                                    if (Math.Sqrt((cx - ax) * (cx - ax) + (cy - ay) * (cy - ay)) > 1e-6)
                                    {
                                        bis = smAnc.CreateLine(ax, ay, 0.0, cx, cy, 0.0);
                                        if (bis != null) bis.ConstructionGeometry = true;
                                    }
                                }
                                finally { smAnc.AddToDB = pDb; }

                                if (chord is ISketchLine chordLine)
                                {
                                    var cS = chordLine.GetStartPoint2() as ISketchPoint;
                                    var cE = chordLine.GetEndPoint2() as ISketchPoint;
                                    if (cS != null)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (cS.Select4(false, null) && aStart.Select4(true, null))
                                            modelDoc.SketchAddConstraints("sgCOINCIDENT");
                                    }
                                    if (cE != null)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (cE.Select4(false, null) && aEnd.Select4(true, null))
                                            modelDoc.SketchAddConstraints("sgCOINCIDENT");
                                    }
                                    if (Math.Abs(sy - ey) < 1e-6)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (chord.Select4(false, null)) modelDoc.SketchAddConstraints("sgHORIZONTAL");
                                    }
                                    else if (Math.Abs(sx - ex) < 1e-6)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (chord.Select4(false, null)) modelDoc.SketchAddConstraints("sgVERTICAL");
                                    }
                                    double mx = 0.5 * (sx + ex), my = 0.5 * (sy + ey);
                                    if (Math.Sqrt((ax - mx) * (ax - mx) + (ay - my) * (ay - my)) < 1e-5)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (anchorPt.Select4(false, null) && chord.Select4(true, null))
                                            modelDoc.SketchAddConstraints("sgATMIDDLE");
                                    }
                                    if (bis is ISketchLine bisLine)
                                    {
                                        var bS = bisLine.GetStartPoint2() as ISketchPoint;
                                        var bE = bisLine.GetEndPoint2() as ISketchPoint;
                                        if (bS != null)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            if (bS.Select4(false, null) && anchorPt.Select4(true, null))
                                                modelDoc.SketchAddConstraints("sgCOINCIDENT");
                                        }
                                        if (bE != null)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            if (bE.Select4(false, null) && aCtr.Select4(true, null))
                                                modelDoc.SketchAddConstraints("sgCOINCIDENT");
                                        }
                                        modelDoc.ClearSelection2(true);
                                        if (bis.Select4(false, null) && chord.Select4(true, null))
                                            modelDoc.SketchAddConstraints("sgPERPENDICULAR");
                                    }
                                    modelDoc.ClearSelection2(true);
                                    if (chord.Select4(false, null))
                                    {
                                        double[] lp = SketchToModelPoint(activeSketch, mx + 0.006, my + 0.006);
                                        modelDoc.AddDimension2(lp[0], lp[1], lp[2]);
                                    }
                                }
                                modelDoc.ClearSelection2(true);
                                if (((ISketchSegment)arc).Select4(false, null))
                                {
                                    double[] lpR = SketchToModelPoint(activeSketch, ax + 0.008, ay - 0.008);
                                    modelDoc.AddDimension2(lpR[0], lpR[1], lpR[2]);
                                }
                            }
                        }
                        else if (solidSegs.Count == 4 && solidLines.Count == 4)
                        {
                            anchorMode = "rectangle_4lines";
                            // Merge any duplicate corner sketch points first.
                            var pts = new List<ISketchPoint>();
                            foreach (var ln in solidLines)
                            {
                                var sp = ln.GetStartPoint2() as ISketchPoint;
                                var ep = ln.GetEndPoint2() as ISketchPoint;
                                if (sp != null) pts.Add(sp);
                                if (ep != null) pts.Add(ep);
                            }
                            var uniquePts = new List<ISketchPoint>();
                            foreach (var pt in pts)
                            {
                                ISketchPoint match = null;
                                foreach (var up in uniquePts)
                                {
                                    if (Math.Sqrt((pt.X - up.X) * (pt.X - up.X) + (pt.Y - up.Y) * (pt.Y - up.Y)) < 1e-6)
                                    { match = up; break; }
                                }
                                if (match == null) uniquePts.Add(pt);
                                else if (!ReferenceEquals(pt, match))
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (pt.Select4(false, null) && match.Select4(true, null))
                                        modelDoc.SketchAddConstraints("sgCOINCIDENT");
                                }
                            }
                            ISketchLine hSample = null, vSample = null;
                            foreach (var ln in solidLines)
                            {
                                var sp = ln.GetStartPoint2() as ISketchPoint;
                                var ep = ln.GetEndPoint2() as ISketchPoint;
                                if (sp == null || ep == null) continue;
                                var segL = (ISketchSegment)ln;
                                if (Math.Abs(sp.Y - ep.Y) < 1e-6)
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (segL.Select4(false, null)) modelDoc.SketchAddConstraints("sgHORIZONTAL");
                                    if (hSample == null) hSample = ln;
                                }
                                else if (Math.Abs(sp.X - ep.X) < 1e-6)
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (segL.Select4(false, null)) modelDoc.SketchAddConstraints("sgVERTICAL");
                                    if (vSample == null) vSample = ln;
                                }
                            }
                            if (uniquePts.Count == 4)
                            {
                                ISketchPoint c0 = uniquePts[0], cOpp = null;
                                double maxD = -1.0;
                                foreach (var up in uniquePts)
                                {
                                    double d = Math.Sqrt((up.X - c0.X) * (up.X - c0.X) + (up.Y - c0.Y) * (up.Y - c0.Y));
                                    if (d > maxD) { maxD = d; cOpp = up; }
                                }
                                if (cOpp != null)
                                {
                                    ISketchSegment diag = null;
                                    bool pDbR = smAnc.AddToDB;
                                    try
                                    {
                                        smAnc.AddToDB = true;
                                        diag = smAnc.CreateLine(c0.X, c0.Y, 0.0, cOpp.X, cOpp.Y, 0.0);
                                        if (diag != null) diag.ConstructionGeometry = true;
                                    }
                                    finally { smAnc.AddToDB = pDbR; }
                                    if (diag is ISketchLine diagLine)
                                    {
                                        var dS = diagLine.GetStartPoint2() as ISketchPoint;
                                        var dE = diagLine.GetEndPoint2() as ISketchPoint;
                                        if (dS != null)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            if (dS.Select4(false, null) && c0.Select4(true, null))
                                                modelDoc.SketchAddConstraints("sgCOINCIDENT");
                                        }
                                        if (dE != null)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            if (dE.Select4(false, null) && cOpp.Select4(true, null))
                                                modelDoc.SketchAddConstraints("sgCOINCIDENT");
                                        }
                                        double dmx = 0.5 * (c0.X + cOpp.X), dmy = 0.5 * (c0.Y + cOpp.Y);
                                        if (Math.Sqrt((ax - dmx) * (ax - dmx) + (ay - dmy) * (ay - dmy)) < 1e-5)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            if (anchorPt.Select4(false, null) && diag.Select4(true, null))
                                                modelDoc.SketchAddConstraints("sgATMIDDLE");
                                        }
                                    }
                                }
                            }
                            if (hSample != null)
                            {
                                var sp = hSample.GetStartPoint2() as ISketchPoint;
                                var ep = hSample.GetEndPoint2() as ISketchPoint;
                                modelDoc.ClearSelection2(true);
                                if (((ISketchSegment)hSample).Select4(false, null) && sp != null && ep != null)
                                {
                                    double[] lpH = SketchToModelPoint(activeSketch, 0.5 * (sp.X + ep.X), sp.Y + 0.006);
                                    modelDoc.AddDimension2(lpH[0], lpH[1], lpH[2]);
                                }
                            }
                            if (vSample != null)
                            {
                                var sp = vSample.GetStartPoint2() as ISketchPoint;
                                var ep = vSample.GetEndPoint2() as ISketchPoint;
                                modelDoc.ClearSelection2(true);
                                if (((ISketchSegment)vSample).Select4(false, null) && sp != null && ep != null)
                                {
                                    double[] lpV = SketchToModelPoint(activeSketch, sp.X + 0.006, 0.5 * (sp.Y + ep.Y));
                                    modelDoc.AddDimension2(lpV[0], lpV[1], lpV[2]);
                                }
                            }
                        }
                    }
                    finally
                    {
                        _solidWorks.SetUserPreferenceToggle(
                            (int)swUserPreferenceToggle_e.swInputDimValOnCreate, prevInputDimValAnc);
                    }
                    modelDoc.ClearSelection2(true);
                    string aStatus = SketchConstrainedStatusName(activeSketch);
                    var respA = new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        CadState = new CadState
                        {
                            StateVersion = _guard.GetCurrentStateVersion() + 1,
                            ActiveDocument = modelDoc.GetTitle(),
                            DocumentType = "PART",
                            ActiveSketch = activeSketchName,
                            Features = new List<string> { $"sketch_status={aStatus}", $"anchor_mode={anchorMode}" },
                            Dimensions = new List<string>()
                        },
                        Error = null
                    };
                    _guard.RegisterCompleted(request.OperationId, respA);
                    return respA;
                }

                if (ctNorm == "fix_center")
                {
                    int riC; double rdC, rmxC, rmyC; string ecC, emC;
                    var sArc = ResolveSketchSegment(activeSketch, entityIndex1, px1, py1, out riC, out rdC, out rmxC, out rmyC, out ecC, out emC) as ISketchArc;
                    var cPt = sArc?.GetCenterPoint2() as ISketchPoint;
                    if (cPt == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "ENTITY_NOT_FOUND", $"fix_center requires an arc/circle segment (entity_index1={entityIndex1}).");
                    modelDoc.ClearSelection2(true);
                    if (!cPt.Select4(false, null))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", "Could not select arc center point.");
                    modelDoc.SketchAddConstraints("sgFIXED");
                    string cStatus = SketchConstrainedStatusName(activeSketch);
                    var respC = new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        CadState = new CadState
                        {
                            StateVersion = _guard.GetCurrentStateVersion() + 1,
                            ActiveDocument = modelDoc.GetTitle(),
                            DocumentType = "PART",
                            ActiveSketch = activeSketchName,
                            Features = new List<string> { $"sketch_status={cStatus}" },
                            Dimensions = new List<string>()
                        },
                        Error = null
                    };
                    _guard.RegisterCompleted(request.OperationId, respC);
                    return respC;
                }

                bool hasRef1 = !string.IsNullOrEmpty(entityName1);
                bool hasRef2 = !string.IsNullOrEmpty(entityName2);
                if (!hasRef1 && entityIndex1 < 0 && (px1 == null || py1 == null))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "Either entity_index1 (>=0), entity_name1, or (px1, py1) is required.");
                if (needsTwoEntities && !hasRef2 && entityIndex2 < 0 && (px2 == null || py2 == null))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", $"constraint_type '{constraintType}' requires entity_index2 (>=0), entity_name2, or (px2, py2).");

                modelDoc.ClearSelection2(true);
                bool sel1;
                if (hasRef1)
                {
                    sel1 = modelDoc.Extension.SelectByID2(entityName1, entityType1, 0, 0, 0, false, 0, null, 0);
                }
                else if (entityIndex1 >= 0 || string.Equals(entityType1, "SKETCHSEGMENT", StringComparison.OrdinalIgnoreCase))
                {
                    int ri; double rd, rmx, rmy; string ec, em;
                    var s1 = ResolveSketchSegment(activeSketch, entityIndex1, px1, py1, out ri, out rd, out rmx, out rmy, out ec, out em);
                    if (s1 == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), ec, em);
                    sel1 = s1.Select4(false, null);
                }
                else if (string.Equals(entityType1, "EXTSKETCHPOINT", StringComparison.OrdinalIgnoreCase))
                {
                    sel1 = modelDoc.Extension.SelectByID2("", "EXTSKETCHPOINT", 0, 0, 0, false, 0, null, 0);
                }
                else
                {
                    var m1 = SketchToModelPoint(activeSketch, px1.Value, py1.Value);
                    sel1 = modelDoc.Extension.SelectByID2("", entityType1, m1[0], m1[1], m1[2], false, 0, null, 0);
                }
                if (!sel1)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "ENTITY_NOT_FOUND", $"Could not select first {entityType1} (entity_index1={entityIndex1}, entity_name1='{entityName1}', px1={px1}, py1={py1}).");

                if (needsTwoEntities)
                {
                    bool sel2;
                    if (hasRef2)
                    {
                        sel2 = modelDoc.Extension.SelectByID2(entityName2, entityType2, 0, 0, 0, true, 0, null, 0);
                    }
                    else if (entityIndex2 >= 0 || string.Equals(entityType2, "SKETCHSEGMENT", StringComparison.OrdinalIgnoreCase))
                    {
                        int ri2; double rd2, rmx2, rmy2; string ec2, em2;
                        var s2 = ResolveSketchSegment(activeSketch, entityIndex2, px2, py2, out ri2, out rd2, out rmx2, out rmy2, out ec2, out em2);
                        if (s2 == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), ec2, em2);
                        sel2 = s2.Select4(true, null);
                    }
                    else if (string.Equals(entityType2, "EXTSKETCHPOINT", StringComparison.OrdinalIgnoreCase))
                    {
                        sel2 = modelDoc.Extension.SelectByID2("", "EXTSKETCHPOINT", 0, 0, 0, true, 0, null, 0);
                    }
                    else
                    {
                        var m2 = SketchToModelPoint(activeSketch, px2.Value, py2.Value);
                        sel2 = modelDoc.Extension.SelectByID2("", entityType2, m2[0], m2[1], m2[2], true, 0, null, 0);
                    }
                    if (!sel2)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "ENTITY_NOT_FOUND", $"Could not select second {entityType2} (entity_index2={entityIndex2}, entity_name2='{entityName2}', px2={px2}, py2={py2}).");
                }

                modelDoc.SketchAddConstraints(swConstraintId);
                string finalStatus = SketchConstrainedStatusName(activeSketch);

                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = "PART",
                        ActiveSketch = activeSketchName,
                        Features = new List<string> { $"sketch_status={finalStatus}" },
                        Dimensions = new List<string>()
                    },
                    Error = null
                };

                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message);
            }
        }

        // -----------------------------------------------------------------------
        // M18 — edit_sketch
        // -----------------------------------------------------------------------
        public ExecutionResponse EditSketch(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var p = request.Params as JObject;
                string sketchName = p?.Value<string>("sketch_name");
                if (string.IsNullOrEmpty(sketchName))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "sketch_name is required (name of existing sketch feature, e.g. 'Sketch1').");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                if (modelDoc.SketchManager.ActiveSketch != null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_ALREADY_ACTIVE",
                        "A sketch is already active. Exit the current sketch first (call extrude_feature or close the sketch).");

                bool selected = modelDoc.Extension.SelectByID2(sketchName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                if (!selected)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_NOT_FOUND",
                        $"Sketch '{sketchName}' not found. Ensure the name matches exactly (e.g. 'Sketch1').");

                modelDoc.EditSketch();

                var activeSketch = modelDoc.SketchManager.ActiveSketch;
                if (activeSketch == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_EDIT_FAILED",
                        $"EditSketch() was called but no sketch became active. Ensure '{sketchName}' is a valid sketch feature.");

                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = "PART",
                        ActiveSketch = sketchName,
                        Features = new List<string>(),
                        Dimensions = new List<string>()
                    },
                    Error = null
                };

                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message);
            }
        }

        /// <summary>
        /// CreateFillet/CreateChamfer apply the corner to the model, but the new sketch segment
        /// isn't regenerated/painted until the user clicks in the view. EditRebuild3 (Ctrl+B)
        /// regenerates it, but exits the active sketch — so we re-enter edit mode on the same
        /// sketch by name. Net effect: the fillet/chamfer appears immediately and the user stays
        /// in the sketch.
        /// </summary>
        private void RegenerateSketchInPlace(IModelDoc2 modelDoc, string sketchName)
        {
            modelDoc.EditRebuild3();
            if (!string.IsNullOrEmpty(sketchName) && modelDoc.SketchManager.ActiveSketch == null)
            {
                modelDoc.ClearSelection2(true);
                if (modelDoc.Extension.SelectByID2(sketchName, "SKETCH", 0, 0, 0, false, 0, null, 0))
                    modelDoc.EditSketch();
                modelDoc.ClearSelection2(true);
            }
            modelDoc.GraphicsRedraw2();
        }
    }
}
