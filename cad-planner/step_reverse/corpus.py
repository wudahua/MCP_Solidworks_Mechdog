"""Phase 0 self-generated STEP benchmark corpus (IR -> SolidWorks -> STEP ground truth)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, List


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


BENCHMARK_PARTS: List[Dict[str, Any]] = [
    {
        "id": "s01_stepped_block_holes",
        "category": "stepped_boss_and_holes",
        "description": "2-step boss + axial Ø12 through-hole + transverse X Ø6 through-hole",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s01_stepped_block_holes",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "offset": 0.005, "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.100, "height": 0.060}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "mid_plane", "depth": 0.010},
                {"id": "sk2", "type": "sketch", "ref": {"datum": "front", "offset": 0.0175, "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.040, "height": 0.030}]},
                {"id": "b2", "type": "extrude", "sketch": "sk2", "operation": "boss", "end": "mid_plane", "depth": 0.015},
                {"id": "sk3", "type": "sketch", "ref": {"datum": "front", "offset": 0.0125, "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.012}]},
                {"id": "c1", "type": "extrude", "sketch": "sk3", "operation": "cut", "end": "through_all_both"},
                {"id": "sk4", "type": "sketch", "ref": {"datum": "right", "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": -0.005, "cy": 0.0, "diameter": 0.006}]},
                {"id": "c2", "type": "extrude", "sketch": "sk4", "operation": "cut", "end": "through_all_both"},
            ],
        },
    },
    {
        "id": "s02_rect_through_pocket",
        "category": "non_circular_through_pocket",
        "description": "100x60x12mm plate with centered 40x20mm rectangular through-pocket",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s02_rect_through_pocket",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "offset": 0.006, "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.100, "height": 0.060}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "mid_plane", "depth": 0.012},
                {"id": "sk2", "type": "sketch", "ref": {"datum": "front", "offset": 0.006, "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.040, "height": 0.020}]},
                {"id": "c1", "type": "extrude", "sketch": "sk2", "operation": "cut", "end": "through_all_both"},
            ],
        },
    },
    {
        "id": "s03_rect_blind_pocket",
        "category": "non_circular_blind_pocket",
        "description": "100x60x16mm plate with 50x30x8mm blind rectangular pocket from top face",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s03_rect_blind_pocket",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "offset": 0.008, "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.100, "height": 0.060}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "mid_plane", "depth": 0.016},
                {"id": "sk2", "type": "sketch", "ref": {"datum": "front", "offset": 0.012, "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.050, "height": 0.030}]},
                {"id": "c1", "type": "extrude", "sketch": "sk2", "operation": "cut", "end": "mid_plane", "depth": 0.008},
            ],
        },
    },
    {
        "id": "s04_slot_and_holes",
        "category": "obround_slot_and_holes",
        "description": "120x60x10mm plate with through obround slot + 2 symmetric Ø10 holes",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s04_slot_and_holes",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "offset": 0.005, "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.120, "height": 0.060}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "mid_plane", "depth": 0.010},
                {"id": "sk2", "type": "sketch", "ref": {"datum": "front", "offset": 0.005, "prefer_plane": True},
                 "profile": [{"kind": "slot", "x1": -0.020, "y1": 0.0, "x2": 0.020, "y2": 0.0, "width": 0.014}]},
                {"id": "c1", "type": "extrude", "sketch": "sk2", "operation": "cut", "end": "through_all_both"},
                {"id": "sk3", "type": "sketch", "ref": {"datum": "front", "offset": 0.005, "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": -0.045, "cy": 0.0, "diameter": 0.010}]},
                {"id": "c2", "type": "extrude", "sketch": "sk3", "operation": "cut", "end": "through_all_both"},
                {"id": "sk4", "type": "sketch", "ref": {"datum": "front", "offset": 0.005, "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": 0.045, "cy": 0.0, "diameter": 0.010}]},
                {"id": "c3", "type": "extrude", "sketch": "sk4", "operation": "cut", "end": "through_all_both"},
            ],
        },
    },
]
