"use strict";

// gsr-clip trimmer: a whole-session overview (filmstrip, hover preview) above
// a zoomable filmstrip track with In/Out handles, and a side panel with the
// selection, the session's highlights, export and its clips.

const $ = (s) => document.querySelector(s);
const video = $("#video");
const ov = $("#ov");
const zt = $("#zt");

const MIN_SPAN = 2;          // narrowest zoom window (s)
const DEFAULT_SPAN = 120;    // zoom window when a session opens (s)
const DEFAULT_CLIP = 30;     // length of a selection started with I or O (s)
const REFRESH_MS = 30000;    // session list refresh; also keeps the server alive
const MARK_GAP_PX = 12;      // highlights closer than this on a track share one marker
const SIZE_KEY = "gsr-clip.targetMb";
const VOLUME_KEY = "gsr-clip.volume";
const MUTED_KEY = "gsr-clip.muted";

const S = {
  cfg: { highlight_pre: 10, highlight_post: 2 },
  sessions: [],
  listKey: "",
  cur: null,               // selected session
  dur: 0,
  fps: 60,
  sel: null,               // { in, out } or null
  hl: null,                // index of the highlight the selection came from
  label: null,             // export label when the selection came from a highlight
  view: { start: 0, end: 0 },
  loadToken: 0,            // bumps on every session switch
  previewing: false,
  sizeMb: null,            // clip size: null = original quality, NaN = unusable custom size
  job: null,               // the running export, as /api/export reports it
  clips: [],               // the open session's clips
  clipsKey: null,          // what the clip list shows (null: not loaded yet)
  newClips: new Set(),     // clips exported from this page
};

// ---------------------------------------------------------------- helpers
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

function fmt(t, d = 2) {
  const scale = 10 ** d;
  let u = Math.round(Math.max(0, t || 0) * scale);
  const frac = u % scale;
  u = (u - frac) / scale;
  const h = Math.floor(u / 3600), m = Math.floor((u % 3600) / 60), s = u % 60;
  const ss = String(s).padStart(2, "0") + (d ? "." + String(frac).padStart(d, "0") : "");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}

function parseTime(str) {
  const parts = str.trim().split(":");
  if (parts.length > 3 || parts.some((p) => p === "")) return NaN;
  let t = 0;
  for (let i = 0; i < parts.length; i++) {
    const last = i === parts.length - 1;
    if (!(last ? /^(\d+(\.\d*)?|\.\d+)$/ : /^\d+$/).test(parts[i])) return NaN;
    t = t * 60 + parseFloat(parts[i]);
  }
  return t;
}

function fmtSize(b) {
  const mb = b / (1024 * 1024);
  if (mb >= 1024) return `${(mb / 1024).toFixed(1)} GB`;
  return mb >= 10 ? `${mb.toFixed(0)} MB` : `${mb.toFixed(1)} MB`;
}

function fmtSpan(s) {
  if (s >= 3600) return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
  if (s >= 90) return `${Math.round(s / 60)} min`;
  return `${s >= 10 ? Math.round(s) : s.toFixed(1)} s`;
}

function fmtWhen(epoch) {
  const d = new Date(epoch * 1000);
  const now = new Date();
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const day = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const diff = Math.round((today - day) / 86400000);
  if (diff === 0) return `Today, ${time}`;
  if (diff === 1) return `Yesterday, ${time}`;
  const opts = { month: "short", day: "numeric" };
  if (d.getFullYear() !== now.getFullYear()) opts.year = "numeric";
  return `${d.toLocaleDateString([], opts)}, ${time}`;
}

function esc(str) { const d = document.createElement("div"); d.textContent = str; return d.innerHTML; }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// An element with a class and (escaped) text.
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
}

function setStatus(html, kind) {
  const el = $("#status");
  el.className = "status" + (kind ? " " + kind : "");
  el.innerHTML = html;
}

async function postJson(url, body) {
  try {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    return await res.json();
  } catch (e) {
    return { ok: false, error: "the viewer is not running (reopen it from gsr-clip)" };
  }
}

function thumbUrl(t, w) {
  const c = S.cur;
  return `/api/thumb?file=${encodeURIComponent(c.name)}&t=${t.toFixed(2)}&w=${w}&v=${c.version}`;
}

// --------------------------------------------------------------- geometry
const pctAll = (t) => (S.dur ? (t / S.dur) * 100 : 0);
const span = () => S.view.end - S.view.start;
const pctView = (t) => ((t - S.view.start) / (span() || 1)) * 100;
const timeAtOverview = (x) => { const r = ov.getBoundingClientRect(); return clamp(((x - r.left) / r.width) * S.dur, 0, S.dur); };
const timeAtZoom = (x) => { const r = zt.getBoundingClientRect(); return S.view.start + ((x - r.left) / r.width) * span(); };
const playhead = () => video.currentTime || 0;
const fps = () => S.fps || 60;
const frame = () => 1 / fps();

// Frames. A time belongs to the frame whose 1/fps slot contains it. The
// browser shows the last frame stamped at or before currentTime, and the
// recorder's stamps wander a few ms off the slot edges, so seeks land
// mid-slot, where that frame is always the one shown. In and Out sit on slot
// edges and the clip holds the frames between them: the frame shown at In is
// its first, the one shown at Out (jumping there, or the end of Preview) its
// last. The server cuts clips by the same rule.
const frameOf = (t) => Math.floor(t * fps() + 1e-6);
const frameStart = (t) => frameOf(t) / fps();
const midFrame = (t) => Math.min(S.dur, (frameOf(clamp(t, 0, S.dur)) + 0.5) / fps());
const snapIn = (t) => frameStart(clamp(t, 0, S.dur));
const snapOut = (t) => Math.min(S.dur, Math.ceil(clamp(t, 0, S.dur) * fps() - 1e-6) / fps());
const edgeFrame = (edge) => (edge === "in" ? S.sel.in : (Math.ceil(S.sel.out * fps() - 1e-6) - 1) / fps());
// In, Out and the playhead are shown to 0.01 s, rounded into their own frame
// so a shown time typed back picks the same frame (at up to 100 fps): In and
// the playhead (edge "in") round up from a frame's start, Out rounds down
// from the end of its last frame.
const fmtEdge = (edge, t) =>
  fmt(edge === "out" ? Math.floor(t * 100 + 1e-6) / 100 : Math.ceil(t * 100 - 1e-6) / 100);

// ------------------------------------------------------------- session list
async function loadSessions() {
  let sessions;
  try { sessions = await (await fetch("/api/sessions")).json(); } catch (e) { return; }
  const key = JSON.stringify(sessions.map((s) => [s.name, s.version, s.state, s.highlights.length]));
  S.sessions = sessions;
  loadStorage();
  if (S.cur && !S.job) loadClips();
  if (key === S.listKey) { tickRecording(); return; }
  S.listKey = key;
  renderList();
  if (S.cur && !sessions.some((s) => s.name === S.cur.name)) closeSession("That session is no longer on disk.");
}

function renderList() {
  const list = $("#session-list");
  const collapsed = new Set([...list.querySelectorAll(".game-group.collapsed")].map((g) => g.dataset.game));
  list.innerHTML = "";
  if (!S.sessions.length) {
    list.innerHTML = '<div class="list-note">No recordings yet. Sessions show up here when a game closes.</div>';
    return;
  }
  // Newest first; grouping keeps that order, so the most recently played game is on top.
  const groups = new Map();
  for (const s of S.sessions) {
    if (!groups.has(s.game)) groups.set(s.game, []);
    groups.get(s.game).push(s);
  }
  for (const [game, items] of groups) {
    const group = document.createElement("div");
    group.className = "game-group" + (collapsed.has(game) ? " collapsed" : "");
    group.dataset.game = game;
    const stars = items.reduce((n, x) => n + x.highlights.length, 0);
    const header = document.createElement("div");
    header.className = "group-header";
    header.innerHTML = `<span class="group-name">${esc(game)}</span>
      <span class="group-meta">${items.length} · ${stars} ★</span>`;
    header.addEventListener("click", () => group.classList.toggle("collapsed"));
    group.appendChild(header);
    for (const s of items) group.appendChild(sessionCard(s));
    list.appendChild(group);
  }
  tickRecording();
}

function sessionCard(s) {
  const card = el("div", "session" + (s.state !== "ready" ? " " + s.state : "") + (S.cur && S.cur.name === s.name ? " active" : ""));
  card.dataset.name = s.name;
  const thumb = el("div", "thumb");
  card.append(thumb);
  if (s.state === "recording") {
    card.title = "Still recording - it can be trimmed once the game closes.";
    const since = el("span", "len dur");
    since.dataset.since = s.start;
    thumb.append(el("span", "rec-dot"), since);
    const sub = el("div", "sub");
    sub.append(el("span", null, fmtWhen(s.start)), el("span", null, fmtSize(s.size)));
    card.append(el("div", "row1", "Recording now"), sub);
    return card;
  }
  if (s.state === "broken") {
    thumb.append(el("span", "bad", "!"));
  } else {
    const img = el("img");
    img.alt = "";
    img.loading = "lazy";
    img.src = `/api/thumb?file=${encodeURIComponent(s.name)}&t=${(s.duration * 0.3).toFixed(2)}&w=128&v=${s.version}`;
    thumb.append(img, el("span", "len", fmt(s.duration, 0)));
  }
  const sub = el("div", "sub");
  sub.append(el("span", null, fmtSize(s.size)),
    el("span", "badge", s.state === "broken" ? "unreadable" : s.highlights.length ? `${s.highlights.length} ★` : ""));
  card.append(el("div", "row1", fmtWhen(s.start)), sub);
  card.title = `${s.game}, ${fmtWhen(s.start)}`;
  card.addEventListener("click", () => openSession(s));
  return card;
}

function tickRecording() {
  for (const el of document.querySelectorAll(".dur[data-since]")) {
    el.textContent = fmt(Date.now() / 1000 - Number(el.dataset.since), 0);
  }
}

// ------------------------------------------------------------- open / close
function openSession(s) {
  if (S.cur && S.cur.name === s.name) return;
  stopPreview();
  S.cur = s;
  S.loadToken++;
  S.dur = s.duration || 0;
  S.fps = s.fps || 60;
  S.sel = null;
  S.hl = null;
  S.label = null;
  S.clips = [];
  S.clipsKey = null;
  document.querySelectorAll(".session").forEach((n) => n.classList.toggle("active", n.dataset.name === s.name));
  $("#empty").classList.add("hidden");
  $("#player-wrap").classList.remove("hidden");
  $("#session-title").textContent = s.game;
  const hl = s.highlights.length ? `${s.highlights.length} highlight${s.highlights.length > 1 ? "s" : ""}` : "no highlights";
  const when = new Date(s.start * 1000);
  $("#session-meta").textContent = [
    when.toLocaleDateString([], { year: "numeric", month: "short", day: "numeric" }),
    when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }),
    s.duration ? fmt(s.duration, 0) : null, fmtSize(s.size), hl,
  ].filter(Boolean).join(" · ");
  setStatus("");

  const broken = s.state !== "ready";
  for (const id of ["#timeline", "#bar", ".panel"]) $(id).classList.toggle("hidden", broken);
  $("#video-msg").classList.toggle("hidden", !broken);
  if (broken) {
    video.removeAttribute("src");
    video.load();
    $("#video-msg").textContent = "This recording can't be read; it may have been cut off mid-write. You can still delete it.";
    return;
  }
  video.src = `/video/${encodeURIComponent(s.name)}`;
  $("#dur").textContent = ` / ${fmt(S.dur, 0)}`;
  renderHighlights();
  $("#clip-list").replaceChildren();
  loadClips();
  buildFilmstrip();
  setView(0, DEFAULT_SPAN);
}

function closeSession(message) {
  stopPreview();
  S.cur = null;
  S.loadToken++;
  video.removeAttribute("src");
  video.load();
  $("#player-wrap").classList.add("hidden");
  $("#empty").classList.remove("hidden");
  $("#empty").textContent = message || "Pick a session on the left.";
  document.querySelectorAll(".session.active").forEach((n) => n.classList.remove("active"));
}

video.addEventListener("loadedmetadata", () => {
  if (Number.isFinite(video.duration) && video.duration > 0 && Math.abs(video.duration - S.dur) > 0.5) {
    S.dur = video.duration;
    layout();
  }
});
video.addEventListener("error", () => {
  if (!S.cur || !video.getAttribute("src")) return;
  $("#video-msg").textContent = "The browser couldn't play this recording.";
  $("#video-msg").classList.remove("hidden");
});

// ---------------------------------------------------------------- overview
function buildFilmstrip() {
  const strip = $("#ov-strip");
  strip.innerHTML = "";
  if (!S.cur || !S.dur) return;
  const r = ov.getBoundingClientRect();
  const n = clamp(Math.round(r.width / (r.height * 16 / 9)), 4, 40);
  for (let i = 0; i < n; i++) {
    const img = document.createElement("img");
    img.alt = "";
    img.src = thumbUrl(((i + 0.5) / n) * S.dur, 160);
    strip.appendChild(img);
  }
  strip.dataset.tiles = n;
}

// Highlight markers on a track showing [t0, t1]. Highlights too close to tell
// apart there share one numbered marker, which zooms in on them when clicked.
function renderMarks(wrap, t0, t1) {
  const hs = S.cur.highlights;
  const pxPerSec = wrap.parentElement.clientWidth / (t1 - t0 || 1);
  const groups = [];
  for (const i of hs.map((_, i) => i).sort((a, b) => hs[a].time - hs[b].time)) {
    const g = groups[groups.length - 1];
    if (g && (hs[i].time - hs[g[g.length - 1]].time) * pxPerSec < MARK_GAP_PX) g.push(i);
    else groups.push([i]);
  }
  const key = S.loadToken + ":" + groups.map((g) => g.join(",")).join("|");
  if (wrap.dataset.key !== key) {
    wrap.dataset.key = key;
    wrap.replaceChildren(...groups.map((g) => {
      const first = hs[g[0]].time, last = hs[g[g.length - 1]].time;
      const m = el("div", g.length > 1 ? "hmark multi" : "hmark", g.length > 1 ? String(g.length) : null);
      m.dataset.t = (first + last) / 2;
      m.dataset.ids = g.join(",");
      m.title = g.length > 1
        ? `${g.length} highlights, ${fmt(first, 1)} to ${fmt(last, 1)} - click to zoom in on them`
        : `${hs[g[0]].label} at ${fmt(first, 1)} - click to select it`;
      m.addEventListener("pointerdown", (e) => e.stopPropagation());
      m.addEventListener("click", (e) => {
        e.stopPropagation();
        if (g.length === 1) { selectHighlight(g[0]); return; }
        const pad = Math.max(4, (last - first) * 0.4);
        setView(first - pad, last + pad);
      });
      return m;
    }));
  }
  const viewTime = wrap.id === "zt-marks";
  for (const m of wrap.children) {
    place(m, +m.dataset.t, viewTime);
    m.classList.toggle("on", S.hl != null && m.dataset.ids.split(",").includes(String(S.hl)));
  }
}

let hoverWanted = null, hoverLoading = false;
function showHover(x) {
  const t = timeAtOverview(x);
  const r = ov.getBoundingClientRect();
  const px = clamp(x - r.left, 0, r.width);
  const tipHalf = 100;
  $("#ov-hover").style.left = px + "px";
  $("#ov-hover").classList.remove("hidden");
  const tip = $("#ov-tip");
  tip.style.left = clamp(px, tipHalf - r.left + 8, window.innerWidth - r.left - tipHalf - 8) + "px";
  tip.classList.remove("hidden");
  $("#ov-tip-time").textContent = fmt(t, 0);
  const q = Math.max(0.5, S.dur / 1500);
  hoverWanted = clamp(Math.round(t / q) * q, 0, Math.max(0, S.dur - 0.05));
  if (!hoverLoading) loadHover();
}

function loadHover() {
  if (hoverWanted == null || !S.cur) { hoverLoading = false; return; }
  const url = thumbUrl(hoverWanted, 240);
  hoverWanted = null;
  hoverLoading = true;
  const img = new Image();
  img.onload = img.onerror = () => {
    if (img.naturalWidth) $("#ov-tip-img").src = url;
    loadHover();
  };
  img.src = url;
}

function hideHover() {
  $("#ov-hover").classList.add("hidden");
  $("#ov-tip").classList.add("hidden");
}

let ovDragging = false;
ov.addEventListener("pointerdown", (e) => {
  if (e.button !== 0 || !S.dur) return;
  ovDragging = true;
  ov.setPointerCapture(e.pointerId);
  stopPreview();
  jumpTo(timeAtOverview(e.clientX));
});
ov.addEventListener("pointermove", (e) => {
  if (!S.dur) return;
  showHover(e.clientX);
  if (ovDragging) jumpTo(timeAtOverview(e.clientX));
});
ov.addEventListener("pointerup", () => { ovDragging = false; });
ov.addEventListener("pointercancel", () => { ovDragging = false; });
ov.addEventListener("pointerleave", () => { if (!ovDragging) hideHover(); });

function jumpTo(t) {
  // Keep the zoom level; move the window so the new time is in the middle.
  const sp = span();
  setView(t - sp / 2, t + sp / 2);
  scrubTo(t);
}

// A 2D context drawing ``canvas`` at the screen's pixel density, cleared.
function prepCanvas(canvas) {
  const r = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.round(r.width * dpr));
  canvas.height = Math.max(1, Math.round(r.height * dpr));
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, r.width, r.height);
  return [ctx, r.width, r.height];
}

// --------------------------------------------------------- zoom filmstrip
// Frames for the zoomed window. Tiles sit on a fixed time grid, so panning
// keeps the frames already loaded and fetches only those scrolling in. The
// grid step grows from one frame by factors of √2, which keeps every tile
// close to a 16:9 frame at any zoom. Frames load a few at a time, nearest the
// middle first, and a tile that leaves the view before its turn is never
// fetched, so fast zooming doesn't queue up work for frames nobody sees.
const STRIP_PARALLEL = 4;
const strip = { key: "", tiles: new Map(), loading: 0 };

function drawStrip() {
  const box = $("#zt-strip");
  const w = box.clientWidth, h = box.clientHeight;
  if (!S.cur || !S.dur || !w || !h) return;
  const { start, end } = S.view;
  const pps = w / (end - start);
  let step = frame();
  while (step * pps < (h * 16) / 9) step *= Math.SQRT2;
  const key = `${S.cur.name}/${S.cur.version}/${step}`;
  if (key !== strip.key) {
    strip.key = key;
    strip.tiles.clear();
    box.replaceChildren();
  }
  const k0 = Math.floor(start / step), k1 = Math.ceil(end / step);
  for (const [k, img] of strip.tiles) {
    if (k < k0 || k >= k1) { img.remove(); strip.tiles.delete(k); }
  }
  for (let k = k0; k < k1; k++) {
    let img = strip.tiles.get(k);
    if (!img) {
      img = el("img");
      img.alt = "";
      img.draggable = false;
      img.dataset.t = clamp((k + 0.5) * step, 0, Math.max(0, S.dur - 0.05));
      strip.tiles.set(k, img);
      box.append(img);
    }
    img.style.left = `${(k * step - start) * pps}px`;
    img.style.width = `${step * pps}px`;
  }
  loadStrip();
}

function loadStrip() {
  if (!S.cur) return;
  const mid = (S.view.start + S.view.end) / 2;
  // Wide enough for the widest tile (√2 × a 16:9 frame) on this screen,
  // rounded so every zoom level asks the server for the same few sizes.
  const tall = $("#zt-strip").clientHeight * (window.devicePixelRatio || 1);
  const width = Math.min(640, 160 * Math.ceil((tall * 16 / 9) * Math.SQRT2 / 160));
  while (strip.loading < STRIP_PARALLEL) {
    let next = null;
    for (const img of strip.tiles.values()) {
      if (!img.getAttribute("src") && (!next || Math.abs(img.dataset.t - mid) < Math.abs(next.dataset.t - mid))) next = img;
    }
    if (!next) return;
    strip.loading++;
    next.onload = next.onerror = () => { strip.loading--; loadStrip(); };
    next.src = thumbUrl(+next.dataset.t, width);
  }
}

// ------------------------------------------------------------- zoom track
function setView(start, end) {
  const sp = clamp(end - start, Math.min(MIN_SPAN, S.dur), S.dur);
  const s = clamp(start, 0, Math.max(0, S.dur - sp));
  S.view = { start: s, end: s + sp };
  drawZoom();
  render();
}

function zoomAt(t, factor) {
  const sp = clamp(span() * factor, Math.min(MIN_SPAN, S.dur), S.dur);
  const ratio = span() ? (t - S.view.start) / span() : 0.5;
  setView(t - ratio * sp, t - ratio * sp + sp);
}

function zoomAroundFocus(factor) {
  const t = playhead();
  zoomAt(t >= S.view.start && t <= S.view.end ? t : (S.view.start + S.view.end) / 2, factor);
}

function fitSelection() {
  if (!S.sel) { setView(0, S.dur); return; }
  const len = S.sel.out - S.sel.in;
  const pad = Math.max(1, len * 0.15);
  setView(S.sel.in - pad, S.sel.out + pad);
}

const STEPS = [0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200];
const pickStep = (pps, minPx) => STEPS.find((s) => s * pps >= minPx) || STEPS[STEPS.length - 1];

function drawZoom() {
  if (!S.dur) return;
  const { start, end } = S.view;
  // Ruler
  const [rc, rw, rh] = prepCanvas($("#ruler"));
  const pps = rw / (end - start);
  const minor = pickStep(pps, 8);
  const major = pickStep(pps, 84);
  const decimals = major < 1 ? 1 : 0;
  rc.font = '10.5px "Inter", system-ui, sans-serif';
  rc.textBaseline = "top";
  const first = Math.ceil(start / minor - 1e-9);
  for (let i = first; i * minor <= end + 1e-9; i++) {
    const t = i * minor;
    const x = Math.round((t - start) * pps) + 0.5;
    const isMajor = Math.abs(t / major - Math.round(t / major)) < 1e-6;
    rc.fillStyle = isMajor ? "#8b93a1" : "#2a3038";
    rc.fillRect(x, rh - (isMajor ? 8 : 5), 1, isMajor ? 8 : 5);
    if (isMajor) {
      const label = fmt(t, decimals);
      const tw = rc.measureText(label).width;
      rc.fillStyle = "#8b93a1";
      rc.fillText(label, clamp(x - tw / 2, 0, rw - tw), 0);
    }
  }
  drawStrip();
  $("#zoom-span").textContent = end - start >= S.dur - 0.01 ? "All" : fmtSpan(end - start);
}

zt.addEventListener("wheel", (e) => {
  if (!S.dur) return;
  e.preventDefault();
  if (Math.abs(e.deltaX) > Math.abs(e.deltaY) || e.shiftKey) {
    const d = (e.shiftKey ? e.deltaY : e.deltaX) || e.deltaX;
    const sps = span() / zt.clientWidth;
    setView(S.view.start + d * sps, S.view.end + d * sps);
  } else {
    const px = e.deltaY * (e.deltaMode === 1 ? 33 : e.deltaMode === 2 ? zt.clientWidth : 1);
    // ~1.4x per 100 px wheel notch.
    zoomAt(timeAtZoom(e.clientX), Math.exp(clamp(px, -400, 400) * 0.0034));
  }
}, { passive: false });

zt.addEventListener("pointerdown", (e) => {
  if (e.button !== 0 || !S.dur) return;
  if (e.target.classList.contains("handle")) { dragHandle(e); return; }
  zt.setPointerCapture(e.pointerId);
  const x0 = e.clientX, v0 = { ...S.view }, sps = span() / zt.clientWidth;
  let moved = false;
  const move = (ev) => {
    if (!moved && Math.abs(ev.clientX - x0) > 3) { moved = true; zt.classList.add("panning"); }
    if (moved) setView(v0.start - (ev.clientX - x0) * sps, v0.end - (ev.clientX - x0) * sps);
  };
  const up = (ev) => {
    zt.removeEventListener("pointermove", move);
    zt.removeEventListener("pointerup", up);
    zt.removeEventListener("pointercancel", up);
    zt.classList.remove("panning");
    if (!moved && ev.type === "pointerup") { stopPreview(); seek(clamp(timeAtZoom(ev.clientX), 0, S.dur)); }
  };
  zt.addEventListener("pointermove", move);
  zt.addEventListener("pointerup", up);
  zt.addEventListener("pointercancel", up);
});

zt.addEventListener("pointermove", (e) => {
  if (!S.dur || e.buttons) { $("#zt-hover").classList.add("hidden"); return; }
  const r = zt.getBoundingClientRect();
  $("#zt-hover").style.left = (e.clientX - r.left) + "px";
  $("#zt-hover-time").textContent = fmt(clamp(timeAtZoom(e.clientX), 0, S.dur), span() < 20 ? 2 : 1);
  $("#zt-hover").classList.remove("hidden");
});
zt.addEventListener("pointerleave", () => $("#zt-hover").classList.add("hidden"));

function dragHandle(e) {
  e.preventDefault();
  e.stopPropagation();
  const handle = e.target;
  const edge = handle.dataset.edge;
  handle.setPointerCapture(e.pointerId);
  handle.classList.add("dragging");
  video.pause();
  stopPreview();
  let lastX = e.clientX, raf = 0;

  const apply = () => {
    const r = zt.getBoundingClientRect();
    // Past either end of the track: scroll the view, faster the further out.
    const over = lastX < r.left ? lastX - r.left : lastX > r.right ? lastX - r.right : 0;
    if (over) {
      const sps = span() / r.width;
      setView(S.view.start + over * sps * 0.25, S.view.end + over * sps * 0.25);
    }
    const t = clamp(timeAtZoom(clamp(lastX, r.left, r.right)), 0, S.dur);
    setEdge(edge, t, true);
    scrubTo(edgeFrame(edge));
    raf = over ? requestAnimationFrame(apply) : 0;
  };
  const move = (ev) => { lastX = ev.clientX; if (!raf) apply(); };
  const up = () => {
    cancelAnimationFrame(raf);
    handle.classList.remove("dragging");
    handle.removeEventListener("pointermove", move);
    handle.removeEventListener("pointerup", up);
    handle.removeEventListener("pointercancel", up);
    seek(edgeFrame(edge));
  };
  handle.addEventListener("pointermove", move);
  handle.addEventListener("pointerup", up);
  handle.addEventListener("pointercancel", up);
}

$("#zoom-in").addEventListener("click", () => zoomAroundFocus(0.5));
$("#zoom-out").addEventListener("click", () => zoomAroundFocus(2));
$("#zoom-fit").addEventListener("click", fitSelection);

// --------------------------------------------------------------- selection
// Dragging keeps In before Out; typing or pressing I/O past the other edge
// starts a fresh DEFAULT_CLIP-long selection from that point instead.
// Returns false (selection unchanged) when no clip fits, e.g. Out at 0:00.
function setEdge(edge, t, dragging = false) {
  t = edge === "in" ? snapIn(t) : snapOut(t);
  const f = frame();
  let sel;
  if (!S.sel) {
    sel = edge === "in" ? { in: t, out: Math.min(S.dur, t + DEFAULT_CLIP) } : { in: Math.max(0, t - DEFAULT_CLIP), out: t };
  } else if (edge === "in") {
    if (dragging) sel = { ...S.sel, in: Math.min(t, S.sel.out - f) };
    else if (t >= S.sel.out) sel = { in: t, out: Math.min(S.dur, t + DEFAULT_CLIP) };
    else sel = { ...S.sel, in: t };
  } else {
    if (dragging) sel = { ...S.sel, out: Math.max(t, S.sel.in + f) };
    else if (t <= S.sel.in) sel = { in: Math.max(0, t - DEFAULT_CLIP), out: t };
    else sel = { ...S.sel, out: t };
  }
  sel = { in: snapIn(sel.in), out: snapOut(sel.out) };
  if (sel.out - sel.in < f / 2) {
    setStatus(edge === "in" ? "In has to be before the end of the recording." : "Out has to be after the start of the recording.", "err");
    render();
    return false;
  }
  S.sel = sel;
  S.hl = null;
  S.label = null;
  render();
  return true;
}

function markAtPlayhead(edge) {
  if (!S.dur) return;
  stopPreview();
  if (!setEdge(edge, playhead())) return;
  setStatus("");
  const t = edge === "in" ? S.sel.in : S.sel.out;
  if (t < S.view.start || t > S.view.end) jumpTo(t);
}

function selectHighlight(i) {
  const h = S.cur.highlights[i];
  stopPreview();
  S.sel = { in: snapIn(h.time - S.cfg.highlight_pre), out: snapOut(h.time + S.cfg.highlight_post) };
  S.hl = i;
  S.label = `h${i + 1}`;
  fitSelection();
  seek(S.sel.in);
}

function renderHighlights() {
  const hs = S.cur.highlights;
  $("#hl-count").textContent = hs.length || "";
  const list = $("#hl-list");
  if (!hs.length) {
    list.replaceChildren(el("div", "list-note", "No highlights in this session. Mark moments with the highlight hotkey while you play."));
    return;
  }
  list.replaceChildren(...hs.map((h, i) => {
    const row = el("div", "hl-item");
    row.dataset.i = i;
    row.title = `Select ${S.cfg.highlight_pre} s before to ${S.cfg.highlight_post} s after it`;
    row.append(el("span", "star", "★"), el("span", "lbl", h.label || `Highlight ${i + 1}`), el("span", "t", fmt(h.time, 1)));
    return row;
  }));
}
$("#hl-list").addEventListener("click", (e) => {
  const row = e.target.closest(".hl-item");
  if (row && S.dur) selectHighlight(+row.dataset.i);
});

for (const [id, edge] of [["#in-time", "in"], ["#out-time", "out"]]) {
  const input = $(id);
  // Apply a typed time; false (field left as typed, marked red) if unusable.
  const commit = () => {
    if (!S.dur) return true;
    const raw = input.value.trim();
    const shown = S.sel ? fmtEdge(edge, edge === "in" ? S.sel.in : S.sel.out) : "";
    if (!raw || raw === shown) { input.classList.remove("bad"); return true; }
    const t = parseTime(raw);
    if (!Number.isFinite(t) || t > S.dur + 0.01) {
      input.classList.add("bad");
      setStatus(`Can't use \u201c${esc(raw)}\u201d - type a time like 1:02:03.5 (up to ${fmt(S.dur, 0)})`, "err");
      return false;
    }
    if (!setEdge(edge, t)) { input.classList.add("bad"); return false; }
    input.classList.remove("bad");
    setStatus("");
    const v = edge === "in" ? S.sel.in : S.sel.out;
    input.value = fmtEdge(edge, v);
    seek(edgeFrame(edge));
    if (S.sel.in < S.view.start || S.sel.out > S.view.end) fitSelection();
    return true;
  };
  const revert = () => { input.classList.remove("bad"); render(); };
  input.addEventListener("keydown", (e) => {
    e.stopPropagation();
    if (e.key === "Enter") {
      e.preventDefault();
      if (commit()) input.blur(); else input.select();
    } else if (e.key === "Escape") {
      e.preventDefault();
      input.value = "";  // makes the blur below a no-op
      input.blur();
      revert();
    }
  });
  input.addEventListener("blur", () => { if (!commit()) revert(); });
}

$("#set-in").addEventListener("click", () => markAtPlayhead("in"));
$("#set-out").addEventListener("click", () => markAtPlayhead("out"));

// ---------------------------------------------------------------- playback
let scrubTarget = null;
function scrubTo(t) {
  // Seek, but never queue more than one: while the video is busy decoding,
  // remember only the latest target so dragging shows frames as fast as it can.
  t = midFrame(t);
  if (video.seeking) { scrubTarget = t; renderPlayhead(t); return; }
  video.currentTime = t;
  renderPlayhead(t);
}
function seek(t) { scrubTarget = null; video.currentTime = midFrame(t); renderPlayhead(video.currentTime); }
video.addEventListener("seeked", () => {
  if (scrubTarget != null) { const t = scrubTarget; scrubTarget = null; video.currentTime = t; }
  renderPlayhead();
});

function step(seconds) {
  if (!S.dur) return;
  stopPreview();
  const t = clamp(playhead() + seconds, 0, S.dur);
  seek(t);
  if (t < S.view.start || t > S.view.end) jumpTo(t);
}

function togglePlay() {
  if (!S.dur) return;
  if (video.paused) {
    if (playhead() >= S.dur - 0.05) seek(0);
    video.play();
  } else { video.pause(); stopPreview(); }
}

function startPreview() {
  if (!S.sel) return;
  if (S.previewing) { video.pause(); stopPreview(); return; }
  S.previewing = true;
  $("#preview").textContent = "■ Stop preview";
  seek(S.sel.in);
  if (S.sel.in < S.view.start || S.sel.out > S.view.end) fitSelection();
  video.play();
}
function stopPreview() {
  if (!S.previewing) return;
  S.previewing = false;
  $("#preview").innerHTML = "&#9654; Preview selection";
}

// Stop a preview at Out. Returns true when it did.
function previewEnded() {
  if (!S.previewing || !S.sel || playhead() < S.sel.out) return false;
  video.pause();
  stopPreview();
  seek(edgeFrame("out"));
  return true;
}

let rafPlaying = 0;
function playLoop() {
  if (video.paused) { rafPlaying = 0; return; }
  const t = playhead();
  if (previewEnded()) {
    // stopped at Out
  } else if (t > S.view.end - span() * 0.02 && S.view.end < S.dur) {
    // Follow the playhead: page the zoom window forward.
    const sp = span();
    setView(t - sp * 0.1, t + sp * 0.9);
  }
  renderPlayhead();
  rafPlaying = requestAnimationFrame(playLoop);
}
video.addEventListener("play", () => { $("#play").innerHTML = "&#10074;&#10074;"; if (!rafPlaying) rafPlaying = requestAnimationFrame(playLoop); });
video.addEventListener("pause", () => { $("#play").innerHTML = "&#9654;"; renderPlayhead(); });
// timeupdate keeps running (slowly) in background tabs, where frames don't.
video.addEventListener("timeupdate", () => { if (!previewEnded() && video.paused) renderPlayhead(); });

$("#play").addEventListener("click", togglePlay);
video.addEventListener("click", togglePlay);
$("#frame-back").addEventListener("click", () => { video.pause(); step(-frame()); });
$("#frame-fwd").addEventListener("click", () => { video.pause(); step(frame()); });
$("#go-in").addEventListener("click", () => { if (S.sel) { stopPreview(); seek(edgeFrame("in")); if (S.sel.in < S.view.start || S.sel.in > S.view.end) jumpTo(S.sel.in); } });
$("#go-out").addEventListener("click", () => { if (S.sel) { stopPreview(); seek(edgeFrame("out")); if (S.sel.out < S.view.start || S.sel.out > S.view.end) jumpTo(S.sel.out); } });
$("#preview").addEventListener("click", startPreview);

// ------------------------------------------------------------------ render
function place(el, t, viewTime) {
  const p = viewTime ? pctView(t) : pctAll(t);
  el.style.left = p + "%";
  if (viewTime) el.classList.toggle("hidden", p < -0.1 || p > 100.1);
}

function renderPlayhead(t = playhead()) {
  if (!S.dur) return;
  t = frameStart(t);
  place($("#ov-ph"), t, false);
  const p = pctView(t);
  $("#zt-ph").style.left = p + "%";
  $("#zt-ph").classList.toggle("hidden", p < 0 || p > 100);
  $("#now").textContent = fmtEdge("in", t);
}

function render() {
  if (!S.cur || !S.dur) return;
  const sel = S.sel;
  // overview
  const vw = $("#ov-view");
  vw.style.left = pctAll((S.view.start + S.view.end) / 2) + "%";
  vw.style.width = pctAll(span()) + "%";
  vw.classList.toggle("hidden", span() >= S.dur - 0.01);
  $("#ov-sel").classList.toggle("hidden", !sel);
  if (sel) { $("#ov-sel").style.left = pctAll(sel.in) + "%"; $("#ov-sel").style.width = (pctAll(sel.out) - pctAll(sel.in)) + "%"; }
  renderMarks($("#ov-marks"), 0, S.dur);
  // zoom track
  renderMarks($("#zt-marks"), S.view.start, S.view.end);
  for (const id of ["#zt-sel", "#handle-in", "#handle-out", "#zt-dim-l", "#zt-dim-r"]) $(id).classList.toggle("hidden", !sel);
  if (sel) {
    const a = clamp(pctView(sel.in), 0, 100), b = clamp(pctView(sel.out), 0, 100);
    $("#zt-dim-l").style.left = "0"; $("#zt-dim-l").style.width = Math.max(0, a) + "%";
    $("#zt-dim-r").style.left = Math.min(100, b) + "%"; $("#zt-dim-r").style.right = "0";
    $("#zt-sel").style.left = a + "%"; $("#zt-sel").style.width = (b - a) + "%";
    place($("#handle-in"), sel.in, true);
    place($("#handle-out"), sel.out, true);
    $("#zt-sel").style.borderLeftWidth = pctView(sel.in) < 0 ? "0" : "";
    $("#zt-sel").style.borderRightWidth = pctView(sel.out) > 100 ? "0" : "";
  }
  // fields
  for (const [edge, v] of [["in", sel?.in], ["out", sel?.out]]) {
    const input = $(`#${edge}-time`);
    if (document.activeElement !== input) { input.value = v == null ? "" : fmtEdge(edge, v); input.classList.remove("bad"); }
  }
  $("#sel-dur").textContent = sel ? `${(sel.out - sel.in).toFixed(sel.out - sel.in < 10 ? 2 : 1)} s` : "";
  $("#zoom-hint").textContent = sel
    ? "Scroll to zoom · drag to pan · drag the blue handles to trim"
    : "Press I and O (or the In / Out buttons) at the playhead to mark a clip · scroll to zoom";
  $("#ov-dur").textContent = fmt(S.dur, 0);
  for (const id of ["#preview", "#go-in", "#go-out"]) $(id).disabled = !sel;
  $("#zoom-fit").textContent = sel ? "Fit selection" : "Whole session";
  for (const row of $("#hl-list").children) row.classList.toggle("on", S.hl != null && row.dataset.i === String(S.hl));
  renderExport();
  renderPlayhead();
}

// ------------------------------------------------------------------ export
// The clip size: null for a lossless copy, else the MB to re-encode it to fit.
// A preset button or a usable custom size is remembered; an unusable one is
// not, and blocks export until it is fixed.
function sizeOk(n) { return Number.isFinite(n) && n > 0 && n < 1e6; }

function setSize(mb) {
  S.sizeMb = mb;
  if (mb === null) localStorage.removeItem(SIZE_KEY);
  else if (sizeOk(mb)) localStorage.setItem(SIZE_KEY, String(mb));
  render();
}

{
  const saved = Number(localStorage.getItem(SIZE_KEY));
  S.sizeMb = localStorage.getItem(SIZE_KEY) && sizeOk(saved) ? saved : null;
  if (S.sizeMb === null) localStorage.removeItem(SIZE_KEY);
}

$("#size-seg").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  $("#target-mb").value = "";
  setSize(b.dataset.mb === "" ? null : Number(b.dataset.mb));
});
$("#target-mb").addEventListener("input", () => {
  const raw = $("#target-mb").value.trim();
  setSize(raw === "" ? null : sizeOk(Number(raw)) ? Number(raw) : NaN);
});
$("#target-mb").addEventListener("keydown", (e) => {
  e.stopPropagation();
  if (e.key === "Enter" || e.key === "Escape") $("#target-mb").blur();
});
$("#target-mb").addEventListener("blur", () => render());

function renderExport() {
  const mb = S.sizeMb;
  let preset = false;
  for (const b of $("#size-seg").querySelectorAll("button")) {
    const on = b.dataset.mb === "" ? mb === null : Number(b.dataset.mb) === mb;
    b.classList.toggle("on", on);
    preset ||= on;
  }
  const custom = $("#target-mb");
  custom.classList.toggle("on", !preset && sizeOk(mb));
  custom.classList.toggle("bad", Number.isNaN(mb));
  if (document.activeElement !== custom) custom.value = preset ? "" : sizeOk(mb) ? String(mb) : custom.value;

  const len = S.sel ? S.sel.out - S.sel.in : 0;
  let est = "";
  if (Number.isNaN(mb)) est = "not a size";
  else if (!S.sel) est = "";
  else if (mb === null) est = `≈ ${fmtSize((S.cur.size / S.dur) * len)} · original`;
  else {
    // Mirrors trim.resized_height: below 2.5 Mbps of video it drops to 720p.
    const kbps = (mb * 8 * 1024 * 1024 * 0.96) / len / 1000 - 128;
    est = `≤ ${mb} MB · ${kbps < 2500 ? "720p" : "1080p"}`;
  }
  $("#est").textContent = est;
  $("#est").style.color = Number.isNaN(mb) ? "var(--err)" : "";

  const running = !!S.job;
  $("#export").classList.toggle("hidden", running);
  $("#export").disabled = !S.sel || Number.isNaN(mb);
  $("#export-run").classList.toggle("hidden", !running);
  if (running) {
    const pct = Math.floor((S.job.progress || 0) * 100);
    $("#export-bar").style.width = pct + "%";
    $("#export-text").textContent = `${S.job.lossless ? "Copying" : "Re-encoding"}… ${pct}%`;
    $("#export-text").title = S.job.name;
  }
}

async function doExport() {
  if (!S.cur || !S.sel || S.job || Number.isNaN(S.sizeMb)) return;
  const body = { file: S.cur.name, start: S.sel.in, end: S.sel.out, label: S.label || undefined };
  if (S.sizeMb !== null) body.target_mb = S.sizeMb;
  S.job = { name: "clip", progress: 0, lossless: S.sizeMb === null, state: "running" };
  setStatus("");
  render();
  const res = await postJson("/api/export", body);
  if (!res.ok) {
    S.job = null;
    render();
    setStatus("Export failed: " + esc(res.error || "unknown error"), "err");
    return;
  }
  S.job = { ...res, lossless: S.job.lossless };
  render();
  let st = res;
  while (st.state === "running") {
    await sleep(250);
    try {
      const r = await fetch(`/api/export?id=${encodeURIComponent(res.id)}`);
      st = await r.json();
      if (!r.ok) throw new Error(st.error);
    } catch (e) {
      st = { state: "lost" };
      break;
    }
    S.job = { ...st, lossless: S.job.lossless };
    renderExport();
  }
  S.job = null;
  render();
  if (st.state === "done") {
    S.newClips.add(st.name);
    setStatus(`Saved <b>${esc(st.name)}</b> · ${fmtSize(st.size)} <button id="reveal-clip">Show in folder</button>`, "ok");
    $("#reveal-clip").addEventListener("click", () => reveal("clip", st.name));
  } else if (st.state === "cancelled") {
    setStatus("Export cancelled.");
  } else if (st.state === "failed") {
    setStatus("Export failed: " + esc(st.error || "unknown error"), "err");
  } else {
    setStatus("Lost track of the export; the viewer may have stopped.", "err");
  }
  if (S.cur && S.cur.name === res.session) loadClips();
  loadStorage();
}
$("#export").addEventListener("click", doExport);
$("#export-cancel").addEventListener("click", () => {
  if (S.job && S.job.id) postJson("/api/cancel", { id: S.job.id });
});

// ------------------------------------------------------------------- clips
async function loadClips() {
  const s = S.cur;
  if (!s || s.state !== "ready") return;
  let clips;
  try {
    const res = await fetch(`/api/clips?file=${encodeURIComponent(s.name)}`);
    clips = res.ok ? await res.json() : [];
  } catch (e) { return; }
  if (S.cur !== s) return;
  const key = JSON.stringify(clips.map((c) => [c.name, c.version]));
  if (key === S.clipsKey) return;
  S.clips = clips;
  S.clipsKey = key;
  renderClips();
}

const FOLDER_SVG = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M1.5 3.5h4.5l1.5 1.5h7v8h-13z" /></svg>';

function renderClips() {
  const list = $("#clip-list");
  if (!S.clips.length) {
    list.replaceChildren(el("div", "list-note", "No clips yet. Mark a selection and export it."));
    return;
  }
  list.replaceChildren(...S.clips.map((c) => {
    const row = el("div", "clip-row" + (S.newClips.has(c.name) ? " new" : ""));
    row.draggable = true;
    row.dataset.name = c.name;
    row.dataset.path = c.path;
    row.title = `${c.name}\nDrag it into a folder to copy it there`;
    const img = el("img");
    img.alt = "";
    img.loading = "lazy";
    img.src = `/api/thumb?clip=${encodeURIComponent(c.name)}&t=${Math.min(1, (c.duration || 0) / 2).toFixed(2)}&w=96&v=${c.version}`;
    const txt = el("span", "txt");
    const len = c.duration ? `${c.duration < 60 ? c.duration.toFixed(1) + " s" : fmt(c.duration, 0)} · ` : "";
    txt.append(el("b", null, c.label), el("span", "m", len + fmtSize(c.size)));
    const show = el("button", "icon reveal");
    show.title = "Show in folder";
    show.innerHTML = FOLDER_SVG;
    show.addEventListener("click", () => reveal("clip", c.name));
    row.append(img, txt, show);
    return row;
  }));
}

// Dragging a clip hands over its link, which a file manager can drop as a copy
// of the file, and its path as text. (Browsers on Linux can't hand other apps
// the file itself: they block file:// links from pages and only Windows gets
// download drags.)
$("#clip-list").addEventListener("dragstart", (e) => {
  const row = e.target.closest(".clip-row");
  if (!row) return;
  e.dataTransfer.effectAllowed = "copy";
  e.dataTransfer.setData("text/uri-list", `${location.origin}/clip/${encodeURIComponent(row.dataset.name)}`);
  e.dataTransfer.setData("text/plain", row.dataset.path);
});

// ----------------------------------------------------------------- storage
async function loadStorage() {
  let u;
  try { u = await (await fetch("/api/storage")).json(); } catch (e) { return; }
  const box = $("#storage");
  box.classList.remove("hidden");
  const gb = (b) => `${+(b / 1024 ** 3).toFixed(1)} GB`;
  box.querySelector(".meter").classList.toggle("hidden", !u.cap);
  if (u.cap) {
    $("#storage-used").textContent = `${fmtSize(u.used)} of ${gb(u.cap)}`;
    $("#storage-bar").style.width = Math.min(100, (u.used / u.cap) * 100) + "%";
    $("#storage-note").textContent = `Oldest files are deleted past ${gb(u.cap)}`;
  } else {
    $("#storage-used").textContent = fmtSize(u.used);
    $("#storage-note").textContent = "No size limit set";
  }
  box.classList.toggle("full", !!u.cap && u.used / u.cap >= 0.9);
}

async function reveal(kind, name) {
  const res = await postJson("/api/reveal", { kind, name });
  if (!res.ok) setStatus("Couldn't open the folder: " + esc(res.error || "unknown error"), "err");
}
$("#reveal-session").addEventListener("click", () => S.cur && reveal("session", S.cur.name));

// ------------------------------------------------------------------ delete
function confirmDelete() {
  const s = S.cur;
  if (!s) return;
  video.pause();
  $("#modal-body").innerHTML = `<b>${esc(s.game)}</b>, ${esc(fmtWhen(s.start))}` +
    (s.duration ? ` · ${fmt(s.duration, 0)}` : "") + ` · ${fmtSize(s.size)}<br><br>` +
    "This permanently deletes the recording and its highlights. Clips you already exported are kept.";
  $("#modal").classList.remove("hidden");
  $("#modal-cancel").focus();
}
function closeModal() { $("#modal").classList.add("hidden"); }
$("#delete-session").addEventListener("click", confirmDelete);
$("#modal-cancel").addEventListener("click", closeModal);
$("#modal").addEventListener("click", (e) => { if (e.target === $("#modal")) closeModal(); });
$("#modal-ok").addEventListener("click", async () => {
  const s = S.cur;
  closeModal();
  if (!s) return;
  // Let go of the file before deleting it.
  closeSession(`Deleting ${s.game}…`);
  const res = await postJson("/api/delete", { file: s.name });
  if (res.ok) {
    $("#empty").textContent = `Deleted ${s.game} (${fmtWhen(s.start)}) and freed ${fmtSize(s.size)}.`;
  } else {
    $("#empty").textContent = `Couldn't delete it: ${res.error || "unknown error"}`;
  }
  await loadSessions();
});

// ------------------------------------------------------- volume and speed
{
  const saved = localStorage.getItem(VOLUME_KEY);
  video.volume = saved !== null && Number.isFinite(Number(saved)) ? clamp(Number(saved), 0, 1) : 1;
  video.muted = localStorage.getItem(MUTED_KEY) === "1";
}
function renderVolume() {
  const silent = video.muted || video.volume === 0;
  $("#mute").classList.toggle("muted", silent);
  $("#mute").title = silent ? "Unmute (M)" : "Mute (M)";
  $("#volume").value = video.volume;
  $("#volume").style.opacity = video.muted ? ".45" : "";
}
function toggleMute() {
  if (video.muted || video.volume === 0) {
    video.muted = false;
    if (video.volume === 0) video.volume = 0.5;
  } else video.muted = true;
}
video.addEventListener("volumechange", () => {
  localStorage.setItem(VOLUME_KEY, String(video.volume));
  localStorage.setItem(MUTED_KEY, video.muted ? "1" : "0");
  renderVolume();
});
$("#volume").addEventListener("input", () => { video.volume = Number($("#volume").value); video.muted = false; });
$("#mute").addEventListener("click", toggleMute);
renderVolume();

function setRate(rate) {
  // defaultPlaybackRate carries the speed over to the next session's video.
  video.defaultPlaybackRate = video.playbackRate = rate;
  for (const b of $("#speed").children) b.classList.toggle("on", Number(b.dataset.rate) === rate);
}
$("#speed").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setRate(Number(b.dataset.rate)); });
setRate(1);

// --------------------------------------------------------------- shortcuts
function openKeys() { video.pause(); $("#keys").classList.remove("hidden"); $("#keys-close").focus(); }
function closeKeys() { $("#keys").classList.add("hidden"); }
$("#keys-open").addEventListener("click", openKeys);
$("#keys-close").addEventListener("click", closeKeys);
$("#keys").addEventListener("click", (e) => { if (e.target === $("#keys")) closeKeys(); });

// ---------------------------------------------------------------- keyboard
document.addEventListener("keydown", (e) => {
  if (!$("#modal").classList.contains("hidden")) {
    if (e.key === "Escape") closeModal();
    return;
  }
  if (!$("#keys").classList.contains("hidden")) {
    if (e.key === "Escape" || e.key === "?") { e.preventDefault(); closeKeys(); }
    return;
  }
  const tag = e.target.tagName;
  // Typing goes to text fields; the volume slider keeps no keys for itself.
  const typing = (tag === "INPUT" && e.target.type !== "range") || tag === "SELECT" || tag === "TEXTAREA";
  if (!S.cur || !S.dur || typing) return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const k = e.key;
  if (k === " ") { if (tag === "BUTTON") e.target.blur(); togglePlay(); }
  else if (k === "ArrowLeft") step(e.shiftKey ? -10 : -1);
  else if (k === "ArrowRight") step(e.shiftKey ? 10 : 1);
  else if (k === "," || k === "<") { video.pause(); step(-frame()); }
  else if (k === "." || k === ">") { video.pause(); step(frame()); }
  else if (k === "i" || k === "I") markAtPlayhead("in");
  else if (k === "o" || k === "O") markAtPlayhead("out");
  else if (k === "[") $("#go-in").click();
  else if (k === "]") $("#go-out").click();
  else if (k === "p" || k === "P") startPreview();
  else if (k === "e" || k === "E") doExport();
  else if (k === "f" || k === "F") fitSelection();
  else if (k === "=" || k === "+") zoomAroundFocus(0.5);
  else if (k === "-" || k === "_") zoomAroundFocus(2);
  else if (k === "m" || k === "M") toggleMute();
  else if (k === "?") openKeys();
  else return;
  e.preventDefault();
});

// ------------------------------------------------------------------ layout
let layoutQueued = false;
function layout() {
  if (layoutQueued) return;
  layoutQueued = true;
  requestAnimationFrame(() => {
    layoutQueued = false;
    if (!S.cur || !S.dur) return;
    const tiles = clamp(Math.round(ov.clientWidth / (ov.clientHeight * 16 / 9)), 4, 40);
    if (String(tiles) !== $("#ov-strip").dataset.tiles) buildFilmstrip();
    setView(S.view.start, S.view.end);
  });
}
window.addEventListener("resize", layout);

// -------------------------------------------------------------------- boot
(async () => {
  try { S.cfg = await (await fetch("/api/config")).json(); } catch (e) { /* defaults */ }
  await loadSessions();
  setInterval(loadSessions, REFRESH_MS);
  setInterval(tickRecording, 1000);
})();
