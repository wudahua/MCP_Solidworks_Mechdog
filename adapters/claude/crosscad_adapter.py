"""CrossCAD-IR L1 offline conformance subprocess adapter for SolidWorks (SW-06 helper).

Protocol (matches crosscad_ir.conformance.run_conformance):
    python -m adapters.claude.crosscad_adapter --level L1 --in <fixture.json> --out <result.json>

Strictly offline: never imports server.py, never touches SolidWorks COM, sets native_called=False.
Validates the RAW (un-normalized) input graph via pycompiler.ir_schema.validate().
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_COMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
if _COMPILER_ROOT not in sys.path:
    sys.path.insert(0, _COMPILER_ROOT)

from pycompiler import ir_schema  # noqa: E402

_CODE_RE = re.compile(r"\b([A-Z][A-Z0-9_]{3,})\b")


def extract_error_codes(errors: list[str]) -> list[str]:
    codes: list[str] = []
    for err in errors:
        m = _CODE_RE.search(err)
        if m:
            code = m.group(1)
            if code not in codes:
                codes.append(code)
    return codes


def evaluate_l1(raw_graph: Any) -> dict[str, Any]:
    all_errors: list[str] = []
    codes: list[str] = []
    gaps: list[dict[str, Any]] = []
    warnings: list[str] = []

    if isinstance(raw_graph, dict) and str(raw_graph.get("schema_version") or "").startswith("crosscad-ir/"):
        import crosscad_ir  # noqa: E402

        rep = crosscad_ir.validate(raw_graph)
        for err in rep.errors:
            code = getattr(err, "code", None) or (err.get("code") if isinstance(err, dict) else None)
            msg = getattr(err, "message", None) or (err.get("message") if isinstance(err, dict) else str(err))
            if code and code not in codes:
                codes.append(code)
            formatted = f"{code}: {msg}" if code else str(msg)
            if formatted not in all_errors:
                all_errors.append(formatted)
        for gap in rep.gaps:
            if isinstance(gap, dict):
                gaps.append(dict(gap))
            else:
                gaps.append({"code": getattr(gap, "code", "GAP"), "message": getattr(gap, "message", str(gap))})
        for warn in getattr(rep, "warnings", []) or []:
            warnings.append(str(warn if isinstance(warn, str) else getattr(warn, "message", warn)))

    errs = ir_schema.validate(raw_graph)
    for err in errs:
        if err not in all_errors:
            all_errors.append(err)
    for code in extract_error_codes(errs):
        if code not in codes:
            codes.append(code)

    return {
        "adapter": "MCP_Solidworks_Mechdog",
        "level": "L1",
        "accepted": len(all_errors) == 0,
        "compiled": False,
        "native_called": False,
        "codes": codes,
        "errors": all_errors,
        "gaps": gaps,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SolidWorks CrossCAD-IR L1 offline conformance adapter.")
    ap.add_argument("--level", default="L1", choices=["L1"])
    ap.add_argument("--in", dest="in_path", required=True)
    ap.add_argument("--out", dest="out_path", required=True)
    args = ap.parse_args(argv)

    raw_graph = json.loads(Path(args.in_path).read_text(encoding="utf-8-sig"))
    result = evaluate_l1(raw_graph)
    out = Path(args.out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
