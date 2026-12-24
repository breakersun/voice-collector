import { I18N, detectInitialLang } from "./i18n.js";

const SESSION_STORAGE_KEY = "ok_bdx_admin_token";
let lang = detectInitialLang();
let adminToken = sessionStorage.getItem(SESSION_STORAGE_KEY) || "";
let dashboardData = null;
const expandedSessions = new Set();
const selectedSessions = new Set();

let filterStatus = "all"; // "all" | "incomplete" | "completed"
let filterClips = "any"; // "any" | "0" | "le5" | "lt20" | "eq20" | "custom"
let filterClipsMax = 5;
let filterQuality = "any"; // "any" | "clean" | "narrowband" | "bluetooth" | "warnings" | "issues"
let filterAccent = "any"; // "any" | "US" | "UK" | "IN" | "MX" | "CN" | "Other"
let filterGender = "any"; // "any" | "M" | "F" | "X"
let filterTime = "any"; // "any" | "today" | "7d" | "older7d"
let filterSearch = "";
let isBulkDeleting = false;
let isBulkExporting = false;

let activeAudio = null;
let activeAudioUrl = null;
let activeAudioKey = null;

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function stopAudio() {
  if (activeAudio) {
    activeAudio.onended = null;
    activeAudio.onerror = null;
    activeAudio.pause();
    activeAudio = null;
  }
  if (activeAudioUrl) {
    URL.revokeObjectURL(activeAudioUrl);
    activeAudioUrl = null;
  }
  activeAudioKey = null;
}

async function adminFetch(url, options = {}) {
  const headers = {
    ...(options.headers || {}),
    Authorization: `Bearer ${adminToken}`,
  };
  return await fetch(url, { ...options, headers });
}

function pruneSelection() {
  if (!dashboardData) {
    selectedSessions.clear();
    return;
  }
  const validIds = new Set((dashboardData.sessions || []).map((s) => s.session_id));
  for (const sid of Array.from(selectedSessions)) {
    if (!validIds.has(sid)) selectedSessions.delete(sid);
  }
}

function getSessionQualityFlags(s) {
  const clips = Object.values(s.clips || {});
  const activeClips = clips.filter((c) => !c.excluded);
  const hasNb = activeClips.some((c) => Boolean(c.qc && c.qc.narrowband_suspected));
  const hasBt = Boolean(s.client && s.client.bluetooth_suspected);
  const hasWarn = activeClips.some((c) => {
    const warns = (c.qc && Array.isArray(c.qc.warnings) ? c.qc.warnings : []).filter(
      (w) => w !== "narrowband_suspected"
    );
    return warns.length > 0;
  });
  return { hasNb, hasBt, hasWarn, hasAnyIssue: hasNb || hasBt || hasWarn };
}

function matchesTimeRange(createdAtIso, range) {
  if (range === "any") return true;
  if (!createdAtIso) return false;
  const ts = Date.parse(createdAtIso);
  if (Number.isNaN(ts)) return false;
  const now = new Date();
  if (range === "today") {
    const startOfDay = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    return ts >= startOfDay;
  }
  const sevenDaysMs = 7 * 24 * 60 * 60 * 1000;
  const diff = Date.now() - ts;
  if (range === "7d") return diff <= sevenDaysMs;
  if (range === "older7d") return diff > sevenDaysMs;
  return true;
}

function getFilteredSessions() {
  if (!dashboardData) return [];
  const all = dashboardData.sessions || [];
  const q = filterSearch.trim().toLowerCase();

  return all.filter((s) => {
    const isCompleted = Boolean(s.completed_at);
    if (filterStatus === "incomplete" && isCompleted) return false;
    if (filterStatus === "completed" && !isCompleted) return false;

    const clipCount = Object.keys(s.clips || {}).length;
    if (filterClips === "0" && clipCount !== 0) return false;
    if (filterClips === "le5" && clipCount > 5) return false;
    if (filterClips === "lt20" && clipCount >= 20) return false;
    if (filterClips === "eq20" && clipCount !== 20) return false;
    if (filterClips === "custom") {
      const cap = Number.isFinite(filterClipsMax) ? Math.max(0, filterClipsMax) : 0;
      if (clipCount > cap) return false;
    }

    if (filterQuality !== "any") {
      const flags = getSessionQualityFlags(s);
      if (filterQuality === "clean" && (flags.hasNb || flags.hasBt)) return false;
      if (filterQuality === "narrowband" && !flags.hasNb) return false;
      if (filterQuality === "bluetooth" && !flags.hasBt) return false;
      if (filterQuality === "warnings" && !flags.hasWarn) return false;
      if (filterQuality === "issues" && !flags.hasAnyIssue) return false;
    }

    const accent = (s.speaker && s.speaker.accent) || "Other";
    if (filterAccent !== "any" && accent !== filterAccent) return false;

    const gender = (s.speaker && s.speaker.gender) || "X";
    if (filterGender !== "any" && gender !== filterGender) return false;

    if (!matchesTimeRange(s.created_at, filterTime)) return false;

    if (q) {
      const haystack = [
        s.folder_name,
        s.session_id,
        s.speaker && s.speaker.name,
        s.speaker && s.speaker.accent_other,
        s.client && s.client.mic_label,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      if (!haystack.includes(q)) return false;
    }

    return true;
  });
}

function getSelectedVisibleSessions() {
  return getFilteredSessions().filter((s) => selectedSessions.has(s.session_id));
}

function resetAllFilters() {
  filterStatus = "all";
  filterClips = "any";
  filterClipsMax = 5;
  filterQuality = "any";
  filterAccent = "any";
  filterGender = "any";
  filterTime = "any";
  filterSearch = "";
  const maxInp = $("inp-filter-clips-max");
  if (maxInp) maxInp.value = "5";
  const searchInp = $("inp-filter-search");
  if (searchInp) searchInp.value = "";
}

function applyPreset(presetName) {
  const isAlreadyActive = getActivePreset() === presetName;
  resetAllFilters();
  if (!isAlreadyActive) {
    if (presetName === "trash") {
      filterStatus = "incomplete";
      filterClips = "le5";
    } else if (presetName === "review") {
      filterQuality = "issues";
    } else if (presetName === "ready") {
      filterStatus = "completed";
      filterQuality = "clean";
    }
  }
  renderDashboard();
}

function getActivePreset() {
  const noExtra = filterAccent === "any" && filterGender === "any" && filterTime === "any" && !filterSearch.trim();
  if (!noExtra) return null;
  if (filterStatus === "incomplete" && filterClips === "le5" && filterQuality === "any") return "trash";
  if (filterStatus === "all" && filterClips === "any" && filterQuality === "issues") return "review";
  if (filterStatus === "completed" && filterClips === "any" && filterQuality === "clean") return "ready";
  return null;
}

async function loadDashboard() {
  const resp = await adminFetch("/api/admin/sessions");
  if (resp.status === 401 || resp.status === 429) {
    lockDashboard(true, resp.status === 429 ? I18N[lang].errRateLimit : I18N[lang].admWrongPwd);
    return false;
  }
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  dashboardData = await resp.json();
  pruneSelection();
  $("admin-login-gate").classList.add("hidden");
  $("admin-content").classList.remove("hidden");
  renderDashboard();
  return true;
}

function lockDashboard(showErr = false, customMsg = "") {
  stopAudio();
  closeBulkDeleteModal();
  adminToken = "";
  dashboardData = null;
  selectedSessions.clear();
  sessionStorage.removeItem(SESSION_STORAGE_KEY);
  $("admin-content").classList.add("hidden");
  $("admin-login-gate").classList.remove("hidden");
  $("inp-admin-pwd").value = "";
  const errEl = $("adm-login-err");
  errEl.textContent = customMsg || I18N[lang].admWrongPwd;
  errEl.classList.toggle("hidden", !showErr);
}

async function downloadAuthenticatedFile(url, filename, options = {}) {
  try {
    const resp = await adminFetch(url, options);
    if (resp.status === 401) {
      lockDashboard(true);
      return;
    }
    if (!resp.ok) return;
    const blob = await resp.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objUrl), 2000);
  } catch (_) {}
}

async function bulkExportSelected(kind) {
  if (isBulkExporting || isBulkDeleting) return;
  const targets = getSelectedVisibleSessions();
  if (!targets.length) return;

  isBulkExporting = true;
  renderDashboard();
  try {
    const ids = targets.map((s) => s.session_id);
    const includeExcluded = Boolean($("chk-bulk-include-excluded") && $("chk-bulk-include-excluded").checked);
    const isZip = kind === "zip";
    const url = isZip ? "/api/admin/export.zip" : "/api/admin/manifest.csv";
    const filename = isZip
      ? `ok_bdx_selected_${ids.length}.zip`
      : `manifest_selected_${ids.length}.csv`;
    await downloadAuthenticatedFile(url, filename, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_ids: ids, include_excluded: includeExcluded }),
    });
  } finally {
    isBulkExporting = false;
    renderDashboard();
  }
}

async function toggleClipPlayback(sessionId, clipId) {
  const key = `${sessionId}:${clipId}`;
  if (activeAudioKey === key) {
    stopAudio();
    renderDashboard();
    return;
  }
  stopAudio();
  try {
    const resp = await adminFetch(
      `/api/admin/sessions/${encodeURIComponent(sessionId)}/clips/${encodeURIComponent(clipId)}.wav`
    );
    if (resp.status === 401) {
      lockDashboard(true);
      return;
    }
    if (!resp.ok) return;
    const blob = await resp.blob();
    activeAudioUrl = URL.createObjectURL(blob);
    activeAudio = new Audio(activeAudioUrl);
    activeAudioKey = key;
    renderDashboard();

    activeAudio.onended = () => {
      stopAudio();
      renderDashboard();
    };
    activeAudio.onerror = () => {
      stopAudio();
      renderDashboard();
    };
    activeAudio.play().catch(() => {
      stopAudio();
      renderDashboard();
    });
  } catch (_) {
    stopAudio();
    renderDashboard();
  }
}

async function toggleExcludeClip(sessionId, clipId, nextExcluded) {
  try {
    const resp = await adminFetch(
      `/api/admin/sessions/${encodeURIComponent(sessionId)}/clips/${encodeURIComponent(clipId)}`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ excluded: nextExcluded }),
      }
    );
    if (resp.status === 401) {
      lockDashboard(true);
      return;
    }
    if (resp.ok) await loadDashboard();
  } catch (_) {}
}

async function deleteSession(sessionId) {
  if (!window.confirm(I18N[lang].admConfirmDel)) return;
  stopAudio();
  try {
    const resp = await adminFetch(`/api/admin/sessions/${encodeURIComponent(sessionId)}`, {
      method: "DELETE",
    });
    if (resp.status === 401) {
      lockDashboard(true);
      return;
    }
    if (resp.ok) {
      expandedSessions.delete(sessionId);
      selectedSessions.delete(sessionId);
      await loadDashboard();
    }
  } catch (_) {}
}

function openBulkDeleteModal() {
  if (isBulkDeleting || isBulkExporting) return;
  const targets = getSelectedVisibleSessions();
  if (!targets.length) return;
  const t = I18N[lang];
  const totalWavCount = targets.reduce((acc, s) => acc + Object.keys(s.clips || {}).length, 0);
  $("bulk-modal-title").textContent = t.admBulkTitle;
  $("bulk-modal-desc").textContent = t.admBulkDesc(targets.length, totalWavCount);
  $("btn-bulk-cancel").textContent = t.admBulkCancel;
  $("btn-bulk-confirm").textContent = t.admBulkConfirm(targets.length);
  $("btn-bulk-confirm").disabled = false;
  $("bulk-delete-modal").classList.remove("hidden");
}

function closeBulkDeleteModal() {
  const modal = $("bulk-delete-modal");
  if (modal) modal.classList.add("hidden");
}

async function confirmBulkDelete() {
  if (isBulkDeleting) return;
  const targets = getSelectedVisibleSessions();
  if (!targets.length) {
    closeBulkDeleteModal();
    return;
  }

  isBulkDeleting = true;
  stopAudio();
  const confirmBtn = $("btn-bulk-confirm");
  const bulkBtn = $("btn-adm-bulk-del");
  confirmBtn.disabled = true;
  confirmBtn.textContent = I18N[lang].admBulkDeleting;
  bulkBtn.disabled = true;

  try {
    const ids = targets.map((s) => s.session_id);
    const resp = await adminFetch("/api/admin/sessions/bulk-delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_ids: ids }),
    });
    if (resp.status === 401) {
      closeBulkDeleteModal();
      lockDashboard(true);
      return;
    }
    if (resp.ok) {
      ids.forEach((sid) => {
        expandedSessions.delete(sid);
        selectedSessions.delete(sid);
      });
      closeBulkDeleteModal();
      await loadDashboard();
    }
  } catch (_) {
    closeBulkDeleteModal();
  } finally {
    isBulkDeleting = false;
    renderDashboard();
  }
}

function fillSelect(sel, options, currentVal) {
  if (!sel) return;
  sel.innerHTML = "";
  options.forEach((o) => {
    const opt = document.createElement("option");
    opt.value = o.val;
    opt.textContent = o.label;
    sel.appendChild(opt);
  });
  sel.value = currentVal;
}

function renderFilterSelectOptions() {
  const t = I18N[lang];
  fillSelect(
    $("sel-filter-clips"),
    [
      { val: "any", label: t.admClipAny },
      { val: "0", label: t.admClipZero },
      { val: "le5", label: t.admClipLe5 },
      { val: "lt20", label: t.admClipLt20 },
      { val: "eq20", label: t.admClipEq20 },
      { val: "custom", label: t.admClipCustom },
    ],
    filterClips
  );

  fillSelect(
    $("sel-filter-quality"),
    [
      { val: "any", label: t.admQualAny },
      { val: "clean", label: t.admQualClean },
      { val: "narrowband", label: t.admQualNb },
      { val: "bluetooth", label: t.admQualBt },
      { val: "warnings", label: t.admQualWarn },
      { val: "issues", label: t.admQualIssues },
    ],
    filterQuality
  );

  fillSelect(
    $("sel-filter-accent"),
    [{ val: "any", label: t.admAccentAny }, ...t.accents],
    filterAccent
  );

  fillSelect(
    $("sel-filter-gender"),
    [{ val: "any", label: t.admGenderAny }, ...t.genders],
    filterGender
  );

  fillSelect(
    $("sel-filter-time"),
    [
      { val: "any", label: t.admTimeAny },
      { val: "today", label: t.admTimeToday },
      { val: "7d", label: t.admTime7d },
      { val: "older7d", label: t.admTimeOlder7d },
    ],
    filterTime
  );
}

function renderFilterBar(allSessions, filteredSessions) {
  const t = I18N[lang];
  const total = allSessions.length;
  const completedCount = allSessions.filter((s) => Boolean(s.completed_at)).length;
  const incompleteCount = total - completedCount;

  const activePreset = getActivePreset();
  $("btn-preset-trash").textContent = t.admPresetTrash;
  $("btn-preset-review").textContent = t.admPresetReview;
  $("btn-preset-ready").textContent = t.admPresetReady;
  $("btn-preset-trash").classList.toggle("active", activePreset === "trash");
  $("btn-preset-review").classList.toggle("active", activePreset === "review");
  $("btn-preset-ready").classList.toggle("active", activePreset === "ready");

  $("inp-filter-search").placeholder = t.admSearchPh;

  $("lbl-filter-status").textContent = t.admFilterStatus;
  $("flt-status-all").textContent = t.admFilterAll(total);
  $("flt-status-incomplete").textContent = t.admFilterIncomplete(incompleteCount);
  $("flt-status-completed").textContent = t.admFilterCompleted(completedCount);

  $("flt-status-all").classList.toggle("active", filterStatus === "all");
  $("flt-status-incomplete").classList.toggle("active", filterStatus === "incomplete");
  $("flt-status-completed").classList.toggle("active", filterStatus === "completed");

  $("sel-filter-clips").value = filterClips;
  $("sel-filter-quality").value = filterQuality;
  $("sel-filter-accent").value = filterAccent;
  $("sel-filter-gender").value = filterGender;
  $("sel-filter-time").value = filterTime;
  $("inp-filter-clips-max").classList.toggle("hidden", filterClips !== "custom");

  const hasActiveFilter =
    filterStatus !== "all" ||
    filterClips !== "any" ||
    filterQuality !== "any" ||
    filterAccent !== "any" ||
    filterGender !== "any" ||
    filterTime !== "any" ||
    filterSearch.trim() !== "";
  const resetBtn = $("btn-filter-reset");
  resetBtn.textContent = t.admFilterReset;
  resetBtn.classList.toggle("hidden", !hasActiveFilter);

  const selectedVisible = filteredSessions.filter((s) => selectedSessions.has(s.session_id));
  const selCount = selectedVisible.length;

  const chkAll = $("chk-select-all");
  chkAll.disabled = filteredSessions.length === 0;
  chkAll.checked = filteredSessions.length > 0 && selCount === filteredSessions.length;
  chkAll.indeterminate = selCount > 0 && selCount < filteredSessions.length;

  $("lbl-select-all").textContent = t.admSelectAll(filteredSessions.length);
  $("lbl-filter-summary").textContent = t.admShowing(filteredSessions.length, total, selCount);
  $("lbl-bulk-include-excluded").textContent = t.admIncludeExcluded;

  const busy = isBulkDeleting || isBulkExporting;
  const csvBtn = $("btn-adm-bulk-csv");
  csvBtn.disabled = selCount === 0 || busy;
  csvBtn.textContent = isBulkExporting ? t.admBulkExporting : t.admBulkCsvBtn(selCount);

  const zipBtn = $("btn-adm-bulk-zip");
  zipBtn.disabled = selCount === 0 || busy;
  zipBtn.textContent = isBulkExporting ? t.admBulkExporting : t.admBulkZipBtn(selCount);

  const bulkBtn = $("btn-adm-bulk-del");
  bulkBtn.disabled = selCount === 0 || busy;
  bulkBtn.textContent = isBulkDeleting ? t.admBulkDeleting : t.admBulkDelBtn(selCount);
}

function renderDashboard() {
  if (!dashboardData) return;
  const t = I18N[lang];
  const { stats, sessions: allSessions } = dashboardData;
  const acc = stats.accents || {};

  $("admin-kpis").innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">${escapeHtml(t.kpiSess)}</div>
      <div class="kpi-value">${escapeHtml(stats.total_sessions)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">${escapeHtml(t.kpiClips)}</div>
      <div class="kpi-value">${escapeHtml(stats.active_clips)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">${escapeHtml(t.kpiAccents)}</div>
      <div class="kpi-value sm-text">US ${escapeHtml(acc.US || 0)} · UK ${escapeHtml(acc.UK || 0)} · IN ${escapeHtml(acc.IN || 0)}<br>MX ${escapeHtml(acc.MX || 0)} · CN ${escapeHtml(acc.CN || 0)} · Other ${escapeHtml(acc.Other || 0)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">${escapeHtml(t.kpiNb)}</div>
      <div class="kpi-value${stats.narrowband_clips > 0 ? " warn" : ""}">${escapeHtml(stats.narrowband_clips)}</div>
    </div>
  `;

  const filteredSessions = getFilteredSessions();
  renderFilterBar(allSessions, filteredSessions);

  const container = $("admin-sessions");
  container.innerHTML = "";
  if (!allSessions.length) {
    const empty = document.createElement("div");
    empty.className = "kpi-card";
    empty.style.textAlign = "center";
    empty.style.padding = "32px";
    empty.textContent = t.admEmpty;
    container.appendChild(empty);
    return;
  }

  if (!filteredSessions.length) {
    const empty = document.createElement("div");
    empty.className = "kpi-card";
    empty.style.textAlign = "center";
    empty.style.padding = "28px";
    empty.textContent = t.admNoMatch;
    container.appendChild(empty);
    return;
  }

  filteredSessions.forEach((s) => {
    const clipEntries = Object.entries(s.clips || {}).sort((a, b) => a[0].localeCompare(b[0]));
    const activeCount = clipEntries.filter(([, c]) => !c.excluded).length;
    const { hasNb, hasBt } = getSessionQualityFlags(s);
    const accentOther = s.speaker && s.speaker.accent_other ? ` (${s.speaker.accent_other})` : "";
    const isExpanded = expandedSessions.has(s.session_id);
    const isSelected = selectedSessions.has(s.session_id);

    const card = document.createElement("div");
    card.className = `session-card${isSelected ? " selected" : ""}`;

    const head = document.createElement("div");
    head.className = "session-head";

    const leftWrap = document.createElement("div");
    leftWrap.className = "session-left-wrap";

    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.className = "session-select-chk";
    chk.checked = isSelected;
    chk.setAttribute("aria-label", s.folder_name || s.session_id);
    chk.onchange = () => {
      if (chk.checked) selectedSessions.add(s.session_id);
      else selectedSessions.delete(s.session_id);
      renderDashboard();
    };

    const left = document.createElement("div");
    const badges = [];
    if (!s.completed_at) badges.push(`<span class="badge-incomplete">${escapeHtml(t.admIncomplete)}</span>`);
    else if (hasNb) badges.push(`<span class="badge-warn">${escapeHtml(t.admBandWarn)}</span>`);
    else badges.push(`<span class="badge-ok">${escapeHtml(t.admBandOk)}</span>`);
    if (hasBt) badges.push(`<span class="badge-warn">${escapeHtml(t.admBtWarn)}</span>`);

    left.innerHTML = `
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <span class="session-folder">${escapeHtml(s.folder_name)}${escapeHtml(accentOther)}</span>
        ${badges.join(" ")}
      </div>
      <div class="session-sub">${escapeHtml(
        t.admMicInfo(
          s.client && s.client.mic_label,
          s.client && s.client.browser_sample_rate,
          activeCount,
          clipEntries.length
        )
      )}</div>
    `;

    leftWrap.append(chk, left);

    const right = document.createElement("div");
    right.className = "admin-toolbar";

    const btnToggle = document.createElement("button");
    btnToggle.type = "button";
    btnToggle.className = "btn-outline admin-btn";
    btnToggle.textContent = t.admClipsBtn(clipEntries.length);
    btnToggle.onclick = () => {
      if (expandedSessions.has(s.session_id)) expandedSessions.delete(s.session_id);
      else expandedSessions.add(s.session_id);
      renderDashboard();
    };

    const btnZip = document.createElement("button");
    btnZip.type = "button";
    btnZip.className = "btn-tint admin-btn";
    btnZip.textContent = t.admExportOne;
    btnZip.onclick = () =>
      downloadAuthenticatedFile(
        `/api/admin/export.zip?all=1&session_id=${encodeURIComponent(s.session_id)}`,
        `${s.folder_name}.zip`
      );

    const btnDel = document.createElement("button");
    btnDel.type = "button";
    btnDel.className = "btn-outline admin-btn";
    btnDel.style.color = "#e11d48";
    btnDel.textContent = t.admDelSess;
    btnDel.onclick = () => deleteSession(s.session_id);

    right.append(btnToggle, btnZip, btnDel);
    head.append(leftWrap, right);
    card.appendChild(head);

    if (isExpanded) {
      const wrap = document.createElement("div");
      wrap.className = "clip-table-wrap";
      const table = document.createElement("table");
      table.className = "clip-table";
      table.innerHTML = `
        <thead>
          <tr>
            <th>${escapeHtml(t.thId)}</th>
            <th>${escapeHtml(t.thText)}</th>
            <th>${escapeHtml(t.thCat)}</th>
            <th>${escapeHtml(t.thMetrics)}</th>
            <th>${escapeHtml(t.thHf)}</th>
            <th>${escapeHtml(t.thPlay)}</th>
            <th>${escapeHtml(t.thAction)}</th>
          </tr>
        </thead>
      `;
      const tbody = document.createElement("tbody");
      clipEntries.forEach(([clipId, c]) => {
        const tr = document.createElement("tr");
        if (c.excluded) tr.className = "excluded";
        const qc = c.qc || {};
        const warnings = Array.isArray(qc.warnings) && qc.warnings.length ? ` [${qc.warnings.join(",")}]` : "";
        const key = `${s.session_id}:${clipId}`;
        const isPlaying = activeAudioKey === key;

        tr.innerHTML = `
          <td class="mono">${escapeHtml(clipId)}</td>
          <td class="phrase-cell" style="font-weight:600;">${escapeHtml(c.text)}</td>
          <td class="mono">${escapeHtml(c.category)}</td>
          <td class="mono">${escapeHtml(qc.duration_sec ?? "-")}s · ${escapeHtml(qc.snr_db ?? "-")} dB${escapeHtml(warnings)}</td>
          <td class="mono" style="${qc.narrowband_suspected ? "color:#b45309;font-weight:700;" : ""}">${escapeHtml(qc.hf_4_8khz_ratio ?? "-")}</td>
          <td></td>
          <td></td>
        `;

        const playBtn = document.createElement("button");
        playBtn.type = "button";
        playBtn.className = isPlaying ? "btn-primary admin-btn" : "btn-tint admin-btn";
        playBtn.style.padding = "4px 10px";
        playBtn.textContent = isPlaying ? "■" : "▶";
        playBtn.onclick = () => toggleClipPlayback(s.session_id, clipId);
        tr.children[5].appendChild(playBtn);

        const exBtn = document.createElement("button");
        exBtn.type = "button";
        exBtn.className = "btn-outline admin-btn";
        exBtn.style.padding = "4px 10px";
        exBtn.textContent = c.excluded ? t.admRestore : t.admExclude;
        exBtn.onclick = () => toggleExcludeClip(s.session_id, clipId, !c.excluded);
        tr.children[6].appendChild(exBtn);

        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      wrap.appendChild(table);
      card.appendChild(wrap);
    }

    container.appendChild(card);
  });
}

function applyI18n() {
  const t = I18N[lang];
  document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
  $("lang-btn-en").classList.toggle("active", lang === "en");
  $("lang-btn-zh").classList.toggle("active", lang === "zh");

  $("adm-login-title").textContent = t.admLoginTitle;
  $("inp-admin-pwd").placeholder = t.admPwdPh;
  $("btn-adm-unlock").textContent = t.admUnlock;
  $("lnk-login-back").textContent = t.admBack;
  $("lnk-adm-back").textContent = t.admBack;
  $("adm-title").textContent = t.admTitle;
  $("btn-adm-refresh").textContent = t.admRefresh;
  $("btn-adm-csv").textContent = t.admCsv;
  $("btn-adm-zip").textContent = t.admZip;
  $("btn-adm-zip-all").textContent = t.admZipAll;
  $("btn-adm-lock").textContent = t.admLock;

  renderFilterSelectOptions();
  if (dashboardData) renderDashboard();
}

function init() {
  $("lang-btn-en").onclick = () => {
    lang = "en";
    applyI18n();
  };
  $("lang-btn-zh").onclick = () => {
    lang = "zh";
    applyI18n();
  };

  $("admin-login-form").onsubmit = async (evt) => {
    evt.preventDefault();
    const pwd = $("inp-admin-pwd").value;
    if (!pwd) return;
    adminToken = pwd;
    $("adm-login-err").classList.add("hidden");
    try {
      const ok = await loadDashboard();
      if (ok) {
        sessionStorage.setItem(SESSION_STORAGE_KEY, adminToken);
      }
    } catch (_) {
      lockDashboard(true, I18N[lang].admNetErr);
    }
  };

  $("btn-adm-refresh").onclick = () => {
    loadDashboard().catch(() => {});
  };
  $("btn-adm-csv").onclick = () => downloadAuthenticatedFile("/api/admin/manifest.csv?all=1", "manifest.csv");
  $("btn-adm-zip").onclick = () => downloadAuthenticatedFile("/api/admin/export.zip", "ok_bdx_completed.zip");
  $("btn-adm-zip-all").onclick = () => downloadAuthenticatedFile("/api/admin/export.zip?all=1", "ok_bdx_all.zip");
  $("btn-adm-lock").onclick = () => lockDashboard(false);

  $("btn-preset-trash").onclick = () => applyPreset("trash");
  $("btn-preset-review").onclick = () => applyPreset("review");
  $("btn-preset-ready").onclick = () => applyPreset("ready");

  $("inp-filter-search").oninput = (evt) => {
    filterSearch = evt.target.value || "";
    renderDashboard();
  };

  $("flt-status-all").onclick = () => {
    filterStatus = "all";
    renderDashboard();
  };
  $("flt-status-incomplete").onclick = () => {
    filterStatus = "incomplete";
    renderDashboard();
  };
  $("flt-status-completed").onclick = () => {
    filterStatus = "completed";
    renderDashboard();
  };

  $("sel-filter-clips").onchange = (evt) => {
    filterClips = evt.target.value;
    renderDashboard();
  };
  $("inp-filter-clips-max").oninput = (evt) => {
    const parsed = parseInt(evt.target.value, 10);
    filterClipsMax = Number.isNaN(parsed) ? 0 : Math.max(0, parsed);
    renderDashboard();
  };
  $("sel-filter-quality").onchange = (evt) => {
    filterQuality = evt.target.value;
    renderDashboard();
  };
  $("sel-filter-accent").onchange = (evt) => {
    filterAccent = evt.target.value;
    renderDashboard();
  };
  $("sel-filter-gender").onchange = (evt) => {
    filterGender = evt.target.value;
    renderDashboard();
  };
  $("sel-filter-time").onchange = (evt) => {
    filterTime = evt.target.value;
    renderDashboard();
  };

  $("btn-filter-reset").onclick = () => {
    resetAllFilters();
    renderDashboard();
  };

  $("chk-select-all").onchange = (evt) => {
    const visible = getFilteredSessions();
    if (evt.target.checked) {
      visible.forEach((s) => selectedSessions.add(s.session_id));
    } else {
      visible.forEach((s) => selectedSessions.delete(s.session_id));
    }
    renderDashboard();
  };

  $("btn-adm-bulk-csv").onclick = () => bulkExportSelected("csv");
  $("btn-adm-bulk-zip").onclick = () => bulkExportSelected("zip");
  $("btn-adm-bulk-del").onclick = openBulkDeleteModal;
  $("btn-bulk-cancel").onclick = closeBulkDeleteModal;
  $("btn-bulk-confirm").onclick = confirmBulkDelete;
  $("bulk-delete-modal").onclick = (evt) => {
    if (evt.target === $("bulk-delete-modal") && !isBulkDeleting) closeBulkDeleteModal();
  };

  applyI18n();
  if (adminToken) {
    loadDashboard().catch(() => lockDashboard(false));
  }
}

init();
