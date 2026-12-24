using System;
using System.Collections.Generic;

namespace SolidworksExecution.Services
{
    // Pure vector helpers for linear-pattern direction extraction (no COM dependencies).
    // MathTransform.ArrayData layout (16 doubles): sketch/local x-axis = d[0..2], y = d[3..5],
    // z/normal = d[6..8], origin = d[9..11] (column-major 3x3 in the first 9 entries).
    public static class PatternDirectionMath
    {
        public static double CleanZero(double v, int digits)
        {
            double r = Math.Round(v, digits);
            return r == 0.0 ? 0.0 : r;
        }

        public static double[] CleanAndRound(IList<double> values, int digits)
        {
            if (values == null) return null;
            var result = new List<double>();
            for (int i = 0; i < values.Count; i++)
                result.Add(CleanZero(values[i], digits));
            return result.ToArray();
        }

        public static double[] NormalizeUnit(double x, double y, double z)
        {
            if (double.IsNaN(x) || double.IsNaN(y) || double.IsNaN(z) ||
                double.IsInfinity(x) || double.IsInfinity(y) || double.IsInfinity(z))
                return null;
            double len = Math.Sqrt(x * x + y * y + z * z);
            if (len < 1e-12) return null;
            double ux = x / len, uy = y / len, uz = z / len;
            return new[] { ux == 0.0 ? 0.0 : ux, uy == 0.0 ? 0.0 : uy, uz == 0.0 ? 0.0 : uz };
        }

        // Rotate a direction vector by a MathTransform's ArrayData without applying translation.
        public static double[] RotateVector(double[] arrayData, double vx, double vy, double vz)
        {
            if (arrayData == null || arrayData.Length < 9) return null;
            double mx = vx * arrayData[0] + vy * arrayData[3] + vz * arrayData[6];
            double my = vx * arrayData[1] + vy * arrayData[4] + vz * arrayData[7];
            double mz = vx * arrayData[2] + vy * arrayData[5] + vz * arrayData[8];
            return NormalizeUnit(mx, my, mz);
        }

        public static double[] TranslationOf(double[] arrayData)
        {
            if (arrayData == null || arrayData.Length < 12) return null;
            return NormalizeUnit(arrayData[9], arrayData[10], arrayData[11]);
        }

        public static double Dot(double[] a, double[] b)
        {
            if (a == null || b == null || a.Length < 3 || b.Length < 3) return 0.0;
            return a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
        }

        // Signed principal axis: returns "x"/"y"/"z" and sign = +1/-1, or null with sign = 0.
        // Thresholds match SolidWorksService PrincipalAxis (near1=0.999, near0=0.01).
        public static string PrincipalAxisWithSign(double x, double y, double z, out int sign)
        {
            sign = 0;
            double ax = Math.Abs(x), ay = Math.Abs(y), az = Math.Abs(z);
            const double near1 = 0.999, near0 = 0.01;
            if (az >= near1 && ax <= near0 && ay <= near0)
            {
                sign = z < 0 ? -1 : 1;
                return "z";
            }
            if (ay >= near1 && ax <= near0 && az <= near0)
            {
                sign = y < 0 ? -1 : 1;
                return "y";
            }
            if (ax >= near1 && ay <= near0 && az <= near0)
            {
                sign = x < 0 ? -1 : 1;
                return "x";
            }
            return null;
        }

        // Reconcile a geometric axis vector with the measured first-instance displacement.
        // Instance displacement is authoritative for sign and as fallback when the reference
        // entity (e.g. RefAxis) yields no geometric vector or a disagreeing normal.
        public static double[] ResolveEffectiveDirection(double[] geometricDir, double[] instanceDispDir)
        {
            double[] g = geometricDir == null ? null : NormalizeUnit(geometricDir[0], geometricDir[1], geometricDir[2]);
            if (instanceDispDir == null) return g;
            if (g == null || Dot(g, instanceDispDir) < 0.999) return instanceDispDir;
            return g;
        }
    }
}
