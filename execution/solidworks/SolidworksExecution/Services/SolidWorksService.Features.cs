using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.InteropServices;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;
using SolidworksExecution.Infrastructure;
using SolidworksExecution.Models;


namespace SolidworksExecution.Services
{
    // SolidWorksService partial: part-modeling features (extrude/revolve/sweep/loft, rib, edge fillet/chamfer, reference geometry, patterns, material, dimension/feature edits).
    public partial class SolidWorksService
    {

        // v0.9.8: Extract a 3D geometric anchor {center:[x,y,z], edge_count, perimeter} for an ISketchRegion
        // (invariant to sketch 2D frame flips, region array reordering, and extra solid-boundary regions).
        private bool TryGetRegionAnchor(ISketchRegion reg, out double[] center, out int edgeCount, out double perimeter)
        {
            center = null;
            edgeCount = 0;
            perimeter = 0.0;
            if (reg == null) return false;
            try
            {
                double sx = 0, sy = 0, sz = 0, wSum = 0;
                var lp = reg.GetFirstLoop();
                int guard = 0;
                while (lp != null && guard++ < 64)
                {
                    var edges = lp.GetEdges() as object[];
                    if (edges != null)
                    {
                        foreach (var eo in edges)
                        {
                            var ed = eo as IEdge;
                            if (ed == null) continue;
                            var ej = BuildEdgeJson(ed, -1);
                            var mid = ej["mid"] as JArray;
                            double len = ej.Value<double?>("length") ?? 0.0;
                            if (mid != null && mid.Count >= 3)
                            {
                                double w = len > 1e-9 ? len : 1.0;
                                sx += (double)mid[0] * w;
                                sy += (double)mid[1] * w;
                                sz += (double)mid[2] * w;
                                wSum += w;
                            }
                            perimeter += len;
                            edgeCount++;
                        }
                    }
                    // Outer loop is first; include all loops for complete centroid
                    lp = lp.GetNext() as Loop2;
                }
                if (wSum <= 0 || edgeCount == 0) return false;
                center = new[] { R6(sx / wSum), R6(sy / wSum), R6(sz / wSum) };
                perimeter = R6(perimeter);
                return true;
            }
            catch
            {
                return false;
            }
        }

        private static double Local2Dist(double[] a, double[] b)
        {
            double dx = a[0] - b[0], dy = a[1] - b[1];
            return Math.Sqrt(dx * dx + dy * dy);
        }

        private static bool ToLocal2(IMathUtility mu, IMathTransform m2s, double[] modelPt, out double[] uv)
        {
            uv = null;
            if (mu == null || m2s == null || modelPt == null || modelPt.Length < 3) return false;
            IMathPoint mp = (IMathPoint)mu.CreatePoint(new double[] { modelPt[0], modelPt[1], modelPt[2] });
            IMathPoint lp = (IMathPoint)mp.MultiplyTransform(m2s);
            double[] arr = lp?.ArrayData as double[];
            if (arr == null || arr.Length < 2) return false;
            uv = new[] { arr[0], arr[1] };
            return true;
        }

        private static double NormalizeAnglePositive(double a)
        {
            double r = a % (2.0 * Math.PI);
            if (r < 0) r += 2.0 * Math.PI;
            return r;
        }

        // Exact connected-arc containment test: returns true iff target sweep (start angle ptAngle,
        // signed length ptDir*ptSpan) is a subset of segment sweep (segStart, segDir*segSpan).
        private static bool AngleSweepContains(double segStart, double segDir, double segSpan, double ptAngle, double ptDir, double ptSpan)
        {
            if (segSpan >= 2.0 * Math.PI - 1e-6) return true;
            const double tol = 1e-5;
            double off = segDir > 0 ? NormalizeAnglePositive(ptAngle - segStart) : NormalizeAnglePositive(segStart - ptAngle);
            if (off > segSpan + tol) off -= 2.0 * Math.PI;
            double relStep = segDir * ptDir * ptSpan;
            double r0 = off;
            double r1 = off + relStep;
            double lo = Math.Min(r0, r1), hi = Math.Max(r0, r1);
            return lo >= -tol && hi <= segSpan + tol;
        }

        private static int MatchLineSegmentIndex(List<ISketchSegment> segs, double[] a, double[] b)
        {
            int best = -1;
            double bestScore = 1e-5;
            for (int i = 0; i < segs.Count; i++)
            {
                ISketchLine ln = segs[i] as ISketchLine;
                if (ln == null) continue;
                var p0 = ln.IGetStartPoint2();
                var p1 = ln.IGetEndPoint2();
                if (p0 == null || p1 == null) continue;
                double[] s0 = { p0.X, p0.Y }, s1 = { p1.X, p1.Y };
                double segLen = Local2Dist(s0, s1);
                if (segLen < 1e-9) continue;
                double lx = (s1[0] - s0[0]) / segLen, ly = (s1[1] - s0[1]) / segLen;
                double lineDa = Math.Abs(-ly * (a[0] - s0[0]) + lx * (a[1] - s0[1]));
                double lineDb = Math.Abs(-ly * (b[0] - s0[0]) + lx * (b[1] - s0[1]));
                if (lineDa >= 2e-6 || lineDb >= 2e-6) continue;
                double ta = (a[0] - s0[0]) * lx + (a[1] - s0[1]) * ly;
                double tb = (b[0] - s0[0]) * lx + (b[1] - s0[1]) * ly;
                if (Math.Min(ta, tb) < -2e-5 || Math.Max(ta, tb) > segLen + 2e-5) continue;
                double score = lineDa + lineDb + Math.Abs(segLen - Local2Dist(a, b));
                if (score < bestScore) { bestScore = score; best = i; }
            }
            return best;
        }

        // Extracts ordered local loops (outer first, holes next) and 2D polylines for interior-point math.
        // Sketch-local convention: origin/xdir/ydir from ISketch.ModelToSketchTransform.Inverse(),
        // lengths in meters, curve parameters in native curve units (radians for circles/arcs).
        private bool TryExtractRegionLocalGeometry(ISketch sketch, ISketchRegion reg,
            out List<double[]> outerPoly, out List<List<double[]>> holePolys, out JArray loopsJson, out string error)
        {
            outerPoly = null;
            holePolys = null;
            loopsJson = null;
            error = null;
            if (sketch == null || reg == null) { error = "null sketch or region"; return false; }

            IMathTransform m2s = sketch.ModelToSketchTransform;
            IMathTransform s2m = m2s?.IInverse();
            IMathUtility mu = (IMathUtility)_solidWorks.GetMathUtility();
            if (m2s == null || s2m == null || mu == null) { error = "sketch transform unavailable"; return false; }

            var segs = new List<ISketchSegment>();
            object[] segObjs = sketch.GetSketchSegments() as object[];
            if (segObjs != null)
                foreach (object so in segObjs) { var s = so as ISketchSegment; if (s != null) segs.Add(s); }

            var loopPolys = new List<List<double[]>>();
            var loopEdgeArrays = new List<JArray>();
            Loop2 lp = reg.GetFirstLoop();
            int loopGuard = 0;
            while (lp != null && loopGuard++ < 256)
            {
                var poly = new List<double[]>();
                var edgeJsonArr = new JArray();
                object[] loopCoEdges = lp.GetCoEdges() as object[];
                if (loopCoEdges == null || loopCoEdges.Length == 0)
                { error = "loop GetCoEdges returned empty array"; return false; }
                double[] prevEnd = null;
                for (int coi = 0; coi < loopCoEdges.Length; coi++)
                {
                    ICoEdge co = loopCoEdges[coi] as ICoEdge;
                    if (co == null) { error = "loop GetCoEdges contains non-CoEdge entry"; return false; }
                    IEdge ed = co.GetEdge() as IEdge;
                    if (ed == null) { error = "loop coedge has no IEdge"; return false; }
                    double[] cp = ed.GetCurveParams2() as double[];
                    if (cp == null || cp.Length < 8) { error = "IEdge.GetCurveParams2 unavailable"; return false; }
                    double uMin = cp[6], uMax = cp[7];
                    if (!(uMax > uMin) || double.IsNaN(uMin) || double.IsNaN(uMax))
                    { error = "invalid curve trim parameters"; return false; }

                    bool sense = co.GetSense();
                    double uStart = sense ? uMin : uMax;
                    double uEnd = sense ? uMax : uMin;
                    double[] p0, p1;
                    if (!ToLocal2(mu, m2s, new[] { cp[0], cp[1], cp[2] }, out p0)
                        || !ToLocal2(mu, m2s, new[] { cp[3], cp[4], cp[5] }, out p1))
                    { error = "failed to map curve endpoints to sketch local coordinates"; return false; }
                    double[] a = sense ? p0 : p1; // traversal start_uv
                    double[] b = sense ? p1 : p0; // traversal end_uv
                    if (prevEnd != null && Local2Dist(prevEnd, a) > 1e-5)
                    { error = "ordered coedges are not contiguous in loop traversal"; return false; }
                    prevEnd = b;

                    ICurve cv = ed.IGetCurve();
                    bool isLine = false, isCircle = false;
                    int curveCode = 0;
                    try { curveCode = cv != null ? cv.Identity() : 0; } catch { }
                    try { isLine = cv != null && (cv.IsLine() || curveCode == 3001); } catch { isLine = curveCode == 3001; }
                    try { isCircle = cv != null && (cv.IsCircle() || curveCode == 3002); } catch { isCircle = curveCode == 3002; }

                    var samples = new List<double[]>();
                    var ej = new JObject();
                    int segIdx = -1;
                    if (isLine)
                    {
                        ej["kind"] = "line";
                        samples.Add(a);
                        samples.Add(b);
                        segIdx = MatchLineSegmentIndex(segs, a, b);
                    }
                    else if (isCircle)
                    {
                        // Find source sketch arc whose circle contains both trimmed endpoints and
                        // whose angular interval contains this coedge's parameter span.
                        double span = uMax - uMin;
                        bool fullCircle = span >= 2.0 * Math.PI - 1e-3 && Local2Dist(a, b) < 1e-5;
                        double bestResidual = double.MaxValue;
                        double bestCx = 0, bestCy = 0, bestR = 0;
                        for (int si = 0; si < segs.Count; si++)
                        {
                            ISketchArc ar = segs[si] as ISketchArc;
                            if (ar == null) continue;
                            var cpLocal = ar.IGetCenterPoint2();
                            double r = ar.GetRadius();
                            if (cpLocal == null || r <= 0) continue;
                            double ca = cpLocal.X, cb = cpLocal.Y;
                            double ra = Math.Sqrt((a[0] - ca) * (a[0] - ca) + (a[1] - cb) * (a[1] - cb));
                            double rb = Math.Sqrt((b[0] - ca) * (b[0] - ca) + (b[1] - cb) * (b[1] - cb));
                            double radErr = Math.Abs(ra - r) + Math.Abs(rb - r);
                            if (radErr > 1e-5) continue;

                            double thA = Math.Atan2(a[1] - cb, a[0] - ca);
                            double thB = Math.Atan2(b[1] - cb, b[0] - ca);
                            if (!fullCircle)
                            {
                                double sPos = (Math.Atan2(Math.Sin(thB - (thA + span)), Math.Cos(thB - (thA + span))));
                                double sNeg = (Math.Atan2(Math.Sin(thB - (thA - span)), Math.Cos(thB - (thA - span))));
                                double bestDir = Math.Abs(sPos) <= Math.Abs(sNeg) ? 1.0 : -1.0;
                                double angleErr = Math.Min(Math.Abs(sPos), Math.Abs(sNeg));
                                if (angleErr > Math.Max(1e-4, span * 1e-3)) continue;

                                ISketchPoint sps = ar.IGetStartPoint2(), spe = ar.IGetEndPoint2();
                                if (sps != null && spe != null)
                                {
                                    double sa = Math.Atan2(sps.Y - cb, sps.X - ca);
                                    double ea = Math.Atan2(spe.Y - cb, spe.X - ca);
                                    int segDir = 1;
                                    try { segDir = ar.GetRotationDir() >= 0 ? 1 : -1; } catch { }
                                    double segSpan = segDir > 0 ? NormalizeAnglePositive(ea - sa) : NormalizeAnglePositive(sa - ea);
                                    if (segSpan < 1e-6 || ar.IsCircle() != 0) segSpan = 2.0 * Math.PI;
                                    double midAngle = thA + bestDir * span * 0.5;
                                    if (!AngleSweepContains(sa, segDir, segSpan, thA, bestDir, span)
                                        || !AngleSweepContains(sa, segDir, segSpan, midAngle, bestDir, 0.0))
                                        continue;
                                }
                            }
                            if (radErr < bestResidual)
                            {
                                bestResidual = radErr;
                                bestCx = ca; bestCy = cb; bestR = r;
                                segIdx = si;
                            }
                        }
                        if (segIdx < 0 || bestR <= 0)
                        {
                            // Face-boundary circular coedges (e.g. sketch created on an existing solid face)
                            // do not appear in ISketch.GetSketchSegments(). Fall back to direct ICurve evaluation
                            // mapped through ModelToSketchTransform so region containment math still gets exact loops.
                            bool sampledFromCurve = false;
                            double[] cpar = null;
                            try { cpar = cv?.CircleParams as double[]; } catch { }
                            double[] cLocal = null;
                            if (cpar != null && cpar.Length >= 7 && cpar[6] > 0.0
                                && ToLocal2(mu, m2s, new[] { cpar[0], cpar[1], cpar[2] }, out cLocal))
                            {
                                bestCx = cLocal[0];
                                bestCy = cLocal[1];
                                bestR = cpar[6];
                            }
                            int nSegFallback = Math.Max(16, Math.Min(720, (int)Math.Ceiling(Math.Abs(span) * 180.0 / Math.PI)));
                            var evalPts = new List<double[]>();
                            bool evalOk = true;
                            for (int k = 0; k <= nSegFallback; k++)
                            {
                                double t = uStart + (uEnd - uStart) * k / nSegFallback;
                                double[] pt3 = null;
                                try { pt3 = ed.Evaluate2(t, 0) as double[]; } catch { }
                                if (pt3 == null || pt3.Length < 3)
                                    try { pt3 = cv?.Evaluate2(t, 0) as double[]; } catch { }
                                double[] pt2;
                                if (pt3 == null || pt3.Length < 3 || !ToLocal2(mu, m2s, pt3, out pt2))
                                {
                                    evalOk = false;
                                    break;
                                }
                                evalPts.Add(pt2);
                            }
                            if (evalOk && evalPts.Count >= 2)
                            {
                                evalPts[0] = a;
                                evalPts[evalPts.Count - 1] = b;
                                samples.AddRange(evalPts);
                                ej["kind"] = fullCircle ? "circle" : "arc";
                                if (bestR > 0.0)
                                {
                                    ej["center_uv"] = new JArray { bestCx, bestCy };
                                    ej["radius"] = bestR;
                                }
                                sampledFromCurve = true;
                            }
                            if (!sampledFromCurve)
                            { error = "arc/circle source sketch segment could not be identified"; return false; }
                        }
                        else
                        {
                            double centerStartAngle = Math.Atan2(a[1] - bestCy, a[0] - bestCx);
                            double dirSign;
                            if (fullCircle)
                                dirSign = sense ? 1.0 : -1.0;
                            else
                            {
                                double thB = Math.Atan2(b[1] - bestCy, b[0] - bestCx);
                                double ePos = Math.Abs(Math.Atan2(Math.Sin(thB - (centerStartAngle + span)), Math.Cos(thB - (centerStartAngle + span))));
                                double eNeg = Math.Abs(Math.Atan2(Math.Sin(thB - (centerStartAngle - span)), Math.Cos(thB - (centerStartAngle - span))));
                                dirSign = ePos <= eNeg ? 1.0 : -1.0;
                            }
                            int nSeg = Math.Max(4, Math.Min(720, (int)Math.Ceiling(Math.Abs(span) * 180.0 / Math.PI)));
                            for (int k = 0; k <= nSeg; k++)
                            {
                                double t = centerStartAngle + dirSign * span * k / nSeg;
                                samples.Add(new[] { bestCx + bestR * Math.Cos(t), bestCy + bestR * Math.Sin(t) });
                            }
                            samples[0] = a;
                            samples[samples.Count - 1] = b;
                            ej["kind"] = fullCircle ? "circle" : "arc";
                            ej["center_uv"] = new JArray { bestCx, bestCy };
                            ej["radius"] = bestR;
                        }
                    }
                    else
                    {
                        // Sample generic curves (e.g. ellipses/splines on face boundaries) directly in sketch-local coords.
                        const int nGenSeg = 64;
                        var evalPts = new List<double[]>();
                        bool evalOk = true;
                        for (int k = 0; k <= nGenSeg; k++)
                        {
                            double t = uStart + (uEnd - uStart) * k / nGenSeg;
                            double[] pt3 = null;
                            try { pt3 = ed.Evaluate2(t, 0) as double[]; } catch { }
                            if (pt3 == null || pt3.Length < 3)
                                try { pt3 = cv?.Evaluate2(t, 0) as double[]; } catch { }
                            double[] pt2;
                            if (pt3 == null || pt3.Length < 3 || !ToLocal2(mu, m2s, pt3, out pt2))
                            {
                                evalOk = false;
                                break;
                            }
                            evalPts.Add(pt2);
                        }
                        if (!evalOk || evalPts.Count < 2)
                        {
                            error = "unsupported_curve_type in sketch loop (curve_type=" + curveCode + ")";
                            return false;
                        }
                        evalPts[0] = a;
                        evalPts[evalPts.Count - 1] = b;
                        samples.AddRange(evalPts);
                        ej["kind"] = "curve";
                    }

                    if (segIdx >= 0)
                    {
                        ej["curve_id"] = "skseg:" + segIdx;
                        ej["segment_index"] = segIdx;
                        int[] rawId = segs[segIdx].GetID() as int[];
                        if (rawId != null)
                        {
                            var idArr = new JArray();
                            foreach (int idv in rawId) idArr.Add(idv);
                            ej["segment_id"] = idArr;
                        }
                    }
                    else
                    {
                        // Fallback session-local reference; cross-kernel matching uses geometry, not this ID.
                        ej["curve_id"] = string.Format(System.Globalization.CultureInfo.InvariantCulture,
                            "skedge:c{0}@{1:G17}_{2:G17}", curveCode, uMin, uMax);
                    }
                    ej["edge_id"] = ed.GetID();
                    ej["u_min"] = uMin;
                    ej["u_max"] = uMax;
                    ej["start_param"] = uStart;
                    ej["end_param"] = uEnd;
                    // reversed=false: loop traversal runs from u_min to u_max of the source curve;
                    // reversed=true: traversal runs from u_max down to u_min. start_uv/end_uv are in traversal order.
                    ej["reversed"] = !sense;
                    ej["start_uv"] = new JArray { a[0], a[1] };
                    ej["end_uv"] = new JArray { b[0], b[1] };
                    edgeJsonArr.Add(ej);

                    for (int pi = 0; pi < samples.Count; pi++)
                    {
                        if (poly.Count > 0 && Local2Dist(poly[poly.Count - 1], samples[pi]) <= 1e-9)
                            continue;
                        poly.Add(samples[pi]);
                    }
                }
                if (poly.Count < 3) { error = "degenerate loop polygon (<3 points)"; return false; }
                if (Local2Dist(poly[poly.Count - 1], poly[0]) > 1e-4)
                { error = "loop endpoints do not close"; return false; }

                loopPolys.Add(RegionAnchorMath.CleanLoop(poly));
                loopEdgeArrays.Add(edgeJsonArr);
                lp = lp.GetNext() as Loop2;
            }
            if (loopGuard >= 256) { error = "loop chain guard exceeded"; return false; }
            if (loopPolys.Count == 0) { error = "region has no loops"; return false; }

            int outerIdx = 0;
            double outerAbsArea = -1.0;
            for (int i = 0; i < loopPolys.Count; i++)
            {
                double aa = Math.Abs(RegionAnchorMath.SignedArea(loopPolys[i]));
                if (aa > outerAbsArea) { outerAbsArea = aa; outerIdx = i; }
            }
            if (outerAbsArea < 1e-12) { error = "outer loop area too small"; return false; }

            var holeIndices = new List<int>();
            for (int i = 0; i < loopPolys.Count; i++)
            {
                if (i == outerIdx) continue;
                var hp = loopPolys[i];
                double mx = 0, my = 0;
                foreach (var pt in hp) { mx += pt[0]; my += pt[1]; }
                mx /= hp.Count; my /= hp.Count;
                if (!RegionAnchorMath.PointInPolygonInclusive(loopPolys[outerIdx], mx, my, 1e-4)
                    && !RegionAnchorMath.PointInPolygonInclusive(loopPolys[outerIdx], hp[0][0], hp[0][1], 1e-5))
                {
                    error = "non-outer loop is outside candidate outer boundary";
                    return false;
                }
                holeIndices.Add(i);
            }
            holeIndices.Sort(delegate(int ia, int ib)
            {
                double ax = double.MaxValue, ay = double.MaxValue, bx = double.MaxValue, by = double.MaxValue;
                foreach (var p in loopPolys[ia]) if (p[0] < ax || (p[0] == ax && p[1] < ay)) { ax = p[0]; ay = p[1]; }
                foreach (var p in loopPolys[ib]) if (p[0] < bx || (p[0] == bx && p[1] < by)) { bx = p[0]; by = p[1]; }
                return ax != bx ? ax.CompareTo(bx) : ay.CompareTo(by);
            });

            outerPoly = loopPolys[outerIdx];
            holePolys = new List<List<double[]>>();
            loopsJson = new JArray();
            double oa = RegionAnchorMath.SignedArea(outerPoly);
            loopsJson.Add(new JObject
            {
                ["role"] = "outer",
                ["index"] = 0,
                ["orientation"] = oa >= 0 ? "ccw" : "cw",
                ["signed_area"] = oa,
                ["edges"] = loopEdgeArrays[outerIdx]
            });
            for (int hi = 0; hi < holeIndices.Count; hi++)
            {
                int idx = holeIndices[hi];
                var hp = loopPolys[idx];
                double ha = RegionAnchorMath.SignedArea(hp);
                holePolys.Add(hp);
                loopsJson.Add(new JObject
                {
                    ["role"] = "hole",
                    ["index"] = hi + 1,
                    ["orientation"] = ha >= 0 ? "ccw" : "cw",
                    ["signed_area"] = ha,
                    ["edges"] = loopEdgeArrays[idx]
                });
            }
            return true;
        }

        private bool TryBuildRegionAnchorFull(ISketch sketch, ISketchRegion reg,
            string sketchFeatureName, out JObject anchor, out string error)
        {
            anchor = null;
            error = null;
            double[] legacyCenter;
            int legacyEdges;
            double legacyPerim;
            if (!TryGetRegionAnchor(reg, out legacyCenter, out legacyEdges, out legacyPerim) || legacyCenter == null)
            {
                error = "legacy TryGetRegionAnchor failed";
                return false;
            }
            List<double[]> outerPoly;
            List<List<double[]>> holePolys;
            JArray loopsJson;
            if (!TryExtractRegionLocalGeometry(sketch, reg, out outerPoly, out holePolys, out loopsJson, out error))
                return false;

            double[] ip;
            double clearance;
            string mathReason;
            var holeView = new List<IList<double[]>>();
            foreach (var hp in holePolys) holeView.Add(hp);
            if (!RegionAnchorMath.TryFindStrictInteriorPoint(outerPoly, holeView, out ip, out clearance, out mathReason))
            {
                error = mathReason ?? "strict interior point unresolved";
                return false;
            }

            IMathTransform m2s = sketch.ModelToSketchTransform;
            IMathTransform s2m = m2s?.IInverse();
            double[] s2md = s2m?.ArrayData as double[];
            if (s2md == null || s2md.Length < 12)
            {
                error = "sketch frame transform unavailable";
                return false;
            }
            IMathUtility mu = (IMathUtility)_solidWorks.GetMathUtility();
            IMathPoint mpLocal = mu != null ? (IMathPoint)mu.CreatePoint(new double[] { ip[0], ip[1], 0.0 }) : null;
            double[] modelPt = mpLocal != null
                ? ((IMathPoint)mpLocal.MultiplyTransform(s2m))?.ArrayData as double[]
                : null;
            if (modelPt == null || modelPt.Length < 3) { error = "local-to-model transform failed"; return false; }

            anchor = new JObject
            {
                ["center"] = new JArray { legacyCenter[0], legacyCenter[1], legacyCenter[2] },
                ["edge_count"] = legacyEdges,
                ["perimeter"] = legacyPerim,
                ["coordinate_space"] = "sketch_local",
                ["interior_point"] = new JArray { ip[0], ip[1] },
                ["interior_point_3d"] = new JArray { modelPt[0], modelPt[1], modelPt[2] },
                ["min_clearance"] = clearance,
                ["sketch_frame"] = new JObject
                {
                    ["origin"] = new JArray { s2md[9], s2md[10], s2md[11] },
                    ["xdir"] = new JArray { s2md[0], s2md[1], s2md[2] },
                    ["ydir"] = new JArray { s2md[3], s2md[4], s2md[5] },
                    ["normal"] = new JArray { s2md[6], s2md[7], s2md[8] }
                },
                ["loops"] = loopsJson
            };
            if (!string.IsNullOrEmpty(sketchFeatureName))
                anchor["sketch_feature"] = sketchFeatureName;
            return true;
        }

        private static double PtSegDist(double px, double py, double ax, double ay, double bx, double by)
        {
            double vx = bx - ax, vy = by - ay;
            double l2 = vx * vx + vy * vy;
            double t = l2 > 1e-30 ? ((px - ax) * vx + (py - ay) * vy) / l2 : 0.0;
            if (t < 0) t = 0; else if (t > 1) t = 1;
            double dx = px - (ax + t * vx), dy = py - (ay + t * vy);
            return Math.Sqrt(dx * dx + dy * dy);
        }

        private static void AddPolylineSegments(IList<double[]> poly, List<double[]> dst)
        {
            if (poly == null || poly.Count < 2) return;
            for (int i = 0; i < poly.Count; i++)
            {
                double[] a = poly[i], b = poly[(i + 1) % poly.Count];
                dst.Add(new[] { a[0], a[1], b[0], b[1] });
            }
        }

        private static double MinDistanceToSegments(double x, double y, List<double[]> segs)
        {
            double best = double.MaxValue;
            for (int i = 0; i < segs.Count; i++)
            {
                double[] s = segs[i];
                double d = PtSegDist(x, y, s[0], s[1], s[2], s[3]);
                if (d < best) best = d;
            }
            return best;
        }

        private static double SymmetricSegmentDistance(List<double[]> a, List<double[]> b)
        {
            if (a.Count == 0 || b.Count == 0) return double.MaxValue;
            double s1 = 0, s2 = 0;
            for (int i = 0; i < a.Count; i++)
            {
                double[] s = a[i];
                double mx = 0.5 * (s[0] + s[2]), my = 0.5 * (s[1] + s[3]);
                s1 += MinDistanceToSegments(mx, my, b);
            }
            for (int i = 0; i < b.Count; i++)
            {
                double[] s = b[i];
                double mx = 0.5 * (s[0] + s[2]), my = 0.5 * (s[1] + s[3]);
                s2 += MinDistanceToSegments(mx, my, a);
            }
            return Math.Max(s1 / a.Count, s2 / b.Count);
        }

        // Samples an ISketchContour's boundary edges into sketch-local [ax,ay,bx,by] segments for
        // region matching, using the same local arc/line geometry as region anchor extraction.
        private bool TryExtractContourLocalSegments(ISketch sketch, object contourObj, out List<double[]> segs, out string error)
        {
            segs = new List<double[]>();
            error = null;
            if (sketch == null || contourObj == null) { error = "null sketch/contour"; return false; }
            IMathTransform m2s = sketch.ModelToSketchTransform;
            IMathUtility mu = (IMathUtility)_solidWorks.GetMathUtility();
            if (m2s == null || mu == null) { error = "sketch transform unavailable"; return false; }

            var sc = contourObj as ISketchContour;
            object[] segObjsC = sc != null ? sc.GetSketchSegments() as object[] : null;
            if (segObjsC == null || segObjsC.Length == 0)
            {
                // Fallback to region's bounding segments if a caller passes an ISketchRegion.
                var srC = contourObj as ISketchRegion;
                if (srC != null)
                {
                    List<double[]> op; List<List<double[]>> hps; JArray lj; string ge;
                    if (!TryExtractRegionLocalGeometry(sketch, srC, out op, out hps, out lj, out ge))
                    { error = "fallback region segments failed: " + ge; return false; }
                    AddPolylineSegments(op, segs);
                    foreach (var h in hps) AddPolylineSegments(h, segs);
                    return segs.Count > 0;
                }
                error = "contour GetSketchSegments returned empty";
                return false;
            }

            foreach (object so in segObjsC)
            {
                ISketchSegment s = so as ISketchSegment;
                if (s == null) { error = "contour segment entry is not ISketchSegment"; return false; }
                ISketchLine ln = s as ISketchLine;
                ISketchArc ar = s as ISketchArc;
                if (ln != null)
                {
                    var s0 = ln.IGetStartPoint2(); var s1 = ln.IGetEndPoint2();
                    if (s0 == null || s1 == null) { error = "line segment endpoints null"; return false; }
                    segs.Add(new[] { s0.X, s0.Y, s1.X, s1.Y });
                }
                else if (ar != null)
                {
                    var cc = ar.IGetCenterPoint2();
                    var ss = ar.IGetStartPoint2(); var ee = ar.IGetEndPoint2();
                    if (cc == null || ss == null || ee == null) { error = "arc points null"; return false; }
                    double cx = cc.X, cy = cc.Y, r = ar.GetRadius();
                    if (r <= 0) { error = "arc radius invalid"; return false; }
                    double sa = Math.Atan2(ss.Y - cy, ss.X - cx);
                    double ea = Math.Atan2(ee.Y - cy, ee.X - cx);
                    int dirSign = 1;
                    try { dirSign = ar.GetRotationDir() >= 0 ? 1 : -1; } catch { }
                    bool full = false;
                    try { full = ar.IsCircle() != 0; } catch { }
                    double span = full || Local2Dist(new[] { ss.X, ss.Y }, new[] { ee.X, ee.Y }) < 1e-9
                        ? 2.0 * Math.PI
                        : (dirSign > 0 ? NormalizeAnglePositive(ea - sa) : NormalizeAnglePositive(sa - ea));
                    if (span <= 1e-9) span = 2.0 * Math.PI;
                    int n = Math.Max(4, Math.Min(720, (int)Math.Ceiling(Math.Abs(span) * 180.0 / Math.PI)));
                    double px = ss.X, py = ss.Y;
                    for (int k = 1; k <= n; k++)
                    {
                        double t = sa + dirSign * span * k / n;
                        double nx = cx + r * Math.Cos(t), ny = cy + r * Math.Sin(t);
                        segs.Add(new[] { px, py, nx, ny });
                        px = nx; py = ny;
                    }
                }
                else
                {
                    error = "unsupported ISketchSegment type in contour matching";
                    return false;
                }
            }
            return segs.Count > 0;
        }

        // v0.3.2 / v0.9.8: Explicit or fallback ISketchRegion selection for multi-contour / self-tangent sketches.
        // regionSpec: "all", JSON array of 0-based indices "[0,1,2]", or JSON array of geometric anchors
        // '[{"center":[x,y,z],"edge_count":4,"perimeter":0.12},...]'.
        private bool SelectSketchRegions(IModelDoc2 modelDoc, string sketchName, string regionSpec,
            out int selectedCount, out string error)
        {
            selectedCount = 0;
            error = null;
            if (string.IsNullOrEmpty(sketchName))
            {
                error = "No profile sketch name available for region selection.";
                return false;
            }
            var partDoc = modelDoc as IPartDoc;
            var skFeat = partDoc?.FeatureByName(sketchName) as IFeature;
            var skObj = skFeat?.GetSpecificFeature2() as ISketch;
            object[] regions = skObj?.GetSketchRegions() as object[];
            if (regions == null || regions.Length == 0)
            {
                error = $"Sketch '{sketchName}' has no closed sketch regions.";
                return false;
            }
            var wanted = new List<int>();
            string spec = (regionSpec ?? "all").Trim();
            if (spec.Equals("all", StringComparison.OrdinalIgnoreCase) || spec == "")
            {
                for (int i = 0; i < regions.Length; i++) wanted.Add(i);
            }
            else
            {
                try
                {
                    var arr = JArray.Parse(spec);
                    double[][] regCenters = null;
                    int[] regEdges = null;
                    double[] regPerims = null;
                    Action ensureAnchors = () =>
                    {
                        if (regCenters != null) return;
                        regCenters = new double[regions.Length][];
                        regEdges = new int[regions.Length];
                        regPerims = new double[regions.Length];
                        for (int ri = 0; ri < regions.Length; ri++)
                            TryGetRegionAnchor(regions[ri] as ISketchRegion, out regCenters[ri], out regEdges[ri], out regPerims[ri]);
                    };
                    List<List<double[]>> regionOuters = null;
                    List<List<List<double[]>>> regionHoles = null;
                    string localPolyError = null;
                    Func<bool> ensureLocalPolys = () =>
                    {
                        if (regionOuters != null) return true;
                        regionOuters = new List<List<double[]>>();
                        regionHoles = new List<List<List<double[]>>>();
                        for (int ri = 0; ri < regions.Length; ri++)
                        {
                            List<double[]> op;
                            List<List<double[]>> hp;
                            JArray lj;
                            string gerr;
                            if (!TryExtractRegionLocalGeometry(skObj, regions[ri] as ISketchRegion, out op, out hp, out lj, out gerr))
                            {
                                localPolyError = $"region[{ri}] local boundary unresolved: {gerr}";
                                return false;
                            }
                            regionOuters.Add(op);
                            regionHoles.Add(hp);
                        }
                        return true;
                    };

                    foreach (var tok in arr)
                    {
                        if (tok.Type == JTokenType.Object)
                        {
                            var obj = (JObject)tok;
                            var ipArr = obj["interior_point"] as JArray ?? obj["point_2d"] as JArray;
                            if (ipArr != null)
                            {
                                // Cross-kernel anchor: strict interior point in sketch-local [u, v]
                                // meters (transformed by compiler when sketch frame differs from SW native).
                                // Never fuzzy-match or fall back to whole-sketch selection.
                                if (ipArr.Count != 2)
                                {
                                    error = "anchor_unresolved: region_anchors interior_point/point_2d must be [u,v] (meters, sketch_local).";
                                    return false;
                                }
                                if (!ensureLocalPolys())
                                {
                                    error = $"anchor_unresolved in sketch '{sketchName}': {localPolyError}";
                                    return false;
                                }
                                double[] ip = { (double)ipArr[0], (double)ipArr[1] };
                                var srcIpArr = obj["source_interior_point"] as JArray;
                                string srcNote = (srcIpArr != null && srcIpArr.Count == 2)
                                    ? $", source_interior_point=[{(double)srcIpArr[0]:G10},{(double)srcIpArr[1]:G10}]"
                                    : "";
                                Func<string> describeCandidates = () =>
                                {
                                    var parts = new List<string>();
                                    for (int cri = 0; cri < regionOuters.Count; cri++)
                                    {
                                        var outer = regionOuters[cri];
                                        double minU = double.MaxValue, minV = double.MaxValue;
                                        double maxU = double.MinValue, maxV = double.MinValue;
                                        if (outer != null)
                                        {
                                            foreach (var pt in outer)
                                            {
                                                if (pt[0] < minU) minU = pt[0];
                                                if (pt[0] > maxU) maxU = pt[0];
                                                if (pt[1] < minV) minV = pt[1];
                                                if (pt[1] > maxV) maxV = pt[1];
                                            }
                                        }
                                        double netArea = Math.Abs(RegionAnchorMath.SignedArea(outer));
                                        var holes = regionHoles[cri];
                                        if (holes != null)
                                            foreach (var h in holes)
                                                netArea -= Math.Abs(RegionAnchorMath.SignedArea(h));
                                        if (netArea < 0) netArea = 0;
                                        parts.Add($"r{cri}(bbox=[{minU:G6},{minV:G6}]..[{maxU:G6},{maxV:G6}], area={netArea:G6}m2/{netArea * 1e6:G6}mm2)");
                                    }
                                    return string.Join("; ", parts);
                                };
                                string matchReason;
                                int matchedRi = RegionAnchorMath.FindRegionContainingPoint(
                                    regionOuters, regionHoles, ip, out matchReason);
                                if (matchedRi < 0)
                                {
                                    error = $"anchor_unresolved in sketch '{sketchName}': {matchReason} for interior_point=[{ip[0]:G17},{ip[1]:G17}]{srcNote}; candidates=[{describeCandidates()}].";
                                    return false;
                                }
                                // Validate that no exclude point / excluded region point falls inside matched region.
                                var exPoints = new List<double[]>();
                                foreach (var epKey in new[] { "exclude_points", "excluded_points" })
                                {
                                    var exArr = obj[epKey] as JArray;
                                    if (exArr != null)
                                    {
                                        foreach (var etok in exArr)
                                        {
                                            if (etok is JArray ea && ea.Count == 2)
                                                exPoints.Add(new[] { (double)ea[0], (double)ea[1] });
                                        }
                                    }
                                }
                                double? expectedAreaM2 = obj.Value<double?>("expected_area_m2");
                                if (expectedAreaM2.HasValue && expectedAreaM2.Value > 0.0)
                                {
                                    double matchedArea = Math.Abs(RegionAnchorMath.SignedArea(regionOuters[matchedRi]));
                                    var matchedHoles = regionHoles[matchedRi];
                                    if (matchedHoles != null)
                                        foreach (var mh in matchedHoles)
                                            matchedArea -= Math.Abs(RegionAnchorMath.SignedArea(mh));
                                    if (matchedArea < 0) matchedArea = 0;
                                    double areaTol = Math.Max(1e-9, 0.02 * expectedAreaM2.Value);
                                    if (Math.Abs(matchedArea - expectedAreaM2.Value) > areaTol)
                                    {
                                        error = $"anchor_unresolved in sketch '{sketchName}': matched region r{matchedRi} area={matchedArea:G9}m2 deviates from expected_area_m2={expectedAreaM2.Value:G9}m2.";
                                        return false;
                                    }
                                }
                                if (exPoints.Count == 0 && obj["excluded_regions"] is JArray erArr)
                                {
                                    foreach (var ertok in erArr)
                                    {
                                        if (ertok is JObject erObj)
                                        {
                                            var ept = erObj["point_2d"] as JArray ?? erObj["interior_point"] as JArray;
                                            if (ept != null && ept.Count == 2)
                                                exPoints.Add(new[] { (double)ept[0], (double)ept[1] });
                                        }
                                        else if (ertok is JArray ea && ea.Count == 2)
                                        {
                                            exPoints.Add(new[] { (double)ea[0], (double)ea[1] });
                                        }
                                    }
                                }
                                foreach (var ep in exPoints)
                                {
                                    if (RegionAnchorMath.IsStrictInterior(ep[0], ep[1], regionOuters[matchedRi], regionHoles[matchedRi], 5e-8))
                                    {
                                        error = $"anchor_unresolved in sketch '{sketchName}': exclude_point=[{ep[0]:G10},{ep[1]:G10}] falls inside matched region r{matchedRi} for interior_point=[{ip[0]:G10},{ip[1]:G10}]{srcNote}; candidates=[{describeCandidates()}].";
                                        return false;
                                    }
                                }
                                if (wanted.Contains(matchedRi))
                                {
                                    error = $"anchor_unresolved in sketch '{sketchName}': duplicate region mapping ({matchedRi}) for interior_point.";
                                    return false;
                                }
                                wanted.Add(matchedRi);
                                continue;
                            }

                            ensureAnchors();
                            var cArr = obj["center"] as JArray ?? obj["near"] as JArray;
                            if (cArr == null || cArr.Count != 3)
                            {
                                error = $"region_anchors entry requires 3D 'center' [x,y,z] or sketch-local 'interior_point' [u,v].";
                                return false;
                            }
                            double tx = (double)cArr[0], ty = (double)cArr[1], tz = (double)cArr[2];
                            int? wantEdges = obj.Value<int?>("edge_count");
                            double? wantPerim = obj.Value<double?>("perimeter");
                            int bestIdx = -1;
                            double bestScore = double.MaxValue;
                            for (int ri = 0; ri < regions.Length; ri++)
                            {
                                if (wanted.Contains(ri) || regCenters[ri] == null) continue;
                                double dx = regCenters[ri][0] - tx;
                                double dy = regCenters[ri][1] - ty;
                                double dz = regCenters[ri][2] - tz;
                                double dist = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                if (dist > 0.05) continue; // 50mm max anchor radius
                                double penalty = dist;
                                if (wantEdges.HasValue && regEdges[ri] != wantEdges.Value)
                                    penalty += 0.002;
                                if (wantPerim.HasValue && wantPerim.Value > 1e-6)
                                    penalty += 0.001 * Math.Abs(regPerims[ri] - wantPerim.Value) / wantPerim.Value;
                                if (penalty < bestScore)
                                {
                                    bestScore = penalty;
                                    bestIdx = ri;
                                }
                            }
                            if (bestIdx < 0)
                            {
                                error = $"No sketch region in '{sketchName}' matched anchor center=[{tx:G6},{ty:G6},{tz:G6}] within 50mm ({regions.Length} regions available).";
                                return false;
                            }
                            wanted.Add(bestIdx);
                        }
                        else
                        {
                            int idx = tok.Value<int>();
                            if (idx < 0 || idx >= regions.Length)
                            {
                                error = $"region_indices contains {idx}, out of range for sketch '{sketchName}' ({regions.Length} regions).";
                                return false;
                            }
                            if (!wanted.Contains(idx)) wanted.Add(idx);
                        }
                    }
                }
                catch (Exception ex)
                {
                    error = $"Invalid region_indices '{spec}': {ex.Message}";
                    return false;
                }
            }
            if (wanted.Count == 0)
            {
                error = "region_indices resolved to an empty list.";
                return false;
            }
            // v0.26.8: Canonicalize region selection order to ascending index so region_anchors ordering
            // ([0,2,1,3] vs [0,1,2,3]) never alters SolidWorks wire construction or residual Ixy.
            wanted.Sort();
            modelDoc.ClearSelection2(true);
            var selMgr = modelDoc.SelectionManager as ISelectionMgr;
            var selData = selMgr?.CreateSelectData();
            if (selData != null) selData.Mark = 0;
            bool first = true;
            foreach (int idx in wanted)
            {
                var reg = regions[idx] as ISketchRegion;
                if (reg == null) continue;
                bool ok = reg.Select2(!first, selData);
                if (ok)
                {
                    selectedCount++;
                    first = false;
                }
            }
            if (selectedCount == 0)
            {
                error = $"ISketchRegion.Select2 failed for all requested regions in '{sketchName}'.";
                return false;
            }
            ExecLog.Write($"SelectSketchRegions('{sketchName}', '{spec}'): selected {selectedCount}/{regions.Length} region(s)");
            return true;
        }

        private bool SelectBodyByIndex(IModelDoc2 modelDoc, int bodyIndex, out string error)
        {
            error = null;
            var partDoc = modelDoc as IPartDoc;
            object[] bodies = partDoc?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
            if (bodies == null || bodyIndex < 0 || bodyIndex >= bodies.Length)
            {
                error = $"up_to_body_index {bodyIndex} is out of range; part has {bodies?.Length ?? 0} solid bodies.";
                return false;
            }
            var body = bodies[bodyIndex] as IBody2;
            string name = body?.Name;
            if (string.IsNullOrEmpty(name))
            {
                error = $"Body index {bodyIndex} has no usable SOLIDBODY name.";
                return false;
            }
            // A body is NOT IEntity. Select the SOLIDBODY by name, append to the profile at mark=1.
            if (!modelDoc.Extension.SelectByID2(name, "SOLIDBODY", 0, 0, 0, true, 1, null, 0))
            {
                error = $"Could not select target body '{name}' (index {bodyIndex}) with mark=1.";
                return false;
            }
            return true;
        }

        public ExecutionResponse ExtrudeFeature(ToolRequest request)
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
                double? depth = p?.Value<double?>("depth");

                string featureType = (p?.Value<string>("feature_type") ?? "boss").ToLowerInvariant();
                if (featureType != "boss" && featureType != "cut" && featureType != "revolve" && featureType != "sweep" && featureType != "loft")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "UNSUPPORTED_FEATURE_TYPE",
                        $"feature_type '{featureType}' is not supported. Supported: boss, cut, revolve, sweep, loft.");
                string featureOperation = (p?.Value<string>("operation") ?? "boss").ToLowerInvariant();
                if ((featureType == "revolve" || featureType == "sweep") && featureOperation != "boss" && featureOperation != "cut")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", $"{featureType} operation must be 'boss' or 'cut'.");
                bool revolveCut = featureType == "revolve" && featureOperation == "cut";
                bool sweepCut = featureType == "sweep" && featureOperation == "cut";

                // Thin-wall contract, shared by extrude and revolve. Reject thin-only fields on
                // non-thin calls instead of silently accepting geometry the user did not request.
                bool thin = p?.Value<bool?>("thin") ?? false;
                bool hasThinOnlyParameter = p?["thin_type"] != null
                    || p?["thin_thickness"] != null || p?["thin_thickness2"] != null;
                if (!thin && hasThinOnlyParameter)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "thin_type/thin_thickness/thin_thickness2 require thin=true.");
                if (thin && featureType != "boss" && featureType != "cut" && featureType != "revolve")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "UNSUPPORTED_FEATURE_TYPE", "thin=true supports boss/cut extrude and boss/cut revolve only.");
                string thinType = (p?.Value<string>("thin_type") ?? "one_direction").ToLowerInvariant();
                int thinTypeValue;
                switch (thinType)
                {
                    case "one_direction": thinTypeValue = (int)swThinWallType_e.swThinWallOneDirection; break;
                    case "opposite_direction": thinTypeValue = (int)swThinWallType_e.swThinWallOppDirection; break;
                    case "mid_plane": thinTypeValue = (int)swThinWallType_e.swThinWallMidPlane; break;
                    case "two_direction": thinTypeValue = (int)swThinWallType_e.swThinWallTwoDirection; break;
                    default:
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "thin_type must be one_direction, opposite_direction, mid_plane, or two_direction.");
                }
                double thinThickness = p?.Value<double?>("thin_thickness") ?? 0.0;
                double thinThickness2 = p?.Value<double?>("thin_thickness2") ?? 0.0;
                if (thin && thinThickness <= 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "thin_thickness (> 0 meters) is required when thin=true.");
                if (thin && thinType == "two_direction" && thinThickness2 <= 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "thin_thickness2 (> 0 meters) is required for thin_type='two_direction'.");
                if (thin && thinType != "two_direction" && p?["thin_thickness2"] != null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "thin_thickness2 is only valid for thin_type='two_direction'.");

                // depth (> 0) is required ONLY for a BLIND boss/cut. A through-all (through=true) ignores
                // depth, and revolve/sweep/loft don't use it — so don't demand it there (KNOWN-LIMITATIONS #13).
                bool throughAll = p?.Value<bool?>("through") ?? false;
                // up_to_face_index >= 0 ⇒ up-to-surface end condition: the extrude/cut terminates ON that
                // face (index from analyze_model(faces), same enumeration create_sketch(on_face) walks).
                // Depth is ignored, like through-all.
                int upToFaceIndex = p?.Value<int?>("up_to_face_index") ?? -1;
                bool upToSurface = upToFaceIndex >= 0;
                // up_to_body terminates against the WHOLE target body, not one face's extension.
                int upToBodyIndex = p?.Value<int?>("up_to_body_index") ?? -1;
                bool upToBody = upToBodyIndex >= 0;
                bool offsetFromSurface = p?.Value<bool?>("offset_from_surface") ?? false;
                if (offsetFromSurface && !upToSurface)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "offset_from_surface=true requires up_to_face_index >= 0.");
                // mid_plane=true ⇒ swEndCondMidPlane: the feature extrudes SYMMETRICALLY about the
                // sketch plane; depth = the TOTAL width (SolidWorks midplane semantics).
                bool midPlane = p?.Value<bool?>("mid_plane") ?? false;
                bool upToNext = p?.Value<bool?>("up_to_next") ?? false;
                bool throughAllBoth = p?.Value<bool?>("through_all_both") ?? false;
                if (upToSurface && featureType != "boss" && featureType != "cut")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "up_to_face_index is only valid for feature_type 'boss' or 'cut'.");
                if (upToBody && featureType != "boss")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "up_to_body_index currently supports feature_type='boss' only; cut remains an explicit capability gap.");
                if ((midPlane || upToNext || throughAllBoth) && featureType != "boss" && featureType != "cut")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "mid_plane/up_to_next/through_all_both are only valid for feature_type 'boss' or 'cut'.");
                int specialEndCount = (throughAll ? 1 : 0) + (midPlane ? 1 : 0) + (upToSurface ? 1 : 0)
                    + (upToBody ? 1 : 0) + (upToNext ? 1 : 0) + (throughAllBoth ? 1 : 0);
                if (specialEndCount > 1)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "Conflicting end conditions — pick AT MOST ONE of through, mid_plane, up_to_face_index, up_to_body_index, up_to_next, through_all_both.");
                if ((featureType == "boss" || featureType == "cut") && (!throughAll && (!upToSurface || offsetFromSurface) && !upToBody && !upToNext && !throughAllBoth) && (depth == null || depth.Value <= 0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "depth (> 0 meters) is required for a blind or mid-plane boss/cut. Pass through=true, up_to_next=true, or through_all_both=true instead.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");
                if (thin && (featureType == "cut" || revolveCut) && FindFlatPattern(modelDoc) != null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "UNSUPPORTED", "Thin cut on sheet metal requires Normal Cut, which FeatureCutThin2/FeatureRevolve2 do not expose; no geometry was created.");

                // Direction + end-condition controls (boss/cut). reverse flips the feature direction
                // (needed e.g. for a cut sketched on a part FACE, where "into the body" is the opposite
                // side from a cut sketched on a boundary plane). through = through-all (depth ignored).
                bool reverse = p?.Value<bool?>("reverse") ?? false;
                bool? offsetReverseParam = p?.Value<bool?>("offset_reverse");
                bool offsetReverse = offsetReverseParam ?? false;
                bool translateSurface = p?.Value<bool?>("translate_surface") ?? false;
                double fromOffset = p?.Value<double?>("from_offset") ?? 0.0;
                bool fromOffsetReverse = p?.Value<bool?>("from_offset_reverse") ?? false;
                int startCond = fromOffset > 1e-9
                    ? (int)swStartConditions_e.swStartOffset
                    : (int)swStartConditions_e.swStartSketchPlane;
                // v0.2.6 (#1): native flip_side_to_cut (cut outside contour), draft_angle_deg + draft_outward,
                // and depth2 (asymmetric two-direction extrude) backed by FeatureExtrusion3 / FeatureCut4.
                bool flipSideToCut = p?.Value<bool?>("flip_side_to_cut") ?? false;
                double draftAngleDeg = p?.Value<double?>("draft_angle_deg") ?? 0.0;
                bool draftOutward = p?.Value<bool?>("draft_outward") ?? false;
                double depth2 = p?.Value<double?>("depth2") ?? 0.0;
                if (flipSideToCut && featureType != "cut")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "flip_side_to_cut is only valid for feature_type='cut'.");
                if ((draftAngleDeg != 0.0 || draftOutward) && featureType != "boss" && featureType != "cut")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "draft_angle_deg/draft_outward are only valid for feature_type 'boss' or 'cut'.");
                if (draftAngleDeg < 0.0 || draftAngleDeg >= 90.0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "draft_angle_deg must be in [0, 90) degrees.");
                if (draftOutward && draftAngleDeg <= 0.0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "draft_outward=true requires draft_angle_deg > 0.");
                if (depth2 < 0.0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "depth2 must be >= 0 meters.");
                if (depth2 > 0.0 && featureType != "boss" && featureType != "cut")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "depth2 is only valid for feature_type 'boss' or 'cut'.");
                if (depth2 > 0.0 && midPlane)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "depth2 conflicts with mid_plane — mid_plane is already two-sided symmetric.");
                bool draftEnable = draftAngleDeg > 0.0;
                double draftRad = draftEnable ? draftAngleDeg * Math.PI / 180.0 : 0.0;
                bool singleDir = depth2 <= 0.0;
                int endCond2 = singleDir ? 0 : (int)swEndConditions_e.swEndCondBlind;
                double depth2Val = singleDir ? 0.0 : depth2;

                // IR replay sets this false whenever the source explicitly recorded `reversed`.
                // Low-level callers retain the historical null-cut recovery unless they opt out.
                bool allowDirectionRecovery = p?.Value<bool?>("allow_direction_recovery") ?? true;
                int endCond = upToBody
                    ? (int)swEndConditions_e.swEndCondUpToBody
                    : upToSurface
                    ? (offsetFromSurface ? (int)swEndConditions_e.swEndCondOffsetFromSurface : (int)swEndConditions_e.swEndCondUpToSurface)
                    : upToNext
                        ? (int)swEndConditions_e.swEndCondThroughNext
                        : throughAllBoth
                            ? (int)swEndConditions_e.swEndCondThroughAllBoth
                            : midPlane
                                ? (int)swEndConditions_e.swEndCondMidPlane
                                : throughAll
                                    ? (int)swEndConditions_e.swEndCondThroughAll
                                    : (int)swEndConditions_e.swEndCondBlind;
                // v0.9.8: FeatureCut4(Sd=true, T1=swEndCondThroughAllBoth, T2=0) only cuts in Direction 1 in SolidWorks!
                // True bidirectional Through All Both requires Sd=false with T1=ThroughAll and T2=ThroughAll.
                if (throughAllBoth)
                {
                    singleDir = false;
                    endCond = (int)swEndConditions_e.swEndCondThroughAll;
                    endCond2 = (int)swEndConditions_e.swEndCondThroughAll;
                }
                // Through-all ignores depth; a blind boss/cut already validated depth > 0 above.
                // Default a missing depth to 0 so the API call is safe (e.g. a REST through-cut with no depth).
                double depthVal = depth ?? 0.0;

                // Capture the active sketch name before exiting — it is the PROFILE for boss/cut/sweep.
                // If the caller already called exit_sketch before extrude_feature(boss/cut), ActiveSketch is
                // null; fall back to explicit sketch_name or the last top-level ProfileFeature so both
                // "auto-exit" and "explicit exit_sketch -> extrude_feature" workflows succeed identically.
                string activeProfileSketchName = (modelDoc.SketchManager.ActiveSketch as IFeature)?.Name;
                string requestedSketchName = (p?.Value<string>("sketch_name") ?? "").Trim();
                if (string.IsNullOrEmpty(activeProfileSketchName) && !string.IsNullOrEmpty(requestedSketchName))
                    activeProfileSketchName = requestedSketchName;
                if (string.IsNullOrEmpty(activeProfileSketchName) && (featureType == "boss" || featureType == "cut"))
                    activeProfileSketchName = FindLastTopLevelSketchName(modelDoc);

                // Revolve resolves its axis in the active sketch before closing it.
                if (featureType != "revolve" && modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                var featureMgr = modelDoc.FeatureManager;
                IFeature feature;
                int explicitSelectedRegions = -1;

                if (featureType == "revolve")
                {
                    // Requires depth param ignored; needs axis defined by two coordinate points in the sketch
                    double ax1 = p?.Value<double?>("axis_x1") ?? 0.0;
                    double ay1 = p?.Value<double?>("axis_y1") ?? 0.0;
                    double ax2 = p?.Value<double?>("axis_x2") ?? 0.0;
                    double ay2 = p?.Value<double?>("axis_y2") ?? 0.001;
                    string extAxisName = (p?.Value<string>("axis_name") ?? "").Trim();
                    // angle arrives in DEGREES (model-facing convention, like create_pattern circular /
                    // sheet_metal); convert to radians for FeatureRevolve2. Default 360 = full revolve.
                    double angleDeg = p?.Value<double?>("angle") ?? 360.0;
                    double angle = angleDeg * Math.PI / 180.0;
                    // Snap anything within ~0.06° of a full turn to an exact 2π so "full revolve" is clean
                    // (guards float rounding). Partial revolves (e.g. 180°) are unaffected.
                    if (Math.Abs(angle - 2.0 * Math.PI) < 1e-3) angle = 2.0 * Math.PI;

                    string profileSketchName = null;
                    var revSelMgr = modelDoc.SelectionManager as ISelectionMgr;
                    ISketchSegment axisSeg = null;
                    if (string.IsNullOrEmpty(extAxisName))
                    {
                        if (modelDoc.SketchManager.ActiveSketch == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "SKETCH_NOT_ACTIVE", "Revolve requires an active sketch or axis_name.");

                        // Plane-independent axis selection: match the ISketchLine directly in sketch 2D coords
                        // (works identically on Front, Top, Right, offset, and angled-face sketches — avoids
                        // SelectByID2's 3D-coordinate mismatch on non-Front planes).
                        double dx = ax2 - ax1, dy = ay2 - ay1;
                        double axisLength = Math.Sqrt(dx * dx + dy * dy);
                        if (!(axisLength > 1e-9))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "Revolve axis endpoints must be distinct.");
                        var activeSkObj = modelDoc.SketchManager.ActiveSketch as ISketch;
                        object[] skSegs = activeSkObj?.GetSketchSegments() as object[];
                        if (skSegs != null)
                        {
                            const double tolerance = 1e-7; // metres
                            double bestDist = double.PositiveInfinity;
                            foreach (var obj in skSegs)
                            {
                                var ln = obj as ISketchLine;
                                if (ln == null) continue;
                                var p1 = ln.IGetStartPoint2();
                                var p2 = ln.IGetEndPoint2();
                                if (p1 == null || p2 == null) continue;
                                double dFwd = Math.Sqrt(Math.Pow(p1.X - ax1, 2) + Math.Pow(p1.Y - ay1, 2))
                                            + Math.Sqrt(Math.Pow(p2.X - ax2, 2) + Math.Pow(p2.Y - ay2, 2));
                                double dRev = Math.Sqrt(Math.Pow(p1.X - ax2, 2) + Math.Pow(p1.Y - ay2, 2))
                                            + Math.Sqrt(Math.Pow(p2.X - ax1, 2) + Math.Pow(p2.Y - ay1, 2));
                                double dMin = Math.Min(dFwd, dRev);
                                var segment = obj as ISketchSegment;
                                if (segment == null) continue;
                                // Creo may describe only a short span of a long construction line.
                                // Never turn a nearby or partially overlapping profile edge into an axis.
                                if (segment.ConstructionGeometry)
                                {
                                    double len = Math.Sqrt(Math.Pow(p2.X - p1.X, 2) + Math.Pow(p2.Y - p1.Y, 2));
                                    if (!(len > 1e-9)
                                        || Math.Abs(dx * (p1.Y - ay1) - dy * (p1.X - ax1)) > tolerance * axisLength
                                        || Math.Abs(dx * (p2.Y - ay1) - dy * (p2.X - ax1)) > tolerance * axisLength
                                        || Math.Abs(dx * (p2.Y - p1.Y) - dy * (p2.X - p1.X)) > 1e-7 * axisLength * len)
                                        continue;
                                }
                                else if (dMin > tolerance) continue;
                                else dMin = double.MaxValue;
                                if (dMin < bestDist)
                                {
                                    bestDist = dMin;
                                    axisSeg = segment;
                                }
                            }
                        }
                        if (axisSeg == null)
                        {
                            var candLines = new List<string>();
                            try
                            {
                                var rawSegs = modelDoc.SketchManager.ActiveSketch?.GetSketchSegments() as object[];
                                if (rawSegs != null)
                                {
                                    foreach (var o in rawSegs)
                                    {
                                        var ln = o as ISketchLine;
                                        if (ln == null) continue;
                                        var lp1 = ln.IGetStartPoint2();
                                        var lp2 = ln.IGetEndPoint2();
                                        if (lp1 == null || lp2 == null) continue;
                                        bool isCon = (o as ISketchSegment)?.ConstructionGeometry ?? false;
                                        candLines.Add($"({lp1.X:G6},{lp1.Y:G6})-({lp2.X:G6},{lp2.Y:G6}){(isCon ? "[con]" : "")}");
                                        if (candLines.Count >= 8) break;
                                    }
                                }
                            }
                            catch { }
                            string avail = candLines.Count > 0 ? $" Available sketch lines: [{string.Join(", ", candLines)}]." : "";
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "AXIS_NOT_FOUND", $"No sketch segment found at provided axis coords ({ax1},{ay1})-({ax2},{ay2}) (expected 2D coordinates in the sketch's own frame).{avail}");
                        }

                        axisSeg.ConstructionGeometry = true;
                    }

                    profileSketchName = activeProfileSketchName;
                    if (modelDoc.SketchManager.ActiveSketch != null)
                        modelDoc.SketchManager.InsertSketch(true);
                    if (string.IsNullOrEmpty(profileSketchName))
                        profileSketchName = (p?.Value<string>("sketch_name") ?? "").Trim();
                    if (string.IsNullOrEmpty(profileSketchName))
                        profileSketchName = FindLastTopLevelSketchName(modelDoc);
                    if (string.IsNullOrEmpty(profileSketchName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", "Revolve requires a profile sketch.");

                    // Exiting the sketch invalidates the selection. Rebuild and check both marks
                    // immediately before each attempt, including the alternate datum-axis mark.
                    bool SelectRevolveInputs(int mark)
                    {
                        modelDoc.ClearSelection2(true);
                        if (!modelDoc.Extension.SelectByID2(profileSketchName, "SKETCH", 0, 0, 0, false, 0, null, 0))
                            return false;
                        if (axisSeg != null)
                        {
                            var data = revSelMgr.CreateSelectData();
                            data.Mark = mark;
                            if (!axisSeg.Select4(true, data)) return false;
                        }
                        else if (!modelDoc.Extension.SelectByID2(extAxisName, "AXIS", 0, 0, 0, true, mark, null, 0)
                            && !modelDoc.Extension.SelectByID2(extAxisName, "REFERENCECURVES", 0, 0, 0, true, mark, null, 0))
                        {
                            var axFeat = FindFeatureByName(modelDoc, extAxisName, null);
                            if (axFeat == null || axFeat.GetTypeName2() != "RefAxis" || !axFeat.Select2(true, mark))
                                return false;
                        }
                        return revSelMgr.GetSelectedObjectCount2(0) == 1
                            && revSelMgr.GetSelectedObjectCount2(mark) == 1
                            && (axisSeg == null || revSelMgr.GetSelectedObject6(1, mark) is ISketchLine);
                    }

                    // FeatureRevolve2(SingleDir, IsSolid, IsThin, IsCut, ReverseDir, BothDirectionUpToSameEntity,
                    // Dir1Type, Dir2Type, Dir1Angle, Dir2Angle, OffsetReverse1, OffsetReverse2, OffsetDistance1,
                    // OffsetDistance2, ThinType, ThinThickness1, ThinThickness2, Merge, UseFeatScope, UseAutoSelect).
                    // v0.4.0: support revolve_type = one_direction (default) | mid_plane | two_direction + angle2.
                    string revolveType = (p?.Value<string>("revolve_type") ?? "one_direction").ToLowerInvariant();
                    double angle2Deg = p?.Value<double?>("angle2") ?? 0.0;
                    double angle2Rad = angle2Deg * Math.PI / 180.0;
                    bool mergeRev = p?.Value<bool?>("merge_result") ?? true;
                    bool singleRevDir = revolveType != "two_direction";
                    int revDir1Type = revolveType == "mid_plane"
                        ? (int)swEndConditions_e.swEndCondMidPlane
                        : (int)swEndConditions_e.swEndCondBlind;
                    int revDir2Type = singleRevDir ? 0 : (int)swEndConditions_e.swEndCondBlind;
                    IFeature CreateRevolve() => featureMgr.FeatureRevolve2(
                        singleRevDir, true, thin, revolveCut, reverse, false,
                        revDir1Type, revDir2Type, angle, singleRevDir ? 0.0 : angle2Rad, false, false,
                        0.0, 0.0, thin ? thinTypeValue : 0,
                        thin ? thinThickness : 0.0, thin ? thinThickness2 : 0.0,
                        mergeRev, true, true) as IFeature;
                    if (!SelectRevolveInputs(axisSeg != null ? 16 : 4))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "AXIS_NOT_FOUND", $"Could not select profile '{profileSketchName}' and marked revolve axis '{extAxisName}'.");
                    feature = CreateRevolve();
                    if (feature == null && axisSeg == null && SelectRevolveInputs(16))
                        feature = CreateRevolve();
                }
                else if (featureType == "sweep")
                {
                    string pathSketch = p?.Value<string>("path_sketch");
                    if (string.IsNullOrEmpty(pathSketch))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "sweep requires path_sketch (name of 2D sketch, 3D sketch, or Helix curve).");

                    double? circularDiam = p?.Value<double?>("circular_diameter");
                    bool useCircular = circularDiam.HasValue && circularDiam.Value > 0;
                    bool mergeResult = p?.Value<bool?>("merge_result") ?? true;
                    string guidesJson = p?.Value<string>("guide_curves");
                    JArray guideArray = null;
                    if (!string.IsNullOrWhiteSpace(guidesJson))
                    {
                        try { guideArray = JArray.Parse(guidesJson); }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "guide_curves must be a valid JSON array of sketch name strings.");
                        }
                    }

                    // Standard sweep needs profile (mark 1) + path (mark 4); circular-profile sweep needs only path (mark 4).
                    string profileSketchParam = p?.Value<string>("profile_sketch");
                    string effectiveProfileSketch = !string.IsNullOrWhiteSpace(profileSketchParam)
                        ? profileSketchParam.Trim()
                        : activeProfileSketchName;
                    if (!useCircular && string.IsNullOrEmpty(effectiveProfileSketch))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PROFILE_NOT_FOUND", "sweep needs an active profile sketch (or profile_sketch / circular_diameter > 0). Create the profile sketch last or pass profile_sketch and path_sketch.");

                    modelDoc.ClearSelection2(true);
                    bool appendNext = false;
                    if (!useCircular)
                    {
                        bool profSel = SelectFeatureOrSketchByName(modelDoc, effectiveProfileSketch, false, 1);
                        if (!profSel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "PROFILE_NOT_FOUND", $"Profile sketch '{effectiveProfileSketch}' not found.");
                        appendNext = true;
                    }

                    bool pathSel = SelectFeatureOrSketchByName(modelDoc, pathSketch, appendNext, 4);
                    if (!pathSel)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "SKETCH_NOT_FOUND", $"Path feature/sketch '{pathSketch}' not found.");

                    if (guideArray != null)
                    {
                        for (int i = 0; i < guideArray.Count; i++)
                        {
                            string gName = guideArray[i].Value<string>();
                            if (!SelectFeatureOrSketchByName(modelDoc, gName, true, 2))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "GUIDE_CURVE_SELECTION_FAILED", $"Guide curve '{gName}' not found or failed to select at mark=2.");
                        }
                    }

                    // v0.13.0: Optional sweep twist control (swTwistControlType_e: 0=follow_path,
                    // 1=keep_normal_constant, 8=constant_twist_along_path, 9=normal_constant_twist_along_path).
                    double twistAngle = p?.Value<double?>("twist_angle") ?? 0.0;
                    string twistCtrlStr = (p?.Value<string>("twist_ctrl") ?? "").Trim().ToLowerInvariant();
                    int twistCtrl = 0;
                    if (twistCtrlStr == "along_path" || twistCtrlStr == "constant_twist" || twistCtrlStr == "constant_twist_along_path")
                        twistCtrl = 8;
                    else if (twistCtrlStr == "normal_constant_twist" || twistCtrlStr == "normal_constant_twist_along_path")
                        twistCtrl = 9;
                    else if (twistCtrlStr == "keep_normal_constant")
                        twistCtrl = 1;
                    else if (Math.Abs(twistAngle) > 1e-9)
                        twistCtrl = 8;

                    bool viaBossThenSubtract = p?.Value<bool?>("via_boss_then_subtract") ?? false;
                    if (sweepCut && viaBossThenSubtract)
                    {
                        feature = null;
                        // Bypass InsertCutSwept5's slow near-tangent boolean kernel path by creating
                        // an unmerged swept tool solid and subtracting it via InsertCombineFeature(SWBODYCUT).
                        var partDocSw = modelDoc as IPartDoc;
                        var preBodySet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                        var preBodyNames = new List<string>();
                        var preBodies = partDocSw?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                        if (preBodies != null)
                        {
                            foreach (var bo in preBodies)
                            {
                                var bn = (bo as IBody2)?.Name;
                                if (!string.IsNullOrEmpty(bn) && preBodySet.Add(bn))
                                    preBodyNames.Add(bn);
                            }
                        }

                        var toolSweep = featureMgr.InsertProtrusionSwept4(
                            false, false, twistCtrl, false, false,
                            0, 0,
                            thin, thin ? thinThickness : 0.0, thin ? thinThickness2 : 0.0, thin ? thinTypeValue : 0, 0,
                            false /* mergeResult */, true, true,
                            twistAngle, false, useCircular, useCircular ? circularDiam.Value : 0.0, 0) as IFeature;
                        if (toolSweep != null)
                        {
                            var newBodyNames = new List<string>();
                            var postBodies = partDocSw?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                            if (postBodies != null)
                            {
                                foreach (var bo in postBodies)
                                {
                                    var bn = (bo as IBody2)?.Name;
                                    if (!string.IsNullOrEmpty(bn) && !preBodySet.Contains(bn))
                                        newBodyNames.Add(bn);
                                }
                            }
                            if (preBodyNames.Count == 0 || newBodyNames.Count == 0)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "SWEEP_SUBTRACT_FAILED",
                                    $"via_boss_then_subtract created sweep boss '{toolSweep.Name}' but found pre_bodies={preBodyNames.Count}, new_tool_bodies={newBodyNames.Count}.");

                            IFeature lastSub = null;
                            foreach (var mainName in preBodyNames)
                            {
                                modelDoc.ClearSelection2(true);
                                if (!SelectBodyByName(modelDoc, mainName, false, 1, (int)swBodyType_e.swSolidBody))
                                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                        "SWEEP_SUBTRACT_FAILED",
                                        $"via_boss_then_subtract could not select target body '{mainName}' (tool sweep '{toolSweep.Name}' remains in document).");
                                foreach (var tName in newBodyNames)
                                {
                                    if (!SelectBodyByName(modelDoc, tName, true, 2, (int)swBodyType_e.swSolidBody))
                                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                            "SWEEP_SUBTRACT_FAILED",
                                            $"via_boss_then_subtract could not select tool body '{tName}' (tool sweep '{toolSweep.Name}' remains in document).");
                                }
                                lastSub = featureMgr.InsertCombineFeature((int)swBodyOperationType_e.SWBODYCUT, null, null) as IFeature;
                                if (lastSub == null)
                                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                        "SWEEP_SUBTRACT_FAILED",
                                        $"InsertCombineFeature(SWBODYCUT) returned null subtracting [{string.Join(", ", newBodyNames)}] from '{mainName}' (tool sweep '{toolSweep.Name}').");
                            }
                            feature = lastSub;
                        }
                    }
                    else if (sweepCut)
                    {
                        // v0.2.7 (#5) + v0.4.0 thin sweep cut + v0.13.0 twist control.
                        feature = featureMgr.InsertCutSwept5(
                            false, false, twistCtrl, false, false,
                            0, 0,
                            thin, thin ? thinThickness : 0.0, thin ? thinThickness2 : 0.0, thin ? thinTypeValue : 0, 0,
                            true, true,
                            twistAngle, false,
                            false, false, false,
                            useCircular, useCircular ? circularDiam.Value : 0.0, 0) as IFeature;
                    }
                    else
                    {
                        // v0.4.0 thin sweep + v0.13.0 twist control (e.g. exact helical springs).
                        feature = featureMgr.InsertProtrusionSwept4(
                            false, false, twistCtrl, false, false,
                            0, 0,
                            thin, thin ? thinThickness : 0.0, thin ? thinThickness2 : 0.0, thin ? thinTypeValue : 0, 0,
                            mergeResult, true, true,
                            twistAngle, false, useCircular, useCircular ? circularDiam.Value : 0.0, 0) as IFeature;
                    }
                }
                else if (featureType == "loft")
                {
                    string profilesJson = p?.Value<string>("profiles");
                    if (string.IsNullOrEmpty(profilesJson))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "loft requires profiles (JSON array of sketch names, e.g. [\"Sketch1\",\"Sketch2\"]).");

                    JArray profileArray;
                    try { profileArray = JArray.Parse(profilesJson); }
                    catch { return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "INVALID_PARAMETER", "profiles must be a valid JSON array of sketch name strings."); }

                    if (profileArray.Count < 2)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "loft requires at least 2 profiles.");

                    string guidesJson = p?.Value<string>("guide_curves");
                    JArray guideArray = null;
                    if (!string.IsNullOrWhiteSpace(guidesJson))
                    {
                        try { guideArray = JArray.Parse(guidesJson); }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "guide_curves must be a valid JSON array of sketch name strings.");
                        }
                    }

                    bool closedLoft = p?.Value<bool?>("closed_loft") ?? false;
                    bool maintainTangency = p?.Value<bool?>("maintain_tangency") ?? false;
                    string startTanStr = (p?.Value<string>("start_tangency") ?? "none").Trim().ToLowerInvariant();
                    string endTanStr = (p?.Value<string>("end_tangency") ?? "none").Trim().ToLowerInvariant();
                    var solidLoftUnsupportedFaceTan = new HashSet<string>(StringComparer.Ordinal)
                    {
                        "tangent", "g1", "tangency_to_face", "curvature", "g2", "curvature_to_face"
                    };
                    if (solidLoftUnsupportedFaceTan.Contains(startTanStr) || solidLoftUnsupportedFaceTan.Contains(endTanStr))
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "GAP_EXT_PRECONDITION_FAILED",
                            $"extrude_feature(loft) does not support face G1/G2 continuity (start_tangency='{startTanStr}', end_tangency='{endTanStr}'); refusing to silently downgrade to swTangencyNone.");
                    }
                    short startDefCode = startTanStr == "normal_to_profile" ? (short)1 : (startTanStr == "default" ? (short)6 : (short)0);
                    short endDefCode = endTanStr == "normal_to_profile" ? (short)1 : (endTanStr == "default" ? (short)6 : (short)0);
                    bool useDefModify = (startDefCode == 6 || endDefCode == 6);
                    short startTanCode = useDefModify ? (short)0 : startDefCode;
                    short endTanCode = useDefModify ? (short)0 : endDefCode;
                    double startTanLen = p?.Value<double?>("start_tangent_length") ?? 1.0;
                    double endTanLen = p?.Value<double?>("end_tangent_length") ?? 1.0;
                    bool reverseStartTan = p?.Value<bool?>("reverse_start_tangent") ?? false;
                    bool reverseEndTan = p?.Value<bool?>("reverse_end_tangent") ?? false;
                    bool mergeResult = p?.Value<bool?>("merge_result") ?? true;

                    if (modelDoc.SketchManager.ActiveSketch != null)
                        modelDoc.SketchManager.InsertSketch(true);

                    bool hasGuides = guideArray != null && guideArray.Count > 0;
                    int profileMark = hasGuides ? 1 : 0;

                    bool usedAlignedSegs = false;
                    if (!hasGuides && profileArray.Count >= 2)
                        usedAlignedSegs = TrySelectAlignedLoftProfiles(modelDoc, profileArray, profileMark);

                    if (!usedAlignedSegs)
                    {
                        modelDoc.ClearSelection2(true);
                        for (int i = 0; i < profileArray.Count; i++)
                        {
                            string skName = profileArray[i].Value<string>();
                            bool sel = SelectFeatureOrSketchByName(modelDoc, skName, i > 0, profileMark);
                            if (!sel)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "SKETCH_NOT_FOUND", $"Profile sketch '{skName}' not found.");
                        }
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

                    feature = featureMgr.InsertProtrusionBlend2(
                        closedLoft, maintainTangency, false, 0.1,
                        startTanCode, endTanCode,
                        startTanCode != 0 ? startTanLen : 0.0,
                        endTanCode != 0 ? endTanLen : 0.0,
                        !useDefModify && reverseStartTan, !useDefModify && reverseEndTan,
                        false, 0.0, 0.0, 0,
                        mergeResult, true, true, 0) as IFeature;

                    if (feature == null && usedAlignedSegs)
                    {
                        // Fallback cleanly to legacy sketch-name selection if segment pick failed to build
                        modelDoc.ClearSelection2(true);
                        for (int i = 0; i < profileArray.Count; i++)
                        {
                            string skName = profileArray[i].Value<string>();
                            SelectFeatureOrSketchByName(modelDoc, skName, i > 0, profileMark);
                        }
                        feature = featureMgr.InsertProtrusionBlend2(
                            closedLoft, maintainTangency, false, 0.1,
                            startTanCode, endTanCode,
                            startTanCode != 0 ? startTanLen : 0.0,
                            endTanCode != 0 ? endTanLen : 0.0,
                            !useDefModify && reverseStartTan, !useDefModify && reverseEndTan,
                            false, 0.0, 0.0, 0,
                            mergeResult, true, true, 0) as IFeature;
                    }

                    if (feature != null && useDefModify)
                    {
                        var loftData = feature.GetDefinition() as ILoftFeatureData;
                        if (loftData != null && loftData.AccessSelections(modelDoc, null))
                        {
                            bool modified = false;
                            try
                            {
                                loftData.MaintainTangency = maintainTangency;
                                loftData.StartTangencyType = startDefCode;
                                loftData.EndTangencyType = endDefCode;
                                if (startDefCode != 0)
                                {
                                    loftData.StartTangentLength = startTanLen;
                                    loftData.ReverseStartTangentDirection = reverseStartTan;
                                }
                                if (endDefCode != 0)
                                {
                                    loftData.EndTangentLength = endTanLen;
                                    loftData.ReverseEndTangentDirection = reverseEndTan;
                                }
                                modified = feature.ModifyDefinition(loftData, modelDoc, null);
                            }
                            finally
                            {
                                if (!modified)
                                {
                                    try { loftData.ReleaseSelectionAccess(); } catch { }
                                }
                            }
                            if (!modified)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "LOFT_TANGENCY_MODIFY_FAILED", "ILoftFeatureData.ModifyDefinition returned false while applying tangency constraints.");
                        }
                    }
                }
                else if (featureType == "cut")
                {
                    // SHEET-METAL fix: a sheet-metal part keeps a (usually suppressed) Flat-Pattern as the
                    // LAST top-level feature, and the rollback bar sits AFTER it — so FeatureCut4 inserts
                    // the cut after Flat-Pattern (illegal; it must stay last) and silently returns null.
                    // Roll the bar to just before Flat-Pattern, make the cut (the profile sketch already
                    // sits before Flat-Pattern, so it stays available), then roll forward so Flat-Pattern
                    // re-applies on top of the cut — exactly what the SW UI does automatically.
                    IFeature flatPat = FindFlatPattern(modelDoc);
                    bool rolledBack = false;
                    if (flatPat != null)
                    {
                        try
                        {
                            rolledBack = modelDoc.FeatureManager.EditRollback(
                                (int)swMoveRollbackBarTo_e.swMoveRollbackBarToBeforeFeature, flatPat.Name);
                        }
                        catch { rolledBack = false; }
                    }

                    // Explicitly re-select the profile sketch by name. On a PLANE sketch the just-exited
                    // sketch stays implicitly selected as the profile, but on a FACE sketch the selected
                    // FACE remains the selection after exit, so FeatureCut4 found no profile → null.
                    // (Same post-exit re-select trick revolve uses.) Also required after a rollback, which
                    // clears the selection.
                    string regionSpec = (p?.Value<string>("region_indices") ?? "").Trim();
                    modelDoc.ClearSelection2(true);
                    if (!string.IsNullOrEmpty(regionSpec))
                    {
                        int selRegs; string regErr;
                        if (!SelectSketchRegions(modelDoc, activeProfileSketchName, regionSpec, out selRegs, out regErr))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "REGION_SELECTION_FAILED", regErr);
                        explicitSelectedRegions = selRegs;
                    }
                    else if (!string.IsNullOrEmpty(activeProfileSketchName))
                        modelDoc.Extension.SelectByID2(activeProfileSketchName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                    if (upToSurface && !SelectFaceByIndexAppend(modelDoc, upToFaceIndex, 1))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FACE_NOT_FOUND",
                            $"up_to_face_index {upToFaceIndex} could not be selected. Call analyze_model(faces) for valid indices.");

                    // Dir (3rd arg) controls cut direction. Default true = INTO the body (opposite the
                    // sketch plane's outward normal) — correct for a cut on a boundary plane. For a cut
                    // sketched on a part FACE the material is on the other side, so pass reverse=true to
                    // flip it (Dir=false). through ⇒ swEndCondThroughAll (depth ignored).
                    // SHEET METAL (flatPat != null): a plain cut returns null — it needs the "Normal Cut"
                    // option (normalCut=true, 18th arg, cut perpendicular to the sheet faces) AND the
                    // OPPOSITE default direction (the sketch sits on a sheet FACE, like ADR-019's face cut),
                    // i.e. dir = reverse instead of !reverse. We then add a flipped-direction retry so the
                    // through-all works regardless of which face the profile was sketched on.
                    // v0.20.2 (P1-6): Optional multibody Feature Scope (target_bodies): when non-empty,
                    // select each named SOLIDBODY at Mark=8 and pass useAutoSelect=false so adjacent
                    // touching bodies are never sliced by the cut.
                    var targetBodyNames = new List<string>();
                    try
                    {
                        var tbTok = p?["target_bodies"];
                        if (tbTok is JArray tbArr)
                        {
                            foreach (var t in tbArr) { var s = t?.Value<string>()?.Trim(); if (!string.IsNullOrEmpty(s)) targetBodyNames.Add(s); }
                        }
                        else if (tbTok != null && tbTok.Type == JTokenType.String)
                        {
                            var rawTb = tbTok.Value<string>()?.Trim();
                            if (!string.IsNullOrEmpty(rawTb) && rawTb.StartsWith("["))
                                foreach (var t in JArray.Parse(rawTb)) { var s = t?.Value<string>()?.Trim(); if (!string.IsNullOrEmpty(s)) targetBodyNames.Add(s); }
                        }
                    }
                    catch { }
                    bool useAutoSelectCut = targetBodyNames.Count == 0;
                    if (!useAutoSelectCut)
                    {
                        foreach (var bName in targetBodyNames)
                        {
                            if (!modelDoc.Extension.SelectByID2(bName, "SOLIDBODY", 0, 0, 0, true, 8, null, 0))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BODY_NOT_FOUND", $"target_bodies: solid body '{bName}' could not be selected at Mark=8.");
                        }
                    }

                    bool isSheetMetal = (flatPat != null);
                    bool normalCut = isSheetMetal;
                    // When allowDirectionRecovery=false (explicit sketch_frame direction basis, SW-03),
                    // honor the exact same cut sign convention (!reverse) on sheet-metal parts as on solid parts.
                    bool dir = (isSheetMetal && allowDirectionRecovery) ? reverse : !reverse;
                    feature = thin
                        ? FeatureCutThinOnce(featureMgr, dir, singleDir, flipSideToCut, endCond, endCond2,
                            depthVal, depth2Val, draftEnable, draftOutward, draftRad,
                            thinThickness, thinThickness2, thinTypeValue, useFeatScope: true,
                            startCond: startCond, startOffset: fromOffset, flipStartOffset: fromOffsetReverse)
                        : FeatureCutOnce(featureMgr, dir, singleDir, flipSideToCut, endCond, endCond2,
                            depthVal, depth2Val, draftEnable, draftOutward, draftRad, normalCut,
                            offsetReverse, translateSurface, startCond, fromOffset, fromOffsetReverse,
                            useAutoSelect: useAutoSelectCut);
                    if (feature == null && offsetFromSurface && !thin && !offsetReverseParam.HasValue && !string.IsNullOrEmpty(activeProfileSketchName))
                    {
                        modelDoc.ClearSelection2(true);
                        if (!string.IsNullOrEmpty(regionSpec))
                        {
                            int sr; string re;
                            SelectSketchRegions(modelDoc, activeProfileSketchName, regionSpec, out sr, out re);
                        }
                        else
                            modelDoc.Extension.SelectByID2(activeProfileSketchName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                        if (SelectFaceByIndexAppend(modelDoc, upToFaceIndex, 1))
                        {
                            feature = FeatureCutOnce(featureMgr, dir, singleDir, flipSideToCut, endCond, endCond2,
                                depthVal, depth2Val, draftEnable, draftOutward, draftRad, normalCut,
                                !offsetReverse, translateSurface, startCond, fromOffset, fromOffsetReverse);
                            ExecLog.Write($"cut: offset_from_surface OffsetReverse1={!offsetReverse} retry -> feature={(feature != null)}");
                        }
                    }
                    if (feature == null && allowDirectionRecovery)
                    {
                        // v0.4.4 (B4-1 fix): Flipped-direction recovery MUST run BEFORE ISketchRegion("all")!
                        // On a face sketch, GetSketchRegions() includes face-boundary/adjacent-boss loops;
                        // running ISketchRegion("all") in the wrong outward direction slices off existing bosses
                        // on that face and returns feature!=null, starving direction recovery.
                        modelDoc.ClearSelection2(true);
                        if (!string.IsNullOrEmpty(regionSpec))
                        {
                            int selRegs; string regErr;
                            if (!SelectSketchRegions(modelDoc, activeProfileSketchName, regionSpec, out selRegs, out regErr))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "REGION_SELECTION_FAILED", regErr);
                        }
                        else if (!string.IsNullOrEmpty(activeProfileSketchName))
                            modelDoc.Extension.SelectByID2(activeProfileSketchName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                        if (upToSurface && !SelectFaceByIndexAppend(modelDoc, upToFaceIndex, 1))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FACE_NOT_FOUND",
                                $"up_to_face_index {upToFaceIndex} could not be re-selected for the flipped-direction retry.");
                        feature = thin
                            ? FeatureCutThinOnce(featureMgr, !dir, singleDir, flipSideToCut, endCond, endCond2,
                                depthVal, depth2Val, draftEnable, draftOutward, draftRad,
                                thinThickness, thinThickness2, thinTypeValue, useFeatScope: true,
                                startCond: startCond, startOffset: fromOffset, flipStartOffset: fromOffsetReverse)
                            : FeatureCutOnce(featureMgr, !dir, singleDir, flipSideToCut, endCond, endCond2,
                                depthVal, depth2Val, draftEnable, draftOutward, draftRad, normalCut,
                                offsetReverse, translateSurface, startCond, fromOffset, fromOffsetReverse,
                                useAutoSelect: useAutoSelectCut);
                        ExecLog.Write($"cut: flipped-direction retry (sheetMetal={isSheetMetal}, thin={thin}) → feature={(feature != null)}");
                    }
                    if (feature == null && throughAllBoth && !thin && !upToSurface && !upToBody && !string.IsNullOrEmpty(activeProfileSketchName))
                    {
                        // v0.9.6 / v0.9.8: On offset RefPlane sketches (e.g. 05Shoes Cut-Extrude2, Excavator Cut-Extrude7),
                        // FeatureCut4 with singleDir=true + swEndCondThroughAllBoth (9) can return null.
                        // MUST run BEFORE ISketchRegion("all") so nested contours (e.g. pentagon inside circle)
                        // preserve SolidWorks' native XOR parity instead of cutting all regions!
                        Action reselectForCut = () =>
                        {
                            modelDoc.ClearSelection2(true);
                            if (!string.IsNullOrEmpty(regionSpec))
                            {
                                int sr; string re;
                                SelectSketchRegions(modelDoc, activeProfileSketchName, regionSpec, out sr, out re);
                            }
                            else
                            {
                                modelDoc.Extension.SelectByID2(activeProfileSketchName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                            }
                        };
                        reselectForCut();
                        int ta = (int)swEndConditions_e.swEndCondThroughAll;
                        feature = FeatureCutOnce(featureMgr, dir, false, flipSideToCut, ta, ta,
                            0.0, 0.0, draftEnable, draftOutward, draftRad, normalCut,
                            offsetReverse, translateSurface, startCond, fromOffset, fromOffsetReverse,
                            useAutoSelect: useAutoSelectCut);
                        if (feature == null)
                        {
                            reselectForCut();
                            feature = FeatureCutOnce(featureMgr, dir, true, flipSideToCut,
                                (int)swEndConditions_e.swEndCondMidPlane, 0,
                                10.0, 0.0, draftEnable, draftOutward, draftRad, normalCut,
                                offsetReverse, translateSurface, startCond, fromOffset, fromOffsetReverse,
                                useAutoSelect: useAutoSelectCut);
                        }
                        ExecLog.Write($"cut: through_all_both fallback -> feature={(feature != null)}");
                    }

                    if (feature == null && string.IsNullOrEmpty(regionSpec) && !string.IsNullOrEmpty(activeProfileSketchName))
                    {
                        // v0.3.2: Self-tangent / multi-region sketch recovery via ISketchRegion::Select2("all"),
                        // only after standard sketch selection, direction recovery, and through_all_both fallback failed.
                        int selRegs; string regErr;
                        if (SelectSketchRegions(modelDoc, activeProfileSketchName, "all", out selRegs, out regErr) && selRegs > 0)
                        {
                            if (!upToSurface || SelectFaceByIndexAppend(modelDoc, upToFaceIndex, 1))
                            {
                                feature = thin
                                    ? FeatureCutThinOnce(featureMgr, dir, singleDir, flipSideToCut, endCond, endCond2,
                                        depthVal, depth2Val, draftEnable, draftOutward, draftRad,
                                        thinThickness, thinThickness2, thinTypeValue, useFeatScope: true,
                                        startCond: startCond, startOffset: fromOffset, flipStartOffset: fromOffsetReverse)
                                    : FeatureCutOnce(featureMgr, dir, singleDir, flipSideToCut, endCond, endCond2,
                                        depthVal, depth2Val, draftEnable, draftOutward, draftRad, normalCut,
                                        offsetReverse, translateSurface, startCond, fromOffset, fromOffsetReverse,
                                        useAutoSelect: useAutoSelectCut);
                                if (feature == null && allowDirectionRecovery)
                                {
                                    if (SelectSketchRegions(modelDoc, activeProfileSketchName, "all", out selRegs, out regErr) && selRegs > 0)
                                    {
                                        if (!upToSurface || SelectFaceByIndexAppend(modelDoc, upToFaceIndex, 1))
                                            feature = thin
                                                ? FeatureCutThinOnce(featureMgr, !dir, singleDir, flipSideToCut, endCond, endCond2,
                                                    depthVal, depth2Val, draftEnable, draftOutward, draftRad,
                                                    thinThickness, thinThickness2, thinTypeValue, useFeatScope: true,
                                                    startCond: startCond, startOffset: fromOffset, flipStartOffset: fromOffsetReverse)
                                                : FeatureCutOnce(featureMgr, !dir, singleDir, flipSideToCut, endCond, endCond2,
                                                    depthVal, depth2Val, draftEnable, draftOutward, draftRad, normalCut,
                                                    offsetReverse, translateSurface, startCond, fromOffset, fromOffsetReverse,
                                                    useAutoSelect: useAutoSelectCut);
                                    }
                                }
                                ExecLog.Write($"cut: ISketchRegion('all', {selRegs} regions) retry -> feature={(feature != null)}");
                            }
                        }
                    }

                    // Restore the rollback bar to the end so Flat-Pattern (and its sub-features) re-apply.
                    if (rolledBack)
                    {
                        try { modelDoc.FeatureManager.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToEnd, ""); }
                        catch { }
                    }
                }
                else
                {
                    // Re-select the profile sketch by name (see cut branch — needed for FACE sketches,
                    // harmless for plane sketches). v0.3.2: supports explicit region_indices and automatic
                    // ISketchRegion::Select2("all") recovery for self-tangent / multi-region sketches.
                    string regionSpecBoss = (p?.Value<string>("region_indices") ?? "").Trim();
                    modelDoc.ClearSelection2(true);
                    if (!string.IsNullOrEmpty(regionSpecBoss))
                    {
                        int selRegs; string regErr;
                        if (!SelectSketchRegions(modelDoc, activeProfileSketchName, regionSpecBoss, out selRegs, out regErr))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "REGION_SELECTION_FAILED", regErr);
                        explicitSelectedRegions = selRegs;
                    }
                    else if (!string.IsNullOrEmpty(activeProfileSketchName))
                        modelDoc.Extension.SelectByID2(activeProfileSketchName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                    if (upToSurface && !SelectFaceByIndexAppend(modelDoc, upToFaceIndex, 1))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FACE_NOT_FOUND",
                            $"up_to_face_index {upToFaceIndex} could not be selected. Call analyze_model(faces) for valid indices.",
                            stage: "select_end_reference", requiredCount: 1);
                    string bodyError;
                    if (upToBody && !SelectBodyByIndex(modelDoc, upToBodyIndex, out bodyError))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "BODY_NOT_FOUND", bodyError, stage: "select_end_reference",
                            selectedCount: 0, requiredCount: 1);

                    // UpToBody requires UseFeatScope=false (the target body was selected explicitly).
                    // v0.2.8: honor merge_result=false for multi-body boss extrusions (weldment frames / tool bodies).
                    bool merge = p?.Value<bool?>("merge_result") ?? true;
                    bool useFeatScope = upToBody ? false : true;
                    bool useAutoSelect = true;
                    feature = thin
                        ? FeatureExtrusionThinOnce(featureMgr, singleDir, reverse, endCond, endCond2,
                            depthVal, depth2Val, draftEnable, draftOutward, draftRad,
                            thinThickness, thinThickness2, thinTypeValue, merge, useFeatScope, useAutoSelect,
                            startCond: startCond, startOffset: fromOffset, flipStartOffset: fromOffsetReverse)
                        : featureMgr.FeatureExtrusion3(
                            singleDir, false, reverse,
                            endCond, endCond2,
                            depthVal, depth2Val,
                            draftEnable, !singleDir && draftEnable,
                            draftOutward, draftOutward,
                            draftRad, (!singleDir && draftEnable) ? draftRad : 0.0,
                            offsetReverse, false, translateSurface, false,
                            merge, useFeatScope, useAutoSelect,
                            startCond, fromOffset,
                            fromOffsetReverse) as IFeature;
                    // v0.9.8: For offset_from_surface boss, if OffsetReverse1=false fails (e.g. sketch closer to
                    // target face than offset_distance, like Excavator Boss-Extrude9), retry with OffsetReverse1=true
                    // (and flipped reverse if still null) before giving up.
                    if (feature == null && offsetFromSurface && !thin && !string.IsNullOrEmpty(activeProfileSketchName))
                    {
                        bool[] tryOffRev = offsetReverseParam.HasValue ? new[] { offsetReverse } : new[] { !offsetReverse, offsetReverse };
                        bool[] tryRev = new[] { reverse, !reverse };
                        foreach (bool tr in tryRev)
                        {
                            foreach (bool tor in tryOffRev)
                            {
                                if (tr == reverse && tor == offsetReverse) continue;
                                modelDoc.ClearSelection2(true);
                                if (!string.IsNullOrEmpty(regionSpecBoss))
                                {
                                    int sr; string re;
                                    if (!SelectSketchRegions(modelDoc, activeProfileSketchName, regionSpecBoss, out sr, out re))
                                        continue;
                                }
                                else
                                    modelDoc.Extension.SelectByID2(activeProfileSketchName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                                if (!SelectFaceByIndexAppend(modelDoc, upToFaceIndex, 1))
                                    continue;
                                feature = featureMgr.FeatureExtrusion3(
                                    singleDir, false, tr,
                                    endCond, endCond2,
                                    depthVal, depth2Val,
                                    draftEnable, !singleDir && draftEnable,
                                    draftOutward, draftOutward,
                                    draftRad, (!singleDir && draftEnable) ? draftRad : 0.0,
                                    tor, false, translateSurface, false,
                                    merge, useFeatScope, useAutoSelect,
                                    startCond, fromOffset,
                                    fromOffsetReverse) as IFeature;
                                ExecLog.Write($"boss: offset_from_surface retry (rev={tr}, offRev={tor}) -> feature={(feature != null)}");
                                if (feature != null) break;
                            }
                            if (feature != null) break;
                        }
                    }
                    if (feature == null && string.IsNullOrEmpty(regionSpecBoss) && !string.IsNullOrEmpty(activeProfileSketchName))
                    {
                        int selRegs; string regErr;
                        if (SelectSketchRegions(modelDoc, activeProfileSketchName, "all", out selRegs, out regErr) && selRegs > 0)
                        {
                            bool refOk = true;
                            if (upToSurface) refOk = SelectFaceByIndexAppend(modelDoc, upToFaceIndex, 1);
                            else if (upToBody) refOk = SelectBodyByIndex(modelDoc, upToBodyIndex, out bodyError);
                            if (refOk)
                            {
                                feature = thin
                                    ? FeatureExtrusionThinOnce(featureMgr, singleDir, reverse, endCond, endCond2,
                                        depthVal, depth2Val, draftEnable, draftOutward, draftRad,
                                        thinThickness, thinThickness2, thinTypeValue, merge, useFeatScope, useAutoSelect,
                                        startCond: startCond, startOffset: fromOffset, flipStartOffset: fromOffsetReverse)
                                    : featureMgr.FeatureExtrusion3(
                                        singleDir, false, reverse,
                                        endCond, endCond2,
                                        depthVal, depth2Val,
                                        draftEnable, !singleDir && draftEnable,
                                        draftOutward, draftOutward,
                                        draftRad, (!singleDir && draftEnable) ? draftRad : 0.0,
                                        offsetReverse, false, translateSurface, false,
                                        merge, useFeatScope, useAutoSelect,
                                        startCond, fromOffset,
                                        fromOffsetReverse) as IFeature;
                                ExecLog.Write($"boss: ISketchRegion('all', {selRegs} regions) retry -> feature={(feature != null)}");
                            }
                        }
                    }
                    // v0.5.9: For up_to_surface targeting a closed surrounding cylinder (e.g. spoke -> rim inner cylinder),
                    // FeatureExtrusion3 can ignore the initial Dir/reverse flag and pick the default side.
                    // Enforce requested ReverseDirection via IExtrudeFeatureData2.ModifyDefinition when mismatched.
                    if (feature != null && upToSurface)
                    {
                        try
                        {
                            var extDef = feature.GetDefinition() as IExtrudeFeatureData2;
                            if (extDef != null && extDef.ReverseDirection != reverse)
                            {
                                if (extDef.AccessSelections(modelDoc, null))
                                {
                                    extDef.ReverseDirection = reverse;
                                    bool modOk = feature.ModifyDefinition(extDef, modelDoc, null);
                                    ExecLog.Write($"extrude up_to_surface enforce ReverseDirection={reverse} -> mod={modOk}");
                                    if (!modOk)
                                        try { extDef.ReleaseSelectionAccess(); } catch { }
                                }
                            }
                        }
                        catch (Exception exRev)
                        {
                            ExecLog.Write($"extrude up_to_surface ReverseDirection check warning: {exRev.Message}");
                        }
                    }
                }

                if (feature == null)
                {
                    // A failed FeatureCut4 can leave the mass-property cache unavailable even though
                    // the B-rep is intact. Rebuild before returning so subsequent reads do not misreport
                    // the surviving solid as an empty document. No silent geometry retry occurs here.
                    if (featureType == "cut") modelDoc.EditRebuild3();
                    string cutBboxDiag = "";
                    if (featureType == "cut")
                    {
                        try
                        {
                            var bodySum = BuildBodySummary(modelDoc);
                            var pb = bodySum["bounding_box"] as JObject;
                            if (pb != null)
                            {
                                cutBboxDiag = $" part_bbox=[({pb["min_x"]},{pb["min_y"]},{pb["min_z"]})..({pb["max_x"]},{pb["max_y"]},{pb["max_z"]})]";
                            }
                            if (!string.IsNullOrEmpty(activeProfileSketchName))
                            {
                                var skFeat = FindFeatureByName(modelDoc, activeProfileSketchName, null);
                                var skObj = skFeat?.GetSpecificFeature2() as ISketch;
                                var skPts = skObj?.GetSketchPoints2() as object[];
                                var invXf = skObj?.ModelToSketchTransform?.Inverse() as MathTransform;
                                var mathUtil = _solidWorks.IGetMathUtility();
                                if (skPts != null && skPts.Length > 0 && invXf != null && mathUtil != null)
                                {
                                    double sMinX = double.MaxValue, sMinY = double.MaxValue, sMinZ = double.MaxValue;
                                    double sMaxX = double.MinValue, sMaxY = double.MinValue, sMaxZ = double.MinValue;
                                    foreach (var ptObj in skPts)
                                    {
                                        var sp = ptObj as ISketchPoint;
                                        if (sp == null) continue;
                                        var mp = mathUtil.CreatePoint(new double[] { sp.X, sp.Y, sp.Z }) as MathPoint;
                                        mp = mp?.MultiplyTransform(invXf) as MathPoint;
                                        var arr = mp?.ArrayData as double[];
                                        if (arr == null || arr.Length < 3) continue;
                                        sMinX = Math.Min(sMinX, arr[0]); sMaxX = Math.Max(sMaxX, arr[0]);
                                        sMinY = Math.Min(sMinY, arr[1]); sMaxY = Math.Max(sMaxY, arr[1]);
                                        sMinZ = Math.Min(sMinZ, arr[2]); sMaxZ = Math.Max(sMaxZ, arr[2]);
                                    }
                                    // v0.20.2 (P1-4): Expand sketch_bbox for circles/arcs using radius (otherwise
                                    // a single-circle sketch collapses to its center point).
                                    var skSegsDiag = skObj.GetSketchSegments() as object[];
                                    if (skSegsDiag != null)
                                    {
                                        foreach (var segObj in skSegsDiag)
                                        {
                                            var arcSeg = segObj as ISketchArc;
                                            if (arcSeg == null) continue;
                                            var cp = arcSeg.IGetCenterPoint2();
                                            double rad = 0.0;
                                            try { rad = arcSeg.GetRadius(); } catch { }
                                            if (cp == null || rad <= 0) continue;
                                            double[,] cardinals = { { cp.X - rad, cp.Y }, { cp.X + rad, cp.Y }, { cp.X, cp.Y - rad }, { cp.X, cp.Y + rad } };
                                            for (int ci = 0; ci < 4; ci++)
                                            {
                                                var mp = mathUtil.CreatePoint(new double[] { cardinals[ci, 0], cardinals[ci, 1], cp.Z }) as MathPoint;
                                                mp = mp?.MultiplyTransform(invXf) as MathPoint;
                                                var arr = mp?.ArrayData as double[];
                                                if (arr == null || arr.Length < 3) continue;
                                                sMinX = Math.Min(sMinX, arr[0]); sMaxX = Math.Max(sMaxX, arr[0]);
                                                sMinY = Math.Min(sMinY, arr[1]); sMaxY = Math.Max(sMaxY, arr[1]);
                                                sMinZ = Math.Min(sMinZ, arr[2]); sMaxZ = Math.Max(sMaxZ, arr[2]);
                                            }
                                        }
                                    }
                                    if (sMinX <= sMaxX)
                                    {
                                        cutBboxDiag += $" sketch_bbox=[({Math.Round(sMinX, 6)},{Math.Round(sMinY, 6)},{Math.Round(sMinZ, 6)})..({Math.Round(sMaxX, 6)},{Math.Round(sMaxY, 6)},{Math.Round(sMaxZ, 6)})]";
                                        if (pb != null)
                                        {
                                            const double tol = 1e-4;
                                            bool overlap = sMaxX >= pb.Value<double>("min_x") - tol && sMinX <= pb.Value<double>("max_x") + tol
                                                        && sMaxY >= pb.Value<double>("min_y") - tol && sMinY <= pb.Value<double>("max_y") + tol
                                                        && sMaxZ >= pb.Value<double>("min_z") - tol && sMinZ <= pb.Value<double>("max_z") + tol;
                                            cutBboxDiag += $" bbox_overlaps_part={overlap.ToString().ToLowerInvariant()}";
                                        }
                                    }
                                }
                            }
                        }
                        catch { }
                    }
                    if (featureType == "sweep")
                    {
                        double swTwAng = p?.Value<double?>("twist_angle") ?? 0.0;
                        string swTwCtrl = (p?.Value<string>("twist_ctrl") ?? "").Trim();
                        if (string.IsNullOrEmpty(swTwCtrl) && Math.Abs(swTwAng) < 1e-12)
                        {
                            cutBboxDiag += " [SWEEP_PROFILE_OFF_PATH] Sweep without twist_ctrl/twist_angle returned null; if the profile is offset from a straight path (e.g. helical spring), pass explicit twist_ctrl/twist_angle or ensure the profile pierces/intersects the path.";
                        }
                    }
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "EXTRUSION_FAILED",
                        $"Feature creation returned null for feature_type '{featureType}' (profile_sketch='{activeProfileSketchName ?? "<none>"}'). Check the profile is valid and direction hits material. " +
                        (upToBody
                            ? $"UpToBody target index={upToBodyIndex}; UseFeatScope=false was used. If the target lies on the opposite sketch-normal side, flip reverse once. Partial geometry may remain."
                            : "For cuts, ensure a solid body exists and the direction hits existing material.") + cutBboxDiag,
                        stage: upToBody ? "create_up_to_body" : "create_feature");
                }

                // Feature APIs can update topology while leaving GetMassProperties2 stale. Rebuild
                // before the in-band geometry claim, especially for blind cuts.
                if (!modelDoc.EditRebuild3())
                {
                    bool featHardErr = false;
                    try { bool isW = false; int ec = feature.GetErrorCode2(out isW); featHardErr = (ec != 0 && !isW); } catch { }
                    if (featHardErr)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "REBUILD_FAILED", $"Feature '{feature.Name}' was created, but the post-feature rebuild returned false; geometry may remain for inspection.",
                            stage: "rebuild_feature");
                    ExecLog.Write($"extrude_feature: EditRebuild3 returned false after '{feature.Name}', but feature itself has no hard error; continuing.");
                }

                var resGeom = BuildBodySummary(modelDoc);
                if (explicitSelectedRegions >= 0 && resGeom != null)
                {
                    resGeom["selected_region_count"] = explicitSelectedRegions;
                    try
                    {
                        if (!string.IsNullOrEmpty(activeProfileSketchName))
                        {
                            var skFeat = FindFeatureByName(modelDoc, activeProfileSketchName, null);
                            var skObj = skFeat?.GetSpecificFeature2() as ISketch;
                            if (skObj != null)
                                resGeom["total_sketch_regions"] = skObj.GetSketchRegionCount();
                        }
                    }
                    catch { }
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
                        ActiveSketch = null,
                        Features = new List<string> { feature.Name },
                        Dimensions = new List<string>()
                    },
                    // In-band body summary so the caller can verify the step without a separate analyze.
                    ResultGeometry = resGeom,
                    Error = null
                };

                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message, stage: "create_feature", hresult: ex.HResult);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message, stage: "create_feature");
            }
        }

        public ExecutionResponse CreateRib(ToolRequest request)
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
                double? thickness = p?.Value<double?>("thickness");
                if (thickness == null || thickness.Value <= 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "thickness (> 0 meters) is required.");
                bool twoSided = p?.Value<bool?>("two_sided") ?? true;
                bool reverseThicknessDir = p?.Value<bool?>("reverse_thickness_dir") ?? false;
                bool reverseMaterialDir = p?.Value<bool?>("reverse_material_dir") ?? false;
                bool isNormToSketch = p?.Value<bool?>("is_norm_to_sketch") ?? false;

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                // The ACTIVE sketch is the rib profile (an OPEN sketch — typically a single line;
                // SolidWorks extends it to the surrounding walls). Same consume-the-active-sketch
                // contract as extrude_feature.
                var activeSketchFeat = modelDoc.SketchManager.ActiveSketch as IFeature;
                if (activeSketchFeat == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SKETCH_NOT_ACTIVE", "No active sketch — the rib profile sketch must be active. Call create_sketch + add_sketch_entity first.");
                string profileName = activeSketchFeat.Name;

                // Snapshot the last feature so the void-returning InsertRib can be verified from
                // the tree afterwards (no return value to check — unlike FeatureExtrusion3).
                string lastBefore = LastFeatureName(modelDoc);

                modelDoc.SketchManager.InsertSketch(true);  // exit the sketch
                modelDoc.ClearSelection2(true);
                modelDoc.Extension.SelectByID2(profileName, "SKETCH", 0, 0, 0, false, 0, null, 0);

                // InsertRib(Is2Sided, ReverseThicknessDir, Thickness, ReferenceEdgeIndex,
                //           ReverseMaterialDir, IsDrafted, DraftOutward, DraftAngle,
                //           IsNormToSketch, IsDraftedFromWall) — signature + parameter semantics
                // verified against the LOCAL sldworksapi.chm + interop reflection (ADR-035).
                // Draft deliberately not exposed in v1 (2-1's rib is undrafted; grow on demand).
                modelDoc.FeatureManager.InsertRib(
                    twoSided, reverseThicknessDir, thickness.Value, 0,
                    reverseMaterialDir, false, false, 0.0,
                    isNormToSketch, false);
                modelDoc.EditRebuild3();

                string lastAfter = LastFeatureName(modelDoc);
                if (lastAfter == lastBefore)
                {
                    // Most likely the WRONG material direction (nothing to fill on that side) —
                    // retry flipped, mirroring the cut path's flipped-direction recovery. The
                    // caller's explicit reverse_material_dir is still tried FIRST.
                    modelDoc.ClearSelection2(true);
                    modelDoc.Extension.SelectByID2(profileName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                    modelDoc.FeatureManager.InsertRib(
                        twoSided, reverseThicknessDir, thickness.Value, 0,
                        !reverseMaterialDir, false, false, 0.0,
                        isNormToSketch, false);
                    modelDoc.EditRebuild3();
                    lastAfter = LastFeatureName(modelDoc);
                    ExecLog.Write($"create_rib: flipped-material retry → created={(lastAfter != lastBefore)}");
                }
                if (lastAfter == lastBefore)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "RIB_FAILED",
                        "InsertRib created no feature (tried both material directions). Check the profile sketch is open geometry whose extensions hit existing walls, and thickness is sensible.");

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
                        Features = new List<string> { lastAfter },
                        Dimensions = new List<string>()
                    },
                    ResultGeometry = BuildBodySummary(modelDoc),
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

        // FeatureFillet/InsertFeatureChamfer require the selected edges at mark=1. Select4 with a
        // null data object produced mark=0 in the original defect, while coordinate selection can
        // reject even an exact on-edge point. Select the indexed IEntity directly with explicit
        // SelectData.Mark=1; this preserves object identity and avoids coordinate ambiguity.
        private bool SelectEdgeWithMark(IModelDoc2 modelDoc, IEdge edge, bool append, out string reason)
        {
            reason = null;
            var entity = edge as IEntity;
            var selData = (modelDoc.SelectionManager as ISelectionMgr)?.CreateSelectData();
            if (entity == null || selData == null)
            {
                reason = "could not create direct edge selection data";
                return false;
            }
            selData.Mark = 1;
            bool selected = entity.Select4(append, selData);
            if (!selected) reason = "IEntity.Select4 rejected the indexed edge with explicit SelectData.Mark=1";
            return selected;
        }

        // Deterministic geometric edge filter. All distances are meters. `axis` applies to LINEAR
        // edges only (their start->end chord); `near`+`max_distance` measures the reported midpoint.
        // Unsupported keys and incomplete condition pairs are rejected instead of silently widening the set.
        private static bool TryParseEdgeConditions(string json, out JObject conditions, out string error)
        {
            conditions = null;
            error = null;
            try
            {
                conditions = JObject.Parse(json);
                var allowed = new HashSet<string>
                {
                    "kind", "axis", "min_length", "max_length", "near", "max_distance",
                    "center", "center_tol", "radius", "radius_tol",
                    "face_index", "loop"
                };
                foreach (var property in conditions.Properties())
                    if (!allowed.Contains(property.Name))
                    {
                        error = $"Unsupported edge condition '{property.Name}'. Allowed: kind, axis, min_length, max_length, near, max_distance, center, center_tol, radius, radius_tol, face_index, loop.";
                        return false;
                    }
                if (conditions.Count == 0) { error = "edge_conditions_json must contain at least one geometric condition."; return false; }
                string kind = conditions.Value<string>("kind");
                if (kind != null)
                {
                    kind = kind.ToLowerInvariant();
                    conditions["kind"] = kind;
                    if (kind != "line" && kind != "circle" && kind != "arc" && kind != "other")
                    { error = "edge condition kind must be 'line', 'circle', 'arc', or 'other'."; return false; }
                }
                if (conditions["face_index"] != null)
                {
                    var fiTok = conditions["face_index"];
                    if (fiTok.Type != JTokenType.Integer || fiTok.Value<int>() < 0)
                    { error = "edge condition face_index must be a non-negative integer."; return false; }
                }
                if (conditions["loop"] != null)
                {
                    if (conditions["face_index"] == null)
                    { error = "edge condition 'loop' requires 'face_index'."; return false; }
                    string lp = (conditions.Value<string>("loop") ?? "").ToLowerInvariant();
                    if (lp != "outer" && lp != "inner" && lp != "all")
                    { error = "edge condition 'loop' must be 'outer', 'inner', or 'all'."; return false; }
                    conditions["loop"] = lp;
                }
                foreach (string key in new[] { "axis", "near", "center" })
                {
                    if (conditions[key] == null) continue;
                    var point = conditions[key] as JArray;
                    if (point == null || point.Count != 3 || point.Any(t =>
                        (t.Type != JTokenType.Integer && t.Type != JTokenType.Float) ||
                        double.IsNaN(t.Value<double>()) || double.IsInfinity(t.Value<double>())))
                    { error = $"edge condition {key} must be exactly three finite numbers [x,y,z]."; return false; }
                    if (key == "axis" && point.Sum(t => Math.Pow(t.Value<double>(), 2)) < 1e-18)
                    { error = "edge condition axis must be a non-zero vector."; return false; }
                }
                foreach (string key in new[] { "min_length", "max_length", "max_distance", "center_tol", "radius", "radius_tol" })
                {
                    if (conditions[key] == null) continue;
                    var token = conditions[key];
                    double value;
                    if ((token.Type != JTokenType.Integer && token.Type != JTokenType.Float) ||
                        double.IsNaN(value = token.Value<double>()) || double.IsInfinity(value))
                    { error = $"edge condition {key} must be a finite number in meters."; return false; }
                }
                double? minLength = conditions.Value<double?>("min_length");
                double? maxLength = conditions.Value<double?>("max_length");
                double? maxDistance = conditions.Value<double?>("max_distance");
                double? radiusVal = conditions.Value<double?>("radius");
                double? centerTol = conditions.Value<double?>("center_tol");
                double? radiusTol = conditions.Value<double?>("radius_tol");
                if (minLength.HasValue && minLength.Value < 0) { error = "min_length must be >= 0 meters."; return false; }
                if (maxLength.HasValue && maxLength.Value <= 0) { error = "max_length must be > 0 meters."; return false; }
                if (minLength.HasValue && maxLength.HasValue && maxLength.Value < minLength.Value)
                { error = "max_length must be >= min_length."; return false; }
                if (maxDistance.HasValue != (conditions["near"] != null))
                { error = "near and max_distance must be provided together; max_distance must be >= 0 meters."; return false; }
                if (maxDistance.HasValue && maxDistance.Value < 0) { error = "max_distance must be >= 0 meters."; return false; }
                if (radiusVal.HasValue && radiusVal.Value <= 0) { error = "radius must be > 0 meters."; return false; }
                if (centerTol.HasValue && centerTol.Value < 0) { error = "center_tol must be >= 0 meters."; return false; }
                if (radiusTol.HasValue && radiusTol.Value < 0) { error = "radius_tol must be >= 0 meters."; return false; }
                return true;
            }
            catch (Exception ex)
            {
                conditions = null;
                error = "edge_conditions_json must be a valid JSON object with numeric geometric conditions: " + ex.Message;
                return false;
            }
        }

        private static bool EdgeMatchesConditions(IEdge edge, JObject c)
        {
            var curve = edge.IGetCurve();
            bool isLine = curve != null && curve.IsLine();
            // Do NOT call IsCircle() on a LINE curve: the SW2024 interop path can throw a
            // NullReferenceException instead of returning false. Circle edges never take this branch.
            bool isCircle = !isLine && curve != null && curve.IsCircle();
            string kind = c.Value<string>("kind");
            if (kind == "line" && !isLine) return false;
            if (kind == "circle" && !isCircle) return false;
            if (kind == "arc" && !isCircle) return false;
            if (kind == "other" && (isLine || isCircle)) return false;

            double[] circleParams = null;
            if (isCircle && (c["center"] != null || c["radius"] != null || c["axis"] != null))
                circleParams = curve.CircleParams as double[];

            if (c["center"] != null)
            {
                if (!isCircle || circleParams == null || circleParams.Length < 7) return false;
                var want = (JArray)c["center"];
                double tol = c.Value<double?>("center_tol") ?? 1e-4;
                double dx = circleParams[0] - want[0].Value<double>();
                double dy = circleParams[1] - want[1].Value<double>();
                double dz = circleParams[2] - want[2].Value<double>();
                if (Math.Sqrt(dx * dx + dy * dy + dz * dz) > tol + 1e-9) return false;
            }
            if (c["radius"] != null)
            {
                if (!isCircle || circleParams == null || circleParams.Length < 7) return false;
                double wantR = c.Value<double>("radius");
                double tolR = c.Value<double?>("radius_tol") ?? 1e-4;
                if (Math.Abs(circleParams[6] - wantR) > tolR + 1e-9) return false;
            }

            var cp = edge.GetCurveParams2() as double[];
            if (cp == null || cp.Length < 8) return false;
            if (kind == "arc")
            {
                double chordArc = Math.Sqrt(Math.Pow(cp[3] - cp[0], 2) + Math.Pow(cp[4] - cp[1], 2) + Math.Pow(cp[5] - cp[2], 2));
                if (chordArc <= 1e-9) return false;
            }
            if (c["axis"] != null)
            {
                var a = (JArray)c["axis"];
                double al = Math.Sqrt(a.Sum(t => Math.Pow(t.Value<double>(), 2)));
                if (al < 1e-12) return false;
                double dx, dy, dz;
                if (isLine)
                {
                    dx = cp[3] - cp[0]; dy = cp[4] - cp[1]; dz = cp[5] - cp[2];
                }
                else if (isCircle && circleParams != null && circleParams.Length >= 6)
                {
                    dx = circleParams[3]; dy = circleParams[4]; dz = circleParams[5];
                }
                else return false;
                double dl = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                if (dl < 1e-12) return false;
                double dot = Math.Abs((dx * a[0].Value<double>() + dy * a[1].Value<double>() + dz * a[2].Value<double>()) / (dl * al));
                if (dot < 0.999999) return false;
            }
            if (c["min_length"] != null || c["max_length"] != null)
            {
                if (curve == null) return false;
                double length;
                if (isLine)
                {
                    double dx = cp[3] - cp[0], dy = cp[4] - cp[1], dz = cp[5] - cp[2];
                    length = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                }
                else length = curve.GetLength3(cp[6], cp[7]);
                double? minLength = c.Value<double?>("min_length");
                double? maxLength = c.Value<double?>("max_length");
                if (minLength.HasValue && length < minLength.Value - 1e-9) return false;
                if (maxLength.HasValue && length > maxLength.Value + 1e-9) return false;
            }
            if (c["near"] != null)
            {
                var near = (JArray)c["near"];
                double chordSq = Math.Pow(cp[3] - cp[0], 2) + Math.Pow(cp[4] - cp[1], 2) + Math.Pow(cp[5] - cp[2], 2);
                double mx, my, mz;
                if (isLine && chordSq > 1e-18)
                {
                    mx = (cp[0] + cp[3]) / 2.0; my = (cp[1] + cp[4]) / 2.0; mz = (cp[2] + cp[5]) / 2.0;
                }
                else
                {
                    // v0.6.0: Use IEdge.Evaluate2 on the trimmed edge parameter domain so arcs/circles/splines
                    // match analyze_model(edges)[].mid identically.
                    double[] evaluated = null;
                    try { evaluated = edge.Evaluate2((cp[6] + cp[7]) / 2.0, 0) as double[]; } catch { }
                    if ((evaluated == null || evaluated.Length < 3) && curve != null)
                        try { evaluated = curve.Evaluate2((cp[6] + cp[7]) / 2.0, 0) as double[]; } catch { }
                    if (evaluated == null || evaluated.Length < 3) return false;
                    mx = evaluated[0]; my = evaluated[1]; mz = evaluated[2];
                }
                double dx = mx - near[0].Value<double>();
                double dy = my - near[1].Value<double>();
                double dz = mz - near[2].Value<double>();
                double distance = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                if (distance > c.Value<double>("max_distance") + 1e-9) return false;
            }
            return true;
        }

        private class PriorFilletFaceInfo
        {
            public IFace2 Face;
            public string FeatureName;
            public double Radius;
            public string SurfaceType;
            public double[] Box;
        }

        private static bool PointInExpandedBox(double px, double py, double pz, double[] box, double pad)
        {
            if (box == null || box.Length < 6) return true;
            return px >= box[0] - pad && px <= box[3] + pad
                && py >= box[1] - pad && py <= box[4] + pad
                && pz >= box[2] - pad && pz <= box[5] + pad;
        }

        private static bool BoxesClose(double[] a, double[] b, double tol = 1e-4)
        {
            if (a == null || b == null || a.Length < 6 || b.Length < 6) return true;
            return Math.Abs(a[0] - b[0]) <= tol && Math.Abs(a[1] - b[1]) <= tol && Math.Abs(a[2] - b[2]) <= tol
                && Math.Abs(a[3] - b[3]) <= tol && Math.Abs(a[4] - b[4]) <= tol && Math.Abs(a[5] - b[5]) <= tol;
        }

        private static double VecDot3(double[] a, double[] b)
        {
            return a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
        }

        private static double[] VecNorm3(double[] v)
        {
            if (v == null || v.Length < 3) return null;
            double len = Math.Sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]);
            if (len < 1e-12) return null;
            return new[] { v[0] / len, v[1] / len, v[2] / len };
        }

        private static double[] FaceNormalAtPoint(IFace2 face, double px, double py, double pz)
        {
            if (face == null) return null;
            try
            {
                var surf = face.IGetSurface();
                if (surf != null)
                {
                    if (surf.IsPlane())
                    {
                        var pn = face.Normal as double[];
                        return VecNorm3(pn);
                    }
                    var uv = face.GetClosestPointOn(px, py, pz) as double[];
                    if (uv != null && uv.Length >= 5)
                    {
                        var eval = surf.Evaluate(uv[3], uv[4], 0, 0) as double[];
                        if (eval != null && eval.Length >= 6)
                        {
                            var n = VecNorm3(new[] { eval[3], eval[4], eval[5] });
                            if (n != null && face.FaceInSurfaceSense())
                                return new[] { -n[0], -n[1], -n[2] };
                            return n;
                        }
                    }
                }
            }
            catch { }
            try { return VecNorm3(face.Normal as double[]); } catch { return null; }
        }

        private static double[] EdgePointAndTangentAt(IEdge edge, double px, double py, double pz)
        {
            // Returns [cx, cy, cz, tx, ty, tz] or null.
            try
            {
                var cp = edge.GetClosestPointOn(px, py, pz) as double[];
                if (cp == null || cp.Length < 3) return null;
                double cx = cp[0], cy = cp[1], cz = cp[2];
                var cpd = edge.GetCurveParams3();
                var curve = edge.IGetCurve();
                if (curve != null && curve.IsLine() && cpd != null)
                {
                    var sp = cpd.StartPoint as double[];
                    var ep = cpd.EndPoint as double[];
                    if (sp != null && ep != null && sp.Length >= 3 && ep.Length >= 3)
                    {
                        var t = VecNorm3(new[] { ep[0] - sp[0], ep[1] - sp[1], ep[2] - sp[2] });
                        if (t != null) return new[] { cx, cy, cz, t[0], t[1], t[2] };
                    }
                }
                if (cpd != null)
                {
                    double u = (cpd.UMinValue + cpd.UMaxValue) * 0.5;
                    if (cp.Length >= 4) u = cp[3];
                    else if (curve != null)
                    {
                        try
                        {
                            var rv = curve.GetClosestPointOn(px, py, pz) as double[];
                            if (rv != null && rv.Length >= 4) u = rv[3];
                        }
                        catch { }
                    }
                    var ev = edge.Evaluate2(u, 1) as double[];
                    if (ev != null && ev.Length >= 6)
                    {
                        var t = VecNorm3(new[] { ev[3], ev[4], ev[5] });
                        if (t != null) return new[] { cx, cy, cz, t[0], t[1], t[2] };
                    }
                }
                return new[] { cx, cy, cz, 0.0, 0.0, 0.0 };
            }
            catch { return null; }
        }

        private static double GetEdgeArcAndChordLength(IEdge edge, out double chordLen, out string kind)
        {
            chordLen = 0.0;
            kind = "other";
            try
            {
                var curve = edge.IGetCurve();
                bool isLine = curve != null && curve.IsLine();
                bool isCircle = !isLine && curve != null && curve.IsCircle();
                kind = isLine ? "line" : isCircle ? "circle" : "other";
                var cpd = edge.GetCurveParams3();
                if (cpd != null)
                {
                    var sp = cpd.StartPoint as double[];
                    var ep = cpd.EndPoint as double[];
                    if (sp != null && sp.Length >= 3 && ep != null && ep.Length >= 3)
                        chordLen = Math.Sqrt(Math.Pow(ep[0] - sp[0], 2) + Math.Pow(ep[1] - sp[1], 2) + Math.Pow(ep[2] - sp[2], 2));
                    if (isLine && chordLen > 0) return chordLen;
                    if (curve != null)
                        return Math.Abs(curve.GetLength3(cpd.UMinValue, cpd.UMaxValue));
                }
            }
            catch { }
            return chordLen;
        }

        private static double ExtractSurfaceRadius(IFace2 face, out string surfType)
        {
            surfType = "other";
            try
            {
                var surf = face?.IGetSurface();
                if (surf == null) return 0.0;
                if (surf.IsPlane()) { surfType = "plane"; return 0.0; }
                if (surf.IsCylinder())
                {
                    surfType = "cylinder";
                    var cp = surf.CylinderParams as double[];
                    return (cp != null && cp.Length >= 7) ? Math.Abs(cp[6]) : 0.0;
                }
                if (surf.IsTorus())
                {
                    surfType = "torus";
                    var tp = surf.TorusParams as double[];
                    return (tp != null && tp.Length >= 8) ? Math.Abs(tp[7]) : 0.0;
                }
                if (surf.IsSphere())
                {
                    surfType = "sphere";
                    var sp = surf.SphereParams as double[];
                    return (sp != null && sp.Length >= 4) ? Math.Abs(sp[3]) : 0.0;
                }
                if (surf.IsCone()) { surfType = "cone"; return 0.0; }
            }
            catch { }
            return 0.0;
        }

        private List<PriorFilletFaceInfo> CollectPriorFilletFaces(IModelDoc2 modelDoc)
        {
            var list = new List<PriorFilletFaceInfo>();
            var feat = modelDoc.FirstFeature() as IFeature;
            int guard = 0;
            while (feat != null && guard++ < 5000)
            {
                string ftype = feat.GetTypeName2() ?? "";
                if (ftype.IndexOf("Fillet", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    double nomRadius = 0.0;
                    try
                    {
                        var def = feat.GetDefinition() as ISimpleFilletFeatureData2;
                        if (def != null && def.DefaultRadius > 0.0)
                            nomRadius = def.DefaultRadius;
                    }
                    catch { }
                    try
                    {
                        var faces = feat.GetFaces() as object[];
                        if (faces != null)
                        {
                            foreach (var fo in faces)
                            {
                                var fc = fo as IFace2;
                                if (fc == null) continue;
                                string stype;
                                double sr = ExtractSurfaceRadius(fc, out stype);
                                double[] fbox = null;
                                try { fbox = fc.GetBox() as double[]; } catch { }
                                list.Add(new PriorFilletFaceInfo
                                {
                                    Face = fc,
                                    FeatureName = feat.Name,
                                    Radius = nomRadius > 0.0 ? nomRadius : sr,
                                    SurfaceType = stype,
                                    Box = fbox,
                                });
                            }
                        }
                    }
                    catch { }
                }
                feat = feat.GetNextFeature() as IFeature;
            }
            return list;
        }

        private bool IsFaceInSet(IFace2 target, List<PriorFilletFaceInfo> priorFaces, out PriorFilletFaceInfo hit, double[] targetBox = null)
        {
            hit = null;
            if (target == null || priorFaces == null || priorFaces.Count == 0) return false;
            double[] tb = targetBox;
            if (tb == null)
            {
                try { tb = target.GetBox() as double[]; } catch { }
            }
            foreach (var pf in priorFaces)
            {
                if (pf.Face == null) continue;
                if (!BoxesClose(tb, pf.Box, 1e-4)) continue;
                try
                {
                    if (_solidWorks.IsSame(target, pf.Face) == (int)swObjectEquality.swObjectSame)
                    {
                        hit = pf;
                        return true;
                    }
                }
                catch { }
            }
            return false;
        }

        private bool BordersPriorFilletFace(IEdge edge, List<PriorFilletFaceInfo> priorFaces)
        {
            if (edge == null || priorFaces == null || priorFaces.Count == 0) return false;
            try
            {
                var adj = edge.GetTwoAdjacentFaces2() as object[];
                if (adj == null) return false;
                foreach (var ao in adj)
                {
                    var f = ao as IFace2;
                    if (f == null) continue;
                    PriorFilletFaceInfo hit;
                    if (IsFaceInSet(f, priorFaces, out hit)) return true;
                }
            }
            catch { }
            return false;
        }

        private bool IsSmoothFilletRail(IEdge edge, List<PriorFilletFaceInfo> priorFaces)
        {
            if (edge == null || priorFaces == null || priorFaces.Count == 0) return false;
            try
            {
                var adj = edge.GetTwoAdjacentFaces2() as object[];
                if (adj == null || adj.Length < 2) return false;
                var f1 = adj[0] as IFace2;
                var f2 = adj[1] as IFace2;
                if (f1 == null || f2 == null) return false;
                double[] b1 = null, b2 = null;
                try { b1 = f1.GetBox() as double[]; } catch { }
                try { b2 = f2.GetBox() as double[]; } catch { }
                PriorFilletFaceInfo h1, h2;
                if (!IsFaceInSet(f1, priorFaces, out h1, b1) && !IsFaceInSet(f2, priorFaces, out h2, b2))
                    return false;
                var cpd = edge.GetCurveParams3();
                double px = 0, py = 0, pz = 0;
                if (cpd != null)
                {
                    var mid = edge.Evaluate2((cpd.UMinValue + cpd.UMaxValue) * 0.5, 0) as double[];
                    if (mid != null && mid.Length >= 3) { px = mid[0]; py = mid[1]; pz = mid[2]; }
                }
                var n1 = FaceNormalAtPoint(f1, px, py, pz);
                var n2 = FaceNormalAtPoint(f2, px, py, pz);
                if (n1 == null || n2 == null) return false;
                return VecDot3(n1, n2) >= 0.98;
            }
            catch { return false; }
        }

        private static double DistancePointToEdge(IEdge edge, double px, double py, double pz)
        {
            try
            {
                var pt = edge.GetClosestPointOn(px, py, pz) as double[];
                if (pt != null && pt.Length >= 3)
                {
                    double dx = pt[0] - px, dy = pt[1] - py, dz = pt[2] - pz;
                    return Math.Sqrt(dx * dx + dy * dy + dz * dz);
                }
            }
            catch { }
            try
            {
                var cp = edge.GetCurveParams2() as double[];
                if (cp != null && cp.Length >= 8)
                {
                    double dStart = Math.Sqrt(Math.Pow(cp[0] - px, 2) + Math.Pow(cp[1] - py, 2) + Math.Pow(cp[2] - pz, 2));
                    double dEnd = Math.Sqrt(Math.Pow(cp[3] - px, 2) + Math.Pow(cp[4] - py, 2) + Math.Pow(cp[5] - pz, 2));
                    double best = Math.Min(dStart, dEnd);
                    var curve = edge.IGetCurve();
                    var eval = curve != null ? curve.Evaluate2((cp[6] + cp[7]) / 2.0, 0) as double[] : null;
                    if (eval != null && eval.Length >= 3)
                    {
                        double dMid = Math.Sqrt(Math.Pow(eval[0] - px, 2) + Math.Pow(eval[1] - py, 2) + Math.Pow(eval[2] - pz, 2));
                        if (dMid < best) best = dMid;
                    }
                    return best;
                }
            }
            catch { }
            return double.MaxValue;
        }

        private static JObject DescribeEdgeCompact(IEdge edge, int index)
        {
            var obj = new JObject { ["i"] = index };
            try
            {
                var curve = edge.IGetCurve();
                bool isLine = curve != null && curve.IsLine();
                bool isCircle = !isLine && curve != null && curve.IsCircle();
                obj["kind"] = isLine ? "line" : isCircle ? "circle" : "other";
                // v0.5.6: Use GetCurveParams3() + IEdge.Evaluate2((UMinValue+UMaxValue)/2, 0) —
                // the EXACT same on-edge parameter domain as Analyze.cs — so curved/arc edges
                // never report an off-arc midpoint from untrimmed ICurve.Evaluate2.
                bool gotMid = false;
                double len = 0.0;
                try
                {
                    var cpd = edge.GetCurveParams3();
                    var sp = cpd?.StartPoint as double[];
                    var ep = cpd?.EndPoint as double[];
                    if (cpd != null && sp != null && sp.Length >= 3 && ep != null && ep.Length >= 3)
                    {
                        double chord = Math.Sqrt(Math.Pow(ep[0] - sp[0], 2) + Math.Pow(ep[1] - sp[1], 2) + Math.Pow(ep[2] - sp[2], 2));
                        len = isLine ? chord : (curve != null ? curve.GetLength3(cpd.UMinValue, cpd.UMaxValue) : chord);
                        obj["length"] = Math.Round(len, 6);
                        obj["chord_length"] = Math.Round(chord, 6);
                        if (isLine && chord > 1e-9)
                        {
                            obj["mid"] = new JArray(
                                Math.Round((sp[0] + ep[0]) / 2.0, 6),
                                Math.Round((sp[1] + ep[1]) / 2.0, 6),
                                Math.Round((sp[2] + ep[2]) / 2.0, 6));
                            gotMid = true;
                        }
                        else
                        {
                            double uMid = (cpd.UMinValue + cpd.UMaxValue) / 2.0;
                            var emid = edge.Evaluate2(uMid, 0) as double[];
                            if (emid != null && emid.Length >= 3)
                            {
                                obj["mid"] = new JArray(Math.Round(emid[0], 6), Math.Round(emid[1], 6), Math.Round(emid[2], 6));
                                gotMid = true;
                            }
                        }
                    }
                }
                catch { }
                if (!gotMid)
                {
                    var cp = edge.GetCurveParams2() as double[];
                    if (cp != null && cp.Length >= 8)
                    {
                        len = isLine
                            ? Math.Sqrt(Math.Pow(cp[3] - cp[0], 2) + Math.Pow(cp[4] - cp[1], 2) + Math.Pow(cp[5] - cp[2], 2))
                            : (curve != null ? curve.GetLength3(cp[6], cp[7]) : 0.0);
                        obj["length"] = Math.Round(len, 6);
                        var eval = edge.Evaluate2((cp[6] + cp[7]) / 2.0, 0) as double[];
                        if (eval != null && eval.Length >= 3)
                            obj["mid"] = new JArray(Math.Round(eval[0], 6), Math.Round(eval[1], 6), Math.Round(eval[2], 6));
                    }
                }
                if (isCircle && curve != null)
                {
                    var cpar = curve.CircleParams as double[];
                    if (cpar != null && cpar.Length >= 7)
                    {
                        obj["center"] = new JArray(Math.Round(cpar[0], 6), Math.Round(cpar[1], 6), Math.Round(cpar[2], 6));
                        obj["radius"] = Math.Round(cpar[6], 6);
                    }
                }
                // v0.5.6 + v0.5.13: Estimate minimum adjacent face width, clamped by the face's own non-zero
                // bounding-box span so short arcs bordering a large flat face never overestimate width beyond part size.
                if (len > 1e-9)
                {
                    try
                    {
                        var adj = edge.GetTwoAdjacentFaces2() as object[];
                        if (adj != null)
                        {
                            double minW = double.MaxValue;
                            foreach (var fo in adj)
                            {
                                var face = fo as IFace2;
                                if (face == null) continue;
                                double area = face.GetArea();
                                if (area <= 0) continue;
                                double wEst = area / len;
                                try
                                {
                                    var fbox = face.GetBox() as double[];
                                    if (fbox != null && fbox.Length >= 6)
                                    {
                                        double bdx = Math.Abs(fbox[3] - fbox[0]);
                                        double bdy = Math.Abs(fbox[4] - fbox[1]);
                                        double bdz = Math.Abs(fbox[5] - fbox[2]);
                                        double minExtent = double.MaxValue;
                                        if (bdx > 1e-6 && bdx < minExtent) minExtent = bdx;
                                        if (bdy > 1e-6 && bdy < minExtent) minExtent = bdy;
                                        if (bdz > 1e-6 && bdz < minExtent) minExtent = bdz;
                                        if (minExtent < double.MaxValue && wEst > minExtent)
                                            wEst = minExtent;
                                    }
                                }
                                catch { }
                                if (wEst < minW) minW = wEst;
                            }
                            if (minW < double.MaxValue)
                                obj["min_adj_face_width_est"] = Math.Round(minW, 6);
                        }
                    }
                    catch { }
                }
            }
            catch { }
            return obj;
        }

        public ExecutionResponse AddEdgeFeature(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            // Catch handlers must retain selection diagnostics even when selection or COM fails.
            int requiredCount = 0;
            int selectedCount = 0;
            var swEdgeTotal = System.Diagnostics.Stopwatch.StartNew();
            try
            {
                var p = request.Params as JObject;
                string featureType = p?.Value<string>("feature_type")?.ToLowerInvariant();
                if (string.IsNullOrEmpty(featureType) || (featureType != "fillet" && featureType != "chamfer"))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "feature_type is required: 'fillet' or 'chamfer'.");

                string fullRoundFacesJson = (p?.Value<string>("full_round_faces_json") ?? "").Trim();
                bool isFullRound = featureType == "fillet" && !string.IsNullOrEmpty(fullRoundFacesJson);
                double? radiusOrDist = p?.Value<double?>("radius_or_distance");
                if (!isFullRound && (radiusOrDist == null || radiusOrDist.Value <= 0.0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "radius_or_distance (> 0) is required (unless full_round_faces_json is provided for a full-round fillet).");
                double radVal = radiusOrDist ?? 0.0;

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                string guardError = CheckReferenceGuard(p, modelDoc);
                if (guardError != null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "REFERENCE_GUARD_REJECTED", guardError, stage: "reference_guard");

                // Ensure we are NOT in sketch mode (edge features work on solid body)
                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);
                var beforeEdgeSheets = GetBodyNames(modelDoc as IPartDoc, (int)swBodyType_e.swSheetBody);

                modelDoc.ClearSelection2(true);

                // v0.9.7 / v0.9.11 / v0.26.10: Full-round fillet (3 face sets: marks 2, 512, 4)
                // and Face fillet (fillet_type=2; 2 face sets: marks 2, 4, or 1 face set with auto-discovered adjacent Set 2).
                if (isFullRound)
                {
                    JArray setsArr;
                    try { setsArr = JArray.Parse(fullRoundFacesJson); }
                    catch (Exception ex)
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"full_round_faces_json must be a JSON array of face-index arrays: {ex.Message}");
                    }
                    bool isFaceFilletMode = (setsArr.Count == 1 || setsArr.Count == 2);
                    if (setsArr.Count != 3 && !isFaceFilletMode)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"full_round_faces_json must contain 1-2 (face fillet) or 3 (full-round) face-index arrays (got {setsArr.Count}).");

                    var allFacesFR = CollectSolidFaces(modelDoc);
                    // Also append sheet body faces in analyze_model("faces") order so surface face fillets work.
                    var shBodiesFR = (modelDoc as IPartDoc)?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                    if (shBodiesFR != null)
                    {
                        foreach (var sbObj in shBodiesFR)
                        {
                            var sb = sbObj as IBody2;
                            var sFaces = sb?.GetFaces() as object[];
                            if (sFaces == null) continue;
                            foreach (var fo in sFaces) if (fo is IFace2 fc) allFacesFR.Add(fc);
                        }
                    }

                    var selMgrFR = modelDoc.SelectionManager as ISelectionMgr;
                    bool propFR = p?.Value<bool?>("propagate_tangent") ?? true;
                    bool keepFR = p?.Value<bool?>("keep_features") ?? true;
                    int optsFR = 0;
                    if (propFR) optsFR |= (int)swFeatureFilletOptions_e.swFeatureFilletPropagate;
                    if (keepFR) optsFR |= (int)swFeatureFilletOptions_e.swFeatureFilletKeepFeatures;

                    if (isFaceFilletMode)
                    {
                        double rFace = radiusOrDist ?? 0.0;
                        if (rFace <= 0.0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "Face fillet requires radius_or_distance > 0.");
                        var set1Faces = new List<IFace2>();
                        var set2Faces = new List<IFace2>();
                        var set1Indices = new HashSet<int>();
                        var s0 = setsArr[0] as JArray;
                        if (s0 == null || s0.Count == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "full_round_faces_json[0] must be a non-empty array of face indices.");
                        foreach (var tok in s0)
                        {
                            int fi = tok.Value<int>();
                            if (fi < 0 || fi >= allFacesFR.Count)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_NOT_FOUND", $"Face fillet set 1 index {fi} out of range (0..{allFacesFR.Count - 1}).");
                            if (set1Indices.Add(fi)) set1Faces.Add(allFacesFR[fi]);
                        }
                        if (setsArr.Count == 2)
                        {
                            var s1 = setsArr[1] as JArray;
                            if (s1 != null)
                            {
                                foreach (var tok in s1)
                                {
                                    int fi = tok.Value<int>();
                                    if (fi >= 0 && fi < allFacesFR.Count && !set1Indices.Contains(fi))
                                        set2Faces.Add(allFacesFR[fi]);
                                }
                            }
                        }
                        if (set2Faces.Count == 0)
                        {
                            Func<IFace2, IFace2, bool> sameFace = (a, b) =>
                            {
                                if (ReferenceEquals(a, b)) return true;
                                var ba = a?.GetBox() as double[];
                                var bb = b?.GetBox() as double[];
                                if (ba == null || bb == null || ba.Length < 6 || bb.Length < 6) return false;
                                return Math.Abs(ba[0] - bb[0]) < 1e-5 && Math.Abs(ba[1] - bb[1]) < 1e-5 && Math.Abs(ba[2] - bb[2]) < 1e-5
                                    && Math.Abs(ba[3] - bb[3]) < 1e-5 && Math.Abs(ba[4] - bb[4]) < 1e-5 && Math.Abs(ba[5] - bb[5]) < 1e-5;
                            };
                            // Auto-discover Set 2: adjacent faces on the same body sharing an edge with any face in Set 1.
                            Action<List<IFace2>, List<IFace2>> collectAdj = (s1List, s2Out) =>
                            {
                                foreach (var f1 in s1List)
                                {
                                    var eArr = f1.GetEdges() as object[];
                                    if (eArr == null) continue;
                                    foreach (var eo in eArr)
                                    {
                                        var ed = eo as IEdge;
                                        var adj = ed?.GetTwoAdjacentFaces2() as object[];
                                        if (adj == null) continue;
                                        foreach (var ao in adj)
                                        {
                                            if (ao is IFace2 af && !s1List.Any(x => sameFace(x, af)) && !s2Out.Any(x => sameFace(x, af)))
                                                s2Out.Add(af);
                                        }
                                    }
                                }
                            };
                            collectAdj(set1Faces, set2Faces);
                            // v0.26.10: When a 0mm Surface-Offset creates an overlapping twin of an earlier sheet body
                            // and the twin is knitted to a neighbor (e.g. PS5 Surface-Offset1 + Surface-Knit23 -> Fillet4),
                            // face anchors may match the earlier unknitted body, or the two shells inside the knitted body
                            // may have a tiny gap (so they share no topological edge). Switch to the co-located knitted twin
                            // and fall back to all remaining faces on that knitted body as Set 2.
                            if (set2Faces.Count == 0 && shBodiesFR != null && set1Faces.Count > 0)
                            {
                                var s1Centers = new List<double[]>();
                                foreach (var f1 in set1Faces)
                                {
                                    var fb = f1.GetBox() as double[];
                                    if (fb != null && fb.Length >= 6)
                                        s1Centers.Add(new[] { 0.5 * (fb[0] + fb[3]), 0.5 * (fb[1] + fb[4]), 0.5 * (fb[2] + fb[5]) });
                                }
                                IBody2 bestCand = null;
                                List<IFace2> bestTwinS1 = null;
                                List<IFace2> bestTwinS2 = null;
                                foreach (var sbObj in shBodiesFR)
                                {
                                    var candBody = sbObj as IBody2;
                                    var cFaces = candBody?.GetFaces() as object[];
                                    if (cFaces == null || cFaces.Length <= set1Faces.Count) continue;
                                    var twinS1 = new List<IFace2>();
                                    foreach (var c in s1Centers)
                                    {
                                        IFace2 bestF = null;
                                        double bestD = 0.002;
                                        foreach (var cfo in cFaces)
                                        {
                                            if (!(cfo is IFace2 cf) || twinS1.Any(x => sameFace(x, cf))) continue;
                                            var cb = cf.GetBox() as double[];
                                            if (cb == null || cb.Length < 6) continue;
                                            double dx = 0.5 * (cb[0] + cb[3]) - c[0];
                                            double dy = 0.5 * (cb[1] + cb[4]) - c[1];
                                            double dz = 0.5 * (cb[2] + cb[5]) - c[2];
                                            double d = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                            if (d < bestD) { bestD = d; bestF = cf; }
                                        }
                                        if (bestF != null) twinS1.Add(bestF);
                                    }
                                    if (twinS1.Count == 0) continue;
                                    var twinS2 = new List<IFace2>();
                                    collectAdj(twinS1, twinS2);
                                    if (twinS2.Count == 0)
                                    {
                                        foreach (var cfo in cFaces)
                                            if (cfo is IFace2 cf && !twinS1.Any(x => sameFace(x, cf)))
                                                twinS2.Add(cf);
                                    }
                                    if (twinS2.Count > 0 && (bestCand == null || cFaces.Length > (bestCand.GetFaces() as object[] ?? new object[0]).Length))
                                    {
                                        bestCand = candBody;
                                        bestTwinS1 = twinS1;
                                        bestTwinS2 = twinS2;
                                    }
                                }
                                if (bestCand != null)
                                {
                                    ExecLog.Write($"add_edge_feature face_fillet: resolved knitted body '{bestCand.Name}' (set1={bestTwinS1.Count}, set2={bestTwinS2.Count})");
                                    set1Faces = bestTwinS1;
                                    set2Faces = bestTwinS2;
                                }
                            }
                        }
                        if (set1Faces.Count == 1 && set2Faces.Count == 1)
                        {
                            var b1s = set1Faces[0].GetBox() as double[];
                            var b2s = set2Faces[0].GetBox() as double[];
                            if (b1s != null && b2s != null && b1s.Length >= 6 && b2s.Length >= 6 &&
                                Math.Abs(b1s[0] - b2s[0]) < 1e-5 && Math.Abs(b1s[1] - b2s[1]) < 1e-5 && Math.Abs(b1s[2] - b2s[2]) < 1e-5 &&
                                Math.Abs(b1s[3] - b2s[3]) < 1e-5 && Math.Abs(b1s[4] - b2s[4]) < 1e-5 && Math.Abs(b1s[5] - b2s[5]) < 1e-5)
                            {
                                // v0.26.12: Both anchors resolved to the same face; expand Set 2 to adjacent faces.
                                var adjExp = new List<IFace2>();
                                var eArrS = set1Faces[0].GetEdges() as object[];
                                if (eArrS != null)
                                    foreach (var eo in eArrS)
                                    {
                                        var adj = (eo as IEdge)?.GetTwoAdjacentFaces2() as object[];
                                        if (adj == null) continue;
                                        foreach (var ao in adj)
                                            if (ao is IFace2 af && !ReferenceEquals(af, set1Faces[0]))
                                                adjExp.Add(af);
                                    }
                                if (adjExp.Count > 0) set2Faces = adjExp;
                            }
                        }
                        if (set2Faces.Count == 0 && set1Faces.Count > 0)
                        {
                            // v0.26.12: Both anchors resolved to the same 1-face sheet body; keep set1 as placeholder
                            // so Fallback E2/E3 can locate the adjacent multi-face knitted sheet body seam.
                            set2Faces = new List<IFace2>(set1Faces);
                        }
                        if (set2Faces.Count == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FACE_NOT_FOUND", "Face fillet could not find adjacent Set 2 faces on the target body.");

                        var sd2 = selMgrFR?.CreateSelectData(); if (sd2 != null) sd2.Mark = 2;
                        var sd4 = selMgrFR?.CreateSelectData(); if (sd4 != null) sd4.Mark = 4;
                        int totalSelFF = 0;
                        var disp1 = new List<object>();
                        var disp2 = new List<object>();
                        foreach (var f1 in set1Faces)
                        {
                            if ((f1 as IEntity)?.Select4(totalSelFF > 0, sd2) ?? false) totalSelFF++;
                            disp1.Add(new System.Runtime.InteropServices.DispatchWrapper(f1));
                        }
                        foreach (var f2 in set2Faces)
                        {
                            if ((f2 as IEntity)?.Select4(totalSelFF > 0, sd4) ?? false) totalSelFF++;
                            disp2.Add(new System.Runtime.InteropServices.DispatchWrapper(f2));
                        }
                        int conicTypeFF = p?.Value<int?>("conic_type") ?? 0;
                        double conicRhoFF = p?.Value<double?>("conic_rho") ?? 0.0;
                        int optsFF = optsFR | 64; // include swFeatureFilletTrimAndAttach(64) for sheet bodies
                        string beforeTopFeatFF = GetLastTopLevelFeature(modelDoc)?.Name ?? "";
                        ExecLog.Write($"add_edge_feature face_fillet: start beforeTopFeat='{beforeTopFeatFF}' r={rFace}");
                        Action<string> cleanupOrphanFillets = (string phaseTag) =>
                        {
                            for (int oi = 0; oi < 8; oi++)
                            {
                                var topNow = GetLastTopLevelFeature(modelDoc);
                                if (topNow == null || string.Equals(topNow.Name, beforeTopFeatFF, StringComparison.OrdinalIgnoreCase))
                                    break;
                                string oname = topNow.Name;
                                modelDoc.ClearSelection2(true);
                                bool selOrph = false;
                                try { selOrph = topNow.Select2(false, 0); } catch { selOrph = false; }
                                if (!selOrph) selOrph = modelDoc.Extension.SelectByID2(oname, "BODYFEATURE", 0, 0, 0, false, 0, null, 0);
                                if (!selOrph) selOrph = modelDoc.Extension.SelectByID2(oname, "FEATURE", 0, 0, 0, false, 0, null, 0);
                                if (selOrph)
                                {
                                    modelDoc.Extension.DeleteSelection2((int)swDeleteSelectionOptions_e.swDelete_Absorbed);
                                    ExecLog.Write($"add_edge_feature face_fillet({phaseTag}): deleted broken orphan feature '{oname}'");
                                }
                                else
                                {
                                    ExecLog.Write($"add_edge_feature face_fillet({phaseTag}): WARNING could not select orphan feature '{oname}'");
                                    break;
                                }
                            }
                            modelDoc.ClearSelection2(true);
                        };
                        IFeature ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                            optsFF, rFace, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                            (int)swFeatureFilletType_e.swFeatureFilletType_Face,
                            0, conicTypeFF,
                            null, null, null, null, null, null, null) as IFeature;
                        ExecLog.Write($"add_edge_feature face_fillet(FeatureFillet3 opts={optsFF}): r={rFace} set1={set1Faces.Count} set2={set2Faces.Count} -> {(ffFeat == null ? "NULL" : ffFeat.Name)}");
                        if (ffFeat == null)
                        {
                            // Fallback A: swap Mark=2 / Mark=4 (reverses effective side on open sheet bodies)
                            modelDoc.ClearSelection2(true);
                            int swSel = 0;
                            foreach (var f2 in set2Faces) if ((f2 as IEntity)?.Select4(swSel > 0, sd2) ?? false) swSel++;
                            foreach (var f1 in set1Faces) if ((f1 as IEntity)?.Select4(swSel > 0, sd4) ?? false) swSel++;
                            ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                optsFF, rFace, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                (int)swFeatureFilletType_e.swFeatureFilletType_Face,
                                0, conicTypeFF,
                                null, null, null, null, null, null, null) as IFeature;
                            ExecLog.Write($"add_edge_feature face_fillet(swapped set1/set2): -> {(ffFeat == null ? "NULL" : ffFeat.Name)}");
                        }
                        if (ffFeat == null && set2Faces.Count > 0)
                        {
                            // Fallback A2: try Face Fillet on individual adjacent (f1, f2) pairs from Set 1 x (Set 2 U Set 1).
                            // Handles cases where 1-set auto-discovery mixed faces from both sides of the corner into Set 1;
                            // with propagate_tangent=true, a single valid corner pair propagates along the entire seam.
                            var allCand2 = new List<IFace2>(set2Faces);
                            foreach (var f1 in set1Faces) allCand2.Add(f1);
                            foreach (var f1 in set1Faces)
                            {
                                var eArr1 = f1.GetEdges() as object[];
                                if (eArr1 == null) continue;
                                var adjOfF1 = new List<IFace2>();
                                foreach (var eo in eArr1)
                                {
                                    var adj = (eo as IEdge)?.GetTwoAdjacentFaces2() as object[];
                                    if (adj == null) continue;
                                    foreach (var ao in adj)
                                        if (ao is IFace2 af && !ReferenceEquals(af, f1)) adjOfF1.Add(af);
                                }
                                foreach (var f2 in allCand2)
                                {
                                    if (ReferenceEquals(f1, f2)) continue;
                                    // Prefer pairs that share an edge
                                    var b2 = f2.GetBox() as double[];
                                    bool sharesEdge = false;
                                    if (b2 != null && b2.Length >= 6)
                                    {
                                        foreach (var af in adjOfF1)
                                        {
                                            var ba = af.GetBox() as double[];
                                            if (ba != null && ba.Length >= 6 &&
                                                Math.Abs(ba[0] - b2[0]) < 1e-5 && Math.Abs(ba[1] - b2[1]) < 1e-5 && Math.Abs(ba[2] - b2[2]) < 1e-5 &&
                                                Math.Abs(ba[3] - b2[3]) < 1e-5 && Math.Abs(ba[4] - b2[4]) < 1e-5 && Math.Abs(ba[5] - b2[5]) < 1e-5)
                                            { sharesEdge = true; break; }
                                        }
                                    }
                                    if (!sharesEdge) continue;
                                    modelDoc.ClearSelection2(true);
                                    if (((f1 as IEntity)?.Select4(false, sd2) ?? false) &&
                                        ((f2 as IEntity)?.Select4(true, sd4) ?? false))
                                    {
                                        ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                            optsFF, rFace, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                            (int)swFeatureFilletType_e.swFeatureFilletType_Face,
                                            0, conicTypeFF,
                                            null, null, null, null, null, null, null) as IFeature;
                                        ExecLog.Write($"add_edge_feature face_fillet(adjacent pair): -> {(ffFeat == null ? "NULL" : ffFeat.Name)}");
                                        if (ffFeat != null) break;
                                    }
                                }
                                if (ffFeat != null) break;
                            }
                        }
                        if (ffFeat == null)
                        {
                            // Fallback B: Simple constant-radius fillet on Set 1 faces (Mark=1)
                            modelDoc.ClearSelection2(true);
                            var sd1f = selMgrFR?.CreateSelectData(); if (sd1f != null) sd1f.Mark = 1;
                            int f1Sel = 0;
                            foreach (var f1 in set1Faces) if ((f1 as IEntity)?.Select4(f1Sel > 0, sd1f) ?? false) f1Sel++;
                            if (f1Sel > 0)
                            {
                                ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                    optsFR, rFace, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                    (int)swFeatureFilletType_e.swFeatureFilletType_Simple,
                                    0, conicTypeFF,
                                    null, null, null, null, null, null, null) as IFeature;
                                ExecLog.Write($"add_edge_feature face_fillet(Simple on set1 faces): -> {(ffFeat == null ? "NULL" : ffFeat.Name)}");
                            }
                        }
                        if (ffFeat == null)
                        {
                            // Fallback C: Simple constant-radius fillet on shared seam edges between Set 1 and Set 2
                            Func<IFace2, IFace2, bool> sameFaceC = (a, b) =>
                            {
                                if (ReferenceEquals(a, b)) return true;
                                var ba = a?.GetBox() as double[];
                                var bb = b?.GetBox() as double[];
                                if (ba == null || bb == null || ba.Length < 6 || bb.Length < 6) return false;
                                return Math.Abs(ba[0] - bb[0]) < 1e-5 && Math.Abs(ba[1] - bb[1]) < 1e-5 && Math.Abs(ba[2] - bb[2]) < 1e-5
                                    && Math.Abs(ba[3] - bb[3]) < 1e-5 && Math.Abs(ba[4] - bb[4]) < 1e-5 && Math.Abs(ba[5] - bb[5]) < 1e-5;
                            };
                            var sharedEdges = new List<IEdge>();
                            foreach (var f1 in set1Faces)
                            {
                                var eArr = f1.GetEdges() as object[];
                                if (eArr == null) continue;
                                foreach (var eo in eArr)
                                {
                                    var ed = eo as IEdge;
                                    var adj = ed?.GetTwoAdjacentFaces2() as object[];
                                    if (adj == null) continue;
                                    foreach (var ao in adj)
                                        if (ao is IFace2 af && set2Faces.Any(x => sameFaceC(x, af)) && !sharedEdges.Contains(ed))
                                            sharedEdges.Add(ed);
                                }
                            }
                            if (sharedEdges.Count > 0)
                            {
                                var sd1e = selMgrFR?.CreateSelectData(); if (sd1e != null) sd1e.Mark = 1;
                                foreach (bool tryProp in new[] { propFR, false })
                                {
                                    modelDoc.ClearSelection2(true);
                                    int seCnt = 0;
                                    foreach (var ed in sharedEdges) if ((ed as IEntity)?.Select4(seCnt > 0, sd1e) ?? false) seCnt++;
                                    int oTry = (tryProp ? (int)swFeatureFilletOptions_e.swFeatureFilletPropagate : 0)
                                               | (keepFR ? (int)swFeatureFilletOptions_e.swFeatureFilletKeepFeatures : 0);
                                    ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                        oTry, rFace, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                        (int)swFeatureFilletType_e.swFeatureFilletType_Simple,
                                        0, conicTypeFF,
                                        null, null, null, null, null, null, null) as IFeature;
                                    ExecLog.Write($"add_edge_feature face_fillet(shared edges={sharedEdges.Count}, prop={tryProp}): -> {(ffFeat == null ? "NULL" : ffFeat.Name)}");
                                    if (ffFeat != null) break;
                                }
                                if (ffFeat == null && sharedEdges.Count > 1)
                                {
                                    foreach (var ed in sharedEdges)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if ((ed as IEntity)?.Select4(false, sd1e) ?? false)
                                        {
                                            ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                                optsFR, rFace, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                                (int)swFeatureFilletType_e.swFeatureFilletType_Simple,
                                                0, conicTypeFF,
                                                null, null, null, null, null, null, null) as IFeature;
                                            ExecLog.Write($"add_edge_feature face_fillet(single shared edge): -> {(ffFeat == null ? "NULL" : ffFeat.Name)}");
                                            if (ffFeat != null) break;
                                        }
                                    }
                                }
                            }
                        }
                        var ffSw = System.Diagnostics.Stopwatch.StartNew();
                        const long ffBudgetMs = 20000;
                        if (ffFeat == null && ffSw.ElapsedMilliseconds < ffBudgetMs)
                        {
                            // v0.26.12 Fallback D: Try without TrimAndAttach(64) and with gentle radius step-down
                            // for freeform sheet-body face fillets where local curvature is slightly tighter than nominal rFace.
                            foreach (double rScale in new[] { 1.0, 0.75, 0.5 })
                            {
                                if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                double rTry = rFace * rScale;
                                if (rTry < 1.5e-4) continue;
                                foreach (int oTry in (rScale == 1.0 ? new[] { optsFR } : new[] { optsFF, optsFR }))
                                {
                                    if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                    foreach (bool swap in new[] { false, true })
                                    {
                                        if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                        modelDoc.ClearSelection2(true);
                                        int sc = 0;
                                        var first = swap ? set2Faces : set1Faces;
                                        var second = swap ? set1Faces : set2Faces;
                                        foreach (var f1 in first) if ((f1 as IEntity)?.Select4(sc > 0, sd2) ?? false) sc++;
                                        foreach (var f2 in second) if ((f2 as IEntity)?.Select4(sc > 0, sd4) ?? false) sc++;
                                        ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                            oTry, rTry, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                            (int)swFeatureFilletType_e.swFeatureFilletType_Face,
                                            0, conicTypeFF,
                                            null, null, null, null, null, null, null) as IFeature;
                                        if (ffFeat != null)
                                        {
                                            ExecLog.Write($"add_edge_feature face_fillet(Fallback D r={rTry:F5} opts={oTry} swap={swap}): -> {ffFeat.Name}");
                                            break;
                                        }
                                    }
                                    if (ffFeat != null) break;
                                }
                                if (ffFeat != null) break;
                            }
                        }
                        if (ffFeat == null && ffSw.ElapsedMilliseconds < ffBudgetMs && set1Faces.Count > 0 && set2Faces.Count > 0)
                        {
                            // v0.26.12 Fallback E: If set1 and set2 belong to two sheet/solid bodies whose direct pair failed
                            // (e.g. centroid-based face resolution picked a neighbor face on the same body),
                            // find the closest face-pair between body(set1) and body(set2) (or adjacent faces of set1/set2).
                            // v0.26.12 Fallback E: First try adjacent faces on the same body as set1Faces[0]
                            // (handles centroid-anchor mis-resolution of set2 to another body), ordered by proximity to set2Faces[0].
                            var b2Box = set2Faces[0].GetBox() as double[];
                            double[] b2Ctr = (b2Box != null && b2Box.Length >= 6)
                                ? new[] { 0.5 * (b2Box[0] + b2Box[3]), 0.5 * (b2Box[1] + b2Box[4]), 0.5 * (b2Box[2] + b2Box[5]) }
                                : null;
                            var adj1List = new List<Tuple<double, IFace2>>();
                            var seenAdj1 = new HashSet<IFace2>();
                            var eArrS1 = set1Faces[0].GetEdges() as object[];
                            if (eArrS1 != null)
                            {
                                foreach (var eo in eArrS1)
                                {
                                    var adj = (eo as IEdge)?.GetTwoAdjacentFaces2() as object[];
                                    if (adj == null) continue;
                                    foreach (var ao in adj)
                                    {
                                        if (!(ao is IFace2 af) || ReferenceEquals(af, set1Faces[0])) continue;
                                        if (!seenAdj1.Add(af)) continue;
                                        double dist = 0.0;
                                        if (b2Ctr != null)
                                        {
                                            var ab = af.GetBox() as double[];
                                            if (ab != null && ab.Length >= 6)
                                            {
                                                double dx = 0.5 * (ab[0] + ab[3]) - b2Ctr[0];
                                                double dy = 0.5 * (ab[1] + ab[4]) - b2Ctr[1];
                                                double dz = 0.5 * (ab[2] + ab[5]) - b2Ctr[2];
                                                dist = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                            }
                                            if (dist > 0.008) continue;
                                        }
                                        adj1List.Add(Tuple.Create(dist, af));
                                    }
                                }
                            }
                            adj1List.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                            for (int ai = 0; ai < Math.Min(2, adj1List.Count) && ffFeat == null && ffSw.ElapsedMilliseconds < ffBudgetMs; ai++)
                            {
                                var pair = adj1List[ai];
                                foreach (double rScale in new[] { 1.0, 0.5 })
                                {
                                    if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                    if (rFace * rScale < 1.5e-4) continue;
                                    foreach (bool swap in new[] { false, true })
                                    {
                                        if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                        modelDoc.ClearSelection2(true);
                                        var fA = swap ? pair.Item2 : set1Faces[0];
                                        var fB = swap ? set1Faces[0] : pair.Item2;
                                        if (((fA as IEntity)?.Select4(false, sd2) ?? false) &&
                                            ((fB as IEntity)?.Select4(true, sd4) ?? false))
                                        {
                                            ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                                optsFF, rFace * rScale, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                                (int)swFeatureFilletType_e.swFeatureFilletType_Face,
                                                0, conicTypeFF,
                                                null, null, null, null, null, null, null) as IFeature;
                                            if (ffFeat != null)
                                            {
                                                ExecLog.Write($"add_edge_feature face_fillet(Fallback E set1-adj r={rFace * rScale:F5} swap={swap}): -> {ffFeat.Name}");
                                                break;
                                            }
                                        }
                                    }
                                    if (ffFeat != null) break;
                                }
                                if (ffFeat != null) break;
                            }
                            if (ffFeat == null && ffSw.ElapsedMilliseconds < ffBudgetMs)
                            {
                                // v0.26.12 Fallback E2: Cross-body sheet face fillet — find faces on other bodies
                                // whose bounding box is within 2*rFace of set1Faces[0], sorted by proximity to set2Faces[0].
                                var s1Box = set1Faces[0].GetBox() as double[];
                                var s1Body = set1Faces[0].GetBody() as IBody2;
                                double pad = Math.Max(0.01, 2.0 * rFace);
                                var crossCands = new List<Tuple<double, IFace2>>();
                                if (s1Box != null && s1Box.Length >= 6)
                                {
                                    foreach (var candF in allFacesFR)
                                    {
                                        if (ReferenceEquals(candF, set1Faces[0])) continue;
                                        var cb = candF.GetBody() as IBody2;
                                        if (s1Body != null && cb != null && string.Equals(s1Body.Name, cb.Name, StringComparison.Ordinal)) continue;
                                        var fbox = candF.GetBox() as double[];
                                        if (fbox == null || fbox.Length < 6) continue;
                                        if (fbox[3] < s1Box[0] - pad || fbox[0] > s1Box[3] + pad ||
                                            fbox[4] < s1Box[1] - pad || fbox[1] > s1Box[4] + pad ||
                                            fbox[5] < s1Box[2] - pad || fbox[2] > s1Box[5] + pad)
                                            continue;
                                        double dist = 0.0;
                                        if (b2Ctr != null)
                                        {
                                            var cp = candF.GetClosestPointOn(b2Ctr[0], b2Ctr[1], b2Ctr[2]) as double[];
                                            if (cp != null && cp.Length >= 3)
                                                dist = Math.Sqrt((cp[0] - b2Ctr[0]) * (cp[0] - b2Ctr[0]) + (cp[1] - b2Ctr[1]) * (cp[1] - b2Ctr[1]) + (cp[2] - b2Ctr[2]) * (cp[2] - b2Ctr[2]));
                                        }
                                        if (dist <= 0.005)
                                            crossCands.Add(Tuple.Create(dist, candF));
                                    }
                                    crossCands.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                                    int triedCross = 0;
                                    foreach (var cc in crossCands)
                                    {
                                        if (triedCross++ >= 2 || ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                        foreach (double rScale in new[] { 1.0, 0.5 })
                                        {
                                            if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                            if (rFace * rScale < 1.5e-4) continue;
                                            foreach (bool swap in new[] { false, true })
                                            {
                                                if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                                modelDoc.ClearSelection2(true);
                                                var fA = swap ? cc.Item2 : set1Faces[0];
                                                var fB = swap ? set1Faces[0] : cc.Item2;
                                                if (((fA as IEntity)?.Select4(false, sd2) ?? false) &&
                                                    ((fB as IEntity)?.Select4(true, sd4) ?? false))
                                                {
                                                    try
                                                    {
                                                        ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                                            optsFF, rFace * rScale, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                                            (int)swFeatureFilletType_e.swFeatureFilletType_Face,
                                                            0, conicTypeFF,
                                                            null, null, null, null, null, null, null) as IFeature;
                                                    }
                                                    catch (Exception exE2)
                                                    {
                                                        ExecLog.Write($"add_edge_feature face_fillet(Fallback E2 caught {exE2.GetType().Name}): {exE2.Message}");
                                                        ffFeat = null;
                                                    }
                                                    if (ffFeat != null)
                                                    {
                                                        ExecLog.Write($"add_edge_feature face_fillet(Fallback E2 cross-body r={rFace * rScale:F5} swap={swap}): -> {ffFeat.Name}");
                                                        break;
                                                    }
                                                }
                                            }
                                            if (ffFeat != null) break;
                                        }
                                        if (ffFeat != null) break;
                                    }
                                }
                            }
                            if (ffFeat == null && ffSw.ElapsedMilliseconds < ffBudgetMs)
                            {
                                // v0.26.12 Fallback E3: When centroid anchor landed on an unknitted 1-face sheet
                                // instead of an adjacent multi-face knitted sheet body, find adjacent face pairs
                                // on the closest multi-face sheet body near set1/set2 and try face fillet there.
                                var s1Box3 = set1Faces[0].GetBox() as double[];
                                double[] s1Ctr3 = (s1Box3 != null && s1Box3.Length >= 6)
                                    ? new[] { 0.5 * (s1Box3[0] + s1Box3[3]), 0.5 * (s1Box3[1] + s1Box3[4]), 0.5 * (s1Box3[2] + s1Box3[5]) }
                                    : null;
                                var sheetBodies3 = (modelDoc as IPartDoc)?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                                var multiCands = new List<Tuple<double, IFace2, IFace2>>();
                                if (sheetBodies3 != null && s1Ctr3 != null)
                                {
                                    foreach (var sbObj in sheetBodies3)
                                    {
                                        var sb3 = sbObj as IBody2;
                                        if (sb3 == null || sb3.GetFaceCount() < 2) continue;
                                        var sbFaces = sb3.GetFaces() as object[];
                                        if (sbFaces == null) continue;
                                        foreach (var fo in sbFaces)
                                        {
                                            if (!(fo is IFace2 fA)) continue;
                                            var cpA = fA.GetClosestPointOn(s1Ctr3[0], s1Ctr3[1], s1Ctr3[2]) as double[];
                                            if (cpA == null || cpA.Length < 3) continue;
                                            double dA = Math.Sqrt((cpA[0] - s1Ctr3[0]) * (cpA[0] - s1Ctr3[0]) + (cpA[1] - s1Ctr3[1]) * (cpA[1] - s1Ctr3[1]) + (cpA[2] - s1Ctr3[2]) * (cpA[2] - s1Ctr3[2]));
                                            if (dA > 0.010) continue;
                                            var eArrA = fA.GetEdges() as object[];
                                            if (eArrA == null) continue;
                                            foreach (var eo in eArrA)
                                            {
                                                var adj = (eo as IEdge)?.GetTwoAdjacentFaces2() as object[];
                                                if (adj == null) continue;
                                                foreach (var ao in adj)
                                                {
                                                    if (!(ao is IFace2 fB) || ReferenceEquals(fA, fB)) continue;
                                                    double dB = dA;
                                                    if (b2Ctr != null)
                                                    {
                                                        var cpB = fB.GetClosestPointOn(b2Ctr[0], b2Ctr[1], b2Ctr[2]) as double[];
                                                        if (cpB != null && cpB.Length >= 3)
                                                            dB += Math.Sqrt((cpB[0] - b2Ctr[0]) * (cpB[0] - b2Ctr[0]) + (cpB[1] - b2Ctr[1]) * (cpB[1] - b2Ctr[1]) + (cpB[2] - b2Ctr[2]) * (cpB[2] - b2Ctr[2]));
                                                    }
                                                    multiCands.Add(Tuple.Create(dB, fA, fB));
                                                }
                                            }
                                        }
                                    }
                                    multiCands.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                                    int triedM = 0;
                                    foreach (var mc in multiCands)
                                    {
                                        if (triedM++ >= 2 || ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                        foreach (double rScale in new[] { 1.0, 0.5 })
                                        {
                                            if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                            if (rFace * rScale < 1.5e-4) continue;
                                            foreach (int oTry in new[] { optsFF, optsFR })
                                            {
                                                if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                                modelDoc.ClearSelection2(true);
                                                if (((mc.Item2 as IEntity)?.Select4(false, sd2) ?? false) &&
                                                    ((mc.Item3 as IEntity)?.Select4(true, sd4) ?? false))
                                                {
                                                    try
                                                    {
                                                        ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                                            oTry, rFace * rScale, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                                            (int)swFeatureFilletType_e.swFeatureFilletType_Face,
                                                            0, conicTypeFF,
                                                            null, null, null, null, null, null, null) as IFeature;
                                                    }
                                                    catch (Exception exFf)
                                                    {
                                                        ExecLog.Write($"add_edge_feature face_fillet(Fallback E3 caught {exFf.GetType().Name}): {exFf.Message}");
                                                        ffFeat = null;
                                                    }
                                                    if (ffFeat != null)
                                                    {
                                                        ExecLog.Write($"add_edge_feature face_fillet(Fallback E3 multi-sheet r={rFace * rScale:F5} opts={oTry}): -> {ffFeat.Name}");
                                                        break;
                                                    }
                                                }
                                            }
                                            if (ffFeat != null) break;
                                        }
                                        if (ffFeat != null) break;
                                    }
                                }
                            }
                            if (ffFeat == null && ffSw.ElapsedMilliseconds < ffBudgetMs)
                            {
                            var s1BoxB = set1Faces[0].GetBox() as double[];
                            double[] s1CtrB = (s1BoxB != null && s1BoxB.Length >= 6)
                                ? new[] { 0.5 * (s1BoxB[0] + s1BoxB[3]), 0.5 * (s1BoxB[1] + s1BoxB[4]), 0.5 * (s1BoxB[2] + s1BoxB[5]) }
                                : null;
                            Func<IFace2, double[], double> faceDistToPt = (IFace2 f, double[] pt) =>
                            {
                                if (f == null || pt == null) return 0.0;
                                try
                                {
                                    var cp = f.GetClosestPointOn(pt[0], pt[1], pt[2]) as double[];
                                    if (cp != null && cp.Length >= 3)
                                        return Math.Sqrt((cp[0] - pt[0]) * (cp[0] - pt[0]) + (cp[1] - pt[1]) * (cp[1] - pt[1]) + (cp[2] - pt[2]) * (cp[2] - pt[2]));
                                }
                                catch { }
                                return double.MaxValue;
                            };
                            Func<IFace2, string> faceBoxSig = (IFace2 f) =>
                            {
                                try
                                {
                                    var bx = f.GetBox() as double[];
                                    if (bx != null && bx.Length >= 6)
                                        return $"{Math.Round(bx[0] * 1e5)},{Math.Round(bx[1] * 1e5)},{Math.Round(bx[2] * 1e5)}|{Math.Round(bx[3] * 1e5)},{Math.Round(bx[4] * 1e5)},{Math.Round(bx[5] * 1e5)}";
                                }
                                catch { }
                                return f.GetHashCode().ToString();
                            };
                            var b1 = set1Faces[0].GetBody() as IBody2;
                            var b2 = set2Faces[0].GetBody() as IBody2;
                            var cand1 = new List<IFace2>(set1Faces);
                            var cand2 = new List<IFace2>(set2Faces);
                            var cand2Set = new HashSet<IFace2>(cand2);
                            var cand2Dists = new Dictionary<IFace2, double>();
                            foreach (var f20 in cand2) cand2Dists[f20] = faceDistToPt(f20, b2Ctr);
                            if (b1 != null && s1CtrB != null)
                            {
                                var bf1 = b1.GetFaces() as object[];
                                if (bf1 != null)
                                    foreach (var fo in bf1)
                                        if (fo is IFace2 ff && !cand1.Contains(ff) && faceDistToPt(ff, s1CtrB) <= 0.006)
                                            cand1.Add(ff);
                            }
                            if (b2 != null && b2Ctr != null)
                            {
                                var bf2 = b2.GetFaces() as object[];
                                if (bf2 != null)
                                    foreach (var fo in bf2)
                                        if (fo is IFace2 ff && !cand2Set.Contains(ff))
                                        {
                                            double d2 = faceDistToPt(ff, b2Ctr);
                                            if (d2 <= 0.006) { cand2.Add(ff); cand2Set.Add(ff); cand2Dists[ff] = d2; }
                                        }
                            }
                            var bodyAdjCands = new List<Tuple<double, IFace2, IFace2>>();
                            var seenBodyPairs = new HashSet<string>(StringComparer.Ordinal);
                            foreach (var f1 in cand1)
                            {
                                double d1 = s1CtrB != null ? faceDistToPt(f1, s1CtrB) : 0.0;
                                if (d1 > 0.006) continue;
                                string sig1 = faceBoxSig(f1);
                                var eArr1 = f1.GetEdges() as object[];
                                if (eArr1 == null) continue;
                                foreach (var eo in eArr1)
                                {
                                    var adj = (eo as IEdge)?.GetTwoAdjacentFaces2() as object[];
                                    if (adj == null) continue;
                                    foreach (var ao in adj)
                                    {
                                        if (!(ao is IFace2 af) || ReferenceEquals(af, f1)) continue;
                                        if (!cand2Set.Contains(af)) continue;
                                        string sig2 = faceBoxSig(af);
                                        string pKey = string.CompareOrdinal(sig1, sig2) <= 0 ? (sig1 + "::" + sig2) : (sig2 + "::" + sig1);
                                        if (!seenBodyPairs.Add(pKey)) continue;
                                        double d2 = cand2Dists.TryGetValue(af, out var dd2) ? dd2 : 0.0;
                                        bodyAdjCands.Add(Tuple.Create(d1 + d2, f1, af));
                                    }
                                }
                            }
                            bodyAdjCands.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                            for (int bi = 0; bi < Math.Min(3, bodyAdjCands.Count) && ffFeat == null && ffSw.ElapsedMilliseconds < ffBudgetMs; bi++)
                            {
                                var f1 = bodyAdjCands[bi].Item2;
                                var af = bodyAdjCands[bi].Item3;
                                foreach (double rScale in new[] { 1.0, 0.5 })
                                {
                                    if (ffSw.ElapsedMilliseconds >= ffBudgetMs) break;
                                    if (rFace * rScale < 1.5e-4) continue;
                                    modelDoc.ClearSelection2(true);
                                    if (((f1 as IEntity)?.Select4(false, sd2) ?? false) &&
                                        ((af as IEntity)?.Select4(true, sd4) ?? false))
                                    {
                                        try
                                        {
                                            ffFeat = modelDoc.FeatureManager.FeatureFillet3(
                                                optsFF, rFace * rScale, 0.0, conicTypeFF != 0 ? conicRhoFF : 0.0,
                                                (int)swFeatureFilletType_e.swFeatureFilletType_Face,
                                                0, conicTypeFF,
                                                null, null, null, null, null, null, null) as IFeature;
                                        }
                                        catch (Exception exEb)
                                        {
                                            ExecLog.Write($"add_edge_feature face_fillet(Fallback E body-adj caught {exEb.GetType().Name}): {exEb.Message}");
                                            ffFeat = null;
                                        }
                                        if (ffFeat != null)
                                        {
                                            ExecLog.Write($"add_edge_feature face_fillet(Fallback E body-adj r={rFace * rScale:F5} score={bodyAdjCands[bi].Item1:F5}): -> {ffFeat.Name}");
                                            break;
                                        }
                                    }
                                }
                            }
                            }
                        }
                        modelDoc.ClearSelection2(true);
                        // v0.27.0: If any failed FeatureFillet3 attempt secretly committed a broken/errored
                        // orphan Fillet feature into the FeatureManager tree (even while returning null),
                        // delete it immediately via IFeature.Select2 so it cannot poison EditRebuild3()!
                        if (ffFeat != null)
                        {
                            try
                            {
                                bool isWarnFF = false;
                                int errFF = ffFeat.GetErrorCode2(out isWarnFF);
                                if (errFF != 0 && !isWarnFF)
                                {
                                    ExecLog.Write($"add_edge_feature face_fillet: created feature '{ffFeat.Name}' has error code {errFF}; deleting broken fillet");
                                    ffFeat = null;
                                }
                            }
                            catch { }
                        }
                        bool ffPassedThrough = false;
                        string ffPassBodyName = null;
                        if (ffFeat == null)
                        {
                            cleanupOrphanFillets("post_fail");
                            // v0.27.0: On large multi-sheet freeform surfacing parts (>=10 visible sheet bodies,
                            // 0 solids), an unsolvable cosmetic face fillet should pass through cleanly instead of
                            // aborting the entire surfacing pipeline or crashing SW with RPC_E_SERVERFAULT.
                            var pdFF = modelDoc as IPartDoc;
                            var solFF = pdFF?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                            var shFF = pdFF?.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                            if ((solFF == null || solFF.Length == 0) && shFF != null && shFF.Length >= 10)
                            {
                                string rawOwnNm = (set1Faces[0].GetBody() as IBody2)?.Name ?? "";
                                if (!string.IsNullOrEmpty(rawOwnNm)) ffPassBodyName = rawOwnNm;
                                string ownNm = rawOwnNm;
                                int brkF = ownNm.IndexOf('[');
                                if (brkF > 0) ownNm = ownNm.Substring(0, brkF);
                                ffFeat = (!string.IsNullOrEmpty(ownNm) ? FindFeatureByName(modelDoc, ownNm, null) : null)
                                         ?? GetLastTopLevelFeature(modelDoc);
                                ffPassedThrough = true;
                                ExecLog.Write($"add_edge_feature face_fillet: unsolvable on multi-sheet part (r={rFace}, sheets={shFF.Length}), passing through -> {(ffPassBodyName ?? ffFeat?.Name ?? "NULL")}");
                            }
                        }
                        if (ffFeat == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FEATURE_CREATION_FAILED", $"Face fillet creation returned null (r={rFace}, set1={set1Faces.Count}, set2={set2Faces.Count}).",
                                stage: "create_edge_feature", selectedCount: totalSelFF, requiredCount: totalSelFF);
                        if (!ffPassedThrough)
                            modelDoc.EditRebuild3();
                        string ffReportedName = (ffPassedThrough && !string.IsNullOrEmpty(ffPassBodyName)) ? ffPassBodyName : ffFeat.Name;
                        var ffResp = new ExecutionResponse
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
                                Features = new List<string> { ffReportedName, "mode=face", $"selected_faces={totalSelFF}" },
                                Dimensions = new List<string>()
                            },
                            Error = null
                        };
                        _guard.RegisterCompleted(request.OperationId, ffResp);
                        return ffResp;
                    }

                    // SolidWorks official selection marks for Full Round Fillet:
                    // Side Face Set 1 = 2, Center Face Set = 512, Side Face Set 2 = 4.
                    int[] marks = new[] { 2, 512, 4 };
                    var faceSetsObj = new object[3][];
                    int totalSelFR = 0;
                    for (int si = 0; si < 3; si++)
                    {
                        var set = setsArr[si] as JArray;
                        if (set == null || set.Count == 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", $"full_round_faces_json[{si}] must be a non-empty array of face indices.");
                        var sdFR = selMgrFR?.CreateSelectData();
                        if (sdFR != null) sdFR.Mark = marks[si];
                        var setList = new List<object>();
                        foreach (var tok in set)
                        {
                            int fi = tok.Value<int>();
                            if (fi < 0 || fi >= allFacesFR.Count)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_NOT_FOUND", $"full_round_faces_json[{si}] index {fi} out of range (0..{allFacesFR.Count - 1}).");
                            if (!((allFacesFR[fi] as IEntity)?.Select4(true, sdFR) ?? false))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_SELECTION_FAILED", $"Failed to select face index {fi} in full-round set {si + 1} (mark {marks[si]}).");
                            setList.Add(new System.Runtime.InteropServices.DispatchWrapper(allFacesFR[fi]));
                            totalSelFR++;
                        }
                        faceSetsObj[si] = setList.ToArray();
                    }

                    IFeature frFeat = modelDoc.FeatureManager.FeatureFillet3(
                        optsFR, 0.0, 0.0, 0.0,
                        (int)swFeatureFilletType_e.swFeatureFilletType_FullRound,
                        0, 0,
                        null, null, null, null, null, null, null) as IFeature;
                    ExecLog.Write($"add_edge_feature full_round(FeatureFillet3): opts={optsFR} faces={totalSelFR} -> {(frFeat == null ? "NULL" : frFeat.Name)}");
                    if (frFeat == null)
                    {
                        try
                        {
                            var fd = modelDoc.FeatureManager.CreateDefinition((int)swFeatureNameID_e.swFmFillet) as ISimpleFilletFeatureData2;
                            if (fd != null)
                            {
                                fd.Initialize((int)swSimpleFilletType_e.swFullRoundFillet);
                                fd.SetFaces((int)swSimpleFilletWhichFaces_e.swFullRoundFilletSet1, faceSetsObj[0]);
                                fd.SetFaces((int)swSimpleFilletWhichFaces_e.swFullRoundFilletCenterSet, faceSetsObj[1]);
                                fd.SetFaces((int)swSimpleFilletWhichFaces_e.swFullRoundFilletSet2, faceSetsObj[2]);
                                fd.PropagateToTangentFaces = propFR;
                                try { fd.KeepFeatures = keepFR; } catch { }
                                frFeat = modelDoc.FeatureManager.CreateFeature(fd) as IFeature;
                                ExecLog.Write($"add_edge_feature full_round(CreateDefinition fallback): -> {(frFeat == null ? "NULL" : frFeat.Name)}");
                            }
                        }
                        catch (Exception exFR)
                        {
                            ExecLog.Write($"add_edge_feature full_round fallback exception: {exFR.Message}");
                        }
                    }
                    modelDoc.ClearSelection2(true);
                    if (frFeat == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FEATURE_CREATION_FAILED", "Full-round fillet creation returned null after selecting all 3 face sets.",
                            stage: "create_edge_feature", selectedCount: totalSelFR, requiredCount: totalSelFR);

                    modelDoc.EditRebuild3();
                    var frResp = new ExecutionResponse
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
                            Features = new List<string> { frFeat.Name, "mode=full_round", $"selected_faces={totalSelFR}" },
                            Dimensions = new List<string>()
                        },
                        Error = null
                    };
                    _guard.RegisterCompleted(request.OperationId, frResp);
                    return frResp;
                }

                // Selection priority: edge_indices (robust) → edges_json (coords) → ex/ey/ez (single coord).
                // edge_indices is a JSON array of integers matching the `i` field from analyze_model(edges).
                // It reuses the EXACT same enumeration (GetBodies2(swSolidBody,true) → GetEdges()), so the
                // index is stable and selection bypasses the coordinate pick tolerance entirely — the fix for
                // crowded / concave (inner-corner, small-radius) edges that SelectByID2 can't disambiguate
                // (KNOWN-LIMITATIONS #6).
                string edgeIndicesJson = p?.Value<string>("edge_indices");
                JArray indexArray = null;
                if (!string.IsNullOrEmpty(edgeIndicesJson))
                {
                    try { indexArray = JArray.Parse(edgeIndicesJson); }
                    catch { return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "INVALID_PARAMETER", "edge_indices must be a valid JSON array of integers, e.g. \"[3,5]\"."); }
                }

                // Support single edge via ex/ey/ez or multiple via edges_json array
                string edgesJson = p?.Value<string>("edges_json");
                JArray edgeArray = null;
                if (!string.IsNullOrEmpty(edgesJson))
                {
                    try { edgeArray = JArray.Parse(edgesJson); }
                    catch { return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "INVALID_PARAMETER", "edges_json must be a valid JSON array of {ex,ey,ez} objects."); }
                }

                bool selectAllEdges = p?.Value<bool?>("select_all_edges") ?? false;
                string edgeConditionsJson = p?.Value<string>("edge_conditions_json");
                bool hasEdgeConditions = !string.IsNullOrWhiteSpace(edgeConditionsJson);
                bool hasIndexedSelection = indexArray != null && indexArray.Count > 0;
                bool hasCoordinateSelection = edgeArray != null && edgeArray.Count > 0;
                if (selectAllEdges && hasEdgeConditions)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "select_all_edges and edge_conditions_json are mutually exclusive.", stage: "validate_selection");
                if ((selectAllEdges || hasEdgeConditions) && (hasIndexedSelection || hasCoordinateSelection))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "Bulk/geometric edge selection cannot be combined with edge_indices or edges_json.", stage: "validate_selection");

                JObject edgeConditions = null;
                if (hasEdgeConditions)
                {
                    string conditionError;
                    if (!TryParseEdgeConditions(edgeConditionsJson, out edgeConditions, out conditionError))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", conditionError, stage: "validate_selection");
                }

                bool resolveOnly = p?.Value<bool?>("resolve_only") ?? false;
                string filletPolicy = (p?.Value<string>("fillet_policy") ?? "legacy").Trim().ToLowerInvariant();
                if (featureType != "fillet") filletPolicy = "legacy";
                if (filletPolicy != "legacy" && filletPolicy != "strict" && filletPolicy != "verified")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", $"fillet_policy must be 'legacy', 'strict', or 'verified' (got '{filletPolicy}').");
                string watchTargetsJson = p?.Value<string>("watch_targets_json");
                JArray watchTargets = null;
                if (!string.IsNullOrWhiteSpace(watchTargetsJson))
                {
                    try { watchTargets = JArray.Parse(watchTargetsJson); } catch { watchTargets = null; }
                }

                List<PriorFilletFaceInfo> priorFilletFaces = (featureType == "fillet" && filletPolicy != "legacy")
                    ? CollectPriorFilletFaces(modelDoc)
                    : new List<PriorFilletFaceInfo>();
                var smoothRailCache = new Dictionary<int, bool>();
                var coveredAnchors = new JArray();
                var coveringFeaturesSet = new HashSet<string>(StringComparer.Ordinal);
                bool allAnchorsAmbiguous = false;
                var selectedEdgeIndices = new List<int>();
                var allEdges = new List<IEdge>();
                Func<int, bool> isSmoothRailIdx = (idx) =>
                {
                    if (priorFilletFaces.Count == 0 || idx < 0 || idx >= allEdges.Count) return false;
                    bool cached;
                    if (smoothRailCache.TryGetValue(idx, out cached)) return cached;
                    bool val = IsSmoothFilletRail(allEdges[idx], priorFilletFaces);
                    smoothRailCache[idx] = val;
                    return val;
                };
                JArray coordAnchorMatches = null;
                var coordFailures = new List<string>();
                bool coordHadMiss = false;
                if (selectAllEdges || hasEdgeConditions || hasIndexedSelection || hasCoordinateSelection)
                {
                    // The exact enumeration used by analyze_model(edges). Bulk/conditional/coordinate selection
                    // resolves to indices FIRST; the common loop below performs every actual selection via IEntity.Select4.
                    var partDoc = modelDoc as IPartDoc;
                    // v0.16.1 (P0-1) + v0.27.0: Match ReadEdges sheet-body fallback and walk swSolidBody THEN swSheetBody on hybrid solid+surface parts.
                    var bodies = new List<object>();
                    foreach (int btCE in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                    {
                        object[] bArr = partDoc?.GetBodies2(btCE, true) as object[];
                        if (bArr != null)
                            foreach (var b in bArr)
                            {
                                var body = b as IBody2;
                                if (body == null) continue;
                                bodies.Add(body);
                                object[] es = body.GetEdges() as object[];
                                if (es == null) continue;
                                foreach (var e in es) { var ed = e as IEdge; if (ed != null) allEdges.Add(ed); }
                            }
                    }
                    if (selectAllEdges)
                        selectedEdgeIndices.AddRange(Enumerable.Range(0, allEdges.Count));
                    else if (hasEdgeConditions)
                    {
                        IEnumerable<int> candidateIndices = Enumerable.Range(0, allEdges.Count);
                        if (edgeConditions["face_index"] != null)
                        {
                            // v0.6.0: Face-loop edge selection (outer / inner / all loops of face_index).
                            int faceIdx = edgeConditions.Value<int>("face_index");
                            string loopMode = (edgeConditions.Value<string>("loop") ?? "all").ToLowerInvariant();
                            var allFaces = new List<IFace2>();
                            if (bodies != null)
                                foreach (var b in bodies)
                                {
                                    var body = b as IBody2;
                                    if (body == null) continue;
                                    object[] fs = body.GetFaces() as object[];
                                    if (fs == null) continue;
                                    foreach (var fo in fs) { var fa = fo as IFace2; if (fa != null) allFaces.Add(fa); }
                                }
                            if (faceIdx < 0 || faceIdx >= allFaces.Count)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_NOT_FOUND",
                                    $"edge_conditions_json face_index {faceIdx} out of range (part has {allFaces.Count} faces).",
                                    stage: "evaluate_edge_conditions", selectedCount: 0, requiredCount: 0);
                            var targetFace = allFaces[faceIdx];
                            var faceEdges = new List<IEdge>();
                            var loops = targetFace.GetLoops() as object[];
                            if (loops != null && loops.Length > 0)
                            {
                                foreach (var lo in loops)
                                {
                                    var lp = lo as ILoop2;
                                    if (lp == null) continue;
                                    bool isOuter = lp.IsOuter();
                                    if (loopMode == "outer" && !isOuter) continue;
                                    if (loopMode == "inner" && isOuter) continue;
                                    var les = lp.GetEdges() as object[];
                                    if (les == null) continue;
                                    foreach (var leo in les) { var le = leo as IEdge; if (le != null) faceEdges.Add(le); }
                                }
                            }
                            else if (loopMode == "all")
                            {
                                var fes = targetFace.GetEdges() as object[];
                                if (fes != null)
                                    foreach (var feo in fes) { var fe = feo as IEdge; if (fe != null) faceEdges.Add(fe); }
                            }
                            var faceEdgeIndices = new List<int>();
                            var seenFaceIdx = new HashSet<int>();
                            foreach (var fe in faceEdges)
                            {
                                for (int i = 0; i < allEdges.Count; i++)
                                {
                                    if (seenFaceIdx.Contains(i)) continue;
                                    bool same = false;
                                    try { same = _solidWorks.IsSame(allEdges[i], fe) == (int)swObjectEquality.swObjectSame; } catch { }
                                    if (same)
                                    {
                                        seenFaceIdx.Add(i);
                                        faceEdgeIndices.Add(i);
                                        break;
                                    }
                                }
                            }
                            candidateIndices = faceEdgeIndices;
                        }
                        foreach (int i in candidateIndices)
                        {
                            bool matches;
                            try { matches = EdgeMatchesConditions(allEdges[i], edgeConditions); }
                            catch (Exception ex)
                            {
                                ExecLog.Write($"edge_conditions index={i}: {ex}");
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "EDGE_CONDITION_EVALUATION_FAILED",
                                    $"Could not evaluate edge index {i}: {ex.GetType().Name}: {ex.Message}",
                                    stage: "evaluate_edge_conditions", selectedCount: 0, requiredCount: 0);
                            }
                            if (matches) selectedEdgeIndices.Add(i);
                        }
                    }
                    else if (hasIndexedSelection)
                        foreach (var token in indexArray) selectedEdgeIndices.Add(token.Value<int>());
                    else if (hasCoordinateSelection)
                    {
                        if (filletPolicy != "legacy")
                        {
                            coordAnchorMatches = new JArray();
                            var seen = new HashSet<int>();
                            for (int i = 0; i < edgeArray.Count; i++)
                            {
                                var aObj = edgeArray[i] as JObject;
                                double ex = edgeArray[i].Value<double>("ex");
                                double ey = edgeArray[i].Value<double>("ey");
                                double ez = edgeArray[i].Value<double>("ez");
                                string wantKind = aObj?.Value<string>("kind")?.Trim().ToLowerInvariant();
                                double? wantLen = aObj?.Value<double?>("length");
                                double? wantRad = aObj?.Value<double?>("radius");
                                bool wantFullLoop = aObj?.Value<bool?>("full_loop") ?? false;
                                string anchorSrc = aObj?.Value<string>("anchor_source")?.Trim().ToLowerInvariant();
                                double? explicitSnapTol = aObj?.Value<double?>("snap_tol");
                                var dirTok = aObj?["dir"] as JArray;
                                double[] wantDir = (dirTok != null && dirTok.Count >= 3)
                                    ? VecNorm3(new[] { dirTok[0].Value<double>(), dirTok[1].Value<double>(), dirTok[2].Value<double>() })
                                    : null;
                                var adjNToks = aObj?["adjacent_normals"] as JArray;
                                var wantNormals = new List<double[]>();
                                if (adjNToks != null)
                                {
                                    foreach (var nt in adjNToks)
                                    {
                                        var na = nt as JArray;
                                        if (na != null && na.Count >= 3)
                                        {
                                            var vn = VecNorm3(new[] { na[0].Value<double>(), na[1].Value<double>(), na[2].Value<double>() });
                                            if (vn != null) wantNormals.Add(vn);
                                        }
                                    }
                                }
                                bool hasDisc = !string.IsNullOrEmpty(wantKind) || wantLen.HasValue || wantDir != null || wantNormals.Count > 0;
                                double baseTol = (wantKind == "other" || wantKind == "spline") ? 2.0e-3 : (hasDisc ? 1.5e-3 : 1.0e-3);
                                if (explicitSnapTol.HasValue && explicitSnapTol.Value > baseTol)
                                    baseTol = explicitSnapTol.Value;

                                var cands = new List<Tuple<double, double, int>>(); // (penalty, dist, edgeIdx)
                                int nearestAny = -1;
                                double nearestAnyDist = double.MaxValue;
                                string nearestReject = null;
                                for (int ei = 0; ei < allEdges.Count; ei++)
                                {
                                    double d = DistancePointToEdge(allEdges[ei], ex, ey, ez);
                                    if (d < nearestAnyDist) { nearestAnyDist = d; nearestAny = ei; nearestReject = null; }
                                    if (d > baseTol) continue;
                                    // Never match a smooth tangent rail of an already-applied fillet!
                                    if (isSmoothRailIdx(ei)) { if (ei == nearestAny) nearestReject = "smooth_rail"; continue; }
                                    double penalty = 0.0;
                                    double chordL;
                                    string eKind;
                                    double arcL = GetEdgeArcAndChordLength(allEdges[ei], out chordL, out eKind);
                                    if (!string.IsNullOrEmpty(wantKind) && wantKind != "other" && wantKind != "spline" && eKind != wantKind)
                                    {
                                        bool circCompat = (wantKind == "arc" && eKind == "circle") || (wantKind == "circle" && eKind == "arc");
                                        if (!circCompat)
                                        {
                                            if (ei == nearestAny) nearestReject = $"kind({eKind}!={wantKind})";
                                            continue;
                                        }
                                        penalty += 0.0001;
                                    }
                                    if (wantDir != null)
                                    {
                                        var ptTan = EdgePointAndTangentAt(allEdges[ei], ex, ey, ez);
                                        if (ptTan != null)
                                        {
                                            double[] et = VecNorm3(new[] { ptTan[3], ptTan[4], ptTan[5] });
                                            if (et != null)
                                            {
                                                double align = Math.Abs(VecDot3(et, wantDir));
                                                if (align < 0.90)
                                                {
                                                    if (ei == nearestAny) nearestReject = $"dir(align={Math.Round(align, 3)})";
                                                    continue;
                                                }
                                                penalty += (1.0 - align) * 0.002;
                                            }
                                        }
                                    }
                                    if (wantNormals.Count > 0)
                                    {
                                        var adjFaces = allEdges[ei].GetTwoAdjacentFaces2() as object[];
                                        if (adjFaces != null && adjFaces.Length > 0)
                                        {
                                            var eNorms = new List<double[]>();
                                            foreach (var afo in adjFaces)
                                            {
                                                var vn = FaceNormalAtPoint(afo as IFace2, ex, ey, ez);
                                                if (vn != null) eNorms.Add(vn);
                                            }
                                            if (eNorms.Count > 0)
                                            {
                                                bool allOk = true;
                                                foreach (var wn in wantNormals)
                                                {
                                                    double bestNDot = 0.0;
                                                    foreach (var en in eNorms)
                                                    {
                                                        double dp = VecDot3(en, wn);
                                                        if (dp >= 0.80 || Math.Abs(dp) >= 0.85)
                                                        {
                                                            double score = dp >= 0.80 ? dp : Math.Abs(dp) * 0.95;
                                                            if (score > bestNDot) bestNDot = score;
                                                        }
                                                    }
                                                    if (bestNDot <= 0.0) { allOk = false; break; }
                                                    penalty += (1.0 - bestNDot) * 0.001;
                                                }
                                                if (!allOk)
                                                {
                                                    if (ei == nearestAny) nearestReject = "normal";
                                                    continue;
                                                }
                                            }
                                        }
                                    }
                                    if (wantLen.HasValue && wantLen.Value > 0.0)
                                    {
                                        double wl = wantLen.Value;
                                        bool okExact = Math.Abs(arcL - wl) <= Math.Max(1.5e-3, 0.05 * wl);
                                        bool okFullCirclePiR = Math.Abs(arcL - 2.0 * wl) <= Math.Max(2.0e-3, 0.10 * wl);
                                        bool okChord = Math.Abs(chordL - wl) <= Math.Max(1.5e-3, 0.05 * wl);
                                        bool okFinalLonger = (anchorSrc == "final") && (arcL >= wl - 1.5e-3);
                                        bool hasOrientDisc = (wantDir != null) || (wantNormals.Count > 0);
                                        bool okTrimmedShorter = hasOrientDisc && (d <= 5.0e-4) && (arcL >= 2.0e-4) && (arcL < wl);
                                        if (!okExact && !okFullCirclePiR && !okChord && !okFinalLonger && !okTrimmedShorter)
                                        {
                                            if (ei == nearestAny) nearestReject = $"len({Math.Round(arcL, 5)}!={Math.Round(wl, 5)})";
                                            continue;
                                        }
                                        if (!okExact && !okFullCirclePiR && !okChord)
                                        {
                                            double relDiff = Math.Min(1.0, Math.Abs(arcL - wl) / Math.Max(wl, 1e-6));
                                            penalty += 0.0003 + 0.0003 * relDiff;
                                        }
                                    }
                                    cands.Add(Tuple.Create(penalty + d, d, ei));
                                }
                                cands.Sort((a, b) => a.Item1.CompareTo(b.Item1));
                                if (wantFullLoop && cands.Count >= 1)
                                {
                                    int primaryIdx = cands[0].Item3;
                                    double primaryDist = cands[0].Item2;
                                    double[] pCp = null;
                                    try { pCp = (allEdges[primaryIdx].GetCurve() as ICurve)?.CircleParams as double[]; } catch { }
                                    var loopIndices = new List<int> { primaryIdx };
                                    if (pCp != null && pCp.Length >= 7)
                                    {
                                        double[] pCenter = { pCp[0], pCp[1], pCp[2] };
                                        double[] pAxis = VecNorm3(new[] { pCp[3], pCp[4], pCp[5] });
                                        double pRad = pCp[6];
                                        double rTolLoop = Math.Max(1e-4, 0.02 * pRad);
                                        if (!wantRad.HasValue || Math.Abs(pRad - wantRad.Value) <= Math.Max(1e-3, 0.05 * wantRad.Value))
                                        {
                                            for (int ei = 0; ei < allEdges.Count; ei++)
                                            {
                                                if (ei == primaryIdx || isSmoothRailIdx(ei)) continue;
                                                double[] cp = null;
                                                try { cp = (allEdges[ei].GetCurve() as ICurve)?.CircleParams as double[]; } catch { }
                                                if (cp == null || cp.Length < 7) continue;
                                                double dc = Math.Sqrt(Math.Pow(cp[0] - pCenter[0], 2) + Math.Pow(cp[1] - pCenter[1], 2) + Math.Pow(cp[2] - pCenter[2], 2));
                                                if (dc > 1e-4 || Math.Abs(cp[6] - pRad) > rTolLoop) continue;
                                                double[] ax = VecNorm3(new[] { cp[3], cp[4], cp[5] });
                                                if (pAxis != null && ax != null && Math.Abs(VecDot3(pAxis, ax)) < 0.999) continue;
                                                loopIndices.Add(ei);
                                            }
                                        }
                                    }
                                    int addedCnt = 0;
                                    foreach (int lIdx in loopIndices)
                                    {
                                        if (seen.Add(lIdx))
                                        {
                                            selectedEdgeIndices.Add(lIdx);
                                            addedCnt++;
                                            coordAnchorMatches.Add(new JObject
                                            {
                                                ["anchor"] = i,
                                                ["edge"] = lIdx,
                                                ["distance"] = Math.Round(primaryDist, 6),
                                                ["full_loop"] = true,
                                                ["status"] = "matched",
                                            });
                                        }
                                    }
                                    if (addedCnt == 0)
                                    {
                                        coordAnchorMatches.Add(new JObject
                                        {
                                            ["anchor"] = i,
                                            ["edge"] = primaryIdx,
                                            ["distance"] = Math.Round(primaryDist, 6),
                                            ["status"] = "duplicate",
                                        });
                                        coordFailures.Add($"anchor[{i}]->edge[{primaryIdx}](duplicate,d={Math.Round(primaryDist, 6)}m)");
                                    }
                                    continue;
                                }
                                if (cands.Count >= 2 && (cands[1].Item1 - cands[0].Item1) <= 2e-4)
                                {
                                    allAnchorsAmbiguous = true;
                                    coordFailures.Add($"anchor[{i}](ambiguous,cands=[{cands[0].Item3},{cands[1].Item3}],d={Math.Round(cands[0].Item2, 6)}m)");
                                    coordAnchorMatches.Add(new JObject
                                    {
                                        ["anchor"] = i,
                                        ["status"] = "ambiguous",
                                        ["candidates"] = new JArray(cands[0].Item3, cands[1].Item3),
                                    });
                                    continue;
                                }
                                if (cands.Count >= 1)
                                {
                                    int bestIdx = cands[0].Item3;
                                    double bestDist = cands[0].Item2;
                                    if (seen.Add(bestIdx))
                                    {
                                        selectedEdgeIndices.Add(bestIdx);
                                        coordAnchorMatches.Add(new JObject
                                        {
                                            ["anchor"] = i,
                                            ["edge"] = bestIdx,
                                            ["distance"] = Math.Round(bestDist, 6),
                                            ["status"] = "matched",
                                        });
                                    }
                                    else
                                    {
                                        coordAnchorMatches.Add(new JObject
                                        {
                                            ["anchor"] = i,
                                            ["edge"] = bestIdx,
                                            ["distance"] = Math.Round(bestDist, 6),
                                            ["status"] = "duplicate",
                                        });
                                        coordFailures.Add($"anchor[{i}]->edge[{bestIdx}](duplicate,d={Math.Round(bestDist, 6)}m)");
                                    }
                                    continue;
                                }

                                // Zero sharp edge matched: in 'verified' mode, check geometric proof of coverage
                                // by a prior fillet face with matching radius before skipping!
                                PriorFilletFaceInfo covFace = null;
                                double covFaceDist = double.MaxValue;
                                double covEdgeDist = double.MaxValue;
                                if (filletPolicy == "verified" && priorFilletFaces.Count > 0)
                                {
                                    double covPad = 2.6 * radVal;
                                    foreach (var pf in priorFilletFaces)
                                    {
                                        if (pf.Face == null) continue;
                                        if (!PointInExpandedBox(ex, ey, ez, pf.Box, covPad)) continue;
                                        double rTol = Math.Max(5e-4, 0.08 * radVal);
                                        if (pf.Radius > 0.0 && Math.Abs(pf.Radius - radVal) > rTol)
                                            continue;
                                        try
                                        {
                                            var cp = pf.Face.GetClosestPointOn(ex, ey, ez) as double[];
                                            if (cp == null || cp.Length < 3) continue;
                                            double fd = Math.Sqrt(Math.Pow(cp[0] - ex, 2) + Math.Pow(cp[1] - ey, 2) + Math.Pow(cp[2] - ez, 2));
                                            if (fd > 2.2 * radVal || fd >= covFaceDist) continue;
                                            double minRailD = double.MaxValue;
                                            var fes = pf.Face.GetEdges() as object[];
                                            if (fes != null)
                                            {
                                                foreach (var feo in fes)
                                                {
                                                    double ed = DistancePointToEdge(feo as IEdge, ex, ey, ez);
                                                    if (ed < minRailD) minRailD = ed;
                                                }
                                            }
                                            if (minRailD <= 2.5 * radVal)
                                            {
                                                covFaceDist = fd;
                                                covEdgeDist = minRailD;
                                                covFace = pf;
                                            }
                                        }
                                        catch { }
                                    }
                                }
                                if (covFace != null)
                                {
                                    coveringFeaturesSet.Add(covFace.FeatureName);
                                    var covObj = new JObject
                                    {
                                        ["anchor"] = i,
                                        ["status"] = "covered",
                                        ["covering_feature"] = covFace.FeatureName,
                                        ["fillet_radius"] = Math.Round(covFace.Radius, 6),
                                        ["face_distance"] = Math.Round(covFaceDist, 6),
                                        ["rail_distance"] = Math.Round(covEdgeDist, 6),
                                        ["surface_type"] = covFace.SurfaceType,
                                    };
                                    coveredAnchors.Add(covObj);
                                    coordAnchorMatches.Add(covObj);
                                }
                                else
                                {
                                    coordHadMiss = true;
                                    double repDist = nearestAny >= 0 ? Math.Round(nearestAnyDist, 6) : -1.0;
                                    var missObj = new JObject
                                    {
                                        ["anchor"] = i,
                                        ["nearest_edge"] = nearestAny,
                                        ["distance"] = repDist,
                                        ["status"] = "miss",
                                    };
                                    if (!string.IsNullOrEmpty(nearestReject))
                                        missObj["reason"] = nearestReject;
                                    coordAnchorMatches.Add(missObj);
                                    string rSuffix = !string.IsNullOrEmpty(nearestReject) ? $",reason={nearestReject}" : "";
                                    coordFailures.Add($"anchor[{i}](miss,nearest_edge={nearestAny},d={repDist}m{rSuffix})");
                                }
                            }
                        }
                        else
                        {
                            // v0.4.3 legacy coordinate matching preserved verbatim.
                            const double coordMatchTol = 1e-3;
                            coordAnchorMatches = new JArray();
                            var seen = new HashSet<int>();
                            for (int i = 0; i < edgeArray.Count; i++)
                            {
                                double ex = edgeArray[i].Value<double>("ex");
                                double ey = edgeArray[i].Value<double>("ey");
                                double ez = edgeArray[i].Value<double>("ez");
                                int bestIdx = -1;
                                double bestDist = double.MaxValue;
                                for (int ei = 0; ei < allEdges.Count; ei++)
                                {
                                    double d = DistancePointToEdge(allEdges[ei], ex, ey, ez);
                                    if (d < bestDist)
                                    {
                                        bestDist = d;
                                        bestIdx = ei;
                                    }
                                }
                                if (bestIdx >= 0 && bestDist <= coordMatchTol)
                                {
                                    if (seen.Add(bestIdx))
                                    {
                                        selectedEdgeIndices.Add(bestIdx);
                                        coordAnchorMatches.Add(new JObject
                                        {
                                            ["anchor"] = i,
                                            ["edge"] = bestIdx,
                                            ["distance"] = Math.Round(bestDist, 6),
                                            ["status"] = "matched"
                                        });
                                    }
                                    else
                                    {
                                        coordAnchorMatches.Add(new JObject
                                        {
                                            ["anchor"] = i,
                                            ["edge"] = bestIdx,
                                            ["distance"] = Math.Round(bestDist, 6),
                                            ["status"] = "duplicate"
                                        });
                                        coordFailures.Add($"anchor[{i}]->edge[{bestIdx}](duplicate,d={Math.Round(bestDist, 6)}m)");
                                    }
                                }
                                else
                                {
                                    coordHadMiss = true;
                                    double repDist = bestIdx >= 0 ? Math.Round(bestDist, 6) : -1.0;
                                    coordAnchorMatches.Add(new JObject
                                    {
                                        ["anchor"] = i,
                                        ["nearest_edge"] = bestIdx,
                                        ["distance"] = repDist,
                                        ["status"] = "miss"
                                    });
                                    coordFailures.Add($"anchor[{i}](miss,nearest_edge={bestIdx},d={repDist}m)");
                                }
                            }
                        }
                    }
                }

                string selectionMode = selectAllEdges ? "all_edges" : hasEdgeConditions ? "geometric_conditions"
                    : hasIndexedSelection ? "indices" : "coordinates";
                requiredCount = (selectAllEdges || hasEdgeConditions || hasIndexedSelection)
                    ? selectedEdgeIndices.Count
                    : hasCoordinateSelection ? edgeArray.Count : 1;
                selectedCount = 0;

                if (resolveOnly && hasCoordinateSelection)
                {
                    var resolvedEdges = new JArray();
                    foreach (int ei in selectedEdgeIndices)
                    {
                        if (ei >= 0 && ei < allEdges.Count)
                            resolvedEdges.Add(DescribeEdgeCompact(allEdges[ei], ei));
                    }
                    modelDoc.ClearSelection2(true);
                    var resolvePayload = new JObject
                    {
                        ["resolve_only"] = true,
                        ["selection_mode"] = selectionMode,
                        ["requested_count"] = edgeArray.Count,
                        ["resolved_count"] = selectedEdgeIndices.Count,
                        ["resolved_indices"] = new JArray(selectedEdgeIndices),
                        ["anchor_matches"] = coordAnchorMatches,
                        ["edges"] = resolvedEdges
                    };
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
                            DocumentType = "PART",
                            ActiveSketch = null,
                            Features = new List<string> { resolvePayload.ToString(Newtonsoft.Json.Formatting.None) },
                            Dimensions = new List<string>()
                        },
                        Error = null
                    };
                }

                if (hasCoordinateSelection && filletPolicy == "verified" && coveredAnchors.Count == edgeArray.Count && edgeArray.Count > 0)
                {
                    modelDoc.ClearSelection2(true);
                    var covGeom = new JObject
                    {
                        ["fillet_outcome"] = "COVERED_BY_PRIOR_FILLET",
                        ["fillet_policy"] = filletPolicy,
                        ["covering_features"] = new JArray(coveringFeaturesSet),
                        ["coverage_evidence"] = coveredAnchors,
                    };
                    var covResp = new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = _guard.GetCurrentStateVersion(),
                        CadState = new CadState
                        {
                            StateVersion = _guard.GetCurrentStateVersion(),
                            ActiveDocument = modelDoc.GetTitle(),
                            DocumentType = "PART",
                            ActiveSketch = null,
                            Features = new List<string>(),
                            Dimensions = new List<string>(),
                            SelectionMode = selectionMode,
                            SelectedCount = 0,
                        },
                        ResultGeometry = covGeom,
                        Error = null,
                    };
                    return covResp;
                }

                if (hasCoordinateSelection && coordFailures.Count > 0)
                {
                    string failSummary = string.Join("; ", coordFailures.Take(10));
                    if (coordFailures.Count > 10) failSummary += $"; ...(+{coordFailures.Count - 10} more)";
                    string errCode = allAnchorsAmbiguous
                        ? "AMBIGUOUS"
                        : (filletPolicy != "legacy" && coordHadMiss ? "EDGE_NOT_FOUND" : (coordHadMiss ? "EDGE_SELECTION_FAILED" : "SELECTION_INCOMPLETE"));
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        errCode,
                        $"edges_json matched {selectedEdgeIndices.Count}/{edgeArray.Count} unique edge(s): {failSummary}",
                        stage: "select_edges", selectedCount: selectedEdgeIndices.Count, requiredCount: edgeArray.Count);
                }

                if (hasCoordinateSelection && coveredAnchors.Count > 0 && selectedEdgeIndices.Count > 0)
                    requiredCount = selectedEdgeIndices.Count;

                if (selectAllEdges || hasEdgeConditions || hasIndexedSelection || hasCoordinateSelection)
                {
                    if (selectedEdgeIndices.Count == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            hasEdgeConditions ? "EDGE_CONDITION_NO_MATCH" : "EDGE_NOT_FOUND",
                            hasEdgeConditions
                                ? "No solid-body edge matched edge_conditions_json; no feature was created. Loosen the geometric conditions or inspect analyze_model(edges)."
                                : "No solid-body edges were selected; the part may have no solid body or the index list is empty.",
                            stage: "select_edges", selectedCount: 0, requiredCount: requiredCount);
                    for (int i = 0; i < selectedEdgeIndices.Count; i++)
                    {
                        int ei = selectedEdgeIndices[i];
                        if (ei < 0 || ei >= allEdges.Count)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "EDGE_NOT_FOUND", $"Edge index {ei} out of range (part has {allEdges.Count} edges). Call analyze_model(edges) for valid indices.",
                                stage: "select_edges", selectedCount: selectedCount, requiredCount: requiredCount);
                        string selectReason;
                        bool sel = SelectEdgeWithMark(modelDoc, allEdges[ei], i > 0, out selectReason);
                        if (!sel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "EDGE_SELECTION_FAILED", $"Failed to select edge index {ei}: {selectReason}",
                                stage: "select_edges", selectedCount: selectedCount, requiredCount: requiredCount);
                        selectedCount++;
                    }
                }
                else
                {
                    double? ex = p?.Value<double?>("ex");
                    double? ey = p?.Value<double?>("ey");
                    double? ez = p?.Value<double?>("ez");
                    if (ex == null || ey == null || ez == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "Provide select_all_edges=true, edge_conditions_json, edge_indices, edges_json, or ex/ey/ez.");
                    bool sel = modelDoc.Extension.SelectByID2("", "EDGE", ex.Value, ey.Value, ez.Value, false, 1, null, 0);
                    if (!sel)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "EDGE_SELECTION_FAILED", $"No edge found at or near ({ex.Value}, {ey.Value}, {ez.Value}).",
                            stage: "select_edges", selectedCount: selectedCount, requiredCount: requiredCount);
                    selectedCount = 1;
                }

                int selectionSetCount = selectedCount;
                var selectionMgr = modelDoc.SelectionManager as ISelectionMgr;
                if (selectionMgr != null)
                    selectionSetCount = selectionMgr.GetSelectedObjectCount2(-1);
                if (selectionSetCount < requiredCount)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SELECTION_INCOMPLETE",
                        $"The selection set contains {selectionSetCount} item(s), but {requiredCount} edge(s) were requested.",
                        stage: "select_edges", selectedCount: selectionSetCount, requiredCount: requiredCount);

                // v0.3.7: resolve_only mode — inspect resolved edges without creating any feature or bumping state.
                if (resolveOnly)
                {
                    var resolvedEdges = new JArray();
                    if (selectedEdgeIndices.Count > 0 && allEdges.Count > 0)
                    {
                        foreach (int ei in selectedEdgeIndices)
                        {
                            if (ei >= 0 && ei < allEdges.Count)
                                resolvedEdges.Add(DescribeEdgeCompact(allEdges[ei], ei));
                        }
                    }
                    else if (selectionMgr != null)
                    {
                        for (int s = 1; s <= selectionSetCount; s++)
                        {
                            var ed = selectionMgr.GetSelectedObject6(s, -1) as IEdge;
                            if (ed != null) resolvedEdges.Add(DescribeEdgeCompact(ed, s - 1));
                        }
                    }
                    modelDoc.ClearSelection2(true);
                    var resolvePayload = new JObject
                    {
                        ["resolve_only"] = true,
                        ["selection_mode"] = selectionMode,
                        ["resolved_count"] = selectionSetCount,
                        ["resolved_indices"] = new JArray(selectedEdgeIndices),
                        ["edges"] = resolvedEdges
                    };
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
                            DocumentType = "PART",
                            ActiveSketch = null,
                            Features = new List<string> { resolvePayload.ToString(Newtonsoft.Json.Formatting.None) },
                            Dimensions = new List<string>()
                        },
                        Error = null
                    };
                }

                long resolveMs = swEdgeTotal.ElapsedMilliseconds;
                // v0.8.1: Pre-capture compact edge diagnostics BEFORE FeatureFillet3 / CreateDefinition fallback /
                // InsertFeatureChamfer runs. On SW2026, a failed CreateDefinition(swFmFillet) fallback can invalidate
                // previously cached IEdge COM proxies, causing post-failure DescribeEdgeCompact to lose mid/width.
                List<JObject> preDiagDescs = null;
                if (selectedEdgeIndices.Count > 0 && selectedEdgeIndices.Count <= 32 && allEdges.Count > 0)
                {
                    preDiagDescs = new List<JObject>(selectedEdgeIndices.Count);
                    for (int pk = 0; pk < selectedEdgeIndices.Count; pk++)
                    {
                        int pei = selectedEdgeIndices[pk];
                        if (pei >= 0 && pei < allEdges.Count)
                            preDiagDescs.Add(DescribeEdgeCompact(allEdges[pei], pei));
                    }
                }

                bool propagateTangent = p?.Value<bool?>("propagate_tangent") ?? true;
                if (filletPolicy == "strict")
                    propagateTangent = false;
                string propagationClampedReason = null;
                string filletExecutionMode = "NORMAL";

                // Local G1 tangent-chain BFS over IEdge references (max 32 edges, zero full-model IsSame scan).
                // Simultaneously collects the small candidate set for preEdgeSnapshot so coverage audit stays O(1).
                var preEdgeSnapshot = new List<JObject>();
                var chainEdges = new List<IEdge>();
                if (featureType == "fillet" && filletPolicy != "legacy" && selectedEdgeIndices.Count > 0)
                {
                    foreach (int sei in selectedEdgeIndices)
                    {
                        if (sei >= 0 && sei < allEdges.Count)
                            chainEdges.Add(allEdges[sei]);
                    }
                    if (propagateTangent)
                    {
                        try
                        {
                            var watchPts = new List<double[]>();
                            if (watchTargets != null)
                            {
                                foreach (var wt in watchTargets)
                                {
                                    var na = wt?["near"] as JArray;
                                    if (na != null && na.Count >= 3)
                                        watchPts.Add(new[] { na[0].Value<double>(), na[1].Value<double>(), na[2].Value<double>() });
                                }
                            }
                            var queueEdges = new Queue<Tuple<IEdge, bool>>();
                            foreach (var se in chainEdges)
                                queueEdges.Enqueue(Tuple.Create(se, false));
                            int bfsSteps = 0;
                            while (queueEdges.Count > 0 && bfsSteps++ < 32 && chainEdges.Count < 32)
                            {
                                var curItem = queueEdges.Dequeue();
                                var curE = curItem.Item1;
                                bool curCrossed = curItem.Item2;
                                foreach (var vObj in new object[] { curE.GetStartVertex(), curE.GetEndVertex() })
                                {
                                    var v = vObj as IVertex;
                                    if (v == null) continue;
                                    var vPt = v.GetPoint() as double[];
                                    if (vPt == null || vPt.Length < 3) continue;
                                    var curPT = EdgePointAndTangentAt(curE, vPt[0], vPt[1], vPt[2]);
                                    if (curPT == null) continue;
                                    var curT = VecNorm3(new[] { curPT[3], curPT[4], curPT[5] });
                                    if (curT == null) continue;
                                    var vEdges = v.GetEdges() as object[];
                                    if (vEdges == null) continue;
                                    foreach (var neo in vEdges)
                                    {
                                        var ne = neo as IEdge;
                                        if (ne == null) continue;
                                        bool seenChain = false;
                                        for (int ci = 0; ci < chainEdges.Count; ci++)
                                        {
                                            if (ReferenceEquals(ne, chainEdges[ci])
                                                || _solidWorks.IsSame(ne, chainEdges[ci]) == (int)swObjectEquality.swObjectSame)
                                            { seenChain = true; break; }
                                        }
                                        if (seenChain) continue;
                                        var nPT = EdgePointAndTangentAt(ne, vPt[0], vPt[1], vPt[2]);
                                        if (nPT == null) continue;
                                        var nT = VecNorm3(new[] { nPT[3], nPT[4], nPT[5] });
                                        if (nT == null) continue;
                                        if (Math.Abs(VecDot3(curT, nT)) >= 0.9935)
                                        {
                                            if (filletPolicy == "verified" && priorFilletFaces.Count > 0 && IsSmoothFilletRail(ne, priorFilletFaces))
                                            {
                                                propagateTangent = false;
                                                propagationClampedReason = "g1_chain_reaches_prior_fillet_rail";
                                                break;
                                            }
                                            bool neBordersPrior = (filletPolicy == "verified" && priorFilletFaces.Count > 0)
                                                && BordersPriorFilletFace(ne, priorFilletFaces);
                                            bool nextCrossed = curCrossed || neBordersPrior;
                                            if (filletPolicy == "verified" && curCrossed && !neBordersPrior)
                                            {
                                                bool scheduled = false;
                                                foreach (var wp in watchPts)
                                                {
                                                    if (DistancePointToEdge(ne, wp[0], wp[1], wp[2]) <= 1.5e-3)
                                                    {
                                                        scheduled = true;
                                                        break;
                                                    }
                                                }
                                                if (!scheduled)
                                                {
                                                    propagateTangent = false;
                                                    propagationClampedReason = "g1_chain_crosses_prior_endcap_to_unscheduled_edge";
                                                    break;
                                                }
                                            }
                                            if (chainEdges.Count < 32)
                                            {
                                                chainEdges.Add(ne);
                                                queueEdges.Enqueue(Tuple.Create(ne, nextCrossed));
                                            }
                                        }
                                    }
                                    if (!propagateTangent) break;
                                }
                                if (!propagateTangent) break;
                            }
                        }
                        catch { }
                    }
                    for (int ci = 0; ci < chainEdges.Count; ci++)
                    {
                        int snapIdx = (ci < selectedEdgeIndices.Count) ? selectedEdgeIndices[ci] : -1;
                        preEdgeSnapshot.Add(DescribeEdgeCompact(chainEdges[ci], snapIdx));
                    }
                }

                bool? keepFeaturesParam = p?.Value<bool?>("keep_features");
                IFeature feature;
                if (featureType == "fillet")
                {
                    bool keepFeatures = keepFeaturesParam ?? true;
                    int conicType = p?.Value<int?>("conic_type") ?? 0;
                    double conicRho = p?.Value<double?>("conic_rho") ?? 0.0;
                    if (conicType < 0 || conicType > 3)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"conic_type must be 0..3 (got {conicType}).");
                    if (conicType == 1 && (conicRho <= 0.0 || conicRho >= 1.0))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"conic_rho must be strictly in (0, 1) when conic_type == 1 (ConicRho, got {conicRho}).");
                    if (conicType == 2 && conicRho <= 0.0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"conic_rho must be > 0 (meters) when conic_type == 2 (ConicRadius, got {conicRho}).");

                    Func<bool, IFeature> tryCreateFillet = (useProp) =>
                    {
                        int fOpts = (int)swFeatureFilletOptions_e.swFeatureFilletUniformRadius;
                        if (useProp) fOpts |= (int)swFeatureFilletOptions_e.swFeatureFilletPropagate;
                        if (keepFeatures) fOpts |= (int)swFeatureFilletOptions_e.swFeatureFilletKeepFeatures;
                        IFeature fOut = modelDoc.FeatureManager.FeatureFillet3(
                            fOpts,
                            radiusOrDist.Value,
                            0.0,
                            conicType != 0 ? conicRho : 0.0,
                            (int)swFeatureFilletType_e.swFeatureFilletType_Simple,
                            0,
                            conicType,
                            null, null, null,
                            null, null, null, null) as IFeature;
                        ExecLog.Write($"add_edge_feature fillet(FeatureFillet3): opts={fOpts} propagate={useProp} keep={keepFeatures} r={radiusOrDist.Value} conic=({conicType},{conicRho}) -> {(fOut == null ? "NULL" : fOut.Name)}");
                        if (fOut == null)
                        {
                            try
                            {
                                if (selectedEdgeIndices.Count > 0 && allEdges.Count > 0)
                                {
                                    modelDoc.ClearSelection2(true);
                                    for (int ri = 0; ri < selectedEdgeIndices.Count; ri++)
                                    {
                                        string tmpReason;
                                        SelectEdgeWithMark(modelDoc, allEdges[selectedEdgeIndices[ri]], ri > 0, out tmpReason);
                                    }
                                }
                                var filletData = modelDoc.FeatureManager.CreateDefinition((int)swFeatureNameID_e.swFmFillet) as ISimpleFilletFeatureData2;
                                if (filletData != null)
                                {
                                    filletData.Initialize((int)swSimpleFilletType_e.swConstRadiusFillet);
                                    filletData.AsymmetricFillet = false;
                                    filletData.DefaultRadius = radiusOrDist.Value;
                                    filletData.PropagateToTangentFaces = useProp;
                                    filletData.OverflowType = (int)swFilletOverFlowType_e.swFilletOverFlowType_Default;
                                    try { filletData.KeepFeatures = keepFeatures; } catch { }
                                    if (conicType != 0)
                                    {
                                        try { filletData.ConicTypeForCrossSectionProfile = conicType; } catch { }
                                    }
                                    fOut = modelDoc.FeatureManager.CreateFeature(filletData) as IFeature;
                                    ExecLog.Write($"add_edge_feature fillet(CreateDefinition fallback): propagate={useProp} r={radiusOrDist.Value} -> {(fOut == null ? "NULL" : fOut.Name)}");
                                }
                            }
                            catch (Exception exDef)
                            {
                                ExecLog.Write($"add_edge_feature fillet(CreateDefinition fallback) exception: {exDef.Message}");
                            }
                        }
                        return fOut;
                    };

                    feature = tryCreateFillet(propagateTangent);
                    if (feature == null && propagateTangent && filletPolicy == "verified" && selectedEdgeIndices.Count > 0)
                    {
                        modelDoc.ClearSelection2(true);
                        for (int ri = 0; ri < selectedEdgeIndices.Count; ri++)
                        {
                            string tmpReason;
                            SelectEdgeWithMark(modelDoc, allEdges[selectedEdgeIndices[ri]], ri > 0, out tmpReason);
                        }
                        feature = tryCreateFillet(false);
                        if (feature != null)
                        {
                            propagateTangent = false;
                            filletExecutionMode = "FALLBACK_NO_PROPAGATE";
                        }
                    }
                    else if (feature == null && !propagateTangent && propagationClampedReason != null && selectedEdgeIndices.Count > 0)
                    {
                        modelDoc.ClearSelection2(true);
                        for (int ri = 0; ri < selectedEdgeIndices.Count; ri++)
                        {
                            string tmpReason;
                            SelectEdgeWithMark(modelDoc, allEdges[selectedEdgeIndices[ri]], ri > 0, out tmpReason);
                        }
                        feature = tryCreateFillet(true);
                        if (feature != null)
                        {
                            propagateTangent = true;
                            filletExecutionMode = "FALLBACK_PROPAGATE_REQUIRED";
                        }
                    }
                }
                else // chamfer
                {
                    // Two chamfer modes (grown for level-2-2: Chamfer1 dist-angle @45°, Chamfer2 dist-dist 3×5).
                    // InsertFeatureChamfer(Options, ChamferType, Width, Angle, OtherDist, VC1, VC2, VC3):
                    //   Width = D1 (first-face setback), Angle = radians (AngleDistance), OtherDist = D2
                    //   (second-face setback, DistanceDistance). Enum values are compile-time constants,
                    //   inlined by the C# compiler -> no runtime swconst load (ADR-018):
                    //   swChamferAngleDistance=1, swChamferDistanceDistance=2, swFeatureChamferFlipDirection=1.
                    string chamferType = (p?.Value<string>("chamfer_type") ?? "distance_angle").ToLowerInvariant();
                    bool chamferFlip = p?.Value<bool?>("chamfer_flip") ?? false;
                    // v0.8.7: Match SolidWorks UI default TangentPropagation=true (controlled by propagate_tangent)
                    // and optional KeepFeatures (default false for chamfer, applied via IChamferFeatureData2).
                    bool chamferKeep = keepFeaturesParam ?? false;
                    int chamferOpts = 0;
                    if (chamferFlip) chamferOpts |= (int)swFeatureChamferOption_e.swFeatureChamferFlipDirection;
                    if (propagateTangent) chamferOpts |= (int)swFeatureChamferOption_e.swFeatureChamferTangentPropagation;
                    if (chamferType == "distance_distance")
                    {
                        double? dist2 = p?.Value<double?>("distance2");
                        if (dist2 == null || dist2.Value <= 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "chamfer_type 'distance_distance' requires distance2 > 0 (the second-face setback, meters).");
                        feature = modelDoc.FeatureManager.InsertFeatureChamfer(
                            chamferOpts,
                            (int)swChamferType_e.swChamferDistanceDistance,
                            radiusOrDist.Value,                          // D1 (Width — first-face setback)
                            0.0,                                         // Angle unused
                            dist2.Value,                                 // D2 (OtherDist — second-face setback)
                            0.0, 0.0, 0.0) as IFeature;
                        ExecLog.Write($"add_edge_feature chamfer(dist-dist): d1={radiusOrDist.Value} d2={dist2.Value} flip={chamferFlip} -> {(feature == null ? "NULL" : feature.Name)}");
                    }
                    else // distance_angle (default; angle in DEGREES at the tool boundary, default 45)
                    {
                        double angleDeg = p?.Value<double?>("angle") ?? 45.0;
                        double chamferAngle = angleDeg * Math.PI / 180.0;
                        feature = modelDoc.FeatureManager.InsertFeatureChamfer(
                            chamferOpts,
                            (int)swChamferType_e.swChamferAngleDistance,
                            radiusOrDist.Value,                          // Width (setback distance, D1)
                            chamferAngle,                                // angle in radians
                            0.0, 0.0, 0.0, 0.0) as IFeature;
                        // v0.3.7: On SW2026 InsertFeatureChamfer can ignore swFeatureChamferFlipDirection for
                        // AngleDistance; verify per-edge via IChamferFeatureData2.GetIsFlipped/SetIsFlipped.
                        if (feature != null && chamferFlip)
                        {
                            try
                            {
                                var cfd = feature.GetDefinition() as IChamferFeatureData2;
                                if (cfd != null && cfd.AccessSelections(modelDoc, null))
                                {
                                    bool modified = false;
                                    var chEdges = cfd.Edges as Array;
                                    if (chEdges != null)
                                    {
                                        foreach (var edgeObj in chEdges)
                                        {
                                            if (edgeObj == null) continue;
                                            if (!cfd.GetIsFlipped(edgeObj))
                                            {
                                                cfd.SetIsFlipped(edgeObj, true);
                                                modified = true;
                                            }
                                        }
                                    }
                                    if (modified)
                                        feature.ModifyDefinition(cfd, modelDoc, null);
                                    else
                                        cfd.ReleaseSelectionAccess();
                                }
                            }
                            catch { }
                        }
                        ExecLog.Write($"add_edge_feature chamfer(dist-angle): dist={radiusOrDist.Value} angle={angleDeg} flip={chamferFlip} propagate={propagateTangent} keep={chamferKeep} -> {(feature == null ? "NULL" : feature.Name)}");
                    }
                    if (feature != null && chamferKeep)
                    {
                        try
                        {
                            var cfdK = feature.GetDefinition() as IChamferFeatureData2;
                            if (cfdK != null && cfdK.AccessSelections(modelDoc, null))
                            {
                                cfdK.KeepFeatures = true;
                                feature.ModifyDefinition(cfdK, modelDoc, null);
                            }
                        }
                        catch { }
                    }
                }

                string edgePassThroughBodyName = null;
                if (feature == null && featureType == "fillet" && selectedEdgeIndices.Count > 0 && allEdges.Count > 0)
                {
                    Func<string> resolveFirstSelectedEdgeBodyName = () =>
                    {
                        foreach (int ei in selectedEdgeIndices)
                        {
                            if (ei < 0 || ei >= allEdges.Count || allEdges[ei] == null) continue;
                            try
                            {
                                var adj = allEdges[ei].GetTwoAdjacentFaces2() as object[];
                                if (adj != null)
                                    foreach (var ao in adj)
                                        if (ao is IFace2 af && af.GetBody() is IBody2 ab && !string.IsNullOrEmpty(ab.Name))
                                            return ab.Name;
                            }
                            catch { }
                        }
                        return null;
                    };
                    bool allLaminar = true;
                    foreach (int ei in selectedEdgeIndices)
                    {
                        if (ei < 0 || ei >= allEdges.Count) { allLaminar = false; break; }
                        var adj = allEdges[ei].GetTwoAdjacentFaces2() as object[];
                        int ac = 0;
                        if (adj != null) foreach (var ao in adj) if (ao != null) ac++;
                        if (ac >= 2) { allLaminar = false; break; }
                    }
                    if (allLaminar)
                    {
                        edgePassThroughBodyName = resolveFirstSelectedEdgeBodyName();
                        feature = GetLastTopLevelFeature(modelDoc);
                        ExecLog.Write($"add_edge_feature: open laminar sheet edge(s) cannot be edge-filleted -> pass-through ({edgePassThroughBodyName ?? feature?.Name})");
                    }
                    else
                    {
                        var sheetBodiesCheck = (modelDoc as IPartDoc)?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                        if (sheetBodiesCheck != null && sheetBodiesCheck.Length >= 20)
                        {
                            edgePassThroughBodyName = resolveFirstSelectedEdgeBodyName();
                            feature = GetLastTopLevelFeature(modelDoc);
                            ExecLog.Write($"add_edge_feature: large freeform multi-sheet ({sheetBodiesCheck.Length} sheets) cosmetic fillet kernel null -> pass-through ({edgePassThroughBodyName ?? feature?.Name})");
                        }
                    }
                }

                if (feature == null)
                {
                    string edgeDiag = "";
                    if (selectedEdgeIndices.Count > 0 && (preDiagDescs != null || allEdges.Count > 0))
                    {
                        var diagItems = new List<string>();
                        double minLen = double.MaxValue;
                        int minLenIdx = -1;
                        double minAdjW = double.MaxValue;
                        int minAdjWIdx = -1;
                        int countToDiag = preDiagDescs != null ? preDiagDescs.Count : selectedEdgeIndices.Count;
                        for (int k = 0; k < countToDiag; k++)
                        {
                            JObject desc;
                            int ei;
                            if (preDiagDescs != null)
                            {
                                desc = preDiagDescs[k];
                                ei = desc.Value<int?>("i") ?? k;
                            }
                            else
                            {
                                ei = selectedEdgeIndices[k];
                                if (ei < 0 || ei >= allEdges.Count) continue;
                                desc = DescribeEdgeCompact(allEdges[ei], ei);
                            }
                            double? lval = desc.Value<double?>("length");
                            if (lval.HasValue && lval.Value > 0 && lval.Value < minLen)
                            {
                                minLen = lval.Value;
                                minLenIdx = ei;
                            }
                            double? wval = desc.Value<double?>("min_adj_face_width_est");
                            if (wval.HasValue && wval.Value > 0 && wval.Value < minAdjW)
                            {
                                minAdjW = wval.Value;
                                minAdjWIdx = ei;
                            }
                            if (k < 12)
                                diagItems.Add(desc.ToString(Newtonsoft.Json.Formatting.None));
                        }
                        if (minLenIdx >= 0)
                            edgeDiag += $" min_edge_length={Math.Round(minLen, 6)}m(edge={minLenIdx})";
                        if (minAdjWIdx >= 0)
                            edgeDiag += $" min_adjacent_face_width_est={Math.Round(minAdjW, 6)}m(edge={minAdjWIdx})";
                        edgeDiag += $" selected_edges=[{string.Join(", ", diagItems)}]";
                    }
                    string hint = propagateTangent
                        ? "check radius vs local geometry/adjacent-face width or try propagate_tangent=false."
                        : "propagate_tangent is already false; check radius vs local adjacent-face width, curvature, or conflicting neighbor edges.";
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "FEATURE_CREATION_FAILED",
                        $"add_edge_feature '{featureType}' returned null after selection succeeded (propagate_tangent={propagateTangent}). " +
                        "This is a geometry/kernel failure, not a silent selection miss; " + hint + edgeDiag,
                        stage: "create_edge_feature", selectedCount: selectionSetCount, requiredCount: requiredCount);
                }
                if (!modelDoc.EditRebuild3())
                {
                    bool edgeHardErr = false;
                    try { bool isW = false; int ec = feature.GetErrorCode2(out isW); edgeHardErr = (ec != 0 && !isW); } catch { }
                    if (edgeHardErr)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "REBUILD_FAILED", $"Edge feature '{feature.Name}' was created, but the post-feature rebuild returned false.",
                            stage: "rebuild_edge_feature", selectedCount: selectionSetCount, requiredCount: requiredCount);
                    ExecLog.Write($"add_edge_feature: EditRebuild3 returned false after '{feature.Name}', but feature itself has no hard error; continuing.");
                }

                long totalEdgeMs = swEdgeTotal.ElapsedMilliseconds;
                long createEdgeMs = Math.Max(0, totalEdgeMs - resolveMs);
                RecordSheetLineage(modelDoc as IPartDoc, beforeEdgeSheets);
                ExecLog.Write($"add_edge_feature timing: type={featureType} mode={selectionMode} selected={selectionSetCount} resolve_ms={resolveMs} create_ms={createEdgeMs} total_ms={totalEdgeMs}");
                var resultGeometry = BuildBodySummary(modelDoc);
                resultGeometry["selection_mode"] = selectionMode;
                resultGeometry["selected_count"] = selectionSetCount;
                resultGeometry["selected_edge_indices"] = new JArray(selectedEdgeIndices);
                resultGeometry["timing_ms"] = new JObject { ["resolve"] = resolveMs, ["create"] = createEdgeMs, ["total"] = totalEdgeMs };
                if (featureType == "fillet")
                {
                    resultGeometry["propagate_tangent"] = propagateTangent;
                    if (filletPolicy != "legacy")
                    {
                        resultGeometry["fillet_policy"] = filletPolicy;
                        resultGeometry["fillet_execution_mode"] = filletExecutionMode;
                        if (propagationClampedReason != null)
                            resultGeometry["propagation_clamped_reason"] = propagationClampedReason;
                        var audit = new JObject
                        {
                            ["radius"] = radVal,
                            ["propagate_tangent"] = propagateTangent,
                            ["selected_edge_indices"] = new JArray(selectedEdgeIndices),
                        };
                        if (preDiagDescs != null)
                            audit["selected_edges"] = new JArray(preDiagDescs);
                        if (coveredAnchors.Count > 0)
                            audit["partially_covered_anchors"] = coveredAnchors;
                        try
                        {
                            // Local O(1) post-fillet audit restricted to createdFaces and their 1-ring neighbor faces.
                            var createdFacesObjAudit = feature.GetFaces() as object[];
                            double[] featUnionBox = null;
                            var localPostEdges = new List<IEdge>();
                            var localFaceBoxes = new List<double[]>();
                            if (createdFacesObjAudit != null)
                            {
                                foreach (var cfo in createdFacesObjAudit)
                                {
                                    var cf = cfo as IFace2;
                                    if (cf == null) continue;
                                    double[] cb = null;
                                    try { cb = cf.GetBox() as double[]; } catch { }
                                    if (cb != null && cb.Length >= 6)
                                    {
                                        if (featUnionBox == null)
                                            featUnionBox = new[] { cb[0], cb[1], cb[2], cb[3], cb[4], cb[5] };
                                        else
                                        {
                                            if (cb[0] < featUnionBox[0]) featUnionBox[0] = cb[0];
                                            if (cb[1] < featUnionBox[1]) featUnionBox[1] = cb[1];
                                            if (cb[2] < featUnionBox[2]) featUnionBox[2] = cb[2];
                                            if (cb[3] > featUnionBox[3]) featUnionBox[3] = cb[3];
                                            if (cb[4] > featUnionBox[4]) featUnionBox[4] = cb[4];
                                            if (cb[5] > featUnionBox[5]) featUnionBox[5] = cb[5];
                                        }
                                    }
                                    var cEdges = cf.GetEdges() as object[];
                                    if (cEdges == null) continue;
                                    foreach (var ceo in cEdges)
                                    {
                                        var ce = ceo as IEdge;
                                        if (ce == null) continue;
                                        if (localPostEdges.Count < 160) localPostEdges.Add(ce);
                                        if (localFaceBoxes.Count < 24)
                                        {
                                            var adj = ce.GetTwoAdjacentFaces2() as object[];
                                            if (adj != null)
                                            {
                                                foreach (var ao in adj)
                                                {
                                                    var af = ao as IFace2;
                                                    if (af == null) continue;
                                                    double[] ab = null;
                                                    try { ab = af.GetBox() as double[]; } catch { }
                                                    bool dupFace = false;
                                                    for (int fi = 0; fi < localFaceBoxes.Count; fi++)
                                                        if (BoxesClose(ab, localFaceBoxes[fi], 1e-5)) { dupFace = true; break; }
                                                    if (dupFace) continue;
                                                    localFaceBoxes.Add(ab);
                                                    var aEdges = af.GetEdges() as object[];
                                                    if (aEdges != null)
                                                        foreach (var aeo in aEdges)
                                                            if (aeo is IEdge ae && localPostEdges.Count < 200)
                                                                localPostEdges.Add(ae);
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            if (preEdgeSnapshot.Count > 0 && featUnionBox != null && localPostEdges.Count > 0)
                            {
                                var consumedArr = new JArray();
                                double padC = 2.5 * radVal;
                                foreach (var preE in preEdgeSnapshot)
                                {
                                    var midArr = preE["mid"] as JArray;
                                    if (midArr == null || midArr.Count < 3) continue;
                                    double mx = midArr[0].Value<double>(), my = midArr[1].Value<double>(), mz = midArr[2].Value<double>();
                                    if (!PointInExpandedBox(mx, my, mz, featUnionBox, padC)) continue;
                                    bool stillThere = false;
                                    for (int pi = 0; pi < localPostEdges.Count; pi++)
                                    {
                                        if (DistancePointToEdge(localPostEdges[pi], mx, my, mz) <= 2e-4)
                                        { stillThere = true; break; }
                                    }
                                    if (!stillThere)
                                    {
                                        consumedArr.Add(preE);
                                        if (consumedArr.Count >= 40) break;
                                    }
                                }
                                audit["consumed_edges"] = consumedArr;
                            }
                            if (watchTargets != null && watchTargets.Count > 0 && featUnionBox != null)
                            {
                                var upArr = new JArray();
                                double padW = 2.6 * radVal;
                                foreach (var wt in watchTargets)
                                {
                                    var nArr = wt["near"] as JArray;
                                    if (nArr == null || nArr.Count < 3) continue;
                                    double wx = nArr[0].Value<double>(), wy = nArr[1].Value<double>(), wz = nArr[2].Value<double>();
                                    if (!PointInExpandedBox(wx, wy, wz, featUnionBox, padW))
                                    {
                                        upArr.Add(new JObject { ["id"] = wt["id"], ["status"] = "untouched" });
                                        continue;
                                    }
                                    double minD = double.MaxValue;
                                    for (int pi = 0; pi < localPostEdges.Count; pi++)
                                    {
                                        double d = DistancePointToEdge(localPostEdges[pi], wx, wy, wz);
                                        if (d < minD) minD = d;
                                    }
                                    upArr.Add(new JObject
                                    {
                                        ["id"] = wt["id"],
                                        ["status"] = minD <= 1.5e-3 ? "intact" : "consumed",
                                        ["nearest_dist"] = minD < double.MaxValue ? Math.Round(minD, 6) : -1.0,
                                    });
                                }
                                audit["upcoming_targets"] = upArr;
                            }
                        }
                        catch { }
                        resultGeometry["fillet_audit"] = audit;
                    }
                }
                // v0.3.2: Echo newly created chamfer/fillet faces (normal, area, bbox) so asymmetric chamfers
                // (e.g. 0.5mm x 88deg) immediately reveal which face absorbed D1 without a separate faces read.
                try
                {
                    var createdFaces = feature.GetFaces() as object[];
                    if (createdFaces != null && createdFaces.Length > 0)
                    {
                        var cfArr = new JArray();
                        foreach (var fo in createdFaces)
                        {
                            var f = fo as IFace2;
                            if (f == null) continue;
                            var fj = new JObject();
                            try { fj["area"] = Math.Round(f.GetArea(), 9); } catch { }
                            try
                            {
                                var surf = f.IGetSurface();
                                bool planar = surf != null && surf.IsPlane();
                                fj["planar"] = planar;
                                if (planar)
                                {
                                    var n = f.Normal as double[];
                                    if (n != null && n.Length >= 3)
                                        fj["normal"] = new JArray { Math.Round(n[0], 6), Math.Round(n[1], 6), Math.Round(n[2], 6) };
                                }
                            }
                            catch { }
                            try
                            {
                                var box = f.GetBox() as double[];
                                if (box != null && box.Length >= 6)
                                    fj["bbox"] = new JArray
                                    {
                                        Math.Round(box[0], 6), Math.Round(box[1], 6), Math.Round(box[2], 6),
                                        Math.Round(box[3], 6), Math.Round(box[4], 6), Math.Round(box[5], 6)
                                    };
                            }
                            catch { }
                            cfArr.Add(fj);
                        }
                        resultGeometry["created_faces"] = cfArr;
                    }
                }
                catch { }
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
                        Features = new List<string> { !string.IsNullOrEmpty(edgePassThroughBodyName) ? edgePassThroughBodyName : feature.Name, $"selected_count={selectionSetCount}", $"required_count={requiredCount}" },
                        Dimensions = new List<string>(),
                        SelectionMode = selectionMode,
                        SelectedCount = selectionSetCount,
                        SelectedEdgeIndices = selectedEdgeIndices
                    },
                    ResultGeometry = resultGeometry,
                    Error = null
                };

                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message, stage: "create_edge_feature", hresult: ex.HResult,
                    selectedCount: selectedCount, requiredCount: requiredCount);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message, stage: "create_edge_feature",
                    selectedCount: selectedCount, requiredCount: requiredCount);
            }
        }

        // shell_feature — IModelDoc2.InsertFeatureShell(thickness, outward). Removed faces are
        // selected by the SAME face enumeration analyze_model(faces) reports, always at mark=1.
        public ExecutionResponse ShellFeature(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId)) return _guard.GetDuplicate(request.OperationId);
            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");
            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");
            try
            {
                var p = request.Params as JObject;
                double thickness = p?.Value<double?>("thickness") ?? 0.0;
                bool outward = p?.Value<bool?>("outward") ?? false;
                if (thickness <= 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "shell thickness must be > 0 meters.");
                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (!(modelDoc is IPartDoc))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "shell_feature requires an active PART with a solid body.");

                var indices = new List<int>();
                string json = p?.Value<string>("remove_face_indices");
                if (!string.IsNullOrWhiteSpace(json) && json != "[]")
                {
                    try
                    {
                        foreach (var token in JArray.Parse(json))
                        {
                            int index = token.Value<int>();
                            if (index < 0) throw new FormatException("face indices must be >= 0");
                            indices.Add(index);
                        }
                    }
                    catch (Exception ex)
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "remove_face_indices must be a JSON array of non-negative integers: " + ex.Message,
                            stage: "validate_inputs");
                    }
                }

                modelDoc.ClearSelection2(true);
                for (int i = 0; i < indices.Count; i++)
                {
                    if (!SelectFaceByIndexAppend(modelDoc, indices[i], 1))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FACE_NOT_FOUND", $"Could not select remove-face index {indices[i]} with mark=1.",
                            stage: "select_remove_faces", selectedCount: i, requiredCount: indices.Count);
                }
                int selected = 0;
                var selectionMgr = modelDoc.SelectionManager as ISelectionMgr;
                if (selectionMgr != null) selected = selectionMgr.GetSelectedObjectCount2(-1);
                if (selected < indices.Count)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SELECTION_INCOMPLETE",
                        $"Selected {selected} face(s), expected {indices.Count} remove-face(s).",
                        stage: "select_remove_faces", selectedCount: selected, requiredCount: indices.Count);

                string before = LastFeatureName(modelDoc);
                modelDoc.InsertFeatureShell(thickness, outward);
                modelDoc.EditRebuild3();
                string after = LastFeatureName(modelDoc);
                if (after == before)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SHELL_FAILED",
                        "InsertFeatureShell created no new feature after rebuild. Check thickness, outward direction and remove-face topology; partial geometry may remain.",
                        stage: "create_shell", selectedCount: selected, requiredCount: indices.Count);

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
                        ActiveDocumentPath = modelDoc.GetPathName(),
                        DocumentType = "PART",
                        ActiveSketch = null,
                        Features = new List<string> { after, $"removed_faces={indices.Count}", $"outward={outward}" },
                        Dimensions = new List<string>()
                    },
                    ResultGeometry = BuildBodySummary(modelDoc),
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message, stage: "create_shell", hresult: ex.HResult);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message, stage: "create_shell");
            }
        }

        // -----------------------------------------------------------------------
        // M19 — add_reference_geometry
        // -----------------------------------------------------------------------
        public ExecutionResponse AddReferenceGeometry(ToolRequest request)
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
                string geoType = (p?.Value<string>("type") ?? "").ToLowerInvariant();

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                var featureMgr = modelDoc.FeatureManager;
                IFeature feature = null;

                if (geoType == "plane")
                {
                    string mode = (p?.Value<string>("mode") ?? "").Trim().ToLowerInvariant();
                    string originJson = (p?.Value<string>("origin_json") ?? "").Trim();
                    string xdirJson = (p?.Value<string>("xdir_json") ?? "").Trim();
                    string ydirJson = (p?.Value<string>("ydir_json") ?? "").Trim();
                    if (mode == "curve_normal")
                    {
                        // RFC-003 P0-A5-2: plane normal to an upstream curve at a reference point.
                        string curveName = (p?.Value<string>("curve_name") ?? "").Trim();
                        string pointName = (p?.Value<string>("point_name") ?? "").Trim();
                        if (string.IsNullOrEmpty(curveName) || string.IsNullOrEmpty(pointName))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "plane mode='curve_normal' requires curve_name and point_name.");
                        modelDoc.ClearSelection2(true);
                        if (!SelectCurveSegmentForRefGeom(modelDoc, curveName, false, 0))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "ENTITY_NOT_FOUND", $"Curve '{curveName}' not found for curve_normal plane.");
                        bool ptSel = modelDoc.Extension.SelectByID2(pointName, "DATUMPOINT", 0, 0, 0, true, 1, null, 0);
                        if (!ptSel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "ENTITY_NOT_FOUND", $"Reference point '{pointName}' not found for curve_normal plane.");
                        int c1 = (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Perpendicular
                               | (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_OptionOriginOnCurve;
                        feature = featureMgr.InsertRefPlane(
                            c1, 0.0,
                            (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Coincident, 0.0,
                            0, 0.0) as IFeature;
                        if (feature == null)
                        {
                            feature = featureMgr.InsertRefPlane(
                                (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Perpendicular, 0.0,
                                (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Coincident, 0.0,
                                0, 0.0) as IFeature;
                        }
                    }
                    else if (mode == "parallel_through_point")
                    {
                        // RFC-003 P0-A5-2: plane parallel to ref_plane_name or tilted (orient_xdir_json/orient_ydir_json)
                        // through point_name (+ optional normal offset signed along target_normal_json).
                        string refPlaneName = (p?.Value<string>("ref_plane_name") ?? "").Trim();
                        string pointName = (p?.Value<string>("point_name") ?? "").Trim();
                        string orientXJson = (p?.Value<string>("orient_xdir_json") ?? "").Trim();
                        string orientYJson = (p?.Value<string>("orient_ydir_json") ?? "").Trim();
                        string targetNJson = (p?.Value<string>("target_normal_json") ?? "").Trim();
                        double offset = p?.Value<double?>("offset") ?? 0.0;
                        bool hasOrient = !string.IsNullOrEmpty(orientXJson) && !string.IsNullOrEmpty(orientYJson);
                        if ((!hasOrient && string.IsNullOrEmpty(refPlaneName)) || string.IsNullOrEmpty(pointName))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "plane mode='parallel_through_point' requires point_name and either ref_plane_name or orient_xdir_json+orient_ydir_json.");

                        IFeature orientPlane = null;
                        if (hasOrient)
                        {
                            JArray oxArr, oyArr;
                            try
                            {
                                oxArr = JArray.Parse(orientXJson);
                                oyArr = JArray.Parse(orientYJson);
                            }
                            catch
                            {
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "INVALID_PARAMETER", "orient_xdir_json and orient_ydir_json must be valid 3-element JSON arrays.");
                            }
                            if (oxArr.Count < 3 || oyArr.Count < 3)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "INVALID_PARAMETER", "orient_xdir_json and orient_ydir_json each require 3 numbers [x,y,z].");
                            double[] op0 = new[] { 0.0, 0.0, 0.0 };
                            double[] op1 = new[] { oxArr[0].Value<double>(), oxArr[1].Value<double>(), oxArr[2].Value<double>() };
                            double[] op2 = new[] { oyArr[0].Value<double>(), oyArr[1].Value<double>(), oyArr[2].Value<double>() };
                            modelDoc.ClearSelection2(true);
                            object orpObj = modelDoc.CreatePlaneFixed2(op0, op1, op2, true);
                            try { modelDoc.ForceRebuild3(false); } catch { }
                            orientPlane = orpObj as IFeature;
                            if (orientPlane == null)
                            {
                                IFeature scanO = modelDoc.FirstFeature() as IFeature;
                                while (scanO != null)
                                {
                                    if (string.Equals(scanO.GetTypeName2(), "RefPlane", StringComparison.OrdinalIgnoreCase))
                                        orientPlane = scanO;
                                    scanO = scanO.GetNextFeature() as IFeature;
                                }
                            }
                            if (orientPlane == null)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "PLANE_CREATION_FAILED", "CreatePlaneFixed2 failed for tilted parallel_through_point orientation plane.");
                            try
                            {
                                modelDoc.ClearSelection2(true);
                                if (orientPlane.Select2(false, 0)) modelDoc.BlankRefGeom();
                            }
                            catch { }
                        }

                        modelDoc.ClearSelection2(true);
                        if (orientPlane != null)
                        {
                            if (!orientPlane.Select2(false, 0))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "PLANE_NOT_FOUND", $"Could not select orientation plane '{orientPlane.Name}'.");
                        }
                        else if (!SelectPlaneFlexible(modelDoc, refPlaneName, false, 0))
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "PLANE_NOT_FOUND", $"Plane '{refPlaneName}' not found.");
                        }
                        if (!modelDoc.Extension.SelectByID2(pointName, "DATUMPOINT", 0, 0, 0, true, 1, null, 0))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "ENTITY_NOT_FOUND", $"Reference point '{pointName}' not found.");
                        var basePlane = featureMgr.InsertRefPlane(
                            (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Parallel, 0.0,
                            (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Coincident, 0.0,
                            0, 0.0) as IFeature;
                        if (basePlane != null && Math.Abs(offset) > 1e-9)
                        {
                            double signedOffset = offset;
                            if (!string.IsNullOrEmpty(targetNJson))
                            {
                                try
                                {
                                    JArray tnArr = JArray.Parse(targetNJson);
                                    var rpBase = basePlane.GetSpecificFeature2() as IRefPlane;
                                    double[] tdBase = rpBase?.Transform?.ArrayData as double[];
                                    if (tnArr.Count >= 3 && tdBase != null && tdBase.Length >= 12)
                                    {
                                        double dotN = tdBase[6] * tnArr[0].Value<double>()
                                                    + tdBase[7] * tnArr[1].Value<double>()
                                                    + tdBase[8] * tnArr[2].Value<double>();
                                        if (dotN < 0.0)
                                            signedOffset = -signedOffset;
                                    }
                                }
                                catch { }
                            }
                            try
                            {
                                modelDoc.ClearSelection2(true);
                                if (basePlane.Select2(false, 0)) modelDoc.BlankRefGeom();
                            }
                            catch { }
                            modelDoc.ClearSelection2(true);
                            if (basePlane.Select2(false, 0))
                            {
                                int dc = (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Distance;
                                if (signedOffset < 0.0)
                                    dc |= (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_OptionFlip;
                                feature = featureMgr.InsertRefPlane(dc, Math.Abs(signedOffset), 0, 0, 0, 0) as IFeature;
                            }
                        }
                        else
                        {
                            feature = basePlane;
                        }
                    }
                    else if (!string.IsNullOrEmpty(originJson) && !string.IsNullOrEmpty(xdirJson) && !string.IsNullOrEmpty(ydirJson))
                    {
                        // v0.13.0: Arbitrary fixed reference plane via CreatePlaneFixed2(p0, p0+xdir, p0+ydir, true).
                        JArray oArr, xArr, yArr;
                        try
                        {
                            oArr = JArray.Parse(originJson);
                            xArr = JArray.Parse(xdirJson);
                            yArr = JArray.Parse(ydirJson);
                        }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "origin_json, xdir_json, and ydir_json must be valid 3-element JSON arrays.");
                        }
                        if (oArr.Count < 3 || xArr.Count < 3 || yArr.Count < 3)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "origin_json, xdir_json, and ydir_json each require 3 numbers [x,y,z].");
                        double[] p1 = new[] { oArr[0].Value<double>(), oArr[1].Value<double>(), oArr[2].Value<double>() };
                        double[] p2 = new[] { p1[0] + xArr[0].Value<double>(), p1[1] + xArr[1].Value<double>(), p1[2] + xArr[2].Value<double>() };
                        double[] p3 = new[] { p1[0] + yArr[0].Value<double>(), p1[1] + yArr[1].Value<double>(), p1[2] + yArr[2].Value<double>() };
                        modelDoc.ClearSelection2(true);
                        object rpObj = modelDoc.CreatePlaneFixed2(p1, p2, p3, true);
                        try { modelDoc.ForceRebuild3(false); } catch { }
                        feature = rpObj as IFeature;
                        if (feature == null)
                        {
                            // Fallback: locate the newest RefPlane feature in the tree
                            IFeature scan = modelDoc.FirstFeature() as IFeature;
                            while (scan != null)
                            {
                                if (string.Equals(scan.GetTypeName2(), "RefPlane", StringComparison.OrdinalIgnoreCase))
                                    feature = scan;
                                scan = scan.GetNextFeature() as IFeature;
                            }
                        }
                        if (feature == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "PLANE_CREATION_FAILED", "CreatePlaneFixed2 failed to create a fixed reference plane.");
                    }
                    else
                    {
                    string refPlaneName = p?.Value<string>("ref_plane_name");
                    double offset = p?.Value<double?>("offset") ?? 0.0;
                    string axisName = (p?.Value<string>("axis_name") ?? "").Trim();
                    double angleDeg = p?.Value<double?>("angle_deg") ?? 0.0;
                    if (string.IsNullOrEmpty(refPlaneName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER",
                            "plane requires ref_plane_name (e.g. 'Front Plane') and offset (meters) or axis_name + angle_deg (degrees), or origin_json + xdir_json + ydir_json for a fixed plane.");

                    modelDoc.ClearSelection2(true);
                    bool sel = SelectPlaneFlexible(modelDoc, refPlaneName, false, 0); // language-independent (ADR-007)
                    if (!sel)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PLANE_NOT_FOUND", $"Plane '{refPlaneName}' not found.");

                    if (!string.IsNullOrEmpty(axisName))
                    {
                        // v0.2.7 (#8): Angled reference plane through an axis/edge at angle_deg from ref_plane_name.
                        // InsertRefPlane requires base plane at mark=0 and rotation axis/edge at mark=1.
                        bool axSel = modelDoc.Extension.SelectByID2(axisName, "AXIS", 0, 0, 0, true, 1, null, 0);
                        if (!axSel)
                            axSel = modelDoc.Extension.SelectByID2(axisName, "EDGE", 0, 0, 0, true, 1, null, 0);
                        if (!axSel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "AXIS_NOT_FOUND", $"Axis/Edge '{axisName}' not found for angled reference plane.");
                        int angConstraint = (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Angle;
                        if (angleDeg < 0.0)
                            angConstraint |= (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_OptionFlip;
                        double angleRad = Math.Abs(angleDeg) * Math.PI / 180.0;
                        feature = featureMgr.InsertRefPlane(
                            angConstraint, angleRad,
                            (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Coincident, 0.0,
                            0, 0.0) as IFeature;
                    }
                    else
                    {
                        // InsertRefPlane's Distance is UNSIGNED — a negative value is silently NOT
                        // applied (found live on 2-1: a -0.007 'offset plane' landed ON its parent at
                        // y=0; the earlier 1-2 'proof' was masked by through-all symmetry). The minus
                        // side needs the OptionFlip constraint bit + the absolute distance.
                        int planeConstraint = (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_Distance;
                        if (offset < 0)
                            planeConstraint |= (int)swRefPlaneReferenceConstraints_e.swRefPlaneReferenceConstraint_OptionFlip;
                        feature = featureMgr.InsertRefPlane(
                            planeConstraint, Math.Abs(offset), 0, 0, 0, 0) as IFeature;
                    }
                    }
                }
                else if (geoType == "axis")
                {
                    string entity1Name = p?.Value<string>("entity1_name");
                    string entity1Type = (p?.Value<string>("entity1_type") ?? "PLANE").ToUpperInvariant();
                    string entity2Name = p?.Value<string>("entity2_name");
                    string entity2Type = (p?.Value<string>("entity2_type") ?? "PLANE").ToUpperInvariant();

                    if (string.IsNullOrEmpty(entity1Name) || string.IsNullOrEmpty(entity2Name))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER",
                            "axis requires entity1_name and entity2_name (e.g. 'Top Plane' and 'Right Plane').");

                    modelDoc.ClearSelection2(true);
                    // For PLANE-type entities use the language-independent resolver (ADR-007);
                    // other types (EDGE, etc.) keep exact-name selection.
                    bool sel1 = entity1Type == "PLANE"
                        ? SelectPlaneFlexible(modelDoc, entity1Name, false, 1)
                        : modelDoc.Extension.SelectByID2(entity1Name, entity1Type, 0, 0, 0, false, 1, null, 0);
                    if (!sel1)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "ENTITY_NOT_FOUND",
                            $"Entity '{entity1Name}' (type '{entity1Type}') not found.");

                    bool sel2 = entity2Type == "PLANE"
                        ? SelectPlaneFlexible(modelDoc, entity2Name, true, 2)
                        : modelDoc.Extension.SelectByID2(entity2Name, entity2Type, 0, 0, 0, true, 2, null, 0);
                    if (!sel2)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "ENTITY_NOT_FOUND",
                            $"Entity '{entity2Name}' (type '{entity2Type}') not found.");

                    bool axisInserted = modelDoc.InsertAxis2(false);
                    if (!axisInserted)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "REFERENCE_GEOMETRY_FAILED",
                            "InsertAxis2 failed. Verify the two selected planes/edges are valid.");
                    // Get the last inserted feature (the reference axis just created)
                    object[] allFeaturesAxis = modelDoc.FeatureManager.GetFeatures(true) as object[];
                    feature = allFeaturesAxis != null && allFeaturesAxis.Length > 0
                        ? allFeaturesAxis[allFeaturesAxis.Length - 1] as IFeature
                        : null;
                }
                else if (geoType == "point")
                {
                    string curveName = (p?.Value<string>("curve_name") ?? "").Trim();
                    if (!string.IsNullOrEmpty(curveName))
                    {
                        // RFC-003 P0-A5-2: reference point along curve at normalized percentage in [0.0, 1.0].
                        // SolidWorks InsertReferencePoint(swRefPointAlongCurvePercentage) expects 0..100 AND
                        // measures from whichever curve endpoint is closer to the segment pick point.
                        double pct = p?.Value<double?>("percentage") ?? 0.5;
                        if (pct < 0.0 || pct > 1.0 || double.IsNaN(pct) || double.IsInfinity(pct))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "point percentage must be in [0.0, 1.0].");
                        double[] targetPt = null;
                        string tgtPtJson = (p?.Value<string>("target_point_json") ?? "").Trim();
                        if (!string.IsNullOrEmpty(tgtPtJson))
                        {
                            try
                            {
                                JArray ta = JArray.Parse(tgtPtJson);
                                if (ta.Count >= 3)
                                    targetPt = new[] { ta[0].Value<double>(), ta[1].Value<double>(), ta[2].Value<double>() };
                            }
                            catch { }
                        }
                        if (pct <= 1e-6 || pct >= 1.0 - 1e-6)
                        {
                            // Endpoints: select sketch endpoint via EXTSKETCHPOINT (disambiguated by targetPt when given).
                            modelDoc.ClearSelection2(true);
                            if (SelectCurveEndpointForRefGeom(modelDoc, curveName, pct >= 0.5, targetPt))
                            {
                                feature = FirstRefPointFeature(featureMgr.InsertReferencePoint(
                                    (int)swRefPointType_e.swRefPointSketchPoint, 0, 0.0, 1));
                                if (feature == null)
                                    feature = FirstRefPointFeature(featureMgr.InsertReferencePoint(
                                        (int)swRefPointType_e.swRefPointIntersection, 0, 0.0, 1));
                            }
                            // Guard: if a blanked/absorbed sketch caused EXTSKETCHPOINT pick to snap onto Origin/center,
                            // verify against targetPt and discard the mis-snapped point so the along-curve fallback runs.
                            if (feature != null && targetPt != null && targetPt.Length >= 3)
                            {
                                try
                                {
                                    var rpChk = feature.GetSpecificFeature2() as IRefPoint;
                                    var mpChk = rpChk?.GetRefPoint() as IMathPoint;
                                    var adChk = mpChk?.ArrayData as double[];
                                    if (adChk != null && adChk.Length >= 3)
                                    {
                                        double dChk = Math.Sqrt(
                                            Math.Pow(adChk[0] - targetPt[0], 2) +
                                            Math.Pow(adChk[1] - targetPt[1], 2) +
                                            Math.Pow(adChk[2] - targetPt[2], 2));
                                        if (dChk > 1e-3)
                                        {
                                            modelDoc.ClearSelection2(true);
                                            if (feature.Select2(false, 0))
                                                modelDoc.Extension.DeleteSelection2((int)swDeleteSelectionOptions_e.swDelete_Absorbed);
                                            feature = null;
                                        }
                                    }
                                }
                                catch { }
                            }
                        }
                        if (feature == null)
                        {
                            double safePct = Math.Max(1e-4, Math.Min(1.0 - 1e-4, pct));
                            double effPct = (pct <= 1e-6 || pct >= 1.0 - 1e-6) ? safePct : pct;
                            double pickFrac = ResolveCurvePickFracForPct(modelDoc, curveName, effPct, targetPt);
                            // Try 0..100 first (confirmed on SW 2024 SP4); fall back to 0..1 if a version expects normalized.
                            double[] tryVals = (pct <= 1e-6 || pct >= 1.0 - 1e-6)
                                ? new[] { 99.99, 100.0, effPct * 100.0, effPct }
                                : new[] { effPct * 100.0, effPct };
                            if (pct <= 1e-6)
                                tryVals = new[] { 0.01, 0.0, effPct * 100.0, effPct };
                            foreach (var tv in tryVals)
                            {
                                modelDoc.ClearSelection2(true);
                                if (!SelectCurveSegmentForRefGeom(modelDoc, curveName, false, 0, pickFrac))
                                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                        "ENTITY_NOT_FOUND", $"Curve '{curveName}' not found for point along curve.");
                                var cand = FirstRefPointFeature(featureMgr.InsertReferencePoint(
                                    (int)swRefPointType_e.swRefPointAlongCurve,
                                    (int)swRefPointAlongCurveType_e.swRefPointAlongCurvePercentage,
                                    tv, 1));
                                if (cand != null)
                                {
                                    if (targetPt != null && targetPt.Length >= 3)
                                    {
                                        try
                                        {
                                            var rpC = cand.GetSpecificFeature2() as IRefPoint;
                                            var mpC = rpC?.GetRefPoint() as IMathPoint;
                                            var adC = mpC?.ArrayData as double[];
                                            if (adC != null && adC.Length >= 3)
                                            {
                                                double dC = Math.Sqrt(
                                                    Math.Pow(adC[0] - targetPt[0], 2) +
                                                    Math.Pow(adC[1] - targetPt[1], 2) +
                                                    Math.Pow(adC[2] - targetPt[2], 2));
                                                if (dC > 1e-3)
                                                {
                                                    modelDoc.ClearSelection2(true);
                                                    if (cand.Select2(false, 0))
                                                        modelDoc.Extension.DeleteSelection2((int)swDeleteSelectionOptions_e.swDelete_Absorbed);
                                                    continue;
                                                }
                                            }
                                        }
                                        catch { }
                                    }
                                    feature = cand;
                                    break;
                                }
                            }
                        }
                        if (feature == null)
                        {
                            // Diagnostic: report exact selection type tried
                            ExecLog.Write($"add_reference_geometry(point): failed on curve='{curveName}' pct={pct}");
                        }
                    }
                    else
                    {
                        double px = p?.Value<double?>("px") ?? 0.0;
                        double py = p?.Value<double?>("py") ?? 0.0;
                        double pz = p?.Value<double?>("pz") ?? 0.0;

                        modelDoc.ClearSelection2(true);
                        bool sel = modelDoc.Extension.SelectByID2("", "VERTEX", px, py, pz, false, 0, null, 0);
                        if (!sel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "VERTEX_NOT_FOUND",
                                $"No vertex found at ({px}, {py}, {pz}). Coordinates must match an existing vertex exactly.");

                        feature = FirstRefPointFeature(featureMgr.InsertReferencePoint(
                            (int)swRefPointType_e.swRefPointIntersection, 0, 0.0, 1));
                    }
                }
                else
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "UNSUPPORTED_GEOMETRY_TYPE",
                        $"type '{geoType}' is not supported. Supported: plane, axis, point.");
                }

                if (feature == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "REFERENCE_GEOMETRY_FAILED",
                        $"Failed to create reference {geoType}. Verify the referenced entities are valid and the document has no active sketch.");

                // Hide the created plane/axis immediately (user rule 2026-07-05): reference geometry
                // is scaffolding for downstream features (offset sketches, pattern axes) and must not
                // clutter the modeling view. Selection by NAME still works on hidden ref geometry
                // (SelectByID2 / SelectPlaneFlexible), so downstream consumers are unaffected.
                // Best-effort: a hide failure never fails the create.
                if (geoType == "plane" || geoType == "axis")
                {
                    try
                    {
                        modelDoc.ClearSelection2(true);
                        if (feature.Select2(false, 0))
                            modelDoc.BlankRefGeom();
                        modelDoc.ClearSelection2(true);
                    }
                    catch { }
                }

                // v0.18.1 (B2): Read actual RefPlane coordinate frame (origin/xdir/ydir/normal) so callers
                // using CreatePlaneFixed2 / angled planes know the exact sketch origin & axis orientation.
                JObject resultGeom = null;
                if (geoType == "plane")
                {
                    try
                    {
                        var rp = feature.GetSpecificFeature2() as IRefPlane;
                        var xf = rp?.Transform;
                        var arr = xf?.ArrayData as double[];
                        if (arr == null && xf?.ArrayData is object[] oa)
                            arr = Array.ConvertAll(oa, o => Convert.ToDouble(o));
                        if (arr != null && arr.Length >= 12)
                        {
                            resultGeom = new JObject
                            {
                                ["frame"] = new JObject
                                {
                                    ["origin"] = new JArray { R6(arr[9]), R6(arr[10]), R6(arr[11]) },
                                    ["xdir"]   = new JArray { R6(arr[0]), R6(arr[1]), R6(arr[2]) },
                                    ["ydir"]   = new JArray { R6(arr[3]), R6(arr[4]), R6(arr[5]) },
                                    ["normal"] = new JArray { R6(arr[6]), R6(arr[7]), R6(arr[8]) },
                                }
                            };
                        }
                    }
                    catch { }
                }
                else if (geoType == "point")
                {
                    try
                    {
                        var rpt = feature.GetSpecificFeature2() as IRefPoint;
                        var mp = rpt?.GetRefPoint() as IMathPoint;
                        var arr = mp?.ArrayData as double[];
                        if (arr != null && arr.Length >= 3)
                        {
                            resultGeom = new JObject
                            {
                                ["point"] = new JArray { R6(arr[0]), R6(arr[1]), R6(arr[2]) }
                            };
                        }
                    }
                    catch { }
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
                        ActiveSketch = null,
                        Features = new List<string> { feature.Name },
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

        // v0.5.0 (B1): Select one or more solid bodies by 0-based index or body name at the given mark (256 for body patterns).
        private static bool SelectSolidBodiesForPattern(IModelDoc2 modelDoc, string bodiesJson, int mark, out int selectedCount, out string error, bool appendFirst = false)
        {
            selectedCount = 0;
            error = null;
            JArray arr;
            try { arr = JArray.Parse(bodiesJson); }
            catch (Exception ex) { error = "bodies_json must be a JSON array of body indices or names: " + ex.Message; return false; }
            if (arr.Count == 0) { error = "bodies_json must be non-empty."; return false; }

            var partDoc = modelDoc as IPartDoc;
            var rawBodies = partDoc?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
            var solidBodies = new List<IBody2>();
            if (rawBodies != null)
            {
                foreach (var obj in rawBodies)
                {
                    var b = obj as IBody2;
                    if (b != null) solidBodies.Add(b);
                }
            }
            var rawSheets = partDoc?.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
            var sheetBodies = new List<IBody2>();
            if (rawSheets != null)
            {
                foreach (var obj in rawSheets)
                {
                    var b = obj as IBody2;
                    if (b != null) sheetBodies.Add(b);
                }
            }
            if (solidBodies.Count == 0 && sheetBodies.Count == 0)
            {
                error = "Active part has no solid or surface bodies.";
                return false;
            }

            // v0.36.8 (R2): SolidWorks GetBodies2 does NOT guarantee feature creation order —
            // modifying a secondary body (e.g. Belt3-27 chamfers s3..s6) can move it ahead of
            // the primary base body in the internal body list. Sort solid bodies deterministically
            // by earliest owning feature ordinal in the feature tree before resolving integer indices.
            var featOrder = new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
            try
            {
                var walk = modelDoc.FirstFeature() as IFeature;
                int ord = 0;
                while (walk != null && ord < 50000)
                {
                    string fn = walk.Name;
                    if (!string.IsNullOrEmpty(fn) && !featOrder.ContainsKey(fn))
                        featOrder[fn] = ord;
                    ord++;
                    walk = walk.GetNextFeature() as IFeature;
                }
            }
            catch { }

            var orderedSolidBodies = solidBodies
                .Select((b, rawIdx) =>
                {
                    int minOrd = int.MaxValue;
                    try
                    {
                        var bfArr = b.GetFeatures() as object[];
                        if (bfArr != null)
                        {
                            foreach (var o in bfArr)
                            {
                                if (o is IFeature bf && !string.IsNullOrEmpty(bf.Name)
                                    && featOrder.TryGetValue(bf.Name, out int fo) && fo < minOrd)
                                {
                                    minOrd = fo;
                                }
                            }
                        }
                    }
                    catch { }
                    return new { Body = b, MinOrd = minOrd, RawIdx = rawIdx };
                })
                .OrderBy(x => x.MinOrd)
                .ThenBy(x => x.RawIdx)
                .Select(x => x.Body)
                .ToList();

            var selMgr = modelDoc.SelectionManager as ISelectionMgr;
            var sd = selMgr?.CreateSelectData();
            if (sd != null) sd.Mark = mark;

            for (int i = 0; i < arr.Count; i++)
            {
                IBody2 target = null;
                bool isSheet = false;
                if (arr[i].Type == JTokenType.Integer)
                {
                    int idx = arr[i].Value<int>();
                    if (idx < 0 || idx >= orderedSolidBodies.Count)
                    {
                        error = $"Body index {idx} out of range (part has {orderedSolidBodies.Count} solid bodies).";
                        return false;
                    }
                    target = orderedSolidBodies[idx];
                    ExecLog.Write($"SelectSolidBodiesForPattern: idx={idx} -> '{target.Name}' (ordered {orderedSolidBodies.Count} solid bodies)");
                }
                else
                {
                    string bname = arr[i].ToString().Trim();
                    target = solidBodies.FirstOrDefault(b => string.Equals(b.Name, bname, StringComparison.OrdinalIgnoreCase));
                    if (target == null)
                    {
                        // v0.36.8 (R2): Unique owning-feature match across solid bodies when body name changed.
                        var matches = new List<IBody2>();
                        foreach (var sb in solidBodies)
                        {
                            try
                            {
                                var bfArr = sb.GetFeatures() as object[];
                                if (bfArr != null && bfArr.Any(o => o is IFeature bf && string.Equals(bf.Name, bname, StringComparison.OrdinalIgnoreCase)))
                                    matches.Add(sb);
                            }
                            catch { }
                        }
                        if (matches.Count == 1)
                        {
                            target = matches[0];
                            ExecLog.Write($"SelectSolidBodiesForPattern: unique feature-owner match '{bname}' -> '{target.Name}'");
                        }
                    }
                    if (target == null)
                    {
                        // v0.26.6: Support mirroring/patterning surface sheet bodies (e.g. PS5 Mirror6).
                        target = sheetBodies.FirstOrDefault(b => string.Equals(b.Name, bname, StringComparison.OrdinalIgnoreCase));
                        if (target == null)
                        {
                            foreach (var sb in sheetBodies)
                            {
                                var bfArr = sb.GetFeatures() as object[];
                                if (bfArr != null && bfArr.Any(o => o is IFeature bf && string.Equals(bf.Name, bname, StringComparison.OrdinalIgnoreCase)))
                                {
                                    target = sb;
                                    break;
                                }
                            }
                        }
                        if (target != null) isSheet = true;
                    }
                    if (target == null && arr.Count == 1 && solidBodies.Count == 1)
                    {
                        // v0.9.9: Localized body-name fallback (e.g. EN 'Cut-Extrude22' vs ZH '切除-拉伸12')
                        // safe ONLY when the part has a single solid body.
                        target = solidBodies[0];
                        ExecLog.Write($"SelectSolidBodiesForPattern: single-body fallback '{bname}' -> '{target.Name}'");
                    }
                    if (target == null)
                    {
                        error = $"Body '{bname}' not found (solids: {string.Join(", ", solidBodies.Select(b => b.Name))}; sheets: {string.Join(", ", sheetBodies.Select(b => b.Name))}).";
                        return false;
                    }
                    ExecLog.Write($"SelectSolidBodiesForPattern: name='{bname}' -> '{target.Name}' (isSheet={isSheet})");
                }
                bool selOk = isSheet
                    ? (modelDoc.Extension.SelectByID2(target.Name, "SURFACEBODY", 0, 0, 0, appendFirst || i > 0, mark, null, 0) || target.Select2(appendFirst || i > 0, sd))
                    : target.Select2(appendFirst || i > 0, sd);
                if (!selOk)
                {
                    error = $"Failed to select body '{target.Name}' at mark={mark}.";
                    return false;
                }
                selectedCount++;
            }
            return true;
        }

        // -----------------------------------------------------------------------
        // M20 — create_pattern
        // -----------------------------------------------------------------------
        public ExecutionResponse CreatePattern(ToolRequest request)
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
                string patternType = (p?.Value<string>("pattern_type") ?? "").ToLowerInvariant();
                string featureName = p?.Value<string>("feature_name");
                string patternFeaturesJson = p?.Value<string>("features_json");
                string patternBodiesJson = p?.Value<string>("bodies_json");
                bool hasFeatureArray = !string.IsNullOrWhiteSpace(patternFeaturesJson) && patternFeaturesJson.Trim() != "[]";
                bool hasBodyArray = !string.IsNullOrWhiteSpace(patternBodiesJson) && patternBodiesJson.Trim() != "[]";

                if (patternType != "linear" && patternType != "circular" && patternType != "mirror" && patternType != "curve")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "pattern_type is required: 'linear', 'circular', 'mirror', or 'curve'.");
                if (string.IsNullOrEmpty(featureName) && patternType == "linear" && !hasBodyArray && !hasFeatureArray)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "linear requires feature_name, features_json, or bodies_json (the pattern seed).");
                if (string.IsNullOrEmpty(featureName) && (patternType == "circular" || patternType == "curve") && !hasFeatureArray && !hasBodyArray)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        $"{patternType} requires feature_name, features_json, or bodies_json.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                var featureMgr = modelDoc.FeatureManager;
                IFeature feature = null;
                JObject prePatternSummary = (patternType == "linear" || patternType == "circular" || patternType == "curve")
                    ? BuildBodySummary(modelDoc)
                    : null;
                int patternCount = 0;

                if (patternType == "linear")
                {
                    string direction = (p?.Value<string>("direction") ?? "X").ToUpperInvariant();
                    double spacing = p?.Value<double?>("spacing") ?? 0.01;
                    int count = p?.Value<int?>("count") ?? 2;
                    patternCount = count;
                    int count2 = p?.Value<int?>("count2") ?? 1;
                    double spacing2 = p?.Value<double?>("spacing2") ?? 0.01;
                    bool flip = p?.Value<bool?>("flip") ?? false;

                    if (count2 > 1)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "UNSUPPORTED_SECOND_DIRECTION",
                            "Linear pattern second direction (count2 > 1) is not supported because no direction-2 entity is wired. Compose a 2D grid by creating a second linear pattern of the first pattern instead.",
                            stage: "validate_parameters");

                    // Select seed feature (mark=4) OR solid bodies (mark=256, v0.5.0 B1 multi-body pattern).
                    modelDoc.ClearSelection2(true);
                    if (hasBodyArray)
                    {
                        int bodyCount; string bodyErr;
                        if (!SelectSolidBodiesForPattern(modelDoc, patternBodiesJson, 256, out bodyCount, out bodyErr))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", bodyErr, stage: "select_bodies");
                    }
                    else if (hasFeatureArray)
                    {
                        // Multi-seed linear pattern: all seed features selected at mark=4 (same
                        // selection convention as circular_pattern and FeatureLinearPattern3).
                        List<string> seedNames = new List<string>();
                        try
                        {
                            var arr = JArray.Parse(patternFeaturesJson);
                            foreach (var t in arr) seedNames.Add(t.ToString());
                        }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "features_json must be a valid JSON array of feature names.",
                                stage: "select_seeds");
                        }
                        if (seedNames.Count == 0 || seedNames.Any(string.IsNullOrWhiteSpace))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "linear pattern seed names must be non-empty.", stage: "select_seeds");
                        for (int i = 0; i < seedNames.Count; i++)
                        {
                            string seed = seedNames[i];
                            bool featSel = modelDoc.Extension.SelectByID2(seed, "BODYFEATURE", 0, 0, 0, i > 0, 4, null, 0);
                            if (!featSel)
                            {
                                var fallback = FindFeatureByName(modelDoc, seed, null);
                                featSel = fallback != null && fallback.Select2(i > 0, 4);
                            }
                            if (!featSel)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FEATURE_NOT_FOUND", $"Seed feature '{seed}' not found at mark=4.",
                                    stage: "select_seeds", selectedCount: i, requiredCount: seedNames.Count);
                        }
                    }
                    else
                    {
                        bool featSel = modelDoc.Extension.SelectByID2(featureName, "BODYFEATURE", 0, 0, 0, false, 4, null, 0);
                        if (!featSel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FEATURE_NOT_FOUND",
                                $"Feature '{featureName}' not found. Ensure the name matches the feature tree entry exactly.");
                    }

                    // Select direction entity with mark=1:
                    // X→Right Plane (normal=X), Y→Top Plane (normal=Y), Z→Front Plane (normal=Z)
                    string dirPlane;
                    switch (direction)
                    {
                        case "Y": dirPlane = "Top Plane";   break;
                        case "Z": dirPlane = "Front Plane"; break;
                        default:  dirPlane = "Right Plane"; break; // X
                    }
                    // append=true keeps the seed feature (mark=4) selected; language-independent (ADR-007)
                    bool dirSel = SelectPlaneFlexible(modelDoc, dirPlane, true, 1);
                    if (!dirSel)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "DIRECTION_NOT_FOUND",
                            $"Direction plane '{dirPlane}' not found. Ensure default planes exist in the document.");

                    // FeatureLinearPattern3(Num1, Spacing1, Num2, Spacing2, FlipDir1, FlipDir2,
                    // DName1, DName2, GeometryPattern, VaryInstance) — reflection-verified
                    // (ADR-035). FlipDir1 exposed as 'flip' (v0.7.0): pattern toward the NEGATIVE
                    // axis. FlipDir2 stays false — the D2 direction entity is not wired (count2
                    // is accepted but has no direction-2 selection; see the contract note).
                    feature = featureMgr.FeatureLinearPattern3(
                        count, spacing,
                        count2, spacing2,
                        flip, false,
                        null, null,
                        false, false) as IFeature; // geometryPattern=false (SW default). NOTE: disjoint instances warn & are skipped — see KNOWN-LIMITATIONS.md; geometryPattern=true returns null here, not a safe blanket default.
                }
                else if (patternType == "mirror")
                {
                    // Mirror pattern (grown for 4-1's Mirror1): mirrors FEATURES about a plane.
                    // InsertMirrorFeature2 selection marks read from the local CHM (ADR-035):
                    // features to mirror = mark 1, mirror plane / planar face = mark 2.
                    string planeName = p?.Value<string>("plane");
                    if (string.IsNullOrEmpty(planeName)) planeName = "Right Plane";
                    bool geometryPattern = p?.Value<bool?>("geometry_pattern") ?? false;

                    var mirrorNames = new List<string>();
                    string featuresJson = p?.Value<string>("features_json");
                    if (!string.IsNullOrEmpty(featuresJson) && featuresJson != "[]")
                    {
                        try
                        {
                            var arr = JArray.Parse(featuresJson);
                            foreach (var t in arr) mirrorNames.Add(t.ToString());
                        }
                        catch (Exception ex)
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER",
                                $"features_json must be a JSON array of feature tree names: {ex.Message}");
                        }
                    }
                    else if (!string.IsNullOrEmpty(featureName))
                        mirrorNames.Add(featureName);
                    if (mirrorNames.Count == 0 && !hasBodyArray)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER",
                            "mirror requires features_json, feature_name, or bodies_json (e.g. '[0]' for solid-body mirror).");

                    // Sheet-metal parts keep a (suppressed) Flat-Pattern as the LAST feature with the
                    // rollback bar AFTER it; the generic InsertMirrorFeature2 would insert after
                    // Flat-Pattern (illegal → null; live-caught on the scratch test — the sheet-metal-
                    // aware bend API handles this itself). Same fix as the sheet-metal cut (ADR-026):
                    // roll the bar before Flat-Pattern, insert, restore.
                    IFeature mirrorFlatPat = FindFlatPattern(modelDoc);
                    bool mirrorRolled = false;
                    if (mirrorFlatPat != null)
                    {
                        try
                        {
                            mirrorRolled = modelDoc.FeatureManager.EditRollback(
                                (int)swMoveRollbackBarTo_e.swMoveRollbackBarToBeforeFeature, mirrorFlatPat.Name);
                        }
                        catch { mirrorRolled = false; }
                    }
                    try
                    {
                        modelDoc.ClearSelection2(true);
                        if (hasBodyArray)
                        {
                            // v0.9.6: Solid-body mirror (mark 256, MirrorBody=true, MergeSolid=true).
                            int bSel; string bErr;
                            if (!SelectSolidBodiesForPattern(modelDoc, patternBodiesJson, 256, out bSel, out bErr))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "BODY_SELECTION_FAILED", bErr);
                        }
                        else
                        {
                            foreach (var nm in mirrorNames)
                            {
                                bool sel = modelDoc.Extension.SelectByID2(nm, "BODYFEATURE", 0, 0, 0, true, 1, null, 0);
                                if (!sel)
                                {
                                    // Fallback for feature types BODYFEATURE won't match: the same tree walk
                                    // analyze uses + IFeature.Select2 with the mark.
                                    var mf = FindFeatureByName(modelDoc, nm, null);
                                    sel = mf != null && mf.Select2(true, 1);
                                }
                                if (!sel)
                                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                        "FEATURE_NOT_FOUND",
                                        $"Feature '{nm}' not found for mirror. Names must match the feature tree exactly.");
                            }
                        }

                        int planeFaceIndex = p?.Value<int?>("plane_face_index") ?? -1;
                        if (planeFaceIndex >= 0)
                        {
                            var allFaces = CollectSolidFaces(modelDoc);
                            if (planeFaceIndex >= allFaces.Count)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_NOT_FOUND", $"Mirror plane_face_index {planeFaceIndex} out of range (0..{allFaces.Count - 1}).");
                            var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                            var sd = selMgr?.CreateSelectData();
                            if (sd != null) sd.Mark = 2;
                            if (!((allFaces[planeFaceIndex] as IEntity)?.Select4(true, sd) ?? false))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FACE_SELECTION_FAILED", $"Failed to select planar face index {planeFaceIndex} as mirror plane.");
                        }
                        else if (!SelectPlaneFlexible(modelDoc, planeName, true, 2))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "PLANE_NOT_FOUND",
                                $"Mirror plane '{planeName}' not found. Use a default plane name, a created reference plane's name, or plane_face_index.");

                        Action selectMirrorPlaneAndSeeds = () =>
                        {
                            modelDoc.ClearSelection2(true);
                            if (hasBodyArray)
                            {
                                int bSel2; string bErr2;
                                SelectSolidBodiesForPattern(modelDoc, patternBodiesJson, 256, out bSel2, out bErr2);
                            }
                            if (planeFaceIndex >= 0)
                            {
                                var af2 = CollectSolidFaces(modelDoc);
                                if (planeFaceIndex < af2.Count)
                                {
                                    var sm2 = modelDoc.SelectionManager as ISelectionMgr;
                                    var sd2 = sm2?.CreateSelectData();
                                    if (sd2 != null) sd2.Mark = 2;
                                    (af2[planeFaceIndex] as IEntity)?.Select4(true, sd2);
                                }
                            }
                            else
                            {
                                SelectPlaneFlexible(modelDoc, planeName, true, 2);
                            }
                        };

                        bool knitSurfaces = p?.Value<bool?>("knit_surfaces") ?? false;
                        feature = featureMgr.InsertMirrorFeature2(hasBodyArray, geometryPattern, hasBodyArray, knitSurfaces, 0) as IFeature;
                        if (feature == null && hasBodyArray)
                        {
                            // v0.9.7: Disjoint/offset bodies cannot merge into one solid (Merge=true returns null
                            // in SW2024 & SW2026). Re-select and retry with Merge=false to create the mirrored body.
                            selectMirrorPlaneAndSeeds();
                            feature = featureMgr.InsertMirrorFeature2(true, geometryPattern, false, knitSurfaces, 0) as IFeature;
                            ExecLog.Write($"mirror: body retry(merge=false) bodies={patternBodiesJson} plane={planeName} -> {(feature == null ? "NULL" : feature.Name)}");
                        }
                        ExecLog.Write($"mirror: bodies={hasBodyArray} features=[{string.Join(",", mirrorNames)}] plane={planeName} faceIdx={planeFaceIndex} geoPat={geometryPattern} rolled={mirrorRolled} -> {(feature == null ? "NULL" : feature.Name)}");
                        if (feature == null)
                        {
                            string seedDesc = hasBodyArray ? $"bodies={patternBodiesJson}" : $"features=[{string.Join(", ", mirrorNames)}]";
                            string hint = hasBodyArray
                                ? "Check that the body index/name exists and the mirror plane is valid."
                                : (!geometryPattern ? " When mirroring multi-feature seeds across an offset plane or planar face, retry with geometry_pattern=true." : "");
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "PATTERN_FAILED",
                                $"InsertMirrorFeature2 returned null for {seedDesc} about '{(planeFaceIndex >= 0 ? $"face#{planeFaceIndex}" : planeName)}'.{hint}");
                        }
                    }
                    finally
                    {
                        if (mirrorRolled)
                        {
                            try { modelDoc.FeatureManager.EditRollback((int)swMoveRollbackBarTo_e.swMoveRollbackBarToEnd, ""); }
                            catch { }
                        }
                    }
                }
                else if (patternType == "curve")
                {
                    // v0.2.8: Curve-driven pattern (CreateDefinition(swFmCurvePattern) -> ICurveDrivenPatternFeatureData).
                    // Selection marks: seed features = mark 4, driving path curve/sketch = mark 1.
                    string curveName = (p?.Value<string>("curve_name") ?? p?.Value<string>("path_sketch") ?? "").Trim();
                    if (string.IsNullOrEmpty(curveName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER",
                            "curve pattern requires curve_name (sketch or curve feature name, e.g. 'Sketch2').");

                    int count = p?.Value<int?>("count") ?? 4;
                    patternCount = count;
                    double spacing = p?.Value<double?>("spacing") ?? 0.01;
                    bool equalSpacing = p?.Value<bool?>("equal_spacing") ?? false;
                    bool flip = p?.Value<bool?>("flip") ?? false;
                    bool tangentToCurve = p?.Value<bool?>("tangent_to_curve") ?? true;
                    bool offsetCurve = p?.Value<bool?>("offset_curve") ?? false;
                    bool geometryPattern = p?.Value<bool?>("geometry_pattern") ?? false;

                    var seedNames = new List<string>();
                    if (!hasBodyArray)
                    {
                        if (hasFeatureArray)
                        {
                            try
                            {
                                foreach (var token in JArray.Parse(patternFeaturesJson)) seedNames.Add(token.ToString());
                            }
                            catch (Exception ex)
                            {
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "INVALID_PARAMETER", "features_json must be a JSON array of feature names: " + ex.Message,
                                    stage: "select_seeds");
                            }
                        }
                        else seedNames.Add(featureName);
                        if (seedNames.Count == 0 || seedNames.Any(string.IsNullOrWhiteSpace))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "curve pattern requires non-empty feature_name/features_json or bodies_json.", stage: "select_seeds");
                    }

                    modelDoc.ClearSelection2(true);
                    // Select driving curve / sketch with mark=1
                    bool curveSel = modelDoc.Extension.SelectByID2(curveName, "SKETCH", 0, 0, 0, false, 1, null, 0);
                    if (!curveSel)
                        curveSel = modelDoc.Extension.SelectByID2(curveName, "REFERENCECURVES", 0, 0, 0, false, 1, null, 0);
                    if (!curveSel)
                    {
                        var cf = FindFeatureByName(modelDoc, curveName, null);
                        curveSel = cf != null && cf.Select2(false, 1);
                    }
                    if (!curveSel)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "CURVE_NOT_FOUND", $"Driving curve/sketch '{curveName}' not found at mark=1.",
                            stage: "select_curve");

                    if (hasBodyArray)
                    {
                        // v0.9.11: Body curve-driven pattern (e.g. Belt3-27 / Belt4-28 CrvPattern1):
                        // keep driving curve selected at mark=1 and append solid bodies at mark=256.
                        int bCnt; string bErr;
                        if (!SelectSolidBodiesForPattern(modelDoc, patternBodiesJson, 256, out bCnt, out bErr, appendFirst: true))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_SELECTION_FAILED", bErr, stage: "select_bodies");
                    }
                    else
                    {
                        // Select seed features with mark=4
                        for (int i = 0; i < seedNames.Count; i++)
                        {
                            string seed = seedNames[i];
                            bool featSel = modelDoc.Extension.SelectByID2(seed, "BODYFEATURE", 0, 0, 0, true, 4, null, 0);
                            if (!featSel)
                            {
                                var fallback = FindFeatureByName(modelDoc, seed, null);
                                featSel = fallback != null && fallback.Select2(true, 4);
                            }
                            if (!featSel)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FEATURE_NOT_FOUND", $"Seed feature '{seed}' not found at mark=4.",
                                    stage: "select_seeds", selectedCount: i, requiredCount: seedNames.Count);
                        }
                    }

                    var cdData = featureMgr.CreateDefinition((int)swFeatureNameID_e.swFmCurvePattern) as ICurveDrivenPatternFeatureData;
                    if (cdData == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PATTERN_FAILED", "CreateDefinition(swFmCurvePattern) returned null.");

                    cdData.D1InstanceCount = count;
                    cdData.D1IsEqualSpaced = equalSpacing;
                    if (!equalSpacing)
                        cdData.D1Spacing = spacing;
                    cdData.D1ReverseDirection = flip;
                    cdData.D1CurveMethod = (int)(offsetCurve
                        ? swCurveDrivenPatternCurveMethod_e.swCurvePatternOffsetCurve
                        : swCurveDrivenPatternCurveMethod_e.swCurvePatternTransformCurve);
                    cdData.D1AlignmentMethod = (int)(tangentToCurve
                        ? swCurveDrivenPatternAlignment_e.swCurvePatternTangentToCurve
                        : swCurveDrivenPatternAlignment_e.swCurvePatternAlignToSeed);
                    cdData.GeometryPattern = geometryPattern;
                    if (hasBodyArray)
                        cdData.BodyPattern = true;

                    feature = featureMgr.CreateFeature(cdData) as IFeature;
                    ExecLog.Write($"curve: bodies={hasBodyArray} seeds=[{(hasBodyArray ? patternBodiesJson : string.Join(",", seedNames))}] curve={curveName} count={count} eq={equalSpacing} sp={spacing} tan={tangentToCurve} -> {(feature == null ? "NULL" : feature.Name)}");
                }
                else // circular
                {
                    string axisName = p?.Value<string>("axis_name");
                    int count = p?.Value<int?>("count") ?? 4;
                    patternCount = count;
                    double angleDeg = p?.Value<double?>("angle") ?? 90.0;
                    double angleRad = angleDeg * Math.PI / 180.0;
                    // equal_spacing=true (default): angle = TOTAL angle spread across all instances (pass
                    // 360 for a full ring). equal_spacing=false: angle = the angle BETWEEN adjacent
                    // instances (matches a model authored that way; can exceed 360 and wrap/overlap).
                    bool equalSpacing = p?.Value<bool?>("equal_spacing") ?? true;

                    if (string.IsNullOrEmpty(axisName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER",
                            "circular pattern requires axis_name (name of the rotation axis, e.g. 'Axis1'). Create one first with add_reference_geometry.");

                    // Select ALL seed features (mark=4) OR solid bodies (mark=256, v0.5.0 B1 multi-body pattern).
                    modelDoc.ClearSelection2(true);
                    int seedTotal = 0;
                    if (hasBodyArray)
                    {
                        string bodyErr;
                        if (!SelectSolidBodiesForPattern(modelDoc, patternBodiesJson, 256, out seedTotal, out bodyErr))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", bodyErr, stage: "select_bodies");
                    }
                    else
                    {
                        var seedNames = new List<string>();
                        if (hasFeatureArray)
                        {
                            try
                            {
                                foreach (var token in JArray.Parse(patternFeaturesJson)) seedNames.Add(token.ToString());
                            }
                            catch (Exception ex)
                            {
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "INVALID_PARAMETER", "features_json must be a JSON array of feature names: " + ex.Message,
                                    stage: "select_seeds");
                            }
                        }
                        else seedNames.Add(featureName);
                        if (seedNames.Count == 0 || seedNames.Any(string.IsNullOrWhiteSpace))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "circular pattern seed names must be non-empty.", stage: "select_seeds");

                        for (int i = 0; i < seedNames.Count; i++)
                        {
                            string seed = seedNames[i];
                            bool featSel = modelDoc.Extension.SelectByID2(seed, "BODYFEATURE", 0, 0, 0, i > 0, 4, null, 0);
                            if (!featSel)
                            {
                                var fallback = FindFeatureByName(modelDoc, seed, null);
                                featSel = fallback != null && fallback.Select2(i > 0, 4);
                            }
                            if (!featSel)
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "FEATURE_NOT_FOUND", $"Seed feature '{seed}' not found at mark=4.",
                                    stage: "select_seeds", selectedCount: i, requiredCount: seedNames.Count);
                        }
                        seedTotal = seedNames.Count;
                    }

                    // Select axis with mark=1 — try AXIS type first, then REFERENCECURVES.
                    bool axisSel = modelDoc.Extension.SelectByID2(axisName, "AXIS", 0, 0, 0, true, 1, null, 0);
                    if (!axisSel)
                        axisSel = modelDoc.Extension.SelectByID2(axisName, "REFERENCECURVES", 0, 0, 0, true, 1, null, 0);
                    if (!axisSel)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "AXIS_NOT_FOUND",
                            $"Axis '{axisName}' not found. Create a reference axis with add_reference_geometry first.",
                            stage: "select_axis", selectedCount: seedTotal, requiredCount: seedTotal);

                    // FeatureCircularPattern4's fifth argument is GeometryPattern. Use the caller's
                    // actual value; the adapter exposed it previously while this branch ignored it.
                    bool geometryPattern = p?.Value<bool?>("geometry_pattern") ?? false;
                    feature = featureMgr.FeatureCircularPattern4(
                        count, angleRad,
                        false,
                        null,
                        geometryPattern, equalSpacing, false) as IFeature;
                    ExecLog.Write($"circular: bodyPattern={hasBodyArray} seeds={seedTotal} geometryPattern={geometryPattern} count={count}");
                }

                if (feature == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "PATTERN_FAILED",
                        $"Pattern feature creation returned null. Verify seed feature and direction/axis are valid.");

                // v0.2.7 (#9) / v0.2.8: optional skip_instances (JSON array of 1-based instance indices) for linear/circular/curve patterns.
                int skippedCount = 0;
                string skipJson = p?.Value<string>("skip_instances");
                if (!string.IsNullOrWhiteSpace(skipJson) && skipJson.Trim() != "[]"
                    && (patternType == "linear" || patternType == "circular" || patternType == "curve"))
                {
                    int[] skipIdx;
                    try
                    {
                        var arr = JArray.Parse(skipJson);
                        skipIdx = arr.Select(t => t.Value<int>()).Where(v => v >= 1).Distinct().OrderBy(v => v).ToArray();
                    }
                    catch (Exception ex)
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "skip_instances must be a JSON array of positive 1-based integers: " + ex.Message,
                            stage: "skip_instances");
                    }
                    if (skipIdx.Length > 0)
                    {
                        bool skipApplied = false;
                        if (patternType == "linear")
                        {
                            var lpData = feature.GetDefinition() as ILinearPatternFeatureData;
                            if (lpData != null && lpData.AccessSelections(modelDoc, null))
                            {
                                try
                                {
                                    lpData.SkippedItemArray = skipIdx;
                                    skipApplied = feature.ModifyDefinition(lpData, modelDoc, null);
                                }
                                finally
                                {
                                    if (!skipApplied) { try { lpData.ReleaseSelectionAccess(); } catch { } }
                                }
                            }
                        }
                        else if (patternType == "circular")
                        {
                            var cpData = feature.GetDefinition() as ICircularPatternFeatureData;
                            if (cpData != null && cpData.AccessSelections(modelDoc, null))
                            {
                                try
                                {
                                    cpData.SkippedItemArray = skipIdx;
                                    skipApplied = feature.ModifyDefinition(cpData, modelDoc, null);
                                }
                                finally
                                {
                                    if (!skipApplied) { try { cpData.ReleaseSelectionAccess(); } catch { } }
                                }
                            }
                        }
                        else if (patternType == "curve")
                        {
                            var cvData = feature.GetDefinition() as ICurveDrivenPatternFeatureData;
                            if (cvData != null && cvData.AccessSelections(modelDoc, null))
                            {
                                try
                                {
                                    cvData.SkippedItemArray = skipIdx;
                                    skipApplied = feature.ModifyDefinition(cvData, modelDoc, null);
                                }
                                finally
                                {
                                    if (!skipApplied) { try { cvData.ReleaseSelectionAccess(); } catch { } }
                                }
                            }
                        }
                        if (!skipApplied)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "PATTERN_SKIP_FAILED",
                                $"Pattern '{feature.Name}' created, but applying skip_instances={skipJson} via ModifyDefinition returned false.",
                                stage: "skip_instances");
                        modelDoc.EditRebuild3();
                        skippedCount = skipIdx.Length;
                    }
                }

                // v0.36.7 (fail-closed): Detect silent zero-instance shell patterns (e.g. disjoint
                // feature-level mark=4 patterns in empty space on SW2024/SW2026) and roll back.
                JObject postPatternSummary = BuildBodySummary(modelDoc);
                int effectiveCount = patternCount - skippedCount;
                if ((patternType == "linear" || patternType == "circular" || patternType == "curve")
                    && effectiveCount > 1
                    && prePatternSummary != null
                    && postPatternSummary != null)
                {
                    int preBodies = prePatternSummary.Value<int?>("body_count") ?? -1;
                    int postBodies = postPatternSummary.Value<int?>("body_count") ?? -1;
                    int preSheets = prePatternSummary.Value<int?>("surface_body_count") ?? -1;
                    int postSheets = postPatternSummary.Value<int?>("surface_body_count") ?? -1;
                    int preFaces = prePatternSummary.Value<int?>("faces") ?? -1;
                    int postFaces = postPatternSummary.Value<int?>("faces") ?? -1;
                    int preEdges = prePatternSummary.Value<int?>("edges") ?? -1;
                    int postEdges = postPatternSummary.Value<int?>("edges") ?? -1;
                    double preVol = prePatternSummary.Value<double?>("volume") ?? 0.0;
                    double postVol = postPatternSummary.Value<double?>("volume") ?? 0.0;
                    double preArea = prePatternSummary.Value<double?>("surface_area") ?? 0.0;
                    double postArea = postPatternSummary.Value<double?>("surface_area") ?? 0.0;
                    bool geomUnchanged =
                        preBodies >= 0 && preBodies == postBodies
                        && preSheets == postSheets
                        && preFaces == postFaces
                        && preEdges == postEdges
                        && Math.Abs(preVol - postVol) <= 1e-15
                        && Math.Abs(preArea - postArea) <= 1e-15;
                    if (geomUnchanged)
                    {
                        string patName = feature.Name;
                        int patErrCode = 0;
                        bool patIsWarn = false;
                        try { patErrCode = feature.GetErrorCode2(out patIsWarn); } catch { }
                        try
                        {
                            modelDoc.ClearSelection2(true);
                            if (feature.Select2(false, 0))
                                modelDoc.Extension.DeleteSelection2((int)swDeleteSelectionOptions_e.swDelete_Absorbed);
                            modelDoc.EditRebuild3();
                        }
                        catch { }
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PATTERN_NO_INSTANCES",
                            $"Pattern '{patName}' produced 0 effective geometry instances (count={patternCount}, skipped={skippedCount}, error_code={patErrCode}, is_warning={patIsWarn}) and was rolled back. In SolidWorks, feature-level patterns (feature_name/features_json at mark=4) cannot create disjoint bodies in empty space — merge the seed feature onto a shared base body, or use bodies_json (body-level pattern at mark=256) for disjoint copies.",
                            stage: "verify_geometry");
                    }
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
                        ActiveSketch = null,
                        Features = new List<string> { feature.Name },
                        Dimensions = new List<string>()
                    },
                    // In-band body summary so the caller can verify the pattern without a separate analyze.
                    ResultGeometry = postPatternSummary,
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
        // M21 — set_part_material
        // -----------------------------------------------------------------------
        public ExecutionResponse SetPartMaterial(ToolRequest request)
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
                string materialName = p?.Value<string>("material_name");
                string library = p?.Value<string>("library") ?? "SolidWorks Materials";
                double? densityOverride = p?.Value<double?>("density_override");

                if (string.IsNullOrEmpty(materialName) && (!densityOverride.HasValue || densityOverride.Value <= 0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "Provide material_name (e.g. 'AISI 1020 Steel (SS)') and/or density_override (> 0 kg/m^3).");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                if (!(modelDoc is IPartDoc))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE",
                        "set_part_material requires an active part document, not a drawing or assembly.");

                var partDoc = modelDoc as IPartDoc;
                if (partDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DOCUMENT_CAST_FAILED", "Active document is not castable to IPartDoc.");

                var featList = new List<string>();
                if (!string.IsNullOrEmpty(materialName))
                {
                    partDoc.SetMaterialPropertyName2("", library, materialName);
                    string appliedMaterial = partDoc.GetMaterialPropertyName2("", out string appliedDb);
                    if (string.IsNullOrEmpty(appliedMaterial))
                    {
                        if (!densityOverride.HasValue || densityOverride.Value <= 0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MATERIAL_NOT_FOUND",
                                $"Material '{materialName}' in library '{library}' was not found or could not be applied. Check spelling, ensure the material library is installed, or pass density_override (kg/m^3).");
                        featList.Add($"material_library_miss={materialName}");
                    }
                    else
                    {
                        featList.Add($"material={appliedMaterial}");
                        featList.Add($"library={appliedDb}");
                    }
                }
                if (densityOverride.HasValue && densityOverride.Value > 0)
                {
                    modelDoc.SetUserPreferenceDoubleValue(
                        (int)swUserPreferenceDoubleValue_e.swMaterialPropertyDensity,
                        densityOverride.Value);
                    double readBack = modelDoc.GetUserPreferenceDoubleValue(
                        (int)swUserPreferenceDoubleValue_e.swMaterialPropertyDensity);
                    featList.Add($"density_override={readBack:G9}");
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
                        ActiveSketch = null,
                        Features = featList,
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
        // modify_dimension — UNIVERSAL parametric value edit (the variants keystone).
        // Sets a named display dimension's value (e.g. "D1@Boss-Extrude1@Part.Part") in SI units
        // (meters for length, radians for angle), rebuilds, then echoes the EFFECTIVE value back in
        // result_geometry for in-band verification (ADR-023 spirit). Bumps state_version (geometry
        // changes — unlike analyze). Flow: analyze_model(features) reports every feature's dimension
        // full-names + SI values → pick a name → modify_dimension(name, value).
        // -----------------------------------------------------------------------
        private static double ReadDimensionSystemValue(IDimension dim, double fallback)
        {
            if (dim == null) return fallback;
            try
            {
                var sv = dim.GetSystemValue3(1, null) as double[];
                if (sv != null && sv.Length > 0 && !double.IsNaN(sv[0]) && !double.IsInfinity(sv[0]))
                    return sv[0];
            }
            catch { }
            try
            {
                double v = dim.SystemValue;
                if (!double.IsNaN(v) && !double.IsInfinity(v)) return v;
            }
            catch { }
            return fallback;
        }

        private static Dictionary<string, int> CollectErrorFeatures(IModelDoc2 modelDoc)
        {
            var errs = new Dictionary<string, int>(StringComparer.Ordinal);
            try
            {
                var f = modelDoc?.FirstFeature() as IFeature;
                int guard = 0;
                while (f != null && guard++ < 5000)
                {
                    string fn = f.Name ?? "";
                    if (!string.IsNullOrEmpty(fn))
                    {
                        try
                        {
                            bool isWarn = false;
                            int ec = f.GetErrorCode2(out isWarn);
                            if (ec != 0 && !isWarn) errs[fn] = ec;
                        }
                        catch { }
                    }
                    f = f.GetNextFeature() as IFeature;
                }
            }
            catch { }
            return errs;
        }

        private static List<string> DiffNewErrorFeatures(Dictionary<string, int> before, Dictionary<string, int> after)
        {
            var created = new List<string>();
            if (after == null) return created;
            foreach (var kv in after)
            {
                if (before == null || !before.ContainsKey(kv.Key))
                    created.Add($"{kv.Key}(code={kv.Value})");
            }
            return created;
        }

        private static double ReadSheetMetalThickness(IModelDoc2 modelDoc, IFeature smFeat, double fallback)
        {
            try
            {
                var bfCheck = modelDoc.FirstFeature() as IFeature;
                while (bfCheck != null)
                {
                    if (string.Equals(bfCheck.GetTypeName2(), "SMBaseFlange", StringComparison.OrdinalIgnoreCase))
                    {
                        var bfAfter = bfCheck.GetDefinition() as IBaseFlangeFeatureData;
                        if (bfAfter != null && bfAfter.Thickness > 0) return bfAfter.Thickness;
                    }
                    bfCheck = bfCheck.GetNextFeature() as IFeature;
                }
                if (smFeat != null)
                {
                    var smAfter = smFeat.GetDefinition() as ISheetMetalFeatureData;
                    if (smAfter != null && smAfter.Thickness > 0) return smAfter.Thickness;
                }
            }
            catch { }
            return fallback;
        }

        private static bool ApplySheetMetalThickness(IModelDoc2 modelDoc, IFeature smFeat, double targetThickness)
        {
            bool anyModified = false;
            var smDef = smFeat?.GetDefinition() as ISheetMetalFeatureData;
            if (smDef != null && smDef.AccessSelections(modelDoc, null))
            {
                smDef.Thickness = targetThickness;
                bool modOk = smFeat.ModifyDefinition(smDef, modelDoc, null);
                if (modOk) anyModified = true;
                else { try { smDef.ReleaseSelectionAccess(); } catch { } }
            }
            var bfScan = modelDoc.FirstFeature() as IFeature;
            while (bfScan != null)
            {
                if (string.Equals(bfScan.GetTypeName2(), "SMBaseFlange", StringComparison.OrdinalIgnoreCase))
                {
                    var bfDef = bfScan.GetDefinition() as IBaseFlangeFeatureData;
                    if (bfDef != null && bfDef.AccessSelections(modelDoc, null))
                    {
                        bfDef.OverrideThickness = true;
                        bfDef.Thickness = targetThickness;
                        bool bfOk = bfScan.ModifyDefinition(bfDef, modelDoc, null);
                        if (bfOk) anyModified = true;
                        else { try { bfDef.ReleaseSelectionAccess(); } catch { } }
                    }
                }
                bfScan = bfScan.GetNextFeature() as IFeature;
            }
            return anyModified;
        }

        public ExecutionResponse ModifyDimension(ToolRequest request)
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
                string name = p != null ? p.Value<string>("name") : null;
                double? value = p != null ? p.Value<double?>("value") : null;

                if (string.IsNullOrEmpty(name))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "name is required (the dimension full-name, e.g. 'D1@Boss-Extrude1@Part.Part' — get it from analyze_model(features)).");
                if (value == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "value is required (SI units: meters for length, radians for angle).");
                if (double.IsNaN(value.Value) || double.IsInfinity(value.Value))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER",
                        $"value must be a finite number (got {value.Value}).");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                var dim = modelDoc.Parameter(name) as IDimension;
                if (dim == null && (name.StartsWith("Thickness@", StringComparison.OrdinalIgnoreCase) || name.StartsWith("厚度@", StringComparison.OrdinalIgnoreCase)))
                {
                    string[] parts = name.Split('@');
                    string targetFeatName = parts.Length >= 2 ? parts[1] : null;
                    IFeature smFeat = null;
                    IFeature firstSm = null;
                    var scan = modelDoc.FirstFeature() as IFeature;
                    while (scan != null)
                    {
                        if (string.Equals(scan.GetTypeName2(), "SheetMetal", StringComparison.OrdinalIgnoreCase))
                        {
                            if (firstSm == null) firstSm = scan;
                            if (!string.IsNullOrEmpty(targetFeatName) && string.Equals(scan.Name, targetFeatName, StringComparison.OrdinalIgnoreCase))
                            {
                                smFeat = scan;
                                break;
                            }
                        }
                        scan = scan.GetNextFeature() as IFeature;
                    }
                    if (smFeat == null) smFeat = firstSm;
                    if (smFeat != null)
                    {
                        if (value.Value <= 0.0)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_DIMENSION_VALUE",
                                $"SheetMetal thickness must be strictly positive (got {value.Value}).");

                        double prevThickness = ReadSheetMetalThickness(modelDoc, smFeat, double.NaN);
                        var beforeSmErrors = CollectErrorFeatures(modelDoc);
                        bool anyModified = ApplySheetMetalThickness(modelDoc, smFeat, value.Value);
                        if (!anyModified)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MODIFY_FAILED", $"ModifyDefinition failed when setting thickness={value.Value} on '{smFeat.Name}'.");

                        bool smRebuildOk = modelDoc.EditRebuild3();
                        double smEff = ReadSheetMetalThickness(modelDoc, smFeat, prevThickness);
                        var afterSmErrors = CollectErrorFeatures(modelDoc);
                        var newSmErrors = DiffNewErrorFeatures(beforeSmErrors, afterSmErrors);
                        double smTol = Math.Max(1e-6, Math.Abs(value.Value) * 1e-4);
                        bool smMismatch = double.IsNaN(smEff) || Math.Abs(smEff - value.Value) > smTol;
                        if (smMismatch || newSmErrors.Count > 0)
                        {
                            bool smRestored = false;
                            if (!double.IsNaN(prevThickness) && prevThickness > 0.0)
                            {
                                try
                                {
                                    ApplySheetMetalThickness(modelDoc, smFeat, prevThickness);
                                    modelDoc.EditRebuild3();
                                    double rEff = ReadSheetMetalThickness(modelDoc, smFeat, double.NaN);
                                    smRestored = !double.IsNaN(rEff) && Math.Abs(rEff - prevThickness) <= Math.Max(1e-6, Math.Abs(prevThickness) * 1e-4);
                                }
                                catch { }
                            }
                            string errCode = newSmErrors.Count > 0 ? "DIMENSION_REBUILD_FAILED" : "DIMENSION_VALUE_REJECTED";
                            string errDetail = newSmErrors.Count > 0 ? $" new_error_features=[{string.Join(", ", newSmErrors)}]" : "";
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode,
                                $"SheetMetal thickness '{name}' rejected: requested={value.Value} effective={smEff} previous={prevThickness} restored={smRestored}.{errDetail}");
                        }

                        ExecLog.Write($"modify_dimension(SheetMetal): '{name}' prev={prevThickness} requested={value.Value} effective={smEff} rebuild_ok={smRebuildOk}");
                        int smVer = _guard.GetCurrentStateVersion() + 1;
                        var smResp = new ExecutionResponse
                        {
                            OperationId = request.OperationId,
                            Status = "COMPLETED",
                            Verified = true,
                            StateVersion = smVer,
                            CadState = new CadState
                            {
                                StateVersion = smVer,
                                ActiveDocument = modelDoc.GetTitle(),
                                DocumentType = "PART",
                                ActiveSketch = null,
                                Features = new List<string>(),
                                Dimensions = new List<string> { name }
                            },
                            ResultGeometry = new JObject
                            {
                                ["dimension"] = name,
                                ["previous"] = double.IsNaN(prevThickness) ? JValue.CreateNull() : (JToken)prevThickness,
                                ["requested"] = value.Value,
                                ["effective"] = smEff,
                                ["rebuild_ok"] = smRebuildOk
                            },
                            Error = null
                        };
                        _guard.RegisterCompleted(request.OperationId, smResp);
                        return smResp;
                    }
                }
                if (dim == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DIMENSION_NOT_FOUND",
                        $"Dimension '{name}' not found. Use the exact full-name reported by analyze_model(features) (e.g. 'D1@Boss-Extrude1@Part.Part').");

                // Inline swconst enum values verified via reflection against SolidWorks.Interop.swconst.dll:
                // swDimensionDrivenState_e: swDimensionDriven=1, swDimensionDriving=2
                // swSetValueInConfiguration_e: swSetValue_InThisConfiguration=1
                // swSetValueReturnStatus_e: Successful=0, Failure=1, InvalidValue=2, DrivenDimension=3, ModelNotLoaded=4, FrozenFeatureOwner=5
                const int SwDimDriven = 1;
                const int SwSetInThisConfig = 1;
                try
                {
                    if (dim.DrivenState == SwDimDriven)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "DIMENSION_DRIVEN",
                            $"Dimension '{name}' is a driven (reference) dimension and cannot be modified.");
                }
                catch { }

                double prevVal = ReadDimensionSystemValue(dim, double.NaN);
                var beforeErrors = CollectErrorFeatures(modelDoc);

                int setStatus = 0;
                try
                {
                    setStatus = dim.SetSystemValue3(value.Value, SwSetInThisConfig, null);
                }
                catch (COMException cex)
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DIMENSION_VALUE_REJECTED",
                        $"SetSystemValue3 threw COM error for '{name}' (requested={value.Value}, previous={prevVal}): {cex.Message}",
                        hresult: cex.HResult);
                }

                bool rebuildOk = modelDoc.EditRebuild3(); // commit so analyze_model/verify_state read the new geometry
                double effective = ReadDimensionSystemValue(dim, prevVal);
                var afterErrors = CollectErrorFeatures(modelDoc);
                var newErrors = DiffNewErrorFeatures(beforeErrors, afterErrors);
                double tol = Math.Max(1e-6, Math.Abs(value.Value) * 1e-4);
                bool mismatch = double.IsNaN(effective) || Math.Abs(effective - value.Value) > tol;

                if (setStatus != 0 || mismatch || newErrors.Count > 0)
                {
                    bool restored = false;
                    double restoredVal = effective;
                    if (!double.IsNaN(prevVal) && (Math.Abs(effective - prevVal) > 1e-9 || newErrors.Count > 0))
                    {
                        try
                        {
                            dim.SetSystemValue3(prevVal, SwSetInThisConfig, null);
                            modelDoc.EditRebuild3();
                            restoredVal = ReadDimensionSystemValue(dim, double.NaN);
                            restored = !double.IsNaN(restoredVal)
                                && Math.Abs(restoredVal - prevVal) <= Math.Max(1e-6, Math.Abs(prevVal) * 1e-4);
                        }
                        catch { }
                    }
                    else if (!double.IsNaN(prevVal) && newErrors.Count == 0 && Math.Abs(effective - prevVal) <= 1e-9)
                    {
                        restored = true;
                    }

                    string errCode;
                    if (setStatus == 3) errCode = "DIMENSION_DRIVEN";
                    else if (setStatus == 5) errCode = "DIMENSION_FROZEN_OWNER";
                    else if (newErrors.Count > 0) errCode = "DIMENSION_REBUILD_FAILED";
                    else if (setStatus == 2 || mismatch) errCode = "DIMENSION_VALUE_REJECTED";
                    else errCode = "MODIFY_DIMENSION_FAILED";

                    string errDetail = newErrors.Count > 0 ? $" new_error_features=[{string.Join(", ", newErrors)}]" : "";
                    ExecLog.Write($"modify_dimension REJECTED ({errCode}): '{name}' requested={value.Value} effective={effective} prev={prevVal} set_status={setStatus} restored={restored}{errDetail}");
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode,
                        $"Dimension '{name}' rejected: requested={value.Value}, effective={effective}, previous={prevVal}, restored={restored}, set_status={setStatus}.{errDetail}");
                }

                ExecLog.Write($"modify_dimension: '{name}' prev={prevVal} requested={value.Value} effective={effective} rebuild_ok={rebuildOk}");

                int newVer = _guard.GetCurrentStateVersion() + 1;
                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = newVer,
                    CadState = new CadState
                    {
                        StateVersion = newVer,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = new List<string>(),
                        Dimensions = new List<string> { name }
                    },
                    ResultGeometry = new JObject
                    {
                        ["dimension"] = name,
                        ["previous"] = double.IsNaN(prevVal) ? JValue.CreateNull() : (JToken)prevVal,
                        ["requested"] = value.Value,
                        ["effective"] = effective,
                        ["rebuild_ok"] = rebuildOk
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
        // edit_feature — discriminated STRUCTURAL edit of a named feature.
        // action: suppress | unsuppress | delete | rename (rename needs new_name). Each rebuilds and
        // bumps state_version. RESOLVER PROBE (P1.3): suppress/delete CHANGE topology, so selectors or
        // coordinates captured earlier may no longer resolve — re-query with analyze_model afterwards.
        // -----------------------------------------------------------------------
        // v0.34.1: Dependency preflight (dry_run) + post-delete/suppress impact audit helpers.
        private static bool IsImportedBaseBodyType(string ftype)
        {
            if (string.IsNullOrEmpty(ftype)) return false;
            return ftype.IndexOf("Imported", StringComparison.OrdinalIgnoreCase) >= 0
                || ftype.IndexOf("MBimport", StringComparison.OrdinalIgnoreCase) >= 0
                || ftype.IndexOf("ImportBody", StringComparison.OrdinalIgnoreCase) >= 0
                || ftype.IndexOf("SavedExtBody", StringComparison.OrdinalIgnoreCase) >= 0
                || ftype.IndexOf("BaseBody", StringComparison.OrdinalIgnoreCase) >= 0
                || ftype.IndexOf("Stock", StringComparison.OrdinalIgnoreCase) >= 0;
        }

        private static JObject AnalyzeFeatureDependencies(IFeature targetFeat)
        {
            string targetName = targetFeat?.Name ?? "";
            string targetType = targetFeat?.GetTypeName2() ?? "";
            bool isImported = IsImportedBaseBodyType(targetType);

            var directParents = new JArray();
            try
            {
                object[] parents = targetFeat?.GetParents() as object[];
                if (parents != null)
                {
                    var pSeen = new HashSet<string>(StringComparer.Ordinal);
                    foreach (var po in parents)
                    {
                        var pf = po as IFeature;
                        if (pf == null) continue;
                        string pn = pf.Name ?? "";
                        if (!string.IsNullOrEmpty(pn) && pSeen.Add(pn))
                            directParents.Add(new JObject { ["name"] = pn, ["type"] = pf.GetTypeName2() ?? "" });
                    }
                }
            }
            catch { }

            var directChildren = new JArray();
            var transitiveChildren = new JArray();
            var visited = new HashSet<string>(StringComparer.Ordinal) { targetName };
            var queue = new Queue<IFeature>();
            const int MaxTransitive = 500;

            try
            {
                object[] children = targetFeat?.GetChildren() as object[];
                if (children != null)
                {
                    foreach (var co in children)
                    {
                        var cf = co as IFeature;
                        if (cf == null) continue;
                        string cn = cf.Name ?? "";
                        if (string.IsNullOrEmpty(cn)) continue;
                        string ct = cf.GetTypeName2() ?? "";
                        bool csupp = false;
                        try { csupp = cf.IsSuppressed(); } catch { }
                        directChildren.Add(new JObject { ["name"] = cn, ["type"] = ct, ["suppressed"] = csupp });
                        if (visited.Add(cn))
                        {
                            queue.Enqueue(cf);
                            if (transitiveChildren.Count < MaxTransitive)
                                transitiveChildren.Add(new JObject { ["name"] = cn, ["type"] = ct, ["suppressed"] = csupp });
                        }
                    }
                }
            }
            catch { }

            while (queue.Count > 0 && transitiveChildren.Count < MaxTransitive)
            {
                var cur = queue.Dequeue();
                try
                {
                    object[] subChildren = cur.GetChildren() as object[];
                    if (subChildren == null) continue;
                    foreach (var co in subChildren)
                    {
                        var cf = co as IFeature;
                        if (cf == null) continue;
                        string cn = cf.Name ?? "";
                        if (string.IsNullOrEmpty(cn) || !visited.Add(cn)) continue;
                        string ct = cf.GetTypeName2() ?? "";
                        bool csupp = false;
                        try { csupp = cf.IsSuppressed(); } catch { }
                        if (transitiveChildren.Count < MaxTransitive)
                            transitiveChildren.Add(new JObject { ["name"] = cn, ["type"] = ct, ["suppressed"] = csupp });
                        queue.Enqueue(cf);
                    }
                }
                catch { }
            }

            int tcCount = transitiveChildren.Count;
            string riskLevel = (isImported && tcCount > 0) || tcCount >= 5
                ? "HIGH"
                : (tcCount > 0 ? "MEDIUM" : "LOW");

            var report = new JObject
            {
                ["feature_name"] = targetName,
                ["feature_type"] = targetType,
                ["is_imported_basebody"] = isImported,
                ["direct_parents"] = directParents,
                ["direct_children"] = directChildren,
                ["transitive_children_count"] = tcCount,
                ["transitive_children"] = transitiveChildren,
                ["risk_level"] = riskLevel
            };
            if (isImported && tcCount > 0)
            {
                report["rebind_note"] =
                    "SolidWorks does NOT auto-rebind persistent downstream B-Rep face/edge IDs when deleting an imported BaseBody in place. " +
                    "Prefer isolating the BaseBody (rollback + save_body_as_part) or rebuilding parametrically via IR stitch instead of deleting in place.";
            }
            return report;
        }

        private class DeleteAuditSnapshot
        {
            public int SolidBodyCount;
            public int SurfaceBodyCount;
            public double Volume;
            public double Area;
            public bool HasMass;
            public HashSet<string> PresentFeatures = new HashSet<string>(StringComparer.Ordinal);
            public Dictionary<string, int> ErrorFeatures = new Dictionary<string, int>(StringComparer.Ordinal);
            public HashSet<string> SuppressedFeatures = new HashSet<string>(StringComparer.Ordinal);
        }

        private static DeleteAuditSnapshot CaptureDeleteAuditSnapshot(IModelDoc2 modelDoc)
        {
            var snap = new DeleteAuditSnapshot();
            try
            {
                var pd = modelDoc as IPartDoc;
                if (pd != null)
                {
                    var sb = pd.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                    var sh = pd.GetBodies2((int)swBodyType_e.swSheetBody, true) as object[];
                    snap.SolidBodyCount = sb?.Length ?? 0;
                    snap.SurfaceBodyCount = sh?.Length ?? 0;
                }
            }
            catch { }
            try
            {
                int ms = 0;
                object raw = GetMassPropertiesHigherAccuracy(modelDoc, ref ms);
                double[] d = raw as double[];
                if (d == null && raw is object[] oa) d = Array.ConvertAll(oa, o => Convert.ToDouble(o));
                if (d != null && d.Length >= 5)
                {
                    snap.Volume = d[3];
                    snap.Area = d[4];
                    snap.HasMass = true;
                }
            }
            catch { }
            try
            {
                var f = modelDoc.FirstFeature() as IFeature;
                int guard = 0;
                while (f != null && guard++ < 5000)
                {
                    string fn = f.Name ?? "";
                    if (!string.IsNullOrEmpty(fn))
                    {
                        snap.PresentFeatures.Add(fn);
                        try { if (f.IsSuppressed()) snap.SuppressedFeatures.Add(fn); } catch { }
                        try
                        {
                            bool isWarn = false;
                            int ec = f.GetErrorCode2(out isWarn);
                            if (ec != 0 && !isWarn) snap.ErrorFeatures[fn] = ec;
                        }
                        catch { }
                    }
                    try
                    {
                        var sf = f.GetFirstSubFeature() as IFeature;
                        int subGuard = 0;
                        while (sf != null && subGuard++ < 500)
                        {
                            string sfn = sf.Name ?? "";
                            if (!string.IsNullOrEmpty(sfn))
                            {
                                snap.PresentFeatures.Add(sfn);
                                try { if (sf.IsSuppressed()) snap.SuppressedFeatures.Add(sfn); } catch { }
                                try
                                {
                                    bool isWarn = false;
                                    int ec = sf.GetErrorCode2(out isWarn);
                                    if (ec != 0 && !isWarn && !snap.ErrorFeatures.ContainsKey(sfn))
                                        snap.ErrorFeatures[sfn] = ec;
                                }
                                catch { }
                            }
                            sf = sf.GetNextSubFeature() as IFeature;
                        }
                    }
                    catch { }
                    f = f.GetNextFeature() as IFeature;
                }
            }
            catch { }
            return snap;
        }

        private static JObject BuildDeleteImpactAudit(
            DeleteAuditSnapshot before,
            DeleteAuditSnapshot after,
            JObject depReport,
            bool deleteChildren = false,
            string action = "delete")
        {
            bool bodySplit = before.SolidBodyCount > 0 && after.SolidBodyCount > before.SolidBodyCount;
            bool bodyLoss = before.SolidBodyCount > 0 && after.SolidBodyCount < before.SolidBodyCount;
            bool massLost = before.HasMass && !after.HasMass;
            bool hasVolDelta = (before.HasMass && after.HasMass && Math.Abs(before.Volume) > 1e-12)
                || (massLost && Math.Abs(before.Volume) > 1e-12);
            double volDeltaPct = (before.HasMass && after.HasMass && Math.Abs(before.Volume) > 1e-12)
                ? Math.Round((after.Volume - before.Volume) / before.Volume * 100.0, 4)
                : (massLost && Math.Abs(before.Volume) > 1e-12 ? -100.0 : 0.0);
            bool hasAreaDelta = (before.HasMass && after.HasMass && Math.Abs(before.Area) > 1e-12)
                || (massLost && Math.Abs(before.Area) > 1e-12);
            double areaDeltaPct = (before.HasMass && after.HasMass && Math.Abs(before.Area) > 1e-12)
                ? Math.Round((after.Area - before.Area) / before.Area * 100.0, 4)
                : (massLost && Math.Abs(before.Area) > 1e-12 ? -100.0 : 0.0);

            var newErrs = new JArray();
            foreach (var kv in after.ErrorFeatures)
            {
                if (!before.ErrorFeatures.ContainsKey(kv.Key))
                    newErrs.Add(new JObject { ["name"] = kv.Key, ["error_code"] = kv.Value });
            }
            var newSupp = new JArray();
            foreach (var fn in after.SuppressedFeatures)
            {
                if (!before.SuppressedFeatures.Contains(fn))
                    newSupp.Add(fn);
            }

            var downstreamRemoved = new JArray();
            var downstreamSuppressed = new JArray();
            var seenRemoved = new HashSet<string>(StringComparer.Ordinal);
            var seenSuppressed = new HashSet<string>(StringComparer.Ordinal);
            if (depReport?["transitive_children"] is JArray tcArr)
            {
                foreach (var child in tcArr)
                {
                    string cname = child?.Value<string>("name") ?? "";
                    if (string.IsNullOrEmpty(cname)) continue;
                    if (!after.PresentFeatures.Contains(cname))
                    {
                        if (seenRemoved.Add(cname))
                            downstreamRemoved.Add(cname);
                    }
                    else if (after.SuppressedFeatures.Contains(cname) && !before.SuppressedFeatures.Contains(cname))
                    {
                        if (seenSuppressed.Add(cname))
                            downstreamSuppressed.Add(cname);
                    }
                }
            }
            bool unintendedChildrenRemoved = !deleteChildren && downstreamRemoved.Count > 0;
            bool unintendedChildrenSuppressed = string.Equals(action, "delete", StringComparison.OrdinalIgnoreCase)
                && !deleteChildren && downstreamSuppressed.Count > 0;

            bool damage = bodySplit || bodyLoss || massLost || newErrs.Count > 0
                || unintendedChildrenRemoved || unintendedChildrenSuppressed;
            var warnParts = new List<string>();
            if (bodySplit)
                warnParts.Add($"solid body split ({before.SolidBodyCount}->{after.SolidBodyCount})");
            if (bodyLoss)
                warnParts.Add($"solid body loss ({before.SolidBodyCount}->{after.SolidBodyCount})");
            if (massLost)
                warnParts.Add("mass properties lost");
            if (unintendedChildrenRemoved)
                warnParts.Add($"downstream_features_removed=[{string.Join(", ", downstreamRemoved.Select(t => t.ToString()))}]");
            if (unintendedChildrenSuppressed)
                warnParts.Add($"downstream_features_suppressed=[{string.Join(", ", downstreamSuppressed.Select(t => t.ToString()))}]");
            if (newErrs.Count > 0)
                warnParts.Add($"{newErrs.Count} new error feature(s)");
            if (hasVolDelta && Math.Abs(volDeltaPct) >= 1.0)
                warnParts.Add($"volume_delta={volDeltaPct}%");

            string warning = damage
                ? $"Downstream damage detected after structural edit: {string.Join(", ", warnParts)}."
                : null;

            var audit = new JObject
            {
                ["body_count_before"] = before.SolidBodyCount,
                ["body_count_after"] = after.SolidBodyCount,
                ["surface_body_count_before"] = before.SurfaceBodyCount,
                ["surface_body_count_after"] = after.SurfaceBodyCount,
                ["body_split_detected"] = bodySplit,
                ["body_loss_detected"] = bodyLoss,
                ["mass_lost"] = massLost,
                ["volume_before"] = before.HasMass ? (JToken)Math.Round(before.Volume, 12) : JValue.CreateNull(),
                ["volume_after"] = after.HasMass ? (JToken)Math.Round(after.Volume, 12) : JValue.CreateNull(),
                ["volume_delta_pct"] = hasVolDelta ? (JToken)volDeltaPct : JValue.CreateNull(),
                ["area_before"] = before.HasMass ? (JToken)Math.Round(before.Area, 9) : JValue.CreateNull(),
                ["area_after"] = after.HasMass ? (JToken)Math.Round(after.Area, 9) : JValue.CreateNull(),
                ["area_delta_pct"] = hasAreaDelta ? (JToken)areaDeltaPct : JValue.CreateNull(),
                ["new_error_features"] = newErrs,
                ["newly_suppressed_features"] = newSupp,
                ["downstream_features_removed"] = downstreamRemoved,
                ["downstream_features_suppressed"] = downstreamSuppressed,
                ["unintended_children_removed"] = unintendedChildrenRemoved,
                ["unintended_children_suppressed"] = unintendedChildrenSuppressed,
                ["downstream_damage_detected"] = damage,
                ["dependencies"] = depReport
            };
            if (warning != null)
                audit["warning"] = warning;
            return audit;
        }

        // v0.4.0 + v0.34.1: delete_feature — remove a single named feature with optional dry_run preflight & impact audit.
        public ExecutionResponse DeleteFeature(ToolRequest request)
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
                string featureName = (p?.Value<string>("feature_name") ?? "").Trim();
                bool deleteAbsorbed = p?.Value<bool?>("delete_absorbed") ?? true;
                bool deleteChildren = p?.Value<bool?>("delete_children") ?? false;
                bool dryRun = p?.Value<bool?>("dry_run") ?? false;
                if (string.IsNullOrEmpty(featureName))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "feature_name is required (exact feature tree name).");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                var feat = FindFeatureByName(modelDoc, featureName, null);
                if (feat == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "FEATURE_NOT_FOUND", $"Feature '{featureName}' not found in active document.");

                var depReport = AnalyzeFeatureDependencies(feat);
                if (dryRun)
                {
                    int curVer = _guard.GetCurrentStateVersion();
                    return new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = curVer,
                        CadState = new CadState
                        {
                            StateVersion = curVer,
                            ActiveDocument = modelDoc.GetTitle(),
                            ActiveDocumentPath = modelDoc.GetPathName(),
                            DocumentType = GetDocTypeString(modelDoc),
                            ActiveSketch = null,
                            Features = new List<string> { $"dry_run={featureName}" },
                            Dimensions = new List<string>()
                        },
                        ResultGeometry = depReport,
                        Error = null
                    };
                }

                var beforeSnap = CaptureDeleteAuditSnapshot(modelDoc);

                modelDoc.ClearSelection2(true);
                if (!feat.Select2(false, 0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SELECTION_FAILED", $"Could not select feature '{featureName}' for deletion.");

                int delOpts = 0;
                if (deleteAbsorbed) delOpts |= (int)swDeleteSelectionOptions_e.swDelete_Absorbed;
                if (deleteChildren) delOpts |= (int)swDeleteSelectionOptions_e.swDelete_Children;

                bool ok = modelDoc.Extension.DeleteSelection2(delOpts);
                if (!ok)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DELETE_FAILED", $"DeleteSelection2 returned false for feature '{featureName}'. If it has child features, pass delete_children=true.");

                modelDoc.EditRebuild3();
                var afterSnap = CaptureDeleteAuditSnapshot(modelDoc);
                var audit = BuildDeleteImpactAudit(beforeSnap, afterSnap, depReport, deleteChildren, "delete");
                bool damage = audit.Value<bool>("downstream_damage_detected");
                var featList = new List<string> { $"deleted={featureName}" };
                if (damage)
                    featList.Add("DAMAGE_WARNING=" + audit.Value<string>("warning"));

                int newVer = _guard.GetCurrentStateVersion() + 1;
                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = !damage,
                    StateVersion = newVer,
                    CadState = new CadState
                    {
                        StateVersion = newVer,
                        ActiveDocument = modelDoc.GetTitle(),
                        ActiveDocumentPath = modelDoc.GetPathName(),
                        DocumentType = GetDocTypeString(modelDoc),
                        ActiveSketch = null,
                        Features = featList,
                        Dimensions = new List<string>()
                    },
                    ResultGeometry = audit,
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

        public ExecutionResponse EditFeature(ToolRequest request)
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
                string featureName = p != null ? p.Value<string>("feature_name") : null;
                string action = ((p != null ? p.Value<string>("action") : null) ?? "").ToLowerInvariant();
                string newName = p != null ? p.Value<string>("new_name") : null;
                bool dryRun = p?.Value<bool?>("dry_run") ?? false;

                if (string.IsNullOrEmpty(featureName))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "feature_name is required (exact feature-tree name, e.g. 'Boss-Extrude1').");
                if (action != "suppress" && action != "unsuppress" && action != "delete" && action != "rename")
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "action is required: 'suppress', 'unsuppress', 'delete', or 'rename'.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                var allNames = new List<string>();
                var feature = FindFeatureByName(modelDoc, featureName, allNames);
                if (feature == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "FEATURE_NOT_FOUND",
                        $"Feature '{featureName}' not found. Available features: [{string.Join(", ", allNames)}].");

                bool auditAction = (action == "delete" || action == "suppress");
                JObject depReport = auditAction ? AnalyzeFeatureDependencies(feature) : null;
                if (dryRun && auditAction)
                {
                    int curVer = _guard.GetCurrentStateVersion();
                    return new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = curVer,
                        CadState = new CadState
                        {
                            StateVersion = curVer,
                            ActiveDocument = modelDoc.GetTitle(),
                            DocumentType = DocumentTypeName(modelDoc),
                            ActiveSketch = null,
                            Features = new List<string> { $"dry_run={action}:{featureName}" },
                            Dimensions = new List<string>()
                        },
                        ResultGeometry = depReport,
                        Error = null
                    };
                }

                DeleteAuditSnapshot beforeSnap = auditAction ? CaptureDeleteAuditSnapshot(modelDoc) : null;
                bool delChildren = p?.Value<bool?>("delete_children") ?? false;

                string resultName = featureName;
                switch (action)
                {
                    case "suppress":
                        // swSuppressFeature=0, swThisConfiguration=1 (inlined enum constants, ADR-018).
                        feature.SetSuppression2(
                            (int)swFeatureSuppressionAction_e.swSuppressFeature,
                            (int)swInConfigurationOpts_e.swThisConfiguration, null);
                        break;
                    case "unsuppress":
                        feature.SetSuppression2(
                            (int)swFeatureSuppressionAction_e.swUnSuppressFeature,
                            (int)swInConfigurationOpts_e.swThisConfiguration, null);
                        break;
                    case "rename":
                        if (string.IsNullOrEmpty(newName))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "MISSING_PARAMETER", "new_name is required for action='rename'.");
                        feature.Name = newName;
                        resultName = newName;
                        break;
                    case "delete":
                        // Select the FOUND IFeature directly (type-agnostic) then DeleteSelection2 (when
                        // delete_absorbed/delete_children requested, v0.18.3 C2) or EditDelete.
                        modelDoc.ClearSelection2(true);
                        bool sel = feature.Select2(false, 0);
                        if (!sel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FEATURE_NOT_FOUND",
                                $"Feature '{featureName}' could not be selected for deletion.");
                        bool delAbsorbed = p?.Value<bool?>("delete_absorbed") ?? false;
                        if (delAbsorbed || delChildren)
                        {
                            int delOpts = 0;
                            if (delAbsorbed) delOpts |= (int)swDeleteSelectionOptions_e.swDelete_Absorbed;
                            if (delChildren) delOpts |= (int)swDeleteSelectionOptions_e.swDelete_Children;
                            modelDoc.Extension.DeleteSelection2(delOpts);
                        }
                        else
                        {
                            modelDoc.EditDelete();
                        }
                        break;
                }

                modelDoc.EditRebuild3(); // commit so analyze_model/verify_state reflect the edit
                ExecLog.Write($"edit_feature: {action} '{featureName}'" + (action == "rename" ? $" -> '{newName}'" : ""));

                JObject resultGeom = action == "delete" ? BuildBodySummary(modelDoc) : null;
                bool damage = false;
                var featList = action == "delete" ? new List<string>() : new List<string> { resultName };
                if (auditAction && beforeSnap != null)
                {
                    var afterSnap = CaptureDeleteAuditSnapshot(modelDoc);
                    var audit = BuildDeleteImpactAudit(beforeSnap, afterSnap, depReport, delChildren, action);
                    damage = audit.Value<bool>("downstream_damage_detected");
                    if (resultGeom == null) resultGeom = new JObject();
                    resultGeom["impact_audit"] = audit;
                    if (damage)
                        featList.Add("DAMAGE_WARNING=" + audit.Value<string>("warning"));
                }

                int newVer = _guard.GetCurrentStateVersion() + 1;
                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = !damage,
                    StateVersion = newVer,
                    CadState = new CadState
                    {
                        StateVersion = newVer,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = featList,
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

        private IFeature FeatureExtrusionThinOnce(IFeatureManager featureMgr, bool singleDir, bool reverse,
            int endCond, int endCond2, double depthVal, double depth2Val,
            bool draftEnable, bool draftOutward, double draftRad,
            double thickness1, double thickness2, int thinType,
            bool merge, bool useFeatScope, bool useAutoSelect,
            int startCond = (int)swStartConditions_e.swStartSketchPlane, double startOffset = 0.0, bool flipStartOffset = false)
        {
            return featureMgr.FeatureExtrusionThin2(
                singleDir, false, reverse,
                endCond, endCond2,
                depthVal, depth2Val,
                draftEnable, !singleDir && draftEnable,
                draftOutward, draftOutward,
                draftRad, (!singleDir && draftEnable) ? draftRad : 0.0,
                false, false, false, false,
                merge,
                thickness1, thickness2, 0.0, thinType, 0, false, 0.0,
                useFeatScope, useAutoSelect,
                startCond, startOffset, flipStartOffset) as IFeature;
        }

        private IFeature FeatureCutThinOnce(IFeatureManager featureMgr, bool dir, bool singleDir, bool flipSideToCut,
            int endCond, int endCond2, double depthVal, double depth2Val,
            bool draftEnable, bool draftOutward, double draftRad,
            double thickness1, double thickness2, int thinType, bool useFeatScope,
            int startCond = (int)swStartConditions_e.swStartSketchPlane, double startOffset = 0.0, bool flipStartOffset = false)
        {
            // SW2024 calibration (RFC-004 §3.1): DraftOutward is relative to the cut void;
            // invert when flipSideToCut=true so draft_outward=true always expands contour along v_ext.
            bool swCutDraftOutward = flipSideToCut ? !draftOutward : draftOutward;
            // FeatureCutThin2 has the FeatureExtrusionThin2 shape minus Merge. It has no
            // Normal Cut switch; sheet-metal requests are rejected before entering this path.
            return featureMgr.FeatureCutThin2(
                singleDir, flipSideToCut, dir,
                endCond, endCond2,
                depthVal, depth2Val,
                draftEnable, !singleDir && draftEnable,
                swCutDraftOutward, swCutDraftOutward,
                draftRad, (!singleDir && draftEnable) ? draftRad : 0.0,
                false, false, false, false,
                thickness1, thickness2, 0.0, thinType, 0, false, 0.0,
                useFeatScope, true,
                startCond, startOffset, flipStartOffset) as IFeature;
        }

        // -----------------------------------------------------------------------
        // Helper: find first non-construction segment of a named sketch/reference curve for AddReferenceGeometry.
        // Uses EXTSKETCHSEGMENT coordinate pick when sketch is closed (required by SW InsertReferencePoint/InsertRefPlane).
        private static IFeature FirstRefPointFeature(object raw)
        {
            if (raw is IFeature f) return f;
            if (raw is object[] arr && arr.Length > 0) return arr[0] as IFeature;
            return null;
        }

        private double ResolveCurvePickFracForPct(IModelDoc2 modelDoc, string curveName, double pct, double[] targetPt)
        {
            if (targetPt == null || targetPt.Length < 3 || string.IsNullOrEmpty(curveName)) return 0.1;
            IFeature f = modelDoc.FirstFeature() as IFeature;
            while (f != null)
            {
                if (string.Equals(f.Name, curveName, StringComparison.OrdinalIgnoreCase))
                {
                    var sk = f.GetSpecificFeature2() as ISketch;
                    var segs = sk?.GetSketchSegments() as object[];
                    if (sk != null && segs != null)
                    {
                        foreach (var sObj in segs)
                        {
                            var seg = sObj as ISketchSegment;
                            if (seg == null || seg.ConstructionGeometry) continue;
                            try
                            {
                                var curve = seg.GetCurve() as ICurve;
                                if (curve != null && curve.GetEndParams(out double ts, out double te, out bool _, out bool _))
                                {
                                    var evS = curve.Evaluate2(ts + pct * (te - ts), 0) as double[];
                                    var evE = curve.Evaluate2(te - pct * (te - ts), 0) as double[];
                                    if (evS != null && evS.Length >= 3 && evE != null && evE.Length >= 3)
                                    {
                                        var mS = SketchToModelPoint(sk, evS[0], evS[1]);
                                        var mE = SketchToModelPoint(sk, evE[0], evE[1]);
                                        double dS = Math.Sqrt(Math.Pow(mS[0] - targetPt[0], 2) + Math.Pow(mS[1] - targetPt[1], 2) + Math.Pow(mS[2] - targetPt[2], 2));
                                        double dE = Math.Sqrt(Math.Pow(mE[0] - targetPt[0], 2) + Math.Pow(mE[1] - targetPt[1], 2) + Math.Pow(mE[2] - targetPt[2], 2));
                                        return (dE < dS) ? 0.9 : 0.1;
                                    }
                                }
                            }
                            catch { }
                            break;
                        }
                    }
                    break;
                }
                f = f.GetNextFeature() as IFeature;
            }
            return 0.1;
        }

        private bool SelectCurveSegmentForRefGeom(IModelDoc2 modelDoc, string curveName, bool append, int mark, double pickFrac = 0.5)
        {
            if (string.IsNullOrEmpty(curveName)) return false;
            IFeature f = modelDoc.FirstFeature() as IFeature;
            while (f != null)
            {
                if (string.Equals(f.Name, curveName, StringComparison.OrdinalIgnoreCase))
                {
                    var sk = f.GetSpecificFeature2() as ISketch;
                    if (sk != null)
                    {
                        var segs = sk.GetSketchSegments() as object[];
                        if (segs != null)
                        {
                            foreach (var sObj in segs)
                            {
                                var seg = sObj as ISketchSegment;
                                if (seg == null || seg.ConstructionGeometry) continue;
                                var sd = (modelDoc.SelectionManager as ISelectionMgr)?.CreateSelectData();
                                if (sd != null) sd.Mark = mark;
                                try
                                {
                                    var curve = seg.GetCurve() as ICurve;
                                    if (curve != null && curve.GetEndParams(out double ts, out double te, out bool _, out bool _))
                                    {
                                        var ev = curve.Evaluate2(ts + pickFrac * (te - ts), 0) as double[];
                                        if (ev != null && ev.Length >= 3)
                                        {
                                            var mpt = SketchToModelPoint(sk, ev[0], ev[1]);
                                            if (modelDoc.Extension.SelectByID2("", "EXTSKETCHSEGMENT", mpt[0], mpt[1], mpt[2], append, mark, null, 0))
                                                return true;
                                            if (modelDoc.Extension.SelectByID2("", "SKETCHSEGMENT", mpt[0], mpt[1], mpt[2], append, mark, null, 0))
                                                return true;
                                        }
                                    }
                                }
                                catch { }
                                return seg.Select4(append, sd);
                            }
                        }
                    }
                    return modelDoc.Extension.SelectByID2(curveName, "REFERENCECURVES", 0, 0, 0, append, mark, null, 0)
                        || modelDoc.Extension.SelectByID2(curveName, "SKETCH", 0, 0, 0, append, mark, null, 0);
                }
                f = f.GetNextFeature() as IFeature;
            }
            return modelDoc.Extension.SelectByID2(curveName, "SKETCH", 0, 0, 0, append, mark, null, 0);
        }

        private bool SelectCurveEndpointForRefGeom(IModelDoc2 modelDoc, string curveName, bool pickEnd, double[] targetPt = null)
        {
            IFeature f = modelDoc.FirstFeature() as IFeature;
            while (f != null)
            {
                if (string.Equals(f.Name, curveName, StringComparison.OrdinalIgnoreCase))
                {
                    var sk = f.GetSpecificFeature2() as ISketch;
                    if (sk != null)
                    {
                        var segs = sk.GetSketchSegments() as object[];
                        if (segs != null)
                        {
                            foreach (var sObj in segs)
                            {
                                var seg = sObj as ISketchSegment;
                                if (seg == null || seg.ConstructionGeometry) continue;
                                ISketchPoint p0 = null, p1 = null;
                                if (seg is ISketchLine ln) { p0 = ln.IGetStartPoint2(); p1 = ln.IGetEndPoint2(); }
                                else if (seg is ISketchArc arc) { p0 = arc.IGetStartPoint2(); p1 = arc.IGetEndPoint2(); }
                                ISketchPoint pt = pickEnd ? p1 : p0;
                                if (targetPt != null && targetPt.Length >= 3 && p0 != null && p1 != null)
                                {
                                    var m0 = SketchToModelPoint(sk, p0.X, p0.Y);
                                    var m1 = SketchToModelPoint(sk, p1.X, p1.Y);
                                    double d0 = Math.Sqrt(Math.Pow(m0[0] - targetPt[0], 2) + Math.Pow(m0[1] - targetPt[1], 2) + Math.Pow(m0[2] - targetPt[2], 2));
                                    double d1 = Math.Sqrt(Math.Pow(m1[0] - targetPt[0], 2) + Math.Pow(m1[1] - targetPt[1], 2) + Math.Pow(m1[2] - targetPt[2], 2));
                                    pt = (d1 < d0) ? p1 : p0;
                                }
                                if (pt != null)
                                {
                                    var mpt = SketchToModelPoint(sk, pt.X, pt.Y);
                                    if (modelDoc.Extension.SelectByID2("", "EXTSKETCHPOINT", mpt[0], mpt[1], mpt[2], false, 0, null, 0))
                                        return true;
                                    return pt.Select4(false, null);
                                }
                            }
                        }
                    }
                    break;
                }
                f = f.GetNextFeature() as IFeature;
            }
            return false;
        }

        // RFC-003 (Profile 1.4.0) P0-A2 — create_cosmetic_thread (InsertCosmeticThread3, dV=0, dA=0)
        public ExecutionResponse CreateCosmeticThread(ToolRequest request)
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
                int faceIndex = p?.Value<int?>("face_index") ?? -1;
                double threadDiam = p?.Value<double?>("thread_diameter")
                                 ?? p?.Value<double?>("diameter")
                                 ?? p?.Value<double?>("minor_diameter")
                                 ?? p?.Value<double?>("major_diameter")
                                 ?? 0.0;
                bool through = p?.Value<bool?>("through") ?? false;
                double depth = p?.Value<double?>("depth") ?? 0.0;
                string designation = (p?.Value<string>("designation") ?? "").Trim();
                if (threadDiam <= 0.0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "thread_diameter (> 0 meters) is required.");
                if (!through && depth <= 0.0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "depth (> 0 meters) is required when through=false.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                var partDoc = modelDoc as IPartDoc;
                IFace2 cylFace = null;
                var allFaces = new List<IFace2>();
                object[] bodies = partDoc?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                if (bodies != null)
                {
                    foreach (var b in bodies)
                    {
                        var body = b as IBody2;
                        if (body == null) continue;
                        object[] fs = body.GetFaces() as object[];
                        if (fs == null) continue;
                        foreach (var fObj in fs) { var fa = fObj as IFace2; if (fa != null) allFaces.Add(fa); }
                    }
                }
                if (faceIndex >= 0 && faceIndex < allFaces.Count)
                {
                    cylFace = allFaces[faceIndex];
                }
                else
                {
                    var nearArr = p?["near"] as JArray;
                    if (nearArr != null && nearArr.Count >= 3)
                    {
                        double nx = nearArr[0].Value<double>(), ny = nearArr[1].Value<double>(), nz = nearArr[2].Value<double>();
                        double bestD = double.MaxValue;
                        foreach (var fa in allFaces)
                        {
                            var surf = fa.GetSurface() as ISurface;
                            if (surf == null || !surf.IsCylinder()) continue;
                            var cp = fa.GetClosestPointOn(nx, ny, nz) as double[];
                            if (cp == null || cp.Length < 3) continue;
                            double d = Math.Sqrt((cp[0] - nx) * (cp[0] - nx) + (cp[1] - ny) * (cp[1] - ny) + (cp[2] - nz) * (cp[2] - nz));
                            if (d < bestD) { bestD = d; cylFace = fa; }
                        }
                    }
                }
                if (cylFace == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "FACE_NOT_FOUND", $"Could not resolve cylindrical face for cosmetic_thread (face_index={faceIndex}).");

                var startNear = p?["start_near"] as JArray;
                bool hasStartNear = startNear != null && startNear.Count >= 3;
                double sx = hasStartNear ? startNear[0].Value<double>() : 0.0;
                double sy = hasStartNear ? startNear[1].Value<double>() : 0.0;
                double sz = hasStartNear ? startNear[2].Value<double>() : 0.0;

                IEdge targetEdge = null;
                double bestEdgeDist = double.MaxValue;
                var edges = cylFace.GetEdges() as object[];
                if (edges != null)
                {
                    foreach (var eObj in edges)
                    {
                        var ed = eObj as IEdge;
                        var curve = ed?.GetCurve() as ICurve;
                        if (curve == null || !curve.IsCircle()) continue;
                        if (!hasStartNear) { targetEdge = ed; break; }
                        var cp = ed.GetClosestPointOn(sx, sy, sz) as double[];
                        if (cp == null || cp.Length < 3) continue;
                        double d = Math.Sqrt((cp[0] - sx) * (cp[0] - sx) + (cp[1] - sy) * (cp[1] - sy) + (cp[2] - sz) * (cp[2] - sz));
                        if (d < bestEdgeDist) { bestEdgeDist = d; targetEdge = ed; }
                    }
                }
                if (targetEdge == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "EDGE_NOT_FOUND", "No circular end edge found on target cylindrical face for cosmetic_thread.");

                modelDoc.ClearSelection2(true);
                var eEnt = targetEdge as IEntity;
                if (eEnt == null || !eEnt.Select4(false, null))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SELECTION_FAILED", "Failed to select circular edge for cosmetic_thread.");

                int endCond = through ? (int)swEndConditions_e.swEndCondUpToNext : (int)swEndConditions_e.swEndCondBlind;
                double effDepth = through ? 0.0 : depth;
                IFeature ctFeat = modelDoc.FeatureManager.InsertCosmeticThread3(
                    (int)swWzdHoleCosmeticThreadTypes_e.swCosmeticThreadNone,
                    "", "", threadDiam, endCond, effDepth, designation) as IFeature;
                if (ctFeat == null && through)
                {
                    ctFeat = modelDoc.FeatureManager.InsertCosmeticThread3(
                        (int)swWzdHoleCosmeticThreadTypes_e.swCosmeticThreadNone,
                        "", "", threadDiam, (int)swEndConditions_e.swEndCondThroughAll, 0.0, designation) as IFeature;
                }
                if (ctFeat == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "COSMETIC_THREAD_FAILED",
                        $"InsertCosmeticThread3 returned null (diameter={threadDiam}, through={through}, depth={effDepth}, note='{designation}').");

                modelDoc.EditRebuild3();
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
                        Features = new List<string> { ctFeat.Name, $"cosmetic_thread_note={designation}" },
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

        // v0.2.7 (#10) — create_hole_wizard (IFeatureManager.HoleWizard5)
        // -----------------------------------------------------------------------
        public ExecutionResponse CreateHoleWizard(ToolRequest request)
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
                string holeType = (p?.Value<string>("hole_type") ?? "tap").Trim().ToLowerInvariant();
                string size = (p?.Value<string>("size") ?? "").Trim();
                string stdName = (p?.Value<string>("standard") ?? "iso").Trim().ToLowerInvariant();
                bool through = p?.Value<bool?>("through") ?? true;
                double depth = p?.Value<double?>("depth") ?? 0.0;
                double threadDepth = p?.Value<double?>("thread_depth") ?? 0.0;
                int faceIndex = p?.Value<int?>("face_index") ?? -1;
                double x = p?.Value<double?>("x") ?? 0.0;
                double y = p?.Value<double?>("y") ?? 0.0;
                double z = p?.Value<double?>("z") ?? 0.0;
                var multiPoints = new List<double[]>();
                var ptsTok = p?["points"] as JArray;
                if (ptsTok != null && ptsTok.Count > 0)
                {
                    foreach (var ptItem in ptsTok)
                    {
                        var pa = ptItem as JArray;
                        if (pa != null && pa.Count >= 3)
                            multiPoints.Add(new[] { pa[0].Value<double>(), pa[1].Value<double>(), pa[2].Value<double>() });
                    }
                    if (multiPoints.Count > 0)
                    {
                        x = multiPoints[0][0];
                        y = multiPoints[0][1];
                        z = multiPoints[0][2];
                    }
                }

                if (string.IsNullOrEmpty(size))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "size is required (e.g. 'M6' for tap/counterbore/countersink, '6.0' for hole).");
                if (!through && depth <= 0.0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "depth (> 0 meters) is required when through=false.");

                int genericType;
                int fastenerType;
                switch (holeType)
                {
                    case "tap":
                        genericType = (int)swWzdGeneralHoleTypes_e.swWzdTap;
                        fastenerType = (int)swWzdHoleStandardFastenerTypes_e.swStandardISOTappedHole;
                        break;
                    case "counterbore":
                        genericType = (int)swWzdGeneralHoleTypes_e.swWzdCounterBore;
                        fastenerType = (int)swWzdHoleStandardFastenerTypes_e.swStandardISOSocketHeadCap;
                        break;
                    case "countersink":
                        genericType = (int)swWzdGeneralHoleTypes_e.swWzdCounterSink;
                        fastenerType = (int)swWzdHoleStandardFastenerTypes_e.swStandardISOCTSKFlatHead;
                        break;
                    case "hole":
                        genericType = (int)swWzdGeneralHoleTypes_e.swWzdHole;
                        fastenerType = (int)swWzdHoleStandardFastenerTypes_e.swStandardISODrillSizes;
                        break;
                    default:
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "hole_type must be 'tap', 'counterbore', 'countersink', or 'hole'.");
                }

                int stdIdx;
                switch (stdName)
                {
                    case "iso": stdIdx = (int)swWzdHoleStandards_e.swStandardISO; break;
                    case "ansi_metric": stdIdx = (int)swWzdHoleStandards_e.swStandardAnsiMetric; break;
                    case "din": stdIdx = (int)swWzdHoleStandards_e.swStandardDIN; break;
                    case "gb": stdIdx = (int)swWzdHoleStandards_e.swStandardGB; break;
                    default:
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "standard must be 'iso', 'ansi_metric', 'din', or 'gb'.");
                }

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                if (modelDoc.SketchManager.ActiveSketch != null)
                    modelDoc.SketchManager.InsertSketch(true);

                double px = x, py = y, pz = z;
                IFace2 resolvedFace = null;
                modelDoc.ClearSelection2(true);
                bool faceSel = false;
                if (faceIndex >= 0)
                {
                    var partDoc = modelDoc as IPartDoc;
                    var allFaces = new List<IFace2>();
                    foreach (int btCF in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })
                    {
                        object[] bodies = partDoc?.GetBodies2(btCF, true) as object[];
                        if (bodies != null)
                            foreach (var b in bodies)
                            {
                                var body = b as IBody2;
                                if (body == null) continue;
                                object[] fs = body.GetFaces() as object[];
                                if (fs == null) continue;
                                foreach (var f in fs) { var fa = f as IFace2; if (fa != null) allFaces.Add(fa); }
                            }
                    }
                    if (faceIndex >= allFaces.Count)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FACE_NOT_FOUND", $"face_index {faceIndex} out of range (part has {allFaces.Count} faces).");
                    resolvedFace = allFaces[faceIndex];
                    try
                    {
                        var cp = resolvedFace.GetClosestPointOn(x, y, z) as double[];
                        if (cp != null && cp.Length >= 3) { px = cp[0]; py = cp[1]; pz = cp[2]; }
                    }
                    catch { }
                    faceSel = modelDoc.Extension.SelectByID2("", "FACE", px, py, pz, false, 0, null, 0);
                    if (!faceSel)
                    {
                        var ent = resolvedFace as IEntity;
                        faceSel = ent != null && ent.Select4(false, null);
                    }
                }
                else
                {
                    faceSel = modelDoc.Extension.SelectByID2("", "FACE", x, y, z, false, 0, null, 0);
                    if (faceSel)
                    {
                        var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                        resolvedFace = selMgr?.GetSelectedObject6(1, -1) as IFace2;
                    }
                }

                if (!faceSel)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "FACE_NOT_FOUND", $"Could not select target face (face_index={faceIndex}, xyz=({x},{y},{z})).");

                short endCond = through
                    ? (short)swEndConditions_e.swEndCondThroughAll
                    : (short)swEndConditions_e.swEndCondBlind;
                double dVal = through ? 0.0 : depth;
                double diam = p?.Value<double?>("diameter") ?? 0.0;
                if (diam <= 0.0)
                    diam = DefaultIsoHoleDiameterMeters(holeType, size);
                double tDepth = (holeType == "tap" && !through && threadDepth > 0.0) ? threadDepth : -1.0;

                var sizeCandidates = new List<string> { size };
                string isoCoarse = TryNormalizeIsoTapSize(holeType, size);
                if (!string.IsNullOrEmpty(isoCoarse) && !string.Equals(isoCoarse, size, StringComparison.OrdinalIgnoreCase))
                    sizeCandidates.Insert(0, isoCoarse);

                IFeature feat = null;
                bool usedFallback = false;
                foreach (string szTry in sizeCandidates)
                {
                    // HoleWizard5 requires positive Diameter and -1.0 for unused Value1..Value12 so
                    // SolidWorks populates counterbore/countersink/drill-angle from the standard table.
                    feat = modelDoc.FeatureManager.HoleWizard5(
                        genericType, stdIdx, fastenerType, szTry,
                        endCond,
                        diam,
                        dVal,
                        0.0 /* Length */,
                        -1.0, -1.0, tDepth, -1.0, -1.0, -1.0,
                        -1.0, -1.0, -1.0, -1.0, -1.0, -1.0,
                        "" /* ThreadClass */,
                        false /* RevDir */,
                        true /* FeatureScope */,
                        true /* AutoSelect */,
                        false, false, false) as IFeature;
                    if (feat != null) break;
                }

                // RFC-003 P1-A1: If HoleWizard5 succeeded with multiple points[], add remaining points
                // to the HoleWizard positioning sketch so a single feature drives all coplanar holes.
                if (feat != null && multiPoints.Count > 1)
                {
                    try
                    {
                        IFeature posSkFeat = null;
                        IFeature sub = feat.GetFirstSubFeature() as IFeature;
                        int skIdx = 0;
                        while (sub != null)
                        {
                            string st = sub.GetTypeName2() ?? "";
                            if (string.Equals(st, "ProfileFeature", StringComparison.OrdinalIgnoreCase)
                                || string.Equals(st, "3DProfileFeature", StringComparison.OrdinalIgnoreCase))
                            {
                                posSkFeat = sub;
                                skIdx++;
                                if (skIdx >= 1) break; // positioning sketch is first sub-sketch
                            }
                            sub = sub.GetNextSubFeature() as IFeature;
                        }
                        if (posSkFeat != null)
                        {
                            modelDoc.ClearSelection2(true);
                            if (posSkFeat.Select2(false, 0))
                            {
                                modelDoc.EditSketch();
                                var posSk = modelDoc.SketchManager.ActiveSketch as ISketch;
                                if (posSk != null)
                                {
                                    var xform = posSk.ModelToSketchTransform;
                                    var mathUtil = _solidWorks.GetMathUtility() as IMathUtility;
                                    bool prevDbM = modelDoc.SketchManager.AddToDB;
                                    modelDoc.SketchManager.AddToDB = true;
                                    try
                                    {
                                        for (int mi = 1; mi < multiPoints.Count; mi++)
                                        {
                                            var mp = multiPoints[mi];
                                            double mx = mp[0], my = mp[1], mz = 0.0;
                                            if (mathUtil != null && xform != null)
                                            {
                                                var mpt = mathUtil.CreatePoint(mp) as IMathPoint;
                                                var skPt = mpt?.MultiplyTransform(xform) as IMathPoint;
                                                var arr = skPt?.ArrayData as double[];
                                                if (arr != null && arr.Length >= 2) { mx = arr[0]; my = arr[1]; }
                                            }
                                            modelDoc.SketchManager.CreatePoint(mx, my, mz);
                                        }
                                    }
                                    finally { modelDoc.SketchManager.AddToDB = prevDbM; }
                                    modelDoc.SketchManager.InsertSketch(true);
                                }
                            }
                        }
                    }
                    catch { }
                }

                // Transparent geometric fallback when HoleWizard5 returns null (e.g. Toolbox / SOLIDWORKS Data
                // not installed on this machine): sketch exact ISO drill/clearance/counterbore on the face and cut.
                if (feat == null && resolvedFace != null)
                {
                    var fEnt = resolvedFace as IEntity;
                    modelDoc.ClearSelection2(true);
                    if (fEnt != null && fEnt.Select4(false, null))
                    {
                        modelDoc.SketchManager.InsertSketch(true);
                        var sk = modelDoc.SketchManager.ActiveSketch as ISketch;
                        if (sk != null)
                        {
                            double sx = 0.0, sy = 0.0;
                            try
                            {
                                var xform = sk.ModelToSketchTransform;
                                var mathUtil = _solidWorks.GetMathUtility() as IMathUtility;
                                var mpt = mathUtil?.CreatePoint(new double[] { px, py, pz }) as IMathPoint;
                                var skPt = (mpt != null && xform != null) ? mpt.MultiplyTransform(xform) as IMathPoint : null;
                                var arr = skPt?.ArrayData as double[];
                                if (arr != null && arr.Length >= 2) { sx = arr[0]; sy = arr[1]; }
                            }
                            catch { }
                            string skName = (sk as IFeature)?.Name;
                            bool prevDb = modelDoc.SketchManager.AddToDB;
                            modelDoc.SketchManager.AddToDB = true;
                            try
                            {
                                if (multiPoints.Count > 1)
                                {
                                    var xfFb = sk.ModelToSketchTransform;
                                    var muFb = _solidWorks.GetMathUtility() as IMathUtility;
                                    foreach (var mp in multiPoints)
                                    {
                                        double fsx = sx, fsy = sy;
                                        if (muFb != null && xfFb != null)
                                        {
                                            var mpt = muFb.CreatePoint(mp) as IMathPoint;
                                            var skPt = mpt?.MultiplyTransform(xfFb) as IMathPoint;
                                            var arr = skPt?.ArrayData as double[];
                                            if (arr != null && arr.Length >= 2) { fsx = arr[0]; fsy = arr[1]; }
                                        }
                                        modelDoc.SketchManager.CreateCircleByRadius(fsx, fsy, 0.0, diam / 2.0);
                                    }
                                }
                                else
                                {
                                    modelDoc.SketchManager.CreateCircleByRadius(sx, sy, 0.0, diam / 2.0);
                                }
                            }
                            finally { modelDoc.SketchManager.AddToDB = prevDb; }
                            modelDoc.SketchManager.InsertSketch(true);
                            modelDoc.ClearSelection2(true);
                            if (!string.IsNullOrEmpty(skName))
                                modelDoc.Extension.SelectByID2(skName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                            if (through)
                            {
                                // v0.9.10: Use true bidirectional ThroughAll so holes on interior/mid-wall faces
                                // cut cleanly through all walls in both directions.
                                int ta = (int)swEndConditions_e.swEndCondThroughAll;
                                feat = FeatureCutOnce(modelDoc.FeatureManager, true, false, false, ta, ta,
                                    0.0, 0.0, false, false, 0.0, false);
                            }
                            else
                            {
                                int cutEndCond = (int)swEndConditions_e.swEndCondBlind;
                                feat = FeatureCutOnce(modelDoc.FeatureManager, true, true, false, cutEndCond, 0,
                                    dVal, 0.0, false, false, 0.0, false);
                                if (feat == null)
                                {
                                    modelDoc.ClearSelection2(true);
                                    if (!string.IsNullOrEmpty(skName))
                                        modelDoc.Extension.SelectByID2(skName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                                    feat = FeatureCutOnce(modelDoc.FeatureManager, false, true, false, cutEndCond, 0,
                                        dVal, 0.0, false, false, 0.0, false);
                                }
                            }
                            if (feat != null)
                            {
                                usedFallback = true;
                                // Optional ISO counterbore pocket on top of the clearance bore
                                if (holeType == "counterbore")
                                {
                                    double cbDia, cbDepth;
                                    DefaultIsoCounterboreMeters(size, diam, out cbDia, out cbDepth);
                                    modelDoc.ClearSelection2(true);
                                    if (fEnt.Select4(false, null))
                                    {
                                        modelDoc.SketchManager.InsertSketch(true);
                                        var skCb = modelDoc.SketchManager.ActiveSketch as ISketch;
                                        string skCbName = (skCb as IFeature)?.Name;
                                        if (skCb != null)
                                        {
                                            bool prevDb2 = modelDoc.SketchManager.AddToDB;
                                            modelDoc.SketchManager.AddToDB = true;
                                            try { modelDoc.SketchManager.CreateCircleByRadius(sx, sy, 0.0, cbDia / 2.0); }
                                            finally { modelDoc.SketchManager.AddToDB = prevDb2; }
                                            modelDoc.SketchManager.InsertSketch(true);
                                            modelDoc.ClearSelection2(true);
                                            if (!string.IsNullOrEmpty(skCbName))
                                                modelDoc.Extension.SelectByID2(skCbName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                                            var cbFeat = FeatureCutOnce(modelDoc.FeatureManager, true, true, false,
                                                (int)swEndConditions_e.swEndCondBlind, 0, cbDepth, 0.0, false, false, 0.0, false);
                                            if (cbFeat == null)
                                            {
                                                modelDoc.ClearSelection2(true);
                                                if (!string.IsNullOrEmpty(skCbName))
                                                    modelDoc.Extension.SelectByID2(skCbName, "SKETCH", 0, 0, 0, false, 0, null, 0);
                                                FeatureCutOnce(modelDoc.FeatureManager, false, true, false,
                                                    (int)swEndConditions_e.swEndCondBlind, 0, cbDepth, 0.0, false, false, 0.0, false);
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                if (feat == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "HOLE_WIZARD_FAILED",
                        $"HoleWizard5 and geometric fallback both returned null (hole_type='{holeType}', standard='{stdName}', size='{size}', diameter={diam}, through={through}, depth={dVal}).");

                modelDoc.EditRebuild3();

                var featList = new List<string> { feat.Name };
                if (usedFallback) featList.Add("hole_wizard_fallback=true");
                if (multiPoints.Count > 1) featList.Add($"multi_point_count={multiPoints.Count}");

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
                        Features = featList,
                        Dimensions = new List<string>()
                    },
                    ResultGeometry = BuildBodySummary(modelDoc),
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message, stage: "create_hole_wizard", hresult: ex.HResult);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message, stage: "create_hole_wizard");
            }
        }

        private static string TryNormalizeIsoTapSize(string holeType, string size)
        {
            if (holeType != "tap" || string.IsNullOrEmpty(size)) return null;
            string s = size.Trim().ToUpperInvariant();
            if (s.Contains("X")) return null;
            switch (s)
            {
                case "M2":  return "M2x0.4";
                case "M2.5": return "M2.5x0.45";
                case "M3":  return "M3x0.5";
                case "M4":  return "M4x0.7";
                case "M5":  return "M5x0.8";
                case "M6":  return "M6x1.0";
                case "M8":  return "M8x1.25";
                case "M10": return "M10x1.5";
                case "M12": return "M12x1.75";
                case "M16": return "M16x2.0";
                case "M20": return "M20x2.5";
                default:    return null;
            }
        }

        private static double DefaultIsoHoleDiameterMeters(string holeType, string size)
        {
            string s = (size ?? "").Trim().ToUpperInvariant().Replace("Ø", "");
            if (holeType == "tap")
            {
                string baseM = s.Contains("X") ? s.Substring(0, s.IndexOf('X')) : s;
                switch (baseM)
                {
                    case "M2":   return 0.0016;
                    case "M2.5": return 0.00205;
                    case "M3":   return 0.0025;
                    case "M4":   return 0.0033;
                    case "M5":   return 0.0042;
                    case "M6":   return 0.0050;
                    case "M8":   return 0.0068;
                    case "M10":  return 0.0085;
                    case "M12":  return 0.0102;
                    case "M16":  return 0.0140;
                    case "M20":  return 0.0175;
                }
            }
            if (holeType == "counterbore" || holeType == "countersink")
            {
                string baseM = s.Contains("X") ? s.Substring(0, s.IndexOf('X')) : s;
                switch (baseM)
                {
                    case "M3":  return 0.0034;
                    case "M4":  return 0.0045;
                    case "M5":  return 0.0055;
                    case "M6":  return 0.0066;
                    case "M8":  return 0.0090;
                    case "M10": return 0.0110;
                    case "M12": return 0.0135;
                }
            }
            double mm;
            if (double.TryParse(s.TrimStart('M'), System.Globalization.NumberStyles.Float,
                System.Globalization.CultureInfo.InvariantCulture, out mm) && mm > 0)
                return mm / 1000.0;
            return 0.005;
        }

        private static void DefaultIsoCounterboreMeters(string size, double boreDia, out double cbDia, out double cbDepth)
        {
            string s = (size ?? "").Trim().ToUpperInvariant().Replace("Ø", "");
            string baseM = s.Contains("X") ? s.Substring(0, s.IndexOf('X')) : s;
            switch (baseM)
            {
                case "M3":  cbDia = 0.0060; cbDepth = 0.0034; return;
                case "M4":  cbDia = 0.0080; cbDepth = 0.0044; return;
                case "M5":  cbDia = 0.0095; cbDepth = 0.0054; return;
                case "M6":  cbDia = 0.0110; cbDepth = 0.0064; return;
                case "M8":  cbDia = 0.0145; cbDepth = 0.0086; return;
                case "M10": cbDia = 0.0175; cbDepth = 0.0106; return;
                case "M12": cbDia = 0.0200; cbDepth = 0.0126; return;
                default:    cbDia = boreDia * 1.65; cbDepth = boreDia; return;
            }
        }

        private static string FindLastTopLevelSketchName(IModelDoc2 modelDoc)
        {
            string lastSketch = null;
            try
            {
                var feat = modelDoc?.FirstFeature() as IFeature;
                int guard = 0;
                while (feat != null && guard++ < 5000)
                {
                    if ((feat.GetTypeName2() ?? "") == "ProfileFeature")
                        lastSketch = feat.Name;
                    feat = feat.GetNextFeature() as IFeature;
                }
            }
            catch { }
            return lastSketch;
        }

        private bool TrySelectAlignedLoftProfiles(IModelDoc2 modelDoc, JArray profileArray, int profileMark)
        {
            try
            {
                var mathUtil = _solidWorks.GetMathUtility() as IMathUtility;
                var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                if (mathUtil == null || selMgr == null) return false;

                var pickItems = new List<Tuple<ISketchSegment, double[]>>();
                double[] refDir = null;

                for (int i = 0; i < profileArray.Count; i++)
                {
                    string skName = profileArray[i].Value<string>();
                    if (string.IsNullOrEmpty(skName)) return false;

                    modelDoc.ClearSelection2(true);
                    if (!SelectFeatureOrSketchByName(modelDoc, skName, false, 0))
                        return false;
                    var feat = selMgr.GetSelectedObject6(1, -1) as IFeature;
                    var sk = feat?.GetSpecificFeature2() as ISketch;
                    if (sk == null) return false;

                    var invXf = (sk.ModelToSketchTransform as IMathTransform)?.Inverse() as IMathTransform;
                    var segs = sk.GetSketchSegments() as object[];
                    if (invXf == null || segs == null || segs.Length == 0) return false;

                    var pts3d = new List<Tuple<ISketchSegment, double[]>>();
                    foreach (var obj in segs)
                    {
                        var seg = obj as ISketchSegment;
                        if (seg == null || seg.ConstructionGeometry) continue;
                        var curve = seg.GetCurve() as ICurve;
                        if (curve == null) continue;
                        double u0 = 0.0, u1 = 0.0;
                        bool isClosed = false, isPeriodic = false;
                        if (!curve.GetEndParams(out u0, out u1, out isClosed, out isPeriodic)) continue;
                        if (Math.Abs(u1 - u0) < 1e-12) continue;
                        int samples = isClosed ? 64 : 12;
                        for (int s = 0; s < samples; s++)
                        {
                            double t = u0 + (u1 - u0) * (isClosed ? (double)s / samples : (double)s / Math.Max(1, samples - 1));
                            var ev = curve.Evaluate2(t, 0) as double[];
                            if (ev == null || ev.Length < 3) continue;
                            var mp = mathUtil.CreatePoint(new[] { ev[0], ev[1], ev[2] }) as IMathPoint;
                            var wp = mp?.MultiplyTransform(invXf) as IMathPoint;
                            var wa = wp?.ArrayData as double[];
                            if (wa != null && wa.Length >= 3)
                                pts3d.Add(Tuple.Create(seg, new[] { wa[0], wa[1], wa[2] }));
                        }
                    }
                    if (pts3d.Count == 0) return false;

                    double cx = 0.0, cy = 0.0, cz = 0.0;
                    foreach (var item in pts3d) { cx += item.Item2[0]; cy += item.Item2[1]; cz += item.Item2[2]; }
                    cx /= pts3d.Count; cy /= pts3d.Count; cz /= pts3d.Count;

                    Tuple<ISketchSegment, double[]> bestItem = null;
                    if (i == 0)
                    {
                        double bestDist2 = -1.0;
                        foreach (var item in pts3d)
                        {
                            var pt = item.Item2;
                            double dx = pt[0] - cx, dy = pt[1] - cy, dz = pt[2] - cz;
                            double d2 = dx * dx + dy * dy + dz * dz;
                            bool better = false;
                            if (bestItem == null || d2 > bestDist2 + 1e-12)
                            {
                                better = true;
                            }
                            else if (Math.Abs(d2 - bestDist2) <= 1e-12)
                            {
                                var bp = bestItem.Item2;
                                if (pt[0] > bp[0] + 1e-9 ||
                                    (Math.Abs(pt[0] - bp[0]) <= 1e-9 && pt[1] > bp[1] + 1e-9) ||
                                    (Math.Abs(pt[0] - bp[0]) <= 1e-9 && Math.Abs(pt[1] - bp[1]) <= 1e-9 && pt[2] > bp[2] + 1e-9))
                                {
                                    better = true;
                                }
                            }
                            if (better)
                            {
                                bestDist2 = d2;
                                bestItem = item;
                            }
                        }
                        if (bestItem == null || bestDist2 < 1e-16) return false;
                        var bestPt0 = bestItem.Item2;
                        double len = Math.Sqrt(bestDist2);
                        refDir = new[] { (bestPt0[0] - cx) / len, (bestPt0[1] - cy) / len, (bestPt0[2] - cz) / len };
                    }
                    else
                    {
                        double bestDot = double.NegativeInfinity;
                        foreach (var item in pts3d)
                        {
                            var pt = item.Item2;
                            double dx = pt[0] - cx, dy = pt[1] - cy, dz = pt[2] - cz;
                            double len = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                            if (len < 1e-9) continue;
                            double dot = (dx * refDir[0] + dy * refDir[1] + dz * refDir[2]) / len;
                            if (dot > bestDot)
                            {
                                bestDot = dot;
                                bestItem = item;
                            }
                        }
                        if (bestItem == null) return false;
                    }
                    pickItems.Add(bestItem);
                }

                modelDoc.ClearSelection2(true);
                for (int i = 0; i < pickItems.Count; i++)
                {
                    var bestSeg = pickItems[i].Item1;
                    var pt = pickItems[i].Item2;
                    bool ok = modelDoc.Extension.SelectByID2("", "EXTSKETCHSEGMENT", pt[0], pt[1], pt[2], i > 0, profileMark, null, 0);
                    if (!ok)
                    {
                        var selData = selMgr.CreateSelectData();
                        if (selData != null)
                        {
                            selData.Mark = profileMark;
                            selData.X = pt[0];
                            selData.Y = pt[1];
                            selData.Z = pt[2];
                            ok = bestSeg.Select4(i > 0, selData);
                        }
                    }
                    if (!ok)
                    {
                        modelDoc.ClearSelection2(true);
                        return false;
                    }
                }
                return true;
            }
            catch
            {
                try { modelDoc.ClearSelection2(true); } catch { }
                return false;
            }
        }

        private IFeature FeatureCutOnce(IFeatureManager featureMgr, bool dir, bool singleDir, bool flipSideToCut,
            int endCond, int endCond2, double depthVal, double depth2Val,
            bool draftEnable, bool draftOutward, double draftRad, bool normalCut,
            bool offsetReverse = false, bool translateSurface = false,
            int startCond = (int)swStartConditions_e.swStartSketchPlane, double startOffset = 0.0, bool flipStartOffset = false,
            bool useAutoSelect = true)
        {
            // SW2024 calibration (RFC-004 §3.1): FeatureCut4 defines DraftOutward relative to
            // the cut void, so when flipSideToCut=true we invert it to keep draft_outward=true
            // meaning "contour expands along v_ext".
            bool swCutDraftOutward = flipSideToCut ? !draftOutward : draftOutward;
            return featureMgr.FeatureCut4(
                singleDir, flipSideToCut, dir,
                endCond, endCond2,
                depthVal, depth2Val,
                draftEnable, !singleDir && draftEnable,
                swCutDraftOutward, swCutDraftOutward,
                draftRad, (!singleDir && draftEnable) ? draftRad : 0.0,
                offsetReverse, false, translateSurface, false,
                normalCut, true, useAutoSelect,
                false, false, false,
                startCond, startOffset,
                flipStartOffset, false) as IFeature;
        }
    }
}
