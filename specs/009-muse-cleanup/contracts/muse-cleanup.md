# Contracts & Deterministic Test Vectors: Feature `009-muse-cleanup`

**Feature ID:** `009-muse-cleanup`  
**Milestone:** `M9`

This contract specifies exact rules, HTTP status codes, and negative/edge-case test vectors for `tests/test_muse_cleanup.py` before `/speckit.implement`.

---

## 1. PDF Intake Read Timeout & Page-Cap Contract (`gpu_guard.py`, `intake_chain.py`)

- `build_chat_ollama(temperature=0.0, timeout_sec=120.0)` sets `client_kwargs={"timeout": httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)}`.
- **Test vectors:**
  | Scenario | Mock / Input | Expected Result |
  | :--- | :--- | :--- |
  | Read timeout on PDF intake (`units="unknown"`) | Mock `chain.invoke` / `build_chat_ollama` raising `httpx.ReadTimeout("timed out")` | Returns cleanly without hanging; `inv.elements == []`; `"PDF_LLM_TIMEOUT"` in `inv.warnings`; validator emits `SCALE_UNKNOWN_REVIEW` |
  | Read timeout on PDF intake (`units="m"`) | Same `httpx.ReadTimeout` with `units_detected="m"` | Returns cleanly; `inv.elements == []`; `"PDF_LLM_TIMEOUT"` & `"NO_ARCHITECTURAL_ELEMENTS"` in `inv.warnings`; validator emits `NO_ELEMENTS_REVIEW` (`C1` Option A) |
  | Multi-page PDF exceeds cap | 4-page synthetic PDF with `MAX_PDF_PAGES=2` | Processes 2 pages; warning contains `PDF_PAGE_CAP_EXCEEDED`, `"4"` total, and `"2"` omitted trailing pages |

---

## 2. CAD Geometry, Attribute Units, Scaling, Rooms & Token Block Matching (`intake_chain.py`)

### 2.1 Attribute Unit Parsing (`_dim_to_meters`)
| Input `raw_val` | `scale_hint` | Expected Return (m) | Note |
| :--- | :---: | :---: | :--- |
| `"90cm"` | `1.0` | `0.90` | Explicit `cm` suffix (NOT `0.09`) |
| `"WIDTH=90cm"` | `1.0` | `0.90` | Leading `KEY=` stripped, explicit `cm` |
| `"900mm"` | `1.0` | `0.90` | Explicit `mm` suffix |
| `"WIDTH=900mm"` | `1.0` | `0.90` | Leading `KEY=` stripped, explicit `mm` |
| `"3'-0\""` | `1.0` | `0.9144` | Compound feet-inches (`36 * 0.0254`) |
| `"3'-6 1/2\""` | `1.0` | `1.0795` | Compound fractional inches (`42.5 * 0.0254`) |
| `"1,200 mm"` | `1.0` | `1.20` | Thousands comma stripped |
| `"1.5m"` | `1.0` | `1.50` | Explicit `m` suffix |
| `"900"` | `1.0` | `0.90` | Unlabeled `> 20` mm heuristic retained |

### 2.2 Scaled Opening `INSERT`s (`abs(xscale)`, `abs(yscale)`)
| Block | `xscale` | `yscale` | ATTRIBs | Expected `width_m` | Expected `height_m` | Expected Opening Area (m²) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `DOOR-FLS-900` | `2.0` | `1.0` | none | `1.80` | `2.10` | `3.78` |
| `DOOR-FLS-900` | `-1.0` | `1.0` | none | `0.90` | `2.10` | `1.89` (mirrored magnitude) |
| `WIN-ALU-1200` | `1.5` | `1.25` | none | `1.80` | `1.50` | `2.70` |

### 2.3 `SPLINE` Wall Length Extraction
- DXF with quadratic/cubic `SPLINE` on `A-WALL-BRK` passing through `(0, 0)`, `(2, 1)`, `(4, 0)` (tested in `$INSUNITS=6` metres and `$INSUNITS=4` millimetres):
  - Extracted wall element exists on `A-WALL-BRK`.
  - Measured wall length matches `ezdxf` `spline.flattening()` polyline length within `±0.05 m`, and `quantity ≈ length_m * 3.0` (`±0.15 m²`).

### 2.4 Room `unary_union`, Hole Subtraction & Alias Subtype Preservation
| Room Geometry Case | Input Polygons | Expected Area (m²) | Expected Warning |
| :--- | :--- | :---: | :--- |
| Overlapping rooms | `60 m²` (`0..10 × 0..6`) + `42 m²` (`5..12 × 0..6`), overlap `30 m²` | `72.0` | `ROOM_OVERLAP_DEDUPLICATED` |
| Inner courtyard/shaft hole | Outer `10×10` (`100 m²`) + inner `2×2` (`4 m²`) | `96.0` | `ROOM_HOLE_SUBTRACTED` |
| Identical duplicate polygons | Two identical `5×4` (`20 m²`) polygons | `20.0` (NOT `0.0`) | `ROOM_OVERLAP_DEDUPLICATED` |
| Firm-alias subtypes | `CUSTOM_WOOD_FLR` → `flooring/laminate_wood_flooring`; `CUSTOM_GYP_CLG` → `ceiling/gypsum_false_ceiling` | Exact polygon areas | Subtypes preserved verbatim in `ExtractedElement` |

### 2.5 Token/Word-Boundary Block Matching (`_infer_block_meta`)
| `block_name` | `layer` | Expected `(category, subtype)` | Warning / Downstream |
| :--- | :--- | :--- | :--- |
| `"DOMAIN_MARKER"` | `"0"` | `("other", "domain_marker")` | NEVER `door`; emits `UNMAPPED_BLOCK_INSERT`; `find_best_rate("other", "domain_marker", "nos", allow_fallback=False) is None` |
| `"FIX-LED-PNL"` | `"A-FIXTURE"` | `("fixture", "led_panel_18w")` | Matches `LED` fixture before door `PNL` modifier |
| `"DOOR-PNL-1000"` | `"A-DOOR"` | `("door", "teak_panel_door_1000mm")` | Preserved |
| `"DOOR-GLS-1200"` | `"A-DOOR"` | `("door", "glass_door_1200mm")` | Preserved |
| `"DOOR-FIRE-900"` | `"A-DOOR"` | `("door", "fire_door_900mm")` | Preserved |
| `"WIN-FIX-900"` | `"A-WINDOW"` | `("window", "fixed_ventilator_900mm")` | Preserved |
| `"CUSTOM_OPENING"` | `"FIRM_OPN_X01"` | `("other", "custom_opening")` | Emits `UNMAPPED_BLOCK_INSERT` unless aliased |
| `"BLK_TIMBER_01"` | `"DR_TIMBER_900"` | `("other", "blk_timber_01")` | Unmapped until `adv_06` alias applied |

---

## 3. Rate Catalog Integrity Contract (`rates_db.py`)

| Check | Test Vector | Expected Result |
| :--- | :--- | :--- |
| Case-insensitive `rate_book_id` | `"in-base-2026"`, `" in-blr-std-2026 "` across `get_rate_book`, `get_all_rates`, `get_rate_by_code`, `find_exact_rate`, `find_best_rate`, `search_rate_catalog_fts`, `get_assembly`, `import_rate_book` | Identical results to uppercase `"IN-BASE-2026"` / `"IN-BLR-STD-2026"` |
| Non-destructive `init_rates_db()` | Copy/seed temp DB → `UPDATE material_rates_v2 SET unit_rate=1999.0 WHERE rate_code='WALL-BRK-200'` and `DELETE FROM material_rates_v2 WHERE rate_code='WIN-FIX-900'` → call `init_rates_db(force_reseed=False)` | `WIN-FIX-900` restored AND `WALL-BRK-200` remains `1999.0`. With `force_reseed=True`, `WALL-BRK-200` resets to `1450.0` |
| Ambiguous category-only lookup | `find_best_rate("wall", "", "m2")` | Deterministic winner `"WALL-BLK-150"`, `res["ambiguous"] is True`, `"AMBIGUOUS_RATE_MATCH"` in `res["ambiguity_warning"]`, `len(res["candidate_rate_codes"]) >= 2` |
| Ambiguous FTS5 tied scores | Two synthetic rows with identical category/subtype tokens/description/unit in temp DB | Deterministic `ORDER BY rate_code ASC` winner with `ambiguous=True` and both codes in `candidate_rate_codes` |

---

## 4. Server Security, Uploads, Durability & Recovery Contract

### 4.1 Path Allowlist (`POST /generate-boq`)
- Allowed roots: `samples/`, `UPLOADS_DIR`, plus comma-separated `BOQ_ALLOWED_ROOTS`.
- Check `is_relative_to()` **before** `exists()`:
  | `file_path` | Expected HTTP |
  | :--- | :---: |
  | `"/etc/passwd"` | `403` |
  | `r"C:\Windows\win.ini"` | `403` |
  | `"../server.py"` | `403` |
  | `"samples/does_not_exist.dxf"` | `404` |
  | `str(custom_allowed_dir / "ok.dxf")` with `BOQ_ALLOWED_ROOTS=str(custom_allowed_dir)` | Allowed (`200`) |

### 4.2 Upload Validation Pipeline (`POST /generate-boq/upload`)
Order: **extension (`400`) → size cap (`413`) → magic bytes (`400`, unlink temp file) → `asyncio.to_thread(convert_dwg_to_dxf_cpu, ...)` (`422` if converter missing)**.

| Filename | Bytes | Expected HTTP | Disk State |
| :--- | :--- | :---: | :--- |
| `fake.pdf` | `b"hello world"` | `400` | Temp file deleted |
| `valid.pdf` | `b"%PDF-1.4\n..."` | Passes magic check | Accepted |
| `fake.dwg` | `b"NOT_A_DWG"` | `400` | Temp file deleted |
| `valid.dwg` | `b"AC1032FAKE"` | Passes magic check (`422` if no converter) | Retained/converted |
| `fake.dxf` | `b"\x89PNG\r\n\x1a\n..."` | `400` | Temp file deleted |
| `fake_txt.dxf` | `b"plain text"` | `400` | Temp file deleted |
| `big.dxf` (`MAX_UPLOAD_BYTES=1024`) | `b"0" * 2048` | `413` | Temp file deleted |

### 4.3 Entropy, Concurrency, Async DWG, TTL, Atomic Writes & Crash Recovery
- **Full-entropy `thread_id`:** matches `^boq-[0-9a-f]{32}$` (per `C2` Option A).
- **Concurrent double-resume:** Two concurrent `POST /resume-boq` calls on the same paused `thread_id` → one proceeds, second returns `HTTP 409`.
- **Async DWG conversion:** Patch `asyncio.to_thread` or assert event loop remains unblocked while `convert_dwg_to_dxf_cpu` runs.
- **Stale upload cleanup:** `cleanup_stale_uploads(tmp_uploads, max_age_hours=1.0)` removes files and `conv_*` dirs older than 1h while keeping fresh files.
- **Atomic writes:** Mock `os.replace` / `wb.save` failure in `export_xlsx.build_boq_workbook()` and `overlay_renderer.render_traceability_overlay()` → on success temp file is in target dir and `os.replace` swaps atomically; on failure pre-existing target file is untouched and zero `.tmp.*` files remain.
- **Startup reconciliation:** Seed `boq_state.db` with `queued`, `running`, `interrupted`, `completed` jobs → boot `TestClient(server.app)` → `queued` and `running` become `failed` with `error` and `finished_at` populated; `interrupted` and `completed` remain unchanged.

---

## 5. Lockfile & CI Gate Contract

- `requirements.lock.txt`: raw bytes do **not** start with UTF-16 BOM (`b"\xff\xfe"` or `b"\xfe\xff"`), decode strictly as UTF-8, include `--extra-index-url https://download.pytorch.org/whl/cu124`, and include header comment documenting CUDA-only pins (`torch==2.6.0+cu124`, `torchvision==0.21.0+cu124`) vs. `requirements-cpu.txt`.
- `.github/workflows/ci-cpu.yml`: contains both `python -m pip check` and `python evals.py --offline --deterministic --subset all` steps.
