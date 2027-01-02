import { SvgOverlayViewer } from "/ui/svg_viewer.js?v=5.3";
import { AliasModal, HitlDrawer } from "/ui/hitl_drawer.js?v=5.3";

const inrFmt = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

function formatInr(val) {
  if (val === null || val === undefined || isNaN(Number(val))) return "—";
  return inrFmt.format(Number(val));
}

const API_KEY_STORAGE = "boq_api_key";
let apiKeyPromptPromise = null;

function getStoredApiKey() {
  try {
    return window.sessionStorage.getItem(API_KEY_STORAGE) || "";
  } catch (_err) {
    return "";
  }
}

function setStoredApiKey(key) {
  try {
    if (key) {
      window.sessionStorage.setItem(API_KEY_STORAGE, key);
    } else {
      window.sessionStorage.removeItem(API_KEY_STORAGE);
    }
  } catch (_err) {
    // Ignore storage unavailability
  }
}

function promptForApiKey() {
  if (!apiKeyPromptPromise) {
    apiKeyPromptPromise = Promise.resolve().then(() => {
      const entered = window.prompt("Server requires BOQ_API_KEY. Enter API key for this session:");
      const trimmed = entered ? entered.trim() : "";
      if (trimmed) setStoredApiKey(trimmed);
      return trimmed;
    }).finally(() => {
      apiKeyPromptPromise = null;
    });
  }
  return apiKeyPromptPromise;
}

async function apiFetch(url, options = {}, _retried = false) {
  const key = getStoredApiKey();
  const headers = new Headers(options.headers || {});
  if (key && !headers.has("X-API-Key")) {
    headers.set("X-API-Key", key);
  }
  const resp = await fetch(url, { ...options, headers });
  if (resp.status === 401) {
    if (_retried) {
      setStoredApiKey("");
      return resp;
    }
    const nextKey = await promptForApiKey();
    if (!nextKey) return resp;
    return apiFetch(url, options, true);
  }
  return resp;
}

function makeEl(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined && text !== null) el.textContent = String(text);
  return el;
}

const state = {
  selectedFile: null,
  rateBooks: [],
  jobs: [],
  selectedJobId: null,
  selectedJob: null,
  activeRunJobId: null,
  pollTimer: null,
};

// Elements
const chipModel = document.getElementById("chipModel");
const chipVram = document.getElementById("chipVram");
const chipQueue = document.getElementById("chipQueue");
const chipAliasRev = document.getElementById("chipAliasRev");

const dropzone = document.getElementById("dropzone");
const fileInput = document.getElementById("fileInput");
const dropzoneLabel = document.getElementById("dropzoneLabel");
const dropzoneHint = document.getElementById("dropzoneHint");
const uploadForm = document.getElementById("uploadForm");
const projectNameInput = document.getElementById("projectNameInput");
const clientIdInput = document.getElementById("clientIdInput");
const rateBookSelect = document.getElementById("rateBookSelect");
const rateBookMeta = document.getElementById("rateBookMeta");
const expandAssembliesChk = document.getElementById("expandAssembliesChk");
const enableWastageChk = document.getElementById("enableWastageChk");
const btnSubmitJob = document.getElementById("btnSubmitJob");
const uploadError = document.getElementById("uploadError");

const jobsList = document.getElementById("jobsList");
const btnRefreshJobs = document.getElementById("btnRefreshJobs");

const telStatus = document.getElementById("telStatus");
const telRateBook = document.getElementById("telRateBook");
const telPartitions = document.getElementById("telPartitions");
const telFallback = document.getElementById("telFallback");
const telRetries = document.getElementById("telRetries");
const btnOpenHitl = document.getElementById("btnOpenHitl");

const dlLinks = {
  xlsx: document.getElementById("dlXlsx"),
  csv: document.getElementById("dlCsv"),
  json: document.getElementById("dlJson"),
  svg: document.getElementById("dlSvg"),
};

const boqTableBody = document.getElementById("boqTableBody");
const boqSubtitle = document.getElementById("boqSubtitle");
const totSubtotal = document.getElementById("totSubtotal");
const totContLabel = document.getElementById("totContLabel");
const totContingency = document.getElementById("totContingency");
const totGstLabel = document.getElementById("totGstLabel");
const totGst = document.getElementById("totGst");
const totGrand = document.getElementById("totGrand");

const svgViewer = new SvgOverlayViewer({
  viewportEl: document.getElementById("svgViewport"),
  stageEl: document.getElementById("svgStage"),
  placeholderEl: document.getElementById("svgPlaceholder"),
  chipsEl: document.getElementById("tradeChips"),
  zoomReadoutEl: document.getElementById("zoomReadout"),
  onSelectItem: (itemNo) => highlightBoqRow(itemNo, true),
  fetcher: apiFetch,
});

const hitlDrawer = new HitlDrawer({
  drawerEl: document.getElementById("hitlDrawer"),
  backdropEl: document.getElementById("hitlBackdrop"),
  subEl: document.getElementById("hitlDrawerSub"),
  bodyEl: document.getElementById("hitlDrawerBody"),
  fetcher: apiFetch,
  onResumed: async (jobData) => {
    await refreshHealth();
    await refreshJobs();
    if (jobData?.job_id) {
      const latest = state.jobs.find((j) => j.job_id === jobData.job_id);
      const latestStatus = latest?.status || jobData.status;
      const isPending = latestStatus === "queued" || latestStatus === "running";
      state.activeRunJobId = isPending ? jobData.job_id : null;
      await selectJob(jobData.job_id, latestStatus === "interrupted");
      ensurePolling();
    }
  },
  onAliasChanged: () => refreshHealth(),
});

const aliasModal = new AliasModal({
  modalEl: document.getElementById("aliasModal"),
  subEl: document.getElementById("aliasModalSub"),
  bodyEl: document.getElementById("aliasModalBody"),
  getClientId: () => clientIdInput.value,
  onChanged: () => refreshHealth(),
  fetcher: apiFetch,
});

// Controls
document.getElementById("btnZoomIn").addEventListener("click", () => svgViewer.zoomAt(1.2));
document.getElementById("btnZoomOut").addEventListener("click", () => svgViewer.zoomAt(0.83));
document.getElementById("btnZoomFit").addEventListener("click", () => svgViewer.fit());
document.getElementById("btnCloseHitl").addEventListener("click", () => hitlDrawer.close());
btnOpenHitl.addEventListener("click", () => {
  if (state.selectedJob) hitlDrawer.open(state.selectedJob);
});
document.getElementById("btnOpenAliases").addEventListener("click", () => aliasModal.open());
document.getElementById("btnCloseAliases").addEventListener("click", () => aliasModal.close());
btnRefreshJobs.addEventListener("click", () => refreshJobs());

// Drag & Drop Upload
function setSelectedFile(file) {
  state.selectedFile = file;
  if (file) {
    dropzoneLabel.textContent = file.name;
    dropzoneHint.textContent = `${(file.size / 1024).toFixed(1)} KB ready`;
  } else {
    dropzoneLabel.textContent = "Drop .dxf, .dwg, or .pdf here";
    dropzoneHint.textContent = "or click to browse local workstation";
  }
}

dropzone.addEventListener("click", () => fileInput.click());
dropzone.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    fileInput.click();
  }
});
fileInput.addEventListener("change", () => setSelectedFile(fileInput.files[0] || null));
dropzone.addEventListener("dragover", (e) => {
  e.preventDefault();
  dropzone.classList.add("dragover");
});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("dragover");
  const file = e.dataTransfer?.files?.[0];
  if (file) setSelectedFile(file);
});

// Upload Submit
uploadForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  uploadError.classList.add("hidden");
  if (!state.selectedFile) {
    uploadError.textContent = "Please select a .dxf, .dwg, or .pdf file first.";
    uploadError.classList.remove("hidden");
    return;
  }

  const fd = new FormData();
  fd.append("file", state.selectedFile);
  fd.append("project_name", projectNameInput.value.trim() || "Uploaded CAD Project");
  fd.append("client_id", clientIdInput.value.trim() || "default");
  fd.append("rate_book_id", rateBookSelect.value);
  fd.append("expand_assemblies", expandAssembliesChk.checked ? "true" : "false");
  fd.append("enable_wastage", enableWastageChk.checked ? "true" : "false");
  fd.append("wait", "false");

  btnSubmitJob.disabled = true;
  try {
    const resp = await apiFetch("/generate-boq/upload", { method: "POST", body: fd });
    const data = await resp.json();
    if (!resp.ok) {
      const parts = [data.detail || `Upload failed (HTTP ${resp.status})`];
      if (data.error_code) parts.unshift(`[${data.error_code}]`);
      if (data.install_hint) parts.push(`Hint: ${data.install_hint}`);
      uploadError.textContent = parts.join("\n");
      uploadError.classList.remove("hidden");
      return;
    }
    await refreshJobs();
    if (data.job_id) {
      const isPending = data.status === "queued" || data.status === "running";
      state.activeRunJobId = isPending ? data.job_id : null;
      await selectJob(data.job_id, data.status === "interrupted");
      ensurePolling();
    }
  } catch (err) {
    uploadError.textContent = `Network error: ${err.message}`;
    uploadError.classList.remove("hidden");
  } finally {
    btnSubmitJob.disabled = false;
  }
});

// Rate Books
async function loadRateBooks() {
  try {
    const resp = await apiFetch("/rate-books");
    if (!resp.ok) return;
    const data = await resp.json();
    state.rateBooks = data.rate_books || [];
    rateBookSelect.replaceChildren();
    for (const b of state.rateBooks) {
      const opt = document.createElement("option");
      opt.value = b.rate_book_id;
      opt.textContent = `${b.rate_book_id} · ${b.region} (${b.tier})`;
      if (b.rate_book_id === data.default_rate_book_id) opt.selected = true;
      rateBookSelect.appendChild(opt);
    }
    updateRateBookMeta();
  } catch (_err) {
    // ignore transient load failure
  }
}

function updateRateBookMeta() {
  const b = state.rateBooks.find((x) => x.rate_book_id === rateBookSelect.value);
  if (!b) {
    rateBookMeta.textContent = "";
    return;
  }
  rateBookMeta.textContent = `GST: ${b.gst_mode} · wastage default: ${b.wastage_enabled ? "ON" : "OFF"} · v${b.version}`;
}
rateBookSelect.addEventListener("change", updateRateBookMeta);

// Health
async function refreshHealth() {
  try {
    const resp = await apiFetch("/health");
    if (!resp.ok) return;
    const h = await resp.json();
    chipModel.textContent = `model: ${h.ollama_model || "—"}`;
    const v = h.vram || {};
    chipVram.textContent = v.used_mb != null ? `VRAM: ${v.used_mb}/${v.total_mb} MiB` : "VRAM: CPU";
    chipQueue.textContent = `queue: ${h.queue_depth ?? 0}`;
    chipAliasRev.textContent = `alias rev: ${h.alias_revision ?? 0}`;
  } catch (_err) {
    // ignore
  }
}

// Jobs List & Polling
async function refreshJobs() {
  try {
    const resp = await apiFetch("/jobs?limit=25");
    if (!resp.ok) return;
    const data = await resp.json();
    state.jobs = data.jobs || [];
    renderJobsList();
    ensurePolling();
  } catch (_err) {
    // ignore
  }
}

function renderJobsList() {
  jobsList.replaceChildren();
  if (state.jobs.length === 0) {
    jobsList.appendChild(makeEl("div", "empty-state", "No jobs yet. Upload a blueprint to begin."));
    return;
  }
  for (const job of state.jobs) {
    const card = makeEl("div", "job-card" + (job.job_id === state.selectedJobId ? " active" : ""));
    const top = makeEl("div", "job-card-top");
    top.appendChild(makeEl("div", "job-title", job.project_name || job.filename || job.job_id));

    const badges = makeEl("div", "badges");
    if (job.cache_hit) badges.appendChild(makeEl("span", "badge badge-cache", "CACHE HIT"));
    const stText = job.final_status === "approved_with_override"
      ? "APPROVED WITH OVERRIDE"
      : (job.status === "completed" ? (job.final_status || "approved") : job.status);
    const badgeKey = job.final_status === "approved_with_override"
      ? "approved_with_override"
      : (job.status === "completed" ? (job.final_status || job.status) : job.status);
    badges.appendChild(makeEl("span", `badge badge-${badgeKey}`, stText));
    top.appendChild(badges);

    const meta = makeEl("div", "job-meta");
    const fileLabel = `${job.filename || job.thread_id} · ${job.rate_book_id || ""}`;
    const fileEl = makeEl("span", "job-meta-file", fileLabel);
    fileEl.title = fileLabel;
    const totalEl = makeEl("span", "job-meta-total", job.grand_total != null ? formatInr(job.grand_total) : "—");
    meta.appendChild(fileEl);
    meta.appendChild(totalEl);

    card.appendChild(top);
    card.appendChild(meta);
    card.addEventListener("click", () => selectJob(job.job_id));
    jobsList.appendChild(card);
  }
}

function ensurePolling() {
  const needsPoll = state.jobs.some((j) => j.status === "queued" || j.status === "running");
  if (needsPoll && !state.pollTimer) {
    state.pollTimer = setInterval(async () => {
      await refreshHealth();
      await refreshJobs();
      if (state.selectedJobId) {
        const cur = state.jobs.find((j) => j.job_id === state.selectedJobId);
        if (cur && (cur.status !== state.selectedJob?.status || cur.status === "running" || cur.status === "queued")) {
          const isDone = cur.status !== "queued" && cur.status !== "running";
          const autoOpen = isDone && cur.status === "interrupted" && state.activeRunJobId === cur.job_id;
          if (isDone && state.activeRunJobId === cur.job_id) {
            state.activeRunJobId = null;
          }
          await selectJob(state.selectedJobId, autoOpen);
        }
      }
    }, 2000);
  } else if (!needsPoll && state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

// Job Selection & Rendering
async function selectJob(jobId, autoOpenDrawer = true) {
  state.selectedJobId = jobId;
  renderJobsList();
  try {
    const resp = await apiFetch(`/jobs/${encodeURIComponent(jobId)}`);
    if (!resp.ok) return;
    const job = await resp.json();
    state.selectedJob = job;
    renderTelemetry(job);
    renderBoqTable(job);
    updateDownloads(job);

    const hasSvg = Boolean(
      (job.output_artifacts && job.output_artifacts.svg) ||
      (job.overlay_artifacts && job.overlay_artifacts.svg)
    );
    if (hasSvg) {
      await svgViewer.load(`/jobs/${encodeURIComponent(jobId)}/artifacts/svg`);
    } else if (job.status === "queued" || job.status === "running") {
      svgViewer.showMessage(`Job is ${job.status}… waiting for SVG overlay.`);
    } else {
      svgViewer.showMessage(job.error || "No SVG overlay generated for this job.");
    }

    if (job.status === "interrupted" && autoOpenDrawer) {
      hitlDrawer.open(job);
    } else if (job.status !== "interrupted") {
      hitlDrawer.close();
    }
  } catch (err) {
    svgViewer.showMessage(`Failed to load job: ${err.message}`);
  }
}

function renderTelemetry(job) {
  const rawStatus = job.status === "completed" ? (job.final_status || "approved") : (job.status || "idle");
  const statusLabel = rawStatus === "approved_with_override" ? "APPROVED WITH OVERRIDE" : rawStatus.toUpperCase();
  telStatus.textContent = job.cache_hit ? `${statusLabel} (CACHE HIT)` : statusLabel;
  telStatus.classList.toggle("status-override", rawStatus === "approved_with_override");
  telRateBook.textContent = job.rate_book_id || (job.boq_draft && job.boq_draft.rate_book_id) || "—";
  const parts = Array.isArray(job.partitions) ? job.partitions.length : (job.boq_draft?.partition_count ?? "—");
  telPartitions.textContent = String(parts);
  telFallback.textContent = job.agent_fallback_used === true ? "YES" : (job.agent_fallback_used === false ? "NO" : "—");
  telRetries.textContent = job.retry_count != null ? String(job.retry_count) : "—";
  btnOpenHitl.classList.toggle("hidden", job.status !== "interrupted");
}

function updateDownloads(job) {
  const out = job.output_artifacts || {};
  const ov = job.overlay_artifacts || {};
  const avail = {
    xlsx: Boolean(out.xlsx),
    csv: Boolean(out.csv),
    json: Boolean(out.json),
    svg: Boolean(out.svg || ov.svg),
  };
  for (const [kind, el] of Object.entries(dlLinks)) {
    if (avail[kind]) {
      el.href = `/jobs/${encodeURIComponent(job.job_id)}/artifacts/${kind}`;
      el.classList.remove("disabled");
    } else {
      el.removeAttribute("href");
      el.classList.add("disabled");
    }
  }
}

for (const [kind, el] of Object.entries(dlLinks)) {
  el.addEventListener("click", async (ev) => {
    if (!getStoredApiKey() || el.classList.contains("disabled") || !el.href) return;
    ev.preventDefault();
    try {
      const resp = await apiFetch(el.href);
      if (!resp.ok) return;
      const blob = await resp.blob();
      const objUrl = URL.createObjectURL(blob);
      const tmp = document.createElement("a");
      tmp.href = objUrl;
      tmp.download = `${state.selectedJobId || "boq"}.${kind}`;
      document.body.appendChild(tmp);
      tmp.click();
      tmp.remove();
      URL.revokeObjectURL(objUrl);
    } catch (_err) {
      // Leave quiet on aborted download
    }
  });
}

function renderBoqTable(job) {
  const boq = job.boq_draft;
  boqTableBody.replaceChildren();
  if (!boq || !Array.isArray(boq.items) || boq.items.length === 0) {
    const tr = document.createElement("tr");
    const td = makeEl("td", "table-empty", job.status === "interrupted" ? "Awaiting HITL review — open drawer to resolve." : "No BOQ line items.");
    td.colSpan = 12;
    tr.appendChild(td);
    boqTableBody.appendChild(tr);
    boqSubtitle.textContent = "";
    totSubtotal.textContent = formatInr(0);
    totContingency.textContent = formatInr(0);
    totGst.textContent = formatInr(0);
    totGrand.textContent = formatInr(0);
    return;
  }

  boqSubtitle.textContent = `${boq.items.length} items · ${boq.gst_mode || "flat"} GST · wastage: ${boq.wastage_enabled ? "ON" : "OFF"}`;
  for (const it of boq.items) {
    const tr = document.createElement("tr");
    tr.dataset.itemNo = String(it.item_no);
    tr.appendChild(makeEl("td", "num", it.item_no));
    tr.appendChild(makeEl("td", "mono", it.element_id));
    tr.appendChild(makeEl("td", "mono", it.rate_code));
    const descTd = makeEl("td", "col-desc", it.description);
    descTd.title = it.description || "";
    tr.appendChild(descTd);
    tr.appendChild(makeEl("td", "", it.category));
    tr.appendChild(makeEl("td", "num", Number(it.quantity).toFixed(2)));
    tr.appendChild(makeEl("td", "num", Number(it.wastage_qty || 0).toFixed(2)));
    tr.appendChild(makeEl("td", "", it.unit));
    tr.appendChild(makeEl("td", "num", Number(it.unit_rate).toFixed(2)));
    tr.appendChild(makeEl("td", "num", `${Number(it.gst_pct ?? boq.tax_pct ?? 18).toFixed(1)}%`));
    tr.appendChild(makeEl("td", "num", Number(it.total_price).toFixed(2)));
    const srcTd = makeEl("td", "col-source", it.source_note || "");
    srcTd.title = it.source_note || "";
    tr.appendChild(srcTd);

    tr.addEventListener("click", () => {
      highlightBoqRow(it.item_no, false);
      svgViewer.highlightItem(it.item_no);
    });
    boqTableBody.appendChild(tr);
  }

  totSubtotal.textContent = formatInr(boq.subtotal);
  totContLabel.textContent = `Contingency (${Number(boq.contingency_pct ?? 5).toFixed(1)}%)`;
  totContingency.textContent = formatInr(boq.contingency_amount);
  totGstLabel.textContent = `GST (${boq.gst_mode || "flat"} · ${Number(boq.tax_pct ?? 18).toFixed(1)}%)`;
  totGst.textContent = formatInr(boq.tax_amount);
  totGrand.textContent = formatInr(boq.grand_total);
}

function highlightBoqRow(itemNo, scrollIntoView) {
  boqTableBody.querySelectorAll("tr").forEach((tr) => {
    const match = Number(tr.dataset.itemNo) === Number(itemNo);
    tr.classList.toggle("highlighted", match);
    if (match && scrollIntoView) {
      tr.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  });
}

// Bootstrap
(async function init() {
  await Promise.all([refreshHealth(), loadRateBooks(), refreshJobs()]);
})();
