const $ = (id) => document.getElementById(id);
const $$ = (sel, root = document) => root.querySelectorAll(sel);
const setHidden = (target, hide) => (typeof target === "string" ? $(target) : target)?.classList.toggle("hidden", Boolean(hide));
const onClickAll = (sel, fn) => $$(sel).forEach((node) => { node.onclick = () => fn(node); });
const setActiveBtn = (sel, key, value, root = document) => $$(sel, root).forEach((btn) => btn.classList.toggle("active", btn.dataset[key] === value));

function setTextOrHide(target, text) {
    const node = typeof target === "string" ? $(target) : target;
    node.textContent = text || "";
    setHidden(node, !text);
}

function el(tag, clsOrProps, ...children) {
    const node = document.createElement(tag);
    const props = typeof clsOrProps === "string" ? { className: clsOrProps } : clsOrProps;
    for (const child of children.flat()) {
        if (child != null && child !== false) node.append(child);
    }
    for (const [key, val] of Object.entries(props || {})) {
        if (val == null) continue;
        if (key === "dataset") Object.assign(node.dataset, val);
        else if (key === "style") Object.assign(node.style, val);
        else if (key === "attrs") Object.entries(val).forEach(([k, v]) => node.setAttribute(k, v));
        else if (key in node) node[key] = val;
        else node.setAttribute(key, String(val));
    }
    return node;
}

const makeBtn = (className, text, onclick, extra = {}) => el("button", { type: "button", className, onclick, ...extra }, text);
const smBtn = (variant, text, onclick, extra = {}) => makeBtn(`btn btn-sm ${variant}`, text, onclick, extra);
const dlLink = (variant, href, text, extra = {}) => el("a", { className: `btn btn-sm ${variant}`, href, ...extra }, text);
const makeBadge = (text, variant = "") => el("span", variant ? `badge ${variant}` : "badge", text);
const clamp = (val, min, max) => Math.max(min, Math.min(max, val));
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

const DEFAULT_RESOLUTIONS = [
    [2160, "2160p (4K)"], [1440, "1440p (2K)"], [1080, "1080p"],
    [720, "720p"], [480, "480p"], [360, "360p"],
].map(([height, label]) => ({ height, label }));
const STATIC_SELECTS = {
    "container-select": [["best", "Auto (Best)"], ["mp4", "MP4"], ["mkv", "MKV"], ["webm", "WebM"]],
    "transcode-select": [["none", "Original"], ["balanced", "HEVC Balanced (≤1080p)"], ["compact", "HEVC Compact (≤720p)"]],
    "audio-format-select": [["opus", "Opus"], ["mp3", "MP3"], ["m4a", "M4A"]],
    "live-duration-select": [
        ["", "Until stopped"], ["900", "15 minutes"], ["1800", "30 minutes"],
        ["3600", "1 hour"], ["7200", "2 hours"], ["custom", "Custom…"],
    ],
};
const DRAWERS = { clip: ["toggle-clip-btn", "clip-drawer"], live: ["toggle-live-btn", "live-drawer"] };
const CLEARABLE_STATUSES = new Set(["downloaded", "cancelled", "failed"]);
const STATUS_RANK = {
    recording: 0, downloading: 0, transcoding: 0, processing: 0, starting: 0,
    queued: 1, ready: 2, cancelled: 3, failed: 3, downloaded: 4,
};
const isProgressStatus = (status) => STATUS_RANK[status] === 0;
const isActiveStatus = (status) => STATUS_RANK[status] <= 1;
const statusRank = (status) => STATUS_RANK[status] ?? 5;
const PLAYLIST_PATH_RE = /\/(playlist|playlists|sets|album|showcase|collection)(\/|$)/;
const SVG_AUDIO = '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>';
const SVG_VIDEO = '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.8"><polygon points="5 3 19 12 5 21 5 3"/></svg>';
const TRANSCODE_OPTIONS = [
    ["Balanced (HEVC + Opus)", "Max 1080p · CRF 24 · 128k Opus (from original)", "balanced"],
    ["Compact (HEVC + Opus)", "Max 720p · CRF 29 · 64k Opus (from original)", "compact"],
];
const COOKIE_GUIDE_ADDONS = [
    ["/static/icons/chrome.svg", "Chrome / Brave / Edge / Vivaldi / Opera", [
        ["Primary", "choice-primary", "Get cookies.txt LOCALLY", "https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc", "by kairi003 &middot; MIT &middot; saves <code>.txt</code> directly"],
        ["Backup", "choice-backup", "Cookie-Editor", "https://chromewebstore.google.com/detail/cookie-editor/hlkenndednhfkekhgcdicdfddnkalmdm", "by Moustachauve &middot; GPLv3 &middot; Export &rarr; Netscape (copies to clipboard; use <em>paste text</em> above)"],
    ]],
    ["/static/icons/firefox.svg", "Firefox / LibreWolf / Zen", [
        ["Primary", "choice-primary", "cookies.txt", "https://addons.mozilla.org/firefox/addon/cookies-txt/", "by Lennon Hill &middot; GPLv3 &middot; supports Containers (Download or Copy)"],
        ["Backup", "choice-backup", "Get cookies.txt LOCALLY", "https://addons.mozilla.org/firefox/addon/get-cookies-txt-locally/", "by kairi003 &middot; MIT &middot; saves <code>.txt</code> directly"],
    ]],
    ["/static/icons/safari.svg", "Safari (macOS / iOS)", [
        ["Primary", "choice-primary", "Cookie-Editor", "https://apps.apple.com/app/id6446215341", "by Moustachauve &middot; GPLv3 &middot; free on App Store &middot; Export &rarr; Netscape (copies to clipboard; use <em>paste text</em> above)"],
        ["Backup", "choice-backup", "yt-dlp CLI", "cli", "direct extraction via <code>--cookies-from-browser safari</code> (macOS Full Disk Access required)"],
    ]],
];

const state = {
    mode: "video", liveStart: "now", liveAutoActivated: false, playlistScope: "single",
    probeData: null, probeAbort: null, probePromise: null, probeDebounce: null, lastProbedUrl: "",
    jobs: new Map(), playlists: new Map(), collapsedPlaylists: new Set(), clipDrafts: new Map(),
    openTranscodeMenuId: null, openClipCardId: null, pendingQueueRender: false, isSubmitting: false, lastQueueSig: "",
    settings: { ytdlp_channel: "stable", max_live_duration_seconds: 14400 },
    cookies: { shared: [], private: [] },
    eventSource: null, sseFallbackTimer: null,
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

const fetchJson = (url) => requestJson(url, { cache: "no-store" })
    .then(({ ok, data }) => (ok ? data : null))
    .catch(() => null);

async function apiJson(url, method, body = null, fallbackError = "Action failed.") {
    const { ok, data } = await requestJson(url, { method, body })
        .catch(() => ({ ok: false, data: { detail: "Network error performing action." } }));
    if (ok) return data;
    showToast(data.detail || fallbackError);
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
    return `${(bytes / 1024 ** idx).toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
}

function formatDuration(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "";
    const [h, m, s] = splitHms(Math.round(seconds));
    return h > 0 ? `${h}:${pad2(m)}:${pad2(s)}` : `${m}:${pad2(s)}`;
}

function formatClipInputTime(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "";
    const rounded = Math.round(seconds);
    if (Math.abs(seconds - rounded) < 1e-3) return formatDuration(rounded);
    const whole = Math.floor(seconds);
    return `${formatDuration(whole)}${(seconds - whole).toFixed(2).replace(/^0/, "").replace(/0+$/, "")}`;
}

function formatEta(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "";
    const [h, m, s] = splitHms(Math.round(seconds));
    return h > 0 ? `${h}h ${m}m` : m > 0 ? `${m}m ${s}s` : `${s}s`;
}

function formatDurationLimit(seconds) {
    const [h, m, s] = splitHms(Math.max(0, Math.round(Number(seconds))));
    if (s === 0) return h > 0 ? (m === 0 ? plural(h, "hour") : `${h}h ${m}m`) : plural(m, "minute");
    return h > 0 ? `${h}h ${m}m ${s}s` : m > 0 ? `${m}m ${s}s` : `${s}s`;
}

function parseTimestampClient(raw) {
    const text = (raw || "").trim();
    if (!text) return { ok: true, value: null };
    const match = /^(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)$|^(\d+(?:\.\d+)?)$/.exec(text);
    if (!match) return { ok: false, value: null };
    if (match[4] !== undefined) return { ok: true, value: Number(match[4]) };
    const [h, mins, secs] = [Number(match[1] || 0), Number(match[2]), Number(match[3])];
    return mins < 60 && secs < 60 ? { ok: true, value: h * 3600 + mins * 60 + secs } : { ok: false, value: null };
}

function parseDurationInputSeconds(text) {
    const clean = (text || "").trim();
    if (!clean) return null;
    if (/^\d+$/.test(clean)) return Number(clean) * 60;
    const match = /^(?:(\d+):)?(\d+):(\d+)$/.exec(clean);
    if (!match) return null;
    const [h, mins, secs] = [Number(match[1] || 0), Number(match[2]), Number(match[3])];
    return secs < 60 && (match[1] === undefined || mins < 60) ? h * 3600 + mins * 60 + secs : null;
}

function getClipExpandState(job, startRaw, endRaw) {
    if (!isClipJob(job)) return { isClipSource: false, needsRedownload: false, srcRange: "", reqRange: "" };
    const srcStart = Number(job.clip_start || 0);
    const srcEnd = job.clip_end != null ? Number(job.clip_end) : null;
    const srcRange = formatClipRange(srcStart, srcEnd);
    const [startParsed, endParsed] = [parseTimestampClient(startRaw), parseTimestampClient(endRaw)];
    const effStart = startParsed.value ?? 0;
    const endSec = endParsed.value;
    if (!startParsed.ok || !endParsed.ok || (startParsed.value == null && endSec == null) || (endSec != null && endSec <= effStart)) {
        return { isClipSource: true, needsRedownload: false, srcRange, reqRange: "" };
    }
    const needsRedownload = effStart < srcStart - 1e-3 || (srcEnd != null && (endSec == null || endSec > srcEnd + 1e-3));
    return { isClipSource: true, needsRedownload, srcRange, reqRange: formatClipRange(effStart, endSec) };
}

function computeClipGeometry(clipStart, clipEnd, duration) {
    if (!Number.isFinite(duration) || duration <= 0 || (clipStart == null && clipEnd == null)) return null;
    const start = clamp(Number(clipStart || 0), 0, duration);
    const end = clipEnd != null ? clamp(Number(clipEnd), start, duration) : duration;
    const clipDur = Math.max(0, end - start);
    const ratio = clamp(clipDur / duration, 0, 1);
    const pctNum = ratio * 100;
    const winWidth = clamp(pctNum, 6, 100);
    const winLeft = clamp((start / duration) * 100, 0, 100 - winWidth);
    return { start, end, clipDur, ratio, winLeft, winWidth, pctText: pctNum <= 0 ? "0%" : pctNum < 1 ? "<1%" : `${Math.round(pctNum)}%` };
}

function parseHttpUrl(value) {
    try {
        const parsed = new URL(value.trim());
        return (parsed.protocol === "http:" || parsed.protocol === "https:") && parsed.hostname ? parsed : null;
    } catch {
        return null;
    }
}

const isValidUrl = (value) => Boolean(parseHttpUrl(value));
const checkUrl = (value, fn) => {
    const parsed = parseHttpUrl(value);
    return Boolean(parsed && fn(parsed, PLAYLIST_PATH_RE.test(parsed.pathname.toLowerCase())));
};
const looksLikePlaylistUrl = (value) => checkUrl(value, (url, isPath) => isPath || url.searchParams.get("list"));
const isPurePlaylistUrl = (value) => checkUrl(
    value,
    (url, isPath) => isPath || (url.searchParams.has("list") && !url.searchParams.has("v") && url.hostname.toLowerCase() !== "youtu.be"),
);

function showToast(message) {
    const toast = el("div", "toast", message);
    $("toast-container").append(toast);
    setTimeout(() => toast.remove(), 3500);
}

function bindThumbFallback(imgEl, placeholderEl, rawUrl) {
    const showImg = (visible) => {
        setHidden(imgEl, !visible);
        setHidden(placeholderEl, visible);
    };
    if (!rawUrl) return showImg(false);
    let triedProxy = false;
    imgEl.onload = () => showImg(true);
    imgEl.onerror = () => {
        if (triedProxy) return showImg(false);
        triedProxy = true;
        imgEl.src = `/api/thumbnail?url=${encodeURIComponent(rawUrl)}`;
    };
    imgEl.src = rawUrl;
}

async function copyText(text) {
    try {
        if (navigator.clipboard && window.isSecureContext) {
            await navigator.clipboard.writeText(text);
            return true;
        }
    } catch {}
    try {
        const ta = el("textarea", { value: text, readOnly: true, style: { position: "fixed", opacity: "0" } });
        document.body.append(ta);
        ta.select();
        const ok = document.execCommand("copy");
        ta.remove();
        return ok;
    } catch {
        return false;
    }
}

function getSelectedProbeEstimatedBytes() {
    const single = state.probeData?.single;
    if (!single || isPlaylistActive()) return null;
    if (state.mode === "audio") return single.best_audio_size || null;
    const resVal = $("resolution-select")?.value || "best";
    if (resVal === "best") return single.best_video_size || null;
    return (single.resolutions || []).find((r) => r.height === Number(resVal))?.estimated_size || null;
}

function buildClipTimelineEl({ leftPct, widthPct, fillEl, leftText = null, summaryText, rightText = null, trackTitle = "", isTranscoding = false }) {
    const win = el("div", {
        className: `clip-timeline-window${isTranscoding ? " transcoding" : ""}`,
        style: { left: `${leftPct}%`, width: `${widthPct}%` },
    }, fillEl);
    return el("div", "clip-timeline-wrap",
        el("div", { className: "progress-track clip-timeline-track", title: trackTitle || null }, win),
        el("div", "clip-timeline-labels",
            leftText != null && el("span", null, leftText),
            el("span", "clip-timeline-summary", summaryText),
            rightText != null && el("span", null, rightText),
        ),
    );
}

function renderPreDownloadClipTimeline() {
    const container = $("clip-preview-timeline");
    if (!container) return;
    const clipOpen = $("toggle-clip-btn")?.classList.contains("active");
    const single = !isPlaylistActive() ? state.probeData?.single : null;
    const dur = single?.duration;
    const hideTimeline = () => {
        setHidden(container, true);
        container.replaceChildren();
    };
    if (!clipOpen || !Number.isFinite(dur) || dur <= 0 || single?.is_live) return hideTimeline();
    const showWarn = (msg) => {
        setHidden(container, false);
        container.replaceChildren(el("div", "clip-timeline-labels", el("span", "clip-timeline-summary warn", msg)));
    };
    const [startParsed, endParsed] = ["clip-start", "clip-end"].map((id) => parseTimestampClient($(id).value));
    if (!startParsed.ok || !endParsed.ok) return showWarn("Enter timestamps as MM:SS, HH:MM:SS, or seconds");
    const [startVal, endVal] = [startParsed.value, endParsed.value];
    if (startVal != null && endVal != null && endVal <= startVal) return showWarn("End time must be greater than start time");
    if (startVal != null && startVal >= dur) return showWarn(`Start time exceeds video length (${formatDuration(dur)})`);
    const geom = computeClipGeometry(startVal ?? 0, endVal ?? dur, dur);
    if (!geom) return hideTimeline();

    const isPartial = startVal != null || endVal != null;
    const fullBytes = getSelectedProbeEstimatedBytes();
    const estClipBytes = fullBytes && geom.ratio > 0 ? Math.round(fullBytes * geom.ratio) : null;
    let summary = isPartial
        ? `Partial clip: ${formatClipRange(geom.start, geom.end)} (${geom.pctText} of ${formatDuration(dur)})`
        : `Full video (${formatDuration(dur)}) — set Start or End to download only a clip`;
    if (isPartial && estClipBytes && fullBytes) summary += ` · ~${formatBytes(estClipBytes)} of ~${formatBytes(fullBytes)}`;
    setHidden(container, false);
    container.replaceChildren(buildClipTimelineEl({
        leftPct: geom.winLeft, widthPct: geom.winWidth, fillEl: el("div", "clip-preview-window-fill"),
        leftText: "0:00", summaryText: summary, rightText: formatDuration(dur),
    }));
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
    const options = [
        el("option", { value: "best" }, bestVideoSize ? `Best (~${formatBytes(bestVideoSize)})` : "Best available"),
        ...(resolutions?.length ? resolutions : DEFAULT_RESOLUTIONS).map((r) => el(
            "option", { value: String(r.height) },
            [r.label || `${r.height}p`, r.fps > 30 && `${r.fps}fps`, r.estimated_size && `(~${formatBytes(r.estimated_size)})`].filter(Boolean).join(" "),
        )),
    ];
    select.replaceChildren(...options);
    select.value = options.some((o) => o.value === prev) ? prev : "best";
}

function setDrawerOpen(kind, open) {
    const [btnId, drawerId] = DRAWERS[kind];
    $(btnId).classList.toggle("active", open);
    setHidden(drawerId, !open);
}

function setLiveStart(value) {
    state.liveStart = value;
    setActiveBtn("[data-live-start]", "liveStart", value);
}

const isPlaylistActive = () => Boolean(
    state.probeData?.playlist && (state.probeData.type === "playlist" || (state.probeData.type === "video_in_playlist" && state.playlistScope === "playlist")),
);
const isLiveSelected = () => Boolean(
    (state.probeData?.single && !isPlaylistActive() && state.probeData.single.is_live) || $("toggle-live-btn").classList.contains("active"),
);
const getMaxLiveDurationSeconds = () => {
    const val = Number(state.settings?.max_live_duration_seconds);
    return Number.isFinite(val) && val > 0 ? val : null;
};

function getRequestedLiveDuration() {
    const choice = $("live-duration-select")?.value || "";
    const isCustom = choice === "custom";
    const numChoice = Number(choice);
    const seconds = isCustom
        ? parseDurationInputSeconds($("live-custom-duration")?.value || "")
        : (choice && Number.isFinite(numChoice) && numChoice > 0 ? numChoice : null);
    return { choice, isCustom, seconds };
}

function syncFormControls() {
    updateOptionToggles();
    updateSubmitLabel();
    renderPreDownloadClipTimeline();
    updateLiveDurationWarning();
}

function resetProbeUI() {
    clearTimeout(state.probeDebounce);
    state.probeAbort?.abort();
    Object.assign(state, { probeAbort: null, probePromise: null, probeData: null, lastProbedUrl: "", playlistScope: "single" });
    if (state.liveAutoActivated) {
        state.liveAutoActivated = false;
        setDrawerOpen("live", false);
    }
    ["probe-loading", "probe-error", "probe-preview", "playlist-scope-bar", "playlist-entries-wrap", "preview-live-badge", "preview-duration-badge"]
        .forEach((id) => setHidden(id, true));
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
    const [clipBtn, liveBtn] = ["toggle-clip-btn", "toggle-live-btn"].map($);
    if (!clipBtn || !liveBtn) return;
    const playlistActive = isPlaylistActive();
    const liveSelected = !playlistActive && isLiveSelected();
    const clipDisabled = playlistActive || liveSelected;
    clipBtn.disabled = clipDisabled;
    if (clipDisabled) setDrawerOpen("clip", false);
    clipBtn.title = playlistActive
        ? "Clip / Trim is unavailable for full playlists"
        : liveSelected
            ? "Clip / Trim is unavailable for livestreams (clip after Stop & Save instead)"
            : "Download only a time range of the video";
    liveBtn.disabled = playlistActive;
    if (playlistActive) setDrawerOpen("live", false);
    liveBtn.title = playlistActive ? "Live options are unavailable for full playlists" : "Livestream recording options";
}

function updateLiveDurationWarning() {
    const warnEl = $("live-duration-warning");
    const inputEl = $("live-custom-duration");
    if (!warnEl || !$("live-duration-select")) return;
    const maxLimit = getMaxLiveDurationSeconds();
    if (inputEl) {
        inputEl.title = maxLimit
            ? `HH:MM:SS, MM:SS, or minutes (server max: ${formatDurationLimit(maxLimit)})`
            : "HH:MM:SS, MM:SS, or minutes";
    }
    const { choice, isCustom, seconds } = getRequestedLiveDuration();
    const exceeds = Boolean(maxLimit && seconds && seconds > maxLimit);
    inputEl?.classList.toggle("input-warn", isCustom && exceeds);
    const limitTail = maxLimit
        ? `server limit of ${formatDurationLimit(maxLimit)} (MAX_LIVE_DURATION_SECONDS) — recording will automatically stop and save at ${formatDuration(maxLimit)}.`
        : "";
    setTextOrHide(
        warnEl,
        exceeds ? `Duration (${formatDurationLimit(seconds)}) exceeds the ${limitTail}` : (!choice && maxLimit ? `Capped by the ${limitTail}` : ""),
    );
}

function getSelectedPlaylistEntries() {
    if (!state.probeData?.playlist) return [];
    const indices = new Set([...$$(".playlist-entry-checkbox:checked")].map((cb) => Number(cb.dataset.index)));
    return state.probeData.playlist.entries.filter((entry) => indices.has(entry.index));
}

function updatePlaylistSelectionSummary() {
    const total = state.probeData?.playlist?.entries?.length || 0;
    $("playlist-selected-summary").textContent = `${getSelectedPlaylistEntries().length} of ${total} videos selected`;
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

    const [thumbEl, phEl, durBadge, liveBadge] = ["preview-thumb", "preview-thumb-placeholder", "preview-duration-badge", "preview-live-badge"].map($);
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
        bindThumbFallback(thumbEl, phEl, item.thumbnail);
        setResolutionOptions(showingPlaylist ? null : item.resolutions, showingPlaylist ? null : item.best_video_size);
        setHidden(liveBadge, !isLive);
        setTextOrHide(durBadge, showingPlaylist ? `${item.count} items` : (!isLive && item.duration ? formatDuration(item.duration) : ""));
        if (showingPlaylist) {
            state.liveAutoActivated = false;
            ["clip", "live"].forEach((kind) => setDrawerOpen(kind, false));
            $("playlist-entries-list").replaceChildren(...item.entries.map((entry) => el("label", "playlist-entry-row",
                el("input", {
                    type: "checkbox", className: "playlist-entry-checkbox", checked: true,
                    dataset: { index: String(entry.index) }, onchange: updatePlaylistSelectionSummary,
                }),
                el("span", "playlist-entry-dur", `${entry.index}.`),
                el("span", "playlist-entry-title", entry.title || entry.url),
                entry.duration ? el("span", "playlist-entry-dur", formatDuration(entry.duration)) : null,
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

function formatTelemetryText(job) {
    const isClip = isClipJob(job);
    const [dl, tot] = [formatBytes(job.downloaded_bytes), formatBytes(job.total_bytes)];
    const speed = job.speed && `${formatBytes(job.speed)}/s`;
    const eta = Number.isFinite(job.eta) && `ETA ${formatEta(job.eta)}`;
    const fileTail = [job.final_size && formatBytes(job.final_size), job.filename];
    const byStatus = {
        queued: () => ["Queued — waiting for available slot"],
        starting: () => [job.status_detail || "Fetching media stream…"],
        processing: () => ["Finalizing / merging media with ffmpeg…"],
        ready: () => ["Ready to download", ...fileTail],
        downloaded: () => {
            const ttlSecs = Number(state.settings.ready_ttl_seconds);
            const ttlLabel = formatDurationLimit(Number.isFinite(ttlSecs) && ttlSecs > 0 ? ttlSecs : 1800);
            return [`Saved — kept on server for ${ttlLabel} or until dismissed`, ...fileTail];
        },
        cancelled: () => [job.resumable
            ? "Partial file kept on server — click Resume to continue, or Dismiss to delete"
            : (job.from_live ? "Cancelled — click Dismiss" : "Cancelled — click Restart or Dismiss")],
        downloading: () => {
            const sizeText = isClip && dl && tot
                ? `${dl} / ~${tot} est.${job.full_video_bytes > job.total_bytes ? ` (full ~${formatBytes(job.full_video_bytes)})` : ""}`
                : (dl && tot ? `${dl} / ${tot}` : dl);
            return [Number.isFinite(job.progress) && `${isClip ? "Clip " : ""}${job.progress.toFixed(1)}%`, sizeText, speed, eta];
        },
        recording: () => [
            "Recording livestream", Number.isFinite(job.elapsed_recording) && formatDuration(job.elapsed_recording),
            job.downloaded_bytes > 0 && dl, speed, job.max_duration_seconds && `cap ${formatDuration(job.max_duration_seconds)}`,
        ],
        transcoding: () => [
            `Transcoding (${job.transcode_preset === "compact" ? "HEVC Compact" : "HEVC Balanced"})`,
            Number.isFinite(job.progress) && `${job.progress.toFixed(1)}%`, job.transcode_speed, eta,
        ],
    };
    return (byStatus[job.status]?.() || []).filter(Boolean).join(" · ");
}

function applyProgressBar(fill, progress) {
    const hasProgress = Number.isFinite(progress);
    fill.classList.toggle("indeterminate", !hasProgress);
    fill.style.width = hasProgress ? `${clamp(progress, 0, 100)}%` : "";
}

function patchProgressInPlace(job) {
    const card = document.querySelector(`.job-card[data-job-id="${CSS.escape(job.id)}"]`);
    if (!card) return false;
    const durKey = job.duration ? String(Math.round(job.duration)) : "";
    if (
        card.dataset.status !== job.status || card.dataset.title !== (job.title || job.url) ||
        card.dataset.thumb !== (job.thumbnail || "") || card.dataset.duration !== durKey ||
        !isProgressStatus(job.status)
    ) return false;
    const fill = card.querySelector(".progress-fill");
    if (fill && (job.status === "downloading" || job.status === "transcoding")) applyProgressBar(fill, job.progress);
    const tel = card.querySelector(".job-telemetry");
    if (tel) tel.textContent = formatTelemetryText(job);
    return true;
}

function buildJobProgress(job) {
    if (!isActiveStatus(job.status)) return null;
    const fill = el("div", "progress-fill");
    if (job.status === "recording" || job.status === "processing") {
        fill.classList.add(job.status);
    } else if (job.status === "downloading" || job.status === "transcoding") {
        if (job.status === "transcoding") fill.classList.add("transcoding");
        applyProgressBar(fill, job.progress);
    } else {
        fill.classList.add("indeterminate");
    }
    if (job.is_live || !isClipJob(job)) return el("div", "progress-track", fill);

    const clipTotalDur = job.source_duration || job.duration;
    const clipGeom = computeClipGeometry(job.clip_start, job.clip_end, clipTotalDur);
    if (!clipGeom) {
        return buildClipTimelineEl({
            leftPct: 20, widthPct: 60, fillEl: fill, isTranscoding: job.status === "transcoding",
            summaryText: `Partial clip: ${formatClipRange(job.clip_start, job.clip_end)} (not downloading full video)`,
        });
    }
    const range = formatClipRange(clipGeom.start, clipGeom.end);
    const totalStr = formatDuration(clipTotalDur);
    return buildClipTimelineEl({
        leftPct: clipGeom.winLeft, widthPct: clipGeom.winWidth, fillEl: fill,
        leftText: "0:00", rightText: totalStr, isTranscoding: job.status === "transcoding",
        summaryText: `Partial clip: ${range} (${clipGeom.pctText} of ${totalStr})`,
        trackTitle: `Downloading partial clip ${range} (${clipGeom.pctText} of ${totalStr} video)`,
    });
}

function buildJobActions(job) {
    const buttons = [];
    const jobApi = (suffix, method = "POST", body = null) => apiJson(`/api/downloads/${job.id}${suffix}`, method, body);
    const cancelBtn = () => smBtn("btn-danger-soft", "Cancel", () => jobApi("/cancel"));

    if (job.status === "recording") {
        buttons.push(smBtn("btn-success", "Stop & Save", () => jobApi("/stop-save")), cancelBtn());
    } else if (isActiveStatus(job.status)) {
        buttons.push(cancelBtn());
    } else if (job.status === "ready" || job.status === "downloaded") {
        const isDownloaded = job.status === "downloaded";
        const fileUrl = `/api/downloads/${encodeURIComponent(job.id)}/file`;
        const sizeLabel = (base, size) => (size ? `${base} (${formatBytes(size)})` : base);
        const toggleCardMenu = (key, open) => (e) => {
            e.stopPropagation();
            if (key === "openClipCardId") state.openTranscodeMenuId = null;
            state[key] = open ? null : job.id;
            rerenderQueue();
        };
        buttons.push(dlLink(
            isDownloaded ? "btn-secondary" : "btn-success", fileUrl,
            sizeLabel(isDownloaded ? "Download again" : "Download", job.final_size),
            { download: job.filename || "" },
        ));
        if (job.has_original) {
            buttons.push(dlLink("btn-secondary", `${fileUrl}?variant=original`, sizeLabel("Original", job.original_size), {
                download: job.original_filename || "", title: "Download the untouched original file",
            }));
        }
        if (job.mode === "video") {
            const isLarge = !job.transcoded_preset && job.final_size >= (state.settings.transcode_recommend_mb || 250) * 1024 * 1024;
            const menuOpen = state.openTranscodeMenuId === job.id;
            const label = job.transcoded_preset ? "Re-transcode ▾" : (isLarge ? "Shrink (HEVC) ▾" : "Transcode ▾");
            const popover = menuOpen && el("div", { className: "transcode-popover", onclick: (e) => e.stopPropagation() },
                ...TRANSCODE_OPTIONS.map(([title, desc, preset]) => el("button", {
                    type: "button", className: "transcode-option",
                    onclick: () => {
                        state.openTranscodeMenuId = null;
                        rerenderQueue();
                        jobApi("/transcode", "POST", { preset });
                    },
                }, el("strong", null, title), el("span", null, desc))),
            );
            buttons.push(el("div", "transcode-menu-wrap", smBtn(isLarge ? "btn-transcode" : "btn-secondary", label, toggleCardMenu("openTranscodeMenuId", menuOpen)), popover));
        }
        const clipOpen = state.openClipCardId === job.id;
        buttons.push(
            smBtn(clipOpen ? "btn-primary" : "btn-secondary", clipOpen ? "Clip ▴" : "Clip", toggleCardMenu("openClipCardId", clipOpen), {
                title: isClipJob(job) ? "Trim this clip or expand timestamps to re-download a larger clip" : "Cut a clip from this downloaded file on the server",
            }),
            smBtn("btn-ghost", "Dismiss", () => {
                if (state.openClipCardId === job.id) state.openClipCardId = null;
                state.clipDrafts.delete(job.id);
                jobApi("", "DELETE");
            }, { title: "Remove from queue and delete files (including original) from server" }),
        );
    } else if (job.status === "cancelled" || job.status === "failed") {
        if (!job.from_live) {
            buttons.push(smBtn("btn-primary", job.resumable ? "Resume" : (job.status === "failed" ? "Retry" : "Restart"), () => jobApi("/resume")));
        }
        buttons.push(smBtn("btn-ghost", "Dismiss", () => jobApi("", "DELETE")));
    }
    return el("div", "job-actions", ...buttons);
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

    const hintEl = isClipSource ? el("div") : null;
    const goBtn = smBtn("btn-primary", "Create clip", null);
    const syncExpandHint = () => {
        const info = getClipExpandState(job, draft.start, draft.end);
        goBtn.textContent = info.isClipSource && info.needsRedownload && !job.from_live ? "Re-download clip" : "Create clip";
        if (!hintEl || !info.isClipSource) return;
        hintEl.className = info.needsRedownload ? "clip-drawer-hint redownload" : "clip-drawer-hint";
        hintEl.textContent = !info.needsRedownload
            ? `Original video timestamps (this clip covers ${info.srcRange}). Expand either bound to re-download a larger clip.`
            : job.from_live
                ? `Extends beyond this livestream clip (${info.srcRange}) — uses the full recording if still in queue.`
                : `Extends beyond this clip (${info.srcRange}) — will re-download ${info.reqRange} from source.`;
    };

    const makeTimeField = (labelText, placeholder, key) => el("label", "field-compact",
        el("span", null, labelText),
        el("input", {
            type: "text", placeholder, maxLength: 16, autocomplete: "off", spellcheck: false, value: draft[key],
            attrs: { autocorrect: "off", autocapitalize: "off" },
            oninput: (e) => {
                draft[key] = e.target.value;
                draft.error = "";
                syncExpandHint();
            },
        }),
    );

    syncExpandHint();
    goBtn.onclick = async () => {
        if (goBtn.disabled) return;
        goBtn.disabled = true;
        draft.error = "";
        const { ok, data } = await requestJson(`/api/downloads/${encodeURIComponent(job.id)}/clip`, {
            method: "POST",
            body: {
                clip_start: draft.start.trim() || null, clip_end: draft.end.trim() || null,
                exact_cut: Boolean(draft.exact), source_variant: draft.variant || "current",
            },
        }).catch(() => ({ ok: false, data: { detail: "Network error creating clip." } }));
        if (!ok) {
            draft.error = data.detail || "Could not create clip.";
            goBtn.disabled = false;
            return rerenderQueue();
        }
        state.openClipCardId = null;
        state.clipDrafts.delete(job.id);
        state.jobs.set(data.id, data);
        rerenderQueue();
        showToast(["queued", "starting", "downloading"].includes(data.status) ? "Re-downloading expanded clip…" : "Creating clip…");
    };

    const drawer = el("div", { className: "job-clip-drawer", dataset: { clipJobId: job.id }, onclick: (e) => e.stopPropagation() },
        el("div", "clip-drawer-row",
            makeTimeField("Start", "00:00", "start"),
            makeTimeField("End", fullDur ? formatDuration(fullDur) : "End", "end"),
            el("label", { className: "checkbox-inline", title: "Re-encodes clip for frame-accurate cuts (slower than instant stream copy)" },
                el("input", { type: "checkbox", checked: Boolean(draft.exact), onchange: (e) => { draft.exact = e.target.checked; } }),
                el("span", null, "Exact cut"),
            ),
            job.has_original && el("label", "inline-select",
                el("span", null, "Source"),
                el("select", { value: draft.variant || "current", onchange: (e) => { draft.variant = e.target.value; } },
                    el("option", { value: "current" }, "Transcoded"),
                    el("option", { value: "original" }, "Original"),
                ),
            ),
            goBtn,
            smBtn("btn-ghost", "Cancel", () => { state.openClipCardId = null; rerenderQueue(); }),
        ),
        hintEl,
        draft.error && el("div", "clip-drawer-error", draft.error),
    );
    drawer.addEventListener("focusout", () => setTimeout(() => {
        if (!isEditingQueueInput() && state.pendingQueueRender) renderQueue();
    }, 150));
    return drawer;
}

function createJobCard(job) {
    const img = el("img", { alt: "", referrerPolicy: "no-referrer", className: "hidden" });
    const ph = el("div", { className: "thumb-placeholder", innerHTML: job.mode === "audio" ? SVG_AUDIO : SVG_VIDEO });
    bindThumbFallback(img, ph, job.thumbnail);
    const thumbWrap = el("div", "job-thumb-wrap", img, ph,
        job.status === "recording"
            ? el("span", "thumb-badge live-badge", "REC")
            : job.duration ? el("span", "thumb-badge", formatDuration(job.duration)) : null,
    );
    const hasSavings = job.transcoded_preset && job.original_size && job.final_size && job.original_size > job.final_size;
    const savingsPct = hasSavings ? Math.round((1 - job.final_size / job.original_size) * 100) : 0;
    const badges = el("div", "job-badges",
        makeBadge(job.format_label, job.transcoded_preset ? "badge-transcode" : "badge-accent"),
        job.site_key && makeBadge(job.site_key),
        job.is_live && makeBadge(job.live_from_start ? "Livestream · DVR" : "Livestream", "badge-danger"),
        isClipJob(job) && makeBadge(`Clip ${formatClipRange(job.clip_start, job.clip_end)}${job.exact_cut ? " (exact)" : ""}`),
        job.status === "downloaded" && makeBadge("Downloaded ✓", "badge-success"),
        job.status === "cancelled" && makeBadge(job.resumable ? "Cancelled · Resumable" : "Cancelled", "badge-warn"),
        job.status === "failed" && makeBadge("Failed", "badge-danger"),
        hasSavings && makeBadge(`${formatBytes(job.original_size)} → ${formatBytes(job.final_size)} (-${savingsPct}%)`, "badge-success"),
    );
    const telText = formatTelemetryText(job);
    const errorBox = job.error && el("div", "error-box",
        el("div", null, job.error),
        job.error_details && job.error_details !== job.error && el("details", "error-details",
            el("summary", null, "Error details"), el("pre", null, job.error_details),
        ),
    );
    const titleText = job.title || job.url;
    const main = el("div", "job-main",
        el("div", { className: "job-title", title: titleText }, titleText),
        badges, buildJobProgress(job), telText && el("div", "job-telemetry", telText), errorBox,
        buildJobActions(job), buildJobClipDrawer(job),
    );
    return el("div", {
        className: `job-card status-${job.status}`,
        dataset: {
            jobId: job.id, status: job.status, title: titleText,
            thumb: job.thumbnail || "", duration: job.duration ? String(Math.round(job.duration)) : "",
        },
    }, thumbWrap, main);
}

function createPlaylistCard(group, jobs) {
    const readyCount = jobs.filter((j) => j.status === "ready").length;
    const activeCount = jobs.filter((j) => isActiveStatus(j.status)).length;
    const doneCount = jobs.filter((j) => j.status === "downloaded").length;
    const collapsed = state.collapsedPlaylists.has(group.id);
    const downloadableCount = readyCount + doneCount;
    const summaryText = [
        `${jobs.length} items`, readyCount && `${readyCount} ready`,
        activeCount && `${activeCount} active`, doneCount && `${doneCount} saved`,
    ].filter(Boolean).join(" · ");

    const header = el("div", "playlist-card-header",
        el("div", "playlist-card-title-row",
            makeBtn("playlist-collapse-btn", collapsed ? "▸" : "▾", () => {
                collapsed ? state.collapsedPlaylists.delete(group.id) : state.collapsedPlaylists.add(group.id);
                renderQueue();
            }),
            el("div", { className: "playlist-card-title", title: group.title }, group.title),
            makeBadge(summaryText),
        ),
        el("div", "playlist-card-actions",
            downloadableCount > 0 && dlLink(
                readyCount > 0 ? "btn-success" : "btn-secondary",
                `/api/playlists/${encodeURIComponent(group.id)}/zip`,
                `${readyCount > 0 ? "Download ZIP" : "Download ZIP again"} (${downloadableCount})`,
            ),
            activeCount > 0 && smBtn("btn-danger-soft", "Cancel all", () => apiJson(`/api/playlists/${group.id}/cancel`, "POST")),
            smBtn("btn-ghost", "Dismiss all", () => apiJson(`/api/playlists/${group.id}`, "DELETE")),
        ),
    );
    const itemsWrap = !collapsed && el("div", "playlist-card-items",
        ...[...jobs].sort((a, b) => (a.playlist_index || 0) - (b.playlist_index || 0)).map(createJobCard),
    );
    return el("div", { className: "playlist-card", dataset: { groupId: group.id } }, header, itemsWrap);
}

function isEditingQueueInput() {
    const drawer = document.activeElement?.closest?.(".job-clip-drawer");
    return Boolean(drawer && $("queue-list")?.contains(drawer) && state.jobs.has(drawer.dataset.clipJobId));
}

function queueSignature(jobsMap, playlistsMap) {
    const jobs = [...jobsMap.values()].sort((a, b) => a.id.localeCompare(b.id)).map((j) => [
        j.id, j.status, j.status_detail || "", j.title || "", j.thumbnail || "",
        j.duration || 0, j.source_duration || 0, j.from_live ? 1 : 0, j.progress ?? "", j.downloaded_bytes || 0, j.total_bytes || 0,
        j.full_video_bytes || 0, j.speed || 0, j.eta ?? "", j.final_size || 0,
        j.original_size || 0, j.filename || "", j.has_original ? 1 : 0,
        j.transcoded_preset || "", j.transcode_speed || "", j.resumable ? 1 : 0,
        j.error || "", j.playlist_group_id || "", j.clip_start ?? "", j.clip_end ?? "",
    ]);
    const pls = [...playlistsMap.values()].sort((a, b) => a.id.localeCompare(b.id)).map((p) => [p.id, p.title || ""]);
    return JSON.stringify([jobs, pls]);
}

function renderQueue({ force = false } = {}) {
    const listEl = $("queue-list");
    const allJobs = [...state.jobs.values()];
    $("queue-count").textContent = String(allJobs.length);
    setHidden("empty-queue", allJobs.length > 0);
    setHidden("clear-finished-btn", !allJobs.some((j) => CLEARABLE_STATUSES.has(j.status)));
    state.lastQueueSig = queueSignature(state.jobs, state.playlists);

    // Keep DOM intact while typing in a clip drawer (prevents closing mobile keyboards)
    if (!force && isEditingQueueInput()) {
        state.pendingQueueRender = true;
        allJobs.forEach(patchProgressInPlace);
        return;
    }
    state.pendingQueueRender = false;
    if (!allJobs.length) return listEl.replaceChildren();

    const byGroup = new Map();
    const standalone = [];
    for (const job of allJobs) {
        const gid = job.playlist_group_id;
        if (gid && state.playlists.has(gid)) {
            byGroup.has(gid) ? byGroup.get(gid).push(job) : byGroup.set(gid, [job]);
        } else {
            standalone.push(job);
        }
    }
    const items = [
        ...standalone.map((job) => ({ createdAt: job.created_at, rank: statusRank(job.status), render: () => createJobCard(job) })),
        ...[...byGroup.entries()].map(([gid, jobs]) => {
            const group = state.playlists.get(gid);
            const rank = Math.min(...jobs.map((j) => statusRank(j.status)));
            return { createdAt: group.created_at, rank, render: () => createPlaylistCard(group, jobs) };
        }),
    ].sort((a, b) => a.rank - b.rank || b.createdAt - a.createdAt);
    listEl.replaceChildren(...items.map((item) => item.render()));
}

function updateState(key, render, data, toastMsg = "") {
    if (!data) return;
    state[key] = data;
    render();
    if (toastMsg) showToast(toastMsg);
}
const applySettings = (data, toast = "") => updateState("settings", renderSettings, data, toast);
const applyCookies = (data, toast = "") => updateState("cookies", renderCookies, data, toast);

function renderSettings() {
    const s = state.settings;
    const dot = $("version-dot");
    dot.classList.toggle("updating", Boolean(s.updating));
    dot.classList.toggle("error", !s.updating && s.last_update_status === "error");
    $("version-text").textContent = s.updating
        ? `Updating (${s.ytdlp_channel})…`
        : s.ytdlp_version ? `${s.ytdlp_channel} · ${s.ytdlp_version}` : `yt-dlp (${s.ytdlp_channel})`;

    const locked = s.allow_settings_update === false;
    const disabled = Boolean(s.updating) || locked;
    const lockedTitle = locked ? "Locked by server configuration (ALLOW_SETTINGS_UPDATE=false)" : "";
    $$("#channel-segmented [data-channel]").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.channel === s.ytdlp_channel);
        btn.disabled = disabled;
        btn.title = lockedTitle;
    });
    $("set-version").textContent = s.ytdlp_version || "Unknown";
    $("set-cron").textContent = s.update_cron || "0 4 * * *";
    $("set-next-update").textContent = formatDateTime(s.next_update_at);
    $("set-last-update").textContent = s.last_update_at ? `${formatDateTime(s.last_update_at)} (${s.last_update_status})` : "Not run yet";
    setTextOrHide("set-update-msg", s.last_update_message);

    const updateBtn = $("update-ytdlp-now-btn");
    updateBtn.disabled = disabled;
    updateBtn.textContent = s.updating ? "Updating…" : (locked ? "Updates locked by server" : "Check / Update now");
    updateBtn.title = lockedTitle;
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

    const renderList = (containerId, items, emptyText) => {
        if (!items.length) return $(containerId).replaceChildren(el("div", "cookie-empty", emptyText));
        $(containerId).replaceChildren(...items.map((item) => {
            const cb = el("input", {
                type: "checkbox", checked: Boolean(item.enabled),
                onchange: async () => {
                    const next = cb.checked;
                    const data = await apiJson(`/api/cookies/${encodeURIComponent(item.id)}`, "PATCH", { enabled: next }, "Failed to update cookie setting.");
                    if (data) applyCookies(data);
                    else cb.checked = !next;
                },
            });
            const delBtn = !item.readonly && smBtn("btn-danger-soft", "Delete", async () => {
                const url = `/api/cookies/${encodeURIComponent(item.filename)}`;
                applyCookies(await apiJson(url, "DELETE", null, `Failed to delete ${item.filename}.`), `Deleted ${item.filename}`);
            });
            return el("div", "cookie-item",
                el("div", "cookie-item-info",
                    el("div", "cookie-item-name", `${item.filename} (${item.cookie_count} cookies)`),
                    el("div", "cookie-item-domains", ...item.domains.map((d) => makeBadge(d))),
                ),
                el("div", "cookie-item-actions",
                    el("label", { className: "switch", title: item.enabled ? "Enabled for your downloads" : "Disabled" }, cb, el("span", "switch-slider")),
                    delBtn,
                ),
            );
        }));
    };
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
    } catch (err) {
        setTextOrHide("cookie-error", err.message);
        return false;
    }
}

function inferCookieFilename(rawText) {
    for (const rawLine of rawText.split(/\r?\n/)) {
        const line = rawLine.trim();
        if (!line) continue;
        const isHttpOnly = line.startsWith("#HttpOnly_");
        if (line.startsWith("#") && !isHttpOnly) continue;
        const parts = (isHttpOnly ? line.slice("#HttpOnly_".length) : line).split("\t");
        if (parts.length !== 7) continue;
        const dom = parts[0].trim().toLowerCase().replace(/^\.+/, "").replace(/^www\./, "");
        if (dom) {
            const labels = dom.split(".");
            return `${labels.length >= 2 ? labels.slice(-2).join(".") : dom}.txt`;
        }
    }
    return "pasted_cookies.txt";
}

function renderCookieGuideAddons() {
    const container = $("guide-addons");
    if (!container) return;
    container.replaceChildren(...COOKIE_GUIDE_ADDONS.map(([icon, browser, choices]) => el("div", "guide-addon-card",
        el("div", { className: "browser-logo", attrs: { "aria-hidden": "true" } }, el("img", { src: icon, width: 26, height: 26, alt: "" })),
        el("div", "addon-card-body",
            el("div", "addon-browser-name", browser),
            ...choices.map(([tag, cls, label, target, meta]) => el("div", "addon-choice",
                el("span", `choice-tag ${cls}`, tag),
                target.startsWith("http")
                    ? el("a", { className: "guide-link", href: target, target: "_blank", rel: "noopener noreferrer" }, label)
                    : makeBtn("link-btn", label, null, { dataset: { jumpGuideTab: target } }),
                el("span", { className: "addon-meta", innerHTML: meta }),
            )),
        ),
    )));
}

function applyQueueSnapshot(snap, { forceIfEmpty = false } = {}) {
    const nextPlaylists = new Map((snap.playlists || []).map((pl) => [pl.id, pl]));
    const nextJobs = new Map((snap.jobs || []).map((job) => [job.id, job]));
    applySettings(snap.settings);
    const sig = queueSignature(nextJobs, nextPlaylists);
    state.playlists = nextPlaylists;
    state.jobs = nextJobs;
    if (sig !== state.lastQueueSig || (forceIfEmpty && $("queue-list").children.length === 0)) renderQueue();
}

function connectSSE() {
    state.eventSource?.close();
    const es = new EventSource("/api/events");
    state.eventSource = es;
    const onSse = (event, fn) => es.addEventListener(event, (e) => fn(JSON.parse(e.data)));

    const setSseFallback = (active) => {
        if (!active && state.sseFallbackTimer) {
            clearInterval(state.sseFallbackTimer);
            state.sseFallbackTimer = null;
        } else if (active && !state.sseFallbackTimer) {
            state.sseFallbackTimer = setInterval(() => fetchJson("/api/queue").then((snap) => snap && applyQueueSnapshot(snap)), 2000);
        }
    };
    es.onopen = () => { setHidden("sse-status", true); setSseFallback(false); };
    es.onerror = () => { setHidden("sse-status", false); setSseFallback(true); };
    onSse("snapshot", (data) => applyQueueSnapshot(data, { forceIfEmpty: true }));
    onSse("job_updated", (job) => {
        state.jobs.set(job.id, job);
        if (!patchProgressInPlace(job)) renderQueue();
    });
    onSse("job_removed", ({ id }) => {
        state.jobs.delete(id);
        state.clipDrafts.delete(id);
        if (state.openClipCardId === id) state.openClipCardId = null;
        if (state.openTranscodeMenuId === id) state.openTranscodeMenuId = null;
        renderQueue();
    });
    onSse("playlist_added", (pl) => { state.playlists.set(pl.id, pl); renderQueue(); });
    onSse("playlist_removed", ({ id }) => {
        state.playlists.delete(id);
        state.collapsedPlaylists.delete(id);
        renderQueue();
    });
    onSse("settings_updated", applySettings);
}

async function handleSubmit(e) {
    e.preventDefault();
    if (state.isSubmitting) return;
    const url = $("url-input").value.trim();
    if (!isValidUrl(url)) return;
    setTextOrHide("form-error", "");

    // Load playlist selector before downloading when user submits a playlist URL immediately
    if (!(state.probeData && state.lastProbedUrl === url) && looksLikePlaylistUrl(url)) {
        clearTimeout(state.probeDebounce);
        state.isSubmitting = true;
        $("submit-btn").disabled = true;
        $("submit-btn").textContent = "Loading playlist…";
        let data = null;
        try {
            data = await runProbe(url);
        } finally {
            state.isSubmitting = false;
            updateSubmitLabel();
        }
        if ($("url-input").value.trim() !== url) return;
        if (data && (data.type === "playlist" || data.type === "video_in_playlist")) {
            const previewEl = $("probe-preview");
            previewEl.classList.remove("highlight-pulse");
            void previewEl.offsetWidth;
            previewEl.classList.add("highlight-pulse");
            previewEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
            return showToast("Playlist loaded — choose your selection, then click Download");
        }
        if (!data && isPurePlaylistUrl(url)) {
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
        url, mode: state.mode,
        resolution: $("resolution-select").value, video_container: $("container-select").value,
        audio_format: $("audio-format-select").value,
        transcode_preset: state.mode === "video" ? $("transcode-select").value : "none",
        clip_start: clipActive ? $("clip-start").value.trim() || null : null,
        clip_end: clipActive ? $("clip-end").value.trim() || null : null,
        exact_cut: clipActive ? $("clip-exact").checked : false,
        is_live: liveActive, live_from_start: liveActive && state.liveStart === "dvr",
        max_duration_seconds: maxDurationSeconds,
        download_playlist: playlistActive,
        playlist_title: playlistActive ? state.probeData?.playlist?.title : null,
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
        const maxLiveLimit = getMaxLiveDurationSeconds();
        if (liveActive && maxDurationSeconds && maxLiveLimit && maxDurationSeconds > maxLiveLimit) {
            showToast(`Recording started — duration capped at server limit (${formatDurationLimit(maxLiveLimit)})`);
        }
        ["url-input", "clip-start", "clip-end", "live-duration-select", "live-custom-duration"].forEach((id) => { $(id).value = ""; });
        $("clip-exact").checked = false;
        ["clear-url-btn", "live-custom-wrap"].forEach((id) => setHidden(id, true));
        ["clip", "live"].forEach((kind) => setDrawerOpen(kind, false));
        setLiveStart("now");
        state.liveAutoActivated = false;
        resetProbeUI();
        $("url-input").focus();
        if (data.playlist) state.playlists.set(data.playlist.id, data.playlist);
        for (const job of data.jobs || []) state.jobs.set(job.id, job);
        renderQueue();
    } catch (err) {
        setTextOrHide("form-error", err.message);
    } finally {
        state.isSubmitting = false;
        updateSubmitLabel();
    }
}

function setupEventListeners() {
    setTheme(getTheme());
    const closeTranscodeMenu = () => {
        if (!state.openTranscodeMenuId) return;
        state.openTranscodeMenuId = null;
        renderQueue();
    };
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
            const select = $(id);
            if (saved?.[key] && [...select.options].some((o) => o.value === saved[key])) select.value = saved[key];
        }
    } catch {}

    const toggleOptionDrawer = (kind) => {
        const isLive = kind === "live";
        const btn = $(DRAWERS[kind][0]);
        if (btn.disabled) return;
        const active = !btn.classList.contains("active");
        setDrawerOpen(kind, active);
        if (active) setDrawerOpen(isLive ? "clip" : "live", false);
        state.liveAutoActivated = isLive
            ? Boolean(active && state.probeData?.single?.is_live && !isPlaylistActive())
            : (active ? false : state.liveAutoActivated);
        syncFormControls();
    };
    const setAllPlaylistChecks = (checked) => {
        $$(".playlist-entry-checkbox").forEach((cb) => { cb.checked = checked; });
        updatePlaylistSelectionSummary();
    };
    const [urlInput, dz, fileInput, pasteBox, pasteName, pasteInput, copyCliBtn] = [
        "url-input", "cookie-dropzone", "cookie-file-input", "cookie-paste-box",
        "cookie-paste-name", "cookie-paste-input", "copy-cli-cookie-btn",
    ].map($);
    const resetPasteBox = () => {
        setHidden(pasteBox, true);
        pasteInput.value = "";
        pasteName.value = "";
        setTextOrHide("cookie-error", "");
    };
    const openSettings = () => setHidden("settings-modal", false);

    Object.entries({
        "theme-toggle-btn": () => setTheme(getTheme() === "dark" ? "light" : "dark"),
        "open-settings-btn": openSettings,
        "version-pill": openSettings,
        "open-cookies-btn": () => { fetchJson("/api/cookies").then(applyCookies); setHidden("cookies-modal", false); },
        "clear-url-btn": () => {
            urlInput.value = "";
            scheduleProbe();
            urlInput.focus();
        },
        "toggle-clip-btn": () => toggleOptionDrawer("clip"),
        "toggle-live-btn": () => toggleOptionDrawer("live"),
        "playlist-select-all": () => setAllPlaylistChecks(true),
        "playlist-deselect-all": () => setAllPlaylistChecks(false),
        "clear-finished-btn": () => Promise.all(
            [...state.jobs.values()].filter((j) => CLEARABLE_STATUSES.has(j.status)).map((j) => apiJson(`/api/downloads/${j.id}`, "DELETE")),
        ),
        "update-ytdlp-now-btn": async () => {
            const data = await apiJson("/api/settings/update-now", "POST", null, "Failed to start yt-dlp update.");
            applySettings(data, "Checking for yt-dlp updates…");
        },
        "cookie-browse-btn": () => fileInput.click(),
        "cookie-paste-toggle-btn": () => {
            const willShow = pasteBox.classList.contains("hidden");
            setHidden(pasteBox, !willShow);
            setTextOrHide("cookie-error", "");
            if (willShow) pasteInput.focus();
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
            if (await copyText(text)) {
                copyCliBtn.textContent = "Copied!";
                setTimeout(() => { copyCliBtn.textContent = "Copy"; }, 1800);
            } else {
                showToast("Select and copy the command manually");
            }
        },
    }).forEach(([id, fn]) => { $(id).onclick = fn; });

    onClickAll("[data-theme-choice]", (btn) => setTheme(btn.dataset.themeChoice));
    onClickAll("[data-close]", (btn) => setHidden(btn.dataset.close, true));
    onClickAll("[data-mode]", (btn) => {
        applyMode(btn.dataset.mode);
        saveFormatPrefs();
        if (state.probeData) renderProbePreview();
    });
    onClickAll("[data-live-start]", (btn) => setLiveStart(btn.dataset.liveStart));
    onClickAll("[data-scope]", (btn) => { state.playlistScope = btn.dataset.scope; renderProbePreview(); });
    onClickAll("#channel-segmented [data-channel]", async (btn) => {
        const { channel } = btn.dataset;
        if (channel === state.settings.ytdlp_channel) return;
        const data = await apiJson("/api/settings", "PATCH", { ytdlp_channel: channel }, "Failed to switch yt-dlp channel.");
        applySettings(data, `Switching yt-dlp to ${channel}…`);
    });
    onClickAll("[data-guide-tab], [data-jump-guide-tab]", (btn) => {
        const target = btn.dataset.guideTab || btn.dataset.jumpGuideTab;
        $$("[data-guide-tab]").forEach((tab) => {
            const active = tab.dataset.guideTab === target;
            tab.classList.toggle("active", active);
            tab.setAttribute("aria-selected", String(active));
        });
        $$("[data-guide-panel]").forEach((panel) => setHidden(panel, panel.dataset.guidePanel !== target));
    });

    document.addEventListener("keydown", (e) => {
        if (e.key !== "Escape") return;
        ["settings-modal", "cookies-modal"].forEach((id) => setHidden(id, true));
        closeTranscodeMenu();
    });
    document.addEventListener("click", (e) => {
        if (e.target.classList?.contains("modal-backdrop")) setHidden(e.target, true);
        closeTranscodeMenu();
    });

    urlInput.addEventListener("input", () => scheduleProbe(false));
    urlInput.addEventListener("paste", () => setTimeout(() => scheduleProbe(true), 0));
    $("download-form").addEventListener("submit", handleSubmit);
    ["container-select", "audio-format-select"].forEach((id) => $(id).addEventListener("change", saveFormatPrefs));
    ["resolution-select", "clip-start", "clip-end"].forEach((id) => {
        $(id).addEventListener(id === "resolution-select" ? "change" : "input", renderPreDownloadClipTimeline);
    });
    $("live-duration-select").onchange = () => {
        const isCustom = $("live-duration-select").value === "custom";
        setHidden("live-custom-wrap", !isCustom);
        if (isCustom) $("live-custom-duration").focus();
        updateLiveDurationWarning();
    };
    $("live-custom-duration").addEventListener("input", updateLiveDurationWarning);
    fileInput.onchange = () => { uploadCookieFiles(fileInput.files); fileInput.value = ""; };
    const setDrag = (on, e) => { e?.preventDefault(); dz.classList.toggle("dragover", on); };
    dz.addEventListener("dragover", (e) => setDrag(true, e));
    dz.addEventListener("dragleave", () => setDrag(false));
    dz.addEventListener("drop", (e) => { setDrag(false, e); uploadCookieFiles(e.dataTransfer.files); });

    updateOptionToggles();
    updateLiveDurationWarning();
}

function boot() {
    Object.entries(STATIC_SELECTS).forEach(([id, opts]) => {
        $(id).replaceChildren(...opts.map(([value, label]) => el("option", { value }, label)));
    });
    renderCookieGuideAddons();
    setResolutionOptions(null, null);
    setupEventListeners();
    fetchJson("/api/settings").then(applySettings);
    fetchJson("/api/cookies").then(applyCookies);
    connectSSE();
}

boot();
