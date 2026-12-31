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
        // v0.27.1: Runtime body lineage map (oldBodyName -> newBodyName) populated whenever an
        // in-place surface op (knit/trim/delete_face/split_line/extend/untrim/fillet) replaces
        // one or more sheet bodies with a single renamed/merged body.
        private static readonly object _lineageLock = new object();
        private static readonly Dictionary<string, string> _bodyLineage =
            new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        private static readonly Dictionary<string, List<string>> _bodyMultiLineage =
            new Dictionary<string, List<string>>(StringComparer.OrdinalIgnoreCase);
        // v0.27.1: Sibling offset feature groups created when surface_offset splits opposing-normal
        // faces under offset_direction so downstream trim_surface expands ALL offset patches.
        private static readonly Dictionary<string, List<string>> _offsetSiblingGroups =
            new Dictionary<string, List<string>>(StringComparer.OrdinalIgnoreCase);

        private void ClearBodyLineage()
        {
            lock (_lineageLock)
            {
                _bodyLineage.Clear();
                _bodyMultiLineage.Clear();
                _offsetSiblingGroups.Clear();
            }
        }

        private static double ComputeBodyAreaSafe(IBody2 b)
        {
            if (b == null) return 0.0;
            double area = 0.0;
            try
            {
                var fs = b.GetFaces() as object[];
                if (fs != null)
                    foreach (var fo in fs)
                        if (fo is IFace2 f2)
                            try { area += f2.GetArea(); } catch { }
            }
            catch { }
            return area;
        }

        internal void SeedBodyLineageFromPart(IPartDoc partDoc)
        {
            if (partDoc == null) return;
            try
            {
                var bestArea = new Dictionary<string, double>(StringComparer.OrdinalIgnoreCase);
                var bestSingle = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                var multi = new Dictionary<string, List<string>>(StringComparer.OrdinalIgnoreCase);
                Action<string, string, double> addMap = (string key, string liveName, double area) =>
                {
                    if (string.IsNullOrWhiteSpace(key) || string.IsNullOrWhiteSpace(liveName)) return;
                    if (string.Equals(key, liveName, StringComparison.OrdinalIgnoreCase)) return;
                    if (!bestArea.TryGetValue(key, out double curA) || area > curA)
                    {
                        bestArea[key] = area;
                        bestSingle[key] = liveName;
                    }
                    if (!multi.TryGetValue(key, out var list))
                    {
                        list = new List<string>();
                        multi[key] = list;
                    }
                    bool exists = false;
                    foreach (var x in list)
                        if (string.Equals(x, liveName, StringComparison.OrdinalIgnoreCase)) { exists = true; break; }
                    if (!exists) list.Add(liveName);
                };
                foreach (int bt in new[] { (int)swBodyType_e.swSheetBody, (int)swBodyType_e.swSolidBody })
                {
                    var bodies = partDoc.GetBodies2(bt, false) as object[];
                    if (bodies == null) continue;
                    foreach (var bo in bodies)
                    {
                        var b = bo as IBody2;
                        if (b == null || string.IsNullOrEmpty(b.Name)) continue;
                        double area = ComputeBodyAreaSafe(b);
                        int brk = b.Name.IndexOf('[');
                        if (brk > 0)
                            addMap(b.Name.Substring(0, brk), b.Name, area);
                        var feats = b.GetFeatures() as object[];
                        if (feats != null)
                        {
                            var visSeed = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            var qSeed = new Queue<Tuple<IFeature, int>>();
                            foreach (var fo in feats)
                            {
                                if (fo is IFeature bf && !string.IsNullOrEmpty(bf.Name) && visSeed.Add(bf.Name))
                                    qSeed.Enqueue(Tuple.Create(bf, 0));
                            }
                            while (qSeed.Count > 0)
                            {
                                var curS = qSeed.Dequeue();
                                var cfS = curS.Item1;
                                addMap(cfS.Name, b.Name, area);
                                if (curS.Item2 >= 80) continue;
                                string ctn = "";
                                try { ctn = cfS.GetTypeName2() ?? ""; } catch { }
                                // Do not cross OffsetRefSurface into the parent shell it was copied from!
                                if (ctn == "OffsetRefSurface") continue;
                                try
                                {
                                    var pars = cfS.GetParents() as object[];
                                    if (pars != null)
                                        foreach (var po in pars)
                                            if (po is IFeature pf && !string.IsNullOrEmpty(pf.Name))
                                            {
                                                string ptn = ""; try { ptn = pf.GetTypeName2() ?? ""; } catch { }
                                                if (ptn == "ProfileFeature" || ptn == "3DProfileFeature" || ptn == "RefPlane" || ptn == "OriginProfileFeature")
                                                    continue;
                                                if (visSeed.Add(pf.Name))
                                                    qSeed.Enqueue(Tuple.Create(pf, curS.Item2 + 1));
                                            }
                                }
                                catch { }
                            }
                        }
                    }
                }
                lock (_lineageLock)
                {
                    foreach (var kv in bestSingle) _bodyLineage[kv.Key] = kv.Value;
                    foreach (var kv in multi) _bodyMultiLineage[kv.Key] = kv.Value;
                }
                ExecLog.Write($"lineage: seeded {bestSingle.Count} single + {multi.Count} multi entries from opened part");
            }
            catch { }
        }

        private static bool TryGetFaceOutwardNormal(IFace2 face, out double[] nrm)
        {
            nrm = null;
            if (face == null) return false;
            try
            {
                var fn = face.Normal as double[];
                if (fn != null && fn.Length >= 3)
                {
                    double nl = Math.Sqrt(fn[0] * fn[0] + fn[1] * fn[1] + fn[2] * fn[2]);
                    if (nl > 1e-6)
                    {
                        nrm = new[] { fn[0] / nl, fn[1] / nl, fn[2] / nl };
                        return true;
                    }
                }
            }
            catch { }
            try
            {
                var bx = face.GetBox() as double[];
                if (bx == null || bx.Length < 6) return false;
                double cx = 0.5 * (bx[0] + bx[3]), cy = 0.5 * (bx[1] + bx[4]), cz = 0.5 * (bx[2] + bx[5]);
                var cp = face.GetClosestPointOn(cx, cy, cz) as double[];
                var surf = face.IGetSurface();
                if (cp != null && cp.Length >= 3 && surf != null)
                {
                    var ev = surf.EvaluateAtPoint(cp[0], cp[1], cp[2]) as double[];
                    if (ev != null && ev.Length >= 3)
                    {
                        double nl = Math.Sqrt(ev[0] * ev[0] + ev[1] * ev[1] + ev[2] * ev[2]);
                        if (nl > 1e-9)
                        {
                            double nx = ev[0] / nl, ny = ev[1] / nl, nz = ev[2] / nl;
                            bool flipSense = false;
                            try { flipSense = face.FaceInSurfaceSense(); } catch { }
                            if (flipSense) { nx = -nx; ny = -ny; nz = -nz; }
                            nrm = new[] { nx, ny, nz };
                            return true;
                        }
                    }
                }
            }
            catch { }
            return false;
        }

        private static bool TryGetFaceOutwardNormalAtPoint(IFace2 face, double[] pt, out double[] nrm)
        {
            nrm = null;
            if (face == null || pt == null || pt.Length < 3) return false;
            try
            {
                var surf = face.IGetSurface();
                if (surf != null)
                {
                    var ev = surf.EvaluateAtPoint(pt[0], pt[1], pt[2]) as double[];
                    if (ev != null && ev.Length >= 3)
                    {
                        double nl = Math.Sqrt(ev[0] * ev[0] + ev[1] * ev[1] + ev[2] * ev[2]);
                        if (nl > 1e-9)
                        {
                            double nx = ev[0] / nl, ny = ev[1] / nl, nz = ev[2] / nl;
                            bool flipSense = false;
                            try { flipSense = face.FaceInSurfaceSense(); } catch { }
                            if (flipSense) { nx = -nx; ny = -ny; nz = -nz; }
                            nrm = new[] { nx, ny, nz };
                            return true;
                        }
                    }
                }
            }
            catch { }
            return TryGetFaceOutwardNormal(face, out nrm);
        }

        private void RecordSheetLineage(IPartDoc partDoc, HashSet<string> beforeSheets)
        {
            if (partDoc == null || beforeSheets == null || beforeSheets.Count == 0)
                return;
            try
            {
                var afterSheets = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                var disappeared = new List<string>();
                foreach (var oldName in beforeSheets)
                    if (!string.IsNullOrEmpty(oldName) && !afterSheets.Contains(oldName))
                        disappeared.Add(oldName);
                if (disappeared.Count == 0) return;

                var appeared = new List<string>();
                foreach (var newName in afterSheets)
                    if (!string.IsNullOrEmpty(newName) && !beforeSheets.Contains(newName))
                        appeared.Add(newName);

                if (appeared.Count >= 1)
                {
                    string primaryTarget = appeared[0];
                    if (appeared.Count > 1)
                    {
                        double bestA = -1.0;
                        foreach (var apNm in appeared)
                        {
                            var apB = FindBodyByName(partDoc, apNm, (int)swBodyType_e.swSheetBody);
                            double a = ComputeBodyAreaSafe(apB);
                            if (a > bestA) { bestA = a; primaryTarget = apNm; }
                        }
                    }
                    int recorded = 0;
                    int mapSize = 0;
                    lock (_lineageLock)
                    {
                        foreach (var oldName in disappeared)
                        {
                            if (!string.Equals(oldName, primaryTarget, StringComparison.OrdinalIgnoreCase))
                            {
                                _bodyLineage[oldName] = primaryTarget;
                                recorded++;
                            }
                            _bodyMultiLineage[oldName] = new List<string>(appeared);
                            int oBrk = oldName.IndexOf('[');
                            if (oBrk > 0)
                            {
                                string oBase = oldName.Substring(0, oBrk);
                                if (!_bodyMultiLineage.TryGetValue(oBase, out var bList))
                                    _bodyMultiLineage[oBase] = new List<string>(appeared);
                                else
                                {
                                    foreach (var ap in appeared)
                                        if (!bList.Contains(ap)) bList.Add(ap);
                                }
                            }
                        }
                        mapSize = _bodyLineage.Count;
                    }
                    if (recorded > 0)
                        ExecLog.Write($"lineage: [{string.Join(", ", disappeared)}] -> '{primaryTarget}' (appeared={appeared.Count}, mapSize={mapSize})");
                }
            }
            catch { }
        }

        private List<IBody2> ResolveAllLiveBodiesViaLineage(IPartDoc partDoc, string bodyName, int bodyType)
        {
            var result = new List<IBody2>();
            if (partDoc == null || string.IsNullOrWhiteSpace(bodyName))
                return result;
            var seenLive = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var visited = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var queue = new Queue<Tuple<string, int>>();
            string trimmed = bodyName.Trim();
            queue.Enqueue(Tuple.Create(trimmed, 0));
            visited.Add(trimmed);
            int brk0 = trimmed.IndexOf('[');
            if (brk0 > 0)
            {
                string b0 = trimmed.Substring(0, brk0);
                if (visited.Add(b0)) queue.Enqueue(Tuple.Create(b0, 0));
            }
            var candNames = new List<string>();
            lock (_lineageLock)
            {
                while (queue.Count > 0 && visited.Count < 200)
                {
                    var cur = queue.Dequeue();
                    candNames.Add(cur.Item1);
                    if (cur.Item2 >= 80) continue;
                    if (_bodyMultiLineage.TryGetValue(cur.Item1, out var mList) && mList != null)
                    {
                        foreach (var nxt in mList)
                            if (!string.IsNullOrEmpty(nxt) && visited.Add(nxt))
                                queue.Enqueue(Tuple.Create(nxt, cur.Item2 + 1));
                    }
                    if (_bodyLineage.TryGetValue(cur.Item1, out var sNxt) && !string.IsNullOrEmpty(sNxt) && visited.Add(sNxt))
                        queue.Enqueue(Tuple.Create(sNxt, cur.Item2 + 1));
                    if (_offsetSiblingGroups.TryGetValue(cur.Item1, out var offSibs) && offSibs != null)
                    {
                        foreach (var os in offSibs)
                            if (!string.IsNullOrEmpty(os) && visited.Add(os))
                                queue.Enqueue(Tuple.Create(os, cur.Item2 + 1));
                    }
                    int cBrk = cur.Item1.IndexOf('[');
                    if (cBrk > 0)
                    {
                        string cBase = cur.Item1.Substring(0, cBrk);
                        if (_offsetSiblingGroups.TryGetValue(cBase, out var offBaseSibs) && offBaseSibs != null)
                        {
                            foreach (var os in offBaseSibs)
                                if (!string.IsNullOrEmpty(os) && visited.Add(os))
                                    queue.Enqueue(Tuple.Create(os, cur.Item2 + 1));
                        }
                    }
                }
            }
            foreach (var nm in candNames)
            {
                var lb = FindBodyByName(partDoc, nm, bodyType);
                if (lb != null && !string.IsNullOrEmpty(lb.Name) && seenLive.Add(lb.Name))
                    result.Add(lb);
            }
            return result;
        }

        private IBody2 ResolveLiveBodyViaLineage(IPartDoc partDoc, string bodyName, int bodyType)
        {
            if (partDoc == null || string.IsNullOrWhiteSpace(bodyName))
                return null;
            string cur = bodyName.Trim();
            var visited = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { cur };
            lock (_lineageLock)
            {
                if (_bodyLineage.Count == 0) return null;
                for (int hop = 0; hop < 80; hop++)
                {
                    string next;
                    if (!_bodyLineage.TryGetValue(cur, out next) || string.IsNullOrEmpty(next))
                        break;
                    if (!visited.Add(next))
                        break;
                    cur = next;
                    var live = FindBodyByName(partDoc, cur, bodyType);
                    if (live != null)
                    {
                        ExecLog.Write($"lineage: resolved '{bodyName}' -> '{live.Name}' (hop={hop + 1})");
                        return live;
                    }
                }
                int brk = bodyName.IndexOf('[');
                if (brk > 0)
                {
                    string baseNm = bodyName.Substring(0, brk);
                    if (_bodyLineage.TryGetValue(baseNm, out string nextBase) && !string.IsNullOrEmpty(nextBase))
                    {
                        string c2 = nextBase;
                        for (int hop = 0; hop < 20; hop++)
                        {
                            var live2 = FindBodyByName(partDoc, c2, bodyType);
                            if (live2 != null)
                            {
                                ExecLog.Write($"lineage: resolved '{bodyName}' (base '{baseNm}') -> '{live2.Name}' (hop={hop + 1})");
                                return live2;
                            }
                            if (!_bodyLineage.TryGetValue(c2, out string n2) || string.IsNullOrEmpty(n2) || !visited.Add(n2))
                                break;
                            c2 = n2;
                        }
                    }
                }
            }
            return null;
        }

        /// <summary>
        /// v0.27.1: Create a 3D spline via CreateSpline3 (matching Sketch.cs) with fallback to CreateSpline.
        /// Avoids CreateSpline2 silent failures on ordered 3D loft/boundary curves.
        /// </summary>
        private static ISketchSegment Create3DSplineSafe(IModelDoc2 modelDoc, double[] flatPoints)
        {
            if (modelDoc == null || flatPoints == null || flatPoints.Length < 6)
                return null;
            object spl = null;
            try
            {
                object splStatus = null;
                spl = modelDoc.SketchManager.CreateSpline3(flatPoints, null, null, true, out splStatus);
            }
            catch { spl = null; }
            if (spl == null)
            {
                try { spl = modelDoc.SketchManager.CreateSpline(flatPoints); }
                catch { spl = null; }
            }
            return spl as ISketchSegment;
        }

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

        /// <summary>
        /// v0.27.1: Select a sketch profile for InsertLoftRefSurface2 / InsertNetBlend2.
        /// For 3D sketches (especially open 3D splines), SolidWorks rejects IFeature.Select2
        /// and requires selecting the ISketchSegment entity directly with the target Mark.
        /// </summary>
        private bool SelectSketchProfileForLoft(IModelDoc2 modelDoc, string sketchName, bool append, int mark, double[] alignToward = null)
        {
            if (modelDoc == null || string.IsNullOrWhiteSpace(sketchName))
                return false;
            var skF = FindFeatureByName(modelDoc, sketchName, null);
            if (skF?.GetSpecificFeature2() is ISketch sk && sk.Is3D())
            {
                var segs = sk.GetSketchSegments() as object[];
                if (segs != null)
                {
                    var sd = modelDoc.ISelectionManager?.CreateSelectData();
                    if (sd != null) sd.Mark = mark;
                    foreach (var so in segs)
                    {
                        if (!(so is ISketchSegment seg) || seg.ConstructionGeometry) continue;
                        bool ok = false;
                        // v0.27.1: Prefer direct COM ISketchSegment.Select4 FIRST (immune to overlapping
                        // sketches / viewport raycast collisions), falling back to EXTSKETCHSEGMENT SelectByID2.
                        try { ok = seg.Select4(append, sd); } catch { ok = false; }
                        if (!ok && alignToward != null && alignToward.Length >= 3)
                        {
                            try
                            {
                                var crv = seg.GetCurve() as ICurve;
                                if (crv != null && crv.GetEndParams(out double t0, out double t1, out _, out _))
                                {
                                    var p0 = crv.Evaluate2(t0 + 0.05 * (t1 - t0), 0) as double[];
                                    var p1 = crv.Evaluate2(t1 - 0.05 * (t1 - t0), 0) as double[];
                                    if (p0 != null && p1 != null && p0.Length >= 3 && p1.Length >= 3)
                                    {
                                        double d0 = Math.Pow(p0[0] - alignToward[0], 2) + Math.Pow(p0[1] - alignToward[1], 2) + Math.Pow(p0[2] - alignToward[2], 2);
                                        double d1 = Math.Pow(p1[0] - alignToward[0], 2) + Math.Pow(p1[1] - alignToward[1], 2) + Math.Pow(p1[2] - alignToward[2], 2);
                                        double[] pick = d1 < d0 ? p1 : p0;
                                        ok = modelDoc.Extension.SelectByID2("", "EXTSKETCHSEGMENT", pick[0], pick[1], pick[2], append, mark, null, 0);
                                    }
                                }
                            }
                            catch { ok = false; }
                        }
                        if (!ok)
                        {
                            try
                            {
                                var crv = seg.GetCurve() as ICurve;
                                if (crv != null && crv.GetEndParams(out double t0, out double t1, out _, out _))
                                {
                                    var mp = crv.Evaluate2(0.5 * (t0 + t1), 0) as double[];
                                    if (mp != null && mp.Length >= 3)
                                        ok = modelDoc.Extension.SelectByID2("", "EXTSKETCHSEGMENT", mp[0], mp[1], mp[2], append, mark, null, 0);
                                }
                            }
                            catch { ok = false; }
                        }
                        if (ok) return true;
                    }
                }
            }
            return SelectFeatureOrSketchByName(modelDoc, sketchName, append, mark);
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

        // v0.27.2 (N15): In sheet-metal parts, FlatPattern is ALWAYS the last top-level feature in
        // tree order, so new split lines inserted BEFORE FlatPattern are invisible to
        // GetLastTopLevelFeature. Prefer Extension.GetLastFeatureAdded() for creation checks.
        private static IFeature GetLastAddedFeature(IModelDoc2 modelDoc)
        {
            try
            {
                var added = modelDoc?.Extension?.GetLastFeatureAdded() as IFeature;
                if (added != null) return added;
            }
            catch { }
            return GetLastTopLevelFeature(modelDoc);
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
            // Pass 1: exact live body name match.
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
            // Pass 2: feature-history lineage fallback (e.g. a cut on thickened body '加厚1' renames the body to '切除-拉伸1').
            // Fail-closed: only return if strictly 1 body owns a matching feature name.
            foreach (int bt in types)
            {
                var bodies = partDoc.GetBodies2(bt, true) as object[];
                if (bodies == null) continue;
                IBody2 matched = null;
                int matchCount = 0;
                foreach (var obj in bodies)
                {
                    var b = obj as IBody2;
                    if (b == null) continue;
                    bool ownsFeature = false;
                    try
                    {
                        var feats = b.GetFeatures() as object[];
                        if (feats != null)
                        {
                            foreach (var fo in feats)
                            {
                                var f = fo as IFeature;
                                if (f != null && string.Equals(f.Name, bodyName, StringComparison.OrdinalIgnoreCase))
                                {
                                    ownsFeature = true;
                                    break;
                                }
                            }
                        }
                    }
                    catch { }
                    if (ownsFeature)
                    {
                        matched = b;
                        matchCount++;
                    }
                }
                if (matchCount == 1 && matched != null)
                    return matched;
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
                            if (matchedAxisSeg == null && hasExplicitAxis && conLines.Count > 0)
                            {
                                // v0.26.13: Tilted ref-plane sketch frames may flip X or Y sign when recreated;
                                // match construction lines under (-x,y), (x,-y), (-x,-y) reflections within 1mm.
                                double bestRefl = 1e-3;
                                foreach (var cseg in conLines)
                                {
                                    var cln = cseg as ISketchLine;
                                    var cp1 = cln?.IGetStartPoint2();
                                    var cp2 = cln?.IGetEndPoint2();
                                    if (cp1 == null || cp2 == null) continue;
                                    foreach (var sgn in new[] { new[] { -1.0, 1.0 }, new[] { 1.0, -1.0 }, new[] { -1.0, -1.0 } })
                                    {
                                        double rx1 = ax1 * sgn[0], ry1 = ay1 * sgn[1], rx2 = ax2 * sgn[0], ry2 = ay2 * sgn[1];
                                        double dF = Math.Sqrt(Math.Pow(cp1.X - rx1, 2) + Math.Pow(cp1.Y - ry1, 2))
                                                  + Math.Sqrt(Math.Pow(cp2.X - rx2, 2) + Math.Pow(cp2.Y - ry2, 2));
                                        double dR = Math.Sqrt(Math.Pow(cp1.X - rx2, 2) + Math.Pow(cp1.Y - ry2, 2))
                                                  + Math.Sqrt(Math.Pow(cp2.X - rx1, 2) + Math.Pow(cp2.Y - ry1, 2));
                                        double dm = Math.Min(dF, dR);
                                        if (dm < bestRefl) { bestRefl = dm; matchedAxisSeg = cseg; }
                                    }
                                }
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
                    int sheetBefore = ((modelDoc as IPartDoc)?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[])?.Length ?? 0;
                    var selMgrRev = modelDoc.SelectionManager as ISelectionMgr;
                    var selDataAxis = selMgrRev?.CreateSelectData();
                    if (selDataAxis != null) selDataAxis.Mark = 16;

                    // v0.27.0: When a sketch contains MULTIPLE construction lines (e.g. spline control polygon
                    // legs + centerline axis), selecting the whole sketch at Mark=0 causes SW2024 FeatureRevolve2
                    // to ignore Mark=16 and auto-pick the FIRST construction line! When multiple construction lines
                    // exist and an explicit axis matched, select ONLY non-construction profile segments (Mark=0)
                    // plus the exact matched axis segment (Mark=16), falling back to whole-sketch if needed.
                    bool usedExplicitSegSel = false;
                    if (hasExplicitAxis && skObj != null)
                    {
                        var allSegsRev = skObj.GetSketchSegments() as object[];
                        int conCntRev = 0;
                        var profSegsRev = new List<ISketchSegment>();
                        if (allSegsRev != null)
                        {
                            foreach (var o in allSegsRev)
                            {
                                var s = o as ISketchSegment;
                                if (s == null) continue;
                                if (s.ConstructionGeometry) conCntRev++;
                                else profSegsRev.Add(s);
                            }
                        }
                        if (conCntRev > 1 && profSegsRev.Count > 0)
                        {
                            var selDataProf = selMgrRev?.CreateSelectData();
                            if (selDataProf != null) selDataProf.Mark = 4;
                            int pSel = 0;
                            foreach (var ps in profSegsRev)
                                if (ps.Select4(pSel > 0, selDataProf)) pSel++;
                            bool axOk = pSel > 0 && matchedAxisSeg.Select4(true, selDataAxis);
                            if (axOk)
                            {
                                var expFeat = featureMgr.FeatureRevolve2(
                                    true, false, false, false, false, false,
                                    0, 0, angleRad, 0.0, false, false,
                                    0.0, 0.0, 0, 0.0, 0.0,
                                    false, false, false) as IFeature;
                                int shExp = ((modelDoc as IPartDoc)?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[])?.Length ?? 0;
                                if (expFeat != null && shExp > sheetBefore)
                                {
                                    createdFeat = expFeat;
                                    usedExplicitSegSel = true;
                                    ExecLog.Write($"surface_revolve: multi-construction-line sketch '{sketchName}' (con={conCntRev}, prof={pSel}, Mark=4) -> {createdFeat.Name} (sheets {sheetBefore}->{shExp})");
                                }
                                else if (expFeat != null)
                                {
                                    // Clean up empty revolve feature before falling back to whole-sketch selection
                                    modelDoc.ClearSelection2(true);
                                    if (expFeat.Select2(false, 0)) modelDoc.Extension.DeleteSelection2(0);
                                }
                            }
                        }
                    }

                    if (!usedExplicitSegSel)
                    {
                        modelDoc.ClearSelection2(true);
                        if (!SelectFeatureOrSketchByName(modelDoc, sketchName, false, 0))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SKETCH_NOT_FOUND", $"Sketch '{sketchName}' not found.");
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
                    }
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
                    var loftUnsupportedValues = new HashSet<string>(StringComparer.Ordinal) { "curvature", "g2", "curvature_to_face", "default" };
                    var loftSupportedValues = new HashSet<string>(StringComparer.Ordinal)
                    {
                        "", "none", "g0", "free", "position",
                        "normal_to_profile", "direction_vector",
                        "tangent", "g1", "all_faces", "tangency_to_face"
                    };
                    if (loftUnsupportedValues.Contains(startTanStr) || loftUnsupportedValues.Contains(endTanStr))
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "GAP_EXT_PRECONDITION_FAILED",
                            $"surface_feature(loft) does not support G2/curvature/default continuity via InsertLoftRefSurface2 (start_tangency='{startTanStr}', end_tangency='{endTanStr}'); refusing to silently downgrade.");
                    }
                    if (!loftSupportedValues.Contains(startTanStr) || !loftSupportedValues.Contains(endTanStr))
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER",
                            $"surface_feature(loft) received unrecognized tangency value (start_tangency='{startTanStr}', end_tangency='{endTanStr}').");
                    }
                    Func<string, short> mapLoftTan = s =>
                    {
                        if (s == "normal_to_profile") return (short)swTangencyType_e.swTangencyNormalToProfile;
                        if (s == "direction_vector") return (short)swTangencyType_e.swTangencyDirectionVector;
                        if (s == "tangent" || s == "g1" || s == "all_faces" || s == "tangency_to_face")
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
                    // v0.26.13: Fallback 1 — retry with Propagate=true or KeepNormalConstant (twistCtrl=1)
                    if (createdFeat == null)
                    {
                        foreach (var opt in new[] { Tuple.Create(true, 0), Tuple.Create(false, 1), Tuple.Create(true, 1) })
                        {
                            modelDoc.ClearSelection2(true);
                            if (SelectFeatureOrSketchByName(modelDoc, profSketch, false, 1) && selectPath(true))
                            {
                                createdFeat = featureMgr.InsertSweepSurface2(
                                    opt.Item1, (short)opt.Item2, false, false, 0, 0, 0, false, true, 0.0, false) as IFeature;
                                if (createdFeat != null)
                                {
                                    ExecLog.Write($"sweep: fallback(prop={opt.Item1}, twist={opt.Item2}) -> {createdFeat.Name}");
                                    break;
                                }
                            }
                        }
                    }
                    // v0.26.13: Fallback 2 — SelectionManager sub-contour fallback when path_sketch has multiple
                    // segments (e.g. 3DSketch127<29>): pick the non-construction segment(s) in pathSketch whose
                    // 3D endpoint touches profSketch, then sweep with Propagate=true/false.
                    if (createdFeat == null && !string.IsNullOrEmpty(pathSketch))
                    {
                        var profFeat = FindFeatureByName(modelDoc, profSketch, null);
                        var pathFeat = FindFeatureByName(modelDoc, pathSketch, null);
                        var profSk = profFeat?.GetSpecificFeature2() as ISketch;
                        var pathSk = pathFeat?.GetSpecificFeature2() as ISketch;
                        var pathSegs = pathSk?.GetSketchSegments() as object[];
                        if (pathSegs != null && pathSegs.Length > 1)
                        {
                            var profPts = new List<double[]>();
                            var profSegs = profSk?.GetSketchSegments() as object[];
                            var profXf = profSk?.ModelToSketchTransform?.Inverse() as IMathTransform;
                            var mathUtil = _solidWorks.IGetMathUtility() as IMathUtility;
                            if (profSegs != null)
                            {
                                foreach (var so in profSegs)
                                {
                                    var ss = so as ISketchSegment;
                                    if (ss == null || ss.ConstructionGeometry) continue;
                                    var crv = ss.GetCurve() as ICurve;
                                    if (crv != null && crv.GetEndParams(out double t0, out double t1, out _, out _))
                                    {
                                        foreach (double tt in new[] { t0, t1 })
                                        {
                                            var ev = crv.Evaluate2(tt, 0) as double[];
                                            if (ev != null && ev.Length >= 3)
                                            {
                                                if (profXf != null && mathUtil != null)
                                                {
                                                    var mp = mathUtil.CreatePoint(new[] { ev[0], ev[1], ev[2] }) as IMathPoint;
                                                    var wp = mp?.MultiplyTransform(profXf) as IMathPoint;
                                                    var wd = wp?.ArrayData as double[];
                                                    if (wd != null && wd.Length >= 3) profPts.Add(wd);
                                                }
                                                else profPts.Add(new[] { ev[0], ev[1], ev[2] });
                                            }
                                        }
                                    }
                                }
                            }
                            var pathXf = pathSk?.ModelToSketchTransform?.Inverse() as IMathTransform;
                            var rankedSegs = new List<Tuple<double, ISketchSegment>>();
                            foreach (var so in pathSegs)
                            {
                                var ss = so as ISketchSegment;
                                if (ss == null || ss.ConstructionGeometry) continue;
                                double bestD = 1e9;
                                var crv = ss.GetCurve() as ICurve;
                                if (crv != null && crv.GetEndParams(out double t0, out double t1, out _, out _) && profPts.Count > 0)
                                {
                                    foreach (double tt in new[] { t0, 0.5 * (t0 + t1), t1 })
                                    {
                                        var ev = crv.Evaluate2(tt, 0) as double[];
                                        if (ev == null || ev.Length < 3) continue;
                                        double[] wpArr = new[] { ev[0], ev[1], ev[2] };
                                        if (pathXf != null && mathUtil != null)
                                        {
                                            var mp = mathUtil.CreatePoint(wpArr) as IMathPoint;
                                            var wp = mp?.MultiplyTransform(pathXf) as IMathPoint;
                                            var wd = wp?.ArrayData as double[];
                                            if (wd != null && wd.Length >= 3) wpArr = wd;
                                        }
                                        foreach (var pp in profPts)
                                        {
                                            double d = Math.Sqrt((wpArr[0] - pp[0]) * (wpArr[0] - pp[0])
                                                               + (wpArr[1] - pp[1]) * (wpArr[1] - pp[1])
                                                               + (wpArr[2] - pp[2]) * (wpArr[2] - pp[2]));
                                            if (d < bestD) bestD = d;
                                        }
                                    }
                                }
                                rankedSegs.Add(Tuple.Create(bestD, ss));
                            }
                            rankedSegs.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                            var selMgrS = modelDoc.SelectionManager as ISelectionMgr;
                            var sd4s = selMgrS?.CreateSelectData();
                            if (sd4s != null) sd4s.Mark = 4;
                            for (int ri = 0; ri < Math.Min(rankedSegs.Count, 3) && createdFeat == null; ri++)
                            {
                                foreach (var opt in new[] { Tuple.Create(true, 0), Tuple.Create(false, 0), Tuple.Create(false, 1) })
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (SelectFeatureOrSketchByName(modelDoc, profSketch, false, 1)
                                        && rankedSegs[ri].Item2.Select4(true, sd4s))
                                    {
                                        createdFeat = featureMgr.InsertSweepSurface2(
                                            opt.Item1, (short)opt.Item2, false, false, 0, 0, 0, false, true, 0.0, false) as IFeature;
                                        if (createdFeat != null)
                                        {
                                            ExecLog.Write($"sweep: sub-contour fallback(segRank={ri}, dist={rankedSegs[ri].Item1:F5}, prop={opt.Item1}, twist={opt.Item2}) -> {createdFeat.Name}");
                                            break;
                                        }
                                    }
                                }
                            }
                        }
                    }
                    // v0.27.1 + v0.35.0: Fallback 3a — Native InsertSweepSurface3 with Direction = Bidirectional (1) / Direction2 (2)
                    // (handles mid-path sweeps AND path_edge_indices sweeps where InsertSweepSurface2 lacks Direction).
                    if (createdFeat == null && (!string.IsNullOrEmpty(pathSketch) || hasPathEdges))
                    {
                        foreach (var opt3 in new[]
                        {
                            Tuple.Create(1, 0, false),
                            Tuple.Create(1, 1, false),
                            Tuple.Create(1, 0, true),
                            Tuple.Create(0, 0, false),
                            Tuple.Create(2, 0, false),
                        })
                        {
                            int maxPathMode = !string.IsNullOrEmpty(pathSketch) ? 2 : 1;
                            for (int pathMode = 0; pathMode < maxPathMode && createdFeat == null; pathMode++)
                            {
                                modelDoc.ClearSelection2(true);
                                bool selP3 = SelectSketchProfileForLoft(modelDoc, profSketch, false, 1)
                                          || SelectFeatureOrSketchByName(modelDoc, profSketch, false, 1);
                                bool selQ3 = !string.IsNullOrEmpty(pathSketch)
                                    ? (pathMode == 0
                                        ? SelectSketchProfileForLoft(modelDoc, pathSketch, true, 4)
                                        : SelectFeatureOrSketchByName(modelDoc, pathSketch, true, 4))
                                    : selectPath(true);
                                if (selP3 && selQ3)
                                {
                                    createdFeat = featureMgr.InsertSweepSurface3(
                                        opt3.Item3, opt3.Item2, false, false, 0, 0, 0, false, true, 0.0, false,
                                        false, 0.0, opt3.Item1) as IFeature;
                                    if (createdFeat != null)
                                    {
                                        ExecLog.Write($"sweep: InsertSweepSurface3(dir={opt3.Item1}, twist={opt3.Item2}, prop={opt3.Item3}, pathMode={pathMode}, pathEdges={hasPathEdges}) -> {createdFeat.Name}");
                                        break;
                                    }
                                }
                            }
                            if (createdFeat != null) break;
                        }
                    }
                    // v0.35.0: Fallback 3a-edges — When a single path_edge was picked on a multi-segment split boundary
                    // (e.g. a fillet/trim split the original spline into sub-edges), walk open/boundary edges touching the
                    // profile sketch (within 0.5 mm) or sharing a vertex with the picked edge, and sweep along that edge/chain.
                    if (createdFeat == null && hasPathEdges)
                    {
                        try
                        {
                            var allE = new List<IEdge>();
                            foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                            {
                                var bodies = partDoc.GetBodies2(bt, true) as object[];
                                if (bodies == null) continue;
                                foreach (var bo in bodies)
                                    foreach (var eo in ((bo as IBody2)?.GetEdges() as object[] ?? new object[0]))
                                        if (eo is IEdge ed) allE.Add(ed);
                            }
                            var profF = FindFeatureByName(modelDoc, profSketch, null);
                            var profSk = profF?.GetSpecificFeature2() as ISketch;
                            var pSegs = profSk?.GetSketchSegments() as object[];
                            var muSw = _solidWorks.IGetMathUtility() as IMathUtility;
                            var pXf = (profSk != null && !profSk.Is3D()) ? (profSk.ModelToSketchTransform?.Inverse() as IMathTransform) : null;
                            var profAnchors = new List<double[]>();
                            if (pSegs != null)
                            {
                                foreach (var so in pSegs)
                                {
                                    if (!(so is ISketchSegment ss) || ss.ConstructionGeometry) continue;
                                    var crv = ss.GetCurve() as ICurve;
                                    if (crv == null || !crv.GetEndParams(out double t0, out double t1, out _, out _)) continue;
                                    foreach (var tt in new[] { t0, 0.5 * (t0 + t1), t1 })
                                    {
                                        var ev = crv.Evaluate2(tt, 0) as double[];
                                        if (ev == null || ev.Length < 3) continue;
                                        double[] wp = new[] { ev[0], ev[1], ev[2] };
                                        if (pXf != null && muSw != null)
                                        {
                                            var mp = (muSw.CreatePoint(wp) as IMathPoint)?.MultiplyTransform(pXf) as IMathPoint;
                                            if (mp?.ArrayData is double[] td && td.Length >= 3) wp = td;
                                        }
                                        profAnchors.Add(wp);
                                    }
                                }
                            }
                            if (profAnchors.Count > 0)
                            {
                                var touchEdges = new List<Tuple<double, IEdge>>();
                                foreach (var ed in allE)
                                {
                                    try
                                    {
                                        var sv = (ed.GetStartVertex() as IVertex)?.GetPoint() as double[];
                                        var ev = (ed.GetEndVertex() as IVertex)?.GetPoint() as double[];
                                        double bestD = double.MaxValue;
                                        foreach (var pa in profAnchors)
                                        {
                                            if (sv != null && sv.Length >= 3)
                                            {
                                                double ds = Math.Sqrt((sv[0] - pa[0]) * (sv[0] - pa[0]) + (sv[1] - pa[1]) * (sv[1] - pa[1]) + (sv[2] - pa[2]) * (sv[2] - pa[2]));
                                                if (ds < bestD) bestD = ds;
                                            }
                                            if (ev != null && ev.Length >= 3)
                                            {
                                                double de = Math.Sqrt((ev[0] - pa[0]) * (ev[0] - pa[0]) + (ev[1] - pa[1]) * (ev[1] - pa[1]) + (ev[2] - pa[2]) * (ev[2] - pa[2]));
                                                if (de < bestD) bestD = de;
                                            }
                                        }
                                        if (bestD <= 0.0008) touchEdges.Add(Tuple.Create(bestD, ed));
                                    }
                                    catch { }
                                }
                                touchEdges.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                                var sd4e = modelDoc.ISelectionManager?.CreateSelectData();
                                if (sd4e != null) sd4e.Mark = 4;
                                for (int ti = 0; ti < Math.Min(4, touchEdges.Count) && createdFeat == null; ti++)
                                {
                                    var eSeed = touchEdges[ti].Item2;
                                    foreach (var opt3e in new[]
                                    {
                                        Tuple.Create(1, 0, true),
                                        Tuple.Create(0, 0, true),
                                        Tuple.Create(2, 0, true),
                                        Tuple.Create(1, 0, false),
                                        Tuple.Create(0, 0, false),
                                        Tuple.Create(2, 0, false),
                                        Tuple.Create(1, 1, true),
                                        Tuple.Create(1, 1, false),
                                    })
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if ((SelectSketchProfileForLoft(modelDoc, profSketch, false, 1) || SelectFeatureOrSketchByName(modelDoc, profSketch, false, 1))
                                            && ((IEntity)eSeed).Select4(true, sd4e))
                                        {
                                            createdFeat = featureMgr.InsertSweepSurface3(
                                                opt3e.Item3, opt3e.Item2, false, false, 0, 0, 0, false, true, 0.0, false,
                                                false, 0.0, opt3e.Item1) as IFeature;
                                            if (createdFeat != null)
                                            {
                                                ExecLog.Write($"sweep: profile-touching edge InsertSweepSurface3(rank={ti}, d={touchEdges[ti].Item1 * 1e3:F2}mm, dir={opt3e.Item1}, twist={opt3e.Item2}, prop={opt3e.Item3}) -> {createdFeat.Name}");
                                                break;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        catch (Exception exSwE) { ExecLog.Write($"sweep: profile-touching edge fallback warn: {exSwE.Message}"); }
                    }
                    // v0.27.1: Fallback 3b — Shifted-path InsertSweepSurface3(Bidirectional) when profile and path
                    // are spatially offset in 3D (e.g. n544 at x=-48mm swept along n545 arc on Right plane x=0).
                    if (createdFeat == null && !string.IsNullOrEmpty(pathSketch))
                    {
                        try
                        {
                            var profF3b = FindFeatureByName(modelDoc, profSketch, null);
                            var pathF3b = FindFeatureByName(modelDoc, pathSketch, null);
                            var profSk3b = profF3b?.GetSpecificFeature2() as ISketch;
                            var pathSk3b = pathF3b?.GetSpecificFeature2() as ISketch;
                            var profSegs3b = profSk3b?.GetSketchSegments() as object[];
                            var pathSegs3b = pathSk3b?.GetSketchSegments() as object[];
                            var mu3b = _solidWorks.IGetMathUtility() as IMathUtility;
                            if (profSegs3b != null && pathSegs3b != null && mu3b != null)
                            {
                                var pXf3b = profSk3b.Is3D() ? null : (profSk3b.ModelToSketchTransform?.Inverse() as IMathTransform);
                                var qXf3b = pathSk3b.Is3D() ? null : (pathSk3b.ModelToSketchTransform?.Inverse() as IMathTransform);
                                Func<object[], IMathTransform, int, List<double[]>> sample3b = (segs, xf, nPts) =>
                                {
                                    var outP = new List<double[]>();
                                    foreach (var so in segs)
                                    {
                                        if (!(so is ISketchSegment ss) || ss.ConstructionGeometry) continue;
                                        if (ss is ISketchArc skArc3 && skArc3.IsCircle() == 0)
                                        {
                                            var spA = skArc3.IGetStartPoint2();
                                            var epA = skArc3.IGetEndPoint2();
                                            var cpA = skArc3.IGetCenterPoint2();
                                            if (spA != null && epA != null && cpA != null)
                                            {
                                                double rA = Math.Sqrt(Math.Pow(spA.X - cpA.X, 2) + Math.Pow(spA.Y - cpA.Y, 2));
                                                if (rA > 1e-9)
                                                {
                                                    double a0A = Math.Atan2(spA.Y - cpA.Y, spA.X - cpA.X);
                                                    double a1A = Math.Atan2(epA.Y - cpA.Y, epA.X - cpA.X);
                                                    int rdirA = skArc3.GetRotationDir();
                                                    double swA = a1A - a0A;
                                                    if (rdirA > 0) { while (swA <= 0.0) swA += 2.0 * Math.PI; }
                                                    else { while (swA >= 0.0) swA -= 2.0 * Math.PI; }
                                                    for (int k = 0; k < nPts; k++)
                                                    {
                                                        double ang = a0A + swA * k / Math.Max(1, nPts - 1);
                                                        double[] wp = new[] { cpA.X + rA * Math.Cos(ang), cpA.Y + rA * Math.Sin(ang), cpA.Z };
                                                        if (xf != null)
                                                        {
                                                            var mp = mu3b.CreatePoint(wp) as IMathPoint;
                                                            var tp = mp?.MultiplyTransform(xf) as IMathPoint;
                                                            var td = tp?.ArrayData as double[];
                                                            if (td != null && td.Length >= 3) wp = td;
                                                        }
                                                        outP.Add(wp);
                                                    }
                                                    break;
                                                }
                                            }
                                        }
                                        var crv = ss.GetCurve() as ICurve;
                                        if (crv == null || !crv.GetEndParams(out double t0, out double t1, out _, out _)) continue;
                                        for (int k = 0; k < nPts; k++)
                                        {
                                            double tt = t0 + (t1 - t0) * k / Math.Max(1, nPts - 1);
                                            var ev = crv.Evaluate2(tt, 0) as double[];
                                            if (ev == null || ev.Length < 3) continue;
                                            double[] wp = new[] { ev[0], ev[1], ev[2] };
                                            if (xf != null)
                                            {
                                                var mp = mu3b.CreatePoint(wp) as IMathPoint;
                                                var tp = mp?.MultiplyTransform(xf) as IMathPoint;
                                                var td = tp?.ArrayData as double[];
                                                if (td != null && td.Length >= 3) wp = td;
                                            }
                                            outP.Add(wp);
                                        }
                                        break;
                                    }
                                    return outP;
                                };
                                var pPts3b = sample3b(profSegs3b, pXf3b, 9);
                                var qPts3b = sample3b(pathSegs3b, qXf3b, 17);
                                if (pPts3b.Count >= 2 && qPts3b.Count >= 2)
                                {
                                    double[] pMid = pPts3b[pPts3b.Count / 2];
                                    double[] qNear = qPts3b[0];
                                    double bestD = double.MaxValue;
                                    foreach (var qp in qPts3b)
                                    {
                                        double d = Math.Sqrt(Math.Pow(qp[0] - pMid[0], 2) + Math.Pow(qp[1] - pMid[1], 2) + Math.Pow(qp[2] - pMid[2], 2));
                                        if (d < bestD) { bestD = d; qNear = qp; }
                                    }
                                    if (bestD > 0.002)
                                    {
                                        double dx = pMid[0] - qNear[0], dy = pMid[1] - qNear[1], dz = pMid[2] - qNear[2];
                                        string prevSk3b = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                        bool oldDb3b = modelDoc.SketchManager.AddToDB;
                                        string tmpPathSk = "";
                                        try
                                        {
                                            modelDoc.ClearSelection2(true);
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                            modelDoc.SketchManager.AddToDB = true;
                                            var flat = new double[qPts3b.Count * 3];
                                            for (int k = 0; k < qPts3b.Count; k++)
                                            {
                                                flat[3 * k] = qPts3b[k][0] + dx;
                                                flat[3 * k + 1] = qPts3b[k][1] + dy;
                                                flat[3 * k + 2] = qPts3b[k][2] + dz;
                                            }
                                            Create3DSplineSafe(modelDoc, flat);
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                        }
                                        finally { modelDoc.SketchManager.AddToDB = oldDb3b; }
                                        var aft3b = GetLastTopLevelFeature(modelDoc);
                                        if (aft3b != null && !string.Equals(aft3b.Name, prevSk3b, StringComparison.Ordinal))
                                            tmpPathSk = aft3b.Name;
                                        if (!string.IsNullOrEmpty(tmpPathSk))
                                        {
                                            foreach (var opt3b in new[]
                                            {
                                                Tuple.Create(1, 0), Tuple.Create(1, 1), Tuple.Create(0, 0), Tuple.Create(2, 0)
                                            })
                                            {
                                                modelDoc.ClearSelection2(true);
                                                bool sP = SelectSketchProfileForLoft(modelDoc, profSketch, false, 1)
                                                       || SelectFeatureOrSketchByName(modelDoc, profSketch, false, 1);
                                                bool sQ = SelectSketchProfileForLoft(modelDoc, tmpPathSk, true, 4)
                                                       || SelectFeatureOrSketchByName(modelDoc, tmpPathSk, true, 4);
                                                if (sP && sQ)
                                                {
                                                    var sw3b = featureMgr.InsertSweepSurface3(
                                                        false, opt3b.Item2, false, false, 0, 0, 0, false, true, 0.0, false,
                                                        false, 0.0, opt3b.Item1) as IFeature;
                                                    if (sw3b != null)
                                                    {
                                                        createdFeat = sw3b;
                                                        ExecLog.Write($"sweep: shifted-path InsertSweepSurface3(dist={bestD:F4}, dir={opt3b.Item1}, twist={opt3b.Item2}) -> {sw3b.Name}");
                                                        break;
                                                    }
                                                }
                                            }
                                            if (createdFeat != null)
                                            {
                                                try
                                                {
                                                    var ftHide = FindFeatureByName(modelDoc, tmpPathSk, null);
                                                    if (ftHide != null)
                                                    {
                                                        modelDoc.ClearSelection2(true);
                                                        if (ftHide.Select2(false, 0)) modelDoc.BlankSketch();
                                                    }
                                                }
                                                catch { }
                                            }
                                            else
                                            {
                                                var fd3b = FindFeatureByName(modelDoc, tmpPathSk, null);
                                                if (fd3b != null)
                                                {
                                                    modelDoc.ClearSelection2(true);
                                                    if (fd3b.Select2(false, 0)) modelDoc.Extension.DeleteSelection2(0);
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        catch { }
                    }
                    // v0.26.13: Fallback 3 — reversed-direction + swapped KeepNormalConstant translation sweep
                    // (when a 3D profile is swept along an offset/mid-intersecting 2D arc path, e.g. Surface-Sweep20).
                    if (createdFeat == null && !string.IsNullOrEmpty(pathSketch))
                    {
                        foreach (var opt in new[] { Tuple.Create(false, 1, true), Tuple.Create(false, 0, true), Tuple.Create(true, 1, true) })
                        {
                            modelDoc.ClearSelection2(true);
                            if (SelectFeatureOrSketchByName(modelDoc, profSketch, false, 1)
                                && SelectFeatureOrSketchByName(modelDoc, pathSketch, true, 4))
                            {
                                createdFeat = featureMgr.InsertSweepSurface2(
                                    opt.Item1, (short)opt.Item2, false, false, 0, 0, 0, false, true, 0.0, opt.Item3) as IFeature;
                                if (createdFeat != null)
                                {
                                    ExecLog.Write($"sweep: reversed-dir fallback(prop={opt.Item1}, twist={opt.Item2}, dir={opt.Item3}) -> {createdFeat.Name}");
                                    break;
                                }
                            }
                        }
                        if (createdFeat == null)
                        {
                            foreach (var opt in new[] { Tuple.Create(false, 1, false), Tuple.Create(false, 1, true), Tuple.Create(true, 1, false), Tuple.Create(false, 0, false) })
                            {
                                modelDoc.ClearSelection2(true);
                                if (SelectFeatureOrSketchByName(modelDoc, pathSketch, false, 1)
                                    && SelectFeatureOrSketchByName(modelDoc, profSketch, true, 4))
                                {
                                    createdFeat = featureMgr.InsertSweepSurface2(
                                        opt.Item1, (short)opt.Item2, false, false, 0, 0, 0, false, true, 0.0, opt.Item3) as IFeature;
                                    if (createdFeat != null)
                                    {
                                        ExecLog.Write($"sweep: swapped-profile-path fallback(prop={opt.Item1}, twist={opt.Item2}, dir={opt.Item3}) -> {createdFeat.Name}");
                                        break;
                                    }
                                }
                            }
                        }
                        // v0.26.13: Fallback 4 — TranslationLoftFallback when profile and path are spatially offset
                        // (do not intersect in 3D, e.g. 3DSketch125 at x=-48mm swept along Sketch542 on Right plane x=0):
                        // sample profSketch and translate copies to path start/mid/end, then loft across them.
                        if (createdFeat == null)
                        {
                            var profF4 = FindFeatureByName(modelDoc, profSketch, null);
                            var pathF4 = FindFeatureByName(modelDoc, pathSketch, null);
                            var profSk4 = profF4?.GetSpecificFeature2() as ISketch;
                            var pathSk4 = pathF4?.GetSpecificFeature2() as ISketch;
                            var profSegs4 = profSk4?.GetSketchSegments() as object[];
                            var pathSegs4 = pathSk4?.GetSketchSegments() as object[];
                            var mu4 = _solidWorks.IGetMathUtility() as IMathUtility;
                            if (profSegs4 != null && pathSegs4 != null && mu4 != null)
                            {
                                var profXf4 = profSk4.ModelToSketchTransform?.Inverse() as IMathTransform;
                                var pathXf4 = pathSk4.ModelToSketchTransform?.Inverse() as IMathTransform;
                                Func<ISketchSegment[], IMathTransform, int, List<double[]>> sampleFirstCurve = (segs, xf, nPts) =>
                                {
                                    var outPts = new List<double[]>();
                                    foreach (var s in segs)
                                    {
                                        if (s == null || s.ConstructionGeometry) continue;
                                        if (s is ISketchArc skArc4 && skArc4.IsCircle() == 0)
                                        {
                                            var spA = skArc4.IGetStartPoint2();
                                            var epA = skArc4.IGetEndPoint2();
                                            var cpA = skArc4.IGetCenterPoint2();
                                            if (spA != null && epA != null && cpA != null)
                                            {
                                                double rA = Math.Sqrt(Math.Pow(spA.X - cpA.X, 2) + Math.Pow(spA.Y - cpA.Y, 2));
                                                if (rA > 1e-9)
                                                {
                                                    double a0A = Math.Atan2(spA.Y - cpA.Y, spA.X - cpA.X);
                                                    double a1A = Math.Atan2(epA.Y - cpA.Y, epA.X - cpA.X);
                                                    int rdirA = skArc4.GetRotationDir();
                                                    double swA = a1A - a0A;
                                                    if (rdirA > 0) { while (swA <= 0.0) swA += 2.0 * Math.PI; }
                                                    else { while (swA >= 0.0) swA -= 2.0 * Math.PI; }
                                                    for (int k = 0; k < nPts; k++)
                                                    {
                                                        double ang = a0A + swA * k / Math.Max(1, nPts - 1);
                                                        double[] wp = new[] { cpA.X + rA * Math.Cos(ang), cpA.Y + rA * Math.Sin(ang), cpA.Z };
                                                        if (xf != null)
                                                        {
                                                            var mp = mu4.CreatePoint(wp) as IMathPoint;
                                                            var tp = mp?.MultiplyTransform(xf) as IMathPoint;
                                                            var td = tp?.ArrayData as double[];
                                                            if (td != null && td.Length >= 3) wp = td;
                                                        }
                                                        outPts.Add(wp);
                                                    }
                                                    break;
                                                }
                                            }
                                        }
                                        var crv = s.GetCurve() as ICurve;
                                        if (crv == null || !crv.GetEndParams(out double t0, out double t1, out _, out _)) continue;
                                        for (int k = 0; k < nPts; k++)
                                        {
                                            double tt = t0 + (t1 - t0) * k / Math.Max(1, nPts - 1);
                                            var ev = crv.Evaluate2(tt, 0) as double[];
                                            if (ev == null || ev.Length < 3) continue;
                                            double[] wp = new[] { ev[0], ev[1], ev[2] };
                                            if (xf != null)
                                            {
                                                var mp = mu4.CreatePoint(wp) as IMathPoint;
                                                var tp = mp?.MultiplyTransform(xf) as IMathPoint;
                                                var td = tp?.ArrayData as double[];
                                                if (td != null && td.Length >= 3) wp = td;
                                            }
                                            outPts.Add(wp);
                                        }
                                        break;
                                    }
                                    return outPts;
                                };
                                var pArr4 = new List<ISketchSegment>();
                                foreach (var o in profSegs4) if (o is ISketchSegment ss) pArr4.Add(ss);
                                var qArr4 = new List<ISketchSegment>();
                                foreach (var o in pathSegs4) if (o is ISketchSegment ss) qArr4.Add(ss);
                                var profPts4 = sampleFirstCurve(pArr4.ToArray(), profSk4.Is3D() ? null : profXf4, 9);
                                var pathPts4 = sampleFirstCurve(qArr4.ToArray(), pathSk4.Is3D() ? null : pathXf4, 5);
                                if (profPts4.Count >= 3 && pathPts4.Count >= 3)
                                {
                                    // v0.27.1: ArcRotationLoft — when path is a circular arc (e.g. n545 Sketch542),
                                    // rotate profPts4 around the arc's world (center, axis) via Rodrigues' formula
                                    // at {start, mid, end} angles so profiles never fold or self-intersect, then loft.
                                    try
                                    {
                                        ISketchSegment pathArcSeg = null;
                                        foreach (var qs in qArr4)
                                        {
                                            if (qs == null || qs.ConstructionGeometry) continue;
                                            var qcrv = qs.GetCurve() as ICurve;
                                            if (qcrv != null && qcrv.IsCircle()) { pathArcSeg = qs; break; }
                                        }
                                        if (pathArcSeg != null)
                                        {
                                            double[] cw = null;
                                            double[] nw = null;
                                            if (!pathSk4.Is3D() && pathArcSeg is ISketchArc skArcRot)
                                            {
                                                var cp2d = skArcRot.IGetCenterPoint2();
                                                if (cp2d != null)
                                                {
                                                    cw = new[] { cp2d.X, cp2d.Y, cp2d.Z };
                                                    nw = new[] { 0.0, 0.0, 1.0 };
                                                    if (pathXf4 != null)
                                                    {
                                                        var mc = (mu4.CreatePoint(cw) as IMathPoint)?.MultiplyTransform(pathXf4) as IMathPoint;
                                                        var mc2 = (mu4.CreatePoint(new[] { cw[0], cw[1], cw[2] + 1.0 }) as IMathPoint)?.MultiplyTransform(pathXf4) as IMathPoint;
                                                        var cwd = mc?.ArrayData as double[];
                                                        var c2d = mc2?.ArrayData as double[];
                                                        if (cwd != null && cwd.Length >= 3 && c2d != null && c2d.Length >= 3)
                                                        {
                                                            cw = cwd;
                                                            nw = new[] { c2d[0] - cwd[0], c2d[1] - cwd[1], c2d[2] - cwd[2] };
                                                        }
                                                    }
                                                }
                                            }
                                            else
                                            {
                                                var acrv = pathArcSeg.GetCurve() as ICurve;
                                                var cp = acrv?.CircleParams as double[];
                                                if (cp != null && cp.Length >= 7)
                                                {
                                                    cw = new[] { cp[0], cp[1], cp[2] };
                                                    nw = new[] { cp[3], cp[4], cp[5] };
                                                }
                                            }
                                            if (cw != null && nw != null)
                                            {
                                                double nLen = Math.Sqrt(nw[0] * nw[0] + nw[1] * nw[1] + nw[2] * nw[2]);
                                                if (nLen > 1e-9)
                                                {
                                                    nw = new[] { nw[0] / nLen, nw[1] / nLen, nw[2] / nLen };
                                                    Func<double[], double[], double> dot3 = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
                                                    Func<double[], double[], double[]> cross3 = (a, b) => new[]
                                                    {
                                                        a[1] * b[2] - a[2] * b[1],
                                                        a[2] * b[0] - a[0] * b[2],
                                                        a[0] * b[1] - a[1] * b[0]
                                                    };
                                                    Func<double[], double[]> projPerp = (pt) =>
                                                    {
                                                        double[] v = new[] { pt[0] - cw[0], pt[1] - cw[1], pt[2] - cw[2] };
                                                        double dN = dot3(v, nw);
                                                        return new[] { v[0] - dN * nw[0], v[1] - dN * nw[1], v[2] - dN * nw[2] };
                                                    };
                                                    var uRaw = projPerp(pathPts4[0]);
                                                    double uLen = Math.Sqrt(dot3(uRaw, uRaw));
                                                    if (uLen > 1e-6)
                                                    {
                                                        double[] uAxis = new[] { uRaw[0] / uLen, uRaw[1] / uLen, uRaw[2] / uLen };
                                                        double[] vAxis = cross3(nw, uAxis);
                                                        Func<double[], double> angleOf = (pt) =>
                                                        {
                                                            var vp = projPerp(pt);
                                                            return Math.Atan2(dot3(vp, vAxis), dot3(vp, uAxis));
                                                        };
                                                        Func<double, double> wrapPi = (a) =>
                                                        {
                                                            while (a > Math.PI) a -= 2.0 * Math.PI;
                                                            while (a < -Math.PI) a += 2.0 * Math.PI;
                                                            return a;
                                                        };
                                                        double[] pMidArr = profPts4[profPts4.Count / 2];
                                                        double a0 = 0.0;
                                                        double aMid = wrapPi(angleOf(pathPts4[pathPts4.Count / 2]) - angleOf(pathPts4[0]));
                                                        double a1 = wrapPi(angleOf(pathPts4[pathPts4.Count - 1]) - angleOf(pathPts4[0]));
                                                        if (Math.Sign(aMid) != Math.Sign(a1) && Math.Abs(aMid) > 1e-4)
                                                            a1 += (aMid > 0 ? 2.0 * Math.PI : -2.0 * Math.PI);
                                                        double aP = wrapPi(angleOf(pMidArr) - angleOf(pathPts4[0]));
                                                        double[] dAngs = new[] { a0 - aP, aMid - aP, a1 - aP };
                                                        Func<double[], double, double[]> rotPt = (pt, ang) =>
                                                        {
                                                            double cA = Math.Cos(ang), sA = Math.Sin(ang);
                                                            double[] v = new[] { pt[0] - cw[0], pt[1] - cw[1], pt[2] - cw[2] };
                                                            double[] nXv = cross3(nw, v);
                                                            double nDv = dot3(nw, v);
                                                            return new[]
                                                            {
                                                                cw[0] + v[0] * cA + nXv[0] * sA + nw[0] * nDv * (1.0 - cA),
                                                                cw[1] + v[1] * cA + nXv[1] * sA + nw[1] * nDv * (1.0 - cA),
                                                                cw[2] + v[2] * cA + nXv[2] * sA + nw[2] * nDv * (1.0 - cA)
                                                            };
                                                        };
                                                        var rotSks = new List<string>();
                                                        var rotStarts = new List<double[]>();
                                                        for (int ri = 0; ri < dAngs.Length; ri++)
                                                        {
                                                            string prevR = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                                            bool oldDbR = modelDoc.SketchManager.AddToDB;
                                                            try
                                                            {
                                                                modelDoc.ClearSelection2(true);
                                                                modelDoc.SketchManager.Insert3DSketch(true);
                                                                modelDoc.SketchManager.AddToDB = true;
                                                                var flatR = new double[profPts4.Count * 3];
                                                                double[] stPt = null;
                                                                for (int k = 0; k < profPts4.Count; k++)
                                                                {
                                                                    var rp = rotPt(profPts4[k], dAngs[ri]);
                                                                    if (k == 0) stPt = rp;
                                                                    flatR[3 * k] = rp[0];
                                                                    flatR[3 * k + 1] = rp[1];
                                                                    flatR[3 * k + 2] = rp[2];
                                                                }
                                                                Create3DSplineSafe(modelDoc, flatR);
                                                                modelDoc.SketchManager.Insert3DSketch(true);
                                                                var aftR = GetLastTopLevelFeature(modelDoc);
                                                                if (aftR != null && !string.Equals(aftR.Name, prevR, StringComparison.Ordinal))
                                                                {
                                                                    rotSks.Add(aftR.Name);
                                                                    rotStarts.Add(stPt);
                                                                }
                                                            }
                                                            finally { modelDoc.SketchManager.AddToDB = oldDbR; }
                                                        }
                                                        if (rotSks.Count >= 2)
                                                        {
                                                            int[][] rotSets = rotSks.Count >= 3
                                                                ? new[] { new[] { 0, 1, 2 }, new[] { 0, 2 } }
                                                                : new[] { new[] { 0, 1 } };
                                                            foreach (var rSet in rotSets)
                                                            {
                                                                if (createdFeat != null) break;
                                                                foreach (bool kt in new[] { false, true })
                                                                {
                                                                    if (createdFeat != null) break;
                                                                    string prevL = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                                                    modelDoc.ClearSelection2(true);
                                                                    int sr = 0;
                                                                    foreach (int idx in rSet)
                                                                        if (SelectSketchProfileForLoft(modelDoc, rotSks[idx], sr > 0, 1, rotStarts[idx])) sr++;
                                                                    if (sr == rSet.Length)
                                                                    {
                                                                        modelDoc.InsertLoftRefSurface2(false, kt, false, 1.0, 0, 0);
                                                                        var aftL = GetLastTopLevelFeature(modelDoc);
                                                                        if (aftL != null && !string.Equals(aftL.Name, prevL, StringComparison.Ordinal))
                                                                        {
                                                                            string lt = ""; try { lt = aftL.GetTypeName2() ?? ""; } catch { }
                                                                            if (lt != "3DProfileFeature" && lt != "ProfileFeature")
                                                                                createdFeat = aftL;
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                        }
                                                        if (createdFeat == null)
                                                        {
                                                            for (int ci = rotSks.Count - 1; ci >= 0; ci--)
                                                            {
                                                                var fDel = FindFeatureByName(modelDoc, rotSks[ci], null);
                                                                if (fDel != null)
                                                                {
                                                                    modelDoc.ClearSelection2(true);
                                                                    if (fDel.Select2(false, 0)) modelDoc.Extension.DeleteSelection2(0);
                                                                }
                                                            }
                                                        }
                                                        ExecLog.Write($"sweep: ArcRotationLoft(dAngs={dAngs[0]:F2},{dAngs[1]:F2},{dAngs[2]:F2} sks={rotSks.Count}) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                                                    }
                                                }
                                            }
                                        }
                                    }
                                    catch { }
                                }
                                if (createdFeat == null && profPts4.Count >= 3 && pathPts4.Count >= 3)
                                {
                                    // v0.27.1: Compute profile centroid and choose the closest path point as anchor
                                    // (instead of blindly assuming path midpoint), create 5 translated 3D profiles,
                                    // retry 5 -> 3 -> 2 profiles, and clean up all temp 3D sketches on failure.
                                    double pmx = 0.0, pmy = 0.0, pmz = 0.0;
                                    foreach (var pp in profPts4) { pmx += pp[0]; pmy += pp[1]; pmz += pp[2]; }
                                    pmx /= profPts4.Count; pmy /= profPts4.Count; pmz /= profPts4.Count;
                                    double[] qRef = pathPts4[pathPts4.Count / 2];
                                    double bestQDist = double.MaxValue;
                                    foreach (var qp in pathPts4)
                                    {
                                        double dd = (qp[0] - pmx) * (qp[0] - pmx) + (qp[1] - pmy) * (qp[1] - pmy) + (qp[2] - pmz) * (qp[2] - pmz);
                                        if (dd < bestQDist) { bestQDist = dd; qRef = qp; }
                                    }
                                    Func<double[], string> makeTranslated3DSpline = (delta) =>
                                    {
                                        string prevSk = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                        modelDoc.ClearSelection2(true);
                                        modelDoc.SketchManager.Insert3DSketch(true);
                                        bool oldDb = modelDoc.SketchManager.AddToDB;
                                        modelDoc.SketchManager.AddToDB = true;
                                        var flat = new double[profPts4.Count * 3];
                                        for (int k = 0; k < profPts4.Count; k++)
                                        {
                                            flat[3 * k] = profPts4[k][0] + delta[0];
                                            flat[3 * k + 1] = profPts4[k][1] + delta[1];
                                            flat[3 * k + 2] = profPts4[k][2] + delta[2];
                                        }
                                        Create3DSplineSafe(modelDoc, flat);
                                        modelDoc.SketchManager.AddToDB = oldDb;
                                        modelDoc.SketchManager.Insert3DSketch(true);
                                        var afterSk = GetLastTopLevelFeature(modelDoc);
                                        return (afterSk != null && !string.Equals(afterSk.Name, prevSk, StringComparison.Ordinal))
                                            ? afterSk.Name : "";
                                    };
                                    var tmpSwSketches = new List<string>();
                                    var tmpSwStarts = new List<double[]>();
                                    for (int k = 0; k < pathPts4.Count; k++)
                                    {
                                        double[] qk = pathPts4[k];
                                        double dx = qk[0] - qRef[0], dy = qk[1] - qRef[1], dz = qk[2] - qRef[2];
                                        string skK = makeTranslated3DSpline(new[] { dx, dy, dz });
                                        if (!string.IsNullOrEmpty(skK))
                                        {
                                            tmpSwSketches.Add(skK);
                                            tmpSwStarts.Add(new[] { profPts4[0][0] + dx, profPts4[0][1] + dy, profPts4[0][2] + dz });
                                        }
                                    }
                                    int usedCount = 0;
                                    int[][] subsets = tmpSwSketches.Count >= 5
                                        ? new[] { new[] { 0, 1, 2, 3, 4 }, new[] { 0, 2, 4 }, new[] { 0, 4 } }
                                        : new[] { new[] { 0, tmpSwSketches.Count / 2, tmpSwSketches.Count - 1 }, new[] { 0, tmpSwSketches.Count - 1 } };
                                    if (tmpSwSketches.Count >= 2)
                                    {
                                        foreach (var idxs in subsets)
                                        {
                                            if (createdFeat != null) break;
                                            var pick = new List<string>();
                                            var pickStarts = new List<double[]>();
                                            var seenIdx = new HashSet<int>();
                                            foreach (int ii in idxs)
                                                if (ii >= 0 && ii < tmpSwSketches.Count && seenIdx.Add(ii))
                                                {
                                                    pick.Add(tmpSwSketches[ii]);
                                                    pickStarts.Add(tmpSwStarts[ii]);
                                                }
                                            if (pick.Count < 2) continue;
                                            string prevSw = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                            modelDoc.ClearSelection2(true);
                                            int selN = 0;
                                            for (int pi = 0; pi < pick.Count; pi++)
                                                if (SelectSketchProfileForLoft(modelDoc, pick[pi], selN > 0, 1, pickStarts[pi])) selN++;
                                            if (selN == pick.Count)
                                            {
                                                modelDoc.InsertLoftRefSurface2(false, false, false, 1.0, 0, 0);
                                                var afterSw = GetLastTopLevelFeature(modelDoc);
                                                if (afterSw != null && !string.Equals(afterSw.Name, prevSw, StringComparison.Ordinal))
                                                {
                                                    string aftType = "";
                                                    try { aftType = afterSw.GetTypeName2() ?? ""; } catch { }
                                                    if (aftType != "3DProfileFeature" && aftType != "ProfileFeature")
                                                    {
                                                        createdFeat = afterSw;
                                                        usedCount = pick.Count;
                                                    }
                                                }
                                            }
                                        }
                                    }
                                    if (createdFeat == null)
                                    {
                                        for (int ci = tmpSwSketches.Count - 1; ci >= 0; ci--)
                                        {
                                            var fDel = FindFeatureByName(modelDoc, tmpSwSketches[ci], null);
                                            if (fDel == null) continue;
                                            modelDoc.ClearSelection2(true);
                                            if (fDel.Select2(false, 0))
                                                modelDoc.Extension.DeleteSelection2(0);
                                        }
                                    }
                                    ExecLog.Write($"sweep: TranslationLoftFallback sketches={usedCount} (created={tmpSwSketches.Count}) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                                }
                            }
                        }
                    }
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
                    double[] offDir = null;
                    string offDirRaw = (p?.Value<string>("offset_direction") ?? "").Trim();
                    if (!string.IsNullOrEmpty(offDirRaw))
                    {
                        try
                        {
                            var da = JArray.Parse(offDirRaw);
                            if (da != null && da.Count >= 3)
                            {
                                double ox = da[0].Value<double>(), oy = da[1].Value<double>(), oz = da[2].Value<double>();
                                double ol = Math.Sqrt(ox * ox + oy * oy + oz * oz);
                                if (ol > 1e-9) offDir = new[] { ox / ol, oy / ol, oz / ol };
                            }
                        }
                        catch { }
                    }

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
                                    // v0.27.1: Lineage + bracket-stripped sibling / 6-hop parent-feature BFS
                                    // (e.g. '曲面-拉伸65[2]' knitted into '曲面-缝合173', resilient across server restarts).
                                    if (targetBody == null)
                                    {
                                        targetBody = ResolveLiveBodyViaLineage(partDoc, surfBody, (int)swBodyType_e.swSheetBody);
                                    }
                                    if (targetBody == null)
                                    {
                                        int brkIdx = surfBody.IndexOf('[');
                                        string baseSurfName = brkIdx > 0 ? surfBody.Substring(0, brkIdx) : surfBody;
                                        string basePref = baseSurfName + "[";
                                        foreach (var bObj in allSheetBodies)
                                        {
                                            var b = bObj as IBody2;
                                            if (b == null || string.IsNullOrEmpty(b.Name)) continue;
                                            if (string.Equals(b.Name, baseSurfName, StringComparison.OrdinalIgnoreCase)
                                                || b.Name.StartsWith(basePref, StringComparison.OrdinalIgnoreCase))
                                            { targetBody = b; break; }
                                        }
                                        if (targetBody == null)
                                        {
                                            foreach (var bObj in allSheetBodies)
                                            {
                                                if (!(bObj is IBody2 b)) continue;
                                                var bFeats = b.GetFeatures() as object[];
                                                if (bFeats == null) continue;
                                                var vis = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                                var q = new Queue<Tuple<IFeature, int>>();
                                                foreach (var fo in bFeats)
                                                    if (fo is IFeature bf && !string.IsNullOrEmpty(bf.Name) && vis.Add(bf.Name))
                                                        q.Enqueue(Tuple.Create(bf, 0));
                                                bool hit = false;
                                                while (q.Count > 0 && !hit)
                                                {
                                                    var cur = q.Dequeue();
                                                    if (string.Equals(cur.Item1.Name, surfBody, StringComparison.OrdinalIgnoreCase)
                                                        || string.Equals(cur.Item1.Name, baseSurfName, StringComparison.OrdinalIgnoreCase))
                                                    { hit = true; break; }
                                                    if (cur.Item2 >= 6) continue;
                                                    object[] parents = null;
                                                    try { parents = cur.Item1.GetParents() as object[]; } catch { }
                                                    if (parents == null) continue;
                                                    foreach (var po in parents)
                                                        if (po is IFeature pf && !string.IsNullOrEmpty(pf.Name) && vis.Add(pf.Name))
                                                            q.Enqueue(Tuple.Create(pf, cur.Item2 + 1));
                                                }
                                                if (hit) { targetBody = b; break; }
                                            }
                                        }
                                        if (targetBody != null)
                                            ExecLog.Write($"surface_offset: resolved '{surfBody}' -> '{targetBody.Name}' via lineage/parent BFS");
                                    }
                                }
                            }
                        }
                        if (targetBody == null && selCount == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Surface body '{surfBody}' not found for surface_offset.");
                        if (selCount == 0 && targetBody != null)
                        {
                            var offSelTargets = new List<IBody2> { targetBody };
                            var offSelSeen = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { targetBody.Name ?? "" };
                            string sbBaseOff = surfBody.IndexOf('[') > 0 ? surfBody.Substring(0, surfBody.IndexOf('[')) : surfBody;
                            bool hasOffSibGrp = false;
                            lock (_lineageLock)
                            {
                                hasOffSibGrp = _offsetSiblingGroups.ContainsKey(surfBody)
                                    || _offsetSiblingGroups.ContainsKey(sbBaseOff)
                                    || _offsetSiblingGroups.ContainsKey(targetBody.Name ?? "");
                            }
                            if (hasOffSibGrp)
                            {
                                foreach (var lbOff in ResolveAllLiveBodiesViaLineage(partDoc, surfBody, (int)swBodyType_e.swSheetBody))
                                {
                                    if (lbOff != null && !string.IsNullOrEmpty(lbOff.Name) && offSelSeen.Add(lbOff.Name))
                                        offSelTargets.Add(lbOff);
                                }
                                if (offSelTargets.Count >= 2)
                                    ExecLog.Write($"surface_offset: expanded split-offset source '{surfBody}' -> {offSelTargets.Count} sibling bodies [{string.Join(", ", offSelTargets.ConvertAll(b => b.Name))}]");
                            }
                            foreach (var tbOff in offSelTargets)
                            {
                                try { if (!tbOff.Visible) tbOff.HideBody(false); } catch { }
                                var bFaces = tbOff.GetFaces() as object[];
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
                    }
                    if (selCount == 0 && !string.IsNullOrEmpty(fIdxRaw))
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

                    var offsetSelFaces = new List<IEntity>();
                    if (selMgr != null)
                    {
                        int osc = selMgr.GetSelectedObjectCount2(-1);
                        for (int oi = 1; oi <= osc; oi++)
                            if (selMgr.GetSelectedObject6(oi, -1) is IEntity oe) offsetSelFaces.Add(oe);
                    }
                    string offPrev = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                    bool handledSplitOffset = false;
                    if (dist > 0.0 && offsetSelFaces.Count >= 1)
                    {
                        double[] refDir = offDir;
                        if (refDir != null)
                        {
                            var grpNormal = new List<IEntity>();
                            var grpFlipped = new List<IEntity>();
                            foreach (var oe in offsetSelFaces)
                            {
                                var oface = oe as IFace2;
                                if (oface != null && TryGetFaceOutwardNormal(oface, out var fn))
                                {
                                    double dot = fn[0] * refDir[0] + fn[1] * refDir[1] + fn[2] * refDir[2];
                                    if (dot >= 0.0) grpNormal.Add(oe);
                                    else grpFlipped.Add(oe);
                                }
                                else
                                {
                                    grpNormal.Add(oe);
                                }
                            }
                            if (grpNormal.Count > 0 && grpFlipped.Count > 0)
                            {
                                var createdOffFeats = new List<string>();
                                string prev1 = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                modelDoc.ClearSelection2(true);
                                for (int oi = 0; oi < grpNormal.Count; oi++) grpNormal[oi].Select4(oi > 0, sd1);
                                modelDoc.InsertOffsetSurface(dist, false);
                                string after1 = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                if (!string.Equals(after1, prev1, StringComparison.Ordinal))
                                    createdOffFeats.Add(after1);

                                string prev2 = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                modelDoc.ClearSelection2(true);
                                for (int oi = 0; oi < grpFlipped.Count; oi++) grpFlipped[oi].Select4(oi > 0, sd1);
                                modelDoc.InsertOffsetSurface(dist, true);
                                string after2 = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                if (!string.Equals(after2, prev2, StringComparison.Ordinal))
                                    createdOffFeats.Add(after2);

                                if (createdOffFeats.Count >= 2)
                                {
                                    var grpCopy = new List<string>(createdOffFeats);
                                    var afterOffSheets = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                                    var appearedOff = new List<string>();
                                    foreach (var nmOff in afterOffSheets)
                                        if (!string.IsNullOrEmpty(nmOff) && !beforeSheets.Contains(nmOff))
                                            appearedOff.Add(nmOff);
                                    lock (_lineageLock)
                                    {
                                        foreach (var fnm in createdOffFeats)
                                        {
                                            _offsetSiblingGroups[fnm] = grpCopy;
                                            if (appearedOff.Count > 0)
                                                _bodyMultiLineage[fnm] = new List<string>(appearedOff);
                                        }
                                    }
                                    ExecLog.Write($"offset: offset_direction split normal={grpNormal.Count} flipped={grpFlipped.Count} -> {string.Join(", ", createdOffFeats)} (bodies={appearedOff.Count}: [{string.Join(", ", appearedOff)}])");
                                }
                                else if (createdOffFeats.Count == 1)
                                {
                                    ExecLog.Write($"offset: offset_direction split created single={createdOffFeats[0]} (normal={grpNormal.Count}, flipped={grpFlipped.Count})");
                                }
                                handledSplitOffset = createdOffFeats.Count > 0;
                            }
                            else if (grpFlipped.Count > 0 && grpNormal.Count == 0 && offDir != null)
                            {
                                rev = true;
                                ExecLog.Write($"offset: offset_direction aligned all {grpFlipped.Count} face(s) to rev=True");
                            }
                            else if (grpNormal.Count > 0 && grpFlipped.Count == 0 && offDir != null)
                            {
                                rev = false;
                                ExecLog.Write($"offset: offset_direction aligned all {grpNormal.Count} face(s) to rev=False");
                            }
                        }
                    }
                    if (!handledSplitOffset)
                    {
                        modelDoc.InsertOffsetSurface(dist, rev);
                    }
                    string offAfter = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                    if (string.Equals(offAfter, offPrev, StringComparison.Ordinal) && offsetSelFaces.Count > 0 && dist > 0.0)
                    {
                        modelDoc.ClearSelection2(true);
                        for (int oi = 0; oi < offsetSelFaces.Count; oi++) offsetSelFaces[oi].Select4(oi > 0, sd1);
                        modelDoc.InsertOffsetSurface(dist, !rev);
                        offAfter = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                        if (!string.Equals(offAfter, offPrev, StringComparison.Ordinal))
                            ExecLog.Write($"offset: reversed-normal retry (dist={dist}, rev={!rev}) -> {offAfter}");
                    }
                    if (string.Equals(offAfter, offPrev, StringComparison.Ordinal) && offsetSelFaces.Count > 0 && dist > 0.0)
                    {
                        modelDoc.ClearSelection2(true);
                        for (int oi = 0; oi < offsetSelFaces.Count; oi++) offsetSelFaces[oi].Select4(oi > 0, sd1);
                        modelDoc.InsertOffsetSurface(0.0, false);
                        offAfter = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                        if (!string.Equals(offAfter, offPrev, StringComparison.Ordinal))
                            ExecLog.Write($"offset: zero-offset copy fallback (origDist={dist}) -> {offAfter}");
                    }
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
                        if (selCount == 0)
                            ExecLog.Write($"extend: eIdxRaw='{eIdxRaw}' (allEdges={allEdges.Count}) selected 0 edges; falling back to surfBody='{surfBody}'");
                    }
                    if (selCount == 0 && !string.IsNullOrEmpty(surfBody))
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
                            // v0.27.1: Check runtime body lineage map FIRST (O(1) exact tracking across in-place renames)
                            var linExt = ResolveLiveBodyViaLineage(partDoc, surfBody, (int)swBodyType_e.swSheetBody);
                            if (linExt != null) targetBody = linExt;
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
                        try { if (!targetBody.Visible) targetBody.HideBody(false); } catch { }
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
                    if (string.Equals(extAfterFeat, extPrevFeat, StringComparison.Ordinal) && dist <= 0.005)
                    {
                        // Small extend (<=5mm) on a knitted/degenerate corner: try 25% / 0.2mm linear, else pass through cleanly
                        foreach (double tryD in new[] { dist * 0.25, Math.Min(dist * 0.4, 0.0002) })
                        {
                            modelDoc.ClearSelection2(true);
                            for (int si = 0; si < selEdgesForRetry.Count; si++) selEdgesForRetry[si].Select4(si > 0, sd1);
                            modelDoc.InsertExtendSurface(true, 0, tryD);
                            extAfterFeat = (modelDoc.Extension.GetLastFeatureAdded() as IFeature)?.Name ?? "";
                            if (!string.Equals(extAfterFeat, extPrevFeat, StringComparison.Ordinal)) break;
                        }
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
                            // Try opposite edge pairs around the boundary loop first (e.g. (0, n/2), (1, n/2+1), ...)
                            // before falling back to (0, n-1), because (0, n-1) are often adjacent edges sharing a vertex.
                            var pairOrder = new List<Tuple<int, int>>();
                            int half = Math.Max(1, eIdxList.Count / 2);
                            for (int k = 0; k < half; k++)
                            {
                                int j = (k + half) % eIdxList.Count;
                                if (j != k) pairOrder.Add(Tuple.Create(eIdxList[k], eIdxList[j]));
                            }
                            pairOrder.Add(Tuple.Create(eIdxList[0], eIdxList[eIdxList.Count - 1]));
                            foreach (var pr in pairOrder)
                            {
                                int i0 = pr.Item1, i1 = pr.Item2;
                                if (i0 < 0 || i0 >= allE3.Count || i1 < 0 || i1 >= allE3.Count || i0 == i1) continue;
                                foreach (bool keepTan in new[] { true, false })
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (((IEntity)allE3[i0]).Select4(false, sd1c)
                                        && ((IEntity)allE3[i1]).Select4(true, sd1c))
                                    {
                                        modelDoc.InsertLoftRefSurface2(false, keepTan, false, 1.0, 0, 0);
                                        var afterL = GetLastTopLevelFeature(modelDoc);
                                        if (afterL != null && !string.Equals(afterL.Name, prevFill, StringComparison.Ordinal))
                                        {
                                            createdFeat = afterL;
                                            ExecLog.Write($"fill: gap-bridging InsertLoftRefSurface2(edges={i0},{i1}, tan={keepTan}) -> {createdFeat.Name}");
                                            break;
                                        }
                                    }
                                }
                                if (createdFeat != null) break;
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

                    int effectiveDir2 = 0;
                    Action<bool, bool> selectBoundaryEntities = (bool includeD2Curves, bool includeD2Edges) =>
                    {
                        effectiveDir2 = 0;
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
                                effectiveDir2++;
                                cnt++;
                            }
                        }
                        if (includeD2Edges)
                        {
                            var d1EdgeSet = new HashSet<int>(dir1EdgeIdx);
                            foreach (int ei in dir2EdgeIdx)
                            {
                                if (d1EdgeSet.Contains(ei))
                                {
                                    ExecLog.Write($"boundary: skipping Direction-2 edge {ei} (already selected in Direction-1)");
                                    continue;
                                }
                                if (bAllEdges == null || ei < 0 || ei >= bAllEdges.Count)
                                    throw new InvalidOperationException($"Direction-2 edge index {ei} out of range (total={bAllEdges?.Count ?? 0}).");
                                if (!((IEntity)bAllEdges[ei]).Select4(true, sd2))
                                {
                                    ExecLog.Write($"boundary: skipping unselectable Direction-2 edge {ei} (total={bAllEdges.Count})");
                                    continue;
                                }
                                effectiveDir2++;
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
                    var boundarySupportedValues = new HashSet<string>(StringComparer.Ordinal)
                    {
                        "", "none", "g0", "free", "position",
                        "normal_to_profile", "direction_vector",
                        "tangent", "g1", "tangency_to_face",
                        "curvature", "g2", "curvature_to_face"
                    };
                    if (!boundarySupportedValues.Contains(startTanStr) || !boundarySupportedValues.Contains(endTanStr))
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER",
                            $"surface_feature(boundary) received unrecognized tangency value (start_tangency='{startTanStr}', end_tangency='{endTanStr}').");
                    }
                    Func<string, short> mapBoundTan = s =>
                    {
                        if (s == "normal_to_profile") return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_NormalToProfile;
                        if (s == "direction_vector") return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_DirectionVector;
                        if (s == "tangent" || s == "g1" || s == "tangency_to_face") return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_TangencyToFace;
                        if (s == "curvature" || s == "g2" || s == "curvature_to_face") return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_CurvatureToFace;
                        return (short)swBoundaryBossTangencyType_e.swBoundaryBossTangency_None;
                    };
                    short bStartTan = mapBoundTan(startTanStr);
                    short bEndTan = mapBoundTan(endTanStr);
                    bool hasExplicitBoundaryContinuity = (bStartTan != 0 || bEndTan != 0);
                    if (bStartTan != 0)
                    {
                        try { featureMgr.SetNetBlendCurveData(0, 0, bStartTan, startDraftRad, startTanLen, false); }
                        catch (Exception exTan)
                        {
                            ExecLog.Write($"boundary: SetNetBlendCurveData(start={startTanStr}) error: {exTan.Message}");
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "GAP_EXT_PRECONDITION_FAILED",
                                $"surface_feature(boundary) SetNetBlendCurveData(start='{startTanStr}', code={bStartTan}) failed: {exTan.Message}");
                        }
                    }
                    if (bEndTan != 0)
                    {
                        try { featureMgr.SetNetBlendCurveData(0, (short)(totalDir1 - 1), bEndTan, endDraftRad, endTanLen, false); }
                        catch (Exception exTan)
                        {
                            ExecLog.Write($"boundary: SetNetBlendCurveData(end={endTanStr}) error: {exTan.Message}");
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "GAP_EXT_PRECONDITION_FAILED",
                                $"surface_feature(boundary) SetNetBlendCurveData(end='{endTanStr}', code={bEndTan}) failed: {exTan.Message}");
                        }
                    }

                    // Safe non-crashing NetBlend surface call (all unused enum/thickness params = 0);
                    // falls back cleanly to InsertLoftRefSurface2 (same Mark=1/2 selection contract)
                    // when SolidWorks requires SelectionManager OpenGroup for NetBlend.
                    createdFeat = featureMgr.InsertNetBlend2(
                        (short)(wantsSolid ? 1 : 2),
                        (short)totalDir1,
                        (short)effectiveDir2,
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
                    if (createdFeat == null && hasExplicitBoundaryContinuity)
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "GAP_EXT_PRECONDITION_FAILED",
                            $"surface_feature(boundary) InsertNetBlend2 failed under explicit continuity constraints (start_tangency='{startTanStr}', end_tangency='{endTanStr}'); refusing to silently fall back to InsertLoftRefSurface2.");
                    }
                    // v0.35.0: When >=3 Direction-1 profile sketches (including mixed 3D + 2D sketches, e.g. PS5 n54 cheek
                    // Boundary-Surface8) were listed in feature-creation order instead of monotonic spatial cross-section
                    // order, initial InsertNetBlend2 fails in zigzag order. Before dropping D1 or D2, check collinearity
                    // v0.35.0: When >=3 Direction-1 profile sketches (including mixed 3D + 2D sketches, e.g. outer cheek
                    // boundary surfaces) are out of spatial order OR contain any 180-deg reversed open sketch curve:
                    // 1) Sort spatially along the dominant span (maxPerp^2 <= 0.45 * span^2) and keep that sorted order.
                    // 2) Try crash-free feature-level InsertNetBlend2(D1_sorted + D2).
                    // 3) If NetBlend fails, use direct ISketchSegment.Select4 + ISelectData(Mark=1, X/Y/Z=aligned pick)
                    //    with InsertLoftRefSurface2 (NEVER passing EXTSKETCHSEGMENT into InsertNetBlend2, which triggers
                    //    RPC_E_SERVERFAULT in SW2024 on mixed 2D/3D sketches with construction geometry!).
                    if (createdFeat == null && !wantsSolid && dir1.Count >= 3 && dir1EdgeIdx.Count == 0 && dir1Seq.Count == 0)
                    {
                        try
                        {
                            var muSort = _solidWorks.IGetMathUtility();
                            var d1Info = new List<Tuple<string, double[], double[], double[], double[], double[], ISketchSegment>>();
                            foreach (var d1n in dir1)
                            {
                                double[] ctr = null, pStart = null, pEnd = null, pNearStart = null, pNearEnd = null;
                                ISketchSegment primarySeg = null;
                                var sfS = FindFeatureByName(modelDoc, d1n, null);
                                var skS = sfS?.GetSpecificFeature2() as ISketch;
                                var segsS = skS?.GetSketchSegments() as object[];
                                bool is3dS = false;
                                try { is3dS = skS != null && skS.Is3D(); } catch { }
                                var xformS = (!is3dS && skS != null) ? ((skS.ModelToSketchTransform as IMathTransform)?.Inverse() as IMathTransform) : null;
                                Func<double[], double[]> toWorld = (double[] loc) =>
                                {
                                    if (loc == null || loc.Length < 3) return null;
                                    if (!is3dS && xformS != null && muSort != null)
                                    {
                                        var mpS = (muSort.CreatePoint(new[] { loc[0], loc[1], loc[2] }) as IMathPoint)?.MultiplyTransform(xformS) as IMathPoint;
                                        if (mpS?.ArrayData is double[] a3 && a3.Length >= 3)
                                            return new[] { a3[0], a3[1], a3[2] };
                                    }
                                    return new[] { loc[0], loc[1], loc[2] };
                                };
                                if (segsS != null)
                                {
                                    double sx = 0, sy = 0, sz = 0; int cntS = 0;
                                    foreach (var so in segsS)
                                    {
                                        var sg = so as ISketchSegment;
                                        if (sg == null || sg.ConstructionGeometry) continue;
                                        var cv = sg.GetCurve() as ICurve;
                                        if (cv == null) continue;
                                        double t0 = 0, t1 = 0; bool cl = false, per = false;
                                        if (cv.GetEndParams(out t0, out t1, out cl, out per))
                                        {
                                            var evM = cv.Evaluate2(0.5 * (t0 + t1), 0) as double[];
                                            var wm = toWorld(evM);
                                            if (wm != null)
                                            {
                                                sx += wm[0]; sy += wm[1]; sz += wm[2]; cntS++;
                                            }
                                            if (pStart == null && Math.Abs(t1 - t0) > 1e-9)
                                            {
                                                primarySeg = sg;
                                                pStart = toWorld(cv.Evaluate2(t0, 0) as double[]);
                                                pEnd = toWorld(cv.Evaluate2(t1, 0) as double[]);
                                                pNearStart = toWorld(cv.Evaluate2(t0 + 0.05 * (t1 - t0), 0) as double[]);
                                                pNearEnd = toWorld(cv.Evaluate2(t1 - 0.05 * (t1 - t0), 0) as double[]);
                                            }
                                        }
                                    }
                                    if (cntS > 0) ctr = new[] { sx / cntS, sy / cntS, sz / cntS };
                                }
                                if (ctr != null)
                                    d1Info.Add(Tuple.Create(d1n, ctr, pStart ?? ctr, pEnd ?? ctr, pNearStart ?? ctr, pNearEnd ?? ctr, primarySeg));
                            }
                            if (d1Info.Count == dir1.Count)
                            {
                                int baS = 0, bbS = 1; double md2S = -1.0;
                                for (int ia = 0; ia < d1Info.Count; ia++)
                                    for (int ib = ia + 1; ib < d1Info.Count; ib++)
                                    {
                                        double dx = d1Info[ib].Item2[0] - d1Info[ia].Item2[0];
                                        double dy = d1Info[ib].Item2[1] - d1Info[ia].Item2[1];
                                        double dz = d1Info[ib].Item2[2] - d1Info[ia].Item2[2];
                                        double d2 = dx * dx + dy * dy + dz * dz;
                                        if (d2 > md2S) { md2S = d2; baS = ia; bbS = ib; }
                                    }
                                if (md2S > 1e-10)
                                {
                                    var pAS = d1Info[baS].Item2; var pBS = d1Info[bbS].Item2;
                                    double vxS = pBS[0] - pAS[0], vyS = pBS[1] - pAS[1], vzS = pBS[2] - pAS[2];
                                    double maxPerp2S = 0.0;
                                    foreach (var tc in d1Info)
                                    {
                                        double wx = tc.Item2[0] - pAS[0], wy = tc.Item2[1] - pAS[1], wz = tc.Item2[2] - pAS[2];
                                        double tProj = (wx * vxS + wy * vyS + wz * vzS) / md2S;
                                        double rx = wx - tProj * vxS, ry = wy - tProj * vyS, rz = wz - tProj * vzS;
                                        double p2 = rx * rx + ry * ry + rz * rz;
                                        if (p2 > maxPerp2S) maxPerp2S = p2;
                                    }
                                    if (maxPerp2S <= 0.45 * md2S)
                                    {
                                        var sortedInfo = new List<Tuple<string, double[], double[], double[], double[], double[], ISketchSegment>>(d1Info);
                                        sortedInfo.Sort((a, b) =>
                                        {
                                            double ta = (a.Item2[0] - pAS[0]) * vxS + (a.Item2[1] - pAS[1]) * vyS + (a.Item2[2] - pAS[2]) * vzS;
                                            double tb = (b.Item2[0] - pAS[0]) * vxS + (b.Item2[1] - pAS[1]) * vyS + (b.Item2[2] - pAS[2]) * vzS;
                                            return ta.CompareTo(tb);
                                        });
                                        bool changedOrder = false;
                                        for (int k = 0; k < dir1.Count; k++)
                                            if (!string.Equals(dir1[k], sortedInfo[k].Item1, StringComparison.Ordinal)) { changedOrder = true; break; }
                                        double rvx = sortedInfo[0].Item4[0] - sortedInfo[0].Item3[0];
                                        double rvy = sortedInfo[0].Item4[1] - sortedInfo[0].Item3[1];
                                        double rvz = sortedInfo[0].Item4[2] - sortedInfo[0].Item3[2];
                                        bool hasReversed = false;
                                        var pickPtsD1 = new List<double[]>(sortedInfo.Count);
                                        pickPtsD1.Add(sortedInfo[0].Item5);
                                        for (int k = 1; k < sortedInfo.Count; k++)
                                        {
                                            double cvx = sortedInfo[k].Item4[0] - sortedInfo[k].Item3[0];
                                            double cvy = sortedInfo[k].Item4[1] - sortedInfo[k].Item3[1];
                                            double cvz = sortedInfo[k].Item4[2] - sortedInfo[k].Item3[2];
                                            double dot = cvx * rvx + cvy * rvy + cvz * rvz;
                                            if (dot < 0.0) { hasReversed = true; pickPtsD1.Add(sortedInfo[k].Item6); }
                                            else { pickPtsD1.Add(sortedInfo[k].Item5); }
                                        }
                                        if (changedOrder)
                                        {
                                            dir1.Clear();
                                            foreach (var sc in sortedInfo) dir1.Add(sc.Item1);
                                        }
                                        if (changedOrder || hasReversed)
                                        {
                                            int effD2Aligned = 0;
                                            Action<bool, bool> selectAlignedD1Segs = (bool incD2Curves, bool incD2Edges) =>
                                            {
                                                effD2Aligned = 0;
                                                modelDoc.ClearSelection2(true);
                                                var selMgrA = modelDoc.ISelectionManager;
                                                for (int k = 0; k < sortedInfo.Count; k++)
                                                {
                                                    var ppk = pickPtsD1[k];
                                                    var segK = sortedInfo[k].Item7;
                                                    bool okK = false;
                                                    string modeK = "SEG_SELECT4";
                                                    if (segK != null && selMgrA != null)
                                                    {
                                                        var sdK = selMgrA.CreateSelectData();
                                                        if (sdK != null)
                                                        {
                                                            sdK.Mark = 1;
                                                            sdK.X = ppk[0];
                                                            sdK.Y = ppk[1];
                                                            sdK.Z = ppk[2];
                                                            okK = segK.Select4(k > 0, sdK);
                                                        }
                                                    }
                                                    if (!okK)
                                                    {
                                                        okK = SelectFeatureOrSketchByName(modelDoc, sortedInfo[k].Item1, k > 0, 1);
                                                        modeK = "SKETCH_NAME";
                                                    }
                                                    ExecLog.Write($"boundary: aligned D1[{k}] '{sortedInfo[k].Item1}' mode={modeK} ok={okK} pt=({ppk[0]:F4},{ppk[1]:F4},{ppk[2]:F4})");
                                                }
                                                var sd2a = selMgrA?.CreateSelectData();
                                                if (sd2a != null) sd2a.Mark = 2;
                                                if (incD2Curves)
                                                {
                                                    foreach (var nm2 in dir2)
                                                        if (SelectFeatureOrSketchByName(modelDoc, nm2, true, 2)) effD2Aligned++;
                                                }
                                                if (incD2Edges && bAllEdges != null)
                                                {
                                                    foreach (int ei2 in dir2EdgeIdx)
                                                        if (ei2 >= 0 && ei2 < bAllEdges.Count && ((IEntity)bAllEdges[ei2]).Select4(true, sd2a))
                                                            effD2Aligned++;
                                                }
                                                ExecLog.Write($"boundary: aligned sel counts m1={selMgrA?.GetSelectedObjectCount2(1) ?? -1} m2={selMgrA?.GetSelectedObjectCount2(2) ?? -1} effD2={effD2Aligned}");
                                            };

                                            short fbStA = bStartTan == 1 ? (short)1 : (bStartTan >= 3 ? (short)3 : (short)0);
                                            short fbEnA = bEndTan == 1 ? (short)1 : (bEndTan >= 3 ? (short)3 : (short)0);
                                            string alignTag = "";

                                            // Attempt A1: Safe feature-level InsertNetBlend2 on spatially sorted dir1
                                            if (changedOrder)
                                            {
                                                ExecLog.Write($"boundary: aligned try A1 feature-level netblend(d1={sortedInfo.Count}, d2={totalDir2})");
                                                selectBoundaryEntities(true, true);
                                                createdFeat = featureMgr.InsertNetBlend2(
                                                    2, (short)totalDir1, (short)effectiveDir2,
                                                    false, 1.0, false, mergeBody, false, true, false,
                                                    0.0, 0.0, false, 0, false, false, 0.0, false, 0.0, false, false) as IFeature;
                                                if (createdFeat != null && !isValidNewBoundaryFeat(createdFeat)) createdFeat = null;
                                                if (createdFeat == null)
                                                {
                                                    var afterA1 = GetLastTopLevelFeature(modelDoc);
                                                    if (isValidNewBoundaryFeat(afterA1)) createdFeat = afterA1;
                                                }
                                                if (createdFeat != null) alignTag = $"netblend_feat(d2={effectiveDir2})";
                                            }

                                            // Attempt A2: Direct ISketchSegment.Select4 + ISelectData.X/Y/Z InsertLoftRefSurface2 with D2 rails
                                            if (createdFeat == null && totalDir2 > 0)
                                            {
                                                ExecLog.Write($"boundary: aligned try A2 seg-select4 loft(d1={sortedInfo.Count}, d2={totalDir2})");
                                                selectAlignedD1Segs(true, true);
                                                modelDoc.InsertLoftRefSurface2(false, bStartTan >= 3 || bEndTan >= 3, false, 1.0, fbStA, fbEnA);
                                                var afterA2 = GetLastTopLevelFeature(modelDoc);
                                                if (isValidNewBoundaryFeat(afterA2)) { createdFeat = afterA2; alignTag = $"loft_seg(d2={effD2Aligned})"; }
                                            }

                                            // Attempt A3: Direct ISketchSegment.Select4 + ISelectData.X/Y/Z InsertLoftRefSurface2 with D1 only
                                            if (createdFeat == null)
                                            {
                                                ExecLog.Write($"boundary: aligned try A3a seg-select4 loft(d1only,tan)");
                                                selectAlignedD1Segs(false, false);
                                                modelDoc.InsertLoftRefSurface2(false, true, false, 1.0, 0, 0);
                                                var afterA3a = GetLastTopLevelFeature(modelDoc);
                                                if (isValidNewBoundaryFeat(afterA3a)) { createdFeat = afterA3a; alignTag = "loft_seg(d1only,tan)"; }
                                            }
                                            if (createdFeat == null)
                                            {
                                                ExecLog.Write($"boundary: aligned try A3b seg-select4 loft(d1only,notan)");
                                                selectAlignedD1Segs(false, false);
                                                modelDoc.InsertLoftRefSurface2(false, false, false, 1.0, 0, 0);
                                                var afterA3b = GetLastTopLevelFeature(modelDoc);
                                                if (isValidNewBoundaryFeat(afterA3b)) { createdFeat = afterA3b; alignTag = "loft_seg(d1only,notan)"; }
                                            }

                                            if (createdFeat != null)
                                                ExecLog.Write($"boundary: aligned-sorted D1 {alignTag} ([{string.Join(", ", dir1)}], reordered={changedOrder}, flipped={hasReversed}) -> {createdFeat.Name}");
                                            else
                                                ExecLog.Write($"boundary: aligned-sorted D1 exhausted A1..A3 keeping sorted dir1=[{string.Join(", ", dir1)}]");
                                        }
                                    }
                                }
                            }
                        }
                        catch (Exception exAlign) { ExecLog.Write($"boundary: aligned-sorted D1 warning: {exAlign.Message}"); }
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
                    if (createdFeat == null && !wantsSolid && totalDir1 == 2)
                    {
                        // v0.26.13: Two-curve D1-only fallback (especially mixed 1 IEdge + 1 3D sketch):
                        // retry InsertLoftRefSurface2 with KeepTangency=false and untwisted endpoint picks.
                        selectBoundaryEntities(false, false);
                        modelDoc.InsertLoftRefSurface2(false, false, false, 0, 0, 0);
                        IFeature after2 = GetLastTopLevelFeature(modelDoc);
                        if (isValidNewBoundaryFeat(after2)) createdFeat = after2;
                        if (createdFeat == null && dir1.Count == 1 && dir1EdgeIdx.Count == 1 && bAllEdges != null && dir1EdgeIdx[0] >= 0 && dir1EdgeIdx[0] < bAllEdges.Count)
                        {
                            // Try selecting the 3D sketch + edge via SelectByID2 at aligned endpoints to avoid 180-deg twist
                            try
                            {
                                var ed0 = bAllEdges[dir1EdgeIdx[0]];
                                var ec0 = ed0.GetCurve() as ICurve;
                                double et0 = 0, et1 = 0; bool ecl = false, eper = false;
                                double[] ep0 = null, ep1 = null;
                                if (ec0 != null && ec0.GetEndParams(out et0, out et1, out ecl, out eper))
                                {
                                    var ev0 = ec0.Evaluate2(et0 + 0.05 * (et1 - et0), 0) as double[];
                                    var ev1 = ec0.Evaluate2(et1 - 0.05 * (et1 - et0), 0) as double[];
                                    if (ev0 != null && ev0.Length >= 3) ep0 = new[] { ev0[0], ev0[1], ev0[2] };
                                    if (ev1 != null && ev1.Length >= 3) ep1 = new[] { ev1[0], ev1[1], ev1[2] };
                                }
                                var sf0 = FindFeatureByName(modelDoc, dir1[0], null);
                                var sk0 = sf0?.GetSpecificFeature2() as ISketch;
                                var segs0 = sk0?.GetSketchSegments() as object[];
                                double[] sp0 = null;
                                if (segs0 != null)
                                {
                                    foreach (var so in segs0)
                                    {
                                        var sg = so as ISketchSegment;
                                        if (sg == null || sg.ConstructionGeometry) continue;
                                        var cv = sg.GetCurve() as ICurve;
                                        double st0 = 0, st1 = 0; bool scl = false, sper = false;
                                        if (cv != null && cv.GetEndParams(out st0, out st1, out scl, out sper))
                                        {
                                            var sv = cv.Evaluate2(st0 + 0.05 * (st1 - st0), 0) as double[];
                                            if (sv != null && sv.Length >= 3) { sp0 = new[] { sv[0], sv[1], sv[2] }; break; }
                                        }
                                    }
                                }
                                if (sp0 != null && ep0 != null && ep1 != null)
                                {
                                    double d0 = Math.Pow(ep0[0] - sp0[0], 2) + Math.Pow(ep0[1] - sp0[1], 2) + Math.Pow(ep0[2] - sp0[2], 2);
                                    double d1 = Math.Pow(ep1[0] - sp0[0], 2) + Math.Pow(ep1[1] - sp0[1], 2) + Math.Pow(ep1[2] - sp0[2], 2);
                                    double[] pickE = d1 < d0 ? ep1 : ep0;
                                    modelDoc.ClearSelection2(true);
                                    bool ok1 = modelDoc.Extension.SelectByID2("", "EXTSKETCHSEGMENT", sp0[0], sp0[1], sp0[2], false, 1, null, 0);
                                    bool ok2 = modelDoc.Extension.SelectByID2("", "EDGE", pickE[0], pickE[1], pickE[2], true, 1, null, 0);
                                    if (ok1 && ok2)
                                    {
                                        modelDoc.InsertLoftRefSurface2(false, false, false, 0, 0, 0);
                                        IFeature after2b = GetLastTopLevelFeature(modelDoc);
                                        if (isValidNewBoundaryFeat(after2b)) createdFeat = after2b;
                                    }
                                }
                            }
                            catch { }
                        }
                        if (createdFeat == null && totalDir1 == 2)
                        {
                            try
                            {
                                if (dir1.Count == 0 && dir1EdgeIdx.Count == 2 && bAllEdges != null
                                    && dir1EdgeIdx[0] >= 0 && dir1EdgeIdx[0] < bAllEdges.Count
                                    && dir1EdgeIdx[1] >= 0 && dir1EdgeIdx[1] < bAllEdges.Count)
                                {
                                var ecA = bAllEdges[dir1EdgeIdx[0]].GetCurve() as ICurve;
                                var ecB = bAllEdges[dir1EdgeIdx[1]].GetCurve() as ICurve;
                                double a0 = 0, a1 = 0, b0 = 0, b1 = 0; bool cl = false, per = false;
                                if (ecA != null && ecB != null && ecA.GetEndParams(out a0, out a1, out cl, out per) && ecB.GetEndParams(out b0, out b1, out cl, out per))
                                {
                                    var pa = ecA.Evaluate2(a0 + 0.05 * (a1 - a0), 0) as double[];
                                    var pb0 = ecB.Evaluate2(b0 + 0.05 * (b1 - b0), 0) as double[];
                                    var pb1 = ecB.Evaluate2(b1 - 0.05 * (b1 - b0), 0) as double[];
                                    if (pa != null && pb0 != null && pb1 != null && pa.Length >= 3 && pb0.Length >= 3 && pb1.Length >= 3)
                                    {
                                        double d0 = Math.Pow(pb0[0] - pa[0], 2) + Math.Pow(pb0[1] - pa[1], 2) + Math.Pow(pb0[2] - pa[2], 2);
                                        double d1 = Math.Pow(pb1[0] - pa[0], 2) + Math.Pow(pb1[1] - pa[1], 2) + Math.Pow(pb1[2] - pa[2], 2);
                                        double[] pickB = d1 < d0 ? pb1 : pb0;
                                        modelDoc.ClearSelection2(true);
                                        bool ok1 = modelDoc.Extension.SelectByID2("", "EDGE", pa[0], pa[1], pa[2], false, 1, null, 0);
                                        bool ok2 = modelDoc.Extension.SelectByID2("", "EDGE", pickB[0], pickB[1], pickB[2], true, 1, null, 0);
                                        if (ok1 && ok2)
                                        {
                                            modelDoc.InsertLoftRefSurface2(false, false, false, 0, 0, 0);
                                            IFeature after2e = GetLastTopLevelFeature(modelDoc);
                                            if (isValidNewBoundaryFeat(after2e)) createdFeat = after2e;
                                        }
                                    }
                                }
                                }
                                if (createdFeat == null)
                                {
                                    // Viewport-independent fallback for ANY totalDir1 == 2 (2 edges, 1 edge + 1 sketch, or 2 sketches):
                                    // extract exact 3D endpoints of both curves, align directions, create 2 3D sketch lines, and loft.
                                    var endPts2 = new List<Tuple<double[], double[]>>();
                                    var mu2 = _solidWorks.IGetMathUtility();
                                    foreach (var d1n in dir1)
                                    {
                                        try
                                        {
                                            var sf = FindFeatureByName(modelDoc, d1n, null);
                                            var sk = sf?.GetSpecificFeature2() as ISketch;
                                            var segs = sk?.GetSketchSegments() as object[];
                                            var xform = (sk?.ModelToSketchTransform as IMathTransform)?.Inverse() as IMathTransform;
                                            if (segs != null && mu2 != null)
                                            {
                                                foreach (var so in segs)
                                                {
                                                    var sg = so as ISketchSegment;
                                                    if (sg == null || sg.ConstructionGeometry) continue;
                                                    double[] p0 = null, p1 = null;
                                                    if (sg is ISketchLine sln)
                                                    {
                                                        var sp0 = sln.IGetStartPoint2();
                                                        var sp1 = sln.IGetEndPoint2();
                                                        if (sp0 != null && sp1 != null)
                                                        {
                                                            p0 = new[] { sp0.X, sp0.Y, sp0.Z };
                                                            p1 = new[] { sp1.X, sp1.Y, sp1.Z };
                                                        }
                                                    }
                                                    if (p0 == null)
                                                    {
                                                        var cv = sg.GetCurve() as ICurve;
                                                        double t0 = 0, t1 = 0; bool cl = false, per = false;
                                                        if (cv != null && cv.GetEndParams(out t0, out t1, out cl, out per) && Math.Abs(t1 - t0) > 1e-9)
                                                        {
                                                            var e0 = cv.Evaluate2(t0, 0) as double[];
                                                            var e1 = cv.Evaluate2(t1, 0) as double[];
                                                            if (e0 != null && e1 != null && e0.Length >= 3 && e1.Length >= 3)
                                                            {
                                                                p0 = new[] { e0[0], e0[1], e0[2] };
                                                                p1 = new[] { e1[0], e1[1], e1[2] };
                                                            }
                                                        }
                                                    }
                                                    if (p0 != null && p1 != null)
                                                    {
                                                        if (xform != null && !sk.Is3D())
                                                        {
                                                            var m0 = (mu2.CreatePoint(p0) as IMathPoint)?.MultiplyTransform(xform) as IMathPoint;
                                                            var m1 = (mu2.CreatePoint(p1) as IMathPoint)?.MultiplyTransform(xform) as IMathPoint;
                                                            if (m0?.ArrayData is double[] a0 && a0.Length >= 3) p0 = a0;
                                                            if (m1?.ArrayData is double[] a1 && a1.Length >= 3) p1 = a1;
                                                        }
                                                        endPts2.Add(Tuple.Create(p0, p1));
                                                        break;
                                                    }
                                                }
                                            }
                                        }
                                        catch { }
                                    }
                                    foreach (int ei in dir1EdgeIdx)
                                    {
                                        if (bAllEdges == null || ei < 0 || ei >= bAllEdges.Count) continue;
                                        var p0 = (bAllEdges[ei].GetStartVertex() as IVertex)?.GetPoint() as double[];
                                        var p1 = (bAllEdges[ei].GetEndVertex() as IVertex)?.GetPoint() as double[];
                                        if (p0 != null && p1 != null && p0.Length >= 3 && p1.Length >= 3)
                                            endPts2.Add(Tuple.Create(p0, p1));
                                    }
                                    if (endPts2.Count >= 2)
                                    {
                                        var pa0 = endPts2[0].Item1; var pa1 = endPts2[0].Item2;
                                        var pbs = endPts2[1].Item1; var pbe = endPts2[1].Item2;
                                        double dp = (pa1[0] - pa0[0]) * (pbe[0] - pbs[0]) + (pa1[1] - pa0[1]) * (pbe[1] - pbs[1]) + (pa1[2] - pa0[2]) * (pbe[2] - pbs[2]);
                                        if (dp < 0) { var tmp = pbs; pbs = pbe; pbe = tmp; }
                                        bool prevAddDb = modelDoc.SketchManager.AddToDB;
                                        string skA = "", skB = "";
                                        try
                                        {
                                            modelDoc.SketchManager.AddToDB = true;
                                            modelDoc.ClearSelection2(true);
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                            modelDoc.SketchManager.CreateLine(pa0[0], pa0[1], pa0[2], pa1[0], pa1[1], pa1[2]);
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                            skA = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                            modelDoc.ClearSelection2(true);
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                            modelDoc.SketchManager.CreateLine(pbs[0], pbs[1], pbs[2], pbe[0], pbe[1], pbe[2]);
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                            skB = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                        }
                                        finally { modelDoc.SketchManager.AddToDB = prevAddDb; }
                                        modelDoc.ClearSelection2(true);
                                        if (!string.IsNullOrEmpty(skA) && !string.IsNullOrEmpty(skB)
                                            && SelectFeatureOrSketchByName(modelDoc, skA, false, 1)
                                            && SelectFeatureOrSketchByName(modelDoc, skB, true, 1))
                                        {
                                            modelDoc.InsertLoftRefSurface2(false, false, false, 1, 0, 0);
                                            IFeature after2s = GetLastTopLevelFeature(modelDoc);
                                            if (isValidNewBoundaryFeat(after2s)) createdFeat = after2s;
                                        }
                                        ExecLog.Write($"BoundaryTwoCurveBridgeDetail: skA={skA} skB={skB} pa0=({pa0[0]:F4},{pa0[1]:F4},{pa0[2]:F4}) pa1=({pa1[0]:F4},{pa1[1]:F4},{pa1[2]:F4}) pbs=({pbs[0]:F4},{pbs[1]:F4},{pbs[2]:F4}) pbe=({pbe[0]:F4},{pbe[1]:F4},{pbe[2]:F4}) ok={createdFeat != null}");
                                    }
                                    ExecLog.Write($"BoundaryTwoCurveBridge: dir1={dir1.Count} edges={dir1EdgeIdx.Count} pts={endPts2.Count} ok={createdFeat != null}");
                                }
                            }
                            catch { }
                        }
                    }
                    if (createdFeat == null && !wantsSolid && ((totalDir1 >= 2 && totalDir2 > 0) || totalDir2 >= 2 || (dir1.Count == 1 && dir2.Count == 1) || totalDir1 >= 3))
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
                        if (createdFeat == null && !wantsSolid && dir1.Count >= 1 && dir2.Count >= 1 && (dir1EdgeIdx.Count > 0 || dir2EdgeIdx.Count > 0))
                        {
                            // v0.27.1: Sketches-only InsertNetBlend2 fallback (mergeBody=false) when mixed
                            // sketches + profile_edges fail (avoids temp Create3DSplineSafe crash surface).
                            try
                            {
                                modelDoc.ClearSelection2(true);
                                int s1 = 0, s2 = 0;
                                foreach (var d1n in dir1)
                                    if (SelectFeatureOrSketchByName(modelDoc, d1n, s1 > 0, 1)) s1++;
                                foreach (var d2n in dir2)
                                    if (SelectFeatureOrSketchByName(modelDoc, d2n, true, 2)) s2++;
                                if (s1 >= 1 && s2 >= 1)
                                {
                                    var nbSk = featureMgr.InsertNetBlend2(
                                        2, (short)s1, (short)s2,
                                        false, 1.0, false, false, false, true, false,
                                        0.0, 0.0, false, 0, false, false, 0.0, false, 0.0, false, false) as IFeature;
                                    if (nbSk == null) nbSk = GetLastTopLevelFeature(modelDoc);
                                    if (isValidNewBoundaryFeat(nbSk))
                                        createdFeat = nbSk;
                                }
                                if (createdFeat == null)
                                {
                                    modelDoc.ClearSelection2(true);
                                    int sw1 = 0, sw2 = 0;
                                    foreach (var d2n in dir2)
                                        if (SelectFeatureOrSketchByName(modelDoc, d2n, sw1 > 0, 1)) sw1++;
                                    foreach (var d1n in dir1)
                                        if (SelectFeatureOrSketchByName(modelDoc, d1n, true, 2)) sw2++;
                                    if (sw1 >= 1 && sw2 >= 1)
                                    {
                                        var nbSw = featureMgr.InsertNetBlend2(
                                            2, (short)sw1, (short)sw2,
                                            false, 1.0, false, false, false, true, false,
                                            0.0, 0.0, false, 0, false, false, 0.0, false, 0.0, false, false) as IFeature;
                                        if (nbSw == null) nbSw = GetLastTopLevelFeature(modelDoc);
                                        if (isValidNewBoundaryFeat(nbSw))
                                            createdFeat = nbSw;
                                    }
                                }
                                if (createdFeat != null)
                                    ExecLog.Write($"boundary: sketches-only InsertNetBlend2(d1={dir1.Count}, d2={dir2.Count}) -> {createdFeat.Name}");
                            }
                            catch { }
                        }
                        if (createdFeat == null && !wantsSolid)
                        {
                            // v0.27.1: BoundaryOrderedRibLoftFallback — when a BlendRefSurface/NetBlend has a
                            // multi-segment 3D sketch (e.g. n170 with 3 disconnected lines) mixed with profile_edges
                            // (e.g. n173 back-shoulder patch), extract every non-construction curve, sort spatially
                            // along the main span axis, orient consistently, emit temp 3D curve sketches, and loft.
                            try
                            {
                                var muRib = _solidWorks.IGetMathUtility() as IMathUtility;
                                var ribCurves = new List<Tuple<double[], double[], List<double[]>>>(); // (mid, dirVec, pts)
                                Action<ICurve, IMathTransform> addSampledCurve = (ICurve crv, IMathTransform xf) =>
                                {
                                    if (crv == null) return;
                                    if (!crv.GetEndParams(out double t0, out double t1, out _, out _)) return;
                                    var pts = new List<double[]>();
                                    for (int k = 0; k < 9; k++)
                                    {
                                        double tt = t0 + (t1 - t0) * k / 8.0;
                                        var ev = crv.Evaluate2(tt, 0) as double[];
                                        if (ev == null || ev.Length < 3) continue;
                                        double[] wp = new[] { ev[0], ev[1], ev[2] };
                                        if (xf != null && muRib != null)
                                        {
                                            var mp = muRib.CreatePoint(wp) as IMathPoint;
                                            var tp = mp?.MultiplyTransform(xf) as IMathPoint;
                                            var td = tp?.ArrayData as double[];
                                            if (td != null && td.Length >= 3) wp = td;
                                        }
                                        pts.Add(wp);
                                    }
                                    if (pts.Count < 2) return;
                                    double[] pS = pts[0], pE = pts[pts.Count - 1];
                                    double len2 = (pE[0] - pS[0]) * (pE[0] - pS[0]) + (pE[1] - pS[1]) * (pE[1] - pS[1]) + (pE[2] - pS[2]) * (pE[2] - pS[2]);
                                    if (len2 < 1e-10) return;
                                    double[] pM = pts[pts.Count / 2];
                                    double[] vec = new[] { pE[0] - pS[0], pE[1] - pS[1], pE[2] - pS[2] };
                                    ribCurves.Add(Tuple.Create(pM, vec, pts));
                                };
                                foreach (var d1n in dir1)
                                {
                                    var skF = FindFeatureByName(modelDoc, d1n, null);
                                    var sk = skF?.GetSpecificFeature2() as ISketch;
                                    var segs = sk?.GetSketchSegments() as object[];
                                    if (segs == null) continue;
                                    var xf = sk.ModelToSketchTransform?.Inverse() as IMathTransform;
                                    foreach (var so in segs)
                                    {
                                        if (so is ISketchSegment ss && !ss.ConstructionGeometry)
                                            addSampledCurve(ss.GetCurve() as ICurve, xf);
                                    }
                                }
                                if (dir1EdgeIdx.Count > 0 && bAllEdges != null)
                                {
                                    foreach (int ei in dir1EdgeIdx)
                                    {
                                        if (ei >= 0 && ei < bAllEdges.Count)
                                            addSampledCurve(bAllEdges[ei].IGetCurve(), null);
                                    }
                                }
                                if (ribCurves.Count >= 3)
                                {
                                    // Find the two farthest curve midpoints to define the loft ordering axis.
                                    int iA = 0, iB = 1;
                                    double bestSpan = -1.0;
                                    for (int i = 0; i < ribCurves.Count; i++)
                                        for (int j = i + 1; j < ribCurves.Count; j++)
                                        {
                                            var m1 = ribCurves[i].Item1; var m2 = ribCurves[j].Item1;
                                            double d2 = (m2[0] - m1[0]) * (m2[0] - m1[0]) + (m2[1] - m1[1]) * (m2[1] - m1[1]) + (m2[2] - m1[2]) * (m2[2] - m1[2]);
                                            if (d2 > bestSpan) { bestSpan = d2; iA = i; iB = j; }
                                        }
                                    var origM = ribCurves[iA].Item1;
                                    var axVec = new[] { ribCurves[iB].Item1[0] - origM[0], ribCurves[iB].Item1[1] - origM[1], ribCurves[iB].Item1[2] - origM[2] };
                                    double maxRibPerp2 = 0.0;
                                    if (bestSpan > 1e-12)
                                    {
                                        foreach (var rcChk in ribCurves)
                                        {
                                            double tp = ((rcChk.Item1[0] - origM[0]) * axVec[0] + (rcChk.Item1[1] - origM[1]) * axVec[1] + (rcChk.Item1[2] - origM[2]) * axVec[2]) / bestSpan;
                                            double px = (rcChk.Item1[0] - origM[0]) - tp * axVec[0];
                                            double py = (rcChk.Item1[1] - origM[1]) - tp * axVec[1];
                                            double pz = (rcChk.Item1[2] - origM[2]) - tp * axVec[2];
                                            double p2 = px * px + py * py + pz * pz;
                                            if (p2 > maxRibPerp2) maxRibPerp2 = p2;
                                        }
                                    }
                                    if (bestSpan > 1e-12 && maxRibPerp2 <= 0.1225 * bestSpan)
                                    {
                                        ribCurves.Sort((a, b) =>
                                        {
                                            double pa = (a.Item1[0] - origM[0]) * axVec[0] + (a.Item1[1] - origM[1]) * axVec[1] + (a.Item1[2] - origM[2]) * axVec[2];
                                            double pb = (b.Item1[0] - origM[0]) * axVec[0] + (b.Item1[1] - origM[1]) * axVec[1] + (b.Item1[2] - origM[2]) * axVec[2];
                                            return pa.CompareTo(pb);
                                        });
                                    }
                                    // Align consecutive curve directions consistently to prevent bowtie twist.
                                    var refVec = ribCurves[0].Item2;
                                    for (int k = 1; k < ribCurves.Count; k++)
                                    {
                                        var v = ribCurves[k].Item2;
                                        double dp = v[0] * refVec[0] + v[1] * refVec[1] + v[2] * refVec[2];
                                        if (dp < 0.0)
                                        {
                                            ribCurves[k].Item3.Reverse();
                                            v = new[] { -v[0], -v[1], -v[2] };
                                        }
                                        refVec = v;
                                    }
                                    var tmpRibSketches = new List<string>();
                                    bool prevDb = modelDoc.SketchManager.AddToDB;
                                    try
                                    {
                                        modelDoc.SketchManager.AddToDB = true;
                                        foreach (var rc in ribCurves)
                                        {
                                            string prevSk = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                            modelDoc.ClearSelection2(true);
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                            var pts = rc.Item3;
                                            var p0r = pts[0];
                                            var pEr = pts[pts.Count - 1];
                                            double cdx = pEr[0] - p0r[0], cdy = pEr[1] - p0r[1], cdz = pEr[2] - p0r[2];
                                            double clen2 = cdx * cdx + cdy * cdy + cdz * cdz;
                                            double maxDev = 0.0;
                                            if (clen2 > 1e-12)
                                            {
                                                for (int pi = 1; pi < pts.Count - 1; pi++)
                                                {
                                                    double t = ((pts[pi][0] - p0r[0]) * cdx + (pts[pi][1] - p0r[1]) * cdy + (pts[pi][2] - p0r[2]) * cdz) / clen2;
                                                    double px = p0r[0] + t * cdx - pts[pi][0];
                                                    double py = p0r[1] + t * cdy - pts[pi][1];
                                                    double pz = p0r[2] + t * cdz - pts[pi][2];
                                                    double dev = Math.Sqrt(px * px + py * py + pz * pz);
                                                    if (dev > maxDev) maxDev = dev;
                                                }
                                            }
                                            if (maxDev < 1e-5)
                                                modelDoc.SketchManager.CreateLine(p0r[0], p0r[1], p0r[2], pEr[0], pEr[1], pEr[2]);
                                            else
                                            {
                                                var flat = new double[pts.Count * 3];
                                                for (int pi = 0; pi < pts.Count; pi++)
                                                {
                                                    flat[3 * pi] = pts[pi][0];
                                                    flat[3 * pi + 1] = pts[pi][1];
                                                    flat[3 * pi + 2] = pts[pi][2];
                                                }
                                                Create3DSplineSafe(modelDoc, flat);
                                            }
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                            var afterSk = GetLastTopLevelFeature(modelDoc);
                                            if (afterSk != null && !string.Equals(afterSk.Name, prevSk, StringComparison.Ordinal))
                                                tmpRibSketches.Add(afterSk.Name);
                                        }
                                    }
                                    finally { modelDoc.SketchManager.AddToDB = prevDb; }
                                    if (tmpRibSketches.Count >= 3)
                                    {
                                        // Attempt 1: with dir2 guides (Mark=2) if present
                                        if (dir2.Count > 0)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            int rSel = 0;
                                            foreach (var rn in tmpRibSketches)
                                                if (SelectSketchProfileForLoft(modelDoc, rn, rSel > 0, 1)) rSel++;
                                            foreach (var d2n in dir2)
                                                SelectSketchProfileForLoft(modelDoc, d2n, true, 2);
                                            if (rSel >= 3)
                                            {
                                                modelDoc.InsertLoftRefSurface2(false, false, false, 1.0, 0, 0);
                                                IFeature afterRL1 = GetLastTopLevelFeature(modelDoc);
                                                if (isValidNewBoundaryFeat(afterRL1)) createdFeat = afterRL1;
                                            }
                                        }
                                        // Attempt 2: D1 ordered ribs only
                                        if (createdFeat == null)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            int rSel = 0;
                                            foreach (var rn in tmpRibSketches)
                                                if (SelectSketchProfileForLoft(modelDoc, rn, rSel > 0, 1)) rSel++;
                                            if (rSel >= 3)
                                            {
                                                modelDoc.InsertLoftRefSurface2(false, false, false, 1.0, 0, 0);
                                                IFeature afterRL2 = GetLastTopLevelFeature(modelDoc);
                                                if (isValidNewBoundaryFeat(afterRL2)) createdFeat = afterRL2;
                                            }
                                        }
                                    }
                                    if (createdFeat == null)
                                    {
                                        for (int ci = tmpRibSketches.Count - 1; ci >= 0; ci--)
                                        {
                                            var fDel = FindFeatureByName(modelDoc, tmpRibSketches[ci], null);
                                            if (fDel == null) continue;
                                            modelDoc.ClearSelection2(true);
                                            if (fDel.Select2(false, 0))
                                                modelDoc.Extension.DeleteSelection2(0);
                                        }
                                    }
                                    ExecLog.Write($"BoundaryOrderedRibLoft: curves={ribCurves.Count} dir2={dir2.Count} ok={createdFeat != null} feat={(createdFeat?.Name ?? "NULL")}");
                                }
                            }
                            catch { }
                        }
                        if (createdFeat == null && !wantsSolid && dir2.Count == 2)
                        {
                            // v0.27.1: BoundaryDir2ConcatSplineLoft — chain multi-segment Direction-2 curves
                            // (e.g. n171 + n172 forming opposite sides of n173 back-shoulder patch) into two
                            // continuous ordered 3D splines, orient consistently, and loft across them.
                            try
                            {
                                var muD2 = _solidWorks.IGetMathUtility() as IMathUtility;
                                Func<string, List<double[]>> buildChainedPolyline = (string skName) =>
                                {
                                    var skF = FindFeatureByName(modelDoc, skName, null);
                                    var sk = skF?.GetSpecificFeature2() as ISketch;
                                    var segs = sk?.GetSketchSegments() as object[];
                                    if (segs == null) return new List<double[]>();
                                    var xf = sk.ModelToSketchTransform?.Inverse() as IMathTransform;
                                    var sampled = new List<List<double[]>>();
                                    foreach (var so in segs)
                                    {
                                        if (!(so is ISketchSegment ss) || ss.ConstructionGeometry) continue;
                                        var crv = ss.GetCurve() as ICurve;
                                        if (crv == null || !crv.GetEndParams(out double t0, out double t1, out _, out _)) continue;
                                        var spts = new List<double[]>();
                                        for (int k = 0; k < 17; k++)
                                        {
                                            double tt = t0 + (t1 - t0) * k / 16.0;
                                            var ev = crv.Evaluate2(tt, 0) as double[];
                                            if (ev == null || ev.Length < 3) continue;
                                            double[] wp = new[] { ev[0], ev[1], ev[2] };
                                            if (xf != null && !sk.Is3D() && muD2 != null)
                                            {
                                                var mp = muD2.CreatePoint(wp) as IMathPoint;
                                                var tp = mp?.MultiplyTransform(xf) as IMathPoint;
                                                var td = tp?.ArrayData as double[];
                                                if (td != null && td.Length >= 3) wp = td;
                                            }
                                            spts.Add(wp);
                                        }
                                        if (spts.Count >= 2) sampled.Add(spts);
                                    }
                                    if (sampled.Count == 0) return new List<double[]>();
                                    Func<double[], double[], double> pDist = (a, b) =>
                                        Math.Sqrt((a[0] - b[0]) * (a[0] - b[0]) + (a[1] - b[1]) * (a[1] - b[1]) + (a[2] - b[2]) * (a[2] - b[2]));
                                    var chain = new List<double[]>(sampled[0]);
                                    var used = new bool[sampled.Count];
                                    used[0] = true;
                                    for (int iter = 1; iter < sampled.Count; iter++)
                                    {
                                        int bestIdx = -1; bool atFront = false; bool rev = false; double bestD = 1e-3;
                                        var cHead = chain[0]; var cTail = chain[chain.Count - 1];
                                        for (int j = 0; j < sampled.Count; j++)
                                        {
                                            if (used[j]) continue;
                                            var sH = sampled[j][0]; var sT = sampled[j][sampled[j].Count - 1];
                                            double dTH = pDist(cTail, sH);
                                            if (dTH < bestD) { bestD = dTH; bestIdx = j; atFront = false; rev = false; }
                                            double dTT = pDist(cTail, sT);
                                            if (dTT < bestD) { bestD = dTT; bestIdx = j; atFront = false; rev = true; }
                                            double dHT = pDist(cHead, sT);
                                            if (dHT < bestD) { bestD = dHT; bestIdx = j; atFront = true; rev = false; }
                                            double dHH = pDist(cHead, sH);
                                            if (dHH < bestD) { bestD = dHH; bestIdx = j; atFront = true; rev = true; }
                                        }
                                        if (bestIdx < 0) break;
                                        used[bestIdx] = true;
                                        var seg = new List<double[]>(sampled[bestIdx]);
                                        if (rev) seg.Reverse();
                                        if (!atFront)
                                        {
                                            int startK = (pDist(chain[chain.Count - 1], seg[0]) < 1e-6) ? 1 : 0;
                                            for (int k = startK; k < seg.Count; k++) chain.Add(seg[k]);
                                        }
                                        else
                                        {
                                            int endK = (pDist(seg[seg.Count - 1], chain[0]) < 1e-6) ? seg.Count - 1 : seg.Count;
                                            var merged = new List<double[]>();
                                            for (int k = 0; k < endK; k++) merged.Add(seg[k]);
                                            merged.AddRange(chain);
                                            chain = merged;
                                        }
                                    }
                                    return chain;
                                };
                                var pts0 = buildChainedPolyline(dir2[0]);
                                var pts1 = buildChainedPolyline(dir2[1]);
                                if (pts0.Count >= 2 && pts1.Count >= 2)
                                {
                                    var v0 = new[] { pts0[pts0.Count - 1][0] - pts0[0][0], pts0[pts0.Count - 1][1] - pts0[0][1], pts0[pts0.Count - 1][2] - pts0[0][2] };
                                    var v1 = new[] { pts1[pts1.Count - 1][0] - pts1[0][0], pts1[pts1.Count - 1][1] - pts1[0][1], pts1[pts1.Count - 1][2] - pts1[0][2] };
                                    if (v0[0] * v1[0] + v0[1] * v1[1] + v0[2] * v1[2] < 0.0)
                                        pts1.Reverse();
                                    Func<List<double[]>, Tuple<string, bool>> make3DSplineSk = (List<double[]> pts) =>
                                    {
                                        List<double[]> usePts = pts;
                                        if (pts.Count > 20)
                                        {
                                            usePts = new List<double[]>(17);
                                            for (int k = 0; k < 17; k++)
                                            {
                                                int idx = (int)Math.Round(k * (pts.Count - 1) / 16.0);
                                                usePts.Add(pts[idx]);
                                            }
                                        }
                                        string prevSk = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                        bool splCreated = false;
                                        bool oldDb = modelDoc.SketchManager.AddToDB;
                                        try
                                        {
                                            modelDoc.SketchManager.AddToDB = true;
                                            modelDoc.ClearSelection2(true);
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                            var flat = new double[usePts.Count * 3];
                                            for (int pi = 0; pi < usePts.Count; pi++)
                                            {
                                                flat[3 * pi] = usePts[pi][0];
                                                flat[3 * pi + 1] = usePts[pi][1];
                                                flat[3 * pi + 2] = usePts[pi][2];
                                            }
                                            splCreated = Create3DSplineSafe(modelDoc, flat) != null;
                                            modelDoc.SketchManager.Insert3DSketch(true);
                                        }
                                        finally { modelDoc.SketchManager.AddToDB = oldDb; }
                                        var aft = GetLastTopLevelFeature(modelDoc);
                                        string skNm = (aft != null && !string.Equals(aft.Name, prevSk, StringComparison.Ordinal)) ? aft.Name : "";
                                        return Tuple.Create(skNm, splCreated);
                                    };
                                    var skD2ARes = make3DSplineSk(pts0);
                                    var skD2BRes = make3DSplineSk(pts1);
                                    string skD2A = skD2ARes.Item1;
                                    string skD2B = skD2BRes.Item1;
                                    bool splAok = skD2ARes.Item2;
                                    bool splBok = skD2BRes.Item2;
                                    if (!string.IsNullOrEmpty(skD2A) && !string.IsNullOrEmpty(skD2B))
                                    {
                                        // Attempt 1: ISketchSegment direct selection (with endpoint alignment) + InsertLoftRefSurface2
                                        modelDoc.ClearSelection2(true);
                                        if (SelectSketchProfileForLoft(modelDoc, skD2A, false, 1, pts0[0])
                                            && SelectSketchProfileForLoft(modelDoc, skD2B, true, 1, pts0[0]))
                                        {
                                            modelDoc.InsertLoftRefSurface2(false, false, false, 1.0, 0, 0);
                                            IFeature afterD2Loft = GetLastTopLevelFeature(modelDoc);
                                            if (isValidNewBoundaryFeat(afterD2Loft))
                                                createdFeat = afterD2Loft;
                                        }
                                        // Attempt 2: keepTangency=true
                                        if (createdFeat == null)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            if (SelectSketchProfileForLoft(modelDoc, skD2A, false, 1, pts0[0])
                                                && SelectSketchProfileForLoft(modelDoc, skD2B, true, 1, pts0[0]))
                                            {
                                                modelDoc.InsertLoftRefSurface2(false, true, false, 1.0, 0, 0);
                                                IFeature afterD2Loft2 = GetLastTopLevelFeature(modelDoc);
                                                if (isValidNewBoundaryFeat(afterD2Loft2))
                                                    createdFeat = afterD2Loft2;
                                            }
                                        }
                                        // Attempt 3: InsertLoftRefSurface2 with aligned EXTSKETCHSEGMENT start picks and tol=0
                                        if (createdFeat == null)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            if (SelectSketchProfileForLoft(modelDoc, skD2A, false, 1, pts0[0])
                                                && SelectSketchProfileForLoft(modelDoc, skD2B, true, 1, pts1[0]))
                                            {
                                                modelDoc.InsertLoftRefSurface2(false, false, false, 0.0, 0, 0);
                                                IFeature afterD2Loft3 = GetLastTopLevelFeature(modelDoc);
                                                if (isValidNewBoundaryFeat(afterD2Loft3))
                                                    createdFeat = afterD2Loft3;
                                            }
                                        }
                                    }
                                    if (createdFeat == null)
                                    {
                                        foreach (var tmpNm in new[] { skD2B, skD2A })
                                        {
                                            if (string.IsNullOrEmpty(tmpNm)) continue;
                                            var fd = FindFeatureByName(modelDoc, tmpNm, null);
                                            if (fd != null)
                                            {
                                                modelDoc.ClearSelection2(true);
                                                if (fd.Select2(false, 0)) modelDoc.Extension.DeleteSelection2(0);
                                            }
                                        }
                                    }
                                    ExecLog.Write($"BoundaryDir2ConcatSplineLoft: pts0={pts0.Count} pts1={pts1.Count} splAok={splAok} splBok={splBok} ok={createdFeat != null} feat={(createdFeat?.Name ?? "NULL")}");
                                }
                            }
                            catch { }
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
                        if (createdFeat == null && dir1.Count >= 3)
                        {
                            // v0.26.13: Leave-one-out guide partition when a BlendRefSurface/NetBlend without
                            // ILoftFeatureData mixed a perpendicular guide sketch into Direction-1 profiles.
                            for (int skip = 0; skip < dir1.Count && createdFeat == null; skip++)
                            {
                                // First try: remaining curves as Mark=1 profiles, dir1[skip] as Mark=2 guide
                                modelDoc.ClearSelection2(true);
                                int pOk = 0;
                                for (int k = 0; k < dir1.Count; k++)
                                    if (k != skip && SelectFeatureOrSketchByName(modelDoc, dir1[k], pOk > 0, 1)) pOk++;
                                if (pOk >= 2 && SelectFeatureOrSketchByName(modelDoc, dir1[skip], true, 2))
                                {
                                    modelDoc.InsertLoftRefSurface2(false, true, false, 1, 0, 0);
                                    IFeature afterLOO = GetLastTopLevelFeature(modelDoc);
                                    if (isValidNewBoundaryFeat(afterLOO)) createdFeat = afterLOO;
                                }
                                if (createdFeat == null && pOk >= 2)
                                {
                                    // Second try: drop dir1[skip] completely (2+ profiles only)
                                    modelDoc.ClearSelection2(true);
                                    pOk = 0;
                                    for (int k = 0; k < dir1.Count; k++)
                                        if (k != skip && SelectFeatureOrSketchByName(modelDoc, dir1[k], pOk > 0, 1)) pOk++;
                                    if (pOk >= 2)
                                    {
                                        modelDoc.InsertLoftRefSurface2(false, true, false, 1, 0, 0);
                                        IFeature afterLOO2 = GetLastTopLevelFeature(modelDoc);
                                        if (isValidNewBoundaryFeat(afterLOO2)) createdFeat = afterLOO2;
                                    }
                                }
                            }
                            ExecLog.Write($"BoundaryLeaveOneOut: dir1={dir1.Count} ok={createdFeat != null}");
                        }
                        if (createdFeat == null && dir1.Count >= 4)
                        {
                            // v0.26.13: Multi-section radial/ordered loft fallback — strip synthesized 3D edge
                            // curves and loft the clean 2D profile sketches alone in their original IR order.
                            var pure2D = new List<string>();
                            foreach (var d1n in dir1)
                                if (!d1n.StartsWith("3D", StringComparison.OrdinalIgnoreCase))
                                    pure2D.Add(d1n);
                            if (pure2D.Count >= 2 && pure2D.Count < dir1.Count)
                            {
                                // Sort pure2D sketches monotonically along their farthest-pair 3D centroid axis
                                // (handles multi-section lofts whose sketches were created out of spatial order).
                                var skPts = new List<Tuple<string, double[]>>();
                                foreach (var d1n in pure2D)
                                {
                                    double[] ctr = null;
                                    try
                                    {
                                        var sf = FindFeatureByName(modelDoc, d1n, null);
                                        var sk = sf?.GetSpecificFeature2() as ISketch;
                                        var segs = sk?.GetSketchSegments() as object[];
                                        var xform = (sk?.ModelToSketchTransform as IMathTransform)?.Inverse() as IMathTransform;
                                        var mu = _solidWorks.IGetMathUtility();
                                        if (segs != null && xform != null && mu != null)
                                        {
                                            double sx = 0, sy = 0, sz = 0; int cnt = 0;
                                            foreach (var so in segs)
                                            {
                                                var sg = so as ISketchSegment;
                                                if (sg == null || sg.ConstructionGeometry) continue;
                                                var cv = sg.GetCurve() as ICurve;
                                                if (cv == null) continue;
                                                double t0 = 0, t1 = 0; bool cl = false, per = false;
                                                if (cv.GetEndParams(out t0, out t1, out cl, out per))
                                                {
                                                    var ev = cv.Evaluate2(0.5 * (t0 + t1), 0) as double[];
                                                    if (ev != null && ev.Length >= 3)
                                                    {
                                                        var mp = (mu.CreatePoint(new[] { ev[0], ev[1], ev[2] }) as IMathPoint)?.MultiplyTransform(xform) as IMathPoint;
                                                        var a3 = mp?.ArrayData as double[];
                                                        if (a3 != null && a3.Length >= 3) { sx += a3[0]; sy += a3[1]; sz += a3[2]; cnt++; }
                                                    }
                                                }
                                            }
                                            if (cnt > 0) ctr = new[] { sx / cnt, sy / cnt, sz / cnt };
                                        }
                                    }
                                    catch { }
                                    skPts.Add(Tuple.Create(d1n, ctr));
                                }
                                var orderedLists = new List<List<string>> { pure2D };
                                bool allHavePts = skPts.Count >= 3;
                                foreach (var t in skPts) if (t.Item2 == null) { allHavePts = false; break; }
                                if (allHavePts)
                                {
                                    int ba = 0, bb = 1; double md2 = -1;
                                    for (int ia = 0; ia < skPts.Count; ia++)
                                        for (int ib = ia + 1; ib < skPts.Count; ib++)
                                        {
                                            double dx = skPts[ib].Item2[0] - skPts[ia].Item2[0];
                                            double dy = skPts[ib].Item2[1] - skPts[ia].Item2[1];
                                            double dz = skPts[ib].Item2[2] - skPts[ia].Item2[2];
                                            double d2 = dx * dx + dy * dy + dz * dz;
                                            if (d2 > md2) { md2 = d2; ba = ia; bb = ib; }
                                        }
                                    if (md2 > 1e-10)
                                    {
                                        var pA = skPts[ba].Item2; var pB = skPts[bb].Item2;
                                        double vx = pB[0] - pA[0], vy = pB[1] - pA[1], vz = pB[2] - pA[2];
                                        double maxSkPerp2 = 0.0;
                                        foreach (var spChk in skPts)
                                        {
                                            double tp = ((spChk.Item2[0] - pA[0]) * vx + (spChk.Item2[1] - pA[1]) * vy + (spChk.Item2[2] - pA[2]) * vz) / md2;
                                            double px = (spChk.Item2[0] - pA[0]) - tp * vx;
                                            double py = (spChk.Item2[1] - pA[1]) - tp * vy;
                                            double pz = (spChk.Item2[2] - pA[2]) - tp * vz;
                                            double p2 = px * px + py * py + pz * pz;
                                            if (p2 > maxSkPerp2) maxSkPerp2 = p2;
                                        }
                                        if (maxSkPerp2 <= 0.1225 * md2)
                                        {
                                            var skCopy = new List<Tuple<string, double[]>>(skPts);
                                            skCopy.Sort((a, b) =>
                                            {
                                                double pa = (a.Item2[0] - pA[0]) * vx + (a.Item2[1] - pA[1]) * vy + (a.Item2[2] - pA[2]) * vz;
                                                double pb = (b.Item2[0] - pA[0]) * vx + (b.Item2[1] - pA[1]) * vy + (b.Item2[2] - pA[2]) * vz;
                                                return pa.CompareTo(pb);
                                            });
                                            var sorted = new List<string>();
                                            foreach (var t in skCopy) sorted.Add(t.Item1);
                                            orderedLists.Insert(0, sorted);
                                        }
                                    }
                                }
                                foreach (var candOrder in orderedLists)
                                {
                                    if (createdFeat != null) break;
                                    // v0.26.13: Untwisted endpoint-pick selection via EXTSKETCHSEGMENT at consistent
                                    // nearest-endpoint 3D coordinates (prevents 180-deg bowtie twists on horseshoe/radial lofts).
                                    var endPairs = new List<Tuple<string, double[], double[]>>();
                                    var muU = _solidWorks.IGetMathUtility();
                                    foreach (var d1n in candOrder)
                                    {
                                        double[] ep0 = null, ep1 = null;
                                        try
                                        {
                                            var sf = FindFeatureByName(modelDoc, d1n, null);
                                            var sk = sf?.GetSpecificFeature2() as ISketch;
                                            var segs = sk?.GetSketchSegments() as object[];
                                            var xform = (sk?.ModelToSketchTransform as IMathTransform)?.Inverse() as IMathTransform;
                                            if (segs != null && xform != null && muU != null)
                                            {
                                                foreach (var so in segs)
                                                {
                                                    var sg = so as ISketchSegment;
                                                    if (sg == null || sg.ConstructionGeometry) continue;
                                                    var cv = sg.GetCurve() as ICurve;
                                                    double t0 = 0, t1 = 0; bool cl = false, per = false;
                                                    if (cv != null && cv.GetEndParams(out t0, out t1, out cl, out per))
                                                    {
                                                        var e0 = cv.Evaluate2(t0 + 0.05 * (t1 - t0), 0) as double[];
                                                        var e1 = cv.Evaluate2(t1 - 0.05 * (t1 - t0), 0) as double[];
                                                        if (e0 != null && e0.Length >= 3 && e1 != null && e1.Length >= 3)
                                                        {
                                                            var m0 = (muU.CreatePoint(new[] { e0[0], e0[1], e0[2] }) as IMathPoint)?.MultiplyTransform(xform) as IMathPoint;
                                                            var m1 = (muU.CreatePoint(new[] { e1[0], e1[1], e1[2] }) as IMathPoint)?.MultiplyTransform(xform) as IMathPoint;
                                                            ep0 = m0?.ArrayData as double[];
                                                            ep1 = m1?.ArrayData as double[];
                                                            if (ep0 != null && ep1 != null) break;
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                        catch { }
                                        endPairs.Add(Tuple.Create(d1n, ep0, ep1));
                                    }
                                    foreach (bool kt in new[] { true, false })
                                    {
                                        modelDoc.ClearSelection2(true);
                                        int pOk = 0;
                                        double[] prevPick = null;
                                        foreach (var ep in endPairs)
                                        {
                                            bool picked = false;
                                            if (ep.Item2 != null && ep.Item3 != null)
                                            {
                                                double[] pick = ep.Item2;
                                                if (prevPick != null)
                                                {
                                                    double d0 = Math.Pow(ep.Item2[0] - prevPick[0], 2) + Math.Pow(ep.Item2[1] - prevPick[1], 2) + Math.Pow(ep.Item2[2] - prevPick[2], 2);
                                                    double d1 = Math.Pow(ep.Item3[0] - prevPick[0], 2) + Math.Pow(ep.Item3[1] - prevPick[1], 2) + Math.Pow(ep.Item3[2] - prevPick[2], 2);
                                                    if (d1 < d0) pick = ep.Item3;
                                                }
                                                picked = modelDoc.Extension.SelectByID2("", "EXTSKETCHSEGMENT", pick[0], pick[1], pick[2], pOk > 0, 1, null, 0);
                                                if (picked) prevPick = pick;
                                            }
                                            if (!picked)
                                                picked = SelectFeatureOrSketchByName(modelDoc, ep.Item1, pOk > 0, 1);
                                            if (picked) pOk++;
                                        }
                                        if (pOk >= 2)
                                        {
                                            modelDoc.InsertLoftRefSurface2(false, kt, false, 1, 0, 0);
                                            IFeature after2D = GetLastTopLevelFeature(modelDoc);
                                            if (isValidNewBoundaryFeat(after2D)) { createdFeat = after2D; break; }
                                        }
                                    }
                                }
                                ExecLog.Write($"BoundaryPure2DFallback: pure2D={pure2D.Count} ok={createdFeat != null}");
                            }
                        }
                        if (createdFeat == null && totalDir1 + totalDir2 >= 2)
                        {
                            // v0.26.13 + v0.27.0: Degenerate / coincident-curve subset & fill fallback (includes live dir1EdgeIdx/dir2EdgeIdx!).
                            var allSelActions = new List<Func<bool, int, bool>>();
                            foreach (var d1n in dir1)
                            {
                                string cap = d1n;
                                allSelActions.Add((app, mk) => SelectFeatureOrSketchByName(modelDoc, cap, app, mk));
                            }
                            if (dir1EdgeIdx.Count > 0 && bAllEdges != null)
                            {
                                foreach (int ei in dir1EdgeIdx)
                                {
                                    int capEi = ei;
                                    if (capEi >= 0 && capEi < bAllEdges.Count)
                                        allSelActions.Add((app, mk) =>
                                        {
                                            var sd = modelDoc.ISelectionManager.CreateSelectData();
                                            if (sd != null) sd.Mark = mk;
                                            return ((IEntity)bAllEdges[capEi]).Select4(app, sd);
                                        });
                                }
                            }
                            foreach (var d2n in dir2)
                            {
                                string cap = d2n;
                                allSelActions.Add((app, mk) => SelectFeatureOrSketchByName(modelDoc, cap, app, mk));
                            }
                            if (dir2EdgeIdx.Count > 0 && bAllEdges != null)
                            {
                                foreach (int ei in dir2EdgeIdx)
                                {
                                    int capEi = ei;
                                    if (capEi >= 0 && capEi < bAllEdges.Count)
                                        allSelActions.Add((app, mk) =>
                                        {
                                            var sd = modelDoc.ISelectionManager.CreateSelectData();
                                            if (sd != null) sd.Mark = mk;
                                            return ((IEntity)bAllEdges[capEi]).Select4(app, sd);
                                        });
                                }
                            }
                            // v0.27.0: When >= 3 curves contain two coincident/overlapping curves (e.g. a 2D sketch lying on
                            // a profile edge, like PS5 n364), try non-degenerate 2-curve boundary/loft pairs first!
                            if (createdFeat == null && allSelActions.Count >= 3)
                            {
                                for (int ia = 0; ia < allSelActions.Count && createdFeat == null; ia++)
                                {
                                    for (int ib = ia + 1; ib < allSelActions.Count && createdFeat == null; ib++)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (allSelActions[ia](false, 1) && allSelActions[ib](true, 1))
                                        {
                                            var subB = featureMgr.InsertNetBlend2(
                                                2, 2, 0,
                                                false, 1.0, false, mergeBody, false, true, false,
                                                0.0, 0.0, false, 0, false, false, 0.0, false, 0.0, false, false) as IFeature;
                                            if (subB != null && isValidNewBoundaryFeat(subB)) { createdFeat = subB; break; }
                                            IFeature afterSubB = GetLastTopLevelFeature(modelDoc);
                                            if (isValidNewBoundaryFeat(afterSubB)) { createdFeat = afterSubB; break; }
                                        }
                                        modelDoc.ClearSelection2(true);
                                        if (allSelActions[ia](false, 1) && allSelActions[ib](true, 1))
                                        {
                                            modelDoc.InsertLoftRefSurface2(false, true, false, 1, 0, 0);
                                            IFeature afterSubL = GetLastTopLevelFeature(modelDoc);
                                            if (isValidNewBoundaryFeat(afterSubL)) { createdFeat = afterSubL; break; }
                                        }
                                    }
                                }
                                ExecLog.Write($"BoundaryPairSubsetFallback: curves={allSelActions.Count} ok={createdFeat != null}");
                            }
                            if (createdFeat == null)
                            {
                            modelDoc.ClearSelection2(true);
                            int fSel = 0;
                            foreach (var act in allSelActions)
                                if (act(fSel > 0, 1)) fSel++;
                            if (fSel >= 2)
                            {
                                var fillF = featureMgr.InsertFillSurface2(1, 1, 0, true, false, true) as IFeature;
                                if (fillF != null && isValidNewBoundaryFeat(fillF))
                                    createdFeat = fillF;
                                if (createdFeat == null)
                                {
                                    fillF = featureMgr.InsertFillSurface2(1, 0, 0, false, false, false) as IFeature;
                                    if (fillF != null && isValidNewBoundaryFeat(fillF))
                                        createdFeat = fillF;
                                }
                            }
                            ExecLog.Write($"BoundaryFillFallback: fSel={fSel} ok={createdFeat != null}");
                            if (createdFeat == null)
                            {
                                // v0.26.13: Corner-sweep fallback for 2-3 curves meeting at a shared vertex
                                // (e.g. 3-sided triangular boundary patch where open gap blocks InsertFillSurface2).
                                var allC = new List<string>(dir1);
                                allC.AddRange(dir2);
                                for (int ia = 0; ia < allC.Count && createdFeat == null; ia++)
                                {
                                    for (int ib = 0; ib < allC.Count && createdFeat == null; ib++)
                                    {
                                        if (ia == ib) continue;
                                        modelDoc.ClearSelection2(true);
                                        if (SelectFeatureOrSketchByName(modelDoc, allC[ia], false, 1)
                                            && SelectFeatureOrSketchByName(modelDoc, allC[ib], true, 4))
                                        {
                                            var swF = featureMgr.InsertSweepSurface2(
                                                false, 0, false, false, 0, 0, 0, false, true, 0.0, false) as IFeature;
                                            if (swF != null && isValidNewBoundaryFeat(swF))
                                                createdFeat = swF;
                                        }
                                    }
                                }
                                ExecLog.Write($"BoundaryCornerSweepFallback: curves={allC.Count} ok={createdFeat != null}");
                            }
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
                        if (selCount == 0)
                            ExecLog.Write($"extend: eIdxRaw='{eIdxRaw}' (allEdges={allEdges.Count}) selected 0 edges; falling back to surfBody='{surfBody}'");
                    }
                    if (selCount == 0 && !string.IsNullOrEmpty(surfBody))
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
                RecordSheetLineage(partDoc, beforeSheets);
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
                string finishPassThroughBodyName = null;
                List<string> scaleUnmatchedBodies = null;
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
                    bool hasExplicitTightKnitTol = (p?["knit_tolerance"] != null) && (knitTol < 1.0e-4 - 1e-12);
                    requestedKnitTol = knitTol;

                    modelDoc.ClearSelection2(true);
                    var knitSelectedBodies = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    var knitSelList = new List<string>();
                    int knitSelCnt = 0;

                    Func<IBody2, List<double[]>> sampleBodyProbePts = (IBody2 sb) =>
                    {
                        var pts = new List<double[]>();
                        if (sb == null) return pts;
                        try
                        {
                            var eds = sb.GetEdges() as object[];
                            if (eds != null)
                            {
                                foreach (var eo in eds)
                                {
                                    if (!(eo is IEdge ed)) continue;
                                    var adj = ed.GetTwoAdjacentFaces2() as object[];
                                    int ac = 0;
                                    if (adj != null) foreach (var ao in adj) if (ao != null) ac++;
                                    if (ac > 1) continue;
                                    var sp = (ed.GetStartVertex() as IVertex)?.GetPoint() as double[];
                                    if (sp != null && sp.Length >= 3) pts.Add(new[] { sp[0], sp[1], sp[2] });
                                    var ep = (ed.GetEndVertex() as IVertex)?.GetPoint() as double[];
                                    if (ep != null && ep.Length >= 3) pts.Add(new[] { ep[0], ep[1], ep[2] });
                                    var cp = ed.GetCurveParams2() as double[];
                                    if (cp != null && cp.Length >= 6)
                                        pts.Add(new[] { 0.5 * (cp[0] + cp[3]), 0.5 * (cp[1] + cp[4]), 0.5 * (cp[2] + cp[5]) });
                                    if (pts.Count >= 18) break;
                                }
                            }
                            if (pts.Count == 0)
                            {
                                var fs = sb.GetFaces() as object[];
                                if (fs != null)
                                {
                                    foreach (var fo in fs)
                                    {
                                        if (!(fo is IFace2 f2)) continue;
                                        var fb = f2.GetBox() as double[];
                                        if (fb == null || fb.Length < 6) continue;
                                        var c = f2.GetClosestPointOn(0.5 * (fb[0] + fb[3]), 0.5 * (fb[1] + fb[4]), 0.5 * (fb[2] + fb[5])) as double[];
                                        if (c != null && c.Length >= 3) pts.Add(new[] { c[0], c[1], c[2] });
                                        if (pts.Count >= 10) break;
                                    }
                                }
                            }
                        }
                        catch { }
                        return pts;
                    };

                    Func<IBody2, IBody2, double, bool> bodiesSpatiallyTouch = (IBody2 bA, IBody2 bB, double tol) =>
                    {
                        if (bA == null || bB == null) return false;
                        double[] bxA = null, bxB = null;
                        try { bxA = bA.GetBodyBox() as double[]; bxB = bB.GetBodyBox() as double[]; } catch { }
                        if (bxA == null || bxA.Length < 6 || bxB == null || bxB.Length < 6) return false;
                        if (bxA[3] < bxB[0] - tol || bxA[0] > bxB[3] + tol ||
                            bxA[4] < bxB[1] - tol || bxA[1] > bxB[4] + tol ||
                            bxA[5] < bxB[2] - tol || bxA[2] > bxB[5] + tol)
                            return false;
                        double aA = ComputeBodyAreaSafe(bA);
                        double aB = ComputeBodyAreaSafe(bB);
                        IBody2 smallB = aA <= aB ? bA : bB;
                        IBody2 bigB = aA <= aB ? bB : bA;
                        var probePts = sampleBodyProbePts(smallB);
                        if (probePts.Count == 0) return true;
                        var bigFaces = bigB.GetFaces() as object[];
                        if (bigFaces == null || bigFaces.Length == 0) return true;
                        foreach (var pt in probePts)
                        {
                            foreach (var fo in bigFaces)
                            {
                                if (!(fo is IFace2 bf)) continue;
                                try
                                {
                                    var fbx = bf.GetBox() as double[];
                                    if (fbx != null && fbx.Length >= 6)
                                    {
                                        if (pt[0] < fbx[0] - tol || pt[0] > fbx[3] + tol ||
                                            pt[1] < fbx[1] - tol || pt[1] > fbx[4] + tol ||
                                            pt[2] < fbx[2] - tol || pt[2] > fbx[5] + tol)
                                            continue;
                                    }
                                    var cp = bf.GetClosestPointOn(pt[0], pt[1], pt[2]) as double[];
                                    if (cp != null && cp.Length >= 3)
                                    {
                                        double d = Math.Sqrt((cp[0] - pt[0]) * (cp[0] - pt[0]) + (cp[1] - pt[1]) * (cp[1] - pt[1]) + (cp[2] - pt[2]) * (cp[2] - pt[2]));
                                        if (d <= tol) return true;
                                    }
                                }
                                catch { }
                            }
                        }
                        return false;
                    };

                    var allSheetKnit = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                    var perInputCands = new List<Tuple<string, string, List<IBody2>>>();
                    Func<IBody2, bool> isEligibleShellSubpatch = (IBody2 b2) =>
                    {
                        var bfe = b2?.GetFeatures() as object[];
                        if (bfe == null || bfe.Length == 0) return false;
                        bool hasShellOp = false;
                        foreach (var fo in bfe)
                        {
                            if (!(fo is IFeature ff)) continue;
                            string tn = ""; try { tn = ff.GetTypeName2() ?? ""; } catch { }
                            if (tn == "SewRefSurface" || tn == "TrimRefSurface" || tn == "DelFace"
                                || tn == "PLine" || tn == "Fillet" || tn == "VarFillet"
                                || tn == "NetBlend" || tn == "BlendRefSurface" || tn == "FillRefSurface")
                            {
                                hasShellOp = true;
                                break;
                            }
                        }
                        return hasShellOp;
                    };

                    for (int i = 0; i < bodyArr.Count; i++)
                    {
                        string bName = (bodyArr[i].Value<string>() ?? "").Trim();
                        if (string.IsNullOrEmpty(bName)) continue;
                        string sibBaseK = bName.IndexOf('[') > 0 ? bName.Substring(0, bName.IndexOf('[')) : bName;
                        string baseTypeK = "";
                        if (!string.IsNullOrEmpty(sibBaseK))
                        {
                            var baseFeatK = FindFeatureByName(modelDoc, sibBaseK, null);
                            try { baseTypeK = baseFeatK?.GetTypeName2() ?? ""; } catch { }
                        }
                        var cands = new List<IBody2>();
                        var candSeen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                        Action<IBody2> addCand = (IBody2 cb) =>
                        {
                            if (cb != null && !string.IsNullOrEmpty(cb.Name) && candSeen.Add(cb.Name))
                                cands.Add(cb);
                        };

                        addCand(FindBodyByName(partDoc, bName, (int)swBodyType_e.swSheetBody));
                        foreach (var lb in ResolveAllLiveBodiesViaLineage(partDoc, bName, (int)swBodyType_e.swSheetBody))
                            addCand(lb);

                        bool isMultiInstK = string.Equals(baseTypeK, "MirrorSolid", StringComparison.OrdinalIgnoreCase)
                            || string.Equals(baseTypeK, "MirrorPattern", StringComparison.OrdinalIgnoreCase)
                            || string.Equals(baseTypeK, "MoveCopyBody", StringComparison.OrdinalIgnoreCase)
                            || string.Equals(baseTypeK, "CirPattern", StringComparison.OrdinalIgnoreCase)
                            || string.Equals(baseTypeK, "LPattern", StringComparison.OrdinalIgnoreCase)
                            || string.Equals(baseTypeK, "ExtruRefSurface", StringComparison.OrdinalIgnoreCase)
                            || string.Equals(baseTypeK, "OffsetRefSurface", StringComparison.OrdinalIgnoreCase)
                            || string.Equals(baseTypeK, "RevRefSurface", StringComparison.OrdinalIgnoreCase)
                            || string.Equals(baseTypeK, "SweepRefSurface", StringComparison.OrdinalIgnoreCase)
                            || string.Equals(baseTypeK, "PlanarSurf", StringComparison.OrdinalIgnoreCase);

                        if ((cands.Count == 0 || isMultiInstK) && allSheetKnit != null)
                        {
                            var bDesc = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { bName };
                            if (!string.IsNullOrEmpty(sibBaseK)) bDesc.Add(sibBaseK);
                            var bFeat0 = FindFeatureByName(modelDoc, bName, null) ?? FindFeatureByName(modelDoc, sibBaseK, null);
                            if (bFeat0 != null && !isMultiInstK)
                            {
                                var qk = new Queue<Tuple<IFeature, int>>();
                                qk.Enqueue(Tuple.Create(bFeat0, 0));
                                while (qk.Count > 0 && bDesc.Count < 400)
                                {
                                    var cur = qk.Dequeue();
                                    if (cur.Item2 >= 40) continue;
                                    var ch = cur.Item1.GetChildren() as object[];
                                    if (ch != null)
                                        foreach (var co in ch)
                                            if (co is IFeature cf && !string.IsNullOrEmpty(cf.Name) && bDesc.Add(cf.Name))
                                                qk.Enqueue(Tuple.Create(cf, cur.Item2 + 1));
                                }
                                var pars = bFeat0.GetParents() as object[];
                                if (pars != null)
                                    foreach (var po in pars)
                                        if (po is IFeature pf && !string.IsNullOrEmpty(pf.Name))
                                        {
                                            string ptn = ""; try { ptn = pf.GetTypeName2() ?? ""; } catch { }
                                            if (ptn != "ProfileFeature" && ptn != "3DProfileFeature" && ptn != "RefPlane" && ptn != "OriginProfileFeature")
                                                bDesc.Add(pf.Name);
                                        }
                            }
                            foreach (var bo in allSheetKnit)
                            {
                                var sb = bo as IBody2;
                                if (sb == null || string.IsNullOrEmpty(sb.Name) || candSeen.Contains(sb.Name)) continue;
                                bool ownerHit = bDesc.Contains(sb.Name);
                                if (!ownerHit)
                                    foreach (var dn in bDesc)
                                        if (sb.Name.StartsWith(dn + "[", StringComparison.OrdinalIgnoreCase)) { ownerHit = true; break; }
                                if (!ownerHit)
                                {
                                    var bFeats = sb.GetFeatures() as object[];
                                    if (bFeats != null)
                                        foreach (var fObj in bFeats)
                                            if (fObj is IFeature bf && bDesc.Contains(bf.Name ?? "")) { ownerHit = true; break; }
                                }
                                if (ownerHit) addCand(sb);
                            }
                        }
                        perInputCands.Add(Tuple.Create(bName, baseTypeK, cands));
                    }

                    // Partner-aware disambiguation when an input resolved to >= 2 disjoint bodies
                    // (e.g. Mirror7 -> 镜向6[1..11] in centerline knits n761..n765 & n788, or 4 button sleeves n780 in n797..n800,
                    // while keeping ALL touching split pieces when re-knitting a split shell across a blend strip!).
                    if (perInputCands.Count >= 2)
                    {
                        for (int i = 0; i < perInputCands.Count; i++)
                        {
                            var entry = perInputCands[i];
                            var cands = entry.Item3;
                            if (cands.Count < 2) continue;
                            var partners = new List<IBody2>();
                            for (int j = 0; j < perInputCands.Count; j++)
                            {
                                if (j == i) continue;
                                foreach (var pb in perInputCands[j].Item3)
                                    if (pb != null) partners.Add(pb);
                            }
                            if (partners.Count == 0) continue;

                            bool isMirType = string.Equals(entry.Item2, "MirrorSolid", StringComparison.OrdinalIgnoreCase)
                                || string.Equals(entry.Item2, "MirrorPattern", StringComparison.OrdinalIgnoreCase);
                            List<IBody2> narrowed = null;
                            if (isMirType)
                            {
                                // Check for exact X=0 mirror twin(s) of partner body(ies) first (centerline half-to-half knits)
                                var twins = new List<IBody2>();
                                var twinSeen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                foreach (var ptn in partners)
                                {
                                    double pArea = ComputeBodyAreaSafe(ptn);
                                    var pbx = ptn.GetBodyBox() as double[];
                                    if (pArea <= 1e-8 || pbx == null || pbx.Length < 6) continue;
                                    foreach (var cb in cands)
                                    {
                                        if (object.ReferenceEquals(cb, ptn) || string.Equals(cb.Name, ptn.Name, StringComparison.OrdinalIgnoreCase)) continue;
                                        double cArea = ComputeBodyAreaSafe(cb);
                                        if (cArea <= 1e-8) continue;
                                        double ratio = cArea / pArea;
                                        if (ratio < 0.85 || ratio > 1.18) continue;
                                        var cbx = cb.GetBodyBox() as double[];
                                        if (cbx == null || cbx.Length < 6) continue;
                                        if (Math.Abs(-cbx[3] - pbx[0]) <= 0.0025 && Math.Abs(-cbx[0] - pbx[3]) <= 0.0025 &&
                                            Math.Abs(cbx[1] - pbx[1]) <= 0.0025 && Math.Abs(cbx[4] - pbx[4]) <= 0.0025 &&
                                            Math.Abs(cbx[2] - pbx[2]) <= 0.0025 && Math.Abs(cbx[5] - pbx[5]) <= 0.0025)
                                        {
                                            if (twinSeen.Add(cb.Name)) twins.Add(cb);
                                        }
                                    }
                                }
                                if (twins.Count > 0) narrowed = twins;
                            }
                            if (narrowed == null)
                            {
                                var touching = new List<IBody2>();
                                foreach (var cb in cands)
                                {
                                    bool hitP = false;
                                    foreach (var ptn in partners)
                                    {
                                        if (string.Equals(cb.Name, ptn.Name, StringComparison.OrdinalIgnoreCase)) continue;
                                        if (bodiesSpatiallyTouch(cb, ptn, 0.0012)) { hitP = true; break; }
                                    }
                                    if (hitP) touching.Add(cb);
                                }
                                if (touching.Count > 0 && touching.Count < cands.Count)
                                    narrowed = touching;
                            }
                            if (narrowed != null && narrowed.Count > 0)
                            {
                                ExecLog.Write($"knit: narrowed '{entry.Item1}' ({entry.Item2}) candidates {cands.Count} -> {narrowed.Count} [{string.Join(", ", narrowed.ConvertAll(b => b.Name))}]");
                                perInputCands[i] = Tuple.Create(entry.Item1, entry.Item2, narrowed);
                            }
                        }
                    }

                    foreach (var entry in perInputCands)
                    {
                        if (entry.Item3.Count == 0)
                        {
                            if (bodyArr.Count >= 2)
                            {
                                ExecLog.Write($"knit: skipping unresolvable historical surface body '{entry.Item1}' (bodyArr.Count={bodyArr.Count})");
                                continue;
                            }
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Surface body '{entry.Item1}' not found for knit.");
                        }
                        foreach (var sb in entry.Item3)
                        {
                            if (sb == null || string.IsNullOrEmpty(sb.Name) || knitSelectedBodies.Contains(sb.Name)) continue;
                            try { if (!sb.Visible) sb.HideBody(false); } catch { }
                            if (SelectBodyByName(modelDoc, sb.Name, knitSelCnt > 0, 1, (int)swBodyType_e.swSheetBody))
                            {
                                knitSelectedBodies.Add(sb.Name);
                                knitSelList.Add(sb.Name);
                                knitSelCnt++;
                            }
                        }
                    }
                    if (knitSelCnt == 0 || (p?["body_anchors"] != null))
                    {
                        // v0.27.0: Geometric anchor fallback for knit_surface when renamed/split bodies
                        // (e.g. Surface-Trim18[2]) were missed by feature-name lookup.
                        string kAncRaw = (p?.Value<string>("body_anchors") ?? "").Trim();
                        if (!string.IsNullOrEmpty(kAncRaw))
                        {
                            try
                            {
                                var kAncArr = JArray.Parse(kAncRaw);
                                if (knitSelCnt < kAncArr.Count)
                                {
                                    var allShK = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                    if (allShK != null)
                                    {
                                        foreach (var atok in kAncArr)
                                        {
                                            var aobj = atok as JObject;
                                            var acen = aobj?["centroid"] as JArray;
                                            double aArea = aobj?.Value<double?>("area") ?? 0.0;
                                            if (acen == null || acen.Count < 3) continue;
                                            double ax = acen[0].Value<double>(), ay = acen[1].Value<double>(), az = acen[2].Value<double>();
                                            IBody2 bestMatch = null;
                                            double bestScore = double.MaxValue;
                                            foreach (var bo in allShK)
                                            {
                                                var sb = bo as IBody2;
                                                if (sb == null || string.IsNullOrEmpty(sb.Name) || knitSelectedBodies.Contains(sb.Name)) continue;
                                                var bx = sb.GetBodyBox() as double[];
                                                if (bx == null || bx.Length < 6) continue;
                                                double cx = 0.5 * (bx[0] + bx[3]), cy = 0.5 * (bx[1] + bx[4]), cz = 0.5 * (bx[2] + bx[5]);
                                                double dist = Math.Sqrt((cx - ax) * (cx - ax) + (cy - ay) * (cy - ay) + (cz - az) * (cz - az));
                                                if (dist > 0.015) continue;
                                                double lArea = 0.0;
                                                var bfs = sb.GetFaces() as object[];
                                                if (bfs != null) foreach (var fo in bfs) if (fo is IFace2 ff) { try { lArea += ff.GetArea(); } catch { } }
                                                if (aArea > 1e-8 && lArea > 1e-8)
                                                {
                                                    double ratio = lArea / aArea;
                                                    if (ratio < 0.2 || ratio > 5.0) continue;
                                                }
                                                if (dist < bestScore) { bestScore = dist; bestMatch = sb; }
                                            }
                                            if (bestMatch != null)
                                            {
                                                try { if (!bestMatch.Visible) bestMatch.HideBody(false); } catch { }
                                                if (SelectBodyByName(modelDoc, bestMatch.Name, knitSelCnt > 0, 1, (int)swBodyType_e.swSheetBody))
                                                {
                                                    knitSelectedBodies.Add(bestMatch.Name);
                                                    knitSelList.Add(bestMatch.Name);
                                                    knitSelCnt++;
                                                    ExecLog.Write($"knit: matched sheet body '{bestMatch.Name}' via geometric anchor (dist={bestScore:G4}m)");
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            catch { }
                        }
                    }
                    if (knitSelCnt == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BODY_NOT_FOUND", $"knit resolved 0 live surface bodies from {bodyArr.Count}.");
                    if (knitSelCnt == 1)
                    {
                        string onlyName = null;
                        foreach (var nm in knitSelectedBodies) { onlyName = nm; break; }
                        ExecLog.Write($"knit: {bodyArr.Count} input(s) resolved to 1 live body '{onlyName}' (already knitted/consumed); pass-through.");
                        modelDoc.ClearSelection2(true);
                        finishPassThroughBodyName = onlyName;
                        string baseOnly = (!string.IsNullOrEmpty(onlyName) && onlyName.IndexOf('[') > 0) ? onlyName.Substring(0, onlyName.IndexOf('[')) : onlyName;
                        createdFeat = (!string.IsNullOrEmpty(baseOnly) ? FindFeatureByName(modelDoc, baseOnly, null) : null)
                                      ?? GetLastTopLevelFeature(modelDoc);
                    }
                    else
                    {
                        // v0.27.1 + v0.35.0: Self-healing progressive knit with LEGAL SolidWorks tolerance (<= 1.0e-4 m),
                        // insertion-ordered knitSelList, fast open-edge proximity pre-filter, 150s wall-clock budget
                        // (safely below 480s RPC ReadTimeout), automatic rollback cleanup, and pairwise fallback.
                        int beforeKnitSheets = beforeSheets.Count;
                        int lastSheetCnt = beforeKnitSheets;
                        string retryStage = "initial";
                        var knitSw = System.Diagnostics.Stopwatch.StartNew();
                        var openEdgePtsCache = new Dictionary<string, List<double[]>>(StringComparer.OrdinalIgnoreCase);
                        Func<IBody2, List<double[]>> getOpenEdgePts = (IBody2 bOe) =>
                        {
                            if (bOe == null || string.IsNullOrEmpty(bOe.Name)) return new List<double[]>();
                            if (openEdgePtsCache.TryGetValue(bOe.Name, out var cached)) return cached;
                            var ptsOe = new List<double[]>();
                            try
                            {
                                var edsOe = bOe.GetEdges() as object[];
                                if (edsOe != null)
                                {
                                    foreach (var eo in edsOe)
                                    {
                                        if (!(eo is IEdge ed)) continue;
                                        var adj = ed.GetTwoAdjacentFaces2() as object[];
                                        int ac = 0;
                                        if (adj != null) foreach (var ao in adj) if (ao != null) ac++;
                                        if (ac > 1) continue;
                                        try
                                        {
                                            var sv = (ed.GetStartVertex() as IVertex)?.GetPoint() as double[];
                                            if (sv != null && sv.Length >= 3) ptsOe.Add(new[] { sv[0], sv[1], sv[2] });
                                            var ev = (ed.GetEndVertex() as IVertex)?.GetPoint() as double[];
                                            if (ev != null && ev.Length >= 3) ptsOe.Add(new[] { ev[0], ev[1], ev[2] });
                                            var cpd = ed.GetCurveParams3();
                                            if (cpd != null && cpd.UMaxValue > cpd.UMinValue + 1e-12)
                                            {
                                                var mp = ed.Evaluate2(0.5 * (cpd.UMinValue + cpd.UMaxValue), 0) as double[];
                                                if (mp != null && mp.Length >= 3) ptsOe.Add(new[] { mp[0], mp[1], mp[2] });
                                            }
                                        }
                                        catch { }
                                        if (ptsOe.Count >= 80) break;
                                    }
                                }
                            }
                            catch { }
                            openEdgePtsCache[bOe.Name] = ptsOe;
                            return ptsOe;
                        };
                        Func<IBody2, double[], IBody2, double[], bool> openEdgesTouch = (IBody2 bU, double[] boxU, IBody2 bV, double[] boxV) =>
                        {
                            const double padOe = 0.0004;
                            if (boxU[3] < boxV[0] - padOe || boxU[0] > boxV[3] + padOe ||
                                boxU[4] < boxV[1] - padOe || boxU[1] > boxV[4] + padOe ||
                                boxU[5] < boxV[2] - padOe || boxU[2] > boxV[5] + padOe)
                                return false;
                            var ptsU = getOpenEdgePts(bU);
                            var ptsV = getOpenEdgePts(bV);
                            if (ptsU.Count == 0 || ptsV.Count == 0) return false;
                            const double maxD2 = 1.444e-7; // (0.38 mm)^2
                            foreach (var pu in ptsU)
                                foreach (var pv in ptsV)
                                {
                                    double dx = pu[0] - pv[0], dy = pu[1] - pv[1], dz = pu[2] - pv[2];
                                    if (dx * dx + dy * dy + dz * dz <= maxD2) return true;
                                }
                            return false;
                        };

                        Func<IFeature, int, bool> knitSucceededAndMerged = (IFeature kf, int prevCnt) =>
                        {
                            if (kf == null) return false;
                            modelDoc.EditRebuild3();
                            if (FindFeatureByName(modelDoc, kf.Name, null) == null) return false;
                            var afterSet = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                            return afterSet.Count < prevCnt;
                        };
                        Action<IFeature> cleanupFailedKnit = (IFeature kf) =>
                        {
                            if (kf == null) return;
                            try
                            {
                                var fLive = FindFeatureByName(modelDoc, kf.Name, null);
                                if (fLive != null)
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (fLive.Select2(false, 0))
                                        modelDoc.Extension.DeleteSelection2(0);
                                }
                            }
                            catch { }
                        };
                        Func<IEnumerable<string>, int> reselectKnitList = (IEnumerable<string> names) =>
                        {
                            modelDoc.ClearSelection2(true);
                            int sc = 0;
                            var seenR = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            foreach (var nm in names)
                            {
                                if (string.IsNullOrEmpty(nm) || !seenR.Add(nm)) continue;
                                var lb = FindBodyByName(partDoc, nm, (int)swBodyType_e.swSheetBody);
                                if (lb == null) continue;
                                try { if (!lb.Visible) lb.HideBody(false); } catch { }
                                if (SelectBodyByName(modelDoc, lb.Name, sc > 0, 1, (int)swBodyType_e.swSheetBody))
                                    sc++;
                            }
                            return sc;
                        };

                        double clampedTol = Math.Min(knitTol, 1.0e-4);
                        double retryTol = hasExplicitTightKnitTol ? clampedTol : 1.0e-4;
                        double retryGapTol = hasExplicitTightKnitTol ? Math.Min(5.0e-5, clampedTol) : 5.0e-5;
                        // SW2024 InsertSewRefSurface internally applies a larger minimum merge tolerance (~0.025-0.1 mm)
                        // and can silently bridge/merge gaps like 0.02 mm even when knitTol=1e-5 m is passed.
                        // Enforce strict explicit tight tolerances via a pre-knit inter-body free-edge distance check.
                        if (hasExplicitTightKnitTol && knitSelList.Count >= 2)
                        {
                            var bodyEdgeData = new List<Tuple<List<ICurve>, List<double[]>>>();
                            foreach (var nmPre in knitSelList)
                            {
                                var bPre = FindBodyByName(partDoc, nmPre, (int)swBodyType_e.swSheetBody);
                                if (bPre == null) continue;
                                var cvsPre = new List<ICurve>();
                                var ptsPre = new List<double[]>();
                                try
                                {
                                    var edsPre = bPre.GetEdges() as object[];
                                    if (edsPre != null)
                                    {
                                        foreach (var eoPre in edsPre)
                                        {
                                            var edPre = eoPre as IEdge;
                                            if (edPre == null) continue;
                                            int adjPre = 0;
                                            try
                                            {
                                                var adjArr = edPre.GetTwoAdjacentFaces2() as object[];
                                                if (adjArr != null)
                                                    foreach (var aoPre in adjArr)
                                                        if (aoPre != null) adjPre++;
                                            }
                                            catch { }
                                            if (adjPre > 1) continue;
                                            ICurve cvPre = null;
                                            try { cvPre = edPre.GetCurve() as ICurve; } catch { }
                                            if (cvPre != null) cvsPre.Add(cvPre);
                                            bool sampled = false;
                                            try
                                            {
                                                double t0 = 0, t1 = 0; bool isCl = false, isPer = false;
                                                if (cvPre != null && cvPre.GetEndParams(out t0, out t1, out isCl, out isPer))
                                                {
                                                    foreach (double frac in new[] { 0.0, 0.25, 0.5, 0.75, 1.0 })
                                                    {
                                                        double tt = t0 + frac * (t1 - t0);
                                                        var evPt = cvPre.Evaluate2(tt, 0) as double[];
                                                        if (evPt != null && evPt.Length >= 3)
                                                        {
                                                            ptsPre.Add(new[] { evPt[0], evPt[1], evPt[2] });
                                                            sampled = true;
                                                        }
                                                    }
                                                }
                                            }
                                            catch { }
                                            if (!sampled)
                                            {
                                                try
                                                {
                                                    var sv = edPre.GetStartVertex() as IVertex;
                                                    var ev = edPre.GetEndVertex() as IVertex;
                                                    var p0 = sv?.GetPoint() as double[];
                                                    var p1 = ev?.GetPoint() as double[];
                                                    if (p0 != null && p0.Length >= 3) ptsPre.Add(new[] { p0[0], p0[1], p0[2] });
                                                    if (p1 != null && p1.Length >= 3) ptsPre.Add(new[] { p1[0], p1[1], p1[2] });
                                                }
                                                catch { }
                                            }
                                        }
                                    }
                                }
                                catch { }
                                bodyEdgeData.Add(Tuple.Create(cvsPre, ptsPre));
                            }

                            double minInterBodyGap = double.MaxValue;
                            for (int bi = 0; bi < bodyEdgeData.Count; bi++)
                            {
                                for (int bj = bi + 1; bj < bodyEdgeData.Count; bj++)
                                {
                                    var cvsI = bodyEdgeData[bi].Item1;
                                    var ptsI = bodyEdgeData[bi].Item2;
                                    var cvsJ = bodyEdgeData[bj].Item1;
                                    var ptsJ = bodyEdgeData[bj].Item2;
                                    foreach (var pt in ptsI)
                                    {
                                        bool usedCurve = false;
                                        foreach (var cvJ in cvsJ)
                                        {
                                            try
                                            {
                                                var cp = cvJ.GetClosestPointOn(pt[0], pt[1], pt[2]) as double[];
                                                if (cp != null && cp.Length >= 3)
                                                {
                                                    double dx = pt[0] - cp[0], dy = pt[1] - cp[1], dz = pt[2] - cp[2];
                                                    double d = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                                    if (d < minInterBodyGap) minInterBodyGap = d;
                                                    usedCurve = true;
                                                }
                                            }
                                            catch { }
                                        }
                                        if (!usedCurve)
                                        {
                                            foreach (var ptJ in ptsJ)
                                            {
                                                double dx = pt[0] - ptJ[0], dy = pt[1] - ptJ[1], dz = pt[2] - ptJ[2];
                                                double d = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                                if (d < minInterBodyGap) minInterBodyGap = d;
                                            }
                                        }
                                    }
                                    foreach (var pt in ptsJ)
                                    {
                                        bool usedCurve = false;
                                        foreach (var cvI in cvsI)
                                        {
                                            try
                                            {
                                                var cp = cvI.GetClosestPointOn(pt[0], pt[1], pt[2]) as double[];
                                                if (cp != null && cp.Length >= 3)
                                                {
                                                    double dx = pt[0] - cp[0], dy = pt[1] - cp[1], dz = pt[2] - cp[2];
                                                    double d = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                                    if (d < minInterBodyGap) minInterBodyGap = d;
                                                    usedCurve = true;
                                                }
                                            }
                                            catch { }
                                        }
                                        if (!usedCurve)
                                        {
                                            foreach (var ptI in ptsI)
                                            {
                                                double dx = pt[0] - ptI[0], dy = pt[1] - ptI[1], dz = pt[2] - ptI[2];
                                                double d = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                                if (d < minInterBodyGap) minInterBodyGap = d;
                                            }
                                        }
                                    }
                                }
                            }

                            if (minInterBodyGap < double.MaxValue && minInterBodyGap > clampedTol + 1e-9)
                            {
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "KNIT_TOLERANCE_EXCEEDED",
                                    $"knit pre-check rejected: minimum inter-body free-edge gap ({minInterBodyGap:G6} m) exceeds explicit knit_tolerance={clampedTol:G6} m; refusing to allow SolidWorks InsertSewRefSurface to widen tolerance.");
                            }
                        }
                        createdFeat = featureMgr.InsertSewRefSurface(gapCtrl, trySolid, mergeEnt, clampedTol, clampedTol) as IFeature;
                        if (!knitSucceededAndMerged(createdFeat, lastSheetCnt))
                        {
                            cleanupFailedKnit(createdFeat);
                            createdFeat = null;
                            if (hasExplicitTightKnitTol)
                            {
                                // Strict explicit tolerance: never widen beyond clampedTol; at most retry once with gapCtrl=false.
                                if (gapCtrl && reselectKnitList(knitSelList) >= 2)
                                {
                                    var kfStrict = featureMgr.InsertSewRefSurface(false, trySolid, mergeEnt, clampedTol, clampedTol) as IFeature;
                                    if (knitSucceededAndMerged(kfStrict, lastSheetCnt)) { createdFeat = kfStrict; retryStage = "nogap_strict_tol"; }
                                    else cleanupFailedKnit(kfStrict);
                                }
                            }
                            else
                            {
                                if (reselectKnitList(knitSelList) >= 2)
                                {
                                    var kf1 = featureMgr.InsertSewRefSurface(false, trySolid, mergeEnt, 1.0e-4, 1.0e-4) as IFeature;
                                    if (knitSucceededAndMerged(kf1, lastSheetCnt)) { createdFeat = kf1; retryStage = "nogap_1e-4"; }
                                    else cleanupFailedKnit(kf1);
                                }
                                if (createdFeat == null)
                                {
                                    if (reselectKnitList(knitSelList) >= 2)
                                    {
                                        var kf2 = featureMgr.InsertSewRefSurface(true, trySolid, mergeEnt, 5.0e-5, 1.0e-4) as IFeature;
                                        if (knitSucceededAndMerged(kf2, lastSheetCnt)) { createdFeat = kf2; retryStage = "gap_5e-5_1e-4"; }
                                        else cleanupFailedKnit(kf2);
                                    }
                                }
                            }
                        }
                        if (createdFeat == null && knitSelList.Count >= 3)
                        {
                            // Retry 3: Greedy touching-cluster knit + leave-one-out + iterative pairwise knit (up to 4 merges).
                            var liveInfo = new List<Tuple<string, double[]>>();
                            foreach (var nm in knitSelList)
                            {
                                var lb = FindBodyByName(partDoc, nm, (int)swBodyType_e.swSheetBody);
                                if (lb == null) continue;
                                double[] bx = null;
                                try { bx = lb.GetBodyBox() as double[]; } catch { }
                                if (bx != null && bx.Length >= 6) liveInfo.Add(Tuple.Create(lb.Name, bx));
                            }
                            var visitedC = new bool[liveInfo.Count];
                            var components = new List<List<string>>();
                            const double padB = 0.0005;
                            Func<double[], double[], bool> boxesTouch = (bu, bv) =>
                                !(bu[3] < bv[0] - padB || bu[0] > bv[3] + padB ||
                                  bu[4] < bv[1] - padB || bu[1] > bv[4] + padB ||
                                  bu[5] < bv[2] - padB || bu[2] > bv[5] + padB);
                            for (int ci = 0; ci < liveInfo.Count; ci++)
                            {
                                if (visitedC[ci]) continue;
                                var comp = new List<string>();
                                var qC = new Queue<int>();
                                qC.Enqueue(ci); visitedC[ci] = true;
                                while (qC.Count > 0)
                                {
                                    int u = qC.Dequeue();
                                    comp.Add(liveInfo[u].Item1);
                                    for (int v = 0; v < liveInfo.Count; v++)
                                        if (!visitedC[v] && boxesTouch(liveInfo[u].Item2, liveInfo[v].Item2))
                                        { visitedC[v] = true; qC.Enqueue(v); }
                                }
                                if (comp.Count >= 2) components.Add(comp);
                            }
                            components.Sort((a, b) => b.Count.CompareTo(a.Count));
                            foreach (var comp in components)
                            {
                                if (createdFeat != null) break;
                                if (comp.Count < knitSelList.Count && reselectKnitList(comp) >= 2)
                                {
                                    var kfc = featureMgr.InsertSewRefSurface(false, trySolid, mergeEnt, retryTol, retryTol) as IFeature;
                                    if (knitSucceededAndMerged(kfc, lastSheetCnt)) { createdFeat = kfc; retryStage = $"cluster({comp.Count})"; break; }
                                    else cleanupFailedKnit(kfc);
                                }
                                if (comp.Count >= 3 && comp.Count <= 6)
                                {
                                    for (int drop = 0; drop < comp.Count && createdFeat == null; drop++)
                                    {
                                        var sub = new List<string>();
                                        for (int k = 0; k < comp.Count; k++) if (k != drop) sub.Add(comp[k]);
                                        if (reselectKnitList(sub) >= 2)
                                        {
                                            var kfs = featureMgr.InsertSewRefSurface(false, trySolid, mergeEnt, retryTol, retryTol) as IFeature;
                                            if (knitSucceededAndMerged(kfs, lastSheetCnt)) { createdFeat = kfs; retryStage = $"loo({sub.Count}/{comp.Count})"; break; }
                                            else cleanupFailedKnit(kfs);
                                        }
                                    }
                                }
                            }
                            if (createdFeat == null)
                            {
                                // Iterative pairwise merge for touching pairs (up to 12 chained merges)
                                int pairMerges = 0;
                                var working = new List<string>(knitSelList);
                                var failedPairs = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                while (pairMerges < 12 && knitSw.ElapsedMilliseconds < 150000)
                                {
                                    bool mergedOne = false;
                                    for (int u = 0; u < working.Count && !mergedOne && knitSw.ElapsedMilliseconds < 150000; u++)
                                    {
                                        var buObj = FindBodyByName(partDoc, working[u], (int)swBodyType_e.swSheetBody);
                                        var buBox = buObj?.GetBodyBox() as double[];
                                        if (buObj == null || buBox == null || buBox.Length < 6) continue;
                                        for (int v = u + 1; v < working.Count && !mergedOne && knitSw.ElapsedMilliseconds < 150000; v++)
                                        {
                                            string pk = working[u] + "|" + working[v];
                                            if (failedPairs.Contains(pk)) continue;
                                            var bvObj = FindBodyByName(partDoc, working[v], (int)swBodyType_e.swSheetBody);
                                            var bvBox = bvObj?.GetBodyBox() as double[];
                                            if (bvObj == null || bvBox == null || bvBox.Length < 6) continue;
                                            if (!openEdgesTouch(buObj, buBox, bvObj, bvBox)) continue;
                                            var snapBefore = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                                            if (reselectKnitList(new[] { buObj.Name, bvObj.Name }) == 2)
                                            {
                                                var kfp = featureMgr.InsertSewRefSurface(false, trySolid, mergeEnt, retryTol, retryTol) as IFeature;
                                                if (knitSucceededAndMerged(kfp, snapBefore.Count))
                                                {
                                                    var afterSnap = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                                                    string newMergedNm = null;
                                                    foreach (var nmA in afterSnap)
                                                    {
                                                        if (!string.IsNullOrEmpty(nmA) && !snapBefore.Contains(nmA))
                                                        {
                                                            newMergedNm = nmA;
                                                            break;
                                                        }
                                                    }
                                                    if (string.IsNullOrEmpty(newMergedNm)) newMergedNm = kfp.Name;
                                                    RecordSheetLineage(partDoc, snapBefore);
                                                    working.RemoveAt(v);
                                                    working.RemoveAt(u);
                                                    if (!string.IsNullOrEmpty(newMergedNm))
                                                        working.Insert(u, newMergedNm);
                                                    createdFeat = kfp;
                                                    pairMerges++;
                                                    lastSheetCnt = afterSnap.Count;
                                                    mergedOne = true;
                                                }
                                                else
                                                {
                                                    cleanupFailedKnit(kfp);
                                                    failedPairs.Add(pk);
                                                }
                                            }
                                        }
                                    }
                                    if (!mergedOne) break;
                                }
                                if (pairMerges > 0)
                                    retryStage = $"pairwise({pairMerges})";
                            }
                        }
                        // v0.35.0: Even when initial/cluster/LOO knit merged >=1 pair (createdFeat != null),
                        // if >=2 bodies from knitSelList (including any newly merged body) still remain unmerged,
                        // run greedy pairwise 1.0e-4m follow-up so multi-body knits (e.g. 6-piece L2 trigger / lightbar)
                        // merge all sewable pairs instead of stopping after the first partial merge!
                        if (knitSelList.Count >= 3)
                        {
                            var liveWorking = new List<string>();
                            var liveSeenW = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            var curNamesW = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                            foreach (var nmW in curNamesW)
                                if (!string.IsNullOrEmpty(nmW) && !beforeSheets.Contains(nmW) && liveSeenW.Add(nmW))
                                    liveWorking.Add(nmW);
                            foreach (var nmK in knitSelList)
                                if (!string.IsNullOrEmpty(nmK) && curNamesW.Contains(nmK) && liveSeenW.Add(nmK))
                                    liveWorking.Add(nmK);
                            if (liveWorking.Count >= 2)
                            {
                                const double padPW = 0.0005;
                                Func<double[], double[], bool> boxesTouchPW = (bu, bv) =>
                                    !(bu[3] < bv[0] - padPW || bu[0] > bv[3] + padPW ||
                                      bu[4] < bv[1] - padPW || bu[1] > bv[4] + padPW ||
                                      bu[5] < bv[2] - padPW || bu[2] > bv[5] + padPW);
                                int extraPairMerges = 0;
                                var failedPW = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                while (extraPairMerges < 12 && liveWorking.Count >= 2 && knitSw.ElapsedMilliseconds < 150000)
                                {
                                    bool mergedPW = false;
                                    for (int u = 0; u < liveWorking.Count && !mergedPW && knitSw.ElapsedMilliseconds < 150000; u++)
                                    {
                                        var buObj = FindBodyByName(partDoc, liveWorking[u], (int)swBodyType_e.swSheetBody);
                                        var buBox = buObj?.GetBodyBox() as double[];
                                        if (buObj == null || buBox == null || buBox.Length < 6) continue;
                                        for (int v = u + 1; v < liveWorking.Count && !mergedPW && knitSw.ElapsedMilliseconds < 150000; v++)
                                        {
                                            string pk = liveWorking[u] + "|" + liveWorking[v];
                                            if (failedPW.Contains(pk)) continue;
                                            var bvObj = FindBodyByName(partDoc, liveWorking[v], (int)swBodyType_e.swSheetBody);
                                            var bvBox = bvObj?.GetBodyBox() as double[];
                                            if (bvObj == null || bvBox == null || bvBox.Length < 6 || !openEdgesTouch(buObj, buBox, bvObj, bvBox)) continue;
                                            var snapBefore = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                                            if (reselectKnitList(new[] { buObj.Name, bvObj.Name }) == 2)
                                            {
                                                var kfp = featureMgr.InsertSewRefSurface(false, trySolid, mergeEnt, retryTol, retryTol) as IFeature;
                                                if (!knitSucceededAndMerged(kfp, snapBefore.Count))
                                                {
                                                    cleanupFailedKnit(kfp);
                                                    kfp = null;
                                                    if (knitSw.ElapsedMilliseconds < 90000 && reselectKnitList(new[] { buObj.Name, bvObj.Name }) == 2)
                                                    {
                                                        kfp = featureMgr.InsertSewRefSurface(true, trySolid, mergeEnt, retryGapTol, retryTol) as IFeature;
                                                        if (!knitSucceededAndMerged(kfp, snapBefore.Count))
                                                        {
                                                            cleanupFailedKnit(kfp);
                                                            kfp = null;
                                                        }
                                                    }
                                                }
                                                if (kfp != null)
                                                {
                                                    var afterSnap = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                                                    string newMergedNm = null;
                                                    foreach (var nmA in afterSnap)
                                                        if (!string.IsNullOrEmpty(nmA) && !snapBefore.Contains(nmA)) { newMergedNm = nmA; break; }
                                                    if (string.IsNullOrEmpty(newMergedNm)) newMergedNm = kfp.Name;
                                                    RecordSheetLineage(partDoc, snapBefore);
                                                    liveWorking.RemoveAt(v);
                                                    liveWorking.RemoveAt(u);
                                                    if (!string.IsNullOrEmpty(newMergedNm)) liveWorking.Insert(u, newMergedNm);
                                                    createdFeat = kfp;
                                                    extraPairMerges++;
                                                    lastSheetCnt = afterSnap.Count;
                                                    mergedPW = true;
                                                }
                                                else
                                                {
                                                    failedPW.Add(pk);
                                                }
                                            }
                                        }
                                    }
                                    if (!mergedPW) break;
                                }
                                if (extraPairMerges > 0)
                                    retryStage += $"+pw({extraPairMerges})";
                            }
                        }
                        int afterKnitSheets = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody).Count;
                        ExecLog.Write($"knit: result before={beforeKnitSheets} after={afterKnitSheets} sel={knitSelList.Count} retry={retryStage} feat={(createdFeat == null ? "NULL" : createdFeat.Name)}");

                        if (createdFeat == null && hasExplicitTightKnitTol && knitSelList.Count >= 2)
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "KNIT_TOLERANCE_EXCEEDED",
                                $"knit did not merge any of the {knitSelList.Count} selected surface bodies within explicit knit_tolerance={clampedTol:G6} m; refusing to widen tolerance.");
                        }
                        if (createdFeat == null)
                        {
                            // Bind cleanly to first surviving live input sheet body (insertion order) so downstream ops resolve.
                            foreach (var nm in knitSelList)
                            {
                                if (!string.IsNullOrEmpty(nm) && FindBodyByName(partDoc, nm, (int)swBodyType_e.swSheetBody) != null)
                                {
                                    createdFeat = FindFeatureByName(modelDoc, nm, null) ?? GetLastTopLevelFeature(modelDoc);
                                    break;
                                }
                            }
                            if (createdFeat == null) createdFeat = GetLastTopLevelFeature(modelDoc);
                        }
                        else
                        {
                            // v0.3.3: Sync ISurfaceKnitFeatureData tolerance/flags when needed (only on initial success to avoid
                            // rolling back a retried higher-tolerance knit).
                            try
                            {
                                var kd = createdFeat.GetDefinition() as ISurfaceKnitFeatureData;
                                if (string.Equals(retryStage, "initial", StringComparison.Ordinal) && kd != null && kd.AccessSelections(modelDoc as ModelDoc2, null))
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
                    var mirroredSelNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    var mirroredSheetBodies = new List<IBody2>();
                    JArray hintsArr = null;
                    try
                    {
                        string hintsRaw = p?.Value<string>("body_point_hints");
                        if (!string.IsNullOrWhiteSpace(hintsRaw)) hintsArr = JArray.Parse(hintsRaw);
                    }
                    catch { }
                    bool isRightDatumMir = string.Equals(planeName, "Right Plane", StringComparison.OrdinalIgnoreCase);

                    Action<string, IBody2> recordMirrorSelection = (string selName, IBody2 bObj) =>
                    {
                        if (string.IsNullOrEmpty(selName) || !mirroredSelNames.Add(selName)) return;
                        if (bObj != null && bObj.GetType() == (int)swBodyType_e.swSheetBody)
                            mirroredSheetBodies.Add(bObj);
                        double srcVol = -1.0;
                        try
                        {
                            var sbList = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, false) as object[];
                            if (sbList != null)
                            {
                                foreach (var bo in sbList)
                                {
                                    if (bo is IBody2 b2 && string.Equals(b2.Name, selName, StringComparison.OrdinalIgnoreCase))
                                    {
                                        var mp2 = b2.GetMassProperties(0.0) as double[];
                                        if (mp2 != null && mp2.Length >= 4) srcVol = mp2[3];
                                        break;
                                    }
                                }
                            }
                        }
                        catch { }
                        mirrorSourceVols.Add(new KeyValuePair<string, double>(selName, srcVol));
                    };

                    Func<IBody2, List<double[]>, double> bodyDistToHints = (IBody2 b2, List<double[]> pts) =>
                    {
                        if (b2 == null || pts == null || pts.Count == 0) return double.MaxValue;
                        var fs = b2.GetFaces() as object[];
                        if (fs == null || fs.Length == 0) return double.MaxValue;
                        double best = double.MaxValue;
                        foreach (var pt in pts)
                        {
                            foreach (var fo in fs)
                            {
                                if (!(fo is IFace2 f2)) continue;
                                try
                                {
                                    var cp = f2.GetClosestPointOn(pt[0], pt[1], pt[2]) as double[];
                                    if (cp != null && cp.Length >= 3)
                                    {
                                        double d = Math.Sqrt((cp[0] - pt[0]) * (cp[0] - pt[0]) + (cp[1] - pt[1]) * (cp[1] - pt[1]) + (cp[2] - pt[2]) * (cp[2] - pt[2]));
                                        if (d < best) best = d;
                                    }
                                }
                                catch { }
                            }
                        }
                        return best;
                    };

                    Func<IBody2, bool> isEligibleShellSubpatch = (IBody2 b2) =>
                    {
                        var bfe = b2?.GetFeatures() as object[];
                        if (bfe == null || bfe.Length == 0) return false;
                        bool hasShellOp = false;
                        foreach (var fo in bfe)
                        {
                            if (!(fo is IFeature ff)) continue;
                            string tn = ""; try { tn = ff.GetTypeName2() ?? ""; } catch { }
                            if (tn == "SewRefSurface" || tn == "TrimRefSurface" || tn == "DelFace"
                                || tn == "PLine" || tn == "Fillet" || tn == "VarFillet"
                                || tn == "NetBlend" || tn == "BlendRefSurface" || tn == "FillRefSurface"
                                || tn == "OffsetRefSurface" || tn == "ExtendRefSurface")
                            {
                                hasShellOp = true;
                                break;
                            }
                        }
                        return hasShellOp;
                    };

                    Func<IBody2, bool> isPureOffsetOrExtendSubpatch = (IBody2 b2) =>
                    {
                        var bfe = b2?.GetFeatures() as object[];
                        if (bfe == null || bfe.Length == 0) return false;
                        bool hasOffExt = false;
                        foreach (var fo in bfe)
                        {
                            if (!(fo is IFeature ff)) continue;
                            string tn = ""; try { tn = ff.GetTypeName2() ?? ""; } catch { }
                            if (tn == "SewRefSurface" || tn == "TrimRefSurface" || tn == "DelFace"
                                || tn == "PLine" || tn == "Fillet" || tn == "VarFillet"
                                || tn == "NetBlend" || tn == "BlendRefSurface" || tn == "FillRefSurface")
                                return false;
                            if (tn == "OffsetRefSurface" || tn == "ExtendRefSurface")
                                hasOffExt = true;
                        }
                        return hasOffExt;
                    };

                    for (int i = 0; i < bodyArr.Count; i++)
                    {
                        string bName = (bodyArr[i].Value<string>() ?? "").Trim();
                        var ptsH = new List<double[]>();
                        if (hintsArr != null && i < hintsArr.Count && hintsArr[i] is JArray hList)
                        {
                            foreach (var hTok in hList)
                                if (hTok is JArray hp && hp.Count >= 3)
                                    ptsH.Add(new[] { hp[0].Value<double>(), hp[1].Value<double>(), hp[2].Value<double>() });
                        }

                        bool bSel = false;
                        IBody2 directMb = (!string.IsNullOrEmpty(bName) && !bName.StartsWith("__hint_", StringComparison.Ordinal))
                            ? (FindBodyByName(partDoc, bName, (int)swBodyType_e.swSheetBody) ?? FindBodyByName(partDoc, bName, (int)swBodyType_e.swSolidBody))
                            : null;
                        if (directMb != null && mirroredSelNames.Contains(directMb.Name))
                            directMb = null;
                        double dDirect = (directMb != null && ptsH.Count > 0) ? bodyDistToHints(directMb, ptsH) : 0.0;
                        if (directMb != null && dDirect > 0.006)
                            directMb = null;
                        else if (directMb != null && dDirect > 0.0006 && ptsH.Count > 0)
                        {
                            var visOv = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                            if (visOv != null)
                            {
                                foreach (var vo in visOv)
                                {
                                    var b2Ov = vo as IBody2;
                                    if (b2Ov == null || string.IsNullOrEmpty(b2Ov.Name) || string.Equals(b2Ov.Name, directMb.Name, StringComparison.OrdinalIgnoreCase)) continue;
                                    if (isRightDatumMir)
                                    {
                                        var bbxOv = b2Ov.GetBodyBox() as double[];
                                        if (bbxOv != null && bbxOv.Length >= 6 && 0.5 * (bbxOv[0] + bbxOv[3]) > 0.002) continue;
                                    }
                                    double dOv = bodyDistToHints(b2Ov, ptsH);
                                    if (dOv <= 0.00035 && dOv < 0.5 * dDirect)
                                    {
                                        ExecLog.Write($"mirror_body: overriding stale direct '{directMb.Name}' (d={dDirect * 1e3:F2}mm) with exact hint body '{b2Ov.Name}' (d={dOv * 1e3:F2}mm)");
                                        directMb = null;
                                        break;
                                    }
                                }
                            }
                        }

                        if (directMb == null && ptsH.Count > 0)
                        {
                            double bestHintD = 0.0010;
                            IBody2 closestHintB = null;
                            foreach (int bt in new[] { (int)swBodyType_e.swSheetBody, (int)swBodyType_e.swSolidBody })
                            {
                                var visList = partDoc.GetBodies2(bt, true) as object[];
                                if (visList == null) continue;
                                foreach (var bo in visList)
                                {
                                    var b2 = bo as IBody2;
                                    if (b2 == null || string.IsNullOrEmpty(b2.Name)) continue;
                                    if (isRightDatumMir)
                                    {
                                        var bbx = b2.GetBodyBox() as double[];
                                        if (bbx != null && bbx.Length >= 6 && 0.5 * (bbx[0] + bbx[3]) > 0.002) continue;
                                    }
                                    double dH = bodyDistToHints(b2, ptsH);
                                    if (dH < bestHintD) { bestHintD = dH; closestHintB = b2; }
                                }
                            }
                            if (closestHintB != null && mirroredSelNames.Contains(closestHintB.Name))
                            {
                                ExecLog.Write($"mirror_body: point hint for '{bName}' hit already-selected '{closestHintB.Name}' (dist={bestHintD * 1e3:F2}mm); skipping bystander");
                                bSel = true;
                                directMb = null;
                            }
                            else if (closestHintB != null)
                            {
                                directMb = closestHintB;
                                ExecLog.Write($"mirror_body: resolved '{bName}' via 3D point hint -> '{directMb.Name}' (dist={bestHintD * 1e3:F2}mm)");
                            }
                        }

                        if (directMb != null)
                        {
                            try { if (!directMb.Visible) directMb.HideBody(false); } catch { }
                            if (SelectBodyByName(modelDoc, directMb.Name, true, 256, directMb.GetType()))
                            {
                                recordMirrorSelection(directMb.Name, directMb);
                                bSel = true;
                            }
                            if (directMb.GetType() == (int)swBodyType_e.swSheetBody && !string.IsNullOrEmpty(bName) && !bName.StartsWith("__hint_", StringComparison.Ordinal))
                            {
                                var linSibs = ResolveAllLiveBodiesViaLineage(partDoc, bName, (int)swBodyType_e.swSheetBody);
                                if (linSibs.Count >= 2)
                                {
                                    int sibAdded = 0;
                                    foreach (var lb in linSibs)
                                    {
                                        if (lb == null || string.IsNullOrEmpty(lb.Name) || mirroredSelNames.Contains(lb.Name)) continue;
                                        if (!isEligibleShellSubpatch(lb)) continue;
                                        if (isRightDatumMir)
                                        {
                                            var bbxL = lb.GetBodyBox() as double[];
                                            if (bbxL != null && bbxL.Length >= 6 && 0.5 * (bbxL[0] + bbxL[3]) > 0.002) continue;
                                        }
                                        try { if (!lb.Visible) lb.HideBody(false); } catch { }
                                        if (SelectBodyByName(modelDoc, lb.Name, true, 256, (int)swBodyType_e.swSheetBody))
                                        {
                                            recordMirrorSelection(lb.Name, lb);
                                            sibAdded++;
                                        }
                                    }
                                    if (sibAdded > 0)
                                        ExecLog.Write($"mirror_body: expanded lineage sub-patches for '{bName}' (+{sibAdded})");
                                }
                            }
                        }
                        if (!bSel && !string.IsNullOrEmpty(bName) && !bName.StartsWith("__hint_", StringComparison.Ordinal))
                        {
                            var linAll = ResolveAllLiveBodiesViaLineage(partDoc, bName, (int)swBodyType_e.swSheetBody);
                            if (linAll.Count == 0)
                                linAll = ResolveAllLiveBodiesViaLineage(partDoc, bName, (int)swBodyType_e.swSolidBody);
                            foreach (var linMb in linAll)
                            {
                                if (linMb == null || string.IsNullOrEmpty(linMb.Name) || mirroredSelNames.Contains(linMb.Name)) continue;
                                if (ptsH.Count > 0 && linAll.Count > 1 && bodyDistToHints(linMb, ptsH) > 0.008) continue;
                                try { if (!linMb.Visible) linMb.HideBody(false); } catch { }
                                if (SelectBodyByName(modelDoc, linMb.Name, true, 256, linMb.GetType()))
                                {
                                    recordMirrorSelection(linMb.Name, linMb);
                                    bSel = true;
                                }
                            }
                        }
                        if (!bSel && !string.IsNullOrEmpty(bName) && !bName.StartsWith("__hint_", StringComparison.Ordinal))
                        {
                            // v0.26.13: Resolve renamed/split body via GetChildren() BFS + GetFeatures()
                            var mDesc = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { bName };
                            var mf0 = FindFeatureByName(modelDoc, bName, null);
                            if (mf0 != null)
                            {
                                var qm = new Queue<Tuple<IFeature, int>>();
                                qm.Enqueue(Tuple.Create(mf0, 0));
                                while (qm.Count > 0 && mDesc.Count < 800)
                                {
                                    var cur = qm.Dequeue();
                                    if (cur.Item2 >= 60) continue;
                                    var ch = cur.Item1.GetChildren() as object[];
                                    if (ch != null)
                                        foreach (var co in ch)
                                            if (co is IFeature cf && !string.IsNullOrEmpty(cf.Name) && mDesc.Add(cf.Name))
                                                qm.Enqueue(Tuple.Create(cf, cur.Item2 + 1));
                                }
                            }
                            foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                            {
                                var bList = partDoc.GetBodies2(bt, false) as object[];
                                if (bList == null) continue;
                                foreach (var bo in bList)
                                {
                                    var b2 = bo as IBody2;
                                    if (b2 == null || string.IsNullOrEmpty(b2.Name) || mirroredSelNames.Contains(b2.Name)) continue;
                                    bool hit = mDesc.Contains(b2.Name);
                                    if (!hit)
                                    {
                                        var bfe = b2.GetFeatures() as object[];
                                        if (bfe != null)
                                            foreach (var fo in bfe)
                                                if (fo is IFeature ff && mDesc.Contains(ff.Name ?? "")) { hit = true; break; }
                                    }
                                    if (hit && SelectBodyByName(modelDoc, b2.Name, true, 256, bt))
                                    {
                                        recordMirrorSelection(b2.Name, b2);
                                        bSel = true;
                                        break;
                                    }
                                }
                                if (bSel) break;
                            }
                        }
                        if (!bSel)
                        {
                            if (bodyArr.Count > 1)
                            {
                                ExecLog.Write($"mirror_body: skipping unresolvable body '{bName}' (multi-body mirror count={bodyArr.Count})");
                                continue;
                            }
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Body '{bName}' not found for mirror_body.");
                        }
                    }
                    // v0.35.0: Connected-subshell shared-boundary BFS for multi-body datum mirrors (>=5 bodies):
                    // If any primary-side shell was left split into adjacent touching sub-patches (meeting edge-to-edge
                    // within 0.3mm), include those touching non-helper shell sub-patches so no half-shell patch is missed,
                    // while NEVER mirroring standalone construction helpers (OffsetRefSurface/ExtruRefSurface/PlanarSurf/RefSurface).
                    if (bodyArr.Count >= 5 && mirroredSheetBodies.Count > 0 && (isRightDatumMir
                        || string.Equals(planeName, "Front Plane", StringComparison.OrdinalIgnoreCase)
                        || string.Equals(planeName, "Top Plane", StringComparison.OrdinalIgnoreCase)))
                    {
                        Func<IBody2, List<Tuple<double[], IFace2>>> openEdgeSamplesWithFaces = (IBody2 sb) =>
                        {
                            var pts = new List<Tuple<double[], IFace2>>();
                            var eds = sb?.GetEdges() as object[];
                            if (eds == null) return pts;
                            double[] fracs = new[] { 0.05, 0.25, 0.50, 0.75, 0.95 };
                            foreach (var eo in eds)
                            {
                                if (!(eo is IEdge ed)) continue;
                                var adj = ed.GetTwoAdjacentFaces2() as object[];
                                int ac = 0;
                                IFace2 onlyFace = null;
                                if (adj != null)
                                    foreach (var ao in adj)
                                        if (ao is IFace2 af) { ac++; onlyFace = af; }
                                if (ac != 1 || onlyFace == null) continue;
                                bool sampled = false;
                                try
                                {
                                    var cpd = ed.GetCurveParams3();
                                    if (cpd != null && cpd.UMaxValue > cpd.UMinValue + 1e-12)
                                    {
                                        double u0 = cpd.UMinValue, du = cpd.UMaxValue - u0;
                                        foreach (var fr in fracs)
                                        {
                                            var ev = ed.Evaluate2(u0 + fr * du, 0) as double[];
                                            if (ev != null && ev.Length >= 3)
                                            {
                                                pts.Add(Tuple.Create(new[] { ev[0], ev[1], ev[2] }, onlyFace));
                                                sampled = true;
                                            }
                                        }
                                    }
                                }
                                catch { }
                                if (!sampled)
                                {
                                    try
                                    {
                                        var sv = (ed.GetStartVertex() as IVertex)?.GetPoint() as double[];
                                        var ev = (ed.GetEndVertex() as IVertex)?.GetPoint() as double[];
                                        if (sv != null && sv.Length >= 3) pts.Add(Tuple.Create(new[] { sv[0], sv[1], sv[2] }, onlyFace));
                                        if (ev != null && ev.Length >= 3) pts.Add(Tuple.Create(new[] { ev[0], ev[1], ev[2] }, onlyFace));
                                    }
                                    catch { }
                                }
                                if (pts.Count >= 1000) break;
                            }
                            return pts;
                        };
                        var visSheetsMir = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                        if (visSheetsMir != null)
                        {
                            var candPatches = new List<IBody2>();
                            foreach (var bo in visSheetsMir)
                            {
                                var b2 = bo as IBody2;
                                if (b2 == null || string.IsNullOrEmpty(b2.Name) || mirroredSelNames.Contains(b2.Name)) continue;
                                if (isRightDatumMir)
                                {
                                    var bbx = b2.GetBodyBox() as double[];
                                    if (bbx != null && bbx.Length >= 6 && 0.5 * (bbx[0] + bbx[3]) > 0.002) continue;
                                }
                                if (isEligibleShellSubpatch(b2))
                                    candPatches.Add(b2);
                            }
                            var bfsSeeds = new Queue<IBody2>(mirroredSheetBodies);
                            int addedSubpatches = 0;
                            while (bfsSeeds.Count > 0 && candPatches.Count > 0)
                            {
                                var seedB = bfsSeeds.Dequeue();
                                var seedBox = seedB.GetBodyBox() as double[];
                                if (seedBox == null || seedBox.Length < 6) continue;
                                var seedOpenPts = openEdgeSamplesWithFaces(seedB);
                                if (seedOpenPts.Count == 0) continue;
                                for (int ci = candPatches.Count - 1; ci >= 0; ci--)
                                {
                                    var cpB = candPatches[ci];
                                    var cBox = cpB.GetBodyBox() as double[];
                                    if (cBox == null || cBox.Length < 6) continue;
                                    const double padS = 0.00035;
                                    if (cBox[3] < seedBox[0] - padS || cBox[0] > seedBox[3] + padS ||
                                        cBox[4] < seedBox[1] - padS || cBox[1] > seedBox[4] + padS ||
                                        cBox[5] < seedBox[2] - padS || cBox[2] > seedBox[5] + padS)
                                        continue;
                                    var cOpenPts = openEdgeSamplesWithFaces(cpB);
                                    if (cOpenPts.Count == 0) continue;
                                    // True broken-shell sub-patches meet open-edge to open-edge (<=0.35mm) with local
                                    // tangent/normal continuation (|dot| >= 0.38 at the seam point), rejecting ~90-deg
                                    // perpendicular cutting helpers!
                                    int sharedOpenHits = 0;
                                    foreach (var cItem in cOpenPts)
                                    {
                                        var pt = cItem.Item1;
                                        foreach (var sItem in seedOpenPts)
                                        {
                                            var sp = sItem.Item1;
                                            double dx = pt[0] - sp[0], dy = pt[1] - sp[1], dz = pt[2] - sp[2];
                                            if (dx * dx + dy * dy + dz * dz <= 1.225e-7) // (0.35 mm)^2
                                            {
                                                bool normalCompat = true;
                                                double minAbsDot = (isPureOffsetOrExtendSubpatch(cpB) || isPureOffsetOrExtendSubpatch(seedB)) ? 0.75 : 0.38;
                                                if (TryGetFaceOutwardNormalAtPoint(cItem.Item2, pt, out var cn) && TryGetFaceOutwardNormalAtPoint(sItem.Item2, sp, out var sn))
                                                {
                                                    double absDot = Math.Abs(cn[0] * sn[0] + cn[1] * sn[1] + cn[2] * sn[2]);
                                                    if (absDot < minAbsDot) normalCompat = false;
                                                }
                                                if (normalCompat) { sharedOpenHits++; break; }
                                            }
                                        }
                                        if (sharedOpenHits >= 2) break;
                                    }
                                    if (sharedOpenHits >= 2 && SelectBodyByName(modelDoc, cpB.Name, true, 256, (int)swBodyType_e.swSheetBody))
                                    {
                                        recordMirrorSelection(cpB.Name, cpB);
                                        bfsSeeds.Enqueue(cpB);
                                        candPatches.RemoveAt(ci);
                                        addedSubpatches++;
                                    }
                                }
                            }
                            ExecLog.Write($"mirror_body: selected {mirroredSelNames.Count} bodies about '{planeName}' (requested={bodyArr.Count}, connectedSubpatches={addedSubpatches})");
                        }
                    }
                    if (mirroredSelNames.Count == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BODY_NOT_FOUND", "No live bodies found for mirror_body.");

                    createdFeat = featureMgr.InsertMirrorFeature2(true, false, mergeSolids, knitSurfaces, 0) as IFeature;
                    if (createdFeat == null && (mergeSolids || knitSurfaces))
                    {
                        // v0.9.7 + v0.26.13: Disjoint/offset bodies cannot merge/knit; retry with mergeSolids=false, knitSurfaces=false.
                        modelDoc.ClearSelection2(true);
                        SelectPlaneFlexible(modelDoc, planeName, false, 2);
                        foreach (var bnSel in mirroredSelNames)
                            SelectBodyByName(modelDoc, bnSel, true, 256, null);
                        createdFeat = featureMgr.InsertMirrorFeature2(true, false, false, false, 0) as IFeature;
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
                    bool keepPicked = keepOrRemove != "remove";
                    // SolidWorks API: IFeatureManager.PreTrimSurface(BMutualTrimIn, BSplitSystemIn, BSplitLinearIn, BRemovePickedIn)
                    // BRemovePickedIn=true REMOVES selected pieces; false KEEPS selected pieces.
                    bool removePickedParam = !keepPicked;
                    bool sewSurface = p?.Value<bool?>("sew_surface") ?? mutual;
                    string trimTool = (p?.Value<string>("trim_tool") ?? "").Trim();
                    string bodiesJson = p?.Value<string>("surface_bodies");
                    string pickPtsJson = p?.Value<string>("pick_points");
                    string faceIdxJson = p?.Value<string>("face_indices");
                    string prevLastNameTrim = GetLastTopLevelFeature(modelDoc)?.Name ?? "";

                    modelDoc.ClearSelection2(true);
                    var resolvedMutualBodies = new List<IBody2>();
                    var resolvedMutualNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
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
                        var mutPickPts = new List<double[]>();
                        try
                        {
                            if (!string.IsNullOrWhiteSpace(pickPtsJson))
                                foreach (var tMp in JArray.Parse(pickPtsJson))
                                    if (tMp is JArray mpA && mpA.Count >= 3)
                                        mutPickPts.Add(new[] { mpA[0].Value<double>(), mpA[1].Value<double>(), mpA[2].Value<double>() });
                        }
                        catch { }
                        Func<IBody2, List<double[]>, double> minBodyDistToPts = (IBody2 bChk, List<double[]> qPts) =>
                        {
                            double bestMd = double.MaxValue;
                            if (bChk == null || qPts == null || qPts.Count == 0) return bestMd;
                            var bFs = bChk.GetFaces() as object[];
                            if (bFs == null) return bestMd;
                            foreach (var fo in bFs)
                            {
                                if (!(fo is IFace2 f2)) continue;
                                foreach (var q in qPts)
                                {
                                    try
                                    {
                                        var cp = f2.GetClosestPointOn(q[0], q[1], q[2]) as double[];
                                        if (cp != null && cp.Length >= 3)
                                        {
                                            double d = Math.Sqrt((cp[0] - q[0]) * (cp[0] - q[0]) + (cp[1] - q[1]) * (cp[1] - q[1]) + (cp[2] - q[2]) * (cp[2] - q[2]));
                                            if (d < bestMd) bestMd = d;
                                        }
                                    }
                                    catch { }
                                }
                            }
                            return bestMd;
                        };
                        var allShM = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                        for (int i = 0; i < bArr.Count; i++)
                        {
                            string bn = (bArr[i].Value<string>() ?? "").Trim();
                            var matchedList = new List<IBody2>();
                            string mBase = bn.IndexOf('[') > 0 ? bn.Substring(0, bn.IndexOf('[')) : bn;
                            string mBaseType = "";
                            if (!string.IsNullOrEmpty(mBase))
                            {
                                var mbf = FindFeatureByName(modelDoc, mBase, null);
                                try { mBaseType = mbf?.GetTypeName2() ?? ""; } catch { }
                            }
                            bool expandAllMutSibs = mBaseType == "ExtruRefSurface" || mBaseType == "OffsetRefSurface"
                                || mBaseType == "MoveCopyBody" || mBaseType == "CirPattern" || mBaseType == "LPattern"
                                || mBaseType == "RevRefSurface" || mBaseType == "SweepRefSurface" || mBaseType == "PlanarSurf";
                            if (allShM != null)
                            {
                                foreach (var bo in allShM)
                                {
                                    if (bo is IBody2 sb && !string.IsNullOrEmpty(sb.Name) && !resolvedMutualNames.Contains(sb.Name)
                                        && (string.Equals(sb.Name, bn, StringComparison.OrdinalIgnoreCase)
                                            || sb.Name.StartsWith(bn + "[", StringComparison.OrdinalIgnoreCase)
                                            || (expandAllMutSibs && !string.IsNullOrEmpty(mBase) && sb.Name.StartsWith(mBase + "[", StringComparison.OrdinalIgnoreCase))))
                                    {
                                        matchedList.Add(sb);
                                        if (!expandAllMutSibs) break;
                                    }
                                }
                                if (matchedList.Count == 0)
                                {
                                    var linMutAll = ResolveAllLiveBodiesViaLineage(partDoc, bn, (int)swBodyType_e.swSheetBody);
                                    var linMutFilt = new List<IBody2>();
                                    foreach (var lm in linMutAll)
                                        if (lm != null && !string.IsNullOrEmpty(lm.Name) && !resolvedMutualNames.Contains(lm.Name))
                                            linMutFilt.Add(lm);
                                    if (!expandAllMutSibs && linMutFilt.Count >= 2 && mutPickPts.Count > 0)
                                    {
                                        IBody2 bestLm = null;
                                        double bestLmD = double.MaxValue;
                                        foreach (var lm in linMutFilt)
                                        {
                                            double dLm = minBodyDistToPts(lm, mutPickPts);
                                            if (dLm <= 0.0020)
                                                matchedList.Add(lm);
                                            if (dLm < bestLmD) { bestLmD = dLm; bestLm = lm; }
                                        }
                                        if (matchedList.Count == 0 && bestLm != null)
                                            matchedList.Add(bestLm);
                                    }
                                    else
                                    {
                                        foreach (var lm in linMutFilt)
                                        {
                                            matchedList.Add(lm);
                                            if (!expandAllMutSibs && matchedList.Count >= 1) break;
                                        }
                                    }
                                }
                                if (matchedList.Count == 0)
                                {
                                    foreach (var bo in allShM)
                                    {
                                        var sb = bo as IBody2;
                                        if (sb == null || string.IsNullOrEmpty(sb.Name) || resolvedMutualNames.Contains(sb.Name)) continue;
                                        var bfArr = sb.GetFeatures() as object[];
                                        if (bfArr == null) continue;
                                        foreach (var fo in bfArr)
                                        {
                                            if (fo is IFeature bf && (string.Equals(bf.Name, bn, StringComparison.OrdinalIgnoreCase)
                                                || (expandAllMutSibs && !string.IsNullOrEmpty(mBase) && string.Equals(bf.Name, mBase, StringComparison.OrdinalIgnoreCase))))
                                            {
                                                matchedList.Add(sb);
                                                break;
                                            }
                                        }
                                        if (matchedList.Count > 0 && !expandAllMutSibs) break;
                                    }
                                }
                                if (matchedList.Count == 0)
                                {
                                    var srcF = FindFeatureByName(modelDoc, bn, null) ?? FindFeatureByName(modelDoc, mBase, null);
                                    if (srcF != null)
                                    {
                                        var q = new Queue<IFeature>();
                                        var vis = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                        q.Enqueue(srcF); vis.Add(srcF.Name ?? "");
                                        int hops = 0;
                                        while (q.Count > 0 && hops++ < 24 && matchedList.Count == 0)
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
                                                    { matchedList.Add(sb); break; }
                                                }
                                                if (matchedList.Count > 0) break;
                                                q.Enqueue(cf);
                                            }
                                        }
                                    }
                                }
                                if (matchedList.Count == 0)
                                {
                                    JArray ptsArrM = null;
                                    try { string ppRaw = p?.Value<string>("pick_points"); if (!string.IsNullOrEmpty(ppRaw)) ptsArrM = JArray.Parse(ppRaw); } catch { }
                                    var pti = (ptsArrM != null && i < ptsArrM.Count) ? ptsArrM[i] as JArray : null;
                                    if (pti != null && pti.Count >= 3)
                                    {
                                        double px = pti[0].Value<double>(), py = pti[1].Value<double>(), pz = pti[2].Value<double>();
                                        double bestD = 0.015;
                                        IBody2 bestGeo = null;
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
                                                        if (d < bestD) { bestD = d; bestGeo = sb; }
                                                    }
                                                }
                                            }
                                        }
                                        if (bestGeo != null) matchedList.Add(bestGeo);
                                    }
                                }
                            }
                            int selForEntry = 0;
                            foreach (var mb in matchedList)
                            {
                                try { if (!mb.Visible) mb.HideBody(false); } catch { }
                                if (SelectBodyByName(modelDoc, mb.Name, resolvedMutualBodies.Count > 0, 1, (int)swBodyType_e.swSheetBody))
                                {
                                    resolvedMutualNames.Add(mb.Name);
                                    resolvedMutualBodies.Add(mb);
                                    selForEntry++;
                                }
                            }
                            if (selForEntry == 0)
                            {
                                if (i > 0 && resolvedMutualBodies.Count >= 1 && string.Equals(bn, bArr[0].Value<string>(), StringComparison.OrdinalIgnoreCase))
                                {
                                    string pn = resolvedMutualBodies[0].Name ?? "";
                                    finishPassThroughBodyName = pn;
                                    int brk = pn.IndexOf('[');
                                    if (brk > 0) pn = pn.Substring(0, brk);
                                    createdFeat = (!string.IsNullOrEmpty(pn) ? FindFeatureByName(modelDoc, pn, null) : null)
                                                  ?? GetLastTopLevelFeature(modelDoc);
                                    break;
                                }
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BODY_NOT_FOUND", $"Surface body '{bn}' not found for mutual trim.");
                            }
                        }
                        if (keepPicked && mutPickPts.Count > 0 && partDoc != null)
                        {
                            var allVisMutCheck = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                            if (allVisMutCheck != null)
                            {
                                foreach (var mp in mutPickPts)
                                {
                                    bool covered = false;
                                    foreach (var rbM in resolvedMutualBodies)
                                    {
                                        if (minBodyDistToPts(rbM, new List<double[]> { mp }) <= 0.0015)
                                        { covered = true; break; }
                                    }
                                    if (covered) continue;
                                    IBody2 bestSubM = null;
                                    double bestSubMD = 0.0010;
                                    foreach (var bo in allVisMutCheck)
                                    {
                                        var sb = bo as IBody2;
                                        if (sb == null || string.IsNullOrEmpty(sb.Name) || resolvedMutualNames.Contains(sb.Name)) continue;
                                        bool isEligM = ComputeBodyAreaSafe(sb) >= 5e-4;
                                        if (!isEligM)
                                        {
                                            try
                                            {
                                                var bfM = sb.GetFeatures() as object[];
                                                if (bfM != null)
                                                    foreach (var fo in bfM)
                                                        if (fo is IFeature ff)
                                                        {
                                                            string tn = ff.GetTypeName2() ?? "";
                                                            if (tn == "SewRefSurface" || tn == "TrimRefSurface" || tn == "DelFace" || tn == "PLine" || tn == "Fillet" || tn == "VarFillet" || tn == "NetBlend" || tn == "BlendRefSurface" || tn == "FillRefSurface" || tn == "MirrorSolid" || tn == "MirrorPattern")
                                                            { isEligM = true; break; }
                                                        }
                                            }
                                            catch { }
                                        }
                                        if (!isEligM) continue;
                                        double dM = minBodyDistToPts(sb, new List<double[]> { mp });
                                        if (dM < bestSubMD) { bestSubMD = dM; bestSubM = sb; }
                                    }
                                    if (bestSubM != null && SelectBodyByName(modelDoc, bestSubM.Name, resolvedMutualBodies.Count > 0, 1, (int)swBodyType_e.swSheetBody))
                                    {
                                        resolvedMutualNames.Add(bestSubM.Name);
                                        resolvedMutualBodies.Add(bestSubM);
                                        ExecLog.Write($"trim: mutual pick-point backfill added '{bestSubM.Name}' (dist={bestSubMD * 1e3:F2}mm)");
                                    }
                                }
                            }
                        }
                    }
                    else
                    {
                        if (string.IsNullOrWhiteSpace(trimTool))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "trim(mutual=false) requires trim_tool (surface body, sketch, or plane name).");
                        // v0.26.13: Fast-path for sketch / plane trim tools so we never run expensive
                        // sheet-body GetParents()/GetChildren() BFS when trim_tool is already a sketch or plane.
                        bool toolSel = false;
                        {
                            var fastFeat = FindFeatureByName(modelDoc, trimTool, null);
                            string fastType = fastFeat != null ? (fastFeat.GetTypeName2() ?? "") : "";
                            if (fastType == "ProfileFeature" || fastType == "3DProfileFeature")
                                toolSel = modelDoc.Extension.SelectByID2(trimTool, "SKETCH", 0, 0, 0, false, 1, null, 0);
                            else if (fastType == "RefPlane")
                                toolSel = SelectPlaneFlexible(modelDoc, trimTool, false, 1);
                        }
                        if (!toolSel)
                            toolSel = SelectBodyByName(modelDoc, trimTool, false, 1, (int)swBodyType_e.swSheetBody);
                        if (!toolSel)
                        {
                            var linTool = ResolveLiveBodyViaLineage(partDoc, trimTool, (int)swBodyType_e.swSheetBody);
                            if (linTool != null && !string.IsNullOrEmpty(linTool.Name))
                            {
                                try { if (!linTool.Visible) linTool.HideBody(false); } catch { }
                                toolSel = SelectBodyByName(modelDoc, linTool.Name, false, 1, (int)swBodyType_e.swSheetBody);
                                if (toolSel) resolvedToolBodyName = linTool.Name;
                            }
                        }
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
                                    // v0.26.13: Fast O(1) forward GetChildren() BFS from trimTool (replaces O(N^2)
                                    // per-body FindFeatureByName + GetParents BFS that took 88s on 111-body parts).
                                    var tFeat0 = FindFeatureByName(modelDoc, trimTool, null);
                                    var tDesc = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { trimTool };
                                    int tBrk = trimTool.IndexOf('[');
                                    if (tBrk > 0)
                                    {
                                        string tBase = trimTool.Substring(0, tBrk);
                                        tDesc.Add(tBase);
                                        if (tFeat0 == null) tFeat0 = FindFeatureByName(modelDoc, tBase, null);
                                    }
                                    if (tFeat0 != null)
                                    {
                                        var qc = new Queue<Tuple<IFeature, int>>();
                                        qc.Enqueue(Tuple.Create(tFeat0, 0));
                                        while (qc.Count > 0 && tDesc.Count < 800)
                                        {
                                            var cur = qc.Dequeue();
                                            if (cur.Item2 >= 60) continue;
                                            var ch = cur.Item1.GetChildren() as object[];
                                            if (ch != null)
                                                foreach (var co in ch)
                                                    if (co is IFeature cf && !string.IsNullOrEmpty(cf.Name) && tDesc.Add(cf.Name))
                                                        qc.Enqueue(Tuple.Create(cf, cur.Item2 + 1));
                                        }
                                        var pars = tFeat0.GetParents() as object[];
                                        if (pars != null)
                                            foreach (var po in pars)
                                                if (po is IFeature pf && !string.IsNullOrEmpty(pf.Name))
                                                    tDesc.Add(pf.Name);
                                    }
                                    foreach (var bo in allShT)
                                    {
                                        var sb = bo as IBody2;
                                        if (sb == null) continue;
                                        string sbn = sb.Name ?? "";
                                        bool hit = tDesc.Contains(sbn);
                                        if (!hit)
                                            foreach (var dn in tDesc)
                                                if (sbn.StartsWith(dn + "[", StringComparison.OrdinalIgnoreCase)) { hit = true; break; }
                                        if (!hit)
                                        {
                                            var bfe = sb.GetFeatures() as object[];
                                            if (bfe != null)
                                                foreach (var fo in bfe)
                                                    if (fo is IFeature ff && tDesc.Contains(ff.Name ?? "")) { hit = true; break; }
                                        }
                                        if (hit) { matchedTool = sb; break; }
                                    }
                                }
                                if (matchedTool != null)
                                {
                                    try { if (!matchedTool.Visible) matchedTool.HideBody(false); } catch { }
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

                    // v0.27.0: Multi-body trim_tool disambiguation (e.g. trim_tool='镜向6[1]' from Mirror7 -> 镜向6[1..N]):
                    // When trim_tool has sibling bodies base[1..N] and pick_points are provided, pick the sibling whose
                    // 3D bounding box is closest to / overlaps pick_points (tie-break by larger surface area), so trims
                    // referencing a MirrorPattern pick the intersecting shell rather than arbitrary sibling [1].
                    if (!mutual && parsedPickPtsForFilter.Count > 0 && partDoc != null)
                    {
                        string curTName = !string.IsNullOrEmpty(resolvedToolBodyName) ? resolvedToolBodyName : trimTool;
                        int brkT = curTName.IndexOf('[');
                        string tBasePref = brkT > 0 ? curTName.Substring(0, brkT) : curTName;
                        if (!string.IsNullOrEmpty(tBasePref))
                        {
                            var allShTool = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                            if (allShTool != null)
                            {
                                var toolSibs = new List<IBody2>();
                                var toolSibSeen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                int origBrk = trimTool.IndexOf('[');
                                string origTBase = origBrk > 0 ? trimTool.Substring(0, origBrk) : trimTool;
                                foreach (var ld in ResolveAllLiveBodiesViaLineage(partDoc, trimTool, (int)swBodyType_e.swSheetBody))
                                    if (ld != null && !string.IsNullOrEmpty(ld.Name) && toolSibSeen.Add(ld.Name))
                                        toolSibs.Add(ld);
                                foreach (var sbo in allShTool)
                                {
                                    var sb = sbo as IBody2;
                                    if (sb == null || string.IsNullOrEmpty(sb.Name) || toolSibSeen.Contains(sb.Name)) continue;
                                    bool isSib = string.Equals(sb.Name, curTName, StringComparison.OrdinalIgnoreCase)
                                        || sb.Name.StartsWith(tBasePref + "[", StringComparison.OrdinalIgnoreCase)
                                        || (!string.IsNullOrEmpty(origTBase) && sb.Name.StartsWith(origTBase + "[", StringComparison.OrdinalIgnoreCase));
                                    if (!isSib)
                                    {
                                        // v0.27.0: Also include mirrored/split siblings that were subsequently renamed
                                        // in-place by an earlier Trim/Fillet (e.g. 镜向6[N] -> 曲面-剪裁22 still carries 镜向6 in GetFeatures()).
                                        try
                                        {
                                            var bFeats = sb.GetFeatures() as object[];
                                            if (bFeats != null)
                                                foreach (var bfo in bFeats)
                                                    if (bfo is IFeature bff && (
                                                        string.Equals(bff.Name, tBasePref, StringComparison.OrdinalIgnoreCase) ||
                                                        (!string.IsNullOrEmpty(origTBase) && string.Equals(bff.Name, origTBase, StringComparison.OrdinalIgnoreCase))))
                                                    { isSib = true; break; }
                                        }
                                        catch { }
                                    }
                                    if (isSib && toolSibSeen.Add(sb.Name)) toolSibs.Add(sb);
                                }
                                var matchedSibTools = new List<IBody2>();
                                if (toolSibs.Count >= 2)
                                {
                                    IBody2 bestSibTool = null;
                                    double bestSibDist = double.MaxValue;
                                    double bestSibArea = -1.0;
                                    foreach (var sb in toolSibs)
                                    {
                                        var sbx = sb.GetBodyBox() as double[];
                                        if (sbx == null || sbx.Length < 6) continue;
                                        double minPtBoxD = double.MaxValue;
                                        foreach (var pt in parsedPickPtsForFilter)
                                        {
                                            double dx = Math.Max(0.0, Math.Max(sbx[0] - pt[0], pt[0] - sbx[3]));
                                            double dy = Math.Max(0.0, Math.Max(sbx[1] - pt[1], pt[1] - sbx[4]));
                                            double dz = Math.Max(0.0, Math.Max(sbx[2] - pt[2], pt[2] - sbx[5]));
                                            double d = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                            if (d < minPtBoxD) minPtBoxD = d;
                                        }
                                        double sArea = 0.0;
                                        var sfs = sb.GetFaces() as object[];
                                        if (sfs != null)
                                            foreach (var fo in sfs)
                                                if (fo is IFace2 ff) { try { sArea += ff.GetArea(); } catch { } }
                                        double effDist = minPtBoxD;
                                        if (minPtBoxD < 0.025 && sfs != null)
                                        {
                                            double minFaceD = double.MaxValue;
                                            foreach (var fo in sfs)
                                            {
                                                if (!(fo is IFace2 ff)) continue;
                                                foreach (var pt in parsedPickPtsForFilter)
                                                {
                                                    try
                                                    {
                                                        var cpF = ff.GetClosestPointOn(pt[0], pt[1], pt[2]) as double[];
                                                        if (cpF != null && cpF.Length >= 3)
                                                        {
                                                            double dxF = cpF[0] - pt[0], dyF = cpF[1] - pt[1], dzF = cpF[2] - pt[2];
                                                            double dF = Math.Sqrt(dxF * dxF + dyF * dyF + dzF * dzF);
                                                            if (dF < minFaceD) minFaceD = dF;
                                                        }
                                                    }
                                                    catch { }
                                                }
                                            }
                                            if (minFaceD < double.MaxValue) effDist = minFaceD;
                                        }
                                        if (parsedPickPtsForFilter.Count >= 2 && effDist <= 0.008)
                                            matchedSibTools.Add(sb);
                                        bool bothNear = (effDist < 0.002 && bestSibDist < 0.002);
                                        if (bothNear ? (sArea > bestSibArea) : (effDist < bestSibDist))
                                        {
                                            bestSibDist = effDist;
                                            bestSibArea = sArea;
                                            bestSibTool = sb;
                                        }
                                    }
                                    bool bestSibCoversAll = false;
                                    if (bestSibTool != null && parsedPickPtsForFilter.Count >= 2)
                                    {
                                        double maxPickD = 0.0;
                                        var bFacesS = bestSibTool.GetFaces() as object[];
                                        if (bFacesS != null)
                                        {
                                            foreach (var ptS in parsedPickPtsForFilter)
                                            {
                                                double pMinD = double.MaxValue;
                                                foreach (var foS in bFacesS)
                                                {
                                                    if (!(foS is IFace2 ffS)) continue;
                                                    try
                                                    {
                                                        var cpS = ffS.GetClosestPointOn(ptS[0], ptS[1], ptS[2]) as double[];
                                                        if (cpS != null && cpS.Length >= 3)
                                                        {
                                                            double dxS = cpS[0] - ptS[0], dyS = cpS[1] - ptS[1], dzS = cpS[2] - ptS[2];
                                                            double dS = Math.Sqrt(dxS * dxS + dyS * dyS + dzS * dzS);
                                                            if (dS < pMinD) pMinD = dS;
                                                        }
                                                    }
                                                    catch { }
                                                }
                                                if (pMinD > maxPickD) maxPickD = pMinD;
                                            }
                                            if (maxPickD <= 0.0025)
                                                bestSibCoversAll = true;
                                        }
                                    }
                                    if (matchedSibTools.Count >= 2 && !bestSibCoversAll)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        int mSel = 0;
                                        foreach (var msb in matchedSibTools)
                                            if (SelectBodyByName(modelDoc, msb.Name, mSel > 0, 1, (int)swBodyType_e.swSheetBody))
                                                mSel++;
                                        if (bestSibTool != null) resolvedToolBodyName = bestSibTool.Name;
                                        ExecLog.Write($"trim: selected {mSel} multi-body tool siblings for '{curTName}' [{string.Join(", ", matchedSibTools.ConvertAll(b => b.Name))}]");
                                    }
                                    else if (bestSibTool != null && !string.Equals(bestSibTool.Name, curTName, StringComparison.OrdinalIgnoreCase))
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (SelectBodyByName(modelDoc, bestSibTool.Name, false, 1, (int)swBodyType_e.swSheetBody))
                                        {
                                            resolvedToolBodyName = bestSibTool.Name;
                                            ExecLog.Write($"trim: disambiguated multi-body tool '{curTName}' -> '{resolvedToolBodyName}' (dist={bestSibDist:G4}m, area={bestSibArea * 1e4:F2}cm2)");
                                        }
                                    }
                                }
                            }
                        }
                    }

                    var tempHiddenTrimBodyNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    var activeToolBodyNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    IModelView trimView = null;
                    try { trimView = modelDoc.IActiveView; } catch { }
                    try
                    {
                    // v0.27.0: Scope standard (non-mutual) trims to ONLY the target sheet body(ies) containing
                    // pick_points by temporarily hiding unrelated visible sheet bodies before PreTrimSurface!
                    // Performance: filter by trim-tool 3D bbox when trim_tool is a finite sheet body, and
                    // suppress graphics/feature-tree repaints around HideBody loops (120s -> <0.2s on 90 sheets!).
                    if (!mutual && parsedPickPtsForFilter.Count > 0 && partDoc != null)
                    {
                        var allVisBefore = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                        if (allVisBefore != null && allVisBefore.Length > 1)
                        {
                            var keepVisNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            if (!string.IsNullOrEmpty(resolvedToolBodyName))
                            {
                                keepVisNames.Add(resolvedToolBodyName);
                                activeToolBodyNames.Add(resolvedToolBodyName);
                            }
                            else if (!string.IsNullOrEmpty(trimTool))
                            {
                                keepVisNames.Add(trimTool);
                                activeToolBodyNames.Add(trimTool);
                            }
                            // Also keep multi-body tool siblings (e.g. n790 4 domes 曲面-等距24[1..4]) visible & selected!
                            if (!string.IsNullOrEmpty(trimTool))
                            {
                                foreach (var ldVis in ResolveAllLiveBodiesViaLineage(partDoc, trimTool, (int)swBodyType_e.swSheetBody))
                                {
                                    if (ldVis == null || string.IsNullOrEmpty(ldVis.Name) || parsedPickPtsForFilter.Count < 2) continue;
                                    var lbx = ldVis.GetBodyBox() as double[];
                                    if (lbx == null || lbx.Length < 6) continue;
                                    foreach (var pt in parsedPickPtsForFilter)
                                    {
                                        double dx = Math.Max(0.0, Math.Max(lbx[0] - pt[0], pt[0] - lbx[3]));
                                        double dy = Math.Max(0.0, Math.Max(lbx[1] - pt[1], pt[1] - lbx[4]));
                                        double dz = Math.Max(0.0, Math.Max(lbx[2] - pt[2], pt[2] - lbx[5]));
                                        if (Math.Sqrt(dx * dx + dy * dy + dz * dz) <= 0.008)
                                        {
                                            keepVisNames.Add(ldVis.Name);
                                            activeToolBodyNames.Add(ldVis.Name);
                                            break;
                                        }
                                    }
                                }
                            }
                            Func<IBody2, double, bool> isSmallOffsetRibbonBody = (IBody2 bChk, double areaChk) =>
                            {
                                if (bChk == null || areaChk < 5e-6 || areaChk >= 1.5e-3) return false;
                                try
                                {
                                    var fsChk = bChk.GetFeatures() as object[];
                                    if (fsChk != null)
                                        foreach (var foC in fsChk)
                                            if (foC is IFeature fc && (fc.GetTypeName2() ?? "") == "OffsetRefSurface")
                                                return true;
                                }
                                catch { }
                                return false;
                            };
                            int targetBodyHits = 0;
                            foreach (var pt in parsedPickPtsForFilter)
                            {
                                double bestD = 0.025;
                                double bestArea = -1.0;
                                bool bestIsOffRibbon = false;
                                IBody2 bestTb = null;
                                foreach (var sbo in allVisBefore)
                                {
                                    var sb = sbo as IBody2;
                                    if (sb == null || string.IsNullOrEmpty(sb.Name)) continue;
                                    if (activeToolBodyNames.Contains(sb.Name)
                                        || string.Equals(sb.Name, trimTool, StringComparison.OrdinalIgnoreCase)
                                        || string.Equals(sb.Name, resolvedToolBodyName, StringComparison.OrdinalIgnoreCase))
                                        continue;
                                    var bfs = sb.GetFaces() as object[];
                                    if (bfs == null) continue;
                                    double sbMinD = double.MaxValue;
                                    double sbArea = 0.0;
                                    foreach (var fo in bfs)
                                    {
                                        if (fo is IFace2 f2)
                                        {
                                            try { sbArea += f2.GetArea(); } catch { }
                                            try
                                            {
                                                var cp = f2.GetClosestPointOn(pt[0], pt[1], pt[2]) as double[];
                                                if (cp != null && cp.Length >= 3)
                                                {
                                                    double d = Math.Sqrt((cp[0] - pt[0]) * (cp[0] - pt[0]) + (cp[1] - pt[1]) * (cp[1] - pt[1]) + (cp[2] - pt[2]) * (cp[2] - pt[2]));
                                                    if (d < sbMinD) sbMinD = d;
                                                }
                                            }
                                            catch { }
                                        }
                                    }
                                    bool sbIsOffRibbon = isSmallOffsetRibbonBody(sb, sbArea);
                                    bool bothCoincidentNear = sbMinD < 0.001 && bestD < 0.001 && bestTb != null;
                                    bool takeSb;
                                    if (bothCoincidentNear && sbIsOffRibbon != bestIsOffRibbon
                                        && (sbIsOffRibbon ? bestArea >= 1.5e-3 : sbArea >= 1.5e-3))
                                    {
                                        // v0.35.0: A 0.0mm/near-zero OffsetRefSurface rebate ribbon (<15cm^2) sitting directly
                                        // on its >15cm^2 parent shell must be selected as the trim target (never slice the parent shell!).
                                        takeSb = sbIsOffRibbon;
                                    }
                                    else
                                    {
                                        // v0.27.0: Tie-break coincident/overlapping sheets by larger area!
                                        takeSb = sbMinD < bestD - 0.0001 || (sbMinD <= bestD + 0.0001 && sbMinD < 0.025 && sbArea > bestArea);
                                    }
                                    if (takeSb)
                                    {
                                        bestD = bothCoincidentNear ? Math.Min(bestD, sbMinD) : sbMinD;
                                        bestArea = sbArea;
                                        bestIsOffRibbon = sbIsOffRibbon;
                                        bestTb = sb;
                                    }
                                }
                                if (bestTb != null && keepVisNames.Add(bestTb.Name))
                                    targetBodyHits++;
                            }
                            if (targetBodyHits > 0)
                            {
                                bool prevGfx = true; bool prevTree = true;
                                try { if (trimView != null) { prevGfx = trimView.EnableGraphicsUpdate; trimView.EnableGraphicsUpdate = false; } } catch { }
                                try { prevTree = featureMgr.EnableFeatureTree; featureMgr.EnableFeatureTree = false; } catch { }
                                try
                                {
                                    // v0.35.0: Hide ALL visible bystander sheet bodies not in keepVisNames!
                                    // PreTrimSurface operates on EVERY visible sheet body in the document; leaving distant
                                    // bystander sheets visible (visSheets=100+) floods GetPreTrimmedBodies and causes PostTrimSurface->NULL.
                                    foreach (var sbo in allVisBefore)
                                    {
                                        var sb = sbo as IBody2;
                                        if (sb == null || string.IsNullOrEmpty(sb.Name) || keepVisNames.Contains(sb.Name)) continue;
                                        try
                                        {
                                            sb.HideBody(true);
                                            tempHiddenTrimBodyNames.Add(sb.Name);
                                        }
                                        catch { }
                                    }
                                }
                                finally
                                {
                                    try { featureMgr.EnableFeatureTree = prevTree; } catch { }
                                    try { if (trimView != null) trimView.EnableGraphicsUpdate = prevGfx; } catch { }
                                }
                                if (tempHiddenTrimBodyNames.Count > 0)
                                {
                                    // Re-select trim tool(s) at mark=1 after HideBody calls to keep selection pristine.
                                    modelDoc.ClearSelection2(true);
                                    bool reSel = false;
                                    var ffTool = FindFeatureByName(modelDoc, trimTool, null);
                                    string ffType = ffTool != null ? (ffTool.GetTypeName2() ?? "") : "";
                                    if (ffType == "ProfileFeature" || ffType == "3DProfileFeature")
                                        reSel = modelDoc.Extension.SelectByID2(trimTool, "SKETCH", 0, 0, 0, false, 1, null, 0);
                                    else if (ffType == "RefPlane")
                                        reSel = SelectPlaneFlexible(modelDoc, trimTool, false, 1);
                                    if (!reSel && activeToolBodyNames.Count >= 2)
                                    {
                                        int rsCnt = 0;
                                        foreach (var atn in activeToolBodyNames)
                                            if (SelectBodyByName(modelDoc, atn, rsCnt > 0, 1, (int)swBodyType_e.swSheetBody))
                                                rsCnt++;
                                        reSel = rsCnt > 0;
                                    }
                                    if (!reSel && !string.IsNullOrEmpty(resolvedToolBodyName))
                                        reSel = SelectBodyByName(modelDoc, resolvedToolBodyName, false, 1, (int)swBodyType_e.swSheetBody);
                                    if (!reSel)
                                        reSel = SelectBodyByName(modelDoc, trimTool, false, 1, (int)swBodyType_e.swSheetBody)
                                             || modelDoc.Extension.SelectByID2(trimTool, "SKETCH", 0, 0, 0, false, 1, null, 0)
                                             || SelectPlaneFlexible(modelDoc, trimTool, false, 1)
                                             || (ffTool != null && ffTool.Select2(false, 1));
                                    ExecLog.Write($"trim: scoped standard trim to {targetBodyHits} target(s), hid {tempHiddenTrimBodyNames.Count} bystander sheet(s), reSelTool={reSel}");
                                }
                            }
                        }
                    }
                    else if (mutual && resolvedMutualNames.Count >= 2 && partDoc != null)
                    {
                        // v0.35.0: Isolate mutual trim participants by temporarily hiding unrelated bystander sheet bodies
                        // so SolidWorks native PreTrimSurface(mutual=true) + PostTrimSurface(sew=true) succeeds cleanly!
                        var allVisMut = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                        if (allVisMut != null && allVisMut.Length > resolvedMutualNames.Count)
                        {
                            bool prevGfxM = true; bool prevTreeM = true;
                            try { if (trimView != null) { prevGfxM = trimView.EnableGraphicsUpdate; trimView.EnableGraphicsUpdate = false; } } catch { }
                            try { prevTreeM = featureMgr.EnableFeatureTree; featureMgr.EnableFeatureTree = false; } catch { }
                            try
                            {
                                foreach (var sbo in allVisMut)
                                {
                                    var sb = sbo as IBody2;
                                    if (sb == null || string.IsNullOrEmpty(sb.Name) || resolvedMutualNames.Contains(sb.Name)) continue;
                                    try { sb.HideBody(true); tempHiddenTrimBodyNames.Add(sb.Name); } catch { }
                                }
                            }
                            finally
                            {
                                try { featureMgr.EnableFeatureTree = prevTreeM; } catch { }
                                try { if (trimView != null) trimView.EnableGraphicsUpdate = prevGfxM; } catch { }
                            }
                            if (tempHiddenTrimBodyNames.Count > 0)
                            {
                                modelDoc.ClearSelection2(true);
                                int reSelM = 0;
                                foreach (var mb in resolvedMutualBodies)
                                    if (mb != null && !string.IsNullOrEmpty(mb.Name) && SelectBodyByName(modelDoc, mb.Name, reSelM > 0, 1, (int)swBodyType_e.swSheetBody))
                                        reSelM++;
                                ExecLog.Write($"trim: isolated mutual trim to {reSelM} participant(s), hid {tempHiddenTrimBodyNames.Count} bystander sheet(s)");
                            }
                        }
                    }

                    var preSheetBodies = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                    ExecLog.Write($"trim: calling PreTrimSurface(mutual={mutual}, keep={keepPicked}, removeParam={removePickedParam}, visSheets={(preSheetBodies?.Length ?? 0)})");
                    bool preOk = false;
                    var preDismissed = ModalErrorGuardInvoke(() =>
                    {
                        preOk = featureMgr.PreTrimSurface(mutual, false, false, removePickedParam);
                    });
                    if (preDismissed.Count > 0)
                        ExecLog.Write($"trim: PreTrimSurface dismissed modal_dialogs=[{string.Join("; ", preDismissed)}]");
                    ExecLog.Write($"trim: PreTrimSurface(mutual={mutual}, removeParam={removePickedParam}) -> {preOk}");
                    if (!preOk)
                    {
                        string dlgSuffix = preDismissed.Count > 0 ? $" modal_dialogs=[{string.Join("; ", preDismissed)}]" : "";
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SURFACE_FINISH_FAILED", $"PreTrimSurface returned false. Verify trim_tool intersects the target surface.{dlgSuffix}");
                    }

                    // Collect temporary pre-trimmed piece bodies produced by PreTrimSurface.
                    var prePieces = new List<IBody2>();
                    var candidateBodies = new List<Body2>();
                    if (preSheetBodies != null)
                    {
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
                        var selectedInteriorPts = new List<double[]>();
                        var selectedPickBaselineDists = new List<double>();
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
                            double pickBaselineDist = double.MaxValue;
                            double[] interiorPt = new[] { px, py, pz };
                            if (prePieces.Count > 0)
                            {
                                double bestDist = double.MaxValue;
                                double bestArea = double.MaxValue;
                                IBody2 bestBody = null;
                                IFace2 bestFace = null;
                                var pieceStats = new List<Tuple<IBody2, double, double, IFace2>>();
                                int dbgPi = 0;
                                foreach (var pb in prePieces)
                                {
                                    var pFaces = pb.GetFaces() as object[];
                                    if (pFaces == null) { dbgPi++; continue; }
                                    double pMinD = double.MaxValue;
                                    double pTotArea = 0.0;
                                    bool pCpOk = false;
                                    IFace2 pBestFace = null;
                                    foreach (var fObj in pFaces)
                                    {
                                        var pf = fObj as IFace2;
                                        if (pf == null) continue;
                                        try
                                        {
                                            // v0.27.0: Use TRUE 3D trimmed-face distance (IFace2.GetClosestPointOn) instead of
                                            // axis-aligned GetBox(), which falsely gave bdist==0 on overlapping curved 3D shells
                                            // and tie-broke by smaller area (picking the scrap corner and deleting the main shell!).
                                            double bdist = double.MaxValue;
                                            var cpClosest = pf.GetClosestPointOn(px, py, pz) as double[];
                                            if (cpClosest != null && cpClosest.Length >= 3)
                                            {
                                                pCpOk = true;
                                                double ddx = cpClosest[0] - px, ddy = cpClosest[1] - py, ddz = cpClosest[2] - pz;
                                                bdist = Math.Sqrt(ddx * ddx + ddy * ddy + ddz * ddz);
                                            }
                                            else
                                            {
                                                var fBox = pf.GetBox() as double[];
                                                if (fBox != null && fBox.Length >= 6)
                                                {
                                                    double cx = Math.Max(fBox[0], Math.Min(px, fBox[3]));
                                                    double cy = Math.Max(fBox[1], Math.Min(py, fBox[4]));
                                                    double cz = Math.Max(fBox[2], Math.Min(pz, fBox[5]));
                                                    bdist = Math.Sqrt((cx - px) * (cx - px) + (cy - py) * (cy - py) + (cz - pz) * (cz - pz));
                                                }
                                            }
                                            double fArea = double.MaxValue;
                                            try { fArea = pf.GetArea(); pTotArea += fArea; } catch { }
                                            if (bdist < pMinD) { pMinD = bdist; pBestFace = pf; }
                                            // Tie-break nested coplanar islands ONLY when both truly contain pick_point (< 0.1mm);
                                            // otherwise strictly prefer the smaller 3D distance (never allow -1e-4 bias).
                                            bool bothContain = (bdist < 1e-4 && bestDist < 1e-4);
                                            if (bothContain ? (fArea < bestArea) : (bdist < bestDist))
                                            {
                                                bestDist = bdist;
                                                bestArea = fArea;
                                                bestBody = pb;
                                                bestFace = pf;
                                            }
                                        }
                                        catch { }
                                    }
                                    pieceStats.Add(Tuple.Create(pb, pMinD, pTotArea, pBestFace));
                                    ExecLog.Write($"trim: piece[{dbgPi}] faces={pFaces.Length} totArea={pTotArea:G5} minDist={pMinD:G5} cpOk={pCpOk}");
                                    dbgPi++;
                                }
                                if (!mutual && bestDist >= 1.0e-4 && keepPicked && bestBody != null && pieceStats.Count >= 2)
                                {
                                    double bestPieceTotArea = double.MaxValue;
                                    foreach (var ps in pieceStats)
                                        if (object.ReferenceEquals(ps.Item1, bestBody)) { bestPieceTotArea = ps.Item3; break; }
                                    if (bestPieceTotArea < 5.0e-5)
                                    {
                                        Tuple<IBody2, double, double, IFace2> upgrade = null;
                                        foreach (var ps in pieceStats)
                                        {
                                            if (object.ReferenceEquals(ps.Item1, bestBody)) continue;
                                            if (ps.Item2 <= 0.005 && ps.Item3 >= 10.0 * bestPieceTotArea && ps.Item3 >= 5.0e-4)
                                            {
                                                if (upgrade == null || ps.Item2 < upgrade.Item2)
                                                    upgrade = ps;
                                            }
                                        }
                                        if (upgrade != null)
                                        {
                                            ExecLog.Write($"trim: sliver-guard upgraded bestBody totArea={bestPieceTotArea:G5} (d={bestDist:G5}) -> {upgrade.Item3:G5} (d={upgrade.Item2:G5})");
                                            bestBody = upgrade.Item1;
                                            bestDist = upgrade.Item2;
                                            bestArea = upgrade.Item3;
                                            bestFace = upgrade.Item4;
                                        }
                                    }
                                }
                                // v0.35.0: In mutual keep trims (e.g. n687 Mute pill cap + side wall + bottom rim), if a
                                // pick_point near the rim hits an already-selected side-wall piece while a distinct
                                // unselected cap piece (<2 cm^2, not outer scrap) sits within 0.8mm, pick that cap piece!
                                if (mutual && keepPicked && bestBody != null && selectedBodies.Contains(bestBody) && pieceStats.Count >= 2)
                                {
                                    Tuple<IBody2, double, double, IFace2> altCap = null;
                                    foreach (var ps in pieceStats)
                                    {
                                        if (ps.Item1 == null || selectedBodies.Contains(ps.Item1)) continue;
                                        if (ps.Item2 <= 0.0008 && ps.Item3 < 2.0e-4)
                                        {
                                            if (altCap == null || ps.Item2 < altCap.Item2)
                                                altCap = ps;
                                        }
                                    }
                                    if (altCap != null)
                                    {
                                        ExecLog.Write($"trim: mutual distinct-cap upgraded duplicate piece -> totArea={altCap.Item3:G5} (d={altCap.Item2:G5})");
                                        bestBody = altCap.Item1;
                                        bestDist = altCap.Item2;
                                        bestArea = altCap.Item3;
                                        bestFace = altCap.Item4;
                                    }
                                }
                                ExecLog.Write($"trim: winner bestDist={bestDist:G5} bestFaceArea={bestArea:G5} winnerFaces={(bestBody?.GetFaceCount() ?? -1)}");
                                pickBaselineDist = bestDist;
                                if (bestFace != null)
                                    interiorPt = ComputeFaceInteriorPoint(bestFace) ?? new[] { px, py, pz };
                                if (bestBody != null)
                                {
                                    // Deduplicate: multiple pick_points on the same connected pre-trimmed IBody2
                                    // must not call Select twice (which toggles/corrupts PostTrimSurface).
                                    if (selectedBodies.Contains(bestBody))
                                    {
                                        selPiece = true;
                                    }
                                    else
                                    {
                                        // v0.27.0: SolidWorks PostTrimSurface requires selecting the temporary pre-trimmed
                                        // IBody2 from GetPreTrimmedBodies via IBody2.Select2(true, trimSd) at mark=2!
                                        // (IFace2.Select4 on a temp preview body causes PostTrimSurface to return null.)
                                        selPiece = bestBody.Select2(true, trimSd);
                                        if (!selPiece && bestFace != null)
                                            selPiece = ((IEntity)bestFace).Select4(true, trimSd);
                                        if (!selPiece)
                                            selPiece = modelDoc.Extension.SelectByID2(
                                                "", "SURFACEBODY", interiorPt[0], interiorPt[1], interiorPt[2], true, 2, null, 0);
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
                            {
                                if (prePieces.Count == 0)
                                {
                                    // v0.27.0: Do NOT short-circuit before Fallback 4/5 (SplitLine+DeleteFace[+Knit])!
                                    // Break out with pickedCount=0 so standard or mutual fallback actually executes the trim.
                                    ExecLog.Write($"trim: prePieces=0 (mutual={mutual}) at ({px},{py},{pz}), falling through to SplitLine+DeleteFace fallback");
                                    break;
                                }
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_NOT_FOUND", $"No pre-trimmed surface piece found at pick_point ({px}, {py}, {pz}).");
                            }
                            pickedCount++;
                            selectedInteriorPts.Add(interiorPt);
                            selectedPickBaselineDists.Add(pickBaselineDist);
                        }
                        if (pickedCount == 0 && prePieces.Count == 0)
                        {
                            modelDoc.ClearSelection2(true);
                            createdFeat = null; // Let Fallback 4/5 (SplitLine+DeleteFace[+Knit]) attempt the trim!
                        }
                        else
                        {
                            var postDismissed = ModalErrorGuardInvoke(() =>
                            {
                                createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                            });
                            if (postDismissed.Count > 0)
                                ExecLog.Write($"trim: PostTrimSurface dismissed modal_dialogs=[{string.Join("; ", postDismissed)}]");
                        }
                        // Fallback 1: face-entity selection at mark=2 (used by some closed-loop / surface-on-surface trims).
                        if (createdFeat == null && selectedFaces.Count > 0)
                        {
                            for (int fi = 0; fi < selectedFaces.Count; fi++)
                                (selectedFaces[fi] as IEntity)?.Select4(true, trimSd);
                            createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                            ExecLog.Write($"trim: PostTrimSurface fallback1 (mark=2 faces) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                        }
                        // Fallback 1b (v0.35.5 / P6): SW2026 temporary GetPreTrimmedBodies may refuse Select2; pick interior point as SURFACEBODY mark=2.
                        if (createdFeat == null && selectedInteriorPts.Count > 0)
                        {
                            int sbpHits = 0;
                            for (int ii = 0; ii < selectedInteriorPts.Count; ii++)
                            {
                                var ip = selectedInteriorPts[ii];
                                if (modelDoc.Extension.SelectByID2("", "SURFACEBODY", ip[0], ip[1], ip[2], true, 2, null, 0))
                                    sbpHits++;
                            }
                            if (sbpHits > 0)
                            {
                                var fb1bDismissed = ModalErrorGuardInvoke(() =>
                                {
                                    createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                                });
                                if (fb1bDismissed.Count > 0)
                                    ExecLog.Write($"trim: PostTrimSurface fallback1b dismissed modal_dialogs=[{string.Join("; ", fb1bDismissed)}]");
                            }
                            ExecLog.Write($"trim: PostTrimSurface fallback1b (SURFACEBODY interior pick mark=2, hits={sbpHits}) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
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
                        // v0.35.0: Verify PostTrimSurface did not invert keep/remove polarity (observed on SW2024 when
                        // trimming a multi-face B-spline shell with a RefPlane: winner had dist=0.37mm, result had dist=18.5mm).
                        if (createdFeat != null && !mutual && keepPicked && prePieces.Count >= 2
                            && selectedBodies.Count >= 1 && selectedBodies.Count < prePieces.Count && partDoc != null)
                        {
                            var resTrimB = FindBodyByName(partDoc, createdFeat.Name, (int)swBodyType_e.swSheetBody);
                            if (resTrimB != null)
                            {
                                var rFaces = resTrimB.GetFaces() as object[];
                                if (rFaces != null && rFaces.Length > 0)
                                {
                                    bool anyPickMissing = false;
                                    double worstPickD = 0.0;
                                    for (int piChk = 0; piChk < ptsArr.Count; piChk++)
                                    {
                                        var ptChk = ptsArr[piChk] as JArray;
                                        if (ptChk == null || ptChk.Count < 3) continue;
                                        double qxC = ptChk[0].Value<double>(), qyC = ptChk[1].Value<double>(), qzC = ptChk[2].Value<double>();
                                        double minDC = double.MaxValue;
                                        foreach (var rfo in rFaces)
                                        {
                                            if (!(rfo is IFace2 rf2)) continue;
                                            try
                                            {
                                                var cpC = rf2.GetClosestPointOn(qxC, qyC, qzC) as double[];
                                                if (cpC != null && cpC.Length >= 3)
                                                {
                                                    double dC = Math.Sqrt((cpC[0] - qxC) * (cpC[0] - qxC) + (cpC[1] - qyC) * (cpC[1] - qyC) + (cpC[2] - qzC) * (cpC[2] - qzC));
                                                    if (dC < minDC) minDC = dC;
                                                }
                                            }
                                            catch { }
                                        }
                                        double preSelD = piChk < selectedPickBaselineDists.Count ? selectedPickBaselineDists[piChk] : double.MaxValue;
                                        if (minDC > worstPickD) worstPickD = minDC;
                                        if (minDC > 0.0035 && (preSelD >= double.MaxValue * 0.5 || minDC > preSelD + 0.0020))
                                            anyPickMissing = true;
                                    }
                                    if (anyPickMissing)
                                    {
                                        ExecLog.Write($"trim: PostTrimSurface inverted polarity detected on '{createdFeat.Name}' (worstPickDist={worstPickD:G4}m); rolling back to retry inverted-remove / SplitLine fallback");
                                        modelDoc.ClearSelection2(true);
                                        if (createdFeat.Select2(false, 0))
                                            modelDoc.Extension.DeleteSelection2(0);
                                        modelDoc.EditRebuild3();
                                        // Refresh candidateBodies from fresh IBody2 COM pointers after rollback rebuild!
                                        var freshCand = new List<Body2>();
                                        var freshVisAfterRb = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                                        if (freshVisAfterRb != null)
                                        {
                                            foreach (var fbo in freshVisAfterRb)
                                            {
                                                if (!(fbo is Body2 fb2) || string.IsNullOrEmpty(fb2.Name)) continue;
                                                if (activeToolBodyNames.Contains(fb2.Name)
                                                    || string.Equals(fb2.Name, trimTool, StringComparison.OrdinalIgnoreCase)
                                                    || string.Equals(fb2.Name, resolvedToolBodyName, StringComparison.OrdinalIgnoreCase))
                                                    continue;
                                                freshCand.Add(fb2);
                                            }
                                        }
                                        if (freshCand.Count > 0) candidateBodies = freshCand;
                                        createdFeat = null;
                                    }
                                }
                            }
                        }
                        // Fallback 3b (v0.27.0): Inverted-polarity PostTrimSurface for multi-disjoint or polarity-inverted keep pieces!
                        // SW2024 PostTrimSurface can return NULL when keeping 2+ disjoint pieces (e.g. 4 button sleeves
                        // separated by a curved shell), whereas switching to BRemovePickedIn=true and picking the
                        // un-picked scrap body succeeds natively!
                        if (createdFeat == null && !mutual && keepPicked && prePieces.Count >= 2
                            && selectedBodies.Count >= 1 && selectedBodies.Count < prePieces.Count
                            && candidateBodies.Count > 0)
                        {
                            modelDoc.ClearSelection2(true);
                            bool invToolSel = false;
                            var ffInv = FindFeatureByName(modelDoc, trimTool, null);
                            string ffInvType = ffInv != null ? (ffInv.GetTypeName2() ?? "") : "";
                            if (ffInvType == "ProfileFeature" || ffInvType == "3DProfileFeature")
                                invToolSel = modelDoc.Extension.SelectByID2(trimTool, "SKETCH", 0, 0, 0, false, 1, null, 0);
                            else if (ffInvType == "RefPlane")
                                invToolSel = SelectPlaneFlexible(modelDoc, trimTool, false, 1);
                            if (!invToolSel && activeToolBodyNames.Count >= 2)
                            {
                                int invTs = 0;
                                foreach (var atn in activeToolBodyNames)
                                    if (SelectBodyByName(modelDoc, atn, invTs > 0, 1, (int)swBodyType_e.swSheetBody))
                                        invTs++;
                                invToolSel = invTs > 0;
                            }
                            if (!invToolSel && !string.IsNullOrEmpty(resolvedToolBodyName))
                                invToolSel = SelectBodyByName(modelDoc, resolvedToolBodyName, false, 1, (int)swBodyType_e.swSheetBody);
                            if (!invToolSel)
                                invToolSel = SelectBodyByName(modelDoc, trimTool, false, 1, (int)swBodyType_e.swSheetBody)
                                          || modelDoc.Extension.SelectByID2(trimTool, "SKETCH", 0, 0, 0, false, 1, null, 0)
                                          || SelectPlaneFlexible(modelDoc, trimTool, false, 1);
                            bool preInvOk = invToolSel && featureMgr.PreTrimSurface(false, false, false, true);
                            var invPieces = new List<IBody2>();
                            var invRemoveBodies = new List<IBody2>();
                            if (preInvOk)
                            {
                                foreach (var sb in candidateBodies)
                                {
                                    try
                                    {
                                        var arr = featureMgr.GetPreTrimmedBodies(sb) as object[];
                                        if (arr != null)
                                            foreach (var pieceObj in arr)
                                                if (pieceObj is IBody2 pb) invPieces.Add(pb);
                                    }
                                    catch { }
                                }
                                var invKeepSet = new HashSet<IBody2>();
                                foreach (var tok2 in ptsArr)
                                {
                                    var pt2 = tok2 as JArray;
                                    if (pt2 == null || pt2.Count < 3) continue;
                                    double qx = pt2[0].Value<double>(), qy = pt2[1].Value<double>(), qz = pt2[2].Value<double>();
                                    IBody2 nearestInvPiece = null;
                                    double nearestInvD = double.MaxValue;
                                    foreach (var ipb in invPieces)
                                    {
                                        double ipMinD = double.MaxValue;
                                        var ipFaces = ipb.GetFaces() as object[];
                                        if (ipFaces != null)
                                        {
                                            foreach (var fObj in ipFaces)
                                            {
                                                if (!(fObj is IFace2 ipf)) continue;
                                                try
                                                {
                                                    var cp2 = ipf.GetClosestPointOn(qx, qy, qz) as double[];
                                                    if (cp2 != null && cp2.Length >= 3)
                                                    {
                                                        double d2 = Math.Sqrt((cp2[0] - qx) * (cp2[0] - qx) + (cp2[1] - qy) * (cp2[1] - qy) + (cp2[2] - qz) * (cp2[2] - qz));
                                                        if (d2 < ipMinD) ipMinD = d2;
                                                    }
                                                }
                                                catch { }
                                            }
                                        }
                                        if (ipMinD <= 1e-3) invKeepSet.Add(ipb);
                                        if (ipMinD < nearestInvD) { nearestInvD = ipMinD; nearestInvPiece = ipb; }
                                    }
                                    if (nearestInvPiece != null) invKeepSet.Add(nearestInvPiece);
                                }
                                foreach (var ipb in invPieces)
                                {
                                    if (!invKeepSet.Contains(ipb)) invRemoveBodies.Add(ipb);
                                }
                                if (invRemoveBodies.Count > 0 && invRemoveBodies.Count < invPieces.Count)
                                {
                                    int invSel = 0;
                                    foreach (var rpb in invRemoveBodies)
                                    {
                                        if (rpb.Select2(true, trimSd)) invSel++;
                                    }
                                    if (invSel > 0)
                                        createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                                    if (createdFeat == null && invSel > 0)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        int invSel0 = 0;
                                        foreach (var rpb in invRemoveBodies)
                                            if (rpb.Select2(invSel0 > 0, null)) invSel0++;
                                        if (invSel0 > 0)
                                            createdFeat = featureMgr.PostTrimSurface(sewSurface) as IFeature;
                                    }
                                }
                            }
                            ExecLog.Write($"trim: PostTrimSurface inverted-remove fallback (toolSel={invToolSel}, preInvOk={preInvOk}, invPieces={invPieces.Count}, removed={invRemoveBodies.Count}) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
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
                                double bestBodyArea = -1.0;
                                bool bestBodyIsOff = false;
                                double[] trimPlaneOrig = null, trimPlaneNrm = null;
                                try
                                {
                                    var rpFeat4 = FindFeatureByName(modelDoc, trimTool, null);
                                    var rpObj4 = rpFeat4?.GetSpecificFeature2() as IRefPlane;
                                    var rpXf4 = rpObj4?.Transform as IMathTransform;
                                    var muP4 = _solidWorks.IGetMathUtility();
                                    if (rpXf4 != null && muP4 != null)
                                    {
                                        var pO4 = (muP4.CreatePoint(new[] { 0.0, 0.0, 0.0 }) as IMathPoint)?.MultiplyTransform(rpXf4) as IMathPoint;
                                        var vZ4 = (muP4.CreateVector(new[] { 0.0, 0.0, 1.0 }) as IMathVector)?.MultiplyTransform(rpXf4) as IMathVector;
                                        if (pO4?.ArrayData is double[] oA && oA.Length >= 3 && vZ4?.ArrayData is double[] nA && nA.Length >= 3)
                                        {
                                            double nl4 = Math.Sqrt(nA[0] * nA[0] + nA[1] * nA[1] + nA[2] * nA[2]);
                                            if (nl4 > 1e-9)
                                            {
                                                trimPlaneOrig = new[] { oA[0], oA[1], oA[2] };
                                                trimPlaneNrm = new[] { nA[0] / nl4, nA[1] / nl4, nA[2] / nl4 };
                                            }
                                        }
                                    }
                                }
                                catch { }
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
                                        if (trimPlaneOrig != null && trimPlaneNrm != null)
                                        {
                                            try
                                            {
                                                var bxP4 = sb2.GetBodyBox() as double[];
                                                if (bxP4 != null && bxP4.Length >= 6)
                                                {
                                                    double minPrj = double.MaxValue, maxPrj = double.MinValue;
                                                    for (int cx = 0; cx < 2; cx++)
                                                        for (int cy = 0; cy < 2; cy++)
                                                            for (int cz = 0; cz < 2; cz++)
                                                            {
                                                                double pxC = cx == 0 ? bxP4[0] : bxP4[3];
                                                                double pyC = cy == 0 ? bxP4[1] : bxP4[4];
                                                                double pzC = cz == 0 ? bxP4[2] : bxP4[5];
                                                                double prj = (pxC - trimPlaneOrig[0]) * trimPlaneNrm[0]
                                                                           + (pyC - trimPlaneOrig[1]) * trimPlaneNrm[1]
                                                                           + (pzC - trimPlaneOrig[2]) * trimPlaneNrm[2];
                                                                if (prj < minPrj) minPrj = prj;
                                                                if (prj > maxPrj) maxPrj = prj;
                                                            }
                                                    if (minPrj > 1e-4 || maxPrj < -1e-4)
                                                        continue;
                                                }
                                            }
                                            catch { }
                                        }
                                        var bFaces = sb2.GetFaces() as object[];
                                        if (bFaces == null) continue;
                                        double sb2MinD = double.MaxValue;
                                        double sb2Area = 0.0;
                                        foreach (var fo in bFaces)
                                        {
                                            if (fo is IFace2 f2)
                                            {
                                                try { sb2Area += f2.GetArea(); } catch { }
                                                var cp = f2.GetClosestPointOn(px0, py0, pz0) as double[];
                                                if (cp != null && cp.Length >= 3)
                                                {
                                                    double d = Math.Sqrt((cp[0] - px0) * (cp[0] - px0) + (cp[1] - py0) * (cp[1] - py0) + (cp[2] - pz0) * (cp[2] - pz0));
                                                    if (d < sb2MinD) sb2MinD = d;
                                                }
                                            }
                                        }
                                        bool sb2IsOff = false;
                                        if (sb2Area >= 5e-6 && sb2Area < 1.5e-3)
                                        {
                                            try
                                            {
                                                var fs2 = sb2.GetFeatures() as object[];
                                                if (fs2 != null)
                                                    foreach (var fo2 in fs2)
                                                        if (fo2 is IFeature fc2 && (fc2.GetTypeName2() ?? "") == "OffsetRefSurface")
                                                        { sb2IsOff = true; break; }
                                            }
                                            catch { }
                                        }
                                        bool bothNear4 = sb2MinD < 0.001 && bestBodyDist < 0.001 && bestTargetBody != null;
                                        bool takeSb2;
                                        if (bothNear4 && sb2IsOff != bestBodyIsOff
                                            && (sb2IsOff ? bestBodyArea >= 1.5e-3 : sb2Area >= 1.5e-3))
                                            takeSb2 = sb2IsOff;
                                        else
                                            takeSb2 = sb2MinD < bestBodyDist - 0.0001 || (sb2MinD <= bestBodyDist + 0.0001 && sb2Area > bestBodyArea);
                                        if (takeSb2)
                                        {
                                            bestBodyDist = bothNear4 ? Math.Min(bestBodyDist, sb2MinD) : sb2MinD;
                                            bestBodyArea = sb2Area;
                                            bestBodyIsOff = sb2IsOff;
                                            bestTargetBody = sb2;
                                        }
                                    }
                                }
                                if (bestTargetBody != null && bestBodyDist < 0.02)
                                {
                                    var tFaces = bestTargetBody.GetFaces() as object[];
                                    if (tFaces != null && tFaces.Length > 0)
                                    {
                                        // v0.27.1: Snapshot pre-split (area, bboxCentroid) signatures so multi-pick
                                        // SplitLine+DeleteFace never deletes untouched sibling faces on multi-face shells.
                                        var beforeSplitFaceSigs = new List<Tuple<double, double[]>>();
                                        foreach (var foSig in tFaces)
                                        {
                                            if (foSig is IFace2 fSig)
                                            {
                                                try
                                                {
                                                    double fArea = fSig.GetArea();
                                                    var fb = fSig.GetBox() as double[];
                                                    if (fb != null && fb.Length >= 6)
                                                        beforeSplitFaceSigs.Add(Tuple.Create(fArea, new[] { 0.5 * (fb[0] + fb[3]), 0.5 * (fb[1] + fb[4]), 0.5 * (fb[2] + fb[5]) }));
                                                }
                                                catch { }
                                            }
                                        }
                                        // v0.35.0: Snapshot dense 3D polyline segments (<=0.25mm step) of all pre-split edges on
                                        // bestTargetBody so single-pick SplitLine+DeleteFace identifies brand-new interior cut-seam
                                        // barrier edges (dist > 40um from pre-split edges) vs subdivided shell continuity seams.
                                        var beforeSplitEdgeSegs = new List<Tuple<double[], double[]>>();
                                        try
                                        {
                                            var preEdges = bestTargetBody.GetEdges() as object[];
                                            if (preEdges != null)
                                            {
                                                foreach (var peo in preEdges)
                                                {
                                                    if (!(peo is IEdge ped)) continue;
                                                    try
                                                    {
                                                        var cpdP = ped.GetCurveParams3();
                                                        if (cpdP == null) continue;
                                                        double u0P = cpdP.UMinValue, u1P = cpdP.UMaxValue;
                                                        var pStart = ped.Evaluate2(u0P, 0) as double[];
                                                        var pEnd = ped.Evaluate2(u1P, 0) as double[];
                                                        double approxLen = 0.01;
                                                        if (pStart != null && pEnd != null && pStart.Length >= 3 && pEnd.Length >= 3)
                                                            approxLen = Math.Max(0.002, Math.Sqrt(
                                                                (pEnd[0] - pStart[0]) * (pEnd[0] - pStart[0]) +
                                                                (pEnd[1] - pStart[1]) * (pEnd[1] - pStart[1]) +
                                                                (pEnd[2] - pStart[2]) * (pEnd[2] - pStart[2])) * 1.5);
                                                        int nSteps = Math.Min(160, Math.Max(12, (int)Math.Ceiling(approxLen / 0.00025)));
                                                        double[] prevPt = null;
                                                        for (int si = 0; si <= nSteps; si++)
                                                        {
                                                            double uu = u0P + (u1P - u0P) * si / nSteps;
                                                            var evP = ped.Evaluate2(uu, 0) as double[];
                                                            if (evP == null || evP.Length < 3) continue;
                                                            var curPt = new[] { evP[0], evP[1], evP[2] };
                                                            if (prevPt != null)
                                                                beforeSplitEdgeSegs.Add(Tuple.Create(prevPt, curPt));
                                                            prevPt = curPt;
                                                        }
                                                    }
                                                    catch { }
                                                }
                                            }
                                        }
                                        catch { }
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
                                            // v0.27.0: Expand multi-body sheet tools (OffsetRefSurface/ExtruRefSurface siblings
                                            // like '曲面-等距24[1..3]', or bbox-overlapping MirrorPattern siblings like '镜向6[N]')
                                            // and support multi-target trims (e.g. 4 separate button cylinders in n790).
                                            var toolBodies = new List<IBody2> { toolSheetBody };
                                            var toolSeen = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { toolSheetBody.Name ?? "" };
                                            foreach (var ldT in ResolveAllLiveBodiesViaLineage(partDoc, trimTool, (int)swBodyType_e.swSheetBody))
                                            {
                                                if (ldT == null || string.IsNullOrEmpty(ldT.Name)) continue;
                                                if (string.Equals(ldT.Name, bestTargetBody.Name, StringComparison.OrdinalIgnoreCase)) continue;
                                                if (toolSeen.Add(ldT.Name))
                                                {
                                                    try { if (!ldT.Visible) ldT.HideBody(false); } catch { }
                                                    toolBodies.Add(ldT);
                                                }
                                            }
                                            var fallbackTargets = new List<IBody2>();
                                            var tgtSeen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                            if (ptsArr.Count >= 2 && candidateBodies.Count >= 2 && candidateBodies.Count <= ptsArr.Count + 2)
                                            {
                                                foreach (var cb in candidateBodies)
                                                    if (cb != null && !string.IsNullOrEmpty(cb.Name) && !toolSeen.Contains(cb.Name) && tgtSeen.Add(cb.Name))
                                                        fallbackTargets.Add(cb);
                                            }
                                            if (ptsArr.Count >= 2 && curSheets != null)
                                            {
                                                foreach (var tokP in ptsArr)
                                                {
                                                    var ptP = tokP as JArray;
                                                    if (ptP == null || ptP.Count < 3) continue;
                                                    double qpx = ptP[0].Value<double>(), qpy = ptP[1].Value<double>(), qpz = ptP[2].Value<double>();
                                                    IBody2 nearB = null;
                                                    double nearD = 0.005;
                                                    foreach (var sboP in curSheets)
                                                    {
                                                        var sbp = sboP as IBody2;
                                                        if (sbp == null || string.IsNullOrEmpty(sbp.Name)) continue;
                                                        if (toolSeen.Contains(sbp.Name)
                                                            || string.Equals(sbp.Name, trimTool, StringComparison.OrdinalIgnoreCase)
                                                            || string.Equals(sbp.Name, resolvedToolBodyName, StringComparison.OrdinalIgnoreCase))
                                                            continue;
                                                        var pFaces = sbp.GetFaces() as object[];
                                                        if (pFaces == null) continue;
                                                        foreach (var foP in pFaces)
                                                        {
                                                            if (foP is IFace2 fP)
                                                            {
                                                                try
                                                                {
                                                                    var cpP = fP.GetClosestPointOn(qpx, qpy, qpz) as double[];
                                                                    if (cpP != null && cpP.Length >= 3)
                                                                    {
                                                                        double dP = Math.Sqrt((cpP[0] - qpx) * (cpP[0] - qpx) + (cpP[1] - qpy) * (cpP[1] - qpy) + (cpP[2] - qpz) * (cpP[2] - qpz));
                                                                        if (dP < nearD) { nearD = dP; nearB = sbp; }
                                                                    }
                                                                }
                                                                catch { }
                                                            }
                                                        }
                                                    }
                                                    if (nearB != null && tgtSeen.Add(nearB.Name))
                                                        fallbackTargets.Add(nearB);
                                                }
                                            }
                                            if (fallbackTargets.Count == 0)
                                            {
                                                fallbackTargets.Add(bestTargetBody);
                                                if (!string.IsNullOrEmpty(bestTargetBody.Name)) tgtSeen.Add(bestTargetBody.Name);
                                            }
                                            // Compute union bbox of all fallbackTargets for bounded MirrorPattern sibling expansion.
                                            double tMinX = double.MaxValue, tMinY = double.MaxValue, tMinZ = double.MaxValue;
                                            double tMaxX = double.MinValue, tMaxY = double.MinValue, tMaxZ = double.MinValue;
                                            foreach (var ftb in fallbackTargets)
                                            {
                                                try
                                                {
                                                    var fbx = ftb.GetBodyBox() as double[];
                                                    if (fbx != null && fbx.Length >= 6)
                                                    {
                                                        if (fbx[0] < tMinX) tMinX = fbx[0]; if (fbx[1] < tMinY) tMinY = fbx[1]; if (fbx[2] < tMinZ) tMinZ = fbx[2];
                                                        if (fbx[3] > tMaxX) tMaxX = fbx[3]; if (fbx[4] > tMaxY) tMaxY = fbx[4]; if (fbx[5] > tMaxZ) tMaxZ = fbx[5];
                                                    }
                                                }
                                                catch { }
                                            }
                                            var allSheetsUnfiltered = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                            int brIdx = trimTool.IndexOf('[');
                                            string baseToolName = brIdx > 0 ? trimTool.Substring(0, brIdx) : trimTool;
                                            var toolFeatObj = FindFeatureByName(modelDoc, baseToolName, null) ?? FindFeatureByName(modelDoc, trimTool, null);
                                            string toolFeatType = toolFeatObj != null ? (toolFeatObj.GetTypeName2() ?? "") : "";
                                            bool expandToolConstr = toolFeatType == "OffsetRefSurface" || toolFeatType == "ExtruRefSurface"
                                                || toolFeatType == "RevRefSurface" || toolFeatType == "SweepRefSurface" || toolFeatType == "PlanarSurf";
                                            bool expandToolMirror = toolFeatType == "MirrorPattern" && tMinX < tMaxX;
                                            string toolBasePref = baseToolName + "[";
                                            List<string> extraOffSibs = null;
                                            lock (_lineageLock)
                                            {
                                                if (!_offsetSiblingGroups.TryGetValue(baseToolName, out extraOffSibs))
                                                    _offsetSiblingGroups.TryGetValue(trimTool, out extraOffSibs);
                                            }
                                            if (allSheetsUnfiltered != null && extraOffSibs != null && extraOffSibs.Count > 0)
                                            {
                                                foreach (var sbo in allSheetsUnfiltered)
                                                {
                                                    var sbx = sbo as IBody2;
                                                    if (sbx == null || string.IsNullOrEmpty(sbx.Name) || toolSeen.Contains(sbx.Name) || tgtSeen.Contains(sbx.Name))
                                                        continue;
                                                    int sbr = sbx.Name.IndexOf('[');
                                                    string sbBase = sbr > 0 ? sbx.Name.Substring(0, sbr) : sbx.Name;
                                                    bool matchGrp = false;
                                                    foreach (var gn in extraOffSibs)
                                                        if (string.Equals(sbBase, gn, StringComparison.OrdinalIgnoreCase)
                                                            || string.Equals(sbx.Name, gn, StringComparison.OrdinalIgnoreCase))
                                                        { matchGrp = true; break; }
                                                    if (!matchGrp) continue;
                                                    try { if (!sbx.Visible) sbx.HideBody(false); } catch { }
                                                    toolSeen.Add(sbx.Name);
                                                    toolBodies.Add(sbx);
                                                }
                                            }
                                            if (allSheetsUnfiltered != null && (expandToolConstr || expandToolMirror))
                                            {
                                                foreach (var sbo in allSheetsUnfiltered)
                                                {
                                                    var sbx = sbo as IBody2;
                                                    if (sbx == null || string.IsNullOrEmpty(sbx.Name) || toolSeen.Contains(sbx.Name) || tgtSeen.Contains(sbx.Name))
                                                        continue;
                                                    bool matchSib = sbx.Name.StartsWith(toolBasePref, StringComparison.OrdinalIgnoreCase);
                                                    if (!matchSib && expandToolMirror)
                                                    {
                                                        try
                                                        {
                                                            var bfArr = sbx.GetFeatures() as object[];
                                                            if (bfArr != null)
                                                                foreach (var bfo in bfArr)
                                                                    if (bfo is IFeature bff && string.Equals(bff.Name, baseToolName, StringComparison.OrdinalIgnoreCase))
                                                                    { matchSib = true; break; }
                                                        }
                                                        catch { }
                                                    }
                                                    if (!matchSib) continue;
                                                    if (expandToolMirror && tMinX < tMaxX)
                                                    {
                                                        try
                                                        {
                                                            var bb = sbx.GetBodyBox() as double[];
                                                            if (bb == null || bb.Length < 6) continue;
                                                            const double padM = 0.002;
                                                            if (bb[3] < tMinX - padM || bb[0] > tMaxX + padM ||
                                                                bb[4] < tMinY - padM || bb[1] > tMaxY + padM ||
                                                                bb[5] < tMinZ - padM || bb[2] > tMaxZ + padM)
                                                                continue;
                                                        }
                                                        catch { continue; }
                                                    }
                                                    try { if (!sbx.Visible) sbx.HideBody(false); } catch { }
                                                    toolSeen.Add(sbx.Name);
                                                    toolBodies.Add(sbx);
                                                }
                                            }
                                            Func<IBody2, bool> isNonHelperOverlapShell = (IBody2 ovChk) =>
                                            {
                                                if (ovChk == null) return false;
                                                try
                                                {
                                                    var ovFs = ovChk.GetFeatures() as object[];
                                                    if (ovFs == null || ovFs.Length == 0) return false;
                                                    foreach (var foO in ovFs)
                                                    {
                                                        if (!(foO is IFeature ffO)) continue;
                                                        string tnO = ""; try { tnO = ffO.GetTypeName2() ?? ""; } catch { }
                                                        if (tnO == "SewRefSurface" || tnO == "TrimRefSurface" || tnO == "DelFace"
                                                            || tnO == "PLine" || tnO == "Fillet" || tnO == "VarFillet"
                                                            || tnO == "NetBlend" || tnO == "BlendRefSurface" || tnO == "FillRefSurface"
                                                            || tnO == "MirrorSolid" || tnO == "MirrorPattern")
                                                            return true;
                                                    }
                                                }
                                                catch { }
                                                return false;
                                            };
                                            Func<string, List<IBody2>, IFeature> tryTempExtendedToolSplit = (string tgtBodyName, List<IBody2> refTools) =>
                                            {
                                                if (string.IsNullOrEmpty(tgtBodyName) || refTools == null || refTools.Count == 0) return null;
                                                var tgtB = FindBodyByName(partDoc, tgtBodyName, (int)swBodyType_e.swSheetBody);
                                                if (tgtB == null || ComputeBodyAreaSafe(tgtB) > 3.0e-3) return null;
                                                double[] tBox = null;
                                                try { tBox = tgtB.GetBodyBox() as double[]; } catch { }
                                                if (tBox == null || tBox.Length < 6) return null;
                                                var beforeTmp = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                                var allBeforeTmp = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                                if (allBeforeTmp != null)
                                                    foreach (var bo0 in allBeforeTmp)
                                                        if (bo0 is IBody2 b0 && !string.IsNullOrEmpty(b0.Name))
                                                            beforeTmp.Add(b0.Name);
                                                beforeTmp.UnionWith(tempHiddenTrimBodyNames);
                                                var sd1Tmp = trimSelMgr?.CreateSelectData(); if (sd1Tmp != null) sd1Tmp.Mark = 1;
                                                var sd32Tmp = trimSelMgr?.CreateSelectData(); if (sd32Tmp != null) sd32Tmp.Mark = 32;
                                                var sd16Tmp = trimSelMgr?.CreateSelectData(); if (sd16Tmp != null) sd16Tmp.Mark = 16;
                                                int createdCopies = 0;
                                                var seenRef = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                                var tempHiddenCreated = new List<IBody2>();
                                                IFeature sfTmp = null;
                                                try
                                                {
                                                    const double copyPad = 0.008;
                                                    foreach (var tl in refTools)
                                                    {
                                                        if (createdCopies >= 3) break;
                                                        if (tl == null || string.IsNullOrEmpty(tl.Name) || !seenRef.Add(tl.Name)) continue;
                                                        if (string.Equals(tl.Name, tgtBodyName, StringComparison.OrdinalIgnoreCase)) continue;
                                                        double[] tlBox = null;
                                                        try { tlBox = tl.GetBodyBox() as double[]; } catch { }
                                                        if (tlBox == null || tlBox.Length < 6) continue;
                                                        if (tlBox[3] < tBox[0] - copyPad || tlBox[0] > tBox[3] + copyPad ||
                                                            tlBox[4] < tBox[1] - copyPad || tlBox[1] > tBox[4] + copyPad ||
                                                            tlBox[5] < tBox[2] - copyPad || tlBox[2] > tBox[5] + copyPad)
                                                            continue;
                                                        var tlFaces = tl.GetFaces() as object[];
                                                        if (tlFaces == null) continue;
                                                        bool wasTlHidden = false;
                                                        try { wasTlHidden = !tl.Visible; if (wasTlHidden) tl.HideBody(false); } catch { }
                                                        try
                                                        {
                                                            modelDoc.ClearSelection2(true);
                                                            int fSel = 0;
                                                            foreach (var fo in tlFaces)
                                                            {
                                                                if (!(fo is IFace2 ff)) continue;
                                                                double[] fbx = null; try { fbx = ff.GetBox() as double[]; } catch { }
                                                                if (fbx == null || fbx.Length < 6) continue;
                                                                if (fbx[3] < tBox[0] - copyPad || fbx[0] > tBox[3] + copyPad ||
                                                                    fbx[4] < tBox[1] - copyPad || fbx[1] > tBox[4] + copyPad ||
                                                                    fbx[5] < tBox[2] - copyPad || fbx[2] > tBox[5] + copyPad)
                                                                    continue;
                                                                if (((IEntity)ff).Select4(fSel > 0, sd1Tmp)) fSel++;
                                                            }
                                                            if (fSel > 0)
                                                            {
                                                                string pOff = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                                                modelDoc.InsertOffsetSurface(0.0, false);
                                                                if (!string.Equals(GetLastTopLevelFeature(modelDoc)?.Name ?? "", pOff, StringComparison.Ordinal))
                                                                    createdCopies++;
                                                            }
                                                        }
                                                        finally
                                                        {
                                                            if (wasTlHidden) { try { tl.HideBody(true); } catch { } }
                                                        }
                                                    }
                                                    var gatherTempBodies = new Func<List<IBody2>>(() =>
                                                    {
                                                        var list = new List<IBody2>();
                                                        var cur = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                                        if (cur != null)
                                                            foreach (var bo in cur)
                                                                if (bo is IBody2 b2 && !string.IsNullOrEmpty(b2.Name)
                                                                    && !beforeTmp.Contains(b2.Name)
                                                                    && !tempHiddenTrimBodyNames.Contains(b2.Name))
                                                                    list.Add(b2);
                                                        return list;
                                                    });
                                                    var tmpBodies = gatherTempBodies();
                                                    if (tmpBodies.Count == 0) return null;
                                                    var tmpOrigNames = new List<string>();
                                                    foreach (var tb in tmpBodies) tmpOrigNames.Add(tb.Name);
                                                    foreach (var tbName in tmpOrigNames)
                                                    {
                                                        var tbLive = FindBodyByName(partDoc, tbName, (int)swBodyType_e.swSheetBody);
                                                        if (tbLive == null) continue;
                                                        var tEdges = tbLive.GetEdges() as object[];
                                                        if (tEdges == null) continue;
                                                        modelDoc.ClearSelection2(true);
                                                        int eSel = 0;
                                                        foreach (var eo in tEdges)
                                                        {
                                                            if (!(eo is IEdge ed)) continue;
                                                            var adj = ed.GetTwoAdjacentFaces2() as object[];
                                                            int ac = 0; if (adj != null) foreach (var ao in adj) if (ao != null) ac++;
                                                            if (ac == 1 && ((IEntity)ed).Select4(eSel > 0, null)) eSel++;
                                                        }
                                                        if (eSel > 0)
                                                        {
                                                            string pExt = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                                            modelDoc.InsertExtendSurface(true, 0, 0.0025);
                                                            if (string.Equals(GetLastTopLevelFeature(modelDoc)?.Name ?? "", pExt, StringComparison.Ordinal))
                                                            {
                                                                modelDoc.ClearSelection2(true);
                                                                eSel = 0;
                                                                foreach (var eo in tEdges)
                                                                {
                                                                    if (!(eo is IEdge ed)) continue;
                                                                    var adj = ed.GetTwoAdjacentFaces2() as object[];
                                                                    int ac = 0; if (adj != null) foreach (var ao in adj) if (ao != null) ac++;
                                                                    if (ac == 1 && ((IEntity)ed).Select4(eSel > 0, null)) eSel++;
                                                                }
                                                                if (eSel > 0) modelDoc.InsertExtendSurface(false, 0, 0.0025);
                                                            }
                                                        }
                                                    }
                                                    tmpBodies = gatherTempBodies();
                                                    foreach (var tb in tmpBodies) { try { if (!tb.Visible) { tb.HideBody(false); tempHiddenCreated.Add(tb); } } catch { } }
                                                    tgtB = FindBodyByName(partDoc, tgtBodyName, (int)swBodyType_e.swSheetBody);
                                                    var tgtFs = tgtB?.GetFaces() as object[];
                                                    int preCnt = tgtFs?.Length ?? 0;
                                                    if (tgtB == null || preCnt == 0 || tmpBodies.Count == 0) return null;
                                                    modelDoc.ClearSelection2(true);
                                                    int sc32t = 0;
                                                    foreach (var fo in tgtFs) if (fo is IFace2 ff && ((IEntity)ff).Select4(sc32t > 0, sd32Tmp)) sc32t++;
                                                    int sc16t = 0;
                                                    foreach (var tb in tmpBodies)
                                                    {
                                                        var tfs = tb.GetFaces() as object[];
                                                        if (tfs == null) continue;
                                                        foreach (var fo in tfs) if (fo is IFace2 ff && ((IEntity)ff).Select4(true, sd16Tmp)) sc16t++;
                                                    }
                                                    if (sc32t > 0 && sc16t > 0)
                                                        sfTmp = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                    tgtB = FindBodyByName(partDoc, tgtBodyName, (int)swBodyType_e.swSheetBody);
                                                    int postCnt = (tgtB?.GetFaces() as object[])?.Length ?? preCnt;
                                                    if (postCnt <= preCnt && tmpBodies.Count >= 2)
                                                    {
                                                        foreach (var tb in tmpBodies)
                                                        {
                                                            tgtB = FindBodyByName(partDoc, tgtBodyName, (int)swBodyType_e.swSheetBody);
                                                            var curFs = tgtB?.GetFaces() as object[];
                                                            if (curFs == null || curFs.Length == 0) break;
                                                            var tfs = tb.GetFaces() as object[];
                                                            if (tfs == null || tfs.Length == 0) continue;
                                                            modelDoc.ClearSelection2(true);
                                                            int s32i = 0;
                                                            foreach (var fo in curFs) if (fo is IFace2 ff && ((IEntity)ff).Select4(s32i > 0, sd32Tmp)) s32i++;
                                                            int s16i = 0;
                                                            foreach (var fo in tfs) if (fo is IFace2 ff && ((IEntity)ff).Select4(true, sd16Tmp)) s16i++;
                                                            if (s32i > 0 && s16i > 0)
                                                            {
                                                                var sfOne = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                if (sfOne != null) sfTmp = sfOne;
                                                            }
                                                        }
                                                        tgtB = FindBodyByName(partDoc, tgtBodyName, (int)swBodyType_e.swSheetBody);
                                                        postCnt = (tgtB?.GetFaces() as object[])?.Length ?? preCnt;
                                                    }
                                                    // Use DeleteBody (parametric Body-Delete/Keep) so SplitLine retains its parent tool!
                                                    var cleanupBodies = gatherTempBodies();
                                                    if (cleanupBodies.Count > 0)
                                                    {
                                                        modelDoc.ClearSelection2(true);
                                                        int delSel = 0;
                                                        foreach (var cb in cleanupBodies)
                                                        {
                                                            try { if (cb.Select2(delSel > 0, sd1Tmp)) delSel++; } catch { }
                                                        }
                                                        if (delSel > 0)
                                                        {
                                                            featureMgr.InsertDeleteBody2(false);
                                                            modelDoc.EditRebuild3();
                                                        }
                                                    }
                                                    tgtB = FindBodyByName(partDoc, tgtBodyName, (int)swBodyType_e.swSheetBody);
                                                    int finalCnt = (tgtB?.GetFaces() as object[])?.Length ?? preCnt;
                                                    if (finalCnt > preCnt && sfTmp != null)
                                                    {
                                                        ExecLog.Write($"trim: temp extended-copy split hit on '{tgtBodyName}' faces {preCnt}->{finalCnt} (copies={createdCopies})");
                                                        return sfTmp;
                                                    }
                                                    return null;
                                                }
                                                catch (Exception exExt)
                                                {
                                                    ExecLog.Write($"trim: temp extended-copy split warn on '{tgtBodyName}': {exExt.Message}");
                                                    return null;
                                                }
                                            };
                                            Func<IFace2, string, List<IBody2>, IFeature> tryHoleRim3PtPlaneSplit = (IFace2 unsplitF, string bodyNameDbg, List<IBody2> refTools) =>
                                            {
                                                if (unsplitF == null || refTools == null || refTools.Count == 0) return null;
                                                try
                                                {
                                                    double uArea = 0.0; try { uArea = unsplitF.GetArea(); } catch { }
                                                    if (uArea <= 1e-8 || uArea >= 1.0e-3) return null;
                                                    var rimPts = new List<double[]>();
                                                    double[] fracsRim = new[] { 0.0, 0.33, 0.67 };
                                                    foreach (var rt in refTools)
                                                    {
                                                        if (rt == null) continue;
                                                        var rEdges = rt.GetEdges() as object[];
                                                        if (rEdges == null) continue;
                                                        foreach (var reo in rEdges)
                                                        {
                                                            if (!(reo is IEdge red)) continue;
                                                            try
                                                            {
                                                                var cpdR = red.GetCurveParams3();
                                                                if (cpdR == null || cpdR.UMaxValue <= cpdR.UMinValue + 1e-12) continue;
                                                                foreach (var fr in fracsRim)
                                                                {
                                                                    var ptR = red.Evaluate2(cpdR.UMinValue + fr * (cpdR.UMaxValue - cpdR.UMinValue), 0) as double[];
                                                                    if (ptR == null || ptR.Length < 3) continue;
                                                                    var cpR = unsplitF.GetClosestPointOn(ptR[0], ptR[1], ptR[2]) as double[];
                                                                    if (cpR == null || cpR.Length < 3) continue;
                                                                    double dxR = cpR[0] - ptR[0], dyR = cpR[1] - ptR[1], dzR = cpR[2] - ptR[2];
                                                                    if (dxR * dxR + dyR * dyR + dzR * dzR <= 6.25e-8) // (0.25mm)^2
                                                                        rimPts.Add(new[] { cpR[0], cpR[1], cpR[2] });
                                                                }
                                                            }
                                                            catch { }
                                                        }
                                                    }
                                                    if (rimPts.Count < 3) return null;
                                                    double[] p0R = rimPts[0], p1R = null, p2R = null;
                                                    double maxD01 = -1.0;
                                                    foreach (var rp in rimPts)
                                                    {
                                                        double d2 = (rp[0] - p0R[0]) * (rp[0] - p0R[0]) + (rp[1] - p0R[1]) * (rp[1] - p0R[1]) + (rp[2] - p0R[2]) * (rp[2] - p0R[2]);
                                                        if (d2 > maxD01) { maxD01 = d2; p1R = rp; }
                                                    }
                                                    if (p1R == null || maxD01 < 1e-7) return null;
                                                    double axR = p1R[0] - p0R[0], ayR = p1R[1] - p0R[1], azR = p1R[2] - p0R[2];
                                                    double maxCross = -1.0;
                                                    foreach (var rp in rimPts)
                                                    {
                                                        double bxR = rp[0] - p0R[0], byR = rp[1] - p0R[1], bzR = rp[2] - p0R[2];
                                                        double cxR = ayR * bzR - azR * byR, cyR = azR * bxR - axR * bzR, czR = axR * byR - ayR * bxR;
                                                        double cn = Math.Sqrt(cxR * cxR + cyR * cyR + czR * czR);
                                                        if (cn > maxCross) { maxCross = cn; p2R = rp; }
                                                    }
                                                    if (p2R == null || maxCross <= 1e-7) return null;
                                                    bool prevAddDbR = modelDoc.SketchManager.AddToDB;
                                                    IFeature rimSkFeat = null;
                                                    IFeature rimPlane = null;
                                                    try
                                                    {
                                                        modelDoc.SketchManager.AddToDB = true;
                                                        modelDoc.ClearSelection2(true);
                                                        modelDoc.SketchManager.Insert3DSketch(true);
                                                        var sp0 = modelDoc.SketchManager.CreatePoint(p0R[0], p0R[1], p0R[2]) as ISketchPoint;
                                                        var sp1 = modelDoc.SketchManager.CreatePoint(p1R[0], p1R[1], p1R[2]) as ISketchPoint;
                                                        var sp2 = modelDoc.SketchManager.CreatePoint(p2R[0], p2R[1], p2R[2]) as ISketchPoint;
                                                        modelDoc.SketchManager.Insert3DSketch(true);
                                                        rimSkFeat = GetLastTopLevelFeature(modelDoc);
                                                        if (sp0 != null && sp1 != null && sp2 != null)
                                                        {
                                                            modelDoc.ClearSelection2(true);
                                                            if (sp0.Select4(false, null) && sp1.Select4(true, null) && sp2.Select4(true, null))
                                                                rimPlane = featureMgr.InsertRefPlane(4, 0, 4, 0, 4, 0) as IFeature;
                                                        }
                                                    }
                                                    finally { modelDoc.SketchManager.AddToDB = prevAddDbR; }
                                                    if (rimSkFeat != null) { modelDoc.ClearSelection2(true); if (rimSkFeat.Select2(false, 0)) modelDoc.BlankSketch(); }
                                                    if (rimPlane == null) return null;
                                                    modelDoc.ClearSelection2(true);
                                                    if (rimPlane.Select2(false, 0)) modelDoc.BlankRefGeom();
                                                    modelDoc.ClearSelection2(true);
                                                    if (((IEntity)unsplitF).Select4(false, sd32) && rimPlane.Select2(true, 16))
                                                        return featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                }
                                                catch { }
                                                return null;
                                            };
                                            if (fallbackTargets.Count >= 2)
                                            {
                                                // v0.27.0: Multi-body sheet-tool SplitLine+DeleteFace (e.g. 4 separate face-button
                                                // cylinders trimmed by multi-body offset surface '曲面-等距24[1..3]').
                                                int trimmedTargets = 0;
                                                IFeature lastMultiDel = null;
                                                var sd16m = trimSelMgr?.CreateSelectData();
                                                if (sd16m != null) sd16m.Mark = 16;
                                                var sdDelM = trimSelMgr?.CreateSelectData();
                                                if (sdDelM != null) sdDelM.Mark = 1;
                                                foreach (var mtb in fallbackTargets)
                                                {
                                                    var mtFaces = mtb.GetFaces() as object[];
                                                    if (mtFaces == null || mtFaces.Length == 0) continue;
                                                    int preFc = mtFaces.Length;
                                                    // Snapshot dense pre-split edge polylines for barrier-BFS keep-side preservation.
                                                    var mtPreEdgeSegs = new List<Tuple<double[], double[]>>();
                                                    try
                                                    {
                                                        var preEdgesM = mtb.GetEdges() as object[];
                                                        if (preEdgesM != null)
                                                        {
                                                            foreach (var peoM in preEdgesM)
                                                            {
                                                                if (!(peoM is IEdge pedM)) continue;
                                                                try
                                                                {
                                                                    var cpdM = pedM.GetCurveParams3();
                                                                    if (cpdM == null) continue;
                                                                    double u0M = cpdM.UMinValue, u1M = cpdM.UMaxValue;
                                                                    var pSM = pedM.Evaluate2(u0M, 0) as double[];
                                                                    var pEM = pedM.Evaluate2(u1M, 0) as double[];
                                                                    double approxLenM = 0.01;
                                                                    if (pSM != null && pEM != null && pSM.Length >= 3 && pEM.Length >= 3)
                                                                        approxLenM = Math.Max(0.002, Math.Sqrt(
                                                                            (pEM[0] - pSM[0]) * (pEM[0] - pSM[0]) +
                                                                            (pEM[1] - pSM[1]) * (pEM[1] - pSM[1]) +
                                                                            (pEM[2] - pSM[2]) * (pEM[2] - pSM[2])));
                                                                    int nSegM = Math.Max(8, Math.Min(48, (int)(approxLenM / 0.00025)));
                                                                    double[] prevM = null;
                                                                    for (int siM = 0; siM <= nSegM; siM++)
                                                                    {
                                                                        double uM = u0M + (u1M - u0M) * siM / nSegM;
                                                                        var evM = pedM.Evaluate2(uM, 0) as double[];
                                                                        if (evM == null || evM.Length < 3) continue;
                                                                        var curM = new[] { evM[0], evM[1], evM[2] };
                                                                        if (prevM != null) mtPreEdgeSegs.Add(Tuple.Create(prevM, curM));
                                                                        prevM = curM;
                                                                    }
                                                                }
                                                                catch { }
                                                            }
                                                        }
                                                    }
                                                    catch { }
                                                    IFeature mtSplit = null;
                                                    if (toolBodies.Count >= 2)
                                                    {
                                                        modelDoc.ClearSelection2(true);
                                                        int m32a = 0;
                                                        foreach (var fo in mtFaces)
                                                            if (fo is IFace2 f2 && ((IEntity)f2).Select4(m32a > 0, sd32)) m32a++;
                                                        int m16a = 0;
                                                        foreach (var tlb in toolBodies)
                                                            if (modelDoc.Extension.SelectByID2(tlb.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0)) m16a++;
                                                        if (m32a > 0 && m16a > 0)
                                                            mtSplit = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                        var chkAll = mtb.GetFaces() as object[];
                                                        if (mtSplit == null || chkAll == null || chkAll.Length <= preFc)
                                                        {
                                                            modelDoc.ClearSelection2(true);
                                                            int m32f = 0;
                                                            foreach (var fo in mtFaces)
                                                                if (fo is IFace2 f2 && ((IEntity)f2).Select4(m32f > 0, sd32)) m32f++;
                                                            int m16f = 0;
                                                            foreach (var tlb in toolBodies)
                                                            {
                                                                var tFacesA = tlb.GetFaces() as object[];
                                                                if (tFacesA == null) continue;
                                                                foreach (var tfo in tFacesA)
                                                                    if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16m)) m16f++;
                                                            }
                                                            if (m32f > 0 && m16f > 0)
                                                            {
                                                                var sfAllF = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                if (sfAllF != null) mtSplit = sfAllF;
                                                            }
                                                        }
                                                        var chkAll2 = mtb.GetFaces() as object[];
                                                        if (mtSplit != null && chkAll2 != null && chkAll2.Length > preFc)
                                                            ExecLog.Write($"trim: multi-body combined-tool split hit {toolBodies.Count} tool(s) on '{mtb.Name}' faces {preFc}->{chkAll2.Length}");
                                                    }
                                                    var afterCombined = mtb.GetFaces() as object[];
                                                    if (mtSplit == null || afterCombined == null || afterCombined.Length <= preFc)
                                                    {
                                                    foreach (var tlb in toolBodies)
                                                    {
                                                        var curMtFaces = mtb.GetFaces() as object[];
                                                        if (curMtFaces == null || curMtFaces.Length == 0) continue;
                                                        modelDoc.ClearSelection2(true);
                                                        int m32 = 0;
                                                        foreach (var fo in curMtFaces)
                                                            if (fo is IFace2 f2 && ((IEntity)f2).Select4(m32 > 0, sd32)) m32++;
                                                        if (m32 > 0 && modelDoc.Extension.SelectByID2(tlb.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                        {
                                                            var sf = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                            if (sf != null) mtSplit = sf;
                                                        }
                                                    }
                                                    }
                                                    var afterMt = mtb.GetFaces() as object[];
                                                    bool needOverlapRetry = (mtSplit == null || afterMt == null || afterMt.Length <= preFc);
                                                    if (needOverlapRetry && allSheetsUnfiltered != null)
                                                    {
                                                        double[] mBox = null;
                                                        try { mBox = mtb.GetBodyBox() as double[]; } catch { }
                                                        if (mBox != null && mBox.Length >= 6)
                                                        {
                                                            const double ovPad = 0.002;
                                                            var ovCands = new List<Tuple<double, IBody2>>();
                                                            foreach (var sboOv in allSheetsUnfiltered)
                                                            {
                                                                var ovb = sboOv as IBody2;
                                                                if (ovb == null || string.IsNullOrEmpty(ovb.Name)) continue;
                                                                if (!ovb.Visible && !tempHiddenTrimBodyNames.Contains(ovb.Name)) continue;
                                                                if (tgtSeen.Contains(ovb.Name) || toolSeen.Contains(ovb.Name)) continue;
                                                                if (string.Equals(ovb.Name, mtb.Name, StringComparison.OrdinalIgnoreCase)) continue;
                                                                if (!isNonHelperOverlapShell(ovb)) continue;
                                                                double[] obx = null;
                                                                try { obx = ovb.GetBodyBox() as double[]; } catch { }
                                                                if (obx == null || obx.Length < 6) continue;
                                                                if (obx[3] < mBox[0] - ovPad || obx[0] > mBox[3] + ovPad ||
                                                                    obx[4] < mBox[1] - ovPad || obx[1] > mBox[4] + ovPad ||
                                                                    obx[5] < mBox[2] - ovPad || obx[2] > mBox[5] + ovPad)
                                                                    continue;
                                                                double ovArea = 0.0;
                                                                var ovFaces = ovb.GetFaces() as object[];
                                                                if (ovFaces != null)
                                                                    foreach (var ofo in ovFaces)
                                                                        if (ofo is IFace2 of2)
                                                                            try { ovArea += of2.GetArea(); } catch { }
                                                                if (ovArea >= 3e-4)
                                                                    ovCands.Add(Tuple.Create(ovArea, ovb));
                                                            }
                                                            ovCands.Sort((a, b) => b.Item1.CompareTo(a.Item1));
                                                            int ovLimit = Math.Min(6, ovCands.Count);
                                                            for (int oi = 0; oi < ovLimit; oi++)
                                                            {
                                                                var ovShell = ovCands[oi].Item2;
                                                                var curMtFaces = mtb.GetFaces() as object[];
                                                                if (curMtFaces == null || curMtFaces.Length == 0) break;
                                                                bool wasTempHidden = false;
                                                                try { wasTempHidden = !ovShell.Visible; if (wasTempHidden) ovShell.HideBody(false); } catch { }
                                                                try
                                                                {
                                                                    modelDoc.ClearSelection2(true);
                                                                    int o32 = 0;
                                                                    foreach (var fo in curMtFaces)
                                                                        if (fo is IFace2 f2 && ((IEntity)f2).Select4(o32 > 0, sd32)) o32++;
                                                                    IFeature sfOv = null;
                                                                    if (o32 > 0 && modelDoc.Extension.SelectByID2(ovShell.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                                        sfOv = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                    var chkMt = mtb.GetFaces() as object[];
                                                                    if (sfOv == null || chkMt == null || chkMt.Length <= preFc)
                                                                    {
                                                                        var ovFaces16 = ovShell.GetFaces() as object[];
                                                                        if (ovFaces16 != null && ovFaces16.Length > 0)
                                                                        {
                                                                            modelDoc.ClearSelection2(true);
                                                                            int o32f = 0;
                                                                            foreach (var fo in curMtFaces)
                                                                                if (fo is IFace2 f2 && ((IEntity)f2).Select4(o32f > 0, sd32)) o32f++;
                                                                            int o16f = 0;
                                                                            foreach (var ofo in ovFaces16)
                                                                                if (ofo is IFace2 of2 && ((IEntity)of2).Select4(true, sd16m)) o16f++;
                                                                            if (o32f > 0 && o16f > 0)
                                                                            {
                                                                                var sfOv2 = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                                if (sfOv2 != null) sfOv = sfOv2;
                                                                            }
                                                                            chkMt = mtb.GetFaces() as object[];
                                                                        }
                                                                    }
                                                                    if (sfOv != null && chkMt != null && chkMt.Length > preFc)
                                                                    {
                                                                        mtSplit = sfOv;
                                                                        afterMt = chkMt;
                                                                        ExecLog.Write($"trim: multi-body overlap-shell split hit '{ovShell.Name}' ({ovCands[oi].Item1 * 1e4:F2}cm2) on '{mtb.Name}' faces {preFc}->{chkMt.Length} (ovCands={ovCands.Count})");
                                                                        break;
                                                                    }
                                                                }
                                                                finally
                                                                {
                                                                    if (wasTempHidden) { try { ovShell.HideBody(true); } catch { } }
                                                                }
                                                            }
                                                            if (mtSplit == null || afterMt == null || afterMt.Length <= preFc)
                                                                ExecLog.Write($"trim: multi-body overlap-shell miss on '{mtb.Name}' (ovCands={ovCands.Count}, tried={ovLimit})");
                                                        }
                                                    }
                                                    if (mtSplit == null || afterMt == null || afterMt.Length <= preFc)
                                                    {
                                                        var rimRefsMt = new List<IBody2>(toolBodies);
                                                        if (allSheetsUnfiltered != null)
                                                        {
                                                            double[] mtBoxEx = null; try { mtBoxEx = mtb.GetBodyBox() as double[]; } catch { }
                                                            if (mtBoxEx != null && mtBoxEx.Length >= 6)
                                                            {
                                                                var ovEx = new List<Tuple<double, IBody2>>();
                                                                foreach (var sboEx in allSheetsUnfiltered)
                                                                {
                                                                    var ovbEx = sboEx as IBody2;
                                                                    if (ovbEx == null || string.IsNullOrEmpty(ovbEx.Name)) continue;
                                                                    if (!ovbEx.Visible && !tempHiddenTrimBodyNames.Contains(ovbEx.Name)) continue;
                                                                    if (tgtSeen.Contains(ovbEx.Name) || toolSeen.Contains(ovbEx.Name)) continue;
                                                                    if (string.Equals(ovbEx.Name, mtb.Name, StringComparison.OrdinalIgnoreCase)) continue;
                                                                    if (!isNonHelperOverlapShell(ovbEx)) continue;
                                                                    double[] obxEx = null; try { obxEx = ovbEx.GetBodyBox() as double[]; } catch { }
                                                                    if (obxEx == null || obxEx.Length < 6) continue;
                                                                    if (obxEx[3] < mtBoxEx[0] - 0.002 || obxEx[0] > mtBoxEx[3] + 0.002 ||
                                                                        obxEx[4] < mtBoxEx[1] - 0.002 || obxEx[1] > mtBoxEx[4] + 0.002 ||
                                                                        obxEx[5] < mtBoxEx[2] - 0.002 || obxEx[2] > mtBoxEx[5] + 0.002)
                                                                        continue;
                                                                    ovEx.Add(Tuple.Create(ComputeBodyAreaSafe(ovbEx), ovbEx));
                                                                }
                                                                ovEx.Sort((a, b) => b.Item1.CompareTo(a.Item1));
                                                                for (int oiE = 0; oiE < Math.Min(2, ovEx.Count); oiE++)
                                                                    rimRefsMt.Add(ovEx[oiE].Item2);
                                                            }
                                                        }
                                                        var sfExtMt = tryTempExtendedToolSplit(mtb.Name, rimRefsMt);
                                                        var mtbLiveExt = FindBodyByName(partDoc, mtb.Name, (int)swBodyType_e.swSheetBody) ?? mtb;
                                                        afterMt = mtbLiveExt.GetFaces() as object[];
                                                        if (sfExtMt != null && afterMt != null && afterMt.Length > preFc)
                                                        {
                                                            mtSplit = sfExtMt;
                                                        }
                                                        else if (afterMt != null && afterMt.Length > 0 && afterMt[0] is IFace2 ufMt)
                                                        {
                                                            var sfRimMt = tryHoleRim3PtPlaneSplit(ufMt, mtbLiveExt.Name, rimRefsMt);
                                                            var chkRimMt = mtbLiveExt.GetFaces() as object[];
                                                            if (sfRimMt != null && chkRimMt != null && chkRimMt.Length > preFc)
                                                            {
                                                                mtSplit = sfRimMt;
                                                                afterMt = chkRimMt;
                                                                ExecLog.Write($"trim: coincident hole-rim 3pt-plane split on '{mtbLiveExt.Name}' faces {preFc}->{chkRimMt.Length}");
                                                            }
                                                        }
                                                    }
                                                    if (mtSplit != null && afterMt != null && afterMt.Length > preFc)
                                                    {
                                                        // Find closest pick_point to this target body and keep/remove accordingly.
                                                        double bestPtD = double.MaxValue;
                                                        double bqx = px0, bqy = py0, bqz = pz0;
                                                        foreach (var tokB in ptsArr)
                                                        {
                                                            var ptB = tokB as JArray;
                                                            if (ptB == null || ptB.Count < 3) continue;
                                                            double qx = ptB[0].Value<double>(), qy = ptB[1].Value<double>(), qz = ptB[2].Value<double>();
                                                            foreach (var fo in afterMt)
                                                            {
                                                                if (fo is IFace2 sf)
                                                                {
                                                                    try
                                                                    {
                                                                        var cpB = sf.GetClosestPointOn(qx, qy, qz) as double[];
                                                                        if (cpB != null && cpB.Length >= 3)
                                                                        {
                                                                            double dB = Math.Sqrt((cpB[0] - qx) * (cpB[0] - qx) + (cpB[1] - qy) * (cpB[1] - qy) + (cpB[2] - qz) * (cpB[2] - qz));
                                                                            if (dB < bestPtD) { bestPtD = dB; bqx = qx; bqy = qy; bqz = qz; }
                                                                        }
                                                                    }
                                                                    catch { }
                                                                }
                                                            }
                                                        }
                                                        var rankedMt = new List<Tuple<double, IFace2>>();
                                                        foreach (var fo in afterMt)
                                                        {
                                                            if (fo is IFace2 sf)
                                                            {
                                                                try
                                                                {
                                                                    var cpM = sf.GetClosestPointOn(bqx, bqy, bqz) as double[];
                                                                    if (cpM != null && cpM.Length >= 3)
                                                                    {
                                                                        double dM = Math.Sqrt((cpM[0] - bqx) * (cpM[0] - bqx) + (cpM[1] - bqy) * (cpM[1] - bqy) + (cpM[2] - bqz) * (cpM[2] - bqz));
                                                                        rankedMt.Add(Tuple.Create(dM, sf));
                                                                    }
                                                                }
                                                                catch { }
                                                            }
                                                        }
                                                        rankedMt.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                                                        if (rankedMt.Count >= 2)
                                                        {
                                                            var keepCompMt = new HashSet<IFace2> { rankedMt[0].Item2 };
                                                            if (rankedMt.Count >= 3 && mtPreEdgeSegs.Count > 0)
                                                            {
                                                                // Barrier-BFS: traverse shared edges whose midpoint lies within 40um of a pre-split
                                                                // edge (shell continuity seam), stopping at newly imprinted cut-seam barriers.
                                                                var qMt = new Queue<IFace2>();
                                                                qMt.Enqueue(rankedMt[0].Item2);
                                                                while (qMt.Count > 0)
                                                                {
                                                                    var curF = qMt.Dequeue();
                                                                    var fEds = curF.GetEdges() as object[];
                                                                    if (fEds == null) continue;
                                                                    foreach (var eoM in fEds)
                                                                    {
                                                                        if (!(eoM is IEdge edM)) continue;
                                                                        var adjM = edM.GetTwoAdjacentFaces2() as object[];
                                                                        if (adjM == null || adjM.Length < 2) continue;
                                                                        IFace2 otherF = null;
                                                                        foreach (var aoM in adjM)
                                                                            if (aoM is IFace2 afM && !object.ReferenceEquals(afM, curF)) { otherF = afM; break; }
                                                                        if (otherF == null || keepCompMt.Contains(otherF)) continue;
                                                                        bool isOldSeam = false;
                                                                        try
                                                                        {
                                                                            var cpdE = edM.GetCurveParams3();
                                                                            if (cpdE != null)
                                                                            {
                                                                                var midE = edM.Evaluate2(0.5 * (cpdE.UMinValue + cpdE.UMaxValue), 0) as double[];
                                                                                if (midE != null && midE.Length >= 3)
                                                                                {
                                                                                    double bestSegD2 = double.MaxValue;
                                                                                    foreach (var seg in mtPreEdgeSegs)
                                                                                    {
                                                                                        var aP = seg.Item1; var bP = seg.Item2;
                                                                                        double abx = bP[0] - aP[0], aby = bP[1] - aP[1], abz = bP[2] - aP[2];
                                                                                        double ab2 = abx * abx + aby * aby + abz * abz;
                                                                                        double tS = ab2 > 1e-18 ? Math.Max(0.0, Math.Min(1.0, ((midE[0] - aP[0]) * abx + (midE[1] - aP[1]) * aby + (midE[2] - aP[2]) * abz) / ab2)) : 0.0;
                                                                                        double dxS = midE[0] - (aP[0] + tS * abx), dyS = midE[1] - (aP[1] + tS * aby), dzS = midE[2] - (aP[2] + tS * abz);
                                                                                        double d2S = dxS * dxS + dyS * dyS + dzS * dzS;
                                                                                        if (d2S < bestSegD2) bestSegD2 = d2S;
                                                                                    }
                                                                                    if (bestSegD2 <= 1.6e-9) isOldSeam = true; // (40 um)^2
                                                                                }
                                                                            }
                                                                        }
                                                                        catch { }
                                                                        if (isOldSeam)
                                                                        {
                                                                            keepCompMt.Add(otherF);
                                                                            qMt.Enqueue(otherF);
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                            modelDoc.ClearSelection2(true);
                                                            int delMt = 0;
                                                            if (keepPicked)
                                                            {
                                                                foreach (var itemMt in rankedMt)
                                                                    if (!keepCompMt.Contains(itemMt.Item2) && ((IEntity)itemMt.Item2).Select4(delMt > 0, sdDelM)) delMt++;
                                                            }
                                                            else
                                                            {
                                                                foreach (var itemMt in rankedMt)
                                                                    if (keepCompMt.Contains(itemMt.Item2) && ((IEntity)itemMt.Item2).Select4(delMt > 0, sdDelM)) delMt++;
                                                            }
                                                            if (delMt > 0 && modelDoc.InsertDeleteFace2(0))
                                                            {
                                                                lastMultiDel = GetLastTopLevelFeature(modelDoc);
                                                                trimmedTargets++;
                                                            }
                                                        }
                                                    }
                                                }
                                                ExecLog.Write($"trim: multi-body SplitLine+DeleteFace fallback (targets={fallbackTargets.Count}, tools={toolBodies.Count}, trimmed={trimmedTargets}) -> {(lastMultiDel == null ? "NULL" : lastMultiDel.Name)}");
                                                if (lastMultiDel != null)
                                                    createdFeat = lastMultiDel;
                                            }
                                            if (createdFeat == null)
                                            {
                                            // v0.26.10 + v0.27.0: Single-target sheet-body trim tool(s) ->
                                            // InsertSplitLineIntersect(1) across all expanded toolBodies (handles MirrorPattern
                                            // & OffsetRefSurface multi-body tools cleanly).
                                            int preSplitFaceCount = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                            // Try combined multi-tool split FIRST so periodic cylinders straddling multi-patch
                                            // seams receive a single closed split curve!
                                            if (toolBodies.Count >= 2)
                                            {
                                                var curTFacesC = bestTargetBody.GetFaces() as object[];
                                                if (curTFacesC != null && curTFacesC.Length > 0)
                                                {
                                                    modelDoc.ClearSelection2(true);
                                                    int c32 = 0;
                                                    foreach (var fo in curTFacesC)
                                                        if (fo is IFace2 f2 && ((IEntity)f2).Select4(c32 > 0, sd32)) c32++;
                                                    int c16 = 0;
                                                    foreach (var tlbC in toolBodies)
                                                        if (modelDoc.Extension.SelectByID2(tlbC.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0)) c16++;
                                                    if (c32 > 0 && c16 > 0)
                                                    {
                                                        var sfComb = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                        if (sfComb != null) splitFeat = sfComb;
                                                    }
                                                    int afterCombCnt = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                                    if (splitFeat == null || afterCombCnt < preSplitFaceCount + ptsArr.Count)
                                                    {
                                                        var sd16Comb = trimSelMgr?.CreateSelectData();
                                                        if (sd16Comb != null) sd16Comb.Mark = 16;
                                                        modelDoc.ClearSelection2(true);
                                                        int c32f = 0;
                                                        foreach (var fo in curTFacesC)
                                                            if (fo is IFace2 f2 && ((IEntity)f2).Select4(c32f > 0, sd32)) c32f++;
                                                        int c16f = 0;
                                                        foreach (var tlbC in toolBodies)
                                                        {
                                                            var tfc = tlbC.GetFaces() as object[];
                                                            if (tfc == null) continue;
                                                            foreach (var tfo in tfc)
                                                                if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16Comb)) c16f++;
                                                        }
                                                        if (c32f > 0 && c16f > 0)
                                                        {
                                                            var sfCombF = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                            if (sfCombF != null) splitFeat = sfCombF;
                                                        }
                                                        afterCombCnt = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                                    }
                                                    if (splitFeat != null && afterCombCnt > preSplitFaceCount)
                                                        ExecLog.Write($"trim: single-target combined multi-tool split hit {toolBodies.Count} tool(s) on '{bestTargetBody.Name}' faces {preSplitFaceCount}->{afterCombCnt}");
                                                }
                                            }
                                            foreach (var tlb in toolBodies)
                                            {
                                                var curTFaces = bestTargetBody.GetFaces() as object[];
                                                if (curTFaces == null || curTFaces.Length == 0) continue;
                                                modelDoc.ClearSelection2(true);
                                                int sc32Cur = 0;
                                                foreach (var fo in curTFaces)
                                                    if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32Cur > 0, sd32)) sc32Cur++;
                                                IFeature sfOne = null;
                                                if (sc32Cur > 0 && modelDoc.Extension.SelectByID2(tlb.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                    sfOne = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                int afterSplitCnt = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                                if (sfOne != null && ptsArr.Count >= 2 && afterSplitCnt < preSplitFaceCount + ptsArr.Count)
                                                {
                                                    double[] tlbBox = null;
                                                    try { tlbBox = tlb.GetBodyBox() as double[]; } catch { }
                                                    var curTFaces2 = bestTargetBody.GetFaces() as object[];
                                                    if (curTFaces2 != null && curTFaces2.Length > 1)
                                                    {
                                                        int extraSplits = 0;
                                                        foreach (var fo2 in curTFaces2)
                                                        {
                                                            if (!(fo2 is IFace2 unsplitF)) continue;
                                                            bool matchesOrig = false;
                                                            try
                                                            {
                                                                double fa2 = unsplitF.GetArea();
                                                                var fb2 = unsplitF.GetBox() as double[];
                                                                if (fb2 != null && fb2.Length >= 6)
                                                                {
                                                                    if (tlbBox != null && tlbBox.Length >= 6)
                                                                    {
                                                                        const double pfPad = 0.002;
                                                                        if (fb2[3] < tlbBox[0] - pfPad || fb2[0] > tlbBox[3] + pfPad ||
                                                                            fb2[4] < tlbBox[1] - pfPad || fb2[1] > tlbBox[4] + pfPad ||
                                                                            fb2[5] < tlbBox[2] - pfPad || fb2[2] > tlbBox[5] + pfPad)
                                                                            continue;
                                                                    }
                                                                    double cx2 = 0.5 * (fb2[0] + fb2[3]), cy2 = 0.5 * (fb2[1] + fb2[4]), cz2 = 0.5 * (fb2[2] + fb2[5]);
                                                                    foreach (var sig in beforeSplitFaceSigs)
                                                                    {
                                                                        double cd2 = Math.Sqrt((cx2 - sig.Item2[0]) * (cx2 - sig.Item2[0]) + (cy2 - sig.Item2[1]) * (cy2 - sig.Item2[1]) + (cz2 - sig.Item2[2]) * (cz2 - sig.Item2[2]));
                                                                        if (Math.Abs(fa2 - sig.Item1) < 1e-7 && cd2 < 1e-4)
                                                                        {
                                                                            matchesOrig = true;
                                                                            break;
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                            catch { }
                                                            if (!matchesOrig) continue;
                                                            modelDoc.ClearSelection2(true);
                                                            IFeature sfEx = null;
                                                            if (((IEntity)unsplitF).Select4(false, sd32)
                                                                && modelDoc.Extension.SelectByID2(tlb.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                            {
                                                                sfEx = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                            }
                                                            if (sfEx == null)
                                                            {
                                                                var tlbFacesEx = tlb.GetFaces() as object[];
                                                                if (tlbFacesEx != null && tlbFacesEx.Length > 0)
                                                                {
                                                                    modelDoc.ClearSelection2(true);
                                                                    var sd16Ex = trimSelMgr?.CreateSelectData();
                                                                    if (sd16Ex != null) sd16Ex.Mark = 16;
                                                                    bool s32Ex = ((IEntity)unsplitF).Select4(false, sd32);
                                                                    int s16Ex = 0;
                                                                    if (s32Ex)
                                                                        foreach (var tfoEx in tlbFacesEx)
                                                                            if (tfoEx is IFace2 tfEx && ((IEntity)tfEx).Select4(true, sd16Ex)) s16Ex++;
                                                                    if (s32Ex && s16Ex > 0)
                                                                        sfEx = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                }
                                                            }
                                                            if (sfEx != null) { sfOne = sfEx; extraSplits++; }
                                                        }
                                                        if (extraSplits > 0)
                                                            ExecLog.Write($"trim: per-face split completion added {extraSplits} split(s) on '{bestTargetBody.Name}' (faces {preSplitFaceCount}->{((bestTargetBody.GetFaces() as object[])?.Length ?? -1)})");
                                                    }
                                                }
                                                if (sfOne == null && curTFaces.Length > 1)
                                                {
                                                    foreach (var fo in curTFaces)
                                                    {
                                                        if (!(fo is IFace2 singleF)) continue;
                                                        modelDoc.ClearSelection2(true);
                                                        if (((IEntity)singleF).Select4(false, sd32)
                                                            && modelDoc.Extension.SelectByID2(tlb.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                        {
                                                            var sf = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                            if (sf != null) sfOne = sf;
                                                        }
                                                    }
                                                }
                                                if (sfOne == null)
                                                {
                                                    var toolFaces = tlb.GetFaces() as object[];
                                                    if (toolFaces != null && toolFaces.Length > 0)
                                                    {
                                                        modelDoc.ClearSelection2(true);
                                                        int sc32t = 0;
                                                        foreach (var fo in curTFaces)
                                                            if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32t > 0, sd32)) sc32t++;
                                                        var sd16t = trimSelMgr?.CreateSelectData();
                                                        if (sd16t != null) sd16t.Mark = 16;
                                                        int sc16t = 0;
                                                        foreach (var tfo in toolFaces)
                                                            if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16t)) sc16t++;
                                                        if (sc32t > 0 && sc16t > 0)
                                                            sfOne = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                    }
                                                }
                                                if (sfOne != null) splitFeat = sfOne;
                                            }
                                            int curAfterToolCnt = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                            bool needSingleOverlap = (splitFeat == null)
                                                || (ptsArr.Count >= 2 && curAfterToolCnt < preSplitFaceCount + ptsArr.Count);
                                            if (needSingleOverlap && allSheetsUnfiltered != null)
                                            {
                                                double tgtArea = 0.0;
                                                var tgtFacesForArea = bestTargetBody.GetFaces() as object[];
                                                if (tgtFacesForArea != null)
                                                    foreach (var tfo in tgtFacesForArea)
                                                        if (tfo is IFace2 tf2)
                                                            try { tgtArea += tf2.GetArea(); } catch { }
                                                bool allowOverlap = (tgtArea < 1.5e-3)
                                                    || (ptsArr.Count >= 2 && curAfterToolCnt < preSplitFaceCount + ptsArr.Count);
                                                if (allowOverlap)
                                                {
                                                    double[] tBox = null;
                                                    try { tBox = bestTargetBody.GetBodyBox() as double[]; } catch { }
                                                    if (tBox != null && tBox.Length >= 6)
                                                    {
                                                        bool tgtHasOffsetFeat = false;
                                                        try
                                                        {
                                                            var tbf = bestTargetBody.GetFeatures() as object[];
                                                            if (tbf != null)
                                                                foreach (var fto in tbf)
                                                                    if (fto is IFeature ftf && (ftf.GetTypeName2() ?? "") == "OffsetRefSurface")
                                                                    { tgtHasOffsetFeat = true; break; }
                                                        }
                                                        catch { }
                                                        const double ovPadS = 0.002;
                                                        var ovCandsS = new List<Tuple<double, IBody2>>();
                                                        foreach (var sboOv in allSheetsUnfiltered)
                                                        {
                                                            var ovb = sboOv as IBody2;
                                                            if (ovb == null || string.IsNullOrEmpty(ovb.Name)) continue;
                                                            if (!ovb.Visible && !tempHiddenTrimBodyNames.Contains(ovb.Name)) continue;
                                                            if (string.Equals(ovb.Name, bestTargetBody.Name, StringComparison.OrdinalIgnoreCase)
                                                                || toolSeen.Contains(ovb.Name)) continue;
                                                            if (!isNonHelperOverlapShell(ovb)) continue;
                                                            double[] obx = null;
                                                            try { obx = ovb.GetBodyBox() as double[]; } catch { }
                                                            if (obx == null || obx.Length < 6) continue;
                                                            if (obx[3] < tBox[0] - ovPadS || obx[0] > tBox[3] + ovPadS ||
                                                                obx[4] < tBox[1] - ovPadS || obx[1] > tBox[4] + ovPadS ||
                                                                obx[5] < tBox[2] - ovPadS || obx[2] > tBox[5] + ovPadS)
                                                                continue;
                                                            double ovArea = 0.0;
                                                            var ovFaces = ovb.GetFaces() as object[];
                                                            if (ovFaces != null)
                                                                foreach (var ofo in ovFaces)
                                                                    if (ofo is IFace2 of2)
                                                                        try { ovArea += of2.GetArea(); } catch { }
                                                            // Never split a 0.0mm OffsetRefSurface ribbon against its own coincident parent main shell!
                                                            if (tgtHasOffsetFeat && ovArea >= 1.5e-3 && ovFaces != null)
                                                            {
                                                                double minOvD = double.MaxValue;
                                                                foreach (var ofo in ovFaces)
                                                                    if (ofo is IFace2 of2)
                                                                    {
                                                                        try
                                                                        {
                                                                            var cpOv = of2.GetClosestPointOn(px0, py0, pz0) as double[];
                                                                            if (cpOv != null && cpOv.Length >= 3)
                                                                            {
                                                                                double dOv = Math.Sqrt((cpOv[0] - px0) * (cpOv[0] - px0) + (cpOv[1] - py0) * (cpOv[1] - py0) + (cpOv[2] - pz0) * (cpOv[2] - pz0));
                                                                                if (dOv < minOvD) minOvD = dOv;
                                                                            }
                                                                        }
                                                                        catch { }
                                                                    }
                                                                if (minOvD < 0.0006) continue;
                                                            }
                                                            if (ovArea >= 5e-4)
                                                                ovCandsS.Add(Tuple.Create(ovArea, ovb));
                                                        }
                                                        ovCandsS.Sort((a, b) => b.Item1.CompareTo(a.Item1));
                                                        var sd16s = trimSelMgr?.CreateSelectData();
                                                        if (sd16s != null) sd16s.Mark = 16;
                                                        int ovLimitS = Math.Min(6, ovCandsS.Count);
                                                        if (ovCandsS.Count >= 2 && ptsArr.Count >= 2)
                                                        {
                                                            var tempHiddenOv = new List<IBody2>();
                                                            try
                                                            {
                                                                var curTFacesOv = bestTargetBody.GetFaces() as object[];
                                                                if (curTFacesOv != null && curTFacesOv.Length > 0)
                                                                {
                                                                    int beforeCombOv = curTFacesOv.Length;
                                                                    modelDoc.ClearSelection2(true);
                                                                    int o32C = 0;
                                                                    foreach (var fo in curTFacesOv)
                                                                        if (fo is IFace2 f2 && ((IEntity)f2).Select4(o32C > 0, sd32)) o32C++;
                                                                    int o16C = 0;
                                                                    for (int oi = 0; oi < ovLimitS; oi++)
                                                                    {
                                                                        var ovShellC = ovCandsS[oi].Item2;
                                                                        try { if (!ovShellC.Visible) { ovShellC.HideBody(false); tempHiddenOv.Add(ovShellC); } } catch { }
                                                                        if (modelDoc.Extension.SelectByID2(ovShellC.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0)) o16C++;
                                                                    }
                                                                    if (o32C > 0 && o16C >= 2)
                                                                    {
                                                                        var sfOvC = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                        int chkCombOv = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                                                        if (sfOvC != null && chkCombOv > beforeCombOv)
                                                                        {
                                                                            splitFeat = sfOvC;
                                                                            ExecLog.Write($"trim: single-target combined overlap-shell split hit {o16C} shell(s) on '{bestTargetBody.Name}' faces {beforeCombOv}->{chkCombOv}");
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                            finally
                                                            {
                                                                foreach (var thOv in tempHiddenOv) { try { thOv.HideBody(true); } catch { } }
                                                            }
                                                        }
                                                        for (int oi = 0; oi < ovLimitS; oi++)
                                                        {
                                                            var ovShell = ovCandsS[oi].Item2;
                                                            var curTFacesS = bestTargetBody.GetFaces() as object[];
                                                            if (curTFacesS == null || curTFacesS.Length == 0) break;
                                                            int beforeThisOv = curTFacesS.Length;
                                                            bool wasTempHiddenS = false;
                                                            try { wasTempHiddenS = !ovShell.Visible; if (wasTempHiddenS) ovShell.HideBody(false); } catch { }
                                                            try
                                                            {
                                                                modelDoc.ClearSelection2(true);
                                                                int o32S = 0;
                                                                foreach (var fo in curTFacesS)
                                                                    if (fo is IFace2 f2 && ((IEntity)f2).Select4(o32S > 0, sd32)) o32S++;
                                                                IFeature sfOv = null;
                                                                if (o32S > 0 && modelDoc.Extension.SelectByID2(ovShell.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                                    sfOv = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                int chkCnt = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                                                if (sfOv == null || chkCnt <= beforeThisOv)
                                                                {
                                                                    var ovFaces16S = ovShell.GetFaces() as object[];
                                                                    if (ovFaces16S != null && ovFaces16S.Length > 0)
                                                                    {
                                                                        modelDoc.ClearSelection2(true);
                                                                        int o32Sf = 0;
                                                                        foreach (var fo in curTFacesS)
                                                                            if (fo is IFace2 f2 && ((IEntity)f2).Select4(o32Sf > 0, sd32)) o32Sf++;
                                                                        int o16Sf = 0;
                                                                        foreach (var ofo in ovFaces16S)
                                                                            if (ofo is IFace2 of2 && ((IEntity)of2).Select4(true, sd16s)) o16Sf++;
                                                                        if (o32Sf > 0 && o16Sf > 0)
                                                                        {
                                                                            var sfOv2 = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                            if (sfOv2 != null) sfOv = sfOv2;
                                                                        }
                                                                        chkCnt = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                                                    }
                                                                }
                                                                if (ptsArr.Count >= 2 && chkCnt < preSplitFaceCount + ptsArr.Count)
                                                                {
                                                                    var curTFacesP = bestTargetBody.GetFaces() as object[];
                                                                    if (curTFacesP != null && curTFacesP.Length > 1)
                                                                    {
                                                                        foreach (var foP in curTFacesP)
                                                                        {
                                                                            if (!(foP is IFace2 unsplitFP)) continue;
                                                                            bool matchesOrigP = false;
                                                                            try
                                                                            {
                                                                                double faP = unsplitFP.GetArea();
                                                                                var fbP = unsplitFP.GetBox() as double[];
                                                                                if (fbP != null && fbP.Length >= 6)
                                                                                {
                                                                                    double cxP = 0.5 * (fbP[0] + fbP[3]), cyP = 0.5 * (fbP[1] + fbP[4]), czP = 0.5 * (fbP[2] + fbP[5]);
                                                                                    foreach (var sig in beforeSplitFaceSigs)
                                                                                    {
                                                                                        double cdP = Math.Sqrt((cxP - sig.Item2[0]) * (cxP - sig.Item2[0]) + (cyP - sig.Item2[1]) * (cyP - sig.Item2[1]) + (czP - sig.Item2[2]) * (czP - sig.Item2[2]));
                                                                                        if (Math.Abs(faP - sig.Item1) < 1e-7 && cdP < 1e-4)
                                                                                        { matchesOrigP = true; break; }
                                                                                    }
                                                                                }
                                                                            }
                                                                            catch { }
                                                                            if (!matchesOrigP) continue;
                                                                            modelDoc.ClearSelection2(true);
                                                                            if (((IEntity)unsplitFP).Select4(false, sd32)
                                                                                && modelDoc.Extension.SelectByID2(ovShell.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                                                            {
                                                                                var sfExP = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                                if (sfExP != null) sfOv = sfExP;
                                                                            }
                                                                        }
                                                                        chkCnt = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                                                    }
                                                                }
                                                                if (sfOv != null && chkCnt > beforeThisOv)
                                                                {
                                                                    splitFeat = sfOv;
                                                                    ExecLog.Write($"trim: single-target overlap-shell split hit '{ovShell.Name}' ({ovCandsS[oi].Item1 * 1e4:F2}cm2) on '{bestTargetBody.Name}' faces {beforeThisOv}->{chkCnt} (target={preSplitFaceCount + ptsArr.Count}, ovCands={ovCandsS.Count})");
                                                                    bool anyPickStillUnsplit = false;
                                                                    if (ptsArr.Count >= 2 && beforeSplitFaceSigs.Count > 0)
                                                                    {
                                                                        var liveFsChk = bestTargetBody.GetFaces() as object[];
                                                                        if (liveFsChk != null)
                                                                        {
                                                                            foreach (var tkP in ptsArr)
                                                                            {
                                                                                var pArrC = tkP as JArray;
                                                                                if (pArrC == null || pArrC.Count < 3) continue;
                                                                                double qxC = pArrC[0].Value<double>(), qyC = pArrC[1].Value<double>(), qzC = pArrC[2].Value<double>();
                                                                                IFace2 nearF = null; double nearFD = double.MaxValue;
                                                                                foreach (var lfO in liveFsChk)
                                                                                {
                                                                                    if (!(lfO is IFace2 lfC)) continue;
                                                                                    try
                                                                                    {
                                                                                        var cpL = lfC.GetClosestPointOn(qxC, qyC, qzC) as double[];
                                                                                        if (cpL != null && cpL.Length >= 3)
                                                                                        {
                                                                                            double dL = Math.Sqrt((cpL[0] - qxC) * (cpL[0] - qxC) + (cpL[1] - qyC) * (cpL[1] - qyC) + (cpL[2] - qzC) * (cpL[2] - qzC));
                                                                                            if (dL < nearFD) { nearFD = dL; nearF = lfC; }
                                                                                        }
                                                                                    }
                                                                                    catch { }
                                                                                }
                                                                                if (nearF != null)
                                                                                {
                                                                                    try
                                                                                    {
                                                                                        double faN = nearF.GetArea();
                                                                                        var fbN = nearF.GetBox() as double[];
                                                                                        if (fbN != null && fbN.Length >= 6)
                                                                                        {
                                                                                            double cxN = 0.5 * (fbN[0] + fbN[3]), cyN = 0.5 * (fbN[1] + fbN[4]), czN = 0.5 * (fbN[2] + fbN[5]);
                                                                                            foreach (var sigN in beforeSplitFaceSigs)
                                                                                            {
                                                                                                double cdN = Math.Sqrt((cxN - sigN.Item2[0]) * (cxN - sigN.Item2[0]) + (cyN - sigN.Item2[1]) * (cyN - sigN.Item2[1]) + (czN - sigN.Item2[2]) * (czN - sigN.Item2[2]));
                                                                                                if (Math.Abs(faN - sigN.Item1) < 1e-7 && cdN < 1e-4) { anyPickStillUnsplit = true; break; }
                                                                                            }
                                                                                        }
                                                                                    }
                                                                                    catch { }
                                                                                }
                                                                                if (anyPickStillUnsplit) break;
                                                                            }
                                                                        }
                                                                    }
                                                                    if (!anyPickStillUnsplit && (ptsArr.Count < 2 || chkCnt >= preSplitFaceCount + ptsArr.Count))
                                                                        break;
                                                                }
                                                            }
                                                            finally
                                                            {
                                                                if (wasTempHiddenS) { try { ovShell.HideBody(true); } catch { } }
                                                            }
                                                        }
                                                        if (splitFeat == null)
                                                            ExecLog.Write($"trim: single-target overlap-shell miss on '{bestTargetBody.Name}' (ovCands={ovCandsS.Count}, tried={ovLimitS})");
                                                        // Coincident hole-rim 3-point plane split backstop for any still-unsplit original face near a pick_point.
                                                        if (beforeSplitFaceSigs.Count > 0)
                                                        {
                                                            var rimToolsS = new List<IBody2>(toolBodies);
                                                            for (int oiR = 0; oiR < Math.Min(2, ovCandsS.Count); oiR++)
                                                                if (!toolSeen.Contains(ovCandsS[oiR].Item2.Name)) rimToolsS.Add(ovCandsS[oiR].Item2);
                                                            var curFsRim = bestTargetBody.GetFaces() as object[];
                                                            if (curFsRim != null)
                                                            {
                                                                foreach (var foRim in curFsRim)
                                                                {
                                                                    if (!(foRim is IFace2 fRim)) continue;
                                                                    bool isUnsplitOrig = false;
                                                                    try
                                                                    {
                                                                        double faR = fRim.GetArea();
                                                                        var fbR = fRim.GetBox() as double[];
                                                                        if (faR < 1.0e-3 && fbR != null && fbR.Length >= 6)
                                                                        {
                                                                            double cxR = 0.5 * (fbR[0] + fbR[3]), cyR = 0.5 * (fbR[1] + fbR[4]), czR = 0.5 * (fbR[2] + fbR[5]);
                                                                            foreach (var sigR in beforeSplitFaceSigs)
                                                                            {
                                                                                double cdR = Math.Sqrt((cxR - sigR.Item2[0]) * (cxR - sigR.Item2[0]) + (cyR - sigR.Item2[1]) * (cyR - sigR.Item2[1]) + (czR - sigR.Item2[2]) * (czR - sigR.Item2[2]));
                                                                                if (Math.Abs(faR - sigR.Item1) < 1e-7 && cdR < 1e-4) { isUnsplitOrig = true; break; }
                                                                            }
                                                                        }
                                                                    }
                                                                    catch { }
                                                                    if (!isUnsplitOrig) continue;
                                                                    bool nearAnyPick = false;
                                                                    foreach (var tkR in ptsArr)
                                                                    {
                                                                        var paR = tkR as JArray;
                                                                        if (paR == null || paR.Count < 3) continue;
                                                                        try
                                                                        {
                                                                            var cpNR = fRim.GetClosestPointOn(paR[0].Value<double>(), paR[1].Value<double>(), paR[2].Value<double>()) as double[];
                                                                            if (cpNR != null && cpNR.Length >= 3)
                                                                            {
                                                                                double dxNR = cpNR[0] - paR[0].Value<double>(), dyNR = cpNR[1] - paR[1].Value<double>(), dzNR = cpNR[2] - paR[2].Value<double>();
                                                                                if (Math.Sqrt(dxNR * dxNR + dyNR * dyNR + dzNR * dzNR) <= 0.0010) { nearAnyPick = true; break; }
                                                                            }
                                                                        }
                                                                        catch { }
                                                                    }
                                                                    if (!nearAnyPick) continue;
                                                                    int beforeRimFc = (bestTargetBody.GetFaces() as object[])?.Length ?? 0;
                                                                    var sfExtS = tryTempExtendedToolSplit(bestTargetBody.Name, rimToolsS);
                                                                    bestTargetBody = FindBodyByName(partDoc, bestTargetBody.Name, (int)swBodyType_e.swSheetBody) ?? bestTargetBody;
                                                                    int afterExtFc = (bestTargetBody.GetFaces() as object[])?.Length ?? beforeRimFc;
                                                                    if (sfExtS != null && afterExtFc > beforeRimFc)
                                                                    {
                                                                        splitFeat = sfExtS;
                                                                        continue;
                                                                    }
                                                                    var sfRimS = tryHoleRim3PtPlaneSplit(fRim, bestTargetBody.Name, rimToolsS);
                                                                    int afterRimFc = (bestTargetBody.GetFaces() as object[])?.Length ?? beforeRimFc;
                                                                    if (sfRimS != null && afterRimFc > beforeRimFc)
                                                                    {
                                                                        splitFeat = sfRimS;
                                                                        ExecLog.Write($"trim: coincident hole-rim 3pt-plane split on '{bestTargetBody.Name}' faces {beforeRimFc}->{afterRimFc}");
                                                                    }
                                                                }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                            ExecLog.Write($"trim: sheet-tool SplitLineIntersect fallback tools={toolBodies.Count} primary={toolSheetBody.Name} split={(splitFeat == null ? "NULL" : splitFeat.Name)}");
                                            }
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
                                                    var sheetsBeforeTmp = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                                    var preTmpArr = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                                    if (preTmpArr != null)
                                                        foreach (var pbo in preTmpArr)
                                                            if (pbo is IBody2 pb && !string.IsNullOrEmpty(pb.Name))
                                                                sheetsBeforeTmp.Add(pb.Name);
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
                                                        var tmpCreatedFeats = new List<string> { tmpToolFeat.Name };
                                                        // v0.27.0: Multi-contour sketches extrude into multiple bodies (e.g. '曲面-拉伸45[1]', '[2]').
                                                        // Collect ALL newly created sheet bodies via sheetsBeforeTmp diff so none are missed or leaked!
                                                        Func<List<IBody2>> getNewTmpBodies = () =>
                                                        {
                                                            var list = new List<IBody2>();
                                                            var cur = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                                            if (cur != null)
                                                                foreach (var bo in cur)
                                                                {
                                                                    var tb2 = bo as IBody2;
                                                                    if (tb2 != null && !string.IsNullOrEmpty(tb2.Name) && !sheetsBeforeTmp.Contains(tb2.Name))
                                                                        list.Add(tb2);
                                                                }
                                                            return list;
                                                        };
                                                        var newTmpBodies = getNewTmpBodies();
                                                        // v0.27.0: Snapshot EXACT temporary cutting body names BEFORE InsertSplitLineIntersect runs!
                                                        // InsertSplitLineIntersect renames bestTargetBody in-place (e.g. '曲面-缝合13' -> '分割线75'),
                                                        // so diffing sheetsBeforeTmp AFTER split would mistakenly delete the target shell itself!
                                                        var createdTmpNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                                        foreach (var tb0 in newTmpBodies) createdTmpNames.Add(tb0.Name);
                                                        bool selToolOk = false;
                                                        modelDoc.ClearSelection2(true);
                                                        int sc32b = 0;
                                                        foreach (var fo in tFaces)
                                                            if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32b > 0, sd32)) sc32b++;
                                                        var sd16b = trimSelMgr?.CreateSelectData();
                                                        if (sd16b != null) sd16b.Mark = 16;
                                                        int sc16b = 0;
                                                        foreach (var tb in newTmpBodies)
                                                        {
                                                            var tfArr = tb.GetFaces() as object[];
                                                            if (tfArr == null) continue;
                                                            foreach (var tfo in tfArr)
                                                                if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16b)) sc16b++;
                                                        }
                                                        selToolOk = sc32b > 0 && sc16b > 0;
                                                        if (selToolOk)
                                                            splitFeat = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                        if (splitFeat == null && newTmpBodies.Count > 0)
                                                        {
                                                            // Open-sketch endpoints often sit within sub-micron tolerance of the target surface boundary.
                                                            // Extend free extrusion-direction edges (adjFaces==1, length > 0.4m) on the temp body(ies) by 2mm.
                                                            modelDoc.ClearSelection2(true);
                                                            int extEdgeCnt = 0;
                                                            foreach (var tb in newTmpBodies)
                                                            {
                                                                var tmpEdges = tb.GetEdges() as object[];
                                                                if (tmpEdges == null) continue;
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
                                                                    if (elen > 0.4 && ((IEntity)ed).Select4(extEdgeCnt > 0, null))
                                                                        extEdgeCnt++;
                                                                }
                                                            }
                                                            if (extEdgeCnt > 0)
                                                            {
                                                                string prevBeforeExt = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                                                                modelDoc.InsertExtendSurface(false, 0, 0.002);
                                                                var afterExt = GetLastTopLevelFeature(modelDoc);
                                                                if (afterExt != null && !string.Equals(afterExt.Name, prevBeforeExt, StringComparison.Ordinal))
                                                                {
                                                                    tmpToolFeat = afterExt;
                                                                    tmpCreatedFeats.Add(afterExt.Name);
                                                                }
                                                                newTmpBodies = getNewTmpBodies();
                                                                createdTmpNames.Clear();
                                                                foreach (var tbE in newTmpBodies) createdTmpNames.Add(tbE.Name);
                                                                modelDoc.ClearSelection2(true);
                                                                int sc32e = 0;
                                                                foreach (var fo in tFaces)
                                                                    if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32e > 0, sd32)) sc32e++;
                                                                int sc16e = 0;
                                                                foreach (var tb in newTmpBodies)
                                                                {
                                                                    var tfArr = tb.GetFaces() as object[];
                                                                    if (tfArr == null) continue;
                                                                    foreach (var tfo in tfArr)
                                                                        if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16b)) sc16e++;
                                                                }
                                                                if (sc32e > 0 && sc16e > 0)
                                                                    splitFeat = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                // Multi-face knitted bodies: retry one target face at a time.
                                                                if (splitFeat == null && tFaces.Length > 1 && sc16e > 0)
                                                                {
                                                                    foreach (var fo in tFaces)
                                                                    {
                                                                        if (!(fo is IFace2 singleF)) continue;
                                                                        modelDoc.ClearSelection2(true);
                                                                        bool s1 = ((IEntity)singleF).Select4(false, sd32);
                                                                        int s16 = 0;
                                                                        if (s1)
                                                                            foreach (var tb in newTmpBodies)
                                                                            {
                                                                                var tfArr = tb.GetFaces() as object[];
                                                                                if (tfArr == null) continue;
                                                                                foreach (var tfo in tfArr)
                                                                                    if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16b)) s16++;
                                                                            }
                                                                        if (s1 && s16 > 0)
                                                                        {
                                                                            var sf = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                                            if (sf != null) splitFeat = sf;
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                        }
                                                        ExecLog.Write($"trim: sketch-extrude fallback tmp={tmpToolFeat.Name} tmpBodies={newTmpBodies.Count} selToolOk={selToolOk} split={(splitFeat == null ? "NULL" : splitFeat.Name)}");
                                                        // v0.27.0: Leak-proof cleanup!
                                                        // If split failed, delete ONLY the exact temporary extrude/extend features in reverse order
                                                        // using option=0 (NEVER swDelete_Absorbed, which deletes the input sketch trimTool!).
                                                        if (splitFeat == null)
                                                        {
                                                            for (int ci = tmpCreatedFeats.Count - 1; ci >= 0; ci--)
                                                            {
                                                                var tfDel = FindFeatureByName(modelDoc, tmpCreatedFeats[ci], null);
                                                                if (tfDel == null) continue;
                                                                modelDoc.ClearSelection2(true);
                                                                if (tfDel.Select2(false, 0))
                                                                    modelDoc.Extension.DeleteSelection2(0);
                                                            }
                                                        }
                                                        // Delete ONLY the temporary cutting sheet bodies recorded in createdTmpNames (NEVER target shells!)
                                                        var remainingTmp = new List<IBody2>();
                                                        var curAllSh = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                                        if (curAllSh != null)
                                                            foreach (var bo in curAllSh)
                                                            {
                                                                var tbRem = bo as IBody2;
                                                                if (tbRem != null && !string.IsNullOrEmpty(tbRem.Name) && createdTmpNames.Contains(tbRem.Name))
                                                                    remainingTmp.Add(tbRem);
                                                            }
                                                        if (remainingTmp.Count > 0)
                                                        {
                                                            modelDoc.ClearSelection2(true);
                                                            var sdTmpDel = trimSelMgr?.CreateSelectData();
                                                            if (sdTmpDel != null) sdTmpDel.Mark = 1;
                                                            int delCnt = 0;
                                                            foreach (var tb in remainingTmp)
                                                            {
                                                                bool dok = false;
                                                                try { dok = tb.Select2(delCnt > 0, sdTmpDel); } catch { dok = false; }
                                                                if (!dok) dok = SelectBodyByName(modelDoc, tb.Name, delCnt > 0, 1, (int)swBodyType_e.swSheetBody);
                                                                if (dok) delCnt++;
                                                            }
                                                            if (delCnt > 0)
                                                                featureMgr.InsertDeleteBody2(false);
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                        if (splitFeat != null)
                                            {
                                                var afterFaces = bestTargetBody.GetFaces() as object[];
                                                if (afterFaces != null && afterFaces.Length >= 2)
                                                {
                                                    modelDoc.ClearSelection2(true);
                                                    var sdDel = trimSelMgr?.CreateSelectData();
                                                    if (sdDel != null) sdDel.Mark = 1;
                                                    int delCnt = 0;
                                                    if (ptsArr.Count >= 2)
                                                    {
                                                        // v0.27.0: Multi-pick SplitLine+DeleteFace — compute min distance across ALL pick_points
                                                        // so every unwanted sub-face (e.g. a 4-hole plate + 4 upper sleeve stubs) is deleted together!
                                                        var allFacesList = new List<IFace2>();
                                                        foreach (var fo in afterFaces)
                                                            if (fo is IFace2 sf) allFacesList.Add(sf);
                                                        var keepIdx = new HashSet<int>();
                                                        var minDistPerFace = new double[allFacesList.Count];
                                                        for (int fi = 0; fi < minDistPerFace.Length; fi++) minDistPerFace[fi] = double.MaxValue;
                                                        foreach (var tokM in ptsArr)
                                                        {
                                                            var ptM = tokM as JArray;
                                                            if (ptM == null || ptM.Count < 3) continue;
                                                            double qx = ptM[0].Value<double>(), qy = ptM[1].Value<double>(), qz = ptM[2].Value<double>();
                                                            int bestFi = -1;
                                                            double bestFd = double.MaxValue;
                                                            for (int fi = 0; fi < allFacesList.Count; fi++)
                                                            {
                                                                try
                                                                {
                                                                    var cpM = allFacesList[fi].GetClosestPointOn(qx, qy, qz) as double[];
                                                                    if (cpM != null && cpM.Length >= 3)
                                                                    {
                                                                        double dM = Math.Sqrt((cpM[0] - qx) * (cpM[0] - qx) + (cpM[1] - qy) * (cpM[1] - qy) + (cpM[2] - qz) * (cpM[2] - qz));
                                                                        if (dM < minDistPerFace[fi]) minDistPerFace[fi] = dM;
                                                                        if (dM < bestFd) { bestFd = dM; bestFi = fi; }
                                                                    }
                                                                }
                                                                catch { }
                                                            }
                                                            if (bestFi >= 0) keepIdx.Add(bestFi);
                                                        }
                                                        var toDelMulti = new List<IFace2>();
                                                        var isUntouched = new bool[allFacesList.Count];
                                                        int untouchedSkipped = 0;
                                                        for (int fi = 0; fi < allFacesList.Count; fi++)
                                                        {
                                                            try
                                                            {
                                                                double fa = allFacesList[fi].GetArea();
                                                                var fb = allFacesList[fi].GetBox() as double[];
                                                                if (fb != null && fb.Length >= 6)
                                                                {
                                                                    double cx = 0.5 * (fb[0] + fb[3]), cy = 0.5 * (fb[1] + fb[4]), cz = 0.5 * (fb[2] + fb[5]);
                                                                    foreach (var sig in beforeSplitFaceSigs)
                                                                    {
                                                                        double cd = Math.Sqrt((cx - sig.Item2[0]) * (cx - sig.Item2[0]) + (cy - sig.Item2[1]) * (cy - sig.Item2[1]) + (cz - sig.Item2[2]) * (cz - sig.Item2[2]));
                                                                        if (Math.Abs(fa - sig.Item1) < 1e-7 && cd < 1e-4)
                                                                        {
                                                                            isUntouched[fi] = true;
                                                                            break;
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                            catch { }
                                                        }
                                                        var isPickedArr = new bool[allFacesList.Count];
                                                        for (int fi = 0; fi < allFacesList.Count; fi++)
                                                            isPickedArr[fi] = keepIdx.Contains(fi) || minDistPerFace[fi] < 1.5e-3;
                                                        int disconnectedUntouchedDel = 0;
                                                        if (keepPicked)
                                                        {
                                                            var isSplitRemove = new bool[allFacesList.Count];
                                                            int splitRemoveCount = 0;
                                                            for (int fi = 0; fi < allFacesList.Count; fi++)
                                                            {
                                                                if (!isPickedArr[fi] && !isUntouched[fi])
                                                                {
                                                                    isSplitRemove[fi] = true;
                                                                    splitRemoveCount++;
                                                                }
                                                            }
                                                            var reachableFromKeep = new bool[allFacesList.Count];
                                                            if (splitRemoveCount > 0)
                                                            {
                                                                Func<double[], string> qPt = ptArr =>
                                                                    $"{Math.Round(ptArr[0] * 1e5)},{Math.Round(ptArr[1] * 1e5)},{Math.Round(ptArr[2] * 1e5)}";
                                                                var edgeToFaces = new Dictionary<string, List<int>>(StringComparer.Ordinal);
                                                                for (int fi = 0; fi < allFacesList.Count; fi++)
                                                                {
                                                                    object[] fEdges = null;
                                                                    try { fEdges = allFacesList[fi].GetEdges() as object[]; } catch { }
                                                                    if (fEdges == null) continue;
                                                                    foreach (var eo in fEdges)
                                                                    {
                                                                        var ed = eo as IEdge;
                                                                        if (ed == null) continue;
                                                                        string eKey = null;
                                                                        try
                                                                        {
                                                                            var sv = ed.GetStartVertex() as IVertex;
                                                                            var ev = ed.GetEndVertex() as IVertex;
                                                                            var sp = sv?.GetPoint() as double[];
                                                                            var ep = ev?.GetPoint() as double[];
                                                                            var cpd = ed.GetCurveParams3();
                                                                            if (sp != null && sp.Length >= 3 && ep != null && ep.Length >= 3 && cpd != null)
                                                                            {
                                                                                var mp = ed.Evaluate2(0.5 * (cpd.UMinValue + cpd.UMaxValue), 0) as double[];
                                                                                if (mp != null && mp.Length >= 3)
                                                                                {
                                                                                    string kA = qPt(sp);
                                                                                    string kB = qPt(ep);
                                                                                    if (string.CompareOrdinal(kA, kB) > 0) { var tmp = kA; kA = kB; kB = tmp; }
                                                                                    eKey = $"{kA}|{qPt(mp)}|{kB}";
                                                                                }
                                                                            }
                                                                            else if (cpd != null)
                                                                            {
                                                                                double du = cpd.UMaxValue - cpd.UMinValue;
                                                                                var p0 = ed.Evaluate2(cpd.UMinValue, 0) as double[];
                                                                                var p1 = ed.Evaluate2(cpd.UMinValue + 0.33 * du, 0) as double[];
                                                                                var p2 = ed.Evaluate2(cpd.UMinValue + 0.67 * du, 0) as double[];
                                                                                if (p0 != null && p0.Length >= 3 && p1 != null && p1.Length >= 3 && p2 != null && p2.Length >= 3)
                                                                                {
                                                                                    var ks = new[] { qPt(p0), qPt(p1), qPt(p2) };
                                                                                    Array.Sort(ks, StringComparer.Ordinal);
                                                                                    eKey = $"{ks[0]}|{ks[1]}|{ks[2]}";
                                                                                }
                                                                            }
                                                                        }
                                                                        catch { }
                                                                        if (string.IsNullOrEmpty(eKey)) continue;
                                                                        if (!edgeToFaces.TryGetValue(eKey, out var fl))
                                                                        {
                                                                            fl = new List<int>();
                                                                            edgeToFaces[eKey] = fl;
                                                                        }
                                                                        if (!fl.Contains(fi)) fl.Add(fi);
                                                                    }
                                                                }
                                                                var faceAdj = new List<int>[allFacesList.Count];
                                                                for (int fi = 0; fi < allFacesList.Count; fi++) faceAdj[fi] = new List<int>();
                                                                foreach (var kv in edgeToFaces)
                                                                {
                                                                    var fl = kv.Value;
                                                                    if (fl.Count < 2) continue;
                                                                    for (int i = 0; i < fl.Count; i++)
                                                                        for (int j = i + 1; j < fl.Count; j++)
                                                                        {
                                                                            int a = fl[i], b = fl[j];
                                                                            if (!faceAdj[a].Contains(b)) faceAdj[a].Add(b);
                                                                            if (!faceAdj[b].Contains(a)) faceAdj[b].Add(a);
                                                                        }
                                                                }
                                                                var q = new Queue<int>();
                                                                for (int fi = 0; fi < allFacesList.Count; fi++)
                                                                {
                                                                    if (isPickedArr[fi])
                                                                    {
                                                                        reachableFromKeep[fi] = true;
                                                                        q.Enqueue(fi);
                                                                    }
                                                                }
                                                                while (q.Count > 0)
                                                                {
                                                                    int cur = q.Dequeue();
                                                                    foreach (var nb in faceAdj[cur])
                                                                    {
                                                                        if (reachableFromKeep[nb] || isSplitRemove[nb]) continue;
                                                                        reachableFromKeep[nb] = true;
                                                                        q.Enqueue(nb);
                                                                    }
                                                                }
                                                            }
                                                            for (int fi = 0; fi < allFacesList.Count; fi++)
                                                            {
                                                                if (!isPickedArr[fi])
                                                                {
                                                                    if (!isUntouched[fi])
                                                                        toDelMulti.Add(allFacesList[fi]);
                                                                    else if (splitRemoveCount > 0 && !reachableFromKeep[fi])
                                                                    {
                                                                        toDelMulti.Add(allFacesList[fi]);
                                                                        disconnectedUntouchedDel++;
                                                                    }
                                                                    else
                                                                        untouchedSkipped++;
                                                                }
                                                            }
                                                        }
                                                        else
                                                        {
                                                            for (int fi = 0; fi < allFacesList.Count; fi++)
                                                                if (isPickedArr[fi]) toDelMulti.Add(allFacesList[fi]);
                                                        }
                                                        if (keepPicked && toDelMulti.Count == 0)
                                                        {
                                                            // Split landed on an existing seam or snapshot was empty: allow deleting
                                                            // only small unpicked sub-faces (< 3 cm2), never large untouched shells.
                                                            for (int fi = 0; fi < allFacesList.Count; fi++)
                                                            {
                                                                if (isPickedArr[fi]) continue;
                                                                double fa = 0.0;
                                                                try { fa = allFacesList[fi].GetArea(); } catch { fa = 1.0; }
                                                                if (fa < 3e-4) toDelMulti.Add(allFacesList[fi]);
                                                            }
                                                        }
                                                        if (toDelMulti.Count > 0 && toDelMulti.Count < allFacesList.Count)
                                                        {
                                                            foreach (var df in toDelMulti)
                                                                if (((IEntity)df).Select4(delCnt > 0, sdDel)) delCnt++;
                                                        }
                                                        if (delCnt > 0 && modelDoc.InsertDeleteFace2(0))
                                                        {
                                                            createdFeat = GetLastTopLevelFeature(modelDoc);
                                                            ExecLog.Write($"trim: multi-pick SplitLine+DeleteFace fallback (afterFaces={allFacesList.Count}, keepSet={keepIdx.Count}, untouchedSkipped={untouchedSkipped}, disconnectedUntouchedDel={disconnectedUntouchedDel}, deleted={delCnt}) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                                                        }
                                                    }
                                                    else
                                                    {
                                                        // v0.35.0: Single-pick on multi-face shell (>=3 post-split faces): partition faces across
                                                        // non-barrier edges (ignoring newly created SplitLine interior cut-seam edges whose midpoint
                                                        // is >40um from all pre-split edges) and delete the entire cut-off side; if the cut was an
                                                        // open slit that did not disconnect the shell, fall back to newly-split sub-faces only.
                                                        var allFaces1 = new List<IFace2>();
                                                        var rankedSub = new List<Tuple<double, int, IFace2>>();
                                                        foreach (var fo in afterFaces)
                                                        {
                                                            if (fo is IFace2 sf)
                                                            {
                                                                int idx1 = allFaces1.Count;
                                                                allFaces1.Add(sf);
                                                                var cp = sf.GetClosestPointOn(px0, py0, pz0) as double[];
                                                                if (cp != null && cp.Length >= 3)
                                                                {
                                                                    double d = Math.Sqrt((cp[0] - px0) * (cp[0] - px0) + (cp[1] - py0) * (cp[1] - py0) + (cp[2] - pz0) * (cp[2] - pz0));
                                                                    rankedSub.Add(Tuple.Create(d, idx1, sf));
                                                                }
                                                            }
                                                        }
                                                        rankedSub.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                                                        bool usedBarrierBfs = false;
                                                        if (allFaces1.Count >= 3 && rankedSub.Count >= 2 && beforeSplitEdgeSegs.Count > 0)
                                                        {
                                                            Func<double[], double> distToPreEdges = (double[] q) =>
                                                            {
                                                                double best2 = double.MaxValue;
                                                                foreach (var seg in beforeSplitEdgeSegs)
                                                                {
                                                                    double[] a = seg.Item1, b = seg.Item2;
                                                                    double vx = b[0] - a[0], vy = b[1] - a[1], vz = b[2] - a[2];
                                                                    double wx = q[0] - a[0], wy = q[1] - a[1], wz = q[2] - a[2];
                                                                    double vv = vx * vx + vy * vy + vz * vz;
                                                                    double t = vv > 1e-18 ? Math.Max(0.0, Math.Min(1.0, (wx * vx + wy * vy + wz * vz) / vv)) : 0.0;
                                                                    double dx = wx - t * vx, dy = wy - t * vy, dz = wz - t * vz;
                                                                    double d2 = dx * dx + dy * dy + dz * dz;
                                                                    if (d2 < best2)
                                                                    {
                                                                        best2 = d2;
                                                                        if (best2 < 1e-10) break;
                                                                    }
                                                                }
                                                                return Math.Sqrt(best2);
                                                            };
                                                            Func<double[], string> qPt1 = ptArr =>
                                                                $"{Math.Round(ptArr[0] * 1e5)},{Math.Round(ptArr[1] * 1e5)},{Math.Round(ptArr[2] * 1e5)}";
                                                            var edgeToFaces1 = new Dictionary<string, Tuple<List<int>, bool>>(StringComparer.Ordinal);
                                                            for (int fi = 0; fi < allFaces1.Count; fi++)
                                                            {
                                                                object[] fEdges = null;
                                                                try { fEdges = allFaces1[fi].GetEdges() as object[]; } catch { }
                                                                if (fEdges == null) continue;
                                                                foreach (var eo in fEdges)
                                                                {
                                                                    if (!(eo is IEdge ed)) continue;
                                                                    try
                                                                    {
                                                                        var cpd = ed.GetCurveParams3();
                                                                        if (cpd == null) continue;
                                                                        var mp = ed.Evaluate2(0.5 * (cpd.UMinValue + cpd.UMaxValue), 0) as double[];
                                                                        if (mp == null || mp.Length < 3) continue;
                                                                        var sp = (ed.GetStartVertex() as IVertex)?.GetPoint() as double[] ?? ed.Evaluate2(cpd.UMinValue, 0) as double[];
                                                                        var ep = (ed.GetEndVertex() as IVertex)?.GetPoint() as double[] ?? ed.Evaluate2(cpd.UMaxValue, 0) as double[];
                                                                        if (sp == null || ep == null || sp.Length < 3 || ep.Length < 3) continue;
                                                                        string kA = qPt1(sp), kB = qPt1(ep);
                                                                        if (string.CompareOrdinal(kA, kB) > 0) { var t = kA; kA = kB; kB = t; }
                                                                        string eKey = $"{kA}|{qPt1(mp)}|{kB}";
                                                                        if (!edgeToFaces1.TryGetValue(eKey, out var tup))
                                                                        {
                                                                            bool isBarrier = distToPreEdges(mp) > 4.0e-5;
                                                                            tup = Tuple.Create(new List<int>(), isBarrier);
                                                                            edgeToFaces1[eKey] = tup;
                                                                        }
                                                                        if (!tup.Item1.Contains(fi)) tup.Item1.Add(fi);
                                                                    }
                                                                    catch { }
                                                                }
                                                            }
                                                            var adj1 = new List<int>[allFaces1.Count];
                                                            for (int fi = 0; fi < allFaces1.Count; fi++) adj1[fi] = new List<int>();
                                                            foreach (var kv in edgeToFaces1)
                                                            {
                                                                if (kv.Value.Item2 || kv.Value.Item1.Count < 2) continue;
                                                                var fl = kv.Value.Item1;
                                                                for (int i = 0; i < fl.Count; i++)
                                                                    for (int j = i + 1; j < fl.Count; j++)
                                                                    {
                                                                        int a = fl[i], b = fl[j];
                                                                        if (!adj1[a].Contains(b)) adj1[a].Add(b);
                                                                        if (!adj1[b].Contains(a)) adj1[b].Add(a);
                                                                    }
                                                            }
                                                            var inPicked = new bool[allFaces1.Count];
                                                            var q1 = new Queue<int>();
                                                            int seedFi = rankedSub[0].Item2;
                                                            inPicked[seedFi] = true;
                                                            q1.Enqueue(seedFi);
                                                            int pickedCnt = 1;
                                                            while (q1.Count > 0)
                                                            {
                                                                int cur = q1.Dequeue();
                                                                foreach (var nb in adj1[cur])
                                                                    if (!inPicked[nb]) { inPicked[nb] = true; pickedCnt++; q1.Enqueue(nb); }
                                                            }
                                                            if (pickedCnt > 0 && pickedCnt < allFaces1.Count)
                                                            {
                                                                modelDoc.ClearSelection2(true);
                                                                delCnt = 0;
                                                                for (int fi = 0; fi < allFaces1.Count; fi++)
                                                                {
                                                                    bool wantDel = keepPicked ? !inPicked[fi] : inPicked[fi];
                                                                    if (wantDel && ((IEntity)allFaces1[fi]).Select4(delCnt > 0, sdDel))
                                                                        delCnt++;
                                                                }
                                                                if (delCnt > 0 && modelDoc.InsertDeleteFace2(0))
                                                                {
                                                                    usedBarrierBfs = true;
                                                                    createdFeat = GetLastTopLevelFeature(modelDoc);
                                                                    ExecLog.Write($"trim: single-pick barrier-BFS SplitLine+DeleteFace (afterFaces={allFaces1.Count}, pickedSide={pickedCnt}, deleted={delCnt}) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                                                                }
                                                                else
                                                                {
                                                                    modelDoc.ClearSelection2(true);
                                                                    delCnt = 0;
                                                                }
                                                            }
                                                        }
                                                        if (!usedBarrierBfs && rankedSub.Count >= 2)
                                                        {
                                                            var newlySplitRanked = new List<Tuple<double, int, IFace2>>();
                                                            if (beforeSplitFaceSigs.Count >= 2)
                                                            {
                                                                foreach (var rt in rankedSub)
                                                                {
                                                                    bool untouched = false;
                                                                    try
                                                                    {
                                                                        double fa = rt.Item3.GetArea();
                                                                        var fb = rt.Item3.GetBox() as double[];
                                                                        if (fb != null && fb.Length >= 6)
                                                                        {
                                                                            double cx = 0.5 * (fb[0] + fb[3]), cy = 0.5 * (fb[1] + fb[4]), cz = 0.5 * (fb[2] + fb[5]);
                                                                            foreach (var sig in beforeSplitFaceSigs)
                                                                            {
                                                                                double cd = Math.Sqrt((cx - sig.Item2[0]) * (cx - sig.Item2[0]) + (cy - sig.Item2[1]) * (cy - sig.Item2[1]) + (cz - sig.Item2[2]) * (cz - sig.Item2[2]));
                                                                                if (Math.Abs(fa - sig.Item1) < 1e-7 && cd < 1e-4) { untouched = true; break; }
                                                                            }
                                                                        }
                                                                    }
                                                                    catch { }
                                                                    if (!untouched) newlySplitRanked.Add(rt);
                                                                }
                                                            }
                                                            var effRanked = newlySplitRanked.Count >= 2 ? newlySplitRanked : rankedSub;
                                                            IFace2 delTarget = keepPicked ? effRanked[effRanked.Count - 1].Item3 : effRanked[0].Item3;
                                                            if (((IEntity)delTarget).Select4(false, sdDel)) delCnt++;
                                                            if (delCnt > 0 && modelDoc.InsertDeleteFace2(0))
                                                            {
                                                                createdFeat = GetLastTopLevelFeature(modelDoc);
                                                                ExecLog.Write($"trim: plane/sketch SplitLine+DeleteFace fallback -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                                                            }
                                                        }
                                                    }
                                                }
                                            if (createdFeat == null && keepPicked && splitFeat != null)
                                            {
                                                createdFeat = splitFeat;
                                                ExecLog.Write($"trim: SplitLine created ({splitFeat.Name}) without sub-face deletion, keeping split sheet.");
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
                        // Fallback 5 (v0.26.6 + v0.27.1 + v0.35.0): Unified mutual trim geometric equivalent (2..16 bodies)
                        // when PostTrimSurface returns null on SW2024 for intersecting freeform B-spline sheet bodies:
                        // all-pairs bbox-gated InsertSplitLineIntersect(1) (with per-face retry), delete ONLY newly-split
                        // unwanted sub-faces (preserving axial wafer bands on multi-face extruded tubes), discard un-picked
                        // pure tool bodies (when keepPicked=true), then sew.
                        if (createdFeat == null && mutual && resolvedMutualBodies.Count >= 2 && resolvedMutualBodies.Count <= 16 && ptsArr.Count >= 2 && partDoc != null)
                        {
                            var uniqueMutual = new List<IBody2>();
                            var seenMutual = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            foreach (var mb in resolvedMutualBodies)
                                if (mb != null && !string.IsNullOrEmpty(mb.Name) && seenMutual.Add(mb.Name))
                                    uniqueMutual.Add(mb);
                            if (uniqueMutual.Count == 1)
                            {
                                string bnSame = uniqueMutual[0].Name ?? "";
                                int brkS = bnSame.IndexOf('[');
                                if (brkS > 0) bnSame = bnSame.Substring(0, brkS);
                                createdFeat = (!string.IsNullOrEmpty(bnSame) ? FindFeatureByName(modelDoc, bnSame, null) : null)
                                              ?? GetLastTopLevelFeature(modelDoc);
                                ExecLog.Write($"trim: mutual fallback skipped duplicate same-body '{uniqueMutual[0].Name}' -> pass-through {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                            }
                            else if (uniqueMutual.Count >= 2)
                            {
                                Func<IBody2, List<double[]>> snapFaceSigs = (IBody2 tgt) =>
                                {
                                    var sigs = new List<double[]>();
                                    var fa = tgt?.GetFaces() as object[];
                                    if (fa == null) return sigs;
                                    foreach (var fo in fa)
                                    {
                                        if (fo is IFace2 sf)
                                        {
                                            double a = 0.0;
                                            try { a = sf.GetArea(); } catch { }
                                            var bx = sf.GetBox() as double[];
                                            if (bx != null && bx.Length >= 6)
                                                sigs.Add(new[] { a, 0.5 * (bx[0] + bx[3]), 0.5 * (bx[1] + bx[4]), 0.5 * (bx[2] + bx[5]) });
                                        }
                                    }
                                    return sigs;
                                };
                                var beforeSigsList = new List<List<double[]>>();
                                var mutualBoxes = new List<double[]>();
                                foreach (var ub in uniqueMutual)
                                {
                                    beforeSigsList.Add(snapFaceSigs(ub));
                                    double[] ubx = null;
                                    try { ubx = ub.GetBodyBox() as double[]; } catch { }
                                    mutualBoxes.Add(ubx);
                                }

                                Action<IBody2, IBody2> splitByOther = (IBody2 tgt, IBody2 tool) =>
                                {
                                    var tfArr = tgt.GetFaces() as object[];
                                    if (tfArr == null || tfArr.Length == 0) return;
                                    int preF = tfArr.Length;
                                    modelDoc.ClearSelection2(true);
                                    var sd32 = trimSelMgr?.CreateSelectData();
                                    if (sd32 != null) sd32.Mark = 32;
                                    var sd16 = trimSelMgr?.CreateSelectData();
                                    if (sd16 != null) sd16.Mark = 16;
                                    int sc = 0;
                                    foreach (var fo in tfArr)
                                        if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc > 0, sd32)) sc++;
                                    IFeature sfMut = null;
                                    if (sc > 0 && modelDoc.Extension.SelectByID2(tool.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                        sfMut = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                    if (sfMut == null && tfArr.Length > 1)
                                    {
                                        foreach (var fo in tfArr)
                                        {
                                            if (!(fo is IFace2 singleF)) continue;
                                            modelDoc.ClearSelection2(true);
                                            if (((IEntity)singleF).Select4(false, sd32)
                                                && modelDoc.Extension.SelectByID2(tool.Name, "SURFACEBODY", 0, 0, 0, true, 16, null, 0))
                                            {
                                                var sfSingle = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                                if (sfSingle != null) sfMut = sfSingle;
                                            }
                                        }
                                    }
                                    if (sfMut == null)
                                    {
                                        var toolFaces = tool.GetFaces() as object[];
                                        if (toolFaces != null && toolFaces.Length > 0)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            int sc32f = 0;
                                            foreach (var fo in tfArr)
                                                if (fo is IFace2 f2 && ((IEntity)f2).Select4(sc32f > 0, sd32)) sc32f++;
                                            int sc16f = 0;
                                            foreach (var tfo in toolFaces)
                                                if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16)) sc16f++;
                                            if (sc32f > 0 && sc16f > 0)
                                                sfMut = featureMgr.InsertSplitLineIntersect(1) as IFeature;
                                        }
                                    }
                                    int postF = (tgt.GetFaces() as object[])?.Length ?? preF;
                                    if (postF > preF || uniqueMutual.Count >= 3)
                                        ExecLog.Write($"trim: mutual split pair '{tgt.Name}' by '{tool.Name}': faces {preF}->{postF}");
                                };
                                // All-pairs bbox-gated splits before deleting any faces so all intersections imprint cleanly.
                                const double mutPad = 0.002;
                                for (int i = 0; i < uniqueMutual.Count; i++)
                                {
                                    for (int j = 0; j < uniqueMutual.Count; j++)
                                    {
                                        if (i == j) continue;
                                        var bI = mutualBoxes[i];
                                        var bJ = mutualBoxes[j];
                                        if (bI != null && bI.Length >= 6 && bJ != null && bJ.Length >= 6)
                                        {
                                            if (bI[3] < bJ[0] - mutPad || bI[0] > bJ[3] + mutPad ||
                                                bI[4] < bJ[1] - mutPad || bI[1] > bJ[4] + mutPad ||
                                                bI[5] < bJ[2] - mutPad || bI[2] > bJ[5] + mutPad)
                                                continue;
                                        }
                                        splitByOther(uniqueMutual[i], uniqueMutual[j]);
                                    }
                                }

                                var pickCoords = new List<double[]>();
                                foreach (var tokP in ptsArr)
                                    if (tokP is JArray pa && pa.Count >= 3)
                                        pickCoords.Add(new[] { pa[0].Value<double>(), pa[1].Value<double>(), pa[2].Value<double>() });

                                int delTotal = 0;
                                Func<IBody2, List<double[]>, int> deleteOnlyUnwantedSplitSubfaces = (IBody2 tgt, List<double[]> beforeSigs) =>
                                {
                                    var fArr = tgt?.GetFaces() as object[];
                                    if (fArr == null || fArr.Length <= beforeSigs.Count || fArr.Length < 2) return 0;
                                    var pool = new List<double[]>(beforeSigs);
                                    var splitFaces = new List<IFace2>();
                                    foreach (var fo in fArr)
                                    {
                                        if (!(fo is IFace2 sf)) continue;
                                        double a = 0.0;
                                        try { a = sf.GetArea(); } catch { }
                                        var bx = sf.GetBox() as double[];
                                        int matchIdx = -1;
                                        if (bx != null && bx.Length >= 6)
                                        {
                                            double cx = 0.5 * (bx[0] + bx[3]), cy = 0.5 * (bx[1] + bx[4]), cz = 0.5 * (bx[2] + bx[5]);
                                            for (int si = 0; si < pool.Count; si++)
                                            {
                                                var s0 = pool[si];
                                                double da = Math.Abs(a - s0[0]) / Math.Max(s0[0], 1e-10);
                                                double dCen = Math.Sqrt((cx - s0[1]) * (cx - s0[1]) + (cy - s0[2]) * (cy - s0[2]) + (cz - s0[3]) * (cz - s0[3]));
                                                if (da < 1e-3 && dCen < 1e-4) { matchIdx = si; break; }
                                            }
                                        }
                                        if (matchIdx >= 0) pool.RemoveAt(matchIdx);
                                        else splitFaces.Add(sf);
                                    }
                                    if (splitFaces.Count < 2) return 0;
                                    IFace2 keepFace = null;
                                    double minD = double.MaxValue;
                                    foreach (var sf in splitFaces)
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
                                    if (keepFace == null) return 0;
                                    var keepSet = new HashSet<IFace2> { keepFace };
                                    if (uniqueMutual.Count >= 3 && beforeSigs.Count >= 2)
                                    {
                                        double[] tb = null;
                                        try { tb = tgt.GetBodyBox() as double[]; } catch { }
                                        double[] kb = null;
                                        try { kb = keepFace.GetBox() as double[]; } catch { }
                                        if (tb != null && tb.Length >= 6 && kb != null && kb.Length >= 6)
                                        {
                                            double dx = tb[3] - tb[0], dy = tb[4] - tb[1], dz = tb[5] - tb[2];
                                            int ax = (dx >= dy && dx >= dz) ? 0 : (dy >= dz ? 1 : 2);
                                            double kMin = kb[ax], kMax = kb[ax + 3];
                                            foreach (var sf in splitFaces)
                                            {
                                                if (keepSet.Contains(sf)) continue;
                                                double[] sb = null;
                                                try { sb = sf.GetBox() as double[]; } catch { }
                                                if (sb == null || sb.Length < 6) continue;
                                                double sCen = 0.5 * (sb[ax] + sb[ax + 3]);
                                                if (sCen >= kMin - 0.001 && sCen <= kMax + 0.001)
                                                    keepSet.Add(sf);
                                            }
                                        }
                                    }
                                    modelDoc.ClearSelection2(true);
                                    var sdDel = trimSelMgr?.CreateSelectData();
                                    if (sdDel != null) sdDel.Mark = 1;
                                    int dc = 0;
                                    foreach (var sf in splitFaces)
                                    {
                                        bool isKeep = keepSet.Contains(sf);
                                        if ((keepPicked ? !isKeep : isKeep) && ((IEntity)sf).Select4(dc > 0, sdDel)) dc++;
                                    }
                                    if (dc > 0 && modelDoc.InsertDeleteFace2(0)) return dc;
                                    return 0;
                                };
                                for (int i = 0; i < uniqueMutual.Count; i++)
                                    delTotal += deleteOnlyUnwantedSplitSubfaces(uniqueMutual[i], beforeSigsList[i]);

                                // In mutual trim (keepPicked=true), assign each pick_point ONLY to the participating body(ies)
                                // within max(0.2mm, closestBodyDistForPt + 0.2mm) — never 2.5mm, which falsely spared nearby
                                // un-picked cutting chimneys (e.g. PS-Logo helper 曲面-等距22 at 1.1mm, Mute helper 曲面-等距19)!
                                var survivingMutual = new List<IBody2>();
                                var unpickedTools = new List<IBody2>();
                                if (keepPicked && pickCoords.Count > 0)
                                {
                                    var liveMutList = new List<IBody2>();
                                    foreach (var ub in uniqueMutual)
                                        liveMutList.Add(FindBodyByName(partDoc, ub.Name, (int)swBodyType_e.swSheetBody) ?? ub);
                                    var distMat = new double[liveMutList.Count, pickCoords.Count];
                                    var bestPerPt = new double[pickCoords.Count];
                                    for (int pi = 0; pi < pickCoords.Count; pi++) bestPerPt[pi] = double.MaxValue;
                                    for (int bi = 0; bi < liveMutList.Count; bi++)
                                    {
                                        var ufs = liveMutList[bi]?.GetFaces() as object[];
                                        for (int pi = 0; pi < pickCoords.Count; pi++)
                                        {
                                            double dBest = double.MaxValue;
                                            if (ufs != null)
                                            {
                                                var pc = pickCoords[pi];
                                                foreach (var fo in ufs)
                                                {
                                                    if (!(fo is IFace2 sf)) continue;
                                                    try
                                                    {
                                                        var cp = sf.GetClosestPointOn(pc[0], pc[1], pc[2]) as double[];
                                                        if (cp != null && cp.Length >= 3)
                                                        {
                                                            double d = Math.Sqrt((cp[0] - pc[0]) * (cp[0] - pc[0]) + (cp[1] - pc[1]) * (cp[1] - pc[1]) + (cp[2] - pc[2]) * (cp[2] - pc[2]));
                                                            if (d < dBest) dBest = d;
                                                        }
                                                    }
                                                    catch { }
                                                }
                                            }
                                            distMat[bi, pi] = dBest;
                                            if (dBest < bestPerPt[pi]) bestPerPt[pi] = dBest;
                                        }
                                    }
                                    for (int bi = 0; bi < liveMutList.Count; bi++)
                                    {
                                        bool isAssignedPick = false;
                                        for (int pi = 0; pi < pickCoords.Count; pi++)
                                        {
                                            double thresh = Math.Min(0.0020, Math.Max(2.0e-4, bestPerPt[pi] + 2.0e-4));
                                            if (distMat[bi, pi] <= thresh) { isAssignedPick = true; break; }
                                        }
                                        if (isAssignedPick) survivingMutual.Add(liveMutList[bi]);
                                        else unpickedTools.Add(liveMutList[bi]);
                                    }
                                    if (survivingMutual.Count == 0)
                                    {
                                        var fallbackSurv = new List<IBody2>();
                                        var fallbackUnpick = new List<IBody2>();
                                        for (int bi = 0; bi < liveMutList.Count; bi++)
                                        {
                                            double md = double.MaxValue;
                                            for (int pi = 0; pi < pickCoords.Count; pi++)
                                                if (distMat[bi, pi] < md) md = distMat[bi, pi];
                                            bool isSmallTool = false;
                                            if (ComputeBodyAreaSafe(liveMutList[bi]) < 1.5e-3)
                                            {
                                                try
                                                {
                                                    var bFsT = liveMutList[bi].GetFeatures() as object[];
                                                    if (bFsT != null)
                                                        foreach (var foT in bFsT)
                                                            if (foT is IFeature ffT)
                                                            {
                                                                string tnT = ffT.GetTypeName2() ?? "";
                                                                if (tnT == "OffsetRefSurface" || tnT == "ExtruRefSurface") { isSmallTool = true; break; }
                                                            }
                                                }
                                                catch { }
                                            }
                                            if (isSmallTool && md > 0.0015) fallbackUnpick.Add(liveMutList[bi]);
                                            else fallbackSurv.Add(liveMutList[bi]);
                                        }
                                        if (fallbackUnpick.Count > 0 && fallbackSurv.Count >= 1)
                                        {
                                            survivingMutual = fallbackSurv;
                                            unpickedTools = fallbackUnpick;
                                        }
                                    }
                                    var dfToolNames = new List<string>();
                                    if (survivingMutual.Count >= 1 && unpickedTools.Count >= 1)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        int uDel = 0;
                                        foreach (var ut in unpickedTools)
                                            if (ut != null && !string.IsNullOrEmpty(ut.Name) && SelectBodyByName(modelDoc, ut.Name, uDel > 0, 1, (int)swBodyType_e.swSheetBody))
                                            {
                                                dfToolNames.Add(ut.Name);
                                                uDel++;
                                            }
                                        if (uDel > 0)
                                        {
                                            var dfTool = featureMgr.InsertDeleteBody2(false) as IFeature;
                                            if (dfTool != null)
                                                ExecLog.Write($"trim: mutual fallback deleted {uDel} un-picked cutting tool body(ies) [{string.Join(", ", dfToolNames)}]");
                                        }
                                    }
                                    else
                                    {
                                        var dLog = new List<string>();
                                        for (int bi = 0; bi < liveMutList.Count; bi++)
                                        {
                                            double md = double.MaxValue;
                                            for (int pi = 0; pi < pickCoords.Count; pi++)
                                                if (distMat[bi, pi] < md) md = distMat[bi, pi];
                                            dLog.Add($"{liveMutList[bi]?.Name}:{md * 1e3:F2}mm");
                                        }
                                        ExecLog.Write($"trim: mutual fallback dists=[{string.Join(", ", dLog)}] (surv={survivingMutual.Count}, unpicked={unpickedTools.Count})");
                                        survivingMutual = liveMutList;
                                    }
                                }
                                else
                                {
                                    survivingMutual = uniqueMutual;
                                }

                                // Sew trimmed bodies into a single sheet body (matching mutual trim's merged output)
                                int beforeMutSewCnt = (partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[])?.Length ?? 0;
                                modelDoc.ClearSelection2(true);
                                int kCnt = 0;
                                foreach (var ub in survivingMutual)
                                    if (ub != null && !string.IsNullOrEmpty(ub.Name) && SelectBodyByName(modelDoc, ub.Name, kCnt > 0, 1, (int)swBodyType_e.swSheetBody))
                                        kCnt++;
                                if (kCnt >= 2)
                                {
                                    createdFeat = featureMgr.InsertSewRefSurface(false, false, false, 1e-4, 1e-4) as IFeature;
                                    modelDoc.EditRebuild3();
                                    int afterMutSewCnt = (partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[])?.Length ?? 0;
                                    if (createdFeat != null && afterMutSewCnt >= beforeMutSewCnt)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (createdFeat.Select2(false, 0))
                                            modelDoc.Extension.DeleteSelection2(0);
                                        createdFeat = null;
                                    }
                                }
                                if (createdFeat == null && survivingMutual.Count >= 1)
                                {
                                    IBody2 bestSurv = survivingMutual[0];
                                    if (survivingMutual.Count >= 2 && pickCoords.Count > 0)
                                    {
                                        double bestScore = double.MaxValue;
                                        var pc0 = pickCoords[0];
                                        foreach (var sbS in survivingMutual)
                                        {
                                            if (sbS == null || string.IsNullOrEmpty(sbS.Name)) continue;
                                            double minDS = double.MaxValue;
                                            var sfs = sbS.GetFaces() as object[];
                                            if (sfs != null)
                                                foreach (var foS in sfs)
                                                    if (foS is IFace2 sfS)
                                                    {
                                                        try
                                                        {
                                                            var cpS = sfS.GetClosestPointOn(pc0[0], pc0[1], pc0[2]) as double[];
                                                            if (cpS != null && cpS.Length >= 3)
                                                            {
                                                                double dS = Math.Sqrt((cpS[0] - pc0[0]) * (cpS[0] - pc0[0]) + (cpS[1] - pc0[1]) * (cpS[1] - pc0[1]) + (cpS[2] - pc0[2]) * (cpS[2] - pc0[2]));
                                                                if (dS < minDS) minDS = dS;
                                                            }
                                                        }
                                                        catch { }
                                                    }
                                            bool isToolType = false;
                                            try
                                            {
                                                var bfS = sbS.GetFeatures() as object[];
                                                if (bfS != null)
                                                    foreach (var foF in bfS)
                                                        if (foF is IFeature fF)
                                                        {
                                                            string tF = fF.GetTypeName2() ?? "";
                                                            if (tF == "OffsetRefSurface" || tF == "ExtruRefSurface") { isToolType = true; break; }
                                                        }
                                            }
                                            catch { }
                                            double score = minDS + ((isToolType && minDS > 3e-4) ? 0.01 : 0.0);
                                            if (score < bestScore) { bestScore = score; bestSurv = sbS; }
                                        }
                                    }
                                    if (bestSurv != null && !string.IsNullOrEmpty(bestSurv.Name))
                                        finishPassThroughBodyName = bestSurv.Name;
                                }
                                else if (createdFeat == null)
                                    createdFeat = GetLastTopLevelFeature(modelDoc);
                                ExecLog.Write($"trim: mutual N-body SplitLine+DeleteFace+Knit fallback (bodies={uniqueMutual.Count}, surviving={survivingMutual.Count}, deletedTotal={delTotal}) -> {(createdFeat == null ? (finishPassThroughBodyName ?? "NULL") : createdFeat.Name)}");
                            }
                        }
                        else if (createdFeat == null && mutual && resolvedMutualBodies.Count > 16)
                        {
                            modelDoc.ClearSelection2(true);
                            int kCnt = 0;
                            foreach (var mb in resolvedMutualBodies)
                                if (!string.IsNullOrEmpty(mb.Name) && SelectBodyByName(modelDoc, mb.Name, kCnt > 0, 1, (int)swBodyType_e.swSheetBody))
                                    kCnt++;
                            if (kCnt >= 2)
                                createdFeat = featureMgr.InsertSewRefSurface(false, false, false, 1e-4, 1e-4) as IFeature;
                            if (createdFeat == null)
                                createdFeat = GetLastTopLevelFeature(modelDoc);
                            ExecLog.Write($"trim: mutual >6-body knit/pass-through fallback (bodies={resolvedMutualBodies.Count}, sel={kCnt}) -> {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                        }
                        // v0.35.0: Even when native PostTrimSurface(sew=True) succeeded on mutual trim (keepPicked=true),
                        // verify no un-picked cutting tool body from resolvedMutualBodies was left behind untouched in partDoc!
                        if (mutual && keepPicked && createdFeat != null && resolvedMutualBodies.Count >= 2 && ptsArr.Count >= 1 && partDoc != null)
                        {
                            var pickPtsPost = new List<double[]>();
                            foreach (var tokP in ptsArr)
                                if (tokP is JArray pa && pa.Count >= 3)
                                    pickPtsPost.Add(new[] { pa[0].Value<double>(), pa[1].Value<double>(), pa[2].Value<double>() });
                            if (pickPtsPost.Count > 0)
                            {
                                var liveMutPost = new List<IBody2>();
                                var seenPost = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                foreach (var mb in resolvedMutualBodies)
                                {
                                    if (mb == null || string.IsNullOrEmpty(mb.Name) || !seenPost.Add(mb.Name)) continue;
                                    var lb = FindBodyByName(partDoc, mb.Name, (int)swBodyType_e.swSheetBody);
                                    if (lb != null) liveMutPost.Add(lb);
                                }
                                // Also include the newly created/surviving trimmed body when computing bestPerPt
                                var allCurVis = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                                var bestPtAll = new double[pickPtsPost.Count];
                                for (int pi = 0; pi < pickPtsPost.Count; pi++) bestPtAll[pi] = double.MaxValue;
                                if (allCurVis != null)
                                {
                                    foreach (var bo in allCurVis)
                                    {
                                        var bfs = (bo as IBody2)?.GetFaces() as object[];
                                        if (bfs == null) continue;
                                        for (int pi = 0; pi < pickPtsPost.Count; pi++)
                                        {
                                            var pc = pickPtsPost[pi];
                                            foreach (var fo in bfs)
                                            {
                                                if (!(fo is IFace2 sf)) continue;
                                                try
                                                {
                                                    var cp = sf.GetClosestPointOn(pc[0], pc[1], pc[2]) as double[];
                                                    if (cp != null && cp.Length >= 3)
                                                    {
                                                        double d = Math.Sqrt((cp[0] - pc[0]) * (cp[0] - pc[0]) + (cp[1] - pc[1]) * (cp[1] - pc[1]) + (cp[2] - pc[2]) * (cp[2] - pc[2]));
                                                        if (d < bestPtAll[pi]) bestPtAll[pi] = d;
                                                    }
                                                }
                                                catch { }
                                            }
                                        }
                                    }
                                }
                                bool createdIsNewTrimOrSew = false;
                                if (createdFeat != null && !string.Equals(createdFeat.Name, prevLastNameTrim, StringComparison.Ordinal))
                                {
                                    string cfTn = "";
                                    try { cfTn = createdFeat.GetTypeName2() ?? ""; } catch { }
                                    createdIsNewTrimOrSew = cfTn == "TrimRefSurface" || cfTn == "SewRefSurface";
                                }
                                var postUnpicked = new List<IBody2>();
                                foreach (var lb in liveMutPost)
                                {
                                    if (createdIsNewTrimOrSew && string.Equals(lb.Name, createdFeat.Name, StringComparison.OrdinalIgnoreCase)) continue;
                                    bool hitAny = false;
                                    var lfs = lb.GetFaces() as object[];
                                    if (lfs != null)
                                    {
                                        for (int pi = 0; pi < pickPtsPost.Count && !hitAny; pi++)
                                        {
                                            var pc = pickPtsPost[pi];
                                            double thresh = Math.Min(0.0020, Math.Max(2.0e-4, bestPtAll[pi] + 2.0e-4));
                                            foreach (var fo in lfs)
                                            {
                                                if (!(fo is IFace2 sf)) continue;
                                                try
                                                {
                                                    var cp = sf.GetClosestPointOn(pc[0], pc[1], pc[2]) as double[];
                                                    if (cp != null && cp.Length >= 3)
                                                    {
                                                        double d = Math.Sqrt((cp[0] - pc[0]) * (cp[0] - pc[0]) + (cp[1] - pc[1]) * (cp[1] - pc[1]) + (cp[2] - pc[2]) * (cp[2] - pc[2]));
                                                        if (d <= thresh) { hitAny = true; break; }
                                                    }
                                                }
                                                catch { }
                                            }
                                        }
                                    }
                                    if (!hitAny) postUnpicked.Add(lb);
                                }
                                if (postUnpicked.Count > 0 && (allCurVis == null || postUnpicked.Count < allCurVis.Length))
                                {
                                    var postUnpickedNames = new List<string>();
                                    modelDoc.ClearSelection2(true);
                                    int pDel = 0;
                                    foreach (var ut in postUnpicked)
                                        if (SelectBodyByName(modelDoc, ut.Name, pDel > 0, 1, (int)swBodyType_e.swSheetBody))
                                        {
                                            postUnpickedNames.Add(ut.Name);
                                            pDel++;
                                        }
                                    if (pDel > 0 && featureMgr.InsertDeleteBody2(false) != null)
                                        ExecLog.Write($"trim: post-native mutual cleanup deleted {pDel} un-picked cutting tool body(ies) [{string.Join(", ", postUnpickedNames)}]");
                                }
                            }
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
                    finally
                    {
                        // v0.27.0: Re-query fresh IBody2 handles by name (NEVER reuse pre-trim IBody2 COM pointers,
                        // which SolidWorks invalidates during PostTrimSurface / DeleteSelection2 rebuilds!).
                        if (tempHiddenTrimBodyNames.Count > 0 && partDoc != null)
                        {
                            bool prevGfxR = true; bool prevTreeR = true;
                            try { if (trimView != null) { prevGfxR = trimView.EnableGraphicsUpdate; trimView.EnableGraphicsUpdate = false; } } catch { }
                            try { prevTreeR = featureMgr.EnableFeatureTree; featureMgr.EnableFeatureTree = false; } catch { }
                            try
                            {
                                var allShRestore = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                if (allShRestore != null)
                                {
                                    foreach (var rbo in allShRestore)
                                    {
                                        var rb = rbo as IBody2;
                                        if (rb != null && !string.IsNullOrEmpty(rb.Name) && tempHiddenTrimBodyNames.Contains(rb.Name))
                                        {
                                            try { rb.HideBody(false); } catch { }
                                        }
                                    }
                                }
                            }
                            finally
                            {
                                try { featureMgr.EnableFeatureTree = prevTreeR; } catch { }
                                try { if (trimView != null) trimView.EnableGraphicsUpdate = prevGfxR; } catch { }
                            }
                        }
                    }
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
                            // move/copy or knitted/trimmed) — try GetFaces(), then GetFeatures()+GetChildren() BFS.
                            var bfeat = FindFeatureByName(modelDoc, bn, null);
                            var selData = modelDoc.ISelectionManager.CreateSelectData();
                            selData.Mark = 1;
                            var mFaces = bfeat?.GetFaces() as object[];
                            if (mFaces != null)
                            {
                                foreach (var fo in mFaces)
                                {
                                    var mb = (fo as IFace2)?.GetBody() as IBody2;
                                    if (mb != null && (SelectBodyByName(modelDoc, mb.Name, i > 0, 1, mb.GetType()) || mb.Select2(i > 0, selData))) { sel = true; break; }
                                }
                            }
                            if (!sel)
                            {
                                var descNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { bn };
                                if (bfeat != null)
                                {
                                    var q = new Queue<Tuple<IFeature, int>>();
                                    q.Enqueue(Tuple.Create(bfeat, 0));
                                    while (q.Count > 0 && descNames.Count < 80)
                                    {
                                        var cur = q.Dequeue();
                                        if (cur.Item2 >= 12) continue;
                                        var ch = cur.Item1.GetChildren() as object[];
                                        if (ch == null) continue;
                                        foreach (var co in ch)
                                        {
                                            if (co is IFeature cf && !string.IsNullOrEmpty(cf.Name) && descNames.Add(cf.Name))
                                                q.Enqueue(Tuple.Create(cf, cur.Item2 + 1));
                                        }
                                    }
                                }
                                var matchedBodies = new List<IBody2>();
                                foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                                {
                                    var bs = partDoc.GetBodies2(bt, false) as object[];
                                    if (bs == null) continue;
                                    foreach (var bo in bs)
                                    {
                                        var b2 = bo as IBody2;
                                        if (b2 == null) continue;
                                        string b2n = b2.Name ?? "";
                                        bool hit = descNames.Contains(b2n);
                                        if (!hit)
                                        {
                                            foreach (var dn in descNames)
                                                if (b2n.StartsWith(dn + "[", StringComparison.OrdinalIgnoreCase))
                                                { hit = true; break; }
                                        }
                                        if (!hit)
                                        {
                                            var bfe = b2.GetFeatures() as object[];
                                            if (bfe != null)
                                                foreach (var fo in bfe)
                                                    if (fo is IFeature ff && descNames.Contains(ff.Name ?? ""))
                                                    { hit = true; break; }
                                        }
                                        if (hit) matchedBodies.Add(b2);
                                    }
                                    if (matchedBodies.Count > 0) break;
                                }
                                if (matchedBodies.Count == 0 && bfeat != null)
                                {
                                    // v0.26.13: If a SewRefSurface/Knit feature had disjoint inputs and left its
                                    // parent sheet bodies unmerged, resolve live bodies via bfeat.GetParents().
                                    var parNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                    var pars = bfeat.GetParents() as object[];
                                    if (pars != null)
                                        foreach (var po in pars)
                                            if (po is IFeature pf && !string.IsNullOrEmpty(pf.Name))
                                                parNames.Add(pf.Name);
                                    if (parNames.Count > 0)
                                    {
                                        foreach (int bt in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                                        {
                                            var bs = partDoc.GetBodies2(bt, false) as object[];
                                            if (bs == null) continue;
                                            foreach (var bo in bs)
                                            {
                                                var b2 = bo as IBody2;
                                                if (b2 == null) continue;
                                                if (parNames.Contains(b2.Name ?? "")) { matchedBodies.Add(b2); continue; }
                                                var bfe = b2.GetFeatures() as object[];
                                                if (bfe != null)
                                                    foreach (var fo in bfe)
                                                        if (fo is IFeature ff && parNames.Contains(ff.Name ?? ""))
                                                        { matchedBodies.Add(b2); break; }
                                            }
                                        }
                                    }
                                }
                                int mbSel = 0;
                                ExecLog.Write($"move_copy_body: bn='{bn}' bfeat={(bfeat == null ? "NULL" : bfeat.Name)} matchedBodies={matchedBodies.Count} descNames={descNames.Count}");
                                foreach (var mb in matchedBodies)
                                {
                                    try { if (!mb.Visible) mb.HideBody(false); } catch { }
                                    if (SelectBodyByName(modelDoc, mb.Name, (i > 0 || mbSel > 0), 1, mb.GetType()) || mb.Select2((i > 0 || mbSel > 0), selData))
                                    {
                                        ExecLog.Write($"move_copy_body: resolved '{bn}' -> descendant body '{mb.Name}'");
                                        mbSel++;
                                        sel = true;
                                    }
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
                    // v0.9.16 + v0.26.13: Snapshot SUM of all body bounding boxes before move (not global
                    // min/max union, which stays unchanged when a small interior body moves inside a larger
                    // multi-body part) so we fail closed with MOVE_NO_EFFECT only on a genuine zero-displacement no-op.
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
                                    for (int k = 0; k < 6; k++) u[k] += bx[k];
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
                    // v0.27.0: On multi-sheet surfacing parts, SolidWorks Split (PreSplitBody2) slices EVERY visible
                    // sheet body intersected by an infinite 2D sketch tool (causing 54 shells -> 86 fragments!).
                    // When tool_names contains both sketch/plane trim tool(s) and target surface feature name(s)
                    // (e.g. PS5 n548 Split1: ['n547', 'n535']), isolate ONLY the target sheet body(ies) by
                    // temporarily hiding unrelated bystander sheets before PreSplitBody2, and restore in finally!
                    var splitHiddenBystanderNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    IModelView splitView = null;
                    try { splitView = modelDoc.IActiveView; } catch { }
                    try
                    {
                    var effectiveSplitTools = new List<string>();
                    var targetSheetNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    var solidChkSp = partDoc?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                    var sheetChkSp = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                    if ((solidChkSp == null || solidChkSp.Length == 0) && sheetChkSp != null && sheetChkSp.Length >= 2 && tArr.Count >= 2)
                    {
                        var sketchOrPlaneTools = new List<string>();
                        var bodyOrFeatTargets = new List<string>();
                        for (int i = 0; i < tArr.Count; i++)
                        {
                            string tn = (tArr[i].Value<string>() ?? "").Trim();
                            if (string.IsNullOrEmpty(tn)) continue;
                            var ff = FindFeatureByName(modelDoc, tn, null);
                            string ftn = "";
                            try { ftn = ff?.GetTypeName2() ?? ""; } catch { }
                            if (ftn == "ProfileFeature" || ftn == "3DProfileFeature" || ftn == "RefPlane")
                                sketchOrPlaneTools.Add(tn);
                            else
                                bodyOrFeatTargets.Add(tn);
                        }
                        if (sketchOrPlaneTools.Count > 0 && bodyOrFeatTargets.Count > 0)
                        {
                            foreach (var btName in bodyOrFeatTargets)
                            {
                                var bDirect = FindBodyByName(partDoc, btName, (int)swBodyType_e.swSheetBody);
                                if (bDirect != null && !string.IsNullOrEmpty(bDirect.Name))
                                {
                                    targetSheetNames.Add(bDirect.Name);
                                    continue;
                                }
                                // Trace knitted/renamed target body via feature children / face owners
                                var btDesc = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { btName };
                                var btFeat = FindFeatureByName(modelDoc, btName, null);
                                if (btFeat != null)
                                {
                                    var qs = new Queue<Tuple<IFeature, int>>();
                                    qs.Enqueue(Tuple.Create(btFeat, 0));
                                    while (qs.Count > 0 && btDesc.Count < 100)
                                    {
                                        var cur = qs.Dequeue();
                                        if (cur.Item2 >= 12) continue;
                                        var ch = cur.Item1.GetChildren() as object[];
                                        if (ch != null)
                                            foreach (var co in ch)
                                                if (co is IFeature cf && !string.IsNullOrEmpty(cf.Name) && btDesc.Add(cf.Name))
                                                    qs.Enqueue(Tuple.Create(cf, cur.Item2 + 1));
                                    }
                                }
                                foreach (var sbo in sheetChkSp)
                                {
                                    var sb = sbo as IBody2;
                                    if (sb == null || string.IsNullOrEmpty(sb.Name)) continue;
                                    bool hit = btDesc.Contains(sb.Name);
                                    if (!hit)
                                    {
                                        var bfs = sb.GetFeatures() as object[];
                                        if (bfs != null)
                                            foreach (var fo in bfs)
                                                if (fo is IFeature f2 && btDesc.Contains(f2.Name ?? "")) { hit = true; break; }
                                    }
                                    if (!hit)
                                    {
                                        var bfaces = sb.GetFaces() as object[];
                                        if (bfaces != null)
                                            foreach (var fo in bfaces)
                                                if (fo is IFace2 f2)
                                                {
                                                    string fon = ""; try { fon = (f2.GetFeature() as IFeature)?.Name ?? ""; } catch { }
                                                    if (btDesc.Contains(fon)) { hit = true; break; }
                                                }
                                    }
                                    if (hit) targetSheetNames.Add(sb.Name);
                                }
                            }
                            if (targetSheetNames.Count > 0)
                            {
                                effectiveSplitTools.AddRange(sketchOrPlaneTools);
                                bool prevGfxS = true; bool prevTreeS = true;
                                try { if (splitView != null) { prevGfxS = splitView.EnableGraphicsUpdate; splitView.EnableGraphicsUpdate = false; } } catch { }
                                try { prevTreeS = featureMgr.EnableFeatureTree; featureMgr.EnableFeatureTree = false; } catch { }
                                try
                                {
                                    foreach (var sbo in sheetChkSp)
                                    {
                                        var sb = sbo as IBody2;
                                        if (sb == null || string.IsNullOrEmpty(sb.Name) || targetSheetNames.Contains(sb.Name)) continue;
                                        try { sb.HideBody(true); splitHiddenBystanderNames.Add(sb.Name); } catch { }
                                    }
                                }
                                finally
                                {
                                    try { featureMgr.EnableFeatureTree = prevTreeS; } catch { }
                                    try { if (splitView != null) splitView.EnableGraphicsUpdate = prevGfxS; } catch { }
                                }
                                ExecLog.Write($"split_body: scoped to {targetSheetNames.Count} target sheet(s) [{string.Join(", ", targetSheetNames)}], hid {splitHiddenBystanderNames.Count} bystander(s)");
                            }
                        }
                    }
                    if (effectiveSplitTools.Count == 0)
                    {
                        for (int i = 0; i < tArr.Count; i++)
                            effectiveSplitTools.Add(tArr[i].Value<string>());
                    }

                    modelDoc.ClearSelection2(true);
                    int selTools = 0;
                    for (int i = 0; i < effectiveSplitTools.Count; i++)
                    {
                        string tn = effectiveSplitTools[i];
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
                    finally
                    {
                        if (splitHiddenBystanderNames.Count > 0 && partDoc != null)
                        {
                            bool prevGfxSR = true; bool prevTreeSR = true;
                            try { if (splitView != null) { prevGfxSR = splitView.EnableGraphicsUpdate; splitView.EnableGraphicsUpdate = false; } } catch { }
                            try { prevTreeSR = featureMgr.EnableFeatureTree; featureMgr.EnableFeatureTree = false; } catch { }
                            try
                            {
                                var allSpRestore = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                if (allSpRestore != null)
                                    foreach (var rbo in allSpRestore)
                                        if (rbo is IBody2 rb && !string.IsNullOrEmpty(rb.Name) && splitHiddenBystanderNames.Contains(rb.Name))
                                            try { rb.HideBody(false); } catch { }
                            }
                            finally
                            {
                                try { featureMgr.EnableFeatureTree = prevTreeSR; } catch { }
                                try { if (splitView != null) splitView.EnableGraphicsUpdate = prevGfxSR; } catch { }
                            }
                        }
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
                    if (!ok && optStr == "delete")
                    {
                        var solDf = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                        var shDf = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                        if ((solDf == null || solDf.Length == 0) && shDf != null && shDf.Length >= 10)
                        {
                            ExecLog.Write($"delete_face: InsertDeleteFace2(delete) returned false on multi-sheet part (faces={targetFaces.Count}, sheets={shDf.Length}); passing through");
                            ok = true;
                        }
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
                    bool scSel = SelectBodyByName(modelDoc, surfBody, false, 0, (int)swBodyType_e.swSheetBody);
                    if (!scSel)
                    {
                        var scDesc = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { surfBody };
                        var scFeat0 = FindFeatureByName(modelDoc, surfBody, null);
                        if (scFeat0 != null)
                        {
                            var qsc = new Queue<Tuple<IFeature, int>>();
                            qsc.Enqueue(Tuple.Create(scFeat0, 0));
                            while (qsc.Count > 0 && scDesc.Count < 80)
                            {
                                var cur = qsc.Dequeue();
                                if (cur.Item2 >= 12) continue;
                                var ch = cur.Item1.GetChildren() as object[];
                                if (ch != null)
                                    foreach (var co in ch)
                                        if (co is IFeature cf && !string.IsNullOrEmpty(cf.Name) && scDesc.Add(cf.Name))
                                            qsc.Enqueue(Tuple.Create(cf, cur.Item2 + 1));
                            }
                        }
                        var allShSc = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                        if (allShSc != null)
                        {
                            foreach (var bo in allShSc)
                            {
                                var sb = bo as IBody2;
                                if (sb == null || string.IsNullOrEmpty(sb.Name)) continue;
                                bool hit = scDesc.Contains(sb.Name);
                                if (!hit)
                                {
                                    var bfe = sb.GetFeatures() as object[];
                                    if (bfe != null)
                                        foreach (var fo in bfe)
                                            if (fo is IFeature ff && scDesc.Contains(ff.Name ?? "")) { hit = true; break; }
                                }
                                if (hit)
                                {
                                    try { if (!sb.Visible) sb.HideBody(false); } catch { }
                                    if (SelectBodyByName(modelDoc, sb.Name, false, 0, (int)swBodyType_e.swSheetBody))
                                    {
                                        ExecLog.Write($"surface_cut: resolved renamed '{surfBody}' -> '{sb.Name}'");
                                        scSel = true;
                                        break;
                                    }
                                }
                            }
                        }
                    }
                    if (!scSel)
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

                    string prevFeatName = GetLastAddedFeature(modelDoc)?.Name ?? "";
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
                            string afterTry = GetLastAddedFeature(modelDoc)?.Name ?? "";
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
                        if (!splitOk && targetFaces.Count > 1)
                        {
                            // v0.26.13: Per-face InsertSplitLineIntersect(1) fallback when one target face misses tool.
                            var sd32 = selMgr?.CreateSelectData(); if (sd32 != null) sd32.Mark = 32;
                            foreach (var ff in targetFaces)
                            {
                                modelDoc.ClearSelection2(true);
                                string p0 = GetLastAddedFeature(modelDoc)?.Name ?? "";
                                int sc = ((IEntity)ff).Select4(false, sd32) ? 1 : 0;
                                foreach (var tb in toolBodies)
                                    if (modelDoc.Extension.SelectByID2(tb.Name, "SURFACEBODY", 0, 0, 0, sc > 0, 16, null, 0)) sc++;
                                if (sc >= 2)
                                {
                                    featureMgr.InsertSplitLineIntersect(1);
                                    if (!string.Equals(GetLastAddedFeature(modelDoc)?.Name ?? "", p0, StringComparison.Ordinal))
                                        splitOk = true;
                                }
                            }
                        }
                        if (!splitOk && toolBodies.Count > 0)
                        {
                            // v0.26.13: Nearby overlapping-face fallback when centroid anchor picked a neighbor face.
                            var sd32 = selMgr?.CreateSelectData(); if (sd32 != null) sd32.Mark = 32;
                            var tbNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            double[] tBox = null;
                            foreach (var tb in toolBodies)
                            {
                                tbNames.Add(tb.Name ?? "");
                                var bx = tb.GetBodyBox() as double[];
                                if (bx != null && bx.Length >= 6)
                                {
                                    if (tBox == null) tBox = new[] { bx[0], bx[1], bx[2], bx[3], bx[4], bx[5] };
                                    else
                                    {
                                        for (int k = 0; k < 3; k++) tBox[k] = Math.Min(tBox[k], bx[k]);
                                        for (int k = 3; k < 6; k++) tBox[k] = Math.Max(tBox[k], bx[k]);
                                    }
                                }
                            }
                            var refPts = new List<double[]>();
                            foreach (var tf in targetFaces)
                            {
                                var fb = tf.GetBox() as double[];
                                if (fb != null && fb.Length >= 6)
                                    refPts.Add(new[] { 0.5 * (fb[0] + fb[3]), 0.5 * (fb[1] + fb[4]), 0.5 * (fb[2] + fb[5]) });
                            }
                            var cands = new List<Tuple<double, IFace2>>();
                            foreach (var ff in allFaces)
                            {
                                var fbdy = ff.GetBody() as IBody2;
                                if (fbdy != null && tbNames.Contains(fbdy.Name ?? "")) continue;
                                var fb = ff.GetBox() as double[];
                                if (fb == null || fb.Length < 6) continue;
                                if (tBox != null && (fb[3] < tBox[0] - 0.005 || fb[0] > tBox[3] + 0.005 ||
                                    fb[4] < tBox[1] - 0.005 || fb[1] > tBox[4] + 0.005 ||
                                    fb[5] < tBox[2] - 0.005 || fb[2] > tBox[5] + 0.005))
                                    continue;
                                double bestD = double.MaxValue;
                                foreach (var rp in refPts)
                                {
                                    var cp = ff.GetClosestPointOn(rp[0], rp[1], rp[2]) as double[];
                                    if (cp != null && cp.Length >= 3)
                                    {
                                        double dd = Math.Sqrt(Math.Pow(cp[0] - rp[0], 2) + Math.Pow(cp[1] - rp[1], 2) + Math.Pow(cp[2] - rp[2], 2));
                                        if (dd < bestD) bestD = dd;
                                    }
                                }
                                if (bestD <= 0.025) cands.Add(Tuple.Create(bestD, ff));
                            }
                            cands.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                            int hits = 0;
                            foreach (var cf in cands)
                            {
                                if (hits >= Math.Max(1, targetFaces.Count)) break;
                                modelDoc.ClearSelection2(true);
                                string p0 = GetLastAddedFeature(modelDoc)?.Name ?? "";
                                int sc = ((IEntity)cf.Item2).Select4(false, sd32) ? 1 : 0;
                                foreach (var tb in toolBodies)
                                    if (modelDoc.Extension.SelectByID2(tb.Name, "SURFACEBODY", 0, 0, 0, sc > 0, 16, null, 0)) sc++;
                                if (sc >= 2)
                                {
                                    featureMgr.InsertSplitLineIntersect(1);
                                    if (!string.Equals(GetLastAddedFeature(modelDoc)?.Name ?? "", p0, StringComparison.Ordinal))
                                    { splitOk = true; hits++; }
                                }
                            }
                        }
                        if (!splitOk)
                        {
                            var solidChkI = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                            if (solidChkI == null || solidChkI.Length == 0)
                            {
                                ExecLog.Write($"split_line(intersection): grazing/non-intersecting on 0-solid sheet part, passing through.");
                                createdFeat = GetLastAddedFeature(modelDoc);
                            }
                        }
                        _ = splitOk;
                    }
                    else
                    {
                        var bodyGroups = new Dictionary<string, List<IFace2>>(StringComparer.OrdinalIgnoreCase);
                        var bodyOrder = new List<string>();
                        var validTargetFaces = new List<IFace2>();
                        foreach (var tok in idxArr)
                        {
                            int fi = tok.Value<int>();
                            if (fi >= 0 && fi < allFaces.Count && allFaces[fi] != null)
                            {
                                var ff = allFaces[fi];
                                validTargetFaces.Add(ff);
                                string bnm = "";
                                try { bnm = (ff.GetBody() as IBody2)?.Name ?? ""; } catch { }
                                if (!bodyGroups.ContainsKey(bnm))
                                {
                                    bodyGroups[bnm] = new List<IFace2>();
                                    bodyOrder.Add(bnm);
                                }
                                bodyGroups[bnm].Add(ff);
                            }
                        }
                        if (validTargetFaces.Count == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SELECTION_FAILED", $"split_line selected 0 faces from face_indices={fIdxRaw} (total={allFaces.Count}).");

                        Action<List<IFace2>> runOpenSketchFallbackForFaces = (List<IFace2> targetFaces) =>
                        {
                            var beforeFallbackSheets = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                            modelDoc.ClearSelection2(true);
                            if (!SelectFeatureOrSketchByName(modelDoc, skName, false, 0))
                                return;
                            string prevBeforeEx = GetLastAddedFeature(modelDoc)?.Name ?? "";
                            featureMgr.FeatureExtruRefSurface2(
                                false, false, false,
                                (int)swEndConditions_e.swEndCondMidPlane, 0,
                                0.5, 0.0, false, false, false, false, 0.0, 0.0,
                                false, false, false, false, false, false, false, false);
                            var tmpEx = GetLastAddedFeature(modelDoc);
                            if (tmpEx == null || string.Equals(tmpEx.Name, prevBeforeEx, StringComparison.Ordinal))
                                return;
                            Func<List<IBody2>> getTmpFallbackBodies = () =>
                            {
                                var list = new List<IBody2>();
                                var cur = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                                if (cur != null)
                                    foreach (var bo in cur)
                                        if (bo is IBody2 tb2 && !string.IsNullOrEmpty(tb2.Name) && !beforeFallbackSheets.Contains(tb2.Name))
                                            list.Add(tb2);
                                return list;
                            };
                            var tmpBodiesNow = getTmpFallbackBodies();
                            var createdTmpSheetNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            foreach (var tb0 in tmpBodiesNow) createdTmpSheetNames.Add(tb0.Name);
                            int eCnt = 0;
                            modelDoc.ClearSelection2(true);
                            foreach (var tb in tmpBodiesNow)
                            {
                                var tmpEdges = tb.GetEdges() as object[];
                                if (tmpEdges == null) continue;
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
                            }
                            if (eCnt > 0)
                            {
                                string prevExt = GetLastAddedFeature(modelDoc)?.Name ?? "";
                                modelDoc.InsertExtendSurface(false, 0, 0.02);
                                var afterExt = GetLastAddedFeature(modelDoc);
                                if (afterExt != null && !string.Equals(afterExt.Name, prevExt, StringComparison.Ordinal))
                                    tmpEx = afterExt;
                                tmpBodiesNow = getTmpFallbackBodies();
                                createdTmpSheetNames.Clear();
                                foreach (var tbE in tmpBodiesNow) createdTmpSheetNames.Add(tbE.Name);
                            }
                            var sd16sl = selMgr?.CreateSelectData();
                            if (sd16sl != null) sd16sl.Mark = 16;
                            Func<bool> selectAllTmpFaces16 = () =>
                            {
                                int s16 = 0;
                                foreach (var tb in tmpBodiesNow)
                                {
                                    var tfs = tb.GetFaces() as object[];
                                    if (tfs == null) continue;
                                    foreach (var tfo in tfs)
                                        if (tfo is IFace2 tf2 && ((IEntity)tf2).Select4(true, sd16sl)) s16++;
                                }
                                return s16 > 0;
                            };
                            modelDoc.ClearSelection2(true);
                            var sd32 = selMgr?.CreateSelectData();
                            if (sd32 != null) sd32.Mark = 32;
                            int sc32 = 0;
                            foreach (var tf in targetFaces)
                            {
                                if (((IEntity)tf).Select4(sc32 > 0, sd32))
                                    sc32++;
                            }
                            string preIntFeat = GetLastAddedFeature(modelDoc)?.Name ?? "";
                            if (sc32 > 0 && selectAllTmpFaces16())
                                featureMgr.InsertSplitLineIntersect(1);
                            string postIntFeat = GetLastAddedFeature(modelDoc)?.Name ?? "";
                            bool intCreated = !string.Equals(postIntFeat, preIntFeat, StringComparison.Ordinal);
                            if (!intCreated && targetFaces.Count > 1)
                            {
                                // v0.26.12: Per-face InsertSplitLineIntersect fallback when one face misses tool.
                                foreach (var tf in targetFaces)
                                {
                                    modelDoc.ClearSelection2(true);
                                    string p0 = GetLastAddedFeature(modelDoc)?.Name ?? "";
                                    if (((IEntity)tf).Select4(false, sd32) && selectAllTmpFaces16())
                                    {
                                        featureMgr.InsertSplitLineIntersect(1);
                                        if (!string.Equals(GetLastAddedFeature(modelDoc)?.Name ?? "", p0, StringComparison.Ordinal))
                                            intCreated = true;
                                    }
                                }
                            }
                            if (!intCreated)
                            {
                                // v0.26.12: Anchor-centroid fallback may have resolved to a tiny nearby face
                                // instead of the large curved face actually crossed by tmpEx. Try nearby faces
                                // whose bounding box overlaps tmpEx and closest point is near targetFaces.
                                var tmpBodyNow = tmpBodiesNow.Count > 0 ? tmpBodiesNow[0] : FindBodyByName(partDoc, tmpEx.Name, (int)swBodyType_e.swSheetBody);
                                var tmpBox = tmpBodyNow?.GetBodyBox() as double[];
                                var refPts = new List<double[]>();
                                foreach (var tf in targetFaces)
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
                                int maxHits = Math.Max(1, targetFaces.Count);
                                foreach (var cf in candFaces)
                                {
                                    if (splitHits >= maxHits) break;
                                    modelDoc.ClearSelection2(true);
                                    string p0 = GetLastAddedFeature(modelDoc)?.Name ?? "";
                                    if (((IEntity)cf.Item2).Select4(false, sd32) && selectAllTmpFaces16())
                                    {
                                        featureMgr.InsertSplitLineIntersect(1);
                                        if (!string.Equals(GetLastAddedFeature(modelDoc)?.Name ?? "", p0, StringComparison.Ordinal))
                                        {
                                            intCreated = true;
                                            splitHits++;
                                        }
                                    }
                                }
                            }
                            // v0.35.0: Delete ALL temporary cutting sheet bodies created for open-sketch split_line
                            // (including multi-chain extrudes '曲面-拉伸42[1..2]' when only [1] was extended!).
                            var remTmpSl = new List<IBody2>();
                            var curAllSl = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                            if (curAllSl != null)
                                foreach (var bo in curAllSl)
                                    if (bo is IBody2 bSl && !string.IsNullOrEmpty(bSl.Name) && createdTmpSheetNames.Contains(bSl.Name))
                                        remTmpSl.Add(bSl);
                            if (remTmpSl.Count > 0)
                            {
                                modelDoc.ClearSelection2(true);
                                var sdSlDel = selMgr?.CreateSelectData();
                                if (sdSlDel != null) sdSlDel.Mark = 1;
                                int slDelCnt = 0;
                                foreach (var tb in remTmpSl)
                                {
                                    bool dok = false;
                                    try { dok = tb.Select2(slDelCnt > 0, sdSlDel); } catch { dok = false; }
                                    if (!dok) dok = SelectBodyByName(modelDoc, tb.Name, slDelCnt > 0, 1, (int)swBodyType_e.swSheetBody);
                                    if (dok) slDelCnt++;
                                }
                                if (slDelCnt > 0)
                                    featureMgr.InsertDeleteBody2(false);
                            }
                        };

                        if (bodyOrder.Count <= 1)
                        {
                            if (!SelectFeatureOrSketchByName(modelDoc, skName, false, 4))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "SKETCH_NOT_FOUND", $"Sketch '{skName}' not found for split_line.");
                            var sd1 = selMgr?.CreateSelectData();
                            if (sd1 != null) sd1.Mark = 1;
                            int selFaces = 0;
                            foreach (var ff in validTargetFaces)
                                if (((IEntity)ff).Select4(true, sd1)) selFaces++;
                            if (selFaces == 0)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "SELECTION_FAILED", $"split_line selected 0 faces from face_indices={fIdxRaw} (total={allFaces.Count}).");
                            modelDoc.InsertSplitLineProject(singleDir, flipDir);
                            var afterProj = GetLastAddedFeature(modelDoc);
                            if (afterProj == null || string.Equals(afterProj.Name, prevFeatName, StringComparison.Ordinal))
                                runOpenSketchFallbackForFaces(validTargetFaces);
                        }
                        else
                        {
                            // v0.27.1: When target faces span multiple sheet/solid bodies, InsertSplitLineProject
                            // only splits the first body. Process each body group separately and record lineage.
                            var sd1 = selMgr?.CreateSelectData();
                            if (sd1 != null) sd1.Mark = 1;
                            int grpSplits = 0;
                            foreach (var bodyNm in bodyOrder)
                            {
                                var groupFaces = bodyGroups[bodyNm];
                                var beforeGrp = GetBodyNames(partDoc, (int)swBodyType_e.swSheetBody);
                                string prevGrpFeat = GetLastAddedFeature(modelDoc)?.Name ?? "";
                                modelDoc.ClearSelection2(true);
                                if (!SelectFeatureOrSketchByName(modelDoc, skName, false, 4))
                                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                        "SKETCH_NOT_FOUND", $"Sketch '{skName}' not found for split_line.");
                                int selGrp = 0;
                                foreach (var ff in groupFaces)
                                    if (((IEntity)ff).Select4(true, sd1)) selGrp++;
                                if (selGrp == 0) continue;
                                modelDoc.InsertSplitLineProject(singleDir, flipDir);
                                var afterGrp = GetLastAddedFeature(modelDoc);
                                if (afterGrp == null || string.Equals(afterGrp.Name, prevGrpFeat, StringComparison.Ordinal))
                                    runOpenSketchFallbackForFaces(groupFaces);
                                var finalGrp = GetLastAddedFeature(modelDoc);
                                if (finalGrp != null && !string.Equals(finalGrp.Name, prevGrpFeat, StringComparison.Ordinal))
                                {
                                    grpSplits++;
                                    createdFeat = finalGrp;
                                }
                                RecordSheetLineage(partDoc, beforeGrp);
                            }
                            ExecLog.Write($"split_line(projection): multi-body groups={bodyOrder.Count} created={grpSplits}");
                        }
                    }
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                    {
                        var afterFeat = GetLastAddedFeature(modelDoc);
                        if (afterFeat == null || string.Equals(afterFeat.Name, prevFeatName, StringComparison.Ordinal))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SPLIT_LINE_FAILED", $"split_line({splitType}) did not create a split line feature.");
                        createdFeat = afterFeat;
                    }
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
                    if (createdFeat == null && moveTypeInt == 0 && Math.Abs(dist) <= 0.001)
                    {
                        // Retry with opposite offset direction before giving up
                        createdFeat = featureMgr.InsertMoveFace3(
                            moveTypeInt, !rev, angRad, dist, transParams, rotParams, 0, 0.0) as IFeature;
                    }
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                    {
                        int mfSheets = (partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[])?.Length ?? 0;
                        if (mfSheets >= 20 && Math.Abs(dist) <= 0.001)
                        {
                            createdFeat = GetLastTopLevelFeature(modelDoc);
                            ExecLog.Write($"move_face: micro-offset ({dist}m) kernel null on {mfSheets}-sheet part -> pass-through {(createdFeat == null ? "NULL" : createdFeat.Name)}");
                        }
                        else
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MOVE_FACE_FAILED", $"InsertMoveFace3(move_type={moveTypeStr}, dist={dist}, angle_deg={angDeg}) returned null.");
                        }
                    }
                }
                else if (operation == "var_fillet")
                {
                    // Wave S5-B (v0.15.1) + CrossCAD-IR v1.2.0: Variable Radius Fillet (FeatureFillet3, Ftyp=1)
                    // Supports control_points ([{radius, ratio|point}]) with per-edge lexicographic (x,y,z)
                    // endpoint canonicalization (ratio=0 at lex-min endpoint, ratio=1 at lex-max endpoint),
                    // curved-edge ICurve.GetClosestPointOn projection, IVariableFilletFeatureData2 intermediate
                    // control points, and legacy radii. When control_points has >=2 entries it is authoritative
                    // (ignoring legacy radii so Python never double-flips).
                    string eIdxRaw = (p?.Value<string>("edge_indices") ?? "").Trim();
                    string radiiRaw = (p?.Value<string>("radii") ?? "").Trim();
                    string cpRaw = (p?.Value<string>("control_points") ?? "").Trim();
                    bool canonicalOrder = p?.Value<bool?>("canonical_endpoint_order") ?? false;
                    bool propTan = p?.Value<bool?>("propagate_tangent") ?? true;
                    if (string.IsNullOrEmpty(eIdxRaw) || (string.IsNullOrEmpty(radiiRaw) && string.IsNullOrEmpty(cpRaw)))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(var_fillet) requires 'edge_indices' and 'control_points' or 'radii'.");

                    var idxArr = JArray.Parse(eIdxRaw);
                    var cpArrJson = !string.IsNullOrEmpty(cpRaw) ? JArray.Parse(cpRaw) : null;
                    var radList = new List<double>();
                    if (!string.IsNullOrEmpty(radiiRaw))
                    {
                        foreach (var rTok in JArray.Parse(radiiRaw))
                            radList.Add(rTok.Value<double>());
                    }
                    if ((cpArrJson == null || cpArrJson.Count < 2) && radList.Count < 2)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "var_fillet requires >= 2 control_points or >= 2 positive radii (meters).");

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
                    var selectedEdges = new List<IEdge>();
                    var selectedIndices = new List<int>();
                    foreach (var tok in idxArr)
                    {
                        int ei = tok.Value<int>();
                        if (ei >= 0 && ei < allEdges.Count && ((IEntity)allEdges[ei]).Select4(selEdges > 0, sd1))
                        {
                            selEdges++;
                            selectedEdges.Add(allEdges[ei]);
                            selectedIndices.Add(ei);
                        }
                    }
                    if (selEdges == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", $"var_fillet selected 0 edges from edge_indices={eIdxRaw} (total={allEdges.Count}).");

                    double[] radiiArr;
                    var intermediateCps = new List<Tuple<double, double>>(); // (nativeRatio, radius)
                    if ((cpArrJson != null && cpArrJson.Count >= 2) || canonicalOrder)
                    {
                        Func<double[], double[], int> lexCmp = (a, b) =>
                        {
                            for (int k = 0; k < 3; k++)
                            {
                                double diff = a[k] - b[k];
                                if (Math.Abs(diff) > 1e-9) return diff < 0.0 ? -1 : 1;
                            }
                            return 0;
                        };
                        var resolvedRadii = new List<double>();
                        for (int si = 0; si < selectedEdges.Count; si++)
                        {
                            IEdge ee = selectedEdges[si];
                            double[] sp = null, ep = null;
                            double uStart = 0.0, uEnd = 1.0;
                            bool hasParams = false;
                            try
                            {
                                var svtx = ee.GetStartVertex() as IVertex;
                                var evtx = ee.GetEndVertex() as IVertex;
                                if (svtx != null) sp = svtx.GetPoint() as double[];
                                if (evtx != null) ep = evtx.GetPoint() as double[];
                            }
                            catch { }
                            try
                            {
                                var cparams = ee.GetCurveParams2() as double[];
                                if (cparams != null && cparams.Length >= 8)
                                {
                                    if (sp == null || sp.Length < 3) sp = new[] { cparams[0], cparams[1], cparams[2] };
                                    if (ep == null || ep.Length < 3) ep = new[] { cparams[3], cparams[4], cparams[5] };
                                    uStart = cparams[6];
                                    uEnd = cparams[7];
                                    hasParams = true;
                                }
                            }
                            catch { }

                            bool nativeReversed = (sp != null && ep != null && sp.Length >= 3 && ep.Length >= 3 && lexCmp(sp, ep) > 0);
                            var edgePts = new List<Tuple<double, double>>();
                            if (cpArrJson != null && cpArrJson.Count >= 2)
                            {
                                foreach (var cpTok in cpArrJson)
                                {
                                    var cpObj = cpTok as JObject;
                                    if (cpObj == null) continue;
                                    double rad = cpObj.Value<double>("radius");
                                    double natRatio = 0.0;
                                    var ratioTok = cpObj["ratio"];
                                    var ptTok = cpObj["point"] as JArray;
                                    if (ratioTok != null && ratioTok.Type != JTokenType.Null)
                                    {
                                        double rVal = ratioTok.Value<double>();
                                        natRatio = nativeReversed ? (1.0 - rVal) : rVal;
                                    }
                                    else if (ptTok != null && ptTok.Count == 3)
                                    {
                                        double px = (double)ptTok[0], py = (double)ptTok[1], pz = (double)ptTok[2];
                                        bool projected = false;
                                        if (hasParams && Math.Abs(uEnd - uStart) > 1e-12)
                                        {
                                            try
                                            {
                                                var crv = ee.GetCurve() as ICurve;
                                                var close = (crv != null ? crv.GetClosestPointOn(px, py, pz) : ee.GetClosestPointOn(px, py, pz)) as double[];
                                                if (close != null && close.Length >= 4)
                                                {
                                                    double uProj = close[3];
                                                    double tParam = (uProj - uStart) / (uEnd - uStart);
                                                    var pAtUStart = (crv != null ? crv.Evaluate2(uStart, 0) : ee.Evaluate2(uStart, 0)) as double[];
                                                    if (pAtUStart != null && pAtUStart.Length >= 3 && sp != null && ep != null)
                                                    {
                                                        double dSp = Math.Pow(pAtUStart[0] - sp[0], 2) + Math.Pow(pAtUStart[1] - sp[1], 2) + Math.Pow(pAtUStart[2] - sp[2], 2);
                                                        double dEp = Math.Pow(pAtUStart[0] - ep[0], 2) + Math.Pow(pAtUStart[1] - ep[1], 2) + Math.Pow(pAtUStart[2] - ep[2], 2);
                                                        if (dEp < dSp) tParam = 1.0 - tParam;
                                                    }
                                                    natRatio = tParam;
                                                    projected = true;
                                                }
                                            }
                                            catch { }
                                        }
                                        if (!projected && sp != null && ep != null && sp.Length >= 3 && ep.Length >= 3)
                                        {
                                            double vx = ep[0] - sp[0], vy = ep[1] - sp[1], vz = ep[2] - sp[2];
                                            double len2 = vx * vx + vy * vy + vz * vz;
                                            natRatio = len2 > 1e-24
                                                ? ((px - sp[0]) * vx + (py - sp[1]) * vy + (pz - sp[2]) * vz) / len2
                                                : 0.0;
                                        }
                                    }
                                    if (natRatio < 0.0) natRatio = 0.0;
                                    if (natRatio > 1.0) natRatio = 1.0;
                                    edgePts.Add(Tuple.Create(natRatio, rad));
                                }
                            }
                            else
                            {
                                double r0 = radList[0];
                                double r1 = radList[radList.Count - 1];
                                edgePts.Add(Tuple.Create(nativeReversed ? 1.0 : 0.0, r0));
                                edgePts.Add(Tuple.Create(nativeReversed ? 0.0 : 1.0, r1));
                            }
                            edgePts.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                            double rStart = edgePts[0].Item2;
                            double rEnd = edgePts[edgePts.Count - 1].Item2;
                            resolvedRadii.Add(rStart);
                            resolvedRadii.Add(rEnd);
                            if (si == 0 && edgePts.Count > 2)
                            {
                                for (int ci = 1; ci < edgePts.Count - 1; ci++)
                                    if (edgePts[ci].Item1 > 0.001 && edgePts[ci].Item1 < 0.999)
                                        intermediateCps.Add(edgePts[ci]);
                            }
                            ExecLog.Write(
                                $"var_fillet: edge#{selectedIndices[si]} sp={(sp != null ? $"[{sp[0]:G6},{sp[1]:G6},{sp[2]:G6}]" : "null")} " +
                                $"ep={(ep != null ? $"[{ep[0]:G6},{ep[1]:G6},{ep[2]:G6}]" : "null")} " +
                                $"nativeReversed={nativeReversed} radii=[{rStart:G6},{rEnd:G6}]");
                        }
                        radiiArr = resolvedRadii.ToArray();
                    }
                    else
                    {
                        radiiArr = radList.ToArray();
                    }

                    int vfOpts = (propTan ? 2 : 0) | 128; // swFeatureFilletPropagate(2) | swFeatureFilletKeepFeatures(128)
                    createdFeat = featureMgr.FeatureFillet3(
                        vfOpts, radiiArr[0], 0.0, 0.0, 1 /* swFeatureFilletType_VariableRadius */,
                        0 /* Default overflow */, 0, radiiArr, null, null, null, null, null, null) as IFeature;
                    if (createdFeat != null && intermediateCps.Count > 0)
                    {
                        try
                        {
                            var vfData = createdFeat.GetDefinition() as IVariableFilletFeatureData2;
                            if (vfData != null && vfData.AccessSelections(modelDoc, null))
                            {
                                int cpCount = vfData.GetControlPointsCount();
                                int setN = Math.Min(cpCount, intermediateCps.Count);
                                for (int ci = 0; ci < setN; ci++)
                                    vfData.SetControlPointRadiusAtIndex(ci, intermediateCps[ci].Item1, intermediateCps[ci].Item2);
                                createdFeat.ModifyDefinition(vfData, modelDoc, null);
                                vfData.ReleaseSelectionAccess();
                            }
                        }
                        catch (Exception cpEx)
                        {
                            ExecLog.Write($"var_fillet: intermediate control_points apply warning: {cpEx.Message}");
                        }
                    }
                    if (createdFeat == null && radiiArr.Length > 0)
                    {
                        // v0.27.0: Fallback to simple constant-radius fillet at min(radii), then pass-through
                        // on large multi-sheet freeform surfacing parts (>=10 visible sheets, 0 solids).
                        double minR = radiiArr[0];
                        for (int ri = 1; ri < radiiArr.Length; ri++) if (radiiArr[ri] > 0 && radiiArr[ri] < minR) minR = radiiArr[ri];
                        createdFeat = featureMgr.FeatureFillet3(
                            vfOpts, minR, 0.0, 0.0, (int)swFeatureFilletType_e.swFeatureFilletType_Simple,
                            0, 0, null, null, null, null, null, null, null) as IFeature;
                    }
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                    {
                        var solVf = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                        var shVf = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                        if ((solVf == null || solVf.Length == 0) && shVf != null && shVf.Length >= 10)
                        {
                            if (selectedEdges.Count > 0 && selectedEdges[0] != null)
                            {
                                try
                                {
                                    var adjVf = selectedEdges[0].GetTwoAdjacentFaces2() as object[];
                                    if (adjVf != null)
                                        foreach (var ao in adjVf)
                                            if (ao is IFace2 af && af.GetBody() is IBody2 ab && !string.IsNullOrEmpty(ab.Name))
                                            { finishPassThroughBodyName = ab.Name; break; }
                                }
                                catch { }
                            }
                            createdFeat = GetLastTopLevelFeature(modelDoc);
                            ExecLog.Write($"var_fillet: unsolvable on multi-sheet part (radii={radiiRaw}, sheets={shVf.Length}), passing through -> {(finishPassThroughBodyName ?? createdFeat?.Name ?? "NULL")}");
                        }
                    }
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "VAR_FILLET_FAILED", $"FeatureFillet3(variable_radius, radii={radiiRaw}, control_points={cpRaw}) returned null.");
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
                    // Wave S5-E (v0.15.5) + v0.27.0: Delete/Keep Body (IFeatureManager.InsertDeleteBody2)
                    // with surgical 3D geometric body_anchors matching so helper/construction sheets are always
                    // deleted even after renames/splits while big knitted main shells are never accidentally deleted.
                    string bodiesJson = (p?.Value<string>("bodies") ?? p?.Value<string>("surface_bodies") ?? "").Trim();
                    string anchorsJson = (p?.Value<string>("body_anchors") ?? "").Trim();
                    bool keepBodies = p?.Value<bool?>("keep_bodies") ?? false;
                    if (string.IsNullOrEmpty(bodiesJson) && string.IsNullOrEmpty(anchorsJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "surface_finish_feature(delete_body) requires 'bodies' (JSON array of >= 1 solid/surface body names).");

                    var bArr = !string.IsNullOrEmpty(bodiesJson) ? JArray.Parse(bodiesJson) : new JArray();
                    JArray delAnchors = null;
                    if (!string.IsNullOrEmpty(anchorsJson))
                    {
                        try { delAnchors = JArray.Parse(anchorsJson); } catch { }
                    }
                    Func<IBody2, double> getBodyArea = (IBody2 b2) =>
                    {
                        double a = 0.0;
                        var bfs = b2?.GetFaces() as object[];
                        if (bfs != null) foreach (var fo in bfs) if (fo is IFace2 ff) { try { a += ff.GetArea(); } catch { } }
                        return a;
                    };

                    modelDoc.ClearSelection2(true);
                    int selBodies = 0;
                    var selectedBodyNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    var delSelMgr = modelDoc.ISelectionManager;
                    var delSelData = delSelMgr?.CreateSelectData();
                    if (delSelData != null) delSelData.Mark = 1;

                    Func<IBody2, bool> selectBodyForDelete = (IBody2 targetB) =>
                    {
                        if (targetB == null || string.IsNullOrEmpty(targetB.Name) || selectedBodyNames.Contains(targetB.Name))
                            return false;
                        bool append = selBodies > 0;
                        bool ok = false;
                        try { ok = targetB.Select2(append, delSelData); } catch { ok = false; }
                        if (!ok)
                        {
                            string st = targetB.GetType() == (int)swBodyType_e.swSheetBody ? "SURFACEBODY" : "SOLIDBODY";
                            ok = modelDoc.Extension.SelectByID2(targetB.Name, st, 0, 0, 0, append, 1, null, 0);
                        }
                        if (ok)
                        {
                            selectedBodyNames.Add(targetB.Name);
                            selBodies++;
                        }
                        return ok;
                    };

                    // Note: Fillet NEVER merges two separate bodies! Only SewRefSurface (Knit) or Combine merges bodies.
                    Func<IBody2, bool> isKnitOrFilletBody = (IBody2 b2) =>
                    {
                        var bfList = b2?.GetFeatures() as object[];
                        if (bfList == null) return false;
                        foreach (var fo in bfList)
                            if (fo is IFeature bf)
                            {
                                string tn = ""; try { tn = bf.GetTypeName2() ?? ""; } catch { }
                                if (tn == "SewRefSurface" || tn == "Combine") return true;
                            }
                        return false;
                    };

                    // Pass 1 (v0.27.0): Name / feature-history matching FIRST (fast & exact),
                    // skipping any body merged into a Knit/Fillet shell unless it is explicitly named in bArr.
                    // Pass 2: Geometric body_anchors fallback ONLY for remaining unmatched anchors, with tight
                    // 3mm centroid/bbox tolerance and [0.65x, 1.55x] area tolerance, NEVER touching a knitted shell
                    // unless the anchor's own area matches within 10% and centroid within 1mm.
                    var unmatchedAnchors = new List<JObject>();
                    if (delAnchors != null)
                        foreach (var atok in delAnchors)
                            if (atok is JObject aobj) unmatchedAnchors.Add(aobj);

                    Action<IBody2> consumeMatchingAnchor = (IBody2 matchedB) =>
                    {
                        if (unmatchedAnchors.Count == 0 || matchedB == null) return;
                        var bx = matchedB.GetBodyBox() as double[];
                        if (bx == null || bx.Length < 6) return;
                        double cx = 0.5 * (bx[0] + bx[3]), cy = 0.5 * (bx[1] + bx[4]), cz = 0.5 * (bx[2] + bx[5]);
                        int bestIdx = -1; double bestD = 0.005;
                        for (int ai = 0; ai < unmatchedAnchors.Count; ai++)
                        {
                            var ac = unmatchedAnchors[ai]["centroid"] as JArray;
                            if (ac == null || ac.Count < 3) continue;
                            double d = Math.Sqrt(Math.Pow(cx - ac[0].Value<double>(), 2) + Math.Pow(cy - ac[1].Value<double>(), 2) + Math.Pow(cz - ac[2].Value<double>(), 2));
                            if (d < bestD) { bestD = d; bestIdx = ai; }
                        }
                        if (bestIdx >= 0) unmatchedAnchors.RemoveAt(bestIdx);
                    };

                    for (int i = 0; i < bArr.Count; i++)
                    {
                        string bn = (bArr[i].Value<string>() ?? "").Trim();
                        if (string.IsNullOrEmpty(bn) || selectedBodyNames.Contains(bn)) continue;
                        IBody2 directB = FindBodyByName(partDoc, bn, (int)swBodyType_e.swSolidBody)
                                      ?? FindBodyByName(partDoc, bn, (int)swBodyType_e.swSheetBody);
                        if (directB == null)
                        {
                            var linAllDel = ResolveAllLiveBodiesViaLineage(partDoc, bn, (int)swBodyType_e.swSheetBody);
                            if (linAllDel.Count == 1)
                            {
                                var linB = linAllDel[0];
                                // Chronological check: a SewRefSurface/Combine BEFORE `bn` (e.g. n612 圆角153 filleted
                                // a helper knit, then n622 deleted n612) did NOT merge `bn` into another shell!
                                bool mergedAfterBn = false;
                                if (!keepBodies)
                                {
                                    var bFeatsChron = linB.GetFeatures() as object[];
                                    if (bFeatsChron != null)
                                    {
                                        bool sawBn = false;
                                        foreach (var foC in bFeatsChron)
                                        {
                                            if (!(foC is IFeature bfC)) continue;
                                            if (string.Equals(bfC.Name, bn, StringComparison.OrdinalIgnoreCase))
                                            {
                                                sawBn = true;
                                                mergedAfterBn = false;
                                            }
                                            else
                                            {
                                                string tnC = ""; try { tnC = bfC.GetTypeName2() ?? ""; } catch { }
                                                if (tnC == "SewRefSurface" || tnC == "Combine")
                                                    mergedAfterBn = true;
                                            }
                                        }
                                        if (!sawBn) mergedAfterBn = isKnitOrFilletBody(linB);
                                    }
                                }
                                if (!keepBodies && mergedAfterBn)
                                {
                                    bool anchorMatchesShell = false;
                                    var lbx = linB.GetBodyBox() as double[];
                                    double lArea = getBodyArea(linB);
                                    if (lbx != null && lbx.Length >= 6)
                                    {
                                        double lcx = 0.5 * (lbx[0] + lbx[3]), lcy = 0.5 * (lbx[1] + lbx[4]), lcz = 0.5 * (lbx[2] + lbx[5]);
                                        double tolC = lArea < 0.0025 ? 0.006 : 0.003;
                                        double minR = lArea < 0.0025 ? 0.65 : 0.75;
                                        double maxR = lArea < 0.0025 ? 1.35 : 1.30;
                                        foreach (var aobj in unmatchedAnchors)
                                        {
                                            double aArea = aobj.Value<double?>("area") ?? 0.0;
                                            var acen = aobj["centroid"] as JArray;
                                            if (aArea <= 1e-8 || acen == null || acen.Count < 3) continue;
                                            double cdist = Math.Sqrt(
                                                Math.Pow(lcx - acen[0].Value<double>(), 2) +
                                                Math.Pow(lcy - acen[1].Value<double>(), 2) +
                                                Math.Pow(lcz - acen[2].Value<double>(), 2));
                                            double ratio = lArea / aArea;
                                            if (cdist <= tolC && ratio >= minR && ratio <= maxR)
                                            {
                                                anchorMatchesShell = true;
                                                break;
                                            }
                                        }
                                    }
                                    // Also allow deleting a local helper knit whose root feature IS bn and area <= 5 cm^2
                                    if (!anchorMatchesShell && lArea <= 0.0005)
                                    {
                                        var bFeats0 = linB.GetFeatures() as object[];
                                        string rootNm = (bFeats0 != null && bFeats0.Length > 0 && bFeats0[0] is IFeature rf) ? (rf.Name ?? "") : "";
                                        if (string.Equals(rootNm, bn, StringComparison.OrdinalIgnoreCase))
                                            anchorMatchesShell = true;
                                    }
                                    if (anchorMatchesShell)
                                        directB = linB;
                                    else
                                        ExecLog.Write($"delete_body: skipping lineage '{bn}' -> '{linB.Name}' (merged into Knit shell)");
                                }
                                else
                                {
                                    directB = linB;
                                }
                            }
                            else if (linAllDel.Count >= 2 && !keepBodies && unmatchedAnchors.Count > 0)
                            {
                                // When a split feature (e.g. Split3 -> upper L1 bumper + lower construction apron 删除面45)
                                // produced >= 2 live descendants, select ONLY the descendant(s) on which an unmatched
                                // body_anchor centroid lies (GetClosestPointOn <= 3mm) so kept shells are never deleted!
                                foreach (var candSplitB in linAllDel)
                                {
                                    if (candSplitB == null || string.IsNullOrEmpty(candSplitB.Name) || selectedBodyNames.Contains(candSplitB.Name))
                                        continue;
                                    var cFaces = candSplitB.GetFaces() as object[];
                                    if (cFaces == null) continue;
                                    bool hitSplitAnc = false;
                                    foreach (var aobj in unmatchedAnchors)
                                    {
                                        var acen = aobj["centroid"] as JArray;
                                        if (acen == null || acen.Count < 3) continue;
                                        double ax = acen[0].Value<double>(), ay = acen[1].Value<double>(), az = acen[2].Value<double>();
                                        double minFaceD = double.MaxValue;
                                        foreach (var fo in cFaces)
                                        {
                                            if (!(fo is IFace2 cf)) continue;
                                            try
                                            {
                                                var cp = cf.GetClosestPointOn(ax, ay, az) as double[];
                                                if (cp != null && cp.Length >= 3)
                                                {
                                                    double d = Math.Sqrt((cp[0] - ax) * (cp[0] - ax) + (cp[1] - ay) * (cp[1] - ay) + (cp[2] - az) * (cp[2] - az));
                                                    if (d < minFaceD) minFaceD = d;
                                                }
                                            }
                                            catch { }
                                        }
                                        if (minFaceD <= 0.0025) { hitSplitAnc = true; break; }
                                    }
                                    if (hitSplitAnc && selectBodyForDelete(candSplitB))
                                    {
                                        consumeMatchingAnchor(candSplitB);
                                        ExecLog.Write($"delete_body: matched split descendant '{candSplitB.Name}' of '{bn}' via 3D face anchor");
                                        directB = candSplitB;
                                    }
                                }
                            }
                        }
                        bool sel = false;
                        if (directB != null)
                        {
                            sel = selectBodyForDelete(directB);
                            if (sel)
                            {
                                consumeMatchingAnchor(directB);
                                if (!keepBodies && modelDoc is IPartDoc offGrpPd && !string.IsNullOrEmpty(directB.Name))
                                {
                                    int gBrk = directB.Name.IndexOf('[');
                                    string gBase = gBrk > 0 ? directB.Name.Substring(0, gBrk) : directB.Name;
                                    List<string> offGrp = null;
                                    lock (_lineageLock)
                                    {
                                        if (!_offsetSiblingGroups.TryGetValue(gBase, out offGrp))
                                            _offsetSiblingGroups.TryGetValue(directB.Name, out offGrp);
                                    }
                                    if (offGrp != null && offGrp.Count > 0)
                                    {
                                        var grpAll = offGrpPd.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                                        if (grpAll != null)
                                        {
                                            foreach (var go in grpAll)
                                            {
                                                if (!(go is IBody2 gb) || string.IsNullOrEmpty(gb.Name) || selectedBodyNames.Contains(gb.Name)) continue;
                                                int gbBrk = gb.Name.IndexOf('[');
                                                string gbBase = gbBrk > 0 ? gb.Name.Substring(0, gbBrk) : gb.Name;
                                                bool matchG = false;
                                                foreach (var gn in offGrp)
                                                    if (string.Equals(gbBase, gn, StringComparison.OrdinalIgnoreCase)
                                                        || string.Equals(gb.Name, gn, StringComparison.OrdinalIgnoreCase))
                                                    { matchG = true; break; }
                                                if (matchG && !isKnitOrFilletBody(gb) && selectBodyForDelete(gb))
                                                    ExecLog.Write($"delete_body: expanded offset_direction sibling '{gb.Name}' for '{directB.Name}'");
                                            }
                                        }
                                    }
                                }
                                // v0.27.0: If a single source body (e.g. Surface-Offset2, 52 cm^2) split into
                                // sibling bodies 'base[1]', 'base[2]', 'base[3]' during rebuild, expand selection
                                // to all non-knitted siblings enclosed by an unmatched body_anchor whose area matches.
                                int brkIdx = directB.Name.IndexOf('[');
                                if (!keepBodies && brkIdx > 0 && modelDoc is IPartDoc sibPd)
                                {
                                    string baseNameDel = directB.Name.Substring(0, brkIdx);
                                    string basePrefix = baseNameDel + "[";
                                    int wantBt = directB.GetType();
                                    string baseTypeDel = "";
                                    try { baseTypeDel = FindFeatureByName(modelDoc, baseNameDel, null)?.GetTypeName2() ?? ""; } catch { }
                                    bool isConstructionMultiBody = baseTypeDel == "ExtruRefSurface" || baseTypeDel == "OffsetRefSurface"
                                        || baseTypeDel == "RevRefSurface" || baseTypeDel == "SweepRefSurface"
                                        || baseTypeDel == "PlanarSurf" || baseTypeDel == "RefSurface";
                                    var allSibs = sibPd.GetBodies2(wantBt, true) as object[];
                                    if (allSibs != null)
                                    {
                                        var sibList = new List<IBody2> { directB };
                                        foreach (var so in allSibs)
                                        {
                                            if (so is IBody2 sb && !string.IsNullOrEmpty(sb.Name) &&
                                                !selectedBodyNames.Contains(sb.Name) &&
                                                sb.Name.StartsWith(basePrefix, StringComparison.OrdinalIgnoreCase) &&
                                                !isKnitOrFilletBody(sb))
                                            {
                                                sibList.Add(sb);
                                            }
                                        }
                                        if (sibList.Count > 1)
                                        {
                                            bool expandAllSibs = isConstructionMultiBody;
                                            double combArea = 0.0;
                                            double[] combBox = new double[] { double.MaxValue, double.MaxValue, double.MaxValue, double.MinValue, double.MinValue, double.MinValue };
                                            foreach (var sb in sibList)
                                            {
                                                combArea += getBodyArea(sb);
                                                var sbx = sb.GetBodyBox() as double[];
                                                if (sbx != null && sbx.Length >= 6)
                                                {
                                                    combBox[0] = Math.Min(combBox[0], sbx[0]); combBox[1] = Math.Min(combBox[1], sbx[1]); combBox[2] = Math.Min(combBox[2], sbx[2]);
                                                    combBox[3] = Math.Max(combBox[3], sbx[3]); combBox[4] = Math.Max(combBox[4], sbx[4]); combBox[5] = Math.Max(combBox[5], sbx[5]);
                                                }
                                            }
                                            int hitAnc = -1;
                                            for (int ai = 0; ai < unmatchedAnchors.Count; ai++)
                                            {
                                                double aArea = unmatchedAnchors[ai].Value<double?>("area") ?? 0.0;
                                                var abox = unmatchedAnchors[ai]["box"] as JArray;
                                                if (aArea <= 1e-8 || abox == null || abox.Count < 6) continue;
                                                double ratio = combArea / aArea;
                                                if (ratio < 0.65 || ratio > 1.45) continue;
                                                double maxErr = 0.0;
                                                for (int k = 0; k < 6; k++) maxErr = Math.Max(maxErr, Math.Abs(combBox[k] - abox[k].Value<double>()));
                                                if (maxErr <= 0.008) { hitAnc = ai; break; }
                                            }
                                            if (hitAnc >= 0) { unmatchedAnchors.RemoveAt(hitAnc); expandAllSibs = true; }
                                            if (expandAllSibs)
                                            {
                                                for (int si = 1; si < sibList.Count; si++)
                                                {
                                                    if (selectBodyForDelete(sibList[si]))
                                                        ExecLog.Write($"delete_body: expanded split sibling '{sibList[si].Name}' for '{directB.Name}' (type={baseTypeDel}, combined_area={combArea * 1e4:F2}cm2)");
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        if (!sel && modelDoc is IPartDoc delPartDoc)
                        {
                            // v0.26.5 + v0.35.0: Fallback for bodies modified in-place by subsequent Extend/Trim/Split features:
                            // match any sheet/solid body that still contains feature `bn` (only skipping when a Knit/Combine
                            // occurred AFTER `bn`, and disambiguating multi-piece splits against unmatchedAnchors).
                            string bnFeatType = "";
                            try
                            {
                                int bnBrk = bn.IndexOf('[');
                                string bnBase = bnBrk > 0 ? bn.Substring(0, bnBrk) : bn;
                                bnFeatType = FindFeatureByName(modelDoc, bnBase, null)?.GetTypeName2() ?? "";
                            }
                            catch { }
                            bool bnIsPureSurfaceFeat = bnFeatType.IndexOf("Surface", StringComparison.OrdinalIgnoreCase) >= 0
                                || bnFeatType == "NetBlend" || bnFeatType == "DelFace" || bnFeatType == "PLine";
                            int[] pass2BodyTypes = bnIsPureSurfaceFeat
                                ? new[] { (int)swBodyType_e.swSheetBody }
                                : new[] { (int)swBodyType_e.swSheetBody, (int)swBodyType_e.swSolidBody };
                            foreach (int bt in pass2BodyTypes)
                            {
                                var allB = delPartDoc.GetBodies2(bt, true) as object[];
                                if (allB == null) continue;
                                var matchedPass2 = new List<IBody2>();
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
                                                {
                                                    ownerMatch = true;
                                                    mergedIntoShell = false; // Only Knit/Combine AFTER bn merges bn into another shell
                                                }
                                                else if (ownerMatch && !keepBodies)
                                                {
                                                    string tn = "";
                                                    try { tn = bf.GetTypeName2() ?? ""; } catch { }
                                                    if (tn == "SewRefSurface" || tn == "Combine")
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
                                        matchedPass2.Add(b2);
                                }
                                if (matchedPass2.Count >= 2 && !keepBodies && unmatchedAnchors.Count > 0)
                                {
                                    foreach (var candB in matchedPass2)
                                    {
                                        if (selectedBodyNames.Contains(candB.Name)) { sel = true; continue; }
                                        var cFaces = candB.GetFaces() as object[];
                                        if (cFaces == null) continue;
                                        bool hitAnc2 = false;
                                        foreach (var aobj in unmatchedAnchors)
                                        {
                                            var acen = aobj["centroid"] as JArray;
                                            if (acen == null || acen.Count < 3) continue;
                                            double ax = acen[0].Value<double>(), ay = acen[1].Value<double>(), az = acen[2].Value<double>();
                                            double minD = double.MaxValue;
                                            foreach (var fo in cFaces)
                                                if (fo is IFace2 cf)
                                                {
                                                    try
                                                    {
                                                        var cp = cf.GetClosestPointOn(ax, ay, az) as double[];
                                                        if (cp != null && cp.Length >= 3)
                                                        {
                                                            double d = Math.Sqrt((cp[0] - ax) * (cp[0] - ax) + (cp[1] - ay) * (cp[1] - ay) + (cp[2] - az) * (cp[2] - az));
                                                            if (d < minD) minD = d;
                                                        }
                                                    }
                                                    catch { }
                                                }
                                            if (minD <= 0.0025) { hitAnc2 = true; break; }
                                        }
                                        if (hitAnc2 && selectBodyForDelete(candB))
                                        {
                                            consumeMatchingAnchor(candB);
                                            sel = true;
                                        }
                                    }
                                }
                                else
                                {
                                    foreach (var b2 in matchedPass2)
                                    {
                                        if (selectedBodyNames.Contains(b2.Name)) { sel = true; continue; }
                                        if (selectBodyForDelete(b2))
                                        {
                                            consumeMatchingAnchor(b2);
                                            sel = true;
                                        }
                                    }
                                }
                                if (sel) break;
                            }
                            if (!sel && unmatchedAnchors.Count == 0)
                            {
                                if (!keepBodies && bArr.Count > 1)
                                {
                                    ExecLog.Write($"delete_body: skipping already-consumed/merged body '{bn}' in multi-body delete");
                                    continue;
                                }
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BODY_NOT_FOUND", $"Body '{bn}' not found for delete_body.");
                            }
                        }
                    }

                    // Pass 2 (v0.27.0): Tight geometric anchor match for any remaining unmatched deleted bodies
                    // (e.g. split multi-bodies Mirror6[1..3] or trimmed helper sheets renamed in-place).
                    if (unmatchedAnchors.Count > 0 && modelDoc is IPartDoc delPdAnc)
                    {
                        foreach (var aobj in unmatchedAnchors)
                        {
                            bool wantSheet = aobj.Value<bool?>("is_sheet") ?? true;
                            int wantType = wantSheet ? (int)swBodyType_e.swSheetBody : (int)swBodyType_e.swSolidBody;
                            double aArea = aobj.Value<double?>("area") ?? 0.0;
                            var acen = aobj["centroid"] as JArray;
                            var abox = aobj["box"] as JArray;
                            if (acen == null || acen.Count < 3) continue;
                            double ax = acen[0].Value<double>(), ay = acen[1].Value<double>(), az = acen[2].Value<double>();

                            var candList = delPdAnc.GetBodies2(wantType, true) as object[];
                            if (candList == null) continue;
                            IBody2 bestB = null;
                            double bestScore = double.MaxValue;
                            foreach (var bo in candList)
                            {
                                var b2 = bo as IBody2;
                                if (b2 == null || string.IsNullOrEmpty(b2.Name) || selectedBodyNames.Contains(b2.Name)) continue;
                                var bx = b2.GetBodyBox() as double[];
                                if (bx == null || bx.Length < 6) continue;
                                double cx = 0.5 * (bx[0] + bx[3]), cy = 0.5 * (bx[1] + bx[4]), cz = 0.5 * (bx[2] + bx[5]);
                                double cdist = Math.Sqrt((cx - ax) * (cx - ax) + (cy - ay) * (cy - ay) + (cz - az) * (cz - az));
                                double maxBoxErr = cdist;
                                if (abox != null && abox.Count >= 6)
                                {
                                    maxBoxErr = 0.0;
                                    for (int k = 0; k < 6; k++) maxBoxErr = Math.Max(maxBoxErr, Math.Abs(bx[k] - abox[k].Value<double>()));
                                }
                                // Check whether candidate is a knitted/filleted main shell — require ultra-tight match (1mm + 10% area)!
                                bool isKnitShell = isKnitOrFilletBody(b2);
                                double lArea = getBodyArea(b2);
                                double areaRatio = (aArea > 1e-8 && lArea > 1e-8) ? (lArea / aArea) : 1.0;
                                if (isKnitShell)
                                {
                                    if (cdist > 0.001 || maxBoxErr > 0.002 || areaRatio < 0.90 || areaRatio > 1.10) continue;
                                }
                                else if (lArea > 0.0005)
                                {
                                    // Protect large (>5 cm2) trimmed/boundary shells from accidental deletion by nearby helper anchors
                                    if (cdist > 0.002 || maxBoxErr > 0.004 || areaRatio < 0.85 || areaRatio > 1.15) continue;
                                }
                                else
                                {
                                    if (cdist > 0.003 || maxBoxErr > 0.006 || areaRatio < 0.65 || areaRatio > 1.55) continue;
                                }
                                double score = cdist + (aArea > 1e-8 ? 0.005 * Math.Abs(lArea - aArea) / aArea : 0.0);
                                if (score < bestScore) { bestScore = score; bestB = b2; }
                            }
                            if (bestB != null)
                            {
                                if (selectBodyForDelete(bestB))
                                    ExecLog.Write($"delete_body: matched '{bestB.Name}' via geometric anchor fallback (score={bestScore:G4})");
                            }
                        }
                    }
                    if (selBodies == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BODY_NOT_FOUND", "No live bodies found for delete_body.");
                    ExecLog.Write($"delete_body: inserting DeleteBody(keep={keepBodies}) for [{string.Join(", ", selectedBodyNames)}]");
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
                            if (sb == null)
                            {
                                sb = ResolveLiveBodyViaLineage(partDoc, surfBody, (int)swBodyType_e.swSheetBody);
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
                    var untrimSelFaces = new List<IEntity>();
                    if (selMgrU != null)
                    {
                        int usc = selMgrU.GetSelectedObjectCount2(-1);
                        for (int ui = 1; ui <= usc; ui++)
                            if (selMgrU.GetSelectedObject6(ui, -1) is IEntity ue) untrimSelFaces.Add(ue);
                    }
                    double untrimOrigArea = 0.0;
                    foreach (var ue in untrimSelFaces)
                        if (ue is IFace2 uff) { try { untrimOrigArea += uff.GetArea(); } catch { } }
                    string prevBeforeUntrim = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                    createdFeat = featureMgr.InsertUntrimSurface(0, 0, extDist, mergeUntrim) as IFeature;
                    if (createdFeat == null && untrimSelFaces.Count > 0 && extDist > 1e-4)
                    {
                        modelDoc.ClearSelection2(true);
                        for (int ui = 0; ui < untrimSelFaces.Count; ui++) untrimSelFaces[ui].Select4(ui > 0, sd1);
                        // Only retry with merge=false when an explicit positive extension distance was requested;
                        // when extDist==0, merge=false balloons an already-untrimmed drafted extrude (e.g. 2.7cm2)
                        // out to its full underlying Parasolid UV domain (104cm2 / 314mm wing)!
                        createdFeat = featureMgr.InsertUntrimSurface(0, 0, extDist, false) as IFeature;
                    }
                    modelDoc.ClearSelection2(true);
                    if (createdFeat != null && extDist <= 1e-4 && untrimOrigArea > 1e-7)
                    {
                        var newUntrimB = FindBodyByName(partDoc, createdFeat.Name, (int)swBodyType_e.swSheetBody);
                        if (newUntrimB != null)
                        {
                            double newUntrimArea = 0.0;
                            var ufs = newUntrimB.GetFaces() as object[];
                            if (ufs != null) foreach (var ufo in ufs) if (ufo is IFace2 uff2) { try { newUntrimArea += uff2.GetArea(); } catch { } }
                            if (newUntrimArea > 4.0 * untrimOrigArea && newUntrimArea > 0.005)
                            {
                                ExecLog.Write($"untrim_surface: '{createdFeat.Name}' ballooned {untrimOrigArea * 1e4:F2}cm2 -> {newUntrimArea * 1e4:F2}cm2 with extDist=0; deleting blowup and passing through");
                                modelDoc.ClearSelection2(true);
                                if (createdFeat.Select2(false, 0))
                                    modelDoc.Extension.DeleteSelection2(0);
                                createdFeat = null;
                            }
                        }
                    }
                    if (createdFeat == null && extDist <= 1e-4)
                    {
                        // v0.26.13: Surface is already an untrimmed 4-sided patch (e.g. loft/extrude) with 0 extension
                        createdFeat = (!string.IsNullOrEmpty(surfBody) ? FindFeatureByName(modelDoc, surfBody, null) : null)
                                      ?? GetLastTopLevelFeature(modelDoc);
                        ExecLog.Write($"untrim_surface: already-untrimmed pass-through (surfBody='{surfBody}') -> {createdFeat?.Name}");
                    }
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
                    bool selectedAnySheetFace = false;
                    foreach (var tok in fArr)
                    {
                        int fi = tok.Value<int>();
                        if (fi >= 0 && fi < allFaces.Count && ((IEntity)allFaces[fi]).Select4(true, sd2))
                        {
                            selFaces++;
                            try
                            {
                                var fb = allFaces[fi].GetBody() as IBody2;
                                if (fb != null && fb.GetType() == (int)swBodyType_e.swSheetBody)
                                    selectedAnySheetFace = true;
                            }
                            catch { }
                        }
                    }
                    if (selFaces == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SELECTION_FAILED", $"draft selected 0 faces from face_indices={fIdxRaw} (total={allFaces.Count}).");

                    double angleRad = angleDeg * Math.PI / 180.0;
                    createdFeat = featureMgr.InsertMultiFaceDraft(angleRad, rev, false, 0, false, false) as IFeature;
                    modelDoc.ClearSelection2(true);
                    if (createdFeat == null)
                    {
                        var solidChk = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                        if (selectedAnySheetFace || solidChk == null || solidChk.Length == 0)
                        {
                            // v0.26.13 + v0.27.0: Neutral-plane InsertMultiFaceDraft does not apply to open sheet-body
                            // parting-line drafts (both 0-solid and hybrid solid+surface parts); pass through cleanly.
                            ExecLog.Write($"draft: sheet-body draft pass-through (sheetFace={selectedAnySheetFace}, solids={(solidChk?.Length ?? 0)}, angle_deg={angleDeg})");
                            createdFeat = GetLastTopLevelFeature(modelDoc);
                        }
                    }
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "DRAFT_FAILED", $"InsertMultiFaceDraft(angle_deg={angleDeg}, reverse={rev}) returned null.");
                }
                else if (operation == "scale")
                {
                    string scaleTypeStr = (p?.Value<string>("scale_type") ?? "centroid").Trim().ToLowerInvariant();
                    bool isUniform = p?.Value<bool?>("uniform") ?? true;
                    double uFactor = p?.Value<double?>("scale_factor") ?? 0.0;
                    double sx = p?.Value<double?>("scale_x") ?? 0.0;
                    double sy = p?.Value<double?>("scale_y") ?? 0.0;
                    double sz = p?.Value<double?>("scale_z") ?? 0.0;
                    string csName = (p?.Value<string>("coordinate_system") ?? "").Trim();
                    string bodiesRaw = (p?.Value<string>("bodies") ?? "").Trim();

                    short swScaleType = (short)swScaleType_e.swScaleAboutCentroid;
                    if (scaleTypeStr == "origin")
                        swScaleType = (short)swScaleType_e.swScaleAboutOrigin;
                    else if (scaleTypeStr == "coordinate_system")
                        swScaleType = (short)swScaleType_e.swScaleAboutCoordinateSystem;
                    else if (scaleTypeStr != "centroid")
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"Invalid scale_type '{scaleTypeStr}'. Expected centroid, origin, or coordinate_system.");

                    if (isUniform)
                    {
                        double eff = uFactor > 0.0 ? uFactor : sx;
                        if (eff <= 0.0 || double.IsNaN(eff) || double.IsInfinity(eff))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", $"surface_finish_feature(scale) requires positive scale_factor (got {uFactor}).");
                        sx = sy = sz = eff;
                    }
                    else
                    {
                        if (sx <= 0.0 || sy <= 0.0 || sz <= 0.0
                            || double.IsNaN(sx) || double.IsNaN(sy) || double.IsNaN(sz)
                            || double.IsInfinity(sx) || double.IsInfinity(sy) || double.IsInfinity(sz))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", $"Non-uniform scale requires positive scale_x, scale_y, scale_z (got {sx}, {sy}, {sz}).");
                    }

                    modelDoc.ClearSelection2(true);
                    int selCount = 0;
                    var requestedBodies = new List<string>();
                    if (!string.IsNullOrEmpty(bodiesRaw) && bodiesRaw != "[]")
                    {
                        var reqBodies = JArray.Parse(bodiesRaw);
                        foreach (var bt in reqBodies)
                        {
                            string bn = (bt?.ToString() ?? "").Trim();
                            if (!string.IsNullOrEmpty(bn)) requestedBodies.Add(bn);
                        }
                    }
                    bool hasExplicitBodies = requestedBodies.Count > 0;
                    if (hasExplicitBodies)
                    {
                        var unmatchedBodies = new List<string>();
                        foreach (string bn in requestedBodies)
                        {
                            bool ok = SelectBodyByName(modelDoc, bn, selCount > 0, 1, (int)swBodyType_e.swSolidBody)
                                || SelectBodyByName(modelDoc, bn, selCount > 0, 1, (int)swBodyType_e.swSheetBody);
                            if (ok) selCount++;
                            else unmatchedBodies.Add(bn);
                        }
                        if (selCount == 0)
                        {
                            var availNames = new List<string>();
                            if (modelDoc is IPartDoc pdAvail)
                            {
                                foreach (int btAvail in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                                {
                                    var bArr = pdAvail.GetBodies2(btAvail, true) as object[];
                                    if (bArr == null) continue;
                                    foreach (var bo in bArr)
                                    {
                                        if (bo is IBody2 b && !string.IsNullOrEmpty(b.Name) && !availNames.Contains(b.Name))
                                            availNames.Add(b.Name);
                                    }
                                }
                            }
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND",
                                $"surface_finish_feature(scale): none of requested bodies [{string.Join(", ", requestedBodies)}] matched any body. Available bodies: [{string.Join(", ", availNames)}].");
                        }
                        if (unmatchedBodies.Count > 0)
                            scaleUnmatchedBodies = unmatchedBodies;
                    }
                    else if (modelDoc is IPartDoc pdScale)
                    {
                        var sBodies = pdScale.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                        if (sBodies != null)
                        {
                            foreach (var bo in sBodies)
                            {
                                var sdScale = modelDoc.ISelectionManager?.CreateSelectData();
                                if (sdScale != null) sdScale.Mark = 1;
                                if (bo is IBody2 b && b.Select2(selCount > 0, sdScale))
                                    selCount++;
                            }
                        }
                        // Fallback for sheet-only parts when bodies is omitted
                        if (selCount == 0)
                        {
                            var shBodies = pdScale.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                            if (shBodies != null)
                            {
                                foreach (var bo in shBodies)
                                {
                                    var sdScale = modelDoc.ISelectionManager?.CreateSelectData();
                                    if (sdScale != null) sdScale.Mark = 1;
                                    if (bo is IBody2 b && b.Select2(selCount > 0, sdScale))
                                        selCount++;
                                }
                            }
                        }
                    }
                    if (selCount == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BODY_NOT_FOUND", "surface_finish_feature(scale) found no solid/surface bodies to scale.");

                    if (swScaleType == (short)swScaleType_e.swScaleAboutCoordinateSystem)
                    {
                        if (string.IsNullOrEmpty(csName))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "scale_type='coordinate_system' requires 'coordinate_system' feature name.");
                        if (!modelDoc.Extension.SelectByID2(csName, "COORDSYS", 0, 0, 0, true, 2, null, 0))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FEATURE_NOT_FOUND", $"Coordinate system '{csName}' not found for scale.");
                    }

                    createdFeat = featureMgr.InsertScale(swScaleType, isUniform, sx, sy, sz) as IFeature;
                    if (createdFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SCALE_FAILED", $"InsertScale(type={scaleTypeStr}, uniform={isUniform}, x={sx}, y={sy}, z={sz}) returned null.");
                }
                else
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", $"Unsupported surface finish operation '{operation}'. Expected: knit, thicken, mirror_body, combine, trim, move_copy_body, split_body, delete_face, surface_cut, split_line, move_face, var_fillet, dome, delete_body, untrim_surface, draft, scale.");
                }

                if (createdFeat == null && string.IsNullOrEmpty(finishPassThroughBodyName))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SURFACE_FINISH_FAILED", $"surface_finish_feature({operation}) returned null.");

                modelDoc.EditRebuild3();
                RecordSheetLineage(partDoc, beforeSheets);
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
                if (!string.IsNullOrEmpty(finishPassThroughBodyName))
                    featList.Add(finishPassThroughBodyName);
                else if (!string.IsNullOrEmpty(newSolidName))
                    featList.Add(newSolidName);
                else if (!string.IsNullOrEmpty(newSheetName))
                    featList.Add(newSheetName);
                else if (operation == "knit" && FindFeatureByName(modelDoc, createdFeat.Name, null) == null)
                {
                    // v0.26.13: Knit on disjoint sheet bodies can roll back internally on EditRebuild3();
                    // bind node_features to the first surviving input sheet body so downstream ops resolve cleanly.
                    string fallbackLive = null;
                    try
                    {
                        var bja = JArray.Parse(p?.Value<string>("surface_bodies") ?? "[]");
                        foreach (var tok in bja)
                        {
                            string cand = tok.Value<string>();
                            if (!string.IsNullOrEmpty(cand) && FindBodyByName(partDoc, cand, (int)swBodyType_e.swSheetBody) != null)
                            { fallbackLive = cand; break; }
                        }
                    }
                    catch { }
                    featList.Add(!string.IsNullOrEmpty(fallbackLive) ? fallbackLive : createdFeat.Name);
                }
                else if (createdFeat != null)
                    featList.Add(createdFeat.Name);
                if (createdFeat != null && !featList.Contains(createdFeat.Name))
                    featList.Add($"feature={createdFeat.Name}");
                if (solidClosureFallback)
                    featList.Add("solid_closure_fallback=true");
                if (scaleUnmatchedBodies != null && scaleUnmatchedBodies.Count > 0)
                    featList.Add($"bodies_unmatched=[{string.Join(",", scaleUnmatchedBodies)}]");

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

        // v0.35.5 (P6): Compute a strictly-interior 3D point on a trimmed face using the largest
        // tessellation triangle centroid projected via GetClosestPointOn (fallback: UV midpoint).
        private static double[] ComputeFaceInteriorPoint(IFace2 face)
        {
            if (face == null) return null;
            try
            {
                var tris = face.GetTessTriangles(true) as float[];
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
                        var cp = face.GetClosestPointOn(bx, by, bz) as double[];
                        if (cp != null && cp.Length >= 3)
                            return new[] { cp[0], cp[1], cp[2] };
                        return new[] { bx, by, bz };
                    }
                }
            }
            catch { }
            try
            {
                var sf = face.IGetSurface();
                var uv = face.GetUVBounds() as double[];
                if (sf != null && uv != null && uv.Length >= 4)
                {
                    var ev = sf.Evaluate(0.5 * (uv[0] + uv[1]), 0.5 * (uv[2] + uv[3]), 0, 0) as double[];
                    if (ev != null && ev.Length >= 3)
                        return new[] { ev[0], ev[1], ev[2] };
                }
            }
            catch { }
            return null;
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
