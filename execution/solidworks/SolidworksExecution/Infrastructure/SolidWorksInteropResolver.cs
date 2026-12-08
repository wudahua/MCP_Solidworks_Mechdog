using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using Microsoft.Win32;

namespace SolidworksExecution.Infrastructure
{
    /// <summary>
    /// Dynamically resolves SolidWorks.Interop.* assemblies against the local SolidWorks
    /// installation (e.g. SW 2024, SW 2026) so a single prebuilt EXE does not fail with
    /// strong-name version mismatch (HRESULT 0x80131040) across SolidWorks versions.
    /// Must be registered in Program.Main before any SolidWorks COM type is JIT-compiled.
    /// </summary>
    internal static class SolidWorksInteropResolver
    {
        private static readonly object Sync = new object();
        private static bool _registered;
        private static readonly ConcurrentDictionary<string, Assembly> Cache =
            new ConcurrentDictionary<string, Assembly>(StringComparer.OrdinalIgnoreCase);

        [ThreadStatic]
        private static bool _resolving;

        public static void Register()
        {
            lock (Sync)
            {
                if (_registered) return;
                AppDomain.CurrentDomain.AssemblyResolve += OnAssemblyResolve;
                _registered = true;
            }
        }

        private static Assembly OnAssemblyResolve(object sender, ResolveEventArgs args)
        {
            if (_resolving || string.IsNullOrEmpty(args?.Name))
                return null;

            string simpleName;
            try
            {
                simpleName = new AssemblyName(args.Name).Name;
            }
            catch
            {
                return null;
            }

            if (string.IsNullOrEmpty(simpleName) ||
                !simpleName.StartsWith("SolidWorks.Interop.", StringComparison.OrdinalIgnoreCase))
            {
                return null;
            }

            if (Cache.TryGetValue(simpleName, out Assembly cached))
                return cached;

            _resolving = true;
            try
            {
                string dllName = simpleName + ".dll";
                foreach (string dir in EnumerateCandidateDirectories())
                {
                    string candidate = Path.Combine(dir, dllName);
                    if (!File.Exists(candidate))
                        continue;
                    try
                    {
                        Assembly loaded = Assembly.LoadFrom(candidate);
                        Cache[simpleName] = loaded;
                        ExecLog.Write($"[InteropResolver] resolved {args.Name} -> {candidate} ({loaded.GetName().Version})");
                        return loaded;
                    }
                    catch (Exception ex)
                    {
                        ExecLog.Write($"[InteropResolver] candidate failed {candidate}: {ex.Message}");
                    }
                }

                ExecLog.Write($"[InteropResolver] could not resolve {args.Name} in any SolidWorks directory");
                return null;
            }
            finally
            {
                _resolving = false;
            }
        }

        private static IEnumerable<string> EnumerateCandidateDirectories()
        {
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

            IEnumerable<string> ExpandRoot(string root)
            {
                if (string.IsNullOrWhiteSpace(root)) yield break;
                string trimmed = root.Trim().Trim('"');
                if (trimmed.EndsWith(".exe", StringComparison.OrdinalIgnoreCase))
                    trimmed = Path.GetDirectoryName(trimmed);
                if (string.IsNullOrWhiteSpace(trimmed)) yield break;

                yield return Path.Combine(trimmed, "api", "redist");
                yield return trimmed;
            }

            var roots = new List<string>();

            // 1. Explicit environment override
            string envDir = Environment.GetEnvironmentVariable("SOLIDWORKS_INSTALL_DIR");
            if (!string.IsNullOrWhiteSpace(envDir))
                roots.Add(envDir);

            // 2. Running SolidWorks process (guarantees exact version match when SW is open)
            try
            {
                foreach (Process proc in Process.GetProcessesByName("SLDWORKS"))
                {
                    try
                    {
                        string exePath = proc.MainModule?.FileName;
                        if (!string.IsNullOrWhiteSpace(exePath))
                            roots.Add(Path.GetDirectoryName(exePath));
                    }
                    catch { }
                    finally { proc.Dispose(); }
                }
            }
            catch { }

            // 3. COM LocalServer32 registration for SldWorks.Application
            try
            {
                using (RegistryKey clsidKey = Registry.ClassesRoot.OpenSubKey(@"SldWorks.Application\CLSID"))
                {
                    string clsid = clsidKey?.GetValue(null) as string;
                    if (!string.IsNullOrWhiteSpace(clsid))
                    {
                        using (RegistryKey serverKey = Registry.ClassesRoot.OpenSubKey($@"CLSID\{clsid}\LocalServer32"))
                        {
                            string cmd = serverKey?.GetValue(null) as string;
                            if (!string.IsNullOrWhiteSpace(cmd))
                            {
                                string exe = ExtractExecutablePath(cmd);
                                if (!string.IsNullOrWhiteSpace(exe))
                                    roots.Add(Path.GetDirectoryName(exe));
                            }
                        }
                    }
                }
            }
            catch { }

            // 4. HKLM SolidWorks Setup keys (newest version first)
            try
            {
                using (RegistryKey swKey = Registry.LocalMachine.OpenSubKey(@"SOFTWARE\SolidWorks"))
                {
                    if (swKey != null)
                    {
                        string[] subNames = swKey.GetSubKeyNames();
                        Array.Sort(subNames, StringComparer.OrdinalIgnoreCase);
                        Array.Reverse(subNames);
                        foreach (string sub in subNames)
                        {
                            if (!sub.StartsWith("SOLIDWORKS", StringComparison.OrdinalIgnoreCase))
                                continue;
                            using (RegistryKey setupKey = swKey.OpenSubKey(sub + @"\Setup"))
                            {
                                string folder = setupKey?.GetValue("SolidWorks Folder") as string;
                                if (!string.IsNullOrWhiteSpace(folder))
                                    roots.Add(folder);
                            }
                        }
                    }
                }
            }
            catch { }

            // 5. Common install roots
            roots.Add(@"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS");
            roots.Add(@"D:\Program Files\SOLIDWORKS Corp\SOLIDWORKS");
            roots.Add(@"E:\Program Files\SOLIDWORKS Corp\SOLIDWORKS");

            foreach (string root in roots)
            {
                foreach (string dir in ExpandRoot(root))
                {
                    if (seen.Add(dir) && Directory.Exists(dir))
                        yield return dir;
                }
            }

            // 6. Application base directory as final fallback
            string baseDir = AppDomain.CurrentDomain.BaseDirectory;
            if (!string.IsNullOrWhiteSpace(baseDir) && seen.Add(baseDir) && Directory.Exists(baseDir))
                yield return baseDir;
        }

        private static string ExtractExecutablePath(string command)
        {
            string trimmed = command.Trim();
            if (trimmed.StartsWith("\""))
            {
                int endQuote = trimmed.IndexOf('"', 1);
                return endQuote > 1 ? trimmed.Substring(1, endQuote - 1) : null;
            }
            int exeIdx = trimmed.IndexOf(".exe", StringComparison.OrdinalIgnoreCase);
            return exeIdx > 0 ? trimmed.Substring(0, exeIdx + 4) : trimmed;
        }
    }
}
