using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Runtime.InteropServices;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;
using SolidworksExecution.Infrastructure;
using SolidworksExecution.Models;

namespace SolidworksExecution.Services
{
    public partial class SolidWorksService
    {
        private readonly IOperationGuard _guard;
        // v0.8.2: Static STA-owned COM reference so ToolController's per-request SolidWorksService instances
        // reuse the live RCW (especially direct RCWs from cold EnsureReady launch) instead of re-attaching
        // via ROT on every single HTTP request. All COM access is serialized on StaExecutor's single STA thread.
        private static ISldWorks _solidWorks;
        private static string _cachedMcpVersion;
        private static string _cachedExeSha256;
        private static string _cachedExeBuildTimeUtc;

        private static void EnsureExeIdentityCached()
        {
            if (_cachedExeSha256 != null) return;
            try
            {
                string loc = System.Reflection.Assembly.GetExecutingAssembly().Location;
                if (!string.IsNullOrEmpty(loc) && System.IO.File.Exists(loc))
                {
                    using (var sha = System.Security.Cryptography.SHA256.Create())
                    using (var fs = System.IO.File.OpenRead(loc))
                    {
                        var hash = sha.ComputeHash(fs);
                        _cachedExeSha256 = BitConverter.ToString(hash).Replace("-", "").ToLowerInvariant();
                    }
                    _cachedExeBuildTimeUtc = System.IO.File.GetLastWriteTimeUtc(loc).ToString("O");
                    // Walk up up to 6 parent dirs looking for VERSION file.
                    string dir = System.IO.Path.GetDirectoryName(loc);
                    for (int i = 0; i < 6 && !string.IsNullOrEmpty(dir); i++)
                    {
                        string vp = System.IO.Path.Combine(dir, "VERSION");
                        if (System.IO.File.Exists(vp))
                        {
                            string v = System.IO.File.ReadAllText(vp).Trim();
                            if (!string.IsNullOrEmpty(v)) { _cachedMcpVersion = v; break; }
                        }
                        dir = System.IO.Path.GetDirectoryName(dir);
                    }
                }
            }
            catch { }
            if (_cachedExeSha256 == null) _cachedExeSha256 = "";
            if (_cachedExeBuildTimeUtc == null) _cachedExeBuildTimeUtc = "";
            if (_cachedMcpVersion == null)
            {
                try
                {
                    var attrs = System.Reflection.Assembly.GetExecutingAssembly()
                        .GetCustomAttributes(typeof(System.Reflection.AssemblyInformationalVersionAttribute), false);
                    if (attrs != null && attrs.Length > 0 &&
                        attrs[0] is System.Reflection.AssemblyInformationalVersionAttribute iva &&
                        !string.IsNullOrWhiteSpace(iva.InformationalVersion))
                    {
                        _cachedMcpVersion = iva.InformationalVersion.Trim();
                    }
                }
                catch { }
            }
            if (_cachedMcpVersion == null)
                _cachedMcpVersion = System.Reflection.Assembly.GetExecutingAssembly().GetName().Version?.ToString() ?? "0.27.2";
        }

        public bool IsConnected { get; private set; }

        public SolidWorksService(IOperationGuard guard)
        {
            _guard = guard;
        }

        // SolidWorks COM must be called from an STA thread.
        // Ensure the calling thread is STA (e.g. [STAThread] on Main, or a dedicated STA thread).
        public bool Connect()
        {
            try
            {
                _solidWorks = (ISldWorks)Marshal.GetActiveObject("SldWorks.Application");
                IsConnected = true;
                EnsureVisible(); // the user must ALWAYS see what the automation does
                return true;
            }
            catch (COMException)
            {
                IsConnected = false;
                return false;
            }
        }

        // Force the attached SolidWorks instance to be on-screen and user-controllable.
        // GetActiveObject binds to whatever instance is first in the COM Running Object Table — which
        // can be a headless/COM-launched instance with NO window (Visible=false). If we silently drove
        // that one, the user would watch a different window and see nothing happen (observed live: two
        // SLDWORKS processes, the older one window-less). Policy (for now): every instance we touch is
        // made visible. Best-effort — a visibility failure must never break the attach or a tool call.
        private void EnsureVisible()
        {
            try
            {
                if (_solidWorks == null) return;
                if (!_solidWorks.Visible) _solidWorks.Visible = true;
                _solidWorks.UserControl = true;
            }
            catch { /* visibility is best-effort; never fail over it */ }
        }

        // v0.9.4: Out-of-process COM performance (SolidWorks API recommendation for standalone EXEs).
        // Without CommandInProgress=true, SW2024 flushes idle UI notifications between every COM call
        // (15.8s for GetComponents(true), 14.3s for 74x Name2, >750s for 808 faces). With it enabled
        // around each STA tool call: 46ms (343x), 24ms (596x), 498ms (>1000x). Always restored in finally.
        public bool TrySetCommandInProgress(bool value)
        {
            if (_solidWorks == null) return false;
            try
            {
                bool prev = _solidWorks.CommandInProgress;
                if (prev != value) _solidWorks.CommandInProgress = value;
                return prev;
            }
            catch { return false; }
        }

        private bool EnsureConnected()
        {
            if (_solidWorks != null)
            {
                try
                {
                    // v0.5.3: Detect dead COM proxy (e.g. RPC 0x800706BE after SolidWorks crash/restart)
                    // and transparently reset + re-attach via ROT without restarting the execution server.
                    _solidWorks.RevisionNumber();
                    return true;
                }
                catch
                {
                    ExecLog.Write("EnsureConnected: stale COM proxy detected (RPC failure); resetting and re-attaching via ROT...");
                    _solidWorks = null;
                    IsConnected = false;
                }
            }
            return Connect();
        }

        // The PIDs of every LIVE running SolidWorks, regardless of whether COM can see them.
        // v0.20.2 (P0-1): Filter out dead/zombie kernel process objects (HasExited or HandleCount == 0
        // or Threads.Count == 0) that Windows keeps around until handles close — otherwise a terminated
        // zombie PID permanently blocks EnsureReady() from launching a healthy SolidWorks instance.
        private static List<int> SolidWorksProcesses()
        {
            var alive = new List<int>();
            try
            {
                foreach (var p in Process.GetProcessesByName("SLDWORKS"))
                {
                    try
                    {
                        if (p.HasExited) continue;
                        if (p.HandleCount <= 0) continue;
                        if (p.Threads.Count <= 0) continue;
                        alive.Add(p.Id);
                    }
                    catch
                    {
                        // Access-denied on an elevated or zombie process: check MainWindowHandle fallback;
                        // a dead zombie has MainWindowHandle == 0 and 0 handles, so skip if inaccessible & windowless.
                        try
                        {
                            if (p.MainWindowHandle != IntPtr.Zero) alive.Add(p.Id);
                        }
                        catch { }
                    }
                }
            }
            catch { }
            return alive;
        }

        // Poll for a FRESH ROT attach until `timeout`. Used both after launching (the app needs time
        // before it is usable) and instead of launching when a process already exists but has not
        // registered yet. Gates on a real call, not mere registration, because that is what the next
        // tool call will do. Sets `_solidWorks` on success so the caller can read doc/version off it.
        private bool RetryAttach(TimeSpan timeout)
        {
            var deadline = DateTime.UtcNow + timeout;
            while (true)
            {
                try
                {
                    var probe = (ISldWorks)Marshal.GetActiveObject("SldWorks.Application");
                    probe.RevisionNumber(); // confirms responsive, not just registered
                    _solidWorks = probe;
                    EnsureVisible();
                    return true;
                }
                catch
                {
                    if (DateTime.UtcNow >= deadline) return false;
                    System.Threading.Thread.Sleep(1000); // still spinning up / COM server busy
                }
            }
        }

        // Health probe (P0.6): attempts a fresh COM attach and reports whether SolidWorks is reachable
        // plus the active document title. Must run on the STA thread (it touches COM via Connect()).
        // Returns a dictionary so no new compiled type is needed (old-style csproj).
        public Dictionary<string, object> GetHealthInfo()
        {
            EnsureExeIdentityCached();
            var result = new Dictionary<string, object>();
            result["mcp_version"] = _cachedMcpVersion;
            if (!string.IsNullOrEmpty(_cachedExeSha256))
                result["exe_sha256"] = _cachedExeSha256;
            if (!string.IsNullOrEmpty(_cachedExeBuildTimeUtc))
                result["exe_build_time_utc"] = _cachedExeBuildTimeUtc;
            bool attached = Connect();
            result["comAttached"] = attached;
            if (attached)
            {
                try
                {
                    var d = _solidWorks.IActiveDoc2 as IModelDoc2;
                    result["activeDocument"] = d != null ? d.GetTitle() : null;
                }
                catch { /* attached but couldn't read the active doc — leave it unset */ }
                try
                {
                    result["swVersion"] = _solidWorks.RevisionNumber();
                }
                catch { /* best-effort read-only version probe */ }
            }
            // Duplicate/hidden-instance diagnostic (KNOWN-LIMITATIONS #14). A count > 1 is the
            // condition under which automation can drive an instance the user is not watching, and a
            // count > 0 while comAttached is false is the ROT-vs-process disagreement that used to
            // spawn another. windowless>0 names the specific bad case: an instance with no window.
            try
            {
                var allProcs = Process.GetProcessesByName("SLDWORKS");
                var liveIds = new HashSet<int>(SolidWorksProcesses());
                var liveProcs = allProcs.Where(p => liveIds.Contains(p.Id)).ToArray();
                var zombiePids = allProcs.Where(p => !liveIds.Contains(p.Id)).Select(p => p.Id).ToArray();
                result["solidworksProcessCount"] = liveProcs.Length;
                result["solidworksPids"] = liveProcs.Select(p => p.Id).ToArray();
                result["solidworksWindowless"] = liveProcs.Count(p =>
                {
                    try { return p.MainWindowHandle == IntPtr.Zero; } catch { return true; }
                });
                if (zombiePids.Length > 0)
                    result["zombieProcessPids"] = zombiePids;
            }
            catch { /* diagnostic only — never fail /health over it */ }
            try
            {
                var dialogs = InspectModalDialogs();
                result["modal_dialog_blocking"] = dialogs.Count > 0;
                result["modal_dialogs"] = dialogs;
            }
            catch { }
            return result;
        }

        // Lifecycle bootstrap (ensure_ready): unlike GetHealthInfo (read-only probe), this LAUNCHES
        // SolidWorks via COM when it isn't already running, then waits until a fresh ROT attach
        // succeeds — because every real tool call re-attaches on a new service instance via
        // GetActiveObject, that is the exact readiness gate that matters. Does NOT open/create any
        // document (assembly/drawing contexts come later — opening a part here would be wrong).
        // Must run on the STA thread (touches COM). Returns a plain dictionary (old-style csproj).
        public Dictionary<string, object> EnsureReady()
        {
            var result = new Dictionary<string, object>();
            bool launched = false;
            bool attached = Connect();

            if (!attached)
            {
                // SINGLE-INSTANCE DISCIPLINE (KNOWN-LIMITATIONS #14, 2026-07-30). A failed attach does
                // NOT mean SolidWorks is absent: Marshal.GetActiveObject only sees the COM Running
                // Object Table, and a RUNNING instance can be missing from our view of it — it is still
                // starting up and has not registered yet, or it runs at a different integrity level
                // (started elevated while this server is not, or vice versa), or it is wedged in a modal
                // dialog. Launching in those cases produced a SECOND SLDWORKS.exe, which is what the
                // user actually sees. So: only CreateInstance when NO SolidWorks process exists at all.
                var running = SolidWorksProcesses();
                if (running.Count > 0)
                {
                    // One (or more) IS running but the ROT attach failed. Retry the attach — the common
                    // benign case is an instance mid-startup — and NEVER launch another.
                    attached = RetryAttach(TimeSpan.FromSeconds(30));
                    IsConnected = attached;
                    if (!attached)
                    {
                        var dlgList = InspectModalDialogs();
                        result["modal_dialog_blocking"] = dlgList.Count > 0;
                        result["modal_dialogs"] = dlgList;
                        string dlgHint = "";
                        if (dlgList.Count > 0)
                        {
                            var parts = dlgList.Select(d =>
                            {
                                string dt = d.ContainsKey("title") ? (d["title"]?.ToString() ?? "") : "";
                                string dx = d.ContainsKey("text") ? (d["text"]?.ToString() ?? "") : "";
                                return string.IsNullOrEmpty(dx) ? dt : $"{dt}: {dx}";
                            }).ToArray();
                            dlgHint = " Blocking modal dialog(s) detected: [" + string.Join(" || ", parts) + "].";
                        }
                        result["comAttached"] = false;
                        result["swLaunched"] = false;
                        result["solidworksProcessCount"] = running.Count;
                        result["ensureError"] =
                            "SolidWorks IS running (PID " + string.Join(", ", running.Select(p => p.ToString()).ToArray()) +
                            ") but COM attach via the Running Object Table failed after 30s." + dlgHint + " A second instance was " +
                            "deliberately NOT launched (KNOWN-LIMITATIONS #14). Most likely causes, in order: " +
                            "(1) SolidWorks is elevated/'Run as administrator' while this execution server is not " +
                            "(or the reverse) — the ROT is not shared across integrity levels, so run both the same way; " +
                            "(2) SolidWorks is still loading, or is blocked on a modal dialog / license prompt — clear it and retry; " +
                            "(3) the instance never registered in the ROT. Check: Get-Process SLDWORKS | Select Id, MainWindowHandle, MainWindowTitle";
                        return result;
                    }
                }
                else
                {
                    // Genuinely nothing running — start it out-of-process via COM and make it visible.
                    try
                    {
                        var progType = Type.GetTypeFromProgID("SldWorks.Application");
                        if (progType == null)
                            throw new Exception("SldWorks.Application ProgID is not registered. Is SolidWorks installed?");

                        _solidWorks = (ISldWorks)Activator.CreateInstance(progType);
                        EnsureVisible(); // visible + user-controllable from the moment it launches
                        launched = true;

                        // Wait up to 45s for a fresh ROT attach; if ROT hasn't registered yet, probe the RCW directly.
                        attached = RetryAttach(TimeSpan.FromSeconds(45));
                        if (!attached && _solidWorks != null)
                        {
                            try
                            {
                                _solidWorks.RevisionNumber();
                                EnsureVisible();
                                attached = true;
                                result["rotWarning"] = "attached via CreateInstance RCW (not yet registered in ROT)";
                            }
                            catch { attached = false; }
                        }

                        // v0.5.0 (B4-2): If our own cold-launched instance wedged without a window or ROT entry,
                        // terminate ONLY that newly spawned headless process and retry once cleanly.
                        if (!attached)
                        {
                            bool killedWedged = false;
                            foreach (var proc in System.Diagnostics.Process.GetProcessesByName("SLDWORKS"))
                            {
                                try
                                {
                                    if (proc.MainWindowHandle == IntPtr.Zero)
                                    {
                                        proc.Kill();
                                        proc.WaitForExit(5000);
                                        killedWedged = true;
                                    }
                                }
                                catch { }
                            }
                            if (killedWedged)
                            {
                                System.Threading.Thread.Sleep(2000);
                                _solidWorks = (ISldWorks)Activator.CreateInstance(progType);
                                EnsureVisible();
                                attached = RetryAttach(TimeSpan.FromSeconds(45));
                                if (!attached && _solidWorks != null)
                                {
                                    try
                                    {
                                        _solidWorks.RevisionNumber();
                                        EnsureVisible();
                                        attached = true;
                                        result["rotWarning"] = "attached via CreateInstance RCW after cold-start recovery";
                                    }
                                    catch { attached = false; }
                                }
                                result["coldStartRecovered"] = attached;
                            }
                        }
                        IsConnected = attached;
                    }
                    catch (Exception ex)
                    {
                        result["comAttached"] = false;
                        result["swLaunched"] = false;
                        result["launchError"] = ex.Message;
                        return result;
                    }
                }
            }

            result["comAttached"] = attached;
            result["swLaunched"] = launched;
            try
            {
                var dialogs = InspectModalDialogs();
                result["modal_dialog_blocking"] = dialogs.Count > 0;
                result["modal_dialogs"] = dialogs;
            }
            catch { }
            if (attached)
            {
                try
                {
                    var d = _solidWorks.IActiveDoc2 as IModelDoc2;
                    result["activeDocument"] = d != null ? d.GetTitle() : null;
                    result["swVersion"] = _solidWorks.RevisionNumber();
                }
                catch { /* attached but couldn't read doc/version — leave unset */ }
            }
            else if (!result.ContainsKey("launchError"))
            {
                // Launched but never became responsive within the wait window.
                result["launchError"] = "SolidWorks was launched but did not become responsive within the timeout.";
            }
            return result;
        }

        public ExecutionResponse OpenNewPart(ToolRequest request)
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
                string templatePath = p != null ? p.Value<string>("template_path") : null;
                ClosePreviousUnsavedDocumentIfRequested(p);
                ClearBodyLineage();

                if (string.IsNullOrEmpty(templatePath))
                {
                    // Ask SolidWorks for the user-configured default part template (locale-agnostic)
                    templatePath = _solidWorks.GetUserPreferenceStringValue(
                        (int)swUserPreferenceStringValue_e.swDefaultTemplatePart);
                }

                if (string.IsNullOrEmpty(templatePath) || !System.IO.File.Exists(templatePath))
                {
                    // Fallback: scan the standard templates folder for any .prtdot file
                    string templatesDir = System.IO.Path.Combine(
                        System.Environment.GetFolderPath(System.Environment.SpecialFolder.CommonApplicationData),
                        "SolidWorks");
                    var found = System.IO.Directory.GetFiles(templatesDir, "*.prtdot",
                        System.IO.SearchOption.AllDirectories);
                    if (found.Length == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "TEMPLATE_NOT_FOUND",
                            "No part template (.prtdot) found. Set a default template in SolidWorks → Tools → Options → Default Templates.");
                    templatePath = found[0];
                }

                object doc = _solidWorks.NewDocument(templatePath, 0, 0, 0);
                var modelDoc = doc as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DOCUMENT_CREATION_FAILED",
                        $"SolidWorks NewDocument returned null. Template used: '{templatePath}'. Ensure SolidWorks → Tools → Options → Default Templates has a valid part template configured.");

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

        // open_document — open an EXISTING file from disk (the counterpart to open_new_part, which only
        // makes a BLANK doc). Native .sldprt/.sldasm/.slddrw open directly; foreign .ipt/.CATPart/STEP/etc.
        // import as a PART via SolidWorks 3D Interconnect / translators (install/license dependent — a
        // failure returns a clear OPEN_FAILED so the caller can defer that sample, per the drawing plan).
        // Bumps state_version (a new active document is established), same effect class as open_new_part.
        public ExecutionResponse OpenDocument(ToolRequest request)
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
                string filePath = p != null ? p.Value<string>("file_path") : null;
                if (string.IsNullOrEmpty(filePath))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "file_path is required.");
                // v0.12.2 / v0.27.2: Normalize forward slashes AND Windows 8.3 short paths (e.g.
                // ADMINI~1 -> Administrator) before OpenDoc6/LoadFile4.
                filePath = NormalizeLongPath(filePath.Replace('/', '\\'));
                if (!System.IO.File.Exists(filePath))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "FILE_NOT_FOUND", $"No file at '{filePath}'.");
                ClearBodyLineage();

                // Document type from the extension. swconst values inlined as constants (ADR-018).
                string ext = System.IO.Path.GetExtension(filePath).ToLowerInvariant();
                int docType;
                switch (ext)
                {
                    case ".sldasm": docType = (int)swDocumentTypes_e.swDocASSEMBLY; break;
                    case ".slddrw": docType = (int)swDocumentTypes_e.swDocDRAWING; break;
                    // .sldprt AND foreign part formats (.ipt/.CATPart/.step/.stp/.iges/.igs/.x_t/.x_b/...)
                    // open as a PART (3D Interconnect imports the foreign ones).
                    default: docType = (int)swDocumentTypes_e.swDocPART; break;
                }

                int errors = 0, warnings = 0;
                var modelDoc = _solidWorks.OpenDoc6(filePath, docType,
                    (int)swOpenDocOptions_e.swOpenDocOptions_Silent, "", ref errors, ref warnings) as IModelDoc2;

                // FOREIGN-FORMAT staged fallback (2026-07-09, proven live): with 3D Interconnect OFF,
                // OpenDoc6 does NOT import foreign files — it returns null with the misleading
                // errors=2097152 (swFileRequiresRepairError; observed on both .step and NX .prt).
                // Stage 2: LoadFile4 = the CLASSIC translator import (STEP/IGES; content decides
                // part vs assembly). Stage 3: NX/Creo/CATIA native formats have no classic
                // translator — they REQUIRE Interconnect, so enable it (documented prerequisite,
                // swMultiCAD_Enable3DInterconnect=691) and retry OpenDoc6 once; left ON afterwards
                // (the steady state for mixed-CAD sample folders).
                bool foreign = ext != ".sldprt" && ext != ".sldasm" && ext != ".slddrw";
                string openPath = "OpenDoc6";
                // as_assembly=true (foreign only): the file is an ASSEMBLY STEP/etc. The classic
                // translator (LoadFile4) imports an assembly STEP as a MULTIBODY PART (proven live
                // 2026-07-09 on Fixture Assembly.step) — only 3D Interconnect maps it to a real
                // assembly with components. Enable the toggle just for this open and RESTORE it
                // after, so foreign PART opens elsewhere keep their proven classic-import behavior.
                bool asAssembly = p.Value<bool?>("as_assembly") ?? false;
                if (modelDoc == null && foreign)
                {
                    // v0.20.2 (P0-2): Wrap the entire foreign-format import flow in a single try/finally
                    // so user preferences 691 (3D Interconnect) and 758 (ApplyOnlyToParts) are ALWAYS
                    // restored on both success and failure (never permanently mutated on OPEN_FAILED).
                    bool prior691 = false;
                    bool prior758 = false;
                    try { prior691 = _solidWorks.GetUserPreferenceToggle(691); } catch { }
                    try { prior758 = _solidWorks.GetUserPreferenceToggle(758); } catch { }
                    try
                    {
                        if (asAssembly)
                        {
                            if (!prior691) _solidWorks.SetUserPreferenceToggle(691, true);
                            if (prior758) _solidWorks.SetUserPreferenceToggle(758, false);
                            errors = 0; warnings = 0;
                            modelDoc = _solidWorks.OpenDoc6(filePath, (int)swDocumentTypes_e.swDocASSEMBLY,
                                (int)swOpenDocOptions_e.swOpenDocOptions_Silent, "", ref errors, ref warnings) as IModelDoc2;
                            openPath = "OpenDoc6+3DInterconnect(as_assembly)";
                            ExecLog.Write($"open_document(as_assembly): prior691={prior691} onlyParts758={prior758} errors={errors} warnings={warnings} null={modelDoc == null}");
                        }
                        if (modelDoc == null)
                        {
                            // Classic translator path (restore 691 temporarily if we toggled it for asAssembly)
                            if (asAssembly && !prior691) _solidWorks.SetUserPreferenceToggle(691, false);
                            int lfErrors = 0;
                            modelDoc = _solidWorks.LoadFile4(filePath, "r", null, ref lfErrors) as IModelDoc2;
                            openPath = "LoadFile4";
                            if (modelDoc == null)
                            {
                                _solidWorks.SetUserPreferenceToggle(691, true);
                                if (asAssembly && prior758) _solidWorks.SetUserPreferenceToggle(758, false);
                                ExecLog.Write("open_document: enabled 3D Interconnect (toggle 691) for foreign-format import retry");
                                errors = 0; warnings = 0;
                                int retryType = asAssembly ? (int)swDocumentTypes_e.swDocASSEMBLY : docType;
                                modelDoc = _solidWorks.OpenDoc6(filePath, retryType,
                                    (int)swOpenDocOptions_e.swOpenDocOptions_Silent, "", ref errors, ref warnings) as IModelDoc2;
                                openPath = asAssembly ? "OpenDoc6+3DInterconnect(as_assembly_retry)" : "OpenDoc6+3DInterconnect";
                            }
                        }
                    }
                    finally
                    {
                        try { _solidWorks.SetUserPreferenceToggle(691, prior691); } catch { }
                        try { _solidWorks.SetUserPreferenceToggle(758, prior758); } catch { }
                    }
                }

                if (modelDoc == null)
                {
                    if (!foreign)
                    {
                        string hint = errors == 2097152
                            ? "errors=2097152 (swFileRequiresRepairError) on a native SOLIDWORKS file often indicates a transient COM session error or stale '~$' lock file when the file itself is intact; check list_documents / session health or restart SOLIDWORKS and retry (do NOT convert native .SLDPRT/.SLDASM to STEP)."
                            : $"OpenDoc6 failed on native SOLIDWORKS file (errors={errors}, warnings={warnings}). Verify the file is not locked or corrupted and that the SOLIDWORKS session is healthy.";
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "OPEN_FAILED",
                            $"Could not open native SOLIDWORKS file '{filePath}' (OpenDoc6 errors={errors}, warnings={warnings}). {hint}");
                    }
                    string foreignHint = (ext == ".step" || ext == ".stp")
                        ? "Check SolidWorks 3D Interconnect / STEP translator settings or open once via UI and save as .SLDPRT/.SLDASM."
                        : "For foreign files this usually means no usable translator; convert to STEP or open via UI.";
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "OPEN_FAILED",
                        $"Could not open '{filePath}' (OpenDoc6 errors={errors}, then LoadFile4 also null for foreign formats). {foreignHint}");
                }
                ExecLog.Write($"open_document: '{System.IO.Path.GetFileName(filePath)}' via {openPath}");

                string typeName = modelDoc is IDrawingDoc ? "DRAWING"
                                : modelDoc is IAssemblyDoc ? "ASSEMBLY" : "PART";

                // ALREADY-OPEN gotcha (the 2026-07-05 PENDING bug, fixed 2026-07-07): OpenDoc6 on an
                // already-open file returns its IModelDoc2 but does NOT activate it — the previously
                // active document silently stays active, so follow-up reads (analyze/save_analysis)
                // hit the WRONG doc. Explicitly activate what we just opened, then verify.
                int actErr = 0;
                _solidWorks.ActivateDoc3(modelDoc.GetTitle(), false, 1 /* swDontRebuildActiveDoc */, ref actErr);
                var nowActive = _solidWorks.IActiveDoc2 as IModelDoc2;
                // Title normalization: an imported doc's title can gain/lose its extension between
                // reads ('Butterfly_valve' vs 'Butterfly_valve.prt' — observed live on an NX
                // import). Compare extension-stripped, case-insensitive.
                Func<string, string> baseTitle = t =>
                    (System.IO.Path.GetFileNameWithoutExtension(t ?? "") ?? "").ToLowerInvariant();
                if (nowActive == null || baseTitle(nowActive.GetTitle()) != baseTitle(modelDoc.GetTitle()))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "ACTIVATE_FAILED",
                        $"Opened '{modelDoc.GetTitle()}' but could not make it the ACTIVE document " +
                        $"(active is '{nowActive?.GetTitle()}').");

                if (nowActive is IPartDoc openedPartDoc)
                    SeedBodyLineageFromPart(openedPartDoc);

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
                        DocumentType = typeName,
                        ActiveSketch = null,
                        Features = new List<string> { System.IO.Path.GetFileName(filePath) },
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

        // Name of the LAST feature in the tree (creation-order detection for void-returning
        // feature APIs like InsertRib). Null-safe.
        private static string LastFeatureName(IModelDoc2 modelDoc)
        {
            try
            {
                object[] all = modelDoc.FeatureManager.GetFeatures(true) as object[];
                if (all == null || all.Length == 0) return null;
                return (all[all.Length - 1] as IFeature)?.Name;
            }
            catch { return null; }
        }

        public ExecutionResponse VerifyState(ToolRequest request)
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
                {
                    bool allowEmpty = (request.Params as JObject)?.Value<bool?>("allow_empty") ?? false;
                    if (!allowEmpty)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks. Pass allow_empty=true when an empty session is an expected state.");
                    // Explicit empty-session probe: read-only, verified, and no state-version bump.
                    return new ExecutionResponse
                    {
                        OperationId = request.OperationId,
                        Status = "COMPLETED",
                        Verified = true,
                        StateVersion = _guard.GetCurrentStateVersion(),
                        CadState = new CadState
                        {
                            StateVersion = _guard.GetCurrentStateVersion(),
                            ActiveDocument = null,
                            ActiveDocumentPath = null,
                            DocumentType = null,
                            ActiveSketch = null,
                            Features = new List<string>(),
                            Dimensions = new List<string>()
                        },
                        Error = null
                    };
                }

                var featureNames = new List<string>();
                object[] rawFeatures = modelDoc.FeatureManager.GetFeatures(true) as object[];
                if (rawFeatures != null)
                {
                    foreach (var f in rawFeatures)
                    {
                        var feat = f as IFeature;
                        if (feat != null)
                            featureNames.Add(feat.Name);
                    }
                }

                var activeSketch = modelDoc.SketchManager.ActiveSketch;

                string activeConfig = null;
                try
                {
                    var cfg = modelDoc.ConfigurationManager?.ActiveConfiguration;
                    if (cfg != null && !string.IsNullOrEmpty(cfg.Name))
                        activeConfig = cfg.Name;
                }
                catch { }

                bool? isDirty = null;
                try { isDirty = modelDoc.GetSaveFlag(); } catch { }

                string swVersion = null;
                try { swVersion = _solidWorks?.RevisionNumber(); } catch { }

                // VerifyState does NOT increment StateVersion and does NOT call RegisterCompleted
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
                        DocumentType = modelDoc is IDrawingDoc ? "DRAWING"
                                     : modelDoc is IAssemblyDoc ? "ASSEMBLY" : "PART",
                        ActiveSketch = activeSketch != null ? (activeSketch as IFeature)?.Name : null,
                        ActiveConfiguration = activeConfig,
                        IsDirty = isDirty,
                        SolidWorksVersion = swVersion,
                        UpdateStamp = modelDoc.GetUpdateStamp(),
                        Features = featureNames,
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

        // v0.3.6: shared multi-document helpers for save_document, close_document, analyze_model,
        // analyze_assembly, list_documents, and open_new_part/assembly(close_previous).
        private IModelDoc2 FindOpenDocument(string documentRef, out string errCode, out string errMsg)
        {
            errCode = null;
            errMsg = null;
            if (string.IsNullOrWhiteSpace(documentRef))
                return _solidWorks.IActiveDoc2 as IModelDoc2;

            string query = documentRef.Trim();
            var openDocs = _solidWorks.GetDocuments() as Array;
            var all = new List<IModelDoc2>();
            if (openDocs != null)
            {
                foreach (var obj in openDocs)
                {
                    var d = obj as IModelDoc2;
                    if (d != null) all.Add(d);
                }
            }

            bool looksLikePath = query.Contains("\\") || query.Contains("/") || System.IO.Path.IsPathRooted(query);
            if (looksLikePath)
            {
                string normQuery = System.IO.Path.GetFullPath(query);
                foreach (var d in all)
                {
                    string dp = d.GetPathName();
                    if (!string.IsNullOrEmpty(dp) &&
                        string.Equals(System.IO.Path.GetFullPath(dp), normQuery, StringComparison.OrdinalIgnoreCase))
                        return d;
                }
                errCode = "DOCUMENT_NOT_FOUND";
                errMsg = $"No open SolidWorks document matches path '{normQuery}'. Call list_documents to inspect currently open documents.";
                return null;
            }

            var exactTitle = new List<IModelDoc2>();
            var stemMatches = new List<IModelDoc2>();
            string queryStem = System.IO.Path.GetFileNameWithoutExtension(query);
            foreach (var d in all)
            {
                string title = d.GetTitle() ?? "";
                if (string.Equals(title, query, StringComparison.OrdinalIgnoreCase))
                    exactTitle.Add(d);
                else if (string.Equals(System.IO.Path.GetFileNameWithoutExtension(title), queryStem, StringComparison.OrdinalIgnoreCase))
                    stemMatches.Add(d);
            }
            if (exactTitle.Count == 1) return exactTitle[0];
            if (exactTitle.Count > 1)
            {
                errCode = "AMBIGUOUS_DOCUMENT_REFERENCE";
                errMsg = $"Multiple open documents match title '{query}'. Pass the full file path instead.";
                return null;
            }
            if (stemMatches.Count == 1) return stemMatches[0];
            if (stemMatches.Count > 1)
            {
                errCode = "AMBIGUOUS_DOCUMENT_REFERENCE";
                errMsg = $"Multiple open documents share title stem '{queryStem}'. Pass the exact title or full file path.";
                return null;
            }

            errCode = "DOCUMENT_NOT_FOUND";
            errMsg = $"No open SolidWorks document matches '{query}'. Call list_documents to inspect currently open documents.";
            return null;
        }

        private void ClosePreviousUnsavedDocumentIfRequested(JObject p)
        {
            bool closePrevious = p != null && (p.Value<bool?>("close_previous") ?? false);
            if (!closePrevious) return;
            var prev = _solidWorks.IActiveDoc2 as IModelDoc2;
            if (prev == null) return;
            // Safety guard: ONLY auto-close UNSAVED temporary documents (empty GetPathName).
            // Never silently discard a saved document on disk.
            if (!string.IsNullOrEmpty(prev.GetPathName())) return;
            string prevTitle = prev.GetTitle();
            if (!string.IsNullOrEmpty(prevTitle))
            {
                ExecLog.Write($"close_previous: closing unsaved temporary doc '{prevTitle}'");
                _solidWorks.CloseDoc(prevTitle);
            }
        }

        private static string GetDocTypeString(IModelDoc2 doc)
        {
            if (doc == null) return null;
            if (doc is IDrawingDoc) return "DRAWING";
            if (doc is IAssemblyDoc) return "ASSEMBLY";
            if (doc is IPartDoc) return "PART";
            return "UNKNOWN";
        }

        public ExecutionResponse ListDocuments(ToolRequest request)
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
                var activeDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var openDocs = _solidWorks.GetDocuments() as Array;
                var docsArray = new JArray();
                int visibleCount = 0;
                if (openDocs != null)
                {
                    foreach (var obj in openDocs)
                    {
                        var doc = obj as IModelDoc2;
                        if (doc == null) continue;
                        bool isActive = false;
                        try
                        {
                            isActive = activeDoc != null && _solidWorks.IsSame(activeDoc, doc) == (int)swObjectEquality.swObjectSame;
                        }
                        catch
                        {
                            isActive = activeDoc != null &&
                                string.Equals(activeDoc.GetTitle(), doc.GetTitle(), StringComparison.OrdinalIgnoreCase);
                        }
                        string cfgName = null;
                        try { cfgName = doc.ConfigurationManager?.ActiveConfiguration?.Name; } catch { }
                        bool? dirty = null;
                        try { dirty = doc.GetSaveFlag(); } catch { }
                        bool visible = isActive;
                        try { visible = doc.Visible; } catch { }
                        if (visible) visibleCount++;
                        docsArray.Add(new JObject
                        {
                            ["title"] = doc.GetTitle() ?? "",
                            ["path"] = doc.GetPathName() ?? "",
                            ["type"] = GetDocTypeString(doc),
                            ["is_active"] = isActive,
                            ["visible"] = visible,
                            ["dirty"] = dirty,
                            ["configuration"] = cfgName
                        });
                    }
                }

                var payload = new JObject
                {
                    ["count"] = docsArray.Count,
                    ["visible_count"] = visibleCount,
                    ["active_document"] = activeDoc?.GetTitle(),
                    ["active_document_path"] = activeDoc?.GetPathName(),
                    ["documents"] = docsArray
                };

                // Read-only — no state bump (same pattern as VerifyState/AnalyzeModel).
                return new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion(),
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion(),
                        ActiveDocument = activeDoc?.GetTitle(),
                        ActiveDocumentPath = activeDoc?.GetPathName(),
                        DocumentType = GetDocTypeString(activeDoc),
                        ActiveSketch = null,
                        Features = new List<string> { payload.ToString(Newtonsoft.Json.Formatting.None) },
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

        // v0.26.9: Safe-close guard — CloseDoc / CloseAllDocuments(true) can block synchronously on
        // native 'Save changes to ...?' modal dialogs when docs were dirtied (e.g. SOLIDWORKS CAM add-in,
        // prior rollback/rebuild). Runs on a background watchdog thread ONLY when save=false and only
        // clicks 'No' (button ID 7 / caption No/否) on SLDWORKS-owned save prompts.
        private static int CloseGuardInvoke(System.Action action)
        {
            lock (CloseGuardLogSync) { CloseGuardLastDismissedTexts.Clear(); }
            using (var stopEvt = new System.Threading.ManualResetEventSlim(false))
            {
                int dismissedCount = 0;
                var sync = new object();
                var th = new System.Threading.Thread(() =>
                {
                    var sw = System.Diagnostics.Stopwatch.StartNew();
                    while (!stopEvt.IsSet && sw.ElapsedMilliseconds < 120000)
                    {
                        try
                        {
                            int n = CloseGuardScanAndDismissOnce();
                            if (n > 0) { lock (sync) { dismissedCount += n; } }
                        }
                        catch { }
                        stopEvt.Wait(200);
                    }
                });
                th.IsBackground = true;
                th.Start();
                try { action(); }
                finally
                {
                    stopEvt.Set();
                    try { th.Join(2000); } catch { }
                }
                lock (sync) { return dismissedCount; }
            }
        }

        private static readonly object CloseGuardLogSync = new object();
        private static readonly List<string> CloseGuardLastDismissedTexts = new List<string>();

        // v0.34.1 (P2-8): Non-blocking Win32 scan of visible #32770 modal dialogs owned by SLDWORKS.
        // Never clicks or mutates anything; safe to call from /health even while the STA thread is busy.
        public static List<Dictionary<string, object>> InspectModalDialogs()
        {
            var found = new List<Dictionary<string, object>>();
            try
            {
                var pids = new HashSet<int>(Process.GetProcessesByName("SLDWORKS").Select(p => p.Id));
                if (pids.Count == 0) return found;
                var dlgHandles = new List<Tuple<IntPtr, int>>();
                CloseGuardEnumProc topCb = (hWnd, lParam) =>
                {
                    try
                    {
                        if (!CloseGuardIsWindowVisible(hWnd)) return true;
                        uint pid;
                        CloseGuardGetWindowThreadProcessId(hWnd, out pid);
                        if (!pids.Contains((int)pid)) return true;
                        var cls = new System.Text.StringBuilder(64);
                        CloseGuardGetClassName(hWnd, cls, cls.Capacity);
                        if (cls.ToString() == "#32770")
                            dlgHandles.Add(Tuple.Create(hWnd, (int)pid));
                    }
                    catch { }
                    return true;
                };
                CloseGuardEnumWindows(topCb, IntPtr.Zero);
                GC.KeepAlive(topCb);

                foreach (var item in dlgHandles)
                {
                    var d = item.Item1;
                    var titleBuf = new System.Text.StringBuilder(256);
                    try { CloseGuardGetWindowText(d, titleBuf, titleBuf.Capacity); } catch { }
                    var statics = new List<string>();
                    var buttons = new List<string>();
                    CloseGuardEnumProc childCb = (ch, lParam) =>
                    {
                        try
                        {
                            var cls = new System.Text.StringBuilder(64);
                            CloseGuardGetClassName(ch, cls, cls.Capacity);
                            var txt = new System.Text.StringBuilder(512);
                            CloseGuardGetWindowText(ch, txt, txt.Capacity);
                            string s = (txt.ToString() ?? "").Trim();
                            if (string.IsNullOrEmpty(s)) return true;
                            if (cls.ToString() == "Static") statics.Add(s);
                            else if (cls.ToString() == "Button") buttons.Add(s);
                        }
                        catch { }
                        return true;
                    };
                    CloseGuardEnumChildWindows(d, childCb, IntPtr.Zero);
                    GC.KeepAlive(childCb);
                    string joined = string.Join(" | ", statics);
                    if (joined.Length > 400) joined = joined.Substring(0, 400);
                    found.Add(new Dictionary<string, object>
                    {
                        ["pid"] = item.Item2,
                        ["title"] = (titleBuf.ToString() ?? "").Trim(),
                        ["text"] = joined,
                        ["buttons"] = buttons
                    });
                }
            }
            catch { }
            return found;
        }

        private static int CloseGuardScanAndDismissOnce()
        {
            int clicked = 0;
            try
            {
                var pids = new HashSet<int>(Process.GetProcessesByName("SLDWORKS").Select(p => p.Id));
                if (pids.Count == 0) return 0;
                var dlgHandles = new List<IntPtr>();
                CloseGuardEnumProc topCb = (hWnd, lParam) =>
                {
                    try
                    {
                        if (!CloseGuardIsWindowVisible(hWnd)) return true;
                        uint pid;
                        CloseGuardGetWindowThreadProcessId(hWnd, out pid);
                        if (!pids.Contains((int)pid)) return true;
                        var cls = new System.Text.StringBuilder(64);
                        CloseGuardGetClassName(hWnd, cls, cls.Capacity);
                        if (cls.ToString() == "#32770") dlgHandles.Add(hWnd);
                    }
                    catch { }
                    return true;
                };
                CloseGuardEnumWindows(topCb, IntPtr.Zero);
                GC.KeepAlive(topCb);

                foreach (var d in dlgHandles)
                {
                    var statics = new List<string>();
                    var noBtns = new List<IntPtr>();
                    CloseGuardEnumProc childCb = (ch, lParam) =>
                    {
                        try
                        {
                            var cls = new System.Text.StringBuilder(64);
                            CloseGuardGetClassName(ch, cls, cls.Capacity);
                            var txt = new System.Text.StringBuilder(512);
                            CloseGuardGetWindowText(ch, txt, txt.Capacity);
                            string s = txt.ToString();
                            if (cls.ToString() == "Static") statics.Add(s);
                            else if (cls.ToString() == "Button")
                            {
                                int id = CloseGuardGetDlgCtrlID(ch);
                                if (id == 7 || s.StartsWith("否") || s.StartsWith("No", StringComparison.OrdinalIgnoreCase))
                                    noBtns.Add(ch);
                            }
                        }
                        catch { }
                        return true;
                    };
                    CloseGuardEnumChildWindows(d, childCb, IntPtr.Zero);
                    GC.KeepAlive(childCb);
                    string joined = string.Join(" | ", statics);
                    bool isSave = joined.Contains("保存改变") || joined.Contains("保存更改") || joined.Contains("Save changes");
                    if (isSave && noBtns.Count > 0)
                    {
                        IntPtr outRes;
                        if (CloseGuardSendMessageTimeout(noBtns[0], 0x00F5, IntPtr.Zero, IntPtr.Zero, 0x0002, 1500, out outRes))
                        {
                            clicked++;
                            lock (CloseGuardLogSync) { CloseGuardLastDismissedTexts.Add(joined); }
                        }
                    }
                }
            }
            catch { }
            return clicked;
        }

        // v0.35.5 (P7): PID-based modal error dialog guard for COM surface operations (e.g. PreTrimSurface /
        // PostTrimSurface). Immune to SW2026 Afx:... vs SW2024 wndclass_desktop main window class differences.
        // STRICT safety exclusion: never clicks Save prompts or any dialog offering Yes/IDYES=6.
        private static List<string> ModalErrorGuardInvoke(System.Action action)
        {
            var dismissed = new List<string>();
            var sync = new object();
            using (var stopEvt = new System.Threading.ManualResetEventSlim(false))
            {
                var th = new System.Threading.Thread(() =>
                {
                    var sw = System.Diagnostics.Stopwatch.StartNew();
                    while (!stopEvt.IsSet && sw.ElapsedMilliseconds < 120000)
                    {
                        try
                        {
                            var local = new List<string>();
                            int n = ModalErrorGuardScanAndDismissOnce(local);
                            if (n > 0) { lock (sync) { dismissed.AddRange(local); } }
                        }
                        catch { }
                        stopEvt.Wait(200);
                    }
                });
                th.IsBackground = true;
                th.Start();
                try { action(); }
                finally
                {
                    stopEvt.Set();
                    try { th.Join(2000); } catch { }
                }
            }
            lock (sync) { return new List<string>(dismissed); }
        }

        private static int ModalErrorGuardScanAndDismissOnce(List<string> dismissed)
        {
            int count = 0;
            try
            {
                var pids = new HashSet<int>(Process.GetProcessesByName("SLDWORKS").Select(p => p.Id));
                if (pids.Count == 0) return 0;
                var dlgHandles = new List<IntPtr>();
                CloseGuardEnumProc topCb = (hWnd, lParam) =>
                {
                    try
                    {
                        if (!CloseGuardIsWindowVisible(hWnd)) return true;
                        uint pid;
                        CloseGuardGetWindowThreadProcessId(hWnd, out pid);
                        if (!pids.Contains((int)pid)) return true;
                        var cls = new System.Text.StringBuilder(64);
                        CloseGuardGetClassName(hWnd, cls, cls.Capacity);
                        if (cls.ToString() == "#32770") dlgHandles.Add(hWnd);
                    }
                    catch { }
                    return true;
                };
                CloseGuardEnumWindows(topCb, IntPtr.Zero);
                GC.KeepAlive(topCb);

                foreach (var d in dlgHandles)
                {
                    var titleBuf = new System.Text.StringBuilder(256);
                    try { CloseGuardGetWindowText(d, titleBuf, titleBuf.Capacity); } catch { }
                    string title = (titleBuf.ToString() ?? "").Trim();
                    var statics = new List<string>();
                    var safeBtns = new List<IntPtr>();
                    bool hasYesBtn = false;
                    CloseGuardEnumProc childCb = (ch, lParam) =>
                    {
                        try
                        {
                            var cls = new System.Text.StringBuilder(64);
                            CloseGuardGetClassName(ch, cls, cls.Capacity);
                            var txt = new System.Text.StringBuilder(512);
                            CloseGuardGetWindowText(ch, txt, txt.Capacity);
                            string s = (txt.ToString() ?? "").Trim();
                            if (cls.ToString() == "Static" && !string.IsNullOrEmpty(s))
                            {
                                statics.Add(s);
                            }
                            else if (cls.ToString() == "Button")
                            {
                                int id = CloseGuardGetDlgCtrlID(ch);
                                if (id == 6 || s.StartsWith("是") || s.StartsWith("Yes", StringComparison.OrdinalIgnoreCase))
                                {
                                    hasYesBtn = true;
                                }
                                else if (id == 1 || id == 2
                                    || s.StartsWith("确定")
                                    || s.StartsWith("OK", StringComparison.OrdinalIgnoreCase)
                                    || s.StartsWith("关闭")
                                    || s.StartsWith("Close", StringComparison.OrdinalIgnoreCase))
                                {
                                    safeBtns.Add(ch);
                                }
                            }
                        }
                        catch { }
                        return true;
                    };
                    CloseGuardEnumChildWindows(d, childCb, IntPtr.Zero);
                    GC.KeepAlive(childCb);

                    string joined = string.Join(" | ", statics);
                    bool isSave = joined.Contains("保存改变") || joined.Contains("保存更改")
                        || joined.Contains("Save changes") || joined.Contains("是否保存");
                    if (isSave || hasYesBtn) continue;

                    IntPtr outRes;
                    bool closed = false;
                    if (safeBtns.Count > 0)
                        closed = CloseGuardSendMessageTimeout(safeBtns[0], 0x00F5, IntPtr.Zero, IntPtr.Zero, 0x0002, 1500, out outRes);
                    if (!closed)
                        closed = CloseGuardSendMessageTimeout(d, 0x0010, IntPtr.Zero, IntPtr.Zero, 0x0002, 1500, out outRes);
                    if (closed)
                    {
                        count++;
                        if (joined.Length > 400) joined = joined.Substring(0, 400);
                        dismissed?.Add($"[{title}] {joined}");
                    }
                }
            }
            catch { }
            return count;
        }

        private delegate bool CloseGuardEnumProc(IntPtr hWnd, IntPtr lParam);
        [DllImport("user32.dll", EntryPoint = "EnumWindows")] private static extern bool CloseGuardEnumWindows(CloseGuardEnumProc lpEnumFunc, IntPtr lParam);
        [DllImport("user32.dll", EntryPoint = "EnumChildWindows")] private static extern bool CloseGuardEnumChildWindows(IntPtr hWndParent, CloseGuardEnumProc lpEnumFunc, IntPtr lParam);
        [DllImport("user32.dll", EntryPoint = "IsWindowVisible")] private static extern bool CloseGuardIsWindowVisible(IntPtr hWnd);
        [DllImport("user32.dll", EntryPoint = "GetWindowThreadProcessId")] private static extern uint CloseGuardGetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
        [DllImport("user32.dll", EntryPoint = "GetClassNameW", CharSet = CharSet.Unicode)] private static extern int CloseGuardGetClassName(IntPtr hWnd, System.Text.StringBuilder lpClassName, int nMaxCount);
        [DllImport("user32.dll", EntryPoint = "GetWindowTextW", CharSet = CharSet.Unicode)] private static extern int CloseGuardGetWindowText(IntPtr hWnd, System.Text.StringBuilder lpString, int nMaxCount);
        [DllImport("user32.dll", EntryPoint = "GetDlgCtrlID")] private static extern int CloseGuardGetDlgCtrlID(IntPtr hWnd);
        [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", CharSet = CharSet.Unicode)] private static extern bool CloseGuardSendMessageTimeout(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam, uint fuFlags, uint uTimeout, out IntPtr lpdwResult);

        public ExecutionResponse CloseDocument(ToolRequest request)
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
                bool save = p != null && (p.Value<bool?>("save") ?? false);
                bool closeAll = p != null && (p.Value<bool?>("close_all") ?? false);
                bool closeAllUnsaved = p != null && (p.Value<bool?>("close_all_unsaved") ?? false);
                string docRef = p?.Value<string>("document");
                string closedTitle = null;
                var extraClosedFeatures = new List<string>();
                int autoDismissedPrompts = 0;
                ClearBodyLineage();

                if (closeAll)
                {
                    // Close EVERYTHING, including invisibly-loaded component docs that a
                    // per-active-doc close loop can never reach (they are never active).
                    // Live lesson: a lingering doc with the same TITLE blocks opening another
                    // folder's same-named part (swFileWithSameTitleAlreadyOpen = 65536) and
                    // keeps files locked on disk. Discards unsaved changes (true).
                    var preTitles = new List<string>();
                    try
                    {
                        var openDocsPre = _solidWorks.GetDocuments() as Array;
                        if (openDocsPre != null)
                        {
                            foreach (var val in openDocsPre)
                            {
                                var od = val as IModelDoc2;
                                if (od == null) continue;
                                try { var t = od.GetTitle(); if (!string.IsNullOrEmpty(t)) preTitles.Add(t); } catch { }
                            }
                        }
                    }
                    catch { }
                    if (save) { _solidWorks.CloseAllDocuments(true); }
                    else { autoDismissedPrompts = CloseGuardInvoke(() => _solidWorks.CloseAllDocuments(true)); }
                    extraClosedFeatures.Add($"closed_all_count={preTitles.Count}");
                    if (preTitles.Count > 0)
                        extraClosedFeatures.Add("closed_titles=" + string.Join(",", preTitles.Take(10)));
                    ClearComponentEntityCache();
                }
                else if (closeAllUnsaved)
                {
                    // v0.27.2 (P09): Close ONLY unsaved temporary documents (empty GetPathName()),
                    // never touching saved disk files or user-opened parts.
                    var unsavedTitles = new List<string>();
                    try
                    {
                        var openDocs = _solidWorks.GetDocuments() as Array;
                        if (openDocs != null)
                        {
                            foreach (var val in openDocs)
                            {
                                var od = val as IModelDoc2;
                                if (od == null) continue;
                                string opath = "";
                                try { opath = od.GetPathName() ?? ""; } catch { }
                                if (string.IsNullOrEmpty(opath))
                                {
                                    try
                                    {
                                        string t = od.GetTitle();
                                        if (!string.IsNullOrEmpty(t)) unsavedTitles.Add(t);
                                    }
                                    catch { }
                                }
                            }
                        }
                    }
                    catch { }
                    int closedUnsaved = 0;
                    var closedNames = new List<string>();
                    foreach (var ut in unsavedTitles)
                    {
                        try
                        {
                            autoDismissedPrompts += CloseGuardInvoke(() => _solidWorks.CloseDoc(ut));
                            closedUnsaved++;
                            closedNames.Add(ut);
                        }
                        catch { }
                    }
                    extraClosedFeatures.Add($"closed_unsaved_count={closedUnsaved}");
                    if (closedNames.Count > 0)
                        extraClosedFeatures.Add("closed_titles=" + string.Join(",", closedNames.Take(10)));
                    ClearComponentEntityCache();
                }
                else
                {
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

                    // IModelDoc2.Close() is not implemented in the interop (throws NotImplementedException);
                    // close via ISldWorks.CloseDoc(title). Persist first when save=true; when save=false,
                    // CloseGuardInvoke handles any native modal save prompts safely.
                    // GetTitle() works for unsaved docs too (e.g. "Part2").
                    string docTitle = modelDoc.GetTitle();
                    closedTitle = docTitle;
                    if (save)
                    {
                        int saveErrors = 0, saveWarnings = 0;
                        modelDoc.Save3((int)swSaveAsOptions_e.swSaveAsOptions_Silent, ref saveErrors, ref saveWarnings);
                    }
                    if (save) { _solidWorks.CloseDoc(docTitle); }
                    else { autoDismissedPrompts = CloseGuardInvoke(() => _solidWorks.CloseDoc(docTitle)); }
                    ClearComponentEntityCache();
                }

                var remainingActive = _solidWorks.IActiveDoc2 as IModelDoc2;
                var closedFeatures = new List<string>();
                if (!string.IsNullOrEmpty(closedTitle))
                    closedFeatures.Add($"closed={closedTitle}");
                if (extraClosedFeatures.Count > 0)
                    closedFeatures.AddRange(extraClosedFeatures);
                if (autoDismissedPrompts > 0)
                {
                    closedFeatures.Add($"auto_dismissed_save_prompts={autoDismissedPrompts}");
                    lock (CloseGuardLogSync)
                    {
                        foreach (var t in CloseGuardLastDismissedTexts.Take(autoDismissedPrompts).ToList())
                            closedFeatures.Add("dismissed_prompt:" + t);
                        CloseGuardLastDismissedTexts.Clear();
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
                        ActiveDocument = remainingActive?.GetTitle(),
                        ActiveDocumentPath = remainingActive?.GetPathName(),
                        DocumentType = GetDocTypeString(remainingActive),
                        ActiveSketch = null,
                        Features = closedFeatures,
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

        public ExecutionResponse SaveDocument(ToolRequest request)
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
                string filePath = p?.Value<string>("file_path");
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

                int saveErrors = 0, saveWarnings = 0;
                bool success;

                if (string.IsNullOrEmpty(filePath))
                {
                    // Save in place — requires the document to already have a path on disk.
                    if (string.IsNullOrEmpty(modelDoc.GetPathName()))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "Document has never been saved; file_path is required for the first save (full path including .sldprt/.sldasm/.slddrw extension).");
                    success = modelDoc.Save3((int)swSaveAsOptions_e.swSaveAsOptions_Silent, ref saveErrors, ref saveWarnings);
                }
                else
                {
                    // SaveAs cannot replace a file owned by ANOTHER open SolidWorks document.
                    // Detect it before touching the target and name the owner instead of returning
                    // an opaque SAVE_FAILED. Saving the current document to its own path is allowed.
                    // v0.26.8: Normalize Windows 8.3 short paths (e.g. ADMINI~1 -> Administrator) via GetLongPathName.
                    string targetPath = NormalizeLongPath(filePath);
                    string currentPath = modelDoc.GetPathName();
                    string normCurrent = string.IsNullOrEmpty(currentPath) ? "" : NormalizeLongPath(currentPath);
                    var openDocuments = _solidWorks.GetDocuments() as Array;
                    if (openDocuments != null)
                        foreach (var value in openDocuments)
                        {
                            var openDoc = value as IModelDoc2;
                            string openPath = openDoc?.GetPathName();
                            if (openDoc == null || string.IsNullOrEmpty(openPath)) continue;
                            string normOpen = NormalizeLongPath(openPath);
                            if (!string.IsNullOrEmpty(normCurrent) &&
                                string.Equals(normOpen, normCurrent, StringComparison.OrdinalIgnoreCase))
                                continue;
                            if (string.Equals(normOpen, targetPath, StringComparison.OrdinalIgnoreCase))
                                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                    "SAVE_TARGET_OPEN",
                                    $"SaveAs target is already open in SolidWorks as '{openDoc.GetTitle()}': {openPath}. Close that document or choose a different target path.",
                                    stage: "validate_save_target");
                        }

                    // SaveAs to an explicit normalized long path. Ensure output directory exists.
                    string dir = System.IO.Path.GetDirectoryName(targetPath);
                    if (!string.IsNullOrEmpty(dir) && !System.IO.Directory.Exists(dir))
                        System.IO.Directory.CreateDirectory(dir);

                    success = modelDoc.Extension.SaveAs3(targetPath,
                        (int)swSaveAsVersion_e.swSaveAsCurrentVersion,
                        (int)swSaveAsOptions_e.swSaveAsOptions_Silent,
                        null, null,
                        ref saveErrors, ref saveWarnings);
                }

                if (!success)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SAVE_FAILED", $"Save failed. Errors: {saveErrors}, Warnings: {saveWarnings}. Ensure the output path is writable and the extension matches the document type (.sldprt/.sldasm/.slddrw).");

                // Saving does not change geometry, but RegisterCompleted advances the operation
                // state version (and SaveAs may change document identity). Return that SAME advanced
                // version; returning the incoming version forces every next adapter call to resync.
                string savedPath = modelDoc.GetPathName();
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
                        DocumentType = modelDoc is IDrawingDoc ? "DRAWING" : (modelDoc is IAssemblyDoc ? "ASSEMBLY" : "PART"),
                        ActiveSketch = null,
                        Features = new List<string> { savedPath },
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

        private bool TryExportSingleFormat(
            IModelDoc2 modelDoc,
            string format,
            ref string filePath,
            out long fileSizeBytes,
            out string errCode,
            out string errMsg)
        {
            fileSizeBytes = 0;
            errCode = null;
            errMsg = null;

            filePath = NormalizeLongPath(filePath);

            // SolidWorks infers the format from the extension; its IGES translator only recognizes
            // .igs (not .iges → SaveAs error 256 swFileSaveAsNotSupported).
            if (format == "IGES" && !filePath.ToLowerInvariant().EndsWith(".igs"))
                filePath = System.IO.Path.ChangeExtension(filePath, "igs");

            string dir = System.IO.Path.GetDirectoryName(filePath);
            if (!string.IsNullOrEmpty(dir) && !System.IO.Directory.Exists(dir))
                System.IO.Directory.CreateDirectory(dir);

            bool restoreStlPrefs = false;
            bool prevOneFile = false;
            bool prevDontTranslate = false;
            if (format == "STL" && modelDoc is IAssemblyDoc)
            {
                prevOneFile = _solidWorks.GetUserPreferenceToggle(
                    (int)swUserPreferenceToggle_e.swSTLComponentsIntoOneFile);
                prevDontTranslate = _solidWorks.GetUserPreferenceToggle(
                    (int)swUserPreferenceToggle_e.swSTLDontTranslateToPositive);
                _solidWorks.SetUserPreferenceToggle(
                    (int)swUserPreferenceToggle_e.swSTLComponentsIntoOneFile, true);
                _solidWorks.SetUserPreferenceToggle(
                    (int)swUserPreferenceToggle_e.swSTLDontTranslateToPositive, true);
                restoreStlPrefs = true;
            }

            int exportErrors = 0;
            int exportWarnings = 0;
            bool success;
            try
            {
                if (format == "PDF")
                {
                    var exportData = _solidWorks.GetExportFileData(
                        (int)swExportDataFileType_e.swExportPdfData) as ExportPdfData;
                    success = modelDoc.Extension.SaveAs3(filePath,
                        (int)swSaveAsVersion_e.swSaveAsCurrentVersion,
                        (int)swSaveAsOptions_e.swSaveAsOptions_Silent,
                        exportData, null,
                        ref exportErrors, ref exportWarnings);
                }
                else
                {
                    success = modelDoc.Extension.SaveAs3(filePath,
                        (int)swSaveAsVersion_e.swSaveAsCurrentVersion,
                        (int)swSaveAsOptions_e.swSaveAsOptions_Silent,
                        null, null,
                        ref exportErrors, ref exportWarnings);
                }
            }
            finally
            {
                if (restoreStlPrefs)
                {
                    try
                    {
                        _solidWorks.SetUserPreferenceToggle(
                            (int)swUserPreferenceToggle_e.swSTLComponentsIntoOneFile, prevOneFile);
                        _solidWorks.SetUserPreferenceToggle(
                            (int)swUserPreferenceToggle_e.swSTLDontTranslateToPositive, prevDontTranslate);
                    }
                    catch { }
                }
            }

            if (!success)
            {
                errCode = "EXPORT_FAILED";
                errMsg = $"SaveAs3 failed for format '{format}'. Errors: {exportErrors}, Warnings: {exportWarnings}. Ensure the output path is writable and the format matches the document type.";
                return false;
            }

            if (!System.IO.File.Exists(filePath))
            {
                string splitDetail = "";
                try
                {
                    if (!string.IsNullOrEmpty(dir) && System.IO.Directory.Exists(dir))
                    {
                        string stem = System.IO.Path.GetFileNameWithoutExtension(filePath);
                        string ext = System.IO.Path.GetExtension(filePath);
                        string[] siblings = System.IO.Directory.GetFiles(dir, stem + "*" + ext);
                        if (siblings.Length > 0)
                        {
                            var sample = new List<string>();
                            for (int i = 0; i < Math.Min(siblings.Length, 10); i++)
                                sample.Add(System.IO.Path.GetFileName(siblings[i]));
                            splitDetail = $" Detected {siblings.Length} sibling file(s): [{string.Join(", ", sample)}].";
                        }
                    }
                }
                catch { }
                errCode = "EXPORT_TARGET_MISSING";
                errMsg = $"SaveAs3 returned success for format '{format}' (warnings={exportWarnings}) but target file does not exist: {filePath}.{splitDetail}";
                return false;
            }

            fileSizeBytes = new System.IO.FileInfo(filePath).Length;
            if (fileSizeBytes <= 0)
            {
                errCode = "EXPORT_EMPTY_FILE";
                errMsg = $"Exported file for format '{format}' is empty (0 bytes): {filePath}.";
                return false;
            }

            return true;
        }

        public ExecutionResponse ExportDocument(ToolRequest request)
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
                string format = p?.Value<string>("format")?.ToUpperInvariant();
                string filePath = p?.Value<string>("file_path");

                if (string.IsNullOrEmpty(format))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "format is required: STEP, IGES, STL, PDF, DWG, DXF.");
                if (string.IsNullOrEmpty(filePath))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "file_path is required (full output path including filename and extension).");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                bool isDrawing = modelDoc is IDrawingDoc;

                // DWG/DXF require a drawing document
                if ((format == "DWG" || format == "DXF") && !isDrawing)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", $"Export format '{format}' requires an active drawing document (not a part). Call create_drawing first.");

                long fileSizeBytes;
                string errCode, errMsg;
                if (!TryExportSingleFormat(modelDoc, format, ref filePath, out fileSizeBytes, out errCode, out errMsg))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode, errMsg, stage: "export_document");

                // Geometry is unchanged, but the operation guard still advances its version when
                // registering completion. Return the advanced value to keep client and server aligned.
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
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = new List<string>(),
                        Dimensions = new List<string>()
                    },
                    ResultGeometry = new Dictionary<string, object>
                    {
                        ["exported_file"] = filePath,
                        ["format"] = format,
                        ["file_size_bytes"] = fileSizeBytes,
                        ["verified_on_disk"] = true
                    },
                    Error = null
                };

                // Register for idempotency; the response already carries the resulting version.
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

        public ExecutionResponse BatchExport(ToolRequest request)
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
                string filePathBase = p?.Value<string>("file_path_base");
                string formatsJson = p?.Value<string>("formats_json");

                if (string.IsNullOrEmpty(filePathBase))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "file_path_base is required (output path without extension, e.g. 'C:/output/mypart').");
                if (string.IsNullOrEmpty(formatsJson))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "formats_json is required (JSON array of format strings, e.g. '[\"STEP\",\"STL\"]').");

                JArray formatArray;
                try { formatArray = JArray.Parse(formatsJson); }
                catch { return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "INVALID_PARAMETER", "formats_json must be a valid JSON array of format strings."); }

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active document found in SolidWorks.");

                bool isDrawing = modelDoc is IDrawingDoc;
                string normBase = NormalizeLongPath(filePathBase);

                var exported = new List<string>();
                var exportedDetails = new List<Dictionary<string, object>>();
                var failed = new List<string>();

                foreach (var fToken in formatArray)
                {
                    string fmt = fToken.Value<string>()?.ToUpperInvariant();
                    if (string.IsNullOrEmpty(fmt)) continue;

                    if ((fmt == "DWG" || fmt == "DXF") && !isDrawing)
                    {
                        failed.Add($"{fmt}:WRONG_DOCUMENT_TYPE");
                        continue;
                    }

                    string ext = fmt == "IGES" ? "igs" : fmt.ToLowerInvariant();
                    string outPath = normBase + "." + ext;

                    long fileSizeBytes;
                    string errCode, errMsg;
                    if (TryExportSingleFormat(modelDoc, fmt, ref outPath, out fileSizeBytes, out errCode, out errMsg))
                    {
                        exported.Add(outPath);
                        exportedDetails.Add(new Dictionary<string, object>
                        {
                            ["format"] = fmt,
                            ["exported_file"] = outPath,
                            ["file_size_bytes"] = fileSizeBytes,
                            ["verified_on_disk"] = true
                        });
                    }
                    else
                    {
                        failed.Add($"{fmt}:{errCode}");
                    }
                }

                if (exported.Count == 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "BATCH_EXPORT_FAILED", $"All exports failed. Details: {string.Join(", ", failed)}");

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
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = new List<string>(),
                        Dimensions = failed.Count > 0 ? new List<string> { $"partial_failures: {string.Join(", ", failed)}" } : new List<string>()
                    },
                    ResultGeometry = new Dictionary<string, object>
                    {
                        ["exported_files"] = exported,
                        ["exports"] = exportedDetails,
                        ["failed"] = failed,
                        ["verified_on_disk"] = true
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
        // activate_document — switch the active SolidWorks document by title.
        // Lifecycle-ish: changes which open doc subsequent ops target, not geometry. Like ensure_ready it
        // does NOT check/bump state_version (it's process-global and the activated doc's geometry is
        // unchanged). Lets a caller compare against another open part without OS window hacks.
        // -----------------------------------------------------------------------
        public ExecutionResponse ActivateDocument(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var p = request.Params as JObject;
                string title = p?.Value<string>("title");
                if (string.IsNullOrEmpty(title))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "title is required (the open document's title, e.g. 'gear' or 'gear.SLDPRT').");

                int errors = 0;
                // 3rd arg = swRebuildOnActivation_e; 1 = swDontRebuildActiveDoc (literal, don't load swconst).
                var doc = _solidWorks.ActivateDoc3(title, false, 1, ref errors) as IModelDoc2;
                if (doc == null &&
                    !title.EndsWith(".SLDPRT", StringComparison.OrdinalIgnoreCase) &&
                    !title.EndsWith(".SLDASM", StringComparison.OrdinalIgnoreCase) &&
                    !title.EndsWith(".SLDDRW", StringComparison.OrdinalIgnoreCase))
                {
                    // Retry with the part extension if the bare title didn't resolve.
                    doc = _solidWorks.ActivateDoc3(title + ".SLDPRT", false, 1, ref errors) as IModelDoc2;
                }
                if (doc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DOCUMENT_NOT_FOUND",
                        $"Could not activate '{title}' (errors={errors}). Pass the exact title of an OPEN document.");

                ExecLog.Write($"activate_document: '{title}' -> active '{doc.GetTitle()}'");
                return new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion(),
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion(),
                        ActiveDocument = doc.GetTitle(),
                        DocumentType = "PART",
                        ActiveSketch = null,
                        Features = new List<string>(),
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

        /// <summary>
        /// Language-independent default-plane selection. SolidWorks localizes the default
        /// plane names (e.g. "Piano frontale" on an Italian install), so SelectByID2
        /// by the English name fails on non-English installs. We first try the given name
        /// (English installs keep working), then fall back to mapping Front/Top/Right to the
        /// first three RefPlane features in tree order (the default planes), selecting the
        /// feature object directly — no name involved.
        /// </summary>
        private bool SelectPlaneFlexible(IModelDoc2 modelDoc, string planeName, bool append, int mark)
        {
            // 1) Try by name (works on English installs, and for explicitly-named planes).
            if (modelDoc.Extension.SelectByID2(planeName, "PLANE", 0, 0, 0, append, mark, null, 0))
                return true;

            // 2) Map a canonical default-plane name to its ordinal among the default planes.
            string n = (planeName ?? string.Empty).ToLowerInvariant();
            int ordinal;
            if (n.Contains("front")) ordinal = 0;
            else if (n.Contains("top")) ordinal = 1;
            else if (n.Contains("right")) ordinal = 2;
            else return false; // not a default plane name we can resolve language-independently

            // 3) Walk the feature tree, collect RefPlane features in order; the first three are
            //    the default planes (Front, Top, Right). Select the Nth directly.
            var features = modelDoc.FeatureManager.GetFeatures(true) as object[];
            if (features == null) return false;

            int seen = 0;
            foreach (var obj in features)
            {
                var feat = obj as IFeature;
                if (feat == null) continue;
                if (feat.GetTypeName2() != "RefPlane") continue;
                if (seen == ordinal)
                {
                    if (!append) modelDoc.ClearSelection2(true);
                    return feat.Select2(append, mark);
                }
                seen++;
            }
            return false;
        }

        // Enumerate every solid body's edges with start/end/MIDPOINT 3D coords (+ length). The midpoint
        // is the natural pick-point for coordinate-based selection (edge_flange ex/ey/ez), so the caller
        // never has to guess where an edge is or reverse-derive the extrude direction. Best-effort per edge.
        // One FeatureCut4 invocation with the full (verbose) parameter list factored out, so the cut path
        // can try a direction / normalCut combination cleanly and retry the flipped direction.
        // APPEND-select the i-th solid-body face with a selection Mark — the up-to-surface end-condition
        // reference for FeatureExtrusion3/FeatureCut4. Same GetBodies2(swSolidBody,true) → GetFaces()
        // enumeration analyze_model(faces) reports and create_sketch(on_face, face_index) walks, so the
        // caller's face index means the same thing everywhere. Mark: per the FeatureExtrusion3 remarks
        // (local sldworksapi.chm) "End condition reference entity = Mark 1" (profile 0, direction edge 16,
        // start reference 32, bodies 8) — matches CodeStack's working up-to-surface example.
        private bool SelectFaceByIndexAppend(IModelDoc2 modelDoc, int faceIndex, int mark)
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
            if (faceIndex < 0 || faceIndex >= allFaces.Count) return false;
            var ent = allFaces[faceIndex] as IEntity;
            if (ent == null) return false;
            var selData = (modelDoc.SelectionManager as ISelectionMgr)?.CreateSelectData();
            if (selData == null) return false;
            selData.Mark = mark;
            return ent.Select4(true, selData);
        }

        // Locate a feature by its exact tree name, walking top-level features AND one level of
        // sub-features (folder contents) — same traversal as analyze's tree walk, so a feature
        // analyze reports can always be found here. Collects every visited name into namesOut for a
        // helpful "available features" error list. Returns null if not found.
        private IFeature FindFeatureByName(IModelDoc2 modelDoc, string name, List<string> namesOut)
        {
            IFeature found = null;
            var feat = modelDoc.FirstFeature() as IFeature;
            int guard = 0;
            while (feat != null && guard++ < 5000)
            {
                if (namesOut != null) namesOut.Add(feat.Name);
                if (found == null && feat.Name == name) found = feat;

                var sub = feat.GetFirstSubFeature() as IFeature;
                int subGuard = 0;
                while (sub != null && subGuard++ < 2000)
                {
                    if (namesOut != null) namesOut.Add(sub.Name);
                    if (found == null && sub.Name == name) found = sub;
                    sub = sub.GetNextSubFeature() as IFeature;
                }

                feat = feat.GetNextFeature() as IFeature;
            }
            return found;
        }

        [System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode, SetLastError = true)]
        private static extern uint GetLongPathName(string lpszShortPath, System.Text.StringBuilder lpszLongPath, uint cchBuffer);

        private static string NormalizeLongPath(string path)
        {
            if (string.IsNullOrWhiteSpace(path)) return "";
            string full = System.IO.Path.GetFullPath(path);
            try
            {
                var sb = new System.Text.StringBuilder(1024);
                uint len = GetLongPathName(full, sb, (uint)sb.Capacity);
                if (len > 0 && len < sb.Capacity) return sb.ToString();
                // Target file may not exist yet (SaveAs to new path) — normalize longest existing ancestor dir
                string dir = System.IO.Path.GetDirectoryName(full);
                string file = System.IO.Path.GetFileName(full);
                if (!string.IsNullOrEmpty(dir))
                {
                    sb.Clear();
                    uint dlen = GetLongPathName(dir, sb, (uint)sb.Capacity);
                    if (dlen > 0 && dlen < sb.Capacity)
                        return System.IO.Path.Combine(sb.ToString(), file);
                }
            }
            catch { }
            return full;
        }

        private ExecutionResponse BuildFailed(string operationId, int stateVersion, string code, string message,
            string stage = null, int? hresult = null, int? selectedCount = null, int? requiredCount = null)
        {
            return new ExecutionResponse
            {
                OperationId = operationId,
                Status = "FAILED",
                Verified = false,
                StateVersion = stateVersion,
                CadState = null,
                Error = new ExecutionError
                {
                    Code = code,
                    Message = message,
                    Stage = stage,
                    HResult = hresult,
                    SelectedCount = selectedCount,
                    RequiredCount = requiredCount
                }
            };
        }
    }
}
