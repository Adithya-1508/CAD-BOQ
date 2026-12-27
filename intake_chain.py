"""LangChain linear LCEL intake pipeline for CAD (.dxf) and blueprint (.pdf) extraction.

Flow:
  IntakeRequest
    -> RunnableLambda(parse_geometry_cpu)           # ezdxf / PyMuPDF strictly on CPU
    -> RunnableLambda(run_sequential_vision_ocr)    # YOLOv11n (optional GPU) -> flush -> PaddleOCR (CPU)
    -> ChatPromptTemplate | ChatOllama(qwen2.5:3b).with_structured_output(RawCADInventory)
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from pathlib import Path
from typing import Any

import ezdxf
import pymupdf
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableLambda

from gpu_guard import build_chat_ollama, flush_cuda_cache, get_vram_snapshot
from schemas import ExtractedElement, IntakeRequest, RawCADInventory

load_dotenv()
logger = logging.getLogger(__name__)

DEFAULT_WALL_HEIGHT_M = float(os.getenv("DEFAULT_WALL_HEIGHT_M", "3.0"))

# DXF $INSUNITS -> multiplier to meters
INSUNITS_MAP: dict[int, tuple[str, float]] = {
    0: ("unknown", 1.0),
    1: ("in", 0.0254),
    2: ("ft", 0.3048),
    4: ("mm", 0.001),
    5: ("cm", 0.01),
    6: ("m", 1.0),
}


def _polygon_area(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    area = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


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


def _parse_dxf_cpu(path: Path) -> dict[str, Any]:
    doc = ezdxf.readfile(str(path))
    insunits_code = int(doc.header.get("$INSUNITS", 6))
    units_name, scale = INSUNITS_MAP.get(insunits_code, ("m", 1.0))

    msp = doc.modelspace()
    wall_len_by_subtype: dict[str, tuple[float, str]] = {}
    room_areas: list[tuple[str, float]] = []
    ceiling_area = 0.0
    block_counts: dict[tuple[str, str, str], int] = {}
    texts: list[str] = []

    for ent in msp:
        etype = ent.dxftype()
        layer = str(ent.dxf.layer)
        layer_u = layer.upper()

        if etype == "LINE" and "WALL" in layer_u:
            s, e = ent.dxf.start, ent.dxf.end
            length_m = math.hypot((e.x - s.x) * scale, (e.y - s.y) * scale)
            subtype = "drywall_partition_100mm" if "DRY" in layer_u else (
                "aac_block_150mm" if "BLK" in layer_u else (
                    "external_brick_wall_230mm" if "EXT" in layer_u else "brick_wall_200mm"
                )
            )
            prev_len, _ = wall_len_by_subtype.get(subtype, (0.0, layer))
            wall_len_by_subtype[subtype] = (prev_len + length_m, layer)

        elif etype == "LWPOLYLINE":
            pts = [(float(p[0]) * scale, float(p[1]) * scale) for p in ent.get_points("xy")]
            if ent.closed and len(pts) >= 3:
                area = _polygon_area(pts)
                if "CEIL" in layer_u:
                    ceiling_area += area
                elif "ROOM" in layer_u or "FLR" in layer_u:
                    room_areas.append((layer, area))
            elif "WALL" in layer_u and len(pts) >= 2:
                seg_len = sum(
                    math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
                    for i in range(len(pts) - 1)
                )
                subtype = "drywall_partition_100mm" if "DRY" in layer_u else "brick_wall_200mm"
                prev_len, _ = wall_len_by_subtype.get(subtype, (0.0, layer))
                wall_len_by_subtype[subtype] = (prev_len + seg_len, layer)

        elif etype == "INSERT":
            bname = str(ent.dxf.name)
            cat, sub = _infer_block_meta(bname, layer)
            key = (cat, sub, layer)
            block_counts[key] = block_counts.get(key, 0) + 1

        elif etype in {"TEXT", "MTEXT"}:
            raw_txt = ent.dxf.text if etype == "TEXT" else ent.text
            cleaned = re.sub(r"\s+", " ", str(raw_txt)).strip()
            if cleaned:
                texts.append(cleaned)

    elements: list[dict[str, Any]] = []
    idx = 1
    for subtype, (length_m, layer) in sorted(wall_len_by_subtype.items()):
        if length_m > 0.05:
            area_m2 = round(length_m * DEFAULT_WALL_HEIGHT_M, 2)
            elements.append(
                ExtractedElement(
                    element_id=f"W-{idx:03d}",
                    category="wall",
                    subtype=subtype,
                    layer=layer,
                    quantity=area_m2,
                    unit="m2",
                    dimensions_note=f"L={length_m:.2f}m x H={DEFAULT_WALL_HEIGHT_M:.2f}m",
                    confidence=0.95,
                    source="dxf_vector",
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
                dimensions_note=f"{len(room_areas)} room polygons combined",
                confidence=0.95,
                source="dxf_vector",
            ).model_dump()
        )

    if ceiling_area > 0.1:
        elements.append(
            ExtractedElement(
                element_id="CLG-001",
                category="ceiling",
                subtype="acoustic_grid_ceiling",
                layer="A-CEILING",
                quantity=round(ceiling_area, 2),
                unit="m2",
                dimensions_note="Closed ceiling polyline",
                confidence=0.93,
                source="dxf_vector",
            ).model_dump()
        )

    prefix_map = {"door": "D", "window": "WIN", "fixture": "FIX", "other": "OTH"}
    cat_seq: dict[str, int] = {}
    for (cat, sub, layer), count in sorted(block_counts.items()):
        cat_seq[cat] = cat_seq.get(cat, 0) + 1
        pfx = prefix_map.get(cat, "EL")
        elements.append(
            ExtractedElement(
                element_id=f"{pfx}-{cat_seq[cat]:03d}",
                category=cat,  # type: ignore[arg-type]
                subtype=sub,
                layer=layer,
                quantity=float(count),
                unit="nos",
                dimensions_note=f"{count} block INSERT(s)",
                confidence=0.95,
                source="dxf_vector",
            ).model_dump()
        )

    warnings: list[str] = []
    if units_name == "unknown":
        warnings.append("DXF $INSUNITS is unset (0); assuming meters pending human confirmation.")

    return {
        "file_path": str(path),
        "drawing_type": "dxf",
        "units_detected": units_name,
        "scale_factor_to_m": scale,
        "cpu_elements": elements,
        "pdf_text": "",
        "dxf_texts": texts[:30],
        "rendered_images": [],
        "warnings": warnings,
    }


def _parse_pdf_cpu(path: Path, run_vision: bool = True) -> dict[str, Any]:
    doc = pymupdf.open(str(path))
    texts: list[str] = []
    rendered_images: list[str] = []
    drawings_count = 0
    has_embedded_images = False

    tmp_dir = Path(".cache_renders")
    if run_vision:
        tmp_dir.mkdir(parents=True, exist_ok=True)

    for page_idx in range(min(len(doc), 3)):  # Cap pages for 4GB VRAM safety
        page = doc[page_idx]
        page_text = page.get_text("text").strip()
        if page_text:
            texts.append(page_text)
        drawings_count += len(page.get_drawings())
        if page.get_images(full=False):
            has_embedded_images = True
        if run_vision or not page_text:
            tmp_dir.mkdir(parents=True, exist_ok=True)
            img_path = tmp_dir / f"{path.stem}_p{page_idx + 1}.png"
            pix = page.get_pixmap(dpi=150)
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
    if units_detected == "unknown":
        warnings.append("PDF lacks explicit scale/unit metadata; human verification required.")

    return {
        "file_path": str(path),
        "drawing_type": drawing_type,
        "units_detected": units_detected,
        "scale_factor_to_m": 0.001 if units_detected == "mm" else 1.0,
        "cpu_elements": [],
        "pdf_text": joined_text[:2500],
        "dxf_texts": [],
        "drawings_count": drawings_count,
        "rendered_images": rendered_images,
        "warnings": warnings,
    }


def parse_geometry_cpu(req: IntakeRequest | dict[str, Any]) -> dict[str, Any]:
    """Step 1 (strictly CPU): parse .dxf via ezdxf or .pdf via PyMuPDF."""
    parsed_req = IntakeRequest.model_validate(req) if isinstance(req, dict) else req
    path = Path(parsed_req.file_path)
    if not path.exists():
        raise FileNotFoundError(f"Blueprint file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".dxf":
        result = _parse_dxf_cpu(path)
    elif suffix == ".pdf":
        result = _parse_pdf_cpu(path, run_vision=parsed_req.run_vision)
    else:
        raise ValueError(f"Unsupported blueprint extension '{suffix}'. Expected .dxf or .pdf.")

    result["run_vision"] = parsed_req.run_vision
    result["vram_after_cpu"] = get_vram_snapshot(stage="intake_after_cpu")
    return result


def _run_yolo_sequential(image_paths: list[str]) -> list[str]:
    """Optional YOLOv11n symbol detection with immediate teardown & CUDA cache flush."""
    enable_gpu = os.getenv("ENABLE_YOLO_GPU", "false").lower() == "true"
    model_path = os.getenv("YOLO_MODEL_PATH", "yolo11n.pt")
    if not enable_gpu or not image_paths:
        return []

    findings: list[str] = []
    model = None
    try:
        from ultralytics import YOLO

        model = YOLO(model_path)
        for img in image_paths[:2]:
            results = model.predict(source=img, imgsz=640, batch=1, verbose=False, device=0)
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


def _run_paddleocr_cpu(image_paths: list[str]) -> list[str]:
    """Run PaddleOCR strictly on CPU to eliminate PaddlePaddle CUDA allocator retention."""
    if not image_paths:
        return []

    ocr_lines: list[str] = []
    try:
        from paddleocr import PaddleOCR

        # PaddleOCR 3.x uses device="cpu"; fallback gracefully if older signature exists.
        try:
            ocr = PaddleOCR(device="cpu", lang="en", use_textline_orientation=False)
            for img in image_paths[:2]:
                res = ocr.predict(img)
                for page_res in res:
                    texts = page_res.get("rec_texts", []) if isinstance(page_res, dict) else getattr(page_res, "rec_texts", [])
                    for t in texts or []:
                        if str(t).strip():
                            ocr_lines.append(str(t).strip())
        except TypeError:
            ocr = PaddleOCR(use_gpu=False, lang="en", show_log=False)
            for img in image_paths[:2]:
                res = ocr.ocr(img, cls=False)
                for block in res or []:
                    for line in block or []:
                        if len(line) >= 2 and isinstance(line[1], (list, tuple)):
                            ocr_lines.append(str(line[1][0]).strip())
    except Exception as exc:
        logger.warning("PaddleOCR(CPU) step skipped (non-fatal): %s", exc)
    return ocr_lines[:40]


def _extract_elements_from_text_fallback(text: str, source: str) -> list[dict[str, Any]]:
    """Deterministic regex fallback for labeled PDF/OCR notes if 3B LLM under-extracts."""
    elements: list[dict[str, Any]] = []
    patterns = [
        ("wall", "brick_wall_200mm", "m2", r"WALL[^0-9]{0,30}(\d+(?:\.\d+)?)\s*m2"),
        ("room", "vitrified_tile_flooring", "m2", r"ZONE\s*[A-Z]?\s*[-:]?\s*(\d+(?:\.\d+)?)\s*m2"),
        ("door", "flush_door_900mm", "nos", r"DOOR[:\s]*(\d+(?:\.\d+)?)\s*nos"),
        ("window", "aluminum_sliding_1200mm", "nos", r"WINDOW[:\s]*(\d+(?:\.\d+)?)\s*nos"),
    ]
    room_total = 0.0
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
    """Step 2: Run YOLOv11n -> VRAM flush -> PaddleOCR(CPU) -> final VRAM flush."""
    images: list[str] = data.get("rendered_images", [])
    yolo_notes: list[str] = []
    ocr_lines: list[str] = []

    if data.get("run_vision") and images:
        yolo_notes = _run_yolo_sequential(images)
        ocr_lines = _run_paddleocr_cpu(images)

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
            msg = "OCR detected missing/unscaled unit annotation; human verification required."
            if msg not in data["warnings"]:
                data["warnings"].append(msg)
        elif data.get("units_detected") == "unknown" and ("METERS" in ocr_u or "M2" in ocr_u):
            data["units_detected"] = "m"

    return {
        **data,
        "ocr_notes": combined_notes[:30],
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
            "4. Preserve units_detected='unknown' whenever the drawing lacks scale/unit info.",
        ),
        (
            "human",
            "INPUT PAYLOAD:\n{payload_json}\n\nReturn the structured RawCADInventory.",
        ),
    ]
)


def _normalize_inventory(payload: dict[str, Any]) -> RawCADInventory:
    """Invoke qwen2.5:3b with structured output and deterministic guardrails."""
    compact_payload = {
        "file_path": payload["file_path"],
        "drawing_type": payload["drawing_type"],
        "units_detected": payload["units_detected"],
        "scale_factor_to_m": payload["scale_factor_to_m"],
        "cpu_elements": payload.get("cpu_elements", []),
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
            ocr_notes=payload.get("ocr_notes", [])[:20],
            warnings=payload.get("warnings", []),
        )
    else:
        # Preserve deterministic CPU vector truth if 3B LLM dropped any elements or altered unknown units.
        inv.file_path = payload["file_path"]
        inv.drawing_type = payload["drawing_type"]
        if payload["units_detected"] == "unknown":
            inv.units_detected = "unknown"
            if not payload.get("cpu_elements"):
                # Never allow hallucinated quantities on unscaled/ambiguous drafts.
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
        for w in payload.get("warnings", []):
            if w not in inv.warnings:
                inv.warnings.append(w)
        if not inv.ocr_notes and payload.get("ocr_notes"):
            inv.ocr_notes = payload["ocr_notes"][:20]

    return inv


# Linear LangChain LCEL intake pipeline (exposed directly via LangServe /parse/playground).
intake_chain = (
    RunnableLambda(parse_geometry_cpu).with_config(run_name="parse_geometry_cpu")
    | RunnableLambda(run_sequential_vision_and_ocr).with_config(
        run_name="sequential_vision_and_ocr"
    )
    | RunnableLambda(_normalize_inventory).with_config(run_name="ollama_structured_inventory")
).with_types(input_type=IntakeRequest, output_type=RawCADInventory)
