const $ = (id) => document.getElementById(id);

const DEFAULT_RESOLUTIONS = [
    { height: 2160, label: "2160p (4K)" },
    { height: 1440, label: "1440p (2K)" },
    { height: 1080, label: "1080p" },
    { height: 720, label: "720p" },
    { height: 480, label: "480p" },
    { height: 360, label: "360p" },
];

const state = {
    mode: "video",
    liveStart: "now",
    liveAutoActivated: false,
    playlistScope: "single",
    probeData: null,
    probeAbort: null,
    probePromise: null,
    probeDebounce: null,
    lastProbedUrl: "",
    jobs: new Map(),
    playlists: new Map(),
    collapsedPlaylists: new Set(),
    openTranscodeMenuId: null,
    openClipCardId: null,
    clipDrafts: new Map(),
    pendingQueueRender: false,
    lastQueueSig: "",
    settings: {
        ytdlp_channel: "stable",
        ytdlp_version: null,
        updating: false,
        update_cron: "0 4 * * *",
        next_update_at: null,
        last_update_at: null,
        last_update_status: "idle",
        last_update_message: null,
        transcode_recommend_mb: 250,
        max_live_duration_seconds: 14400,
        ready_ttl_seconds: 1800,
        cancelled_ttl_seconds: 3600,
    },
    cookies: { shared: [], private: [] },
    eventSource: null,
};

// ── Formatting Helpers ────────────────────────────────────────────────────

function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return "";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const idx = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
    const val = bytes / Math.pow(1024, idx);
    return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
}

function formatDuration(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "";
    const total = Math.round(seconds);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
    return `${m}:${String(s).padStart(2, "0")}`;
}

function formatClipInputTime(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "";
    const rounded = Math.round(seconds);
    if (Math.abs(seconds - rounded) < 1e-3) {
        return formatDuration(rounded);
    }
    const whole = Math.floor(seconds);
    const frac = (seconds - whole).toFixed(2).replace(/^0/, "").replace(/0+$/, "");
    const h = Math.floor(whole / 3600);
    const m = Math.floor((whole % 3600) / 60);
    const s = whole % 60;
    const secStr = `${String(s).padStart(2, "0")}${frac}`;
    if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${secStr}`;
    return `${m}:${secStr}`;
}

function getClipExpandState(job, startRaw, endRaw) {
    const isClipSource = job.clip_start != null || job.clip_end != null;
    if (!isClipSource) {
        return { isClipSource: false, needsRedownload: false, srcRange: "", reqRange: "" };
    }
    const srcStart = Number(job.clip_start || 0);
    const srcEnd = job.clip_end != null ? Number(job.clip_end) : null;
    const srcRange = `${formatDuration(srcStart)}–${srcEnd != null ? formatDuration(srcEnd) : "end"}`;

    const startParsed = parseTimestampClient(startRaw);
    const endParsed = parseTimestampClient(endRaw);
    if (!startParsed.ok || !endParsed.ok || (startParsed.value == null && endParsed.value == null)) {
        return { isClipSource: true, needsRedownload: false, srcRange, reqRange: "" };
    }
    const effStart = startParsed.value ?? 0;
    const endSec = endParsed.value;
    if (endSec != null && endSec <= effStart) {
        return { isClipSource: true, needsRedownload: false, srcRange, reqRange: "" };
    }
    const startsBefore = effStart < srcStart - 1e-3;
    const endsAfter = srcEnd != null && (endSec == null || endSec > srcEnd + 1e-3);
    const needsRedownload = startsBefore || endsAfter;
    const reqRange = `${formatDuration(effStart)}–${endSec != null ? formatDuration(endSec) : "end"}`;
    return { isClipSource: true, needsRedownload, srcRange, reqRange };
}

function formatEta(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "";
    const total = Math.round(seconds);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${s}s`;
    return `${s}s`;
}

function formatDateTime(ts) {
    if (!Number.isFinite(ts) || ts <= 0) return "—";
    return new Date(ts * 1000).toLocaleString();
}

function formatTtlDuration(seconds) {
    const secs = Number(seconds);
    if (!Number.isFinite(secs) || secs <= 0) return "30 min";
    const mins = Math.round(secs / 60);
    if (mins < 60) return `${mins} min`;
    const hours = Math.floor(mins / 60);
    const remMins = mins % 60;
    if (remMins === 0) return hours === 1 ? "1 hour" : `${hours} hours`;
    return `${hours}h ${remMins}m`;
}

function formatDurationLimit(seconds) {
    const total = Math.max(0, Math.round(Number(seconds)));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (s === 0) {
        if (h > 0 && m === 0) return h === 1 ? "1 hour" : `${h} hours`;
        if (h > 0) return `${h}h ${m}m`;
        return m === 1 ? "1 minute" : `${m} minutes`;
    }
    if (h > 0) return `${h}h ${m}m ${s}s`;
    if (m > 0) return `${m}m ${s}s`;
    return `${s}s`;
}

function parseTimestampClient(raw) {
    const text = (raw || "").trim();
    if (!text) return { ok: true, value: null };
    const m = /^(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)$|^(\d+(?:\.\d+)?)$/.exec(text);
    if (!m) return { ok: false, value: null };
    if (m[4] !== undefined) return { ok: true, value: Number(m[4]) };
    const h = Number(m[1] || 0);
    const mins = Number(m[2]);
    const secs = Number(m[3]);
    if (mins >= 60 || secs >= 60) return { ok: false, value: null };
    return { ok: true, value: h * 3600 + mins * 60 + secs };
}

function computeClipGeometry(clipStart, clipEnd, duration) {
    if (!Number.isFinite(duration) || duration <= 0) return null;
    if (clipStart == null && clipEnd == null) return null;
    const start = Math.max(0, Math.min(duration, Number(clipStart || 0)));
    const end = clipEnd != null ? Math.max(start, Math.min(duration, Number(clipEnd))) : duration;
    const clipDur = Math.max(0, end - start);
    const ratio = Math.max(0, Math.min(1, clipDur / duration));
    const rawLeft = (start / duration) * 100;
    const rawWidth = ratio * 100;
    const winWidth = Math.max(6, Math.min(100, rawWidth));
    const winLeft = Math.max(0, Math.min(100 - winWidth, rawLeft));
    const pctNum = ratio * 100;
    const pctText = pctNum <= 0 ? "0%" : (pctNum < 1 ? "<1%" : `${Math.round(pctNum)}%`);
    return { start, end, clipDur, ratio, winLeft, winWidth, pctText };
}

function getSelectedProbeEstimatedBytes() {
    const s = state.probeData?.single;
    if (!s || isPlaylistActive()) return null;
    if (state.mode === "audio") return s.best_audio_size || null;
    const resVal = $("resolution-select")?.value || "best";
    if (resVal === "best") return s.best_video_size || null;
    const h = Number(resVal);
    const match = (s.resolutions || []).find((r) => r.height === h);
    return match?.estimated_size || null;
}

function renderPreDownloadClipTimeline() {
    const el = $("clip-preview-timeline");
    if (!el) return;
    const clipOpen = $("toggle-clip-btn")?.classList.contains("active");
    const single = !isPlaylistActive() ? state.probeData?.single : null;
    const dur = single?.duration;
    if (!clipOpen || !Number.isFinite(dur) || dur <= 0 || single?.is_live) {
        el.classList.add("hidden");
        el.innerHTML = "";
        return;
    }

    const startParsed = parseTimestampClient($("clip-start").value);
    const endParsed = parseTimestampClient($("clip-end").value);
    if (!startParsed.ok || !endParsed.ok) {
        el.classList.remove("hidden");
        el.innerHTML = '<div class="clip-timeline-labels"><span class="clip-timeline-summary warn">Enter timestamps as MM:SS, HH:MM:SS, or seconds</span></div>';
        return;
    }

    const startVal = startParsed.value;
    const endVal = endParsed.value;
    if (startVal != null && endVal != null && endVal <= startVal) {
        el.classList.remove("hidden");
        el.innerHTML = '<div class="clip-timeline-labels"><span class="clip-timeline-summary warn">End time must be greater than start time</span></div>';
        return;
    }
    if (startVal != null && startVal >= dur) {
        el.classList.remove("hidden");
        el.innerHTML = `<div class="clip-timeline-labels"><span class="clip-timeline-summary warn">Start time exceeds video length (${formatDuration(dur)})</span></div>`;
        return;
    }

    const geom = computeClipGeometry(startVal ?? 0, endVal ?? dur, dur);
    if (!geom) {
        el.classList.add("hidden");
        el.innerHTML = "";
        return;
    }

    const isPartial = startVal != null || endVal != null;
    const fullBytes = getSelectedProbeEstimatedBytes();
    const estClipBytes = fullBytes && geom.ratio > 0 ? Math.round(fullBytes * geom.ratio) : null;

    let summary = isPartial
        ? `Partial clip: ${formatDuration(geom.start)}–${formatDuration(geom.end)} (${geom.pctText} of ${formatDuration(dur)})`
        : `Full video (${formatDuration(dur)}) — set Start or End to download only a clip`;
    if (isPartial && estClipBytes && fullBytes) {
        summary += ` · ~${formatBytes(estClipBytes)} of ~${formatBytes(fullBytes)}`;
    }

    el.classList.remove("hidden");
    el.innerHTML = "";

    const wrap = document.createElement("div");
    wrap.className = "clip-timeline-wrap";

    const track = document.createElement("div");
    track.className = "progress-track clip-timeline-track";
    const win = document.createElement("div");
    win.className = "clip-timeline-window";
    win.style.left = `${geom.winLeft}%`;
    win.style.width = `${geom.winWidth}%`;
    const fill = document.createElement("div");
    fill.className = "clip-preview-window-fill";
    win.appendChild(fill);
    track.appendChild(win);

    const labels = document.createElement("div");
    labels.className = "clip-timeline-labels";
    const leftLbl = document.createElement("span");
    leftLbl.textContent = "0:00";
    const midLbl = document.createElement("span");
    midLbl.className = "clip-timeline-summary";
    midLbl.textContent = summary;
    const rightLbl = document.createElement("span");
    rightLbl.textContent = formatDuration(dur);
    labels.append(leftLbl, midLbl, rightLbl);

    wrap.append(track, labels);
    el.appendChild(wrap);
}

function isValidUrl(value) {
    try {
        const u = new URL(value.trim());
        return (u.protocol === "http:" || u.protocol === "https:") && Boolean(u.hostname);
    } catch {
        return false;
    }
}

function looksLikePlaylistUrl(value) {
    try {
        const u = new URL(value.trim());
        if (u.searchParams.has("list") && u.searchParams.get("list")) return true;
        const p = u.pathname.toLowerCase();
        return /\/(playlist|playlists|sets|album|showcase|collection)(\/|$)/.test(p);
    } catch {
        return false;
    }
}

function isPurePlaylistUrl(value) {
    try {
        const u = new URL(value.trim());
        const p = u.pathname.toLowerCase();
        if (/\/(playlist|playlists|sets|album|showcase|collection)(\/|$)/.test(p)) return true;
        return u.searchParams.has("list") && !u.searchParams.has("v") && u.hostname.toLowerCase() !== "youtu.be";
    } catch {
        return false;
    }
}

function parseDurationInputSeconds(text) {
    const clean = (text || "").trim();
    if (!clean) return null;
    if (/^\d+$/.test(clean)) return parseInt(clean, 10) * 60; // plain integer -> minutes
    const rawParts = clean.split(":");
    if (rawParts.length !== 2 && rawParts.length !== 3) return null;
    if (rawParts.some((p) => !/^\d+$/.test(p))) return null;
    const parts = rawParts.map((p) => parseInt(p, 10));
    if (parts.length === 2) {
        const [m, s] = parts;
        if (s >= 60) return null;
        return m * 60 + s;
    }
    const [h, m, s] = parts;
    if (m >= 60 || s >= 60) return null;
    return h * 3600 + m * 60 + s;
}

function showToast(message) {
    const container = $("toast-container");
    const el = document.createElement("div");
    el.className = "toast";
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => el.remove(), 3500);
}

function bindThumbFallback(imgEl, placeholderEl, rawUrl) {
    if (!rawUrl) {
        imgEl.classList.add("hidden");
        placeholderEl.classList.remove("hidden");
        return;
    }
    let triedProxy = false;
    imgEl.onload = () => {
        imgEl.classList.remove("hidden");
        placeholderEl.classList.add("hidden");
    };
    imgEl.onerror = () => {
        if (!triedProxy) {
            triedProxy = true;
            imgEl.src = `/api/thumbnail?url=${encodeURIComponent(rawUrl)}`;
        } else {
            imgEl.classList.add("hidden");
            placeholderEl.classList.remove("hidden");
        }
    };
    imgEl.src = rawUrl;
}

// ── Theme Management ──────────────────────────────────────────────────────

function getTheme() {
    return document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
}

function setTheme(theme) {
    const t = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", t);
    try {
        localStorage.setItem("ytdlp_theme", t);
    } catch {}
    document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.themeChoice === t);
    });
}

// ── Probe & URL Input UI ──────────────────────────────────────────────────

function setResolutionOptions(resolutions, bestVideoSize) {
    const select = $("resolution-select");
    const prev = select.value;
    select.innerHTML = "";

    const bestOpt = document.createElement("option");
    bestOpt.value = "best";
    bestOpt.textContent = bestVideoSize ? `Best (~${formatBytes(bestVideoSize)})` : "Best available";
    select.appendChild(bestOpt);

    const list = resolutions && resolutions.length > 0 ? resolutions : DEFAULT_RESOLUTIONS;
    for (const r of list) {
        const opt = document.createElement("option");
        opt.value = String(r.height);
        let text = r.label || `${r.height}p`;
        if (r.fps && r.fps > 30) text += ` ${r.fps}fps`;
        if (r.estimated_size) text += ` (~${formatBytes(r.estimated_size)})`;
        opt.textContent = text;
        select.appendChild(opt);
    }

    if ([...select.options].some((o) => o.value === prev)) {
        select.value = prev;
    } else {
        select.value = "best";
    }
}

function resetProbeUI() {
    if (state.probeAbort) {
        state.probeAbort.abort();
        state.probeAbort = null;
    }
    state.probePromise = null;
    state.probeData = null;
    state.lastProbedUrl = "";
    state.playlistScope = "single";
    if (state.liveAutoActivated) {
        state.liveAutoActivated = false;
        $("live-drawer").classList.add("hidden");
        $("toggle-live-btn").classList.remove("active");
    }
    $("probe-loading").classList.add("hidden");
    $("probe-error").classList.add("hidden");
    $("probe-preview").classList.add("hidden");
    $("playlist-scope-bar").classList.add("hidden");
    $("playlist-entries-wrap").classList.add("hidden");
    $("preview-live-badge").classList.add("hidden");
    $("preview-duration-badge").classList.add("hidden");
    setResolutionOptions(null, null);
    updateOptionToggles();
    updateSubmitLabel();
    renderPreDownloadClipTimeline();
    updateLiveDurationWarning();
}

function updateSubmitLabel() {
    const btn = $("submit-btn");
    const label = $("submit-btn-label");
    const url = $("url-input").value.trim();
    const valid = isValidUrl(url);
    btn.disabled = !valid;

    if (state.probeData && isPlaylistActive()) {
        const checked = getSelectedPlaylistEntries().length;
        label.textContent = checked > 0 ? `Download ${checked} item${checked === 1 ? "" : "s"}` : "Select videos";
        btn.disabled = !valid || checked === 0;
        return;
    }

    const isLive = isLiveSelected();
    if (isLive) {
        label.textContent = "Record Live";
    } else {
        label.textContent = "Download";
    }
}

function isPlaylistActive() {
    if (!state.probeData || !state.probeData.playlist) return false;
    if (state.probeData.type === "playlist") return true;
    return state.probeData.type === "video_in_playlist" && state.playlistScope === "playlist";
}

function isLiveSelected() {
    if (state.probeData && state.probeData.single && !isPlaylistActive() && state.probeData.single.is_live) {
        return true;
    }
    return $("toggle-live-btn").classList.contains("active");
}

function updateOptionToggles() {
    const clipBtn = $("toggle-clip-btn");
    const liveBtn = $("toggle-live-btn");
    const clipDrawer = $("clip-drawer");
    const liveDrawer = $("live-drawer");
    if (!clipBtn || !liveBtn) return;

    const playlistActive = isPlaylistActive();
    const liveSelected = !playlistActive && isLiveSelected();

    if (playlistActive) {
        clipBtn.disabled = true;
        clipBtn.classList.remove("active");
        clipBtn.title = "Clip / Trim is unavailable for full playlists";
        clipDrawer.classList.add("hidden");

        liveBtn.disabled = true;
        liveBtn.classList.remove("active");
        liveBtn.title = "Live options are unavailable for full playlists";
        liveDrawer.classList.add("hidden");
    } else if (liveSelected) {
        clipBtn.disabled = true;
        clipBtn.classList.remove("active");
        clipBtn.title = "Clip / Trim is unavailable for livestreams (clip after Stop & Save instead)";
        clipDrawer.classList.add("hidden");

        liveBtn.disabled = false;
        liveBtn.title = "Livestream recording options";
    } else {
        clipBtn.disabled = false;
        clipBtn.title = "Download only a time range of the video";

        liveBtn.disabled = false;
        liveBtn.title = "Livestream recording options";
    }
}

function getMaxLiveDurationSeconds() {
    const val = Number(state.settings?.max_live_duration_seconds);
    return Number.isFinite(val) && val > 0 ? val : null;
}

function updateLiveDurationWarning() {
    const warnEl = $("live-duration-warning");
    const inputEl = $("live-custom-duration");
    const selectEl = $("live-duration-select");
    if (!warnEl || !selectEl) return;

    const maxLimit = getMaxLiveDurationSeconds();
    if (inputEl) {
        inputEl.title = maxLimit
            ? `HH:MM:SS, MM:SS, or minutes (server max: ${formatDurationLimit(maxLimit)})`
            : "HH:MM:SS, MM:SS, or minutes";
    }

    const choice = selectEl.value;
    let requestedSeconds = null;
    let isCustom = false;
    if (choice === "custom") {
        isCustom = true;
        requestedSeconds = parseDurationInputSeconds(inputEl?.value || "");
    } else if (choice) {
        const num = Number(choice);
        if (Number.isFinite(num) && num > 0) requestedSeconds = num;
    }

    const exceeds = Boolean(maxLimit && requestedSeconds && requestedSeconds > maxLimit);
    if (inputEl) {
        inputEl.classList.toggle("input-warn", isCustom && exceeds);
    }
    if (exceeds) {
        warnEl.textContent =
            `Duration (${formatDurationLimit(requestedSeconds)}) exceeds the server limit of ${formatDurationLimit(maxLimit)} (MAX_LIVE_DURATION_SECONDS) — recording will automatically stop and save at ${formatDuration(maxLimit)}.`;
        warnEl.classList.remove("hidden");
    } else if (!choice && maxLimit) {
        warnEl.textContent =
            `Capped by the server limit of ${formatDurationLimit(maxLimit)} (MAX_LIVE_DURATION_SECONDS) — recording will automatically stop and save at ${formatDuration(maxLimit)}.`;
        warnEl.classList.remove("hidden");
    } else {
        warnEl.textContent = "";
        warnEl.classList.add("hidden");
    }
}

function getSelectedPlaylistEntries() {
    if (!state.probeData || !state.probeData.playlist) return [];
    const checks = document.querySelectorAll(".playlist-entry-checkbox:checked");
    const indices = new Set([...checks].map((el) => Number(el.dataset.index)));
    return state.probeData.playlist.entries.filter((e) => indices.has(e.index));
}

function updatePlaylistSelectionSummary() {
    const total = state.probeData?.playlist?.entries?.length || 0;
    const selected = getSelectedPlaylistEntries().length;
    $("playlist-selected-summary").textContent = `${selected} of ${total} videos selected`;
    updateSubmitLabel();
}

function renderProbePreview() {
    const data = state.probeData;
    if (!data) {
        $("probe-preview").classList.add("hidden");
        return;
    }

    $("probe-preview").classList.remove("hidden");
    const scopeBar = $("playlist-scope-bar");
    const entriesWrap = $("playlist-entries-wrap");

    if (data.type === "video_in_playlist") {
        scopeBar.classList.remove("hidden");
        $("scope-playlist-btn").textContent = `Full playlist (${data.playlist.count})`;
        scopeBar.querySelectorAll("[data-scope]").forEach((btn) => {
            btn.classList.toggle("active", btn.dataset.scope === state.playlistScope);
        });
    } else {
        scopeBar.classList.add("hidden");
    }

    const showingPlaylist = isPlaylistActive();
    const thumbEl = $("preview-thumb");
    const phEl = $("preview-thumb-placeholder");
    const durBadge = $("preview-duration-badge");
    const liveBadge = $("preview-live-badge");

    if (showingPlaylist) {
        const pl = data.playlist;
        $("preview-title").textContent = pl.title || "Playlist";
        const metaParts = [data.site_key, `${pl.count} videos`];
        if (data.cookies_applied) metaParts.push("Cookies active");
        $("preview-meta").textContent = metaParts.join(" · ");

        durBadge.textContent = `${pl.count} items`;
        durBadge.classList.remove("hidden");
        liveBadge.classList.add("hidden");
        bindThumbFallback(thumbEl, phEl, pl.thumbnail);
        setResolutionOptions(null, null);

        // Hide clip & live drawers for full playlists
        state.liveAutoActivated = false;
        $("clip-drawer").classList.add("hidden");
        $("toggle-clip-btn").classList.remove("active");
        $("live-drawer").classList.add("hidden");
        $("toggle-live-btn").classList.remove("active");

        // Render entries list
        entriesWrap.classList.remove("hidden");
        const listEl = $("playlist-entries-list");
        listEl.innerHTML = "";
        for (const entry of pl.entries) {
            const row = document.createElement("label");
            row.className = "playlist-entry-row";

            const cb = document.createElement("input");
            cb.type = "checkbox";
            cb.className = "playlist-entry-checkbox";
            cb.checked = true;
            cb.dataset.index = String(entry.index);
            cb.addEventListener("change", updatePlaylistSelectionSummary);

            const num = document.createElement("span");
            num.className = "playlist-entry-dur";
            num.textContent = `${entry.index}.`;

            const title = document.createElement("span");
            title.className = "playlist-entry-title";
            title.textContent = entry.title || entry.url;

            row.append(cb, num, title);
            if (entry.duration) {
                const dur = document.createElement("span");
                dur.className = "playlist-entry-dur";
                dur.textContent = formatDuration(entry.duration);
                row.appendChild(dur);
            }
            listEl.appendChild(row);
        }
        updatePlaylistSelectionSummary();
    } else if (data.single) {
        entriesWrap.classList.add("hidden");
        const s = data.single;
        $("preview-title").textContent = s.title || s.url;
        const metaParts = [s.site_key];
        if (s.uploader) metaParts.push(s.uploader);
        if (s.best_audio_size && state.mode === "audio") {
            metaParts.push(`Audio ~${formatBytes(s.best_audio_size)}`);
        }
        if (data.cookies_applied) metaParts.push("Cookies active");
        $("preview-meta").textContent = metaParts.join(" · ");

        bindThumbFallback(thumbEl, phEl, s.thumbnail);
        setResolutionOptions(s.resolutions, s.best_video_size);

        if (s.is_live) {
            liveBadge.classList.remove("hidden");
            durBadge.classList.add("hidden");
            $("live-drawer").classList.remove("hidden");
            $("toggle-live-btn").classList.add("active");
            state.liveAutoActivated = true;
            $("clip-drawer").classList.add("hidden");
            $("toggle-clip-btn").classList.remove("active");
        } else {
            liveBadge.classList.add("hidden");
            if (state.liveAutoActivated) {
                state.liveAutoActivated = false;
                $("live-drawer").classList.add("hidden");
                $("toggle-live-btn").classList.remove("active");
            }
            if (s.duration) {
                durBadge.textContent = formatDuration(s.duration);
                durBadge.classList.remove("hidden");
            } else {
                durBadge.classList.add("hidden");
            }
        }
    }

    updateOptionToggles();
    updateSubmitLabel();
    renderPreDownloadClipTimeline();
    updateLiveDurationWarning();
}

function runProbe(url) {
    const trimmed = url.trim();
    if (!isValidUrl(trimmed)) return Promise.resolve(null);
    if (trimmed === state.lastProbedUrl && state.probePromise) return state.probePromise;
    if (trimmed === state.lastProbedUrl && state.probeData) return Promise.resolve(state.probeData);

    if (state.probeAbort) state.probeAbort.abort();
    const controller = new AbortController();
    state.probeAbort = controller;
    state.lastProbedUrl = trimmed;

    $("probe-loading").classList.remove("hidden");
    $("probe-error").classList.add("hidden");
    $("form-error").classList.add("hidden");

    const promise = (async () => {
        try {
            const res = await fetch("/api/probe", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ url: trimmed }),
                signal: controller.signal,
            });
            const data = await res.json();
            if (!res.ok) {
                throw new Error(data.detail || "Could not inspect URL.");
            }
            if ($("url-input").value.trim() !== trimmed) return null;
            state.probeData = data;
            state.playlistScope = data.type === "playlist" ? "playlist" : "single";
            $("probe-loading").classList.add("hidden");
            renderProbePreview();
            return data;
        } catch (err) {
            if (err.name === "AbortError") return null;
            $("probe-loading").classList.add("hidden");
            $("probe-error").textContent = `Preview unavailable: ${err.message} — you can still click Download directly.`;
            $("probe-error").classList.remove("hidden");
            return null;
        } finally {
            if (state.probePromise === promise) {
                state.probePromise = null;
            }
        }
    })();

    state.probePromise = promise;
    return promise;
}

function scheduleProbe(immediate = false) {
    clearTimeout(state.probeDebounce);
    const val = $("url-input").value.trim();
    $("clear-url-btn").classList.toggle("hidden", !val);

    if (!val) {
        resetProbeUI();
        return;
    }
    if (val !== state.lastProbedUrl && (state.probeData || state.probePromise || state.probeAbort)) {
        resetProbeUI();
    }
    updateSubmitLabel();
    if (!isValidUrl(val)) {
        return;
    }
    if (immediate) {
        runProbe(val);
    } else {
        state.probeDebounce = setTimeout(() => runProbe(val), 450);
    }
}

// ── Queue & Playlist Rendering ────────────────────────────────────────────

function statusRank(status) {
    switch (status) {
        case "recording":
        case "downloading":
        case "transcoding":
        case "processing":
        case "starting":
            return 0;
        case "queued":
            return 1;
        case "ready":
            return 2;
        case "cancelled":
        case "failed":
            return 3;
        case "downloaded":
            return 4;
        default:
            return 5;
    }
}

function formatTelemetryText(job) {
    const parts = [];
    const isClip = job.clip_start != null || job.clip_end != null;
    if (job.status === "queued") {
        parts.push("Queued — waiting for available slot");
    } else if (job.status === "starting") {
        parts.push(job.status_detail || "Fetching media stream…");
    } else if (job.status === "downloading") {
        if (Number.isFinite(job.progress)) {
            parts.push(isClip ? `Clip ${job.progress.toFixed(1)}%` : `${job.progress.toFixed(1)}%`);
        }
        const dl = formatBytes(job.downloaded_bytes);
        const tot = formatBytes(job.total_bytes);
        if (isClip && dl && tot) {
            const fullStr = job.full_video_bytes && job.full_video_bytes > job.total_bytes
                ? ` (full ~${formatBytes(job.full_video_bytes)})`
                : "";
            parts.push(`${dl} / ~${tot} est.${fullStr}`);
        } else if (dl && tot) {
            parts.push(`${dl} / ${tot}`);
        } else if (dl) {
            parts.push(dl);
        }
        if (job.speed) parts.push(`${formatBytes(job.speed)}/s`);
        if (Number.isFinite(job.eta)) parts.push(`ETA ${formatEta(job.eta)}`);
    } else if (job.status === "recording") {
        parts.push("Recording livestream");
        if (Number.isFinite(job.elapsed_recording)) parts.push(formatDuration(job.elapsed_recording));
        if (job.downloaded_bytes > 0) parts.push(formatBytes(job.downloaded_bytes));
        if (job.speed) parts.push(`${formatBytes(job.speed)}/s`);
        if (job.max_duration_seconds) parts.push(`cap ${formatDuration(job.max_duration_seconds)}`);
    } else if (job.status === "processing") {
        parts.push("Finalizing / merging media with ffmpeg…");
    } else if (job.status === "transcoding") {
        const presetLabel = job.transcode_preset === "compact" ? "HEVC Compact" : "HEVC Balanced";
        parts.push(`Transcoding (${presetLabel})`);
        if (Number.isFinite(job.progress)) parts.push(`${job.progress.toFixed(1)}%`);
        if (job.transcode_speed) parts.push(job.transcode_speed);
        if (Number.isFinite(job.eta)) parts.push(`ETA ${formatEta(job.eta)}`);
    } else if (job.status === "ready") {
        parts.push("Ready to download");
        if (job.final_size) parts.push(formatBytes(job.final_size));
        if (job.filename) parts.push(job.filename);
    } else if (job.status === "downloaded") {
        const ttlLabel = formatTtlDuration(state.settings.ready_ttl_seconds);
        parts.push(`Saved — kept on server for ${ttlLabel} or until dismissed`);
        if (job.final_size) parts.push(formatBytes(job.final_size));
        if (job.filename) parts.push(job.filename);
    } else if (job.status === "cancelled") {
        parts.push(
            job.resumable
                ? "Partial file kept on server — click Resume to continue, or Dismiss to delete"
                : "Cancelled — click Restart or Dismiss"
        );
    }
    return parts.join(" · ");
}

function patchProgressInPlace(job) {
    const card = document.querySelector(`.job-card[data-job-id="${CSS.escape(job.id)}"]`);
    if (!card) return false;
    const durKey = job.duration ? String(Math.round(job.duration)) : "";
    if (
        card.dataset.status !== job.status ||
        card.dataset.title !== (job.title || job.url) ||
        card.dataset.thumb !== (job.thumbnail || "") ||
        card.dataset.duration !== durKey ||
        !["starting", "downloading", "recording", "processing", "transcoding"].includes(job.status)
    ) {
        return false;
    }
    const fill = card.querySelector(".progress-fill");
    if (fill && ["downloading", "transcoding"].includes(job.status)) {
        if (Number.isFinite(job.progress)) {
            fill.classList.remove("indeterminate");
            fill.style.width = `${Math.max(0, Math.min(100, job.progress))}%`;
        } else {
            fill.style.width = "";
            fill.classList.add("indeterminate");
        }
    }
    const tel = card.querySelector(".job-telemetry");
    if (tel) {
        tel.textContent = formatTelemetryText(job);
    }
    return true;
}

function createJobCard(job) {
    const card = document.createElement("div");
    card.className = `job-card status-${job.status}`;
    card.dataset.jobId = job.id;
    card.dataset.status = job.status;
    card.dataset.title = job.title || job.url;
    card.dataset.thumb = job.thumbnail || "";
    card.dataset.duration = job.duration ? String(Math.round(job.duration)) : "";

    // Thumbnail
    const thumbWrap = document.createElement("div");
    thumbWrap.className = "job-thumb-wrap";
    const img = document.createElement("img");
    img.alt = "";
    img.referrerPolicy = "no-referrer";
    img.className = "hidden";
    const ph = document.createElement("div");
    ph.className = "thumb-placeholder";
    ph.innerHTML = job.mode === "audio"
        ? '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>'
        : '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.8"><polygon points="5 3 19 12 5 21 5 3"/></svg>';
    thumbWrap.append(img, ph);
    bindThumbFallback(img, ph, job.thumbnail);

    if (job.status === "recording") {
        const liveTag = document.createElement("span");
        liveTag.className = "thumb-badge live-badge";
        liveTag.textContent = "REC";
        thumbWrap.appendChild(liveTag);
    } else if (job.duration) {
        const durTag = document.createElement("span");
        durTag.className = "thumb-badge";
        durTag.textContent = formatDuration(job.duration);
        thumbWrap.appendChild(durTag);
    }

    // Main content
    const main = document.createElement("div");
    main.className = "job-main";

    const top = document.createElement("div");
    top.className = "job-top";
    const titleEl = document.createElement("div");
    titleEl.className = "job-title";
    titleEl.title = job.title || job.url;
    titleEl.textContent = job.title || job.url;
    top.appendChild(titleEl);
    main.appendChild(top);

    // Badges
    const badges = document.createElement("div");
    badges.className = "job-badges";

    const fmtBadge = document.createElement("span");
    fmtBadge.className = `badge ${job.transcoded_preset ? "badge-transcode" : "badge-accent"}`;
    fmtBadge.textContent = job.format_label;
    badges.appendChild(fmtBadge);

    if (job.site_key) {
        const siteBadge = document.createElement("span");
        siteBadge.className = "badge";
        siteBadge.textContent = job.site_key;
        badges.appendChild(siteBadge);
    }

    if (job.is_live) {
        const liveBadge = document.createElement("span");
        liveBadge.className = "badge badge-danger";
        liveBadge.textContent = job.live_from_start ? "Livestream · DVR" : "Livestream";
        badges.appendChild(liveBadge);
    }

    if (job.clip_start != null || job.clip_end != null) {
        const clipBadge = document.createElement("span");
        clipBadge.className = "badge";
        const s = formatDuration(job.clip_start || 0);
        const e = job.clip_end != null ? formatDuration(job.clip_end) : "end";
        clipBadge.textContent = `Clip ${s}–${e}${job.exact_cut ? " (exact)" : ""}`;
        badges.appendChild(clipBadge);
    }

    if (job.status === "downloaded") {
        const doneBadge = document.createElement("span");
        doneBadge.className = "badge badge-success";
        doneBadge.textContent = "Downloaded ✓";
        badges.appendChild(doneBadge);
    } else if (job.status === "cancelled") {
        const cancelBadge = document.createElement("span");
        cancelBadge.className = "badge badge-warn";
        cancelBadge.textContent = job.resumable ? "Cancelled · Resumable" : "Cancelled";
        badges.appendChild(cancelBadge);
    } else if (job.status === "failed") {
        const failBadge = document.createElement("span");
        failBadge.className = "badge badge-danger";
        failBadge.textContent = "Failed";
        badges.appendChild(failBadge);
    }

    // Savings badge when transcoded
    if (job.transcoded_preset && job.original_size && job.final_size && job.original_size > job.final_size) {
        const pct = Math.round((1 - job.final_size / job.original_size) * 100);
        const savBadge = document.createElement("span");
        savBadge.className = "badge badge-success";
        savBadge.textContent = `${formatBytes(job.original_size)} → ${formatBytes(job.final_size)} (-${pct}%)`;
        badges.appendChild(savBadge);
    }

    main.appendChild(badges);

    // Progress bar for active states (with Timeline Range Bar when downloading/cutting a partial clip)
    if (["queued", "starting", "downloading", "recording", "processing", "transcoding"].includes(job.status)) {
        const isClip = !job.is_live && (job.clip_start != null || job.clip_end != null);
        const clipGeom = isClip ? computeClipGeometry(job.clip_start, job.clip_end, job.duration) : null;

        const fill = document.createElement("div");
        fill.className = "progress-fill";

        if (job.status === "recording") {
            fill.classList.add("recording");
        } else if (job.status === "processing") {
            fill.classList.add("processing");
        } else if (job.status === "transcoding") {
            fill.classList.add("transcoding");
            if (Number.isFinite(job.progress)) {
                fill.style.width = `${Math.max(0, Math.min(100, job.progress))}%`;
            } else {
                fill.classList.add("indeterminate");
            }
        } else if (job.status === "downloading" && Number.isFinite(job.progress)) {
            fill.style.width = `${Math.max(0, Math.min(100, job.progress))}%`;
        } else {
            fill.classList.add("indeterminate");
        }

        if (isClip && clipGeom) {
            const wrap = document.createElement("div");
            wrap.className = "clip-timeline-wrap";

            const track = document.createElement("div");
            track.className = "progress-track clip-timeline-track";
            const clipRangeStr = `${formatDuration(clipGeom.start)}–${formatDuration(clipGeom.end)}`;
            track.title = `Downloading partial clip ${clipRangeStr} (${clipGeom.pctText} of ${formatDuration(job.duration)} video)`;

            const win = document.createElement("div");
            win.className = `clip-timeline-window${job.status === "transcoding" ? " transcoding" : ""}`;
            win.style.left = `${clipGeom.winLeft}%`;
            win.style.width = `${clipGeom.winWidth}%`;
            win.appendChild(fill);
            track.appendChild(win);

            const labels = document.createElement("div");
            labels.className = "clip-timeline-labels";
            const leftLbl = document.createElement("span");
            leftLbl.textContent = "0:00";
            const midLbl = document.createElement("span");
            midLbl.className = "clip-timeline-summary";
            midLbl.textContent = `Partial clip: ${clipRangeStr} (${clipGeom.pctText} of ${formatDuration(job.duration)})`;
            const rightLbl = document.createElement("span");
            rightLbl.textContent = formatDuration(job.duration);
            labels.append(leftLbl, midLbl, rightLbl);

            wrap.append(track, labels);
            main.appendChild(wrap);
        } else if (isClip) {
            const wrap = document.createElement("div");
            wrap.className = "clip-timeline-wrap";

            const track = document.createElement("div");
            track.className = "progress-track clip-timeline-track";
            const win = document.createElement("div");
            win.className = `clip-timeline-window${job.status === "transcoding" ? " transcoding" : ""}`;
            win.style.left = "20%";
            win.style.width = "60%";
            win.appendChild(fill);
            track.appendChild(win);

            const labels = document.createElement("div");
            labels.className = "clip-timeline-labels";
            const midLbl = document.createElement("span");
            midLbl.className = "clip-timeline-summary";
            const s = formatDuration(job.clip_start || 0);
            const e = job.clip_end != null ? formatDuration(job.clip_end) : "end";
            midLbl.textContent = `Partial clip: ${s}–${e} (not downloading full video)`;
            labels.appendChild(midLbl);

            wrap.append(track, labels);
            main.appendChild(wrap);
        } else {
            const track = document.createElement("div");
            track.className = "progress-track";
            track.appendChild(fill);
            main.appendChild(track);
        }
    }

    // Telemetry line
    const telText = formatTelemetryText(job);
    if (telText) {
        const tel = document.createElement("div");
        tel.className = "job-telemetry";
        tel.textContent = telText;
        main.appendChild(tel);
    }

    // Error details (if failed or post-transcode warning)
    if (job.error) {
        const errWrap = document.createElement("div");
        errWrap.className = "error-box";
        const msg = document.createElement("div");
        msg.textContent = job.error;
        errWrap.appendChild(msg);
        if (job.error_details && job.error_details !== job.error) {
            const det = document.createElement("details");
            det.className = "error-details";
            const sum = document.createElement("summary");
            sum.textContent = "Error details";
            const pre = document.createElement("pre");
            pre.textContent = job.error_details;
            det.append(sum, pre);
            errWrap.appendChild(det);
        }
        main.appendChild(errWrap);
    }

    // Action buttons
    const actions = document.createElement("div");
    actions.className = "job-actions";

    if (job.status === "recording") {
        const stopSaveBtn = document.createElement("button");
        stopSaveBtn.type = "button";
        stopSaveBtn.className = "btn btn-success btn-sm";
        stopSaveBtn.textContent = "Stop & Save";
        stopSaveBtn.onclick = () => apiAction(`/api/downloads/${job.id}/stop-save`, "POST");
        actions.appendChild(stopSaveBtn);

        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-danger-soft btn-sm";
        cancelBtn.textContent = "Cancel";
        cancelBtn.onclick = () => apiAction(`/api/downloads/${job.id}/cancel`, "POST");
        actions.appendChild(cancelBtn);
    } else if (["queued", "starting", "downloading", "processing", "transcoding"].includes(job.status)) {
        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-danger-soft btn-sm";
        cancelBtn.textContent = "Cancel";
        cancelBtn.onclick = () => apiAction(`/api/downloads/${job.id}/cancel`, "POST");
        actions.appendChild(cancelBtn);
    } else if (job.status === "ready" || job.status === "downloaded") {
        const isDownloaded = job.status === "downloaded";
        const dlLink = document.createElement("a");
        dlLink.className = `btn btn-sm ${isDownloaded ? "btn-secondary" : "btn-success"}`;
        dlLink.href = `/api/downloads/${encodeURIComponent(job.id)}/file`;
        dlLink.download = job.filename || "";
        const dlPrefix = isDownloaded ? "Download again" : "Download";
        dlLink.textContent = job.final_size ? `${dlPrefix} (${formatBytes(job.final_size)})` : dlPrefix;
        actions.appendChild(dlLink);

        if (job.has_original) {
            const origLink = document.createElement("a");
            origLink.className = "btn btn-secondary btn-sm";
            origLink.href = `/api/downloads/${encodeURIComponent(job.id)}/file?variant=original`;
            origLink.download = job.original_filename || "";
            origLink.textContent = job.original_size ? `Original (${formatBytes(job.original_size)})` : "Original";
            origLink.title = "Download the untouched original file";
            actions.appendChild(origLink);
        }

        if (job.mode === "video") {
            const menuWrap = document.createElement("div");
            menuWrap.className = "transcode-menu-wrap";
            const isLarge = !job.transcoded_preset && job.final_size && job.final_size >= (state.settings.transcode_recommend_mb || 250) * 1024 * 1024;
            const xcBtn = document.createElement("button");
            xcBtn.type = "button";
            xcBtn.className = `btn btn-sm ${isLarge ? "btn-transcode" : "btn-secondary"}`;
            xcBtn.textContent = job.transcoded_preset ? "Re-transcode ▾" : (isLarge ? "Shrink (HEVC) ▾" : "Transcode ▾");
            xcBtn.onclick = (e) => {
                e.stopPropagation();
                state.openTranscodeMenuId = state.openTranscodeMenuId === job.id ? null : job.id;
                renderQueue({ force: true });
            };
            menuWrap.appendChild(xcBtn);

            if (state.openTranscodeMenuId === job.id) {
                const pop = document.createElement("div");
                pop.className = "transcode-popover";
                pop.onclick = (e) => e.stopPropagation();

                const optBalanced = document.createElement("button");
                optBalanced.type = "button";
                optBalanced.className = "transcode-option";
                optBalanced.innerHTML = "<strong>Balanced (HEVC + Opus)</strong><span>Max 1080p · CRF 24 · 128k Opus (from original)</span>";
                optBalanced.onclick = () => {
                    state.openTranscodeMenuId = null;
                    apiAction(`/api/downloads/${job.id}/transcode`, "POST", { preset: "balanced" });
                };

                const optCompact = document.createElement("button");
                optCompact.type = "button";
                optCompact.className = "transcode-option";
                optCompact.innerHTML = "<strong>Compact (HEVC + Opus)</strong><span>Max 720p · CRF 29 · 64k Opus (from original)</span>";
                optCompact.onclick = () => {
                    state.openTranscodeMenuId = null;
                    apiAction(`/api/downloads/${job.id}/transcode`, "POST", { preset: "compact" });
                };

                pop.append(optBalanced, optCompact);
                menuWrap.appendChild(pop);
            }
            actions.appendChild(menuWrap);
        }

        const isClipSource = job.clip_start != null || job.clip_end != null;
        const clipBtn = document.createElement("button");
        clipBtn.type = "button";
        const clipOpen = state.openClipCardId === job.id;
        clipBtn.className = `btn btn-sm ${clipOpen ? "btn-primary" : "btn-secondary"}`;
        clipBtn.textContent = clipOpen ? "Clip ▴" : "Clip";
        clipBtn.title = isClipSource
            ? "Trim this clip or expand timestamps to re-download a larger clip"
            : "Cut a clip from this downloaded file on the server";
        clipBtn.onclick = (e) => {
            e.stopPropagation();
            state.openTranscodeMenuId = null;
            state.openClipCardId = clipOpen ? null : job.id;
            renderQueue({ force: true });
        };
        actions.appendChild(clipBtn);

        const dismissBtn = document.createElement("button");
        dismissBtn.type = "button";
        dismissBtn.className = "btn btn-ghost btn-sm";
        dismissBtn.textContent = "Dismiss";
        dismissBtn.title = "Remove from queue and delete files (including original) from server";
        dismissBtn.onclick = () => {
            if (state.openClipCardId === job.id) state.openClipCardId = null;
            state.clipDrafts.delete(job.id);
            apiAction(`/api/downloads/${job.id}`, "DELETE");
        };
        actions.appendChild(dismissBtn);
    } else if (job.status === "cancelled" || job.status === "failed") {
        const resumeBtn = document.createElement("button");
        resumeBtn.type = "button";
        resumeBtn.className = "btn btn-primary btn-sm";
        resumeBtn.textContent = job.resumable ? "Resume" : (job.status === "failed" ? "Retry" : "Restart");
        resumeBtn.onclick = () => apiAction(`/api/downloads/${job.id}/resume`, "POST");
        actions.appendChild(resumeBtn);

        const dismissBtn = document.createElement("button");
        dismissBtn.type = "button";
        dismissBtn.className = "btn btn-ghost btn-sm";
        dismissBtn.textContent = "Dismiss";
        dismissBtn.onclick = () => apiAction(`/api/downloads/${job.id}`, "DELETE");
        actions.appendChild(dismissBtn);
    }

    main.appendChild(actions);

    // Inline post-download Clip drawer
    if ((job.status === "ready" || job.status === "downloaded") && state.openClipCardId === job.id) {
        const isClipSource = job.clip_start != null || job.clip_end != null;
        const fullDur = job.source_duration || (!isClipSource ? job.duration : null);
        const draft = state.clipDrafts.get(job.id) || {
            start: isClipSource ? formatClipInputTime(job.clip_start || 0) : "",
            end: isClipSource && job.clip_end != null ? formatClipInputTime(job.clip_end) : "",
            exact: Boolean(isClipSource && job.exact_cut),
            variant: "current",
            error: "",
        };
        state.clipDrafts.set(job.id, draft);

        const drawer = document.createElement("div");
        drawer.className = "job-clip-drawer";
        drawer.dataset.clipJobId = job.id;
        drawer.onclick = (e) => e.stopPropagation();
        drawer.addEventListener("focusout", () => {
            setTimeout(() => {
                if (!isEditingQueueInput() && state.pendingQueueRender) {
                    renderQueue();
                }
            }, 150);
        });

        const row = document.createElement("div");
        row.className = "clip-drawer-row";

        const hintEl = isClipSource ? document.createElement("div") : null;
        const goBtn = document.createElement("button");
        goBtn.type = "button";
        goBtn.className = "btn btn-primary btn-sm";

        const syncExpandHint = () => {
            const info = getClipExpandState(job, draft.start, draft.end);
            if (!info.isClipSource) {
                goBtn.textContent = "Create clip";
                return;
            }
            if (info.needsRedownload && !job.from_live) {
                goBtn.textContent = "Re-download clip";
                if (hintEl) {
                    hintEl.className = "clip-drawer-hint redownload";
                    hintEl.textContent = `Extends beyond this clip (${info.srcRange}) — will re-download ${info.reqRange} from source.`;
                }
            } else if (info.needsRedownload && job.from_live) {
                goBtn.textContent = "Create clip";
                if (hintEl) {
                    hintEl.className = "clip-drawer-hint redownload";
                    hintEl.textContent = `Extends beyond this livestream clip (${info.srcRange}) — uses the full recording if still in queue.`;
                }
            } else {
                goBtn.textContent = "Create clip";
                if (hintEl) {
                    hintEl.className = "clip-drawer-hint";
                    hintEl.textContent = `Original video timestamps (this clip covers ${info.srcRange}). Expand either bound to re-download a larger clip.`;
                }
            }
        };

        const startLbl = document.createElement("label");
        startLbl.className = "field-compact";
        startLbl.innerHTML = "<span>Start</span>";
        const startIn = document.createElement("input");
        startIn.type = "text";
        startIn.placeholder = "00:00";
        startIn.maxLength = 16;
        startIn.autocomplete = "off";
        startIn.setAttribute("autocorrect", "off");
        startIn.setAttribute("autocapitalize", "off");
        startIn.spellcheck = false;
        startIn.value = draft.start;
        startIn.oninput = () => { draft.start = startIn.value; draft.error = ""; syncExpandHint(); };
        startLbl.appendChild(startIn);

        const endLbl = document.createElement("label");
        endLbl.className = "field-compact";
        endLbl.innerHTML = "<span>End</span>";
        const endIn = document.createElement("input");
        endIn.type = "text";
        endIn.placeholder = fullDur ? formatDuration(fullDur) : "End";
        endIn.maxLength = 16;
        endIn.autocomplete = "off";
        endIn.setAttribute("autocorrect", "off");
        endIn.setAttribute("autocapitalize", "off");
        endIn.spellcheck = false;
        endIn.value = draft.end;
        endIn.oninput = () => { draft.end = endIn.value; draft.error = ""; syncExpandHint(); };
        endLbl.appendChild(endIn);

        const exactLbl = document.createElement("label");
        exactLbl.className = "checkbox-inline";
        exactLbl.title = "Re-encodes clip for frame-accurate cuts (slower than instant stream copy)";
        const exactCb = document.createElement("input");
        exactCb.type = "checkbox";
        exactCb.checked = Boolean(draft.exact);
        exactCb.onchange = () => { draft.exact = exactCb.checked; };
        const exactSpan = document.createElement("span");
        exactSpan.textContent = "Exact cut";
        exactLbl.append(exactCb, exactSpan);

        row.append(startLbl, endLbl, exactLbl);

        if (job.has_original) {
            const srcLbl = document.createElement("label");
            srcLbl.className = "inline-select";
            srcLbl.innerHTML = "<span>Source</span>";
            const srcSel = document.createElement("select");
            srcSel.innerHTML = '<option value="current">Transcoded</option><option value="original">Original</option>';
            srcSel.value = draft.variant || "current";
            srcSel.onchange = () => { draft.variant = srcSel.value; };
            srcLbl.appendChild(srcSel);
            row.appendChild(srcLbl);
        }

        syncExpandHint();
        goBtn.onclick = async () => {
            draft.error = "";
            try {
                const res = await fetch(`/api/downloads/${encodeURIComponent(job.id)}/clip`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        clip_start: draft.start.trim() || null,
                        clip_end: draft.end.trim() || null,
                        exact_cut: Boolean(draft.exact),
                        source_variant: draft.variant || "current",
                    }),
                });
                const data = await res.json();
                if (!res.ok) {
                    draft.error = data.detail || "Could not create clip.";
                    renderQueue({ force: true });
                    return;
                }
                state.openClipCardId = null;
                state.clipDrafts.delete(job.id);
                state.jobs.set(data.id, data);
                renderQueue({ force: true });
                const redownloading = ["queued", "starting", "downloading"].includes(data.status);
                showToast(redownloading ? "Re-downloading expanded clip…" : "Creating clip…");
            } catch {
                draft.error = "Network error creating clip.";
                renderQueue({ force: true });
            }
        };

        const closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "btn btn-ghost btn-sm";
        closeBtn.textContent = "Cancel";
        closeBtn.onclick = () => {
            state.openClipCardId = null;
            renderQueue({ force: true });
        };

        row.append(goBtn, closeBtn);
        drawer.appendChild(row);

        if (hintEl) {
            drawer.appendChild(hintEl);
        }

        if (draft.error) {
            const errEl = document.createElement("div");
            errEl.className = "clip-drawer-error";
            errEl.textContent = draft.error;
            drawer.appendChild(errEl);
        }

        main.appendChild(drawer);
    }

    card.append(thumbWrap, main);
    return card;
}

function createPlaylistCard(group, jobs) {
    const card = document.createElement("div");
    card.className = "playlist-card";
    card.dataset.groupId = group.id;

    const readyCount = jobs.filter((j) => j.status === "ready").length;
    const activeCount = jobs.filter((j) => ["queued", "starting", "downloading", "recording", "processing", "transcoding"].includes(j.status)).length;
    const doneCount = jobs.filter((j) => j.status === "downloaded").length;
    const collapsed = state.collapsedPlaylists.has(group.id);

    const header = document.createElement("div");
    header.className = "playlist-card-header";

    const titleRow = document.createElement("div");
    titleRow.className = "playlist-card-title-row";

    const collapseBtn = document.createElement("button");
    collapseBtn.type = "button";
    collapseBtn.className = "playlist-collapse-btn";
    collapseBtn.textContent = collapsed ? "▸" : "▾";
    collapseBtn.onclick = () => {
        if (collapsed) state.collapsedPlaylists.delete(group.id);
        else state.collapsedPlaylists.add(group.id);
        renderQueue();
    };

    const title = document.createElement("div");
    title.className = "playlist-card-title";
    title.title = group.title;
    title.textContent = group.title;

    const summary = document.createElement("span");
    summary.className = "badge";
    const sParts = [`${jobs.length} items`];
    if (readyCount) sParts.push(`${readyCount} ready`);
    if (activeCount) sParts.push(`${activeCount} active`);
    if (doneCount) sParts.push(`${doneCount} saved`);
    summary.textContent = sParts.join(" · ");

    titleRow.append(collapseBtn, title, summary);

    const actions = document.createElement("div");
    actions.className = "playlist-card-actions";

    const downloadableCount = readyCount + doneCount;
    if (downloadableCount > 0) {
        const zipLink = document.createElement("a");
        zipLink.className = `btn btn-sm ${readyCount > 0 ? "btn-success" : "btn-secondary"}`;
        zipLink.href = `/api/playlists/${encodeURIComponent(group.id)}/zip`;
        zipLink.textContent = readyCount > 0
            ? `Download ZIP (${downloadableCount})`
            : `Download ZIP again (${downloadableCount})`;
        actions.appendChild(zipLink);
    }

    if (activeCount > 0) {
        const cancelAll = document.createElement("button");
        cancelAll.type = "button";
        cancelAll.className = "btn btn-danger-soft btn-sm";
        cancelAll.textContent = "Cancel all";
        cancelAll.onclick = () => apiAction(`/api/playlists/${group.id}/cancel`, "POST");
        actions.appendChild(cancelAll);
    }

    const dismissAll = document.createElement("button");
    dismissAll.type = "button";
    dismissAll.className = "btn btn-ghost btn-sm";
    dismissAll.textContent = "Dismiss all";
    dismissAll.onclick = () => apiAction(`/api/playlists/${group.id}`, "DELETE");
    actions.appendChild(dismissAll);

    header.append(titleRow, actions);
    card.appendChild(header);

    if (!collapsed) {
        const itemsWrap = document.createElement("div");
        itemsWrap.className = "playlist-card-items";
        const ordered = [...jobs].sort((a, b) => (a.playlist_index || 0) - (b.playlist_index || 0));
        for (const job of ordered) {
            itemsWrap.appendChild(createJobCard(job));
        }
        card.appendChild(itemsWrap);
    }

    return card;
}

function isEditingQueueInput() {
    const active = document.activeElement;
    if (!active) return false;
    const drawer = active.closest?.(".job-clip-drawer");
    if (!drawer) return false;
    const listEl = $("queue-list");
    if (!listEl || !listEl.contains(drawer)) return false;
    const jobId = drawer.dataset.clipJobId;
    return Boolean(jobId && state.jobs.has(jobId));
}

function queueSignature(jobsMap, playlistsMap) {
    const jobs = [...jobsMap.values()]
        .sort((a, b) => a.id.localeCompare(b.id))
        .map((j) => [
            j.id, j.status, j.status_detail || "", j.title || "", j.thumbnail || "",
            j.duration || 0, j.source_duration || 0, j.from_live ? 1 : 0, j.progress ?? "", j.downloaded_bytes || 0, j.total_bytes || 0,
            j.full_video_bytes || 0, j.speed || 0, j.eta ?? "", j.final_size || 0,
            j.original_size || 0, j.filename || "", j.has_original ? 1 : 0,
            j.transcoded_preset || "", j.transcode_speed || "", j.resumable ? 1 : 0,
            j.error || "", j.playlist_group_id || "", j.clip_start ?? "", j.clip_end ?? "",
        ]);
    const pls = [...playlistsMap.values()]
        .sort((a, b) => a.id.localeCompare(b.id))
        .map((p) => [p.id, p.title || ""]);
    return JSON.stringify([jobs, pls]);
}

function renderQueue({ force = false } = {}) {
    const listEl = $("queue-list");
    const allJobs = [...state.jobs.values()];
    $("queue-count").textContent = String(allJobs.length);
    $("empty-queue").classList.toggle("hidden", allJobs.length > 0);

    const hasClearable = allJobs.some((j) => ["downloaded", "cancelled", "failed"].includes(j.status));
    $("clear-finished-btn").classList.toggle("hidden", !hasClearable);

    state.lastQueueSig = queueSignature(state.jobs, state.playlists);

    // Never destroy the queue DOM while the user is typing inside a clip drawer (prevents closing mobile/tablet keyboards)
    if (!force && isEditingQueueInput()) {
        state.pendingQueueRender = true;
        for (const job of allJobs) {
            patchProgressInPlace(job);
        }
        return;
    }

    state.pendingQueueRender = false;
    listEl.innerHTML = "";
    if (allJobs.length === 0) return;

    // Group playlist jobs vs standalone jobs, ordered by most recent creation
    const byGroup = new Map();
    const standalone = [];

    for (const job of allJobs) {
        if (job.playlist_group_id && state.playlists.has(job.playlist_group_id)) {
            if (!byGroup.has(job.playlist_group_id)) byGroup.set(job.playlist_group_id, []);
            byGroup.get(job.playlist_group_id).push(job);
        } else {
            standalone.push(job);
        }
    }

    const topLevelItems = [];
    for (const job of standalone) {
        topLevelItems.push({ kind: "job", createdAt: job.created_at, rank: statusRank(job.status), data: job });
    }
    for (const [gid, jobs] of byGroup.entries()) {
        const group = state.playlists.get(gid);
        const minRank = Math.min(...jobs.map((j) => statusRank(j.status)));
        topLevelItems.push({ kind: "playlist", createdAt: group.created_at, rank: minRank, group, jobs });
    }

    topLevelItems.sort((a, b) => a.rank - b.rank || b.createdAt - a.createdAt);

    for (const item of topLevelItems) {
        if (item.kind === "playlist") {
            listEl.appendChild(createPlaylistCard(item.group, item.jobs));
        } else {
            listEl.appendChild(createJobCard(item.data));
        }
    }
}

async function apiAction(url, method, body = null) {
    try {
        const opts = { method, headers: {} };
        if (body !== null) {
            opts.headers["Content-Type"] = "application/json";
            opts.body = JSON.stringify(body);
        }
        const res = await fetch(url, opts);
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            showToast(err.detail || "Action failed.");
        }
    } catch {
        showToast("Network error performing action.");
    }
}

// ── Settings Rendering ────────────────────────────────────────────────────

function renderSettings() {
    const s = state.settings;
    const dot = $("version-dot");
    const verText = $("version-text");

    dot.classList.remove("updating", "error");
    if (s.updating) {
        dot.classList.add("updating");
        verText.textContent = `Updating (${s.ytdlp_channel})…`;
    } else {
        if (s.last_update_status === "error") dot.classList.add("error");
        verText.textContent = s.ytdlp_version ? `${s.ytdlp_channel} · ${s.ytdlp_version}` : `yt-dlp (${s.ytdlp_channel})`;
    }

    document.querySelectorAll("#channel-segmented [data-channel]").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.channel === s.ytdlp_channel);
        btn.disabled = Boolean(s.updating);
    });

    $("set-version").textContent = s.ytdlp_version || "Unknown";
    $("set-cron").textContent = s.update_cron || "0 4 * * *";
    $("set-next-update").textContent = formatDateTime(s.next_update_at);
    $("set-last-update").textContent = s.last_update_at
        ? `${formatDateTime(s.last_update_at)} (${s.last_update_status})`
        : "Not run yet";

    const msgEl = $("set-update-msg");
    if (s.last_update_message) {
        msgEl.textContent = s.last_update_message;
        msgEl.classList.remove("hidden");
    } else {
        msgEl.classList.add("hidden");
    }

    $("update-ytdlp-now-btn").disabled = Boolean(s.updating);
    $("update-ytdlp-now-btn").textContent = s.updating ? "Updating…" : "Check / Update now";

    if (s.max_concurrent_downloads) {
        const liveCap = s.max_live_duration_seconds ? ` · ${formatDurationLimit(s.max_live_duration_seconds)} live cap` : "";
        $("server-limits-summary").textContent =
            `Limits: ${s.max_concurrent_downloads} concurrent (${s.max_concurrent_per_site}/site) · ${s.max_concurrent_transcodes} HEVC transcode${liveCap}`;
    }

    updateLiveDurationWarning();
}

async function fetchSettings() {
    try {
        const res = await fetch("/api/settings", { cache: "no-store" });
        if (res.ok) {
            state.settings = await res.json();
            renderSettings();
        }
    } catch {}
}

// ── Cookies UI ────────────────────────────────────────────────────────────

function renderCookies() {
    const enabledCount =
        state.cookies.shared.filter((c) => c.enabled).length +
        state.cookies.private.filter((c) => c.enabled).length;
    const badge = $("cookies-count-badge");
    badge.textContent = String(enabledCount);
    badge.classList.toggle("hidden", enabledCount === 0);

    const renderList = (containerId, items, emptyText) => {
        const el = $(containerId);
        el.innerHTML = "";
        if (!items.length) {
            const empty = document.createElement("div");
            empty.className = "cookie-empty";
            empty.textContent = emptyText;
            el.appendChild(empty);
            return;
        }
        for (const item of items) {
            const row = document.createElement("div");
            row.className = "cookie-item";

            const info = document.createElement("div");
            info.className = "cookie-item-info";
            const name = document.createElement("div");
            name.className = "cookie-item-name";
            name.textContent = `${item.filename} (${item.cookie_count} cookies)`;

            const doms = document.createElement("div");
            doms.className = "cookie-item-domains";
            for (const d of item.domains) {
                const tag = document.createElement("span");
                tag.className = "badge";
                tag.textContent = d;
                doms.appendChild(tag);
            }
            info.append(name, doms);

            const actions = document.createElement("div");
            actions.className = "cookie-item-actions";

            const sw = document.createElement("label");
            sw.className = "switch";
            sw.title = item.enabled ? "Enabled for your downloads" : "Disabled";
            const cb = document.createElement("input");
            cb.type = "checkbox";
            cb.checked = Boolean(item.enabled);
            cb.onchange = async () => {
                const res = await fetch(`/api/cookies/${encodeURIComponent(item.id)}`, {
                    method: "PATCH",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ enabled: cb.checked }),
                });
                if (res.ok) {
                    state.cookies = await res.json();
                    renderCookies();
                }
            };
            const slider = document.createElement("span");
            slider.className = "switch-slider";
            sw.append(cb, slider);
            actions.appendChild(sw);

            if (!item.readonly) {
                const delBtn = document.createElement("button");
                delBtn.type = "button";
                delBtn.className = "btn btn-danger-soft btn-sm";
                delBtn.textContent = "Delete";
                delBtn.onclick = async () => {
                    const res = await fetch(`/api/cookies/${encodeURIComponent(item.filename)}`, { method: "DELETE" });
                    if (res.ok) {
                        state.cookies = await res.json();
                        renderCookies();
                        showToast(`Deleted ${item.filename}`);
                    }
                };
                actions.appendChild(delBtn);
            }

            row.append(info, actions);
            el.appendChild(row);
        }
    };

    renderList(
        "private-cookie-list",
        state.cookies.private,
        "No private cookie files uploaded yet."
    );
    renderList(
        "shared-cookie-list",
        state.cookies.shared,
        "No shared .txt cookie files found in the server's /cookies folder."
    );
}

async function fetchCookies() {
    try {
        const res = await fetch("/api/cookies", { cache: "no-store" });
        if (res.ok) {
            state.cookies = await res.json();
            renderCookies();
        }
    } catch {}
}

async function uploadCookieFiles(fileList) {
    if (!fileList || fileList.length === 0) return false;
    $("cookie-error").classList.add("hidden");
    const fd = new FormData();
    for (const file of fileList) {
        fd.append("files", file);
    }
    try {
        const res = await fetch("/api/cookies/upload", { method: "POST", body: fd });
        const data = await res.json();
        if (!res.ok) {
            throw new Error(data.detail || "Failed to upload cookies.");
        }
        state.cookies = data.cookies;
        renderCookies();
        showToast(`Uploaded ${data.uploaded.length} cookie file${data.uploaded.length === 1 ? "" : "s"}`);
        return true;
    } catch (err) {
        $("cookie-error").textContent = err.message;
        $("cookie-error").classList.remove("hidden");
        return false;
    }
}

function inferCookieFilename(rawText) {
    for (const rawLine of rawText.split(/\r?\n/)) {
        const line = rawLine.trim();
        if (!line) continue;
        const isHttpOnly = line.startsWith("#HttpOnly_");
        if (line.startsWith("#") && !isHttpOnly) continue;
        const effective = isHttpOnly ? line.slice("#HttpOnly_".length) : line;
        const parts = effective.split("\t");
        if (parts.length !== 7) continue;
        let dom = parts[0].trim().toLowerCase().replace(/^\.+/, "");
        if (dom.startsWith("www.")) dom = dom.slice(4);
        if (dom) {
            const labels = dom.split(".");
            const base = labels.length >= 2 ? labels.slice(-2).join(".") : dom;
            return `${base}.txt`;
        }
    }
    return "pasted_cookies.txt";
}

// ── SSE Connection ────────────────────────────────────────────────────────

let sseFallbackTimer = null;

function stopSseFallback() {
    if (sseFallbackTimer) {
        clearInterval(sseFallbackTimer);
        sseFallbackTimer = null;
    }
}

function startSseFallback() {
    if (sseFallbackTimer) return;
    sseFallbackTimer = setInterval(async () => {
        try {
            const res = await fetch("/api/queue", { cache: "no-store" });
            if (!res.ok) return;
            const snap = await res.json();
            const nextPlaylists = new Map();
            const nextJobs = new Map();
            for (const pl of snap.playlists || []) nextPlaylists.set(pl.id, pl);
            for (const job of snap.jobs || []) nextJobs.set(job.id, job);
            const sig = queueSignature(nextJobs, nextPlaylists);
            if (sig === state.lastQueueSig) return;
            state.playlists = nextPlaylists;
            state.jobs = nextJobs;
            renderQueue();
        } catch {}
    }, 2000);
}

function connectSSE() {
    if (state.eventSource) state.eventSource.close();
    const es = new EventSource("/api/events");
    state.eventSource = es;

    es.onopen = () => {
        $("sse-status").classList.add("hidden");
        stopSseFallback();
    };

    es.onerror = () => {
        $("sse-status").classList.remove("hidden");
        startSseFallback();
    };

    es.addEventListener("snapshot", (e) => {
        const snap = JSON.parse(e.data);
        const nextPlaylists = new Map();
        const nextJobs = new Map();
        for (const pl of snap.playlists || []) nextPlaylists.set(pl.id, pl);
        for (const job of snap.jobs || []) nextJobs.set(job.id, job);
        if (snap.settings) {
            state.settings = snap.settings;
            renderSettings();
        }
        const sig = queueSignature(nextJobs, nextPlaylists);
        state.playlists = nextPlaylists;
        state.jobs = nextJobs;
        if (sig !== state.lastQueueSig || $("queue-list").children.length === 0) {
            renderQueue();
        }
    });

    es.addEventListener("job_updated", (e) => {
        const job = JSON.parse(e.data);
        state.jobs.set(job.id, job);
        if (!patchProgressInPlace(job)) {
            renderQueue();
        }
    });

    es.addEventListener("job_removed", (e) => {
        const { id } = JSON.parse(e.data);
        state.jobs.delete(id);
        renderQueue();
    });

    es.addEventListener("playlist_added", (e) => {
        const pl = JSON.parse(e.data);
        state.playlists.set(pl.id, pl);
        renderQueue();
    });

    es.addEventListener("playlist_removed", (e) => {
        const { id } = JSON.parse(e.data);
        state.playlists.delete(id);
        state.collapsedPlaylists.delete(id);
        renderQueue();
    });

    es.addEventListener("settings_updated", (e) => {
        state.settings = JSON.parse(e.data);
        renderSettings();
    });
}

// ── Form Submission ───────────────────────────────────────────────────────

async function handleSubmit(e) {
    e.preventDefault();
    const url = $("url-input").value.trim();
    if (!isValidUrl(url)) return;

    $("form-error").classList.add("hidden");

    // If this looks like a playlist URL and the selection window hasn't loaded yet,
    // wait for probe and show the playlist selector instead of blindly downloading!
    const probeReadyForUrl = Boolean(state.probeData && state.lastProbedUrl === url);
    if (!probeReadyForUrl && looksLikePlaylistUrl(url)) {
        clearTimeout(state.probeDebounce);
        const btn = $("submit-btn");
        const label = $("submit-btn-label");
        btn.disabled = true;
        label.textContent = "Loading playlist…";

        const data = await runProbe(url);
        if ($("url-input").value.trim() !== url) return;
        updateSubmitLabel();

        if (data && (data.type === "playlist" || data.type === "video_in_playlist")) {
            const previewEl = $("probe-preview");
            previewEl.classList.remove("highlight-pulse");
            void previewEl.offsetWidth;
            previewEl.classList.add("highlight-pulse");
            previewEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
            showToast("Playlist loaded — choose your selection, then click Download");
            return;
        }
        if (!data && isPurePlaylistUrl(url)) {
            $("form-error").textContent = "Could not load playlist entries. Please check the URL or cookies and try again.";
            $("form-error").classList.remove("hidden");
            return;
        }
    }

    const playlistActive = isPlaylistActive();
    const liveActive = !playlistActive && isLiveSelected();

    let maxDurationSeconds = null;
    if (liveActive) {
        const durChoice = $("live-duration-select").value;
        if (durChoice === "custom") {
            maxDurationSeconds = parseDurationInputSeconds($("live-custom-duration").value);
            if (!maxDurationSeconds || maxDurationSeconds < 10) {
                $("form-error").textContent = "Please enter a valid livestream duration (e.g. 45:00 or 30 for minutes).";
                $("form-error").classList.remove("hidden");
                return;
            }
        } else if (durChoice) {
            maxDurationSeconds = Number(durChoice);
        }
    }

    const payload = {
        url,
        mode: state.mode,
        resolution: $("resolution-select").value,
        video_container: $("container-select").value,
        audio_format: $("audio-format-select").value,
        transcode_preset: state.mode === "video" ? $("transcode-select").value : "none",
        clip_start: !playlistActive && !liveActive && $("toggle-clip-btn").classList.contains("active") ? $("clip-start").value.trim() || null : null,
        clip_end: !playlistActive && !liveActive && $("toggle-clip-btn").classList.contains("active") ? $("clip-end").value.trim() || null : null,
        exact_cut: !playlistActive && !liveActive && $("toggle-clip-btn").classList.contains("active") ? $("clip-exact").checked : false,
        is_live: liveActive,
        live_from_start: liveActive && state.liveStart === "dvr",
        max_duration_seconds: maxDurationSeconds,
        download_playlist: playlistActive,
        playlist_title: playlistActive ? state.probeData?.playlist?.title : null,
        playlist_entries: playlistActive ? getSelectedPlaylistEntries() : null,
        title: !playlistActive ? state.probeData?.single?.title || null : null,
        thumbnail: !playlistActive ? state.probeData?.single?.thumbnail || null : null,
        duration: !playlistActive ? state.probeData?.single?.duration || null : null,
    };

    try {
        const res = await fetch("/api/downloads", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (!res.ok) {
            const detail = Array.isArray(data.detail)
                ? data.detail.map((d) => d.msg || String(d)).join("; ")
                : data.detail;
            throw new Error(detail || "Failed to start download.");
        }

        const maxLiveLimit = getMaxLiveDurationSeconds();
        if (liveActive && maxDurationSeconds && maxLiveLimit && maxDurationSeconds > maxLiveLimit) {
            showToast(`Recording started — duration capped at server limit (${formatDurationLimit(maxLiveLimit)})`);
        }

        // Immediately clear URL box & reset probe/clip/live inputs for rapid next-link pasting
        $("url-input").value = "";
        $("clear-url-btn").classList.add("hidden");
        $("clip-start").value = "";
        $("clip-end").value = "";
        $("clip-exact").checked = false;
        $("clip-drawer").classList.add("hidden");
        $("toggle-clip-btn").classList.remove("active");
        $("live-drawer").classList.add("hidden");
        $("toggle-live-btn").classList.remove("active");
        $("live-duration-select").value = "";
        $("live-custom-duration").value = "";
        $("live-custom-wrap").classList.add("hidden");
        state.liveStart = "now";
        document.querySelectorAll("[data-live-start]").forEach((b) => {
            b.classList.toggle("active", b.dataset.liveStart === "now");
        });
        state.liveAutoActivated = false;
        resetProbeUI();
        $("url-input").focus();

        // Optimistically insert returned jobs/playlist while SSE streams progress
        if (data.playlist) state.playlists.set(data.playlist.id, data.playlist);
        for (const job of data.jobs || []) state.jobs.set(job.id, job);
        renderQueue();
    } catch (err) {
        $("form-error").textContent = err.message;
        $("form-error").classList.remove("hidden");
    }
}

// ── Event Wiring & Boot ───────────────────────────────────────────────────

function openModal(id) {
    $(id).classList.remove("hidden");
}

function closeModal(id) {
    $(id).classList.add("hidden");
}

function setupEventListeners() {
    // Theme controls
    setTheme(getTheme());
    $("theme-toggle-btn").onclick = () => setTheme(getTheme() === "dark" ? "light" : "dark");
    document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
        btn.onclick = () => setTheme(btn.dataset.themeChoice);
    });

    // Modals
    $("open-settings-btn").onclick = () => openModal("settings-modal");
    $("version-pill").onclick = () => openModal("settings-modal");
    $("open-cookies-btn").onclick = () => {
        fetchCookies();
        openModal("cookies-modal");
    };
    document.querySelectorAll("[data-close]").forEach((btn) => {
        btn.onclick = () => closeModal(btn.dataset.close);
    });
    document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
        backdrop.onclick = (e) => {
            if (e.target === backdrop) backdrop.classList.add("hidden");
        };
    });
    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
            closeModal("settings-modal");
            closeModal("cookies-modal");
            if (state.openTranscodeMenuId) {
                state.openTranscodeMenuId = null;
                renderQueue();
            }
        }
    });
    document.addEventListener("click", () => {
        if (state.openTranscodeMenuId) {
            state.openTranscodeMenuId = null;
            renderQueue();
        }
    });

    // URL input & paste auto-probe
    const urlInput = $("url-input");
    urlInput.addEventListener("input", () => scheduleProbe(false));
    urlInput.addEventListener("paste", () => setTimeout(() => scheduleProbe(true), 0));
    $("clear-url-btn").onclick = () => {
        urlInput.value = "";
        $("clear-url-btn").classList.add("hidden");
        resetProbeUI();
        urlInput.focus();
    };
    $("download-form").addEventListener("submit", handleSubmit);

    // Mode & format preferences persisted in localStorage
    function saveFormatPrefs() {
        try {
            localStorage.setItem("ytdlp_prefs", JSON.stringify({
                mode: state.mode,
                video_container: $("container-select").value,
                audio_format: $("audio-format-select").value,
            }));
        } catch {}
    }

    function applyMode(mode) {
        state.mode = mode === "audio" ? "audio" : "video";
        document.querySelectorAll("[data-mode]").forEach((b) => b.classList.toggle("active", b.dataset.mode === state.mode));
        $("video-options").classList.toggle("hidden", state.mode !== "video");
        $("audio-options").classList.toggle("hidden", state.mode !== "audio");
    }

    try {
        const saved = JSON.parse(localStorage.getItem("ytdlp_prefs") || "null");
        if (saved && typeof saved === "object") {
            if (saved.mode) applyMode(saved.mode);
            if (saved.video_container && [...$("container-select").options].some((o) => o.value === saved.video_container)) {
                $("container-select").value = saved.video_container;
            }
            if (saved.audio_format && [...$("audio-format-select").options].some((o) => o.value === saved.audio_format)) {
                $("audio-format-select").value = saved.audio_format;
            }
        }
    } catch {}

    // Mode toggle (Video / Audio)
    document.querySelectorAll("[data-mode]").forEach((btn) => {
        btn.onclick = () => {
            applyMode(btn.dataset.mode);
            saveFormatPrefs();
            if (state.probeData) renderProbePreview();
        };
    });
    $("container-select").addEventListener("change", saveFormatPrefs);
    $("audio-format-select").addEventListener("change", saveFormatPrefs);
    $("resolution-select").addEventListener("change", renderPreDownloadClipTimeline);
    $("clip-start").addEventListener("input", renderPreDownloadClipTimeline);
    $("clip-end").addEventListener("input", renderPreDownloadClipTimeline);

    // Clip & Live drawers
    $("toggle-clip-btn").onclick = () => {
        if ($("toggle-clip-btn").disabled) return;
        const active = !$("toggle-clip-btn").classList.contains("active");
        $("toggle-clip-btn").classList.toggle("active", active);
        $("clip-drawer").classList.toggle("hidden", !active);
        if (active) {
            $("toggle-live-btn").classList.remove("active");
            $("live-drawer").classList.add("hidden");
            state.liveAutoActivated = false;
        }
        updateOptionToggles();
        updateSubmitLabel();
        renderPreDownloadClipTimeline();
    };
    $("toggle-live-btn").onclick = () => {
        if ($("toggle-live-btn").disabled) return;
        const active = !$("toggle-live-btn").classList.contains("active");
        $("toggle-live-btn").classList.toggle("active", active);
        $("live-drawer").classList.toggle("hidden", !active);
        if (state.probeData?.single?.is_live && !isPlaylistActive()) {
            state.liveAutoActivated = active;
        } else {
            state.liveAutoActivated = false;
        }
        if (active) {
            $("toggle-clip-btn").classList.remove("active");
            $("clip-drawer").classList.add("hidden");
        }
        updateOptionToggles();
        updateSubmitLabel();
        renderPreDownloadClipTimeline();
        updateLiveDurationWarning();
    };
    document.querySelectorAll("[data-live-start]").forEach((btn) => {
        btn.onclick = () => {
            state.liveStart = btn.dataset.liveStart;
            document.querySelectorAll("[data-live-start]").forEach((b) => b.classList.toggle("active", b === btn));
        };
    });
    $("live-duration-select").onchange = () => {
        const isCustom = $("live-duration-select").value === "custom";
        $("live-custom-wrap").classList.toggle("hidden", !isCustom);
        if (isCustom) $("live-custom-duration").focus();
        updateLiveDurationWarning();
    };
    $("live-custom-duration").addEventListener("input", updateLiveDurationWarning);
    updateOptionToggles();
    updateLiveDurationWarning();

    // Playlist scope & selection
    document.querySelectorAll("[data-scope]").forEach((btn) => {
        btn.onclick = () => {
            state.playlistScope = btn.dataset.scope;
            renderProbePreview();
        };
    });
    $("playlist-select-all").onclick = () => {
        document.querySelectorAll(".playlist-entry-checkbox").forEach((cb) => { cb.checked = true; });
        updatePlaylistSelectionSummary();
    };
    $("playlist-deselect-all").onclick = () => {
        document.querySelectorAll(".playlist-entry-checkbox").forEach((cb) => { cb.checked = false; });
        updatePlaylistSelectionSummary();
    };

    // Clear finished button
    $("clear-finished-btn").onclick = async () => {
        const targets = [...state.jobs.values()].filter((j) => ["downloaded", "cancelled", "failed"].includes(j.status));
        await Promise.all(targets.map((j) => apiAction(`/api/downloads/${j.id}`, "DELETE")));
    };

    // Settings actions
    document.querySelectorAll("#channel-segmented [data-channel]").forEach((btn) => {
        btn.onclick = async () => {
            const channel = btn.dataset.channel;
            if (channel === state.settings.ytdlp_channel) return;
            const res = await fetch("/api/settings", {
                method: "PATCH",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ ytdlp_channel: channel }),
            });
            if (res.ok) {
                state.settings = await res.json();
                renderSettings();
                showToast(`Switching yt-dlp to ${channel}…`);
            }
        };
    });
    $("update-ytdlp-now-btn").onclick = async () => {
        const res = await fetch("/api/settings/update-now", { method: "POST" });
        if (res.ok) {
            state.settings = await res.json();
            renderSettings();
            showToast("Checking for yt-dlp updates…");
        }
    };

    // Cookie upload & drag-drop
    const dz = $("cookie-dropzone");
    const fileInput = $("cookie-file-input");
    $("cookie-browse-btn").onclick = () => fileInput.click();
    fileInput.onchange = () => {
        uploadCookieFiles(fileInput.files);
        fileInput.value = "";
    };
    dz.addEventListener("dragover", (e) => {
        e.preventDefault();
        dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
        e.preventDefault();
        dz.classList.remove("dragover");
        uploadCookieFiles(e.dataTransfer.files);
    });

    // Paste Netscape cookies directly (for Cookie-Editor & cookies.txt Copy)
    const pasteBox = $("cookie-paste-box");
    const pasteName = $("cookie-paste-name");
    const pasteInput = $("cookie-paste-input");
    const pasteToggleBtn = $("cookie-paste-toggle-btn");
    const pasteSaveBtn = $("cookie-paste-save-btn");
    const pasteCancelBtn = $("cookie-paste-cancel-btn");
    if (pasteToggleBtn && pasteBox) {
        pasteToggleBtn.onclick = () => {
            const willShow = pasteBox.classList.contains("hidden");
            pasteBox.classList.toggle("hidden", !willShow);
            $("cookie-error").classList.add("hidden");
            if (willShow) pasteInput.focus();
        };
    }
    if (pasteCancelBtn && pasteBox) {
        pasteCancelBtn.onclick = () => {
            pasteBox.classList.add("hidden");
            pasteInput.value = "";
            pasteName.value = "";
            $("cookie-error").classList.add("hidden");
        };
    }
    if (pasteSaveBtn && pasteBox) {
        pasteSaveBtn.onclick = async () => {
            const raw = pasteInput.value;
            if (!raw.trim()) {
                $("cookie-error").textContent = "Please paste Netscape cookies.txt content first.";
                $("cookie-error").classList.remove("hidden");
                return;
            }
            let filename = pasteName.value.trim();
            if (!filename) {
                filename = inferCookieFilename(raw);
            } else if (!filename.toLowerCase().endsWith(".txt")) {
                filename += ".txt";
            }
            const file = new File([raw], filename, { type: "text/plain" });
            const ok = await uploadCookieFiles([file]);
            if (ok) {
                pasteInput.value = "";
                pasteName.value = "";
                pasteBox.classList.add("hidden");
            }
        };
    }

    // Cookie export guide tabs & CLI copy button
    function activateGuideTab(target) {
        document.querySelectorAll("[data-guide-tab]").forEach((t) => {
            const active = t.dataset.guideTab === target;
            t.classList.toggle("active", active);
            t.setAttribute("aria-selected", active ? "true" : "false");
        });
        document.querySelectorAll("[data-guide-panel]").forEach((panel) => {
            panel.classList.toggle("hidden", panel.dataset.guidePanel !== target);
        });
    }
    document.querySelectorAll("[data-guide-tab]").forEach((tab) => {
        tab.onclick = () => activateGuideTab(tab.dataset.guideTab);
    });
    document.querySelectorAll("[data-jump-guide-tab]").forEach((btn) => {
        btn.onclick = () => activateGuideTab(btn.dataset.jumpGuideTab);
    });
    const copyCliBtn = $("copy-cli-cookie-btn");
    if (copyCliBtn) {
        copyCliBtn.onclick = async () => {
            const text = $("cli-cookie-cmd")?.textContent || "";
            if (!text) return;
            let copied = false;
            try {
                if (navigator.clipboard && window.isSecureContext) {
                    await navigator.clipboard.writeText(text);
                    copied = true;
                }
            } catch {}
            if (!copied) {
                try {
                    const ta = document.createElement("textarea");
                    ta.value = text;
                    ta.setAttribute("readonly", "");
                    ta.style.position = "fixed";
                    ta.style.opacity = "0";
                    document.body.appendChild(ta);
                    ta.select();
                    copied = document.execCommand("copy");
                    ta.remove();
                } catch {}
            }
            if (copied) {
                copyCliBtn.textContent = "Copied!";
                setTimeout(() => { copyCliBtn.textContent = "Copy"; }, 1800);
            } else {
                showToast("Select and copy the command manually");
            }
        };
    }
}

async function boot() {
    setupEventListeners();
    fetchSettings();
    fetchCookies();
    connectSSE();
}

boot();
