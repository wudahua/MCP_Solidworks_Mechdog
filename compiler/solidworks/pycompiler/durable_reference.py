"""Stage 2 durable reference resolution (adapted from solidworks-ai-reverse-engineering R8-01, AGPL-3.0).

Explicit planar-face / linear-edge identity resolution with hard-constraint matching
(owner, direction/normal, spatial point ranges, area/length range, and adjacent normal
multiset). Distance and array order NEVER break ambiguity:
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
TOLERANCE = 1e-6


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


def validate_evidence(current):
    """Reject entire evidence payload if coverage, provenance, adjacency, or snapshot integrity is incomplete."""
    _require(isinstance(current, dict) and current.get("schema_version") == "r8-evidence/1", "invalid evidence schema_version")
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


def _validate_constraints(constraints):
    _require(isinstance(constraints, dict), "missing constraints")
    _require(_owner(constraints.get("owner")), "missing constraint owner")
    _require(_direction(constraints.get("direction")), "invalid constraint direction")
    ranges = constraints.get("point_ranges")
    _require(isinstance(ranges, list) and len(ranges) == 3 and all(_range(x) for x in ranges), "invalid point_ranges")
    _require(_range(constraints.get("measure_range")) and constraints["measure_range"][0] > 0, "invalid measure_range")
    normals = constraints.get("adjacent_normals")
    _require(isinstance(normals, list) and normals and all(_direction(x) for x in normals), "invalid adjacent_normals")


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


def build_reference_request(
    source_evidence,
    entity_kind,
    source_index,
    *,
    role="sketch_plane",
    point_padding_m=0.001,
    measure_rel_padding=0.05,
):
    """Build a valid `r8-request/1` payload directly from `capture_reference_evidence` output.

    Validates *source_evidence* first (fails clearly if the document was unsaved or incomplete),
    extracts the exact owner/direction/point/measure/adjacent_normals for *source_index*, and
    emits both tight `source_constraints` and padded target `constraints` ready for
    `resolve_reference(request, current)`.
    """
    validate_evidence(source_evidence)
    _require(entity_kind in ("face", "edge"), "unsupported entity_kind (expected 'face' or 'edge')")
    _require(_index(source_index), "invalid source_index (expected non-negative int)")
    _require(isinstance(role, str) and role.strip(), "missing semantic role")
    _require(_number(point_padding_m) and point_padding_m >= 0, "point_padding_m must be >= 0")
    _require(_number(measure_rel_padding) and 0 <= measure_rel_padding < 1, "measure_rel_padding must be in [0, 1)")

    entities = source_evidence[entity_kind + "s"]
    entity = next((x for x in entities if x["i"] == source_index), None)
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


def resolve_reference(request, current):
    """Resolve a target face/edge strictly by audited hard constraints (never nearest-point or array order)."""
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
        "policy_version": POLICY_VERSION,
    }
    try:
        validate_evidence(current)
        _require(isinstance(request, dict) and request.get("schema_version") == "r8-request/1", "invalid request schema_version")
        kind = request.get("entity_kind")
        _require(kind in ("face", "edge"), "unsupported entity_kind")
        _require(isinstance(request.get("role"), str) and request["role"].strip(), "missing semantic role")
        validate_evidence(request.get("source"))
        _require(_index(request.get("source_index")), "invalid source_index")
        source_entities = request["source"][kind + "s"]
        source_entity = next((x for x in source_entities if x["i"] == request["source_index"]), None)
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

        matches = []
        for entity in sorted(current[kind + "s"], key=lambda x: x["i"]):
            reasons = _match_reasons(entity, kind, constraints)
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
