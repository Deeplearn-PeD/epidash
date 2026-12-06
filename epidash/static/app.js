/* EpiDash viewer — vanilla JS, hash-routed SPA.
 *
 * Routes:
 *   #/           home: list of published dashboards
 *   #/d/{slug}   dashboard view
 *
 * When a dashboard advertises tweaks_enabled, the Ask-EpidBot panel lets
 * viewers request changes; the tweak turn is processed server-side via
 * EpidBot and the dashboard is refetched when it completes.
 */

const PALETTE = ["#4ade80", "#58a6ff", "#f78c6c", "#c084fc", "#facc15", "#2dd4bf", "#fb7185"];

const app = document.getElementById("app");
const tweakPanel = document.getElementById("tweak-panel");
const tweakToggle = document.getElementById("tweak-toggle");
const tweakBody = document.getElementById("tweak-body");
const tweakLog = document.getElementById("tweak-log");
const tweakInput = document.getElementById("tweak-input");
const tweakSend = document.getElementById("tweak-send");
const askSend = document.getElementById("ask-send");
const blockEditor = document.getElementById("block-editor");
const blockEditorTitle = document.getElementById("block-editor-title");
const blockPosition = document.getElementById("block-position");
const blockPreviewBtn = document.getElementById("block-preview-btn");
const blockInput = document.getElementById("block-input");
const blockPreview = document.getElementById("block-preview");
const blockError = document.getElementById("block-error");
const blockCancel = document.getElementById("block-cancel");
const blockSave = document.getElementById("block-save");

let currentSlug = null;
let currentDashboard = null;
let pollTimer = null;
let tweaksEnabled = false;
let VIEWER = null; // {name, email} when logged in
// share token from ?t= — appended to API calls so restricted dashboards
// work from share links
const SHARE_TOKEN = new URLSearchParams(location.search).get("t") || "";

async function initViewer() {
  try {
    const me = await api("/auth/me");
    VIEWER = me.viewer;
    const chip = document.getElementById("auth-chip");
    const link = document.getElementById("auth-link");
    if (VIEWER) {
      link.textContent = VIEWER.name || VIEWER.email || "…";
      link.href = "/auth/logout";
      chip.dataset.i18nTitle = "sign_out";
      link.title = t("sign_out");
    } else if (me.login_enabled) {
      link.textContent = t("sign_in");
      link.href = "/auth/login";
    } else {
      chip.hidden = true;
    }
  } catch (_) { /* auth probe is best effort */ }
}

function withToken(path) {
  return SHARE_TOKEN
    ? path + (path.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(SHARE_TOKEN)
    : path;
}

const HEART_SVG =
  '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">' +
  '<path class="heart-path" d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 ' +
  '2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 ' +
  '19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"/>' +
  "</svg>";

const LIKED_STORAGE_KEY = "epidash-liked-dashboards";

function likedSet() {
  try { return new Set(JSON.parse(localStorage.getItem(LIKED_STORAGE_KEY) || "[]")); }
  catch (_) { return new Set(); }
}

function setLiked(slug, liked) {
  const set = likedSet();
  if (liked) set.add(slug); else set.delete(slug);
  localStorage.setItem(LIKED_STORAGE_KEY, JSON.stringify([...set]));
}

// ───────────────────────────── routing ─────────────────────────────

async function route() {
  const hash = location.hash || "#/";
  const dashMatch = hash.match(/^#\/d\/([A-Za-z0-9_-]+)$/);
  stopTweakPolling();
  if (dashMatch) {
    await showDashboard(dashMatch[1]);
  } else {
    await showHome();
  }
}

window.addEventListener("hashchange", route);

// ───────────────────────── card metadata helpers ───────────────────

// Flag emoji for a stored dashboard language ("" when unknown).
function flagFor(lang) {
  const l = String(lang || "").toLowerCase();
  if (l.startsWith("pt")) return "🇧🇷";
  if (l.startsWith("en")) return "🇬🇧";
  return "";
}

// Unambiguous function/content words per language, for guessing the
// language of dashboards created before `language` was tracked.
const LANG_HINTS = {
  "pt-BR": new Set([
    "de", "da", "do", "das", "dos", "em", "no", "na", "nas", "nos",
    "com", "por", "para", "uma", "um", "que", "casos", "óbitos",
    "mortalidade", "semana", "saúde", "notificações", "vigilância",
    "febre", "brasileira", "brasileiro", "brasil",
  ]),
  en: new Set([
    "of", "the", "and", "for", "with", "cases", "deaths", "mortality",
    "week", "weekly", "health", "surveillance", "report", "fever",
    "brazil",
  ]),
};

function guessLanguage(text) {
  const words = String(text).toLowerCase().split(/[^\p{L}]+/u).filter(Boolean);
  let pt = 0, en = 0;
  for (const w of words) {
    if (LANG_HINTS["pt-BR"].has(w)) pt += 1;
    if (LANG_HINTS.en.has(w)) en += 1;
  }
  if (pt > en) return "pt-BR";
  if (en > pt) return "en";
  return "";
}

function formatDateTime(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString(CURRENT_LANG, {
    day: "2-digit", month: "2-digit", year: "numeric",
    hour: "2-digit", minute: "2-digit",
  });
}

// ───────────────────────────── home ────────────────────────────────

async function showHome() {
  currentSlug = null;
  currentDashboard = null;
  tweaksEnabled = false;
  tweakPanel.hidden = true;
  document.getElementById("dash-status").hidden = true;
  app.innerHTML =
    '<div class="home">' +
    `<div class="home-head"><h1>${t("home_title")}</h1>` +
    `<input id="dash-search" type="search" placeholder="${t("search_placeholder")}" aria-label="${t("search_placeholder")}"></div>` +
    '<div id="list" class="dash-grid"></div></div>';
  let dashboards;
  try {
    dashboards = await api("/api/dashboards");
  } catch (e) {
    app.innerHTML = `<p class="empty">${t("load_failed")}${esc(String(e))}</p>`;
    return;
  }
  const list = document.getElementById("list");
  const search = document.getElementById("dash-search");
  const paint = () => {
    const q = (search.value || "").trim().toLowerCase();
    const matches = dashboards.filter((d) =>
      !q ||
      (d.title || "").toLowerCase().includes(q) ||
      (d.description || "").toLowerCase().includes(q) ||
      (d.created_by || "").toLowerCase().includes(q)
    );
    list.innerHTML = "";
    if (!matches.length) {
      list.innerHTML = `<p class="empty">${dashboards.length ? t("no_match") : t("no_dashboards")}</p>`;
      return;
    }
    for (const d of matches) {
      const a = document.createElement("a");
      a.className = "dash-card";
      a.href = `#/d/${d.slug}`;
      const lang = d.language || guessLanguage(`${d.title} ${d.description || ""}`);
      const flag = flagFor(lang);
      const flagHtml = flag
        ? `<span class="dash-card-flag" title="${esc(lang)}" lang="${esc(lang)}">${flag}</span>`
        : "";
      const by = d.created_by
        ? `<span class="dash-card-by">${t("by")} ${esc(d.created_by)}</span>` : "";
      const when = d.created_at
        ? `<time class="dash-card-date" datetime="${esc(d.created_at)}" title="${t("created_at")}">${esc(formatDateTime(d.created_at))}</time>` : "";
      const left = [by, when].filter(Boolean).join('<span class="dash-card-sep">·</span>');
      a.innerHTML =
        `<h3>${flagHtml}${esc(d.title)}</h3><p>${esc(d.description || "")}</p>` +
        `<p class="dash-card-meta"><span class="dash-card-left">${left}</span><span>♥ ${d.likes ?? 0}</span></p>`;
      list.appendChild(a);
    }
  };
  search.addEventListener("input", paint);
  paint();
}

// ───────────────────────────── dashboard ───────────────────────────

async function showDashboard(slug) {
  currentSlug = slug;
  app.innerHTML = `<p class="empty">${t("loading")}</p>`;
  let data;
  try {
    data = await api(withToken(`/api/dashboards/${encodeURIComponent(slug)}`));
  } catch (e) {
    currentDashboard = null;
    if (e.status === 403) {
      app.innerHTML =
        `<p class="empty">${t("login_required")}</p>` +
        '<p class="empty"><a class="action-btn" href="/auth/login">' + t("login_cta") + '</a></p>';
    } else {
      app.innerHTML = `<p class="empty">${t("not_found")}</p>`;
    }
    tweakPanel.hidden = true;
    return;
  }
  currentDashboard = data;

  tweaksEnabled = !!data.tweaks_enabled;
  tweakLog.innerHTML = "";
  tweakPanel.hidden = !tweaksEnabled;
  tweakBody.hidden = true;

  const status = document.getElementById("dash-status");
  status.hidden = false;
  status.classList.add("live");
  status.textContent = t("live");

  const byLine = data.created_by ? `${t("by")} ${esc(data.created_by)}` : "";
  const claimBtn = data.claimable
    ? `<button id="claim-btn" class="claim-btn" title="${t("claim_title")}">${t("claim")}</button>`
    : "";
  const bylineHtml = [byLine, claimBtn].filter(Boolean).join(" ");
  app.innerHTML = `
    <div class="dash-head">
      <a class="back-link" href="#/">${t("back")}</a>
      <div class="dash-title-row">
        <h1>${esc(data.title)}</h1>
        <div class="dash-actions">
          ${data.can_edit ? `<button id="add-block-btn" class="action-btn" title="${t("add_text_title")}">${t("add_text")}</button>` : ""}
          <button id="like-btn" class="action-btn like-btn" title="Like this dashboard">
            ${HEART_SVG}<span id="like-count">${data.likes ?? 0}</span>
          </button>
          <div class="export-wrap">
            <button id="export-btn" class="action-btn" title="${t("export_title")}">${t("export")}</button>
            <div id="export-menu" class="export-menu" hidden>
              <button data-export="png">${t("export_png")}</button>
              <button data-export="pdf">${t("export_pdf")}</button>
              <button data-export="json">${t("export_json")}</button>
            </div>
          </div>
          <button id="share-btn" class="action-btn" title="${t("share_title")}">${t("permalink")}</button>
        </div>
      </div>
      <p class="dash-byline">${bylineHtml}</p>
      <p>${esc(data.description || "")}</p>
    </div>
    <div class="chart-grid" id="charts"></div>`;

  wireDashActions(slug, data.likes ?? 0, !!data.viewer_liked);

  const claimButton = document.getElementById("claim-btn");
  if (claimButton) {
    claimButton.addEventListener("click", async () => {
      claimButton.disabled = true;
      try {
        await api(`/api/dashboards/${encodeURIComponent(slug)}/claim`, {
          method: "POST",
        });
        // re-render: byline, add-block button and block tools all update
        await showDashboard(slug);
      } catch (e) {
        claimButton.disabled = false;
      }
    });
  }

  const grid = document.getElementById("charts");

  const charts = [...data.charts].sort(
    (a, b) => (a.position.order ?? a.id) - (b.position.order ?? b.id)
  );
  for (const chart of charts) {
    const card = document.createElement("div");
    card.className =
      "chart-card" +
      (chart.position.width === "half" ? "" : " full") +
      (chart.kind === "markdown" && !chart.title ? " text-card" : "");
    const srcBadge = chart.source
      ? `<span class="src-badge src-${esc(chart.source.status)}" title="Auto-updates every ${esc(String(chart.source.refresh_interval_s))}s · last refresh: ${esc(String(chart.source.last_refreshed_at || "never"))} (${esc(chart.source.status)})">⇣ auto</span>`
      : "";
    const tools = data.can_edit && chart.kind === "markdown"
      ? `<span class="block-tools">` +
        `<button class="block-tool" data-act="edit" data-id="${chart.id}" title="${t("edit_block")}">✎</button>` +
        `<button class="block-tool" data-act="delete" data-id="${chart.id}" title="${t("delete_block")}">✕</button>` +
        `</span>`
      : "";
    // untitled markdown blocks are narrative text boxes: no "markdown" heading
    const head = chart.title || chart.kind !== "markdown"
      ? `<h2>${esc(chart.title || chart.kind)}${srcBadge}</h2>`
      : "";
    card.innerHTML = head + `<div class="plot"></div>` + tools;
    grid.appendChild(card);
    try {
      renderChart(card.querySelector(".plot"), chart);
    } catch (e) {
      card.querySelector(".plot").innerHTML =
        `<p class="empty">${t("render_failed")}${esc(String(e))}</p>`;
    }
  }

  if (data.can_edit) wireBlockEditor(slug);

  if (tweaksEnabled) pollForUpdates(data.updated_at);
}

function wireDashActions(slug, serverLikes, viewerLiked = false) {
  const likeBtn = document.getElementById("like-btn");
  const likeCount = document.getElementById("like-count");
  const shareBtn = document.getElementById("share-btn");
  let likes = serverLikes;
  let busy = false;

  const paint = (liked) => {
    likeCount.textContent = likes;
    likeBtn.classList.toggle("liked", liked);
    likeBtn.title = liked ? t("unlike") : t("like");
  };

  // logged-in viewers get server-side like state; anonymous viewers fall
  // back to a localStorage marker
  let liked = VIEWER ? viewerLiked : likedSet().has(slug);
  // reconcile: a stored like that the server no longer counts was reset
  if (liked && likes === 0) { setLiked(slug, false); liked = false; }
  paint(liked);

  likeBtn.addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    const goingToLike = !liked;
    likeCount.textContent = likes + (goingToLike ? 1 : -1); // optimistic
    try {
      const res = await api(withToken(`/api/dashboards/${encodeURIComponent(slug)}/like`), {
        method: goingToLike ? "POST" : "DELETE",
      });
      likes = res.likes;
      liked = goingToLike;
      if (!VIEWER) setLiked(slug, liked);
    } catch (_) { /* keep server truth on failure */ }
    paint(liked);
    busy = false;
  });

  shareBtn.addEventListener("click", async () => {
    const url = `${location.origin}/#/d/${encodeURIComponent(slug)}`;
    const original = shareBtn.textContent;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(url);
      } else {
        const ta = document.createElement("textarea");
        ta.value = url;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      shareBtn.textContent = t("copied");
    } catch (_) {
      shareBtn.textContent = url;
    }
    shareBtn.disabled = true;
    setTimeout(() => {
      shareBtn.textContent = original;
      shareBtn.disabled = false;
    }, 1600);
  });

  const exportBtn = document.getElementById("export-btn");
  const exportMenu = document.getElementById("export-menu");
  exportBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    exportMenu.hidden = !exportMenu.hidden;
  });
  document.addEventListener("click", (e) => {
    if (!exportMenu.hidden && !exportMenu.contains(e.target)) exportMenu.hidden = true;
  });
  exportMenu.querySelectorAll("button").forEach((b) => {
    b.addEventListener("click", async () => {
      exportMenu.hidden = true;
      if (b.dataset.export === "png") {
        exportBtn.disabled = true;
        try { await exportPng(); } finally { exportBtn.disabled = false; }
      } else if (b.dataset.export === "pdf") {
        window.print();
      } else {
        location.href = `/api/dashboards/${encodeURIComponent(slug)}/export`;
      }
    });
  });
}

// ───────────────────── text block editor (owner) ───────────────────

let editingBlock = null;

function displayOrdered(excludeId = null) {
  return [...currentDashboard.charts]
    .filter((c) => c.id !== excludeId)
    .sort((a, b) => (a.position.order ?? a.id) - (b.position.order ?? b.id));
}

function buildPositionOptions(chart) {
  const options = [`<option value="top">${t("block_position_top")}</option>`];
  if (chart) options.push(`<option value="" selected>${t("block_keep_position")}</option>`);
  options.push(`<option value="end"${chart ? "" : " selected"}>${t("block_position_end")}</option>`);
  for (const c of displayOrdered(chart ? chart.id : null)) {
    const label = c.title || t("block_generic");
    options.push(`<option value="after:${c.id}">${t("block_position_after")} ${esc(label)}</option>`);
  }
  blockPosition.innerHTML = options.join("");
}

function openBlockEditor(chart = null) {
  editingBlock = chart;
  blockEditorTitle.textContent = chart ? t("block_edit_title") : t("block_new_title");
  blockInput.value = chart ? String((chart.data || {}).text || "") : "";
  blockError.hidden = true;
  blockError.textContent = "";
  buildPositionOptions(chart);
  showPreview(false);
  blockEditor.hidden = false;
  blockInput.focus();
}

function closeBlockEditor() {
  blockEditor.hidden = true;
  editingBlock = null;
}

function showPreview(on) {
  if (on) {
    blockPreview.innerHTML = renderMarkdownText(blockInput.value);
    maybeRenderMath(blockPreview, blockInput.value);
  }
  blockPreview.hidden = !on;
  blockInput.hidden = on;
  blockPreviewBtn.textContent = on ? t("block_write") : t("block_preview");
}

function setBlockBusy(busy) {
  blockSave.disabled = busy;
  blockCancel.disabled = busy;
}

async function saveBlock() {
  const body = { text: blockInput.value };
  const pos = blockPosition.value;
  if (pos === "top") body.top = true;
  else if (pos.startsWith("after:")) body.after = Number(pos.slice(6));
  setBlockBusy(true);
  blockError.hidden = true;
  try {
    const base = `/api/dashboards/${encodeURIComponent(currentSlug)}/blocks`;
    if (editingBlock) {
      await api(withToken(`${base}/${editingBlock.id}`), {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } else {
      await api(withToken(base), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    }
    closeBlockEditor();
    await showDashboard(currentSlug);
  } catch (e) {
    blockError.textContent = t("block_error") + String(e.message || e);
    blockError.hidden = false;
  }
  setBlockBusy(false);
}

blockPreviewBtn.addEventListener("click", () => showPreview(blockPreview.hidden));
blockCancel.addEventListener("click", closeBlockEditor);
blockSave.addEventListener("click", saveBlock);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !blockEditor.hidden) closeBlockEditor();
});

function wireBlockEditor(slug) {
  const addBtn = document.getElementById("add-block-btn");
  if (addBtn) addBtn.addEventListener("click", () => openBlockEditor());
  document.querySelectorAll(".block-tool").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.preventDefault();
      e.stopPropagation();
      const id = Number(btn.dataset.id);
      if (btn.dataset.act === "delete") {
        if (!window.confirm(t("delete_block_confirm"))) return;
        try {
          await api(
            withToken(`/api/dashboards/${encodeURIComponent(slug)}/blocks/${id}`),
            { method: "DELETE" },
          );
        } catch (_) { /* keep the page as-is on failure */ }
        showDashboard(slug);
      } else {
        const chart = currentDashboard.charts.find((c) => c.id === id);
        if (chart) openBlockEditor(chart);
      }
    });
  });
}

// ───────────────────────────── export ──────────────────────────────

const EXPORT_FONT = "system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif";
const EXPORT_MARGIN = 40;
const EXPORT_HEADER_H = 118;
const EXPORT_MAX_H = 16000; // stay under browser canvas limits

async function exportPng() {
  const data = currentDashboard;
  const grid = document.getElementById("charts");
  if (!data || !grid) return;

  const gridRect = grid.getBoundingClientRect();
  const W = Math.round(gridRect.width) + EXPORT_MARGIN * 2;
  const H = Math.min(
    Math.round(gridRect.height) + EXPORT_HEADER_H + EXPORT_MARGIN,
    EXPORT_MAX_H
  );
  const canvas = document.createElement("canvas");
  canvas.width = W;
  canvas.height = H;
  const ctx = canvas.getContext("2d");
  ctx.textBaseline = "top";
  ctx.fillStyle = "#0d1117";
  ctx.fillRect(0, 0, W, H);

  // header
  let y = EXPORT_MARGIN;
  ctx.fillStyle = "#e6edf3";
  ctx.font = `700 26px ${EXPORT_FONT}`;
  ctx.fillText(data.title, EXPORT_MARGIN, y);
  y += 36;
  ctx.fillStyle = "#8b949e";
  ctx.font = `14px ${EXPORT_FONT}`;
  const by = data.created_by ? `by ${data.created_by} · ` : "";
  ctx.fillText(`${by}${new Date().toLocaleDateString()}`, EXPORT_MARGIN, y);
  if (data.description) {
    y += 24;
    ctx.fillText(String(data.description).slice(0, 200), EXPORT_MARGIN, y);
  }

  // DOM-position helpers: everything is painted 1:1 where it sits on the page
  const gridTop = EXPORT_MARGIN + EXPORT_HEADER_H;
  const rel = (el) => {
    const r = el.getBoundingClientRect();
    return {
      x: r.left - gridRect.left + EXPORT_MARGIN,
      y: r.top - gridRect.top + gridTop,
      w: r.width,
      h: r.height,
    };
  };

  for (const card of grid.querySelectorAll(".chart-card")) {
    const c = rel(card);
    if (c.y + c.h > H) break; // beyond canvas cap
    ctx.fillStyle = "#161b22";
    ctx.fillRect(c.x, c.y, c.w, c.h);
    ctx.strokeStyle = "#30363d";
    ctx.strokeRect(c.x + 0.5, c.y + 0.5, c.w - 1, c.h - 1);
    // untitled text blocks have no heading
    const headEl = card.querySelector("h2");
    if (headEl) {
      ctx.fillStyle = "#8b949e";
      ctx.font = `600 15px ${EXPORT_FONT}`;
      ctx.fillText(headEl.textContent, c.x + 18, c.y + 18);
    }

    const plotEl = card.querySelector(".plot");
    if (plotEl && plotEl.data) {
      // rasterize the chart at its on-screen size (scale 2 for crispness)
      const p = rel(plotEl);
      const img = await loadImage(
        await Plotly.toImage(plotEl, {
          format: "png",
          width: Math.max(1, Math.round(p.w)),
          height: Math.max(1, Math.round(p.h)),
          scale: 2,
        })
      );
      ctx.drawImage(img, p.x, p.y, p.w, p.h);
      continue;
    }
    const kpi = card.querySelector(".kpi-row");
    const table = card.querySelector(".data-table");
    const md = card.querySelector(".markdown-body");
    if (kpi) drawKpiCard(ctx, kpi, rel);
    else if (table) drawTableCard(ctx, table, rel, H);
    else if (md) drawMarkdownCard(ctx, md, rel, H);
  }

  const a = document.createElement("a");
  a.href = canvas.toDataURL("image/png");
  a.download = `${currentSlug || "dashboard"}.png`;
  a.click();
}

function loadImage(url) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = reject;
    img.src = url;
  });
}

function drawKpiCard(ctx, kpiEl, rel) {
  const value = kpiEl.querySelector(".kpi-value");
  const unit = kpiEl.querySelector(".kpi-unit");
  const delta = kpiEl.querySelector(".kpi-delta");
  const label = kpiEl.parentElement.querySelector(".kpi-label");

  if (value) {
    const r = rel(value);
    ctx.fillStyle = "#4ade80";
    ctx.font = `700 40px ${EXPORT_FONT}`;
    ctx.fillText(value.textContent, r.x, r.y);
    let cx = r.x + ctx.measureText(value.textContent).width + 10;
    if (unit) {
      ctx.fillStyle = "#8b949e";
      ctx.font = `16px ${EXPORT_FONT}`;
      ctx.fillText(unit.textContent, cx, r.y + 14);
      cx += ctx.measureText(unit.textContent).width + 10;
    }
    if (delta) {
      ctx.fillStyle = delta.textContent.trim().startsWith("-") ? "#f85149" : "#4ade80";
      ctx.font = `600 14px ${EXPORT_FONT}`;
      ctx.fillText(delta.textContent, cx, r.y + 16);
    }
  }
  if (label) {
    const r = rel(label);
    ctx.fillStyle = "#8b949e";
    ctx.font = `13px ${EXPORT_FONT}`;
    ctx.fillText(label.textContent, r.x, r.y);
  }
}

function drawTableCard(ctx, tableEl, rel, canvasH) {
  const headCells = [...tableEl.querySelectorAll("thead th")];
  const rows = [...tableEl.querySelectorAll("tbody tr")];
  if (!headCells.length || !rows.length) return;

  // column geometry from the real header cells
  const cols = headCells.map((th) => {
    const r = rel(th);
    return { x: r.x, y: r.y, w: r.w, label: th.textContent };
  });
  const rowH = rel(rows[0]).h || 34;

  ctx.font = `600 13px ${EXPORT_FONT}`;
  cols.forEach((col) => {
    ctx.fillStyle = "#8b949e";
    drawClipped(ctx, col.label, col.x + 10, cols[0].y + 9, col.w);
  });

  ctx.font = `13px ${EXPORT_FONT}`;
  for (const tr of rows) {
    const ry = rel(tr).y;
    if (ry > canvasH - 40) break;
    [...tr.querySelectorAll("td")].forEach((td, i) => {
      if (i >= cols.length) return;
      ctx.fillStyle = "#e6edf3";
      drawClipped(ctx, td.textContent, cols[i].x + 10, ry + 9, cols[i].w);
    });
  }
}

function drawClipped(ctx, text, x, y, maxW) {
  let t = String(text);
  if (ctx.measureText(t).width > maxW - 12) {
    while (t.length > 1 && ctx.measureText(t + "…").width > maxW - 12) t = t.slice(0, -1);
    t += "…";
  }
  ctx.fillText(t, x, y);
}

function wrapText(ctx, text, maxW) {
  const out = [];
  let cur = "";
  for (const w of String(text).split(/\s+/).filter(Boolean)) {
    const test = cur ? cur + " " + w : w;
    if (ctx.measureText(test).width > maxW && cur) { out.push(cur); cur = w; }
    else cur = test;
  }
  if (cur) out.push(cur);
  return out;
}

function drawMarkdownCard(ctx, mdEl, rel, canvasH) {
  // markdown is exported as wrapped plain text (documented limitation)
  const r = rel(mdEl);
  ctx.font = `14px ${EXPORT_FONT}`;
  let y = r.y;
  for (const raw of String(mdEl.innerText || "").split("\n")) {
    const line = raw.trimEnd();
    if (!line) { y += 10; continue; }
    for (const piece of wrapText(ctx, line, r.w)) {
      if (y > canvasH - 30) return;
      ctx.fillStyle = "#e6edf3";
      ctx.fillText(piece, r.x, y);
      y += 20;
    }
  }
}

async function pollForUpdates(since) {
  stopTweakPolling();
  const slug = currentSlug;
  const tick = async () => {
    if (currentSlug !== slug) return;
    try {
      const head = await api(withToken(`/api/dashboards/${encodeURIComponent(slug)}`));
      if (head.updated_at !== since && currentSlug === slug) {
        await showDashboard(slug);
        addTweakMsg("agent", t("updated"));
        return;
      }
    } catch (_) { /* transient; keep polling */ }
    pollTimer = setTimeout(tick, 5000);
  };
  pollTimer = setTimeout(tick, 5000);
}

function stopTweakPolling() {
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
}

// ───────────────────────────── renderers ───────────────────────────

// Plotly (4.8 MB) is loaded on demand: home/gallery pages never fetch it.
let plotlyPromise = null;
function ensurePlotly() {
  if (window.Plotly) return Promise.resolve();
  if (!plotlyPromise) {
    plotlyPromise = new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = "/vendor/plotly.min.js";
      s.onload = () => resolve();
      s.onerror = () => {
        plotlyPromise = null;
        reject(new Error("Failed to load the charting library"));
      };
      document.head.appendChild(s);
    });
  }
  return plotlyPromise;
}

function renderChart(el, chart) {
  const { kind, data, spec = {} } = chart;
  if (kind === "kpi") return renderKpi(el, data, spec);
  if (kind === "table") return renderTable(el, data, spec);
  if (kind === "choropleth") {
    el.classList.add("plot-aspect", "plot-aspect-geo");
    return renderChoropleth(el, data, spec);
  }
  if (kind === "markdown") return renderMarkdown(el, data);
  // plot kinds go through Plotly: keep a pleasant, predictable
  // aspect ratio instead of stretching to the card width
  el.classList.add("plot-aspect");
  el.innerHTML = `<p class="empty">${t("loading_chart")}</p>`;
  ensurePlotly()
    .then(() => renderPlotlyChart(el, kind, data, spec))
    .catch((e) => {
      el.innerHTML = `<p class="empty">${t("render_failed")}${esc(String(e))}</p>`;
    });
}

function renderMarkdownText(text) {
  // All markdown passes DOMPurify before touching the DOM.
  return DOMPurify.sanitize(marked.parse(String(text || "")));
}

function renderMarkdown(el, data) {
  el.innerHTML = `<div class="markdown-body">${renderMarkdownText(data.text)}</div>`;
  // math renders AFTER sanitization: KaTeX output is never stripped and
  // can never bypass DOMPurify
  maybeRenderMath(el, data.text);
}

// ───────────────────────── math (KaTeX) ────────────────────────────

// KaTeX (like Plotly) loads on demand: only when a text block contains
// math delimiters. A stray "$" in prose won't load it or render math
// unless it wraps something that looks like an expression.
const MATH_RE = /\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$\S[^\n$]*?\$/;

let katexPromise = null;
function ensureKatex() {
  if (window.renderMathInElement) return Promise.resolve();
  if (!katexPromise) {
    katexPromise = new Promise((resolve, reject) => {
      const css = document.createElement("link");
      css.rel = "stylesheet";
      css.href = "/vendor/katex/katex.min.css";
      document.head.appendChild(css);
      const js = document.createElement("script");
      js.src = "/vendor/katex/katex.min.js";
      js.onload = () => {
        const auto = document.createElement("script");
        auto.src = "/vendor/katex/auto-render.min.js";
        auto.onload = resolve;
        auto.onerror = () => {
          katexPromise = null;
          reject(new Error("Failed to load the math renderer"));
        };
        document.head.appendChild(auto);
      };
      js.onerror = () => {
        katexPromise = null;
        reject(new Error("Failed to load the math renderer"));
      };
      document.head.appendChild(js);
    });
  }
  return katexPromise;
}

function renderMath(el) {
  // auto-render only rewrites text nodes; the surrounding HTML is
  // already sanitized, so this is safe
  window.renderMathInElement(el, {
    delimiters: [
      { left: "$$", right: "$$", display: true },
      { left: "\\[", right: "\\]", display: true },
      { left: "\\(", right: "\\)", display: false },
      { left: "$", right: "$", display: false },
    ],
    ignoredTags: ["script", "noscript", "style", "textarea", "pre", "code"],
  });
}

function maybeRenderMath(el, text) {
  if (!MATH_RE.test(String(text || ""))) return;
  ensureKatex().then(() => renderMath(el)).catch(() => { /* leave raw */ });
}

function formatKpiValue(value) {
  // Thousands separators for numbers; non-numeric strings stay as-is.
  if (value == null || String(value).trim() === "") return String(value ?? "");
  const n = typeof value === "number" ? value : Number(String(value).trim());
  if (Number.isFinite(n)) {
    return n.toLocaleString(undefined, { maximumFractionDigits: 2 });
  }
  return String(value);
}

function renderKpi(el, data, spec) {
  const delta = data.delta != null && data.delta !== ""
    ? `<span class="kpi-delta ${String(data.delta).trim().startsWith("-") ? "down" : "up"}">${esc(String(data.delta))}</span>`
    : "";
  el.innerHTML = `
    <div class="kpi-row">
      <span class="kpi-value">${esc(formatKpiValue(data.value))}</span>
      ${data.unit ? `<span class="kpi-unit">${esc(String(data.unit))}</span>` : ""}
      ${delta}
    </div>
    ${data.label ? `<div class="kpi-label">${esc(String(data.label))}</div>` : ""}`;
}

function renderTable(el, data, spec) {
  const columns = data.columns || [];
  const rows = data.rows || [];
  const table = document.createElement("table");
  table.className = "data-table";
  table.innerHTML =
    "<thead><tr>" +
    columns.map((c, i) => `<th data-col="${i}">${esc(c)}</th>`).join("") +
    "</tr></thead><tbody></tbody>";
  const tbody = table.querySelector("tbody");
  let view = rows.map(r => r.slice());
  const paint = () => {
    tbody.innerHTML = view.map(r => "<tr>" + r.map(v => `<td>${esc(String(v))}</td>`).join("") + "</tr>").join("");
  };
  table.querySelectorAll("th").forEach(th => {
    th.addEventListener("click", () => {
      const col = Number(th.dataset.col);
      view.sort((a, b) => {
        const x = a[col], y = b[col];
        if (typeof x === "number" && typeof y === "number") return x - y;
        return String(x).localeCompare(String(y));
      });
      paint();
    });
  });
  paint();
  el.innerHTML = "";
  el.appendChild(table);
}

function renderChoropleth(el, data, spec) {
  const locations = Object.keys(data.values || {});
  const z = locations.map(k => data.values[k]);
  Promise.all([
    fetch("/geo/br-states.json").then(r => r.json()),
    ensurePlotly(),
  ]).then(([geojson]) => {
    const trace = {
      type: "choropleth",
      geojson,
      featureidkey: "properties.sigla",
      locations,
      z,
      colorscale: spec.colorscale || "Viridis",
      marker: { line: { color: "#0d1117", width: 0.6 } },
      showscale: true,
    };
    const layout = baseLayout(spec);
    layout.geo = {
      scope: "south america",
      fitbounds: "locations",
      bgcolor: "rgba(0,0,0,0)",
      showcountries: false,
      showcoastlines: false,
      showland: false,
    };
    layout.margin = { t: 10, b: 10, l: 0, r: 0 };
    Plotly.newPlot(el, [trace], layout, config());
  });
}

function renderPlotlyChart(el, kind, data, spec) {
  const columns = data.columns || [];
  const rows = data.rows || [];
  let traces;

  if (kind === "pie") {
    traces = [{
      type: "pie",
      labels: rows.map(r => r[0]),
      values: rows.map(r => Number(r[1])),
      hole: spec.hole ?? 0.45,
      textinfo: "label+percent",
    }];
  } else if (kind === "histogram") {
    traces = histogramTraces(rows, spec);
  } else if (kind === "box") {
    traces = boxTraces(columns, rows, spec);
  } else if (kind === "heatmap") {
    traces = heatmapTraces(rows, spec);
  } else {
    // line/bar/scatter/area share the x/y series logic
    traces = xyTraces(columns, rows, spec, kind);
  }

  const layout = baseLayout(spec);
  layout.margin = { t: 10, b: 40, l: 50, r: 10 };
  if (spec.y_label) layout.yaxis.title = { text: spec.y_label };
  if (spec.x_label) layout.xaxis.title = { text: spec.x_label };
  if (traces.length > 1) layout.showlegend = true;
  Plotly.newPlot(el, traces, layout, config());
}

// Cartesian x/y kinds: the first column is x; when it is categorical and
// more than one other column exists, each remaining column becomes a
// named series (same envelope as line charts).
function xyTraces(columns, rows, spec, kind) {
  const traceType = kind === "bar" ? "bar" : "scatter";
  const mode = kind === "line" ? "lines+markers"
    : kind === "scatter" ? "markers"
    : kind === "area" ? "lines"
    : undefined;

  if (columns.length > 2 && rows.every(r => typeof r[0] === "string")) {
    // first column = x, every other column = a series
    return columns.slice(1).map((col, i) => {
      const trace = {
        type: traceType,
        mode,
        name: col,
        x: rows.map(r => r[0]),
        y: rows.map(r => Number(r[i + 1])),
        line: { color: PALETTE[i % PALETTE.length] },
        marker: { color: spec.color || PALETTE[i % PALETTE.length] },
      };
      if (kind === "area") trace.fill = i === 0 ? "tozeroy" : "tonexty";
      return trace;
    });
  }

  const trace = {
    type: traceType,
    mode,
    x: rows.map(r => r[0]),
    y: rows.map(r => Number(r[1])),
    line: { color: spec.color || PALETTE[0], shape: spec.shape || "linear" },
    marker: { color: spec.color || PALETTE[0] },
  };
  if (kind === "area") trace.fill = "tozeroy";
  return [trace];
}

// Distribution of the first column's values; spec.bins caps the bin count.
function histogramTraces(rows, spec) {
  const trace = {
    type: "histogram",
    x: rows.map(r => r[0]),
    marker: { color: spec.color || PALETTE[0] },
  };
  if (spec.bins) trace.nbinsx = Number(spec.bins);
  return [trace];
}

// Box plots, two shapes: [category, value] pairs draw one box per
// category; otherwise each numeric column becomes its own box.
function boxTraces(columns, rows, spec) {
  if (rows.length > 0 && rows.every(r => typeof r[0] === "string")) {
    return [{
      type: "box",
      x: rows.map(r => r[0]),
      y: rows.map(r => Number(r[1])),
      marker: { color: spec.color || PALETTE[0] },
    }];
  }
  return columns.map((col, i) => ({
    type: "box",
    name: col,
    y: rows.map(r => Number(r[i])),
    marker: { color: spec.color || PALETTE[i % PALETTE.length] },
  }));
}

// Matrix from [x, y, z] row triplets (e.g. week × region incidence).
function heatmapTraces(rows, spec) {
  const xVals = [...new Set(rows.map(r => r[0]))];
  const yVals = [...new Set(rows.map(r => r[1]))];
  const z = yVals.map(() => xVals.map(() => null));
  rows.forEach(r => {
    const xi = xVals.indexOf(r[0]);
    const yi = yVals.indexOf(r[1]);
    if (xi !== -1 && yi !== -1) z[yi][xi] = r[2] == null ? null : Number(r[2]);
  });
  return [{
    type: "heatmap",
    x: xVals,
    y: yVals,
    z,
    colorscale: spec.colorscale || "Viridis",
  }];
}

function baseLayout(spec) {
  return {
    paper_bgcolor: "rgba(0,0,0,0)",
    plot_bgcolor: "rgba(0,0,0,0)",
    font: { color: "#8b949e", family: "inherit" },
    xaxis: { gridcolor: "#21262d", zeroline: false },
    yaxis: { gridcolor: "#21262d", zeroline: false },
    showlegend: false,
    legend: { orientation: "h", y: -0.2 },
    ...spec.layout,
  };
}

function config() {
  return {
    responsive: true,
    // modebar appears on hover; gives zoom/pan plus "Reset axes"
    // (cartesian) and reset-view buttons for geo maps. Double-click
    // also resets the view.
    displayModeBar: true,
    displaylogo: false,
    scrollZoom: true,
    modeBarButtonsToRemove: [
      "select2d", "lasso2d",
      "hoverClosestCartesian", "hoverCompareCartesian",
      "toggleSpikelines",
    ],
  };
}

// ───────────────────────────── tweak panel ─────────────────────────

tweakToggle.addEventListener("click", () => { tweakBody.hidden = !tweakBody.hidden; });

tweakSend.addEventListener("click", () => sendTweak("tweak"));
askSend.addEventListener("click", () => sendTweak("question"));
tweakInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendTweak("question"); }
});

function setSendBusy(busy) {
  tweakSend.disabled = busy;
  askSend.disabled = busy;
}

async function sendTweak(kind) {
  const request = tweakInput.value.trim();
  if (!request || !currentSlug) return;
  setSendBusy(true);
  addTweakMsg("user", request);
  tweakInput.value = "";
  try {
    const res = await api(
      `/api/dashboards/${encodeURIComponent(currentSlug)}/${kind === "question" ? "ask" : "tweak"}`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ request }),
      }
    );
    await pollTweak(res.tweak_id);
  } catch (e) {
    addTweakMsg("error", String(e.message || e));
    setSendBusy(false);
  }
}

async function pollTweak(tweakId) {
  addTweakMsg("agent", t("working"), true);
  const started = Date.now();
  const tick = async () => {
    try {
      const t = await api(`/api/tweaks/${tweakId}`);
      if (t.status === "completed") {
        clearPendingMsg();
        addTweakMsg("agent", t.response || t("done"));
        setSendBusy(false);
        return;
      }
      if (t.status === "failed") {
        clearPendingMsg();
        addTweakMsg("error", t.error || t("request_failed"));
        setSendBusy(false);
        return;
      }
      if (Date.now() - started > 6 * 60 * 1000) {
        clearPendingMsg();
        addTweakMsg("error", t("timeout"));
        setSendBusy(false);
        return;
      }
      setTimeout(tick, 3000);
    } catch (e) {
      clearPendingMsg();
      addTweakMsg("error", String(e.message || e));
      setSendBusy(false);
    }
  };
  setTimeout(tick, 3000);
}

function addTweakMsg(kind, text, pending = false) {
  const div = document.createElement("div");
  div.className = `tweak-msg ${kind}`;
  if (pending) div.dataset.pending = "1";
  const who = { user: t("who_user"), agent: t("who_agent"), error: t("who_error") }[kind] || kind;
  // EpidBot replies are markdown; user input and errors stay plain text.
  const body = kind === "agent" ? renderMarkdownText(text) : esc(text);
  div.innerHTML = `<span class="who">${who}</span>${body}`;
  tweakLog.appendChild(div);
  tweakLog.scrollTop = tweakLog.scrollHeight;
}

function clearPendingMsg() {
  tweakLog.querySelectorAll("[data-pending]").forEach((n) => n.remove());
}

// ───────────────────────────── helpers ─────────────────────────────

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch (_) {}
    const err = new Error(detail);
    err.status = res.status;
    throw err;
  }
  return res.json();
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

initViewer();
route();
