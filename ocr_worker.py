"""Standalone CPU-only PaddleOCR subprocess worker (crash-isolated from uvicorn).

Reads JSON from stdin:
  {"images": [...], "tile_enabled": true, "max_dim": 2400, "grid": 2,
   "overlap_frac": 0.15, "lang": "en", "ocr_version": "PP-OCRv4"}

Writes strictly one JSON object to stdout:
  {"lines": [...], "warnings": [...]}

All diagnostics/logging go to stderr so stdout remains clean JSON.
Forces CPU execution (CUDA_VISIBLE_DEVICES="", enable_mkldnn=False) and avoids
importing torch or langchain_ollama.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import re
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

# Pin strictly to CPU and disable MKL-DNN native crashes on Windows CPUs.
os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["FLAGS_use_mkldnn"] = "0"
os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"


def _log(msg: str) -> None:
    print(f"[ocr_worker] {msg}", file=sys.stderr, flush=True)


def _install_paddlex_compat_shims() -> None:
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


def _dedupe_lines(lines: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for line in lines:
        cleaned = re.sub(r"\s+", " ", str(line)).strip()
        if not cleaned:
            continue
        norm = re.sub(r"[^a-z0-9]", "", cleaned.lower())
        if not norm or norm in seen:
            continue
        seen.add(norm)
        deduped.append(cleaned)
    return deduped


def _prepare_image_and_tiles(
    img_path: str,
    work_dir: Path,
    *,
    tile_enabled: bool,
    max_dim: int,
    grid: int,
    overlap_frac: float,
) -> list[Path]:
    from PIL import Image

    src = Path(img_path)
    if not src.exists():
        return []
    out_paths: list[Path] = []
    with Image.open(src) as im:
        w, h = im.size
        if max_dim > 0 and max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
            im = im.resize(new_size, Image.Resampling.LANCZOS)
            w, h = im.size
        if not tile_enabled or grid <= 1:
            resized = work_dir / f"{src.stem}_resized.png"
            im.save(str(resized))
            return [resized]
        tile_w = w / float(grid)
        tile_h = h / float(grid)
        pad_x = int(tile_w * overlap_frac)
        pad_y = int(tile_h * overlap_frac)
        for gy in range(grid):
            for gx in range(grid):
                x0 = max(0, int(gx * tile_w) - pad_x)
                y0 = max(0, int(gy * tile_h) - pad_y)
                x1 = min(w, int((gx + 1) * tile_w) + pad_x)
                y1 = min(h, int((gy + 1) * tile_h) + pad_y)
                crop = im.crop((x0, y0, x1, y1))
                tile_file = work_dir / f"{src.stem}_t{gy}_{gx}.png"
                crop.save(str(tile_file))
                out_paths.append(tile_file)
    return out_paths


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
                s = str(t).strip()
                if s:
                    lines.append(s)
    else:
        res = ocr.ocr(target_img, cls=False)
        for block in res or []:
            for line in block or []:
                if len(line) >= 2 and isinstance(line[1], (list, tuple)):
                    s = str(line[1][0]).strip()
                    if s:
                        lines.append(s)
    return lines


def main() -> int:
    raw_in = sys.stdin.read()
    try:
        payload = json.loads(raw_in) if raw_in.strip() else {}
    except Exception as exc:
        print(json.dumps({"lines": [], "warnings": [f"OCR_SUBPROCESS_CRASHED: invalid stdin JSON ({exc})"]}))
        return 1

    images: list[str] = list(payload.get("images") or [])
    if not images:
        print(json.dumps({"lines": [], "warnings": []}))
        return 0

    tile_enabled = bool(payload.get("tile_enabled", True))
    max_dim = int(payload.get("max_dim", 2400))
    grid = int(payload.get("grid", 2))
    overlap_frac = float(payload.get("overlap_frac", 0.15))
    lang = str(payload.get("lang", "en"))
    ocr_version = str(payload.get("ocr_version", "PP-OCRv4"))

    warnings: list[str] = []
    raw_lines: list[str] = []

    try:
        _install_paddlex_compat_shims()
        from paddleocr import PaddleOCR

        _patch_paddlex_predictor_option()
        try:
            ocr = PaddleOCR(
                device="cpu",
                lang=lang,
                ocr_version=ocr_version,
                enable_mkldnn=False,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
            )
        except TypeError:
            ocr = PaddleOCR(use_gpu=False, lang=lang, show_log=False)

        with tempfile.TemporaryDirectory(prefix="cad_ocr_") as td:
            work_dir = Path(td)
            for img in images:
                targets = _prepare_image_and_tiles(
                    img,
                    work_dir,
                    tile_enabled=tile_enabled,
                    max_dim=max_dim,
                    grid=grid,
                    overlap_frac=overlap_frac,
                )
                for tp in targets:
                    try:
                        raw_lines.extend(_run_ocr_on_path(ocr, str(tp)))
                    except Exception as exc:
                        _log(f"Tile OCR error on {tp.name}: {exc}")
                        warnings.append(f"OCR_TILE_FAILED: {tp.name}: {type(exc).__name__}")
    except Exception as exc:
        _log(f"PaddleOCR worker init/run failed: {type(exc).__name__}: {exc}")
        print(
            json.dumps(
                {
                    "lines": [],
                    "warnings": [f"OCR_SUBPROCESS_CRASHED: {type(exc).__name__}: {exc}"],
                }
            )
        )
        return 1

    print(json.dumps({"lines": _dedupe_lines(raw_lines)[:60], "warnings": warnings}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
