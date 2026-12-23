/* ============================================================================
 * Feather 自建源轻量化 GUI 管理台 (零依赖纯前端)
 * ============================================================================ */

const STORAGE_AUTH_KEY = "feather_repo_gh_auth_v1";
const STORAGE_THEME_KEY = "feather_repo_theme_v1";

const state = {
  source: null,
  config: null,
  originalConfigStr: "",
  catalog: null,
  activeTab: "catalog",
  originFilter: "all",
  searchQuery: "",
  auth: {
    repo: "",
    branch: "main",
    token: "",
    connected: false,
  },
  upstreamPreviewApps: [],
  workflowPollTimer: null,
};

/* ---------- DOM Helpers ---------- */
const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (!n) return "-";
  const units = ["B", "KB", "MB", "GB"];
  let idx = 0;
  let val = n;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx++;
  }
  return `${val.toFixed(idx >= 2 ? 1 : 0)} ${units[idx]}`;
}

function formatDate(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function showToast(msg, duration = 3200) {
  const box = $("toast-container");
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.2s ease";
    setTimeout(() => el.remove(), 220);
  }, duration);
}

function openModal(id) {
  $(id).classList.remove("hidden");
}

function closeModal(id) {
  $(id).classList.add("hidden");
}

function utf8ToBase64(str) {
  const bytes = new TextEncoder().encode(str);
  let bin = "";
  for (let i = 0; i < bytes.length; i++) {
    bin += String.fromCharCode(bytes[i]);
  }
  return btoa(bin);
}

function base64ToUtf8(b64) {
  const bin = atob(b64.replace(/\s/g, ""));
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    bytes[i] = bin.charCodeAt(i);
  }
  return new TextDecoder("utf-8").decode(bytes);
}

/* ---------- Theme ---------- */
function initTheme() {
  const saved = localStorage.getItem(STORAGE_THEME_KEY);
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  const theme = saved || (prefersDark ? "dark" : "light");
  applyTheme(theme);
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  localStorage.setItem(STORAGE_THEME_KEY, theme);
}

/* ---------- Repo Auto-Detection & Source URL ---------- */
function detectRepoFromLocation() {
  const host = window.location.hostname || "";
  const pathParts = (window.location.pathname || "").split("/").filter(Boolean);
  if (host.endsWith(".github.io") && pathParts.length >= 1) {
    const owner = host.replace(/\.github\.io$/, "");
    return `${owner}/${pathParts[0]}`;
  }
  const website = state.config?.source?.website || state.source?.website || "";
  const m = website.match(/https?:\/\/([^.]+)\.github\.io\/([^/]+)/i);
  if (m) return `${m[1]}/${m[2]}`;
  return "";
}

function getEffectiveSourceUrl() {
  const cfgUrl = state.source?.sourceURL || state.config?.source?.sourceURL;
  if (cfgUrl && /^https?:\/\//i.test(cfgUrl)) return cfgUrl;
  return new URL("./source.json", window.location.href).href;
}

/* ---------- GitHub Auth & REST API ---------- */
function loadAuth() {
  try {
    const raw = localStorage.getItem(STORAGE_AUTH_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      state.auth = {
        repo: parsed.repo || "",
        branch: parsed.branch || "main",
        token: parsed.token || "",
        connected: Boolean(parsed.repo && parsed.token),
      };
    }
  } catch {
    // ignore storage errors
  }
  updateAuthUI();
}

function saveAuthToStorage() {
  localStorage.setItem(
    STORAGE_AUTH_KEY,
    JSON.stringify({
      repo: state.auth.repo,
      branch: state.auth.branch,
      token: state.auth.token,
    })
  );
  updateAuthUI();
}

function updateAuthUI() {
  const dot = $("github-status-dot");
  const text = $("github-status-text");
  const syncBtn = $("btn-trigger-sync");
  const navSub = $("nav-repo-label");

  if (state.auth.connected) {
    dot.style.background = "var(--success)";
    text.textContent = state.auth.repo;
    syncBtn.classList.remove("hidden");
    navSub.textContent = `已连接 ${state.auth.repo} (${state.auth.branch})`;
  } else {
    dot.style.background = "var(--text-muted)";
    text.textContent = "连接 GitHub";
    syncBtn.classList.add("hidden");
    const detected = detectRepoFromLocation();
    navSub.textContent = detected ? `${detected} · 未连接 Token` : "静态自动更新源 · GUI 管理台";
  }
}

async function ghFetch(endpoint, options = {}) {
  const url = endpoint.startsWith("http")
    ? endpoint
    : `https://api.github.com/${endpoint.replace(/^\//, "")}`;
  const headers = {
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    ...(options.headers || {}),
  };
  if (state.auth.token && !options.noAuth) {
    headers.Authorization = `Bearer ${state.auth.token}`;
  }
  const resp = await fetch(url, { ...options, headers });
  if (!resp.ok) {
    let detail = `${resp.status} ${resp.statusText}`;
    try {
      const j = await resp.json();
      if (j.message) detail = `${resp.status}: ${j.message}`;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }
  if (resp.status === 204) return null;
  return resp.json();
}

/* ---------- Load Data ---------- */
async function fetchLocalJson(path) {
  const resp = await fetch(`${path}?t=${Date.now()}`);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

async function loadAllData() {
  try {
    const [src, cfg, cat] = await Promise.all([
      fetchLocalJson("./source.json").catch(() => null),
      fetchLocalJson("./config.json").catch(() => null),
      fetchLocalJson("./catalog.json").catch(() => null),
    ]);

    state.source = src || { name: "Feather 自建源", identifier: "com.custom.feather", apps: [] };
    state.config = cfg || {
      source: {
        name: state.source.name || "Feather 自建源",
        identifier: state.source.identifier || "com.custom.feather",
        subtitle: state.source.subtitle || "",
        description: state.source.description || "",
        tintColor: state.source.tintColor || "0A84FF",
        website: state.source.website || "",
        sourceURL: state.source.sourceURL || "",
        iconURL: state.source.iconURL || "",
      },
      githubApps: [],
      upstreamSources: [],
      customApps: [],
    };
    state.catalog = cat || { generatedAt: null, origins: {}, warnings: [] };

    if (!state.auth.repo) {
      state.auth.repo = detectRepoFromLocation();
    }

    // If connected to GitHub, also pull freshest config.json from repo so edits never clash with CDN cache
    if (state.auth.connected) {
      try {
        const fileData = await ghFetch(
          `repos/${state.auth.repo}/contents/config.json?ref=${encodeURIComponent(state.auth.branch)}`
        );
        if (fileData?.content) {
          state.config = JSON.parse(base64ToUtf8(fileData.content));
        }
      } catch (err) {
        console.warn("Live config fetch skipped:", err.message);
      }
    }

    state.originalConfigStr = JSON.stringify(state.config);
    updateAuthUI();
    renderAll();
  } catch (err) {
    showToast(`加载数据失败: ${err.message}`, 5000);
  }
}

/* ---------- Dirty Tracking ---------- */
function isDirty() {
  return JSON.stringify(state.config) !== state.originalConfigStr;
}

function updateDirtyBar() {
  const bar = $("dirty-bar");
  if (isDirty()) {
    bar.classList.remove("hidden");
  } else {
    bar.classList.add("hidden");
  }
}

/* ---------- Render All ---------- */
function renderAll() {
  renderHeader();
  renderCatalog();
  renderManage();
  updateDirtyBar();
}

function renderHeader() {
  const s = state.source || {};
  const title = s.name || "Feather 自建源";
  document.title = `${title} · 管理台`;
  $("nav-source-name").textContent = title;
  $("hero-title").textContent = title;
  $("hero-desc").textContent = s.description || s.subtitle || "自动更新的个人 iOS IPA 应用源";

  const appsCount = (s.apps || []).length;
  $("stat-app-count").textContent = `共 ${appsCount} 款应用`;
  $("stat-updated-at").textContent = `上次同步：${formatDate(state.catalog?.generatedAt)}`;
  $("stat-identifier").textContent = `ID: ${s.identifier || "-"}`;

  const url = getEffectiveSourceUrl();
  $("source-url-display").textContent = url;
  $("btn-add-feather").href = `feather://source/${url}`;
  $("btn-add-altstore").href = `altstore://source?url=${encodeURIComponent(url)}`;

  $("count-catalog").textContent = String(appsCount);
  const cfgTotal =
    (state.config?.githubApps?.length || 0) +
    (state.config?.upstreamSources?.length || 0) +
    (state.config?.customApps?.length || 0);
  $("count-manage").textContent = String(cfgTotal);
}

function getOriginMeta(bundleId) {
  return state.catalog?.origins?.[bundleId] || { origin: "custom" };
}

function originBadgeHtml(origin) {
  if (origin === "github") return `<span class="badge badge-github">GitHub</span>`;
  if (origin === "upstream") return `<span class="badge badge-upstream">第三方源</span>`;
  return `<span class="badge badge-custom">自传 IPA</span>`;
}

function appIconHtml(iconURL, name, tintColor) {
  const bg = tintColor ? `#${tintColor.replace(/^#/, "")}` : "#0071e3";
  const letter = escapeHtml((name || "A").trim().charAt(0).toUpperCase());
  if (iconURL) {
    return `<div class="app-icon" style="background:${bg};">
      <img src="${escapeHtml(iconURL)}" alt="${escapeHtml(name)}" loading="lazy" onerror="this.remove();" />
    </div>`;
  }
  return `<div class="app-icon" style="background:${bg};">${letter}</div>`;
}

function renderCatalog() {
  const warnBox = $("catalog-warnings");
  const warnings = state.catalog?.warnings || [];
  if (warnings.length > 0) {
    warnBox.classList.remove("hidden");
    warnBox.innerHTML = `<strong>最近构建提示：</strong><br>${warnings.map(escapeHtml).join("<br>")}`;
  } else {
    warnBox.classList.add("hidden");
  }

  const apps = state.source?.apps || [];
  const q = state.searchQuery.trim().toLowerCase();
  const filtered = apps.filter((app) => {
    const meta = getOriginMeta(app.bundleIdentifier);
    if (state.originFilter !== "all" && meta.origin !== state.originFilter) return false;
    if (!q) return true;
    const hay = `${app.name} ${app.subtitle || ""} ${app.bundleIdentifier} ${app.developerName || ""}`.toLowerCase();
    return hay.includes(q);
  });

  const grid = $("app-grid");
  const empty = $("catalog-empty");
  if (filtered.length === 0) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  grid.innerHTML = filtered
    .map((app) => {
      const meta = getOriginMeta(app.bundleIdentifier);
      const latest = (app.versions && app.versions[0]) || {
        version: app.version || "-",
        date: app.versionDate,
        size: app.size,
        downloadURL: app.downloadURL,
      };
      const verLabel = latest.marketingVersion
        ? `v${latest.marketingVersion}`
        : latest.buildVersion && latest.buildVersion !== latest.version
          ? `v${latest.version} (${latest.buildVersion})`
          : `v${latest.version}`;
      const verCount = (app.versions || []).length;

      return `
        <article class="app-card">
          <div class="app-card-top">
            ${appIconHtml(app.iconURL, app.name, app.tintColor)}
            <div class="app-card-info">
              <div class="app-card-title-row">
                <h3 class="app-name">${escapeHtml(app.name)}</h3>
                ${originBadgeHtml(meta.origin)}
              </div>
              <p class="app-subtitle">${escapeHtml(app.subtitle || app.localizedDescription || "暂无简介")}</p>
            </div>
          </div>

          <div class="app-bid" title="${escapeHtml(app.bundleIdentifier)}">${escapeHtml(app.bundleIdentifier)}</div>

          <div class="app-meta-row">
            <span>版本：<strong>${escapeHtml(verLabel)}</strong></span>
            <span>大小：${formatBytes(latest.size)}</span>
            ${latest.minOSVersion ? `<span>iOS ${escapeHtml(latest.minOSVersion)}+</span>` : ""}
          </div>

          <div class="app-card-footer">
            <span style="font-size:12px;color:var(--text-muted);">${formatDate(latest.date)}</span>
            <div style="display:flex;gap:6px;">
              <button class="btn btn-sm" type="button" data-view-app="${escapeHtml(app.bundleIdentifier)}">
                详情${verCount > 1 ? ` (${verCount})` : ""}
              </button>
              ${
                latest.downloadURL
                  ? `<a class="btn btn-sm btn-soft" href="feather://install/${escapeHtml(latest.downloadURL)}" title="直接在 Feather 中下载并安装此 IPA">Feather 安装</a>`
                  : ""
              }
            </div>
          </div>
        </article>
      `;
    })
    .join("");
}

function showAppDetailModal(bundleId) {
  const app = (state.source?.apps || []).find((a) => a.bundleIdentifier === bundleId);
  if (!app) return;
  const meta = getOriginMeta(bundleId);

  $("detail-title").textContent = app.name;
  const versions = app.versions || [];

  $("detail-body").innerHTML = `
    <div style="display:flex;gap:14px;align-items:center;margin-bottom:14px;">
      ${appIconHtml(app.iconURL, app.name, app.tintColor)}
      <div style="min-width:0;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <strong style="font-size:17px;">${escapeHtml(app.name)}</strong>
          ${originBadgeHtml(meta.origin)}
        </div>
        <div style="font-size:12.5px;color:var(--text-muted);margin-top:2px;">
          开发者：${escapeHtml(app.developerName || "-")} · <code>${escapeHtml(app.bundleIdentifier)}</code>
        </div>
        ${
          meta.repoUrl
            ? `<div style="font-size:12.5px;margin-top:3px;"><a href="${escapeHtml(meta.repoUrl)}" target="_blank" rel="noopener">查看 GitHub 仓库 ↗</a></div>`
            : ""
        }
      </div>
    </div>
    <p style="margin:0 0 16px;color:var(--text-secondary);font-size:13.5px;white-space:pre-wrap;">${escapeHtml(
      app.localizedDescription || app.subtitle || ""
    )}</p>
    <h3 style="margin:0 0 10px;font-size:14px;">历史版本 (${versions.length})</h3>
    <div class="version-list">
      ${versions
        .map(
          (v, idx) => `
        <div class="version-card">
          <div class="version-card-head">
            <div>
              <strong>v${escapeHtml(v.marketingVersion || v.version)}</strong>
              ${v.buildVersion ? `<span class="badge badge-neutral">Build ${escapeHtml(v.buildVersion)}</span>` : ""}
              ${idx === 0 ? `<span class="badge badge-github">最新</span>` : ""}
              ${v.minOSVersion ? `<span class="badge badge-neutral">iOS ${escapeHtml(v.minOSVersion)}+</span>` : ""}
            </div>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span style="font-size:12px;color:var(--text-muted);">${formatBytes(v.size)} · ${formatDate(v.date)}</span>
              <a class="btn btn-sm btn-soft" href="feather://install/${escapeHtml(v.downloadURL)}">Feather 安装</a>
              <a class="btn btn-sm" href="${escapeHtml(v.downloadURL)}" target="_blank" rel="noopener">下载 IPA</a>
            </div>
          </div>
          ${v.localizedDescription ? `<div class="version-notes">${escapeHtml(v.localizedDescription)}</div>` : ""}
        </div>
      `
        )
        .join("")}
    </div>
  `;
  openModal("modal-app-detail");
}

/* ---------- Manage View Rendering ---------- */
function renderManage() {
  const cfg = state.config || {};
  const ghApps = cfg.githubApps || [];
  const upSources = cfg.upstreamSources || [];
  const cuApps = cfg.customApps || [];

  $("cnt-github").textContent = String(ghApps.length);
  $("cnt-upstream").textContent = String(upSources.length);
  $("cnt-custom").textContent = String(cuApps.length);

  const builtIconByBid = new Map(
    (state.source?.apps || []).map((a) => [a.bundleIdentifier, a.iconURL || ""])
  );
  const builtIconByName = new Map(
    (state.source?.apps || []).map((a) => [a.name, a.iconURL || ""])
  );
  const resolveDisplayIcon = (item) =>
    item.iconURL ||
    (item.bundleIdentifier && builtIconByBid.get(item.bundleIdentifier)) ||
    (item.name && builtIconByName.get(item.name)) ||
    "";

  // 1. GitHub apps list
  $("list-github").innerHTML = ghApps.length
    ? ghApps
        .map((item, i) => {
          const icon = resolveDisplayIcon(item);
          return `
      <div class="config-row">
        <div class="config-row-main">
          <div class="config-row-icon">
            ${
              icon
                ? `<img src="${escapeHtml(icon)}" alt="" onerror="this.remove();" />`
                : escapeHtml((item.name || item.repo || "G").charAt(0).toUpperCase())
            }
          </div>
          <div class="config-row-info">
            <div class="config-row-title">
              <span>${escapeHtml(item.name || item.repo)}</span>
              ${item.enabled === false ? `<span class="badge badge-neutral">已暂停</span>` : ""}
            </div>
            <div class="config-row-sub">${escapeHtml(item.repo)} · regex: ${escapeHtml(item.assetRegex || "\\.ipa$")}</div>
          </div>
        </div>
        <div class="config-row-actions">
          <label class="switch" title="启用/暂停同步">
            <input type="checkbox" ${item.enabled !== false ? "checked" : ""} data-toggle-gh="${i}" />
            <span class="slider"></span>
          </label>
          <button class="btn btn-sm" type="button" data-edit-gh="${i}">编辑</button>
          <button class="btn btn-sm btn-danger" type="button" data-del-gh="${i}">删除</button>
        </div>
      </div>
    `;
        })
        .join("")
    : `<div class="empty-state">尚未添加 GitHub Releases 应用，点击右上角「+ 添加」。</div>`;

  // 2. Upstream sources list
  $("list-upstream").innerHTML = upSources.length
    ? upSources
        .map((src, i) => {
          const inc = src.includeBundleIds || [];
          const summary = inc.length
            ? `精选 ${inc.length} 款：${inc.slice(0, 3).join(", ")}${inc.length > 3 ? " ..." : ""}`
            : "收录该源全部应用";
          return `
      <div class="config-row">
        <div class="config-row-main">
          <div class="config-row-icon">源</div>
          <div class="config-row-info">
            <div class="config-row-title">
              <span>${escapeHtml(src.name || src.url)}</span>
              <span class="badge badge-upstream">${escapeHtml(summary)}</span>
              ${src.enabled === false ? `<span class="badge badge-neutral">已暂停</span>` : ""}
            </div>
            <div class="config-row-sub">${escapeHtml(src.url)}</div>
          </div>
        </div>
        <div class="config-row-actions">
          <label class="switch" title="启用/暂停同步">
            <input type="checkbox" ${src.enabled !== false ? "checked" : ""} data-toggle-up="${i}" />
            <span class="slider"></span>
          </label>
          <button class="btn btn-sm" type="button" data-edit-up="${i}">编辑</button>
          <button class="btn btn-sm btn-danger" type="button" data-del-up="${i}">删除</button>
        </div>
      </div>
    `;
        })
        .join("")
    : `<div class="empty-state">尚未添加第三方源筛选。你可以粘贴任意 AltStore / Feather 源链接并可视化勾选想要的 App。</div>`;

  // 3. Custom IPAs list
  $("list-custom").innerHTML = cuApps.length
    ? cuApps
        .map((item, i) => {
          const v0 = (item.versions && item.versions[0]) || item;
          const icon = resolveDisplayIcon(item);
          return `
      <div class="config-row">
        <div class="config-row-main">
          <div class="config-row-icon">
            ${
              icon
                ? `<img src="${escapeHtml(icon)}" alt="" onerror="this.remove();" />`
                : escapeHtml((item.name || "C").charAt(0).toUpperCase())
            }
          </div>
          <div class="config-row-info">
            <div class="config-row-title">
              <span>${escapeHtml(item.name || "Custom IPA")}</span>
              <span class="badge badge-custom">v${escapeHtml(v0.version || "1.0.0")}</span>
              ${item.enabled === false ? `<span class="badge badge-neutral">已暂停</span>` : ""}
            </div>
            <div class="config-row-sub">${escapeHtml(item.bundleIdentifier || "-")} · ${escapeHtml(v0.downloadURL || "")}</div>
          </div>
        </div>
        <div class="config-row-actions">
          <label class="switch" title="启用/暂停">
            <input type="checkbox" ${item.enabled !== false ? "checked" : ""} data-toggle-cu="${i}" />
            <span class="slider"></span>
          </label>
          <button class="btn btn-sm" type="button" data-edit-cu="${i}">编辑</button>
          <button class="btn btn-sm btn-danger" type="button" data-del-cu="${i}">删除</button>
        </div>
      </div>
    `;
        })
        .join("")
    : `<div class="empty-state">尚未添加自定义 / 自传 IPA。支持拖入本地 .ipa 自动解析元数据，并配合 GitHub Releases 免费托管。</div>`;

  // 4. Source settings inputs
  const s = cfg.source || {};
  $("src-name").value = s.name || "";
  $("src-identifier").value = s.identifier || "";
  $("src-subtitle").value = s.subtitle || "";
  $("src-tint").value = s.tintColor || "";
  $("src-desc").value = s.description || "";
  $("src-source-url").value = s.sourceURL || "";
  $("src-website").value = s.website || "";
  $("src-icon-url").value = s.iconURL || "";
}

/* ---------- Modal 1: GitHub Releases App ---------- */
function openGitHubModal(editIndex = -1) {
  $("gh-edit-index").value = String(editIndex);
  $("gh-probe-result").classList.add("hidden");
  $("gh-probe-result").innerHTML = "";

  if (editIndex >= 0) {
    const item = state.config.githubApps[editIndex];
    $("modal-github-title").textContent = `编辑 ${item.name || item.repo}`;
    $("gh-repo").value = item.repo || "";
    $("gh-name").value = item.name || "";
    $("gh-bundle-id").value = item.bundleIdentifier || "";
    $("gh-regex").value = item.assetRegex || "\\.ipa$";
    $("gh-dev").value = item.developerName || "";
    $("gh-tint").value = item.tintColor || "";
    $("gh-icon").value = item.iconURL || "";
    $("gh-subtitle").value = item.subtitle || "";
    $("gh-desc").value = item.localizedDescription || "";
    $("gh-max-versions").value = String(item.maxVersions || 5);
    $("gh-version-source").value = item.versionSource || "auto";
    $("gh-prerelease").checked = Boolean(item.includePrereleases);
    $("gh-inspect").checked = item.inspectIpa !== false;
  } else {
    $("modal-github-title").textContent = "添加 GitHub Releases 应用";
    $("gh-repo").value = "";
    $("gh-name").value = "";
    $("gh-bundle-id").value = "";
    $("gh-regex").value = "\\.ipa$";
    $("gh-dev").value = "";
    $("gh-tint").value = "0A84FF";
    $("gh-icon").value = "";
    $("gh-subtitle").value = "";
    $("gh-desc").value = "";
    $("gh-max-versions").value = "5";
    $("gh-version-source").value = "auto";
    $("gh-prerelease").checked = false;
    $("gh-inspect").checked = true;
  }
  openModal("modal-github");
}

function normalizeRepoInput(raw) {
  const s = (raw || "").trim();
  const m = s.match(/github\.com\/([^/\s]+\/[^/\s#?]+)/i);
  if (m) return m[1].replace(/\.git$/i, "");
  return s.replace(/^\/+|\/+$/g, "");
}

function buildSmartRegexForIpa(filename) {
  // Replace version-like numbers (e.g. 1.3.1, 21.51.1) with .* while keeping variant tokens
  const escaped = filename.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return escaped.replace(/v?\d+(?:\\\.\d+)+/gi, ".*") + "$";
}

async function probeGitHubRepo() {
  const repo = normalizeRepoInput($("gh-repo").value);
  if (!repo || !repo.includes("/")) {
    showToast("请输入有效的 GitHub 仓库，例如 owner/repo");
    return;
  }
  $("gh-repo").value = repo;

  const btn = $("btn-probe-github");
  const box = $("gh-probe-result");
  btn.disabled = true;
  btn.textContent = "探测中...";
  box.classList.remove("hidden");
  box.innerHTML = `<div class="notice notice-info">正在从 GitHub API 读取 ${escapeHtml(repo)} 的信息与 Releases...</div>`;

  try {
    const [info, releases] = await Promise.all([
      ghFetch(`repos/${repo}`),
      ghFetch(`repos/${repo}/releases?per_page=10`),
    ]);

    if (!$("gh-name").value) $("gh-name").value = info.name || "";
    if (!$("gh-dev").value) $("gh-dev").value = info.owner?.login || "";
    if (!$("gh-subtitle").value && info.description) $("gh-subtitle").value = info.description.slice(0, 80);
    if (!$("gh-desc").value && info.description) $("gh-desc").value = info.description;

    const ipaAssets = [];
    for (const rel of releases || []) {
      const matched = (rel.assets || []).filter((a) => /\.ipa$/i.test(a.name));
      if (matched.length > 0) {
        ipaAssets.push({ tag: rel.tag_name, prerelease: rel.prerelease, assets: matched });
        break;
      }
    }

    if (ipaAssets.length === 0) {
      box.innerHTML = `<div class="notice notice-warn">已读取仓库信息，但最近 10 个 Release 中未发现 <code>.ipa</code> 文件。若为测试版，请勾选「包含 Pre-release」。</div>`;
    } else {
      const latest = ipaAssets[0];
      if (latest.prerelease) $("gh-prerelease").checked = true;
      box.innerHTML = `
        <div class="notice notice-success">
          检测到最新含 IPA 的版本 <strong>${escapeHtml(latest.tag)}</strong>，点击下方文件名自动填入匹配正则：
          <div class="pill-list">
            ${latest.assets
              .map(
                (a) =>
                  `<button type="button" class="asset-pill" data-pick-ipa-regex="${escapeHtml(a.name)}">${escapeHtml(a.name)} (${formatBytes(a.size)})</button>`
              )
              .join("")}
          </div>
        </div>
      `;
    }
  } catch (err) {
    box.innerHTML = `<div class="notice notice-error">探测失败：${escapeHtml(err.message)}（如触发 GitHub 匿名限流，连接 Token 后即可恢复）</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "自动探测";
  }
}

function saveGitHubItem() {
  const repo = normalizeRepoInput($("gh-repo").value);
  if (!repo || !repo.includes("/")) {
    showToast("请填写正确的 GitHub 仓库名 (owner/repo)");
    return;
  }

  const entry = {
    enabled: true,
    repo,
    name: $("gh-name").value.trim() || repo.split("/")[1],
    bundleIdentifier: $("gh-bundle-id").value.trim() || "",
    developerName: $("gh-dev").value.trim() || repo.split("/")[0],
    subtitle: $("gh-subtitle").value.trim(),
    localizedDescription: $("gh-desc").value.trim(),
    iconURL: $("gh-icon").value.trim(),
    tintColor: $("gh-tint").value.trim().replace(/^#/, ""),
    assetRegex: $("gh-regex").value.trim() || "\\.ipa$",
    includePrereleases: $("gh-prerelease").checked,
    inspectIpa: $("gh-inspect").checked,
    versionSource: $("gh-version-source").value || "auto",
    maxVersions: Math.max(1, parseInt($("gh-max-versions").value, 10) || 5),
  };
  if (!entry.bundleIdentifier) delete entry.bundleIdentifier;
  if (!entry.tintColor) delete entry.tintColor;

  const idx = parseInt($("gh-edit-index").value, 10);
  if (!Array.isArray(state.config.githubApps)) state.config.githubApps = [];
  if (idx >= 0) {
    entry.enabled = state.config.githubApps[idx].enabled !== false;
    state.config.githubApps[idx] = entry;
  } else {
    state.config.githubApps.push(entry);
  }

  closeModal("modal-github");
  renderAll();
  showToast("已更新 GitHub 追踪列表，别忘了保存并构建");
}

/* ---------- Modal 2: Upstream Source Picker ---------- */
function openUpstreamModal(editIndex = -1) {
  $("up-edit-index").value = String(editIndex);
  $("up-cors-fallback").classList.add("hidden");
  $("up-picker-box").classList.add("hidden");
  $("up-raw-json").value = "";
  $("up-picker-search").value = "";
  state.upstreamPreviewApps = [];

  if (editIndex >= 0) {
    const src = state.config.upstreamSources[editIndex];
    $("modal-upstream-title").textContent = `编辑第三方源：${src.name || ""}`;
    $("up-url").value = src.url || "";
    $("up-name").value = src.name || "";
    $("up-max-versions").value = String(src.maxVersions || 5);
    $("up-include-ids").value = (src.includeBundleIds || []).join("\n");
    $("up-exclude-ids").value = (src.excludeBundleIds || []).join("\n");
  } else {
    $("modal-upstream-title").textContent = "从第三方源筛选应用";
    $("up-url").value = "";
    $("up-name").value = "";
    $("up-max-versions").value = "5";
    $("up-include-ids").value = "";
    $("up-exclude-ids").value = "";
  }
  openModal("modal-upstream");
}

function getSelectedIncludeSet() {
  return new Set(
    $("up-include-ids")
      .value.split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean)
  );
}

function setSelectedIncludeSet(set) {
  $("up-include-ids").value = Array.from(set).join("\n");
  $("up-selected-count").textContent = String(set.size);
}

function renderUpstreamPickerList() {
  const q = $("up-picker-search").value.trim().toLowerCase();
  const selected = getSelectedIncludeSet();
  $("up-selected-count").textContent = String(selected.size);

  const items = state.upstreamPreviewApps.filter((a) => {
    if (!q) return true;
    return `${a.name || ""} ${a.bundleIdentifier || ""} ${a.subtitle || ""}`.toLowerCase().includes(q);
  });

  $("up-picker-list").innerHTML = items.length
    ? items
        .map((a) => {
          const bid = a.bundleIdentifier || "";
          const checked = selected.has(bid) ? "checked" : "";
          const ver = a.versions?.[0]?.version || a.version || "";
          return `
        <label class="upstream-item">
          <input type="checkbox" data-pick-up-bid="${escapeHtml(bid)}" ${checked} />
          ${a.iconURL ? `<img src="${escapeHtml(a.iconURL)}" alt="" loading="lazy" onerror="this.style.display='none';" />` : ""}
          <div style="min-width:0;flex:1;">
            <div style="font-weight:600;font-size:13px;">${escapeHtml(a.name || bid)} ${
              ver ? `<span style="color:var(--text-muted);font-weight:400;">v${escapeHtml(ver)}</span>` : ""
            }</div>
            <div style="font-size:11.5px;color:var(--text-muted);font-family:var(--font-mono);overflow:hidden;text-overflow:ellipsis;">${escapeHtml(bid)}</div>
          </div>
        </label>
      `;
        })
        .join("")
    : `<div class="empty-state" style="padding:16px;">未找到匹配应用</div>`;
}

function loadUpstreamJsonData(data) {
  if (!data || !Array.isArray(data.apps)) {
    throw new Error("JSON 中未包含 apps 数组，不是标准的 AltStore/Feather 源");
  }
  if (!$("up-name").value && data.name) {
    $("up-name").value = data.name;
  }
  state.upstreamPreviewApps = data.apps;
  $("up-cors-fallback").classList.add("hidden");
  $("up-picker-box").classList.remove("hidden");
  renderUpstreamPickerList();
  showToast(`已拉取 ${data.apps.length} 款应用，可直接勾选`);
}

async function fetchUpstreamSourcePreview() {
  const url = $("up-url").value.trim();
  if (!url) {
    showToast("请先输入第三方源 JSON 链接");
    return;
  }
  const btn = $("btn-fetch-upstream");
  btn.disabled = true;
  btn.textContent = "拉取中...";
  try {
    const resp = await fetch(url);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    loadUpstreamJsonData(data);
  } catch {
    $("up-cors-fallback").classList.remove("hidden");
    showToast("无法跨域直连该源，可粘贴 JSON 内容或手动填写 Bundle ID", 4200);
  } finally {
    btn.disabled = false;
    btn.textContent = "拉取应用列表";
  }
}

function saveUpstreamItem() {
  const url = $("up-url").value.trim();
  if (!url) {
    showToast("请填写第三方源 URL");
    return;
  }
  const includeBundleIds = Array.from(getSelectedIncludeSet());
  const excludeBundleIds = $("up-exclude-ids")
    .value.split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);

  const entry = {
    enabled: true,
    name: $("up-name").value.trim() || new URL(url).hostname,
    url,
    includeBundleIds,
    excludeBundleIds,
    maxVersions: Math.max(1, parseInt($("up-max-versions").value, 10) || 5),
  };

  const idx = parseInt($("up-edit-index").value, 10);
  if (!Array.isArray(state.config.upstreamSources)) state.config.upstreamSources = [];
  if (idx >= 0) {
    entry.enabled = state.config.upstreamSources[idx].enabled !== false;
    state.config.upstreamSources[idx] = entry;
  } else {
    state.config.upstreamSources.push(entry);
  }
  closeModal("modal-upstream");
  renderAll();
  showToast("已更新第三方源配置");
}

/* ---------- Modal 3: Custom / Self-Uploaded IPA + In-Browser Info.plist Parser ---------- */
function openCustomModal(editIndex = -1) {
  $("cu-edit-index").value = String(editIndex);
  $("ipa-parse-status").classList.add("hidden");
  $("repo-release-assets").classList.add("hidden");
  $("repo-release-assets").innerHTML = "";
  $("ipa-file-input").value = "";

  if (editIndex >= 0) {
    const item = state.config.customApps[editIndex];
    const v0 = (item.versions && item.versions[0]) || item;
    $("modal-custom-title").textContent = `编辑自定义 IPA：${item.name || ""}`;
    $("cu-download-url").value = v0.downloadURL || "";
    $("cu-name").value = item.name || "";
    $("cu-bundle-id").value = item.bundleIdentifier || "";
    $("cu-version").value = v0.version || "";
    $("cu-build-version").value = v0.buildVersion || "";
    $("cu-size").value = v0.size ? String(v0.size) : "";
    $("cu-min-os").value = v0.minOSVersion || "";
    $("cu-dev").value = item.developerName || "";
    $("cu-tint").value = item.tintColor || "";
    $("cu-icon").value = item.iconURL || "";
    $("cu-desc").value = v0.localizedDescription || item.localizedDescription || "";
  } else {
    $("modal-custom-title").textContent = "添加 / 上传自定义 IPA";
    $("cu-download-url").value = "";
    $("cu-name").value = "";
    $("cu-bundle-id").value = "";
    $("cu-version").value = "";
    $("cu-build-version").value = "";
    $("cu-size").value = "";
    $("cu-min-os").value = "";
    $("cu-dev").value = "Custom";
    $("cu-tint").value = "0A84FF";
    $("cu-icon").value = "";
    $("cu-desc").value = "";
  }
  openModal("modal-custom");
}

/* Pure-JS Binary Plist (bplist00) + XML Plist parser */
function parseBinaryPlist(buf) {
  const bytes = new Uint8Array(buf);
  const view = new DataView(buf);
  const td = new TextDecoder("utf-8");
  const magic = td.decode(bytes.subarray(0, 8));
  if (!magic.startsWith("bplist")) throw new Error("Not a bplist");

  const trailerOffset = bytes.length - 32;
  const offsetIntSize = bytes[trailerOffset + 6];
  const objectRefSize = bytes[trailerOffset + 7];
  const numObjects = Number(view.getBigUint64(trailerOffset + 8, false));
  const topObject = Number(view.getBigUint64(trailerOffset + 16, false));
  const offsetTableStart = Number(view.getBigUint64(trailerOffset + 24, false));

  function readUInt(pos, len) {
    let val = 0;
    for (let i = 0; i < len; i++) {
      val = val * 256 + bytes[pos + i];
    }
    return val;
  }

  const offsets = new Array(numObjects);
  for (let i = 0; i < numObjects; i++) {
    offsets[i] = readUInt(offsetTableStart + i * offsetIntSize, offsetIntSize);
  }

  function readLength(pos, lowNibble) {
    if (lowNibble !== 0x0f) return [lowNibble, pos];
    const marker = bytes[pos];
    const sizeLen = 1 << (marker & 0x0f);
    return [readUInt(pos + 1, sizeLen), pos + 1 + sizeLen];
  }

  function parseObject(idx, depth = 0) {
    if (depth > 16 || idx >= numObjects) return null;
    const pos = offsets[idx];
    const marker = bytes[pos];
    const type = marker >> 4;
    const info = marker & 0x0f;

    if (type === 0x0) {
      if (info === 0x08) return false;
      if (info === 0x09) return true;
      return null;
    }
    if (type === 0x1) {
      const len = 1 << info;
      return readUInt(pos + 1, len);
    }
    if (type === 0x2) {
      const len = 1 << info;
      if (len === 4) return view.getFloat32(pos + 1, false);
      if (len === 8) return view.getFloat64(pos + 1, false);
      return 0;
    }
    if (type === 0x5) {
      const [len, start] = readLength(pos + 1, info);
      return td.decode(bytes.subarray(start, start + len));
    }
    if (type === 0x6) {
      const [len, start] = readLength(pos + 1, info);
      const u16 = new Uint16Array(len);
      for (let i = 0; i < len; i++) {
        u16[i] = view.getUint16(start + i * 2, false);
      }
      return String.fromCharCode(...u16);
    }
    if (type === 0xa) {
      const [len, start] = readLength(pos + 1, info);
      const arr = [];
      for (let i = 0; i < len; i++) {
        arr.push(parseObject(readUInt(start + i * objectRefSize, objectRefSize), depth + 1));
      }
      return arr;
    }
    if (type === 0xd) {
      const [len, start] = readLength(pos + 1, info);
      const obj = {};
      for (let i = 0; i < len; i++) {
        const kRef = readUInt(start + i * objectRefSize, objectRefSize);
        const vRef = readUInt(start + (len + i) * objectRefSize, objectRefSize);
        const k = parseObject(kRef, depth + 1);
        const v = parseObject(vRef, depth + 1);
        if (typeof k === "string") obj[k] = v;
      }
      return obj;
    }
    return null;
  }

  return parseObject(topObject);
}

function parseXmlPlist(text) {
  const doc = new DOMParser().parseFromString(text, "application/xml");
  const dict = doc.querySelector("plist > dict");
  if (!dict) throw new Error("Invalid XML plist");
  const obj = {};
  const children = Array.from(dict.children);
  for (let i = 0; i < children.length - 1; i++) {
    if (children[i].tagName === "key") {
      const k = children[i].textContent;
      const vNode = children[i + 1];
      if (vNode.tagName === "string" || vNode.tagName === "integer" || vNode.tagName === "real") {
        obj[k] = vNode.textContent;
      } else if (vNode.tagName === "true") {
        obj[k] = true;
      } else if (vNode.tagName === "false") {
        obj[k] = false;
      }
      i++;
    }
  }
  return obj;
}

async function inflateRaw(compressedBytes) {
  if (typeof DecompressionStream === "undefined") {
    throw new Error("当前浏览器不支持 DecompressionStream，请手动填写版本号");
  }
  const ds = new DecompressionStream("deflate-raw");
  const writer = ds.writable.getWriter();
  writer.write(compressedBytes);
  writer.close();
  const out = await new Response(ds.readable).arrayBuffer();
  return out;
}

async function parseLocalIpaFile(file) {
  const tailLen = Math.min(file.size, 65557);
  const tailBuf = await file.slice(file.size - tailLen, file.size).arrayBuffer();
  const tail = new Uint8Array(tailBuf);
  const tailView = new DataView(tailBuf);

  let eocdPos = -1;
  for (let i = tail.length - 22; i >= 0; i--) {
    if (tail[i] === 0x50 && tail[i + 1] === 0x4b && tail[i + 2] === 0x05 && tail[i + 3] === 0x06) {
      eocdPos = i;
      break;
    }
  }
  if (eocdPos < 0) throw new Error("不是有效的 ZIP / IPA 文件");

  let cdSize = tailView.getUint32(eocdPos + 12, true);
  let cdOffset = tailView.getUint32(eocdPos + 16, true);

  // ZIP64 fallback
  if (cdOffset === 0xffffffff || cdSize === 0xffffffff) {
    const locPos = eocdPos - 20;
    if (locPos >= 0 && tail[locPos] === 0x50 && tail[locPos + 1] === 0x4b && tail[locPos + 2] === 0x06 && tail[locPos + 3] === 0x07) {
      const z64Off = Number(tailView.getBigUint64(locPos + 8, true));
      const z64Buf = await file.slice(z64Off, z64Off + 56).arrayBuffer();
      const z64View = new DataView(z64Buf);
      cdSize = Number(z64View.getBigUint64(40, true));
      cdOffset = Number(z64View.getBigUint64(48, true));
    }
  }

  const cdBuf = await file.slice(cdOffset, cdOffset + cdSize).arrayBuffer();
  const cd = new Uint8Array(cdBuf);
  const cdView = new DataView(cdBuf);
  const td = new TextDecoder("utf-8");

  let offset = 0;
  let found = null;
  const plistRegex = /^Payload\/[^/]+\.app\/Info\.plist$/;

  while (offset + 46 <= cd.length) {
    if (cd[offset] !== 0x50 || cd[offset + 1] !== 0x4b || cd[offset + 2] !== 0x01 || cd[offset + 3] !== 0x02) break;
    const compMethod = cdView.getUint16(offset + 10, true);
    const compSize = cdView.getUint32(offset + 20, true);
    const nameLen = cdView.getUint16(offset + 28, true);
    const extraLen = cdView.getUint16(offset + 30, true);
    const commentLen = cdView.getUint16(offset + 32, true);
    const localOffset = cdView.getUint32(offset + 42, true);
    const name = td.decode(cd.subarray(offset + 46, offset + 46 + nameLen));
    if (plistRegex.test(name)) {
      found = { compMethod, compSize, localOffset };
      break;
    }
    offset += 46 + nameLen + extraLen + commentLen;
  }

  if (!found) throw new Error("IPA 内未找到 Payload/*.app/Info.plist");

  const localHdrBuf = await file.slice(found.localOffset, found.localOffset + 30).arrayBuffer();
  const lhView = new DataView(localHdrBuf);
  const fnameLen = lhView.getUint16(26, true);
  const extraLen = lhView.getUint16(28, true);
  const dataStart = found.localOffset + 30 + fnameLen + extraLen;
  const payloadBuf = await file.slice(dataStart, dataStart + found.compSize).arrayBuffer();

  let plistBuf;
  if (found.compMethod === 0) {
    plistBuf = payloadBuf;
  } else if (found.compMethod === 8) {
    plistBuf = await inflateRaw(new Uint8Array(payloadBuf));
  } else {
    throw new Error(`不支持的压缩方式: ${found.compMethod}`);
  }

  const headStr = td.decode(new Uint8Array(plistBuf, 0, Math.min(8, plistBuf.byteLength)));
  const plist = headStr.startsWith("bplist") ? parseBinaryPlist(plistBuf) : parseXmlPlist(td.decode(plistBuf));

  return {
    name: plist.CFBundleDisplayName || plist.CFBundleName || plist.CFBundleExecutable || file.name.replace(/\.ipa$/i, ""),
    bundleIdentifier: plist.CFBundleIdentifier || "",
    version: plist.CFBundleShortVersionString || "1.0.0",
    buildVersion: plist.CFBundleVersion ? String(plist.CFBundleVersion) : "",
    minOSVersion: plist.MinimumOSVersion ? String(plist.MinimumOSVersion) : "",
    size: file.size,
  };
}

async function handleLocalIpaSelected(file) {
  if (!file) return;
  const status = $("ipa-parse-status");
  status.classList.remove("hidden", "notice-error", "notice-success");
  status.classList.add("notice-info");
  status.textContent = `正在本地解析 ${file.name} (${formatBytes(file.size)}) ...`;

  try {
    const meta = await parseLocalIpaFile(file);
    $("cu-name").value = meta.name || "";
    $("cu-bundle-id").value = meta.bundleIdentifier || "";
    $("cu-version").value = meta.version || "";
    $("cu-build-version").value = meta.buildVersion || "";
    $("cu-size").value = String(meta.size || "");
    $("cu-min-os").value = meta.minOSVersion || "";

    status.classList.remove("notice-info");
    status.classList.add("notice-success");
    status.innerHTML = `解析成功：<strong>${escapeHtml(meta.name)}</strong> · <code>${escapeHtml(meta.bundleIdentifier)}</code> · v${escapeHtml(meta.version)} (${formatBytes(meta.size)})。<br>接下来请将该 IPA 上传到本仓库 Releases（点击下方按钮）或任意直链网盘，然后填入下载链接即可。`;
  } catch (err) {
    $("cu-size").value = String(file.size || "");
    status.classList.remove("notice-info");
    status.classList.add("notice-error");
    status.textContent = `本地解析未完全成功（${err.message}），已填入文件大小，请补充其余字段。`;
  }
}

async function pickFromOwnRepoReleases() {
  const repo = state.auth.repo || detectRepoFromLocation();
  if (!repo) {
    showToast("请先连接 GitHub 仓库或设置仓库名");
    return;
  }
  const box = $("repo-release-assets");
  box.classList.remove("hidden");
  box.innerHTML = `<div class="notice notice-info">正在读取 ${escapeHtml(repo)} 的 Releases 列表...</div>`;

  try {
    const releases = await ghFetch(`repos/${repo}/releases?per_page=15`);
    const assets = [];
    for (const rel of releases || []) {
      for (const a of rel.assets || []) {
        if (/\.ipa$/i.test(a.name)) {
          assets.push({
            tag: rel.tag_name,
            name: a.name,
            size: a.size,
            url: a.browser_download_url,
          });
        }
      }
    }
    if (!assets.length) {
      box.innerHTML = `<div class="notice notice-warn">仓库 <code>${escapeHtml(repo)}</code> 中暂无已上传的 <code>.ipa</code> Release 附件。点击「打开发布页上传 IPA」上传后再点此刷新。</div>`;
      return;
    }
    box.innerHTML = `
      <div class="notice notice-success">
        点击下方任意已上传 IPA 自动填入直链与文件大小：
        <div class="pill-list">
          ${assets
            .map(
              (a) =>
                `<button type="button" class="asset-pill" data-pick-custom-url="${escapeHtml(a.url)}" data-pick-custom-size="${a.size}" data-pick-custom-name="${escapeHtml(a.name)}">[${escapeHtml(a.tag)}] ${escapeHtml(a.name)} (${formatBytes(a.size)})</button>`
            )
            .join("")}
        </div>
      </div>
    `;
  } catch (err) {
    box.innerHTML = `<div class="notice notice-error">读取 Releases 失败：${escapeHtml(err.message)}</div>`;
  }
}

function saveCustomItem() {
  const downloadURL = $("cu-download-url").value.trim();
  const name = $("cu-name").value.trim();
  const bundleIdentifier = $("cu-bundle-id").value.trim();
  const version = $("cu-version").value.trim() || "1.0.0";

  if (!downloadURL || !name || !bundleIdentifier) {
    showToast("请至少填写 IPA 直链 URL、应用名称和 Bundle ID");
    return;
  }

  const versionEntry = {
    version,
    date: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
    localizedDescription: $("cu-desc").value.trim() || "自定义上传版本",
    downloadURL,
    size: parseInt($("cu-size").value, 10) || 0,
  };
  const bv = $("cu-build-version").value.trim();
  if (bv) versionEntry.buildVersion = bv;
  const minOs = $("cu-min-os").value.trim();
  if (minOs) versionEntry.minOSVersion = minOs;

  const entry = {
    enabled: true,
    name,
    bundleIdentifier,
    developerName: $("cu-dev").value.trim() || "Custom",
    subtitle: $("cu-desc").value.trim().slice(0, 60) || "自传 IPA",
    localizedDescription: $("cu-desc").value.trim() || "用户自定义上传的 IPA 应用。",
    iconURL: $("cu-icon").value.trim(),
    tintColor: $("cu-tint").value.trim().replace(/^#/, ""),
    inspectIpa: true,
    versions: [versionEntry],
  };
  if (!entry.tintColor) delete entry.tintColor;

  const idx = parseInt($("cu-edit-index").value, 10);
  if (!Array.isArray(state.config.customApps)) state.config.customApps = [];
  if (idx >= 0) {
    const prev = state.config.customApps[idx];
    entry.enabled = prev.enabled !== false;
    // Preserve older versions if the user updated the downloadURL to a newer version
    const prevVersions = (prev.versions || []).filter((v) => v.downloadURL !== downloadURL);
    entry.versions = [versionEntry, ...prevVersions].slice(0, 8);
    state.config.customApps[idx] = entry;
  } else {
    state.config.customApps.push(entry);
  }

  closeModal("modal-custom");
  renderAll();
  showToast("已加入自定义 IPA 配置");
}

/* ---------- Commit config.json to GitHub & Poll Actions ---------- */
async function saveConfigToGitHub() {
  if (!state.auth.connected) {
    openAuthModal();
    showToast("请先连接 GitHub Token 后即可一键保存并自动构建");
    return;
  }

  const btn = $("btn-save-github");
  btn.disabled = true;
  btn.textContent = "正在提交到 GitHub...";

  try {
    const repo = state.auth.repo;
    const branch = state.auth.branch || "main";
    let sha = undefined;
    try {
      const existing = await ghFetch(`repos/${repo}/contents/config.json?ref=${encodeURIComponent(branch)}`);
      sha = existing.sha;
    } catch {
      // file might not exist yet
    }

    const contentStr = JSON.stringify(state.config, null, 2) + "\n";
    await ghFetch(`repos/${repo}/contents/config.json`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: "chore: update config.json via Feather Web GUI",
        content: utf8ToBase64(contentStr),
        branch,
        ...(sha ? { sha } : {}),
      }),
    });

    state.originalConfigStr = JSON.stringify(state.config);
    updateDirtyBar();
    showToast("配置已提交！GitHub Actions 正在自动重新构建源...", 4000);
    startWorkflowPolling(Date.now() - 5000);
  } catch (err) {
    showToast(`提交失败：${err.message}`, 5500);
  } finally {
    btn.disabled = false;
    btn.textContent = "保存到 GitHub 并自动构建";
  }
}

async function triggerManualWorkflow() {
  if (!state.auth.connected) {
    openAuthModal();
    return;
  }
  const btn = $("btn-trigger-sync");
  btn.disabled = true;
  btn.textContent = "触发中...";
  try {
    await ghFetch(`repos/${state.auth.repo}/actions/workflows/update-source.yml/dispatches`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ref: state.auth.branch || "main" }),
    });
    showToast("已触发 GitHub Actions 立即抓取更新！");
    startWorkflowPolling(Date.now() - 5000);
  } catch (err) {
    showToast(`触发失败：${err.message}`, 5000);
  } finally {
    btn.disabled = false;
    btn.textContent = "立即同步";
  }
}

function startWorkflowPolling(sinceMs) {
  if (state.workflowPollTimer) clearInterval(state.workflowPollTimer);
  const banner = $("workflow-banner");
  const text = $("workflow-text");
  const link = $("workflow-link");
  const spinner = $("workflow-spinner");

  banner.classList.remove("hidden");
  spinner.classList.remove("hidden");
  text.textContent = "已提交，正在等待 GitHub Actions 启动构建...";
  link.href = `https://github.com/${state.auth.repo}/actions`;

  let attempts = 0;
  const poll = async () => {
    attempts++;
    if (attempts > 40) {
      clearInterval(state.workflowPollTimer);
      spinner.classList.add("hidden");
      text.textContent = "构建时间较长，请点击右侧链接在 GitHub Actions 查看进度。";
      return;
    }
    try {
      const data = await ghFetch(`repos/${state.auth.repo}/actions/runs?per_page=3`);
      const run = (data.workflow_runs || []).find((r) => new Date(r.created_at).getTime() >= sinceMs);
      if (!run) return;
      link.href = run.html_url;
      if (run.status === "completed") {
        clearInterval(state.workflowPollTimer);
        spinner.classList.add("hidden");
        if (run.conclusion === "success") {
          text.textContent = "构建并部署成功！正在刷新应用列表（GitHub Pages 可能需要 10~30 秒生效）...";
          setTimeout(() => loadAllData(), 5000);
        } else {
          text.textContent = `构建结束（状态：${run.conclusion}），请查看 Actions 日志。`;
        }
      } else {
        text.textContent = `GitHub Actions 运行中（${run.status}）...`;
      }
    } catch {
      // ignore transient poll errors
    }
  };

  setTimeout(poll, 3500);
  state.workflowPollTimer = setInterval(poll, 6000);
}

/* ---------- GitHub Auth Modal ---------- */
function openAuthModal() {
  $("auth-repo").value = state.auth.repo || detectRepoFromLocation();
  $("auth-branch").value = state.auth.branch || "main";
  $("auth-token").value = state.auth.token || "";
  openModal("modal-gh-auth");
}

async function verifyAndSaveAuth() {
  const repo = normalizeRepoInput($("auth-repo").value);
  const branch = $("auth-branch").value.trim() || "main";
  const token = $("auth-token").value.trim();

  if (!repo || !repo.includes("/") || !token) {
    showToast("请填写完整的仓库名 (owner/repo) 与 Token");
    return;
  }

  const btn = $("btn-save-auth");
  btn.disabled = true;
  btn.textContent = "验证中...";

  try {
    state.auth = { repo, branch, token, connected: true };
    const info = await ghFetch(`repos/${repo}`);
    if (info.permissions && info.permissions.push === false) {
      showToast("警告：该 Token 似乎只有只读权限，保存配置需 Contents 写权限", 5000);
    } else {
      showToast(`已成功连接 ${info.full_name}`);
    }
    saveAuthToStorage();
    closeModal("modal-gh-auth");
    await loadAllData();
  } catch (err) {
    state.auth.connected = false;
    showToast(`验证失败：${err.message}`, 4500);
  } finally {
    btn.disabled = false;
    btn.textContent = "验证并连接";
  }
}

/* ---------- Lightweight Pure-JS QR Code Generator (ISO/IEC 18004, Byte Mode, EC Level L) ---------- */
function generateQrSvg(text, size = 210) {
  const modules = encodeQrMatrix(text);
  const n = modules.length;
  const quiet = 4;
  const total = n + quiet * 2;
  let paths = "";
  for (let r = 0; r < n; r++) {
    for (let c = 0; c < n; c++) {
      if (modules[r][c]) {
        paths += `M${c + quiet},${r + quiet}h1v1h-1z`;
      }
    }
  }
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 ${total} ${total}" shape-rendering="crispEdges">
    <rect width="${total}" height="${total}" fill="#ffffff"/>
    <path d="${paths}" fill="#111827"/>
  </svg>`;
}

// Compact QR encoder supporting versions 1..10 (up to 271 UTF-8 bytes, EC Level L)
function encodeQrMatrix(str) {
  const data = new TextEncoder().encode(str);
  // [version, totalCodewords, ecCodewordsPerBlock, numBlocks, alignCenters]
  const SPECS = [
    null,
    [1, 26, 7, 1, []],
    [2, 44, 10, 1, [6, 18]],
    [3, 70, 15, 1, [6, 22]],
    [4, 100, 20, 1, [6, 26]],
    [5, 134, 26, 1, [6, 30]],
    [6, 172, 18, 2, [6, 34]],
    [7, 196, 20, 2, [6, 22, 38]],
    [8, 242, 24, 2, [6, 24, 42]],
    [9, 292, 30, 2, [6, 26, 46]],
    [10, 346, 18, 4, [6, 28, 50]],
  ];

  let spec = null;
  for (let v = 1; v < SPECS.length; v++) {
    const s = SPECS[v];
    const dataCap = s[1] - s[2] * s[3];
    const headerBits = 4 + (v <= 9 ? 8 : 16);
    if (headerBits + data.length * 8 <= dataCap * 8) {
      spec = s;
      break;
    }
  }
  if (!spec) throw new Error("URL too long for QR");

  const [ver, totalCw, ecPerBlock, numBlocks, align] = spec;
  const dataCw = totalCw - ecPerBlock * numBlocks;

  // Build bit stream
  const bits = [];
  const pushBits = (val, len) => {
    for (let i = len - 1; i >= 0; i--) bits.push((val >> i) & 1);
  };
  pushBits(0b0100, 4); // Byte mode
  pushBits(data.length, ver <= 9 ? 8 : 16);
  for (const b of data) pushBits(b, 8);
  const maxBits = dataCw * 8;
  for (let i = 0; i < 4 && bits.length < maxBits; i++) bits.push(0);
  while (bits.length % 8 !== 0) bits.push(0);
  const padBytes = [0xec, 0x11];
  let padIdx = 0;
  while (bits.length < maxBits) {
    pushBits(padBytes[padIdx % 2], 8);
    padIdx++;
  }

  const codewords = [];
  for (let i = 0; i < bits.length; i += 8) {
    let b = 0;
    for (let j = 0; j < 8; j++) b = (b << 1) | bits[i + j];
    codewords.push(b);
  }

  // GF(256) math for Reed-Solomon
  const gfExp = new Uint8Array(512);
  const gfLog = new Uint8Array(256);
  let x = 1;
  for (let i = 0; i < 255; i++) {
    gfExp[i] = x;
    gfLog[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i++) gfExp[i] = gfExp[i - 255];
  const gfMul = (a, b) => (a === 0 || b === 0 ? 0 : gfExp[gfLog[a] + gfLog[b]]);

  // Generator polynomial of degree ecPerBlock
  let gen = [1];
  for (let i = 0; i < ecPerBlock; i++) {
    const next = new Array(gen.length + 1).fill(0);
    for (let j = 0; j < gen.length; j++) {
      next[j] ^= gen[j];
      next[j + 1] ^= gfMul(gen[j], gfExp[i]);
    }
    gen = next;
  }

  // Split into blocks & compute RS EC
  const shortLen = Math.floor(dataCw / numBlocks);
  const longBlocks = dataCw % numBlocks;
  const dataBlocks = [];
  const ecBlocks = [];
  let ptr = 0;
  for (let b = 0; b < numBlocks; b++) {
    const len = shortLen + (b >= numBlocks - longBlocks ? 1 : 0);
    const blk = codewords.slice(ptr, ptr + len);
    ptr += len;
    dataBlocks.push(blk);

    const rem = new Array(ecPerBlock).fill(0);
    for (const byte of blk) {
      const factor = byte ^ rem.shift();
      rem.push(0);
      for (let j = 0; j < ecPerBlock; j++) {
        rem[j] ^= gfMul(gen[j + 1], factor);
      }
    }
    ecBlocks.push(rem);
  }

  // Interleave
  const finalBytes = [];
  const maxDataLen = shortLen + (longBlocks > 0 ? 1 : 0);
  for (let i = 0; i < maxDataLen; i++) {
    for (let b = 0; b < numBlocks; b++) {
      if (i < dataBlocks[b].length) finalBytes.push(dataBlocks[b][i]);
    }
  }
  for (let i = 0; i < ecPerBlock; i++) {
    for (let b = 0; b < numBlocks; b++) finalBytes.push(ecBlocks[b][i]);
  }

  // Matrix placement
  const size = ver * 4 + 17;
  const mat = Array.from({ length: size }, () => Array(size).fill(false));
  const isFunc = Array.from({ length: size }, () => Array(size).fill(false));
  const setFunc = (r, c, val) => {
    if (r >= 0 && r < size && c >= 0 && c < size) {
      mat[r][c] = val;
      isFunc[r][c] = true;
    }
  };

  // Finder patterns + separators
  const drawFinder = (cr, cc) => {
    for (let dr = -4; dr <= 4; dr++) {
      for (let dc = -4; dc <= 4; dc++) {
        const d = Math.max(Math.abs(dr), Math.abs(dc));
        setFunc(cr + dr, cc + dc, d !== 2 && d !== 4);
      }
    }
  };
  drawFinder(3, 3);
  drawFinder(3, size - 4);
  drawFinder(size - 4, 3);

  // Timing patterns
  for (let i = 0; i < size; i++) {
    if (!isFunc[6][i]) setFunc(6, i, i % 2 === 0);
    if (!isFunc[i][6]) setFunc(i, 6, i % 2 === 0);
  }

  // Alignment patterns
  for (const r of align) {
    for (const c of align) {
      if (isFunc[r][c]) continue;
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          setFunc(r + dr, c + dc, Math.max(Math.abs(dr), Math.abs(dc)) !== 1);
        }
      }
    }
  }

  // Reserve format info & dark module
  for (let i = 0; i <= 8; i++) {
    if (!isFunc[8][i]) setFunc(8, i, false);
    if (!isFunc[i][8]) setFunc(i, 8, false);
  }
  for (let i = size - 8; i < size; i++) {
    setFunc(8, i, false);
    setFunc(i, 8, false);
  }
  setFunc(size - 8, 8, true);

  // Version info for ver >= 7
  if (ver >= 7) {
    let rem = ver;
    for (let i = 0; i < 12; i++) rem = (rem << 1) ^ ((rem >> 11) * 0x1f25);
    const vBits = (ver << 12) | rem;
    for (let i = 0; i < 18; i++) {
      const bit = Boolean((vBits >> i) & 1);
      const a = size - 11 + (i % 3);
      const b = Math.floor(i / 3);
      setFunc(a, b, bit);
      setFunc(b, a, bit);
    }
  }

  // Place data bits with mask 0 ((r + c) % 2 === 0)
  const maskBit = (r, c) => (r + c) % 2 === 0;
  let bitIdx = 0;
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    const upward = ((right + 1) & 2) === 0;
    for (let vert = 0; vert < size; vert++) {
      const r = upward ? size - 1 - vert : vert;
      for (let j = 0; j < 2; j++) {
        const c = right - j;
        if (!isFunc[r][c]) {
          let bit = false;
          if (bitIdx < finalBytes.length * 8) {
            bit = Boolean((finalBytes[bitIdx >> 3] >> (7 - (bitIdx & 7))) & 1);
          }
          mat[r][c] = bit !== maskBit(r, c);
          bitIdx++;
        }
      }
    }
  }

  // Format bits for EC Level L (01) + Mask 0 (000) -> data = 0b01000 = 8
  const fmtData = (0b01 << 3) | 0;
  let fmtRem = fmtData;
  for (let i = 0; i < 10; i++) fmtRem = (fmtRem << 1) ^ ((fmtRem >> 9) * 0x537);
  const fmtBits = ((fmtData << 10) | fmtRem) ^ 0x5412;

  for (let i = 0; i <= 5; i++) mat[8][i] = Boolean((fmtBits >> (14 - i)) & 1);
  mat[8][7] = Boolean((fmtBits >> 8) & 1);
  mat[8][8] = Boolean((fmtBits >> 7) & 1);
  mat[7][8] = Boolean((fmtBits >> 6) & 1);
  for (let i = 9; i < 15; i++) mat[14 - i][8] = Boolean((fmtBits >> (14 - i)) & 1);

  for (let i = 0; i < 8; i++) mat[8][size - 1 - i] = Boolean((fmtBits >> i) & 1);
  for (let i = 8; i < 15; i++) mat[size - 15 + i][8] = Boolean((fmtBits >> i) & 1);

  return mat;
}

/* ---------- Event Listeners ---------- */
function bindEvents() {
  // Theme toggle
  $("btn-theme-toggle").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") || "light";
    applyTheme(cur === "dark" ? "light" : "dark");
  });

  // Tabs
  $("tab-catalog").addEventListener("click", () => switchTab("catalog"));
  $("tab-manage").addEventListener("click", () => switchTab("manage"));

  // Search & origin chips
  $("search-apps").addEventListener("input", (e) => {
    state.searchQuery = e.target.value;
    renderCatalog();
  });
  document.querySelectorAll(".chip[data-origin]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".chip[data-origin]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.originFilter = btn.dataset.origin;
      renderCatalog();
    });
  });

  // Copy Source URL & QR Code
  $("btn-copy-url").addEventListener("click", async () => {
    const url = getEffectiveSourceUrl();
    await navigator.clipboard.writeText(url);
    showToast("已复制源链接，可直接粘贴到 Feather");
  });

  $("btn-show-qr").addEventListener("click", () => {
    const url = getEffectiveSourceUrl();
    const featherUrl = `feather://source/${url}`;
    $("qr-url-text").textContent = featherUrl;
    try {
      $("qr-svg-container").innerHTML = generateQrSvg(featherUrl, 210);
    } catch {
      $("qr-svg-container").innerHTML = `<div class="notice notice-warn">链接较长，请直接复制使用</div>`;
    }
    openModal("modal-qr");
  });

  $("btn-copy-feather-link").addEventListener("click", async () => {
    const featherUrl = `feather://source/${getEffectiveSourceUrl()}`;
    await navigator.clipboard.writeText(featherUrl);
    showToast("已复制 Feather 快捷导入链接");
  });

  // GitHub auth & manual sync
  $("btn-github-connect").addEventListener("click", openAuthModal);
  $("btn-save-auth").addEventListener("click", verifyAndSaveAuth);
  $("btn-clear-auth").addEventListener("click", () => {
    state.auth = { repo: detectRepoFromLocation(), branch: "main", token: "", connected: false };
    localStorage.removeItem(STORAGE_AUTH_KEY);
    updateAuthUI();
    closeModal("modal-gh-auth");
    showToast("已清除本地 GitHub Token");
  });
  $("btn-trigger-sync").addEventListener("click", triggerManualWorkflow);
  $("btn-dismiss-workflow").addEventListener("click", () => {
    if (state.workflowPollTimer) clearInterval(state.workflowPollTimer);
    $("workflow-banner").classList.add("hidden");
  });

  // Quick-add buttons
  $("btn-open-add-github").addEventListener("click", () => openGitHubModal(-1));
  $("btn-panel-add-github").addEventListener("click", () => openGitHubModal(-1));
  $("btn-open-add-upstream").addEventListener("click", () => openUpstreamModal(-1));
  $("btn-panel-add-upstream").addEventListener("click", () => openUpstreamModal(-1));
  $("btn-open-add-custom").addEventListener("click", () => openCustomModal(-1));
  $("btn-panel-add-custom").addEventListener("click", () => openCustomModal(-1));

  // GitHub modal actions
  $("btn-probe-github").addEventListener("click", probeGitHubRepo);
  $("btn-save-github-item").addEventListener("click", saveGitHubItem);
  $("gh-probe-result").addEventListener("click", (e) => {
    const pill = e.target.closest("[data-pick-ipa-regex]");
    if (!pill) return;
    const fname = pill.dataset.pickIpaRegex;
    $("gh-regex").value = buildSmartRegexForIpa(fname);
    $("gh-probe-result").querySelectorAll(".asset-pill").forEach((p) => p.classList.remove("selected"));
    pill.classList.add("selected");
    showToast(`已生成匹配规则：${$("gh-regex").value}`);
  });

  // Upstream modal actions
  $("btn-fetch-upstream").addEventListener("click", fetchUpstreamSourcePreview);
  $("btn-parse-raw-upstream").addEventListener("click", () => {
    try {
      const data = JSON.parse($("up-raw-json").value);
      loadUpstreamJsonData(data);
    } catch (err) {
      showToast(`JSON 解析失败：${err.message}`);
    }
  });
  $("up-picker-search").addEventListener("input", renderUpstreamPickerList);
  $("up-picker-list").addEventListener("change", (e) => {
    const cb = e.target.closest("[data-pick-up-bid]");
    if (!cb) return;
    const set = getSelectedIncludeSet();
    if (cb.checked) set.add(cb.dataset.pickUpBid);
    else set.delete(cb.dataset.pickUpBid);
    setSelectedIncludeSet(set);
  });
  $("btn-save-upstream-item").addEventListener("click", saveUpstreamItem);

  // Custom IPA dropzone & modal actions
  const dz = $("ipa-dropzone");
  const fi = $("ipa-file-input");
  dz.addEventListener("click", () => fi.click());
  dz.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      fi.click();
    }
  });
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    const file = e.dataTransfer?.files?.[0];
    if (file) handleLocalIpaSelected(file);
  });
  fi.addEventListener("change", (e) => {
    const file = e.target.files?.[0];
    if (file) handleLocalIpaSelected(file);
  });

  $("btn-open-release-upload").addEventListener("click", () => {
    const repo = state.auth.repo || detectRepoFromLocation();
    if (!repo) {
      showToast("请先连接 GitHub 仓库或设置仓库名");
      return;
    }
    const url = `https://github.com/${repo}/releases/new?tag=custom-ipas&title=${encodeURIComponent("Custom IPAs")}`;
    window.open(url, "_blank", "noopener");
  });
  $("btn-pick-repo-release").addEventListener("click", pickFromOwnRepoReleases);
  $("repo-release-assets").addEventListener("click", (e) => {
    const pill = e.target.closest("[data-pick-custom-url]");
    if (!pill) return;
    $("cu-download-url").value = pill.dataset.pickCustomUrl;
    if (pill.dataset.pickCustomSize) $("cu-size").value = pill.dataset.pickCustomSize;
    if (!$("cu-name").value && pill.dataset.pickCustomName) {
      $("cu-name").value = pill.dataset.pickCustomName.replace(/\.ipa$/i, "");
    }
    showToast("已填入仓库 Release IPA 直链");
  });
  $("btn-save-custom-item").addEventListener("click", saveCustomItem);

  // Source settings two-way sync
  const bindSourceInput = (id, key) => {
    $(id).addEventListener("input", (e) => {
      if (!state.config.source) state.config.source = {};
      state.config.source[key] = key === "tintColor" ? e.target.value.trim().replace(/^#/, "") : e.target.value;
      updateDirtyBar();
    });
  };
  bindSourceInput("src-name", "name");
  bindSourceInput("src-identifier", "identifier");
  bindSourceInput("src-subtitle", "subtitle");
  bindSourceInput("src-tint", "tintColor");
  bindSourceInput("src-desc", "description");
  bindSourceInput("src-source-url", "sourceURL");
  bindSourceInput("src-website", "website");
  bindSourceInput("src-icon-url", "iconURL");

  // Dirty bar & export
  $("btn-save-github").addEventListener("click", saveConfigToGitHub);
  $("btn-discard-changes").addEventListener("click", () => {
    state.config = JSON.parse(state.originalConfigStr);
    renderAll();
    showToast("已撤销未保存修改");
  });
  const openExport = () => {
    $("export-json-text").value = JSON.stringify(state.config, null, 2) + "\n";
    openModal("modal-export");
  };
  $("btn-export-config").addEventListener("click", openExport);
  $("btn-export-config-bottom").addEventListener("click", openExport);
  $("btn-copy-json").addEventListener("click", async () => {
    await navigator.clipboard.writeText($("export-json-text").value);
    showToast("已复制 config.json 内容");
  });
  $("btn-download-json").addEventListener("click", () => {
    const blob = new Blob([$("export-json-text").value], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "config.json";
    a.click();
    URL.revokeObjectURL(a.href);
  });

  // Delegated clicks for catalog & config rows & modals
  document.addEventListener("click", (e) => {
    const closeBtn = e.target.closest("[data-close-modal]");
    if (closeBtn) {
      closeModal(closeBtn.dataset.closeModal);
      return;
    }
    if (e.target.classList.contains("modal-backdrop")) {
      e.target.classList.add("hidden");
      return;
    }

    const viewBtn = e.target.closest("[data-view-app]");
    if (viewBtn) {
      showAppDetailModal(viewBtn.dataset.viewApp);
      return;
    }

    const editGh = e.target.closest("[data-edit-gh]");
    if (editGh) return openGitHubModal(parseInt(editGh.dataset.editGh, 10));
    const delGh = e.target.closest("[data-del-gh]");
    if (delGh) {
      const idx = parseInt(delGh.dataset.delGh, 10);
      state.config.githubApps.splice(idx, 1);
      renderAll();
      showToast("已移除该 GitHub 应用");
      return;
    }

    const editUp = e.target.closest("[data-edit-up]");
    if (editUp) return openUpstreamModal(parseInt(editUp.dataset.editUp, 10));
    const delUp = e.target.closest("[data-del-up]");
    if (delUp) {
      const idx = parseInt(delUp.dataset.delUp, 10);
      state.config.upstreamSources.splice(idx, 1);
      renderAll();
      showToast("已移除该第三方源");
      return;
    }

    const editCu = e.target.closest("[data-edit-cu]");
    if (editCu) return openCustomModal(parseInt(editCu.dataset.editCu, 10));
    const delCu = e.target.closest("[data-del-cu]");
    if (delCu) {
      const idx = parseInt(delCu.dataset.delCu, 10);
      state.config.customApps.splice(idx, 1);
      renderAll();
      showToast("已移除该自定义 IPA");
      return;
    }
  });

  document.addEventListener("change", (e) => {
    if (e.target.dataset.toggleGh !== undefined) {
      const idx = parseInt(e.target.dataset.toggleGh, 10);
      state.config.githubApps[idx].enabled = e.target.checked;
      renderAll();
    } else if (e.target.dataset.toggleUp !== undefined) {
      const idx = parseInt(e.target.dataset.toggleUp, 10);
      state.config.upstreamSources[idx].enabled = e.target.checked;
      renderAll();
    } else if (e.target.dataset.toggleCu !== undefined) {
      const idx = parseInt(e.target.dataset.toggleCu, 10);
      state.config.customApps[idx].enabled = e.target.checked;
      renderAll();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      document.querySelectorAll(".modal-backdrop:not(.hidden)").forEach((m) => m.classList.add("hidden"));
    }
  });
}

function switchTab(tab) {
  state.activeTab = tab;
  const isCatalog = tab === "catalog";
  $("tab-catalog").classList.toggle("active", isCatalog);
  $("tab-catalog").setAttribute("aria-selected", String(isCatalog));
  $("tab-manage").classList.toggle("active", !isCatalog);
  $("tab-manage").setAttribute("aria-selected", String(!isCatalog));
  $("view-catalog").classList.toggle("hidden", !isCatalog);
  $("view-manage").classList.toggle("hidden", isCatalog);
  $("catalog-filters").classList.toggle("hidden", !isCatalog);
}

/* ---------- Bootstrap ---------- */
document.addEventListener("DOMContentLoaded", () => {
  initTheme();
  loadAuth();
  bindEvents();
  loadAllData();
});
