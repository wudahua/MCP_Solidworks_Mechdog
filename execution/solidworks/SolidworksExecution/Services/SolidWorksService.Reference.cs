// Adapted from solidworks-ai-reverse-engineering (R8-01 / R11-02, AGPL-3.0).
using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;
using SolidworksExecution.Controllers;
using SolidworksExecution.Infrastructure;
using SolidworksExecution.Models;

namespace SolidworksExecution.Services
{
    public partial class SolidWorksService
    {
        // Controller instantiates SolidWorksService per request; keep document identity on STA across requests.
        private static readonly ReferenceDocumentIdentity ReferenceDocuments = new ReferenceDocumentIdentity();

        /// <summary>
        /// Read-only full-coverage face/edge reference evidence capture (Stage 2).
        /// Reuses BuildFaceJson / BuildEdgeJson enumeration and adds owner, adjacency,
        /// single-body hidden-body verification, and full state/snapshot binding.
        /// Does not increment StateVersion.
        /// </summary>
        public ExecutionResponse CaptureReferenceEvidence(ToolRequest request)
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
                IModelDoc2 document = _solidWorks.IActiveDoc2 as IModelDoc2;
                JObject p = request.Params as JObject;
                bool includeCurved = p?.Value<bool?>("include_curved") ?? false;
                JObject evidence = ReadReferenceEvidence(document, includeCurved);
                return new ExecutionResponse
                {
                    OperationId = request.OperationId,
                    Status = "COMPLETED",
                    Verified = true,
                    StateVersion = _guard.GetCurrentStateVersion(),
                    CadState = new CadState
                    {
                        StateVersion = _guard.GetCurrentStateVersion(),
                        ActiveDocument = document.GetTitle(),
                        ActiveDocumentPath = document.GetPathName(),
                        DocumentType = DocumentTypeName(document),
                        Features = new List<string> { evidence.ToString(Formatting.None) }
                    },
                    Error = null
                };
            }
            catch (Exception error)
            {
                return BuildFailed(request.OperationId, _guard.GetCurrentStateVersion(),
                    "REFERENCE_READ_FAILED", error.Message, stage: "capture_reference_evidence");
            }
        }

        private static string ReferenceHash(byte[] bytes)
        {
            using (SHA256 algorithm = SHA256.Create())
            {
                return BitConverter.ToString(algorithm.ComputeHash(bytes)).Replace("-", "").ToLowerInvariant();
            }
        }

        private static string ReferenceFileHash(string path)
        {
            using (FileStream stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            using (SHA256 algorithm = SHA256.Create())
            {
                return BitConverter.ToString(algorithm.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
            }
        }

        private static long ReferenceIdentity(object value)
        {
            IntPtr pointer = Marshal.GetIUnknownForObject(value);
            try { return pointer.ToInt64(); }
            finally { Marshal.Release(pointer); }
        }

        private static JArray ReferenceVector(double[] values)
        {
            if (values == null || values.Length < 3)
                throw new InvalidOperationException("3-axis COM vector missing.");
            for (int i = 0; i < 3; i++)
            {
                if (double.IsNaN(values[i]) || double.IsInfinity(values[i]))
                    throw new InvalidOperationException("COM returned non-finite vector component.");
            }
            return new JArray(values[0], values[1], values[2]);
        }

        private JObject ReferenceOwner(IFace2 face)
        {
            IFeature feature = face.IGetFeature();
            if (feature == null || string.IsNullOrEmpty(feature.Name))
                throw new InvalidOperationException("Face owner feature not extracted.");
            return new JObject { ["name"] = feature.Name, ["type"] = feature.GetTypeName2() };
        }

        private static double[] NormalizeVector(double[] v)
        {
            if (v == null || v.Length < 3)
                throw new InvalidOperationException("3-axis vector missing for normalization.");
            double mag = Math.Sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]);
            if (double.IsNaN(mag) || double.IsInfinity(mag) || mag < 1e-12)
                throw new InvalidOperationException("Zero or non-finite vector cannot be normalized.");
            return new[] { v[0] / mag, v[1] / mag, v[2] / mag };
        }

        private static string ClassifyFaceKind(ISurface surface, bool includeCurved)
        {
            if (surface == null) return "unsupported";
            if (surface.IsPlane()) return "plane";
            if (!includeCurved) return "unsupported";
            if (surface.IsCylinder()) return "cylinder";
            try
            {
                int id = surface.Identity();
                if (id == (int)swSurfaceTypes_e.BSURF_TYPE || surface.IsParametric()
                    || surface.IsCone() || surface.IsSphere() || surface.IsTorus()
                    || surface.IsSwept() || surface.IsRevolved() || surface.IsBlending() || surface.IsOffset())
                    return "bspline";
            }
            catch { }
            return "unsupported";
        }

        private static JObject BuildBSplineSamples(IFace2 face, ISurface surface)
        {
            double[] bounds = face.GetUVBounds() as double[];
            if (bounds == null || bounds.Length < 4)
                throw new InvalidOperationException("B-Spline face UV bounds missing.");
            double uMin = bounds[0], uMax = bounds[1], vMin = bounds[2], vMax = bounds[3];
            bool flipSense = false;
            try { flipSense = face.FaceInSurfaceSense(); } catch { }

            double[] grid = { 0.25, 0.50, 0.75 };
            var samples = new JArray();
            double minX = double.PositiveInfinity, minY = double.PositiveInfinity, minZ = double.PositiveInfinity;
            double maxX = double.NegativeInfinity, maxY = double.NegativeInfinity, maxZ = double.NegativeInfinity;
            double sumX = 0, sumY = 0, sumZ = 0;

            foreach (double fu in grid)
            {
                double u = uMin + (uMax - uMin) * fu;
                foreach (double fv in grid)
                {
                    double v = vMin + (vMax - vMin) * fv;
                    double[] eval = surface.Evaluate(u, v, 0, 0) as double[];
                    if (eval == null || eval.Length < 6) continue;
                    bool finite = true;
                    for (int k = 0; k < 6; k++)
                    {
                        if (double.IsNaN(eval[k]) || double.IsInfinity(eval[k])) { finite = false; break; }
                    }
                    if (!finite) continue;

                    double nx = eval[3], ny = eval[4], nz = eval[5];
                    double nmag = Math.Sqrt(nx * nx + ny * ny + nz * nz);
                    if (nmag < 1e-12) continue;
                    double sign = flipSense ? -1.0 : 1.0;
                    var pt = new JArray(eval[0], eval[1], eval[2]);
                    var nrm = new JArray(sign * nx / nmag, sign * ny / nmag, sign * nz / nmag);
                    samples.Add(new JObject { ["point"] = pt, ["normal"] = nrm });

                    if (eval[0] < minX) minX = eval[0];
                    if (eval[1] < minY) minY = eval[1];
                    if (eval[2] < minZ) minZ = eval[2];
                    if (eval[0] > maxX) maxX = eval[0];
                    if (eval[1] > maxY) maxY = eval[1];
                    if (eval[2] > maxZ) maxZ = eval[2];
                    sumX += eval[0]; sumY += eval[1]; sumZ += eval[2];
                }
            }

            if (samples.Count == 0)
                throw new InvalidOperationException("No valid UV samples evaluated on B-Spline face.");

            int count = samples.Count;
            return new JObject
            {
                ["uv_samples"] = samples,
                ["sample_bbox"] = new JArray(minX, minY, minZ, maxX, maxY, maxZ),
                ["point"] = new JArray(sumX / count, sumY / count, sumZ / count)
            };
        }

        private JObject ReadReferenceEvidence(IModelDoc2 document, bool includeCurved = false)
        {
            if (document == null || document.GetType() != (int)swDocumentTypes_e.swDocPART)
                throw new InvalidOperationException("Stage 2 durable reference requires an active PART document.");

            int stamp = document.GetUpdateStamp();
            IPartDoc part = document as IPartDoc;
            if (part == null)
                throw new InvalidOperationException("Active document is not an IPartDoc.");

            // Check ALL solid bodies (visible + hidden) so a hidden second body cannot bypass single-body scope.
            object[] bodies = part.GetBodies2((int)swBodyType_e.swSolidBody, false) as object[];
            if (bodies == null || bodies.Length != 1)
                throw new InvalidOperationException("Stage 2 durable reference requires exactly one solid body (including hidden bodies).");

            IBody2 body = bodies[0] as IBody2;
            object[] visibleBodies = part.GetBodies2((int)swBodyType_e.swSolidBody, true) as object[];
            if (body == null || visibleBodies == null || visibleBodies.Length != 1 ||
                ReferenceIdentity(body) != ReferenceIdentity(visibleBodies[0]))
                throw new InvalidOperationException("The single solid body is hidden or inconsistent with visible selection enumeration.");

            object[] rawFaces = body.GetFaces() as object[];
            object[] rawEdges = body.GetEdges() as object[];
            if (rawFaces == null || rawEdges == null)
                throw new InvalidOperationException("Complete face/edge topology read failed.");

            var faces = new List<IFace2>();
            var edges = new List<IEdge>();
            var faceIndices = new Dictionary<long, int>();

            foreach (object item in rawFaces)
            {
                IFace2 face = item as IFace2;
                if (face == null) throw new InvalidOperationException("Face collection contained a null object.");
                faceIndices.Add(ReferenceIdentity(face), faces.Count);
                faces.Add(face);
            }
            foreach (object item in rawEdges)
            {
                IEdge edge = item as IEdge;
                if (edge == null) throw new InvalidOperationException("Edge collection contained a null object.");
                edges.Add(edge);
            }

            bool complete = true;
            var faceRecords = new JArray();
            var edgeRecords = new JArray();
            var originalFaces = new JArray();
            var originalEdges = new JArray();

            var faceKinds = new List<string>(faces.Count);
            for (int i = 0; i < faces.Count; i++)
            {
                ISurface sf = null;
                try { sf = faces[i].IGetSurface(); } catch { }
                faceKinds.Add(ClassifyFaceKind(sf, includeCurved));
            }

            for (int i = 0; i < faces.Count; i++)
            {
                IFace2 face = faces[i];
                originalFaces.Add(BuildFaceJson(face, i));
                var errors = new JArray();
                var record = new JObject { ["i"] = i, ["errors"] = errors };
                try
                {
                    ISurface surface = face.IGetSurface();
                    if (surface == null) throw new InvalidOperationException("Face surface missing.");
                    string fkind = faceKinds[i];
                    record["kind"] = fkind;
                    if (fkind != "unsupported")
                    {
                        record["area"] = face.GetArea();
                        record["owner"] = ReferenceOwner(face);
                        if (includeCurved)
                            record["loop_count"] = face.GetLoopCount();

                        if (fkind == "plane")
                        {
                            record["normal"] = ReferenceVector(face.Normal as double[]);
                            double[] bounds = face.GetUVBounds() as double[];
                            if (bounds == null || bounds.Length < 4)
                                throw new InvalidOperationException("Face UV bounds missing.");
                            record["point"] = ReferenceVector(
                                surface.Evaluate((bounds[0] + bounds[1]) / 2, (bounds[2] + bounds[3]) / 2, 0, 0) as double[]);
                        }
                        else if (fkind == "cylinder")
                        {
                            double[] cp = surface.CylinderParams as double[];
                            if (cp == null || cp.Length < 7 || cp[6] <= 0)
                                throw new InvalidOperationException("CylinderParams missing or invalid.");
                            record["axis_origin"] = ReferenceVector(new[] { cp[0], cp[1], cp[2] });
                            record["axis_direction"] = ReferenceVector(NormalizeVector(new[] { cp[3], cp[4], cp[5] }));
                            record["radius"] = cp[6];
                            double[] bounds = face.GetUVBounds() as double[];
                            if (bounds == null || bounds.Length < 4)
                                throw new InvalidOperationException("Cylinder face UV bounds missing.");
                            record["point"] = ReferenceVector(
                                surface.Evaluate((bounds[0] + bounds[1]) / 2, (bounds[2] + bounds[3]) / 2, 0, 0) as double[]);
                            double[] box = face.GetBox() as double[];
                            if (box != null && box.Length >= 6)
                                record["face_bbox"] = new JArray(box[0], box[1], box[2], box[3], box[4], box[5]);
                        }
                        else if (fkind == "bspline")
                        {
                            JObject bs = BuildBSplineSamples(face, surface);
                            record["uv_samples"] = bs["uv_samples"];
                            record["sample_bbox"] = bs["sample_bbox"];
                            record["point"] = bs["point"];
                        }

                        var normals = new JArray();
                        var indices = new JArray();
                        var adjKinds = new JArray();
                        var adjOwners = new JArray();
                        object[] adjacentEdges = face.GetEdges() as object[];
                        if (adjacentEdges == null) throw new InvalidOperationException("Face adjacent edges missing.");
                        foreach (object adjacent in adjacentEdges)
                        {
                            object[] pair = ((IEdge)adjacent).GetTwoAdjacentFaces2() as object[];
                            if (pair == null || pair.Length != 2)
                                throw new InvalidOperationException("Edge-to-face adjacency missing.");
                            foreach (object other in pair)
                            {
                                if (other == null) throw new InvalidOperationException("Adjacent face is null.");
                                long identity = ReferenceIdentity(other);
                                if (identity == ReferenceIdentity(face)) continue;
                                IFace2 neighbor = (IFace2)other;
                                int nIdx = faceIndices[identity];
                                indices.Add(nIdx);
                                if (!includeCurved)
                                {
                                    normals.Add(ReferenceVector(neighbor.Normal as double[]));
                                }
                                else
                                {
                                    string nKind = faceKinds[nIdx];
                                    adjKinds.Add(nKind);
                                    adjOwners.Add(ReferenceOwner(neighbor));
                                    if (nKind == "plane")
                                        normals.Add(ReferenceVector(neighbor.Normal as double[]));
                                }
                            }
                        }
                        if (!includeCurved || fkind == "plane")
                            record["adjacent_normals"] = normals;
                        record["adjacent_indices"] = indices;
                        if (includeCurved)
                        {
                            record["adjacent_kinds"] = adjKinds;
                            record["adjacent_owners"] = adjOwners;
                        }
                    }
                }
                catch (Exception error)
                {
                    errors.Add(error.Message);
                    complete = false;
                }
                faceRecords.Add(record);
            }

            for (int i = 0; i < edges.Count; i++)
            {
                IEdge edge = edges[i];
                originalEdges.Add(BuildEdgeJson(edge, i));
                var errors = new JArray();
                var record = new JObject { ["i"] = i, ["errors"] = errors };
                try
                {
                    ICurve curve = edge.IGetCurve();
                    if (curve == null) throw new InvalidOperationException("Edge curve missing.");
                    string ekind = curve.IsLine() ? "line" : (includeCurved && curve.IsCircle() ? "circle" : "unsupported");
                    record["kind"] = ekind;
                    if (ekind == "line" || ekind == "circle")
                    {
                        double[] parameters = edge.GetCurveParams2() as double[];
                        if (parameters == null || parameters.Length < 8)
                            throw new InvalidOperationException("Edge curve parameters missing.");
                        double length = curve.GetLength3(parameters[6], parameters[7]);
                        if (length <= 0) throw new InvalidOperationException("Edge length is non-positive.");
                        record["length"] = length;

                        if (ekind == "line")
                        {
                            double[] start = { parameters[0], parameters[1], parameters[2] };
                            double[] end = { parameters[3], parameters[4], parameters[5] };
                            var direction = new double[3];
                            var point = new double[3];
                            for (int axis = 0; axis < 3; axis++)
                            {
                                direction[axis] = (end[axis] - start[axis]) / length;
                                point[axis] = (start[axis] + end[axis]) / 2;
                            }
                            record["start"] = ReferenceVector(start);
                            record["end"] = ReferenceVector(end);
                            record["direction"] = ReferenceVector(direction);
                            record["point"] = ReferenceVector(point);
                        }
                        else // circle (seam-angle invariant)
                        {
                            double[] cp = curve.CircleParams as double[];
                            if (cp == null || cp.Length < 7 || cp[6] <= 0)
                                throw new InvalidOperationException("CircleParams missing or invalid.");
                            record["center"] = ReferenceVector(new[] { cp[0], cp[1], cp[2] });
                            record["axis"] = ReferenceVector(NormalizeVector(new[] { cp[3], cp[4], cp[5] }));
                            record["radius"] = cp[6];
                            record["point"] = ReferenceVector(new[] { cp[0], cp[1], cp[2] });
                        }

                        var normals = new JArray();
                        var indices = new JArray();
                        var adjKinds = new JArray();
                        var owners = new JArray();
                        var names = new List<string>();
                        var types = new List<string>();
                        object[] pair = edge.GetTwoAdjacentFaces2() as object[];
                        if (pair == null || pair.Length != 2)
                            throw new InvalidOperationException("Edge adjacent face pair missing.");
                        foreach (object adjacent in pair)
                        {
                            IFace2 face = adjacent as IFace2;
                            if (face == null) throw new InvalidOperationException("Edge adjacent face is null.");
                            int fIdx = faceIndices[ReferenceIdentity(face)];
                            indices.Add(fIdx);
                            if (!includeCurved)
                            {
                                normals.Add(ReferenceVector(face.Normal as double[]));
                            }
                            else
                            {
                                string fk = faceKinds[fIdx];
                                adjKinds.Add(fk);
                                if (fk == "plane")
                                    normals.Add(ReferenceVector(face.Normal as double[]));
                            }
                            JObject owner = ReferenceOwner(face);
                            owners.Add(owner);
                            names.Add(owner.Value<string>("name"));
                            types.Add(owner.Value<string>("type"));
                        }
                        names.Sort(StringComparer.Ordinal);
                        types.Sort(StringComparer.Ordinal);
                        record["owner"] = new JObject
                        {
                            ["name"] = string.Join("|", names),
                            ["type"] = string.Join("|", types)
                        };
                        record["adjacent_owners"] = owners;
                        if (!includeCurved || ekind == "line")
                            record["adjacent_normals"] = normals;
                        record["adjacent_indices"] = indices;
                        if (includeCurved)
                            record["adjacent_kinds"] = adjKinds;
                    }
                }
                catch (Exception error)
                {
                    errors.Add(error.Message);
                    complete = false;
                }
                edgeRecords.Add(record);
            }

            string path = document.GetPathName() ?? "";
            string configuration = document.ConfigurationManager?.ActiveConfiguration?.Name;
            if (string.IsNullOrEmpty(configuration))
                throw new InvalidOperationException("Active configuration not extracted.");

            string documentId = ReferenceDocuments.GetDocumentId(document, _solidWorks.GetProcessID(), _solidWorks.IsSame);
            var topology = new JObject { ["faces"] = faceRecords, ["edges"] = edgeRecords };
            string snapshotPayload = topology.ToString(Formatting.None);
            string sourceSha = !string.IsNullOrEmpty(path) && File.Exists(path)
                ? ReferenceFileHash(path)
                : null;

            var binding = new JObject
            {
                ["server_instance"] = ToolController.ServerInstanceId,
                ["state_version"] = _guard.GetCurrentStateVersion(),
                ["document_id"] = documentId,
                ["path"] = path,
                ["title"] = document.GetTitle(),
                ["configuration"] = configuration,
                ["solidworks_version"] = _solidWorks.RevisionNumber(),
                ["update_stamp"] = stamp,
                ["units"] = "m",
                ["coordinate_system"] = "model",
                ["snapshot_sha256"] = ReferenceHash(Encoding.UTF8.GetBytes(snapshotPayload)),
                ["source_sha256"] = sourceSha
            };
            if (includeCurved)
                binding["evidence_schema"] = "r9-evidence/1";

            if (document.GetUpdateStamp() != stamp)
                complete = false;

            return new JObject
            {
                ["schema_version"] = includeCurved ? "r9-evidence/1" : "r8-evidence/1",
                ["binding"] = binding,
                ["complete"] = complete,
                ["face_count"] = faces.Count,
                ["edge_count"] = edges.Count,
                ["faces"] = faceRecords,
                ["edges"] = edgeRecords,
                ["snapshot_payload"] = snapshotPayload,
                ["raw_faces"] = originalFaces,
                ["raw_edges"] = originalEdges,
                ["field_status"] = complete ? "extracted" : "failed",
                ["provenance_scope"] = "current_face_owner; edge_adjacent_owner_pair"
            };
        }

        private string CheckReferenceGuard(JObject parameters, IModelDoc2 document)
        {
            if (parameters == null) return null;
            JToken rawGuard = parameters["reference_guard"];
            if (rawGuard == null || rawGuard.Type == JTokenType.Null)
                return null;

            JObject expected = rawGuard as JObject;
            if (expected == null && rawGuard.Type == JTokenType.String)
            {
                string rawText = rawGuard.Value<string>();
                if (string.IsNullOrWhiteSpace(rawText))
                    return null;
                try { expected = JObject.Parse(rawText); }
                catch (Exception ex) { return "Malformed reference_guard JSON: " + ex.Message; }
            }
            if (expected == null)
                return "reference_guard must be a JSON object.";

            // Active sketch exit could trigger a rebuild; refuse guarded write before any mutation.
            if (document == null || document.SketchManager.ActiveSketch != null)
                return "Active sketch is open or document is missing; refusing guarded write. Call exit_sketch and recapture reference evidence first.";

            try
            {
                bool guardCurved = string.Equals(expected.Value<string>("evidence_schema"), "r9-evidence/1", StringComparison.Ordinal);
                JObject evidence = ReadReferenceEvidence(document, guardCurved);
                if (evidence.Value<bool>("complete") != true || !JToken.DeepEquals(expected, evidence["binding"]))
                    return "Document, configuration, server_instance, state_version, update_stamp, or topology snapshot drifted; refusing guarded write.";
                return null;
            }
            catch (Exception error)
            {
                return "Pre-write reference guard check failed: " + error.Message;
            }
        }
    }
}
