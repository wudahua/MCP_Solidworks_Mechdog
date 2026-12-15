using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.InteropServices;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;
using SolidworksExecution.Infrastructure;
using SolidworksExecution.Models;

namespace SolidworksExecution.Services
{
    // Component batch insertion and post-insert state correction. All writes use the same
    // MCP 13-number transform contract (row-major rotation + translation + scale) and convert
    // explicitly to SolidWorks' native 16-double ArrayData layout.
    public partial class SolidWorksService
    {
        public ExecutionResponse InsertComponent(ToolRequest request)
        {
            // Backward-compatible single-item wrapper. Validation and execution live in ONE batch path.
            var p = request.Params as JObject ?? new JObject();
            var item = new JObject();
            foreach (string key in new[] { "file_path", "x", "y", "z", "config", "fixed", "transform_json" })
                if (p[key] != null) item[key] = p[key].DeepClone();
            var batch = new ToolRequest
            {
                OperationId = request.OperationId,
                Tool = "insert_components",
                StateVersion = request.StateVersion,
                Params = new JObject { ["components_json"] = new JArray(item).ToString(Formatting.None) }
            };
            return InsertComponents(batch);
        }

        private static double[] NativeTransform(string transformJson, double x, double y, double z,
            out string error)
        {
            error = null;
            double[] mcp = { 1, 0, 0, 0, 1, 0, 0, 0, 1, x, y, z, 1 };
            if (!string.IsNullOrWhiteSpace(transformJson) && transformJson != "[]")
            {
                try
                {
                    var values = JArray.Parse(transformJson);
                    // Exactly 13: silently truncating a native 16-array transposes/truncates intent.
                    if (values.Count != 13)
                    {
                        error = "transform_json must contain EXACTLY 13 numbers: row-major 3x3 rotation + translation xyz + scale.";
                        return null;
                    }
                    for (int i = 0; i < 13; i++) mcp[i] = values[i].Value<double>();
                }
                catch (Exception ex)
                {
                    error = "transform_json is not a valid numeric JSON array: " + ex.Message;
                    return null;
                }
            }

            // MCP: row-major R. Native ArrayData: three consecutive axis vectors (column-major R),
            // then translation, scale, and three trailing zeros.
            var native = new double[16];
            native[0] = mcp[0]; native[1] = mcp[3]; native[2] = mcp[6];
            native[3] = mcp[1]; native[4] = mcp[4]; native[5] = mcp[7];
            native[6] = mcp[2]; native[7] = mcp[5]; native[8] = mcp[8];
            native[9] = mcp[9]; native[10] = mcp[10]; native[11] = mcp[11];
            native[12] = mcp[12];
            return native;
        }

        private static bool TransformMatches(JArray actual, double[] expectedNative)
        {
            if (actual == null || actual.Count < 13) return false;
            string error;
            var actualNative = NativeTransform(actual.ToString(Formatting.None), 0, 0, 0, out error);
            if (actualNative == null) return false;
            for (int i = 0; i < 9; i++)
                if (Math.Abs(actualNative[i] - expectedNative[i]) > 1e-6) return false;
            for (int i = 9; i < 12; i++)
                if (Math.Abs(actualNative[i] - expectedNative[i]) > 1e-6) return false;
            return Math.Abs(actualNative[12] - expectedNative[12]) <= 1e-9;
        }

        private static string ApplyFixedState(IModelDoc2 modelDoc, IAssemblyDoc asm,
            IComponent2 comp, bool fixedState)
        {
            if (comp.IsFixed() == fixedState) return null;
            modelDoc.ClearSelection2(true);
            try
            {
                if (!comp.Select4(false, null, false))
                    return $"Could not select component '{comp.Name2}' for fixed-state update.";
                if (fixedState) asm.FixComponent(); else asm.UnfixComponent();
            }
            finally { modelDoc.ClearSelection2(true); }
            return null;
        }

        private ExecutionResponse ComponentWriteResponse(ToolRequest request, IModelDoc2 modelDoc,
            List<string> features, int count)
        {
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
                    DocumentType = "ASSEMBLY",
                    ActiveSketch = null,
                    Features = features,
                    Dimensions = new List<string>()
                },
                ResultGeometry = new JObject { ["component_count"] = count },
                Error = null
            };
            _guard.RegisterCompleted(request.OperationId, response);
            return response;
        }

        private static bool IsDefaultConfigAlias(string cfg)
        {
            if (string.IsNullOrWhiteSpace(cfg)) return true;
            string norm = cfg.Trim().ToLowerInvariant();
            return norm == "default" || norm == "默认" || norm == "по умолчанию";
        }

        private static bool ConfigMatchesOrDefaultAlias(string actual, string expected)
        {
            if (string.IsNullOrEmpty(expected)) return true;
            if (string.Equals(actual, expected, StringComparison.OrdinalIgnoreCase)) return true;
            return IsDefaultConfigAlias(actual) && IsDefaultConfigAlias(expected);
        }

        private static bool RollbackInsertedComponents(IModelDoc2 modelDoc, List<IComponent2> inserted)
        {
            if (modelDoc == null || inserted == null || inserted.Count == 0) return true;
            try
            {
                modelDoc.ClearSelection2(true);
                int selected = 0;
                foreach (var comp in inserted)
                {
                    if (comp == null) continue;
                    if (comp.Select4(true, null, false))
                        selected++;
                }
                if (selected == 0) return false;
                bool deleted = modelDoc.Extension.DeleteSelection2(
                    (int)swDeleteSelectionOptions_e.swDelete_Absorbed);
                modelDoc.EditRebuild3();
                return deleted;
            }
            catch
            {
                return false;
            }
        }

        public ExecutionResponse InsertComponents(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId)) return _guard.GetDuplicate(request.OperationId);
            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION", "Incoming state_version does not match current state.");
            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            int requiredCount = 0;
            int insertedCount = 0;
            try
            {
                var p = request.Params as JObject;
                string json = p?.Value<string>("components_json");
                if (string.IsNullOrWhiteSpace(json))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "components_json is required: a JSON array of component records.");
                JArray items;
                try { items = JArray.Parse(json); }
                catch (Exception ex)
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "components_json is invalid: " + ex.Message);
                }
                if (items.Count == 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "components_json must contain at least one component.");
                requiredCount = items.Count;

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                if (asm == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "insert_components requires an ACTIVE assembly document.");

                var names = new List<string>();
                var configs = new List<string>();
                var fixedFlags = new List<bool?>();
                var coordinateSystems = new List<string>();
                var expected = new List<double[]>();
                // Validate EVERY item before inserting anything.
                for (int i = 0; i < items.Count; i++)
                {
                    var item = items[i] as JObject;
                    string path = item?.Value<string>("file_path");
                    if (string.IsNullOrWhiteSpace(path))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", $"components_json[{i}].file_path is required.",
                            stage: "validate_inputs", requiredCount: requiredCount);
                    path = System.IO.Path.GetFullPath(path);
                    if (!System.IO.File.Exists(path))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FILE_NOT_FOUND", $"components_json[{i}] file not found: {path}",
                            stage: "validate_inputs", requiredCount: requiredCount);
                    string error;
                    // v0.2.8: accept either transform_json (JSON string) OR transform (13-element JSON array or string).
                    string tfJson = item.Value<string>("transform_json");
                    if (string.IsNullOrWhiteSpace(tfJson) && item["transform"] != null)
                        tfJson = item["transform"].Type == JTokenType.String
                            ? item["transform"].Value<string>()
                            : item["transform"].ToString(Formatting.None);
                    var native = NativeTransform(tfJson,
                        item.Value<double?>("x") ?? 0.0,
                        item.Value<double?>("y") ?? 0.0,
                        item.Value<double?>("z") ?? 0.0, out error);
                    if (native == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"components_json[{i}]: {error}",
                            stage: "validate_inputs", requiredCount: requiredCount);
                    names.Add(path);
                    expected.Add(native);
                    configs.Add(item.Value<string>("config") ?? "");
                    fixedFlags.Add(item.Value<bool?>("fixed"));
                    coordinateSystems.Add(item.Value<string>("coordinate_system") ?? "");
                }

                ExecLog.Write($"insert_components: AddComponents3 count={requiredCount}");
                var raw = asm.AddComponents3(names.ToArray(), expected.SelectMany(v => v).ToArray(),
                    coordinateSystems.ToArray()) as Array;
                if (raw == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INSERT_FAILED", "AddComponents3 returned null; no component array was returned.",
                        stage: "insert_components", selectedCount: 0, requiredCount: requiredCount);
                var inserted = new List<IComponent2>();
                foreach (object value in raw) inserted.Add(value as IComponent2);
                insertedCount = inserted.Count(c => c != null);
                if (inserted.Count != requiredCount || insertedCount != requiredCount)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INSERT_INCOMPLETE",
                        $"AddComponents3 returned {insertedCount} usable component(s) out of {requiredCount}; partial insertions may remain.",
                        stage: "insert_components", selectedCount: insertedCount, requiredCount: requiredCount);

                // New occurrences may not expose a usable Transform2 until the first forced rebuild.
                modelDoc.ForceRebuild3(true);
                var insertedNames = string.Join(", ", inserted.Select(c => c.Name2));
                for (int i = 0; i < inserted.Count; i++)
                {
                    var comp = inserted[i];
                    if (!string.IsNullOrEmpty(configs[i]) &&
                        !ConfigMatchesOrDefaultAlias(comp.ReferencedConfiguration, configs[i]))
                        comp.ReferencedConfiguration = configs[i];
                    if (fixedFlags[i].HasValue)
                    {
                        string stateError = ApplyFixedState(modelDoc, asm, comp, fixedFlags[i].Value);
                        if (stateError != null)
                        {
                            bool rb = RollbackInsertedComponents(modelDoc, inserted);
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "FIXED_STATE_FAILED",
                                $"{stateError} rolled_back={rb} inserted_names=[{insertedNames}]",
                                stage: "set_fixed", selectedCount: insertedCount, requiredCount: requiredCount);
                        }
                    }
                }
                modelDoc.EditRebuild3();

                var features = new List<string>();
                for (int i = 0; i < inserted.Count; i++)
                {
                    var comp = inserted[i];
                    var actual = TransformJson(comp);
                    if (!TransformMatches(actual, expected[i]))
                    {
                        bool rb = RollbackInsertedComponents(modelDoc, inserted);
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "TRANSFORM_READBACK_MISMATCH",
                            $"Component '{comp.Name2}' transform differs from the requested value; rolled_back={rb} inserted_names=[{insertedNames}]",
                            stage: "readback", selectedCount: insertedCount, requiredCount: requiredCount);
                    }
                    if (fixedFlags[i].HasValue && comp.IsFixed() != fixedFlags[i].Value)
                    {
                        bool rb = RollbackInsertedComponents(modelDoc, inserted);
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FIXED_STATE_READBACK_MISMATCH",
                            $"Component '{comp.Name2}' fixed={comp.IsFixed()}, expected={fixedFlags[i].Value}; rolled_back={rb} inserted_names=[{insertedNames}]",
                            stage: "readback", selectedCount: insertedCount, requiredCount: requiredCount);
                    }
                    if (!string.IsNullOrEmpty(configs[i]) &&
                        !ConfigMatchesOrDefaultAlias(comp.ReferencedConfiguration, configs[i]))
                    {
                        bool rb = RollbackInsertedComponents(modelDoc, inserted);
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "CONFIG_READBACK_MISMATCH",
                            $"Component '{comp.Name2}' config='{comp.ReferencedConfiguration}', expected='{configs[i]}'; rolled_back={rb} inserted_names=[{insertedNames}]",
                            stage: "readback", selectedCount: insertedCount, requiredCount: requiredCount);
                    }
                    features.Add(comp.Name2);
                    features.Add($"fixed={comp.IsFixed()}");
                    features.Add($"config={comp.ReferencedConfiguration}");
                    features.Add("transform=" + actual.ToString(Formatting.None));
                }
                return ComponentWriteResponse(request, modelDoc, features, inserted.Count);
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message + " Partial component changes may remain.",
                    stage: "insert_components", hresult: ex.HResult,
                    selectedCount: insertedCount, requiredCount: requiredCount);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message + " Partial component changes may remain.",
                    stage: "insert_components", selectedCount: insertedCount, requiredCount: requiredCount);
            }
        }

        public ExecutionResponse SetComponentTransform(ToolRequest request)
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
                string name = p?.Value<string>("component_name");
                if (string.IsNullOrWhiteSpace(name))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "component_name is required (the occurrence Name2).");
                string error;
                var expected = NativeTransform(p?.Value<string>("transform_json"), 0, 0, 0, out error);
                if (expected == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", error, stage: "validate_inputs", requiredCount: 1);
                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                var comp = asm != null ? FindComponentByName(asm, name) : null;
                if (comp == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "COMPONENT_NOT_FOUND", $"No top-level component named '{name}'.", stage: "resolve_component");
                var math = _solidWorks.IGetMathUtility();
                var transform = math.CreateTransform(expected) as MathTransform;
                if (transform == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "TRANSFORM_FAILED", "CreateTransform rejected the converted 16-double array.",
                        stage: "set_transform");
                comp.Transform2 = transform;
                modelDoc.ForceRebuild3(true);
                var actual = TransformJson(comp);
                if (!TransformMatches(actual, expected))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "TRANSFORM_READBACK_MISMATCH", $"Component '{comp.Name2}' did not retain the requested transform.",
                        stage: "readback", selectedCount: 0, requiredCount: 1);
                return ComponentWriteResponse(request, modelDoc,
                    new List<string> { comp.Name2, "transform=" + actual.ToString(Formatting.None) }, 1);
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message, stage: "set_transform", hresult: ex.HResult, requiredCount: 1);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message, stage: "set_transform", requiredCount: 1);
            }
        }

        public ExecutionResponse SetComponentFixed(ToolRequest request)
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
                string name = p?.Value<string>("component_name");
                bool? fixedState = p?.Value<bool?>("fixed");
                if (string.IsNullOrWhiteSpace(name) || !fixedState.HasValue)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "component_name and boolean fixed are required.");
                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                var comp = asm != null ? FindComponentByName(asm, name) : null;
                if (comp == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "COMPONENT_NOT_FOUND", $"No top-level component named '{name}'.", stage: "resolve_component");
                string stateError = ApplyFixedState(modelDoc, asm, comp, fixedState.Value);
                if (stateError != null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "FIXED_STATE_FAILED", stateError, stage: "set_fixed", selectedCount: 0, requiredCount: 1);
                modelDoc.EditRebuild3();
                if (comp.IsFixed() != fixedState.Value)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "FIXED_STATE_READBACK_MISMATCH",
                        $"Component '{comp.Name2}' fixed={comp.IsFixed()}, expected={fixedState.Value}.",
                        stage: "readback", selectedCount: 0, requiredCount: 1);
                return ComponentWriteResponse(request, modelDoc,
                    new List<string> { comp.Name2, $"fixed={comp.IsFixed()}" }, 1);
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ERROR", ex.Message, stage: "set_fixed", hresult: ex.HResult, requiredCount: 1);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message, stage: "set_fixed", requiredCount: 1);
            }
        }
    }
}
