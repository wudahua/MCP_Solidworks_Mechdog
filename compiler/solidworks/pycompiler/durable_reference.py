"""Stage 2 + Stage S4 durable reference resolution (adapted from solidworks-ai-reverse-engineering R8-01, AGPL-3.0).

Supports two schema generations (100% backwards-compatible):
- `r8-evidence/1` / `r8-request/1` (`POLICY_VERSION = "r8-planar-linear/1"`):
    Planar faces & linear edges with hard-constraint matching (owner, direction/normal,
    spatial point ranges, area/length range, and adjacent normal multiset).
- `r9-evidence/1` / `r9-request/1` (`POLICY_VERSION_R9 = "r9-curved-surface/1"`, Stage S4):
    Extends hard-constraint identity to `cylinder` faces, `bspline` (freeform/NURBS) faces,
    and seam-angle-invariant `circle` edges (alongside `plane` faces and `line` edges).

Distance and array order NEVER break ambiguity:
- RESOLVED: unique candidate satisfies all hard constraints.
- AMBIGUOUS: 2+ candidates satisfy all hard constraints (refuse dependent write).
- UNRESOLVED: 0 candidates or incomplete/drifted/corrupted evidence (refuse dependent write).
"""
import copy
import hashlib
import json
import math
import re

POLICY_VERSION = "r8-planar-linear/1"
POLICY_VERSION_R9 = "r9-curved-surface/1"
TOLERANCE = 1e-6

_R9_FACE_KINDS = frozenset(("plane", "cylinder", "bspline"))
_R9_EDGE_KINDS = frozenset(("line", "circle"))


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _index(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _vector(value):
    return isinstance(value, list) and len(value) == 3 and all(_number(x) for x in value)


def _direction(value):
    return _vector(value) and abs(sum(x * x for x in value) - 1) <= TOLERANCE


def _owner(value):
    return isinstance(value, dict) and all(isinstance(value.get(k), str) and value[k] for k in ("name", "type"))


def _range(value):
    return isinstance(value, list) and len(value) == 2 and all(_number(x) for x in value) and value[0] <= value[1]


def _bbox6(value):
    return (
        isinstance(value, list)
        and len(value) == 6
        and all(_number(x) for x in value)
        and value[0] <= value[3] + 1e-12
        and value[1] <= value[4] + 1e-12
        and value[2] <= value[5] + 1e-12
    )


def _bbox_center_and_extents(bbox):
    center = [(bbox[0] + bbox[3]) / 2.0, (bbox[1] + bbox[4]) / 2.0, (bbox[2] + bbox[5]) / 2.0]
    extents = [bbox[3] - bbox[0], bbox[4] - bbox[1], bbox[5] - bbox[2]]
    return center, extents


def _point_to_line_dist(pt, line_origin, line_dir):
    dx = pt[0] - line_origin[0]
    dy = pt[1] - line_origin[1]
    dz = pt[2] - line_origin[2]
    proj = dx * line_dir[0] + dy * line_dir[1] + dz * line_dir[2]
    px = dx - proj * line_dir[0]
    py = dy - proj * line_dir[1]
    pz = dz - proj * line_dir[2]
    return math.sqrt(px * px + py * py + pz * pz)


def _normals_equal(left, right):
    if len(left) != len(right):
        return False
    remaining = copy.deepcopy(right)
    for normal in sorted(left):
        found = None
        for index, other in enumerate(remaining):
            if all(abs(normal[i] - other[i]) <= TOLERANCE for i in range(3)):
                found = index
                break
        if found is None:
            return False
        remaining.pop(found)
    return True


def _sorted_owners(owners):
    return sorted((o["name"], o["type"]) for o in owners)


def _uv_samples_valid(samples):
    if not isinstance(samples, list) or not samples:
        return False
    for s in samples:
        if not isinstance(s, dict):
            return False
        if not _vector(s.get("point")) or not _direction(s.get("normal")):
            return False
    return True


def _bspline_samples_match(samples_a, samples_b, point_tol_m, normal_angle_tol_deg):
    """Bidirectional nearest-sample check: every sample in A must match a sample in B within
    point_tol_m AND unit-normal angle <= normal_angle_tol_deg, and vice versa."""
    cos_min = math.cos(math.radians(float(normal_angle_tol_deg)))

    def _one_way(src, dst):
        for s in src:
            sp = s["point"]
            sn = s["normal"]
            best_d2 = float("inf")
            best_n = None
            for t in dst:
                tp = t["point"]
                d2 = (sp[0] - tp[0]) ** 2 + (sp[1] - tp[1]) ** 2 + (sp[2] - tp[2]) ** 2
                if d2 < best_d2:
                    best_d2 = d2
                    best_n = t["normal"]
            if best_n is None or math.sqrt(best_d2) > point_tol_m + 1e-12:
                return False
            dot = sn[0] * best_n[0] + sn[1] * best_n[1] + sn[2] * best_n[2]
            if dot < cos_min - 1e-9:
                return False
        return True

    return _one_way(samples_a, samples_b) and _one_way(samples_b, samples_a)


def validate_evidence(current):
    """Reject entire evidence payload if coverage, provenance, adjacency, or snapshot integrity is incomplete."""
    _require(isinstance(current, dict), "evidence must be a JSON object")
    schema = current.get("schema_version")
    _require(schema in ("r8-evidence/1", "r9-evidence/1"), "invalid evidence schema_version")
    is_r9 = schema == "r9-evidence/1"

    _require(current.get("complete") is True, "evidence capture incomplete")
    _require(current.get("field_status") == "extracted", "evidence field_status missing or failed")
    _require(current.get("provenance_scope") == "current_face_owner; edge_adjacent_owner_pair", "provenance_scope missing or unknown")

    binding = current.get("binding")
    _require(isinstance(binding, dict), "missing binding block")
    for field in ("server_instance", "document_id", "configuration", "title", "solidworks_version", "path"):
        _require(isinstance(binding.get(field), str) and binding[field], "missing binding field: " + field)
    for field in ("state_version", "update_stamp"):
        _require(_index(binding.get(field)), "invalid binding integer field: " + field)
    for field in ("snapshot_sha256", "source_sha256"):
        _require(isinstance(binding.get(field), str) and re.fullmatch("[0-9a-f]{64}", binding[field]), "missing or invalid sha256: " + field)
    _require(binding.get("units") == "m" and binding.get("coordinate_system") == "model", "unknown units or coordinate_system")
    if is_r9:
        _require(binding.get("evidence_schema") == "r9-evidence/1", "r9 binding missing evidence_schema='r9-evidence/1'")

    payload = current.get("snapshot_payload")
    _require(isinstance(payload, str), "missing snapshot_payload")
    _require(hashlib.sha256(payload.encode("utf-8")).hexdigest() == binding["snapshot_sha256"], "snapshot_sha256 mismatch")
    snapshot = json.loads(payload)
    _require(
        isinstance(snapshot, dict)
        and snapshot.get("faces") == current.get("faces")
        and snapshot.get("edges") == current.get("edges"),
        "candidate payload does not match snapshot_payload",
    )

    if not is_r9:
        return _validate_r8_entities(current, binding)
    return _validate_r9_entities(current, binding)


def _validate_r8_entities(current, binding):
    for collection, expected_kind in (("faces", "plane"), ("edges", "line")):
        values = current.get(collection)
        _require(isinstance(values, list), "malformed candidate collection: " + collection)
        count = current.get(collection[:-1] + "_count")
        _require(_index(count) and count == len(values), "incomplete candidate coverage: " + collection)
        raw_values = current.get("raw_" + collection)
        _require(isinstance(raw_values, list) and len(raw_values) == count, "incomplete raw coverage: " + collection)
        raw_indices = set()
        raw_by_index = {}
        for raw in raw_values:
            _require(isinstance(raw, dict) and _index(raw.get("i")), "invalid raw index: " + collection)
            _require(raw["i"] < count and raw["i"] not in raw_indices, "duplicate or out-of-range raw index: " + collection)
            raw_indices.add(raw["i"])
            raw_by_index[raw["i"]] = raw

        seen = set()
        for entity in values:
            _require(isinstance(entity, dict) and _index(entity.get("i")), "invalid entity index")
            _require(entity["i"] not in seen, "duplicate entity index")
            _require(entity["i"] < count, "entity index exceeds complete enumeration")
            seen.add(entity["i"])
            _require(entity.get("errors") == [], "candidate read reported errors")
            _require(entity.get("kind") in (expected_kind, "unsupported"), "missing geometry kind")
            if entity["kind"] == "unsupported":
                continue

            raw = raw_by_index[entity["i"]]
            if collection == "faces":
                _require(raw.get("planar") is True, "raw face planar flag missing or false")
                _require(_number(raw.get("area")) and raw["area"] >= 0, "raw face area missing or invalid")
                _require(_vector(raw.get("normal")) and _vector(raw.get("point")), "raw face normal/point missing or invalid")
            else:
                _require(_vector(raw.get("start")) and _vector(raw.get("end")) and _vector(raw.get("mid")), "raw edge endpoints/mid missing or invalid")

            _require(_owner(entity.get("owner")), "missing owner feature")
            _require(_vector(entity.get("point")), "invalid representative point")
            direction = entity.get("normal" if collection == "faces" else "direction")
            _require(_direction(direction), "invalid direction/normal vector")
            measure = entity.get("area" if collection == "faces" else "length")
            _require(_number(measure) and measure > 0, "invalid area or length")

            normals = entity.get("adjacent_normals")
            indices = entity.get("adjacent_indices")
            _require(isinstance(normals, list) and normals and all(_direction(x) for x in normals), "missing adjacent_normals")
            _require(isinstance(indices, list) and len(indices) == len(normals) and all(_index(x) for x in indices), "missing adjacent_indices")

            if collection == "edges":
                _require(_vector(entity.get("start")) and _vector(entity.get("end")), "missing linear edge endpoints")
                owners = entity.get("adjacent_owners")
                _require(len(indices) == 2 and len(set(indices)) == 2, "linear edge must reference two distinct adjacent faces")
                _require(isinstance(owners, list) and len(owners) == 2, "missing edge adjacent_owners pair")
                for owner in owners:
                    _require(_owner(owner), "invalid edge adjacent owner")
                signature = {
                    "name": "|".join(sorted(owner["name"] for owner in owners)),
                    "type": "|".join(sorted(owner["type"] for owner in owners)),
                }
                _require(entity["owner"] == signature, "edge owner signature contradicts adjacent_owners pair")

    faces = {face["i"]: face for face in current["faces"]}
    for collection in ("faces", "edges"):
        for entity in current[collection]:
            if entity["kind"] == "unsupported":
                continue
            for position, (index, normal) in enumerate(zip(entity["adjacent_indices"], entity["adjacent_normals"])):
                neighbor = faces.get(index)
                _require(neighbor is not None and neighbor["kind"] == "plane", "dangling or non-planar adjacent face index")
                _require(collection != "faces" or index != entity["i"], "illegal self-adjacency")
                _require(all(abs(normal[i] - neighbor["normal"][i]) <= TOLERANCE for i in range(3)), "adjacent normal contradicts referenced face")
                if collection == "edges":
                    _require(entity["adjacent_owners"][position] == neighbor["owner"], "edge adjacent_owners contradicts referenced face owner")
    return binding


def _validate_r9_entities(current, binding):
    for collection, allowed in (("faces", _R9_FACE_KINDS), ("edges", _R9_EDGE_KINDS)):
        values = current.get(collection)
        _require(isinstance(values, list), "malformed candidate collection: " + collection)
        count = current.get(collection[:-1] + "_count")
        _require(_index(count) and count == len(values), "incomplete candidate coverage: " + collection)
        raw_values = current.get("raw_" + collection)
        _require(isinstance(raw_values, list) and len(raw_values) == count, "incomplete raw coverage: " + collection)

        seen = set()
        for entity in values:
            _require(isinstance(entity, dict) and _index(entity.get("i")), "invalid entity index")
            _require(entity["i"] not in seen, "duplicate entity index")
            _require(entity["i"] < count, "entity index exceeds complete enumeration")
            seen.add(entity["i"])
            _require(entity.get("errors") == [], "candidate read reported errors")
            ekind = entity.get("kind")
            _require(ekind in allowed or ekind == "unsupported", f"unsupported r9 {collection} kind: {ekind!r}")
            if ekind == "unsupported":
                continue

            _require(_owner(entity.get("owner")), "missing owner feature")
            _require(_vector(entity.get("point")), "invalid representative point")
            indices = entity.get("adjacent_indices")
            adj_kinds = entity.get("adjacent_kinds")
            adj_owners = entity.get("adjacent_owners")
            _require(isinstance(indices, list) and all(_index(x) for x in indices), "missing adjacent_indices")
            _require(isinstance(adj_kinds, list) and len(adj_kinds) == len(indices), "missing adjacent_kinds")
            _require(isinstance(adj_owners, list) and len(adj_owners) == len(indices) and all(_owner(o) for o in adj_owners), "missing adjacent_owners")

            if collection == "faces":
                _require(_number(entity.get("area")) and entity["area"] > 0, "invalid face area")
                _require(_index(entity.get("loop_count")) and entity["loop_count"] >= 1, "invalid face loop_count")
                if ekind == "plane":
                    _require(_direction(entity.get("normal")), "invalid planar normal")
                elif ekind == "cylinder":
                    _require(_vector(entity.get("axis_origin")), "invalid cylinder axis_origin")
                    _require(_direction(entity.get("axis_direction")), "invalid cylinder axis_direction")
                    _require(_number(entity.get("radius")) and entity["radius"] > 0, "invalid cylinder radius")
                elif ekind == "bspline":
                    _require(_uv_samples_valid(entity.get("uv_samples")), "invalid bspline uv_samples")
                    _require(_bbox6(entity.get("sample_bbox")), "invalid bspline sample_bbox")
            else:
                _require(_number(entity.get("length")) and entity["length"] > 0, "invalid edge length")
                _require(len(indices) == 2 and len(set(indices)) == 2, "edge must reference two distinct adjacent faces")
                signature = {
                    "name": "|".join(sorted(owner["name"] for owner in adj_owners)),
                    "type": "|".join(sorted(owner["type"] for owner in adj_owners)),
                }
                _require(entity["owner"] == signature, "edge owner signature contradicts adjacent_owners pair")
                if ekind == "line":
                    _require(_vector(entity.get("start")) and _vector(entity.get("end")), "missing linear edge endpoints")
                    _require(_direction(entity.get("direction")), "invalid linear edge direction")
                elif ekind == "circle":
                    _require(_vector(entity.get("center")), "invalid circular edge center")
                    _require(_direction(entity.get("axis")), "invalid circular edge axis")
                    _require(_number(entity.get("radius")) and entity["radius"] > 0, "invalid circular edge radius")

    faces = {face["i"]: face for face in current["faces"]}
    for collection in ("faces", "edges"):
        for entity in current[collection]:
            if entity["kind"] == "unsupported":
                continue
            for pos, index in enumerate(entity["adjacent_indices"]):
                neighbor = faces.get(index)
                _require(neighbor is not None, "dangling adjacent face index")
                _require(collection != "faces" or index != entity["i"], "illegal self-adjacency")
                _require(entity["adjacent_kinds"][pos] == neighbor["kind"], "adjacent_kinds contradicts referenced face")
                if neighbor["kind"] != "unsupported":
                    _require(entity["adjacent_owners"][pos] == neighbor["owner"], "adjacent_owners contradicts referenced face owner")
    return binding


def _validate_constraints(constraints):
    _require(isinstance(constraints, dict), "missing constraints")
    _require(_owner(constraints.get("owner")), "missing constraint owner")
    _require(_direction(constraints.get("direction")), "invalid constraint direction")
    ranges = constraints.get("point_ranges")
    _require(isinstance(ranges, list) and len(ranges) == 3 and all(_range(x) for x in ranges), "invalid point_ranges")
    _require(_range(constraints.get("measure_range")) and constraints["measure_range"][0] > 0, "invalid measure_range")
    normals = constraints.get("adjacent_normals")
    _require(isinstance(normals, list) and normals and all(_direction(x) for x in normals), "invalid adjacent_normals")


def _validate_constraints_r9(constraints, entity_kind):
    _require(isinstance(constraints, dict), "missing r9 constraints")
    gkind = constraints.get("geometry_kind")
    allowed = _R9_FACE_KINDS if entity_kind == "face" else _R9_EDGE_KINDS
    _require(gkind in allowed, f"unsupported r9 geometry_kind {gkind!r} for {entity_kind}")
    _require(_owner(constraints.get("owner")), "missing constraint owner")
    _require(_range(constraints.get("measure_range")) and constraints["measure_range"][0] > 0, "invalid measure_range")
    ak = constraints.get("adjacent_kinds")
    ao = constraints.get("adjacent_owners")
    _require(isinstance(ak, list) and all(isinstance(x, str) for x in ak), "invalid adjacent_kinds")
    _require(isinstance(ao, list) and len(ao) == len(ak) and all(_owner(o) for o in ao), "invalid adjacent_owners")

    if gkind in ("plane", "line"):
        _require(_direction(constraints.get("direction")), "invalid constraint direction")
        ranges = constraints.get("point_ranges")
        _require(isinstance(ranges, list) and len(ranges) == 3 and all(_range(x) for x in ranges), "invalid point_ranges")
    elif gkind == "cylinder":
        _require(_direction(constraints.get("axis_direction")), "invalid cylinder axis_direction")
        _require(_vector(constraints.get("axis_origin")), "invalid cylinder axis_origin")
        _require(_number(constraints.get("axis_point_tol_m")) and constraints["axis_point_tol_m"] >= 0, "invalid axis_point_tol_m")
        _require(_range(constraints.get("radius_range")) and constraints["radius_range"][0] > 0, "invalid radius_range")
        ranges = constraints.get("point_ranges")
        _require(isinstance(ranges, list) and len(ranges) == 3 and all(_range(x) for x in ranges), "invalid point_ranges")
    elif gkind == "circle":
        _require(_direction(constraints.get("axis")), "invalid circle axis")
        ranges = constraints.get("center_ranges")
        _require(isinstance(ranges, list) and len(ranges) == 3 and all(_range(x) for x in ranges), "invalid center_ranges")
        _require(_range(constraints.get("radius_range")) and constraints["radius_range"][0] > 0, "invalid radius_range")
    elif gkind == "bspline":
        _require(_index(constraints.get("loop_count")) and constraints["loop_count"] >= 1, "invalid loop_count")
        cr = constraints.get("sample_bbox_center_ranges")
        er = constraints.get("sample_bbox_extent_ranges")
        _require(isinstance(cr, list) and len(cr) == 3 and all(_range(x) for x in cr), "invalid sample_bbox_center_ranges")
        _require(isinstance(er, list) and len(er) == 3 and all(_range(x) for x in er), "invalid sample_bbox_extent_ranges")
        _require(_uv_samples_valid(constraints.get("uv_samples")), "invalid bspline constraint uv_samples")
        _require(_number(constraints.get("surface_point_tol_m")) and constraints["surface_point_tol_m"] >= 0, "invalid surface_point_tol_m")
        _require(_number(constraints.get("normal_angle_tol_deg")) and 0 <= constraints["normal_angle_tol_deg"] <= 90, "invalid normal_angle_tol_deg")


def _match_reasons(entity, kind, constraints):
    reasons = []
    if entity["kind"] != ("plane" if kind == "face" else "line"):
        return ["unsupported geometry kind"]
    if entity["owner"] != constraints["owner"]:
        reasons.append("owner mismatch")
    direction = entity["normal" if kind == "face" else "direction"]
    dot = sum(direction[i] * constraints["direction"][i] for i in range(3))
    if abs((abs(dot) if kind == "edge" else dot) - 1) > TOLERANCE:
        reasons.append("direction mismatch")
    ranges = constraints["point_ranges"]
    if any(entity["point"][i] < ranges[i][0] - TOLERANCE or entity["point"][i] > ranges[i][1] + TOLERANCE for i in range(3)):
        reasons.append("spatial range mismatch")
    measure = entity["area" if kind == "face" else "length"]
    if measure < constraints["measure_range"][0] - 1e-12 or measure > constraints["measure_range"][1] + 1e-12:
        reasons.append("measure range mismatch")
    if not _normals_equal(entity["adjacent_normals"], constraints["adjacent_normals"]):
        reasons.append("adjacency mismatch")
    return reasons


def _match_reasons_r9(entity, kind, constraints):
    gkind = constraints["geometry_kind"]
    if entity["kind"] != gkind:
        return [f"geometry kind mismatch (expected {gkind}, got {entity['kind']})"]
    reasons = []
    if entity["owner"] != constraints["owner"]:
        reasons.append("owner mismatch")
    measure = entity["area" if kind == "face" else "length"]
    if measure < constraints["measure_range"][0] - 1e-12 or measure > constraints["measure_range"][1] + 1e-12:
        reasons.append("measure range mismatch")
    if sorted(entity["adjacent_kinds"]) != sorted(constraints["adjacent_kinds"]):
        reasons.append("adjacent_kinds mismatch")
    if _sorted_owners(entity["adjacent_owners"]) != _sorted_owners(constraints["adjacent_owners"]):
        reasons.append("adjacent_owners mismatch")

    if gkind in ("plane", "line"):
        direction = entity["normal" if kind == "face" else "direction"]
        dot = sum(direction[i] * constraints["direction"][i] for i in range(3))
        if abs((abs(dot) if kind == "edge" else dot) - 1) > TOLERANCE:
            reasons.append("direction mismatch")
        ranges = constraints["point_ranges"]
        if any(entity["point"][i] < ranges[i][0] - TOLERANCE or entity["point"][i] > ranges[i][1] + TOLERANCE for i in range(3)):
            reasons.append("spatial range mismatch")
    elif gkind == "cylinder":
        dot = sum(entity["axis_direction"][i] * constraints["axis_direction"][i] for i in range(3))
        if abs(abs(dot) - 1.0) > TOLERANCE:
            reasons.append("cylinder axis_direction mismatch")
        rlo, rhi = constraints["radius_range"]
        if entity["radius"] < rlo - 1e-12 or entity["radius"] > rhi + 1e-12:
            reasons.append("cylinder radius mismatch")
        ax_dist = _point_to_line_dist(entity["axis_origin"], constraints["axis_origin"], constraints["axis_direction"])
        if ax_dist > constraints["axis_point_tol_m"] + TOLERANCE:
            reasons.append("cylinder axis_origin distance mismatch")
        ranges = constraints["point_ranges"]
        if any(entity["point"][i] < ranges[i][0] - TOLERANCE or entity["point"][i] > ranges[i][1] + TOLERANCE for i in range(3)):
            reasons.append("spatial range mismatch")
    elif gkind == "circle":
        dot = sum(entity["axis"][i] * constraints["axis"][i] for i in range(3))
        if abs(abs(dot) - 1.0) > TOLERANCE:
            reasons.append("circle axis mismatch")
        rlo, rhi = constraints["radius_range"]
        if entity["radius"] < rlo - 1e-12 or entity["radius"] > rhi + 1e-12:
            reasons.append("circle radius mismatch")
        ranges = constraints["center_ranges"]
        if any(entity["center"][i] < ranges[i][0] - TOLERANCE or entity["center"][i] > ranges[i][1] + TOLERANCE for i in range(3)):
            reasons.append("circle center range mismatch")
    elif gkind == "bspline":
        if entity["loop_count"] != constraints["loop_count"]:
            reasons.append("bspline loop_count mismatch")
        center, extents = _bbox_center_and_extents(entity["sample_bbox"])
        cr = constraints["sample_bbox_center_ranges"]
        er = constraints["sample_bbox_extent_ranges"]
        if any(center[i] < cr[i][0] - TOLERANCE or center[i] > cr[i][1] + TOLERANCE for i in range(3)):
            reasons.append("bspline sample_bbox center mismatch")
        if any(extents[i] < er[i][0] - TOLERANCE or extents[i] > er[i][1] + TOLERANCE for i in range(3)):
            reasons.append("bspline sample_bbox extent mismatch")
        if not _bspline_samples_match(
            entity["uv_samples"],
            constraints["uv_samples"],
            constraints["surface_point_tol_m"],
            constraints["normal_angle_tol_deg"],
        ):
            reasons.append("bspline uv_samples point/normal mismatch")
    return reasons


def build_reference_request(
    source_evidence,
    entity_kind,
    source_index,
    *,
    role="sketch_plane",
    point_padding_m=0.001,
    measure_rel_padding=0.05,
    radius_rel_padding=0.02,
    surface_point_tol_m=0.001,
    normal_angle_tol_deg=5.0,
):
    """Build a valid `r8-request/1` or `r9-request/1` payload directly from `capture_reference_evidence` output."""
    validate_evidence(source_evidence)
    _require(entity_kind in ("face", "edge"), "unsupported entity_kind (expected 'face' or 'edge')")
    _require(_index(source_index), "invalid source_index (expected non-negative int)")
    _require(isinstance(role, str) and role.strip(), "missing semantic role")
    _require(_number(point_padding_m) and point_padding_m >= 0, "point_padding_m must be >= 0")
    _require(_number(measure_rel_padding) and 0 <= measure_rel_padding < 1, "measure_rel_padding must be in [0, 1)")
    _require(_number(radius_rel_padding) and 0 <= radius_rel_padding < 1, "radius_rel_padding must be in [0, 1)")
    _require(_number(surface_point_tol_m) and surface_point_tol_m >= 0, "surface_point_tol_m must be >= 0")
    _require(_number(normal_angle_tol_deg) and 0 <= normal_angle_tol_deg <= 90, "normal_angle_tol_deg must be in [0, 90]")

    is_r9 = source_evidence["schema_version"] == "r9-evidence/1"
    entities = source_evidence[entity_kind + "s"]
    entity = next((x for x in entities if x["i"] == source_index), None)

    if not is_r9:
        expected_geom = "plane" if entity_kind == "face" else "line"
        _require(
            entity is not None and entity["kind"] == expected_geom,
            f"source {entity_kind} index {source_index} not found or not {expected_geom}",
        )
        direction = copy.deepcopy(entity["normal" if entity_kind == "face" else "direction"])
        point = entity["point"]
        measure = float(entity["area" if entity_kind == "face" else "length"])
        adj_normals = copy.deepcopy(entity["adjacent_normals"])
        owner = copy.deepcopy(entity["owner"])

        src_pt_pad = 1e-6
        src_m_lo = max(1e-12, measure * (1.0 - 1e-6))
        src_m_hi = measure * (1.0 + 1e-6)
        tgt_m_lo = max(1e-12, measure * (1.0 - float(measure_rel_padding)))
        tgt_m_hi = measure * (1.0 + float(measure_rel_padding))

        source_constraints = {
            "owner": copy.deepcopy(owner),
            "direction": copy.deepcopy(direction),
            "point_ranges": [[p - src_pt_pad, p + src_pt_pad] for p in point],
            "measure_range": [src_m_lo, src_m_hi],
            "adjacent_normals": copy.deepcopy(adj_normals),
        }
        target_constraints = {
            "owner": owner,
            "direction": direction,
            "point_ranges": [[p - float(point_padding_m), p + float(point_padding_m)] for p in point],
            "measure_range": [tgt_m_lo, tgt_m_hi],
            "adjacent_normals": adj_normals,
        }
        return {
            "schema_version": "r8-request/1",
            "entity_kind": entity_kind,
            "role": role.strip(),
            "source": copy.deepcopy(source_evidence),
            "source_index": source_index,
            "source_constraints": source_constraints,
            "constraints": target_constraints,
        }

    allowed = _R9_FACE_KINDS if entity_kind == "face" else _R9_EDGE_KINDS
    _require(
        entity is not None and entity["kind"] in allowed,
        f"source {entity_kind} index {source_index} not found or unsupported ({entity['kind'] if entity else None})",
    )
    gkind = entity["kind"]
    measure = float(entity["area" if entity_kind == "face" else "length"])
    owner = copy.deepcopy(entity["owner"])
    adj_kinds = copy.deepcopy(entity["adjacent_kinds"])
    adj_owners = copy.deepcopy(entity["adjacent_owners"])

    def _make_r9_block(pt_pad, m_rel, r_rel, s_pt_tol, s_ang_tol):
        block = {
            "geometry_kind": gkind,
            "owner": copy.deepcopy(owner),
            "measure_range": [max(1e-12, measure * (1.0 - m_rel)), measure * (1.0 + m_rel)],
            "adjacent_kinds": copy.deepcopy(adj_kinds),
            "adjacent_owners": copy.deepcopy(adj_owners),
        }
        if gkind in ("plane", "line"):
            block["direction"] = copy.deepcopy(entity["normal" if entity_kind == "face" else "direction"])
            block["point_ranges"] = [[p - pt_pad, p + pt_pad] for p in entity["point"]]
        elif gkind == "cylinder":
            r = float(entity["radius"])
            block["axis_origin"] = copy.deepcopy(entity["axis_origin"])
            block["axis_direction"] = copy.deepcopy(entity["axis_direction"])
            block["axis_point_tol_m"] = float(pt_pad)
            block["radius_range"] = [max(1e-12, r * (1.0 - r_rel)), r * (1.0 + r_rel)]
            block["point_ranges"] = [[p - pt_pad, p + pt_pad] for p in entity["point"]]
        elif gkind == "circle":
            r = float(entity["radius"])
            block["axis"] = copy.deepcopy(entity["axis"])
            block["center_ranges"] = [[p - pt_pad, p + pt_pad] for p in entity["center"]]
            block["radius_range"] = [max(1e-12, r * (1.0 - r_rel)), r * (1.0 + r_rel)]
        elif gkind == "bspline":
            center, extents = _bbox_center_and_extents(entity["sample_bbox"])
            block["loop_count"] = int(entity["loop_count"])
            block["sample_bbox_center_ranges"] = [[c - pt_pad, c + pt_pad] for c in center]
            block["sample_bbox_extent_ranges"] = [[max(0.0, e - 2.0 * pt_pad), e + 2.0 * pt_pad] for e in extents]
            block["uv_samples"] = copy.deepcopy(entity["uv_samples"])
            block["surface_point_tol_m"] = float(s_pt_tol)
            block["normal_angle_tol_deg"] = float(s_ang_tol)
        return block

    source_constraints = _make_r9_block(1e-6, 1e-6, 1e-6, 1e-6, 0.1)
    target_constraints = _make_r9_block(
        float(point_padding_m),
        float(measure_rel_padding),
        float(radius_rel_padding),
        float(surface_point_tol_m),
        float(normal_angle_tol_deg),
    )
    return {
        "schema_version": "r9-request/1",
        "entity_kind": entity_kind,
        "role": role.strip(),
        "source": copy.deepcopy(source_evidence),
        "source_index": source_index,
        "source_constraints": source_constraints,
        "constraints": target_constraints,
    }


def resolve_reference(request, current):
    """Resolve a target face/edge strictly by audited hard constraints (never nearest-point or array order)."""
    req_schema = request.get("schema_version") if isinstance(request, dict) else None
    is_r9 = req_schema == "r9-request/1"
    result = {
        "status": "UNRESOLVED",
        "selected": None,
        "candidates": [],
        "score": None,
        "evidence": {
            "source": copy.deepcopy(request.get("source")) if isinstance(request, dict) else None,
            "current": copy.deepcopy(current),
        },
        "reason": [],
        "policy_version": POLICY_VERSION_R9 if is_r9 else POLICY_VERSION,
    }
    try:
        validate_evidence(current)
        _require(isinstance(request, dict) and req_schema in ("r8-request/1", "r9-request/1"), "invalid request schema_version")
        kind = request.get("entity_kind")
        _require(kind in ("face", "edge"), "unsupported entity_kind")
        _require(isinstance(request.get("role"), str) and request["role"].strip(), "missing semantic role")
        validate_evidence(request.get("source"))
        _require(_index(request.get("source_index")), "invalid source_index")
        source_entities = request["source"][kind + "s"]
        source_entity = next((x for x in source_entities if x["i"] == request["source_index"]), None)

        if not is_r9:
            _require(current["schema_version"] == "r8-evidence/1" and request["source"]["schema_version"] == "r8-evidence/1",
                     "r8-request/1 requires r8-evidence/1 source and current evidence")
            _require(source_entity is not None and source_entity["kind"] == ("plane" if kind == "face" else "line"), "source reference missing or unsupported")
            constraints = request.get("constraints")
            _validate_constraints(constraints)
            source_constraints = request.get("source_constraints")
            _validate_constraints(source_constraints)
            _require(not _match_reasons(source_entity, kind, source_constraints), "source reference contradicts source_constraints")
            _require(
                source_constraints["direction"] == constraints["direction"]
                and _normals_equal(source_constraints["adjacent_normals"], constraints["adjacent_normals"]),
                "direction or adjacency changed between source_constraints and target constraints",
            )
            matcher = _match_reasons
        else:
            _require(current["schema_version"] == "r9-evidence/1" and request["source"]["schema_version"] == "r9-evidence/1",
                     "r9-request/1 requires r9-evidence/1 source and current evidence")
            constraints = request.get("constraints")
            _validate_constraints_r9(constraints, kind)
            source_constraints = request.get("source_constraints")
            _validate_constraints_r9(source_constraints, kind)
            _require(source_entity is not None and source_entity["kind"] == source_constraints["geometry_kind"],
                     "source reference missing or geometry_kind mismatch")
            _require(not _match_reasons_r9(source_entity, kind, source_constraints), "source reference contradicts source_constraints")
            _require(
                source_constraints["geometry_kind"] == constraints["geometry_kind"]
                and sorted(source_constraints["adjacent_kinds"]) == sorted(constraints["adjacent_kinds"])
                and _sorted_owners(source_constraints["adjacent_owners"]) == _sorted_owners(constraints["adjacent_owners"]),
                "geometry_kind or adjacency changed between source_constraints and target constraints",
            )
            matcher = _match_reasons_r9

        matches = []
        for entity in sorted(current[kind + "s"], key=lambda x: x["i"]):
            reasons = matcher(entity, kind, constraints)
            score = None if reasons else 1.0
            result["candidates"].append({
                "index": entity["i"],
                "score": score,
                "reason": reasons,
                "score_components": None if reasons else {"geometry": 0.25, "spatial": 0.25, "provenance": 0.25, "adjacency": 0.25},
                "evidence": copy.deepcopy(entity),
            })
            if not reasons:
                matches.append(entity)

        if len(matches) == 1:
            result.update(status="RESOLVED", selected={"entity_kind": kind, "index": matches[0]["i"]}, score=1.0)
        elif matches:
            result.update(status="AMBIGUOUS", reason=["multiple candidates satisfy all hard constraints; refusing nearest-point or index fallback"])
        else:
            result["reason"] = ["no candidate satisfies all hard constraints"]
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        result["reason"] = [str(error)]
        if not result["candidates"] and isinstance(current, dict) and isinstance(request, dict):
            entities = current.get(str(request.get("entity_kind")) + "s")
            if isinstance(entities, list):
                for entity in entities:
                    result["candidates"].append({
                        "index": entity.get("i") if isinstance(entity, dict) else None,
                        "score": None,
                        "reason": ["evidence rejected: " + str(error)],
                        "evidence": copy.deepcopy(entity),
                    })
    return result


def execute_reference(port, request, current, tool, params):
    """Refuse dependent write unless RESOLVED; on RESOLVED attach full reference_guard binding for STA check."""
    result = {"resolution": resolve_reference(request, current), "execution": None}
    resolution = result["resolution"]
    if resolution["status"] != "RESOLVED":
        return result
    kind = resolution["selected"]["entity_kind"]
    if (kind, tool) not in (("face", "create_sketch"), ("edge", "add_edge_feature")) or not isinstance(params, dict):
        resolution.update(status="UNRESOLVED", selected=None, score=None, reason=["dependent tool does not match entity_kind"])
        return result
    guarded = copy.deepcopy(params)
    guarded["reference_guard"] = copy.deepcopy(current["binding"])
    index = resolution["selected"]["index"]
    if kind == "face":
        guarded.update(on_face=True, face_index=index)
    else:
        guarded["edge_indices"] = json.dumps([index])
    result["execution"] = port.execute(tool, guarded, current["binding"]["state_version"])
    return result
