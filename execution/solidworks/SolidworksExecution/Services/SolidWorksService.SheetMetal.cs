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
    // SolidWorksService partial: sheet-metal features (base/edge flange, sketched bend, flat pattern) and their edge selection.
    public partial class SolidWorksService
    {

        // -----------------------------------------------------------------------
        // M22 — sheet_metal_feature
        // -----------------------------------------------------------------------
        private static List<IEdge> CollectSolidEdges(IModelDoc2 modelDoc)
        {
            var result = new List<IEdge>();
            var partDoc = modelDoc as IPartDoc;
            var bodies = partDoc?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
            if (bodies == null) return result;
            foreach (var b in bodies)
            {
                var body = b as IBody2;
                var edges = body?.GetEdges() as object[];
                if (edges == null) continue;
                foreach (var e in edges) if (e is IEdge ed) result.Add(ed);
            }
            return result;
        }

        private static List<IFace2> CollectSolidFaces(IModelDoc2 modelDoc)
        {
            var result = new List<IFace2>();
            var partDoc = modelDoc as IPartDoc;
            var bodies = partDoc?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
            if (bodies == null) return result;
            foreach (var b in bodies)
            {
                var body = b as IBody2;
                var faces = body?.GetFaces() as object[];
                if (faces == null) continue;
                foreach (var f in faces) if (f is IFace2 fc) result.Add(fc);
            }
            return result;
        }

        public ExecutionResponse SheetMetalFeature(ToolRequest request)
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
                string featureType = (p?.Value<string>("feature_type") ?? "").ToLowerInvariant();

                if (featureType != "base_flange" && featureType != "edge_flange" && featureType != "flat_pattern"
                    && featureType != "sketched_bend" && featureType != "edge_flange_sketch"
                    && featureType != "edge_flange_finish" && featureType != "hem"
                    && featureType != "miter_flange" && featureType != "closed_corner"
                    && featureType != "convert_to_sheet_metal")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "feature_type is required: 'base_flange', 'edge_flange', 'edge_flange_sketch', 'edge_flange_finish', 'hem', 'flat_pattern', 'sketched_bend', 'miter_flange', 'closed_corner', or 'convert_to_sheet_metal'.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                var featureMgr = modelDoc.FeatureManager;
                IFeature feature = null;

                if (featureType == "base_flange")
                {
                    double thickness = p?.Value<double?>("thickness") ?? 0.001;
                    double bendRadius = p?.Value<double?>("bend_radius") ?? thickness;
                    double kFactor = p?.Value<double?>("k_factor") ?? 0.5;
                    double width = p?.Value<double?>("width") ?? 0.0;
                    bool midPlane = p?.Value<bool?>("mid_plane") ?? false;
                    if (width < 0.0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "base_flange width must be >= 0 meters.");
                    if (midPlane && width <= 0.0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "base_flange mid_plane=true requires width > 0 (open-profile extrusion width).");

                    // Base flange needs the profile sketch SELECTED. After exiting a sketch nothing is
                    // selected, so InsertSheetMetalBaseFlange2 had no profile and returned null. Capture the
                    // active sketch name before exiting, then re-select it by name (mirrors revolve/sweep,
                    // ADR-011/012). See ADR-015.
                    // A closed-profile base flange (flat tab) needs the WHOLE closed sketch contour selected,
                    // not a single segment (selecting one segment makes SW treat it as an open profile, which
                    // needs ExtrudeDist1 > 0 and otherwise returns null). Capture the active sketch name, exit
                    // the sketch, then select the sketch FEATURE by name (the whole contour). Runs on STA (P0.1).
                    string baseProfileName = (modelDoc.SketchManager.ActiveSketch as IFeature)?.Name;
                    if (modelDoc.SketchManager.ActiveSketch != null)
                        modelDoc.SketchManager.InsertSketch(true);
                    modelDoc.ClearSelection2(true);
                    if (!string.IsNullOrEmpty(baseProfileName))
                        modelDoc.Extension.SelectByID2(baseProfileName, "SKETCH", 0, 0, 0, false, 0, null, 0);

                    // InsertSheetMetalBaseFlange2 signature:
                    // (Thickness, ThickenDir, Radius, ExtrudeDist1, ExtrudeDist2, FlipExtruDir,
                    //  EndCondition1, EndCondition2, DirToUse, CustomBendAllowance PCBA,
                    //  UseDefaultRelief, ReliefType, ReliefWidth, ReliefDepth, ReliefRatio,
                    //  UseReliefRatio, Merge, UseFeatScope, UseAutoSelect)
                    // The legacy InsertSheetMetalBaseFlange2 returned null on SW2026 even with a correctly
                    // selected closed contour on the STA thread (verified live). The modern, reliable pattern
                    // is CreateDefinition (gives a pre-populated IBaseFlangeFeatureData) → set params →
                    // CreateFeature, with the closed sketch contour selected. (ADR-015/016)
                    var bfData = featureMgr.CreateDefinition((int)swFeatureNameID_e.swFmBaseFlange) as IBaseFlangeFeatureData;
                    if (bfData == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SHEET_METAL_FAILED", "CreateDefinition(swFmBaseFlange) returned null.");

                    bfData.OverrideThickness = true;
                    bfData.Thickness = thickness;
                    // Thickness DIRECTION matters for reproduction: a wrong side puts every downstream
                    // bend-sketch plane off the sheet — and the flags also define the intrinsic sheet
                    // orientation bend directions fold against, so REPRODUCE THE ORIGINAL'S OWN FLAGS
                    // (the base_flange reader reports them) rather than deriving from face positions
                    // alone (4-1's symmetric blank was B-rep-identical to a reversed t/2 one, but bends
                    // folded mirrored). Empirically (probe 2026-07-07): ReverseThickness alone had NO
                    // effect on a CLOSED profile — the blank is an extrusion there and ReverseDirection
                    // flips its side; set both so open profiles follow too.
                    bool revThick = p?.Value<bool?>("reverse_thickness") ?? false;
                    bfData.ReverseThickness = revThick;
                    bfData.ReverseDirection = revThick;
                    // Symmetric = material grows BOTH ways off the sketch plane (±t/2), like a mid-plane
                    // extrude. 4-1's original blank is symmetric (sheet z ∈ [−t/2, +t/2]) with NO reverse
                    // flags — and the intrinsic sheet orientation those flags define is what downstream
                    // bend directions are measured against, so reproduce the ORIGINAL's exact config.
                    if (p?.Value<bool?>("symmetric_thickness") == true)
                        bfData.SymmetricThickness = true;
                    bfData.OverrideRadius = true;
                    bfData.BendRadius = bendRadius;
                    bfData.OverrideKFactor = true;
                    bfData.KFactor = kFactor;
                    // v0.2.6 (#4): explicit open-profile extrusion width (meters), avoiding SW's 1 mm default.
                    // Note: D1OffsetType uses swFlangeOffsetTypes_e (Blind=1, MidPlane=5), NOT swEndConditions_e!
                    if (width > 0.0)
                    {
                        bfData.D1EndConditionType = (int)(midPlane
                            ? swEndConditions_e.swEndCondMidPlane
                            : swEndConditions_e.swEndCondBlind);
                        bfData.D1OffsetType = (int)(midPlane
                            ? swFlangeOffsetTypes_e.swFlangeOffsetMidPlane
                            : swFlangeOffsetTypes_e.swFlangeOffsetBlind);
                        bfData.D1EndConditionDistance = width;
                        bfData.D1OffsetDistance = width;
                    }
                    else
                    {
                        // v0.27.2 (N19): Avoid inheriting stale session/template defaults from
                        // CreateDefinition when width is omitted on open-profile base_flange.
                        bfData.D1EndConditionType = (int)swEndConditions_e.swEndCondBlind;
                        bfData.D1OffsetType = (int)swFlangeOffsetTypes_e.swFlangeOffsetBlind;
                        bfData.D1EndConditionDistance = 0.001;
                        bfData.D1OffsetDistance = 0.001;
                    }

                    feature = featureMgr.CreateFeature(bfData) as IFeature;
                }
                else if (featureType == "edge_flange")
                {
                    // v0.2.8: Upgraded edge_flange — supports multi-edge mitered flanges (`edge_indices`),
                    // explicit `bend_radius`, `bend_position`, `gap_distance`, `flip`, and custom relief,
                    // while remaining 100% backward compatible with single-edge callers.
                    double flangeLength = p?.Value<double?>("flange_length") ?? 0.02;
                    double angleDeg = p?.Value<double?>("angle") ?? 90.0;
                    double angleRad = angleDeg * Math.PI / 180.0;
                    bool efFlip = p?.Value<bool?>("flip") ?? false;
                    double? reqRadius = p?.Value<double?>("bend_radius");
                    bool useDefRadius = p?.Value<bool?>("use_default_radius") ?? !(reqRadius.HasValue && reqRadius.Value > 0.0);
                    double efRadius = (reqRadius.HasValue && reqRadius.Value > 0.0) ? reqRadius.Value : 0.0;
                    double? reqGap = p?.Value<double?>("gap_distance");

                    string efPosStr = (p?.Value<string>("bend_position") ?? "material_inside").ToLowerInvariant();
                    int efPos = ParseFlangePosition(efPosStr);
                    string efLenTypeStr = (p?.Value<string>("length_type") ?? "").ToLowerInvariant();
                    int? efDimType = string.IsNullOrEmpty(efLenTypeStr) ? (int?)null : ParseFlangeDimType(efLenTypeStr);

                    string reliefStr = (p?.Value<string>("relief_type") ?? "").ToLowerInvariant();
                    double? reqReliefRatio = p?.Value<double?>("relief_ratio");
                    double? reqReliefWidth = p?.Value<double?>("relief_width");
                    double? reqReliefDepth = p?.Value<double?>("relief_depth");
                    bool hasExplicitRelief = !string.IsNullOrEmpty(reliefStr) || reqReliefRatio.HasValue || reqReliefWidth.HasValue || reqReliefDepth.HasValue;
                    bool useDefRelief = p?.Value<bool?>("use_default_relief") ?? !hasExplicitRelief;
                    int reliefType = ParseReliefType(reliefStr);
                    double reliefRatio = reqReliefRatio ?? 0.5;
                    double reliefW = reqReliefWidth ?? 0.001;
                    double reliefD = reqReliefDepth ?? 0.001;
                    bool useReliefRatioFlag = reqReliefRatio.HasValue || !(reqReliefWidth.HasValue || reqReliefDepth.HasValue);

                    var flangeEdges = SelectFlangeEdges(modelDoc, p,
                        p?.Value<double?>("ex"), p?.Value<double?>("ey"), p?.Value<double?>("ez"),
                        out string efSimpleEdgeErr);
                    if (flangeEdges == null || flangeEdges.Count == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "EDGE_NOT_FOUND", efSimpleEdgeErr);

                    // Edge flange is a TWO-step API: (1) IModelDoc2.InsertSketchForEdgeFlange generates the
                    // default flange profile sketch on EACH selected edge, then (2) InsertSheetMetalEdgeFlange2
                    // consumes the edge array + sketch array (multi-edge automatically miters corners!).
                    var efSketches = new List<Feature>();
                    foreach (var fe in flangeEdges)
                    {
                        var sk = modelDoc.InsertSketchForEdgeFlange(fe, angleRad, efFlip) as IFeature;
                        ExecLog.Write($"edge_flange: InsertSketchForEdgeFlange -> {(sk == null ? "NULL" : sk.Name)} flip={efFlip}");
                        if (modelDoc.SketchManager.ActiveSketch != null)
                            modelDoc.SketchManager.InsertSketch(true);
                        if (sk == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SHEET_METAL_FAILED",
                                "InsertSketchForEdgeFlange returned null for one of the selected edges. Ensure all edges are straight sheet-metal boundary edges.");
                        efSketches.Add((Feature)sk);
                    }

                    int boolOpts = useReliefRatioFlag ? (int)swInsertEdgeFlangeOptions_e.swInsertEdgeFlangeUseReliefRatio : 0;
                    if (useDefRadius)
                        boolOpts |= (int)swInsertEdgeFlangeOptions_e.swInsertEdgeFlangeUseDefaultRadius;
                    if (useDefRelief)
                        boolOpts |= (int)swInsertEdgeFlangeOptions_e.swInsertEdgeFlangeUseDefaultRelief;
                    if (efFlip)
                        boolOpts |= (int)swInsertEdgeFlangeOptions_e.swInsertEdgeFlangeFlipDir;

                    // Re-select all edges via entity objects before creating the flange feature.
                    modelDoc.ClearSelection2(true);
                    for (int ei = 0; ei < flangeEdges.Count; ei++)
                        (flangeEdges[ei] as IEntity)?.Select4(ei > 0, null);

                    // SolidWorks C# COM marshaling requires DispatchWrapper[] for multi-element Object arrays
                    // passed to InsertSheetMetalEdgeFlange2(FlangeEdges, SketchFeats, ...).
                    var edgeWrappers = new DispatchWrapper[flangeEdges.Count];
                    var sketchWrappers = new DispatchWrapper[efSketches.Count];
                    for (int ei = 0; ei < flangeEdges.Count; ei++)
                    {
                        edgeWrappers[ei] = new DispatchWrapper(flangeEdges[ei]);
                        sketchWrappers[ei] = new DispatchWrapper(efSketches[ei]);
                    }

                    feature = featureMgr.InsertSheetMetalEdgeFlange2(
                        edgeWrappers, sketchWrappers,
                        boolOpts, angleRad, efRadius,
                        efPos,
                        flangeLength,
                        reliefType,
                        reliefRatio, reliefW, reliefD, 0, null) as IFeature;
                    ExecLog.Write($"edge_flange: InsertSheetMetalEdgeFlange2 edges={flangeEdges.Count} pos={efPos} defRad={useDefRadius} rad={efRadius} flip={efFlip} -> {(feature == null ? "NULL" : feature.Name)}");

                    // Fallback for multi-edge: if one-shot array call returned null, create on edge[0] and AddEdges(1..N-1).
                    if (feature == null && flangeEdges.Count > 1)
                    {
                        modelDoc.ClearSelection2(true);
                        (flangeEdges[0] as IEntity)?.Select4(false, null);
                        feature = featureMgr.InsertSheetMetalEdgeFlange2(
                            new DispatchWrapper[] { edgeWrappers[0] },
                            new DispatchWrapper[] { sketchWrappers[0] },
                            boolOpts, angleRad, efRadius,
                            efPos, flangeLength, reliefType,
                            reliefRatio, reliefW, reliefD, 0, null) as IFeature;
                        if (feature != null)
                        {
                            var efDefAdd = feature.GetDefinition() as IEdgeFlangeFeatureData;
                            if (efDefAdd != null && efDefAdd.AccessSelections(modelDoc, null))
                            {
                                if (efDimType.HasValue)
                                    efDefAdd.OffsetDimType = efDimType.Value;
                                efDefAdd.OffsetDistance = flangeLength;
                                if (reqGap.HasValue)
                                    efDefAdd.GapDistance = reqGap.Value;
                                if (!useDefRelief)
                                {
                                    try { efDefAdd.UseDefaultBendRelief = false; } catch { }
                                    try { efDefAdd.AutoReliefType = reliefType; } catch { }
                                    if (reqReliefRatio.HasValue)
                                    {
                                        try { efDefAdd.UseReliefRatio = true; efDefAdd.ReliefRatio = reliefRatio; } catch { }
                                    }
                                    else if (reqReliefWidth.HasValue || reqReliefDepth.HasValue)
                                    {
                                        try { efDefAdd.UseReliefRatio = false; } catch { }
                                        if (reqReliefWidth.HasValue) try { efDefAdd.ReliefWidth = reqReliefWidth.Value; } catch { }
                                        if (reqReliefDepth.HasValue) try { efDefAdd.ReliefDepth = reqReliefDepth.Value; } catch { }
                                    }
                                }
                                var restEdges = new DispatchWrapper[flangeEdges.Count - 1];
                                var restSketches = new DispatchWrapper[efSketches.Count - 1];
                                for (int ei = 1; ei < flangeEdges.Count; ei++)
                                {
                                    restEdges[ei - 1] = edgeWrappers[ei];
                                    restSketches[ei - 1] = sketchWrappers[ei];
                                }
                                // Prefer null SketchArray first so SW auto-links all added edges to OffsetDistance;
                                // fall back to explicit restSketches if SW requires sketches.
                                int addRc = efDefAdd.AddEdges(restEdges, null);
                                if (addRc != 0)
                                    addRc = efDefAdd.AddEdges(restEdges, restSketches);
                                bool addMod = feature.ModifyDefinition(efDefAdd, modelDoc, null);
                                ExecLog.Write($"edge_flange: fallback AddEdges count={restEdges.Length} rc={addRc} mod={addMod}");
                            }
                        }
                    }

                    // Force the requested flange length (and optional corner gap_distance) via
                    // AccessSelections -> ModifyDefinition since profile sketches carry a small default length.
                    if (feature != null)
                    {
                        var efDef = feature.GetDefinition() as IEdgeFlangeFeatureData;
                        if (efDef != null)
                        {
                            bool acc = efDef.AccessSelections(modelDoc, null);
                            ExecLog.Write($"edge_flange: pre-modify OffsetType={efDef.OffsetType} OffsetDimType={efDef.OffsetDimType} OffsetDistance={efDef.OffsetDistance} acc={acc}");
                            if (efDimType.HasValue)
                                efDef.OffsetDimType = efDimType.Value;
                            efDef.OffsetDistance = flangeLength;
                            if (reqGap.HasValue)
                                efDef.GapDistance = reqGap.Value;
                            if (!useDefRelief)
                            {
                                try { efDef.UseDefaultBendRelief = false; } catch { }
                                try { efDef.AutoReliefType = reliefType; } catch { }
                                if (reqReliefRatio.HasValue)
                                {
                                    try { efDef.UseReliefRatio = true; efDef.ReliefRatio = reliefRatio; } catch { }
                                }
                                else if (reqReliefWidth.HasValue || reqReliefDepth.HasValue)
                                {
                                    try { efDef.UseReliefRatio = false; } catch { }
                                    if (reqReliefWidth.HasValue) try { efDef.ReliefWidth = reqReliefWidth.Value; } catch { }
                                    if (reqReliefDepth.HasValue) try { efDef.ReliefDepth = reqReliefDepth.Value; } catch { }
                                }
                            }
                            bool mod = feature.ModifyDefinition(efDef, modelDoc, null);
                            ExecLog.Write($"edge_flange: ModifyDefinition len={flangeLength} dimType={efDimType} gap={reqGap} -> mod={mod}");
                        }
                    }

                    // Commit the geometry so analyze_model/verify_state read the rebuilt body.
                    if (feature != null)
                        modelDoc.EditRebuild3();
                }
                else if (featureType == "hem")
                {
                    // v0.2.8: Sheet-metal Hem (褶边) via IFeatureManager.InsertSheetMetalHem2.
                    // Supports multi-edge mitered hems (`edge_indices`) and all 4 hem types:
                    // closed (length), open (length + gap), tear_drop (angle + radius), rolled (angle + radius).
                    string hemTypeStr = (p?.Value<string>("hem_type") ?? "closed").ToLowerInvariant();
                    int hemType;
                    switch (hemTypeStr)
                    {
                        case "open": hemType = (int)swHemTypes_e.swHemTypeOpen; break;
                        case "tear_drop":
                        case "teardrop": hemType = (int)swHemTypes_e.swHemTypeTearDrop; break;
                        case "rolled": hemType = (int)swHemTypes_e.swHemTypeRolled; break;
                        default: hemType = (int)swHemTypes_e.swHemTypeClosed; break;
                    }
                    string hemPosStr = (p?.Value<string>("bend_position") ?? "material_inside").ToLowerInvariant();
                    int hemPos = (hemPosStr == "bend_outside" || hemPosStr == "outside")
                        ? (int)swHemPositionTypes_e.swHemPositionTypeOutside
                        : (int)swHemPositionTypes_e.swHemPositionTypeInside;
                    bool hemFlip = p?.Value<bool?>("flip") ?? false;
                    double hemLen = p?.Value<double?>("flange_length") ?? p?.Value<double?>("length") ?? 0.01;
                    double hemGap = p?.Value<double?>("gap_distance") ?? 0.001;
                    double hemAngleDeg = p?.Value<double?>("angle") ?? (hemType == (int)swHemTypes_e.swHemTypeTearDrop ? 225.0 : 180.0);
                    double hemAngleRad = hemAngleDeg * Math.PI / 180.0;
                    double hemRad = p?.Value<double?>("bend_radius") ?? 0.002;
                    double hemMiterGap = p?.Value<double?>("miter_gap") ?? 0.0002;

                    string reliefStr = (p?.Value<string>("relief_type") ?? "").ToLowerInvariant();
                    double? reqReliefRatio = p?.Value<double?>("relief_ratio");
                    double? reqReliefWidth = p?.Value<double?>("relief_width");
                    double? reqReliefDepth = p?.Value<double?>("relief_depth");
                    bool hasExplicitRelief = !string.IsNullOrEmpty(reliefStr) || reqReliefRatio.HasValue || reqReliefWidth.HasValue || reqReliefDepth.HasValue;
                    bool useDefRelief = p?.Value<bool?>("use_default_relief") ?? !hasExplicitRelief;
                    int reliefType = ParseReliefType(reliefStr);
                    double reliefRatio = reqReliefRatio ?? 0.5;
                    double reliefW = reqReliefWidth ?? 0.001;
                    double reliefD = reqReliefDepth ?? 0.001;
                    bool useReliefRatioFlag = reqReliefRatio.HasValue || !(reqReliefWidth.HasValue || reqReliefDepth.HasValue);

                    var hemEdges = SelectFlangeEdges(modelDoc, p,
                        p?.Value<double?>("ex"), p?.Value<double?>("ey"), p?.Value<double?>("ez"),
                        out string hemEdgeErr);
                    if (hemEdges == null || hemEdges.Count == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "EDGE_NOT_FOUND", hemEdgeErr);

                    modelDoc.ClearSelection2(true);
                    for (int ei = 0; ei < hemEdges.Count; ei++)
                        (hemEdges[ei] as IEntity)?.Select4(ei > 0, null);

                    feature = featureMgr.InsertSheetMetalHem2(
                        hemType, hemPos, hemFlip,
                        hemLen, hemGap, hemAngleRad, hemRad, hemMiterGap,
                        null, useDefRelief, reliefType, 0, true, reliefRatio, 0.001, 0.001) as IFeature;
                    ExecLog.Write($"hem: InsertSheetMetalHem2 type={hemTypeStr} edges={hemEdges.Count} pos={hemPos} flip={hemFlip} len={hemLen} gap={hemGap} ang={hemAngleDeg} rad={hemRad} -> {(feature == null ? "NULL" : feature.Name)}");
                    if (feature != null)
                        modelDoc.EditRebuild3();
                }
                else if (featureType == "edge_flange_sketch")
                {
                    // STEP 1 of the CUSTOM-PROFILE edge flange (SW's documented flow: generate the
                    // edge-linked profile sketch, EDIT it, create the flange from it — an arbitrary
                    // user sketch is NOT accepted by the flange API). Selects the attach edge, calls
                    // InsertSketchForEdgeFlange, optionally CLEARS the generated default profile, and
                    // leaves the sketch ACTIVE, echoing its MEASURED frame exactly like create_sketch:
                    // the generated sketch's frame is unpredictable, so the caller (IR compiler)
                    // MUST transform the original profile's 2D coordinates into it (IR-ADR-010).
                    double? esx = p?.Value<double?>("ex");
                    double? esy = p?.Value<double?>("ey");
                    double? esz = p?.Value<double?>("ez");
                    double esAngleDeg = p?.Value<double?>("angle") ?? 90.0;
                    bool esFlip = p?.Value<bool?>("flip") ?? false;
                    bool esClear = p?.Value<bool?>("clear_profile") ?? true;
                    var esEdge = SelectFlangeEdge(modelDoc, p, esx, esy, esz, out string esEdgeErr);
                    if (esEdge == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "EDGE_NOT_FOUND", esEdgeErr);

                    var genSketch = modelDoc.InsertSketchForEdgeFlange(esEdge, esAngleDeg * Math.PI / 180.0, esFlip) as IFeature;
                    var esActive = modelDoc.SketchManager.ActiveSketch;
                    ExecLog.Write($"edge_flange_sketch: InsertSketchForEdgeFlange -> {(genSketch == null ? "NULL" : genSketch.Name)} flip={esFlip} active={(esActive != null)}");
                    if (genSketch == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SHEET_METAL_FAILED",
                            "InsertSketchForEdgeFlange returned null. Verify the edge is a straight sheet-metal edge (a LONG boundary edge of a sheet face, not a thickness edge).");
                    if (esActive == null)
                    {
                        // InsertSketchForEdgeFlange creates the sketch but (live-proven 2026-07-07)
                        // does NOT leave it in edit mode — open it explicitly so the caller can draw.
                        modelDoc.ClearSelection2(true);
                        modelDoc.Extension.SelectByID2(genSketch.Name, "SKETCH", 0, 0, 0, false, 0, null, 0);
                        modelDoc.EditSketch();
                        esActive = modelDoc.SketchManager.ActiveSketch;
                        ExecLog.Write($"edge_flange_sketch: EditSketch({genSketch.Name}) -> active={(esActive != null)}");
                    }
                    if (esActive == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SHEET_METAL_FAILED",
                            $"Generated profile sketch '{genSketch.Name}' could not be opened for edit.");

                    if (esClear)
                    {
                        // Wipe the generated default profile (a rectangle spanning the edge) so the
                        // caller can draw the ORIGINAL's custom profile via add_sketch_entity.
                        var esSegs = esActive.GetSketchSegments() as object[];
                        modelDoc.ClearSelection2(true);
                        int marked = 0;
                        if (esSegs != null)
                            foreach (var o in esSegs)
                            {
                                var ss = o as ISketchSegment;
                                if (ss != null && ss.Select4(true, null)) marked++;
                            }
                        if (marked > 0) modelDoc.EditDelete();
                        ExecLog.Write($"edge_flange_sketch: cleared {marked} generated segments");
                    }

                    object esFrameEcho = null;
                    try { esFrameEcho = ReadSketchPlane(esActive); } catch { }
                    var esResp = new ExecutionResponse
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
                            ActiveSketch = genSketch.Name,
                            Features = new List<string>(),
                            Dimensions = new List<string>()
                        },
                        ResultGeometry = esFrameEcho,
                        Error = null
                    };
                    _guard.RegisterCompleted(request.OperationId, esResp);
                    return esResp;
                }
                else if (featureType == "edge_flange_finish")
                {
                    // STEP 2: the ACTIVE (edited) profile sketch + the SAME edge -> InsertSheetMetalEdgeFlange2.
                    // The custom profile itself defines the flange outline and length, so unlike the
                    // default-profile path there is NO OffsetDistance override afterwards. Radius and
                    // position replay the ORIGINAL's values (the analyze_model(features) edge_flange block).
                    double? efx = p?.Value<double?>("ex");
                    double? efy = p?.Value<double?>("ey");
                    double? efz = p?.Value<double?>("ez");
                    double efAngleDeg = p?.Value<double?>("angle") ?? 90.0;
                    bool efUseDefaultRadius = p?.Value<bool?>("use_default_radius") ?? false;
                    double efRadius = p?.Value<double?>("bend_radius") ?? 0.001;
                    string efPosStr = (p?.Value<string>("bend_position") ?? "material_inside").ToLowerInvariant();
                    // swFlangePositionTypes_e (same encoding the readers report): 1=material_inside,
                    // 2=material_outside, 3=bend_outside, 4=centerline, 5=bend_sharp.
                    int efPos;
                    switch (efPosStr)
                    {
                        case "material_outside": efPos = 2; break;
                        case "bend_outside": efPos = 3; break;
                        case "centerline": efPos = 4; break;
                        case "bend_sharp": efPos = 5; break;
                        default: efPos = 1; break; // material_inside
                    }
                    double? reqEfGap = p?.Value<double?>("gap_distance");
                    string efReliefStr = (p?.Value<string>("relief_type") ?? "").ToLowerInvariant();
                    double? reqEfReliefRatio = p?.Value<double?>("relief_ratio");
                    double? reqEfReliefWidth = p?.Value<double?>("relief_width");
                    double? reqEfReliefDepth = p?.Value<double?>("relief_depth");
                    bool efHasExplicitRelief = !string.IsNullOrEmpty(efReliefStr) || reqEfReliefRatio.HasValue || reqEfReliefWidth.HasValue || reqEfReliefDepth.HasValue;
                    bool efUseDefRelief = p?.Value<bool?>("use_default_relief") ?? !efHasExplicitRelief;
                    int efReliefType = ParseReliefType(efReliefStr);
                    double efReliefRatio = reqEfReliefRatio ?? 0.5;
                    double efReliefW = reqEfReliefWidth ?? 0.001;
                    double efReliefD = reqEfReliefDepth ?? 0.001;
                    bool efUseReliefRatioFlag = reqEfReliefRatio.HasValue || !(reqEfReliefWidth.HasValue || reqEfReliefDepth.HasValue);
                    bool efFlipCustom = p?.Value<bool?>("flip") ?? false;

                    string sketchNamesRaw = (p?.Value<string>("sketch_names") ?? "").Trim();
                    DispatchWrapper[] efEdgeWrap;
                    DispatchWrapper[] efSketchWrap;
                    string skDesc;
                    if (!string.IsNullOrEmpty(sketchNamesRaw))
                    {
                        if (modelDoc.SketchManager.ActiveSketch != null)
                            modelDoc.SketchManager.InsertSketch(true);
                        var skNameArr = JArray.Parse(sketchNamesRaw);
                        var flangeEdgesMulti = SelectFlangeEdges(modelDoc, p, efx, efy, efz, out string efEdgeMultiErr);
                        if (flangeEdgesMulti == null || flangeEdgesMulti.Count == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "EDGE_NOT_FOUND", efEdgeMultiErr);
                        if (skNameArr.Count != flangeEdgesMulti.Count)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", $"edge_flange_finish sketch_names count ({skNameArr.Count}) must match edges count ({flangeEdgesMulti.Count}).");
                        var customSketches = new List<Feature>();
                        for (int si = 0; si < skNameArr.Count; si++)
                        {
                            string snm = (skNameArr[si].Value<string>() ?? "").Trim();
                            IFeature sf = null;
                            try { sf = (modelDoc as IPartDoc)?.FeatureByName(snm) as IFeature; } catch { }
                            if (sf == null)
                                sf = FindFeatureByName(modelDoc, snm, null);
                            if (sf == null)
                            {
                                modelDoc.ClearSelection2(true);
                                if (modelDoc.Extension.SelectByID2(snm, "SKETCH", 0, 0, 0, false, 0, null, 0))
                                    sf = (modelDoc.SelectionManager as ISelectionMgr)?.GetSelectedObject6(1, -1) as IFeature;
                                modelDoc.ClearSelection2(true);
                            }
                            if (sf == null)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "SKETCH_NOT_FOUND", $"edge_flange_finish sketch '{snm}' not found.");
                            customSketches.Add((Feature)sf);
                        }
                        efEdgeWrap = new DispatchWrapper[flangeEdgesMulti.Count];
                        efSketchWrap = new DispatchWrapper[customSketches.Count];
                        for (int si = 0; si < flangeEdgesMulti.Count; si++)
                        {
                            efEdgeWrap[si] = new DispatchWrapper(flangeEdgesMulti[si]);
                            efSketchWrap[si] = new DispatchWrapper(customSketches[si]);
                        }
                        skDesc = sketchNamesRaw;
                    }
                    else
                    {
                        var profFeat = modelDoc.SketchManager.ActiveSketch as IFeature;
                        if (profFeat == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SKETCH_NOT_ACTIVE",
                                "edge_flange_finish requires the generated profile sketch to be ACTIVE (run edge_flange_sketch, then draw the profile).");
                        modelDoc.SketchManager.InsertSketch(true);

                        var efEdge2 = SelectFlangeEdge(modelDoc, p, efx, efy, efz, out string efEdgeErr);
                        if (efEdge2 == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "EDGE_NOT_FOUND", efEdgeErr);

                        // v0.27.2 (N16): SolidWorks C# COM marshaling requires DispatchWrapper[] for
                        // InsertSheetMetalEdgeFlange2(FlangeEdges, SketchFeats, ...) — matches length mode above.
                        efEdgeWrap = new DispatchWrapper[] { new DispatchWrapper(efEdge2) };
                        efSketchWrap = new DispatchWrapper[] { new DispatchWrapper((Feature)profFeat) };
                        skDesc = profFeat.Name;
                    }

                    int efOpts = efUseReliefRatioFlag ? (int)swInsertEdgeFlangeOptions_e.swInsertEdgeFlangeUseReliefRatio : 0;
                    if (efUseDefRelief)
                        efOpts |= (int)swInsertEdgeFlangeOptions_e.swInsertEdgeFlangeUseDefaultRelief;
                    if (efUseDefaultRadius)
                        efOpts |= (int)swInsertEdgeFlangeOptions_e.swInsertEdgeFlangeUseDefaultRadius;
                    if (efFlipCustom)
                        efOpts |= (int)swInsertEdgeFlangeOptions_e.swInsertEdgeFlangeFlipDir;

                    feature = featureMgr.InsertSheetMetalEdgeFlange2(
                        efEdgeWrap, efSketchWrap,
                        efOpts, efAngleDeg * Math.PI / 180.0, efRadius, efPos, 0.0,
                        efReliefType, efReliefRatio, efReliefW, efReliefD, 0, null) as IFeature;
                    ExecLog.Write($"edge_flange_finish: InsertSheetMetalEdgeFlange2 sketch={skDesc} edges={efEdgeWrap.Length} pos={efPos} defRad={efUseDefaultRadius} gap={reqEfGap} -> {(feature == null ? "NULL" : feature.Name)}");
                    if (feature != null && (reqEfGap.HasValue || !efUseDefRelief))
                    {
                        var efDefC = feature.GetDefinition() as IEdgeFlangeFeatureData;
                        if (efDefC != null && efDefC.AccessSelections(modelDoc, null))
                        {
                            if (reqEfGap.HasValue)
                                efDefC.GapDistance = reqEfGap.Value;
                            if (!efUseDefRelief)
                            {
                                try { efDefC.UseDefaultBendRelief = false; } catch { }
                                try { efDefC.AutoReliefType = efReliefType; } catch { }
                                if (reqEfReliefRatio.HasValue)
                                {
                                    try { efDefC.UseReliefRatio = true; efDefC.ReliefRatio = efReliefRatio; } catch { }
                                }
                                else if (reqEfReliefWidth.HasValue || reqEfReliefDepth.HasValue)
                                {
                                    try { efDefC.UseReliefRatio = false; } catch { }
                                    if (reqEfReliefWidth.HasValue) try { efDefC.ReliefWidth = reqEfReliefWidth.Value; } catch { }
                                    if (reqEfReliefDepth.HasValue) try { efDefC.ReliefDepth = reqEfReliefDepth.Value; } catch { }
                                }
                            }
                            feature.ModifyDefinition(efDefC, modelDoc, null);
                        }
                    }
                    if (feature != null)
                        modelDoc.EditRebuild3();
                }
                else if (featureType == "sketched_bend")
                {
                    // Sketched bend (SM3dBend): bends the sheet about the bend LINE(S) in the ACTIVE
                    // sketch; the FIXED side is the pre-selected face (grown for 4-1). Signature +
                    // BendPos encoding (0=centerline 1=material-inside 2=material-outside 3=bend-outside)
                    // read from the local sldworksapi.chm (ADR-035 discipline); NOTE this encoding
                    // DIFFERS from ISketchedBendFeatureData.PositionType (swFlangePositionTypes_e,
                    // where 4=centerline) — the reader maps both to the same canonical string.
                    double sbAngleDeg = p?.Value<double?>("angle") ?? 90.0;
                    double sbAngleRad = sbAngleDeg * Math.PI / 180.0;
                    bool useDefaultRadius = p?.Value<bool?>("use_default_radius") ?? false;
                    double sbRadius = p?.Value<double?>("bend_radius") ?? 0.001;
                    bool sbFlip = p?.Value<bool?>("flip") ?? false;
                    string posStr = (p?.Value<string>("bend_position") ?? "centerline").ToLowerInvariant();
                    short bendPos;
                    switch (posStr)
                    {
                        case "material_inside": bendPos = 1; break;
                        case "material_outside": bendPos = 2; break;
                        case "bend_outside": bendPos = 3; break;
                        default: bendPos = 0; break; // centerline
                    }

                    var bendSketchFeat = modelDoc.SketchManager.ActiveSketch as IFeature;
                    if (bendSketchFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_ACTIVE",
                            "sketched_bend requires the bend-line sketch to be ACTIVE (create_sketch on the sheet face + add_sketch_entity line first).");

                    int? fixedFaceIndex = p?.Value<int?>("fixed_face_index");
                    double? fx = p?.Value<double?>("fixed_x");
                    double? fy = p?.Value<double?>("fixed_y");
                    double? fz = p?.Value<double?>("fixed_z");

                    // Attempt 0: fixed face selected while the bend sketch is still ACTIVE (the UI flow —
                    // the command is invoked from inside the sketch). Attempt 1: exit the sketch,
                    // re-select the bend sketch by name + the face (append) — the recorded-macro flow.
                    for (int attempt = 0; attempt < 2 && feature == null; attempt++)
                    {
                        bool append = attempt == 1;
                        if (attempt == 1)
                        {
                            if (modelDoc.SketchManager.ActiveSketch != null)
                                modelDoc.SketchManager.InsertSketch(true);
                            modelDoc.ClearSelection2(true);
                            modelDoc.Extension.SelectByID2(bendSketchFeat.Name, "SKETCH", 0, 0, 0, false, 0, null, 0);
                        }
                        bool faceSel = false;
                        if (fixedFaceIndex != null && fixedFaceIndex.Value >= 0)
                        {
                            var allFaces = FlattenFaces(modelDoc as IPartDoc);
                            if (fixedFaceIndex.Value < allFaces.Count)
                                faceSel = (allFaces[fixedFaceIndex.Value] as IEntity).Select4(append, null);
                        }
                        else
                        {
                            faceSel = modelDoc.Extension.SelectByID2("", "FACE",
                                fx ?? 0.0, fy ?? 0.0, fz ?? 0.0, append, 0, null, 0);
                        }
                        if (!faceSel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FACE_NOT_FOUND",
                                "sketched_bend could not select the FIXED face — pass fixed_face_index (from analyze_model(faces)) or fixed_x/y/z, a point ON the face that must stay put.");
                        feature = featureMgr.InsertSheetMetal3dBend(sbAngleRad, useDefaultRadius, sbRadius, sbFlip, bendPos, null) as IFeature;
                        ExecLog.Write($"sketched_bend: attempt={attempt} fixedFace={(fixedFaceIndex != null ? fixedFaceIndex.ToString() : "coord")} pos={bendPos} -> {(feature == null ? "NULL" : feature.Name)}");
                    }
                    if (feature != null)
                    {
                        // InsertSheetMetal3dBend IGNORES its Flip argument (proven live on 4-1 Bend1:
                        // flip true/false produced IDENTICAL folds, z-mirrored from the original, and
                        // the created feature read back ReverseDirection=false either way). Enforce the
                        // requested direction post-insert through the feature data + ModifyDefinition.
                        var bdef = feature.GetDefinition() as ISketchedBendFeatureData;
                        if (bdef != null && bdef.ReverseDirection != sbFlip)
                        {
                            bool bacc = false;
                            try { bacc = bdef.AccessSelections(modelDoc, null); } catch { }
                            bool modified = false;
                            try
                            {
                                bdef.ReverseDirection = sbFlip;
                                modified = feature.ModifyDefinition(bdef, modelDoc, null);
                                ExecLog.Write($"sketched_bend: post-insert flip enforce -> {sbFlip} (modify={modified})");
                            }
                            finally
                            {
                                // ModifyDefinition consumes the selection access; release only if it didn't run.
                                if (bacc && !modified) { try { bdef.ReleaseSelectionAccess(); } catch { } }
                            }
                            if (!modified)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BEND_FLIP_FAILED",
                                    "sketched_bend created the bend but could not enforce the requested flip (ModifyDefinition failed).");
                        }
                        modelDoc.EditRebuild3();
                    }
                }
                else if (featureType == "miter_flange")
                {
                    // v0.4.0: Miter Flange via InsertSheetMetalMiterFlange.
                    // Consumes active sketch (or named profile_sketch) + selected propagation edge(s) at mark 1.
                    bool useDefaultRadius = p?.Value<bool?>("use_default_radius") ?? (p?.Value<double?>("bend_radius") == null);
                    double bendRadius = p?.Value<double?>("bend_radius") ?? 0.002;
                    double gapDist = p?.Value<double?>("gap_distance") ?? 0.0005;
                    bool useDefaultRelief = p?.Value<bool?>("use_default_relief") ?? true;
                    double reliefRatio = p?.Value<double?>("relief_ratio") ?? 0.5;
                    bool trimSideBends = p?.Value<bool?>("trim_side_bends") ?? false;
                    double startOffset = p?.Value<double?>("start_offset") ?? 0.0;
                    double endOffset = p?.Value<double?>("end_offset") ?? 0.0;
                    string posStr = (p?.Value<string>("bend_position") ?? "material_inside").ToLowerInvariant();
                    int flangePos = posStr == "material_outside" ? 2
                                  : posStr == "bend_outside" ? 3
                                  : 1; // material_inside

                    string profileSketch = (p?.Value<string>("profile_sketch") ?? "").Trim();
                    var activeSk = modelDoc.SketchManager.ActiveSketch as IFeature;
                    if (activeSk != null)
                    {
                        if (string.IsNullOrEmpty(profileSketch)) profileSketch = activeSk.Name;
                        modelDoc.SketchManager.InsertSketch(true);
                    }

                    string edgeIndicesJson = p?.Value<string>("edge_indices");
                    var allEdges = CollectSolidEdges(modelDoc);
                    modelDoc.ClearSelection2(true);
                    if (!string.IsNullOrEmpty(profileSketch))
                        modelDoc.Extension.SelectByID2(profileSketch, "SKETCH", 0, 0, 0, false, 1, null, 0);
                    if (!string.IsNullOrWhiteSpace(edgeIndicesJson))
                    {
                        var idxArr = JArray.Parse(edgeIndicesJson);
                        var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                        var sd = selMgr?.CreateSelectData();
                        if (sd != null) sd.Mark = 1;
                        foreach (var tok in idxArr)
                        {
                            int ei = tok.Value<int>();
                            if (ei < 0 || ei >= allEdges.Count)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "EDGE_NOT_FOUND", $"miter_flange edge index {ei} out of range (0..{allEdges.Count - 1}).");
                            (allEdges[ei] as IEntity)?.Select4(true, sd);
                        }
                    }

                    feature = modelDoc.FeatureManager.InsertSheetMetalMiterFlange(
                        useDefaultRadius, bendRadius, gapDist,
                        useDefaultRelief, true, reliefRatio, 0.0, 0.0,
                        (int)swSheetMetalReliefTypes_e.swSheetMetalReliefRectangular,
                        trimSideBends, flangePos, startOffset, endOffset, null) as IFeature;
                    modelDoc.EditRebuild3();
                }
                else if (featureType == "closed_corner")
                {
                    // v0.4.0: Closed Corner via InsertSheetMetalClosedCorner + IClosedCornerFeatureData.
                    string faceIndicesJson = p?.Value<string>("face_indices");
                    if (string.IsNullOrWhiteSpace(faceIndicesJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "closed_corner requires face_indices (JSON array of planar thickness face indices to extend).");
                    var fArr = JArray.Parse(faceIndicesJson);
                    var allFaces = CollectSolidFaces(modelDoc);
                    var beforeNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    var preFeats = modelDoc.FeatureManager.GetFeatures(true) as object[];
                    if (preFeats != null)
                        foreach (var f in preFeats) if (f is IFeature ft) beforeNames.Add(ft.Name);

                    var faceList = new List<int>();
                    for (int k = 0; k < fArr.Count; k++)
                    {
                        int fi = fArr[k].Value<int>();
                        if (fi < 0 || fi >= allFaces.Count)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FACE_NOT_FOUND", $"closed_corner face index {fi} out of range (0..{allFaces.Count - 1}).");
                        faceList.Add(fi);
                    }

                    // v0.5.8: Official SolidWorks API marks for InsertSheetMetalClosedCorner:
                    // Face 0 (Faces to Extend) = Mark 1, Face 1+ (Faces to Match) = Mark 1073741824 (0x40000000).
                    // If single face or Mark 1/0x40000000 yields no feature, fallback to all Mark=1.
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    int[][] markPasses = faceList.Count >= 2
                        ? new[] { new[] { 1, 1073741824 }, new[] { 1, 1 } }
                        : new[] { new[] { 1, 1 } };
                    foreach (var marks in markPasses)
                    {
                        modelDoc.ClearSelection2(true);
                        for (int k = 0; k < faceList.Count; k++)
                        {
                            var sd = selMgr?.CreateSelectData();
                            if (sd != null) sd.Mark = k == 0 ? marks[0] : marks[1];
                            (allFaces[faceList[k]] as IEntity)?.Select4(k > 0, sd);
                        }
                        modelDoc.InsertSheetMetalClosedCorner();
                        modelDoc.EditRebuild3();
                        var postFeats = modelDoc.FeatureManager.GetFeatures(true) as object[];
                        if (postFeats != null)
                        {
                            foreach (var f in postFeats)
                            {
                                if (f is IFeature ft && !beforeNames.Contains(ft.Name))
                                {
                                    string tn = ft.GetTypeName2() ?? "";
                                    ExecLog.Write($"closed_corner new feature: name='{ft.Name}' type='{tn}' marks={marks[0]}/{marks[1]}");
                                    if (tn == "SMClosedCorner" || tn == "ClosedCorner" || tn == "CornerFeat" || feature == null)
                                        feature = ft;
                                }
                            }
                        }
                        if (feature != null) break;
                    }
                    if (feature != null)
                    {
                        string cornerStr = (p?.Value<string>("corner_type") ?? "butt").ToLowerInvariant();
                        int cornerType = cornerStr == "overlap" ? 1 : cornerStr == "underlap" ? 2 : 0;
                        double gapDist = p?.Value<double?>("gap_distance") ?? 0.0005;
                        double overlapRatio = p?.Value<double?>("overlap_ratio") ?? 1.0;
                        bool openBend = p?.Value<bool?>("open_bend_region") ?? false;
                        try
                        {
                            var cdef = feature.GetDefinition() as IClosedCornerFeatureData;
                            if (cdef != null && cdef.AccessSelections(modelDoc, null))
                            {
                                cdef.CornerType = cornerType;
                                cdef.GapDistance = gapDist;
                                cdef.OverlapUnderlapRatio = overlapRatio;
                                cdef.OpenBendRegion = openBend;
                                feature.ModifyDefinition(cdef, modelDoc, null);
                            }
                        }
                        catch { }
                        modelDoc.EditRebuild3();
                    }
                }
                else if (featureType == "convert_to_sheet_metal")
                {
                    // v0.4.0: Convert Solid to Sheet Metal via InsertConvertToSheetMetal2.
                    // Fixed face = mark 1; bend edges = mark 2.
                    int fixedFaceIdx = p?.Value<int?>("fixed_face_index") ?? -1;
                    if (fixedFaceIdx < 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "convert_to_sheet_metal requires fixed_face_index (>= 0 from analyze_model(faces)).");
                    double thickness = p?.Value<double?>("thickness") ?? 0.002;
                    double bendRadius = p?.Value<double?>("bend_radius") ?? 0.002;
                    double gapDist = p?.Value<double?>("gap_distance") ?? 0.0005;
                    double reliefRatio = p?.Value<double?>("relief_ratio") ?? 0.5;
                    bool reverseThick = p?.Value<bool?>("reverse_thickness") ?? false;
                    bool keepBody = p?.Value<bool?>("keep_body") ?? false;
                    bool findBends = p?.Value<bool?>("find_bends") ?? false;

                    var allFaces = CollectSolidFaces(modelDoc);
                    if (fixedFaceIdx >= allFaces.Count)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FACE_NOT_FOUND", $"fixed_face_index {fixedFaceIdx} out of range (0..{allFaces.Count - 1}).");

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    // v0.5.6: InsertConvertToSheetMetal2 requires Mark=0 for fixed face and Mark=1 for bend edges.
                    var sdFace = selMgr?.CreateSelectData();
                    if (sdFace != null) sdFace.Mark = 0;
                    (allFaces[fixedFaceIdx] as IEntity)?.Select4(false, sdFace);

                    string bendEdgesJson = p?.Value<string>("bend_edge_indices");
                    if (!string.IsNullOrWhiteSpace(bendEdgesJson))
                    {
                        var allEdges = CollectSolidEdges(modelDoc);
                        var sdEdge = selMgr?.CreateSelectData();
                        if (sdEdge != null) sdEdge.Mark = 1;
                        foreach (var tok in JArray.Parse(bendEdgesJson))
                        {
                            int ei = tok.Value<int>();
                            if (ei < 0 || ei >= allEdges.Count)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "EDGE_NOT_FOUND", $"bend_edge_indices entry {ei} out of range (0..{allEdges.Count - 1}).");
                            (allEdges[ei] as IEntity)?.Select4(true, sdEdge);
                        }
                    }

                    var preConvNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    var preConvFeats = modelDoc.FeatureManager.GetFeatures(true) as object[];
                    if (preConvFeats != null)
                        foreach (var f in preConvFeats) if (f is IFeature ft) preConvNames.Add(ft.Name);

                    bool convOk = modelDoc.FeatureManager.InsertConvertToSheetMetal2(
                        thickness, reverseThick, findBends, bendRadius, gapDist,
                        (int)swSheetMetalReliefTypes_e.swSheetMetalReliefRectangular,
                        reliefRatio, 1, 0.5, keepBody);
                    modelDoc.EditRebuild3();
                    if (convOk)
                    {
                        var postConvFeats = modelDoc.FeatureManager.GetFeatures(true) as object[];
                        if (postConvFeats != null)
                        {
                            foreach (var f in postConvFeats)
                            {
                                if (f is IFeature ft && !preConvNames.Contains(ft.Name))
                                    feature = ft;
                            }
                        }
                    }
                }
                else // flat_pattern
                {
                    // Flatten = UNSUPPRESS the Flat-Pattern feature (exactly what the UI "Flatten" button
                    // does). `SetBendState(Flattened)` only flips a state flag — the displayed/B-rep body
                    // re-folds on rebuild (verified live: after SetBendState+rebuild the CG was unchanged
                    // from the bent state, i.e. still folded). Locate Flat-Pattern1 by type, unsuppress it,
                    // then EditRebuild3 to commit the unfolded body so it shows and analyze_model reads flat.
                    object[] allFeatures = modelDoc.FeatureManager.GetFeatures(true) as object[];
                    IFeature flatFeat = null;
                    if (allFeatures != null)
                    {
                        foreach (var f in allFeatures)
                        {
                            var ft = f as IFeature;
                            if (ft != null && ft.GetTypeName2() == "FlatPattern") { flatFeat = ft; break; }
                        }
                    }
                    if (flatFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FLAT_PATTERN_FAILED",
                            "No Flat-Pattern feature found. Ensure the part has a sheet metal base flange.");

                    bool unsup = flatFeat.SetSuppression2(
                        (int)swFeatureSuppressionAction_e.swUnSuppressFeature,
                        (int)swInConfigurationOpts_e.swThisConfiguration, null);
                    modelDoc.EditRebuild3();
                    int bendStateAfter = modelDoc.GetBendState();
                    ExecLog.Write($"flat_pattern: unsuppress={unsup} bendState={bendStateAfter}");
                    feature = flatFeat;
                }

                if (feature == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SHEET_METAL_FAILED",
                        $"Sheet metal feature '{featureType}' creation returned null. Verify the sketch profile (for base_flange) or edge selection (for edge_flange) is correct.");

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
                        ActiveSketch = null,
                        Features = new List<string> { feature.Name },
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

        private static int ParseFlangeDimType(string dimStr)
        {
            switch ((dimStr ?? "outer_virtual_sharp").ToLowerInvariant())
            {
                case "inner_virtual_sharp": return (int)swFlangeDimTypes_e.swFlangeDimTypeInnerVirtualSharp;
                case "tangent_bend":        return (int)swFlangeDimTypes_e.swFlangeDimTypeBendTangentArc;
                default:                    return (int)swFlangeDimTypes_e.swFlangeDimTypeOuterVirtualSharp;
            }
        }

        private static int ParseFlangePosition(string posStr)
        {
            switch ((posStr ?? "material_inside").ToLowerInvariant())
            {
                case "material_outside": return (int)swFlangePositionTypes_e.swFlangePositionTypeMaterialOutside;
                case "bend_outside":     return (int)swFlangePositionTypes_e.swFlangePositionTypeBendOutside;
                case "centerline":       return (int)swFlangePositionTypes_e.swFlangePositionTypeBendCenterLine;
                case "bend_sharp":       return (int)swFlangePositionTypes_e.swFlangePositionTypeBendSharp;
                case "bend_tangent":     return (int)swFlangePositionTypes_e.swFlangePositionTypeBendTangent;
                default:                 return (int)swFlangePositionTypes_e.swFlangePositionTypeMaterialInside;
            }
        }

        private static int ParseReliefType(string reliefStr)
        {
            switch ((reliefStr ?? "rectangular").ToLowerInvariant())
            {
                case "tear":    return (int)swSheetMetalReliefTypes_e.swSheetMetalReliefTear;
                case "obround": return (int)swSheetMetalReliefTypes_e.swSheetMetalReliefObround;
                case "none":    return (int)swSheetMetalReliefTypes_e.swSheetMetalReliefNone;
                default:        return (int)swSheetMetalReliefTypes_e.swSheetMetalReliefRectangular;
            }
        }

        // Multi-edge selection for edge_flange / hem. Priority: edge_indices (JSON array string or JArray)
        // -> single edge_index -> ex/ey/ez coordinate pick.
        private List<Edge> SelectFlangeEdges(IModelDoc2 modelDoc, JObject p, double? ex, double? ey, double? ez, out string error)
        {
            error = null;
            var result = new List<Edge>();
            JToken idxTok = p?["edge_indices"];
            if (idxTok != null && idxTok.Type != JTokenType.Null)
            {
                JArray idxArr = idxTok as JArray;
                if (idxArr == null && idxTok.Type == JTokenType.String)
                {
                    string raw = idxTok.Value<string>();
                    if (!string.IsNullOrWhiteSpace(raw))
                    {
                        try { idxArr = JArray.Parse(raw); }
                        catch
                        {
                            error = $"edge_indices must be a JSON array of integers (got '{raw}').";
                            return null;
                        }
                    }
                }
                if (idxArr != null && idxArr.Count > 0)
                {
                    var all = FlattenEdges(modelDoc as IPartDoc);
                    modelDoc.ClearSelection2(true);
                    foreach (var item in idxArr)
                    {
                        int idx = item.Value<int>();
                        if (idx < 0 || idx >= all.Count)
                        {
                            error = $"edge_indices element {idx} out of range (part has {all.Count} edges).";
                            return null;
                        }
                        var e = all[idx] as Edge;
                        if (e == null)
                        {
                            error = $"edge_indices element {idx} is not an Edge.";
                            return null;
                        }
                        result.Add(e);
                    }
                    return result;
                }
            }
            var single = SelectFlangeEdge(modelDoc, p, ex, ey, ez, out error);
            if (single == null) return null;
            result.Add(single);
            return result;
        }

        // Attach-edge selection for the edge-flange ops. Priority: edge_index (robust — matches
        // analyze_model(edges)'s stable `i`, the same FlattenEdges enumeration; bypasses the
        // coordinate-pick fragility, KNOWN-LIMITATIONS #6 — live on 4-1: EF2's slanted attach edge
        // existed EXACTLY at the pick point yet SelectByID2 missed it) → ex/ey/ez coordinate pick.
        private Edge SelectFlangeEdge(IModelDoc2 modelDoc, JObject p, double? ex, double? ey, double? ez, out string error)
        {
            error = null;
            int? edgeIndex = p?.Value<int?>("edge_index");
            modelDoc.ClearSelection2(true);
            if (edgeIndex != null && edgeIndex.Value >= 0)
            {
                var all = FlattenEdges(modelDoc as IPartDoc);
                if (edgeIndex.Value >= all.Count)
                {
                    error = $"edge_index {edgeIndex.Value} out of range (part has {all.Count} edges).";
                    return null;
                }
                var ent = all[edgeIndex.Value] as IEntity;
                if (ent == null || !ent.Select4(false, null))
                {
                    error = $"edge_index {edgeIndex.Value}: selection failed.";
                    return null;
                }
                return all[edgeIndex.Value] as Edge;
            }
            if (ex == null || ey == null || ez == null)
            {
                error = "provide edge_index (from analyze_model(edges), PREFERRED) or ex/ey/ez (a point on the attach edge).";
                return null;
            }
            if (!modelDoc.Extension.SelectByID2("", "EDGE", ex.Value, ey.Value, ez.Value, false, 0, null, 0))
            {
                error = $"No edge found at ({ex.Value}, {ey.Value}, {ez.Value}). Prefer edge_index from analyze_model(edges).";
                return null;
            }
            var selMgr = modelDoc.SelectionManager as ISelectionMgr;
            var edge = selMgr?.GetSelectedObject6(1, -1) as Edge;
            if (edge == null)
                error = $"Entity at ({ex.Value}, {ey.Value}, {ez.Value}) is not an edge.";
            return edge;
        }

        // Locate the sheet-metal Flat-Pattern feature (always the last top-level feature in a sheet-metal
        // part, usually suppressed), or null for a non-sheet-metal part. Used to roll the bar before it so
        // new features insert ahead of it.
        private IFeature FindFlatPattern(IModelDoc2 modelDoc)
        {
            try
            {
                object[] allFeatures = modelDoc.FeatureManager.GetFeatures(true) as object[];
                if (allFeatures != null)
                {
                    foreach (var f in allFeatures)
                    {
                        var ft = f as IFeature;
                        if (ft != null && ft.GetTypeName2() == "FlatPattern") return ft;
                    }
                }
            }
            catch { }
            return null;
        }
    }
}
