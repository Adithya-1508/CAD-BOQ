"""CPU-only .svg visual traceability overlay renderer (zero matplotlib, zero new pip deps).

- DXF / DWG: Uses ezdxf.addons.drawing.svg.SVGBackend to render the vector drawing, then
  injects a color-coded trade legend and BOQ_ITEM_ID callout badges.
- PDF: Uses PyMuPDF page dimensions + lightweight vector outline/page-bounds SVG overlay
  with trade color-coding and stamped BOQ_ITEM_ID badges.
"""

from __future__ import annotations

import base64
import html
import logging
import math
import os
import re
import tempfile
import time
from pathlib import Path

import ezdxf
import pymupdf
from ezdxf.addons.drawing import Frontend, RenderContext, layout
from ezdxf.addons.drawing.svg import SVGBackend

from schemas import BOQEstimate, RawCADInventory

logger = logging.getLogger(__name__)

MAX_SVG_BYTES = int(os.getenv("MAX_SVG_BYTES", str(120 * 1024)))
_SIMPLIFIED_EXCLUDED_TOKENS = ("-PATT", "_PATT", "ANNO", "TTLB", "NPLT", "FURN", "SITE")


def _compact_svg_numbers(svg_text: str) -> str:
    """Round verbose decimal coordinates and collapse redundant whitespace to trim SVG payload."""
    compacted = re.sub(r"(-?\d+\.\d)\d+", r"\1", svg_text)
    compacted = re.sub(r"[ \t]{2,}", " ", compacted)
    return compacted


def _build_wireframe_svg(
    msp,
    *,
    max_primitives: int = 600,
) -> tuple[str, str]:
    """Build a compact trade-priority SVG wireframe from DXF modelspace entities."""
    segs: list[tuple[str, list[tuple[float, float]]]] = []
    min_x, min_y = float("inf"), float("inf")
    max_x, max_y = float("-inf"), float("-inf")

    def _color_for_layer(layer_u: str) -> str:
        if any(k in layer_u for k in ("WALL", "PAREDE", "MURO")):
            return "#E53935"
        if any(k in layer_u for k in ("DOOR", "ABERTURA", "PUERTA")):
            return "#1E88E5"
        if any(k in layer_u for k in ("WIN", "GLAZ", "JANELA", "VENTANA")):
            return "#00ACC1"
        if any(k in layer_u for k in ("ROOM", "FLR", "PISO")):
            return "#43A047"
        return "#64748B"

    def _priority(layer_u: str) -> int:
        if any(k in layer_u for k in ("WALL", "PAREDE", "MURO")):
            return 0
        if any(k in layer_u for k in ("DOOR", "ABERTURA", "PUERTA", "WIN", "GLAZ", "JANELA")):
            return 1
        if any(k in layer_u for k in ("ROOM", "FLR", "PISO")):
            return 2
        return 3

    collected: list[tuple[int, str, list[tuple[float, float]]]] = []
    for ent in msp:
        et = ent.dxftype()
        if et not in {"LINE", "LWPOLYLINE", "ARC", "CIRCLE"}:
            continue
        lu = str(ent.dxf.layer).upper()
        if lu == "DEFPOINTS" or any(tok in lu for tok in _SIMPLIFIED_EXCLUDED_TOKENS):
            continue
        pts: list[tuple[float, float]] = []
        if et == "LINE":
            pts = [(float(ent.dxf.start.x), float(ent.dxf.start.y)), (float(ent.dxf.end.x), float(ent.dxf.end.y))]
        elif et == "LWPOLYLINE":
            raw = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
            if raw:
                pts = raw + ([raw[0]] if ent.closed and len(raw) >= 3 else [])
        elif et == "ARC":
            cx, cy = float(ent.dxf.center.x), float(ent.dxf.center.y)
            r = float(ent.dxf.radius)
            a0 = float(ent.dxf.start_angle)
            a1 = float(ent.dxf.end_angle)
            span = (a1 - a0) % 360.0 or 360.0
            steps = 6
            pts = [
                (
                    cx + r * math.cos(math.radians(a0 + span * k / steps)),
                    cy + r * math.sin(math.radians(a0 + span * k / steps)),
                )
                for k in range(steps + 1)
            ]
        elif et == "CIRCLE":
            cx, cy = float(ent.dxf.center.x), float(ent.dxf.center.y)
            r = float(ent.dxf.radius)
            pts = [
                (cx + r * math.cos(math.radians(30 * k)), cy + r * math.sin(math.radians(30 * k)))
                for k in range(13)
            ]
        if len(pts) < 2:
            continue
        collected.append((_priority(lu), _color_for_layer(lu), pts))

    collected.sort(key=lambda item: item[0])
    for _, col, pts in collected[:max_primitives]:
        for x, y in pts:
            if x < min_x:
                min_x = x
            if x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            if y > max_y:
                max_y = y
        segs.append((col, pts))

    if not segs or not math.isfinite(min_x):
        return "0 0 100 100", ""

    w = max(1.0, max_x - min_x)
    h = max(1.0, max_y - min_y)
    pad = 0.04 * max(w, h)
    # Normalize into 700x560 canvas (flip Y for CAD -> SVG upright orientation)
    sx = 680.0 / (w + 2 * pad)
    sy = 540.0 / (h + 2 * pad)
    sc = min(sx, sy)

    def _map(x: float, y: float) -> tuple[float, float]:
        mx = 10.0 + (x - min_x + pad) * sc
        my = 550.0 - (y - min_y + pad) * sc
        return mx, my

    by_color: dict[str, list[str]] = {}
    for col, pts in segs:
        cmds: list[str] = []
        for idx, (x, y) in enumerate(pts):
            mx, my = _map(x, y)
            cmds.append(f"{'M' if idx == 0 else 'L'}{mx:.1f},{my:.1f}")
        by_color.setdefault(col, []).append("".join(cmds))

    paths = [
        f'<path d="{" ".join(ds)}" fill="none" stroke="{col}" stroke-width="1.2" stroke-opacity="0.9"/>'
        for col, ds in by_color.items()
    ]
    return "0 0 700 560", "\n".join(paths)


TRADE_COLORS: dict[str, str] = {
    "wall": "#E53935",
    "door": "#1E88E5",
    "window": "#00ACC1",
    "room": "#43A047",
    "slab": "#6D4C41",
    "flooring": "#2E7D32",
    "ceiling": "#8E24AA",
    "fixture": "#FB8C00",
    "other": "#546E7A",
}


def _build_badge_and_legend_group(
    *,
    boq: BOQEstimate,
    inventory: RawCADInventory | None,
    panel_x: float = 746.0,
    panel_w: float = 300.0,
) -> str:
    """Build valid XML SVG <g> containing stacked BOQ_ITEM_ID callout badges and a compact Trade Legend."""
    parts: list[str] = [
        '<g id="boq-overlay-legend-and-tags" font-family="Segoe UI, Arial, sans-serif">',
    ]

    # Top card: BOQ Item Tags (or HITL review banner when unmapped) — dark blueprint palette
    max_badges = min(len(boq.items), 20)
    cur_y = 14.0
    if max_badges > 0:
        box_h = 34 + max_badges * 22
        parts.append(
            f'<rect x="{panel_x:.1f}" y="{cur_y:.1f}" width="{panel_w:.1f}" height="{box_h}" '
            'rx="6" fill="#0f172a" fill-opacity="0.96" stroke="#334155" stroke-width="1.2"/>'
        )
        parts.append(
            f'<text x="{panel_x + 12:.1f}" y="{cur_y + 20:.1f}" font-size="11.5" font-weight="bold" fill="#e2e8f0">'
            f'BOQ Item Tags ({len(boq.items)} items)</text>'
        )
        for i, it in enumerate(boq.items[:max_badges]):
            color = TRADE_COLORS.get(it.category, "#546E7A")
            by = cur_y + 39 + i * 22
            item_tag = f"BOQ-{it.item_no:03d}"
            cat_esc = html.escape(it.category)
            label = html.escape(f"{it.element_id} | {it.rate_code} ({it.quantity} {it.unit})")
            parts.append(
                f'<g class="boq-tag" data-item-no="{it.item_no}" data-boq-tag="{item_tag}" '
                f'data-category="{cat_esc}" style="cursor:pointer">'
            )
            parts.append(
                f'<rect class="boq-tag-bg" x="{panel_x + 6:.1f}" y="{by - 13:.1f}" width="{panel_w - 12:.1f}" height="20" rx="3" fill="transparent"/>'
            )
            parts.append(
                f'<rect x="{panel_x + 10:.1f}" y="{by - 11:.1f}" width="54" height="16" rx="3" fill="{color}"/>'
            )
            parts.append(
                f'<text x="{panel_x + 14:.1f}" y="{by:.1f}" font-size="9" font-weight="bold" fill="#FFFFFF">{item_tag}</text>'
            )
            parts.append(
                f'<text x="{panel_x + 70:.1f}" y="{by:.1f}" font-size="9.5" fill="#e2e8f0">{label}</text>'
            )
            parts.append("</g>")
        cur_y += box_h + 12.0
    else:
        warn = html.escape(
            (inventory.warnings[0][:56] if (inventory and inventory.warnings) else "No BOQ items mapped (HITL review)")
        )
        parts.append(
            f'<rect x="{panel_x:.1f}" y="{cur_y:.1f}" width="{panel_w:.1f}" height="56" '
            'rx="6" fill="#0f172a" stroke="#f59e0b" stroke-width="1.4"/>'
        )
        parts.append(
            f'<text x="{panel_x + 12:.1f}" y="{cur_y + 23:.1f}" font-size="11.5" font-weight="bold" fill="#fcd34d">'
            'HITL REVIEW REQUIRED</text>'
        )
        parts.append(
            f'<text x="{panel_x + 12:.1f}" y="{cur_y + 41:.1f}" font-size="9.5" fill="#e2e8f0">{warn}</text>'
        )
        cur_y += 68.0

    # Bottom compact 2-column Trade Legend card — dark blueprint palette
    trades = list(TRADE_COLORS.items())
    rows_n = (len(trades) + 1) // 2
    leg_h = 34 + rows_n * 18
    parts.append(
        f'<rect x="{panel_x:.1f}" y="{cur_y:.1f}" width="{panel_w:.1f}" height="{leg_h}" '
        'rx="6" fill="#0f172a" fill-opacity="0.96" stroke="#334155" stroke-width="1.2"/>'
    )
    parts.append(
        f'<text x="{panel_x + 12:.1f}" y="{cur_y + 20:.1f}" font-size="11.5" font-weight="bold" fill="#e2e8f0">BOQ Trade Legend</text>'
    )
    for idx, (trade, color) in enumerate(trades):
        col_i = idx % 2
        row_i = idx // 2
        lx = panel_x + 12 + col_i * 142
        ly = cur_y + 39 + row_i * 18
        parts.append(f'<rect x="{lx:.1f}" y="{ly - 9:.1f}" width="11" height="11" rx="2" fill="{color}"/>')
        parts.append(f'<text x="{lx + 17:.1f}" y="{ly + 1:.1f}" font-size="10.2" fill="#e2e8f0">{html.escape(trade)}</text>')

    parts.append("</g>")
    return "\n".join(parts)


def _extract_svg_viewbox_and_body(svg_text: str) -> tuple[str, str]:
    """Extract inner viewBox and body from ezdxf SVGBackend output (handles 1e6 coordinate space)."""
    vb = "0 0 1000000 707071"
    m_vb = re.search(r'<svg[^>]*\bviewBox="([^"]+)"', svg_text)
    if m_vb:
        vb = m_vb.group(1)
    if "<svg" in svg_text and "</svg>" in svg_text:
        start_gt = svg_text.find(">", svg_text.find("<svg")) + 1
        end_tag = svg_text.rfind("</svg>")
        inner = svg_text[start_gt:end_tag]
        # Upgrade pure dark-blue strokes (#0000ff) to bright cyan-blue so room outlines pop on dark CAD canvas.
        inner = inner.replace("stroke: #0000ff;", "stroke: #38bdf8;")
        # Boost ultra-thin line strokes slightly for crisp readability at 720px CAD panel width.
        inner = re.sub(r"stroke-width:\s*([0-9]+);", lambda m: f"stroke-width: {max(int(m.group(1)), 2400)};", inner)
        # Align inner canvas fill with dark blueprint palette.
        inner = inner.replace('fill="#212830"', 'fill="#101b29"')
        return vb, inner
    return vb, ""


def _render_dxf_svg(dxf_path: Path, boq: BOQEstimate, inventory: RawCADInventory | None) -> str:
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()

    max_badges = min(len(boq.items), 20)
    est_panel_h = (34 + max_badges * 22 + 12 if max_badges > 0 else 68) + 34 + 5 * 18 + 28
    canvas_h = max(620, est_panel_h)
    overlay_group = _build_badge_and_legend_group(boq=boq, inventory=inventory, panel_x=746.0, panel_w=300.0)
    title = html.escape(dxf_path.name)

    def _wrap(inner_vb: str, inner_body: str, note: str = "") -> str:
        note_tag = f" [{html.escape(note)}]" if note else ""
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1060 {canvas_h}" width="1060" height="{canvas_h}">\n'
            f'<rect width="1060" height="{canvas_h}" fill="#0F172A"/>\n'
            f'<rect x="14" y="14" width="718" height="{canvas_h - 28}" rx="6" fill="#101B29" stroke="#2E4C6F" stroke-width="1.4"/>\n'
            f'<text x="26" y="34" font-family="Segoe UI, Arial, sans-serif" font-size="11.5" font-weight="bold" fill="#7DD3FC">DXF Plan: {title}{note_tag}</text>\n'
            f'<svg x="22" y="42" width="702" height="{canvas_h - 64}" viewBox="{inner_vb}" preserveAspectRatio="xMidYMid meet">\n'
            f"{inner_body}\n"
            "</svg>\n"
            f"{overlay_group}\n"
            "</svg>\n"
        )

    # Stage 1: Full ezdxf SVGBackend render for compact drawings.
    backend = SVGBackend()
    Frontend(RenderContext(doc), backend).draw_layout(msp, finalize=True)
    page = layout.Page(297, 210, layout.Units.mm, margins=layout.Margins.all(10))
    svg_text = backend.get_string(page)
    inner_vb, inner_body = _extract_svg_viewbox_and_body(svg_text)

    if inner_body:
        full_svg = _wrap(inner_vb, inner_body)
        if len(full_svg.encode("utf-8")) <= MAX_SVG_BYTES:
            return full_svg
        compacted = _compact_svg_numbers(full_svg)
        if len(compacted.encode("utf-8")) <= MAX_SVG_BYTES:
            return compacted

    # Stage 2: Compact trade-priority wireframe (<= 600 primitives, 1-decimal coords).
    for cap in (600, 300, 120):
        wf_vb, wf_body = _build_wireframe_svg(msp, max_primitives=cap)
        if wf_body:
            wf_svg = _compact_svg_numbers(_wrap(wf_vb, wf_body, note="SVG_SIMPLIFIED"))
            if len(wf_svg.encode("utf-8")) <= MAX_SVG_BYTES:
                logger.info(
                    "SVG_SIMPLIFIED: %s reduced to %d bytes (cap=%d)",
                    dxf_path.name,
                    len(wf_svg.encode("utf-8")),
                    cap,
                )
                return wf_svg

    # Stage 3: Minimal schematic box fallback guaranteed <= MAX_SVG_BYTES.
    fallback_body = (
        '<rect x="40" y="40" width="620" height="480" rx="4" fill="none" stroke="#38BDF8" stroke-width="2" stroke-dasharray="6 4"/>'
        '<text x="350" y="280" text-anchor="middle" font-family="Segoe UI, Arial, sans-serif" font-size="14" fill="#94A3B8">'
        'Simplified CAD Bounding Box (SVG_SIMPLIFIED)</text>'
    )
    return _wrap("0 0 700 560", fallback_body, note="SVG_SIMPLIFIED")


def _render_pdf_svg(pdf_path: Path, boq: BOQEstimate, inventory: RawCADInventory | None) -> str:
    doc = pymupdf.open(str(pdf_path))
    img_b64 = ""
    vec_elems: list[str] = []
    try:
        page = doc[0]
        rect = page.rect
        pw = max(1.0, float(rect.width))
        ph = max(1.0, float(rect.height))
        # CPU-only rasterization (~135 DPI, capped to 1200 px max dimension to keep SVG lightweight).
        scale = min(135.0 / 72.0, 1200.0 / pw, 1200.0 / ph)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        img_b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
        drawings = page.get_drawings()
        for d in drawings[:300]:
            r = d.get("rect")
            if r is None:
                continue
            if r.width >= pw * 0.98 and r.height >= ph * 0.98:
                continue
            vec_elems.append(
                f'<rect x="{r.x0:.1f}" y="{r.y0:.1f}" width="{max(1.0, r.width):.1f}" '
                f'height="{max(1.0, r.height):.1f}" fill="none" stroke="#38BDF8" stroke-opacity="0.32" stroke-width="0.9"/>'
            )
        title = html.escape(pdf_path.name)
    finally:
        doc.close()

    max_badges = min(len(boq.items), 20)
    est_panel_h = (34 + max_badges * 22 + 12 if max_badges > 0 else 68) + 34 + 5 * 18 + 28
    canvas_h = max(620, est_panel_h)
    overlay_group = _build_badge_and_legend_group(boq=boq, inventory=inventory, panel_x=746.0, panel_w=300.0)
    image_tag = (
        f'<image x="0" y="0" width="{pw:.1f}" height="{ph:.1f}" '
        f'href="data:image/png;base64,{img_b64}" preserveAspectRatio="xMidYMid meet"/>\n'
        if img_b64
        else ""
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1060 {canvas_h}" width="1060" height="{canvas_h}">\n'
        f'<rect width="1060" height="{canvas_h}" fill="#0F172A"/>\n'
        f'<rect x="14" y="14" width="718" height="{canvas_h - 28}" rx="6" fill="#101B29" stroke="#334155" stroke-width="1.4"/>\n'
        f'<text x="26" y="34" font-family="Segoe UI, Arial, sans-serif" font-size="11.5" font-weight="bold" fill="#7DD3FC">PDF Sheet: {title}</text>\n'
        f'<svg x="22" y="44" width="702" height="{canvas_h - 66}" viewBox="0 0 {pw:.1f} {ph:.1f}" preserveAspectRatio="xMidYMid meet">\n'
        f'<rect x="0" y="0" width="{pw:.1f}" height="{ph:.1f}" fill="#FFFFFF" stroke="#475569" stroke-width="1.4"/>\n'
        f"{image_tag}"
        + "\n".join(vec_elems)
        + "\n</svg>\n"
        f"{overlay_group}\n"
        "</svg>\n"
    )


def render_traceability_overlay(
    *,
    file_path: str | Path,
    inventory: RawCADInventory | None,
    boq: BOQEstimate,
    out_dir: str | Path,
    thread_id: str,
) -> Path:
    """Render a standalone trade-color-coded .svg overlay with BOQ_ITEM_ID tags (CPU-only)."""
    src = Path(file_path)
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    svg_path = target_dir / f"{thread_id}_overlay.svg"

    try:
        if src.exists() and src.suffix.lower() == ".dxf":
            svg_content = _render_dxf_svg(src, boq, inventory)
        elif src.exists() and src.suffix.lower() == ".pdf":
            svg_content = _render_pdf_svg(src, boq, inventory)
        else:
            overlay_group = _build_badge_and_legend_group(boq=boq, inventory=inventory)
            svg_content = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1060 620" width="1060" height="620">\n'
                '<rect width="1060" height="620" fill="#0F172A"/>\n'
                f"{overlay_group}\n"
                "</svg>\n"
            )
    except Exception as exc:
        logger.warning("Fallback SVG overlay used for %s: %s", src, exc)
        overlay_group = _build_badge_and_legend_group(boq=boq, inventory=inventory)
        svg_content = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1060 620" width="1060" height="620">\n'
            '<rect width="1060" height="620" fill="#0F172A"/>\n'
            f"{overlay_group}\n"
            "</svg>\n"
        )

    fd, tmp_name = tempfile.mkstemp(
        dir=str(target_dir),
        prefix=f".{thread_id}_",
        suffix=".tmp.svg",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(svg_content)
            fh.flush()
            os.fsync(fh.fileno())
        replaced = False
        last_perm_err: PermissionError | None = None
        for attempt in range(1, 6):
            try:
                os.replace(tmp_path, svg_path)
                replaced = True
                break
            except PermissionError as exc:
                last_perm_err = exc
                time.sleep(0.15 * attempt)
        if not replaced:
            logger.warning(
                "os.replace locked for %s (%s); falling back to direct write.",
                svg_path,
                last_perm_err,
            )
            svg_path.write_text(svg_content, encoding="utf-8")
            tmp_path.unlink(missing_ok=True)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return svg_path
