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
    // SolidWorksService partial: read-only part analysis (analyze_model modes, selection readback, feature/sketch readers, topology snapshot/diff for feature_map).
    public partial class SolidWorksService
    {

        // COM reads are serialized on StaExecutor's single STA thread, so this per-call rounding
        // setting cannot race. AnalyzeModel always resets it to 6 in finally.
        private static int _analysisPrecision = 6;

        private static string DocumentTypeName(IModelDoc2 modelDoc)
        {
            return modelDoc is IDrawingDoc ? "DRAWING"
                 : modelDoc is IAssemblyDoc ? "ASSEMBLY" : "PART";
        }

        // v0.26.9: Higher-accuracy mass properties (swMassPropertyAccuracyLevel_Higher = 2).
        // Default IModelDoc2.GetMassProperties2 uses accuracy 0/1 quadrature on curved faces, whose
        // residual depends on UV parameterization and can differ by ~2e-4 kg*m^2 between congruent
        // bodies. Verified on analytic tilted elliptical cylinder: inertia-product integration error
        // drops 18.2x (2.007e-4 -> 1.102e-5) and volume error drops 16.5x. Falls back to legacy API on failure.
        private static object GetMassPropertiesHigherAccuracy(IModelDoc2 modelDoc, ref int massStatus)
        {
            int unusedAcc;
            return GetMassPropertiesHigherAccuracy(modelDoc, ref massStatus, out unusedAcc);
        }

        private static object GetMassPropertiesHigherAccuracy(IModelDoc2 modelDoc, ref int massStatus, out int usedAccuracy)
        {
            usedAccuracy = -1;
            try
            {
                IModelDocExtension ext = modelDoc.Extension;
                if (ext != null)
                {
                    int extStatus = 0;
                    object rawExt = ext.GetMassProperties2(
                        (int)swMassPropertyAccuracyLevel_e.swMassPropertyAccuracyLevel_Higher,
                        out extStatus,
                        false);
                    double[] d = rawExt as double[];
                    if (d != null && d.Length >= 6)
                    {
                        massStatus = extStatus;
                        usedAccuracy = (int)swMassPropertyAccuracyLevel_e.swMassPropertyAccuracyLevel_Higher;
                        return d;
                    }
                    if (rawExt is object[] oa && oa.Length >= 6)
                    {
                        massStatus = extStatus;
                        usedAccuracy = (int)swMassPropertyAccuracyLevel_e.swMassPropertyAccuracyLevel_Higher;
                        return oa;
                    }
                }
            }
            catch { }
            return modelDoc.GetMassProperties2(ref massStatus);
        }

        private static void ComputeSingleSheetBodyMetrics(
            IBody2 sb,
            out double totalArea,
            out double[] areaCentroid,
            out int freeEdgeCount,
            out int boundaryLoops,
            out double[] avgNormal,
            out JArray normalStations)
        {
            totalArea = 0.0;
            areaCentroid = null;
            freeEdgeCount = 0;
            boundaryLoops = 0;
            avgNormal = null;
            normalStations = new JArray();
            if (sb == null) return;

            var stationsRaw = new List<Tuple<double, JObject>>();
            double cgAreaSum = 0.0, cgX = 0.0, cgY = 0.0, cgZ = 0.0;
            double nX = 0.0, nY = 0.0, nZ = 0.0;

            try
            {
                var faces = sb.GetFaces() as object[];
                if (faces != null)
                {
                    foreach (var fo in faces)
                    {
                        var f = fo as IFace2;
                        if (f == null) continue;
                        double fArea = 0.0;
                        try { fArea = f.GetArea(); } catch { }
                        if (double.IsNaN(fArea) || double.IsInfinity(fArea) || fArea < 0.0) fArea = 0.0;
                        totalArea += fArea;

                        double[] fCentroid = null;
                        try
                        {
                            var tris = f.GetTessTriangles(true) as float[];
                            if (tris == null || tris.Length < 9)
                                tris = f.GetTessTriangles(false) as float[];
                            if (tris != null && tris.Length >= 9)
                            {
                                double taSum = 0.0, cxSum = 0.0, cySum = 0.0, czSum = 0.0;
                                for (int ti = 0; ti + 8 < tris.Length; ti += 9)
                                {
                                    double x0 = tris[ti], y0 = tris[ti + 1], z0 = tris[ti + 2];
                                    double x1 = tris[ti + 3], y1 = tris[ti + 4], z1 = tris[ti + 5];
                                    double x2 = tris[ti + 6], y2 = tris[ti + 7], z2 = tris[ti + 8];
                                    double e1x = x1 - x0, e1y = y1 - y0, e1z = z1 - z0;
                                    double e2x = x2 - x0, e2y = y2 - y0, e2z = z2 - z0;
                                    double crx = e1y * e2z - e1z * e2y;
                                    double cry = e1z * e2x - e1x * e2z;
                                    double crz = e1x * e2y - e1y * e2x;
                                    double ta = 0.5 * Math.Sqrt(crx * crx + cry * cry + crz * crz);
                                    if (ta > 0.0)
                                    {
                                        taSum += ta;
                                        cxSum += ta * (x0 + x1 + x2) / 3.0;
                                        cySum += ta * (y0 + y1 + y2) / 3.0;
                                        czSum += ta * (z0 + z1 + z2) / 3.0;
                                    }
                                }
                                if (taSum > 1e-18)
                                    fCentroid = new[] { cxSum / taSum, cySum / taSum, czSum / taSum };
                            }
                        }
                        catch { }

                        ISurface surf = null;
                        double[] uvMidPt = null;
                        double[] unitNorm = null;
                        try
                        {
                            surf = f.GetSurface() as ISurface;
                            var uvb = f.GetUVBounds() as double[];
                            if (surf != null && uvb != null && uvb.Length >= 4)
                            {
                                double uMid = 0.5 * (uvb[0] + uvb[1]);
                                double vMid = 0.5 * (uvb[2] + uvb[3]);
                                var ev = surf.Evaluate(uMid, vMid, 0, 0) as double[];
                                if (ev != null && ev.Length >= 3)
                                {
                                    uvMidPt = new[] { ev[0], ev[1], ev[2] };
                                    if (ev.Length >= 6)
                                    {
                                        double nl = Math.Sqrt(ev[3] * ev[3] + ev[4] * ev[4] + ev[5] * ev[5]);
                                        if (nl > 1e-12)
                                        {
                                            double sgn = f.FaceInSurfaceSense() ? -1.0 : 1.0;
                                            unitNorm = new[] { sgn * ev[3] / nl, sgn * ev[4] / nl, sgn * ev[5] / nl };
                                        }
                                    }
                                }
                            }
                            if (surf != null && surf.IsPlane())
                            {
                                var fn = f.Normal as double[];
                                if (fn != null && fn.Length >= 3)
                                {
                                    double nl = Math.Sqrt(fn[0] * fn[0] + fn[1] * fn[1] + fn[2] * fn[2]);
                                    if (nl > 1e-12)
                                        unitNorm = new[] { fn[0] / nl, fn[1] / nl, fn[2] / nl };
                                }
                            }
                        }
                        catch { }

                        if (fCentroid == null)
                        {
                            if (uvMidPt != null)
                            {
                                fCentroid = uvMidPt;
                            }
                            else
                            {
                                try
                                {
                                    var fbox = f.GetBox() as double[];
                                    if (fbox != null && fbox.Length >= 6)
                                        fCentroid = new[] { 0.5 * (fbox[0] + fbox[3]), 0.5 * (fbox[1] + fbox[4]), 0.5 * (fbox[2] + fbox[5]) };
                                }
                                catch { }
                            }
                        }

                        if (fArea > 0.0 && fCentroid != null)
                        {
                            cgAreaSum += fArea;
                            cgX += fArea * fCentroid[0];
                            cgY += fArea * fCentroid[1];
                            cgZ += fArea * fCentroid[2];
                        }
                        if (fArea > 1e-15 && unitNorm != null)
                        {
                            nX += fArea * unitNorm[0];
                            nY += fArea * unitNorm[1];
                            nZ += fArea * unitNorm[2];
                            var stPt = fCentroid ?? uvMidPt;
                            if (stPt != null)
                            {
                                var st = new JObject
                                {
                                    ["point"] = new JArray { R6(stPt[0]), R6(stPt[1]), R6(stPt[2]) },
                                    ["normal"] = new JArray { R6(unitNorm[0]), R6(unitNorm[1]), R6(unitNorm[2]) },
                                    ["area"] = R6(fArea),
                                };
                                stationsRaw.Add(Tuple.Create(fArea, st));
                            }
                        }
                    }
                }
            }
            catch { }

            if (cgAreaSum > 1e-18)
                areaCentroid = new[] { cgX / cgAreaSum, cgY / cgAreaSum, cgZ / cgAreaSum };

            double avgNLen = Math.Sqrt(nX * nX + nY * nY + nZ * nZ);
            if (avgNLen > 1e-12)
                avgNormal = new[] { nX / avgNLen, nY / avgNLen, nZ / avgNLen };

            stationsRaw.Sort((a, b) => b.Item1.CompareTo(a.Item1));
            int stCount = Math.Min(11, stationsRaw.Count);
            for (int si = 0; si < stCount; si++)
                normalStations.Add(stationsRaw[si].Item2);

            // Count free (open) boundary edges and connected free-edge loops via quantized vertex graph.
            try
            {
                var edges = sb.GetEdges() as object[];
                if (edges != null)
                {
                    var parent = new Dictionary<string, string>(StringComparer.Ordinal);
                    Func<string, string> findRoot = (string key) =>
                    {
                        string cur = key;
                        while (parent.ContainsKey(cur) && parent[cur] != cur)
                            cur = parent[cur];
                        string k2 = key;
                        while (parent.ContainsKey(k2) && parent[k2] != cur)
                        {
                            string nxt = parent[k2];
                            parent[k2] = cur;
                            k2 = nxt;
                        }
                        return cur;
                    };
                    Action<string, string> unionKeys = (string a, string b) =>
                    {
                        if (!parent.ContainsKey(a)) parent[a] = a;
                        if (!parent.ContainsKey(b)) parent[b] = b;
                        string ra = findRoot(a), rb = findRoot(b);
                        if (ra != rb) parent[ra] = rb;
                    };
                    Func<double[], string> quantKey = (double[] pt) =>
                    {
                        long qx = (long)Math.Round(pt[0] * 1e6);
                        long qy = (long)Math.Round(pt[1] * 1e6);
                        long qz = (long)Math.Round(pt[2] * 1e6);
                        return $"{qx},{qy},{qz}";
                    };

                    int closedPeriodicSelfLoops = 0;
                    foreach (var eo in edges)
                    {
                        var ed = eo as IEdge;
                        if (ed == null) continue;
                        int adjCnt = 0;
                        try
                        {
                            var adj = ed.GetTwoAdjacentFaces2() as object[];
                            if (adj != null)
                                foreach (var ao in adj)
                                    if (ao != null) adjCnt++;
                        }
                        catch { }
                        if (adjCnt > 1) continue;

                        freeEdgeCount++;
                        double[] p0 = null, p1 = null;
                        try
                        {
                            var sv = ed.GetStartVertex() as IVertex;
                            var ev = ed.GetEndVertex() as IVertex;
                            if (sv != null) p0 = sv.GetPoint() as double[];
                            if (ev != null) p1 = ev.GetPoint() as double[];
                        }
                        catch { }
                        if (p0 == null || p0.Length < 3 || p1 == null || p1.Length < 3)
                        {
                            try
                            {
                                var cv = ed.GetCurve() as ICurve;
                                double t0 = 0, t1 = 0;
                                bool isClosed = false, isPer = false;
                                if (cv != null && cv.GetEndParams(out t0, out t1, out isClosed, out isPer))
                                {
                                    var ev0 = cv.Evaluate2(t0, 0) as double[];
                                    var ev1 = cv.Evaluate2(t1, 0) as double[];
                                    if (p0 == null && ev0 != null && ev0.Length >= 3) p0 = new[] { ev0[0], ev0[1], ev0[2] };
                                    if (p1 == null && ev1 != null && ev1.Length >= 3) p1 = new[] { ev1[0], ev1[1], ev1[2] };
                                }
                            }
                            catch { }
                        }
                        if (p0 != null && p0.Length >= 3 && p1 != null && p1.Length >= 3)
                        {
                            string k0 = quantKey(p0);
                            string k1 = quantKey(p1);
                            if (string.Equals(k0, k1, StringComparison.Ordinal))
                                closedPeriodicSelfLoops++;
                            else
                                unionKeys(k0, k1);
                        }
                        else
                        {
                            closedPeriodicSelfLoops++;
                        }
                    }

                    var roots = new HashSet<string>(StringComparer.Ordinal);
                    foreach (var k in new List<string>(parent.Keys))
                        roots.Add(findRoot(k));
                    boundaryLoops = roots.Count + closedPeriodicSelfLoops;
                }
            }
            catch { }
        }

        private static void ComputeOpenSheetMetrics(
            object[] sheetBodies,
            out double totalArea,
            out double[] areaCentroid,
            out int freeEdgeCount,
            out int boundaryLoops,
            out double[] avgNormal,
            out JArray normalStations)
        {
            totalArea = 0.0;
            areaCentroid = null;
            freeEdgeCount = 0;
            boundaryLoops = 0;
            avgNormal = null;
            normalStations = new JArray();
            if (sheetBodies == null || sheetBodies.Length == 0) return;

            var stationsRaw = new List<Tuple<double, JObject>>();
            double cgAreaSum = 0.0, cgX = 0.0, cgY = 0.0, cgZ = 0.0;
            double nX = 0.0, nY = 0.0, nZ = 0.0;

            foreach (var bo in sheetBodies)
            {
                var sb = bo as IBody2;
                if (sb == null) continue;
                double bArea;
                double[] bCg;
                int bFree, bLoops;
                double[] bNorm;
                JArray bSt;
                ComputeSingleSheetBodyMetrics(sb, out bArea, out bCg, out bFree, out bLoops, out bNorm, out bSt);
                totalArea += bArea;
                freeEdgeCount += bFree;
                boundaryLoops += bLoops;
                if (bArea > 0.0 && bCg != null)
                {
                    cgAreaSum += bArea;
                    cgX += bArea * bCg[0];
                    cgY += bArea * bCg[1];
                    cgZ += bArea * bCg[2];
                }
                if (bArea > 1e-15 && bNorm != null)
                {
                    nX += bArea * bNorm[0];
                    nY += bArea * bNorm[1];
                    nZ += bArea * bNorm[2];
                }
                if (bSt != null)
                {
                    foreach (var item in bSt)
                    {
                        var stObj = item as JObject;
                        if (stObj == null) continue;
                        double sa = stObj.Value<double?>("area") ?? 0.0;
                        stationsRaw.Add(Tuple.Create(sa, stObj));
                    }
                }
            }

            if (cgAreaSum > 1e-18)
                areaCentroid = new[] { cgX / cgAreaSum, cgY / cgAreaSum, cgZ / cgAreaSum };
            double avgNLen = Math.Sqrt(nX * nX + nY * nY + nZ * nZ);
            if (avgNLen > 1e-12)
                avgNormal = new[] { nX / avgNLen, nY / avgNLen, nZ / avgNLen };

            stationsRaw.Sort((a, b) => b.Item1.CompareTo(a.Item1));
            int stCount = Math.Min(11, stationsRaw.Count);
            for (int si = 0; si < stCount; si++)
                normalStations.Add(stationsRaw[si].Item2);
        }

        // Per-body higher-accuracy volume/area via IMassProperty2 (CreateMassProperty2).
        // SelectedItems uses IBody2[] so interop marshals VT_ARRAY|VT_DISPATCH (an object[]
        // marshals as VT_VARIANT and SolidWorks throws 'memory locked' 0x8002000D).
        private static bool TryGetBodyMassPropsHigherAccuracy(IModelDoc2 modelDoc, IBody2 body, out double volume, out double area)
        {
            volume = 0.0;
            area = 0.0;
            try
            {
                if (modelDoc == null || modelDoc.Extension == null || body == null)
                    return false;
                IMassProperty2 mp2 = modelDoc.Extension.CreateMassProperty2() as IMassProperty2;
                if (mp2 == null)
                    return false;
                mp2.UseSystemUnits = true;
                mp2.AccuracyLevel = (int)swMassPropertyAccuracyLevel_e.swMassPropertyAccuracyLevel_Higher;
                mp2.SelectedItems = new IBody2[] { body };
                if (!mp2.Recalculate())
                    return false;
                volume = mp2.Volume;
                area = mp2.SurfaceArea;
                return volume > 0.0;
            }
            catch { return false; }
        }

        // -----------------------------------------------------------------------
        // M16 — analyze_model
        // -----------------------------------------------------------------------
        public ExecutionResponse AnalyzeModel(ToolRequest request)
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
                string analysisType = (p?.Value<string>("analysis_type") ?? "mass_properties").ToLowerInvariant();
                int precision = p?.Value<int?>("precision") ?? 6;
                if (precision < 6 || precision > 12)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "precision must be an integer from 6 to 12 decimal places.");
                _analysisPrecision = precision;

                string docRef = p?.Value<string>("document");
                IModelDoc2 modelDoc;
                if (!string.IsNullOrWhiteSpace(docRef))
                {
                    string findCode, findMsg;
                    modelDoc = FindOpenDocument(docRef, out findCode, out findMsg);
                    if (modelDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            findCode, findMsg, stage: "resolve_document");
                }
                else
                {
                    modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                    if (modelDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");
                }

                var results = new List<string>();

                if (analysisType == "mass_properties")
                {
                    // IModelDoc2.GetMassProperties2 returns double[]:
                    // [0]=CG.x, [1]=CG.y, [2]=CG.z, [3]=volume, [4]=surface_area, [5]=mass, [6+]=moments.
                    // (Verified empirically against a 50mm cube: [0.025,0.025,0.025,0.000125,0.015,...].)
                    int massStatus = 0;
                    int mpAccLevel = -1;
                    object rawProps = GetMassPropertiesHigherAccuracy(modelDoc, ref massStatus, out mpAccLevel);
                    double[] props = rawProps as double[];
                    if (props == null && rawProps is object[] objArr)
                        props = System.Array.ConvertAll(objArr, o => (double)o);
                    // v0.9.11: Reopened saved assemblies with lightweight components can return null from
                    // GetMassProperties2 until lightweight components are resolved (or via GetMassProperties).
                    if ((props == null || props.Length < 6) && modelDoc.GetType() == (int)swDocumentTypes_e.swDocASSEMBLY)
                    {
                        try
                        {
                            var asmDoc = modelDoc as IAssemblyDoc;
                            if (asmDoc != null)
                            {
                                asmDoc.ResolveAllLightWeightComponents(false);
                                modelDoc.ForceRebuild3(false);
                                rawProps = GetMassPropertiesHigherAccuracy(modelDoc, ref massStatus, out mpAccLevel);
                                props = rawProps as double[];
                                if (props == null && rawProps is object[] objArr2)
                                    props = System.Array.ConvertAll(objArr2, o => (double)o);
                            }
                            if (props == null || props.Length < 6)
                            {
                                object rawLegacy = modelDoc.GetMassProperties();
                                props = rawLegacy as double[];
                                if (props == null && rawLegacy is object[] objArr3)
                                    props = System.Array.ConvertAll(objArr3, o => (double)o);
                            }
                        }
                        catch { }
                    }

                    if (props == null || props.Length < 5)
                    {
                        ISketch activeSketch = modelDoc.SketchManager != null
                            ? modelDoc.SketchManager.ActiveSketch as ISketch
                            : null;
                        if (activeSketch != null)
                        {
                            string sketchName = (activeSketch as IFeature)?.Name ?? "active sketch";
                            int solidBodies = 0;
                            var partForCount = modelDoc as IPartDoc;
                            if (partForCount != null)
                            {
                                object[] b = partForCount.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                                solidBodies = b != null ? b.Length : 0;
                            }
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "ACTIVE_SKETCH_IN_EDIT",
                                $"Cannot read mass_properties while sketch '{sketchName}' is open for editing (solid_bodies={solidBodies}). Call exit_sketch first, then retry analyze_model(mass_properties).",
                                stage: "mass_properties");
                        }
                        if (modelDoc is IPartDoc partDocCount)
                        {
                            int solidBodies = 0;
                            int sheetBodies = 0;
                            try
                            {
                                object[] sb = partDocCount.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                                solidBodies = sb != null ? sb.Length : 0;
                            }
                            catch { }
                            try
                            {
                                object[] shb = partDocCount.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                                sheetBodies = shb != null ? shb.Length : 0;
                            }
                            catch { }
                            if (solidBodies == 0)
                            {
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "NO_SOLID_BODIES",
                                    $"Document has 0 solid bodies (surface_bodies={sheetBodies}); mass_properties requires at least one solid body. Use analyze_model(analysis_type='geometry') for empty or surface-only parts.",
                                    stage: "mass_properties");
                            }
                        }
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "ANALYSIS_FAILED",
                            "GetMassProperties2 returned null or insufficient data. Ensure the document has at least one solid body.",
                            stage: "mass_properties");
                    }

                    double? reqDensity = p?.Value<double?>("density");
                    string inertiaConv = (p?.Value<string>("inertia_convention") ?? "solidworks_engineering").Trim().ToLowerInvariant();
                    if (inertiaConv != "solidworks_engineering" && inertiaConv != "physics_iso")
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"inertia_convention must be 'solidworks_engineering' or 'physics_iso' (got '{inertiaConv}').");

                    double docDensity = (props.Length >= 6 && props[3] > 0.0) ? props[5] / props[3] : 1000.0;
                    bool overrideDensity = reqDensity.HasValue && reqDensity.Value > 0.0;
                    double effDensity = overrideDensity ? reqDensity.Value : docDensity;
                    double densityScale = (overrideDensity && docDensity > 0.0) ? (effDensity / docDensity) : 1.0;
                    var inv = System.Globalization.CultureInfo.InvariantCulture;

                    results.Add(string.Format(inv, "volume={0:R}", props[3]));
                    results.Add(string.Format(inv, "surface_area={0:R}", props[4]));
                    results.Add(string.Format(inv, "cx={0:R}", props[0]));
                    results.Add(string.Format(inv, "cy={0:R}", props[1]));
                    results.Add(string.Format(inv, "cz={0:R}", props[2]));
                    if (props.Length >= 6)
                    {
                        results.Add(string.Format(inv, "mass={0:R}", props[5] * densityScale));
                        results.Add(string.Format(inv, "density={0:R}", effDensity));
                        if (overrideDensity)
                        {
                            results.Add(string.Format(inv, "document_density={0:R}", docDensity));
                            results.Add($"density_normalized={(Math.Abs(effDensity - 1.0) < 1e-12 ? "true" : "false")}");
                        }
                    }
                    if (modelDoc is IPartDoc partMatDoc)
                    {
                        try
                        {
                            string matDb = "";
                            string matName = partMatDoc.GetMaterialPropertyName2("", out matDb) ?? "";
                            bool matAssigned = !string.IsNullOrWhiteSpace(matName);
                            results.Add($"material_assigned={(matAssigned ? "true" : "false")}");
                            if (matAssigned)
                            {
                                results.Add($"material_name={matName.Trim()}");
                                if (!string.IsNullOrWhiteSpace(matDb))
                                    results.Add($"material_database={matDb.Trim()}");
                            }
                        }
                        catch { }
                    }
                    if (props.Length >= 12)
                    {
                        double ixx = props[6] * densityScale;
                        double iyy = props[7] * densityScale;
                        double izz = props[8] * densityScale;
                        double engIxy = props[9] * densityScale;
                        double engIxz = props[10] * densityScale;
                        double engIyz = props[11] * densityScale;
                        double pxy = -engIxy, pxz = -engIxz, pyz = -engIyz;
                        bool isPhys = inertiaConv == "physics_iso";
                        results.Add(string.Format(inv, "Ixx={0:R}", ixx));
                        results.Add(string.Format(inv, "Iyy={0:R}", iyy));
                        results.Add(string.Format(inv, "Izz={0:R}", izz));
                        results.Add(string.Format(inv, "Ixy={0:R}", isPhys ? pxy : engIxy));
                        results.Add(string.Format(inv, "Ixz={0:R}", isPhys ? pxz : engIxz));
                        results.Add(string.Format(inv, "Iyz={0:R}", isPhys ? pyz : engIyz));
                        results.Add("inertia_frame=center_of_mass_aligned");
                        results.Add($"inertia_product_sign={(isPhys ? "physics_iso" : "solidworks_engineering")}");
                        results.Add("inertia_unit=kg*m^2");
                        results.Add($"mass_prop_accuracy_level={mpAccLevel}");
                        results.Add(string.Format(inv, "tensor_Ixy={0:R}", pxy));
                        results.Add(string.Format(inv, "tensor_Ixz={0:R}", pxz));
                        results.Add(string.Format(inv, "tensor_Iyz={0:R}", pyz));
                        double[] pMoments;
                        double[][] pAxes;
                        string degen;
                        ComputePrincipalInertia(ixx, iyy, izz, pxy, pxz, pyz, out pMoments, out pAxes, out degen);
                        results.Add(string.Format(inv, "principal_moments=[{0:R},{1:R},{2:R}]", pMoments[0], pMoments[1], pMoments[2]));
                        results.Add(string.Format(inv,
                            "principal_axes=[[{0:R},{1:R},{2:R}],[{3:R},{4:R},{5:R}],[{6:R},{7:R},{8:R}]]",
                            pAxes[0][0], pAxes[0][1], pAxes[0][2],
                            pAxes[1][0], pAxes[1][1], pAxes[1][2],
                            pAxes[2][0], pAxes[2][1], pAxes[2][2]));
                        results.Add($"principal_axes_degeneracy={degen}");
                    }
                }
                else if (analysisType == "geometry")
                {
                    var partDoc = modelDoc as IPartDoc;
                    if (partDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "WRONG_DOCUMENT_TYPE",
                            "analysis_type='geometry' requires a PART document. For an assembly, use analyze_assembly('components' or 'components_flat') for occurrence transforms and analyze_assembly('faces'/'edges', component=...) for component-local topology.");

                    object[] bodies = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                    int bodyCount = bodies != null ? bodies.Length : 0;
                    object[] sheetBodies = partDoc != null
                        ? partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[]
                        : null;
                    int sheetCount = sheetBodies?.Length ?? 0;

                    int totalFaces = 0, totalEdges = 0, totalVerts = 0;
                    // v0.16.1 (P0-1): When a part has 0 solid bodies and >= 1 surface bodies, count sheet-body
                    // faces/edges/vertices so geometry, compare_parts, and surface-chain workflows see real topology.
                    object[] countBodies = bodyCount > 0 ? bodies : sheetBodies;
                    if (countBodies != null)
                    {
                        foreach (var b in countBodies)
                        {
                            var body = b as IBody2;
                            if (body == null) continue;
                            totalFaces += body.GetFaceCount();
                            totalEdges += body.GetEdgeCount();
                            totalVerts += body.GetVertexCount();
                        }
                    }

                    results.Add($"bodies={bodyCount}");
                    if (sheetCount > 0)
                        results.Add($"surface_bodies={sheetCount}");
                    results.Add($"faces={totalFaces}");
                    results.Add($"edges={totalEdges}");
                    results.Add($"vertices={totalVerts}");
                    object[] bboxBodies = countBodies;
                    string bboxMode = (p?.Value<string>("bbox_mode") ?? "auto").Trim().ToLowerInvariant();
                    if (bboxMode != "auto" && bboxMode != "conservative" && bboxMode != "tight")
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"bbox_mode must be 'auto', 'conservative', or 'tight' (got '{bboxMode}').");
                    int gOffset = Math.Max(0, p?.Value<int?>("offset") ?? 0);
                    int gLimit = Math.Max(0, p?.Value<int?>("limit") ?? 0);
                    // Preserve exact v0.5.10 literal guard strings tested by test_v0510_sw2026_fixes.py.
                    bool isLargePart = totalFaces > 300;
                    bool useFastBbox = bboxMode == "conservative" || (bboxMode == "auto" && isLargePart);
                    bool bboxOk = bboxMode == "auto"
                        ? TryReadBoundingBox(bboxBodies, out double[] bboxAuto, fastMode: isLargePart)
                        : TryReadBoundingBox(bboxBodies, out bboxAuto, fastMode: useFastBbox);
                    if (bboxOk)
                    {
                        double[] bbox = bboxAuto;
                        results.Add($"bbox_min_x={R6(bbox[0]):G12}");
                        results.Add($"bbox_min_y={R6(bbox[1]):G12}");
                        results.Add($"bbox_min_z={R6(bbox[2]):G12}");
                        results.Add($"bbox_max_x={R6(bbox[3]):G12}");
                        results.Add($"bbox_max_y={R6(bbox[4]):G12}");
                        results.Add($"bbox_max_z={R6(bbox[5]):G12}");
                        results.Add($"bbox_dx={R6(bbox[3] - bbox[0]):G12}");
                        results.Add($"bbox_dy={R6(bbox[4] - bbox[1]):G12}");
                        results.Add($"bbox_dz={R6(bbox[5] - bbox[2]):G12}");
                        results.Add($"bbox_method={(useFastBbox ? "body_box_conservative" : "extreme_point_tight")}");
                        results.Add($"bbox_is_conservative={(useFastBbox ? "true" : "false")}");
                        if (useFastBbox)
                            results.Add($"bbox_approximation_reason={(bboxMode == "conservative" ? "requested_conservative_mode" : "auto_large_part_over_300_faces_pass_bbox_mode_tight_for_exact")}");
                    }
                    if (bodyCount == 0 && sheetCount > 0)
                    {
                        var invOs = System.Globalization.CultureInfo.InvariantCulture;
                        double osArea;
                        double[] osCentroid;
                        int osFreeEdges, osBoundaryLoops;
                        double[] osNormal;
                        JArray osStations;
                        ComputeOpenSheetMetrics(
                            sheetBodies,
                            out osArea,
                            out osCentroid,
                            out osFreeEdges,
                            out osBoundaryLoops,
                            out osNormal,
                            out osStations);
                        results.Add("output_kind=open_sheet");
                        results.Add(string.Format(invOs, "surface_area={0:R}", osArea));
                        if (osCentroid != null)
                            results.Add(string.Format(invOs, "area_centroid=[{0:R},{1:R},{2:R}]", osCentroid[0], osCentroid[1], osCentroid[2]));
                        results.Add($"free_edge_count={osFreeEdges}");
                        results.Add($"boundary_loops={osBoundaryLoops}");
                        results.Add($"connected_components={sheetCount}");
                        if (osNormal != null)
                            results.Add(string.Format(invOs, "normal_dir=[{0:R},{1:R},{2:R}]", osNormal[0], osNormal[1], osNormal[2]));
                        if (osStations != null && osStations.Count > 0)
                            results.Add($"normal_stations={osStations.ToString(Newtonsoft.Json.Formatting.None)}");
                    }
                    if (isLargePart && gOffset == 0 && gLimit == 0)
                    {
                        results.Add($"face_type_census_skipped=large_part(faces={totalFaces})");
                    }
                    else
                    {
                        results.Add($"face_type_census={BuildFaceTypeCensusJson(bboxBodies, gOffset, gLimit, totalFaces)}");
                        if (bodyCount > 0 && sheetBodies != null && sheetBodies.Length > 0 && gOffset == 0 && gLimit == 0)
                            results.Add($"surface_face_type_census={BuildFaceTypeCensusJson(sheetBodies)}");
                    }
                }
                else if (analysisType == "bodies")
                {
                    // Per-BODY fingerprint (multibody parts — e.g. a FLATTENED assembly STEP):
                    // volume/area/centroid + the body's FACE INDEX RANGE in the same enumeration
                    // ReadFaces walks, so a caller can segment analyze_model(faces) per body and
                    // match bodies to known parts (assembly reconstruction, Phase B 1-3 class).
                    var partDoc = modelDoc as IPartDoc;
                    if (partDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "WRONG_DOCUMENT_TYPE", "analysis_type='bodies' requires a part document.");
                    var root = new JObject();
                    var arr = new JArray();
                    int faceCursor = 0, bidx = 0;
                    object[] bodies = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                    if (bodies != null)
                    {
                        foreach (var b in bodies)
                        {
                            var body = b as IBody2;
                            if (body == null) continue;
                            var bj = new JObject();
                            bj["i"] = bidx++;
                            try
                            {
                                // Imported breps often carry the source product name (Fusion/NX
                                // exports) — free naming for body->part extraction.
                                var bn = body.Name;
                                if (!string.IsNullOrEmpty(bn)) bj["name"] = bn;
                            }
                            catch { }
                            int fc = body.GetFaceCount();
                            bj["face_start"] = faceCursor;
                            bj["face_count"] = fc;
                            faceCursor += fc;
                            bj["edges"] = body.GetEdgeCount();
                            bj["vertices"] = body.GetVertexCount();
                            try
                            {
                                // IBody2.GetMassProperties(density=1): [0..2]=centroid, [3]=volume,
                                // [4]=area (layout sanity-checked live against document totals).
                                var mp = body.GetMassProperties(1.0) as double[];
                                if (mp == null && body.GetMassProperties(1.0) is object[] oa2)
                                    mp = Array.ConvertAll(oa2, o => (double)o);
                                if (mp != null && mp.Length >= 5)
                                {
                                    bj["centroid"] = new JArray { Math.Round(mp[0], 9), Math.Round(mp[1], 9), Math.Round(mp[2], 9) };
                                    bj["volume"] = mp[3];
                                    bj["area"] = mp[4];
                                }
                                double hbv, hba;
                                if (TryGetBodyMassPropsHigherAccuracy(modelDoc, body, out hbv, out hba))
                                {
                                    bj["volume"] = hbv;
                                    bj["area"] = hba;
                                }
                            }
                            catch { }
                            arr.Add(bj);
                        }
                    }
                    root["body_count"] = arr.Count;
                    root["bodies"] = arr;
                    // v0.2.10: Also enumerate surface (sheet) bodies with name, face_count, and total area (m^2)
                    // so surface trim/thicken/knit callers never have to guess sheet-body names.
                    var sheetArr = new JArray();
                    var sBodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                    if (sBodies != null)
                    {
                        int sidx = 0;
                        foreach (var sbObj in sBodies)
                        {
                            var sb = sbObj as IBody2;
                            if (sb == null) continue;
                            var sj = new JObject();
                            sj["i"] = sidx++;
                            try { if (!string.IsNullOrEmpty(sb.Name)) sj["name"] = sb.Name; } catch { }
                            sj["face_count"] = sb.GetFaceCount();
                            sj["edges"] = sb.GetEdgeCount();
                            sj["vertices"] = sb.GetVertexCount();
                            double sArea;
                            double[] sCentroid;
                            int sFreeEdges, sBoundaryLoops;
                            double[] sNormal;
                            JArray sStations;
                            ComputeSingleSheetBodyMetrics(
                                sb,
                                out sArea,
                                out sCentroid,
                                out sFreeEdges,
                                out sBoundaryLoops,
                                out sNormal,
                                out sStations);
                            sj["area"] = Math.Round(sArea, 9);
                            if (sCentroid != null)
                                sj["area_centroid"] = new JArray { Math.Round(sCentroid[0], 9), Math.Round(sCentroid[1], 9), Math.Round(sCentroid[2], 9) };
                            sj["free_edges"] = sFreeEdges;
                            sj["boundary_loops"] = sBoundaryLoops;
                            if (sNormal != null)
                                sj["normal_dir"] = new JArray { Math.Round(sNormal[0], 9), Math.Round(sNormal[1], 9), Math.Round(sNormal[2], 9) };
                            sheetArr.Add(sj);
                        }
                    }
                    root["surface_body_count"] = sheetArr.Count;
                    root["surface_bodies"] = sheetArr;
                    results.Add(root.ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "edges")
                {
                    // Edge list with start/end/MIDPOINT 3D coords — so a caller can pick an edge to
                    // select (e.g. edge_flange's ex/ey/ez = an edge midpoint) WITHOUT blind-guessing
                    // coordinates or reverse-deriving the extrude direction from mass_properties.
                    // Batch-1 Task-3: OPTIONAL near/k/axis narrow this to the k nearest edges to a point
                    // (with an optional direction filter) — a filtered READ, not the full dump. A
                    // parameterless call is byte-for-byte the historical full dump (backward compatible).
                    var partDoc = modelDoc as IPartDoc;
                    if (partDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "WRONG_DOCUMENT_TYPE",
                            "analysis_type='edges' requires a part document.");
                    double[] near = ParseVec3(p?.Value<string>("near"));
                    double[] axis = ParseVec3(p?.Value<string>("axis"));
                    int k = p?.Value<int?>("k") ?? 0;
                    int offset = Math.Max(0, p?.Value<int?>("offset") ?? 0);
                    int limit = Math.Max(0, p?.Value<int?>("limit") ?? 0);
                    JObject edgeAnalysis = ReadEdges(partDoc, near, k, axis, offset, limit);
                    results.Add(edgeAnalysis.ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "faces")
                {
                    // Planar-face list with centroid/normal/area + a stable index — the twin of 'edges'
                    // (ADR-027). Lets a caller pick a face to sketch on (create_sketch on_face + face_index)
                    // WITHOUT a coordinate pick, which is fragile on a revolve end-cap (the face centroid can
                    // sit on the revolve axis/origin → ambiguous SelectByID2). Baby reference-resolver → P1.3.
                    // Batch-1 Task-3: OPTIONAL near/k/axis narrow this to the k nearest faces to a point (with
                    // an optional normal filter). Parameterless call = the historical full dump (compatible).
                    var partDoc = modelDoc as IPartDoc;
                    if (partDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "WRONG_DOCUMENT_TYPE",
                            "analysis_type='faces' requires a part document.");
                    double[] near = ParseVec3(p?.Value<string>("near"));
                    double[] axis = ParseVec3(p?.Value<string>("axis"));
                    int k = p?.Value<int?>("k") ?? 0;
                    int offset = Math.Max(0, p?.Value<int?>("offset") ?? 0);
                    int limit = Math.Max(0, p?.Value<int?>("limit") ?? 0);
                    JObject faceAnalysis = ReadFaces(partDoc, near, k, axis, offset, limit);
                    results.Add(faceAnalysis.ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "features")
                {
                    int offset = Math.Max(0, p?.Value<int?>("offset") ?? 0);
                    int limit = Math.Max(0, p?.Value<int?>("limit") ?? 0);
                    bool lightweight = p?.Value<bool?>("lightweight") ?? false;
                    double rollbackBudgetS = p?.Value<double?>("rollback_budget_s") ?? 0.0;
                    if (rollbackBudgetS < 0.0 || double.IsNaN(rollbackBudgetS) || double.IsInfinity(rollbackBudgetS))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "rollback_budget_s must be a non-negative finite number (0..120).");
                    if (rollbackBudgetS > 120.0) rollbackBudgetS = 120.0;
                    string typeFilterRaw = (p?.Value<string>("type_filter") ?? "").Trim();
                    if (string.IsNullOrEmpty(typeFilterRaw))
                        typeFilterRaw = (p?.Value<string>("name") ?? "").Trim();
                    HashSet<string> typeFilter = null;
                    if (!string.IsNullOrEmpty(typeFilterRaw))
                    {
                        typeFilter = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                        foreach (var tok in typeFilterRaw.Split(new[] { ',' }, StringSplitOptions.RemoveEmptyEntries))
                        {
                            string t = tok.Trim();
                            if (!string.IsNullOrEmpty(t)) typeFilter.Add(t);
                        }
                    }
                    JObject analysis = BuildFeatureTreeAnalysis(modelDoc, offset, limit, lightweight, typeFilter, rollbackBudgetS);
                    results.Add(analysis.ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "sketch")
                {
                    // Detail mode: ONE sketch's full geometry (every segment, rounded), on demand — so
                    // the common 'features' recipe stays cheap and you pay for coordinates only where
                    // you actually need them. Find the sketch feature by its exact tree name.
                    string sketchName = p?.Value<string>("name");
                    if (string.IsNullOrEmpty(sketchName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER",
                            "analysis_type='sketch' requires 'name' (sketch feature name, e.g. 'Sketch2'). " +
                            "Call analysis_type='features' first to list sketch names.");

                    var allNames = new List<string>();
                    var sketchFeat = FindFeatureByName(modelDoc, sketchName, allNames);
                    if (sketchFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FEATURE_NOT_FOUND",
                            $"No feature named '{sketchName}'. Available: {string.Join(", ", allNames)}");

                    var theSketch = sketchFeat.GetSpecificFeature2() as ISketch;
                    if (theSketch == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "WRONG_FEATURE_TYPE",
                            $"Feature '{sketchName}' is not a sketch (type '{sketchFeat.GetTypeName2()}'). " +
                            "Pass a sketch/ProfileFeature name.");

                    var sObj = new JObject();
                    sObj["name"] = sketchFeat.Name;
                    var emittedSegs = new List<ISketchSegment>();
                    sObj["sketch"] = ReadSketch(theSketch, true, emittedSegs); // FULL geometry, rounded
                    var pl = ReadSketchPlane(theSketch);
                    if (pl != null) sObj["plane"] = pl;
                    // v0.9.14: Explicit sketch solve status, constraint count, and dimensions list.
                    try
                    {
                        string skStatus = SketchConstrainedStatusName(theSketch);
                        sObj["status"] = skStatus;
                        sObj["is_fully_defined"] = skStatus == "fully_defined";
                        int relCount = 0;
                        try { relCount = theSketch.RelationManager?.GetRelationsCount(0) ?? 0; } catch { }
                        sObj["constraint_count"] = relCount;
                        var dimsArr = new JArray();
                        var dd = sketchFeat.GetFirstDisplayDimension() as IDisplayDimension;
                        int dguard = 0;
                        while (dd != null && dguard++ < 500)
                        {
                            try
                            {
                                var swd = dd.GetDimension2(0) as SolidWorks.Interop.sldworks.IDimension;
                                if (swd != null)
                                {
                                    dimsArr.Add(new JObject
                                    {
                                        ["name"] = swd.FullName ?? "",
                                        ["value_si"] = R6(swd.SystemValue)
                                    });
                                }
                            }
                            catch { }
                            dd = sketchFeat.GetNextDisplayDimension(dd) as IDisplayDimension;
                        }
                        sObj["dimension_count"] = dimsArr.Count;
                        sObj["dimensions"] = dimsArr;
                        try
                        {
                            bool is3dSk = false;
                            try { is3dSk = theSketch.Is3D(); } catch { }
                            if (!is3dSk && emittedSegs.Count > 0)
                                ExtractSketchDesignIntent(sketchFeat, theSketch, emittedSegs, skStatus == "fully_defined", sObj);
                        }
                        catch { }
                    }
                    catch { }
                    results.Add(sObj.ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "feature_map")
                {
                    // Per-feature geometry ATTRIBUTION via the rollback bar: walk the tree base→end and
                    // for each solid-affecting feature diff the topology against the previous stop — all
                    // INSIDE this call (one compact JSON out, no per-stop raw dumps to the host).
                    // consumed_edges = the deterministic fillet/chamfer edge anchors (they reference the
                    // PRE-feature geometry, exactly IR-ADR-008's provenance rule). Non-destructive: the
                    // bar is restored to the END in finally; nothing is saved; no state_version bump.
                    var partDoc = modelDoc as IPartDoc;
                    if (partDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "WRONG_DOCUMENT_TYPE",
                            "analysis_type='feature_map' requires a part document.");

                    string fromFeature = p?.Value<string>("from_feature");
                    string toFeature = p?.Value<string>("to_feature");
                    int offset = Math.Max(0, p?.Value<int?>("offset") ?? 0);
                    int limit = Math.Max(0, p?.Value<int?>("limit") ?? 0);
                    string errCode, errMsg;
                    JObject mapResult = BuildFeatureMap(modelDoc, partDoc, fromFeature, toFeature,
                        out errCode, out errMsg, offset, limit);
                    if (mapResult == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            errCode ?? "FEATURE_MAP_FAILED", errMsg ?? "feature_map failed.");
                    results.Add(mapResult.ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "loops")
                {
                    var partDoc = modelDoc as IPartDoc;
                    if (partDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "WRONG_DOCUMENT_TYPE",
                            "analysis_type='loops' requires a part document.");

                    int offset = Math.Max(0, p?.Value<int?>("offset") ?? 0);
                    int limit = Math.Max(0, p?.Value<int?>("limit") ?? 0);
                    string toFeature = (p?.Value<string>("to_feature") ?? "").Trim();
                    if (!string.IsNullOrEmpty(toFeature))
                    {
                        if (FindFeatureByName(modelDoc, toFeature, null) == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FEATURE_NOT_FOUND", $"Feature '{toFeature}' not found for loops rollback.");

                        IModelView av = null;
                        bool prevG = true;
                        bool prevT = true;
                        bool rolled = false;
                        IFeatureManager fm = modelDoc.FeatureManager;
                        try
                        {
                            try { av = modelDoc.ActiveView as IModelView; if (av != null) { prevG = av.EnableGraphicsUpdate; av.EnableGraphicsUpdate = false; } } catch { }
                            try { if (fm != null) { prevT = fm.EnableFeatureTree; fm.EnableFeatureTree = false; } } catch { }
                            if (!fm.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToAfterFeature, toFeature))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "ROLLBACK_FAILED", $"Could not move rollback bar after feature '{toFeature}'.");
                            rolled = true;
                            var rbLoops = ReadFaceLoops(partDoc, offset, limit);
                            rbLoops["rolled_back_to"] = toFeature;
                            results.Add(rbLoops.ToString(Newtonsoft.Json.Formatting.None));
                        }
                        finally
                        {
                            if (rolled) { try { fm.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToEnd, ""); } catch { } }
                            try { if (fm != null) fm.EnableFeatureTree = prevT; } catch { }
                            try { if (av != null) av.EnableGraphicsUpdate = prevG; } catch { }
                        }
                    }
                    else
                    {
                        results.Add(ReadFaceLoops(partDoc, offset, limit).ToString(Newtonsoft.Json.Formatting.None));
                    }
                }
                else
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "UNSUPPORTED_ANALYSIS_TYPE",
                        $"analysis_type '{analysisType}' is not supported. Supported: mass_properties, geometry, bodies, edges, faces, features, sketch, feature_map, loops.");
                }

                // AnalyzeModel does NOT increment state_version — read-only, same pattern as VerifyState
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
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = results,
                        Dimensions = new List<string>()
                    },
                    Error = null
                };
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
            finally
            {
                _analysisPrecision = 6;
            }
        }

        // get_selection — report what the USER currently has selected in the SolidWorks GUI, mapped to the
        // SAME stable indices analyze_model(faces/edges) reports. The INVERSE of index-based selection
        // (ADR-033): instead of the AI telling SW "select face i", the human picks in the GUI and the AI
        // reads back which face/edge index it was — so a user can point at geometry mid-conversation and the
        // AI acts on it (face → create_sketch(on_face, face_index); edge → add_edge_feature(edge_indices)).
        // Read-only: does NOT clear the selection (would wipe the user's pick) and does NOT bump
        // state_version (same pattern as AnalyzeModel/VerifyState). Baby reference-resolver → feeds P1.3.
        public ExecutionResponse GetSelection(ToolRequest request)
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

                var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                int count = selMgr?.GetSelectedObjectCount2(-1) ?? 0;

                // Enumerate part faces/edges LAZILY — only when a face/edge is actually in the selection — so
                // a vertex/plane/empty selection costs no body-walk. Same enumeration analyze_model uses, so
                // the matched index is the one create_sketch(face_index)/add_edge_feature(edge_indices) expect.
                var partDoc = modelDoc as IPartDoc;
                List<IFace2> allFaces = null;
                List<IEdge> allEdges = null;

                var selArr = new JArray();
                for (int s = 1; s <= count; s++)
                {
                    // GetSelectedObjectType3 → swSelectType_e (inlined ints, ADR-018): 1=EDGES, 2=FACES,
                    // 3=VERTICES, 4=DATUMPLANES. (Never cast to the swconst enum TYPE → would load swconst.dll.)
                    int t = selMgr.GetSelectedObjectType3(s, -1);
                    object obj = selMgr.GetSelectedObject6(s, -1);
                    JObject so;
                    if (t == 2 && obj is IFace2 selFace)
                    {
                        if (allFaces == null) allFaces = FlattenFaces(partDoc);
                        int i = IndexByJson(allFaces, BuildFaceJson(selFace, -1), BuildFaceJson);
                        so = BuildFaceJson(selFace, i);
                        so["type"] = "face";
                    }
                    else if (t == 1 && obj is IEdge selEdge)
                    {
                        if (allEdges == null) allEdges = FlattenEdges(partDoc);
                        int i = IndexByJson(allEdges, BuildEdgeJson(selEdge, -1), BuildEdgeJson);
                        so = BuildEdgeJson(selEdge, i);
                        so["type"] = "edge";
                    }
                    else if (t == 3 && obj is IVertex selVert)
                    {
                        so = new JObject { ["type"] = "vertex" };
                        var pt = selVert.GetPoint() as double[];
                        if (pt != null && pt.Length >= 3)
                            so["point"] = new JArray { R6(pt[0]), R6(pt[1]), R6(pt[2]) };
                    }
                    else if (t == 4)
                    {
                        so = new JObject { ["type"] = "plane", ["name"] = (obj as IFeature)?.Name };
                    }
                    else
                    {
                        so = new JObject { ["type"] = "other", ["sw_type"] = t };
                    }
                    selArr.Add(so);
                }

                var root = new JObject();
                root["selected_count"] = count;
                root["selection"] = selArr;

                // Read-only, same response shape as AnalyzeModel — does NOT bump state_version, no MarkComplete.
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
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = (modelDoc.SketchManager.ActiveSketch as IFeature)?.Name,
                        Features = new List<string> { root.ToString(Newtonsoft.Json.Formatting.None) },
                        Dimensions = new List<string>()
                    },
                    Error = null
                };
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

        // Flatten all solid-body faces / edges in the SAME order analyze_model walks (GetBodies2(swSolidBody,
        // true) → GetFaces()/GetEdges()), so a list index here equals the `i` analyze_model reports.
        private List<IFace2> FlattenFaces(IPartDoc partDoc)
        {
            var list = new List<IFace2>();
            object[] bodies = partDoc?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
            if (bodies != null)
                foreach (var b in bodies)
                {
                    var body = b as IBody2;
                    if (body == null) continue;
                    object[] fs = body.GetFaces() as object[];
                    if (fs == null) continue;
                    foreach (var f in fs) { var fa = f as IFace2; if (fa != null) list.Add(fa); }
                }
            return list;
        }

        private List<IEdge> FlattenEdges(IPartDoc partDoc)
        {
            var list = new List<IEdge>();
            object[] bodies = partDoc?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
            if (bodies != null)
                foreach (var b in bodies)
                {
                    var body = b as IBody2;
                    if (body == null) continue;
                    object[] es = body.GetEdges() as object[];
                    if (es == null) continue;
                    foreach (var e in es) { var ed = e as IEdge; if (ed != null) list.Add(ed); }
                }
            return list;
        }

        // Match a selected entity to its index in the enumerated list by GEOMETRY: build each candidate's
        // JSON (idx -1, so the `i` field doesn't interfere) and DeepEquals it against the selected entity's
        // JSON. Reuses the SAME BuildFaceJson/BuildEdgeJson readers, so the match key is exactly the reported
        // geometry. (We can't use IEntity.IsSameAs — not exposed by this interop version — and RCW reference
        // equality is unreliable across separate COM calls.) Collisions need two geometrically identical
        // entities, which a valid solid doesn't have. -1 if no match.
        private static int IndexByJson<T>(List<T> items, JObject target, Func<T, int, JObject> build)
        {
            for (int i = 0; i < items.Count; i++)
                if (JToken.DeepEquals(build(items[i], -1), target)) return i;
            return -1;
        }

        // -----------------------------------------------------------------------
        // analyze_model "features" helpers — read-only feature-tree extraction.
        // -----------------------------------------------------------------------

        // Tree folders / lights carry no design intent; skip them so the output is just
        // the meaningful feature tree (sketches, solid features, patterns, planes, equations).
        private static readonly HashSet<string> NoiseFeatureTypes = new HashSet<string>
        {
            "HistoryFolder", "SensorFolder", "CommentsFolder", "FavoriteFolder", "DetailCabinet",
            "MaterialFolder", "EnvironmentFolder", "DocsFolder", "BlocksFolder", "SunFolder",
            "AmbientLight", "DirectionLight", "PointLight", "SpotLight",
            // UI / annotation / body-container folders that carry no design intent — they leaked into
            // the feature list (8 of the gear's 25 "features" were these). Equations have their own
            // section (ReadEquations), so the EqnFolder entry is redundant too.
            "SelectionSetFolder", "NotesAreaFtrFolder", "SurfaceBodyFolder", "SolidBodyFolder",
            "EnvFolder", "InkMarkupFolder", "EqnFolder",
            // Sheet-metal cut-list folder ("Sheet<1>" under Solid Bodies) — a UI container, no design
            // intent (it also broke feature_map's baseline: rolling before it no-ops, 4-1 live).
            "CutListFolder",
            // Table / feature-group / rendering / annotation folders that cannot be rolled back before
            // (e.g. 'Tables' ConfigTableFolder broke default full-tree feature_map on koleso/disk).
            "ConfigTableFolder", "TableFolder", "DesignTableFolder", "FtrFolder", "LightsFolder",
            "AppearanceFolder", "SceneFolder", "CameraFolder", "DimXpertFolder", "LiveSectionFolder",
            "WeldmentTableFolder", "Folder"
        };

        // v0.15.4: Single-STA guard to skip expensive AccessSelections() feature-tree rollbacks
        // on large multi-body surfacing parts (prevents 120s timeouts and SW RPC_E_DISCONNECTED crashes).
        private bool _skipAccessSelections = false;
        // v0.27.0: Incremental forward-rollback optimization during filtered batch feature extraction
        // so consecutive TrimRefSurface/SewRefSurface/DeleteBody reads rebuild only the delta features
        // instead of rolling forward to the end of a 1,000+ feature tree on every trim.
        private bool _deferTrimRollbackRestore = false;
        private bool _trimRollbackActive = false;

        private JObject BuildFeatureTreeAnalysis(IModelDoc2 modelDoc, int offset = 0, int limit = 0, bool lightweight = false, HashSet<string> typeFilter = null, double rollbackBudgetS = 0.0)
        {
            var root = new JObject();
            var featArr = new JArray();
            int meaningful = 0;
            bool paged = offset > 0 || limit > 0;
            int endIdx = limit > 0 ? offset + limit : int.MaxValue;
            bool hasFilter = typeFilter != null && typeFilter.Count > 0;

            // Count solid + sheet bodies cheaply (<5ms) to auto-engage rollback protection on large surfacing parts.
            int solidBodies = 0;
            int sheetBodies = 0;
            try
            {
                var pd = modelDoc as IPartDoc;
                if (pd != null)
                {
                    var sb = pd.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                    var sh = pd.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                    solidBodies = sb?.Length ?? 0;
                    sheetBodies = sh?.Length ?? 0;
                }
            }
            catch { }
            int totalBodies = solidBodies + sheetBodies;

            bool prevSkip = _skipAccessSelections;
            bool prevDefer = _deferTrimRollbackRestore;
            bool rollbackSkipped = lightweight || sheetBodies >= 25 || totalBodies >= 100;
            _skipAccessSelections = rollbackSkipped;
            _deferTrimRollbackRestore = hasFilter && !rollbackSkipped;
            _trimRollbackActive = false;
            var sw = System.Diagnostics.Stopwatch.StartNew();
            const long SoftBudgetMs = 55000;
            long softBudgetMs = hasFilter ? 85000 : SoftBudgetMs;
            long rollbackCutoffMs = hasFilter ? 80000 : 25000;
            if (rollbackBudgetS > 0.0)
            {
                rollbackCutoffMs = (long)(rollbackBudgetS * 1000.0);
                softBudgetMs = Math.Max(softBudgetMs, rollbackCutoffMs + 10000);
            }
            bool budgetExceeded = false;

            try
            {
                var seen = new HashSet<string>();
                var seenDims = new HashSet<string>();
                var priorFeatureNames = new HashSet<string>(StringComparer.Ordinal);
                if (hasFilter)
                {
                    // v0.27.0: For filtered reads (e.g. TrimRefSurface,SewRefSurface,DeleteBody), collect matched
                    // features first (fast walk) and evaluate in REVERSE tree order (end -> start).
                    // Moving the SolidWorks rollback bar strictly BACKWARD crosses feature folders cleanly
                    // and avoids downstream B-Rep rebuilds (~10-50x faster than forward/ToEnd rollbacks).
                    var matchedList = new List<Tuple<IFeature, int, string>>();
                    var feat = modelDoc.FirstFeature() as IFeature;
                    int guard = 0;
                    while (feat != null && guard++ < 5000)
                    {
                        string type = feat.GetTypeName2() ?? "";
                        if (!NoiseFeatureTypes.Contains(type) && seen.Add(feat.Name))
                        {
                            if (typeFilter.Contains(type) && (!paged || (meaningful >= offset && meaningful < endIdx)))
                                matchedList.Add(Tuple.Create(feat, meaningful, (string)null));
                            meaningful++;
                        }
                        var sub = feat.GetFirstSubFeature() as IFeature;
                        int subGuard = 0;
                        while (sub != null && subGuard++ < 2000)
                        {
                            string stype = sub.GetTypeName2() ?? "";
                            if (!NoiseFeatureTypes.Contains(stype) && seen.Add(sub.Name))
                            {
                                if (typeFilter.Contains(stype) && (!paged || (meaningful >= offset && meaningful < endIdx)))
                                    matchedList.Add(Tuple.Create(sub, meaningful, feat.Name));
                                meaningful++;
                            }
                            sub = sub.GetNextSubFeature() as IFeature;
                        }
                        feat = feat.GetNextFeature() as IFeature;
                    }

                    var revOut = new List<JObject>();
                    for (int mi = matchedList.Count - 1; mi >= 0; mi--)
                    {
                        if (revOut.Count > 0 && sw.ElapsedMilliseconds >= softBudgetMs)
                        {
                            budgetExceeded = true;
                            break;
                        }
                        var item = matchedList[mi];
                        var mf = item.Item1;
                        if (_deferTrimRollbackRestore)
                        {
                            try
                            {
                                if (modelDoc.FeatureManager.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToAfterFeature, mf.Name))
                                    _trimRollbackActive = true;
                            }
                            catch { }
                        }
                        var bj = BuildFeatureJson(mf, modelDoc, seenDims, false);
                        if (!string.IsNullOrEmpty(item.Item3)) bj["in_folder"] = item.Item3;
                        bj["tree_index"] = item.Item2;
                        revOut.Add(bj);
                    }
                    revOut.Reverse();
                    foreach (var obj in revOut) featArr.Add(obj);
                }
                else
                {
                var feat = modelDoc.FirstFeature() as IFeature;
                int guard = 0;
                while (feat != null && guard++ < 5000)
                {
                    if (!_skipAccessSelections && sw.ElapsedMilliseconds >= rollbackCutoffMs)
                    {
                        _skipAccessSelections = true;
                        rollbackSkipped = true;
                    }
                    string type = feat.GetTypeName2() ?? "";
                    if (!NoiseFeatureTypes.Contains(type) && seen.Add(feat.Name))
                    {
                        if (!budgetExceeded && (!paged || (meaningful >= offset && meaningful < endIdx)))
                        {
                            if (featArr.Count > 0 && sw.ElapsedMilliseconds >= softBudgetMs)
                            {
                                budgetExceeded = true;
                            }
                            else
                            {
                                featArr.Add(BuildFeatureJson(feat, modelDoc, seenDims, false, priorFeatureNames));
                            }
                        }
                        meaningful++;
                    }
                    priorFeatureNames.Add(feat.Name);

                    var sub = feat.GetFirstSubFeature() as IFeature;
                    int subGuard = 0;
                    while (sub != null && subGuard++ < 2000)
                    {
                        string stype = sub.GetTypeName2() ?? "";
                        if (!NoiseFeatureTypes.Contains(stype) && seen.Add(sub.Name))
                        {
                            if (!budgetExceeded && (!paged || (meaningful >= offset && meaningful < endIdx)))
                            {
                                if (featArr.Count > 0 && sw.ElapsedMilliseconds >= softBudgetMs)
                                {
                                    budgetExceeded = true;
                                }
                                else
                                {
                                    var sj = BuildFeatureJson(sub, modelDoc, seenDims, false, priorFeatureNames);
                                    sj["in_folder"] = feat.Name;
                                    featArr.Add(sj);
                                }
                            }
                            meaningful++;
                        }
                        priorFeatureNames.Add(sub.Name);
                        sub = sub.GetNextSubFeature() as IFeature;
                    }

                    feat = feat.GetNextFeature() as IFeature;
                }
                }
            }
            finally
            {
                if (_trimRollbackActive)
                {
                    try { modelDoc.FeatureManager.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToEnd, ""); } catch { }
                    _trimRollbackActive = false;
                }
                _deferTrimRollbackRestore = prevDefer;
                _skipAccessSelections = prevSkip;
            }

            root["feature_count"] = featArr.Count;
            if (paged || budgetExceeded)
            {
                root["total_features"] = meaningful;
                root["offset"] = offset;
                if (limit > 0) root["limit"] = limit;
                root["has_more"] = (offset + featArr.Count) < meaningful;
            }
            if (budgetExceeded)
            {
                root["budget_exceeded"] = true;
                root["next_offset"] = offset + featArr.Count;
            }
            if (rollbackSkipped)
            {
                root["rollback_skipped"] = true;
                var missingAnchorArr = new JArray();
                foreach (var tok in featArr)
                {
                    var fo = tok as JObject;
                    if (fo == null) continue;
                    string fn = fo.Value<string>("name") ?? "";
                    bool miss = false;
                    var fl = fo["fillet"] as JObject;
                    if (fl != null && (fl.Value<bool?>("edges_unavailable") ?? false)) miss = true;
                    var ch = fo["chamfer"] as JObject;
                    if (!miss && ch != null && (ch.Value<bool?>("edges_unavailable") ?? false)) miss = true;
                    var mi = fo["mirror"] as JObject;
                    if (!miss && mi != null && mi["plane_access_error"] != null) miss = true;
                    var ex = fo["extrude"] as JObject;
                    if (!miss && ex != null && ex["region_anchor_error"] != null) miss = true;
                    if (miss && !string.IsNullOrEmpty(fn)) missingAnchorArr.Add(fn);
                }
                if (missingAnchorArr.Count > 0)
                {
                    root["missing_anchor_features"] = missingAnchorArr;
                    root["missing_anchor_followup_hint"] =
                        "Re-query with analyze_model(analysis_type='features', name='Fillet,Chamfer', rollback_budget_s=60) or analyze_model(analysis_type='feature_map', from_feature='<feature>').";
                }
            }
            root["features"] = featArr;
            // v0.5.13: Equations are document-global; only read them on unpaged calls or page 0 to avoid
            // redundant COM reads on every paginated chunk of large parts.
            root["equations"] = (!paged || offset == 0) ? ReadEquations(modelDoc) : new JArray();
            return root;
        }

        // seenDims: cross-feature dimension dedup (null = no dedup, e.g. a single-sketch read).
        // fullSketch: true = emit every sketch segment (the 'sketch' detail mode); false = a compact
        // summary (counts + an inline circle for the common single-full-circle profile, no segments).
        private JObject BuildFeatureJson(IFeature feat, IModelDoc2 modelDoc, HashSet<string> seenDims, bool fullSketch, HashSet<string> priorFeatureNames = null)
        {
            var fj = new JObject();
            fj["name"] = feat.Name;
            string type = feat.GetTypeName2() ?? "";
            fj["type"] = type;
            // Only emit suppressed when TRUE — 'suppressed:false' on every feature was pure noise.
            try { if (feat.IsSuppressed()) fj["suppressed"] = true; } catch { }

            var dims = ReadDisplayDimensions(feat, seenDims);
            if (string.Equals(type, "SheetMetal", StringComparison.OrdinalIgnoreCase))
            {
                try
                {
                    var smDef = feat.GetDefinition() as ISheetMetalFeatureData;
                    if (smDef != null && smDef.Thickness > 0)
                    {
                        string docTitle = System.IO.Path.GetFileNameWithoutExtension(modelDoc.GetTitle() ?? "Part");
                        string tName = $"Thickness@{feat.Name}@{docTitle}.Part";
                        bool already = false;
                        foreach (var tok in dims)
                        {
                            if (string.Equals(tok?["name"]?.ToString(), tName, StringComparison.OrdinalIgnoreCase))
                            { already = true; break; }
                        }
                        if (!already)
                        {
                            dims.Add(new JObject
                            {
                                ["name"] = tName,
                                ["value_si"] = Math.Round(smDef.Thickness, Math.Max(6, _analysisPrecision))
                            });
                        }
                    }
                }
                catch { }
            }
            if (dims.Count > 0) fj["dimensions"] = dims;

            var sketch = feat.GetSpecificFeature2() as ISketch;
            if (sketch != null)
            {
                var sk = ReadSketch(sketch, fullSketch);
                // Skip empty sketches (e.g. the Origin's degenerate sketch emitted "counts":{} noise).
                var counts = sk["counts"] as JObject;
                bool hasContent = (counts != null && counts.Count > 0)
                                  || sk["circle"] != null
                                  || (sk["segments"] is JArray segs && segs.Count > 0);
                if (hasContent)
                {
                    fj["sketch"] = sk;
                    var plane = ReadSketchPlane(sketch);
                    if (plane != null)
                    {
                        if (plane.Value<string>("support_kind") == "ref_plane" && plane["support_name"] == null)
                        {
                            try
                            {
                                var spParents = feat.GetParents() as object[];
                                if (spParents != null)
                                {
                                    foreach (var po in spParents)
                                    {
                                        if (po is IFeature pf && string.Equals(pf.GetTypeName2(), "RefPlane", StringComparison.OrdinalIgnoreCase) && !string.IsNullOrEmpty(pf.Name))
                                        {
                                            plane["support_name"] = pf.Name;
                                            break;
                                        }
                                    }
                                }
                            }
                            catch { }
                        }
                        fj["plane"] = plane;
                    }
                }
            }

            if (type == "CirPattern" || type == "LPattern" || type == "APattern")
                TryReadPattern(feat, type, modelDoc, fj);
            else if (type == "SM3dBend")
                TryReadSketchedBend(feat, modelDoc, fj);
            else if (type == "SMBaseFlange")
                TryReadBaseFlange(feat, modelDoc, fj);
            else if (type == "EdgeFlange")
                TryReadEdgeFlange(feat, modelDoc, fj);
            else if (type == "MirrorPattern" || type == "MirrorSolid")
                TryReadMirror(feat, modelDoc, fj, priorFeatureNames);
            else if (type == "HoleWzd")
                TryReadHoleWizard(feat, modelDoc, fj);

            // Extrude/cut end-condition + depth (blind) + reverse flag, so a rebuild knows HOW it was made.
            var ex = ReadExtrude(feat, type, modelDoc);
            if (ex != null)
            {
                fj["extrude"] = ex;
                if (type == "ICE")
                {
                    fj["raw_type"] = "ICE";
                    string op = ex.Value<string>("operation");
                    if (op == "boss") fj["effective_type"] = "Boss";
                    else if (op == "cut") fj["effective_type"] = "Cut";
                }
            }
            var revolve = ReadRevolve(feat, modelDoc);
            if (revolve != null) fj["revolve"] = revolve;

            // v0.8.3 / v0.8.5: Record parent ProfileFeature name for sketch-consuming features so auto-IR
            // can associate non-adjacent or absorbed/shared sketches. Check GetParents() first, then GetFirstSubFeature().
            if (ex != null || revolve != null || type == "SMBaseFlange" || type == "Helix")
            {
                try
                {
                    string foundSketch = null;
                    var parents = feat.GetParents() as object[];
                    if (parents != null)
                    {
                        foreach (var po in parents)
                        {
                            var pf = po as IFeature;
                            var ptn = pf?.GetTypeName2();
                            if (pf != null && (ptn == "ProfileFeature" || ptn == "BeltProfileFeature"))
                            {
                                foundSketch = pf.Name;
                                break;
                            }
                        }
                    }
                    if (foundSketch == null)
                    {
                        var sf = feat.GetFirstSubFeature() as IFeature;
                        int sguard = 0;
                        while (sf != null && sguard++ < 50)
                        {
                            var stn = sf.GetTypeName2();
                            if (stn == "ProfileFeature" || stn == "BeltProfileFeature")
                            {
                                foundSketch = sf.Name;
                                break;
                            }
                            sf = sf.GetNextSubFeature() as IFeature;
                        }
                    }
                    if (foundSketch != null) fj["parent_sketch"] = foundSketch;
                }
                catch { }
            }

            // Stage S1-S3 + v0.3.0 reverse extraction: Helix, Sweep, Loft, Surface-Extrude, Knit, Thicken, Combine,
            // Hem, CurvePattern, SurfaceTrim, MoveCopyBody.
            TryReadHelix(feat, fj);
            TryReadSweep(feat, modelDoc, fj);
            TryReadLoft(feat, modelDoc, fj);
            TryReadRib(feat, fj);
            TryReadSurfaceExtrude(feat, fj);
            TryReadSurfaceRevolve(feat, type, fj);
            TryReadSurfaceKnit(feat, modelDoc, fj);
            TryReadThicken(feat, fj);
            TryReadCombine(feat, fj);
            TryReadHem(feat, modelDoc, fj);
            TryReadCurvePattern(feat, modelDoc, fj);
            TryReadSurfaceTrim(feat, modelDoc, fj);
            TryReadMoveCopyBody(feat, modelDoc, fj);
            TryReadChamfer(feat, modelDoc, fj);
            TryReadFillet(feat, modelDoc, fj);
            TryReadShell(feat, modelDoc, fj);
            TryReadMiterFlange(feat, fj);
            TryReadClosedCorner(feat, fj);
            TryReadConvertToSheetMetal(feat, fj);
            TryReadSplitBody(feat, fj);
            TryReadScale(feat, type, modelDoc, fj);
            TryReadRefAxis(feat, type, fj);
            TryReadStageS5Features(feat, type, modelDoc, fj);
            TryReadPlanarUntrimDraft(feat, modelDoc, type, fj);

            return fj;
        }

        private static void TryReadScale(IFeature feat, string type, IModelDoc2 modelDoc, JObject fj)
        {
            if (type != "Scale") return;
            try
            {
                var sd = feat.GetDefinition() as IScaleFeatureData;
                if (sd == null) return;
                bool isUniform = sd.IsUniform;
                int scaleType = sd.Type;
                string typeStr = scaleType == (int)swScaleType_e.swScaleAboutOrigin
                    ? "origin"
                    : (scaleType == (int)swScaleType_e.swScaleAboutCoordinateSystem ? "coordinate_system" : "centroid");
                double uFactor = 0.0, sx = 0.0, sy = 0.0, sz = 0.0;
                try { uFactor = sd.ScaleUniform; } catch { }
                try { sx = sd.ScaleX; } catch { }
                try { sy = sd.ScaleY; } catch { }
                try { sz = sd.ScaleZ; } catch { }
                if (isUniform)
                {
                    if (uFactor <= 0.0 && sx > 0.0) uFactor = sx;
                    if (sx <= 0.0) sx = uFactor;
                    if (sy <= 0.0) sy = uFactor;
                    if (sz <= 0.0) sz = uFactor;
                }
                else
                {
                    if (uFactor <= 0.0) uFactor = sx;
                }

                var sj = new JObject
                {
                    ["type"] = typeStr,
                    ["uniform"] = isUniform,
                    ["factor"] = Math.Round(uFactor, 9),
                    ["scale_x"] = Math.Round(sx, 9),
                    ["scale_y"] = Math.Round(sy, 9),
                    ["scale_z"] = Math.Round(sz, 9),
                };

                bool accessed = false;
                try
                {
                    accessed = sd.AccessSelections(modelDoc, null);
                    if (accessed)
                    {
                        var bodiesArr = new JArray();
                        try
                        {
                            var bObj = sd.Bodies as object[];
                            if (bObj != null)
                            {
                                foreach (var bo in bObj)
                                {
                                    if (bo is IBody2 b && !string.IsNullOrEmpty(b.Name))
                                        bodiesArr.Add(b.Name);
                                }
                            }
                        }
                        catch { }
                        if (bodiesArr.Count > 0) sj["bodies"] = bodiesArr;
                        try
                        {
                            if (sd.CoordinateSystem is IFeature csFeat && !string.IsNullOrEmpty(csFeat.Name))
                                sj["coordinate_system"] = csFeat.Name;
                        }
                        catch { }
                    }
                }
                catch { }
                finally
                {
                    if (accessed)
                    {
                        try { sd.ReleaseSelectionAccess(); } catch { }
                    }
                }

                fj["scale"] = sj;
            }
            catch { }
        }

        private static void TryReadSurfaceRevolve(IFeature feat, string type, JObject fj)
        {
            if (type != "RevolvRefSurf") return;
            try
            {
                double ang = 0.0;
                bool revDir = false;
                object def = feat.GetDefinition();
                if (def is ISurfRevolveFeatureData srd)
                {
                    ang = srd.GetRevolutionAngle(true);
                    revDir = srd.ReverseDirection;
                }
                else if (def is IRevolveFeatureData2 rd)
                {
                    ang = rd.GetRevolutionAngle(true);
                    revDir = rd.ReverseDirection;
                }
                if (ang <= 0) ang = Math.PI * 2.0;
                // v0.23.1: Preserve full 2*pi precision (6-decimal truncation 6.283185 -> 359.999982 deg
                // leaves a micro-seam on SW2026 RevolvRefSurf and causes InsertThicken to return null).
                double exactAngle = Math.Abs(ang - Math.PI * 2.0) < 1e-5
                    ? Math.PI * 2.0
                    : Math.Round(ang, 12);
                var sr = new JObject
                {
                    ["angle"] = exactAngle,
                    ["reverse"] = revDir,
                };
                fj["surface_revolve"] = sr;
            }
            catch { }
        }

        private void TryReadPlanarUntrimDraft(IFeature feat, IModelDoc2 modelDoc, string type, JObject fj)
        {
            // v0.24.0: Zero-AccessSelections readback for PlanarSurface, UnTrimRefSurf, and Draft
            // (discovered on 1,066-feature PlayStation 5 DualSense controller benchmark).
            try
            {
                if (type == "PlanarSurface")
                {
                    var parents = new JArray();
                    var pArr = feat.GetParents() as object[];
                    if (pArr != null)
                    {
                        foreach (var po in pArr)
                        {
                            var pf = po as IFeature;
                            if (pf != null && !string.IsNullOrEmpty(pf.Name)) parents.Add(pf.Name);
                        }
                    }
                    fj["planar_surface"] = new JObject { ["parent_features"] = parents };
                }
                else if (type == "UnTrimRefSurf")
                {
                    var parents = new JArray();
                    var pArr = feat.GetParents() as object[];
                    if (pArr != null)
                    {
                        foreach (var po in pArr)
                        {
                            var pf = po as IFeature;
                            if (pf != null && !string.IsNullOrEmpty(pf.Name)) parents.Add(pf.Name);
                        }
                    }
                    fj["untrim_surface"] = new JObject { ["parent_features"] = parents };
                }
                else if (type == "Draft")
                {
                    var dj = new JObject();
                    var dd = feat.GetDefinition() as IDraftFeatureData2;
                    if (dd != null)
                    {
                        try { dj["angle_deg"] = Math.Round(dd.Angle * 180.0 / Math.PI, 6); } catch { }
                        try { dj["reverse"] = dd.ReverseDirection; } catch { }
                        try { dj["draft_type"] = dd.Type; } catch { }
                    }
                    // v0.26.8: Populate parent_features + neutral plane from GetParents() (zero AccessSelections)
                    // and drafted face anchors from feat.GetFaces() so thin_ir_mapper can auto-map Draft on SW2024/SW2026.
                    var dParents = new JArray();
                    string neutralPlane = null;
                    try
                    {
                        var pArr = feat.GetParents() as object[];
                        if (pArr != null)
                        {
                            foreach (var po in pArr)
                            {
                                var pf = po as IFeature;
                                if (pf == null || string.IsNullOrEmpty(pf.Name)) continue;
                                dParents.Add(pf.Name);
                                if (neutralPlane == null && string.Equals(pf.GetTypeName2(), "RefPlane", StringComparison.OrdinalIgnoreCase))
                                {
                                    var rp = pf.GetSpecificFeature2() as IRefPlane;
                                    var td = rp?.Transform?.ArrayData as double[];
                                    if (td != null && td.Length >= 12)
                                    {
                                        string ax = PrincipalAxis(td[6], td[7], td[8]);
                                        string dp = DefaultPlaneForAxis(ax);
                                        if (dp != null && Math.Abs(ax == "X" ? td[9] : ax == "Y" ? td[10] : td[11]) < 1e-6)
                                            neutralPlane = dp;
                                    }
                                    if (neutralPlane == null) neutralPlane = pf.Name;
                                }
                            }
                        }
                    }
                    catch { }
                    if (dParents.Count > 0) dj["parent_features"] = dParents;
                    if (!string.IsNullOrEmpty(neutralPlane)) dj["plane"] = neutralPlane;
                    try
                    {
                        var fa = new JArray();
                        var dFaces = feat.GetFaces() as object[];
                        if (dFaces != null && dFaces.Length > 0)
                        {
                            foreach (var fo in dFaces)
                            {
                                if (fo is IFace2 f2)
                                {
                                    var fj2 = BuildFaceJson(f2, -1);
                                    if (fj2["point"] != null) fa.Add(fj2);
                                }
                            }
                        }
                        if (fa.Count == 0 && dd != null && modelDoc != null && !_skipAccessSelections)
                        {
                            bool dacc = false;
                            try
                            {
                                dacc = dd.AccessSelections(modelDoc as ModelDoc2, null);
                                var ftd = dd.FacesToDraft as object[];
                                if (ftd != null)
                                {
                                    foreach (var fo in ftd)
                                    {
                                        if (fo is IFace2 f2)
                                        {
                                            var fj2 = BuildFaceJson(f2, -1);
                                            if (fj2["point"] != null) fa.Add(fj2);
                                        }
                                    }
                                }
                                if (fa.Count == 0)
                                {
                                    // v0.26.13: Parting Line Draft (draft_type=1) stores edges in PartingLines;
                                    // extract their adjacent faces as face_anchors.
                                    var pls = dd.PartingLines as object[];
                                    if (pls != null)
                                    {
                                        var seenF = new HashSet<string>();
                                        foreach (var po in pls)
                                        {
                                            var adj = (po as IEdge)?.GetTwoAdjacentFaces2() as object[];
                                            if (adj == null) continue;
                                            foreach (var ao in adj)
                                            {
                                                if (ao is IFace2 f2)
                                                {
                                                    var fj2 = BuildFaceJson(f2, -1);
                                                    var pt = fj2["point"] as JArray;
                                                    if (pt != null && pt.Count >= 3 && seenF.Add($"{pt[0]},{pt[1]},{pt[2]}"))
                                                        fa.Add(fj2);
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            catch { }
                            finally
                            {
                                if (dacc) { try { dd.ReleaseSelectionAccess(); } catch { } }
                            }
                        }
                        if (fa.Count > 0) dj["face_anchors"] = fa;
                    }
                    catch { }
                    fj["draft"] = dj;
                }
                else if (type == "CosmeticThread")
                {
                    var ctj = new JObject();
                    var ctParents = ParentFeatureNames(feat, false);
                    if (ctParents.Count > 0) ctj["parent_features"] = ctParents;
                    double ctDiam = 0.0;
                    double ctDepth = 0.0;
                    int ctEndCond = 0;
                    string ctCallout = null;
                    var ct = feat.GetDefinition() as ICosmeticThreadFeatureData;
                    if (ct != null)
                    {
                        try { ctDiam = ct.Diameter; } catch { }
                        try { ctDepth = ct.BlindDepth; } catch { }
                        try { ctEndCond = ct.EndCondition; } catch { }
                        try { ctCallout = ct.ThreadCallout; } catch { }
                    }
                    // Fallback to display dimensions (SW convention: D2=diameter, D1=depth) when definition returns 0
                    if (fj["dimensions"] is JArray ctDims)
                    {
                        foreach (var tok in ctDims)
                        {
                            string dn = tok?["name"]?.ToString() ?? "";
                            double dv = 0.0;
                            try { dv = tok["value_si"].Value<double>(); } catch { }
                            if (dv <= 0.0) continue;
                            if (ctDiam <= 0.0 && dn.StartsWith("D2@", StringComparison.OrdinalIgnoreCase)) ctDiam = dv;
                            else if (ctDepth <= 0.0 && dn.StartsWith("D1@", StringComparison.OrdinalIgnoreCase)) ctDepth = dv;
                        }
                    }
                    if (ctDiam > 0.0) ctj["diameter"] = R6(ctDiam);
                    if (ctDepth > 0.0) ctj["blind_depth"] = R6(ctDepth);
                    if (ctEndCond > 0) ctj["end_condition"] = ctEndCond;
                    if (!string.IsNullOrWhiteSpace(ctCallout)) ctj["callout"] = ctCallout.Trim();
                    bool isThrough = (ctEndCond == 2 || ctEndCond == 3) && ctDepth <= 1e-9;
                    ctj["through"] = isThrough;

                    JObject cylFaceJson = null;
                    JObject planeFaceJson = null;
                    double cylRadius = 0.0;
                    if (ct != null && modelDoc != null && !_skipAccessSelections)
                    {
                        bool cacc = false;
                        try
                        {
                            cacc = ct.AccessSelections(modelDoc as ModelDoc2, null);
                            var ctEdge = ct.Edge as IEdge;
                            if (ctEdge != null)
                            {
                                var adjFaces = ctEdge.GetTwoAdjacentFaces2() as object[];
                                if (adjFaces != null)
                                {
                                    foreach (var fo in adjFaces)
                                    {
                                        if (!(fo is IFace2 f2)) continue;
                                        var fjson = BuildFaceJson(f2, -1);
                                        string skind = fjson.Value<string>("surface_kind") ?? "";
                                        if (skind == "cylinder" && cylFaceJson == null)
                                        {
                                            cylFaceJson = fjson;
                                            if (fjson["radius"] != null) cylRadius = fjson["radius"].Value<double>();
                                        }
                                        else if (skind == "plane" && planeFaceJson == null)
                                        {
                                            planeFaceJson = fjson;
                                        }
                                    }
                                }
                            }
                        }
                        catch { }
                        finally
                        {
                            if (cacc) { try { ct.ReleaseSelectionAccess(); } catch { } }
                        }
                    }
                    // Fallback: inspect faces of parent / in_folder feature when Edge is unavailable
                    if (cylFaceJson == null || planeFaceJson == null)
                    {
                        try
                        {
                            var pArr = feat.GetParents() as object[];
                            if (pArr != null)
                            {
                                foreach (var po in pArr)
                                {
                                    if (!(po is IFeature pf)) continue;
                                    var pFaces = pf.GetFaces() as object[];
                                    if (pFaces == null) continue;
                                    foreach (var fo in pFaces)
                                    {
                                        if (!(fo is IFace2 f2)) continue;
                                        var fjson = BuildFaceJson(f2, -1);
                                        string skind = fjson.Value<string>("surface_kind") ?? "";
                                        if (skind == "cylinder" && cylFaceJson == null)
                                        {
                                            double fr = fjson["radius"] != null ? fjson["radius"].Value<double>() : 0.0;
                                            if (ctDiam <= 0.0 || Math.Abs(2.0 * fr - ctDiam) <= 0.004)
                                            {
                                                cylFaceJson = fjson;
                                                cylRadius = fr;
                                            }
                                        }
                                        else if (skind == "plane" && planeFaceJson == null)
                                        {
                                            planeFaceJson = fjson;
                                        }
                                    }
                                }
                            }
                        }
                        catch { }
                    }
                    if (cylFaceJson != null)
                    {
                        ctj["face"] = cylFaceJson;
                        if (ctDiam > 0.0 && cylRadius > 0.0)
                            ctj["placement"] = (ctDiam > 2.0 * cylRadius + 1e-5) ? "internal" : "external";
                    }
                    if (planeFaceJson != null) ctj["start_face"] = planeFaceJson;
                    if (ctj["placement"] == null)
                    {
                        string folderNm = fj.Value<string>("in_folder") ?? "";
                        if (folderNm.IndexOf("Cut", StringComparison.OrdinalIgnoreCase) >= 0 || folderNm.IndexOf("切除", StringComparison.OrdinalIgnoreCase) >= 0)
                            ctj["placement"] = "internal";
                        else if (folderNm.IndexOf("Boss", StringComparison.OrdinalIgnoreCase) >= 0 || folderNm.IndexOf("凸台", StringComparison.OrdinalIgnoreCase) >= 0)
                            ctj["placement"] = "external";
                    }
                    fj["cosmetic_thread"] = ctj;
                }
                else if (type == "RefPoint")
                {
                    var rpj = new JObject();
                    var rpParents = ParentFeatureNames(feat, false);
                    if (rpParents.Count > 0) rpj["parent_features"] = rpParents;
                    try
                    {
                        var rp = feat.GetSpecificFeature2() as IRefPoint;
                        var mp = rp?.GetRefPoint() as IMathPoint;
                        if (mp?.ArrayData is double[] pd && pd.Length >= 3)
                            rpj["point"] = new JArray { R6(pd[0]), R6(pd[1]), R6(pd[2]) };
                    }
                    catch { }
                    if (rpParents.Count > 0 || rpj["point"] != null) fj["ref_point"] = rpj;
                }
                else if (type == "RefPlane")
                {
                    var plParents = ParentFeatureNames(feat, false);
                    if (plParents.Count > 0)
                    {
                        var rplj = new JObject { ["parent_features"] = plParents };
                        try
                        {
                            var rpl = feat.GetSpecificFeature2() as IRefPlane;
                            if (rpl?.Transform?.ArrayData is double[] td && td.Length >= 12)
                            {
                                rplj["origin"] = new JArray { R6(td[9]), R6(td[10]), R6(td[11]) };
                                rplj["normal"] = new JArray { R6(td[6]), R6(td[7]), R6(td[8]) };
                            }
                        }
                        catch { }
                        fj["ref_plane"] = rplj;
                    }
                }
            }
            catch { }
        }

        // Wave S5-C / S5-D (v0.15.2-v0.15.3): Early-bound structured readback for Stage S5 & S5-B freeform surface/topology features.
        private static string FirstParentNonSketchName(IFeature feat)
        {
            try
            {
                var parents = feat.GetParents() as object[];
                if (parents == null) return null;
                foreach (var po in parents)
                {
                    var pf = po as IFeature;
                    if (pf == null) continue;
                    string pt = pf.GetTypeName2() ?? "";
                    if (pt == "ProfileFeature" || pt == "3DProfileFeature" || pt == "RefPlane" || pt == "RefAxis")
                        continue;
                    if (!string.IsNullOrEmpty(pf.Name))
                        return pf.Name;
                }
            }
            catch { }
            return null;
        }

        private static JArray ParentFeatureNames(IFeature feat, bool curvesOnly = false)
        {
            var arr = new JArray();
            try
            {
                var parents = feat.GetParents() as object[];
                if (parents == null) return arr;
                var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                foreach (var po in parents)
                {
                    var pf = po as IFeature;
                    if (pf == null || string.IsNullOrEmpty(pf.Name)) continue;
                    string pt = pf.GetTypeName2() ?? "";
                    if (curvesOnly && pt != "ProfileFeature" && pt != "3DProfileFeature" && pt != "RefCurve" && pt != "Helix" && pt != "CompositeCurve")
                        continue;
                    if (seen.Add(pf.Name))
                        arr.Add(pf.Name);
                }
            }
            catch { }
            return arr;
        }

        // v0.18.0: Helper to extract compact geometric face anchors from an array of IFace2 objects.
        private JArray ExtractFaceAnchors(object[] objs)
        {
            var arr = new JArray();
            if (objs == null) return arr;
            foreach (var o in objs)
            {
                if (o is IFace2 f)
                    arr.Add(BuildFaceJson(f, -1));
            }
            return arr;
        }

        private void TryReadStageS5Features(IFeature feat, string type, IModelDoc2 modelDoc, JObject fj)
        {
            object defObj = null;
            try { defObj = feat.GetDefinition(); } catch { return; }
            if (defObj == null) return;

            try
            {
                if (defObj is ISurfExtrudeFeatureData seDef)
                {
                    int ec = 0;
                    double depth = 0.0;
                    try { ec = seDef.GetEndCondition(true); } catch { }
                    try { depth = seDef.GetDepth(true); } catch { }
                    var sej = new JObject
                    {
                        ["depth"] = R6(depth),
                        ["end"] = EndConditionName(ec),
                        ["reversed"] = seDef.ReverseDirection,
                        ["mid_plane"] = ec == (int)swEndConditions_e.swEndCondMidPlane,
                        ["cap_end"] = seDef.D1CapEnd
                    };
                    try
                    {
                        if (seDef.D1DraftOn)
                        {
                            sej["draft_angle_deg"] = R6(seDef.D1DraftAngle * 180.0 / Math.PI);
                            sej["draft_outward"] = seDef.D1DraftOutward;
                        }
                    }
                    catch { }
                    // v0.26.2 + v0.26.4 + v0.26.8: Detect extrusion direction reference plane.
                    // For 2D ProfileFeature sketches with blind depth > 0, use the 2D sketch plane normal directly
                    // (avoids misclassifying a spline chord edge as a ruling edge, e.g. Front -> Right on T19).
                    // Only run geometric ruling-edge direction inference when the parent sketch is a 3DProfileFeature
                    // (no single sketch plane normal) or when depth <= 0 (up_to_vertex/surface depth recovery).
                    try
                    {
                        bool is2DSketchExtrude = false;
                        string sketch2DPlane = null;
                        try
                        {
                            IFeature subCheck = feat.GetFirstSubFeature() as IFeature;
                            while (subCheck != null)
                            {
                                string stn = subCheck.GetTypeName2() ?? "";
                                if (string.Equals(stn, "ProfileFeature", StringComparison.OrdinalIgnoreCase))
                                {
                                    var sk2 = subCheck.GetSpecificFeature2() as ISketch;
                                    if (sk2 != null && !sk2.Is3D())
                                    {
                                        is2DSketchExtrude = true;
                                        var mt2 = sk2.ModelToSketchTransform?.Inverse() as IMathTransform;
                                        var ad2 = mt2?.ArrayData as double[];
                                        if (ad2 != null && ad2.Length >= 12)
                                        {
                                            string ax2 = PrincipalAxis(ad2[6], ad2[7], ad2[8]);
                                            sketch2DPlane = DefaultPlaneForAxis(ax2);
                                        }
                                    }
                                    break;
                                }
                                else if (string.Equals(stn, "3DProfileFeature", StringComparison.OrdinalIgnoreCase))
                                {
                                    break;
                                }
                                subCheck = subCheck.GetNextSubFeature() as IFeature;
                            }
                        }
                        catch { }

                        string geomDirPlane = (is2DSketchExtrude && depth > 1e-6) ? sketch2DPlane : null;
                        double geomRulingDepth = 0.0;
                        var seFaces = (!is2DSketchExtrude || depth <= 1e-6) ? (feat.GetFaces() as object[]) : null;
                        if (seFaces != null)
                        {
                            foreach (var fo in seFaces)
                            {
                                var face = fo as IFace2;
                                var fEdges = face?.GetEdges() as object[];
                                if (fEdges == null) continue;
                                foreach (var eo in fEdges)
                                {
                                    var ed = eo as IEdge;
                                    if (ed == null) continue;
                                    var ejTmp = BuildEdgeJson(ed, -1);
                                    var sArr = ejTmp["start"] as JArray;
                                    var eArr = ejTmp["end"] as JArray;
                                    if (sArr == null || eArr == null || sArr.Count < 3 || eArr.Count < 3) continue;
                                    double dx = eArr[0].Value<double>() - sArr[0].Value<double>();
                                    double dy = eArr[1].Value<double>() - sArr[1].Value<double>();
                                    double dz = eArr[2].Value<double>() - sArr[2].Value<double>();
                                    double clen = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                    if (clen <= 1e-6) continue;
                                    double ax = Math.Abs(dx) / clen, ay = Math.Abs(dy) / clen, az = Math.Abs(dz) / clen;
                                    if (depth > 1e-6)
                                    {
                                        if (clen > 0.7 * depth && clen < 1.35 * depth)
                                        {
                                            if (az >= 0.9) { geomDirPlane = "Front Plane"; break; }
                                            if (ay >= 0.9) { geomDirPlane = "Top Plane"; break; }
                                            if (ax >= 0.9) { geomDirPlane = "Right Plane"; break; }
                                        }
                                    }
                                    else if (string.Equals(ejTmp.Value<string>("kind"), "line", StringComparison.OrdinalIgnoreCase))
                                    {
                                        // v0.26.6: For up_to_vertex / up_to_surface / up_to_body ExtruRefSurface (GetDepth==0),
                                        // recover exact geometric depth & direction from straight axis-aligned ruling edge.
                                        string candPlane = az >= 0.99 ? "Front Plane" : (ay >= 0.99 ? "Top Plane" : (ax >= 0.99 ? "Right Plane" : null));
                                        if (candPlane != null && clen > geomRulingDepth)
                                        {
                                            geomRulingDepth = clen;
                                            geomDirPlane = candPlane;
                                        }
                                    }
                                }
                                if (depth > 1e-6 && geomDirPlane != null) break;
                            }
                        }
                        if (depth <= 1e-6 && geomRulingDepth > 1e-6)
                            sej["depth"] = R6(geomRulingDepth);
                        // v0.26.6: When depth is still 0 (e.g. up_to_vertex whose faces were consumed downstream
                        // by Surface-Trim/Knit), read ISurfExtrudeFeatureData.GetVertex(true) under AccessSelections
                        // and project (vertex - sketch_origin) onto the extrusion plane normal.
                        if ((sej.Value<double?>("depth") ?? 0.0) <= 1e-6 && !_skipAccessSelections)
                        {
                            bool seAcc = false;
                            try
                            {
                                seAcc = seDef.AccessSelections(modelDoc as ModelDoc2, null);
                                object vObj = seDef.GetVertex(true);
                                double[] vPt = null;
                                if (vObj is IVertex iv)
                                    vPt = iv.GetPoint() as double[];
                                else if (vObj is ISketchPoint sp)
                                {
                                    var sk = sp.GetSketch() as ISketch;
                                    var mt = sk?.ModelToSketchTransform?.Inverse() as IMathTransform;
                                    var ad = mt?.ArrayData as double[];
                                    if (ad != null && ad.Length >= 12)
                                        vPt = new[] {
                                            ad[0] * sp.X + ad[3] * sp.Y + ad[6] * sp.Z + ad[9],
                                            ad[1] * sp.X + ad[4] * sp.Y + ad[7] * sp.Z + ad[10],
                                            ad[2] * sp.X + ad[5] * sp.Y + ad[8] * sp.Z + ad[11],
                                        };
                                    else
                                        vPt = new[] { sp.X, sp.Y, sp.Z };
                                }
                                if (vPt != null && vPt.Length >= 3)
                                {
                                    // Determine sketch plane origin & normal from child sketch (or direction_plane)
                                    double[] oPt = new[] { 0.0, 0.0, 0.0 };
                                    double[] nVec = null;
                                    IFeature sub = feat.GetFirstSubFeature() as IFeature;
                                    while (sub != null)
                                    {
                                        if (string.Equals(sub.GetTypeName2(), "ProfileFeature", StringComparison.OrdinalIgnoreCase))
                                        {
                                            var sk = sub.GetSpecificFeature2() as ISketch;
                                            var mt = sk?.ModelToSketchTransform?.Inverse() as IMathTransform;
                                            var ad = mt?.ArrayData as double[];
                                            if (ad != null && ad.Length >= 12)
                                            {
                                                oPt = new[] { ad[9], ad[10], ad[11] };
                                                nVec = new[] { ad[6], ad[7], ad[8] };
                                                break;
                                            }
                                        }
                                        sub = sub.GetNextSubFeature() as IFeature;
                                    }
                                    if (nVec != null)
                                    {
                                        double dist = Math.Abs((vPt[0] - oPt[0]) * nVec[0] + (vPt[1] - oPt[1]) * nVec[1] + (vPt[2] - oPt[2]) * nVec[2]);
                                        if (dist > 1e-6) sej["depth"] = R6(dist);
                                    }
                                    else
                                    {
                                        string dpStr = sej.Value<string>("direction_plane") ?? geomDirPlane ?? "";
                                        double dist = dpStr == "Right Plane" ? Math.Abs(vPt[0]) : (dpStr == "Top Plane" ? Math.Abs(vPt[1]) : Math.Abs(vPt[2]));
                                        if (dist > 1e-6) sej["depth"] = R6(dist);
                                    }
                                }
                            }
                            catch { }
                            finally
                            {
                                if (seAcc) { try { seDef.ReleaseSelectionAccess(); } catch { } }
                            }
                        }
                        if (geomDirPlane != null)
                        {
                            sej["direction_plane"] = geomDirPlane;
                        }
                        else
                        {
                            object[] seParents = feat.GetParents() as object[];
                            if (seParents != null)
                            {
                                foreach (var po in seParents)
                                {
                                    var pf = po as IFeature;
                                    if (pf == null) continue;
                                    if (string.Equals(pf.GetTypeName2(), "RefPlane", StringComparison.OrdinalIgnoreCase))
                                    {
                                        var rp = pf.GetSpecificFeature2() as IRefPlane;
                                        if (rp != null && rp.Transform != null)
                                        {
                                            double[] ad = rp.Transform.ArrayData as double[];
                                            if (ad != null && ad.Length >= 9)
                                            {
                                                string ax = PrincipalAxis(ad[6], ad[7], ad[8]);
                                                string dp = DefaultPlaneForAxis(ax);
                                                if (dp != null)
                                                {
                                                    sej["direction_plane"] = dp;
                                                    break;
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    catch { }
                    fj["surface_extrude"] = sej;
                    return;
                }
                if (defObj is ISurfaceOffsetFeatureData offDef)
                {
                    var oj = new JObject
                    {
                        ["distance"] = R6(offDef.Distance),
                        ["flip"] = offDef.Flip
                    };
                    string ps = null;
                    var parentSurfs = new JArray();
                    var seenPS = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    var fAnchors = new JArray();
                    bool oacc = false;
                    try { oacc = modelDoc != null && !_skipAccessSelections && offDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    try
                    {
                        var ents = offDef.Entities as object[];
                        if (ents != null)
                        {
                            oj["entity_count"] = ents.Length;
                            foreach (var eo in ents)
                            {
                                if (eo is IFace2 ef)
                                {
                                    var fj2 = BuildFaceJson(ef, -1);
                                    if (fj2 != null) fAnchors.Add(fj2);
                                }
                                else if (eo is IBody2 eb)
                                {
                                    var bfa = eb.GetFaces() as object[];
                                    if (bfa != null)
                                    {
                                        foreach (var fo in bfa)
                                        {
                                            if (fo is IFace2 bf2)
                                            {
                                                var fj2 = BuildFaceJson(bf2, -1);
                                                if (fj2 != null) fAnchors.Add(fj2);
                                            }
                                        }
                                    }
                                }
                                var b2 = (eo as IFace2)?.GetBody() as IBody2 ?? eo as IBody2;
                                if (b2 != null && !string.IsNullOrEmpty(b2.Name))
                                {
                                    if (string.IsNullOrEmpty(ps)) ps = b2.Name;
                                    if (seenPS.Add(b2.Name)) parentSurfs.Add(b2.Name);
                                }
                            }
                        }
                    }
                    catch { }
                    finally
                    {
                        if (oacc) { try { offDef.ReleaseSelectionAccess(); } catch { } }
                    }
                    if (string.IsNullOrEmpty(ps))
                    {
                        // Filter out non-surface modifier features (e.g. PLine / Split Line) when falling back to GetParents().
                        try
                        {
                            var parents = feat.GetParents() as object[];
                            if (parents != null)
                            {
                                foreach (var po in parents)
                                {
                                    var pf = po as IFeature;
                                    if (pf == null || string.IsNullOrEmpty(pf.Name)) continue;
                                    string pt = pf.GetTypeName2() ?? "";
                                    if (pt == "ProfileFeature" || pt == "3DProfileFeature" || pt == "RefPlane" || pt == "RefAxis" || pt == "PLine")
                                        continue;
                                    if (string.IsNullOrEmpty(ps)) ps = pf.Name;
                                    if (seenPS.Add(pf.Name)) parentSurfs.Add(pf.Name);
                                }
                            }
                        }
                        catch { }
                    }
                    if (!string.IsNullOrEmpty(ps)) oj["parent_surface"] = ps;
                    if (parentSurfs.Count > 1) oj["parent_surfaces"] = parentSurfs;
                    if (fAnchors.Count > 0) oj["face_anchors"] = fAnchors;
                    fj["surface_offset"] = oj;
                    return;
                }
                if (defObj is ISurfaceExtendFeatureData extDef)
                {
                    // v0.16.1 (P0-3): Empirical SW2024/SW2026 verification: InsertExtendSurface(Linear=true) sets
                    // extDef.Type == 0 (swExtendSurfaceType_Linear), Linear=false sets extDef.Type == 1 (SameSurface).
                    var ej = new JObject
                    {
                        ["distance"] = R6(extDef.Distance),
                        ["end_condition"] = extDef.EndCondition,
                        ["extend_linear"] = extDef.Type == 0
                    };
                    string ps = FirstParentNonSketchName(feat);
                    if (!string.IsNullOrEmpty(ps)) ej["parent_surface"] = ps;
                    // v0.26.4: Extract exact extended edge anchors via AccessSelections -> extDef.Items.
                    bool extAcc = false;
                    try { extAcc = !_skipAccessSelections && extDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    if (extAcc)
                    {
                        try
                        {
                            var extEdges = new JArray();
                            var seenKeys = new HashSet<string>();
                            var items = extDef.Items as object[];
                            if (items != null)
                            {
                                foreach (var itRaw in items)
                                {
                                    object it = itRaw is System.Runtime.InteropServices.DispatchWrapper dw ? dw.WrappedObject : itRaw;
                                    IEdge ed = it as IEdge ?? (it is ICoEdge co ? co.GetEdge() as IEdge : null);
                                    if (ed != null)
                                    {
                                        var ejTmp = BuildEdgeJson(ed, -1);
                                        var mid = ejTmp["mid"] as JArray;
                                        string k = mid != null ? $"{mid[0]},{mid[1]},{mid[2]}" : Guid.NewGuid().ToString();
                                        if (seenKeys.Add(k)) extEdges.Add(ejTmp);
                                    }
                                }
                            }
                            if (extEdges.Count > 0) ej["edge_anchors"] = extEdges;
                        }
                        catch { }
                        finally { try { extDef.ReleaseSelectionAccess(); } catch { } }
                    }
                    fj["surface_extend"] = ej;
                    return;
                }
                if (defObj is IProjectionCurveFeatureData pcDef)
                {
                    var pcj = new JObject
                    {
                        ["reverse"] = pcDef.Reverse
                    };
                    var psk = ParentFeatureNames(feat, curvesOnly: false);
                    if (psk.Count > 0) pcj["parent_features"] = psk;
                    fj["projected_curve"] = pcj;
                    return;
                }
                if (defObj is IFillSurfaceFeatureData fillDef)
                {
                    var flj = new JObject
                    {
                        ["resolution"] = fillDef.ResolutionControl,
                        ["optimize_surface"] = fillDef.OptimizeSurface,
                        ["try_to_form_solid"] = fillDef.TryToFormSolid,
                        ["merge"] = fillDef.Merge,
                        ["reverse_surface"] = fillDef.ReverseSurface,
                        ["reverse_direction"] = fillDef.ReverseDirection
                    };
                    var pfs = ParentFeatureNames(feat, curvesOnly: false);
                    if (pfs.Count > 0) flj["parent_features"] = pfs;
                    bool fillAcc = false;
                    try { fillAcc = !_skipAccessSelections && fillDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    if (fillAcc)
                    {
                        try
                        {
                            object bTypesObj = null;
                            var bEnts = fillDef.GetPatchBoundary(out bTypesObj) as object[];
                            var bEdges = new JArray();
                            var bCurves = new JArray();
                            var seenCurveNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            if (bEnts != null)
                            {
                                foreach (var bo in bEnts)
                                {
                                    if (bo is IEdge bed)
                                    {
                                        var ej = BuildEdgeJson(bed, -1);
                                        if (ej != null) bEdges.Add(ej);
                                    }
                                    else if (bo is ISketchSegment bseg)
                                    {
                                        var skFeat = bseg.GetSketch() as IFeature;
                                        string sn = skFeat?.Name ?? "";
                                        if (!string.IsNullOrEmpty(sn) && seenCurveNames.Add(sn)) bCurves.Add(sn);
                                    }
                                    else if (bo is IFeature bf)
                                    {
                                        string bn = bf.Name ?? "";
                                        if (!string.IsNullOrEmpty(bn) && seenCurveNames.Add(bn)) bCurves.Add(bn);
                                    }
                                }
                            }
                            if (bEdges.Count > 0) flj["boundary_edges"] = bEdges;
                            if (bCurves.Count > 0) flj["boundary_curves"] = bCurves;

                            object ccTypesObj = null;
                            var cCurves = fillDef.GetConstraintCurves(out ccTypesObj) as object[];
                            var ccArr = new JArray();
                            var seenCC = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            if (cCurves != null)
                            {
                                foreach (var co in cCurves)
                                {
                                    string cn = "";
                                    if (co is ISketchSegment cseg) cn = (cseg.GetSketch() as IFeature)?.Name ?? "";
                                    else if (co is IFeature cf) cn = cf.Name ?? "";
                                    if (!string.IsNullOrEmpty(cn) && seenCC.Add(cn)) ccArr.Add(cn);
                                }
                            }
                            if (ccArr.Count > 0) flj["constraint_curves"] = ccArr;
                        }
                        catch { }
                        finally
                        {
                            try { fillDef.ReleaseSelectionAccess(); } catch { }
                        }
                    }
                    fj["surface_fill"] = flj;
                    return;
                }
                if (defObj is IRuledSurfaceFeatureData rsDef)
                {
                    // Note: InsertRuledSurfaceFromEdge2 takes 0-based Type (0..4), while IRuledSurfaceFeatureData.Type
                    // returns 1-based swRuledSurfaceType_e (1=tangent, 2=normal, 3=tapered, 4=perpendicular, 5=sweep).
                    int rt = rsDef.Type;
                    string rtName = rt == (int)swRuledSurfaceType_e.swRuledSurfaceType_TangentToSurface ? "tangent"
                        : rt == (int)swRuledSurfaceType_e.swRuledSurfaceType_NormalToSurface ? "normal"
                        : rt == (int)swRuledSurfaceType_e.swRuledSurfaceType_TaperedToVector ? "tapered"
                        : rt == (int)swRuledSurfaceType_e.swRuledSurfaceType_PerpendicularToVector ? "perpendicular"
                        : "sweep";
                    var rsj = new JObject
                    {
                        ["ruled_type"] = rtName,
                        ["distance"] = R6(rsDef.Distance),
                        ["angle_deg"] = R6(rsDef.Angle * 180.0 / Math.PI),
                        ["trim_and_knit"] = rsDef.TrimAndKnit,
                        ["connect_surface"] = rsDef.Connect
                    };
                    var pfs = ParentFeatureNames(feat, curvesOnly: false);
                    if (pfs.Count > 0) rsj["parent_features"] = pfs;
                    // v0.26.12: Extract exact driving edge anchors via AccessSelections + GetEdges()
                    bool racc = false;
                    try { racc = modelDoc != null && !_skipAccessSelections && rsDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    try
                    {
                        rsDef.GetEdges(out object rEdgesObj, out object rFacesObj);
                        var rEdges = rEdgesObj as object[];
                        if (rEdges != null && rEdges.Length > 0)
                        {
                            var earr = new JArray();
                            foreach (var eo in rEdges)
                            {
                                if (eo is IEdge ed)
                                {
                                    var ej = BuildEdgeJson(ed, -1);
                                    if (ej != null) earr.Add(ej);
                                }
                            }
                            if (earr.Count > 0) rsj["edge_anchors"] = earr;
                        }
                    }
                    catch { }
                    finally
                    {
                        if (racc) { try { rsDef.ReleaseSelectionAccess(); } catch { } }
                    }
                    fj["ruled_surface"] = rsj;
                    return;
                }
                if (defObj is IDomeFeatureData2 dmDef)
                {
                    fj["dome"] = new JObject
                    {
                        ["height"] = R6(dmDef.Height),
                        ["reverse"] = dmDef.ReverseDir,
                        ["elliptical"] = dmDef.Elliptical
                    };
                    return;
                }
                if (defObj is IDeleteBodyFeatureData dbDef)
                {
                    var dbj = new JObject
                    {
                        ["keep_bodies"] = dbDef.KeepBodies
                    };
                    var pfs = ParentFeatureNames(feat, curvesOnly: false);
                    if (pfs.Count > 0) dbj["parent_features"] = pfs;
                    // v0.27.0: Read exact deleted/kept bodies & 3D geometric anchors via AccessSelections
                    // so multi-body splits (e.g. Surface-Trim18[2]) and renamed helper sheets are deleted surgically.
                    bool dbAcc = false;
                    try { dbAcc = modelDoc != null && !_skipAccessSelections && dbDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    try
                    {
                        var bodiesObj = dbDef.Bodies as object[];
                        if (bodiesObj != null && bodiesObj.Length > 0)
                        {
                            var delNames = new JArray();
                            var anchors = new JArray();
                            var seenB = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            foreach (var boRaw in bodiesObj)
                            {
                                object bo = boRaw is System.Runtime.InteropServices.DispatchWrapper dw ? dw.WrappedObject : boRaw;
                                if (!(bo is IBody2 b2)) continue;
                                string bn = b2.Name ?? "";
                                if (!string.IsNullOrEmpty(bn) && !seenB.Add(bn)) continue;
                                if (!string.IsNullOrEmpty(bn)) delNames.Add(bn);
                                var anc = BuildBodyAnchorJson(b2);
                                if (anc != null) anchors.Add(anc);
                            }
                            if (delNames.Count > 0) dbj["deleted_bodies"] = delNames;
                            if (anchors.Count > 0) dbj["body_anchors"] = anchors;
                        }
                    }
                    catch { }
                    finally
                    {
                        if (dbAcc) { try { dbDef.ReleaseSelectionAccess(); } catch { } }
                    }
                    fj["delete_body"] = dbj;
                    return;
                }
                if (defObj is IBoundaryBossFeatureData bdDef)
                {
                    var bj = new JObject
                    {
                        ["merge_result"] = bdDef.MergeResult,
                        ["merge_tangent_faces"] = bdDef.MergeTangentFaces
                    };
                    // v0.16.1 (P0-2): IBoundaryBossFeatureData.GetCurvesCount uses 0-based direction
                    // (swDirection1=0, swDirection2=1); previously passing (1)/(2) shifted D1->D2.
                    int d1Cnt = 0, d2Cnt = 0;
                    try { d1Cnt = bdDef.GetCurvesCount(0); bj["d1_curves_count"] = d1Cnt; } catch { }
                    try { d2Cnt = bdDef.GetCurvesCount(1); bj["d2_curves_count"] = d2Cnt; } catch { }
                    var pcurves = ParentFeatureNames(feat, curvesOnly: true);
                    if (pcurves.Count > 0) bj["parent_curves"] = pcurves;
                    // v0.18.0 (R2): Extract per-direction curves & surface-edge 3D midpoint anchors via AccessSelections.
                    bool acc = false;
                    try { acc = !_skipAccessSelections && bdDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    if (acc)
                    {
                        try
                        {
                            var d1Curves = new JArray();
                            var d1Edges = new JArray();
                            var d2Curves = new JArray();
                            var d2Edges = new JArray();
                            var diag = new JArray();
                            int d1NullSlots = 0, d2NullSlots = 0;
                            bool d1EdgeBeforeCurve = false;
                            for (int dir = 0; dir <= 1; dir++)
                            {
                                object rawObj = (dir == 0 ? bdDef.D1Curves : bdDef.D2Curves);
                                var rawCurves = rawObj as object[];
                                if (rawCurves == null) continue;
                                var cArr = dir == 0 ? d1Curves : d2Curves;
                                var eArr = dir == 0 ? d1Edges : d2Edges;
                                int ci = 0;
                                foreach (var cObjRaw in rawCurves)
                                {
                                    object cObj = cObjRaw;
                                    if (cObj is System.Runtime.InteropServices.DispatchWrapper dw) cObj = dw.WrappedObject;
                                    try
                                    {
                                        if (cObj is IEdge ce)
                                        {
                                            if (dir == 0 && cArr.Count == 0) d1EdgeBeforeCurve = true;
                                            eArr.Add(BuildEdgeJson(ce, -1));
                                        }
                                        else if (cObj is ICoEdge co && co.GetEdge() is IEdge coe)
                                        {
                                            if (dir == 0 && cArr.Count == 0) d1EdgeBeforeCurve = true;
                                            eArr.Add(BuildEdgeJson(coe, -1));
                                        }
                                        else if (cObj is IFeature cf && !string.IsNullOrEmpty(cf.Name))
                                        {
                                            cArr.Add(cf.Name);
                                        }
                                        else if (cObj is ISketchSegment ss)
                                        {
                                            var skFeat = ss.GetSketch() as IFeature;
                                            if (skFeat != null && !string.IsNullOrEmpty(skFeat.Name))
                                                cArr.Add(skFeat.Name);
                                        }
                                        else if (cObj is ISketch skObj && skObj is IFeature skf && !string.IsNullOrEmpty(skf.Name))
                                        {
                                            cArr.Add(skf.Name);
                                        }
                                        else if (cObj is ISketchContour scObj && scObj.Sketch is IFeature scf && !string.IsNullOrEmpty(scf.Name))
                                        {
                                            cArr.Add(scf.Name);
                                        }
                                        else if (cObj is object[] subArr)
                                        {
                                            foreach (var soRaw in subArr)
                                            {
                                                object so = soRaw is System.Runtime.InteropServices.DispatchWrapper sdw ? sdw.WrappedObject : soRaw;
                                                if (so is IEdge se) { if (dir == 0 && cArr.Count == 0) d1EdgeBeforeCurve = true; eArr.Add(BuildEdgeJson(se, -1)); }
                                                else if (so is ICoEdge sco && sco.GetEdge() is IEdge scoe) { if (dir == 0 && cArr.Count == 0) d1EdgeBeforeCurve = true; eArr.Add(BuildEdgeJson(scoe, -1)); }
                                                else if (so is IFeature sf && !string.IsNullOrEmpty(sf.Name)) cArr.Add(sf.Name);
                                                else if (so is ISketchSegment sss && sss.GetSketch() is IFeature ssf && !string.IsNullOrEmpty(ssf.Name)) cArr.Add(ssf.Name);
                                            }
                                        }
                                        else if (cObj == null)
                                        {
                                            if (dir == 0)
                                            {
                                                if (cArr.Count == 0) d1EdgeBeforeCurve = true;
                                                d1NullSlots++;
                                            }
                                            else d2NullSlots++;
                                        }
                                        else
                                        {
                                            int entT = -1;
                                            try { if (cObj is IEntity ie) entT = ie.GetType(); } catch { }
                                            diag.Add($"d{dir + 1}[{ci}]:{cObj.GetType().Name}:entType={entT}");
                                        }
                                    }
                                    catch (Exception ex)
                                    {
                                        diag.Add($"d{dir + 1}[{ci}]:ERR:{ex.Message}");
                                    }
                                    ci++;
                                }
                            }
                            // v0.26.3: Recover SelectionManager edge-group null slots in D1Curves/D2Curves
                            // by matching parent-surface edges touched by opposite-direction sketch endpoints.
                            if (d1NullSlots > 0 || d2NullSlots > 0)
                            {
                                try
                                {
                                    var candEdges = new List<IEdge>();
                                    var seenEdgeKeys = new HashSet<string>();
                                    object[] allParents = feat.GetParents() as object[];
                                    if (allParents != null)
                                    {
                                        foreach (var po in allParents)
                                        {
                                            var pf = po as IFeature;
                                            if (pf == null) continue;
                                            var pfaces = pf.GetFaces() as object[];
                                            if (pfaces == null) continue;
                                            foreach (var fo in pfaces)
                                            {
                                                var face = fo as IFace2;
                                                if (face == null) continue;
                                                var fedges = face.GetEdges() as object[];
                                                if (fedges == null) continue;
                                                foreach (var eo in fedges)
                                                {
                                                    var ed = eo as IEdge;
                                                    if (ed == null) continue;
                                                    var ejTmp = BuildEdgeJson(ed, -1);
                                                    var mid = ejTmp["mid"] as JArray;
                                                    string ek = mid != null ? $"{mid[0]},{mid[1]},{mid[2]}" : Guid.NewGuid().ToString();
                                                    if (seenEdgeKeys.Add(ek)) candEdges.Add(ed);
                                                }
                                            }
                                        }
                                    }
                                    Func<JArray, List<double[]>> collectSketchEndPoints = (curveNames) =>
                                    {
                                        var pts = new List<double[]>();
                                        foreach (var tok in curveNames)
                                        {
                                            string skn = tok.Value<string>();
                                            if (string.IsNullOrEmpty(skn)) continue;
                                            IFeature sf = null;
                                            try { sf = (modelDoc as PartDoc)?.FeatureByName(skn) as IFeature; } catch { }
                                            if (sf == null) continue;
                                            var sk = sf.GetSpecificFeature2() as ISketch;
                                            if (sk == null) continue;
                                            bool is3d = false;
                                            try { is3d = sk.Is3D(); } catch { }
                                            double[] s2m = null;
                                            if (!is3d)
                                            {
                                                try
                                                {
                                                    var inv = sk.ModelToSketchTransform?.IInverse();
                                                    s2m = inv?.ArrayData as double[];
                                                }
                                                catch { }
                                            }
                                            var segs = sk.GetSketchSegments() as object[];
                                            if (segs == null) continue;
                                            foreach (var so in segs)
                                            {
                                                var seg = so as ISketchSegment;
                                                if (seg == null) continue;
                                                try { if (seg.ConstructionGeometry) continue; } catch { }
                                                try
                                                {
                                                    var ic = seg.GetCurve() as ICurve;
                                                    if (ic == null) continue;
                                                    double t0 = 0, t1 = 0; bool cl = false, per = false;
                                                    if (!ic.GetEndParams(out t0, out t1, out cl, out per)) continue;
                                                    foreach (double tv in new[] { t0, t1 })
                                                    {
                                                        var ev = ic.Evaluate2(tv, 0) as double[];
                                                        if (ev == null || ev.Length < 3) continue;
                                                        if (is3d || s2m == null || s2m.Length < 12)
                                                            pts.Add(new[] { ev[0], ev[1], ev[2] });
                                                        else
                                                            pts.Add(new[] {
                                                                s2m[9] + ev[0] * s2m[0] + ev[1] * s2m[3] + ev[2] * s2m[6],
                                                                s2m[10] + ev[0] * s2m[1] + ev[1] * s2m[4] + ev[2] * s2m[7],
                                                                s2m[11] + ev[0] * s2m[2] + ev[1] * s2m[5] + ev[2] * s2m[8]
                                                            });
                                                    }
                                                }
                                                catch { }
                                            }
                                        }
                                        return pts;
                                    };
                                    Action<int, JArray, JArray> recoverNullEdges = (needed, oppCurves, targetEdges) =>
                                    {
                                        if (needed <= 0 || candEdges.Count == 0) return;
                                        var oppPts = collectSketchEndPoints(oppCurves);
                                        var scored = new List<Tuple<int, double, IEdge>>();
                                        foreach (var ed in candEdges)
                                        {
                                            int hits = 0;
                                            foreach (var pt in oppPts)
                                            {
                                                try
                                                {
                                                    var cp = ed.GetClosestPointOn(pt[0], pt[1], pt[2]) as double[];
                                                    if (cp != null && cp.Length >= 3)
                                                    {
                                                        double dx = cp[0] - pt[0], dy = cp[1] - pt[1], dz = cp[2] - pt[2];
                                                        if (Math.Sqrt(dx * dx + dy * dy + dz * dz) <= 0.002) hits++;
                                                    }
                                                }
                                                catch { }
                                            }
                                            double len = 0.0;
                                            try
                                            {
                                                var ec = ed.GetCurve() as ICurve;
                                                double t0 = 0, t1 = 0; bool cl = false, per = false;
                                                if (ec != null && ec.GetEndParams(out t0, out t1, out cl, out per))
                                                    len = ec.GetLength3(t0, t1);
                                            }
                                            catch { }
                                            if (hits > 0) scored.Add(Tuple.Create(hits, len, ed));
                                        }
                                        scored.Sort((a, b) => b.Item1 != a.Item1 ? b.Item1.CompareTo(a.Item1) : b.Item2.CompareTo(a.Item2));
                                        var existingKeys = new HashSet<string>();
                                        foreach (var existing in targetEdges)
                                        {
                                            var em = existing["mid"] as JArray;
                                            if (em != null && em.Count >= 3) existingKeys.Add($"{em[0]},{em[1]},{em[2]}");
                                        }
                                        int added = 0;
                                        for (int k = 0; k < scored.Count && added < needed; k++)
                                        {
                                            var ejNew = BuildEdgeJson(scored[k].Item3, -1);
                                            var em = ejNew["mid"] as JArray;
                                            string ek = em != null && em.Count >= 3 ? $"{em[0]},{em[1]},{em[2]}" : Guid.NewGuid().ToString();
                                            if (existingKeys.Add(ek))
                                            {
                                                targetEdges.Add(ejNew);
                                                added++;
                                            }
                                        }
                                    };
                                    recoverNullEdges(d1NullSlots, d2Curves, d1Edges);
                                    recoverNullEdges(d2NullSlots, d1Curves, d2Edges);
                                }
                                catch { }
                            }
                            if (d1Curves.Count > 0) bj["d1_curves"] = d1Curves;
                            if (d1Edges.Count > 0) bj["profile_edges"] = d1Edges;
                            if (d1EdgeBeforeCurve && d1Edges.Count > 0 && d1Curves.Count > 0) bj["profile_edges_first"] = true;
                            if (d2Curves.Count > 0) bj["d2_curves"] = d2Curves;
                            if (d2Edges.Count > 0) bj["direction2_edges"] = d2Edges;
                            if (diag.Count > 0) bj["curve_diag"] = diag;
                        }
                        finally
                        {
                            try { bdDef.ReleaseSelectionAccess(); } catch { }
                        }
                    }
                    if (bj["profile_edges"] == null && bj["d1_curves"] == null && pcurves.Count == 0 && d1Cnt > 0)
                    {
                        // v0.26.13: Fallback outer boundary_edges from feat.GetFaces() (with rollback if later consumed).
                        try
                        {
                            var bEdges = new JArray();
                            var fArr = feat.GetFaces() as object[];
                            bool rolledBack = false;
                            var fmB = modelDoc?.FeatureManager;
                            if ((fArr == null || fArr.Length == 0) && fmB != null && !_skipAccessSelections)
                            {
                                try
                                {
                                    if (fmB.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToAfterFeature, feat.Name))
                                    {
                                        rolledBack = true;
                                        fArr = feat.GetFaces() as object[];
                                    }
                                }
                                catch { }
                            }
                            if (fArr != null && fArr.Length > 0)
                            {
                                var edgeCounts = new Dictionary<string, int>();
                                var edgeMap = new Dictionary<string, JObject>();
                                foreach (var fo in fArr)
                                {
                                    var eds = (fo as IFace2)?.GetEdges() as object[];
                                    if (eds == null) continue;
                                    foreach (var eo in eds)
                                    {
                                        if (!(eo is IEdge ed)) continue;
                                        var ej = BuildEdgeJson(ed, -1);
                                        var mid = ej["mid"] as JArray;
                                        string key = mid != null && mid.Count >= 3
                                            ? $"{Math.Round(mid[0].Value<double>(), 5)},{Math.Round(mid[1].Value<double>(), 5)},{Math.Round(mid[2].Value<double>(), 5)}"
                                            : Guid.NewGuid().ToString();
                                        edgeCounts[key] = edgeCounts.ContainsKey(key) ? edgeCounts[key] + 1 : 1;
                                        if (!edgeMap.ContainsKey(key)) edgeMap[key] = ej;
                                    }
                                }
                                foreach (var kv in edgeCounts)
                                    if (kv.Value == 1) bEdges.Add(edgeMap[kv.Key]);
                            }
                            if (rolledBack)
                            {
                                try { fmB.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToEnd, ""); } catch { }
                            }
                            if (bEdges.Count > 0) bj["boundary_edges"] = bEdges;
                        }
                        catch { }
                    }
                    fj["surface_boundary"] = bj;
                    return;
                }
                if (defObj is IDeleteFaceFeatureData dfDef)
                {
                    int opt = dfDef.Options;
                    string optName = opt == 1 ? "delete_and_patch" : (opt == 2 ? "delete_and_fill" : "delete");
                    var dfj = new JObject { ["option"] = optName, ["option_code"] = opt };
                    // v0.18.0 (R3): Extract deleted face geometric anchors via AccessSelections.
                    bool acc = false;
                    try { acc = !_skipAccessSelections && dfDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    if (acc)
                    {
                        try
                        {
                            var faces = dfDef.GetDeletedFaces() as object[];
                            var anchors = ExtractFaceAnchors(faces);
                            if (anchors.Count > 0)
                            {
                                dfj["face_count"] = anchors.Count;
                                dfj["face_anchors"] = anchors;
                            }
                        }
                        finally
                        {
                            try { dfDef.ReleaseSelectionAccess(); } catch { }
                        }
                    }
                    fj["delete_face"] = dfj;
                    return;
                }
                if (defObj is ISurfaceCutFeatureData scDef)
                {
                    var scj = new JObject { ["flip"] = scDef.Flip };
                    bool acc = false;
                    try { acc = !_skipAccessSelections && scDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    try
                    {
                        object sfc = scDef.SurfaceForCut;
                        if (sfc is IBody2 sb && !string.IsNullOrEmpty(sb.Name))
                            scj["surface_body"] = sb.Name;
                        else if (sfc is IFeature sf && !string.IsNullOrEmpty(sf.Name))
                            scj["surface_body"] = sf.Name;
                        else if (sfc is IFace2 sface && sface.GetBody() is IBody2 fb && !string.IsNullOrEmpty(fb.Name))
                            scj["surface_body"] = fb.Name;
                    }
                    catch { }
                    finally
                    {
                        if (acc) { try { scDef.ReleaseSelectionAccess(); } catch { } }
                    }
                    if (scj["surface_body"] == null)
                    {
                        string ps = FirstParentNonSketchName(feat);
                        if (!string.IsNullOrEmpty(ps)) scj["parent_surface"] = ps;
                    }
                    fj["surface_cut"] = scj;
                    return;
                }
                if (defObj is ISplitLineFeatureData slDef)
                {
                    int st = -1;
                    try { st = slDef.SplitType; } catch { }
                    string stName = st == 1 ? "projection" : (st == 2 ? "intersection" : (st == 0 ? "silhouette" : "unknown"));
                    var slj = new JObject
                    {
                        ["split_type"] = stName,
                        ["split_type_code"] = st,
                        ["single_direction"] = slDef.SingleDirection,
                        ["reverse"] = slDef.ReverseDirection
                    };
                    // v0.18.0 + v0.18.2: Extract silhouette pull plane, projection sketch, and split face anchors.
                    // On SW2026 slDef.SplitType returns -1 for both projection and silhouette, so infer
                    // split_type authoritatively from PullDirectionBase vs Sketch evidence.
                    bool acc = false;
                    try { acc = !_skipAccessSelections && slDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    if (acc)
                    {
                        try
                        {
                            bool hasPull = false;
                            bool hasSketch = false;
                            try
                            {
                                object pullObj = slDef.PullDirectionBase;
                                if (pullObj is IFeature pf && !string.IsNullOrEmpty(pf.Name))
                                {
                                    slj["plane"] = pf.Name;
                                    hasPull = true;
                                }
                                else if (pullObj is IFace2 pface)
                                {
                                    slj["pull_direction_face"] = BuildFaceJson(pface, -1);
                                    hasPull = true;
                                }
                            }
                            catch { }
                            try
                            {
                                var sk = slDef.Sketch as IFeature;
                                if (sk != null && !string.IsNullOrEmpty(sk.Name))
                                {
                                    slj["sketch"] = sk.Name;
                                    hasSketch = true;
                                }
                            }
                            catch { }
                            if (hasPull && !hasSketch)
                                slj["split_type"] = "silhouette";
                            else if (hasSketch)
                                slj["split_type"] = "projection";
                            // v0.26.5: Extract SplitTools for Intersection Split Line (swSplitLineType_Intersection).
                            try
                            {
                                var toolArr = new JArray();
                                var seenTools = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                var rawTools = slDef.SplitTools as object[];
                                if (rawTools != null)
                                {
                                    foreach (var toRaw in rawTools)
                                    {
                                        object to = toRaw is System.Runtime.InteropServices.DispatchWrapper dw ? dw.WrappedObject : toRaw;
                                        string tName = null;
                                        if (to is IBody2 tb && !string.IsNullOrEmpty(tb.Name)) tName = tb.Name;
                                        else if (to is IFeature tf && !string.IsNullOrEmpty(tf.Name)) tName = tf.Name;
                                        else if (to is IFace2 tface)
                                        {
                                            try { tName = (tface.GetBody() as IBody2)?.Name; } catch { }
                                            if (string.IsNullOrEmpty(tName))
                                                try { tName = (tface.GetFeature() as IFeature)?.Name; } catch { }
                                        }
                                        if (!string.IsNullOrEmpty(tName) && seenTools.Add(tName))
                                            toolArr.Add(tName);
                                    }
                                }
                                if (toolArr.Count > 0)
                                {
                                    slj["split_tools"] = toolArr;
                                    if (!hasPull && !hasSketch)
                                        slj["split_type"] = "intersection";
                                }
                            }
                            catch { }
                            try
                            {
                                var splitFaces = slDef.Faces as object[] ?? slDef.SplitTargets as object[];
                                var anchors = ExtractFaceAnchors(splitFaces);
                                if (anchors.Count > 0)
                                {
                                    slj["face_count"] = anchors.Count;
                                    slj["face_anchors"] = anchors;
                                }
                            }
                            catch { }
                        }
                        finally
                        {
                            try { slDef.ReleaseSelectionAccess(); } catch { }
                        }
                    }
                    fj["split_line"] = slj;
                    return;
                }
                if (defObj is IMoveFaceFeatureData mfDef)
                {
                    int mt = mfDef.MoveType;
                    string mtName = mt == 1 ? "translate" : (mt == 2 ? "rotate" : "offset");
                    var mfj = new JObject
                    {
                        ["move_type"] = mtName,
                        ["distance"] = R6(mfDef.Distance),
                        ["angle"] = R6(mfDef.Angle),
                        ["reverse"] = mfDef.ReverseDirection
                    };
                    try
                    {
                        var tp = mfDef.TriadTranslationParameters as double[];
                        if (tp != null && tp.Length >= 3)
                            mfj["translation_params"] = new JArray(R6(tp[0]), R6(tp[1]), R6(tp[2]));
                    }
                    catch { }
                    try
                    {
                        var rp = mfDef.TriadRotationParameters as double[];
                        if (rp != null && rp.Length >= 6)
                            mfj["rotation_params"] = new JArray(R6(rp[0]), R6(rp[1]), R6(rp[2]), R6(rp[3]), R6(rp[4]), R6(rp[5]));
                    }
                    catch { }
                    // v0.18.0 (R3): Extract moved face geometric anchors via AccessSelections.
                    bool acc = false;
                    try { acc = !_skipAccessSelections && mfDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    if (acc)
                    {
                        try
                        {
                            var faces = mfDef.Faces as object[];
                            var anchors = ExtractFaceAnchors(faces);
                            if (anchors.Count > 0)
                            {
                                mfj["face_count"] = anchors.Count;
                                mfj["face_anchors"] = anchors;
                            }
                        }
                        finally
                        {
                            try { mfDef.ReleaseSelectionAccess(); } catch { }
                        }
                    }
                    fj["move_face"] = mfj;
                    return;
                }
                if (defObj is IVariableFilletFeatureData2 vfDef)
                {
                    int ecnt = 0;
                    try { ecnt = vfDef.FilletEdgeCount; } catch { }
                    var vfj = new JObject
                    {
                        ["default_radius"] = R6(vfDef.DefaultRadius),
                        ["edge_count"] = ecnt,
                        ["propagate_tangent"] = vfDef.PropagateToTangentFaces,
                        ["curvature_continuous"] = vfDef.CurvatureContinuous
                    };
                    // v0.18.0 (R3): Extract variable fillet edge anchors + per-edge radii via AccessSelections.
                    bool acc = false;
                    try { acc = !_skipAccessSelections && vfDef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    if (acc)
                    {
                        try
                        {
                            var edgeArr = new JArray();
                            var radiiArr = new JArray();
                            for (int ei = 0; ei < ecnt; ei++)
                            {
                                try
                                {
                                    var ve = vfDef.GetFilletEdgeAtIndex(ei) as IEdge;
                                    if (ve != null)
                                    {
                                        var ej = BuildEdgeJson(ve, -1);
                                        double rVal = vfDef.DefaultRadius;
                                        try { double gr = vfDef.GetRadius(ve); if (gr > 0) rVal = gr; } catch { }
                                        ej["radius"] = R6(rVal);
                                        edgeArr.Add(ej);
                                        radiiArr.Add(R6(rVal));
                                    }
                                }
                                catch { }
                            }
                            if (edgeArr.Count > 0)
                            {
                                // v0.18.2: On SW2026 vfDef.GetRadius(ve) can return 0.0; fall back to
                                // feature dimensions (D0/D01/...) when all extracted radii are <= 0.
                                bool allZero = true;
                                foreach (var rt in radiiArr)
                                    if (rt.Value<double>() > 0) { allZero = false; break; }
                                if (allZero && fj["dimensions"] is JArray dimArr && dimArr.Count > 0)
                                {
                                    var dimRadii = new JArray();
                                    foreach (var dt in dimArr)
                                    {
                                        double dv = dt?["value_si"]?.Value<double>() ?? 0.0;
                                        if (dv > 0) dimRadii.Add(R6(dv));
                                    }
                                    if (dimRadii.Count > 0)
                                    {
                                        radiiArr = dimRadii;
                                        for (int ri = 0; ri < edgeArr.Count && ri < dimRadii.Count; ri++)
                                            edgeArr[ri]["radius"] = dimRadii[ri];
                                    }
                                }
                                vfj["edges"] = edgeArr;
                                vfj["radii"] = radiiArr;
                            }
                        }
                        finally
                        {
                            try { vfDef.ReleaseSelectionAccess(); } catch { }
                        }
                    }
                    fj["var_fillet"] = vfj;
                    return;
                }
            }
            catch { }
        }

        private void TryReadHelix(IFeature feat, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IHelixFeatureData;
                if (def == null) return;
                string dby;
                switch (def.DefinedBy)
                {
                    case (int)swHelixDefinedBy_e.swHelixDefinedByHeightAndRevolution: dby = "height_and_revolution"; break;
                    case (int)swHelixDefinedBy_e.swHelixDefinedByHeightAndPitch:      dby = "height_and_pitch"; break;
                    default:                                                          dby = "pitch_and_revolution"; break;
                }
                var hj = new JObject
                {
                    ["defined_by"] = dby,
                    ["pitch"] = R6(def.Pitch),
                    ["revolutions"] = R6(def.Revolution),
                    ["height"] = R6(def.Height),
                    ["start_angle"] = R6(def.StartingAngle),
                    ["clockwise"] = def.Clockwise,
                    ["reverse"] = def.ReverseDirection,
                };
                if (def.Taper)
                {
                    hj["taper_angle"] = R6(def.TaperAngle);
                    hj["taper_outward"] = def.TaperOutward;
                }
                fj["helix"] = hj;
            }
            catch { }
        }

        // Resolve a curve/profile selection object (IFeature sketch, ISketch, or ISketchSegment)
        // to its owning feature/sketch name in model space.
        private static string CurveFeatureName(object obj)
        {
            try
            {
                if (obj is IFeature feat && !string.IsNullOrEmpty(feat.Name)) return feat.Name;
                if (obj is ISketch segSketch && ((object)segSketch) is IFeature skFeat && !string.IsNullOrEmpty(skFeat.Name))
                    return skFeat.Name;
                if (obj is ISketchSegment ss)
                {
                    var sk = ss.GetSketch() as ISketch;
                    if (sk != null && ((object)sk) is IFeature owner && !string.IsNullOrEmpty(owner.Name))
                        return owner.Name;
                }
            }
            catch { }
            return null;
        }

        private void TryReadRefAxis(IFeature feat, string type, JObject fj)
        {
            if (type != "RefAxis") return;
            try
            {
                var ra = feat.GetSpecificFeature2() as IRefAxis;
                var rps = ra?.GetRefAxisParams() as double[];
                if (rps == null || rps.Length < 6) return;
                double dx = rps[3] - rps[0], dy = rps[4] - rps[1], dz = rps[5] - rps[2];
                double mag = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                if (mag < 1e-12) return;
                double ux = dx / mag, uy = dy / mag, uz = dz / mag;
                fj["ref_axis"] = new JObject
                {
                    ["origin"] = new JArray(R6(rps[0]), R6(rps[1]), R6(rps[2])),
                    ["end"] = new JArray(R6(rps[3]), R6(rps[4]), R6(rps[5])),
                    ["direction"] = new JArray(R6(ux), R6(uy), R6(uz)),
                    ["parent_features"] = ParentFeatureNames(feat),
                };
            }
            catch { }
        }

        private void TryReadSweep(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                string type = feat.GetTypeName2() ?? "";
                var def = feat.GetDefinition() as ISweepFeatureData;
                if (def == null) return;
                bool isSurfaceSweep = type.IndexOf("RefSurf", StringComparison.OrdinalIgnoreCase) >= 0;
                bool isCutSweep = !isSurfaceSweep && type.IndexOf("Cut", StringComparison.OrdinalIgnoreCase) >= 0;
                var sj = new JObject
                {
                    ["is_surface"] = isSurfaceSweep,
                    ["operation"] = isCutSweep ? "cut" : "boss",
                    ["merge_result"] = def.Merge,
                    ["maintain_tangency"] = def.MaintainTangency,
                };
                if (def.CircularProfile)
                {
                    sj["circular_profile"] = true;
                    sj["circular_diameter"] = R6(def.CircularProfileDiameter);
                }
                if (def.ThinFeature)
                    sj["thin"] = true;
                try
                {
                    int twistCtrl = def.TwistControlType;
                    double twistAngle = 0.0;
                    try { twistAngle = def.GetTwistAngle(); } catch { }
                    bool revTwist = false;
                    try { revTwist = def.D1ReverseTwistDir; } catch { }
                    string twistCtrlName = null;
                    if (twistCtrl == (int)swTwistControlType_e.swTwistControlKeepNormalConstant)
                    {
                        sj["keep_normal_constant"] = true;
                        twistCtrlName = "keep_normal_constant";
                    }
                    else if (twistCtrl == (int)swTwistControlType_e.swTwistControlConstantTwistAlongPath)
                    {
                        twistCtrlName = "constant_twist_along_path";
                    }
                    else if (twistCtrl == (int)swTwistControlType_e.swTwistControlNormalConstantTwistAlongPath)
                    {
                        twistCtrlName = "normal_constant_twist_along_path";
                    }
                    if (!string.IsNullOrEmpty(twistCtrlName))
                        sj["twist_control_type"] = twistCtrlName;
                    if (twistCtrl == (int)swTwistControlType_e.swTwistControlConstantTwistAlongPath
                        || twistCtrl == (int)swTwistControlType_e.swTwistControlNormalConstantTwistAlongPath
                        || Math.Abs(twistAngle) > 1e-9)
                    {
                        sj["twist_angle"] = Math.Round(twistAngle, 9);
                        sj["twist_angle_deg"] = Math.Round(twistAngle * 180.0 / Math.PI, 6);
                        sj["twist_verified"] = true;
                        if (revTwist) sj["twist_reverse"] = true;
                        if (sj["twist_control_type"] == null)
                            sj["twist_control_type"] = "constant_twist_along_path";
                    }
                }
                catch { }
                // Profile/Path/GuideCurves on ISweepFeatureData are only reliably populated while
                // selection access is held (reading without AccessSelections left path_sketch empty
                // after save/reload). Release in finally, mirroring TryReadMirror discipline.
                bool acc = false;
                try { acc = modelDoc != null && !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                try
                {
                    try
                    {
                        string pName = CurveFeatureName(def.Profile);
                        if (!string.IsNullOrEmpty(pName)) sj["profile_sketch"] = pName;
                    }
                    catch { }
                    try
                    {
                        object pathObj = def.Path;
                        string pathName = CurveFeatureName(pathObj);
                        if (!string.IsNullOrEmpty(pathName))
                        {
                            sj["path_sketch"] = pathName;
                        }
                        else if (pathObj != null)
                        {
                            var pEdges = new JArray();
                            if (pathObj is IEdge pe)
                            {
                                var ej = BuildEdgeJson(pe, -1);
                                if (ej != null) pEdges.Add(ej);
                            }
                            else if (pathObj is object[] pArr)
                            {
                                foreach (var item in pArr)
                                {
                                    if (item is IEdge ie)
                                    {
                                        var ej = BuildEdgeJson(ie, -1);
                                        if (ej != null) pEdges.Add(ej);
                                    }
                                    else if (sj["path_sketch"] == null)
                                    {
                                        string cn = CurveFeatureName(item);
                                        if (!string.IsNullOrEmpty(cn)) sj["path_sketch"] = cn;
                                    }
                                }
                            }
                            else if (pathObj is ILoop ploop)
                            {
                                var le = ploop.GetEdges() as object[];
                                if (le != null)
                                {
                                    foreach (var item in le)
                                    {
                                        if (item is IEdge ie)
                                        {
                                            var ej = BuildEdgeJson(ie, -1);
                                            if (ej != null) pEdges.Add(ej);
                                        }
                                    }
                                }
                            }
                            if (pEdges.Count > 0) sj["path_edges"] = pEdges;
                        }
                    }
                    catch { }
                    try
                    {
                        var guides = def.GuideCurves as object[];
                        if (guides != null)
                        {
                            var garr = new JArray();
                            foreach (var g in guides)
                            {
                                string gn = CurveFeatureName(g);
                                if (!string.IsNullOrEmpty(gn)) garr.Add(gn);
                            }
                            if (garr.Count > 0) sj["guide_curves"] = garr;
                            sj["guide_curve_count"] = guides.Length;
                        }
                    }
                    catch { }
                }
                finally
                {
                    if (acc) { try { def.ReleaseSelectionAccess(); } catch { } }
                }
                if (sj["path_sketch"] == null)
                {
                    var pcurves = ParentFeatureNames(feat, curvesOnly: true);
                    if (pcurves.Count > 0)
                    {
                        sj["parent_curves"] = pcurves;
                        if (def.CircularProfile) sj["path_sketch"] = pcurves[0].Value<string>();
                    }
                }
                bool needSweepBoundary = (!def.CircularProfile && sj["profile_sketch"] == null)
                                      || (sj["path_sketch"] == null && sj["path_edges"] == null);
                if (needSweepBoundary && modelDoc != null && !_skipAccessSelections)
                {
                    // v0.26.13: Fallback outer boundary_edges from feat.GetFaces() (with rollback if later consumed)
                    // for edge-profile sweeps or SelectionManager-path sweeps.
                    try
                    {
                        var bEdges = new JArray();
                        var fArr = feat.GetFaces() as object[];
                        bool rolledBack = false;
                        var fmS = modelDoc.FeatureManager;
                        if ((fArr == null || fArr.Length == 0) && fmS != null)
                        {
                            try
                            {
                                if (fmS.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToAfterFeature, feat.Name))
                                {
                                    rolledBack = true;
                                    fArr = feat.GetFaces() as object[];
                                }
                            }
                            catch { }
                        }
                        if (fArr != null && fArr.Length > 0)
                        {
                            var edgeCounts = new Dictionary<string, int>();
                            var edgeMap = new Dictionary<string, JObject>();
                            foreach (var fo in fArr)
                            {
                                var eds = (fo as IFace2)?.GetEdges() as object[];
                                if (eds == null) continue;
                                foreach (var eo in eds)
                                {
                                    if (!(eo is IEdge ed)) continue;
                                    var ej = BuildEdgeJson(ed, -1);
                                    var mid = ej["mid"] as JArray;
                                    string key = mid != null && mid.Count >= 3
                                        ? $"{Math.Round(mid[0].Value<double>(), 5)},{Math.Round(mid[1].Value<double>(), 5)},{Math.Round(mid[2].Value<double>(), 5)}"
                                        : Guid.NewGuid().ToString();
                                    edgeCounts[key] = edgeCounts.ContainsKey(key) ? edgeCounts[key] + 1 : 1;
                                    if (!edgeMap.ContainsKey(key)) edgeMap[key] = ej;
                                }
                            }
                            foreach (var kv in edgeCounts)
                                if (kv.Value == 1) bEdges.Add(edgeMap[kv.Key]);
                            // Circular closed tubes have 2 seam/end edges that may appear twice; fall back to all unique edges
                            if (bEdges.Count == 0)
                                foreach (var kv in edgeMap) bEdges.Add(kv.Value);
                        }
                        if (rolledBack)
                        {
                            try { fmS.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToEnd, ""); } catch { }
                        }
                        if (bEdges.Count > 0) sj["boundary_edges"] = bEdges;
                    }
                    catch { }
                }
                fj["sweep"] = sj;
            }
            catch { }
        }

        // v0.17.2 (S1): Read Rib feature parameters via IRibFeatureData2 for deterministic thin_ir_mapper.
        private void TryReadRib(IFeature feat, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IRibFeatureData2;
                if (def == null) return;
                var rj = new JObject
                {
                    ["thickness"] = R6(def.Thickness),
                    ["is_two_sided"] = def.IsTwoSided,
                    ["flip_material"] = def.FlipSide,
                    ["extrusion_direction"] = def.ExtrusionDirection == 1 ? "normal" : "parallel",
                };
                if (def.IsTwoSided)
                    rj["side"] = "both";
                else
                    rj["side"] = def.Type == 1 ? "second" : "first";
                if (def.EnableDraft)
                    rj["draft_angle_rad"] = R6(def.DraftAngle);
                if (fj["parent_sketch"] != null)
                {
                    rj["sketch"] = fj["parent_sketch"];
                }
                else
                {
                    try
                    {
                        var sub = feat.GetFirstSubFeature() as IFeature;
                        while (sub != null)
                        {
                            string st = sub.GetTypeName2() ?? "";
                            if (st == "ProfileFeature" || st == "3DProfileFeature")
                            {
                                rj["sketch"] = sub.Name;
                                break;
                            }
                            sub = sub.GetNextSubFeature() as IFeature;
                        }
                    }
                    catch { }
                }
                fj["rib"] = rj;
            }
            catch { }
        }

        private static string LoftTangencyName(short code)
        {
            switch (code)
            {
                case 1: return "normal_to_profile";
                case 2: return "direction_vector";
                case 3: return "all_faces";
                case 6: return "default";
                default: return "none";
            }
        }

        private void TryReadLoft(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                string type = feat.GetTypeName2() ?? "";
                // Imported/dummy reference surfaces (type == "RefSurface") have no loft definition;
                // tag them explicitly as imported_surface instead of misclassifying them as loft.
                if (string.Equals(type, "RefSurface", StringComparison.OrdinalIgnoreCase))
                {
                    fj["imported_surface"] = true;
                    return;
                }
                bool isSurf = type.IndexOf("RefSurf", StringComparison.OrdinalIgnoreCase) >= 0
                              || type.IndexOf("NetBlend", StringComparison.OrdinalIgnoreCase) >= 0;
                object rawDef = null;
                try { rawDef = feat.GetDefinition(); } catch { }
                if (rawDef is IBoundaryBossFeatureData)
                    return; // handled as surface_boundary in TryReadStageS5Features
                var def = rawDef as ILoftFeatureData;
                if (def == null)
                {
                    bool isSurfLoft = type.IndexOf("Loft", StringComparison.OrdinalIgnoreCase) >= 0
                                      || type.IndexOf("NetBlend", StringComparison.OrdinalIgnoreCase) >= 0
                                      || type.IndexOf("Blend", StringComparison.OrdinalIgnoreCase) >= 0;
                    if (!isSurfLoft) return;
                    // Surface lofts (NetBlend) created via InsertLoftRefSurface2 may return null from GetDefinition();
                    // extract consumed profile/guide sketch count from sub-features.
                    int subSketches = 0;
                    var sub = feat.GetFirstSubFeature() as IFeature;
                    int guard = 0;
                    while (sub != null && guard++ < 200)
                    {
                        string st = sub.GetTypeName2() ?? "";
                        if (st == "ProfileFeature" || st == "3DProfileFeature") subSketches++;
                        sub = sub.GetNextSubFeature() as IFeature;
                    }
                    var pcurves = ParentFeatureNames(feat, curvesOnly: true);
                    var pall = ParentFeatureNames(feat, curvesOnly: false);
                    if (subSketches == 0 && pall.Count == 0) return;
                    var lj0 = new JObject
                    {
                        ["is_surface"] = true,
                        ["profile_count"] = subSketches > 0 ? subSketches : (pcurves.Count > 0 ? pcurves.Count : pall.Count),
                        ["definition_available"] = false,
                    };
                    if (pcurves.Count > 0) lj0["parent_curves"] = pcurves;
                    if (pall.Count > 0) lj0["parent_features"] = pall;
                    // v0.26.12: Extract outer boundary edges from the loft feature's own faces so
                    // edge-based BlendRefSurface (Surface-Loft) features can be mapped to surface_boundary.
                    // If downstream Knit/DeleteBody consumed the faces, briefly roll back to right after feat.
                    try
                    {
                        var loftFaces = feat.GetFaces() as object[];
                        bool rolledBackForLoft = false;
                        if ((loftFaces == null || loftFaces.Length == 0) && modelDoc != null && !_skipAccessSelections)
                        {
                            try
                            {
                                rolledBackForLoft = modelDoc.FeatureManager.EditRollback(
                                    (int)swMoveRollbackBarTo_e.swMoveRollbackBarToAfterFeature, feat.Name);
                                if (rolledBackForLoft)
                                    loftFaces = feat.GetFaces() as object[];
                            }
                            catch { }
                        }
                        try
                        {
                            if (loftFaces != null && loftFaces.Length > 0)
                            {
                                var edgeCounts = new Dictionary<string, int>();
                                var edgeJsonByKey = new Dictionary<string, JObject>();
                                var edgeOrder = new List<string>();
                                var surfTypes = new JArray();
                                double totalLoftArea = 0.0;
                                foreach (var fo in loftFaces)
                                {
                                    var f2 = fo as IFace2;
                                    if (f2 != null)
                                    {
                                        try
                                        {
                                            var sf = f2.IGetSurface();
                                            if (sf != null) surfTypes.Add(SurfaceKindFromIdentity(sf.Identity()));
                                        }
                                        catch { }
                                        try { totalLoftArea += f2.GetArea(); } catch { }
                                    }
                                    var fedges = f2?.GetEdges() as object[];
                                    if (fedges == null) continue;
                                    foreach (var eo in fedges)
                                    {
                                        if (!(eo is IEdge ed)) continue;
                                        var ej = BuildEdgeJson(ed, -1);
                                        if (ej == null) continue;
                                        var mid = ej["mid"] as JArray;
                                        if (mid == null || mid.Count < 3) continue;
                                        string key = $"{mid[0].Value<double>():F5},{mid[1].Value<double>():F5},{mid[2].Value<double>():F5}";
                                        if (!edgeCounts.ContainsKey(key))
                                        {
                                            edgeCounts[key] = 0;
                                            edgeJsonByKey[key] = ej;
                                            edgeOrder.Add(key);
                                        }
                                        edgeCounts[key]++;
                                    }
                                }
                                var bEdges = new JArray();
                                foreach (var key in edgeOrder)
                                {
                                    if (edgeCounts[key] == 1)
                                        bEdges.Add(edgeJsonByKey[key]);
                                }
                                if (bEdges.Count > 0) lj0["boundary_edges"] = bEdges;
                                lj0["face_count"] = loftFaces.Length;
                                if (surfTypes.Count > 0) lj0["face_surface_types"] = surfTypes;
                                if (totalLoftArea > 0.0) lj0["surface_area_m2"] = R6(totalLoftArea);
                            }
                        }
                        finally
                        {
                            if (rolledBackForLoft)
                            {
                                try { modelDoc.FeatureManager.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToEnd, ""); } catch { }
                            }
                        }
                    }
                    catch { }
                    fj["loft"] = lj0;
                    return;
                }
                var lj = new JObject { ["is_surface"] = isSurf };
                try { lj["profile_count"] = def.GetProfileCount(); } catch { }
                try { lj["guide_curve_count"] = def.GetGuideCurvesCount(); } catch { }
                try { lj["closed"] = def.Close; } catch { }
                try { lj["maintain_tangency"] = def.MaintainTangency; } catch { }
                try { lj["start_tangency"] = LoftTangencyName(def.StartTangencyType); } catch { }
                try { lj["end_tangency"] = LoftTangencyName(def.EndTangencyType); } catch { }
                try { lj["start_tangent_length"] = R6(def.StartTangentLength); } catch { }
                try { lj["end_tangent_length"] = R6(def.EndTangentLength); } catch { }
                try { lj["reverse_start_tangent"] = def.ReverseStartTangentDirection; } catch { }
                try { lj["reverse_end_tangent"] = def.ReverseEndTangentDirection; } catch { }
                if (!isSurf) { try { lj["merge_result"] = def.Merge; } catch { } }
                // def.Profiles is the ordered section list (IGetProfiles(i) returns profile 1 for
                // every index on SW2026 and must NOT be used). Requires AccessSelections.
                bool lacc = false;
                try { lacc = modelDoc != null && !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                try
                {
                    try
                    {
                        var profs = def.Profiles as object[];
                        var names = new JArray();
                        if (profs != null)
                        {
                            foreach (var po in profs)
                            {
                                string pn = CurveFeatureName(po);
                                if (!string.IsNullOrEmpty(pn)) names.Add(pn);
                            }
                        }
                        if (names.Count == 0)
                        {
                            foreach (var t in ParentFeatureNames(feat, curvesOnly: true))
                                names.Add(t);
                        }
                        if (names.Count > 0)
                        {
                            lj["parent_curves"] = names;
                            lj["profiles"] = names;
                            lj["profile_count"] = names.Count;
                        }
                    }
                    catch { }
                    try
                    {
                        var guides = def.GuideCurves as object[];
                        if (guides != null)
                        {
                            var garr = new JArray();
                            foreach (var g in guides)
                            {
                                string gn = CurveFeatureName(g);
                                if (!string.IsNullOrEmpty(gn)) garr.Add(gn);
                            }
                            if (garr.Count > 0) lj["guide_curves"] = garr;
                            lj["guide_curve_count"] = guides.Length;
                        }
                    }
                    catch { }
                }
                finally
                {
                    if (lacc) { try { def.ReleaseSelectionAccess(); } catch { } }
                }
                fj["loft"] = lj;
            }
            catch { }
        }

        private void TryReadSurfaceExtrude(IFeature feat, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as ISurfExtrudeFeatureData;
                if (def == null) return;
                var sj = new JObject
                {
                    ["depth"] = R6(def.GetDepth(true)),
                    ["mid_plane"] = def.GetEndCondition(true) == (int)swEndConditions_e.swEndCondMidPlane,
                    ["reverse"] = def.ReverseDirection,
                    ["cap_ends"] = def.D1CapEnd || def.D2CapEnd,
                };
                fj["surface_extrude"] = sj;
            }
            catch { }
        }

        private JObject BuildBodyAnchorJson(IBody2 b2)
        {
            if (b2 == null) return null;
            try
            {
                var box = b2.GetBodyBox() as double[];
                double area = 0.0;
                var bFaces = b2.GetFaces() as object[];
                if (bFaces != null)
                {
                    foreach (var fo in bFaces)
                        if (fo is IFace2 ff) { try { area += ff.GetArea(); } catch { } }
                }
                var aj = new JObject
                {
                    ["name"] = b2.Name ?? "",
                    ["is_sheet"] = b2.GetType() == (int)swBodyType_e.swSheetBody,
                    ["area"] = R6(area),
                };
                if (box != null && box.Length >= 6)
                {
                    aj["box"] = new JArray { R6(box[0]), R6(box[1]), R6(box[2]), R6(box[3]), R6(box[4]), R6(box[5]) };
                    aj["centroid"] = new JArray {
                        R6(0.5 * (box[0] + box[3])),
                        R6(0.5 * (box[1] + box[4])),
                        R6(0.5 * (box[2] + box[5]))
                    };
                }
                return aj;
            }
            catch { return null; }
        }

        private void TryReadSurfaceKnit(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as ISurfaceKnitFeatureData;
                if (def == null) return;
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                try
                {
                    var kj = new JObject
                    {
                        ["try_to_form_solid"] = def.UseTryToFormSolid,
                        ["merge_entities"] = def.UseMergeEntities,
                        ["gap_control"] = def.UseGapFilters,
                        ["knit_tolerance"] = R6(def.KnitTolerance),
                    };
                    try { kj["entity_count"] = def.GetEntitiesCount(); } catch { }
                    // v0.27.0: Extract exact pre-knit sheet body anchors via def.Entities under AccessSelections
                    // so replay can geometrically match renamed/split sheet bodies instead of skipping them.
                    try
                    {
                        var ents = def.Entities as object[];
                        if (ents != null && ents.Length > 0)
                        {
                            var anchors = new JArray();
                            var seenB = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            foreach (var eoRaw in ents)
                            {
                                object eo = eoRaw is System.Runtime.InteropServices.DispatchWrapper dw ? dw.WrappedObject : eoRaw;
                                IBody2 eb = eo as IBody2 ?? (eo as IFace2)?.GetBody() as IBody2;
                                if (eb == null && eo is IFeature ef)
                                {
                                    var efa = ef.GetFaces() as object[];
                                    if (efa != null && efa.Length > 0 && efa[0] is IFace2 ef0)
                                        eb = ef0.GetBody() as IBody2;
                                }
                                if (eb == null) continue;
                                string bn = eb.Name ?? "";
                                if (!string.IsNullOrEmpty(bn) && !seenB.Add(bn)) continue;
                                var anc = BuildBodyAnchorJson(eb);
                                if (anc != null) anchors.Add(anc);
                            }
                            if (anchors.Count > 0) kj["body_anchors"] = anchors;
                        }
                    }
                    catch { }
                    var kpfs = ParentFeatureNames(feat, curvesOnly: false);
                    if (kpfs.Count > 0) kj["parent_features"] = kpfs;
                    fj["knit_surface"] = kj;
                }
                finally
                {
                    if (acc) { try { def.ReleaseSelectionAccess(); } catch { } }
                }
            }
            catch { }
        }

        private void TryReadThicken(IFeature feat, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IThickenFeatureData;
                if (def == null) return;
                string side = def.ThicknessSide == 1 ? "side2" : (def.ThicknessSide == 2 ? "both" : "side1");
                var tj = new JObject
                {
                    ["thickness"] = R6(def.Thickness),
                    ["side"] = side,
                    ["fill_volume"] = def.FillVolume,
                    ["merge_result"] = def.Merge,
                };
                var tpfs = ParentFeatureNames(feat, curvesOnly: false);
                if (tpfs.Count > 0) tj["parent_features"] = tpfs;
                fj["thicken"] = tj;
            }
            catch { }
        }

        private void TryReadCombine(IFeature feat, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as ICombineBodiesFeatureData;
                if (def == null) return;
                // v0.9.12: ICombineBodiesFeatureData.OperationType returns 0=add, 1=subtract, 2=common
                // (distinct from swBodyOperationType_e 15901/15902/15903). Handle both enum families.
                int rawOp = def.OperationType;
                string ctype;
                switch (rawOp)
                {
                    case 1:
                    case (int)swBodyOperationType_e.SWBODYCUT:
                        ctype = "subtract"; break;
                    case 2:
                    case (int)swBodyOperationType_e.SWBODYINTERSECT:
                        ctype = "common"; break;
                    default:
                        ctype = "add"; break;
                }
                var cj = new JObject { ["combine_type"] = ctype, ["raw_operation_type"] = rawOp };
                var cpfs = ParentFeatureNames(feat, curvesOnly: false);
                if (cpfs.Count > 0) cj["parent_features"] = cpfs;
                fj["combine"] = cj;
            }
            catch { }
        }

        // v0.3.1: Chamfer reverse extraction via IChamferFeatureData2 (type, distances, angle, GetIsFlipped).
        private void TryReadChamfer(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IChamferFeatureData2;
                if (def == null) return;
                int rawType = def.Type;
                string ctype = rawType == (int)swChamferType_e.swChamferDistanceDistance
                    ? "distance_distance"
                    : "distance_angle";
                var cj = new JObject
                {
                    ["chamfer_type"] = ctype,
                };
                try
                {
                    double d1 = def.GetEdgeChamferDistance(0);
                    if (d1 > 0.0) cj["distance"] = R6(d1);
                }
                catch { }
                if (ctype == "distance_distance")
                {
                    try
                    {
                        double d2 = def.EqualDistance ? def.GetEdgeChamferDistance(0) : def.GetEdgeChamferDistance(1);
                        if (d2 > 0.0) cj["distance2"] = R6(d2);
                    }
                    catch { }
                }
                else
                {
                    try
                    {
                        double ang = def.EdgeChamferAngle;
                        if (ang > 0.0) cj["angle"] = R6(ang);
                    }
                    catch { }
                }
                try { cj["edge_count"] = def.GetEdgeCount(); } catch { }
                try { cj["propagate_tangent"] = def.TangentPropagation; } catch { }
                try { if (def.KeepFeatures) cj["keep_features"] = true; } catch { }
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                if (acc)
                {
                    try
                    {
                        var edges = def.Edges as object[];
                        if (edges != null && edges.Length > 0)
                        {
                            cj["edge_count"] = edges.Length;
                            if (edges[0] != null)
                                cj["flip"] = def.GetIsFlipped(edges[0]);
                            var earr = new JArray();
                            int cap = Math.Min(edges.Length, 128);
                            for (int ei = 0; ei < cap; ei++)
                            {
                                var ed = edges[ei] as IEdge;
                                if (ed != null) earr.Add(BuildEdgeJson(ed, -1));
                            }
                            if (earr.Count > 0) cj["edges"] = earr;
                        }
                    }
                    catch { }
                    finally
                    {
                        try { def.ReleaseSelectionAccess(); } catch { }
                    }
                }
                fj["chamfer"] = cj;
            }
            catch { }
        }

        // v0.3.0: Hem (褶边) reverse extraction via IHemFeatureData.
        private void TryReadHem(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IHemFeatureData;
                if (def == null) return;
                string htype;
                switch (def.Type)
                {
                    case (int)swHemTypes_e.swHemTypeOpen:     htype = "open"; break;
                    case (int)swHemTypes_e.swHemTypeTearDrop: htype = "tear_drop"; break;
                    case (int)swHemTypes_e.swHemTypeRolled:   htype = "rolled"; break;
                    default:                                  htype = "closed"; break;
                }
                string pos = def.BendPosition == (int)swHemPositionTypes_e.swHemPositionTypeOutside
                    ? "bend_outside" : "material_inside";
                var hj = new JObject
                {
                    ["hem_type"] = htype,
                    ["position"] = pos,
                    ["flip"] = def.ReverseDirection,
                    ["length"] = R6(def.Length),
                    ["gap"] = R6(def.GapDistance),
                    ["angle"] = R6(def.Angle),
                    ["radius"] = R6(def.Radius),
                    ["miter_gap"] = R6(def.MiterGap),
                };
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                if (acc)
                {
                    try
                    {
                        var edges = def.Edges as object[];
                        if (edges != null)
                        {
                            var arr = new JArray();
                            foreach (var o in edges)
                                if (o is IEdge e) arr.Add(BuildEdgeJson(e, -1));
                            if (arr.Count > 0) hj["edges"] = arr;
                        }
                    }
                    finally
                    {
                        try { def.ReleaseSelectionAccess(); } catch { }
                    }
                }
                fj["hem"] = hj;
            }
            catch { }
        }

        // v0.3.0: Curve-driven pattern reverse extraction via ICurveDrivenPatternFeatureData.
        private void TryReadCurvePattern(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as ICurveDrivenPatternFeatureData;
                if (def == null) return;
                var cj = new JObject
                {
                    ["count"] = def.D1InstanceCount,
                    ["equal_spacing"] = def.D1IsEqualSpaced,
                    ["spacing"] = R6(def.D1Spacing),
                    ["flip"] = def.D1ReverseDirection,
                    ["tangent_to_curve"] = def.D1AlignmentMethod == (int)swCurveDrivenPatternAlignment_e.swCurvePatternTangentToCurve,
                    ["offset_curve"] = def.D1CurveMethod == (int)swCurveDrivenPatternCurveMethod_e.swCurvePatternOffsetCurve,
                    ["geometry_pattern"] = def.GeometryPattern,
                };
                try
                {
                    var skipped = def.SkippedItemArray as int[];
                    if (skipped != null && skipped.Length > 0)
                        cj["skip_instances"] = new JArray(skipped);
                }
                catch { }
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                if (acc)
                {
                    try
                    {
                        var dirObj = def.D1Direction as IFeature;
                        if (dirObj != null) cj["curve"] = dirObj.Name;
                        var feats = def.PatternFeatureArray as object[];
                        if (feats != null)
                        {
                            var arr = new JArray();
                            foreach (var o in feats)
                                if (o is IFeature f) arr.Add(f.Name);
                            if (arr.Count > 0) cj["features"] = arr;
                        }
                        try
                        {
                            if (def.BodyPattern)
                            {
                                cj["body_pattern"] = true;
                                var pbArr = def.PatternBodyArray as object[];
                                if (pbArr != null && pbArr.Length > 0)
                                {
                                    cj["body_count"] = pbArr.Length;
                                    var bnames = new JArray();
                                    foreach (var bo in pbArr)
                                    {
                                        var bn = (bo as IBody2)?.Name;
                                        if (!string.IsNullOrEmpty(bn)) bnames.Add(bn);
                                    }
                                    if (bnames.Count > 0) cj["body_names"] = bnames;
                                }
                            }
                        }
                        catch { }
                    }
                    finally
                    {
                        try { def.ReleaseSelectionAccess(); } catch { }
                    }
                }
                else
                {
                    // v0.36.8 (R2): Expose why curve/body_names were omitted without mutating rollback state.
                    cj["access_selections_ok"] = false;
                    try
                    {
                        if (def.BodyPattern) cj["body_pattern"] = true;
                    }
                    catch { }
                }
                fj["curve_pattern"] = cj;
            }
            catch { }
        }

        // v0.3.0: Surface trim reverse extraction via ISurfaceTrimFeatureData.
        private void TryReadSurfaceTrim(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as ISurfaceTrimFeatureData;
                if (def == null) return;
                var tj = new JObject();
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                try
                {
                    int ttCnt = 0;
                    try { ttCnt = def.GetTrimToolsCount(); tj["trim_tools_count"] = ttCnt; } catch { }
                    try { tj["pieces_to_keep_count"] = def.GetPiecesToKeepCount(); } catch { }
                    tj["trim_type"] = ttCnt > 1 ? "mutual" : "standard";
                    var tools = def.TrimTools as object[];
                    var toolArr = new JArray();
                    if (tools != null)
                    {
                        foreach (var o in tools)
                        {
                            if (o is IFeature tf && !string.IsNullOrEmpty(tf.Name)) toolArr.Add(tf.Name);
                            else if (o is IBody2 tb && !string.IsNullOrEmpty(tb.Name)) toolArr.Add(tb.Name);
                        }
                    }
                    // v0.18.2: Fall back to feat.GetParents() when TrimTools returns empty/null under AccessSelections.
                    if (toolArr.Count == 0)
                    {
                        var pfs = ParentFeatureNames(feat, curvesOnly: false);
                        if (pfs.Count > 0) toolArr = pfs;
                    }
                    if (toolArr.Count > 0) tj["trim_tools"] = toolArr;
                    // v0.18.0 + v0.18.2 + v0.26.4 + v0.27.0: Guaranteed strictly-interior point on a trimmed face
                    // using the largest tessellation triangle centroid projected via IFace2.GetClosestPointOn
                    // (UV-midpoint can land in a cutout hole or on the removed side of a C/L-shaped trimmed face!).
                    Func<IFace2, JArray> facePickPt = (IFace2 f2) =>
                    {
                        if (f2 == null) return null;
                        try
                        {
                            var tris = f2.GetTessTriangles(true) as float[];
                            if (tris != null && tris.Length >= 9)
                            {
                                double bestA2 = -1.0;
                                double bx = 0, by = 0, bz = 0;
                                for (int ti = 0; ti + 8 < tris.Length; ti += 9)
                                {
                                    double x0 = tris[ti], y0 = tris[ti + 1], z0 = tris[ti + 2];
                                    double x1 = tris[ti + 3], y1 = tris[ti + 4], z1 = tris[ti + 5];
                                    double x2 = tris[ti + 6], y2 = tris[ti + 7], z2 = tris[ti + 8];
                                    double ux = x1 - x0, uy = y1 - y0, uz = z1 - z0;
                                    double vx = x2 - x0, vy = y2 - y0, vz = z2 - z0;
                                    double cx = uy * vz - uz * vy;
                                    double cy = uz * vx - ux * vz;
                                    double cz = ux * vy - uy * vx;
                                    double a2 = cx * cx + cy * cy + cz * cz;
                                    if (a2 > bestA2)
                                    {
                                        bestA2 = a2;
                                        bx = (x0 + x1 + x2) / 3.0;
                                        by = (y0 + y1 + y2) / 3.0;
                                        bz = (z0 + z1 + z2) / 3.0;
                                    }
                                }
                                if (bestA2 > 1e-18)
                                {
                                    var cp = f2.GetClosestPointOn(bx, by, bz) as double[];
                                    if (cp != null && cp.Length >= 3)
                                        return new JArray { R6(cp[0]), R6(cp[1]), R6(cp[2]) };
                                    return new JArray { R6(bx), R6(by), R6(bz) };
                                }
                            }
                        }
                        catch { }
                        var j = BuildFaceJson(f2, -1);
                        if (j["point"] is JArray pa && pa.Count >= 3) return (JArray)pa.DeepClone();
                        if (j["near"] is JArray na && na.Count >= 3) return (JArray)na.DeepClone();
                        try
                        {
                            var sf = f2.IGetSurface();
                            var uv = f2.GetUVBounds() as double[];
                            if (sf != null && uv != null && uv.Length >= 4)
                            {
                                var ev = sf.Evaluate(0.5 * (uv[0] + uv[1]), 0.5 * (uv[2] + uv[3]), 0, 0) as double[];
                                if (ev != null && ev.Length >= 3)
                                    return new JArray { R6(ev[0]), R6(ev[1]), R6(ev[2]) };
                            }
                        }
                        catch { }
                        return null;
                    };
                    var pts = new JArray();
                    var pAnchors = new JArray();
                    var parentFallbackPts = new JArray();
                    try
                    {
                        var pieces = def.PiecesToKeep as object[];
                        if (pieces != null && pieces.Length > 0)
                        {
                            foreach (var poRaw in pieces)
                            {
                                object po = poRaw is System.Runtime.InteropServices.DispatchWrapper dw ? dw.WrappedObject : poRaw;
                                if (po is IFace2 pf)
                                {
                                    pAnchors.Add(BuildFaceJson(pf, -1));
                                    var fp = facePickPt(pf);
                                    if (fp != null) pts.Add(fp);
                                }
                                else if (po is IBody2 pb)
                                {
                                    var bFaces = pb.GetFaces() as object[];
                                    if (bFaces != null && bFaces.Length > 0)
                                    {
                                        IFace2 bestBf = null;
                                        double bestBfArea = -1.0;
                                        foreach (var bfo in bFaces)
                                        {
                                            if (bfo is IFace2 bf)
                                            {
                                                double ba = 0.0; try { ba = bf.GetArea(); } catch { }
                                                if (ba > bestBfArea) { bestBfArea = ba; bestBf = bf; }
                                            }
                                        }
                                        if (bestBf != null)
                                        {
                                            pAnchors.Add(BuildFaceJson(bestBf, -1));
                                            var fp = facePickPt(bestBf);
                                            if (fp != null) pts.Add(fp);
                                        }
                                    }
                                }
                            }
                        }
                    }
                    catch { }
                    try
                    {
                        if (pts.Count == 0)
                        {
                            var toolNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            foreach (var tok in toolArr) { var s = tok.Value<string>(); if (!string.IsNullOrEmpty(s)) toolNames.Add(s); }
                            var allParents = feat.GetParents() as object[];
                            if (allParents != null)
                            {
                                var parentNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                foreach (var po in allParents)
                                {
                                    var pf = po as IFeature;
                                    if (pf == null || string.IsNullOrEmpty(pf.Name) || toolNames.Contains(pf.Name)) continue;
                                    parentNames.Add(pf.Name);
                                    var pfaces = pf.GetFaces() as object[];
                                    if (pfaces != null && pfaces.Length > 0 && pfaces[0] is IFace2 pface)
                                    {
                                        var fp = facePickPt(pface);
                                        if (fp != null) { parentFallbackPts.Add(fp); break; }
                                    }
                                }
                            }
                        }
                    }
                    catch { }
                    if (pts.Count > 0) tj["pick_points"] = pts;
                    if (pAnchors.Count > 0) tj["piece_face_anchors"] = pAnchors;
                    if (pts.Count == 0 && parentFallbackPts.Count > 0) tj["parent_fallback_pick_points"] = parentFallbackPts;
                    // v0.26.6: If a standard trim tool is a user-created non-datum RefPlane (e.g. Plane23),
                    // emit its exact world-space frame as trim_plane AFTER reading PiecesToKeep.
                    try
                    {
                        var trimCandObjs = new List<object>();
                        if (tools != null) trimCandObjs.AddRange(tools);
                        var pArr = feat.GetParents() as object[];
                        if (pArr != null) trimCandObjs.AddRange(pArr);
                        foreach (var co in trimCandObjs)
                        {
                            var cf = co as IFeature;
                            if (cf == null) continue;
                            if (!string.Equals(cf.GetTypeName2(), "RefPlane", StringComparison.OrdinalIgnoreCase)) continue;
                            string cn = (cf.Name ?? "").Trim();
                            if (string.Equals(cn, "Front Plane", StringComparison.OrdinalIgnoreCase)
                                || string.Equals(cn, "Top Plane", StringComparison.OrdinalIgnoreCase)
                                || string.Equals(cn, "Right Plane", StringComparison.OrdinalIgnoreCase)
                                || cn == "前视基准面" || cn == "上视基准面" || cn == "右视基准面") continue;
                            var rp = cf.GetSpecificFeature2() as IRefPlane;
                            var ad = rp?.Transform?.ArrayData as double[];
                            if (ad != null && ad.Length >= 12)
                            {
                                tj["trim_plane"] = new JObject
                                {
                                    ["origin"] = new JArray { R6(ad[9]), R6(ad[10]), R6(ad[11]) },
                                    ["xdir"] = new JArray { R6(ad[0]), R6(ad[1]), R6(ad[2]) },
                                    ["ydir"] = new JArray { R6(ad[3]), R6(ad[4]), R6(ad[5]) },
                                };
                                break;
                            }
                        }
                    }
                    catch { }
                }
                finally
                {
                    if (acc) { try { def.ReleaseSelectionAccess(); } catch { } }
                }
                // v0.27.0: Roll back RIGHT AFTER this TrimRefSurface feature to read the TRUE post-trim
                // surviving faces, detect whether SolidWorks PiecesToKeep was in "keep" vs "remove" mode,
                // and emit strictly-interior surviving pick_points (eliminates inverted Remove-mode trims
                // and bogus sBodies[0] fallback points!).
                if (!_skipAccessSelections && modelDoc != null)
                {
                    bool rolledTrim = false;
                    try
                    {
                        var fmTrim = modelDoc.FeatureManager;
                        bool rbMoved = fmTrim != null && fmTrim.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToAfterFeature, feat.Name);
                        if (rbMoved || _trimRollbackActive)
                        {
                            rolledTrim = rbMoved || _trimRollbackActive;
                            var survivingFaces = new List<IFace2>();
                            var survivingBodies = new List<IBody2>();
                            var seenBodyNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            var pfArr = feat.GetFaces() as object[];
                            if (pfArr != null)
                            {
                                foreach (var fo in pfArr)
                                {
                                    if (fo is IFace2 sf)
                                    {
                                        survivingFaces.Add(sf);
                                        var sb = sf.GetBody() as IBody2;
                                        if (sb != null && seenBodyNames.Add(sb.Name ?? ""))
                                            survivingBodies.Add(sb);
                                    }
                                }
                            }
                            if (survivingBodies.Count == 0 && modelDoc is IPartDoc pdPost)
                            {
                                var allSb = pdPost.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                if (allSb != null)
                                {
                                    foreach (var bo in allSb)
                                    {
                                        if (bo is IBody2 sb && !string.IsNullOrEmpty(sb.Name)
                                            && (string.Equals(sb.Name, feat.Name, StringComparison.OrdinalIgnoreCase)
                                                || sb.Name.StartsWith(feat.Name + "[", StringComparison.OrdinalIgnoreCase)))
                                        {
                                            survivingBodies.Add(sb);
                                            var bfa = sb.GetFaces() as object[];
                                            if (bfa != null)
                                                foreach (var fo in bfa)
                                                    if (fo is IFace2 sf) survivingFaces.Add(sf);
                                        }
                                    }
                                }
                            }
                            // Collect ALL faces on survivingBodies (for accurate Keep vs Remove containment test)
                            var allSurvivingBodyFaces = new List<IFace2>();
                            double postTotalArea = 0.0;
                            foreach (var sb in survivingBodies)
                            {
                                var bfa = sb.GetFaces() as object[];
                                if (bfa == null) continue;
                                foreach (var fo in bfa)
                                {
                                    if (fo is IFace2 sf)
                                    {
                                        allSurvivingBodyFaces.Add(sf);
                                        try { postTotalArea += sf.GetArea(); } catch { }
                                    }
                                }
                            }
                            if (allSurvivingBodyFaces.Count == 0)
                                allSurvivingBodyFaces.AddRange(survivingFaces);

                            // Compute 1 guaranteed interior point per surviving body (from its largest feat-owned face)
                            var postKeepPts = new JArray();
                            Func<IFace2, JArray> postInterior = (IFace2 f2) =>
                            {
                                try
                                {
                                    var tris = f2.GetTessTriangles(true) as float[];
                                    if (tris != null && tris.Length >= 9)
                                    {
                                        double bestA2 = -1.0, bx = 0, by = 0, bz = 0;
                                        for (int ti = 0; ti + 8 < tris.Length; ti += 9)
                                        {
                                            double x0 = tris[ti], y0 = tris[ti + 1], z0 = tris[ti + 2];
                                            double x1 = tris[ti + 3], y1 = tris[ti + 4], z1 = tris[ti + 5];
                                            double x2 = tris[ti + 6], y2 = tris[ti + 7], z2 = tris[ti + 8];
                                            double ux = x1 - x0, uy = y1 - y0, uz = z1 - z0;
                                            double vx = x2 - x0, vy = y2 - y0, vz = z2 - z0;
                                            double cx = uy * vz - uz * vy, cy = uz * vx - ux * vz, cz = ux * vy - uy * vx;
                                            double a2 = cx * cx + cy * cy + cz * cz;
                                            if (a2 > bestA2)
                                            {
                                                bestA2 = a2;
                                                bx = (x0 + x1 + x2) / 3.0; by = (y0 + y1 + y2) / 3.0; bz = (z0 + z1 + z2) / 3.0;
                                            }
                                        }
                                        if (bestA2 > 1e-18)
                                        {
                                            var cp = f2.GetClosestPointOn(bx, by, bz) as double[];
                                            if (cp != null && cp.Length >= 3)
                                                return new JArray { R6(cp[0]), R6(cp[1]), R6(cp[2]) };
                                            return new JArray { R6(bx), R6(by), R6(bz) };
                                        }
                                    }
                                }
                                catch { }
                                var j2 = BuildFaceJson(f2, -1);
                                if (j2["point"] is JArray pa && pa.Count >= 3) return (JArray)pa.DeepClone();
                                if (j2["near"] is JArray na && na.Count >= 3) return (JArray)na.DeepClone();
                                return null;
                            };

                            // Group survivingFaces by body; for mutual trim (multiple faces from different tools),
                            // take interior point of each distinct surviving face up to 6 largest; for standard trim,
                            // take the largest surviving face per surviving body (so multi-piece keep trims keep every piece!).
                            bool isMutTrim = string.Equals(tj.Value<string>("trim_type"), "mutual", StringComparison.OrdinalIgnoreCase);
                            if (isMutTrim)
                            {
                                var ranked = new List<Tuple<double, IFace2>>();
                                foreach (var sf in survivingFaces)
                                {
                                    double fa = 0.0; try { fa = sf.GetArea(); } catch { }
                                    ranked.Add(Tuple.Create(fa, sf));
                                }
                                ranked.Sort((a, b) => b.Item1.CompareTo(a.Item1));
                                int takeN = Math.Min(ranked.Count, Math.Max(2, tj.Value<int?>("pieces_to_keep_count") ?? 2));
                                for (int ri = 0; ri < takeN; ri++)
                                {
                                    var ip = postInterior(ranked[ri].Item2);
                                    if (ip != null) postKeepPts.Add(ip);
                                }
                            }
                            else if (survivingBodies.Count > 0)
                            {
                                foreach (var sb in survivingBodies)
                                {
                                    IFace2 bestF = null; double bestA = -1.0;
                                    foreach (var sf in survivingFaces)
                                    {
                                        if (!object.ReferenceEquals(sf.GetBody(), sb)) continue;
                                        double fa = 0.0; try { fa = sf.GetArea(); } catch { }
                                        if (fa > bestA) { bestA = fa; bestF = sf; }
                                    }
                                    if (bestF != null)
                                    {
                                        var ip = postInterior(bestF);
                                        if (ip != null) postKeepPts.Add(ip);
                                    }
                                }
                            }
                            else if (survivingFaces.Count > 0)
                            {
                                var ip = postInterior(survivingFaces[0]);
                                if (ip != null) postKeepPts.Add(ip);
                            }

                            if (postTotalArea > 0) tj["post_trim_area"] = R6(postTotalArea);
                            tj["post_body_count"] = survivingBodies.Count;

                            // Test raw PiecesToKeep points against ALL faces of survivingBodies!
                            // If ALL raw points vanished (distance > 0.5mm from surviving bodies), the author
                            // used SolidWorks "Remove selections" mode!
                            var rawPtsArr = tj["pick_points"] as JArray;
                            if (allSurvivingBodyFaces.Count > 0 && rawPtsArr != null && rawPtsArr.Count > 0)
                            {
                                bool allVanished = true;
                                double maxMinDist = 0.0;
                                foreach (var rtok in rawPtsArr)
                                {
                                    var rpa = rtok as JArray;
                                    if (rpa == null || rpa.Count < 3) continue;
                                    double rx = rpa[0].Value<double>(), ry = rpa[1].Value<double>(), rz = rpa[2].Value<double>();
                                    double minD = double.MaxValue;
                                    foreach (var sf in allSurvivingBodyFaces)
                                    {
                                        try
                                        {
                                            var cp = sf.GetClosestPointOn(rx, ry, rz) as double[];
                                            if (cp != null && cp.Length >= 3)
                                            {
                                                double d = Math.Sqrt((cp[0] - rx) * (cp[0] - rx) + (cp[1] - ry) * (cp[1] - ry) + (cp[2] - rz) * (cp[2] - rz));
                                                if (d < minD) minD = d;
                                            }
                                        }
                                        catch { }
                                    }
                                    if (minD > maxMinDist) maxMinDist = minD;
                                    if (minD <= 0.0005) allVanished = false;
                                }
                                tj["raw_to_post_dist"] = R6(maxMinDist);
                                if (allVanished)
                                {
                                    tj["keep_or_remove"] = "remove";
                                    if (postKeepPts.Count > 0) tj["post_keep_points"] = postKeepPts;
                                }
                                else
                                {
                                    tj["keep_or_remove"] = "keep";
                                    if (postKeepPts.Count > 0) tj["pick_points"] = postKeepPts;
                                }
                            }
                            else if (postKeepPts.Count > 0)
                            {
                                tj["keep_or_remove"] = "keep";
                                tj["pick_points"] = postKeepPts;
                            }
                        }
                    }
                    catch { }
                    finally
                    {
                        if (rolledTrim)
                        {
                            if (_deferTrimRollbackRestore)
                            {
                                _trimRollbackActive = true;
                            }
                            else
                            {
                                try { modelDoc.FeatureManager.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToEnd, ""); } catch { }
                            }
                        }
                    }
                }
                if (tj["pick_points"] == null && tj["parent_fallback_pick_points"] != null)
                    tj["pick_points"] = tj["parent_fallback_pick_points"];
                tj.Remove("parent_fallback_pick_points");
                fj["trim_surface"] = tj;
            }
            catch { }
        }

        // v0.3.0: Move/Copy Body reverse extraction via IMoveCopyBodyFeatureData.
        private void TryReadMoveCopyBody(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IMoveCopyBodyFeatureData;
                if (def == null) return;
                // IMoveCopyBodyFeatureData semantics (verified live on SW2026):
                //   TransformType 1 (Translation): TransformX/Y/Z = translation in meters.
                //   TransformType 2 (Rotation):    TransformX/Y/Z = rotation angles (Rx,Ry,Rz) in radians.
                // Use 12 decimals so small translations / angles are not truncated to 1e-6.
                var mj = new JObject
                {
                    ["copy"] = def.Copy,
                    ["num_copies"] = def.NumberOfCopies,
                    ["transform_type"] = def.TransformType,
                    ["transform_xyz"] = new JArray {
                        PatternDirectionMath.CleanZero(def.TransformX, 12),
                        PatternDirectionMath.CleanZero(def.TransformY, 12),
                        PatternDirectionMath.CleanZero(def.TransformZ, 12) },
                    ["rot_origin"] = new JArray {
                        PatternDirectionMath.CleanZero(def.RotationOriginX, 12),
                        PatternDirectionMath.CleanZero(def.RotationOriginY, 12),
                        PatternDirectionMath.CleanZero(def.RotationOriginZ, 12) },
                };
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                if (acc)
                {
                    try
                    {
                        var bodies = def.Bodies as object[];
                        if (bodies != null)
                        {
                            var arr = new JArray();
                            var sources = new JObject();
                            foreach (var o in bodies)
                            {
                                if (!(o is IBody2 b) || string.IsNullOrEmpty(b.Name)) continue;
                                arr.Add(b.Name);
                                // Map body name -> creating/source feature name (excluding this
                                // move/copy feature itself) so replay can resolve a runtime feature.
                                try
                                {
                                    var bfeats = b.GetFeatures() as object[];
                                    string srcName = null;
                                    if (bfeats != null)
                                    {
                                        foreach (var fo in bfeats)
                                        {
                                            var bf = fo as IFeature;
                                            if (bf != null && !string.IsNullOrEmpty(bf.Name)
                                                && !string.Equals(bf.Name, feat.Name, StringComparison.OrdinalIgnoreCase))
                                                srcName = bf.Name;
                                        }
                                    }
                                    if (srcName != null) sources[b.Name] = srcName;
                                }
                                catch { }
                            }
                            if (arr.Count > 0) mj["bodies"] = arr;
                            if (sources.Count > 0) mj["body_sources"] = sources;
                        }
                    }
                    finally
                    {
                        try { def.ReleaseSelectionAccess(); } catch { }
                    }
                }
                fj["move_copy_body"] = mj;
            }
            catch { }
        }

        // EdgeFlange — angle/radius/position/gap are plain properties; the ATTACH edge(s) sit
        // behind AccessSelections (released in finally — TryReadMirror discipline) and are emitted
        // with the shared BuildEdgeJson, so each edge's `mid` replays directly as the tool's
        // ex/ey/ez. `profile_sketch` names the flange's ProfileFeature subfeature — the (possibly
        // custom-edited) profile, read fully via analyze_model(sketch, name=...). Ground-truth
        // readback (IR-ADR-014): a rebuild replays these values, it never derives them.
        private void TryReadEdgeFlange(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IEdgeFlangeFeatureData;
                if (def == null) return;
                var ej = new JObject();
                ej["angle"] = R6(def.BendAngle); // radians
                if (!def.UseDefaultBendRadius) ej["radius"] = R6(def.BendRadius);
                string pos;
                switch (def.PositionType)
                {
                    case 1: pos = "material_inside"; break;
                    case 2: pos = "material_outside"; break;
                    case 3: pos = "bend_outside"; break;
                    case 4: pos = "centerline"; break;
                    default: pos = "bend_sharp"; break; // 5
                }
                ej["position"] = pos;
                try { if (def.OffsetDistance > 0) ej["length"] = R6(def.OffsetDistance); } catch { }
                try
                {
                    string ltype;
                    switch (def.OffsetDimType)
                    {
                        case (int)swFlangeDimTypes_e.swFlangeDimTypeInnerVirtualSharp: ltype = "inner_virtual_sharp"; break;
                        case (int)swFlangeDimTypes_e.swFlangeDimTypeBendTangentArc:    ltype = "tangent_bend"; break;
                        default:                                                       ltype = "outer_virtual_sharp"; break;
                    }
                    ej["length_type"] = ltype;
                }
                catch { }
                try { if (def.ReverseOffset) ej["flip"] = true; } catch { }
                try { if (def.GapDistance > 0) ej["gap"] = R6(def.GapDistance); } catch { }
                try
                {
                    var sub = feat.GetFirstSubFeature() as IFeature;
                    while (sub != null)
                    {
                        if (sub.GetTypeName2() == "ProfileFeature") { ej["profile_sketch"] = sub.Name; break; }
                        sub = sub.GetNextSubFeature() as IFeature;
                    }
                }
                catch { }
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                if (acc)
                {
                    try
                    {
                        var edges = def.Edges as object[];
                        if (edges != null)
                        {
                            var arr = new JArray();
                            foreach (var o in edges)
                            {
                                var e = o as IEdge;
                                if (e != null) arr.Add(BuildEdgeJson(e, -1));
                            }
                            if (arr.Count > 0) ej["edges"] = arr;
                        }
                    }
                    finally
                    {
                        try { def.ReleaseSelectionAccess(); } catch { }
                    }
                }
                fj["edge_flange"] = ej;
            }
            catch { }
        }

        // SMBaseFlange — thickness/radius/k-factor + the two direction flags, all plain properties
        // (no AccessSelections). The flags matter beyond documentation: identical blank B-reps can
        // carry OPPOSITE intrinsic sheet orientations (ReverseThickness vs ReverseDirection routes),
        // and downstream bend directions are defined relative to that orientation (the 4-1 Bend1
        // mirror-fold lesson).
        private void TryReadBaseFlange(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IBaseFlangeFeatureData;
                if (def == null) return;
                var bj = new JObject();
                bj["thickness"] = R6(def.Thickness);
                bj["bend_radius"] = R6(def.BendRadius);
                bool useGaugeTable = def.UseGaugeTable;
                bool overrideKFactor = def.OverrideKFactor;
                if (useGaugeTable) bj["use_gauge_table"] = true;
                bj["override_k_factor"] = overrideKFactor;
                if (!useGaugeTable)
                {
                    if (overrideKFactor)
                    {
                        bj["k_factor"] = R6(def.KFactor);
                        bj["k_factor_source"] = "base_flange_override";
                    }
                    else
                    {
                        double? partKFactor = null;
                        try
                        {
                            IFeature scan = modelDoc?.FirstFeature() as IFeature;
                            while (scan != null)
                            {
                                if (string.Equals(scan.GetTypeName2(), "SheetMetal", StringComparison.OrdinalIgnoreCase))
                                {
                                    var smDef = scan.GetDefinition() as ISheetMetalFeatureData;
                                    if (smDef != null)
                                    {
                                        partKFactor = smDef.KFactor;
                                        break;
                                    }
                                }
                                scan = scan.GetNextFeature() as IFeature;
                            }
                        }
                        catch { }
                        if (partKFactor.HasValue)
                        {
                            bj["k_factor"] = R6(partKFactor.Value);
                            bj["k_factor_source"] = "sheet_metal_default";
                        }
                        else
                        {
                            bj["k_factor"] = R6(def.KFactor);
                            bj["k_factor_source"] = "base_flange_fallback";
                        }
                    }
                }
                if (def.ReverseThickness) bj["reverse_thickness"] = true;
                if (def.ReverseDirection) bj["reverse_direction"] = true;
                if (def.SymmetricThickness) bj["symmetric_thickness"] = true;
                fj["base_flange"] = bj;
            }
            catch { }
        }

        // SM3dBend (sketched bend) parameters — angle/radius/position/direction read straight off
        // ISketchedBendFeatureData. `position` maps swFlangePositionTypes_e (4=centerline!) to the
        // canonical string sheet_metal_feature(sketched_bend, bend_position) accepts back, so the
        // recipe value is replayable as-is (the INSERT API's BendPos uses a different 0-based
        // encoding — the tool owns that mapping). `radius` omitted when the bend uses the sheet
        // default. The FIXED-face pick sits behind AccessSelections (temporarily rolls the model
        // back; released in finally — same discipline as TryReadMirror): `fixed_pick` is the stored
        // pick point (reflection-verified: object GetFixedFace(out x, out y, out z)); the returned
        // face's normal + bounding box are emitted too, so a rebuild can pick a model-space point on
        // the SAME side without guessing (the 4-1 Bend1 lesson: a derived pick chose the wrong region).
        private void TryReadSketchedBend(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as ISketchedBendFeatureData;
                if (def == null) return;
                var bj = new JObject();
                bj["angle"] = R6(def.BendAngle); // radians
                if (!def.UseDefaultBendRadius) bj["radius"] = R6(def.BendRadius);
                string pos;
                switch (def.PositionType)
                {
                    case 1: pos = "material_inside"; break;
                    case 2: pos = "material_outside"; break;
                    case 3: pos = "bend_outside"; break;
                    case 5: pos = "bend_sharp"; break;
                    default: pos = "centerline"; break; // 4 = swFlangePositionTypeBendCenterLine
                }
                bj["position"] = pos;
                if (def.ReverseDirection) bj["flip"] = true;
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                if (acc)
                {
                    try
                    {
                        double px, py, pz;
                        object faceObj = def.GetFixedFace(out px, out py, out pz);
                        bj["fixed_pick"] = new JArray { R6(px), R6(py), R6(pz) };
                        var face = faceObj as IFace2;
                        if (face != null)
                        {
                            try
                            {
                                var n = face.Normal as double[];
                                if (n != null) bj["fixed_face_normal"] = new JArray { R6(n[0]), R6(n[1]), R6(n[2]) };
                            }
                            catch { }
                            try
                            {
                                var box = face.GetBox() as double[];
                                if (box != null && box.Length >= 6)
                                    bj["fixed_face_box"] = new JArray { R6(box[0]), R6(box[1]), R6(box[2]), R6(box[3]), R6(box[4]), R6(box[5]) };
                            }
                            catch { }
                        }
                    }
                    finally
                    {
                        try { def.ReleaseSelectionAccess(); } catch { }
                    }
                }
                fj["sketched_bend"] = bj;
            }
            catch { }
        }

        // v0.9.8: Extract Hole Wizard (HoleWzd) definition + placement sketch points (2D or 3D)
        // so save_analysis / thin_ir_mapper can map HoleWzd features deterministically.
        private void TryReadHoleWizard(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IWizardHoleFeatureData2;
                if (def == null) return;
                var hj = new JObject();
                int htype = 0;
                try { htype = def.Type; } catch { }
                // v0.9.9: IWizardHoleFeatureData2.Type returns swWzdHoleTypes_e (0..90, e.g. 22=swHoleBlind, 25=swHoleThru),
                // not swWzdGeneralHoleTypes_e (0..8). Normalize all standard codes to canonical hole_type names.
                string htypeName;
                if (htype == 0 || htype == 5 || htype == 22 || htype == 23 || (htype >= 25 && htype <= 28))
                    htypeName = "hole";
                else if (htype == 1 || htype == 6)
                    htypeName = "tapered";
                else if (htype == 2 || htype == 7 || (htype >= 10 && htype <= 21))
                    htypeName = "counterbore";
                else if (htype == 3 || htype == 8 || htype == 24 || htype == 29 || htype == 30 || (htype >= 43 && htype <= 45))
                    htypeName = "countersink";
                else if (htype == 4 || htype == 9)
                    htypeName = "counterdrill";
                else if ((htype >= 31 && htype <= 36) || (htype >= 46 && htype <= 56))
                    htypeName = "tap";
                else if (htype >= 37 && htype <= 42)
                    htypeName = "pipe_tap";
                else if (htype >= 57 && htype <= 68)
                    htypeName = "counterbore_slot";
                else if (htype == 69 || htype == 70 || (htype >= 72 && htype <= 75))
                    htypeName = "hole_slot";
                else if (htype == 71 || (htype >= 76 && htype <= 79) || htype == 90)
                    htypeName = "countersink_slot";
                else
                    htypeName = $"type_{htype}";
                hj["hole_type"] = htypeName;
                hj["hole_type_code"] = htype;

                double dia = 0.0;
                try { dia = def.HoleDiameter; } catch { }
                if (dia <= 0) { try { dia = def.Diameter; } catch { } }
                if (dia <= 0) { try { dia = def.ThruHoleDiameter; } catch { } }
                if (dia > 0) hj["diameter"] = R6(dia);

                double depth = 0.0;
                try { depth = def.HoleDepth; } catch { }
                if (depth <= 0) { try { depth = def.Depth; } catch { } }
                if (depth <= 0) { try { depth = def.ThruHoleDepth; } catch { } }
                if (depth > 0) hj["depth"] = R6(depth);

                int ec = 0;
                try { ec = def.EndCondition; } catch { }
                hj["end"] = EndConditionName(ec);
                hj["end_code"] = ec;
                if (ec == (int)swEndConditions_e.swEndCondThroughAll || ec == (int)swEndConditions_e.swEndCondThroughAllBoth)
                    hj["through_all"] = true;

                try { string sz = def.FastenerSize; if (!string.IsNullOrEmpty(sz)) hj["fastener_size"] = sz; } catch { }
                try { int std = def.Standard2; hj["standard_code"] = std; } catch { }
                try { int ft = def.FastenerType2; hj["fastener_type_code"] = ft; } catch { }
                if (htype == 0 || htype == 6)
                {
                    try { double cbd = def.CounterBoreDiameter; if (cbd > 0) hj["cbore_diameter"] = R6(cbd); } catch { }
                    try { double cbh = def.CounterBoreDepth; if (cbh > 0) hj["cbore_depth"] = R6(cbh); } catch { }
                }
                if (htype == 1 || htype == 7)
                {
                    try { double csd = def.CounterSinkDiameter; if (csd > 0) hj["csink_diameter"] = R6(csd); } catch { }
                    try { double csa = def.CounterSinkAngle; if (csa > 0) hj["csink_angle_deg"] = R6(csa * 180.0 / Math.PI); } catch { }
                }

                // Read placement points from child placement sketch (2D ProfileFeature or 3D 3DProfileFeature).
                var ptsArr = new JArray();
                try
                {
                    var sub = feat.GetFirstSubFeature() as IFeature;
                    int sguard = 0;
                    while (sub != null && sguard++ < 16)
                    {
                        string st = sub.GetTypeName2();
                        if (st == "ProfileFeature" || st == "3DProfileFeature")
                        {
                            var sk = sub.GetSpecificFeature2() as ISketch;
                            var skPts = sk?.GetSketchPoints2() as object[];
                            if (skPts != null && skPts.Length > 0)
                            {
                                var xform = sk.ModelToSketchTransform?.Inverse() as MathTransform;
                                bool is3d = (st == "3DProfileFeature");
                                hj["placement_sketch"] = sub.Name;
                                hj["placement_is_3d"] = is3d;
                                if (!is3d)
                                {
                                    var planeInfo = ReadSketchPlane(sk);
                                    if (planeInfo != null) hj["placement_plane"] = planeInfo;
                                }
                                foreach (var po in skPts)
                                {
                                    var sp = po as ISketchPoint;
                                    if (sp == null) continue;
                                    double px = sp.X, py = sp.Y, pz = sp.Z;
                                    if (!is3d && xform != null)
                                    {
                                        var d = xform.ArrayData as double[];
                                        if (d != null && d.Length >= 12)
                                        {
                                            double wx = d[0] * px + d[3] * py + d[6] * pz + d[9];
                                            double wy = d[1] * px + d[4] * py + d[7] * pz + d[10];
                                            double wz = d[2] * px + d[5] * py + d[8] * pz + d[11];
                                            px = wx; py = wy; pz = wz;
                                        }
                                    }
                                    ptsArr.Add(new JArray { R6(px), R6(py), R6(pz) });
                                }
                                if (ptsArr.Count > 0) break;
                            }
                        }
                        sub = sub.GetNextSubFeature() as IFeature;
                    }
                }
                catch { }
                if (ptsArr.Count > 0) hj["points"] = ptsArr;
                // v0.9.10: Extract hole axis direction & origin from the HoleWzd feature's cylindrical face(s)
                // so 3D-placed HoleWzd (3DProfileFeature) carries full axis geometry for auto-IR mapping.
                try
                {
                    var hFaces = feat.GetFaces() as object[];
                    if (hFaces != null)
                    {
                        foreach (var fo in hFaces)
                        {
                            var hf = fo as IFace2;
                            var hs = hf?.GetSurface() as ISurface;
                            if (hs != null && hs.IsCylinder())
                            {
                                var cp = hs.CylinderParams as double[];
                                if (cp != null && cp.Length >= 7)
                                {
                                    double len = Math.Sqrt(cp[3] * cp[3] + cp[4] * cp[4] + cp[5] * cp[5]);
                                    if (len > 1e-9)
                                    {
                                        hj["axis_origin"] = new JArray { R6(cp[0]), R6(cp[1]), R6(cp[2]) };
                                        hj["axis"] = new JArray { R6(cp[3] / len), R6(cp[4] / len), R6(cp[5] / len) };
                                        break;
                                    }
                                }
                            }
                        }
                    }
                }
                catch { }
                fj["hole_wizard"] = hj;
            }
            catch { }
        }

        // MirrorPattern — the mirror PLANE name + the mirrored (seed) feature names, so a mirror is
        // reproducible without guessing what it mirrors. Plane/PatternFeatureArray sit behind
        // AccessSelections (temporarily rolls the model back); always released in finally — same
        // non-destructive discipline as feature_map. Best-effort: a failure just omits the block.
        private void TryReadMirror(IFeature feat, IModelDoc2 modelDoc, JObject fj, HashSet<string> priorFeatureNames = null)
        {
            try
            {
                var def = feat.GetDefinition() as IMirrorPatternFeatureData;
                if (def == null)
                {
                    var sdef = feat.GetDefinition() as IMirrorSolidFeatureData;
                    if (sdef == null) return;
                    var smj = new JObject { ["mirror_bodies"] = true };
                    bool sacc = false;
                    try { sacc = !_skipAccessSelections && sdef.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                    try
                    {
                        var po = sdef.Face;
                        string pn = (po as IFeature)?.Name;
                        if (pn != null) smj["plane"] = pn;
                        var srp = po as IRefPlane ?? (po as IFeature)?.GetSpecificFeature2() as IRefPlane;
                        if (srp != null)
                        {
                            double[] td = srp.Transform?.ArrayData as double[];
                            if (td != null && td.Length >= 12)
                            {
                                string ax = PrincipalAxis(td[6], td[7], td[8]);
                                string defRef = DefaultPlaneForAxis(ax);
                                if (defRef != null)
                                {
                                    smj["plane_ref"] = defRef;
                                    smj["plane_offset"] = R6(ax == "X" ? td[9] : ax == "Y" ? td[10] : td[11]);
                                }
                                else
                                {
                                    smj["plane_frame"] = new JObject
                                    {
                                        ["origin"] = new JArray(R6(td[9]), R6(td[10]), R6(td[11])),
                                        ["xdir"] = new JArray(R6(td[0]), R6(td[1]), R6(td[2])),
                                        ["ydir"] = new JArray(R6(td[3]), R6(td[4]), R6(td[5])),
                                    };
                                }
                            }
                        }
                        else if (po is IFace2 spf)
                        {
                            smj["plane_is_face"] = true;
                            var fj2 = BuildFaceJson(spf, -1);
                            if (fj2["point"] is JArray pt2 && pt2.Count >= 3)
                            {
                                var anc = new JObject { ["near"] = pt2 };
                                if (fj2["normal"] != null) anc["normal"] = fj2["normal"];
                                smj["plane_face"] = anc;
                            }
                        }
                        try { smj["body_count"] = sdef.GetPatternBodyCount(); } catch { }
                        try { if (sdef.KnitSurface) smj["knit_surfaces"] = true; } catch { }
                        try { smj["merge_solids"] = sdef.Merge; } catch { }
                        try
                        {
                            var pbArr = sdef.PatternBodyArray as object[];
                            if (pbArr != null && pbArr.Length > 0)
                            {
                                var bnames = new JArray();
                                bool anySheet = false;
                                bool anyUnresolvedBodyName = false;
                                foreach (var bo in pbArr)
                                {
                                    var b2 = bo as IBody2;
                                    var bn = b2?.Name;
                                    if (!string.IsNullOrEmpty(bn))
                                    {
                                        if (priorFeatureNames == null || priorFeatureNames.Contains(bn))
                                        {
                                            bnames.Add(bn);
                                        }
                                        else
                                        {
                                            // Avoid leaking a post-mirror feature name (e.g. merged body renamed to tail fillet)
                                            string priorHit = null;
                                            try
                                            {
                                                var bFeats = b2.GetFeatures() as object[];
                                                if (bFeats != null)
                                                {
                                                    foreach (var bfo in bFeats)
                                                    {
                                                        var bf = bfo as IFeature;
                                                        if (bf != null && !string.IsNullOrEmpty(bf.Name) && priorFeatureNames.Contains(bf.Name))
                                                            priorHit = bf.Name;
                                                    }
                                                }
                                            }
                                            catch { }
                                            if (priorHit != null)
                                            {
                                                bnames.Add(priorHit);
                                                smj["body_names_source"] = "history_before_mirror";
                                            }
                                            else
                                            {
                                                anyUnresolvedBodyName = true;
                                            }
                                        }
                                    }
                                    try { if (b2 != null && b2.GetType() == (int)swBodyType_e.swSheetBody) anySheet = true; } catch { }
                                }
                                if (bnames.Count > 0) smj["body_names"] = bnames;
                                else if (anyUnresolvedBodyName)
                                {
                                    smj["body_names_unavailable"] = true;
                                    smj["body_names_unavailable_reason"] = "rollback_skipped_merged_body";
                                }
                                if (anySheet) smj["is_surface_body"] = true;
                            }
                        }
                        catch { }
                        if (smj["plane"] == null && smj["plane_ref"] == null && smj["plane_face"] == null)
                        {
                            smj["plane_access_error"] = new JObject
                            {
                                ["code"] = _skipAccessSelections ? "rollback_budget_skipped" : (!sacc ? "access_selections_failed" : "plane_null"),
                                ["reason"] = _skipAccessSelections
                                    ? "AccessSelections skipped by rollback-budget/lightweight guard; mirror plane unreadable."
                                    : (!sacc ? "IMirrorSolidFeatureData.AccessSelections returned false." : "IMirrorSolidFeatureData.Face returned null.")
                            };
                        }
                    }
                    finally
                    {
                        if (sacc) { try { sdef.ReleaseSelectionAccess(); } catch { } }
                    }
                    fj["mirror"] = smj;
                    return;
                }
                var mj = new JObject();
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                try
                {
                    var planeObj = def.Plane;
                    string planeName = (planeObj as IFeature)?.Name;
                    if (planeName != null) mj["plane"] = planeName;
                    else if (_skipAccessSelections || !acc)
                    {
                        mj["plane_access_error"] = new JObject
                        {
                            ["code"] = _skipAccessSelections ? "rollback_budget_skipped" : "access_selections_failed",
                            ["reason"] = _skipAccessSelections
                                ? "AccessSelections skipped by rollback-budget/lightweight guard; mirror plane unreadable."
                                : "IMirrorPatternFeatureData.AccessSelections returned false."
                        };
                    }
                    // v0.9.5: Extract user-created RefPlane geometry (e.g. Excavator Mirror1 'Plane3')
                    // so auto-IR can emit {datum, offset} for axis-aligned user planes.
                    var rp = planeObj as IRefPlane ?? (planeObj as IFeature)?.GetSpecificFeature2() as IRefPlane;
                    if (rp != null)
                    {
                        try
                        {
                            double[] td = rp.Transform?.ArrayData as double[];
                            if (td != null && td.Length >= 12)
                            {
                                double ox = td[9], oy = td[10], oz = td[11];
                                double nx = td[6], ny = td[7], nz = td[8];
                                mj["plane_point"] = new JArray { R6(ox), R6(oy), R6(oz) };
                                mj["plane_normal"] = new JArray { R6(nx), R6(ny), R6(nz) };
                                string ax = PrincipalAxis(nx, ny, nz);
                                string defRef = DefaultPlaneForAxis(ax);
                                if (defRef != null)
                                {
                                    mj["plane_ref"] = defRef;
                                    mj["plane_offset"] = R6(ax == "X" ? ox : ax == "Y" ? oy : oz);
                                }
                            }
                        }
                        catch { }
                    }
                    else if (planeObj is IFace2 pf)
                    {
                        mj["plane_is_face"] = true;
                        var fjson = BuildFaceJson(pf, -1);
                        var pt = fjson["point"] as JArray;
                        if (pt != null && pt.Count >= 3)
                        {
                            var anc = new JObject { ["near"] = pt };
                            if (fjson["normal"] != null) anc["normal"] = fjson["normal"];
                            mj["plane_face"] = anc;
                        }
                    }
                    try { if (def.GeometryPattern) mj["geometry_pattern"] = true; } catch { }
                    var feats = def.PatternFeatureArray as object[];
                    if (feats != null)
                    {
                        var arr = new JArray();
                        foreach (var o in feats)
                        {
                            var f = o as IFeature;
                            if (f != null) arr.Add(f.Name);
                        }
                        if (arr.Count > 0) mj["features"] = arr;
                    }
                }
                finally
                {
                    if (acc) { try { def.ReleaseSelectionAccess(); } catch { } }
                }
                if (mj.Count > 0) fj["mirror"] = mj;
            }
            catch { }
        }

        // Read an extrude/cut feature's end-condition + depth (blind only) + normalized MCP reverse flag.
        // We deliberately do NOT synthesize an absolute axis ("+Z"/"-Z"): tested on the gear, SW's cut
        // direction is "into material", which a simple sketch-normal × reverse does NOT capture (a top-face
        // pocket reads reverse=false yet cuts -Z), so a computed axis would be WRONG for cuts. The sketch
        // plane's offset (≠0 ⇒ a face) already gives the real direction cue. Native cut direction flags are
        // inverted below to match the creation tool; a guaranteed-correct absolute direction is deferred.
        // v0.4.0 reverse extractors: MiterFlange, ClosedCorner, ConvertToSheetMetal, SplitBody.
        // v0.8.2: Constant-radius Fillet reverse extraction via ISimpleFilletFeatureData2.
        // AccessSelections rolls back strictly to this single feature and returns the EXACT user-selected
        private static bool TryIsSmoothTangentSeam(IEdge ed, double[] midPt, out double dihedralDeg)
        {
            dihedralDeg = 0.0;
            if (ed == null || midPt == null || midPt.Length < 3) return false;
            if (double.IsNaN(midPt[0]) || double.IsInfinity(midPt[0])
                || double.IsNaN(midPt[1]) || double.IsInfinity(midPt[1])
                || double.IsNaN(midPt[2]) || double.IsInfinity(midPt[2]))
                return false;
            try
            {
                object[] adj = null;
                try { adj = ed.GetTwoAdjacentFaces2() as object[]; } catch { return false; }
                if (adj == null || adj.Length < 2) return false;
                var f0 = adj[0] as IFace2;
                var f1 = adj[1] as IFace2;
                if (f0 == null || f1 == null) return false;
                IntPtr p0 = IntPtr.Zero, p1 = IntPtr.Zero;
                try
                {
                    p0 = Marshal.GetIUnknownForObject(f0);
                    p1 = Marshal.GetIUnknownForObject(f1);
                    if (p0 == IntPtr.Zero || p1 == IntPtr.Zero || p0 == p1) return false;
                }
                catch { return false; }
                finally
                {
                    if (p0 != IntPtr.Zero) try { Marshal.Release(p0); } catch { }
                    if (p1 != IntPtr.Zero) try { Marshal.Release(p1); } catch { }
                }
                try
                {
                    if (f0.IGetSurface() == null || f1.IGetSurface() == null) return false;
                }
                catch { return false; }
                var n0 = FaceNormalAtPoint(f0, midPt[0], midPt[1], midPt[2]);
                var n1 = FaceNormalAtPoint(f1, midPt[0], midPt[1], midPt[2]);
                if (n0 == null || n1 == null || n0.Length < 3 || n1.Length < 3) return false;
                for (int k = 0; k < 3; k++)
                {
                    if (double.IsNaN(n0[k]) || double.IsInfinity(n0[k])
                        || double.IsNaN(n1[k]) || double.IsInfinity(n1[k]))
                        return false;
                }
                double dot = Math.Max(-1.0, Math.Min(1.0, n0[0] * n1[0] + n0[1] * n1[1] + n0[2] * n1[2]));
                dihedralDeg = 180.0 - Math.Acos(dot) * (180.0 / Math.PI);
                return dot >= 0.9994;
            }
            catch { return false; }
        }

        private static bool TryGetEdgeEndpointTangents(IEdge ed, double[] sp, double[] ep, out double[] tStart, out double[] tEnd)
        {
            tStart = null;
            tEnd = null;
            if (ed == null || sp == null || ep == null || sp.Length < 3 || ep.Length < 3) return false;
            try
            {
                var cpd = ed.GetCurveParams3();
                if (cpd == null) return false;
                var ev0 = ed.Evaluate2(cpd.UMinValue, 1) as double[];
                var ev1 = ed.Evaluate2(cpd.UMaxValue, 1) as double[];
                if (ev0 == null || ev1 == null || ev0.Length < 6 || ev1.Length < 6) return false;
                var u0 = VecNorm3(new[] { ev0[3], ev0[4], ev0[5] });
                var u1 = VecNorm3(new[] { ev1[3], ev1[4], ev1[5] });
                if (u0 == null || u1 == null) return false;
                double d0ToStart = (ev0[0] - sp[0]) * (ev0[0] - sp[0]) + (ev0[1] - sp[1]) * (ev0[1] - sp[1]) + (ev0[2] - sp[2]) * (ev0[2] - sp[2]);
                double d0ToEnd = (ev0[0] - ep[0]) * (ev0[0] - ep[0]) + (ev0[1] - ep[1]) * (ev0[1] - ep[1]) + (ev0[2] - ep[2]) * (ev0[2] - ep[2]);
                if (d0ToStart <= d0ToEnd)
                {
                    tStart = u0;
                    tEnd = u1;
                }
                else
                {
                    tStart = new[] { -u1[0], -u1[1], -u1[2] };
                    tEnd = new[] { -u0[0], -u0[1], -u0[2] };
                }
                return true;
            }
            catch { return false; }
        }

        // pre-fillet IEdge objects (without noisy truncated neighbor edges from topology diffing).
        private void TryReadFillet(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as ISimpleFilletFeatureData2;
                if (def == null) return;
                var flj = new JObject
                {
                    ["radius"] = R6(def.DefaultRadius),
                    ["propagate_tangent"] = def.PropagateToTangentFaces,
                };
                try { if (def.AsymmetricFillet) { flj["asymmetric"] = true; flj["distance2"] = R6(def.DefaultDistance); } } catch { }
                try { int ov = def.OverflowType; if (ov != 0) flj["overflow_type"] = ov; } catch { }
                try
                {
                    int ct = def.ConicTypeForCrossSectionProfile;
                    if (ct != 0)
                    {
                        flj["conic_type"] = ct;
                        // v0.9.1: Read conic rho from D3 display dimension or DefaultConicRhoOrRadius.
                        double rho = 0.0;
                        try
                        {
                            var dd = feat.GetFirstDisplayDimension() as IDisplayDimension;
                            while (dd != null)
                            {
                                var dim = dd.GetDimension2(0) as IDimension;
                                if (dim != null)
                                {
                                    string dn = dim.Name ?? "";
                                    if (string.Equals(dn, "D3", StringComparison.OrdinalIgnoreCase))
                                    {
                                        double sv = dim.SystemValue;
                                        if (sv > 0.0 && sv < 1.0) { rho = sv; break; }
                                    }
                                }
                                dd = feat.GetNextDisplayDimension(dd) as IDisplayDimension;
                            }
                        }
                        catch { }
                        if (rho <= 0.0 || rho >= 1.0)
                        {
                            try
                            {
                                double dr = def.DefaultConicRhoOrRadius;
                                if (dr > 0.0 && dr < 1.0) rho = dr;
                            }
                            catch { }
                        }
                        if (rho > 0.0 && rho < 1.0)
                            flj["conic_rho"] = R6(rho);
                    }
                }
                catch { }
                try { if (!def.KeepFeatures) flj["keep_features"] = false; } catch { }
                try { if (def.ConstantWidth) flj["constant_width"] = true; } catch { }
                try { int ft = def.Type; if (ft != 0) flj["fillet_type"] = ft; } catch { }
                try
                {
                    var outFaces = feat.GetFaces() as object[];
                    flj["created_face_count"] = outFaces?.Length ?? 0;
                }
                catch { }
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                if (!acc)
                {
                    flj["edges_unavailable"] = true;
                    flj["edges_unavailable_reason"] = _skipAccessSelections ? "rollback_budget_skipped" : "access_selections_failed";
                }
                if (acc)
                {
                    try
                    {
                        // v0.9.2: Union ALL 4 selection containers (Edges, GetFaces(0), Loops, Features)
                        // instead of if/else-if/else. Mixed selections (e.g. Wheel Fillet1: 4 rim edges +
                        // spoke faces/features = 42 total edges) previously dropped faces/loops/features
                        // whenever def.Edges was non-empty.
                        const int maxFilletEdges = 512;
                        var collected = new List<Tuple<IEdge, JObject>>();
                        var seenKeys = new HashSet<string>(StringComparer.Ordinal);
                        var seenPtrs = new HashSet<IntPtr>();
                        int srcEdges = 0, srcFaces = 0, srcLoops = 0, srcFeatures = 0;

                        Action<IEdge> addEdge = (IEdge ed) =>
                        {
                            if (ed == null || collected.Count >= maxFilletEdges) return;
                            IntPtr ptr = IntPtr.Zero;
                            try
                            {
                                ptr = Marshal.GetIUnknownForObject(ed);
                                if (!seenPtrs.Add(ptr)) return;
                            }
                            catch { }
                            finally
                            {
                                if (ptr != IntPtr.Zero) Marshal.Release(ptr);
                            }
                            var ej = BuildEdgeJson(ed, -1);
                            var mid = ej["mid"] as JArray;
                            string key = $"{ej.Value<string>("kind")}|{Math.Round(ej.Value<double?>("length") ?? 0.0, 5):F5}|" +
                                (mid != null && mid.Count >= 3
                                    ? $"{Math.Round((double)mid[0], 5):F5},{Math.Round((double)mid[1], 5):F5},{Math.Round((double)mid[2], 5):F5}"
                                    : "");
                            if (seenKeys.Add(key))
                                collected.Add(Tuple.Create(ed, ej));
                        };

                        object[] edges = null;
                        try { edges = def.Edges as object[]; } catch { }
                        if (edges != null && edges.Length > 0)
                        {
                            srcEdges = edges.Length;
                            foreach (var eo in edges)
                                addEdge(eo as IEdge);
                        }

                        // v0.9.7: Full-round fillet (fillet_type=3) uses swSimpleFilletWhichFaces_e:
                        // swFullRoundFilletSet1=3, swFullRoundFilletCenterSet=4, swFullRoundFilletSet2=5.
                        int ftVal = 0;
                        try { ftVal = def.Type; } catch { }
                        if (ftVal == (int)swSimpleFilletType_e.swFullRoundFillet
                            || ftVal == (int)swSimpleFilletType_e.swFaceFillet)
                        {
                            int[] whichOnes = ftVal == (int)swSimpleFilletType_e.swFullRoundFillet
                                ? new[]
                                {
                                    (int)swSimpleFilletWhichFaces_e.swFullRoundFilletSet1,
                                    (int)swSimpleFilletWhichFaces_e.swFullRoundFilletCenterSet,
                                    (int)swSimpleFilletWhichFaces_e.swFullRoundFilletSet2
                                }
                                : new[]
                                {
                                    (int)swSimpleFilletWhichFaces_e.swFaceFilletSet1,
                                    (int)swSimpleFilletWhichFaces_e.swFaceFilletSet2
                                };
                            for (int fsi = 0; fsi < whichOnes.Length; fsi++)
                            {
                                object[] fsObjs = null;
                                try { fsObjs = def.GetFaces(whichOnes[fsi]) as object[]; } catch { }
                                if (fsObjs != null && fsObjs.Length > 0)
                                {
                                    var fsArr = new JArray();
                                    foreach (var fo in fsObjs)
                                    {
                                        var face = fo as IFace2;
                                        if (face == null) continue;
                                        var fjFace = BuildFaceJson(face, -1);
                                        var pt = fjFace["point"] as JArray;
                                        if (pt != null && pt.Count == 3)
                                        {
                                            var fanc = new JObject { ["near"] = pt };
                                            if (fjFace["kind"] != null) fanc["kind"] = fjFace["kind"];
                                            if (fjFace["normal"] != null) fanc["normal"] = fjFace["normal"];
                                            fsArr.Add(fanc);
                                        }
                                    }
                                    if (fsArr.Count > 0) flj[$"face_set{fsi + 1}"] = fsArr;
                                }
                            }
                        }

                        object[] fObjs = null;
                        try { fObjs = def.GetFaces(0) as object[]; } catch { }
                        if (fObjs != null && fObjs.Length > 0)
                        {
                            srcFaces = fObjs.Length;
                            flj["face_count"] = fObjs.Length;
                            var farr = new JArray();
                            foreach (var fo in fObjs)
                            {
                                var face = fo as IFace2;
                                if (face == null) continue;
                                var fjFace = BuildFaceJson(face, -1);
                                var pt = fjFace["point"] as JArray;
                                if (pt != null && pt.Count == 3)
                                {
                                    var fanc = new JObject { ["near"] = pt };
                                    if (fjFace["kind"] != null) fanc["kind"] = fjFace["kind"];
                                    farr.Add(fanc);
                                }
                                var fes = face.GetEdges() as object[];
                                if (fes != null)
                                    foreach (var feo in fes) addEdge(feo as IEdge);
                            }
                            if (farr.Count > 0) flj["faces"] = farr;
                        }

                        object[] lObjs = null;
                        try { lObjs = def.Loops as object[]; } catch { }
                        if (lObjs != null && lObjs.Length > 0)
                        {
                            srcLoops = lObjs.Length;
                            foreach (var lo in lObjs)
                            {
                                var lp = lo as ILoop2;
                                var les = lp?.GetEdges() as object[];
                                if (les != null)
                                    foreach (var leo in les) addEdge(leo as IEdge);
                            }
                        }

                        object[] featObjs = null;
                        try { featObjs = def.Features as object[]; } catch { }
                        if (featObjs != null && featObjs.Length > 0)
                        {
                            srcFeatures = featObjs.Length;
                            foreach (var fto in featObjs)
                            {
                                var sf = fto as IFeature;
                                var sfaces = sf?.GetFaces() as object[];
                                if (sfaces == null) continue;
                                foreach (var sfo in sfaces)
                                {
                                    var sface = sfo as IFace2;
                                    var ses = sface?.GetEdges() as object[];
                                    if (ses != null)
                                        foreach (var seo in ses) addEdge(seo as IEdge);
                                }
                            }
                        }

                        // v0.36.4 (Issue #124 #25): Filter 180-deg G1 smooth tangent seams (fallback to original if all skipped),
                        // then deduplicate same tangent-chain anchors when PropagateToTangentFaces is true.
                        var kept = new List<Tuple<IEdge, JObject>>();
                        int skippedSmoothSeamCount = 0;
                        foreach (var item in collected)
                        {
                            var ej = item.Item2;
                            var midArr = ej["mid"] as JArray;
                            double[] midPt = (midArr != null && midArr.Count >= 3)
                                ? new[] { (double)midArr[0], (double)midArr[1], (double)midArr[2] }
                                : null;
                            double dihDeg;
                            if (TryIsSmoothTangentSeam(item.Item1, midPt, out dihDeg))
                            {
                                skippedSmoothSeamCount++;
                                continue;
                            }
                            kept.Add(item);
                        }
                        if (kept.Count == 0 && collected.Count > 0)
                        {
                            kept = collected;
                            skippedSmoothSeamCount = 0;
                        }

                        int dedupedTangentCount = 0;
                        bool propTan = false;
                        try { propTan = def.PropagateToTangentFaces; } catch { }
                        if (propTan && kept.Count > 1)
                        {
                            int n = kept.Count;
                            var spList = new double[n][];
                            var epList = new double[n][];
                            var tsList = new double[n][];
                            var teList = new double[n][];
                            var validTan = new bool[n];
                            for (int i = 0; i < n; i++)
                            {
                                var ej = kept[i].Item2;
                                string ek = ej.Value<string>("kind") ?? "";
                                double chord = ej.Value<double?>("chord_length") ?? 0.0;
                                if (ek == "circle" || chord <= 1e-9) continue;
                                var spA = ej["start"] as JArray;
                                var epA = ej["end"] as JArray;
                                if (spA == null || epA == null || spA.Count < 3 || epA.Count < 3) continue;
                                var sp = new[] { (double)spA[0], (double)spA[1], (double)spA[2] };
                                var ep = new[] { (double)epA[0], (double)epA[1], (double)epA[2] };
                                double[] ts, te;
                                if (TryGetEdgeEndpointTangents(kept[i].Item1, sp, ep, out ts, out te))
                                {
                                    spList[i] = sp;
                                    epList[i] = ep;
                                    tsList[i] = ts;
                                    teList[i] = te;
                                    validTan[i] = true;
                                }
                            }
                            var parent = new int[n];
                            for (int i = 0; i < n; i++) parent[i] = i;
                            Func<int, int> findRoot = (int x) =>
                            {
                                while (parent[x] != x) { parent[x] = parent[parent[x]]; x = parent[x]; }
                                return x;
                            };
                            Action<int, int> unionNodes = (int x, int y) =>
                            {
                                int rx = findRoot(x), ry = findRoot(y);
                                if (rx != ry) { if (rx < ry) parent[ry] = rx; else parent[rx] = ry; }
                            };
                            Func<double[], double[], double> d3 = (double[] a, double[] b) =>
                                Math.Sqrt((a[0] - b[0]) * (a[0] - b[0]) + (a[1] - b[1]) * (a[1] - b[1]) + (a[2] - b[2]) * (a[2] - b[2]));
                            Func<double[], double[], double> dot3 = (double[] a, double[] b) =>
                                a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
                            const double epTol = 1e-5;
                            const double cosTol = 0.9985;
                            for (int i = 0; i < n; i++)
                            {
                                if (!validTan[i]) continue;
                                var ntsI = new[] { -tsList[i][0], -tsList[i][1], -tsList[i][2] };
                                for (int j = i + 1; j < n; j++)
                                {
                                    if (!validTan[j]) continue;
                                    var nteJ = new[] { -teList[j][0], -teList[j][1], -teList[j][2] };
                                    bool conn =
                                        (d3(epList[i], spList[j]) <= epTol && dot3(teList[i], tsList[j]) >= cosTol) ||
                                        (d3(epList[i], epList[j]) <= epTol && dot3(teList[i], nteJ) >= cosTol) ||
                                        (d3(spList[i], spList[j]) <= epTol && dot3(ntsI, tsList[j]) >= cosTol) ||
                                        (d3(spList[i], epList[j]) <= epTol && dot3(ntsI, nteJ) >= cosTol);
                                    if (conn) unionNodes(i, j);
                                }
                            }
                            var finalKept = new List<Tuple<IEdge, JObject>>();
                            var seenRoots = new HashSet<int>();
                            for (int i = 0; i < n; i++)
                            {
                                if (!validTan[i]) { finalKept.Add(kept[i]); continue; }
                                int r = findRoot(i);
                                if (!seenRoots.Add(r)) { dedupedTangentCount++; continue; }
                                finalKept.Add(kept[i]);
                            }
                            if (finalKept.Count > 0) kept = finalKept;
                        }

                        var earr = new JArray();
                        foreach (var item in kept)
                            earr.Add(item.Item2);

                        if (skippedSmoothSeamCount > 0)
                            flj["filtered_smooth_seam_count"] = skippedSmoothSeamCount;
                        if (dedupedTangentCount > 0)
                            flj["deduped_tangent_chain_count"] = dedupedTangentCount;
                        if (earr.Count > 0)
                        {
                            flj["edge_count"] = earr.Count;
                            flj["edges"] = earr;
                        }
                        else if (flj["face_set1"] == null && flj["faces"] == null)
                        {
                            flj["edges_unavailable"] = true;
                            flj["edges_unavailable_reason"] = "empty_selection_readback";
                        }
                        if (srcFaces > 0 || srcLoops > 0 || srcFeatures > 0)
                        {
                            var sc = new JObject();
                            if (srcEdges > 0) sc["edges"] = srcEdges;
                            if (srcFaces > 0) sc["faces"] = srcFaces;
                            if (srcLoops > 0) sc["loops"] = srcLoops;
                            if (srcFeatures > 0) sc["features"] = srcFeatures;
                            flj["source_counts"] = sc;
                        }
                    }
                    catch { }
                    finally
                    {
                        try { def.ReleaseSelectionAccess(); } catch { }
                    }
                }
                fj["fillet"] = flj;
            }
            catch { }
        }

        private void TryReadShell(IFeature feat, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IShellFeatureData;
                if (def == null) return;
                var sj = new JObject
                {
                    ["thickness"] = R6(def.Thickness),
                    ["outward"] = def.Direction,
                };
                bool acc = false;
                try { acc = !_skipAccessSelections && def.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                if (acc)
                {
                    try
                    {
                        var rfArr = new JArray();
                        var removed = def.FacesRemoved as object[];
                        if (removed != null)
                        {
                            foreach (var fo in removed)
                            {
                                var face = fo as IFace2;
                                if (face == null) continue;
                                var fjFace = BuildFaceJson(face, -1);
                                var pt = fjFace["point"] as JArray;
                                if (pt != null && pt.Count == 3)
                                {
                                    var anc = new JObject { ["near"] = pt };
                                    if (fjFace["kind"] != null) anc["kind"] = fjFace["kind"];
                                    rfArr.Add(anc);
                                }
                            }
                        }
                        sj["remove_faces"] = rfArr;
                    }
                    finally
                    {
                        try { def.ReleaseSelectionAccess(); } catch { }
                    }
                }
                fj["shell"] = sj;
            }
            catch { }
        }

        private void TryReadMiterFlange(IFeature feat, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IMiterFlangeFeatureData;
                if (def == null) return;
                var mj = new JObject();
                try { mj["use_default_radius"] = def.UseDefaultBendRadius; } catch { }
                try { mj["bend_radius"] = R6(def.BendRadius); } catch { }
                try { mj["gap_distance"] = R6(def.GapDistance); } catch { }
                try { mj["start_offset"] = R6(def.StartOffset); } catch { }
                try { mj["end_offset"] = R6(def.EndOffset); } catch { }
                try { mj["trim_side_bends"] = def.UsePositionTrimSideBends; } catch { }
                fj["miter_flange"] = mj;
            }
            catch { }
        }

        private void TryReadClosedCorner(IFeature feat, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as IClosedCornerFeatureData;
                if (def == null) return;
                var cj = new JObject();
                try
                {
                    int ct = def.CornerType;
                    cj["corner_type"] = ct == 1 ? "overlap" : ct == 2 ? "underlap" : "butt";
                }
                catch { }
                try { cj["gap_distance"] = R6(def.GapDistance); } catch { }
                try { cj["overlap_ratio"] = R6(def.OverlapUnderlapRatio); } catch { }
                try { cj["open_bend_region"] = def.OpenBendRegion; } catch { }
                fj["closed_corner"] = cj;
            }
            catch { }
        }

        private void TryReadConvertToSheetMetal(IFeature feat, JObject fj)
        {
            try
            {
                if (feat.GetTypeName2() != "SMConvertToSheetMetal" && feat.GetTypeName2() != "ConvertSolid") return;
                fj["convert_to_sheet_metal"] = new JObject { ["detected"] = true };
            }
            catch { }
        }

        private void TryReadSplitBody(IFeature feat, JObject fj)
        {
            try
            {
                var def = feat.GetDefinition() as ISplitBodyFeatureData;
                if (def == null) return;
                var sj = new JObject();
                try { sj["consume_cut_bodies"] = def.Consume; } catch { }
                // v0.26.8: Populate parent_features & trimming tools from GetParents() (zero AccessSelections)
                // so thin_ir_mapper._split_body_node can resolve tools on SW2024/SW2026.
                try
                {
                    var pArr = feat.GetParents() as object[];
                    if (pArr != null && pArr.Length > 0)
                    {
                        var pNames = new JArray();
                        var toolNames = new JArray();
                        foreach (var po in pArr)
                        {
                            var pf = po as IFeature;
                            if (pf == null || string.IsNullOrEmpty(pf.Name)) continue;
                            pNames.Add(pf.Name);
                            string ptn = pf.GetTypeName2() ?? "";
                            if (string.Equals(ptn, "RefPlane", StringComparison.OrdinalIgnoreCase))
                            {
                                string toolLabel = pf.Name;
                                var rp = pf.GetSpecificFeature2() as IRefPlane;
                                var td = rp?.Transform?.ArrayData as double[];
                                if (td != null && td.Length >= 12)
                                {
                                    string ax = PrincipalAxis(td[6], td[7], td[8]);
                                    string dp = DefaultPlaneForAxis(ax);
                                    if (dp != null && Math.Abs(ax == "X" ? td[9] : ax == "Y" ? td[10] : td[11]) < 1e-6)
                                        toolLabel = dp;
                                }
                                toolNames.Add(toolLabel);
                            }
                            else if (ptn == "ProfileFeature" || ptn == "3DProfileFeature" || ptn.Contains("RefSurface") || ptn == "NetBlend" || ptn == "SewRefSurface")
                            {
                                toolNames.Add(pf.Name);
                            }
                        }
                        if (pNames.Count > 0) sj["parent_features"] = pNames;
                        if (toolNames.Count > 0) sj["tools"] = toolNames;
                    }
                }
                catch { }
                fj["split_body"] = sj;
            }
            catch { }
        }

        private JObject ReadExtrude(IFeature feat, string featureType, IModelDoc2 modelDoc = null)
        {
            try
            {
                var ed = feat.GetDefinition() as IExtrudeFeatureData;
                if (ed == null) return null;
                var ej = new JObject();
                int endc = ed.GetEndCondition(true);
                ej["end"] = EndConditionName(endc);
                ej["end_native"] = new JObject
                {
                    ["code"] = endc,
                    ["name"] = EndConditionNativeName(endc)
                };
                if (endc == (int)swEndConditions_e.swEndCondBlind
                    || endc == (int)swEndConditions_e.swEndCondMidPlane)
                    ej["depth"] = R6(ed.GetDepth(true));
                var ed2 = feat.GetDefinition() as IExtrudeFeatureData2;
                // v0.8.3 / v0.8.5: Extract target face anchor for up_to_surface / offset_from_surface extrudes.
                bool isUpToOrOffset = endc == (int)swEndConditions_e.swEndCondUpToSurface
                    || endc == (int)swEndConditions_e.swEndCondOffsetFromSurface;
                if (endc == (int)swEndConditions_e.swEndCondOffsetFromSurface)
                {
                    ej["offset_distance"] = R6(ed.GetDepth(true));
                    if (ed2 != null)
                    {
                        try { if (ed2.GetReverseOffset(true)) ej["offset_reverse"] = true; } catch { }
                        try { if (ed2.GetTranslateSurface(true)) ej["translate_surface"] = true; } catch { }
                    }
                }

                // v0.9.2: Read extrude start condition (FromType: 0=sketch_plane, 1=surface, 2=vertex, 3=offset)
                // and parent sketch region count so shared-sketch / From-offset cuts and multi-region extrudes
                // are faithfully preserved in the recipe.
                int fromType = 0;
                if (ed2 != null)
                {
                    try { fromType = ed2.FromType; } catch { }
                    if (fromType == 3)
                    {
                        ej["from_type"] = "offset";
                        try { ej["from_offset"] = R6(ed2.FromOffsetDistance); } catch { }
                        try { ej["from_offset_reverse"] = ed2.FromOffsetReverse; } catch { }
                    }
                    else if (fromType == 1) ej["from_type"] = "surface";
                    else if (fromType == 2) ej["from_type"] = "vertex";
                }

                ISketch parentSketch = null;
                string parentSketchName = null;
                int skRegionCount = 0;
                try
                {
                    var parents = feat.GetParents() as object[];
                    if (parents != null)
                    {
                        foreach (var po in parents)
                        {
                            var pf = po as IFeature;
                            if (pf != null && pf.GetTypeName2() == "ProfileFeature")
                            {
                                parentSketch = pf.GetSpecificFeature2() as ISketch;
                                parentSketchName = pf.Name;
                                if (parentSketch != null)
                                {
                                    skRegionCount = parentSketch.GetSketchRegionCount();
                                    break;
                                }
                            }
                        }
                    }
                }
                catch { }
                if (skRegionCount > 1)
                    ej["sketch_region_count"] = skRegionCount;

                bool needAccess = isUpToOrOffset || fromType == 1 || fromType == 2 || skRegionCount > 1;
                if (needAccess && ed2 != null && modelDoc != null)
                {
                    bool acc = false;
                    try
                    {
                        acc = !_skipAccessSelections && ed2.AccessSelections(modelDoc as ModelDoc2, null);
                        if (acc)
                        {
                            if (isUpToOrOffset)
                            {
                                int refType = 0;
                                var rf = ed2.GetEndConditionReference(true, out refType) as IFace2;
                                if (rf != null)
                                {
                                    var fjson = BuildFaceJson(rf, -1);
                                    var pt = fjson["point"] as JArray;
                                    if (pt != null && pt.Count >= 3)
                                    {
                                        var anc = new JObject { ["near"] = pt };
                                        var fk = fjson.Value<string>("kind");
                                        if (!string.IsNullOrEmpty(fk)) anc["kind"] = fk;
                                        if (fjson["radius"] != null) anc["radius"] = fjson["radius"];
                                        if (fjson["normal"] != null) anc["normal"] = fjson["normal"];
                                        ej["up_to_face"] = anc;
                                    }
                                }
                            }
                            if (fromType == 1)
                            {
                                try
                                {
                                    object fe = null;
                                    int feType = 0;
                                    ed2.GetFromEntity(out fe, out feType);
                                    if (fe is IFace2 ff)
                                    {
                                        var ffj = BuildFaceJson(ff, -1);
                                        if (ffj["point"] != null) ej["from_plane_point"] = ffj["point"];
                                        if (ffj["normal"] != null) ej["from_plane_normal"] = ffj["normal"];
                                        if (ffj["kind"] != null) ej["from_entity_kind"] = ffj["kind"];
                                    }
                                    else
                                    {
                                        var rp = fe as IRefPlane ?? (fe as IFeature)?.GetSpecificFeature2() as IRefPlane;
                                        if (rp != null)
                                        {
                                            var tr = rp.Transform;
                                            double[] td = tr?.ArrayData as double[];
                                            if (td != null && td.Length >= 12)
                                            {
                                                ej["from_plane_point"] = new JArray { R6(td[9]), R6(td[10]), R6(td[11]) };
                                                ej["from_plane_normal"] = new JArray { R6(td[6]), R6(td[7]), R6(td[8]) };
                                                ej["from_entity_kind"] = "ref_plane";
                                            }
                                        }
                                    }
                                }
                                catch { }
                            }
                            else if (fromType == 2)
                            {
                                try
                                {
                                    object fev = null;
                                    int fevType = 0;
                                    ed2.GetFromEntity(out fev, out fevType);
                                    var fv = fev as IVertex;
                                    var vp = fv?.GetPoint() as double[];
                                    if (vp != null && vp.Length >= 3)
                                        ej["from_point"] = new JArray { R6(vp[0]), R6(vp[1]), R6(vp[2]) };
                                }
                                catch { }
                            }
                            if (skRegionCount > 1 && parentSketch != null)
                            {
                                string regionAnchorError = null;
                                JArray resolvedRarr = null, resolvedAarr = null;
                                try
                                {
                                    var contours = ed2.Contours as object[];
                                    if (contours == null || contours.Length == 0)
                                    {
                                        // No explicit contour subset recorded on the feature: default whole-sketch extrusion.
                                    }
                                    else
                                    {
                                        ej["contour_count"] = contours.Length;
                                        var allRegions = parentSketch.GetSketchRegions() as object[];
                                        if (allRegions == null || allRegions.Length == 0)
                                            throw new Exception("profile sketch has no ISketchRegion objects");

                                        // Pre-extract each region's ordered sketch-local boundary segments once.
                                        // Matching is by symmetric point-to-segment distance (independent of loop
                                        // order, centroid conventions, and COM wrapper identity).
                                        var regSegs = new List<double[]>[allRegions.Length];
                                        for (int ri = 0; ri < allRegions.Length; ri++)
                                        {
                                            List<double[]> op; List<List<double[]>> hp; JArray lj; string gerr;
                                            if (!TryExtractRegionLocalGeometry(parentSketch, allRegions[ri] as ISketchRegion,
                                                    out op, out hp, out lj, out gerr))
                                                throw new Exception($"region[{ri}] local boundary unresolved: {gerr}");
                                            var sl = new List<double[]>();
                                            AddPolylineSegments(op, sl);
                                            foreach (var holeP in hp) AddPolylineSegments(holeP, sl);
                                            regSegs[ri] = sl;
                                        }

                                        // Preserve feature contour selection order in matchedOrder; each contour
                                        // must resolve uniquely to one distinct sketch region.
                                        var matchedOrder = new List<int>();
                                        foreach (var coObj in contours)
                                        {
                                            if (coObj == null) throw new Exception("null entry in IExtrudeFeatureData2.Contours");
                                            List<double[]> cSegs; string cErr;
                                            if (!TryExtractContourLocalSegments(parentSketch, coObj, out cSegs, out cErr))
                                                throw new Exception($"contour local segments unresolved: {cErr}");
                                            int bestRi = -1, secondRi = -1;
                                            double bestD = double.MaxValue, secondD = double.MaxValue;
                                            for (int ri = 0; ri < allRegions.Length; ri++)
                                            {
                                                if (matchedOrder.Contains(ri)) continue;
                                                double d = SymmetricSegmentDistance(cSegs, regSegs[ri]);
                                                if (d < bestD) { secondD = bestD; secondRi = bestRi; bestD = d; bestRi = ri; }
                                                else if (d < secondD) { secondD = d; secondRi = ri; }
                                            }
                                            if (bestRi < 0 || bestD > 2e-4
                                                || (secondRi >= 0 && secondD < Math.Max(bestD * 5.0, bestD + 5e-5)))
                                                throw new Exception($"contour local-boundary match unresolved or ambiguous (bestD={bestD:G4}m, secondD={secondD:G4}m)");
                                            matchedOrder.Add(bestRi);
                                        }
                                        if (matchedOrder.Count != contours.Length)
                                            throw new Exception($"matched {matchedOrder.Count} of {contours.Length} contours");

                                        resolvedRarr = new JArray();
                                        resolvedAarr = new JArray();
                                        for (int pos = 0; pos < matchedOrder.Count; pos++)
                                        {
                                            int mi = matchedOrder[pos];
                                            JObject fullAnchor;
                                            string anchorBuildError;
                                            if (!TryBuildRegionAnchorFull(parentSketch, allRegions[mi] as ISketchRegion,
                                                    parentSketchName, out fullAnchor, out anchorBuildError))
                                                throw new Exception($"region[{mi}] anchor_unresolved: {anchorBuildError}");
                                            fullAnchor["region_index"] = mi;
                                            fullAnchor["selection_index"] = pos;
                                            fullAnchor["owner_feature"] = feat.Name;
                                            if (!string.IsNullOrEmpty(parentSketchName))
                                                fullAnchor["sketch_feature"] = parentSketchName;
                                            resolvedRarr.Add(mi);
                                            resolvedAarr.Add(fullAnchor);
                                        }
                                    }
                                }
                                catch (Exception regEx)
                                {
                                    resolvedRarr = null;
                                    resolvedAarr = null;
                                    regionAnchorError = regEx.Message;
                                }

                                if (resolvedRarr != null && resolvedAarr != null)
                                {
                                    ej["region_indices"] = resolvedRarr;
                                    ej["region_anchors"] = resolvedAarr; // complete array or nothing
                                }
                                else if (!string.IsNullOrEmpty(regionAnchorError))
                                {
                                    ej["region_anchor_error"] = new JObject
                                    {
                                        ["code"] = "anchor_unresolved",
                                        ["reason"] = regionAnchorError,
                                        ["owner_feature"] = feat.Name,
                                        ["sketch_feature"] = parentSketchName
                                    };
                                }
                            }
                        }
                        else if (skRegionCount > 1)
                        {
                            ej["region_anchor_error"] = new JObject
                            {
                                ["code"] = "anchor_unresolved",
                                ["reason"] = _skipAccessSelections
                                    ? "AccessSelections skipped by lightweight/body-count/rollback-budget guard; contour subset not readable"
                                    : "ed2.AccessSelections returned false; contour subset not readable",
                                ["owner_feature"] = feat.Name,
                                ["sketch_feature"] = parentSketchName
                            };
                        }
                    }
                    catch { }
                    finally
                    {
                        if (acc) { try { ed2.ReleaseSelectionAccess(); } catch { } }
                    }
                }
                // v0.3.7 + v0.4.4: Instant3D extrusions report GetTypeName2() == "ICE" for BOTH bosses and cuts,
                // while base extrusions ("Extrusion") return IsBossFeature() == false (Base != Boss in SW API).
                // Trust explicit featureType first; query IsBossFeature() only for ambiguous "ICE".
                bool isCut;
                if (featureType == "Cut" || featureType == "CutThin")
                {
                    isCut = true;
                }
                else if (featureType == "Extrusion" || featureType == "Boss" || featureType == "BossThin" || featureType == "ExtruThin")
                {
                    isCut = false;
                }
                else if (ed2 != null)
                {
                    bool isBoss = true;
                    try { isBoss = ed2.IsBossFeature(); }
                    catch { isBoss = false; }
                    isCut = !isBoss;
                }
                else
                {
                    isCut = featureType == "ICE";
                }
                ej["operation"] = isCut ? "cut" : "boss";
                int normalSign = ProfileSketchNormalSign(feat);
                bool rev = ed.ReverseDirection;
                if (isCut) rev = !rev;
                bool irRev = rev;
                if (normalSign < 0) rev = !rev;
                // Canonical direction normal: sketch local +Z mapped to model space, oriented to the
                // canonical datum +axis for axis-aligned planes (Front +Z, Top +Y, Right +X).
                // reversed=false means extrude along that canonical normal (never omit for bosses);
                // reversed=true means opposite. For cuts, raw SW ReverseDirection is inverted above
                // so `rev` denotes the material-removal direction along the same canonical normal.
                // `ir_reversed` skips the canonical normal-sign flip so callers replaying directly
                // into a sketch_normal-based IR node (e.g. negative-offset plane with flip_side_to_cut)
                // can pass the replayable value without guessing.
                ej["reversed"] = rev;
                ej["ir_reversed"] = irRev;
                ej["sketch_normal_sign"] = normalSign;
                ej["reverse_native"] = ed.ReverseDirection;
                try
                {
                    ISketch skParent = null;
                    var parentsW = feat.GetParents() as object[];
                    if (parentsW != null)
                        foreach (var po in parentsW)
                            if (po is IFeature pf && pf.GetTypeName2() == "ProfileFeature")
                            { skParent = pf.GetSpecificFeature2() as ISketch; if (skParent != null) break; }
                    if (skParent == null)
                    {
                        var sfW = feat.GetFirstSubFeature() as IFeature;
                        int sgW = 0;
                        while (sfW != null && sgW++ < 20)
                        {
                            if (sfW.GetTypeName2() == "ProfileFeature")
                            { skParent = sfW.GetSpecificFeature2() as ISketch; if (skParent != null) break; }
                            sfW = sfW.GetNextSubFeature() as IFeature;
                        }
                    }
                    if (skParent != null)
                    {
                        var sp = ReadSketchPlane(skParent);
                        double[] nVec = null;
                        string pref = sp?.Value<string>("ref");
                        if (pref == "Front Plane") nVec = new[] { 0.0, 0.0, 1.0 };
                        else if (pref == "Top Plane") nVec = new[] { 0.0, 1.0, 0.0 };
                        else if (pref == "Right Plane") nVec = new[] { 1.0, 0.0, 0.0 };
                        else if (sp?["normal"] is JArray na && na.Count >= 3)
                            nVec = new[] { na[0].Value<double>(), na[1].Value<double>(), na[2].Value<double>() };
                        if (nVec != null)
                        {
                            double sgn = rev ? -1.0 : 1.0;
                            ej["world_direction"] = new JArray { R6(nVec[0] * sgn), R6(nVec[1] * sgn), R6(nVec[2] * sgn) };
                        }
                    }
                }
                catch { }
                if (ed2 != null && ed2.IsThinFeature())
                {
                    int thinType = ed2.ThinWallType;
                    AddThinParameters(ej, thinType, ed2.GetWallThickness(true),
                        thinType == (int)swThinWallType_e.swThinWallTwoDirection ? ed2.GetWallThickness(false) : 0.0);
                }
                if (ed2 != null)
                {
                    try
                    {
                        if (!isCut)
                        {
                            ej["is_merge"] = ed2.Merge;
                            if (!ed2.Merge) ej["merge_result"] = false;
                        }
                    }
                    catch { }
                    bool flipSide = false;
                    try { if (isCut && ed2.FlipSideToCut) { ej["flip_side_to_cut"] = true; flipSide = true; } } catch { }
                    try
                    {
                        if (ed2.GetDraftWhileExtruding(true))
                        {
                            ej["draft_angle"] = R6(ed2.GetDraftAngle(true));
                            // Mirror FeatureCut4 inversion so readback obeys RFC-004 §3.1 contour-taper convention.
                            ej["draft_outward"] = flipSide ? !ed2.GetDraftOutward(true) : ed2.GetDraftOutward(true);
                        }
                    }
                    catch { }
                    try
                    {
                        if (ed2.BothDirections)
                        {
                            int end2 = ed2.GetEndCondition(false);
                            ej["end2"] = EndConditionName(end2);
                            ej["end2_native"] = new JObject { ["code"] = end2, ["name"] = EndConditionNativeName(end2) };
                            // FeatureCut4 encodes through_all_both as two independent ThroughAll ends.
                            if (endc == (int)swEndConditions_e.swEndCondThroughAll && end2 == endc)
                                ej["end"] = "through_all_both";
                            if (end2 == (int)swEndConditions_e.swEndCondBlind)
                            {
                                double d2 = ed2.GetDepth(false);
                                if (d2 > 0) ej["depth2"] = R6(d2);
                            }
                        }
                    }
                    catch { }
                }
                return ej;
            }
            catch { return null; }
        }

        // Solid and thin revolves share normalized operation/angle fields. revolve_type and the
        // raw reverse flag make unsupported two-direction/mid-plane/reversed sources fail closed
        // in the deterministic mapper instead of silently rebuilding different geometry.
        // The axis remains sketch geometry rather than a guessed model-space vector; angle is radians.
        // v0.9.16: Also read actual IRevolveFeatureData2.Axis / GetAxisType() so sketches with multiple
        // construction lines resolve deterministically without guessing.
        private JObject ReadRevolve(IFeature feat) => ReadRevolve(feat, null);

        private JObject ReadRevolve(IFeature feat, IModelDoc2 modelDoc)
        {
            try
            {
                var rd = feat.GetDefinition() as IRevolveFeatureData2;
                if (rd == null) return null;
                var rj = new JObject();
                rj["operation"] = rd.IsBossFeature() ? "boss" : "cut";
                double rawRevAng = rd.GetRevolutionAngle(true);
                rj["angle"] = Math.Abs(rawRevAng - Math.PI * 2.0) < 1e-5
                    ? Math.PI * 2.0
                    : Math.Round(rawRevAng, 12);
                rj["revolve_type"] = RevolveTypeName(rd.Type);
                // Raw IRevolveFeatureData2.ReverseDirection (FeatureRevolve2 ReverseDir): false is the
                // default positive rotation sense about the selected axis with respect to the sketch
                // normal / axis direction; emit explicitly so IR never treats it as unspecified.
                rj["reversed"] = rd.ReverseDirection;
                if (rd.IsThinFeature())
                {
                    int thinType = rd.ThinWallType;
                    AddThinParameters(rj, thinType, rd.GetWallThickness(true),
                        thinType == (int)swThinWallType_e.swThinWallTwoDirection ? rd.GetWallThickness(false) : 0.0);
                }
                try
                {
                    int axType = rd.GetAxisType();
                    rj["axis_type"] = axType;
                    bool accessed = false;
                    try
                    {
                        if (modelDoc != null)
                            accessed = !_skipAccessSelections && rd.AccessSelections(modelDoc, null);
                        object axObj = rd.Axis;
                        if (axObj is ISketchLine skLine)
                        {
                            var p1 = skLine.IGetStartPoint2();
                            var p2 = skLine.IGetEndPoint2();
                            if (p1 != null && p2 != null)
                            {
                                rj["axis"] = new JObject
                                {
                                    ["x1"] = R6(p1.X), ["y1"] = R6(p1.Y),
                                    ["x2"] = R6(p2.X), ["y2"] = R6(p2.Y),
                                };
                            }
                        }
                        else if (axObj is IFeature axFeat && !string.IsNullOrEmpty(axFeat.Name))
                        {
                            rj["axis_ref"] = axFeat.Name;
                        }
                    }
                    finally
                    {
                        if (accessed)
                            try { rd.ReleaseSelectionAccess(); } catch { }
                    }
                }
                catch { }
                return rj;
            }
            catch { return null; }
        }

        private static string RevolveTypeName(int revolveType)
        {
            if (revolveType == (int)swRevolveType_e.swRevolveTypeOneDirection ||
                revolveType == (int)swRevolveType_e.swRevolveTypeOneDirection360Degrees)
                return "one_direction";
            if (revolveType == (int)swRevolveType_e.swRevolveTypeMidPlane ||
                revolveType == (int)swRevolveType_e.swRevolveTypeMidPlane360Degrees)
                return "mid_plane";
            if (revolveType == (int)swRevolveType_e.swRevolveTypeTwoDirection ||
                revolveType == (int)swRevolveType_e.swRevolveTypeTwoDirection360Degrees)
                return "two_direction";
            return "unknown_" + revolveType;
        }

        private static void AddThinParameters(JObject target, int thinType, double thickness1, double thickness2)
        {
            target["thin"] = true;
            target["thin_type"] = ThinWallTypeName(thinType);
            target["thin_thickness"] = R6(thickness1);
            if (thinType == (int)swThinWallType_e.swThinWallTwoDirection)
                target["thin_thickness2"] = R6(thickness2);
        }

        private static string ThinWallTypeName(int thinType)
        {
            if (thinType == (int)swThinWallType_e.swThinWallOneDirection) return "one_direction";
            if (thinType == (int)swThinWallType_e.swThinWallOppDirection) return "opposite_direction";
            if (thinType == (int)swThinWallType_e.swThinWallMidPlane) return "mid_plane";
            if (thinType == (int)swThinWallType_e.swThinWallTwoDirection) return "two_direction";
            return "unknown_" + thinType;
        }

        // swEndConditions_e → short label. The enum constants in the comparisons are compile-time folded to
        // ints, so the swconst assembly is never loaded at runtime (same safe pattern as line ~1012/ADR-018).
        private static string EndConditionName(int e)
        {
            if (e == (int)swEndConditions_e.swEndCondBlind) return "blind";
            if (e == (int)swEndConditions_e.swEndCondThroughAll) return "through_all";
            if (e == (int)swEndConditions_e.swEndCondThroughNext) return "through_next";
            if (e == (int)swEndConditions_e.swEndCondUpToVertex) return "up_to_vertex";
            if (e == (int)swEndConditions_e.swEndCondUpToSurface) return "up_to_surface";
            if (e == (int)swEndConditions_e.swEndCondOffsetFromSurface) return "offset_from_surface";
            if (e == (int)swEndConditions_e.swEndCondUpToBody) return "up_to_body";
            if (e == (int)swEndConditions_e.swEndCondMidPlane) return "mid_plane";
            if (e == (int)swEndConditions_e.swEndCondThroughAllBoth) return "through_all_both";
            if (e == 10) return "up_to_selection";
            return "end_" + e;
        }

        private static string EndConditionNativeName(int e)
        {
            switch (e)
            {
                case 0: return "swEndCondBlind";
                case 1: return "swEndCondThroughAll";
                case 2: return "swEndCondThroughNext";
                case 3: return "swEndCondUpToVertex";
                case 4: return "swEndCondUpToSurface";
                case 5: return "swEndCondOffsetFromSurface";
                case 6: return "swEndCondMidPlane";
                case 7: return "swEndCondUpToBody";
                case 9: return "swEndCondThroughAllBoth";
                case 10: return "swEndCondUpToSelection";
                default: return "swEndCondUnknown_" + e;
            }
        }

        // Sketch plane/face in MODEL space — origin + normal — so a rebuild knows WHICH plane/face a
        // sketch sits on (e.g. Front Plane z=0 vs a part face at z=0.02). Derived from the sketch
        // transform's inverse (sketch→model): translation = origin, mapped Z-axis = normal. Best-effort.
        // Signed principal-axis direction of an extrude's PROFILE-SKETCH normal: +1 along the
        // canonical +axis (+Z Front / +Y Top / +X Right), -1 opposite, 0 unknown (no sketch parent
        // or a non-axis-aligned plane — in which case the caller must not flip anything). The
        // profile sketch is the extrude feature's ProfileFeature parent.
        private static int ProfileSketchNormalSign(IFeature feat)
        {
            try
            {
                object[] parents = feat.GetParents() as object[];
                if (parents == null) return 0;
                foreach (var p in parents)
                {
                    var pf = p as IFeature;
                    if (pf == null || pf.GetTypeName2() != "ProfileFeature") continue;
                    var sk = pf.GetSpecificFeature2() as ISketch;
                    var s2m = sk?.ModelToSketchTransform?.IInverse();
                    double[] d = s2m?.ArrayData as double[];
                    if (d == null || d.Length < 12) return 0;
                    // The sketch→model rotation is column-major: Z/normal is d[6..8].
                    // The diagonal d[2],d[5],d[8] is NOT the normal; on Top Plane it
                    // reports -Y although xdir×ydir is +Y, reversing the rebuilt base.
                    double nx = d[6], ny = d[7], nz = d[8];
                    double ax = Math.Abs(nx), ay = Math.Abs(ny), az = Math.Abs(nz);
                    double dom = (az >= ax && az >= ay) ? nz : (ay >= ax ? ny : nx);
                    if (Math.Abs(dom) < 0.999) return 0;  // angled plane — don't guess
                    return dom >= 0 ? 1 : -1;
                }
            }
            catch { }
            return 0;
        }

        private JObject ReadSketchPlane(ISketch sketch)
        {
            try
            {
                var m2s = sketch.ModelToSketchTransform;
                if (m2s == null) return null;
                var s2m = m2s.IInverse();
                if (s2m == null) return null;
                double[] d = s2m.ArrayData as double[];
                if (d == null || d.Length < 12) return null;
                double ox = d[9], oy = d[10], oz = d[11];
                double xx = d[0], xy = d[1], xz = d[2];
                double yx = d[3], yy = d[4], yz = d[5];
                double nx = d[6], ny = d[7], nz = d[8];
                bool frameRepaired = false;
                double xLen = Math.Sqrt(xx * xx + xy * xy + xz * xz);
                double yLen = Math.Sqrt(yx * yx + yy * yy + yz * yz);
                double zLen = Math.Sqrt(nx * nx + ny * ny + nz * nz);
                double xyDot = (xLen > 1e-9 && yLen > 1e-9) ? (xx * yx + xy * yy + xz * yz) / (xLen * yLen) : 1.0;
                if (xLen < 0.9 || yLen < 0.9 || Math.Abs(xyDot) >= 0.05)
                {
                    frameRepaired = true;
                    // Recover normal from z-column or sketch reference entity
                    if (zLen >= 0.9) { nx /= zLen; ny /= zLen; nz /= zLen; }
                    else
                    {
                        try
                        {
                            int rt = 0;
                            object refEnt = sketch.GetReferenceEntity(ref rt);
                            if (refEnt is IRefPlane rp && rp.Transform?.ArrayData is double[] rd && rd.Length >= 12)
                            { nx = rd[6]; ny = rd[7]; nz = rd[8]; }
                            else if (refEnt is IFace2 rf && rf.Normal is double[] rn && rn.Length >= 3)
                            { nx = rn[0]; ny = rn[1]; nz = rn[2]; }
                        }
                        catch { }
                        double nzL = Math.Sqrt(nx * nx + ny * ny + nz * nz);
                        if (nzL > 1e-9) { nx /= nzL; ny /= nzL; nz /= nzL; }
                        else { nx = 0.0; ny = 0.0; nz = 1.0; }
                    }
                    // Gram-Schmidt orthonormal right-handed basis
                    if (xLen > 1e-9) { xx /= xLen; xy /= xLen; xz /= xLen; }
                    else
                    {
                        if (Math.Abs(nx) < 0.9) { xx = 1.0; xy = 0.0; xz = 0.0; }
                        else { xx = 0.0; xy = 1.0; xz = 0.0; }
                    }
                    double proj = xx * nx + xy * ny + xz * nz;
                    xx -= proj * nx; xy -= proj * ny; xz -= proj * nz;
                    double rxL = Math.Sqrt(xx * xx + xy * xy + xz * xz);
                    if (rxL > 1e-9) { xx /= rxL; xy /= rxL; xz /= rxL; }
                    yx = ny * xz - nz * xy;
                    yy = nz * xx - nx * xz;
                    yz = nx * xy - ny * xx;
                }
                var pj = new JObject();
                pj["frame"] = new JObject
                {
                    ["origin"] = new JArray { R6(ox), R6(oy), R6(oz) },
                    ["xdir"] = new JArray { R6(xx), R6(xy), R6(xz) },
                    ["ydir"] = new JArray { R6(yx), R6(yy), R6(yz) },
                };
                if (frameRepaired) pj["frame_repaired"] = true;
                string axisName = PrincipalAxisStrict(nx, ny, nz);
                string refName = DefaultPlaneForAxis(axisName);
                if (refName != null)
                {
                    // Canonical English default-plane name, computed from the NORMAL — never read from the
                    // localized plane name, so it's correct on any SW localization (create_sketch maps
                    // the English name language-independently via SelectPlaneFlexible, ADR-007). offset =
                    // signed perpendicular distance from the global origin: 0 ⇒ the default plane itself;
                    // ≠0 ⇒ a parallel surface at that height (sketch on the face there, or an offset plane).
                    pj["ref"] = refName;
                    // Offset along the CANONICAL +axis (X/Y/Z), NOT the legacy nx/ny/nz pseudo-normal:
                    // that vector is (xdir.z, ydir.z, normal.z) — fine for the ABS-based axis classification
                    // above, but its SIGN flips with the sketch's in-plane orientation. Live-caught on
                    // level-2-2's Sketch2 (+y face, ydir (0,0,-1)): legacy read offset -0.052444, and the
                    // rebuild resolved the face on the OPPOSITE side — a silently mirrored hole that the
                    // topology/volume verified-criteria cannot catch. The consumers (resolve_face_on_plane,
                    // InsertRefPlane lowering) interpret offset as the coordinate along the datum's +normal.
                    double off = R6(axisName == "X" ? ox : axisName == "Y" ? oy : oz);
                    if (Math.Abs(off) > 1e-9) pj["offset"] = off;
                }
                else
                {
                    // Non-axis-aligned (angled face or tilted RefPlane) — fall back to raw origin + normal.
                    pj["origin"] = new JArray { R6(ox), R6(oy), R6(oz) };
                    pj["normal"] = new JArray { R6(nx), R6(ny), R6(nz) };
                }
                // v0.26.1: Distinguish tilted RefPlane (swSelDATUMPLANES=4) vs planar solid face (swSelFACES=2)
                // so thin_ir_mapper emits ref.plane (CreatePlaneFixed2) for RefPlane instead of ref.face.
                try
                {
                    int refEntType = 0;
                    object refEntObj = sketch.GetReferenceEntity(ref refEntType);
                    if (refEntType == 4)
                    {
                        pj["support_kind"] = "ref_plane";
                        if (refEntObj is IFeature refFeat && !string.IsNullOrEmpty(refFeat.Name))
                            pj["support_name"] = refFeat.Name;
                    }
                    else if (refEntType == 2)
                    {
                        pj["support_kind"] = "face";
                        if (refEntObj is IFace2 rf)
                        {
                            try
                            {
                                double[] box = rf.GetBox() as double[];
                                if (box != null && box.Length >= 6)
                                {
                                    double cx = 0.5 * (box[0] + box[3]);
                                    double cy = 0.5 * (box[1] + box[4]);
                                    double cz = 0.5 * (box[2] + box[5]);
                                    double[] cp = rf.GetClosestPointOn(cx, cy, cz) as double[];
                                    if (cp != null && cp.Length >= 3
                                        && !double.IsNaN(cp[0]) && !double.IsInfinity(cp[0])
                                        && !double.IsNaN(cp[1]) && !double.IsInfinity(cp[1])
                                        && !double.IsNaN(cp[2]) && !double.IsInfinity(cp[2]))
                                    {
                                        pj["face_anchor"] = new JArray { R6(cp[0]), R6(cp[1]), R6(cp[2]) };
                                    }
                                }
                            }
                            catch { }
                        }
                    }
                }
                catch { }
                return pj;
            }
            catch { return null; }
        }

        // Strict principal-axis classification for sketch plane support: only true cardinal planes
        // within ~0.006 deg snap to Front/Top/Right Plane so slightly tilted walls (e.g. 0.3 deg) keep
        // their explicit tilted frame/face support.
        private static string PrincipalAxisStrict(double x, double y, double z)
        {
            double ax = Math.Abs(x), ay = Math.Abs(y), az = Math.Abs(z);
            const double near1 = 0.999999, near0 = 1e-4;
            if (az >= near1 && ax <= near0 && ay <= near0) return "Z";
            if (ay >= near1 && ax <= near0 && az <= near0) return "Y";
            if (ax >= near1 && ay <= near0 && az <= near0) return "X";
            return null;
        }

        // Map an (approximately) axis-aligned unit vector to its principal axis "X"/"Y"/"Z", else null.
        private static string PrincipalAxis(double x, double y, double z)
        {
            double ax = Math.Abs(x), ay = Math.Abs(y), az = Math.Abs(z);
            const double near1 = 0.999, near0 = 0.01;
            if (az >= near1 && ax <= near0 && ay <= near0) return "Z";
            if (ay >= near1 && ax <= near0 && az <= near0) return "Y";
            if (ax >= near1 && ay <= near0 && az <= near0) return "X";
            return null;
        }

        // Canonical English default plane whose normal is the given axis (standard SW part template:
        // Front=Z, Top=Y, Right=X — confirmed live).
        private static string DefaultPlaneForAxis(string axis)
        {
            switch (axis)
            {
                case "Z": return "Front Plane";
                case "Y": return "Top Plane";
                case "X": return "Right Plane";
                default: return null;
            }
        }

        // Generic numeric-parameter recovery: every feature's driving dimensions (extrude depth,
        // fillet radius, hole diameter, revolve angle, ...) without per-type casting. SI units
        // (meters for length, radians for angle).
        private JArray ReadDisplayDimensions(IFeature feat, HashSet<string> seenDims)
        {
            var arr = new JArray();
            object dispObj = feat.GetFirstDisplayDimension();
            int guard = 0;
            while (dispObj != null && guard++ < 500)
            {
                var disp = dispObj as IDisplayDimension;
                if (disp != null)
                {
                    var dim = disp.GetDimension2(0) as IDimension;
                    if (dim != null)
                    {
                        string fullName = dim.FullName;
                        // First feature to report a dimension owns it; skip the repeat that shows up on
                        // a later feature (a sketch's dim re-appears on the extrude that consumes it).
                        if (seenDims == null || seenDims.Add(fullName))
                        {
                            var dj = new JObject();
                            dj["name"] = fullName;
                            double val = dim.Value;
                            try
                            {
                                // 1 = swThisConfiguration. Literal, not the swconst enum: using a swconst
                                // type at runtime forces loading SolidWorks.Interop.swconst (not deployed),
                                // which fails — the codebase relies on enum constants being inlined instead.
                                var sv = dim.GetSystemValue3(1, null) as double[];
                                if (sv != null && sv.Length > 0) val = sv[0];
                            }
                            catch { }
                            dj["value_si"] = R6(val);
                            arr.Add(dj);
                        }
                    }
                }
                dispObj = feat.GetNextDisplayDimension(dispObj);
            }
            return arr;
        }

        // full=false (recipe/summary): counts (zero buckets dropped) + an inline {cx,cy,r} when the
        //   profile is a single full circle (the common bore/boss case — fully defined, lossless, tiny).
        //   No per-segment coordinate dump.
        // full=true (the 'sketch' detail mode): every segment's geometry (rounded), for an exact rebuild.
        private JObject ReadSketch(ISketch sketch, bool full)
        {
            return ReadSketch(sketch, full, null);
        }

        private JObject ReadSketch(ISketch sketch, bool full, List<ISketchSegment> outEmittedSegments)
        {
            var sj = new JObject();
            bool is3d = false;
            try { is3d = sketch.Is3D(); } catch { }
            if (is3d) sj["is_3d"] = true;

            var segArr = new JArray();
            int lines = 0, arcs = 0, splines = 0, ellipses = 0, points = 0, other = 0, construction = 0;
            int realCount = 0; JObject lastReal = null;

            object[] segs = sketch.GetSketchSegments() as object[];
            if (segs != null)
            {
                foreach (var s in segs)
                {
                    var seg = s as ISketchSegment;
                    if (seg == null) continue;
                    var ej = ReadSegment(seg, is3d);
                    if (ej == null) continue;
                    if (ej.Value<bool?>("construction") == true) construction++;
                    else { realCount++; lastReal = ej; }
                    switch (ej.Value<string>("kind"))
                    {
                        case "line": lines++; break;
                        case "arc/circle": arcs++; break;
                        case "spline": splines++; break;
                        case "ellipse": ellipses++; break;
                        default: other++; break;
                    }
                    if (full)
                    {
                        ej["index"] = segArr.Count;
                        ej["eid"] = $"e{segArr.Count + 1}";
                        segArr.Add(ej);
                        outEmittedSegments?.Add(seg);
                    }
                }
            }
            else
            {
                // Point-only profile sketches (e.g., loft convergence point Sketch69) have 0 segments.
                object[] pts = sketch.GetSketchPoints2() as object[];
                if (pts != null)
                {
                    foreach (var o in pts)
                    {
                        var sp = o as ISketchPoint;
                        if (sp == null) continue;
                        points++;
                        if (full)
                        {
                            var pj = new JObject { ["kind"] = "point", ["x"] = R6(sp.X), ["y"] = R6(sp.Y) };
                            if (is3d) pj["z"] = R6(sp.Z);
                            segArr.Add(pj);
                        }
                    }
                }
            }

            // Compact counts — omit the zero buckets that bloated the old payload.
            var counts = new JObject();
            if (lines > 0) counts["line"] = lines;
            if (arcs > 0) counts["arc_circle"] = arcs;
            if (splines > 0) counts["spline"] = splines;
            if (ellipses > 0) counts["ellipse"] = ellipses;
            if (points > 0) counts["point"] = points;
            if (other > 0) counts["other"] = other;
            if (construction > 0) counts["construction"] = construction;
            sj["counts"] = counts;

            if (full)
            {
                sj["segments"] = segArr;
                try { sj["region_count"] = sketch.GetSketchRegionCount(); } catch { }
            }
            else if (realCount == 1 && lastReal != null
                     && lastReal.Value<string>("kind") == "arc/circle"
                     && lastReal["radius"] != null && lastReal["x1"] == null)
            {
                // Single full circle (ReadSegment drops start/end for a full circle, so x1 is absent):
                // center + radius fully define it — emit inline, no detail-mode round-trip needed.
                sj["circle"] = new JObject
                {
                    ["cx"] = lastReal["cx"],
                    ["cy"] = lastReal["cy"],
                    ["r"] = lastReal["radius"]
                };
            }
            return sj;
        }

        private static string SketchIdKey(object idObj)
        {
            try
            {
                if (idObj is int[] ia && ia.Length >= 2) return $"{ia[0]}:{ia[1]}";
                if (idObj is Array arr && arr.Length >= 2) return $"{arr.GetValue(0)}:{arr.GetValue(1)}";
            }
            catch { }
            return null;
        }

        // Phase 8 Step 8.2: Extract exact 2D sketch geometric relations & driving dimensions mapped to
        // stable 1-based segment eids (e1..eN) aligned with `outEmittedSegments`. External / unsupported
        // anchors (e.g. Convert Entities IEdge/IFace2 or Virtual Sharp ATINTERSECT) are never approximated;
        // they are counted explicitly in `dropped_external_relations` / `dropped_unsupported_anchors`.
        private void ExtractSketchDesignIntent(
            IFeature sketchFeat,
            ISketch theSketch,
            List<ISketchSegment> emittedSegments,
            bool isFullyDefined,
            JObject sObj)
        {
            var segIdToIdx = new Dictionary<string, int>(StringComparer.Ordinal);
            var segKinds = new List<string>(emittedSegments.Count);
            var ptIdToRefs = new Dictionary<string, List<Tuple<int, string>>>(StringComparer.Ordinal);
            var ptCoords = new List<Tuple<int, string, double, double>>();
            var segGeoms = new List<double[]>(emittedSegments.Count); // [x1,y1,x2,y2,cx,cy,r]

            Action<ISketchPoint, int, string> registerPt = (pt, sidx, role) =>
            {
                if (pt == null) return;
                string pk = null;
                try { pk = SketchIdKey(pt.GetID()); } catch { }
                if (!string.IsNullOrEmpty(pk))
                {
                    if (!ptIdToRefs.TryGetValue(pk, out var list))
                    {
                        list = new List<Tuple<int, string>>();
                        ptIdToRefs[pk] = list;
                    }
                    list.Add(Tuple.Create(sidx, role));
                }
                try { ptCoords.Add(Tuple.Create(sidx, role, pt.X, pt.Y)); } catch { }
            };

            for (int i = 0; i < emittedSegments.Count; i++)
            {
                var seg = emittedSegments[i];
                try
                {
                    string sk = SketchIdKey(seg.GetID());
                    if (!string.IsNullOrEmpty(sk)) segIdToIdx[sk] = i;
                }
                catch { }
                int st = -1;
                try { st = seg.GetType(); } catch { }
                double[] g = new double[7];
                if (st == 0 && seg is ISketchLine ln)
                {
                    segKinds.Add("line");
                    var a = ln.IGetStartPoint2();
                    var b = ln.IGetEndPoint2();
                    registerPt(a, i, "start");
                    registerPt(b, i, "end");
                    if (a != null) { g[0] = a.X; g[1] = a.Y; }
                    if (b != null) { g[2] = b.X; g[3] = b.Y; }
                }
                else if (st == 1 && seg is ISketchArc ar)
                {
                    var cp = ar.IGetCenterPoint2();
                    var sp = ar.IGetStartPoint2();
                    var ep = ar.IGetEndPoint2();
                    bool fullCircle = sp != null && ep != null
                        && Math.Abs(sp.X - ep.X) < 1e-9 && Math.Abs(sp.Y - ep.Y) < 1e-9;
                    segKinds.Add(fullCircle ? "circle" : "arc");
                    registerPt(cp, i, "center");
                    if (!fullCircle)
                    {
                        registerPt(sp, i, "start");
                        registerPt(ep, i, "end");
                    }
                    if (cp != null) { g[4] = cp.X; g[5] = cp.Y; }
                    if (sp != null) { g[0] = sp.X; g[1] = sp.Y; }
                    if (ep != null) { g[2] = ep.X; g[3] = ep.Y; }
                    try { g[6] = ar.GetRadius(); } catch { }
                }
                else
                {
                    segKinds.Add(st == 2 ? "ellipse" : (st == 3 ? "spline" : "other"));
                }
                segGeoms.Add(g);
            }

            Func<object, int, bool, Tuple<JObject, bool, double, double>> resolveEnt = (rawObj, entType, preferCenter) =>
            {
                object obj = rawObj is System.Runtime.InteropServices.DispatchWrapper dw ? dw.WrappedObject : rawObj;
                if (obj == null) return Tuple.Create<JObject, bool, double, double>(null, false, 0.0, 0.0);

                // External 3D topology entities -> strictly external
                if (obj is IEdge || obj is IFace2 || obj is IVertex || obj is IRefPlane || obj is IRefAxis || obj is IRefPoint)
                    return Tuple.Create<JObject, bool, double, double>(null, true, 0.0, 0.0);

                if (obj is ISketchSegment segObj)
                {
                    string sk = null;
                    try { sk = SketchIdKey(segObj.GetID()); } catch { }
                    if (!string.IsNullOrEmpty(sk) && segIdToIdx.TryGetValue(sk, out int idx))
                    {
                        var gg = segGeoms[idx];
                        double mx = segKinds[idx] == "line" ? 0.5 * (gg[0] + gg[2]) : gg[4];
                        double my = segKinds[idx] == "line" ? 0.5 * (gg[1] + gg[3]) : gg[5];
                        return Tuple.Create(new JObject { ["eid"] = $"e{idx + 1}", ["point"] = "whole" }, false, mx, my);
                    }
                    for (int ri = 0; ri < emittedSegments.Count; ri++)
                    {
                        if (ReferenceEquals(emittedSegments[ri], segObj))
                        {
                            var gg = segGeoms[ri];
                            double mx = segKinds[ri] == "line" ? 0.5 * (gg[0] + gg[2]) : gg[4];
                            double my = segKinds[ri] == "line" ? 0.5 * (gg[1] + gg[3]) : gg[5];
                            return Tuple.Create(new JObject { ["eid"] = $"e{ri + 1}", ["point"] = "whole" }, false, mx, my);
                        }
                    }
                    return Tuple.Create<JObject, bool, double, double>(null, true, 0.0, 0.0);
                }

                if (obj is ISketchPoint ptObj)
                {
                    string pk = null;
                    try { pk = SketchIdKey(ptObj.GetID()); } catch { }
                    double px = 0.0, py = 0.0;
                    try { px = ptObj.X; py = ptObj.Y; } catch { }
                    if (!string.IsNullOrEmpty(pk) && ptIdToRefs.TryGetValue(pk, out var hits) && hits.Count > 0)
                    {
                        Tuple<int, string> chosen = hits[0];
                        if (preferCenter)
                        {
                            foreach (var h in hits)
                                if (h.Item2 == "center") { chosen = h; break; }
                        }
                        return Tuple.Create(
                            new JObject { ["eid"] = $"e{chosen.Item1 + 1}", ["point"] = chosen.Item2 },
                            false, px, py);
                    }
                    // Check if point belongs to the sketch origin (not owned by any segment)
                    if (Math.Abs(px) < 1e-9 && Math.Abs(py) < 1e-9)
                    {
                        return Tuple.Create(new JObject { ["eid"] = "@origin", ["point"] = "center" }, false, 0.0, 0.0);
                    }
                    // Nearest endpoint/center fallback within strict 1e-7 m ONLY if point lies on a segment of THIS sketch
                    double bestD = 1e-7;
                    Tuple<int, string> bestH = null;
                    foreach (var pc in ptCoords)
                    {
                        double d = Math.Sqrt((pc.Item3 - px) * (pc.Item3 - px) + (pc.Item4 - py) * (pc.Item4 - py));
                        if (d < bestD || (bestH != null && preferCenter && pc.Item2 == "center" && d < 1e-7))
                        {
                            bestD = d;
                            bestH = Tuple.Create(pc.Item1, pc.Item2);
                        }
                    }
                    if (bestH != null)
                        return Tuple.Create(new JObject { ["eid"] = $"e{bestH.Item1 + 1}", ["point"] = bestH.Item2 }, false, px, py);
                    return Tuple.Create<JObject, bool, double, double>(null, true, px, py);
                }

                // Sub-sketch or unknown external entity
                return Tuple.Create<JObject, bool, double, double>(null, true, 0.0, 0.0);
            };

            Func<JObject, string> refKindOf = (r) =>
            {
                string eid = r.Value<string>("eid") ?? "";
                if (eid == "@origin") return "origin";
                if (eid.StartsWith("e") && int.TryParse(eid.Substring(1), out int e1) && e1 >= 1 && e1 <= segKinds.Count)
                    return segKinds[e1 - 1];
                return "unknown";
            };

            // 1) Traverse geometric relations
            var relationsOut = new JArray();
            int sourceGeomConstraints = 0;
            int droppedExternal = 0;
            int droppedUnsupportedAnchors = 0;
            var dimRelationCodes = new HashSet<int> { 1, 2, 3, 15, 41, 43, 44, 84 };
            var externalRelationCodes = new HashSet<int> { 16, 32, 40, 56, 63 };

            object[] rels = null;
            try { rels = theSketch.RelationManager?.GetRelations(0) as object[]; } catch { }
            if (rels != null)
            {
                foreach (var ro in rels)
                {
                    var rel = ro as ISketchRelation;
                    if (rel == null) continue;
                    bool suppressed = false;
                    try { suppressed = rel.Suppressed; } catch { }
                    if (suppressed) continue;

                    int rt = 0;
                    try { rt = rel.GetRelationType(); } catch { continue; }
                    if (dimRelationCodes.Contains(rt)) continue;
                    sourceGeomConstraints++;

                    if (externalRelationCodes.Contains(rt))
                    {
                        droppedExternal++;
                        continue;
                    }
                    if (rt == 13) // swConstraintType_ATINTERSECT (Virtual Sharp)
                    {
                        droppedExternal++;
                        droppedUnsupportedAnchors++;
                        continue;
                    }

                    string cname = null;
                    switch (rt)
                    {
                        case 4: case 25: cname = "horizontal"; break;
                        case 5: case 26: cname = "vertical"; break;
                        case 6: cname = "tangent"; break;
                        case 7: cname = "parallel"; break;
                        case 8: cname = "perpendicular"; break;
                        case 9: case 42: cname = "coincident"; break;
                        case 10: case 28: cname = "concentric"; break;
                        case 11: cname = "symmetric"; break;
                        case 12: cname = "midpoint"; break;
                        case 14: cname = "equal"; break;
                        case 17: cname = "fix"; break;
                        case 27: cname = "collinear"; break;
                        default:
                            droppedExternal++;
                            droppedUnsupportedAnchors++;
                            continue;
                    }

                    object[] ents = null;
                    int[] entTypes = null;
                    try { ents = rel.GetEntities() as object[]; } catch { }
                    try { entTypes = rel.GetEntitiesType() as int[]; } catch { }
                    if (ents == null || ents.Length == 0)
                    {
                        droppedExternal++;
                        droppedUnsupportedAnchors++;
                        continue;
                    }

                    var resolvedRefs = new List<JObject>();
                    bool bad = false;
                    bool isExt = false;
                    for (int ei = 0; ei < ents.Length; ei++)
                    {
                        int et = (entTypes != null && ei < entTypes.Length) ? entTypes[ei] : 0;
                        object eoRaw = ents[ei] is System.Runtime.InteropServices.DispatchWrapper dwE ? dwE.WrappedObject : ents[ei];
                        // Special case: two merged points in a coincident relation sharing the same GetID
                        if (cname == "coincident" && eoRaw is ISketchPoint ptShared && ents.Length == 2)
                        {
                            string pks = null;
                            try { pks = SketchIdKey(ptShared.GetID()); } catch { }
                            if (!string.IsNullOrEmpty(pks) && ptIdToRefs.TryGetValue(pks, out var shHits) && shHits.Count >= 2 && resolvedRefs.Count == 1)
                            {
                                string prevEid = resolvedRefs[0].Value<string>("eid");
                                string prevPt = resolvedRefs[0].Value<string>("point");
                                foreach (var h in shHits)
                                {
                                    string he = $"e{h.Item1 + 1}";
                                    if (he != prevEid || h.Item2 != prevPt)
                                    {
                                        resolvedRefs.Add(new JObject { ["eid"] = he, ["point"] = h.Item2 });
                                        break;
                                    }
                                }
                                if (resolvedRefs.Count == 2) continue;
                            }
                        }
                        bool prefCtr = (cname == "concentric");
                        var rr = resolveEnt(eoRaw, et, prefCtr);
                        if (rr.Item1 == null)
                        {
                            bad = true;
                            if (rr.Item2) isExt = true;
                            break;
                        }
                        resolvedRefs.Add(rr.Item1);
                    }
                    if (bad)
                    {
                        droppedExternal++;
                        if (!isExt) droppedUnsupportedAnchors++;
                        continue;
                    }

                    // Expand single-point coincident relation on merged vertex (common SW representation)
                    if (cname == "coincident" && resolvedRefs.Count == 1)
                    {
                        object e0 = ents[0] is System.Runtime.InteropServices.DispatchWrapper dw0 ? dw0.WrappedObject : ents[0];
                        if (e0 is ISketchPoint p0)
                        {
                            string pk0 = null;
                            try { pk0 = SketchIdKey(p0.GetID()); } catch { }
                            if (!string.IsNullOrEmpty(pk0) && ptIdToRefs.TryGetValue(pk0, out var mHits) && mHits.Count >= 2)
                            {
                                resolvedRefs.Clear();
                                resolvedRefs.Add(new JObject { ["eid"] = $"e{mHits[0].Item1 + 1}", ["point"] = mHits[0].Item2 });
                                resolvedRefs.Add(new JObject { ["eid"] = $"e{mHits[1].Item1 + 1}", ["point"] = mHits[1].Item2 });
                            }
                            else if (Math.Abs(p0.X) < 1e-9 && Math.Abs(p0.Y) < 1e-9)
                            {
                                resolvedRefs.Add(new JObject { ["eid"] = "@origin", ["point"] = "center" });
                            }
                            else
                            {
                                droppedExternal++;
                                droppedUnsupportedAnchors++;
                                continue;
                            }
                        }
                    }

                    // Disambiguate point_on vs coincident, equal_length vs equal_radius, and reorder symmetric/midpoint
                    if (cname == "coincident" && resolvedRefs.Count == 2)
                    {
                        bool p0w = resolvedRefs[0].Value<string>("point") == "whole";
                        bool p1w = resolvedRefs[1].Value<string>("point") == "whole";
                        if (p0w != p1w)
                        {
                            cname = "point_on";
                            if (p0w) { var tmp = resolvedRefs[0]; resolvedRefs[0] = resolvedRefs[1]; resolvedRefs[1] = tmp; }
                        }
                    }
                    else if (cname == "equal" && resolvedRefs.Count >= 2)
                    {
                        bool allLines = true, allArcs = true;
                        foreach (var r in resolvedRefs)
                        {
                            string rk = refKindOf(r);
                            if (rk != "line") allLines = false;
                            if (rk != "arc" && rk != "circle") allArcs = false;
                        }
                        if (allLines) cname = "equal_length";
                        else if (allArcs) cname = "equal_radius";
                    }
                    else if (cname == "symmetric" && resolvedRefs.Count == 3)
                    {
                        // Put the symmetry axis line (`whole` line) at index 2
                        int axIdx = -1;
                        for (int ri = 0; ri < 3; ri++)
                            if (resolvedRefs[ri].Value<string>("point") == "whole" && refKindOf(resolvedRefs[ri]) == "line")
                                axIdx = ri;
                        if (axIdx >= 0 && axIdx != 2)
                        {
                            var axRef = resolvedRefs[axIdx];
                            resolvedRefs.RemoveAt(axIdx);
                            resolvedRefs.Add(axRef);
                        }
                    }
                    else if (cname == "midpoint" && resolvedRefs.Count == 2)
                    {
                        if (resolvedRefs[0].Value<string>("point") == "whole" && resolvedRefs[1].Value<string>("point") != "whole")
                        {
                            var tmp = resolvedRefs[0]; resolvedRefs[0] = resolvedRefs[1]; resolvedRefs[1] = tmp;
                        }
                    }

                    var refsArr = new JArray();
                    foreach (var r in resolvedRefs) refsArr.Add(r);
                    relationsOut.Add(new JObject
                    {
                        ["type"] = cname,
                        ["refs"] = refsArr,
                        ["sw_type"] = rt,
                    });
                }
            }

            // 2) Traverse driving display dimensions
            var drivingDimsOut = new JArray();
            int sourceDrivingDims = 0;
            IMathTransform m2s = null;
            IMathUtility mu = null;
            try { m2s = theSketch.ModelToSketchTransform; mu = _solidWorks?.IGetMathUtility(); } catch { }

            var ddCur = sketchFeat.GetFirstDisplayDimension() as IDisplayDimension;
            int dg = 0;
            while (ddCur != null && dg++ < 500)
            {
                try
                {
                    bool isRef = false;
                    try { isRef = ddCur.IsReferenceDim(); } catch { }
                    var swd = ddCur.GetDimension2(0) as SolidWorks.Interop.sldworks.IDimension;
                    if (swd != null)
                    {
                        int dState = 2;
                        try { dState = swd.DrivenState; } catch { }
                        double val = 0.0;
                        try { val = swd.SystemValue; } catch { }
                        if (!isRef && dState != 1 && val > 0.0 && !double.IsNaN(val) && !double.IsInfinity(val))
                        {
                            sourceDrivingDims++;
                            int swDType = 0;
                            try { swDType = ddCur.Type2; } catch { }
                            var ann = ddCur.GetAnnotation() as IAnnotation;
                            object[] attEnts = null;
                            int[] attTypes = null;
                            try { attEnts = ann?.GetAttachedEntities3() as object[]; } catch { }
                            if (attEnts == null) { try { attEnts = ann?.GetAttachedEntities() as object[]; } catch { } }
                            try { attTypes = ann?.GetAttachedEntityTypes() as int[]; } catch { }

                            double posX = 0.0, posY = 0.0;
                            bool hasPos = false;
                            try
                            {
                                var pos3 = ann?.GetPosition() as double[];
                                if (pos3 != null && pos3.Length >= 3)
                                {
                                    if (m2s != null && mu != null)
                                    {
                                        var mp = mu.CreatePoint(new double[] { pos3[0], pos3[1], pos3[2] }) as IMathPoint;
                                        var sp2 = mp?.MultiplyTransform(m2s) as IMathPoint;
                                        var pa = sp2?.ArrayData as double[];
                                        if (pa != null && pa.Length >= 2) { posX = pa[0]; posY = pa[1]; hasPos = true; }
                                    }
                                    if (!hasPos) { posX = pos3[0]; posY = pos3[1]; hasPos = true; }
                                }
                            }
                            catch { }

                            if (attEnts == null || attEnts.Length == 0)
                            {
                                droppedExternal++;
                                droppedUnsupportedAnchors++;
                            }
                            else
                            {
                                var dRefs = new List<JObject>();
                                var dPts = new List<Tuple<double, double>>();
                                bool dBad = false, dExt = false;
                                for (int ai = 0; ai < attEnts.Length; ai++)
                                {
                                    int at = (attTypes != null && ai < attTypes.Length) ? attTypes[ai] : 0;
                                    var rr = resolveEnt(attEnts[ai], at, true);
                                    if (rr.Item1 == null)
                                    {
                                        dBad = true;
                                        if (rr.Item2) dExt = true;
                                        break;
                                    }
                                    dRefs.Add(rr.Item1);
                                    dPts.Add(Tuple.Create(rr.Item3, rr.Item4));
                                }
                                if (dBad)
                                {
                                    droppedExternal++;
                                    if (!dExt) droppedUnsupportedAnchors++;
                                }
                                else
                                {
                                    if (dRefs.Count == 2 && (swDType == 2 || swDType == 11 || swDType == 12 || swDType == 14 || swDType == 15))
                                    {
                                        for (int ri = 0; ri < 2; ri++)
                                        {
                                            string rk = refKindOf(dRefs[ri]);
                                            if (dRefs[ri].Value<string>("point") == "whole" && (rk == "circle" || rk == "arc"))
                                                dRefs[ri]["point"] = "center";
                                        }
                                    }

                                    string dTypeOut = null;
                                    string unit = "m";
                                    if (swDType == 5) dTypeOut = "radius";
                                    else if (swDType == 6) dTypeOut = "diameter";
                                    else if (swDType == 3) { dTypeOut = "angle"; unit = "rad"; }
                                    else if (swDType == 11)
                                    {
                                        if (dRefs.Count == 1 && refKindOf(dRefs[0]) == "line" && dRefs[0].Value<string>("point") == "whole")
                                            dTypeOut = "length";
                                        else if (dRefs.Count == 2)
                                        {
                                            bool r0wl = dRefs[0].Value<string>("point") == "whole" && refKindOf(dRefs[0]) == "line";
                                            bool r1wl = dRefs[1].Value<string>("point") == "whole" && refKindOf(dRefs[1]) == "line";
                                            dTypeOut = (r0wl || r1wl) ? "line_distance" : "horizontal_distance";
                                        }
                                    }
                                    else if (swDType == 12)
                                    {
                                        if (dRefs.Count == 1 && refKindOf(dRefs[0]) == "line" && dRefs[0].Value<string>("point") == "whole")
                                            dTypeOut = "length";
                                        else if (dRefs.Count == 2)
                                        {
                                            bool r0wl = dRefs[0].Value<string>("point") == "whole" && refKindOf(dRefs[0]) == "line";
                                            bool r1wl = dRefs[1].Value<string>("point") == "whole" && refKindOf(dRefs[1]) == "line";
                                            dTypeOut = (r0wl || r1wl) ? "line_distance" : "vertical_distance";
                                        }
                                    }
                                    else if (swDType == 2 || swDType == 14 || swDType == 15)
                                    {
                                        if (dRefs.Count == 1)
                                        {
                                            string rk = refKindOf(dRefs[0]);
                                            if (rk == "line" && dRefs[0].Value<string>("point") == "whole")
                                                dTypeOut = "length";
                                            else if (rk == "circle" || rk == "arc")
                                            {
                                                int e1 = int.Parse(dRefs[0].Value<string>("eid").Substring(1)) - 1;
                                                double r = segGeoms[e1][6];
                                                dTypeOut = Math.Abs(val - 2.0 * r) < 1e-4 ? "diameter" : "radius";
                                            }
                                        }
                                        else if (dRefs.Count == 2)
                                        {
                                            bool r0wl = dRefs[0].Value<string>("point") == "whole" && refKindOf(dRefs[0]) == "line";
                                            bool r1wl = dRefs[1].Value<string>("point") == "whole" && refKindOf(dRefs[1]) == "line";
                                            if (r0wl || r1wl)
                                            {
                                                dTypeOut = "line_distance";
                                            }
                                            else
                                            {
                                                double dx = Math.Abs(dPts[0].Item1 - dPts[1].Item1);
                                                double dy = Math.Abs(dPts[0].Item2 - dPts[1].Item2);
                                                if (Math.Abs(val - dx) <= 1e-5 && dy > 1e-5) dTypeOut = "horizontal_distance";
                                                else if (Math.Abs(val - dy) <= 1e-5 && dx > 1e-5) dTypeOut = "vertical_distance";
                                                else dTypeOut = "distance";
                                            }
                                        }
                                    }

                                    if (dTypeOut == null)
                                    {
                                        droppedExternal++;
                                        droppedUnsupportedAnchors++;
                                    }
                                    else
                                    {
                                        var dRefsArr = new JArray();
                                        foreach (var r in dRefs) dRefsArr.Add(r);
                                        var dj = new JObject
                                        {
                                            ["type"] = dTypeOut,
                                            ["value"] = R6(val),
                                            ["unit"] = unit,
                                            ["name"] = swd.FullName ?? "",
                                            ["refs"] = dRefsArr,
                                            ["driving"] = true,
                                        };
                                        if (hasPos) dj["position"] = new JArray { R6(posX), R6(posY) };
                                        drivingDimsOut.Add(dj);
                                    }
                                }
                            }
                        }
                    }
                }
                catch { }
                ddCur = sketchFeat.GetNextDisplayDimension(ddCur) as IDisplayDimension;
            }

            sObj["relations"] = relationsOut;
            sObj["driving_dimensions"] = drivingDimsOut;
            sObj["intent_extraction_summary"] = new JObject
            {
                ["source_is_fully_defined"] = isFullyDefined,
                ["source_constraint_count"] = sourceGeomConstraints,
                ["source_dimension_count"] = sourceDrivingDims,
                ["extracted_constraint_count"] = relationsOut.Count,
                ["extracted_dimension_count"] = drivingDimsOut.Count,
                ["dropped_external_relations"] = droppedExternal,
                ["dropped_unsupported_anchors"] = droppedUnsupportedAnchors,
            };
        }

        // Read ONE sketch segment's geometry into a JObject. Shared by analyze_model (ReadSketch) and
        // the create-tool in-band echo (AddSketchEntity result_geometry) so analyze's output and a
        // create's reported geometry are byte-for-byte the same shape — the round-trip invariant
        // ("analyze ⊆ create") is enforced by construction, not by two parallel readers.
        private JObject ReadSegment(ISketchSegment seg, bool is3d = false)
        {
            if (seg == null) return null;
            var ej = new JObject();
            try
            {
                // Construction flag carries design intent (reference scaffolding). Without it,
                // a rebuild would draw construction lines as real profile edges.
                bool isCon = false;
                try { isCon = seg.ConstructionGeometry; } catch { }
                ej["construction"] = isCon;

                // swSketchSegments_e as plain ints (0=line 1=arc/circle 2=ellipse 3=spline)
                // so the runtime never loads SolidWorks.Interop.swconst as a type.
                int segType = seg.GetType();
                switch (segType)
                {
                    case 0:
                        ej["kind"] = "line";
                        var ln = seg as ISketchLine;
                        var a = ln.IGetStartPoint2();
                        var b = ln.IGetEndPoint2();
                        if (a != null) { ej["x1"] = R6(a.X); ej["y1"] = R6(a.Y); if (is3d) ej["z1"] = R6(a.Z); }
                        if (b != null) { ej["x2"] = R6(b.X); ej["y2"] = R6(b.Y); if (is3d) ej["z2"] = R6(b.Z); }
                        break;
                    case 1:
                        ej["kind"] = "arc/circle";
                        var ar = seg as ISketchArc;
                        var c = ar.IGetCenterPoint2();
                        if (c != null) { ej["cx"] = R6(c.X); ej["cy"] = R6(c.Y); if (is3d) ej["cz"] = R6(c.Z); }
                        ej["radius"] = R6(ar.GetRadius());
                        // Start/end points let a rebuild recreate a PARTIAL arc via
                        // add_sketch_entity(arc/arc_center). For a FULL circle start==end, so they're
                        // redundant (center+radius suffice) — omit them; the absence of x1 marks a full circle.
                        var asp = ar.IGetStartPoint2();
                        var aep = ar.IGetEndPoint2();
                        bool fullCircle = asp != null && aep != null
                            && Math.Abs(asp.X - aep.X) < 1e-9 && Math.Abs(asp.Y - aep.Y) < 1e-9
                            && (!is3d || Math.Abs(asp.Z - aep.Z) < 1e-9);
                        if (!fullCircle)
                        {
                            if (asp != null) { ej["x1"] = R6(asp.X); ej["y1"] = R6(asp.Y); if (is3d) ej["z1"] = R6(asp.Z); }
                            if (aep != null) { ej["x2"] = R6(aep.X); ej["y2"] = R6(aep.Y); if (is3d) ej["z2"] = R6(aep.Z); }
                            // Sweep sense (+1 CCW / -1 CW w.r.t. the sketch-plane normal): without it,
                            // center+start+end describe TWO arcs (minor/major), so a deterministic
                            // rebuild via add_sketch_entity(arc_center, direction=dir) needs the sign.
                            try { ej["dir"] = ((ISketchArc)seg).GetRotationDir(); } catch { }
                            // v0.16.0: For 3D sketch arcs, also export midpoint (xm, ym, zm) so thin_ir_mapper
                            // can emit lossless IR sketch_3d arc_3point entities.
                            if (is3d)
                            {
                                try
                                {
                                    var ac = seg.GetCurve() as ICurve;
                                    double at0 = 0.0, at1 = 0.0;
                                    bool aClosed = false, aPer = false;
                                    if (ac != null && ac.GetEndParams(out at0, out at1, out aClosed, out aPer))
                                    {
                                        var midEv = ac.Evaluate2(0.5 * (at0 + at1), 0) as double[];
                                        if (midEv != null && midEv.Length >= 3)
                                        {
                                            ej["xm"] = R6(midEv[0]);
                                            ej["ym"] = R6(midEv[1]);
                                            ej["zm"] = R6(midEv[2]);
                                        }
                                    }
                                }
                                catch { }
                            }
                        }
                        break;
                    case 2:
                        // Ellipse: center + major-axis point + minor-axis point — exactly the inputs
                        // add_sketch_entity(ellipse) consumes (cx,cy / x1,y1 / x2,y2), so it round-trips.
                        ej["kind"] = "ellipse";
                        var el = seg as ISketchEllipse;
                        var ec = el.IGetCenterPoint2();
                        var emaj = el.IGetMajorPoint2();
                        var emin = el.IGetMinorPoint2();
                        if (ec != null) { ej["cx"] = R6(ec.X); ej["cy"] = R6(ec.Y); }
                        if (emaj != null) { ej["x1"] = R6(emaj.X); ej["y1"] = R6(emaj.Y); }
                        if (emin != null) { ej["x2"] = R6(emin.X); ej["y2"] = R6(emin.Y); }
                        break;
                    case 3:
                        // Spline: through-points (x,y or x,y,z for 3D sketches). When a 2-point bezier-style
                        // spline only exposes its 2 endpoints via GetPoints2(), uniformly sample the underlying
                        // ICurve so callers never silently reconstruct a straight line.
                        ej["kind"] = "spline";
                        var sp = seg as ISketchSpline;
                        try
                        {
                            var pts = new JArray();
                            int stride = is3d ? 3 : 2;
                            var rawArr = sp != null ? sp.GetPoints2() as Array : null;
                            if (rawArr != null && rawArr.Length > 0)
                            {
                                foreach (var o in rawArr)
                                {
                                    var skPt = o as ISketchPoint;
                                    if (skPt == null) continue;
                                    pts.Add(R6(skPt.X));
                                    pts.Add(R6(skPt.Y));
                                    if (is3d) pts.Add(R6(skPt.Z));
                                }
                            }
                            int rawPtCount = pts.Count / stride;
                            bool sampled = false;
                            // v0.26.3: Detect Style Splines (where GetPoints2() returns off-curve control polygon vertices)
                            // by checking if any interior point lies > 0.01mm off the true ICurve; if so (or <= 2 pts),
                            // uniformly sample 33 exact on-curve points via ICurve.Evaluate2.
                            bool needsCurveSampling = (rawPtCount <= 2);
                            if (!needsCurveSampling && rawPtCount >= 3)
                            {
                                try
                                {
                                    var chkCurve = seg.GetCurve() as ICurve;
                                    if (chkCurve != null && rawArr != null)
                                    {
                                        int midIdx = rawArr.Length / 2;
                                        var midPt = rawArr.GetValue(midIdx) as ISketchPoint;
                                        if (midPt != null)
                                        {
                                            var cp = chkCurve.GetClosestPointOn(midPt.X, midPt.Y, is3d ? midPt.Z : 0.0) as double[];
                                            if (cp != null && cp.Length >= 3)
                                            {
                                                double dx = cp[0] - midPt.X;
                                                double dy = cp[1] - midPt.Y;
                                                double dz = is3d ? (cp[2] - midPt.Z) : 0.0;
                                                if (Math.Sqrt(dx * dx + dy * dy + dz * dz) > 1e-5)
                                                    needsCurveSampling = true;
                                            }
                                        }
                                    }
                                }
                                catch { }
                            }
                            if (needsCurveSampling)
                            {
                                try
                                {
                                    var spCurve = seg.GetCurve() as ICurve;
                                    if (spCurve != null)
                                    {
                                        double t0 = 0.0, t1 = 0.0;
                                        bool isClosed = false, isPeriodic = false;
                                        if (spCurve.GetEndParams(out t0, out t1, out isClosed, out isPeriodic) && Math.Abs(t1 - t0) > 1e-12)
                                        {
                                            var sampledPts = new JArray();
                                            const int nSamples = 33;
                                            for (int si = 0; si < nSamples; si++)
                                            {
                                                double t = t0 + (t1 - t0) * si / (nSamples - 1);
                                                var ev = spCurve.Evaluate2(t, 0) as double[];
                                                if (ev == null || ev.Length < 3) { sampledPts.Clear(); break; }
                                                sampledPts.Add(R6(ev[0]));
                                                sampledPts.Add(R6(ev[1]));
                                                if (is3d) sampledPts.Add(R6(ev[2]));
                                            }
                                            if (sampledPts.Count >= 3 * stride)
                                            {
                                                pts = sampledPts;
                                                sampled = true;
                                            }
                                        }
                                    }
                                }
                                catch { }
                            }
                            if (pts.Count > 0)
                            {
                                ej["points"] = pts;
                                ej["points_count"] = pts.Count / stride;
                                if (sampled) ej["sampled"] = true;
                                if (pts.Count / stride <= 2) ej["is_degenerate_2pt"] = true;
                                try
                                {
                                    bool spClosed = false;
                                    var spCurveCl = seg.GetCurve() as ICurve;
                                    if (spCurveCl != null)
                                    {
                                        double ct0 = 0.0, ct1 = 0.0;
                                        bool cClosed = false, cPeriodic = false;
                                        if (spCurveCl.GetEndParams(out ct0, out ct1, out cClosed, out cPeriodic))
                                            spClosed = cClosed || cPeriodic;
                                    }
                                    if (!spClosed && pts.Count >= 4 * stride)
                                    {
                                        double dxC = pts[pts.Count - stride].Value<double>() - pts[0].Value<double>();
                                        double dyC = pts[pts.Count - stride + 1].Value<double>() - pts[1].Value<double>();
                                        double dzC = is3d ? (pts[pts.Count - stride + 2].Value<double>() - pts[2].Value<double>()) : 0.0;
                                        if (Math.Sqrt(dxC * dxC + dyC * dyC + dzC * dzC) < 1e-6)
                                            spClosed = true;
                                    }
                                    if (spClosed) ej["closed"] = true;
                                }
                                catch { }
                            }
                            // v0.9.16: Also export B-spline order, control points, and knot vector via early-bound
                            // ICurve.GetBCurveParams5 -> ISplineParamData.GetControlPoints / GetKnotPoints.
                            try
                            {
                                var spCurve2 = seg.GetCurve() as ICurve;
                                var spd = spCurve2?.GetBCurveParams5(false, false, false, false) as ISplineParamData;
                                if (spd != null)
                                {
                                    object cpObj;
                                    double[] cpArr = null;
                                    int cpDim = Math.Max(2, spd.Dimension);
                                    bool cpMatchesTrim = true;
                                    if (spd.GetControlPoints(out cpObj) && cpObj is double[] tmpCp && tmpCp.Length >= cpDim)
                                    {
                                        cpArr = tmpCp;
                                        // v0.26.6: Guard against untrimmed/rational ISketchSpline GetBCurveParams5 poles
                                        // diverging > 1mm from the trimmed sketch points (e.g. PS5 Sketch218-extendSweepPath).
                                        int spStride = is3d ? 3 : 2;
                                        if (ej["points"] is JArray spPts && spPts.Count >= 2 * spStride)
                                        {
                                            double s0x = spPts[0].Value<double>(), s0y = spPts[1].Value<double>();
                                            double s1x = spPts[spPts.Count - spStride].Value<double>();
                                            double s1y = spPts[spPts.Count - spStride + 1].Value<double>();
                                            double w0 = (cpDim == 4 && Math.Abs(cpArr[3]) > 1e-12) ? cpArr[3] : 1.0;
                                            int lastOff = (cpArr.Length / cpDim - 1) * cpDim;
                                            double w1 = (cpDim == 4 && Math.Abs(cpArr[lastOff + 3]) > 1e-12) ? cpArr[lastOff + 3] : 1.0;
                                            double c0x = cpArr[0] / w0, c0y = cpArr[1] / w0;
                                            double c1x = cpArr[lastOff] / w1, c1y = cpArr[lastOff + 1] / w1;
                                            double dS = Math.Sqrt((c0x - s0x) * (c0x - s0x) + (c0y - s0y) * (c0y - s0y));
                                            double dE = Math.Sqrt((c1x - s1x) * (c1x - s1x) + (c1y - s1y) * (c1y - s1y));
                                            double dSR = Math.Sqrt((c0x - s1x) * (c0x - s1x) + (c0y - s1y) * (c0y - s1y));
                                            double dER = Math.Sqrt((c1x - s0x) * (c1x - s0x) + (c1y - s0y) * (c1y - s0y));
                                            if (Math.Min(Math.Max(dS, dE), Math.Max(dSR, dER)) > 1e-3)
                                                cpMatchesTrim = false;
                                        }
                                    }
                                    if (cpArr != null && cpMatchesTrim)
                                    {
                                        ej["order"] = spd.Order;
                                        ej["dimension"] = spd.Dimension;
                                        ej["periodic"] = spd.Periodic == 1;
                                        ej["control_points_count"] = spd.ControlPointsCount;
                                        ej["knot_count"] = spd.KnotPointsCount;
                                        var cpj = new JArray();
                                        foreach (double v in cpArr) cpj.Add(R6(v));
                                        ej["control_points"] = cpj;
                                        // Wave S5-C + v0.26.8: Emit Euclidean 2D [x,y,...] AND explicit weights for rational NURBS (dim==4).
                                        var cp2d = new JArray();
                                        var wArr = cpDim == 4 ? new JArray() : null;
                                        for (int ci = 0; ci + 1 < cpArr.Length; ci += cpDim)
                                        {
                                            double w = (cpDim == 4 && ci + 3 < cpArr.Length && Math.Abs(cpArr[ci + 3]) > 1e-12) ? cpArr[ci + 3] : 1.0;
                                            cp2d.Add(R6(cpArr[ci] / w));
                                            cp2d.Add(R6(cpArr[ci + 1] / w));
                                            if (wArr != null) wArr.Add(R6(w));
                                        }
                                        ej["control_points_2d"] = cp2d;
                                        if (wArr != null && wArr.Count > 0) ej["weights"] = wArr;
                                        object kpObj;
                                        if (spd.GetKnotPoints(out kpObj) && kpObj is double[] kpArr && kpArr.Length > 0)
                                        {
                                            var kpj = new JArray();
                                            foreach (double v in kpArr) kpj.Add(R6(v));
                                            ej["knots"] = kpj;
                                        }
                                    }
                                }
                            }
                            catch { }
                        }
                        catch { }
                        break;
                    default:
                        // v0.26.1: Conics / Style Splines / Parabolas / Equation curves (segType=4,5,6...)
                        // expose their exact underlying ICurve. Sample + export B-Spline NURBS params so
                        // A-class surfacing sketches (e.g. PS5 DualSense Style Splines / Conics) map cleanly
                        // to compilable IR `spline` entities instead of failing as opaque `other`.
                        ej["kind"] = "other";
                        ej["source_segment_type"] = segType;
                        try
                        {
                            var genCurve = seg.GetCurve() as ICurve;
                            if (genCurve != null)
                            {
                                int strideG = is3d ? 3 : 2;
                                double t0 = 0.0, t1 = 0.0;
                                bool isClosed = false, isPeriodic = false;
                                var sampledPts = new JArray();
                                if (genCurve.GetEndParams(out t0, out t1, out isClosed, out isPeriodic) && Math.Abs(t1 - t0) > 1e-12)
                                {
                                    // v0.26.6: For trimmed parabolas/ellipses (e.g. swSketchPARABOLA segType=5),
                                    // seg.GetCurve().GetEndParams() can return the untrimmed infinite/huge underlying curve.
                                    // Clamp [t0, t1] to the actual SketchPoint start/end parameters via GetClosestPointOn.
                                    try
                                    {
                                        ISketchPoint pStart = null, pEnd = null;
                                        if (seg is ISketchParabola sPara)
                                        {
                                            pStart = sPara.GetStartPoint2() as ISketchPoint;
                                            pEnd = sPara.GetEndPoint2() as ISketchPoint;
                                        }
                                        else if (seg is ISketchEllipse sEll)
                                        {
                                            pStart = sEll.GetStartPoint2() as ISketchPoint;
                                            pEnd = sEll.GetEndPoint2() as ISketchPoint;
                                        }
                                        if (pStart != null && pEnd != null)
                                        {
                                            var cpS = genCurve.GetClosestPointOn(pStart.X, pStart.Y, pStart.Z) as double[];
                                            var cpE = genCurve.GetClosestPointOn(pEnd.X, pEnd.Y, pEnd.Z) as double[];
                                            if (cpS != null && cpS.Length >= 4 && cpE != null && cpE.Length >= 4 && Math.Abs(cpE[3] - cpS[3]) > 1e-12)
                                            {
                                                t0 = cpS[3];
                                                t1 = cpE[3];
                                            }
                                        }
                                    }
                                    catch { }
                                    const int nSamples = 33;
                                    for (int si = 0; si < nSamples; si++)
                                    {
                                        double t = t0 + (t1 - t0) * si / (nSamples - 1);
                                        var ev = genCurve.Evaluate2(t, 0) as double[];
                                        if (ev == null || ev.Length < 3) { sampledPts.Clear(); break; }
                                        sampledPts.Add(R6(ev[0]));
                                        sampledPts.Add(R6(ev[1]));
                                        if (is3d) sampledPts.Add(R6(ev[2]));
                                    }
                                }
                                if (sampledPts.Count >= 3 * strideG)
                                {
                                    ej["kind"] = "spline";
                                    ej["points"] = sampledPts;
                                    ej["points_count"] = sampledPts.Count / strideG;
                                    ej["sampled"] = true;
                                }
                                try
                                {
                                    var spd = genCurve.GetBCurveParams5(false, false, false, false) as ISplineParamData;
                                    if (spd != null)
                                    {
                                        object cpObj;
                                        bool cpMatchesTrim = true;
                                        double[] cpArr = null;
                                        int cpDim = Math.Max(2, spd.Dimension);
                                        if (spd.GetControlPoints(out cpObj) && cpObj is double[] tmpCp && tmpCp.Length >= cpDim)
                                        {
                                            cpArr = tmpCp;
                                            // v0.26.6: Guard against untrimmed/rational conic GetBCurveParams5 control polygons
                                            // (e.g. PS5 Sketch218-extendSweepPath returning 500m-wide untrimmed hyperbola/parabola poles):
                                            // if control-point endpoints diverge > 1mm from Evaluate2(t0..t1) sampled endpoints,
                                            // keep the exact trimmed sampled `points` and omit `control_points`.
                                            if (sampledPts.Count >= 2 * strideG)
                                            {
                                                double s0x = sampledPts[0].Value<double>(), s0y = sampledPts[1].Value<double>();
                                                double s1x = sampledPts[sampledPts.Count - strideG].Value<double>();
                                                double s1y = sampledPts[sampledPts.Count - strideG + 1].Value<double>();
                                                double w0 = (cpDim == 4 && Math.Abs(cpArr[3]) > 1e-12) ? cpArr[3] : 1.0;
                                                int lastOff = (cpArr.Length / cpDim - 1) * cpDim;
                                                double w1 = (cpDim == 4 && Math.Abs(cpArr[lastOff + 3]) > 1e-12) ? cpArr[lastOff + 3] : 1.0;
                                                double c0x = cpArr[0] / w0, c0y = cpArr[1] / w0;
                                                double c1x = cpArr[lastOff] / w1, c1y = cpArr[lastOff + 1] / w1;
                                                double dStart = Math.Sqrt((c0x - s0x) * (c0x - s0x) + (c0y - s0y) * (c0y - s0y));
                                                double dEnd = Math.Sqrt((c1x - s1x) * (c1x - s1x) + (c1y - s1y) * (c1y - s1y));
                                                double dStartRev = Math.Sqrt((c0x - s1x) * (c0x - s1x) + (c0y - s1y) * (c0y - s1y));
                                                double dEndRev = Math.Sqrt((c1x - s0x) * (c1x - s0x) + (c1y - s0y) * (c1y - s0y));
                                                if (Math.Min(Math.Max(dStart, dEnd), Math.Max(dStartRev, dEndRev)) > 1e-3)
                                                    cpMatchesTrim = false;
                                            }
                                        }
                                        if (cpArr != null && cpMatchesTrim)
                                        {
                                            ej["kind"] = "spline";
                                            ej["order"] = spd.Order;
                                            ej["dimension"] = spd.Dimension;
                                            ej["periodic"] = spd.Periodic == 1;
                                            ej["control_points_count"] = spd.ControlPointsCount;
                                            ej["knot_count"] = spd.KnotPointsCount;
                                            var cpj = new JArray();
                                            foreach (double v in cpArr) cpj.Add(R6(v));
                                            ej["control_points"] = cpj;
                                            var cp2d = new JArray();
                                            var wArr = cpDim == 4 ? new JArray() : null;
                                            for (int ci = 0; ci + 1 < cpArr.Length; ci += cpDim)
                                            {
                                                double w = (cpDim == 4 && ci + 3 < cpArr.Length && Math.Abs(cpArr[ci + 3]) > 1e-12) ? cpArr[ci + 3] : 1.0;
                                                cp2d.Add(R6(cpArr[ci] / w));
                                                cp2d.Add(R6(cpArr[ci + 1] / w));
                                                if (wArr != null) wArr.Add(R6(w));
                                            }
                                            ej["control_points_2d"] = cp2d;
                                            if (wArr != null && wArr.Count > 0) ej["weights"] = wArr;
                                            object kpObj;
                                            if (spd.GetKnotPoints(out kpObj) && kpObj is double[] kpArr && kpArr.Length > 0)
                                            {
                                                var kpj = new JArray();
                                                foreach (double v in kpArr) kpj.Add(R6(v));
                                                ej["knots"] = kpj;
                                            }
                                        }
                                    }
                                }
                                catch { }
                            }
                        }
                        catch { }
                        break;
                }
            }
            catch { return null; }
            return ej;
        }

        // Pattern instance count is a feature parameter, NOT a display dimension — read it from
        // the feature definition. The gear case ("36 teeth") depends on this. Best-effort.
        private void TryReadPattern(IFeature feat, string type, IModelDoc2 modelDoc, JObject fj)
        {
            try
            {
                object def = feat.GetDefinition();
                if (type == "CirPattern")
                {
                    var cd = def as ICircularPatternFeatureData;
                    if (cd != null)
                    {
                        int instances = cd.TotalInstances;
                        double spacingRad = cd.Spacing;
                        bool equalSpacing = cd.EqualSpacing;
                        double spacingDeg = spacingRad * 180.0 / Math.PI;

                        // Disambiguated form — kills the "30@15° vs 24@15°" guesswork (the gear case).
                        // SW stores 'Spacing' as the angle BETWEEN adjacent instances when EqualSpacing
                        // is FALSE (it can exceed 360 and WRAP, overlapping earlier instances), and as
                        // the TOTAL spread when EqualSpacing is TRUE (instances are evenly distributed,
                        // so they never overlap). We report spacing in DEGREES (rounded) + the EFFECTIVE
                        // distinct-instance count + a wrapping flag. The raw radian 'angle_rad' and the
                        // 'inter_angle_deg' (== spacing_deg) duplicates were dropped as redundant.
                        fj["instances"] = instances;
                        fj["equal_spacing"] = equalSpacing;
                        fj["spacing_deg"] = R6(spacingDeg);
                        if (equalSpacing)
                        {
                            // Evenly distributed across 'spacingDeg' total → no overlap by construction.
                            fj["total_angle_deg"] = R6(spacingDeg);
                            fj["distinct_instances"] = instances;
                            fj["wraps"] = false;
                        }
                        else
                        {
                            // Per-instance angle. Instances sit at i*spacing (i=0..N-1); two coincide when
                            // their angles differ by a multiple of 360 → fewer DISTINCT teeth than stored.
                            fj["total_angle_deg"] = R6(spacingDeg * instances);
                            int distinct = CountDistinctAngles(instances, spacingDeg);
                            fj["distinct_instances"] = distinct;
                            fj["wraps"] = distinct < instances;
                        }
                        // v0.8.5: Also emit structured circular_pattern block (seed features, geometry_pattern,
                        // and principal-axis datums) so auto-IR can map CirPattern features directly.
                        if (modelDoc != null)
                        {
                            var cp = new JObject
                            {
                                ["count"] = instances,
                                ["angle_deg"] = R6(spacingDeg),
                                ["equal_spacing"] = equalSpacing,
                            };
                            bool acc = false;
                            try { acc = !_skipAccessSelections && cd.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                            try
                            {
                                try { if (cd.GeometryPattern) cp["geometry_pattern"] = true; } catch { }
                                var pfeats = cd.PatternFeatureArray as object[];
                                if (pfeats != null && pfeats.Length > 0)
                                {
                                    var farr = new JArray();
                                    foreach (var o in pfeats)
                                    {
                                        var pf = o as IFeature;
                                        if (pf != null) farr.Add(pf.Name);
                                    }
                                    if (farr.Count > 0) cp["features"] = farr;
                                }
                                var pbodies = cd.PatternBodyArray as object[];
                                if (pbodies != null && pbodies.Length > 0)
                                {
                                    var barr = new JArray();
                                    foreach (var o in pbodies)
                                    {
                                        var pb = o as IBody2;
                                        if (pb != null && !string.IsNullOrEmpty(pb.Name)) barr.Add(pb.Name);
                                    }
                                    if (barr.Count > 0) cp["body_names"] = barr;
                                }
                                // Detect principal-axis through origin from cylinder face, linear/circular edge, or RefAxis.
                                double[] axVec = null;
                                double[] axPt = null;
                                object axObj = null;
                                try { axObj = cd.Axis; } catch { }
                                if (axObj is IFace2 af)
                                {
                                    var afj = BuildFaceJson(af, -1);
                                    var av = afj["axis"] as JArray;
                                    var ao = afj["origin"] as JArray;
                                    if (av != null && av.Count >= 3) axVec = new[] { (double)av[0], (double)av[1], (double)av[2] };
                                    if (ao != null && ao.Count >= 3) axPt = new[] { (double)ao[0], (double)ao[1], (double)ao[2] };
                                }
                                else if (axObj is IEdge ae)
                                {
                                    var aej = BuildEdgeJson(ae, -1);
                                    var av = aej["axis"] as JArray;
                                    var ac = aej["center"] as JArray;
                                    if (av != null && av.Count >= 3) axVec = new[] { (double)av[0], (double)av[1], (double)av[2] };
                                    if (ac != null && ac.Count >= 3) axPt = new[] { (double)ac[0], (double)ac[1], (double)ac[2] };
                                }
                                else if (axObj is IRefAxis ra || (axObj as IFeature)?.GetSpecificFeature2() is IRefAxis)
                                {
                                    var refAx = (axObj as IRefAxis) ?? ((axObj as IFeature)?.GetSpecificFeature2() as IRefAxis);
                                    var rps = refAx?.GetRefAxisParams() as double[];
                                    if (rps != null && rps.Length >= 6)
                                    {
                                        axPt = new[] { rps[0], rps[1], rps[2] };
                                        double dx = rps[3] - rps[0], dy = rps[4] - rps[1], dz = rps[5] - rps[2];
                                        double dl = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                        if (dl > 1e-12) axVec = new[] { dx / dl, dy / dl, dz / dl };
                                    }
                                }
                                if (axVec != null)
                                {
                                    cp["axis_dir"] = new JArray(R6(axVec[0]), R6(axVec[1]), R6(axVec[2]));
                                    if (axPt != null)
                                        cp["axis_origin"] = new JArray(R6(axPt[0]), R6(axPt[1]), R6(axPt[2]));
                                    string pa = PrincipalAxis(axVec[0], axVec[1], axVec[2]);
                                    if (pa != null)
                                    {
                                        bool throughOrigin = true;
                                        if (axPt != null)
                                        {
                                            double crossSq =
                                                Math.Pow(axPt[1] * axVec[2] - axPt[2] * axVec[1], 2) +
                                                Math.Pow(axPt[2] * axVec[0] - axPt[0] * axVec[2], 2) +
                                                Math.Pow(axPt[0] * axVec[1] - axPt[1] * axVec[0], 2);
                                            throughOrigin = crossSq < 1e-10;
                                        }
                                        if (throughOrigin)
                                        {
                                            cp["axis_datums"] = pa == "X" ? new JArray { "top", "front" }
                                                : pa == "Y" ? new JArray { "front", "right" }
                                                : new JArray { "top", "right" };
                                        }
                                    }
                                }
                            }
                            catch { }
                            finally
                            {
                                if (acc) { try { cd.ReleaseSelectionAccess(); } catch { } }
                            }
                            if (cp["features"] != null || cp["body_names"] != null) fj["circular_pattern"] = cp;
                        }
                    }
                }
                else if (type == "LPattern")
                {
                    var ld = def as ILinearPatternFeatureData;
                    if (ld != null)
                    {
                        fj["d1_instances"] = ld.D1TotalInstances;
                        fj["d1_spacing_si"] = R6(ld.D1Spacing);
                        // v0.9.1: Emit structured linear_pattern for auto-IR mapping (e.g. Excavator LPattern1).
                        if (ld.D1TotalInstances > 1)
                        {
                            var lp = new JObject
                            {
                                ["count"] = ld.D1TotalInstances,
                                ["spacing"] = PatternDirectionMath.CleanZero(ld.D1Spacing, 12),
                            };
                            bool rev = false;
                            try { rev = ld.D1ReverseDirection; } catch { }
                            if (rev) lp["flip"] = true;
                            bool gp = false;
                            try { gp = ld.GeometryPattern; } catch { }
                            if (gp) lp["geometry_pattern"] = true;
                            bool acc = false;
                            try
                            {
                                acc = !_skipAccessSelections && ld.AccessSelections(modelDoc, null);
                                object[] pfeats = null;
                                try { pfeats = ld.PatternFeatureArray as object[]; } catch { }
                                if (pfeats != null && pfeats.Length > 0)
                                {
                                    var farr = new JArray();
                                    foreach (var o in pfeats)
                                    {
                                        var pf = o as IFeature;
                                        if (pf != null) farr.Add(pf.Name);
                                    }
                                    if (farr.Count > 0) lp["features"] = farr;
                                }

                                // Authoritative first-instance displacement: GetTransform(i) for
                                // i >= 1 is the transform of non-seed instance i relative to the seed
                                // (GetTransform(0) is identity). Its translation already includes
                                // D1ReverseDirection and exact pattern spacing direction.
                                double[] instDir = null;
                                try
                                {
                                    var mt1 = ld.GetTransform(1) as MathTransform;
                                    instDir = PatternDirectionMath.TranslationOf(mt1?.ArrayData as double[]);
                                }
                                catch { }

                                double[] dirVec = null;
                                object d1Obj = null;
                                try { d1Obj = ld.D1Axis; } catch { }
                                if (d1Obj is IEdge de)
                                {
                                    // Prefer unrounded model-space endpoints; BuildEdgeJson rounds to R6.
                                    double[] sp, ep; double uMin, uMax; int ctype;
                                    if (TryExtractCurveParamsFast(de, out sp, out ep, out uMin, out uMax, out ctype)
                                        && sp != null && ep != null)
                                        dirVec = PatternDirectionMath.NormalizeUnit(ep[0] - sp[0], ep[1] - sp[1], ep[2] - sp[2]);
                                    if (dirVec == null)
                                    {
                                        var dej = BuildEdgeJson(de, -1);
                                        var av = dej["axis"] as JArray;
                                        if (av != null && av.Count >= 3)
                                            dirVec = PatternDirectionMath.NormalizeUnit((double)av[0], (double)av[1], (double)av[2]);
                                    }
                                }
                                else if (d1Obj is IFace2 df)
                                {
                                    var dfj = BuildFaceJson(df, -1);
                                    var av = (dfj["axis"] ?? dfj["normal"]) as JArray;
                                    if (av != null && av.Count >= 3)
                                        dirVec = PatternDirectionMath.NormalizeUnit((double)av[0], (double)av[1], (double)av[2]);
                                }
                                else if (d1Obj is ISketchSegment ss)
                                {
                                    // Sketch line / segment reference: IGetStartPoint2/EndPoint2 are in
                                    // SKETCH space; rotate (no translation) by sketch->model transform.
                                    try
                                    {
                                        var sl = ss as ISketchLine;
                                        if (sl != null)
                                        {
                                            var p0 = sl.IGetStartPoint2();
                                            var p1 = sl.IGetEndPoint2();
                                            var skObj = ss.GetSketch() as ISketch;
                                            var s2m = skObj?.ModelToSketchTransform?.IInverse() as MathTransform;
                                            if (p0 != null && p1 != null && s2m != null)
                                                dirVec = PatternDirectionMath.RotateVector(
                                                    s2m.ArrayData as double[],
                                                    p1.X - p0.X, p1.Y - p0.Y, p1.Z - p0.Z);
                                        }
                                    }
                                    catch { }
                                }
                                else if (d1Obj is IFeature d1Feat)
                                {
                                    // Datum plane direction reference (14lu / 3lu): plane normal is
                                    // local Z = d[6..8] of RefPlane.Transform.ArrayData.
                                    try
                                    {
                                        if (d1Feat.GetSpecificFeature2() is IRefPlane rp)
                                        {
                                            double[] td = rp.Transform?.ArrayData as double[];
                                            if (td != null && td.Length >= 9)
                                                dirVec = PatternDirectionMath.NormalizeUnit(td[6], td[7], td[8]);
                                        }
                                    }
                                    catch { }
                                }

                                double[] effDir = PatternDirectionMath.ResolveEffectiveDirection(dirVec, instDir);
                                if (effDir != null)
                                {
                                    effDir = PatternDirectionMath.CleanAndRound(effDir, 12);
                                    lp["direction_vec"] = new JArray { effDir[0], effDir[1], effDir[2] };
                                    int sgn;
                                    string pa = PatternDirectionMath.PrincipalAxisWithSign(effDir[0], effDir[1], effDir[2], out sgn);
                                    if (pa != null)
                                    {
                                        // Canonical axis letter + explicit negative-axis sign via flip.
                                        lp["direction"] = pa;
                                        if (sgn < 0) lp["flip"] = true; else lp.Remove("flip");
                                    }
                                }

                                // Last instance (index count-1) offset relative to seed, in meters.
                                try
                                {
                                    int nInst = ld.D1TotalInstances;
                                    if (nInst > 1)
                                    {
                                        var mtLast = ld.GetTransform(nInst - 1) as MathTransform;
                                        double[] ad = mtLast?.ArrayData as double[];
                                        if (ad != null && ad.Length >= 12)
                                        {
                                            lp["last_instance_offset"] = new JArray {
                                                PatternDirectionMath.CleanZero(ad[9], 12),
                                                PatternDirectionMath.CleanZero(ad[10], 12),
                                                PatternDirectionMath.CleanZero(ad[11], 12) };
                                        }
                                    }
                                }
                                catch { }
                            }
                            catch { }
                            finally
                            {
                                if (acc) { try { ld.ReleaseSelectionAccess(); } catch { } }
                            }
                            if (lp["features"] != null) fj["linear_pattern"] = lp;
                        }
                    }
                }
                else if (type == "APattern")
                {
                    var fp = def as IFillPatternFeatureData;
                    if (fp != null)
                    {
                        var fpj = new JObject();
                        try { fpj["layout_type"] = fp.PatternLayoutType; } catch { }
                        try { fpj["spacing_type"] = fp.LayoutSpacingType; } catch { }
                        try { fpj["instance_spacing"] = R6(fp.InstanceSpacing); } catch { }
                        try { fpj["loop_spacing"] = R6(fp.LoopSpacing); } catch { }
                        try { fpj["margins"] = R6(fp.Margins); } catch { }
                        try { fpj["stagger_angle_deg"] = R6(fp.StaggerAngle * 180.0 / Math.PI); } catch { }
                        try { fpj["polygon_sides"] = fp.PatternLayoutPolygonSides; } catch { }
                        try { fpj["geometry_pattern"] = fp.GeometryPattern; } catch { }
                        try { fpj["features_to_pattern_type"] = fp.FeaturesToPatternType; } catch { }
                        try { fpj["seed_cut_type"] = fp.CreateSeedCutType; } catch { }
                        try { fpj["no_of_instances"] = fp.NoOfInstances; } catch { }
                        try
                        {
                            double diam = fp.Diameter;
                            if (diam > 0.0) fpj["seed_cut_diameter"] = R6(diam);
                        }
                        catch { }
                        bool acc = false;
                        try { acc = modelDoc != null && !_skipAccessSelections && fp.AccessSelections(modelDoc as ModelDoc2, null); } catch { }
                        try
                        {
                            try
                            {
                                var pfeats = fp.PatternFeatureArray as object[];
                                if (pfeats != null && pfeats.Length > 0)
                                {
                                    var farr = new JArray();
                                    foreach (var o in pfeats)
                                    {
                                        if (o is IFeature pf && !string.IsNullOrEmpty(pf.Name))
                                            farr.Add(pf.Name);
                                    }
                                    if (farr.Count > 0) fpj["features"] = farr;
                                }
                            }
                            catch { }
                            try
                            {
                                var pbodies = fp.PatternBodyArray as object[];
                                if (pbodies != null && pbodies.Length > 0)
                                {
                                    var barr = new JArray();
                                    foreach (var o in pbodies)
                                    {
                                        if (o is IBody2 pb && !string.IsNullOrEmpty(pb.Name))
                                            barr.Add(pb.Name);
                                    }
                                    if (barr.Count > 0) fpj["bodies"] = barr;
                                }
                            }
                            catch { }
                            try
                            {
                                var bounds = fp.PatternFillBoundaryArray as object[];
                                if (bounds != null) fpj["boundary_count"] = bounds.Length;
                            }
                            catch { }
                            try
                            {
                                var skipped = fp.SkippedItemArray as int[];
                                if (skipped == null && fp.SkippedItemArray is object[] skipObj)
                                {
                                    var sarr = new JArray();
                                    foreach (var so in skipObj)
                                    {
                                        try { sarr.Add(System.Convert.ToInt32(so)); } catch { }
                                    }
                                    if (sarr.Count > 0) fpj["skipped_instances"] = sarr;
                                }
                                else if (skipped != null && skipped.Length > 0)
                                {
                                    var sarr = new JArray();
                                    foreach (var si in skipped) sarr.Add(si);
                                    fpj["skipped_instances"] = sarr;
                                }
                            }
                            catch { }
                        }
                        catch { }
                        finally
                        {
                            if (acc) { try { fp.ReleaseSelectionAccess(); } catch { } }
                        }
                        fj["fill_pattern"] = fpj;
                    }
                }
            }
            catch { }
        }

        // Count how many of N circular-pattern instances land on DISTINCT angular positions when each
        // is placed 'interDeg' degrees from the previous. Two instances coincide when their angles are
        // equal mod 360 (within tolerance) — this is what collapses "30 stored @ 15°" to "24 teeth".
        private static int CountDistinctAngles(int instances, double interDeg)
        {
            const double tol = 1e-4; // degrees
            var seen = new List<double>();
            for (int i = 0; i < instances; i++)
            {
                double ang = (i * interDeg) % 360.0;
                if (ang < 0) ang += 360.0;
                bool dup = false;
                foreach (var s in seen)
                {
                    double d = Math.Abs(s - ang);
                    if (d < tol || Math.Abs(d - 360.0) < tol) { dup = true; break; }
                }
                if (!dup) seen.Add(ang);
            }
            return seen.Count;
        }

        private static bool TryReadExtremePointBox(IBody2 body, out double[] box)
        {
            box = null;
            if (body == null) return false;
            try
            {
                double xMin, yMin, zMin, xMax, yMax, zMax, d1, d2;
                if (!body.GetExtremePoint(-1, 0, 0, out xMin, out d1, out d2)) return false;
                if (!body.GetExtremePoint(1, 0, 0, out xMax, out d1, out d2)) return false;
                if (!body.GetExtremePoint(0, -1, 0, out d1, out yMin, out d2)) return false;
                if (!body.GetExtremePoint(0, 1, 0, out d1, out yMax, out d2)) return false;
                if (!body.GetExtremePoint(0, 0, -1, out d1, out d2, out zMin)) return false;
                if (!body.GetExtremePoint(0, 0, 1, out d1, out d2, out zMax)) return false;
                double[] candidate = new[] { xMin, yMin, zMin, xMax, yMax, zMax };
                for (int i = 0; i < 6; i++)
                    if (double.IsNaN(candidate[i]) || double.IsInfinity(candidate[i]))
                        return false;
                if (xMin > xMax || yMin > yMax || zMin > zMax)
                    return false;
                box = candidate;
                return true;
            }
            catch
            {
                return false;
            }
        }

        // v0.17.4 (M3): Shared surface-kind classifier matching BuildFaceTypeCensusJson.
        private static string SurfaceKindFromIdentity(int identityCode)
        {
            switch (identityCode)
            {
                case (int)swSurfaceTypes_e.PLANE_TYPE:    return "plane";
                case (int)swSurfaceTypes_e.CYLINDER_TYPE: return "cylinder";
                case (int)swSurfaceTypes_e.CONE_TYPE:     return "cone";
                case (int)swSurfaceTypes_e.TORUS_TYPE:    return "torus";
                case (int)swSurfaceTypes_e.SPHERE_TYPE:   return "sphere";
                case (int)swSurfaceTypes_e.BSURF_TYPE:    return "bspline";
                default:                                  return "other";
            }
        }

        private static void ComputePrincipalInertia(double ixx, double iyy, double izz,
            double pxy, double pxz, double pyz,
            out double[] momentsAsc, out double[][] axesAsc, out string degeneracy)
        {
            // Symmetric 3x3 Jacobi eigendecomposition on physics/ISO inertia tensor
            double[,] A = { { ixx, pxy, pxz }, { pxy, iyy, pyz }, { pxz, pyz, izz } };
            double[,] V = { { 1, 0, 0 }, { 0, 1, 0 }, { 0, 0, 1 } };
            for (int iter = 0; iter < 50; iter++)
            {
                int p = 0, q = 1;
                double maxOff = Math.Abs(A[0, 1]);
                if (Math.Abs(A[0, 2]) > maxOff) { maxOff = Math.Abs(A[0, 2]); p = 0; q = 2; }
                if (Math.Abs(A[1, 2]) > maxOff) { maxOff = Math.Abs(A[1, 2]); p = 1; q = 2; }
                if (maxOff <= 1e-18 * Math.Max(1.0, Math.Max(Math.Abs(A[0, 0]), Math.Max(Math.Abs(A[1, 1]), Math.Abs(A[2, 2])))))
                    break;
                double diff = A[q, q] - A[p, p];
                double t;
                if (Math.Abs(diff) < 1e-30) t = A[p, q] >= 0 ? 1.0 : -1.0;
                else
                {
                    double phi = diff / (2.0 * A[p, q]);
                    t = 1.0 / (Math.Abs(phi) + Math.Sqrt(phi * phi + 1.0));
                    if (phi < 0) t = -t;
                }
                double c = 1.0 / Math.Sqrt(1.0 + t * t);
                double s = t * c;
                double app = A[p, p], aqq = A[q, q], apq = A[p, q];
                A[p, p] = app - t * apq;
                A[q, q] = aqq + t * apq;
                A[p, q] = 0.0; A[q, p] = 0.0;
                for (int r = 0; r < 3; r++)
                {
                    if (r == p || r == q) continue;
                    double arp = A[r, p], arq = A[r, q];
                    A[r, p] = c * arp - s * arq; A[p, r] = A[r, p];
                    A[r, q] = s * arp + c * arq; A[q, r] = A[r, q];
                }
                for (int r = 0; r < 3; r++)
                {
                    double vrp = V[r, p], vrq = V[r, q];
                    V[r, p] = c * vrp - s * vrq;
                    V[r, q] = s * vrp + c * vrq;
                }
            }
            int[] order = { 0, 1, 2 };
            Array.Sort(order, (i, j) => A[i, i].CompareTo(A[j, j]));
            momentsAsc = new[] { A[order[0], order[0]], A[order[1], order[1]], A[order[2], order[2]] };
            axesAsc = new double[3][];
            for (int k = 0; k < 3; k++)
            {
                int col = order[k];
                double[] vec = { V[0, col], V[1, col], V[2, col] };
                double nrm = Math.Sqrt(vec[0] * vec[0] + vec[1] * vec[1] + vec[2] * vec[2]);
                if (nrm > 1e-12) { vec[0] /= nrm; vec[1] /= nrm; vec[2] /= nrm; }
                int maxIdx = 0;
                if (Math.Abs(vec[1]) > Math.Abs(vec[maxIdx])) maxIdx = 1;
                if (Math.Abs(vec[2]) > Math.Abs(vec[maxIdx])) maxIdx = 2;
                if (vec[maxIdx] < 0) { vec[0] = -vec[0]; vec[1] = -vec[1]; vec[2] = -vec[2]; }
                axesAsc[k] = vec;
            }
            // Enforce right-handed frame: v3 = v1 x v2
            double cx = axesAsc[0][1] * axesAsc[1][2] - axesAsc[0][2] * axesAsc[1][1];
            double cy = axesAsc[0][2] * axesAsc[1][0] - axesAsc[0][0] * axesAsc[1][2];
            double cz = axesAsc[0][0] * axesAsc[1][1] - axesAsc[0][1] * axesAsc[1][0];
            if (cx * axesAsc[2][0] + cy * axesAsc[2][1] + cz * axesAsc[2][2] < 0)
            {
                axesAsc[2][0] = -axesAsc[2][0];
                axesAsc[2][1] = -axesAsc[2][1];
                axesAsc[2][2] = -axesAsc[2][2];
            }
            double denom = Math.Max(Math.Abs(momentsAsc[2]), 1e-30);
            bool d12 = Math.Abs(momentsAsc[1] - momentsAsc[0]) / denom <= 1e-3;
            bool d23 = Math.Abs(momentsAsc[2] - momentsAsc[1]) / denom <= 1e-3;
            if (d12 && d23) degeneracy = "spherical_triple_root";
            else if (d12) degeneracy = "axisymmetric_double_root(I1_I2)";
            else if (d23) degeneracy = "axisymmetric_double_root(I2_I3)";
            else degeneracy = "none";
        }

        private static string BuildFaceTypeCensusJson(object[] bodies, int offset = 0, int limit = 0, int totalFacesAll = 0)
        {
            var counts = new Dictionary<string, int>();
            var areas = new Dictionary<string, double>();
            bool paged = offset > 0 || limit > 0;
            int endIdx = limit > 0 ? offset + limit : int.MaxValue;
            int idx = 0;
            int returned = 0;
            if (bodies != null)
            {
                foreach (var b in bodies)
                {
                    var body = b as IBody2;
                    if (body == null) continue;
                    object[] faces = body.GetFaces() as object[];
                    if (faces == null) continue;
                    foreach (var fo in faces)
                    {
                        int cur = idx++;
                        if (paged && (cur < offset || cur >= endIdx)) continue;
                        returned++;
                        var face = fo as IFace2;
                        if (face == null) continue;
                        string kind = "other";
                        try
                        {
                            var surf = face.IGetSurface();
                            if (surf != null)
                            {
                                switch (surf.Identity())
                                {
                                    case (int)swSurfaceTypes_e.PLANE_TYPE:    kind = "plane"; break;
                                    case (int)swSurfaceTypes_e.CYLINDER_TYPE: kind = "cylinder"; break;
                                    case (int)swSurfaceTypes_e.CONE_TYPE:     kind = "cone"; break;
                                    case (int)swSurfaceTypes_e.TORUS_TYPE:    kind = "torus"; break;
                                    case (int)swSurfaceTypes_e.SPHERE_TYPE:   kind = "sphere"; break;
                                    case (int)swSurfaceTypes_e.BSURF_TYPE:    kind = "bspline"; break;
                                    default:                                  kind = "other"; break;
                                }
                            }
                        }
                        catch { kind = "other"; }
                        double area = 0.0;
                        try { area = face.GetArea(); } catch { }
                        counts[kind] = counts.TryGetValue(kind, out int c) ? c + 1 : 1;
                        areas[kind] = areas.TryGetValue(kind, out double a) ? a + area : area;
                    }
                }
            }
            var root = new JObject();
            string[] order = { "plane", "cylinder", "cone", "torus", "sphere", "bspline", "other" };
            foreach (string k in order)
            {
                if (counts.TryGetValue(k, out int c) && c > 0)
                {
                    root[k] = new JObject
                    {
                        ["count"] = c,
                        ["area"] = Math.Round(areas[k], 9)
                    };
                }
            }
            if (paged)
            {
                int tot = totalFacesAll > 0 ? totalFacesAll : idx;
                root["_page"] = new JObject
                {
                    ["offset"] = offset,
                    ["limit"] = limit,
                    ["returned_faces"] = returned,
                    ["total_faces"] = tot,
                    ["has_more"] = (offset + returned) < tot,
                };
            }
            return root.ToString(Newtonsoft.Json.Formatting.None);
        }

        private static bool TryReadBoundingBox(object[] bodies, out double[] bbox, bool fastMode = false)
        {
            bbox = null;
            if (bodies == null || bodies.Length == 0)
                return false;

            double minX = double.PositiveInfinity, minY = double.PositiveInfinity, minZ = double.PositiveInfinity;
            double maxX = double.NegativeInfinity, maxY = double.NegativeInfinity, maxZ = double.NegativeInfinity;
            bool found = false;

            foreach (var b in bodies)
            {
                var body = b as IBody2;
                if (body == null) continue;

                // Stage S3: prefer 6-direction IBody2.GetExtremePoint (true geometric extrema,
                // immune to NURBS control-point convex-hull inflation on B-Spline bodies),
                // falling back cleanly to GetBodyBox() if GetExtremePoint is unavailable or fastMode=true.
                double[] box = null;
                if (fastMode || !TryReadExtremePointBox(body, out box))
                {
                    object rawBox = body.GetBodyBox();
                    box = rawBox as double[];
                    if (box == null && rawBox is object[] oa)
                        box = Array.ConvertAll(oa, o => Convert.ToDouble(o));
                }
                if (box == null || box.Length < 6)
                    continue;
                bool finite = true;
                for (int i = 0; i < 6; i++)
                {
                    if (double.IsNaN(box[i]) || double.IsInfinity(box[i]))
                    {
                        finite = false;
                        break;
                    }
                }
                if (!finite || box[0] > box[3] || box[1] > box[4] || box[2] > box[5])
                    continue;
                if (box[0] < minX) minX = box[0];
                if (box[1] < minY) minY = box[1];
                if (box[2] < minZ) minZ = box[2];
                if (box[3] > maxX) maxX = box[3];
                if (box[4] > maxY) maxY = box[4];
                if (box[5] > maxZ) maxZ = box[5];
                found = true;
            }

            if (!found)
                return false;
            bbox = new[] { minX, minY, minZ, maxX, maxY, maxZ };
            return true;
        }

        // Small post-build body summary for in-band verification (ADR-023 spirit): volume + face/edge
        // counts + body_count + surface_body_count + per-axis bounding_box, so a caller can confirm
        // solid or surface steps from the response itself. Read-only; not part of state/idempotency.
        private JObject BuildBodySummary(IModelDoc2 modelDoc)
        {
            try
            {
                var s = new JObject();
                int st = 0;
                object raw = GetMassPropertiesHigherAccuracy(modelDoc, ref st);
                double[] mp = raw as double[];
                if (mp == null && raw is object[] oa) mp = Array.ConvertAll(oa, o => (double)o);
                if (mp != null && mp.Length >= 4) s["volume"] = Math.Round(mp[3], 12);
                if (mp != null && mp.Length >= 5) s["surface_area"] = Math.Round(mp[4], 12);
                var partDoc = modelDoc as IPartDoc;
                if (partDoc != null)
                {
                    object[] bodies = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                    object[] sheetBodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                    int bodyCount = bodies != null ? bodies.Length : 0;
                    int surfaceBodyCount = sheetBodies != null ? sheetBodies.Length : 0;
                    int faces = 0, edges = 0;
                    if (bodies != null)
                        foreach (var b in bodies)
                        {
                            var body = b as IBody2;
                            if (body == null) continue;
                            faces += body.GetFaceCount();
                            edges += body.GetEdgeCount();
                        }
                    s["body_count"] = bodyCount;
                    s["surface_body_count"] = surfaceBodyCount;
                    s["faces"] = faces;
                    s["edges"] = edges;
                    object[] bboxSource = bodyCount > 0 ? bodies : sheetBodies;
                    if (TryReadBoundingBox(bboxSource, out double[] bbox))
                    {
                        s["bounding_box"] = new JObject
                        {
                            ["min_x"] = R6(bbox[0]),
                            ["min_y"] = R6(bbox[1]),
                            ["min_z"] = R6(bbox[2]),
                            ["max_x"] = R6(bbox[3]),
                            ["max_y"] = R6(bbox[4]),
                            ["max_z"] = R6(bbox[5]),
                            ["dx"] = R6(bbox[3] - bbox[0]),
                            ["dy"] = R6(bbox[4] - bbox[1]),
                            ["dz"] = R6(bbox[5] - bbox[2]),
                        };
                    }
                }
                return s;
            }
            catch { return null; }
        }

        // Historical name kept to avoid a broad call-site rewrite. Default remains 6 decimals;
        // strict reconstruction may request 6–12 through analyze_model(precision=...).
        private static double R6(double v) { return Math.Round(v, _analysisPrecision); }

        // Single-edge JSON (start/end/MIDPOINT, +length for lines/arcs/closed edges) — the shared reader behind both
        // ReadEdges and get_selection. v0.7.0: uses 1-RPC IEdge.GetCurveParams2() fast path (unpacking CurveType
        // when valid, falling back to GetCurveParams3() otherwise), cutting straight-line COM round-trips 6x.
        private static bool TryExtractCurveParamsFast(IEdge edge, out double[] sp, out double[] ep,
            out double uMin, out double uMax, out int curveType)
        {
            sp = null; ep = null; uMin = 0.0; uMax = 0.0; curveType = 0;
            try
            {
                var cp = edge.GetCurveParams2() as double[];
                if (cp != null && cp.Length >= 9)
                {
                    int ct = 0;
                    double rawCt = cp[8];
                    if (rawCt >= 3001.0 && rawCt <= 3009.0 && Math.Abs(rawCt - Math.Round(rawCt)) < 1e-6)
                    {
                        ct = (int)Math.Round(rawCt);
                    }
                    else
                    {
                        long bits = BitConverter.DoubleToInt64Bits(rawCt);
                        int lo = (int)(bits & 0xFFFFFFFFL);
                        int hi = (int)((bits >> 32) & 0xFFFFFFFFL);
                        if (lo >= 3001 && lo <= 3009) ct = lo;
                        else if (hi >= 3001 && hi <= 3009) ct = hi;
                    }
                    if (ct >= 3001 && ct <= 3009)
                    {
                        sp = new[] { cp[0], cp[1], cp[2] };
                        ep = new[] { cp[3], cp[4], cp[5] };
                        uMin = cp[6];
                        uMax = cp[7];
                        curveType = ct;
                        return true;
                    }
                }
            }
            catch { }
            try
            {
                var cpd = edge.GetCurveParams3();
                var s3 = cpd?.StartPoint as double[];
                var e3 = cpd?.EndPoint as double[];
                if (cpd != null && s3 != null && s3.Length >= 3 && e3 != null && e3.Length >= 3)
                {
                    sp = s3; ep = e3; uMin = cpd.UMinValue; uMax = cpd.UMaxValue; curveType = cpd.CurveType;
                    return true;
                }
            }
            catch { }
            return false;
        }

        private JObject BuildEdgeJson(IEdge edge, int idx)
        {
            var ej = new JObject();
            ej["i"] = idx;
            try
            {
                double[] sp, ep;
                double uMin, uMax;
                int curveType;
                if (TryExtractCurveParamsFast(edge, out sp, out ep, out uMin, out uMax, out curveType))
                {
                    // Round to 6 decimals (1µm — far below selection tolerance). Keeps the JSON compact
                    // (a 304-edge part otherwise blows the MCP result token cap) AND kills near-zero noise.
                    ej["start"] = new JArray { R6(sp[0]), R6(sp[1]), R6(sp[2]) };
                    ej["end"] = new JArray { R6(ep[0]), R6(ep[1]), R6(ep[2]) };
                    double dx = sp[0] - ep[0], dy = sp[1] - ep[1], dz = sp[2] - ep[2];
                    double chord = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                    ej["chord_length"] = R6(chord);
                    string edgeKind;
                    switch (curveType)
                    {
                        case (int)swCurveTypes_e.LINE_TYPE:    edgeKind = "line"; break;
                        case (int)swCurveTypes_e.CIRCLE_TYPE:  edgeKind = chord > 1e-9 ? "arc" : "circle"; break;
                        case (int)swCurveTypes_e.ELLIPSE_TYPE: edgeKind = "ellipse"; break;
                        case (int)swCurveTypes_e.BCURVE_TYPE:
                        case (int)swCurveTypes_e.SPCURVE_TYPE: edgeKind = "spline"; break;
                        default:                               edgeKind = "other"; break;
                    }
                    ej["kind"] = edgeKind;
                    if (edgeKind == "other")
                        ej["curve_type"] = curveType;
                    if (edgeKind == "line" && chord > 1e-9)
                    {
                        // Straight line: chord midpoint (start+end)/2 and chord length avoid extra COM cost.
                        ej["mid"] = new JArray { R6((sp[0] + ep[0]) / 2.0), R6((sp[1] + ep[1]) / 2.0), R6((sp[2] + ep[2]) / 2.0) };
                        ej["length"] = R6(chord);
                    }
                    else
                    {
                        // v0.3.2: Curved edges (open arcs/semicircles, full circles, splines, ellipses):
                        // evaluate true on-curve midpoint via IEdge.Evaluate2((uMin+uMax)/2, 0) — the EXACT
                        // same parameter domain and call SnapshotTopology (feature_map) uses, so
                        // feature_map.consumed_edges[].mid and analyze_model("edges")[].mid match identically.
                        bool gotEdgeMid = false;
                        double[] midPt = null;
                        double uMid = (uMin + uMax) / 2.0;
                        try
                        {
                            var emid = edge.Evaluate2(uMid, 0) as double[];
                            // v0.17.4 (M2): For trimmed/intersection curves (e.g. curve_type=3004), Evaluate2(uMid)
                            // can evaluate outside the trimmed span on the parent curve. Sanity-check against chord
                            // midpoint and fall back to IEdge.GetClosestPointOn(chordMid) if wildly displaced.
                            if (emid != null && emid.Length >= 3 && edgeKind == "other" && chord > 1e-9)
                            {
                                double cmx = (sp[0] + ep[0]) / 2.0, cmy = (sp[1] + ep[1]) / 2.0, cmz = (sp[2] + ep[2]) / 2.0;
                                double dMid = Math.Sqrt(
                                    (emid[0] - cmx) * (emid[0] - cmx) +
                                    (emid[1] - cmy) * (emid[1] - cmy) +
                                    (emid[2] - cmz) * (emid[2] - cmz));
                                if (dMid > Math.Max(chord * 3.0, 0.02))
                                {
                                    var proj = edge.GetClosestPointOn(cmx, cmy, cmz) as double[];
                                    if (proj != null && proj.Length >= 3)
                                        emid = proj;
                                    else
                                        emid = new[] { cmx, cmy, cmz };
                                }
                            }
                            if (emid != null && emid.Length >= 3)
                            {
                                ej["mid"] = new JArray { R6(emid[0]), R6(emid[1]), R6(emid[2]) };
                                midPt = emid;
                                gotEdgeMid = true;
                            }
                        }
                        catch { }
                        // v0.5.13: Compute circular arc length analytically from (start, mid, end) with 0 extra COM calls.
                        if (edgeKind == "arc" && gotEdgeMid && midPt != null && chord > 1e-9)
                        {
                            double u1x = sp[0] - midPt[0], u1y = sp[1] - midPt[1], u1z = sp[2] - midPt[2];
                            double u2x = ep[0] - midPt[0], u2y = ep[1] - midPt[1], u2z = ep[2] - midPt[2];
                            double a = Math.Sqrt(u1x * u1x + u1y * u1y + u1z * u1z);
                            double b = Math.Sqrt(u2x * u2x + u2y * u2y + u2z * u2z);
                            if (a > 1e-12 && b > 1e-12)
                            {
                                double cx = u1y * u2z - u1z * u2y;
                                double cy = u1z * u2x - u1x * u2z;
                                double cz = u1x * u2y - u1y * u2x;
                                double area2 = Math.Sqrt(cx * cx + cy * cy + cz * cz);
                                double arcLen;
                                if (area2 > 1e-12)
                                {
                                    double radius = (a * b * chord) / (2.0 * area2);
                                    double cosM = Math.Max(-1.0, Math.Min(1.0, (u1x * u2x + u1y * u2y + u1z * u2z) / (a * b)));
                                    double theta = 2.0 * (Math.PI - Math.Acos(cosM));
                                    arcLen = radius * theta;
                                }
                                else
                                {
                                    arcLen = a + b;
                                }
                                if (!double.IsNaN(arcLen) && !double.IsInfinity(arcLen) && arcLen > 0.0)
                                    ej["length"] = R6(arcLen);
                            }
                        }
                        if (!gotEdgeMid || chord <= 1e-9 || edgeKind == "arc" || ej["length"] == null)
                        {
                            var curve = edge.IGetCurve();
                            if (curve != null)
                            {
                                if (!gotEdgeMid)
                                {
                                    var mid = curve.Evaluate2(uMid, 0) as double[];
                                    if (mid != null && mid.Length >= 3)
                                    {
                                        ej["mid"] = new JArray { R6(mid[0]), R6(mid[1]), R6(mid[2]) };
                                        gotEdgeMid = true;
                                    }
                                }
                                if (chord <= 1e-9 || ej["length"] == null)
                                {
                                    try
                                    {
                                        double len = curve.GetLength3(uMin, uMax);
                                        if (len > 0.0)
                                            ej["length"] = R6(len);
                                        if (edgeKind == "circle" && len > 0.0)
                                        {
                                            ej["radius"] = R6(len / (2.0 * Math.PI));
                                            try
                                            {
                                                var cpar = curve.CircleParams as double[];
                                                if (cpar != null && cpar.Length >= 7)
                                                {
                                                    ej["center"] = new JArray(R6(cpar[0]), R6(cpar[1]), R6(cpar[2]));
                                                    ej["axis"] = new JArray(R6(cpar[3]), R6(cpar[4]), R6(cpar[5]));
                                                }
                                            }
                                            catch { }
                                        }
                                        // v0.33.3: SW2026 can report closed circular hole edges as BCURVE/SPCURVE
                                        // (edgeKind == "spline"/"other") instead of CIRCLE_TYPE. Verify geometry
                                        // with seam + midpoint + quarter-point before emitting center/radius/axis.
                                        else if (chord <= 1e-6 && len > 0.0 && (edgeKind == "spline" || edgeKind == "other") && midPt != null)
                                        {
                                            double cx = (sp[0] + midPt[0]) / 2.0;
                                            double cy = (sp[1] + midPt[1]) / 2.0;
                                            double cz = (sp[2] + midPt[2]) / 2.0;
                                            double ddx = sp[0] - midPt[0], ddy = sp[1] - midPt[1], ddz = sp[2] - midPt[2];
                                            double rad = Math.Sqrt(ddx * ddx + ddy * ddy + ddz * ddz) / 2.0;
                                            if (rad > 1e-6 && Math.Abs(len - 2.0 * Math.PI * rad) <= Math.Max(1e-4, 0.02 * len))
                                            {
                                                var qPt = edge.Evaluate2(uMin + (uMax - uMin) * 0.25, 0) as double[];
                                                if (qPt != null && qPt.Length >= 3)
                                                {
                                                    double qx = qPt[0] - cx, qy = qPt[1] - cy, qz = qPt[2] - cz;
                                                    double qRad = Math.Sqrt(qx * qx + qy * qy + qz * qz);
                                                    if (Math.Abs(qRad - rad) <= Math.Max(5e-5, 0.01 * rad))
                                                    {
                                                        ej["center"] = new JArray(R6(cx), R6(cy), R6(cz));
                                                        ej["radius"] = R6(rad);
                                                        double sx = sp[0] - cx, sy = sp[1] - cy, sz = sp[2] - cz;
                                                        double nx = sy * qz - sz * qy;
                                                        double ny = sz * qx - sx * qz;
                                                        double nz = sx * qy - sy * qx;
                                                        double nLen = Math.Sqrt(nx * nx + ny * ny + nz * nz);
                                                        if (nLen > 1e-12)
                                                            ej["axis"] = new JArray(R6(nx / nLen), R6(ny / nLen), R6(nz / nLen));
                                                    }
                                                }
                                            }
                                        }
                                    }
                                    catch { }
                                }
                                // v0.9.12: Also emit center/axis/radius for circular arcs (interrupted circles)
                                // so assembly circle anchors can match arc edges by center + radius + axis.
                                if (edgeKind == "arc")
                                {
                                    try
                                    {
                                        var cpar = curve.CircleParams as double[];
                                        if (cpar != null && cpar.Length >= 7)
                                        {
                                            ej["center"] = new JArray(R6(cpar[0]), R6(cpar[1]), R6(cpar[2]));
                                            ej["axis"] = new JArray(R6(cpar[3]), R6(cpar[4]), R6(cpar[5]));
                                            ej["radius"] = R6(cpar[6]);
                                        }
                                    }
                                    catch { }
                                }
                            }
                        }
                        if (!gotEdgeMid)
                            ej["mid"] = new JArray { R6((sp[0] + ep[0]) / 2.0), R6((sp[1] + ep[1]) / 2.0), R6((sp[2] + ep[2]) / 2.0) };
                    }
                }
            }
            catch { }
            return ej;
        }

        // Single-face JSON (planar flag + normal/area/representative point for planar faces) — the shared
        // reader behind both ReadFaces and get_selection. `idx` is the face's stable index.
        private JObject BuildFaceJson(IFace2 face, int idx)
        {
            var fj = new JObject();
            fj["i"] = idx;
            try
            {
                var surf = face.IGetSurface();
                bool planar = surf != null && surf.IsPlane();
                fj["planar"] = planar;
                // v0.17.4 (M3): Emit uniform surface_kind + surface_type_code on every face (faces & loops).
                if (surf != null)
                {
                    try
                    {
                        int stCode = surf.Identity();
                        fj["surface_kind"] = SurfaceKindFromIdentity(stCode);
                        fj["surface_type_code"] = stCode;
                    }
                    catch { }
                }
                try { fj["area"] = Math.Round(face.GetArea(), Math.Max(9, _analysisPrecision)); } catch { }
                try
                {
                    var fbox = face.GetBox() as double[];
                    if (fbox != null && fbox.Length >= 6)
                    {
                        fj["bbox"] = new JArray
                        {
                            R6(fbox[0]), R6(fbox[1]), R6(fbox[2]),
                            R6(fbox[3]), R6(fbox[4]), R6(fbox[5])
                        };
                    }
                }
                catch { }
                if (planar)
                {
                    fj["kind"] = "plane";
                    // Plane normal (model space) — the sketch-plane direction for on_face.
                    var n = face.Normal as double[];
                    if (n != null && n.Length >= 3)
                        fj["normal"] = new JArray { R6(n[0]), R6(n[1]), R6(n[2]) };
                    // A representative point ON the plane (UV-mid of the trimmed face). Informational —
                    // selection is by index, so this need not be strictly inside a face with holes.
                    double[] planePoint = null;
                    var uv = face.GetUVBounds() as double[];
                    if (uv != null && uv.Length >= 4)
                    {
                        var pt = surf.Evaluate((uv[0] + uv[1]) / 2.0, (uv[2] + uv[3]) / 2.0, 0, 0) as double[];
                        if (pt != null && pt.Length >= 3)
                        {
                            planePoint = pt;
                            fj["point"] = new JArray { R6(pt[0]), R6(pt[1]), R6(pt[2]) };
                        }
                    }
                    // Plane equation n·x=d. Compute from RAW normal + RAW on-plane point, then round
                    // once at the configured precision; do not derive d from separately rounded fields.
                    if (n != null && n.Length >= 3 && planePoint != null)
                        fj["d"] = R6(n[0] * planePoint[0] + n[1] * planePoint[1] + n[2] * planePoint[2]);
                    // v0.17.3: Raw underlying ISurface.PlaneParams normal (un-flipped Parasolid surface
                    // parameterization vector, distinct from outward face.Normal) for compare_parts flip diagnostics.
                    try
                    {
                        var pp = surf.PlaneParams as double[];
                        if (pp == null && surf.PlaneParams is object[] ppo)
                            pp = Array.ConvertAll(ppo, o => (double)o);
                        if (pp != null && pp.Length >= 3)
                            fj["surface_normal_raw"] = new JArray { R6(pp[0]), R6(pp[1]), R6(pp[2]) };
                    }
                    catch { }
                }
                else if (surf != null)
                {
                    // Non-planar faces: report the surface KIND + matching geometry (Phase B —
                    // a concentric mate's anchor is a CYLINDRICAL face; the resolver matches it
                    // by axis + radius). CylinderParams layout: [0..2]=origin, [3..5]=axis
                    // (unit), [6]=radius. All faces also get a representative on-surface point.
                    try
                    {
                        if (surf.IsCylinder())
                        {
                            fj["kind"] = "cylinder";
                            var cp2 = surf.CylinderParams as double[];
                            if (cp2 == null && surf.CylinderParams is object[] cpo)
                                cp2 = Array.ConvertAll(cpo, o => (double)o);
                            if (cp2 != null && cp2.Length >= 7)
                            {
                                fj["origin"] = new JArray { R6(cp2[0]), R6(cp2[1]), R6(cp2[2]) };
                                fj["axis"] = new JArray { R6(cp2[3]), R6(cp2[4]), R6(cp2[5]) };
                                fj["radius"] = R6(cp2[6]);
                            }
                        }
                        else if (surf.IsCone())
                        {
                            fj["kind"] = "cone";
                            try
                            {
                                var cn = surf.ConeParams as double[];
                                if (cn == null && surf.ConeParams is object[] cno)
                                    cn = Array.ConvertAll(cno, o => (double)o);
                                if (cn != null && cn.Length >= 8)
                                {
                                    fj["origin"] = new JArray { R6(cn[0]), R6(cn[1]), R6(cn[2]) };
                                    fj["axis"] = new JArray { R6(cn[3]), R6(cn[4]), R6(cn[5]) };
                                    fj["radius"] = R6(cn[6]);
                                    fj["half_angle"] = R6(cn[7]);
                                }
                            }
                            catch { }
                        }
                        else if (surf.IsTorus())
                        {
                            fj["kind"] = "torus";
                            try
                            {
                                var tp = surf.TorusParams as double[];
                                if (tp == null && surf.TorusParams is object[] tpo)
                                    tp = Array.ConvertAll(tpo, o => (double)o);
                                if (tp != null && tp.Length >= 8)
                                {
                                    fj["center"] = new JArray { R6(tp[0]), R6(tp[1]), R6(tp[2]) };
                                    fj["axis"] = new JArray { R6(tp[3]), R6(tp[4]), R6(tp[5]) };
                                    fj["major_radius"] = R6(tp[6]);
                                    fj["minor_radius"] = R6(tp[7]);
                                }
                            }
                            catch { }
                        }
                        else if (surf.IsSphere())
                        {
                            fj["kind"] = "sphere";
                            try
                            {
                                var sp = surf.SphereParams as double[];
                                if (sp == null && surf.SphereParams is object[] spo)
                                    sp = Array.ConvertAll(spo, o => (double)o);
                                if (sp != null && sp.Length >= 4)
                                {
                                    fj["center"] = new JArray { R6(sp[0]), R6(sp[1]), R6(sp[2]) };
                                    fj["radius"] = R6(sp[3]);
                                }
                            }
                            catch { }
                        }
                        var uv2 = face.GetUVBounds() as double[];
                        if (uv2 != null && uv2.Length >= 4)
                        {
                            double uMid = (uv2[0] + uv2[1]) / 2.0;
                            double vMid = (uv2[2] + uv2[3]) / 2.0;
                            var pt2 = surf.Evaluate(uMid, vMid, 0, 0) as double[];
                            if (pt2 != null && pt2.Length >= 3)
                            {
                                fj["point"] = new JArray { R6(pt2[0]), R6(pt2[1]), R6(pt2[2]) };
                                if (pt2.Length >= 6)
                                {
                                    double nl = Math.Sqrt(pt2[3] * pt2[3] + pt2[4] * pt2[4] + pt2[5] * pt2[5]);
                                    if (nl > 1e-12)
                                    {
                                        double sgn = face.FaceInSurfaceSense() ? -1.0 : 1.0;
                                        fj["normal"] = new JArray { R6(sgn * pt2[3] / nl), R6(sgn * pt2[4] / nl), R6(sgn * pt2[5] / nl) };
                                    }
                                }
                            }
                        }
                    }
                    catch { }
                }
            }
            catch { }
            return fj;
        }

        // v0.7.0: Immutable per-(document, stateVersion, updateStamp, precision) cache for full ReadEdges
        // dumps so repeated reads on unchanged 800-edge parts return in milliseconds instead of minutes.
        private static string _edgesCacheKey = null;
        private static JArray _edgesCacheArr = null;
        private static int _edgesCacheTotal = 0;

        private JObject ReadEdges(IPartDoc partDoc, double[] near = null, int k = 0, double[] axis = null, int offset = 0, int limit = 0)
        {
            var root = new JObject();
            var edgesArr = new JArray();
            int idx = 0;
            bool paged = near == null && (offset > 0 || limit > 0);
            int endIdx = limit > 0 ? offset + limit : int.MaxValue;
            var swTotal = System.Diagnostics.Stopwatch.StartNew();

            string cacheKey = null;
            try
            {
                var md = partDoc as IModelDoc2;
                if (md != null)
                    cacheKey = $"{md.GetTitle()}|{_guard.GetCurrentStateVersion()}|{md.GetUpdateStamp()}|{_analysisPrecision}";
            }
            catch { }

            bool cacheHit = false;
            if (cacheKey != null && cacheKey == _edgesCacheKey && _edgesCacheArr != null)
            {
                cacheHit = true;
                idx = _edgesCacheTotal;
                if (paged)
                {
                    int stop = Math.Min(_edgesCacheArr.Count, endIdx);
                    for (int ci = offset; ci < stop; ci++)
                        edgesArr.Add(_edgesCacheArr[ci].DeepClone());
                }
                else
                {
                    edgesArr = (JArray)_edgesCacheArr.DeepClone();
                }
            }
            else
            {
                object[] bodies = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                // v0.16.1 + v0.27.0: Always enumerate swSolidBody THEN swSheetBody so hybrid solid+surface parts
                // (e.g. parts with both solid bosses and surface shells) expose ALL sheet edges with index parity
                // matching CollectPartEdges / surface_fill / surface_boundary / add_edge_feature.
                var edgeBodiesList = new List<IBody2>();
                foreach (int btE in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                {
                    var bArrE = partDoc.GetBodies2(btE, true) as object[];
                    if (bArrE == null) continue;
                    foreach (var bo in bArrE)
                        if (bo is IBody2 bb) edgeBodiesList.Add(bb);
                }
                foreach (var body in edgeBodiesList)
                {
                    object[] edges = body.GetEdges() as object[];
                    if (edges == null) continue;
                    foreach (var e in edges)
                    {
                        var edge = e as IEdge;
                        if (edge == null) continue;
                        if (!paged || (idx >= offset && idx < endIdx))
                            edgesArr.Add(BuildEdgeJson(edge, idx));
                        idx++;
                    }
                }
                if (!paged && cacheKey != null)
                {
                    _edgesCacheKey = cacheKey;
                    _edgesCacheArr = (JArray)edgesArr.DeepClone();
                    _edgesCacheTotal = idx;
                }
            }
            swTotal.Stop();
            ExecLog.Write($"ReadEdges: returned={edgesArr.Count} total={idx} elapsed={swTotal.ElapsedMilliseconds}ms cache_hit={cacheHit} near={(near != null)} k={k} offset={offset} limit={limit}");
            int totalCount = idx;

            if (near != null)
            {
                var filtered = NarrowByNear(edgesArr, near, k, axis, "mid",
                    (ej) => EdgeChordDir(ej));
                root["edge_count"] = filtered.Count;
                root["total_edge_count"] = totalCount;
                root["near"] = new JArray { R6(near[0]), R6(near[1]), R6(near[2]) };
                if (k > 0) root["k"] = k;
                if (axis != null) root["axis"] = new JArray { R6(axis[0]), R6(axis[1]), R6(axis[2]) };
                root["edges"] = filtered;
                return root;
            }
            root["edge_count"] = edgesArr.Count;
            if (paged)
            {
                bool hasMore = (offset + edgesArr.Count) < totalCount;
                root["total_edge_count"] = totalCount;
                root["offset"] = offset;
                if (limit > 0) root["limit"] = limit;
                root["has_more"] = hasMore;
                if (hasMore)
                {
                    int nextOff = offset + edgesArr.Count;
                    int nextLim = limit > 0 ? limit : edgesArr.Count;
                    root["next_offset"] = nextOff;
                    root["pagination_hint"] = $"Pass offset={nextOff}, limit={nextLim} to fetch the next page.";
                }
            }
            else if (totalCount > 500)
            {
                root["large_model_hint"] = $"Returned all {totalCount} items; pass near=[x,y,z] (with k) or offset/limit pagination on large models to reduce payload size.";
            }
            root["edges"] = edgesArr;
            return root;
        }

        // v0.8.2: Immutable per-(document, stateVersion, updateStamp, precision) cache for full ReadFaces
        // dumps so repeated reads on unchanged 500-800+ face parts return in milliseconds.
        private static string _facesCacheKey = null;
        private static JArray _facesCacheArr = null;
        private static int _facesCacheTotal = 0;

        private JObject ReadFaces(IPartDoc partDoc, double[] near = null, int k = 0, double[] axis = null, int offset = 0, int limit = 0)
        {
            var root = new JObject();
            var facesArr = new JArray();
            int idx = 0;
            bool paged = near == null && (offset > 0 || limit > 0);
            int endIdx = limit > 0 ? offset + limit : int.MaxValue;
            var swTotal = System.Diagnostics.Stopwatch.StartNew();

            string cacheKey = null;
            try
            {
                var md = partDoc as IModelDoc2;
                if (md != null)
                    cacheKey = $"{md.GetTitle()}|{_guard.GetCurrentStateVersion()}|{md.GetUpdateStamp()}|{_analysisPrecision}";
            }
            catch { }

            bool cacheHit = false;
            if (cacheKey != null && cacheKey == _facesCacheKey && _facesCacheArr != null)
            {
                cacheHit = true;
                idx = _facesCacheTotal;
                if (paged)
                {
                    int stop = Math.Min(_facesCacheArr.Count, endIdx);
                    for (int ci = offset; ci < stop; ci++)
                        facesArr.Add(_facesCacheArr[ci].DeepClone());
                }
                else
                {
                    facesArr = (JArray)_facesCacheArr.DeepClone();
                }
            }
            else
            {
                // v0.16.1 + v0.27.0: Always enumerate swSolidBody THEN swSheetBody so hybrid solid+surface parts
                // expose BOTH solid faces (0..Ns-1) and sheet faces (Ns..Ns+Nsh-1), matching surface_offset /
                // move_face / delete_face / draft / face_fillet face_indices parity!
                var faceBodiesList = new List<IBody2>();
                foreach (int btF in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                {
                    var bArrF = partDoc.GetBodies2(btF, true) as object[];
                    if (bArrF == null) continue;
                    foreach (var bo in bArrF)
                        if (bo is IBody2 bb) faceBodiesList.Add(bb);
                }
                foreach (var body in faceBodiesList)
                {
                    object[] faces = body.GetFaces() as object[];
                    if (faces == null) continue;
                    foreach (var f in faces)
                    {
                        var face = f as IFace2;
                        if (face == null) continue;
                        if (!paged || (idx >= offset && idx < endIdx))
                            facesArr.Add(BuildFaceJson(face, idx));
                        idx++;
                    }
                }
                if (!paged && cacheKey != null)
                {
                    _facesCacheKey = cacheKey;
                    _facesCacheArr = (JArray)facesArr.DeepClone();
                    _facesCacheTotal = idx;
                }
            }
            swTotal.Stop();
            ExecLog.Write($"ReadFaces: returned={facesArr.Count} total={idx} elapsed={swTotal.ElapsedMilliseconds}ms cache_hit={cacheHit} near={(near != null)} k={k} offset={offset} limit={limit}");
            int totalCount = idx;

            if (near != null)
            {
                var filtered = NarrowByNear(facesArr, near, k, axis, "point",
                    (fj) => (fj["normal"] as JArray) != null
                        ? new[] { fj["normal"][0].Value<double>(), fj["normal"][1].Value<double>(), fj["normal"][2].Value<double>() }
                        : null);
                foreach (var tok in filtered)
                {
                    if (tok is JObject fo && fo["bbox"] is JArray bb && bb.Count >= 6)
                    {
                        double dx = Math.Max(Math.Max(bb[0].Value<double>() - near[0], 0.0), near[0] - bb[3].Value<double>());
                        double dy = Math.Max(Math.Max(bb[1].Value<double>() - near[1], 0.0), near[1] - bb[4].Value<double>());
                        double dz = Math.Max(Math.Max(bb[2].Value<double>() - near[2], 0.0), near[2] - bb[5].Value<double>());
                        fo["finite_dist"] = R6(Math.Sqrt(dx * dx + dy * dy + dz * dz));
                    }
                }
                root["face_count"] = filtered.Count;
                root["total_face_count"] = totalCount;
                root["near"] = new JArray { R6(near[0]), R6(near[1]), R6(near[2]) };
                if (k > 0) root["k"] = k;
                if (axis != null) root["axis"] = new JArray { R6(axis[0]), R6(axis[1]), R6(axis[2]) };
                root["faces"] = filtered;
                return root;
            }
            root["face_count"] = facesArr.Count;
            if (paged)
            {
                bool hasMore = (offset + facesArr.Count) < totalCount;
                root["total_face_count"] = totalCount;
                root["offset"] = offset;
                if (limit > 0) root["limit"] = limit;
                root["has_more"] = hasMore;
                if (hasMore)
                {
                    int nextOff = offset + facesArr.Count;
                    int nextLim = limit > 0 ? limit : facesArr.Count;
                    root["next_offset"] = nextOff;
                    root["pagination_hint"] = $"Pass offset={nextOff}, limit={nextLim} to fetch the next page.";
                }
            }
            else if (totalCount > 500)
            {
                root["large_model_hint"] = $"Returned all {totalCount} items; pass near=[x,y,z] (with k) or offset/limit pagination on large models to reduce payload size.";
            }
            root["faces"] = facesArr;
            return root;
        }

        // v0.11.0: High-speed B-rep Face -> Loop (is_outer) -> Edge extraction in a single STA COM pass.
        // Feeds 2.5D dumb-solid / SavedExtBody / SplitBody featurization without per-face Python roundtrips.
        private JObject ReadFaceLoops(IPartDoc partDoc, int offset = 0, int limit = 0)
        {
            var swTotal = System.Diagnostics.Stopwatch.StartNew();
            const long SoftBudgetMs = 60000;
            var root = new JObject();
            var facesArr = new JArray();

            object[] bodies = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
            int totalFaces = 0;
            if (bodies != null)
            {
                foreach (var b in bodies)
                {
                    var body = b as IBody2;
                    if (body != null) totalFaces += body.GetFaceCount();
                }
            }

            int idx = 0;
            int bidx = 0;
            bool budgetExceeded = false;
            if (bodies != null)
            {
                foreach (var b in bodies)
                {
                    if (budgetExceeded || (limit > 0 && facesArr.Count >= limit)) break;
                    var body = b as IBody2;
                    if (body == null) continue;
                    int curBodyIdx = bidx++;
                    object[] faces = body.GetFaces() as object[];
                    if (faces == null) continue;
                    foreach (var f in faces)
                    {
                        var face = f as IFace2;
                        if (face == null) continue;
                        int curIdx = idx++;
                        if (curIdx < offset) continue;
                        if (limit > 0 && facesArr.Count >= limit) break;
                        if (facesArr.Count > 0 && swTotal.ElapsedMilliseconds >= SoftBudgetMs)
                        {
                            budgetExceeded = true;
                            break;
                        }

                        var fj = BuildFaceJson(face, curIdx);
                        fj["body_index"] = curBodyIdx;
                        var loopsArr = new JArray();
                        try
                        {
                            object[] loops = face.GetLoops() as object[];
                            if (loops != null)
                            {
                                foreach (var lo in loops)
                                {
                                    var loop = lo as ILoop2;
                                    if (loop == null) continue;
                                    bool isOuter = false;
                                    try { isOuter = loop.IsOuter(); } catch { }
                                    var edgesArr = new JArray();
                                    try
                                    {
                                        object[] loopEdges = loop.GetEdges() as object[];
                                        if (loopEdges != null)
                                        {
                                            int eidx = 0;
                                            foreach (var eo in loopEdges)
                                            {
                                                var edge = eo as IEdge;
                                                if (edge == null) continue;
                                                edgesArr.Add(BuildEdgeJson(edge, eidx++));
                                            }
                                        }
                                    }
                                    catch { }
                                    loopsArr.Add(new JObject
                                    {
                                        ["is_outer"] = isOuter,
                                        ["edge_count"] = edgesArr.Count,
                                        ["edges"] = edgesArr
                                    });
                                }
                            }
                        }
                        catch { }
                        fj["loop_count"] = loopsArr.Count;
                        fj["loops"] = loopsArr;
                        facesArr.Add(fj);
                    }
                }
            }

            swTotal.Stop();
            int nextOffset = offset + facesArr.Count;
            bool hasMore = nextOffset < totalFaces;
            ExecLog.Write($"ReadFaceLoops: returned={facesArr.Count} total={totalFaces} elapsed={swTotal.ElapsedMilliseconds}ms offset={offset} limit={limit} budget_exceeded={budgetExceeded}");

            root["face_count"] = facesArr.Count;
            root["total_face_count"] = totalFaces;
            root["offset"] = offset;
            if (limit > 0) root["limit"] = limit;
            root["has_more"] = hasMore;
            if (budgetExceeded)
            {
                root["budget_exceeded"] = true;
                root["next_offset"] = nextOffset;
            }
            root["elapsed_ms"] = swTotal.ElapsedMilliseconds;
            root["faces"] = facesArr;
            return root;
        }

        // ------------------------------------------------------------------
        // Batch-1 Task-3 — targeted near/k narrowing (shared by edges + faces).
        // ------------------------------------------------------------------

        // Parse a "[x,y,z]" JSON-string param (the ADR-022 array-param idiom) into a double[3]; null/blank →
        // null (= "not requested"), which the readers treat as the full-dump path.
        private static double[] ParseVec3(string s)
        {
            if (string.IsNullOrWhiteSpace(s)) return null;
            try
            {
                var tok = JToken.Parse(s) as JArray;
                if (tok == null || tok.Count < 3) return null;
                return new[] { tok[0].Value<double>(), tok[1].Value<double>(), tok[2].Value<double>() };
            }
            catch { return null; }
        }

        // Chord direction (unit) of an edge JSON built by BuildEdgeJson (start→end); null if degenerate.
        private static double[] EdgeChordDir(JObject ej)
        {
            var s = ej["start"] as JArray; var e = ej["end"] as JArray;
            if (s == null || e == null) return null;
            double dx = e[0].Value<double>() - s[0].Value<double>();
            double dy = e[1].Value<double>() - s[1].Value<double>();
            double dz = e[2].Value<double>() - s[2].Value<double>();
            double L = Math.Sqrt(dx * dx + dy * dy + dz * dz);
            if (L < 1e-9) return null;
            return new[] { dx / L, dy / L, dz / L };
        }

        // Keep the k entries of `items` nearest (Euclidean) to `near` — measured from each item's
        // representative point (`ptKey` = "mid" for edges, "point" for faces). Optional `axis`: keep only
        // items whose direction (dirOf) is ~parallel to axis (|dot| ≥ 0.999), so e.g. "the nearest face on
        // a +Z-normal plane" is one call. k ≤ 0 ⇒ no count cap (all that pass the axis filter, sorted by
        // distance). Items with no representative point are dropped (can't be ranked). The returned JObjects
        // are the SAME objects (stable `i` preserved), each annotated with `dist` (meters, R6).
        private static JArray NarrowByNear(JArray items, double[] near, int k, double[] axis,
            string ptKey, Func<JObject, double[]> dirOf)
        {
            double[] axisN = null;
            if (axis != null)
            {
                double al = Math.Sqrt(axis[0] * axis[0] + axis[1] * axis[1] + axis[2] * axis[2]);
                if (al > 1e-9) axisN = new[] { axis[0] / al, axis[1] / al, axis[2] / al };
            }
            var scored = new List<KeyValuePair<double, JObject>>();
            foreach (var it in items)
            {
                var jo = it as JObject;
                if (jo == null) continue;
                var pt = jo[ptKey] as JArray;
                if (pt == null || pt.Count < 3) continue;
                if (axisN != null)
                {
                    var dir = dirOf(jo);
                    if (dir == null) continue;
                    double dot = Math.Abs(dir[0] * axisN[0] + dir[1] * axisN[1] + dir[2] * axisN[2]);
                    if (dot < 0.999) continue;
                }
                double dx = pt[0].Value<double>() - near[0];
                double dy = pt[1].Value<double>() - near[1];
                double dz = pt[2].Value<double>() - near[2];
                double dist = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                jo["dist"] = R6(dist);
                scored.Add(new KeyValuePair<double, JObject>(dist, jo));
            }
            scored.Sort((a, b) => a.Key.CompareTo(b.Key));
            var outArr = new JArray();
            int limit = k > 0 ? Math.Min(k, scored.Count) : scored.Count;
            for (int i = 0; i < limit; i++) outArr.Add(scored[i].Value);
            return outArr;
        }

        // ------------------------------------------------------------------
        // feature_map — rollback-bar geometry attribution (analysis_type='feature_map')
        // ------------------------------------------------------------------

        // Feature types that can never alter SOLID geometry: they appear in the map for tree coverage
        // but get no rollback stop / snapshot (a full topology snapshot per sketch or ref plane would
        // pay real COM cost for a guaranteed-empty delta).
        private static readonly HashSet<string> NonSolidFeatureTypes = new HashSet<string>
        {
            "ProfileFeature", "3DProfileFeature", "RefPlane", "RefAxis", "RefPoint", "CoordSys",
            "OriginProfileFeature",
            // The SheetMetal DEFINITION feature (thickness/radius container): it builds no geometry
            // itself, and live on 4-1 EditRollback(ToAfterFeature, "Sheet-Metal1") JUMPED THE BAR TO
            // THE END (the stop showed the full final body and Base-Flange1 then diffed NEGATIVE).
            // Skipping it attributes the blank correctly to SMBaseFlange.
            "SheetMetal"
        };

        // 1µm — a rollback stop REPLAYS the same history, so surviving geometry matches to double
        // precision; the tolerance only needs to sit far below feature scale (same grid as R6).
        private const double MapTol = 1e-6;

        private sealed class EdgeSnap
        {
            public double[] Start, End, Mid;
            public double Len;      // chord (open) / circumference (closed) — identity + size hint
            public string Kind;     // line | circle | arc | other
            public double? Radius;  // circle edges only
            public double[] Center; // circle edges only
            public bool Matched;
        }

        private sealed class FaceSnap
        {
            public bool Planar;
            public double[] Normal; // planar faces only
            public double[] Point;  // representative on-surface point (UV mid)
            public double Area;
            public bool Matched;
        }

        private static bool PtEq(double[] a, double[] b)
        {
            return a != null && b != null
                && Math.Abs(a[0] - b[0]) <= MapTol
                && Math.Abs(a[1] - b[1]) <= MapTol
                && Math.Abs(a[2] - b[2]) <= MapTol;
        }

        private static JArray Pt6(double[] a) { return new JArray { R6(a[0]), R6(a[1]), R6(a[2]) }; }

        // Snapshot every solid body's edges/faces at the CURRENT rollback stop. Same enumeration the
        // shared readers walk (GetBodies2(swSolidBody,true) → GetEdges()/GetFaces()); open-edge midpoints
        // stay off the IGetCurve path (ADR-030). counts = {faces, edges, vertices} (authoritative, from
        // the body counters, so the delta is right even if an exotic face yields no representative point).
        private static readonly HashSet<string> EdgeConsumingFeatureTypes = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            "Fillet", "RoundFillet", "VarFillet", "Chamfer", "EdgeFlange", "Hem",
        };

        private static List<IBody2> GetSolidAndSheetBodies(IPartDoc partDoc)
        {
            var list = new List<IBody2>();
            if (partDoc == null) return list;
            foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
            {
                object[] bodies = partDoc.GetBodies2(bt, true) as object[];
                if (bodies == null) continue;
                foreach (var b in bodies)
                {
                    if (b is IBody2 body) list.Add(body);
                }
            }
            return list;
        }

        private static void ReadBodyCounts(IPartDoc partDoc, int[] counts)
        {
            // Wave S5-C (v0.15.2): Count both solid AND sheet bodies so feature_map tracks pure-surface chains.
            foreach (var body in GetSolidAndSheetBodies(partDoc))
            {
                counts[0] += body.GetFaceCount();
                counts[1] += body.GetEdgeCount();
                counts[2] += body.GetVertexCount();
            }
        }

        private static bool SnapshotTopology(IPartDoc partDoc, List<EdgeSnap> edges, List<FaceSnap> faces, int[] counts,
            bool includeEdges = true, bool includeFaces = false,
            System.Diagnostics.Stopwatch swBudget = null, long budgetMs = 0)
        {
            var bodies = GetSolidAndSheetBodies(partDoc);
            if (bodies.Count == 0) return true;
            foreach (var body in bodies)
            {
                if (swBudget != null && budgetMs > 0 && swBudget.ElapsedMilliseconds >= budgetMs) return false;
                counts[0] += body.GetFaceCount();
                counts[1] += body.GetEdgeCount();
                counts[2] += body.GetVertexCount();

                if (includeEdges)
                {
                object[] es = body.GetEdges() as object[];
                if (es != null)
                {
                    int eIter = 0;
                    foreach (var e in es)
                    {
                        if ((++eIter & 15) == 0 && swBudget != null && budgetMs > 0 && swBudget.ElapsedMilliseconds >= budgetMs)
                            return false;
                        var edge = e as IEdge;
                        if (edge == null) continue;
                        var cp = edge.GetCurveParams2() as double[];
                        if (cp == null || cp.Length < 8) continue;
                        var snap = new EdgeSnap
                        {
                            Start = new[] { cp[0], cp[1], cp[2] },
                            End = new[] { cp[3], cp[4], cp[5] }
                        };
                        double dx = cp[0] - cp[3], dy = cp[1] - cp[4], dz = cp[2] - cp[5];
                        double chord = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                        double du = Math.Abs(cp[7] - cp[6]);
                        // v0.8.8: SolidWorks parameterizes line edges by arc length (meters).
                        // When chord > 0 and |du - chord| < 1e-6, it is a straight line — skip Evaluate2,
                        // IGetCurve, IsLine, IsCircle completely (1 COM call instead of 5!).
                        if (chord > 1e-9 && Math.Abs(du - chord) < 1e-6)
                        {
                            snap.Len = chord;
                            snap.Mid = new[] { (cp[0] + cp[3]) / 2.0, (cp[1] + cp[4]) / 2.0, (cp[2] + cp[5]) / 2.0 };
                            snap.Kind = "line";
                            edges.Add(snap);
                            continue;
                        }
                        try
                        {
                            var mid = edge.Evaluate2((cp[6] + cp[7]) / 2.0, 0) as double[];
                            if (mid != null && mid.Length >= 3) snap.Mid = new[] { mid[0], mid[1], mid[2] };
                        }
                        catch { }
                        if (chord > 1e-9)
                        {
                            snap.Len = chord;
                            double mx = (cp[0] + cp[3]) / 2.0, my = (cp[1] + cp[4]) / 2.0, mz = (cp[2] + cp[5]) / 2.0;
                            if (snap.Mid == null)
                            {
                                snap.Mid = new[] { mx, my, mz };
                            }
                            else
                            {
                                // v0.8.8: Zero-COM straight-line classification — if parametric midpoint coincides
                                // with chord midpoint, the edge is a line (skips IGetCurve + IsLine + IsCircle).
                                double mdx = snap.Mid[0] - mx, mdy = snap.Mid[1] - my, mdz = snap.Mid[2] - mz;
                                if (mdx * mdx + mdy * mdy + mdz * mdz < 1e-16)
                                    snap.Kind = "line";
                            }
                        }
                        else
                        {
                            var curve = edge.IGetCurve();
                            if (curve != null)
                            {
                                if (snap.Mid == null)
                                {
                                    var mid = curve.Evaluate2((cp[6] + cp[7]) / 2.0, 0) as double[];
                                    if (mid != null && mid.Length >= 3) snap.Mid = new[] { mid[0], mid[1], mid[2] };
                                }
                                try
                                {
                                    if (curve.IsCircle())
                                    {
                                        snap.Kind = "circle";
                                        var cpar = curve.CircleParams as double[];
                                        if (cpar != null && cpar.Length >= 7)
                                        {
                                            snap.Center = new[] { cpar[0], cpar[1], cpar[2] };
                                            snap.Radius = cpar[6];
                                            snap.Len = 2.0 * Math.PI * cpar[6];
                                        }
                                    }
                                    else
                                    {
                                        snap.Kind = "other";
                                        try { snap.Len = curve.GetLength3(cp[6], cp[7]); } catch { }
                                    }
                                }
                                catch { }
                            }
                            if (snap.Mid == null) snap.Mid = snap.Start;
                        }
                        if (snap.Kind == null)
                        {
                            try
                            {
                                var c = edge.IGetCurve();
                                if (c != null && c.IsLine()) snap.Kind = "line";
                                else if (c != null && c.IsCircle())
                                {
                                    snap.Kind = "arc";
                                    var cpar = c.CircleParams as double[];
                                    if (cpar != null && cpar.Length >= 7)
                                    {
                                        snap.Center = new[] { cpar[0], cpar[1], cpar[2] };
                                        snap.Radius = cpar[6];
                                    }
                                }
                                else snap.Kind = "other";
                            }
                            catch { snap.Kind = "other"; }
                        }
                        edges.Add(snap);
                    }
                }
                }

                if (includeFaces)
                {
                object[] fs = body.GetFaces() as object[];
                if (fs != null)
                    foreach (var f in fs)
                    {
                        var face = f as IFace2;
                        if (face == null) continue;
                        var fsnap = new FaceSnap();
                        try
                        {
                            var surf = face.IGetSurface();
                            fsnap.Planar = surf != null && surf.IsPlane();
                            try { fsnap.Area = face.GetArea(); } catch { }
                            if (fsnap.Planar)
                            {
                                // v0.8.8: 1 COM call (PlaneParams = [nx,ny,nz,px,py,pz]) instead of Normal + GetUVBounds + Evaluate (3 calls).
                                var pp = surf.PlaneParams as double[];
                                if (pp != null && pp.Length >= 6)
                                {
                                    fsnap.Normal = new[] { pp[0], pp[1], pp[2] };
                                    fsnap.Point = new[] { pp[3], pp[4], pp[5] };
                                }
                                else
                                {
                                    var n = face.Normal as double[];
                                    if (n != null && n.Length >= 3) fsnap.Normal = new[] { n[0], n[1], n[2] };
                                }
                            }
                            if (fsnap.Point == null)
                            {
                                var uv = face.GetUVBounds() as double[];
                                if (surf != null && uv != null && uv.Length >= 4)
                                {
                                    var pt = surf.Evaluate((uv[0] + uv[1]) / 2.0, (uv[2] + uv[3]) / 2.0, 0, 0) as double[];
                                    if (pt != null && pt.Length >= 3) fsnap.Point = new[] { pt[0], pt[1], pt[2] };
                                }
                            }
                        }
                        catch { }
                        if (fsnap.Point != null) faces.Add(fsnap);
                    }
                }
            }
            return true;
        }

        // Geometric diff between two rollback stops — matching is by GEOMETRY (midpoints / planes),
        // never by index: SolidWorks renumbers faces/edges at every stop. Adds consumed_edges /
        // created_faces to the entry (only when non-empty — keeps the map compact).
        private void DiffTopology(List<EdgeSnap> prevE, List<FaceSnap> prevF,
            List<EdgeSnap> curE, List<FaceSnap> curF, JObject entry)
        {
            // The prev snapshot was the CUR snapshot of the previous diff, so its Matched flags are
            // stale — an edge that survived step N would silently skip the consumed check at step N+1
            // (live-caught: both of level-2-2's chamfers reported no consumed edge). Reset them all.
            foreach (var pe in prevE) pe.Matched = false;
            foreach (var pf in prevF) pf.Matched = false;

            // Edge pass 1 — identical edges (same midpoint AND length) survive unchanged.
            foreach (var pe in prevE)
                foreach (var ce in curE)
                {
                    if (ce.Matched) continue;
                    if (PtEq(pe.Mid, ce.Mid) && Math.Abs(pe.Len - ce.Len) <= MapTol)
                    { pe.Matched = ce.Matched = true; break; }
                }

            // An unmatched previous edge whose BOTH endpoints are gone was CONSUMED (the fillet/chamfer
            // target). If an endpoint survives, the feature merely TRIMMED/extended the edge (e.g. the
            // neighbours of a filleted corner — their midpoints move by r/2, far beyond tolerance) and
            // it is NOT reported: that separation is what keeps consumed_edges a clean anchor list.
            var consumed = new JArray();
            foreach (var pe in prevE)
            {
                if (pe.Matched) continue;
                bool startSurvives = false, endSurvives = false;
                foreach (var ce in curE)
                {
                    if (!startSurvives && (PtEq(pe.Start, ce.Start) || PtEq(pe.Start, ce.End))) startSurvives = true;
                    if (!endSurvives && (PtEq(pe.End, ce.Start) || PtEq(pe.End, ce.End))) endSurvives = true;
                    if (startSurvives && endSurvives) break;
                }
                if (!startSurvives && !endSurvives)
                {
                    var ceObj = new JObject { ["mid"] = Pt6(pe.Mid), ["len"] = R6(pe.Len) };
                    if (!string.IsNullOrEmpty(pe.Kind)) ceObj["kind"] = pe.Kind;
                    if (pe.Radius.HasValue) ceObj["radius"] = R6(pe.Radius.Value);
                    if (pe.Center != null) ceObj["center"] = Pt6(pe.Center);
                    consumed.Add(ceObj);
                }
            }
            if (consumed.Count > 0) entry["consumed_edges"] = consumed;

            // Face pass 1 — identical faces (same representative point AND area).
            foreach (var pf in prevF)
                foreach (var cf in curF)
                {
                    if (cf.Matched) continue;
                    if (PtEq(pf.Point, cf.Point)
                        && Math.Abs(pf.Area - cf.Area) <= 1e-9 + 1e-6 * Math.Max(pf.Area, cf.Area))
                    { pf.Matched = cf.Matched = true; break; }
                }

            // Face pass 2 — surviving PLANES: an unmatched current planar face lying on a plane that
            // already existed is a TRIMMED/extended face (its UV-mid representative point moves with the
            // trim), not a new surface. Only genuinely NEW surfaces are reported as created. (A trimmed
            // NON-planar face can still reappear here — known noise, the anchors come from consumed_edges.)
            var created = new JArray();
            foreach (var cf in curF)
            {
                if (cf.Matched) continue;
                bool onExistingPlane = false;
                if (cf.Planar && cf.Normal != null)
                {
                    foreach (var pf in prevF)
                    {
                        if (!pf.Planar || pf.Normal == null) continue;
                        double dot = pf.Normal[0] * cf.Normal[0] + pf.Normal[1] * cf.Normal[1] + pf.Normal[2] * cf.Normal[2];
                        if (dot < 1.0 - 1e-6) continue; // must be parallel, SAME sign
                        double d = (pf.Point[0] - cf.Point[0]) * cf.Normal[0]
                                 + (pf.Point[1] - cf.Point[1]) * cf.Normal[1]
                                 + (pf.Point[2] - cf.Point[2]) * cf.Normal[2];
                        if (Math.Abs(d) <= MapTol) { onExistingPlane = true; break; }
                    }
                }
                if (onExistingPlane) continue;
                var cj = new JObject { ["point"] = Pt6(cf.Point), ["planar"] = cf.Planar };
                if (cf.Normal != null) cj["normal"] = Pt6(cf.Normal);
                cj["area"] = Math.Round(cf.Area, Math.Max(9, _analysisPrecision));
                created.Add(cj);
            }
            if (created.Count > 0) entry["created_faces"] = created;
        }

        private JObject BuildFeatureMap(IModelDoc2 modelDoc, IPartDoc partDoc, string fromFeature, string toFeature,
            out string errCode, out string errMsg, int offset = 0, int limit = 0)
        {
            // v0.27.2 (P1-B): Start total stopwatch at entry so FirstFeature() walk & rollback prep
            // are accounted for inside the soft time budget.
            var swTotal = System.Diagnostics.Stopwatch.StartNew();
            errCode = null; errMsg = null;

            // Cache the walk UP FRONT, at the fully-rolled-forward state: features BEHIND a rolled-back
            // bar report IsSuppressed()==true, so name/type/suppression must be read before the bar moves.
            var names = new List<string>(); var types = new List<string>(); var supp = new List<bool>();
            var featsList = new List<IFeature>();
            var feat = modelDoc.FirstFeature() as IFeature;
            int guard = 0;
            while (feat != null && guard++ < 5000)
            {
                string t = feat.GetTypeName2() ?? "";
                if (!NoiseFeatureTypes.Contains(t))
                {
                    names.Add(feat.Name); types.Add(t); featsList.Add(feat);
                    bool s = false; try { s = feat.IsSuppressed(); } catch { }
                    supp.Add(s);
                }
                feat = feat.GetNextFeature() as IFeature;
            }
            if (names.Count == 0)
            {
                errCode = "FEATURE_MAP_FAILED"; errMsg = "The feature tree is empty.";
                return null;
            }

            int startIdx = 0, endIdx = names.Count - 1;
            if (!string.IsNullOrEmpty(fromFeature))
            {
                startIdx = names.IndexOf(fromFeature);
                if (startIdx < 0)
                {
                    errCode = "FEATURE_NOT_FOUND";
                    errMsg = $"from_feature '{fromFeature}' not found. Available: {string.Join(", ", names)}";
                    return null;
                }
            }
            if (!string.IsNullOrEmpty(toFeature))
            {
                endIdx = names.IndexOf(toFeature);
                if (endIdx < 0)
                {
                    errCode = "FEATURE_NOT_FOUND";
                    errMsg = $"to_feature '{toFeature}' not found. Available: {string.Join(", ", names)}";
                    return null;
                }
            }
            if (endIdx < startIdx)
            {
                errCode = "INVALID_RANGE";
                errMsg = $"to_feature '{toFeature}' precedes from_feature '{fromFeature}' in the tree.";
                return null;
            }

            // v0.6.0: Optional pagination (offset / limit) over [startIdx..endIdx] so 800-face / 80-feature
            // parts can extract feature_map in bounded chunks without hitting single-request timeout.
            bool paged = offset > 0 || limit > 0;
            int totalInRange = endIdx - startIdx + 1;
            int origEndIdx = endIdx;
            if (paged)
            {
                int effStart = startIdx + offset;
                int effEnd = limit > 0 ? Math.Min(endIdx, effStart + limit - 1) : endIdx;
                if (effStart > endIdx || effStart > effEnd)
                {
                    var emptyRoot = new JObject
                    {
                        ["feature_count"] = 0,
                        ["total_features"] = totalInRange,
                        ["offset"] = offset,
                        ["has_more"] = false,
                        ["map"] = new JArray()
                    };
                    if (limit > 0) emptyRoot["limit"] = limit;
                    return emptyRoot;
                }
                startIdx = effStart;
                endIdx = effEnd;
            }

            // First rollback stop = the first unsuppressed solid-affecting feature in range; the baseline
            // snapshot is taken just BEFORE it.
            int firstStop = -1;
            for (int i = startIdx; i <= endIdx; i++)
                if (!supp[i] && !NonSolidFeatureTypes.Contains(types[i])) { firstStop = i; break; }

            var mapArr = new JArray();
            bool rolled = false;
            // v0.8.9: 90s soft time budget (well below the 120s MCP client HTTP timeout) so large
            // multi-hundred-face parts (e.g. Excavator offset=25, wheel03 1901 edges) return partial
            // results cleanly with next_offset instead of timing out and blocking the STA queue.
            const long budgetMs = 60000;
            bool budgetExceeded = false;
            string stoppedAtFeature = null;
            int lastProcessedIdx = startIdx - 1;
            int origStartIdx = startIdx - (paged ? offset : 0);
            long rollbackMs = 0, snapMs = 0, diffMs = 0;
            int rollbackStops = 0;
            // v0.8.8: Suppress 3D viewport redraws & FeatureManager tree repaints during EditRollback loop
            // (cuts rollback overhead by ~3-5x on 30-100+ feature parts; restored in finally).
            IModelView activeView = null;
            bool prevGraphics = true;
            IFeatureManager featMgr = modelDoc.FeatureManager;
            bool prevTree = true;
            try
            {
                activeView = modelDoc.ActiveView as IModelView;
                if (activeView != null) { prevGraphics = activeView.EnableGraphicsUpdate; activeView.EnableGraphicsUpdate = false; }
            }
            catch { }
            try
            {
                if (featMgr != null) { prevTree = featMgr.EnableFeatureTree; featMgr.EnableFeatureTree = false; }
            }
            catch { }
            try
            {
                var prevEdges = new List<EdgeSnap>(); var prevFaces = new List<FaceSnap>(); var prevCounts = new int[3];
                if (firstStop >= 0)
                {
                    // Find the first candidate in [firstStop..endIdx] that SolidWorks actually allows
                    // rolling back before (guards against unknown/localized UI folder types at tree head).
                    int baselineIdx = -1;
                    for (int cand = firstStop; cand <= endIdx; cand++)
                    {
                        if (supp[cand] || NonSolidFeatureTypes.Contains(types[cand])) continue;
                        if (types[cand].EndsWith("Folder", System.StringComparison.OrdinalIgnoreCase)) continue;
                        bool okBase = modelDoc.FeatureManager.EditRollback(
                            (int)swMoveRollbackBarTo_e.swMoveRollbackBarToBeforeFeature, names[cand]);
                        if (okBase)
                        {
                            rolled = true;
                            baselineIdx = cand;
                            break;
                        }
                    }
                    if (baselineIdx < 0)
                    {
                        errCode = "ROLLBACK_FAILED";
                        errMsg = $"Could not move the rollback bar before '{names[firstStop]}' (is a sketch being edited? Try passing from_feature explicitly).";
                        return null;
                    }
                    // v0.27.2 (P1-C): Do NOT overwrite startIdx = baselineIdx — preserve page-head
                    // sketches/planes/non-solid items in [startIdx..baselineIdx - 1] so pagination
                    // never silently drops leading features.
                    for (int hi = startIdx; hi < baselineIdx; hi++)
                    {
                        var hEntry = new JObject { ["feature"] = names[hi], ["type"] = types[hi] };
                        if (supp[hi]) hEntry["suppressed"] = true;
                        else if (!NonSolidFeatureTypes.Contains(types[hi]) && !types[hi].EndsWith("Folder", System.StringComparison.OrdinalIgnoreCase))
                            hEntry["error"] = "ROLLBACK_FAILED";
                        mapArr.Add(hEntry);
                        lastProcessedIdx = hi;
                    }
                    // Helper: check if the next unsuppressed solid feature in [from..endIdx] consumes edges.
                    bool NextIsEdgeConsumer(int fromIdx)
                    {
                        for (int k = fromIdx; k <= endIdx; k++)
                        {
                            if (supp[k] || NonSolidFeatureTypes.Contains(types[k]) || types[k].EndsWith("Folder", System.StringComparison.OrdinalIgnoreCase)) continue;
                            return EdgeConsumingFeatureTypes.Contains(types[k]);
                        }
                        return false;
                    }
                    bool prevHasEdges = NextIsEdgeConsumer(baselineIdx);
                    bool baseOk = SnapshotTopology(partDoc, prevEdges, prevFaces, prevCounts, includeEdges: prevHasEdges, includeFaces: false, swBudget: swTotal, budgetMs: budgetMs);
                    // v0.17.4 (M4): Track solid volume & surface area across rollback stops for delta_volume / delta_area audit.
                    Func<double[]> readVolArea = () =>
                    {
                        try
                        {
                            int mpSt = 0;
                            object rawMp = GetMassPropertiesHigherAccuracy(modelDoc, ref mpSt);
                            var mpa = rawMp as double[];
                            if (mpa == null && rawMp is object[] mpo) mpa = Array.ConvertAll(mpo, o => Convert.ToDouble(o));
                            if (mpa != null && mpa.Length >= 5) return new[] { mpa[3], mpa[4] };
                        }
                        catch { }
                        return null;
                    };
                    double[] prevVA = readVolArea() ?? new[] { 0.0, 0.0 };
                    if (!baseOk)
                    {
                        budgetExceeded = true;
                        stoppedAtFeature = names[baselineIdx];
                    }

                for (int i = baselineIdx; i <= endIdx && !budgetExceeded; i++)
                {
                    if (i > baselineIdx && swTotal.ElapsedMilliseconds >= budgetMs)
                    {
                        budgetExceeded = true;
                        stoppedAtFeature = names[i];
                        break;
                    }
                    var entry = new JObject { ["feature"] = names[i], ["type"] = types[i] };
                    if (supp[i]) { entry["suppressed"] = true; mapArr.Add(entry); lastProcessedIdx = i; continue; }
                    if (NonSolidFeatureTypes.Contains(types[i]) || types[i].EndsWith("Folder", System.StringComparison.OrdinalIgnoreCase)) { mapArr.Add(entry); lastProcessedIdx = i; continue; }

                    var swStep = System.Diagnostics.Stopwatch.StartNew();
                    bool ok = modelDoc.FeatureManager.EditRollback(
                        (int)swMoveRollbackBarTo_e.swMoveRollbackBarToAfterFeature, names[i]);
                    rollbackMs += swStep.ElapsedMilliseconds;
                    if (!ok)
                    {
                        // Bar did not move — this feature's changes FOLD INTO the next stop's delta.
                        entry["error"] = "ROLLBACK_FAILED (delta folds into the next feature)";
                        mapArr.Add(entry);
                        lastProcessedIdx = i;
                        continue;
                    }
                    rollbackStops++;

                    bool curIsEdgeConsumer = EdgeConsumingFeatureTypes.Contains(types[i]);
                    bool needEdgesNow = (curIsEdgeConsumer && prevHasEdges) || NextIsEdgeConsumer(i + 1);
                    swStep.Restart();
                    var curEdges = new List<EdgeSnap>(); var curFaces = new List<FaceSnap>(); var curCounts = new int[3];
                    if (needEdgesNow)
                    {
                        bool snapOk = SnapshotTopology(partDoc, curEdges, curFaces, curCounts, includeEdges: true, includeFaces: false, swBudget: swTotal, budgetMs: budgetMs);
                        if (!snapOk)
                        {
                            budgetExceeded = true;
                            stoppedAtFeature = names[i];
                            break;
                        }
                    }
                    else
                        ReadBodyCounts(partDoc, curCounts);
                    // v0.8.8 / v0.8.9: Read created faces directly from feat.GetFaces() (only the faces created
                    // by this feature), preserving `area` and explicitly flagging truncation beyond 64 faces.
                    var createdFaces = new JArray();
                    int totalCreatedFaces = 0;
                    try
                    {
                        var fFaces = featsList[i]?.GetFaces() as object[];
                        if (fFaces != null)
                        {
                            totalCreatedFaces = fFaces.Length;
                            int fcap = Math.Min(fFaces.Length, 64);
                            for (int fi = 0; fi < fcap; fi++)
                            {
                                var ff = fFaces[fi] as IFace2;
                                if (ff == null) continue;
                                var fj = new JObject();
                                try
                                {
                                    var sf = ff.IGetSurface();
                                    bool isPl = sf != null && sf.IsPlane();
                                    fj["planar"] = isPl;
                                    if (sf != null)
                                    {
                                        try { fj["surface_kind"] = SurfaceKindFromIdentity(sf.Identity()); } catch { }
                                    }
                                    try { fj["area"] = Math.Round(ff.GetArea(), Math.Max(9, _analysisPrecision)); } catch { }
                                    // v0.17.4 (M4): Use outward face.Normal + UV-midpoint on the trimmed face (never
                                    // unflipped PlaneParams normal or infinite-plane root origin), matching BuildFaceJson.
                                    if (isPl)
                                    {
                                        var fn = ff.Normal as double[];
                                        if (fn != null && fn.Length >= 3)
                                            fj["normal"] = new JArray { R6(fn[0]), R6(fn[1]), R6(fn[2]) };
                                    }
                                    if (sf != null)
                                    {
                                        var uv = ff.GetUVBounds() as double[];
                                        if (uv != null && uv.Length >= 4)
                                        {
                                            var pt = sf.Evaluate((uv[0] + uv[1]) / 2.0, (uv[2] + uv[3]) / 2.0, 0, 0) as double[];
                                            if (pt != null && pt.Length >= 3)
                                                fj["point"] = new JArray { R6(pt[0]), R6(pt[1]), R6(pt[2]) };
                                        }
                                    }
                                }
                                catch { }
                                createdFaces.Add(fj);
                            }
                        }
                    }
                    catch { }
                    snapMs += swStep.ElapsedMilliseconds;
                    entry["delta"] = new JObject
                    {
                        ["faces"] = curCounts[0] - prevCounts[0],
                        ["edges"] = curCounts[1] - prevCounts[1],
                        ["vertices"] = curCounts[2] - prevCounts[2]
                    };
                    double[] curVA = readVolArea();
                    if (prevVA != null && curVA != null)
                    {
                        entry["volume_before"] = Math.Round(prevVA[0], 12);
                        entry["volume_after"] = Math.Round(curVA[0], 12);
                        entry["delta_volume"] = Math.Round(curVA[0] - prevVA[0], 12);
                        entry["area_before"] = Math.Round(prevVA[1], 9);
                        entry["area_after"] = Math.Round(curVA[1], 9);
                        entry["delta_area"] = Math.Round(curVA[1] - prevVA[1], 9);
                    }
                    prevVA = curVA;
                    swStep.Restart();
                    if (curIsEdgeConsumer && prevHasEdges)
                        DiffTopology(prevEdges, prevFaces, curEdges, curFaces, entry);
                    if (createdFaces.Count > 0)
                        entry["created_faces"] = createdFaces;
                    if (totalCreatedFaces > createdFaces.Count)
                    {
                        entry["created_face_count"] = totalCreatedFaces;
                        entry["created_faces_truncated"] = true;
                    }
                    diffMs += swStep.ElapsedMilliseconds;
                    prevEdges = curEdges; prevFaces = curFaces; prevCounts = curCounts;
                    prevHasEdges = needEdgesNow;
                    mapArr.Add(entry);
                    lastProcessedIdx = i;
                }
                }
                else
                {
                    for (int i = startIdx; i <= endIdx; i++)
                    {
                        var entry = new JObject { ["feature"] = names[i], ["type"] = types[i] };
                        if (supp[i]) entry["suppressed"] = true;
                        mapArr.Add(entry);
                    }
                }
            }
            finally
            {
                // Non-destructive guarantee: whatever happened, put the bar back at the END so the
                // original document is left exactly as found (nothing is saved either way).
                if (rolled)
                    try { modelDoc.FeatureManager.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToEnd, ""); } catch { }
                try { if (featMgr != null) featMgr.EnableFeatureTree = prevTree; } catch { }
                try { if (activeView != null) activeView.EnableGraphicsUpdate = prevGraphics; } catch { }
            }
            swTotal.Stop();
            ExecLog.Write($"FeatureMap: entries={mapArr.Count} stops={rollbackStops} range=[{names[startIdx]}..{names[endIdx]}] budget_exceeded={budgetExceeded} total={swTotal.ElapsedMilliseconds}ms (rollback={rollbackMs}ms snap={snapMs}ms diff={diffMs}ms)");

            var root = new JObject();
            root["feature_count"] = mapArr.Count;
            root["elapsed_ms"] = swTotal.ElapsedMilliseconds;
            if (budgetExceeded)
            {
                root["budget_exceeded"] = true;
                if (stoppedAtFeature != null) root["stopped_at_feature"] = stoppedAtFeature;
                root["total_features"] = totalInRange;
                root["offset"] = offset;
                if (limit > 0) root["limit"] = limit;
                root["has_more"] = true;
                root["next_offset"] = Math.Max(offset, (lastProcessedIdx + 1) - origStartIdx);
            }
            else if (paged)
            {
                root["total_features"] = totalInRange;
                root["offset"] = offset;
                if (limit > 0) root["limit"] = limit;
                bool hasMore = endIdx < origEndIdx;
                root["has_more"] = hasMore;
                if (hasMore) root["next_offset"] = (endIdx + 1) - origStartIdx;
            }
            root["map"] = mapArr;
            return root;
        }

        private JArray ReadEquations(IModelDoc2 modelDoc)
        {
            var arr = new JArray();
            try
            {
                var em = modelDoc.GetEquationMgr();
                if (em != null)
                {
                    int n = em.GetCount();
                    for (int i = 0; i < n; i++)
                    {
                        var ej = new JObject();
                        try { ej["equation"] = em.get_Equation(i); } catch { }
                        try { ej["value"] = em.get_Value(i); } catch { }
                        try { ej["global"] = em.get_GlobalVariable(i); } catch { }
                        arr.Add(ej);
                    }
                }
            }
            catch { }
            return arr;
        }

        // -----------------------------------------------------------------------
        // v0.21.0 (P1-3b/c): Parasolid kernel body congruence via IBody2.GetCoincidenceTransform2
        // -----------------------------------------------------------------------
        public ExecutionResponse CheckCoincidence(ToolRequest request)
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
                string docARef = p?.Value<string>("doc_a") ?? "";
                string docBRef = p?.Value<string>("doc_b") ?? "";
                double transTolM = p?.Value<double?>("trans_tol_m") ?? 1e-4;
                if (string.IsNullOrWhiteSpace(docARef) || string.IsNullOrWhiteSpace(docBRef))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "check_coincidence requires both doc_a and doc_b.");

                string fcA, fmA, fcB, fmB;
                IModelDoc2 docA = FindOpenDocument(docARef, out fcA, out fmA);
                if (docA == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        fcA, fmA, stage: "resolve_doc_a");
                IModelDoc2 docB = FindOpenDocument(docBRef, out fcB, out fmB);
                if (docB == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        fcB, fmB, stage: "resolve_doc_b");

                var partA = docA as IPartDoc;
                var partB = docB as IPartDoc;
                if (partA == null || partB == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NOT_PART_DOCUMENT", "check_coincidence requires two open PART documents.");

                var rawA = partA.GetBodies2((int)swBodyType_e.swSolidBody, false) as object[];
                var rawB = partB.GetBodies2((int)swBodyType_e.swSolidBody, false) as object[];
                var bodiesA = new List<Body2>();
                var bodiesB = new List<Body2>();
                if (rawA != null)
                {
                    foreach (var o in rawA)
                    {
                        var b = o as Body2;
                        if (b != null) bodiesA.Add(b);
                    }
                }
                if (rawB != null)
                {
                    foreach (var o in rawB)
                    {
                        var b = o as Body2;
                        if (b != null) bodiesB.Add(b);
                    }
                }

                var root = new JObject
                {
                    ["doc_a"] = docA.GetTitle(),
                    ["doc_b"] = docB.GetTitle(),
                    ["body_count_a"] = bodiesA.Count,
                    ["body_count_b"] = bodiesB.Count,
                    ["total_bodies"] = Math.Max(bodiesA.Count, bodiesB.Count),
                };

                if (bodiesA.Count == 0 || bodiesA.Count != bodiesB.Count)
                {
                    root["congruent"] = false;
                    root["matched_bodies"] = 0;
                    root["all_identity_pose"] = false;
                    root["reason"] = bodiesA.Count == 0
                        ? "no_solid_bodies"
                        : $"body_count_mismatch({bodiesA.Count}_vs_{bodiesB.Count})";
                    return new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = _guard.GetCurrentStateVersion(),
                        CadState = new CadState
                        {
                            StateVersion = _guard.GetCurrentStateVersion(),
                            ActiveDocument = docB.GetTitle(),
                            DocumentType = "PART",
                            ActiveSketch = null,
                            Features = new List<string> { root.ToString(Newtonsoft.Json.Formatting.None) },
                            Dimensions = new List<string>(),
                        },
                        Error = null,
                    };
                }

                var usedB = new bool[bodiesB.Count];
                int matched = 0;
                double maxTrans = 0.0;
                bool allIdentity = true;
                var pairs = new JArray();

                for (int ia = 0; ia < bodiesA.Count; ia++)
                {
                    Body2 bA = bodiesA[ia];
                    int bestIdx = -1;
                    double bestTrans = double.MaxValue;
                    bool bestIdent = false;

                    for (int ib = 0; ib < bodiesB.Count; ib++)
                    {
                        if (usedB[ib]) continue;
                        Body2 bB = bodiesB[ib];
                        MathTransform xf = null;
                        bool ok = false;
                        try
                        {
                            ok = bA.GetCoincidenceTransform2(bB, out xf);
                        }
                        catch
                        {
                            ok = false;
                        }
                        if (!ok) continue;

                        double trans = 0.0;
                        bool isIdent = true;
                        if (xf != null)
                        {
                            var arr = xf.ArrayData as double[];
                            if (arr != null && arr.Length >= 12)
                            {
                                trans = Math.Sqrt(arr[9] * arr[9] + arr[10] * arr[10] + arr[11] * arr[11]);
                                double maxRotErr = 0.0;
                                double[] id3 = { 1, 0, 0, 0, 1, 0, 0, 0, 1 };
                                for (int k = 0; k < 9; k++)
                                    maxRotErr = Math.Max(maxRotErr, Math.Abs(arr[k] - id3[k]));
                                isIdent = (trans <= transTolM && maxRotErr <= 1e-3);
                            }
                        }
                        if (bestIdx < 0 || trans < bestTrans)
                        {
                            bestIdx = ib;
                            bestTrans = trans;
                            bestIdent = isIdent;
                        }
                        if (isIdent) break;
                    }

                    if (bestIdx >= 0)
                    {
                        usedB[bestIdx] = true;
                        matched++;
                        if (bestTrans > maxTrans) maxTrans = bestTrans;
                        if (!bestIdent) allIdentity = false;
                        pairs.Add(new JObject
                        {
                            ["body_a"] = ia,
                            ["body_b"] = bestIdx,
                            ["translation_m"] = Math.Round(bestTrans, 9),
                            ["is_identity"] = bestIdent,
                        });
                    }
                }

                bool congruent = (matched == bodiesA.Count);
                root["congruent"] = congruent;
                root["matched_bodies"] = matched;
                root["max_translation_m"] = Math.Round(maxTrans, 9);
                root["all_identity_pose"] = congruent && allIdentity;
                root["pairs"] = pairs;

                return new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion(),
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion(),
                        ActiveDocument = docB.GetTitle(),
                        DocumentType = "PART",
                        ActiveSketch = null,
                        Features = new List<string> { root.ToString(Newtonsoft.Json.Formatting.None) },
                        Dimensions = new List<string>(),
                    },
                    Error = null,
                };
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "CHECK_COINCIDENCE_ERROR", ex.Message);
            }
        }
    }
}
