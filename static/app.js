/* Clipper — Minimal Modern Frontend Controller */
(() => {
  const $ = (id) => document.getElementById(id);
  const BITRATE_PRESETS = [8, 10, 12, 15, 18, 20, 25];

  const state = {
    view: "studio",
    batch: false,
    height: 1080,
    bitrate: 15,
    before: 30,
    after: 30,
    top: 10,
    sensitivity: 2,
    lag: 4,
    min_msgs: 4,
    hype_boost: 1.5,
    bin_s: 5,
    hype_only: false,
    fill_clips: true,
    sep: 60,
    mode: "chat",
    auto_clip: true,
    max_workers: 2,
    extra_keywords: [],
    activeJobId: null,
    activeJob: null,
    expandedPeak: null,
    jobPollTimer: null,
    livePollTimer: null,
    redetectTimer: null,
    tuneOpen: true,
    libFilter: "",
    clips: [],
    jobs: [],
    monitors: [],
  };

  const SIZE_PRESETS = {
    small:  { min_msgs: 1, sensitivity: 0.9, hype_boost: 2.5, bin_s: 15, lag: 5, hype_only: true },
    medium: { min_msgs: 3, sensitivity: 1.6, hype_boost: 1.5, bin_s: 10, lag: 4, hype_only: false },
    large:  { min_msgs: 6, sensitivity: 2.2, hype_boost: 1.0, bin_s: 5,  lag: 4, hype_only: false },
  };

  // ---------------- Utilities ---------------- //

  function fmt(sec) {
    sec = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    return (h ? h + ":" : "") + String(m).padStart(h ? 2 : 1, "0") + ":" + String(s).padStart(2, "0");
  }

  function fmtBytes(b) {
    if (!b) return "";
    if (b >= 1e9) return (b / 1e9).toFixed(2) + " GB";
    if (b >= 1e6) return (b / 1e6).toFixed(1) + " MB";
    return Math.round(b / 1e3) + " KB";
  }

  function detectPlat(url) {
    const u = (url || "").toLowerCase();
    if (u.includes("twitch.tv")) return "twitch";
    if (u.includes("youtube.com") || u.includes("youtu.be")) return "youtube";
    if (u.includes("kick.com")) return "kick";
    return "";
  }

  function esc(str) {
    return String(str ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function toast(msg) {
    const el = document.createElement("div");
    el.className = "toast";
    el.textContent = msg;
    $("toasts").appendChild(el);
    setTimeout(() => { el.style.opacity = "0"; setTimeout(() => el.remove(), 220); }, 3200);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const text = await res.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { data = { detail: text }; }
    if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
    return data;
  }

  // ---------------- Theme ---------------- //

  function initTheme() {
    const saved = localStorage.getItem("clipper-theme") || "dark";
    applyTheme(saved);
    $("theme-toggle").onclick = () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      applyTheme(next);
      localStorage.setItem("clipper-theme", next);
    };
  }

  function applyTheme(t) {
    document.documentElement.dataset.theme = t;
    $("theme-label").textContent = t === "dark" ? "Light mode" : "Dark mode";
  }

  // ---------------- Navigation ---------------- //

  function switchView(view) {
    state.view = view;
    document.querySelectorAll("#nav .nav-item").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === view);
    });
    document.querySelectorAll(".view").forEach((s) => s.classList.add("hidden"));
    $(`view-${view}`).classList.remove("hidden");
    closePopovers();
    if (view === "queue") refreshQueue();
    if (view === "library") refreshLibrary();
    if (view === "live") refreshLive();
    if (view === "settings") syncSettingsUI();
  }

  // ---------------- Controls Sync ---------------- //

  function renderBitratePresets(containerId, activeVal, onSelect) {
    const el = $(containerId);
    el.innerHTML = BITRATE_PRESETS.map((v) =>
      `<button type="button" class="${Number(activeVal) === v ? "active" : ""}" data-br="${v}">${v}${v === 15 ? "*" : ""}</button>`
    ).join("");
    el.querySelectorAll("button").forEach((b) => {
      b.onclick = () => onSelect(Number(b.dataset.br));
    });
  }

  function setBitrate(val) {
    const v = Math.max(2, Math.min(50, Math.round(Number(val) * 2) / 2 || 15));
    state.bitrate = v;
    syncStudioControls();
  }

  function setHeight(h) {
    state.height = Number(h) <= 720 ? 720 : 1080;
    syncStudioControls();
  }

  function syncStudioControls() {
    document.querySelectorAll("#res-seg button").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.res) === state.height);
    });
    $("br-trigger").textContent = `${state.bitrate} Mbps`;
    $("br-custom").value = state.bitrate;
    renderBitratePresets("br-presets", state.bitrate, (v) => {
      setBitrate(v);
      closePopovers();
    });
    $("win-label").textContent = `−${state.before}s / +${state.after}s`;
    $("opt-before").value = state.before;
    $("opt-after").value = state.after;
    $("opt-top").value = state.top;
    $("opt-sens").value = state.sensitivity;
    $("opt-lag").value = state.lag;
    $("opt-minm").value = state.min_msgs;

    // Inline Sliders
    $("sl-minm").value = Math.min(20, Math.max(1, state.min_msgs));
    $("val-minm").textContent = `${state.min_msgs} ${state.min_msgs === 1 ? "msg" : "msgs"}`;
    $("sl-sens").value = Math.min(4.5, Math.max(0.4, state.sensitivity));
    $("val-sens").textContent = `${Number(state.sensitivity).toFixed(1)}z`;
    $("sl-boost").value = Math.min(4, Math.max(0, state.hype_boost));
    $("val-boost").textContent = `${Number(state.hype_boost).toFixed(2).replace(/\.00$/, ".0")}×`;
    $("sl-bin").value = Math.min(30, Math.max(5, state.bin_s));
    $("val-bin").textContent = `${state.bin_s}s`;
    $("sl-top").value = Math.min(30, Math.max(1, state.top));
    $("val-top").textContent = `${state.top}`;
    $("sl-lag").value = Math.min(15, Math.max(0, state.lag));
    $("val-lag").textContent = `${state.lag}s`;
    $("hype-only-sw").classList.toggle("on", !!state.hype_only);
    $("fill-clips-sw").classList.toggle("on", !!state.fill_clips);
    $("tune-summary").textContent = `${state.min_msgs}+ · ${Number(state.sensitivity).toFixed(1)}z`;
    $("tune-panel").classList.toggle("hidden", !state.tuneOpen);
    $("tune-toggle").classList.toggle("active", state.tuneOpen);
    $("live-tune-badge").classList.toggle("hidden", !(state.activeJob && state.activeJob.can_redetect));

    // Highlight matching stream-size preset pill
    document.querySelectorAll("#size-presets button").forEach((b) => {
      const p = SIZE_PRESETS[b.dataset.preset];
      const match = p && p.min_msgs === state.min_msgs && Math.abs(p.sensitivity - state.sensitivity) < 0.05 && p.bin_s === state.bin_s;
      b.classList.toggle("active", !!match);
    });

    document.querySelectorAll("#mode-seg button").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === state.mode);
    });
    $("auto-clip-sw").classList.toggle("on", state.auto_clip);
    $("btn-go-label").textContent = state.batch
      ? "Queue Batch"
      : (state.auto_clip ? "Analyze & Clip" : "Analyze");
    const spec = `${state.height}p · ${state.bitrate} Mbps · −${state.before}s/+${state.after}s`;
    $("live-spec-tag").textContent = spec;
    $("clip-spec-hint").textContent = `Next cut: ${state.height}p · ${state.bitrate} Mbps`;
  }

  function syncSettingsUI() {
    document.querySelectorAll("#set-res button").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.res) === state.height);
    });
    $("set-br-range").value = Math.min(30, Math.max(4, state.bitrate));
    $("set-br-val").textContent = `${state.bitrate} Mbps`;
    renderBitratePresets("set-br-presets", state.bitrate, (v) => {
      state.bitrate = v;
      syncSettingsUI();
      syncStudioControls();
    });
    $("set-before").value = state.before;
    $("set-after").value = state.after;
    $("set-autoclip-sw").classList.toggle("on", state.auto_clip);
    document.querySelectorAll("#set-mode button").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === state.mode);
    });
    $("set-sens").value = state.sensitivity;
    $("set-minm").value = state.min_msgs;
    $("set-boost-range").value = Math.min(4, Math.max(0, state.hype_boost));
    $("set-boost-val").textContent = `${Number(state.hype_boost).toFixed(2).replace(/\.00$/, ".0")}×`;
    $("set-bin-range").value = Math.min(30, Math.max(5, state.bin_s));
    $("set-bin-val").textContent = `${state.bin_s}s`;
    $("set-hypeonly-sw").classList.toggle("on", !!state.hype_only);
    $("set-lag").value = state.lag;
    $("set-sep").value = state.sep;
    $("set-top").value = state.top;
    $("set-workers").value = state.max_workers;
    $("set-keywords").value = (state.extra_keywords || []).join(", ");
  }

  function closePopovers() {
    $("br-pop").classList.add("hidden");
    $("win-pop").classList.add("hidden");
  }

  function updatePlatBadge(inputEl, badgeEl) {
    const plat = detectPlat(inputEl.value);
    if (plat) {
      badgeEl.textContent = plat;
      badgeEl.className = `plat-chip ${plat}`;
    } else {
      badgeEl.className = "plat-chip hidden";
    }
  }

  // ---------------- Studio Flow ---------------- //

  function setStudioAlert(msg, kind = "err") {
    const el = $("studio-alert");
    if (!msg) { el.innerHTML = ""; return; }
    el.innerHTML = `<div class="alert ${kind}">${esc(msg)}</div>`;
  }

  async function startAnalyze() {
    setStudioAlert("");
    const common = {
      height: state.height,
      bitrate_mbps: state.bitrate,
      before: state.before,
      after: state.after,
      top: state.top,
      sensitivity: state.sensitivity,
      lag: state.lag,
      min_msgs: state.min_msgs,
      hype_boost: state.hype_boost,
      bin_s: state.bin_s,
      hype_only: state.hype_only,
      fill_clips: state.fill_clips,
      sep: state.sep,
      mode: state.mode,
      auto_clip: state.auto_clip,
    };

    try {
      $("btn-go").disabled = true;
      if (state.batch) {
        const urls = $("vod-batch").value.split(/\r?\n/).map((u) => u.trim()).filter(Boolean);
        if (!urls.length) throw new Error("Paste at least one VOD link.");
        const res = await api("/api/batch", {
          method: "POST",
          body: JSON.stringify({ urls, ...common }),
        });
        toast(`Queued ${res.jobs.length} VOD${res.jobs.length === 1 ? "" : "s"} for auto-clipping`);
        if (res.errors && res.errors.length) {
          setStudioAlert(`${res.errors.length} URL(s) skipped: ${res.errors[0].error}`, "warn");
        }
        $("vod-batch").value = "";
        if (res.jobs.length) {
          state.activeJobId = res.jobs[0];
          switchView("queue");
        }
      } else {
        const url = $("vod-url").value.trim();
        if (!url) throw new Error("Paste a Twitch, YouTube, or Kick VOD link first.");
        const res = await api("/api/analyze", {
          method: "POST",
          body: JSON.stringify({ url, ...common }),
        });
        state.activeJobId = res.job;
        state.expandedPeak = null;
        $("studio-empty").classList.add("hidden");
        $("studio-results").classList.add("hidden");
        pollActiveJob();
      }
    } catch (e) {
      setStudioAlert(e.message, "err");
    } finally {
      $("btn-go").disabled = false;
    }
  }

  async function pollActiveJob() {
    clearTimeout(state.jobPollTimer);
    if (!state.activeJobId) return;
    try {
      const j = await api(`/api/job/${state.activeJobId}`);
      state.activeJob = j;
      renderPipeline(j);
      if (j.status === "error" || j.status === "cancelled") {
        setStudioAlert(j.error || "Job stopped.", "err");
        return;
      }
      if (j.status === "done") {
        if (j.note) setStudioAlert(j.note, "warn");
        syncStudioControls();
        renderResults(j);
        // Keep polling while auto-clips are still encoding
        if ((j.clips_active || 0) > 0) {
          state.jobPollTimer = setTimeout(pollActiveJob, 2500);
        } else {
          refreshBadges();
        }
      } else {
        state.jobPollTimer = setTimeout(pollActiveJob, 1800);
      }
    } catch (e) {
      setStudioAlert(e.message, "err");
    }
  }

  function renderPipeline(j) {
    const el = $("studio-pipeline");
    el.classList.remove("hidden");
    const stages = ["metadata", "chat", "detect", "done"];
    const curIdx = j.stage === "audio" ? 1 : stages.indexOf(j.stage);
    const activeClips = j.clips_active || 0;
    const readyClips = j.clips_ready || 0;
    const totalPeaks = (j.peaks || []).length;

    let label = j.status;
    let spin = j.status !== "done" && j.status !== "error" && j.status !== "cancelled";
    if (j.status === "done") {
      if (activeClips > 0) {
        label = `Auto-clipping ${readyClips}/${totalPeaks} complete (${activeClips} in progress)...`;
        spin = true;
      } else if (totalPeaks > 0) {
        label = `Done — ${readyClips}/${totalPeaks} clipped · ${j.total?.toLocaleString() || 0} ${j.unit || ""}`;
      } else {
        label = "No hype spikes met your threshold. Try lowering Sensitivity or Min msgs.";
      }
    }

    el.innerHTML = `
      <div class="pipeline">
        <div class="pipeline-top">
          <div style="display:flex;align-items:center;gap:10px;min-width:0">
            ${spin ? '<span class="spinner"></span>' : '<span class="dot"></span>'}
            <span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(label)}</span>
          </div>
          ${j.status !== "done" && j.status !== "error" && j.status !== "cancelled"
            ? `<button class="btn btn-sm btn-ghost" id="btn-cancel-active" type="button">Cancel</button>`
            : ""}
        </div>
        <div class="steps">
          ${stages.map((_, i) => `<div class="step ${i < curIdx || j.status === "done" ? "done" : i === curIdx ? "active" : ""}"></div>`).join("")}
        </div>
      </div>`;

    const cancelBtn = $("btn-cancel-active");
    if (cancelBtn) {
      cancelBtn.onclick = async () => {
        await api(`/api/job/${j.id}/cancel`, { method: "POST" });
        pollActiveJob();
      };
    }
  }

  function renderResults(j) {
    $("studio-empty").classList.add("hidden");
    $("studio-results").classList.remove("hidden");

    const plat = j.platform || "unknown";
    const rp = $("res-plat");
    rp.textContent = plat;
    rp.className = `plat-chip ${plat}`;
    $("res-title").textContent = j.title || j.url;
    $("res-stats").textContent = `${j.peaks.length} hype moments · ${j.total?.toLocaleString() || 0} ${j.unit || ""}`;
    $("moments-count").textContent = `Hype Moments (${j.peaks.length})`;

    const rem = (j.peaks || []).filter((p) => !["ready", "queued", "cutting"].includes(p.clip_status)).length;
    $("btn-clip-all").classList.toggle("hidden", rem === 0);
    $("btn-clip-all").textContent = rem > 1 ? `Clip all (${rem})` : "Clip remaining";

    renderTimeline(j);

    const list = $("moments-list");
    if (!j.peaks.length) {
      list.innerHTML = `<div class="empty"><p>No spikes found yet. Enable <b>Fill up to target</b> or click anywhere on the timeline above to add clip moments.</p></div>`;
      return;
    }

    list.innerHTML = j.peaks.map((p, i) => {
      const s = Math.max(0, p.time - (p.before ?? state.before));
      const e = p.time + (p.after ?? state.after);
      const st = p.clip_status || "idle";
      let statusBadge = "";
      if (st === "ready") statusBadge = `<span class="tag ok">Ready ${p.height || state.height}p · ${p.bitrate_mbps || state.bitrate}M</span>`;
      else if (st === "cutting") statusBadge = `<span class="tag warn">Cutting…</span>`;
      else if (st === "queued") statusBadge = `<span class="tag">Queued</span>`;
      else if (st === "error") statusBadge = `<span class="tag err">Failed</span>`;

      let srcBadge = "";
      if (p.source === "manual") srcBadge = `<span class="tag">manual</span>`;
      else if (p.source === "top_moment") srcBadge = `<span class="tag">top moment</span>`;
      else if (p.source === "hybrid") srcBadge = `<span class="tag">audio spike</span>`;

      const kws = (p.keywords || []).filter((k) => k !== "manual").map((k) => `<span class="tag">${esc(k)}</span>`).join("");
      const expanded = state.expandedPeak === i && p.clip_url;

      return `
        <div class="moment" id="moment-${i}">
          <div class="moment-row">
            <div class="moment-left">
              <div class="moment-idx">${String(i + 1).padStart(2, "0")}</div>
              <div style="min-width:0">
                <div>
                  <span class="moment-time">${fmt(p.time)}</span>
                  <span class="moment-range">${fmt(s)} – ${fmt(e)}</span>
                </div>
                <div class="kw-row">
                  ${p.source === "manual" ? "" : `<span class="tag score">z ${p.score}</span>`}
                  ${p.msgs ? `<span class="tag mono">${p.msgs} msgs</span>` : ""}
                  ${srcBadge}
                  ${kws}
                  ${statusBadge}
                </div>
                ${st === "error" && p.clip_error ? `<div class="subtle" style="font-size:11.5px;color:var(--err);margin-top:4px">${esc(p.clip_error)}</div>` : ""}
              </div>
            </div>
            <div class="moment-actions">
              ${p.clip_url ? `<button class="btn btn-sm" data-play="${i}" type="button">${expanded ? "Hide" : "Play"}</button>` : ""}
              ${p.clip_url ? `<a class="btn btn-sm btn-ghost" href="${p.clip_url}" download title="Download">${fmtBytes(p.size_bytes) || "Save"}</a>` : ""}
              <button class="btn btn-sm ${p.clip_url ? "btn-ghost" : "btn-primary"}" data-cut="${i}" type="button" ${st === "cutting" || st === "queued" ? "disabled" : ""}>
                ${st === "cutting" ? "Cutting…" : (p.clip_url ? "Re-cut" : "Clip")}
              </button>
              ${st !== "cutting" && st !== "queued" ? `<button class="btn btn-sm btn-ghost" data-rm="${i}" type="button" title="Remove moment">×</button>` : ""}
            </div>
          </div>
          ${expanded ? `<div class="moment-player"><video controls autoplay playsinline src="${p.clip_url}"></video></div>` : ""}
        </div>`;
    }).join("");

    list.querySelectorAll("[data-rm]").forEach((b) => {
      b.onclick = async () => {
        const idx = Number(b.dataset.rm);
        const updated = await api(`/api/job/${j.id}/peak/${idx}`, { method: "DELETE" });
        state.activeJob = updated;
        state.expandedPeak = null;
        renderPipeline(updated);
        renderResults(updated);
      };
    });

    list.querySelectorAll("[data-play]").forEach((b) => {
      b.onclick = () => {
        const idx = Number(b.dataset.play);
        state.expandedPeak = state.expandedPeak === idx ? null : idx;
        renderResults(state.activeJob);
      };
    });

    list.querySelectorAll("[data-cut]").forEach((b) => {
      b.onclick = async () => {
        const idx = Number(b.dataset.cut);
        b.disabled = true;
        b.textContent = "Cutting…";
        try {
          await api("/api/clip", {
            method: "POST",
            body: JSON.stringify({
              job: j.id,
              index: idx,
              before: state.before,
              after: state.after,
              height: state.height,
              bitrate_mbps: state.bitrate,
            }),
          });
          toast(`Clip #${idx + 1} ready (${state.height}p · ${state.bitrate} Mbps)`);
          await pollActiveJob();
        } catch (err) {
          toast(`Clip failed: ${err.message}`);
          await pollActiveJob();
        }
      };
    });
  }

  function renderTimeline(j) {
    const c = j.counts || [];
    const svg = $("tl-svg");
    const tip = $("tl-tip");
    if (!c.length) { svg.innerHTML = ""; return; }
    const binS = j.bin || 5;
    const mx = Math.max(...c, 0.001);
    const W = 1000, H = 112;
    const step = W / c.length;

    const pts = c.map((v, i) => `${(i * step).toFixed(1)},${(H - (v / mx) * (H - 18) - 4).toFixed(1)}`);
    const linePath = `M ${pts.join(" L ")}`;
    const areaPath = `${linePath} L ${W},${H} L 0,${H} Z`;

    const markers = (j.peaks || []).map((p, i) => {
      const x = Math.min(W - 2, Math.max(2, (p.time / binS) * step));
      return `
        <g class="tl-marker" data-idx="${i}" style="cursor:pointer">
          <rect x="${x - 5}" y="0" width="10" height="${H}" fill="transparent"></rect>
          <line x1="${x}" y1="0" x2="${x}" y2="${H}" stroke="#ff5c77" stroke-width="2" opacity="0.85"></line>
          <circle cx="${x}" cy="10" r="4" fill="#ff5c77"></circle>
        </g>`;
    }).join("");

    svg.innerHTML = `
      <defs>
        <linearGradient id="tlGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#6e8bff" stop-opacity="0.48"/>
          <stop offset="100%" stop-color="#6e8bff" stop-opacity="0.02"/>
        </linearGradient>
      </defs>
      <path d="${areaPath}" fill="url(#tlGrad)"></path>
      <path d="${linePath}" fill="none" stroke="#6e8bff" stroke-width="1.6" opacity="0.9"></path>
      ${markers}
    `;

    svg.querySelectorAll(".tl-marker").forEach((m) => {
      m.onclick = () => {
        const idx = Number(m.dataset.idx);
        const card = $(`moment-${idx}`);
        if (card) {
          card.scrollIntoView({ behavior: "smooth", block: "center" });
          card.classList.add("highlight");
          setTimeout(() => card.classList.remove("highlight"), 1500);
        }
      };
    });

    const wrap = $("tl-wrap");
    wrap.onmousemove = (e) => {
      const rect = wrap.getBoundingClientRect();
      const frac = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
      const idx = Math.min(c.length - 1, Math.floor(frac * c.length));
      tip.textContent = `${fmt(idx * binS)} · activity ${c[idx]} (click to add clip)`;
      tip.style.left = `${Math.min(88, Math.max(12, frac * 100))}%`;
      tip.style.top = "28px";
      tip.classList.remove("hidden");
    };
    wrap.onmouseleave = () => tip.classList.add("hidden");
    wrap.style.cursor = "crosshair";
    wrap.onclick = async (e) => {
      if (e.target.closest(".tl-marker")) return;
      const rect = wrap.getBoundingClientRect();
      const frac = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
      const ts = Math.round(frac * c.length * binS);
      try {
        const updated = await api(`/api/job/${j.id}/add-peak`, {
          method: "POST",
          body: JSON.stringify({ time: ts, before: state.before, after: state.after }),
        });
        state.activeJob = updated;
        renderPipeline(updated);
        renderResults(updated);
        toast(`Added clip at ${fmt(ts)}`);
      } catch (err) {
        toast(err.message);
      }
    };
  }

  // ---------------- Live Stream Monitor ---------------- //

  async function startLive() {
    $("live-alert").innerHTML = "";
    const url = $("live-url").value.trim();
    if (!url) {
      $("live-alert").innerHTML = `<div class="alert err">Enter a live Twitch, Kick, or YouTube stream URL.</div>`;
      return;
    }
    try {
      $("btn-live-start").disabled = true;
      await api("/api/live/start", {
        method: "POST",
        body: JSON.stringify({
          url,
          height: state.height,
          bitrate_mbps: state.bitrate,
          before: state.before,
          after: state.after,
          sensitivity: state.sensitivity,
          min_msgs: state.min_msgs,
          hype_boost: state.hype_boost,
          bin_s: state.bin_s,
          hype_only: state.hype_only,
          cooldown: state.sep,
          lag: state.lag,
        }),
      });
      $("live-url").value = "";
      updatePlatBadge($("live-url"), $("live-plat"));
      toast("Started live hype monitor");
      refreshLive();
    } catch (e) {
      $("live-alert").innerHTML = `<div class="alert err">${esc(e.message)}</div>`;
    } finally {
      $("btn-live-start").disabled = false;
    }
  }

  async function refreshLive() {
    clearTimeout(state.livePollTimer);
    try {
      const data = await api("/api/live");
      state.monitors = data.monitors || [];
      renderLiveList();
      refreshBadges();
      const active = state.monitors.some((m) => !["stopped", "error"].includes(m.state));
      if (state.view === "live" && (active || state.monitors.length)) {
        state.livePollTimer = setTimeout(refreshLive, 2000);
      }
    } catch { /* ignore */ }
  }

  function renderSpark(hist) {
    if (!hist || hist.length < 2) return `<svg class="spark-svg"></svg>`;
    const mx = Math.max(...hist.map((h) => h.v), 1);
    const W = 400, H = 100;
    const step = W / Math.max(1, hist.length - 1);
    const pts = hist.map((h, i) => `${(i * step).toFixed(1)},${(H - (h.v / mx) * (H - 12) - 4).toFixed(1)}`);
    const line = `M ${pts.join(" L ")}`;
    return `<svg class="spark-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <path d="${line} L ${W},${H} L 0,${H} Z" fill="rgba(110,139,255,0.2)"/>
      <path d="${line}" fill="none" stroke="#6e8bff" stroke-width="2"/>
    </svg>`;
  }

  function renderLiveList() {
    const list = $("live-list");
    const empty = $("live-empty");
    if (!state.monitors.length) {
      list.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");
    list.innerHTML = state.monitors.map((m) => {
      const running = !["stopped", "error"].includes(m.state);
      const pending = (m.pending_clips || []).map((p) =>
        `<span class="tag warn">${p.status === "encoding" ? "Encoding clip…" : "Buffering +30s…"}</span>`
      ).join("");
      const chatHtml = (m.recent_chat || []).map((c) =>
        `<div class="chat-line ${c.hype ? "hype" : ""}"><b>${esc(c.user)}:</b>${esc(c.text)}</div>`
      ).join("") || `<div class="subtle">Waiting for chat messages…</div>`;

      const clipsHtml = (m.clips || []).map((c) =>
        `<button class="btn btn-sm" data-open-clip="${esc(c.url)}" data-title="${esc(c.title)}" data-sub="${c.height}p · ${c.bitrate_mbps} Mbps" type="button">▶ ${esc(c.filename.slice(-18))}</button>`
      ).join("");

      return `
        <div class="monitor-card">
          <div class="monitor-top">
            <div style="min-width:0">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <span class="dot ${running ? "pulse" : (m.state === "error" ? "err" : "warn")}"></span>
                <span class="plat-chip ${m.platform}">${m.platform}</span>
                <strong style="font-size:14.5px">${esc(m.title || m.channel || m.url)}</strong>
                ${pending}
              </div>
              <div class="subtle mono" style="font-size:11.5px;margin-top:4px">
                Stream: ${esc(m.stream_status)} · Chat: ${esc(m.chat_status)} · ${m.height}p · ${m.bitrate_mbps} Mbps · −${m.before}s/+${m.after}s
              </div>
              ${m.error ? `<div style="color:var(--err);font-size:12px;margin-top:4px">${esc(m.error)}</div>` : ""}
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              ${running ? `<button class="btn btn-sm btn-primary" data-live-clip="${m.id}" type="button">Clip now</button>` : ""}
              ${running ? `<button class="btn btn-sm" data-live-stop="${m.id}" type="button">Stop</button>` : ""}
              <button class="btn btn-sm btn-ghost" data-live-del="${m.id}" type="button">Remove</button>
            </div>
          </div>

          <div class="monitor-stats">
            <div class="stat-box"><div class="stat-label">Buffer</div><div class="stat-val">${Math.round(m.buffer_s)}s</div></div>
            <div class="stat-box"><div class="stat-label">Chat / min</div><div class="stat-val">${m.msgs_per_min}</div></div>
            <div class="stat-box"><div class="stat-label">Hype z-score</div><div class="stat-val">${m.last_z}</div></div>
            <div class="stat-box"><div class="stat-label">Auto-clips</div><div class="stat-val">${m.clips_count}</div></div>
          </div>

          <div class="monitor-split">
            <div class="spark-box">
              <div class="subtle" style="font-size:11px;display:flex;justify-content:space-between">
                <span>Live Hype Activity (5s bins)</span>
                <span class="mono">Threshold z ≥ ${m.sensitivity}</span>
              </div>
              ${renderSpark(m.score_history)}
            </div>
            <div class="chat-box">${chatHtml}</div>
          </div>

          ${clipsHtml ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:12px">${clipsHtml}</div>` : ""}
        </div>`;
    }).join("");

    list.querySelectorAll("[data-live-clip]").forEach((b) => {
      b.onclick = async () => {
        await api(`/api/live/${b.dataset.liveClip}/clip-now`, { method: "POST" });
        toast("Scheduled manual hype clip (capturing next 30s)...");
        refreshLive();
      };
    });
    list.querySelectorAll("[data-live-stop]").forEach((b) => {
      b.onclick = async () => {
        await api(`/api/live/${b.dataset.liveStop}/stop`, { method: "POST" });
        toast("Stopped monitor");
        refreshLive();
      };
    });
    list.querySelectorAll("[data-live-del]").forEach((b) => {
      b.onclick = async () => {
        await api(`/api/live/${b.dataset.liveDel}`, { method: "DELETE" });
        refreshLive();
      };
    });
    list.querySelectorAll("[data-open-clip]").forEach((b) => {
      b.onclick = () => openModal(b.dataset.openClip, b.dataset.title, b.dataset.sub);
    });
  }

  // ---------------- Queue ---------------- //

  async function refreshQueue() {
    try {
      const data = await api("/api/jobs");
      state.jobs = data.jobs || [];
      const list = $("queue-list");
      const empty = $("queue-empty");
      if (!state.jobs.length) {
        list.innerHTML = "";
        empty.classList.remove("hidden");
        return;
      }
      empty.classList.add("hidden");
      list.innerHTML = state.jobs.map((j) => {
        const peaks = (j.peaks || []).length;
        const ready = j.clips_ready || 0;
        const active = j.clips_active || 0;
        const badgeCls = j.status === "done" ? (active ? "warn" : "ok") : (j.status === "error" ? "err" : "");
        const badgeTxt = j.status === "done" ? (active ? `Clipping ${ready}/${peaks}` : `Done · ${ready}/${peaks}`) : j.status;
        return `
          <div class="job-row">
            <div style="min-width:0;flex:1">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <span class="plat-chip ${j.platform}">${j.platform}</span>
                <strong style="font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:460px">${esc(j.title || j.url)}</strong>
                <span class="tag ${badgeCls}">${esc(badgeTxt)}</span>
              </div>
              <div class="subtle mono" style="font-size:11.5px;margin-top:5px">
                ${j.config?.height || 1080}p · ${j.config?.bitrate_mbps || 15} Mbps · −${j.config?.before ?? 30}s/+${j.config?.after ?? 30}s · ${j.config?.mode || "chat"}
              </div>
            </div>
            <div style="display:flex;gap:6px">
              <button class="btn btn-sm" data-open-job="${j.id}" type="button">Open</button>
              <button class="btn btn-sm btn-ghost" data-del-job="${j.id}" type="button">Delete</button>
            </div>
          </div>`;
      }).join("");

      list.querySelectorAll("[data-open-job]").forEach((b) => {
        b.onclick = () => {
          state.activeJobId = b.dataset.openJob;
          state.expandedPeak = null;
          switchView("studio");
          pollActiveJob();
        };
      });
      list.querySelectorAll("[data-del-job]").forEach((b) => {
        b.onclick = async () => {
          await api(`/api/job/${b.dataset.delJob}`, { method: "DELETE" });
          if (state.activeJobId === b.dataset.delJob) {
            state.activeJobId = null;
            state.activeJob = null;
          }
          refreshQueue();
          refreshBadges();
        };
      });
      refreshBadges();
    } catch { /* ignore */ }
  }

  // ---------------- Library ---------------- //

  async function refreshLibrary() {
    try {
      const q = encodeURIComponent($("lib-search").value.trim());
      const p = encodeURIComponent(state.libFilter);
      const data = await api(`/api/clips?platform=${p}&q=${q}`);
      state.clips = data.clips || [];
      const grid = $("clip-grid");
      const empty = $("lib-empty");
      if (!state.clips.length) {
        grid.innerHTML = "";
        empty.classList.remove("hidden");
        return;
      }
      empty.classList.add("hidden");
      grid.innerHTML = state.clips.map((c) => {
        const sub = `${c.height || 1080}p · ${c.bitrate_mbps || 15} Mbps · ${fmtBytes(c.size_bytes)}`;
        const thumb = c.thumb_url ? `<img src="${c.thumb_url}" loading="lazy" alt="" />` : "";
        return `
          <div class="clip-card">
            <div class="clip-thumb" data-play-url="${esc(c.url)}" data-play-title="${esc(c.title || c.filename)}" data-play-sub="${esc(sub)}">
              ${thumb}
              <div class="clip-play-overlay"><div class="clip-play-circle">▶</div></div>
              ${c.duration ? `<span class="clip-dur">${fmt(c.duration)}</span>` : ""}
            </div>
            <div class="clip-body">
              <div class="clip-title" title="${esc(c.title || c.filename)}">${esc(c.title || c.filename)}</div>
              <div class="clip-meta">
                <span class="plat-chip ${c.platform || ""}">${esc(c.platform || "clip")}</span>
                <span class="mono">${c.height || 1080}p</span>
                <span class="mono">${c.bitrate_mbps || 15} Mbps</span>
                ${c.size_bytes ? `<span class="mono">${fmtBytes(c.size_bytes)}</span>` : ""}
              </div>
              <div class="clip-foot">
                <a class="btn btn-sm btn-ghost" href="${esc(c.url)}" download>Download</a>
                <button class="btn btn-sm btn-ghost" style="color:var(--err)" data-del-clip="${esc(c.filename)}" type="button">Delete</button>
              </div>
            </div>
          </div>`;
      }).join("");

      grid.querySelectorAll(".clip-thumb").forEach((el) => {
        el.onclick = () => openModal(el.dataset.playUrl, el.dataset.playTitle, el.dataset.playSub);
      });
      grid.querySelectorAll("[data-del-clip]").forEach((b) => {
        b.onclick = async () => {
          if (!confirm("Delete this clip file from disk?")) return;
          await api(`/api/clips/${encodeURIComponent(b.dataset.delClip)}`, { method: "DELETE" });
          toast("Clip deleted");
          refreshLibrary();
          refreshBadges();
        };
      });
      refreshBadges();
    } catch { /* ignore */ }
  }

  // ---------------- Modal ---------------- //

  function openModal(url, title, sub) {
    $("modal-title").textContent = title || "Clip Preview";
    $("modal-sub").textContent = sub || "";
    $("modal-dl").href = url;
    $("modal-video").src = url;
    $("modal").classList.remove("hidden");
  }

  function closeModal() {
    $("modal-video").pause();
    $("modal-video").src = "";
    $("modal").classList.add("hidden");
  }

  // ---------------- Badges & Bootstrap ---------------- //

  async function refreshBadges() {
    try {
      const [jd, ld, cd] = await Promise.all([api("/api/jobs"), api("/api/live"), api("/api/clips")]);
      const runningJobs = (jd.jobs || []).filter((j) =>
        (j.status !== "done" && j.status !== "error" && j.status !== "cancelled") || (j.clips_active || 0) > 0
      ).length;
      const liveCount = (ld.monitors || []).filter((m) => !["stopped", "error"].includes(m.state)).length;
      const clipCount = (cd.clips || []).length;

      const bj = $("badge-queue");
      bj.textContent = runningJobs;
      bj.classList.toggle("hidden", runningJobs === 0);

      const bl = $("badge-live");
      bl.textContent = liveCount;
      bl.classList.toggle("hidden", liveCount === 0);

      const bc = $("badge-lib");
      bc.textContent = clipCount;
      bc.classList.toggle("hidden", clipCount === 0);

      if (liveCount > 0 || runningJobs > 0) {
        $("sys-dot").className = "dot pulse";
        $("sys-text").textContent = liveCount ? `Watching ${liveCount} live` : `Processing ${runningJobs}`;
      } else {
        $("sys-dot").className = "dot";
        $("sys-text").textContent = "Ready";
      }
    } catch { /* ignore */ }
  }

  async function saveSettings() {
    const payload = {
      height: state.height,
      bitrate_mbps: state.bitrate,
      before: Number($("set-before").value) || 30,
      after: Number($("set-after").value) || 30,
      auto_clip: state.auto_clip,
      mode: state.mode,
      sensitivity: Number($("set-sens").value) || 2,
      min_msgs: Number($("set-minm").value) || 4,
      hype_boost: state.hype_boost,
      bin_s: state.bin_s,
      hype_only: state.hype_only,
      fill_clips: state.fill_clips,
      lag: Number($("set-lag").value) || 4,
      sep: Number($("set-sep").value) || 60,
      top: Number($("set-top").value) || 10,
      max_workers: Number($("set-workers").value) || 2,
      extra_keywords: $("set-keywords").value.split(",").map((s) => s.trim()).filter(Boolean),
    };
    const saved = await api("/api/settings", { method: "PUT", body: JSON.stringify(payload) });
    applySettingsObj(saved);
    syncStudioControls();
    syncSettingsUI();
    toast("Defaults saved");
  }

  function applySettingsObj(s) {
    state.height = s.height ?? 1080;
    state.bitrate = s.bitrate_mbps ?? 15;
    state.before = s.before ?? 30;
    state.after = s.after ?? 30;
    state.top = s.top ?? 10;
    state.sensitivity = s.sensitivity ?? 2;
    state.lag = s.lag ?? 4;
    state.min_msgs = s.min_msgs ?? 4;
    state.hype_boost = s.hype_boost ?? 1.5;
    state.bin_s = s.bin_s ?? 5;
    state.hype_only = !!s.hype_only;
    state.fill_clips = s.fill_clips !== undefined ? !!s.fill_clips : true;
    state.sep = s.sep ?? 60;
    state.mode = s.mode ?? "chat";
    state.auto_clip = s.auto_clip ?? true;
    state.max_workers = s.max_workers ?? 2;
    state.extra_keywords = s.extra_keywords ?? [];
  }

  // ---------------- Event Wiring ---------------- //

  function scheduleRedetect() {
    if (!state.activeJob || !state.activeJob.can_redetect) return;
    clearTimeout(state.redetectTimer);
    state.redetectTimer = setTimeout(async () => {
      try {
        const j = await api(`/api/job/${state.activeJob.id}/redetect`, {
          method: "POST",
          body: JSON.stringify({
            top: state.top,
            sensitivity: state.sensitivity,
            lag: state.lag,
            min_msgs: state.min_msgs,
            hype_boost: state.hype_boost,
            bin_s: state.bin_s,
            hype_only: state.hype_only,
            fill_clips: state.fill_clips,
            sep: state.sep,
            before: state.before,
            after: state.after,
          }),
        });
        state.activeJob = j;
        renderPipeline(j);
        renderResults(j);
      } catch { /* ignore if cache expired */ }
    }, 180);
  }

  function applyTuneChange(patch) {
    Object.assign(state, patch);
    syncStudioControls();
    syncSettingsUI();
    scheduleRedetect();
  }

  function bindEvents() {
    document.querySelectorAll("#nav .nav-item").forEach((b) => {
      b.onclick = () => switchView(b.dataset.view);
    });

    // Inline Sliders toggle & presets
    $("tune-toggle").onclick = () => {
      state.tuneOpen = !state.tuneOpen;
      syncStudioControls();
    };
    document.querySelectorAll("#size-presets button").forEach((b) => {
      b.onclick = () => {
        const preset = SIZE_PRESETS[b.dataset.preset];
        if (preset) {
          applyTuneChange(preset);
          toast(`Applied ${b.dataset.preset} streamer preset`);
        }
      };
    });
    $("sl-minm").oninput = () => applyTuneChange({ min_msgs: Number($("sl-minm").value) });
    $("sl-sens").oninput = () => applyTuneChange({ sensitivity: Number($("sl-sens").value) });
    $("sl-boost").oninput = () => applyTuneChange({ hype_boost: Number($("sl-boost").value) });
    $("sl-bin").oninput = () => applyTuneChange({ bin_s: Number($("sl-bin").value) });
    $("sl-top").oninput = () => applyTuneChange({ top: Number($("sl-top").value) });
    $("sl-lag").oninput = () => applyTuneChange({ lag: Number($("sl-lag").value) });
    $("hype-only-wrap").onclick = () => applyTuneChange({ hype_only: !state.hype_only });
    $("fill-clips-wrap").onclick = () => applyTuneChange({ fill_clips: !state.fill_clips });
    $("btn-save-tune").onclick = () => saveSettings().catch((e) => toast(e.message));

    function parseTs(str) {
      const parts = String(str || "").trim().split(":").map((x) => Number(x));
      if (!parts.length || parts.some((n) => Number.isNaN(n) || n < 0)) return null;
      if (parts.length === 1) return parts[0];
      if (parts.length === 2) return parts[0] * 60 + parts[1];
      if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
      return null;
    }

    $("btn-add-ts").onclick = async () => {
      if (!state.activeJobId) return;
      const ts = parseTs($("add-ts-input").value);
      if (ts === null) { toast("Enter a timestamp like 12:30 or 1:05:20"); return; }
      try {
        const updated = await api(`/api/job/${state.activeJobId}/add-peak`, {
          method: "POST",
          body: JSON.stringify({ time: ts, before: state.before, after: state.after }),
        });
        $("add-ts-input").value = "";
        state.activeJob = updated;
        renderPipeline(updated);
        renderResults(updated);
        toast(`Added clip at ${fmt(ts)}`);
      } catch (err) {
        toast(err.message);
      }
    };
    $("add-ts-input").onkeydown = (e) => { if (e.key === "Enter") $("btn-add-ts").click(); };

    // Single / Batch toggle
    document.querySelectorAll("#batch-toggle button").forEach((b) => {
      b.onclick = () => {
        state.batch = b.dataset.batch === "batch";
        document.querySelectorAll("#batch-toggle button").forEach((x) => x.classList.toggle("active", x === b));
        $("vod-url").classList.toggle("hidden", state.batch);
        $("vod-batch").classList.toggle("hidden", !state.batch);
        $("url-plat").classList.toggle("hidden", state.batch || !detectPlat($("vod-url").value));
        syncStudioControls();
      };
    });

    $("vod-url").oninput = () => updatePlatBadge($("vod-url"), $("url-plat"));
    $("vod-url").onkeydown = (e) => { if (e.key === "Enter") startAnalyze(); };
    $("live-url").oninput = () => updatePlatBadge($("live-url"), $("live-plat"));
    $("live-url").onkeydown = (e) => { if (e.key === "Enter") startLive(); };

    // Resolution pills
    document.querySelectorAll("#res-seg button").forEach((b) => {
      b.onclick = () => setHeight(Number(b.dataset.res));
    });

    // Bitrate controls (default 15 Mbps, step lower & higher)
    $("br-minus").onclick = () => {
      const idx = BITRATE_PRESETS.findIndex((x) => x >= state.bitrate);
      if (idx > 0 && BITRATE_PRESETS[idx] === state.bitrate) setBitrate(BITRATE_PRESETS[idx - 1]);
      else setBitrate(state.bitrate - 1);
    };
    $("br-plus").onclick = () => {
      const idx = BITRATE_PRESETS.findIndex((x) => x === state.bitrate);
      if (idx >= 0 && idx < BITRATE_PRESETS.length - 1) setBitrate(BITRATE_PRESETS[idx + 1]);
      else setBitrate(state.bitrate + 1);
    };
    $("br-trigger").onclick = (e) => {
      e.stopPropagation();
      $("win-pop").classList.add("hidden");
      $("br-pop").classList.toggle("hidden");
    };
    $("br-custom").onchange = () => setBitrate($("br-custom").value);

    // Window popover
    $("win-trigger").onclick = (e) => {
      e.stopPropagation();
      $("br-pop").classList.add("hidden");
      $("win-pop").classList.toggle("hidden");
    };
    ["opt-before", "opt-after", "opt-top", "opt-sens", "opt-lag", "opt-minm"].forEach((id) => {
      $(id).onchange = () => {
        state.before = Math.max(5, Number($("opt-before").value) || 30);
        state.after = Math.max(5, Number($("opt-after").value) || 30);
        state.top = Math.max(1, Number($("opt-top").value) || 10);
        state.sensitivity = Math.max(0.5, Number($("opt-sens").value) || 2);
        state.lag = Math.max(0, Number($("opt-lag").value) || 4);
        state.min_msgs = Math.max(1, Number($("opt-minm").value) || 4);
        syncStudioControls();
      };
    });

    document.addEventListener("click", (e) => {
      if (!e.target.closest(".control-wrap")) closePopovers();
    });

    // Mode pills
    document.querySelectorAll("#mode-seg button").forEach((b) => {
      b.onclick = () => { state.mode = b.dataset.mode; syncStudioControls(); };
    });

    // Auto-clip switch
    $("auto-clip-wrap").onclick = () => { state.auto_clip = !state.auto_clip; syncStudioControls(); };

    // Actions
    $("btn-go").onclick = startAnalyze;
    $("btn-clip-all").onclick = async () => {
      if (!state.activeJobId) return;
      const res = await api("/api/clip-all", {
        method: "POST",
        body: JSON.stringify({
          job: state.activeJobId,
          before: state.before,
          after: state.after,
          height: state.height,
          bitrate_mbps: state.bitrate,
        }),
      });
      toast(`Queued ${res.queued} clip${res.queued === 1 ? "" : "s"}`);
      pollActiveJob();
    };

    $("btn-live-start").onclick = startLive;
    $("btn-refresh-queue").onclick = refreshQueue;

    // Library filters
    document.querySelectorAll("#lib-filter button").forEach((b) => {
      b.onclick = () => {
        state.libFilter = b.dataset.plat;
        document.querySelectorAll("#lib-filter button").forEach((x) => x.classList.toggle("active", x === b));
        refreshLibrary();
      };
    });
    $("lib-search").oninput = () => refreshLibrary();

    // Settings
    document.querySelectorAll("#set-res button").forEach((b) => {
      b.onclick = () => { setHeight(Number(b.dataset.res)); syncSettingsUI(); };
    });
    document.querySelectorAll("#set-mode button").forEach((b) => {
      b.onclick = () => { state.mode = b.dataset.mode; syncSettingsUI(); syncStudioControls(); };
    });
    $("set-br-range").oninput = () => {
      state.bitrate = Number($("set-br-range").value);
      $("set-br-val").textContent = `${state.bitrate} Mbps`;
      renderBitratePresets("set-br-presets", state.bitrate, (v) => {
        state.bitrate = v; syncSettingsUI(); syncStudioControls();
      });
      syncStudioControls();
    };
    $("set-autoclip-wrap").onclick = () => {
      state.auto_clip = !state.auto_clip;
      syncSettingsUI();
      syncStudioControls();
    };
    $("set-boost-range").oninput = () => {
      state.hype_boost = Number($("set-boost-range").value);
      syncSettingsUI();
      syncStudioControls();
    };
    $("set-bin-range").oninput = () => {
      state.bin_s = Number($("set-bin-range").value);
      syncSettingsUI();
      syncStudioControls();
    };
    $("set-hypeonly-wrap").onclick = () => {
      state.hype_only = !state.hype_only;
      syncSettingsUI();
      syncStudioControls();
    };
    $("btn-save-settings").onclick = () => saveSettings().catch((e) => toast(e.message));

    // Modal
    $("modal-close").onclick = closeModal;
    $("modal").onclick = (e) => { if (e.target === $("modal")) closeModal(); };
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
  }

  async function boot() {
    initTheme();
    bindEvents();
    try {
      const s = await api("/api/settings");
      applySettingsObj(s);
    } catch { /* use defaults */ }
    syncStudioControls();
    syncSettingsUI();
    refreshBadges();
    setInterval(refreshBadges, 10000);
  }

  boot();
})();
