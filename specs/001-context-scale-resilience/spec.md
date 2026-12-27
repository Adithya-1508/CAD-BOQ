# Feature Specification: Context-Scale Resilience & Deterministic Pricing

**Feature ID:** `001-context-scale-resilience`  
**Priority:** `P0`  
**Status:** Approved — Implementing  
**Target Modules:** `master_graph.py`, `boq_agent.py`, `rates_db.py`, `validator.py`, `schemas.py`

---

## Overview & User Value

Large residential, commercial, and multi-wing floorplans contain dozens to hundreds of extracted building elements that exceed a compact local model's context budget, causing dropped items, slow full-draft retries, arithmetic hallucinations, and brittle keyword-only rate lookups. This feature guarantees **bounded-context processing**, **surgical diff-only self-correction**, **zero model-generated arithmetic**, **relevance-ranked composite rate catalogs**, and **versioned regional/tiered INR rate books** — while keeping every estimate verifiable on a 4 GB local workstation with zero accuracy regression on existing baseline drawings.

---

## User Scenarios & Testing

### User Story 1 — Zero-Arithmetic Deterministic Costing (Priority: P1)
As a Quantity Surveyor, I want the estimator to only choose which catalog item matches each extracted element (and its verified quantity/unit/notes), while a deterministic calculation engine computes every monetary figure (line totals, wastage, taxes, contingency, subtotals, grand totals), so that no estimate ever suffers from rounding or multiplication hallucinations.

**Acceptance Scenarios:**
1. **Given** an extracted inventory with valid quantities and a matched catalog item, **When** the estimator outputs a mapping selection without precomputed totals, **Then** the costing engine computes `line_total`, wastage allowance, tax slab amount, contingency, subtotal, and grand total deterministically to 2 decimal places.
2. **Given** an intentional fault injected into a priced line item during verification, **When** the validator checks the estimate, **Then** the arithmetic mismatch is still caught deterministically and triggers a repair pass without breaking existing self-correction checks.
3. **Given** an extracted specialty element with no credible catalog match, **When** catalog lookup returns confidence below the matching threshold, **Then** the system flags it as unresolved for human rate assignment instead of silently assigning a generic miscellaneous allowance or fabricating a code.

### User Story 2 — Partitioned Processing for Large Floorplans (Priority: P1)
As a CAD Estimator working on a 100+ element commercial floorplan, I want the system to split the inventory into manageable trade or zone batches, estimate each batch sequentially within strict memory limits, and merge/cross-foot the results deterministically, so that no elements are truncated or dropped and context limits are never exceeded.

**Acceptance Scenarios:**
1. **Given** an inventory containing 80 elements across walls, doors, windows, rooms, ceilings, and fixtures, **When** estimation runs, **Then** elements are partitioned deterministically into bounded batches (each well within the model's context budget), processed strictly one at a time, and merged back into a single unified estimate with sequential line numbering and accurate cross-footed totals.
2. **Given** a small floorplan with fewer elements than the batch threshold (e.g., 5–12 elements), **When** estimation runs, **Then** it processes cleanly as a single partition with zero extra overhead and identical totals to the baseline.
3. **Given** an estimate with more than 25 line items, **When** the semantic audit pass runs after deterministic validation succeeds, **Then** the audit evaluates batches covering **all** line items rather than silently truncating after item 25.

### User Story 3 — Diff-Only Repair Loops (Priority: P1)
As an operator waiting on local inference, I want retry cycles to inspect and repair **only** the specific line items that failed validation and patch them back into the existing draft, so that retries are faster, cheaper, and never accidentally regress already-valid items.

**Acceptance Scenarios:**
1. **Given** a 40-item draft where only items 12 and 27 fail rate or unit checks, **When** the retry cycle executes, **Then** only items 12 and 27 (plus their exact validation diagnostics) are sent back to the estimator; items 1–11, 13–26, and 28–40 remain byte-for-byte unchanged in the patched draft.
2. **Given** a non-retryable failure (e.g., missing drawing scale or unresolvable out-of-catalog specialty item), **When** validation completes, **Then** zero retry cycles are wasted and the workflow pauses immediately for human approval.

### User Story 4 — Ranked Search, Composite Assemblies & Versioned Rate Books (Priority: P2)
As a Chief Estimator serving multiple cities and finish tiers in India, I want to select a versioned regional/tiered rate book (in INR/metric), search materials by natural-language description (not just brittle exact keywords), and optionally expand composite construction assemblies (such as a `115mm_brick_wall` recipe into brickwork, plaster, primer, and paint), so that estimates reflect real-world construction specifications and regional pricing.

**Acceptance Scenarios:**
1. **Given** a query like `"half brick partition plaster"`, **When** the catalog is searched, **Then** ranked full-text results return the closest matching wall/assembly entries ordered by relevance within the active rate book.
2. **Given** a user selects an alternate regional/tiered rate book (e.g., metro-premium vs. tier-2 standard), **When** the estimate is produced, **Then** unit rates come exclusively from the selected rate book version, and the active `rate_book_id` is recorded in the estimate metadata and audit output.
3. **Given** composite assembly expansion is enabled for a wall tagged `115mm_brick_wall`, **When** costing runs, **Then** the single element expands deterministically into its constituent material/finish sub-items (brickwork, internal/external plaster, primer, paint) with traceable parent-element linkage and recipe coefficients.
4. **Given** composite assembly expansion is left disabled (default baseline mode), **When** baseline drawings `case_01_studio.dxf` and `case_02_2bhk.dxf` run against the default baseline rate book, **Then** grand totals match the verified baseline with **0.00% error** (`179,754.12 INR` and `484,263.15 INR`).

---

## Edge Cases

- **Duplicate element IDs across batches:** Partitioning must preserve unique `element_id` keys and reject/deduplicate collisions deterministically before merging.
- **Empty partition or zero-element unscaled drawing:** Must bypass estimation batches and escalate immediately to human approval.
- **Single malformed line item referencing a deleted/unknown catalog code:** Diff-only retry attempts to remap that item up to `MAX_RETRIES=2`; if still unresolved, pauses for human approval with only that item flagged.
- **Missing or inactive `rate_book_id` requested:** Fail fast with a clear client validation error listing available rate books (never silently fall back to an unintended pricing tier).
- **Special characters in search queries:** Punctuation such as quotes, hyphens (`115mm-brick`), or parentheses must be sanitized so full-text search never throws syntax errors.
- **Partial assembly ingredient missing from active rate book:** Validator emits a blocking integrity error referencing the parent assembly code and missing child rate code.
- **Deterministic tie-breaking:** When two elements or batches tie on sort keys, sort deterministically by `(trade_priority, zone, element_id)` so runs are 100% reproducible.

---

## Non-Goals

- Geometry cleanup, `.dwg` conversion, opening deductions, or DXF schedule parsing (covered by Feature `002`).
- Excel `.xlsx` workbooks, CAD visual overlays, or persistent job/corrections databases (covered by Feature `003`).
- Parallel GPU execution or multi-model routing (strictly prohibited by the 4 GB VRAM single-model budget).
- Live external market-rate API scraping (all rates remain local-first).
- Breaking renames of existing `rate_code` catalog keys or baseline gross-masonry rates.

---

## Functional Requirements

- **FR-001:** Support deterministic partitioning of extracted inventories by trade (and sub-chunking by zone / max element count per batch, default configurable) before estimation, with sequential execution and pure-Python merge + cross-footing.
- **FR-002:** Support diff-only repair cycles that isolate failing line items, pass only the failing subset + diagnostics to the estimator, and patch repaired items back into the full draft without mutating passing items.
- **FR-003:** Decouple LLM output from all monetary calculations: the estimator outputs mapping selections (`element_id`, `rate_code`, `quantity`, `unit`, `notes`); pure Python calculates `line_total`, wastage, GST/tax slabs, contingency, subtotal, and grand total.
- **FR-004:** Provide ranked full-text search (BM25) over the local rate catalog with query sanitization and top-K capping to keep estimator context compact.
- **FR-005:** Support a composite construction assemblies registry mapping parent assembly codes (e.g., `ASM-WALL-BRK-115`) to child rate codes with multiplicative quantity factors (e.g., `2.0x` plaster for two wall faces), toggleable per request/rate-book.
- **FR-006:** Support versioned regional/tiered rate books (`rate_book_id`, version, region, tier, currency, effective date) while preserving the default baseline rate book for zero regression on `case_01` and `case_02`.
- **FR-007:** Escalate unmapped/out-of-catalog specialty elements (below catalog match threshold) directly to human approval without fabricating codes or silently falling back to `OTHER-MISC`.
- **FR-008:** Partition the post-math semantic audit so drafts exceeding 25 items are audited across all items sequentially.

---

## Status & Resolved Clarifications

All 4 planning clarifications are **resolved and locked** (`2026-12-27`):
1. **GST Slabs:** `IN-BASE-2026` retains flat `18%` GST on `subtotal + contingency` (`gst_mode="flat"`). Indian category-level GST slabs (`12%` / `18%` / `28%`) are opt-in per rate book via `gst_mode="category_slab"`.
2. **Wastage Defaults:** `IN-BASE-2026` defaults `wastage_enabled=false` (applied `wastage_pct = 0.0%`), preserving exact `case_01 = 179,754.12 INR` and `case_02 = 484,263.15 INR`. Deterministic Python wastage activates when `enable_wastage=true` on the request or `wastage_enabled=true` on the selected rate book.
3. **FTS5/BM25 Catalog-Miss Cutoff:** Immediate non-retryable `CATALOG_MISS_REVIEW` HITL escalation (same fail-fast pattern as `SCALE_UNKNOWN_REVIEW`) when no category+unit-compatible candidate matches, token overlap is zero, or BM25 relevance falls below the calibrated threshold — attaching top candidate hints to state for reviewer inspection.
4. **Initial Regional/Tiered Rate Books:** Seed `IN-BASE-2026` (baseline default, `gst_mode="flat"`, wastage opt-in), `IN-BLR-STD-2026` (Bengaluru Standard, `gst_mode="flat"`, wastage opt-in, regional rates), and `IN-MUM-PREM-2026` (Mumbai Premium, `gst_mode="category_slab"`, `wastage_enabled=true`, premium finish rates).

---

## Success Criteria

- **SC-001:** **0** arithmetic errors escape the costing engine on 100% of LLM mapping outputs (Python computes all totals).
- **SC-002:** A synthetic **120-element** floorplan completes end-to-end with **100% element coverage**, zero context-overflow errors, and peak VRAM **≤ 2200 MiB**.
- **SC-003:** On a 40-item draft with 2 injected failing items, a diff-only retry sends **≤ 2** items to the estimator and leaves the **38** valid items unmodified, cutting retry latency by **≥ 50%** vs. full-draft retry.
- **SC-004:** Natural-language FTS5 queries achieve **≥ 90% top-3 recall** across 20 phrasing variants of seeded INR catalog items.
- **SC-005:** Default baseline runs preserve **0.00% error** on `case_01_studio.dxf` (`179,754.12 INR`) and `case_02_2bhk.dxf` (`484,263.15 INR`), and **5/5** existing tests in `tests/test_validator_and_routing.py` pass unchanged.
