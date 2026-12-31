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

import concurrent.futures
import json
import logging
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import ezdxf
import httpx
import pymupdf
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableLambda
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import polygonize, unary_union
from shapely.validation import make_valid

from gpu_guard import build_chat_ollama, flush_cuda_cache, get_vram_snapshot, safe_env_float, safe_env_int
from schemas import ExtractedElement, IntakeRequest, RawCADInventory, ScaleCandidate, ScheduleEntry
from state_store import list_layer_aliases, match_layer_alias

load_dotenv()
logger = logging.getLogger(__name__)

DEFAULT_WALL_HEIGHT_M = safe_env_float("DEFAULT_WALL_HEIGHT_M", 3.0, min_val=0.01)
DEFAULT_SNAP_TOLERANCE_MM = safe_env_float("DEFAULT_SNAP_TOLERANCE_MM", 3.0, min_val=0.0)
DEFAULT_MAX_PDF_PAGES = safe_env_int("MAX_PDF_PAGES", 10, min_val=1)
DEFAULT_OCR_TILE_DPI = safe_env_int("OCR_TILE_DPI", 250, min_val=150)
DEFAULT_PDF_TEXT_CHAR_BUDGET = safe_env_int("PDF_TEXT_CHAR_BUDGET", 8000, min_val=1000)
DEFAULT_OLLAMA_INTAKE_TIMEOUT_SEC = safe_env_float("OLLAMA_INTAKE_TIMEOUT_SEC", 120.0, min_val=0.05)
OCR_SUBPROCESS_TIMEOUT_SEC = safe_env_int("OCR_SUBPROCESS_TIMEOUT_SEC", 90, min_val=1)
OCR_MAX_IMAGE_DIM = safe_env_int("OCR_MAX_IMAGE_DIM", 2400, min_val=256)
DWG_CONVERT_TIMEOUT_SEC = safe_env_int("DWG_CONVERT_TIMEOUT_SEC", 30, min_val=1)
MAX_BLOCK_RECURSION_DEPTH = safe_env_int("MAX_BLOCK_RECURSION_DEPTH", 4, min_val=1)
MAX_EXPANDED_ENTITIES = safe_env_int("MAX_EXPANDED_ENTITIES", 5000, min_val=100)
MAX_EXTRACTED_ELEMENTS = safe_env_int("MAX_EXTRACTED_ELEMENTS", 250, min_val=1)
OPENING_MIN_DIM_M = 0.30
OPENING_MAX_DIM_M = 6.00
IS1200_MIN_DEDUCTION_M2 = 0.5  # IS 1200: ignore openings < 0.5 m2; deduct >= 0.5 m2 on plaster/paint.
_OCR_WORKER_PATH = Path(__file__).resolve().parent / "ocr_worker.py"
_LAST_OCR_WARNINGS: list[str] = []

_EXCLUDED_GEOM_TOKENS = ("-PATT", "_PATT", "ANNO", "TTLB", "NPLT", "HATCH")
_GEOM_ENTITY_TYPES = frozenset(
    {"LINE", "LWPOLYLINE", "POLYLINE", "ARC", "SPLINE", "CIRCLE", "ELLIPSE", "HATCH", "INSERT"}
)
HYBRID_RASTER_COVERAGE_THRESHOLD = 0.35
_WALL_LAYER_KEYWORDS = ("WALL", "PAREDE", "PAREDES", "MURO", "MUROS")
_ROOM_LAYER_KEYWORDS = ("ROOM", "FLR", "FLOOR", "PISO", "PISOS", "APISO", "SUELO")
_CEIL_LAYER_KEYWORDS = ("CEIL", "ATETO", "TETO", "TECHO", "FORRO")
_DOOR_LAYER_KEYWORDS = ("DOOR", "ABERTURA", "ABERTURAS", "PUERTA", "PORTA")
_WIN_LAYER_KEYWORDS = ("WIN", "GLAZ", "JANELA", "VENTANA")

_NON_BILLABLE_ANNOTATION_LAYER_TOKENS = frozenset(
    {
        "DIM",
        "DIMS",
        "DIMENSION",
        "DIMENSIONS",
        "TEXT",
        "TXT",
        "HATCH",
        "DEFPOINTS",
        "TITLE",
        "TTLB",
        "BORDER",
        "ANNO",
        "ANOT",
        "ANNOTATION",
        "NPLT",
        "GRID",
        "NOTES",
        "NOTE",
        "LEVELARROWS",
        "SYMBOL",
        "PATT",
    }
)
_NON_BILLABLE_FURNITURE_LAYER_TOKENS = frozenset(
    {"FURN", "FURNITURE", "DECOR", "LANDSCAPE", "VEH", "VEHICLE"}
)
_NON_BILLABLE_BLOCK_TOKENS = frozenset(
    {
        "TITLE",
        "BORDER",
        "NOTES",
        "NORTH",
        "ARROW",
        "SCALEBAR",
        "BED",
        "SOFA",
        "CHAIR",
        "TABLE",
        "DINING",
        "DESK",
        "GYM",
        "TREADMILL",
        "HOB",
        "CAR",
        "TREE",
        "PLANT",
        "PERSON",
        "LOGO",
    }
)


# Feature 011 (N-H3): exact-token architectural evidence beats soft annotation
# tokens (GRID/NOTES/SYMBOL/DIM/...); hard tokens never yield. HATCH is special:
# a HATCH entity on a ROOM layer is room area, but pattern lines/INSERTs on a
# HATCH layer (e.g. "wall-hatch") are drafting pattern, not billable geometry.
_ARCHITECTURAL_LAYER_TOKENS = frozenset(
    {
        "WALL", "WALLS", "DOOR", "DOORS", "ROOM", "ROOMS", "CEIL", "CEILING",
        "FLOOR", "FLR", "GLAZ", "GLAZING", "WIN", "WINDOW", "WINDOWS",
        "PAREDE", "PAREDES", "MURO", "MUROS", "PUERTA", "PORTA", "ABERTURA",
        "ABERTURAS", "JANELA", "VENTANA", "PISO", "PISOS", "APISO", "SUELO",
        "TETO", "ATETO", "TECHO", "FORRO",
    }
)
_HARD_NON_BILLABLE_LAYER_TOKENS = frozenset(
    {"DEFPOINTS", "NPLT", "TTLB", "TITLE", "BORDER", "ANNO", "ANOT", "ANNOTATION", "PATT"}
)
_SOFT_NON_BILLABLE_LAYER_TOKENS = frozenset(
    _NON_BILLABLE_ANNOTATION_LAYER_TOKENS - _HARD_NON_BILLABLE_LAYER_TOKENS - {"HATCH"}
)
_ARCH_LAYER_SUBSTRINGS = (
    _WALL_LAYER_KEYWORDS + _ROOM_LAYER_KEYWORDS + _CEIL_LAYER_KEYWORDS
    + _DOOR_LAYER_KEYWORDS + ("GLAZ", "WINDOW", "CEILING")
)
# Entity types handled outside _process_entity geometry branches (scale/schedules/text).
_HANDLED_ELSEWHERE_ENTITY_TYPES = frozenset(
    {"TEXT", "MTEXT", "DIMENSION", "ACAD_TABLE", "TABLE", "ATTRIB", "ATTDEF", "VERTEX", "SEQEND"}
)


def _is_excluded_geom_layer(layer_u: str) -> bool:
    if layer_u == "DEFPOINTS":
        return True
    if any(tok in layer_u for tok in ("ANNO", "TTLB", "NPLT", "-PATT", "_PATT")):
        return True
    # A-ROOM-HATCH / A-WALL-HATCH carry architectural evidence; the HATCH token
    # alone must not exclude them (pattern-line filtering is entity-aware).
    if "HATCH" in layer_u and not any(k in layer_u for k in _ARCH_LAYER_SUBSTRINGS):
        return True
    return False


def _is_wall_layer(layer_u: str) -> bool:
    return not _is_excluded_geom_layer(layer_u) and any(k in layer_u for k in _WALL_LAYER_KEYWORDS)


def _is_room_layer(layer_u: str) -> bool:
    return not _is_excluded_geom_layer(layer_u) and any(k in layer_u for k in _ROOM_LAYER_KEYWORDS)


def _is_ceil_layer(layer_u: str) -> bool:
    return not _is_excluded_geom_layer(layer_u) and any(k in layer_u for k in _CEIL_LAYER_KEYWORDS)


def _is_door_layer(layer_u: str) -> bool:
    return not _is_excluded_geom_layer(layer_u) and any(k in layer_u for k in _DOOR_LAYER_KEYWORDS)


def _is_glazing_layer(layer_u: str) -> bool:
    return not _is_excluded_geom_layer(layer_u) and "GLAZ" in layer_u


def _bulge_arc_length(p1: tuple[float, float], p2: tuple[float, float], bulge: float) -> float:
    """Exact arc length for a DXF LWPOLYLINE segment with curvature bulge b."""
    chord = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
    if chord <= 1e-9 or abs(bulge) <= 1e-6:
        return chord
    theta = 4.0 * math.atan(abs(bulge))
    denom = 2.0 * math.sin(theta / 2.0)
    if denom <= 1e-9:
        return chord
    return chord * theta / denom


def _arc_entity_length(ent: Any, scale: float) -> tuple[float, float, float]:
    """Return (arc_length_m, radius_m, delta_deg) for a DXF ARC entity."""
    radius_m = float(ent.dxf.radius) * scale
    start_deg = float(ent.dxf.start_angle)
    end_deg = float(ent.dxf.end_angle)
    delta_deg = (end_deg - start_deg) % 360.0
    if delta_deg <= 1e-6:
        delta_deg = 360.0
    return radius_m * math.radians(delta_deg), radius_m, delta_deg


def _collapse_double_line_walls(
    segments: list[tuple[tuple[float, float], tuple[float, float], str, str]],
    *,
    angle_tol_deg: float = 3.0,
    min_sep_m: float = 0.05,
    max_sep_m: float = 0.25,
    min_overlap_m: float = 0.30,
    warnings_out: list[str] | None = None,
) -> tuple[list[tuple[tuple[float, float], tuple[float, float], str, str]], int, float]:
    """Collapse parallel double-line wall pairs into single centerlines, keeping overhangs > 0.05m.

    Feature 010 (H3 / C3 Option A):
      - Default max_sep_m=0.25 m (distinct parallel walls >= 0.30 m apart never collapse).
      - Tighter parallelism tolerance (<= 0.05 m offset drift).
      - Pre-detects ambiguous >=3-track overlapping parallel clusters and skips collapsing them
        (emitting WALL_COLLAPSE_REVIEW).
      - Picks nearest valid opposite-face neighbor (not greedy first break).
      - Strict non-chaining: synthetic merged centerlines (merged=True) never pair again, while
        unmerged original overhangs (merged=False) remain eligible for disjoint collinear opposite faces.
      - Emits WALL_COLLAPSE_REVIEW if total saved_fraction > 0.50.

    Returns (merged_segments, pair_count, saved_length_m).
    """
    if len(segments) < 2:
        return segments, 0, 0.0

    cos_tol = math.cos(math.radians(angle_tol_deg))
    raw_total_len = sum(math.hypot(p2[0] - p1[0], p2[1] - p1[1]) for p1, p2, _, _ in segments)
    by_subtype: dict[str, list[tuple[tuple[float, float], tuple[float, float], str, str]]] = {}
    for seg in segments:
        by_subtype.setdefault(seg[2], []).append(seg)

    output: list[tuple[tuple[float, float], tuple[float, float], str, str]] = []
    total_pairs = 0
    total_saved = 0.0
    ambiguous_seg_count = 0

    def _pair_geom(
        seg_a: tuple[tuple[float, float], tuple[float, float], str, str],
        seg_b: tuple[tuple[float, float], tuple[float, float], str, str],
    ) -> tuple[float, float, float, float, float, float, float, float, float] | None:
        p1, p2, _, _ = seg_a
        q1, q2, _, _ = seg_b
        dx1, dy1 = p2[0] - p1[0], p2[1] - p1[1]
        len1 = math.hypot(dx1, dy1)
        dx2, dy2 = q2[0] - q1[0], q2[1] - q1[1]
        len2 = math.hypot(dx2, dy2)
        if len1 < 0.05 or len2 < 0.05:
            return None
        dot = (dx1 * dx2 + dy1 * dy2) / (len1 * len2)
        if abs(dot) < cos_tol:
            return None
        ux, uy = dx1 / len1, dy1 / len1
        nx, ny = -uy, ux
        d_q1 = (q1[0] - p1[0]) * nx + (q1[1] - p1[1]) * ny
        d_q2 = (q2[0] - p1[0]) * nx + (q2[1] - p1[1]) * ny
        d_perp = 0.5 * (abs(d_q1) + abs(d_q2))
        if not (min_sep_m <= d_perp <= max_sep_m):
            return None
        if abs(d_q1 - d_q2) > 0.05:
            return None
        signed_perp = 0.5 * (d_q1 + d_q2)
        t_q1 = (q1[0] - p1[0]) * ux + (q1[1] - p1[1]) * uy
        t_q2 = (q2[0] - p1[0]) * ux + (q2[1] - p1[1]) * uy
        tb0, tb1 = (t_q1, t_q2) if t_q1 <= t_q2 else (t_q2, t_q1)
        ov0 = max(0.0, tb0)
        ov1 = min(len1, tb1)
        ov_len = ov1 - ov0
        req_ov = max(min_overlap_m, 0.50 * min(len1, len2))
        if ov_len < req_ov:
            return None
        return (ov0, ov1, signed_perp, len1, tb0, tb1, ov_len, len2, d_perp)

    for _subtype, group in by_subtype.items():
        # Step A: Detect ambiguous >=3-track overlapping parallel clusters on initial segments.
        n_grp = len(group)
        neighbors: dict[int, list[tuple[int, float, float, float]]] = {i: [] for i in range(n_grp)}
        for i in range(n_grp):
            for j in range(i + 1, n_grp):
                info = _pair_geom(group[i], group[j])
                if info is not None:
                    ov0, ov1, _, len1_v, _, _, _, _, d_perp = info
                    neighbors[i].append((j, ov0, ov1, d_perp))
                    info_rev = _pair_geom(group[j], group[i])
                    if info_rev is not None:
                        neighbors[j].append((i, info_rev[0], info_rev[1], d_perp))

        ambiguous_seeds: set[int] = set()
        for i in range(n_grp):
            nbs = neighbors[i]
            if len(nbs) < 2:
                continue
            for a_idx in range(len(nbs)):
                j1, a0, a1, _ = nbs[a_idx]
                for b_idx in range(a_idx + 1, len(nbs)):
                    j2, b0, b1, _ = nbs[b_idx]
                    # Two distinct parallel neighbors overlapping the SAME span on segment i => >=3 tracks.
                    if min(a1, b1) - max(a0, b0) >= min_overlap_m:
                        ambiguous_seeds.update({i, j1, j2})

        ambiguous_set: set[int] = set(ambiguous_seeds)
        if ambiguous_seeds:
            stack = list(ambiguous_seeds)
            while stack:
                cur = stack.pop()
                for nb_j, _, _, _ in neighbors[cur]:
                    if nb_j not in ambiguous_set:
                        # Only pull into ambiguous cluster if it overlaps an already-ambiguous neighbor span.
                        amb_ov = False
                        for x_nb, x0, x1, _ in neighbors[cur]:
                            if x_nb == nb_j:
                                for y_nb, y0, y1, _ in neighbors[cur]:
                                    if y_nb != nb_j and y_nb in ambiguous_set:
                                        if min(x1, y1) - max(x0, y0) >= min_overlap_m:
                                            amb_ov = True
                                            break
                            if amb_ov:
                                break
                        if amb_ov:
                            ambiguous_set.add(nb_j)
                            stack.append(nb_j)

        if ambiguous_set:
            ambiguous_seg_count += len(ambiguous_set)
            for idx in sorted(ambiguous_set):
                output.append(group[idx])

        # Step B: Strict 1-to-1 nearest-neighbor non-chaining pairing on remaining eligible segments.
        # Tuple: (p1, p2, sub, layer, is_merged_centerline)
        active: list[tuple[tuple[float, float], tuple[float, float], str, str, bool]] = [
            (*group[idx], False) for idx in range(n_grp) if idx not in ambiguous_set
        ]
        changed = True
        passes = 0
        while changed and passes < 6:
            changed = False
            passes += 1
            used: set[int] = set()
            next_active: list[tuple[tuple[float, float], tuple[float, float], str, str, bool]] = []
            for i in range(len(active)):
                if i in used:
                    continue
                p1, p2, sub_i, layer_i, merged_i = active[i]
                if merged_i:
                    used.add(i)
                    next_active.append(active[i])
                    continue
                dx1, dy1 = p2[0] - p1[0], p2[1] - p1[1]
                len1 = math.hypot(dx1, dy1)
                if len1 < 0.05:
                    used.add(i)
                    continue
                ux, uy = dx1 / len1, dy1 / len1
                nx, ny = -uy, ux

                best_j = -1
                best_key: tuple[float, float, int] | None = None
                best_info: tuple[float, float, float, float, float, float, float, float, float] | None = None
                for j in range(i + 1, len(active)):
                    if j in used or active[j][4]:
                        continue
                    info = _pair_geom((p1, p2, sub_i, layer_i), active[j][:4])
                    if info is None:
                        continue
                    d_perp = info[8]
                    ov_len = info[6]
                    cand_key = (round(d_perp, 6), -round(ov_len, 6), j)
                    if best_key is None or cand_key < best_key:
                        best_key = cand_key
                        best_j = j
                        best_info = info

                if best_j >= 0 and best_info is not None:
                    ov0, ov1, signed_perp, len1_v, tb0, tb1, ov_len, _, _ = best_info
                    used.add(i)
                    used.add(best_j)
                    total_pairs += 1
                    total_saved += ov_len
                    changed = True

                    # Synthetic merged centerline: merged=True so it CANNOT chain in subsequent passes.
                    mid_off = 0.5 * signed_perp
                    cx0 = p1[0] + ux * ov0 + nx * mid_off
                    cy0 = p1[1] + uy * ov0 + ny * mid_off
                    cx1 = p1[0] + ux * ov1 + nx * mid_off
                    cy1 = p1[1] + uy * ov1 + ny * mid_off
                    next_active.append(((cx0, cy0), (cx1, cy1), sub_i, layer_i, True))

                    # Unmerged original overhangs (> 0.05 m) remain merged=False for disjoint opposite faces.
                    if ov0 > 0.05:
                        next_active.append((p1, (p1[0] + ux * ov0, p1[1] + uy * ov0), sub_i, layer_i, False))
                    if len1_v - ov1 > 0.05:
                        next_active.append(((p1[0] + ux * ov1, p1[1] + uy * ov1), p2, sub_i, layer_i, False))

                    q_start = (p1[0] + ux * tb0 + nx * signed_perp, p1[1] + uy * tb0 + ny * signed_perp)
                    q_ov0 = (p1[0] + ux * ov0 + nx * signed_perp, p1[1] + uy * ov0 + ny * signed_perp)
                    q_ov1 = (p1[0] + ux * ov1 + nx * signed_perp, p1[1] + uy * ov1 + ny * signed_perp)
                    q_end = (p1[0] + ux * tb1 + nx * signed_perp, p1[1] + uy * tb1 + ny * signed_perp)
                    if ov0 - tb0 > 0.05:
                        next_active.append((q_start, q_ov0, sub_i, active[best_j][3], False))
                    if tb1 - ov1 > 0.05:
                        next_active.append((q_ov1, q_end, sub_i, active[best_j][3], False))
                else:
                    used.add(i)
                    next_active.append(active[i])
            active = next_active
        output.extend(seg[:4] for seg in active)

    if warnings_out is not None:
        if ambiguous_seg_count > 0:
            warnings_out.append(
                f"WALL_COLLAPSE_REVIEW: skipped {ambiguous_seg_count} segment(s) in ambiguous "
                ">=3-line parallel wall cluster(s) to prevent false collapse."
            )
        saved_fraction = total_saved / max(raw_total_len, 1e-9)
        if saved_fraction > 0.50:
            warnings_out.append(
                f"WALL_COLLAPSE_REVIEW: double-line wall collapse reduced total wall length by "
                f"{saved_fraction * 100:.1f}% (>50%); verify wall quantities manually."
            )

    return output, total_pairs, round(total_saved, 4)


def _extract_closed_wall_prism_centerline(
    pts: list[tuple[float, float]],
    *,
    min_thick_m: float = 0.05,
    max_thick_m: float = 0.60,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """If a closed LWPOLYLINE forms a thin wall prism, return its single centerline segment."""
    if len(pts) < 3:
        return None
    poly = Polygon(pts)
    if not poly.is_valid:
        poly = make_valid(poly)
    if poly.area <= 1e-4:
        return None
    mrr = poly.minimum_rotated_rectangle
    if not hasattr(mrr, "exterior"):
        return None
    coords = list(mrr.exterior.coords)[:4]
    if len(coords) < 4:
        return None
    e0 = math.hypot(coords[1][0] - coords[0][0], coords[1][1] - coords[0][1])
    e1 = math.hypot(coords[2][0] - coords[1][0], coords[2][1] - coords[1][1])
    w_min, l_max = min(e0, e1), max(e0, e1)
    if not (min_thick_m <= w_min <= max_thick_m and l_max >= w_min):
        return None
    if e0 <= e1:
        # Short edges are (0-1) and (2-3)
        m_a = ((coords[0][0] + coords[1][0]) * 0.5, (coords[0][1] + coords[1][1]) * 0.5)
        m_b = ((coords[2][0] + coords[3][0]) * 0.5, (coords[2][1] + coords[3][1]) * 0.5)
    else:
        # Short edges are (1-2) and (3-0)
        m_a = ((coords[1][0] + coords[2][0]) * 0.5, (coords[1][1] + coords[2][1]) * 0.5)
        m_b = ((coords[3][0] + coords[0][0]) * 0.5, (coords[3][1] + coords[0][1]) * 0.5)
    return (m_a, m_b)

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


_DOOR_TOKENS = {"DOOR", "DOORS", "PUERTA", "PORTA", "ABERTURA", "ABERTURAS"}
_WIN_TOKENS = {"WIN", "WINDOW", "WINDOWS", "GLAZ", "JANELA", "VENTANA"}


def _tokenize_cad_name(text: str) -> set[str]:
    """Split block/layer names on separators, CamelCase, and alpha/digit boundaries into uppercase tokens."""
    if not text:
        return set()
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(text))
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    s = re.sub(r"([A-Za-z])(\d)", r"\1 \2", s)
    s = re.sub(r"(\d)([A-Za-z])", r"\1 \2", s)
    return set(re.findall(r"[A-Z0-9]+", s.upper()))


def _has_architectural_evidence(layer: str, block_name: str | None = None) -> bool:
    """Exact-token architectural evidence from layer and/or block name (011/N-H3)."""
    if _tokenize_cad_name(layer) & _ARCHITECTURAL_LAYER_TOKENS:
        return True
    if block_name:
        block_tokens = _tokenize_cad_name(block_name)
        if block_tokens & _ARCHITECTURAL_LAYER_TOKENS:
            return True
        # Fixture blocks (sink/WC/LED) are billable even on annotation layers.
        if block_tokens & {"WC", "BASIN", "SINK", "LED"}:
            return True
    return False


def _is_hard_excluded_geometry(layer: str, etype: str) -> bool:
    """Hard non-billable layer for a geometry entity; soft tokens handled separately."""
    layer_u = layer.upper()
    tokens = _tokenize_cad_name(layer)
    if layer_u == "DEFPOINTS" or any(t in layer_u for t in ("ANNO", "TTLB", "NPLT", "-PATT", "_PATT")):
        return True
    hard = tokens & _HARD_NON_BILLABLE_LAYER_TOKENS
    if hard:
        # TITLE/BORDER INSERTs keep the historical NON_BILLABLE_INSERTS bucket.
        if etype == "INSERT" and hard <= {"TITLE", "BORDER"}:
            return False
        return True
    if "HATCH" in tokens:
        if etype != "HATCH":
            return True  # hatch-pattern lines/INSERTs, incl. "wall-hatch"
        # HATCH allow-through is room/ceiling only: a wall-fill hatch
        # (A-WALL-HATCH) is drafting pattern, not an unhandled drop.
        room_ceil_tokens = {
            "ROOM", "ROOMS", "FLR", "FLOOR", "PISO", "PISOS", "APISO", "SUELO",
            "CEIL", "CEILING", "ATETO", "TETO", "TECHO", "FORRO",
        }
        return not (tokens & room_ceil_tokens)
    return False


def _infer_block_meta(block_name: str, layer: str) -> tuple[str, str]:
    tokens = _tokenize_cad_name(block_name) | _tokenize_cad_name(layer)
    # Evaluate fixture tokens before door modifiers so e.g. FIX-LED-PNL -> fixture/led_panel_18w.
    if "WC" in tokens:
        return "fixture", "wc_wall_hung"
    if "BASIN" in tokens:
        return "fixture", "wash_basin"
    if "SINK" in tokens:
        return "fixture", "kitchen_sink_ss"
    if "LED" in tokens:
        return "fixture", "led_panel_18w"
    # Door modifiers require an explicit door token so e.g. DOMAIN_MARKER never matches door.
    if tokens & _DOOR_TOKENS:
        if {"GLS", "GLASS"} & tokens:
            return "door", "glass_door_1200mm"
        if "FIRE" in tokens:
            return "door", "fire_door_900mm"
        if {"PNL", "MAIN"} & tokens:
            return "door", "teak_panel_door_1000mm"
        return "door", "flush_door_900mm"
    if "UPVC" in tokens:
        return "window", "upvc_dgu_1500mm"
    if "FIX" in tokens and (tokens & _WIN_TOKENS):
        return "window", "fixed_ventilator_900mm"
    if tokens & _WIN_TOKENS:
        return "window", "aluminum_sliding_1200mm"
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


def _extract_polygon_parts(geom: Any, min_area: float = 0.05) -> list[Polygon]:
    """Extract valid Polygon components above min_area from any Shapely geometry."""
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom] if geom.area > min_area else []
    if hasattr(geom, "geoms"):
        parts: list[Polygon] = []
        for g in geom.geoms:
            parts.extend(_extract_polygon_parts(g, min_area=min_area))
        return parts
    return []


def _compute_net_room_groups(
    explicit_rooms: list[tuple[str, list[tuple[float, float]], str, str, str]],
) -> tuple[list[tuple[str, str, str, float, list[str]]], list[str]]:
    """Repair invalid rooms, subtract inner holes, deduplicate overlaps via unary_union, and preserve aliases.

    Returns (groups, warnings) where each group is (category, subtype, primary_layer, area_m2, provenances).
    """
    warnings: list[str] = []
    valid_entries: list[tuple[Polygon, str, str, str, str]] = []
    for layer, pts, cat, sub, prov in explicit_rooms:
        if len(pts) < 3:
            continue
        poly = Polygon(pts)
        if not poly.is_valid:
            poly = make_valid(poly)
            warnings.append(f"Repaired self-intersecting/invalid room polygon on layer '{layer}'.")
        for part in _extract_polygon_parts(poly, min_area=0.05):
            valid_entries.append((part, layer, cat, sub, prov))

    if not valid_entries:
        return [], warnings

    # Sort descending by area so outer rooms enclose strictly smaller inner courtyard/shaft holes.
    ordered = sorted(valid_entries, key=lambda item: item[0].area, reverse=True)
    consumed_as_hole: set[int] = set()
    hole_subtracted = 0
    net_entries: list[tuple[Polygon, str, str, str, str]] = []

    for i, (outer_poly, layer_i, cat_i, sub_i, prov_i) in enumerate(ordered):
        if i in consumed_as_hole:
            continue
        cur = outer_poly
        for j in range(i + 1, len(ordered)):
            if j in consumed_as_hole:
                continue
            inner_poly = ordered[j][0]
            # Strictly smaller area guard keeps identical duplicate polygons from cancelling to 0.
            if outer_poly.covers(inner_poly) and inner_poly.area < outer_poly.area * 0.999:
                diff = cur.difference(inner_poly)
                cur = diff if diff.is_valid else make_valid(diff)
                consumed_as_hole.add(j)
                hole_subtracted += 1
        for part in _extract_polygon_parts(cur, min_area=0.05):
            net_entries.append((part, layer_i, cat_i, sub_i, prov_i))

    if hole_subtracted > 0:
        warnings.append(
            f"ROOM_HOLE_SUBTRACTED: subtracted {hole_subtracted} inner courtyard/shaft hole polygon(s)."
        )

    # Group net polygons by (category, subtype) to preserve firm-alias subtypes.
    groups_map: dict[tuple[str, str], dict[str, Any]] = {}
    for poly, layer, cat, sub, prov in net_entries:
        key = (cat, sub)
        if key not in groups_map:
            groups_map[key] = {"polys": [], "layers": [], "provs": []}
        groups_map[key]["polys"].append(poly)
        if layer not in groups_map[key]["layers"]:
            groups_map[key]["layers"].append(layer)
        if prov and prov not in groups_map[key]["provs"]:
            groups_map[key]["provs"].append(prov)

    claimed_union: Any = None
    overlap_deduped = False
    results: list[tuple[str, str, str, float, list[str]]] = []
    for (cat, sub), info in groups_map.items():
        raw_sum = sum(p.area for p in info["polys"])
        merged = unary_union(info["polys"])
        if not merged.is_valid:
            merged = make_valid(merged)
        if raw_sum - merged.area > 0.05:
            overlap_deduped = True
        if claimed_union is not None and not merged.is_empty:
            prev_area = merged.area
            merged = merged.difference(claimed_union)
            if not merged.is_valid:
                merged = make_valid(merged)
            if prev_area - merged.area > 0.05:
                overlap_deduped = True
        if merged.area > 0.05:
            claimed_union = merged if claimed_union is None else unary_union([claimed_union, merged])
            results.append((cat, sub, info["layers"][0], float(merged.area), info["provs"]))

    if overlap_deduped:
        warnings.append(
            "ROOM_OVERLAP_DEDUPLICATED: merged overlapping/duplicate room polygons via Shapely unary_union."
        )

    return results, warnings


def _polygonize_rooms_cpu(
    snapped_walls: list[tuple[tuple[float, float], tuple[float, float], str, str]],
    explicit_rooms: list[tuple[str, list[tuple[float, float]]]],
) -> tuple[list[tuple[str, float]], list[str]]:
    """Measure explicit room polygons (repaired via make_valid) or polygonize snapped walls."""
    warnings: list[str] = []
    room_areas: list[tuple[str, float]] = []

    if explicit_rooms:
        wrapped = [(layer, pts, "room", "vitrified_tile_flooring", "") for layer, pts in explicit_rooms]
        groups, g_warnings = _compute_net_room_groups(wrapped)
        warnings.extend(g_warnings)
        for _cat, _sub, primary_layer, area, _provs in groups:
            room_areas.append((primary_layer, area))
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


def _standard_unit_for_ratio(ratio: float) -> tuple[str, float] | None:
    """Standard unit within 1% of ratio, else None (011/N-H1 + verifier repair).

    A consensus 1-5% off a standard unit is only *provisional* evidence --
    snapping it to the standard would silently mis-scale every quantity by
    up to 5% -- so it returns None and the caller escalates to human review
    unless a known header corroborates it.
    """
    if ratio <= 0 or not math.isfinite(ratio):
        return None
    best_name, best_val = min(_UNIT_RATIO_TO_M, key=lambda kv: abs(ratio - kv[1]) / max(kv[1], 1e-9))
    if abs(ratio - best_val) / max(best_val, 1e-9) <= 0.01:
        return best_name, best_val
    return None


def _parse_dim_text_to_meters(
    text: str,
    default_unit_ratio: float,
    *,
    header_units_known: bool = True,
) -> float | None:
    if not text:
        return None
    raw_cleaned = text.strip()
    if not raw_cleaned or raw_cleaned == "<>":
        return None
    # Feature 010 (#7): Reject radial, diameter, and angular DIMENSION text BEFORE stripping %%c/%%d.
    if re.search(r"(?:%%[cd]|[Ø∅Φ°]|\b(?:DIA|DEG)\b|^\s*R\s*\d)", raw_cleaned, flags=re.IGNORECASE):
        return None
    # Strip DXF formatting codes like \A1;, {\H0.8x;...}, %%p
    cleaned = re.sub(r"\\[A-Za-z0-9.]+;", "", raw_cleaned)
    cleaned = cleaned.replace("{", "").replace("}", "")
    if re.search(r"(?:%%[cd]|[Ø∅Φ°]|\b(?:DIA|DEG)\b|^\s*R\s*\d)", cleaned, flags=re.IGNORECASE):
        return None
    cleaned = re.sub(r"%%p", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned or cleaned == "<>":
        return None
    # Locked C2: skip all parametric constraint expressions containing '='.
    if "=" in cleaned:
        return None
    # Skip count/multiplier callouts like "2 x 3000mm" or "4x900mm".
    if re.match(r"^\s*\d+(?:\.\d+)?\s*[xX×]\s*\d+", cleaned):
        return None

    # 1. Compound feet-inches (e.g., 10'-6", 50'-0", 10'-6 1/2")
    m_ftin = re.match(
        r"^\s*(\d+(?:\.\d+)?)\s*'\s*[-]?\s*(\d+(?:\.\d+)?)(?:\s+(\d+)\s*/\s*(\d+))?\s*\"?\s*$",
        cleaned,
    )
    if m_ftin:
        feet = float(m_ftin.group(1))
        inches = float(m_ftin.group(2))
        if m_ftin.group(3) and m_ftin.group(4):
            denom = float(m_ftin.group(4))
            if denom > 0:
                inches += float(m_ftin.group(3)) / denom
        total_m = (feet * 12.0 + inches) * 0.0254
        return total_m if total_m > 0 else None

    # 2. Strip thousands commas between digits (e.g., "12,500 mm" -> "12500 mm")
    cleaned = re.sub(r"(?<=\d),(?=\d{3}\b)", "", cleaned)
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
    # Feature 010 (#7): Do NOT silently 1000x rescale unlabeled numbers on metre drawings,
    # and ignore unlabeled numbers when header units are unknown.
    if not header_units_known:
        return None
    return val * default_unit_ratio


def _verify_dxf_scale(
    msp: Any,
    header_units: str,
    header_scale: float,
    doc: ezdxf.document.Drawing | None = None,
) -> tuple[str, float, bool, str, list[ScaleCandidate], list[str]]:
    """Cross-verify DXF $INSUNITS against DIMENSION text values vs. geometric spans (w/ DIMLFAC & consensus)."""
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

    header_lfac = 1.0
    if doc is not None:
        try:
            hl = float(doc.header.get("$DIMLFAC", 1.0) or 1.0)
            if abs(hl) > 1e-6:
                header_lfac = abs(hl)
        except Exception:
            header_lfac = 1.0

    dim_ratios: list[float] = []
    seen_dim_keys: set[tuple[Any, ...]] = set()
    duplicate_dims = 0
    for ent in msp.query("DIMENSION"):
        try:
            # Feature 010 (#7): Only consider linear (0) and aligned (1) DIMENSION entities.
            dim_kind = int(getattr(ent.dxf, "dimtype", 0) or 0) & 7
            if dim_kind not in {0, 1}:
                continue
            dim_layer_u = str(ent.dxf.layer).upper()
            # Locked C2: skip AutoCAD parametric constraint dimensions layer.
            if "ADSK_CONSTRAINTS" in dim_layer_u:
                continue
            dtext = str(ent.dxf.text or "").strip()
            # Feature 011 (N-H1): projected measurement, never Euclidean defpoint
            # distance. A horizontal dim (0,0)->(3000,4000) measures 3000, not
            # 5000; an aligned dim measures 5000 and its non-standard ratio is
            # rejected below instead of poisoning scale_verified.
            try:
                raw_span = abs(float(ent.get_measurement() or 0.0))
            except Exception:
                continue
            if raw_span <= 1e-6 or not math.isfinite(raw_span):
                continue
            # Exact copies of one dimension are one piece of evidence, not a
            # consensus: dedupe on text/type/defpoints/measurement.
            def _pt_key(attr: str, _ent=ent) -> tuple[float, float] | None:
                pt = getattr(_ent.dxf, attr, None)
                return (round(float(pt.x), 6), round(float(pt.y), 6)) if pt is not None else None

            dim_key = (
                dtext, dim_kind, _pt_key("defpoint"), _pt_key("defpoint2"),
                _pt_key("defpoint3"), round(raw_span, 6),
            )
            if dim_key in seen_dim_keys:
                duplicate_dims += 1
                continue
            seen_dim_keys.add(dim_key)
            try:
                ent_lfac = float(ent.get_dxf_attrib("dimlfac", header_lfac) or header_lfac)
                dimlfac = abs(ent_lfac) if abs(ent_lfac) > 1e-6 else header_lfac
            except Exception:
                dimlfac = header_lfac
            geom_span = raw_span * dimlfac
            if geom_span <= 1e-6:
                continue
            meters_val = _parse_dim_text_to_meters(
                dtext, header_scale, header_units_known=(header_units != "unknown")
            )
            if meters_val is None or meters_val <= 0:
                continue
            ratio = meters_val / geom_span
            dim_ratios.append(ratio)
            candidates.append(
                ScaleCandidate(
                    source="dxf_dimension",
                    ratio_to_m=round(ratio, 6),
                    confidence=0.90,
                    evidence=(
                        f"DIMENSION='{dtext}' over {geom_span:.3f} drawing units "
                        f"(dimlfac={dimlfac:.3f}) -> {ratio:.6f} m/unit"
                    ),
                )
            )
        except Exception:
            continue

    if duplicate_dims:
        warnings.append(
            f"SCALE_DIM_DUPLICATES_IGNORED: ignored {duplicate_dims} exact duplicate DIMENSION "
            "entit(ies); copies do not form a consensus."
        )
    if not dim_ratios:
        return header_units, header_scale, (header_units != "unknown"), "header", candidates, warnings

    if len(dim_ratios) == 1:
        r0 = dim_ratios[0]
        if header_units == "unknown" or (
            header_scale > 0 and abs(r0 - header_scale) / max(header_scale, 1e-9) > 0.10
        ):
            # Feature 010 (#7): Require >= 2 agreeing linear DIMENSIONs to verify unknown units or override $INSUNITS.
            warnings.append(
                f"SCALE_PROVISIONAL_SINGLE_DIM: single linear DIMENSION (ratio={r0:.6f}) cannot "
                f"verify/override $INSUNITS={header_units} without >= 2 agreeing linear dimensions; "
                "escalating to SCALE_UNKNOWN_REVIEW."
            )
            return "unknown", header_scale, False, "provisional_single_dim", candidates, warnings
        return header_units, header_scale, True, "header", candidates, warnings

    if len(dim_ratios) == 2:
        med = statistics.median(dim_ratios)
        max_spread = max(abs(r - med) / max(med, 1e-9) for r in dim_ratios)
        if max_spread > 0.05:
            warnings.append(
                f"SCALE_CONFLICT: DIMENSION ratios diverge by {max_spread * 100:.1f}% (>5%); escalating to human review."
            )
            return "unknown", header_scale, False, "conflict", candidates, warnings
        consensus = med
    else:
        med = statistics.median(dim_ratios)
        inliers = [r for r in dim_ratios if abs(r - med) / max(med, 1e-9) <= 0.05]
        inlier_frac = len(inliers) / float(len(dim_ratios))
        if len(inliers) < 2 or inlier_frac < 0.60:
            max_spread = max(abs(r - med) / max(med, 1e-9) for r in dim_ratios)
            warnings.append(
                f"SCALE_CONFLICT: only {len(inliers)}/{len(dim_ratios)} ({inlier_frac * 100:.0f}%) "
                f"DIMENSION ratios agree within 5% (spread={max_spread * 100:.1f}%); escalating to human review."
            )
            return "unknown", header_scale, False, "conflict", candidates, warnings
        consensus = statistics.median(inliers)
        outliers_n = len(dim_ratios) - len(inliers)
        if outliers_n > 0:
            warnings.append(
                f"SCALE_DIM_OUTLIERS_IGNORED: accepted {len(inliers)}/{len(dim_ratios)} consensus DIMENSION "
                f"ratios (ignored {outliers_n} outlier(s))."
            )

    standard = _standard_unit_for_ratio(consensus)
    if standard is None:
        # Non-standard ratio: corroborates a known header only if it agrees
        # with it; otherwise provisional -- never verified, never overrides.
        if header_units != "unknown" and abs(consensus - header_scale) / max(header_scale, 1e-9) <= 0.05:
            return header_units, header_scale, True, "header", candidates, warnings
        warnings.append(
            f"SCALE_PROVISIONAL_NONSTANDARD_DIM: DIMENSION consensus ratio={consensus:.6f} m/unit "
            f"matches no standard unit and disagrees with $INSUNITS={header_units}; "
            "escalating to SCALE_UNKNOWN_REVIEW."
        )
        return "unknown", header_scale, False, "provisional_nonstandard_dim", candidates, warnings
    u_name, u_val = standard
    if header_units == "unknown" or abs(u_val - header_scale) / max(header_scale, 1e-9) > 0.10:
        warnings.append(
            f"SCALE_AUTO_NORMALIZED: DIMENSION consensus ratio={consensus:.6f} m/unit "
            f"({len(dim_ratios)} ratio(s) considered) matches standard unit {u_name} "
            f"(ratio={u_val}); $INSUNITS={header_units} "
            + ("is unset" if header_units == "unknown" else "disagrees")
            + ", so the dimension-derived scale was applied pending human review."
        )
        return u_name, u_val, True, "dxf_dimension", candidates, warnings

    return header_units, header_scale, True, "header", candidates, warnings


def _dim_to_meters(raw_val: str | float, scale_hint: float) -> float | None:
    try:
        num_s = str(raw_val).strip()
        if not num_s:
            return None
        # Strip optional leading attribute assignment prefix (e.g. "WIDTH=90cm" -> "90cm").
        m_kv = re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*(.+)$", num_s)
        if m_kv:
            num_s = m_kv.group(1).strip()

        # 1. Compound feet-inches (e.g. 3'-0", 3'-6 1/2", 10'-6").
        m_ftin = re.match(
            r"^\s*(\d+(?:\.\d+)?)\s*'\s*[-]?\s*(\d+(?:\.\d+)?)(?:\s+(\d+)\s*/\s*(\d+))?\s*\"?\s*$",
            num_s,
        )
        if m_ftin:
            feet = float(m_ftin.group(1))
            inches = float(m_ftin.group(2))
            if m_ftin.group(3) and m_ftin.group(4):
                denom = float(m_ftin.group(4))
                if denom > 0:
                    inches += float(m_ftin.group(3)) / denom
            total_m = (feet * 12.0 + inches) * 0.0254
            return round(total_m, 6) if total_m > 0 else None

        # 2. Strip thousands commas between digits (e.g. "1,200 mm" -> "1200 mm").
        num_s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", num_s)
        m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(mm|cm|m|ft|'|in|\")?\s*$", num_s, flags=re.IGNORECASE)
        if not m:
            return None
        val = float(m.group(1))
        if val <= 0:
            return None
        unit_tok = (m.group(2) or "").lower()
        unit_map = {
            "mm": 0.001,
            "cm": 0.01,
            "m": 1.0,
            "ft": 0.3048,
            "'": 0.3048,
            "in": 0.0254,
            '"': 0.0254,
        }
        if unit_tok in unit_map:
            return round(val * unit_map[unit_tok], 6)
        # Feature 010 (H7): Monotonic unit-aware heuristic (no cliff at 20 -> 20.0m vs 21 -> 0.021m).
        scaled = val * scale_hint
        if OPENING_MIN_DIM_M <= scaled <= OPENING_MAX_DIM_M:
            return round(scaled, 6)
        if 300.0 <= val <= 6000.0:
            return round(val * 0.001, 6)
        if 30.0 <= val < 300.0:
            return round(val * 0.01, 6)
        return None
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
    max_expanded_entities: int = MAX_EXPANDED_ENTITIES,
    max_extracted_elements: int = MAX_EXTRACTED_ELEMENTS,
) -> dict[str, Any]:
    doc = ezdxf.readfile(str(path))
    insunits_raw = doc.header.get("$INSUNITS", 0)
    try:
        insunits_code = int(insunits_raw)
    except (TypeError, ValueError):
        insunits_code = 0
    # Unset or unmapped $INSUNITS MUST default to 'unknown' (routes to SCALE_UNKNOWN_REVIEW unless verified).
    header_units, header_scale = INSUNITS_MAP.get(insunits_code, ("unknown", 1.0))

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

    seen_soft_override: set[str] = set()

    def _warn_soft_token_overridden(layer: str, block_name: str | None = None) -> None:
        """Telemetry when architectural evidence overrides a soft token."""
        soft = _tokenize_cad_name(layer) & _SOFT_NON_BILLABLE_LAYER_TOKENS
        if not soft or not _has_architectural_evidence(layer, block_name):
            return
        key = f"{layer}|{block_name or ''}"
        if key in seen_soft_override:
            return
        seen_soft_override.add(key)
        _add_hardening_warning(
            f"SOFT_NON_BILLABLE_TOKEN_OVERRIDDEN: layer='{layer}'"
            + (f" block='{block_name}'" if block_name else "")
            + f" soft token(s) {sorted(soft)} overridden by architectural "
            "evidence; geometry extracted as billable."
        )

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
        _verify_dxf_scale(msp, header_units, header_scale, doc=doc)
    )

    table_schedules = _extract_dxf_table_schedules(msp, scale)
    schedule_by_tag: dict[str, ScheduleEntry] = {s.tag.upper(): s for s in table_schedules}
    all_schedules: list[ScheduleEntry] = list(table_schedules)

    raw_wall_segments: list[tuple[tuple[float, float], tuple[float, float], str, str]] = []
    curved_wall_len_by_subtype: dict[str, tuple[float, str]] = {}
    explicit_rooms: list[tuple[str, list[tuple[float, float]], str, str, str]] = []
    hatch_rooms: list[tuple[str, Polygon, str, str, str]] = []
    glazing_points: list[tuple[float, float, str]] = []
    area_iden_texts: list[tuple[str, str]] = []
    door_swing_arcs: list[tuple[float, float, float, str]] = []  # (cx, cy, radius_m, layer)
    ceiling_by_subtype: dict[str, dict[str, Any]] = {}
    block_counts: dict[tuple[str, str, str, str | None, float | None, float | None], int] = {}
    opening_points: list[tuple[float, float, str, float]] = []  # (x, y, category, area_m2)
    texts: list[str] = list(ps_texts)
    expanded_block_count = 0
    expanded_entities_count = 0
    budget_capped = False
    dropped_wall_entities: dict[str, int] = {}
    dropped_wall_layers: set[str] = set()
    skipped_non_billable_inserts = 0
    skipped_insert_layers: set[str] = set()
    skipped_insert_samples: set[str] = set()
    excluded_geom_count = 0
    excluded_geom_layers: set[str] = set()
    unhandled_entities: dict[str, int] = {}
    unhandled_layers: set[str] = set()

    def _process_polyline_geometry(
        pts: list[tuple[float, float]],
        bulges: list[float],
        is_closed: bool,
        layer: str,
        layer_u: str,
        alias_hit: dict[str, Any] | None,
    ) -> None:
        if is_closed and len(pts) >= 3:
            if alias_hit is not None:
                acat = alias_hit["category"]
                asub = alias_hit["subtype"]
                prov = f"alias:{alias_hit['layer_pattern']}"
                wmsg = f"FIRM_ALIAS_APPLIED: layer '{layer}' -> {acat}/{asub} (pattern='{alias_hit['layer_pattern']}')"
                if wmsg not in seen_alias_warnings:
                    seen_alias_warnings.add(wmsg)
                    alias_notes.append(wmsg)
                if acat == "ceiling":
                    c_info = ceiling_by_subtype.setdefault(asub, {"area": 0.0, "layer": layer, "provs": []})
                    c_info["area"] += _polygon_area(pts)
                    if prov not in c_info["provs"]:
                        c_info["provs"].append(prov)
                    if prov not in ceiling_alias_provenance:
                        ceiling_alias_provenance.append(prov)
                elif acat in {"room", "flooring"}:
                    explicit_rooms.append((layer, pts, acat, asub, prov))
                    if prov not in room_alias_provenance:
                        room_alias_provenance.append(prov)
                elif acat == "wall":
                    wall_alias_provenance[asub] = prov
                    center = _extract_closed_wall_prism_centerline(pts)
                    if center is not None:
                        raw_wall_segments.append((center[0], center[1], asub, layer))
                    else:
                        for i in range(len(pts)):
                            p_a, p_b = pts[i], pts[(i + 1) % len(pts)]
                            if abs(bulges[i]) > 1e-6:
                                blen = _bulge_arc_length(p_a, p_b, bulges[i])
                                prev_l, prev_lyr = curved_wall_len_by_subtype.get(asub, (0.0, layer))
                                curved_wall_len_by_subtype[asub] = (prev_l + blen, prev_lyr)
                            else:
                                raw_wall_segments.append((p_a, p_b, asub, layer))
            elif _is_ceil_layer(layer_u):
                c_info = ceiling_by_subtype.setdefault(
                    "acoustic_grid_ceiling", {"area": 0.0, "layer": "A-CEILING", "provs": []}
                )
                c_info["area"] += _polygon_area(pts)
            elif _is_room_layer(layer_u):
                explicit_rooms.append((layer, pts, "room", "vitrified_tile_flooring", ""))
            elif _is_wall_layer(layer_u):
                subtype = _wall_subtype_for_layer(layer_u)
                center = _extract_closed_wall_prism_centerline(pts)
                if center is not None:
                    raw_wall_segments.append((center[0], center[1], subtype, layer))
                else:
                    for i in range(len(pts)):
                        p_a, p_b = pts[i], pts[(i + 1) % len(pts)]
                        if abs(bulges[i]) > 1e-6:
                            blen = _bulge_arc_length(p_a, p_b, bulges[i])
                            prev_l, prev_lyr = curved_wall_len_by_subtype.get(subtype, (0.0, layer))
                            curved_wall_len_by_subtype[subtype] = (prev_l + blen, prev_lyr)
                        else:
                            raw_wall_segments.append((p_a, p_b, subtype, layer))
            elif _is_glazing_layer(layer_u):
                cx = sum(p[0] for p in pts) / len(pts)
                cy = sum(p[1] for p in pts) / len(pts)
                glazing_points.append((cx, cy, layer))
        elif (
            (alias_hit is not None and alias_hit["category"] == "wall")
            or (alias_hit is None and _is_wall_layer(layer_u))
        ) and len(pts) >= 2:
            if alias_hit is not None:
                subtype = alias_hit["subtype"]
                wall_alias_provenance[subtype] = f"alias:{alias_hit['layer_pattern']}"
                wmsg = f"FIRM_ALIAS_APPLIED: layer '{layer}' -> wall/{subtype} (pattern='{alias_hit['layer_pattern']}')"
                if wmsg not in seen_alias_warnings:
                    seen_alias_warnings.add(wmsg)
                    alias_notes.append(wmsg)
            else:
                subtype = _wall_subtype_for_layer(layer_u)
            for i in range(len(pts) - 1):
                p_a, p_b = pts[i], pts[i + 1]
                if abs(bulges[i]) > 1e-6:
                    blen = _bulge_arc_length(p_a, p_b, bulges[i])
                    prev_l, prev_lyr = curved_wall_len_by_subtype.get(subtype, (0.0, layer))
                    curved_wall_len_by_subtype[subtype] = (prev_l + blen, prev_lyr)
                else:
                    raw_wall_segments.append((p_a, p_b, subtype, layer))

    def _wall_subtype_for_layer(layer_u: str) -> str:
        return (
            "drywall_partition_100mm"
            if "DRY" in layer_u
            else (
                "aac_block_150mm"
                if "BLK" in layer_u
                else ("external_brick_wall_230mm" if "EXT" in layer_u else "brick_wall_200mm")
            )
        )

    def _geometry_snapshot() -> tuple[Any, ...]:
        # Complete over every geometry accumulator a polyline branch could
        # mutate (walls/rooms/ceiling/curved/glazing today; door-swing arcs,
        # block/opening counters and hatch rooms included so a future
        # polyline mutation there can never read as "unhandled").
        return (
            len(raw_wall_segments),
            len(explicit_rooms),
            len(glazing_points),
            round(sum(float(v["area"]) for v in ceiling_by_subtype.values()), 9),
            round(sum(v[0] for v in curved_wall_len_by_subtype.values()), 9),
            len(door_swing_arcs),
            sum(block_counts.values()),
            len(opening_points),
            len(hatch_rooms),
        )

    def _count_unhandled(etype: str, layer: str, depth: int) -> None:
        # Feature 011 (H4 residual): count unhandled entity types on any layer.
        # Modelspace only: block-internal geometry is not dropped BOQ geometry.
        if depth == 0 and etype not in _HANDLED_ELSEWHERE_ENTITY_TYPES:
            unhandled_entities[etype] = unhandled_entities.get(etype, 0) + 1
            unhandled_layers.add(layer)

    def _process_entity(
        ent: Any,
        *,
        depth: int,
        visited_blocks: frozenset[str],
        inherited_layer: str | None = None,
    ) -> None:
        nonlocal expanded_block_count, expanded_entities_count, budget_capped, excluded_geom_count
        nonlocal skipped_non_billable_inserts
        if depth > 0:
            expanded_entities_count += 1
            if expanded_entities_count > max_expanded_entities:
                if not budget_capped:
                    budget_capped = True
                    _add_hardening_warning(
                        f"BLOCK_ENTITY_BUDGET_CAPPED: nested expansion stopped at MAX_EXPANDED_ENTITIES={max_expanded_entities}."
                    )
                return

        etype = ent.dxftype()
        raw_layer = str(ent.dxf.layer)
        layer = inherited_layer if (inherited_layer and raw_layer == "0") else raw_layer
        layer_u = layer.upper()
        alias_hit = match_layer_alias(layer, active_aliases)

        if etype in {"TEXT", "MTEXT"}:
            raw_txt = ent.dxf.text if etype == "TEXT" else ent.text
            cleaned = re.sub(r"\s+", " ", str(raw_txt)).strip()
            if cleaned:
                texts.append(cleaned)
                if "AREA-IDEN" in layer_u or "AREA_IDEN" in layer_u:
                    area_iden_texts.append((layer, cleaned))
            return

        # Feature 011 (N-H3): hard tokens / hatch-pattern layers always exclude;
        # soft annotation tokens (GRID/NOTES/SYMBOL/DIM/...) yield to exact-token
        # architectural evidence (A-WALL-GRID, DIM-WALL, A-ROOM-HATCH extract).
        if alias_hit is None and _is_hard_excluded_geometry(layer, etype):
            if etype == "INSERT" and (
                layer_u == "DEFPOINTS" or any(t in layer_u for t in ("ANNO", "NPLT"))
            ):
                # Real blocks on DEFPOINTS/ANNO/NPLT count as skipped
                # non-billable INSERTs, but internal AutoCAD anonymous
                # blocks (*D/*X/*T) are silently skipped first.
                bname = str(ent.dxf.name)
                if not bname.upper().startswith(("*D", "*X", "*T")):
                    skipped_non_billable_inserts += 1
                    skipped_insert_layers.add(layer)
                    if len(skipped_insert_samples) < 12:
                        skipped_insert_samples.add(f"{bname}@{layer}")
            elif etype in _GEOM_ENTITY_TYPES:
                excluded_geom_count += 1
                excluded_geom_layers.add(layer)
            # else: annotation entity (POINT/LEADER/...) on a hard-excluded
            # layer is definitionally non-billable -- drop silently, never
            # UNHANDLED_ENTITIES_DROPPED gating a valid DXF.
            return
        if (
            alias_hit is None
            and etype != "INSERT"
            and etype in _GEOM_ENTITY_TYPES
            and (_tokenize_cad_name(layer) & _SOFT_NON_BILLABLE_LAYER_TOKENS)
            and not _has_architectural_evidence(layer)
        ):
            excluded_geom_count += 1
            excluded_geom_layers.add(layer)
            return
        # Soft-token telemetry only after hard/soft exclusion checks, so it
        # never claims extraction for geometry that was excluded above
        # (e.g. A-WALL-ANNO-GRID). INSERTs warn in their branch, after the
        # TITLE/BORDER check.
        if alias_hit is None and etype != "INSERT":
            _warn_soft_token_overridden(layer)

        if etype == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            p1 = (float(s.x) * scale, float(s.y) * scale)
            p2 = (float(e.x) * scale, float(e.y) * scale)
            if (alias_hit is not None and alias_hit["category"] == "wall") or (
                alias_hit is None and _is_wall_layer(layer_u)
            ):
                if alias_hit is not None:
                    subtype = alias_hit["subtype"]
                    wall_alias_provenance[subtype] = f"alias:{alias_hit['layer_pattern']}"
                    wmsg = f"FIRM_ALIAS_APPLIED: layer '{layer}' -> wall/{subtype} (pattern='{alias_hit['layer_pattern']}')"
                    if wmsg not in seen_alias_warnings:
                        seen_alias_warnings.add(wmsg)
                        alias_notes.append(wmsg)
                else:
                    subtype = _wall_subtype_for_layer(layer_u)
                raw_wall_segments.append((p1, p2, subtype, layer))
            elif alias_hit is None and _is_glazing_layer(layer_u):
                mid = (0.5 * (p1[0] + p2[0]), 0.5 * (p1[1] + p2[1]))
                glazing_points.append((mid[0], mid[1], layer))
            else:
                _count_unhandled(etype, layer, depth)

        elif etype == "ARC":
            arc_len_m, rad_m, delta_deg = _arc_entity_length(ent, scale)
            if (alias_hit is not None and alias_hit["category"] == "wall") or (
                alias_hit is None and _is_wall_layer(layer_u)
            ):
                subtype = alias_hit["subtype"] if alias_hit is not None else _wall_subtype_for_layer(layer_u)
                if arc_len_m > 0.02:
                    prev_l, prev_lyr = curved_wall_len_by_subtype.get(subtype, (0.0, layer))
                    curved_wall_len_by_subtype[subtype] = (prev_l + arc_len_m, prev_lyr)
            elif alias_hit is None and _is_door_layer(layer_u):
                if 0.55 <= rad_m <= 1.50 and 65.0 <= delta_deg <= 115.0:
                    c = ent.dxf.center
                    door_swing_arcs.append((float(c.x) * scale, float(c.y) * scale, rad_m, layer))
            else:
                _count_unhandled(etype, layer, depth)

        elif etype == "SPLINE":
            if (alias_hit is not None and alias_hit["category"] == "wall") or (
                alias_hit is None and _is_wall_layer(layer_u)
            ):
                if alias_hit is not None:
                    subtype = alias_hit["subtype"]
                    wall_alias_provenance[subtype] = f"alias:{alias_hit['layer_pattern']}"
                    wmsg = f"FIRM_ALIAS_APPLIED: layer '{layer}' -> wall/{subtype} (pattern='{alias_hit['layer_pattern']}')"
                    if wmsg not in seen_alias_warnings:
                        seen_alias_warnings.add(wmsg)
                        alias_notes.append(wmsg)
                else:
                    subtype = _wall_subtype_for_layer(layer_u)
                flat_tol = max(1e-4, 0.01 / max(scale, 1e-6))
                try:
                    sp_pts = [(float(p.x) * scale, float(p.y) * scale) for p in ent.flattening(distance=flat_tol)]
                    spline_len = sum(
                        math.hypot(sp_pts[k + 1][0] - sp_pts[k][0], sp_pts[k + 1][1] - sp_pts[k][1])
                        for k in range(len(sp_pts) - 1)
                    )
                    if spline_len > 0.02:
                        prev_l, prev_lyr = curved_wall_len_by_subtype.get(subtype, (0.0, layer))
                        curved_wall_len_by_subtype[subtype] = (prev_l + spline_len, prev_lyr)
                except Exception as exc:
                    _add_hardening_warning(
                        f"SPLINE_FLATTEN_FAILED: layer='{layer}' skipped ({type(exc).__name__}: {exc})."
                    )
            else:
                _count_unhandled(etype, layer, depth)

        elif etype == "LWPOLYLINE":
            raw_xyb = list(ent.get_points("xyb"))
            pts = [(float(p[0]) * scale, float(p[1]) * scale) for p in raw_xyb]
            bulges = [float(p[2]) for p in raw_xyb]
            _before = _geometry_snapshot()
            _process_polyline_geometry(pts, bulges, bool(ent.closed), layer, layer_u, alias_hit)
            if _geometry_snapshot() == _before:
                _count_unhandled(etype, layer, depth)

        elif etype == "POLYLINE":
            # Feature 010 (H4): Extract legacy old-style DXF POLYLINE entities alongside LWPOLYLINE.
            try:
                verts = list(ent.vertices)
                pts = [(float(v.dxf.location.x) * scale, float(v.dxf.location.y) * scale) for v in verts]
                bulges = [float(getattr(v.dxf, "bulge", 0.0) or 0.0) for v in verts]
                _before = _geometry_snapshot()
                _process_polyline_geometry(pts, bulges, bool(getattr(ent, "is_closed", False)), layer, layer_u, alias_hit)
                if _geometry_snapshot() == _before:
                    _count_unhandled(etype, layer, depth)
            except Exception as exc:
                _add_hardening_warning(
                    f"POLYLINE_PARSE_FAILED: layer='{layer}' skipped ({type(exc).__name__}: {exc})."
                )

        elif etype in {"CIRCLE", "ELLIPSE"}:
            # Feature 010 (H4) + 011: count unsupported curved entities on wall
            # layers, and on any other layer too (e.g. CIRCLE on A-ROOM).
            if (alias_hit is not None and alias_hit["category"] == "wall") or (
                alias_hit is None and _is_wall_layer(layer_u)
            ):
                dropped_wall_entities[etype] = dropped_wall_entities.get(etype, 0) + 1
                dropped_wall_layers.add(layer)
            else:
                _count_unhandled(etype, layer, depth)

        elif etype == "HATCH":
            is_room_hatch = (
                (alias_hit is not None and alias_hit["category"] in {"room", "flooring"})
                or (alias_hit is None and _is_room_layer(layer_u))
            )
            if is_room_hatch:
                h_cat = alias_hit["category"] if alias_hit is not None else "room"
                h_sub = alias_hit["subtype"] if alias_hit is not None else "vitrified_tile_flooring"
                h_prov = f"alias:{alias_hit['layer_pattern']}" if alias_hit is not None else ""
                _hatch_polys = _extract_hatch_polygons(ent, scale)
                if not _hatch_polys:
                    _count_unhandled(etype, layer, depth)
                for hp in _hatch_polys:
                    hatch_rooms.append((layer, hp, h_cat, h_sub, h_prov))
                    if h_prov and h_prov not in room_alias_provenance:
                        room_alias_provenance.append(h_prov)
            elif (alias_hit is not None and alias_hit["category"] == "ceiling") or (
                alias_hit is None and _is_ceil_layer(layer_u)
            ):
                # Ceiling hatch (A-CEIL-HATCH) is ceiling area, mirroring the
                # closed-ceiling-polyline path.
                c_sub = alias_hit["subtype"] if alias_hit is not None else "acoustic_grid_ceiling"
                c_prov = f"alias:{alias_hit['layer_pattern']}" if alias_hit is not None else ""
                _hatch_polys = _extract_hatch_polygons(ent, scale)
                if not _hatch_polys:
                    _count_unhandled(etype, layer, depth)
                for hp in _hatch_polys:
                    c_info = ceiling_by_subtype.setdefault(
                        c_sub, {"area": 0.0, "layer": layer, "provs": []}
                    )
                    c_info["area"] += float(hp.area)
                    if c_prov and c_prov not in c_info["provs"]:
                        c_info["provs"].append(c_prov)
                    if c_prov and c_prov not in ceiling_alias_provenance:
                        ceiling_alias_provenance.append(c_prov)
            else:
                _count_unhandled(etype, layer, depth)

        elif etype == "INSERT":
            bname = str(ent.dxf.name)
            bname_u = bname.upper()
            # Locked C5: skip internal AutoCAD dimension/hatch/table anonymous blocks.
            if bname_u.startswith(("*D", "*X", "*T")):
                return
            # Skip non-billable annotation INSERTs unless architectural evidence
            # wins: a DOOR block on A-SYMBOL (or A-DOOR-NOTES) still extracts.
            # TITLE/BORDER layers never yield.
            layer_tokens = _tokenize_cad_name(layer)
            if alias_hit is None and (
                (layer_tokens & {"TITLE", "BORDER"})
                or (
                    (layer_tokens & _SOFT_NON_BILLABLE_LAYER_TOKENS)
                    and not _has_architectural_evidence(layer, bname)
                    and _infer_block_meta(bname, layer)[0] == "other"
                )
            ):
                skipped_non_billable_inserts += 1
                skipped_insert_layers.add(layer)
                if len(skipped_insert_samples) < 12:
                    skipped_insert_samples.add(f"{bname}@{layer}")
                return
            # Soft-token telemetry only once the INSERT is known to extract
            # (never for anonymous/TITLE/BORDER/soft-excluded INSERTs).
            if alias_hit is None:
                _warn_soft_token_overridden(layer, bname)
            # Feature 006: Guard cycles and recursively expand composite/nested INSERT blocks via virtual_entities().
            if bname_u in visited_blocks:
                _add_hardening_warning(f"BLOCK_CYCLE_DETECTED: circular reference to '{bname}' skipped.")
                return
            if _block_has_nested_inserts(doc, bname):
                if budget_capped:
                    return
                if depth >= max_block_depth:
                    _add_hardening_warning(
                        f"BLOCK_DEPTH_CAPPED: nested block '{bname}' exceeded MAX_BLOCK_RECURSION_DEPTH={max_block_depth}."
                    )
                    return
                expanded_block_count += 1
                next_visited = visited_blocks | {bname_u}
                try:
                    for v_ent in ent.virtual_entities():
                        if budget_capped:
                            break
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
                if cat == "other":
                    block_tokens = _tokenize_cad_name(bname)
                    if (
                        bname_u.startswith("*U")
                        or (layer_tokens & _NON_BILLABLE_FURNITURE_LAYER_TOKENS)
                        or (block_tokens & _NON_BILLABLE_BLOCK_TOKENS)
                    ):
                        skipped_non_billable_inserts += 1
                        skipped_insert_layers.add(layer)
                        if len(skipped_insert_samples) < 12:
                            skipped_insert_samples.add(f"{bname}@{layer}")
                        return
                # Locked C5: aggregate unclassifiable anonymous * / A$C* blocks per layer.
                if cat == "other" and (bname.startswith("*") or bname_u.startswith("A$C")):
                    sub = "anonymous_cad_block"
                elif cat == "other":
                    # Locked C3 Option A: keep unmapped INSERT as 'other' with explicit warning for HITL/alias.
                    _add_hardening_warning(
                        f"UNMAPPED_BLOCK_INSERT: block='{bname}' on layer='{layer}' did not match any "
                        "known trade token or firm alias; escalated as 'other' for HITL/alias."
                    )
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

            # Feature 010 (H7): Pass drawing scale (not hardcoded 1.0) and enforce [0.3, 6.0] m opening bounds.
            width_m = _dim_to_meters(attrs["WIDTH"], scale) if "WIDTH" in attrs else None
            height_m = _dim_to_meters(attrs["HEIGHT"], scale) if "HEIGHT" in attrs else None
            if cat in {"door", "window"}:
                if "WIDTH" in attrs and (width_m is None or not (OPENING_MIN_DIM_M <= width_m <= OPENING_MAX_DIM_M)):
                    _add_hardening_warning(
                        f"OPENING_DIM_OUT_OF_BOUNDS: block='{bname}' WIDTH={attrs['WIDTH']!r} "
                        f"resolved to {width_m}m (expected {OPENING_MIN_DIM_M}-{OPENING_MAX_DIM_M}m); "
                        "falling back to default opening width."
                    )
                    width_m = None
                if "HEIGHT" in attrs and (height_m is None or not (OPENING_MIN_DIM_M <= height_m <= OPENING_MAX_DIM_M)):
                    _add_hardening_warning(
                        f"OPENING_DIM_OUT_OF_BOUNDS: block='{bname}' HEIGHT={attrs['HEIGHT']!r} "
                        f"resolved to {height_m}m (expected {OPENING_MIN_DIM_M}-{OPENING_MAX_DIM_M}m); "
                        "falling back to default opening height."
                    )
                    height_m = None

            # Enrich from DXF TABLE schedule if TAG references a row.
            if sched_tag and sched_tag in schedule_by_tag:
                t_entry = schedule_by_tag[sched_tag]
                if width_m is None:
                    width_m = t_entry.width_m
                if height_m is None:
                    height_m = t_entry.height_m
                if not spec_val and t_entry.subtype:
                    sub = t_entry.subtype

            # Account for block xscale/yscale magnitude when explicit WIDTH/HEIGHT attributes are absent.
            xscale = abs(float(getattr(ent.dxf, "xscale", 1.0) or 1.0))
            yscale = abs(float(getattr(ent.dxf, "yscale", 1.0) or 1.0))
            if xscale <= 0.0:
                xscale = 1.0
            if yscale <= 0.0:
                yscale = 1.0
            if cat in {"door", "window"}:
                dw, dh = _default_opening_dims(cat, sub)
                scaled = (abs(xscale - 1.0) > 1e-6) or (abs(yscale - 1.0) > 1e-6)
                if scaled:
                    if "WIDTH" not in attrs:
                        base_w = width_m if width_m is not None else dw
                        width_m = round(base_w * xscale, 4)
                    if "HEIGHT" not in attrs:
                        base_h = height_m if height_m is not None else dh
                        height_m = round(base_h * yscale, 4)
                if width_m is not None and not (OPENING_MIN_DIM_M <= width_m <= OPENING_MAX_DIM_M):
                    _add_hardening_warning(
                        f"OPENING_DIM_OUT_OF_BOUNDS: block='{bname}' scaled width={width_m}m "
                        f"(expected {OPENING_MIN_DIM_M}-{OPENING_MAX_DIM_M}m); falling back to default."
                    )
                    width_m = None
                if height_m is not None and not (OPENING_MIN_DIM_M <= height_m <= OPENING_MAX_DIM_M):
                    _add_hardening_warning(
                        f"OPENING_DIM_OUT_OF_BOUNDS: block='{bname}' scaled height={height_m}m "
                        f"(expected {OPENING_MIN_DIM_M}-{OPENING_MAX_DIM_M}m); falling back to default."
                    )
                    height_m = None
            else:
                if width_m is not None and abs(xscale - 1.0) > 1e-6 and "WIDTH" not in attrs:
                    width_m = round(width_m * xscale, 4)
                if height_m is not None and abs(yscale - 1.0) > 1e-6 and "HEIGHT" not in attrs:
                    height_m = round(height_m * yscale, 4)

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

        else:
            # MLINE/SOLID/3DFACE/REGION/IMAGE/... on any layer (011/H4).
            _count_unhandled(etype, layer, depth)

    for ent in msp:
        _process_entity(ent, depth=0, visited_blocks=frozenset())

    if expanded_block_count:
        _add_hardening_warning(
            f"NESTED_BLOCKS_EXPANDED: recursively expanded {expanded_block_count} composite INSERT(s)."
        )
    if skipped_non_billable_inserts > 0:
        _add_hardening_warning(
            f"NON_BILLABLE_INSERTS_SKIPPED: skipped {skipped_non_billable_inserts} non-architectural "
            f"annotation/drafting/furniture INSERT(s) across layer(s) {sorted(skipped_insert_layers)[:10]} "
            f"(samples: {sorted(skipped_insert_samples)[:8]})."
        )
    if excluded_geom_count > 0:
        _add_hardening_warning(
            f"NON_BILLABLE_GEOM_SKIPPED: skipped {excluded_geom_count} non-billable geometry "
            f"entities on excluded layers {sorted(excluded_geom_layers)[:10]}."
        )
    if dropped_wall_entities:
        counts_str = ", ".join(f"{k}={v}" for k, v in sorted(dropped_wall_entities.items()))
        _add_hardening_warning(
            f"UNSUPPORTED_WALL_ENTITIES_DROPPED: dropped {sum(dropped_wall_entities.values())} unsupported "
            f"wall-layer entity(ies) ({counts_str}) on layer(s) {sorted(dropped_wall_layers)}; "
            "verify curved/circular walls manually."
        )
    if unhandled_entities:
        counts_str = ", ".join(f"{k}={v}" for k, v in sorted(unhandled_entities.items()))
        _add_hardening_warning(
            f"UNHANDLED_ENTITIES_DROPPED: dropped {sum(unhandled_entities.values())} unhandled "
            f"entity(ies) ({counts_str}) on layer(s) {sorted(unhandled_layers)[:10]}; "
            "verify manually whether they carry billable geometry."
        )

    # Feature 002/009: CPU shapely snapping, hole subtraction, overlap unary_union & alias subtype preservation.
    snap_tol_m = max(0.0, float(snap_tolerance_mm)) * 0.001
    snapped_walls = _snap_endpoints_and_segments(raw_wall_segments, tol_m=snap_tol_m)
    room_groups: list[tuple[str, str, str, float, list[str]]] = []
    geom_warnings: list[str] = []
    if explicit_rooms:
        room_groups, geom_warnings = _compute_net_room_groups(explicit_rooms)
    else:
        poly_rooms, geom_warnings = _polygonize_rooms_cpu(snapped_walls, [])
        if poly_rooms:
            room_groups = [
                ("room", "vitrified_tile_flooring", poly_rooms[0][0], sum(a for _, a in poly_rooms), [])
            ]
    room_areas: list[tuple[str, float]] = [(lyr, area) for _, _, lyr, area, _ in room_groups]

    # Feature 008/010 (H3): Collapse parallel double-line wall pairs (after polygonization so closed shells stay intact).
    collapse_warnings: list[str] = []
    snapped_walls, merged_pairs, saved_wall_m = _collapse_double_line_walls(
        snapped_walls, warnings_out=collapse_warnings
    )
    if merged_pairs > 0:
        _add_hardening_warning(
            f"DOUBLE_LINE_WALLS_MERGED: collapsed {merged_pairs} parallel wall pair(s) (saved {saved_wall_m:.2f} m)."
        )
    for cw in collapse_warnings:
        _add_hardening_warning(cw)

    # Feature 006: HATCH room area fallback strictly when closed LWPOLYLINE/snapped room polygons
    # are absent for that zone/layer (zero double-counting on case_01..case_03).
    hatch_used = False
    if hatch_rooms:
        existing_room_layers = {lyr.upper() for lyr, _ in room_areas}
        explicit_polys = [Polygon(pts) for _, pts, _, _, _ in explicit_rooms if len(pts) >= 3]
        added_hatch: list[tuple[str, Polygon, str, str, str]] = []
        for h_layer, h_poly, h_cat, h_sub, h_prov in hatch_rooms:
            if h_layer.upper() in existing_room_layers:
                continue
            if any(ep.is_valid and h_poly.intersects(ep) for ep in explicit_polys):
                continue
            if not room_areas or h_layer.upper() not in existing_room_layers:
                added_hatch.append((h_layer, h_poly, h_cat, h_sub, h_prov))
        if not room_areas and added_hatch:
            hatch_groups: dict[tuple[str, str], dict[str, Any]] = {}
            for h_layer, h_poly, h_cat, h_sub, h_prov in added_hatch:
                hk = (h_cat, h_sub)
                g = hatch_groups.setdefault(hk, {"polys": [], "layer": h_layer, "provs": []})
                g["polys"].append(h_poly)
                if h_prov and h_prov not in g["provs"]:
                    g["provs"].append(h_prov)
            for (h_cat, h_sub), g in hatch_groups.items():
                u_poly = unary_union(g["polys"])
                room_groups.append((h_cat, h_sub, g["layer"], float(u_poly.area), g["provs"]))
                room_areas.append((g["layer"], float(u_poly.area)))
            hatch_used = True
            total_h = round(sum(a for _, _, _, a, _ in room_groups), 2)
            _add_hardening_warning(
                f"HATCH_ROOM_FALLBACK: extracted {len(added_hatch)} hatched room polygon(s) totaling {total_h:.2f} m2."
            )
        elif room_areas and not explicit_rooms and added_hatch:
            # Polygonized walls already produced room areas: skip HATCH to prevent double-counting.
            pass

    # Feature 008: A-AREA-IDEN room text area fallback when room polylines and hatches are absent.
    iden_rooms_used = False
    if not room_areas and area_iden_texts:
        iden_sum = 0.0
        iden_count = 0
        iden_layer = area_iden_texts[0][0]
        for _, txt in area_iden_texts:
            m_area = re.search(r"(\d+(?:\.\d+)?)\s*(?:m2|m²|sq\.?\s*m)", txt, flags=re.IGNORECASE)
            if m_area:
                val = float(m_area.group(1))
                if 0.1 <= val <= 10000.0:
                    iden_sum += val
                    iden_count += 1
        if iden_sum > 0.1:
            room_groups.append(("room", "vitrified_tile_flooring", iden_layer, round(iden_sum, 2), []))
            room_areas.append((iden_layer, round(iden_sum, 2)))
            iden_rooms_used = True
            _add_hardening_warning(
                f"ROOM_AREA_FROM_IDEN_TEXT: extracted {iden_count} room area label(s) totaling {iden_sum:.2f} m2 from {iden_layer}."
            )

    # Feature 008: Fallback glazing clusters (A-GLAZ) & door swing arcs (A-DOOR) when INSERT blocks absent.
    has_window_inserts = any(k[0] == "window" for k in block_counts)
    if glazing_points and not has_window_inserts:
        glaz_clusters: list[list[tuple[float, float, str]]] = []
        for gx, gy, gl in glazing_points:
            placed = False
            for cl in glaz_clusters:
                if any(math.hypot(gx - px, gy - py) <= 0.35 for px, py, _ in cl):
                    cl.append((gx, gy, gl))
                    placed = True
                    break
            if not placed:
                glaz_clusters.append([(gx, gy, gl)])
        g_layer = glazing_points[0][2]
        g_key = ("window", "aluminum_sliding_1200mm", g_layer, None, None, None)
        block_counts[g_key] = block_counts.get(g_key, 0) + len(glaz_clusters)

    has_door_inserts = any(k[0] == "door" for k in block_counts)
    if door_swing_arcs and not has_door_inserts:
        for cx, cy, rad_m, d_layer in door_swing_arcs:
            d_sub = "glass_door_1200mm" if rad_m >= 1.10 else "flush_door_900mm"
            d_key = ("door", d_sub, d_layer, None, round(rad_m, 4), 2.1)
            block_counts[d_key] = block_counts.get(d_key, 0) + 1
            opening_points.append((cx, cy, "door", round(rad_m * 2.1, 4)))

    # Wall lengths + IS 1200 opening deduction tracking (gross preserved for masonry baseline!)
    wall_len_by_subtype: dict[str, tuple[float, str, list[LineString]]] = {}
    for p1, p2, subtype, layer in snapped_walls:
        seg_len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        prev_len, prev_layer, seg_list = wall_len_by_subtype.get(subtype, (0.0, layer, []))
        seg_list.append(LineString([p1, p2]))
        wall_len_by_subtype[subtype] = (prev_len + seg_len, prev_layer, seg_list)
    for subtype, (clen, clayer) in curved_wall_len_by_subtype.items():
        if clen > 0.02:
            prev_len, prev_layer, seg_list = wall_len_by_subtype.get(subtype, (0.0, clayer, []))
            wall_len_by_subtype[subtype] = (prev_len + clen, prev_layer, seg_list)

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

    if room_groups:
        rm_seq = 0
        flr_seq = 0
        single_default = (
            len(room_groups) == 1
            and room_groups[0][0] == "room"
            and room_groups[0][1] == "vitrified_tile_flooring"
        )
        for g_cat, g_sub, g_layer, g_area, g_provs in room_groups:
            total_room = round(g_area, 2)
            if total_room <= 0.05:
                continue
            if single_default:
                el_id = "RM-001"
            elif g_cat == "flooring":
                flr_seq += 1
                el_id = f"FLR-{flr_seq:03d}"
            else:
                rm_seq += 1
                el_id = f"RM-{rm_seq:03d}"
            provs = g_provs or room_alias_provenance
            kind_lbl = "HATCH boundary" if hatch_used else ("AREA-IDEN label" if iden_rooms_used else "room")
            elements.append(
                ExtractedElement(
                    element_id=el_id,
                    category=g_cat,  # type: ignore[arg-type]
                    subtype=g_sub,
                    layer=g_layer,
                    quantity=total_room,
                    unit="m2",
                    dimensions_note=(
                        f"{kind_lbl} polygon(s) combined"
                        + (f" | {', '.join(provs)}" if provs else "")
                    ),
                    confidence=0.95,
                    source="dxf_vector",
                    gross_area_m2=total_room,
                    net_area_m2=total_room,
                ).model_dump()
            )

    clg_seq = 0
    for c_sub, c_info in sorted(ceiling_by_subtype.items()):
        c_area = float(c_info["area"])
        if c_area <= 0.1:
            continue
        clg_seq += 1
        clg_val = round(c_area, 2)
        c_provs = c_info["provs"]
        elements.append(
            ExtractedElement(
                element_id=f"CLG-{clg_seq:03d}",
                category="ceiling",
                subtype=c_sub,
                layer=c_info["layer"],
                quantity=clg_val,
                unit="m2",
                dimensions_note=(
                    "Closed ceiling polygon (polyline/hatch)"
                    + (f" | {', '.join(c_provs)}" if c_provs else "")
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

    if len(elements) > max_extracted_elements:
        core_els = [e for e in elements if e["category"] != "other"]
        other_els = [e for e in elements if e["category"] == "other"]
        if len(core_els) >= max_extracted_elements:
            elements = core_els[:max_extracted_elements]
        else:
            remaining = max_extracted_elements - len(core_els)
            if len(other_els) > remaining:
                kept_other = other_els[: max(0, remaining - 1)]
                overflow = other_els[max(0, remaining - 1) :]
                agg_qty = round(sum(float(o["quantity"]) for o in overflow), 2)
                agg_el = ExtractedElement(
                    element_id="OTH-AGG",
                    category="other",
                    subtype="anonymous_cad_block",
                    layer=overflow[0]["layer"],
                    quantity=max(1.0, agg_qty),
                    unit="nos",
                    dimensions_note=f"Aggregated {len(overflow)} overflow block element(s)",
                    confidence=0.70,
                    source="dxf_vector",
                ).model_dump()
                elements = core_els + kept_other + [agg_el]
            else:
                elements = core_els + other_els
        warnings.append(
            f"ELEMENT_COUNT_CAPPED: capped extracted elements at MAX_EXTRACTED_ELEMENTS={max_extracted_elements}."
        )

    if units_name == "unknown" and not any("SCALE_CONFLICT" in w for w in warnings):
        warnings.append("DXF $INSUNITS is unset or unmapped; human scale confirmation required.")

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


def _detect_pdf_units_strict(text: str) -> str:
    """Detect explicit PDF/OCR linear metric/mm/cm unit declarations (never area labels like '45 m2')."""
    if not text:
        return "unknown"
    text_u = text.upper()
    if any(tok in text_u for tok in ("UNKNOWN UNITS", "UNSCALED", "SCALE: MISSING", "UNITS: MISSING")):
        return "unknown"
    if re.search(
        r"\b(?:UNITS?\s*[:=]?\s*(?:MM|MILLI[\s-]?MET(?:ER|RE)S?)|DIMENSIONS?\s+(?:&|AND\s+)?(?:LEVELS?\s+)?(?:ARE\s+)?IN\s+(?:MM|MILLI[\s-]?MET(?:ER|RE)S?)|MILLI[\s-]?MET(?:ER|RE)S?)\b",
        text,
        flags=re.IGNORECASE,
    ):
        return "mm"
    if re.search(
        r"\b(?:UNITS?\s*[:=]?\s*(?:CM|CENTI[\s-]?MET(?:ER|RE)S?)|DIMENSIONS?\s+(?:&|AND\s+)?(?:LEVELS?\s+)?(?:ARE\s+)?IN\s+(?:CM|CENTI[\s-]?MET(?:ER|RE)S?)|CENTI[\s-]?MET(?:ER|RE)S?)\b",
        text,
        flags=re.IGNORECASE,
    ):
        return "cm"
    if re.search(
        r"\b(?:UNITS?\s*[:=]?\s*(?:M|MET(?:ER|RE)S?)|DIMENSIONS?\s+IN\s+MET(?:ER|RE)S?)\b",
        text,
        flags=re.IGNORECASE,
    ):
        return "m"
    return "unknown"


def _compact_pdf_text_for_llm(text: str, budget: int) -> str:
    """Drop bare numeric/punctuation noise lines and collapse exact duplicates while preserving budget."""
    if not text:
        return ""
    counts: dict[str, int] = {}
    order: list[str] = []
    for raw_ln in text.splitlines():
        ln = re.sub(r"\s+", " ", raw_ln).strip()
        if not ln:
            continue
        if re.fullmatch(r"[|\-_:.,/\\]+", ln):
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?", ln):
            continue
        if ln not in counts:
            counts[ln] = 1
            order.append(ln)
        else:
            counts[ln] += 1
    out_lines: list[str] = []
    for ln in order:
        c = counts[ln]
        out_lines.append(f"{ln} (x{c})" if c > 1 else ln)
    return "\n".join(out_lines)[:budget]


def rescale_raw_inventory(
    inv: RawCADInventory,
    *,
    custom_scale_factor: float | None = None,
    unit_override: str | None = None,
    reviewer: str = "local-operator",
) -> RawCADInventory:
    """Deterministically rescale RawCADInventory quantities when a human confirms drawing scale/units."""
    unit_map = {"mm": 0.001, "cm": 0.01, "m": 1.0, "ft": 0.3048, "in": 0.0254}
    if custom_scale_factor is not None:
        new_scale = float(custom_scale_factor)
    elif unit_override is not None and unit_override in unit_map:
        new_scale = unit_map[unit_override]
    else:
        raise ValueError("custom_scale_factor or valid unit_override is required.")
    if not math.isfinite(new_scale) or new_scale <= 0:
        raise ValueError(f"Scale factor must be a positive finite number, got {new_scale!r}.")

    new_units = unit_override if unit_override in unit_map else _closest_unit_name(new_scale)[0]
    old_scale = float(inv.scale_factor_to_m or 1.0)
    if not math.isfinite(old_scale) or old_scale <= 0:
        old_scale = 1.0
    ratio = new_scale / old_scale

    rescaled_elements: list[ExtractedElement] = []
    for el in inv.elements:
        updates: dict[str, Any] = {}
        if el.unit == "m":
            updates["quantity"] = max(0.01, round(el.quantity * ratio, 4))
        elif el.unit == "m2":
            is_linear_height_wall = el.category == "wall" and (
                el.source == "dxf_vector"
                or bool(re.search(r"L=\s*\d+(?:\.\d+)?m\s*x\s*H=", el.dimensions_note))
            )
            if is_linear_height_wall:
                base_gross = el.gross_area_m2 if el.gross_area_m2 is not None else el.quantity
                new_gross = max(0.01, round(base_gross * ratio, 2))
                # Opening deductions were computed from metric opening defaults; keep in m2 and clamp.
                ded = min(new_gross, round(el.opening_deduction_m2, 2))
                new_net = round(max(0.0, new_gross - ded), 2)
                updates["quantity"] = max(0.01, round(el.quantity * ratio, 2))
                updates["gross_area_m2"] = new_gross
                updates["opening_deduction_m2"] = ded
                updates["net_area_m2"] = new_net
                note = el.dimensions_note
                if note:
                    note = re.sub(
                        r"L=(\d+(?:\.\d+)?)m",
                        lambda m: f"L={float(m.group(1)) * ratio:.2f}m",
                        note,
                    )
                    note = re.sub(
                        r"gross=\d+(?:\.\d+)?m2,\s*ded=\d+(?:\.\d+)?m2,\s*net=\d+(?:\.\d+)?m2",
                        f"gross={new_gross:.2f}m2, ded={ded:.2f}m2, net={new_net:.2f}m2",
                        note,
                    )
                    updates["dimensions_note"] = note
            else:
                area_scale = ratio * ratio
                new_qty = max(0.01, round(el.quantity * area_scale, 2))
                updates["quantity"] = new_qty
                if el.gross_area_m2 is not None:
                    new_gross = max(0.01, round(el.gross_area_m2 * area_scale, 2))
                    new_ded = min(new_gross, round(el.opening_deduction_m2 * area_scale, 2)) if el.opening_deduction_m2 else 0.0
                    updates["gross_area_m2"] = new_gross
                    updates["opening_deduction_m2"] = new_ded
                    updates["net_area_m2"] = round(max(0.0, new_gross - new_ded), 2)
                elif el.net_area_m2 is not None:
                    updates["net_area_m2"] = round(max(0.0, el.net_area_m2 * area_scale), 2)
        elif el.unit == "m3":
            updates["quantity"] = max(0.0001, round(el.quantity * (ratio ** 3), 4))
        else:
            # nos / ls counts remain unchanged; only rescale out-of-range raw drawing dims.
            if el.width_m is not None and el.width_m > OPENING_MAX_DIM_M:
                updates["width_m"] = round(el.width_m * ratio, 4)
            if el.height_m is not None and el.height_m > OPENING_MAX_DIM_M:
                updates["height_m"] = round(el.height_m * ratio, 4)
        rescaled_elements.append(el.model_copy(update=updates))

    new_warnings = list(inv.warnings)
    new_warnings.append(
        f"SCALE_CONFIRMED_BY_HUMAN: reviewer='{reviewer}' set scale_factor_to_m={new_scale} "
        f"(units={new_units}, ratio={ratio:.6g}x)."
    )
    return inv.model_copy(
        update={
            "units_detected": new_units,
            "scale_factor_to_m": new_scale,
            "scale_verified": True,
            "scale_source": f"human_override:{reviewer}",
            "elements": rescaled_elements,
            "warnings": new_warnings,
        }
    )


def _detect_pdf_scale_anchors(text: str, image_paths: list[str]) -> list[ScaleCandidate]:
    """Deterministic CPU architectural anchor detection (scale ratio text + 900mm door-swing arcs)."""
    candidates: list[ScaleCandidate] = []

    # 1. Explicit graphic/printed scale notation (e.g., SCALE 1:50, 1:100, or multiline titleblock Scale ... 1:100).
    # Locked C1: PDF-point-to-meter = (0.0254 / 72.0) * N.
    seen_denoms: set[int] = set()
    for m in re.finditer(r"\bSCALE\s*[:=]?\s*1\s*:\s*(\d{2,4})\b", text, flags=re.IGNORECASE):
        denom = float(m.group(1))
        if 10 <= denom <= 2000 and int(denom) not in seen_denoms:
            seen_denoms.add(int(denom))
            ratio_m_per_pt = round((0.0254 / 72.0) * denom, 6)
            candidates.append(
                ScaleCandidate(
                    source="pdf_scale_bar",
                    ratio_to_m=ratio_m_per_pt,
                    confidence=0.70,
                    evidence=f"Printed scale annotation '{m.group(0)}' (1:{int(denom)} -> {ratio_m_per_pt} m/pt)",
                )
            )
    if not seen_denoms and re.search(r"\bSCALE\b", text, flags=re.IGNORECASE):
        for m in re.finditer(r"(?m)^\s*1\s*:\s*(\d{2,4})\s*$", text):
            denom = float(m.group(1))
            if 10 <= denom <= 2000 and int(denom) not in seen_denoms:
                seen_denoms.add(int(denom))
                ratio_m_per_pt = round((0.0254 / 72.0) * denom, 6)
                candidates.append(
                    ScaleCandidate(
                        source="pdf_scale_bar",
                        ratio_to_m=ratio_m_per_pt,
                        confidence=0.65,
                        evidence=f"Standalone titleblock scale ratio '1:{int(denom)}' -> {ratio_m_per_pt} m/pt",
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


def _compute_page_raster_coverage(page: Any) -> tuple[int, float]:
    """Return (embedded_image_count, union_raster_coverage_ratio) in [0.0, 1.0].

    Feature 011 (N-H2): union of all clipped image rects, not the max single
    rect -- two 0.30 tiles covering 0.60 of the page are a scanned plan.
    Overlapping placements are counted once via shapely unary_union.
    """
    imgs = page.get_images(full=True) or []
    img_count = len(imgs)
    if img_count == 0:
        return 0, 0.0
    page_rect = page.rect
    page_area = float(page_rect.width) * float(page_rect.height)
    if page_area <= 0.0:
        return img_count, 0.0
    rect_polys: list[Any] = []
    seen_xrefs: set[int] = set()
    for img in imgs:
        try:
            xref = int(img[0])
        except (TypeError, ValueError, IndexError):
            continue
        if xref in seen_xrefs:
            continue
        seen_xrefs.add(xref)
        try:
            rects = page.get_image_rects(xref) or []
        except Exception:
            continue
        for r in rects:
            try:
                clipped = r & page_rect
                x0, y0, x1, y1 = float(clipped.x0), float(clipped.y0), float(clipped.x1), float(clipped.y1)
            except Exception:
                x0, y0, x1, y1 = float(r.x0), float(r.y0), float(r.x1), float(r.y1)
            if x1 > x0 and y1 > y0:
                rect_polys.append(box(x0, y0, x1, y1))
    if not rect_polys:
        return img_count, 0.0
    union_area = float(unary_union(rect_polys).area)
    return img_count, round(min(1.0, union_area / page_area), 4)


def _parse_pdf_cpu(
    path: Path,
    run_vision: bool = True,
    *,
    ocr_tile_dpi: int = DEFAULT_OCR_TILE_DPI,
    pdf_text_char_budget: int = DEFAULT_PDF_TEXT_CHAR_BUDGET,
) -> dict[str, Any]:
    max_pages = int(os.getenv("MAX_PDF_PAGES", str(DEFAULT_MAX_PDF_PAGES)))
    doc = pymupdf.open(str(path))
    texts: list[str] = []
    rendered_images: list[str] = []
    page_rendered_images: dict[int, str] = {}
    raster_page_indices: list[int] = []
    hybrid_page_indices: list[int] = []
    drawings_count = 0
    has_embedded_images = False
    total_embedded_image_count = 0
    max_image_coverage = 0.0  # union coverage (011); key kept for compatibility
    page_skip_warnings: list[str] = []
    tmp_dir = Path(".cache_renders")

    total_pages = len(doc)
    page_count = min(total_pages, max(1, max_pages))
    for page_idx in range(page_count):
        page = doc[page_idx]
        page_text = page.get_text("text").strip()
        if page_text:
            texts.append(page_text)
        drawings_count += len(page.get_drawings())
        img_count, page_union_cov = _compute_page_raster_coverage(page)
        total_embedded_image_count += img_count
        if page_union_cov > max_image_coverage:
            max_image_coverage = page_union_cov
        page_has_imgs = img_count > 0
        if page_has_imgs:
            has_embedded_images = True
        page_is_raster = len(page_text) < 25 and page_has_imgs
        # Feature 011 (N-H2): close the 25-99 char gap -- any page with real
        # embedded text plus a large raster is hybrid and gets OCR.
        page_is_hybrid = (
            len(page_text) >= 25
            and page_has_imgs
            and page_union_cov >= HYBRID_RASTER_COVERAGE_THRESHOLD
        )
        if page_is_raster:
            raster_page_indices.append(page_idx)
        elif page_is_hybrid:
            hybrid_page_indices.append(page_idx)
        elif page_has_imgs:
            # Warn on every OCR-skip path (small logo/stamp below threshold).
            page_skip_warnings.append(
                f"PDF_OCR_SKIPPED_PAGE: page {page_idx + 1} has {img_count} embedded image(s) with "
                f"union raster coverage {page_union_cov:.2f} < {HYBRID_RASTER_COVERAGE_THRESHOLD:.2f} "
                f"and {len(page_text)} embedded text chars; CPU PaddleOCR skipped for this page."
            )
        if (
            page_is_raster
            or page_is_hybrid
            or len(page_text) < 25
            or os.getenv("ENABLE_YOLO_GPU", "false").lower() == "true"
        ):
            tmp_dir.mkdir(parents=True, exist_ok=True)
            dpi = ocr_tile_dpi if (page_is_raster or page_is_hybrid) else 150
            img_path = tmp_dir / f"{path.stem}_p{page_idx + 1}.png"
            pix = page.get_pixmap(dpi=dpi)
            pix.save(str(img_path))
            img_str = str(img_path)
            rendered_images.append(img_str)
            page_rendered_images[page_idx] = img_str
    doc.close()

    joined_text = "\n".join(texts).strip()
    budget = max(1000, int(pdf_text_char_budget or DEFAULT_PDF_TEXT_CHAR_BUDGET))
    budgeted_text = joined_text[:budget]
    is_raster = len(joined_text) < 25 and has_embedded_images
    drawing_type = "pdf_raster" if is_raster else "pdf_vector"

    units_detected = _detect_pdf_units_strict(joined_text)

    warnings: list[str] = list(page_skip_warnings)
    if total_pages > page_count:
        warnings.append(
            f"PDF_PAGE_CAP_EXCEEDED: PDF has {total_pages} pages; processed first {page_count} page(s) "
            f"(omitted {total_pages - page_count} trailing page(s); MAX_PDF_PAGES={max_pages})."
        )
    if len(joined_text) > budget:
        warnings.append(
            f"PDF_TEXT_BUDGET_CAPPED: retained {budget} of {len(joined_text)} text characters."
        )
    if len(texts) < page_count and not is_raster:
        warnings.append(f"Mixed PDF: {len(raster_page_indices)} raster page(s) processed sequentially.")

    anchors = _detect_pdf_scale_anchors(joined_text, rendered_images)
    bar_ratios = [a.ratio_to_m for a in anchors if a.source == "pdf_scale_bar"]
    if bar_ratios and units_detected != "unknown":
        scale_factor_to_m = bar_ratios[0]
        scale_source = "pdf_scale_annotation"
        scale_verified = True
    elif units_detected == "mm":
        scale_factor_to_m = 0.001
        scale_source = "header"
        scale_verified = True
    elif units_detected == "cm":
        scale_factor_to_m = 0.01
        scale_source = "header"
        scale_verified = True
    elif units_detected == "m":
        scale_factor_to_m = 1.0
        scale_source = "header"
        scale_verified = True
    else:
        scale_factor_to_m = 1.0
        scale_source = "missing"
        scale_verified = False
        warnings.append("PDF lacks explicit scale/unit metadata; human verification required.")

    return {
        "file_path": str(path),
        "drawing_type": drawing_type,
        "units_detected": units_detected,
        "scale_factor_to_m": scale_factor_to_m,
        "scale_verified": scale_verified,
        "scale_source": scale_source,
        "candidate_scale_ratios": [a.model_dump() for a in anchors],
        "schedule_entries": [],
        "cpu_elements": [],
        "pdf_text": budgeted_text,
        "pdf_text_char_budget": budget,
        "dxf_texts": [],
        "drawings_count": drawings_count,
        "rendered_images": rendered_images,
        "page_rendered_images": page_rendered_images,
        "raster_page_indices": raster_page_indices,
        "hybrid_page_indices": hybrid_page_indices,
        "embedded_image_count": total_embedded_image_count,
        "max_image_coverage": max_image_coverage,
        "union_image_coverage": max_image_coverage,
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
            pdf_text_char_budget=parsed_req.pdf_text_char_budget,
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


def _get_cpu_paddleocr_impl():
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


_get_cpu_paddleocr = _get_cpu_paddleocr_impl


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


def _run_paddleocr_subprocess(
    image_paths: list[str],
    *,
    tile_enabled: bool = True,
    timeout_sec: int | None = None,
    max_dim: int | None = None,
) -> tuple[list[str], list[str]]:
    """Run CPU PaddleOCR inside crash-isolated ocr_worker.py subprocess."""
    if not image_paths:
        return [], []
    eff_timeout = int(timeout_sec if timeout_sec is not None else os.getenv("OCR_SUBPROCESS_TIMEOUT_SEC", str(OCR_SUBPROCESS_TIMEOUT_SEC)))
    eff_max_dim = int(max_dim if max_dim is not None else os.getenv("OCR_MAX_IMAGE_DIM", str(OCR_MAX_IMAGE_DIM)))
    targets = image_paths[: int(os.getenv("MAX_PDF_PAGES", str(DEFAULT_MAX_PDF_PAGES)))]
    payload = {
        "images": [str(p) for p in targets],
        "tile_enabled": bool(tile_enabled),
        "max_dim": eff_max_dim,
        "grid": 2,
        "overlap_frac": 0.15,
        "lang": "en",
        "ocr_version": os.getenv("PADDLE_OCR_VERSION", "PP-OCRv4"),
    }
    cpu_env = dict(os.environ)
    cpu_env["CUDA_VISIBLE_DEVICES"] = ""
    cpu_env["FLAGS_use_mkldnn"] = "0"
    cpu_env["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
    cpu_env["PYTHONIOENCODING"] = "utf-8"

    try:
        proc = subprocess.run(
            [sys.executable, str(_OCR_WORKER_PATH)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=eff_timeout,
            env=cpu_env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        msg = f"OCR_SUBPROCESS_TIMEOUT: PaddleOCR child exceeded {eff_timeout}s and was terminated."
        logger.warning(msg)
        return [], [msg]
    except Exception as exc:
        msg = f"OCR_SUBPROCESS_CRASHED: failed to spawn ocr_worker.py ({type(exc).__name__}: {exc})."
        logger.warning(msg)
        return [], [msg]

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        msg = f"OCR_SUBPROCESS_CRASHED: PaddleOCR child exited rc={proc.returncode} ({detail})."
        logger.warning(msg)
        return [], [msg]

    try:
        parsed = json.loads((proc.stdout or "").strip())
        if not isinstance(parsed, dict):
            raise ValueError("worker output is not a JSON object")
        lines = _dedupe_ocr_lines(list(parsed.get("lines") or []))[:60]
        warnings = [str(w) for w in (parsed.get("warnings") or [])]
        return lines, warnings
    except Exception as exc:
        msg = f"OCR_SUBPROCESS_CRASHED: invalid JSON stdout from ocr_worker.py ({exc})."
        logger.warning(msg)
        return [], [msg]


def _run_tiled_paddleocr_cpu(
    image_paths: list[str],
    *,
    tile_enabled: bool = True,
) -> list[str]:
    """Run PaddleOCR strictly on CPU (subprocess-isolated in production; honors patched _get_cpu_paddleocr in tests)."""
    _LAST_OCR_WARNINGS.clear()
    if not image_paths:
        return []

    # Preserve in-process path when unit tests explicitly patch _get_cpu_paddleocr.
    if _get_cpu_paddleocr is not _get_cpu_paddleocr_impl:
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
            _LAST_OCR_WARNINGS.append(
                f"OCR_CRASHED: in-process PaddleOCR failed ({type(exc).__name__}: {exc})."
            )
        return _dedupe_ocr_lines(raw_lines)[:60]

    lines, ocr_warnings = _run_paddleocr_subprocess(image_paths, tile_enabled=tile_enabled)
    _LAST_OCR_WARNINGS.extend(ocr_warnings)
    return lines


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
    page_rendered_images: dict[int, str] = data.get("page_rendered_images") or {}
    yolo_notes: list[str] = []
    ocr_lines: list[str] = []

    hybrid_ocr_triggered = False
    if data.get("run_vision"):
        if images:
            yolo_notes = _run_yolo_sequential(images)
        pdf_text_len = len(str(data.get("pdf_text") or "").strip())
        embedded_image_count = int(data.get("embedded_image_count", 0) or 0)
        # Union raster coverage (011/N-H2); max_image_coverage kept as alias.
        coverage = float(
            data.get("union_image_coverage", data.get("max_image_coverage", 0.0)) or 0.0
        )
        raster_idxs = list(data.get("raster_page_indices") or [])
        hybrid_idxs = list(data.get("hybrid_page_indices") or [])
        drawing_type = str(data.get("drawing_type") or "")
        ocr_targets: list[str] = []
        use_tiling = False

        def _warn_once(msg: str) -> None:
            if msg not in data["warnings"]:
                data["warnings"].append(msg)

        if drawing_type == "pdf_raster":
            ocr_targets = images
            use_tiling = True
            if not ocr_targets:
                _warn_once(
                    "OCR_SKIPPED_NO_RENDER: raster PDF has no rendered page image; "
                    "CPU PaddleOCR skipped and scale downgraded."
                )
                data["scale_verified"] = False
        elif raster_idxs or hybrid_idxs:
            # Exact page->render mapping (int or JSON-string keys); positional
            # fallback only for legacy payloads without a page map, so a sparse
            # render list can never OCR the wrong page while claiming hybrid.
            target_idxs = sorted(set(raster_idxs) | set(hybrid_idxs))
            missing_idxs: list[int] = []
            for idx in target_idxs:
                rendered = page_rendered_images.get(idx, page_rendered_images.get(str(idx)))  # type: ignore[arg-type]
                if rendered:
                    ocr_targets.append(rendered)
                elif not page_rendered_images and 0 <= idx < len(images):
                    ocr_targets.append(images[idx])
                else:
                    missing_idxs.append(idx)
            use_tiling = True
            if hybrid_idxs:
                hybrid_ocr_triggered = True
                _warn_once(
                    f"HYBRID_PDF_OCR_TRIGGERED: detected embedded raster union coverage {coverage:.2f} "
                    f"(>= {HYBRID_RASTER_COVERAGE_THRESHOLD:.2f}) alongside {pdf_text_len} embedded text chars "
                    f"on page(s) {[i + 1 for i in hybrid_idxs]}; running CPU PaddleOCR."
                )
            if missing_idxs:
                _warn_once(
                    f"OCR_TARGET_MISSING: no rendered image for page(s) {[i + 1 for i in missing_idxs]}; "
                    "CPU PaddleOCR skipped for those page(s)."
                )
                if hybrid_idxs:
                    data["scale_verified"] = False
        elif (
            drawing_type == "pdf_vector"
            and pdf_text_len >= 25
            and embedded_image_count > 0
            and coverage >= HYBRID_RASTER_COVERAGE_THRESHOLD
        ):
            # 25-99 char gap closed (011/N-H2) even for payloads without page indices.
            hybrid_ocr_triggered = True
            ocr_targets = images
            use_tiling = True
            _warn_once(
                f"HYBRID_PDF_OCR_TRIGGERED: detected embedded raster union coverage {coverage:.2f} "
                f"(>= {HYBRID_RASTER_COVERAGE_THRESHOLD:.2f}) alongside {pdf_text_len} embedded text chars; "
                "running CPU PaddleOCR."
            )
            if not ocr_targets:
                _warn_once(
                    "HYBRID_OCR_SKIPPED_NO_RENDER: hybrid PDF has no rendered page image; "
                    "CPU PaddleOCR skipped and scale downgraded."
                )
                data["scale_verified"] = False
        elif drawing_type == "pdf_vector" and pdf_text_len >= 25:
            # Pure vector, or vector with small logo/stamp: skip, but always warn.
            _warn_once(
                f"VECTOR_PDF_OCR_SKIPPED: skipped CPU PaddleOCR on vector PDF "
                f"({pdf_text_len} embedded text chars, {embedded_image_count} image(s), "
                f"union_coverage={coverage:.2f} < {HYBRID_RASTER_COVERAGE_THRESHOLD:.2f})."
            )
        elif drawing_type.startswith("pdf"):
            # Short-text PDF: OCR the rendered page(s) if any, else warn the skip.
            ocr_targets = images
            use_tiling = False
            if not ocr_targets:
                # Distinct gating code: with <25 text chars and no render,
                # OCR was the only evidence path -- never the benign
                # zero-image VECTOR_PDF_OCR_SKIPPED.
                _warn_once(
                    f"OCR_SKIPPED_NO_RENDER: short-text PDF ({pdf_text_len} embedded "
                    f"text chars, {embedded_image_count} image(s), "
                    f"union_coverage={coverage:.2f}) has no rendered page image; "
                    "CPU PaddleOCR skipped and scale downgraded."
                )
                data["scale_verified"] = False
        else:
            ocr_targets = images
            use_tiling = False
        if ocr_targets:
            ocr_lines = _run_tiled_paddleocr_cpu(ocr_targets, tile_enabled=use_tiling)
        for ow in list(_LAST_OCR_WARNINGS):
            if ow not in data["warnings"]:
                data["warnings"].append(ow)
        _LAST_OCR_WARNINGS.clear()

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
        ocr_units = _detect_pdf_units_strict(joined_ocr)
        ocr_u = joined_ocr.upper()
        if "UNKNOWN UNITS" in ocr_u or "MISSING" in ocr_u or "UNSCALED" in ocr_u:
            data["units_detected"] = "unknown"
            data["scale_verified"] = False
            msg = "OCR detected missing/unscaled unit annotation; human verification required."
            if msg not in data["warnings"]:
                data["warnings"].append(msg)
        elif data.get("units_detected") == "unknown" and ocr_units in {"m", "mm"}:
            data["units_detected"] = ocr_units
            data["scale_factor_to_m"] = 0.001 if ocr_units == "mm" else 1.0
            data["scale_verified"] = True
            data["scale_source"] = "ocr_text"
    # Independent if, never elif: partial multi-page OCR (page-1 text plus a
    # page-2 crash) must still downgrade, and a crash wins over any
    # OCR-text units upgrade above.
    if any(
        w.startswith(("OCR_SUBPROCESS_CRASHED", "OCR_SUBPROCESS_TIMEOUT", "OCR_CRASHED"))
        for w in data["warnings"]
    ) and (
        data.get("drawing_type") == "pdf_raster"
        or hybrid_ocr_triggered
        or bool(data.get("hybrid_page_indices"))
    ):
        # OCR crash downgrades raster AND hybrid scale (011/N-H2): embedded
        # title-block text alone must not keep a scanned plan "verified".
        data["scale_verified"] = False
        if data.get("drawing_type") == "pdf_raster":
            data["units_detected"] = "unknown"
            data["scale_source"] = "ocr_failed"
        else:
            data["scale_source"] = "ocr_failed_hybrid"
            msg = (
                "HYBRID_OCR_FAILED_DOWNGRADED: CPU PaddleOCR failed on hybrid page(s); "
                "scale_verified downgraded pending human review."
            )
            if msg not in data["warnings"]:
                data["warnings"].append(msg)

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
            "2. If cpu_elements is empty, extract architectural elements explicitly stated in pdf_text/ocr_notes: "
            "classify joinery-schedule doors/windows as category='door'/'window' with unit='nos' (never as 'wall' in m), "
            "and only emit room/terrace/slab elements when an explicit quantity or count is present.\n"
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

    # Feature 008: Zero-geometry DXF cover/annotation sheets short-circuit WITHOUT calling qwen2.5:3b.
    if payload.get("drawing_type") == "dxf" and not raw_cpu_els:
        warnings_out = list(payload.get("warnings", []))
        msg = "NO_ARCHITECTURAL_ELEMENTS: DXF contains zero billable architectural geometry (cover/title/annotation sheet)."
        if msg not in warnings_out:
            warnings_out.append(msg)
        return RawCADInventory(
            file_path=payload["file_path"],
            drawing_type=payload["drawing_type"],
            units_detected=payload["units_detected"],
            scale_factor_to_m=payload["scale_factor_to_m"],
            elements=[],
            ocr_notes=payload.get("ocr_notes", [])[:30],
            warnings=warnings_out,
            scale_verified=bool(payload.get("scale_verified", False)),
            scale_source=str(payload.get("scale_source", "header")),
            candidate_scale_ratios=candidates,
            schedule_entries=schedules,
        )

    pdf_budget = max(1000, int(payload.get("pdf_text_char_budget", DEFAULT_PDF_TEXT_CHAR_BUDGET)))
    compacted_pdf_text = _compact_pdf_text_for_llm(payload.get("pdf_text", ""), pdf_budget)
    compact_payload = {
        "file_path": payload["file_path"],
        "drawing_type": payload["drawing_type"],
        "units_detected": payload["units_detected"],
        "scale_factor_to_m": payload["scale_factor_to_m"],
        "cpu_elements": raw_cpu_els,
        "dxf_texts": payload.get("dxf_texts", [])[:15],
        "pdf_text": compacted_pdf_text,
        "ocr_notes": payload.get("ocr_notes", [])[:25],
        "warnings": payload.get("warnings", []),
    }

    intake_timeout_sec = safe_env_float(
        "OLLAMA_INTAKE_TIMEOUT_SEC", DEFAULT_OLLAMA_INTAKE_TIMEOUT_SEC, min_val=0.05
    )
    intake_num_predict = safe_env_int("OLLAMA_INTAKE_NUM_PREDICT", 1024, min_val=256)

    inv: RawCADInventory | None = None
    llm: Any = None
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    timed_out = False
    try:
        llm = build_chat_ollama(
            temperature=0.0,
            timeout_sec=intake_timeout_sec,
            num_predict=intake_num_predict,
        )
        chain = INTAKE_PROMPT | llm.with_structured_output(RawCADInventory, method="json_schema")
        payload_arg = {"payload_json": json.dumps(compact_payload, separators=(",", ":"))}
        # Enforce a hard wall-clock deadline because ChatOllama streams NDJSON tokens
        # (httpx.Timeout.read only bounds idle gaps between chunks, not total generation time).
        future = executor.submit(chain.invoke, payload_arg)
        result = future.result(timeout=intake_timeout_sec)
        if isinstance(result, RawCADInventory):
            inv = result
    except (httpx.TimeoutException, TimeoutError) as exc:
        timed_out = True
        # Abort the underlying streaming httpx socket immediately so Ollama stops GPU generation.
        raw_http = getattr(getattr(llm, "_client", None), "_client", None)
        if raw_http is not None and hasattr(raw_http, "close"):
            try:
                raw_http.close()
            except Exception:
                pass
        logger.warning("PDF LLM intake timed out after %.1fs: %s", intake_timeout_sec, exc)
        warnings_out = list(payload.get("warnings", []))
        warnings_out.append(
            f"PDF_LLM_TIMEOUT: Ollama structured intake exceeded {intake_timeout_sec:.0f}s "
            f"wall-clock timeout ({type(exc).__name__}); escalating to human review."
        )
        # Locked C1 Option A: fail closed with empty elements so validator routes to HITL.
        if payload.get("units_detected") != "unknown":
            msg = "NO_ARCHITECTURAL_ELEMENTS: PDF structured intake timed out before elements could be verified."
            if msg not in warnings_out:
                warnings_out.append(msg)
        return RawCADInventory(
            file_path=payload["file_path"],
            drawing_type=payload["drawing_type"],
            units_detected=payload["units_detected"],
            scale_factor_to_m=payload["scale_factor_to_m"],
            elements=[],
            ocr_notes=payload.get("ocr_notes", [])[:30],
            warnings=warnings_out,
            scale_verified=bool(payload.get("scale_verified", False)),
            scale_source=str(payload.get("scale_source", "header")),
            candidate_scale_ratios=candidates,
            schedule_entries=schedules,
        )
    except Exception as exc:
        logger.warning("qwen2.5:3b intake structured output failed, using deterministic fallback: %s", exc)
        payload["warnings"].append(f"LLM intake structured output fallback used: {type(exc).__name__}")
    finally:
        executor.shutdown(wait=not timed_out, cancel_futures=True)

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
        # Feature 010 (#3): Unconditionally lock deterministic units/scale metadata so the LLM
        # cannot relabel units_detected or upgrade scale_verified from False to True.
        inv.file_path = payload["file_path"]
        inv.drawing_type = payload["drawing_type"]
        inv.units_detected = payload["units_detected"]
        inv.scale_factor_to_m = payload["scale_factor_to_m"]
        inv.scale_verified = bool(payload.get("scale_verified", False))
        inv.scale_source = str(payload.get("scale_source", "header"))
        inv.candidate_scale_ratios = candidates
        inv.schedule_entries = schedules
        if payload["units_detected"] == "unknown" and not payload.get("cpu_elements"):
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

    # Feature 010 (H8): Explicitly flag empty PDFs with known units for NO_ELEMENTS_REVIEW.
    if (
        inv.drawing_type in {"pdf_vector", "pdf_raster"}
        and not inv.elements
        and inv.units_detected != "unknown"
    ):
        msg = "NO_ARCHITECTURAL_ELEMENTS: PDF contains zero billable architectural elements; human review required."
        if msg not in inv.warnings:
            inv.warnings.append(msg)

    return inv


# Linear LangChain LCEL intake pipeline (exposed directly via LangServe /parse/playground).
intake_chain = (
    RunnableLambda(parse_geometry_cpu).with_config(run_name="parse_geometry_cpu")
    | RunnableLambda(run_sequential_vision_and_ocr).with_config(
        run_name="sequential_vision_and_ocr"
    )
    | RunnableLambda(_normalize_inventory).with_config(run_name="ollama_structured_inventory")
).with_types(input_type=IntakeRequest, output_type=RawCADInventory)
