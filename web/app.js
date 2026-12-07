/* HandBroken UI — vanilla JS, no build step, works offline. */
"use strict";

// ── tiny helpers ──────────────────────────────────────────────────────────────

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-HandBroken": "1" },
    body: JSON.stringify(body),
  };
  const r = await fetch(path, opts);
  let data;
  try { data = await r.json(); } catch { data = {}; }
  if (!r.ok || data.error) throw new Error(data.error || `${r.status} ${r.statusText}`);
  return data;
}

function toast(msg, isErr = false) {
  const el = document.createElement("div");
  el.className = "toast" + (isErr ? " err" : "");
  el.textContent = msg;
  $("#toasts").append(el);
  setTimeout(() => el.remove(), isErr ? 9000 : 4000);
}
const fail = e => toast(e.message || String(e), true);

function fmtBytes(b) {
  if (b == null) return "–";
  const gb = b / 1024 ** 3;
  if (gb >= 1) return gb.toFixed(gb >= 100 ? 0 : 2) + " GB";
  const mb = b / 1024 ** 2;
  return mb >= 1 ? mb.toFixed(mb >= 100 ? 0 : 1) + " MB" : Math.max(1, Math.round(b / 1024)) + " KB";
}
const fmtGB = gb => fmtBytes(gb * 1024 ** 3);
function fmtKbps(k) {
  if (k == null) return "–";
  return k >= 1000 ? (k / 1000).toFixed(k >= 10000 ? 0 : 1) + " Mbps" : Math.round(k) + " kbps";
}
function fmtDur(sec) {
  if (sec == null || !isFinite(sec)) return "–";
  sec = Math.round(sec);
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
}
function fmtTC(sec, frac = true) {
  sec = Math.max(0, sec || 0);
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  const ss = frac ? s.toFixed(2).padStart(5, "0") : String(Math.floor(s)).padStart(2, "0");
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${ss}`;
}
function videoDesc(v) {
  if (!v) return "";
  let badge = "";
  if (v.hdr) badge = '<span class="badge badge-hdr">HDR</span>';
  else if (v.bit_depth === 10) badge = '<span class="badge">10-bit</span>';
  return `${esc(v.codec.toUpperCase())} ${v.width}×${v.height}${badge}`;
}
const baseName = p => p.split(/[\\/]/).pop();
const dirName = p => p.slice(0, Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\")));

// ── routing ───────────────────────────────────────────────────────────────────

const views = {};
function show(hash) {
  // deep links: #compare?path=<file>  /  #library?dir=<folder>
  let [name, query] = (hash || "").split("?");
  const params = new URLSearchParams(query || "");
  if (!$(`[data-view="${name}"]`)) name = "library";
  if (name === "compare" && params.get("path") && params.get("path") !== Compare.path) {
    Compare.open(params.get("path"), params.get("scan"));
    return;
  }
  if (name === "library" && params.get("dir")) Library.open(params.get("dir"));
  $$(".view").forEach(v => v.classList.toggle("active", v.dataset.view === name));
  $$("[data-nav]").forEach(a => a.classList.toggle("active", a.dataset.nav === name));
  views[name]?.onShow?.();
  if (name !== "compare") Compare.pause();
}
window.addEventListener("hashchange", () => show(location.hash.slice(1)));

// ── global state polling ──────────────────────────────────────────────────────

const State = { data: null, listeners: [] };
async function poll() {
  try {
    State.data = await api("/api/state");
    State.listeners.forEach(fn => fn(State.data));
  } catch { /* server restarting — keep polling */ }
  setTimeout(poll, 1000);
}
State.listeners.push(s => {
  const q = s.queue, items = q.items;
  const pending = items.filter(i => i.status === "pending" || i.status === "running").length;
  $("#nav-queue-count").textContent = pending || "";
  const cur = items.find(i => i.id === q.current_id);
  const meter = $("#rail-meter");
  meter.hidden = !cur;
  if (cur) {
    const pct = cur.progress?.percent ?? 0;
    $("#rail-meter-text").textContent = `${pct.toFixed(0)}% ${cur.name}`;
    $("#rail-meter-bar").style.width = pct + "%";
  }
});

// ── Library ───────────────────────────────────────────────────────────────────

const Library = {
  dir: localStorage.getItem("hb.dir") || "",
  scan: null,           // current scan name
  records: [],
  selected: new Set(),

  init() {
    $("#path-form").addEventListener("submit", e => { e.preventDefault(); this.open($("#path-input").value.trim()); });
    $("#scan-btn").addEventListener("click", () => this.startScan());
    $("#scan-select").addEventListener("change", e => this.loadScan(e.target.value));
    $("#check-all").addEventListener("change", e => {
      this.selected = new Set(e.target.checked ? this.records.filter(r => this.selectable(r)).map(r => r.path) : []);
      this.renderTable();
    });
    $("#enqueue-btn").addEventListener("click", () => this.enqueue());
    State.listeners.push(s => this.onState(s));
    if (!location.hash.includes("dir=")) this.open(this.dir);
    this.refreshScans(localStorage.getItem("hb.scan"));
  },

  async open(path) {
    const req = this.fsReq = (this.fsReq || 0) + 1;
    try {
      const d = await api("/api/fs?path=" + encodeURIComponent(path || ""));
      if (req !== this.fsReq) return;      // a newer navigation won
      this.dir = d.path;
      localStorage.setItem("hb.dir", d.path);
      $("#path-input").value = d.path;
      $("#scan-btn").disabled = !d.path;
      this.renderCrumbs(d);
      const list = $("#fs-list");
      list.innerHTML = "";
      if (d.parent !== null) {
        list.append(this.fsItem("..", "↰", () => this.open(d.parent), "dir"));
      }
      d.dirs.forEach(x => list.append(this.fsItem(x.name, "▸", () => this.open(x.path), "dir")));
      d.files.forEach(f => list.append(this.fsItem(f.name, "▶", () => Compare.open(f.path), "file", fmtBytes(f.size),
        "Compare this file")));
      if (!d.dirs.length && !d.files.length && d.path) {
        const li = document.createElement("li");
        li.className = "muted"; li.textContent = "No folders or video files here.";
        list.append(li);
      }
    } catch (e) { fail(e); if (path) this.open(""); }
  },

  fsItem(name, ico, onClick, cls, size = "", title = "") {
    const li = document.createElement("li");
    li.className = cls; li.title = title; li.tabIndex = 0;
    li.innerHTML = `<span class="ico">${ico}</span><span class="nm">${esc(name)}</span><span class="sz">${esc(size)}</span>`;
    li.addEventListener("click", onClick);
    li.addEventListener("keydown", e => { if (e.key === "Enter") onClick(); });
    return li;
  },

  renderCrumbs(d) {
    const c = $("#crumbs");
    c.innerHTML = "";
    const root = document.createElement("button");
    root.textContent = "Drives"; root.onclick = () => this.open("");
    c.append(root);
    if (!d.path) return;
    const parts = d.path.split(/[\\/]/).filter(Boolean);
    const sep = d.path.includes("\\") ? "\\" : "/";
    let acc = d.path.startsWith("/") ? "/" : "";
    parts.forEach((p, i) => {
      acc = i === 0 ? (acc ? "/" + p : p + sep) : (acc.endsWith(sep) ? acc + p : acc + sep + p);
      const target = acc;
      c.append(" / ");
      const b = document.createElement("button");
      b.textContent = p; b.onclick = () => this.open(target);
      c.append(b);
    });
  },

  async startScan() {
    try {
      await api("/api/scan", { folder: this.dir });
      this.scanWatching = true;
      $("#scan-btn").disabled = true;
    } catch (e) { fail(e); }
  },

  // Files and/or folders (drag and drop, native pickers): one scan over all of them
  async scanPaths(paths) {
    try {
      await api("/api/scan", { paths });
      this.scanWatching = true;
      $("#scan-btn").disabled = true;
      $("#scan-status").textContent = "Looking for video files…";
    } catch (e) { fail(e); }
  },

  onState(s) {
    const sc = s.scan;
    const el = $("#scan-status");
    if (!sc) { el.textContent = ""; return; }
    if (sc.status === "running") {
      $("#scan-btn").disabled = true;
      el.textContent = sc.total ? `Scanning ${sc.done + 1} of ${sc.total}: ${sc.current}` : "Looking for video files…";
    } else {
      $("#scan-btn").disabled = !this.dir;
      if (sc.status === "failed") el.textContent = "Scan failed: " + sc.error;
      else el.textContent = `Scanned ${sc.total} file${sc.total === 1 ? "" : "s"} in ${baseName(sc.folder) || sc.folder}.`;
      if (this.scanWatching && sc.status === "done") {
        this.scanWatching = false;
        this.refreshScans(sc.result);
      }
    }
  },

  async refreshScans(select) {
    const scans = await api("/api/scans").catch(() => []);
    for (const sel of [$("#scan-select"), $("#review-select")]) {
      const keep = sel.value;
      sel.innerHTML = scans.length
        ? scans.map(s => `<option value="${esc(s.name)}">${esc(s.name.replace(/\.json$/, ""))}</option>`).join("")
        : '<option value="">No scans yet</option>';
      if (keep && scans.some(s => s.name === keep)) sel.value = keep;
    }
    const want = select && scans.some(s => s.name === select) ? select : scans[0]?.name;
    if (want) { $("#scan-select").value = want; this.loadScan(want); }
  },

  async loadScan(name) {
    if (!name) return;
    try {
      const d = await api("/api/scan?name=" + encodeURIComponent(name));
      this.scan = name;
      localStorage.setItem("hb.scan", name);
      this.records = d.records;
      this.selected = new Set(this.records.filter(r => this.selectable(r)).map(r => r.path));
      this.renderTable();
    } catch (e) { fail(e); }
  },

  selectable: r => r.action === "transcode" && !r.encoded && !r.missing && !r.clash,

  commonDir(rs) {
    if (!rs.length) return "";
    const split = p => dirName(p).split(/[\\/]/);
    let common = split(rs[0].path);
    for (const r of rs) {
      const parts = split(r.path);
      let i = 0;
      while (i < common.length && i < parts.length && common[i] === parts[i]) i++;
      common = common.slice(0, i);
    }
    return common.join("/");
  },

  renderTable() {
    const rs = this.records;
    const body = $("#files-table tbody");
    const rootLen = this.commonDir(rs).length;
    const relDir = p => dirName(p).replace(/\\/g, "/").slice(rootLen).replace(/^\//, "");
    $("#scan-root").textContent = rs.length ? this.commonDir(rs).replace(/\//g, rs[0].path.includes("\\") ? "\\" : "/") : "";
    $("#files-empty").hidden = rs.length > 0;
    body.innerHTML = rs.map(r => {
      const v = r.video;
      let plan;
      if (r.encoded) plan = '<span class="badge badge-ok">Encoded</span>';
      else if (r.missing) plan = '<span class="badge badge-warn">File missing</span>';
      else if (r.clash) plan = `<span class="badge badge-warn">Name clash</span><div class="plan-reason">${esc(baseName(r.path).replace(/\.[^.]+$/, ""))}.mkv already exists</div>`;
      else if (r.action === "transcode") plan = `<span class="plan-enc">Encode</span><div class="plan-reason">${esc(r.action_reason)}${r.crop ? ", crop " + esc(r.crop) : ""}</div>`;
      else plan = `Skip<div class="plan-reason">${esc(r.action_reason)}</div>`;
      const can = this.selectable(r);
      return `<tr class="${r.action === "skip" ? "skip" : ""}">
        <td class="col-check"><input type="checkbox" data-path="${esc(r.path)}" ${this.selected.has(r.path) ? "checked" : ""} ${can ? "" : "disabled"} aria-label="Select ${esc(baseName(r.path))}"></td>
        <td><div class="fname">${esc(baseName(r.path))}</div>${relDir(r.path) ? `<div class="fdir">${esc(relDir(r.path))}</div>` : ""}</td>
        <td>${videoDesc(v)}</td>
        <td class="num">${fmtGB(r.size_gb)}</td>
        <td class="num">${fmtKbps(v.bitrate_kbps)}</td>
        <td>${plan}</td>
        <td><button class="link" data-compare="${esc(r.path)}">Compare</button></td>
      </tr>`;
    }).join("");
    $$("input[data-path]", body).forEach(cb => cb.addEventListener("change", () => {
      cb.checked ? this.selected.add(cb.dataset.path) : this.selected.delete(cb.dataset.path);
      this.renderSummary();
    }));
    $$("[data-compare]", body).forEach(b => b.addEventListener("click", () => Compare.open(b.dataset.compare, this.scan)));
    this.renderSummary();
  },

  renderSummary() {
    const rs = this.records;
    const todo = rs.filter(r => this.selectable(r));
    const sel = rs.filter(r => this.selected.has(r.path));
    const total = rs.reduce((a, r) => a + r.size_gb, 0);
    const saving = sel.reduce((a, r) => a + r.estimated_saving_gb, 0);
    const done = rs.filter(r => r.encoded).length;
    $("#scan-summary").innerHTML = rs.length ? `
      <div><b>${rs.length}</b><span>files, ${fmtGB(total)}</span></div>
      <div><b>${todo.length}</b><span>to encode</span></div>
      <div><b>${done}</b><span>already encoded</span></div>
      <div><b>~${fmtGB(saving)}</b><span>rough saving for the selection</span></div>` : "";
    $("#sel-info").textContent = sel.length ? `${sel.length} selected` : "";
    $("#enqueue-btn").disabled = !sel.length;
    $("#enqueue-btn").textContent = sel.length ? `Add ${sel.length} to queue` : "Add to queue";
    const all = $("#check-all");
    all.checked = todo.length > 0 && todo.every(r => this.selected.has(r.path));
    all.indeterminate = !all.checked && sel.length > 0;
  },

  async enqueue() {
    try {
      const r = await api("/api/queue/add", { scan: this.scan, paths: [...this.selected] });
      toast(`Added ${r.ids.length} file${r.ids.length === 1 ? "" : "s"} to the queue.`);
      location.hash = "#queue";
    } catch (e) { fail(e); }
  },
};
views.library = { onShow: () => Library.scan && Library.loadScan(Library.scan) };

// ── Drag and drop / native pickers ────────────────────────────────────────────
// Only the app window (pywebview) can see where dropped files live. Python
// handles the drop event and calls Drop.receive() with full paths. In a plain
// browser tab we can only say how to do it instead.

const Drop = {
  depth: 0,

  init() {
    const ov = $("#drop-overlay");
    const hasFiles = e => [...(e.dataTransfer?.types || [])].includes("Files");
    const hide = () => { this.depth = 0; ov.hidden = true; };
    document.addEventListener("dragenter", e => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      this.depth++;
      $("#drop-sub").textContent = this.native()
        ? "Files and folders, as many as you like. Folders are scanned with everything inside them."
        : "Drag and drop needs the HandBroken app window. In a browser tab, pick a folder on the left.";
      ov.hidden = false;
    });
    document.addEventListener("dragover", e => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = this.native() ? "copy" : "none";
    });
    document.addEventListener("dragleave", e => {
      if (hasFiles(e) && --this.depth <= 0) hide();
    });
    document.addEventListener("drop", e => {
      hide();
      if (!hasFiles(e)) return;
      e.preventDefault();
      if (!this.native()) toast("Drag and drop works in the HandBroken app window. In a browser tab, pick a folder on the left and scan it.", true);
    });
    window.addEventListener("blur", hide);

    $$("[data-pick]").forEach(b => b.addEventListener("click", async () => {
      try {
        const paths = await window.pywebview.api.pick(b.dataset.pick);
        if (paths && paths.length) this.receive(paths);
      } catch (e) { fail(e); }
    }));
    if (this.native()) this.onNative();
    else window.addEventListener("pywebviewready", () => this.onNative());
  },

  native: () => !!(window.pywebview && window.pywebview.api),

  onNative() {
    document.body.classList.add("native");
    $("#pick-actions").hidden = false;
    $("#files-empty").textContent = "Drag video files or folders onto this window to scan them, or pick a folder on the left.";
  },

  receive(paths, unresolved = []) {
    if (unresolved.length) toast(`Couldn't find where these are on disk: ${unresolved.join(", ")}`, true);
    if (!paths.length) return;
    if (!location.hash.startsWith("#library")) location.hash = "#library";
    const n = paths.length;
    toast(n === 1 ? `Scanning ${baseName(paths[0]) || paths[0]}…` : `Scanning ${n} dropped items…`);
    Library.scanPaths(paths);
  },
};
window.Drop = Drop;

// ── Compare ───────────────────────────────────────────────────────────────────

const Compare = {
  path: null, scan: null, info: null, profiles: null, settings: null,
  overrides: {}, clip: null, mode: "wipe", zoom: 1, wipe: 0.5,
  clipLen: 5, lastStart: null, estimate: null, encoders: null,
  reqId: 0, stillReq: 0,

  init() {
    this.vs = $("#v-src"); this.va = $("#v-av1");
    this.viewer = $("#viewer");

    $$("[data-mode]").forEach(b => b.addEventListener("click", () => this.setMode(b.dataset.mode)));
    $$("[data-zoom]").forEach(b => b.addEventListener("click", () => this.setZoom(+b.dataset.zoom)));
    $("#play-btn").addEventListener("click", () => this.togglePlay());
    $("#step-back").addEventListener("click", () => this.step(-1));
    $("#step-fwd").addEventListener("click", () => this.step(1));
    $("#clip-pos").addEventListener("input", e => this.seekClip(e.target.value / 1000 * (this.clip?.duration || 0)));

    // wipe: drag anywhere on the viewer
    let dragging = false;
    const setWipe = e => {
      const r = this.viewer.getBoundingClientRect();
      this.wipe = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
      this.applyWipe();
    };
    this.viewer.addEventListener("pointerdown", e => {
      if (this.mode === "side") return;
      dragging = true; this.viewer.setPointerCapture(e.pointerId); setWipe(e);
    });
    this.viewer.addEventListener("pointermove", e => {
      if (dragging) setWipe(e);
      if (this.zoom > 1) {
        const r = this.viewer.getBoundingClientRect();
        $("#stage").style.transformOrigin = `${(e.clientX - r.left) / r.width * 100}% ${(e.clientY - r.top) / r.height * 100}%`;
      }
    });
    this.viewer.addEventListener("pointerup", () => { dragging = false; });
    this.viewer.addEventListener("keydown", e => {
      if (e.key === " ") { e.preventDefault(); this.togglePlay(); }
      if (e.key === "ArrowLeft") { e.preventDefault(); e.shiftKey ? (this.wipe = Math.max(0, this.wipe - .05), this.applyWipe()) : this.step(-1); }
      if (e.key === "ArrowRight") { e.preventDefault(); e.shiftKey ? (this.wipe = Math.min(1, this.wipe + .05), this.applyWipe()) : this.step(1); }
    });

    // timeline
    const tl = $("#timeline");
    tl.addEventListener("mousemove", e => {
      if (!this.info) return;
      const r = tl.getBoundingClientRect(), x = e.clientX - r.left;
      const h = $("#tl-hover");
      h.hidden = false; h.style.left = x + "px";
      h.firstElementChild.textContent = fmtTC(x / r.width * this.info.duration, false);
    });
    tl.addEventListener("mouseleave", () => { $("#tl-hover").hidden = true; });
    tl.addEventListener("click", e => {
      if (!this.info) return;
      const r = tl.getBoundingClientRect();
      const t = (e.clientX - r.left) / r.width * this.info.duration - this.clipLen / 2;
      this.encodeAt(Math.max(0, t));
    });

    // tuning
    $("#q-range").addEventListener("input", e => { $("#q-value").textContent = `${this.profile().label} ${e.target.value}`; });
    $("#q-range").addEventListener("change", e => { this.overrides.quality = +e.target.value; this.settingsChanged(); });
    $("#enc-select").addEventListener("change", async e => {
      if (e.target.value) this.overrides.encoder = e.target.value; else delete this.overrides.encoder;
      delete this.overrides.quality;          // new scale → start from that encoder's default
      await this.refreshSettings();
      this.settingsChanged();
    });
    $("#crop-check").addEventListener("change", e => {
      if (e.target.checked) delete this.overrides.crop; else this.overrides.crop = false;
      this.settingsChanged();
    });
    $("#len-select").addEventListener("change", e => {
      this.clipLen = +e.target.value;
      if (this.lastStart != null) this.encodeAt(this.lastStart);
    });
    $("#est-btn").addEventListener("click", () => this.runEstimate());
    $("#cmp-enqueue").addEventListener("click", () => this.enqueue());
    $("#cmp-default").addEventListener("click", () => this.saveDefault());

    // keep the AV1 video locked to the source video
    const sync = () => {
      if (!this.vs.paused && this.va.readyState >= 2 && Math.abs(this.va.currentTime - this.vs.currentTime) > 0.06)
        this.va.currentTime = this.vs.currentTime;
      if (this.clip) {
        $("#clip-pos").value = Math.round(this.vs.currentTime / this.clip.duration * 1000);
        $("#tc").textContent = fmtTC(this.clip.start + this.vs.currentTime);
      }
      requestAnimationFrame(sync);
    };
    requestAnimationFrame(sync);
    this.vs.addEventListener("play", () => { $("#play-btn").textContent = "❚❚"; $("#play-btn").setAttribute("aria-label", "Pause"); });
    this.vs.addEventListener("pause", () => { $("#play-btn").textContent = "▶"; $("#play-btn").setAttribute("aria-label", "Play"); });
    this.applyWipe();
  },

  profile() {
    const enc = this.settings?.video.encoder_profile || "amd";
    return this.profiles?.[enc] || { label: "", min: 0, max: 63, higher_is_better: false };
  },

  async open(path, scan = null) {
    this.path = path; this.scan = scan;
    const link = "#compare?path=" + encodeURIComponent(path) + (scan ? "&scan=" + encodeURIComponent(scan) : "");
    // push when arriving from another view so Back returns there
    if (location.hash !== link) history[location.hash.startsWith("#compare") ? "replaceState" : "pushState"](null, "", link);
    $$(".view").forEach(v => v.classList.toggle("active", v.dataset.view === "compare"));
    $$("[data-nav]").forEach(a => a.classList.toggle("active", a.dataset.nav === "compare"));
    this.overrides = {}; this.clip = null; this.lastStart = null; this.estimate = null;
    $("#cmp-empty").hidden = true; $("#cmp").hidden = false;
    $("#cmp-name").textContent = baseName(path);
    $("#cmp-meta").textContent = "Reading file…";
    $("#thumbs").innerHTML = ""; $("#tl-clip").hidden = true;
    this.vs.removeAttribute("src"); this.va.removeAttribute("src");
    $("#viewer-msg").hidden = false;
    $("#clip-stats").innerHTML = '<span class="muted">No clip encoded yet.</span>';
    this.renderEstimate();
    this.busy("Reading the file and making the timeline…");
    try {
      if (!this.encoders) this.encoders = await api("/api/encoders").catch(() => ({}));
      const d = await api("/api/preview/open", { path, scan });
      if (this.path !== path) return;
      this.info = d; this.profiles = d.profiles; this.settings = d.settings;
      const v = d.record.video;
      $("#cmp-meta").innerHTML = `${videoDesc(v)}, ${fmtGB(d.record.size_gb)}, ${fmtDur(d.duration)}, ${fmtKbps(v.bitrate_kbps)}`;
      $("#thumbs").innerHTML = d.thumbs.map(t => `<img src="${t.url}" alt="" loading="lazy" draggable="false">`).join("");
      this.renderEncoderSelect();
      this.renderTune();
      this.busy(null);
      this.encodeAt(Math.max(0, d.duration * 0.3 - this.clipLen / 2));   // something useful straight away
    } catch (e) { this.busy(null); $("#cmp-meta").textContent = ""; fail(e); }
  },

  renderEncoderSelect() {
    const sel = $("#enc-select");
    const caps = this.encoders?.caps || {};
    const names = Object.keys(this.profiles).filter(n => caps[n]?.ok !== false || n === this.settings.video.encoder_profile);
    const cur = this.profiles[this.settings.video.encoder_profile];
    sel.innerHTML = `<option value="">Default (${esc(cur ? cur.short : this.settings.video.encoder_profile)})</option>` +
      names.map(n => `<option value="${n}">${esc(this.profiles[n].name)}</option>`).join("");
    sel.value = this.overrides.encoder || "";
  },

  renderTune() {
    const s = this.settings, vs = s.video, p = this.profile();
    const q = $("#q-range");
    q.min = p.min; q.max = p.max; q.value = vs.quality;
    // Put "better" on the right for every encoder, whatever its scale direction
    q.style.direction = p.higher_is_better ? "ltr" : "rtl";
    $("#q-left").textContent = "Smaller file";
    $("#q-right").textContent = "Better picture";
    $("#q-value").textContent = vs.quality_label;
    const kind = vs.quality_kind === "efficient" ? "re-encode" : "normal";
    $("#q-note").textContent = `Default for this file: ${p.label} ${vs.default_quality} (${kind}).` +
      (vs.encoder_note ? " " + vs.encoder_note + "." : "");
    const crop = s.detected_crop;
    $("#crop-check").disabled = !crop;
    $("#crop-check").checked = crop ? this.overrides.crop !== false : false;
    $("#crop-label").textContent = crop ? `Crop black bars (${crop.split(":").slice(0, 2).join("×")})` : "No black bars found";
    $("#tag-av1").textContent = `AV1 ${vs.quality_label}`;
  },

  async refreshSettings() {
    this.settings = await api("/api/preview/settings", { path: this.path, overrides: this.overrides });
    this.renderTune();
  },

  async settingsChanged() {
    try { await this.refreshSettings(); } catch (e) { return fail(e); }
    if (this.estimate) { this.estimate.stale = true; this.renderEstimate(); }
    if (this.lastStart != null) this.encodeAt(this.lastStart);
  },

  busy(text) {
    $("#busy").hidden = !text;
    $("#busy-text").textContent = text || "";
  },

  async encodeAt(start) {
    const id = ++this.reqId;
    this.lastStart = start;
    const len = Math.min(this.clipLen, this.info.duration);
    const tl = $("#tl-clip");
    tl.hidden = false;
    tl.style.left = (start / this.info.duration * 100) + "%";
    tl.style.width = (len / this.info.duration * 100) + "%";
    this.busy(`Encoding ${len} s at ${fmtTC(start, false)} with ${this.settings.video.quality_label}…`);
    try {
      const c = await api("/api/preview/clip", { path: this.path, start, duration: len, overrides: this.overrides });
      if (id !== this.reqId) return;          // a newer click won
      const t = this.clip && this.vs.currentTime < c.duration ? this.vs.currentTime : 0;
      const wasPlaying = this.clip ? !this.vs.paused : true;
      this.clip = c;
      $("#viewer-msg").hidden = true;
      await this.loadVideos(c, t, wasPlaying);
      this.renderClipStats();
      if (this.mode === "still") this.loadStill();
    } catch (e) {
      if (id === this.reqId) fail(e);
    } finally {
      if (id === this.reqId) this.busy(null);
    }
  },

  loadVideos(c, t, play) {
    const ready = v => new Promise(res => {
      if (v.readyState >= 2) return res();
      v.addEventListener("loadeddata", res, { once: true });
      v.addEventListener("error", res, { once: true });
    });
    this.vs.src = c.src_url; this.va.src = c.av1_url;
    return Promise.all([ready(this.vs), ready(this.va)]).then(() => {
      this.vs.currentTime = t; this.va.currentTime = t;
      if (play && this.mode !== "still") this.play();
    });
  },

  renderClipStats() {
    const c = this.clip;
    const ratio = c.src_kbps ? c.av1_kbps / c.src_kbps : null;
    $("#clip-stats").innerHTML = `
      <dt>This clip</dt><dd>${fmtTC(c.start, false)}, ${c.duration} s, ${c.width}×${c.height}</dd>
      <dt>Source</dt><dd class="v-src">${fmtKbps(c.src_kbps)}</dd>
      <dt>AV1</dt><dd class="v-av1">${fmtKbps(c.av1_kbps)}${ratio ? ` (${Math.round(ratio * 100)}% of source)` : ""}</dd>
      <dt>Encoded in</dt><dd>${c.encode_sec} s${c.encode_fps ? `, ${c.encode_fps} fps` : ""}${c.attempts > 1 ? `, after ${c.attempts - 1} retr${c.attempts > 2 ? "ies" : "y"}` : ""}</dd>`;
  },

  play() { this.vs.play().catch(() => {}); this.va.play().catch(() => {}); },
  pause() { this.vs?.pause(); this.va?.pause(); },
  togglePlay() {
    if (!this.clip) return;
    if (this.mode === "still") this.setMode("wipe");
    this.vs.paused ? this.play() : this.pause();
  },
  seekClip(t) {
    if (!this.clip) return;
    this.vs.currentTime = t; this.va.currentTime = t;
    if (this.mode === "still") this.loadStillDebounced();
  },
  step(dir) {
    if (!this.clip) return;
    this.pause();
    const fps = this.info.record.video.fps || 24;
    this.seekClip(Math.min(this.clip.duration - 0.01, Math.max(0, this.vs.currentTime + dir / fps)));
  },

  setMode(m) {
    this.mode = m;
    $$("[data-mode]").forEach(b => b.classList.toggle("on", b.dataset.mode === m));
    this.viewer.classList.toggle("mode-side", m === "side");
    this.viewer.classList.toggle("mode-still", m === "still");
    if (m === "still") { this.pause(); this.loadStill(); }
    this.applyWipe();
  },
  setZoom(z) {
    this.zoom = z;
    $$("[data-zoom]").forEach(b => b.classList.toggle("on", +b.dataset.zoom === z));
    $("#stage").style.transform = z > 1 ? `scale(${z})` : "";
    this.viewer.classList.toggle("zoomed", z > 1);
  },
  applyWipe() {
    const pct = this.mode === "side" ? 0 : this.wipe * 100;
    $("#layer-av1").style.clipPath = this.mode === "side" ? "none" : `inset(0 0 0 ${pct}%)`;
    $("#wipe-line").style.left = pct + "%";
  },

  async loadStill() {
    if (!this.clip) return;
    const id = ++this.stillReq;
    this.busy("Grabbing the exact same frame from both…");
    try {
      const s = await api("/api/preview/still", { path: this.path, clip_id: this.clip.clip_id, t: this.vs.currentTime });
      if (id !== this.stillReq) return;
      $("#i-src").src = s.src_url; $("#i-av1").src = s.av1_url;
    } catch (e) { fail(e); } finally { this.busy(null); }
  },
  loadStillDebounced() {
    clearTimeout(this._stillT);
    this._stillT = setTimeout(() => this.loadStill(), 250);
  },

  async runEstimate() {
    const btn = $("#est-btn");
    btn.disabled = true;
    const note = $("#est-note");
    note.className = "small"; note.textContent = "Encoding 6 samples across the file…";
    const tick = setInterval(() => {
      const e = State.data?.estimate;
      if (e?.status === "running" && e.path === this.path)
        note.textContent = `Encoding samples across the file… ${Math.round(e.progress * 100)}%`;
    }, 500);
    try {
      const r = await api("/api/preview/estimate", { path: this.path, overrides: this.overrides });
      if (!r.superseded) { this.estimate = r; this.renderEstimate(); }
    } catch (e) { note.textContent = ""; fail(e); }
    finally { clearInterval(tick); btn.disabled = false; }
  },

  renderEstimate() {
    const e = this.estimate, box = $("#size-est"), note = $("#est-note");
    const src = this.info?.record ? this.info.record.size_gb * 1024 ** 3 : null;
    box.classList.toggle("stale", !!e?.stale);
    box.classList.remove("over");
    $("#sb-src-val").textContent = src ? fmtBytes(src) : "–";
    if (!e) {
      $("#sb-av1").style.width = "0"; $("#sb-range").style.width = "0";
      $("#sb-av1-val").textContent = "–";
      note.className = "small muted";
      note.textContent = "Encodes a few seconds at 6 points in the file and scales up. Takes a few seconds on a GPU.";
      return;
    }
    const max = Math.max(e.src_bytes, e.high_bytes);
    $("#sb-src").style.width = (e.src_bytes / max * 100) + "%";
    $("#sb-av1").style.width = (e.est_bytes / max * 100) + "%";
    $("#sb-range").style.left = (e.low_bytes / max * 100) + "%";
    $("#sb-range").style.width = ((e.high_bytes - e.low_bytes) / max * 100) + "%";
    $("#sb-av1-val").textContent = "≈ " + fmtBytes(e.est_bytes);
    const pct = Math.round(e.ratio * 100);
    let msg = `${fmtBytes(e.low_bytes)} to ${fmtBytes(e.high_bytes)}, about ${pct}% of the source (${e.quality_label}, video ${fmtKbps(e.video_kbps)} + audio ${fmtKbps(e.audio_kbps)}).`;
    note.className = "small";
    if (e.high_bytes > e.src_bytes * 1.1 || e.ratio > 1.1) {
      box.classList.add("over"); note.classList.add("warn");
      msg = `Likely larger than the source: ${fmtBytes(e.est_bytes)} vs ${fmtBytes(e.src_bytes)}. The encode would be thrown away and the original kept — lower the quality or skip this file. ` + msg;
    } else if (e.high_bytes > e.src_bytes * 0.9) {
      note.classList.add("warn");
      msg = "Could end up about the same size as the source. " + msg;
    }
    if (e.stale) msg = "Settings changed since this estimate. " + msg;
    note.textContent = msg;
  },

  async enqueue() {
    try {
      await api("/api/queue/add", { path: this.path, overrides: this.overrides });
      toast(`Added ${baseName(this.path)} to the queue with ${this.settings.video.quality_label}.`);
    } catch (e) { fail(e); }
  },

  async saveDefault() {
    const vs = this.settings.video;
    const kind = vs.quality_kind;   // transparent | efficient
    try {
      await api("/api/config", { quality: { [vs.encoder_profile]: { [kind]: vs.quality } } });
      const what = kind === "efficient" ? "re-encodes of HEVC/AV1" : "normal sources";
      toast(`${vs.quality_label} is now the default for ${what} on ${vs.encoder_profile}.`);
      Settings.loaded = false;
      const d = await api("/api/config");
      this.profiles = d.profiles;
    } catch (e) { fail(e); }
  },
};
views.compare = {};

// ── Queue ─────────────────────────────────────────────────────────────────────

const Queue = {
  init() {
    $("#q-start").addEventListener("click", () => api("/api/queue/start", {}).catch(fail));
    $("#q-pause").addEventListener("click", () => api("/api/queue/pause", {}).then(() => toast("The queue will stop after the current file.")).catch(fail));
    $("#q-cancel").addEventListener("click", () => api("/api/queue/cancel", {}).catch(fail));
    $("#q-clear").addEventListener("click", () => api("/api/queue/clear", {}).catch(fail));
    $("#qlist").addEventListener("click", e => {
      const b = e.target.closest("button[data-act]");
      if (!b) return;
      const id = b.closest("[data-id]").dataset.id, act = b.dataset.act;
      if (act === "up" || act === "down") api("/api/queue/move", { id, delta: act === "up" ? -1 : 1 }).catch(fail);
      else if (act === "compare") Compare.open(b.dataset.path);
      else api("/api/queue/" + act, { id }).catch(fail);
    });
    State.listeners.push(s => this.render(s.queue));
  },

  statusText(it) {
    const r = it.result, p = it.progress;
    switch (it.status) {
      case "pending": return "Waiting";
      case "running":
        if (!p || p.percent == null) return "Starting…";
        return `${p.percent.toFixed(1)}%, ${p.fps ? p.fps.toFixed(0) + " fps" : ""}${p.speed ? `, ${p.speed.toFixed(2)}×` : ""}${p.eta_sec != null ? `, ${fmtDur(p.eta_sec)} left` : ""}`;
      case "done": return `Done: ${fmtBytes(r.in_bytes)} to ${fmtBytes(r.out_bytes)} (${r.message}) in ${fmtDur(r.elapsed_sec)}`;
      case "kept_original": return r.message;
      case "skipped": return "Already encoded";
      case "cancelled": return "Cancelled, original untouched";
      case "failed": return "Failed: " + (r?.message || "unknown error");
    }
    return it.status;
  },

  render(q) {
    const list = $("#qlist");
    $("#q-empty").hidden = q.items.length > 0;
    const pending = q.items.some(i => i.status === "pending");
    $("#q-start").disabled = q.running || !pending;
    $("#q-start").textContent = q.running ? "Running" : "Start";
    $("#q-pause").disabled = !q.running || q.pause_requested;
    $("#q-cancel").disabled = !q.running;
    $("#q-saved").textContent = q.saved_bytes > 0 ? `Saved ${fmtBytes(q.saved_bytes)} so far` : "";
    const html = q.items.map(it => {
      const pct = it.status === "running" ? (it.progress?.percent ?? 0) : (it.status === "done" ? 100 : 0);
      const ov = it.overrides || {};
      const tuned = ov.quality != null ? ` <span class="badge">tuned: ${esc(it.quality_label || "q " + ov.quality)}</span>` : "";
      const btns = it.status === "pending"
        ? `<button data-act="up" aria-label="Move up">↑</button><button data-act="down" aria-label="Move down">↓</button><button data-act="remove">Remove</button>`
        : (it.status === "failed" || it.status === "cancelled")
          ? `<button data-act="retry">Retry</button><button data-act="remove">Remove</button>`
          : it.status === "running" ? "" : `<button data-act="remove">Remove</button>`;
      return `<li class="qitem ${it.status}" data-id="${it.id}">
        <div><div class="qname">${esc(it.name)}${tuned}</div>
          <div class="qmeta">${esc(it.video)}, ${fmtGB(it.size_gb)}, ${fmtDur((it.duration_min || 0) * 60)}${it.encoder ? `, ${esc(it.encoder)}` : ""}</div></div>
        <div class="qprog">${it.status === "running" || it.status === "done" ? `<div class="bar"><span style="width:${pct}%"></span></div>` : ""}
          <span class="qstat st-${it.status}">${esc(this.statusText(it))}</span></div>
        <div class="qbtns"><button data-act="compare" data-path="${esc(it.path)}">Compare</button>${btns}</div>
      </li>`;
    }).join("");
    if (html !== this._last) { list.innerHTML = html; this._last = html; }
  },
};
views.queue = {};

// ── Review ────────────────────────────────────────────────────────────────────

const Review = {
  init() {
    $("#review-select").addEventListener("change", () => this.load());
    $("#review-list").addEventListener("click", e => this.onClick(e));
  },
  async load() {
    const name = $("#review-select").value;
    const box = $("#review-list");
    if (!name) { box.innerHTML = ""; $("#review-empty").hidden = false; return; }
    try {
      const folders = await api("/api/review?name=" + encodeURIComponent(name));
      $("#review-empty").hidden = folders.some(f => f.items.length);
      box.innerHTML = folders.filter(f => f.items.length).map(f => {
        const orig = f.items.reduce((a, i) => a + i.orig_bytes, 0);
        const enc = f.items.reduce((a, i) => a + (i.encoded_bytes || 0), 0);
        return `<div class="rv-folder" data-folder="${esc(f.folder)}">
          <div class="rv-head">
            <div><div class="rv-path">${esc(dirName(f.folder))}</div>
              <div class="muted small">${f.items.length} original${f.items.length === 1 ? "" : "s"}: ${fmtBytes(orig)}, encoded ${fmtBytes(enc)}. Deleting frees ${fmtBytes(orig)}.</div></div>
            <div class="rv-acts">
              <button class="btn" data-act="revert">Restore originals</button>
              <button class="btn btn-danger" data-act="clean">Delete originals</button>
            </div>
          </div>
          <ul class="rv-items">${f.items.map(i => `<li><span>${esc(i.name)}</span><span class="num">${fmtBytes(i.orig_bytes)}</span><span class="num">${i.encoded ? fmtBytes(i.encoded_bytes) : "no encode"}</span><span class="num">${i.encoded_bytes ? Math.round(i.encoded_bytes / i.orig_bytes * 100) + "%" : ""}</span></li>`).join("")}</ul>
        </div>`;
      }).join("");
    } catch (e) { fail(e); }
  },
  onClick(e) {
    const b = e.target.closest("button[data-act]");
    if (!b) return;
    const folderEl = b.closest("[data-folder]"), folder = folderEl.dataset.folder;
    const acts = $(".rv-acts", folderEl);
    const act = b.dataset.act;
    if (act === "clean" || act === "revert") {
      const msg = act === "clean"
        ? "Delete these originals for good?"
        : "Restore the originals and delete the encoded files?";
      acts.innerHTML = `<span class="confirm">${msg}
        <button class="btn" data-act="cancel">Keep them</button>
        <button class="btn ${act === "clean" ? "btn-danger" : "btn-primary"}" data-act="do-${act}">${act === "clean" ? "Delete originals" : "Restore originals"}</button></span>`;
    } else if (act === "cancel") {
      this.load();
    } else if (act.startsWith("do-")) {
      const kind = act.slice(3);
      api(`/api/review/${kind}`, { folders: [folder] }).then(r => {
        if (kind === "clean") toast(`Deleted ${r.deleted} original${r.deleted === 1 ? "" : "s"}, freed ${fmtBytes(r.freed_bytes)}.`);
        else toast(`Restored ${r.reverted} original${r.reverted === 1 ? "" : "s"}.`);
        if (r.errors?.length) toast(r.errors.join("\n"), true);
        this.load();
      }).catch(fail);
    }
  },
};
views.review = { onShow: () => Library.refreshScans().then(() => Review.load()) };

// ── Settings ──────────────────────────────────────────────────────────────────

const Settings = {
  loaded: false,
  init() {
    $("#settings-save").addEventListener("click", () => this.save());
    $("#enc-detect").addEventListener("click", () => this.detect(true));
  },
  async load() {
    try {
      const d = await api("/api/config");
      this.data = d;
      const c = d.config, profiles = d.profiles;
      const names = Object.keys(profiles);
      const opt = (n, title, req) => `
        <label class="enc-opt"><span><input type="radio" name="encoder" value="${n}" ${c.encoder === n ? "checked" : ""}>${esc(title)}</span>
          <span class="avail muted" data-avail="${n}">Checking…</span>
          ${req ? `<span class="req muted small" hidden>${esc(req)}</span>` : ""}</label>`;
      $("#enc-grid").innerHTML = opt("auto", "Automatic (best available)", "")
        + names.map(n => opt(n, profiles[n].name, profiles[n].requirements)).join("");
      $("#qtable tbody").innerHTML = names.map(n => {
        const p = profiles[n];
        return `<tr data-enc="${n}"><td>${esc(p.name)}</td>
          <td class="muted">${esc(p.label)} ${p.min}–${p.max}, ${p.higher_is_better ? "higher" : "lower"} is better</td>
          <td><input type="number" data-kind="transparent" min="${p.min}" max="${p.max}" value="${p.transparent}" aria-label="${esc(p.name)} normal"></td>
          <td><input type="number" data-kind="efficient" min="${p.min}" max="${p.max}" value="${p.efficient}" aria-label="${esc(p.name)} re-encode"></td>
          <td><button class="link" data-reset="${n}">Reset</button></td></tr>`;
      }).join("");
      $$("[data-reset]").forEach(b => b.addEventListener("click", () => {
        const p = profiles[b.dataset.reset], row = b.closest("tr");
        $('[data-kind="transparent"]', row).value = p.default_transparent;
        $('[data-kind="efficient"]', row).value = p.default_efficient;
      }));
      $("#fallback10").value = c.fallback_10bit;
      $("#keep-larger").checked = !!c.keep_larger;
      $("#tools").innerHTML = Object.entries(d.tools).map(([k, v]) => `<dt>${esc(k.replace("_path", ""))}</dt><dd>${esc(v)}</dd>`).join("")
        + `<dt>Data folder</dt><dd>${esc(d.app_dir)}</dd>`;
      this.loaded = true;
      this.detect(false);
    } catch (e) { fail(e); }
  },
  async detect(force) {
    $$("[data-avail]").forEach(el => { el.textContent = "Checking…"; });
    try {
      const r = await api("/api/encoders" + (force ? "?force=1" : ""));
      Compare.encoders = r;
      const profiles = this.data?.profiles || {};
      $$("[data-avail]").forEach(el => {
        const n = el.dataset.avail;
        if (n === "auto") {
          el.textContent = `Uses ${profiles[r.auto]?.short || r.auto} on this machine`;
          el.style.color = "var(--ok)";
          return;
        }
        const c = r.caps[n] || {};
        el.textContent = !c.ok ? "Not available on this machine"
          : c["10bit"] ? "Available, 8-bit and 10-bit" : "Available, 8-bit only";
        el.style.color = c.ok ? "var(--ok)" : "";
        const req = el.parentElement.querySelector(".req");
        if (req) req.hidden = !!c.ok;
      });
    } catch (e) { fail(e); }
  },
  async save() {
    const quality = {};
    $$("#qtable tr[data-enc]").forEach(row => {
      quality[row.dataset.enc] = {
        transparent: +$('[data-kind="transparent"]', row).value,
        efficient: +$('[data-kind="efficient"]', row).value,
      };
    });
    const enc = $('input[name="encoder"]:checked')?.value;
    try {
      await api("/api/config", { encoder: enc, quality, fallback_10bit: $("#fallback10").value, keep_larger: $("#keep-larger").checked });
      toast("Settings saved. They apply to the next file the queue starts.");
    } catch (e) { fail(e); }
  },
};
views.settings = { onShow: () => Settings.load() };

// ── Log ───────────────────────────────────────────────────────────────────────

const Log = {
  after: 0,
  async fetch() {
    try {
      const lines = await api("/api/log?after=" + this.after);
      if (lines.length) {
        const pre = $("#log");
        const frag = document.createDocumentFragment();
        lines.forEach(l => {
          const s = document.createElement("span");
          s.className = l.level; s.textContent = l.text + "\n";
          frag.append(s);
        });
        pre.append(frag);
        while (pre.childNodes.length > 3000) pre.firstChild.remove();
        this.after = lines[lines.length - 1].n;
        if ($("#log-follow").checked) pre.scrollTop = pre.scrollHeight;
      }
    } catch { /* ignore */ }
  },
};
views.log = { onShow: () => Log.fetch() };
State.listeners.push(s => { if (s.log_counter > Log.after && $('[data-view="log"]').classList.contains("active")) Log.fetch(); });

// ── boot ──────────────────────────────────────────────────────────────────────

Library.init();
Drop.init();
Compare.init();
Queue.init();
Review.init();
Settings.init();
show(location.hash.slice(1) || "library");
poll();
