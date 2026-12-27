using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;
using SolidworksExecution.Infrastructure;
using SolidworksExecution.Models;

namespace SolidworksExecution.Services
{
    // v0.18.1 (A1 + A2): Viewport capture / orientation and per-body appearance & display control.
    public partial class SolidWorksService
    {
        public ExecutionResponse CaptureView(ToolRequest request)
        {
            if (!EnsureConnected())
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "COM_ATTACH_FAILED", "SolidWorks process not found or COM not registered.");

            try
            {
                var p = request.Params as JObject;
                string filePath = (p?.Value<string>("file_path") ?? "").Trim();
                if (string.IsNullOrEmpty(filePath))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "capture_view requires file_path (output .png or .bmp path).");

                string docRef = p?.Value<string>("document");
                IModelDoc2 modelDoc;
                if (!string.IsNullOrWhiteSpace(docRef))
                {
                    string fc, fm;
                    modelDoc = FindOpenDocument(docRef, out fc, out fm);
                    if (modelDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), fc, fm);
                    int actErr = 0;
                    _solidWorks.ActivateDoc3(modelDoc.GetTitle(), false, (int)swRebuildOnActivation_e.swDontRebuildActiveDoc, ref actErr);
                }
                else
                {
                    modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                    if (modelDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "NO_ACTIVE_DOCUMENT", "No active SolidWorks document to capture.");
                }

                string view = (p?.Value<string>("view") ?? "isometric").Trim().ToLowerInvariant();
                int width = Math.Max(64, Math.Min(4096, p?.Value<int?>("width") ?? 1280));
                int height = Math.Max(64, Math.Min(4096, p?.Value<int?>("height") ?? 800));
                bool zoomToFit = p?.Value<bool?>("zoom_to_fit") ?? true;
                double zoomFactor = p?.Value<double?>("zoom_factor") ?? 1.0;
                double rotateX = p?.Value<double?>("rotate_x") ?? 0.0;
                double rotateY = p?.Value<double?>("rotate_y") ?? 0.0;
                bool hideAllTypes = p?.Value<bool?>("hide_all_types") ?? true;

                // v0.18.4 (P0-3): Save previous hide-all-types preference and restore it in finally
                // so capture_view is truly read-only and never pollutes the user's SW view settings.
                bool prevHideAllTypes = false;
                bool toggledHideAll = false;
                try
                {
                    prevHideAllTypes = modelDoc.GetUserPreferenceToggle((int)swUserPreferenceToggle_e.swViewDisplayHideAllTypes);
                    if (prevHideAllTypes != hideAllTypes)
                    {
                        modelDoc.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swViewDisplayHideAllTypes, hideAllTypes);
                        toggledHideAll = true;
                    }
                }
                catch { }

                bool saved = false;
                string absOut = Path.GetFullPath(filePath);
                string parentDir = Path.GetDirectoryName(absOut);
                if (!string.IsNullOrEmpty(parentDir))
                    Directory.CreateDirectory(parentDir);

                bool wantPng = absOut.EndsWith(".png", StringComparison.OrdinalIgnoreCase);
                string bmpPath = wantPng
                    ? Path.Combine(parentDir ?? Path.GetTempPath(), $"_sw_cap_{Guid.NewGuid():N}.bmp")
                    : absOut;

                try
                {
                    try { modelDoc.ClearSelection2(true); } catch { }
                    if (view != "current")
                    {
                        string vName = "*Isometric";
                        int vId = (int)swStandardViews_e.swIsometricView;
                        switch (view)
                        {
                            case "front":     vName = "*Front";     vId = (int)swStandardViews_e.swFrontView; break;
                            case "back":      vName = "*Back";      vId = (int)swStandardViews_e.swBackView; break;
                            case "left":      vName = "*Left";      vId = (int)swStandardViews_e.swLeftView; break;
                            case "right":     vName = "*Right";     vId = (int)swStandardViews_e.swRightView; break;
                            case "top":       vName = "*Top";       vId = (int)swStandardViews_e.swTopView; break;
                            case "bottom":    vName = "*Bottom";    vId = (int)swStandardViews_e.swBottomView; break;
                            case "trimetric": vName = "*Trimetric"; vId = (int)swStandardViews_e.swTrimetricView; break;
                            case "dimetric":  vName = "*Dimetric";  vId = (int)swStandardViews_e.swDimetricView; break;
                            default:          vName = "*Isometric"; vId = (int)swStandardViews_e.swIsometricView; break;
                        }
                        try { modelDoc.ShowNamedView2(vName, vId); } catch { }
                    }

                    if (zoomToFit)
                    {
                        try { modelDoc.ViewZoomtofit2(); } catch { }
                    }

                    var activeView = modelDoc.ActiveView as IModelView;
                    if (activeView != null)
                    {
                        if (Math.Abs(zoomFactor - 1.0) > 1e-6 && zoomFactor > 0.01)
                        {
                            try { activeView.ZoomByFactor(zoomFactor); } catch { }
                        }
                        if (Math.Abs(rotateX) > 1e-6 || Math.Abs(rotateY) > 1e-6)
                        {
                            try { activeView.RotateAboutCenter(rotateX, rotateY); } catch { }
                        }
                    }
                    try { modelDoc.GraphicsRedraw2(); } catch { }

                    saved = modelDoc.SaveBMP(bmpPath, width, height);
                }
                finally
                {
                    if (toggledHideAll)
                    {
                        try { modelDoc.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swViewDisplayHideAllTypes, prevHideAllTypes); } catch { }
                    }
                }
                if (!saved || !File.Exists(bmpPath))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "CAPTURE_FAILED", $"SolidWorks SaveBMP failed for '{absOut}'.");

                if (wantPng)
                {
                    try
                    {
                        using (var img = Image.FromFile(bmpPath))
                        {
                            img.Save(absOut, ImageFormat.Png);
                        }
                    }
                    finally
                    {
                        try { if (File.Exists(bmpPath)) File.Delete(bmpPath); } catch { }
                    }
                }

                long fileBytes = new FileInfo(absOut).Length;
                var info = new JObject
                {
                    ["file_path"] = absOut,
                    ["view"] = view,
                    ["width"] = width,
                    ["height"] = height,
                    ["bytes"] = fileBytes,
                    ["hide_all_types"] = hideAllTypes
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
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = new List<string> { info.ToString(Newtonsoft.Json.Formatting.None) },
                        Dimensions = new List<string>()
                    },
                    Error = null
                };
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "COM_ERROR", ex.Message);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "UNEXPECTED_ERROR", ex.Message);
            }
        }

        public ExecutionResponse SetBodyAppearance(ToolRequest request)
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
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active SolidWorks document.");

                var p = request.Params as JObject;
                int bodyIndex = p?.Value<int?>("body_index") ?? -1;
                string bodyName = (p?.Value<string>("body_name") ?? "").Trim();
                string rgbJson = (p?.Value<string>("rgb_json") ?? "").Trim();
                bool? visible = p?["visible"] != null && p["visible"].Type == JTokenType.Boolean ? (bool?)p["visible"].Value<bool>() : null;
                bool? hideAllTypes = p?["hide_all_types"] != null && p["hide_all_types"].Type == JTokenType.Boolean ? (bool?)p["hide_all_types"].Value<bool>() : null;
                bool? hideSketchesAndPlanes = p?["hide_sketches_and_planes"] != null && p["hide_sketches_and_planes"].Type == JTokenType.Boolean ? (bool?)p["hide_sketches_and_planes"].Value<bool>() : null;

                var receipt = new JObject();
                if (hideAllTypes.HasValue)
                {
                    modelDoc.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swViewDisplayHideAllTypes, hideAllTypes.Value);
                    receipt["hide_all_types"] = hideAllTypes.Value;
                }

                if (hideSketchesAndPlanes == true)
                {
                    int hiddenSketches = 0;
                    int hiddenRefGeom = 0;
                    IModelView mv = null;
                    bool prevGfx = true;
                    bool prevTree = true;
                    try { mv = modelDoc.IActiveView; if (mv != null) { prevGfx = mv.EnableGraphicsUpdate; mv.EnableGraphicsUpdate = false; } } catch { }
                    try { prevTree = modelDoc.FeatureManager.EnableFeatureTree; modelDoc.FeatureManager.EnableFeatureTree = false; } catch { }
                    try
                    {
                        Action<IFeature> hideOne = (IFeature f) =>
                        {
                            if (f == null) return;
                            string t = f.GetTypeName2() ?? "";
                            if (t == "ProfileFeature" || t == "3DProfileFeature")
                            {
                                try
                                {
                                    if (f.Visible == (int)swVisibilityState_e.swVisibilityStateShown)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (f.Select2(false, 0))
                                        {
                                            modelDoc.BlankSketch();
                                            hiddenSketches++;
                                        }
                                    }
                                }
                                catch { }
                            }
                            else if (t == "RefPlane" || t == "RefAxis" || t == "RefPoint" || t == "OriginProfileFeature")
                            {
                                try
                                {
                                    if (f.Visible == (int)swVisibilityState_e.swVisibilityStateShown)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (f.Select2(false, 0))
                                        {
                                            modelDoc.BlankRefGeom();
                                            hiddenRefGeom++;
                                        }
                                    }
                                }
                                catch { }
                            }
                        };
                        var feat = modelDoc.FirstFeature() as IFeature;
                        while (feat != null)
                        {
                            hideOne(feat);
                            try
                            {
                                var sub = feat.GetFirstSubFeature() as IFeature;
                                while (sub != null)
                                {
                                    hideOne(sub);
                                    sub = sub.GetNextSubFeature() as IFeature;
                                }
                            }
                            catch { }
                            feat = feat.GetNextFeature() as IFeature;
                        }
                        try { modelDoc.ClearSelection2(true); } catch { }
                    }
                    finally
                    {
                        try { modelDoc.FeatureManager.EnableFeatureTree = prevTree; } catch { }
                        try { if (mv != null) mv.EnableGraphicsUpdate = prevGfx; } catch { }
                    }
                    receipt["hide_sketches_and_planes"] = true;
                    receipt["hidden_sketches"] = hiddenSketches;
                    receipt["hidden_ref_geom"] = hiddenRefGeom;
                }

                if (bodyIndex >= 0 || !string.IsNullOrEmpty(bodyName))
                {
                    var partDoc = modelDoc as IPartDoc;
                    if (partDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "WRONG_DOCUMENT_TYPE", "Per-body appearance requires an active part document.");

                    object[] solidBodies = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, false) as object[];
                    object[] sheetBodies = partDoc.GetBodies2((int)swBodyType_e.swSheetBody, false) as object[];
                    var allBodies = new List<IBody2>();
                    if (solidBodies != null) foreach (var o in solidBodies) if (o is IBody2 b) allBodies.Add(b);
                    if (sheetBodies != null) foreach (var o in sheetBodies) if (o is IBody2 b) allBodies.Add(b);

                    IBody2 target = null;
                    if (bodyIndex >= 0)
                    {
                        if (bodyIndex >= allBodies.Count)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"body_index {bodyIndex} out of range (found {allBodies.Count} bodies).");
                        target = allBodies[bodyIndex];
                    }
                    else
                    {
                        foreach (var b in allBodies)
                        {
                            if (string.Equals(b.Name, bodyName, StringComparison.OrdinalIgnoreCase))
                            {
                                target = b;
                                break;
                            }
                        }
                        if (target == null)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "BODY_NOT_FOUND", $"Body '{bodyName}' not found.");
                    }

                    receipt["body_name"] = target.Name ?? "";

                    if (!string.IsNullOrEmpty(rgbJson))
                    {
                        JArray rgbArr;
                        try { rgbArr = JArray.Parse(rgbJson); }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "rgb_json must be a 3-element JSON array [r, g, b] in 0..1 or 0..255.");
                        }
                        if (rgbArr.Count < 3)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "rgb_json requires 3 numbers [r, g, b].");

                        double r = rgbArr[0].Value<double>();
                        double g = rgbArr[1].Value<double>();
                        double b = rgbArr[2].Value<double>();
                        if (r > 1.0 || g > 1.0 || b > 1.0) { r /= 255.0; g /= 255.0; b /= 255.0; }
                        r = Math.Max(0.0, Math.Min(1.0, r));
                        g = Math.Max(0.0, Math.Min(1.0, g));
                        b = Math.Max(0.0, Math.Min(1.0, b));

                        double ambient = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("ambient") ?? 0.5));
                        double diffuse = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("diffuse") ?? 0.8));
                        double specular = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("specular") ?? 0.5));
                        double shininess = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("shininess") ?? 0.4));
                        double transparency = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("transparency") ?? 0.0));
                        double emission = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("emission") ?? 0.0));

                        // Typed double[9] marshals natively as VT_ARRAY|VT_R8 for IBody2.MaterialPropertyValues2.
                        double[] matProps = new[] { r, g, b, ambient, diffuse, specular, shininess, transparency, emission };
                        target.MaterialPropertyValues2 = matProps;

                        var readback = target.MaterialPropertyValues2 as double[];
                        if (readback != null && readback.Length >= 9)
                        {
                            var rbArr = new JArray();
                            for (int i = 0; i < 9; i++) rbArr.Add(Math.Round(readback[i], 4));
                            receipt["material_property_values"] = rbArr;
                        }
                    }

                    if (visible.HasValue)
                    {
                        target.HideBody(!visible.Value);
                        receipt["visible"] = visible.Value;
                    }
                }

                try { modelDoc.GraphicsRedraw2(); } catch { }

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
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = new List<string> { receipt.ToString(Newtonsoft.Json.Formatting.None) },
                        Dimensions = new List<string>()
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "COM_ERROR", ex.Message);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "UNEXPECTED_ERROR", ex.Message);
            }
        }

        // v0.19.0: Assembly-level per-component RGB/optical appearance, transparency, visibility & hide_all_types.
        public ExecutionResponse SetComponentAppearance(ToolRequest request)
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
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "NO_ACTIVE_DOCUMENT", "No active SolidWorks document.");

                var p = request.Params as JObject;
                string compName = (p?.Value<string>("component_name") ?? "").Trim();
                string rgbJson = (p?.Value<string>("rgb_json") ?? "").Trim();
                bool? visible = p?["visible"] != null && p["visible"].Type == JTokenType.Boolean ? (bool?)p["visible"].Value<bool>() : null;
                bool? hideAllTypes = p?["hide_all_types"] != null && p["hide_all_types"].Type == JTokenType.Boolean ? (bool?)p["hide_all_types"].Value<bool>() : null;
                bool? hideSketchesAndPlanes = p?["hide_sketches_and_planes"] != null && p["hide_sketches_and_planes"].Type == JTokenType.Boolean ? (bool?)p["hide_sketches_and_planes"].Value<bool>() : null;

                var receipt = new JObject();
                if (hideAllTypes.HasValue)
                {
                    modelDoc.SetUserPreferenceToggle((int)swUserPreferenceToggle_e.swViewDisplayHideAllTypes, hideAllTypes.Value);
                    receipt["hide_all_types"] = hideAllTypes.Value;
                }

                if (hideSketchesAndPlanes == true)
                {
                    int hiddenSketches = 0;
                    int hiddenRefGeom = 0;
                    IModelView mv = null;
                    bool prevGfx = true;
                    bool prevTree = true;
                    try { mv = modelDoc.IActiveView; if (mv != null) { prevGfx = mv.EnableGraphicsUpdate; mv.EnableGraphicsUpdate = false; } } catch { }
                    try { prevTree = modelDoc.FeatureManager.EnableFeatureTree; modelDoc.FeatureManager.EnableFeatureTree = false; } catch { }
                    try
                    {
                        Action<IFeature> hideOne = (IFeature f) =>
                        {
                            if (f == null) return;
                            string t = f.GetTypeName2() ?? "";
                            if (t == "ProfileFeature" || t == "3DProfileFeature")
                            {
                                try
                                {
                                    if (f.Visible == (int)swVisibilityState_e.swVisibilityStateShown)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (f.Select2(false, 0))
                                        {
                                            modelDoc.BlankSketch();
                                            hiddenSketches++;
                                        }
                                    }
                                }
                                catch { }
                            }
                            else if (t == "RefPlane" || t == "RefAxis" || t == "RefPoint" || t == "OriginProfileFeature")
                            {
                                try
                                {
                                    if (f.Visible == (int)swVisibilityState_e.swVisibilityStateShown)
                                    {
                                        modelDoc.ClearSelection2(true);
                                        if (f.Select2(false, 0))
                                        {
                                            modelDoc.BlankRefGeom();
                                            hiddenRefGeom++;
                                        }
                                    }
                                }
                                catch { }
                            }
                        };
                        var feat = modelDoc.FirstFeature() as IFeature;
                        while (feat != null)
                        {
                            hideOne(feat);
                            try
                            {
                                var sub = feat.GetFirstSubFeature() as IFeature;
                                while (sub != null)
                                {
                                    hideOne(sub);
                                    sub = sub.GetNextSubFeature() as IFeature;
                                }
                            }
                            catch { }
                            feat = feat.GetNextFeature() as IFeature;
                        }
                        try { modelDoc.ClearSelection2(true); } catch { }
                    }
                    finally
                    {
                        try { modelDoc.FeatureManager.EnableFeatureTree = prevTree; } catch { }
                        try { if (mv != null) mv.EnableGraphicsUpdate = prevGfx; } catch { }
                    }
                    receipt["hide_sketches_and_planes"] = true;
                    receipt["hidden_sketches"] = hiddenSketches;
                    receipt["hidden_ref_geom"] = hiddenRefGeom;
                }

                if (!string.IsNullOrEmpty(compName))
                {
                    var asmDoc = modelDoc as IAssemblyDoc;
                    if (asmDoc == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "WRONG_DOCUMENT_TYPE", "set_component_appearance requires an active assembly document.");

                    IComponent2 target = null;
                    var allComps = asmDoc.GetComponents(false) as object[];
                    if (allComps != null)
                    {
                        foreach (var co in allComps)
                        {
                            if (co is IComponent2 c2 && string.Equals(c2.Name2, compName, StringComparison.OrdinalIgnoreCase))
                            {
                                target = c2;
                                break;
                            }
                        }
                    }
                    if (target == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "COMPONENT_NOT_FOUND", $"Assembly component '{compName}' not found.");

                    receipt["component_name"] = target.Name2 ?? compName;

                    if (!string.IsNullOrEmpty(rgbJson))
                    {
                        JArray rgbArr;
                        try { rgbArr = JArray.Parse(rgbJson); }
                        catch
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "rgb_json must be a 3-element JSON array [r, g, b] in 0..1 or 0..255.");
                        }
                        if (rgbArr.Count < 3)
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", "rgb_json requires 3 numbers [r, g, b].");

                        double r = rgbArr[0].Value<double>();
                        double g = rgbArr[1].Value<double>();
                        double b = rgbArr[2].Value<double>();
                        if (r > 1.0 || g > 1.0 || b > 1.0) { r /= 255.0; g /= 255.0; b /= 255.0; }
                        r = Math.Max(0.0, Math.Min(1.0, r));
                        g = Math.Max(0.0, Math.Min(1.0, g));
                        b = Math.Max(0.0, Math.Min(1.0, b));

                        double ambient = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("ambient") ?? 0.5));
                        double diffuse = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("diffuse") ?? 0.8));
                        double specular = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("specular") ?? 0.5));
                        double shininess = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("shininess") ?? 0.4));
                        double transparency = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("transparency") ?? 0.0));
                        double emission = Math.Max(0.0, Math.Min(1.0, p?.Value<double?>("emission") ?? 0.0));

                        double[] matProps = new[] { r, g, b, ambient, diffuse, specular, shininess, transparency, emission };
                        target.SetMaterialPropertyValues2(matProps, (int)swInConfigurationOpts_e.swThisConfiguration, null);

                        var readback = target.GetMaterialPropertyValues2((int)swInConfigurationOpts_e.swThisConfiguration, null) as double[];
                        if (readback != null && readback.Length >= 9)
                        {
                            var rbArr = new JArray();
                            for (int i = 0; i < 9; i++) rbArr.Add(Math.Round(readback[i], 4));
                            receipt["material_property_values"] = rbArr;
                        }
                    }

                    if (visible.HasValue)
                    {
                        target.Visible = visible.Value
                            ? (int)swComponentVisibilityState_e.swComponentVisible
                            : (int)swComponentVisibilityState_e.swComponentHidden;
                        receipt["visible"] = visible.Value;
                    }
                }

                try { modelDoc.GraphicsRedraw2(); } catch { }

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
                        DocumentType = DocumentTypeName(modelDoc),
                        ActiveSketch = null,
                        Features = new List<string> { receipt.ToString(Newtonsoft.Json.Formatting.None) },
                        Dimensions = new List<string>()
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
            }
            catch (COMException ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "COM_ERROR", ex.Message);
            }
            catch (Exception ex)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "UNEXPECTED_ERROR", ex.Message);
            }
        }
    }
}
