"""CPU-only .svg visual traceability overlay renderer (zero matplotlib, zero new pip deps).

- DXF / DWG: Uses ezdxf.addons.drawing.svg.SVGBackend to render the vector drawing, then
  injects a color-coded trade legend and BOQ_ITEM_ID callout badges.
- PDF: Uses PyMuPDF page dimensions + lightweight vector outline/page-bounds SVG overlay
  with trade color-coding and stamped BOQ_ITEM_ID badges.
"""

from __future__ import annotations

import html
import logging
from pathlib import Path

import ezdxf
import pymupdf
from ezdxf.addons.drawing import Frontend, RenderContext, layout
from ezdxf.addons.drawing.svg import SVGBackend

from schemas import BOQEstimate, RawCADInventory

logger = logging.getLogger(__name__)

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
    width: float = 1000.0,
    height: float = 700.0,
) -> str:
    """Build valid XML SVG <g> containing a trade color legend and BOQ_ITEM_ID badges."""
    parts: list[str] = [
        '<g id="boq-overlay-legend-and-tags" font-family="Segoe UI, Arial, sans-serif">',
        f'<rect x="12" y="12" width="235" height="{36 + len(TRADE_COLORS) * 18}" '
        'rx="6" fill="#FFFFFF" fill-opacity="0.92" stroke="#1F4E78" stroke-width="1.2"/>',
        '<text x="24" y="32" font-size="12" font-weight="bold" fill="#1F4E78">BOQ Trade Legend</text>',
    ]
    for idx, (trade, color) in enumerate(TRADE_COLORS.items()):
        ly = 50 + idx * 18
        parts.append(f'<rect x="24" y="{ly - 9}" width="12" height="12" rx="2" fill="{color}"/>')
        parts.append(f'<text x="42" y="{ly + 1}" font-size="10.5" fill="#222222">{html.escape(trade)}</text>')

    # Stamp BOQ_ITEM_ID callout badges on the right margin strip so labels never collide with geometry.
    badge_x = max(270.0, width - 310.0)
    max_badges = min(len(boq.items), 25)
    if max_badges > 0:
        box_h = 34 + max_badges * 22
        parts.append(
            f'<rect x="{badge_x - 8:.1f}" y="12" width="306" height="{box_h}" '
            'rx="6" fill="#FFFFFF" fill-opacity="0.92" stroke="#37474F" stroke-width="1.1"/>'
        )
        parts.append(
            f'<text x="{badge_x + 4:.1f}" y="30" font-size="11.5" font-weight="bold" fill="#1F4E78">'
            f'BOQ Item Tags ({len(boq.items)} items)</text>'
        )
        for i, it in enumerate(boq.items[:max_badges]):
            color = TRADE_COLORS.get(it.category, "#546E7A")
            by = 48 + i * 22
            item_tag = f"BOQ-{it.item_no:03d}"
            label = html.escape(f"{item_tag} | {it.element_id} | {it.rate_code} ({it.quantity} {it.unit})")
            parts.append(
                f'<rect x="{badge_x + 2:.1f}" y="{by - 11}" width="54" height="16" rx="3" fill="{color}"/>'
            )
            parts.append(
                f'<text x="{badge_x + 6:.1f}" y="{by}" font-size="9" font-weight="bold" fill="#FFFFFF">{item_tag}</text>'
            )
            parts.append(
                f'<text x="{badge_x + 62:.1f}" y="{by}" font-size="9.2" fill="#212121">{label}</text>'
            )
    else:
        warn = html.escape(
            (inventory.warnings[0][:60] if (inventory and inventory.warnings) else "No BOQ items mapped (HITL review)")
        )
        parts.append(
            f'<rect x="{badge_x - 8:.1f}" y="12" width="306" height="52" '
            'rx="6" fill="#FFF8E1" stroke="#F9A825" stroke-width="1.2"/>'
        )
        parts.append(
            f'<text x="{badge_x + 4:.1f}" y="34" font-size="11" font-weight="bold" fill="#E65100">'
            'HITL REVIEW REQUIRED</text>'
        )
        parts.append(
            f'<text x="{badge_x + 4:.1f}" y="50" font-size="9.5" fill="#4E342E">{warn}</text>'
        )

    parts.append("</g>")
    return "\n".join(parts)


def _render_dxf_svg(dxf_path: Path, boq: BOQEstimate, inventory: RawCADInventory | None) -> str:
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()
    backend = SVGBackend()
    Frontend(RenderContext(doc), backend).draw_layout(msp, finalize=True)
    page = layout.Page(297, 210, layout.Units.mm, margins=layout.Margins.all(10))
    svg_text = backend.get_string(page)
    overlay_group = _build_badge_and_legend_group(boq=boq, inventory=inventory, width=1000.0, height=700.0)
    # Wrap original SVG drawing inside a clean composite SVG so viewBox coordinates stay predictable.
    safe_inner = svg_text
    if "<svg" in safe_inner and "</svg>" in safe_inner:
        start_gt = safe_inner.find(">", safe_inner.find("<svg")) + 1
        end_tag = safe_inner.rfind("</svg>")
        inner_body = safe_inner[start_gt:end_tag]
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 700" width="1000" height="700">\n'
            '<rect width="1000" height="700" fill="#FAFAFA"/>\n'
            '<g transform="translate(20, 20) scale(0.66)">\n'
            f"{inner_body}\n"
            "</g>\n"
            f"{overlay_group}\n"
            "</svg>\n"
        )
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 700" width="1000" height="700">\n'
        f"{overlay_group}\n"
        "</svg>\n"
    )


def _render_pdf_svg(pdf_path: Path, boq: BOQEstimate, inventory: RawCADInventory | None) -> str:
    doc = pymupdf.open(str(pdf_path))
    try:
        page = doc[0]
        rect = page.rect
        pw = max(600.0, float(rect.width))
        ph = max(420.0, float(rect.height))
        drawings = page.get_drawings()
        vec_elems: list[str] = []
        for d in drawings[:300]:
            r = d.get("rect")
            if r is None:
                continue
            vec_elems.append(
                f'<rect x="{r.x0:.1f}" y="{r.y0:.1f}" width="{max(1.0, r.width):.1f}" '
                f'height="{max(1.0, r.height):.1f}" fill="none" stroke="#607D8B" stroke-width="0.8"/>'
            )
        title = html.escape(pdf_path.name)
    finally:
        doc.close()

    overlay_group = _build_badge_and_legend_group(boq=boq, inventory=inventory, width=1000.0, height=700.0)
    scale = min(650.0 / pw, 620.0 / ph)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 700" width="1000" height="700">\n'
        '<rect width="1000" height="700" fill="#FAFAFA"/>\n'
        f'<text x="260" y="34" font-family="Segoe UI, Arial, sans-serif" font-size="12" fill="#455A64">PDF Sheet: {title}</text>\n'
        f'<g transform="translate(20, 50) scale({scale:.4f})">\n'
        f'<rect x="0" y="0" width="{pw:.1f}" height="{ph:.1f}" fill="#FFFFFF" stroke="#B0BEC5" stroke-width="1.2"/>\n'
        + "\n".join(vec_elems)
        + "\n</g>\n"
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
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 700" width="1000" height="700">\n'
                '<rect width="1000" height="700" fill="#FAFAFA"/>\n'
                f"{overlay_group}\n"
                "</svg>\n"
            )
    except Exception as exc:
        logger.warning("Fallback SVG overlay used for %s: %s", src, exc)
        overlay_group = _build_badge_and_legend_group(boq=boq, inventory=inventory)
        svg_content = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 700" width="1000" height="700">\n'
            '<rect width="1000" height="700" fill="#FAFAFA"/>\n'
            f"{overlay_group}\n"
            "</svg>\n"
        )

    svg_path.write_text(svg_content, encoding="utf-8")
    return svg_path
