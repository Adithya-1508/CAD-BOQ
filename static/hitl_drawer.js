// Guided HITL Resolution Drawer (SCALE_UNKNOWN_REVIEW + CATALOG_MISS_REVIEW) & Firm Aliases Modal.
// All API strings rendered strictly via textContent/createElement (zero innerHTML).

function round2(n) {
  return Math.round((Number(n) + Number.EPSILON) * 100) / 100;
}

function round4(n) {
  return Math.round((Number(n) + Number.EPSILON) * 10000) / 10000;
}

function makeEl(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined && text !== null) el.textContent = String(text);
  return el;
}

function debounce(fn, waitMs = 200) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), waitMs);
  };
}

export class HitlDrawer {
  constructor({ drawerEl, backdropEl, subEl, bodyEl, onResumed, onAliasChanged, fetcher }) {
    this.drawerEl = drawerEl;
    this.backdropEl = backdropEl || null;
    this.subEl = subEl;
    this.bodyEl = bodyEl;
    this.onResumed = onResumed;
    this.onAliasChanged = onAliasChanged;
    this.fetcher = fetcher || fetch;
    this.currentJob = null;
    this.selections = {};
    this._openToken = 0;
    this._statusBannerEl = null;
    this._isSubmitting = false;
    this._threadResolvable = false;
    if (this.backdropEl) {
      this.backdropEl.addEventListener("click", () => this.close());
    }
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && !this.drawerEl.classList.contains("hidden")) {
        this.close();
      }
    });
  }

  open(job) {
    this.currentJob = job;
    this.selections = {};
    this._isSubmitting = false;
    this._threadResolvable = false;
    const token = ++this._openToken;
    if (this.backdropEl) this.backdropEl.classList.remove("hidden");
    this.drawerEl.classList.remove("hidden");
    this.subEl.textContent = `thread: ${job.thread_id} · book: ${job.rate_book_id || "IN-BASE-2026"}`;
    this._render();
    this._verifyThreadStatus(job.thread_id, token);
  }

  close() {
    this._openToken += 1;
    this.drawerEl.classList.add("hidden");
    if (this.backdropEl) this.backdropEl.classList.add("hidden");
  }

  _setSubmitButtonsEnabled(enabled) {
    this.bodyEl.querySelectorAll("button[data-hitl-submit='1']").forEach((b) => {
      b.disabled = !enabled;
    });
  }

  async _verifyThreadStatus(threadId, token) {
    if (!this._statusBannerEl) return;
    this._setSubmitButtonsEnabled(false);
    try {
      const resp = await this.fetcher(`/status/${encodeURIComponent(threadId)}`);
      if (token !== this._openToken) return;
      if (!resp.ok) {
        this._threadResolvable = false;
        this._statusBannerEl.className = "inline-alert";
        this._statusBannerEl.textContent = `Unable to verify thread status (HTTP ${resp.status}). HITL actions disabled.`;
        return;
      }
      const data = await resp.json();
      if (token !== this._openToken) return;
      const nextNodes = Array.isArray(data.next) ? data.next : [];
      if (nextNodes.length === 0 || !nextNodes.includes("human_approval")) {
        this._threadResolvable = false;
        const resolvedTxt = data.final_status ? ` (final_status: ${data.final_status})` : "";
        this._statusBannerEl.className = "inline-alert";
        this._statusBannerEl.textContent = `Already resolved — thread '${threadId}' is no longer paused at human_approval${resolvedTxt}.`;
        this._setSubmitButtonsEnabled(false);
        return;
      }
      this._threadResolvable = true;
      this._statusBannerEl.className = "inline-alert hidden";
      this._statusBannerEl.textContent = "";
      if (!this._isSubmitting) {
        this._setSubmitButtonsEnabled(true);
      }
    } catch (err) {
      if (token !== this._openToken) return;
      this._threadResolvable = false;
      this._statusBannerEl.className = "inline-alert";
      this._statusBannerEl.textContent = `Status check failed: ${err.message}. HITL actions disabled.`;
    }
  }

  _render() {
    const job = this.currentJob;
    this.bodyEl.replaceChildren();
    if (!job) return;

    const report = job.validation_report || {};
    const issues = Array.isArray(report.issues) ? report.issues : [];
    const issueCodes = new Set(issues.map((i) => i.code));
    const hasScaleIssue = issueCodes.has("SCALE_UNKNOWN_REVIEW");
    const hasCatalogIssue = issueCodes.has("CATALOG_MISS_REVIEW") || (job.unresolved_elements || []).length > 0;
    const hasNoElementsIssue = issueCodes.has("NO_ELEMENTS_REVIEW");
    // raw_inventory.warnings and intake_warnings carry the same warnings
    // (011 telemetry propagation); dedupe so each renders exactly once.
    const invWarnings = Array.from(new Set([
      ...((job.raw_inventory && Array.isArray(job.raw_inventory.warnings)) ? job.raw_inventory.warnings : []),
      ...(Array.isArray(job.intake_warnings) ? job.intake_warnings : []),
      ...(Array.isArray(job.warnings) ? job.warnings : []),
    ].map(String)));
    const hasPdfTimeout = invWarnings.some((w) => String(w).startsWith("PDF_LLM_TIMEOUT"));
    const hasOcrTimeout = invWarnings.some((w) => {
      const s = String(w);
      return s.startsWith("OCR_SUBPROCESS_TIMEOUT") || s.startsWith("OCR_SUBPROCESS_CRASHED");
    });

    // 0. Live thread checkpoint status banner (prevents submitting on already-resolved threads)
    this._statusBannerEl = makeEl("div", "inline-alert hidden", "");
    this.bodyEl.appendChild(this._statusBannerEl);

    // 0b. Accurate timeout/crash diagnostic banner when NO_ELEMENTS_REVIEW was caused by timeout
    if (hasNoElementsIssue && (hasPdfTimeout || hasOcrTimeout)) {
      const tBanner = makeEl("div", "timeout-banner");
      const titleTxt = hasPdfTimeout
        ? "Intake Timed Out (PDF_LLM_TIMEOUT)"
        : "OCR Worker Timed Out or Crashed (OCR_SUBPROCESS_TIMEOUT)";
      tBanner.appendChild(makeEl("div", "timeout-banner-title", titleTxt));
      const detailTxt = hasPdfTimeout
        ? "This drawing was NOT blank — structured PDF extraction exceeded the wall-clock timeout before elements could be verified. Click Re-estimate to retry or review manually."
        : "This drawing was NOT blank — the CPU OCR subprocess timed out or crashed before text/elements could be extracted. Click Re-estimate to retry or inspect the PDF manually.";
      tBanner.appendChild(makeEl("div", "timeout-banner-body", detailTxt));
      this.bodyEl.appendChild(tBanner);
    }

    // 1. Escalation Issues Card
    const issCard = makeEl("div", "hitl-card");
    issCard.appendChild(makeEl("div", "hitl-card-title", "Escalation Warnings"));
    if (issues.length > 0) {
      const ul = makeEl("ul", "issue-list");
      for (const iss of issues) {
        ul.appendChild(makeEl("li", "", `[${iss.code}] ${iss.message}`));
      }
      issCard.appendChild(ul);
    } else {
      issCard.appendChild(makeEl("div", "field-meta", "Thread paused before human_approval."));
    }
    if (invWarnings.length > 0) {
      issCard.appendChild(makeEl("div", "hitl-card-title", `Intake Warnings (${invWarnings.length}) — dropped/skipped geometry must be reviewed`));
      const wul = makeEl("ul", "issue-list intake-warnings");
      for (const w of invWarnings) wul.appendChild(makeEl("li", "", String(w)));
      issCard.appendChild(wul);
    }
    this.bodyEl.appendChild(issCard);

    // 2. Reviewer Notes
    const notesCard = makeEl("div", "hitl-card");
    notesCard.appendChild(makeEl("div", "hitl-card-title", "Operator Details"));
    const revField = makeEl("label", "field");
    revField.appendChild(makeEl("span", "", "Reviewer"));
    const reviewerInput = document.createElement("input");
    reviewerInput.type = "text";
    reviewerInput.value = "local-operator";
    revField.appendChild(reviewerInput);
    notesCard.appendChild(revField);

    const noteField = makeEl("label", "field");
    noteField.appendChild(makeEl("span", "", "Review Notes"));
    const notesInput = document.createElement("input");
    notesInput.type = "text";
    notesInput.placeholder = "Reason for approval or rate override";
    noteField.appendChild(notesInput);
    notesCard.appendChild(noteField);
    this.bodyEl.appendChild(notesCard);

    // 3. SCALE_UNKNOWN_REVIEW Mode
    let selectedScaleInput = null;
    if (hasScaleIssue) {
      const scaleCard = makeEl("div", "hitl-card");
      scaleCard.appendChild(makeEl("div", "hitl-card-title", "Scale Confirmation (SCALE_UNKNOWN_REVIEW)"));
      const candidates = (job.raw_inventory && job.raw_inventory.candidate_scale_ratios) || [];
      let chosenRatio = candidates.length ? String(candidates[0].ratio_to_m) : "1.0";

      candidates.forEach((cand, idx) => {
        const opt = makeEl("label", "scale-option");
        const radio = document.createElement("input");
        radio.type = "radio";
        radio.name = "scaleCandidate";
        radio.value = String(cand.ratio_to_m);
        if (idx === 0) radio.checked = true;
        radio.addEventListener("change", () => {
          chosenRatio = radio.value;
          if (selectedScaleInput) selectedScaleInput.value = chosenRatio;
        });
        opt.appendChild(radio);
        const info = makeEl("div");
        info.appendChild(makeEl("div", "mono", `${cand.source} · ratio=${cand.ratio_to_m} m/unit (${Math.round((cand.confidence || 0) * 100)}%)`));
        info.appendChild(makeEl("div", "field-meta", cand.evidence || ""));
        opt.appendChild(info);
        scaleCard.appendChild(opt);
      });

      const customField = makeEl("label", "field");
      customField.appendChild(makeEl("span", "", "Custom Scale Factor (m per drawing unit)"));
      selectedScaleInput = document.createElement("input");
      selectedScaleInput.type = "number";
      selectedScaleInput.step = "any";
      selectedScaleInput.value = chosenRatio;
      customField.appendChild(selectedScaleInput);
      scaleCard.appendChild(customField);

      const presetWrap = makeEl("div", "hint-chips");
      const presets = [
        ["mm · 0.001", "0.001"],
        ["cm · 0.01", "0.01"],
        ["m · 1.0", "1.0"],
        ["ft · 0.3048", "0.3048"],
        ["in · 0.0254", "0.0254"],
      ];
      for (const [label, val] of presets) {
        const chip = makeEl("button", "trade-chip", label);
        chip.type = "button";
        chip.addEventListener("click", () => {
          selectedScaleInput.value = val;
        });
        presetWrap.appendChild(chip);
      }
      scaleCard.appendChild(presetWrap);

      const scaleErr = makeEl("div", "inline-alert hidden");
      const btnConfirmScale = makeEl("button", "btn btn-primary btn-block", "Confirm Scale & Resume");
      btnConfirmScale.type = "button";
      btnConfirmScale.dataset.hitlSubmit = "1";
      btnConfirmScale.disabled = true;
      btnConfirmScale.addEventListener("click", async () => {
        const factor = parseFloat(selectedScaleInput.value);
        if (!isFinite(factor) || factor <= 0) {
          scaleErr.textContent = "Scale factor must be a positive number.";
          scaleErr.classList.remove("hidden");
          return;
        }
        scaleErr.classList.add("hidden");
        const noteText = `Confirmed scale_factor_to_m=${factor}. ${notesInput.value}`.trim();
        await this._submitResume(
          {
            action: "confirm_scale",
            custom_scale_factor: factor,
            reviewer: reviewerInput.value.trim() || "local-operator",
            notes: noteText,
          },
          scaleErr,
          btnConfirmScale,
        );
      });
      scaleCard.appendChild(btnConfirmScale);
      scaleCard.appendChild(scaleErr);
      this.bodyEl.appendChild(scaleCard);
    }

    // 4. CATALOG_MISS_REVIEW Mode
    if (hasCatalogIssue) {
      const catCard = makeEl("div", "hitl-card");
      catCard.appendChild(makeEl("div", "hitl-card-title", "Unresolved Elements (CATALOG_MISS_REVIEW)"));
      const invEls = (job.raw_inventory && job.raw_inventory.elements) || [];
      const invById = Object.fromEntries(invEls.map((e) => [e.element_id, e]));
      const unresolvedIds = job.unresolved_elements || [];
      const hintsMap = job.catalog_miss_hints || {};
      const rateBookId = job.rate_book_id || (job.boq_draft && job.boq_draft.rate_book_id) || "IN-BASE-2026";
      const itemControls = {};

      if (unresolvedIds.length > 1) {
        const bulkRow = makeEl("div", "hint-chips");
        const btnExcludeAll = makeEl("button", "btn btn-mini btn-warning", "Exclude All Remaining (Non-Billable)");
        btnExcludeAll.type = "button";
        btnExcludeAll.addEventListener("click", () => {
          for (const id of unresolvedIds) {
            if (!this.selections[id]?.rateRow && !this.selections[id]?.excluded) {
              itemControls[id]?.setExcluded(true);
            }
          }
        });
        bulkRow.appendChild(btnExcludeAll);
        catCard.appendChild(bulkRow);
      }

      for (const elId of unresolvedIds) {
        const srcEl = invById[elId] || {
          element_id: elId,
          category: "other",
          subtype: elId,
          layer: "UNKNOWN",
          quantity: 1,
          unit: "nos",
        };
        this.selections[elId] = {
          rateRow: null,
          excluded: false,
          overrideQty: Number(srcEl.quantity || 1),
          saveAlias: false,
          layerPattern: srcEl.layer || "",
          srcEl,
        };

        const box = makeEl("div", "scale-option");
        box.style.flexDirection = "column";
        box.style.cursor = "default";
        const itemHead = makeEl("div", "hitl-item-head");
        itemHead.appendChild(
          makeEl("div", "mono", `${elId} · ${srcEl.category}/${srcEl.subtype} · ${srcEl.quantity} ${srcEl.unit} (layer: ${srcEl.layer})`)
        );
        const btnExclude = makeEl("button", "btn btn-mini btn-warning", "Exclude (Non-Billable)");
        btnExclude.type = "button";
        itemHead.appendChild(btnExclude);
        box.appendChild(itemHead);

        const chosenPill = makeEl("div", "selected-rate-pill hidden");
        const excludedPill = makeEl("div", "excluded-pill hidden", "Excluded (Non-Billable)");
        const pickerWrap = makeEl("div");
        const unitWarnWrap = makeEl("div", "hidden");
        const unitWarnText = makeEl("div", "field-meta", "");
        const qtyLabel = makeEl("label", "field");
        qtyLabel.appendChild(makeEl("span", "", "Override Qty (confirm for new unit)"));
        const qtyInput = document.createElement("input");
        qtyInput.type = "number";
        qtyInput.step = "any";
        qtyInput.min = "0.0001";
        qtyInput.value = String(srcEl.quantity || 1);
        qtyInput.addEventListener("input", () => {
          const parsed = parseFloat(qtyInput.value);
          if (isFinite(parsed) && parsed > 0) {
            this.selections[elId].overrideQty = parsed;
          }
        });
        qtyLabel.appendChild(qtyInput);
        unitWarnWrap.appendChild(unitWarnText);
        unitWarnWrap.appendChild(qtyLabel);

        const setExcluded = (flag) => {
          this.selections[elId].excluded = Boolean(flag);
          if (flag) {
            this.selections[elId].rateRow = null;
            chosenPill.classList.add("hidden");
            unitWarnWrap.classList.add("hidden");
            pickerWrap.classList.add("hidden");
            excludedPill.classList.remove("hidden");
            btnExclude.textContent = "Undo Exclude";
            btnExclude.className = "btn btn-mini btn-secondary";
          } else {
            pickerWrap.classList.remove("hidden");
            excludedPill.classList.add("hidden");
            btnExclude.textContent = "Exclude (Non-Billable)";
            btnExclude.className = "btn btn-mini btn-warning";
          }
        };
        btnExclude.addEventListener("click", () => setExcluded(!this.selections[elId].excluded));
        itemControls[elId] = { setExcluded };

        const pickRate = (row) => {
          if (this.selections[elId].excluded) setExcluded(false);
          this.selections[elId].rateRow = row;
          const unitChanged = Boolean(row.unit && srcEl.unit && row.unit !== srcEl.unit);
          chosenPill.textContent = `Selected: ${row.rate_code} — ₹${Number(row.unit_rate).toFixed(2)}/${row.unit}`;
          chosenPill.classList.remove("hidden");
          if (unitChanged) {
            unitWarnText.textContent = `Unit override: ${srcEl.unit} → ${row.unit}. Confirm quantity below before resuming.`;
            unitWarnWrap.classList.remove("hidden");
          } else {
            this.selections[elId].overrideQty = Number(srcEl.quantity || 1);
            qtyInput.value = String(srcEl.quantity || 1);
            unitWarnWrap.classList.add("hidden");
          }
        };

        // Top-3 catalog_miss_hints with explicit unit labels
        const hints = hintsMap[elId] || [];
        if (hints.length > 0) {
          const hWrap = makeEl("div", "hint-chips");
          for (const h of hints) {
            const unitTxt = h.unit || srcEl.unit || "?";
            const chip = makeEl("button", "trade-chip", `${h.rate_code} (₹${Number(h.unit_rate || 0).toFixed(0)} / ${unitTxt})`);
            chip.type = "button";
            chip.title = h.description || `${h.rate_code} (${unitTxt})`;
            chip.addEventListener("click", () => pickRate(h));
            hWrap.appendChild(chip);
          }
          pickerWrap.appendChild(hWrap);
        }

        // Full-width live FTS5 search input
        const searchIn = document.createElement("input");
        searchIn.type = "text";
        searchIn.className = "hitl-search-input";
        searchIn.placeholder = `Search rates.db [${rateBookId}]...`;
        pickerWrap.appendChild(searchIn);

        const resultsBox = makeEl("div", "rate-results hidden");
        pickerWrap.appendChild(resultsBox);

        const runSearch = debounce(async () => {
          const q = searchIn.value.trim();
          const params = new URLSearchParams({
            q,
            rate_book_id: rateBookId,
            include_provisional: "true",
            limit: "10",
          });
          try {
            const resp = await this.fetcher(`/rates/search?${params.toString()}`);
            if (!resp.ok) return;
            const data = await resp.json();
            resultsBox.replaceChildren();
            const rows = data.results || [];
            if (rows.length === 0) {
              resultsBox.appendChild(makeEl("div", "rate-result-row", "No matching catalog rates."));
            } else {
              for (const row of rows) {
                const rEl = makeEl("div", "rate-result-row");
                rEl.appendChild(makeEl("span", "mono", `${row.rate_code} (${row.unit})`));
                rEl.appendChild(makeEl("span", "mono", `₹${Number(row.unit_rate).toFixed(2)} / ${row.unit}`));
                rEl.title = row.description || "";
                rEl.addEventListener("click", () => {
                  pickRate(row);
                  resultsBox.classList.add("hidden");
                });
                resultsBox.appendChild(rEl);
              }
            }
            resultsBox.classList.remove("hidden");
          } catch (_err) {
            // Keep UI quiet on transient abort.
          }
        }, 200);

        searchIn.addEventListener("input", runSearch);
        searchIn.addEventListener("focus", runSearch);
        box.appendChild(pickerWrap);
        box.appendChild(excludedPill);
        box.appendChild(chosenPill);
        box.appendChild(unitWarnWrap);

        // Save firm layer alias checkbox
        const aliasLbl = makeEl("label", "toggle");
        aliasLbl.style.marginTop = "6px";
        const aliasChk = document.createElement("input");
        aliasChk.type = "checkbox";
        aliasChk.addEventListener("change", () => {
          this.selections[elId].saveAlias = aliasChk.checked;
        });
        aliasLbl.appendChild(aliasChk);
        aliasLbl.appendChild(makeEl("span", "", `Save firm layer alias for future drawings (${srcEl.layer})`));
        pickerWrap.appendChild(aliasLbl);

        catCard.appendChild(box);
      }

      const catErr = makeEl("div", "inline-alert hidden");
      const btnOverride = makeEl("button", "btn btn-primary btn-block", "Apply Rate Overrides & Resume");
      btnOverride.type = "button";
      btnOverride.dataset.hitlSubmit = "1";
      btnOverride.disabled = true;
      btnOverride.addEventListener("click", async () => {
        const missing = unresolvedIds.filter((id) => !this.selections[id]?.rateRow && !this.selections[id]?.excluded);
        if (missing.length > 0) {
          catErr.textContent = `Select a rate or Exclude (Non-Billable) for: ${missing.join(", ")}`;
          catErr.classList.remove("hidden");
          return;
        }
        catErr.classList.add("hidden");
        const excludedElementIds = unresolvedIds.filter((id) => Boolean(this.selections[id]?.excluded));
        const overrideBoq = this._buildOverrideBoq(job);
        const layerAliases = [];
        for (const elId of unresolvedIds) {
          const sel = this.selections[elId];
          if (!sel.excluded && sel.saveAlias && sel.rateRow && sel.layerPattern) {
            layerAliases.push({
              layer_pattern: sel.layerPattern,
              category: sel.rateRow.category || sel.srcEl.category || "other",
              subtype: sel.rateRow.subtype || sel.srcEl.subtype || elId,
              default_rate_code: sel.rateRow.rate_code,
              client_id: job.client_id || "default",
              notes: `Saved via Workbench HITL (${job.thread_id})`,
            });
          }
        }
        await this._submitResume(
          {
            action: "override_items",
            allow_unit_override: true,
            reviewer: reviewerInput.value.trim() || "local-operator",
            notes: notesInput.value.trim() || "Resolved CATALOG_MISS_REVIEW via Workbench UI",
            override_boq: overrideBoq,
            excluded_element_ids: excludedElementIds,
            layer_aliases: layerAliases,
          },
          catErr,
          btnOverride,
        );
      });
      catCard.appendChild(btnOverride);
      catCard.appendChild(catErr);
      this.bodyEl.appendChild(catCard);
    }

    // 5. General Action Bar (Approve / Re-estimate / Reject)
    const actCard = makeEl("div", "hitl-card");
    actCard.appendChild(makeEl("div", "hitl-card-title", "Manual Decision"));
    const actErr = makeEl("div", "inline-alert hidden");
    const row = makeEl("div", "drawer-actions");

    const mkAction = (label, cls, action) => {
      const b = makeEl("button", `btn ${cls}`, label);
      b.type = "button";
      b.dataset.hitlSubmit = "1";
      b.disabled = true;
      b.addEventListener("click", () =>
        this._submitResume(
          {
            action,
            reviewer: reviewerInput.value.trim() || "local-operator",
            notes: notesInput.value.trim() || `${action} via Workbench UI`,
          },
          actErr,
          b,
        ),
      );
      return b;
    };

    row.appendChild(mkAction("Approve As-Is", "btn-secondary", "approve"));
    row.appendChild(mkAction("Re-estimate", "btn-warning", "reestimate"));
    row.appendChild(mkAction("Reject", "btn-danger", "reject"));
    actCard.appendChild(row);
    actCard.appendChild(actErr);
    this.bodyEl.appendChild(actCard);
  }

  _buildOverrideBoq(job) {
    const base = job.boq_draft || {
      project_name: job.project_name || "Workbench Project",
      currency: "INR",
      items: [],
      contingency_pct: 5.0,
      tax_pct: 18.0,
      rate_book_id: job.rate_book_id || "IN-BASE-2026",
      gst_mode: "flat",
      wastage_enabled: false,
      assemblies_expanded: false,
      partition_count: 1,
      assumptions: [],
    };
    const items = (base.items || []).map((it) => ({ ...it }));
    const wastageOn = Boolean(base.wastage_enabled);
    const contPct = Number(base.contingency_pct ?? 5.0);
    const gstMode = base.gst_mode || "flat";

    for (const [elId, sel] of Object.entries(this.selections)) {
      if (sel.excluded || !sel.rateRow) continue;
      const qty = Number(sel.overrideQty || sel.srcEl.quantity || 1);
      const wPct = wastageOn ? Number(sel.rateRow.wastage_pct || 0) : 0;
      const wQty = round4((qty * wPct) / 100);
      const billable = round4(qty + wQty);
      const rate = round2(sel.rateRow.unit_rate || 0);
      const totalPrice = round2(billable * rate);
      const lineGstPct = Number(sel.rateRow.gst_pct ?? base.tax_pct ?? 18.0);
      const lineGstAmt = round2(totalPrice * (1 + contPct / 100) * (lineGstPct / 100));
      items.push({
        item_no: items.length + 1,
        element_id: elId,
        rate_code: sel.rateRow.rate_code,
        description: sel.rateRow.description || sel.rateRow.rate_code,
        category: sel.rateRow.category || sel.srcEl.category || "other",
        unit: sel.rateRow.unit || sel.srcEl.unit || "nos",
        quantity: round4(qty),
        unit_rate: rate,
        total_price: totalPrice,
        source_note: `HITL override via Workbench UI`,
        wastage_pct: wPct,
        wastage_qty: wQty,
        gst_pct: lineGstPct,
        gst_amount: lineGstAmt,
        parent_element_id: null,
        assembly_code: null,
        rate_book_id: base.rate_book_id || job.rate_book_id || "IN-BASE-2026",
        zone: sel.srcEl.zone || "DEFAULT",
      });
    }

    items.forEach((it, idx) => {
      it.item_no = idx + 1;
    });
    const subtotal = round2(items.reduce((acc, it) => acc + Number(it.total_price || 0), 0));
    const contingency_amount = round2((subtotal * contPct) / 100);
    const taxable = round2(subtotal + contingency_amount);
    let tax_amount = 0;
    let tax_pct = Number(base.tax_pct ?? 18.0);
    if (gstMode === "category_slab") {
      tax_amount = round2(
        items.reduce((acc, it) => {
          const lineTax = round2(Number(it.total_price) * (1 + contPct / 100) * (Number(it.gst_pct) / 100));
          it.gst_amount = lineTax;
          return acc + lineTax;
        }, 0),
      );
      tax_pct = taxable > 0 ? round2((tax_amount / taxable) * 100) : 0;
    } else {
      tax_amount = round2((taxable * tax_pct) / 100);
    }
    const grand_total = round2(subtotal + contingency_amount + tax_amount);

    return {
      project_name: base.project_name || job.project_name || "Workbench Project",
      currency: base.currency || "INR",
      items,
      subtotal,
      contingency_pct: contPct,
      contingency_amount,
      tax_pct,
      tax_amount,
      grand_total,
      assumptions: base.assumptions || [],
      rate_book_id: base.rate_book_id || job.rate_book_id || "IN-BASE-2026",
      gst_mode: gstMode,
      wastage_enabled: wastageOn,
      assemblies_expanded: Boolean(base.assemblies_expanded),
      partition_count: Math.max(1, Number(base.partition_count || 1)),
    };
  }

  async _submitResume(decision, errEl, btnEl) {
    if (!this._threadResolvable || this._isSubmitting) return;
    errEl.classList.add("hidden");
    this._isSubmitting = true;
    const origLabel = btnEl.textContent;
    btnEl.textContent = "Resuming…";
    this._setSubmitButtonsEnabled(false);
    try {
      const resp = await this.fetcher("/resume-boq", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          thread_id: this.currentJob.thread_id,
          decision,
          wait: false,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        errEl.textContent = data.detail || `HTTP ${resp.status}`;
        errEl.classList.remove("hidden");
        if (resp.status === 409) {
          this._threadResolvable = false;
          if (this._statusBannerEl) {
            this._statusBannerEl.className = "inline-alert";
            this._statusBannerEl.textContent = data.detail || "Already resolved.";
          }
          if (typeof this.onResumed === "function") {
            this.onResumed(null);
          }
        }
        return;
      }
      this.close();
      if (decision.layer_aliases?.length && typeof this.onAliasChanged === "function") {
        this.onAliasChanged();
      }
      if (typeof this.onResumed === "function") {
        this.onResumed(data);
      }
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      this._isSubmitting = false;
      btnEl.textContent = origLabel;
      if (this._threadResolvable) {
        this._setSubmitButtonsEnabled(true);
      }
    }
  }
}

export class AliasModal {
  constructor({ modalEl, subEl, bodyEl, getClientId, onChanged, fetcher }) {
    this.modalEl = modalEl;
    this.subEl = subEl;
    this.bodyEl = bodyEl;
    this.getClientId = getClientId;
    this.onChanged = onChanged;
    this.fetcher = fetcher || fetch;
  }

  async open() {
    this.modalEl.classList.remove("hidden");
    await this.refresh();
  }

  close() {
    this.modalEl.classList.add("hidden");
  }

  async refresh() {
    const clientId = (this.getClientId() || "default").trim() || "default";
    this.bodyEl.replaceChildren(makeEl("div", "empty-state", "Loading firm layer aliases..."));
    try {
      const resp = await this.fetcher(`/aliases?client_id=${encodeURIComponent(clientId)}`);
      if (!resp.ok) {
        this.bodyEl.replaceChildren(makeEl("div", "inline-alert", `HTTP ${resp.status}`));
        return;
      }
      const data = await resp.json();
      this.subEl.textContent = `client: ${data.client_id} · alias_revision: ${data.alias_revision}`;
      const aliases = data.aliases || [];
      this.bodyEl.replaceChildren();
      if (aliases.length === 0) {
        this.bodyEl.appendChild(
          makeEl("div", "empty-state", "No active firm layer aliases for this client."),
        );
        return;
      }
      for (const a of aliases) {
        const row = makeEl("div", "alias-row");
        row.appendChild(makeEl("span", "mono", a.layer_pattern));
        row.appendChild(makeEl("span", "", a.category));
        row.appendChild(makeEl("span", "mono", `${a.subtype}${a.default_rate_code ? " → " + a.default_rate_code : ""}`));
        const del = makeEl("button", "btn btn-mini btn-danger", "Delete");
        del.type = "button";
        del.addEventListener("click", async () => {
          del.disabled = true;
          const dr = await this.fetcher(`/aliases/${a.alias_id}`, { method: "DELETE" });
          if (dr.ok) {
            await this.refresh();
            if (typeof this.onChanged === "function") this.onChanged();
          } else {
            del.disabled = false;
          }
        });
        row.appendChild(del);
        this.bodyEl.appendChild(row);
      }
    } catch (err) {
      this.bodyEl.replaceChildren(makeEl("div", "inline-alert", err.message));
    }
  }
}
