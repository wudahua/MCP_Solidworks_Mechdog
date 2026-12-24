using System;
using System.Collections.Generic;

namespace SolidworksExecution.Services
{
    // Pure 2D sketch-local geometry for cross-kernel sketch region anchors (no COM dependencies).
    // All coordinates and clearances are in meters; loops are [u, v] points (open or closed input).
    public static class RegionAnchorMath
    {
        private const double CleanEps = 1e-10;
        private const double ContainmentBoundaryTol = 5e-8;

        public static List<double[]> CleanLoop(IList<double[]> points)
        {
            var result = new List<double[]>();
            if (points == null) return result;
            for (int i = 0; i < points.Count; i++)
            {
                double[] p = points[i];
                if (p == null || p.Length < 2) continue;
                double[] q = new[] { p[0], p[1] };
                if (result.Count > 0 && Dist2(q, result[result.Count - 1]) <= CleanEps * CleanEps)
                    continue;
                result.Add(q);
            }
            if (result.Count > 1 && Dist2(result[0], result[result.Count - 1]) <= CleanEps * CleanEps)
                result.RemoveAt(result.Count - 1);

            // Drop near-collinear intermediate vertices so ear clipping stays well conditioned.
            bool changed = true;
            int pass = 0;
            while (changed && result.Count > 3 && pass++ < 8)
            {
                changed = false;
                var next = new List<double[]>();
                for (int i = 0; i < result.Count; i++)
                {
                    double[] a = result[(i + result.Count - 1) % result.Count];
                    double[] b = result[i];
                    double[] c = result[(i + 1) % result.Count];
                    double ux = b[0] - a[0], uy = b[1] - a[1];
                    double vx = c[0] - b[0], vy = c[1] - b[1];
                    double cross = ux * vy - uy * vx;
                    double lu = Math.Sqrt(ux * ux + uy * uy);
                    double lv = Math.Sqrt(vx * vx + vy * vy);
                    double scale = lu + lv;
                    if (scale > 0 && Math.Abs(cross) <= 1e-11 * scale * scale
                        && (ux * vx + uy * vy) >= 0)
                    {
                        changed = true;
                        continue;
                    }
                    next.Add(b);
                }
                if (next.Count >= 3) result = next;
                else break;
            }
            return result;
        }

        public static double SignedArea(IList<double[]> loop)
        {
            if (loop == null || loop.Count < 3) return 0.0;
            double s = 0.0;
            for (int i = 0; i < loop.Count; i++)
            {
                double[] a = loop[i];
                double[] b = loop[(i + 1) % loop.Count];
                s += a[0] * b[1] - b[0] * a[1];
            }
            return 0.5 * s;
        }

        public static double LoopPerimeter(IList<double[]> loop)
        {
            if (loop == null || loop.Count < 2) return 0.0;
            double p = 0.0;
            for (int i = 0; i < loop.Count; i++)
            {
                double[] a = loop[i];
                double[] b = loop[(i + 1) % loop.Count];
                double dx = a[0] - b[0], dy = a[1] - b[1];
                p += Math.Sqrt(dx * dx + dy * dy);
            }
            return p;
        }

        public static bool PointInPolygon(IList<double[]> poly, double x, double y, double eps)
        {
            if (poly == null || poly.Count < 3) return false;
            bool inside = false;
            for (int i = 0, j = poly.Count - 1; i < poly.Count; j = i++)
            {
                double xi = poly[i][0], yi = poly[i][1];
                double xj = poly[j][0], yj = poly[j][1];
                double segDist = PointSegmentDistance(x, y, xj, yj, xi, yi);
                if (segDist <= eps) return false; // on boundary: not strictly interior
                if ((yi > y) != (yj > y) &&
                    x < (xj - xi) * (y - yi) / (yj - yi) + xi)
                    inside = !inside;
            }
            return inside;
        }

        public static double MinClearance(double x, double y, IList<double[]> outer, IEnumerable<IList<double[]>> holes)
        {
            double best = LoopBoundaryDistance(x, y, outer);
            if (holes != null)
            {
                foreach (var hole in holes)
                    best = Math.Min(best, LoopBoundaryDistance(x, y, hole));
            }
            return best;
        }

        public static bool IsStrictInterior(double x, double y, IList<double[]> outer,
            IEnumerable<IList<double[]>> holes, double minClearance)
        {
            if (!PointInPolygon(outer, x, y, ContainmentBoundaryTol)) return false;
            if (holes != null)
            {
                foreach (var hole in holes)
                {
                    if (PointInPolygon(hole, x, y, ContainmentBoundaryTol)) return false;
                    if (LoopBoundaryDistance(x, y, hole) <= minClearance) return false;
                }
            }
            return MinClearance(x, y, outer, holes) > minClearance;
        }

        // Finds a strictly interior point maximizing (locally) clearance from outer and hole boundaries.
        public static bool TryFindStrictInteriorPoint(IList<double[]> rawOuter,
            IEnumerable<IList<double[]>> rawHoles, out double[] point, out double minClearance, out string reason)
        {
            point = null;
            minClearance = 0.0;
            reason = null;
            var outer = CleanLoop(rawOuter);
            if (outer.Count < 3)
            {
                reason = "outer_loop_degenerate(<3 vertices)";
                return false;
            }
            double area = SignedArea(outer);
            if (Math.Abs(area) < 1e-14)
            {
                reason = "outer_loop_zero_area";
                return false;
            }
            var holes = new List<IList<double[]>>();
            if (rawHoles != null)
            {
                foreach (var rawHole in rawHoles)
                {
                    var h = CleanLoop(rawHole);
                    if (h.Count >= 3 && Math.Abs(SignedArea(h)) > 1e-14)
                        holes.Add(h);
                    else
                    {
                        reason = "hole_loop_degenerate";
                        return false;
                    }
                }
            }

            double minX = double.MaxValue, minY = double.MaxValue;
            double maxX = double.MinValue, maxY = double.MinValue;
            foreach (var p in outer)
            {
                minX = Math.Min(minX, p[0]); maxX = Math.Max(maxX, p[0]);
                minY = Math.Min(minY, p[1]); maxY = Math.Max(maxY, p[1]);
            }
            double diag = Math.Sqrt((maxX - minX) * (maxX - minX) + (maxY - minY) * (maxY - minY));
            if (diag < 1e-9)
            {
                reason = "outer_loop_extent_degenerate";
                return false;
            }
            double minReq = Math.Max(2e-7, diag * 1e-5);

            var candidates = new List<double[]>();
            CollectTriangleCenters(outer, area, candidates);
            const int gridN = 35;
            for (int gx = 0; gx < gridN; gx++)
            {
                for (int gy = 0; gy < gridN; gy++)
                {
                    double x = minX + (maxX - minX) * (gx + 0.5) / gridN;
                    double y = minY + (maxY - minY) * (gy + 0.5) / gridN;
                    candidates.Add(new[] { x, y });
                }
            }

            var ranked = new List<KeyValuePair<double, double[]>>();
            for (int i = 0; i < candidates.Count; i++)
            {
                double x = candidates[i][0], y = candidates[i][1];
                if (!IsStrictInterior(x, y, outer, holes, 0.0)) continue;
                double cl = MinClearance(x, y, outer, holes);
                if (cl > 0) ranked.Add(new KeyValuePair<double, double[]>(cl, new[] { x, y }));
            }
            if (ranked.Count == 0)
            {
                reason = "no_strict_interior_candidate";
                return false;
            }
            ranked.Sort(delegate(KeyValuePair<double, double[]> a, KeyValuePair<double, double[]> b)
            {
                return b.Key.CompareTo(a.Key);
            });

            var bestSeeds = new List<double[]>();
            int seedLimit = Math.Min(10, ranked.Count);
            for (int i = 0; i < seedLimit; i++) bestSeeds.Add(ranked[i].Value);

            double bestCl = -1.0;
            double[] bestPt = null;
            int[,] dirs = new int[,] { {1,0},{-1,0},{0,1},{0,-1},{1,1},{1,-1},{-1,1},{-1,-1} };
            foreach (double[] seed in bestSeeds)
            {
                double cx = seed[0], cy = seed[1];
                double curCl = MinClearance(cx, cy, outer, holes);
                double step = Math.Max(curCl, diag / 16.0);
                for (int iter = 0; iter < 22; iter++)
                {
                    bool improved = false;
                    for (int d = 0; d < 8; d++)
                    {
                        double nx = cx + dirs[d, 0] * step;
                        double ny = cy + dirs[d, 1] * step;
                        if (!IsStrictInterior(nx, ny, outer, holes, 0.0)) continue;
                        double ncl = MinClearance(nx, ny, outer, holes);
                        if (ncl > curCl + 1e-12)
                        {
                            cx = nx; cy = ny; curCl = ncl; improved = true;
                        }
                    }
                    if (!improved) step *= 0.5;
                    if (step < minReq * 0.05) break;
                }
                if (curCl > bestCl)
                {
                    bestCl = curCl;
                    bestPt = new[] { cx, cy };
                }
            }

            if (bestPt == null || bestCl <= minReq
                || !IsStrictInterior(bestPt[0], bestPt[1], outer, holes, minReq))
            {
                reason = "insufficient_boundary_clearance(max=" + bestCl.ToString("G6") + "m, required>" + minReq.ToString("G6") + "m)";
                return false;
            }
            point = bestPt;
            minClearance = bestCl;
            return true;
        }

        // Returns the unique region index containing the sketch-local point strictly inside its outer
        // loop and outside all holes, or -1 (reason set) when zero or multiple regions match.
        public static int FindRegionContainingPoint(List<List<double[]>> outerLoops,
            List<List<List<double[]>>> holeLoopsPerRegion, double[] localPoint, out string reason)
        {
            reason = null;
            if (localPoint == null || localPoint.Length < 2 || outerLoops == null)
            {
                reason = "invalid interior_point";
                return -1;
            }
            var matches = new List<int>();
            for (int i = 0; i < outerLoops.Count; i++)
            {
                List<List<double[]>> holes = holeLoopsPerRegion != null && i < holeLoopsPerRegion.Count
                    ? holeLoopsPerRegion[i]
                    : null;
                if (IsStrictInterior(localPoint[0], localPoint[1], outerLoops[i], holes, ContainmentBoundaryTol))
                    matches.Add(i);
            }
            if (matches.Count == 1) return matches[0];
            reason = matches.Count == 0 ? "interior_point outside every region" : "interior_point matches multiple regions";
            return -1;
        }

        public static bool PointInPolygonInclusive(IList<double[]> poly, double x, double y, double eps)
        {
            if (poly == null || poly.Count < 3) return false;
            bool inside = false;
            for (int i = 0, j = poly.Count - 1; i < poly.Count; j = i++)
            {
                double xi = poly[i][0], yi = poly[i][1];
                double xj = poly[j][0], yj = poly[j][1];
                if (PointSegmentDistance(x, y, xj, yj, xi, yi) <= eps) return true;
                if ((yi > y) != (yj > y) &&
                    x < (xj - xi) * (y - yi) / (yj - yi) + xi)
                    inside = !inside;
            }
            return inside;
        }

        private static void CollectTriangleCenters(List<double[]> input, double signedArea, List<double[]> output)
        {
            var pts = new List<double[]>(input.Count);
            if (signedArea >= 0)
            {
                for (int i = 0; i < input.Count; i++) pts.Add(input[i]);
            }
            else
            {
                for (int i = input.Count - 1; i >= 0; i--) pts.Add(input[i]);
            }

            // Always include the overall area-weighted centroid as an initial candidate.
            double cx = 0, cy = 0;
            for (int i = 0; i < pts.Count; i++) { cx += pts[i][0]; cy += pts[i][1]; }
            output.Add(new[] { cx / pts.Count, cy / pts.Count });

            // Bound triangulation cost on extremely dense loops; final point is still verified
            // against the full-resolution outer/hole polylines.
            if (pts.Count > 900)
            {
                var sub = new List<double[]>();
                for (int i = 0; i < 900; i++) sub.Add(pts[(i * pts.Count) / 900]);
                pts = sub;
            }

            var idx = new List<int>();
            for (int i = 0; i < pts.Count; i++) idx.Add(i);
            int guard = 0;
            int maxGuard = pts.Count * pts.Count * 2 + 16;
            while (idx.Count > 3 && guard++ < maxGuard)
            {
                bool clipped = false;
                for (int i = 0; i < idx.Count; i++)
                {
                    int i0 = idx[(i + idx.Count - 1) % idx.Count];
                    int i1 = idx[i];
                    int i2 = idx[(i + 1) % idx.Count];
                    double[] a = pts[i0], b = pts[i1], c = pts[i2];
                    double cross = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]);
                    if (cross <= 1e-16) continue;
                    bool hasPoint = false;
                    for (int j = 0; j < idx.Count; j++)
                    {
                        int k = idx[j];
                        if (k == i0 || k == i1 || k == i2) continue;
                        if (PointInTriangleInclusive(pts[k], a, b, c)) { hasPoint = true; break; }
                    }
                    if (hasPoint) continue;

                    output.Add(new[] { (a[0] + b[0] + c[0]) / 3.0, (a[1] + b[1] + c[1]) / 3.0 });
                    double la = Math.Sqrt((b[0] - c[0]) * (b[0] - c[0]) + (b[1] - c[1]) * (b[1] - c[1]));
                    double lb = Math.Sqrt((a[0] - c[0]) * (a[0] - c[0]) + (a[1] - c[1]) * (a[1] - c[1]));
                    double lc = Math.Sqrt((a[0] - b[0]) * (a[0] - b[0]) + (a[1] - b[1]) * (a[1] - b[1]));
                    double per = la + lb + lc;
                    if (per > 0)
                        output.Add(new[] { (la * a[0] + lb * b[0] + lc * c[0]) / per, (la * a[1] + lb * b[1] + lc * c[1]) / per });
                    idx.RemoveAt(i);
                    clipped = true;
                    break;
                }
                if (!clipped) break; // numerical fallback candidates/grid still filter below
            }
            if (idx.Count == 3)
            {
                double[] a = pts[idx[0]], b = pts[idx[1]], c = pts[idx[2]];
                output.Add(new[] { (a[0] + b[0] + c[0]) / 3.0, (a[1] + b[1] + c[1]) / 3.0 });
            }
        }

        private static bool PointInTriangleInclusive(double[] p, double[] a, double[] b, double[] c)
        {
            double d1 = (p[0] - b[0]) * (a[1] - b[1]) - (a[0] - b[0]) * (p[1] - b[1]);
            double d2 = (p[0] - c[0]) * (b[1] - c[1]) - (b[0] - c[0]) * (p[1] - c[1]);
            double d3 = (p[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (p[1] - a[1]);
            bool neg = (d1 < -1e-16) || (d2 < -1e-16) || (d3 < -1e-16);
            bool pos = (d1 > 1e-16) || (d2 > 1e-16) || (d3 > 1e-16);
            return !(neg && pos);
        }

        private static double LoopBoundaryDistance(double x, double y, IList<double[]> loop)
        {
            if (loop == null || loop.Count == 0) return double.MaxValue;
            if (loop.Count == 1)
            {
                double dx = x - loop[0][0], dy = y - loop[0][1];
                return Math.Sqrt(dx * dx + dy * dy);
            }
            double best = double.MaxValue;
            for (int i = 0; i < loop.Count; i++)
            {
                double[] a = loop[i];
                double[] b = loop[(i + 1) % loop.Count];
                best = Math.Min(best, PointSegmentDistance(x, y, a[0], a[1], b[0], b[1]));
            }
            return best;
        }

        private static double PointSegmentDistance(double px, double py, double ax, double ay, double bx, double by)
        {
            double vx = bx - ax, vy = by - ay;
            double len2 = vx * vx + vy * vy;
            double t = len2 > 0 ? ((px - ax) * vx + (py - ay) * vy) / len2 : 0.0;
            if (t < 0) t = 0; else if (t > 1) t = 1;
            double dx = px - (ax + t * vx), dy = py - (ay + t * vy);
            return Math.Sqrt(dx * dx + dy * dy);
        }

        private static double Dist2(double[] a, double[] b)
        {
            double dx = a[0] - b[0], dy = a[1] - b[1];
            return dx * dx + dy * dy;
        }
    }
}
