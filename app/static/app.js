const $ = (id) => document.getElementById(id);
const $$ = (sel, root = document) => root.querySelectorAll(sel);
const nodeOf = (target) => (typeof target === "string" ? $(target) : target);
const setHidden = (target, hide) => (Array.isArray(target) ? target : [target])
  .forEach((item) => nodeOf(item)?.classList.toggle("hidden", Boolean(hide)));
const setActiveBtn = (sel, key, val, root = document) =>
  $$(sel, root).forEach((btn) => btn.classList.toggle("active", btn.dataset[key] === val));
const setTextOrHide = (target, text) => {
  const node = nodeOf(target);
  node.textContent = text || "";
  node.classList.toggle("hidden", !text);
};

function h(spec, props, ...children) {
  const [tag, ...classes] = spec.split(".");
  const node = document.createElement(tag);
  if (classes.length) node.className = classes.join(" ");
  if (tag === "button") node.type = "button";
  const isProps = props != null && typeof props === "object" && !Array.isArray(props) && !(props instanceof Node);
  for (const child of (isProps ? children : [props, ...children]).flat(Infinity)) {
    if (child != null && child !== false && child !== "") node.append(child);
  }
  for (const [key, val] of Object.entries(isProps ? props : {})) {
    if (val == null) continue;
    if (key === "class") { if (val) node.classList.add(...String(val).split(/\s+/).filter(Boolean)); }
    else if (key === "dataset" || key === "style") Object.assign(node[key], val);
    else if (key === "html") node.innerHTML = val;
    else if (key.startsWith("on") && typeof val === "function") node.addEventListener(key.slice(2), val);
    else if (key.includes("-") || key === "autocorrect" || !(key in node)) node.setAttribute(key, String(val));
    else node[key] = val;
  }
  return node;
}

const smBtn = (variant, text, onclick, extra = {}) => h(`button.btn.btn-sm.${variant}`, { onclick, ...extra }, text);
const dlLink = (variant, href, text, extra = {}) => h(`a.btn.btn-sm.${variant}`, { href, ...extra }, text);
const makeBadge = (text, variant = "") => h(variant ? `span.badge.${variant}` : "span.badge", text);
const clamp = (val, min, max) => Math.max(min, Math.min(max, val));
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

const DEFAULT_RESOLUTIONS = [2160, 1440, 1080, 720, 480, 360].map((height) => ({
  height, label: height === 2160 ? "2160p (4K)" : height === 1440 ? "1440p (2K)" : `${height}p`,
}));
const STATIC_SELECTS = {
  "container-select": [["best", "Auto (Best)"], ["mp4", "MP4"], ["mkv", "MKV"], ["webm", "WebM"]],
  "transcode-select": [["none", "Original"], ["balanced", "HEVC Balanced (≤1080p)"], ["compact", "HEVC Compact (≤720p)"]],
  "audio-format-select": [["opus", "Opus"], ["mp3", "MP3"], ["m4a", "M4A"]],
  "live-duration-select": [
    ["", "Until stopped"], ["900", "15 minutes"], ["1800", "30 minutes"],
    ["3600", "1 hour"], ["7200", "2 hours"], ["custom", "Custom…"],
  ],
};
const SEG_GROUPS = {
  mode: [["video", "Video", 1], ["audio", "Audio"]],
  liveStart: [["now", "From now", 1], ["dvr", "From start (DVR)"]],
  themeChoice: [["light", "Light"], ["dark", "Dark"]],
  channel: [["stable", "Stable"], ["nightly", "Nightly"]],
};
const TIME_INPUT_ATTRS = { maxLength: 16, autocomplete: "off", autocorrect: "off", autocapitalize: "off", spellcheck: false };
const CLEARABLE_STATUSES = new Set(["downloaded", "cancelled", "failed"]);
const STATUS_RANK = {
  recording: 0, downloading: 0, transcoding: 0, processing: 0, starting: 0,
  queued: 1, ready: 2, cancelled: 3, failed: 3, downloaded: 4,
};
const isProgressStatus = (status) => STATUS_RANK[status] === 0;
const isActiveStatus = (status) => STATUS_RANK[status] <= 1;
const statusRank = (status) => STATUS_RANK[status] ?? 5;
const PLAYLIST_PATH_RE = /\/(playlist|playlists|sets|album|showcase|collection)(\/|$)/;

const ICONS = {
  download: [22, 2.2, '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>'],
  cookie: [18, 2, '<path d="M12 2a10 10 0 1 0 10 10 4 4 0 0 1-5-5 4 4 0 0 1-5-5"/><path d="M8.5 8.5v.01"/><path d="M16 15.5v.01"/><path d="M12 12v.01"/><path d="M11 17v.01"/><path d="M7 14v.01"/>'],
  sun: [18, 2, '<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/>', "icon-sun"],
  moon: [18, 2, '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>', "icon-moon"],
  settings: [18, 2, '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>'],
  audio: [24, 1.8, '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>'],
  video: [24, 1.8, '<polygon points="5 3 19 12 5 21 5 3"/>'],
};
function makeIcon(spec) {
  const [key, override] = spec.split(":");
  const [defSize, sw, body, cls = ""] = ICONS[key];
  const sz = override || defSize;
  return h("template", {
    html: `<svg${cls ? ` class="${cls}"` : ""} viewBox="0 0 24 24" width="${sz}" height="${sz}" fill="none" stroke="currentColor" stroke-width="${sw}" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`,
  }).content.firstChild;
}

const TRANSCODE_OPTIONS = [
  ["Balanced (HEVC + Opus)", "Max 1080p · CRF 24 · 128k Opus (from original)", "balanced"],
  ["Compact (HEVC + Opus)", "Max 720p · CRF 29 · 64k Opus (from original)", "compact"],
];
const COOKIE_GUIDE_ADDONS = [
  ["chrome", "Chrome / Brave / Edge / Vivaldi / Opera", [
    ["Get cookies.txt LOCALLY", "https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc", "by kairi003 &middot; MIT &middot; saves <code>.txt</code> directly"],
    ["Cookie-Editor", "https://chromewebstore.google.com/detail/cookie-editor/hlkenndednhfkekhgcdicdfddnkalmdm", "by Moustachauve &middot; GPLv3 &middot; Export &rarr; Netscape (copies to clipboard; use <em>paste text</em> above)"],
  ]],
  ["firefox", "Firefox / LibreWolf / Zen", [
    ["cookies.txt", "https://addons.mozilla.org/firefox/addon/cookies-txt/", "by Lennon Hill &middot; GPLv3 &middot; supports Containers (Download or Copy)"],
    ["Get cookies.txt LOCALLY", "https://addons.mozilla.org/firefox/addon/get-cookies-txt-locally/", "by kairi003 &middot; MIT &middot; saves <code>.txt</code> directly"],
  ]],
  ["safari", "Safari (macOS / iOS)", [
    ["Cookie-Editor", "https://apps.apple.com/app/id6446215341", "by Moustachauve &middot; GPLv3 &middot; free on App Store &middot; Export &rarr; Netscape (copies to clipboard; use <em>paste text</em> above)"],
    ["yt-dlp CLI", "cli", "direct extraction via <code>--cookies-from-browser safari</code> (macOS Full Disk Access required)"],
  ]],
];

const state = {
  mode: "video", liveStart: "now", liveAutoActivated: false, playlistScope: "single",
  probeData: null, probeAbort: null, probePromise: null, probeDebounce: null, lastProbedUrl: "",
  jobs: new Map(), playlists: new Map(), collapsedPlaylists: new Set(), clipDrafts: new Map(),
  openTranscodeMenuId: null, openClipCardId: null, pendingQueueRender: false, isSubmitting: false, lastQueueSig: "",
  settings: {
    ytdlp_channel: "stable", transcode_recommend_mb: 250, max_live_duration_seconds: 14400,
    ready_ttl_seconds: 1800, cancelled_ttl_seconds: 3600, max_playlist_entries: 250,
  },
  cookies: { shared: [], private: [] },
  eventSource: null, sseFallbackTimer: null, sseReconnectTimer: null, sseReconnectDelayMs: 2000,
};

async function requestJson(url, { method = "GET", body = null, signal, cache } = {}) {
  const isForm = body instanceof FormData;
  const opts = { method, signal, cache };
  if (body !== null) {
    opts.body = isForm ? body : JSON.stringify(body);
    if (!isForm) opts.headers = { "Content-Type": "application/json" };
  }
  const res = await fetch(url, opts);
  return { ok: res.ok, data: await res.json().catch(() => ({})) };
}
const fetchJson = (url) => requestJson(url, { cache: "no-store" }).then(({ ok, data }) => (ok ? data : null)).catch(() => null);
async function apiJson(url, method, body = null, fallback = "Action failed.") {
  const { ok, data } = await requestJson(url, { method, body })
    .catch(() => ({ ok: false, data: { detail: "Network error performing action." } }));
  if (ok) return data;
  showToast(data.detail || fallback);
  return null;
}

const splitHms = (total) => [Math.floor(total / 3600), Math.floor((total % 3600) / 60), total % 60];
const pad2 = (n) => String(n).padStart(2, "0");
const isClipJob = (job) => job.clip_start != null || job.clip_end != null;
const formatClipRange = (start, end) => `${formatDuration(start || 0)}–${end != null ? formatDuration(end) : "end"}`;
const formatDateTime = (ts) => (Number.isFinite(ts) && ts > 0 ? new Date(ts * 1000).toLocaleString() : "—");
const rerenderQueue = () => renderQueue({ force: true });

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const idx = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  return `${(bytes / 1024 ** idx).toFixed(idx ? 1 : 0)} ${units[idx]}`;
}
function formatDuration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  const [hrs, mins, secs] = splitHms(Math.round(seconds));
  return hrs ? `${hrs}:${pad2(mins)}:${pad2(secs)}` : `${mins}:${pad2(secs)}`;
}
function formatClipInputTime(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  const rounded = Math.round(seconds);
  if (Math.abs(seconds - rounded) < 1e-3) return formatDuration(rounded);
  const whole = Math.floor(seconds);
  return `${formatDuration(whole)}${(seconds - whole).toFixed(2).replace(/^0/, "").replace(/\.?0+$/, "")}`;
}
function formatHmsHuman(seconds, { longZero = false, dropSecWithHr = false } = {}) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  const [hrs, mins, secs] = splitHms(Math.round(seconds));
  if (longZero && !secs) return hrs ? (mins ? `${hrs}h ${mins}m` : plural(hrs, "hour")) : plural(mins, "minute");
  if (hrs) return dropSecWithHr ? `${hrs}h ${mins}m` : `${hrs}h ${mins}m ${secs}s`;
  return mins ? `${mins}m ${secs}s` : `${secs}s`;
}
const formatDurationLimit = (sec) => formatHmsHuman(Math.max(0, Number(sec)), { longZero: true });

function parseTimestampClient(raw) {
  const text = (raw || "").trim();
  if (!text) return { ok: true, value: null };
  const m = /^(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)$|^(\d+(?:\.\d+)?)$/.exec(text);
  if (!m) return { ok: false, value: null };
  if (m[4] !== undefined) return { ok: true, value: Number(m[4]) };
  const [hrs, mins, secs] = [Number(m[1] || 0), Number(m[2]), Number(m[3])];
  return mins < 60 && secs < 60 ? { ok: true, value: hrs * 3600 + mins * 60 + secs } : { ok: false, value: null };
}
function parseDurationInputSeconds(text) {
  const clean = (text || "").trim();
  if (!clean) return null;
  if (/^\d+$/.test(clean)) return Number(clean) * 60;
  const m = /^(?:(\d+):)?(\d+):(\d+)$/.exec(clean);
  if (!m) return null;
  const [hrs, mins, secs] = [Number(m[1] || 0), Number(m[2]), Number(m[3])];
  return secs < 60 && (m[1] === undefined || mins < 60) ? hrs * 3600 + mins * 60 + secs : null;
}

function computeClipGeometry(clipStart, clipEnd, duration) {
  if (!Number.isFinite(duration) || duration <= 0 || (clipStart == null && clipEnd == null)) return null;
  const start = clamp(Number(clipStart || 0), 0, duration);
  const end = clipEnd != null ? clamp(Number(clipEnd), start, duration) : duration;
  const ratio = clamp(Math.max(0, end - start) / duration, 0, 1);
  const pct = ratio * 100;
  const winWidth = clamp(pct, 6, 100);
  return {
    start, end, ratio, winWidth, winLeft: clamp((start / duration) * 100, 0, 100 - winWidth),
    pctText: pct <= 0 ? "0%" : pct < 1 ? "<1%" : `${Math.round(pct)}%`,
  };
}

function parseHttpUrl(value) {
  try {
    const parsed = new URL(value.trim());
    return /^https?:$/.test(parsed.protocol) && parsed.hostname ? parsed : null;
  } catch { return null; }
}
const isValidUrl = (value) => Boolean(parseHttpUrl(value));
function classifyPlaylistUrl(value, pure = false) {
  const url = parseHttpUrl(value);
  if (!url) return false;
  if (PLAYLIST_PATH_RE.test(url.pathname.toLowerCase())) return true;
  return pure
    ? url.searchParams.has("list") && !url.searchParams.has("v") && url.hostname.toLowerCase() !== "youtu.be"
    : Boolean(url.searchParams.get("list"));
}

function showToast(message) {
  const toast = h("div.toast", message);
  $("toast-container").append(toast);
  setTimeout(() => toast.remove(), 3500);
}
function bindThumbFallback(imgEl, placeholderEl, proxyUrl) {
  const show = (ok) => { setHidden(imgEl, !ok); setHidden(placeholderEl, ok); };
  if (typeof proxyUrl !== "string" || !proxyUrl.startsWith("/api/thumbnail?")) {
    imgEl.removeAttribute("src");
    return show(false);
  }
  imgEl.onload = () => show(true);
  imgEl.onerror = () => show(false);
  imgEl.src = proxyUrl;
}
async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; }
  } catch {}
  try {
    const ta = h("textarea", { value: text, readOnly: true, style: { position: "fixed", opacity: "0" } });
    document.body.append(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch { return false; }
}

function buildClipTimeline(geom, totalDur, fillEl, { summary, trackTitle = "", isTranscoding = false }) {
  return h("div.clip-timeline-wrap",
    h("div.progress-track.clip-timeline-track", { title: trackTitle || null },
      h("div.clip-timeline-window", {
        class: isTranscoding && "transcoding",
        style: { left: `${geom ? geom.winLeft : 20}%`, width: `${geom ? geom.winWidth : 60}%` },
      }, fillEl),
    ),
    h("div.clip-timeline-labels", geom && h("span", "0:00"), h("span.clip-timeline-summary", summary), geom && h("span", formatDuration(totalDur))),
  );
}
function renderPreDownloadClipTimeline() {
  const container = $("clip-preview-timeline");
  if (!container) return;
  const single = !isPlaylistActive() ? state.probeData?.single : null;
  const dur = single?.duration;
  const hide = () => { setHidden(container, true); container.replaceChildren(); };
  if (!$("toggle-clip-btn")?.classList.contains("active") || !Number.isFinite(dur) || dur <= 0 || single?.is_live) return hide();
  const [startP, endP] = ["clip-start", "clip-end"].map((id) => parseTimestampClient($(id).value));
  const [startVal, endVal] = [startP.value, endP.value];
  const warn = (!startP.ok || !endP.ok) ? "Enter timestamps as MM:SS, HH:MM:SS, or seconds"
    : (startVal != null && endVal != null && endVal <= startVal) ? "End time must be greater than start time"
      : (startVal != null && startVal >= dur ? `Start time exceeds video length (${formatDuration(dur)})` : "");
  if (warn) {
    setHidden(container, false);
    return container.replaceChildren(h("div.clip-timeline-labels", h("span.clip-timeline-summary.warn", warn)));
  }
  const geom = computeClipGeometry(startVal ?? 0, endVal ?? dur, dur);
  if (!geom) return hide();
  const isPartial = startVal != null || endVal != null;
  const resVal = $("resolution-select")?.value || "best";
  const fullBytes = state.mode === "audio" ? single.best_audio_size
    : resVal === "best" ? single.best_video_size
      : (single.resolutions || []).find((r) => r.height === Number(resVal))?.estimated_size;
  const estBytes = fullBytes && geom.ratio > 0 ? Math.round(fullBytes * geom.ratio) : null;
  let summary = isPartial
    ? `Partial clip: ${formatClipRange(geom.start, geom.end)} (${geom.pctText} of ${formatDuration(dur)})`
    : `Full video (${formatDuration(dur)}) — set Start or End to download only a clip`;
  if (isPartial && estBytes && fullBytes) summary += ` · ~${formatBytes(estBytes)} of ~${formatBytes(fullBytes)}`;
  setHidden(container, false);
  container.replaceChildren(buildClipTimeline(geom, dur, h("div.clip-preview-window-fill"), { summary }));
}

const getTheme = () => (document.documentElement.dataset.theme === "light" ? "light" : "dark");
function setTheme(theme) {
  const next = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("ytdlp_theme", next); } catch {}
  setActiveBtn("[data-theme-choice]", "themeChoice", next);
}
function setResolutionOptions(resolutions, bestVideoSize) {
  const select = $("resolution-select");
  const prev = select.value;
  const opts = [
    h("option", { value: "best" }, bestVideoSize ? `Best (~${formatBytes(bestVideoSize)})` : "Best available"),
    ...(resolutions?.length ? resolutions : DEFAULT_RESOLUTIONS).map((r) => h("option", { value: String(r.height) },
      [r.label || `${r.height}p`, r.fps > 30 && `${r.fps}fps`, r.estimated_size && `(~${formatBytes(r.estimated_size)})`].filter(Boolean).join(" "))),
  ];
  select.replaceChildren(...opts);
  select.value = opts.some((opt) => opt.value === prev) ? prev : "best";
}
const setDrawerOpen = (kind, open) => { $(`toggle-${kind}-btn`).classList.toggle("active", open); setHidden(`${kind}-drawer`, !open); };
const setLiveStart = (value) => { state.liveStart = value; setActiveBtn("[data-live-start]", "liveStart", value); };
const isPlaylistActive = () => Boolean(
  state.probeData?.playlist && (state.probeData.type === "playlist"
    || (state.probeData.type === "video_in_playlist" && state.playlistScope === "playlist")),
);
const isLiveSelected = () => Boolean(
  (state.probeData?.single && !isPlaylistActive() && state.probeData.single.is_live) || $("toggle-live-btn").classList.contains("active"),
);
const maxLiveLimit = () => (Number(state.settings?.max_live_duration_seconds) > 0 ? Number(state.settings.max_live_duration_seconds) : null);
function getRequestedLiveDuration() {
  const choice = $("live-duration-select")?.value || "";
  const isCustom = choice === "custom";
  const seconds = isCustom ? parseDurationInputSeconds($("live-custom-duration")?.value) : (Number(choice) > 0 ? Number(choice) : null);
  return { choice, isCustom, seconds };
}
const syncFormControls = () => { updateOptionToggles(); updateSubmitLabel(); renderPreDownloadClipTimeline(); updateLiveDurationWarning(); };

function resetProbeUI() {
  clearTimeout(state.probeDebounce);
  state.probeAbort?.abort();
  Object.assign(state, { probeAbort: null, probePromise: null, probeData: null, lastProbedUrl: "", playlistScope: "single" });
  if (state.liveAutoActivated) { state.liveAutoActivated = false; setDrawerOpen("live", false); }
  setHidden(["probe-loading", "probe-error", "probe-preview", "playlist-scope-bar",
    "playlist-entries-wrap", "preview-live-badge", "preview-duration-badge"], true);
  setResolutionOptions(null, null);
  syncFormControls();
}
function updateSubmitLabel() {
  const btn = $("submit-btn");
  const valid = isValidUrl($("url-input").value.trim());
  if (state.probeData && isPlaylistActive()) {
    const checked = getSelectedPlaylistEntries().length;
    btn.textContent = checked > 0 ? `Download ${plural(checked, "item")}` : "Select videos";
    btn.disabled = state.isSubmitting || !valid || checked === 0;
    return;
  }
  btn.disabled = state.isSubmitting || !valid;
  btn.textContent = isLiveSelected() ? "Record Live" : "Download";
}
function updateOptionToggles() {
  const [clipBtn, liveBtn] = [$("toggle-clip-btn"), $("toggle-live-btn")];
  if (!clipBtn || !liveBtn) return;
  const playlistActive = isPlaylistActive();
  const liveSelected = !playlistActive && isLiveSelected();
  clipBtn.disabled = playlistActive || liveSelected;
  if (clipBtn.disabled) setDrawerOpen("clip", false);
  clipBtn.title = playlistActive ? "Clip / Trim is unavailable for full playlists"
    : liveSelected ? "Clip / Trim is unavailable for livestreams (clip after Stop & Save instead)"
      : "Download only a time range of the video";
  liveBtn.disabled = playlistActive;
  if (playlistActive) setDrawerOpen("live", false);
  liveBtn.title = playlistActive ? "Live options are unavailable for full playlists" : "Livestream recording options";
}
function updateLiveDurationWarning() {
  const warnEl = $("live-duration-warning");
  const inputEl = $("live-custom-duration");
  if (!warnEl || !$("live-duration-select")) return;
  const maxLimit = maxLiveLimit();
  if (inputEl) {
    inputEl.title = maxLimit ? `HH:MM:SS, MM:SS, or minutes (server max: ${formatDurationLimit(maxLimit)})` : "HH:MM:SS, MM:SS, or minutes";
  }
  const { choice, isCustom, seconds } = getRequestedLiveDuration();
  const exceeds = Boolean(maxLimit && seconds && seconds > maxLimit);
  inputEl?.classList.toggle("input-warn", isCustom && exceeds);
  const limitTail = maxLimit
    ? `server limit of ${formatDurationLimit(maxLimit)} (MAX_LIVE_DURATION_SECONDS) — recording will automatically stop and save at ${formatDuration(maxLimit)}.`
    : "";
  setTextOrHide(warnEl, exceeds ? `Duration (${formatDurationLimit(seconds)}) exceeds the ${limitTail}`
    : (!choice && maxLimit ? `Capped by the ${limitTail}` : ""));
}
function getMaxPlaylistBatch() {
  const val = Number(state.settings?.max_playlist_entries);
  return Number.isFinite(val) && val > 0 ? Math.floor(val) : 250;
}
function getSelectedPlaylistEntries() {
  if (!state.probeData?.playlist) return [];
  const indices = new Set([...$$(".playlist-entry-checkbox:checked")].map((cb) => Number(cb.dataset.index)));
  return state.probeData.playlist.entries.filter((entry) => indices.has(entry.index));
}
function updatePlaylistSelectionSummary() {
  const entries = state.probeData?.playlist?.entries || [];
  const total = entries.length;
  const totalAvailable = state.probeData?.playlist?.total_count || total;
  const maxBatch = getMaxPlaylistBatch();
  const checks = [...$$(".playlist-entry-checkbox")];
  const selected = checks.filter((cb) => cb.checked).length;
  const atLimit = selected >= maxBatch;
  checks.forEach((cb) => { cb.disabled = !cb.checked && atLimit; });
  let text = `${selected} of ${total} videos selected`;
  if (total > maxBatch) text += ` (max ${maxBatch} per batch)`;
  else if (totalAvailable > total) text += ` (showing first ${total} of ${totalAvailable})`;
  $("playlist-selected-summary").textContent = text;
  updateSubmitLabel();
}

function renderProbePreview() {
  const data = state.probeData;
  if (!data) return setHidden("probe-preview", true);
  setHidden("probe-preview", false);
  const scopeBar = $("playlist-scope-bar");
  const isVideoInPlaylist = data.type === "video_in_playlist";
  setHidden(scopeBar, !isVideoInPlaylist);
  if (isVideoInPlaylist) {
    $("scope-playlist-btn").textContent = `Full playlist (${data.playlist.count})`;
    setActiveBtn("[data-scope]", "scope", state.playlistScope, scopeBar);
  }
  const showingPlaylist = isPlaylistActive();
  setHidden("playlist-entries-wrap", !showingPlaylist);
  const item = showingPlaylist ? data.playlist : data.single;
  if (item) {
    const isLive = !showingPlaylist && Boolean(item.is_live);
    $("preview-title").textContent = item.title || (showingPlaylist ? "Playlist" : item.url);
    $("preview-meta").textContent = (showingPlaylist
      ? [data.site_key, `${item.count} videos`]
      : [item.site_key, item.uploader, item.best_audio_size && state.mode === "audio" && `Audio ~${formatBytes(item.best_audio_size)}`]
    ).concat(data.cookies_applied && "Cookies active").filter(Boolean).join(" · ");
    bindThumbFallback($("preview-thumb"), $("preview-thumb-placeholder"), item.thumbnail_proxy);
    setResolutionOptions(showingPlaylist ? null : item.resolutions, showingPlaylist ? null : item.best_video_size);
    setHidden("preview-live-badge", !isLive);
    setTextOrHide("preview-duration-badge", showingPlaylist ? `${item.count} items` : (!isLive && item.duration ? formatDuration(item.duration) : ""));
    if (showingPlaylist) {
      state.liveAutoActivated = false;
      setDrawerOpen("clip", false);
      setDrawerOpen("live", false);
      const maxBatch = getMaxPlaylistBatch();
      $("playlist-entries-list").replaceChildren(...item.entries.map((entry, idx) => h("label.playlist-entry-row",
        h("input.playlist-entry-checkbox", {
          type: "checkbox", checked: idx < maxBatch, dataset: { index: String(entry.index) }, onchange: updatePlaylistSelectionSummary,
        }),
        h("span.playlist-entry-dur", `${entry.index}.`),
        h("span.playlist-entry-title", entry.title || entry.url),
        entry.duration > 0 && h("span.playlist-entry-dur", formatDuration(entry.duration)),
      )));
      updatePlaylistSelectionSummary();
    } else if (isLive) {
      setDrawerOpen("live", true);
      setDrawerOpen("clip", false);
      state.liveAutoActivated = true;
    } else if (state.liveAutoActivated) {
      state.liveAutoActivated = false;
      setDrawerOpen("live", false);
    }
  }
  syncFormControls();
}

function runProbe(url) {
  const trimmed = url.trim();
  if (!isValidUrl(trimmed)) return Promise.resolve(null);
  if (trimmed === state.lastProbedUrl && state.probePromise) return state.probePromise;
  if (trimmed === state.lastProbedUrl && state.probeData) return Promise.resolve(state.probeData);
  state.probeAbort?.abort();
  const controller = new AbortController();
  Object.assign(state, { probeAbort: controller, lastProbedUrl: trimmed });
  setHidden("probe-loading", false);
  setHidden("probe-error", true);
  setTextOrHide("form-error", "");
  const promise = (async () => {
    try {
      const { ok, data } = await requestJson("/api/probe", { method: "POST", body: { url: trimmed }, signal: controller.signal });
      if (!ok) throw new Error(data.detail || "Could not inspect URL.");
      if ($("url-input").value.trim() !== trimmed) return null;
      state.probeData = data;
      state.playlistScope = data.type === "playlist" ? "playlist" : "single";
      setHidden("probe-loading", true);
      renderProbePreview();
      return data;
    } catch (err) {
      if (err.name === "AbortError") return null;
      setHidden("probe-loading", true);
      setTextOrHide("probe-error", `Preview unavailable: ${err.message} — you can still click Download directly.`);
      return null;
    } finally {
      if (state.probePromise === promise) state.probePromise = null;
    }
  })();
  state.probePromise = promise;
  return promise;
}

function scheduleProbe(immediate = false) {
  clearTimeout(state.probeDebounce);
  const val = $("url-input").value.trim();
  setHidden("clear-url-btn", !val);
  if (!val) return resetProbeUI();
  if (val !== state.lastProbedUrl && (state.probeData || state.probePromise || state.probeAbort)) resetProbeUI();
  updateSubmitLabel();
  if (!isValidUrl(val)) return;
  if (immediate) runProbe(val);
  else state.probeDebounce = setTimeout(() => runProbe(val), 450);
}

function clearJobUi(id) {
  state.clipDrafts.delete(id);
  if (state.openClipCardId === id) state.openClipCardId = null;
  if (state.openTranscodeMenuId === id) state.openTranscodeMenuId = null;
}

function formatTelemetryText(job) {
  const isClip = isClipJob(job);
  const [dl, tot] = [formatBytes(job.downloaded_bytes), formatBytes(job.total_bytes)];
  const speed = job.speed && `${formatBytes(job.speed)}/s`;
  const eta = Number.isFinite(job.eta) && `ETA ${formatHmsHuman(job.eta, { dropSecWithHr: true })}`;
  const fileTail = [job.final_size && formatBytes(job.final_size), job.filename];
  const ttlSecs = Number(state.settings.ready_ttl_seconds);
  const ttlLabel = formatDurationLimit(Number.isFinite(ttlSecs) && ttlSecs > 0 ? ttlSecs : 1800);
  const sizeText = isClip && dl && tot
    ? `${dl} / ~${tot} est.${job.full_video_bytes > job.total_bytes ? ` (full ~${formatBytes(job.full_video_bytes)})` : ""}`
    : (dl && tot ? `${dl} / ${tot}` : dl);
  const parts = {
    queued: ["Queued — waiting for available slot"],
    starting: [job.status_detail || "Fetching media stream…"],
    processing: isClip && Number.isFinite(job.progress) && job.progress < 100
      ? [job.exact_cut ? "Clipping & re-encoding" : "Clipping media", `${job.progress.toFixed(1)}%`, job.transcode_speed]
      : [job.status_detail || "Finalizing / merging media with ffmpeg…"],
    ready: ["Ready to download", ...fileTail],
    downloaded: [`Saved — kept on server for ${ttlLabel} or until dismissed`, ...fileTail],
    cancelled: [job.resumable ? "Partial file kept on server — click Resume to continue, or Dismiss to delete"
      : (job.from_live ? "Cancelled — click Dismiss" : "Cancelled — click Restart or Dismiss")],
    downloading: [Number.isFinite(job.progress) && `${isClip ? "Clip " : ""}${job.progress.toFixed(1)}%`, sizeText, speed, eta],
    recording: [
      "Recording livestream", Number.isFinite(job.elapsed_recording) && formatDuration(job.elapsed_recording),
      job.downloaded_bytes > 0 && dl, speed, job.max_duration_seconds && `cap ${formatDuration(job.max_duration_seconds)}`,
    ],
    transcoding: [
      `Transcoding (${job.transcode_preset === "compact" ? "HEVC Compact" : "HEVC Balanced"})`,
      Number.isFinite(job.progress) && `${job.progress.toFixed(1)}%`, job.transcode_speed, eta,
    ],
  }[job.status] || [];
  return parts.filter(Boolean).join(" · ");
}

function applyProgressBar(fill, progress) {
  const known = Number.isFinite(progress);
  fill.classList.toggle("indeterminate", !known);
  fill.style.width = known ? `${clamp(progress, 0, 100)}%` : "";
}
const cardMetaKey = (job) => `${job.status}|${job.title || job.url}|${job.thumbnail_proxy || ""}|${job.duration ? Math.round(job.duration) : ""}`;
function patchProgressInPlace(job) {
  const card = document.querySelector(`.job-card[data-job-id="${CSS.escape(job.id)}"]`);
  if (!card || card.dataset.metaKey !== cardMetaKey(job) || !isProgressStatus(job.status)) return false;
  const fill = card.querySelector(".progress-fill");
  const isClipProcessing = job.status === "processing" && isClipJob(job);
  if (fill && (job.status === "downloading" || job.status === "transcoding" || isClipProcessing)) {
    const pct = isClipProcessing ? (Number.isFinite(job.progress) && job.progress < 100 ? job.progress : null) : job.progress;
    applyProgressBar(fill, pct);
  }
  const tel = card.querySelector(".job-telemetry");
  if (tel) tel.textContent = formatTelemetryText(job);
  return true;
}

function buildJobProgress(job) {
  if (!isActiveStatus(job.status)) return null;
  const isClip = !job.is_live && isClipJob(job);
  const fill = h("div.progress-fill");
  if (job.status === "recording") fill.classList.add("recording");
  else if (job.status === "processing") {
    if (isClip) applyProgressBar(fill, Number.isFinite(job.progress) && job.progress < 100 ? job.progress : null);
    else fill.classList.add("processing");
  } else if (job.status === "downloading" || job.status === "transcoding") {
    if (job.status === "transcoding") fill.classList.add("transcoding");
    applyProgressBar(fill, job.progress);
  } else fill.classList.add("indeterminate");
  if (!isClip) return h("div.progress-track", fill);
  const totalDur = job.source_duration || job.duration;
  const geom = computeClipGeometry(job.clip_start, job.clip_end, totalDur);
  const isTranscoding = job.status === "transcoding";
  if (!geom) {
    return buildClipTimeline(null, totalDur, fill, {
      isTranscoding, summary: `Partial clip: ${formatClipRange(job.clip_start, job.clip_end)} (not downloading full video)`,
    });
  }
  const [range, totalStr] = [formatClipRange(geom.start, geom.end), formatDuration(totalDur)];
  return buildClipTimeline(geom, totalDur, fill, {
    isTranscoding,
    summary: `Partial clip: ${range} (${geom.pctText} of ${totalStr})`,
    trackTitle: `Downloading partial clip ${range} (${geom.pctText} of ${totalStr} video)`,
  });
}

function buildJobActions(job) {
  const jobUrl = `/api/downloads/${encodeURIComponent(job.id)}`;
  const jobApi = (suffix, method = "POST", body = null) => apiJson(`${jobUrl}${suffix}`, method, body);
  const cancel = () => smBtn("btn-danger-soft", "Cancel", () => jobApi("/cancel"));
  const dismiss = (title) => smBtn("btn-ghost", "Dismiss", () => { clearJobUi(job.id); jobApi("", "DELETE"); }, { title });
  if (job.status === "recording") return h("div.job-actions", smBtn("btn-success", "Stop & Save", () => jobApi("/stop-save")), cancel());
  if (isActiveStatus(job.status)) return h("div.job-actions", cancel());
  if (job.status === "cancelled" || job.status === "failed") {
    const retry = job.resumable ? "Resume" : (job.status === "failed" ? "Retry" : "Restart");
    return h("div.job-actions", !job.from_live && smBtn("btn-primary", retry, () => jobApi("/resume")), dismiss());
  }
  if (job.status !== "ready" && job.status !== "downloaded") return h("div.job-actions");
  const done = job.status === "downloaded";
  const fileUrl = `${jobUrl}/file`;
  const sized = (label, sz) => (sz ? `${label} (${formatBytes(sz)})` : label);
  const toggle = (key, open) => (e) => {
    e.stopPropagation();
    if (key === "openClipCardId") state.openTranscodeMenuId = null;
    state[key] = open ? null : job.id;
    rerenderQueue();
  };
  const isLarge = Boolean(!job.transcoded_preset && job.final_size && job.final_size >= (state.settings.transcode_recommend_mb || 250) * 1024 * 1024);
  const menuOpen = state.openTranscodeMenuId === job.id;
  const clipOpen = state.openClipCardId === job.id;
  return h("div.job-actions",
    dlLink(done ? "btn-secondary" : "btn-success", fileUrl, sized(done ? "Download again" : "Download", job.final_size), { download: job.filename || "" }),
    job.has_original && dlLink("btn-secondary", `${fileUrl}?variant=original`, sized("Original", job.original_size), {
      download: job.original_filename || "", title: "Download the untouched original file",
    }),
    job.mode === "video" && h("div.transcode-menu-wrap",
      smBtn(isLarge ? "btn-transcode" : "btn-secondary",
        job.transcoded_preset ? "Re-transcode ▾" : (isLarge ? "Shrink (HEVC) ▾" : "Transcode ▾"), toggle("openTranscodeMenuId", menuOpen)),
      menuOpen && h("div.transcode-popover", { onclick: (e) => e.stopPropagation() },
        TRANSCODE_OPTIONS.map(([title, desc, preset]) => h("button.transcode-option", {
          onclick: () => { state.openTranscodeMenuId = null; rerenderQueue(); jobApi("/transcode", "POST", { preset }); },
        }, h("strong", title), h("span", desc))),
      ),
    ),
    smBtn(clipOpen ? "btn-primary" : "btn-secondary", clipOpen ? "Clip ▴" : "Clip", toggle("openClipCardId", clipOpen), {
      title: isClipJob(job) ? "Trim this clip or expand timestamps to re-download a larger clip" : "Cut a clip from this downloaded file on the server",
    }),
    dismiss("Remove from queue and delete files (including original) from server"),
  );
}

function buildJobClipDrawer(job) {
  if ((job.status !== "ready" && job.status !== "downloaded") || state.openClipCardId !== job.id) return null;
  const isClipSource = isClipJob(job);
  const fullDur = job.source_duration || (!isClipSource ? job.duration : null);
  const draft = state.clipDrafts.get(job.id) || {
    start: isClipSource ? formatClipInputTime(job.clip_start || 0) : "",
    end: isClipSource && job.clip_end != null ? formatClipInputTime(job.clip_end) : "",
    exact: Boolean(isClipSource && job.exact_cut), variant: "current", error: "",
  };
  state.clipDrafts.set(job.id, draft);
  const [srcStart, srcEnd] = [Number(job.clip_start || 0), job.clip_end != null ? Number(job.clip_end) : null];
  const srcRange = isClipSource ? formatClipRange(srcStart, srcEnd) : "";
  const hintEl = isClipSource ? h("div") : null;
  const goBtn = smBtn("btn-primary", "Create clip", null);
  const syncExpandHint = () => {
    if (!isClipSource) return;
    const [startP, endP] = [parseTimestampClient(draft.start), parseTimestampClient(draft.end)];
    const [effStart, endSec] = [startP.value ?? 0, endP.value];
    const valid = startP.ok && endP.ok && (startP.value != null || endSec != null) && (endSec == null || endSec > effStart);
    const expand = valid && (effStart < srcStart - 1e-3 || (srcEnd != null && (endSec == null || endSec > srcEnd + 1e-3)));
    goBtn.textContent = expand && !job.from_live ? "Re-download clip" : "Create clip";
    hintEl.className = expand ? "clip-drawer-hint redownload" : "clip-drawer-hint";
    hintEl.textContent = !expand
      ? `Original video timestamps (this clip covers ${srcRange}). Expand either bound to re-download a larger clip.`
      : job.from_live
        ? `Extends beyond this livestream clip (${srcRange}) — uses the full recording if still in queue.`
        : `Extends beyond this clip (${srcRange}) — will re-download ${formatClipRange(effStart, endSec)} from source.`;
  };
  const timeField = (label, placeholder, key) => h("label.field-compact", h("span", label), h("input", {
    type: "text", placeholder, value: draft[key], ...TIME_INPUT_ATTRS,
    oninput: (e) => { draft[key] = e.target.value; draft.error = ""; syncExpandHint(); },
  }));
  syncExpandHint();
  goBtn.onclick = async () => {
    if (goBtn.disabled) return;
    goBtn.disabled = true;
    draft.error = "";
    const body = {
      clip_start: draft.start.trim() || null, clip_end: draft.end.trim() || null,
      exact_cut: Boolean(draft.exact), source_variant: draft.variant || "current",
    };
    const { ok, data } = await requestJson(`/api/downloads/${encodeURIComponent(job.id)}/clip`, { method: "POST", body })
      .catch(() => ({ ok: false, data: { detail: "Network error creating clip." } }));
    if (!ok) { draft.error = data.detail || "Could not create clip."; goBtn.disabled = false; return rerenderQueue(); }
    clearJobUi(job.id);
    state.jobs.set(data.id, data);
    rerenderQueue();
    showToast(["queued", "starting", "downloading"].includes(data.status) ? "Re-downloading expanded clip…" : "Creating clip…");
  };
  return h("div.job-clip-drawer", {
    dataset: { clipJobId: job.id }, onclick: (e) => e.stopPropagation(),
    onfocusout: () => setTimeout(() => { if (!isEditingQueueInput() && state.pendingQueueRender) renderQueue(); }, 150),
  },
    h("div.clip-drawer-row",
      timeField("Start", "00:00", "start"), timeField("End", fullDur ? formatDuration(fullDur) : "End", "end"),
      h("label.checkbox-inline", { title: "Re-encodes clip for frame-accurate cuts (slower than instant stream copy)" },
        h("input", { type: "checkbox", checked: Boolean(draft.exact), onchange: (e) => { draft.exact = e.target.checked; } }),
        h("span", "Exact cut")),
      job.has_original && h("label.inline-select", h("span", "Source"),
        h("select", { value: draft.variant || "current", onchange: (e) => { draft.variant = e.target.value; } },
          h("option", { value: "current" }, "Transcoded"), h("option", { value: "original" }, "Original"))),
      goBtn, smBtn("btn-ghost", "Cancel", () => { state.openClipCardId = null; rerenderQueue(); }),
    ),
    hintEl, draft.error && h("div.clip-drawer-error", draft.error),
  );
}

function createJobCard(job) {
  const img = h("img.hidden", { alt: "", referrerPolicy: "no-referrer" });
  const ph = h("div.thumb-placeholder", makeIcon(job.mode === "audio" ? "audio" : "video"));
  bindThumbFallback(img, ph, job.thumbnail_proxy);
  const hasSavings = Boolean(job.transcoded_preset && job.original_size && job.final_size && job.original_size > job.final_size);
  const savingsPct = hasSavings ? Math.round((1 - job.final_size / job.original_size) * 100) : 0;
  const titleText = job.title || job.url;
  const telText = formatTelemetryText(job);
  return h(`div.job-card.status-${job.status}`, { dataset: { jobId: job.id, metaKey: cardMetaKey(job) } },
    h("div.job-thumb-wrap", img, ph,
      job.status === "recording" ? h("span.thumb-badge.live-badge", "REC")
        : job.duration > 0 && h("span.thumb-badge", formatDuration(job.duration))),
    h("div.job-main",
      h("div.job-title", { title: titleText }, titleText),
      h("div.job-badges",
        makeBadge(job.format_label, job.transcoded_preset ? "badge-transcode" : "badge-accent"),
        job.site_key && makeBadge(job.site_key),
        job.is_live && makeBadge(job.live_from_start ? "Livestream · DVR" : "Livestream", "badge-danger"),
        isClipJob(job) && makeBadge(`Clip ${formatClipRange(job.clip_start, job.clip_end)}${job.exact_cut ? " (exact)" : ""}`),
        job.status === "downloaded" && makeBadge("Downloaded ✓", "badge-success"),
        job.status === "cancelled" && makeBadge(job.resumable ? "Cancelled · Resumable" : "Cancelled", "badge-warn"),
        job.status === "failed" && makeBadge("Failed", "badge-danger"),
        hasSavings && makeBadge(`${formatBytes(job.original_size)} → ${formatBytes(job.final_size)} (-${savingsPct}%)`, "badge-success"),
      ),
      buildJobProgress(job), telText && h("div.job-telemetry", telText),
      job.error && h("div.error-box", h("div", job.error),
        job.error_details && job.error_details !== job.error && h("details.error-details", h("summary", "Error details"), h("pre", job.error_details))),
      buildJobActions(job), buildJobClipDrawer(job),
    ),
  );
}

function createPlaylistCard(group, jobs) {
  const readyCount = jobs.filter((j) => j.status === "ready").length;
  const activeCount = jobs.filter((j) => isActiveStatus(j.status)).length;
  const doneCount = jobs.filter((j) => j.status === "downloaded").length;
  const collapsed = state.collapsedPlaylists.has(group.id);
  const downloadable = readyCount + doneCount;
  const groupUrl = `/api/playlists/${encodeURIComponent(group.id)}`;
  const summary = [`${jobs.length} items`, readyCount && `${readyCount} ready`, activeCount && `${activeCount} active`, doneCount && `${doneCount} saved`]
    .filter(Boolean).join(" · ");
  return h("div.playlist-card", { dataset: { groupId: group.id } },
    h("div.playlist-card-header",
      h("div.playlist-card-title-row",
        h("button.playlist-collapse-btn", {
          onclick: () => { collapsed ? state.collapsedPlaylists.delete(group.id) : state.collapsedPlaylists.add(group.id); renderQueue(); },
        }, collapsed ? "▸" : "▾"),
        h("div.playlist-card-title", { title: group.title }, group.title),
        makeBadge(summary),
      ),
      h("div.playlist-card-actions",
        downloadable > 0 && dlLink(readyCount > 0 ? "btn-success" : "btn-secondary",
          `${groupUrl}/zip`, `${readyCount > 0 ? "Download ZIP" : "Download ZIP again"} (${downloadable})`),
        activeCount > 0 && smBtn("btn-danger-soft", "Cancel all", () => apiJson(`${groupUrl}/cancel`, "POST")),
        smBtn("btn-ghost", "Dismiss all", () => apiJson(groupUrl, "DELETE")),
      ),
    ),
    !collapsed && h("div.playlist-card-items", [...jobs].sort((a, b) => (a.playlist_index || 0) - (b.playlist_index || 0)).map(createJobCard)),
  );
}

function isEditingQueueInput() {
  const drawer = document.activeElement?.closest?.(".job-clip-drawer");
  return Boolean(drawer && $("queue-list")?.contains(drawer) && state.jobs.has(drawer.dataset.clipJobId));
}
const queueSignature = (jobsMap, plsMap) => JSON.stringify([
  [...jobsMap.values()].sort((a, b) => a.id.localeCompare(b.id)).map(({ updated_at: _, ...rest }) => rest),
  [...plsMap.values()].sort((a, b) => a.id.localeCompare(b.id)).map((p) => [p.id, p.title || ""]),
]);
function renderQueue({ force = false } = {}) {
  const listEl = $("queue-list");
  const allJobs = [...state.jobs.values()];
  $("queue-count").textContent = String(allJobs.length);
  setHidden("empty-queue", allJobs.length > 0);
  setHidden("clear-finished-btn", !allJobs.some((j) => CLEARABLE_STATUSES.has(j.status)));
  state.lastQueueSig = queueSignature(state.jobs, state.playlists);
  if (!force && isEditingQueueInput()) { state.pendingQueueRender = true; allJobs.forEach(patchProgressInPlace); return; }
  state.pendingQueueRender = false;
  if (!allJobs.length) return listEl.replaceChildren();
  const byGroup = new Map();
  const standalone = [];
  for (const job of allJobs) {
    const gid = job.playlist_group_id;
    if (gid && state.playlists.has(gid)) (byGroup.get(gid) || byGroup.set(gid, []).get(gid)).push(job);
    else standalone.push(job);
  }
  const items = [
    ...standalone.map((job) => ({ createdAt: job.created_at, rank: statusRank(job.status), render: () => createJobCard(job) })),
    ...[...byGroup.entries()].map(([gid, jobs]) => {
      const group = state.playlists.get(gid);
      return { createdAt: group.created_at, rank: Math.min(...jobs.map((j) => statusRank(j.status))), render: () => createPlaylistCard(group, jobs) };
    }),
  ].sort((a, b) => a.rank - b.rank || b.createdAt - a.createdAt);
  listEl.replaceChildren(...items.map((item) => item.render()));
}

const applyState = (key, render) => (data, toast = "") => { if (!data) return; state[key] = data; render(); if (toast) showToast(toast); };
const applySettings = applyState("settings", renderSettings);
const applyCookies = applyState("cookies", renderCookies);

function renderSettings() {
  const s = state.settings;
  const dot = $("version-dot");
  dot.classList.toggle("updating", Boolean(s.updating));
  dot.classList.toggle("error", !s.updating && s.last_update_status === "error");
  $("version-text").textContent = s.updating ? `Updating (${s.ytdlp_channel})…`
    : s.ytdlp_version ? `${s.ytdlp_channel} · ${s.ytdlp_version}` : `yt-dlp (${s.ytdlp_channel})`;
  const locked = s.allow_settings_update === false;
  const disabled = Boolean(s.updating) || locked;
  const lockedTitle = locked ? "Locked by server configuration (ALLOW_SETTINGS_UPDATE=false)" : "";
  $$("#channel-segmented [data-channel]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.channel === s.ytdlp_channel);
    btn.disabled = disabled;
    btn.title = lockedTitle;
  });
  Object.entries({
    "set-version": s.ytdlp_version || "Unknown", "set-cron": s.update_cron || "0 4 * * *",
    "set-next-update": formatDateTime(s.next_update_at),
    "set-last-update": s.last_update_at ? `${formatDateTime(s.last_update_at)} (${s.last_update_status})` : "Not run yet",
  }).forEach(([id, val]) => { $(id).textContent = val; });
  setTextOrHide("set-update-msg", s.last_update_message);
  const updateBtn = $("update-ytdlp-now-btn");
  Object.assign(updateBtn, { disabled, title: lockedTitle, textContent: s.updating ? "Updating…" : (locked ? "Updates locked by server" : "Check / Update now") });
  if (s.max_concurrent_downloads) {
    const liveCap = s.max_live_duration_seconds ? ` · ${formatDurationLimit(s.max_live_duration_seconds)} live cap` : "";
    $("server-limits-summary").textContent =
      `Limits: ${s.max_concurrent_downloads} concurrent (${s.max_concurrent_per_site}/site) · ${s.max_concurrent_transcodes} HEVC transcode${liveCap}`;
  }
  updateLiveDurationWarning();
}

function renderCookies() {
  const enabledCount = [...state.cookies.shared, ...state.cookies.private].filter((c) => c.enabled).length;
  $("cookies-count-badge").textContent = String(enabledCount);
  setHidden("cookies-count-badge", enabledCount === 0);
  const renderList = (id, items, emptyText) => $(id).replaceChildren(...(items.length ? items.map((item) => {
    const cb = h("input", {
      type: "checkbox", checked: Boolean(item.enabled),
      onchange: async () => {
        const next = cb.checked;
        const data = await apiJson(`/api/cookies/${encodeURIComponent(item.id)}`, "PATCH", { enabled: next }, "Failed to update cookie setting.");
        if (data) applyCookies(data); else cb.checked = !next;
      },
    });
    return h("div.cookie-item",
      h("div.cookie-item-info", h("div.cookie-item-name", `${item.filename} (${item.cookie_count} cookies)`),
        h("div.cookie-item-domains", item.domains.map((d) => makeBadge(d)))),
      h("div.cookie-item-actions",
        h("label.switch", { title: item.enabled ? "Enabled for your downloads" : "Disabled" }, cb, h("span.switch-slider")),
        !item.readonly && smBtn("btn-danger-soft", "Delete", async () =>
          applyCookies(await apiJson(`/api/cookies/${encodeURIComponent(item.filename)}`, "DELETE", null, `Failed to delete ${item.filename}.`), `Deleted ${item.filename}`)),
      ),
    );
  }) : [h("div.cookie-empty", emptyText)]));
  renderList("private-cookie-list", state.cookies.private, "No private cookie files uploaded yet.");
  renderList("shared-cookie-list", state.cookies.shared, "No shared .txt cookie files found in the server's /cookies folder.");
}

async function uploadCookieFiles(fileList) {
  if (!fileList?.length) return false;
  setTextOrHide("cookie-error", "");
  const body = new FormData();
  for (const file of fileList) body.append("files", file);
  try {
    const { ok, data } = await requestJson("/api/cookies/upload", { method: "POST", body });
    if (!ok) throw new Error(data.detail || "Failed to upload cookies.");
    applyCookies(data.cookies, `Uploaded ${plural(data.uploaded.length, "cookie file")}`);
    return true;
  } catch (err) { setTextOrHide("cookie-error", err.message); return false; }
}
function inferCookieFilename(rawText) {
  for (const raw of rawText.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || (line.startsWith("#") && !line.startsWith("#HttpOnly_"))) continue;
    const parts = line.replace(/^#HttpOnly_/, "").split("\t");
    const dom = parts.length === 7 ? parts[0].trim().toLowerCase().replace(/^\.+/, "").replace(/^www\./, "") : "";
    if (dom) return `${dom.split(".").slice(-2).join(".")}.txt`;
  }
  return "pasted_cookies.txt";
}
function renderCookieGuideAddons() {
  $("guide-addons")?.replaceChildren(...COOKIE_GUIDE_ADDONS.map(([icon, browser, choices]) => h("div.guide-addon-card",
    h("div.browser-logo", { "aria-hidden": "true" }, h("img", { src: `/static/icons/${icon}.svg`, width: 26, height: 26, alt: "" })),
    h("div.addon-card-body", h("div.addon-browser-name", browser), choices.map(([label, target, meta], idx) => h("div.addon-choice",
      h(`span.choice-tag.${idx ? "choice-backup" : "choice-primary"}`, idx ? "Backup" : "Primary"),
      target.startsWith("http")
        ? h("a.guide-link", { href: target, target: "_blank", rel: "noopener noreferrer" }, label)
        : h("button.link-btn", { dataset: { jumpGuideTab: target } }, label),
      h("span.addon-meta", { html: meta }),
    ))),
  )));
}

function stopSseReconnect() {
  if (state.sseReconnectTimer) { clearTimeout(state.sseReconnectTimer); state.sseReconnectTimer = null; }
}
function scheduleSseReconnect() {
  if (state.sseReconnectTimer) return;
  const delay = state.sseReconnectDelayMs;
  state.sseReconnectDelayMs = Math.min(15000, Math.round(state.sseReconnectDelayMs * 1.8));
  state.sseReconnectTimer = setTimeout(() => { state.sseReconnectTimer = null; connectSSE(); }, delay);
}
function setSseFallback(active) {
  if (!active && state.sseFallbackTimer) { clearInterval(state.sseFallbackTimer); state.sseFallbackTimer = null; }
  else if (active && !state.sseFallbackTimer) {
    state.sseFallbackTimer = setInterval(() => fetchJson("/api/queue").then((snap) => snap && applyQueueSnapshot(snap)), 2000);
  }
}

function applyQueueSnapshot(snap, { forceIfEmpty = false } = {}) {
  const nextPlaylists = new Map((snap.playlists || []).map((pl) => [pl.id, pl]));
  const nextJobs = new Map((snap.jobs || []).map((job) => [job.id, job]));
  for (const jobId of [...state.clipDrafts.keys()]) {
    if (!nextJobs.has(jobId)) state.clipDrafts.delete(jobId);
  }
  for (const gid of [...state.collapsedPlaylists]) {
    if (!nextPlaylists.has(gid)) state.collapsedPlaylists.delete(gid);
  }
  if (state.openClipCardId && !nextJobs.has(state.openClipCardId)) state.openClipCardId = null;
  if (state.openTranscodeMenuId && !nextJobs.has(state.openTranscodeMenuId)) state.openTranscodeMenuId = null;
  applySettings(snap.settings);
  const sig = queueSignature(nextJobs, nextPlaylists);
  Object.assign(state, { playlists: nextPlaylists, jobs: nextJobs });
  if (sig !== state.lastQueueSig || (forceIfEmpty && $("queue-list").children.length === 0)) renderQueue();
}
function connectSSE() {
  stopSseReconnect();
  state.eventSource?.close();
  const es = new EventSource("/api/events");
  state.eventSource = es;
  es.onopen = () => {
    if (state.eventSource !== es) return;
    state.sseReconnectDelayMs = 2000;
    setHidden("sse-status", true);
    setSseFallback(false);
    stopSseReconnect();
  };
  es.onerror = () => {
    if (state.eventSource !== es) return;
    setHidden("sse-status", false);
    setSseFallback(true);
    // If server returned 503/429 (e.g. restart), browser permanently transitions EventSource to CLOSED
    if (es.readyState === EventSource.CLOSED) scheduleSseReconnect();
  };
  Object.entries({
    snapshot: (data) => applyQueueSnapshot(data, { forceIfEmpty: true }),
    job_updated: (job) => { state.jobs.set(job.id, job); if (!patchProgressInPlace(job)) renderQueue(); },
    job_removed: ({ id }) => { state.jobs.delete(id); clearJobUi(id); renderQueue(); },
    playlist_added: (pl) => { state.playlists.set(pl.id, pl); renderQueue(); },
    playlist_removed: ({ id }) => { state.playlists.delete(id); state.collapsedPlaylists.delete(id); renderQueue(); },
    settings_updated: applySettings,
  }).forEach(([event, handler]) => es.addEventListener(event, (e) => handler(JSON.parse(e.data))));
}

async function handleSubmit(e) {
  e.preventDefault();
  if (state.isSubmitting) return;
  const url = $("url-input").value.trim();
  if (!isValidUrl(url)) return;
  setTextOrHide("form-error", "");
  if (!(state.probeData && state.lastProbedUrl === url) && classifyPlaylistUrl(url)) {
    clearTimeout(state.probeDebounce);
    state.isSubmitting = true;
    Object.assign($("submit-btn"), { disabled: true, textContent: "Loading playlist…" });
    let data = null;
    try { data = await runProbe(url); } finally { state.isSubmitting = false; updateSubmitLabel(); }
    if ($("url-input").value.trim() !== url) return;
    if (data && (data.type === "playlist" || data.type === "video_in_playlist")) {
      const previewEl = $("probe-preview");
      previewEl.classList.remove("highlight-pulse");
      void previewEl.offsetWidth;
      previewEl.classList.add("highlight-pulse");
      previewEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
      return showToast("Playlist loaded — choose your selection, then click Download");
    }
    if (!data && classifyPlaylistUrl(url, true)) {
      return setTextOrHide("form-error", "Could not load playlist entries. Please check the URL or cookies and try again.");
    }
  }
  const playlistActive = isPlaylistActive();
  const liveActive = !playlistActive && isLiveSelected();
  const clipActive = !playlistActive && !liveActive && $("toggle-clip-btn").classList.contains("active");
  let maxDurationSeconds = null;
  if (liveActive) {
    const { isCustom, seconds } = getRequestedLiveDuration();
    if (isCustom && (!seconds || seconds < 10)) {
      return setTextOrHide("form-error", "Please enter a valid livestream duration (e.g. 45:00 or 30 for minutes).");
    }
    maxDurationSeconds = seconds;
  }
  const single = !playlistActive ? state.probeData?.single : null;
  const payload = {
    url, mode: state.mode, resolution: $("resolution-select").value, video_container: $("container-select").value,
    audio_format: $("audio-format-select").value, transcode_preset: state.mode === "video" ? $("transcode-select").value : "none",
    clip_start: clipActive ? $("clip-start").value.trim() || null : null,
    clip_end: clipActive ? $("clip-end").value.trim() || null : null,
    exact_cut: clipActive ? $("clip-exact").checked : false,
    is_live: liveActive, live_from_start: liveActive && state.liveStart === "dvr", max_duration_seconds: maxDurationSeconds,
    download_playlist: playlistActive, playlist_title: playlistActive ? state.probeData?.playlist?.title : null,
    playlist_entries: playlistActive ? getSelectedPlaylistEntries() : null,
    title: single?.title || null, thumbnail: single?.thumbnail || null, duration: single?.duration || null,
  };
  state.isSubmitting = true;
  $("submit-btn").disabled = true;
  try {
    const { ok, data } = await requestJson("/api/downloads", { method: "POST", body: payload });
    if (!ok) {
      const detail = Array.isArray(data.detail) ? data.detail.map((d) => d.msg || String(d)).join("; ") : data.detail;
      throw new Error(detail || "Failed to start download.");
    }
    const maxLive = maxLiveLimit();
    if (liveActive && maxDurationSeconds && maxLive && maxDurationSeconds > maxLive) {
      showToast(`Recording started — duration capped at server limit (${formatDurationLimit(maxLive)})`);
    }
    ["url-input", "clip-start", "clip-end", "live-duration-select", "live-custom-duration"].forEach((id) => { $(id).value = ""; });
    $("clip-exact").checked = false;
    setHidden(["clear-url-btn", "live-custom-wrap"], true);
    setDrawerOpen("clip", false);
    setDrawerOpen("live", false);
    setLiveStart("now");
    state.liveAutoActivated = false;
    resetProbeUI();
    $("url-input").focus();
    if (data.playlist) state.playlists.set(data.playlist.id, data.playlist);
    for (const job of data.jobs || []) state.jobs.set(job.id, job);
    renderQueue();
  } catch (err) { setTextOrHide("form-error", err.message); }
  finally { state.isSubmitting = false; updateSubmitLabel(); }
}

function setupEventListeners() {
  setTheme(getTheme());
  const closeTranscodeMenu = () => { if (state.openTranscodeMenuId) { state.openTranscodeMenuId = null; renderQueue(); } };
  const saveFormatPrefs = () => {
    try {
      localStorage.setItem("ytdlp_prefs", JSON.stringify({
        mode: state.mode, video_container: $("container-select").value, audio_format: $("audio-format-select").value,
      }));
    } catch {}
  };
  const applyMode = (mode) => {
    state.mode = mode === "audio" ? "audio" : "video";
    setActiveBtn("[data-mode]", "mode", state.mode);
    setHidden("video-options", state.mode !== "video");
    setHidden("audio-options", state.mode !== "audio");
  };
  try {
    const saved = JSON.parse(localStorage.getItem("ytdlp_prefs") || "null");
    if (saved?.mode) applyMode(saved.mode);
    for (const [key, id] of [["video_container", "container-select"], ["audio_format", "audio-format-select"]]) {
      const sel = $(id);
      if (saved?.[key] && [...sel.options].some((opt) => opt.value === saved[key])) sel.value = saved[key];
    }
  } catch {}
  const [urlInput, dz, fileInput, pasteBox, pasteName, pasteInput, copyCliBtn] = [
    "url-input", "cookie-dropzone", "cookie-file-input", "cookie-paste-box",
    "cookie-paste-name", "cookie-paste-input", "copy-cli-cookie-btn",
  ].map($);
  const resetPasteBox = () => { setHidden(pasteBox, true); pasteInput.value = ""; pasteName.value = ""; setTextOrHide("cookie-error", ""); };

  Object.entries({
    "theme-toggle-btn": () => setTheme(getTheme() === "dark" ? "light" : "dark"),
    "clear-url-btn": () => { urlInput.value = ""; scheduleProbe(); urlInput.focus(); },
    "clear-finished-btn": () => apiJson("/api/session/cleanup-ephemeral?include_failed=true", "POST"),
    "update-ytdlp-now-btn": async () =>
      applySettings(await apiJson("/api/settings/update-now", "POST", null, "Failed to start yt-dlp update."), "Checking for yt-dlp updates…"),
    "cookie-browse-btn": () => fileInput.click(),
    "cookie-paste-toggle-btn": () => {
      const show = pasteBox.classList.contains("hidden");
      setHidden(pasteBox, !show);
      setTextOrHide("cookie-error", "");
      if (show) pasteInput.focus();
    },
    "cookie-paste-cancel-btn": resetPasteBox,
    "cookie-paste-save-btn": async () => {
      const raw = pasteInput.value;
      if (!raw.trim()) return setTextOrHide("cookie-error", "Please paste Netscape cookies.txt content first.");
      let filename = pasteName.value.trim();
      filename = !filename ? inferCookieFilename(raw) : (filename.toLowerCase().endsWith(".txt") ? filename : `${filename}.txt`);
      if (await uploadCookieFiles([new File([raw], filename, { type: "text/plain" })])) resetPasteBox();
    },
    "copy-cli-cookie-btn": async () => {
      const text = $("cli-cookie-cmd")?.textContent || "";
      if (!text) return;
      if (await copyText(text)) { copyCliBtn.textContent = "Copied!"; setTimeout(() => { copyCliBtn.textContent = "Copy"; }, 1800); }
      else showToast("Select and copy the command manually");
    },
  }).forEach(([id, fn]) => { $(id).onclick = fn; });

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    setHidden(["settings-modal", "cookies-modal"], true);
    closeTranscodeMenu();
  });
  document.addEventListener("click", async (e) => {
    if (e.target.classList?.contains("modal-backdrop")) setHidden(e.target, true);
    closeTranscodeMenu();
    const btn = e.target.closest?.("button");
    if (!btn || btn.disabled) return;
    const d = btn.dataset;
    if (d.open) { if (d.open === "cookies-modal") fetchJson("/api/cookies").then(applyCookies); setHidden(d.open, false); }
    else if (d.close) setHidden(d.close, true);
    else if (d.drawer) {
      const active = !btn.classList.contains("active");
      setDrawerOpen(d.drawer, active);
      if (active) setDrawerOpen(d.drawer === "live" ? "clip" : "live", false);
      state.liveAutoActivated = d.drawer === "live"
        ? Boolean(active && state.probeData?.single?.is_live && !isPlaylistActive())
        : (active ? false : state.liveAutoActivated);
      syncFormControls();
    } else if (d.selectAll !== undefined) {
      const selectAll = d.selectAll === "1";
      const maxBatch = getMaxPlaylistBatch();
      const boxes = [...$$(".playlist-entry-checkbox")];
      boxes.forEach((cb, idx) => { cb.checked = selectAll && idx < maxBatch; });
      updatePlaylistSelectionSummary();
      if (selectAll && boxes.length > maxBatch) {
        showToast(`Selected first ${maxBatch} items (maximum per batch)`);
      }
    } else if (d.themeChoice) setTheme(d.themeChoice);
    else if (d.mode) { applyMode(d.mode); saveFormatPrefs(); if (state.probeData) renderProbePreview(); }
    else if (d.liveStart) setLiveStart(d.liveStart);
    else if (d.scope) { state.playlistScope = d.scope; renderProbePreview(); }
    else if (d.channel && d.channel !== state.settings.ytdlp_channel) {
      applySettings(await apiJson("/api/settings", "PATCH", { ytdlp_channel: d.channel }, "Failed to switch yt-dlp channel."),
        `Switching yt-dlp to ${d.channel}…`);
    } else if (d.guideTab || d.jumpGuideTab) {
      const target = d.guideTab || d.jumpGuideTab;
      $$("[data-guide-tab]").forEach((tab) => {
        const active = tab.dataset.guideTab === target;
        tab.classList.toggle("active", active);
        tab.setAttribute("aria-selected", String(active));
      });
      $$("[data-guide-panel]").forEach((panel) => setHidden(panel, panel.dataset.guidePanel !== target));
    }
  });

  const on = (ids, evt, fn) => (Array.isArray(ids) ? ids : [ids]).forEach((id) => nodeOf(id).addEventListener(evt, fn));
  on(urlInput, "input", () => scheduleProbe(false));
  on(urlInput, "paste", () => setTimeout(() => scheduleProbe(true), 0));
  on("download-form", "submit", handleSubmit);
  on(["container-select", "audio-format-select"], "change", saveFormatPrefs);
  on("resolution-select", "change", renderPreDownloadClipTimeline);
  on(["clip-start", "clip-end"], "input", renderPreDownloadClipTimeline);
  on("live-duration-select", "change", () => {
    const isCustom = $("live-duration-select").value === "custom";
    setHidden("live-custom-wrap", !isCustom);
    if (isCustom) $("live-custom-duration").focus();
    updateLiveDurationWarning();
  });
  on("live-custom-duration", "input", updateLiveDurationWarning);
  fileInput.onchange = () => { uploadCookieFiles(fileInput.files); fileInput.value = ""; };
  const setDrag = (onDrag, e) => { e?.preventDefault(); dz.classList.toggle("dragover", onDrag); };
  on(dz, "dragover", (e) => setDrag(true, e));
  on(dz, "dragleave", () => setDrag(false));
  on(dz, "drop", (e) => { setDrag(false, e); uploadCookieFiles(e.dataTransfer.files); });
  updateOptionToggles();
  updateLiveDurationWarning();
}

function boot() {
  $$("[data-icon]").forEach((node) => node.prepend(...node.dataset.icon.split(",").map(makeIcon)));
  $$("[data-seg]").forEach((node) => node.replaceChildren(...SEG_GROUPS[node.dataset.seg].map(
    ([val, label, active]) => h("button.seg-btn", { class: active && "active", dataset: { [node.dataset.seg]: val } }, label),
  )));
  $$(".field-compact input").forEach((inp) => Object.entries(TIME_INPUT_ATTRS).forEach(([k, v]) => {
    if (k !== "autocorrect" && k in inp) inp[k] = v; else inp.setAttribute(k, String(v));
  }));
  Object.entries(STATIC_SELECTS).forEach(([id, opts]) =>
    $(id).replaceChildren(...opts.map(([value, label]) => h("option", { value }, label))));
  renderCookieGuideAddons();
  setResolutionOptions(null, null);
  setupEventListeners();
  fetchJson("/api/settings").then(applySettings);
  fetchJson("/api/cookies").then(applyCookies);
  connectSSE();
}

boot();
