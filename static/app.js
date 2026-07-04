const PHASE_LABELS = {
  index: "Indexing files…",
  exact_dedupe: "Hashing & finding exact duplicates…",
  dates: "Reading metadata & resolving dates…",
  near_dup: "Scanning for near-duplicate photos…",
  copy: "Copying files to sorted structure…",
};

const PHASE_ENDPOINTS = {
  index: "/api/index/start",
  exact_dedupe: "/api/dedupe/start",
  dates: "/api/dates/start",
  near_dup: "/api/near_dup/start",
};

const MONTH_NAMES = {
  "01": "January", "02": "February", "03": "March", "04": "April",
  "05": "May", "06": "June", "07": "July", "08": "August",
  "09": "September", "10": "October", "11": "November", "12": "December",
};

async function postJSON(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  return res.json();
}

/* ---------------- themes ---------------- */
const THEMES = ["blueprint", "darkroom", "phosphor", "gallery", "midnight"];

function applyTheme(name) {
  if (!THEMES.includes(name)) name = "blueprint";
  document.documentElement.dataset.theme = name;
  try { localStorage.setItem("pcf-theme", name); } catch (e) {}
  const sel = document.getElementById("theme-select");
  if (sel && sel.value !== name) sel.value = name;
}

/* ---------------- actions ---------------- */
async function addDirectories() {
  const raw = document.getElementById("dirs-input").value;
  const data = await postJSON("/api/directories/add", { directories: raw });
  const list = document.getElementById("dirs-list");
  list.textContent = "";
  data.all.forEach(d => {
    const li = document.createElement("li");
    li.textContent = d;
    list.appendChild(li);
  });
  document.getElementById("dirs-input").value = "";
}

function showConsoleAndPoll() {
  const c = document.getElementById("console");
  if (c && c.classList.contains("hidden")) toggleConsole();
  pollStatus();
}

function handleStartReply(data) {
  if (!data.started) {
    alert(data.error || "Couldn't start — a job may still be running.");
    return false;
  }
  showConsoleAndPoll();
  return true;
}

async function startAuto() {
  handleStartReply(await postJSON("/api/auto/start", {}));
}

async function resumeAuto() {
  handleStartReply(await postJSON("/api/auto/start", { resume: true }));
}

async function startPhase(phase) {
  const url = PHASE_ENDPOINTS[phase] || `/api/${phase}/start`;
  handleStartReply(await postJSON(url, {}));
}

async function startNearDup() {
  const threshold = parseInt(document.getElementById("near-dup-threshold").value, 10);
  handleStartReply(await postJSON("/api/near_dup/start", { threshold }));
}

async function startCopy(isResume) {
  const output_dir = document.getElementById("output-dir").value.trim();
  if (!output_dir && !isResume) { alert("Enter an output directory first."); return; }
  // On resume the server falls back to the saved output directory.
  handleStartReply(await postJSON("/api/copy/start", output_dir ? { output_dir } : {}));
}

async function cancelJob() {
  if (!confirm("Stop the current phase? Progress is saved — a Resume button will appear on that step.")) return;
  await postJSON("/api/job/cancel", {});
}

async function saveWorkers() {
  const workers = parseInt(document.getElementById("workers").value, 10);
  await postJSON("/api/settings/workers", { workers });
}

async function saveStampSources() {
  const sources = [...document.querySelectorAll(".stamp-src:checked")].map(c => c.value);
  await postJSON("/api/settings/stamp_sources", { sources });
}

async function saveCopyOpts() {
  await postJSON("/api/settings/copy_opts", {
    json_full_meta: document.getElementById("opt-json-meta").checked,
    copy_sidecars: document.getElementById("opt-json-copy").checked,
  });
}

async function saveVideoLimit() {
  const gb = parseFloat(document.getElementById("video-limit").value) || 0;
  await postJSON("/api/settings/video_limit", { gb });
}

function toggleConsole() {
  const c = document.getElementById("console");
  const btn = document.getElementById("console-toggle");
  c.classList.toggle("hidden");
  if (btn) btn.textContent = c.classList.contains("hidden") ? "Show console" : "Hide console";
  if (!c.classList.contains("hidden")) c.scrollTop = c.scrollHeight;
}

/* ---------------- review page ---------------- */
/* ---------------- console (incremental, no flicker) ---------------- */
const consoleState = { lastLine: null };

function updateConsole(log) {
  if (!log || !log.length) return;
  const c = document.getElementById("console");
  if (!c) return;
  const atBottom = c.scrollHeight - c.scrollTop - c.clientHeight < 40 || !c.childElementCount;

  const idx = consoleState.lastLine ? log.lastIndexOf(consoleState.lastLine) : -1;
  if (idx === log.length - 1) return;             // nothing new — no DOM touch at all

  const frag = document.createDocumentFragment();
  const newLines = idx >= 0 ? log.slice(idx + 1) : log;
  if (idx < 0) c.textContent = "";                // first render or buffer rolled past us
  for (const line of newLines) {
    const div = document.createElement("div");
    div.className = "console-line";
    div.textContent = line;
    frag.appendChild(div);
  }
  c.appendChild(frag);
  while (c.childElementCount > 400) c.removeChild(c.firstChild);
  if (atBottom) c.scrollTop = c.scrollHeight;
  consoleState.lastLine = log[log.length - 1];
}

/* ---------------- date panels (photos LEFT, videos RIGHT) ----------------
   Each panel shows counts per year/month with month names. During the
   near-duplicate scan the photo panel gains a live "hashed" column; during
   the copy step both panels gain a "copied" column. Collapse state per year
   is preserved across live updates. */
const SB = {
  photo: { hist: null, sec: null, secLabel: "", cache: "" },
  video: { hist: null, sec: null, secLabel: "", cache: "" },
};

function clearSecondaries() {
  for (const cat of ["photo", "video"]) {
    SB[cat].sec = null;
    SB[cat].secLabel = "";
    SB[cat].cache = "";
  }
}

function renderCatSidebar(cat) {
  const s = SB[cat];
  if (!s.hist) return;
  const body = document.getElementById(`sb-${cat}-body`);
  const panel = document.getElementById(`sb-${cat}`);
  if (!body || !panel) return;

  const cacheKey = JSON.stringify([s.hist, s.sec, s.secLabel]);
  if (cacheKey === s.cache) return;               // unchanged — no DOM touch
  s.cache = cacheKey;

  panel.classList.remove("hidden");

  const legend = document.getElementById(`sb-${cat}-legend`);
  if (legend) {
    if (s.sec) {
      legend.textContent = `${s.secLabel} / total per period`;
      legend.classList.remove("hidden");
    } else {
      legend.classList.add("hidden");
    }
  }

  // remember which years the user collapsed
  const openState = {};
  body.querySelectorAll("details").forEach(d => { openState[d.dataset.year] = d.open; });

  const years = {};
  let grand = 0;
  for (const [ym, n] of Object.entries(s.hist)) {
    grand += n;
    const y = ym.slice(0, 4);
    const key = /^\d{4}$/.test(y) ? y : "Unsorted";
    years[key] = years[key] || { total: 0, sec: 0, months: {} };
    years[key].total += n;
    if (s.sec) years[key].sec += s.sec[ym] || 0;
    if (key !== "Unsorted") {
      years[key].months[ym.slice(5, 7)] = { n, sec: s.sec ? (s.sec[ym] || 0) : null };
    }
  }
  // Unsorted bucket may exist only in the secondary map (e.g. dateless photos scanned)
  if (s.sec && s.sec["Unsorted"] && !years["Unsorted"]) {
    years["Unsorted"] = { total: 0, sec: s.sec["Unsorted"], months: {} };
  }

  const totalEl = document.getElementById(`sb-${cat}-total`);
  if (totalEl) totalEl.textContent = grand.toLocaleString();

  const frag = document.createDocumentFragment();
  Object.keys(years).sort((a, b) => b.localeCompare(a)).forEach(y => {
    const det = document.createElement("details");
    det.className = "sb-year";
    det.dataset.year = y;
    det.open = y in openState ? openState[y] : true;
    const sum = document.createElement("summary");
    const ysec = s.sec ? `<span class="sb-sec">${years[y].sec.toLocaleString()}/</span>` : "";
    sum.innerHTML = `<span>${y}</span><span class="sb-year-count">${ysec}${years[y].total.toLocaleString()}</span>`;
    det.appendChild(sum);
    Object.keys(years[y].months).sort().forEach(m => {
      const mo = years[y].months[m];
      const row = document.createElement("div");
      row.className = "sb-month";
      const msec = mo.sec != null ? `<span class="sb-sec">${mo.sec.toLocaleString()}/</span>` : "";
      row.innerHTML = `<span>${m} · ${MONTH_NAMES[m] || ""}</span><span>${msec}${mo.n.toLocaleString()}</span>`;
      det.appendChild(row);
    });
    frag.appendChild(det);
  });
  body.textContent = "";
  body.appendChild(frag);
}

function renderSidebars() {
  renderCatSidebar("photo");
  renderCatSidebar("video");
}

async function loadHistogramSidebar() {
  try {
    const res = await fetch("/api/date_histogram");
    const data = await res.json();
    const photo = {}, video = {};
    for (const [ym, v] of Object.entries(data)) {
      if (v.photo) photo[ym] = v.photo;
      if (v.video) video[ym] = v.video;
    }
    if (Object.keys(photo).length) SB.photo.hist = photo;
    if (Object.keys(video).length) SB.video.hist = video;
    renderSidebars();
  } catch (e) { /* no data yet */ }
}

/* ---------------- step 3 expandable breakdown ---------------- */
function ymLabel(ym) {
  if (!/^\d{4}-\d{2}$/.test(ym)) return ym;
  const m = ym.slice(5, 7);
  return `${ym.slice(0, 4)} · ${MONTH_NAMES[m] || m}`;
}

async function loadHistogram() {
  const box = document.getElementById("histogram");
  box.classList.remove("hidden");
  box.innerHTML = "<div class='dim'>Loading…</div>";
  const res = await fetch("/api/date_histogram");
  const data = await res.json();
  const keys = Object.keys(data).sort();
  if (!keys.length) { box.innerHTML = "<div class='dim'>No dates resolved yet.</div>"; return; }
  let max = 0;
  keys.forEach(k => { max = Math.max(max, data[k].photo + data[k].video); });
  box.innerHTML = keys.map(k => {
    const p = data[k].photo, v = data[k].video, tot = p + v;
    const pct = max ? (tot / max) * 100 : 0;
    return `<div class="hist-row">
      <span class="hist-label">${ymLabel(k)}</span>
      <span class="hist-bar-wrap"><span class="hist-bar" style="width:${pct}%"></span></span>
      <span class="hist-count">${tot.toLocaleString()} <span class="dim">(${p}📷 ${v}🎬)</span></span>
    </div>`;
  }).join("");
}

/* ---------------- live per-file-type panels ---------------- */
const extCache = {};

function renderExtGrid(elId, counts) {
  const el = document.getElementById(elId);
  if (!el || !counts) return;
  const key = JSON.stringify(counts);
  if (extCache[elId] === key) return;
  extCache[elId] = key;
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
  el.innerHTML = entries.map(([ext, n]) =>
    `<span class="ext-chip">${ext || "?"} <b>${n.toLocaleString()}</b></span>`).join("");
}

function renderIgnored(counts) {
  showExtPanel("ext-ignored-wrap");
  renderExtGrid("ext-ignored", counts);
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  const el = document.getElementById("ignored-total");
  if (el) el.textContent = total.toLocaleString();
}

function showExtPanel(wrapId) {
  const w = document.getElementById(wrapId);
  if (w) w.classList.remove("hidden");
}

/* Restore the file-type grids and the sidebar hashed/copied columns from the
   database. Called on page load and whenever a job finishes, so these panels
   survive reloads and trips to the review screens — they only change when
   the relevant step is actually re-run. */
async function loadPanels() {
  let p;
  try { p = await (await fetch("/api/panels")).json(); } catch (e) { return; }
  if (window.__jobRunning) return;               // live events own the panels

  const any = (o) => o && Object.keys(o).length > 0;
  if (any(p.ext_index)) {
    showExtPanel("ext-index-wrap");
    renderExtGrid("ext-index", p.ext_index);
  }
  if (any(p.ignored)) renderIgnored(p.ignored);
  if (any(p.hash_quick) || any(p.hash_full)) {
    showExtPanel("ext-hash-wrap");
    if (any(p.hash_quick)) renderExtGrid("ext-hash-quick", p.hash_quick);
    if (any(p.hash_full))  renderExtGrid("ext-hash-full", p.hash_full);
  }
  // Sidebar secondary column: prefer copy progress (later phase) over the
  // near-dup hashed counts; show neither if nothing has happened yet.
  if (any(p.copy_histogram && p.copy_histogram.photo) ||
      any(p.copy_histogram && p.copy_histogram.video)) {
    SB.photo.sec = p.copy_histogram.photo;  SB.photo.secLabel = "copied";
    SB.video.sec = p.copy_histogram.video;  SB.video.secLabel = "copied";
  } else if (any(p.scan_histogram)) {
    SB.photo.sec = p.scan_histogram;        SB.photo.secLabel = "hashed";
  }
  renderCatSidebar("photo");
  renderCatSidebar("video");
}

/* ---------------- per-phase chips, metrics & resume buttons ---------------- */
function fmtBytes(b) {
  if (b == null) return "0 GB";
  if (b >= 1e9) return (b / 1e9).toFixed(1) + " GB";
  if (b >= 1e6) return (b / 1e6).toFixed(1) + " MB";
  return Math.round(b / 1e3) + " KB";
}

function fmtDur(s) {
  if (s == null) return "";
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return (h ? h + "h " : "") + (m ? m + "m " : "") + sec + "s";
}

function phaseMetrics(ph, r) {
  if (!r) return "";
  const parts = [];
  if (ph === "index" && r.scanned != null)
    parts.push(`${r.scanned.toLocaleString()} media files scanned`);
  if (ph === "exact_dedupe") {
    if (r.head_hashed != null) parts.push(`${r.head_hashed.toLocaleString()} quick-scanned`);
    if (r.full_hashed != null) parts.push(`${r.full_hashed.toLocaleString()} full-hashed`);
    if (r.duplicate_bytes != null) parts.push(`${fmtBytes(r.duplicate_bytes)} reclaimable`);
  }
  if (ph === "dates") {
    const s = r.sources;
    if (s) parts.push(`EXIF ${s.exif.toLocaleString()} · JSON ${s.json.toLocaleString()} · filename ${s.filename.toLocaleString()} · filesystem ${s.filesystem.toLocaleString()} · none ${s.none.toLocaleString()}`);
    if (r.years_from) parts.push(`spans ${r.years_from}–${r.years_to}`);
  }
  if (ph === "near_dup") {
    if (r.groups_found != null) parts.push(`${r.groups_found.toLocaleString()} groups`);
    if (r.members != null) parts.push(`${r.members.toLocaleString()} photos involved`);
    if (r.fingerprinted != null) parts.push(`${r.fingerprinted.toLocaleString()} fingerprinted`);
  }
  if (ph === "copy") {
    if (r.copied != null) parts.push(`${r.copied.toLocaleString()} copied (${fmtBytes(r.copied_bytes)})`);
    if (r.parked_large_videos) parts.push(`${r.parked_large_videos.toLocaleString()} parked`);
    if (r.skipped_near_dup) parts.push(`${r.skipped_near_dup.toLocaleString()} skipped`);
    if (r.errors) parts.push(`${r.errors} errors`);
  }
  if (r.elapsed_s != null) {
    parts.push(`⏱ ${fmtDur(r.elapsed_s)}`);
    const n = r.scanned ?? r.processed ?? r.head_hashed ?? r.copied;
    if (n && r.elapsed_s > 0)
      parts.push(`${Math.round(n / r.elapsed_s).toLocaleString()} files/s`);
  }
  return parts.join(" · ");
}

function updatePhases(data) {
  const phases = data.phases || {};
  for (const ph of ["index", "exact_dedupe", "dates", "near_dup", "copy"]) {
    const info = phases[ph] || {};
    const chip = document.getElementById("chip-" + ph);
    if (chip) {
      let cls = "chip-pending", txt = "pending";
      if (data.running && data.phase === ph) { cls = "chip-running"; txt = "running"; }
      else if (data.error && data.phase === ph) { cls = "chip-error"; txt = "error"; }
      else if (info.interrupted) { cls = "chip-stopped"; txt = "stopped"; }
      else if (info.done_at) { cls = "chip-done"; txt = "done"; }
      const full = "chip " + cls;
      if (chip.className !== full) chip.className = full;
      if (chip.textContent !== txt) chip.textContent = txt;
    }
    // Dedicated Resume button: shown when the phase was interrupted (stop,
    // error, or the app being closed mid-run) and nothing is running now.
    const rbtn = document.getElementById("resume-" + ph);
    if (rbtn) rbtn.classList.toggle("hidden", !(info.interrupted && !data.running));

    const m = document.getElementById("m-" + ph);
    if (m && info.last_result) {
      const t = phaseMetrics(ph, info.last_result);
      if (m.textContent !== t) m.textContent = t;
    }
  }
  const rauto = document.getElementById("resume-auto");
  if (rauto) {
    const pending = data.auto_pending || [];
    const show = pending.length > 0 && !data.running;
    rauto.classList.toggle("hidden", !show);
    if (show) rauto.textContent = `⏵ Resume Auto Run (${pending.length} step${pending.length > 1 ? "s" : ""} left)`;
  }
}

/* ---------------- live progress fan-out ---------------- */
let lastSeenPhase = null;

function handleProgress(data) {
  const p = data.progress || {};
  if (data.running && data.phase !== lastSeenPhase) {
    // New phase started: retire any stale secondary column from the last one.
    clearSecondaries();
    lastSeenPhase = data.phase;
    renderSidebars();
  }

  if (p.histogram && p.histogram.photo) {       // dates phase: per-category
    SB.photo.hist = p.histogram.photo;
    SB.video.hist = p.histogram.video;
  }
  if (p.scan_histogram) {                        // near-dup: photos scanned per period
    SB.photo.sec = p.scan_histogram;
    SB.photo.secLabel = "hashed";
  }
  if (p.copy_histogram) {                        // copy: copied per period, both panels
    SB.photo.sec = p.copy_histogram.photo;
    SB.photo.secLabel = "copied";
    SB.video.sec = p.copy_histogram.video;
    SB.video.secLabel = "copied";
  }
  renderSidebars();

  if (p.ignored_by_ext && data.phase === "index") renderIgnored(p.ignored_by_ext);
  if (p.by_ext && data.phase === "index") {
    showExtPanel("ext-index-wrap");
    renderExtGrid("ext-index", p.by_ext);
  }
  if (p.by_ext && data.phase === "exact_dedupe") {
    showExtPanel("ext-hash-wrap");
    renderExtGrid(p.stage === "full-hash" ? "ext-hash-full" : "ext-hash-quick", p.by_ext);
  }
}

/* ---------------- review progress cards (step 5) ---------------- */
function updateReviewCards(rc) {
  if (!rc || !document.getElementById("rc-dates-done")) return;
  const set = (id, v) => {
    const el = document.getElementById(id);
    if (el && el.textContent !== String(v)) el.textContent = v;
  };
  set("rc-dates-done", rc.dates_done);
  set("rc-dates-total", rc.dates_total);
  set("rc-dups-done", rc.dup_groups_done);
  set("rc-dups-total", rc.dup_groups_total);
  const bar = (id, done, total) => {
    const el = document.getElementById(id);
    if (el) el.style.width = total ? (100 * done / total).toFixed(1) + "%" : "0%";
  };
  bar("rc-dates-bar", rc.dates_done, rc.dates_total);
  bar("rc-dups-bar", rc.dup_groups_done, rc.dup_groups_total);
}

async function refreshReviewCards() {
  try {
    const data = await (await fetch("/api/status")).json();
    updateReviewCards(data.review);
  } catch (e) { /* offline blip — next focus will retry */ }
}

// Coming back from a review page: pull fresh counters immediately so the
// cards reflect the work that was just saved there.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshReviewCards();
});
window.addEventListener("pageshow", () => refreshReviewCards());

/* ---------------- status polling ---------------- */
let pollTimer = null;

function pollStatus() {
  if (pollTimer) return;
  pollTimer = setInterval(async () => {
    if (document.hidden) return;                 // don't churn a background tab
    let data;
    try {
      const res = await fetch("/api/status");
      data = await res.json();
    } catch (e) { return; }
    updateBanner(data);
    updateCounts(data.counts);
    updateStats(data.stats);
    window.__jobRunning = data.running;
    updateConsole(data.log);
    updatePhases(data);
    handleProgress(data);
    updateReviewCards(data.review);
    if (typeof renderToolPills === "function") renderToolPills(data.tools);
    if (data.tools && data.tools.active) return;   // keep polling downloads
    if (!data.running) {
      clearInterval(pollTimer);
      pollTimer = null;
      clearSecondaries();
      loadHistogramSidebar();
      loadPanels();                          // repaint persistent panel state
    }
  }, 900);
}

function updateBanner(data) {
  const banner = document.getElementById("job-banner");
  if (!banner) return;
  if (!data.running) {
    banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  const label = document.getElementById("job-banner-text");
  let next = PHASE_LABELS[data.phase] || "Working…";
  if (data.auto) next = `Auto ${data.auto_index}/${data.auto_total} — ` + next;
  if (label.textContent !== next) label.textContent = next;

  const p = data.progress || {};
  const done = p.scanned ?? p.hashed ?? p.processed ?? p.copied ?? 0;
  let cur = p.current ? `${p.stage ? p.stage + " · " : ""}${p.current}` : (p.stage || "");
  if (p.total) cur = `${done.toLocaleString()} / ${p.total.toLocaleString()}${cur ? " — " + cur : ""}`;
  const curEl = document.getElementById("job-current");
  if (curEl.textContent !== cur) curEl.textContent = cur;

  let pct = 0;
  if (p.total) pct = Math.min(100, (done / p.total) * 100);
  document.getElementById("job-progress-bar").style.width = pct + "%";
}

function updateCounts(c) {
  if (!c) return;
  const set = (id, val) => {
    const el = document.getElementById(id);
    if (el) {
      const txt = String(val ?? 0);
      if (el.textContent !== txt) el.textContent = txt;
    }
  };
  set("stat-total", c.total);
  set("stat-unique", c.unique);
  set("stat-duplicate", c.duplicate);
  set("stat-copied", c.copied);
  set("r-unique", c.unique);
  set("r-dup", c.duplicate);
  set("r-parked", c.oversize);
  set("r-reclaim", fmtBytes(c.duplicate_bytes));
  set("r-date-exif", (c.date_exif || 0) + (c.date_json || 0));
  set("r-date-filename", c.date_filename);
  set("r-date-low", (c.date_filesystem || 0) + (c.date_none || 0));
  set("r-groups", c.near_dup_groups);
  set("r-copied", c.copied);
}

function updateStats(s) {
  if (!s) return;
  const panel = document.getElementById("index-stats");
  if (panel && s.total_count) panel.classList.remove("hidden");
  const set = (id, val) => {
    const el = document.getElementById(id);
    if (el && el.textContent !== String(val)) el.textContent = val;
  };
  if (s.photo) set("s-photos", s.photo.count.toLocaleString());
  if (s.video) set("s-videos", s.video.count.toLocaleString());
  if (s.total_bytes != null) set("s-size", (s.total_bytes / 1e9).toFixed(1) + " GB");
  if (s.errors != null) set("s-errors", s.errors);
}

/* ---------------- projects ----------------
   Custom picker: current project shown as a button; clicking opens a popover
   listing every project (file count, ✓ on the open one, hover-🗑 to delete
   any other), with New / Import in the footer. */
const PROJ = { list: [], current: "" };

async function loadProjects() {
  const data = await (await fetch("/api/projects")).json();
  PROJ.list = data.projects || [];
  const cur = PROJ.list.find(p => p.current);
  PROJ.current = cur ? cur.name : "";
  renderProjectPicker();
}

function renderProjectPicker() {
  const nameEl = document.getElementById("proj-name");
  const metaEl = document.getElementById("proj-meta");
  const list = document.getElementById("proj-menu-list");
  if (!nameEl || !list) return;

  const cur = PROJ.list.find(p => p.current);
  if (cur) {
    nameEl.textContent = cur.name;
    metaEl.textContent = cur.files == null ? "" : `· ${cur.files.toLocaleString()} files`;
  }

  list.textContent = "";
  PROJ.list.forEach(p => {
    const row = document.createElement("div");
    row.className = "proj-row" + (p.current ? " is-current" : "");
    row.setAttribute("role", "button");

    const mark = document.createElement("span");
    mark.className = "pr-mark";
    mark.textContent = p.current ? "✓" : "";

    const name = document.createElement("span");
    name.className = "pr-name";
    name.textContent = p.name;

    const files = document.createElement("span");
    files.className = "pr-files";
    files.textContent = p.files == null ? "" : `${p.files.toLocaleString()} files`;

    row.append(mark, name, files);

    if (!p.current) {
      const del = document.createElement("button");
      del.className = "pr-del";
      del.textContent = "🗑";
      del.title = `Delete "${p.name}" — removes only its tracking database; source photos and copied output are never touched`;
      del.onclick = (e) => { e.stopPropagation(); deleteProject(p.name); };
      row.appendChild(del);
      row.onclick = () => switchProject(p.name);
    }
    list.appendChild(row);
  });
}

function toggleProjMenu(e) {
  e.stopPropagation();
  const picker = document.getElementById("proj-picker");
  const menu = document.getElementById("proj-menu");
  const open = menu.classList.toggle("hidden");
  picker.classList.toggle("open", !open);
}

document.addEventListener("click", (e) => {
  const picker = document.getElementById("proj-picker");
  const menu = document.getElementById("proj-menu");
  if (menu && !menu.classList.contains("hidden") && !picker.contains(e.target)) {
    menu.classList.add("hidden");
    picker.classList.remove("open");
  }
});

async function switchProject(name) {
  if (window.__jobRunning) {
    alert("A job is running — stop it before switching projects.");
    return;
  }
  const res = await postJSON("/api/projects/switch", { name });
  if (res.error) { alert(res.error); return; }
  location.reload();
}

async function createProject() {
  const name = prompt("Name for the new project:");
  if (!name) return;
  const res = await postJSON("/api/projects/create", { name });
  if (res.error) { alert(res.error); return; }
  location.reload();
}

async function renameProject() {
  const current = PROJ.current;
  const name = prompt("New name for this project:", current);
  if (!name || name === current) return;
  const res = await postJSON("/api/projects/rename", { old: current, new: name });
  if (res.error) { alert(res.error); return; }
  location.reload();
}

async function deleteProject(name) {
  if (!name || name === PROJ.current) return;
  if (!confirm(`Permanently delete the project "${name}" and its tracking database?\n\n`
    + "Source photos and anything already copied to an output folder are never "
    + "touched. This cannot be undone.")) return;
  const res = await postJSON("/api/projects/delete", { name });
  if (res.error) { alert(res.error); return; }
  loadProjects();
}

async function importProject() {
  const path = prompt("Full path to the .db snapshot file to restore:");
  if (!path) return;
  const name = prompt("Name for the restored project:", "") || "";
  const res = await postJSON("/api/projects/import", { path, name });
  if (res.error) { alert(res.error); return; }
  if (confirm(`Imported as project "${res.name}". Switch to it now?`)) {
    const sw = await postJSON("/api/projects/switch", { name: res.name });
    if (sw.error) { alert(sw.error); return; }
    location.reload();
  } else {
    loadProjects();
  }
}

async function saveSnapshot() {
  const outDir = document.getElementById("output-dir");
  const suggested = outDir ? outDir.value : "";
  const dir = prompt(
    "Save a database snapshot to which folder? (defaults to the output "
    + "folder set on the Copy step)", suggested);
  if (dir === null) return;
  const res = await postJSON("/api/db/snapshot", { dir });
  if (res.error) { alert(res.error); return; }
  alert("Snapshot saved:\n" + res.path);
}

function downloadLog() {
  window.open("/api/log/download", "_blank");
}

/* ---------------- reset a pipeline step ---------------- */
async function resetStep(step, label) {
  if (window.__jobRunning) { alert("A job is running — stop it before resetting."); return; }
  let prev;
  try {
    prev = await (await fetch("/api/reset/preview?step=" + encodeURIComponent(step))).json();
  } catch (e) { alert("Couldn't load reset preview."); return; }
  if (prev.error) { alert(prev.error); return; }

  const lines = [];
  const downstream = prev.affected_steps.filter(s => s !== step).map(s => prev.labels[s]);
  if (downstream.length) lines.push("This will ALSO reset (in order): " + downstream.join(" → "));
  if (prev.manual_dates_reviewed) lines.push(`• ${prev.manual_dates_reviewed.toLocaleString()} manually-reviewed date(s) — discarded`);
  if (prev.near_dup_groups_reviewed) lines.push(`• ${prev.near_dup_groups_reviewed.toLocaleString()} reviewed near-duplicate group decision(s) — discarded`);
  if (prev.manual_verify_edits) lines.push(`• ${prev.manual_verify_edits.toLocaleString()} manual Verify-tree edit(s) (excludes/promotions) — undone`);
  if (prev.copied_files) lines.push(`• ${prev.copied_files.toLocaleString()} file(s) marked copied — reset to not-copied\n  (files already written to your output folder are NOT deleted — only the tracking flag)`);
  lines.push("\nNothing on disk is ever touched — this only clears the tracking database. Re-running the steps afterward is the only way back.");

  const msg = `Reset "${label}"?\n\n` + lines.join("\n");
  if (!confirm(msg)) return;
  const res = await postJSON("/api/reset", { step, confirm: true });
  if (res.error) { alert(res.error); return; }
  location.reload();
}

/* ---------------- boot ---------------- */
document.addEventListener("DOMContentLoaded", async () => {
  let saved = "blueprint";
  try { saved = localStorage.getItem("pcf-theme") || "blueprint"; } catch (e) {}
  applyTheme(saved);
  loadHistogramSidebar();
  loadProjects();
  try {
    const res = await fetch("/api/status");
    const data = await res.json();
    updateConsole(data.log);
    updateCounts(data.counts);
    updateStats(data.stats);
    updatePhases(data);
    updateBanner(data);
    window.__jobRunning = data.running;
    if (typeof renderToolPills === "function") renderToolPills(data.tools);
    if (data.running) {
      lastSeenPhase = data.phase;
      handleProgress(data);
      pollStatus();
    } else if (data.tools && data.tools.active) {
      showConsoleAndPoll();                  // watch the tool download live
      loadPanels();
    } else {
      loadPanels();
    }
  } catch (e) {}
});
