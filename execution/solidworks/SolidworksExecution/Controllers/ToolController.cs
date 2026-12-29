using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Net;
using System.Net.Http;
using System.Web.Http;
using SolidworksExecution.Infrastructure;
using SolidworksExecution.Models;
using SolidworksExecution.Services;

namespace SolidworksExecution.Controllers
{
    [RoutePrefix("api/tool")]
    public class ToolController : ApiController
    {
        // Process-unique execution server identity for cross-request evidence binding.
        public static readonly string ServerInstanceId = Guid.NewGuid().ToString("D");

        // v0.7.0: Cached last COM health snapshot for non-blocking GET /health when STA thread is busy.
        private static readonly object _healthCacheLock = new object();
        private static Dictionary<string, object> _lastComHealth = null;

        private readonly SolidWorksService _service;
        private readonly IOperationGuard _guard;

        public ToolController() : this(OperationGuard.Instance) { }

        public ToolController(IOperationGuard guard)
        {
            _guard = guard;
            _service = new SolidWorksService(guard);
        }

        // Read-only resync endpoint: returns the current authoritative state_version
        // WITHOUT a state_version check or increment. The adapter calls this to recover
        // from a desync (e.g. the execution server was restarted after a rebuild).
        [HttpGet]
        [Route("state")]
        public HttpResponseMessage GetState()
        {
            return Request.CreateResponse(HttpStatusCode.OK, new
            {
                stateVersion = _guard.GetCurrentStateVersion(),
                server_instance = ServerInstanceId
            });
        }

        // Health endpoint (P0.6 + v0.7.0 non-blocking). `~/` escapes the api/tool prefix → GET /health.
        // If the single STA thread is busy executing a long CAD call, returns 200 OK immediately with
        // busy=true, busy_tool, busy_elapsed_s, queue_depth, and the cached COM snapshot instead of
        // queueing behind the long call and timing out.
        [HttpGet]
        [Route("~/health")]
        public HttpResponseMessage Health()
        {
            var info = new Dictionary<string, object>
            {
                ["status"] = "UP",
                ["stateVersion"] = _guard.GetCurrentStateVersion(),
                ["server_instance"] = ServerInstanceId,
                ["serverTimeUtc"] = DateTime.UtcNow.ToString("o"),
            };
            string busyTool;
            double busyElapsed;
            int queueDepth;
            try
            {
                var modalDialogs = SolidWorksService.InspectModalDialogs();
                info["modal_dialog_blocking"] = modalDialogs.Count > 0;
                info["modal_dialogs"] = modalDialogs;
            }
            catch { }
            if (StaExecutor.Instance.TryGetBusyStatus(out busyTool, out busyElapsed, out queueDepth))
            {
                info["busy"] = true;
                info["busy_tool"] = busyTool;
                info["busy_elapsed_s"] = Math.Round(busyElapsed, 2);
                info["queue_depth"] = queueDepth;
                lock (_healthCacheLock)
                {
                    if (_lastComHealth != null)
                    {
                        foreach (var kv in _lastComHealth) info[kv.Key] = kv.Value;
                    }
                    else
                    {
                        info["comAttached"] = false;
                        info["comStatus"] = "unknown_sta_busy_no_snapshot";
                    }
                }
                ExecLog.Write($"<- health UP busy=True tool={busyTool} elapsed={info["busy_elapsed_s"]}s queue={queueDepth}");
                return Request.CreateResponse(HttpStatusCode.OK, info);
            }
            info["busy"] = false;
            info["queue_depth"] = queueDepth;
            try
            {
                var com = StaExecutor.Instance.Run(() => _service.GetHealthInfo(), "health");
                lock (_healthCacheLock)
                {
                    _lastComHealth = new Dictionary<string, object>(com);
                }
                foreach (var kv in com) info[kv.Key] = kv.Value;
            }
            catch (Exception ex)
            {
                info["comAttached"] = false;
                info["comError"] = ex.Message;
            }
            object attached;
            info.TryGetValue("comAttached", out attached);
            ExecLog.Write($"<- health UP busy=False comAttached={attached}");
            return Request.CreateResponse(HttpStatusCode.OK, info);
        }

        // Lifecycle bootstrap (ensure_ready). `~/` escapes the api/tool prefix → POST /ensure_ready.
        // POST because it is side-effecting: it launches SolidWorks via COM if it isn't running.
        // Distinct from /health (a read-only probe) — this one makes the environment ready. Does NOT
        // open/create a document. Runs on the STA thread (touches COM) and never 500s (a launch
        // failure is reported as comAttached=false). Not part of the state_version/idempotency
        // envelope — it's a lifecycle call, not a CAD operation.
        [HttpPost]
        [Route("~/ensure_ready")]
        public HttpResponseMessage EnsureReady()
        {
            var info = new Dictionary<string, object>
            {
                ["status"] = "UP",
                ["stateVersion"] = _guard.GetCurrentStateVersion(),
                ["server_instance"] = ServerInstanceId,
                ["serverTimeUtc"] = DateTime.UtcNow.ToString("o"),
            };
            try
            {
                var com = StaExecutor.Instance.Run(() => _service.EnsureReady(), "ensure_ready");
                lock (_healthCacheLock)
                {
                    _lastComHealth = new Dictionary<string, object>(com);
                }
                foreach (var kv in com) info[kv.Key] = kv.Value;
            }
            catch (Exception ex)
            {
                info["comAttached"] = false;
                info["ensureError"] = ex.Message;
            }
            object attached, launched;
            info.TryGetValue("comAttached", out attached);
            info.TryGetValue("swLaunched", out launched);
            ExecLog.Write($"<- ensure_ready UP comAttached={attached} swLaunched={launched}");
            return Request.CreateResponse(HttpStatusCode.OK, info);
        }

        // Polling must never queue behind the STA. Keep only recent write receipts.
        private static readonly object ReceiptLock = new object();
        private static readonly Dictionary<string, object> Receipts =
            new Dictionary<string, object>(StringComparer.OrdinalIgnoreCase);
        private static readonly Dictionary<string, DateTimeOffset> RunningStartedAt =
            new Dictionary<string, DateTimeOffset>(StringComparer.OrdinalIgnoreCase);
        private static readonly Queue<string> Finished = new Queue<string>();

        private const string RunningRecoveryHint =
            "SolidWorks executes COM on a single STA thread (in-flight calls cannot be cancelled). " +
            "Poll get_operation_status; if sldworks_responding=false or hung on a helical cut, " +
            "terminate SLDWORKS.exe and call ensure_ready() before retrying with near_tangent_policy='snap'.";

        [HttpGet]
        [Route("operations/{id}")]
        public HttpResponseMessage Operation(string id)
        {
            string key = (id ?? "").Trim();
            object receipt;
            DateTimeOffset startedAt = default(DateTimeOffset);
            bool hasStart = false;
            lock (ReceiptLock)
            {
                if (!Receipts.TryGetValue(key, out receipt))
                    return Request.CreateResponse(HttpStatusCode.NotFound, new
                    {
                        status = "UNKNOWN",
                        operationId = key,
                        server_instance = ServerInstanceId,
                    });
                if (IsRunningReceipt(receipt))
                    hasStart = RunningStartedAt.TryGetValue(key, out startedAt);
            }
            if (IsRunningReceipt(receipt))
            {
                double? elapsedS = hasStart
                    ? (double?)Math.Round((DateTimeOffset.UtcNow - startedAt).TotalSeconds, 1)
                    : null;
                int? swPid = null;
                bool? swResponding = null;
                try
                {
                    var procs = Process.GetProcessesByName("SLDWORKS");
                    if (procs != null && procs.Length > 0)
                    {
                        swPid = procs[0].Id;
                        swResponding = procs[0].Responding;
                    }
                }
                catch { }
                var toolProp = receipt.GetType().GetProperty("tool");
                var opTool = toolProp?.GetValue(receipt) as string;
                return Request.CreateResponse(HttpStatusCode.OK, new
                {
                    status = "RUNNING",
                    operationId = key,
                    tool = opTool,
                    server_instance = ServerInstanceId,
                    elapsed_s = elapsedS,
                    sldworks_pid = swPid,
                    sldworks_responding = swResponding,
                    recovery_hint = RunningRecoveryHint,
                });
            }
            return Request.CreateResponse(HttpStatusCode.OK, receipt);
        }

        private static bool IsRunningReceipt(object obj)
        {
            if (obj == null) return false;
            if (obj is ExecutionResponse er)
                return string.Equals(er.Status, "RUNNING", StringComparison.OrdinalIgnoreCase);
            var prop = obj.GetType().GetProperty("status") ?? obj.GetType().GetProperty("Status");
            var val = prop?.GetValue(obj) as string;
            return string.Equals(val, "RUNNING", StringComparison.OrdinalIgnoreCase);
        }

        private static void Finish(string id, object receipt)
        {
            lock (ReceiptLock)
            {
                Receipts[id] = receipt;
                RunningStartedAt.Remove(id);
                Finished.Enqueue(id);
                while (Finished.Count > 512)
                {
                    string evictId = Finished.Dequeue();
                    if (!Receipts.TryGetValue(evictId, out var cur) || !IsRunningReceipt(cur))
                        Receipts.Remove(evictId);
                }
            }
        }

        [HttpPost]
        [Route("execute")]
        public HttpResponseMessage Execute([FromBody] ToolRequest request)
        {
            if (request == null || string.IsNullOrEmpty(request.OperationId) || string.IsNullOrEmpty(request.Tool))
                return Request.CreateResponse(HttpStatusCode.BadRequest,
                    new { error = "operation_id and tool are required." });

            ExecLog.Write($"-> {request.Tool} op={request.OperationId} sv={request.StateVersion}");

            bool track = !request.Tool.StartsWith("analyze_", StringComparison.Ordinal)
                && !string.Equals(request.Tool, "list_documents", StringComparison.Ordinal);
            if (track)
            {
                lock (ReceiptLock)
                {
                    if (Receipts.TryGetValue(request.OperationId, out var prior))
                        return Request.CreateResponse(HttpStatusCode.Conflict, prior);
                    Receipts[request.OperationId] = new
                    {
                        status = "RUNNING",
                        operationId = request.OperationId,
                        tool = request.Tool,
                        server_instance = ServerInstanceId,
                    };
                    RunningStartedAt[request.OperationId] = DateTimeOffset.UtcNow;
                }
            }
            ExecutionResponse response;

            try
            {
                // All COM-touching work runs on the single dedicated STA thread (P0.1) — OWIN request
                // threads are MTA, which made sheet-metal calls return null and add_edge_feature deadlock.
                string opLabel = request.Tool;
                var pObj = request.Params as Newtonsoft.Json.Linq.JObject;
                string atype = pObj?.Value<string>("analysis_type");
                if (!string.IsNullOrEmpty(atype)) opLabel = $"{request.Tool}({atype})";
                response = StaExecutor.Instance.Run(() =>
                {
                    bool prevCip = _service.TrySetCommandInProgress(true);
                    try
                    {
                        return Dispatch(request);
                    }
                    finally
                    {
                        if (!prevCip) _service.TrySetCommandInProgress(false);
                    }
                }, opLabel);
            }
            catch (System.Exception ex)
            {
                if (track) Finish(request.OperationId, new
                {
                    status = "UNKNOWN",
                    operationId = request.OperationId,
                    error = ex.Message,
                    server_instance = ServerInstanceId,
                });
                ExecLog.Write($"<- {request.Tool} UNHANDLED {ex.GetType().Name}: {ex.Message}\n{ex.StackTrace}");
                return Request.CreateResponse(HttpStatusCode.InternalServerError,
                    new { error = ex.Message });
            }

            if (response == null)
            {
                if (track) Finish(request.OperationId, new
                {
                    status = "UNKNOWN",
                    operationId = request.OperationId,
                    server_instance = ServerInstanceId,
                });
                ExecLog.Write($"<- {request.Tool} UNKNOWN_TOOL");
                return Request.CreateResponse(HttpStatusCode.BadRequest,
                    new { error = $"Unknown tool: {request.Tool}" });
            }

            if (string.IsNullOrEmpty(response.ServerInstance))
                response.ServerInstance = ServerInstanceId;

            if (response.Status == "FAILED")
            {
                // Add the transport-independent tool identity even when a service failure path did not
                // populate optional diagnostic fields itself.
                if (response.Error != null && string.IsNullOrEmpty(response.Error.Tool))
                    response.Error.Tool = request.Tool;
                ExecLog.Write($"<- {request.Tool} FAILED {response.Error?.Code}: {response.Error?.Message} " +
                    $"stage={response.Error?.Stage} hresult={response.Error?.HResult} " +
                    $"selected={response.Error?.SelectedCount} required={response.Error?.RequiredCount}");
            }
            else
                ExecLog.Write($"<- {request.Tool} {response.Status} sv={response.StateVersion}");

            if (track)
            {
                if (response.Status == "FAILED" && response.Error?.Code == "INVALID_STATE_VERSION")
                {
                    lock (ReceiptLock)
                    {
                        Receipts.Remove(request.OperationId);
                    }
                }
                else
                {
                    Finish(request.OperationId, response);
                }
            }
            return Request.CreateResponse(HttpStatusCode.OK, response);
        }

        // Routes a tool request to its service method. Runs on the STA thread (see Execute).
        // Returns null for an unknown tool so the caller can emit the BadRequest response.
        private ExecutionResponse Dispatch(ToolRequest request)
        {
            switch (request.Tool)
            {
                case "open_new_part":          return _service.OpenNewPart(request);
                case "open_document":          return _service.OpenDocument(request);
                case "create_sketch":          return _service.CreateSketch(request);
                case "create_3d_sketch":       return _service.Create3DSketch(request);
                case "exit_sketch":            return _service.ExitSketch(request);
                case "add_sketch_entity":      return _service.AddSketchEntity(request);
                case "add_3d_sketch_entity":   return _service.Add3DSketchEntity(request);
                case "add_sketch_entities":    return _service.AddSketchEntities(request);
                case "delete_sketch_entity":   return _service.DeleteSketchEntity(request);
                case "create_helix":           return _service.CreateHelix(request);
                case "surface_feature":        return _service.SurfaceFeature(request);
                case "surface_finish_feature": return _service.SurfaceFinishFeature(request);
                case "add_dimension":          return _service.AddDimension(request);
                case "add_sketch_constraint":  return _service.AddSketchConstraint(request);
                case "add_edge_feature":       return _service.AddEdgeFeature(request);
                case "shell_feature":          return _service.ShellFeature(request);
                case "create_rib":             return _service.CreateRib(request);
                case "create_drawing":         return _service.CreateDrawing(request);
                case "add_drawing_view":       return _service.AddDrawingView(request);
                case "add_flat_pattern_view":  return _service.AddFlatPatternView(request);
                case "add_drawing_dimension":  return _service.AddDrawingDimension(request);
                case "auto_dimension_drawing": return _service.AutoDimensionDrawing(request);
                case "auto_center_marks":      return _service.AutoCenterMarks(request);
                case "add_hole_callout":       return _service.AddHoleCallout(request);
                case "add_section_view":       return _service.AddSectionView(request);
                case "save_document":          return _service.SaveDocument(request);
                case "export_document":        return _service.ExportDocument(request);
                case "batch_export":           return _service.BatchExport(request);
                case "extrude_feature":        return _service.ExtrudeFeature(request);
                case "create_hole_wizard":     return _service.CreateHoleWizard(request);
                case "create_cosmetic_thread": return _service.CreateCosmeticThread(request);
                case "verify_state":           return _service.VerifyState(request);
                case "list_documents":         return _service.ListDocuments(request);
                case "close_document":         return _service.CloseDocument(request);
                case "analyze_model":          return _service.AnalyzeModel(request);
                case "capture_reference_evidence": return _service.CaptureReferenceEvidence(request);
                case "analyze_slddrw_test":    return _service.AnalyzeDrawing(request);
                case "get_selection":          return _service.GetSelection(request);
                case "edit_sketch":            return _service.EditSketch(request);
                case "add_reference_geometry": return _service.AddReferenceGeometry(request);
                case "create_pattern":         return _service.CreatePattern(request);
                case "set_part_material":      return _service.SetPartMaterial(request);
                case "sheet_metal_feature":    return _service.SheetMetalFeature(request);
                case "modify_dimension":       return _service.ModifyDimension(request);
                case "edit_feature":           return _service.EditFeature(request);
                case "delete_feature":         return _service.DeleteFeature(request);
                case "activate_document":      return _service.ActivateDocument(request);
                case "analyze_assembly":       return _service.AnalyzeAssembly(request);
                case "open_new_assembly":      return _service.OpenNewAssembly(request);
                case "insert_component":       return _service.InsertComponent(request);
                case "insert_components":      return _service.InsertComponents(request);
                case "create_component_pattern": return _service.CreateComponentPattern(request);
                case "set_component_transform": return _service.SetComponentTransform(request);
                case "set_component_fixed":    return _service.SetComponentFixed(request);
                case "add_mate":               return _service.AddMateTool(request);
                case "add_mates":              return _service.AddMatesTool(request);
                case "create_belt_chain":      return _service.CreateBeltChainTool(request);
                case "save_body_as_part":      return _service.SaveBodyAsPart(request);
                case "recognize_features":     return _service.RecognizeFeatures(request);
                case "capture_view":           return _service.CaptureView(request);
                case "set_body_appearance":    return _service.SetBodyAppearance(request);
                case "set_component_appearance": return _service.SetComponentAppearance(request);
                case "check_coincidence":      return _service.CheckCoincidence(request);
                default:                       return null;
            }
        }
    }
}
