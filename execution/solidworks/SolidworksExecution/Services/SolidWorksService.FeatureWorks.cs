using System;
using System.Collections.Generic;
using System.IO;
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
        // FeatureWorks API enum bitmasks (verified against SolidWorks.Interop.fworks.dll via reflection).
        // Invoked via late-bound dynamic COM so zero SolidWorks.Interop.fworks.dll dependency is bundled.
        private const int FwOptExtrude = 1;
        private const int FwOptVolume = 2;
        private const int FwOptRevolve = 4;
        private const int FwOptHoles = 8;
        private const int FwOptChamfils = 16;
        private const int FwOptRibs = 32;
        private const int FwOptBaseFlange = 64;
        private const int FwOptSketchedBend = 128;
        private const int FwOptEdgeFlange = 256;
        private const int FwOptHemFlange = 512;

        private const short FwCreateAddConstraints = 1;
        private const short FwCreateAllowFail = 2;

        private const short FwAdvAddConstraints = 1;
        private const short FwAdvAllowFail = 2;
        private const short FwAdvAllowWizardHoles = 4;

        private static readonly HashSet<string> FwNoiseTypes = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            "HistoryFolder", "SensorFolder", "DetailCabinet", "SolidBodyFolder", "SurfaceBodyFolder",
            "MaterialFolder", "RefPlane", "OriginProfileFeature", "ProfileFeature", "3DProfileFeature",
            "ConfigTableFolder", "TableFolder", "DesignTableFolder", "FtrFolder", "SelectionSetFolder",
            "CommentsFolder", "FavoriteFolder", "EnvFolder", "DocsFolder", "EqnFolder", "RefAxis", "RefPoint",
            "InkMarkupFolder", "Annotations", "LiveSectionFolder"
        };

        /// <summary>
        /// Phase 1 FeatureWorks thin STA adapter: runs SolidWorks FeatureWorks automatic recognition
        /// on an imported STEP / dumb-solid PART document, reads back actual created native features,
        /// residual Imported bodies, and rebuild error features. Fails closed if FeatureWorks add-in
        /// is unavailable or if document is not a PART.
        /// </summary>
        public ExecutionResponse RecognizeFeatures(ToolRequest request)
        {
            if (_guard.IsDuplicate(request.OperationId))
                return _guard.GetDuplicate(request.OperationId);

            if (!_guard.IsStateVersionValid(request.StateVersion))
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "INVALID_STATE_VERSION",
                    $"Expected state_version={_guard.GetCurrentStateVersion()}, got {request.StateVersion}.");

            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            int currentVersion = _guard.GetCurrentStateVersion();
            try
            {
                var p = request.Params as JObject;
                string docSelector = p?.Value<string>("document");
                IModelDoc2 modelDoc;
                if (!string.IsNullOrWhiteSpace(docSelector))
                {
                    string findCode, findMsg;
                    modelDoc = FindOpenDocument(docSelector, out findCode, out findMsg);
                    if (modelDoc == null)
                        return BuildFailed(request.OperationId, currentVersion,
                            findCode ?? "DOCUMENT_NOT_FOUND",
                            findMsg ?? "Target document is not open in SolidWorks.");
                }
                else
                {
                    modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                    if (modelDoc == null)
                        return BuildFailed(request.OperationId, currentVersion,
                            "NO_ACTIVE_DOCUMENT", "No active SolidWorks document.");
                }

                var partDoc = modelDoc as IPartDoc;
                if (partDoc == null)
                    return BuildFailed(request.OperationId, currentVersion,
                        "WRONG_DOCUMENT_TYPE",
                        "recognize_features requires a PART document with an imported solid body.");

                object[] bodiesBefore = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                int bodyCountBefore = bodiesBefore?.Length ?? 0;
                if (bodyCountBefore == 0)
                    return BuildFailed(request.OperationId, currentVersion,
                        "NO_SOLID_BODIES",
                        "Active part has 0 solid bodies; FeatureWorks requires an imported solid body.");

                // Fail-closed guard: 3D Interconnect virtual STEP parts (\IC~~\ or 3DInterconnect feature)
                // can block FeatureWorks COM calls indefinitely until the external link is broken.
                string docPath = "";
                try { docPath = modelDoc.GetPathName() ?? ""; } catch { }
                bool is3dInterconnect = docPath.IndexOf("\\IC~~\\", StringComparison.OrdinalIgnoreCase) >= 0;
                if (!is3dInterconnect)
                {
                    IFeature preFeat = modelDoc.FirstFeature() as IFeature;
                    while (preFeat != null)
                    {
                        string pt = preFeat.GetTypeName2() ?? "";
                        if (pt.IndexOf("3DInterconnect", StringComparison.OrdinalIgnoreCase) >= 0
                            || pt.IndexOf("Import3D", StringComparison.OrdinalIgnoreCase) >= 0)
                        {
                            is3dInterconnect = true;
                            break;
                        }
                        preFeat = preFeat.GetNextFeature() as IFeature;
                    }
                }
                if (is3dInterconnect)
                    return BuildFailed(request.OperationId, currentVersion,
                        "FEATUREWORKS_3D_INTERCONNECT_LINKED",
                        "Active document is a 3D Interconnect linked STEP part; FeatureWorks cannot run reliably on linked virtual parts. Break the 3D Interconnect link or extract the solid body via save_body_as_part before calling recognize_features.");

                // Obtain FeatureWorks add-in COM object (attempt LoadAddIn once if not yet loaded)
                object fwObj = null;
                try { fwObj = _solidWorks.GetAddInObject("FeatureWorks.FeatureWorksApp"); } catch { }
                if (fwObj == null)
                {
                    try
                    {
                        string swDir = _solidWorks.GetExecutablePath();
                        if (!string.IsNullOrEmpty(swDir))
                        {
                            string fwDll = Path.Combine(swDir, "fworks", "fworks.dll");
                            if (File.Exists(fwDll))
                            {
                                _solidWorks.LoadAddIn(fwDll);
                                fwObj = _solidWorks.GetAddInObject("FeatureWorks.FeatureWorksApp");
                            }
                        }
                    }
                    catch { }
                }

                if (fwObj == null)
                    return BuildFailed(request.OperationId, currentVersion,
                        "FEATUREWORKS_UNAVAILABLE",
                        "FeatureWorks add-in ('FeatureWorks.FeatureWorksApp') is not available or could not be loaded in this SolidWorks installation.");

                // Build recognition option bitmask
                int optMask = 0;
                int? explicitMask = p?.Value<int?>("options_mask");
                if (explicitMask.HasValue && explicitMask.Value > 0)
                {
                    optMask = explicitMask.Value;
                }
                else
                {
                    var fams = p?["feature_families"] as JArray;
                    if (fams != null && fams.Count > 0)
                    {
                        foreach (var tok in fams)
                        {
                            string fam = (tok?.Value<string>() ?? "").Trim().ToLowerInvariant();
                            if (fam == "extrude" || fam == "boss" || fam == "cut") optMask |= FwOptExtrude;
                            else if (fam == "volume") optMask |= FwOptVolume;
                            else if (fam == "revolve") optMask |= FwOptRevolve;
                            else if (fam == "hole" || fam == "holes") optMask |= FwOptHoles;
                            else if (fam == "fillet" || fam == "chamfer" || fam == "fillet_chamfer" || fam == "chamfils") optMask |= FwOptChamfils;
                            else if (fam == "rib" || fam == "ribs") optMask |= FwOptRibs;
                            else if (fam == "sheet_metal") optMask |= (FwOptBaseFlange | FwOptSketchedBend | FwOptEdgeFlange | FwOptHemFlange);
                        }
                    }
                    if (optMask == 0)
                        optMask = FwOptExtrude | FwOptRevolve | FwOptHoles | FwOptChamfils; // 29
                }

                bool addConstraints = p?.Value<bool?>("add_constraints") ?? true;
                bool allowWizardHoles = p?.Value<bool?>("allow_wizard_holes") ?? true;
                bool allowFailCreation = p?.Value<bool?>("allow_fail_creation") ?? false;

                // v0.20.2 (P1-5): Fail-fast guard before enabling FeatureWorks wizard holes — if the
                // Toolbox database (swbrowser.sldedb) is missing, SolidWorks pops a blocking modal #32770
                // dialog on the STA thread and hangs the server indefinitely.
                if (allowWizardHoles)
                {
                    string tbDir = "";
                    try
                    {
                        tbDir = _solidWorks.GetUserPreferenceStringValue(
                            (int)swUserPreferenceStringValue_e.swHoleWizardToolBoxFolder) ?? "";
                    }
                    catch { }
                    bool dbFound = false;
                    if (!string.IsNullOrWhiteSpace(tbDir) && Directory.Exists(tbDir))
                    {
                        try
                        {
                            string langDir = Path.Combine(tbDir, "lang");
                            if (Directory.Exists(langDir))
                            {
                                foreach (var sub in Directory.GetDirectories(langDir))
                                {
                                    if (File.Exists(Path.Combine(sub, "swbrowser.sldedb")))
                                    {
                                        dbFound = true;
                                        break;
                                    }
                                }
                            }
                            if (!dbFound && File.Exists(Path.Combine(tbDir, "swbrowser.sldedb")))
                                dbFound = true;
                        }
                        catch { }
                    }
                    if (!dbFound)
                    {
                        return BuildFailed(request.OperationId, currentVersion,
                            "TOOLBOX_DB_MISSING",
                            $"SolidWorks Toolbox database 'swbrowser.sldedb' not found under '{tbDir}'. " +
                            "Enabling allow_wizard_holes would trigger a blocking modal dialog. " +
                            "Retry with allow_wizard_holes=false or fix the Hole Wizard/Toolbox path in SolidWorks Options.");
                    }
                }

                short advOpts = 0;
                if (addConstraints) advOpts |= FwAdvAddConstraints;
                if (allowWizardHoles) advOpts |= FwAdvAllowWizardHoles;
                if (allowFailCreation) advOpts |= FwAdvAllowFail;

                short createOpts = 0;
                if (addConstraints) createOpts |= FwCreateAddConstraints;
                if (allowFailCreation) createOpts |= FwCreateAllowFail;

                var swTimer = System.Diagnostics.Stopwatch.StartNew();
                Type fwType = fwObj.GetType();
                try
                {
                    fwType.InvokeMember("SetAdvancedOptions",
                        System.Reflection.BindingFlags.InvokeMethod, null, fwObj, new object[] { advOpts });
                }
                catch { }

                int recognizedCount = 0;
                bool created = false;
                try
                {
                    object recRes = fwType.InvokeMember("RecognizeFeatureAutomatic",
                        System.Reflection.BindingFlags.InvokeMethod, null, fwObj, new object[] { optMask });
                    recognizedCount = Convert.ToInt32(recRes);
                    if (recognizedCount > 0)
                    {
                        object crRes = fwType.InvokeMember("CreateFeatures",
                            System.Reflection.BindingFlags.InvokeMethod, null, fwObj, new object[] { createOpts });
                        created = Convert.ToBoolean(crRes);
                    }
                }
                catch (System.Reflection.TargetInvocationException tie) when (tie.InnerException is COMException cex)
                {
                    return BuildFailed(request.OperationId, currentVersion,
                        "FEATUREWORKS_COM_ERROR",
                        $"FeatureWorks COM error (HRESULT=0x{cex.ErrorCode:X8}): {cex.Message}");
                }
                catch (COMException cex)
                {
                    return BuildFailed(request.OperationId, currentVersion,
                        "FEATUREWORKS_COM_ERROR",
                        $"FeatureWorks COM error (HRESULT=0x{cex.ErrorCode:X8}): {cex.Message}");
                }

                try { modelDoc.ForceRebuild3(false); } catch { }
                swTimer.Stop();

                // Read back actual post-recognition FeatureManager tree (never infer success from return bool alone)
                var nativeArr = new JArray();
                var importedArr = new JArray();
                var errorArr = new JArray();
                int sketchCount = 0;

                IFeature feat = modelDoc.FirstFeature() as IFeature;
                while (feat != null)
                {
                    string fname = feat.Name ?? "";
                    string ftype = feat.GetTypeName2() ?? "";
                    bool isWarn = false;
                    int errCode = 0;
                    try { errCode = feat.GetErrorCode2(out isWarn); } catch { }

                    if (ftype.IndexOf("ProfileFeature", StringComparison.OrdinalIgnoreCase) >= 0)
                    {
                        sketchCount++;
                    }
                    else if (ftype.IndexOf("Imported", StringComparison.OrdinalIgnoreCase) >= 0
                          || ftype.IndexOf("MBimport", StringComparison.OrdinalIgnoreCase) >= 0
                          || ftype.IndexOf("ImportBody", StringComparison.OrdinalIgnoreCase) >= 0
                          || ftype.IndexOf("SavedExtBody", StringComparison.OrdinalIgnoreCase) >= 0
                          || ftype.IndexOf("BaseBody", StringComparison.OrdinalIgnoreCase) >= 0
                          || ftype.IndexOf("Stock", StringComparison.OrdinalIgnoreCase) >= 0)
                    {
                        importedArr.Add(new JObject { ["name"] = fname, ["type"] = ftype, ["error_code"] = errCode });
                    }
                    else if (!FwNoiseTypes.Contains(ftype))
                    {
                        nativeArr.Add(new JObject { ["name"] = fname, ["type"] = ftype, ["error_code"] = errCode });
                    }

                    if (errCode != 0 && !isWarn)
                    {
                        errorArr.Add(new JObject { ["name"] = fname, ["type"] = ftype, ["error_code"] = errCode });
                    }

                    feat = feat.GetNextFeature() as IFeature;
                }

                string statusHint;
                if (recognizedCount <= 0 || !created || nativeArr.Count == 0)
                    statusHint = "NO_FEATURES_CREATED";
                else if (importedArr.Count == 0 && errorArr.Count == 0 && !allowFailCreation)
                    statusHint = "COMPLETE";
                else
                    statusHint = "PARTIAL";

                var payload = new JObject
                {
                    ["engine"] = "featureworks",
                    ["status_hint"] = statusHint,
                    ["options_mask"] = optMask,
                    ["add_constraints"] = addConstraints,
                    ["allow_wizard_holes"] = allowWizardHoles,
                    ["allow_fail_creation"] = allowFailCreation,
                    ["recognized_count"] = recognizedCount,
                    ["create_features_returned"] = created,
                    ["elapsed_ms"] = swTimer.ElapsedMilliseconds,
                    ["solid_bodies_before"] = bodyCountBefore,
                    ["sketch_count"] = sketchCount,
                    ["native_feature_count"] = nativeArr.Count,
                    ["imported_feature_count"] = importedArr.Count,
                    ["error_feature_count"] = errorArr.Count,
                    ["native_features"] = nativeArr,
                    ["imported_features"] = importedArr,
                    ["error_features"] = errorArr
                };

                int newVersion = _guard.GetCurrentStateVersion() + 1;
                var resp = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = (errorArr.Count == 0),
                    StateVersion = newVersion,
                    CadState = new CadState
                    {
                        StateVersion = newVersion,
                        ActiveDocument = modelDoc.GetTitle(),
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = new List<string> { payload.ToString(Newtonsoft.Json.Formatting.None) },
                        Dimensions = new List<string>()
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, resp);
                ExecLog.Write($"RecognizeFeatures: status={statusHint} recognized={recognizedCount} native={nativeArr.Count} imported={importedArr.Count} errors={errorArr.Count} elapsed={swTimer.ElapsedMilliseconds}ms");
                return resp;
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
    }
}
