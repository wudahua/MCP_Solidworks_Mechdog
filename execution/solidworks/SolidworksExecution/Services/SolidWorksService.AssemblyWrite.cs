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
            foreach (string key in new[] { "file_path", "x", "y", "z", "config", "fixed", "transform_json", "instance_name" })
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
            double[] c0 = { mcp[0], mcp[3], mcp[6] };
            double[] c1 = { mcp[1], mcp[4], mcp[7] };
            double[] c2 = { mcp[2], mcp[5], mcp[8] };

            // v0.5.4: Validate near-orthonormality (reject shear/degenerate matrices) and apply
            // Gram-Schmidt orthonormalization so 4-decimal TXT rotation matrices (~3e-5 drift)
            // match SolidWorks' internal normalization without triggering TRANSFORM_READBACK_MISMATCH.
            double n0 = Math.Sqrt(c0[0] * c0[0] + c0[1] * c0[1] + c0[2] * c0[2]);
            double n1 = Math.Sqrt(c1[0] * c1[0] + c1[1] * c1[1] + c1[2] * c1[2]);
            double n2 = Math.Sqrt(c2[0] * c2[0] + c2[1] * c2[1] + c2[2] * c2[2]);
            if (Math.Abs(n0 - 1.0) > 0.05 || Math.Abs(n1 - 1.0) > 0.05 || Math.Abs(n2 - 1.0) > 0.05)
            {
                error = $"transform_json rotation columns are not unit-length (norms={n0:F4},{n1:F4},{n2:F4}).";
                return null;
            }
            c0[0] /= n0; c0[1] /= n0; c0[2] /= n0;
            double dot01 = c0[0] * c1[0] + c0[1] * c1[1] + c0[2] * c1[2];
            if (Math.Abs(dot01) > 0.05)
            {
                error = $"transform_json rotation columns 0 and 1 are not orthogonal (dot={dot01:F4}).";
                return null;
            }
            c1[0] -= dot01 * c0[0]; c1[1] -= dot01 * c0[1]; c1[2] -= dot01 * c0[2];
            double n1o = Math.Sqrt(c1[0] * c1[0] + c1[1] * c1[1] + c1[2] * c1[2]);
            if (n1o < 1e-6) { error = "transform_json rotation matrix is singular."; return null; }
            c1[0] /= n1o; c1[1] /= n1o; c1[2] /= n1o;

            // Right-handed third axis c0 x c1; verify it aligns with input c2 (det > 0).
            double[] c2o = {
                c0[1] * c1[2] - c0[2] * c1[1],
                c0[2] * c1[0] - c0[0] * c1[2],
                c0[0] * c1[1] - c0[1] * c1[0]
            };
            double dot2 = c2o[0] * (c2[0] / n2) + c2o[1] * (c2[1] / n2) + c2o[2] * (c2[2] / n2);
            if (dot2 < 0.95)
            {
                error = $"transform_json rotation matrix is not right-handed orthonormal (c2 alignment={dot2:F4}).";
                return null;
            }

            var native = new double[16];
            native[0] = c0[0]; native[1] = c0[1]; native[2] = c0[2];
            native[3] = c1[0]; native[4] = c1[1]; native[5] = c1[2];
            native[6] = c2o[0]; native[7] = c2o[1]; native[8] = c2o[2];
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
            return norm == "default"
                || norm == "默认"
                || norm == "по умолчанию"
                || norm == "varsayılan"
                || norm == "varsayilan"
                || norm == "standard"
                || norm == "par défaut"
                || norm == "par defaut"
                || norm == "既定"
                || norm == "predeterminado"
                || norm == "predeterminada"
                || norm == "기본값"
                || norm == "predefinito";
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
                var instanceNames = new List<string>();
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
                    instanceNames.Add((item.Value<string>("instance_name") ?? "").Trim());
                }

                string asmTitle = modelDoc.GetTitle();
                // v0.9.12: Snapshot already-open document titles so we can close standalone source
                // part windows opened solely by AddComponents3 (prevents open_docs bloat on 80+ comp assemblies).
                var preOpenTitles = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                try
                {
                    var rawDocs = _solidWorks.GetDocuments() as object[];
                    if (rawDocs != null)
                        foreach (var rd in rawDocs)
                            if (rd is IModelDoc2 md && !string.IsNullOrEmpty(md.GetTitle()))
                                preOpenTitles.Add(md.GetTitle());
                }
                catch { }
                if (!string.IsNullOrEmpty(asmTitle)) preOpenTitles.Add(asmTitle);

                ExecLog.Write($"insert_components: AddComponents3 count={requiredCount} asm='{asmTitle}'");
                var raw = asm.AddComponents3(names.ToArray(), expected.SelectMany(v => v).ToArray(),
                    coordinateSystems.ToArray()) as Array;
                // v0.5.10: SW2026 AddComponents3 can activate the opened source part document;
                // deterministically restore the assembly as the active document before rebuild/readback.
                if (!string.IsNullOrEmpty(asmTitle))
                {
                    int actErr = 0;
                    _solidWorks.ActivateDoc3(asmTitle, false, (int)swRebuildOnActivation_e.swDontRebuildActiveDoc, ref actErr);
                }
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
                    if (!string.IsNullOrEmpty(instanceNames[i]))
                    {
                        try
                        {
                            comp.ComponentReference = instanceNames[i];
                            ExecLog.Write($"insert_components: set ComponentReference='{comp.ComponentReference}' (requested '{instanceNames[i]}')");
                        }
                        catch (Exception crEx)
                        {
                            ExecLog.Write($"insert_components: ComponentReference '{instanceNames[i]}' skipped: {crEx.Message}");
                        }
                        if (!string.Equals(comp.Name2, instanceNames[i], StringComparison.OrdinalIgnoreCase))
                        {
                            bool prevUpdateCompNames = true;
                            try
                            {
                                prevUpdateCompNames = _solidWorks.GetUserPreferenceToggle((int)swUserPreferenceToggle_e.swExtRefUpdateCompNames);
                                _solidWorks.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swExtRefUpdateCompNames, false);
                                comp.Name2 = instanceNames[i];
                                ExecLog.Write($"insert_components: renamed component -> '{comp.Name2}' (requested '{instanceNames[i]}', prevToggle={prevUpdateCompNames})");
                            }
                            catch (Exception rEx)
                            {
                                ExecLog.Write($"insert_components: rename to '{instanceNames[i]}' skipped: {rEx.Message}");
                            }
                            finally
                            {
                                try { _solidWorks.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swExtRefUpdateCompNames, prevUpdateCompNames); } catch { }
                            }
                        }
                    }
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
                if (!string.IsNullOrEmpty(asmTitle))
                {
                    int actErr = 0;
                    _solidWorks.ActivateDoc3(asmTitle, false, (int)swRebuildOnActivation_e.swDontRebuildActiveDoc, ref actErr);
                }
                // v0.9.12: Close standalone component part windows opened solely by AddComponents3 so
                // large assembly rebuilds do not accumulate 30+ open documents and slow down SOLIDWORKS.
                try
                {
                    var postDocs = _solidWorks.GetDocuments() as object[];
                    if (postDocs != null)
                    {
                        foreach (var rd in postDocs)
                        {
                            var md = rd as IModelDoc2;
                            if (md == null) continue;
                            string title = md.GetTitle();
                            if (string.IsNullOrEmpty(title) || preOpenTitles.Contains(title)) continue;
                            if (md.GetType() == (int)swDocumentTypes_e.swDocPART)
                            {
                                try { _solidWorks.CloseDoc(title); } catch { }
                            }
                        }
                    }
                }
                catch { }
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

        // v0.4.0: Native Assembly Component Pattern (linear / circular) via CreateDefinition(swFmLocalLPattern / swFmLocalCirPattern).
        public ExecutionResponse CreateComponentPattern(ToolRequest request)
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
                string patternType = (p?.Value<string>("pattern_type") ?? "linear").ToLowerInvariant();
                string compsJson = p?.Value<string>("component_names");
                if (string.IsNullOrWhiteSpace(compsJson))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "component_names (JSON array of occurrence Name2 strings, e.g. '[\"Bolt-1\"]') is required.");
                JArray compArr;
                try { compArr = JArray.Parse(compsJson); }
                catch (Exception ex)
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "component_names must be a valid JSON array: " + ex.Message);
                }
                if (compArr.Count == 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "component_names must contain at least one component.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                if (asm == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "create_component_pattern requires an ACTIVE assembly document.");

                var seedComps = new List<IComponent2>();
                foreach (var tok in compArr)
                {
                    string cn = tok.Value<string>();
                    var comp = FindComponentByName(asm, cn);
                    if (comp == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "COMPONENT_NOT_FOUND", $"Seed component '{cn}' not found in active assembly.");
                    seedComps.Add(comp);
                }

                int[] skipArr = null;
                string skipJson = p?.Value<string>("skip_instances");
                if (!string.IsNullOrWhiteSpace(skipJson))
                {
                    try { skipArr = JArray.Parse(skipJson).Select(t => t.Value<int>()).ToArray(); }
                    catch (Exception ex)
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "skip_instances must be a JSON array of 1-based integers: " + ex.Message);
                    }
                }

                var featureMgr = modelDoc.FeatureManager;
                IFeature createdFeat = null;

                if (patternType == "linear")
                {
                    string dir1 = (p?.Value<string>("direction") ?? "X").Trim();
                    double spacing1 = p?.Value<double?>("spacing") ?? 0.02;
                    int count1 = p?.Value<int?>("count") ?? 2;
                    bool flip1 = p?.Value<bool?>("flip") ?? false;
                    string dir2 = (p?.Value<string>("direction2") ?? "").Trim();
                    double spacing2 = p?.Value<double?>("spacing2") ?? 0.0;
                    int count2 = p?.Value<int?>("count2") ?? 1;
                    bool flip2 = p?.Value<bool?>("flip2") ?? false;
                    if (count1 < 2 || spacing1 <= 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "linear component pattern requires count >= 2 and spacing > 0 meters.");

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sdComp = selMgr?.CreateSelectData();
                    if (sdComp != null) sdComp.Mark = 1;
                    foreach (var c in seedComps) c.Select4(true, sdComp, false);

                    string dir1Plane = CanonicalAxisToPlane(dir1);
                    bool d1Sel = SelectPlaneFlexible(modelDoc, dir1Plane, true, 2)
                              || modelDoc.Extension.SelectByID2(dir1, "AXIS", 0, 0, 0, true, 2, null, 0);
                    if (!d1Sel)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "DIRECTION_NOT_FOUND", $"Could not select linear direction '{dir1}' (use X/Y/Z, a plane name, or a reference axis).");

                    if (count2 > 1 && spacing2 > 0 && !string.IsNullOrEmpty(dir2))
                    {
                        string dir2Plane = CanonicalAxisToPlane(dir2);
                        bool d2Sel = SelectPlaneFlexible(modelDoc, dir2Plane, true, 4)
                                  || modelDoc.Extension.SelectByID2(dir2, "AXIS", 0, 0, 0, true, 4, null, 0);
                        if (!d2Sel)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "DIRECTION_NOT_FOUND", $"Could not select second linear direction '{dir2}'.");
                    }

                    // swFmLocalLPattern = 108
                    var def = featureMgr.CreateDefinition(108) as ILocalLinearPatternFeatureData;
                    if (def == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PATTERN_FAILED", "CreateDefinition(swFmLocalLPattern) returned null.");
                    def.D1TotalInstances = count1;
                    def.D1Spacing = spacing1;
                    def.D1ReverseDirection = flip1;
                    if (count2 > 1 && spacing2 > 0 && !string.IsNullOrEmpty(dir2))
                    {
                        def.D2TotalInstances = count2;
                        def.D2Spacing = spacing2;
                        def.D2ReverseDirection = flip2;
                    }
                    if (skipArr != null && skipArr.Length > 0)
                        def.SkippedItemArray = skipArr;
                    createdFeat = featureMgr.CreateFeature(def) as IFeature;
                }
                else if (patternType == "circular")
                {
                    string axisName = (p?.Value<string>("axis_name") ?? "Z").Trim();
                    int count = p?.Value<int?>("count") ?? 4;
                    double spacingDeg = p?.Value<double?>("spacing_deg") ?? 360.0;
                    bool equalSpacing = p?.Value<bool?>("equal_spacing") ?? true;
                    bool flip = p?.Value<bool?>("flip") ?? false;
                    if (count < 2 || spacingDeg <= 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "circular component pattern requires count >= 2 and spacing_deg > 0.");

                    modelDoc.ClearSelection2(true);
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sdComp = selMgr?.CreateSelectData();
                    if (sdComp != null) sdComp.Mark = 1;
                    foreach (var c in seedComps) c.Select4(true, sdComp, false);

                    bool axSel = modelDoc.Extension.SelectByID2(axisName, "AXIS", 0, 0, 0, true, 2, null, 0);
                    if (!axSel)
                    {
                        string plane = CanonicalAxisToPlane(axisName);
                        axSel = SelectPlaneFlexible(modelDoc, plane, true, 2);
                    }
                    if (!axSel)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "AXIS_NOT_FOUND", $"Could not select circular pattern axis '{axisName}'.");

                    // swFmLocalCirPattern = 109
                    var def = featureMgr.CreateDefinition(109) as ILocalCircularPatternFeatureData;
                    if (def == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "PATTERN_FAILED", "CreateDefinition(swFmLocalCirPattern) returned null.");
                    def.TotalInstances = count;
                    def.EqualSpacing = equalSpacing;
                    def.Spacing = spacingDeg * Math.PI / 180.0;
                    def.ReverseDirection = flip;
                    if (skipArr != null && skipArr.Length > 0)
                        def.SkippedItemArray = skipArr;
                    createdFeat = featureMgr.CreateFeature(def) as IFeature;
                }
                else
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", $"Unsupported component pattern_type '{patternType}'. Expected 'linear' or 'circular'.");
                }

                if (createdFeat == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "PATTERN_FAILED", $"create_component_pattern({patternType}) returned null.");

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
                        ActiveDocumentPath = modelDoc.GetPathName(),
                        DocumentType = "ASSEMBLY",
                        ActiveSketch = null,
                        Features = new List<string> { createdFeat.Name, $"pattern_type={patternType}" },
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
                    "COM_ERROR", ex.Message, hresult: ex.HResult);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "UNEXPECTED_ERROR", ex.Message);
            }
        }

        private static string CanonicalAxisToPlane(string axis)
        {
            string u = (axis ?? "").Trim().ToUpperInvariant();
            if (u == "X") return "Right Plane";
            if (u == "Y") return "Top Plane";
            if (u == "Z") return "Front Plane";
            return axis;
        }

        private static JArray McpTransformFromNative(double[] n)
        {
            return new JArray(
                Math.Round(n[0], 9), Math.Round(n[3], 9), Math.Round(n[6], 9),
                Math.Round(n[1], 9), Math.Round(n[4], 9), Math.Round(n[7], 9),
                Math.Round(n[2], 9), Math.Round(n[5], 9), Math.Round(n[8], 9),
                Math.Round(n[9], 9), Math.Round(n[10], 9), Math.Round(n[11], 9),
                Math.Round(n[12], 9));
        }

        private static void ComputeTransformError(JArray actual, double[] expectedNative, out double posErr, out double rotErr)
        {
            posErr = double.NaN;
            rotErr = double.NaN;
            if (actual == null || actual.Count < 12 || expectedNative == null || expectedNative.Length < 12) return;
            double[] expMcp = {
                expectedNative[0], expectedNative[3], expectedNative[6],
                expectedNative[1], expectedNative[4], expectedNative[7],
                expectedNative[2], expectedNative[5], expectedNative[8],
                expectedNative[9], expectedNative[10], expectedNative[11],
            };
            rotErr = 0.0;
            for (int i = 0; i < 9; i++)
            {
                double d = Math.Abs(actual[i].Value<double>() - expMcp[i]);
                if (d > rotErr) rotErr = d;
            }
            double dx = actual[9].Value<double>() - expMcp[9];
            double dy = actual[10].Value<double>() - expMcp[10];
            double dz = actual[11].Value<double>() - expMcp[11];
            posErr = Math.Sqrt(dx * dx + dy * dy + dz * dz);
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
                bool doRebuild = p?.Value<bool?>("rebuild") ?? true;
                string batchJson = p?.Value<string>("transforms_json");
                var items = new List<Tuple<string, double[]>>();
                if (!string.IsNullOrWhiteSpace(batchJson))
                {
                    JArray batchArr;
                    try { batchArr = JArray.Parse(batchJson); }
                    catch (Exception ex)
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "transforms_json must be a valid JSON array: " + ex.Message,
                            stage: "validate_inputs");
                    }
                    if (batchArr.Count == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "transforms_json must be non-empty.", stage: "validate_inputs");
                    foreach (var tok in batchArr)
                    {
                        var obj = tok as JObject;
                        string cn = obj?.Value<string>("component_name");
                        if (string.IsNullOrWhiteSpace(cn))
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "Each transforms_json entry requires component_name.", stage: "validate_inputs");
                        string tfRaw = obj["transform_json"]?.Type == JTokenType.String
                            ? obj.Value<string>("transform_json")
                            : obj["transform"]?.ToString(Formatting.None);
                        string tfErr;
                        var nat = NativeTransform(tfRaw, 0, 0, 0, out tfErr);
                        if (nat == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", $"'{cn}': {tfErr}", stage: "validate_inputs");
                        items.Add(Tuple.Create(cn, nat));
                    }
                }
                else
                {
                    string name = p?.Value<string>("component_name");
                    if (string.IsNullOrWhiteSpace(name))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "component_name (or transforms_json batch) is required.");
                    string error;
                    var expected = NativeTransform(p?.Value<string>("transform_json"), 0, 0, 0, out error);
                    if (expected == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", error, stage: "validate_inputs", requiredCount: 1);
                    items.Add(Tuple.Create(name, expected));
                }

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                if (asm == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "set_component_transform requires an active ASSEMBLY document.");
                var math = _solidWorks.IGetMathUtility();
                var resolved = new List<Tuple<IComponent2, double[], bool>>();
                foreach (var it in items)
                {
                    var comp = FindComponentByName(asm, it.Item1);
                    if (comp == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "COMPONENT_NOT_FOUND", $"No top-level component named '{it.Item1}'.",
                            stage: "resolve_component", selectedCount: resolved.Count, requiredCount: items.Count);
                    bool wasFloating = false;
                    try { wasFloating = !comp.IsFixed(); } catch { }
                    resolved.Add(Tuple.Create(comp, it.Item2, wasFloating));
                }

                foreach (var entry in resolved)
                {
                    var transform = math.CreateTransform(entry.Item2) as MathTransform;
                    if (transform == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "TRANSFORM_FAILED", $"CreateTransform rejected the 16-double array for '{entry.Item1.Name2}'.",
                            stage: "set_transform", selectedCount: 1, requiredCount: items.Count);
                    entry.Item1.Transform2 = transform;
                }
                if (doRebuild)
                    modelDoc.ForceRebuild3(true);

                var features = new List<string>();
                for (int i = 0; i < resolved.Count; i++)
                {
                    var comp = resolved[i].Item1;
                    var expNat = resolved[i].Item2;
                    bool wasFloating = resolved[i].Item3;
                    var actual = TransformJson(comp);
                    if (!TransformMatches(actual, expNat))
                    {
                        double posErr, rotErr;
                        ComputeTransformError(actual, expNat, out posErr, out rotErr);
                        string code = (wasFloating && doRebuild) ? "POSE_REVERTED_BY_SOLVER" : "TRANSFORM_READBACK_MISMATCH";
                        string reqStr = McpTransformFromNative(expNat).ToString(Formatting.None);
                        string actStr = actual != null ? actual.ToString(Formatting.None) : "null";
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            code,
                            $"Component '{comp.Name2}' did not retain the requested transform (was_floating={wasFloating}, rebuild={doRebuild}, position_err_m={posErr:G6}, rotation_err={rotErr:G6}, requested={reqStr}, readback={actStr}).",
                            stage: "readback", selectedCount: resolved.Count, requiredCount: resolved.Count);
                    }
                    if (resolved.Count == 1)
                    {
                        features.Add(comp.Name2);
                        features.Add("transform=" + actual.ToString(Formatting.None));
                    }
                    else
                    {
                        features.Add($"{comp.Name2}:transform=" + actual.ToString(Formatting.None));
                    }
                }
                return ComponentWriteResponse(request, modelDoc, features, resolved.Count);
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
                bool doRebuild = p?.Value<bool?>("rebuild") ?? true;
                string batchJson = p?.Value<string>("components_json");
                var items = new List<Tuple<string, bool>>();
                if (!string.IsNullOrWhiteSpace(batchJson))
                {
                    JArray batchArr;
                    try { batchArr = JArray.Parse(batchJson); }
                    catch (Exception ex)
                    {
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "components_json must be a valid JSON array: " + ex.Message,
                            stage: "validate_inputs");
                    }
                    if (batchArr.Count == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "components_json must be non-empty.", stage: "validate_inputs");
                    foreach (var tok in batchArr)
                    {
                        var obj = tok as JObject;
                        string cn = obj?.Value<string>("component_name");
                        bool? fx = obj?.Value<bool?>("fixed");
                        if (string.IsNullOrWhiteSpace(cn) || !fx.HasValue)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "Each components_json entry requires component_name and boolean fixed.",
                                stage: "validate_inputs");
                        items.Add(Tuple.Create(cn, fx.Value));
                    }
                }
                else
                {
                    string name = p?.Value<string>("component_name");
                    bool? fixedState = p?.Value<bool?>("fixed");
                    if (string.IsNullOrWhiteSpace(name) || !fixedState.HasValue)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", "component_name and boolean fixed (or components_json batch) are required.");
                    items.Add(Tuple.Create(name, fixedState.Value));
                }

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                if (asm == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "set_component_fixed requires an active ASSEMBLY document.");
                var resolved = new List<Tuple<IComponent2, bool>>();
                foreach (var it in items)
                {
                    var comp = FindComponentByName(asm, it.Item1);
                    if (comp == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "COMPONENT_NOT_FOUND", $"No top-level component named '{it.Item1}'.",
                            stage: "resolve_component", selectedCount: resolved.Count, requiredCount: items.Count);
                    resolved.Add(Tuple.Create(comp, it.Item2));
                }
                foreach (var entry in resolved)
                {
                    string stateError = ApplyFixedState(modelDoc, asm, entry.Item1, entry.Item2);
                    if (stateError != null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FIXED_STATE_FAILED", stateError, stage: "set_fixed", selectedCount: 1, requiredCount: resolved.Count);
                }
                if (doRebuild)
                    modelDoc.EditRebuild3();

                var features = new List<string>();
                foreach (var entry in resolved)
                {
                    var comp = entry.Item1;
                    bool expected = entry.Item2;
                    if (comp.IsFixed() != expected)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "FIXED_STATE_READBACK_MISMATCH",
                            $"Component '{comp.Name2}' fixed={comp.IsFixed()}, expected={expected}.",
                            stage: "readback", selectedCount: resolved.Count, requiredCount: resolved.Count);
                    if (resolved.Count == 1)
                    {
                        features.Add(comp.Name2);
                        features.Add($"fixed={comp.IsFixed()}");
                    }
                    else
                    {
                        features.Add($"{comp.Name2}:fixed={comp.IsFixed()}");
                    }
                }
                return ComponentWriteResponse(request, modelDoc, features, resolved.Count);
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
