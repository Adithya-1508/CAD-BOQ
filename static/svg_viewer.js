// Interactive SVG Overlay Viewport: sanitized inline SVG, zoom/pan/fit, trade filters, bidirectional BOQ tags.

const TRADES = ["all", "wall", "door", "window", "room", "slab", "flooring", "ceiling", "fixture", "other"];

function sanitizeSvgNode(node) {
  const forbiddenTags = new Set(["script", "foreignobject", "iframe", "object", "embed"]);
  const walker = document.createTreeWalker(node, NodeFilter.SHOW_ELEMENT);
  const toRemove = [];
  let cur = walker.currentNode;
  while (cur) {
    const tag = cur.tagName ? cur.tagName.toLowerCase() : "";
    if (forbiddenTags.has(tag)) {
      toRemove.push(cur);
    } else if (cur.attributes) {
      for (const attr of Array.from(cur.attributes)) {
        const name = attr.name.toLowerCase();
        if (name.startsWith("on")) {
          cur.removeAttribute(attr.name);
        } else if ((name === "href" || name === "xlink:href") && /^\s*javascript:/i.test(attr.value)) {
          cur.removeAttribute(attr.name);
        }
      }
    }
    cur = walker.nextNode();
  }
  for (const el of toRemove) {
    el.remove();
  }
  return node;
}

export class SvgOverlayViewer {
  constructor({ viewportEl, stageEl, placeholderEl, chipsEl, zoomReadoutEl, onSelectItem, fetcher }) {
    this.viewportEl = viewportEl;
    this.stageEl = stageEl;
    this.placeholderEl = placeholderEl;
    this.chipsEl = chipsEl;
    this.zoomReadoutEl = zoomReadoutEl;
    this.onSelectItem = onSelectItem;
    this.fetcher = fetcher || fetch;

    this.scale = 1;
    this.tx = 0;
    this.ty = 0;
    this.isPanning = false;
    this.panStartX = 0;
    this.panStartY = 0;
    this.activeTrade = "all";
    this.activeItemNo = null;
    this.svgEl = null;
    this._userTransformed = false;

    this._renderTradeChips();
    this._bindInteractions();
    if (typeof ResizeObserver === "function") {
      this._resizeObserver = new ResizeObserver(() => {
        if (this.svgEl && !this._userTransformed) {
          this.fit();
        }
      });
      this._resizeObserver.observe(this.viewportEl);
    }
  }

  _renderTradeChips() {
    this.chipsEl.replaceChildren();
    for (const trade of TRADES) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "trade-chip" + (trade === this.activeTrade ? " active" : "");
      btn.textContent = trade === "all" ? "All Trades" : trade;
      btn.addEventListener("click", () => {
        this.activeTrade = trade;
        for (const child of this.chipsEl.querySelectorAll(".trade-chip")) {
          child.classList.toggle("active", child === btn);
        }
        this._applyTradeFilter();
      });
      this.chipsEl.appendChild(btn);
    }
  }

  _bindInteractions() {
    this.viewportEl.addEventListener("wheel", (ev) => {
      if (!this.svgEl) return;
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.15 : 0.87;
      const rect = this.viewportEl.getBoundingClientRect();
      const cx = ev.clientX - rect.left;
      const cy = ev.clientY - rect.top;
      this.zoomAt(factor, cx, cy);
    }, { passive: false });

    this.viewportEl.addEventListener("pointerdown", (ev) => {
      if (!this.svgEl || ev.target.closest(".boq-tag")) return;
      this.isPanning = true;
      this.panStartX = ev.clientX - this.tx;
      this.panStartY = ev.clientY - this.ty;
      this.viewportEl.classList.add("panning");
      this.viewportEl.setPointerCapture(ev.pointerId);
    });

    this.viewportEl.addEventListener("pointermove", (ev) => {
      if (!this.isPanning) return;
      this._userTransformed = true;
      this.tx = ev.clientX - this.panStartX;
      this.ty = ev.clientY - this.panStartY;
      this._applyTransform();
    });

    const endPan = () => {
      this.isPanning = false;
      this.viewportEl.classList.remove("panning");
    };
    this.viewportEl.addEventListener("pointerup", endPan);
    this.viewportEl.addEventListener("pointercancel", endPan);
  }

  _applyTransform() {
    this.stageEl.style.transformOrigin = "0 0";
    this.stageEl.style.transform = `translate(${this.tx.toFixed(1)}px, ${this.ty.toFixed(1)}px) scale(${this.scale.toFixed(4)})`;
    this.zoomReadoutEl.textContent = `${Math.round(this.scale * 100)}%`;
  }

  zoomAt(factor, cx = null, cy = null) {
    this._userTransformed = true;
    const next = Math.min(8, Math.max(0.15, this.scale * factor));
    const rect = this.viewportEl.getBoundingClientRect();
    const ox = cx === null ? (this.viewportEl.clientWidth || rect.width) / 2 : cx;
    const oy = cy === null ? (this.viewportEl.clientHeight || rect.height) / 2 : cy;
    const ratio = next / this.scale;
    this.tx = ox - (ox - this.tx) * ratio;
    this.ty = oy - (oy - this.ty) * ratio;
    this.scale = next;
    this._applyTransform();
  }

  fit() {
    this._userTransformed = false;
    if (!this.svgEl) {
      this.stageEl.style.width = "";
      this.stageEl.style.height = "";
      this.tx = 0;
      this.ty = 0;
      this.scale = 1;
      this._applyTransform();
      return;
    }
    const vb = this.svgEl.viewBox?.baseVal;
    let bx = 0;
    let by = 0;
    let sw = (vb && vb.width > 0) ? vb.width : parseFloat(this.svgEl.getAttribute("width")) || 0;
    let sh = (vb && vb.height > 0) ? vb.height : parseFloat(this.svgEl.getAttribute("height")) || 0;
    if (vb && vb.width > 0 && vb.height > 0) {
      bx = vb.x || 0;
      by = vb.y || 0;
    } else {
      try {
        const bb = this.svgEl.getBBox();
        if (bb && bb.width > 0 && bb.height > 0) {
          bx = bb.x;
          by = bb.y;
          sw = bb.width;
          sh = bb.height;
        }
      } catch (_err) {
        // fallback below
      }
    }
    if (!sw || !sh) {
      sw = 1060;
      sh = 620;
    }
    // Pin intrinsic SVG & stage dimensions to viewBox so transform-origin: 0 0 always centers identically.
    this.svgEl.style.width = `${sw}px`;
    this.svgEl.style.height = `${sh}px`;
    this.stageEl.style.width = `${sw}px`;
    this.stageEl.style.height = `${sh}px`;

    const vw = this.viewportEl.clientWidth || 800;
    const vh = this.viewportEl.clientHeight || 500;
    const s = Math.min((vw * 0.88) / sw, (vh * 0.88) / sh, 2.5);
    this.scale = Math.max(0.15, isFinite(s) ? s : 1);
    this.tx = (vw - sw * this.scale) / 2 - bx * this.scale;
    this.ty = (vh - sh * this.scale) / 2 - by * this.scale;
    this._applyTransform();
  }

  showMessage(msg) {
    this.svgEl = null;
    this._userTransformed = false;
    this.stageEl.style.width = "";
    this.stageEl.style.height = "";
    this.stageEl.classList.add("is-empty");
    this.stageEl.replaceChildren();
    const ph = document.createElement("div");
    ph.className = "svg-placeholder";
    ph.textContent = msg;
    this.stageEl.appendChild(ph);
    this.tx = 0;
    this.ty = 0;
    this.scale = 1;
    this._applyTransform();
  }

  async load(url) {
    try {
      const resp = await this.fetcher(url, { cache: "no-store" });
      if (!resp.ok) {
        this.showMessage(`SVG overlay unavailable (HTTP ${resp.status}).`);
        return;
      }
      const rawText = await resp.text();
      const parser = new DOMParser();
      const doc = parser.parseFromString(rawText, "image/svg+xml");
      const parseErr = doc.querySelector("parsererror");
      const root = doc.documentElement;
      if (parseErr || !root || root.tagName.toLowerCase() !== "svg") {
        this.showMessage("Overlay SVG could not be parsed cleanly.");
        return;
      }
      sanitizeSvgNode(root);
      const adopted = document.importNode(root, true);
      adopted.querySelectorAll(".boq-tag").forEach((g) => {
        g.addEventListener("click", (ev) => {
          ev.stopPropagation();
          const itemNo = Number(g.getAttribute("data-item-no"));
          if (itemNo) {
            this.highlightItem(itemNo);
            if (typeof this.onSelectItem === "function") {
              this.onSelectItem(itemNo);
            }
          }
        });
      });

      this.svgEl = adopted;
      this._userTransformed = false;
      this.stageEl.classList.remove("is-empty");
      this.stageEl.replaceChildren(adopted);
      this._applyTradeFilter();
      if (this.activeItemNo !== null) {
        this.highlightItem(this.activeItemNo);
      }
      this.fit();
      requestAnimationFrame(() => this.fit());
    } catch (err) {
      this.showMessage(`Failed to load SVG overlay: ${err.message}`);
    }
  }

  _applyTradeFilter() {
    if (!this.svgEl) return;
    this.svgEl.querySelectorAll(".boq-tag").forEach((g) => {
      const cat = (g.getAttribute("data-category") || "").toLowerCase();
      const match = this.activeTrade === "all" || cat === this.activeTrade;
      g.classList.toggle("dimmed", !match);
    });
  }

  highlightItem(itemNo) {
    this.activeItemNo = itemNo;
    if (!this.svgEl) return;
    this.svgEl.querySelectorAll(".boq-tag").forEach((g) => {
      const num = Number(g.getAttribute("data-item-no"));
      g.classList.toggle("highlighted", num === Number(itemNo));
    });
  }
}
