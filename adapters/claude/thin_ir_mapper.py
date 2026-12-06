"""Deterministic, fail-closed Feature Graph mapping for thin extrude/revolve parts.

This is deliberately a narrow vertical slice, not a general feature-tree mapper. A part is
eligible only when its tree contains at least one normalized thin feature and every geometric
feature is a supported sketch -> extrude/revolve pair. Ordinary blind/through-all/mid-plane
extrudes are accepted as prerequisites for thin cuts. No partial graph is returned on failure.
"""
from __future__ import annotations

import copy
from typing import Optional


IR_SCHEMA_VERSION = "0.8.0-mechdog-draft"
RECIPE_VERSION = "0.28.0-mechdog"

# Non-geometric template/configuration records observed in the real feature-tree reader.
_IGNORED_TYPES = frozenset({
    "AnnotationViewFeat",
    "FtrFolder",
    "RefPlane",
    "OriginProfileFeature",
    "ConfigTableFolder",
    "NativeConfigurationTableFeature",
})
_DATUMS = {"Front Plane": "front", "Top Plane": "top", "Right Plane": "right"}
_THIN_FIELDS = ("thin", "thin_type", "thin_thickness", "thin_thickness2")


class ThinIrMappingError(ValueError):
    """An expected source-to-IR gap; never carry a partial graph past this error."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def has_thin_features(features: dict) -> bool:
    """Only thin-containing part recipes enter this deterministic mapping slice."""
    if not isinstance(features, dict):
        return False
    for feature in features.get("features") or []:
        if not isinstance(feature, dict):
            continue
        if any(isinstance(feature.get(kind), dict) and feature[kind].get("thin") is True
               for kind in ("extrude", "revolve")):
            return True
    return False


def build_thin_ir(features: dict, read_sketch, validate) -> Optional[dict]:
    """Return the artifact's complete ir block, or None for a part without thin features.

    read_sketch(name) must return the existing analyze_model(sketch) structured payload.
    validate(graph) is the real pycompiler validator supplied by the adapter. Expected mapping,
    read and validation failures produce graph=null plus a machine-readable failure reason.
    """
    if not has_thin_features(features):
        return None
    try:
        graph = map_thin_graph(features, read_sketch)
        errors = validate(graph)
        if errors:
            raise ThinIrMappingError(
                "RESOLVER_GAP", "generated graph failed IR validation: " + "; ".join(errors))
        return _ir_block(graph, "unverified", "rebuild_from_ir + compare_parts")
    except ThinIrMappingError as exc:
        return _failed_ir(exc.reason, str(exc))
    except (RuntimeError, TypeError, ValueError, KeyError, IndexError) as exc:
        return _failed_ir("RESOLVER_GAP", f"thin IR source read failed: {exc}")


def map_thin_graph(features: dict, read_sketch) -> dict:
    """Map a complete eligible tree or raise; callers must not catch-and-emit partial nodes."""
    source_features = features.get("features") if isinstance(features, dict) else None
    if not isinstance(source_features, list):
        raise ThinIrMappingError("RESOLVER_GAP", "recipe.features.features must be an array")

    nodes = []
    pending_sketch = None
    for feature in source_features:
        if not isinstance(feature, dict):
            raise ThinIrMappingError("RESOLVER_GAP", "feature entry is not an object")
        feature_name = feature.get("name") or "<unnamed>"
        feature_type = feature.get("type") or "<missing>"
        if feature_type in _IGNORED_TYPES:
            continue
        if feature.get("suppressed") is True:
            raise ThinIrMappingError(
                "VOCABULARY_GAP",
                f"{feature_name} ({feature_type}): suppressed features are outside automatic thin mapping")

        if feature_type == "ProfileFeature":
            if not isinstance(feature.get("sketch"), dict):
                raise ThinIrMappingError(
                    "RESOLVER_GAP", f"{feature_name}: ProfileFeature has no sketch payload")
            if pending_sketch is not None:
                raise ThinIrMappingError(
                    "VOCABULARY_GAP",
                    f"{pending_sketch.get('name')}: unconsumed sketch before {feature_name}")
            pending_sketch = feature
            continue

        extrude = feature.get("extrude")
        revolve = feature.get("revolve")
        if isinstance(extrude, dict):
            consumer = _extrude_node(feature, extrude)
        elif isinstance(revolve, dict) and revolve.get("thin") is True:
            consumer = _revolve_node(feature, revolve)
        else:
            raise ThinIrMappingError(
                "VOCABULARY_GAP",
                f"{feature_name} ({feature_type}): unsupported feature in automatic thin mapping")

        if pending_sketch is None:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{feature_name}: no immediately preceding unconsumed profile sketch")
        sketch_id = "n%d" % (len(nodes) + 1)
        sketch_node = _sketch_node(pending_sketch, sketch_id, read_sketch)
        nodes.append(sketch_node)
        consumer["id"] = "n%d" % (len(nodes) + 1)
        consumer["sketch"] = sketch_id
        if consumer["type"] == "revolve":
            consumer["axis"] = _revolve_axis(sketch_node, feature_name)
        nodes.append(consumer)
        pending_sketch = None

    if pending_sketch is not None:
        raise ThinIrMappingError(
            "VOCABULARY_GAP", f"{pending_sketch.get('name')}: unconsumed sketch at end of tree")
    if not nodes:
        raise ThinIrMappingError("VOCABULARY_GAP", "no mappable thin feature nodes")
    return {"schema_version": IR_SCHEMA_VERSION, "units": "meters", "nodes": nodes}


def _extrude_node(feature: dict, block: dict) -> dict:
    feature_type = feature.get("type")
    if feature_type in ("Extrusion", "ExtruThin"):
        operation = "boss"
    elif feature_type in ("Cut", "CutThin"):
        operation = "cut"
    else:
        raise ThinIrMappingError(
            "VOCABULARY_GAP",
            f"{feature.get('name')} ({feature_type}): extrude operation is not established")
    end = block.get("end", "blind")
    if end not in ("blind", "through_all", "mid_plane"):
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{feature.get('name')}: end={end!r} needs a target reference not present in this slice")
    node = {"type": "extrude", "operation": operation, "end": end}
    if end in ("blind", "mid_plane") and "depth" in block:
        node["depth"] = block["depth"]
    if block.get("reversed") is True:
        node["reversed"] = True
    node.update(_thin_fields(feature, block))
    return node


def _revolve_node(feature: dict, block: dict) -> dict:
    node = {"type": "revolve", "operation": block.get("operation", "boss")}
    if "angle" in block:
        node["angle"] = block["angle"]
    node.update(_thin_fields(feature, block))
    return node


def _thin_fields(feature: dict, block: dict) -> dict:
    if block.get("thin") is not True:
        if any(field in block for field in _THIN_FIELDS):
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{feature.get('name')}: inconsistent thin fields without thin=true")
        return {}
    return {field: copy.deepcopy(block[field]) for field in _THIN_FIELDS if field in block}


def _sketch_node(feature: dict, node_id: str, read_sketch) -> dict:
    name = feature.get("name")
    detail = read_sketch(name)
    if not isinstance(detail, dict):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: sketch detail is not an object")
    plane = detail.get("plane")
    sketch = detail.get("sketch")
    if not isinstance(plane, dict) or not isinstance(sketch, dict):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: sketch detail lacks plane/sketch")
    datum = _DATUMS.get(plane.get("ref"))
    frame = plane.get("frame")
    segments = sketch.get("segments")
    if datum is None:
        raise ThinIrMappingError(
            "RESOLVER_GAP", f"{name}: non-canonical sketch support {plane.get('ref')!r}")
    if not isinstance(frame, dict) or not all(
            isinstance(frame.get(key), list) and len(frame[key]) == 3
            for key in ("origin", "xdir", "ydir")):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: complete sketch frame is required")
    if not isinstance(segments, list) or not segments:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: full sketch segments are required")

    ref = {"datum": datum}
    if "offset" in plane:
        ref["offset"] = plane["offset"]
    profile = [_profile_primitive(segment, name) for segment in segments]
    return {"id": node_id, "type": "sketch", "ref": ref,
            "frame": copy.deepcopy(frame), "profile": profile}


def _profile_primitive(segment, sketch_name: str) -> dict:
    if not isinstance(segment, dict):
        raise ThinIrMappingError("RESOLVER_GAP", f"{sketch_name}: sketch segment is not an object")
    source_kind = segment.get("kind")
    if source_kind == "arc/circle":
        kind = "circle" if "x1" not in segment else "arc"
    elif source_kind in ("line", "ellipse", "spline"):
        kind = source_kind
    else:
        raise ThinIrMappingError(
            "VOCABULARY_GAP", f"{sketch_name}: unsupported sketch segment {source_kind!r}")

    if kind == "line":
        fields = ("x1", "y1", "x2", "y2")
    elif kind == "circle":
        fields = ("cx", "cy")
    elif kind == "arc":
        fields = ("cx", "cy", "x1", "y1", "x2", "y2", "dir")
    elif kind == "ellipse":
        fields = ("cx", "cy", "x1", "y1", "x2", "y2")
    else:
        fields = ("points",)
    primitive = {"kind": kind}
    for field in fields:
        if field not in segment:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{sketch_name}: {source_kind} lacks required field {field}")
        primitive[field] = copy.deepcopy(segment[field])
    if kind == "circle":
        if "radius" not in segment:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{sketch_name}: full circle lacks radius")
        primitive["diameter"] = 2.0 * segment["radius"]
    if segment.get("construction") is True:
        primitive["construction"] = True
    return primitive


def _revolve_axis(sketch_node: dict, feature_name: str) -> dict:
    axes = [primitive for primitive in sketch_node["profile"]
            if primitive.get("kind") == "line" and primitive.get("construction") is True]
    if len(axes) != 1:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{feature_name}: revolve requires exactly one construction-line axis; got {len(axes)}")
    return {key: copy.deepcopy(axes[0][key]) for key in ("x1", "y1", "x2", "y2")}


def _ir_block(graph, status: str, method: str, detail=None) -> dict:
    verification = {"status": status, "method": method}
    if detail is not None:
        verification["detail"] = detail
    return {
        "ir_schema_version": IR_SCHEMA_VERSION,
        "graph": graph,
        "generator": {"kind": "deterministic", "recipe_version": RECIPE_VERSION},
        "verification": verification,
    }


def _failed_ir(reason: str, message: str) -> dict:
    return _ir_block(None, "failed", "deterministic thin-feature mapping",
                     {"reason": reason, "missing": [message]})
