// ── Live data wiring ──────────────────────────────────────────
(function () {
  const DONE_STATUSES = new Set(["booked", "stopped", "handoff"]);
  const LONG_CACHE_MS = 60_000;
  const state = {
    chats: [],
    queue: [],
    stats: null,
    analytics: null,
    health: null,
    feedback: [],
    accounts: [],
    accountHealth: [],
    warmup: {},
    warmupGroup: null,
    timelineReconnect: null,
    timelineQr: null,
    settings: null,
    archived: [],
    resources: [],
    analyticsWindow: "30d",
    selectedAccounts: new Set(),
    currentFilter: "all",
    feedbackFilter: "flagged",
    expandedChats: new Set(),
    errors: {},
    pollHandle: null,
    lastExtendedFetchAt: 0,
    lastResourcesFetchAt: 0,
    lastArchiveFetchAt: 0,
    draggingLeadId: null,
    chatScrollState: new Map(),
  };

  function qs(selector, root) {
    return (root || document).querySelector(selector);
  }

  function qsa(selector, root) {
    return Array.from((root || document).querySelectorAll(selector));
  }

  function escHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function loadingEmpty(message, icon) {
    return (
      '<div class="empty">' +
      `<div class="empty-icon">${escHtml(icon || "…")}</div>` +
      `${escHtml(message || "Lädt…")}` +
      "</div>"
    );
  }

  function initials(value) {
    const parts = String(value || "")
      .trim()
      .split(/\s+/)
      .filter(Boolean)
      .slice(0, 2);
    if (!parts.length) return "•";
    return parts.map((part) => part[0]).join("").toUpperCase();
  }

  function parseDate(value) {
    if (!value) return null;
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }

  function formatDateTime(value) {
    const parsed = parseDate(value);
    if (!parsed) return "—";
    return new Intl.DateTimeFormat("de-DE", {
      day: "2-digit",
      month: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    }).format(parsed);
  }

  function formatTime(value) {
    const parsed = parseDate(value);
    if (!parsed) return "";
    return new Intl.DateTimeFormat("de-DE", {
      hour: "2-digit",
      minute: "2-digit",
    }).format(parsed);
  }

  function normalizePercentage(value, fallback) {
    const parsed = Number(value);
    if (!Number.isFinite(parsed)) return fallback;
    return Math.max(0, Math.min(100, parsed));
  }

  function timeAgo(value) {
    const parsed = parseDate(value);
    if (!parsed) return "—";
    const seconds = Math.round((Date.now() - parsed.getTime()) / 1000);
    const abs = Math.abs(seconds);
    if (abs < 60) return seconds >= 0 ? "jetzt" : "gleich";
    const minutes = Math.round(abs / 60);
    if (minutes < 60) return seconds >= 0 ? `${minutes}m` : `in ${minutes}m`;
    const hours = Math.round(minutes / 60);
    if (hours < 24) return seconds >= 0 ? `${hours}h` : `in ${hours}h`;
    const days = Math.round(hours / 24);
    return seconds >= 0 ? `${days}d` : `in ${days}d`;
  }

  function dueLabel(value) {
    const parsed = parseDate(value);
    if (!parsed) return "ohne Zeit";
    const deltaMs = parsed.getTime() - Date.now();
    if (deltaMs <= 0) return "sofort";
    const deltaMin = Math.round(deltaMs / 60000);
    if (deltaMin < 1) return "unter 1 Min";
    if (deltaMin < 60) return `in ${deltaMin}m`;
    const deltaHours = Math.round(deltaMin / 60);
    if (deltaHours < 24) return `in ${deltaHours}h`;
    return formatDateTime(value);
  }

  function badgeClass(status) {
    const normalized = String(status || "").toLowerCase();
    if (normalized === "booked") return "badge badge-info";
    if (normalized === "paused") return "badge badge-warn";
    if (normalized === "handoff") return "badge badge-muted";
    if (normalized === "stopped") return "badge badge-err";
    if (normalized === "blocked") return "badge badge-warn";
    if (normalized === "sent") return "badge badge-ok";
    if (normalized === "pending") return "badge badge-accent";
    if (normalized === "active") return "badge";
    return "badge";
  }

  function badgeLabel(status) {
    const normalized = String(status || "").toLowerCase();
    if (normalized === "booked") return "Gebucht";
    if (normalized === "paused") return "Pausiert";
    if (normalized === "handoff") return "Handoff";
    if (normalized === "stopped") return "Gestoppt";
    if (normalized === "blocked") return "Blockiert";
    if (normalized === "pending") return "Pending";
    if (normalized === "sent") return "Gesendet";
    return normalized ? normalized[0].toUpperCase() + normalized.slice(1) : "Aktiv";
  }

  function intentLabel(value) {
    const normalized = String(value || "").replace(/_/g, " ").trim();
    return normalized ? normalized[0].toUpperCase() + normalized.slice(1) : "Nachricht";
  }

  function stageLabel(value) {
    const normalized = String(value || "").replace(/_/g, " ").trim();
    return normalized ? normalized[0].toUpperCase() + normalized.slice(1) : "Stage";
  }

  function activeAccountEmails() {
    return state.accounts
      .filter((account) => account.status === "active")
      .map((account) => account.email);
  }

  function ensureSelectedAccounts() {
    const activeEmails = activeAccountEmails();
    if (!activeEmails.length) {
      state.selectedAccounts = new Set();
      return;
    }
    if (!state.selectedAccounts.size) {
      state.selectedAccounts = new Set(activeEmails);
      return;
    }
    const next = new Set();
    state.selectedAccounts.forEach((email) => {
      if (activeEmails.includes(email)) next.add(email);
    });
    if (!next.size) {
      activeEmails.forEach((email) => next.add(email));
    }
    state.selectedAccounts = next;
  }

  function selectedAccountParams() {
    const activeEmails = activeAccountEmails();
    if (!activeEmails.length) return [];
    ensureSelectedAccounts();
    if (state.selectedAccounts.size >= activeEmails.length) return [];
    return Array.from(state.selectedAccounts);
  }

  async function fetchJson(url, options) {
    const opts = options || {};
    const timeoutMs = Number(opts.timeoutMs || 0);
    const controller = timeoutMs > 0 ? new AbortController() : null;
    const timeout = controller
      ? window.setTimeout(() => controller.abort(), timeoutMs)
      : null;
    const fetchOptions = controller ? { ...opts, signal: controller.signal } : { ...opts };
    delete fetchOptions.timeoutMs;
    try {
      const response = await fetch(url, fetchOptions);
      if (!response.ok) {
        const text = await response.text();
        throw new Error(`${response.status} ${response.statusText}: ${text.slice(0, 160)}`);
      }
      const payload = await response.json();
      if (payload && typeof payload === "object" && payload.error) {
        throw new Error(String(payload.error));
      }
      return payload;
    } catch (error) {
      if (error && error.name === "AbortError") {
        throw new Error(`Timeout nach ${Math.round(timeoutMs / 1000)}s: ${url}`);
      }
      throw error;
    } finally {
      if (timeout) window.clearTimeout(timeout);
    }
  }

  function toast(message, kind) {
    let root = document.getElementById("setter-toast-root");
    if (!root) {
      root = document.createElement("div");
      root.id = "setter-toast-root";
      root.style.cssText =
        "position:fixed;right:20px;bottom:20px;display:flex;flex-direction:column;gap:8px;z-index:9999;";
      document.body.appendChild(root);
    }
    const el = document.createElement("div");
    const color =
      kind === "error"
        ? "#ef4444"
        : kind === "success"
        ? "#10b981"
        : kind === "warn"
        ? "#f59e0b"
        : "#4B8AFF";
    el.style.cssText =
      "min-width:240px;max-width:380px;padding:12px 14px;border-radius:14px;" +
      "background:color-mix(in srgb, var(--bg-panel) 92%, #000 8%);" +
      "border:1px solid color-mix(in srgb, " +
      color +
      " 60%, var(--border) 40%);" +
      "box-shadow:0 18px 40px rgba(0,0,0,.28);color:var(--text);font-size:13px;line-height:1.45;";
    el.textContent = message;
    root.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateY(6px)";
      el.style.transition = "opacity .18s ease, transform .18s ease";
      setTimeout(() => el.remove(), 180);
    }, 2800);
  }

  function isEditing() {
    const active = document.activeElement;
    return !!(
      active &&
      (active.isContentEditable ||
        active.tagName === "INPUT" ||
        active.tagName === "TEXTAREA")
    );
  }

  function accountReplyRate(rows) {
    let contacted30 = 0;
    let replied30 = 0;
    rows.forEach((row) => {
      contacted30 += Number(row.leads_contacted_30d || 0);
      replied30 += Number(row.leads_replied_30d || 0);
    });
    if (contacted30 > 0) {
      return {
        value: Math.round((replied30 / contacted30) * 100),
        window: "30d",
      };
    }
    let contactedTotal = 0;
    let repliedTotal = 0;
    rows.forEach((row) => {
      contactedTotal += Number(row.leads_contacted_total || 0);
      repliedTotal += Number(row.leads_replied_total || 0);
    });
    return {
      value: contactedTotal > 0 ? Math.round((repliedTotal / contactedTotal) * 100) : null,
      window: contactedTotal > 0 ? "total" : "none",
    };
  }

  function clearSeededDashboard() {
    const kpiValues = qsa("#page-production .kpi-row .kpi .kpi-value");
    if (kpiValues[0]) kpiValues[0].textContent = "—";
    if (kpiValues[1]) kpiValues[1].innerHTML = '— <span class="unit">pending</span>';
    if (kpiValues[2]) kpiValues[2].textContent = "—";
    if (kpiValues[3]) kpiValues[3].innerHTML = '—<span class="unit">%</span>';
    qsa("#page-production .kpi-row .kpi .kpi-delta").forEach((node) => {
      node.innerHTML = "<span>Echte Daten werden geladen…</span>";
    });

    const queueCount = document.getElementById("queue-count");
    const activeCount = document.getElementById("active-chats-count");
    const doneCount = document.getElementById("done-chats-count");
    if (queueCount) queueCount.textContent = "—";
    if (activeCount) activeCount.textContent = "—";
    if (doneCount) doneCount.textContent = "—";

    const queueList = document.getElementById("queue-list");
    if (queueList) {
      queueList.style.display = "";
      queueList.innerHTML = loadingEmpty("Queue lädt echte Daten…", "…");
    }

    const activeChats = document.getElementById("active-chats-list");
    if (activeChats) {
      activeChats.style.display = "";
      activeChats.innerHTML = loadingEmpty("Chats laden echte Daten…", "…");
    }

    const doneList = document.getElementById("done-chats-list");
    const doneEmpty = document.getElementById("done-chats-empty");
    if (doneList) {
      doneList.hidden = true;
      doneList.innerHTML = "";
    }
    if (doneEmpty) {
      doneEmpty.hidden = false;
      doneEmpty.innerHTML =
        '<div class="empty-icon">…</div>Erledigte Chats laden echte Daten.';
    }

    const archiveList = document.getElementById("archive-list");
    const archiveEmpty = document.getElementById("archive-empty");
    if (archiveList) {
      archiveList.hidden = true;
      archiveList.innerHTML = "";
    }
    if (archiveEmpty) {
      archiveEmpty.hidden = false;
      archiveEmpty.innerHTML =
        '<div class="empty-icon">…</div>Archiv wird geladen.';
    }

    const resourcesGrid = document.getElementById("resources-grid");
    if (resourcesGrid) resourcesGrid.innerHTML = loadingEmpty("Ressourcen laden…", "…");

    const accountsMenu = document.getElementById("accounts-menu");
    const accountsCount = qs("#accounts-btn .accounts-count");
    if (accountsMenu) accountsMenu.innerHTML = "";
    if (accountsCount) accountsCount.textContent = "…";

    const importSelect = document.getElementById("import-sender-select");
    if (importSelect) {
      importSelect.innerHTML = '<option value="">Accounts laden…</option>';
    }

    const settingsAccounts = document.getElementById("settings-accounts-list");
    const settingsSystem = document.getElementById("settings-system-list");
    if (settingsAccounts) settingsAccounts.innerHTML = loadingEmpty("Accounts laden…", "…");
    if (settingsSystem) settingsSystem.innerHTML = "";

    const replyRateCard =
      qs('[data-reply-rate-card="accounts"]') ||
      qsa("#page-production .card").find((item) => {
        const title = qs(".card-title", item);
        return title && title.textContent && title.textContent.toLowerCase().includes("reply rate");
      });
    const replyRateCardBody =
      document.getElementById("settings-reply-rate-card-body") ||
      (replyRateCard ? qs(".card-body", replyRateCard) : null);
    if (replyRateCardBody) {
      replyRateCardBody.innerHTML = loadingEmpty("Reply-Rate-Daten laden…", "%");
    }

    const analyticsEmpty = document.getElementById("analytics-empty");
    const analyticsContent = document.getElementById("analytics-content");
    const analyticsTable = document.getElementById("analytics-per-account");
    const analyticsSetters = document.getElementById("analytics-direct-by-setter");
    const analyticsNotes = document.getElementById("analytics-definition-notes");
    const analyticsBrowserChannels = document.getElementById("analytics-browser-channels");
    if (analyticsEmpty) {
      analyticsEmpty.hidden = false;
      analyticsEmpty.innerHTML = '<div class="empty-icon">…</div>Analytics laden echte Daten.';
    }
    if (analyticsContent) analyticsContent.hidden = true;
    if (analyticsTable) {
      analyticsTable.innerHTML =
        '<tr><td colspan="8" style="padding:24px;text-align:center;color:var(--text-mute)">Daten werden geladen.</td></tr>';
    }
    if (analyticsSetters) analyticsSetters.innerHTML = loadingEmpty("Setter-Performance wird geladen.", "…");
    if (analyticsNotes) analyticsNotes.innerHTML = '<div class="analytics-note">Definitionen werden geladen.</div>';
    if (analyticsBrowserChannels) analyticsBrowserChannels.innerHTML = loadingEmpty("Browser-Performance wird geladen.", "…");
  }

  function mergedAccountReplyRows() {
    const healthByEmail = new Map(
      (state.accountHealth || []).map((row) => [String(row.sender_email || ""), row || {}])
    );
    const rows = [];
    const seen = new Set();

    (state.accounts || []).forEach((account) => {
      const email = String(account.email || "");
      const health = healthByEmail.get(email) || {};
      seen.add(email);
      rows.push({
        sender: account.name || health.sender || email,
        sender_email: email || health.sender_email || "",
        phone: account.phone || "",
        status: account.status || "unknown",
        leads_contacted_7d: Number(health.leads_contacted_7d || 0),
        leads_replied_7d: Number(health.leads_replied_7d || 0),
        reply_rate_7d: health.reply_rate_7d == null ? null : Number(health.reply_rate_7d),
        leads_contacted_30d: Number(health.leads_contacted_30d || 0),
        leads_replied_30d: Number(health.leads_replied_30d || 0),
        reply_rate_30d: health.reply_rate_30d == null ? null : Number(health.reply_rate_30d),
        leads_contacted_total: Number(health.leads_contacted_total || 0),
        leads_replied_total: Number(health.leads_replied_total || 0),
        reply_rate_total: health.reply_rate_total == null ? null : Number(health.reply_rate_total),
      });
    });

    (state.accountHealth || []).forEach((row) => {
      const email = String(row.sender_email || "");
      if (!email || seen.has(email)) return;
      rows.push({
        sender: row.sender || email,
        sender_email: email,
        phone: "",
        status: "unknown",
        leads_contacted_7d: Number(row.leads_contacted_7d || 0),
        leads_replied_7d: Number(row.leads_replied_7d || 0),
        reply_rate_7d: row.reply_rate_7d == null ? null : Number(row.reply_rate_7d),
        leads_contacted_30d: Number(row.leads_contacted_30d || 0),
        leads_replied_30d: Number(row.leads_replied_30d || 0),
        reply_rate_30d: row.reply_rate_30d == null ? null : Number(row.reply_rate_30d),
        leads_contacted_total: Number(row.leads_contacted_total || 0),
        leads_replied_total: Number(row.leads_replied_total || 0),
        reply_rate_total: row.reply_rate_total == null ? null : Number(row.reply_rate_total),
      });
    });

    rows.sort((left, right) => {
      const sortKeys = [
        "reply_rate_7d",
        "reply_rate_30d",
        "reply_rate_total",
        "leads_contacted_7d",
        "leads_contacted_30d",
        "leads_contacted_total",
      ];
      for (const key of sortKeys) {
        const leftValue = left[key] == null ? -1 : Number(left[key]);
        const rightValue = right[key] == null ? -1 : Number(right[key]);
        if (rightValue !== leftValue) return rightValue - leftValue;
      }
      return String(left.sender || "").localeCompare(String(right.sender || ""), "de");
    });

    return rows;
  }

  function replyRateCell(rate, replied, contacted, fallbackRate, fallbackReplied, fallbackContacted) {
    const hasPrimary = contacted > 0 && rate != null;
    const hasFallback = fallbackContacted > 0 && fallbackRate != null;
    if (!hasPrimary && !hasFallback) {
      return '<div style="font-family:var(--font-mono);font-size:12px;color:var(--text-faint)">—</div>';
    }
    const displayRate = hasPrimary ? Number(rate) : Number(fallbackRate);
    const displayReplied = hasPrimary ? Number(replied || 0) : Number(fallbackReplied || 0);
    const displayContacted = hasPrimary ? Number(contacted || 0) : Number(fallbackContacted || 0);
    const tone =
      displayRate >= 60 ? "#3FBF8F" : displayRate >= 25 ? "#4B8AFF" : displayRate >= 15 ? "#E3A23B" : "#F06360";
    return (
      `<div style="display:flex;flex-direction:column;align-items:flex-end;gap:2px">` +
      `<div style="font-family:var(--font-mono);font-size:13px;color:${tone}">${displayRate}%</div>` +
      `<div style="font-family:var(--font-mono);font-size:10px;color:var(--text-faint)">${displayReplied}/${displayContacted}${hasPrimary ? "" : " · gesamt"}</div>` +
      `</div>`
    );
  }

  async function hideLead(leadId) {
    await fetchJson(`/api/chats/${leadId}/done`, { method: "POST" });
    state.expandedChats.delete(String(leadId));
    toast("Chat ausgeblendet", "success");
    await refreshAll({});
  }

  async function archiveLead(leadId) {
    await fetchJson(`/api/chats/${leadId}/archive`, { method: "POST" });
    state.expandedChats.delete(String(leadId));
    toast("Chat archiviert", "success");
    await refreshAll({ forceArchive: true });
  }

  function hiddenDropTargets() {
    return [
      document.getElementById("toggle-done-chats"),
      document.getElementById("done-chats-empty"),
      document.getElementById("done-chats-list"),
    ].filter(Boolean);
  }

  function archiveDropTargets() {
    return [document.querySelector("[data-archive-drop-target='sidebar']")].filter(Boolean);
  }

  function setHiddenDropState(active) {
    hiddenDropTargets().forEach((target) => target.classList.toggle("done-drop-active", !!active));
  }

  function setArchiveDropState(active) {
    archiveDropTargets().forEach((target) => target.classList.toggle("archive-drop-active", !!active));
  }

  function hiddenDropTargetForEvent(event) {
    const target = event.target;
    if (!target || !target.closest) return null;
    return target.closest("#toggle-done-chats, #done-chats-empty, #done-chats-list");
  }

  function archiveDropTargetForEvent(event) {
    const target = event.target;
    if (!target || !target.closest) return null;
    return target.closest("[data-archive-drop-target='sidebar']");
  }

  function applySystemState(stats) {
    const pill = document.getElementById("system-status-pill");
    const label = document.getElementById("system-status-label");
    const button = document.getElementById("system-toggle-btn");
    const buttonLabel = document.getElementById("system-toggle-label");
    const icon = document.getElementById("system-toggle-icon");
    if (!pill || !label || !button || !buttonLabel || !icon) return;
    const paused = !!(stats && stats.paused);
    pill.classList.toggle("paused", paused);
    label.textContent = paused
      ? stats.pause_until
        ? `Pausiert bis ${stats.pause_until}`
        : "Pausiert"
      : "System läuft";
    buttonLabel.textContent = paused ? "Fortsetzen" : "Pause";
    icon.innerHTML = paused
      ? '<polygon points="6 4 20 12 6 20 6 4"></polygon>'
      : '<rect x="6" y="4" width="4" height="16"></rect><rect x="14" y="4" width="4" height="16"></rect>';
  }

  function updateKpis() {
    const values = qsa("#page-production .kpi-row .kpi .kpi-value");
    const deltas = qsa("#page-production .kpi-row .kpi .kpi-delta");
    if (values.length < 4 || !state.stats) return;
    const replyRate = {
      value:
        state.stats.reply_rate == null
          ? accountReplyRate(state.accountHealth).value
          : Number(state.stats.reply_rate),
      window: String(state.stats.reply_rate_window || accountReplyRate(state.accountHealth).window || "30d"),
    };
    const nextQueueItem = (state.queue || [])
      .filter((item) => String(item.status || "").toLowerCase() === "pending")
      .sort((left, right) => {
        const leftTs = parseDate(left.due_at);
        const rightTs = parseDate(right.due_at);
        return (leftTs ? leftTs.getTime() : Number.MAX_SAFE_INTEGER) - (rightTs ? rightTs.getTime() : Number.MAX_SAFE_INTEGER);
      })[0];
    values[0].textContent = Number(state.stats.leads_in_scope || 0).toLocaleString("de-DE");
    values[1].innerHTML = `${Number(state.stats.queue_count || 0).toLocaleString("de-DE")} <span class="unit">pending</span>`;
    values[2].textContent = Number(state.stats.sent_today || 0).toLocaleString("de-DE");
    values[3].innerHTML =
      replyRate.value == null
        ? '—<span class="unit">%</span>'
        : `${replyRate.value}<span class="unit">%</span>`;

    if (deltas[0]) {
      deltas[0].innerHTML =
        `<span>${Number(state.stats.active_chats || 0).toLocaleString("de-DE")} aktiv</span>` +
        `<span>${Number(state.stats.done_chats || 0).toLocaleString("de-DE")} erledigt</span>`;
    }
    if (deltas[1]) {
      deltas[1].innerHTML = nextQueueItem
        ? `<span>Nächster Send ${escHtml(dueLabel(nextQueueItem.due_at))}</span>`
        : "<span>Keine Nachricht geplant</span>";
    }
    if (deltas[2]) {
      deltas[2].innerHTML =
        `<span>${Number(state.stats.active_accounts || 0).toLocaleString("de-DE")} aktive Accounts</span>`;
    }
    if (deltas[3]) {
      const windowLabel =
        replyRate.window === "7d"
          ? "7-Tage Schnitt"
          : replyRate.window === "30d"
          ? "30-Tage Schnitt"
          : replyRate.window === "total"
          ? "Gesamt-Schnitt"
          : "Reply-Rate";
      deltas[3].innerHTML = `<span>${escHtml(windowLabel)}</span>`;
    }
    const queueCount = document.getElementById("queue-count");
    if (queueCount) queueCount.textContent = Number(state.queue.length || 0).toLocaleString("de-DE");
    applySystemState(state.stats);
  }

  function renderAccountsMenu() {
    const menu = document.getElementById("accounts-menu");
    const countLabel = qs("#accounts-btn .accounts-count");
    if (!menu) return;
    ensureSelectedAccounts();
    const activeCount = state.accounts.filter((account) => account.status === "active").length;
    const totalCount = state.accounts.length;
    menu.innerHTML =
      '<div class="tool-menu-head">' +
      '<div class="tool-menu-title">WhatsApp Accounts</div>' +
      `<div class="tool-menu-sub">Filter · ${activeCount}/${totalCount} aktiv</div>` +
      "</div>" +
      state.accounts
        .map((account) => {
          const checked = state.selectedAccounts.has(account.email);
          const dotClass = account.status === "active" ? "online" : "";
          return (
            `<label class="acc-item">` +
            `<input type="checkbox" data-acc-toggle value="${escHtml(account.email)}"${checked ? " checked" : ""}>` +
            `<div class="acc-mark">${escHtml(initials(account.name || account.email))}</div>` +
            `<div class="acc-body">` +
            `<div class="acc-name">${escHtml(account.name || account.email)}</div>` +
            `<div class="acc-desc">${escHtml(account.phone || "")} · ${Math.max(
              0,
              Number(account.remaining || 0)
            )}/${Math.max(0, Number(account.limit || 0))} frei</div>` +
            `</div>` +
            `<span class="acc-dot ${dotClass}"></span>` +
            `</label>`
          );
        })
        .join("");
    if (countLabel) {
      const activeEmails = activeAccountEmails();
      countLabel.textContent =
        state.selectedAccounts.size >= activeEmails.length ? "Alle" : `${state.selectedAccounts.size}/${activeEmails.length}`;
    }
  }

  function filterCounts(chats) {
    return {
      all: chats.length,
      has_reply: chats.filter((chat) => chat.has_reply).length,
      only_opener: chats.filter((chat) => chat.only_opener).length,
      paused: chats.filter((chat) => chat.status === "paused").length,
    };
  }

  function updateFilterButtons(activeChats) {
    const buttons = qsa('#page-production [data-section="chats"] .chip-btn');
    if (buttons.length < 4) return;
    const counts = filterCounts(activeChats);
    const labels = [
      `Alle`,
      `Mit Antwort · ${counts.has_reply}`,
      `Nur Opener · ${counts.only_opener}`,
      `Pausiert · ${counts.paused}`,
    ];
    buttons.forEach((button, index) => {
      button.textContent = labels[index];
      const filter = ["all", "has_reply", "only_opener", "paused"][index];
      button.dataset.chatFilter = filter;
      button.classList.toggle("active", state.currentFilter === filter);
    });
  }

  function filteredActiveChats() {
    const activeChats = state.chats.filter((chat) => !DONE_STATUSES.has(chat.status) && !chat.done);
    updateFilterButtons(activeChats);
    return activeChats.filter(chatMatchesCurrentFilter);
  }

  function chatMatchesCurrentFilter(chat) {
    if (state.currentFilter === "has_reply") return chat.has_reply;
    if (state.currentFilter === "only_opener") return chat.only_opener;
    if (state.currentFilter === "paused") return chat.status === "paused";
    return true;
  }

  function filteredDoneChats() {
    const doneChats = state.chats.filter((chat) => DONE_STATUSES.has(chat.status) || chat.done);
    return doneChats.filter((chat) => chatMatchesCurrentFilter(chat));
  }

  function renderQueue() {
    const container = document.getElementById("queue-list");
    if (!container) return;
    if (!state.queue.length) {
      container.innerHTML =
        '<div class="empty"><div class="empty-icon">✓</div>Keine Nachrichten in der Queue.</div>';
      return;
    }
    container.innerHTML = state.queue
      .map((item) => {
        const text = escHtml(item.text || "");
        return (
          `<div class="queue-item" data-queue-id="${item.id}" data-lead-id="${item.lead_id}">` +
          `<div class="queue-avatar">${escHtml(initials(item.lead_name))}</div>` +
          `<div class="queue-body">` +
          `<div class="queue-top">` +
          `<span class="queue-name">${escHtml(item.lead_name || "Lead")}</span>` +
          `<span class="${badgeClass(item.status === "blocked" ? "blocked" : item.intent)}"><span class="bdot"></span>${escHtml(
            intentLabel(item.intent || item.stage)
          )}</span>` +
          `<span class="queue-meta">` +
          `<span>via ${escHtml(item.sender_name || item.sender_identity || "Bot")}</span><span class="dot"></span>` +
          `<span>${escHtml(dueLabel(item.due_at))}</span><span class="dot"></span>` +
          `<span>${escHtml(stageLabel(item.stage))}</span>` +
          `</span>` +
          `</div>` +
          `<div class="queue-text" contenteditable data-queue-edit="text">${text}</div>` +
          `${
            item.blocked_reason
              ? `<div class="queue-meta" style="margin-top:8px;color:var(--warn)">Blockiert: ${escHtml(item.blocked_reason)}</div>`
              : ""
          }` +
          `</div>` +
          `<div class="queue-actions">` +
          `<button class="btn btn-primary btn-sm" data-queue-action="send">Senden</button>` +
          `<button class="btn btn-sm btn-ghost" data-queue-action="regenerate" title="Neu generieren"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"></polyline><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path></svg></button>` +
          `<button class="btn btn-sm btn-ghost" data-queue-action="schedule" title="Planen"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2" ry="2"></rect><line x1="16" y1="2" x2="16" y2="6"></line><line x1="8" y1="2" x2="8" y2="6"></line><line x1="3" y1="10" x2="21" y2="10"></line></svg></button>` +
          `<button class="btn btn-sm btn-danger-ghost" data-queue-action="delete" title="Löschen"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"></path></svg></button>` +
          `</div>` +
          `</div>`
        );
      })
      .join("");
  }

  function renderMessageBubble(message) {
    const bubbleClass = message.direction === "inbound" ? "msg in" : "msg out";
    return (
      `<div class="${bubbleClass}">` +
      `${escHtml(message.text || "")}` +
      `<div class="msg-time">${escHtml(formatDateTime(message.created_at))}</div>` +
      `</div>`
    );
  }

  function renderPendingBubble(leadId, pending) {
    return (
      `<div class="msg pending" data-pending-id="${pending.id}" data-lead-id="${leadId}">` +
      `<div class="pending-head"><span>✨</span><span>${escHtml(
        intentLabel(pending.stage || pending.status || "Pending")
      )} · ${escHtml(dueLabel(pending.due_at))}</span></div>` +
      `<div class="pending-text" contenteditable data-pending-edit="text">${escHtml(pending.text || "")}</div>` +
      `<div class="pending-actions">` +
      `<button class="btn btn-accent btn-sm" data-pending-action="send">Jetzt senden</button>` +
      `<button class="btn btn-sm" data-pending-action="split">Splitten</button>` +
      `<button class="btn btn-sm btn-ghost" data-pending-action="regenerate">Neu</button>` +
      `<button class="btn btn-sm btn-danger-ghost" data-pending-action="delete">Verwerfen</button>` +
      `</div>` +
      `</div>`
    );
  }

  function renderChatDetail(chat) {
    const messages = (chat.messages || []).map(renderMessageBubble).join("");
    const pending = (chat.pending || []).map((item) => renderPendingBubble(chat.lead_id, item)).join("");
    return (
      `<div class="chat-detail">` +
      `<div class="msg-stream" data-chat-stream="${chat.lead_id}">` +
      (messages || '<div class="msg-date">Noch keine Nachrichten.</div>') +
      pending +
      `</div>` +
      `<div class="msg-instruction-bar">` +
      `<input data-chat-instruction="${chat.lead_id}" placeholder="Anweisung für Regenerate ('weniger pushy', 'mit Case Study', …)">` +
      `<button class="btn btn-sm" data-chat-generate="${chat.lead_id}">Regenerieren</button>` +
      `</div>` +
      `</div>`
    );
  }

  function captureChatRenderState() {
    const scrollState = new Map();
    qsa("[data-chat-stream]").forEach((stream) => {
      const leadId = String(stream.dataset.chatStream || "");
      if (!leadId) return;
      const maxScrollTop = Math.max(0, stream.scrollHeight - stream.clientHeight);
      const scrollTop = Math.min(stream.scrollTop, maxScrollTop);
      const distanceFromBottom = Math.max(0, stream.scrollHeight - stream.clientHeight - scrollTop);
      scrollState.set(leadId, {
        scrollTop,
        distanceFromBottom,
        pinnedToBottom: distanceFromBottom <= 12,
      });
    });
    state.chatScrollState = scrollState;
    return {
      windowScrollY: window.scrollY,
      streams: scrollState,
    };
  }

  function restoreChatRenderState(snapshot) {
    const stateSnapshot = snapshot || {};
    const streams = stateSnapshot.streams || state.chatScrollState || new Map();
    qsa("[data-chat-stream]").forEach((stream) => {
      const leadId = String(stream.dataset.chatStream || "");
      const saved = streams.get(leadId);
      if (!saved) return;
      if (saved.pinnedToBottom) {
        stream.scrollTop = Math.max(
          0,
          stream.scrollHeight - stream.clientHeight - Number(saved.distanceFromBottom || 0)
        );
        return;
      }
      stream.scrollTop = Math.max(0, Number(saved.scrollTop || 0));
    });
    if (typeof stateSnapshot.windowScrollY === "number") {
      window.scrollTo({ top: stateSnapshot.windowScrollY });
    }
  }

  function renderChats() {
    const activeContainer = document.getElementById("active-chats-list");
    const doneContainer = document.getElementById("done-chats-list");
    const doneEmpty = document.getElementById("done-chats-empty");
    const activeCount = document.getElementById("active-chats-count");
    const doneCount = document.getElementById("done-chats-count");
    if (!activeContainer || !doneContainer || !doneEmpty) return;
    const renderState = captureChatRenderState();

    const visibleActive = filteredActiveChats();
    const doneChats = filteredDoneChats();
    if (activeCount) activeCount.textContent = Number(visibleActive.length || 0).toLocaleString("de-DE");
    if (doneCount) doneCount.textContent = Number(doneChats.length || 0).toLocaleString("de-DE");

    activeContainer.innerHTML = visibleActive.length
      ? visibleActive
          .map((chat) => {
            const openClass = state.expandedChats.has(String(chat.lead_id)) ? " open" : "";
            const status = chat.pending_count
              ? "pending"
              : chat.status === "paused"
              ? "paused"
              : chat.status;
            return (
              `<div class="chat-card${openClass}" data-lead-id="${chat.lead_id}" draggable="true" data-chat-card="${chat.lead_id}">` +
              `<div class="chat-row" data-chat-row="${chat.lead_id}">` +
              `<div class="chat-avatar${chat.pending_count ? " has-pending" : ""}">${escHtml(
                initials(chat.name)
              )}</div>` +
              `<div class="chat-center">` +
              `<div class="chat-top-line">` +
              `<span class="chat-name">${escHtml(chat.name || "Lead")}</span>` +
              `<span class="chat-phone">${escHtml(chat.phone || "")}</span>` +
              `<span class="${badgeClass(status)}"><span class="bdot"></span>${escHtml(
                chat.pending_count ? "Pending" : badgeLabel(chat.status)
              )}</span>` +
              `</div>` +
              `<div class="chat-subline">` +
              `<span>via ${escHtml(chat.wa_account || "Unbekannt")}</span>` +
              `<span class="sep">·</span>` +
              `<span>${Number(chat.touchpoints || 0)} Touchpoints</span>` +
              `<span class="sep">·</span>` +
              `<span class="preview">${escHtml(chat.preview_text || "—")}</span>` +
              `</div>` +
              `</div>` +
              `<div class="chat-right-meta"><span style="font-size:11px;color:var(--text-mute);font-family:var(--font-mono)">${escHtml(
                timeAgo(chat.last_activity_at)
              )}</span></div>` +
              `<div class="chat-linkgroup">` +
              `${
                chat.close_url
                  ? `<a class="chat-link" href="${escHtml(chat.close_url)}" target="_blank" rel="noopener">CL</a>`
                  : '<span class="chat-link" style="opacity:.45;pointer-events:none">CL</span>'
              }` +
              `${
                chat.timelines_url
                  ? `<a class="chat-link" href="${escHtml(chat.timelines_url)}" target="_blank" rel="noopener" title="${escHtml(chat.chat_id || "In Timelines öffnen")}">TL</a>`
                  : '<span class="chat-link" style="opacity:.45;pointer-events:none" title="Kein Timelines-Chat">TL</span>'
              }` +
              `<button type="button" class="chat-link chat-hide" title="Nach unten zu Ausgeblendet" data-chat-action="hide" data-lead-id="${chat.lead_id}">Ausbl.</button>` +
              `</div>` +
              `</div>` +
              renderChatDetail(chat) +
              `</div>`
            );
          })
          .join("")
      : '<div class="empty"><div class="empty-icon">…</div>Keine Chats für den aktuellen Filter.</div>';

    doneContainer.innerHTML = doneChats
      .map((chat) => {
        const openClass = state.expandedChats.has(String(chat.lead_id)) ? " open" : "";
        return (
          `<div class="done-card${openClass}" data-done-card="${chat.lead_id}">` +
          `<div class="done-row" data-done-row="${chat.lead_id}">` +
          `<div class="chat-avatar">${escHtml(initials(chat.name))}</div>` +
          `<div class="done-main">` +
          `<div class="done-top">` +
          `<span class="done-name">${escHtml(chat.name || "Lead")}</span>` +
          `<span class="${badgeClass(chat.status)}"><span class="bdot"></span>${escHtml(
            badgeLabel(chat.status)
          )}</span>` +
          `<span class="done-meta">${escHtml(
            `${formatDateTime(chat.last_activity_at)} · via ${chat.wa_account || "Unbekannt"} · ${chat.touchpoints || 0} Nachrichten`
          )}</span>` +
          `</div>` +
          `<div class="done-sub">${escHtml(chat.preview_text || "Keine Vorschau")}</div>` +
          `</div>` +
          `<button class="btn btn-sm btn-ghost" title="Reaktivieren" data-done-action="reactivate" data-lead-id="${chat.lead_id}">` +
          `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"></polyline><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path></svg>` +
          `</button>` +
          `</div>` +
          renderChatDetail(chat) +
          `</div>`
        );
      })
      .join("");
    doneEmpty.hidden = !!doneChats.length;
    restoreChatRenderState(renderState);
  }

  function feedbackType(entry) {
    const action = String(entry.action || "").toLowerCase();
    if (action.includes("note")) return "note";
    if (action.includes("good")) return "good";
    return "flagged";
  }

  function renderFeedback() {
    const total = document.getElementById("qa-fb-total");
    const count = document.getElementById("qa-fb-count");
    const list = document.getElementById("qa-fb-list");
    if (!list || !state.health) return;
    if (total) total.textContent = Number(state.health.feedback.total_entries || 0).toLocaleString("de-DE");
    if (count) count.textContent = `${state.feedback.length} neu`;
    const filtered = state.feedback.filter((entry) => {
      if (state.feedbackFilter === "all") return true;
      return feedbackType(entry) === state.feedbackFilter;
    });
    list.innerHTML = filtered.length
      ? filtered
          .map((entry) => {
            const type = feedbackType(entry);
            const badge =
              type === "note" ? "fb-badge info" : type === "good" ? "fb-badge ok" : "fb-badge err";
            const snippet = entry.new_text || entry.original || "Ohne Text";
            const metaBits = [
              entry.action || "feedback",
              formatDateTime(entry.created_at),
            ];
            if (entry.context && entry.context.feedback_type) metaBits.unshift(entry.context.feedback_type);
            return (
              `<div class="fb-row ${type}">` +
              `<span class="${badge}"><span class="bdot"></span>${escHtml(type)}</span>` +
              `<div class="fb-body">` +
              `<div class="fb-snippet">${escHtml(snippet)}</div>` +
              `<div class="fb-meta">${escHtml(metaBits.join(" · "))}</div>` +
              `</div>` +
              `</div>`
            );
          })
          .join("")
      : '<div class="empty"><div class="empty-icon">✓</div>Kein Feedback für diesen Filter.</div>';
  }

  function renderHealthRows(rows) {
    const container = document.getElementById("qa-results");
    if (!container) return;
    const iconOk =
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>';
    const iconWarn =
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>';
    const iconErr =
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line></svg>';
    container.innerHTML = rows
      .map((row) => {
        const icon = row.status === "ok" ? iconOk : row.status === "warn" ? iconWarn : iconErr;
        return (
          `<div class="qa-row ${escHtml(row.status || "ok")}">` +
          `<div class="qa-icon">${icon}</div>` +
          `<div class="qa-main"><div class="qa-name">${escHtml(row.label || row.key || "Check")}</div><div class="qa-sub">${escHtml(
            row.sub || "—"
          )}</div></div>` +
          `<div class="qa-metric">${escHtml(row.metric || row.status || "ok")}</div>` +
          `</div>`
        );
      })
      .join("");
  }

  function renderHealth() {
    if (!state.health) return;
    const okCount = document.getElementById("qa-ok-count");
    const sentToday = document.getElementById("qa-sent-today");
    const pending = document.getElementById("qa-pending");
    const failed = document.getElementById("qa-failed");
    const lastRun = document.getElementById("qa-last-run");
    if (okCount) {
      okCount.innerHTML = `${state.health.ok_count}<span class="kpi-unit"> / ${state.health.total_checks}</span>`;
    }
    if (sentToday) sentToday.textContent = Number(state.health.messages.sent_today || 0).toLocaleString("de-DE");
    if (pending) pending.textContent = Number(state.health.messages.pending || 0).toLocaleString("de-DE");
    if (failed) failed.textContent = Number(state.health.messages.failed || 0).toLocaleString("de-DE");
    if (lastRun) lastRun.textContent = `zuletzt: ${formatDateTime(state.health.last_run)}`;
    renderHealthRows(state.health.rows || []);
    renderFeedback();
    renderSettingsSystem();
  }

  function renderArchive() {
    const empty = document.getElementById("archive-empty");
    const list = document.getElementById("archive-list");
    if (!empty || !list) return;
    if (!state.archived.length) {
      empty.hidden = false;
      list.hidden = true;
      list.innerHTML = "";
      return;
    }
    empty.hidden = true;
    list.hidden = false;
    list.innerHTML = state.archived
      .map((item) => {
        return (
          `<div class="done-row" data-archive-lead="${item.lead_id}">` +
          `<div class="chat-avatar">${escHtml(initials(item.name))}</div>` +
          `<div class="done-main">` +
          `<div class="done-top"><span class="done-name">${escHtml(item.name || "Lead")}</span>` +
          `<span class="done-meta">${escHtml(
            `${item.phone || ""} · ${item.email || ""} · ${item.touchpoints || 0} Touchpoints`
          )}</span></div>` +
          `<div class="done-sub">${escHtml(item.archived_at ? `Archiviert: ${formatDateTime(item.archived_at)}` : "Archiviert")}</div>` +
          `</div>` +
          `<button class="btn btn-sm btn-ghost" data-archive-action="restore" data-lead-id="${item.lead_id}">Wiederherstellen</button>` +
          `</div>`
        );
      })
      .join("");
  }

  function resourceKindClass(kind) {
    const normalized = String(kind || "other").toLowerCase();
    if (["vsl", "youtube", "training", "notion", "other"].includes(normalized)) return normalized;
    return "other";
  }

  function renderResources() {
    const grid = document.getElementById("resources-grid");
    if (!grid) return;
    if (!state.resources.length) {
      grid.innerHTML = '<div class="empty"><div class="empty-icon">…</div>Noch keine Ressourcen.</div>';
      return;
    }
    grid.innerHTML = state.resources
      .map((resource) => {
        return (
          `<div class="res-card">` +
          `<div class="res-card-head">` +
          `<div class="res-title">${escHtml(resource.title || "Ressource")}</div>` +
          `<span class="kind-pill kind-${escHtml(resourceKindClass(resource.kind))}">${escHtml(
            String(resource.kind || "other").toUpperCase()
          )}</span>` +
          `</div>` +
          `<div class="res-url">${escHtml(resource.url || "")}</div>` +
          `<div class="res-sum">${escHtml(resource.summary || "Keine Zusammenfassung.")}</div>` +
          `<div class="res-tags">${(resource.tags || [])
            .map((tag) => `<span class="res-tag">${escHtml(tag)}</span>`)
            .join("")}</div>` +
          `</div>`
        );
      })
      .join("");
  }

  function renderImportOptions() {
    const select = document.getElementById("import-sender-select");
    if (!select) return;
    const activeAccounts = state.accounts.filter((account) => account.status === "active");
    select.innerHTML = activeAccounts
      .map(
        (account) =>
          `<option value="${escHtml(account.email)}">${escHtml(account.name || account.email)} · ${escHtml(
            account.phone || ""
          )}</option>`
      )
      .join("");
  }

  function renderReplyRateCard() {
    const card =
      qs('[data-reply-rate-card="accounts"]') ||
      qsa("#page-production .card").find((item) => {
        const title = qs(".card-title", item);
        return title && title.textContent && title.textContent.toLowerCase().includes("reply rate");
      });
    if (!card) return;
    card.setAttribute("data-reply-rate-card", "accounts");
    const title = qs(".card-title", card);
    const body = document.getElementById("settings-reply-rate-card-body") || qs(".card-body", card);
    if (!body) return;
    if (title) title.textContent = "Reply Rate · Accounts";

    const rows = mergedAccountReplyRows();
    const accountsWith7d = rows.filter((row) => Number(row.leads_contacted_7d || 0) > 0).length;
    const accountsWith30d = rows.filter((row) => Number(row.leads_contacted_30d || 0) > 0).length;
    const previousScroller = document.getElementById("settings-reply-rate-scroll");
    const previousScrollTop = previousScroller ? previousScroller.scrollTop : 0;

    body.innerHTML =
      '<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px">' +
      `<div style="font-size:12px;color:var(--text-mute)">Sortiert nach höchster Reply Rate · ${accountsWith7d} mit 7d-Daten · ${accountsWith30d} mit 30d-Daten</div>` +
      '<div style="display:grid;grid-template-columns:92px 92px;gap:12px;font-family:var(--font-mono);font-size:10px;color:var(--text-faint);text-transform:uppercase;letter-spacing:0.08em"><span style="text-align:right">7d</span><span style="text-align:right">30d</span></div>' +
      "</div>" +
      (rows.length
        ? '<div id="settings-reply-rate-scroll" style="display:flex;flex-direction:column;max-height:340px;overflow:auto;padding-right:4px">' +
          rows
            .map((row) => {
              const meta = row.phone || row.sender_email || "";
              return (
                '<div style="display:grid;grid-template-columns:minmax(0,1fr) 92px 92px;gap:12px;align-items:center;padding:10px 0;border-top:1px solid var(--line)">' +
                '<div style="min-width:0">' +
                `<div style="font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${escHtml(row.sender || row.sender_email || "Account")}</div>` +
                `<div style="font-size:11px;color:var(--text-mute);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${escHtml(meta)}</div>` +
                "</div>" +
                replyRateCell(
                  row.reply_rate_7d,
                  row.leads_replied_7d,
                  row.leads_contacted_7d,
                  row.reply_rate_total,
                  row.leads_replied_total,
                  row.leads_contacted_total
                ) +
                replyRateCell(
                  row.reply_rate_30d,
                  row.leads_replied_30d,
                  row.leads_contacted_30d,
                  row.reply_rate_total,
                  row.leads_replied_total,
                  row.leads_contacted_total
                ) +
                "</div>"
              );
            })
            .join("") +
          "</div>"
        : '<div class="empty"><div class="empty-icon">%</div>Noch keine Reply-Rate-Daten.</div>');
    const nextScroller = document.getElementById("settings-reply-rate-scroll");
    if (nextScroller) {
      nextScroller.scrollTop = previousScrollTop;
    }
  }

  function analyticsWindowLabel(value) {
    if (value === "7d") return "7 Tage";
    if (value === "30d") return "30 Tage";
    if (value === "total") return "Gesamt";
    return value || "30d";
  }

  function rateMarkup(value) {
    if (value == null) return '—<span class="unit">%</span>';
    return `${Number(value)}<span class="unit">%</span>`;
  }

  function toneForRate(value) {
    if (value == null) return "var(--text)";
    if (value >= 60) return "var(--ok)";
    if (value >= 25) return "var(--info)";
    if (value >= 15) return "var(--warn)";
    return "var(--err)";
  }

  function renderAnalytics() {
    const empty = document.getElementById("analytics-empty");
    const content = document.getElementById("analytics-content");
    const summary = state.analytics && state.analytics.summary ? state.analytics.summary : null;
    qsa("[data-analytics-window]").forEach((button) => {
      button.classList.toggle("active", (button.dataset.analyticsWindow || "") === String(state.analyticsWindow || "30d"));
    });
    if (!summary && empty && content && state.errors.analytics) {
      empty.hidden = false;
      content.hidden = true;
      empty.innerHTML =
        `<div class="empty-icon">!</div>` +
        `Analytics konnten gerade nicht geladen werden: ${escHtml(state.errors.analytics)}`;
      return;
    }
    if (!summary || !empty || !content) return;

    const directCount = Number(summary.direct_booked || 0);
    const indirectCount = Number(summary.indirect_booked || 0);
    const totalBooked = Number(summary.total_booked || 0);
    const contacted = Number(summary.contacted_leads || 0);
    const replied = Number(summary.replied_leads || 0);
    const replyRate = summary.reply_rate == null ? null : Number(summary.reply_rate);

    const directNode = document.getElementById("analytics-direct-booked");
    const indirectNode = document.getElementById("analytics-indirect-booked");
    const totalNode = document.getElementById("analytics-total-booked");
    const replyRateNode = document.getElementById("analytics-reply-rate");
    const directDelta = document.getElementById("analytics-direct-delta");
    const indirectDelta = document.getElementById("analytics-indirect-delta");
    const totalDelta = document.getElementById("analytics-total-delta");
    const replyDelta = document.getElementById("analytics-reply-delta");
    const meta = document.getElementById("analytics-meta");
    const mixSub = document.getElementById("analytics-mix-sub");
    const mixCards = document.getElementById("analytics-mix-cards");
    const notes = document.getElementById("analytics-definition-notes");
    const setters = document.getElementById("analytics-direct-by-setter");
    const browserChannels = document.getElementById("analytics-browser-channels");
    const table = document.getElementById("analytics-per-account");
    const browserChannelRows = Array.isArray(state.analytics.browser_channels) ? state.analytics.browser_channels : [];

    const hasAnyData =
      totalBooked > 0 ||
      contacted > 0 ||
      replied > 0 ||
      ((state.analytics.per_account || []).length > 0) ||
      ((state.analytics.direct_by_setter || []).length > 0) ||
      browserChannelRows.some(
        (row) =>
          Number(row.contacted || 0) > 0 ||
          Number(row.continued || 0) > 0 ||
          Number(row.booked || 0) > 0 ||
          Number(row.booking_phase || 0) > 0
      );

    empty.hidden = hasAnyData;
    content.hidden = !hasAnyData;
    if (!hasAnyData) {
      empty.innerHTML =
        `<div class="empty-icon">∅</div>` +
        `Keine Analytics-Daten für ${escHtml(analyticsWindowLabel(state.analytics.window || state.analyticsWindow))}.`;
      return;
    }

    if (directNode) directNode.textContent = Number(directCount).toLocaleString("de-DE");
    if (indirectNode) indirectNode.textContent = Number(indirectCount).toLocaleString("de-DE");
    if (totalNode) totalNode.textContent = Number(totalBooked).toLocaleString("de-DE");
    if (replyRateNode) {
      replyRateNode.innerHTML = rateMarkup(replyRate);
      replyRateNode.style.color = toneForRate(replyRate);
    }
    if (directDelta) {
      directDelta.innerHTML = `<span>${Number(directCount).toLocaleString("de-DE")} eindeutige Direktbuchungen</span>`;
    }
    if (indirectDelta) {
      indirectDelta.innerHTML = `<span>${Number(indirectCount).toLocaleString("de-DE")} heuristisch erkannte Handoff-Buchungen</span>`;
    }
    if (totalDelta) {
      totalDelta.innerHTML = `<span>${Number(contacted).toLocaleString("de-DE")} kontaktiert · ${Number(replied).toLocaleString("de-DE")} Replies</span>`;
    }
    if (replyDelta) {
      replyDelta.innerHTML = `<span>${escHtml(analyticsWindowLabel(state.analytics.window || state.analyticsWindow))} · ${Number(replied).toLocaleString("de-DE")}/${Number(contacted).toLocaleString("de-DE")}</span>`;
    }
    if (meta) {
      meta.innerHTML =
        `<span>Fenster: ${escHtml(analyticsWindowLabel(state.analytics.window || state.analyticsWindow))}</span>` +
        `<span>Attribution: erster Outbound-Account</span>` +
        `<span>Kontaktiert: ${Number(contacted).toLocaleString("de-DE")}</span>` +
        `<span>Replies: ${Number(replied).toLocaleString("de-DE")}</span>`;
    }
    if (mixSub) {
      mixSub.textContent =
        totalBooked > 0
          ? `${Math.round((directCount / Math.max(1, totalBooked)) * 100)}% direkt · ${Math.round((indirectCount / Math.max(1, totalBooked)) * 100)}% indirekt`
          : "Direkt vs. indirekt";
    }
    if (mixCards) {
      const directShare = totalBooked > 0 ? Math.round((directCount / totalBooked) * 100) : 0;
      const indirectShare = totalBooked > 0 ? Math.round((indirectCount / totalBooked) * 100) : 0;
      mixCards.innerHTML =
        `<div class="analytics-mix-block">` +
        `<div class="analytics-mix-label">Direkt</div>` +
        `<div class="analytics-mix-value">${directShare}%</div>` +
        `<div class="analytics-meta"><span>${Number(directCount).toLocaleString("de-DE")} Leads</span></div>` +
        `</div>` +
        `<div class="analytics-mix-block">` +
        `<div class="analytics-mix-label">Indirekt</div>` +
        `<div class="analytics-mix-value">${indirectShare}%</div>` +
        `<div class="analytics-meta"><span>${Number(indirectCount).toLocaleString("de-DE")} Leads</span></div>` +
        `</div>`;
    }
    if (notes) {
      const noteItems = Array.isArray(state.analytics.definition_notes) ? state.analytics.definition_notes : [];
      notes.innerHTML = noteItems.length
        ? noteItems.map((note) => `<div class="analytics-note">${escHtml(note)}</div>`).join("")
        : '<div class="analytics-note">Keine Definitionen hinterlegt.</div>';
    }
    if (setters) {
      const setterRows = Array.isArray(state.analytics.direct_by_setter) ? state.analytics.direct_by_setter : [];
      setters.innerHTML = setterRows.length
        ? setterRows
            .map(
              (row) =>
                `<div class="sys-row">` +
                `<span>${escHtml(row.setter || row.setter_email || "Setter")}</span>` +
                `<span class="sys-val">${Number(row.direct_booked || 0).toLocaleString("de-DE")}</span>` +
                `</div>`
            )
            .join("")
        : '<div class="empty"><div class="empty-icon">∅</div>Keine direkten Buchungen im Fenster.</div>';
    }
    if (browserChannels) {
      browserChannels.innerHTML = browserChannelRows.length
        ? `<div class="analytics-channel-list">` +
          browserChannelRows
            .map((row) => {
              const continueRate = row.continue_rate == null ? "—" : `${Number(row.continue_rate)}%`;
              return (
                `<div class="analytics-channel">` +
                `<div class="analytics-channel-head">` +
                `<div class="analytics-channel-title">${escHtml(row.label || row.platform || "Browser")}</div>` +
                `<div class="analytics-channel-rate">Weiter: ${escHtml(continueRate)}</div>` +
                `</div>` +
                `<div class="analytics-channel-stats">` +
                `<div class="analytics-channel-stat"><b>${Number(row.contacted || 0).toLocaleString("de-DE")}</b><span>Angeschrieben</span></div>` +
                `<div class="analytics-channel-stat"><b>${Number(row.continued || 0).toLocaleString("de-DE")}</b><span>Weitergeschrieben</span></div>` +
                `<div class="analytics-channel-stat"><b>${Number(row.booked || 0).toLocaleString("de-DE")}</b><span>Gebucht</span></div>` +
                `<div class="analytics-channel-stat"><b>${Number(row.booking_phase || 0).toLocaleString("de-DE")}</b><span>Terminphase</span></div>` +
                `</div>` +
                `</div>`
              );
            })
            .join("") +
          `</div>`
        : '<div class="empty"><div class="empty-icon">∅</div>Keine Browser-Daten im Fenster.</div>';
    }
    if (table) {
      const rows = Array.isArray(state.analytics.per_account) ? state.analytics.per_account : [];
      table.innerHTML = rows.length
        ? rows
            .map((row) => {
              const name = row.sender || row.sender_email || "Account";
              const email = row.sender_email || "";
              return (
                `<tr>` +
                `<td><strong style="color:var(--text)">${escHtml(name)}</strong><span class="sub">${escHtml(email)}</span></td>` +
                `<td class="num">${Number(row.contacted_leads || 0).toLocaleString("de-DE")}</td>` +
                `<td class="num">${Number(row.replied_leads || 0).toLocaleString("de-DE")}</td>` +
                `<td class="num" style="color:${toneForRate(row.reply_rate == null ? null : Number(row.reply_rate))}">${row.reply_rate == null ? "—" : `${Number(row.reply_rate)}%`}</td>` +
                `<td class="num">${Number(row.direct_booked || 0).toLocaleString("de-DE")}</td>` +
                `<td class="num">${Number(row.indirect_booked || 0).toLocaleString("de-DE")}</td>` +
                `<td class="num" style="color:${toneForRate(row.booking_rate_contacted == null ? null : Number(row.booking_rate_contacted))}">${row.booking_rate_contacted == null ? "—" : `${Number(row.booking_rate_contacted)}%`}</td>` +
                `<td class="num" style="color:${toneForRate(row.booking_rate_replied == null ? null : Number(row.booking_rate_replied))}">${row.booking_rate_replied == null ? "—" : `${Number(row.booking_rate_replied)}%`}</td>` +
                `</tr>`
              );
            })
            .join("")
        : '<tr><td colspan="8" style="padding:24px;text-align:center;color:var(--text-mute)">Keine Account-Daten im gewählten Fenster.</td></tr>';
    }
  }

  function renderSettingsSystem() {
    const container = document.getElementById("settings-system-list");
    if (!container || !state.health) return;
    container.innerHTML = (state.health.rows || [])
      .slice(0, 6)
      .map(
        (row) =>
          `<div class="sys-row"><span>${escHtml(row.label || row.key || "System")}</span><span class="${
            row.status === "ok" ? "badge badge-ok" : row.status === "warn" ? "badge badge-warn" : "badge badge-err"
          }"><span class="bdot"></span>${escHtml(row.metric || row.status || "ok")}</span></div>`
      )
      .join("");
  }

  function updateOutboundSlider(pct) {
    const fill = document.getElementById("settings-outbound-fill");
    const handle = document.getElementById("settings-outbound-handle");
    const value = document.getElementById("settings-outbound-value");
    if (fill) fill.style.width = `${pct}%`;
    if (handle) handle.style.left = `${pct}%`;
    if (value) value.textContent = `${pct}%`;
    const info = document.getElementById("settings-outbound-info");
    const activeAccounts = state.accounts.filter((account) => {
      const enabled = new Set((state.settings && state.settings.enabled_accounts) || []);
      return (
        account.status === "active" &&
        (!enabled.size || enabled.has(account.email))
      );
    });
    const totalRemaining = activeAccounts.reduce(
      (sum, account) => sum + Math.max(0, Number(account.remaining || 0)),
      0
    );
    const effective = pct > 0 ? Math.min(totalRemaining, Math.max(1, Math.round((totalRemaining * pct) / 100))) : 0;
    if (info) {
      info.textContent = `≈ ${effective} neue Chats / Tag über ${activeAccounts.length} aktive Accounts`;
    }
  }

  function renderSettingsAccounts() {
    const container = document.getElementById("settings-accounts-list");
    if (!container || !state.settings) return;
    const enabled = new Set(state.settings.enabled_accounts || []);
    const allEnabled = enabled.size === 0;
    container.innerHTML = state.accounts
      .map((account) => {
        const isEnabled = account.status === "active" && (allEnabled || enabled.has(account.email));
        const statusClass = account.status === "active" ? "on" : "";
        return (
          `<div class="acct-row" data-settings-account="${escHtml(account.email)}">` +
          `<div class="acct-avatar">${escHtml(initials(account.name || account.email))}</div>` +
          `<div class="acct-meta">` +
          `<div class="acct-name">${escHtml(account.name || account.email)}</div>` +
          `<div class="acct-sub">${escHtml(
            `${account.phone || ""} · ${account.status === "active" ? "connected" : "disconnected"}`
          )}</div>` +
          `</div>` +
          `<div class="acct-bar-wrap"><div class="acct-bar ${account.remaining <= 0 ? "err" : account.remaining <= 3 ? "warn" : ""}" style="width:${Math.min(
            100,
            Math.round(
              ((Number(account.limit || 0) - Number(account.remaining || 0)) /
                Math.max(1, Number(account.limit || 0))) *
                100
            )
          )}%"></div></div>` +
          `<div class="acct-stat"><div class="acct-stat-val">${Math.max(
            0,
            Number(account.limit || 0) - Number(account.remaining || 0)
          )} / ${Math.max(0, Number(account.limit || 0))}</div><div class="acct-stat-label">heute</div></div>` +
          `<div class="switch ${isEnabled && statusClass ? "on" : ""}" data-settings-account-toggle="${escHtml(
            account.email
          )}"></div>` +
          `</div>`
        );
      })
      .join("");
  }

  function ensureTimelineReconnectCard() {
    const accountsList = document.getElementById("settings-accounts-list");
    const accountsCard = accountsList && accountsList.closest(".card");
    if (!accountsCard || document.getElementById("settings-timeline-reconnect-card")) return;
    const card = document.createElement("div");
    card.className = "card";
    card.id = "settings-timeline-reconnect-card";
    card.innerHTML =
      `<div class="card-head">` +
      `<div><div class="card-title">WhatsApp Reconnect Setup</div>` +
      `<div class="card-sub">Timelines QR direkt aus dem Setter ziehen. QR nur explizit generieren.</div></div>` +
      `<button class="btn btn-sm btn-ghost" data-timeline-refresh>Aktualisieren</button>` +
      `</div>` +
      `<div class="card-body" id="settings-timeline-reconnect-body"></div>`;
    accountsCard.insertAdjacentElement("afterend", card);
  }

  function renderTimelineReconnectSettings() {
    ensureTimelineReconnectCard();
    const body = document.getElementById("settings-timeline-reconnect-body");
    if (!body) return;
    const data = state.timelineReconnect || {};
    const accounts = Array.isArray(data.accounts) ? data.accounts : [];
    const disconnected = accounts.filter((account) => account.status !== "active");
    const qr = state.timelineQr || null;
    const configHint = data.configured
      ? `<span class="badge badge-ok"><span class="bdot"></span>Partner API bereit</span>`
      : `<span class="badge badge-warn"><span class="bdot"></span>Partner API fehlt</span>`;
    body.innerHTML =
      `<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px">` +
      `<div style="font-size:12px;color:var(--text-mute);font-family:var(--font-mono)">` +
      `${accounts.length} Timelines User · ${disconnected.length} reconnect nötig` +
      `</div>${configHint}</div>` +
      (!data.configured
        ? `<div class="empty" style="margin-bottom:12px"><div class="empty-icon">⚙</div>Setze TIMELINES_PARTNER_ID, TIMELINES_PARTNER_JWT_SECRET und TIMELINES_PARTNER_WORKSPACE_ID in der Server-.env, dann erscheinen QR-Buttons.</div>`
        : "") +
      (qr && qr.qr_link_embed
        ? `<div style="border:1px solid var(--border);border-radius:14px;overflow:hidden;margin-bottom:12px;background:#fff">` +
          `<iframe src="${escHtml(qr.qr_link_embed)}" title="Timelines QR" style="width:100%;height:360px;border:0;background:#fff"></iframe>` +
          `</div>` +
          `<div style="display:flex;gap:8px;align-items:center;margin-bottom:14px">` +
          `<a class="btn btn-sm btn-ghost" href="${escHtml(qr.qr_link || qr.qr_link_embed)}" target="_blank" rel="noopener">QR extern öffnen</a>` +
          `<span style="font-size:12px;color:var(--text-mute)">für ${escHtml(qr.email || "")} · gültig bis ${escHtml(qr.expires_at || "—")}</span>` +
          `</div>`
        : "") +
      `<div style="display:flex;flex-direction:column;gap:8px">` +
      accounts
        .map((account) => {
          const active = account.status === "active";
          const buttonLabel = active ? "QR erzwingen" : "QR erzeugen";
          const buttonClass = active ? "btn-ghost" : "btn-accent";
          return (
            `<div class="acct-row" data-timeline-account="${escHtml(account.email)}">` +
            `<div class="acct-avatar">${escHtml(initials(account.display_name || account.email))}</div>` +
            `<div class="acct-meta">` +
            `<div class="acct-name">${escHtml(account.display_name || account.email)} · ${escHtml(account.email || "")}</div>` +
            `<div class="acct-sub">${escHtml(account.phone || "keine Nummer")} · ${escHtml(account.status || "unknown")} · user ${escHtml(account.user_id || "—")}</div>` +
            `</div>` +
            `<div style="min-width:132px;text-align:right">` +
            `<button class="btn btn-sm ${buttonClass}" data-timeline-qr="${escHtml(account.email || "")}" data-timeline-active="${active ? "1" : "0"}" ${account.can_generate_qr ? "" : "disabled"}>${buttonLabel}</button>` +
            `</div>` +
            `</div>`
          );
        })
        .join("") +
      `</div>`;
  }

  function ensureWarmupGroupCard() {
    const reconnectCard = document.getElementById("settings-timeline-reconnect-card");
    if (!reconnectCard || document.getElementById("settings-warmup-group-card")) return;
    const card = document.createElement("div");
    card.className = "card";
    card.id = "settings-warmup-group-card";
    card.innerHTML =
      `<div class="card-head"><div><div class="card-title">Interne WhatsApp Gruppe</div>` +
      `<div class="card-sub">Niedrigfrequenter Account-Check in deiner eigenen Gruppe.</div></div>` +
      `<div class="switch" id="settings-warmup-group-toggle"></div></div>` +
      `<div class="card-body">` +
      `<div class="field"><label class="field-label">GROUP JID empfohlen</label><input class="input" id="settings-warmup-group-jid" placeholder="1203...@g.us"></div>` +
      `<div class="field"><label class="field-label">ODER CHAT NAME</label><input class="input" id="settings-warmup-group-name" placeholder="WhatsApp Setter Accounts"></div>` +
      `<div style="display:flex;gap:10px;align-items:end">` +
      `<div class="field" style="flex:1"><label class="field-label">MAX / ACCOUNT / TAG</label><input class="input" id="settings-warmup-group-max" type="number" min="0" max="5" value="1"></div>` +
      `<button class="btn btn-accent" data-warmup-group-ping>Test-Ping senden</button>` +
      `</div>` +
      `<div id="settings-warmup-group-status" style="font-size:12px;color:var(--text-mute);font-family:var(--font-mono);margin-top:10px"></div>` +
      `</div>`;
    reconnectCard.insertAdjacentElement("afterend", card);
  }

  function renderWarmupGroupSettings() {
    ensureWarmupGroupCard();
    const group = state.warmupGroup || {};
    const toggle = document.getElementById("settings-warmup-group-toggle");
    const jidInput = document.getElementById("settings-warmup-group-jid");
    const nameInput = document.getElementById("settings-warmup-group-name");
    const maxInput = document.getElementById("settings-warmup-group-max");
    const status = document.getElementById("settings-warmup-group-status");
    if (toggle) toggle.classList.toggle("on", !!group.enabled);
    if (jidInput && document.activeElement !== jidInput) jidInput.value = group.jid || "";
    if (nameInput && document.activeElement !== nameInput) nameInput.value = group.chat_name || "";
    if (maxInput && document.activeElement !== maxInput) maxInput.value = String(group.max_daily_per_account ?? 1);
    if (status) {
      const sentCount = Object.keys(group.last_sent_at_by_email || {}).length;
      status.textContent = `${group.configured ? "bereit" : "nicht konfiguriert"} · ${sentCount} Accounts mit letztem Ping gespeichert`;
    }
  }

  function ensureAutoSmartViewControls() {
    const smartViewInput = document.getElementById("settings-smart-view-id");
    const settingsBody = smartViewInput && smartViewInput.closest(".card-body");
    if (!settingsBody || document.getElementById("settings-auto-smart-block")) return;
    const block = document.createElement("div");
    block.id = "settings-auto-smart-block";
    block.style.marginTop = "18px";
    block.style.paddingTop = "16px";
    block.style.borderTop = "1px solid var(--border)";
    block.innerHTML =
      `<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px">` +
      `<div>` +
      `<div style="font-size:13px;font-weight:600;color:var(--text)">Auto Smart View</div>` +
      `<div style="font-size:11.5px;color:var(--text-mute);margin-top:4px;font-family:var(--font-mono)">1x täglich morgens · projected 30d reply rate</div>` +
      `</div>` +
      `<div class="switch" id="settings-auto-smart-toggle"></div>` +
      `</div>` +
      `<div style="display:grid;grid-template-columns:1fr 120px;gap:10px;align-items:end">` +
      `<div>` +
      `<label style="display:block;font-size:11.5px;color:var(--text-mute);margin-bottom:6px;font-family:var(--font-mono)">Auto Smart View ID</label>` +
      `<input class="input" id="settings-auto-smart-view-id" value="">` +
      `</div>` +
      `<div>` +
      `<label style="display:block;font-size:11.5px;color:var(--text-mute);margin-bottom:6px;font-family:var(--font-mono)">Threshold</label>` +
      `<input class="input" id="settings-auto-reply-rate-threshold" type="number" min="0" max="100" value="30">` +
      `</div>` +
      `</div>` +
      `<div id="settings-auto-smart-summary" style="font-size:11.5px;color:var(--text-mute);margin-top:10px;font-family:var(--font-mono)">Noch kein Lauf.</div>`;
    settingsBody.appendChild(block);
  }

  function renderAutoSmartViewSettings() {
    ensureAutoSmartViewControls();
    if (!state.settings) return;
    const toggle = document.getElementById("settings-auto-smart-toggle");
    const smartViewInput = document.getElementById("settings-auto-smart-view-id");
    const thresholdInput = document.getElementById("settings-auto-reply-rate-threshold");
    const summary = document.getElementById("settings-auto-smart-summary");
    if (toggle) {
      toggle.classList.toggle("on", !!state.settings.auto_smart_view_enabled);
      toggle.setAttribute("aria-checked", state.settings.auto_smart_view_enabled ? "true" : "false");
    }
    if (smartViewInput && document.activeElement !== smartViewInput) {
      smartViewInput.value = state.settings.auto_smart_view_id || "";
    }
    if (thresholdInput && document.activeElement !== thresholdInput) {
      thresholdInput.value = String(
        normalizePercentage(state.settings.auto_reply_rate_threshold, 30)
      );
    }
    if (summary) {
      const lastRun = state.settings.auto_last_run_at
        ? formatDateTime(state.settings.auto_last_run_at)
        : "Noch kein Lauf";
      const lastResult = state.settings.auto_last_result || {};
      const loaded = Number(lastResult.loaded || 0);
      const imported = Number(lastResult.imported || 0);
      const skipped = Object.values(lastResult.skipped || {}).reduce((sum, value) => sum + Number(value || 0), 0);
      const status = lastResult.status || "idle";
      summary.textContent =
        `Letzter Lauf: ${lastRun} · Status: ${status} · geladen: ${loaded} · importiert: ${imported} · skipped: ${skipped}`;
    }
  }

  function renderSettings() {
    if (!state.settings) return;
    const smartViewInput = document.getElementById("settings-smart-view-id");
    if (smartViewInput && document.activeElement !== smartViewInput) {
      smartViewInput.value = state.settings.smart_view_id || "";
    }
    updateOutboundSlider(Number(state.settings.outbound_pct || 0));
    renderSettingsAccounts();
    renderTimelineReconnectSettings();
    renderWarmupGroupSettings();
    renderSettingsSystem();
    renderAutoSmartViewSettings();
  }

  function renderFullQa(result) {
    const rows = Object.entries(result || {})
      .filter(([key]) => key !== "overall")
      .map(([key, value]) => {
        if (!value || typeof value !== "object") {
          return {
            key,
            label: key,
            status: "warn",
            sub: String(value || ""),
            metric: "warn",
          };
        }
        const status =
          value.status ||
          (key === "messages" ? (Number(value.failed || 0) > 0 ? "warn" : "ok") : "ok");
        const sub = Object.entries(value)
          .filter(([field]) => field !== "status")
          .map(([field, fieldValue]) => {
            if (fieldValue && typeof fieldValue === "object") return `${field}: ${JSON.stringify(fieldValue)}`;
            return `${field}: ${fieldValue}`;
          })
          .join(" · ");
        return {
          key,
          label: key.replace(/_/g, " "),
          status,
          sub,
          metric: value.response_ms ? `${value.response_ms}ms` : value.model || value.note || status,
        };
      });
    state.health = {
      ok_count: rows.filter((row) => row.status === "ok").length,
      total_checks: rows.length,
      last_run: new Date().toISOString(),
      rows,
      messages: result.messages || state.health?.messages || { sent_today: 0, pending: 0, failed: 0 },
      feedback: {
        total_entries:
          (result.feedback && result.feedback.total_entries) ||
          (state.health && state.health.feedback && state.health.feedback.total_entries) ||
          state.feedback.length,
      },
    };
    renderHealth();
  }

  async function saveQueueDraft(messageId, text, parts) {
    await fetchJson(`/api/queue/${messageId}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message_text: text,
        message_parts: parts && parts.length ? parts : [text],
      }),
    });
  }

  function splitIntoParts(text) {
    const normalized = String(text || "").trim();
    if (!normalized) return [];
    const explicit = normalized
      .split(/\n+/)
      .map((part) => part.trim())
      .filter(Boolean);
    if (explicit.length > 1) return explicit;
    const sentences = normalized
      .match(/[^.!?]+[.!?]?/g)
      ?.map((part) => part.trim())
      .filter(Boolean);
    if (sentences && sentences.length > 1) {
      const midpoint = Math.ceil(sentences.length / 2);
      return [
        sentences.slice(0, midpoint).join(" ").trim(),
        sentences.slice(midpoint).join(" ").trim(),
      ].filter(Boolean);
    }
    const splitIndex = normalized.lastIndexOf(" ", Math.floor(normalized.length / 2));
    if (splitIndex > 40) {
      return [
        normalized.slice(0, splitIndex).trim(),
        normalized.slice(splitIndex + 1).trim(),
      ].filter(Boolean);
    }
    return [normalized];
  }

  async function handleQueueAction(action, queueId, leadId, text) {
    if (action === "send") {
      const result = await fetchJson(`/api/queue/${queueId}/send-now`, { method: "POST" });
      if (result && String(result.status || "").toLowerCase() === "cancelled") {
        toast("Nachricht wurde vor dem Versand gelöscht", "warn");
      } else {
        toast("Nachricht gesendet", "success");
      }
      return refreshAll({ forceExtended: false });
    }
    if (action === "regenerate") {
      await fetchJson(`/api/chats/${leadId}/generate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ previous_text: text || "" }),
      });
      toast("Nachricht neu generiert", "success");
      return refreshAll({ forceExtended: false });
    }
    if (action === "schedule") {
      const value = window.prompt("Zeitpunkt im Format YYYY-MM-DD HH:MM");
      if (!value) return;
      await fetchJson(`/api/queue/${queueId}/schedule`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ datetime: value }),
      });
      toast("Nachricht neu geplant", "success");
      return refreshAll({ forceExtended: false });
    }
    if (action === "delete") {
      await fetchJson(`/api/queue/${queueId}`, { method: "DELETE" });
      toast("Nachricht gelöscht", "success");
      return refreshAll({ forceExtended: false });
    }
  }

  async function handlePendingAction(action, pendingId, leadId, text) {
    if (action === "split") {
      const parts = splitIntoParts(text);
      if (parts.length < 2) {
        toast("Konnte keinen sinnvollen Split finden", "warn");
        return;
      }
      await saveQueueDraft(pendingId, parts.join("\n"), parts);
      toast("Nachricht gesplittet", "success");
      return refreshAll({ forceExtended: false });
    }
    return handleQueueAction(action === "delete" ? "delete" : action === "regenerate" ? "regenerate" : "send", pendingId, leadId, text);
  }

  async function handleImportLead() {
    const input = document.getElementById("import-lead-input");
    const select = document.getElementById("import-sender-select");
    const button = document.getElementById("import-lead-btn");
    if (!input || !select || !button) return;
    const raw = input.value.trim();
    if (!raw) {
      toast("Bitte eine Close-Lead-ID oder URL einfügen", "warn");
      return;
    }
    const match = raw.match(/lead_[A-Za-z0-9]+/);
    const closeLeadId = match ? match[0] : raw;
    button.disabled = true;
    try {
      const data = await fetchJson("/api/leads/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          close_lead_id: closeLeadId,
          sender_email: select.value || null,
        }),
      });
      if (data.error) {
        toast(data.error, "error");
      } else {
        toast(`Lead importiert: ${data.name || closeLeadId}`, "success");
        input.value = "";
        await refreshAll({ forceExtended: true, forceArchive: true });
      }
    } catch (error) {
      toast(error.message || "Import fehlgeschlagen", "error");
    } finally {
      button.disabled = false;
    }
  }

  async function saveSettings(nextPatch) {
    const next = Object.assign({}, state.settings || {}, nextPatch || {});
    await fetchJson("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        smart_view_id: next.smart_view_id || "",
        outbound_pct: Number(next.outbound_pct || 0),
        enabled_accounts: Array.isArray(next.enabled_accounts) ? next.enabled_accounts : [],
        auto_smart_view_enabled: !!next.auto_smart_view_enabled,
        auto_smart_view_id: next.auto_smart_view_id || "",
        auto_reply_rate_threshold: normalizePercentage(next.auto_reply_rate_threshold, 30),
      }),
    });
    state.settings = next;
    renderSettings();
    toast("Settings gespeichert", "success");
  }

  async function saveWarmupGroup(nextPatch) {
    const next = Object.assign({}, state.warmupGroup || {}, nextPatch || {});
    const saved = await fetchJson("/api/warmup/group", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: !!next.enabled,
        jid: next.jid || "",
        chat_name: next.chat_name || "",
        max_daily_per_account: Number(next.max_daily_per_account ?? 1),
      }),
    });
    state.warmupGroup = saved;
    renderWarmupGroupSettings();
    toast("Gruppen-Setup gespeichert", "success");
  }

  function bindSettingsControls() {
    const smartViewInput = document.getElementById("settings-smart-view-id");
    const slider = document.getElementById("settings-outbound-slider");
    ensureAutoSmartViewControls();
    ensureTimelineReconnectCard();
    ensureWarmupGroupCard();
    const autoToggle = document.getElementById("settings-auto-smart-toggle");
    const autoSmartViewInput = document.getElementById("settings-auto-smart-view-id");
    const autoThresholdInput = document.getElementById("settings-auto-reply-rate-threshold");
    const warmupToggle = document.getElementById("settings-warmup-group-toggle");
    const warmupJidInput = document.getElementById("settings-warmup-group-jid");
    const warmupNameInput = document.getElementById("settings-warmup-group-name");
    const warmupMaxInput = document.getElementById("settings-warmup-group-max");
    if (smartViewInput && !smartViewInput.dataset.bound) {
      smartViewInput.dataset.bound = "1";
      smartViewInput.addEventListener("change", () => {
        saveSettings({ smart_view_id: smartViewInput.value.trim() }).catch((error) =>
          toast(error.message || "Smart View konnte nicht gespeichert werden", "error")
        );
      });
    }
    if (slider && !slider.dataset.bound) {
      slider.dataset.bound = "1";
      const onPointer = (event) => {
        const rect = slider.getBoundingClientRect();
        const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / Math.max(1, rect.width)));
        const pct = Math.round(ratio * 100);
        updateOutboundSlider(pct);
        state.settings = Object.assign({}, state.settings || {}, { outbound_pct: pct });
      };
      slider.addEventListener("pointerdown", (event) => {
        onPointer(event);
        const move = (moveEvent) => onPointer(moveEvent);
        const up = async () => {
          window.removeEventListener("pointermove", move);
          window.removeEventListener("pointerup", up);
          try {
            await saveSettings({ outbound_pct: Number(state.settings?.outbound_pct || 0) });
          } catch (error) {
            toast(error.message || "Kapazität konnte nicht gespeichert werden", "error");
          }
        };
        window.addEventListener("pointermove", move);
        window.addEventListener("pointerup", up, { once: true });
      });
    }
    if (autoToggle && !autoToggle.dataset.bound) {
      autoToggle.dataset.bound = "1";
      autoToggle.addEventListener("click", () => {
        saveSettings({ auto_smart_view_enabled: !state.settings?.auto_smart_view_enabled }).catch((error) =>
          toast(error.message || "Auto Smart View konnte nicht gespeichert werden", "error")
        );
      });
    }
    if (autoSmartViewInput && !autoSmartViewInput.dataset.bound) {
      autoSmartViewInput.dataset.bound = "1";
      autoSmartViewInput.addEventListener("change", () => {
        saveSettings({ auto_smart_view_id: autoSmartViewInput.value.trim() }).catch((error) =>
          toast(error.message || "Auto Smart View ID konnte nicht gespeichert werden", "error")
        );
      });
    }
    if (autoThresholdInput && !autoThresholdInput.dataset.bound) {
      autoThresholdInput.dataset.bound = "1";
      autoThresholdInput.addEventListener("change", () => {
        const nextValue = normalizePercentage(autoThresholdInput.value, 30);
        saveSettings({ auto_reply_rate_threshold: nextValue }).catch((error) =>
          toast(error.message || "Reply-Rate-Threshold konnte nicht gespeichert werden", "error")
        );
      });
    }
    if (warmupToggle && !warmupToggle.dataset.bound) {
      warmupToggle.dataset.bound = "1";
      warmupToggle.addEventListener("click", () => {
        saveWarmupGroup({ enabled: !state.warmupGroup?.enabled }).catch((error) =>
          toast(error.message || "Gruppen-Warmup konnte nicht gespeichert werden", "error")
        );
      });
    }
    if (warmupJidInput && !warmupJidInput.dataset.bound) {
      warmupJidInput.dataset.bound = "1";
      warmupJidInput.addEventListener("change", () => {
        saveWarmupGroup({ jid: warmupJidInput.value.trim() }).catch((error) =>
          toast(error.message || "Group JID konnte nicht gespeichert werden", "error")
        );
      });
    }
    if (warmupNameInput && !warmupNameInput.dataset.bound) {
      warmupNameInput.dataset.bound = "1";
      warmupNameInput.addEventListener("change", () => {
        saveWarmupGroup({ chat_name: warmupNameInput.value.trim() }).catch((error) =>
          toast(error.message || "Chat Name konnte nicht gespeichert werden", "error")
        );
      });
    }
    if (warmupMaxInput && !warmupMaxInput.dataset.bound) {
      warmupMaxInput.dataset.bound = "1";
      warmupMaxInput.addEventListener("change", () => {
        saveWarmupGroup({ max_daily_per_account: Number(warmupMaxInput.value || 1) }).catch((error) =>
          toast(error.message || "Ping-Limit konnte nicht gespeichert werden", "error")
        );
      });
    }
  }

  async function runFullQa() {
    const button = document.getElementById("qa-run-btn");
    if (!button) return;
    const original = button.innerHTML;
    button.disabled = true;
    button.innerHTML = original.replace("Alle Tests starten", "Teste …");
    try {
      const result = await fetchJson("/api/qa", { cache: "no-store" });
      renderFullQa(result);
      toast("QA-Checks aktualisiert", "success");
    } catch (error) {
      toast(error.message || "QA-Check fehlgeschlagen", "error");
    } finally {
      button.disabled = false;
      button.innerHTML = original;
    }
  }

  function bindFeedbackFilters() {
    qsa("[data-fb-filter]").forEach((button) => {
      if (button.dataset.bound) return;
      button.dataset.bound = "1";
      button.addEventListener("click", () => {
        state.feedbackFilter = button.dataset.fbFilter || "all";
        qsa("[data-fb-filter]").forEach((item) =>
          item.classList.toggle("active", item === button)
        );
        renderFeedback();
      });
    });
  }

  function bindNavQuerySync() {
    qsa(".nav-item[data-page]").forEach((button) => {
      if (button.dataset.queryBound) return;
      button.dataset.queryBound = "1";
      button.addEventListener("click", () => {
        const page = button.dataset.page || "production";
        const url = new URL(window.location.href);
        url.searchParams.set("page", page);
        history.replaceState(null, "", `${url.pathname}${url.search}`);
        if (page === "archive") state.lastArchiveFetchAt = 0;
        if (page === "resources") state.lastResourcesFetchAt = 0;
        refreshAll({ forceExtended: page === "settings", forceArchive: page === "archive", forceResources: page === "resources" });
      });
    });
  }

  function restorePageFromQuery() {
    const params = new URLSearchParams(window.location.search);
    const page = params.get("page");
    if (!page) return;
    const button = qs(`.nav-item[data-page="${page}"]`);
    if (button) {
      button.click();
    }
  }

  function bindSystemControls() {
    const replaceWithClone = (id) => {
      const oldNode = document.getElementById(id);
      if (!oldNode || !oldNode.parentNode) return oldNode;
      const nextNode = oldNode.cloneNode(true);
      oldNode.parentNode.replaceChild(nextNode, oldNode);
      return nextNode;
    };
    const button = replaceWithClone("system-toggle-btn");
    const menuButton = replaceWithClone("system-menu-btn");
    const menu = document.getElementById("system-menu");
    if (button && !button.dataset.bound) {
      button.dataset.bound = "1";
      button.addEventListener("click", async () => {
        try {
          const endpoint = state.stats && state.stats.paused ? "/api/system/resume" : "/api/system/pause";
          const options =
            endpoint === "/api/system/pause"
              ? {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ hours: 1 }),
                }
              : { method: "POST" };
          await fetchJson(endpoint, options);
          await refreshAll({ forceExtended: false });
        } catch (error) {
          toast(error.message || "Systemstatus konnte nicht geändert werden", "error");
        }
      });
    }
    if (menuButton && menu && !menuButton.dataset.bound) {
      menuButton.dataset.bound = "1";
      const closeMenu = () => {
        menu.hidden = true;
        menuButton.setAttribute("aria-expanded", "false");
      };
      menuButton.addEventListener("click", (event) => {
        event.stopPropagation();
        const next = !menu.hidden;
        menu.hidden = next;
        menuButton.setAttribute("aria-expanded", String(!next));
      });
      document.addEventListener("click", (event) => {
        if (!menu.hidden && !menu.contains(event.target) && event.target !== menuButton) {
          closeMenu();
        }
      });
      qsa(".menu-item", menu).forEach((item) => {
        item.addEventListener("click", async () => {
          closeMenu();
          const action = item.dataset.action;
          try {
            if (action === "pause-60") {
              await fetchJson("/api/system/pause", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ hours: 1 }),
              });
              toast("System für 60 Minuten pausiert", "success");
              return refreshAll({});
            }
            if (action === "quiet-hours") {
              await fetchJson("/api/system/pause", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ until_morning: true }),
              });
              toast("System bis morgen früh pausiert", "success");
              return refreshAll({});
            }
            toast("Diese Aktion ist noch nicht verdrahtet", "warn");
          } catch (error) {
            toast(error.message || "Aktion fehlgeschlagen", "error");
          }
        });
      });
    }
  }

  function bindThemePersistence() {
    const menuThemeItem = qs('#user-menu [data-action="theme"]');
    if (menuThemeItem && !menuThemeItem.dataset.bound) {
      menuThemeItem.dataset.bound = "1";
      menuThemeItem.addEventListener("click", () => {
        setTimeout(() => {
          localStorage.setItem(
            "setter-theme",
            document.documentElement.getAttribute("data-theme") || "dark"
          );
        }, 0);
      });
    }
  }

  function bindStaticControls() {
    bindNavQuerySync();
    bindSystemControls();
    bindThemePersistence();
    bindFeedbackFilters();
    const importButton = document.getElementById("import-lead-btn");
    if (importButton && !importButton.dataset.bound) {
      importButton.dataset.bound = "1";
      importButton.addEventListener("click", handleImportLead);
    }
    let qaButton = document.getElementById("qa-run-btn");
    if (qaButton && qaButton.parentNode && !qaButton.dataset.liveClone) {
      const nextQaButton = qaButton.cloneNode(true);
      nextQaButton.dataset.liveClone = "1";
      qaButton.parentNode.replaceChild(nextQaButton, qaButton);
      qaButton = nextQaButton;
    }
    if (qaButton && !qaButton.dataset.bound) {
      qaButton.dataset.bound = "1";
      qaButton.addEventListener("click", runFullQa);
    }
    const queueRegenerateAll = qs('[data-section="queue"] .section-tools .btn');
    if (queueRegenerateAll && !queueRegenerateAll.dataset.bound) {
      queueRegenerateAll.dataset.bound = "1";
      queueRegenerateAll.addEventListener("click", async () => {
        if (!state.queue.length) return;
        if (!window.confirm("Alle sichtbaren Queue-Nachrichten neu generieren?")) return;
        for (const item of state.queue) {
          await fetchJson(`/api/chats/${item.lead_id}/generate`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ previous_text: item.text || "" }),
          });
        }
        toast("Queue neu generiert", "success");
        refreshAll({});
      });
    }
  }

  function bindDelegatedActions() {
    document.addEventListener("click", async (event) => {
      const analyticsWindowButton = event.target.closest("[data-analytics-window]");
      if (analyticsWindowButton) {
        const nextWindow = analyticsWindowButton.dataset.analyticsWindow || "30d";
        if (nextWindow === state.analyticsWindow) return;
        state.analyticsWindow = nextWindow;
        renderAnalytics();
        try {
          await refreshAll({ force: true });
        } catch (error) {
          toast(error.message || "Analytics konnten nicht aktualisiert werden", "error");
        }
        return;
      }

      const filterButton = event.target.closest("[data-chat-filter]");
      if (filterButton) {
        state.currentFilter = filterButton.dataset.chatFilter || "all";
        renderChats();
        return;
      }

      const queueButton = event.target.closest("[data-queue-action]");
      if (queueButton) {
        const queueItem = queueButton.closest("[data-queue-id]");
        if (!queueItem) return;
        const queueId = Number(queueItem.dataset.queueId);
        const leadId = Number(queueItem.dataset.leadId);
        const text = qs("[data-queue-edit='text']", queueItem)?.textContent || "";
        queueButton.disabled = true;
        try {
          await handleQueueAction(queueButton.dataset.queueAction, queueId, leadId, text);
        } catch (error) {
          toast(error.message || "Queue-Aktion fehlgeschlagen", "error");
        } finally {
          queueButton.disabled = false;
        }
        return;
      }

      const row = event.target.closest("[data-chat-row]");
      if (row && !event.target.closest(".chat-link") && !event.target.closest("button")) {
        const leadId = String(row.dataset.chatRow);
        if (state.expandedChats.has(leadId)) state.expandedChats.delete(leadId);
        else state.expandedChats.add(leadId);
        renderChats();
        return;
      }

      const doneRow = event.target.closest("[data-done-row]");
      if (doneRow && !event.target.closest("button")) {
        const leadId = String(doneRow.dataset.doneRow);
        if (state.expandedChats.has(leadId)) state.expandedChats.delete(leadId);
        else state.expandedChats.add(leadId);
        renderChats();
        return;
      }

      const chatActionButton = event.target.closest("[data-chat-action]");
      if (chatActionButton) {
        const leadId = Number(chatActionButton.dataset.leadId);
        chatActionButton.disabled = true;
        try {
          if (chatActionButton.dataset.chatAction === "hide") {
            await hideLead(leadId);
          } else if (chatActionButton.dataset.chatAction === "archive") {
            await archiveLead(leadId);
          }
        } catch (error) {
          toast(error.message || "Chat-Aktion fehlgeschlagen", "error");
        } finally {
          chatActionButton.disabled = false;
        }
        return;
      }

      const pendingButton = event.target.closest("[data-pending-action]");
      if (pendingButton) {
        const pending = pendingButton.closest("[data-pending-id]");
        if (!pending) return;
        const pendingId = Number(pending.dataset.pendingId);
        const leadId = Number(pending.dataset.leadId);
        const text = qs("[data-pending-edit='text']", pending)?.textContent || "";
        pendingButton.disabled = true;
        try {
          await handlePendingAction(pendingButton.dataset.pendingAction, pendingId, leadId, text);
        } catch (error) {
          toast(error.message || "Aktion fehlgeschlagen", "error");
        } finally {
          pendingButton.disabled = false;
        }
        return;
      }

      const generateButton = event.target.closest("[data-chat-generate]");
      if (generateButton) {
        const leadId = Number(generateButton.dataset.chatGenerate);
        const instruction = qs(`[data-chat-instruction="${leadId}"]`)?.value || "";
        generateButton.disabled = true;
        try {
          await fetchJson(`/api/chats/${leadId}/generate`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ instruction }),
          });
          toast("Nachricht generiert", "success");
          refreshAll({});
        } catch (error) {
          toast(error.message || "Generieren fehlgeschlagen", "error");
        } finally {
          generateButton.disabled = false;
        }
        return;
      }

      const restoreButton = event.target.closest("[data-archive-action='restore']");
      if (restoreButton) {
        const leadId = Number(restoreButton.dataset.leadId);
        restoreButton.disabled = true;
        try {
          await fetchJson(`/api/chats/${leadId}/unarchive`, { method: "POST" });
          toast("Chat wiederhergestellt", "success");
          refreshAll({ forceArchive: true });
        } catch (error) {
          toast(error.message || "Wiederherstellen fehlgeschlagen", "error");
        } finally {
          restoreButton.disabled = false;
        }
        return;
      }

      const doneButton = event.target.closest("[data-done-action='reactivate']");
      if (doneButton) {
        const leadId = Number(doneButton.dataset.leadId);
        doneButton.disabled = true;
        try {
          await fetchJson(`/api/chats/${leadId}/resume`, { method: "POST" });
          await fetchJson(`/api/chats/${leadId}/undone`, { method: "POST" });
          toast("Chat reaktiviert", "success");
          refreshAll({});
        } catch (error) {
          toast(error.message || "Reaktivierung fehlgeschlagen", "error");
        } finally {
          doneButton.disabled = false;
        }
        return;
      }

      const timelineRefresh = event.target.closest("[data-timeline-refresh]");
      if (timelineRefresh) {
        timelineRefresh.disabled = true;
        try {
          state.timelineReconnect = await fetchJson("/api/timelines/reconnect/accounts", { cache: "no-store" });
          renderTimelineReconnectSettings();
          toast("Timelines Accounts aktualisiert", "success");
        } catch (error) {
          toast(error.message || "Timelines Accounts konnten nicht geladen werden", "error");
        } finally {
          timelineRefresh.disabled = false;
        }
        return;
      }

      const timelineQrButton = event.target.closest("[data-timeline-qr]");
      if (timelineQrButton) {
        const email = timelineQrButton.dataset.timelineQr || "";
        const active = timelineQrButton.dataset.timelineActive === "1";
        if (active && !window.confirm("Dieser Account ist aktiv. Ein neuer QR trennt ihn zuerst. Trotzdem QR erzeugen?")) {
          return;
        }
        timelineQrButton.disabled = true;
        try {
          state.timelineQr = await fetchJson("/api/timelines/reconnect/qr", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email, expires_in_hours: 24, force: active }),
          });
          renderTimelineReconnectSettings();
          toast("QR erzeugt", "success");
        } catch (error) {
          toast(error.message || "QR konnte nicht erzeugt werden", "error");
        } finally {
          timelineQrButton.disabled = false;
        }
        return;
      }

      const warmupPing = event.target.closest("[data-warmup-group-ping]");
      if (warmupPing) {
        warmupPing.disabled = true;
        try {
          const result = await fetchJson("/api/warmup/group/ping", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({}),
          });
          if (result.sent) toast(`Gruppen-Ping gesendet über ${result.sender_email}`, "success");
          else toast(result.reason || result.status || "Kein Ping gesendet", "warn");
          state.warmupGroup = await fetchJson("/api/warmup/group", { cache: "no-store" });
          renderWarmupGroupSettings();
        } catch (error) {
          toast(error.message || "Gruppen-Ping fehlgeschlagen", "error");
        } finally {
          warmupPing.disabled = false;
        }
        return;
      }

      const accountSwitch = event.target.closest("[data-settings-account-toggle]");
      if (accountSwitch) {
        const email = accountSwitch.dataset.settingsAccountToggle;
        const activeAccounts = state.accounts
          .filter((account) => account.status === "active")
          .map((account) => account.email);
        const enabled = new Set((state.settings && state.settings.enabled_accounts) || activeAccounts);
        if (enabled.has(email)) enabled.delete(email);
        else enabled.add(email);
        try {
          await saveSettings({ enabled_accounts: Array.from(enabled) });
        } catch (error) {
          toast(error.message || "Account-Einstellung fehlgeschlagen", "error");
        }
        return;
      }
    });

    document.addEventListener("change", (event) => {
      const checkbox = event.target.closest("[data-acc-toggle]");
      if (!checkbox) return;
      const checked = qsa("[data-acc-toggle]:checked", document.getElementById("accounts-menu"));
      state.selectedAccounts = new Set(checked.map((item) => item.value));
      if (!state.selectedAccounts.size) {
        activeAccountEmails().forEach((email) => state.selectedAccounts.add(email));
        checkbox.checked = true;
      }
      renderAccountsMenu();
      refreshAll({ forceExtended: false });
    });

    document.addEventListener(
      "blur",
      async (event) => {
        const queueEditor = event.target.closest("[data-queue-edit='text']");
        if (queueEditor) {
          const queueItem = queueEditor.closest("[data-queue-id]");
          if (!queueItem) return;
          try {
            await saveQueueDraft(Number(queueItem.dataset.queueId), queueEditor.textContent || "", [
              queueEditor.textContent || "",
            ]);
          } catch (error) {
            toast(error.message || "Queue-Text konnte nicht gespeichert werden", "error");
          }
          return;
        }
        const pendingEditor = event.target.closest("[data-pending-edit='text']");
        if (pendingEditor) {
          const pendingItem = pendingEditor.closest("[data-pending-id]");
          if (!pendingItem) return;
          try {
            await saveQueueDraft(Number(pendingItem.dataset.pendingId), pendingEditor.textContent || "", [
              pendingEditor.textContent || "",
            ]);
          } catch (error) {
            toast(error.message || "Entwurf konnte nicht gespeichert werden", "error");
          }
        }
      },
      true
    );

    document.addEventListener("dragstart", (event) => {
      const card = event.target.closest("[data-chat-card]");
      if (!card) return;
      const leadId = String(card.dataset.chatCard || "");
      if (!leadId) return;
      state.draggingLeadId = leadId;
      card.classList.add("is-dragging");
      setHiddenDropState(true);
      setArchiveDropState(true);
      if (event.dataTransfer) {
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", leadId);
      }
    });

    document.addEventListener("dragend", (event) => {
      const card = event.target.closest("[data-chat-card]");
      if (card) card.classList.remove("is-dragging");
      state.draggingLeadId = null;
      setHiddenDropState(false);
      setArchiveDropState(false);
    });

    document.addEventListener("dragover", (event) => {
      if ((!hiddenDropTargetForEvent(event) && !archiveDropTargetForEvent(event)) || !state.draggingLeadId) return;
      event.preventDefault();
      if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
    });

    document.addEventListener("dragenter", (event) => {
      if (!state.draggingLeadId) return;
      if (hiddenDropTargetForEvent(event)) setHiddenDropState(true);
      if (archiveDropTargetForEvent(event)) setArchiveDropState(true);
    });

    document.addEventListener("drop", async (event) => {
      const hiddenTarget = hiddenDropTargetForEvent(event);
      const archiveTarget = archiveDropTargetForEvent(event);
      if (!hiddenTarget && !archiveTarget) return;
      const leadId = Number(
        state.draggingLeadId ||
          (event.dataTransfer ? event.dataTransfer.getData("text/plain") : "") ||
          0
      );
      if (!leadId) return;
      event.preventDefault();
      setHiddenDropState(false);
      setArchiveDropState(false);
      state.draggingLeadId = null;
      qsa(".chat-card.is-dragging").forEach((card) => card.classList.remove("is-dragging"));
      try {
        if (archiveTarget) {
          await archiveLead(leadId);
        } else {
          await hideLead(leadId);
        }
      } catch (error) {
        toast(error.message || "Chat-Aktion fehlgeschlagen", "error");
      }
    });
  }

  async function refreshAll(options) {
    const opts = options || {};
    if (document.hidden && !opts.force) return;
    if (isEditing() && !opts.force) return;

    const tasks = {
      stats: fetchJson("/api/stats", { cache: "no-store", timeoutMs: 8_000 }),
      analytics: fetchJson(`/api/analytics?window=${encodeURIComponent(state.analyticsWindow || "30d")}`, {
        cache: "no-store",
      }),
      queue: fetchJson("/api/queue", { cache: "no-store", timeoutMs: 8_000 }),
      health: fetchJson("/api/health", { cache: "no-store", timeoutMs: 8_000 }),
      feedback: fetchJson("/api/feedback", { cache: "no-store", timeoutMs: 8_000 }),
    };

    const chatsUrl = new URL("/api/chats", window.location.origin);
    selectedAccountParams().forEach((account) => chatsUrl.searchParams.append("account", account));
    tasks.chats = fetchJson(chatsUrl.pathname + chatsUrl.search, { cache: "no-store", timeoutMs: 10_000 });

    const page = new URLSearchParams(window.location.search).get("page") || "production";
    const needsExtended =
      opts.forceExtended ||
      !state.accounts.length ||
      Date.now() - state.lastExtendedFetchAt > LONG_CACHE_MS ||
      page === "settings";
    const needsArchive =
      opts.forceArchive || page === "archive" || Date.now() - state.lastArchiveFetchAt > LONG_CACHE_MS;
    const needsResources =
      opts.forceResources || page === "resources" || Date.now() - state.lastResourcesFetchAt > LONG_CACHE_MS;

    if (needsExtended) {
      tasks.accounts = fetchJson("/api/wa-accounts", { cache: "no-store", timeoutMs: 10_000 });
      tasks.accountHealth = fetchJson("/api/account-health", { cache: "no-store", timeoutMs: 10_000 });
      tasks.settings = fetchJson("/api/settings", { cache: "no-store", timeoutMs: 8_000 });
      tasks.warmup = fetchJson("/api/warmup", { cache: "no-store", timeoutMs: 8_000 });
      tasks.warmupGroup = fetchJson("/api/warmup/group", { cache: "no-store", timeoutMs: 8_000 });
      tasks.timelineReconnect = fetchJson("/api/timelines/reconnect/accounts", { cache: "no-store", timeoutMs: 10_000 });
    }
    if (needsArchive) {
      tasks.archived = fetchJson("/api/chats/archived", { cache: "no-store", timeoutMs: 10_000 });
    }
    if (needsResources) {
      tasks.resources = fetchJson("/api/resources", { cache: "no-store", timeoutMs: 8_000 });
    }

    const entries = Object.entries(tasks);
    const succeeded = new Set();
    await Promise.all(
      entries.map(async ([key, task]) => {
        try {
          const value = await task;
          if (value != null) {
            state[key] = value;
            succeeded.add(key);
          }
          delete state.errors[key];
        } catch (error) {
          console.warn("[refresh]", key, error);
          state.errors[key] = error && error.message ? error.message : String(error || "Unbekannter Fehler");
        } finally {
          renderDashboardFromState();
        }
      })
    );

    if (needsExtended && ["accounts", "accountHealth", "settings", "warmup", "warmupGroup", "timelineReconnect"].some((key) => succeeded.has(key))) {
      state.lastExtendedFetchAt = Date.now();
    }
    if (needsArchive && succeeded.has("archived")) state.lastArchiveFetchAt = Date.now();
    if (needsResources && succeeded.has("resources")) state.lastResourcesFetchAt = Date.now();
  }

  function renderDashboardFromState() {
    renderAccountsMenu();
    renderImportOptions();
    updateKpis();
    renderQueue();
    renderChats();
    renderHealth();
    renderReplyRateCard();
    renderAnalytics();
    renderArchive();
    renderResources();
    renderSettings();
    bindSettingsControls();
  }

  function startPolling() {
    if (state.pollHandle) clearInterval(state.pollHandle);
    state.pollHandle = window.setInterval(() => {
      refreshAll({ force: false }).catch((error) => console.warn("[poll]", error));
    }, 10_000);
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (state.pollHandle) clearInterval(state.pollHandle);
      state.pollHandle = null;
      return;
    }
    refreshAll({ forceExtended: true }).catch((error) => console.warn("[visibility]", error));
    startPolling();
  });

  bindStaticControls();
  bindDelegatedActions();
  clearSeededDashboard();
  restorePageFromQuery();
  refreshAll({ forceExtended: true, forceArchive: true, forceResources: true }).catch((error) =>
    console.warn("[initial-refresh]", error)
  );
  startPolling();
  window.refreshAll = refreshAll;
})();
