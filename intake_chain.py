"""LangChain linear LCEL intake pipeline for CAD (.dxf/.dwg) and blueprint (.pdf) extraction.

Feature 002 upgrades (100% CPU-only, zero new pip dependencies, zero eager torch import):
  - .dwg pre-conversion CLI adapter (ODA File Converter first, LibreCAD CLI second; clean
    DWG_CONVERTER_MISSING / DWG_CONVERSION_FAILED errors when absent or failing)
  - shapely endpoint snapping (SNAP_TOLERANCE_MM=3.0 default), unclosed room polygonization,
    invalid-ring repair (make_valid), and IS 1200 < 0.5 m2 opening deductions (gross masonry
    preserved for case_01/case_02 0.00% error; net_area_m2 exposed for plaster/paint)
  - DXF $INSUNITS vs. DIMENSION cross-verification with auto-normalization or candidate
    scale ratios + fail-fast SCALE_UNKNOWN_REVIEW
  - DXF INSERT ATTRIB & TABLE schedule extraction (accounting for block scale & rotation)
  - Tiled high-DPI CPU PaddleOCR (250 DPI, 2x2 grid, 15% overlap, deduped, device="cpu")
  - Deterministic architectural scale-anchor proposals (scale bar / 900mm door-swing arc)
  - MAX_PDF_PAGES default 10 (env-configurable)
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import statistics
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import ezdxf
import pymupdf
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableLambda
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import polygonize
from shapely.validation import make_valid

from gpu_guard import build_chat_ollama, flush_cuda_cache, get_vram_snapshot
from schemas import ExtractedElement, IntakeRequest, RawCADInventory, ScaleCandidate, ScheduleEntry
from state_store import list_layer_aliases, match_layer_alias

load_dotenv()
logger = logging.getLogger(__name__)

DEFAULT_WALL_HEIGHT_M = float(os.getenv("DEFAULT_WALL_HEIGHT_M", "3.0"))
DEFAULT_SNAP_TOLERANCE_MM = float(os.getenv("SNAP_TOLERANCE_MM", "3.0"))
DEFAULT_MAX_PDF_PAGES = int(os.getenv("MAX_PDF_PAGES", "10"))
DEFAULT_OCR_TILE_DPI = int(os.getenv("OCR_TILE_DPI", "250"))
DWG_CONVERT_TIMEOUT_SEC = int(os.getenv("DWG_CONVERT_TIMEOUT_SEC", "30"))
MAX_BLOCK_RECURSION_DEPTH = int(os.getenv("MAX_BLOCK_RECURSION_DEPTH", "4"))
IS1200_MIN_DEDUCTION_M2 = 0.5  # IS 1200: ignore openings < 0.5 m2; deduct >= 0.5 m2 on plaster/paint.

# DXF $INSUNITS -> multiplier to meters
INSUNITS_MAP: dict[int, tuple[str, float]] = {
    0: ("unknown", 1.0),
    1: ("in", 0.0254),
    2: ("ft", 0.3048),
    4: ("mm", 0.001),
    5: ("cm", 0.01),
    6: ("m", 1.0),
}

_UNIT_RATIO_TO_M: list[tuple[str, float]] = [
    ("mm", 0.001),
    ("cm", 0.01),
    ("in", 0.0254),
    ("ft", 0.3048),
    ("m", 1.0),
]

_CACHED_CPU_OCR: Any = None
_CACHED_CPU_OCR_ERROR: str | None = None


class DWGConversionError(RuntimeError):
    """Structured error emitted by the CPU .dwg pre-conversion CLI adapter."""

    def __init__(self, code: str, message: str, install_hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.install_hint = install_hint


def locate_dwg_converter() -> tuple[str, str] | None:
    """Locate a CPU .dwg -> .dxf CLI converter (priority: explicit env -> ODA -> LibreCAD)."""
    explicit = os.getenv("DWG_CONVERTER_PATH", "").strip()
    pref = os.getenv("DWG_CONVERTER_TYPE", "auto").strip().lower()

    if explicit:
        p = Path(explicit)
        if p.exists():
            kind = pref if pref in {"oda", "librecad"} else ("oda" if "oda" in p.name.lower() else "librecad")
            return kind, str(p)

    # 1. ODA File Converter (preferred for R2018+ DWG fidelity)
    if pref in {"auto", "oda"}:
        found = shutil.which("ODAFileConverter") or shutil.which("ODAFileConverter.exe")
        if found:
            return "oda", found
        oda_root = Path(r"C:\Program Files\ODA")
        if oda_root.exists():
            candidates = sorted(oda_root.rglob("ODAFileConverter.exe"), reverse=True)
            if candidates:
                return "oda", str(candidates[0])

    # 2. LibreCAD CLI / dwg2dxf fallback
    if pref in {"auto", "librecad"}:
        for exe in ("librecad", "dwg2dxf"):
            found = shutil.which(exe)
            if found:
                return "librecad", found
        for win_path in (
            Path(r"C:\Program Files (x86)\LibreCAD\librecad.exe"),
            Path(r"C:\Program Files\LibreCAD\librecad.exe"),
        ):
            if win_path.exists():
                return "librecad", str(win_path)

    return None


def convert_dwg_to_dxf_cpu(dwg_path: Path, out_dir: Path) -> Path:
    """Convert .dwg to .dxf on CPU using ODA File Converter or LibreCAD CLI."""
    located = locate_dwg_converter()
    if located is None:
        raise DWGConversionError(
            code="DWG_CONVERTER_MISSING",
            message=(
                "No .dwg converter binary found "
                "(checked DWG_CONVERTER_PATH, ODAFileConverter, LibreCAD)."
            ),
            install_hint=(
                "Install ODA File Converter (preferred) or LibreCAD CLI and set "
                "DWG_CONVERTER_PATH in .env."
            ),
        )

    kind, binary = located
    out_dir.mkdir(parents=True, exist_ok=True)
    timeout_sec = int(os.getenv("DWG_CONVERT_TIMEOUT_SEC", str(DWG_CONVERT_TIMEOUT_SEC)))

    if kind == "oda":
        in_dir = out_dir / "in"
        dxf_out_dir = out_dir / "out"
        in_dir.mkdir(parents=True, exist_ok=True)
        dxf_out_dir.mkdir(parents=True, exist_ok=True)
        staged = in_dir / dwg_path.name
        shutil.copy2(dwg_path, staged)
        cmd = [binary, str(in_dir), str(dxf_out_dir), "ACAD2018", "DXF", "0", "1", dwg_path.name]
        expected_out = dxf_out_dir / f"{dwg_path.stem}.dxf"
    else:
        expected_out = out_dir / f"{dwg_path.stem}.dxf"
        cmd = [binary, "-o", str(expected_out), str(dwg_path)]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DWGConversionError(
            code="DWG_CONVERSION_FAILED",
            message=f".dwg conversion timed out after {timeout_sec}s via {kind} ({binary}).",
        ) from exc
    except OSError as exc:
        raise DWGConversionError(
            code="DWG_CONVERSION_FAILED",
            message=f"Failed to execute {kind} converter ({binary}): {exc}",
        ) from exc

    if proc.returncode != 0 or not expected_out.exists():
        stderr = (proc.stderr or proc.stdout or "").strip()[:400]
        raise DWGConversionError(
            code="DWG_CONVERSION_FAILED",
            message=f".dwg conversion failed (rc={proc.returncode}) via {kind}: {stderr}",
        )
    return expected_out


def _polygon_area(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    poly = Polygon(pts)
    if not poly.is_valid:
        poly = make_valid(poly)
    return float(poly.area)


def _infer_block_meta(block_name: str, layer: str) -> tuple[str, str]:
    key = f"{block_name} {layer}".upper()
    if "GLS" in key or "GLASS" in key:
        return "door", "glass_door_1200mm"
    if "FIRE" in key:
        return "door", "fire_door_900mm"
    if "PNL" in key or "MAIN" in key:
        return "door", "teak_panel_door_1000mm"
    if "DOOR" in key:
        return "door", "flush_door_900mm"
    if "UPVC" in key:
        return "window", "upvc_dgu_1500mm"
    if "FIX" in key and "WIN" in key:
        return "window", "fixed_ventilator_900mm"
    if "WIN" in key:
        return "window", "aluminum_sliding_1200mm"
    if "WC" in key:
        return "fixture", "wc_wall_hung"
    if "BASIN" in key:
        return "fixture", "wash_basin"
    if "SINK" in key:
        return "fixture", "kitchen_sink_ss"
    if "LED" in key:
        return "fixture", "led_panel_18w"
    return "other", block_name.lower() or "misc_block"


def _default_opening_dims(category: str, subtype: str) -> tuple[float, float]:
    """Return canonical (width_m, height_m) defaults when ATTRIB/TABLE schedule is absent."""
    sub_l = subtype.lower()
    if category == "door":
        if "1200" in sub_l:
            return 1.2, 2.1
        if "1000" in sub_l:
            return 1.0, 2.1
        return 0.9, 2.1
    if category == "window":
        if "1500" in sub_l:
            return 1.5, 1.2
        if "900" in sub_l:
            return 0.9, 1.2
        return 1.2, 1.2
    return 0.0, 0.0


def _snap_endpoints_and_segments(
    segments: list[tuple[tuple[float, float], tuple[float, float], str, str]],
    tol_m: float,
) -> list[tuple[tuple[float, float], tuple[float, float], str, str]]:
    """Deterministically snap near-coincident endpoints within tol_m using cluster centroids."""
    if tol_m <= 0.0 or not segments:
        return [
            s for s in segments if math.hypot(s[1][0] - s[0][0], s[1][1] - s[0][1]) >= 0.02
        ]

    # Collect unique endpoints in deterministic sorted order.
    pts: list[tuple[float, float]] = []
    for p1, p2, _, _ in segments:
        pts.append(p1)
        pts.append(p2)

    clusters: list[list[tuple[float, float]]] = []
    point_to_cluster: list[int] = []
    for pt in pts:
        assigned = -1
        for cid, members in enumerate(clusters):
            rep_x, rep_y = members[0]
            # +1e-9 avoids IEEE 754 misses on exact boundary gaps (e.g., 6.003 - 6.0 > 0.003).
            if math.hypot(pt[0] - rep_x, pt[1] - rep_y) <= tol_m + 1e-9:
                members.append(pt)
                assigned = cid
                break
        if assigned == -1:
            assigned = len(clusters)
            clusters.append([pt])
        point_to_cluster.append(assigned)

    centroids = [
        (
            sum(m[0] for m in members) / len(members),
            sum(m[1] for m in members) / len(members),
        )
        for members in clusters
    ]

    snapped: list[tuple[tuple[float, float], tuple[float, float], str, str]] = []
    for idx, (_, _, subtype, layer) in enumerate(segments):
        p1 = centroids[point_to_cluster[idx * 2]]
        p2 = centroids[point_to_cluster[idx * 2 + 1]]
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) >= 0.02:
            snapped.append((p1, p2, subtype, layer))
    return snapped


def _polygonize_rooms_cpu(
    snapped_walls: list[tuple[tuple[float, float], tuple[float, float], str, str]],
    explicit_rooms: list[tuple[str, list[tuple[float, float]]]],
) -> tuple[list[tuple[str, float]], list[str]]:
    """Measure explicit room polygons (repaired via make_valid) or polygonize snapped walls."""
    warnings: list[str] = []
    room_areas: list[tuple[str, float]] = []

    if explicit_rooms:
        for layer, pts in explicit_rooms:
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = make_valid(poly)
                warnings.append(f"Repaired self-intersecting/invalid room polygon on layer '{layer}'.")
            if poly.area > 0.05:
                room_areas.append((layer, float(poly.area)))
        return room_areas, warnings

    if snapped_walls:
        lines = [LineString([p1, p2]) for p1, p2, _, _ in snapped_walls]
        for poly in polygonize(lines):
            fixed = poly if poly.is_valid else make_valid(poly)
            if fixed.area > 0.5:
                room_areas.append(("POLYGONIZED-WALLS", float(fixed.area)))
        if room_areas:
            warnings.append(
                f"Polygonized {len(room_areas)} room boundary polygon(s) from snapped wall segments."
            )
    return room_areas, warnings


def _closest_unit_name(ratio: float) -> tuple[str, float]:
    best_name, best_val = min(_UNIT_RATIO_TO_M, key=lambda kv: abs(ratio - kv[1]) / max(kv[1], 1e-9))
    rel = abs(ratio - best_val) / max(best_val, 1e-9)
    if rel <= 0.05:
        return best_name, best_val
    return "m", ratio


def _parse_dim_text_to_meters(text: str, default_unit_ratio: float) -> float | None:
    if not text:
        return None
    cleaned = text.strip()
    if not cleaned or cleaned == "<>":
        return None
    # Strip DXF formatting codes like \A1;
    cleaned = re.sub(r"\\[A-Za-z0-9]+;", "", cleaned).strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(mm|cm|m|ft|'|in|\")?", cleaned, flags=re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    if val <= 0:
        return None
    unit_tok = (m.group(2) or "").lower()
    unit_map = {"mm": 0.001, "cm": 0.01, "m": 1.0, "ft": 0.3048, "'": 0.3048, "in": 0.0254, '"': 0.0254}
    if unit_tok in unit_map:
        return val * unit_map[unit_tok]
    # Unlabeled integer >= 500 on CAD dimension line strongly implies millimeters.
    if val >= 500 and default_unit_ratio == 1.0:
        return val * 0.001
    return val * default_unit_ratio


def _verify_dxf_scale(
    msp: Any,
    header_units: str,
    header_scale: float,
) -> tuple[str, float, bool, str, list[ScaleCandidate], list[str]]:
    """Cross-verify DXF $INSUNITS against DIMENSION text values vs. geometric spans."""
    candidates: list[ScaleCandidate] = []
    warnings: list[str] = []

    if header_units != "unknown":
        candidates.append(
            ScaleCandidate(
                source="insunits",
                ratio_to_m=header_scale,
                confidence=0.75,
                evidence=f"$INSUNITS={header_units} ({header_scale} m/unit)",
            )
        )

    dim_ratios: list[float] = []
    for ent in msp.query("DIMENSION"):
        try:
            dtext = str(ent.dxf.text or "").strip()
            p2 = getattr(ent.dxf, "defpoint2", None)
            p3 = getattr(ent.dxf, "defpoint3", None)
            geom_span = (
                math.hypot(float(p3.x) - float(p2.x), float(p3.y) - float(p2.y))
                if (p2 is not None and p3 is not None)
                else float(ent.get_measurement() or 0.0)
            )
            if geom_span <= 1e-6:
                continue
            meters_val = _parse_dim_text_to_meters(dtext, header_scale)
            if meters_val is None or meters_val <= 0:
                continue
            ratio = meters_val / geom_span
            dim_ratios.append(ratio)
            candidates.append(
                ScaleCandidate(
                    source="dxf_dimension",
                    ratio_to_m=round(ratio, 6),
                    confidence=0.90,
                    evidence=f"DIMENSION='{dtext}' over {geom_span:.3f} drawing units -> {ratio:.6f} m/unit",
                )
            )
        except Exception:
            continue

    if not dim_ratios:
        return header_units, header_scale, (header_units != "unknown"), "header", candidates, warnings

    if len(dim_ratios) == 1:
        r0 = dim_ratios[0]
        if header_scale > 0 and abs(r0 - header_scale) / max(header_scale, 1e-9) > 0.10:
            u_name, u_val = _closest_unit_name(r0)
            warnings.append(
                f"SCALE_AUTO_NORMALIZED: Single DIMENSION implies {u_name} (ratio={u_val}); overrode $INSUNITS={header_units}."
            )
            return u_name, u_val, True, "dxf_dimension", candidates, warnings
        return header_units, header_scale, True, "header", candidates, warnings

    med = statistics.median(dim_ratios)
    max_spread = max(abs(r - med) / max(med, 1e-9) for r in dim_ratios)
    if max_spread > 0.05:
        warnings.append(
            f"SCALE_CONFLICT: DIMENSION ratios diverge by {max_spread * 100:.1f}% (>5%); escalating to human review."
        )
        return "unknown", header_scale, False, "conflict", candidates, warnings

    u_name, u_val = _closest_unit_name(med)
    if header_units == "unknown" or abs(u_val - header_scale) / max(header_scale, 1e-9) > 0.10:
        warnings.append(
            f"SCALE_AUTO_NORMALIZED: {len(dim_ratios)} consistent DIMENSION entities indicate {u_name} "
            f"(ratio={u_val}), overriding $INSUNITS={header_units}."
        )
        return u_name, u_val, True, "dxf_dimension", candidates, warnings

    return header_units, header_scale, True, "header", candidates, warnings


def _dim_to_meters(raw_val: str | float, scale_hint: float) -> float | None:
    try:
        num_s = str(raw_val).strip().lower()
        unit_mult = scale_hint
        if num_s.endswith("mm"):
            num_s = num_s[:-2].strip()
            unit_mult = 0.001
        elif num_s.endswith("cm"):
            num_s = num_s[:-2].strip()
            unit_mult = 0.01
        elif num_s.endswith("m") and not num_s.endswith("mm") and not num_s.endswith("cm"):
            num_s = num_s[:-1].strip()
            unit_mult = 1.0
        val = float(num_s)
        if val <= 0:
            return None
        # Heuristic: architectural door/window widths/heights > 20 are millimeters.
        if val > 20 and unit_mult == 1.0:
            return val * 0.001
        return val * unit_mult
    except (TypeError, ValueError):
        return None


def _extract_dxf_table_schedules(msp: Any, scale_hint: float) -> list[ScheduleEntry]:
    """Extract door/window specs from DXF ACAD_TABLE / TABLE entities if present."""
    entries: list[ScheduleEntry] = []
    for tbl in msp:
        if tbl.dxftype() not in {"ACAD_TABLE", "TABLE"}:
            continue
        texts: list[str] = []
        try:
            for vent in tbl.virtual_entities():
                if vent.dxftype() in {"TEXT", "MTEXT"}:
                    t = vent.dxf.text if vent.dxftype() == "TEXT" else vent.text
                    cleaned = re.sub(r"\s+", " ", str(t)).strip()
                    if cleaned:
                        texts.append(cleaned)
        except Exception:
            continue

        # Pattern scan rows like "D2 900x2100 flush_door_900mm"
        blob = " | ".join(texts)
        for m in re.finditer(
            r"\b([DW][A-Z]*\d+)\b[^|]{0,20}?(\d{3,4}(?:\.\d+)?)\s*[xX]\s*(\d{3,4}(?:\.\d+)?)[^|]{0,30}?([A-Za-z0-9_]+)?",
            blob,
        ):
            tag = m.group(1).upper()
            w_m = _dim_to_meters(m.group(2), scale_hint)
            h_m = _dim_to_meters(m.group(3), scale_hint)
            sub = (m.group(4) or "").lower()
            cat = "door" if tag.startswith("D") else "window"
            area = round(w_m * h_m, 4) if (w_m and h_m) else None
            entries.append(
                ScheduleEntry(
                    tag=tag,
                    category=cat,  # type: ignore[arg-type]
                    subtype=sub,
                    width_m=round(w_m, 4) if w_m else None,
                    height_m=round(h_m, 4) if h_m else None,
                    area_m2=area,
                    source="dxf_table",
                    raw_attrs={"raw_row": m.group(0)[:120]},
                )
            )
    return entries


def _scan_dxf_xrefs(doc: ezdxf.document.Drawing, dxf_dir: Path) -> list[str]:
    """Surface external references (XREF) as structured warnings without fetching or crashing."""
    warnings: list[str] = []
    seen: set[str] = set()
    for blk in doc.blocks:
        name = str(blk.name)
        if name.startswith("*"):
            continue
        blk_ent = getattr(blk, "block", None)
        dxf_rec = getattr(blk_ent, "dxf", None)
        flags = int(dxf_rec.get("flags", 0) or 0) if dxf_rec is not None else 0
        xref_path = str(dxf_rec.get("xref_path", "") or "").strip() if dxf_rec is not None else ""
        is_xref = bool((flags & 4) or xref_path)
        if not is_xref or name in seen:
            continue
        seen.add(name)
        resolved_local = False
        if xref_path:
            xp = Path(xref_path)
            resolved_local = xp.exists() or (dxf_dir / xp).exists()
        if resolved_local:
            warnings.append(f"XREF_DETECTED: block='{name}' path='{xref_path}' (external ref skipped).")
        else:
            warnings.append(
                f"XREF_UNRESOLVED: block='{name}' path='{xref_path or '<unspecified>'}' (missing locally; skipped)."
            )
    return warnings


def _count_paperspace_entities(doc: ezdxf.document.Drawing) -> tuple[int, int, list[str]]:
    """Ignore PAPERSPACE geometry while returning ignored entity count, layout count, and optional text."""
    geom_types = {"LINE", "LWPOLYLINE", "POLYLINE", "INSERT", "HATCH"}
    ignored_geom = 0
    ps_layouts = 0
    ps_texts: list[str] = []
    for lyt in doc.layouts:
        if lyt.name.lower() == "model":
            continue
        ps_layouts += 1
        for ent in lyt:
            et = ent.dxftype()
            if et in geom_types:
                ignored_geom += 1
            elif et in {"TEXT", "MTEXT"}:
                raw_txt = ent.dxf.text if et == "TEXT" else ent.text
                cleaned = re.sub(r"\s+", " ", str(raw_txt)).strip()
                if cleaned and len(ps_texts) < 15:
                    ps_texts.append(cleaned)
    return ignored_geom, ps_layouts, ps_texts


def _block_has_nested_inserts(doc: ezdxf.document.Drawing, block_name: str) -> bool:
    """Return True if a block definition contains at least one child INSERT (composite/container block)."""
    if block_name not in doc.blocks:
        return False
    blk = doc.blocks.get(block_name)
    if blk is None:
        return False
    return any(child.dxftype() == "INSERT" for child in blk)


def _extract_hatch_polygons(ent: Any, scale: float) -> list[Polygon]:
    """Extract net closed Polygon(s) from a DXF HATCH entity, subtracting internal island/hole loops."""
    raw_loops: list[Polygon] = []
    paths = getattr(ent, "paths", None)
    if paths is None:
        return []
    for bp in paths:
        pts: list[tuple[float, float]] = []
        vertices = getattr(bp, "vertices", None)
        if vertices:
            pts = [(float(v[0]) * scale, float(v[1]) * scale) for v in vertices]
        else:
            edges = getattr(bp, "edges", None) or []
            segs: list[LineString] = []
            for ed in edges:
                etype = getattr(ed, "EDGE_TYPE", "")
                if etype == "LineEdge":
                    s = ed.start
                    e = ed.end
                    segs.append(LineString([(float(s[0]) * scale, float(s[1]) * scale), (float(e[0]) * scale, float(e[1]) * scale)]))
                elif etype == "ArcEdge" and hasattr(ed, "flattening"):
                    apts = [(float(p[0]) * scale, float(p[1]) * scale) for p in ed.flattening(0.05)]
                    if len(apts) >= 2:
                        segs.append(LineString(apts))
            if segs:
                for p in polygonize(segs):
                    if p.area >= IS1200_MIN_DEDUCTION_M2:
                        raw_loops.append(p if p.is_valid else make_valid(p))
                continue
        if len(pts) >= 3:
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = make_valid(poly)
            if isinstance(poly, Polygon) and poly.area >= IS1200_MIN_DEDUCTION_M2:
                raw_loops.append(poly)
            elif hasattr(poly, "geoms"):
                for g in poly.geoms:
                    if isinstance(g, Polygon) and g.area >= IS1200_MIN_DEDUCTION_M2:
                        raw_loops.append(g)

    if not raw_loops:
        return []
    # Sort descending by area and subtract contained island/hole loops from enclosing outer loop.
    ordered = sorted(raw_loops, key=lambda p: p.area, reverse=True)
    consumed: set[int] = set()
    net_polys: list[Polygon] = []
    for i, outer in enumerate(ordered):
        if i in consumed:
            continue
        cur = outer
        for j in range(i + 1, len(ordered)):
            if j in consumed:
                continue
            inner = ordered[j]
            if outer.contains(inner.representative_point()):
                diff = cur.difference(inner)
                cur = diff if diff.is_valid else make_valid(diff)
                consumed.add(j)
        if cur.area >= IS1200_MIN_DEDUCTION_M2:
            if isinstance(cur, Polygon):
                net_polys.append(cur)
            elif hasattr(cur, "geoms"):
                for g in cur.geoms:
                    if isinstance(g, Polygon) and g.area >= IS1200_MIN_DEDUCTION_M2:
                        net_polys.append(g)
    return net_polys


def _parse_dxf_cpu(
    path: Path,
    *,
    snap_tolerance_mm: float = DEFAULT_SNAP_TOLERANCE_MM,
    deduct_openings_from_walls: bool = False,
    client_id: str = "default",
    max_block_depth: int = MAX_BLOCK_RECURSION_DEPTH,
) -> dict[str, Any]:
    doc = ezdxf.readfile(str(path))
    insunits_code = int(doc.header.get("$INSUNITS", 6))
    header_units, header_scale = INSUNITS_MAP.get(insunits_code, ("m", 1.0))

    # Feature 003: Firm layer aliases take STRICT precedence over built-in keyword rules.
    try:
        active_aliases = list_layer_aliases(client_id=client_id, active_only=True)
    except Exception:
        active_aliases = []
    alias_notes: list[str] = []
    hardening_warnings: list[str] = []
    seen_alias_warnings: set[str] = set()
    seen_hardening: set[str] = set()
    block_alias_provenance: dict[tuple[str, str, str], str] = {}
    wall_alias_provenance: dict[str, str] = {}
    room_alias_provenance: list[str] = []
    ceiling_alias_provenance: list[str] = []

    def _add_hardening_warning(msg: str) -> None:
        if msg not in seen_hardening:
            seen_hardening.add(msg)
            hardening_warnings.append(msg)

    # Feature 006: XREF scan & PAPERSPACE layout isolation warning (MODELSPACE geometry only).
    for xw in _scan_dxf_xrefs(doc, path.parent):
        _add_hardening_warning(xw)
    ps_geom_count, ps_layout_count, ps_texts = _count_paperspace_entities(doc)
    if ps_geom_count > 0:
        _add_hardening_warning(
            f"PAPERSPACE_IGNORED: ignored {ps_geom_count} geometry entity(ies) across {ps_layout_count} paperspace layout(s)."
        )

    msp = doc.modelspace()
    units_name, scale, scale_verified, scale_source, scale_candidates, scale_warnings = (
        _verify_dxf_scale(msp, header_units, header_scale)
    )

    table_schedules = _extract_dxf_table_schedules(msp, scale)
    schedule_by_tag: dict[str, ScheduleEntry] = {s.tag.upper(): s for s in table_schedules}
    all_schedules: list[ScheduleEntry] = list(table_schedules)

    raw_wall_segments: list[tuple[tuple[float, float], tuple[float, float], str, str]] = []
    explicit_rooms: list[tuple[str, list[tuple[float, float]]]] = []
    hatch_rooms: list[tuple[str, Polygon]] = []
    ceiling_area = 0.0
    block_counts: dict[tuple[str, str, str, str | None, float | None, float | None], int] = {}
    opening_points: list[tuple[float, float, str, float]] = []  # (x, y, category, area_m2)
    texts: list[str] = list(ps_texts)
    expanded_block_count = 0

    def _process_entity(
        ent: Any,
        *,
        depth: int,
        visited_blocks: frozenset[str],
        inherited_layer: str | None = None,
    ) -> None:
        nonlocal ceiling_area, expanded_block_count
        etype = ent.dxftype()
        raw_layer = str(ent.dxf.layer)
        layer = inherited_layer if (inherited_layer and raw_layer == "0") else raw_layer
        layer_u = layer.upper()
        alias_hit = match_layer_alias(layer, active_aliases)

        if etype == "LINE" and (alias_hit is not None and alias_hit["category"] == "wall" or (alias_hit is None and "WALL" in layer_u)):
            s, e = ent.dxf.start, ent.dxf.end
            if alias_hit is not None:
                subtype = alias_hit["subtype"]
                prov = f"alias:{alias_hit['layer_pattern']}"
                wall_alias_provenance[subtype] = prov
                wmsg = f"FIRM_ALIAS_APPLIED: layer '{layer}' -> wall/{subtype} (pattern='{alias_hit['layer_pattern']}')"
                if wmsg not in seen_alias_warnings:
                    seen_alias_warnings.add(wmsg)
                    alias_notes.append(wmsg)
            else:
                subtype = (
                    "drywall_partition_100mm"
                    if "DRY" in layer_u
                    else (
                        "aac_block_150mm"
                        if "BLK" in layer_u
                        else ("external_brick_wall_230mm" if "EXT" in layer_u else "brick_wall_200mm")
                    )
                )
            raw_wall_segments.append(
                ((s.x * scale, s.y * scale), (e.x * scale, e.y * scale), subtype, layer)
            )

        elif etype == "LWPOLYLINE":
            pts = [(float(p[0]) * scale, float(p[1]) * scale) for p in ent.get_points("xy")]
            if ent.closed and len(pts) >= 3:
                if alias_hit is not None:
                    acat = alias_hit["category"]
                    asub = alias_hit["subtype"]
                    prov = f"alias:{alias_hit['layer_pattern']}"
                    wmsg = f"FIRM_ALIAS_APPLIED: layer '{layer}' -> {acat}/{asub} (pattern='{alias_hit['layer_pattern']}')"
                    if wmsg not in seen_alias_warnings:
                        seen_alias_warnings.add(wmsg)
                        alias_notes.append(wmsg)
                    if acat == "ceiling":
                        ceiling_area += _polygon_area(pts)
                        if prov not in ceiling_alias_provenance:
                            ceiling_alias_provenance.append(prov)
                    elif acat in {"room", "flooring"}:
                        explicit_rooms.append((layer, pts))
                        if prov not in room_alias_provenance:
                            room_alias_provenance.append(prov)
                    elif acat == "wall":
                        wall_alias_provenance[asub] = prov
                        for i in range(len(pts)):
                            raw_wall_segments.append((pts[i], pts[(i + 1) % len(pts)], asub, layer))
                elif "CEIL" in layer_u:
                    ceiling_area += _polygon_area(pts)
                elif "ROOM" in layer_u or "FLR" in layer_u:
                    explicit_rooms.append((layer, pts))
            elif (
                (alias_hit is not None and alias_hit["category"] == "wall")
                or (alias_hit is None and "WALL" in layer_u)
            ) and len(pts) >= 2:
                if alias_hit is not None:
                    subtype = alias_hit["subtype"]
                    wall_alias_provenance[subtype] = f"alias:{alias_hit['layer_pattern']}"
                    wmsg = f"FIRM_ALIAS_APPLIED: layer '{layer}' -> wall/{subtype} (pattern='{alias_hit['layer_pattern']}')"
                    if wmsg not in seen_alias_warnings:
                        seen_alias_warnings.add(wmsg)
                        alias_notes.append(wmsg)
                else:
                    subtype = "drywall_partition_100mm" if "DRY" in layer_u else "brick_wall_200mm"
                for i in range(len(pts) - 1):
                    raw_wall_segments.append((pts[i], pts[i + 1], subtype, layer))

        elif etype == "HATCH":
            is_room_hatch = (
                (alias_hit is not None and alias_hit["category"] in {"room", "flooring"})
                or (alias_hit is None and ("ROOM" in layer_u or "FLR" in layer_u or "FLOOR" in layer_u))
            )
            if is_room_hatch:
                for hp in _extract_hatch_polygons(ent, scale):
                    hatch_rooms.append((layer, hp))
                    if alias_hit is not None:
                        prov = f"alias:{alias_hit['layer_pattern']}"
                        if prov not in room_alias_provenance:
                            room_alias_provenance.append(prov)

        elif etype == "INSERT":
            bname = str(ent.dxf.name)
            bname_u = bname.upper()
            # Feature 006: Guard cycles and recursively expand composite/nested INSERT blocks via virtual_entities().
            if bname_u in visited_blocks:
                _add_hardening_warning(f"BLOCK_CYCLE_DETECTED: circular reference to '{bname}' skipped.")
                return
            if _block_has_nested_inserts(doc, bname):
                if depth >= max_block_depth:
                    _add_hardening_warning(
                        f"BLOCK_DEPTH_CAPPED: nested block '{bname}' exceeded MAX_BLOCK_RECURSION_DEPTH={max_block_depth}."
                    )
                    return
                expanded_block_count += 1
                next_visited = visited_blocks | {bname_u}
                try:
                    for v_ent in ent.virtual_entities():
                        _process_entity(
                            v_ent,
                            depth=depth + 1,
                            visited_blocks=next_visited,
                            inherited_layer=(layer if layer != "0" else None),
                        )
                except Exception as exc:
                    _add_hardening_warning(f"BLOCK_EXPAND_FAILED: '{bname}' skipped ({type(exc).__name__}: {exc}).")
                return

            if alias_hit is not None:
                cat, sub = alias_hit["category"], alias_hit["subtype"]
                block_alias_provenance[(cat, sub, layer)] = f"alias:{alias_hit['layer_pattern']}"
                wmsg = f"FIRM_ALIAS_APPLIED: layer '{layer}' -> {cat}/{sub} (pattern='{alias_hit['layer_pattern']}')"
                if wmsg not in seen_alias_warnings:
                    seen_alias_warnings.add(wmsg)
                    alias_notes.append(wmsg)
            else:
                cat, sub = _infer_block_meta(bname, layer)
            # Parse block ATTRIBs for schedule dimensions & subtype overrides.
            attrs: dict[str, str] = {}
            for att in getattr(ent, "attribs", []):
                k = str(att.dxf.tag).strip().upper()
                v = str(att.dxf.text).strip()
                if k and v:
                    attrs[k] = v

            sched_tag = attrs.get("TAG", "").upper() or None
            spec_val = attrs.get("SPEC") or attrs.get("TYPE") or ""
            if spec_val:
                sub = spec_val.lower().replace(" ", "_")

            width_m = _dim_to_meters(attrs["WIDTH"], 1.0) if "WIDTH" in attrs else None
            height_m = _dim_to_meters(attrs["HEIGHT"], 1.0) if "HEIGHT" in attrs else None

            # Enrich from DXF TABLE schedule if TAG references a row.
            if sched_tag and sched_tag in schedule_by_tag:
                t_entry = schedule_by_tag[sched_tag]
                if width_m is None:
                    width_m = t_entry.width_m
                if height_m is None:
                    height_m = t_entry.height_m
                if not spec_val and t_entry.subtype:
                    sub = t_entry.subtype

            # Account for block xscale/yscale if explicit attributes absent.
            xscale = abs(float(getattr(ent.dxf, "xscale", 1.0) or 1.0))
            if width_m is not None and xscale not in (0.0, 1.0) and "WIDTH" not in attrs:
                width_m = round(width_m * xscale, 4)

            if attrs and (width_m or height_m or sched_tag):
                area_m2 = round(width_m * height_m, 4) if (width_m and height_m) else None
                all_schedules.append(
                    ScheduleEntry(
                        tag=sched_tag or bname,
                        category=cat,  # type: ignore[arg-type]
                        subtype=sub,
                        width_m=round(width_m, 4) if width_m else None,
                        height_m=round(height_m, 4) if height_m else None,
                        area_m2=area_m2,
                        source="dxf_attrib",
                        raw_attrs=attrs,
                    )
                )

            if cat in {"door", "window"}:
                dw, dh = _default_opening_dims(cat, sub)
                ow = width_m if width_m is not None else dw
                oh = height_m if height_m is not None else dh
                ins_pt = ent.dxf.insert
                opening_points.append((float(ins_pt.x) * scale, float(ins_pt.y) * scale, cat, round(ow * oh, 4)))

            key = (cat, sub, layer, sched_tag, round(width_m, 4) if width_m else None, round(height_m, 4) if height_m else None)
            block_counts[key] = block_counts.get(key, 0) + 1

        elif etype in {"TEXT", "MTEXT"}:
            raw_txt = ent.dxf.text if etype == "TEXT" else ent.text
            cleaned = re.sub(r"\s+", " ", str(raw_txt)).strip()
            if cleaned:
                texts.append(cleaned)

    for ent in msp:
        _process_entity(ent, depth=0, visited_blocks=frozenset())

    if expanded_block_count:
        _add_hardening_warning(
            f"NESTED_BLOCKS_EXPANDED: recursively expanded {expanded_block_count} composite INSERT(s)."
        )

    # Feature 002: CPU shapely snapping & room polygonization
    snap_tol_m = max(0.0, float(snap_tolerance_mm)) * 0.001
    snapped_walls = _snap_endpoints_and_segments(raw_wall_segments, tol_m=snap_tol_m)
    room_areas, geom_warnings = _polygonize_rooms_cpu(snapped_walls, explicit_rooms)

    # Feature 006: HATCH room area fallback strictly when closed LWPOLYLINE/snapped room polygons
    # are absent for that zone/layer (zero double-counting on case_01..case_03).
    hatch_used = False
    if hatch_rooms:
        existing_room_layers = {lyr.upper() for lyr, _ in room_areas}
        explicit_polys = [Polygon(pts) for _, pts in explicit_rooms if len(pts) >= 3]
        added_hatch_areas: list[tuple[str, float]] = []
        for h_layer, h_poly in hatch_rooms:
            if h_layer.upper() in existing_room_layers:
                continue
            if any(ep.is_valid and h_poly.intersects(ep) for ep in explicit_polys):
                continue
            if not room_areas or h_layer.upper() not in existing_room_layers:
                added_hatch_areas.append((h_layer, float(h_poly.area)))
        if not room_areas and added_hatch_areas:
            room_areas.extend(added_hatch_areas)
            hatch_used = True
            total_h = round(sum(a for _, a in added_hatch_areas), 2)
            _add_hardening_warning(
                f"HATCH_ROOM_FALLBACK: extracted {len(added_hatch_areas)} hatched room polygon(s) totaling {total_h:.2f} m2."
            )
        elif room_areas and not explicit_rooms and added_hatch_areas:
            # Polygonized walls already produced room areas: skip HATCH to prevent double-counting.
            pass

    # Wall lengths + IS 1200 opening deduction tracking (gross preserved for masonry baseline!)
    wall_len_by_subtype: dict[str, tuple[float, str, list[LineString]]] = {}
    for p1, p2, subtype, layer in snapped_walls:
        seg_len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        prev_len, prev_layer, seg_list = wall_len_by_subtype.get(subtype, (0.0, layer, []))
        seg_list.append(LineString([p1, p2]))
        wall_len_by_subtype[subtype] = (prev_len + seg_len, prev_layer, seg_list)

    deduction_by_subtype: dict[str, float] = {sub: 0.0 for sub in wall_len_by_subtype}
    ignored_small_openings = 0
    for ox, oy, _cat, area_m2 in opening_points:
        # IS 1200 rule: ignore openings < 0.5 m2
        if area_m2 < IS1200_MIN_DEDUCTION_M2:
            ignored_small_openings += 1
            continue
        opt = Point(ox, oy)
        best_sub: str | None = None
        best_dist = 0.5  # <= 0.5 m association threshold
        for sub, (_, _, seg_list) in wall_len_by_subtype.items():
            for seg in seg_list:
                d = opt.distance(seg)
                if d <= best_dist:
                    best_dist = d
                    best_sub = sub
        if best_sub is not None:
            deduction_by_subtype[best_sub] = deduction_by_subtype.get(best_sub, 0.0) + area_m2

    warnings: list[str] = list(scale_warnings) + geom_warnings + alias_notes + hardening_warnings
    if ignored_small_openings:
        warnings.append(
            f"IS 1200: ignored {ignored_small_openings} opening(s) < {IS1200_MIN_DEDUCTION_M2} m2 for deduction."
        )

    elements: list[dict[str, Any]] = []
    idx = 1
    for subtype, (length_m, layer, _) in sorted(wall_len_by_subtype.items()):
        if length_m > 0.05:
            gross_area = round(length_m * DEFAULT_WALL_HEIGHT_M, 2)
            raw_ded = round(deduction_by_subtype.get(subtype, 0.0), 2)
            if raw_ded >= gross_area:
                net_area = 0.0
                warnings.append(
                    f"OPENING_EXCEEDS_WALL: opening deduction ({raw_ded:.2f} m2) >= gross wall area "
                    f"({gross_area:.2f} m2) on '{subtype}'; net_area_m2 clamped to 0.0."
                )
            else:
                net_area = round(gross_area - raw_ded, 2)

            qty = net_area if (deduct_openings_from_walls and net_area > 0) else gross_area
            elements.append(
                ExtractedElement(
                    element_id=f"W-{idx:03d}",
                    category="wall",
                    subtype=subtype,
                    layer=layer,
                    quantity=qty,
                    unit="m2",
                    dimensions_note=(
                        f"L={length_m:.2f}m x H={DEFAULT_WALL_HEIGHT_M:.2f}m | "
                        f"gross={gross_area:.2f}m2, ded={raw_ded:.2f}m2, net={net_area:.2f}m2"
                        + (f" | {wall_alias_provenance[subtype]}" if subtype in wall_alias_provenance else "")
                    ),
                    confidence=0.95,
                    source="dxf_vector",
                    gross_area_m2=gross_area,
                    opening_deduction_m2=raw_ded,
                    net_area_m2=net_area,
                ).model_dump()
            )
            idx += 1

    if room_areas:
        total_room = round(sum(a for _, a in room_areas), 2)
        elements.append(
            ExtractedElement(
                element_id="RM-001",
                category="room",
                subtype="vitrified_tile_flooring",
                layer=room_areas[0][0],
                quantity=total_room,
                unit="m2",
                dimensions_note=(
                    f"{len(room_areas)} {'HATCH boundary' if hatch_used else 'room'} polygons combined"
                    + (f" | {', '.join(room_alias_provenance)}" if room_alias_provenance else "")
                ),
                confidence=0.95,
                source="dxf_vector",
                gross_area_m2=total_room,
                net_area_m2=total_room,
            ).model_dump()
        )

    if ceiling_area > 0.1:
        clg_val = round(ceiling_area, 2)
        elements.append(
            ExtractedElement(
                element_id="CLG-001",
                category="ceiling",
                subtype="acoustic_grid_ceiling",
                layer="A-CEILING",
                quantity=clg_val,
                unit="m2",
                dimensions_note=(
                    "Closed ceiling polyline"
                    + (f" | {', '.join(ceiling_alias_provenance)}" if ceiling_alias_provenance else "")
                ),
                confidence=0.93,
                source="dxf_vector",
                gross_area_m2=clg_val,
                net_area_m2=clg_val,
            ).model_dump()
        )

    prefix_map = {"door": "D", "window": "WIN", "fixture": "FIX", "other": "OTH"}
    cat_seq: dict[str, int] = {}
    for (cat, sub, layer, sched_tag, w_m, h_m), count in sorted(
        block_counts.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][3] or "")
    ):
        cat_seq[cat] = cat_seq.get(cat, 0) + 1
        pfx = prefix_map.get(cat, "EL")
        dim_note = f"{count} block INSERT(s)"
        if w_m and h_m:
            dim_note += f" ({w_m:.2f}m x {h_m:.2f}m)"
        if (cat, sub, layer) in block_alias_provenance:
            dim_note += f" | {block_alias_provenance[(cat, sub, layer)]}"
        elements.append(
            ExtractedElement(
                element_id=f"{pfx}-{cat_seq[cat]:03d}",
                category=cat,  # type: ignore[arg-type]
                subtype=sub,
                layer=layer,
                quantity=float(count),
                unit="nos",
                dimensions_note=dim_note,
                confidence=0.95,
                source="dxf_vector",
                width_m=w_m,
                height_m=h_m,
                schedule_tag=sched_tag,
            ).model_dump()
        )

    if units_name == "unknown" and not any("SCALE_CONFLICT" in w for w in warnings):
        warnings.append("DXF $INSUNITS is unset (0); human scale confirmation required.")

    return {
        "file_path": str(path),
        "drawing_type": "dxf",
        "units_detected": units_name,
        "scale_factor_to_m": scale,
        "scale_verified": scale_verified,
        "scale_source": scale_source,
        "candidate_scale_ratios": [c.model_dump() for c in scale_candidates],
        "schedule_entries": [s.model_dump() for s in all_schedules],
        "cpu_elements": elements,
        "pdf_text": "",
        "dxf_texts": texts[:30],
        "rendered_images": [],
        "raster_page_indices": [],
        "warnings": warnings,
    }


def _detect_pdf_scale_anchors(text: str, image_paths: list[str]) -> list[ScaleCandidate]:
    """Deterministic CPU architectural anchor detection (scale ratio text + 900mm door-swing arcs)."""
    candidates: list[ScaleCandidate] = []

    # 1. Explicit graphic/printed scale notation (e.g., SCALE 1:50, 1:100)
    for m in re.finditer(r"SCALE\s*[:=]?\s*1\s*:\s*(\d{2,3})", text, flags=re.IGNORECASE):
        denom = float(m.group(1))
        candidates.append(
            ScaleCandidate(
                source="pdf_scale_bar",
                ratio_to_m=round(denom / 1000.0, 6),
                confidence=0.70,
                evidence=f"Printed scale annotation '{m.group(0)}' (1:{int(denom)})",
            )
        )

    # 2. CPU OpenCV quarter-circle arc heuristic for standard 900mm door swing on raster scans.
    if image_paths:
        try:
            import cv2
            import numpy as np

            img = cv2.imread(image_paths[0], cv2.IMREAD_GRAYSCALE)
            if img is not None:
                edges = cv2.Canny(img, 50, 150)
                contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
                radii: list[float] = []
                for cnt in contours:
                    arc_len = cv2.arcLength(cnt, False)
                    if arc_len < 30 or arc_len > 600:
                        continue
                    _, _, w, h = cv2.boundingRect(cnt)
                    if w < 18 or h < 18:
                        continue
                    aspect = w / float(h)
                    if 0.8 <= aspect <= 1.25:
                        r_est = 0.5 * (w + h)
                        # Quarter-circle arc length ~= (pi/2) * r
                        expected_arc = (math.pi / 2.0) * r_est
                        if abs(arc_len - expected_arc) / max(expected_arc, 1.0) <= 0.25:
                            radii.append(r_est)
                if radii:
                    med_r = float(np.median(radii))
                    candidates.append(
                        ScaleCandidate(
                            source="door_swing_900mm",
                            ratio_to_m=round(0.9 / med_r, 6),
                            confidence=0.55,
                            evidence=(
                                f"Detected {len(radii)} quarter-arc door swing(s), "
                                f"median radius={med_r:.1f}px -> 0.9m door width"
                            ),
                        )
                    )
        except Exception as exc:
            logger.debug("Anchor arc detection skipped: %s", exc)

    return candidates


def _parse_pdf_cpu(
    path: Path,
    run_vision: bool = True,
    *,
    ocr_tile_dpi: int = DEFAULT_OCR_TILE_DPI,
) -> dict[str, Any]:
    max_pages = int(os.getenv("MAX_PDF_PAGES", str(DEFAULT_MAX_PDF_PAGES)))
    doc = pymupdf.open(str(path))
    texts: list[str] = []
    rendered_images: list[str] = []
    raster_page_indices: list[int] = []
    drawings_count = 0
    has_embedded_images = False
    tmp_dir = Path(".cache_renders")

    page_count = min(len(doc), max(1, max_pages))
    for page_idx in range(page_count):
        page = doc[page_idx]
        page_text = page.get_text("text").strip()
        if page_text:
            texts.append(page_text)
        drawings_count += len(page.get_drawings())
        page_has_imgs = bool(page.get_images(full=False))
        if page_has_imgs:
            has_embedded_images = True
        page_is_raster = len(page_text) < 25 and page_has_imgs
        if page_is_raster:
            raster_page_indices.append(page_idx)
        if run_vision or page_is_raster or not page_text:
            tmp_dir.mkdir(parents=True, exist_ok=True)
            dpi = ocr_tile_dpi if page_is_raster else 150
            img_path = tmp_dir / f"{path.stem}_p{page_idx + 1}.png"
            pix = page.get_pixmap(dpi=dpi)
            pix.save(str(img_path))
            rendered_images.append(str(img_path))
    doc.close()

    joined_text = "\n".join(texts).strip()
    is_raster = len(joined_text) < 25 and has_embedded_images
    drawing_type = "pdf_raster" if is_raster else "pdf_vector"

    text_u = joined_text.upper()
    if "UNKNOWN UNITS" in text_u or "MISSING" in text_u or "UNSCALED" in text_u:
        units_detected = "unknown"
    elif "MILLIMETER" in text_u or "UNITS: MM" in text_u:
        units_detected = "mm"
    elif "UNITS: METER" in text_u or "M2" in text_u:
        units_detected = "m"
    else:
        units_detected = "m" if joined_text else "unknown"

    warnings: list[str] = []
    if len(texts) < page_count and not is_raster:
        warnings.append(f"Mixed PDF: {len(raster_page_indices)} raster page(s) processed sequentially.")
    if units_detected == "unknown":
        warnings.append("PDF lacks explicit scale/unit metadata; human verification required.")

    anchors = _detect_pdf_scale_anchors(joined_text, rendered_images)

    return {
        "file_path": str(path),
        "drawing_type": drawing_type,
        "units_detected": units_detected,
        "scale_factor_to_m": 0.001 if units_detected == "mm" else 1.0,
        "scale_verified": units_detected != "unknown",
        "scale_source": "header" if units_detected != "unknown" else "missing",
        "candidate_scale_ratios": [a.model_dump() for a in anchors],
        "schedule_entries": [],
        "cpu_elements": [],
        "pdf_text": joined_text[:2500],
        "dxf_texts": [],
        "drawings_count": drawings_count,
        "rendered_images": rendered_images,
        "raster_page_indices": raster_page_indices,
        "warnings": warnings,
    }


def parse_geometry_cpu(req: IntakeRequest | dict[str, Any]) -> dict[str, Any]:
    """Step 1 (strictly CPU): parse .dxf via ezdxf/shapely, .dwg via CLI adapter, or .pdf via PyMuPDF."""
    parsed_req = IntakeRequest.model_validate(req) if isinstance(req, dict) else req
    path = Path(parsed_req.file_path)
    if not path.exists():
        raise FileNotFoundError(f"Blueprint file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".dxf":
        result = _parse_dxf_cpu(
            path,
            snap_tolerance_mm=parsed_req.snap_tolerance_mm,
            deduct_openings_from_walls=parsed_req.deduct_openings_from_walls,
            client_id=parsed_req.client_id,
        )
    elif suffix == ".dwg":
        with tempfile.TemporaryDirectory(prefix="cad_dwg_") as tmp_dir:
            converted_dxf = convert_dwg_to_dxf_cpu(path, Path(tmp_dir))
            result = _parse_dxf_cpu(
                converted_dxf,
                snap_tolerance_mm=parsed_req.snap_tolerance_mm,
                deduct_openings_from_walls=parsed_req.deduct_openings_from_walls,
                client_id=parsed_req.client_id,
            )
            result["file_path"] = str(path)
            result["warnings"].append("Converted from .dwg via CPU pre-conversion CLI adapter.")
    elif suffix == ".pdf":
        result = _parse_pdf_cpu(
            path,
            run_vision=parsed_req.run_vision,
            ocr_tile_dpi=parsed_req.ocr_tile_dpi,
        )
    else:
        raise ValueError(f"Unsupported blueprint extension '{suffix}'. Expected .dxf, .dwg, or .pdf.")

    result["run_vision"] = parsed_req.run_vision
    result["vram_after_cpu"] = get_vram_snapshot(stage="intake_after_cpu")
    return result


def _run_yolo_sequential(image_paths: list[str]) -> list[str]:
    """Optional YOLOv11n symbol detection (defaults to CPU to protect 4GB VRAM alongside Ollama)."""
    enable_gpu = os.getenv("ENABLE_YOLO_GPU", "false").lower() == "true"
    yolo_device = os.getenv("YOLO_DEVICE", "cpu").strip() or "cpu"
    model_path = os.getenv("YOLO_MODEL_PATH", "yolo11n.pt")
    if not enable_gpu or not image_paths:
        return []

    findings: list[str] = []
    model = None
    try:
        from ultralytics import YOLO

        model = YOLO(model_path)
        for img in image_paths[:2]:
            results = model.predict(source=img, imgsz=640, batch=1, verbose=False, device=yolo_device)
            for r in results:
                names = r.names or {}
                counts: dict[str, int] = {}
                if r.boxes is not None and r.boxes.cls is not None:
                    for cls_id in r.boxes.cls.tolist():
                        label = str(names.get(int(cls_id), f"cls_{int(cls_id)}"))
                        counts[label] = counts.get(label, 0) + 1
                if counts:
                    findings.append(f"YOLO({Path(img).name}): {counts}")
    except Exception as exc:
        logger.warning("YOLOv11n step skipped (non-fatal): %s", exc)
    finally:
        if model is not None:
            del model
        flush_cuda_cache(stage="intake_after_yolo")
    return findings


def _install_paddlex_compat_shims() -> None:
    """Bridge PaddleOCR 3.1.1 / PaddleX 3.3.3 / LangChain 1.x mismatches without modifying pip deps."""
    import importlib.util
    import sys
    import types

    os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

    # 1. PaddleX 3.3.3 eagerly imports removed langchain 0.x modules during package init.
    if importlib.util.find_spec("langchain.docstore") is None:
        from langchain_core.documents import Document

        ds_pkg = types.ModuleType("langchain.docstore")
        ds_pkg.__path__ = []
        ds_doc = types.ModuleType("langchain.docstore.document")
        ds_doc.Document = Document
        ds_pkg.document = ds_doc
        sys.modules.setdefault("langchain.docstore", ds_pkg)
        sys.modules.setdefault("langchain.docstore.document", ds_doc)

    if importlib.util.find_spec("langchain.text_splitter") is None:
        from langchain_text_splitters import RecursiveCharacterTextSplitter

        ts_mod = types.ModuleType("langchain.text_splitter")
        ts_mod.RecursiveCharacterTextSplitter = RecursiveCharacterTextSplitter
        sys.modules.setdefault("langchain.text_splitter", ts_mod)


def _patch_paddlex_predictor_option() -> None:
    """Allow PaddleOCR 3.1.1's positional model_name arg against PaddleX 3.3.3's kwarg-only __init__."""
    import inspect

    from paddlex.inference.utils.pp_option import PaddlePredictorOption

    orig_init = PaddlePredictorOption.__init__
    if getattr(orig_init, "_cad_boq_patched", False):
        return
    pos_params = [
        p
        for name, p in inspect.signature(orig_init).parameters.items()
        if name != "self"
        and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if not pos_params:
        def _compat_init(self, _model_name=None, **kwargs):
            return orig_init(self, **kwargs)

        _compat_init._cad_boq_patched = True  # type: ignore[attr-defined]
        PaddlePredictorOption.__init__ = _compat_init


def _get_cpu_paddleocr():
    """Return a cached CPU-only PaddleOCR instance (zero GPU VRAM, fast mobile PP-OCRv4)."""
    global _CACHED_CPU_OCR, _CACHED_CPU_OCR_ERROR
    if _CACHED_CPU_OCR is not None:
        return _CACHED_CPU_OCR
    if _CACHED_CPU_OCR_ERROR is not None:
        raise RuntimeError(_CACHED_CPU_OCR_ERROR)

    try:
        _install_paddlex_compat_shims()
        from paddleocr import PaddleOCR

        _patch_paddlex_predictor_option()
        try:
            _CACHED_CPU_OCR = PaddleOCR(
                device="cpu",
                lang="en",
                ocr_version=os.getenv("PADDLE_OCR_VERSION", "PP-OCRv4"),
                enable_mkldnn=False,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
            )
        except TypeError:
            _CACHED_CPU_OCR = PaddleOCR(use_gpu=False, lang="en", show_log=False)
        return _CACHED_CPU_OCR
    except Exception as exc:
        _CACHED_CPU_OCR_ERROR = f"{type(exc).__name__}: {exc}"
        raise


def _slice_image_tiles(
    img_path: str,
    *,
    grid: int = 2,
    overlap_frac: float = 0.15,
) -> list[tuple[tuple[int, int, int, int], Path]]:
    """Slice a high-DPI raster sheet into overlapping CPU PNG tiles."""
    from PIL import Image

    tiles: list[tuple[tuple[int, int, int, int], Path]] = []
    with Image.open(img_path) as im:
        w, h = im.size
        tile_w = w / grid
        tile_h = h / grid
        pad_x = int(tile_w * overlap_frac)
        pad_y = int(tile_h * overlap_frac)
        parent = Path(img_path).parent
        stem = Path(img_path).stem

        for gy in range(grid):
            for gx in range(grid):
                x0 = max(0, int(gx * tile_w) - pad_x)
                y0 = max(0, int(gy * tile_h) - pad_y)
                x1 = min(w, int((gx + 1) * tile_w) + pad_x)
                y1 = min(h, int((gy + 1) * tile_h) + pad_y)
                crop = im.crop((x0, y0, x1, y1))
                out_tile = parent / f"{stem}_t{gy}_{gx}.png"
                crop.save(str(out_tile))
                tiles.append(((x0, y0, x1, y1), out_tile))
    return tiles


def _dedupe_ocr_lines(lines: list[str]) -> list[str]:
    """Deduplicate overlapping OCR lines deterministically while preserving order."""
    deduped: list[str] = []
    seen_norm: set[str] = set()
    for line in lines:
        cleaned = re.sub(r"\s+", " ", str(line)).strip()
        if not cleaned:
            continue
        norm = re.sub(r"[^a-z0-9]", "", cleaned.lower())
        if not norm or norm in seen_norm:
            continue
        seen_norm.add(norm)
        deduped.append(cleaned)
    return deduped


def _run_ocr_on_path(ocr: Any, target_img: str) -> list[str]:
    lines: list[str] = []
    if hasattr(ocr, "predict"):
        res = ocr.predict(target_img)
        for page_res in res:
            texts = (
                page_res.get("rec_texts", [])
                if isinstance(page_res, dict)
                else getattr(page_res, "rec_texts", [])
            )
            for t in texts or []:
                if str(t).strip():
                    lines.append(str(t).strip())
    else:
        res = ocr.ocr(target_img, cls=False)
        for block in res or []:
            for line in block or []:
                if len(line) >= 2 and isinstance(line[1], (list, tuple)):
                    lines.append(str(line[1][0]).strip())
    return lines


def _run_tiled_paddleocr_cpu(
    image_paths: list[str],
    *,
    tile_enabled: bool = True,
) -> list[str]:
    """Run PaddleOCR strictly on CPU with overlapping 2x2 tiles for dense raster sheets."""
    if not image_paths:
        return []

    raw_lines: list[str] = []
    try:
        ocr = _get_cpu_paddleocr()
        for img in image_paths[: int(os.getenv("MAX_PDF_PAGES", str(DEFAULT_MAX_PDF_PAGES)))]:
            if tile_enabled:
                tiles = _slice_image_tiles(img, grid=2, overlap_frac=0.15)
                try:
                    for _, tile_path in tiles:
                        raw_lines.extend(_run_ocr_on_path(ocr, str(tile_path)))
                finally:
                    for _, tile_path in tiles:
                        try:
                            tile_path.unlink(missing_ok=True)
                        except OSError:
                            pass
            else:
                raw_lines.extend(_run_ocr_on_path(ocr, img))
    except Exception as exc:
        logger.warning("PaddleOCR(CPU) step skipped (non-fatal): %s", exc)
    return _dedupe_ocr_lines(raw_lines)[:60]


def _extract_elements_from_text_fallback(text: str, source: str) -> list[dict[str, Any]]:
    """Deterministic regex fallback for labeled PDF/OCR notes if 3B LLM under-extracts."""
    elements: list[dict[str, Any]] = []
    patterns = [
        ("wall", "brick_wall_200mm", "m2", r"WALL[^0-9]{0,30}(\d+(?:\.\d+)?)\s*m2"),
        ("room", "vitrified_tile_flooring", "m2", r"ZONE\s*[A-Z]?\s*[-:]?\s*(\d+(?:\.\d+)?)\s*m2"),
        ("door", "flush_door_900mm", "nos", r"DOOR[:\s]*(\d+(?:\.\d+)?)\s*nos"),
        ("window", "aluminum_sliding_1200mm", "nos", r"WINDOW[:\s]*(\d+(?:\.\d+)?)\s*nos"),
    ]
    for cat, sub, unit, pat in patterns:
        matches = re.findall(pat, text, flags=re.IGNORECASE)
        if not matches:
            continue
        if cat == "room":
            room_total = sum(float(m) for m in matches)
            if room_total > 0:
                elements.append(
                    ExtractedElement(
                        element_id="RM-001",
                        category="room",
                        subtype=sub,
                        layer="PDF-ANNOTATION",
                        quantity=round(room_total, 2),
                        unit="m2",
                        dimensions_note="Summed from PDF/OCR zone annotations",
                        confidence=0.82,
                        source=source,  # type: ignore[arg-type]
                    ).model_dump()
                )
        else:
            qty = float(matches[0])
            if qty > 0:
                pfx = {"wall": "W", "door": "D", "window": "WIN"}[cat]
                elements.append(
                    ExtractedElement(
                        element_id=f"{pfx}-001",
                        category=cat,  # type: ignore[arg-type]
                        subtype=sub,
                        layer="PDF-ANNOTATION",
                        quantity=round(qty, 2),
                        unit=unit,  # type: ignore[arg-type]
                        dimensions_note="Extracted from PDF/OCR callout",
                        confidence=0.82,
                        source=source,  # type: ignore[arg-type]
                    ).model_dump()
                )
    return elements


def run_sequential_vision_and_ocr(data: dict[str, Any]) -> dict[str, Any]:
    """Step 2: Run YOLOv11n -> VRAM flush -> tiled PaddleOCR(CPU) -> final VRAM flush."""
    images: list[str] = data.get("rendered_images", [])
    yolo_notes: list[str] = []
    ocr_lines: list[str] = []

    if data.get("run_vision") and images:
        yolo_notes = _run_yolo_sequential(images)
        raster_idxs = list(data.get("raster_page_indices") or [])
        if data.get("drawing_type") == "pdf_raster":
            ocr_targets = images
            use_tiling = True
        elif raster_idxs:
            # On mixed PDFs, run CPU OCR strictly on raster pages so clean vector pages aren't duplicated/garbled.
            ocr_targets = [images[i] for i in raster_idxs if 0 <= i < len(images)]
            use_tiling = True
        else:
            ocr_targets = images
            use_tiling = False
        ocr_lines = _run_tiled_paddleocr_cpu(ocr_targets, tile_enabled=use_tiling)

    # Strict hardware gate: flush CUDA cache before ANY Ollama invocation.
    vram_before_ollama = flush_cuda_cache(stage="intake_before_ollama")

    # Clean up temporary PNG renders to keep workspace tidy.
    for img in images:
        try:
            Path(img).unlink(missing_ok=True)
        except OSError:
            pass

    combined_notes = yolo_notes + ocr_lines
    joined_ocr = " | ".join(ocr_lines)
    if joined_ocr:
        ocr_u = joined_ocr.upper()
        if "UNKNOWN UNITS" in ocr_u or "MISSING" in ocr_u or "UNSCALED" in ocr_u:
            data["units_detected"] = "unknown"
            data["scale_verified"] = False
            msg = "OCR detected missing/unscaled unit annotation; human verification required."
            if msg not in data["warnings"]:
                data["warnings"].append(msg)
        elif data.get("units_detected") == "unknown" and ("METERS" in ocr_u or "M2" in ocr_u):
            data["units_detected"] = "m"
            data["scale_verified"] = True
            data["scale_source"] = "ocr_text"

    return {
        **data,
        "ocr_notes": combined_notes[:40],
        "vram_before_ollama": vram_before_ollama,
    }


INTAKE_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are a CAD-to-BOQ intake parser. Convert the provided deterministic geometry "
            "summary, PDF text, and OCR notes into a clean RawCADInventory JSON object. "
            "Rules:\n"
            "1. Keep ALL pre-extracted cpu_elements verbatim (exact element_id, category, quantity, unit).\n"
            "2. If cpu_elements is empty, extract architectural elements explicitly stated in pdf_text/ocr_notes.\n"
            "3. Never fabricate quantities for unscaled/ambiguous sketches.\n"
            "4. Never emit elements for sheet titles, headers, or non-billable labels (e.g., 'SHEET 2', 'ANNEX').\n"
            "5. Preserve units_detected='unknown' whenever the drawing lacks scale/unit info.",
        ),
        (
            "human",
            "INPUT PAYLOAD:\n{payload_json}\n\nReturn the structured RawCADInventory.",
        ),
    ]
)


def _canonicalize_llm_elements(elements: list[ExtractedElement], *, default_source: str) -> list[ExtractedElement]:
    """Normalize LLM-emitted element_ids (e.g., 'ZONE A' -> 'RM-001') and source tags for PDF/OCR."""
    prefix_map = {
        "wall": "W",
        "room": "RM",
        "flooring": "FLR",
        "ceiling": "CLG",
        "slab": "SLB",
        "door": "D",
        "window": "WIN",
        "fixture": "FIX",
        "other": "OTH",
    }
    canon_re = re.compile(r"^[A-Z]{1,4}-\d{3}$")
    counts: dict[str, int] = {}
    used: set[str] = set()
    out: list[ExtractedElement] = []
    for el in elements:
        eid = el.element_id.strip().upper()
        if not canon_re.match(eid) or eid in used:
            pfx = prefix_map.get(el.category, "EL")
            nxt = counts.get(pfx, 0) + 1
            while f"{pfx}-{nxt:03d}" in used:
                nxt += 1
            counts[pfx] = nxt
            eid = f"{pfx}-{nxt:03d}"
        used.add(eid)
        src = default_source if el.source == "dxf_vector" else el.source
        out.append(el.model_copy(update={"element_id": eid, "source": src}))
    return out


def _normalize_inventory(payload: dict[str, Any]) -> RawCADInventory:
    """Invoke qwen2.5:3b only for unstructured/PDF/raster/ambiguous drawings; preserve DXF ground truth."""
    candidates = [ScaleCandidate.model_validate(c) for c in payload.get("candidate_scale_ratios", [])]
    schedules = [ScheduleEntry.model_validate(s) for s in payload.get("schedule_entries", [])]
    raw_cpu_els = payload.get("cpu_elements", [])

    # Constitution Article I (Deterministic First, AI Second):
    # Skip redundant LLM normalization on verified DXF vector inventories (or >20 elements)
    # so qwen2.5:3b never mutates deterministic fields or overflows num_ctx=4096 (e.g., 122-element plans).
    skip_llm_intake = (
        payload.get("drawing_type") == "dxf"
        and bool(raw_cpu_els)
        and (payload.get("units_detected") != "unknown" or len(raw_cpu_els) > 20)
    )
    if skip_llm_intake:
        return RawCADInventory(
            file_path=payload["file_path"],
            drawing_type=payload["drawing_type"],
            units_detected=payload["units_detected"],
            scale_factor_to_m=payload["scale_factor_to_m"],
            elements=[ExtractedElement.model_validate(el) for el in raw_cpu_els],
            ocr_notes=payload.get("ocr_notes", [])[:30],
            warnings=payload.get("warnings", []),
            scale_verified=bool(payload.get("scale_verified", False)),
            scale_source=str(payload.get("scale_source", "header")),
            candidate_scale_ratios=candidates,
            schedule_entries=schedules,
        )

    compact_payload = {
        "file_path": payload["file_path"],
        "drawing_type": payload["drawing_type"],
        "units_detected": payload["units_detected"],
        "scale_factor_to_m": payload["scale_factor_to_m"],
        "cpu_elements": raw_cpu_els,
        "dxf_texts": payload.get("dxf_texts", [])[:15],
        "pdf_text": payload.get("pdf_text", "")[:1200],
        "ocr_notes": payload.get("ocr_notes", [])[:25],
        "warnings": payload.get("warnings", []),
    }

    inv: RawCADInventory | None = None
    try:
        llm = build_chat_ollama(temperature=0.0)
        chain = INTAKE_PROMPT | llm.with_structured_output(RawCADInventory, method="json_schema")
        result = chain.invoke({"payload_json": json.dumps(compact_payload, separators=(",", ":"))})
        if isinstance(result, RawCADInventory):
            inv = result
    except Exception as exc:
        logger.warning("qwen2.5:3b intake structured output failed, using deterministic fallback: %s", exc)
        payload["warnings"].append(f"LLM intake structured output fallback used: {type(exc).__name__}")

    if inv is None:
        cpu_els = [ExtractedElement.model_validate(el) for el in payload.get("cpu_elements", [])]
        if not cpu_els:
            text_blob = f"{payload.get('pdf_text', '')}\n{' '.join(payload.get('ocr_notes', []))}"
            src = "ocr" if payload.get("drawing_type") == "pdf_raster" else "pdf_vector"
            cpu_els = [
                ExtractedElement.model_validate(el)
                for el in _extract_elements_from_text_fallback(text_blob, source=src)
            ]
        inv = RawCADInventory(
            file_path=payload["file_path"],
            drawing_type=payload["drawing_type"],
            units_detected=payload["units_detected"],
            scale_factor_to_m=payload["scale_factor_to_m"],
            elements=cpu_els,
            ocr_notes=payload.get("ocr_notes", [])[:30],
            warnings=payload.get("warnings", []),
            scale_verified=bool(payload.get("scale_verified", False)),
            scale_source=str(payload.get("scale_source", "header")),
            candidate_scale_ratios=candidates,
            schedule_entries=schedules,
        )
    else:
        inv.file_path = payload["file_path"]
        inv.drawing_type = payload["drawing_type"]
        inv.scale_factor_to_m = payload["scale_factor_to_m"]
        inv.scale_verified = bool(payload.get("scale_verified", False))
        inv.scale_source = str(payload.get("scale_source", "header"))
        inv.candidate_scale_ratios = candidates
        inv.schedule_entries = schedules
        if payload["units_detected"] == "unknown":
            inv.units_detected = "unknown"
            if not payload.get("cpu_elements"):
                inv.elements = []
        if payload.get("cpu_elements"):
            inv.elements = [ExtractedElement.model_validate(el) for el in payload["cpu_elements"]]
        elif not inv.elements:
            text_blob = f"{payload.get('pdf_text', '')}\n{' '.join(payload.get('ocr_notes', []))}"
            src = "ocr" if payload.get("drawing_type") == "pdf_raster" else "pdf_vector"
            inv.elements = [
                ExtractedElement.model_validate(el)
                for el in _extract_elements_from_text_fallback(text_blob, source=src)
            ]
        elif inv.elements:
            src = "ocr" if payload.get("drawing_type") == "pdf_raster" else "pdf_vector"
            inv.elements = _canonicalize_llm_elements(inv.elements, default_source=src)
        for w in payload.get("warnings", []):
            if w not in inv.warnings:
                inv.warnings.append(w)
        if not inv.ocr_notes and payload.get("ocr_notes"):
            inv.ocr_notes = payload["ocr_notes"][:30]

    return inv


# Linear LangChain LCEL intake pipeline (exposed directly via LangServe /parse/playground).
intake_chain = (
    RunnableLambda(parse_geometry_cpu).with_config(run_name="parse_geometry_cpu")
    | RunnableLambda(run_sequential_vision_and_ocr).with_config(
        run_name="sequential_vision_and_ocr"
    )
    | RunnableLambda(_normalize_inventory).with_config(run_name="ollama_structured_inventory")
).with_types(input_type=IntakeRequest, output_type=RawCADInventory)
