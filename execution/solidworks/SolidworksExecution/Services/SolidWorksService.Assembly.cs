using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;
using SolidworksExecution.Infrastructure;
using SolidworksExecution.Models;


namespace SolidworksExecution.Services
{
    // SolidWorksService partial: assembly tools (open/insert/mate/save-body) and the assembly readers (components, mates, entities).
    public partial class SolidWorksService
    {

        // ==================================================================
        // ASSEMBLY SURFACE (Phase B, ADR-047) — readers first (B1), builders (B3).
        // Signatures reflection-verified 2026-07-09 (scratch/b1_reflection_notes.md).
        // Mate types/alignments come from the ENUMS — display names are localized
        // and never trusted. Enum ints inlined per ADR-018 (values reflected
        // from swconst 2026-07-09).
        // ==================================================================

        // swMateType_e — authoritative full enum mapping from SolidWorks.Interop.swconst.swMateType_e.
        private static string MateTypeName(int t)
        {
            switch (t)
            {
                case 0: return "coincident";
                case 1: return "concentric";
                case 2: return "perpendicular";
                case 3: return "parallel";
                case 4: return "tangent";
                case 5: return "distance";
                case 6: return "angle";
                case 8: return "symmetric";
                case 9: return "cam_follower";
                case 10: return "gear";
                case 11: return "width";
                case 12: return "lock_to_sketch";
                case 13: return "rack_pinion";
                case 15: return "path";
                case 16: return "lock";
                case 17: return "screw";
                case 18: return "linear_coupler";
                case 19: return "universal_joint";
                case 20: return "coordinate";
                case 21: return "slot";
                case 22: return "hinge";
                case 23: return "slider";
                case 24: return "profile_center";
                case 25: return "magnetic";
                default: return "unknown_" + t;
            }
        }

        private static int MateTypeFromName(string s)
        {
            switch ((s ?? "").ToLowerInvariant())
            {
                case "coincident": return 0;
                case "concentric": return 1;
                case "perpendicular": return 2;
                case "parallel": return 3;
                case "tangent": return 4;
                case "distance": return 5;
                case "angle": return 6;
                case "gear": return 10;
                case "width": return 11;
                case "lock": return 16;
                case "screw": return 17;
                default: return -1;
            }
        }

        // swMateAlign_e: 0=aligned, 1=anti_aligned, 2=closest
        private static string MateAlignName(int a)
        {
            switch (a)
            {
                case 0: return "aligned";
                case 1: return "anti_aligned";
                case 2: return "closest";
                default: return "unknown_" + a;
            }
        }

        private static int MateAlignFromName(string s)
        {
            switch ((s ?? "").ToLowerInvariant())
            {
                case "aligned": return 0;
                case "anti_aligned": return 1;
                default: return 2; // closest — let SolidWorks pick the nearer solution
            }
        }

        // v0.3.3: Resolve mate entity geometry kind accurately on SW2024 & SW2026.
        // IMateEntity2.ReferenceType2 returns swSelectType_e (swSelFACES=2 for ALL faces!),
        // whereas IMateEntity2.ReferenceType returns swMateEntity2ReferenceType_e (3=plane, 4=cylinder).
        // Cross-check the underlying IFace2 surface when available so planes/cylinders never report "circle".
        private static string ResolveMateEntityKind(IMateEntity2 me)
        {
            try
            {
                var face = me.Reference as IFace2;
                if (face != null)
                {
                    var surf = face.IGetSurface();
                    if (surf != null)
                    {
                        if (surf.IsPlane()) return "plane";
                        if (surf.IsCylinder()) return "cylinder";
                        if (surf.IsCone()) return "cone";
                        if (surf.IsSphere()) return "sphere";
                    }
                }
            }
            catch { }
            try { return MateEntityKind(me.ReferenceType); } catch { }
            return "unknown";
        }

        // swMateEntity2ReferenceType_e — the KIND of geometry a mate side references.
        private static string MateEntityKind(int rt)
        {
            switch (rt)
            {
                case 0: return "point";
                case 1: return "line";
                case 2: return "circle";
                case 3: return "plane";
                case 4: return "cylinder";
                case 5: return "sphere";
                case 6: return "set";
                case 7: return "cone";
                case 8: return "swept_surface";
                case 9: return "multiple_surface";
                case 10: return "gen_surface";
                case 11: return "ellipse";
                case 12: return "general_curve";
                case 13: return "unknown";
                default: return "unknown_" + rt;
            }
        }

        // Component transform readback uses the SAME MCP contract as writes: row-major R for
        // world = R * local, then translation xyz + scale. Transform2.ArrayData stores the three
        // native axis vectors (the transpose of that row-major R). Returning it verbatim and then
        // treating it as MCP in TransformMatches caused every non-symmetric rotation to false-fail.
        private static JArray TransformJson(IComponent2 comp)
        {
            try
            {
                var xf = comp.Transform2;
                if (xf == null) return null;
                var d = xf.ArrayData as double[];
                if (d == null && xf.ArrayData is object[] oa)
                    d = Array.ConvertAll(oa, o => (double)o);
                if (d == null || d.Length < 13) return null;
                var mcp = new[] { d[0], d[3], d[6], d[1], d[4], d[7], d[2], d[5], d[8],
                                  d[9], d[10], d[11], d[12] };
                var arr = new JArray();
                for (int i = 0; i < mcp.Length; i++) arr.Add(Math.Round(mcp[i], 9));
                return arr;
            }
            catch { return null; }
        }

        private IComponent2 FindComponentByName(IAssemblyDoc asm, string name)
        {
            if (string.IsNullOrEmpty(name)) return null;
            bool isNested = name.IndexOf('/') >= 0;
            // v0.9.4 + v0.9.5: O(1) direct lookup first (1ms with CommandInProgress=true).
            // For bare top-level names (no '/'), strictly reject nested occurrences (e.g.
            // 'tyre motor assembly-1/motor-1' when caller asked for top-level 'motor-1', ROVER fix).
            try
            {
                var direct = asm.GetComponentByName(name) as IComponent2;
                if (direct != null)
                {
                    string dn = direct.Name2 ?? "";
                    if (isNested)
                    {
                        if (string.Equals(dn, name, StringComparison.OrdinalIgnoreCase)) return direct;
                    }
                    else
                    {
                        if (dn.IndexOf('/') < 0 && string.Equals(dn, name, StringComparison.OrdinalIgnoreCase)) return direct;
                    }
                }
            }
            catch { }
            object[] comps = asm.GetComponents(true) as object[];
            if (comps != null)
            {
                foreach (var c in comps)
                {
                    var comp = c as IComponent2;
                    if (comp == null) continue;
                    string cn = comp.Name2 ?? "";
                    if (!isNested && cn.IndexOf('/') >= 0) continue;
                    if (string.Equals(cn, name, StringComparison.OrdinalIgnoreCase)) return comp;
                    try
                    {
                        string cref = comp.ComponentReference ?? "";
                        if (!string.IsNullOrEmpty(cref) && string.Equals(cref, name, StringComparison.OrdinalIgnoreCase))
                            return comp;
                    }
                    catch { }
                }
            }
            // v0.8.4 (A3): Nested subassembly child component lookup (e.g. "scissor assem 1-1/ELBOW-1").
            if (isNested)
            {
                object[] allComps = asm.GetComponents(false) as object[];
                if (allComps != null)
                {
                    foreach (var c in allComps)
                    {
                        var comp = c as IComponent2;
                        if (comp == null) continue;
                        if (string.Equals(comp.Name2, name, StringComparison.OrdinalIgnoreCase)) return comp;
                        try
                        {
                            string cref = comp.ComponentReference ?? "";
                            if (!string.IsNullOrEmpty(cref) && string.Equals(cref, name, StringComparison.OrdinalIgnoreCase))
                                return comp;
                        }
                        catch { }
                    }
                }
                // Fallback: walk GetChildren() segment by segment.
                string[] parts = name.Split('/');
                IComponent2 cur = FindComponentByName(asm, parts[0]);
                for (int i = 1; i < parts.Length && cur != null; i++)
                {
                    object[] kids = cur.GetChildren() as object[];
                    IComponent2 next = null;
                    string prefix = string.Join("/", parts, 0, i + 1);
                    if (kids != null)
                    {
                        foreach (var ko in kids)
                        {
                            var kc = ko as IComponent2;
                            if (kc == null) continue;
                            string kn = kc.Name2 ?? "";
                            int slash = kn.LastIndexOf('/');
                            string leaf = slash >= 0 ? kn.Substring(slash + 1) : kn;
                            string kref = "";
                            try { kref = kc.ComponentReference ?? ""; } catch { }
                            if (string.Equals(kn, prefix, StringComparison.OrdinalIgnoreCase)
                                || string.Equals(leaf, parts[i], StringComparison.OrdinalIgnoreCase)
                                || (!string.IsNullOrEmpty(kref) && string.Equals(kref, parts[i], StringComparison.OrdinalIgnoreCase)))
                            {
                                next = kc;
                                break;
                            }
                        }
                        if (next == null)
                        {
                            IComponent2 aliasMatch = null;
                            int aliasCount = 0;
                            string p1 = "rebuild_" + parts[i];
                            string p2 = "rebuilt_" + parts[i];
                            foreach (var ko in kids)
                            {
                                var kc = ko as IComponent2;
                                if (kc == null) continue;
                                string kn = kc.Name2 ?? "";
                                int slash = kn.LastIndexOf('/');
                                string leaf = slash >= 0 ? kn.Substring(slash + 1) : kn;
                                if (string.Equals(leaf, p1, StringComparison.OrdinalIgnoreCase)
                                    || string.Equals(leaf, p2, StringComparison.OrdinalIgnoreCase))
                                {
                                    aliasMatch = kc;
                                    aliasCount++;
                                }
                            }
                            if (aliasCount == 1) next = aliasMatch;
                        }
                    }
                    cur = next;
                }
                return cur;
            }
            return null;
        }

        // Component occurrences in FEATURE-TREE order, with an ALL-components reconciliation.
        // Ordinary occurrences are "Reference"; every component-pattern instance is a separate
        // "ReferencePattern" feature whose specific feature is also IComponent2. The latter used
        // to be skipped wholesale, reducing an assembly to its pattern seeds. LocalCurvePattern is
        // the DRIVER, not a component, and is deliberately not accepted here.
        private List<IComponent2> ComponentsInTreeOrder(IModelDoc2 modelDoc, IAssemblyDoc asm)
        {
            var list = new List<IComponent2>();
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var feat = modelDoc.FirstFeature() as IFeature;
            int guard = 0;
            while (feat != null && guard++ < 10000)
            {
                string typeName = feat.GetTypeName2() ?? "";
                if (typeName == "Reference" || typeName == "ReferencePattern")
                {
                    var comp = feat.GetSpecificFeature2() as IComponent2;
                    if (comp != null && seen.Add(comp.Name2)) list.Add(comp);
                }
                feat = feat.GetNextFeature() as IFeature;
            }

            // GetComponents(true) is authoritative for COMPLETENESS but arbitrary in order.
            // Keep tree order for recognized occurrences, then append any unmapped occurrence
            // instead of silently dropping it. This also covers future instantiation aliases.
            object[] all = null;
            try { all = asm.GetComponents(true) as object[]; } catch { }
            if (all != null)
            {
                foreach (var c in all)
                {
                    var comp = c as IComponent2;
                    if (comp != null && seen.Add(comp.Name2)) list.Add(comp);
                }
            }
            ExecLog.Write($"components: tree+all count={list.Count} source={(all == null ? -1 : all.Length)}");
            return list;
        }

        // IsSuppressed() also returns TRUE for lightweight components. GetSuppression2
        // distinguishes suppressed=0, lightweight=1/4 and resolved=2/3 (swComponentSuppressionState_e).
        private static void AddSuppressionState(JObject cj, IComponent2 comp)
        {
            try
            {
                int state = comp.GetSuppression2();
                cj["suppression_state_code"] = state;
                switch (state)
                {
                    case 0:
                        cj["suppression_state"] = "suppressed";
                        cj["suppressed"] = true;
                        break;
                    case 1:
                    case 4:
                        cj["suppression_state"] = "lightweight";
                        cj["lightweight"] = true;
                        break;
                    case 2:
                    case 3:
                        cj["suppression_state"] = "resolved";
                        break;
                    default:
                        cj["suppression_state"] = "unknown";
                        break;
                }
            }
            catch
            {
                cj["suppression_state"] = "unknown";
            }
        }

        // One component occurrence -> its JSON entry (shared by the flat and top-level reads).
        private JObject ComponentJson(IComponent2 comp, int idx)
        {
            var cj = new JObject();
            cj["i"] = idx;
            cj["name"] = comp.Name2;
            try
            {
                var cref = comp.ComponentReference;
                if (!string.IsNullOrEmpty(cref)) cj["component_reference"] = cref;
            }
            catch { }
            try { cj["path"] = comp.GetPathName(); } catch { }
            try
            {
                var cfg = comp.ReferencedConfiguration;
                if (!string.IsNullOrEmpty(cfg)) cj["config"] = cfg;
            }
            catch { }
            cj["fixed"] = comp.IsFixed();
            AddSuppressionState(cj, comp);
            var t = TransformJson(comp);
            if (t != null) cj["transform"] = t;
            return cj;
        }

        // Recursive LEAF collection for components_flat: a WRAPPER/subassembly level is
        // descended into (the user-provided samples wrap everything one level down); leaves
        // report their Transform2, which SolidWorks gives in ROOT-assembly space. The IR stays
        // FLAT — this read is ground-truth acquisition, and the artifact notes the wrapper.
        private void CollectLeafComponents(IComponent2 comp, JArray arr, ref int idx, string parent)
        {
            object[] children = null;
            try { children = comp.GetChildren() as object[]; } catch { }
            if (children != null && children.Length > 0)
            {
                foreach (var ch in children)
                {
                    var c = ch as IComponent2;
                    if (c != null) CollectLeafComponents(c, arr, ref idx, comp.Name2);
                }
                return;
            }
            var cj = ComponentJson(comp, idx++);
            if (parent != null) cj["parent"] = parent;
            arr.Add(cj);
        }

        // Component tree read (B1). Top-level components in TREE order; per instance: name,
        // source path, config, fixed/suppressed flags, FULL Transform2 (the verification ground
        // truth, ADR-047). A component with children is a SUBASSEMBLY — out of scope first round
        // (ADR-047d): still reported (with child count) so the IR step can record the gap loudly.
        private JArray BuildChildrenTree(IComponent2 parentComp, int depth)
        {
            var tree = new JArray();
            if (depth >= 8) return tree;
            object[] rawChildren = null;
            try { rawChildren = parentComp.GetChildren() as object[]; } catch { }
            if (rawChildren == null) return tree;
            int cidx = 0;
            foreach (var chObj in rawChildren)
            {
                var ch = chObj as IComponent2;
                if (ch == null) continue;
                var cj = ComponentJson(ch, cidx++);
                try
                {
                    int grandChildren = ch.IGetChildrenCount();
                    if (grandChildren > 0)
                    {
                        cj["children"] = grandChildren;
                        cj["is_subassembly"] = true;
                        cj["children_tree"] = BuildChildrenTree(ch, depth + 1);
                    }
                }
                catch { }
                var t = TransformJson(ch);
                if (t != null) cj["transform"] = t;
                tree.Add(cj);
            }
            return tree;
        }

        private JObject ReadComponents(IModelDoc2 modelDoc, IAssemblyDoc asm, bool includeChildren = false, int offset = 0, int limit = 0)
        {
            var root = new JObject();
            var arr = new JArray();
            int idx = 0;
            bool paged = offset > 0 || limit > 0;
            int endIdx = limit > 0 ? offset + limit : int.MaxValue;
            var comps = ComponentsInTreeOrder(modelDoc, asm);
            foreach (var comp in comps)
            {
                if (comp == null) continue;
                if (!paged || (idx >= offset && idx < endIdx))
                {
                    var cj = ComponentJson(comp, idx);
                    try
                    {
                        int children = comp.IGetChildrenCount();
                        if (children > 0)
                        {
                            cj["children"] = children;
                            cj["is_subassembly"] = true;
                            if (includeChildren)
                                cj["children_tree"] = BuildChildrenTree(comp, 1);
                        }
                    }
                    catch { }
                    var t = TransformJson(comp);
                    if (t != null) cj["transform"] = t;
                    arr.Add(cj);
                }
                idx++;
            }
            root["component_count"] = arr.Count;
            root["rotation_order"] = "row_major";
            if (paged)
            {
                root["total_component_count"] = idx;
                root["offset"] = offset;
                if (limit > 0) root["limit"] = limit;
                root["has_more"] = (offset + arr.Count) < idx;
            }
            root["components"] = arr;
            return root;
        }

        // Mate read (B1) — walks the MateGroup's subfeatures, which IS creation order (the IR's
        // mate grammar: creation order is law). Type/alignment from the ENUMS (never the localized
        // display name); distance/angle value in SI from the mate's own dimension (C7 verbatim);
        // per entity: owning component (null = the assembly's own datum), geometry KIND, and
        // EntityParams (location + direction + radii, assembly space) as the geometric anchor.
        // Read-only: plain FeatureData reads, no AccessSelections needed.
        private JObject ReadAssemblyFeatures(IModelDoc2 modelDoc)
        {
            var root = new JObject();
            var arr = new JArray();
            var belts = new JArray();
            int idx = 0;
            var feat = modelDoc.FirstFeature() as IFeature;
            int guard = 0;
            while (feat != null && guard++ < 5000)
            {
                string fName = "";
                string fType = "";
                try { fName = feat.Name ?? ""; } catch { }
                try { fType = feat.GetTypeName2() ?? ""; } catch { }
                var fj = new JObject
                {
                    ["i"] = idx++,
                    ["name"] = fName,
                    ["type"] = fType,
                };
                try { fj["suppressed"] = feat.IsSuppressed(); } catch { }
                try
                {
                    bool isWarn = false;
                    int ecode = feat.GetErrorCode2(out isWarn);
                    if (ecode != 0)
                    {
                        fj["error_code"] = ecode;
                        fj["is_warning"] = isWarn;
                    }
                }
                catch { }
                if (fType.IndexOf("Belt", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    try
                    {
                        var bd = feat.GetDefinition() as IBeltChainFeatureData;
                        if (bd != null)
                        {
                            var bj = new JObject { ["name"] = fName, ["type"] = fType };
                            try { bj["belt_length"] = Math.Round(bd.BeltLength, 9); } catch { }
                            try { bj["use_belt_thickness"] = bd.UseBeltThickness; } catch { }
                            try { bj["belt_thickness"] = Math.Round(bd.BeltThickness, 9); } catch { }
                            try { bj["engage_belt"] = bd.EngageBelt; } catch { }
                            try { bj["driving_length"] = bd.DrivingLength; } catch { }
                            try { bj["create_belt_part"] = bd.CreateBeltPart; } catch { }
                            try
                            {
                                var flips = bd.FlipSides as bool[];
                                if (flips != null) bj["flip_sides"] = new JArray(flips);
                            }
                            catch { }
                            try
                            {
                                var pObjs = bd.PulleyComponents as object[];
                                if (pObjs != null)
                                {
                                    bj["pulley_count"] = pObjs.Length;
                                    var pNames = new JArray();
                                    foreach (var po in pObjs)
                                    {
                                        string pn = "";
                                        try
                                        {
                                            if (po is IComponent2 pc) pn = pc.Name2 ?? "";
                                            else if (po is IEntity ent && ent.GetComponent() is IComponent2 ec) pn = ec.Name2 ?? "";
                                        }
                                        catch { }
                                        pNames.Add(pn);
                                    }
                                    bj["pulleys"] = pNames;
                                }
                            }
                            catch { }
                            fj["belt_chain"] = bj;
                            belts.Add(bj);
                        }
                    }
                    catch { }
                }
                arr.Add(fj);
                feat = feat.GetNextFeature() as IFeature;
            }
            root["feature_count"] = arr.Count;
            root["belt_chain_count"] = belts.Count;
            root["features"] = arr;
            if (belts.Count > 0) root["belt_chains"] = belts;
            return root;
        }

        private JObject ReadMates(IModelDoc2 modelDoc)
        {
            var root = new JObject();
            var arr = new JArray();
            int idx = 0;
            var feat = modelDoc.FirstFeature() as IFeature;
            int guard = 0;
            while (feat != null && guard++ < 5000)
            {
                if ((feat.GetTypeName2() ?? "") == "MateGroup")
                {
                    var sub = feat.GetFirstSubFeature() as IFeature;
                    int subGuard = 0;
                    while (sub != null && subGuard++ < 2000)
                    {
                        var mate = sub.GetSpecificFeature2() as IMate2;
                        if (mate != null)
                        {
                            var mj = new JObject();
                            mj["i"] = idx++;
                            mj["name"] = sub.Name;
                            mj["mate_group"] = feat.Name;
                            int mtype = -1;
                            try { mtype = mate.Type; } catch { }
                            mj["type"] = MateTypeName(mtype);
                            if (mtype == 10)
                            {
                                string subTypeName = "";
                                try { subTypeName = sub.GetTypeName2() ?? ""; } catch { }
                                string mName = sub.Name ?? "";
                                if (subTypeName.IndexOf("Belt", StringComparison.OrdinalIgnoreCase) >= 0
                                    || mName.IndexOf("Belt", StringComparison.OrdinalIgnoreCase) >= 0
                                    || mName.Contains("皮带"))
                                {
                                    mj["derived_from"] = "belt";
                                }
                            }
                            try
                            {
                                string rawAlign = MateAlignName(mate.Alignment);
                                mj["raw_alignment"] = rawAlign;
                                if (mtype == 11) // swMateWIDTH (Centered): normalize alignment to 'closest'
                                {
                                    mj["alignment"] = "closest";
                                    mj["width_option"] = 0;
                                }
                                else
                                {
                                    mj["alignment"] = rawAlign;
                                }
                            }
                            catch { }
                            try { mj["flipped"] = mate.Flipped; } catch { }
                            try { mj["suppressed"] = sub.IsSuppressed(); } catch { }
                            try
                            {
                                bool isWarn = false;
                                int ecode = sub.GetErrorCode2(out isWarn);
                                if (ecode != 0)
                                {
                                    mj["error_code"] = ecode;
                                    mj["is_warning"] = isWarn;
                                }
                            }
                            catch { }
                            if (mtype == 5 || mtype == 6 || mtype == 17) // distance / angle / screw carry a driving dimension
                            {
                                try
                                {
                                    var dd = mate.get_DisplayDimension2(0);
                                    var dim = dd?.GetDimension2(0);
                                    if (dim != null)
                                    {
                                        double dval = Math.Round(dim.SystemValue, 9);
                                        mj["value"] = dval; // SI: m / rad / m-per-rev
                                        if (mtype == 17) mj["pitch"] = dval;
                                    }
                                }
                                catch { }
                            }
                            var ents = new JArray();
                            int ec = 0;
                            try { ec = mate.GetMateEntityCount(); } catch { }
                            for (int i = 0; i < ec; i++)
                            {
                                try
                                {
                                    var me = mate.MateEntity(i);
                                    if (me == null) continue;
                                    var ej = new JObject();
                                    var rc = me.ReferenceComponent;
                                    ej["component"] = rc != null ? rc.Name2 : null;
                                    ej["kind"] = ResolveMateEntityKind(me);
                                    var raw = me.EntityParams;
                                    double[] prms = raw as double[];
                                    if (prms == null && raw is object[] oa)
                                        prms = Array.ConvertAll(oa, o => (double)o);
                                    if (prms != null)
                                    {
                                        string kindStr = ej["kind"]?.Value<string>() ?? "";
                                        object refObj = null;
                                        try { refObj = me.Reference; } catch { }
                                        if ((kindStr == "cylinder" || kindStr == "cone") && prms.Length >= 3)
                                        {
                                            // v0.36.8 (R3): Preserve raw IMateEntity2.EntityParams[0..2] (axis point)
                                            // before GetClosestPointOn replaces prms[0..2] with a surface pick point.
                                            ej["axis_point"] = new JArray
                                            {
                                                Math.Round(prms[0], 9),
                                                Math.Round(prms[1], 9),
                                                Math.Round(prms[2], 9),
                                            };
                                        }
                                        if (refObj is IRefPlane)
                                        {
                                            ej["is_datum_plane"] = true;
                                        }
                                        else if (refObj is IFace2 mFace && prms.Length >= 6 && (kindStr == "plane" || kindStr == "cylinder"))
                                        {
                                            try
                                            {
                                                var fBox = mFace.GetBox() as double[];
                                                if (fBox != null && fBox.Length >= 6)
                                                {
                                                    double mx = 0.5 * (fBox[0] + fBox[3]);
                                                    double my = 0.5 * (fBox[1] + fBox[4]);
                                                    double mz = 0.5 * (fBox[2] + fBox[5]);
                                                    var cp = mFace.GetClosestPointOn(mx, my, mz) as double[];
                                                    if (cp != null && cp.Length >= 3)
                                                    {
                                                        double[] cand = new[] { cp[0], cp[1], cp[2] };
                                                        Func<double[], bool> fitsMate = (double[] pt) =>
                                                        {
                                                            double ddx = pt[0] - prms[0], ddy = pt[1] - prms[1], ddz = pt[2] - prms[2];
                                                            double nx = prms[3], ny = prms[4], nz = prms[5];
                                                            double nLen = Math.Sqrt(nx * nx + ny * ny + nz * nz);
                                                            if (nLen < 1e-12) return false;
                                                            nx /= nLen; ny /= nLen; nz /= nLen;
                                                            if (kindStr == "plane")
                                                                return Math.Abs(ddx * nx + ddy * ny + ddz * nz) <= 1e-4;
                                                            double proj = ddx * nx + ddy * ny + ddz * nz;
                                                            double rx = ddx - proj * nx, ry = ddy - proj * ny, rz = ddz - proj * nz;
                                                            double rDist = Math.Sqrt(rx * rx + ry * ry + rz * rz);
                                                            double targetR = prms.Length >= 7 ? prms[6] : 0.0;
                                                            return targetR > 0.0 ? Math.Abs(rDist - targetR) <= 1e-4 : rDist <= 1e-4;
                                                        };
                                                        bool matched = fitsMate(cand);
                                                        if (!matched && rc != null && rc.Transform2 != null)
                                                        {
                                                            var td = rc.Transform2.ArrayData as double[];
                                                            if (td != null && td.Length >= 13)
                                                            {
                                                                double sc = td[12] != 0.0 ? td[12] : 1.0;
                                                                double wx = sc * (td[0] * cp[0] + td[3] * cp[1] + td[6] * cp[2]) + td[9];
                                                                double wy = sc * (td[1] * cp[0] + td[4] * cp[1] + td[7] * cp[2]) + td[10];
                                                                double wz = sc * (td[2] * cp[0] + td[5] * cp[1] + td[8] * cp[2]) + td[11];
                                                                cand = new[] { wx, wy, wz };
                                                                matched = fitsMate(cand);
                                                            }
                                                        }
                                                        if (matched)
                                                        {
                                                            double[] compOrigin = new[] { 0.0, 0.0, 0.0 };
                                                            double[] compTd = null;
                                                            if (rc != null && rc.Transform2 != null)
                                                            {
                                                                try
                                                                {
                                                                    compTd = rc.Transform2.ArrayData as double[];
                                                                    if (compTd != null && compTd.Length >= 13)
                                                                        compOrigin = new[] { compTd[9], compTd[10], compTd[11] };
                                                                }
                                                                catch { }
                                                            }
                                                            Func<double[], double> distToCompOrig = (double[] pt) =>
                                                                Math.Sqrt((pt[0] - compOrigin[0]) * (pt[0] - compOrigin[0])
                                                                    + (pt[1] - compOrigin[1]) * (pt[1] - compOrigin[1])
                                                                    + (pt[2] - compOrigin[2]) * (pt[2] - compOrigin[2]));
                                                            string srcTag = "face_closest_point";
                                                            if (kindStr == "plane" && distToCompOrig(cand) < 1e-6)
                                                            {
                                                                double dxB = fBox[3] - fBox[0], dyB = fBox[4] - fBox[1], dzB = fBox[5] - fBox[2];
                                                                double[][] probes = new[]
                                                                {
                                                                    new[] { mx + 0.25 * dxB, my, mz },
                                                                    new[] { mx - 0.25 * dxB, my, mz },
                                                                    new[] { mx, my + 0.25 * dyB, mz },
                                                                    new[] { mx, my - 0.25 * dyB, mz },
                                                                    new[] { mx, my, mz + 0.25 * dzB },
                                                                    new[] { mx, my, mz - 0.25 * dzB },
                                                                    new[] { mx + 0.25 * dxB, my + 0.25 * dyB, mz },
                                                                    new[] { mx - 0.25 * dxB, my - 0.25 * dyB, mz },
                                                                };
                                                                bool foundOffOrigin = false;
                                                                foreach (var pr in probes)
                                                                {
                                                                    var cp2 = mFace.GetClosestPointOn(pr[0], pr[1], pr[2]) as double[];
                                                                    if (cp2 == null || cp2.Length < 3) continue;
                                                                    double[] c2 = new[] { cp2[0], cp2[1], cp2[2] };
                                                                    bool m2 = fitsMate(c2);
                                                                    if (!m2 && compTd != null && compTd.Length >= 13)
                                                                    {
                                                                        double sc2 = compTd[12] != 0.0 ? compTd[12] : 1.0;
                                                                        c2 = new[]
                                                                        {
                                                                            sc2 * (compTd[0] * cp2[0] + compTd[3] * cp2[1] + compTd[6] * cp2[2]) + compTd[9],
                                                                            sc2 * (compTd[1] * cp2[0] + compTd[4] * cp2[1] + compTd[7] * cp2[2]) + compTd[10],
                                                                            sc2 * (compTd[2] * cp2[0] + compTd[5] * cp2[1] + compTd[8] * cp2[2]) + compTd[11],
                                                                        };
                                                                        m2 = fitsMate(c2);
                                                                    }
                                                                    if (m2 && distToCompOrig(c2) > 1e-5)
                                                                    {
                                                                        cand = c2;
                                                                        srcTag = "face_closest_point_off_origin";
                                                                        foundOffOrigin = true;
                                                                        break;
                                                                    }
                                                                }
                                                                if (!foundOffOrigin)
                                                                    ej["face_origin_verified"] = true;
                                                            }
                                                            prms[0] = cand[0];
                                                            prms[1] = cand[1];
                                                            prms[2] = cand[2];
                                                            ej["params_source"] = srcTag;
                                                        }
                                                    }
                                                }
                                            }
                                            catch { }
                                        }
                                        if ((refObj is IEdge || (refObj is IFace2 && kindStr == "cylinder"))
                                            && (kindStr == "circle" || kindStr == "cylinder" || kindStr == "cone")
                                            && prms.Length >= 7 && prms[6] > 0.0)
                                        {
                                            double dLen2 = prms[3] * prms[3] + prms[4] * prms[4] + prms[5] * prms[5];
                                            if (dLen2 > 1e-12)
                                                ej["origin_geom_verified"] = true;
                                        }
                                        var pa = new JArray();
                                        foreach (var v in prms) pa.Add(Math.Round(v, 9));
                                        ej["params"] = pa;
                                    }
                                    ents.Add(ej);
                                }
                                catch { }
                            }
                            mj["entities"] = ents;
                            arr.Add(mj);
                        }
                        sub = sub.GetNextSubFeature() as IFeature;
                    }
                }
                feat = feat.GetNextFeature() as IFeature;
            }
            root["mate_count"] = arr.Count;
            root["mates"] = arr;
            return root;
        }

        // Component-scoped face/edge enumeration (B3's index-first selection, ADR-047 carry-over:
        // KNOWN-LIMITATIONS #6 — coordinate picks miss real geometry; select by INDEX instead).
        // The enumeration order here is EXACTLY the order GetComponentEntity walks, so an index
        // from this read selects the same entity in add_mate. The component's transform is
        // included so the caller can map coordinates between part and assembly space.
        // v0.9.0: Server-side cache of component-local faces/edges keyed by (partPath, config, kind)
        // so repeated instances (e.g. 24 Pin Assemblies, 6 Actuator Brackets) share one enumeration.
        private static readonly Dictionary<string, JArray> _compEntityCache =
            new Dictionary<string, JArray>(StringComparer.OrdinalIgnoreCase);

        internal static void ClearComponentEntityCache() => _compEntityCache.Clear();

        // v0.9.17: Transform component-local face/edge JSON points & vectors into assembly world space
        // using the component's row-major 13-number transform (R[0..8], t[9..11]).
        // v0.33.2: Keep unrounded transformed point/normal and recompute planar equation constant d_w
        // (and transform surface_normal_raw) so |n·point - d| remains exact in world coordinates.
        private static void TransformEntityArrayToWorld(JArray items, JArray tf)
        {
            if (items == null || tf == null || tf.Count < 12) return;
            double[] r = new double[9];
            for (int i = 0; i < 9; i++) r[i] = tf[i].Value<double>();
            double tx = tf[9].Value<double>(), ty = tf[10].Value<double>(), tz = tf[11].Value<double>();

            Func<JObject, string, bool, double[]> xformVec = (obj, key, translate) =>
            {
                var arr = obj[key] as JArray;
                if (arr == null || arr.Count < 3) return null;
                double x = arr[0].Value<double>(), y = arr[1].Value<double>(), z = arr[2].Value<double>();
                double nx = r[0] * x + r[1] * y + r[2] * z + (translate ? tx : 0.0);
                double ny = r[3] * x + r[4] * y + r[5] * z + (translate ? ty : 0.0);
                double nz = r[6] * x + r[7] * y + r[8] * z + (translate ? tz : 0.0);
                obj[key] = new JArray { R6(nx), R6(ny), R6(nz) };
                return new[] { nx, ny, nz };
            };

            foreach (var tok in items)
            {
                var o = tok as JObject;
                if (o == null) continue;
                var pw = xformVec(o, "point", true);
                xformVec(o, "origin", true);
                xformVec(o, "center", true);
                xformVec(o, "start", true);
                xformVec(o, "end", true);
                xformVec(o, "mid", true);
                var nw = xformVec(o, "normal", false);
                xformVec(o, "axis", false);
                xformVec(o, "surface_normal_raw", false);
                if (o["d"] != null)
                {
                    if (nw != null && pw != null)
                    {
                        o["d"] = R6(nw[0] * pw[0] + nw[1] * pw[1] + nw[2] * pw[2]);
                    }
                    else if (nw != null)
                    {
                        double dLocal = o["d"].Value<double>();
                        o["d"] = R6(dLocal + (nw[0] * tx + nw[1] * ty + nw[2] * tz));
                    }
                }
            }
        }

        private JObject ReadComponentEntities(IAssemblyDoc asm, string componentName, bool faces,
            out string errCode, out string errMsg, int offset = 0, int limit = 0, string space = "component")
        {
            errCode = null; errMsg = null;
            var comp = FindComponentByName(asm, componentName);
            if (comp == null)
            {
                errCode = "COMPONENT_NOT_FOUND";
                string childHint = "";
                int slashIdx = componentName != null ? componentName.IndexOf('/') : -1;
                if (slashIdx > 0)
                {
                    string rootName = componentName.Substring(0, slashIdx);
                    var rootComp = FindComponentByName(asm, rootName);
                    if (rootComp != null)
                    {
                        try
                        {
                            var rawKids = rootComp.GetChildren() as object[];
                            if (rawKids != null && rawKids.Length > 0)
                            {
                                var sample = new List<string>();
                                foreach (var rk in rawKids)
                                {
                                    var kc = rk as IComponent2;
                                    if (kc != null && !string.IsNullOrEmpty(kc.Name2))
                                    {
                                        sample.Add(kc.Name2);
                                        if (sample.Count >= 12) break;
                                    }
                                }
                                if (sample.Count > 0)
                                    childHint = $" Actual children under '{rootName}': [{string.Join(", ", sample)}]. " +
                                                "Note: in IR mate sides, keep the '<component_node_id>/<child_runtime_name>' form (e.g. 'n35/PCB_txt-1').";
                            }
                        }
                        catch { }
                    }
                }
                errMsg = $"No component named '{componentName}'. Use analyze_assembly(components) for the exact Name2 values (e.g. 'Shaft-1' or 'subasm-1/child-1').{childHint}";
                return null;
            }
            var root = new JObject();
            root["component"] = comp.Name2;
            var t = TransformJson(comp);
            if (t != null) root["transform"] = t;

            string cacheKey = null;
            try
            {
                string cpath = comp.GetPathName() ?? "";
                string ccfg = comp.ReferencedConfiguration ?? "";
                int cstamp = 0;
                try { var cdoc = comp.GetModelDoc2() as IModelDoc2; if (cdoc != null) cstamp = cdoc.GetUpdateStamp(); } catch { }
                if (!string.IsNullOrEmpty(cpath))
                    cacheKey = $"{cpath.ToLowerInvariant()}|{ccfg.ToLowerInvariant()}|{cstamp}|{(faces ? "faces" : "edges")}";
            }
            catch { }

            bool worldSpace = string.Equals(space, "world", StringComparison.OrdinalIgnoreCase);
            root["space"] = worldSpace ? "world" : "component";
            if (cacheKey != null && _compEntityCache.TryGetValue(cacheKey, out var cachedArr))
            {
                var fullCopy = (JArray)cachedArr.DeepClone();
                int totalCached = fullCopy.Count;
                root[faces ? "total_face_count" : "total_edge_count"] = totalCached;
                root["cached"] = true;
                JArray outArr;
                if (offset > 0 || limit > 0)
                {
                    outArr = new JArray();
                    int end = limit > 0 ? Math.Min(totalCached, offset + limit) : totalCached;
                    for (int si = Math.Min(offset, totalCached); si < end; si++)
                        outArr.Add(fullCopy[si]);
                    root[faces ? "face_count" : "edge_count"] = outArr.Count;
                    root["returned_count"] = outArr.Count;
                    root["offset"] = offset;
                    if (limit > 0) root["limit"] = limit;
                    root["has_more"] = end < totalCached;
                }
                else
                {
                    outArr = fullCopy;
                    root[faces ? "face_count" : "edge_count"] = totalCached;
                }
                if (worldSpace) TransformEntityArrayToWorld(outArr, t);
                root[faces ? "faces" : "edges"] = outArr;
                return root;
            }

            const long budgetMs = 60000;
            var sw = System.Diagnostics.Stopwatch.StartNew();
            bool budgetExceeded = false;
            var arr = new JArray();
            int idx = 0;
            object info;
            object[] bodies = comp.GetBodies3((int)swBodyType_e.swSolidBody, out info) as object[];
            if (bodies != null)
            {
                foreach (var b in bodies)
                {
                    if (sw.ElapsedMilliseconds >= budgetMs) { budgetExceeded = true; break; }
                    var body = b as IBody2;
                    if (body == null) continue;
                    if (faces)
                    {
                        object[] fs = body.GetFaces() as object[];
                        if (fs == null) continue;
                        foreach (var f in fs)
                        {
                            if ((idx & 3) == 0 && sw.ElapsedMilliseconds >= budgetMs) { budgetExceeded = true; break; }
                            var face = f as IFace2;
                            if (face == null) continue;
                            arr.Add(BuildFaceJson(face, idx++));
                        }
                    }
                    else
                    {
                        object[] es = body.GetEdges() as object[];
                        if (es == null) continue;
                        foreach (var e in es)
                        {
                            if ((idx & 3) == 0 && sw.ElapsedMilliseconds >= budgetMs) { budgetExceeded = true; break; }
                            var edge = e as IEdge;
                            if (edge == null) continue;
                            arr.Add(BuildEdgeJson(edge, idx++));
                        }
                    }
                    if (budgetExceeded) break;
                }
            }
            if (!budgetExceeded && cacheKey != null)
            {
                if (_compEntityCache.Count >= 64) _compEntityCache.Clear();
                _compEntityCache[cacheKey] = (JArray)arr.DeepClone();
            }
            if (budgetExceeded)
            {
                root["budget_exceeded"] = true;
                root["elapsed_ms"] = sw.ElapsedMilliseconds;
            }
            int totalFound = arr.Count;
            root[faces ? "total_face_count" : "total_edge_count"] = totalFound;
            JArray finalArr;
            if (offset > 0 || limit > 0)
            {
                finalArr = new JArray();
                int end = limit > 0 ? Math.Min(totalFound, offset + limit) : totalFound;
                for (int si = Math.Min(offset, totalFound); si < end; si++)
                    finalArr.Add(arr[si]);
                root[faces ? "face_count" : "edge_count"] = finalArr.Count;
                root["returned_count"] = finalArr.Count;
                root["offset"] = offset;
                if (limit > 0) root["limit"] = limit;
                root["has_more"] = end < totalFound || budgetExceeded;
            }
            else
            {
                finalArr = arr;
                root[faces ? "face_count" : "edge_count"] = totalFound;
            }
            if (worldSpace) TransformEntityArrayToWorld(finalArr, t);
            root[faces ? "faces" : "edges"] = finalArr;
            return root;
        }

        // Resolve (component, kind, index) → the selectable entity, using the SAME enumeration
        // ReadComponentEntities reports. Supports face, edge, and (v0.8.4 A1/A2) datum_plane
        // (index 0=Front, 1=Top, 2=Right; component="@assembly" selects the assembly's own datum).
        private object GetComponentEntity(IAssemblyDoc asm, IModelDoc2 modelDoc, string componentName, string kind, int index,
            out string errCode, out string errMsg)
        {
            errCode = null; errMsg = null;
            if (kind == "datum_plane")
            {
                if (index < 0 || index > 2)
                {
                    errCode = "ENTITY_NOT_FOUND";
                    errMsg = $"datum_plane index must be 0 (front), 1 (top), or 2 (right); got {index}.";
                    return null;
                }
                IFeature f = null;
                if (string.Equals(componentName, "@assembly", StringComparison.OrdinalIgnoreCase))
                {
                    f = modelDoc?.FirstFeature() as IFeature;
                }
                else
                {
                    var dcomp = FindComponentByName(asm, componentName);
                    if (dcomp == null)
                    {
                        errCode = "COMPONENT_NOT_FOUND";
                        errMsg = $"No component named '{componentName}'.";
                        return null;
                    }
                    f = dcomp.FirstFeature() as IFeature;
                }
                int planeIdx = 0;
                int guard = 0;
                while (f != null && guard++ < 500)
                {
                    if (string.Equals(f.GetTypeName2(), "RefPlane", StringComparison.OrdinalIgnoreCase))
                    {
                        if (planeIdx == index) return f;
                        planeIdx++;
                    }
                    f = f.GetNextFeature() as IFeature;
                }
                errCode = "ENTITY_NOT_FOUND";
                errMsg = $"datum_plane index {index} not found on '{componentName}' (found {planeIdx} RefPlane features).";
                return null;
            }
            var comp = FindComponentByName(asm, componentName);
            if (comp == null)
            {
                errCode = "COMPONENT_NOT_FOUND";
                errMsg = $"No component named '{componentName}'.";
                return null;
            }
            bool faces = kind == "face";
            if (!faces && kind != "edge")
            {
                errCode = "UNSUPPORTED_ENTITY_KIND";
                errMsg = $"Entity kind '{kind}' is not supported (supported: face|edge|datum_plane|set|origin).";
                return null;
            }
            int idx = 0;
            object info;
            object[] bodies = comp.GetBodies3((int)swBodyType_e.swSolidBody, out info) as object[];
            if (bodies != null)
            {
                foreach (var b in bodies)
                {
                    var body = b as IBody2;
                    if (body == null) continue;
                    object[] items = faces ? body.GetFaces() as object[] : body.GetEdges() as object[];
                    if (items == null) continue;
                    foreach (var it in items)
                    {
                        if (it == null) continue;
                        if (idx == index) return it;
                        idx++;
                    }
                }
            }
            errCode = "ENTITY_NOT_FOUND";
            errMsg = $"{kind} index {index} not found on '{componentName}' (component has {idx} {kind}s). Re-read analyze_assembly({kind}s, component=...) — indices shift when geometry changes.";
            return null;
        }

        // analyze_assembly — the B1 READ tool. analysis_type: 'components' (tree + transforms),
        // 'mates' (creation order, enum types, values, entity anchors), 'faces'/'edges'
        // (component-scoped, index-first; requires 'component'). Read-only, no state bump.
        // mass_properties for the whole assembly: analyze_model(mass_properties) already works.
        public ExecutionResponse AnalyzeAssembly(ToolRequest request)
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
                string analysisType = (p?.Value<string>("analysis_type") ?? "components").ToLowerInvariant();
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
                var asm = modelDoc as IAssemblyDoc;
                if (asm == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "analyze_assembly requires an ASSEMBLY document.");

                var results = new List<string>();
                if (analysisType == "components")
                {
                    bool includeChildren = p?.Value<bool?>("include_children") ?? false;
                    int offset = Math.Max(0, p?.Value<int?>("offset") ?? 0);
                    int limit = Math.Max(0, p?.Value<int?>("limit") ?? 0);
                    results.Add(ReadComponents(modelDoc, asm, includeChildren, offset, limit).ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "components_flat")
                {
                    // LEAF occurrences across all nesting levels (tree order, depth-first),
                    // transforms in ROOT space — flattens wrapper/subassembly levels for
                    // ground-truth acquisition (the IR itself stays flat; nesting is noted).
                    var root = new JObject();
                    var arr = new JArray();
                    int idx = 0;
                    foreach (var comp in ComponentsInTreeOrder(modelDoc, asm))
                        CollectLeafComponents(comp, arr, ref idx, null);
                    root["component_count"] = arr.Count;
            root["rotation_order"] = "row_major";
                    root["components"] = arr;
                    results.Add(root.ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "mates")
                {
                    int offset = Math.Max(0, p?.Value<int?>("offset") ?? 0);
                    int limit = Math.Max(0, p?.Value<int?>("limit") ?? 0);
                    var matesObj = ReadMates(modelDoc);
                    if (offset > 0 || limit > 0)
                    {
                        var allMates = matesObj["mates"] as JArray ?? new JArray();
                        int total = allMates.Count;
                        var sliced = new JArray();
                        int end = limit > 0 ? Math.Min(total, offset + limit) : total;
                        for (int m = offset; m < end; m++) sliced.Add(allMates[m]);
                        matesObj["mate_count"] = total;
                        matesObj["total_mate_count"] = total;
                        matesObj["returned_count"] = sliced.Count;
                        matesObj["offset"] = offset;
                        if (limit > 0) matesObj["limit"] = limit;
                        matesObj["has_more"] = (offset + sliced.Count) < total;
                        matesObj["mates"] = sliced;
                    }
                    results.Add(matesObj.ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "features")
                {
                    results.Add(ReadAssemblyFeatures(modelDoc).ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "faces" || analysisType == "edges")
                {
                    string componentName = p?.Value<string>("component");
                    if (string.IsNullOrEmpty(componentName))
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER",
                            $"analysis_type='{analysisType}' requires 'component' (Name2 from analyze_assembly(components), e.g. 'Shaft-1').");
                    string errCode, errMsg;
                    int faceOffset = Math.Max(0, p?.Value<int?>("offset") ?? 0);
                    int faceLimit = Math.Max(0, p?.Value<int?>("limit") ?? 0);
                    string space = (p?.Value<string>("space") ?? "component").Trim().ToLowerInvariant();
                    var res = ReadComponentEntities(asm, componentName, analysisType == "faces", out errCode, out errMsg, faceOffset, faceLimit, space);
                    if (res == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode, errMsg);
                    results.Add(res.ToString(Newtonsoft.Json.Formatting.None));
                }
                else if (analysisType == "geometry")
                {
                    string bboxMode = (p?.Value<string>("bbox_mode") ?? "auto").Trim().ToLowerInvariant();
                    if (bboxMode != "auto" && bboxMode != "conservative" && bboxMode != "tight")
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"bbox_mode must be 'auto', 'conservative', or 'tight' (got '{bboxMode}').");
                    int prec = p?.Value<int?>("precision") ?? 6;
                    if (prec < 6 || prec > 12)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "precision must be an integer from 6 to 12.");

                    int topCount = ComponentsInTreeOrder(modelDoc, asm).Count;
                    var geoObj = new JObject
                    {
                        ["component_count"] = topCount
                    };
                    if (bboxMode == "tight")
                    {
                        try { asm.ResolveAllLightWeightComponents(false); } catch { }
                        var leafComps = new List<IComponent2>();
                        Action<IComponent2> collectLeaves = null;
                        collectLeaves = (IComponent2 comp) =>
                        {
                            if (comp == null) return;
                            try { if (comp.GetSuppression2() == 0) return; } catch { }
                            object[] ch = null;
                            try { ch = comp.GetChildren() as object[]; } catch { }
                            if (ch != null && ch.Length > 0)
                            {
                                foreach (var co in ch) collectLeaves(co as IComponent2);
                                return;
                            }
                            leafComps.Add(comp);
                        };
                        foreach (var tc in ComponentsInTreeOrder(modelDoc, asm)) collectLeaves(tc);

                        double minX = double.PositiveInfinity, minY = double.PositiveInfinity, minZ = double.PositiveInfinity;
                        double maxX = double.NegativeInfinity, maxY = double.NegativeInfinity, maxZ = double.NegativeInfinity;
                        int evaluated = 0, fallbackCount = 0;
                        double[][] worldDirs = {
                            new[] { -1.0, 0.0, 0.0 }, new[] { 1.0, 0.0, 0.0 },
                            new[] { 0.0, -1.0, 0.0 }, new[] { 0.0, 1.0, 0.0 },
                            new[] { 0.0, 0.0, -1.0 }, new[] { 0.0, 0.0, 1.0 },
                        };
                        foreach (var lc in leafComps)
                        {
                            bool gotComp = false;
                            try
                            {
                                var xf = lc.Transform2;
                                var d = xf?.ArrayData as double[];
                                if (d == null && xf?.ArrayData is object[] oa)
                                    d = Array.ConvertAll(oa, o => Convert.ToDouble(o));
                                if (d != null && d.Length >= 12)
                                {
                                    double s = (d.Length >= 13 && d[12] > 1e-9) ? d[12] : 1.0;
                                    double c0x = d[0], c0y = d[1], c0z = d[2];
                                    double c1x = d[3], c1y = d[4], c1z = d[5];
                                    double c2x = d[6], c2y = d[7], c2z = d[8];
                                    double tx = d[9], ty = d[10], tz = d[11];
                                    var compPart = lc.GetModelDoc2() as IPartDoc;
                                    var localBodies = compPart?.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                                    if (localBodies != null && localBodies.Length > 0)
                                    {
                                        foreach (var bo in localBodies)
                                        {
                                            var b = bo as IBody2;
                                            if (b == null) continue;
                                            foreach (var w in worldDirs)
                                            {
                                                double dlx = w[0] * c0x + w[1] * c0y + w[2] * c0z;
                                                double dly = w[0] * c1x + w[1] * c1y + w[2] * c1z;
                                                double dlz = w[0] * c2x + w[1] * c2y + w[2] * c2z;
                                                double lx = 0, ly = 0, lz = 0;
                                                if (b.GetExtremePoint(dlx, dly, dlz, out lx, out ly, out lz))
                                                {
                                                    double wx = s * (lx * c0x + ly * c1x + lz * c2x) + tx;
                                                    double wy = s * (lx * c0y + ly * c1y + lz * c2y) + ty;
                                                    double wz = s * (lx * c0z + ly * c1z + lz * c2z) + tz;
                                                    if (wx < minX) minX = wx; if (wx > maxX) maxX = wx;
                                                    if (wy < minY) minY = wy; if (wy > maxY) maxY = wy;
                                                    if (wz < minZ) minZ = wz; if (wz > maxZ) maxZ = wz;
                                                    gotComp = true;
                                                }
                                            }
                                        }
                                    }
                                }
                                if (!gotComp)
                                {
                                    object bInfo;
                                    var wb = lc.GetBodies3((int)swBodyType_e.swSolidBody, out bInfo) as object[];
                                    if (wb != null && wb.Length > 0)
                                    {
                                        foreach (var bo in wb)
                                        {
                                            var b = bo as IBody2;
                                            if (b == null) continue;
                                            foreach (var w in worldDirs)
                                            {
                                                double wx = 0, wy = 0, wz = 0;
                                                if (b.GetExtremePoint(w[0], w[1], w[2], out wx, out wy, out wz))
                                                {
                                                    if (wx < minX) minX = wx; if (wx > maxX) maxX = wx;
                                                    if (wy < minY) minY = wy; if (wy > maxY) maxY = wy;
                                                    if (wz < minZ) minZ = wz; if (wz > maxZ) maxZ = wz;
                                                    gotComp = true;
                                                }
                                            }
                                        }
                                    }
                                }
                                if (!gotComp)
                                {
                                    var cb = lc.GetBox(false, false) as double[];
                                    if (cb != null && cb.Length >= 6)
                                    {
                                        if (cb[0] < minX) minX = cb[0]; if (cb[3] > maxX) maxX = cb[3];
                                        if (cb[1] < minY) minY = cb[1]; if (cb[4] > maxY) maxY = cb[4];
                                        if (cb[2] < minZ) minZ = cb[2]; if (cb[5] > maxZ) maxZ = cb[5];
                                        gotComp = true;
                                        fallbackCount++;
                                    }
                                }
                            }
                            catch { fallbackCount++; }
                            if (gotComp) evaluated++;
                        }
                        geoObj["evaluated_leaf_components"] = evaluated;
                        geoObj["fallback_components"] = fallbackCount;
                        geoObj["bbox_method"] = fallbackCount == 0 ? "component_extreme_point_world_tight" : "hybrid_extreme_point_with_box_fallback";
                        geoObj["bbox_is_conservative"] = fallbackCount > 0;
                        if (evaluated > 0 && !double.IsInfinity(minX))
                        {
                            geoObj["bbox_min_x"] = System.Math.Round(minX, prec);
                            geoObj["bbox_min_y"] = System.Math.Round(minY, prec);
                            geoObj["bbox_min_z"] = System.Math.Round(minZ, prec);
                            geoObj["bbox_max_x"] = System.Math.Round(maxX, prec);
                            geoObj["bbox_max_y"] = System.Math.Round(maxY, prec);
                            geoObj["bbox_max_z"] = System.Math.Round(maxZ, prec);
                            geoObj["bbox_dx"] = System.Math.Round(maxX - minX, prec);
                            geoObj["bbox_dy"] = System.Math.Round(maxY - minY, prec);
                            geoObj["bbox_dz"] = System.Math.Round(maxZ - minZ, prec);
                        }
                    }
                    else
                    {
                        double[] box = asm.GetBox(0) as double[];
                        if (box == null)
                        {
                            var rawBox = asm.GetBox(0) as object[];
                            if (rawBox != null && rawBox.Length >= 6)
                                box = System.Array.ConvertAll(rawBox, o => System.Convert.ToDouble(o));
                        }
                        geoObj["bbox_method"] = "transformed_component_aabb_conservative";
                        geoObj["bbox_is_conservative"] = true;
                        geoObj["bbox_approximation_reason"] = "assembly_GetBox_unions_rotated_component_local_AABBs_pass_bbox_mode_tight_for_exact";
                        if (box != null && box.Length >= 6)
                        {
                            geoObj["bbox_min_x"] = System.Math.Round(box[0], prec);
                            geoObj["bbox_min_y"] = System.Math.Round(box[1], prec);
                            geoObj["bbox_min_z"] = System.Math.Round(box[2], prec);
                            geoObj["bbox_max_x"] = System.Math.Round(box[3], prec);
                            geoObj["bbox_max_y"] = System.Math.Round(box[4], prec);
                            geoObj["bbox_max_z"] = System.Math.Round(box[5], prec);
                            geoObj["bbox_dx"] = System.Math.Round(box[3] - box[0], prec);
                            geoObj["bbox_dy"] = System.Math.Round(box[4] - box[1], prec);
                            geoObj["bbox_dz"] = System.Math.Round(box[5] - box[2], prec);
                        }
                    }
                    results.Add(geoObj.ToString(Newtonsoft.Json.Formatting.None));
                }
                else
                {
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "UNSUPPORTED_ANALYSIS_TYPE",
                        $"analysis_type '{analysisType}' is not supported. Supported: components, components_flat, mates, faces, edges, geometry.");
                }

                // Read-only — no state bump (same pattern as AnalyzeModel).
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
                        DocumentType = "ASSEMBLY",
                        ActiveSketch = null,
                        Features = results,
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

        // open_new_assembly — blank ASSEMBLY document (the twin of open_new_part).
        public ExecutionResponse OpenNewAssembly(ToolRequest request)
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

                if (string.IsNullOrEmpty(templatePath))
                {
                    templatePath = _solidWorks.GetUserPreferenceStringValue(
                        (int)swUserPreferenceStringValue_e.swDefaultTemplateAssembly);
                }

                if (string.IsNullOrEmpty(templatePath) || !System.IO.File.Exists(templatePath))
                {
                    string templatesDir = System.IO.Path.Combine(
                        System.Environment.GetFolderPath(System.Environment.SpecialFolder.CommonApplicationData),
                        "SolidWorks");
                    var found = System.IO.Directory.GetFiles(templatesDir, "*.asmdot",
                        System.IO.SearchOption.AllDirectories);
                    if (found.Length == 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "TEMPLATE_NOT_FOUND",
                            "No assembly template (.asmdot) found. Set a default template in SolidWorks → Tools → Options → Default Templates.");
                    templatePath = found[0];
                }

                object doc = _solidWorks.NewDocument(templatePath, 0, 0, 0);
                var modelDoc = doc as IModelDoc2;
                if (modelDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DOCUMENT_CREATION_FAILED",
                        $"SolidWorks NewDocument returned null. Template used: '{templatePath}'.");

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
                        DocumentType = "ASSEMBLY",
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

        // insert_component — AddComponent5 (B3). The component document must be LOADED first
        // (AddComponent5 contract), so we preload it silently, re-activate the assembly, insert,
        // then close the preloaded doc (the assembly holds its own reference). fixed=true fixes
        // the inserted instance; fixed=false explicitly unfixes (SolidWorks auto-fixes a first
        // component in some flows — we make the state deterministic either way, C7 spirit).
        // Kept temporarily as a reference for the old AddComponent5 route. The public entry now
        // delegates to AddComponents3 in SolidWorksService.AssemblyWrite.cs; no automatic fallback
        // is allowed after a batch failure because partial insertions may already exist.
        private ExecutionResponse InsertComponentLegacy(ToolRequest request)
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
                if (string.IsNullOrEmpty(filePath))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "file_path is required (.sldprt to insert).");
                if (!System.IO.File.Exists(filePath))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "FILE_NOT_FOUND", $"No file at '{filePath}'.");
                double x = p?.Value<double?>("x") ?? 0.0;
                double y = p?.Value<double?>("y") ?? 0.0;
                double z = p?.Value<double?>("z") ?? 0.0;
                string config = p?.Value<string>("config") ?? "";
                bool? fixedFlag = p?.Value<bool?>("fixed");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                if (asm == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "insert_component requires an ASSEMBLY document to be active (open_new_assembly first).");
                string asmTitle = modelDoc.GetTitle();

                // Preload the component document (required by AddComponent5), then restore the
                // assembly as active — OpenDoc6 activates what it opens.
                int e1 = 0, w1 = 0;
                var partDoc = _solidWorks.OpenDoc6(filePath, (int)swDocumentTypes_e.swDocPART,
                    (int)swOpenDocOptions_e.swOpenDocOptions_Silent, "", ref e1, ref w1) as IModelDoc2;
                if (partDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "OPEN_FAILED", $"Could not preload '{filePath}' (errors={e1}).");
                string partTitle = partDoc.GetTitle();
                int actErr = 0;
                _solidWorks.ActivateDoc3(asmTitle, false, 1 /* swDontRebuildActiveDoc */, ref actErr);

                var comp = asm.AddComponent5(filePath,
                    0 /* swAddComponentConfigOptions_CurrentSelectedConfig */, "",
                    false, config, x, y, z);
                if (comp == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INSERT_FAILED",
                        $"AddComponent5 returned null for '{filePath}' (config='{config}'). The file must be a loadable part/assembly document.");

                // Optional FULL transform placement (13 doubles: 3x3 rotation row-major, translation
                // xyz, scale — the exact layout analyze_assembly reports). Needed for mate-less
                // imported assemblies (1-3 class) whose fixed components sit at arbitrary rotations
                // x/y/z alone cannot express. JSON-string param per the ADR-022 idiom.
                string transformJson = p?.Value<string>("transform_json");
                if (!string.IsNullOrEmpty(transformJson) && transformJson != "[]")
                {
                    var tvals = Newtonsoft.Json.Linq.JArray.Parse(transformJson);
                    if (tvals.Count < 13)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", "transform_json needs 13 numbers: 9 rotation (row-major) + 3 translation + scale.");
                    var arr = new double[16];
                    for (int i = 0; i < 13; i++) arr[i] = (double)tvals[i];
                    arr[13] = arr[14] = arr[15] = 0.0;
                    var mu = _solidWorks.IGetMathUtility();
                    var xf = mu.CreateTransform(arr) as MathTransform;
                    if (xf == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "TRANSFORM_FAILED", "CreateTransform rejected the array.");
                    comp.Transform2 = xf;
                }

                // Deterministic fixed state when the caller asked for one.
                if (fixedFlag.HasValue && comp.IsFixed() != fixedFlag.Value)
                {
                    modelDoc.ClearSelection2(true);
                    if (comp.Select4(false, null, false))
                    {
                        if (fixedFlag.Value) asm.FixComponent(); else asm.UnfixComponent();
                    }
                    modelDoc.ClearSelection2(true);
                }

                // Close the preloaded standalone doc — the assembly keeps its own reference.
                try { if (partTitle != asmTitle) _solidWorks.CloseDoc(partTitle); } catch { }

                // CloseDoc leaves the ACTIVE doc unpredictable (observed live: the next call saw a
                // non-assembly active doc). Re-activate the assembly deterministically.
                int actErr2 = 0;
                _solidWorks.ActivateDoc3(asmTitle, false, 1 /* swDontRebuildActiveDoc */, ref actErr2);

                modelDoc.EditRebuild3();

                var features = new List<string>();
                // features[0] = the PLAIN runtime component name (instance-numbered Name2) — the
                // pycompiler records features[0] as the node's runtime name, exactly like created
                // feature names elsewhere; mates reference components through it.
                features.Add(comp.Name2);
                features.Add($"fixed={comp.IsFixed()}");
                var tj = TransformJson(comp);
                if (tj != null) features.Add("transform=" + tj.ToString(Newtonsoft.Json.Formatting.None));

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
                        DocumentType = "ASSEMBLY",
                        ActiveSketch = null,
                        Features = features,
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

        // The most recent mate feature's name (the MateGroup's LAST subfeature) — AddMate5
        // returns a Mate2 with no name accessor, so the readback goes through the tree.
        private string LastMateName(IModelDoc2 modelDoc)
        {
            string last = null;
            var feat = modelDoc.FirstFeature() as IFeature;
            int guard = 0;
            while (feat != null && guard++ < 5000)
            {
                if ((feat.GetTypeName2() ?? "") == "MateGroup")
                {
                    var sub = feat.GetFirstSubFeature() as IFeature;
                    int subGuard = 0;
                    while (sub != null && subGuard++ < 2000)
                    {
                        if (sub.GetSpecificFeature2() is IMate2) last = sub.Name;
                        sub = sub.GetNextSubFeature() as IFeature;
                    }
                }
                feat = feat.GetNextFeature() as IFeature;
            }
            return last;
        }

        // add_mate — AddMate5 (B3). Entity selection is INDEX-FIRST: each side is
        // (component Name2, nested path 'subasm-1/child-1', or '@assembly' for assembly datum_plane;
        //  kind face|edge|datum_plane; index from analyze_assembly(faces|edges, component) or 0=front/1=top/2=right).
        // value: METERS for distance, DEGREES for angle (C4 — degrees at tool boundaries).
        // After the mate: rebuild + report BOTH sides' component transforms (the per-mate stop
        // check — compare against the original's readback before the next mate).
        public ExecutionResponse AddMateTool(ToolRequest request)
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
                string mateType = p?.Value<string>("mate_type");
                int mateTypeInt = MateTypeFromName(mateType);
                if (mateTypeInt < 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "UNSUPPORTED_MATE_TYPE",
                        $"mate_type '{mateType}' is not supported. Supported: coincident, concentric, perpendicular, parallel, tangent, distance, angle, gear, width, lock, screw.");
                int alignInt = MateAlignFromName(p?.Value<string>("alignment"));
                bool flip = p?.Value<bool?>("flip") ?? false;
                double value = p?.Value<double?>("value") ?? 0.0;
                double? reqPitch = p?.Value<double?>("pitch");
                double? valueMin = p?.Value<double?>("value_min");
                double? valueMax = p?.Value<double?>("value_max");
                double gearRatioNum = p?.Value<double?>("gear_ratio_num") ?? 1.0;
                double gearRatioDen = p?.Value<double?>("gear_ratio_den") ?? 1.0;
                bool lockRotation = p?.Value<bool?>("lock_rotation") ?? false;
                bool forPositioningOnly = p?.Value<bool?>("for_positioning_only") ?? false;
                bool rebuild = p?.Value<bool?>("rebuild") ?? true;
                if (mateTypeInt == 10 && (gearRatioNum <= 0.0 || gearRatioDen <= 0.0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "gear mate requires gear_ratio_num > 0 and gear_ratio_den > 0.");
                if (valueMin.HasValue && valueMax.HasValue && valueMin.Value > valueMax.Value)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "INVALID_PARAMETER", "value_min must be <= value_max.");

                string aComp = p?.Value<string>("a_component");
                string aKind = (p?.Value<string>("a_kind") ?? "face").ToLowerInvariant();
                int aIndex = p?.Value<int?>("a_index") ?? -1;
                string bComp = p?.Value<string>("b_component");
                string bKind = (p?.Value<string>("b_kind") ?? "face").ToLowerInvariant();
                int bIndex = p?.Value<int?>("b_index") ?? -1;
                string cComp = p?.Value<string>("c_component");
                string cKind = (p?.Value<string>("c_kind") ?? "face").ToLowerInvariant();
                int cIndex = p?.Value<int?>("c_index") ?? -1;
                string dComp = p?.Value<string>("d_component");
                string dKind = (p?.Value<string>("d_kind") ?? "face").ToLowerInvariant();
                int dIndex = p?.Value<int?>("d_index") ?? -1;
                bool isWidth = mateTypeInt == 11;
                if (string.IsNullOrEmpty(aComp) || string.IsNullOrEmpty(bComp) || aIndex < 0 || bIndex < 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "a_component/a_index and b_component/b_index are required (indices from analyze_assembly(faces|edges, component=...)).");
                if (isWidth && (string.IsNullOrEmpty(cComp) || string.IsNullOrEmpty(dComp) || cIndex < 0 || dIndex < 0))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "width mate requires 4 entities: a_* and b_* (width pair, mark 1) plus c_* and d_* (tab pair, mark 16).");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                if (asm == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "add_mate requires an ASSEMBLY document to be active.");
                string asmTitle = modelDoc.GetTitle();
                var swTotal = System.Diagnostics.Stopwatch.StartNew();
                long resolveMs = 0, selectMs = 0, solveMs = 0, rebuildMs = 0, readbackMs = 0;

                try
                {
                var swStage = System.Diagnostics.Stopwatch.StartNew();
                var compCache = new Dictionary<string, IComponent2>(StringComparer.OrdinalIgnoreCase);
                string errCode, errMsg;
                object entA = GetComponentEntityCached(asm, modelDoc, aComp, aKind, aIndex, compCache, null, out errCode, out errMsg);
                if (entA == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode, "side A: " + errMsg);
                object entB = GetComponentEntityCached(asm, modelDoc, bComp, bKind, bIndex, compCache, null, out errCode, out errMsg);
                if (entB == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode, "side B: " + errMsg);
                object entC = null, entD = null;
                if (isWidth)
                {
                    entC = GetComponentEntityCached(asm, modelDoc, cComp, cKind, cIndex, compCache, null, out errCode, out errMsg);
                    if (entC == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode, "side C (tab 1): " + errMsg);
                    entD = GetComponentEntityCached(asm, modelDoc, dComp, dKind, dIndex, compCache, null, out errCode, out errMsg);
                    if (entD == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), errCode, "side D (tab 2): " + errMsg);
                }
                string kindErr = CheckEntityExpectedKind(entA, p?.Value<string>("a_expected_kind"), "side A")
                    ?? CheckEntityExpectedKind(entB, p?.Value<string>("b_expected_kind"), "side B")
                    ?? (isWidth ? CheckEntityExpectedKind(entC, p?.Value<string>("c_expected_kind"), "side C") : null)
                    ?? (isWidth ? CheckEntityExpectedKind(entD, p?.Value<string>("d_expected_kind"), "side D") : null);
                if (kindErr != null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(), "ENTITY_KIND_MISMATCH", kindErr);

                resolveMs = swStage.ElapsedMilliseconds;
                swStage.Restart();

                modelDoc.ClearSelection2(true);
                var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                var sd1 = selMgr?.CreateSelectData();
                if (sd1 != null) sd1.Mark = 1; // standard mate & width-pair entities carry mark 1
                bool selA = SelectMateObject(modelDoc, entA, 1, sd1);
                bool selB = SelectMateObject(modelDoc, entB, 1, sd1);
                bool selC = true, selD = true;
                if (isWidth)
                {
                    // SolidWorks AddMate5 swMateWIDTH: width references = Mark 1, tab references = Mark 16.
                    var sd16 = selMgr?.CreateSelectData();
                    if (sd16 != null) sd16.Mark = 16;
                    selC = SelectMateObject(modelDoc, entC, 16, sd16);
                    selD = SelectMateObject(modelDoc, entD, 16, sd16);
                }
                selectMs = swStage.ElapsedMilliseconds;
                if (!selA || !selB || !selC || !selD)
                {
                    modelDoc.ClearSelection2(true);
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SELECTION_FAILED", $"Entity selection failed (A={selA}, B={selB}" + (isWidth ? $", C={selC}, D={selD}" : "") + ").");
                }

                double dist = 0, distU = 0, distL = 0, ang = 0, angU = 0, angL = 0;
                double screwPitch = 0;
                if (mateTypeInt == 5)
                {
                    dist = value;
                    distL = valueMin ?? value;
                    distU = valueMax ?? value;
                }
                else if (mateTypeInt == 17)
                {
                    screwPitch = reqPitch.HasValue && reqPitch.Value > 0 ? reqPitch.Value : (value > 0 ? value : 0.0);
                    dist = screwPitch;
                }
                if (mateTypeInt == 6)
                {
                    ang = value * Math.PI / 180.0;
                    angL = (valueMin ?? value) * Math.PI / 180.0;
                    angU = (valueMax ?? value) * Math.PI / 180.0;
                }

                swStage.Restart();
                int errStat = 0;
                var mate = asm.AddMate5(mateTypeInt, alignInt, flip,
                    dist, distU, distL,
                    mateTypeInt == 10 ? gearRatioNum : 0.0,
                    mateTypeInt == 10 ? gearRatioDen : 0.0,
                    ang, angU, angL,
                    forPositioningOnly, lockRotation, 0 /* WidthMateOption */,
                    out errStat);
                solveMs = swStage.ElapsedMilliseconds;
                modelDoc.ClearSelection2(true);
                if (mate == null)
                {
                    ExecLog.Write($"add_mate {mateType} FAILED err={errStat} resolve={resolveMs}ms select={selectMs}ms solve={solveMs}ms");
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "ADD_MATE_FAILED",
                        $"AddMate5 returned null (ErrorStatus={errStat}, swAddMateError_e). Check the entity kinds fit the mate type (e.g. concentric wants cylindrical faces; coincident/concentric with a circular edge needs anchor.kind='circle' (edge), not 'cylinder') and the alignment.");
                }

                double? writtenPitch = null;
                if (mateTypeInt == 17 && screwPitch > 0)
                {
                    try
                    {
                        var dd = mate.get_DisplayDimension2(0);
                        var dim = dd?.GetDimension2(0);
                        if (dim != null)
                        {
                            dim.SystemValue = screwPitch;
                            writtenPitch = Math.Round(dim.SystemValue, 9);
                        }
                    }
                    catch (Exception pex)
                    {
                        ExecLog.Write($"add_mate screw pitch set warning: {pex.Message}");
                    }
                }

                swStage.Restart();
                if (rebuild)
                    modelDoc.EditRebuild3();
                rebuildMs = swStage.ElapsedMilliseconds;

                swStage.Restart();
                var features = new List<string>();
                if (rebuild)
                {
                    string mateName = LastMateName(modelDoc);
                    if (mateName != null) features.Add($"mate={mateName}");
                }
                features.Add($"type={MateTypeName(mateTypeInt)}");
                if (writtenPitch.HasValue) features.Add($"pitch={writtenPitch.Value}");
                features.Add($"error_status={errStat}");
                features.Add($"created=true");
                features.Add($"rebuilt={rebuild.ToString().ToLowerInvariant()}");
                string solverStatus = errStat == 1 ? "ok"
                    : errStat == 2 ? "overdefined"
                    : errStat == 3 ? "incorrect_selections"
                    : errStat == 4 ? "incorrect_mate_type"
                    : errStat == 5 ? "warning_or_alignment"
                    : $"code_{errStat}";
                features.Add($"solver_status={solverStatus}");
                if (rebuild)
                {
                    compCache.TryGetValue(aComp, out var compA);
                    compCache.TryGetValue(bComp, out var compB);
                    var ta = compA != null ? TransformJson(compA) : null;
                    var tb = compB != null ? TransformJson(compB) : null;
                    if (ta != null) features.Add("a_transform=" + ta.ToString(Newtonsoft.Json.Formatting.None));
                    if (tb != null) features.Add("b_transform=" + tb.ToString(Newtonsoft.Json.Formatting.None));
                    if (isWidth)
                    {
                        compCache.TryGetValue(cComp, out var compC);
                        compCache.TryGetValue(dComp, out var compD);
                        var tc = compC != null ? TransformJson(compC) : null;
                        var td = compD != null ? TransformJson(compD) : null;
                        if (tc != null) features.Add("c_transform=" + tc.ToString(Newtonsoft.Json.Formatting.None));
                        if (td != null) features.Add("d_transform=" + td.ToString(Newtonsoft.Json.Formatting.None));
                    }
                }
                readbackMs = swStage.ElapsedMilliseconds;
                long totalMs = swTotal.ElapsedMilliseconds;
                features.Add($"timing_ms={{\"resolve\":{resolveMs},\"select\":{selectMs},\"solve\":{solveMs},\"rebuild\":{rebuildMs},\"readback\":{readbackMs},\"total\":{totalMs}}}");
                ExecLog.Write($"add_mate {mateType}: resolve={resolveMs}ms select={selectMs}ms solve={solveMs}ms rebuild={rebuildMs}ms readback={readbackMs}ms total={totalMs}ms err={errStat}");

                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        ActiveDocument = asmTitle,
                        DocumentType = "ASSEMBLY",
                        ActiveSketch = null,
                        Features = features,
                        Dimensions = new List<string>()
                    },
                    Error = null
                };
                _guard.RegisterCompleted(request.OperationId, response);
                return response;
                }
                finally
                {
                    RestoreActiveDoc(asmTitle);
                }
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

        // v0.9.6: Optional expected_kind fail-fast check for direct face_index/edge_index anchors
        // (prevents wrong-index hangs like H-845 Concentric40 >200s inside AddMate5).
        private static string CheckEntityExpectedKind(object ent, string expectedKind, string sideLabel)
        {
            if (ent == null || string.IsNullOrWhiteSpace(expectedKind)) return null;
            string ek = expectedKind.Trim().ToLowerInvariant();
            if (ek == "face" || ek == "edge" || ek == "datum_plane" || ek == "set" || ek == "origin") return null;
            try
            {
                if (ent is IFace2 f)
                {
                    var surf = f.IGetSurface();
                    if (surf != null)
                    {
                        string actual = surf.IsPlane() ? "plane"
                            : surf.IsCylinder() ? "cylinder"
                            : surf.IsCone() ? "cone"
                            : surf.IsSphere() ? "sphere"
                            : "surface";
                        if (ek != actual && !(ek == "swept_surface" && actual == "surface"))
                            return $"{sideLabel}: expected face kind '{ek}', but resolved face_index has actual kind '{actual}'.";
                    }
                }
                else if (ent is IEdge e)
                {
                    var cv = e.IGetCurve();
                    if (cv != null)
                    {
                        string actual = cv.IsLine() ? "line"
                            : cv.IsCircle() ? "circle"
                            : "curve";
                        if (ek != actual && !(ek == "arc" && actual == "circle"))
                            return $"{sideLabel}: expected edge kind '{ek}', but resolved edge_index has actual kind '{actual}'.";
                    }
                }
            }
            catch { }
            return null;
        }

        private void RestoreActiveDoc(string asmTitle)
        {
            if (string.IsNullOrEmpty(asmTitle)) return;
            try
            {
                var curActive = _solidWorks.IActiveDoc2 as IModelDoc2;
                if (curActive == null || !string.Equals(curActive.GetTitle(), asmTitle, StringComparison.OrdinalIgnoreCase))
                {
                    int actErr = 0;
                    _solidWorks.ActivateDoc3(asmTitle, false, (int)swRebuildOnActivation_e.swDontRebuildActiveDoc, ref actErr);
                }
            }
            catch { }
        }

        // v0.9.13: Wrapper for Origin mate references so SelectMateObject selects EXTSKETCHPOINT
        // ("Point1@<originName>@<comp>@<asm>") — required by AddMate5 for distance/coincident point mates.
        private sealed class OriginMateRef
        {
            public string SelectName;
            public IFeature Feature;
        }

        // v0.9.13: Unified selector for face/edge (IEntity), datum_plane (IFeature), origin (OriginMateRef), and component set (IComponent2).
        private static bool SelectMateObject(IModelDoc2 modelDoc, object ent, int mark, SelectData sd)
        {
            if (ent == null) return false;
            if (ent is OriginMateRef oref)
            {
                if (modelDoc != null && !string.IsNullOrEmpty(oref.SelectName))
                {
                    if (modelDoc.Extension.SelectByID2(oref.SelectName, "EXTSKETCHPOINT", 0, 0, 0, true, mark, null, 0))
                        return true;
                }
                return oref.Feature != null && oref.Feature.Select2(true, mark);
            }
            if (ent is IComponent2 comp) return comp.Select4(true, sd, false);
            if (ent is IFeature feat) return feat.Select2(true, mark);
            if (ent is IEntity entity) return entity.Select4(true, sd);
            return false;
        }

        private object GetComponentEntityCached(IAssemblyDoc asm, IModelDoc2 modelDoc, string componentName, string kind, int index,
            Dictionary<string, IComponent2> compCache, Dictionary<string, List<object>> entityCache,
            out string errCode, out string errMsg)
        {
            errCode = null; errMsg = null;
            if (kind == "set" || kind == "body_set")
            {
                if (string.Equals(componentName, "@assembly", StringComparison.OrdinalIgnoreCase))
                {
                    errCode = "INVALID_PARAMETER";
                    errMsg = "kind='set' requires a component occurrence name, not '@assembly'.";
                    return null;
                }
                IComponent2 scomp = null;
                if (compCache == null || !compCache.TryGetValue(componentName, out scomp))
                {
                    scomp = FindComponentByName(asm, componentName);
                    if (scomp != null && compCache != null) compCache[componentName] = scomp;
                }
                if (scomp == null)
                {
                    errCode = "COMPONENT_NOT_FOUND";
                    errMsg = $"No component named '{componentName}'.";
                    return null;
                }
                return scomp;
            }
            if (kind == "origin")
            {
                IFeature of = null;
                if (string.Equals(componentName, "@assembly", StringComparison.OrdinalIgnoreCase))
                    of = modelDoc?.FirstFeature() as IFeature;
                else
                {
                    IComponent2 ocomp = null;
                    if (compCache == null || !compCache.TryGetValue(componentName, out ocomp))
                    {
                        ocomp = FindComponentByName(asm, componentName);
                        if (ocomp != null && compCache != null) compCache[componentName] = ocomp;
                    }
                    if (ocomp == null)
                    {
                        errCode = "COMPONENT_NOT_FOUND";
                        errMsg = $"No component named '{componentName}'.";
                        return null;
                    }
                    of = ocomp.FirstFeature() as IFeature;
                }
                int oguard = 0;
                while (of != null && oguard++ < 500)
                {
                    if (string.Equals(of.GetTypeName2(), "OriginProfileFeature", StringComparison.OrdinalIgnoreCase))
                    {
                        string asmBase = System.IO.Path.GetFileNameWithoutExtension(modelDoc?.GetTitle() ?? "");
                        string originName = of.Name;
                        string selName = string.Equals(componentName, "@assembly", StringComparison.OrdinalIgnoreCase)
                            ? $"Point1@{originName}"
                            : $"Point1@{originName}@{componentName}@{asmBase}";
                        return new OriginMateRef { SelectName = selName, Feature = of };
                    }
                    of = of.GetNextFeature() as IFeature;
                }
                errCode = "ENTITY_NOT_FOUND";
                errMsg = $"OriginProfileFeature not found on '{componentName}'.";
                return null;
            }
            if (kind == "datum_plane")
            {
                if (index < 0 || index > 2)
                {
                    errCode = "ENTITY_NOT_FOUND";
                    errMsg = $"datum_plane index must be 0 (front), 1 (top), or 2 (right); got {index}.";
                    return null;
                }
                IFeature df = null;
                if (string.Equals(componentName, "@assembly", StringComparison.OrdinalIgnoreCase))
                    df = modelDoc?.FirstFeature() as IFeature;
                else
                {
                    IComponent2 dcomp = null;
                    if (compCache == null || !compCache.TryGetValue(componentName, out dcomp))
                    {
                        dcomp = FindComponentByName(asm, componentName);
                        if (dcomp != null && compCache != null) compCache[componentName] = dcomp;
                    }
                    if (dcomp == null)
                    {
                        errCode = "COMPONENT_NOT_FOUND";
                        errMsg = $"No component named '{componentName}'.";
                        return null;
                    }
                    df = dcomp.FirstFeature() as IFeature;
                }
                int pidx = 0, pguard = 0;
                while (df != null && pguard++ < 500)
                {
                    if (string.Equals(df.GetTypeName2(), "RefPlane", StringComparison.OrdinalIgnoreCase))
                    {
                        if (pidx == index) return df;
                        pidx++;
                    }
                    df = df.GetNextFeature() as IFeature;
                }
                errCode = "ENTITY_NOT_FOUND";
                errMsg = $"datum_plane index {index} not found on '{componentName}' (found {pidx} RefPlane features).";
                return null;
            }

            IComponent2 comp = null;
            if (compCache == null || !compCache.TryGetValue(componentName, out comp))
            {
                comp = FindComponentByName(asm, componentName);
                if (comp != null && compCache != null) compCache[componentName] = comp;
            }
            if (comp == null)
            {
                errCode = "COMPONENT_NOT_FOUND";
                errMsg = $"No component named '{componentName}'.";
                return null;
            }
            bool faces = kind == "face";
            if (!faces && kind != "edge")
            {
                errCode = "UNSUPPORTED_ENTITY_KIND";
                errMsg = $"Entity kind '{kind}' is not supported (supported: face|edge|datum_plane|set|origin).";
                return null;
            }
            if (entityCache != null)
            {
                string ekey = componentName + "|" + kind;
                if (!entityCache.TryGetValue(ekey, out var list))
                {
                    list = new List<object>();
                    object info;
                    object[] bodies = comp.GetBodies3((int)swBodyType_e.swSolidBody, out info) as object[];
                    if (bodies != null)
                    {
                        foreach (var b in bodies)
                        {
                            var body = b as IBody2;
                            if (body == null) continue;
                            object[] items = faces ? body.GetFaces() as object[] : body.GetEdges() as object[];
                            if (items == null) continue;
                            foreach (var it in items)
                                if (it != null) list.Add(it);
                        }
                    }
                    entityCache[ekey] = list;
                }
                if (index >= 0 && index < list.Count) return list[index];
                errCode = "ENTITY_NOT_FOUND";
                errMsg = $"{kind} index {index} not found on '{componentName}' (component has {list.Count} {kind}s).";
                return null;
            }
            return GetComponentEntity(asm, modelDoc, componentName, kind, index, out errCode, out errMsg);
        }

        // v0.9.3: add_mates — batch AddMate5 with per-batch component & entity array caching,
        // optional UI freeze (EnableFeatureTree / EnableGraphicsUpdate), per-mate stage timings,
        // and a single trailing EditRebuild3(). Mirrors insert_components.
        public ExecutionResponse AddMatesTool(ToolRequest request)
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
                JArray matesArr = p?["mates"] as JArray;
                if (matesArr == null)
                {
                    string mjson = p?.Value<string>("mates_json");
                    if (!string.IsNullOrWhiteSpace(mjson))
                    {
                        try { matesArr = JArray.Parse(mjson); }
                        catch (Exception ex)
                        {
                            return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                                "INVALID_PARAMETER", $"mates_json is not a valid JSON array: {ex.Message}");
                        }
                    }
                }
                if (matesArr == null || matesArr.Count == 0)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "add_mates requires a non-empty 'mates' array (or 'mates_json' string).");

                bool rebuild = p?.Value<bool?>("rebuild") ?? true;
                bool freezeUi = p?.Value<bool?>("freeze_ui") ?? true;
                bool stopOnError = p?.Value<bool?>("stop_on_error") ?? true;

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                if (asm == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "add_mates requires an ASSEMBLY document to be active.");
                string asmTitle = modelDoc.GetTitle();

                var swTotal = System.Diagnostics.Stopwatch.StartNew();
                var compCache = new Dictionary<string, IComponent2>(StringComparer.OrdinalIgnoreCase);
                var entityCache = new Dictionary<string, List<object>>(StringComparer.OrdinalIgnoreCase);
                // Pre-populate top-level components in one COM call.
                try
                {
                    var topComps = asm.GetComponents(true) as object[];
                    if (topComps != null)
                        foreach (var co in topComps)
                        {
                            var cc = co as IComponent2;
                            if (cc != null && !string.IsNullOrEmpty(cc.Name2))
                                compCache[cc.Name2] = cc;
                        }
                }
                catch { }

                var featMgr = modelDoc.FeatureManager;
                var view = modelDoc.ActiveView as IModelView;
                bool prevTree = true, prevGfx = true;
                if (freezeUi)
                {
                    try { prevTree = featMgr.EnableFeatureTree; featMgr.EnableFeatureTree = false; } catch { }
                    try { if (view != null) { prevGfx = view.EnableGraphicsUpdate; view.EnableGraphicsUpdate = false; } } catch { }
                }

                int succeeded = 0, failed = 0;
                var results = new JArray();
                long rebuildMs = 0;
                try
                {
                    var selMgr = modelDoc.SelectionManager as ISelectionMgr;
                    var sd1 = selMgr?.CreateSelectData();
                    if (sd1 != null) sd1.Mark = 1;
                    var sd16 = selMgr?.CreateSelectData();
                    if (sd16 != null) sd16.Mark = 16;

                    for (int mi = 0; mi < matesArr.Count; mi++)
                    {
                        var mp = matesArr[mi] as JObject;
                        var mres = new JObject { ["i"] = mi };
                        if (mp == null)
                        {
                            mres["status"] = "FAILED";
                            mres["error_code"] = "INVALID_PARAMETER";
                            mres["message"] = "mate entry must be an object";
                            results.Add(mres);
                            failed++;
                            if (stopOnError) break;
                            continue;
                        }
                        string mt = mp.Value<string>("mate_type");
                        int mtInt = MateTypeFromName(mt);
                        bool isWidth = mtInt == 11;
                        if (mtInt < 0)
                        {
                            mres["status"] = "FAILED"; mres["error_code"] = "UNSUPPORTED_MATE_TYPE";
                            results.Add(mres); failed++;
                            if (stopOnError) break;
                            continue;
                        }
                        string aComp = mp.Value<string>("a_component");
                        string aKind = (mp.Value<string>("a_kind") ?? "face").ToLowerInvariant();
                        int aIdx = mp.Value<int?>("a_index") ?? -1;
                        string bComp = mp.Value<string>("b_component");
                        string bKind = (mp.Value<string>("b_kind") ?? "face").ToLowerInvariant();
                        int bIdx = mp.Value<int?>("b_index") ?? -1;
                        string cComp = mp.Value<string>("c_component");
                        string cKind = (mp.Value<string>("c_kind") ?? "face").ToLowerInvariant();
                        int cIdx = mp.Value<int?>("c_index") ?? -1;
                        string dComp = mp.Value<string>("d_component");
                        string dKind = (mp.Value<string>("d_kind") ?? "face").ToLowerInvariant();
                        int dIdx = mp.Value<int?>("d_index") ?? -1;

                        if (string.IsNullOrEmpty(aComp) || string.IsNullOrEmpty(bComp) || aIdx < 0 || bIdx < 0 ||
                            (isWidth && (string.IsNullOrEmpty(cComp) || string.IsNullOrEmpty(dComp) || cIdx < 0 || dIdx < 0)))
                        {
                            mres["status"] = "FAILED"; mres["error_code"] = "MISSING_PARAMETER";
                            results.Add(mres); failed++;
                            if (stopOnError) break;
                            continue;
                        }

                        var swM = System.Diagnostics.Stopwatch.StartNew();
                        string ec, em;
                        object entA = GetComponentEntityCached(asm, modelDoc, aComp, aKind, aIdx, compCache, entityCache, out ec, out em);
                        object entB = entA != null ? GetComponentEntityCached(asm, modelDoc, bComp, bKind, bIdx, compCache, entityCache, out ec, out em) : null;
                        object entC = null, entD = null;
                        if (entA != null && entB != null && isWidth)
                        {
                            entC = GetComponentEntityCached(asm, modelDoc, cComp, cKind, cIdx, compCache, entityCache, out ec, out em);
                            entD = entC != null ? GetComponentEntityCached(asm, modelDoc, dComp, dKind, dIdx, compCache, entityCache, out ec, out em) : null;
                        }
                        long rMs = swM.ElapsedMilliseconds;
                        if (entA == null || entB == null || (isWidth && (entC == null || entD == null)))
                        {
                            mres["status"] = "FAILED"; mres["error_code"] = ec ?? "ENTITY_NOT_FOUND"; mres["message"] = em;
                            results.Add(mres); failed++;
                            if (stopOnError) break;
                            continue;
                        }

                        string kindErr = CheckEntityExpectedKind(entA, mp.Value<string>("a_expected_kind"), "side A")
                            ?? CheckEntityExpectedKind(entB, mp.Value<string>("b_expected_kind"), "side B")
                            ?? (isWidth ? CheckEntityExpectedKind(entC, mp.Value<string>("c_expected_kind"), "side C") : null)
                            ?? (isWidth ? CheckEntityExpectedKind(entD, mp.Value<string>("d_expected_kind"), "side D") : null);
                        if (kindErr != null)
                        {
                            mres["status"] = "FAILED"; mres["error_code"] = "ENTITY_KIND_MISMATCH"; mres["message"] = kindErr;
                            results.Add(mres); failed++;
                            if (stopOnError) break;
                            continue;
                        }

                        swM.Restart();
                        modelDoc.ClearSelection2(true);
                        bool selA = SelectMateObject(modelDoc, entA, 1, sd1);
                        bool selB = SelectMateObject(modelDoc, entB, 1, sd1);
                        bool selC = true, selD = true;
                        if (isWidth)
                        {
                            selC = SelectMateObject(modelDoc, entC, 16, sd16);
                            selD = SelectMateObject(modelDoc, entD, 16, sd16);
                        }
                        long sMs = swM.ElapsedMilliseconds;
                        if (!selA || !selB || !selC || !selD)
                        {
                            modelDoc.ClearSelection2(true);
                            mres["status"] = "FAILED"; mres["error_code"] = "SELECTION_FAILED";
                            results.Add(mres); failed++;
                            if (stopOnError) break;
                            continue;
                        }

                        int alignInt = MateAlignFromName(mp.Value<string>("alignment"));
                        bool flip = mp.Value<bool?>("flip") ?? false;
                        double val = mp.Value<double?>("value") ?? 0.0;
                        double? mpPitch = mp.Value<double?>("pitch");
                        double? vMin = mp.Value<double?>("value_min");
                        double? vMax = mp.Value<double?>("value_max");
                        double gNum = mp.Value<double?>("gear_ratio_num") ?? 1.0;
                        double gDen = mp.Value<double?>("gear_ratio_den") ?? 1.0;
                        bool lockRot = mp.Value<bool?>("lock_rotation") ?? false;
                        bool posOnly = mp.Value<bool?>("for_positioning_only") ?? false;
                        double screwPitch = mtInt == 17 ? (mpPitch.HasValue && mpPitch.Value > 0 ? mpPitch.Value : (val > 0 ? val : 0.0)) : 0.0;
                        double dist = mtInt == 5 ? val : (mtInt == 17 ? screwPitch : 0), distL = mtInt == 5 ? (vMin ?? val) : 0, distU = mtInt == 5 ? (vMax ?? val) : 0;
                        double ang = mtInt == 6 ? val * Math.PI / 180.0 : 0;
                        double angL = mtInt == 6 ? (vMin ?? val) * Math.PI / 180.0 : 0;
                        double angU = mtInt == 6 ? (vMax ?? val) * Math.PI / 180.0 : 0;

                        swM.Restart();
                        int errStat = 0;
                        var mate = asm.AddMate5(mtInt, alignInt, flip, dist, distU, distL,
                            mtInt == 10 ? gNum : 0.0, mtInt == 10 ? gDen : 0.0,
                            ang, angU, angL, posOnly, lockRot, 0, out errStat);
                        long solMs = swM.ElapsedMilliseconds;
                        if (mate != null && mtInt == 17 && screwPitch > 0)
                        {
                            try
                            {
                                var dd = mate.get_DisplayDimension2(0);
                                var dim = dd?.GetDimension2(0);
                                if (dim != null)
                                {
                                    dim.SystemValue = screwPitch;
                                    mres["pitch"] = Math.Round(dim.SystemValue, 9);
                                }
                            }
                            catch (Exception pex) { ExecLog.Write($"add_mates[{mi}] screw pitch set warning: {pex.Message}"); }
                        }
                        modelDoc.ClearSelection2(true);
                        RestoreActiveDoc(asmTitle);

                        mres["type"] = MateTypeName(mtInt);
                        mres["resolve_ms"] = rMs;
                        mres["select_ms"] = sMs;
                        mres["solve_ms"] = solMs;
                        mres["error_status"] = errStat;
                        if (mate == null)
                        {
                            mres["status"] = "FAILED";
                            mres["error_code"] = "ADD_MATE_FAILED";
                            results.Add(mres);
                            failed++;
                            ExecLog.Write($"add_mates[{mi}] {mt} FAILED err={errStat} r={rMs}ms s={sMs}ms sol={solMs}ms");
                            if (stopOnError) break;
                        }
                        else
                        {
                            mres["status"] = "COMPLETED";
                            results.Add(mres);
                            succeeded++;
                            ExecLog.Write($"add_mates[{mi}] {mt} OK err={errStat} r={rMs}ms s={sMs}ms sol={solMs}ms");
                        }
                    }

                    if (rebuild && succeeded > 0)
                    {
                        var swR = System.Diagnostics.Stopwatch.StartNew();
                        modelDoc.EditRebuild3();
                        rebuildMs = swR.ElapsedMilliseconds;
                    }
                }
                finally
                {
                    if (freezeUi)
                    {
                        try { featMgr.EnableFeatureTree = prevTree; } catch { }
                        try { if (view != null) view.EnableGraphicsUpdate = prevGfx; } catch { }
                    }
                    RestoreActiveDoc(asmTitle);
                }

                long totalMs = swTotal.ElapsedMilliseconds;
                ExecLog.Write($"add_mates DONE: total={matesArr.Count} ok={succeeded} fail={failed} rebuild={rebuildMs}ms total={totalMs}ms");
                var payload = new JObject
                {
                    ["total"] = matesArr.Count,
                    ["succeeded"] = succeeded,
                    ["failed"] = failed,
                    ["rebuilt"] = rebuild && succeeded > 0,
                    ["rebuild_ms"] = rebuildMs,
                    ["total_ms"] = totalMs,
                    ["results"] = results,
                };
                int newSv = _guard.GetCurrentStateVersion() + (succeeded > 0 ? 1 : 0);
                var resp = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = failed == 0 ? "COMPLETED" : (succeeded > 0 ? "COMPLETED" : "FAILED"),
                    Verified = failed == 0,
                    StateVersion = newSv,
                    CadState = new CadState
                    {
                        StateVersion = newSv,
                        ActiveDocument = asmTitle,
                        DocumentType = "ASSEMBLY",
                        ActiveSketch = null,
                        Features = new List<string> { payload.ToString(Newtonsoft.Json.Formatting.None) },
                        Dimensions = new List<string>()
                    },
                    Error = (failed > 0 && succeeded == 0)
                        ? new ExecutionError { Code = "ADD_MATES_FAILED", Message = $"All {failed} attempted mate(s) failed." }
                        : null
                };
                _guard.RegisterCompleted(request.OperationId, resp);
                return resp;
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

        // save_body_as_part — extract ONE body of a multibody part into its own SLDPRT
        // (CreateFeatureFromBody3 on a fresh part; geometry stays in the SOURCE coordinates).
        // The missing-parts half of flattened-assembly reconstruction (ADR-048): a structured
        // assembly STEP with no per-part files flattens to a multibody import; each distinct
        // body becomes a referenced part file, instances get transforms via fingerprint match.
        public ExecutionResponse SaveBodyAsPart(ToolRequest request)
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
                int bodyIndex = p?.Value<int?>("body_index") ?? -1;
                string filePath = p?.Value<string>("file_path");
                if (bodyIndex < 0 || string.IsNullOrEmpty(filePath))
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER", "body_index (>= 0) and file_path (.sldprt) are required.");

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var partDoc = modelDoc as IPartDoc;
                if (partDoc == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "save_body_as_part requires a (multibody) PART document to be active.");
                string srcTitle = modelDoc.GetTitle();

                object[] bodies = partDoc.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
                if (bodies == null || bodyIndex >= bodies.Length)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "BODY_NOT_FOUND", $"body_index {bodyIndex} out of range (document has {bodies?.Length ?? 0} solid bodies).");
                var body = bodies[bodyIndex] as IBody2;
                object copy = body.Copy2(false);
                if (copy == null) copy = body.Copy();
                if (copy == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "BODY_COPY_FAILED", "IBody2.Copy2/Copy returned null.");

                string templatePath = _solidWorks.GetUserPreferenceStringValue(
                    (int)swUserPreferenceStringValue_e.swDefaultTemplatePart);
                var newDoc = _solidWorks.NewDocument(templatePath, 0, 0, 0) as IModelDoc2;
                var newPart = newDoc as IPartDoc;
                if (newPart == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "DOCUMENT_CREATION_FAILED", "Could not create the target part document.");
                string newTitle = newDoc.GetTitle();

                var feat = newPart.CreateFeatureFromBody3(copy, false, 0) as IFeature;
                if (feat == null)
                {
                    try { _solidWorks.CloseDoc(newTitle); } catch { }
                    int actErr0 = 0;
                    _solidWorks.ActivateDoc3(srcTitle, false, 1, ref actErr0);
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "BODY_FEATURE_FAILED", "CreateFeatureFromBody3 returned null for the copied body.");
                }
                newDoc.EditRebuild3();

                string dir = System.IO.Path.GetDirectoryName(filePath);
                if (!string.IsNullOrEmpty(dir) && !System.IO.Directory.Exists(dir))
                    System.IO.Directory.CreateDirectory(dir);
                int se = 0, sw = 0;
                bool ok = newDoc.Extension.SaveAs3(filePath,
                    (int)swSaveAsVersion_e.swSaveAsCurrentVersion,
                    (int)swSaveAsOptions_e.swSaveAsOptions_Silent,
                    null, null, ref se, ref sw);
                try { _solidWorks.CloseDoc(newDoc.GetTitle()); } catch { }
                int actErr = 0;
                _solidWorks.ActivateDoc3(srcTitle, false, 1 /* swDontRebuildActiveDoc */, ref actErr);
                if (!ok)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "SAVE_FAILED", $"SaveAs3('{filePath}') failed (errors={se}, warnings={sw}).");

                var features = new List<string>();
                features.Add(System.IO.Path.GetFileName(filePath));
                try { if (!string.IsNullOrEmpty(body.Name)) features.Add("body_name=" + body.Name); } catch { }

                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        ActiveDocument = srcTitle,
                        DocumentType = "PART",
                        ActiveSketch = null,
                        Features = features,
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

        // v0.13.1: Native SolidWorks Belt/Chain assembly feature (IBeltChainFeatureData,
        // swFeatureNameID_e.swFmBeltAndChain = 119). Creates a real Belt/Chain feature in the
        // assembly tree over >= 2 pulley cylindrical faces or circular edges.
        public ExecutionResponse CreateBeltChainTool(ToolRequest request)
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
                string pulleysJson = p?.Value<string>("pulleys_json");
                JArray pulleysArr = null;
                if (!string.IsNullOrWhiteSpace(pulleysJson))
                {
                    pulleysArr = JArray.Parse(pulleysJson);
                }
                else if (p?["pulleys"] is JArray directArr)
                {
                    pulleysArr = directArr;
                }

                if (pulleysArr == null || pulleysArr.Count < 2)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "MISSING_PARAMETER",
                        "create_belt_chain requires 'pulleys_json' (JSON array of >= 2 pulley specs: [{component, kind:'face'|'edge', index, flip?}]).");

                bool useBeltThickness = p?.Value<bool?>("use_belt_thickness") ?? false;
                double beltThickness = p?.Value<double?>("belt_thickness") ?? 0.0;
                bool drivingLength = p?.Value<bool?>("driving_length") ?? false;
                double beltLength = p?.Value<double?>("belt_length") ?? 0.0;
                bool engageBelt = p?.Value<bool?>("engage_belt") ?? true;
                bool createBeltPart = p?.Value<bool?>("create_belt_part") ?? false;
                bool preservePose = p?.Value<bool?>("preserve_pose") ?? false;

                var modelDoc = _solidWorks.IActiveDoc2 as IModelDoc2;
                var asm = modelDoc as IAssemblyDoc;
                if (asm == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "WRONG_DOCUMENT_TYPE", "create_belt_chain requires an ASSEMBLY document to be active.");

                // v0.18.4 (P0-6): Optionally snapshot all top-level component transforms before
                // IBeltChainFeatureData creation so driven pulleys flipped by SW's solver can be
                // restored deterministically in-band without external set_component_transform loops.
                var savedTransforms = new List<KeyValuePair<IComponent2, MathTransform>>();
                if (preservePose)
                {
                    try
                    {
                        var topComps = asm.GetComponents(true) as object[];
                        if (topComps != null)
                        {
                            foreach (var co in topComps)
                            {
                                if (co is IComponent2 c2 && !c2.IsSuppressed() && c2.Transform2 != null)
                                    savedTransforms.Add(new KeyValuePair<IComponent2, MathTransform>(c2, c2.Transform2));
                            }
                        }
                    }
                    catch { }
                }

                string asmTitle = modelDoc.GetTitle();
                var compCache = new Dictionary<string, IComponent2>(StringComparer.OrdinalIgnoreCase);
                var pulleyWrappers = new System.Runtime.InteropServices.DispatchWrapper[pulleysArr.Count];
                var flipSides = new bool[pulleysArr.Count];

                for (int i = 0; i < pulleysArr.Count; i++)
                {
                    var item = pulleysArr[i] as JObject;
                    if (item == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "INVALID_PARAMETER", $"pulleys[{i}] must be a JSON object.");

                    string compName = item.Value<string>("component");
                    string entKind = (item.Value<string>("kind") ?? "face").ToLowerInvariant();
                    int entIndex = item.Value<int?>("index") ?? -1;
                    bool flip = item.Value<bool?>("flip") ?? false;

                    if (string.IsNullOrEmpty(compName) || entIndex < 0)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            "MISSING_PARAMETER", $"pulleys[{i}] requires non-empty 'component' and 'index' >= 0.");

                    string errCode, errMsg;
                    object ent = GetComponentEntityCached(asm, modelDoc, compName, entKind, entIndex, compCache, null, out errCode, out errMsg);
                    if (ent == null)
                        return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                            errCode, $"pulleys[{i}]: " + errMsg);

                    pulleyWrappers[i] = new System.Runtime.InteropServices.DispatchWrapper(ent);
                    flipSides[i] = flip;
                }

                modelDoc.ClearSelection2(true);
                var beltData = modelDoc.FeatureManager.CreateDefinition((int)swFeatureNameID_e.swFmBeltAndChain) as IBeltChainFeatureData;
                if (beltData == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "BELT_CHAIN_DEFINITION_FAILED",
                        "FeatureManager.CreateDefinition(swFmBeltAndChain) returned null.");

                beltData.PulleyComponents = pulleyWrappers;
                // v0.18.2 (P0-2): Always assign FlipSides (even when all false) — leaving it unset
                // can cause SolidWorks to flip driven pulleys 180 deg by default.
                beltData.FlipSides = flipSides;
                string locPlane = p?.Value<string>("belt_location_plane");
                if (!string.IsNullOrWhiteSpace(locPlane))
                {
                    int dpIdx = locPlane.Equals("front", StringComparison.OrdinalIgnoreCase) ? 0
                        : locPlane.Equals("top", StringComparison.OrdinalIgnoreCase) ? 1
                        : locPlane.Equals("right", StringComparison.OrdinalIgnoreCase) ? 2 : -1;
                    if (dpIdx >= 0)
                    {
                        string pe, pm;
                        object planeEnt = GetComponentEntityCached(asm, modelDoc, "@assembly", "datum_plane", dpIdx, compCache, null, out pe, out pm);
                        if (planeEnt != null)
                            beltData.BeltLocationPlane = planeEnt;
                    }
                }
                beltData.UseBeltThickness = useBeltThickness;
                if (useBeltThickness && beltThickness > 0)
                    beltData.BeltThickness = beltThickness;
                beltData.DrivingLength = drivingLength;
                // v0.18.2 (P0-2): Set BeltLength whenever > 0 regardless of DrivingLength so
                // non-driving reference belt length is preserved verbatim.
                if (beltLength > 0)
                    beltData.BeltLength = beltLength;
                beltData.EngageBelt = engageBelt;
                beltData.CreateBeltPart = createBeltPart;

                var feat = modelDoc.FeatureManager.CreateFeature(beltData) as IFeature;
                modelDoc.ClearSelection2(true);
                if (feat == null)
                    return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                        "BELT_CHAIN_CREATION_FAILED",
                        "FeatureManager.CreateFeature(IBeltChainFeatureData) returned null. Ensure pulley entities are coplanar cylindrical faces or circular edges on at least 2 assembly components.");

                modelDoc.EditRebuild3();

                int restoredPoseCount = 0;
                if (preservePose && savedTransforms.Count > 0)
                {
                    foreach (var kv in savedTransforms)
                    {
                        try
                        {
                            kv.Key.Transform2 = kv.Value;
                            restoredPoseCount++;
                        }
                        catch { }
                    }
                    modelDoc.EditRebuild3();
                }

                var features = new List<string> { feat.Name };
                features.Add($"pulley_count={pulleysArr.Count}");
                features.Add($"engage_belt={engageBelt.ToString().ToLowerInvariant()}");
                if (preservePose)
                    features.Add($"pose_restored={restoredPoseCount}");
                if (drivingLength && beltLength > 0)
                    features.Add($"belt_length={beltLength.ToString(System.Globalization.CultureInfo.InvariantCulture)}");

                var response = new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion() + 1,
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion() + 1,
                        ActiveDocument = asmTitle,
                        DocumentType = "ASSEMBLY",
                        ActiveSketch = null,
                        Features = features,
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
    }
}
